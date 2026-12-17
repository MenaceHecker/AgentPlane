package apitest

import (
	"errors"
	"fmt"
	"net"
	"strconv"
	"strings"
	"testing"
)

// Endpoint selection for the managers these tests start (P2-T1-F2).
//
// The production manager takes its metrics and health addresses as strings, so a test has to pick free
// ports and release them before the manager binds. Two defects of the earlier helper are fixed here:
//
//   - each address was chosen alone and its listener closed at once, so the next choice could be the same
//     port, and nothing excluded the suite's webhook port that a webhook or standby manager also serves on;
//   - an endpoint equal to another one made manager validation fail ("must differ"), which is what the
//     historical CI failure showed.
//
// selectDistinct keeps every candidate listener open until ALL addresses are chosen (so the operating system
// cannot hand out the same port twice), skips candidates on an excluded port and gives up after a bounded
// number of attempts. It then closes everything it opened. It cannot remove the gap between that release and
// the manager's own bind: an unrelated process may take a port in that window, and that fails normally.

const endpointAttempts = 64

type listenFunc func(network, address string) (net.Listener, error)

type endpointSelector struct {
	listen   listenFunc
	attempts int
}

var defaultSelector = endpointSelector{listen: net.Listen, attempts: endpointAttempts}

// endpointPort returns the numeric port of "host:port" in any loopback spelling (127.0.0.1, localhost, [::1]).
func endpointPort(endpoint string) (int, error) {
	_, p, err := net.SplitHostPort(endpoint)
	if err != nil {
		return 0, fmt.Errorf("endpoint %q: %w", endpoint, err)
	}
	n, err := strconv.Atoi(p)
	if err != nil || n <= 0 || n > 65535 {
		return 0, fmt.Errorf("endpoint %q has no usable port", endpoint)
	}
	return n, nil
}

// selectDistinct returns n distinct loopback endpoints whose ports differ from every excluded endpoint's port.
func (e endpointSelector) selectDistinct(n int, exclude ...string) (endpoints []string, err error) {
	if n < 1 {
		return nil, errors.New("at least one endpoint is required")
	}
	excluded := map[int]bool{}
	for _, x := range exclude {
		if x == "" {
			continue
		}
		p, perr := endpointPort(x)
		if perr != nil {
			return nil, perr
		}
		excluded[p] = true
	}
	var held []net.Listener
	// Every listener this call opened is closed exactly once on every path, and a close failure is reported.
	defer func() {
		var errs []error
		for _, l := range held {
			if cerr := l.Close(); cerr != nil {
				errs = append(errs, cerr)
			}
		}
		if len(errs) > 0 {
			endpoints = nil
			err = errors.Join(append([]error{err}, errs...)...)
		}
	}()
	chosen := map[int]bool{}
	for attempt := 0; attempt < e.attempts && len(endpoints) < n; attempt++ {
		l, lerr := e.listen("tcp", "127.0.0.1:0")
		if lerr != nil {
			return nil, fmt.Errorf("acquiring a loopback endpoint (attempt %d, %d of %d selected): %w", attempt+1, len(endpoints), n, lerr)
		}
		held = append(held, l)
		tcp, ok := l.Addr().(*net.TCPAddr)
		if !ok || tcp.Port == 0 || excluded[tcp.Port] || chosen[tcp.Port] {
			continue // kept open until the end, so the same port cannot be offered again
		}
		chosen[tcp.Port] = true
		endpoints = append(endpoints, net.JoinHostPort("127.0.0.1", strconv.Itoa(tcp.Port)))
	}
	if len(endpoints) < n {
		return nil, fmt.Errorf("selected only %d of %d distinct loopback endpoints within %d attempts", len(endpoints), n, e.attempts)
	}
	return endpoints, nil
}

// suiteWebhookEndpoint is envtest's webhook serving endpoint, or "" when no control plane is running (the
// helper tests below never need one). A webhook manager and a standby both serve there, so no metrics or
// health endpoint may take its port.
func suiteWebhookEndpoint() string {
	if suite == nil || suite.webhook.port == 0 {
		return ""
	}
	return net.JoinHostPort(suite.webhook.host, strconv.Itoa(suite.webhook.port))
}

// selectLoopbackEndpoints returns n distinct loopback endpoints that avoid the suite's webhook port and any
// extra excluded endpoint. It fails the test instead of looping.
func selectLoopbackEndpoints(t *testing.T, n int, extraExclude ...string) []string {
	t.Helper()
	eps, err := defaultSelector.selectDistinct(n, append([]string{suiteWebhookEndpoint()}, extraExclude...)...)
	if err != nil {
		t.Fatalf("selecting loopback endpoints: %v", err)
	}
	return eps
}

// ---- deterministic tests of the selector (no control plane, no skips) ------------------------------------

type fakeListener struct {
	addr     net.Addr
	closeErr error
	closed   int
}

func (f *fakeListener) Accept() (net.Conn, error) { return nil, errors.New("not used") }
func (f *fakeListener) Close() error              { f.closed++; return f.closeErr }
func (f *fakeListener) Addr() net.Addr            { return f.addr }

type scriptedPort struct {
	port     int
	listenEr error
	closeErr error
}

// scripted returns a listenFunc that hands out the scripted candidates in order and records every listener.
// Each time a later candidate is acquired it checks that EVERY earlier candidate (chosen or skipped) is still
// open: releasing a candidate before the whole selection finished would let the operating system offer the
// same port again, which is what holding the listeners is for.
func scripted(t *testing.T, script []scriptedPort) (listenFunc, *[]*fakeListener, *int) {
	t.Helper()
	var all []*fakeListener
	calls := 0
	fn := func(network, address string) (net.Listener, error) {
		if network != "tcp" || address != "127.0.0.1:0" {
			return nil, fmt.Errorf("unexpected listen %s %s", network, address)
		}
		for i, l := range all {
			if l.closed != 0 {
				t.Errorf("candidate %d (port %v) was closed before candidate %d was acquired: earlier candidates must stay open until the selection is complete", i, l.addr, calls)
			}
		}
		i := calls
		calls++
		if i >= len(script) {
			return nil, errors.New("script exhausted")
		}
		s := script[i]
		if s.listenEr != nil {
			return nil, s.listenEr
		}
		l := &fakeListener{addr: &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1), Port: s.port}, closeErr: s.closeErr}
		all = append(all, l)
		return l, nil
	}
	return fn, &all, &calls
}

func requireAllClosedOnce(t *testing.T, ls []*fakeListener) {
	t.Helper()
	for i, l := range ls {
		if l.closed != 1 {
			t.Errorf("listener %d (port %v) closed %d times, want exactly once", i, l.addr, l.closed)
		}
	}
}

func TestEndpointSelectionNeverReturnsTheWebhookPortInAnySpelling(t *testing.T) {
	for _, excl := range []string{"127.0.0.1:34411", "localhost:34411", "[::1]:34411", "[::ffff:127.0.0.1]:34411"} {
		listen, all, calls := scripted(t, []scriptedPort{{port: 34411}, {port: 50001}, {port: 50002}})
		got, err := endpointSelector{listen: listen, attempts: 8}.selectDistinct(2, excl)
		if err != nil {
			t.Fatalf("%s: %v", excl, err)
		}
		if strings.Join(got, ",") != "127.0.0.1:50001,127.0.0.1:50002" {
			t.Errorf("%s: selected %v, want the two non-excluded ports", excl, got)
		}
		if *calls != 3 {
			t.Errorf("%s: %d listens, want 3 (the excluded candidate skipped)", excl, *calls)
		}
		requireAllClosedOnce(t, *all)
	}
}

func TestEndpointSelectionNeverReturnsARepeatedCandidate(t *testing.T) {
	listen, all, _ := scripted(t, []scriptedPort{{port: 40000}, {port: 40000}, {port: 40000}, {port: 40001}})
	got, err := endpointSelector{listen: listen, attempts: 8}.selectDistinct(2)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(got, ",") != "127.0.0.1:40000,127.0.0.1:40001" {
		t.Errorf("selected %v; the repeated port must be skipped", got)
	}
	requireAllClosedOnce(t, *all)
}

func TestEndpointSelectionHoldsEarlierCandidatesOpenWhileAcquiringLaterOnes(t *testing.T) {
	// A mix of chosen, excluded and repeated candidates: all of them stay open until the end.
	listen, all, calls := scripted(t, []scriptedPort{{port: 40100}, {port: 34411}, {port: 40100}, {port: 40101}, {port: 40102}})
	got, err := endpointSelector{listen: listen, attempts: 8}.selectDistinct(3, "127.0.0.1:34411")
	if err != nil || len(got) != 3 {
		t.Fatalf("got %v, %v", got, err)
	}
	if *calls != 5 || len(*all) != 5 {
		t.Fatalf("%d listens and %d listeners, want 5 each", *calls, len(*all))
	}
	for i, l := range *all {
		if l.closed != 1 {
			t.Errorf("candidate %d closed %d times, want exactly once after the selection finished", i, l.closed)
		}
	}
}

func TestEndpointSelectionIgnoresAPortZeroCandidate(t *testing.T) {
	listen, all, _ := scripted(t, []scriptedPort{{port: 0}, {port: 40010}})
	got, err := endpointSelector{listen: listen, attempts: 4}.selectDistinct(1)
	if err != nil || len(got) != 1 || got[0] != "127.0.0.1:40010" {
		t.Fatalf("got %v, %v", got, err)
	}
	requireAllClosedOnce(t, *all)
}

func TestEndpointSelectionIsBoundedAndClosesWhatItOpened(t *testing.T) {
	script := make([]scriptedPort, 20)
	for i := range script {
		script[i] = scriptedPort{port: 34411} // every candidate is the excluded port
	}
	listen, all, calls := scripted(t, script)
	_, err := endpointSelector{listen: listen, attempts: 5}.selectDistinct(2, "127.0.0.1:34411")
	if err == nil || !strings.Contains(err.Error(), "within 5 attempts") {
		t.Fatalf("err = %v, want exhaustion after the bounded attempts", err)
	}
	if *calls != 5 {
		t.Errorf("%d listens, want exactly the 5 allowed attempts", *calls)
	}
	requireAllClosedOnce(t, *all)
}

func TestEndpointSelectionClosesPartialSelectionsWhenAcquisitionFails(t *testing.T) {
	listen, all, _ := scripted(t, []scriptedPort{{port: 40020}, {port: 40021}, {listenEr: errors.New("listen exploded")}})
	got, err := endpointSelector{listen: listen, attempts: 8}.selectDistinct(3)
	if err == nil || !strings.Contains(err.Error(), "listen exploded") || got != nil {
		t.Fatalf("got %v, %v; want the acquisition error and no endpoints", got, err)
	}
	if len(*all) != 2 {
		t.Fatalf("%d listeners opened, want 2", len(*all))
	}
	requireAllClosedOnce(t, *all)
}

func TestEndpointSelectionReportsACloseFailureAndStillClosesTheRest(t *testing.T) {
	listen, all, _ := scripted(t, []scriptedPort{{port: 40030, closeErr: errors.New("close refused")}, {port: 40031}, {port: 40032}})
	got, err := endpointSelector{listen: listen, attempts: 8}.selectDistinct(3)
	if err == nil || !strings.Contains(err.Error(), "close refused") || got != nil {
		t.Fatalf("got %v, %v; want the close error and no endpoints", got, err)
	}
	requireAllClosedOnce(t, *all)
}

func TestEndpointSelectionRejectsAnUnusableExclusionAndAnEmptyRequest(t *testing.T) {
	listen, _, calls := scripted(t, []scriptedPort{{port: 40040}})
	if _, err := (endpointSelector{listen: listen, attempts: 4}).selectDistinct(1, "no-port"); err == nil {
		t.Error("an excluded endpoint without a port was accepted")
	}
	if _, err := (endpointSelector{listen: listen, attempts: 4}).selectDistinct(0); err == nil {
		t.Error("a request for zero endpoints was accepted")
	}
	if *calls != 0 {
		t.Errorf("%d listens before configuration was rejected, want 0", *calls)
	}
}

func TestEndpointSelectionWithRealListenersIsDistinctLoopbackAndReleased(t *testing.T) {
	const webhookPort = 34411
	excl := net.JoinHostPort("localhost", strconv.Itoa(webhookPort))
	for i := 0; i < 50; i++ {
		got, err := defaultSelector.selectDistinct(4, excl)
		if err != nil {
			t.Fatal(err)
		}
		seen := map[int]bool{}
		for _, ep := range got {
			p, perr := endpointPort(ep)
			if perr != nil || p == webhookPort || seen[p] || !strings.HasPrefix(ep, "127.0.0.1:") {
				t.Fatalf("selection %v is not distinct loopback endpoints avoiding %d (%v)", got, webhookPort, perr)
			}
			seen[p] = true
		}
		// Released: every selected port can be bound again by its new owner.
		var rebound []net.Listener
		for _, ep := range got {
			l, lerr := net.Listen("tcp", ep)
			if lerr != nil {
				t.Fatalf("selected endpoint %s was not released: %v", ep, lerr)
			}
			rebound = append(rebound, l)
		}
		for _, l := range rebound {
			_ = l.Close()
		}
	}
}
