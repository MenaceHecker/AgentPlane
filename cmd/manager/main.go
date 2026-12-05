// Command manager is the AgentPlane controller manager. It starts a controller-runtime manager
// with loopback-only metrics and health endpoints, the Tenant and Agent controllers and, only when
// --webhook-bind-address and --webhook-cert-dir are both given, the Agent budget webhook.
//
// Leader election is always on (ADR-010): --leader-election-namespace names the existing namespace that holds
// the Lease "agentplane-controller-manager", and there is no flag or variable that turns election off. The
// process must exit as soon as manager.Run returns; it never releases the Lease, so a standby takes over only after
// the Lease expires, and a graceful-shutdown timeout is reported as an error and a nonzero exit.
//
// It never discovers a kubeconfig on its own: it needs an explicit --kubeconfig path, or it runs
// in-cluster. $KUBECONFIG and ~/.kube/config are not read, so starting it by accident cannot reach
// whatever cluster your current context points at.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"os"

	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/clientcmd"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/log/zap"

	"github.com/MenaceHecker/AgentPlane/internal/manager"
)

// starter runs the manager until ctx ends. main passes manager.Run; tests pass a stand-in.
type starter func(ctx context.Context, cfg *rest.Config, opts manager.Options) error

func main() {
	// Nothing runs after run returns except the exit: the process must not keep doing work once the manager
	// has stopped (or failed to stop within the shutdown timeout). The Lease is never released (ADR-010).
	if err := run(ctrl.SetupSignalHandler(), os.Args[1:], manager.Run); err != nil {
		fmt.Fprintln(os.Stderr, "manager:", err)
		os.Exit(1)
	}
}

func run(ctx context.Context, args []string, start starter) error {
	fs := flag.NewFlagSet("manager", flag.ContinueOnError)
	defaults := manager.DefaultOptions()
	metrics := fs.String("metrics-bind-address", defaults.MetricsAddr, "loopback host:port for the metrics endpoint")
	health := fs.String("health-probe-bind-address", defaults.HealthAddr, "loopback host:port for /healthz and /readyz")
	webhookAddr := fs.String("webhook-bind-address", "", "loopback host:port for the Agent budget webhook; empty (default) starts no webhook server; requires --webhook-cert-dir")
	webhookCerts := fs.String("webhook-cert-dir", "", "directory with tls.crt and tls.key for the webhook; requires --webhook-bind-address")
	electionNS := fs.String("leader-election-namespace", "", "existing namespace that holds the leader election Lease (required; never discovered)")
	kubeconfig := fs.String("kubeconfig", "", "path to a kubeconfig file; required unless running in-cluster ($KUBECONFIG and ~/.kube/config are never read)")
	if err := fs.Parse(args); err != nil {
		return err
	}
	opts := manager.Options{MetricsAddr: *metrics, HealthAddr: *health, WebhookAddr: *webhookAddr, WebhookCertDir: *webhookCerts, LeaderElectionNamespace: *electionNS}
	if err := opts.Validate(); err != nil {
		return err
	}
	cfg, err := restConfig(*kubeconfig)
	if err != nil {
		return err
	}
	ctrl.SetLogger(zap.New())
	return start(ctx, cfg, opts)
}

func restConfig(kubeconfig string) (*rest.Config, error) {
	if kubeconfig != "" {
		cfg, err := clientcmd.BuildConfigFromFlags("", kubeconfig)
		if err != nil {
			return nil, fmt.Errorf("loading %s: %w", kubeconfig, err)
		}
		return cfg, nil
	}
	cfg, err := rest.InClusterConfig()
	if err != nil {
		if errors.Is(err, rest.ErrNotInCluster) {
			return nil, errors.New("not running in a cluster and no --kubeconfig was given; refusing to guess a cluster")
		}
		return nil, err
	}
	return cfg, nil
}
