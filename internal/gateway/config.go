// Package gateway is the AgentPlane gateway bootstrap (P2-T1, ADR-011).
//
// It is NOT a working gateway. It registers the two declared application routes
// and refuses every application request, because identity (TokenReview), token
// budgets and audit are not wired yet. Nothing here validates a token, forwards
// a request or serves a completion, and readiness stays false. Standard library
// only; there is no backend, client or upstream configuration.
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

// Config is the complete configuration: one validated loopback address.
type Config struct {
	Listen string
}

// ParseFlags parses the command line. The only option is --listen (plus Go's
// standard -h/--help, reported as flag.ErrHelp). It reads no environment
// variable and no file, and it rejects positional arguments, unknown flags and
// every address ValidateListen rejects, all before anything is bound.
func ParseFlags(args []string, usage io.Writer) (Config, error) {
	cfg := Config{Listen: DefaultListen}
	fs := flag.NewFlagSet("gateway", flag.ContinueOnError)
	fs.SetOutput(usage)
	fs.StringVar(&cfg.Listen, "listen", DefaultListen, "loopback `address:port` to listen on (literal 127.0.0.0/8 or [::1]; port 0 picks a free port)")
	if err := fs.Parse(args); err != nil {
		return Config{}, err
	}
	if fs.NArg() != 0 {
		return Config{}, fmt.Errorf("unexpected argument %q: the gateway takes no positional arguments", fs.Arg(0))
	}
	if _, err := ValidateListen(cfg.Listen); err != nil {
		return Config{}, err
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
