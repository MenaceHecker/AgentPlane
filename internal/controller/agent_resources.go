package controller

import (
	"context"
	"fmt"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/selection"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/client-go/util/retry"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

// AgentLabels are the four labels every child carries: the Tenant's name and UID and the Agent's name
// and UID. The selector of the Deployment and the Service uses exactly these.
func AgentLabels(t *v1alpha1.Tenant, a *v1alpha1.Agent) map[string]string {
	return map[string]string{
		LabelTenant:    t.Name,
		LabelTenantUID: string(t.UID),
		LabelAgent:     a.Name,
		LabelAgentUID:  string(a.UID),
	}
}

// agentControllerRef makes the Agent the controller owner of a child in the same namespace. It never
// names the Tenant (a cluster-scoped owner of a namespaced object) and sets blockOwnerDeletion false
// so the manager does not need permission to update the Agent's finalizers.
func agentControllerRef(a *v1alpha1.Agent) metav1.OwnerReference {
	return metav1.OwnerReference{
		APIVersion:         v1alpha1.GroupVersion.String(),
		Kind:               "Agent",
		Name:               a.Name,
		UID:                a.UID,
		Controller:         ptr.To(true),
		BlockOwnerDeletion: ptr.To(false),
	}
}

func agentChildMeta(t *v1alpha1.Tenant, a *v1alpha1.Agent) metav1.ObjectMeta {
	return metav1.ObjectMeta{
		Name:            a.Name,
		Namespace:       a.Namespace,
		Labels:          AgentLabels(t, a),
		OwnerReferences: []metav1.OwnerReference{agentControllerRef(a)},
	}
}

// IsOwnedByAgent reports whether obj is one of a's children: all four labels match exactly and the
// controller ownerReference names this Agent's UID. A leftover of an earlier Agent with the same name
// (other UID) is therefore foreign until it is garbage collected.
func IsOwnedByAgent(obj metav1.Object, t *v1alpha1.Tenant, a *v1alpha1.Agent) bool {
	if t.UID == "" || a.UID == "" {
		return false
	}
	l := obj.GetLabels()
	for k, v := range AgentLabels(t, a) {
		if l[k] != v {
			return false
		}
	}
	ref := metav1.GetControllerOf(obj)
	return ref != nil && ref.UID == a.UID && ref.Kind == "Agent" && ref.APIVersion == v1alpha1.GroupVersion.String() && ref.Name == a.Name
}

// agentStep makes one child exist and match. done=true stops the pass with the outcome.
type agentStep func(ctx context.Context) (agentOutcome, bool)

// steps lists the children in the order they are applied.
func (r *AgentReconciler) steps(t *v1alpha1.Tenant, a *v1alpha1.Agent, st *passState) []agentStep {
	return []agentStep{
		func(ctx context.Context) (agentOutcome, bool) {
			return ensureAgentChild(ctx, r, t, a, "ServiceAccount", DesiredServiceAccount(t, a), func() *corev1.ServiceAccount { return &corev1.ServiceAccount{} }, applyServiceAccount, nil)
		},
		func(ctx context.Context) (agentOutcome, bool) {
			return ensureAgentChild(ctx, r, t, a, "Deployment", DesiredDeployment(t, a), func() *appsv1.Deployment { return &appsv1.Deployment{} }, applyDeployment, func(d *appsv1.Deployment) { st.deployment = d })
		},
		func(ctx context.Context) (agentOutcome, bool) {
			return ensureAgentChild(ctx, r, t, a, "Service", DesiredService(t, a), func() *corev1.Service { return &corev1.Service{} }, applyService, nil)
		},
	}
}

// agentUpdateBackoff bounds the retry of an owned child's update after a 409 Conflict: four attempts with
// about 0.3 s of waiting in total (client-go's default conflict backoff). A package variable only so that a
// test can shorten it; nothing else assigns it.
var agentUpdateBackoff = retry.DefaultBackoff

// ensureAgentChild makes one child exist and match. The existing object is read through the uncached
// reader. An object that is not provably this Agent's is left untouched and reported as a conflict. An
// owned object is updated only when its managed fields differ, and only those fields are replaced.
// apply returns whether it changed the object and, when a difference cannot be fixed by an update
// (an immutable field), a message instead: nothing is deleted or recreated in that case.
//
// An update that loses an optimistic-concurrency race (409 Conflict, for example because another
// controller wrote the object's status after it was read) is retried a bounded number of times, each time
// from a fresh uncached read: ownership is re-proved and the managed fields are recomputed on the new
// object, never on the stale one. A conflict that clears is not an error. Only conflicts from updating an
// existing child are retried; create, read and every other error are reported as before, and a conflict
// that persists past the bound is reported like any other failed update.
func ensureAgentChild[T client.Object](ctx context.Context, r *AgentReconciler, t *v1alpha1.Tenant, a *v1alpha1.Agent, kind string, desired T, empty func() T, apply func(existing, desired T) (changed bool, blocked string), observe func(T)) (agentOutcome, bool) {
	key := client.ObjectKeyFromObject(desired)
	existing := empty()
	err := r.reader().Get(ctx, key, existing)
	switch {
	case apierrors.IsNotFound(err):
		if err := r.Client.Create(ctx, desired); err != nil {
			return agentFailed(ReasonReconcileError, fmt.Errorf("creating %s %s/%s: %w", kind, key.Namespace, key.Name, err)), true
		}
		if observe != nil {
			observe(desired)
		}
		return agentOutcome{}, false
	case err != nil:
		return agentFailed(ReasonReconcileError, fmt.Errorf("reading %s %s/%s: %w", kind, key.Namespace, key.Name, err)), true
	}
	if !IsOwnedByAgent(existing, t, a) {
		return agentNotOwned(kind, key), true
	}
	changed, blocked := apply(existing, desired)
	if blocked != "" {
		return agentImmutable(kind, key, blocked), true
	}
	latest := existing
	if changed {
		var stop *agentOutcome
		attempt := 0
		updateErr := retry.RetryOnConflict(agentUpdateBackoff, func() error {
			attempt++
			if attempt > 1 {
				// The previous Update lost a race: start again from what the API server holds now.
				fresh := empty()
				if gerr := r.reader().Get(ctx, key, fresh); gerr != nil {
					o := agentFailed(ReasonReconcileError, fmt.Errorf("re-reading %s %s/%s after an update conflict: %w", kind, key.Namespace, key.Name, gerr))
					stop = &o
					return nil
				}
				if !IsOwnedByAgent(fresh, t, a) {
					o := agentNotOwned(kind, key)
					stop = &o
					return nil
				}
				freshChanged, freshBlocked := apply(fresh, desired)
				if freshBlocked != "" {
					o := agentImmutable(kind, key, freshBlocked)
					stop = &o
					return nil
				}
				latest = fresh
				if !freshChanged {
					return nil // already correct: whoever won the race did our work
				}
			}
			return r.Client.Update(ctx, latest)
		})
		if stop != nil {
			return *stop, true
		}
		if updateErr != nil {
			return agentFailed(ReasonReconcileError, fmt.Errorf("updating %s %s/%s: %w", kind, key.Namespace, key.Name, updateErr)), true
		}
	}
	if observe != nil {
		observe(latest)
	}
	return agentOutcome{}, false
}

func agentNotOwned(kind string, key client.ObjectKey) agentOutcome {
	return agentOutcome{
		reason:  ReasonOwnershipConflict,
		message: fmt.Sprintf("%s %q exists but is not owned by this Agent (labels or controller ownerReference do not match); it is left untouched", kind, key.Name),
		after:   conflictRetryDelay,
	}
}

func agentImmutable(kind string, key client.ObjectKey, blocked string) agentOutcome {
	return agentOutcome{reason: ReasonImmutableField, message: fmt.Sprintf("%s %q differs in a field the API does not allow to change: %s; it is not deleted or recreated", kind, key.Name, blocked), after: conflictRetryDelay}
}

// DesiredServiceAccount is the Agent's ServiceAccount (ADR-009 decision 7): named after the Agent, no
// token mounted, no Secret and no Role.
func DesiredServiceAccount(t *v1alpha1.Tenant, a *v1alpha1.Agent) *corev1.ServiceAccount {
	return &corev1.ServiceAccount{
		ObjectMeta:                   agentChildMeta(t, a),
		AutomountServiceAccountToken: ptr.To(false),
	}
}

// applyServiceAccount restores the one managed field. secrets and imagePullSecrets are not ours.
func applyServiceAccount(existing, desired *corev1.ServiceAccount) (bool, string) {
	if existing.AutomountServiceAccountToken != nil && !*existing.AutomountServiceAccountToken {
		return false, ""
	}
	existing.AutomountServiceAccountToken = desired.AutomountServiceAccountToken
	return true, ""
}

// AgentCacheSelector limits the manager's cache of the Agent children to objects with the Agent label.
// Ownership decisions never use that cache.
func AgentCacheSelector() labels.Selector {
	req, err := labels.NewRequirement(LabelAgent, selection.Exists, nil)
	if err != nil {
		panic(err) // a constant, valid requirement
	}
	return labels.NewSelector().Add(*req)
}

// AgentOwnedCacheObjects lists the kinds whose cache is limited by AgentCacheSelector.
func AgentOwnedCacheObjects() []client.Object {
	return []client.Object{&corev1.ServiceAccount{}, &appsv1.Deployment{}, &corev1.Service{}}
}

// ValidateResources enforces ADR-009 decision 5: positive cpu and memory in both requests and limits,
// and no request above its limit. Missing values are never defaulted. The error names the field.
func ValidateResources(res corev1.ResourceRequirements) error {
	for _, kind := range []struct {
		name string
		list corev1.ResourceList
	}{{"requests", res.Requests}, {"limits", res.Limits}} {
		for _, n := range []corev1.ResourceName{corev1.ResourceCPU, corev1.ResourceMemory} {
			q, ok := kind.list[n]
			switch {
			case !ok:
				return fmt.Errorf("spec.resources.%s.%s is required", kind.name, n)
			case q.Sign() <= 0:
				return fmt.Errorf("spec.resources.%s.%s must be greater than zero, got %s", kind.name, n, q.String())
			}
		}
	}
	for n, req := range res.Requests {
		if lim, ok := res.Limits[n]; ok && req.Cmp(lim) > 0 {
			return fmt.Errorf("spec.resources.requests.%s (%s) must not exceed spec.resources.limits.%s (%s)", n, req.String(), n, lim.String())
		}
	}
	return nil
}

const (
	// ContainerName is the single workload container.
	ContainerName = "agent"
	// ContainerPortName and ContainerPort are the one port the Service targets (ADR-009 decision 6).
	ContainerPortName = "http"
	ContainerPort     = 8080
	// PoolLabel and PoolTenant place the workload on the tenant node pool (deploy/kind/config.yaml).
	PoolLabel  = "agentplane.io/pool"
	PoolTenant = "tenant"
)

// DesiredReplicas is the replica count for an Agent: absent means one, an explicit zero stays zero.
func DesiredReplicas(a *v1alpha1.Agent) int32 {
	if a.Spec.Replicas == nil {
		return 1
	}
	return *a.Spec.Replicas
}

// DesiredDeployment is the Agent's Deployment (ADR-009): the image exactly as given with the
// entrypoint untouched, the resources copied whole, the hardened pod and container security settings,
// tenant node placement, no token mount and nothing injected into the environment.
func DesiredDeployment(t *v1alpha1.Tenant, a *v1alpha1.Agent) *appsv1.Deployment {
	labels := AgentLabels(t, a)
	podLabels := AgentLabels(t, a)
	return &appsv1.Deployment{
		ObjectMeta: agentChildMeta(t, a),
		Spec: appsv1.DeploymentSpec{
			Replicas: ptr.To(DesiredReplicas(a)),
			Selector: &metav1.LabelSelector{MatchLabels: labels},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: podLabels},
				Spec: corev1.PodSpec{
					ServiceAccountName:           a.Name,
					AutomountServiceAccountToken: ptr.To(false),
					NodeSelector:                 map[string]string{PoolLabel: PoolTenant},
					Tolerations: []corev1.Toleration{{
						Key: PoolLabel, Operator: corev1.TolerationOpEqual, Value: PoolTenant, Effect: corev1.TaintEffectNoSchedule,
					}},
					SecurityContext: &corev1.PodSecurityContext{
						RunAsNonRoot:   ptr.To(true),
						SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
					},
					Containers: []corev1.Container{{
						Name:  ContainerName,
						Image: a.Spec.Image,
						Ports: []corev1.ContainerPort{{Name: ContainerPortName, ContainerPort: ContainerPort, Protocol: corev1.ProtocolTCP}},
						// The whole requirement is copied; extra resource names pass through unchanged.
						Resources: *a.Spec.Resources.DeepCopy(),
						SecurityContext: &corev1.SecurityContext{
							RunAsNonRoot:             ptr.To(true),
							ReadOnlyRootFilesystem:   ptr.To(true),
							AllowPrivilegeEscalation: ptr.To(false),
							Capabilities:             &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}},
							SeccompProfile:           &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
						},
					}},
				},
			},
		},
	}
}

// applyDeployment restores the fields the controller owns and reports whether any differed. Fields
// the API server defaults (strategy, grace period, DNS policy and so on) are not compared, so they are
// never mistaken for drift. The selector cannot be changed after creation: a difference there is
// returned as blocked, and nothing is deleted or recreated.
func applyDeployment(existing, desired *appsv1.Deployment) (bool, string) {
	if !equality.Semantic.DeepEqual(existing.Spec.Selector, desired.Spec.Selector) {
		return false, "spec.selector"
	}
	if deploymentMatches(existing, desired) {
		return false, ""
	}
	existing.Spec.Replicas = desired.Spec.Replicas
	if existing.Spec.Template.Labels == nil {
		existing.Spec.Template.Labels = map[string]string{}
	}
	for k, v := range desired.Spec.Template.Labels {
		existing.Spec.Template.Labels[k] = v
	}
	// The pod spec is entirely the controller's: replacing it removes any added sidecar, volume or
	// environment, and the API server re-applies its own defaults identically.
	existing.Spec.Template.Spec = *desired.Spec.Template.Spec.DeepCopy()
	return true, ""
}

// deploymentMatches compares every field the controller sets, plus the ones that must stay empty.
func deploymentMatches(e, d *appsv1.Deployment) bool {
	if e.Spec.Replicas == nil || *e.Spec.Replicas != *d.Spec.Replicas {
		return false
	}
	for k, v := range d.Spec.Template.Labels {
		if e.Spec.Template.Labels[k] != v {
			return false
		}
	}
	ep, dp := &e.Spec.Template.Spec, &d.Spec.Template.Spec
	if ep.ServiceAccountName != dp.ServiceAccountName ||
		!equality.Semantic.DeepEqual(ep.AutomountServiceAccountToken, dp.AutomountServiceAccountToken) ||
		!equality.Semantic.DeepEqual(ep.NodeSelector, dp.NodeSelector) ||
		!equality.Semantic.DeepEqual(ep.Tolerations, dp.Tolerations) ||
		!equality.Semantic.DeepEqual(ep.SecurityContext, dp.SecurityContext) ||
		ep.HostNetwork || ep.HostPID || ep.HostIPC || ptr.Deref(ep.ShareProcessNamespace, false) ||
		ep.Affinity != nil || len(ep.Volumes) != 0 || len(ep.InitContainers) != 0 || len(ep.EphemeralContainers) != 0 ||
		len(ep.Containers) != 1 {
		return false
	}
	ec, dc := &ep.Containers[0], &dp.Containers[0]
	return ec.Name == dc.Name && ec.Image == dc.Image &&
		len(ec.Command) == 0 && len(ec.Args) == 0 && len(ec.Env) == 0 && len(ec.EnvFrom) == 0 &&
		len(ec.VolumeMounts) == 0 && len(ec.VolumeDevices) == 0 && ec.WorkingDir == "" &&
		equality.Semantic.DeepEqual(ec.Ports, dc.Ports) &&
		equality.Semantic.DeepEqual(ec.Resources, dc.Resources) &&
		equality.Semantic.DeepEqual(ec.SecurityContext, dc.SecurityContext)
}

// DesiredService is the Agent's Service (ADR-009 decision 6): ClusterIP, one TCP port 8080 to container
// port 8080, selecting only this Agent's Pods by all four labels. The port is a choice of the plan, not a
// contract of the Agent API, and the Service only provides discovery: it does not prove the process
// listens.
func DesiredService(t *v1alpha1.Tenant, a *v1alpha1.Agent) *corev1.Service {
	return &corev1.Service{
		ObjectMeta: agentChildMeta(t, a),
		Spec: corev1.ServiceSpec{
			Type:     corev1.ServiceTypeClusterIP,
			Selector: AgentLabels(t, a),
			Ports: []corev1.ServicePort{{
				Name: ContainerPortName, Protocol: corev1.ProtocolTCP, Port: ContainerPort, TargetPort: intstr.FromInt32(ContainerPort),
			}},
		},
	}
}

// applyService restores type, selector and ports. The cluster IP is assigned by the API server and is
// not touched.
func applyService(existing, desired *corev1.Service) (bool, string) {
	if existing.Spec.Type == desired.Spec.Type &&
		equality.Semantic.DeepEqual(existing.Spec.Selector, desired.Spec.Selector) &&
		equality.Semantic.DeepEqual(existing.Spec.Ports, desired.Spec.Ports) &&
		len(existing.Spec.ExternalIPs) == 0 {
		return false, ""
	}
	existing.Spec.Type = desired.Spec.Type
	existing.Spec.Selector = desired.Spec.Selector
	existing.Spec.Ports = desired.Spec.Ports
	existing.Spec.ExternalIPs = nil
	return true, ""
}
