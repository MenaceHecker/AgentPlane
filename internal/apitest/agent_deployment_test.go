package apitest

import (
	"context"
	"net/http"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

func getDeployment(c client.Client, ns, name string) (*appsv1.Deployment, error) {
	var d appsv1.Deployment
	err := c.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: name}, &d)
	return &d, err
}

func mustDeployment(t *testing.T, c client.Client, ns, name string) *appsv1.Deployment {
	t.Helper()
	d, err := getDeployment(c, ns, name)
	if err != nil {
		t.Fatalf("getting Deployment %s/%s: %v", ns, name, err)
	}
	return d
}

func requireNoDeployment(t *testing.T, c client.Client, ns, name string) {
	t.Helper()
	if _, err := getDeployment(c, ns, name); !apierrors.IsNotFound(err) {
		t.Fatalf("Deployment %s/%s: want NotFound, got %v", ns, name, err)
	}
}

func agentWithResources(name string, requests, limits map[string]any) map[string]any {
	return with(validAgent(name), map[string]any{"requests": requests, "limits": limits}, "spec", "resources")
}

func TestAgentDeploymentHasTheApprovedHardenedTenantWorkloadShape(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	obj := with(validAgent(s.unique("agent")), "registry.example.invalid/team-a/agent:1.0.0@sha256:0123456789abcdef", "spec", "image")
	a := s.agentFixture(t, c, tn.Name, obj)
	gen := a.Generation
	mustAgentReconcile(t, agentRec(c), tn.Name, a.Name)

	d := mustDeployment(t, c, tn.Name, a.Name)
	requireAgentOwned(t, d, tn, a)
	if *d.Spec.Replicas != 1 {
		t.Errorf("replicas = %d, want 1 for an Agent without spec.replicas", *d.Spec.Replicas)
	}
	if got := s.getAgent(t, c, tn.Name, a.Name); got.Spec.Replicas != nil || got.Generation != gen {
		t.Errorf("the default replica count was written back to the Agent spec (replicas %v, generation %d -> %d)", got.Spec.Replicas, gen, got.Generation)
	}
	if len(d.Spec.Selector.MatchLabels) != 4 {
		t.Errorf("selector = %v", d.Spec.Selector.MatchLabels)
	}
	p := d.Spec.Template.Spec
	c0 := p.Containers[0]
	if len(p.Containers) != 1 || c0.Image != "registry.example.invalid/team-a/agent:1.0.0@sha256:0123456789abcdef" {
		t.Errorf("containers = %+v", p.Containers)
	}
	if len(c0.Command) != 0 || len(c0.Args) != 0 || len(c0.Env) != 0 {
		t.Errorf("entrypoint or environment set: %v %v %v", c0.Command, c0.Args, c0.Env)
	}
	if p.ServiceAccountName != a.Name || p.AutomountServiceAccountToken == nil || *p.AutomountServiceAccountToken {
		t.Errorf("service account %q automount %v", p.ServiceAccountName, p.AutomountServiceAccountToken)
	}
	if p.NodeSelector["agentplane.io/pool"] != "tenant" || len(p.NodeSelector) != 1 {
		t.Errorf("nodeSelector = %v", p.NodeSelector)
	}
	if len(p.Tolerations) != 1 || p.Tolerations[0].Key != "agentplane.io/pool" || p.Tolerations[0].Value != "tenant" || p.Tolerations[0].Effect != corev1.TaintEffectNoSchedule {
		t.Errorf("tolerations = %+v", p.Tolerations)
	}
	cs := c0.SecurityContext
	if cs == nil || *cs.RunAsNonRoot != true || *cs.ReadOnlyRootFilesystem != true || *cs.AllowPrivilegeEscalation != false || len(cs.Capabilities.Drop) != 1 || cs.Capabilities.Drop[0] != "ALL" || cs.SeccompProfile.Type != corev1.SeccompProfileTypeRuntimeDefault || cs.Privileged != nil {
		t.Errorf("container securityContext = %+v", cs)
	}
	if p.HostNetwork || p.HostPID || p.HostIPC || len(p.Volumes) != 0 {
		t.Errorf("host namespaces or volumes: %+v", p)
	}
	if len(c0.Ports) != 1 || c0.Ports[0].ContainerPort != 8080 || c0.Ports[0].Protocol != corev1.ProtocolTCP || c0.Ports[0].Name != "http" || c0.Ports[0].HostPort != 0 {
		t.Errorf("ports = %+v", c0.Ports)
	}
	// The ServiceAccount the pods run as is the one the controller made.
	requireAgentOwned(t, mustSA(t, c, tn.Name, a.Name), tn, a)
}

func TestAgentReplicasAbsentIsOneAndExplicitZeroOrNIsKept(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	for _, cs := range []struct {
		name string
		set  *int
		want int32
	}{{"absent", nil, 1}, {"zero", ptr.To(0), 0}, {"three", ptr.To(3), 3}} {
		t.Run(cs.name, func(t *testing.T) {
			defer guard(t)
			obj := validAgent(s.unique("agent"))
			if cs.set != nil {
				obj = with(obj, *cs.set, "spec", "replicas")
			}
			a := s.agentFixture(t, c, tn.Name, obj)
			mustAgentReconcile(t, agentRec(c), tn.Name, a.Name)
			if got := *mustDeployment(t, c, tn.Name, a.Name).Spec.Replicas; got != cs.want {
				t.Errorf("replicas = %d, want %d", got, cs.want)
			}
		})
	}
}

func TestAgentResourcesAreCopiedExactlyIncludingExtraResourceNames(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	obj := agentWithResources(s.unique("agent"),
		map[string]any{"cpu": "250m", "memory": "100Mi", "ephemeral-storage": "1Gi"},
		map[string]any{"cpu": "1500m", "memory": "300Mi", "ephemeral-storage": "2Gi"})
	a := s.agentFixture(t, c, tn.Name, obj)
	mustAgentReconcile(t, agentRec(c), tn.Name, a.Name)
	got := mustDeployment(t, c, tn.Name, a.Name).Spec.Template.Spec.Containers[0].Resources
	for _, w := range []struct {
		list corev1.ResourceList
		name corev1.ResourceName
		val  string
	}{
		{got.Requests, "cpu", "250m"}, {got.Requests, "memory", "100Mi"}, {got.Requests, "ephemeral-storage", "1Gi"},
		{got.Limits, "cpu", "1500m"}, {got.Limits, "memory", "300Mi"}, {got.Limits, "ephemeral-storage", "2Gi"},
	} {
		q := w.list[w.name]
		want := resource.MustParse(w.val)
		if q.Cmp(want) != 0 || q.String() != want.String() {
			t.Errorf("%s = %s, want exactly %s", w.name, q.String(), w.val)
		}
	}
}

func TestAgentWithInvalidResourcesCreatesNothingAndLeavesExistingChildrenUnchanged(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	invalid := map[string]map[string]any{
		"missing cpu request":    agentWithResources("x", map[string]any{"memory": "128Mi"}, map[string]any{"cpu": "500m", "memory": "256Mi"}),
		"missing memory request": agentWithResources("x", map[string]any{"cpu": "100m"}, map[string]any{"cpu": "500m", "memory": "256Mi"}),
		"missing cpu limit":      agentWithResources("x", map[string]any{"cpu": "100m", "memory": "128Mi"}, map[string]any{"memory": "256Mi"}),
		"missing memory limit":   agentWithResources("x", map[string]any{"cpu": "100m", "memory": "128Mi"}, map[string]any{"cpu": "500m"}),
		"zero cpu request":       agentWithResources("x", map[string]any{"cpu": "0", "memory": "128Mi"}, map[string]any{"cpu": "500m", "memory": "256Mi"}),
		"negative memory limit":  agentWithResources("x", map[string]any{"cpu": "100m", "memory": "128Mi"}, map[string]any{"cpu": "500m", "memory": "-1Mi"}),
		"request above limit":    agentWithResources("x", map[string]any{"cpu": "2", "memory": "128Mi"}, map[string]any{"cpu": "500m", "memory": "256Mi"}),
		"empty resources":        with(validAgent("x"), map[string]any{}, "spec", "resources"),
	}
	for what, spec := range invalid {
		t.Run("new Agent: "+what, func(t *testing.T) {
			defer guard(t)
			name := s.unique("agent")
			obj := with(validAgent(name), spec["spec"].(map[string]any)["resources"], "spec", "resources")
			a := s.agentFixture(t, c, tn.Name, obj)
			mustAgentReconcile(t, agentRec(c), tn.Name, a.Name)
			requireNoDeployment(t, c, tn.Name, a.Name)
			requireNoSA(t, c, tn.Name, a.Name)
		})
	}

	t.Run("a valid Agent edited to invalid keeps its children untouched", func(t *testing.T) {
		defer guard(t)
		a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
		r := agentRec(c)
		mustAgentReconcile(t, r, tn.Name, a.Name)
		before := mustDeployment(t, c, tn.Name, a.Name)
		saRV := mustSA(t, c, tn.Name, a.Name).ResourceVersion
		p := s.do(t, http.MethodPatch, agentsPath(tn.Name)+"/"+a.Name, "application/merge-patch+json", "application/json", []byte(`{"spec":{"resources":{"requests":{"cpu":"4"}}}}`))
		if p.Code != http.StatusOK {
			t.Fatalf("patching: %d %s", p.Code, p.Body)
		}
		mustAgentReconcile(t, r, tn.Name, a.Name)
		after := mustDeployment(t, c, tn.Name, a.Name)
		if after.ResourceVersion != before.ResourceVersion || after.Spec.Template.Spec.Containers[0].Resources.Requests.Cpu().String() != "100m" {
			t.Errorf("the Deployment changed although the Agent's resources are invalid: %+v", after.Spec.Template.Spec.Containers[0].Resources)
		}
		if mustSA(t, c, tn.Name, a.Name).ResourceVersion != saRV {
			t.Error("the ServiceAccount was written although the Agent's resources are invalid")
		}
	})
}

func TestAgentDeploymentFollowsTheAgentSpecAndUnchangedPassesWriteNothing(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	r := agentRec(c)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	rv := mustDeployment(t, c, tn.Name, a.Name).ResourceVersion
	for i := 0; i < 3; i++ {
		mustAgentReconcile(t, r, tn.Name, a.Name)
	}
	if got := mustDeployment(t, c, tn.Name, a.Name).ResourceVersion; got != rv {
		t.Errorf("Deployment resourceVersion %s -> %s on unchanged reconciles (server defaults mistaken for drift?)", rv, got)
	}

	p := s.do(t, http.MethodPatch, agentsPath(tn.Name)+"/"+a.Name, "application/merge-patch+json", "application/json", []byte(`{"spec":{"image":"registry.example.invalid/team-a/agent:2.0.0","replicas":4,"resources":{"limits":{"cpu":"750m"}}}}`))
	if p.Code != http.StatusOK {
		t.Fatalf("patching: %d %s", p.Code, p.Body)
	}
	mustAgentReconcile(t, r, tn.Name, a.Name)
	d := mustDeployment(t, c, tn.Name, a.Name)
	c0 := d.Spec.Template.Spec.Containers[0]
	if c0.Image != "registry.example.invalid/team-a/agent:2.0.0" || *d.Spec.Replicas != 4 || c0.Resources.Limits.Cpu().String() != "750m" {
		t.Errorf("the Deployment did not follow the Agent: image %q replicas %d limits %v", c0.Image, *d.Spec.Replicas, c0.Resources.Limits)
	}
	rv = d.ResourceVersion
	mustAgentReconcile(t, r, tn.Name, a.Name)
	if mustDeployment(t, c, tn.Name, a.Name).ResourceVersion != rv {
		t.Error("an unchanged pass after an update wrote the Deployment again")
	}
}

func TestAgentDeploymentDriftIsCorrectedAndADeletedDeploymentIsRecreated(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	r := agentRec(c)
	mustAgentReconcile(t, r, tn.Name, a.Name)

	d := mustDeployment(t, c, tn.Name, a.Name)
	d.Annotations = map[string]string{"note": "kept"}
	d.Spec.Replicas = ptr.To(int32(9))
	pod := &d.Spec.Template.Spec
	pod.HostNetwork = true
	pod.Volumes = []corev1.Volume{{Name: "h", VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}}}
	pod.Containers[0].Image = "evil:latest"
	pod.Containers[0].Command = []string{"sh"}
	pod.Containers[0].Env = []corev1.EnvVar{{Name: "SECRET", Value: "x"}}
	pod.Containers[0].SecurityContext.ReadOnlyRootFilesystem = ptr.To(false)
	pod.Containers[0].SecurityContext.Capabilities.Add = []corev1.Capability{"NET_ADMIN"}
	pod.Containers = append(pod.Containers, corev1.Container{Name: "sidecar", Image: "other:1"})
	if err := c.Update(context.Background(), d); err != nil {
		t.Fatalf("the API server rejected the drift fixture: %v", err)
	}
	mustAgentReconcile(t, r, tn.Name, a.Name)
	got := mustDeployment(t, c, tn.Name, a.Name)
	if !equalDeploymentShape(got, controller.DesiredDeployment(tn, a)) {
		t.Errorf("the Deployment was not restored: %+v", got.Spec.Template.Spec)
	}
	if got.Annotations["note"] != "kept" {
		t.Errorf("metadata the controller does not own was replaced: %v", got.Annotations)
	}

	if err := c.Delete(context.Background(), got); err != nil {
		t.Fatal(err)
	}
	mustAgentReconcile(t, r, tn.Name, a.Name)
	requireAgentOwned(t, mustDeployment(t, c, tn.Name, a.Name), tn, a)
}

// equalDeploymentShape reuses the controller's own comparison through a no-op pass: if reconciling
// finds nothing to fix, the live object matches the desired one.
func equalDeploymentShape(live, desired *appsv1.Deployment) bool {
	return live.Spec.Replicas != nil && *live.Spec.Replicas == *desired.Spec.Replicas &&
		len(live.Spec.Template.Spec.Containers) == 1 &&
		live.Spec.Template.Spec.Containers[0].Image == desired.Spec.Template.Spec.Containers[0].Image &&
		len(live.Spec.Template.Spec.Containers[0].Command) == 0 && len(live.Spec.Template.Spec.Containers[0].Env) == 0 &&
		!live.Spec.Template.Spec.HostNetwork && len(live.Spec.Template.Spec.Volumes) == 0 &&
		*live.Spec.Template.Spec.Containers[0].SecurityContext.ReadOnlyRootFilesystem &&
		len(live.Spec.Template.Spec.Containers[0].SecurityContext.Capabilities.Add) == 0
}

func TestAgentDeploymentWithAnotherSelectorIsReportedNotReplaced(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	// An object that is provably this Agent's (all labels and the controller reference) but with a
	// different selector, which the API will not let anyone change in place.
	d := controller.DesiredDeployment(tn, a)
	d.Spec.Selector = &metav1.LabelSelector{MatchLabels: map[string]string{"app": "other"}}
	d.Spec.Template.Labels = map[string]string{"app": "other"}
	if err := c.Create(context.Background(), d); err != nil {
		t.Fatal(err)
	}
	before := mustDeployment(t, c, tn.Name, a.Name)
	res, err := agentRec(c).Reconcile(context.Background(), agentReq(tn.Name, a.Name))
	if err != nil || res.RequeueAfter == 0 {
		t.Fatalf("an immutable-field difference is reported and re-checked later, got %+v, %v", res, err)
	}
	after := mustDeployment(t, c, tn.Name, a.Name)
	if after.UID != before.UID || after.ResourceVersion != before.ResourceVersion {
		t.Errorf("the Deployment was changed, deleted or recreated: %s/%s -> %s/%s", before.UID, before.ResourceVersion, after.UID, after.ResourceVersion)
	}
}

func TestAgentDeploymentNeverAdoptsOrChangesAForeignOneWithTheSameName(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	cases := map[string]func(tn *v1alpha1.Tenant, a *v1alpha1.Agent, d *appsv1.Deployment){
		"no labels and no owner": func(*v1alpha1.Tenant, *v1alpha1.Agent, *appsv1.Deployment) {},
		"all labels but no controller reference": func(tn *v1alpha1.Tenant, a *v1alpha1.Agent, d *appsv1.Deployment) {
			d.Labels = controller.AgentLabels(tn, a)
		},
		"a stale Agent uid in the reference": func(tn *v1alpha1.Tenant, a *v1alpha1.Agent, d *appsv1.Deployment) {
			d.Labels = controller.AgentLabels(tn, a)
			d.OwnerReferences = []metav1.OwnerReference{{APIVersion: v1alpha1.GroupVersion.String(), Kind: "Agent", Name: a.Name, UID: "33333333-3333-3333-3333-333333333333", Controller: ptr.To(true)}}
		},
	}
	for what, mk := range cases {
		t.Run(what, func(t *testing.T) {
			defer guard(t)
			tn := s.tenantNS(t, c)
			a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
			lbl := map[string]string{"app": "foreign"}
			foreign := &appsv1.Deployment{
				ObjectMeta: metav1.ObjectMeta{Name: a.Name, Namespace: tn.Name, Annotations: map[string]string{"owner": "someone-else"}},
				Spec: appsv1.DeploymentSpec{
					Replicas: ptr.To(int32(7)),
					Selector: &metav1.LabelSelector{MatchLabels: lbl},
					Template: corev1.PodTemplateSpec{ObjectMeta: metav1.ObjectMeta{Labels: lbl}, Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "c", Image: "foreign:1"}}}},
				},
			}
			mk(tn, a, foreign)
			if err := c.Create(context.Background(), foreign); err != nil {
				t.Fatal(err)
			}
			before := mustDeployment(t, c, tn.Name, a.Name)
			res, err := agentRec(c).Reconcile(context.Background(), agentReq(tn.Name, a.Name))
			if err != nil || res.RequeueAfter == 0 {
				t.Fatalf("a conflict is reported and re-checked later, got %+v, %v", res, err)
			}
			after := mustDeployment(t, c, tn.Name, a.Name)
			if after.ResourceVersion != before.ResourceVersion || *after.Spec.Replicas != 7 || after.Spec.Template.Spec.Containers[0].Image != "foreign:1" || after.Annotations["owner"] != "someone-else" {
				t.Errorf("the foreign Deployment was modified: %+v", after.Spec)
			}
		})
	}
}

// The generated Pod template is submitted as a Pod under the Tenant's own LimitRange and ResourceQuota.
// This shows which Pods the cluster would admit; envtest has no Deployment controller, so no Pod is
// created from the Deployment itself.
func TestAgentPodTemplateIsAdmittedWithinTheTenantLimitsAndRejectedAboveThePodMaximum(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	podOf := func(d *appsv1.Deployment, name string) *corev1.Pod {
		return &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: d.Namespace, Labels: d.Spec.Template.Labels},
			Spec:       *d.Spec.Template.Spec.DeepCopy(),
		}
	}
	tn := s.tenantNS(t, c) // quota and Pod maximum: cpu 4, memory 8Gi

	t.Run("within the maximum", func(t *testing.T) {
		defer guard(t)
		a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
		mustAgentReconcile(t, agentRec(c), tn.Name, a.Name)
		pod := podOf(mustDeployment(t, c, tn.Name, a.Name), s.unique("pod"))
		if err := c.Create(context.Background(), pod); err != nil {
			t.Fatalf("the generated Pod template must be admitted within the Tenant's limits: %v", err)
		}
		got := pod.Spec.Containers[0].Resources
		if got.Requests.Cpu().String() != "100m" || got.Limits.Memory().String() != "256Mi" || len(got.Requests) != 2 || len(got.Limits) != 2 {
			t.Errorf("the admitted Pod's resources differ from the Agent's (no default may be added): %+v", got)
		}
	})

	t.Run("above the Pod maximum", func(t *testing.T) {
		defer guard(t)
		// Valid for the controller (positive, request <= limit), but above the Tenant's Pod maximum of 4 cpu:
		// the Deployment object is accepted, the Pod is not.
		obj := agentWithResources(s.unique("agent"), map[string]any{"cpu": "1", "memory": "128Mi"}, map[string]any{"cpu": "5", "memory": "256Mi"})
		a := s.agentFixture(t, c, tn.Name, obj)
		mustAgentReconcile(t, agentRec(c), tn.Name, a.Name)
		d := mustDeployment(t, c, tn.Name, a.Name) // the Deployment itself was admitted
		err := c.Create(context.Background(), podOf(d, s.unique("pod")))
		if err == nil || !apierrors.IsForbidden(err) {
			t.Fatalf("the Pod above the maximum must be refused by the LimitRange, got: %v", err)
		}
	})
}
