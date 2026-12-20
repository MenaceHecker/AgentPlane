package main

import (
	"context"
	"encoding/json"
	"encoding/pem"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"k8s.io/client-go/rest"

	"github.com/MenaceHecker/AgentPlane/internal/gateway"
)

// Synthetic values only. The fixture is a loopback TLS server; nothing contacts a real API or uses a real credential.
const (
	ns         = "team-a"
	agent      = "planner"
	callerTok  = "synthetic-caller-token-0001"
	serviceTok = "synthetic-gateway-api-token-0001"
)

func isolate(t *testing.T) {
	t.Helper()
	for _, k := range []string{"KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT", "KUBECONFIG", "HTTPS_PROXY", "https_proxy"} {
		t.Setenv(k, "")
	}
}

func TestInClusterModeWithoutConfigurationExits1BeforeBindOrAnnouncement(t *testing.T) {
	isolate(t)
	var out, errs syncBuffer
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	code := runMain(ctx, []string{"--listen", "127.0.0.1:0", "--identity-mode", "in-cluster"}, &out, &errs)
	if code != 1 {
		t.Fatalf("exit = %d, want 1 (stderr %q)", code, errs.String())
	}
	if out.String() != "" {
		t.Fatalf("a startup announcement was printed: %q", out.String())
	}
	if !strings.Contains(errs.String(), "in-cluster identity is not available") || strings.Contains(errs.String(), "/var/run") || strings.Contains(errs.String(), "KUBERNETES") {
		t.Fatalf("stderr must be the fixed nonsensitive message: %q", errs.String())
	}
}

func TestInClusterModeFactoryFailureNeverFallsBackToAnotherMode(t *testing.T) {
	isolate(t)
	saved := newInClusterHandler
	defer func() { newInClusterHandler = saved }()
	newInClusterHandler = func() (http.Handler, io.Closer, error) { return nil, nil, gateway.ErrClientConfig }
	var out, errs syncBuffer
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second) // bounded: a wrongly serving process ends instead of hanging
	defer cancel()
	code := runMain(ctx, []string{"--listen", "127.0.0.1:0", "--identity-mode=in-cluster"}, &out, &errs)
	if code != 1 || out.String() != "" {
		t.Fatalf("exit %d stdout %q", code, out.String())
	}
}

func TestInClusterModeRejectsUnknownModesWithExit2(t *testing.T) {
	for _, mode := range []string{"", "In-Cluster", "incluster", "kubeconfig", "unavailable,in-cluster", "fake", "none", " in-cluster", "in-cluster "} {
		var out, errs syncBuffer
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		code := runMain(ctx, []string{"--listen", "127.0.0.1:0", "--identity-mode", mode}, &out, &errs)
		cancel()
		if code != 2 || out.String() != "" || errs.String() == "" {
			t.Errorf("mode %q: exit %d stdout %q stderr %q", mode, code, out.String(), errs.String())
		}
	}
}

func TestInClusterModeHasNoEndpointTokenOrKubeconfigOptions(t *testing.T) {
	for _, args := range [][]string{
		{"--kubeconfig", "/x"}, {"--api-server", "https://x"}, {"--token-file", "/x"}, {"--ca-file", "/x"}, {"--insecure-skip-tls-verify"},
		{"--identity-mode", "in-cluster", "--kubeconfig", "/x"}, {"--identity-mode", "in-cluster", "--api-server", "https://127.0.0.1:1"},
	} {
		var out, errs syncBuffer
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		code := runMain(ctx, append([]string{"--listen", "127.0.0.1:0"}, args...), &out, &errs)
		cancel()
		if code != 2 || out.String() != "" {
			t.Errorf("%v: exit %d stdout %q", args, code, out.String())
		}
	}
}

// k8sFixture is a loopback TLS server speaking the minimum the identity stage needs. valid chooses whether the
// caller's TokenReview authenticates; the world otherwise is a fully consistent Tenant/Agent/ServiceAccount.
type k8sFixture struct {
	srv      *httptest.Server
	valid    atomic.Bool
	requests atomic.Int32
	closed   atomic.Int32
}

func newK8sFixture(t *testing.T) *k8sFixture {
	t.Helper()
	f := &k8sFixture{}
	f.valid.Store(true)
	obj := func(av, kind string, meta map[string]any, extra map[string]any) map[string]any {
		m := map[string]any{"apiVersion": av, "kind": kind, "metadata": meta}
		for k, v := range extra {
			m[k] = v
		}
		return m
	}
	labels := map[string]any{"agentplane.io/tenant": ns, "agentplane.io/tenant-uid": "uid-tenant", "agentplane.io/agent": agent, "agentplane.io/agent-uid": "uid-agent"}
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.requests.Add(1)
		w.Header().Set("Content-Type", "application/json")
		var v any
		switch r.URL.Path {
		case "/apis/authentication.k8s.io/v1/tokenreviews":
			body, _ := io.ReadAll(r.Body)
			ok := f.valid.Load() && strings.Contains(string(body), callerTok) && r.Header.Get("Authorization") == "Bearer "+serviceTok
			v = map[string]any{"apiVersion": "authentication.k8s.io/v1", "kind": "TokenReview", "status": map[string]any{
				"authenticated": ok, "audiences": []string{"agentplane-gateway"},
				"user": map[string]any{"username": "system:serviceaccount:" + ns + ":" + agent, "uid": "uid-sa"}}}
		case "/api/v1/namespaces/" + ns:
			v = obj("v1", "Namespace", map[string]any{"name": ns, "uid": "uid-ns", "labels": map[string]any{"agentplane.io/tenant": ns, "agentplane.io/tenant-uid": "uid-tenant"}}, map[string]any{"status": map[string]any{"phase": "Active"}})
		case "/apis/agentplane.io/v1alpha1/tenants/" + ns:
			v = obj("agentplane.io/v1alpha1", "Tenant", map[string]any{"name": ns, "uid": "uid-tenant"}, nil)
		case "/apis/agentplane.io/v1alpha1/namespaces/" + ns + "/agents/" + agent:
			v = obj("agentplane.io/v1alpha1", "Agent", map[string]any{"name": agent, "namespace": ns, "uid": "uid-agent"}, nil)
		case "/api/v1/namespaces/" + ns + "/serviceaccounts/" + agent:
			v = obj("v1", "ServiceAccount", map[string]any{"name": agent, "namespace": ns, "uid": "uid-sa", "labels": labels,
				"ownerReferences": []any{map[string]any{"apiVersion": "agentplane.io/v1alpha1", "kind": "Agent", "name": agent, "uid": "uid-agent", "controller": true}}}, nil)
		default:
			w.WriteHeader(http.StatusNotFound)
			return
		}
		_ = json.NewEncoder(w).Encode(v)
	})
	f.srv = httptest.NewUnstartedServer(handler)
	f.srv.Config.ConnState = func(_ net.Conn, s http.ConnState) {
		if s == http.StateClosed {
			f.closed.Add(1)
		}
	}
	f.srv.StartTLS()
	t.Cleanup(f.srv.Close)
	return f
}

func (f *k8sFixture) config(t *testing.T) *rest.Config {
	t.Helper()
	dir := t.TempDir()
	ca, tok := filepath.Join(dir, "ca.crt"), filepath.Join(dir, "token")
	if err := os.WriteFile(ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: f.srv.Certificate().Raw}), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(tok, []byte(serviceTok), 0o600); err != nil {
		t.Fatal(err)
	}
	return &rest.Config{Host: f.srv.URL, TLSClientConfig: rest.TLSClientConfig{CAFile: ca}, BearerTokenFile: tok}
}

type countingCloser struct {
	io.Closer
	n atomic.Int32
}

func (c *countingCloser) Close() error { c.n.Add(1); return c.Closer.Close() }

func post(t *testing.T, addr, route, bearer string) (int, string) {
	t.Helper()
	req, _ := http.NewRequest("POST", "http://"+addr+route, strings.NewReader(`{"model":"m"}`))
	if bearer != "" {
		req.Header.Set("Authorization", "Bearer "+bearer)
	}
	resp, err := (&http.Client{Timeout: 10 * time.Second}).Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = resp.Body.Close() }()
	b, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(b)
}

func TestInClusterModeServesTheIdentityStageThroughTheRealClientAndClosesIt(t *testing.T) {
	isolate(t)
	f := newK8sFixture(t)
	var closer *countingCloser
	saved := newInClusterHandler
	defer func() { newInClusterHandler = saved }()
	newInClusterHandler = func() (http.Handler, io.Closer, error) {
		h, c, err := gateway.NewHandlerFromConfig(f.config(t))
		if err != nil {
			return nil, nil, err
		}
		closer = &countingCloser{Closer: c}
		return h, closer, nil
	}
	var out, errs syncBuffer
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan int, 1)
	go func() {
		done <- runMain(ctx, []string{"--listen", "127.0.0.1:0", "--identity-mode", "in-cluster"}, &out, &errs)
	}()
	waitFor(t, "the startup line", func() bool { return addrFrom(out.String()) != "" })
	addr := addrFrom(out.String())

	status, body := post(t, addr, "/v1/chat/completions", callerTok)
	if status != 503 || !strings.Contains(body, `"audit_unavailable"`) {
		t.Fatalf("valid mapped identity = %d %s, want 503 audit_unavailable", status, body)
	}
	if status, body = post(t, addr, "/v1/tools/search", callerTok); status != 503 || !strings.Contains(body, `"audit_unavailable"`) {
		t.Fatalf("tool route = %d %s", status, body)
	}
	if status, body = post(t, addr, "/v1/chat/completions", "some-other-token"); status != 401 || !strings.Contains(body, `"unauthenticated"`) {
		t.Fatalf("rejected credential = %d %s, want 401", status, body)
	}
	if status, _ = post(t, addr, "/v1/chat/completions", ""); status != 401 {
		t.Fatalf("no credential = %d", status)
	}
	before := f.requests.Load()
	post(t, addr, "/v1/chat/completions", "bad token with spaces")
	if f.requests.Load() != before {
		t.Fatal("a malformed credential reached the API")
	}
	if got := get(t, addr, "/readyz"); got != 503 {
		t.Fatalf("readyz = %d, must stay 503 in in-cluster mode", got)
	}
	for _, text := range []string{body, out.String(), errs.String()} {
		for _, secret := range []string{callerTok, serviceTok, "uid-sa", "uid-agent", "uid-tenant"} {
			if strings.Contains(text, secret) {
				t.Errorf("%q leaked", secret)
			}
		}
	}
	// A later valid-looking token whose review fails closes the loop: the fixture no longer authenticates.
	f.valid.Store(false)
	if status, _ = post(t, addr, "/v1/chat/completions", callerTok); status != 401 {
		t.Fatalf("after revocation = %d, want 401 (no gateway cache)", status)
	}

	cancel()
	select {
	case code := <-done:
		if code != 0 {
			t.Fatalf("exit = %d, stderr %q", code, errs.String())
		}
	case <-time.After(15 * time.Second):
		t.Fatal("runMain did not return")
	}
	if closer == nil || closer.n.Load() != 1 {
		t.Fatalf("the owned client was not closed exactly once")
	}
	deadline := time.Now().Add(3 * time.Second)
	for f.closed.Load() == 0 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if f.closed.Load() == 0 {
		t.Fatal("the owned idle API connection was not released when serving ended")
	}
}

func TestBinaryDefaultAndExplicitUnavailableModeNeedNoKubernetes(t *testing.T) {
	for _, args := range [][]string{{"--listen", "127.0.0.1:0"}, {"--listen", "127.0.0.1:0", "--identity-mode", "unavailable"}} {
		// KUBERNETES_* point at a closed loopback port: any discovery or connection attempt would be visible.
		c := startChild(t, []string{"KUBERNETES_SERVICE_HOST=127.0.0.1", "KUBERNETES_SERVICE_PORT=1", "KUBECONFIG=/nonexistent"}, args...)
		addr := c.addr(t)
		status, body := post(t, addr, "/v1/chat/completions", "synthetic-credential")
		if status != 503 || !strings.Contains(body, `"identity_unavailable"`) {
			t.Fatalf("%v: %d %s", args, status, body)
		}
		if got := get(t, addr, "/readyz"); got != 503 {
			t.Fatalf("readyz = %d", got)
		}
		if err := c.cmd.Process.Signal(syscall.SIGTERM); err != nil {
			t.Fatal(err)
		}
		if code, err := c.wait(t); err != nil || code != 0 {
			t.Fatalf("exit = %d (%v)", code, err)
		}
		if c.stderr.String() != "" {
			t.Fatalf("stderr = %q", c.stderr.String())
		}
	}
}

func TestBinaryInClusterModeWithoutMountedConfigurationExits1AndInvalidModeExits2(t *testing.T) {
	c := startChild(t, nil, "--listen", "127.0.0.1:0", "--identity-mode", "in-cluster")
	code, err := c.wait(t)
	if err != nil || code != 1 {
		t.Fatalf("exit = %d (%v), stderr %q", code, err, c.stderr.String())
	}
	if c.stdout.String() != "" || strings.Contains(c.stderr.String(), "/var/run") {
		t.Fatalf("stdout %q stderr %q", c.stdout.String(), c.stderr.String())
	}
	c = startChild(t, nil, "--identity-mode", "bogus")
	if code, err = c.wait(t); err != nil || code != 2 || c.stdout.String() != "" {
		t.Fatalf("exit = %d (%v) stdout %q", code, err, c.stdout.String())
	}
}
