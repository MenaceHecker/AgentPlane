package apitest

import (
	"context"
	"testing"

	authzv1 "k8s.io/api/authorization/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

// ADR-008 decision 6: one namespaced read-only Role and RoleBinding for the group
// agentplane.io:tenant:<name>. The group is a naming convention; nothing here creates or
// authenticates users.

func mustRole(t *testing.T, c client.Client, ns string) *rbacv1.Role {
	t.Helper()
	var r rbacv1.Role
	if err := c.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: controller.ReadRoleName}, &r); err != nil {
		t.Fatalf("getting the Role in %s: %v", ns, err)
	}
	return &r
}

func mustRoleBinding(t *testing.T, c client.Client, ns string) *rbacv1.RoleBinding {
	t.Helper()
	var b rbacv1.RoleBinding
	if err := c.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: controller.ReadRoleName}, &b); err != nil {
		t.Fatalf("getting the RoleBinding in %s: %v", ns, err)
	}
	return &b
}

func requireReadOnlyRules(t *testing.T, r *rbacv1.Role) {
	t.Helper()
	want := map[string]bool{
		"/pods": true, "/services": true, "/events": true, "/resourcequotas": true, "/limitranges": true,
		"networking.k8s.io/networkpolicies": true, "apps/deployments": true, "agentplane.io/agents": true,
	}
	got := map[string]bool{}
	for _, rule := range r.Rules {
		if len(rule.Verbs) != 3 || rule.Verbs[0] != "get" || rule.Verbs[1] != "list" || rule.Verbs[2] != "watch" {
			t.Errorf("verbs = %v, want exactly get, list, watch", rule.Verbs)
		}
		for _, g := range rule.APIGroups {
			for _, res := range rule.Resources {
				got[g+"/"+res] = true
			}
		}
	}
	if len(got) != len(want) {
		t.Errorf("granted %v, want exactly %v", got, want)
	}
	for k := range want {
		if !got[k] {
			t.Errorf("missing grant %s", k)
		}
	}
}

func requireGroupBinding(t *testing.T, b *rbacv1.RoleBinding, tenant string) {
	t.Helper()
	if b.RoleRef.Kind != "Role" || b.RoleRef.Name != controller.ReadRoleName || b.RoleRef.APIGroup != "rbac.authorization.k8s.io" {
		t.Errorf("roleRef = %+v", b.RoleRef)
	}
	if len(b.Subjects) != 1 || b.Subjects[0].Kind != "Group" || b.Subjects[0].Name != "agentplane.io:tenant:"+tenant || b.Subjects[0].Namespace != "" {
		t.Errorf("subjects = %+v, want only the group agentplane.io:tenant:%s", b.Subjects, tenant)
	}
}

// allowed asks the API server's own authorizer whether the Tenant group may do something.
func allowed(t *testing.T, c client.Client, tenant, ns, group, verb, apiGroup, resource string) bool {
	t.Helper()
	sar := &authzv1.SubjectAccessReview{Spec: authzv1.SubjectAccessReviewSpec{
		User:   "some-tenant-user",
		Groups: []string{group},
		ResourceAttributes: &authzv1.ResourceAttributes{
			Namespace: ns, Verb: verb, Group: apiGroup, Resource: resource,
		},
	}}
	if err := c.Create(context.Background(), sar); err != nil {
		t.Fatalf("SubjectAccessReview: %v", err)
	}
	return sar.Status.Allowed
}

func TestTenantRBACIsOneNamespacedReadOnlyRoleBoundToTheTenantGroup(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tr-map")
	tn := s.tenantFixture(t, c, name)
	mustReconcile(t, &controller.TenantReconciler{Client: c}, name)

	role, binding := mustRole(t, c, name), mustRoleBinding(t, c, name)
	requireReadOnlyRules(t, role)
	requireGroupBinding(t, binding, name)
	for _, o := range []metav1.Object{role, binding} {
		if o.GetLabels()[controller.LabelTenant] != name || o.GetLabels()[controller.LabelTenantUID] != string(tn.UID) || len(o.GetOwnerReferences()) != 0 {
			t.Errorf("%s: labels %v ownerReferences %v", o.GetName(), o.GetLabels(), o.GetOwnerReferences())
		}
	}
	// Nothing cluster-wide for this Tenant.
	var crs rbacv1.ClusterRoleList
	if err := c.List(context.Background(), &crs, client.MatchingLabels{controller.LabelTenant: name}); err != nil || len(crs.Items) != 0 {
		t.Errorf("ClusterRoles carry the tenant label: %d (%v)", len(crs.Items), err)
	}
	var crbs rbacv1.ClusterRoleBindingList
	if err := c.List(context.Background(), &crbs, client.MatchingLabels{controller.LabelTenant: name}); err != nil || len(crbs.Items) != 0 {
		t.Errorf("ClusterRoleBindings carry the tenant label: %d (%v)", len(crbs.Items), err)
	}
}

// What the API server's authorizer actually says about the group, not just what the Role object contains.
func TestTenantGroupMayReadTheAgreedKindsAndNothingElse(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name, other := s.unique("tr-sar"), s.unique("tr-sar-other")
	s.tenantFixture(t, c, name)
	s.tenantFixture(t, c, other)
	r := &controller.TenantReconciler{Client: c}
	mustReconcile(t, r, name)
	mustReconcile(t, r, other)
	group := "agentplane.io:tenant:" + name

	for _, g := range []struct{ group, resource string }{
		{"", "pods"}, {"", "services"}, {"", "events"}, {"", "resourcequotas"}, {"", "limitranges"},
		{"networking.k8s.io", "networkpolicies"}, {"apps", "deployments"}, {"agentplane.io", "agents"},
	} {
		for _, verb := range []string{"get", "list", "watch"} {
			if !allowed(t, c, name, name, group, verb, g.group, g.resource) {
				t.Errorf("the group must be allowed to %s %s/%s in its namespace", verb, g.group, g.resource)
			}
		}
	}
	denied := []struct{ verb, group, resource string }{
		{"get", "", "secrets"}, {"list", "", "secrets"}, {"watch", "", "secrets"},
		{"create", "", "pods"}, {"update", "", "pods"}, {"patch", "", "pods"}, {"delete", "", "pods"}, {"deletecollection", "", "pods"},
		{"create", "agentplane.io", "agents"}, {"delete", "apps", "deployments"},
		{"get", "", "configmaps"}, {"get", "", "serviceaccounts"}, {"get", "rbac.authorization.k8s.io", "roles"},
		{"get", "agentplane.io", "tenants"}, {"get", "", "namespaces"}, {"create", "", "pods/exec"}, {"get", "", "pods/log"},
	}
	for _, d := range denied {
		if allowed(t, c, name, name, group, d.verb, d.group, d.resource) {
			t.Errorf("the group must not be allowed to %s %s/%s", d.verb, d.group, d.resource)
		}
	}
	// Not in another Tenant's namespace, and the other Tenant's group not in this one.
	if allowed(t, c, name, other, group, "get", "", "pods") {
		t.Error("the group can read pods in another Tenant's namespace")
	}
	if allowed(t, c, name, name, "agentplane.io:tenant:"+other, "get", "", "pods") {
		t.Error("another Tenant's group can read this namespace")
	}
}

func TestTenantRBACDriftIsCorrectedAndIsStable(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tr-drift")
	s.tenantFixture(t, c, name)
	r := &controller.TenantReconciler{Client: c}
	mustReconcile(t, r, name)
	rrv, brv := mustRole(t, c, name).ResourceVersion, mustRoleBinding(t, c, name).ResourceVersion
	mustReconcile(t, r, name)
	if mustRole(t, c, name).ResourceVersion != rrv || mustRoleBinding(t, c, name).ResourceVersion != brv {
		t.Error("an unchanged reconcile wrote the Role or the RoleBinding")
	}

	// Someone grants Secrets with every verb, and adds a subject.
	role := mustRole(t, c, name)
	role.Annotations = map[string]string{"note": "kept"}
	role.Rules = append(role.Rules, rbacv1.PolicyRule{APIGroups: []string{""}, Resources: []string{"secrets"}, Verbs: []string{"*"}})
	role.Rules[0].Verbs = []string{"*"}
	if err := c.Update(context.Background(), role); err != nil {
		t.Fatal(err)
	}
	b := mustRoleBinding(t, c, name)
	b.Subjects = append(b.Subjects, rbacv1.Subject{Kind: "User", APIGroup: rbacv1.GroupName, Name: "mallory"})
	if err := c.Update(context.Background(), b); err != nil {
		t.Fatal(err)
	}
	mustReconcile(t, r, name)
	got := mustRole(t, c, name)
	requireReadOnlyRules(t, got)
	if got.Annotations["note"] != "kept" {
		t.Errorf("an update replaced metadata it does not own: %v", got.Annotations)
	}
	requireGroupBinding(t, mustRoleBinding(t, c, name), name)

	// Deleted objects come back.
	if err := c.Delete(context.Background(), mustRole(t, c, name)); err != nil {
		t.Fatal(err)
	}
	if err := c.Delete(context.Background(), mustRoleBinding(t, c, name)); err != nil {
		t.Fatal(err)
	}
	mustReconcile(t, r, name)
	requireReadOnlyRules(t, mustRole(t, c, name))
	requireGroupBinding(t, mustRoleBinding(t, c, name), name)
}

// roleRef is immutable, so a binding that points somewhere else is replaced, never left in place.
func TestTenantRoleBindingWithAnotherRoleRefIsReplaced(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	name := s.unique("tr-roleref")
	tn := s.tenantFixture(t, c, name)
	r := &controller.TenantReconciler{Client: c}
	mustReconcile(t, r, name)
	old := mustRoleBinding(t, c, name)
	if err := c.Delete(context.Background(), old); err != nil {
		t.Fatal(err)
	}
	tampered := &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: controller.ReadRoleName, Namespace: name, Labels: controller.Labels(tn)},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: "view"},
		Subjects:   []rbacv1.Subject{{Kind: "Group", APIGroup: rbacv1.GroupName, Name: "agentplane.io:tenant:" + name}},
	}
	if err := c.Create(context.Background(), tampered); err != nil {
		t.Fatal(err)
	}
	mustReconcile(t, r, name)
	got := mustRoleBinding(t, c, name)
	requireGroupBinding(t, got, name)
	if got.UID == tampered.UID {
		t.Error("the tampered binding was kept; roleRef cannot be updated so it must be replaced")
	}
}

func TestTenantRBACNeverAdoptsOrChangesAForeignRoleOrBindingWithTheSameName(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	probe := &v1alpha1.Tenant{ObjectMeta: metav1.ObjectMeta{Name: "probe", UID: "probe-uid"}}
	for what := range foreignLabelCases(probe) {
		t.Run(what, func(t *testing.T) {
			defer guard(t)
			name := s.unique("tr-foreign")
			tn := s.tenantFixture(t, c, name)
			r := &controller.TenantReconciler{Client: c}
			mustReconcile(t, r, name)
			if err := c.Delete(context.Background(), mustRole(t, c, name)); err != nil {
				t.Fatal(err)
			}
			if err := c.Delete(context.Background(), mustRoleBinding(t, c, name)); err != nil {
				t.Fatal(err)
			}
			labels := foreignLabelCases(tn)[what]
			foreignRole := &rbacv1.Role{
				ObjectMeta: metav1.ObjectMeta{Name: controller.ReadRoleName, Namespace: name, Labels: labels, Annotations: map[string]string{"owner": "someone-else"}},
				Rules:      []rbacv1.PolicyRule{{APIGroups: []string{""}, Resources: []string{"secrets"}, Verbs: []string{"get"}}},
			}
			if err := c.Create(context.Background(), foreignRole); err != nil {
				t.Fatal(err)
			}
			before := mustRole(t, c, name)
			res, err := reconcileOnce(t, r, name)
			if err != nil || res.RequeueAfter == 0 {
				t.Fatalf("a conflict is reported and re-checked later, got %+v, %v", res, err)
			}
			after := mustRole(t, c, name)
			if after.ResourceVersion != before.ResourceVersion || after.Annotations["owner"] != "someone-else" || len(after.Rules) != 1 {
				t.Errorf("the foreign Role was modified: %+v -> %+v", before, after)
			}

			// Now the binding: replace the foreign Role (so the Role step passes) with ours, and plant a foreign binding.
			if err := c.Delete(context.Background(), after); err != nil {
				t.Fatal(err)
			}
			mustReconcile(t, r, name) // recreates the Role, then recreates the missing binding
			if err := c.Delete(context.Background(), mustRoleBinding(t, c, name)); err != nil {
				t.Fatal(err)
			}
			foreignBinding := &rbacv1.RoleBinding{
				ObjectMeta: metav1.ObjectMeta{Name: controller.ReadRoleName, Namespace: name, Labels: labels, Annotations: map[string]string{"owner": "someone-else"}},
				RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: "view"},
				Subjects:   []rbacv1.Subject{{Kind: "User", APIGroup: rbacv1.GroupName, Name: "someone"}},
			}
			if err := c.Create(context.Background(), foreignBinding); err != nil {
				t.Fatal(err)
			}
			bBefore := mustRoleBinding(t, c, name)
			res, err = reconcileOnce(t, r, name)
			if err != nil || res.RequeueAfter == 0 {
				t.Fatalf("a binding conflict is reported and re-checked later, got %+v, %v", res, err)
			}
			bAfter := mustRoleBinding(t, c, name)
			if bAfter.ResourceVersion != bBefore.ResourceVersion || bAfter.UID != bBefore.UID || bAfter.RoleRef.Name != "view" || bAfter.Annotations["owner"] != "someone-else" {
				t.Errorf("the foreign RoleBinding was modified or replaced: %+v -> %+v", bBefore, bAfter)
			}
		})
	}
}
