package controller

import (
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	"k8s.io/apimachinery/pkg/api/resource"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

func quotaTenant(cpu, memory string, pods int32) *v1alpha1.Tenant {
	t := tenantNamed("team-a", "uid-1")
	t.Spec.Quota = v1alpha1.TenantQuota{CPU: resource.MustParse(cpu), Memory: resource.MustParse(memory), Pods: pods}
	return t
}

func TestDesiredQuotaMapsCPUAndMemoryToRequestsAndLimitsAndPodsToPods(t *testing.T) {
	q := DesiredQuota(quotaTenant("2500m", "1536Mi", 7))
	if q.Name != QuotaName || q.Namespace != "team-a" {
		t.Errorf("name/namespace = %s/%s", q.Namespace, q.Name)
	}
	if q.Labels[LabelTenant] != "team-a" || q.Labels[LabelTenantUID] != "uid-1" {
		t.Errorf("labels = %v", q.Labels)
	}
	want := map[corev1.ResourceName]string{
		corev1.ResourceRequestsCPU:    "2500m",
		corev1.ResourceLimitsCPU:      "2500m",
		corev1.ResourceRequestsMemory: "1536Mi",
		corev1.ResourceLimitsMemory:   "1536Mi",
		corev1.ResourcePods:           "7",
	}
	if len(q.Spec.Hard) != len(want) {
		t.Errorf("hard has %d entries, want exactly %d: %v", len(q.Spec.Hard), len(want), q.Spec.Hard)
	}
	for name, s := range want {
		got, ok := q.Spec.Hard[name]
		if !ok || got.String() != s {
			t.Errorf("hard[%s] = %q (present %v), want %q", name, got.String(), ok, s)
		}
	}
	if len(q.OwnerReferences) != 0 {
		t.Errorf("ownerReferences = %v; a namespaced object cannot name the cluster-scoped Tenant", q.OwnerReferences)
	}
}

func TestDesiredQuotaKeepsExactQuantitiesAndZero(t *testing.T) {
	q := DesiredQuota(quotaTenant("0", "0", 0))
	for _, n := range []corev1.ResourceName{corev1.ResourceRequestsCPU, corev1.ResourceLimitsCPU, corev1.ResourceRequestsMemory, corev1.ResourceLimitsMemory, corev1.ResourcePods} {
		v, ok := q.Spec.Hard[n]
		if !ok || !v.IsZero() {
			t.Errorf("hard[%s] = %v (present %v): zero is a real limit and must be kept", n, v.String(), ok)
		}
	}
	// A value float64 cannot hold exactly stays exact.
	exact := DesiredQuota(quotaTenant("1", "9007199254740993", 1))
	m := exact.Spec.Hard[corev1.ResourceLimitsMemory]
	if m.String() != "9007199254740993" {
		t.Errorf("memory = %s, want 9007199254740993 (a float round trip would change it)", m.String())
	}
}

func TestApplyQuotaWritesOnlyWhenHardDiffersAndOnlyReplacesHard(t *testing.T) {
	desired := DesiredQuota(quotaTenant("4", "8Gi", 10))
	same := DesiredQuota(quotaTenant("4", "8Gi", 10))
	same.Annotations = map[string]string{"keep": "me"}
	if applyQuota(same, desired) {
		t.Error("an identical quota reported a change")
	}
	// Equal quantities written differently are not a change.
	other := DesiredQuota(quotaTenant("4000m", "8192Mi", 10))
	if applyQuota(other, desired) {
		t.Error("4000m versus 4 and 8192Mi versus 8Gi are the same quantity and must not trigger a write")
	}
	drift := DesiredQuota(quotaTenant("5", "8Gi", 10))
	drift.Annotations = map[string]string{"keep": "me"}
	drift.Labels["extra"] = "label"
	if !applyQuota(drift, desired) {
		t.Fatal("a different cpu quota must report a change")
	}
	cpu := drift.Spec.Hard[corev1.ResourceRequestsCPU]
	if cpu.String() != "4" || drift.Annotations["keep"] != "me" || drift.Labels["extra"] != "label" {
		t.Errorf("only spec.hard may be replaced: cpu %s, annotations %v, labels %v", cpu.String(), drift.Annotations, drift.Labels)
	}
}

func TestDesiredLimitRangeIsOnePodItemWithOnlyMaxCPUAndMemory(t *testing.T) {
	lr := DesiredLimitRange(quotaTenant("2500m", "1536Mi", 7))
	if lr.Name != LimitRangeName || lr.Namespace != "team-a" || lr.Labels[LabelTenantUID] != "uid-1" || lr.Labels[LabelTenant] != "team-a" {
		t.Errorf("metadata = %+v", lr.ObjectMeta)
	}
	if len(lr.Spec.Limits) != 1 {
		t.Fatalf("want exactly one limit item, got %d", len(lr.Spec.Limits))
	}
	it := lr.Spec.Limits[0]
	if it.Type != corev1.LimitTypePod {
		t.Errorf("type = %s, want Pod: a Container item would be defaulted by the API server", it.Type)
	}
	if len(it.Max) != 2 || it.Max.Cpu().String() != "2500m" || it.Max.Memory().String() != "1536Mi" {
		t.Errorf("max = %v, want cpu 2500m and memory 1536Mi only", it.Max)
	}
	if len(it.Default) != 0 || len(it.DefaultRequest) != 0 || len(it.Min) != 0 || len(it.MaxLimitRequestRatio) != 0 {
		t.Errorf("unplanned policy present: default %v defaultRequest %v min %v ratio %v", it.Default, it.DefaultRequest, it.Min, it.MaxLimitRequestRatio)
	}
}

func TestApplyLimitRangeWritesOnlyWhenLimitsDiffer(t *testing.T) {
	desired := DesiredLimitRange(quotaTenant("4", "8Gi", 10))
	if applyLimitRange(DesiredLimitRange(quotaTenant("4000m", "8192Mi", 10)), desired) {
		t.Error("equal quantities written differently reported a change")
	}
	drift := DesiredLimitRange(quotaTenant("5", "8Gi", 10))
	drift.Annotations = map[string]string{"keep": "me"}
	if !applyLimitRange(drift, desired) {
		t.Fatal("a different max must report a change")
	}
	if drift.Spec.Limits[0].Max.Cpu().String() != "4" || drift.Annotations["keep"] != "me" {
		t.Errorf("limits not restored or metadata lost: %+v", drift)
	}
	withMin := DesiredLimitRange(quotaTenant("4", "8Gi", 10))
	withMin.Spec.Limits[0].Min = corev1.ResourceList{corev1.ResourceCPU: resource.MustParse("1")}
	if !applyLimitRange(withMin, desired) {
		t.Error("an added minimum is a change to undo")
	}
}

func TestDesiredNetworkPolicyDeniesAllIngressAndEgressWithNoAllowRules(t *testing.T) {
	np := DesiredNetworkPolicy(quotaTenant("4", "8Gi", 10))
	if np.Name != NetworkPolicyName || np.Namespace != "team-a" || np.Labels[LabelTenantUID] != "uid-1" || np.Labels[LabelTenant] != "team-a" {
		t.Errorf("metadata = %+v", np.ObjectMeta)
	}
	if len(np.Spec.PodSelector.MatchLabels) != 0 || len(np.Spec.PodSelector.MatchExpressions) != 0 {
		t.Errorf("the selector must select every Pod (empty), got %+v", np.Spec.PodSelector)
	}
	if len(np.Spec.PolicyTypes) != 2 || np.Spec.PolicyTypes[0] != networkingv1.PolicyTypeIngress || np.Spec.PolicyTypes[1] != networkingv1.PolicyTypeEgress {
		t.Errorf("policy types = %v, want [Ingress Egress]", np.Spec.PolicyTypes)
	}
	if len(np.Spec.Ingress) != 0 || len(np.Spec.Egress) != 0 {
		t.Errorf("a default-deny policy has no allow rules, got ingress %v egress %v", np.Spec.Ingress, np.Spec.Egress)
	}
}

func TestApplyNetworkPolicyUndoesAnyAllowRuleOrNarrowing(t *testing.T) {
	desired := DesiredNetworkPolicy(quotaTenant("4", "8Gi", 10))
	if applyNetworkPolicy(DesiredNetworkPolicy(quotaTenant("4", "8Gi", 10)), desired) {
		t.Error("an identical policy reported a change")
	}
	for name, edit := range map[string]func(*networkingv1.NetworkPolicy){
		"an ingress rule":       func(p *networkingv1.NetworkPolicy) { p.Spec.Ingress = []networkingv1.NetworkPolicyIngressRule{{}} },
		"an egress rule":        func(p *networkingv1.NetworkPolicy) { p.Spec.Egress = []networkingv1.NetworkPolicyEgressRule{{}} },
		"a narrowed selector":   func(p *networkingv1.NetworkPolicy) { p.Spec.PodSelector.MatchLabels = map[string]string{"a": "b"} },
		"a dropped policy type": func(p *networkingv1.NetworkPolicy) { p.Spec.PolicyTypes = p.Spec.PolicyTypes[:1] },
	} {
		p := DesiredNetworkPolicy(quotaTenant("4", "8Gi", 10))
		p.Annotations = map[string]string{"keep": "me"}
		edit(p)
		if !applyNetworkPolicy(p, desired) {
			t.Errorf("%s must report a change", name)
			continue
		}
		if len(p.Spec.Ingress) != 0 || len(p.Spec.Egress) != 0 || len(p.Spec.PolicyTypes) != 2 || len(p.Spec.PodSelector.MatchLabels) != 0 || p.Annotations["keep"] != "me" {
			t.Errorf("%s: spec not restored or metadata lost: %+v", name, p)
		}
	}
}

func TestDesiredRoleIsReadOnlyOverTheAgreedKindsOnly(t *testing.T) {
	r := DesiredRole(quotaTenant("4", "8Gi", 10))
	if r.Name != ReadRoleName || r.Namespace != "team-a" || r.Labels[LabelTenantUID] != "uid-1" || r.Labels[LabelTenant] != "team-a" {
		t.Errorf("metadata = %+v", r.ObjectMeta)
	}
	want := map[string]bool{
		"/pods": true, "/services": true, "/events": true, "/resourcequotas": true, "/limitranges": true,
		"networking.k8s.io/networkpolicies": true, "apps/deployments": true, "agentplane.io/agents": true,
	}
	got := map[string]bool{}
	for _, rule := range r.Rules {
		if len(rule.Verbs) != 3 || rule.Verbs[0] != "get" || rule.Verbs[1] != "list" || rule.Verbs[2] != "watch" {
			t.Errorf("verbs = %v, want exactly get, list, watch", rule.Verbs)
		}
		if len(rule.ResourceNames) != 0 || len(rule.NonResourceURLs) != 0 {
			t.Errorf("unexpected resourceNames or nonResourceURLs: %+v", rule)
		}
		for _, g := range rule.APIGroups {
			for _, res := range rule.Resources {
				if g == "*" || res == "*" || res == "secrets" || strings.Contains(res, "/") {
					t.Errorf("forbidden grant %s/%s", g, res)
				}
				got[g+"/"+res] = true
			}
		}
	}
	for k := range want {
		if !got[k] {
			t.Errorf("missing %s", k)
		}
	}
	if len(got) != len(want) {
		t.Errorf("granted %v, want exactly %v", got, want)
	}
}

func TestDesiredRoleBindingBindsOnlyTheTenantGroupToTheReadRole(t *testing.T) {
	b := DesiredRoleBinding(quotaTenant("4", "8Gi", 10))
	if b.Name != ReadRoleName || b.Namespace != "team-a" {
		t.Errorf("metadata = %+v", b.ObjectMeta)
	}
	if b.RoleRef.Kind != "Role" || b.RoleRef.Name != ReadRoleName || b.RoleRef.APIGroup != "rbac.authorization.k8s.io" {
		t.Errorf("roleRef = %+v (a namespaced Role, never a ClusterRole)", b.RoleRef)
	}
	if len(b.Subjects) != 1 || b.Subjects[0].Kind != "Group" || b.Subjects[0].Name != "agentplane.io:tenant:team-a" || b.Subjects[0].Namespace != "" {
		t.Errorf("subjects = %+v, want the single group agentplane.io:tenant:team-a", b.Subjects)
	}
}

func TestApplyRoleAndBindingRestoreOnlyTheirManagedFields(t *testing.T) {
	tn := quotaTenant("4", "8Gi", 10)
	role := DesiredRole(tn)
	role.Annotations = map[string]string{"keep": "me"}
	role.Rules = append(role.Rules, rbacv1.PolicyRule{APIGroups: []string{""}, Resources: []string{"secrets"}, Verbs: []string{"*"}})
	if !applyRole(role, DesiredRole(tn)) || len(role.Rules) != 4 || role.Annotations["keep"] != "me" {
		t.Errorf("a granted Secret rule must be undone and metadata kept: %+v", role)
	}
	if applyRole(DesiredRole(tn), DesiredRole(tn)) {
		t.Error("an identical Role reported a change")
	}
	b := DesiredRoleBinding(tn)
	b.Subjects = append(b.Subjects, rbacv1.Subject{Kind: "User", Name: "mallory"})
	if !applyRoleBinding(b, DesiredRoleBinding(tn)) || len(b.Subjects) != 1 {
		t.Errorf("an added subject must be removed: %+v", b.Subjects)
	}
	other := DesiredRoleBinding(tn)
	other.RoleRef.Name = "cluster-admin"
	other.RoleRef.Kind = "ClusterRole"
	if !roleRefDiffers(other, DesiredRoleBinding(tn)) || roleRefDiffers(DesiredRoleBinding(tn), DesiredRoleBinding(tn)) {
		t.Error("roleRefDiffers must report exactly a different roleRef")
	}
}
