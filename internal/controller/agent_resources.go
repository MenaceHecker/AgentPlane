package controller

import (
	"context"
	"fmt"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/selection"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

// AgentLabels are the four labels every child carries: the Tenant's name and UID and the Agent's name
// and UID. The selector of the Deployment and the Service uses exactly these.
func AgentLabels(t *v1alpha1.Tenant, a *v1alpha1.Agent) map[string]string {
	return map[string]string{
		LabelTenant:    t.Name,
		LabelTenantUID: string(t.UID),
		LabelAgent:     a.Name,
		LabelAgentUID:  string(a.UID),
	}
}

// agentControllerRef makes the Agent the controller owner of a child in the same namespace. It never
// names the Tenant (a cluster-scoped owner of a namespaced object) and sets blockOwnerDeletion false
// so the manager does not need permission to update the Agent's finalizers.
func agentControllerRef(a *v1alpha1.Agent) metav1.OwnerReference {
	return metav1.OwnerReference{
		APIVersion:         v1alpha1.GroupVersion.String(),
		Kind:               "Agent",
		Name:               a.Name,
		UID:                a.UID,
		Controller:         ptr.To(true),
		BlockOwnerDeletion: ptr.To(false),
	}
}

func agentChildMeta(t *v1alpha1.Tenant, a *v1alpha1.Agent) metav1.ObjectMeta {
	return metav1.ObjectMeta{
		Name:            a.Name,
		Namespace:       a.Namespace,
		Labels:          AgentLabels(t, a),
		OwnerReferences: []metav1.OwnerReference{agentControllerRef(a)},
	}
}

// IsOwnedByAgent reports whether obj is one of a's children: all four labels match exactly and the
// controller ownerReference names this Agent's UID. A leftover of an earlier Agent with the same name
// (other UID) is therefore foreign until it is garbage collected.
func IsOwnedByAgent(obj metav1.Object, t *v1alpha1.Tenant, a *v1alpha1.Agent) bool {
	if t.UID == "" || a.UID == "" {
		return false
	}
	l := obj.GetLabels()
	for k, v := range AgentLabels(t, a) {
		if l[k] != v {
			return false
		}
	}
	ref := metav1.GetControllerOf(obj)
	return ref != nil && ref.UID == a.UID && ref.Kind == "Agent" && ref.APIVersion == v1alpha1.GroupVersion.String() && ref.Name == a.Name
}

// agentStep makes one child exist and match. done=true stops the pass with the outcome.
type agentStep func(ctx context.Context) (agentOutcome, bool)

// steps lists the children in the order they are applied.
func (r *AgentReconciler) steps(t *v1alpha1.Tenant, a *v1alpha1.Agent) []agentStep {
	return []agentStep{
		func(ctx context.Context) (agentOutcome, bool) {
			return ensureAgentChild(ctx, r, t, a, "ServiceAccount", DesiredServiceAccount(t, a), func() *corev1.ServiceAccount { return &corev1.ServiceAccount{} }, applyServiceAccount)
		},
	}
}

// ensureAgentChild makes one child exist and match. The existing object is read through the uncached
// reader. An object that is not provably this Agent's is left untouched and reported as a conflict. An
// owned object is updated only when its managed fields differ, and only those fields are replaced.
// apply returns whether it changed the object and, when a difference cannot be fixed by an update
// (an immutable field), a message instead: nothing is deleted or recreated in that case.
func ensureAgentChild[T client.Object](ctx context.Context, r *AgentReconciler, t *v1alpha1.Tenant, a *v1alpha1.Agent, kind string, desired T, empty func() T, apply func(existing, desired T) (changed bool, blocked string)) (agentOutcome, bool) {
	key := client.ObjectKeyFromObject(desired)
	existing := empty()
	err := r.reader().Get(ctx, key, existing)
	switch {
	case apierrors.IsNotFound(err):
		if err := r.Client.Create(ctx, desired); err != nil {
			return agentFailed(ReasonReconcileError, fmt.Errorf("creating %s %s/%s: %w", kind, key.Namespace, key.Name, err)), true
		}
		return agentOutcome{}, false
	case err != nil:
		return agentFailed(ReasonReconcileError, fmt.Errorf("reading %s %s/%s: %w", kind, key.Namespace, key.Name, err)), true
	}
	if !IsOwnedByAgent(existing, t, a) {
		return agentOutcome{
			reason:  ReasonOwnershipConflict,
			message: fmt.Sprintf("%s %q exists but is not owned by this Agent (labels or controller ownerReference do not match); it is left untouched", kind, key.Name),
			after:   conflictRetryDelay,
		}, true
	}
	changed, blocked := apply(existing, desired)
	if blocked != "" {
		return agentOutcome{reason: ReasonImmutableField, message: fmt.Sprintf("%s %q differs in a field the API does not allow to change: %s; it is not deleted or recreated", kind, key.Name, blocked), after: conflictRetryDelay}, true
	}
	if !changed {
		return agentOutcome{}, false
	}
	if err := r.Client.Update(ctx, existing); err != nil {
		return agentFailed(ReasonReconcileError, fmt.Errorf("updating %s %s/%s: %w", kind, key.Namespace, key.Name, err)), true
	}
	return agentOutcome{}, false
}

// DesiredServiceAccount is the Agent's ServiceAccount (ADR-009 decision 7): named after the Agent, no
// token mounted, no Secret and no Role.
func DesiredServiceAccount(t *v1alpha1.Tenant, a *v1alpha1.Agent) *corev1.ServiceAccount {
	return &corev1.ServiceAccount{
		ObjectMeta:                   agentChildMeta(t, a),
		AutomountServiceAccountToken: ptr.To(false),
	}
}

// applyServiceAccount restores the one managed field. secrets and imagePullSecrets are not ours.
func applyServiceAccount(existing, desired *corev1.ServiceAccount) (bool, string) {
	if existing.AutomountServiceAccountToken != nil && !*existing.AutomountServiceAccountToken {
		return false, ""
	}
	existing.AutomountServiceAccountToken = desired.AutomountServiceAccountToken
	return true, ""
}

// AgentCacheSelector limits the manager's cache of the Agent children to objects with the Agent label.
// Ownership decisions never use that cache.
func AgentCacheSelector() labels.Selector {
	req, err := labels.NewRequirement(LabelAgent, selection.Exists, nil)
	if err != nil {
		panic(err) // a constant, valid requirement
	}
	return labels.NewSelector().Add(*req)
}

// AgentOwnedCacheObjects lists the kinds whose cache is limited by AgentCacheSelector.
func AgentOwnedCacheObjects() []client.Object {
	return []client.Object{&corev1.ServiceAccount{}}
}
