package controller

import (
	"context"
	"fmt"

	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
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
	QuotaName      = "agentplane-tenant-quota"
	LimitRangeName = "agentplane-tenant-limits"
	// NetworkPolicyName is the default-deny policy.
	NetworkPolicyName = "default-deny-all"
	// ReadRoleName names both the read-only Role and its RoleBinding.
	ReadRoleName = "agentplane-tenant-read"
	// GroupPrefix is followed by the Tenant name to form the RBAC group (a naming convention only; no
	// identity provider creates or authenticates the group here).
	GroupPrefix = "agentplane.io:tenant:"
)

// steps lists the children applied after the namespace, in order.
func (r *TenantReconciler) steps(t *v1alpha1.Tenant) []step {
	return []step{
		func(ctx context.Context) (outcome, bool) {
			return ensure(ctx, r, t, "ResourceQuota", DesiredQuota(t), func() *corev1.ResourceQuota { return &corev1.ResourceQuota{} }, applyQuota, nil)
		},
		func(ctx context.Context) (outcome, bool) {
			return ensure(ctx, r, t, "LimitRange", DesiredLimitRange(t), func() *corev1.LimitRange { return &corev1.LimitRange{} }, applyLimitRange, nil)
		},
		func(ctx context.Context) (outcome, bool) {
			return ensure(ctx, r, t, "NetworkPolicy", DesiredNetworkPolicy(t), func() *networkingv1.NetworkPolicy { return &networkingv1.NetworkPolicy{} }, applyNetworkPolicy, nil)
		},
		func(ctx context.Context) (outcome, bool) {
			return ensure(ctx, r, t, "Role", DesiredRole(t), func() *rbacv1.Role { return &rbacv1.Role{} }, applyRole, nil)
		},
		func(ctx context.Context) (outcome, bool) {
			return ensure(ctx, r, t, "RoleBinding", DesiredRoleBinding(t), func() *rbacv1.RoleBinding { return &rbacv1.RoleBinding{} }, applyRoleBinding, roleRefDiffers)
		},
	}
}

// ensure makes one owned child exist and match. The existing object is read through the uncached
// reader. An object without both ownership markers is left untouched and reported as a conflict. An
// owned object is updated only when its managed fields differ, and only those fields are replaced;
// other metadata (annotations, extra labels) is kept. An unchanged object is not written.
func ensure[T client.Object](ctx context.Context, r *TenantReconciler, t *v1alpha1.Tenant, kind string, desired T, empty func() T, apply func(existing, desired T) bool, recreate func(existing, desired T) bool) (outcome, bool) {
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
	if recreate != nil && recreate(existing, desired) {
		// A field the API will not let anyone update differs (a RoleBinding's roleRef). The object is
		// ours (both markers matched), so it is replaced, with a UID precondition on the delete.
		uid := existing.GetUID()
		if err := r.Client.Delete(ctx, existing, client.Preconditions{UID: &uid}); err != nil && !apierrors.IsNotFound(err) {
			return failed(ReasonReconcileError, fmt.Errorf("replacing %s %s/%s: %w", kind, key.Namespace, key.Name, err)), true
		}
		if err := r.Client.Create(ctx, desired); err != nil {
			return failed(ReasonReconcileError, fmt.Errorf("recreating %s %s/%s: %w", kind, key.Namespace, key.Name, err)), true
		}
		return outcome{}, false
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

// DesiredLimitRange is the LimitRange for a Tenant (ADR-008, decision 4, revised): one `Pod` item
// whose max cpu and memory equal the Tenant quota. This is a per-Pod ceiling, not a per-container
// one. A Container item is not used because the API server defaults its default and defaultRequest
// to max (verified on Kubernetes 1.35.0 and 1.37.0); the API server does not default a Pod item, so
// no request or limit defaults exist.
func DesiredLimitRange(t *v1alpha1.Tenant) *corev1.LimitRange {
	q := t.Spec.Quota
	return &corev1.LimitRange{
		ObjectMeta: childMeta(t, LimitRangeName),
		Spec: corev1.LimitRangeSpec{Limits: []corev1.LimitRangeItem{{
			Type: corev1.LimitTypePod,
			Max:  corev1.ResourceList{corev1.ResourceCPU: q.CPU.DeepCopy(), corev1.ResourceMemory: q.Memory.DeepCopy()},
		}}},
	}
}

// applyLimitRange copies the desired limits onto an owned LimitRange and reports whether they
// differed. The whole item list is the controller's: for a Pod item the API server adds no fields,
// so anything beyond type and max (a min, a default, another item) is a change to undo.
func applyLimitRange(existing, desired *corev1.LimitRange) bool {
	if equality.Semantic.DeepEqual(existing.Spec.Limits, desired.Spec.Limits) {
		return false
	}
	existing.Spec.Limits = desired.Spec.Limits
	return true
}

// DesiredNetworkPolicy is the default-deny policy (ADR-008, decision 5): it selects every Pod in the
// namespace, lists both policy types and has no allow rules, so a CNI that enforces NetworkPolicy
// denies all ingress and egress. The object is only a declaration; kind's default network does not
// enforce it, and nothing here claims that traffic is blocked. Gateway and DNS exceptions are later work.
func DesiredNetworkPolicy(t *v1alpha1.Tenant) *networkingv1.NetworkPolicy {
	return &networkingv1.NetworkPolicy{
		ObjectMeta: childMeta(t, NetworkPolicyName),
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{},
			PolicyTypes: []networkingv1.PolicyType{networkingv1.PolicyTypeIngress, networkingv1.PolicyTypeEgress},
		},
	}
}

// applyNetworkPolicy restores the whole spec of an owned policy and reports whether it differed. Any
// allow rule, narrowed selector or dropped policy type is a change to undo.
func applyNetworkPolicy(existing, desired *networkingv1.NetworkPolicy) bool {
	if equality.Semantic.DeepEqual(existing.Spec, desired.Spec) {
		return false
	}
	existing.Spec = desired.Spec
	return true
}

// readVerbs are the only verbs the tenant group gets.
var readVerbs = []string{"get", "list", "watch"}

// DesiredRole is the read-only Role (ADR-008, decision 6): get, list and watch on exactly the
// listed kinds in the Tenant namespace. No Secrets, no write verbs, no wildcards, no cluster scope.
func DesiredRole(t *v1alpha1.Tenant) *rbacv1.Role {
	rule := func(group string, resources ...string) rbacv1.PolicyRule {
		return rbacv1.PolicyRule{APIGroups: []string{group}, Resources: resources, Verbs: append([]string(nil), readVerbs...)}
	}
	return &rbacv1.Role{
		ObjectMeta: childMeta(t, ReadRoleName),
		Rules: []rbacv1.PolicyRule{
			rule("", "pods", "services", "events", "resourcequotas", "limitranges"),
			rule("networking.k8s.io", "networkpolicies"),
			rule("apps", "deployments"),
			rule(v1alpha1.GroupVersion.Group, "agents"),
		},
	}
}

// applyRole restores the rules of an owned Role and reports whether they differed.
func applyRole(existing, desired *rbacv1.Role) bool {
	if equality.Semantic.DeepEqual(existing.Rules, desired.Rules) {
		return false
	}
	existing.Rules = desired.Rules
	return true
}

// DesiredRoleBinding binds the read-only Role to the group agentplane.io:tenant:<name>.
func DesiredRoleBinding(t *v1alpha1.Tenant) *rbacv1.RoleBinding {
	return &rbacv1.RoleBinding{
		ObjectMeta: childMeta(t, ReadRoleName),
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: ReadRoleName},
		Subjects:   []rbacv1.Subject{{Kind: rbacv1.GroupKind, APIGroup: rbacv1.GroupName, Name: GroupPrefix + t.Name}},
	}
}

// roleRefDiffers reports a roleRef that is not the desired one. roleRef is immutable, so the binding
// must be replaced instead of updated.
func roleRefDiffers(existing, desired *rbacv1.RoleBinding) bool {
	return existing.RoleRef != desired.RoleRef
}

// applyRoleBinding restores the subjects of an owned RoleBinding. roleRef is immutable in the API, so
// it cannot be updated; see roleRefDiffers.
func applyRoleBinding(existing, desired *rbacv1.RoleBinding) bool {
	if equality.Semantic.DeepEqual(existing.Subjects, desired.Subjects) {
		return false
	}
	existing.Subjects = desired.Subjects
	return true
}
