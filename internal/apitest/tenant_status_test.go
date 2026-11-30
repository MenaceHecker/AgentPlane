package apitest

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	eventsv1 "k8s.io/api/events/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/events"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

// Status and events (FR-CTL-6): observed state only. Direct reconciler tests use a FakeRecorder so
// events are deterministic; the manager test below reads the real Event objects.

func newRecorder() *events.FakeRecorder { return events.NewFakeRecorder(100) }

// drain returns the events recorded so far ("<Type> <Reason> <message>").
func drain(r *events.FakeRecorder) []string {
	var out []string
	for {
		select {
		case e := <-r.Events:
			out = append(out, e)
		default:
			return out
		}
	}
}

func cond(t *testing.T, tn *v1alpha1.Tenant, typ string) metav1.Condition {
	t.Helper()
	c := meta.FindStatusCondition(tn.Status.Conditions, typ)
	if c == nil {
		t.Fatalf("condition %s missing; status = %+v", typ, tn.Status)
	}
	return *c
}

func requireCondition(t *testing.T, tn *v1alpha1.Tenant, typ string, status metav1.ConditionStatus, reason string) metav1.Condition {
	t.Helper()
	c := cond(t, tn, typ)
	if c.Status != status || c.Reason != reason {
		t.Errorf("%s = %s/%s (%q), want %s/%s", typ, c.Status, c.Reason, c.Message, status, reason)
	}
	return c
}

func requireEvents(t *testing.T, got []string, wantPrefixes ...string) {
	t.Helper()
	if len(got) != len(wantPrefixes) {
		t.Fatalf("events = %q, want %d event(s) starting %q", got, len(wantPrefixes), wantPrefixes)
	}
	for i, p := range wantPrefixes {
		if !strings.HasPrefix(got[i], p) {
			t.Errorf("event %d = %q, want prefix %q", i, got[i], p)
		}
	}
}

func TestTenantStatusReadyOnlyAfterEverythingIsInPlaceAndOneEventIsEmitted(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("ts-ready")
	s.tenantFixture(t, c, name)
	rec := newRecorder()
	r := &controller.TenantReconciler{Client: c, Recorder: rec}
	mustReconcile(t, r, name)

	tn := s.getTenant(t, c, name)
	ready := requireCondition(t, tn, v1alpha1.ConditionReady, metav1.ConditionTrue, controller.ReasonReady)
	rcl := requireCondition(t, tn, v1alpha1.ConditionReconciled, metav1.ConditionTrue, controller.ReasonReconciled)
	if tn.Status.ObservedGeneration != tn.Generation || ready.ObservedGeneration != tn.Generation || rcl.ObservedGeneration != tn.Generation {
		t.Errorf("observedGeneration status %d / ready %d / reconciled %d, want %d", tn.Status.ObservedGeneration, ready.ObservedGeneration, rcl.ObservedGeneration, tn.Generation)
	}
	// Ready=True means every owned object exists.
	mustNamespace(t, c, name)
	mustQuota(t, c, name)
	mustLimitRange(t, c, name)
	mustNetworkPolicy(t, c, name)
	mustRole(t, c, name)
	mustRoleBinding(t, c, name)
	requireEvents(t, drain(rec), "Normal Ready ")
}

func TestTenantUnchangedReconcilesWriteNothingAndEmitNoEvents(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("ts-noop")
	s.tenantFixture(t, c, name)
	rec := newRecorder()
	r := &controller.TenantReconciler{Client: c, Recorder: rec}
	mustReconcile(t, r, name)
	drain(rec)
	rv := s.getTenant(t, c, name).ResourceVersion
	owned := map[string]string{
		"namespace": mustNamespace(t, c, name).ResourceVersion, "quota": mustQuota(t, c, name).ResourceVersion,
		"limitrange": mustLimitRange(t, c, name).ResourceVersion, "networkpolicy": mustNetworkPolicy(t, c, name).ResourceVersion,
		"role": mustRole(t, c, name).ResourceVersion, "rolebinding": mustRoleBinding(t, c, name).ResourceVersion,
	}
	for i := 0; i < 5; i++ {
		mustReconcile(t, r, name)
	}
	if got := s.getTenant(t, c, name).ResourceVersion; got != rv {
		t.Errorf("Tenant resourceVersion %s -> %s after unchanged reconciles", rv, got)
	}
	now := map[string]string{
		"namespace": mustNamespace(t, c, name).ResourceVersion, "quota": mustQuota(t, c, name).ResourceVersion,
		"limitrange": mustLimitRange(t, c, name).ResourceVersion, "networkpolicy": mustNetworkPolicy(t, c, name).ResourceVersion,
		"role": mustRole(t, c, name).ResourceVersion, "rolebinding": mustRoleBinding(t, c, name).ResourceVersion,
	}
	for k, v := range owned {
		if now[k] != v {
			t.Errorf("%s resourceVersion %s -> %s after unchanged reconciles", k, v, now[k])
		}
	}
	if ev := drain(rec); len(ev) != 0 {
		t.Errorf("unchanged reconciles emitted events: %q", ev)
	}
}

func TestTenantObservedGenerationFollowsOnlyFullyAppliedSpecs(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("ts-gen")
	s.tenantFixtureFrom(t, c, quotaTenantObj(name, "4", "8Gi", 10))
	rec := newRecorder()
	r := &controller.TenantReconciler{Client: c, Recorder: rec}
	mustReconcile(t, r, name)
	g1 := s.getTenant(t, c, name).Generation
	drain(rec)

	// A spec change is not claimed until it is applied.
	s.patchTenantSpec(t, name, `{"spec":{"quota":{"cpu":"6"}}}`)
	tn := s.getTenant(t, c, name)
	if tn.Generation == g1 || tn.Status.ObservedGeneration != g1 {
		t.Fatalf("before reconciling, generation %d and status.observedGeneration %d (was %d)", tn.Generation, tn.Status.ObservedGeneration, g1)
	}
	mustReconcile(t, r, name)
	tn = s.getTenant(t, c, name)
	g2 := tn.Generation
	if tn.Status.ObservedGeneration != g2 || cond(t, tn, v1alpha1.ConditionReady).ObservedGeneration != g2 {
		t.Errorf("after applying, status.observedGeneration %d, want %d", tn.Status.ObservedGeneration, g2)
	}

	// A spec the API server refuses to apply (the schema allows a negative quantity) must not advance it.
	s.patchTenantSpec(t, name, `{"spec":{"quota":{"cpu":"-4"}}}`)
	boomRes, err := reconcileOnce(t, r, name)
	if err == nil {
		t.Fatalf("a quota the API server rejects must fail the reconcile for retry, got %+v", boomRes)
	}
	tn = s.getTenant(t, c, name)
	g3 := tn.Generation
	ready := requireCondition(t, tn, v1alpha1.ConditionReady, metav1.ConditionFalse, controller.ReasonReconcileError)
	requireCondition(t, tn, v1alpha1.ConditionReconciled, metav1.ConditionFalse, controller.ReasonReconcileError)
	if tn.Status.ObservedGeneration != g2 {
		t.Errorf("status.observedGeneration = %d after a failed apply of generation %d, want it to stay at %d", tn.Status.ObservedGeneration, g3, g2)
	}
	if ready.ObservedGeneration != g3 || !strings.Contains(ready.Message, "ResourceQuota") {
		t.Errorf("the failure must be recorded against generation %d and name the object: %d %q", g3, ready.ObservedGeneration, ready.Message)
	}
	requireEvents(t, drain(rec), "Warning ReconcileError ")

	// Fixing the spec recovers, and the generation advances again.
	s.patchTenantSpec(t, name, `{"spec":{"quota":{"cpu":"6"}}}`)
	mustReconcile(t, r, name)
	tn = s.getTenant(t, c, name)
	requireCondition(t, tn, v1alpha1.ConditionReady, metav1.ConditionTrue, controller.ReasonReady)
	if tn.Status.ObservedGeneration != tn.Generation {
		t.Errorf("status.observedGeneration = %d, want %d after recovery", tn.Status.ObservedGeneration, tn.Generation)
	}
	requireEvents(t, drain(rec), "Normal Ready ")
}

func TestTenantInvalidNameIsReportedOnceAndNeverReady(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("ts-bad") + ".dotted"
	s.tenantFixture(t, c, name)
	rec := newRecorder()
	r := &controller.TenantReconciler{Client: c, Recorder: rec}
	mustReconcile(t, r, name)

	tn := s.getTenant(t, c, name)
	requireCondition(t, tn, v1alpha1.ConditionReady, metav1.ConditionFalse, controller.ReasonInvalidTenantName)
	requireCondition(t, tn, v1alpha1.ConditionReconciled, metav1.ConditionFalse, controller.ReasonInvalidTenantName)
	if tn.Status.ObservedGeneration != 0 || len(tn.Finalizers) != 0 {
		t.Errorf("observedGeneration %d finalizers %v: nothing was applied", tn.Status.ObservedGeneration, tn.Finalizers)
	}
	requireEvents(t, drain(rec), "Warning InvalidTenantName ")
	rv := tn.ResourceVersion
	mustReconcile(t, r, name)
	mustReconcile(t, r, name)
	if got := s.getTenant(t, c, name); got.ResourceVersion != rv {
		t.Error("repeating an invalid-name reconcile wrote again")
	}
	if ev := drain(rec); len(ev) != 0 {
		t.Errorf("repeated reconciles re-emitted: %q", ev)
	}
}

func TestTenantOwnershipConflictsAreNeverReadyAndReportedOnce(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)

	t.Run("foreign namespace from the start", func(t *testing.T) {
		defer guard(t)
		name := s.unique("ts-conf-ns")
		s.tenantFixture(t, c, name)
		foreignNamespace(t, c, name, nil)
		rec := newRecorder()
		r := &controller.TenantReconciler{Client: c, Recorder: rec}
		mustReconcile(t, r, name)
		tn := s.getTenant(t, c, name)
		requireCondition(t, tn, v1alpha1.ConditionReady, metav1.ConditionFalse, controller.ReasonOwnershipConflict)
		if tn.Status.ObservedGeneration != 0 {
			t.Errorf("observedGeneration = %d, want 0", tn.Status.ObservedGeneration)
		}
		requireEvents(t, drain(rec), "Warning OwnershipConflict ")
		rv := tn.ResourceVersion
		mustReconcile(t, r, name)
		if s.getTenant(t, c, name).ResourceVersion != rv || len(drain(rec)) != 0 {
			t.Error("a repeated conflict wrote or emitted again")
		}
	})

	t.Run("a foreign child replaces an owned one after Ready", func(t *testing.T) {
		defer guard(t)
		name := s.unique("ts-conf-child")
		tn0 := s.tenantFixture(t, c, name)
		rec := newRecorder()
		r := &controller.TenantReconciler{Client: c, Recorder: rec}
		mustReconcile(t, r, name)
		drain(rec)
		if err := c.Delete(context.Background(), mustNetworkPolicy(t, c, name)); err != nil {
			t.Fatal(err)
		}
		if err := c.Create(context.Background(), foreignNetworkPolicy(name, foreignLabelCases(tn0)["no labels"])); err != nil {
			t.Fatal(err)
		}
		mustReconcile(t, r, name)
		tn := s.getTenant(t, c, name)
		requireCondition(t, tn, v1alpha1.ConditionReady, metav1.ConditionFalse, controller.ReasonOwnershipConflict)
		requireEvents(t, drain(rec), "Warning OwnershipConflict ")
	})
}

func TestTenantAPIFailureIsNeverReadyAndAStatusWriteFailureEmitsNoEvent(t *testing.T) {
	defer guard(t)
	s := need(t)
	base := s.typedClient(t)
	boom := errors.New("injected API failure")

	t.Run("object write fails", func(t *testing.T) {
		defer guard(t)
		name := s.unique("ts-api")
		s.tenantFixture(t, base, name)
		fail := true
		c := interceptor.NewClient(base, interceptor.Funcs{Create: func(ctx context.Context, w client.WithWatch, o client.Object, opts ...client.CreateOption) error {
			if _, ok := o.(*corev1.Namespace); ok && fail {
				return boom
			}
			return w.Create(ctx, o, opts...)
		}})
		rec := newRecorder()
		r := &controller.TenantReconciler{Client: c, Recorder: rec}
		if _, err := reconcileOnce(t, r, name); !errors.Is(err, boom) {
			t.Fatalf("want the injected error, got %v", err)
		}
		tn := s.getTenant(t, base, name)
		ready := requireCondition(t, tn, v1alpha1.ConditionReady, metav1.ConditionFalse, controller.ReasonReconcileError)
		if !strings.Contains(ready.Message, "injected API failure") {
			t.Errorf("the message must say what failed: %q", ready.Message)
		}
		requireEvents(t, drain(rec), "Warning ReconcileError ")
		fail = false
		mustReconcile(t, r, name)
		requireCondition(t, s.getTenant(t, base, name), v1alpha1.ConditionReady, metav1.ConditionTrue, controller.ReasonReady)
	})

	t.Run("status write fails", func(t *testing.T) {
		defer guard(t)
		name := s.unique("ts-statusfail")
		s.tenantFixture(t, base, name)
		fail := true
		c := interceptor.NewClient(base, interceptor.Funcs{SubResourcePatch: func(ctx context.Context, w client.Client, sub string, o client.Object, p client.Patch, opts ...client.SubResourcePatchOption) error {
			if fail {
				return boom
			}
			return w.SubResource(sub).Patch(ctx, o, p, opts...)
		}})
		rec := newRecorder()
		r := &controller.TenantReconciler{Client: c, Recorder: rec}
		if _, err := reconcileOnce(t, r, name); !errors.Is(err, boom) {
			t.Fatalf("want the status write failure returned for retry, got %v", err)
		}
		if ev := drain(rec); len(ev) != 0 {
			t.Errorf("an event was emitted for a state that was not stored: %q", ev)
		}
		fail = false
		mustReconcile(t, r, name)
		requireEvents(t, drain(rec), "Normal Ready ")
	})
}

func TestTenantCleanupIsReportedWhileWaitingAndOnCompletion(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("ts-clean")
	s.tenantFixture(t, c, name)
	rec := newRecorder()
	r := &controller.TenantReconciler{Client: c, Recorder: rec}
	mustReconcile(t, r, name)
	drain(rec)

	s.delete(t, tenantsPath+"/"+name)
	mustReconcile(t, r, name)
	tn := s.getTenant(t, c, name)
	requireCondition(t, tn, v1alpha1.ConditionReady, metav1.ConditionFalse, controller.ReasonCleanupInProgress)
	requireEvents(t, drain(rec), "Normal CleanupInProgress ")
	rv := tn.ResourceVersion
	mustReconcile(t, r, name)
	if s.getTenant(t, c, name).ResourceVersion != rv || len(drain(rec)) != 0 {
		t.Error("waiting for the namespace wrote or emitted again")
	}

	s.finishNamespace(t, name)
	mustReconcile(t, r, name)
	if r := s.get(t, tenantsPath+"/"+name); r.Code != http.StatusNotFound {
		t.Fatalf("the Tenant must be gone, got %d", r.Code)
	}
	requireEvents(t, drain(rec), "Normal CleanupComplete ")
}

func TestTenantCleanupWithoutProofOfOwnershipIsAWarningAndKeepsTheFinalizer(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("ts-clean-conf")
	s.tenantFixture(t, c, name)
	rec := newRecorder()
	r := &controller.TenantReconciler{Client: c, Recorder: rec}
	mustReconcile(t, r, name)
	drain(rec)
	p := s.do(t, http.MethodPatch, "/api/v1/namespaces/"+name, "application/merge-patch+json", "application/json", []byte(`{"metadata":{"labels":{"`+controller.LabelTenantUID+`":null}}}`))
	if p.Code != http.StatusOK {
		t.Fatalf("patching namespace: %d %s", p.Code, p.Body)
	}
	s.delete(t, tenantsPath+"/"+name)
	mustReconcile(t, r, name)
	tn := s.getTenant(t, c, name)
	requireCondition(t, tn, v1alpha1.ConditionReady, metav1.ConditionFalse, controller.ReasonOwnershipConflict)
	if len(tn.Finalizers) != 1 {
		t.Errorf("finalizers = %v, want the finalizer kept", tn.Finalizers)
	}
	requireEvents(t, drain(rec), "Warning OwnershipConflict ")
}

// The real recorder: through the manager, an Event object exists for the Tenant.
func TestManagerRecordsARealEventForTheTenantBecomingReady(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	s.runManager(t)
	name := s.unique("ts-mgr")
	tn := s.tenantFixture(t, c, name)

	eventually(t, "the Tenant to be Ready", func() bool {
		got := s.getTenant(t, c, name)
		rc := meta.FindStatusCondition(got.Status.Conditions, v1alpha1.ConditionReady)
		return rc != nil && rc.Status == metav1.ConditionTrue
	})
	eventually(t, "a Ready event for the Tenant", func() bool {
		var list eventsv1.EventList
		if err := c.List(context.Background(), &list); err != nil {
			return false
		}
		for _, e := range list.Items {
			if e.Regarding.UID == tn.UID && e.Reason == controller.ReasonReady && e.Type == corev1.EventTypeNormal {
				return true
			}
		}
		return false
	})
	time.Sleep(2 * time.Second)
	var list eventsv1.EventList
	if err := c.List(context.Background(), &list); err != nil {
		t.Fatal(err)
	}
	n := 0
	var seen []string
	for _, e := range list.Items {
		if e.Regarding.UID == tn.UID {
			count := 1
			if e.Series != nil {
				count = int(e.Series.Count)
			}
			n += count
			seen = append(seen, e.Type+" "+e.Reason+": "+e.Note)
		}
	}
	if n != 1 {
		t.Errorf("the Tenant has %d event occurrence(s) after becoming Ready, want exactly 1 (no-op reconciles must not emit): %q", n, seen)
	}
}

// Watch-driven drift correction (not a timing claim: P1-T6 measures the 30 s target). Deleting or editing
// an owned child makes the manager restore it through the label-based watch mapping, and an unowned
// object in the same namespace is left alone.
func TestManagerRestoresDeletedAndEditedOwnedChildrenAndLeavesUnownedObjectsAlone(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	s.runManager(t)
	name := s.unique("ts-drift")
	s.tenantFixtureFrom(t, c, quotaTenantObj(name, "4", "8Gi", 10))
	eventually(t, "the Tenant to be Ready", func() bool {
		rc := meta.FindStatusCondition(s.getTenant(t, c, name).Status.Conditions, v1alpha1.ConditionReady)
		return rc != nil && rc.Status == metav1.ConditionTrue
	})
	unowned := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "not-ours", Namespace: name}, Data: map[string]string{"a": "b"}}
	if err := c.Create(context.Background(), unowned); err != nil {
		t.Fatal(err)
	}
	unownedRV := unowned.ResourceVersion

	// Edit: change the quota; it must come back.
	q := mustQuota(t, c, name)
	q.Spec.Hard[corev1.ResourcePods] = resource.MustParse("999")
	if err := c.Update(context.Background(), q); err != nil {
		t.Fatal(err)
	}
	eventually(t, "the edited quota to be restored", func() bool {
		got, err := getQuota(c, name)
		if err != nil {
			return false
		}
		p := got.Spec.Hard[corev1.ResourcePods]
		return p.Cmp(resource.MustParse("10")) == 0
	})

	// Delete each owned child in turn; each must come back (with a new UID).
	kinds := []struct {
		name string
		get  func() (client.Object, error)
	}{
		{"ResourceQuota", func() (client.Object, error) { return getQuota(c, name) }},
		{"LimitRange", func() (client.Object, error) {
			var o corev1.LimitRange
			return &o, c.Get(context.Background(), types.NamespacedName{Namespace: name, Name: controller.LimitRangeName}, &o)
		}},
		{"NetworkPolicy", func() (client.Object, error) {
			var o networkingv1.NetworkPolicy
			return &o, c.Get(context.Background(), types.NamespacedName{Namespace: name, Name: controller.NetworkPolicyName}, &o)
		}},
		{"Role", func() (client.Object, error) {
			var o rbacv1.Role
			return &o, c.Get(context.Background(), types.NamespacedName{Namespace: name, Name: controller.ReadRoleName}, &o)
		}},
		{"RoleBinding", func() (client.Object, error) {
			var o rbacv1.RoleBinding
			return &o, c.Get(context.Background(), types.NamespacedName{Namespace: name, Name: controller.ReadRoleName}, &o)
		}},
	}
	for _, k := range kinds {
		old, err := k.get()
		if err != nil {
			t.Fatalf("%s missing before the test: %v", k.name, err)
		}
		oldUID := old.GetUID()
		if err := c.Delete(context.Background(), old); err != nil {
			t.Fatal(err)
		}
		eventually(t, k.name+" to be recreated", func() bool {
			o, err := k.get()
			return err == nil && o.GetUID() != oldUID
		})
	}
	var cm corev1.ConfigMap
	if err := c.Get(context.Background(), types.NamespacedName{Namespace: name, Name: "not-ours"}, &cm); err != nil || cm.ResourceVersion != unownedRV {
		t.Errorf("the unowned ConfigMap was touched: %v (rv %s -> %s)", err, unownedRV, cm.ResourceVersion)
	}
}
