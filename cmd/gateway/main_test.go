package main

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

const listenPrefix = "gateway listening on "

// syncBuffer is a goroutine-safe writer the tests poll.
type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(15 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}

func addrFrom(out string) string {
	line, _, ok := strings.Cut(out, "\n")
	if !ok || !strings.HasPrefix(line, listenPrefix) {
		return ""
	}
	return strings.TrimPrefix(line, listenPrefix)
}

func get(t *testing.T, addr, path string) int {
	t.Helper()
	c := &http.Client{Timeout: 10 * time.Second}
	resp, err := c.Get("http://" + addr + path)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = resp.Body.Close() }()
	_, _ = io.Copy(io.Discard, resp.Body)
	return resp.StatusCode
}

func TestRunMainServesThenExitsZeroOnCancellation(t *testing.T) {
	var out, errs syncBuffer
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan int, 1)
	go func() { done <- runMain(ctx, []string{"--listen", "127.0.0.1:0"}, &out, &errs) }()
	waitFor(t, "the startup line", func() bool { return addrFrom(out.String()) != "" })
	addr := addrFrom(out.String())
	if !strings.HasPrefix(addr, "127.0.0.1:") || strings.HasSuffix(addr, ":0") {
		t.Fatalf("startup address %q is not the actual loopback address", addr)
	}
	if got := get(t, addr, "/healthz"); got != 200 {
		t.Errorf("healthz = %d", got)
	}
	if got := get(t, addr, "/readyz"); got != 503 {
		t.Errorf("readyz = %d", got)
	}
	cancel()
	select {
	case code := <-done:
		if code != 0 {
			t.Fatalf("exit = %d, stderr %q", code, errs.String())
		}
	case <-time.After(15 * time.Second):
		t.Fatal("runMain did not return after cancellation")
	}
	if c, err := net.DialTimeout("tcp", addr, 2*time.Second); err == nil {
		_ = c.Close()
		t.Error("the listener is still open after exit")
	}
	if strings.Count(out.String(), "\n") != 1 || errs.String() != "" {
		t.Errorf("stdout %q, stderr %q; want exactly the startup line", out.String(), errs.String())
	}
}

func TestRunMainSupportsIPv6Loopback(t *testing.T) {
	probe, err := net.Listen("tcp", "[::1]:0")
	if err != nil {
		t.Fatalf("this host has no IPv6 loopback, so the IPv6 case cannot run: %v", err)
	}
	_ = probe.Close()
	var out, errs syncBuffer
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan int, 1)
	go func() { done <- runMain(ctx, []string{"--listen=[::1]:0"}, &out, &errs) }()
	waitFor(t, "the startup line", func() bool { return addrFrom(out.String()) != "" })
	if got := get(t, addrFrom(out.String()), "/healthz"); got != 200 {
		t.Errorf("healthz = %d", got)
	}
	cancel()
	if code := <-done; code != 0 {
		t.Fatalf("exit = %d, %q", code, errs.String())
	}
}

func TestRunMainRejectsConfigurationBeforeBindingWithExit2(t *testing.T) {
	cases := [][]string{
		{"--listen", "0.0.0.0:0"}, {"--listen", "[::]:0"}, {"--listen", "localhost:0"}, {"--listen", "10.1.2.3:0"},
		{"--listen", "127.0.0.1:99999"}, {"--listen", ""}, {"--listen"}, {"--bogus"}, {"positional"},
		{"--listen", "127.0.0.1:0", "extra"}, {"--upstream", "http://example.invalid"},
	}
	for _, args := range cases {
		var out, errs syncBuffer
		// A bounded context: if a rejected configuration wrongly started serving, the run ends
		// by timeout with exit 0 and the assertions below fail, instead of hanging the suite.
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		code := runMain(ctx, args, &out, &errs)
		cancel()
		if code != 2 {
			t.Errorf("%v: exit = %d, want 2", args, code)
		}
		if out.String() != "" {
			t.Errorf("%v: printed %q on stdout; a rejected configuration must print no startup line", args, out.String())
		}
		if errs.String() == "" {
			t.Errorf("%v: no diagnostic on stderr", args)
		}
	}
}

func TestRunMainHelpExitsZeroWithoutListening(t *testing.T) {
	for _, arg := range []string{"-h", "--help"} {
		var out, errs syncBuffer
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		code := runMain(ctx, []string{arg}, &out, &errs)
		cancel()
		if code != 0 {
			t.Errorf("%s: exit = %d", arg, code)
		}
		if out.String() != "" || !strings.Contains(errs.String(), "-listen") {
			t.Errorf("%s: stdout %q stderr %q", arg, out.String(), errs.String())
		}
	}
}

func TestRunMainOccupiedAddressExits1WithoutAStartupLine(t *testing.T) {
	held, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = held.Close() }()
	var out, errs syncBuffer
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	code := runMain(ctx, []string{"--listen", held.Addr().String()}, &out, &errs)
	if code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if out.String() != "" || !strings.Contains(errs.String(), "cannot listen") {
		t.Errorf("stdout %q stderr %q", out.String(), errs.String())
	}
}

type failingWriter struct{}

func (failingWriter) Write([]byte) (int, error) { return 0, errors.New("stdout closed") }

func TestRunMainFailsAndReleasesTheListenerWhenItCannotReportTheAddress(t *testing.T) {
	probe, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := probe.Addr().String()
	_ = probe.Close()
	var errs syncBuffer
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if code := runMain(ctx, []string{"--listen", addr}, failingWriter{}, &errs); code != 1 {
		t.Fatalf("exit = %d, want 1 (%q)", code, errs.String())
	}
	again, err := net.Listen("tcp", addr)
	if err != nil {
		t.Fatalf("the failed command kept the listener: %v", err)
	}
	_ = again.Close()
}

func TestRunMainExitsNonzeroWhenServingOrShutdownFails(t *testing.T) {
	real := serve
	t.Cleanup(func() { serve = real })
	for _, c := range []struct {
		name string
		err  error
		want int
	}{{"serve failure", errors.New("serve: boom"), 1}, {"shutdown failure", errors.New("graceful shutdown failed: deadline"), 1}, {"clean", nil, 0}} {
		serve = func(ctx context.Context, srv *http.Server, ln net.Listener, d time.Duration) error {
			_ = ln.Close()
			return c.err
		}
		var out, errs syncBuffer
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		code := runMain(ctx, []string{"--listen", "127.0.0.1:0"}, &out, &errs)
		cancel()
		if code != c.want {
			t.Errorf("%s: exit = %d, want %d (stderr %q)", c.name, code, c.want, errs.String())
		}
		if c.err != nil && !strings.Contains(errs.String(), c.err.Error()) {
			t.Errorf("%s: the error was not reported: %q", c.name, errs.String())
		}
	}
}

// ---- real binary, real signals ----

var (
	buildOnce sync.Once
	binPath   string
	buildErr  error
)

// gatewayBinary builds the command once into a private directory the test run owns.
func gatewayBinary(t *testing.T) string {
	t.Helper()
	buildOnce.Do(func() {
		dir, err := os.MkdirTemp("", "gateway-cmd-test-")
		if err != nil {
			buildErr = err
			return
		}
		binPath = filepath.Join(dir, "gateway")
		goTool, err := exec.LookPath("go")
		if err != nil {
			buildErr = fmt.Errorf("go tool not found: %w", err)
			return
		}
		out, err := exec.Command(goTool, "build", "-trimpath", "-o", binPath, ".").CombinedOutput()
		if err != nil {
			buildErr = fmt.Errorf("go build failed: %v: %s", err, out)
		}
	})
	if buildErr != nil {
		t.Fatalf("cannot build the gateway binary: %v", buildErr)
	}
	return binPath
}

func TestMain(m *testing.M) {
	code := m.Run()
	if binPath != "" {
		_ = os.RemoveAll(filepath.Dir(binPath))
	}
	os.Exit(code)
}

type child struct {
	cmd    *exec.Cmd
	stdout *syncBuffer
	stderr *syncBuffer
	exited chan error
}

// startChild runs the real binary with a minimal environment (plus extra) and owns it:
// the cleanup kills and waits for this one process only if the test left it running.
func startChild(t *testing.T, extraEnv []string, args ...string) *child {
	t.Helper()
	cmd := exec.Command(gatewayBinary(t), args...)
	cmd.Env = append([]string{"PATH=" + os.Getenv("PATH")}, extraEnv...)
	c := &child{cmd: cmd, stdout: &syncBuffer{}, stderr: &syncBuffer{}, exited: make(chan error, 1)}
	cmd.Stdout = c.stdout
	cmd.Stderr = c.stderr
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	go func() { c.exited <- cmd.Wait() }()
	t.Cleanup(func() {
		select {
		case err := <-c.exited:
			c.exited <- err
		default:
			_ = cmd.Process.Kill()
			select {
			case err := <-c.exited:
				c.exited <- err
			case <-time.After(10 * time.Second):
				t.Error("the child process could not be collected")
			}
		}
	})
	return c
}

func (c *child) wait(t *testing.T) (int, error) {
	t.Helper()
	select {
	case err := <-c.exited:
		c.exited <- err
		var ee *exec.ExitError
		if errors.As(err, &ee) {
			return ee.ExitCode(), nil
		}
		if err != nil {
			return -1, err
		}
		return 0, nil
	case <-time.After(20 * time.Second):
		t.Fatal("the child did not exit")
		return -1, nil
	}
}

func (c *child) addr(t *testing.T) string {
	t.Helper()
	waitFor(t, "the child's startup line", func() bool { return addrFrom(c.stdout.String()) != "" })
	return addrFrom(c.stdout.String())
}

func TestBinaryExitsZeroOnSIGINTAndSIGTERM(t *testing.T) {
	for _, sig := range []syscall.Signal{syscall.SIGINT, syscall.SIGTERM} {
		t.Run(sig.String(), func(t *testing.T) {
			c := startChild(t, nil, "--listen", "127.0.0.1:0")
			addr := c.addr(t)
			if got := get(t, addr, "/healthz"); got != 200 {
				t.Fatalf("healthz = %d", got)
			}
			if err := c.cmd.Process.Signal(sig); err != nil {
				t.Fatal(err)
			}
			code, err := c.wait(t)
			if err != nil || code != 0 {
				t.Fatalf("exit = %d (%v), stderr %q", code, err, c.stderr.String())
			}
			if conn, err := net.DialTimeout("tcp", addr, 2*time.Second); err == nil {
				_ = conn.Close()
				t.Error("the listener survived the process")
			}
			if c.stderr.String() != "" {
				t.Errorf("stderr after a clean shutdown: %q", c.stderr.String())
			}
		})
	}
}

func TestBinaryRefusesNonLoopbackAndBadConfigurationWithExit2(t *testing.T) {
	for _, args := range [][]string{{"--listen", "0.0.0.0:0"}, {"--listen", "[::]:0"}, {"--listen", "example.com:80"}, {"stray"}, {"--nope"}} {
		c := startChild(t, nil, args...)
		code, err := c.wait(t)
		if err != nil || code != 2 {
			t.Errorf("%v: exit = %d (%v)", args, code, err)
		}
		if c.stdout.String() != "" {
			t.Errorf("%v: startup output %q before refusing", args, c.stdout.String())
		}
	}
}

func TestBinaryHelpAndOccupiedAddress(t *testing.T) {
	c := startChild(t, nil, "--help")
	if code, err := c.wait(t); err != nil || code != 0 {
		t.Errorf("--help: exit = %d (%v)", code, err)
	}
	if c.stdout.String() != "" || !strings.Contains(c.stderr.String(), "-listen") {
		t.Errorf("--help: stdout %q stderr %q", c.stdout.String(), c.stderr.String())
	}
	held, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = held.Close() }()
	c = startChild(t, nil, "--listen", held.Addr().String())
	if code, err := c.wait(t); err != nil || code != 1 {
		t.Errorf("occupied: exit = %d (%v)", code, err)
	}
	if c.stdout.String() != "" {
		t.Errorf("occupied: printed a startup line %q", c.stdout.String())
	}
}

func TestBinaryIgnoresTheEnvironmentAndNeverEchoesInput(t *testing.T) {
	canaries := []string{"canary-bearer-value-0123", "canary-query-value-4567", "canary-body-value-8901", "canary-tenant-value-2345"}
	env := []string{"GATEWAY_LISTEN=0.0.0.0:1", "LISTEN=0.0.0.0:1", "PORT=1", "KUBECONFIG=/nonexistent/kubeconfig", "GATEWAY_UPSTREAM=http://upstream.invalid"}
	c := startChild(t, env, "--listen", "127.0.0.1:0")
	addr := c.addr(t)
	if !strings.HasPrefix(addr, "127.0.0.1:") {
		t.Fatalf("environment changed the bind address: %q", addr)
	}
	req, err := http.NewRequest("POST", "http://"+addr+"/v1/chat/completions?token="+canaries[1], strings.NewReader(`{"tenant":"`+canaries[2]+`"}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+canaries[0])
	req.Header.Set("X-Tenant", canaries[3])
	resp, err := (&http.Client{Timeout: 10 * time.Second}).Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != 503 || !strings.Contains(string(body), "identity_unavailable") {
		t.Fatalf("response = %d %q", resp.StatusCode, body)
	}
	if err := c.cmd.Process.Signal(syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	if code, err := c.wait(t); err != nil || code != 0 {
		t.Fatalf("exit = %d (%v)", code, err)
	}
	for _, text := range []string{c.stdout.String(), c.stderr.String(), string(body)} {
		for _, canary := range canaries {
			if strings.Contains(text, canary) {
				t.Errorf("%q leaked into %q", canary, text)
			}
		}
	}
	if !strings.HasPrefix(c.stdout.String(), listenPrefix) || strings.Count(c.stdout.String(), "\n") != 1 {
		t.Errorf("stdout = %q; want only the startup line", c.stdout.String())
	}
}

func TestBinaryStartupLineIsTheOnlyStdout(t *testing.T) {
	// The startup line is the only stdout and ends with a newline, so a reader can discover the port.
	c := startChild(t, nil, "--listen", "127.0.0.1:0")
	waitFor(t, "stdout", func() bool { return strings.HasSuffix(c.stdout.String(), "\n") })
	sc := bufio.NewScanner(strings.NewReader(c.stdout.String()))
	n := 0
	for sc.Scan() {
		n++
		if !strings.HasPrefix(sc.Text(), listenPrefix) {
			t.Errorf("unexpected stdout line %q", sc.Text())
		}
	}
	if n != 1 {
		t.Errorf("%d stdout lines, want 1", n)
	}
	if err := c.cmd.Process.Signal(syscall.SIGINT); err != nil {
		t.Fatal(err)
	}
	if code, err := c.wait(t); err != nil || code != 0 {
		t.Fatalf("exit = %d (%v)", code, err)
	}
}
