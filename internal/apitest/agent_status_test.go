package apitest

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/events"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

// Agent status and events (FR-CTL-6). Direct reconciler tests with a FakeRecorder so events are
// deterministic. envtest has no Deployment controller: markRolledOut plays its part by writing the
// Deployment's status subresource, and every test that uses it says so.

func agentRecWith(c client.Client, rec *events.FakeRecorder) *controller.AgentReconciler {
	return &controller.AgentReconciler{Client: c, Recorder: rec}
}

func acond(t *testing.T, a *v1alpha1.Agent, typ string) metav1.Condition {
	t.Helper()
	c := meta.FindStatusCondition(a.Status.Conditions, typ)
	if c == nil {
		t.Fatalf("condition %s missing; status = %+v", typ, a.Status)
	}
	return *c
}

func requireAgentState(t *testing.T, a *v1alpha1.Agent, reconciled, ready metav1.ConditionStatus, reconciledReason, readyReason string) {
	t.Helper()
	rc, rd := acond(t, a, v1alpha1.ConditionReconciled), acond(t, a, v1alpha1.ConditionReady)
	if rc.Status != reconciled || rc.Reason != reconciledReason {
		t.Errorf("Reconciled = %s/%s (%q), want %s/%s", rc.Status, rc.Reason, rc.Message, reconciled, reconciledReason)
	}
	if rd.Status != ready || rd.Reason != readyReason {
		t.Errorf("Ready = %s/%s (%q), want %s/%s", rd.Status, rd.Reason, rd.Message, ready, readyReason)
	}
	for _, c := range a.Status.Conditions {
		if c.Type != v1alpha1.ConditionReady && c.Type != v1alpha1.ConditionReconciled {
			t.Errorf("condition %s written although nothing here enforces it", c.Type)
		}
	}
}

// markRolledOut stands in for the Deployment controller: it records that the current generation was
// observed with the given replica counts.
func (s *testSuite) markRolledOut(t *testing.T, c client.Client, ns, name string, replicas, updated, available int32) {
	t.Helper()
	d := mustDeployment(t, c, ns, name)
	d.Status = appsv1.DeploymentStatus{ObservedGeneration: d.Generation, Replicas: replicas, UpdatedReplicas: updated, AvailableReplicas: available, ReadyReplicas: available}
	if err := c.Status().Update(context.Background(), d); err != nil {
		t.Fatalf("writing the stand-in Deployment status: %v", err)
	}
}

func TestAgentStatusFirstPassIsReconciledButNotReadyUntilTheDeploymentReports(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	rec := newRecorder()
	a := s.agentFixture(t, c, tn.Name, with(validAgent(s.unique("agent")), 3, "spec", "replicas"))
	r := agentRecWith(c, rec)
	mustAgentReconcile(t, r, tn.Name, a.Name)

	got := s.getAgent(t, c, tn.Name, a.Name)
	requireAgentState(t, got, metav1.ConditionTrue, metav1.ConditionFalse, controller.ReasonReconciled, controller.ReasonRolloutInProgress)
	if got.Status.ObservedGeneration != got.Generation || acond(t, got, v1alpha1.ConditionReady).ObservedGeneration != got.Generation {
		t.Errorf("observedGeneration %d / condition %d, want %d", got.Status.ObservedGeneration, acond(t, got, v1alpha1.ConditionReady).ObservedGeneration, got.Generation)
	}
	requireEvents(t, drain(rec), "Normal RolloutInProgress ")

	// The Deployment controller (stand-in) reports part of the rollout: still not Ready, and no churn.
	rv := got.ResourceVersion
	s.markRolledOut(t, c, tn.Name, a.Name, 3, 1, 1)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	if g := s.getAgent(t, c, tn.Name, a.Name); g.ResourceVersion != rv {
		t.Error("a partial rollout rewrote the status; messages must not carry the changing counts")
	}
	if ev := drain(rec); len(ev) != 0 {
		t.Errorf("a partial rollout emitted %q", ev)
	}

	// Everything updated and available: Ready, one transition event.
	s.markRolledOut(t, c, tn.Name, a.Name, 3, 3, 3)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	requireAgentState(t, s.getAgent(t, c, tn.Name, a.Name), metav1.ConditionTrue, metav1.ConditionTrue, controller.ReasonReconciled, controller.ReasonReady)
	requireEvents(t, drain(rec), "Normal Ready ")

	// Steady state: nothing is written and nothing is emitted.
	rv = s.getAgent(t, c, tn.Name, a.Name).ResourceVersion
	for i := 0; i < 4; i++ {
		mustAgentReconcile(t, r, tn.Name, a.Name)
	}
	if s.getAgent(t, c, tn.Name, a.Name).ResourceVersion != rv || len(drain(rec)) != 0 {
		t.Error("repeated identical passes wrote the status or emitted an event")
	}
}

func TestAgentNotReadyWhileTheDeploymentHasNotObservedTheCurrentGenerationOrHasOldReplicas(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	r := agentRec(c)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	s.markRolledOut(t, c, tn.Name, a.Name, 1, 1, 1)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	requireAgentState(t, s.getAgent(t, c, tn.Name, a.Name), metav1.ConditionTrue, metav1.ConditionTrue, controller.ReasonReconciled, controller.ReasonReady)

	// A spec change moves the Deployment's generation; its stale status must not read as Ready.
	s.patchAgent(t, tn.Name, a.Name, `{"spec":{"image":"registry.example.invalid/team-a/agent:2.0.0"}}`)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	got := s.getAgent(t, c, tn.Name, a.Name)
	requireAgentState(t, got, metav1.ConditionTrue, metav1.ConditionFalse, controller.ReasonReconciled, controller.ReasonRolloutInProgress)
	if got.Status.ObservedGeneration != got.Generation {
		t.Errorf("observedGeneration = %d, want %d: the spec was applied", got.Status.ObservedGeneration, got.Generation)
	}

	// Old replicas still around (replicas above the desired count) is not a finished rollout.
	d := mustDeployment(t, c, tn.Name, a.Name)
	d.Status = appsv1.DeploymentStatus{ObservedGeneration: d.Generation, Replicas: 2, UpdatedReplicas: 1, AvailableReplicas: 1, ReadyReplicas: 1}
	if err := c.Status().Update(context.Background(), d); err != nil {
		t.Fatal(err)
	}
	mustAgentReconcile(t, r, tn.Name, a.Name)
	requireAgentState(t, s.getAgent(t, c, tn.Name, a.Name), metav1.ConditionTrue, metav1.ConditionFalse, controller.ReasonReconciled, controller.ReasonRolloutInProgress)
}

func (s *testSuite) patchAgent(t *testing.T, ns, name, patch string) {
	t.Helper()
	p := s.do(t, http.MethodPatch, agentsPath(ns)+"/"+name, "application/merge-patch+json", "application/json", []byte(patch))
	if p.Code != http.StatusOK {
		t.Fatalf("patching Agent %s/%s: %d %s", ns, name, p.Code, p.Body)
	}
}

func TestAgentScaledToZeroIsReconciledButNeverReady(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	rec := newRecorder()
	a := s.agentFixture(t, c, tn.Name, with(validAgent(s.unique("agent")), 0, "spec", "replicas"))
	r := agentRecWith(c, rec)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	requireAgentState(t, s.getAgent(t, c, tn.Name, a.Name), metav1.ConditionTrue, metav1.ConditionFalse, controller.ReasonReconciled, controller.ReasonScaledToZero)
	requireEvents(t, drain(rec), "Normal ScaledToZero ")

	// Even a Deployment status that looks complete (zero of zero) is not Ready.
	s.markRolledOut(t, c, tn.Name, a.Name, 0, 0, 0)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	requireAgentState(t, s.getAgent(t, c, tn.Name, a.Name), metav1.ConditionTrue, metav1.ConditionFalse, controller.ReasonReconciled, controller.ReasonScaledToZero)
	if len(drain(rec)) != 0 {
		t.Error("an unchanged zero-replica state emitted an event")
	}
}

func TestAgentObservedGenerationAdvancesOnlyOnAFullPass(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	rec := newRecorder()
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	r := agentRecWith(c, rec)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	g1 := s.getAgent(t, c, tn.Name, a.Name).Generation
	drain(rec)

	// An invalid spec (request above limit) is refused before any child write.
	s.patchAgent(t, tn.Name, a.Name, `{"spec":{"resources":{"requests":{"cpu":"2"}}}}`)
	depRV := mustDeployment(t, c, tn.Name, a.Name).ResourceVersion
	mustAgentReconcile(t, r, tn.Name, a.Name)
	got := s.getAgent(t, c, tn.Name, a.Name)
	requireAgentState(t, got, metav1.ConditionFalse, metav1.ConditionFalse, controller.ReasonInvalidResources, controller.ReasonInvalidResources)
	if got.Status.ObservedGeneration != g1 || got.Generation == g1 {
		t.Errorf("observedGeneration %d, generation %d: an unapplied spec must not be claimed (was %d)", got.Status.ObservedGeneration, got.Generation, g1)
	}
	if acond(t, got, v1alpha1.ConditionReady).ObservedGeneration != got.Generation || !strings.Contains(acond(t, got, v1alpha1.ConditionReady).Message, "requests.cpu") {
		t.Errorf("the failure must be recorded against the current generation and name the field: %+v", acond(t, got, v1alpha1.ConditionReady))
	}
	if mustDeployment(t, c, tn.Name, a.Name).ResourceVersion != depRV {
		t.Error("the Deployment changed although the spec is invalid")
	}
	requireEvents(t, drain(rec), "Warning InvalidResources ")

	// The same failure again: no write and no event.
	rv := got.ResourceVersion
	mustAgentReconcile(t, r, tn.Name, a.Name)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	if s.getAgent(t, c, tn.Name, a.Name).ResourceVersion != rv || len(drain(rec)) != 0 {
		t.Error("a repeated identical failure wrote the status or emitted an event")
	}

	// Fixing it recovers and the generation advances.
	s.patchAgent(t, tn.Name, a.Name, `{"spec":{"resources":{"requests":{"cpu":"100m"}}}}`)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	got = s.getAgent(t, c, tn.Name, a.Name)
	requireAgentState(t, got, metav1.ConditionTrue, metav1.ConditionFalse, controller.ReasonReconciled, controller.ReasonRolloutInProgress)
	if got.Status.ObservedGeneration != got.Generation {
		t.Errorf("observedGeneration = %d, want %d after recovery", got.Status.ObservedGeneration, got.Generation)
	}
}

func TestAgentUnprovedOwnershipIsReportedOnceAndNeverReady(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	rec := newRecorder()
	r := agentRecWith(c, rec)

	t.Run("not a Tenant namespace", func(t *testing.T) {
		defer guard(t)
		a := s.agentFixture(t, c, "default", validAgent(s.unique("agent")))
		mustAgentReconcile(t, r, "default", a.Name)
		got := s.getAgent(t, c, "default", a.Name)
		requireAgentState(t, got, metav1.ConditionFalse, metav1.ConditionFalse, controller.ReasonNamespaceNotManaged, controller.ReasonNamespaceNotManaged)
		if got.Status.ObservedGeneration != 0 {
			t.Errorf("observedGeneration = %d, want 0", got.Status.ObservedGeneration)
		}
		requireEvents(t, drain(rec), "Warning NamespaceNotManaged ")
		rv := got.ResourceVersion
		mustAgentReconcile(t, r, "default", a.Name)
		if s.getAgent(t, c, "default", a.Name).ResourceVersion != rv || len(drain(rec)) != 0 {
			t.Error("a repeated identical report wrote or emitted again")
		}
	})

	t.Run("a foreign child after Ready", func(t *testing.T) {
		defer guard(t)
		tn := s.tenantNS(t, c)
		a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
		mustAgentReconcile(t, r, tn.Name, a.Name)
		s.markRolledOut(t, c, tn.Name, a.Name, 1, 1, 1)
		mustAgentReconcile(t, r, tn.Name, a.Name)
		requireAgentState(t, s.getAgent(t, c, tn.Name, a.Name), metav1.ConditionTrue, metav1.ConditionTrue, controller.ReasonReconciled, controller.ReasonReady)
		drain(rec)
		if err := c.Delete(context.Background(), mustService(t, c, tn.Name, a.Name)); err != nil {
			t.Fatal(err)
		}
		if err := c.Create(context.Background(), &corev1.Service{
			ObjectMeta: metav1.ObjectMeta{Name: a.Name, Namespace: tn.Name},
			Spec:       corev1.ServiceSpec{Ports: []corev1.ServicePort{{Port: 1234}}},
		}); err != nil {
			t.Fatal(err)
		}
		mustAgentReconcile(t, r, tn.Name, a.Name)
		requireAgentState(t, s.getAgent(t, c, tn.Name, a.Name), metav1.ConditionFalse, metav1.ConditionFalse, controller.ReasonOwnershipConflict, controller.ReasonOwnershipConflict)
		requireEvents(t, drain(rec), "Warning OwnershipConflict ")
	})
}

func TestAgentAPIFailuresAreNeverReadyAndAStatusWriteFailureEmitsNoEvent(t *testing.T) {
	defer guard(t)
	s := need(t)
	base := s.typedClient(t)
	tn := s.tenantNS(t, base)
	boom := errors.New("injected API failure")

	t.Run("a child write fails", func(t *testing.T) {
		defer guard(t)
		a := s.agentFixture(t, base, tn.Name, validAgent(s.unique("agent")))
		fail := true
		c := interceptor.NewClient(base, interceptor.Funcs{Create: func(ctx context.Context, w client.WithWatch, o client.Object, opts ...client.CreateOption) error {
			if _, ok := o.(*appsv1.Deployment); ok && fail {
				return boom
			}
			return w.Create(ctx, o, opts...)
		}})
		rec := newRecorder()
		r := agentRecWith(c, rec)
		if _, err := r.Reconcile(context.Background(), agentReq(tn.Name, a.Name)); !errors.Is(err, boom) {
			t.Fatalf("want the injected error returned for retry, got %v", err)
		}
		got := s.getAgent(t, base, tn.Name, a.Name)
		requireAgentState(t, got, metav1.ConditionFalse, metav1.ConditionFalse, controller.ReasonReconcileError, controller.ReasonReconcileError)
		if !strings.Contains(acond(t, got, v1alpha1.ConditionReady).Message, "injected API failure") || got.Status.ObservedGeneration != 0 {
			t.Errorf("message %q observedGeneration %d", acond(t, got, v1alpha1.ConditionReady).Message, got.Status.ObservedGeneration)
		}
		requireEvents(t, drain(rec), "Warning ReconcileError ")
		fail = false
		mustAgentReconcile(t, r, tn.Name, a.Name)
		requireAgentState(t, s.getAgent(t, base, tn.Name, a.Name), metav1.ConditionTrue, metav1.ConditionFalse, controller.ReasonReconciled, controller.ReasonRolloutInProgress)
	})

	t.Run("a child update fails after Ready", func(t *testing.T) {
		defer guard(t)
		a := s.agentFixture(t, base, tn.Name, validAgent(s.unique("agent")))
		r0 := agentRec(base)
		mustAgentReconcile(t, r0, tn.Name, a.Name)
		s.markRolledOut(t, base, tn.Name, a.Name, 1, 1, 1)
		mustAgentReconcile(t, r0, tn.Name, a.Name)
		requireAgentState(t, s.getAgent(t, base, tn.Name, a.Name), metav1.ConditionTrue, metav1.ConditionTrue, controller.ReasonReconciled, controller.ReasonReady)
		s.patchAgent(t, tn.Name, a.Name, `{"spec":{"replicas":2}}`)
		c := interceptor.NewClient(base, interceptor.Funcs{Update: func(ctx context.Context, w client.WithWatch, o client.Object, opts ...client.UpdateOption) error {
			if _, ok := o.(*appsv1.Deployment); ok {
				return boom
			}
			return w.Update(ctx, o, opts...)
		}})
		if _, err := agentRec(c).Reconcile(context.Background(), agentReq(tn.Name, a.Name)); !errors.Is(err, boom) {
			t.Fatalf("want the injected error, got %v", err)
		}
		requireAgentState(t, s.getAgent(t, base, tn.Name, a.Name), metav1.ConditionFalse, metav1.ConditionFalse, controller.ReasonReconcileError, controller.ReasonReconcileError)
	})

	t.Run("the status write fails", func(t *testing.T) {
		defer guard(t)
		a := s.agentFixture(t, base, tn.Name, validAgent(s.unique("agent")))
		fail := true
		c := interceptor.NewClient(base, interceptor.Funcs{SubResourcePatch: func(ctx context.Context, w client.Client, sub string, o client.Object, p client.Patch, opts ...client.SubResourcePatchOption) error {
			if fail {
				return boom
			}
			return w.SubResource(sub).Patch(ctx, o, p, opts...)
		}})
		rec := newRecorder()
		r := agentRecWith(c, rec)
		if _, err := r.Reconcile(context.Background(), agentReq(tn.Name, a.Name)); !errors.Is(err, boom) {
			t.Fatalf("want the status write failure returned for retry, got %v", err)
		}
		if ev := drain(rec); len(ev) != 0 {
			t.Errorf("an event was emitted for a state that was not stored: %q", ev)
		}
		fail = false
		mustAgentReconcile(t, r, tn.Name, a.Name)
		requireEvents(t, drain(rec), "Normal RolloutInProgress ")
	})
}

func TestAgentImmutableFieldDifferenceIsReportedWithItsOwnReason(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	d := controller.DesiredDeployment(tn, a)
	d.Spec.Selector = &metav1.LabelSelector{MatchLabels: map[string]string{"app": "other"}}
	d.Spec.Template.Labels = map[string]string{"app": "other"}
	if err := c.Create(context.Background(), d); err != nil {
		t.Fatal(err)
	}
	rec := newRecorder()
	mustAgentReconcile(t, agentRecWith(c, rec), tn.Name, a.Name)
	requireAgentState(t, s.getAgent(t, c, tn.Name, a.Name), metav1.ConditionFalse, metav1.ConditionFalse, controller.ReasonImmutableField, controller.ReasonImmutableField)
	requireEvents(t, drain(rec), "Warning ImmutableFieldConflict ")
}

func TestAgentBeingDeletedGetsNoStatusWrite(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	obj := validAgent(s.unique("agent"))
	obj["metadata"].(map[string]any)["finalizers"] = []any{"test.agentplane.io/hold"}
	a := s.agentFixture(t, c, tn.Name, obj)
	t.Cleanup(func() {
		s.do(t, http.MethodPatch, agentsPath(tn.Name)+"/"+a.Name, "application/merge-patch+json", "application/json", []byte(`{"metadata":{"finalizers":null}}`))
	})
	rec := newRecorder()
	r := agentRecWith(c, rec)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	drain(rec)
	s.delete(t, agentsPath(tn.Name)+"/"+a.Name)
	rv := s.getAgent(t, c, tn.Name, a.Name).ResourceVersion
	mustAgentReconcile(t, r, tn.Name, a.Name)
	if s.getAgent(t, c, tn.Name, a.Name).ResourceVersion != rv || len(drain(rec)) != 0 {
		t.Error("a terminating Agent was written or announced")
	}
}
