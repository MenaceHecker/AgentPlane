package apitest

import (
	"context"
	"errors"
	"net/http"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

// foreignLabelCases are the label sets that must never be treated as owned by tn. They are shared by
// every owned-child conflict test.
func foreignLabelCases(tn *v1alpha1.Tenant) map[string]map[string]string {
	return map[string]map[string]string{
		"no labels":             nil,
		"only the tenant label": {controller.LabelTenant: tn.Name},
		"only the uid label":    {controller.LabelTenantUID: string(tn.UID)},
		"another Tenant's uid":  {controller.LabelTenant: tn.Name, controller.LabelTenantUID: "00000000-0000-0000-0000-000000000000"},
	}
}

func quotaTenantObj(name, cpu, memory string, pods int) map[string]any {
	return with(with(with(validTenant(name), cpu, "spec", "quota", "cpu"), memory, "spec", "quota", "memory"), pods, "spec", "quota", "pods")
}

func (s *testSuite) patchTenantSpec(t *testing.T, name, patch string) {
	t.Helper()
	r := s.do(t, http.MethodPatch, tenantsPath+"/"+name, "application/merge-patch+json", "application/json", []byte(patch))
	if r.Code != http.StatusOK {
		t.Fatalf("patching Tenant %s: %d %s", name, r.Code, r.Body)
	}
}

func getQuota(c client.Client, ns string) (*corev1.ResourceQuota, error) {
	var q corev1.ResourceQuota
	err := c.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: controller.QuotaName}, &q)
	return &q, err
}

func mustQuota(t *testing.T, c client.Client, ns string) *corev1.ResourceQuota {
	t.Helper()
	q, err := getQuota(c, ns)
	if err != nil {
		t.Fatalf("getting the ResourceQuota in %s: %v", ns, err)
	}
	return q
}

func requireHard(t *testing.T, q *corev1.ResourceQuota, cpu, memory string, pods int64) {
	t.Helper()
	want := map[corev1.ResourceName]resource.Quantity{
		corev1.ResourceRequestsCPU:    resource.MustParse(cpu),
		corev1.ResourceLimitsCPU:      resource.MustParse(cpu),
		corev1.ResourceRequestsMemory: resource.MustParse(memory),
		corev1.ResourceLimitsMemory:   resource.MustParse(memory),
		corev1.ResourcePods:           *resource.NewQuantity(pods, resource.DecimalSI),
	}
	if len(q.Spec.Hard) != len(want) {
		t.Errorf("hard has %d entries, want exactly %d: %v", len(q.Spec.Hard), len(want), q.Spec.Hard)
	}
	for n, w := range want {
		g, ok := q.Spec.Hard[n]
		if !ok || g.Cmp(w) != 0 || g.String() != w.String() {
			t.Errorf("hard[%s] = %q (present %v), want exactly %q", n, g.String(), ok, w.String())
		}
	}
}

func TestTenantQuotaIsCreatedWithTheExactMapping(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tq-map")
	tn := s.tenantFixtureFrom(t, c, quotaTenantObj(name, "2500m", "1536Mi", 7))
	mustReconcile(t, &controller.TenantReconciler{Client: c}, name)

	q := mustQuota(t, c, name)
	requireHard(t, q, "2500m", "1536Mi", 7)
	if q.Labels[controller.LabelTenant] != name || q.Labels[controller.LabelTenantUID] != string(tn.UID) {
		t.Errorf("quota labels = %v", q.Labels)
	}
	if len(q.OwnerReferences) != 0 {
		t.Errorf("ownerReferences = %v", q.OwnerReferences)
	}
	var list corev1.ResourceQuotaList
	if err := c.List(context.Background(), &list, client.InNamespace(name)); err != nil || len(list.Items) != 1 {
		t.Errorf("want exactly one ResourceQuota in %s, got %d (%v)", name, len(list.Items), err)
	}
}

func TestTenantQuotaZeroValuesStayRealZeroLimits(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tq-zero")
	s.tenantFixtureFrom(t, c, quotaTenantObj(name, "0", "0", 0))
	mustReconcile(t, &controller.TenantReconciler{Client: c}, name)
	requireHard(t, mustQuota(t, c, name), "0", "0", 0)
}

func TestTenantQuotaFollowsTheTenantSpecAndKeepsOtherMetadata(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tq-upd")
	s.tenantFixtureFrom(t, c, quotaTenantObj(name, "4", "8Gi", 10))
	r := &controller.TenantReconciler{Client: c}
	mustReconcile(t, r, name)

	// Someone else adds an annotation and a label to the owned quota.
	q := mustQuota(t, c, name)
	q.Annotations = map[string]string{"note": "kept"}
	q.Labels["extra"] = "kept"
	if err := c.Update(context.Background(), q); err != nil {
		t.Fatal(err)
	}
	s.patchTenantSpec(t, name, `{"spec":{"quota":{"cpu":"6","memory":"12Gi","pods":20}}}`)
	mustReconcile(t, r, name)

	got := mustQuota(t, c, name)
	requireHard(t, got, "6", "12Gi", 20)
	if got.Annotations["note"] != "kept" || got.Labels["extra"] != "kept" {
		t.Errorf("an update replaced metadata it does not own: annotations %v labels %v", got.Annotations, got.Labels)
	}
}

func TestTenantQuotaDriftIsCorrectedAndADeletedQuotaIsRecreated(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tq-drift")
	s.tenantFixtureFrom(t, c, quotaTenantObj(name, "4", "8Gi", 10))
	r := &controller.TenantReconciler{Client: c}
	mustReconcile(t, r, name)

	q := mustQuota(t, c, name)
	q.Spec.Hard[corev1.ResourcePods] = resource.MustParse("999")
	delete(q.Spec.Hard, corev1.ResourceLimitsCPU)
	if err := c.Update(context.Background(), q); err != nil {
		t.Fatal(err)
	}
	mustReconcile(t, r, name)
	requireHard(t, mustQuota(t, c, name), "4", "8Gi", 10)

	if err := c.Delete(context.Background(), mustQuota(t, c, name)); err != nil {
		t.Fatal(err)
	}
	mustReconcile(t, r, name)
	requireHard(t, mustQuota(t, c, name), "4", "8Gi", 10)
}

func TestTenantQuotaUnchangedReconcileDoesNotWrite(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tq-noop")
	s.tenantFixtureFrom(t, c, quotaTenantObj(name, "2500m", "1536Mi", 7))
	r := &controller.TenantReconciler{Client: c}
	mustReconcile(t, r, name)
	rv := mustQuota(t, c, name).ResourceVersion
	for i := 0; i < 3; i++ {
		mustReconcile(t, r, name)
	}
	if got := mustQuota(t, c, name).ResourceVersion; got != rv {
		t.Errorf("quota resourceVersion %s -> %s: an unchanged reconcile wrote", rv, got)
	}
}

func TestTenantQuotaNeverAdoptsOrChangesAForeignQuotaWithTheSameName(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	probe := &v1alpha1.Tenant{ObjectMeta: metav1.ObjectMeta{Name: "probe", UID: "probe-uid"}}
	for what := range foreignLabelCases(probe) {
		t.Run(what, func(t *testing.T) {
			defer guard(t)
			name := s.unique("tq-foreign")
			tn := s.tenantFixtureFrom(t, c, quotaTenantObj(name, "4", "8Gi", 10))
			r := &controller.TenantReconciler{Client: c}
			mustReconcile(t, r, name)
			if err := c.Delete(context.Background(), mustQuota(t, c, name)); err != nil {
				t.Fatal(err)
			}
			foreign := &corev1.ResourceQuota{
				ObjectMeta: metav1.ObjectMeta{Name: controller.QuotaName, Namespace: name, Labels: foreignLabelCases(tn)[what], Annotations: map[string]string{"owner": "someone-else"}},
				Spec:       corev1.ResourceQuotaSpec{Hard: corev1.ResourceList{corev1.ResourcePods: resource.MustParse("1")}},
			}
			if err := c.Create(context.Background(), foreign); err != nil {
				t.Fatal(err)
			}
			before := mustQuota(t, c, name)

			res, err := reconcileOnce(t, r, name)
			if err != nil || res.RequeueAfter == 0 {
				t.Fatalf("a conflict is reported and re-checked later, got %+v, %v", res, err)
			}
			after := mustQuota(t, c, name)
			if after.ResourceVersion != before.ResourceVersion || len(after.Spec.Hard) != 1 || after.Annotations["owner"] != "someone-else" {
				t.Errorf("the foreign quota was modified: %+v -> %+v", before, after)
			}
		})
	}
}

func TestTenantQuotaAPIFailuresAreRetriedAndNeverReportedAsSuccess(t *testing.T) {
	defer guard(t)
	s := need(t)
	base := s.typedClient(t)
	boom := errors.New("injected API failure")
	name := s.unique("tq-err")
	s.tenantFixtureFrom(t, base, quotaTenantObj(name, "4", "8Gi", 10))
	fail := true
	c := interceptor.NewClient(base, interceptor.Funcs{Create: func(ctx context.Context, w client.WithWatch, o client.Object, opts ...client.CreateOption) error {
		if _, ok := o.(*corev1.ResourceQuota); ok && fail {
			return boom
		}
		return w.Create(ctx, o, opts...)
	}})
	r := &controller.TenantReconciler{Client: c}
	if _, err := reconcileOnce(t, r, name); !errors.Is(err, boom) {
		t.Fatalf("want the injected error returned for retry, got %v", err)
	}
	if _, err := getQuota(base, name); err == nil {
		t.Fatal("a quota exists although its creation failed")
	}
	fail = false
	mustReconcile(t, r, name)
	requireHard(t, mustQuota(t, base, name), "4", "8Gi", 10)
}
