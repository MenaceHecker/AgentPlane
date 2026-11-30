package webhook

import (
	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

const (
	// AgentPath is where the manager serves the Agent budget validator (controller-runtime's generated
	// path for this kind).
	AgentPath = "/validate-agentplane-io-v1alpha1-agent"
	// AgentWebhookName is the name of the single webhook inside the configuration.
	AgentWebhookName = "agent-budget.validation.agentplane.io"
	// TimeoutSeconds is the API server's own bound on one call, above the validator's lookup timeout.
	TimeoutSeconds = 5
)

// AgentValidatingWebhookConfiguration builds the ValidatingWebhookConfiguration for the Agent budget
// validator, so the configuration that tests install is the one a deployment would use. It sets the
// properties the contract needs and nothing a caller could weaken by accident:
//   - operations CREATE and UPDATE of agents (not agents/status, not DELETE), so deletion never depends
//     on the webhook;
//   - failurePolicy Fail: when the webhook is unreachable the API server denies the request;
//   - sideEffects None, admissionReviewVersions [v1], timeoutSeconds 5.
//
// The caller supplies how to reach the server (a URL and CA bundle in tests, a Service reference and
// injected CA in a deployment) and, for tests, an object selector that limits which Agents are sent to
// it. Building the object creates nothing: no serving certificate, Secret or Service exists in this
// repository, and the manager does not start a webhook server unless asked to.
func AgentValidatingWebhookConfiguration(name string, clientConfig admissionregistrationv1.WebhookClientConfig, objectSelector *metav1.LabelSelector) *admissionregistrationv1.ValidatingWebhookConfiguration {
	return &admissionregistrationv1.ValidatingWebhookConfiguration{
		ObjectMeta: metav1.ObjectMeta{Name: name},
		Webhooks: []admissionregistrationv1.ValidatingWebhook{{
			Name:         AgentWebhookName,
			ClientConfig: clientConfig,
			Rules: []admissionregistrationv1.RuleWithOperations{{
				Operations: []admissionregistrationv1.OperationType{admissionregistrationv1.Create, admissionregistrationv1.Update},
				Rule: admissionregistrationv1.Rule{
					APIGroups:   []string{v1alpha1.GroupVersion.Group},
					APIVersions: []string{v1alpha1.GroupVersion.Version},
					Resources:   []string{"agents"},
					Scope:       ptr.To(admissionregistrationv1.NamespacedScope),
				},
			}},
			FailurePolicy:           ptr.To(admissionregistrationv1.Fail),
			MatchPolicy:             ptr.To(admissionregistrationv1.Equivalent),
			SideEffects:             ptr.To(admissionregistrationv1.SideEffectClassNone),
			TimeoutSeconds:          ptr.To(int32(TimeoutSeconds)),
			AdmissionReviewVersions: []string{"v1"},
			ObjectSelector:          objectSelector,
		}},
	}
}
