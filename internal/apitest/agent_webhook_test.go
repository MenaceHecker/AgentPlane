package apitest

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"net"
	"net/http"
	"strconv"
	"strings"
	"testing"
	"time"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
	"github.com/MenaceHecker/AgentPlane/internal/manager"
	"github.com/MenaceHecker/AgentPlane/internal/webhook"
)

// Agent budget webhook admission (P1-T4), against the disposable API server with envtest's local
// serving certificate and a ValidatingWebhookConfiguration these tests create and remove themselves.
//
// What this shows: real API admission through the webhook, the disposable API server calling the manager's
// webhook over TLS on loopback. What it does not show: a deployed webhook, certificate rotation, Service
// reachability or availability in a live cluster, and nothing here is atomic across objects.
//
// The configuration is scoped by an objectSelector to Agents carrying this label, so no other test's
// Agents are ever sent to it, even when a test deliberately leaves the webhook unreachable.

const webhookTestLabel = "apitest.agentplane.io/budget-webhook"

func (s *testSuite) webhookManagerOptions(t *testing.T) manager.Options {
	t.Helper()
	o := testManagerOptions(t)
	o.WebhookAddr = net.JoinHostPort(s.webhook.host, strconv.Itoa(s.webhook.port))
	o.WebhookCertDir = s.webhook.certDir
	return o
}

// startWebhookManager runs a manager that serves the webhook and waits until it answers TLS.
func (s *testSuite) startWebhookManager(t *testing.T) (stop func() error) {
	t.Helper()
	return s.startWebhookManagerCfg(t, s.cfg)
}

func (s *testSuite) startWebhookManagerCfg(t *testing.T, cfg *rest.Config, beforeStop ...func()) (stop func() error) {
	t.Helper()
	opts := s.webhookManagerOptions(t)
	stop = s.startManagerCfg(t, cfg, opts, beforeStop...)
	waitForStatus(t, opts.HealthAddr, "/readyz", http.StatusOK)
	eventually(t, "the webhook server to accept TLS", func() bool {
		c, err := tls.Dial("tcp", opts.WebhookAddr, &tls.Config{RootCAs: s.webhookPool(t), ServerName: s.webhook.host})
		if err != nil {
			return false
		}
		_ = c.Close()
		return true
	})
	return stop
}

func (s *testSuite) webhookPool(t *testing.T) *x509.CertPool {
	t.Helper()
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(s.webhook.ca) {
		t.Fatal("envtest's webhook CA is not valid PEM")
	}
	return pool
}

// installBudgetWebhook registers the validating webhook configuration for Agents labelled with id and
// removes it when the test ends.
func (s *testSuite) installBudgetWebhook(t *testing.T, c client.Client, id string) {
	t.Helper()
	url := "https://" + net.JoinHostPort(s.webhook.host, strconv.Itoa(s.webhook.port)) + webhook.AgentPath
	cfg := webhook.AgentValidatingWebhookConfiguration(s.unique("agent-budget"),
		admissionregistrationv1.WebhookClientConfig{URL: &url, CABundle: s.webhook.ca},
		&metav1.LabelSelector{MatchLabels: map[string]string{webhookTestLabel: id}})
	if err := c.Create(context.Background(), cfg); err != nil {
		t.Fatalf("creating the webhook configuration: %v", err)
	}
	t.Cleanup(func() { _ = c.Delete(context.Background(), cfg) })
}

func webhookAgent(name, id string, tokens, rpm int) map[string]any {
	a := with(validAgent(name), map[string]any{"tokensPerDay": tokens, "requestsPerMinute": rpm}, "spec", "budget")
	return with(a, map[string]any{webhookTestLabel: id}, "metadata", "labels")
}

// waitForWebhookActive proves the API server is sending labelled Agents to the webhook: a probe Agent
// that is over any budget must be denied.
func (s *testSuite) waitForWebhookActive(t *testing.T, ns, id string) {
	t.Helper()
	eventually(t, "the API server to start calling the webhook", func() bool {
		r := s.createAgent(t, ns, webhookAgent(s.unique("probe"), id, 1<<40, 1<<20))
		if r.Code == http.StatusCreated {
			return false // not active yet; the probe Agent is removed by its cleanup
		}
		return r.Code == http.StatusUnprocessableEntity
	})
}

// activateBudgetWebhook starts the watched manager that serves the webhook, installs the configuration for a
// fresh id and waits until the API server is calling it. Every Tenant fixture must already have been prepared
// by direct reconciliation: from here on the manager's own Tenant controller reconciles every Tenant, and a
// second writer on the same fixture races it (see fixture_ordering_test.go).
func (s *testSuite) activateBudgetWebhook(t *testing.T, c client.Client, tn *v1alpha1.Tenant) (id string) {
	t.Helper()
	return s.activateBudgetWebhookCfg(t, s.cfg, c, tn)
}

// activateBudgetWebhookCfg is activateBudgetWebhook with the manager running over an explicit rest.Config (a
// test may wrap its transport to observe or briefly hold the manager's writes).
func (s *testSuite) activateBudgetWebhookCfg(t *testing.T, cfg *rest.Config, c client.Client, tn *v1alpha1.Tenant, beforeStop ...func()) (id string) {
	t.Helper()
	id = s.unique("wh")
	s.startWebhookManagerCfg(t, cfg, beforeStop...)
	s.installBudgetWebhook(t, c, id)
	s.waitForWebhookActive(t, tn.Name, id)
	return id
}

// webhookEnv is a Tenant namespace (budget tokens 100000, requests 60 per minute, from validTenant) with the
// webhook live for Agents carrying the returned id.
func (s *testSuite) webhookEnv(t *testing.T, c client.Client) (tn *v1alpha1.Tenant, id string) {
	t.Helper()
	tn = s.tenantNS(t, c)
	return tn, s.activateBudgetWebhook(t, c, tn)
}

func causeFields(t *testing.T, r response) []string {
	t.Helper()
	st := status(t, r)
	var out []string
	if st.Details != nil {
		for _, c := range st.Details.Causes {
			out = append(out, c.Field)
		}
	}
	return out
}

func TestWebhookAdmitsAgentsWithinTheTenantBudgetIncludingEqualityAndZero(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn, id := s.webhookEnv(t, c)
	for _, cs := range []struct {
		name        string
		tokens, rpm int
	}{{"below", 5000, 10}, {"equal to the Tenant", 100000, 60}, {"zero", 0, 0}, {"tokens equal, requests zero", 100000, 0}} {
		t.Run(cs.name, func(t *testing.T) {
			defer guard(t)
			obj := webhookAgent(s.unique("agent"), id, cs.tokens, cs.rpm)
			created := requireCreated(t, s.createAgent(t, tn.Name, obj))
			if v, _ := dig(created, "spec", "budget", "tokensPerDay"); toString(v) != strconv.Itoa(cs.tokens) {
				t.Errorf("stored tokensPerDay = %v, want %d", v, cs.tokens)
			}
			// The webhook mutates nothing: no replicas default, no added field.
			if _, ok := dig(created, "spec", "replicas"); ok {
				t.Error("a default was written into the Agent")
			}
		})
	}
}

func TestWebhookDeniesEachOverBudgetDimensionWithAFieldSpecificCause(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn, id := s.webhookEnv(t, c)
	cases := []struct {
		name        string
		tokens, rpm int
		want        []string
	}{
		{"tokens over by one", 100001, 10, []string{"spec.budget.tokensPerDay"}},
		{"requests over by one", 5000, 61, []string{"spec.budget.requestsPerMinute"}},
		{"both over", 200000, 120, []string{"spec.budget.tokensPerDay", "spec.budget.requestsPerMinute"}},
		{"tokens far above int32", 5_000_000_000, 10, []string{"spec.budget.tokensPerDay"}},
	}
	for _, cs := range cases {
		t.Run(cs.name, func(t *testing.T) {
			defer guard(t)
			name := s.unique("agent")
			r := s.createAgent(t, tn.Name, webhookAgent(name, id, cs.tokens, cs.rpm))
			if r.Code != http.StatusUnprocessableEntity {
				t.Fatalf("want 422, got %d: %s", r.Code, r.Body)
			}
			requireRejected(t, r, cs.want...)
			if len(causeFields(t, r)) != len(cs.want) {
				t.Errorf("causes = %v, want exactly %v", causeFields(t, r), cs.want)
			}
			msg := status(t, r).Message
			if !strings.Contains(msg, name) || !strings.Contains(msg, tn.Name) || !strings.Contains(msg, "100000") && !strings.Contains(msg, "(60)") {
				t.Errorf("the message must name the Agent, the Tenant and its limit: %q", msg)
			}
			if r := s.get(t, agentsPath(tn.Name)+"/"+name); r.Code != http.StatusNotFound {
				t.Errorf("the denied Agent exists (%d)", r.Code)
			}
		})
	}
}

func TestWebhookValidatesUpdatesAndPatchesAgainstTheCurrentTenant(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn, id := s.webhookEnv(t, c)
	name := s.unique("agent")
	requireCreated(t, s.createAgent(t, tn.Name, webhookAgent(name, id, 5000, 10)))
	path := agentsPath(tn.Name) + "/" + name

	// A full update that goes over is denied; one that is equal is admitted.
	over := decode(t, s.get(t, path).Body)
	over = with(over, 100001, "spec", "budget", "tokensPerDay")
	if r := s.put(t, path, over); r.Code != http.StatusUnprocessableEntity {
		t.Fatalf("an update over the Tenant's tokens must be denied, got %d: %s", r.Code, r.Body)
	} else {
		requireRejected(t, r, "spec.budget.tokensPerDay")
	}
	equal := with(decode(t, s.get(t, path).Body), 100000, "spec", "budget", "tokensPerDay")
	if r := s.put(t, path, equal); r.Code != http.StatusOK {
		t.Fatalf("an update equal to the Tenant's tokens must be admitted, got %d: %s", r.Code, r.Body)
	}
	// A merge patch is validated on the merged result.
	p := s.do(t, http.MethodPatch, path, "application/merge-patch+json", "application/json", []byte(`{"spec":{"budget":{"requestsPerMinute":61}}}`))
	if p.Code != http.StatusUnprocessableEntity {
		t.Fatalf("a patch over the Tenant's requests must be denied, got %d: %s", p.Code, p.Body)
	}
	requireRejected(t, p, "spec.budget.requestsPerMinute")
	// An unrelated change to an Agent that stays within budget is admitted.
	ok := s.do(t, http.MethodPatch, path, "application/merge-patch+json", "application/json", []byte(`{"spec":{"replicas":2}}`))
	if ok.Code != http.StatusOK {
		t.Fatalf("an unrelated change within budget must be admitted, got %d: %s", ok.Code, ok.Body)
	}
	// The status subresource is not sent to the webhook (the Agent controller writes it).
	st := s.do(t, http.MethodPatch, path+"/status", "application/merge-patch+json", "application/json", []byte(`{"status":{"observedGeneration":1}}`))
	if st.Code != http.StatusOK {
		t.Fatalf("a status write must not depend on the webhook, got %d: %s", st.Code, st.Body)
	}
}

func TestWebhookDeniesWhenTheNamespaceIsNotAProvedTenantNamespaceEvenForAZeroBudget(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	// Every Tenant fixture is prepared by direct reconciliation BEFORE the watched manager starts, so the
	// manager and the test are never two writers on the same fixture. The terminating Tenant carries a
	// test-owned hold so its uid and deletionTimestamp stay observable while the real manager processes it.
	// setupNamespaceProofEnv prepares every Tenant fixture by direct reconciliation BEFORE the watched manager
	// starts, so the manager and the test are never two writers on the same fixture. The terminating Tenant
	// carries a test-owned hold, and the manager's DELETE of its namespace is held at the transport: once that
	// namespace is Terminating the API server's own lifecycle admission refuses the request before the webhook
	// is consulted (a different 403), so the manager is kept observably mid-deletion with the namespace active.
	env := s.setupNamespaceProofEnv(t, c, c, newOrderingTap())
	fx, tn, id := env.fx, env.fx.primary, env.id

	deny := func(t *testing.T, ns, reason string) {
		t.Helper()
		r := s.createAgent(t, ns, webhookAgent(s.unique("agent"), id, 0, 0)) // zero passes the inequality, so only ownership can deny
		if r.Code != http.StatusForbidden || !strings.Contains(string(r.Body), reason) {
			t.Fatalf("want 403 naming %s, got %d: %s", reason, r.Code, r.Body)
		}
	}
	t.Run("a namespace that is not a Tenant namespace", func(t *testing.T) {
		defer guard(t)
		deny(t, "default", controller.ReasonNamespaceNotManaged)
	})
	t.Run("a namespace labelled for a Tenant that does not exist", func(t *testing.T) {
		defer guard(t)
		ns := s.unique("wh-orphan")
		foreignNamespace(t, c, ns, map[string]string{controller.LabelTenant: ns, controller.LabelTenantUID: "11111111-1111-1111-1111-111111111111"})
		deny(t, ns, controller.ReasonTenantNotFound)
	})
	t.Run("a namespace carrying another uid", func(t *testing.T) {
		defer guard(t)
		deny(t, fx.foreignUID.Name, controller.ReasonOwnershipConflict)
	})
	t.Run("a Tenant that is being deleted", func(t *testing.T) {
		defer guard(t)
		if err := terminatingTenantHeld(c, fx.terminating.Name, fx.terminating.UID); err != nil {
			t.Fatalf("the terminating Tenant is not in the state this case needs: %v", err)
		}
		deny(t, fx.terminating.Name, controller.ReasonTenantTerminating)
	})
	// The request cannot name a Tenant: whatever the Agent says about itself, the namespace decides.
	t.Run("an Agent that claims another Tenant in its own fields", func(t *testing.T) {
		defer guard(t)
		obj := with(webhookAgent(s.unique("agent"), id, 100001, 10), map[string]any{controller.LabelTenant: "someone-with-a-bigger-budget", controller.LabelTenantUID: "x", webhookTestLabel: id}, "metadata", "labels")
		r := s.createAgent(t, tn.Name, obj)
		if r.Code != http.StatusUnprocessableEntity {
			t.Fatalf("labels on the Agent must not select the Tenant; want the real Tenant's limit applied, got %d: %s", r.Code, r.Body)
		}
	})
}

func TestWebhookNeverBlocksDeletionAndTheCleanupOfATerminatingAgent(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn, id := s.webhookEnv(t, c)

	// An Agent with a finalizer, created within budget.
	name := s.unique("agent")
	obj := webhookAgent(name, id, 5000, 10)
	obj["metadata"].(map[string]any)["finalizers"] = []any{"test.agentplane.io/hold"}
	requireCreated(t, s.createAgent(t, tn.Name, obj))
	path := agentsPath(tn.Name) + "/" + name

	// The namespace stops being a proved Tenant namespace (a lookup would now deny).
	p := s.do(t, http.MethodPatch, "/api/v1/namespaces/"+tn.Name, "application/merge-patch+json", "application/json", []byte(`{"metadata":{"labels":{"`+controller.LabelTenantUID+`":null}}}`))
	if p.Code != http.StatusOK {
		t.Fatalf("patching: %d %s", p.Code, p.Body)
	}
	if r := s.createAgent(t, tn.Name, webhookAgent(s.unique("agent"), id, 0, 0)); r.Code != http.StatusForbidden {
		t.Fatalf("with ownership broken a create must be denied, got %d", r.Code)
	}
	// DELETE is not routed to the webhook; the Agent is terminating, held by its finalizer.
	s.delete(t, path)
	if r := s.get(t, path); r.Code != http.StatusOK {
		t.Fatalf("the Agent should still exist (terminating), got %d", r.Code)
	}
	// Removing the finalizer is an UPDATE of a terminating Agent: the validator lets it through.
	rm := s.do(t, http.MethodPatch, path, "application/merge-patch+json", "application/json", []byte(`{"metadata":{"finalizers":null}}`))
	if rm.Code != http.StatusOK {
		t.Fatalf("cleanup of a terminating Agent must not be blocked, got %d: %s", rm.Code, rm.Body)
	}
	if r := s.get(t, path); r.Code != http.StatusNotFound {
		t.Errorf("the Agent should be gone, got %d", r.Code)
	}
}

func TestLoweringATenantBudgetDoesNotTouchExistingAgentsButTheirNextUpdateIsChecked(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn, id := s.webhookEnv(t, c)
	name := s.unique("agent")
	requireCreated(t, s.createAgent(t, tn.Name, webhookAgent(name, id, 50000, 30)))
	path := agentsPath(tn.Name) + "/" + name

	// Tenant UPDATE is not validated against existing Agents (owner-approved limitation).
	s.patchTenantSpec(t, tn.Name, `{"spec":{"budget":{"tokensPerDay":1000,"requestsPerMinute":5}}}`)
	got := decode(t, s.get(t, path).Body)
	if v, _ := dig(got, "spec", "budget", "tokensPerDay"); toString(v) != "50000" {
		t.Errorf("the existing Agent was rewritten when its Tenant's budget was lowered: %v", v)
	}
	// A later update of that Agent is checked against the new, lower limit.
	r := s.do(t, http.MethodPatch, path, "application/merge-patch+json", "application/json", []byte(`{"spec":{"replicas":3}}`))
	if r.Code != http.StatusUnprocessableEntity {
		t.Fatalf("an update that leaves the Agent over the lowered budget must be denied, got %d: %s", r.Code, r.Body)
	}
	requireRejected(t, r, "spec.budget.tokensPerDay", "spec.budget.requestsPerMinute")
	fix := s.do(t, http.MethodPatch, path, "application/merge-patch+json", "application/json", []byte(`{"spec":{"replicas":3,"budget":{"tokensPerDay":1000,"requestsPerMinute":5}}}`))
	if fix.Code != http.StatusOK {
		t.Fatalf("bringing the Agent within the new budget must be admitted, got %d: %s", fix.Code, fix.Body)
	}
}

func TestWebhookOutageFailsClosedWithinABoundAndDeletionStillWorks(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	id := s.unique("wh")
	stop := s.startWebhookManager(t)
	s.installBudgetWebhook(t, c, id)
	s.waitForWebhookActive(t, tn.Name, id)
	name := s.unique("agent")
	requireCreated(t, s.createAgent(t, tn.Name, webhookAgent(name, id, 5000, 10)))

	if err := stop(); err != nil {
		t.Fatalf("stopping the webhook manager: %v", err)
	}
	addr := net.JoinHostPort(s.webhook.host, strconv.Itoa(s.webhook.port))
	if conn, err := net.DialTimeout("tcp", addr, time.Second); err == nil {
		_ = conn.Close()
		t.Fatalf("%s still accepts connections after the manager stopped", addr)
	}

	start := time.Now()
	r := s.createAgent(t, tn.Name, webhookAgent(s.unique("agent"), id, 0, 0)) // would pass if the webhook were ignored
	if r.Code == http.StatusCreated {
		t.Fatal("an Agent was admitted while the webhook was unreachable: the configuration must fail closed")
	}
	if !strings.Contains(string(r.Body), "webhook") {
		t.Errorf("the denial should say a webhook could not be called: %s", r.Body)
	}
	if time.Since(start) > 15*time.Second {
		t.Errorf("the denial took %v; it must stay within the configured timeout", time.Since(start))
	}
	path := agentsPath(tn.Name) + "/" + name
	if u := s.do(t, http.MethodPatch, path, "application/merge-patch+json", "application/json", []byte(`{"spec":{"replicas":2}}`)); u.Code == http.StatusOK {
		t.Error("an update was admitted while the webhook was unreachable")
	}
	// DELETE is never routed to the webhook, so cleanup works during an outage.
	s.delete(t, path)
	if g := s.get(t, path); g.Code != http.StatusNotFound {
		t.Errorf("the Agent could not be deleted during the outage (%d)", g.Code)
	}
	// Agents the configuration does not select are unaffected (the test scoping, not a policy).
	other := validAgent(s.unique("unlabelled"))
	requireCreated(t, s.createAgent(t, tn.Name, other))
}

func TestWebhookServesTLSSignedByTheLocalCAAndRefusesOldProtocolVersionsAndShutsDownCleanly(t *testing.T) {
	defer guard(t)
	s := need(t)
	stop := s.startWebhookManager(t)
	addr := net.JoinHostPort(s.webhook.host, strconv.Itoa(s.webhook.port))

	conn, err := tls.Dial("tcp", addr, &tls.Config{RootCAs: s.webhookPool(t), ServerName: s.webhook.host})
	if err != nil {
		t.Fatalf("the serving certificate does not verify against the local CA: %v", err)
	}
	if conn.ConnectionState().Version < tls.VersionTLS12 {
		t.Errorf("negotiated TLS version %x", conn.ConnectionState().Version)
	}
	_ = conn.Close()
	if c, err := tls.Dial("tcp", addr, &tls.Config{RootCAs: s.webhookPool(t), ServerName: s.webhook.host, MaxVersion: tls.VersionTLS11}); err == nil {
		_ = c.Close()
		t.Error("the webhook accepted TLS 1.1 or older")
	}
	if _, err := tls.Dial("tcp", addr, &tls.Config{ServerName: s.webhook.host}); err == nil {
		t.Error("the certificate verified without the local CA")
	}
	if err := stop(); err != nil {
		t.Fatalf("a stopped manager must return nil, got %v", err)
	}
	if c, err := net.DialTimeout("tcp", addr, time.Second); err == nil {
		_ = c.Close()
		t.Errorf("%s still accepts connections after shutdown", addr)
	}
}
