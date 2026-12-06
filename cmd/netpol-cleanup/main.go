// Command netpol-cleanup performs one UID-preconditioned delete of an owned P1-T8 fixture.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"os"
	"time"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/clientcmd"
)

const (
	contextName = "kind-agentplane-p1-netpol"
	runLabel    = "agentplane.io/p1-t8-run"
)

type target struct {
	kind       string
	namespace  string
	name       string
	uid        string
	runID      string
	tenantName string
	tenantUID  string
}

type resource struct {
	gvr        schema.GroupVersionResource
	namespaced bool
}

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "netpol-cleanup:", err)
		os.Exit(1)
	}
}

func run(args []string) error {
	fs := flag.NewFlagSet("netpol-cleanup", flag.ContinueOnError)
	kubeconfig := fs.String("kubeconfig", "", "private kubeconfig path (required)")
	contextFlag := fs.String("context", "", "must be kind-agentplane-p1-netpol")
	kind := fs.String("kind", "", "one of Tenant, Namespace, Pod, NetworkPolicy")
	namespace := fs.String("namespace", "", "object namespace (empty only for Tenant and Namespace)")
	name := fs.String("name", "", "exact object name")
	uid := fs.String("uid", "", "recorded creation UID")
	runID := fs.String("run-id", "", "fixture run label value")
	tenantName := fs.String("tenant-name", "", "expected Tenant name for owned namespace/pod/policy")
	tenantUID := fs.String("tenant-uid", "", "recorded Tenant UID")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if fs.NArg() != 0 {
		return errors.New("unexpected positional arguments")
	}
	t := target{kind: *kind, namespace: *namespace, name: *name, uid: *uid, runID: *runID, tenantName: *tenantName, tenantUID: *tenantUID}
	if err := t.validate(); err != nil {
		return err
	}
	cfg, err := explicitConfig(*kubeconfig, *contextFlag)
	if err != nil {
		return err
	}
	client, err := dynamic.NewForConfig(cfg)
	if err != nil {
		return fmt.Errorf("create dynamic client: %w", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if err := deleteFixture(ctx, client, t); err != nil {
		return err
	}
	fmt.Printf("DELETED %s %s UID %s\n", t.kind, t.objectPath(), t.uid)
	return nil
}

func (t target) validate() error {
	if t.name == "" || t.uid == "" || t.runID == "" {
		return errors.New("kind, name, recorded uid, and run-id are required")
	}
	if len(validation.IsValidLabelValue(t.runID)) != 0 {
		return errors.New("run-id must be a Kubernetes label value")
	}
	if (t.tenantName == "") != (t.tenantUID == "") {
		return errors.New("tenant-name and tenant-uid must be supplied together")
	}
	switch t.kind {
	case "Tenant", "Namespace":
		if t.namespace != "" {
			return fmt.Errorf("%s is cluster-scoped; namespace must be empty", t.kind)
		}
	case "Pod", "NetworkPolicy":
		if t.namespace == "" {
			return fmt.Errorf("%s requires a namespace", t.kind)
		}
	default:
		return fmt.Errorf("unsupported kind %q; allowed: Tenant, Namespace, Pod, NetworkPolicy", t.kind)
	}
	if t.kind == "Tenant" && t.tenantName != "" {
		return errors.New("Tenant cleanup uses only the Tenant run label and recorded UID")
	}
	if t.kind == "NetworkPolicy" && (t.tenantName == "" || t.name != controller.NetworkPolicyName) {
		return errors.New("NetworkPolicy cleanup requires the Tenant markers and exact controller policy name")
	}
	if (t.kind == "NetworkPolicy" || t.kind == "Pod") && t.tenantName != "" && t.namespace != t.tenantName {
		return fmt.Errorf("%s namespace must equal the recorded Tenant name", t.kind)
	}
	if t.kind == "Namespace" && t.tenantName == "" {
		// The only non-Tenant namespace this helper can delete is the run-owned control namespace.
		return nil
	}
	if t.kind == "Namespace" && t.name != t.tenantName {
		return errors.New("Tenant namespace name must equal the recorded Tenant name")
	}
	return nil
}

func (t target) objectPath() string {
	if t.namespace == "" {
		return t.name
	}
	return t.namespace + "/" + t.name
}

func resourceFor(kind string) (resource, error) {
	switch kind {
	case "Tenant":
		return resource{gvr: v1alpha1.GroupVersion.WithResource("tenants")}, nil
	case "Namespace":
		return resource{gvr: schema.GroupVersionResource{Version: "v1", Resource: "namespaces"}}, nil
	case "Pod":
		return resource{gvr: schema.GroupVersionResource{Version: "v1", Resource: "pods"}, namespaced: true}, nil
	case "NetworkPolicy":
		return resource{gvr: schema.GroupVersionResource{Group: "networking.k8s.io", Version: "v1", Resource: "networkpolicies"}, namespaced: true}, nil
	default:
		return resource{}, fmt.Errorf("unsupported kind %q", kind)
	}
}

func deleteFixture(ctx context.Context, client dynamic.Interface, t target) error {
	r, err := resourceFor(t.kind)
	if err != nil {
		return err
	}
	var resourceClient dynamic.ResourceInterface
	if r.namespaced {
		resourceClient = client.Resource(r.gvr).Namespace(t.namespace)
	} else {
		resourceClient = client.Resource(r.gvr)
	}
	obj, err := resourceClient.Get(ctx, t.name, metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("read %s before cleanup: %w", t.kind, err)
	}
	if string(obj.GetUID()) != t.uid {
		return fmt.Errorf("refusing cleanup: %s %s UID %q does not match recorded UID %q", t.kind, t.objectPath(), obj.GetUID(), t.uid)
	}
	if err := verifyMarkers(t, obj.GetLabels()); err != nil {
		return fmt.Errorf("refusing cleanup: %w", err)
	}
	uid := types.UID(t.uid)
	propagation := metav1.DeletePropagationBackground
	err = resourceClient.Delete(ctx, t.name, metav1.DeleteOptions{
		PropagationPolicy: &propagation,
		Preconditions:     &metav1.Preconditions{UID: &uid},
	})
	if apierrors.IsNotFound(err) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("delete %s with UID precondition: %w", t.kind, err)
	}
	return nil
}

func verifyMarkers(t target, labels map[string]string) error {
	if t.kind == "NetworkPolicy" || (t.kind == "Namespace" && t.tenantName != "") {
		if labels[controller.LabelTenant] != t.tenantName || labels[controller.LabelTenantUID] != t.tenantUID {
			return fmt.Errorf("%s %s lacks the expected Tenant name/UID labels", t.kind, t.objectPath())
		}
		return nil
	}
	if t.tenantName != "" && (labels[controller.LabelTenant] != t.tenantName || labels[controller.LabelTenantUID] != t.tenantUID) {
		return fmt.Errorf("%s %s lacks the expected Tenant name/UID labels", t.kind, t.objectPath())
	}
	if labels[runLabel] != t.runID {
		return fmt.Errorf("%s %s does not carry the expected run label", t.kind, t.objectPath())
	}
	return nil
}

func explicitConfig(path, context string) (*rest.Config, error) {
	if path == "" {
		return nil, errors.New("--kubeconfig is required; ambient/default config is never discovered")
	}
	if context != contextName {
		return nil, fmt.Errorf("--context must be exactly %q", contextName)
	}
	raw, err := clientcmd.LoadFromFile(path)
	if err != nil {
		return nil, fmt.Errorf("load explicit kubeconfig: %w", err)
	}
	if raw.CurrentContext != contextName || len(raw.Contexts) != 1 || len(raw.Clusters) != 1 || len(raw.AuthInfos) != 1 {
		return nil, errors.New("kubeconfig must contain only the authorized cluster and its current context")
	}
	ctx := raw.Contexts[contextName]
	if ctx == nil || raw.Clusters[ctx.Cluster] == nil || raw.AuthInfos[ctx.AuthInfo] == nil {
		return nil, errors.New("authorized context must reference its explicit cluster and user")
	}
	if raw.AuthInfos[ctx.AuthInfo].Exec != nil || raw.AuthInfos[ctx.AuthInfo].AuthProvider != nil {
		return nil, errors.New("exec and auth-provider kubeconfig plugins are not permitted")
	}
	cfg, err := clientcmd.NewNonInteractiveClientConfig(*raw, contextName, &clientcmd.ConfigOverrides{}, nil).ClientConfig()
	if err != nil {
		return nil, fmt.Errorf("build config for authorized context: %w", err)
	}
	return cfg, nil
}
