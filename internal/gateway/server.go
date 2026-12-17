package gateway

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"time"
)

// Server limits and shutdown allowance fixed by ADR-011 decision 7.
const (
	ReadHeaderTimeout = 5 * time.Second
	ReadTimeout       = 10 * time.Second
	WriteTimeout      = 10 * time.Second
	IdleTimeout       = 30 * time.Second
	MaxHeaderBytes    = 16384
	ShutdownTimeout   = 5 * time.Second
)

// fixedLog turns every net/http server log call into one fixed line. The
// standard error log can carry text derived from a request (for example a
// panic value); the gateway must not log request-derived data.
type fixedLog struct{ out func(string) }

func (f fixedLog) Write(p []byte) (int, error) {
	f.out("gateway: internal http server error (details withheld)")
	return len(p), nil
}

// NewServer returns an http.Server with the ADR-011 limits around h.
func NewServer(h http.Handler) *http.Server {
	return &http.Server{
		Handler:           h,
		ReadHeaderTimeout: ReadHeaderTimeout,
		ReadTimeout:       ReadTimeout,
		WriteTimeout:      WriteTimeout,
		IdleTimeout:       IdleTimeout,
		MaxHeaderBytes:    MaxHeaderBytes,
		// net/http would otherwise answer `OPTIONS *` itself with an empty 200, bypassing the
		// handler's unknown-target 404 envelope, request ID and Cache-Control.
		DisableGeneralOptionsHandler: true,
		ErrorLog:                     log.New(fixedLog{out: func(s string) { log.Print(s) }}, "", 0),
	}
}

// Serve serves ln with srv until ctx is canceled or the server fails, and
// always returns only after the serving goroutine has finished.
//
// On cancellation it shuts down gracefully for at most shutdownTimeout. If that
// fails, it closes the listener and every connection, still joins the goroutine
// and returns the error: a failed shutdown is never reported as success. A
// handler goroutine that ignores its context cannot be killed; Close only
// severs its connection. A serve error that is not the normal ErrServerClosed
// is returned, as is a failure to close the listener.
func Serve(ctx context.Context, srv *http.Server, ln net.Listener, shutdownTimeout time.Duration) error {
	errc := make(chan error, 1)
	go func() { errc <- srv.Serve(ln) }()

	select {
	case err := <-errc:
		// The server stopped without being asked to: that is a failure, whatever the value.
		// Serve returning does not close connections it already accepted, so close them
		// here, keep the original error first and add every cleanup error to it. The
		// serving goroutine has already finished (its result was just received).
		if err == nil || errors.Is(err, http.ErrServerClosed) {
			err = errors.New("server stopped unexpectedly")
		}
		errs := []error{fmt.Errorf("serve: %w", err)}
		if cerr := srv.Close(); cerr != nil {
			errs = append(errs, fmt.Errorf("closing established connections after a serve failure: %w", cerr))
		}
		if cerr := closeListener(ln); cerr != nil {
			errs = append(errs, cerr)
		}
		return errors.Join(errs...)
	case <-ctx.Done():
	}

	sctx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
	defer cancel()
	var errs []error
	if err := srv.Shutdown(sctx); err != nil {
		errs = append(errs, fmt.Errorf("graceful shutdown failed: %w", err))
		if cerr := srv.Close(); cerr != nil {
			errs = append(errs, fmt.Errorf("closing the server after a failed shutdown: %w", cerr))
		}
	}
	if serr := <-errc; serr != nil && !errors.Is(serr, http.ErrServerClosed) {
		errs = append(errs, fmt.Errorf("serve: %w", serr))
	}
	if cerr := closeListener(ln); cerr != nil {
		errs = append(errs, cerr)
	}
	return errors.Join(errs...)
}

// closeListener closes ln; an already-closed listener (net/http closes it when
// Serve returns) is not an error, anything else is.
func closeListener(ln net.Listener) error {
	if err := ln.Close(); err != nil && !errors.Is(err, net.ErrClosed) {
		return fmt.Errorf("closing the listener: %w", err)
	}
	return nil
}
