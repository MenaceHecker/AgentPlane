package apitest

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"sync"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
	"github.com/MenaceHecker/AgentPlane/internal/manager"
)

// Tenant controller tests (P1-T2). They run the reconciler directly against the disposable API
// server (deterministic, one pass per call) and, in the manager tests, through the real watches.
//
// envtest has no kube-controller-manager, so no namespace controller: a deleted namespace stays
// Terminating forever. Tests that need it gone play that controller's part through the namespace
// finalize subresource (finishNamespace), which is what the real controller does last.

func (s *testSuite) typedClient(t *testing.T) client.WithWatch {
	t.Helper()
	scheme, err := manager.NewScheme()
	if err != nil {
		t.Fatal(err)
	}
	c, err := client.NewWithWatch(s.cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	return c
}

// tenantFixture creates a Tenant through the raw API and returns it. Cleanup removes any finalizer
// and the object, so no Terminating Tenant outlives the test.
func (s *testSuite) tenantFixture(t *testing.T, c client.Client, name string) *v1alpha1.Tenant {
	t.Helper()
	return s.tenantFixtureFrom(t, c, validTenant(name))
}

// tenantFixtureFrom is tenantFixture for a caller-supplied (raw) Tenant object.
func (s *testSuite) tenantFixtureFrom(t *testing.T, c client.Client, obj map[string]any) *v1alpha1.Tenant {
	t.Helper()
	name := obj["metadata"].(map[string]any)["name"].(string)
	requireCreated(t, s.createTenant(t, obj))
	t.Cleanup(func() {
		s.do(t, http.MethodPatch, tenantsPath+"/"+name, "application/merge-patch+json", "application/json", []byte(`{"metadata":{"finalizers":null}}`))
		s.delete(t, tenantsPath+"/"+name)
	})
	return s.getTenant(t, c, name)
}

func (s *testSuite) getTenant(t *testing.T, c client.Client, name string) *v1alpha1.Tenant {
	t.Helper()
	var tn v1alpha1.Tenant
	if err := c.Get(context.Background(), types.NamespacedName{Name: name}, &tn); err != nil {
		t.Fatalf("getting Tenant %s: %v", name, err)
	}
	return &tn
}

func reconcileOnce(t *testing.T, r *controller.TenantReconciler, name string) (ctrl.Result, error) {
	t.Helper()
	return r.Reconcile(context.Background(), ctrl.Request{NamespacedName: types.NamespacedName{Name: name}})
}

func mustReconcile(t *testing.T, r *controller.TenantReconciler, name string) ctrl.Result {
	t.Helper()
	res, err := reconcileOnce(t, r, name)
	if err != nil {
		t.Fatalf("reconciling %s: %v", name, err)
	}
	return res
}

func getNamespace(c client.Client, name string) (*corev1.Namespace, error) {
	var ns corev1.Namespace
	if err := c.Get(context.Background(), types.NamespacedName{Name: name}, &ns); err != nil {
		return nil, err
	}
	return &ns, nil
}

func mustNamespace(t *testing.T, c client.Client, name string) *corev1.Namespace {
	t.Helper()
	ns, err := getNamespace(c, name)
	if err != nil {
		t.Fatalf("getting namespace %s: %v", name, err)
	}
	return ns
}

func requireNoNamespace(t *testing.T, c client.Client, name string) {
	t.Helper()
	if _, err := getNamespace(c, name); !apierrors.IsNotFound(err) {
		t.Fatalf("namespace %s: want NotFound, got %v", name, err)
	}
}

// finishNamespace stands in for the namespace controller that envtest lacks: it clears the
// namespace's spec.finalizers through the finalize subresource, which lets a Terminating namespace go.
func (s *testSuite) finishNamespace(t *testing.T, name string) {
	t.Helper()
	body := map[string]any{"apiVersion": "v1", "kind": "Namespace", "metadata": map[string]any{"name": name}, "spec": map[string]any{"finalizers": []any{}}}
	r := s.put(t, "/api/v1/namespaces/"+name+"/finalize", body)
	if r.Code != http.StatusOK {
		t.Fatalf("finalizing namespace %s: %d %s", name, r.Code, r.Body)
	}
}

func eventually(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(30 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(100 * time.Millisecond)
	}
	t.Fatalf("timed out after 30s waiting for %s", what)
}

// foreignNamespace creates a namespace the controller must treat as foreign.
func foreignNamespace(t *testing.T, c client.Client, name string, labels map[string]string) *corev1.Namespace {
	t.Helper()
	ns := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: name, Labels: labels, Annotations: map[string]string{"owner": "someone-else"}}}
	if err := c.Create(context.Background(), ns); err != nil {
		t.Fatal(err)
	}
	return ns
}

func TestTenantReconcilerAddsTheFinalizerBeforeCreatingTheOwnedNamespace(t *testing.T) {
	defer guard(t)
	s := need(t)
	base := s.typedClient(t)
	name := s.unique("tc-order")
	s.tenantFixture(t, base, name)

	var mu sync.Mutex
	var calls []string
	record := func(c string) { mu.Lock(); calls = append(calls, c); mu.Unlock() }
	traced := interceptor.NewClient(base, interceptor.Funcs{
		Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, p client.Patch, o ...client.PatchOption) error {
			if tn, ok := obj.(*v1alpha1.Tenant); ok {
				record("patch tenant finalizers=" + strings.Join(tn.Finalizers, ","))
			}
			return c.Patch(ctx, obj, p, o...)
		},
		Create: func(ctx context.Context, c client.WithWatch, obj client.Object, o ...client.CreateOption) error {
			if _, ok := obj.(*corev1.Namespace); ok {
				record("create namespace")
			}
			return c.Create(ctx, obj, o...)
		},
	})
	mustReconcile(t, &controller.TenantReconciler{Client: traced}, name)

	mu.Lock()
	defer mu.Unlock()
	want := []string{"patch tenant finalizers=" + controller.Finalizer, "create namespace"}
	if len(calls) != 2 || calls[0] != want[0] || calls[1] != want[1] {
		t.Fatalf("write order = %q, want %q (finalizer first, then the namespace)", calls, want)
	}
}

func TestTenantReconcilerCreatesTheNamespaceWithBothOwnershipLabelsAndNoOwnerReference(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tc-ns")
	tn := s.tenantFixture(t, c, name)
	r := &controller.TenantReconciler{Client: c}
	mustReconcile(t, r, name)

	ns := mustNamespace(t, c, name)
	if ns.Name != name {
		t.Errorf("namespace name = %q, want the Tenant name %q", ns.Name, name)
	}
	if ns.Labels[controller.LabelTenant] != name || ns.Labels[controller.LabelTenantUID] != string(tn.UID) {
		t.Errorf("namespace labels = %v, want tenant=%s tenant-uid=%s", ns.Labels, name, tn.UID)
	}
	if len(ns.OwnerReferences) != 0 {
		t.Errorf("a cluster-scoped Tenant cannot own a namespace through ownerReferences, got %v", ns.OwnerReferences)
	}
	got := s.getTenant(t, c, name)
	if len(got.Finalizers) != 1 || got.Finalizers[0] != controller.Finalizer {
		t.Errorf("finalizers = %v, want [%s]", got.Finalizers, controller.Finalizer)
	}
}

func TestTenantReconcilerSecondPassChangesNothing(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tc-noop")
	s.tenantFixture(t, c, name)
	r := &controller.TenantReconciler{Client: c}
	mustReconcile(t, r, name)
	nsRV, tnRV := mustNamespace(t, c, name).ResourceVersion, s.getTenant(t, c, name).ResourceVersion

	for i := 0; i < 3; i++ {
		mustReconcile(t, r, name)
	}
	if got := mustNamespace(t, c, name).ResourceVersion; got != nsRV {
		t.Errorf("namespace resourceVersion %s -> %s: an unchanged reconcile wrote", nsRV, got)
	}
	if got := s.getTenant(t, c, name).ResourceVersion; got != tnRV {
		t.Errorf("Tenant resourceVersion %s -> %s: an unchanged reconcile wrote", tnRV, got)
	}
}

func TestTenantNamesThatCannotBeNamespacesCreateNothing(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	// The API accepts any DNS subdomain as a Tenant name; these are valid Tenant names but not namespace names.
	dotted := s.unique("tc-a") + ".dotted"
	long := s.unique("tc-long") + strings.Repeat("x", 64)
	for _, name := range []string{dotted, long} {
		t.Run(name[:min(len(name), 20)], func(t *testing.T) {
			defer guard(t)
			s.tenantFixture(t, c, name)
			res, err := reconcileOnce(t, &controller.TenantReconciler{Client: c}, name)
			if err != nil || res.RequeueAfter != 0 {
				t.Fatalf("an invalid name is a stable state, not an error to retry: %+v, %v", res, err)
			}
			got := s.getTenant(t, c, name)
			// Only the status may change (Ready=False, InvalidTenantName, from the status commit); nothing was
			// created, so no finalizer, and the spec is untouched.
			if len(got.Finalizers) != 0 || got.Generation != 1 {
				t.Errorf("the Tenant was modified (finalizers %v, generation %d); nothing was created so nothing needs a finalizer", got.Finalizers, got.Generation)
			}
			if c := cond(t, got, v1alpha1.ConditionReady); c.Status != metav1.ConditionFalse || c.Reason != controller.ReasonInvalidTenantName {
				t.Errorf("Ready = %s/%s, want False/InvalidTenantName", c.Status, c.Reason)
			}
			again := s.getTenant(t, c, name).ResourceVersion
			if _, err := reconcileOnce(t, &controller.TenantReconciler{Client: c}, name); err != nil || s.getTenant(t, c, name).ResourceVersion != again {
				t.Errorf("a repeated pass must write nothing (err %v)", err)
			}
			var list corev1.NamespaceList
			if err := c.List(context.Background(), &list); err != nil {
				t.Fatal(err)
			}
			for _, ns := range list.Items {
				if ns.Labels[controller.LabelTenantUID] == string(got.UID) {
					t.Errorf("namespace %s was created for an invalid Tenant name", ns.Name)
				}
			}
			// The Tenant can be deleted straight away: no finalizer holds it.
			s.delete(t, tenantsPath+"/"+name)
			if r := s.get(t, tenantsPath+"/"+name); r.Code != http.StatusNotFound {
				t.Errorf("the Tenant is still there after deletion (%d)", r.Code)
			}
		})
	}
}

func TestTenantReconcilerNeverAdoptsOrChangesAForeignNamespace(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := func(name string) *v1alpha1.Tenant { return s.tenantFixture(t, c, name) }
	cases := []struct {
		name   string
		labels func(tenant *v1alpha1.Tenant) map[string]string
	}{
		{"no labels", func(*v1alpha1.Tenant) map[string]string { return nil }},
		{"only the tenant label", func(x *v1alpha1.Tenant) map[string]string { return map[string]string{controller.LabelTenant: x.Name} }},
		{"only the uid label", func(x *v1alpha1.Tenant) map[string]string {
			return map[string]string{controller.LabelTenantUID: string(x.UID)}
		}},
		{"another Tenant's uid", func(x *v1alpha1.Tenant) map[string]string {
			return map[string]string{controller.LabelTenant: x.Name, controller.LabelTenantUID: "00000000-0000-0000-0000-000000000000"}
		}},
	}
	for i, cs := range cases {
		t.Run(cs.name, func(t *testing.T) {
			defer guard(t)
			name := s.unique("tc-foreign")
			tenant := tn(name)
			foreignNamespace(t, c, name, cs.labels(tenant))
			before := mustNamespace(t, c, name)

			res, err := reconcileOnce(t, &controller.TenantReconciler{Client: c}, name)
			if err != nil {
				t.Fatalf("a conflict is reported, not retried as an error: %v", err)
			}
			if res.RequeueAfter == 0 {
				t.Error("a conflict must be re-checked later (an operator may resolve it)")
			}
			after := mustNamespace(t, c, name)
			if after.ResourceVersion != before.ResourceVersion || after.Annotations["owner"] != "someone-else" {
				t.Errorf("case %d: the foreign namespace was modified: %+v -> %+v", i, before.ObjectMeta, after.ObjectMeta)
			}
			// Decision 7: an initial foreign collision gets no finalizer, so the Tenant can still be deleted.
			if got := s.getTenant(t, c, name); len(got.Finalizers) != 0 {
				t.Errorf("a Tenant that conflicts with a foreign namespace must not get a finalizer: %v", got.Finalizers)
			}
			s.delete(t, tenantsPath+"/"+name)
			if r := s.get(t, tenantsPath+"/"+name); r.Code != http.StatusNotFound {
				t.Errorf("the conflicting Tenant could not be deleted (%d)", r.Code)
			}
			if got := mustNamespace(t, c, name); !got.DeletionTimestamp.IsZero() {
				t.Error("deleting the conflicting Tenant deleted the foreign namespace")
			}
			if len(after.Labels) != len(before.Labels) || after.Labels[controller.LabelTenant] != before.Labels[controller.LabelTenant] || after.Labels[controller.LabelTenantUID] != before.Labels[controller.LabelTenantUID] {
				t.Errorf("the foreign namespace's labels changed (adopted?): %v -> %v", before.Labels, after.Labels)
			}
		})
	}
}

func TestTenantDeletionWaitsForTheOwnedNamespaceThenReleasesTheFinalizer(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tc-del")
	s.tenantFixture(t, c, name)
	r := &controller.TenantReconciler{Client: c}
	mustReconcile(t, r, name)

	s.delete(t, tenantsPath+"/"+name)
	if got := s.getTenant(t, c, name); got.DeletionTimestamp.IsZero() || len(got.Finalizers) != 1 {
		t.Fatalf("the Tenant must be held by its finalizer: deletionTimestamp=%v finalizers=%v", got.DeletionTimestamp, got.Finalizers)
	}

	res := mustReconcile(t, r, name)
	if mustNamespace(t, c, name).DeletionTimestamp.IsZero() {
		t.Fatal("cleanup did not delete the owned namespace")
	}
	if res.RequeueAfter == 0 {
		t.Error("cleanup must requeue while the namespace is still terminating")
	}
	// Still terminating: the finalizer must stay however many times we reconcile.
	for i := 0; i < 3; i++ {
		mustReconcile(t, r, name)
		if got := s.getTenant(t, c, name); len(got.Finalizers) != 1 {
			t.Fatalf("pass %d: the finalizer was removed while the namespace still exists: %v", i, got.Finalizers)
		}
	}
	s.finishNamespace(t, name)
	requireNoNamespace(t, c, name)
	mustReconcile(t, r, name)
	if r := s.get(t, tenantsPath+"/"+name); r.Code != http.StatusNotFound {
		t.Fatalf("the Tenant must be gone once the namespace is NotFound, got %d", r.Code)
	}
}

func TestTenantDeletionNeverDeletesANamespaceItCannotProveItOwns(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	cases := []struct {
		name  string
		patch func(tn *v1alpha1.Tenant) string
	}{
		{"markers removed", func(*v1alpha1.Tenant) string {
			return `{"metadata":{"labels":{"` + controller.LabelTenant + `":null,"` + controller.LabelTenantUID + `":null}}}`
		}},
		{"uid marker points at another Tenant", func(*v1alpha1.Tenant) string {
			return `{"metadata":{"labels":{"` + controller.LabelTenantUID + `":"11111111-1111-1111-1111-111111111111"}}}`
		}},
	}
	for _, cs := range cases {
		t.Run(cs.name, func(t *testing.T) {
			defer guard(t)
			name := s.unique("tc-del-foreign")
			tn := s.tenantFixture(t, c, name)
			r := &controller.TenantReconciler{Client: c}
			mustReconcile(t, r, name)
			p := s.do(t, http.MethodPatch, "/api/v1/namespaces/"+name, "application/merge-patch+json", "application/json", []byte(cs.patch(tn)))
			if p.Code != http.StatusOK {
				t.Fatalf("patching namespace labels: %d %s", p.Code, p.Body)
			}
			before := mustNamespace(t, c, name)

			s.delete(t, tenantsPath+"/"+name)
			for i := 0; i < 3; i++ {
				res, err := reconcileOnce(t, r, name)
				if err != nil || res.RequeueAfter == 0 {
					t.Fatalf("pass %d: want a quiet retry, got %+v, %v", i, res, err)
				}
			}
			after := mustNamespace(t, c, name)
			if !after.DeletionTimestamp.IsZero() || after.ResourceVersion != before.ResourceVersion {
				t.Errorf("a namespace without proof of ownership was touched: %+v", after.ObjectMeta)
			}
			if got := s.getTenant(t, c, name); len(got.Finalizers) != 1 {
				t.Errorf("the finalizer was dropped although cleanup could not be proved: %v", got.Finalizers)
			}
		})
	}
}

func TestTenantReconcilerKeepsStateSafeWhenTheAPIFails(t *testing.T) {
	defer guard(t)
	s := need(t)
	base := s.typedClient(t)
	boom := errors.New("injected API failure")

	t.Run("namespace create fails", func(t *testing.T) {
		defer guard(t)
		name := s.unique("tc-err-create")
		s.tenantFixture(t, base, name)
		fail := true
		c := interceptor.NewClient(base, interceptor.Funcs{Create: func(ctx context.Context, w client.WithWatch, o client.Object, opts ...client.CreateOption) error {
			if _, ok := o.(*corev1.Namespace); ok && fail {
				return boom
			}
			return w.Create(ctx, o, opts...)
		}})
		r := &controller.TenantReconciler{Client: c}
		if _, err := reconcileOnce(t, r, name); !errors.Is(err, boom) {
			t.Fatalf("want the injected error returned for retry, got %v", err)
		}
		requireNoNamespace(t, base, name)
		if got := s.getTenant(t, base, name); len(got.Finalizers) != 1 {
			t.Errorf("the finalizer must already be present when namespace creation fails: %v", got.Finalizers)
		}
		fail = false
		mustReconcile(t, r, name)
		mustNamespace(t, base, name)
	})

	t.Run("reading the namespace fails during cleanup", func(t *testing.T) {
		defer guard(t)
		name := s.unique("tc-err-read")
		s.tenantFixture(t, base, name)
		mustReconcile(t, &controller.TenantReconciler{Client: base}, name)
		s.delete(t, tenantsPath+"/"+name)
		c := interceptor.NewClient(base, interceptor.Funcs{Get: func(ctx context.Context, w client.WithWatch, k client.ObjectKey, o client.Object, opts ...client.GetOption) error {
			if _, ok := o.(*corev1.Namespace); ok {
				return boom
			}
			return w.Get(ctx, k, o, opts...)
		}})
		if _, err := reconcileOnce(t, &controller.TenantReconciler{Client: c}, name); !errors.Is(err, boom) {
			t.Fatalf("want the injected error, got %v", err)
		}
		if got := s.getTenant(t, base, name); len(got.Finalizers) != 1 {
			t.Errorf("an unreadable namespace must not release the finalizer: %v", got.Finalizers)
		}
		if !mustNamespace(t, base, name).DeletionTimestamp.IsZero() {
			t.Error("the namespace was deleted although the read failed")
		}
	})

	t.Run("namespace delete fails", func(t *testing.T) {
		defer guard(t)
		name := s.unique("tc-err-delete")
		s.tenantFixture(t, base, name)
		mustReconcile(t, &controller.TenantReconciler{Client: base}, name)
		s.delete(t, tenantsPath+"/"+name)
		c := interceptor.NewClient(base, interceptor.Funcs{Delete: func(ctx context.Context, w client.WithWatch, o client.Object, opts ...client.DeleteOption) error {
			if _, ok := o.(*corev1.Namespace); ok {
				return boom
			}
			return w.Delete(ctx, o, opts...)
		}})
		if _, err := reconcileOnce(t, &controller.TenantReconciler{Client: c}, name); !errors.Is(err, boom) {
			t.Fatalf("want the injected error, got %v", err)
		}
		if got := s.getTenant(t, base, name); len(got.Finalizers) != 1 {
			t.Errorf("a failed delete must keep the finalizer: %v", got.Finalizers)
		}
	})

	t.Run("namespace delete is guarded by the observed uid", func(t *testing.T) {
		defer guard(t)
		name := s.unique("tc-err-uid")
		s.tenantFixture(t, base, name)
		mustReconcile(t, &controller.TenantReconciler{Client: base}, name)
		s.delete(t, tenantsPath+"/"+name)
		var got *client.DeleteOptions
		c := interceptor.NewClient(base, interceptor.Funcs{Delete: func(ctx context.Context, w client.WithWatch, o client.Object, opts ...client.DeleteOption) error {
			if _, ok := o.(*corev1.Namespace); ok {
				got = &client.DeleteOptions{}
				got.ApplyOptions(opts)
			}
			return w.Delete(ctx, o, opts...)
		}})
		mustReconcile(t, &controller.TenantReconciler{Client: c}, name)
		ns := mustNamespace(t, base, name)
		if got == nil || got.Preconditions == nil || got.Preconditions.UID == nil || *got.Preconditions.UID != ns.UID {
			t.Errorf("the namespace delete must carry a UID precondition equal to the observed namespace uid %s, got %+v", ns.UID, got)
		}
	})
}

// manager-driven tests: the watches, not direct calls, drive reconciliation.

func (s *testSuite) runManager(t *testing.T) {
	t.Helper()
	opts := testManagerOptions(t)
	s.startManager(t, opts)
	waitForStatus(t, opts.HealthAddr, "/readyz", http.StatusOK)
}

func TestManagerReconcilesATenantIntoItsOwnedNamespaceThroughTheWatches(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	s.runManager(t)
	name := s.unique("tc-mgr")
	tn := s.tenantFixture(t, c, name)

	eventually(t, "the owned namespace to appear", func() bool {
		ns, err := getNamespace(c, name)
		return err == nil && ns.Labels[controller.LabelTenant] == name && ns.Labels[controller.LabelTenantUID] == string(tn.UID)
	})
	eventually(t, "the finalizer", func() bool { return len(s.getTenant(t, c, name).Finalizers) == 1 })

	// Deleting the Tenant: the manager removes the owned namespace and holds the Tenant until it is gone.
	s.delete(t, tenantsPath+"/"+name)
	eventually(t, "the owned namespace to start terminating", func() bool {
		ns, err := getNamespace(c, name)
		return err == nil && !ns.DeletionTimestamp.IsZero()
	})
	time.Sleep(time.Second)
	if got := s.getTenant(t, c, name); len(got.Finalizers) != 1 {
		t.Fatalf("the Tenant lost its finalizer while its namespace still exists: %v", got.Finalizers)
	}
	s.finishNamespace(t, name)
	eventually(t, "the Tenant to be released and gone", func() bool {
		return s.get(t, tenantsPath+"/"+name).Code == http.StatusNotFound
	})
}

func TestManagerLeavesAForeignNamespaceAlone(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	s.runManager(t)
	name := s.unique("tc-mgr-foreign")
	foreignNamespace(t, c, name, nil)
	rv := mustNamespace(t, c, name).ResourceVersion
	s.tenantFixture(t, c, name)

	time.Sleep(3 * time.Second)
	ns := mustNamespace(t, c, name)
	if ns.ResourceVersion != rv || ns.Labels[controller.LabelTenant] != "" {
		t.Errorf("the manager changed a foreign namespace: %+v", ns.ObjectMeta)
	}
}

func (s *testSuite) addTenantFinalizer(t *testing.T, name string) {
	t.Helper()
	s.patchTenantSpec(t, name, `{"metadata":{"finalizers":["`+controller.Finalizer+`"]}}`)
}

func TestTenantPreflightAddsTheFinalizerForAnAlreadyOwnedNamespaceBeforeChildren(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tc-pre-owned")
	tn := s.tenantFixture(t, c, name)
	owned := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: name, Labels: controller.Labels(tn)}}
	if err := c.Create(context.Background(), owned); err != nil {
		t.Fatal(err)
	}
	mustReconcile(t, &controller.TenantReconciler{Client: c}, name)
	if got := s.getTenant(t, c, name); len(got.Finalizers) != 1 {
		t.Errorf("an owned namespace needs the finalizer before children: %v", got.Finalizers)
	}
	mustQuota(t, c, name)
}

func TestTenantPreflightReadFailureAddsNoFinalizerAndCreatesNothing(t *testing.T) {
	defer guard(t)
	s := need(t)
	base := s.typedClient(t)
	name := s.unique("tc-pre-err")
	s.tenantFixture(t, base, name)
	boom := errors.New("injected API failure")
	c := interceptor.NewClient(base, interceptor.Funcs{Get: func(ctx context.Context, w client.WithWatch, k client.ObjectKey, o client.Object, opts ...client.GetOption) error {
		if _, ok := o.(*corev1.Namespace); ok {
			return boom
		}
		return w.Get(ctx, k, o, opts...)
	}})
	if _, err := reconcileOnce(t, &controller.TenantReconciler{Client: c}, name); !errors.Is(err, boom) {
		t.Fatalf("want the injected error, got %v", err)
	}
	if got := s.getTenant(t, base, name); len(got.Finalizers) != 0 {
		t.Errorf("an unreadable namespace must not lead to a finalizer: %v", got.Finalizers)
	}
	requireNoNamespace(t, base, name)
}

// racingCreate makes the namespace create lose a race: a foreign namespace appears just before the
// controller's own create, which then fails with the real AlreadyExists from the API server.
func racingCreate(t *testing.T, base client.WithWatch, name string) client.WithWatch {
	return interceptor.NewClient(base, interceptor.Funcs{Create: func(ctx context.Context, w client.WithWatch, o client.Object, opts ...client.CreateOption) error {
		if ns, ok := o.(*corev1.Namespace); ok && ns.Name == name {
			foreignNamespace(t, w, name, nil)
		}
		return w.Create(ctx, o, opts...)
	}})
}

func TestTenantLosingTheNamespaceCreateRaceTakesBackAFinalizerItJustAdded(t *testing.T) {
	defer guard(t)
	s := need(t)
	base := s.typedClient(t)
	name := s.unique("tc-race-new")
	s.tenantFixture(t, base, name)

	res, err := reconcileOnce(t, &controller.TenantReconciler{Client: racingCreate(t, base, name)}, name)
	if err != nil || res.RequeueAfter == 0 {
		t.Fatalf("a lost race is a reported conflict, got %+v, %v", res, err)
	}
	if got := s.getTenant(t, base, name); len(got.Finalizers) != 0 {
		t.Errorf("the finalizer added in this very pass must be taken back: %v", got.Finalizers)
	}
	ns := mustNamespace(t, base, name)
	if ns.Annotations["owner"] != "someone-else" || ns.Labels[controller.LabelTenant] != "" {
		t.Errorf("the foreign namespace was changed: %+v", ns.ObjectMeta)
	}
}

func TestTenantLosingTheNamespaceCreateRaceKeepsAFinalizerThatAlreadyExisted(t *testing.T) {
	defer guard(t)
	s := need(t)
	base := s.typedClient(t)
	name := s.unique("tc-race-old")
	s.tenantFixture(t, base, name)
	s.addTenantFinalizer(t, name) // ownership was established earlier

	res, err := reconcileOnce(t, &controller.TenantReconciler{Client: racingCreate(t, base, name)}, name)
	if err != nil || res.RequeueAfter == 0 {
		t.Fatalf("a lost race is a reported conflict, got %+v, %v", res, err)
	}
	if got := s.getTenant(t, base, name); len(got.Finalizers) != 1 {
		t.Errorf("a finalizer that existed before the pass must be kept: %v", got.Finalizers)
	}
	if mustNamespace(t, base, name).Annotations["owner"] != "someone-else" {
		t.Error("the foreign namespace was changed")
	}
}

func TestTenantFinalizerReleaseFailureKeepsTheFinalizerAndIsRetried(t *testing.T) {
	defer guard(t)
	s := need(t)
	base := s.typedClient(t)
	name := s.unique("tc-err-release")
	s.tenantFixture(t, base, name)
	mustReconcile(t, &controller.TenantReconciler{Client: base}, name)
	s.delete(t, tenantsPath+"/"+name)
	mustReconcile(t, &controller.TenantReconciler{Client: base}, name) // starts namespace deletion
	s.finishNamespace(t, name)                                         // namespace is now NotFound

	boom := errors.New("injected API failure")
	fail := true
	c := interceptor.NewClient(base, interceptor.Funcs{Patch: func(ctx context.Context, w client.WithWatch, o client.Object, p client.Patch, opts ...client.PatchOption) error {
		if _, ok := o.(*v1alpha1.Tenant); ok && fail {
			return boom
		}
		return w.Patch(ctx, o, p, opts...)
	}})
	r := &controller.TenantReconciler{Client: c}
	if _, err := reconcileOnce(t, r, name); !errors.Is(err, boom) {
		t.Fatalf("want the injected error returned for retry, got %v", err)
	}
	if got := s.getTenant(t, base, name); len(got.Finalizers) != 1 {
		t.Fatalf("a failed release must keep the finalizer: %v", got.Finalizers)
	}
	fail = false
	mustReconcile(t, r, name)
	if r := s.get(t, tenantsPath+"/"+name); r.Code != http.StatusNotFound {
		t.Fatalf("the retry must release the Tenant, got %d", r.Code)
	}
}
