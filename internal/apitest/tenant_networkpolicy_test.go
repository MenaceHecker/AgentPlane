package apitest

import (
	"context"
	"testing"

	networkingv1 "k8s.io/api/networking/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

// ADR-008 decision 5: the default-deny NetworkPolicy. These tests check the object's shape only. A
// NetworkPolicy is enforced by the cluster's CNI; envtest has no data plane and kind's default network
// does not enforce it, so nothing here says that traffic is blocked.

func mustNetworkPolicy(t *testing.T, c client.Client, ns string) *networkingv1.NetworkPolicy {
	t.Helper()
	var np networkingv1.NetworkPolicy
	if err := c.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: controller.NetworkPolicyName}, &np); err != nil {
		t.Fatalf("getting the NetworkPolicy in %s: %v", ns, err)
	}
	return &np
}

func requireDefaultDeny(t *testing.T, np *networkingv1.NetworkPolicy) {
	t.Helper()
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

func TestTenantNetworkPolicyIsDefaultDenyForIngressAndEgress(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tn-map")
	tn := s.tenantFixture(t, c, name)
	mustReconcile(t, &controller.TenantReconciler{Client: c}, name)

	np := mustNetworkPolicy(t, c, name)
	requireDefaultDeny(t, np)
	if np.Labels[controller.LabelTenant] != name || np.Labels[controller.LabelTenantUID] != string(tn.UID) || len(np.OwnerReferences) != 0 {
		t.Errorf("labels %v ownerReferences %v", np.Labels, np.OwnerReferences)
	}
	var list networkingv1.NetworkPolicyList
	if err := c.List(context.Background(), &list, client.InNamespace(name)); err != nil || len(list.Items) != 1 {
		t.Errorf("want exactly one NetworkPolicy in %s, got %d (%v)", name, len(list.Items), err)
	}
}

func TestTenantNetworkPolicyDriftIsCorrectedAndIsStable(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tn-drift")
	s.tenantFixture(t, c, name)
	r := &controller.TenantReconciler{Client: c}
	mustReconcile(t, r, name)
	rv := mustNetworkPolicy(t, c, name).ResourceVersion
	mustReconcile(t, r, name)
	if got := mustNetworkPolicy(t, c, name).ResourceVersion; got != rv {
		t.Errorf("an unchanged reconcile wrote the NetworkPolicy (%s -> %s)", rv, got)
	}

	// Someone opens a hole: allow all ingress and egress, narrow the selector and drop Egress.
	np := mustNetworkPolicy(t, c, name)
	np.Annotations = map[string]string{"note": "kept"}
	np.Spec.Ingress = []networkingv1.NetworkPolicyIngressRule{{}}
	np.Spec.Egress = []networkingv1.NetworkPolicyEgressRule{{}}
	np.Spec.PodSelector = metav1.LabelSelector{MatchLabels: map[string]string{"app": "x"}}
	np.Spec.PolicyTypes = []networkingv1.PolicyType{networkingv1.PolicyTypeIngress}
	if err := c.Update(context.Background(), np); err != nil {
		t.Fatalf("the API server rejected the drift fixture: %v", err)
	}
	mustReconcile(t, r, name)
	got := mustNetworkPolicy(t, c, name)
	requireDefaultDeny(t, got)
	if got.Annotations["note"] != "kept" {
		t.Errorf("an update replaced metadata it does not own: %v", got.Annotations)
	}

	if err := c.Delete(context.Background(), got); err != nil {
		t.Fatal(err)
	}
	mustReconcile(t, r, name)
	requireDefaultDeny(t, mustNetworkPolicy(t, c, name))
}

func TestTenantNetworkPolicyNeverAdoptsOrChangesAForeignOneWithTheSameName(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	probe := &v1alpha1.Tenant{ObjectMeta: metav1.ObjectMeta{Name: "probe", UID: "probe-uid"}}
	for what := range foreignLabelCases(probe) {
		t.Run(what, func(t *testing.T) {
			defer guard(t)
			name := s.unique("tn-foreign")
			tn := s.tenantFixture(t, c, name)
			r := &controller.TenantReconciler{Client: c}
			mustReconcile(t, r, name)
			if err := c.Delete(context.Background(), mustNetworkPolicy(t, c, name)); err != nil {
				t.Fatal(err)
			}
			foreign := &networkingv1.NetworkPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: controller.NetworkPolicyName, Namespace: name, Labels: foreignLabelCases(tn)[what], Annotations: map[string]string{"owner": "someone-else"}},
				Spec: networkingv1.NetworkPolicySpec{
					PodSelector: metav1.LabelSelector{},
					PolicyTypes: []networkingv1.PolicyType{networkingv1.PolicyTypeIngress},
					Ingress:     []networkingv1.NetworkPolicyIngressRule{{}},
				},
			}
			if err := c.Create(context.Background(), foreign); err != nil {
				t.Fatal(err)
			}
			before := mustNetworkPolicy(t, c, name)
			res, err := reconcileOnce(t, r, name)
			if err != nil || res.RequeueAfter == 0 {
				t.Fatalf("a conflict is reported and re-checked later, got %+v, %v", res, err)
			}
			after := mustNetworkPolicy(t, c, name)
			if after.ResourceVersion != before.ResourceVersion || after.Annotations["owner"] != "someone-else" || len(after.Spec.Ingress) != 1 {
				t.Errorf("the foreign NetworkPolicy was modified: %+v -> %+v", before, after)
			}
		})
	}
}

// foreignNetworkPolicy is a NetworkPolicy with the controller's name that the controller does not own.
func foreignNetworkPolicy(ns string, labels map[string]string) *networkingv1.NetworkPolicy {
	return &networkingv1.NetworkPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: controller.NetworkPolicyName, Namespace: ns, Labels: labels, Annotations: map[string]string{"owner": "someone-else"}},
		Spec:       networkingv1.NetworkPolicySpec{PodSelector: metav1.LabelSelector{}, PolicyTypes: []networkingv1.PolicyType{networkingv1.PolicyTypeIngress}},
	}
}
