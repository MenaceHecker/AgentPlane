// Package controller holds the AgentPlane reconcilers. P1-T2 adds the Tenant reconciler: it gives
// every Tenant an exclusively owned namespace and (in later commits of the same task) a quota,
// limit range, default-deny network policy and read-only RBAC. The policy is ADR-008.
//
// Safety rules the code keeps:
//   - An object is ours only if it carries BOTH agentplane.io/tenant=<name> and
//     agentplane.io/tenant-uid=<Tenant UID>. Anything else with the same name is foreign: it is
//     never patched, adopted or deleted, and the Tenant reports OwnershipConflict.
//   - No ownerReferences are used: the Tenant is cluster-scoped, a namespaced object cannot name it
//     as owner.
//   - The finalizer is added before the namespace is created and removed only when the owned
//     namespace is NotFound. A failed or unprovable cleanup keeps it.
//   - Reads that decide ownership go to the API server (the uncached Reader), so a stale cache can
//     neither hide a foreign object nor cause a duplicate create. Writes happen only when the
//     observed object differs from the desired one.
package controller

import (
	"context"
	"fmt"
	"time"

	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/selection"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
	"k8s.io/client-go/tools/events"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

const (
	// LabelTenant names the Tenant a namespace or child object belongs to.
	LabelTenant = "agentplane.io/tenant"
	// LabelTenantUID is the UID of that Tenant. Both labels must match for an object to be ours.
	LabelTenantUID = "agentplane.io/tenant-uid"
	// Finalizer keeps a Tenant until its owned namespace is gone.
	Finalizer = "agentplane.io/tenant-cleanup"

	// Reasons used in conditions and events.
	ReasonReady             = "Ready"
	ReasonReconciled        = "Reconciled"
	ReasonInvalidTenantName = "InvalidTenantName"
	ReasonOwnershipConflict = "OwnershipConflict"
	ReasonCleanupInProgress = "CleanupInProgress"
	ReasonCleanupComplete   = "CleanupComplete"
	ReasonReconcileError    = "ReconcileError"

	// retryDelay is the backstop requeue while waiting for something the watches also report.
	retryDelay = 2 * time.Second
	// conflictRetryDelay is how often an ownership conflict is re-checked. A conflict is cleared by an
	// operator, and watches do not see foreign objects, so a slow poll is the only trigger.
	conflictRetryDelay = 30 * time.Second
)

// TenantReconciler reconciles Tenants.
type TenantReconciler struct {
	// Client does the writes and the cached reads of Tenants.
	Client client.Client
	// Reader does the reads that decide ownership. It must not be cache-backed. If nil, Client is used.
	Reader client.Reader
	// Recorder emits events on state changes. It may be nil (no events).
	Recorder events.EventRecorder
}

func (r *TenantReconciler) reader() client.Reader {
	if r.Reader != nil {
		return r.Reader
	}
	return r.Client
}

// ValidateTenantName reports why a Tenant name cannot be a namespace name, or nil.
func ValidateTenantName(name string) error {
	if errs := validation.IsDNS1123Label(name); len(errs) > 0 {
		return fmt.Errorf("the Tenant name %q cannot be a namespace name (a DNS-1123 label of at most 63 characters): %s", name, errs[0])
	}
	return nil
}

// Labels returns the ownership markers for a Tenant.
func Labels(t *v1alpha1.Tenant) map[string]string {
	return map[string]string{LabelTenant: t.Name, LabelTenantUID: string(t.UID)}
}

// IsOwnedBy reports whether obj carries both exact ownership markers of t.
func IsOwnedBy(obj metav1.Object, t *v1alpha1.Tenant) bool {
	l := obj.GetLabels()
	return t.UID != "" && l[LabelTenant] == t.Name && l[LabelTenantUID] == string(t.UID)
}

// outcome is the result of one reconcile pass.
type outcome struct {
	ready bool
	// released is set only by the pass that actually removed the finalizer.
	released bool
	reason   string
	message  string
	err      error
	after    time.Duration
}

func failed(reason string, err error) outcome {
	return outcome{reason: reason, message: err.Error(), err: err}
}

// Reconcile implements reconcile.Reconciler.
func (r *TenantReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var t v1alpha1.Tenant
	// The Tenant is read through the uncached reader: a stale cached copy (the watch event for our own
	// status write can arrive late) would make a finished pass look unfinished and repeat its status
	// write and event.
	if err := r.reader().Get(ctx, req.NamespacedName, &t); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	var out outcome
	if !t.DeletionTimestamp.IsZero() {
		out = r.reconcileDelete(ctx, &t)
	} else {
		out = r.reconcileNormal(ctx, &t)
	}
	logf.FromContext(ctx).V(1).Info("reconciled", "tenant", t.Name, "ready", out.ready, "reason", out.reason)
	serr := r.report(ctx, &t, out)
	if out.err != nil {
		return ctrl.Result{}, out.err
	}
	if serr != nil {
		return ctrl.Result{}, serr
	}
	if out.released {
		r.event(&t, corev1.EventTypeNormal, ReasonCleanupComplete, "Cleanup", "the owned namespace is gone and the finalizer was released")
	}
	return ctrl.Result{RequeueAfter: out.after}, nil
}

// event records one event about the Tenant (events.k8s.io API). The note goes through "%s" so a message
// containing a percent sign is never treated as a format string.
func (r *TenantReconciler) event(t *v1alpha1.Tenant, typ, reason, action, msg string) {
	if r.Recorder != nil {
		r.Recorder.Eventf(t, nil, typ, reason, action, "%s", msg)
	}
}

func (r *TenantReconciler) reconcileNormal(ctx context.Context, t *v1alpha1.Tenant) outcome {
	if err := ValidateTenantName(t.Name); err != nil {
		// Nothing is created, so no finalizer is added either.
		return outcome{reason: ReasonInvalidTenantName, message: err.Error()}
	}
	if out, done := r.ensureNamespace(ctx, t); done {
		return out
	}
	for _, s := range r.steps(t) {
		if out, done := s(ctx); done {
			return out
		}
	}
	return outcome{ready: true, reason: ReasonReady, message: "the namespace and its resources are in place"}
}

// step makes one owned object the Tenant needs after the namespace exist and match. It returns
// done=true with the outcome when the pass must stop.
type step func(ctx context.Context) (outcome, bool)

func conflict(kind, name string, what string) outcome {
	msg := fmt.Sprintf("%s %q exists but is not owned by this Tenant (%s); it is left untouched", kind, name, what)
	return outcome{reason: ReasonOwnershipConflict, message: msg, after: conflictRetryDelay}
}

// setFinalizer adds or removes the cleanup finalizer with an optimistic-lock patch, so it can never
// overwrite another controller's finalizer.
func (r *TenantReconciler) setFinalizer(ctx context.Context, t *v1alpha1.Tenant, add bool) error {
	base := t.DeepCopy()
	if add {
		controllerutil.AddFinalizer(t, Finalizer)
	} else {
		controllerutil.RemoveFinalizer(t, Finalizer)
	}
	return r.Client.Patch(ctx, t, client.MergeFromWithOptions(base, client.MergeFromWithOptimisticLock{}))
}

// ensureNamespace applies the namespace preflight of ADR-008 decision 7. The namespace is read
// through the uncached reader first:
//   - foreign: report the conflict and add NO finalizer (an existing finalizer is kept, because it
//     means ownership was established earlier and only an operator can resolve a replacement);
//   - absent: add the finalizer, then create the namespace; if creation loses a race to a foreign
//     namespace, take back a finalizer this very pass added (nothing was created), or keep one that
//     already existed;
//   - owned: add the finalizer before any child is reconciled.
//
// It returns done=true with the outcome when the pass must stop.
func (r *TenantReconciler) ensureNamespace(ctx context.Context, t *v1alpha1.Tenant) (outcome, bool) {
	var ns corev1.Namespace
	err := r.reader().Get(ctx, types.NamespacedName{Name: t.Name}, &ns)
	switch {
	case apierrors.IsNotFound(err):
		added := false
		if !controllerutil.ContainsFinalizer(t, Finalizer) {
			if err := r.setFinalizer(ctx, t, true); err != nil {
				return failed(ReasonReconcileError, fmt.Errorf("adding the finalizer: %w", err)), true
			}
			added = true
		}
		ns = corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: t.Name, Labels: Labels(t)}}
		err := r.Client.Create(ctx, &ns)
		if err == nil {
			return outcome{}, false
		}
		if !apierrors.IsAlreadyExists(err) {
			return failed(ReasonReconcileError, fmt.Errorf("creating namespace %q: %w", t.Name, err)), true
		}
		// Lost a race: look again before deciding anything.
		ns = corev1.Namespace{}
		if err := r.reader().Get(ctx, types.NamespacedName{Name: t.Name}, &ns); err != nil {
			return failed(ReasonReconcileError, fmt.Errorf("reading namespace %q after a create conflict: %w", t.Name, err)), true
		}
		if !IsOwnedBy(&ns, t) {
			if added {
				if err := r.setFinalizer(ctx, t, false); err != nil {
					return failed(ReasonReconcileError, fmt.Errorf("removing the finalizer added before the lost create race: %w", err)), true
				}
			}
			return conflict("namespace", t.Name, "its "+LabelTenant+" and "+LabelTenantUID+" labels do not match"), true
		}
	case err != nil:
		return failed(ReasonReconcileError, fmt.Errorf("reading namespace %q: %w", t.Name, err)), true
	case !IsOwnedBy(&ns, t):
		return conflict("namespace", t.Name, "its "+LabelTenant+" and "+LabelTenantUID+" labels do not match"), true
	}
	if !controllerutil.ContainsFinalizer(t, Finalizer) {
		if err := r.setFinalizer(ctx, t, true); err != nil {
			return failed(ReasonReconcileError, fmt.Errorf("adding the finalizer: %w", err)), true
		}
	}
	if !ns.DeletionTimestamp.IsZero() {
		return outcome{reason: ReasonCleanupInProgress, message: fmt.Sprintf("namespace %q is terminating; nothing is applied until it is gone", t.Name), after: retryDelay}, true
	}
	return outcome{}, false
}

// reconcileDelete deletes only a namespace that is provably ours and releases the finalizer once it
// is NotFound.
func (r *TenantReconciler) reconcileDelete(ctx context.Context, t *v1alpha1.Tenant) outcome {
	if !controllerutil.ContainsFinalizer(t, Finalizer) {
		return outcome{reason: ReasonCleanupComplete}
	}
	var ns corev1.Namespace
	err := r.reader().Get(ctx, types.NamespacedName{Name: t.Name}, &ns)
	switch {
	case apierrors.IsNotFound(err):
		return r.releaseFinalizer(ctx, t)
	case err != nil:
		return failed(ReasonReconcileError, fmt.Errorf("reading namespace %q during cleanup: %w", t.Name, err))
	}
	if !IsOwnedBy(&ns, t) {
		o := conflict("namespace", t.Name, "cleanup cannot prove ownership, so the finalizer is kept")
		return o
	}
	if ns.DeletionTimestamp.IsZero() {
		uid := ns.UID
		if err := r.Client.Delete(ctx, &ns, client.Preconditions{UID: &uid}); err != nil && !apierrors.IsNotFound(err) {
			return failed(ReasonReconcileError, fmt.Errorf("deleting namespace %q: %w", t.Name, err))
		}
	}
	return outcome{reason: ReasonCleanupInProgress, message: fmt.Sprintf("waiting for namespace %q to be deleted", t.Name), after: retryDelay}
}

func (r *TenantReconciler) releaseFinalizer(ctx context.Context, t *v1alpha1.Tenant) outcome {
	if err := r.setFinalizer(ctx, t, false); err != nil {
		if apierrors.IsNotFound(err) {
			return outcome{reason: ReasonCleanupComplete}
		}
		return failed(ReasonReconcileError, fmt.Errorf("removing the finalizer: %w", err))
	}
	return outcome{reason: ReasonCleanupComplete, released: true}
}

// SetupWithManager registers the reconciler. It watches Tenants and, through the ownership label,
// the namespace (and later the children), mapping each back to its Tenant.
func (r *TenantReconciler) SetupWithManager(mgr ctrl.Manager) error {
	return r.builder(mgr).Complete(r)
}

func (r *TenantReconciler) builder(mgr ctrl.Manager) *ctrl.Builder {
	b := ctrl.NewControllerManagedBy(mgr).Named("tenant").For(&v1alpha1.Tenant{})
	for _, obj := range ownedKinds() {
		b = b.Watches(obj, handler.EnqueueRequestsFromMapFunc(tenantOf))
	}
	return b
}

// ownedKinds are the kinds the controller watches by ownership label.
func ownedKinds() []client.Object {
	return []client.Object{&corev1.Namespace{}, &corev1.ResourceQuota{}, &corev1.LimitRange{}, &networkingv1.NetworkPolicy{}, &rbacv1.Role{}, &rbacv1.RoleBinding{}}
}

// tenantOf maps an owned object back to its Tenant by label. Objects without the label map to nothing.
func tenantOf(_ context.Context, obj client.Object) []reconcile.Request {
	if n := obj.GetLabels()[LabelTenant]; n != "" {
		return []reconcile.Request{{NamespacedName: types.NamespacedName{Name: n}}}
	}
	return nil
}

// CacheSelector restricts the manager's cache of the owned kinds to objects that carry the tenant
// label, so the manager does not cache every namespace and RBAC object in the cluster. Ownership
// decisions never use that cache (see Reader).
func CacheSelector() labels.Selector {
	req, err := labels.NewRequirement(LabelTenant, selection.Exists, nil)
	if err != nil {
		panic(err) // a constant, valid requirement
	}
	return labels.NewSelector().Add(*req)
}

// OwnedCacheObjects lists the kinds whose cache is limited by CacheSelector.
func OwnedCacheObjects() []client.Object { return ownedKinds() }
