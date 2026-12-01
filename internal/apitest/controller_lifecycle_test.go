package apitest

import (
	"context"
	"net/http"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

// Combined lifecycle (P1-T5): the Tenant controller, the Agent controller and the Agent budget webhook run
// together in ONE manager against a disposable API server, and the objects move through the real API
// path. The detailed object-by-object matrices stay in the component suites; this test proves the
// handoffs between the components.
//
// What the disposable API server does not provide, and what this test therefore does NOT show:
//   - no namespace controller: a deleted namespace stays Terminating until standInForNamespaceController
//     clears its spec.finalizers (the last step the real controller performs). That is a named stand-in.
//     Real namespace deletion and any cascade are not exercised.
//   - no garbage collector: the Agent's children are never collected, and fixtureTeardown removes them
//     by hand. Nothing here says they would be garbage collected.
//   - no Deployment or ReplicaSet controller, scheduler or kubelet: no Pod runs and no rollout completes,
//     so the Agent is Reconciled but its Ready condition stays RolloutInProgress throughout.
//   - no drift timing and no restart or leader-election behavior (P1-T6 and P1-T7).

// standInForNamespaceController is the named stand-in for the Kubernetes namespace controller, which
// envtest does not run: it clears the namespace's spec.finalizers so a Terminating namespace can go.
func (s *testSuite) standInForNamespaceController(t *testing.T, name string) {
	t.Helper()
	s.finishNamespace(t, name)
}

// fixtureTeardown is test-harness cleanup of objects the scenario created and nothing else would remove
// in this API server (no garbage collector, no namespace controller). It asserts nothing about cascade.
func fixtureTeardown(t *testing.T, c client.Client, ns, name string) {
	t.Helper()
	ctx := context.Background()
	for _, o := range []client.Object{
		&v1alpha1.Agent{ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: name}},
		&corev1.Service{ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: name}},
		&corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: name}},
	} {
		if err := c.Delete(ctx, o); err != nil && !apierrors.IsNotFound(err) {
			t.Errorf("fixture teardown of %T %s/%s: %v", o, ns, name, err)
		}
	}
	d, err := getDeployment(c, ns, name)
	if err == nil {
		if err := c.Delete(ctx, d); err != nil && !apierrors.IsNotFound(err) {
			t.Errorf("fixture teardown of Deployment %s/%s: %v", ns, name, err)
		}
	}
}

func tenantReadyCondition(tn *v1alpha1.Tenant) *metav1.Condition {
	return meta.FindStatusCondition(tn.Status.Conditions, v1alpha1.ConditionReady)
}

func TestCombinedTenantAgentWebhookLifecycleWithRecoveryAndTheFinalizerBoundary(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	ctx := context.Background()

	// One manager runs the Tenant controller, the Agent controller and the webhook server.
	s.startWebhookManager(t)
	id := s.unique("lc")
	s.installBudgetWebhook(t, c, id)

	// Phase 1: a Tenant whose quota is quantity-shaped (the CRD accepts it) but refused when the
	// ResourceQuota is written. The Tenant controller must report the failure and leave the quota absent.
	name := s.unique("lc-tenant")
	tn := s.tenantFixtureFrom(t, c, quotaTenantObj(name, "-4", "8Gi", 10))
	eventually(t, "the Tenant to report a failed reconcile", func() bool {
		rc := tenantReadyCondition(s.getTenant(t, c, name))
		return rc != nil && rc.Status == metav1.ConditionFalse && rc.Reason == controller.ReasonReconcileError
	})
	failed := s.getTenant(t, c, name)
	if msg := tenantReadyCondition(failed).Message; !strings.Contains(msg, "ResourceQuota") {
		t.Errorf("the failure must name the refused write: %q", msg)
	}
	if failed.Status.ObservedGeneration != 0 {
		t.Errorf("observedGeneration = %d for a spec that was never applied, want 0", failed.Status.ObservedGeneration)
	}
	ns := mustNamespace(t, c, name)
	if ns.Labels[controller.LabelTenant] != name || ns.Labels[controller.LabelTenantUID] != string(tn.UID) {
		t.Errorf("the namespace is not marked for the Tenant: %v", ns.Labels)
	}
	if _, err := getQuota(c, name); !apierrors.IsNotFound(err) {
		t.Fatalf("the refused ResourceQuota must be absent, got %v", err)
	}

	// Phase 2: a valid spec update; the same controller recovers and completes the owned set.
	s.patchTenantSpec(t, name, `{"spec":{"quota":{"cpu":"4"}}}`)
	eventually(t, "the Tenant to recover to Ready", func() bool {
		got := s.getTenant(t, c, name)
		rc := tenantReadyCondition(got)
		return rc != nil && rc.Status == metav1.ConditionTrue && got.Status.ObservedGeneration == got.Generation
	})
	requireHard(t, mustQuota(t, c, name), "4", "8Gi", 10)
	mustLimitRange(t, c, name)
	mustNetworkPolicy(t, c, name)
	mustRole(t, c, name)
	mustRoleBinding(t, c, name)
	if got := s.getTenant(t, c, name); len(got.Finalizers) != 1 || got.Finalizers[0] != controller.Finalizer {
		t.Errorf("finalizers = %v, want the cleanup finalizer", got.Finalizers)
	}

	// Phase 3: the Agent goes through the real webhook. The namespace the Tenant controller marked is
	// what lets the webhook and the Agent controller find the Tenant.
	s.waitForWebhookActive(t, name, id)
	agentName := s.unique("lc-agent")
	if r := s.createAgent(t, name, webhookAgent(agentName, id, 100001, 10)); r.Code != http.StatusUnprocessableEntity {
		t.Fatalf("an Agent over the Tenant's budget must be denied through the API, got %d: %s", r.Code, r.Body)
	}
	created := requireCreated(t, s.createAgent(t, name, webhookAgent(agentName, id, 5000, 10)))
	if v, _ := dig(created, "metadata", "uid"); v == nil {
		t.Fatal("the created Agent has no uid")
	}
	a := s.getAgent(t, c, name, agentName)
	t.Cleanup(func() { fixtureTeardown(t, c, name, agentName) })
	eventually(t, "the Agent to be Reconciled for its current generation", func() bool {
		got := s.getAgent(t, c, name, agentName)
		rc := meta.FindStatusCondition(got.Status.Conditions, v1alpha1.ConditionReconciled)
		return rc != nil && rc.Status == metav1.ConditionTrue && got.Status.ObservedGeneration == got.Generation
	})
	requireAgentOwned(t, mustSA(t, c, name, agentName), tn, a)
	requireAgentOwned(t, mustDeployment(t, c, name, agentName), tn, a)
	requireAgentOwned(t, mustService(t, c, name, agentName), tn, a)
	// No Deployment controller runs here, so the Agent is Reconciled but not Ready.
	requireAgentState(t, s.getAgent(t, c, name, agentName), metav1.ConditionTrue, metav1.ConditionFalse, controller.ReasonReconciled, controller.ReasonRolloutInProgress)
	// The Tenant is still Ready for its own current generation.
	tnNow := s.getTenant(t, c, name)
	if rc := tenantReadyCondition(tnNow); rc == nil || rc.Status != metav1.ConditionTrue || tnNow.Status.ObservedGeneration != tnNow.Generation {
		t.Errorf("the Tenant is not Ready for its current generation after the Agent appeared: %+v", tnNow.Status)
	}

	// Phase 4: the webhook reads the Tenant's CURRENT budget. Lowering it (a Tenant update is not
	// validated) leaves the existing Agent alone, and the next Agent create is judged against the new limit.
	s.patchTenantSpec(t, name, `{"spec":{"budget":{"tokensPerDay":1000,"requestsPerMinute":5}}}`)
	eventually(t, "the Tenant to be Ready for the budget update", func() bool {
		got := s.getTenant(t, c, name)
		rc := tenantReadyCondition(got)
		return rc != nil && rc.Status == metav1.ConditionTrue && got.Status.ObservedGeneration == got.Generation
	})
	if got := s.getAgent(t, c, name, agentName); got.Spec.Budget.TokensPerDay != 5000 {
		t.Errorf("the existing Agent was rewritten when its Tenant's budget was lowered: %+v", got.Spec.Budget)
	}
	if r := s.createAgent(t, name, webhookAgent(s.unique("lc-agent"), id, 5000, 5)); r.Code != http.StatusUnprocessableEntity {
		t.Fatalf("a new Agent above the lowered budget must be denied, got %d: %s", r.Code, r.Body)
	} else {
		requireRejected(t, r, "spec.budget.tokensPerDay")
	}
	second := s.unique("lc-agent")
	requireCreated(t, s.createAgent(t, name, webhookAgent(second, id, 1000, 5)))
	t.Cleanup(func() { fixtureTeardown(t, c, name, second) })
	eventually(t, "the second Agent to be Reconciled", func() bool { return s.agentReconciled(t, c, name, second) })

	// Phase 5: the finalizer boundary. Deleting the Tenant makes the Tenant controller delete its
	// namespace; the Tenant must stay while the namespace exists.
	s.delete(t, tenantsPath+"/"+name)
	eventually(t, "the namespace to start terminating", func() bool {
		n, err := getNamespace(c, name)
		return err == nil && !n.DeletionTimestamp.IsZero()
	})
	time.Sleep(2 * time.Second) // give a wrongly eager controller the chance to release the Tenant
	held := s.getTenant(t, c, name)
	if held.DeletionTimestamp.IsZero() || len(held.Finalizers) != 1 {
		t.Fatalf("the Tenant must be held by its finalizer while its namespace exists: deletionTimestamp=%v finalizers=%v", held.DeletionTimestamp, held.Finalizers)
	}
	// The Agent controller stops reconciling into the dying namespace.
	eventually(t, "the Agent to stop being Reconciled", func() bool {
		rc := meta.FindStatusCondition(s.getAgent(t, c, name, agentName).Status.Conditions, v1alpha1.ConditionReconciled)
		return rc != nil && rc.Status == metav1.ConditionFalse && (rc.Reason == controller.ReasonTenantTerminating || rc.Reason == controller.ReasonNamespaceTerminating)
	})
	// Stand-in: envtest runs no namespace controller. Once the namespace is NotFound the Tenant is released.
	s.standInForNamespaceController(t, name)
	if _, err := getNamespace(c, name); !apierrors.IsNotFound(err) {
		t.Fatalf("after the stand-in finalize the namespace must be NotFound, got %v", err)
	}
	eventually(t, "the Tenant to be released and gone", func() bool {
		var gone v1alpha1.Tenant
		return apierrors.IsNotFound(c.Get(ctx, types.NamespacedName{Name: name}, &gone))
	})
}
