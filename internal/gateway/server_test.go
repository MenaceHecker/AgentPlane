package gateway

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// trackedListener records Accept activity and Close so tests can prove that the
// serving goroutine was collected and the listener released.
type trackedListener struct {
	net.Listener
	accepting atomic.Int32
	closed    atomic.Bool
	acceptErr error // when set, Accept fails with it
	closeErr  error // when set, Close returns it (after closing the real listener)
	hold      chan struct{}
	okAccepts int           // with failGate set: Accept calls beyond this block until the gate opens, then fail fatally
	failGate  chan struct{} // closed by the test to make the next Accept fail
	accepts   atomic.Int32
}

func (l *trackedListener) Accept() (net.Conn, error) {
	l.accepting.Add(1)
	defer l.accepting.Add(-1)
	if l.acceptErr != nil {
		return nil, l.acceptErr
	}
	if l.failGate != nil && int(l.accepts.Add(1)) > l.okAccepts {
		<-l.failGate
		return nil, errors.New("fatal accept")
	}
	conn, err := l.Listener.Accept()
	if l.hold != nil && err != nil { // keep the serving goroutine alive after the listener closed, until released
		<-l.hold
	}
	return conn, err
}

func (l *trackedListener) Close() error {
	l.closed.Store(true)
	err := l.Listener.Close()
	if l.closeErr != nil {
		return l.closeErr
	}
	return err
}

func loopbackListener(t *testing.T) *trackedListener {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	return &trackedListener{Listener: ln}
}

type running struct {
	addr   string
	cancel context.CancelFunc
	done   chan error
	ln     *trackedListener
}

// start serves h on loopback. Cleanup cancels and waits, so no test leaves a server behind.
func start(t *testing.T, h http.Handler, shutdown time.Duration) *running {
	t.Helper()
	ln := loopbackListener(t)
	return startOn(t, ln, NewServer(h), shutdown)
}

func startOn(t *testing.T, ln *trackedListener, srv *http.Server, shutdown time.Duration) *running {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	r := &running{addr: ln.Addr().String(), cancel: cancel, done: make(chan error, 1), ln: ln}
	go func() { r.done <- Serve(ctx, srv, ln, shutdown) }()
	t.Cleanup(func() {
		cancel()
		select {
		case err := <-r.done:
			_ = err // asserted by the test that stopped the server
		case <-time.After(15 * time.Second):
			t.Error("Serve did not return during cleanup")
		}
	})
	return r
}

func (r *running) stop(t *testing.T) error {
	t.Helper()
	r.cancel()
	select {
	case err := <-r.done:
		r.done <- err // keep the cleanup wait satisfied
		return err
	case <-time.After(15 * time.Second):
		t.Fatal("Serve did not return after cancellation")
		return nil
	}
}

func rawExchange(t *testing.T, addr, request string) string {
	t.Helper()
	c, err := net.DialTimeout("tcp", addr, 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = c.Close() }()
	_ = c.SetDeadline(time.Now().Add(10 * time.Second))
	if _, err := io.WriteString(c, request); err != nil {
		t.Fatal(err)
	}
	b, err := io.ReadAll(c)
	if err != nil {
		t.Fatalf("read: %v (got %q)", err, b)
	}
	return string(b)
}

func TestProductionLimitsAreTheADR011Values(t *testing.T) {
	srv := NewServer(NewHandler())
	if srv.ReadHeaderTimeout != 5*time.Second || srv.ReadTimeout != 10*time.Second || srv.WriteTimeout != 10*time.Second ||
		srv.IdleTimeout != 30*time.Second || srv.MaxHeaderBytes != 16384 || ShutdownTimeout != 5*time.Second {
		t.Fatalf("limits = %v %v %v %v %d shutdown %v", srv.ReadHeaderTimeout, srv.ReadTimeout, srv.WriteTimeout, srv.IdleTimeout, srv.MaxHeaderBytes, ShutdownTimeout)
	}
}

func TestServerErrorLogNeverCarriesRequestDerivedText(t *testing.T) {
	var buf bytes.Buffer
	oldOut, oldFlags := log.Writer(), log.Flags()
	log.SetOutput(&buf)
	log.SetFlags(0)
	t.Cleanup(func() { log.SetOutput(oldOut); log.SetFlags(oldFlags) })
	srv := NewServer(NewHandler())
	srv.ErrorLog.Printf("http: panic serving 127.0.0.1:1: %s", "Bearer canary-bearer-value-0123 /v1/chat/completions?token=canary-query-value-4567")
	out := buf.String()
	if out == "" || strings.Contains(out, "canary") || strings.Contains(out, "Bearer") {
		t.Fatalf("server error log = %q; want one fixed line without request-derived text", out)
	}
}

func TestLoopbackServerAnswersOverTheWire(t *testing.T) {
	r := start(t, NewHandler(), ShutdownTimeout)
	cases := []struct {
		name, req, wantStatus string
		wantBody              []string
		noBody                bool
	}{
		{"healthz", "GET /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n", "HTTP/1.1 200", []string{"ok\n"}, false},
		{"readyz", "GET /readyz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n", "HTTP/1.1 503", []string{"not ready\n"}, false},
		{"head healthz", "HEAD /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n", "HTTP/1.1 200", nil, true},
		{"head 404", "HEAD /nope HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n", "HTTP/1.1 404", nil, true},
		{"no credential", "POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}", "HTTP/1.1 401", []string{`"code":"unauthenticated"`}, false},
		{"lowercase field name and scheme", "POST /v1/tools/search HTTP/1.1\r\nHost: x\r\nauthorization: bearer abc.def\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}", "HTTP/1.1 503", []string{`"code":"identity_unavailable"`}, false},
		{"duplicate authorization", "POST /v1/tools/search HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer a\r\nAuthorization: Bearer b\r\nConnection: close\r\n\r\n", "HTTP/1.1 401", []string{`"code":"unauthenticated"`}, false},
		{"stream requested", "POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer abc\r\nContent-Type: application/json\r\nContent-Length: 15\r\nConnection: close\r\n\r\n{\"stream\":true}", "HTTP/1.1 503", []string{`"code":"identity_unavailable"`}, false},
		{"encoded alias", "POST /v1/%63hat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer abc\r\nConnection: close\r\n\r\n", "HTTP/1.1 404", nil, false},
		{"wrong method", "GET /v1/chat/completions HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n", "HTTP/1.1 405", nil, false},
	}
	for _, c := range cases {
		out := rawExchange(t, r.addr, c.req)
		if !strings.HasPrefix(out, c.wantStatus) {
			t.Errorf("%s: %q does not start with %q", c.name, out, c.wantStatus)
			continue
		}
		if strings.Contains(strings.ToLower(out), "text/event-stream") || strings.Contains(out, "[DONE]") {
			t.Errorf("%s: streaming bytes in %q", c.name, out)
		}
		_, body, _ := strings.Cut(out, "\r\n\r\n")
		if c.noBody && body != "" {
			t.Errorf("%s: HEAD response carried a body %q", c.name, body)
		}
		for _, want := range c.wantBody {
			if !strings.Contains(body, want) {
				t.Errorf("%s: body %q lacks %q", c.name, body, want)
			}
		}
	}
	if !strings.Contains(rawExchange(t, r.addr, "OPTIONS /v1/chat/completions HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"), "Allow: POST") {
		t.Error("405 response lacks Allow: POST on the wire")
	}
}

func TestServeStopsOnCancellationAndCollectsEverything(t *testing.T) {
	r := start(t, NewHandler(), ShutdownTimeout)
	if got := rawExchange(t, r.addr, "GET /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"); !strings.HasPrefix(got, "HTTP/1.1 200") {
		t.Fatalf("not serving: %q", got)
	}
	if err := r.stop(t); err != nil {
		t.Fatalf("a cooperative shutdown must return nil, got %v", err)
	}
	if !r.ln.closed.Load() {
		t.Error("the listener was not closed")
	}
	if n := r.ln.accepting.Load(); n != 0 {
		t.Errorf("%d Accept calls still running: the serving goroutine was not collected", n)
	}
	if c, err := net.DialTimeout("tcp", r.addr, 2*time.Second); err == nil {
		_ = c.Close()
		t.Error("the address still accepts connections after shutdown")
	}
}

func TestServeReturnsOnlyAfterTheServingGoroutineHasFinished(t *testing.T) {
	ln := loopbackListener(t)
	ln.hold = make(chan struct{})
	var once sync.Once
	release := func() { once.Do(func() { close(ln.hold) }) }
	r := startOn(t, ln, NewServer(NewHandler()), time.Second)
	t.Cleanup(release) // registered after startOn, so it runs BEFORE startOn's bounded wait
	// Serving has begun once the address answers.
	if got := rawExchange(t, r.addr, "GET /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"); !strings.HasPrefix(got, "HTTP/1.1 200") {
		t.Fatalf("not serving: %q", got)
	}
	r.cancel()
	select {
	case err := <-r.done:
		r.done <- err
		t.Fatalf("Serve returned (%v) while its serving goroutine was still running", err)
	case <-time.After(300 * time.Millisecond):
	}
	release()
	select {
	case err := <-r.done:
		r.done <- err
		if err != nil {
			t.Fatalf("Serve = %v", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("Serve did not return after the goroutine finished")
	}
	if ln.accepting.Load() != 0 {
		t.Errorf("%d Accept calls still running after Serve returned", ln.accepting.Load())
	}
}

func TestServeWithAnAlreadyCanceledContextStillReturnsCleanly(t *testing.T) {
	ln := loopbackListener(t)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := Serve(ctx, NewServer(NewHandler()), ln, time.Second); err != nil {
		t.Fatalf("Serve = %v", err)
	}
	if !ln.closed.Load() || ln.accepting.Load() != 0 {
		t.Errorf("closed=%v accepting=%d", ln.closed.Load(), ln.accepting.Load())
	}
}

// blockingHandler holds every request until released. Tests release it in cleanup, and
// every return is observable through exited so completion can be waited for explicitly.
type blockingHandler struct {
	entered chan struct{}
	release chan struct{}
	exited  chan struct{}
	once    sync.Once
	coop    bool // also return when the request context is canceled (a cooperative handler)
}

func newBlocking() *blockingHandler {
	return &blockingHandler{entered: make(chan struct{}, 8), release: make(chan struct{}), exited: make(chan struct{}, 8)}
}

func (b *blockingHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	defer func() { b.exited <- struct{}{} }()
	b.entered <- struct{}{}
	if b.coop {
		select {
		case <-b.release:
		case <-r.Context().Done():
			return
		}
	} else {
		<-b.release
	}
	w.WriteHeader(200)
}

func (b *blockingHandler) free() { b.once.Do(func() { close(b.release) }) }

func (b *blockingHandler) waitExited(t *testing.T) {
	t.Helper()
	select {
	case <-b.exited:
	case <-time.After(10 * time.Second):
		t.Fatal("the handler never returned")
	}
}

func TestAFailedGracefulShutdownIsNonzeroAndStillCollectsTheServer(t *testing.T) {
	bh := newBlocking()
	ln := loopbackListener(t)
	r := startOn(t, ln, NewServer(bh), 150*time.Millisecond)

	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		c := &http.Client{Timeout: 10 * time.Second}
		resp, err := c.Get("http://" + r.addr + "/anything")
		if err == nil {
			_ = resp.Body.Close()
		}
	}()
	// Cleanup runs last-registered first: release the handler, then join the client, then
	// the server wait registered by startOn. A blocked handler never delays its own release.
	t.Cleanup(wg.Wait)
	t.Cleanup(bh.free)
	select {
	case <-bh.entered:
	case <-time.After(10 * time.Second):
		t.Fatal("the request never reached the handler")
	}
	err := r.stop(t)
	if err == nil || !strings.Contains(err.Error(), "graceful shutdown failed") {
		t.Fatalf("Serve = %v; a shutdown that timed out must be an error", err)
	}
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Errorf("the error does not wrap the shutdown deadline: %v", err)
	}
	if !ln.closed.Load() || ln.accepting.Load() != 0 {
		t.Errorf("closed=%v accepting=%d", ln.closed.Load(), ln.accepting.Load())
	}
	if c, derr := net.DialTimeout("tcp", r.addr, 2*time.Second); derr == nil {
		_ = c.Close()
		t.Error("the address still accepts connections after a failed shutdown")
	}
	// The handler ignores its context, so Close cannot stop it; it finishes only when released.
	bh.free()
	bh.waitExited(t)
}

func TestAnUnexpectedServeErrorIsReturnedNotSwallowed(t *testing.T) {
	ln := loopbackListener(t)
	ln.acceptErr = errors.New("accept exploded")
	r := startOn(t, ln, NewServer(NewHandler()), time.Second)
	select {
	case err := <-r.done:
		r.done <- err
		if err == nil || !strings.Contains(err.Error(), "accept exploded") {
			t.Fatalf("Serve = %v; want the accept failure", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("Serve did not return after a fatal accept error")
	}
	if !ln.closed.Load() || ln.accepting.Load() != 0 {
		t.Errorf("closed=%v accepting=%d", ln.closed.Load(), ln.accepting.Load())
	}
}

func TestAListenerThatCannotBeClosedStopsSuccess(t *testing.T) {
	ln := loopbackListener(t)
	ln.closeErr = errors.New("close refused")
	r := startOn(t, ln, NewServer(NewHandler()), time.Second)
	err := r.stop(t)
	if err == nil || !strings.Contains(err.Error(), "close refused") {
		t.Fatalf("Serve = %v; a cleanup failure must not be reported as success", err)
	}
}

func TestAnIncompleteHeaderIsClosedByTheServerWithinTheProductionLimit(t *testing.T) {
	r := start(t, NewHandler(), ShutdownTimeout)
	c, err := net.DialTimeout("tcp", r.addr, 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = c.Close() }()
	if _, err := io.WriteString(c, "POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nX-Slow: "); err != nil {
		t.Fatal(err)
	}
	start := time.Now()
	// The client deadline is longer than the 5 s server limit: if the read fails with a
	// timeout, it was the CLIENT giving up, not the server closing, and the test fails.
	_ = c.SetReadDeadline(time.Now().Add(9 * time.Second))
	br := bufio.NewReader(c)
	data, err := io.ReadAll(br)
	elapsed := time.Since(start)
	var ne net.Error
	if errors.As(err, &ne) && ne.Timeout() {
		t.Fatalf("the server never closed the connection (client deadline hit after %v)", elapsed)
	}
	if elapsed < 4*time.Second || elapsed > 8*time.Second {
		t.Errorf("closed after %v; want about the 5 s ReadHeaderTimeout", elapsed)
	}
	if strings.Contains(string(data), "200 OK") || strings.Contains(string(data), "identity_unavailable") {
		t.Errorf("an incomplete request produced an application answer: %q", data)
	}
}

func readResponse(t *testing.T, br *bufio.Reader) *http.Response {
	t.Helper()
	resp, err := http.ReadResponse(br, nil)
	if err != nil {
		t.Fatalf("read response: %v", err)
	}
	return resp
}

func drain(t *testing.T, resp *http.Response) string {
	t.Helper()
	b, err := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if err != nil {
		t.Fatalf("read body: %v", err)
	}
	return string(b)
}

func TestAFatalAcceptClosesAnEstablishedIdleConnection(t *testing.T) {
	ln := loopbackListener(t)
	ln.failGate = make(chan struct{})
	ln.okAccepts = 1
	var once sync.Once
	fail := func() { once.Do(func() { close(ln.failGate) }) }
	r := startOn(t, ln, NewServer(NewHandler()), time.Second)
	t.Cleanup(fail)

	c, err := net.DialTimeout("tcp", r.addr, 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = c.Close() }()
	_ = c.SetDeadline(time.Now().Add(10 * time.Second))
	br := bufio.NewReader(c)
	if _, err := io.WriteString(c, "GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n"); err != nil {
		t.Fatal(err)
	}
	if resp := readResponse(t, br); resp.StatusCode != 200 {
		t.Fatalf("healthz = %d", resp.StatusCode)
	} else {
		drain(t, resp)
	}
	fail()
	select {
	case err := <-r.done:
		r.done <- err
		if err == nil || !strings.Contains(err.Error(), "fatal accept") {
			t.Fatalf("Serve = %v; want the original accept failure", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("Serve did not return after a fatal Accept")
	}
	// The established keep-alive connection must be closed, not left serving.
	_, werr := io.WriteString(c, "GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
	if werr == nil {
		if resp, rerr := http.ReadResponse(br, nil); rerr == nil {
			t.Fatalf("the connection still served HTTP %d after Serve returned its fatal error", resp.StatusCode)
		}
	}
	if !ln.closed.Load() || ln.accepting.Load() != 0 {
		t.Errorf("closed=%v accepting=%d", ln.closed.Load(), ln.accepting.Load())
	}
}

func TestAFatalAcceptCancelsACooperativeHandlerAndItFinishes(t *testing.T) {
	bh := newBlocking()
	bh.coop = true
	ln := loopbackListener(t)
	ln.failGate = make(chan struct{})
	ln.okAccepts = 1
	var once sync.Once
	fail := func() { once.Do(func() { close(ln.failGate) }) }
	r := startOn(t, ln, NewServer(bh), time.Second)
	t.Cleanup(fail)
	t.Cleanup(bh.free)

	c, err := net.DialTimeout("tcp", r.addr, 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = c.Close() }()
	_ = c.SetDeadline(time.Now().Add(10 * time.Second))
	if _, err := io.WriteString(c, "GET /slow HTTP/1.1\r\nHost: x\r\n\r\n"); err != nil {
		t.Fatal(err)
	}
	select {
	case <-bh.entered:
	case <-time.After(10 * time.Second):
		t.Fatal("the request never reached the handler")
	}
	fail() // the handler is in flight on an established connection
	select {
	case err := <-r.done:
		r.done <- err
		if err == nil || !strings.Contains(err.Error(), "fatal accept") {
			t.Fatalf("Serve = %v; want the original accept failure", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("Serve did not return after a fatal Accept")
	}
	// Closing the connection cancels the request context; a cooperative handler must observe
	// that and return. The handler was never released, so only the cancellation can end it.
	bh.waitExited(t)
	if _, rerr := http.ReadResponse(bufio.NewReader(c), nil); rerr == nil {
		t.Error("the in-flight request produced a response instead of a closed connection")
	}
}

func TestAFatalAcceptErrorKeepsTheOriginalFirstAndAggregatesCleanupErrors(t *testing.T) {
	ln := loopbackListener(t)
	ln.failGate = make(chan struct{})
	ln.okAccepts = 1
	ln.closeErr = errors.New("listener close refused")
	var once sync.Once
	fail := func() { once.Do(func() { close(ln.failGate) }) }
	r := startOn(t, ln, NewServer(NewHandler()), time.Second)
	t.Cleanup(fail)
	c, err := net.DialTimeout("tcp", r.addr, 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = c.Close() }()
	_ = c.SetDeadline(time.Now().Add(10 * time.Second))
	br := bufio.NewReader(c)
	if _, err := io.WriteString(c, "GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n"); err != nil {
		t.Fatal(err)
	}
	drain(t, readResponse(t, br)) // the connection is established and tracked by the server
	fail()
	select {
	case err := <-r.done:
		r.done <- err
		if err == nil {
			t.Fatal("Serve returned nil")
		}
		msg := err.Error()
		a, l := strings.Index(msg, "fatal accept"), strings.Index(msg, "listener close refused")
		if a < 0 || l < 0 || a >= l {
			t.Fatalf("Serve = %q; want the original accept failure first, then the listener error", msg)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("Serve did not return")
	}
}

func TestOptionsStarOverARealConnectionIsAnUnknownTarget(t *testing.T) {
	r := start(t, NewHandler(), ShutdownTimeout)
	c, err := net.DialTimeout("tcp", r.addr, 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = c.Close() }()
	_ = c.SetDeadline(time.Now().Add(10 * time.Second))
	if _, err := io.WriteString(c, "OPTIONS * HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"); err != nil {
		t.Fatal(err)
	}
	resp := readResponse(t, bufio.NewReader(c))
	body := drain(t, resp)
	if resp.StatusCode != 404 {
		t.Fatalf("OPTIONS * = %d %q; net/http's automatic handler must not answer it", resp.StatusCode, body)
	}
	if resp.Header.Get("Location") != "" || resp.Header.Get("Cache-Control") != "no-store" || resp.Header.Get("Content-Type") != "application/json" {
		t.Errorf("headers = %v", resp.Header)
	}
	var e errBody
	if err := json.Unmarshal([]byte(body), &e); err != nil || e.Error.Code != "invalid_request" || e.Error.RequestID == "" ||
		e.Error.RequestID != resp.Header.Get("X-Request-Id") {
		t.Errorf("envelope %q (%v) does not match header %q", body, err, resp.Header.Get("X-Request-Id"))
	}
}

// Go's HTTP/1 reader normalizes surrounding SP/HTAB of a field value BEFORE the handler runs
// (ADR-011 decision 3, clarified). These cases cross a real connection so they test what the
// handler actually receives, unlike values injected into a request.
func TestAuthorizationOverTheWireSurroundingWhitespaceIsNormalizedEmbeddedIsRefused(t *testing.T) {
	r := start(t, NewHandler(), ShutdownTimeout)
	cases := []struct {
		name, field string
		want        int
	}{
		{"no whitespace", "Authorization: Bearer abc", 503},
		{"trailing space", "Authorization: Bearer abc ", 503},
		{"trailing tab", "Authorization: Bearer abc\t", 503},
		{"leading tab after colon", "Authorization:\tBearer abc", 503},
		{"extra leading spaces", "Authorization:    Bearer abc", 503},
		{"surrounding tabs", "Authorization:\t\tBearer abc\t\t", 503},
		{"several spaces as separator", "Authorization: Bearer    abc", 503},
		{"tab as scheme separator", "Authorization: Bearer\tabc", 401},
		{"space then tab separator", "Authorization: Bearer \tabc", 401},
		{"embedded space in the credential", "Authorization: Bearer ab cd", 401},
		{"embedded tab in the credential", "Authorization: Bearer ab\tcd", 401},
		{"no separator", "Authorization: Bearerabc", 401},
		{"empty value", "Authorization:", 401},
		{"only whitespace", "Authorization:   \t", 401},
	}
	for _, c := range cases {
		out := rawExchange(t, r.addr, "POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n"+c.field+"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
		want := "HTTP/1.1 " + map[int]string{401: "401 Unauthorized", 503: "503 Service Unavailable"}[c.want]
		if !strings.HasPrefix(out, want) {
			t.Errorf("%s: %q does not start with %q", c.name, out, want)
		}
		if strings.Contains(strings.ToLower(out), "200 ok") {
			t.Errorf("%s: an application request was admitted: %q", c.name, out)
		}
	}
}
