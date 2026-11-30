package controller

import (
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

func nsFor(name string, labels map[string]string) *corev1.Namespace {
	return &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: name, Labels: labels}}
}

func tenantUID(name, uid string) *v1alpha1.Tenant {
	return &v1alpha1.Tenant{ObjectMeta: metav1.ObjectMeta{Name: name, UID: types.UID(uid)}}
}

func TestCheckPlacementAllowsOnlyAnExactLiveTenantNamespace(t *testing.T) {
	good := map[string]string{LabelTenant: "team-a", LabelTenantUID: "uid-1"}
	terminatingNS := nsFor("team-a", good)
	now := metav1.Now()
	terminatingNS.DeletionTimestamp = &now
	deletingTenant := tenantUID("team-a", "uid-1")
	deletingTenant.DeletionTimestamp = &now

	cases := []struct {
		name       string
		ns         *corev1.Namespace
		tenantName string
		tenant     *v1alpha1.Tenant
		want       string
	}{
		{"exact markers on a live Tenant", nsFor("team-a", good), "team-a", tenantUID("team-a", "uid-1"), ""},
		{"namespace missing", nil, "", nil, ReasonNamespaceNotManaged},
		{"no tenant label", nsFor("default", nil), "", nil, ReasonNamespaceNotManaged},
		{"namespace terminating", terminatingNS, "team-a", tenantUID("team-a", "uid-1"), ReasonNamespaceTerminating},
		{"Tenant missing", nsFor("team-a", good), "team-a", nil, ReasonTenantNotFound},
		{"Tenant has an empty UID", nsFor("team-a", map[string]string{LabelTenant: "team-a", LabelTenantUID: ""}), "team-a", tenantUID("team-a", ""), ReasonOwnershipConflict},
		{"namespace uid label missing", nsFor("team-a", map[string]string{LabelTenant: "team-a"}), "team-a", tenantUID("team-a", "uid-1"), ReasonOwnershipConflict},
		{"namespace carries another Tenant's uid", nsFor("team-a", map[string]string{LabelTenant: "team-a", LabelTenantUID: "uid-2"}), "team-a", tenantUID("team-a", "uid-1"), ReasonOwnershipConflict},
		{"namespace name differs from the Tenant it names", nsFor("other", good), "team-a", tenantUID("team-a", "uid-1"), ReasonOwnershipConflict},
		{"Tenant is being deleted", nsFor("team-a", good), "team-a", deletingTenant, ReasonTenantTerminating},
	}
	for _, c := range cases {
		got := checkPlacement(c.ns, c.tenantName, c.tenant)
		if got.Reason != c.want {
			t.Errorf("%s: reason = %q (%s), want %q", c.name, got.Reason, got.Message, c.want)
		}
		if c.want == "" && (!got.OK() || got.Tenant == nil) {
			t.Errorf("%s: want an allowed placement carrying the Tenant", c.name)
		}
		if c.want != "" && (got.OK() || got.Message == "") {
			t.Errorf("%s: a refusal needs a message and must not be OK", c.name)
		}
	}
}
