package controller

import (
	"context"
	"fmt"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

// Fixed names of the owned children. Because the names are fixed, a same-name object that is not
// ours is a conflict, never something to adopt.
const (
	QuotaName = "agentplane-tenant-quota"
)

// steps lists the children applied after the namespace, in order.
func (r *TenantReconciler) steps(t *v1alpha1.Tenant) []step {
	return []step{
		func(ctx context.Context) (outcome, bool) {
			return ensure(ctx, r, t, "ResourceQuota", DesiredQuota(t), func() *corev1.ResourceQuota { return &corev1.ResourceQuota{} }, applyQuota)
		},
	}
}

// ensure makes one owned child exist and match. The existing object is read through the uncached
// reader. An object without both ownership markers is left untouched and reported as a conflict. An
// owned object is updated only when its managed fields differ, and only those fields are replaced;
// other metadata (annotations, extra labels) is kept. An unchanged object is not written.
func ensure[T client.Object](ctx context.Context, r *TenantReconciler, t *v1alpha1.Tenant, kind string, desired T, empty func() T, apply func(existing, desired T) bool) (outcome, bool) {
	key := client.ObjectKeyFromObject(desired)
	existing := empty()
	err := r.reader().Get(ctx, key, existing)
	switch {
	case apierrors.IsNotFound(err):
		if err := r.Client.Create(ctx, desired); err != nil {
			return failed(ReasonReconcileError, fmt.Errorf("creating %s %s/%s: %w", kind, key.Namespace, key.Name, err)), true
		}
		return outcome{}, false
	case err != nil:
		return failed(ReasonReconcileError, fmt.Errorf("reading %s %s/%s: %w", kind, key.Namespace, key.Name, err)), true
	}
	if !IsOwnedBy(existing, t) {
		return conflict(kind, key.Namespace+"/"+key.Name, "its "+LabelTenant+" and "+LabelTenantUID+" labels do not match"), true
	}
	if !apply(existing, desired) {
		return outcome{}, false
	}
	if err := r.Client.Update(ctx, existing); err != nil {
		return failed(ReasonReconcileError, fmt.Errorf("updating %s %s/%s: %w", kind, key.Namespace, key.Name, err)), true
	}
	return outcome{}, false
}

func childMeta(t *v1alpha1.Tenant, name string) metav1.ObjectMeta {
	return metav1.ObjectMeta{Name: name, Namespace: t.Name, Labels: Labels(t)}
}

// DesiredQuota is the ResourceQuota for a Tenant (ADR-008, decision 3): cpu and memory map to both
// requests and limits, pods to pods. Quantities are copied, never converted.
func DesiredQuota(t *v1alpha1.Tenant) *corev1.ResourceQuota {
	q := t.Spec.Quota
	return &corev1.ResourceQuota{
		ObjectMeta: childMeta(t, QuotaName),
		Spec: corev1.ResourceQuotaSpec{Hard: corev1.ResourceList{
			corev1.ResourceRequestsCPU:    q.CPU.DeepCopy(),
			corev1.ResourceLimitsCPU:      q.CPU.DeepCopy(),
			corev1.ResourceRequestsMemory: q.Memory.DeepCopy(),
			corev1.ResourceLimitsMemory:   q.Memory.DeepCopy(),
			corev1.ResourcePods:           *resource.NewQuantity(int64(q.Pods), resource.DecimalSI),
		}},
	}
}

// applyQuota copies the desired hard limits onto an owned quota and reports whether they differed.
func applyQuota(existing, desired *corev1.ResourceQuota) bool {
	if equality.Semantic.DeepEqual(existing.Spec.Hard, desired.Spec.Hard) {
		return false
	}
	existing.Spec.Hard = desired.Spec.Hard
	return true
}
