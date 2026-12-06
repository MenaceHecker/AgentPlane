package manager

import (
	"reflect"
	"strings"
	"testing"

	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/leaderelection/resourcelock"
	ctrl "sigs.k8s.io/controller-runtime"
)

func TestDefaultsAreLoopbackOnlyAndValid(t *testing.T) {
	o := DefaultOptions()
	if o.DisableLeaderElection {
		t.Fatal("election must be on by default")
	}
	if err := o.Validate(); err == nil {
		t.Fatal("the defaults must not be valid without an explicit election namespace")
	}
	o.LeaderElectionNamespace = "default"
	if err := o.Validate(); err != nil {
		t.Fatalf("the defaults are invalid: %v", err)
	}
	for _, a := range []string{o.MetricsAddr, o.HealthAddr} {
		if !strings.HasPrefix(a, "127.0.0.1:") {
			t.Errorf("default address %q is not loopback 127.0.0.1", a)
		}
	}
	if strings.HasSuffix(o.MetricsAddr, ":8081") || strings.HasSuffix(o.HealthAddr, ":8081") {
		t.Error("a default uses 8081, the mock model's default port")
	}
}

func TestInvalidOrNonLoopbackOrConflictingAddressesAreRefused(t *testing.T) {
	for _, c := range []struct {
		name            string
		metrics, health string
	}{
		{"all interfaces", "0.0.0.0:8082", "127.0.0.1:8083"},
		{"empty host", ":8082", "127.0.0.1:8083"},
		{"public address", "192.0.2.10:8082", "127.0.0.1:8083"},
		{"health on all interfaces", "127.0.0.1:8082", "[::]:8083"},
		{"hostname that is not localhost", "example.invalid:8082", "127.0.0.1:8083"},
		{"no port", "127.0.0.1", "127.0.0.1:8083"},
		{"port zero", "127.0.0.1:0", "127.0.0.1:8083"},
		{"port too large", "127.0.0.1:70000", "127.0.0.1:8083"},
		{"port not a number", "127.0.0.1:http", "127.0.0.1:8083"},
		{"empty", "", "127.0.0.1:8083"},
		{"controller-runtime disable value", "0", "127.0.0.1:8083"},
		{"same address twice", "127.0.0.1:8082", "127.0.0.1:8082"},
	} {
		t.Run(c.name, func(t *testing.T) {
			if err := (Options{MetricsAddr: c.metrics, HealthAddr: c.health, LeaderElectionNamespace: "default"}).Validate(); err == nil {
				t.Errorf("Validate accepted metrics=%q health=%q", c.metrics, c.health)
			}
		})
	}
}

func TestLoopbackSpellingsAreAccepted(t *testing.T) {
	for _, m := range []string{"127.0.0.1:9001", "localhost:9001", "[::1]:9001", "127.0.0.2:9001"} {
		if err := (Options{MetricsAddr: m, HealthAddr: "127.0.0.1:9002", LeaderElectionNamespace: "default"}).Validate(); err != nil {
			t.Errorf("%q refused: %v", m, err)
		}
	}
}

func TestNewRefusesAMissingConfigAndBadOptionsBeforeBindingAnything(t *testing.T) {
	if _, err := New(nil, DefaultOptions()); err == nil {
		t.Error("New accepted a nil rest.Config; it must never discover one")
	}
	if _, err := New(&rest.Config{Host: "https://127.0.0.1:1"}, Options{MetricsAddr: "0.0.0.0:8082", HealthAddr: "127.0.0.1:8083", LeaderElectionNamespace: "default"}); err == nil {
		t.Error("New accepted a non-loopback metrics address")
	}
}

func TestSchemeRegistersCoreAndAgentPlaneTypesOnly(t *testing.T) {
	s, err := NewScheme()
	if err != nil {
		t.Fatal(err)
	}
	for _, gvk := range []schema.GroupVersionKind{
		{Group: "agentplane.io", Version: "v1alpha1", Kind: "Tenant"},
		{Group: "agentplane.io", Version: "v1alpha1", Kind: "TenantList"},
		{Group: "agentplane.io", Version: "v1alpha1", Kind: "Agent"},
		{Group: "agentplane.io", Version: "v1alpha1", Kind: "AgentList"},
		{Group: "", Version: "v1", Kind: "Namespace"},
		{Group: "", Version: "v1", Kind: "Pod"},
	} {
		if !s.Recognizes(gvk) {
			t.Errorf("the scheme does not recognize %s", gvk)
		}
	}
	if s.Recognizes(schema.GroupVersionKind{Group: "agentplane.io", Version: "v1beta1", Kind: "Tenant"}) {
		t.Error("the scheme recognizes an agentplane.io version that does not exist")
	}
}

func TestWebhookOptionsNeedBothAddressAndCertDirOrNeitherAndStayOnLoopback(t *testing.T) {
	base := Options{MetricsAddr: "127.0.0.1:8082", HealthAddr: "127.0.0.1:8083", LeaderElectionNamespace: "default"}
	ok := base
	ok.WebhookAddr, ok.WebhookCertDir = "127.0.0.1:9443", "/certs"
	if err := ok.Validate(); err != nil || !ok.WebhookEnabled() {
		t.Errorf("a loopback address with a cert dir must be valid and enabled: %v", err)
	}
	if err := base.Validate(); err != nil || base.WebhookEnabled() {
		t.Errorf("the default must be valid with the webhook disabled: %v", err)
	}
	bad := map[string]Options{}
	add := func(name, addr, dir string) { o := base; o.WebhookAddr, o.WebhookCertDir = addr, dir; bad[name] = o }
	add("address without a cert dir", "127.0.0.1:9443", "")
	add("cert dir without an address", "", "/certs")
	add("all interfaces", "0.0.0.0:9443", "/certs")
	add("empty host", ":9443", "/certs")
	add("public address", "192.0.2.10:9443", "/certs")
	add("port zero", "127.0.0.1:0", "/certs")
	add("same as metrics", "127.0.0.1:8082", "/certs")
	add("same as health", "127.0.0.1:8083", "/certs")
	for name, o := range bad {
		if err := o.Validate(); err == nil {
			t.Errorf("%s: Validate accepted %+v", name, o)
		}
	}
}

func TestLeaderElectionNeedsAnExplicitValidNamespaceUnlessTheTestOnlyOptOutIsSet(t *testing.T) {
	base := Options{MetricsAddr: "127.0.0.1:8082", HealthAddr: "127.0.0.1:8083"}
	if err := base.Validate(); err == nil || !strings.Contains(err.Error(), "leader election namespace") {
		t.Errorf("election on with no namespace: %v, want a namespace error", err)
	}
	for _, ns := range []string{"", "Default", "a.b", "a_b", "-a", "a-", strings.Repeat("a", 64), "a b"} {
		o := base
		o.LeaderElectionNamespace = ns
		if err := o.Validate(); err == nil {
			t.Errorf("namespace %q accepted", ns)
		}
	}
	for _, ns := range []string{"default", "kube-system", "agentplane-system", "a", strings.Repeat("a", 63)} {
		o := base
		o.LeaderElectionNamespace = ns
		if err := o.Validate(); err != nil {
			t.Errorf("namespace %q refused: %v", ns, err)
		}
	}
	off := base
	off.DisableLeaderElection = true
	if err := off.Validate(); err != nil {
		t.Errorf("the test-only opt-out must not need a namespace: %v", err)
	}
	// the address errors still win over the namespace, so the existing address tests stay meaningful
	bad := Options{MetricsAddr: "0.0.0.0:8082", HealthAddr: "127.0.0.1:8083"}
	if err := bad.Validate(); err == nil || strings.Contains(err.Error(), "leader election") {
		t.Errorf("the address error must be reported first: %v", err)
	}
}

func TestTheLockIdentityIsFixedAndTheDefaultTimingsAreNotConfigurable(t *testing.T) {
	if LeaderElectionID != "agentplane-controller-manager" {
		t.Errorf("the Lease name changed to %q; every replica must share one fixed name", LeaderElectionID)
	}
	// There is deliberately no timing field: the pinned controller-runtime defaults (15 s, 10 s, 2 s) apply.
	for _, f := range []string{"LeaseDuration", "RenewDeadline", "RetryPeriod", "LeaderElectionID"} {
		if _, ok := reflect.TypeOf(Options{}).FieldByName(f); ok {
			t.Errorf("Options must not expose %s", f)
		}
	}
}

// The manager never releases its Lease voluntarily (ADR-010, plan revision 2): release-on-cancel is off, the
// lock is the fixed Lease in the explicit namespace, and no timing field is overridden.
func TestApplyElectionNeverReleasesTheLeaseOnCancel(t *testing.T) {
	var m ctrl.Options
	applyElection(&m, Options{LeaderElectionNamespace: "agentplane-system"})
	if !m.LeaderElection || m.LeaderElectionID != LeaderElectionID || m.LeaderElectionNamespace != "agentplane-system" ||
		m.LeaderElectionResourceLock != resourcelock.LeasesResourceLock {
		t.Fatalf("unexpected election config: %+v", m)
	}
	if m.LeaderElectionReleaseOnCancel {
		t.Fatal("LeaderElectionReleaseOnCancel must be false: the manager must never release its Lease voluntarily")
	}
	if m.LeaseDuration != nil || m.RenewDeadline != nil || m.RetryPeriod != nil {
		t.Fatal("the election timings must stay at the controller-runtime defaults")
	}
}

func TestApplyElectionDoesNothingWhenTheInProcessOptOutIsSet(t *testing.T) {
	var m ctrl.Options
	applyElection(&m, Options{DisableLeaderElection: true, LeaderElectionNamespace: "x"})
	if m.LeaderElection || m.LeaderElectionID != "" || m.LeaderElectionReleaseOnCancel {
		t.Fatalf("election must stay off with the test opt-out: %+v", m)
	}
}
