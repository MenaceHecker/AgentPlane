package apitest

import (
	"context"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

func getService(c client.Client, ns, name string) (*corev1.Service, error) {
	var svc corev1.Service
	err := c.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: name}, &svc)
	return &svc, err
}

func mustService(t *testing.T, c client.Client, ns, name string) *corev1.Service {
	t.Helper()
	svc, err := getService(c, ns, name)
	if err != nil {
		t.Fatalf("getting Service %s/%s: %v", ns, name, err)
	}
	return svc
}

func requireServiceShape(t *testing.T, svc *corev1.Service) {
	t.Helper()
	if svc.Spec.Type != corev1.ServiceTypeClusterIP {
		t.Errorf("type = %s, want ClusterIP", svc.Spec.Type)
	}
	if len(svc.Spec.Ports) != 1 {
		t.Fatalf("ports = %+v, want exactly one", svc.Spec.Ports)
	}
	p := svc.Spec.Ports[0]
	if p.Port != 8080 || p.TargetPort != intstr.FromInt32(8080) || p.Protocol != corev1.ProtocolTCP || p.NodePort != 0 {
		t.Errorf("port = %+v, want TCP 8080 -> 8080", p)
	}
	if len(svc.Spec.ExternalIPs) != 0 {
		t.Errorf("externalIPs = %v", svc.Spec.ExternalIPs)
	}
}

func TestAgentServiceIsClusterIPOnTCP8080AndSelectsOnlyThisAgentsPods(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	a1 := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	a2 := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	r := agentRec(c)
	mustAgentReconcile(t, r, tn.Name, a1.Name)
	mustAgentReconcile(t, r, tn.Name, a2.Name)

	svc1, svc2 := mustService(t, c, tn.Name, a1.Name), mustService(t, c, tn.Name, a2.Name)
	requireAgentOwned(t, svc1, tn, a1)
	requireServiceShape(t, svc1)
	if svc1.Spec.ClusterIP == "" || svc1.Spec.ClusterIP == svc2.Spec.ClusterIP {
		t.Errorf("each Service gets its own cluster IP: %q %q", svc1.Spec.ClusterIP, svc2.Spec.ClusterIP)
	}
	podLabels := func(name string) labels.Set { return mustDeployment(t, c, tn.Name, name).Spec.Template.Labels }
	if !labels.SelectorFromSet(svc1.Spec.Selector).Matches(podLabels(a1.Name)) {
		t.Error("the Service does not select its own Agent's Pods")
	}
	if labels.SelectorFromSet(svc1.Spec.Selector).Matches(podLabels(a2.Name)) || labels.SelectorFromSet(svc2.Spec.Selector).Matches(podLabels(a1.Name)) {
		t.Error("a Service selects another Agent's Pods")
	}
	// The container declares the port the Service targets.
	if p := mustDeployment(t, c, tn.Name, a1.Name).Spec.Template.Spec.Containers[0].Ports[0]; p.ContainerPort != 8080 || p.Name != "http" {
		t.Errorf("container port = %+v", p)
	}
}

func TestAgentServiceUnchangedPassesWriteNothingAndDriftIsCorrected(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	r := agentRec(c)
	mustAgentReconcile(t, r, tn.Name, a.Name)
	first := mustService(t, c, tn.Name, a.Name)
	for i := 0; i < 3; i++ {
		mustAgentReconcile(t, r, tn.Name, a.Name)
	}
	if got := mustService(t, c, tn.Name, a.Name).ResourceVersion; got != first.ResourceVersion {
		t.Errorf("Service resourceVersion %s -> %s on unchanged reconciles", first.ResourceVersion, got)
	}

	svc := mustService(t, c, tn.Name, a.Name)
	svc.Annotations = map[string]string{"note": "kept"}
	svc.Spec.Selector = map[string]string{"app": "elsewhere"}
	svc.Spec.Ports = []corev1.ServicePort{{Name: "http", Protocol: corev1.ProtocolTCP, Port: 80, TargetPort: intstr.FromInt32(9090)}, {Name: "ssh", Protocol: corev1.ProtocolTCP, Port: 22, TargetPort: intstr.FromInt32(22)}}
	svc.Spec.ExternalIPs = []string{"203.0.113.9"}
	if err := c.Update(context.Background(), svc); err != nil {
		t.Fatalf("the API server rejected the drift fixture: %v", err)
	}
	mustAgentReconcile(t, r, tn.Name, a.Name)
	got := mustService(t, c, tn.Name, a.Name)
	requireServiceShape(t, got)
	for k, v := range controller.AgentLabels(tn, a) {
		if got.Spec.Selector[k] != v {
			t.Errorf("selector %v does not hold %s=%s", got.Spec.Selector, k, v)
		}
	}
	if got.Spec.ClusterIP != first.Spec.ClusterIP || got.Annotations["note"] != "kept" {
		t.Errorf("the cluster IP (%s -> %s) or foreign metadata changed: %v", first.Spec.ClusterIP, got.Spec.ClusterIP, got.Annotations)
	}

	if err := c.Delete(context.Background(), got); err != nil {
		t.Fatal(err)
	}
	mustAgentReconcile(t, r, tn.Name, a.Name)
	requireAgentOwned(t, mustService(t, c, tn.Name, a.Name), tn, a)
}

func TestAgentServiceNeverAdoptsOrChangesAForeignOneWithTheSameName(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	cases := map[string]func(tn *v1alpha1.Tenant, a *v1alpha1.Agent, sv *corev1.Service){
		"no labels and no owner": func(*v1alpha1.Tenant, *v1alpha1.Agent, *corev1.Service) {},
		"all labels but no controller reference": func(tn *v1alpha1.Tenant, a *v1alpha1.Agent, sv *corev1.Service) {
			sv.Labels = controller.AgentLabels(tn, a)
		},
		"a stale Agent uid in the reference": func(tn *v1alpha1.Tenant, a *v1alpha1.Agent, sv *corev1.Service) {
			sv.Labels = controller.AgentLabels(tn, a)
			sv.OwnerReferences = []metav1.OwnerReference{{APIVersion: v1alpha1.GroupVersion.String(), Kind: "Agent", Name: a.Name, UID: "33333333-3333-3333-3333-333333333333", Controller: ptr.To(true)}}
		},
	}
	for what, mk := range cases {
		t.Run(what, func(t *testing.T) {
			defer guard(t)
			tn := s.tenantNS(t, c)
			a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
			foreign := &corev1.Service{
				ObjectMeta: metav1.ObjectMeta{Name: a.Name, Namespace: tn.Name, Annotations: map[string]string{"owner": "someone-else"}},
				Spec:       corev1.ServiceSpec{Selector: map[string]string{"app": "foreign"}, Ports: []corev1.ServicePort{{Name: "x", Port: 9999, Protocol: corev1.ProtocolTCP, TargetPort: intstr.FromInt32(9999)}}},
			}
			mk(tn, a, foreign)
			if err := c.Create(context.Background(), foreign); err != nil {
				t.Fatal(err)
			}
			before := mustService(t, c, tn.Name, a.Name)
			res, err := agentRec(c).Reconcile(context.Background(), agentReq(tn.Name, a.Name))
			if err != nil || res.RequeueAfter == 0 {
				t.Fatalf("a conflict is reported and re-checked later, got %+v, %v", res, err)
			}
			after := mustService(t, c, tn.Name, a.Name)
			if after.ResourceVersion != before.ResourceVersion || after.Spec.Ports[0].Port != 9999 || after.Spec.Selector["app"] != "foreign" || after.Annotations["owner"] != "someone-else" {
				t.Errorf("the foreign Service was modified: %+v", after.Spec)
			}
		})
	}
}

func TestAgentNoChildIsCreatedAfterAForeignChildStopsThePass(t *testing.T) {
	defer guard(t)
	s := need(t)
	c := s.typedClient(t)
	tn := s.tenantNS(t, c)
	a := s.agentFixture(t, c, tn.Name, validAgent(s.unique("agent")))
	// A foreign ServiceAccount is applied first: the pass stops there and creates nothing after it.
	foreign := &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: a.Name, Namespace: tn.Name}}
	if err := c.Create(context.Background(), foreign); err != nil {
		t.Fatal(err)
	}
	mustAgentReconcile(t, agentRec(c), tn.Name, a.Name)
	requireNoDeployment(t, c, tn.Name, a.Name)
	if _, err := getService(c, tn.Name, a.Name); err == nil {
		t.Error("a Service was created although an earlier child is a conflict")
	}
}
