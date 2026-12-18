package apitest

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	coordinationv1 "k8s.io/api/coordination/v1"
	corev1 "k8s.io/api/core/v1"
	eventsv1 "k8s.io/api/events/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"k8s.io/client-go/rest"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
	"github.com/MenaceHecker/AgentPlane/internal/manager"
	"github.com/go-logr/logr"
)

// Leader election and restart safety (P1-T7, ADR-010), against a disposable envtest API server.
//
// Two or more managers share one API server and one Lease. Each manager gets its own rest.Config whose
// transport is wrapped by a probe: the probe records every request the manager makes (with a global
// sequence number, so "A wrote before B wrote" is a fact about order, not about clocks) and can deny
// Lease or Event requests to simulate a failing API.
//
// WHAT THIS DOES NOT SHOW. envtest has no kubelet, no namespace controller, no garbage collector and no
// Deployment controller, and a manager here is a goroutine, not a process:
//   - "crash" below is a SIMULATION: the dead leader is represented by a Lease nobody renews. No process is
//     killed, so SIGKILL, OOM, kubelet restarts and Pod rescheduling are not exercised.
//   - namespace deletion is finished by the existing stand-in (finishNamespace), as in the P1-T5 lifecycle test.
//   - the timings below are measured on one machine against a local API server; they are recorded, not an
//     SLO, and they say nothing about a live cluster or about NFR-4 (drift correction) during a restart.
// A Lease is coordination, not a fencing token: these tests assume a working API server and the stated
// timings, and do not claim safety under arbitrary pauses, partitions or clock faults (ADR-010).

const (
	electionRetryPeriod   = 2 * time.Second  // controller-runtime v0.25.3 default
	electionLeaseDuration = 15 * time.Second // default
	electionRenewDeadline = 10 * time.Second // default
	electionMargin        = 8 * time.Second  // allowance for scheduling and API latency in bounded assertions
)

// ---- the probe ----------------------------------------------------------------------------------------

var probeSeq atomic.Int64

type probeRecord struct {
	seq    int64
	at     time.Time
	method string
	path   string
	// holder is the spec.holderIdentity a Lease POST or PUT carried (nil for other requests).
	holder *string
	// renew is the spec.renewTime that request carried (zero when absent). It is the time the manager stamped
	// into the record, which is what the expiry rule counts from; Lease times are serialized to microseconds.
	renew time.Time
	// status is the HTTP status the API server (or the probe's denial) answered with; 0 until the request returns.
	status int
}

// succeeded reports whether the request got a 2xx answer.
func (r probeRecord) succeeded() bool { return r.status >= 200 && r.status < 300 }

// leaseTimePrecision is the only allowance in the expiry assertions: Lease renewTime is a MicroTime, so each of
// the two timestamps compared is truncated to a whole microsecond when serialized.
const leaseTimePrecision = 2 * time.Microsecond

func (r probeRecord) isLease() bool { return strings.Contains(r.path, "/leases") }
func (r probeRecord) isEvent() bool { return strings.Contains(r.path, "/events") }
func (r probeRecord) isWrite() bool {
	return r.method != http.MethodGet && r.method != http.MethodHead
}

type probe struct {
	name string
	mu   sync.Mutex
	recs []probeRecord
	// denyLeases and denyEvents make matching requests fail with this status code before they reach the API
	// server (0 = allow).
	denyLeases atomic.Int32
	denyEvents atomic.Int32
	// hold makes the next controller writes (neither Lease nor Event traffic) block, ignoring the request
	// context, until releaseHold is called; afterwards they and every later controller write are abandoned
	// (an error, never forwarded). It is an in-process stand-in for a leader-only runnable that does not stop
	// within the shutdown timeout: envtest cannot terminate a real process.
	hold     atomic.Bool
	abandon  atomic.Bool
	blocked  atomic.Int32
	releaseC chan struct{}
	relOnce  sync.Once
}

func (p *probe) holdWrites() {
	p.releaseC = make(chan struct{})
	p.hold.Store(true)
}

// releaseHold unblocks every held write and abandons it (and all later controller writes).
func (p *probe) releaseHold() {
	p.relOnce.Do(func() {
		p.abandon.Store(true)
		p.hold.Store(false)
		if p.releaseC != nil {
			close(p.releaseC)
		}
	})
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func deniedResponse(req *http.Request, code int) *http.Response {
	reason := metav1.StatusReasonForbidden
	if code == http.StatusServiceUnavailable {
		reason = metav1.StatusReasonServiceUnavailable
	}
	body := fmt.Sprintf(`{"kind":"Status","apiVersion":"v1","metadata":{},"status":"Failure","message":"denied by the test probe","reason":%q,"code":%d}`, reason, code)
	return &http.Response{StatusCode: code, Status: http.StatusText(code), Proto: "HTTP/1.1", ProtoMajor: 1, ProtoMinor: 1,
		Header: http.Header{"Content-Type": {"application/json"}}, Body: io.NopCloser(strings.NewReader(body)), Request: req}
}

// wrap returns a copy of cfg whose transport records through p.
func (p *probe) wrap(cfg *rest.Config) *rest.Config {
	c := rest.CopyConfig(cfg)
	c.Wrap(func(rt http.RoundTripper) http.RoundTripper {
		return roundTripFunc(func(req *http.Request) (*http.Response, error) {
			rec := probeRecord{seq: probeSeq.Add(1), at: time.Now(), method: req.Method, path: req.URL.Path}
			if rec.isLease() && (req.Method == http.MethodPut || req.Method == http.MethodPost) && req.Body != nil {
				b, err := io.ReadAll(req.Body)
				if err == nil {
					req.Body = io.NopCloser(bytes.NewReader(b))
					// client-go may send the Lease as protobuf; the universal deserializer reads either encoding.
					if obj, _, derr := clientgoscheme.Codecs.UniversalDeserializer().Decode(b, nil, nil); derr == nil {
						if l, ok := obj.(*coordinationv1.Lease); ok {
							h := ptr.Deref(l.Spec.HolderIdentity, "")
							rec.holder = &h
							if l.Spec.RenewTime != nil {
								rec.renew = l.Spec.RenewTime.Time
							}
						}
					}
				}
			}
			p.mu.Lock()
			p.recs = append(p.recs, rec)
			idx := len(p.recs) - 1
			p.mu.Unlock()
			setStatus := func(code int) {
				p.mu.Lock()
				p.recs[idx].status = code
				p.mu.Unlock()
			}
			if code := p.denyLeases.Load(); code != 0 && rec.isLease() {
				setStatus(int(code))
				return deniedResponse(req, int(code)), nil
			}
			if code := p.denyEvents.Load(); code != 0 && rec.isEvent() && rec.isWrite() {
				setStatus(int(code))
				return deniedResponse(req, int(code)), nil
			}
			if rec.isWrite() && !rec.isLease() && !rec.isEvent() {
				if p.hold.Load() {
					p.blocked.Add(1)
					<-p.releaseC // deliberately ignores req.Context(): the stand-in does not stop when asked
					return nil, fmt.Errorf("probe %s: held controller write abandoned (in-process stand-in)", p.name)
				}
				if p.abandon.Load() {
					return nil, fmt.Errorf("probe %s: controller write abandoned after the stand-in was released", p.name)
				}
			}
			resp, err := rt.RoundTrip(req)
			if resp != nil {
				setStatus(resp.StatusCode)
			}
			return resp, err
		})
	})
	return c
}

func (p *probe) records() []probeRecord {
	p.mu.Lock()
	defer p.mu.Unlock()
	return append([]probeRecord(nil), p.recs...)
}

// workWrites are the writes that are neither Lease nor Event traffic: the controllers' own writes.
func (p *probe) workWrites() []probeRecord {
	var out []probeRecord
	for _, r := range p.records() {
		if r.isWrite() && !r.isLease() && !r.isEvent() {
			out = append(out, r)
		}
	}
	return out
}

func (p *probe) writesTouching(names ...string) []probeRecord {
	var out []probeRecord
	for _, r := range p.workWrites() {
		for _, n := range names {
			if strings.Contains(r.path, n) {
				out = append(out, r)
				break
			}
		}
	}
	return out
}

func (p *probe) sawGet(substr string) bool {
	for _, r := range p.records() {
		if r.method == http.MethodGet && strings.Contains(r.path, substr) {
			return true
		}
	}
	return false
}

// acquirePut is this manager's first successful Lease POST or PUT that names a holder.
func (p *probe) acquirePut() (probeRecord, bool) {
	for _, r := range p.records() {
		if r.isLease() && (r.method == http.MethodPut || r.method == http.MethodPost) && r.holder != nil && *r.holder != "" && r.succeeded() {
			return r, true
		}
	}
	return probeRecord{}, false
}

// lastHolderPut is this manager's last successful Lease POST or PUT that named a holder (its final renewal).
func (p *probe) lastHolderPut() (probeRecord, bool) {
	var out probeRecord
	ok := false
	for _, r := range p.records() {
		if r.isLease() && (r.method == http.MethodPut || r.method == http.MethodPost) && r.holder != nil && *r.holder != "" && r.succeeded() {
			out, ok = r, true
		}
	}
	return out, ok
}

// releasePut is the Lease update that empties the holder: the voluntary release on cancel.
func (p *probe) releasePut() (probeRecord, bool) {
	for _, r := range p.records() {
		if r.isLease() && r.method == http.MethodPut && r.holder != nil && *r.holder == "" {
			return r, true
		}
	}
	return probeRecord{}, false
}

func describe(rs []probeRecord) string {
	var parts []string
	for _, r := range rs {
		parts = append(parts, r.method+" "+r.path)
	}
	return strings.Join(parts, "; ")
}

// ---- helpers ------------------------------------------------------------------------------------------

// electionNamespace creates the namespace that holds this test's Lease (election namespaces must exist) and
// returns it. Every test uses its own, so Leases never interfere.
func (s *testSuite) electionNamespace(t *testing.T, c client.Client) string {
	t.Helper()
	name := s.unique("el")
	if err := c.Create(context.Background(), &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: name}}); err != nil {
		t.Fatalf("creating the election namespace: %v", err)
	}
	// The API server is shared with tests that assert no non-identity Lease exists while election is off, so
	// this test removes its own Lease when it ends. Registered before any manager starts, it runs after every
	// manager has stopped (cleanups run last-in first-out).
	t.Cleanup(func() {
		l := &coordinationv1.Lease{ObjectMeta: metav1.ObjectMeta{Namespace: name, Name: manager.LeaderElectionID}}
		if err := c.Delete(context.Background(), l); err != nil && !apierrors.IsNotFound(err) {
			t.Errorf("removing the test's Lease: %v", err)
		}
	})
	return name
}

func electionOptions(t *testing.T, ns string) manager.Options {
	t.Helper()
	eps := selectLoopbackEndpoints(t, 2) // distinct, and never the suite webhook port a standby may also serve on
	return manager.Options{MetricsAddr: eps[0], HealthAddr: eps[1], LeaderElectionNamespace: ns, SkipControllerNameValidation: true}
}

func getLease(c client.Client, ns string) (*coordinationv1.Lease, error) {
	var l coordinationv1.Lease
	err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: manager.LeaderElectionID}, &l)
	return &l, err
}

func holderOf(c client.Client, ns string) string {
	l, err := getLease(c, ns)
	if err != nil {
		return ""
	}
	return ptr.Deref(l.Spec.HolderIdentity, "")
}

// waitFor polls cond until it is true or the bound passes, and returns how long it took.
func waitFor(t *testing.T, bound time.Duration, what string, cond func() bool) time.Duration {
	t.Helper()
	start := time.Now()
	for time.Since(start) < bound {
		if cond() {
			return time.Since(start)
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatalf("timed out after %s waiting for %s", bound, what)
	return 0
}

// runner is one manager with its probe.
type runner struct {
	name   string
	probe  *probe
	opts   manager.Options
	cancel func() error
}

func (s *testSuite) startRunner(t *testing.T, name string, opts manager.Options) *runner {
	t.Helper()
	p := &probe{name: name}
	return &runner{name: name, probe: p, opts: opts, cancel: s.startManagerCfg(t, p.wrap(s.cfg), opts)}
}

func (r *runner) ready(t *testing.T) {
	t.Helper()
	waitForStatus(t, r.opts.HealthAddr, "/readyz", http.StatusOK)
}

func (r *runner) stop(t *testing.T) {
	t.Helper()
	if err := r.cancel(); err != nil {
		t.Fatalf("stopping manager %s: %v", r.name, err)
	}
}

// settledTenant creates a Tenant and waits until the elected manager reports it Ready for its generation.
func (s *testSuite) settledTenant(t *testing.T, c client.Client, name string) *v1alpha1.Tenant {
	t.Helper()
	tn := s.tenantFixture(t, c, name)
	eventually(t, "Tenant "+name+" to be Ready", func() bool {
		got := s.getTenant(t, c, name)
		rc := tenantReadyCondition(got)
		return rc != nil && rc.Status == metav1.ConditionTrue && got.Status.ObservedGeneration == got.Generation
	})
	return tn
}

func (s *testSuite) settledAgent(t *testing.T, c client.Client, ns string) string {
	t.Helper()
	name := s.unique("el-agent")
	s.agentFixture(t, c, ns, validAgent(name))
	t.Cleanup(func() { fixtureTeardown(t, c, ns, name) })
	eventually(t, "Agent "+name+" to be Reconciled", func() bool { return s.agentReconciled(t, c, ns, name) })
	return name
}

// ---- tests --------------------------------------------------------------------------------------------

func TestElectionCreatesTheNamedLeaseWithTheDefaultTimingsAndMakesOnlyLeaseCalls(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	ns := s.electionNamespace(t, c)

	a := s.startRunner(t, "A", electionOptions(t, ns))
	a.ready(t)
	waitFor(t, electionMargin, "the Lease to have a holder", func() bool { return holderOf(c, ns) != "" })
	l, err := getLease(c, ns)
	if err != nil {
		t.Fatal(err)
	}
	if l.Name != "agentplane-controller-manager" || l.Namespace != ns {
		t.Errorf("Lease %s/%s, want %s/agentplane-controller-manager", l.Namespace, l.Name, ns)
	}
	if got := ptr.Deref(l.Spec.LeaseDurationSeconds, 0); got != int32(electionLeaseDuration/time.Second) {
		t.Errorf("leaseDurationSeconds = %d, want the controller-runtime default %d", got, electionLeaseDuration/time.Second)
	}
	// the holder renews: renewTime moves forward while the manager runs
	first := l.Spec.RenewTime.Time
	waitFor(t, 3*electionRetryPeriod+electionMargin, "the leader to renew the Lease", func() bool {
		cur, err := getLease(c, ns)
		return err == nil && cur.Spec.RenewTime != nil && cur.Spec.RenewTime.After(first)
	})

	// The calls the Lease lock and election events make, from the pinned controller-runtime and client-go.
	leasePath := "/apis/coordination.k8s.io/v1/namespaces/" + ns + "/leases"
	verbs := map[string]bool{}
	var events []string
	for _, r := range a.probe.records() {
		switch {
		case r.isLease():
			verbs[r.method+" "+strings.TrimPrefix(r.path, "/apis/coordination.k8s.io/v1/namespaces/"+ns)] = true
			if r.path != leasePath && r.path != leasePath+"/agentplane-controller-manager" {
				t.Errorf("a Lease request touched %s; only the one named Lease in the election namespace is allowed", r.path)
			}
			if r.method != http.MethodGet && r.method != http.MethodPost && r.method != http.MethodPut {
				t.Errorf("Lease request %s %s: the lock needs only get, create and update", r.method, r.path)
			}
		case r.isEvent():
			events = append(events, r.method+" "+r.path)
		}
	}
	var lv []string
	for v := range verbs {
		lv = append(lv, v)
	}
	sort.Strings(lv)
	t.Logf("INVENTORY lease calls made by the elected manager (verbs on the one Lease): %s", strings.Join(lv, ", "))
	t.Logf("INVENTORY event requests made while electing (count %d): %s", len(events), strings.Join(dedupe(events), " | "))
	if !verbs["GET /leases/agentplane-controller-manager"] || !verbs["POST /leases"] && !verbs["PUT /leases/agentplane-controller-manager"] {
		t.Errorf("expected get plus create or update on the Lease, saw %v", lv)
	}
}

func dedupe(in []string) []string {
	seen := map[string]bool{}
	var out []string
	for _, v := range in {
		// event names differ per request; keep the shape
		parts := strings.Split(v, "/")
		if n := len(parts); n > 0 && strings.Contains(v, "/events/") {
			parts[n-1] = "<name>"
		}
		k := strings.Join(parts, "/")
		if !seen[k] {
			seen[k] = true
			out = append(out, k)
		}
	}
	return out
}

func TestOnlyTheLeaderReconcilesAndAStandbyIsReadyButWritesNothing(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	ns := s.electionNamespace(t, c)

	a := s.startRunner(t, "A", electionOptions(t, ns))
	a.ready(t)
	waitFor(t, electionMargin, "A to hold the Lease", func() bool { return holderOf(c, ns) != "" })
	holderA := holderOf(c, ns)

	b := s.startRunner(t, "B", electionOptions(t, ns))
	b.ready(t) // a standby is ready: readiness is cache-started only
	if code, err := httpGetStatus(b.opts.HealthAddr, "/healthz"); err != nil || code != http.StatusOK {
		t.Errorf("the standby's /healthz = %d, %v", code, err)
	}

	name := s.unique("el-solo")
	s.settledTenant(t, c, name)
	agent := s.settledAgent(t, c, name)

	// a standby that had been about to reconcile would have done so by now; give it two retry periods anyway
	time.Sleep(2 * electionRetryPeriod)
	if got := holderOf(c, ns); got != holderA {
		t.Errorf("the Lease holder changed from %q to %q although the leader is running", holderA, got)
	}
	if w := b.probe.workWrites(); len(w) != 0 {
		t.Errorf("the standby wrote %d object(s): %s", len(w), describe(w))
	}
	var bEvents []string
	for _, r := range b.probe.records() {
		if r.isEvent() && r.isWrite() {
			bEvents = append(bEvents, r.method+" "+r.path)
		}
	}
	if len(bEvents) != 0 {
		t.Errorf("the standby recorded events: %v", bEvents)
	}
	if len(a.probe.writesTouching("/tenants/"+name, "/namespaces/"+name)) == 0 || len(a.probe.writesTouching("/agents/"+agent, "/deployments/"+agent)) == 0 {
		t.Error("the leader's probe saw no Tenant or Agent writes: the writer probe would prove nothing")
	}
	l, _ := getLease(c, ns)
	t.Logf("MEASURED lease after two managers: holder=%s transitions=%d (standby writes=0)", holderOf(c, ns), ptr.Deref(l.Spec.LeaseTransitions, -1))
}

func TestCleanStopHandsOverOnlyAfterTheLeaseExpiresAndTheOldLeaderStoppedWritingFirst(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	ns := s.electionNamespace(t, c)

	a := s.startRunner(t, "A", electionOptions(t, ns))
	a.ready(t)
	waitFor(t, electionMargin, "A to hold the Lease", func() bool { return holderOf(c, ns) != "" })
	holderA := holderOf(c, ns)
	b := s.startRunner(t, "B", electionOptions(t, ns))
	b.ready(t)

	first := s.unique("el-before")
	s.settledTenant(t, c, first)

	a.stop(t) // returns nil on a clean cancel; the Lease record is left in place
	if h := holderOf(c, ns); h != holderA {
		t.Fatalf("after a clean stop the Lease holder is %q, want it retained as %q until expiry", h, holderA)
	}
	acq, expiry := awaitExpiryTakeover(t, c, ns, a, b, holderA)

	// ORDER: every controller write by A precedes B's first; nothing by B precedes its acquiring request.
	lastA := lastSeq(a.probe.workWrites())
	second := s.unique("el-after")
	s.settledTenant(t, c, second) // reconciled by B
	bw := b.probe.workWrites()
	if len(bw) == 0 {
		t.Fatal("B did not write after taking over")
	}
	for _, w := range bw {
		if w.seq < lastA || w.seq < acq.seq || w.at.Add(leaseTimePrecision).Before(expiry) {
			t.Errorf("B wrote before A's last write, before it held the Lease or before the old Lease expired (%s): %s %s (seq %d at %s; A last %d; B acquired %d)", expiry.Format(time.RFC3339Nano), w.method, w.path, w.seq, w.at.Format(time.RFC3339Nano), lastA, acq.seq)
		}
	}
	l, _ := getLease(c, ns)
	if ptr.Deref(l.Spec.LeaseTransitions, 0) < 1 {
		t.Errorf("leaseTransitions = %d, want at least 1 after a handoff", ptr.Deref(l.Spec.LeaseTransitions, 0))
	}
	t.Logf("MEASURED lease transitions after the handoff: %d (A's last controller write seq %d; B's acquiring request seq %d; B's first controller write seq %d)", ptr.Deref(l.Spec.LeaseTransitions, 0), lastA, acq.seq, bw[0].seq)
}

// IN-PROCESS STAND-IN. A leader-only controller that does not stop within the real 10 s graceful-shutdown
// timeout is represented by a controller write held in the probe's transport, which ignores the request
// context. No OS process is killed or hung. A is cancelled; Run must return an error; the Lease must not be
// released; B must not write until the Lease has expired, and only after A's last recorded write.
func TestShutdownTimeoutKeepsTheLeaseUntilExpiryAndTheStandbyWritesOnlyAfterward(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	ns := s.electionNamespace(t, c)

	a := s.startRunner(t, "A", electionOptions(t, ns))
	a.ready(t)
	waitFor(t, electionMargin, "A to hold the Lease", func() bool { return holderOf(c, ns) != "" })
	holderA := holderOf(c, ns)
	b := s.startRunner(t, "B", electionOptions(t, ns))
	b.ready(t)
	s.settledTenant(t, c, s.unique("el-pre-timeout"))

	// Hold A's next controller write, then give A work: its reconcile blocks and cannot stop.
	a.probe.holdWrites()
	t.Cleanup(a.probe.releaseHold)
	pending := s.unique("el-timeout")
	s.tenantFixture(t, c, pending)
	waitFor(t, electionMargin, "A's reconcile to block in the held write", func() bool { return a.probe.blocked.Load() > 0 })

	cancelAt := time.Now()
	err := a.cancel()
	took := time.Since(cancelAt)
	if err == nil {
		t.Fatal("Run returned nil although a leader-only runnable did not stop within the shutdown timeout")
	}
	if !strings.Contains(err.Error(), "grace period") {
		t.Errorf("Run error = %v, want the shutdown-timeout error", err)
	}
	if took < 10*time.Second-time.Second || took > 10*time.Second+electionMargin {
		t.Errorf("Run returned after %s, want about the 10 s shutdown timeout (bound %s)", took, 10*time.Second+electionMargin)
	}
	if h := holderOf(c, ns); h != holderA {
		t.Fatalf("after the timed-out stop the Lease holder is %q, want it retained as %q until expiry", h, holderA)
	}
	// The stand-in stops now (before any takeover) so nothing of A can write later; its held write is abandoned.
	a.probe.releaseHold()
	time.Sleep(500 * time.Millisecond)
	lastA := lastSeq(a.probe.workWrites())

	acq, expiry := awaitExpiryTakeover(t, c, ns, a, b, holderA)
	if got := lastSeq(a.probe.workWrites()); got != lastA {
		t.Errorf("A recorded a controller write after its stand-in was released: last %d, then %d", lastA, got)
	}
	// B finishes what A never completed, and none of its writes precede A's last write or its own acquisition.
	eventually(t, "B to reconcile the Tenant A was blocked on", func() bool {
		rc := tenantReadyCondition(s.getTenant(t, c, pending))
		return rc != nil && rc.Status == metav1.ConditionTrue
	})
	bw := b.probe.workWrites()
	if len(bw) == 0 {
		t.Fatal("B did not write after taking over")
	}
	for _, w := range bw {
		if w.seq < lastA || w.seq < acq.seq || w.at.Add(leaseTimePrecision).Before(expiry) {
			t.Errorf("B wrote before A's last write, before it held the Lease or before the old Lease expired (%s): %s %s (seq %d at %s; A last %d; B acquired %d)", expiry.Format(time.RFC3339Nano), w.method, w.path, w.seq, w.at.Format(time.RFC3339Nano), lastA, acq.seq)
		}
	}
	t.Logf("MEASURED shutdown timeout: Run returned %s after the cancel with %q; A's last controller write seq %d; B acquired at seq %d; B's first controller write seq %d", took.Round(time.Millisecond), err, lastA, acq.seq, bw[0].seq)
}

// awaitExpiryTakeover waits for b to take the Lease from holderA and proves the takeover went through expiry,
// not release. It asserts: neither manager ever sent a Lease update with an empty holder; the renewTime b stamped
// into its acquiring request is at least a full lease duration after the renewTime of a's last SUCCESSFUL
// holder-bearing request (the only allowance is leaseTimePrecision, the microsecond serialization of the two
// timestamps); and no controller write by b happened before that expiry instant. It returns b's acquiring request
// and the expiry instant (a's last successful renewTime + the 15 s lease duration).
func awaitExpiryTakeover(t *testing.T, c client.Client, ns string, a, b *runner, holderA string) (probeRecord, time.Time) {
	t.Helper()
	bound := electionLeaseDuration + 2*electionRetryPeriod + electionMargin
	took := waitFor(t, bound, "the standby to take the Lease after it expired", func() bool {
		h := holderOf(c, ns)
		return h != "" && h != holderA
	})
	for _, r := range []*runner{a, b} {
		if rel, ok := r.probe.releasePut(); ok {
			t.Errorf("manager %s sent a Lease update that empties the holder (seq %d): the manager must never release voluntarily", r.name, rel.seq)
		}
	}
	acq, ok := b.probe.acquirePut()
	if !ok {
		t.Fatal("no successful acquiring Lease request from the standby was recorded")
	}
	last, ok := a.probe.lastHolderPut()
	if !ok || last.renew.IsZero() || acq.renew.IsZero() {
		t.Fatalf("missing renewTime evidence: a's last successful renewal %+v, b's acquisition %+v", last, acq)
	}
	expiry := last.renew.Add(electionLeaseDuration)
	if early := expiry.Add(-leaseTimePrecision).Sub(acq.renew); early > 0 {
		t.Errorf("the standby acquired %s before the old leader's last successful renewal (renewTime %s) had aged through the %s lease duration", early, last.renew.Format(time.RFC3339Nano), electionLeaseDuration)
	}
	for _, w := range b.probe.workWrites() {
		if w.at.Add(leaseTimePrecision).Before(expiry) {
			t.Errorf("the standby wrote %s %s at %s, %s before the old Lease expired (%s)", w.method, w.path, w.at.Format(time.RFC3339Nano), expiry.Sub(w.at), expiry.Format(time.RFC3339Nano))
		}
	}
	t.Logf("MEASURED expiry takeover: %s of waiting after the check began; the standby stamped its acquisition %s after the old leader's last successful renewTime (lease duration %s, allowance %s, bound asserted %s)", took.Round(time.Millisecond), acq.renew.Sub(last.renew).Round(time.Millisecond), electionLeaseDuration, leaseTimePrecision, bound)
	return acq, expiry
}

func lastSeq(rs []probeRecord) int64 {
	var m int64
	for _, r := range rs {
		if r.seq > m {
			m = r.seq
		}
	}
	return m
}

// SIMULATED CRASH: the dead leader is a Lease nobody renews. No process is killed.
func TestAnExpiredLeaseIsTakenOverByAStandbyOnlyAfterTheLeaseDuration_CrashSimulation(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	ns := s.electionNamespace(t, c)

	old := metav1.NewMicroTime(time.Now().Add(-10 * time.Minute))
	lease := &coordinationv1.Lease{
		ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: manager.LeaderElectionID},
		Spec: coordinationv1.LeaseSpec{
			HolderIdentity:       ptr.To("crashed-leader-simulated"),
			LeaseDurationSeconds: ptr.To(int32(electionLeaseDuration / time.Second)),
			AcquireTime:          &old,
			RenewTime:            &old,
			LeaseTransitions:     ptr.To(int32(3)),
		},
	}
	if err := c.Create(context.Background(), lease); err != nil {
		t.Fatal(err)
	}

	name := s.unique("el-crash")
	s.tenantFixture(t, c, name) // exists before any manager can act on it

	startAt := time.Now()
	b := s.startRunner(t, "B", electionOptions(t, ns))
	b.ready(t)
	waitFor(t, electionLeaseDuration+electionRetryPeriod+electionMargin, "B to take over the expired Lease", func() bool {
		h := holderOf(c, ns)
		return h != "" && h != "crashed-leader-simulated"
	})
	acquired := time.Since(startAt)
	t.Logf("MEASURED crash-simulation takeover: B held the Lease %s after it started (bound asserted %s = lease duration + retry period + margin; the lease duration is counted from when B first observes the record)", acquired.Round(time.Millisecond), electionLeaseDuration+electionRetryPeriod+electionMargin)
	if acquired < electionLeaseDuration-3*time.Second {
		t.Errorf("B took the Lease after only %s: it must wait out the lease duration (%s) before treating the holder as dead", acquired, electionLeaseDuration)
	}
	// B did no controller work before it held the Lease
	var acquirePut int64
	for _, r := range b.probe.records() {
		if r.isLease() && r.method == http.MethodPut && r.holder != nil && *r.holder != "" && *r.holder != "crashed-leader-simulated" {
			acquirePut = r.seq
			break
		}
	}
	if acquirePut == 0 {
		t.Fatal("no acquiring Lease update from B was recorded")
	}
	for _, w := range b.probe.workWrites() {
		if w.seq < acquirePut {
			t.Errorf("B wrote before it held the Lease: %s %s", w.method, w.path)
		}
	}
	// ... and then reconciles what was waiting
	eventually(t, "B to reconcile the waiting Tenant", func() bool {
		rc := tenantReadyCondition(s.getTenant(t, c, name))
		return rc != nil && rc.Status == metav1.ConditionTrue
	})
	l, _ := getLease(c, ns)
	if ptr.Deref(l.Spec.LeaseTransitions, 0) != 4 {
		t.Errorf("leaseTransitions = %d, want 4 (3 simulated + the takeover)", ptr.Deref(l.Spec.LeaseTransitions, 0))
	}
}

func TestLeaseAPIFailureFailsClosed(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)

	for _, code := range []int32{http.StatusForbidden, http.StatusServiceUnavailable} {
		t.Run("Lease requests denied with "+strconv.Itoa(int(code))+" from the start: never leads, then recovers", func(t *testing.T) {
			defer guard(t)
			ns := s.electionNamespace(t, c)
			name := s.unique("el-denied")
			s.tenantFixture(t, c, name)
			p := &probe{name: "denied"}
			p.denyLeases.Store(code)
			opts := electionOptions(t, ns)
			s.startManagerCfg(t, p.wrap(s.cfg), opts)
			waitForStatus(t, opts.HealthAddr, "/readyz", http.StatusOK) // readiness is cache-started, not leadership
			time.Sleep(3 * electionRetryPeriod)
			if w := p.workWrites(); len(w) != 0 {
				t.Fatalf("a manager that cannot reach its Lease wrote objects: %s", describe(w))
			}
			if _, err := getLease(c, ns); !apierrors.IsNotFound(err) {
				t.Errorf("no Lease may exist while every Lease request is denied, got %v", err)
			}
			if rc := tenantReadyCondition(s.getTenant(t, c, name)); rc != nil {
				t.Errorf("the Tenant was reconciled without leadership: %+v", rc)
			}
			p.denyLeases.Store(0) // the API recovers
			waitFor(t, 2*electionRetryPeriod+electionMargin, "the manager to take the Lease once the API recovers", func() bool { return holderOf(c, ns) != "" })
			eventually(t, "the Tenant to be reconciled after recovery", func() bool {
				rc := tenantReadyCondition(s.getTenant(t, c, name))
				return rc != nil && rc.Status == metav1.ConditionTrue
			})
		})
	}

	t.Run("an election namespace that does not exist: never leads", func(t *testing.T) {
		defer guard(t)
		name := s.unique("el-nons")
		s.tenantFixture(t, c, name)
		p := &probe{name: "no-namespace"}
		opts := electionOptions(t, s.unique("el-missing"))
		s.startManagerCfg(t, p.wrap(s.cfg), opts)
		waitForStatus(t, opts.HealthAddr, "/readyz", http.StatusOK)
		time.Sleep(3 * electionRetryPeriod)
		if w := p.workWrites(); len(w) != 0 {
			t.Fatalf("a manager whose election namespace does not exist wrote objects: %s", describe(w))
		}
	})

	t.Run("renewal failure: the leader steps down and Run returns an error within the renew deadline", func(t *testing.T) {
		defer guard(t)
		ns := s.electionNamespace(t, c)
		p := &probe{name: "leader"}
		opts := electionOptions(t, ns)
		ctrl.SetLogger(logr.Discard())
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		done := make(chan error, 1)
		go func() { done <- manager.Run(ctx, p.wrap(s.cfg), opts) }()
		waitFor(t, electionMargin, "the manager to hold the Lease", func() bool { return holderOf(c, ns) != "" })
		s.settledTenant(t, c, s.unique("el-lead"))

		p.denyLeases.Store(http.StatusServiceUnavailable) // the Lease API stops answering the leader
		denyAt := time.Now()
		select {
		case err := <-done:
			took := time.Since(denyAt)
			if err == nil || !strings.Contains(err.Error(), "leader election lost") {
				t.Fatalf("Run returned %v, want an error saying the leader election was lost", err)
			}
			t.Logf("MEASURED step-down: Run returned %q %s after Lease requests started failing (renew deadline %s; bound asserted %s)", err, took.Round(time.Millisecond), electionRenewDeadline, electionRenewDeadline+electionRetryPeriod+electionMargin)
			if took > electionRenewDeadline+electionRetryPeriod+electionMargin {
				t.Errorf("stepping down took %s, want at most %s", took, electionRenewDeadline+electionRetryPeriod+electionMargin)
			}
		case <-time.After(electionRenewDeadline + electionRetryPeriod + electionMargin + 5*time.Second):
			t.Fatal("the leader neither stepped down nor failed when it could no longer renew the Lease")
		}
	})
}

func TestElectionStillWorksWhenEventRecordingIsDenied(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	ns := s.electionNamespace(t, c)

	p := &probe{name: "A"}
	p.denyEvents.Store(http.StatusForbidden) // every Event write is refused: the election recorder and the controllers'
	opts := electionOptions(t, ns)
	s.startManagerCfg(t, p.wrap(s.cfg), opts)
	waitFor(t, electionMargin, "the manager to hold the Lease with Event writes denied", func() bool { return holderOf(c, ns) != "" })
	name := s.unique("el-noevents")
	s.settledTenant(t, c, name)
	var denied []string
	for _, r := range p.records() {
		if r.isEvent() && r.isWrite() {
			denied = append(denied, r.method+" "+r.path)
		}
	}
	if len(denied) == 0 {
		t.Error("no Event write was attempted: the denial proved nothing")
	}
	t.Logf("RESULT election and Tenant reconciliation work with every Event write denied (%d attempted and refused); event paths: %s", len(denied), strings.Join(dedupe(denied), " | "))
}

func TestPartiallyReconciledOwnedStateIsCompletedByTheNextLeader(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	ns := s.electionNamespace(t, c)

	a := s.startRunner(t, "A", electionOptions(t, ns))
	a.ready(t)
	name := s.unique("el-partial")
	tn := s.settledTenant(t, c, name)
	agent := s.settledAgent(t, c, name)
	ag := s.getAgent(t, c, name, agent)
	holderA := holderOf(c, ns)
	a.stop(t)

	// No manager is running. Remove part of the owned set, as an interrupted or failed pass would leave it.
	// Each object's UID is recorded first: recovery means the object exists again under a NEW UID.
	ctx := context.Background()
	type removed struct {
		what   string
		obj    client.Object
		oldUID types.UID
	}
	removals := []removed{
		{"ResourceQuota", &corev1.ResourceQuota{ObjectMeta: metav1.ObjectMeta{Namespace: name, Name: controller.QuotaName}}, mustQuota(t, c, name).UID},
		{"NetworkPolicy", &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Namespace: name, Name: controller.NetworkPolicyName}}, mustNetworkPolicy(t, c, name).UID},
		{"Role", &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Namespace: name, Name: controller.ReadRoleName}}, mustRole(t, c, name).UID},
		{"RoleBinding", &rbacv1.RoleBinding{ObjectMeta: metav1.ObjectMeta{Namespace: name, Name: controller.ReadRoleName}}, mustRoleBinding(t, c, name).UID},
		{"Deployment", &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Namespace: name, Name: agent}}, mustDeployment(t, c, name, agent).UID},
		{"Service", &corev1.Service{ObjectMeta: metav1.ObjectMeta{Namespace: name, Name: agent}}, mustService(t, c, name, agent).UID},
	}
	for _, r := range removals {
		if r.oldUID == "" {
			t.Fatalf("the %s has no UID before deletion", r.what)
		}
		if err := c.Delete(ctx, r.obj); err != nil {
			t.Fatalf("removing the %s: %v", r.what, err)
		}
	}

	b := s.startRunner(t, "B", electionOptions(t, ns))
	b.ready(t)
	awaitExpiryTakeover(t, c, ns, a, b, holderA)
	// The old leader's Tenant Ready condition is still True, so neither it nor one recreated object proves
	// recovery. Wait for ALL six deleted objects to exist again under fresh UIDs.
	var missing string
	t.Cleanup(func() {
		if t.Failed() && missing != "" {
			t.Logf("last recovery gap observed: %s", missing)
		}
	})
	eventually(t, "the next leader to recreate all six deleted owned objects with new UIDs", func() bool {
		for _, r := range removals {
			got := r.obj.DeepCopyObject().(client.Object)
			if err := c.Get(ctx, client.ObjectKeyFromObject(r.obj), got); err != nil {
				missing = fmt.Sprintf("%s: %v", r.what, err)
				return false
			}
			if got.GetUID() == r.oldUID {
				missing = fmt.Sprintf("%s still has its pre-delete UID", r.what)
				return false
			}
		}
		got := s.getTenant(t, c, name)
		rc := tenantReadyCondition(got)
		if rc == nil || rc.Status != metav1.ConditionTrue || got.Status.ObservedGeneration != got.Generation {
			missing = "the Tenant is not Ready at its current generation"
			return false
		}
		return true
	})
	mustLimitRange(t, c, name)
	eventually(t, "the next leader to complete the Agent's children", func() bool { return s.agentReconciled(t, c, name, agent) })
	requireAgentOwned(t, mustSA(t, c, name, agent), tn, ag)
	requireAgentOwned(t, mustDeployment(t, c, name, agent), tn, ag)
	requireAgentOwned(t, mustService(t, c, name, agent), tn, ag)
	t.Logf("RESULT a new leader recreated the deleted ResourceQuota, NetworkPolicy, Role, RoleBinding, Deployment and Service of %s", name)
}

func TestATenantDeletionAlreadyPendingIsCompletedByTheNextLeader(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	ns := s.electionNamespace(t, c)

	a := s.startRunner(t, "A", electionOptions(t, ns))
	a.ready(t)
	b := s.startRunner(t, "B", electionOptions(t, ns))
	b.ready(t)
	name := s.unique("el-delete")
	s.settledTenant(t, c, name)

	s.delete(t, tenantsPath+"/"+name)
	eventually(t, "the leader to start terminating the owned namespace", func() bool {
		n, err := getNamespace(c, name)
		return err == nil && !n.DeletionTimestamp.IsZero()
	})
	if got := s.getTenant(t, c, name); got.DeletionTimestamp.IsZero() || len(got.Finalizers) != 1 {
		t.Fatalf("the Tenant must be pending deletion, held by its finalizer: %v %v", got.DeletionTimestamp, got.Finalizers)
	}
	// The deletion is pending (the namespace cannot finish without a namespace controller). Hand over now.
	holderA := holderOf(c, ns)
	a.stop(t)
	awaitExpiryTakeover(t, c, ns, a, b, holderA)
	if got := s.getTenant(t, c, name); got.DeletionTimestamp.IsZero() || len(got.Finalizers) != 1 {
		t.Fatalf("the handoff changed the pending deletion: %v %v", got.DeletionTimestamp, got.Finalizers)
	}
	// Stand-in for the namespace controller (envtest has none), as in the P1-T5 lifecycle test.
	s.standInForNamespaceController(t, name)
	eventually(t, "the new leader to release the finalizer so the Tenant is gone", func() bool {
		return s.get(t, tenantsPath+"/"+name).Code == http.StatusNotFound
	})
	if len(b.probe.writesTouching("/tenants/"+name)) == 0 {
		t.Error("the Tenant was released but B's probe saw no write to it: it was not B that completed the deletion")
	}
}

type snapshot struct {
	rvs    map[string]string
	status string
	events int
}

func (s *testSuite) snapshotSettled(t *testing.T, c client.Client, tenant, agent string) snapshot {
	t.Helper()
	snap := snapshot{rvs: map[string]string{}}
	put := func(kind string, o client.Object) { snap.rvs[kind] = o.GetResourceVersion() }
	tn := s.getTenant(t, c, tenant)
	put("Tenant", tn)
	put("Namespace", mustNamespace(t, c, tenant))
	put("ResourceQuota", mustQuota(t, c, tenant))
	put("LimitRange", mustLimitRange(t, c, tenant))
	put("NetworkPolicy", mustNetworkPolicy(t, c, tenant))
	put("Role", mustRole(t, c, tenant))
	put("RoleBinding", mustRoleBinding(t, c, tenant))
	ag := s.getAgent(t, c, tenant, agent)
	put("Agent", ag)
	put("ServiceAccount", mustSA(t, c, tenant, agent))
	put("Deployment", mustDeployment(t, c, tenant, agent))
	put("Service", mustService(t, c, tenant, agent))
	b, _ := json.Marshal(map[string]any{"tenant": tn.Status, "agent": ag.Status})
	snap.status = string(b)
	snap.events = s.countEventsAbout(t, c, tenant, agent)
	return snap
}

// countEventsAbout counts Events (both API groups) whose subject is the Tenant or the Agent.
func (s *testSuite) countEventsAbout(t *testing.T, c client.Client, tenant, agent string) int {
	t.Helper()
	n := 0
	var core corev1.EventList
	if err := c.List(context.Background(), &core); err != nil {
		t.Fatal(err)
	}
	for _, e := range core.Items {
		if e.InvolvedObject.Name == tenant || e.InvolvedObject.Name == agent {
			n++
		}
	}
	for _, e := range s.eventsV1About(t, c, tenant, agent) {
		_ = e
		n++
	}
	return n
}

func TestRestartOverSettledStateWritesNothingAndKeepsStatusAndEvents(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	ns := s.electionNamespace(t, c)

	a := s.startRunner(t, "A", electionOptions(t, ns))
	a.ready(t)
	tenant := s.unique("el-restart")
	s.settledTenant(t, c, tenant)
	agent := s.settledAgent(t, c, tenant)
	time.Sleep(2 * time.Second) // let any status/event follow-ups from the first pass land
	before := s.snapshotSettled(t, c, tenant, agent)
	if before.events == 0 {
		t.Log("note: no events were recorded for the settled objects before the restart (the comparison below still holds)")
	}
	holderA := holderOf(c, ns)
	a.stop(t)

	b := s.startRunner(t, "B", electionOptions(t, ns)) // the restarted manager (a new identity)
	b.ready(t)
	awaitExpiryTakeover(t, c, ns, a, b, holderA) // the old record is not released: the restart waits for it to expire
	// The replacement has reconciled both objects once it has read them through its uncached reader.
	eventually(t, "the restarted manager to reconcile the Tenant and the Agent", func() bool {
		return b.probe.sawGet("/tenants/"+tenant) && b.probe.sawGet("/agents/"+agent)
	})
	time.Sleep(2 * electionRetryPeriod) // and a further bounded window for any write that would follow
	if w := b.probe.writesTouching(tenant, agent); len(w) != 0 {
		t.Errorf("the restarted manager wrote to settled objects: %s", describe(w))
	}
	after := s.snapshotSettled(t, c, tenant, agent)
	for k, rv := range before.rvs {
		if after.rvs[k] != rv {
			t.Errorf("%s resourceVersion changed across the restart: %s -> %s", k, rv, after.rvs[k])
		}
	}
	if before.status != after.status {
		t.Errorf("status changed across the restart:\nbefore %s\nafter  %s", before.status, after.status)
	}
	if before.events != after.events {
		t.Errorf("events about the settled objects changed across the restart: %d -> %d", before.events, after.events)
	}
	t.Logf("INVENTORY settled objects compared across the restart (resourceVersions identical): %s; events about them: %d before, %d after; restarted manager writes to them: %d", sortedKeys(before.rvs), before.events, after.events, len(b.probe.writesTouching(tenant, agent)))
}

func sortedKeys(m map[string]string) string {
	var k []string
	for key, v := range m {
		k = append(k, key+"@"+v)
	}
	sort.Strings(k)
	return strings.Join(k, " ")
}

func TestAStandbyKeepsServingTheAgentBudgetWebhookWhileAnotherManagerLeads(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	ns := s.electionNamespace(t, c)

	a := s.startRunner(t, "A (leader, no webhook)", electionOptions(t, ns))
	a.ready(t)
	waitFor(t, electionMargin, "A to hold the Lease", func() bool { return holderOf(c, ns) != "" })
	holderA := holderOf(c, ns)

	wopts := s.webhookManagerOptions(t)
	wopts.DisableLeaderElection = false
	wopts.LeaderElectionNamespace = ns
	b := s.startRunner(t, "B (standby, webhook)", wopts)
	b.ready(t)
	eventually(t, "the standby's webhook server to accept TLS", func() bool {
		conn, err := tls.Dial("tcp", wopts.WebhookAddr, &tls.Config{RootCAs: s.webhookPool(t), ServerName: s.webhook.host})
		if err != nil {
			return false
		}
		_ = conn.Close()
		return true
	})
	if got := holderOf(c, ns); got != holderA {
		t.Fatalf("B must be a standby: the Lease holder is %q, want A's %q", got, holderA)
	}

	// Through the real API path: the standby's webhook denies an over-budget Agent and admits a valid one.
	id := s.unique("el-wh")
	s.installBudgetWebhook(t, c, id)
	name := s.unique("el-wh-tenant")
	s.tenantFixtureFrom(t, c, quotaTenantObj(name, "4", "8Gi", 10))
	eventually(t, "the leader to make the Tenant Ready", func() bool {
		rc := tenantReadyCondition(s.getTenant(t, c, name))
		return rc != nil && rc.Status == metav1.ConditionTrue
	})
	s.waitForWebhookActive(t, name, id)
	over := s.unique("el-wh-agent")
	if r := s.createAgent(t, name, webhookAgent(over, id, 100001, 10)); r.Code != http.StatusUnprocessableEntity {
		t.Fatalf("the standby's webhook must deny an over-budget Agent, got %d: %s", r.Code, r.Body)
	}
	ok := s.unique("el-wh-agent")
	requireCreated(t, s.createAgent(t, name, webhookAgent(ok, id, 5000, 10)))
	t.Cleanup(func() { fixtureTeardown(t, c, name, ok) })
	if got := holderOf(c, ns); got != holderA {
		t.Errorf("the webhook requests changed the Lease holder to %q", got)
	}
	if w := b.probe.workWrites(); len(w) != 0 {
		t.Errorf("the standby wrote %d object(s) while serving the webhook: %s", len(w), describe(w))
	}
	if code, err := httpGetStatus(wopts.HealthAddr, "/readyz"); err != nil || code != http.StatusOK {
		t.Errorf("the standby's /readyz = %d, %v", code, err)
	}
}

// eventsV1About lists the events.k8s.io/v1 Events whose regarding object is the Tenant or the Agent.
func (s *testSuite) eventsV1About(t *testing.T, c client.Client, tenant, agent string) []string {
	t.Helper()
	var list eventsv1.EventList
	if err := c.List(context.Background(), &list); err != nil {
		t.Fatal(err)
	}
	var out []string
	for _, e := range list.Items {
		if e.Regarding.Name == tenant || e.Regarding.Name == agent {
			out = append(out, e.Reason)
		}
	}
	return out
}
