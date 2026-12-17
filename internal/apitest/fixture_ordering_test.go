package apitest

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/metrics"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

// Fixture ordering (P2-T1-F2).
//
// A test that prepares a Tenant fixture by calling TenantReconciler directly (tenantNS) has a second writer
// on the same objects as soon as a manager is running: the manager's Tenant controller watches every Tenant.
// Both read "not found" and both create, and one gets AlreadyExists (P2-T1-F1 run 50127288649 attempt 1, the
// terminating-Tenant case of the namespace-proof webhook test). The fix is an ordering rule: direct fixture
// reconciliation finishes BEFORE the watched manager starts. This file holds the helpers that rule needs and
// a controlled regression that shows the rule matters, without hoping the old race recurs.

// holdFinalizer is a test-owned finalizer. The Tenant controller removes its own finalizer once the owned
// namespace is gone; this one keeps a deleted Tenant Terminating, with its UID and deletionTimestamp
// observable, while the real manager processes the deletion. The fixture cleanup (registered when the Tenant
// was created, before any manager starts) removes every finalizer after the manager has stopped.
const holdFinalizer = "test.agentplane.io/terminating-hold"

// terminatingTenantHeld returns nil only while the Tenant exists with the expected UID, is being deleted and
// still carries the test-owned hold.
func terminatingTenantHeld(c client.Client, name string, uid types.UID) error {
	var tn v1alpha1.Tenant
	if err := c.Get(context.Background(), types.NamespacedName{Name: name}, &tn); err != nil {
		return fmt.Errorf("the Tenant is not observable any more: %w", err)
	}
	if tn.UID != uid {
		return fmt.Errorf("the Tenant uid is %s, want %s", tn.UID, uid)
	}
	if tn.DeletionTimestamp == nil {
		return errors.New("the Tenant has no deletionTimestamp")
	}
	for _, f := range tn.Finalizers {
		if f == holdFinalizer {
			return nil
		}
	}
	return fmt.Errorf("the test-owned hold is gone (finalizers %v)", tn.Finalizers)
}

// prepareForeignUIDTenant builds a Tenant namespace whose ownership label carries another uid. Direct
// reconciliation only: call it before a watched manager is started.
func (s *testSuite) prepareForeignUIDTenant(t *testing.T, c client.Client) *v1alpha1.Tenant {
	t.Helper()
	other := s.tenantNS(t, c)
	p := s.do(t, http.MethodPatch, "/api/v1/namespaces/"+other.Name, "application/merge-patch+json", "application/json",
		[]byte(`{"metadata":{"labels":{"`+controller.LabelTenantUID+`":"22222222-2222-2222-2222-222222222222"}}}`))
	if p.Code != http.StatusOK {
		t.Fatalf("patching: %d %s", p.Code, p.Body)
	}
	return other
}

// prepareTerminatingTenant builds a Tenant that is being deleted and held by the test-owned finalizer, next to
// the controller's own finalizer. Direct reconciliation only: call it before a watched manager is started.
func (s *testSuite) prepareTerminatingTenant(t *testing.T, c client.Client) *v1alpha1.Tenant {
	t.Helper()
	dying := s.tenantNS(t, c)
	finalizers := append(append([]string{}, dying.Finalizers...), holdFinalizer)
	body := `{"metadata":{"finalizers":[` + quoteAll(finalizers) + `]}}`
	if r := s.do(t, http.MethodPatch, tenantsPath+"/"+dying.Name, "application/merge-patch+json", "application/json", []byte(body)); r.Code != http.StatusOK {
		t.Fatalf("adding the hold: %d %s", r.Code, r.Body)
	}
	s.delete(t, tenantsPath+"/"+dying.Name)
	if err := terminatingTenantHeld(c, dying.Name, dying.UID); err != nil {
		t.Fatalf("the terminating fixture is not held: %v", err)
	}
	return dying
}

func quoteAll(ss []string) string {
	q := make([]string, len(ss))
	for i, s := range ss {
		q[i] = strconv.Quote(s)
	}
	return strings.Join(q, ",")
}

// namespaceProofFixtures are the Tenants of the namespace-proof webhook test, all prepared by direct
// reconciliation.
type namespaceProofFixtures struct {
	primary, foreignUID, terminating *v1alpha1.Tenant
}

// prepareNamespaceProofFixtures prepares every Tenant fixture of the namespace-proof test. Nothing may be
// watching Tenants while it runs: see the file comment.
func (s *testSuite) prepareNamespaceProofFixtures(t *testing.T, c client.Client) namespaceProofFixtures {
	t.Helper()
	return namespaceProofFixtures{primary: s.tenantNS(t, c), foreignUID: s.prepareForeignUIDTenant(t, c), terminating: s.prepareTerminatingTenant(t, c)}
}

// namespaceProofEnv is the namespace-proof test's whole setup: fixtures prepared directly, THEN the watched
// manager serving the webhook. Both the real test and the ordering regression use it, so the ordering the
// regression checks is the ordering the test runs.
type namespaceProofEnv struct {
	fx                namespaceProofFixtures
	id                string
	existingTenants   int
	reconcileBaseline float64
	// releaseDelete lets the manager's held DELETE of the terminating Tenant's namespace proceed. While it is
	// held the manager's single Tenant worker is blocked, so the other Tenants wait behind it.
	releaseDelete func()
}

// setupNamespaceProofEnv prepares the fixtures with the direct client and only then starts the manager over
// tap's transport, with the manager's DELETE of the terminating Tenant's namespace held (see the test that
// uses it for why). plain is the client for everything that is not direct fixture reconciliation.
func (s *testSuite) setupNamespaceProofEnv(t *testing.T, direct, plain client.Client, tap *orderingTap) namespaceProofEnv {
	t.Helper()
	fx := s.prepareNamespaceProofFixtures(t, direct)
	env := namespaceProofEnv{fx: fx, existingTenants: tenantCount(t, plain), reconcileBaseline: tenantReconcileTotal(t)}
	held, release := tap.holdNamespaceDelete(t, fx.terminating.Name)
	env.releaseDelete = release
	env.id = s.activateBudgetWebhookCfg(t, tap.wrap(s.cfg, "manager"), plain, fx.primary)
	select {
	case <-held:
	case <-time.After(30 * time.Second):
		t.Fatal("the manager never began deleting the terminating Tenant's namespace")
	}
	return env
}

// ---- an observing transport ----------------------------------------------------------------------------

type tapRecord struct {
	role, method, path string
	start, end         time.Time
	status             int
}

func (r tapRecord) write() bool { return r.method != http.MethodGet && r.method != http.MethodHead }

// childCreatePath matches the creation of a Tenant namespace or one of its generated children.
var childCreatePath = regexp.MustCompile(`^/(api/v1/namespaces|api/v1/namespaces/[^/]+/(limitranges|resourcequotas)|apis/networking\.k8s\.io/v1/namespaces/[^/]+/networkpolicies|apis/rbac\.authorization\.k8s\.io/v1/namespaces/[^/]+/(roles|rolebindings))$`)

type orderingTap struct {
	mu   sync.Mutex
	recs []tapRecord
	// gate, when set, makes a POST that creates a Tenant namespace or child wait until a second role has
	// arrived at the same path, so the forbidden overlap is produced deterministically.
	gate    *pairGate
	heldCh  chan string
	heldMu  sync.Mutex
	heldSet map[string]bool
	holds   []*deleteHold
}

func newOrderingTap() *orderingTap {
	return &orderingTap{heldCh: make(chan string, 64), heldSet: map[string]bool{}}
}

// pairGate holds a create until a second role reaches the same path, then opens for good (one shot): later
// requests pass at once, so a manager that must stop is never left waiting for a writer that is finished.
// A gated request also gives up when its own context ends, and after the timeout (a failed setup, never a pass).
type pairGate struct {
	mu       sync.Mutex
	roles    map[string]map[string]bool
	opened   chan struct{}
	timeout  time.Duration
	openOnce sync.Once
}

func newPairGate(timeout time.Duration) *pairGate {
	return &pairGate{roles: map[string]map[string]bool{}, opened: make(chan struct{}), timeout: timeout}
}

func (g *pairGate) arrive(ctx context.Context, path, role string) error {
	select {
	case <-g.opened:
		return nil
	default:
	}
	g.mu.Lock()
	if g.roles[path] == nil {
		g.roles[path] = map[string]bool{}
	}
	g.roles[path][role] = true
	if len(g.roles[path]) >= 2 {
		g.openOnce.Do(func() { close(g.opened) })
	}
	g.mu.Unlock()
	select {
	case <-g.opened:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	case <-time.After(g.timeout):
		return fmt.Errorf("gate: the other writer never reached %s within %v", path, g.timeout)
	}
}

// holdDelete makes the wrapped client's DELETE of one namespace wait until released (or its request ends).
// It models a real manager that is still working through a Tenant's deletion, deterministically.
type deleteHold struct {
	path    string
	held    chan struct{}
	release chan struct{}
	once    sync.Once
	heldOne sync.Once
}

func (o *orderingTap) wrap(cfg *rest.Config, role string) *rest.Config {
	c := rest.CopyConfig(cfg)
	c.Wrap(func(rt http.RoundTripper) http.RoundTripper {
		return roundTripFunc(func(req *http.Request) (*http.Response, error) {
			rec := tapRecord{role: role, method: req.Method, path: req.URL.Path, start: time.Now()}
			if o.gate != nil && req.Method == http.MethodPost && childCreatePath.MatchString(req.URL.Path) {
				o.heldMu.Lock()
				first := !o.heldSet[role]
				o.heldSet[role] = true
				o.heldMu.Unlock()
				if first {
					o.heldCh <- role
				}
				if err := o.gate.arrive(req.Context(), req.URL.Path, role); err != nil {
					rec.end = time.Now()
					o.add(rec)
					return nil, err
				}
			}
			if req.Method == http.MethodDelete {
				for _, h := range o.holds {
					if req.URL.Path == h.path {
						h.heldOne.Do(func() { close(h.held) })
						select {
						case <-h.release:
						case <-req.Context().Done():
							rec.end = time.Now()
							o.add(rec)
							return nil, req.Context().Err()
						}
					}
				}
			}
			resp, err := rt.RoundTrip(req)
			rec.end = time.Now()
			if resp != nil {
				rec.status = resp.StatusCode
			}
			o.add(rec)
			return resp, err
		})
	})
	return c
}

// holdNamespaceDelete returns a channel closed once the wrapped client has reached the DELETE of the namespace
// (the manager is then mid-deletion and the namespace is still active) and a release function. Release is also
// registered with t.Cleanup, which runs before the manager's own stop registered after it.
func (o *orderingTap) holdNamespaceDelete(t *testing.T, namespace string) (held <-chan struct{}, release func()) {
	t.Helper()
	h := &deleteHold{path: "/api/v1/namespaces/" + namespace, held: make(chan struct{}), release: make(chan struct{})}
	o.holds = append(o.holds, h)
	release = func() { h.once.Do(func() { close(h.release) }) }
	t.Cleanup(release)
	return h.held, release
}

func (o *orderingTap) add(r tapRecord) {
	o.mu.Lock()
	o.recs = append(o.recs, r)
	o.mu.Unlock()
}

func (o *orderingTap) records() []tapRecord {
	o.mu.Lock()
	defer o.mu.Unlock()
	return append([]tapRecord(nil), o.recs...)
}

func (o *orderingTap) waitHeld(t *testing.T, role string) {
	t.Helper()
	deadline := time.After(30 * time.Second)
	for {
		select {
		case r := <-o.heldCh:
			if r == role {
				return
			}
		case <-deadline:
			t.Fatalf("the %s writer never reached a gated create within 30s", role)
		}
	}
}

// span is the interval over which the direct reconciler was writing.
type span struct{ start, end time.Time }

func directSpan(recs []tapRecord) (span, bool) {
	var sp span
	found := false
	for _, r := range recs {
		if r.role != "direct" {
			continue
		}
		if !found || r.start.Before(sp.start) {
			sp.start = r.start
		}
		if !found || r.end.After(sp.end) {
			sp.end = r.end
		}
		found = true
	}
	return sp, found
}

// overlapViolations is the requirement under test: while fixtures are prepared directly, the watched manager
// must not write, and no create may be attempted by both writers. It returns each way the records break it.
func overlapViolations(recs []tapRecord) []string {
	var v []string
	if sp, ok := directSpan(recs); ok {
		for _, r := range recs {
			if r.role == "manager" && r.write() && r.start.Before(sp.end) && sp.start.Before(r.end) {
				v = append(v, fmt.Sprintf("manager %s %s overlapped the direct fixture reconciliation", r.method, r.path))
			}
		}
	}
	roles := map[string]map[string]bool{}
	for _, r := range recs {
		if r.method != http.MethodPost || !childCreatePath.MatchString(r.path) {
			continue
		}
		if roles[r.path] == nil {
			roles[r.path] = map[string]bool{}
		}
		roles[r.path][r.role] = true
		if r.status == http.StatusConflict {
			v = append(v, fmt.Sprintf("%s POST %s was answered 409 AlreadyExists", r.role, r.path))
		}
	}
	for p, rs := range roles {
		if len(rs) > 1 {
			v = append(v, "both writers attempted to create "+p)
		}
	}
	return v
}

// ---- tests -----------------------------------------------------------------------------------------------

// tenantReconcileTotal sums controller_runtime_reconcile_total for the tenant controller from the process-wide
// registry the managers share, so a baseline can be read before a manager starts.
func tenantReconcileTotal(t *testing.T) float64 {
	t.Helper()
	families, err := metrics.Registry.Gather()
	if err != nil {
		t.Fatal(err)
	}
	var sum float64
	for _, f := range families {
		if f.GetName() != "controller_runtime_reconcile_total" {
			continue
		}
		for _, m := range f.GetMetric() {
			for _, l := range m.GetLabel() {
				if l.GetName() == "controller" && l.GetValue() == "tenant" {
					sum += m.GetCounter().GetValue()
				}
			}
		}
	}
	return sum
}

func tenantCount(t *testing.T, c client.Client) int {
	t.Helper()
	var l v1alpha1.TenantList
	if err := c.List(context.Background(), &l); err != nil {
		t.Fatal(err)
	}
	return len(l.Items)
}

func TestFixturePreparationDoesNotOverlapWatchedReconciliation(t *testing.T) {
	defer guard(t)
	s := need(t)
	plain := s.typedClient(t)

	typedWith := func(t *testing.T, cfg *rest.Config) client.Client {
		t.Helper()
		scheme := plain.Scheme()
		c, err := client.New(cfg, client.Options{Scheme: scheme})
		if err != nil {
			t.Fatal(err)
		}
		return c
	}

	t.Run("corrected order: every fixture is prepared, then the watched manager starts", func(t *testing.T) {
		defer guard(t)
		tap := newOrderingTap()
		direct := typedWith(t, tap.wrap(s.cfg, "direct"))
		env := s.setupNamespaceProofEnv(t, direct, plain, tap)
		fx := env.fx
		env.releaseDelete() // this test does not need the held deletion; the manager's worker must be free to count every Tenant
		// The manager's initial list enqueues every existing Tenant once; wait until that many reconciles were counted.
		eventually(t, "the manager to reconcile the prepared Tenants", func() bool {
			return tenantReconcileTotal(t)-env.reconcileBaseline >= float64(env.existingTenants)
		})

		recs := tap.records()
		if v := overlapViolations(recs); len(v) != 0 {
			t.Fatalf("the corrected order still overlaps: %v", v)
		}
		sp, ok := directSpan(recs)
		if !ok {
			t.Fatal("no direct reconciliation was observed")
		}
		var first time.Time
		for _, r := range recs {
			if r.role == "manager" && (first.IsZero() || r.start.Before(first)) {
				first = r.start
			}
		}
		if first.IsZero() || first.Before(sp.end) {
			t.Errorf("the manager's first request (%v) is not after the last direct write (%v)", first, sp.end)
		}
		// The prepared objects are already complete: the manager creates nothing for them.
		for _, r := range recs {
			if r.role != "manager" || !r.write() || !strings.Contains(r.path, "/namespaces") {
				continue
			}
			for _, tn := range []*v1alpha1.Tenant{fx.primary, fx.foreignUID, fx.terminating} {
				if strings.Contains(r.path, "/namespaces/"+tn.Name+"/") && r.method == http.MethodPost && !strings.HasSuffix(r.path, "/events") {
					t.Errorf("the manager created %s for an already prepared Tenant", r.path)
				}
			}
		}
		// The terminating fixture is still observable while the real manager processed it.
		if err := terminatingTenantHeld(plain, fx.terminating.Name, fx.terminating.UID); err != nil {
			t.Errorf("the terminating fixture was lost while the manager ran: %v", err)
		}
	})

	t.Run("old order: the same checker rejects a manager started before the manual reconciliation", func(t *testing.T) {
		defer guard(t)
		tap := newOrderingTap()
		tap.gate = newPairGate(30 * time.Second)
		name := s.unique("ord-old")
		s.tenantFixture(t, plain, name) // created, not yet reconciled by anyone
		opts := testManagerOptions(t)
		s.startManagerCfg(t, tap.wrap(s.cfg, "manager"), opts)
		tap.waitHeld(t, "manager") // the manager is mid-create for the new Tenant

		direct := typedWith(t, tap.wrap(s.cfg, "direct"))
		done := make(chan error, 1)
		go func() {
			_, err := reconcileOnce(t, &controller.TenantReconciler{Client: direct}, name)
			done <- err
		}()
		select {
		case err := <-done: // released together; the loser's AlreadyExists is what the checker reports
			_ = err
		case <-time.After(45 * time.Second):
			t.Fatal("the direct reconciliation did not return")
		}
		v := overlapViolations(tap.records())
		if len(v) == 0 {
			t.Fatalf("the old order produced no violation; the control proves nothing. records: %v", tap.records())
		}
		var conflict bool
		for _, r := range tap.records() {
			if r.method == http.MethodPost && r.status == http.StatusConflict {
				conflict = true
			}
		}
		if !conflict {
			t.Errorf("no create was answered 409 AlreadyExists; violations: %v", v)
		}
		t.Logf("old order violations (expected): %v", v)
	})
}

func TestTerminatingTenantHoldIsObservableAndAnEarlyReleaseFailsThePrecondition(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	patchFinalizers := func(t *testing.T, name string, finalizers []string) {
		t.Helper()
		body := `{"metadata":{"finalizers":null}}`
		if finalizers != nil {
			body = `{"metadata":{"finalizers":[` + quoteAll(finalizers) + `]}}`
		}
		if r := s.do(t, http.MethodPatch, tenantsPath+"/"+name, "application/merge-patch+json", "application/json", []byte(body)); r.Code != http.StatusOK {
			t.Fatalf("patching finalizers: %d %s", r.Code, r.Body)
		}
	}

	t.Run("the hold keeps the Tenant observable after the controller's own finalizer goes", func(t *testing.T) {
		defer guard(t)
		dying := s.prepareTerminatingTenant(t, c)
		if err := terminatingTenantHeld(c, dying.Name, dying.UID); err != nil {
			t.Fatalf("the prepared fixture is not held: %v", err)
		}
		if err := terminatingTenantHeld(c, dying.Name, "00000000-0000-0000-0000-000000000000"); err == nil {
			t.Error("the check accepted another uid")
		}
		patchFinalizers(t, dying.Name, []string{holdFinalizer}) // the controller finishing its cleanup
		if err := terminatingTenantHeld(c, dying.Name, dying.UID); err != nil {
			t.Fatalf("the hold did not keep the Tenant observable: %v", err)
		}
	})

	t.Run("releasing only the hold, while the Tenant still terminates, fails the precondition", func(t *testing.T) {
		defer guard(t)
		dying := s.prepareTerminatingTenant(t, c)
		var current v1alpha1.Tenant
		if err := c.Get(context.Background(), types.NamespacedName{Name: dying.Name}, &current); err != nil {
			t.Fatal(err)
		}
		var controllerOnly []string
		for _, f := range current.Finalizers {
			if f != holdFinalizer {
				controllerOnly = append(controllerOnly, f)
			}
		}
		if len(controllerOnly) == 0 {
			t.Fatalf("setup: the controller's own finalizer is missing: %v", current.Finalizers)
		}
		patchFinalizers(t, dying.Name, controllerOnly) // the hold is released early; the controller's finalizer remains
		var tn v1alpha1.Tenant
		if err := c.Get(context.Background(), types.NamespacedName{Name: dying.Name}, &tn); err != nil || tn.DeletionTimestamp == nil {
			t.Fatalf("setup: the Tenant should still be terminating after losing only the hold: %v %v", err, tn.DeletionTimestamp)
		}
		if err := terminatingTenantHeld(c, dying.Name, dying.UID); err == nil {
			t.Fatal("the precondition passed although the hold was released")
		}
	})

	t.Run("releasing every finalizer removes the Tenant and fails the precondition", func(t *testing.T) {
		defer guard(t)
		dying := s.prepareTerminatingTenant(t, c)
		patchFinalizers(t, dying.Name, nil)
		if err := terminatingTenantHeld(c, dying.Name, dying.UID); err == nil {
			t.Fatal("the precondition still held after every finalizer was released")
		}
	})
}
