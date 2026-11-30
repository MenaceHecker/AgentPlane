package apitest

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

// Agent controller tests (P1-T3). Like the Tenant tests they call Reconcile directly against the
// disposable API server and, in the manager tests, go through the real watches.
//
// envtest has no Deployment or ReplicaSet controller, no garbage collector and no kubelet: nothing
// here claims a Pod ran, a rollout completed or a child was garbage collected.

// tenantNS creates a Tenant, lets the Tenant controller build its namespace (quota, LimitRange and
// the rest), and returns the Tenant. Its namespace has the Tenant's name.
func (s *testSuite) tenantNS(t *testing.T, c client.Client) *v1alpha1.Tenant {
	t.Helper()
	name := s.unique("at")
	s.tenantFixture(t, c, name)
	mustReconcile(t, &controller.TenantReconciler{Client: c}, name)
	return s.getTenant(t, c, name)
}

func agentReq(ns, name string) ctrl.Request {
	return ctrl.Request{NamespacedName: types.NamespacedName{Namespace: ns, Name: name}}
}

// agentFixture creates an Agent through the raw API (so omitted fields stay omitted) and returns it.
func (s *testSuite) agentFixture(t *testing.T, c client.Client, ns string, obj map[string]any) *v1alpha1.Agent {
	t.Helper()
	name := obj["metadata"].(map[string]any)["name"].(string)
	requireCreated(t, s.createAgent(t, ns, obj))
	return s.getAgent(t, c, ns, name)
}

func (s *testSuite) getAgent(t *testing.T, c client.Client, ns, name string) *v1alpha1.Agent {
	t.Helper()
	var a v1alpha1.Agent
	if err := c.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: name}, &a); err != nil {
		t.Fatalf("getting Agent %s/%s: %v", ns, name, err)
	}
	return &a
}

func placement(t *testing.T, r *controller.AgentReconciler, a *v1alpha1.Agent) controller.Placement {
	t.Helper()
	p, err := r.Placement(context.Background(), a)
	if err != nil {
		t.Fatalf("Placement: %v", err)
	}
	return p
}

func TestAgentPlacementIsAllowedOnlyInAnExactLiveTenantNamespace(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	r := &controller.AgentReconciler{Client: c}

	t.Run("an owned Tenant namespace", func(t *testing.T) {
		defer guard(t)
		tn := s.tenantNS(t, c)
		a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
		p := placement(t, r, a)
		if !p.OK() || p.Tenant == nil || p.Tenant.UID != tn.UID {
			t.Errorf("placement = %+v, want allowed with the Tenant", p)
		}
	})

	t.Run("a namespace that is not a Tenant namespace", func(t *testing.T) {
		defer guard(t)
		a := s.agentFixture(t, c, "default", validAgent(s.unique("agent")))
		if p := placement(t, r, a); p.Reason != controller.ReasonNamespaceNotManaged {
			t.Errorf("reason = %q (%s)", p.Reason, p.Message)
		}
	})

	t.Run("a namespace labelled for a Tenant that does not exist", func(t *testing.T) {
		defer guard(t)
		ns := s.unique("at-orphan")
		foreignNamespace(t, c, ns, map[string]string{controller.LabelTenant: ns, controller.LabelTenantUID: "11111111-1111-1111-1111-111111111111"})
		a := s.agentFixture(t, c, ns, validAgent(s.unique("agent")))
		if p := placement(t, r, a); p.Reason != controller.ReasonTenantNotFound {
			t.Errorf("reason = %q (%s)", p.Reason, p.Message)
		}
	})

	t.Run("a terminating namespace", func(t *testing.T) {
		defer guard(t)
		tn := s.tenantNS(t, c)
		a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
		s.delete(t, "/api/v1/namespaces/"+tn.Name)
		if p := placement(t, r, a); p.Reason != controller.ReasonNamespaceTerminating {
			t.Errorf("reason = %q (%s)", p.Reason, p.Message)
		}
	})

	t.Run("a Tenant that is being deleted", func(t *testing.T) {
		defer guard(t)
		tn := s.tenantNS(t, c)
		a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
		s.delete(t, tenantsPath+"/"+tn.Name) // the finalizer keeps it Terminating
		if p := placement(t, r, a); p.Reason != controller.ReasonTenantTerminating {
			t.Errorf("reason = %q (%s)", p.Reason, p.Message)
		}
	})

	label := func(t *testing.T, ns, patch string) {
		t.Helper()
		p := s.do(t, http.MethodPatch, "/api/v1/namespaces/"+ns, "application/merge-patch+json", "application/json", []byte(patch))
		if p.Code != http.StatusOK {
			t.Fatalf("patching namespace: %d %s", p.Code, p.Body)
		}
	}
	conflicts := []struct{ what, patch, want string }{
		{"the uid label removed", `{"metadata":{"labels":{"` + controller.LabelTenantUID + `":null}}}`, controller.ReasonOwnershipConflict},
		{"another uid", `{"metadata":{"labels":{"` + controller.LabelTenantUID + `":"22222222-2222-2222-2222-222222222222"}}}`, controller.ReasonOwnershipConflict},
		{"an empty uid", `{"metadata":{"labels":{"` + controller.LabelTenantUID + `":""}}}`, controller.ReasonOwnershipConflict},
		{"a Tenant name that does not exist", `{"metadata":{"labels":{"` + controller.LabelTenant + `":"no-such-tenant-name"}}}`, controller.ReasonTenantNotFound},
		{"the tenant label removed", `{"metadata":{"labels":{"` + controller.LabelTenant + `":null}}}`, controller.ReasonNamespaceNotManaged},
	}
	for _, cs := range conflicts {
		t.Run("conflict: "+cs.what, func(t *testing.T) {
			defer guard(t)
			tn := s.tenantNS(t, c)
			a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
			label(t, tn.Name, cs.patch)
			if p := placement(t, r, a); p.Reason != cs.want {
				t.Errorf("reason = %q (%s), want %q", p.Reason, p.Message, cs.want)
			}
		})
	}
}

// The ownership decision must come from the uncached Reader: a Client whose reads of Namespaces and
// Tenants fail proves nothing is read through it, and a failing Reader proves the read is not skipped.
func TestAgentPlacementReadsNamespaceAndTenantOnlyThroughTheUncachedReader(t *testing.T) {
	defer guard(t)
	s := need(t)
	base := s.typedClient(t)
	tn := s.tenantNS(t, base)
	a := s.agentFixture(t, base, tn.Name, validAgent(s.unique("agent")))
	boom := errors.New("the cached client must not be used for ownership")
	failing := func(c client.WithWatch) client.WithWatch {
		return interceptor.NewClient(c, interceptor.Funcs{Get: func(ctx context.Context, w client.WithWatch, k client.ObjectKey, o client.Object, opts ...client.GetOption) error {
			switch o.(type) {
			case *corev1.Namespace, *v1alpha1.Tenant:
				return boom
			}
			return w.Get(ctx, k, o, opts...)
		}})
	}
	r := &controller.AgentReconciler{Client: failing(base), Reader: base}
	if p := placement(t, r, a); !p.OK() {
		t.Fatalf("with a working Reader the placement must not touch Client: %+v", p)
	}
	r = &controller.AgentReconciler{Client: base, Reader: failing(base)}
	if _, err := r.Placement(context.Background(), a); !errors.Is(err, boom) {
		t.Fatalf("a failing Reader must surface as an error, not as an answer: %v", err)
	}
}

func TestAgentUnknownAgentIsIgnoredQuietly(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	r := &controller.AgentReconciler{Client: c}
	if res, err := r.Reconcile(context.Background(), agentReq("default", "does-not-exist")); err != nil || res.RequeueAfter != 0 {
		t.Errorf("an unknown Agent must be ignored quietly: %+v, %v", res, err)
	}
}

// Registration: with the manager running, an Agent is handed to the Agent controller. The reconcile
// counter for controller="agent" is the observable signal (an Agent in a plain namespace changes nothing
// else: no namespace, no children, no Lease).
func TestManagerRegistersTheAgentController(t *testing.T) {
	defer guard(t)
	s := need(t)
	opts := testManagerOptions(t)
	s.startManager(t, opts)
	waitForStatus(t, opts.HealthAddr, "/readyz", http.StatusOK)
	name := s.unique("agent-metric")
	requireCreated(t, s.createAgent(t, "default", validAgent(name)))
	deadline := time.Now().Add(30 * time.Second)
	for {
		resp, err := http.Get("http://" + opts.MetricsAddr + "/metrics")
		if err == nil {
			buf := new(strings.Builder)
			b := make([]byte, 4096)
			for {
				n, rerr := resp.Body.Read(b)
				buf.Write(b[:n])
				if rerr != nil {
					break
				}
			}
			_ = resp.Body.Close()
			if strings.Contains(buf.String(), `controller_runtime_reconcile_total{controller="agent"`) {
				return
			}
		}
		if time.Now().After(deadline) {
			t.Fatal("no reconcile of controller=\"agent\" was counted within 30s")
		}
		time.Sleep(200 * time.Millisecond)
	}
}
