package apitest

import (
	"context"
	"net/http"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

func agentRec(c client.Client) *controller.AgentReconciler {
	return &controller.AgentReconciler{Client: c}
}

func mustAgentReconcile(t *testing.T, r *controller.AgentReconciler, ns, name string) {
	t.Helper()
	if _, err := r.Reconcile(context.Background(), agentReq(ns, name)); err != nil {
		t.Fatalf("reconciling Agent %s/%s: %v", ns, name, err)
	}
}

func getSA(c client.Client, ns, name string) (*corev1.ServiceAccount, error) {
	var sa corev1.ServiceAccount
	err := c.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: name}, &sa)
	return &sa, err
}

func mustSA(t *testing.T, c client.Client, ns, name string) *corev1.ServiceAccount {
	t.Helper()
	sa, err := getSA(c, ns, name)
	if err != nil {
		t.Fatalf("getting ServiceAccount %s/%s: %v", ns, name, err)
	}
	return sa
}

func requireNoSA(t *testing.T, c client.Client, ns, name string) {
	t.Helper()
	if _, err := getSA(c, ns, name); err == nil {
		t.Fatalf("ServiceAccount %s/%s exists but must not", ns, name)
	}
}

// requireAgentOwned checks the four labels, the Agent controller ownerReference and the absence of any
// Tenant or cross-namespace reference.
func requireAgentOwned(t *testing.T, o metav1.Object, tn *v1alpha1.Tenant, a *v1alpha1.Agent) {
	t.Helper()
	want := controller.AgentLabels(tn, a)
	for k, v := range want {
		if o.GetLabels()[k] != v {
			t.Errorf("%s: label %s = %q, want %q", o.GetName(), k, o.GetLabels()[k], v)
		}
	}
	refs := o.GetOwnerReferences()
	if len(refs) != 1 || refs[0].Kind != "Agent" || refs[0].UID != a.UID || refs[0].Name != a.Name || refs[0].Controller == nil || !*refs[0].Controller {
		t.Errorf("%s: ownerReferences = %+v, want exactly the Agent as controller", o.GetName(), refs)
	}
	if o.GetNamespace() != a.Namespace {
		t.Errorf("%s: namespace %q, want %q", o.GetName(), o.GetNamespace(), a.Namespace)
	}
}

func TestAgentServiceAccountIsCreatedOwnedWithoutATokenMount(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	mustAgentReconcile(t, agentRec(c), tn.Name, a.Name)

	sa := mustSA(t, c, tn.Name, a.Name)
	requireAgentOwned(t, sa, tn, a)
	if sa.AutomountServiceAccountToken == nil || *sa.AutomountServiceAccountToken {
		t.Errorf("automountServiceAccountToken = %v, want false", sa.AutomountServiceAccountToken)
	}
	if len(sa.Secrets) != 0 || len(sa.ImagePullSecrets) != 0 {
		t.Errorf("the ServiceAccount references Secrets: %+v", sa)
	}
}

func TestAgentServiceAccountUnchangedReconcileWritesNothingAndDriftIsCorrected(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	r := agentRec(c)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	rv := mustSA(t, c, tn.Name, a.Name).ResourceVersion
	for i := 0; i < 3; i++ {
		mustAgentReconcile(t, r, tn.Name, a.Name)
	}
	if got := mustSA(t, c, tn.Name, a.Name).ResourceVersion; got != rv {
		t.Errorf("ServiceAccount resourceVersion %s -> %s on unchanged reconciles", rv, got)
	}

	sa := mustSA(t, c, tn.Name, a.Name)
	sa.AutomountServiceAccountToken = ptr.To(true)
	sa.Annotations = map[string]string{"note": "kept"}
	sa.ImagePullSecrets = []corev1.LocalObjectReference{{Name: "pull"}}
	if err := c.Update(context.Background(), sa); err != nil {
		t.Fatal(err)
	}
	mustAgentReconcile(t, r, tn.Name, a.Name)
	got := mustSA(t, c, tn.Name, a.Name)
	if got.AutomountServiceAccountToken == nil || *got.AutomountServiceAccountToken {
		t.Error("the token mount was not switched back off")
	}
	if got.Annotations["note"] != "kept" || len(got.ImagePullSecrets) != 1 {
		t.Errorf("fields the controller does not own were changed: %+v", got)
	}

	if err := c.Delete(context.Background(), got); err != nil {
		t.Fatal(err)
	}
	mustAgentReconcile(t, r, tn.Name, a.Name)
	requireAgentOwned(t, mustSA(t, c, tn.Name, a.Name), tn, a)
}

func TestAgentServiceAccountNeverAdoptsOrChangesAForeignOneWithTheSameName(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	cases := map[string]func(tn *v1alpha1.Tenant, a *v1alpha1.Agent, sa *corev1.ServiceAccount){
		"no labels and no owner": func(_ *v1alpha1.Tenant, _ *v1alpha1.Agent, sa *corev1.ServiceAccount) {},
		"all labels but no controller reference": func(tn *v1alpha1.Tenant, a *v1alpha1.Agent, sa *corev1.ServiceAccount) {
			sa.Labels = controller.AgentLabels(tn, a)
		},
		"a stale Agent uid in the reference": func(tn *v1alpha1.Tenant, a *v1alpha1.Agent, sa *corev1.ServiceAccount) {
			sa.Labels = controller.AgentLabels(tn, a)
			sa.OwnerReferences = []metav1.OwnerReference{{APIVersion: v1alpha1.GroupVersion.String(), Kind: "Agent", Name: a.Name, UID: "33333333-3333-3333-3333-333333333333", Controller: ptr.To(true)}}
		},
		"labels of another Agent": func(tn *v1alpha1.Tenant, a *v1alpha1.Agent, sa *corev1.ServiceAccount) {
			l := controller.AgentLabels(tn, a)
			l[controller.LabelAgentUID] = "44444444-4444-4444-4444-444444444444"
			sa.Labels = l
			sa.OwnerReferences = []metav1.OwnerReference{{APIVersion: v1alpha1.GroupVersion.String(), Kind: "Agent", Name: a.Name, UID: a.UID, Controller: ptr.To(true)}}
		},
	}
	for what, mk := range cases {
		t.Run(what, func(t *testing.T) {
			defer guard(t)
			tn := s.tenantNS(t, c)
			a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
			foreign := &corev1.ServiceAccount{
				ObjectMeta:                   metav1.ObjectMeta{Name: a.Name, Namespace: tn.Name, Annotations: map[string]string{"owner": "someone-else"}},
				AutomountServiceAccountToken: ptr.To(true),
			}
			mk(tn, a, foreign)
			if err := c.Create(context.Background(), foreign); err != nil {
				t.Fatal(err)
			}
			before := mustSA(t, c, tn.Name, a.Name)
			res, err := agentRec(c).Reconcile(context.Background(), agentReq(tn.Name, a.Name))
			if err != nil || res.RequeueAfter == 0 {
				t.Fatalf("a conflict is reported and re-checked later, got %+v, %v", res, err)
			}
			after := mustSA(t, c, tn.Name, a.Name)
			if after.ResourceVersion != before.ResourceVersion || after.AutomountServiceAccountToken == nil || !*after.AutomountServiceAccountToken || after.Annotations["owner"] != "someone-else" {
				t.Errorf("the foreign ServiceAccount was modified: %+v -> %+v", before, after)
			}
		})
	}
}

func TestAgentGetsNoChildrenWhereOwnershipIsNotProved(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	r := agentRec(c)

	t.Run("namespace is not a Tenant namespace", func(t *testing.T) {
		defer guard(t)
		a := s.agentFixture(t, c, "default", validAgent(s.unique("agent")))
		mustAgentReconcile(t, r, "default", a.Name)
		requireNoSA(t, c, "default", a.Name)
	})
	t.Run("the Tenant does not exist", func(t *testing.T) {
		defer guard(t)
		ns := s.unique("at-orphan")
		foreignNamespace(t, c, ns, map[string]string{controller.LabelTenant: ns, controller.LabelTenantUID: "11111111-1111-1111-1111-111111111111"})
		a := s.agentFixture(t, c, ns, validAgent(s.unique("agent")))
		mustAgentReconcile(t, r, ns, a.Name)
		requireNoSA(t, c, ns, a.Name)
	})
	t.Run("the namespace is terminating", func(t *testing.T) {
		defer guard(t)
		tn := s.tenantNS(t, c)
		a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
		s.delete(t, "/api/v1/namespaces/"+tn.Name)
		mustAgentReconcile(t, r, tn.Name, a.Name)
		requireNoSA(t, c, tn.Name, a.Name)
	})
	t.Run("the Tenant is being deleted", func(t *testing.T) {
		defer guard(t)
		tn := s.tenantNS(t, c)
		a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
		s.delete(t, tenantsPath+"/"+tn.Name)
		mustAgentReconcile(t, r, tn.Name, a.Name)
		requireNoSA(t, c, tn.Name, a.Name)
	})
	t.Run("the namespace carries another uid", func(t *testing.T) {
		defer guard(t)
		tn := s.tenantNS(t, c)
		a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
		p := s.do(t, http.MethodPatch, "/api/v1/namespaces/"+tn.Name, "application/merge-patch+json", "application/json", []byte(`{"metadata":{"labels":{"`+controller.LabelTenantUID+`":"55555555-5555-5555-5555-555555555555"}}}`))
		if p.Code != http.StatusOK {
			t.Fatalf("patching: %d %s", p.Code, p.Body)
		}
		mustAgentReconcile(t, r, tn.Name, a.Name)
		requireNoSA(t, c, tn.Name, a.Name)
	})
}

func TestAgentBeingDeletedIsNeverReconciledIntoNewChildren(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	obj := validAgent(s.unique("agent"))
	obj["metadata"].(map[string]any)["finalizers"] = []any{"test.agentplane.io/hold"}
	a := s.agentFixture(t, c, tn.Name, obj)
	t.Cleanup(func() {
		s.do(t, http.MethodPatch, agentsPath(tn.Name)+"/"+a.Name, "application/merge-patch+json", "application/json", []byte(`{"metadata":{"finalizers":null}}`))
	})
	r := agentRec(c)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	if err := c.Delete(context.Background(), mustSA(t, c, tn.Name, a.Name)); err != nil {
		t.Fatal(err)
	}
	s.delete(t, agentsPath(tn.Name)+"/"+a.Name) // held by the test finalizer: terminating, not gone
	if got := s.getAgent(t, c, tn.Name, a.Name); got.DeletionTimestamp.IsZero() {
		t.Fatal("the Agent must be terminating")
	}
	mustAgentReconcile(t, r, tn.Name, a.Name)
	requireNoSA(t, c, tn.Name, a.Name)
}
