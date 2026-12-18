package apitest

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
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
func (s *testSuite) setupNamespaceProofEnv(t *testing.T, direct, plain client.Client, tap *orderingTap, extraBeforeStop ...func()) namespaceProofEnv {
	t.Helper()
	fx := s.prepareNamespaceProofFixtures(t, direct)
	env := namespaceProofEnv{fx: fx, existingTenants: tenantCount(t, plain), reconcileBaseline: tenantReconcileTotal(t)}
	held, release := tap.holdNamespaceDelete(t, fx.terminating.Name)
	env.releaseDelete = release
	// release also runs inside the manager's own stop, before it is cancelled (see holdNamespaceDelete).
	env.id = s.activateBudgetWebhookCfg(t, tap.wrap(s.cfg, "manager"), plain, fx.primary, append([]func(){release}, extraBeforeStop...)...)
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
	// object identifies WHICH object a create concerned ("path#name", from the API server's answer: the created
	// object's metadata.name, or the name in a 409 AlreadyExists), so two creates are only the same create when
	// they are for the same object. Empty when the answer carried no name.
	object string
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
	// changed is closed and replaced whenever a record is added, so waiters block on an event, not a poll.
	changed chan struct{}
	// delays withholds the RECORDING of a role's completed namespace create for one named object (the request
	// itself has already been answered), modelling a response that is observed late.
	delays []*observationDelay
	// managerAfterDirect, when set to a namespace name, makes the manager's create of that namespace wait until the
	// direct reconciler's create of it has completed and been recorded. The manager then deterministically loses
	// (409 AlreadyExists), so withholding ITS recording hides the only evidence of the collision.
	managerAfterDirect string
}

// observationDelay holds the recording of one role's completed create of one namespace until released.
type observationDelay struct {
	role, name string
	release    chan struct{}
	once       sync.Once
}

func newOrderingTap() *orderingTap {
	return &orderingTap{heldCh: make(chan string, 64), heldSet: map[string]bool{}, changed: make(chan struct{})}
}

// delayObservation withholds the role's recording of its completed create of the namespace "name" until the
// returned release function is called (also registered with t.Cleanup).
func (o *orderingTap) delayObservation(t *testing.T, role, name string) (release func()) {
	t.Helper()
	d := &observationDelay{role: role, name: name, release: make(chan struct{})}
	o.delays = append(o.delays, d)
	release = func() { d.once.Do(func() { close(d.release) }) }
	t.Cleanup(release)
	return release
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
	path     string
	held     chan struct{}
	release  chan struct{}
	once     sync.Once
	heldOne  sync.Once
	released atomic.Bool
}

// holdReleased reports whether the hold on the DELETE of the namespace has been released.
func (o *orderingTap) holdReleased(namespace string) bool {
	for _, h := range o.holds {
		if h.path == "/api/v1/namespaces/"+namespace {
			return h.released.Load()
		}
	}
	return false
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
				if role == "manager" && o.managerAfterDirect != "" && req.URL.Path == "/api/v1/namespaces" {
					want := "/api/v1/namespaces#" + o.managerAfterDirect
					if err := o.waitForCtx(req.Context(), 30*time.Second, "the direct create of "+want+" to be recorded", func(recs []tapRecord) bool {
						for _, r := range recs {
							if r.role == "direct" && r.method == http.MethodPost && r.object == want {
								return true
							}
						}
						return false
					}); err != nil {
						rec.end = time.Now()
						o.add(rec)
						return nil, err
					}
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
				if req.Method == http.MethodPost && childCreatePath.MatchString(req.URL.Path) {
					rec.object = createdObject(req.URL.Path, resp)
				}
			}
			for _, d := range o.delays {
				if d.role == role && rec.object == "/api/v1/namespaces#"+d.name {
					select {
					case <-d.release:
					case <-req.Context().Done():
					}
				}
			}
			o.add(rec)
			return resp, err
		})
	})
	return c
}

// holdNamespaceDelete returns a channel closed once the wrapped client has reached the DELETE of the namespace
// (the manager is then mid-deletion and the namespace is still active) and a release function.
//
// Release is registered with t.Cleanup only as a LAST-RESORT fallback: t.Cleanup runs last-registered first, so
// this one runs AFTER the manager's own stop. The ordering that matters is set by the caller passing release
// to the manager as a beforeStop function, which runs inside the manager's cleanup and releases the held
// request while the manager is still running. If both were missed, the held request still ends when the
// manager's context is cancelled (the hold selects on the request context), so nothing can block shutdown.
func (o *orderingTap) holdNamespaceDelete(t *testing.T, namespace string) (held <-chan struct{}, release func()) {
	t.Helper()
	h := &deleteHold{path: "/api/v1/namespaces/" + namespace, held: make(chan struct{}), release: make(chan struct{})}
	o.holds = append(o.holds, h)
	release = func() { h.once.Do(func() { h.released.Store(true); close(h.release) }) }
	t.Cleanup(release)
	return h.held, release
}

func (o *orderingTap) add(r tapRecord) {
	o.mu.Lock()
	o.recs = append(o.recs, r)
	close(o.changed)
	o.changed = make(chan struct{})
	o.mu.Unlock()
}

// waitFor blocks until pred holds for the records so far, waking on each new record, and fails after the timeout.
func (o *orderingTap) waitFor(timeout time.Duration, what string, pred func([]tapRecord) bool) error {
	return o.waitForCtx(context.Background(), timeout, what, pred)
}

// waitForCtx is waitFor that also gives up when ctx ends.
func (o *orderingTap) waitForCtx(ctx context.Context, timeout time.Duration, what string, pred func([]tapRecord) bool) error {
	deadline := time.After(timeout)
	for {
		o.mu.Lock()
		recs := append([]tapRecord(nil), o.recs...)
		ch := o.changed
		o.mu.Unlock()
		if pred(recs) {
			return nil
		}
		select {
		case <-ch:
		case <-ctx.Done():
			return ctx.Err()
		case <-deadline:
			return fmt.Errorf("timed out after %v waiting for %s", timeout, what)
		}
	}
}

// createdObject names the object a create answered with: metadata.name of the created object (201) or
// details.name of a 409 AlreadyExists, restoring the response body for the caller.
func createdObject(path string, resp *http.Response) string {
	if resp.Body == nil {
		return ""
	}
	b, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	_ = resp.Body.Close()
	resp.Body = io.NopCloser(bytes.NewReader(b))
	if err != nil {
		return ""
	}
	name := objectName(b)
	if name == "" {
		return ""
	}
	return path + "#" + name
}

// objectName reads the name out of an API answer in either encoding client-go may use: JSON, or protobuf for the
// built-in types the Tenant controller creates. A created object yields its metadata.name, a 409 Status its
// details.name.
func objectName(b []byte) string {
	var v struct {
		Metadata struct {
			Name string `json:"name"`
		} `json:"metadata"`
		Details struct {
			Name string `json:"name"`
		} `json:"details"`
	}
	if json.Unmarshal(b, &v) == nil {
		if v.Metadata.Name != "" {
			return v.Metadata.Name
		}
		if v.Details.Name != "" {
			return v.Details.Name
		}
	}
	obj, _, err := clientgoscheme.Codecs.UniversalDeserializer().Decode(b, nil, nil)
	if err != nil {
		return ""
	}
	if st, ok := obj.(*metav1.Status); ok {
		if st.Details != nil {
			return st.Details.Name
		}
		return ""
	}
	if m, err := meta.Accessor(obj); err == nil {
		return m.GetName()
	}
	return ""
}

// bothCompleted reports whether each role has a completed (answered and recorded) create of the object.
func bothCompleted(recs []tapRecord, object string) bool {
	seen := map[string]bool{}
	for _, r := range recs {
		if r.method == http.MethodPost && r.object == object {
			seen[r.role] = true
		}
	}
	return seen["manager"] && seen["direct"]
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
	// Creates are compared per OBJECT, not per collection: two Tenants' namespaces share one POST path.
	roles := map[string]map[string]bool{}
	for _, r := range recs {
		if r.method != http.MethodPost || !childCreatePath.MatchString(r.path) || r.object == "" {
			continue
		}
		if roles[r.object] == nil {
			roles[r.object] = map[string]bool{}
		}
		roles[r.object][r.role] = true
		if r.status == http.StatusConflict {
			v = append(v, fmt.Sprintf("%s create of %s was answered 409 AlreadyExists", r.role, r.object))
		}
	}
	for obj, rs := range roles {
		if len(rs) > 1 {
			v = append(v, "both writers attempted to create "+obj)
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
		// The tenant controller counts every reconcile it completes, for every Tenant, and nothing identifies WHICH
		// Tenant a count belongs to. So this proves controller activity (at least as many reconciles as Tenants
		// existed when it started), not that each prepared Tenant was reconciled; the assertions below are about
		// what the manager wrote while that activity was observed.
		eventually(t, "the tenant controller to have completed as many reconciles as there were Tenants (aggregate activity)", func() bool {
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
		s.runOldOrderControl(t, plain, typedWith, false)
	})

	t.Run("old order, with the manager's answer observed only after direct reconciliation finished", func(t *testing.T) {
		defer guard(t)
		s.runOldOrderControl(t, plain, typedWith, true)
	})
}

// runOldOrderControl reproduces the forbidden order on purpose: a manager is started over a tenant that nothing
// has reconciled, the manager is held at its first create of that Tenant's namespace, and the direct reconciler
// is then run, so both writers create the same object and one is answered 409 AlreadyExists.
//
// The records are inspected only after BOTH writers' creates of that one object have been recorded: the
// manager's answer is recorded when it returns through the transport, which can be later than the direct
// reconciler finishing. With delayManager the manager's recording is withheld until after direct
// reconciliation has returned, which an inspection taken right after the direct call would miss.
func (s *testSuite) runOldOrderControl(t *testing.T, plain client.Client, typedWith func(*testing.T, *rest.Config) client.Client, delayManager bool) {
	t.Helper()
	tap := newOrderingTap()
	tap.gate = newPairGate(30 * time.Second)
	name := s.unique("ord-old")
	intended := "/api/v1/namespaces#" + name // the one object the two writers compete for
	var releaseObservation func()
	var stopHooks []func()
	if delayManager {
		releaseObservation = tap.delayObservation(t, "manager", name)
		stopHooks = append(stopHooks, releaseObservation)
		tap.managerAfterDirect = name // the manager deterministically loses the race, and its recording is withheld
	}
	s.tenantFixture(t, plain, name) // created, not yet reconciled by anyone
	s.startManagerCfg(t, tap.wrap(s.cfg, "manager"), testManagerOptions(t), stopHooks...)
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
	if delayManager {
		if bothCompleted(tap.records(), intended) {
			t.Fatal("setup: the manager's observation was supposed to be withheld until now")
		}
		releaseObservation()
	}
	if err := tap.waitFor(30*time.Second, "both writers' creates of "+intended+" to be recorded", func(recs []tapRecord) bool { return bothCompleted(recs, intended) }); err != nil {
		t.Fatalf("%v; records: %v", err, tap.records())
	}
	recs := tap.records()
	v := overlapViolations(recs)
	if len(v) == 0 {
		t.Fatalf("the old order produced no violation; the control proves nothing. records: %v", recs)
	}
	var conflict bool
	for _, r := range recs {
		if r.method == http.MethodPost && r.object == intended && r.status == http.StatusConflict {
			conflict = true
		}
	}
	if !conflict {
		t.Errorf("neither create of %s was answered 409 AlreadyExists; violations: %v", intended, v)
	}
	t.Logf("old order violations (expected): %v", v)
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

// ---- controls for the transport holds, the stop ordering and the object-identity checks -------------------

func TestOverlapViolationsAreKeyedToObjectIdentityNotToTheCollection(t *testing.T) {
	post := func(role, object string, status int) tapRecord {
		return tapRecord{role: role, method: http.MethodPost, path: "/api/v1/namespaces", object: object, status: status}
	}
	// Two writers creating DIFFERENT Tenants' namespaces share one POST path and conflict with nothing.
	if v := overlapViolations([]tapRecord{post("manager", "/api/v1/namespaces#a", 201), post("direct", "/api/v1/namespaces#b", 201)}); len(v) != 0 {
		t.Errorf("creates of different objects were reported as a collision: %v", v)
	}
	// The same object created by both writers is the forbidden overlap.
	if v := overlapViolations([]tapRecord{post("manager", "/api/v1/namespaces#a", 201), post("direct", "/api/v1/namespaces#a", 409)}); len(v) < 2 {
		t.Errorf("a duplicate create of one object was not reported: %v", v)
	}
	// A 409 is reported even when only one role appears.
	if v := overlapViolations([]tapRecord{post("direct", "/api/v1/namespaces#a", 409)}); len(v) == 0 {
		t.Error("a 409 AlreadyExists was not reported")
	}
	// A create whose answer named no object cannot be attributed and is never counted as a duplicate.
	if v := overlapViolations([]tapRecord{post("manager", "", 201), post("direct", "", 201)}); len(v) != 0 {
		t.Errorf("anonymous creates were treated as the same object: %v", v)
	}
}

func TestBothCompletedNeedsEachRolesRecordedCreateOfTheSameObject(t *testing.T) {
	r := func(role, object string) tapRecord {
		return tapRecord{role: role, method: http.MethodPost, object: object}
	}
	const o = "/api/v1/namespaces#x"
	if bothCompleted([]tapRecord{r("direct", o)}, o) || bothCompleted([]tapRecord{r("manager", o)}, o) {
		t.Error("one role's record satisfied the barrier")
	}
	if bothCompleted([]tapRecord{r("direct", o), r("manager", "/api/v1/namespaces#y")}, o) {
		t.Error("a create of another object satisfied the barrier")
	}
	if !bothCompleted([]tapRecord{r("direct", o), r("manager", o)}, o) {
		t.Error("both roles' records did not satisfy the barrier")
	}
}

func TestWaitForBlocksUntilTheRecordIsAddedAndFailsAtTheDeadline(t *testing.T) {
	tap := newOrderingTap()
	done := make(chan error, 1)
	go func() {
		done <- tap.waitFor(30*time.Second, "a manager record", func(recs []tapRecord) bool { return len(recs) > 0 })
	}()
	select {
	case err := <-done:
		t.Fatalf("waitFor returned %v before any record existed", err)
	default:
	}
	tap.add(tapRecord{role: "manager"})
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("waitFor = %v after the record was added", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("waitFor did not wake on the new record")
	}
	if err := newOrderingTap().waitFor(50*time.Millisecond, "nothing", func([]tapRecord) bool { return false }); err == nil {
		t.Error("waitFor did not fail at its deadline")
	}
}

// A held DELETE is released by its release function and, as a fallback, by the request's own context, so a
// manager that is stopping can never be blocked by a hold that nobody released.
func TestNamespaceDeleteHoldIsReleasedByReleaseAndByCancellation(t *testing.T) {
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusOK) }))
	defer api.Close()
	tap := newOrderingTap()
	held, release := tap.holdNamespaceDelete(t, "team-x")
	hc, err := rest.HTTPClientFor(tap.wrap(&rest.Config{Host: api.URL}, "manager"))
	if err != nil {
		t.Fatal(err)
	}
	del := func(ctx context.Context) error {
		req, rerr := http.NewRequestWithContext(ctx, http.MethodDelete, api.URL+"/api/v1/namespaces/team-x", nil)
		if rerr != nil {
			return rerr
		}
		resp, derr := hc.Do(req)
		if derr == nil {
			_ = resp.Body.Close()
		}
		return derr
	}

	// 1. Cancellation fallback: nobody releases, the request's context ends it.
	ctx, cancel := context.WithCancel(context.Background())
	errc := make(chan error, 1)
	go func() { errc <- del(ctx) }()
	select {
	case <-held:
	case <-time.After(10 * time.Second):
		t.Fatal("the DELETE never reached the hold")
	}
	if tap.holdReleased("team-x") {
		t.Fatal("the hold was released before anyone asked")
	}
	cancel()
	select {
	case err := <-errc:
		if err == nil || !errors.Is(err, context.Canceled) {
			t.Fatalf("the cancelled held DELETE returned %v, want context.Canceled", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("cancellation did not release the held DELETE")
	}

	// 2. Explicit release: later DELETEs pass straight through.
	release()
	if !tap.holdReleased("team-x") {
		t.Fatal("release did not mark the hold released")
	}
	if err := del(context.Background()); err != nil {
		t.Fatalf("a DELETE after release failed: %v", err)
	}
}

// beforeStop functions run inside the manager's own stop, while the manager is still serving, and the stop
// completes afterwards.
func TestBeforeStopHooksRunWhileTheManagerIsStillServing(t *testing.T) {
	defer guard(t)
	s := need(t)
	var order []string
	var servingAtHook bool
	t.Run("a manager with a beforeStop hook", func(t *testing.T) {
		defer guard(t)
		t.Cleanup(func() { order = append(order, "after the manager's stop") }) // registered first, so it runs last
		opts := testManagerOptions(t)
		s.startManagerCfg(t, s.cfg, opts, func() {
			code, err := httpGetStatus(opts.HealthAddr, "/healthz")
			servingAtHook = err == nil && code == http.StatusOK
			order = append(order, "hook")
		})
		waitForStatus(t, opts.HealthAddr, "/readyz", http.StatusOK)
	})
	if len(order) != 2 || order[0] != "hook" || order[1] != "after the manager's stop" {
		t.Fatalf("order = %v, want the hook first and the stop's completion after it", order)
	}
	if !servingAtHook {
		t.Error("the manager was already down when the hook ran")
	}
}

// setupNamespaceProofEnv passes the hold's release to the manager as a beforeStop function: at that moment the
// hold must already be released and the manager's webhook must still be answering.
func TestNamespaceProofSetupReleasesTheDeleteHoldBeforeTheManagerStops(t *testing.T) {
	defer guard(t)
	s := need(t)
	plain := s.typedClient(t)
	var releasedAtStop, servingAtStop, ran bool
	var terminating string
	tap := newOrderingTap()
	t.Run("setup", func(t *testing.T) {
		defer guard(t)
		env := s.setupNamespaceProofEnv(t, plain, plain, tap, func() {
			ran = true
			releasedAtStop = tap.holdReleased(terminating)
			c, err := tls.Dial("tcp", net.JoinHostPort(s.webhook.host, strconv.Itoa(s.webhook.port)), &tls.Config{RootCAs: s.webhookPool(t), ServerName: s.webhook.host})
			if err == nil {
				_ = c.Close()
			}
			servingAtStop = err == nil
		})
		terminating = env.fx.terminating.Name
	})
	if !ran {
		t.Fatal("the beforeStop hook never ran")
	}
	if !releasedAtStop {
		t.Error("the DELETE hold was not yet released when the manager's stop began")
	}
	if !servingAtStop {
		t.Error("the manager was no longer serving when its stop began")
	}
}
