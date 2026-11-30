package apitest

import (
	"context"
	"net/http"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	eventsv1 "k8s.io/api/events/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

// Manager-driven Agent tests: the watches, not direct Reconcile calls, drive reconciliation. No
// timing claim is made (the under-30-second drift target is P1-T6); waits are only generous bounds.
//
// envtest has no garbage collector and no Deployment controller: nothing here says children were
// garbage collected or that a Pod ran.

// readyTenantNS waits for the manager's Tenant controller to build the Tenant's namespace.
func (s *testSuite) readyTenantNS(t *testing.T, c client.Client) *v1alpha1.Tenant {
	t.Helper()
	name := s.unique("am")
	tn := s.tenantFixture(t, c, name)
	eventually(t, "the Tenant to be Ready", func() bool {
		rc := meta.FindStatusCondition(s.getTenant(t, c, name).Status.Conditions, v1alpha1.ConditionReady)
		return rc != nil && rc.Status == metav1.ConditionTrue
	})
	return tn
}

func (s *testSuite) agentReconciled(t *testing.T, c client.Client, ns, name string) bool {
	rc := meta.FindStatusCondition(s.getAgent(t, c, ns, name).Status.Conditions, v1alpha1.ConditionReconciled)
	return rc != nil && rc.Status == metav1.ConditionTrue
}

func TestManagerBuildsAnAgentsChildrenAndReportsOneEventPerTransition(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	s.runManager(t)
	tn := s.readyTenantNS(t, c)
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))

	eventually(t, "the Agent to be Reconciled", func() bool { return s.agentReconciled(t, c, tn.Name, a.Name) })
	requireAgentOwned(t, mustSA(t, c, tn.Name, a.Name), tn, a)
	requireAgentOwned(t, mustDeployment(t, c, tn.Name, a.Name), tn, a)
	requireAgentOwned(t, mustService(t, c, tn.Name, a.Name), tn, a)
	got := s.getAgent(t, c, tn.Name, a.Name)
	requireAgentState(t, got, metav1.ConditionTrue, metav1.ConditionFalse, controller.ReasonReconciled, controller.ReasonRolloutInProgress)
	if got.Status.ObservedGeneration != got.Generation {
		t.Errorf("observedGeneration = %d, want %d", got.Status.ObservedGeneration, got.Generation)
	}

	// Stand-in for the Deployment controller: the manager's Deployment watch turns it into Ready.
	s.markRolledOut(t, c, tn.Name, a.Name, 1, 1, 1)
	eventually(t, "the Agent to become Ready through the Deployment watch", func() bool {
		rc := meta.FindStatusCondition(s.getAgent(t, c, tn.Name, a.Name).Status.Conditions, v1alpha1.ConditionReady)
		return rc != nil && rc.Status == metav1.ConditionTrue
	})

	// Real events through the events.k8s.io recorder: exactly the two transitions, nothing per no-op pass.
	time.Sleep(2 * time.Second)
	var list eventsv1.EventList
	if err := c.List(context.Background(), &list, client.InNamespace(tn.Name)); err != nil {
		t.Fatal(err)
	}
	count := map[string]int{}
	for _, e := range list.Items {
		if e.Regarding.UID == a.UID {
			n := 1
			if e.Series != nil {
				n = int(e.Series.Count)
			}
			count[e.Reason] += n
		}
	}
	if count[controller.ReasonRolloutInProgress] != 1 || count[controller.ReasonReady] != 1 || len(count) != 2 {
		t.Errorf("event occurrences by reason = %v, want exactly one RolloutInProgress and one Ready", count)
	}
}

func TestManagerFollowsASpecChangeAndCorrectsDriftOnEveryOwnedKindLeavingOthersAlone(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	s.runManager(t)
	tn := s.readyTenantNS(t, c)
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	b := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	for _, x := range []*v1alpha1.Agent{a, b} {
		x := x
		eventually(t, "Agent "+x.Name+" to be Reconciled", func() bool { return s.agentReconciled(t, c, tn.Name, x.Name) })
	}
	other := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "not-ours", Namespace: tn.Name}, Data: map[string]string{"a": "b"}}
	if err := c.Create(context.Background(), other); err != nil {
		t.Fatal(err)
	}
	bDep, bSvc, bSA := mustDeployment(t, c, tn.Name, b.Name).ResourceVersion, mustService(t, c, tn.Name, b.Name).ResourceVersion, mustSA(t, c, tn.Name, b.Name).ResourceVersion

	// A spec change reaches the Deployment through the Agent watch.
	s.patchAgent(t, tn.Name, a.Name, `{"spec":{"image":"registry.example.invalid/team-a/agent:2.0.0","replicas":2}}`)
	eventually(t, "the Deployment to follow the Agent spec", func() bool {
		d := mustDeployment(t, c, tn.Name, a.Name)
		return d.Spec.Template.Spec.Containers[0].Image == "registry.example.invalid/team-a/agent:2.0.0" && *d.Spec.Replicas == 2
	})

	// Edits to the owned children come back through the owner watches.
	d := mustDeployment(t, c, tn.Name, a.Name)
	d.Spec.Template.Spec.Containers[0].Image = "evil:1"
	d.Spec.Template.Spec.HostNetwork = true
	if err := c.Update(context.Background(), d); err != nil {
		t.Fatal(err)
	}
	eventually(t, "the edited Deployment to be restored", func() bool {
		d := mustDeployment(t, c, tn.Name, a.Name)
		return d.Spec.Template.Spec.Containers[0].Image == "registry.example.invalid/team-a/agent:2.0.0" && !d.Spec.Template.Spec.HostNetwork
	})
	svc := mustService(t, c, tn.Name, a.Name)
	svc.Spec.Ports[0].Port = 81
	if err := c.Update(context.Background(), svc); err != nil {
		t.Fatal(err)
	}
	eventually(t, "the edited Service to be restored", func() bool { return mustService(t, c, tn.Name, a.Name).Spec.Ports[0].Port == 8080 })
	sa := mustSA(t, c, tn.Name, a.Name)
	sa.AutomountServiceAccountToken = ptr.To(true)
	if err := c.Update(context.Background(), sa); err != nil {
		t.Fatal(err)
	}
	eventually(t, "the edited ServiceAccount to be restored", func() bool {
		v := mustSA(t, c, tn.Name, a.Name).AutomountServiceAccountToken
		return v != nil && !*v
	})

	// Deleted children come back, each with a new UID.
	for _, k := range []struct {
		name string
		get  func() (client.Object, error)
	}{
		{"ServiceAccount", func() (client.Object, error) { return getSA(c, tn.Name, a.Name) }},
		{"Deployment", func() (client.Object, error) { return getDeployment(c, tn.Name, a.Name) }},
		{"Service", func() (client.Object, error) { return getService(c, tn.Name, a.Name) }},
	} {
		old, err := k.get()
		if err != nil {
			t.Fatal(err)
		}
		oldUID := old.GetUID()
		if err := c.Delete(context.Background(), old); err != nil {
			t.Fatal(err)
		}
		eventually(t, k.name+" to be recreated", func() bool {
			o, err := k.get()
			return err == nil && o.GetUID() != oldUID
		})
	}

	// The other Agent's children and an unowned object were never touched.
	time.Sleep(time.Second)
	if mustDeployment(t, c, tn.Name, b.Name).ResourceVersion != bDep || mustService(t, c, tn.Name, b.Name).ResourceVersion != bSvc || mustSA(t, c, tn.Name, b.Name).ResourceVersion != bSA {
		t.Error("another Agent's children were rewritten by changes to this Agent's")
	}
	var cm corev1.ConfigMap
	if err := c.Get(context.Background(), types.NamespacedName{Namespace: tn.Name, Name: "not-ours"}, &cm); err != nil || cm.ResourceVersion != other.ResourceVersion {
		t.Errorf("the unowned ConfigMap was touched: %v", err)
	}
}

func TestManagerPicksUpAnAgentWhenTheNamespaceBecomesAProvedTenantNamespace(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	s.runManager(t)
	// A namespace that exists first, without Tenant labels, then a Tenant of the same name: the Tenant
	// controller refuses to adopt the foreign namespace. The Agent waits.
	ns := s.unique("am-late")
	foreignNamespace(t, c, ns, nil)
	tn := s.tenantFixture(t, c, ns)
	a := s.agentFixture(t, c, ns, validAgent(s.unique("agent")))
	eventually(t, "the Agent to report that the namespace is not a Tenant namespace", func() bool {
		rc := meta.FindStatusCondition(s.getAgent(t, c, ns, a.Name).Status.Conditions, v1alpha1.ConditionReconciled)
		return rc != nil && rc.Reason == controller.ReasonNamespaceNotManaged
	})
	requireNoDeployment(t, c, ns, a.Name)

	// An operator resolves the conflict by labelling the namespace for that Tenant; the namespace watch
	// enqueues the Agent.
	p := s.do(t, http.MethodPatch, "/api/v1/namespaces/"+ns, "application/merge-patch+json", "application/json",
		[]byte(`{"metadata":{"labels":{"`+controller.LabelTenant+`":"`+ns+`","`+controller.LabelTenantUID+`":"`+string(tn.UID)+`"}}}`))
	if p.Code != http.StatusOK {
		t.Fatalf("labelling the namespace: %d %s", p.Code, p.Body)
	}
	eventually(t, "the Agent to be Reconciled once ownership is proved", func() bool { return s.agentReconciled(t, c, ns, a.Name) })
	requireAgentOwned(t, mustDeployment(t, c, ns, a.Name), tn, a)
}

func TestManagerStopsReconcilingAgentsWhenTheirTenantIsDeleted(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	s.runManager(t)
	tn := s.readyTenantNS(t, c)
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	eventually(t, "the Agent to be Reconciled", func() bool { return s.agentReconciled(t, c, tn.Name, a.Name) })

	s.delete(t, tenantsPath+"/"+tn.Name) // the Tenant controller deletes the namespace; envtest never finishes it
	eventually(t, "the Agent to stop being Reconciled", func() bool {
		rc := meta.FindStatusCondition(s.getAgent(t, c, tn.Name, a.Name).Status.Conditions, v1alpha1.ConditionReconciled)
		return rc != nil && rc.Status == metav1.ConditionFalse && (rc.Reason == controller.ReasonTenantTerminating || rc.Reason == controller.ReasonNamespaceTerminating)
	})
	// A child deleted now is not recreated into a dying namespace.
	if err := c.Delete(context.Background(), mustService(t, c, tn.Name, a.Name)); err != nil {
		t.Fatal(err)
	}
	time.Sleep(3 * time.Second)
	if _, err := getService(c, tn.Name, a.Name); err == nil {
		t.Error("a Service was recreated in a namespace whose Tenant is being deleted")
	}
}

func TestManagerLeavesChildrenAloneWhenAnAgentIsDeletedAndDoesNotClaimGarbageCollection(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	s.runManager(t)
	tn := s.readyTenantNS(t, c)
	obj := validAgent(s.unique("agent"))
	obj["metadata"].(map[string]any)["finalizers"] = []any{"test.agentplane.io/hold"}
	a := s.agentFixture(t, c, tn.Name, obj)
	t.Cleanup(func() {
		s.do(t, http.MethodPatch, agentsPath(tn.Name)+"/"+a.Name, "application/merge-patch+json", "application/json", []byte(`{"metadata":{"finalizers":null}}`))
	})
	eventually(t, "the Agent to be Reconciled", func() bool { return s.agentReconciled(t, c, tn.Name, a.Name) })

	s.delete(t, agentsPath(tn.Name)+"/"+a.Name) // held by the test finalizer: terminating
	if err := c.Delete(context.Background(), mustDeployment(t, c, tn.Name, a.Name)); err != nil {
		t.Fatal(err)
	}
	time.Sleep(3 * time.Second)
	requireNoDeployment(t, c, tn.Name, a.Name)
	if got := s.getAgent(t, c, tn.Name, a.Name); got.DeletionTimestamp.IsZero() || len(got.Finalizers) != 1 || got.Finalizers[0] != "test.agentplane.io/hold" {
		t.Errorf("the controller must not add or remove finalizers on an Agent: %+v", got.Finalizers)
	}
	// The remaining children keep their controller ownerReference to the Agent: that reference is what lets a
	// real cluster's garbage collector remove them. envtest has no collector, so nothing is claimed about it.
	if refs := mustSA(t, c, tn.Name, a.Name).OwnerReferences; len(refs) != 1 || refs[0].UID != a.UID {
		t.Errorf("ownerReferences = %+v", refs)
	}
}
