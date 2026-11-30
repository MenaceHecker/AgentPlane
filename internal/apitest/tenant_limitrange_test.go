package apitest

import (
	"context"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

// ADR-008 decision 4 (revised): a Pod-type LimitRange with max cpu and memory equal to the quota.
// A Container item would be defaulted by the API server (default and defaultRequest from max); a Pod
// item is not, which these tests pin on both pinned API-server versions.

func mustLimitRange(t *testing.T, c client.Client, ns string) *corev1.LimitRange {
	t.Helper()
	var lr corev1.LimitRange
	if err := c.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: controller.LimitRangeName}, &lr); err != nil {
		t.Fatalf("getting the LimitRange in %s: %v", ns, err)
	}
	return &lr
}

func requireMax(t *testing.T, lr *corev1.LimitRange, cpu, memory string) {
	t.Helper()
	if len(lr.Spec.Limits) != 1 {
		t.Fatalf("want exactly one limit item, got %d: %+v", len(lr.Spec.Limits), lr.Spec.Limits)
	}
	it := lr.Spec.Limits[0]
	if it.Type != corev1.LimitTypePod {
		t.Errorf("type = %s, want Pod", it.Type)
	}
	wc, wm := resource.MustParse(cpu), resource.MustParse(memory)
	if len(it.Max) != 2 || it.Max.Cpu().Cmp(wc) != 0 || it.Max.Memory().Cmp(wm) != 0 || it.Max.Cpu().String() != wc.String() || it.Max.Memory().String() != wm.String() {
		t.Errorf("max = %v, want cpu %s and memory %s only", it.Max, cpu, memory)
	}
	// The API server must not have added defaults, minimums or ratios as it does for a Container item.
	if len(it.Default) != 0 || len(it.DefaultRequest) != 0 || len(it.Min) != 0 || len(it.MaxLimitRequestRatio) != 0 {
		t.Errorf("unplanned policy present: default %v defaultRequest %v min %v ratio %v", it.Default, it.DefaultRequest, it.Min, it.MaxLimitRequestRatio)
	}
}

func TestTenantLimitRangeIsAPodMaximumWithNoAPIAddedDefaults(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tl-map")
	tn := s.tenantFixtureFrom(t, c, quotaTenantObj(name, "2500m", "1536Mi", 7))
	mustReconcile(t, &controller.TenantReconciler{Client: c}, name)

	lr := mustLimitRange(t, c, name)
	requireMax(t, lr, "2500m", "1536Mi")
	if lr.Labels[controller.LabelTenant] != name || lr.Labels[controller.LabelTenantUID] != string(tn.UID) || len(lr.OwnerReferences) != 0 {
		t.Errorf("labels %v ownerReferences %v", lr.Labels, lr.OwnerReferences)
	}
	var list corev1.LimitRangeList
	if err := c.List(context.Background(), &list, client.InNamespace(name)); err != nil || len(list.Items) != 1 {
		t.Errorf("want exactly one LimitRange in %s, got %d (%v)", name, len(list.Items), err)
	}
}

func TestTenantPodWithoutResourcesGetsNoDefaultsFromTheLimitRange(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tl-nodefault")
	s.tenantFixtureFrom(t, c, quotaTenantObj(name, "4", "8Gi", 10))
	mustReconcile(t, &controller.TenantReconciler{Client: c}, name)

	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Name: "no-resources", Namespace: name},
		Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: "c", Image: "registry.example.invalid/x:1"}}},
	}
	err := c.Create(context.Background(), pod)
	if err == nil {
		// If it was admitted, nothing may have been defaulted into it.
		got := pod.Spec.Containers[0].Resources
		if len(got.Requests) != 0 || len(got.Limits) != 0 {
			t.Fatalf("the LimitRange injected defaults into a Pod: %+v", got)
		}
		return
	}
	// A Pod-type maximum needs a limit to compare, and nothing supplies one, so the LimitRanger refuses
	// a Pod without cpu and memory limits ("No limit is specified"). A Container LimitRange would have
	// defaulted them and admitted the Pod with a request equal to the whole quota. Consequence for the
	// Agent controller (P1-T3): Agents must set resources for their Pods to be admitted.
	if !apierrors.IsForbidden(err) || !strings.Contains(err.Error(), "No limit is specified") {
		t.Fatalf("want the LimitRange to refuse a Pod without limits (Forbidden, No limit is specified), got: %v", err)
	}
}

func TestTenantLimitRangeEnforcesThePerPodMaximum(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tl-max")
	s.tenantFixtureFrom(t, c, quotaTenantObj(name, "1", "1Gi", 10))
	mustReconcile(t, &controller.TenantReconciler{Client: c}, name)

	res := func(cpu string) corev1.ResourceRequirements {
		l := corev1.ResourceList{corev1.ResourceCPU: resource.MustParse(cpu), corev1.ResourceMemory: resource.MustParse("100Mi")}
		return corev1.ResourceRequirements{Requests: l, Limits: l}
	}
	over := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Name: "over", Namespace: name},
		Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: "c", Image: "registry.example.invalid/x:1", Resources: res("2")}}},
	}
	err := c.Create(context.Background(), over)
	if err == nil || !apierrors.IsForbidden(err) || !strings.Contains(err.Error(), "maximum cpu usage per Pod") {
		t.Fatalf("a Pod above the per-Pod maximum must be refused by the LimitRange, got: %v", err)
	}
	ok := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Name: "within", Namespace: name},
		Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: "c", Image: "registry.example.invalid/x:1", Resources: res("500m")}}},
	}
	if err := c.Create(context.Background(), ok); err != nil {
		t.Fatalf("a Pod within the maximum must be admitted: %v", err)
	}
	if r := ok.Spec.Containers[0].Resources; r.Requests.Cpu().String() != "500m" {
		t.Errorf("the admitted Pod's resources were altered: %+v", r)
	}
}

func TestTenantLimitRangeFollowsSpecCorrectsAcceptedDriftAndIsStable(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tl-upd")
	s.tenantFixtureFrom(t, c, quotaTenantObj(name, "4", "8Gi", 10))
	r := &controller.TenantReconciler{Client: c}
	mustReconcile(t, r, name)
	rv := mustLimitRange(t, c, name).ResourceVersion
	mustReconcile(t, r, name)
	if got := mustLimitRange(t, c, name).ResourceVersion; got != rv {
		t.Errorf("an unchanged reconcile wrote the LimitRange (%s -> %s)", rv, got)
	}

	s.patchTenantSpec(t, name, `{"spec":{"quota":{"cpu":"6","memory":"12Gi"}}}`)
	mustReconcile(t, r, name)
	requireMax(t, mustLimitRange(t, c, name), "6", "12Gi")

	// Drift the API server accepts: a changed maximum, an added minimum and an extra item.
	lr := mustLimitRange(t, c, name)
	lr.Annotations = map[string]string{"note": "kept"}
	lr.Spec.Limits[0].Max[corev1.ResourceCPU] = resource.MustParse("100")
	lr.Spec.Limits[0].Min = corev1.ResourceList{corev1.ResourceCPU: resource.MustParse("1")}
	lr.Spec.Limits = append(lr.Spec.Limits, corev1.LimitRangeItem{Type: corev1.LimitTypePersistentVolumeClaim, Max: corev1.ResourceList{corev1.ResourceStorage: resource.MustParse("1Ti")}})
	if err := c.Update(context.Background(), lr); err != nil {
		t.Fatalf("the API server rejected the drift fixture: %v", err)
	}
	mustReconcile(t, r, name)
	got := mustLimitRange(t, c, name)
	requireMax(t, got, "6", "12Gi")
	if got.Annotations["note"] != "kept" {
		t.Errorf("an update replaced metadata it does not own: %v", got.Annotations)
	}

	if err := c.Delete(context.Background(), got); err != nil {
		t.Fatal(err)
	}
	mustReconcile(t, r, name)
	requireMax(t, mustLimitRange(t, c, name), "6", "12Gi")
}

// Edits the API server itself refuses cannot exist, so there is nothing for the controller to correct:
// a Pod item may not carry default or defaultRequest. This pins that, so a future Kubernetes that
// accepted it would show up here instead of silently becoming unmanaged drift.
func TestTenantLimitRangeDefaultsOnAPodItemAreRejectedByTheAPIServer(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tl-reject")
	s.tenantFixtureFrom(t, c, quotaTenantObj(name, "4", "8Gi", 10))
	mustReconcile(t, &controller.TenantReconciler{Client: c}, name)

	lr := mustLimitRange(t, c, name)
	lr.Spec.Limits[0].Default = corev1.ResourceList{corev1.ResourceCPU: resource.MustParse("1")}
	if err := c.Update(context.Background(), lr); !apierrors.IsInvalid(err) {
		t.Fatalf("want the API server to reject a default on a Pod item (Invalid), got: %v", err)
	}
	requireMax(t, mustLimitRange(t, c, name), "4", "8Gi")
}

func TestTenantLimitRangeNeverAdoptsOrChangesAForeignOneWithTheSameName(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	probe := &v1alpha1.Tenant{ObjectMeta: metav1.ObjectMeta{Name: "probe", UID: "probe-uid"}}
	for what := range foreignLabelCases(probe) {
		t.Run(what, func(t *testing.T) {
			defer guard(t)
			name := s.unique("tl-foreign")
			tn := s.tenantFixtureFrom(t, c, quotaTenantObj(name, "4", "8Gi", 10))
			r := &controller.TenantReconciler{Client: c}
			mustReconcile(t, r, name)
			if err := c.Delete(context.Background(), mustLimitRange(t, c, name)); err != nil {
				t.Fatal(err)
			}
			foreign := &corev1.LimitRange{
				ObjectMeta: metav1.ObjectMeta{Name: controller.LimitRangeName, Namespace: name, Labels: foreignLabelCases(tn)[what], Annotations: map[string]string{"owner": "someone-else"}},
				Spec: corev1.LimitRangeSpec{Limits: []corev1.LimitRangeItem{{
					Type: corev1.LimitTypePod, Max: corev1.ResourceList{corev1.ResourceCPU: resource.MustParse("1")},
				}}},
			}
			if err := c.Create(context.Background(), foreign); err != nil {
				t.Fatal(err)
			}
			before := mustLimitRange(t, c, name)
			res, err := reconcileOnce(t, r, name)
			if err != nil || res.RequeueAfter == 0 {
				t.Fatalf("a conflict is reported and re-checked later, got %+v, %v", res, err)
			}
			after := mustLimitRange(t, c, name)
			if after.ResourceVersion != before.ResourceVersion || after.Annotations["owner"] != "someone-else" {
				t.Errorf("the foreign LimitRange was modified: %+v -> %+v", before, after)
			}
		})
	}
}
