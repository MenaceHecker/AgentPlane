package controller

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/apimachinery/pkg/util/wait"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

func agentNamed(ns, name, uid string) *v1alpha1.Agent {
	return &v1alpha1.Agent{ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: name, UID: types.UID(uid)}}
}

func TestOwnershipOfAnAgentChildNeedsAllFourLabelsAndTheControllerReference(t *testing.T) {
	tn, a := tenantUID("team-a", "t-uid"), agentNamed("team-a", "bot", "a-uid")
	good := func() *corev1.ServiceAccount { return DesiredServiceAccount(tn, a) }
	if !IsOwnedByAgent(good(), tn, a) {
		t.Fatal("the controller's own child must be recognised as owned")
	}
	mutations := map[string]func(*corev1.ServiceAccount){
		"tenant label missing":     func(o *corev1.ServiceAccount) { delete(o.Labels, LabelTenant) },
		"tenant uid label missing": func(o *corev1.ServiceAccount) { delete(o.Labels, LabelTenantUID) },
		"agent label missing":      func(o *corev1.ServiceAccount) { delete(o.Labels, LabelAgent) },
		"agent uid label missing":  func(o *corev1.ServiceAccount) { delete(o.Labels, LabelAgentUID) },
		"another Tenant uid":       func(o *corev1.ServiceAccount) { o.Labels[LabelTenantUID] = "other" },
		"another Agent uid label":  func(o *corev1.ServiceAccount) { o.Labels[LabelAgentUID] = "other" },
		"no ownerReference":        func(o *corev1.ServiceAccount) { o.OwnerReferences = nil },
		"stale Agent uid in ref":   func(o *corev1.ServiceAccount) { o.OwnerReferences[0].UID = "old-agent-uid" },
		"reference is not a controller": func(o *corev1.ServiceAccount) {
			o.OwnerReferences[0].Controller = ptr.To(false)
		},
		"reference names another Agent": func(o *corev1.ServiceAccount) { o.OwnerReferences[0].Name = "someone-else" },
		"reference is another kind":     func(o *corev1.ServiceAccount) { o.OwnerReferences[0].Kind = "Tenant" },
	}
	for what, mutate := range mutations {
		o := good()
		mutate(o)
		if IsOwnedByAgent(o, tn, a) {
			t.Errorf("%s: must not count as owned", what)
		}
	}
	if IsOwnedByAgent(good(), tn, agentNamed("team-a", "bot", "")) || IsOwnedByAgent(good(), tenantUID("team-a", ""), a) {
		t.Error("an Agent or Tenant without a UID can own nothing")
	}
}

func TestAgentChildrenAreOwnedByTheAgentOnlyAndNeverByTheTenant(t *testing.T) {
	tn, a := tenantUID("team-a", "t-uid"), agentNamed("team-a", "bot", "a-uid")
	sa := DesiredServiceAccount(tn, a)
	if sa.Namespace != "team-a" || sa.Name != "bot" || len(sa.OwnerReferences) != 1 {
		t.Fatalf("metadata = %+v", sa.ObjectMeta)
	}
	ref := sa.OwnerReferences[0]
	if ref.Kind != "Agent" || ref.UID != "a-uid" || ref.Controller == nil || !*ref.Controller || ref.BlockOwnerDeletion == nil || *ref.BlockOwnerDeletion {
		t.Errorf("ownerReference = %+v, want the Agent as controller without blockOwnerDeletion", ref)
	}
	if got := AgentLabels(tn, a); len(got) != 4 {
		t.Errorf("labels = %v, want exactly four", got)
	}
}

func TestDesiredServiceAccountDisablesTokenAutomountAndAddsNothingElse(t *testing.T) {
	sa := DesiredServiceAccount(tenantUID("team-a", "t"), agentNamed("team-a", "bot", "a"))
	if sa.AutomountServiceAccountToken == nil || *sa.AutomountServiceAccountToken {
		t.Errorf("automountServiceAccountToken = %v, want false", sa.AutomountServiceAccountToken)
	}
	if len(sa.Secrets) != 0 || len(sa.ImagePullSecrets) != 0 {
		t.Errorf("no Secret may be referenced: %+v", sa)
	}
}

func TestApplyServiceAccountRestoresOnlyTheTokenSetting(t *testing.T) {
	tn, a := tenantUID("team-a", "t"), agentNamed("team-a", "bot", "a")
	desired := DesiredServiceAccount(tn, a)
	same := DesiredServiceAccount(tn, a)
	if ch, _ := applyServiceAccount(same, desired); ch {
		t.Error("an identical ServiceAccount reported a change")
	}
	for name, v := range map[string]*bool{"true": ptr.To(true), "unset": nil} {
		sa := DesiredServiceAccount(tn, a)
		sa.AutomountServiceAccountToken = v
		sa.Annotations = map[string]string{"keep": "me"}
		sa.ImagePullSecrets = []corev1.LocalObjectReference{{Name: "pull"}}
		ch, blocked := applyServiceAccount(sa, desired)
		if !ch || blocked != "" || *sa.AutomountServiceAccountToken || sa.Annotations["keep"] != "me" || len(sa.ImagePullSecrets) != 1 {
			t.Errorf("%s: changed=%v blocked=%q, token not restored or other fields lost: %+v", name, ch, blocked, sa)
		}
	}
}

func res(reqCPU, reqMem, limCPU, limMem string) corev1.ResourceRequirements {
	l := func(c, m string) corev1.ResourceList {
		out := corev1.ResourceList{}
		if c != "" {
			out[corev1.ResourceCPU] = resource.MustParse(c)
		}
		if m != "" {
			out[corev1.ResourceMemory] = resource.MustParse(m)
		}
		return out
	}
	return corev1.ResourceRequirements{Requests: l(reqCPU, reqMem), Limits: l(limCPU, limMem)}
}

func TestValidateResourcesRequiresPositiveCPUAndMemoryInRequestsAndLimitsAndOrderedPairs(t *testing.T) {
	if err := ValidateResources(res("100m", "128Mi", "500m", "256Mi")); err != nil {
		t.Errorf("valid resources refused: %v", err)
	}
	if err := ValidateResources(res("500m", "256Mi", "500m", "256Mi")); err != nil {
		t.Errorf("request equal to limit must be valid: %v", err)
	}
	extra := res("100m", "128Mi", "500m", "256Mi")
	extra.Requests["ephemeral-storage"] = resource.MustParse("1Gi")
	extra.Limits["ephemeral-storage"] = resource.MustParse("2Gi")
	if err := ValidateResources(extra); err != nil {
		t.Errorf("an extra resource name within its limit must pass through: %v", err)
	}
	bad := map[string]struct {
		in   corev1.ResourceRequirements
		want string
	}{
		"missing cpu request":    {res("", "128Mi", "500m", "256Mi"), "requests.cpu"},
		"missing memory request": {res("100m", "", "500m", "256Mi"), "requests.memory"},
		"missing cpu limit":      {res("100m", "128Mi", "", "256Mi"), "limits.cpu"},
		"missing memory limit":   {res("100m", "128Mi", "500m", ""), "limits.memory"},
		"zero cpu request":       {res("0", "128Mi", "500m", "256Mi"), "requests.cpu"},
		"zero memory limit":      {res("100m", "128Mi", "500m", "0"), "limits.memory"},
		"negative cpu limit":     {res("100m", "128Mi", "-1", "256Mi"), "limits.cpu"},
		"negative memory req":    {res("100m", "-1Mi", "500m", "256Mi"), "requests.memory"},
		"cpu request > limit":    {res("1", "128Mi", "500m", "256Mi"), "requests.cpu"},
		"memory request > limit": {res("100m", "1Gi", "500m", "256Mi"), "requests.memory"},
		"empty":                  {corev1.ResourceRequirements{}, "requests.cpu"},
	}
	for name, c := range bad {
		err := ValidateResources(c.in)
		if err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("%s: error = %v, want one naming %s", name, err, c.want)
		}
	}
	over := res("100m", "128Mi", "500m", "256Mi")
	over.Requests["ephemeral-storage"] = resource.MustParse("3Gi")
	over.Limits["ephemeral-storage"] = resource.MustParse("2Gi")
	if err := ValidateResources(over); err == nil || !strings.Contains(err.Error(), "ephemeral-storage") {
		t.Errorf("an extra resource whose request exceeds its limit must be refused: %v", err)
	}
}

func agentWith(replicas *int32, image string, r corev1.ResourceRequirements) *v1alpha1.Agent {
	a := agentNamed("team-a", "bot", "a-uid")
	a.Spec = v1alpha1.AgentSpec{Image: image, Replicas: replicas, Resources: r}
	return a
}

func TestDesiredReplicasDefaultsAbsentToOneAndKeepsExplicitZero(t *testing.T) {
	r := res("100m", "128Mi", "500m", "256Mi")
	for name, c := range map[string]struct {
		in   *int32
		want int32
	}{"absent": {nil, 1}, "zero": {ptr.To(int32(0)), 0}, "three": {ptr.To(int32(3)), 3}} {
		a := agentWith(c.in, "img:1", r)
		if got := DesiredReplicas(a); got != c.want {
			t.Errorf("%s: DesiredReplicas = %d, want %d", name, got, c.want)
		}
		if a.Spec.Replicas != c.in {
			t.Errorf("%s: DesiredReplicas must not write a default back into the Agent spec", name)
		}
	}
}

func TestDesiredDeploymentIsTheApprovedHardenedTenantWorkload(t *testing.T) {
	r := res("100m", "128Mi", "500m", "256Mi")
	r.Limits["example.com/gpu"] = resource.MustParse("1")
	r.Requests["example.com/gpu"] = resource.MustParse("1")
	tn, a := tenantUID("team-a", "t-uid"), agentWith(nil, "registry.example.invalid/x/y:1.2.3@sha256:abc", r)
	d := DesiredDeployment(tn, a)

	if *d.Spec.Replicas != 1 {
		t.Errorf("replicas = %d, want 1 for an absent spec.replicas", *d.Spec.Replicas)
	}
	sel := d.Spec.Selector.MatchLabels
	if len(sel) != 4 || sel[LabelAgent] != "bot" || sel[LabelAgentUID] != "a-uid" || sel[LabelTenant] != "team-a" || sel[LabelTenantUID] != "t-uid" {
		t.Errorf("selector = %v, want the four exact labels", sel)
	}
	for k, v := range sel {
		if d.Spec.Template.Labels[k] != v {
			t.Errorf("the pod template does not carry selector label %s", k)
		}
	}
	p := d.Spec.Template.Spec
	if p.ServiceAccountName != "bot" || p.AutomountServiceAccountToken == nil || *p.AutomountServiceAccountToken {
		t.Errorf("serviceAccount %q automount %v", p.ServiceAccountName, p.AutomountServiceAccountToken)
	}
	if len(p.NodeSelector) != 1 || p.NodeSelector["agentplane.io/pool"] != "tenant" {
		t.Errorf("nodeSelector = %v", p.NodeSelector)
	}
	if len(p.Tolerations) != 1 || p.Tolerations[0] != (corev1.Toleration{Key: "agentplane.io/pool", Operator: corev1.TolerationOpEqual, Value: "tenant", Effect: corev1.TaintEffectNoSchedule}) {
		t.Errorf("tolerations = %+v", p.Tolerations)
	}
	if p.HostNetwork || p.HostPID || p.HostIPC || len(p.Volumes) != 0 || len(p.InitContainers) != 0 {
		t.Errorf("host namespaces or volumes present: %+v", p)
	}
	if sc := p.SecurityContext; sc == nil || sc.RunAsNonRoot == nil || !*sc.RunAsNonRoot || sc.SeccompProfile == nil || sc.SeccompProfile.Type != corev1.SeccompProfileTypeRuntimeDefault {
		t.Errorf("pod securityContext = %+v", sc)
	}
	if len(p.Containers) != 1 {
		t.Fatalf("want exactly one container, got %d", len(p.Containers))
	}
	c := p.Containers[0]
	if c.Name != "agent" || c.Image != "registry.example.invalid/x/y:1.2.3@sha256:abc" {
		t.Errorf("name %q image %q: the image must be copied exactly", c.Name, c.Image)
	}
	if c.Command != nil || c.Args != nil || len(c.Env) != 0 || len(c.EnvFrom) != 0 || len(c.VolumeMounts) != 0 {
		t.Errorf("the entrypoint and environment must be untouched: command %v args %v env %v", c.Command, c.Args, c.Env)
	}
	if len(c.Ports) != 1 || c.Ports[0] != (corev1.ContainerPort{Name: "http", ContainerPort: 8080, Protocol: corev1.ProtocolTCP}) {
		t.Errorf("ports = %+v", c.Ports)
	}
	if !equalResources(c.Resources, a.Spec.Resources) {
		t.Errorf("resources %+v, want an exact copy of %+v (including example.com/gpu)", c.Resources, a.Spec.Resources)
	}
	cs := c.SecurityContext
	if cs == nil || cs.Privileged != nil || cs.AllowPrivilegeEscalation == nil || *cs.AllowPrivilegeEscalation ||
		cs.ReadOnlyRootFilesystem == nil || !*cs.ReadOnlyRootFilesystem || cs.RunAsNonRoot == nil || !*cs.RunAsNonRoot ||
		cs.Capabilities == nil || len(cs.Capabilities.Drop) != 1 || cs.Capabilities.Drop[0] != "ALL" || len(cs.Capabilities.Add) != 0 ||
		cs.SeccompProfile == nil || cs.SeccompProfile.Type != corev1.SeccompProfileTypeRuntimeDefault {
		t.Errorf("container securityContext = %+v", cs)
	}
	for _, port := range c.Ports {
		if port.HostPort != 0 {
			t.Error("a host port must never be set")
		}
	}
	// The generated object must not alias the Agent's resources.
	a.Spec.Resources.Limits[corev1.ResourceCPU] = resource.MustParse("9")
	if c.Resources.Limits.Cpu().String() != "500m" {
		t.Error("the Deployment's resources alias the Agent's")
	}
}

func equalResources(a, b corev1.ResourceRequirements) bool {
	eq := func(x, y corev1.ResourceList) bool {
		if len(x) != len(y) {
			return false
		}
		for k, v := range x {
			if w, ok := y[k]; !ok || v.Cmp(w) != 0 {
				return false
			}
		}
		return true
	}
	return eq(a.Requests, b.Requests) && eq(a.Limits, b.Limits)
}

func TestDesiredDeploymentKeepsAnExplicitZeroReplicaCount(t *testing.T) {
	d := DesiredDeployment(tenantUID("team-a", "t"), agentWith(ptr.To(int32(0)), "img:1", res("100m", "1Mi", "1", "1Mi")))
	if d.Spec.Replicas == nil || *d.Spec.Replicas != 0 {
		t.Errorf("replicas = %v, want an explicit 0", d.Spec.Replicas)
	}
}

func TestApplyDeploymentComparesOnlyManagedFieldsAndFlagsASelectorChange(t *testing.T) {
	tn, a := tenantUID("team-a", "t"), agentWith(nil, "img:1", res("100m", "128Mi", "500m", "256Mi"))
	desired := DesiredDeployment(tn, a)

	// What the API server adds on its own must not look like drift.
	live := DesiredDeployment(tn, a)
	live.Spec.Strategy = appsv1.DeploymentStrategy{Type: appsv1.RollingUpdateDeploymentStrategyType}
	live.Spec.RevisionHistoryLimit = ptr.To(int32(10))
	live.Spec.ProgressDeadlineSeconds = ptr.To(int32(600))
	live.Spec.Template.Spec.RestartPolicy = corev1.RestartPolicyAlways
	live.Spec.Template.Spec.DNSPolicy = corev1.DNSClusterFirst
	live.Spec.Template.Spec.TerminationGracePeriodSeconds = ptr.To(int64(30))
	live.Spec.Template.Spec.SchedulerName = "default-scheduler"
	live.Spec.Template.Spec.Containers[0].ImagePullPolicy = corev1.PullIfNotPresent
	live.Spec.Template.Spec.Containers[0].TerminationMessagePath = "/dev/termination-log"
	live.Annotations = map[string]string{"deployment.kubernetes.io/revision": "1"}
	if ch, blocked := applyDeployment(live, desired); ch || blocked != "" {
		t.Errorf("server defaults reported as drift: changed=%v blocked=%q", ch, blocked)
	}

	edits := map[string]func(*appsv1.Deployment){
		"replicas":      func(d *appsv1.Deployment) { d.Spec.Replicas = ptr.To(int32(9)) },
		"image":         func(d *appsv1.Deployment) { d.Spec.Template.Spec.Containers[0].Image = "evil:1" },
		"command added": func(d *appsv1.Deployment) { d.Spec.Template.Spec.Containers[0].Command = []string{"sh"} },
		"args added":    func(d *appsv1.Deployment) { d.Spec.Template.Spec.Containers[0].Args = []string{"-c"} },
		"env added": func(d *appsv1.Deployment) {
			d.Spec.Template.Spec.Containers[0].Env = []corev1.EnvVar{{Name: "K", Value: "v"}}
		},
		"privileged": func(d *appsv1.Deployment) {
			d.Spec.Template.Spec.Containers[0].SecurityContext.Privileged = ptr.To(true)
		},
		"root filesystem": func(d *appsv1.Deployment) {
			d.Spec.Template.Spec.Containers[0].SecurityContext.ReadOnlyRootFilesystem = ptr.To(false)
		},
		"capability added": func(d *appsv1.Deployment) {
			d.Spec.Template.Spec.Containers[0].SecurityContext.Capabilities.Add = []corev1.Capability{"NET_ADMIN"}
		},
		"host network": func(d *appsv1.Deployment) { d.Spec.Template.Spec.HostNetwork = true },
		"host pid":     func(d *appsv1.Deployment) { d.Spec.Template.Spec.HostPID = true },
		"hostPath volume": func(d *appsv1.Deployment) {
			d.Spec.Template.Spec.Volumes = []corev1.Volume{{Name: "h", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/"}}}}
		},
		"sidecar": func(d *appsv1.Deployment) {
			d.Spec.Template.Spec.Containers = append(d.Spec.Template.Spec.Containers, corev1.Container{Name: "x", Image: "y"})
		},
		"init container": func(d *appsv1.Deployment) {
			d.Spec.Template.Spec.InitContainers = []corev1.Container{{Name: "i", Image: "y"}}
		},
		"node selector": func(d *appsv1.Deployment) {
			d.Spec.Template.Spec.NodeSelector = map[string]string{"agentplane.io/pool": "system"}
		},
		"toleration":      func(d *appsv1.Deployment) { d.Spec.Template.Spec.Tolerations = nil },
		"service account": func(d *appsv1.Deployment) { d.Spec.Template.Spec.ServiceAccountName = "default" },
		"token automount": func(d *appsv1.Deployment) { d.Spec.Template.Spec.AutomountServiceAccountToken = ptr.To(true) },
		"resources": func(d *appsv1.Deployment) {
			d.Spec.Template.Spec.Containers[0].Resources.Limits[corev1.ResourceCPU] = resource.MustParse("64")
		},
		"pod seccomp":         func(d *appsv1.Deployment) { d.Spec.Template.Spec.SecurityContext.SeccompProfile = nil },
		"pod label removed":   func(d *appsv1.Deployment) { delete(d.Spec.Template.Labels, LabelAgentUID) },
		"container port":      func(d *appsv1.Deployment) { d.Spec.Template.Spec.Containers[0].Ports[0].ContainerPort = 9 },
		"container host port": func(d *appsv1.Deployment) { d.Spec.Template.Spec.Containers[0].Ports[0].HostPort = 80 },
	}
	for name, edit := range edits {
		d := DesiredDeployment(tn, a)
		d.Annotations = map[string]string{"keep": "me"}
		edit(d)
		changed, blocked := applyDeployment(d, desired)
		if !changed || blocked != "" {
			t.Errorf("%s: changed=%v blocked=%q, want a correction", name, changed, blocked)
			continue
		}
		if !deploymentMatches(d, desired) || d.Annotations["keep"] != "me" {
			t.Errorf("%s: not restored (or metadata lost): %+v", name, d.Spec.Template.Spec)
		}
	}

	sel := DesiredDeployment(tn, a)
	sel.Spec.Selector = &metav1.LabelSelector{MatchLabels: map[string]string{"app": "other"}}
	if ch, blocked := applyDeployment(sel, desired); ch || blocked == "" {
		t.Errorf("a changed selector cannot be updated: changed=%v blocked=%q", ch, blocked)
	}
}

func TestDesiredServiceIsClusterIPOnTCP8080SelectingOnlyThisAgentsPods(t *testing.T) {
	tn, a := tenantUID("team-a", "t-uid"), agentWith(nil, "img:1", res("100m", "1Mi", "1", "1Mi"))
	svc := DesiredService(tn, a)
	if svc.Name != "bot" || svc.Namespace != "team-a" || svc.Spec.Type != corev1.ServiceTypeClusterIP || svc.Spec.ClusterIP != "" {
		t.Errorf("service = %+v", svc.ObjectMeta)
	}
	if len(svc.Spec.Ports) != 1 {
		t.Fatalf("ports = %+v, want exactly one", svc.Spec.Ports)
	}
	p := svc.Spec.Ports[0]
	if p.Port != 8080 || p.TargetPort.IntValue() != 8080 || p.TargetPort.StrVal != "" || p.Protocol != corev1.ProtocolTCP || p.NodePort != 0 {
		t.Errorf("port = %+v, want TCP 8080 -> 8080", p)
	}
	if len(svc.Spec.Selector) != 4 || svc.Spec.Selector[LabelAgentUID] != "a-uid" || svc.Spec.Selector[LabelTenantUID] != "t-uid" {
		t.Errorf("selector = %v", svc.Spec.Selector)
	}
	// The selector matches this Agent's pod labels and no other Agent's.
	d := DesiredDeployment(tn, a)
	sel := labels.SelectorFromSet(svc.Spec.Selector)
	if !sel.Matches(labels.Set(d.Spec.Template.Labels)) {
		t.Error("the Service does not select its own Agent's Pods")
	}
	other := DesiredDeployment(tn, agentNamed("team-a", "other", "o-uid"))
	sameNameOtherUID := DesiredDeployment(tn, agentNamed("team-a", "bot", "newer-uid"))
	otherTenant := DesiredDeployment(tenantUID("team-b", "t2"), agentNamed("team-a", "bot", "a-uid"))
	for name, d := range map[string]*appsv1.Deployment{"another Agent": other, "a re-created Agent of the same name": sameNameOtherUID, "another Tenant": otherTenant} {
		if sel.Matches(labels.Set(d.Spec.Template.Labels)) {
			t.Errorf("the Service selects the Pods of %s", name)
		}
	}
}

func TestApplyServiceRestoresTypeSelectorAndPortsOnly(t *testing.T) {
	tn, a := tenantUID("team-a", "t"), agentWith(nil, "img:1", res("100m", "1Mi", "1", "1Mi"))
	desired := DesiredService(tn, a)
	live := DesiredService(tn, a)
	live.Spec.ClusterIP, live.Spec.ClusterIPs = "10.0.0.7", []string{"10.0.0.7"}
	live.Spec.SessionAffinity = corev1.ServiceAffinityNone
	if ch, _ := applyService(live, desired); ch {
		t.Error("server-assigned fields reported as drift")
	}
	edits := map[string]func(*corev1.Service){
		"type":        func(s *corev1.Service) { s.Spec.Type = corev1.ServiceTypeNodePort },
		"selector":    func(s *corev1.Service) { s.Spec.Selector = map[string]string{"app": "x"} },
		"port":        func(s *corev1.Service) { s.Spec.Ports[0].Port = 80 },
		"target port": func(s *corev1.Service) { s.Spec.Ports[0].TargetPort = intstr.FromInt32(22) },
		"protocol":    func(s *corev1.Service) { s.Spec.Ports[0].Protocol = corev1.ProtocolUDP },
		"extra port": func(s *corev1.Service) {
			s.Spec.Ports = append(s.Spec.Ports, corev1.ServicePort{Name: "ssh", Port: 22})
		},
		"node port":   func(s *corev1.Service) { s.Spec.Ports[0].NodePort = 30000 },
		"external ip": func(s *corev1.Service) { s.Spec.ExternalIPs = []string{"1.2.3.4"} },
	}
	for name, edit := range edits {
		s := DesiredService(tn, a)
		s.Spec.ClusterIP = "10.0.0.7"
		s.Annotations = map[string]string{"keep": "me"}
		edit(s)
		ch, blocked := applyService(s, desired)
		if !ch || blocked != "" || s.Spec.ClusterIP != "10.0.0.7" || s.Annotations["keep"] != "me" || len(s.Spec.Ports) != 1 || s.Spec.Type != corev1.ServiceTypeClusterIP || len(s.Spec.ExternalIPs) != 0 {
			t.Errorf("%s: changed=%v blocked=%q, not restored (or the cluster IP / metadata was lost): %+v", name, ch, blocked, s.Spec)
		}
	}
}

// --- update-conflict retry (P1-T3-F1) -----------------------------------------------------------------
//
// These tests drive ensureAgentChild against the controller-runtime fake client, which enforces
// resourceVersion on Update like the API server does (a stale write is a 409 Conflict). The envtest
// regression in internal/apitest does the same against a real API server.

type conflictRig struct {
	t       *testing.T
	c       client.Client // the controller's client: counts and intercepts
	base    client.Client // the other writers' client: not intercepted
	r       *AgentReconciler
	tn      *v1alpha1.Tenant
	a       *v1alpha1.Agent
	desired *appsv1.Deployment
	updates int
	gets    int
	creates int
	deletes int
	observe *appsv1.Deployment
}

// newConflictRig stores a Deployment of this Agent whose replicas drifted, and returns a reconciler whose
// Update calls run hook(attempt) first (attempt is 1-based): the hook plays "the other writer".
func newConflictRig(t *testing.T, hook func(rig *conflictRig, attempt int) error) *conflictRig {
	t.Helper()
	old := agentUpdateBackoff
	agentUpdateBackoff = wait.Backoff{Steps: 4, Duration: time.Millisecond, Factor: 1}
	t.Cleanup(func() { agentUpdateBackoff = old })

	rig := &conflictRig{t: t, tn: tenantUID("team-a", "t-uid"), a: agentWith(nil, "img:1", res("100m", "128Mi", "500m", "256Mi"))}
	rig.desired = DesiredDeployment(rig.tn, rig.a)
	drifted := DesiredDeployment(rig.tn, rig.a)
	drifted.Spec.Replicas = ptr.To(int32(7))
	base := fake.NewClientBuilder().WithScheme(clientgoscheme.Scheme).WithObjects(drifted).Build()
	rig.base = base
	rig.c = interceptor.NewClient(base, interceptor.Funcs{
		Get: func(ctx context.Context, cl client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			rig.gets++
			return cl.Get(ctx, key, obj, opts...)
		},
		Create: func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
			rig.creates++
			return cl.Create(ctx, obj, opts...)
		},
		Delete: func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
			rig.deletes++
			return cl.Delete(ctx, obj, opts...)
		},
		Update: func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
			rig.updates++
			if hook != nil {
				if err := hook(rig, rig.updates); err != nil {
					return err
				}
			}
			return cl.Update(ctx, obj, opts...)
		},
	})
	rig.r = &AgentReconciler{Client: rig.c}
	return rig
}

func (g *conflictRig) ensure() (agentOutcome, bool) {
	g.t.Helper()
	return ensureAgentChild(context.Background(), g.r, g.tn, g.a, "Deployment", g.desired, func() *appsv1.Deployment { return &appsv1.Deployment{} }, applyDeployment, func(d *appsv1.Deployment) { g.observe = d })
}

func (g *conflictRig) stored() *appsv1.Deployment {
	g.t.Helper()
	d := &appsv1.Deployment{}
	if err := g.base.Get(context.Background(), client.ObjectKeyFromObject(g.desired), d); err != nil {
		g.t.Fatal(err)
	}
	return d
}

// otherWriter changes the stored Deployment (as the Deployment controller does with its status), which
// bumps its resourceVersion so the controller's pending Update is stale.
func (g *conflictRig) otherWriter(mutate func(d *appsv1.Deployment)) error {
	d := g.stored()
	mutate(d)
	return g.base.Update(context.Background(), d)
}

// otherStatusWriter is otherWriter through the status subresource, which is how the Deployment controller writes.
func (g *conflictRig) otherStatusWriter(mutate func(d *appsv1.Deployment)) error {
	d := g.stored()
	mutate(d)
	return g.base.Status().Update(context.Background(), d)
}

func TestATransientUpdateConflictIsRetriedFromAFreshReadAndIsNotAnError(t *testing.T) {
	rig := newConflictRig(t, func(g *conflictRig, attempt int) error {
		if attempt == 1 {
			return g.otherStatusWriter(func(d *appsv1.Deployment) { d.Status.ObservedGeneration = 3 }) // the stand-in for another controller's status write
		}
		return nil
	})
	out, done := rig.ensure()
	if done || out != (agentOutcome{}) {
		t.Fatalf("a resolved conflict must not stop the pass or fail it: done=%v outcome=%+v", done, out)
	}
	if rig.updates != 2 || rig.gets != 2 {
		t.Errorf("updates=%d reads=%d, want 2 and 2: one stale write, then one fresh read and one good write", rig.updates, rig.gets)
	}
	got := rig.stored()
	if got.Spec.Replicas == nil || *got.Spec.Replicas != *rig.desired.Spec.Replicas {
		t.Errorf("replicas = %v, want the desired %d", got.Spec.Replicas, *rig.desired.Spec.Replicas)
	}
	if got.Status.ObservedGeneration != 3 {
		t.Errorf("the other writer's status (%d) must survive: the retry started from the fresh object", got.Status.ObservedGeneration)
	}
	if rig.observe == nil || rig.observe.ResourceVersion != got.ResourceVersion {
		t.Errorf("the pass must observe the latest object (rv %v), got %v", got.ResourceVersion, rig.observe)
	}
	if rig.creates != 0 || rig.deletes != 0 {
		t.Errorf("nothing may be created or deleted: creates=%d deletes=%d", rig.creates, rig.deletes)
	}
}

func TestAPersistentConflictStopsAtTheBoundAndStaysAVisibleFailure(t *testing.T) {
	rig := newConflictRig(t, func(g *conflictRig, attempt int) error {
		return apierrors.NewConflict(schema.GroupResource{Group: "apps", Resource: "deployments"}, "bot", errors.New("always"))
	})
	out, done := rig.ensure()
	if !done || out.reason != ReasonReconcileError || out.err == nil {
		t.Fatalf("outcome = %+v done=%v, want a visible ReconcileError", out, done)
	}
	if !apierrors.IsConflict(errors.Unwrap(out.err)) && !strings.Contains(out.message, "updating Deployment team-a/bot") {
		t.Errorf("message %q should say the update failed", out.message)
	}
	if rig.updates != agentUpdateBackoff.Steps {
		t.Errorf("updates = %d, want exactly the bound %d", rig.updates, agentUpdateBackoff.Steps)
	}
	if rig.gets != agentUpdateBackoff.Steps {
		t.Errorf("reads = %d, want one initial read plus one fresh read per retry (%d)", rig.gets, agentUpdateBackoff.Steps)
	}
}

func TestANonConflictUpdateErrorIsNotRetried(t *testing.T) {
	rig := newConflictRig(t, func(g *conflictRig, attempt int) error {
		return apierrors.NewForbidden(schema.GroupResource{Group: "apps", Resource: "deployments"}, "bot", errors.New("no"))
	})
	out, done := rig.ensure()
	if !done || out.reason != ReasonReconcileError || out.err == nil {
		t.Fatalf("outcome = %+v done=%v", out, done)
	}
	if rig.updates != 1 || rig.gets != 1 {
		t.Errorf("updates=%d reads=%d, want 1 and 1: no retry for anything but a conflict", rig.updates, rig.gets)
	}
}

func TestARetryRevalidatesOwnershipAndNeverWritesAForeignOrReplacedChild(t *testing.T) {
	cases := map[string]func(d *appsv1.Deployment){
		"labels changed to another Agent": func(d *appsv1.Deployment) { d.Labels[LabelAgentUID] = "someone-elses" },
		"controller reference removed":    func(d *appsv1.Deployment) { d.OwnerReferences = nil },
		"replaced by another Agent's":     func(d *appsv1.Deployment) { d.OwnerReferences[0].UID = "other-agent-uid" },
	}
	for name, mutate := range cases {
		t.Run(name, func(t *testing.T) {
			rig := newConflictRig(t, func(g *conflictRig, attempt int) error {
				return g.otherWriter(mutate)
			})
			out, done := rig.ensure()
			if !done || out.reason != ReasonOwnershipConflict || out.err != nil {
				t.Fatalf("outcome = %+v done=%v, want the ownership conflict (left untouched)", out, done)
			}
			if rig.updates != 1 {
				t.Errorf("updates = %d, want 1: the refreshed foreign object must not be written", rig.updates)
			}
			if got := rig.stored(); *got.Spec.Replicas != 7 {
				t.Errorf("the foreign object's spec was changed: replicas %d", *got.Spec.Replicas)
			}
			if rig.creates != 0 || rig.deletes != 0 {
				t.Errorf("never adopted, deleted or recreated: creates=%d deletes=%d", rig.creates, rig.deletes)
			}
		})
	}
}

func TestAChildThatDisappearsDuringTheRetryIsNotRecreatedByTheRetryPath(t *testing.T) {
	rig := newConflictRig(t, func(g *conflictRig, attempt int) error {
		if err := g.base.Delete(context.Background(), g.stored()); err != nil {
			return err
		}
		return apierrors.NewConflict(schema.GroupResource{Group: "apps", Resource: "deployments"}, "bot", errors.New("raced"))
	})
	out, done := rig.ensure()
	if !done || out.reason != ReasonReconcileError || out.err == nil || !strings.Contains(out.message, "re-reading Deployment") {
		t.Fatalf("outcome = %+v done=%v, want a visible re-read failure", out, done)
	}
	if rig.creates != 0 {
		t.Errorf("the retry path must not create: creates=%d (the next pass creates it)", rig.creates)
	}
	if rig.updates != 1 {
		t.Errorf("updates = %d, want 1", rig.updates)
	}
}

func TestAConflictWhoseWinnerAlreadyCorrectedTheChildCountsAsSuccessWithoutAnotherWrite(t *testing.T) {
	rig := newConflictRig(t, func(g *conflictRig, attempt int) error {
		return g.otherWriter(func(d *appsv1.Deployment) { d.Spec.Replicas = g.desired.Spec.Replicas })
	})
	out, done := rig.ensure()
	if done || out != (agentOutcome{}) {
		t.Fatalf("outcome = %+v done=%v, want success", out, done)
	}
	if rig.updates != 1 {
		t.Errorf("updates = %d, want 1: nothing is written when the fresh object already matches", rig.updates)
	}
	if rig.observe == nil || *rig.observe.Spec.Replicas != *rig.desired.Spec.Replicas {
		t.Errorf("the pass must observe the corrected object, got %+v", rig.observe)
	}
}

func TestARefreshedChildWithADifferentSelectorIsRefusedNotWritten(t *testing.T) {
	rig := newConflictRig(t, func(g *conflictRig, attempt int) error {
		return g.otherWriter(func(d *appsv1.Deployment) {
			d.Spec.Selector = &metav1.LabelSelector{MatchLabels: map[string]string{"app": "different"}}
		})
	})
	out, done := rig.ensure()
	if !done || out.reason != ReasonImmutableField || out.err != nil {
		t.Fatalf("outcome = %+v done=%v, want the immutable-field refusal", out, done)
	}
	if rig.updates != 1 || rig.creates != 0 || rig.deletes != 0 {
		t.Errorf("updates=%d creates=%d deletes=%d, want 1, 0, 0", rig.updates, rig.creates, rig.deletes)
	}
	if got := rig.stored(); got.Spec.Selector.MatchLabels["app"] != "different" || *got.Spec.Replicas != 7 {
		t.Errorf("the refreshed object was modified: %+v", got.Spec)
	}
}

func TestAnAlreadyCorrectChildIsNeverUpdated(t *testing.T) {
	rig := newConflictRig(t, nil)
	if err := rig.otherWriter(func(d *appsv1.Deployment) { d.Spec.Replicas = rig.desired.Spec.Replicas }); err != nil {
		t.Fatal(err)
	}
	out, done := rig.ensure()
	if done || out != (agentOutcome{}) || rig.updates != 0 {
		t.Errorf("outcome=%+v done=%v updates=%d, want a no-op", out, done, rig.updates)
	}
}
