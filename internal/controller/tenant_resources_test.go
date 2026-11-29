package controller

import (
	"testing"

	corev1 "k8s.io/api/core/v1"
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
