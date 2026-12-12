package main

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/dynamic/fake"
	clienttesting "k8s.io/client-go/testing"
	"k8s.io/client-go/tools/clientcmd"
	clientcmdapi "k8s.io/client-go/tools/clientcmd/api"

	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

func TestResourceForAllowsOnlyPlannedKindsAndScopes(t *testing.T) {
	want := map[string]struct {
		resource   string
		namespaced bool
	}{
		"Tenant":        {resource: "tenants"},
		"Namespace":     {resource: "namespaces"},
		"Pod":           {resource: "pods", namespaced: true},
		"NetworkPolicy": {resource: "networkpolicies", namespaced: true},
	}
	for kind, expected := range want {
		got, err := resourceFor(kind)
		if err != nil || got.gvr.Resource != expected.resource || got.namespaced != expected.namespaced {
			t.Errorf("resourceFor(%q) = %+v, %v; want resource %q namespaced=%v", kind, got, err, expected.resource, expected.namespaced)
		}
	}
	if _, err := resourceFor("Deployment"); err == nil {
		t.Fatal("Deployment must not be deletable by this helper")
	}
}

func TestDeleteFixtureSendsRecordedUIDPreconditionAfterMarkerRead(t *testing.T) {
	obj := fixtureObject("Pod", "probe-a", "tenant-a", "pod-uid", map[string]string{
		runLabel: "run-123", controller.LabelTenant: "tenant-a", controller.LabelTenantUID: "tenant-uid",
	})
	client := fake.NewSimpleDynamicClient(runtime.NewScheme(), obj)
	var deleted bool
	client.PrependReactor("delete", "pods", func(action clienttesting.Action) (bool, runtime.Object, error) {
		deleteAction, ok := action.(clienttesting.DeleteAction)
		if !ok {
			t.Fatalf("delete action type %T", action)
		}
		options := deleteAction.GetDeleteOptions()
		if options.Preconditions == nil || options.Preconditions.UID == nil || *options.Preconditions.UID != "pod-uid" {
			t.Fatalf("delete precondition = %+v, want recorded UID pod-uid", options.Preconditions)
		}
		if options.PropagationPolicy == nil || *options.PropagationPolicy != metav1.DeletePropagationBackground {
			t.Fatalf("propagation = %v, want Background", options.PropagationPolicy)
		}
		deleted = true
		return true, nil, nil
	})
	target := target{kind: "Pod", namespace: "tenant-a", name: "probe-a", uid: "pod-uid", runID: "run-123", tenantName: "tenant-a", tenantUID: "tenant-uid"}
	if err := deleteFixture(context.Background(), client, target); err != nil {
		t.Fatal(err)
	}
	if !deleted {
		t.Fatal("expected the allowlisted object to be deleted")
	}
}

func TestDeleteFixtureRefusesUIDOrMarkerMismatchWithoutDelete(t *testing.T) {
	for _, tc := range []struct {
		name      string
		objectUID string
		labels    map[string]string
	}{
		{name: "replacement UID", objectUID: "replacement-uid", labels: map[string]string{runLabel: "run-123"}},
		{name: "foreign run label", objectUID: "pod-uid", labels: map[string]string{runLabel: "other-run"}},
		{name: "foreign Tenant labels", objectUID: "pod-uid", labels: map[string]string{runLabel: "run-123", controller.LabelTenant: "other", controller.LabelTenantUID: "tenant-uid"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			obj := fixtureObject("Pod", "probe-a", "tenant-a", tc.objectUID, tc.labels)
			client := fake.NewSimpleDynamicClient(runtime.NewScheme(), obj)
			deleted := false
			client.PrependReactor("delete", "pods", func(action clienttesting.Action) (bool, runtime.Object, error) {
				deleted = true
				return true, nil, nil
			})
			target := target{kind: "Pod", namespace: "tenant-a", name: "probe-a", uid: "pod-uid", runID: "run-123", tenantName: "tenant-a", tenantUID: "tenant-uid"}
			if err := deleteFixture(context.Background(), client, target); err == nil {
				t.Fatal("expected refusal")
			}
			if deleted {
				t.Fatal("refusal must happen before DELETE")
			}
		})
	}
}

func TestNetworkPolicyCleanupRequiresControllerTenantMarkers(t *testing.T) {
	obj := fixtureObject("NetworkPolicy", controller.NetworkPolicyName, "tenant-a", "np-uid", map[string]string{
		controller.LabelTenant: "other", controller.LabelTenantUID: "tenant-uid",
	})
	client := fake.NewSimpleDynamicClient(runtime.NewScheme(), obj)
	deleted := false
	client.PrependReactor("delete", "networkpolicies", func(action clienttesting.Action) (bool, runtime.Object, error) {
		deleted = true
		return true, nil, nil
	})
	target := target{kind: "NetworkPolicy", namespace: "tenant-a", name: controller.NetworkPolicyName, uid: "np-uid", runID: "run-123", tenantName: "tenant-a", tenantUID: "tenant-uid"}
	if err := deleteFixture(context.Background(), client, target); err == nil {
		t.Fatal("expected marker refusal")
	}
	if deleted {
		t.Fatal("foreign policy must not receive DELETE")
	}
}

func TestExplicitConfigUsesOnlyNamedPrivateKubeconfig(t *testing.T) {
	path := writeKubeconfig(t, contextName)
	t.Setenv("KUBECONFIG", filepath.Join(t.TempDir(), "ambient-must-not-exist"))
	cfg, err := explicitConfig(path, contextName)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Host != "https://127.0.0.1:6443" {
		t.Fatalf("host = %q, ambient config may have been consulted", cfg.Host)
	}
}

func TestExplicitConfigRefusesWrongContextAndMultipleContexts(t *testing.T) {
	path := writeKubeconfig(t, "kind-other")
	if _, err := explicitConfig(path, contextName); err == nil {
		t.Fatal("wrong current context must be refused")
	}
	config, err := clientcmd.LoadFromFile(path)
	if err != nil {
		t.Fatal(err)
	}
	config.Contexts["other"] = config.Contexts[contextName]
	config.Contexts[contextName] = &clientcmdapi.Context{Cluster: "cluster", AuthInfo: "user"}
	if err := clientcmd.WriteToFile(*config, path); err != nil {
		t.Fatal(err)
	}
	if _, err := explicitConfig(path, contextName); err == nil {
		t.Fatal("multiple contexts must be refused")
	}
}

func TestTargetValidationRejectsUnplannedScope(t *testing.T) {
	for _, target := range []target{
		{kind: "Deployment", name: "x", uid: "u", runID: "r"},
		{kind: "Tenant", namespace: "ns", name: "x", uid: "u", runID: "r"},
		{kind: "Pod", name: "x", uid: "u", runID: "r"},
		{kind: "NetworkPolicy", namespace: "ns", name: "other", uid: "u", runID: "r", tenantName: "ns", tenantUID: "t"},
		{kind: "Namespace", name: "other", uid: "u", runID: "r", tenantName: "tenant", tenantUID: "t"},
	} {
		if err := target.validate(); err == nil {
			t.Errorf("unexpectedly accepted %+v", target)
		}
	}
}

func fixtureObject(kind, name, namespace, uid string, labels map[string]string) *unstructured.Unstructured {
	obj := &unstructured.Unstructured{Object: map[string]interface{}{}}
	obj.SetKind(kind)
	switch kind {
	case "NetworkPolicy":
		obj.SetAPIVersion("networking.k8s.io/v1")
	case "Tenant":
		obj.SetAPIVersion("agentplane.io/v1alpha1")
	default:
		obj.SetAPIVersion("v1")
	}
	obj.SetName(name)
	obj.SetNamespace(namespace)
	obj.SetUID(types.UID(uid))
	obj.SetLabels(labels)
	return obj
}

func writeKubeconfig(t *testing.T, current string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "private.kubeconfig")
	config := &clientcmdapi.Config{
		Clusters:       map[string]*clientcmdapi.Cluster{"cluster": {Server: "https://127.0.0.1:6443"}},
		AuthInfos:      map[string]*clientcmdapi.AuthInfo{"user": {Token: "test-token"}},
		Contexts:       map[string]*clientcmdapi.Context{contextName: {Cluster: "cluster", AuthInfo: "user"}},
		CurrentContext: contextName,
	}
	if current != contextName {
		config.Contexts[current] = &clientcmdapi.Context{Cluster: "cluster", AuthInfo: "user"}
		config.CurrentContext = current
	}
	if err := clientcmd.WriteToFile(*config, path); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(path, 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}
