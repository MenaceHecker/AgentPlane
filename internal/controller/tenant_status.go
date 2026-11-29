package controller

import (
	"context"
	"fmt"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

// The status the controller writes is observed state only (FR-CTL-6):
//   - Ready is True only on a pass that found the namespace and every owned child in place and matching
//     the Tenant as it is now; every other outcome (invalid name, conflict, API failure, cleanup)
//     is False with its reason. A NetworkPolicy being present says nothing about enforcement.
//   - Reconciled follows Ready: it says the current generation was applied in full.
//   - status.observedGeneration advances only on such a full pass, so it never claims spec the
//     controller has not applied. Each condition's own observedGeneration is the generation that
//     condition describes (a failure of generation N is recorded against N).
//   - Nothing is written, and no event is emitted, when the computed state equals what is stored.

const readyMessage = "the namespace, resource quota, limit range, network policy and read access are in place"

// conditionsFor builds the two conditions for an outcome.
func conditionsFor(t *v1alpha1.Tenant, out outcome) []metav1.Condition {
	ready, reconciled := metav1.ConditionFalse, metav1.ConditionFalse
	readyReason, reconciledReason := out.reason, out.reason
	msg := out.message
	if out.ready {
		ready, reconciled = metav1.ConditionTrue, metav1.ConditionTrue
		readyReason, reconciledReason = ReasonReady, ReasonReconciled
		msg = readyMessage
	}
	if readyReason == "" {
		readyReason, reconciledReason = ReasonReconcileError, ReasonReconcileError
	}
	return []metav1.Condition{
		{Type: v1alpha1.ConditionReady, Status: ready, Reason: readyReason, Message: msg, ObservedGeneration: t.Generation},
		{Type: v1alpha1.ConditionReconciled, Status: reconciled, Reason: reconciledReason, Message: msg, ObservedGeneration: t.Generation},
	}
}

// report writes the status for an outcome when it changed and then emits one event for a changed
// Ready condition. A status write failure is returned, and no event is emitted for a state that was
// not stored.
func (r *TenantReconciler) report(ctx context.Context, t *v1alpha1.Tenant, out outcome) error {
	if out.reason == ReasonCleanupComplete {
		return nil // the Tenant is going away; there is no status left to write
	}
	before := meta.FindStatusCondition(t.Status.Conditions, v1alpha1.ConditionReady)
	var prev metav1.Condition
	if before != nil {
		prev = *before
	}
	base := t.DeepCopy()
	for _, c := range conditionsFor(t, out) {
		meta.SetStatusCondition(&t.Status.Conditions, c)
	}
	if out.ready {
		t.Status.ObservedGeneration = t.Generation
	}
	if equality.Semantic.DeepEqual(base.Status, t.Status) {
		return nil
	}
	if err := r.Client.Status().Patch(ctx, t, client.MergeFrom(base)); err != nil {
		return fmt.Errorf("writing the Tenant status: %w", err)
	}
	now := meta.FindStatusCondition(t.Status.Conditions, v1alpha1.ConditionReady)
	if now != nil && (before == nil || prev.Status != now.Status || prev.Reason != now.Reason || prev.Message != now.Message) {
		action := "Reconcile"
		if !t.DeletionTimestamp.IsZero() {
			action = "Cleanup"
		}
		r.event(t, eventType(out), now.Reason, action, now.Message)
	}
	return nil
}

// eventType: Normal for healthy progress, Warning for anything that needs attention.
func eventType(out outcome) string {
	switch {
	case out.ready, out.reason == ReasonCleanupInProgress, out.reason == ReasonCleanupComplete:
		return corev1.EventTypeNormal
	}
	return corev1.EventTypeWarning
}
