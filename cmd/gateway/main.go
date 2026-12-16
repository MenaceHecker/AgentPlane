// Command gateway is the AgentPlane gateway bootstrap (P2-T1, ADR-011).
//
// It is not a working gateway: it listens on a loopback address only, refuses
// every application request (401 without a bearer-shaped credential, 503
// identity_unavailable with one, because no identity validator exists), answers
// /healthz with 200 and /readyz with 503 for the whole bootstrap stage, and
// forwards nothing. The only option is --listen.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"os"
	"os/signal"
	"syscall"

	"github.com/MenaceHecker/AgentPlane/internal/gateway"
)

// serve is the only seam: tests replace it to prove that a serving failure becomes a nonzero
// exit. There is no flag, environment variable or build option that changes it.
var serve = gateway.Serve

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
	srv := gateway.NewServer(gateway.NewHandler())
	if err := serve(ctx, srv, ln, gateway.ShutdownTimeout); err != nil {
		_, _ = fmt.Fprintf(stderr, "gateway: %v\n", err)
		return exitRuntime
	}
	return exitOK
}
