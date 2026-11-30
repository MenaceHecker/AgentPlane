package controller

import (
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"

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
