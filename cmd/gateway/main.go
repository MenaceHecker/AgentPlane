// Command gateway is the AgentPlane gateway bootstrap (P2-T1, ADR-011).
//
// It is not a working gateway: it listens on a loopback address only, refuses
// every application request (401 without a bearer-shaped credential, 503
// identity_unavailable with one, because no identity validator exists), answers
// /healthz with 200 and /readyz with 503 for the whole bootstrap stage, and
// forwards nothing. Options: --listen and --identity-mode (unavailable|in-cluster, ADR-012).
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"

	"github.com/MenaceHecker/AgentPlane/internal/gateway"
)

// serve and newInClusterHandler are the only seams: tests replace them to prove that a serving failure
// becomes a nonzero exit and to aim the real client at a synthetic loopback server. There is no flag,
// environment variable or build option that changes either, and no seam yields a fake identity in production.
var (
	serve               = gateway.Serve
	newInClusterHandler = gateway.NewInClusterHandler
)

// Exit codes (ADR-011 decision 7).
const (
	exitOK      = 0
	exitRuntime = 1
	exitConfig  = 2
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	code := runMain(ctx, os.Args[1:], os.Stdout, os.Stderr)
	stop()
	os.Exit(code)
}

// runMain is the whole command, with the signal context and streams injected so
// tests can run it without os.Exit. It returns the process exit code.
func runMain(ctx context.Context, args []string, stdout, stderr io.Writer) int {
	cfg, err := gateway.ParseFlags(args, stderr)
	if errors.Is(err, flag.ErrHelp) {
		return exitOK
	}
	if err != nil {
		_, _ = fmt.Fprintf(stderr, "gateway: %v\n", err)
		return exitConfig
	}
	// Identity mode is decided before anything is bound or announced: a missing or unusable in-cluster
	// configuration is a runtime failure with a fixed message, never a fallback to another mode.
	var handler http.Handler = gateway.NewHandler()
	if cfg.IdentityMode == gateway.IdentityInCluster {
		h, closer, err := newInClusterHandler()
		if err != nil {
			_, _ = fmt.Fprintln(stderr, "gateway: in-cluster identity is not available: check the mounted ServiceAccount token and CA")
			return exitRuntime
		}
		defer func() { _ = closer.Close() }()
		handler = h
	}
	ln, err := net.Listen("tcp", cfg.Listen)
	if err != nil {
		_, _ = fmt.Fprintf(stderr, "gateway: cannot listen: %v\n", err)
		return exitRuntime
	}
	// The startup line is printed only after a successful bind, and carries only the address.
	if _, err := fmt.Fprintf(stdout, "gateway listening on %s\n", ln.Addr()); err != nil {
		_ = ln.Close()
		_, _ = fmt.Fprintf(stderr, "gateway: cannot report the listen address: %v\n", err)
		return exitRuntime
	}
	srv := gateway.NewServer(handler)
	if err := serve(ctx, srv, ln, gateway.ShutdownTimeout); err != nil {
		_, _ = fmt.Fprintf(stderr, "gateway: %v\n", err)
		return exitRuntime
	}
	return exitOK
}
