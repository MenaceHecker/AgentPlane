package controller

import (
	"context"
	"fmt"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

// What the Agent status says (FR-CTL-6, ADR-009 decision 10) is observed state only:
//   - Reconciled is True when the current generation passed validation and the ServiceAccount, the
//     Deployment and the Service match the Agent. It is False, with the reason, for an unproved owner,
//     invalid resources, a foreign or immutable-field conflict, or an API failure.
//   - Ready is the Deployment's observed availability: True only when the Deployment controller has
//     observed the current generation and every desired replica is updated and available. Zero replicas
//     is Reconciled but not Ready (ScaledToZero). A Ready claim is about the Deployment, not about
//     whether the application serves traffic.
//   - status.observedGeneration advances only on a Reconciled pass.
//   - Nothing is written and no event is emitted when the computed state equals the stored one. Messages
//     contain no changing numbers (only the desired replica count) so progress does not cause churn.
//   - BudgetExhausted and PolicyViolation are never written: nothing here enforces them.

const (
	reconciledMessage = "the ServiceAccount, Deployment and Service match the Agent"
)

// rolloutState reads the Deployment the pass just made or found and returns Ready and why.
func rolloutState(a *v1alpha1.Agent, d *appsv1.Deployment) (ready bool, reason, message string) {
	n := DesiredReplicas(a)
	if n == 0 {
		return false, ReasonScaledToZero, "the Agent is scaled to zero replicas"
	}
	if d != nil && d.Status.ObservedGeneration >= d.Generation && d.Status.UpdatedReplicas == n && d.Status.AvailableReplicas == n && d.Status.Replicas == n {
		return true, ReasonReady, fmt.Sprintf("all %d replica(s) of the Deployment are updated and available", n)
	}
	// One message for every in-progress sub-state (not yet observed, partly updated, old replicas left),
	// so progress does not rewrite the status or emit events. Only the desired count appears in it.
	return false, ReasonRolloutInProgress, fmt.Sprintf("waiting for the Deployment to report %d replica(s) updated and available", n)
}

// agentConditions builds the two conditions for an outcome.
func agentConditions(a *v1alpha1.Agent, out agentOutcome) []metav1.Condition {
	reason := out.reason
	if reason == "" {
		reason = ReasonReconcileError
	}
	if !out.reconciled {
		return []metav1.Condition{
			{Type: v1alpha1.ConditionReady, Status: metav1.ConditionFalse, Reason: reason, Message: out.message, ObservedGeneration: a.Generation},
			{Type: v1alpha1.ConditionReconciled, Status: metav1.ConditionFalse, Reason: reason, Message: out.message, ObservedGeneration: a.Generation},
		}
	}
	ready := metav1.ConditionFalse
	if out.ready {
		ready = metav1.ConditionTrue
	}
	return []metav1.Condition{
		{Type: v1alpha1.ConditionReady, Status: ready, Reason: out.reason, Message: out.message, ObservedGeneration: a.Generation},
		{Type: v1alpha1.ConditionReconciled, Status: metav1.ConditionTrue, Reason: ReasonReconciled, Message: reconciledMessage, ObservedGeneration: a.Generation},
	}
}

// report writes the status when it changed and then emits one event when a condition's status, reason
// or message changed. A failed status write is returned and emits nothing.
func (r *AgentReconciler) report(ctx context.Context, a *v1alpha1.Agent, out agentOutcome) error {
	type tuple struct{ status, reason, message string }
	snap := func(typ string) (tuple, bool) {
		c := meta.FindStatusCondition(a.Status.Conditions, typ)
		if c == nil {
			return tuple{}, false
		}
		return tuple{string(c.Status), c.Reason, c.Message}, true
	}
	prevReady, hadReady := snap(v1alpha1.ConditionReady)
	prevRec, hadRec := snap(v1alpha1.ConditionReconciled)

	base := a.DeepCopy()
	for _, c := range agentConditions(a, out) {
		meta.SetStatusCondition(&a.Status.Conditions, c)
	}
	if out.reconciled {
		a.Status.ObservedGeneration = a.Generation
	}
	if equality.Semantic.DeepEqual(base.Status, a.Status) {
		return nil
	}
	if err := r.Client.Status().Patch(ctx, a, client.MergeFrom(base)); err != nil {
		return fmt.Errorf("writing the Agent status: %w", err)
	}
	nowReady, _ := snap(v1alpha1.ConditionReady)
	nowRec, _ := snap(v1alpha1.ConditionReconciled)
	if r.Recorder != nil && (!hadReady || !hadRec || prevReady != nowReady || prevRec != nowRec) {
		reason, typ := nowReady.reason, corev1.EventTypeNormal
		if !out.reconciled {
			typ = corev1.EventTypeWarning
		}
		r.Recorder.Eventf(a, nil, typ, reason, "Reconcile", "%s", nowReady.message)
	}
	return nil
}
