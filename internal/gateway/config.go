// Package gateway is the AgentPlane gateway (P2-T1 bootstrap, ADR-011; P2-T2 identity stage, ADR-012).
//
// It is NOT a working gateway. It registers the two declared application routes
// and refuses every application request. With --identity-mode=in-cluster it
// validates the bearer credential through TokenReview and maps the ServiceAccount
// to current, owned Tenant and Agent objects, but a validated identity is still
// refused (503 audit_unavailable) because budgets and audit are not wired yet.
// Nothing here forwards a request or serves a completion, and readiness stays
// false. The default mode never contacts Kubernetes. There is no backend,
// upstream or kubeconfig configuration.
package gateway

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"net/netip"
)

// DefaultListen is the only default bind address. The bootstrap never listens
// on anything but a loopback address.
const DefaultListen = "127.0.0.1:8080"

// Identity modes (ADR-012 decision 2).
const (
	// IdentityUnavailable never loads Kubernetes configuration or contacts an API; every bearer-shaped credential is refused.
	IdentityUnavailable = "unavailable"
	// IdentityInCluster validates credentials through TokenReview using the in-cluster configuration.
	IdentityInCluster = "in-cluster"
)

// Config is the complete configuration: one validated loopback address and the identity mode.
type Config struct {
	Listen       string
	IdentityMode string
}

// ParseFlags parses the command line. Options are --listen and --identity-mode (plus Go's
// standard -h/--help, reported as flag.ErrHelp) and --identity-mode. It reads no environment
// variable and no file, and it rejects positional arguments, unknown flags and
// every address ValidateListen rejects, all before anything is bound.
func ParseFlags(args []string, usage io.Writer) (Config, error) {
	cfg := Config{Listen: DefaultListen, IdentityMode: IdentityUnavailable}
	fs := flag.NewFlagSet("gateway", flag.ContinueOnError)
	fs.SetOutput(usage)
	fs.StringVar(&cfg.Listen, "listen", DefaultListen, "loopback `address:port` to listen on (literal 127.0.0.0/8 or [::1]; port 0 picks a free port)")
	fs.StringVar(&cfg.IdentityMode, "identity-mode", IdentityUnavailable, "identity `mode`: unavailable (default; refuses every credential, no Kubernetes access) or in-cluster (TokenReview through the in-cluster configuration)")
	if err := fs.Parse(args); err != nil {
		return Config{}, err
	}
	if fs.NArg() != 0 {
		return Config{}, fmt.Errorf("unexpected argument %q: the gateway takes no positional arguments", fs.Arg(0))
	}
	if _, err := ValidateListen(cfg.Listen); err != nil {
		return Config{}, err
	}
	if cfg.IdentityMode != IdentityUnavailable && cfg.IdentityMode != IdentityInCluster {
		return Config{}, errors.New("--identity-mode must be unavailable or in-cluster")
	}
	return cfg, nil
}

// ValidateListen accepts only a literal loopback IP address and a port in
// 0..65535. Hostnames, wildcard and non-loopback addresses, zones and anything
// malformed are rejected.
func ValidateListen(addr string) (netip.AddrPort, error) {
	ap, err := netip.ParseAddrPort(addr)
	if err != nil {
		return netip.AddrPort{}, errors.New("--listen must be a literal IP address and port such as 127.0.0.1:8080 or [::1]:8080")
	}
	ip := ap.Addr()
	if ip.Zone() != "" {
		return netip.AddrPort{}, errors.New("--listen must not carry an IPv6 zone")
	}
	if !ip.IsLoopback() {
		return netip.AddrPort{}, errors.New("--listen must be a loopback address: this bootstrap build never listens on a non-loopback or wildcard address")
	}
	return ap, nil
}
