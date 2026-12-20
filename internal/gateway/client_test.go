package gateway

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"encoding/pem"
	"errors"
	"io"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"k8s.io/client-go/rest"
	clientcmdapi "k8s.io/client-go/tools/clientcmd/api"
	"k8s.io/klog/v2"
)

// Everything here talks to synthetic loopback servers only. No kubeconfig, in-cluster variable or real
// credential is read: every test that builds a client first clears the ambient variables.

const (
	fxAPIToken   = "synthetic-gateway-api-token-0001" // the gateway's own credential for the synthetic API
	sentinelWarn = "WARNING-SENTINEL-7d1f"
	sentinelErr  = "ERROR-SENTINEL-3c9a"
)

func isolateEnv(t *testing.T) {
	t.Helper()
	for _, k := range []string{"KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT", "KUBECONFIG", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "NO_PROXY", "no_proxy"} {
		t.Setenv(k, "")
	}
}

type recorded struct {
	Method, Path, RawQuery, Auth, UA string
	Body                             []byte
}

// apiFixture is a loopback TLS server speaking just enough of the Kubernetes wire format for the identity stage.
type apiFixture struct {
	t      *testing.T
	srv    *httptest.Server
	world  *fakeAPI
	mu     sync.Mutex
	reqs   []recorded
	hook   func(w http.ResponseWriter, r *http.Request, rec recorded) bool // true: the hook answered
	closed atomic.Int32
}

func newFixture(t *testing.T, world *fakeAPI) *apiFixture {
	t.Helper()
	f := &apiFixture{t: t, world: world}
	f.srv = httptest.NewUnstartedServer(http.HandlerFunc(f.serve))
	f.srv.Config.ConnState = func(_ net.Conn, s http.ConnState) {
		if s == http.StateClosed {
			f.closed.Add(1)
		}
	}
	f.srv.StartTLS()
	t.Cleanup(f.srv.Close)
	return f
}

func (f *apiFixture) requests() []recorded {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]recorded(nil), f.reqs...)
}

func (f *apiFixture) serve(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	rec := recorded{Method: r.Method, Path: r.URL.Path, RawQuery: r.URL.RawQuery, Auth: r.Header.Get("Authorization"), UA: r.UserAgent(), Body: body}
	f.mu.Lock()
	f.reqs = append(f.reqs, rec)
	f.mu.Unlock()
	if f.hook != nil && f.hook(w, r, rec) {
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Warning", `299 - "`+sentinelWarn+`"`)
	reply := func(v any) { _ = json.NewEncoder(w).Encode(v) }
	w2 := f.world
	switch {
	case r.Method == http.MethodPost && r.URL.Path == "/apis/authentication.k8s.io/v1/tokenreviews":
		reply(map[string]any{"apiVersion": "authentication.k8s.io/v1", "kind": "TokenReview", "status": w2.status})
	case r.Method == http.MethodGet && r.URL.Path == "/api/v1/namespaces/"+fxNS:
		reply(typed("v1", "Namespace", w2.ns))
	case r.Method == http.MethodGet && r.URL.Path == "/apis/agentplane.io/v1alpha1/tenants/"+fxNS:
		reply(typed("agentplane.io/v1alpha1", "Tenant", w2.tenant))
	case r.Method == http.MethodGet && r.URL.Path == "/apis/agentplane.io/v1alpha1/namespaces/"+fxNS+"/agents/"+fxAgent:
		reply(typed("agentplane.io/v1alpha1", "Agent", w2.agent))
	case r.Method == http.MethodGet && r.URL.Path == "/api/v1/namespaces/"+fxNS+"/serviceaccounts/"+fxAgent:
		reply(typed("v1", "ServiceAccount", w2.sa))
	default:
		w.WriteHeader(http.StatusNotFound)
		reply(map[string]any{"apiVersion": "v1", "kind": "Status", "status": "Failure", "reason": "NotFound", "code": 404, "message": sentinelErr})
	}
}

// typed marshals an object and adds its apiVersion/kind.
func typed(apiVersion, kind string, obj any) map[string]any {
	raw, _ := json.Marshal(obj)
	var m map[string]any
	_ = json.Unmarshal(raw, &m)
	m["apiVersion"], m["kind"] = apiVersion, kind
	return m
}

// config writes the CA and token files and returns a client config for the fixture.
func (f *apiFixture) config() *rest.Config {
	f.t.Helper()
	dir := f.t.TempDir()
	ca := filepath.Join(dir, "ca.crt")
	tok := filepath.Join(dir, "token")
	cert := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: f.srv.Certificate().Raw})
	if err := os.WriteFile(ca, cert, 0o600); err != nil {
		f.t.Fatal(err)
	}
	if err := os.WriteFile(tok, []byte(fxAPIToken+"\n"), 0o600); err != nil {
		f.t.Fatal(err)
	}
	return &rest.Config{Host: f.srv.URL, TLSClientConfig: rest.TLSClientConfig{CAFile: ca}, BearerTokenFile: tok}
}

func (f *apiFixture) identity() (Identifier, io.Closer) {
	f.t.Helper()
	id, closer, err := NewIdentityFromConfig(f.config())
	if err != nil {
		f.t.Fatalf("a valid configuration must build a client: %v", err)
	}
	f.t.Cleanup(func() { _ = closer.Close() })
	return id, closer
}

func TestInClusterWireSerializationCredentialSeparationAndTrace(t *testing.T) {
	isolateEnv(t)
	f := newFixture(t, goodAPI())
	id, _ := f.identity()
	got, err := id.Identify(context.Background(), fxToken)
	if err != nil || got != wantIdentity {
		t.Fatalf("Identify = %+v, %v", got, err)
	}
	reqs := f.requests()
	want := []struct{ method, path string }{
		{"POST", "/apis/authentication.k8s.io/v1/tokenreviews"},
		{"GET", "/api/v1/namespaces/" + fxNS},
		{"GET", "/apis/agentplane.io/v1alpha1/tenants/" + fxNS},
		{"GET", "/apis/agentplane.io/v1alpha1/namespaces/" + fxNS + "/agents/" + fxAgent},
		{"GET", "/api/v1/namespaces/" + fxNS + "/serviceaccounts/" + fxAgent},
	}
	if len(reqs) != len(want) {
		t.Fatalf("wire requests = %d, want exactly %d: %+v", len(reqs), len(want), reqs)
	}
	for i, w := range want {
		r := reqs[i]
		if r.Method != w.method || r.Path != w.path || r.RawQuery != "timeout=2s" {
			t.Errorf("request %d = %s %s ?%s, want %s %s", i, r.Method, r.Path, r.RawQuery, w.method, w.path)
		}
		if r.Auth != "Bearer "+fxAPIToken {
			t.Errorf("request %d authorized with %q: the service credential must come from the mounted token file", i, r.Auth)
		}
		if r.UA != "agentplane-gateway" {
			t.Errorf("request %d user agent %q", i, r.UA)
		}
		if i > 0 && len(r.Body) != 0 {
			t.Errorf("a GET carried a body")
		}
	}
	var tr struct {
		APIVersion, Kind string
		Spec             struct {
			Token     string
			Audiences []string
		}
	}
	if err := json.Unmarshal(reqs[0].Body, &tr); err != nil {
		t.Fatal(err)
	}
	if tr.Spec.Token != fxToken || len(tr.Spec.Audiences) != 1 || tr.Spec.Audiences[0] != Audience || tr.APIVersion != "authentication.k8s.io/v1" || tr.Kind != "TokenReview" {
		t.Fatalf("TokenReview payload = %s", reqs[0].Body)
	}
	for i, r := range reqs {
		if strings.Contains(r.Auth, fxToken) || strings.Contains(r.Path, fxToken) || strings.Contains(r.RawQuery, fxToken) {
			t.Errorf("the caller credential appears outside the TokenReview payload (request %d)", i)
		}
		if i > 0 && bytes.Contains(r.Body, []byte(fxToken)) {
			t.Errorf("the caller credential was sent in a mapping read")
		}
	}
}

func TestInClusterRealClientDeniesWhatTheWorldDenies(t *testing.T) {
	isolateEnv(t)
	cases := []struct {
		name string
		edit func(w *fakeAPI)
		want error
	}{
		{"unauthenticated", func(w *fakeAPI) { w.status.Authenticated = false }, ErrUnauthenticated},
		{"default-only audience", func(w *fakeAPI) { w.status.Audiences = []string{"https://kubernetes.default.svc"} }, ErrUnauthenticated},
		{"status error", func(w *fakeAPI) { w.status.Error = sentinelErr }, ErrUnavailable},
		{"sa uid replaced", func(w *fakeAPI) { w.sa.UID = "uid-sa-2" }, ErrForbidden},
		{"agent missing from the wire (404)", func(w *fakeAPI) { w.agent = nil }, ErrForbidden},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			w := goodAPI()
			c.edit(w)
			f := newFixture(t, w)
			if w.agent == nil { // serve a real 404 for the Agent
				f.hook = func(rw http.ResponseWriter, r *http.Request, _ recorded) bool {
					if strings.Contains(r.URL.Path, "/agents/") {
						rw.Header().Set("Content-Type", "application/json")
						rw.WriteHeader(http.StatusNotFound)
						_, _ = io.WriteString(rw, `{"apiVersion":"v1","kind":"Status","status":"Failure","reason":"NotFound","code":404}`)
						return true
					}
					return false
				}
			}
			id, _ := f.identity()
			if _, err := id.Identify(context.Background(), fxToken); !errors.Is(err, c.want) {
				t.Fatalf("err = %v, want %v", err, c.want)
			}
		})
	}
}

func TestInClusterHTTPFailuresAreUnavailableOnEveryOperation(t *testing.T) {
	isolateEnv(t)
	for _, status := range []int{http.StatusUnauthorized, http.StatusForbidden, http.StatusTooManyRequests, http.StatusInternalServerError, http.StatusServiceUnavailable} {
		for _, onPath := range []string{"tokenreviews", "/namespaces/" + fxNS, "/tenants/", "/agents/", "/serviceaccounts/"} {
			f := newFixture(t, goodAPI())
			st, op := status, onPath
			var fired atomic.Int32
			f.hook = func(w http.ResponseWriter, r *http.Request, _ recorded) bool {
				if !strings.Contains(r.URL.Path, op) || (op == "/namespaces/"+fxNS && strings.Contains(r.URL.Path, "/agents/")) {
					return false
				}
				if op == "/namespaces/"+fxNS && (strings.Contains(r.URL.Path, "/serviceaccounts/") || strings.Contains(r.URL.Path, "/agents/")) {
					return false
				}
				fired.Add(1)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(st)
				_, _ = io.WriteString(w, `{"apiVersion":"v1","kind":"Status","status":"Failure","code":`+itoa(st)+`,"message":"`+sentinelErr+`"}`)
				return true
			}
			id, _ := f.identity()
			start := time.Now()
			_, err := id.Identify(context.Background(), fxToken)
			if !errors.Is(err, ErrUnavailable) {
				t.Errorf("status %d on %s: err = %v, want unavailable", st, op, err)
			}
			if err != nil && strings.Contains(err.Error(), sentinelErr) {
				t.Errorf("the API message reached the error")
			}
			if fired.Load() == 0 {
				t.Errorf("status %d on %s: the injected failure never fired", st, op)
			}
			if time.Since(start) > IdentityTimeout+time.Second {
				t.Errorf("status %d on %s took %v, beyond the bounded identity deadline", st, op, time.Since(start))
			}
		}
	}
}

func itoa(n int) string { b, _ := json.Marshal(n); return string(b) }

func TestInClusterMalformedResponseIsUnavailable(t *testing.T) {
	isolateEnv(t)
	for _, body := range []string{"not json", `{"status":`, `[]`, ``} {
		f := newFixture(t, goodAPI())
		b := body
		f.hook = func(w http.ResponseWriter, r *http.Request, _ recorded) bool {
			if r.Method == http.MethodPost {
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, b)
				return true
			}
			return false
		}
		id, _ := f.identity()
		if _, err := id.Identify(context.Background(), fxToken); !errors.Is(err, ErrUnavailable) {
			t.Errorf("body %q: %v", body, err)
		}
	}
}

func TestInClusterUntrustedCAIsRefusedBeforeAnyRequestIsServed(t *testing.T) {
	isolateEnv(t)
	trusted := newFixture(t, goodAPI())
	other := newFixture(t, goodAPI())
	other.srv.Close()
	other.srv = otherCertServer(t, other.serve) // a different self-signed certificate than the one the config trusts
	cfg := trusted.config()
	cfg.Host = other.srv.URL
	id, closer, err := NewIdentityFromConfig(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = closer.Close() }()
	if _, err := id.Identify(context.Background(), fxToken); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("err = %v", err)
	}
	if n := len(other.requests()); n != 0 {
		t.Fatalf("an untrusted server received %d requests (credentials must not be sent)", n)
	}
}

func TestInClusterRedirectsAreRefusedAndTheDestinationIsUntouched(t *testing.T) {
	isolateEnv(t)
	var hits atomic.Int32
	dest := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { hits.Add(1) }))
	defer dest.Close()
	for _, code := range []int{http.StatusMovedPermanently, http.StatusFound, http.StatusTemporaryRedirect, http.StatusPermanentRedirect} {
		for _, op := range []string{"POST", "GET"} {
			f := newFixture(t, goodAPI())
			c, o := code, op
			f.hook = func(w http.ResponseWriter, r *http.Request, _ recorded) bool {
				if r.Method == o {
					http.Redirect(w, r, dest.URL+"/x", c)
					return true
				}
				return false
			}
			id, _ := f.identity()
			if _, err := id.Identify(context.Background(), fxToken); !errors.Is(err, ErrUnavailable) {
				t.Errorf("redirect %d on %s: err = %v", code, op, err)
			}
		}
	}
	if hits.Load() != 0 {
		t.Fatalf("a redirect was followed %d times", hits.Load())
	}
}

func TestInClusterWarningHeadersAndErrorTextAreNeverLogged(t *testing.T) {
	isolateEnv(t)
	var logs bytes.Buffer
	klog.LogToStderr(false)
	klog.SetOutput(&logs)
	defer klog.LogToStderr(true)
	f := newFixture(t, goodAPI())
	id, _ := f.identity()
	if _, err := id.Identify(context.Background(), fxToken); err != nil { // every response carries the Warning header
		t.Fatal(err)
	}
	g := newFixture(t, goodAPI())
	g.hook = func(w http.ResponseWriter, r *http.Request, _ recorded) bool {
		w.Header().Set("Warning", `299 - "`+sentinelWarn+`"`)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = io.WriteString(w, `{"kind":"Status","apiVersion":"v1","status":"Failure","message":"`+sentinelErr+`","code":500}`)
		return true
	}
	id2, _ := g.identity()
	_, err := id2.Identify(context.Background(), fxToken)
	if !errors.Is(err, ErrUnavailable) || strings.Contains(err.Error(), sentinelErr) {
		t.Fatalf("err = %v", err)
	}
	klog.Flush()
	if s := logs.String(); strings.Contains(s, sentinelWarn) || strings.Contains(s, sentinelErr) || strings.Contains(s, fxToken) || strings.Contains(s, fxAPIToken) {
		t.Fatalf("untrusted or secret text was logged: %q", s)
	}
}

// blockingFixture answers the first `through` requests normally and blocks every later one until released.
func blockingFixture(t *testing.T, through int) (f *apiFixture, arrived chan struct{}, release func()) {
	f = newFixture(t, goodAPI())
	arrived = make(chan struct{}, 8)
	gate := make(chan struct{})
	var n atomic.Int32
	f.hook = func(w http.ResponseWriter, r *http.Request, _ recorded) bool {
		if int(n.Add(1)) <= through {
			return false
		}
		arrived <- struct{}{}
		select {
		case <-gate:
		case <-r.Context().Done():
		}
		return true
	}
	var once sync.Once
	release = func() { once.Do(func() { close(gate) }) }
	t.Cleanup(release) // release before the server's Close waits for handlers
	return f, arrived, release
}

func TestInClusterWholeOperationDeadlineAcrossTheLookupSequence(t *testing.T) {
	isolateEnv(t)
	for through := 0; through < 5; through++ { // block at the TokenReview and at each of the four reads
		f, arrived, release := blockingFixture(t, through)
		cfg := f.config()
		api, err := NewAPIFromConfig(cfg)
		if err != nil {
			t.Fatal(err)
		}
		id := BoundedIdentifier{Inner: NewAuthenticator(api), Timeout: 300 * time.Millisecond}
		start := time.Now()
		_, err = id.Identify(context.Background(), fxToken)
		if !errors.Is(err, ErrUnavailable) {
			t.Errorf("blocked after %d: err = %v", through, err)
		}
		if d := time.Since(start); d > 2*time.Second {
			t.Errorf("blocked after %d: returned after %v, the deadline was not enforced", through, d)
		}
		select {
		case <-arrived:
		default:
			t.Errorf("blocked after %d: the fixture never saw the blocked request", through)
		}
		release()
		_ = api.Close()
	}
}

func TestInClusterCallerCancellationStopsTheOperation(t *testing.T) {
	isolateEnv(t)
	f, arrived, release := blockingFixture(t, 2) // review and namespace answered, tenant blocks
	defer release()
	api, err := NewAPIFromConfig(f.config())
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = api.Close() }()
	id := BoundedIdentifier{Inner: NewAuthenticator(api), Timeout: 30 * time.Second}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { _, e := id.Identify(ctx, fxToken); done <- e }()
	<-arrived
	cancel()
	select {
	case e := <-done:
		if !errors.Is(e, ErrUnavailable) {
			t.Fatalf("err = %v", e)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("cancellation did not stop the identity operation")
	}
}

func TestInClusterEarlierCallerDeadlineWinsOverTheDefault(t *testing.T) {
	isolateEnv(t)
	f, arrived, release := blockingFixture(t, 0)
	defer release()
	api, err := NewAPIFromConfig(f.config())
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = api.Close() }()
	id := BoundedIdentifier{Inner: NewAuthenticator(api), Timeout: 30 * time.Second}
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()
	start := time.Now()
	_, err = id.Identify(ctx, fxToken)
	<-arrived
	if !errors.Is(err, ErrUnavailable) || time.Since(start) > 2*time.Second {
		t.Fatalf("err = %v after %v", err, time.Since(start))
	}
}

func TestInClusterRetryAfterStaysInsideTheDeadline(t *testing.T) {
	isolateEnv(t)
	f := newFixture(t, goodAPI())
	var n atomic.Int32
	f.hook = func(w http.ResponseWriter, r *http.Request, _ recorded) bool {
		n.Add(1)
		w.Header().Set("Retry-After", "1")
		w.WriteHeader(http.StatusTooManyRequests)
		return true
	}
	api, err := NewAPIFromConfig(f.config())
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = api.Close() }()
	id := BoundedIdentifier{Inner: NewAuthenticator(api), Timeout: 700 * time.Millisecond}
	start := time.Now()
	_, err = id.Identify(context.Background(), fxToken)
	if !errors.Is(err, ErrUnavailable) {
		t.Fatalf("err = %v", err)
	}
	if d := time.Since(start); d > 2500*time.Millisecond {
		t.Fatalf("SDK retry ran past the identity deadline: %v", d)
	}
	t.Logf("SDK made %d wire attempt(s) for the failed TokenReview inside the deadline", n.Load())
}

func TestInClusterCloseReleasesIdleConnections(t *testing.T) {
	isolateEnv(t)
	f := newFixture(t, goodAPI())
	id, closer := f.identity()
	if _, err := id.Identify(context.Background(), fxToken); err != nil {
		t.Fatal(err)
	}
	if f.closed.Load() != 0 {
		t.Fatal("the keep-alive connection should still be open before Close")
	}
	if err := closer.Close(); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(3 * time.Second)
	for f.closed.Load() == 0 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if f.closed.Load() == 0 {
		t.Fatal("Close did not release the owned idle connection")
	}
	if err := closer.Close(); err != nil {
		t.Fatalf("a second Close must be harmless: %v", err)
	}
}

func TestInClusterEnvironmentProxyIsNeverUsed(t *testing.T) {
	isolateEnv(t)
	var proxied atomic.Int32
	pl, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = pl.Close() }()
	go func() {
		for {
			c, err := pl.Accept()
			if err != nil {
				return
			}
			proxied.Add(1)
			_ = c.Close()
		}
	}()
	t.Setenv("HTTPS_PROXY", "http://"+pl.Addr().String())
	t.Setenv("https_proxy", "http://"+pl.Addr().String())
	f := newFixture(t, goodAPI())
	cfg := f.config()
	// A non-loopback name (the fixture certificate is valid for example.com) so that Go would proxy it;
	// the dialer reaches the fixture directly.
	cfg.Host = "https://example.com:443"
	target := f.srv.Listener.Addr().String()
	cfg.Dial = func(ctx context.Context, network, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, network, target)
	}
	id, closer, err := NewIdentityFromConfig(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = closer.Close() }()
	if _, err := id.Identify(context.Background(), fxToken); err != nil {
		t.Fatalf("Identify = %v", err)
	}
	if proxied.Load() != 0 {
		t.Fatalf("the environment proxy was contacted %d times", proxied.Load())
	}
}

func TestInClusterConfigurationRequirements(t *testing.T) {
	isolateEnv(t)
	f := newFixture(t, goodAPI())
	good := func() *rest.Config { return f.config() }
	write := func(t *testing.T, path, content string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	cases := []struct {
		name string
		edit func(t *testing.T, c *rest.Config)
	}{
		{"nil", nil},
		{"http scheme", func(t *testing.T, c *rest.Config) { c.Host = strings.Replace(c.Host, "https://", "http://", 1) }},
		{"no scheme", func(t *testing.T, c *rest.Config) { c.Host = strings.TrimPrefix(c.Host, "https://") }},
		{"userinfo in host", func(t *testing.T, c *rest.Config) { c.Host = strings.Replace(c.Host, "https://", "https://u:p@", 1) }},
		{"empty host", func(t *testing.T, c *rest.Config) { c.Host = "" }},
		{"insecure", func(t *testing.T, c *rest.Config) { c.Insecure = true }},
		{"tls insecure", func(t *testing.T, c *rest.Config) { c.TLSClientConfig.Insecure = true }},
		{"no CA file", func(t *testing.T, c *rest.Config) { c.TLSClientConfig.CAFile = "" }},
		{"missing CA file", func(t *testing.T, c *rest.Config) { c.TLSClientConfig.CAFile = filepath.Join(t.TempDir(), "absent") }},
		{"empty CA file", func(t *testing.T, c *rest.Config) { write(t, c.TLSClientConfig.CAFile, "") }},
		{"garbage CA file", func(t *testing.T, c *rest.Config) { write(t, c.TLSClientConfig.CAFile, "not a certificate") }},
		{"CA data instead of file", func(t *testing.T, c *rest.Config) { c.TLSClientConfig.CAData = []byte("x") }},
		{"no token file", func(t *testing.T, c *rest.Config) { c.BearerTokenFile = "" }},
		{"missing token file", func(t *testing.T, c *rest.Config) { c.BearerTokenFile = filepath.Join(t.TempDir(), "absent") }},
		{"empty token file", func(t *testing.T, c *rest.Config) { write(t, c.BearerTokenFile, "") }},
		{"whitespace token file", func(t *testing.T, c *rest.Config) { write(t, c.BearerTokenFile, " \n\t") }},
		{"static token only", func(t *testing.T, c *rest.Config) { c.BearerToken, c.BearerTokenFile = "static", "" }},
		{"exec plugin", func(t *testing.T, c *rest.Config) {
			c.ExecProvider = &clientcmdapi.ExecConfig{APIVersion: "client.authentication.k8s.io/v1", Command: "true", InteractiveMode: clientcmdapi.NeverExecInteractiveMode}
		}},
		{"auth provider", func(t *testing.T, c *rest.Config) { c.AuthProvider = &clientcmdapi.AuthProviderConfig{Name: "x"} }},
		{"basic auth", func(t *testing.T, c *rest.Config) { c.Username, c.Password = "u", "p" }},
		{"impersonation", func(t *testing.T, c *rest.Config) { c.Impersonate.UserName = "x" }},
		{"client cert", func(t *testing.T, c *rest.Config) { c.TLSClientConfig.CertFile = "x" }},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			var cfg *rest.Config
			if c.edit != nil {
				cfg = good()
				c.edit(t, cfg)
			}
			api, err := NewAPIFromConfig(cfg)
			if !errors.Is(err, ErrClientConfig) || api != nil {
				t.Fatalf("api=%v err=%v: an unusable configuration must be refused with the fixed error", api, err)
			}
			if err != nil && (strings.Contains(err.Error(), "/") || strings.Contains(err.Error(), fxAPIToken)) {
				t.Fatalf("the error carries a path or credential: %v", err)
			}
		})
	}
	if _, err := NewAPIFromConfig(good()); err != nil {
		t.Fatalf("the control configuration must be accepted: %v", err)
	}
}

func TestInClusterLoaderFailureIsFixedAndPerformsNoNetwork(t *testing.T) {
	isolateEnv(t)
	var hits atomic.Int32
	srv := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { hits.Add(1) }))
	defer srv.Close()
	host, port, _ := net.SplitHostPort(srv.Listener.Addr().String())
	t.Setenv("KUBERNETES_SERVICE_HOST", host)
	t.Setenv("KUBERNETES_SERVICE_PORT", port)
	// The real loader reads fixed mounted paths, which do not exist on a test machine: it must fail, fixed.
	if _, _, err := NewInClusterIdentity(); !errors.Is(err, ErrNotInCluster) {
		t.Fatalf("err = %v, want ErrNotInCluster", err)
	}
	if hits.Load() != 0 {
		t.Fatalf("construction contacted the API %d times", hits.Load())
	}
	t.Setenv("KUBERNETES_SERVICE_HOST", "")
	if _, _, err := NewInClusterIdentity(); !errors.Is(err, ErrNotInCluster) {
		t.Fatalf("absent service environment: %v", err)
	}
}

func TestInClusterUsesTheEstablishedLoader(t *testing.T) {
	isolateEnv(t)
	f := newFixture(t, goodAPI())
	called := 0
	saved := inClusterConfig
	inClusterConfig = func() (*rest.Config, error) { called++; return f.config(), nil }
	defer func() { inClusterConfig = saved }()
	id, closer, err := NewInClusterIdentity()
	if err != nil || called != 1 {
		t.Fatalf("err=%v called=%d", err, called)
	}
	defer func() { _ = closer.Close() }()
	if got, err := id.Identify(context.Background(), fxToken); err != nil || got != wantIdentity {
		t.Fatalf("Identify = %+v %v", got, err)
	}
	inClusterConfig = func() (*rest.Config, error) { return nil, errors.New("secret path /var/x") }
	if _, _, err := NewInClusterIdentity(); !errors.Is(err, ErrNotInCluster) || strings.Contains(err.Error(), "/var") {
		t.Fatalf("a loader error must become the fixed error: %v", err)
	}
}

func TestInClusterBoundedIdentifierNeverGrantsAfterTheDeadline(t *testing.T) {
	late := identifierFunc(func(ctx context.Context, _ string) (Identity, error) {
		<-ctx.Done()
		return wantIdentity, nil // an inner result that arrives after the deadline
	})
	_, err := BoundedIdentifier{Inner: late, Timeout: 20 * time.Millisecond}.Identify(context.Background(), fxToken)
	if !errors.Is(err, ErrUnavailable) {
		t.Fatalf("err = %v", err)
	}
	if _, err := (BoundedIdentifier{}).Identify(context.Background(), fxToken); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("nil inner: %v", err)
	}
}

type identifierFunc func(context.Context, string) (Identity, error)

func (f identifierFunc) Identify(ctx context.Context, t string) (Identity, error) { return f(ctx, t) }

// otherCertServer starts a TLS server whose certificate is NOT the one httptest uses by default.
func otherCertServer(t *testing.T, h func(http.ResponseWriter, *http.Request)) *httptest.Server {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(7), Subject: pkix.Name{CommonName: "synthetic-other"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(time.Hour),
		KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		IPAddresses: []net.IP{net.ParseIP("127.0.0.1")}, BasicConstraintsValid: true,
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewUnstartedServer(http.HandlerFunc(h))
	srv.TLS = &tls.Config{Certificates: []tls.Certificate{{Certificate: [][]byte{der}, PrivateKey: key}}}
	srv.StartTLS()
	t.Cleanup(srv.Close)
	return srv
}
