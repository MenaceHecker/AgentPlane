package apitest

import (
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"
	"time"

	"github.com/go-logr/logr"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/rest"
	ctrl "sigs.k8s.io/controller-runtime"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/manager"
	"github.com/MenaceHecker/AgentPlane/internal/webhook"
)

// Manager startup tests: they use only the rest.Config of the disposable envtest API server.

// startManager runs manager.Run in a goroutine. Cancellation and the wait for Run to return are
// registered before the manager starts, and a Run error after a clean cancel fails the test.
func (s *testSuite) startManager(t *testing.T, opts manager.Options) (cancel func() error) {
	t.Helper()
	return s.startManagerCfg(t, s.cfg, opts)
}

// startManagerCfg is startManager for an explicit rest.Config, so a test can run several managers against
// the same API server with different client transports (the election tests wrap each one with a probe).
//
// beforeStop functions run inside the manager's own cleanup, immediately before it is cancelled, so a test that
// holds one of the manager's requests (see orderingTap) releases it while the manager is still running, on every
// path, including a test that fails after the manager started.
func (s *testSuite) startManagerCfg(t *testing.T, cfg *rest.Config, opts manager.Options, beforeStop ...func()) (cancel func() error) {
	t.Helper()
	ctrl.SetLogger(logr.Discard())
	ctx, stop := context.WithCancel(context.Background())
	done := make(chan error, 1)
	stopped := false
	cancel = func() error {
		if stopped {
			return nil
		}
		stopped = true
		stop()
		select {
		case err := <-done:
			return err
		case <-time.After(30 * time.Second):
			return errors.New("the manager did not stop within 30s of cancellation")
		}
	}
	t.Cleanup(func() {
		for _, f := range beforeStop {
			f()
		}
		if err := cancel(); err != nil {
			t.Errorf("stopping the manager: %v", err)
		}
	})
	go func() { done <- manager.Run(ctx, cfg, opts) }()
	return cancel
}

// testManagerOptions are loopback endpoints plus the test-only switch that lets the suite build many
// managers in one process (see manager.Options.SkipControllerNameValidation).
func testManagerOptions(t *testing.T) manager.Options {
	t.Helper()
	eps := selectLoopbackEndpoints(t, 2) // metrics and health together, distinct, never the webhook port
	return withSkip(manager.Options{MetricsAddr: eps[0], HealthAddr: eps[1]})
}

// withSkip also turns leader election off: the many existing single-manager tests do not elect (the election
// itself is covered by manager_leader_election_test.go). The switch is in-process only; the command has none.
func withSkip(o manager.Options) manager.Options {
	o.SkipControllerNameValidation = true
	o.DisableLeaderElection = true
	return o
}

func httpGetStatus(addr, path string) (int, error) {
	c := &http.Client{Timeout: 2 * time.Second}
	resp, err := c.Get("http://" + addr + path)
	if err != nil {
		return 0, err
	}
	defer func() { _ = resp.Body.Close() }()
	_, _ = io.Copy(io.Discard, resp.Body)
	return resp.StatusCode, nil
}

func waitForStatus(t *testing.T, addr, path string, want int) {
	t.Helper()
	deadline := time.Now().Add(20 * time.Second)
	var last string
	for time.Now().Before(deadline) {
		code, err := httpGetStatus(addr, path)
		if err == nil && code == want {
			return
		}
		last = "error " + errString(err) + " code " + strconv.Itoa(code)
		time.Sleep(100 * time.Millisecond)
	}
	t.Fatalf("GET http://%s%s never returned %d within 20s (last: %s)", addr, path, want, last)
}

func errString(err error) string {
	if err == nil {
		return "<nil>"
	}
	return err.Error()
}

func TestManagerServesHealthAndReadinessOnLoopbackAndStopsCleanly(t *testing.T) {
	defer guard(t)
	s := need(t)
	opts := testManagerOptions(t)
	cancel := s.startManager(t, opts)

	waitForStatus(t, opts.HealthAddr, "/healthz", http.StatusOK)
	waitForStatus(t, opts.HealthAddr, "/readyz", http.StatusOK)
	waitForStatus(t, opts.MetricsAddr, "/metrics", http.StatusOK)

	if err := cancel(); err != nil {
		t.Fatalf("a cancelled manager must return nil, got: %v", err)
	}
	for _, a := range []string{opts.HealthAddr, opts.MetricsAddr} {
		if c, err := net.DialTimeout("tcp", a, time.Second); err == nil {
			_ = c.Close()
			t.Errorf("%s still accepts connections after the manager stopped", a)
		}
	}
}

// With the Tenant and Agent controllers registered, an Agent outside a Tenant namespace is only
// reported: its status says why, and it gets no namespace, no children and no Lease (leader election
// is off). Its spec is untouched.
func TestManagerAgentOutsideATenantNamespaceIsOnlyReportedAndCreatesNothing(t *testing.T) {
	defer guard(t)
	s := need(t)
	opts := testManagerOptions(t)
	s.startManager(t, opts)
	waitForStatus(t, opts.HealthAddr, "/readyz", http.StatusOK)

	name := s.unique("agent-untouched")
	created := requireCreated(t, s.createAgent(t, "default", validAgent(name)))
	gen, _ := dig(created, "metadata", "generation")
	time.Sleep(3 * time.Second) // long enough for any reconciler to have acted

	got := decode(t, s.get(t, agentsPath("default")+"/"+name).Body)
	if v, _ := dig(got, "metadata", "generation"); toString(v) != toString(gen) {
		t.Errorf("the Agent's spec generation changed (%v -> %v)", gen, v)
	}
	if f, ok := dig(got, "metadata", "finalizers"); ok {
		t.Errorf("finalizers appeared on the Agent: %v", f)
	}
	conds, _ := dig(got, "status", "conditions")
	found := false
	for _, c := range conds.([]any) {
		m := c.(map[string]any)
		if m["type"] == "Reconciled" {
			found = true
			if m["status"] != "False" || m["reason"] != "NamespaceNotManaged" {
				t.Errorf("Reconciled = %v/%v, want False/NamespaceNotManaged", m["status"], m["reason"])
			}
		}
	}
	if !found {
		t.Errorf("no Reconciled condition: %v", got["status"])
	}
	// Leader election is off: no Lease other than the API server's own identity leases (those carry
	// the apiserver.kubernetes.io/identity label and exist with or without a manager).
	leases := decode(t, s.get(t, "/apis/coordination.k8s.io/v1/leases").Body)
	items, _ := leases["items"].([]any)
	for _, it := range items {
		m := it.(map[string]any)
		if id, _ := dig(m, "metadata", "labels", "apiserver.kubernetes.io/identity"); id != "kube-apiserver" {
			n, _ := dig(m, "metadata", "name")
			t.Errorf("a Lease that is not an API-server identity lease exists (%v) although leader election is off", n)
		}
	}
	if r := s.get(t, "/api/v1/namespaces/"+name); r.Code != http.StatusNotFound {
		t.Errorf("a namespace named after the Agent exists (%d); only a Tenant creates namespaces", r.Code)
	}
	for _, p := range []string{"/apis/apps/v1/namespaces/default/deployments/" + name, "/api/v1/namespaces/default/services/" + name, "/api/v1/namespaces/default/serviceaccounts/" + name} {
		if r := s.get(t, p); r.Code != http.StatusNotFound {
			t.Errorf("%s exists (%d) although the namespace is not a Tenant namespace", p, r.Code)
		}
	}
}

func TestManagerFailsWhenAnEndpointPortIsAlreadyInUse(t *testing.T) {
	defer guard(t)
	s := need(t)
	busy, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = busy.Close() }()
	ctrl.SetLogger(logr.Discard())
	ctx, stop := context.WithTimeout(context.Background(), 30*time.Second)
	defer stop()
	done := make(chan error, 1)
	go func() {
		done <- manager.Run(ctx, s.cfg, withSkip(manager.Options{MetricsAddr: selectLoopbackEndpoints(t, 1, busy.Addr().String())[0], HealthAddr: busy.Addr().String()}))
	}()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("Run returned nil although the health port was already in use")
		}
	case <-time.After(30 * time.Second):
		t.Fatal("Run neither failed nor returned within 30s with a busy health port")
	}
}

func TestManagerRefusesBadAddressesWithoutStarting(t *testing.T) {
	defer guard(t)
	s := need(t)
	free := selectLoopbackEndpoints(t, 2)
	for _, o := range []manager.Options{
		{MetricsAddr: "0.0.0.0:8082", HealthAddr: free[0], DisableLeaderElection: true},
		{MetricsAddr: free[1], HealthAddr: "not an address", DisableLeaderElection: true},
	} {
		if err := manager.Run(context.Background(), s.cfg, o); err == nil {
			t.Errorf("Run accepted %+v", o)
		}
	}
	same := selectLoopbackEndpoints(t, 1)[0] // deliberately used twice: the identical-address refusal is the point
	if err := manager.Run(context.Background(), s.cfg, manager.Options{MetricsAddr: same, HealthAddr: same, DisableLeaderElection: true}); err == nil {
		t.Error("Run accepted identical metrics and health addresses")
	}
}

func TestManagerSchemeRecognizesTheServedCRDKinds(t *testing.T) {
	defer guard(t)
	s := need(t)
	mgr, err := manager.New(s.cfg, testManagerOptions(t))
	if err != nil {
		t.Fatal(err)
	}
	for _, kind := range []string{"Tenant", "Agent"} {
		gvks, _, err := mgr.GetScheme().ObjectKinds(mustObject(kind))
		if err != nil || len(gvks) != 1 || gvks[0].Group != "agentplane.io" || gvks[0].Version != "v1alpha1" {
			t.Errorf("%s: %v %v", kind, gvks, err)
		}
	}
}

func mustObject(kind string) runtime.Object {
	switch kind {
	case "Tenant":
		return &v1alpha1.Tenant{}
	default:
		return &v1alpha1.Agent{}
	}
}

// Production keeps controller-runtime's duplicate-name check: without the test-only switch, a second
// manager in the same process cannot register another "tenant" controller. (If an earlier run in this
// process already registered the name, the first call fails too; either way the second must fail.)
func TestManagerKeepsControllerNameValidationUnlessAskedOtherwise(t *testing.T) {
	defer guard(t)
	s := need(t)
	plain := func() manager.Options {
		eps := selectLoopbackEndpoints(t, 2)
		return manager.Options{MetricsAddr: eps[0], HealthAddr: eps[1], DisableLeaderElection: true}
	}
	_, _ = manager.New(s.cfg, plain())
	if _, err := manager.New(s.cfg, plain()); err == nil {
		t.Fatal("a second manager registered a duplicate controller name; production name validation is off")
	}
	// The explicit test-only switch still works.
	if _, err := manager.New(s.cfg, testManagerOptions(t)); err != nil {
		t.Fatalf("with the switch set, building another manager must work: %v", err)
	}
}

// The Agent budget webhook is registered only when an explicit address and certificate directory are
// given. (Building the manager needs an API server for its REST mapping, hence envtest.)
func TestTheAgentWebhookIsRegisteredOnlyWhenAskedFor(t *testing.T) {
	defer guard(t)
	s := need(t)
	route := func(o manager.Options) string {
		mgr, err := manager.New(s.cfg, withSkip(o))
		if err != nil {
			t.Fatalf("New: %v", err)
		}
		req := httptest.NewRequest(http.MethodPost, "https://127.0.0.1"+webhook.AgentPath, nil)
		mux := mgr.GetWebhookServer().WebhookMux()
		if mux == nil { // nothing was ever registered on the server
			return ""
		}
		_, pattern := mux.Handler(req)
		return pattern
	}
	eps := selectLoopbackEndpoints(t, 5)
	off := manager.Options{MetricsAddr: eps[0], HealthAddr: eps[1]}
	if got := route(off); got != "" {
		t.Errorf("by default %q is routed (pattern %q); no webhook may be registered", webhook.AgentPath, got)
	}
	on := manager.Options{MetricsAddr: eps[2], HealthAddr: eps[3], WebhookAddr: eps[4], WebhookCertDir: t.TempDir()}
	if got := route(on); got != webhook.AgentPath {
		t.Errorf("with the webhook configured the route is %q, want %q", got, webhook.AgentPath)
	}
}
