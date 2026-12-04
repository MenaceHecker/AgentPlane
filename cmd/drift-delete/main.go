// Command drift-delete deletes ONE P1-T6 fixture object, and only if it is exactly the object the drift
// harness created: the DELETE request itself carries a UID precondition, so the API server rejects it
// (409 Conflict) if a same-name replacement stands where the object was. kubectl cannot send that
// precondition (it has no flag for it, and `kubectl delete --raw` takes only a URI), which is why this
// helper exists.
//
//	drift-delete --kubeconfig FILE --context kind-agentplane-p1 --kind Agent|ConfigMap|Tenant \
//	             --name NAME [--namespace NS] --uid UID
//
// It does one thing and nothing else:
//   - the kind must be one of three (Agent, ConfigMap, Tenant); there is no generic resource mode;
//   - the kubeconfig is the explicit file given (never $KUBECONFIG or the default file) and the context must
//     be exactly kind-agentplane-p1;
//   - it sends one DELETE with metav1.DeleteOptions{Preconditions: &metav1.Preconditions{UID: &uid}} and
//     background propagation, without waiting; it never reads, lists, creates, patches or deletes anything else;
//   - it never forces anything and never touches a finalizer.
//
// Exit status: 0 deleted, or the object is already absent (NotFound is successful cleanup); 1 any other
// error; 2 usage; 3 the UID precondition failed (a replacement, or any object that is not the recorded
// one, stands there; nothing was deleted).
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"time"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/clientcmd"
)

// Context is the only context the helper accepts.
const Context = "kind-agentplane-p1"

const (
	exitOK           = 0
	exitError        = 1
	exitUsage        = 2
	exitPrecondition = 3

	requestTimeout = 30 * time.Second
)

// target is one allowlisted kind.
type target struct {
	gvr        schema.GroupVersionResource
	namespaced bool
}

// Allowlist is the complete set of kinds the helper may delete.
var Allowlist = map[string]target{
	"Agent":     {gvr: schema.GroupVersionResource{Group: "agentplane.io", Version: "v1alpha1", Resource: "agents"}, namespaced: true},
	"ConfigMap": {gvr: schema.GroupVersionResource{Group: "", Version: "v1", Resource: "configmaps"}, namespaced: true},
	"Tenant":    {gvr: schema.GroupVersionResource{Group: "agentplane.io", Version: "v1alpha1", Resource: "tenants"}, namespaced: false},
}

// Request is a validated deletion request.
type Request struct {
	Kubeconfig, Context, Kind, Namespace, Name, UID string
}

// ClientFactory builds the dynamic client for an explicit kubeconfig and context. Tests replace it.
type ClientFactory func(kubeconfig, context string) (dynamic.Interface, error)

// ExplicitRESTConfig loads ONLY the given kubeconfig file and context: ExplicitPath disables $KUBECONFIG and the
// default file, and the context is set explicitly, so the user's current context is never consulted.
func ExplicitRESTConfig(kubeconfig, kubeContext string) (*rest.Config, error) {
	rules := &clientcmd.ClientConfigLoadingRules{ExplicitPath: kubeconfig}
	cfg, err := clientcmd.NewNonInteractiveDeferredLoadingClientConfig(rules, &clientcmd.ConfigOverrides{CurrentContext: kubeContext}).ClientConfig()
	if err != nil {
		return nil, fmt.Errorf("loading %s with context %s: %w", kubeconfig, kubeContext, err)
	}
	cfg.Timeout = requestTimeout
	return cfg, nil
}

// ExplicitClient is the production ClientFactory: a dynamic client for ExplicitRESTConfig.
func ExplicitClient(kubeconfig, kubeContext string) (dynamic.Interface, error) {
	cfg, err := ExplicitRESTConfig(kubeconfig, kubeContext)
	if err != nil {
		return nil, err
	}
	return dynamic.NewForConfig(cfg)
}

// Parse validates the arguments. A request that is incomplete, names another context or kind, or has a
// namespace where none belongs is refused before any client exists.
func Parse(args []string, errw io.Writer) (*Request, error) {
	fs := flag.NewFlagSet("drift-delete", flag.ContinueOnError)
	fs.SetOutput(errw)
	r := &Request{}
	fs.StringVar(&r.Kubeconfig, "kubeconfig", "", "the explicit private kubeconfig file (required)")
	fs.StringVar(&r.Context, "context", "", "the kubeconfig context; must be exactly "+Context)
	fs.StringVar(&r.Kind, "kind", "", "Agent, ConfigMap or Tenant")
	fs.StringVar(&r.Namespace, "namespace", "", "the namespace (Agent and ConfigMap only)")
	fs.StringVar(&r.Name, "name", "", "the object name")
	fs.StringVar(&r.UID, "uid", "", "the UID recorded when the object was created (required)")
	if err := fs.Parse(args); err != nil {
		return nil, err
	}
	if fs.NArg() != 0 {
		return nil, fmt.Errorf("unexpected arguments %q", fs.Args())
	}
	t, ok := Allowlist[r.Kind]
	switch {
	case r.Kubeconfig == "":
		return nil, errors.New("--kubeconfig is required: the helper never uses $KUBECONFIG or the default file")
	case r.Context != Context:
		return nil, fmt.Errorf("--context must be exactly %q (got %q)", Context, r.Context)
	case !ok:
		return nil, fmt.Errorf("--kind %q is not allowed; only Agent, ConfigMap and Tenant", r.Kind)
	case r.Name == "":
		return nil, errors.New("--name is required")
	case r.UID == "":
		return nil, errors.New("--uid is required: the delete is only ever sent with a UID precondition")
	case t.namespaced && r.Namespace == "":
		return nil, fmt.Errorf("--namespace is required for %s", r.Kind)
	case !t.namespaced && r.Namespace != "":
		return nil, fmt.Errorf("%s is cluster-scoped: --namespace must not be given", r.Kind)
	}
	return r, nil
}

// Delete sends the one allowed request. It returns the exit status.
func Delete(ctx context.Context, c dynamic.Interface, r *Request, out, errw io.Writer) int {
	t := Allowlist[r.Kind]
	uid := types.UID(r.UID)
	background := metav1.DeletePropagationBackground
	opts := metav1.DeleteOptions{Preconditions: &metav1.Preconditions{UID: &uid}, PropagationPolicy: &background}
	var err error
	if t.namespaced {
		err = c.Resource(t.gvr).Namespace(r.Namespace).Delete(ctx, r.Name, opts)
	} else {
		err = c.Resource(t.gvr).Delete(ctx, r.Name, opts)
	}
	switch {
	case err == nil:
		_, _ = fmt.Fprintf(out, "deleted %s %s (uid %s)\n", r.Kind, r.Name, r.UID)
		return exitOK
	case apierrors.IsNotFound(err):
		_, _ = fmt.Fprintf(out, "absent %s %s\n", r.Kind, r.Name)
		return exitOK
	case apierrors.IsConflict(err):
		_, _ = fmt.Fprintf(errw, "drift-delete: precondition failed for %s %s: the object is not the one with uid %s, so nothing was deleted: %v\n", r.Kind, r.Name, r.UID, err)
		return exitPrecondition
	default:
		_, _ = fmt.Fprintf(errw, "drift-delete: deleting %s %s failed: %v\n", r.Kind, r.Name, err)
		return exitError
	}
}

// Run is main without the process: it parses, builds the client with the factory and deletes.
func Run(args []string, out, errw io.Writer, factory ClientFactory) int {
	r, err := Parse(args, errw)
	if err != nil {
		if !errors.Is(err, flag.ErrHelp) {
			_, _ = fmt.Fprintf(errw, "drift-delete: %v\n", err)
		}
		return exitUsage
	}
	c, err := factory(r.Kubeconfig, r.Context)
	if err != nil {
		_, _ = fmt.Fprintf(errw, "drift-delete: %v\n", err)
		return exitError
	}
	ctx, cancel := context.WithTimeout(context.Background(), requestTimeout)
	defer cancel()
	return Delete(ctx, c, r, out, errw)
}

func main() {
	os.Exit(Run(os.Args[1:], os.Stdout, os.Stderr, ExplicitClient))
}
