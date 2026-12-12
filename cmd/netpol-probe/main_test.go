package main

import (
	"context"
	"encoding/binary"
	"errors"
	"io"
	"net"
	"strings"
	"testing"
	"time"
)

func TestDialProbeConfirmsHealthyListener(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = listener.Close() }()
	go func() {
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		defer func() { _ = conn.Close() }()
		_, _ = conn.Write([]byte(probeReply))
	}()
	if err := dialProbe(context.Background(), listener.Addr().String(), time.Second); err != nil {
		t.Fatalf("dial healthy listener: %v", err)
	}
}

func TestDialProbeClassifiesConnectRefusalSeparately(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	address := listener.Addr().String()
	if err := listener.Close(); err != nil {
		t.Fatal(err)
	}
	err = dialProbe(context.Background(), address, time.Second)
	if err == nil || !strings.Contains(err.Error(), "DIAL_CONNECT_FAILED:") {
		t.Fatalf("expected connect failure marker, got %v", err)
	}
}

func TestDialProbeClassifiesUnhealthyListenerResponse(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = listener.Close() }()
	go func() {
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		defer func() { _ = conn.Close() }()
		_, _ = io.WriteString(conn, "wrong response\n")
	}()
	err = dialProbe(context.Background(), listener.Addr().String(), time.Second)
	if err == nil || !strings.Contains(err.Error(), "DIAL_RESPONSE_FAILED:") {
		t.Fatalf("expected response failure marker, got %v", err)
	}
	if errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("unexpected timeout while listener was unhealthy: %v", err)
	}
}

func TestDNSQueryHasExpectedQuestion(t *testing.T) {
	query := dnsQuery(0x1234, "kubernetes.default.svc.cluster.local")
	if len(query) < 12 || query[0] != 0x12 || query[1] != 0x34 || query[2]&1 != 1 || query[5] != 1 {
		t.Fatalf("invalid DNS query header: %x", query[:12])
	}
	if query[len(query)-4] != 0 || query[len(query)-3] != 1 || query[len(query)-2] != 0 || query[len(query)-1] != 1 {
		t.Fatalf("question type/class is not A/IN: %x", query[len(query)-4:])
	}
}

func TestTCPDNSExchangesAResponse(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = listener.Close() }()
	go func() {
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		defer func() { _ = conn.Close() }()
		var size [2]byte
		if _, err := io.ReadFull(conn, size[:]); err != nil {
			return
		}
		query := make([]byte, binary.BigEndian.Uint16(size[:]))
		if _, err := io.ReadFull(conn, query); err != nil || len(query) < 12 {
			return
		}
		response := make([]byte, 12)
		copy(response[:2], query[:2])
		binary.BigEndian.PutUint16(response[2:4], 0x8180)
		binary.BigEndian.PutUint16(response[4:6], 1)
		framed := make([]byte, 2+len(response))
		binary.BigEndian.PutUint16(framed[:2], uint16(len(response)))
		copy(framed[2:], response)
		_, _ = conn.Write(framed)
	}()
	if err := tcpDNS(context.Background(), listener.Addr().String(), time.Second); err != nil {
		t.Fatalf("TCP DNS exchange: %v", err)
	}
}

func TestParsePortAndTimeoutRejectInvalidValues(t *testing.T) {
	for _, raw := range []string{"", "0", "65536", "-1", "x"} {
		if _, err := parsePort(raw); err == nil {
			t.Errorf("parsePort(%q) unexpectedly succeeded", raw)
		}
	}
	for _, raw := range []string{"", "0s", "-1s", "x"} {
		if _, err := parseTimeout(raw); err == nil {
			t.Errorf("parseTimeout(%q) unexpectedly succeeded", raw)
		}
	}
}
