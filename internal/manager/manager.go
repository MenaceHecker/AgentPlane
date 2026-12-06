// Package manager builds the controller-runtime manager scaffold for the AgentPlane API (P1-T1).
//
// It registers the core and agentplane.io/v1alpha1 types in the scheme, serves loopback-only
// metrics and health endpoints, registers the Tenant controller (P1-T2) and the Agent controller (P1-T3)
// and, only when a loopback webhook address and a certificate directory are given, the Agent budget
// validating webhook (P1-T4), and runs until its context ends. The manager creates no certificate, and asks the API
// server for no RBAC beyond what the supplied rest.Config already has (deployment manifests and
// manager RBAC are later work). Leader election is on by default (ADR-010, P1-T7): every replica must name
// the same Lease and the same explicit namespace, and only the elected manager runs the Tenant and Agent
// controllers. Metrics, health, readiness and the webhook run on every replica, leader or standby.
//
// Readiness reports only that the manager process and its cache have started. It says nothing
// about whether any Tenant or Agent was reconciled, and nothing about the webhook: it is not
// webhook-ready, and a configured webhook that cannot load its certificate stops the manager instead.
package manager

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"net"
	"net/http"
	"strconv"
	"time"

	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/util/validation"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/leaderelection/resourcelock"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/config"
	"sigs.k8s.io/controller-runtime/pkg/healthz"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"
	ctrlwebhook "sigs.k8s.io/controller-runtime/pkg/webhook"

	agentplanev1alpha1 "github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
	"github.com/MenaceHecker/AgentPlane/internal/webhook"
)

const (
	// DefaultMetricsAddr and DefaultHealthAddr are loopback-only. 8081 is the mock model's default
	// port, so neither default uses it.
	DefaultMetricsAddr = "127.0.0.1:8082"
	DefaultHealthAddr  = "127.0.0.1:8083"

	// LeaderElectionID is the fixed name of the Lease every replica competes for (ADR-010). The namespace is
	// always explicit (Options.LeaderElectionNamespace).
	LeaderElectionID = "agentplane-controller-manager"

	// ShutdownTimeout bounds how long the manager waits for its runnables after the context ends.
	ShutdownTimeout = 10 * time.Second
	// readyProbeTimeout bounds one readiness evaluation.
	readyProbeTimeout = 500 * time.Millisecond
)

// Options are the manager's endpoint settings.
type Options struct {
	// MetricsAddr is the host:port of the metrics endpoint (plain HTTP, loopback only).
	MetricsAddr string
	// HealthAddr is the host:port of the /healthz and /readyz endpoints (loopback only).
	HealthAddr string
	// WebhookAddr is the loopback host:port the Agent budget webhook serves on, and WebhookCertDir the
	// directory holding its tls.crt and tls.key. Both empty (the default) means no webhook server is
	// started and none is registered; setting only one is an error. The listener is loopback-only like
	// the other endpoints: making it reachable from an API server inside a cluster belongs to the
	// manager deployment work, not here.
	WebhookAddr    string
	WebhookCertDir string
	// LeaderElectionNamespace is the existing namespace that holds the election Lease. It is required unless
	// DisableLeaderElection is set, and is never discovered from a kubeconfig context or the pod.
	LeaderElectionNamespace string
	// DisableLeaderElection turns leader election off. It exists only because the test suite builds many
	// managers in one process; the manager command never sets it and offers no flag or variable that does,
	// so production always elects.
	DisableLeaderElection bool
	// SkipControllerNameValidation turns off controller-runtime's per-process check that controller
	// names are unique. It exists only because the test suite builds many managers in one process;
	// the manager command never sets it, so production keeps the check.
	SkipControllerNameValidation bool
}

// skipNameValidation is nil (controller-runtime's default, validation on) unless explicitly asked.
func skipNameValidation(o Options) *bool {
	if !o.SkipControllerNameValidation {
		return nil
	}
	return ptr.To(true)
}

// DefaultOptions returns the loopback defaults.
func DefaultOptions() Options {
	return Options{MetricsAddr: DefaultMetricsAddr, HealthAddr: DefaultHealthAddr}
}

// Validate checks both addresses before anything binds a port. Each must be host:port with a
// loopback IP literal or "localhost" and a port from 1 to 65535, and the two must differ. Binding
// problems that can only be seen at bind time (a port already in use) are returned by Run.
func (o Options) Validate() error {
	if err := validateLoopbackAddr("metrics", o.MetricsAddr); err != nil {
		return err
	}
	if err := validateLoopbackAddr("health", o.HealthAddr); err != nil {
		return err
	}
	if o.MetricsAddr == o.HealthAddr {
		return fmt.Errorf("the metrics and health addresses must differ, both are %q", o.MetricsAddr)
	}
	if err := o.validateWebhook(); err != nil {
		return err
	}
	return o.validateElection()
}

// validateElection requires an explicit, well-formed namespace whenever election is on.
func (o Options) validateElection() error {
	if o.DisableLeaderElection {
		return nil
	}
	if o.LeaderElectionNamespace == "" {
		return errors.New("a leader election namespace is required (--leader-election-namespace): the manager never discovers one")
	}
	if errs := validation.IsDNS1123Label(o.LeaderElectionNamespace); len(errs) > 0 {
		return fmt.Errorf("invalid leader election namespace %q: %s", o.LeaderElectionNamespace, errs[0])
	}
	return nil
}

// WebhookEnabled reports whether the Agent budget webhook is configured.
func (o Options) WebhookEnabled() bool { return o.WebhookAddr != "" || o.WebhookCertDir != "" }

func (o Options) validateWebhook() error {
	if !o.WebhookEnabled() {
		return nil
	}
	if o.WebhookAddr == "" || o.WebhookCertDir == "" {
		return errors.New("the webhook needs both an address and a certificate directory; set both or neither")
	}
	if err := validateLoopbackAddr("webhook", o.WebhookAddr); err != nil {
		return err
	}
	if o.WebhookAddr == o.MetricsAddr || o.WebhookAddr == o.HealthAddr {
		return fmt.Errorf("the webhook address %q must differ from the metrics and health addresses", o.WebhookAddr)
	}
	return nil
}

func validateLoopbackAddr(what, addr string) error {
	host, port, err := net.SplitHostPort(addr)
	if err != nil {
		return fmt.Errorf("invalid %s address %q: %w", what, addr, err)
	}
	n, err := strconv.Atoi(port)
	if err != nil || n < 1 || n > 65535 {
		return fmt.Errorf("invalid %s address %q: the port must be a number from 1 to 65535", what, addr)
	}
	if host != "localhost" {
		ip := net.ParseIP(host)
		if ip == nil || !ip.IsLoopback() {
			return fmt.Errorf("invalid %s address %q: only a loopback address is allowed (127.0.0.1, ::1 or localhost)", what, addr)
		}
	}
	return nil
}

// NewScheme returns a scheme with the Kubernetes core types and agentplane.io/v1alpha1.
func NewScheme() (*runtime.Scheme, error) {
	s := runtime.NewScheme()
	if err := clientgoscheme.AddToScheme(s); err != nil {
		return nil, fmt.Errorf("adding the core types to the scheme: %w", err)
	}
	if err := agentplanev1alpha1.AddToScheme(s); err != nil {
		return nil, fmt.Errorf("adding agentplane.io/v1alpha1 to the scheme: %w", err)
	}
	return s, nil
}

// New builds the manager for an explicitly supplied rest.Config. It never discovers a kubeconfig.
// It validates the options first, then registers the health and readiness checks and the Tenant
// controller.
func New(cfg *rest.Config, opts Options) (ctrl.Manager, error) {
	if cfg == nil {
		return nil, errors.New("a rest.Config is required; the manager never discovers one")
	}
	if err := opts.Validate(); err != nil {
		return nil, err
	}
	scheme, err := NewScheme()
	if err != nil {
		return nil, err
	}
	shutdown := ShutdownTimeout
	// The kinds the Tenant controller owns are cached only when they carry the tenant label. The
	// controller's ownership decisions read through the uncached API reader, never this cache.
	byObject := map[client.Object]cache.ByObject{}
	for _, obj := range controller.OwnedCacheObjects() {
		byObject[obj] = cache.ByObject{Label: controller.CacheSelector()}
	}
	for _, obj := range controller.AgentOwnedCacheObjects() {
		byObject[obj] = cache.ByObject{Label: controller.AgentCacheSelector()}
	}
	mopts := ctrl.Options{
		Scheme:                  scheme,
		Cache:                   cache.Options{ByObject: byObject},
		Controller:              config.Controller{SkipNameValidation: skipNameValidation(opts)},
		Metrics:                 metricsserver.Options{BindAddress: opts.MetricsAddr},
		HealthProbeBindAddress:  opts.HealthAddr,
		GracefulShutdownTimeout: &shutdown,
	}
	applyElection(&mopts, opts)
	if opts.WebhookEnabled() {
		// Only an explicit, loopback webhook address starts a TLS listener (TLS 1.2 or newer).
		host, portStr, _ := net.SplitHostPort(opts.WebhookAddr) // validated above
		port, _ := strconv.Atoi(portStr)
		mopts.WebhookServer = ctrlwebhook.NewServer(ctrlwebhook.Options{
			Host:    host,
			Port:    port,
			CertDir: opts.WebhookCertDir,
			TLSOpts: []func(*tls.Config){func(c *tls.Config) { c.MinVersion = tls.VersionTLS12 }},
		})
	}
	mgr, err := ctrl.NewManager(cfg, mopts)
	if err != nil {
		return nil, fmt.Errorf("creating the manager: %w", err)
	}
	tenants := &controller.TenantReconciler{Client: mgr.GetClient(), Reader: mgr.GetAPIReader(), Recorder: mgr.GetEventRecorder("tenant-controller")}
	if err := tenants.SetupWithManager(mgr); err != nil {
		return nil, fmt.Errorf("registering the Tenant controller: %w", err)
	}
	agents := &controller.AgentReconciler{Client: mgr.GetClient(), Reader: mgr.GetAPIReader(), Recorder: mgr.GetEventRecorder("agent-controller")}
	if err := agents.SetupWithManager(mgr); err != nil {
		return nil, fmt.Errorf("registering the Agent controller: %w", err)
	}
	if opts.WebhookEnabled() {
		// The validator reads the namespace and the Tenant through the uncached API reader.
		validator := &webhook.AgentBudgetValidator{Reader: mgr.GetAPIReader()}
		if err := ctrl.NewWebhookManagedBy(mgr, &agentplanev1alpha1.Agent{}).WithValidator(validator).Complete(); err != nil {
			return nil, fmt.Errorf("registering the Agent budget webhook: %w", err)
		}
	}
	if err := mgr.AddHealthzCheck("healthz", healthz.Ping); err != nil {
		return nil, fmt.Errorf("adding the health check: %w", err)
	}
	if err := mgr.AddReadyzCheck("readyz", cacheStarted(mgr)); err != nil {
		return nil, fmt.Errorf("adding the readiness check: %w", err)
	}
	return mgr, nil
}

// cacheStarted is the readiness check: it succeeds once the manager's cache has started. It does
// not look at any Tenant or Agent.
func cacheStarted(mgr ctrl.Manager) healthz.Checker {
	return func(_ *http.Request) error {
		ctx, cancel := context.WithTimeout(context.Background(), readyProbeTimeout)
		defer cancel()
		if !mgr.GetCache().WaitForCacheSync(ctx) {
			return errors.New("the manager cache has not started")
		}
		return nil
	}
}

// applyElection configures Lease-based leader election unless the in-process test opt-out is set. The pinned
// controller-runtime defaults apply to the timings (lease 15 s, renew 10 s, retry 2 s).
//
// LeaderElectionReleaseOnCancel stays false (ADR-010): the manager never releases its Lease voluntarily. The
// pinned shutdown path releases after the 10 s graceful-shutdown wait even if a leader-only runnable has not
// stopped, so a release could let a standby start while the old leader is still writing. Without release, a
// clean stop or a timed-out stop leaves the record in place and the standby acquires only after it expires.
func applyElection(mopts *ctrl.Options, opts Options) {
	if opts.DisableLeaderElection {
		return
	}
	mopts.LeaderElection = true
	mopts.LeaderElectionID = LeaderElectionID
	mopts.LeaderElectionNamespace = opts.LeaderElectionNamespace
	mopts.LeaderElectionResourceLock = resourcelock.LeasesResourceLock
	mopts.LeaderElectionReleaseOnCancel = false
}

// Run builds the manager and runs it until ctx is cancelled. A clean cancellation returns nil; a
// bind error, a lost election Lease or any other failure is returned. With election on, the caller must
// exit the process immediately after Run returns (see ADR-010). The Lease is never released voluntarily, so a
// standby takes over only after it expires; a graceful-shutdown timeout is returned as an error.
func Run(ctx context.Context, cfg *rest.Config, opts Options) error {
	mgr, err := New(cfg, opts)
	if err != nil {
		return err
	}
	if err := mgr.Start(ctx); err != nil {
		return fmt.Errorf("running the manager: %w", err)
	}
	return nil
}
