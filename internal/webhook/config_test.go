package webhook

import (
	"testing"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func TestTheWebhookConfigurationFailsClosedAndIsBoundedAndSideEffectFree(t *testing.T) {
	url := "https://127.0.0.1:9443" + AgentPath
	cfg := AgentValidatingWebhookConfiguration("agent-budget", admissionregistrationv1.WebhookClientConfig{URL: &url, CABundle: []byte("ca")}, &metav1.LabelSelector{MatchLabels: map[string]string{"k": "v"}})
	if len(cfg.Webhooks) != 1 {
		t.Fatalf("want exactly one webhook, got %d", len(cfg.Webhooks))
	}
	w := cfg.Webhooks[0]
	if w.FailurePolicy == nil || *w.FailurePolicy != admissionregistrationv1.Fail {
		t.Errorf("failurePolicy = %v, want Fail", w.FailurePolicy)
	}
	if w.SideEffects == nil || *w.SideEffects != admissionregistrationv1.SideEffectClassNone {
		t.Errorf("sideEffects = %v, want None", w.SideEffects)
	}
	if w.TimeoutSeconds == nil || *w.TimeoutSeconds != 5 {
		t.Errorf("timeoutSeconds = %v, want 5", w.TimeoutSeconds)
	}
	if len(w.AdmissionReviewVersions) != 1 || w.AdmissionReviewVersions[0] != "v1" {
		t.Errorf("admissionReviewVersions = %v", w.AdmissionReviewVersions)
	}
	if len(w.Rules) != 1 {
		t.Fatalf("rules = %+v", w.Rules)
	}
	r := w.Rules[0]
	ops := map[admissionregistrationv1.OperationType]bool{}
	for _, o := range r.Operations {
		ops[o] = true
	}
	if len(ops) != 2 || !ops[admissionregistrationv1.Create] || !ops[admissionregistrationv1.Update] {
		t.Errorf("operations = %v, want exactly CREATE and UPDATE (never DELETE)", r.Operations)
	}
	if len(r.Resources) != 1 || r.Resources[0] != "agents" || len(r.APIGroups) != 1 || r.APIGroups[0] != "agentplane.io" || len(r.APIVersions) != 1 || r.APIVersions[0] != "v1alpha1" {
		t.Errorf("rule scope = %+v, want agents of agentplane.io/v1alpha1 only (not agents/status)", r.Rule)
	}
	if w.ClientConfig.URL == nil || *w.ClientConfig.URL != url || w.ObjectSelector == nil {
		t.Errorf("the caller's client config and selector must be kept: %+v", w)
	}
	if AgentPath != "/validate-agentplane-io-v1alpha1-agent" {
		t.Errorf("AgentPath = %q", AgentPath)
	}
}
