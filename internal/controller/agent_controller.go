package controller

import (
	"context"
	"fmt"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/events"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

// The Agent reconciler (P1-T3, ADR-009) builds a ServiceAccount, a Deployment and a Service for an
// Agent, but only inside a namespace it can prove belongs to a live Tenant:
//   - the namespace must carry the Tenant labels written by the Tenant controller (ADR-008) and they
//     must match a live Tenant of that name and UID;
//   - the Tenant and the namespace are read through the uncached reader, never the cache;
//   - on any doubt (missing or deleting Tenant, terminating or unmanaged namespace, label conflict) no
//     child is created or patched, and the Agent reports a stable reason.
// Children are owned by the Agent through a controller ownerReference (same namespace, so it is valid)
// and four labels; a same-name object without all of them is foreign and is never touched. There is no
// Agent finalizer: deletion relies on Kubernetes garbage collection.

const (
	// LabelAgent and LabelAgentUID mark every child with its Agent.
	LabelAgent    = "agentplane.io/agent"
	LabelAgentUID = "agentplane.io/agent-uid"

	// Reasons used in Agent conditions and events (the Tenant reasons in tenant_controller.go are shared).
	ReasonNamespaceNotManaged  = "NamespaceNotManaged"
	ReasonNamespaceTerminating = "NamespaceTerminating"
	ReasonTenantNotFound       = "TenantNotFound"
	ReasonTenantTerminating    = "TenantTerminating"
	ReasonInvalidResources     = "InvalidResources"
	ReasonScaledToZero         = "ScaledToZero"
	ReasonRolloutInProgress    = "RolloutInProgress"
	ReasonImmutableField       = "ImmutableFieldConflict"
)

// AgentReconciler reconciles Agents.
type AgentReconciler struct {
	// Client does the writes and cached reads of Agents.
	Client client.Client
	// Reader does every read that decides ownership or placement. It must not be cache-backed. If nil,
	// Client is used.
	Reader client.Reader
	// Recorder emits events on state changes. It may be nil.
	Recorder events.EventRecorder
}

// passState carries what a step learned during one pass (it is never shared between passes).
type passState struct {
	// deployment is the live Deployment after the Deployment step, for rollout status.
	deployment *appsv1.Deployment
}

func (r *AgentReconciler) reader() client.Reader {
	if r.Reader != nil {
		return r.Reader
	}
	return r.Client
}

// agentOutcome is the result of one Agent reconcile pass.
type agentOutcome struct {
	// reconciled: the current generation passed validation and every child matches.
	reconciled bool
	// ready: the Deployment reports every desired replica updated and available. Only meaningful when
	// reconciled.
	ready bool
	// reason and message describe the state: the failure when not reconciled, otherwise why Ready is
	// not (yet) true.
	reason  string
	message string
	err     error
	after   time.Duration
}

func agentFailed(reason string, err error) agentOutcome {
	return agentOutcome{reason: reason, message: err.Error(), err: err}
}

// Placement is the result of the ownership gate.
type Placement struct {
	Tenant *v1alpha1.Tenant
	// Reason and Message are empty when the Agent may be reconciled.
	Reason  string
	Message string
}

// OK reports whether children may be created.
func (p Placement) OK() bool { return p.Reason == "" }

// checkPlacement decides, from objects already read, whether an Agent may get children. ns is the
// Agent's namespace, tenant the Tenant it names (nil if it does not exist). It is pure so every case
// can be tested, including the ones the API server will not let a test create (an empty UID).
func checkPlacement(ns *corev1.Namespace, tenantName string, tenant *v1alpha1.Tenant) Placement {
	if ns == nil || tenantName == "" {
		return Placement{Reason: ReasonNamespaceNotManaged, Message: "the namespace is not a Tenant namespace (no " + LabelTenant + " label)"}
	}
	if !ns.DeletionTimestamp.IsZero() {
		return Placement{Reason: ReasonNamespaceTerminating, Message: fmt.Sprintf("namespace %q is terminating", ns.Name)}
	}
	if tenant == nil {
		return Placement{Reason: ReasonTenantNotFound, Message: fmt.Sprintf("the Tenant %q named by the namespace labels does not exist", tenantName)}
	}
	if tenant.UID == "" || ns.Name != tenant.Name || !IsOwnedBy(ns, tenant) {
		return Placement{Reason: ReasonOwnershipConflict, Message: fmt.Sprintf("namespace %q does not carry the exact %s and %s labels of Tenant %q", ns.Name, LabelTenant, LabelTenantUID, tenant.Name)}
	}
	if !tenant.DeletionTimestamp.IsZero() {
		return Placement{Reason: ReasonTenantTerminating, Message: fmt.Sprintf("Tenant %q is being deleted", tenant.Name)}
	}
	return Placement{Tenant: tenant}
}

// Placement reads the namespace and the Tenant through the uncached reader and applies checkPlacement.
// A read error other than NotFound is returned as an error: it is not an answer.
func (r *AgentReconciler) Placement(ctx context.Context, a *v1alpha1.Agent) (Placement, error) {
	return ResolvePlacement(ctx, r.reader(), a.Namespace)
}

// ResolvePlacement is the ownership gate as a function of a reader and a namespace, so the Agent
// validating webhook applies exactly the policy the controller does. The reader must not be
// cache-backed.
func ResolvePlacement(ctx context.Context, reader client.Reader, namespace string) (Placement, error) {
	var ns corev1.Namespace
	if err := reader.Get(ctx, types.NamespacedName{Name: namespace}, &ns); err != nil {
		if apierrors.IsNotFound(err) {
			return checkPlacement(nil, "", nil), nil
		}
		return Placement{}, fmt.Errorf("reading namespace %q: %w", namespace, err)
	}
	name := ns.Labels[LabelTenant]
	if name == "" {
		return checkPlacement(&ns, "", nil), nil
	}
	var t v1alpha1.Tenant
	if err := reader.Get(ctx, types.NamespacedName{Name: name}, &t); err != nil {
		if apierrors.IsNotFound(err) {
			return checkPlacement(&ns, name, nil), nil
		}
		return Placement{}, fmt.Errorf("reading Tenant %q: %w", name, err)
	}
	return checkPlacement(&ns, name, &t), nil
}

// Reconcile implements reconcile.Reconciler.
func (r *AgentReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var a v1alpha1.Agent
	// Read uncached, like the Tenant controller: a stale cached copy would repeat finished work.
	if err := r.reader().Get(ctx, req.NamespacedName, &a); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	if !a.DeletionTimestamp.IsZero() {
		// Kubernetes garbage collection removes the children; a terminating Agent gets no new ones.
		return ctrl.Result{}, nil
	}
	out := r.reconcileAgent(ctx, &a)
	logf.FromContext(ctx).V(1).Info("reconciled", "agent", req.String(), "reconciled", out.reconciled, "ready", out.ready, "reason", out.reason)
	serr := r.report(ctx, &a, out)
	if out.err != nil {
		return ctrl.Result{}, out.err
	}
	if serr != nil {
		return ctrl.Result{}, serr
	}
	return ctrl.Result{RequeueAfter: out.after}, nil
}

func (r *AgentReconciler) reconcileAgent(ctx context.Context, a *v1alpha1.Agent) agentOutcome {
	p, err := r.Placement(ctx, a)
	if err != nil {
		return agentFailed(ReasonReconcileError, err)
	}
	if !p.OK() {
		return agentOutcome{reason: p.Reason, message: p.Message, after: conflictRetryDelay}
	}
	if err := ValidateResources(a.Spec.Resources); err != nil {
		return agentOutcome{reason: ReasonInvalidResources, message: err.Error()}
	}
	st := &passState{}
	for _, s := range r.steps(p.Tenant, a, st) {
		if out, done := s(ctx); done {
			return out
		}
	}
	ready, reason, message := rolloutState(a, st.deployment)
	return agentOutcome{reconciled: true, ready: ready, reason: reason, message: message}
}

// SetupWithManager registers the reconciler. It watches Agents, and the Tenant namespace and the
// Tenant so an Agent created before its Tenant is picked up as soon as the Tenant is ready.
func (r *AgentReconciler) SetupWithManager(mgr ctrl.Manager) error {
	return r.builder(mgr).Complete(r)
}

func (r *AgentReconciler) builder(mgr ctrl.Manager) *ctrl.Builder {
	return ctrl.NewControllerManagedBy(mgr).Named("agent").For(&v1alpha1.Agent{}).
		Owns(&corev1.ServiceAccount{}).
		Owns(&appsv1.Deployment{}).
		Owns(&corev1.Service{}).
		Watches(&corev1.Namespace{}, handler.EnqueueRequestsFromMapFunc(r.agentsInNamespaceOf)).
		Watches(&v1alpha1.Tenant{}, handler.EnqueueRequestsFromMapFunc(r.agentsInNamespaceOf))
}

// agentsInNamespaceOf maps a Tenant or its namespace to the Agents in that namespace. A Tenant's
// namespace has the Tenant's name (ADR-008 decision 1).
func (r *AgentReconciler) agentsInNamespaceOf(ctx context.Context, obj client.Object) []reconcile.Request {
	var list v1alpha1.AgentList
	if err := r.Client.List(ctx, &list, client.InNamespace(obj.GetName())); err != nil {
		return nil
	}
	reqs := make([]reconcile.Request, 0, len(list.Items))
	for _, a := range list.Items {
		reqs = append(reqs, reconcile.Request{NamespacedName: types.NamespacedName{Namespace: a.Namespace, Name: a.Name}})
	}
	return reqs
}
