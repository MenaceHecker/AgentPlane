// Package webhook holds the AgentPlane admission webhooks.
//
// The Agent budget validator (P1-T4, FR-CTL-5 and FR-POL-2) rejects an Agent create or update whose
// budget exceeds the owning Tenant's, one dimension at a time. It identifies the Tenant only through
// the namespace: the namespace must carry the exact Tenant name and UID labels of a live Tenant, the
// same ownership gate the Agent controller applies (controller.ResolvePlacement), read through an
// uncached reader. Nothing in the request names a Tenant. Anything it cannot establish denies the
// request (fail closed).
//
// What this is not: it is not an atomic cross-object check (an Agent and a Tenant can be written at
// the same moment), it does not validate Tenant updates (lowering a Tenant's budget does not touch
// existing Agents), and it is not Gatekeeper. The CRD schema stays responsible for type, range and
// required-field checks; the validator changes nothing.
package webhook

import (
	"context"
	"fmt"
	"time"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/util/validation/field"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

// LookupTimeout bounds the Tenant lookup inside one admission request, well inside the webhook
// configuration's own timeout.
const LookupTimeout = 3 * time.Second

var agentGroupKind = schema.GroupKind{Group: v1alpha1.GroupVersion.Group, Kind: "Agent"}

// AgentBudgetValidator implements admission.Validator[*v1alpha1.Agent].
type AgentBudgetValidator struct {
	// Reader reads the namespace and the Tenant. It must be an uncached reader: a stale cache must not
	// be able to authorize an admission.
	Reader client.Reader
	// Timeout bounds the lookup of one request. Zero means LookupTimeout.
	Timeout time.Duration
}

var _ admission.Validator[*v1alpha1.Agent] = &AgentBudgetValidator{}

// ValidateCreate checks the new Agent.
func (v *AgentBudgetValidator) ValidateCreate(ctx context.Context, a *v1alpha1.Agent) (admission.Warnings, error) {
	return nil, v.validate(ctx, a)
}

// ValidateUpdate checks the updated Agent against the Tenant as it is now. An Agent that is already
// being deleted is let through, so removing its finalizers is never blocked by a missing Tenant or a
// failed lookup.
func (v *AgentBudgetValidator) ValidateUpdate(ctx context.Context, _, a *v1alpha1.Agent) (admission.Warnings, error) {
	if !a.DeletionTimestamp.IsZero() {
		return nil, nil
	}
	return nil, v.validate(ctx, a)
}

// ValidateDelete always allows: deleting an Agent must work even when the Tenant is gone.
func (v *AgentBudgetValidator) ValidateDelete(_ context.Context, _ *v1alpha1.Agent) (admission.Warnings, error) {
	return nil, nil
}

func (v *AgentBudgetValidator) validate(ctx context.Context, a *v1alpha1.Agent) error {
	timeout := v.Timeout
	if timeout <= 0 {
		timeout = LookupTimeout
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	if v.Reader == nil {
		return apierrors.NewInternalError(fmt.Errorf("the budget validator has no reader; refusing to admit"))
	}
	p, err := controller.ResolvePlacement(ctx, v.Reader, a.Namespace)
	if err != nil {
		// A lookup that fails is not an answer: deny rather than guess.
		return apierrors.NewInternalError(fmt.Errorf("cannot establish the owning Tenant of namespace %q, so Agent %q is not admitted: %w", a.Namespace, a.Name, err))
	}
	if !p.OK() {
		return apierrors.NewForbidden(schema.GroupResource{Group: agentGroupKind.Group, Resource: "agents"}, a.Name,
			fmt.Errorf("the Agent's namespace is not a proved Tenant namespace (%s): %s", p.Reason, p.Message))
	}
	return CheckBudget(a, p.Tenant)
}

// CheckBudget compares the two budget dimensions of an Agent with a Tenant's, independently. Equality
// and zero are valid; zero is a real limit, never "unlimited" (ADR-005 section 3). The returned error is
// an Invalid status whose causes name the offending fields, or nil.
func CheckBudget(a *v1alpha1.Agent, t *v1alpha1.Tenant) error {
	var errs field.ErrorList
	budget := field.NewPath("spec", "budget")
	if a.Spec.Budget.TokensPerDay > t.Spec.Budget.TokensPerDay {
		errs = append(errs, field.Invalid(budget.Child("tokensPerDay"), a.Spec.Budget.TokensPerDay,
			fmt.Sprintf("must not exceed Tenant %q tokensPerDay (%d)", t.Name, t.Spec.Budget.TokensPerDay)))
	}
	if a.Spec.Budget.RequestsPerMinute > t.Spec.Budget.RequestsPerMinute {
		errs = append(errs, field.Invalid(budget.Child("requestsPerMinute"), a.Spec.Budget.RequestsPerMinute,
			fmt.Sprintf("must not exceed Tenant %q requestsPerMinute (%d)", t.Name, t.Spec.Budget.RequestsPerMinute)))
	}
	if len(errs) == 0 {
		return nil
	}
	return apierrors.NewInvalid(agentGroupKind, a.Name, errs)
}
