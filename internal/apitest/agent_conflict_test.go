package apitest

import (
	"context"
	"errors"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

// Optimistic-concurrency conflicts on an Agent's Deployment (P1-T3-F1), against a real API server.
//
// A conflict is produced for real: just before the controller's Update of the Deployment is sent, a
// second client writes the Deployment's status subresource, which changes its resourceVersion, so the API
// server rejects the controller's stale write with 409 Conflict. LIMIT OF THIS TEST: envtest does not run
// the Kubernetes Deployment controller, so that status write is a labelled stand-in for it; these tests
// prove how the Agent controller reacts to a 409, not that the Deployment controller produces one.

// conflictEnv wraps the controller's client. beforeUpdate runs just before each Deployment Update is sent
// (attempt is 1-based); the wrapper records every Update attempt and the error the API server returned.
type conflictEnv struct {
	updates  []error // one entry per Deployment Update attempt: the real API result
	failWith error   // when set, the Deployment Update returns this instead of being sent
}

func (e *conflictEnv) client(base client.Client, beforeUpdate func(attempt int)) client.Client {
	return interceptor.NewClient(base.(client.WithWatch), interceptor.Funcs{
		Update: func(ctx context.Context, w client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
			if _, ok := obj.(*appsv1.Deployment); !ok {
				return w.Update(ctx, obj, opts...)
			}
			if e.failWith != nil {
				e.updates = append(e.updates, e.failWith)
				return e.failWith
			}
			if beforeUpdate != nil {
				beforeUpdate(len(e.updates) + 1)
			}
			err := w.Update(ctx, obj, opts...)
			e.updates = append(e.updates, err)
			return err
		},
	})
}

// standInDeploymentStatusWrite plays the Deployment controller: it writes the Deployment status, which
// changes the resourceVersion the controller read.
func standInDeploymentStatusWrite(t *testing.T, c client.Client, ns, name string, observed int64) {
	t.Helper()
	d := mustDeployment(t, c, ns, name)
	d.Status.ObservedGeneration = observed
	if err := c.Status().Update(context.Background(), d); err != nil {
		t.Fatalf("the stand-in status write failed: %v", err)
	}
}

// driftedAgent returns a reconciled Agent whose Deployment replicas were changed behind its back.
func (s *testSuite) driftedAgent(t *testing.T, c client.Client) (*v1alpha1.Tenant, *v1alpha1.Agent) {
	t.Helper()
	tn := s.tenantNS(t, c)
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	mustAgentReconcile(t, agentRec(c), tn.Name, a.Name)
	d := mustDeployment(t, c, tn.Name, a.Name)
	d.Spec.Replicas = ptr.To(int32(9))
	if err := c.Update(context.Background(), d); err != nil {
		t.Fatalf("drifting the Deployment: %v", err)
	}
	return tn, a
}

func TestATransientRealConflictOnTheDeploymentIsRetriedWithoutAFalseFailure(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn, a := s.driftedAgent(t, c)

	env := &conflictEnv{}
	rec := newRecorder()
	r := &controller.AgentReconciler{Client: env.client(c, func(attempt int) {
		if attempt == 1 {
			standInDeploymentStatusWrite(t, c, tn.Name, a.Name, 5) // stand-in for the Deployment controller
		}
	}), Reader: c, Recorder: rec}
	before := s.getAgent(t, c, tn.Name, a.Name)
	drain(rec)

	if _, err := r.Reconcile(context.Background(), agentReq(tn.Name, a.Name)); err != nil {
		t.Fatalf("a conflict that clears must not fail the reconcile: %v", err)
	}
	if len(env.updates) != 2 {
		t.Fatalf("Deployment update attempts = %d (%v), want 2: one rejected, one accepted", len(env.updates), env.updates)
	}
	if !apierrors.IsConflict(env.updates[0]) {
		t.Fatalf("the first update returned %v, want the API server's 409 Conflict (the stale write)", env.updates[0])
	}
	if env.updates[1] != nil {
		t.Fatalf("the retry returned %v, want success", env.updates[1])
	}
	got := mustDeployment(t, c, tn.Name, a.Name)
	if !equalDeploymentShape(got, controller.DesiredDeployment(tn, a)) || *got.Spec.Replicas != *controller.DesiredDeployment(tn, a).Spec.Replicas {
		t.Errorf("the desired Deployment was not restored: replicas %d", *got.Spec.Replicas)
	}
	if got.Status.ObservedGeneration != 5 {
		t.Errorf("the stand-in's status write (%d) must survive the controller's update", got.Status.ObservedGeneration)
	}
	after := s.getAgent(t, c, tn.Name, a.Name)
	requireNoReconcileFailure(t, after)
	if after.Status.ObservedGeneration != before.Generation {
		t.Errorf("observedGeneration %d, want %d", after.Status.ObservedGeneration, before.Generation)
	}
	for _, e := range drain(rec) {
		if len(e) >= 7 && e[:7] == "Warning" {
			t.Errorf("a handled conflict emitted %q", e)
		}
	}
}

func requireNoReconcileFailure(t *testing.T, a *v1alpha1.Agent) {
	t.Helper()
	rc := acond(t, a, v1alpha1.ConditionReconciled)
	if rc.Status != "True" || rc.Reason == controller.ReasonReconcileError {
		t.Errorf("Reconciled = %s/%s (%q), want True and not ReconcileError", rc.Status, rc.Reason, rc.Message)
	}
	for _, c := range a.Status.Conditions {
		if c.Reason == controller.ReasonReconcileError {
			t.Errorf("condition %s carries ReconcileError: %+v", c.Type, c)
		}
	}
}

func TestAPersistentRealConflictIsBoundedAndStaysVisible(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn, a := s.driftedAgent(t, c)

	env := &conflictEnv{}
	rec := newRecorder()
	r := &controller.AgentReconciler{Client: env.client(c, func(attempt int) {
		standInDeploymentStatusWrite(t, c, tn.Name, a.Name, int64(attempt)) // every attempt is stale
	}), Reader: c, Recorder: rec}
	drain(rec)

	_, err := r.Reconcile(context.Background(), agentReq(tn.Name, a.Name))
	if err == nil || !apierrors.IsConflict(errors.Unwrap(err)) && !apierrors.IsConflict(err) {
		t.Fatalf("a persistent conflict must surface as an error, got %v", err)
	}
	if n := len(env.updates); n < 2 || n > 4 {
		t.Fatalf("update attempts = %d, want bounded (client-go's default conflict backoff is 4 steps) and more than one", n)
	}
	for i, e := range env.updates {
		if !apierrors.IsConflict(e) {
			t.Errorf("attempt %d returned %v, want the API server's 409", i+1, e)
		}
	}
	after := s.getAgent(t, c, tn.Name, a.Name)
	rc := acond(t, after, v1alpha1.ConditionReconciled)
	if rc.Status != "False" || rc.Reason != controller.ReasonReconcileError {
		t.Errorf("Reconciled = %s/%s, want False/ReconcileError: exhausted retries must stay visible", rc.Status, rc.Reason)
	}
	requireEvents(t, drain(rec), "Warning ReconcileError ")
}

func TestANonConflictUpdateErrorOnTheDeploymentIsNotRetriedAndStaysVisible(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn, a := s.driftedAgent(t, c)

	env := &conflictEnv{failWith: apierrors.NewForbidden(schema.GroupResource{Group: "apps", Resource: "deployments"}, a.Name, errors.New("denied"))}
	rec := newRecorder()
	r := &controller.AgentReconciler{Client: env.client(c, nil), Reader: c, Recorder: rec}
	drain(rec)
	if _, err := r.Reconcile(context.Background(), agentReq(tn.Name, a.Name)); err == nil {
		t.Fatal("a non-conflict error must be returned")
	}
	if len(env.updates) != 1 {
		t.Errorf("update attempts = %d, want 1: only conflicts are retried", len(env.updates))
	}
	rc := acond(t, s.getAgent(t, c, tn.Name, a.Name), v1alpha1.ConditionReconciled)
	if rc.Status != "False" || rc.Reason != controller.ReasonReconcileError {
		t.Errorf("Reconciled = %s/%s, want False/ReconcileError", rc.Status, rc.Reason)
	}
	requireEvents(t, drain(rec), "Warning ReconcileError ")
}

func TestADeploymentThatBecomesForeignDuringAConflictIsNeverWrittenByTheRetry(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn, a := s.driftedAgent(t, c)

	env := &conflictEnv{}
	rec := newRecorder()
	r := &controller.AgentReconciler{Client: env.client(c, func(attempt int) {
		if attempt == 1 {
			// another party takes the Deployment over between the controller's read and its write
			d := mustDeployment(t, c, tn.Name, a.Name)
			d.OwnerReferences = nil
			d.Labels[controller.LabelAgentUID] = "someone-elses"
			if err := c.Update(context.Background(), d); err != nil {
				t.Fatalf("the takeover: %v", err)
			}
		}
	}), Reader: c, Recorder: rec}
	drain(rec)

	if _, err := r.Reconcile(context.Background(), agentReq(tn.Name, a.Name)); err != nil {
		t.Fatalf("an ownership refusal is a status, not an error: %v", err)
	}
	if len(env.updates) != 1 || !apierrors.IsConflict(env.updates[0]) {
		t.Fatalf("update attempts = %v, want exactly the one rejected write and no retry write", env.updates)
	}
	got := mustDeployment(t, c, tn.Name, a.Name)
	if *got.Spec.Replicas != 9 || len(got.OwnerReferences) != 0 || got.Labels[controller.LabelAgentUID] != "someone-elses" {
		t.Errorf("the foreign Deployment was written or adopted: replicas %d refs %v labels %v", *got.Spec.Replicas, got.OwnerReferences, got.Labels)
	}
	rc := acond(t, s.getAgent(t, c, tn.Name, a.Name), v1alpha1.ConditionReconciled)
	if rc.Status != "False" || rc.Reason != controller.ReasonOwnershipConflict {
		t.Errorf("Reconciled = %s/%s, want False/OwnershipConflict", rc.Status, rc.Reason)
	}
}
