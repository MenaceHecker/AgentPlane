// Command netpol-probe is a minimal TCP/DNS test endpoint for P1-T8.
package main

import (
	"bufio"
	"context"
	"encoding/binary"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"os"
	"strconv"
	"strings"
	"time"
)

const probeReply = "agentplane-p1-t8-ok\n"

func main() {
	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	var err error
	switch os.Args[1] {
	case "listen":
		err = runListen(os.Args[2:])
	case "dial":
		err = runDial(os.Args[2:])
	case "dns":
		err = runDNS(os.Args[2:])
	default:
		usage()
		err = fmt.Errorf("unknown mode %q", os.Args[1])
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "netpol-probe:", err)
		os.Exit(1)
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: netpol-probe listen --port PORT | dial --address HOST --port PORT --timeout DURATION | dns --address HOST:PORT --timeout DURATION")
}

func parsePort(raw string) (int, error) {
	port, err := strconv.Atoi(raw)
	if err != nil || port < 1 || port > 65535 {
		return 0, fmt.Errorf("port must be between 1 and 65535")
	}
	return port, nil
}

func parseTimeout(raw string) (time.Duration, error) {
	timeout, err := time.ParseDuration(raw)
	if err != nil || timeout <= 0 {
		return 0, fmt.Errorf("timeout must be a positive duration")
	}
	return timeout, nil
}

func runListen(args []string) error {
	fs := flag.NewFlagSet("listen", flag.ContinueOnError)
	portText := fs.String("port", "", "TCP port to listen on")
	if err := fs.Parse(args); err != nil {
		return err
	}
	port, err := parsePort(*portText)
	if err != nil {
		return err
	}
	listener, err := net.Listen("tcp", net.JoinHostPort("0.0.0.0", strconv.Itoa(port)))
	if err != nil {
		return err
	}
	defer func() { _ = listener.Close() }()
	fmt.Printf("LISTENING %s\n", listener.Addr())
	for {
		conn, err := listener.Accept()
		if err != nil {
			return err
		}
		go func() {
			defer func() { _ = conn.Close() }()
			if _, err := bufio.NewReader(io.LimitReader(conn, 128)).ReadString('\n'); err == nil {
				_, _ = io.WriteString(conn, probeReply)
			}
		}()
	}
}

func runDial(args []string) error {
	fs := flag.NewFlagSet("dial", flag.ContinueOnError)
	address := fs.String("address", "", "destination IP or host")
	portText := fs.String("port", "", "destination TCP port")
	timeoutText := fs.String("timeout", "", "positive connection and response timeout")
	if err := fs.Parse(args); err != nil {
		return err
	}
	port, err := parsePort(*portText)
	if err != nil {
		return err
	}
	timeout, err := parseTimeout(*timeoutText)
	if err != nil {
		return err
	}
	if *address == "" {
		return errors.New("address is required")
	}
	return dialProbe(context.Background(), net.JoinHostPort(*address, strconv.Itoa(port)), timeout)
}

func dialProbe(ctx context.Context, address string, timeout time.Duration) error {
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	dialer := net.Dialer{}
	conn, err := dialer.DialContext(ctx, "tcp", address)
	if err != nil {
		return fmt.Errorf("DIAL_CONNECT_FAILED: %w", err)
	}
	defer func() { _ = conn.Close() }()
	if deadline, ok := ctx.Deadline(); ok {
		if err := conn.SetDeadline(deadline); err != nil {
			return err
		}
	}
	if _, err := io.WriteString(conn, "probe\n"); err != nil {
		return fmt.Errorf("DIAL_RESPONSE_FAILED: write: %w", err)
	}
	line, err := bufio.NewReader(io.LimitReader(conn, 128)).ReadString('\n')
	if err != nil {
		return fmt.Errorf("DIAL_RESPONSE_FAILED: read: %w", err)
	}
	if line != probeReply {
		return fmt.Errorf("DIAL_RESPONSE_FAILED: unexpected listener response %q", strings.TrimSpace(line))
	}
	fmt.Println("TCP_OK", address)
	return nil
}

func runDNS(args []string) error {
	fs := flag.NewFlagSet("dns", flag.ContinueOnError)
	address := fs.String("address", "", "CoreDNS service IP and port")
	timeoutText := fs.String("timeout", "", "positive TCP DNS timeout")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *address == "" {
		return errors.New("address is required")
	}
	timeout, err := parseTimeout(*timeoutText)
	if err != nil {
		return err
	}
	return tcpDNS(context.Background(), *address, timeout)
}

func tcpDNS(ctx context.Context, address string, timeout time.Duration) error {
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	conn, err := (&net.Dialer{}).DialContext(ctx, "tcp", address)
	if err != nil {
		return fmt.Errorf("DNS_CONNECT_FAILED: %w", err)
	}
	defer func() { _ = conn.Close() }()
	deadline, _ := ctx.Deadline()
	if err := conn.SetDeadline(deadline); err != nil {
		return err
	}
	query := dnsQuery(0xA17E, "kubernetes.default.svc.cluster.local")
	framed := make([]byte, 2+len(query))
	binary.BigEndian.PutUint16(framed[:2], uint16(len(query)))
	copy(framed[2:], query)
	if _, err := conn.Write(framed); err != nil {
		return fmt.Errorf("DNS_RESPONSE_FAILED: write: %w", err)
	}
	var size [2]byte
	if _, err := io.ReadFull(conn, size[:]); err != nil {
		return fmt.Errorf("DNS_RESPONSE_FAILED: length: %w", err)
	}
	length := binary.BigEndian.Uint16(size[:])
	if length < 12 || length > 4096 {
		return fmt.Errorf("DNS_RESPONSE_FAILED: invalid DNS response length %d", length)
	}
	response := make([]byte, int(length))
	if _, err := io.ReadFull(conn, response); err != nil {
		return fmt.Errorf("DNS_RESPONSE_FAILED: body: %w", err)
	}
	if len(response) < 12 || binary.BigEndian.Uint16(response[:2]) != 0xA17E {
		return errors.New("DNS_RESPONSE_FAILED: invalid transaction ID")
	}
	flags := binary.BigEndian.Uint16(response[2:4])
	if flags&0x8000 == 0 || flags&0x000f != 0 {
		return fmt.Errorf("DNS_RESPONSE_FAILED: response is not successful (flags 0x%04x)", flags)
	}
	fmt.Println("DNS_TCP_OK", address)
	return nil
}

func dnsQuery(id uint16, name string) []byte {
	query := make([]byte, 12)
	binary.BigEndian.PutUint16(query[0:2], id)
	binary.BigEndian.PutUint16(query[2:4], 0x0100) // recursion desired
	binary.BigEndian.PutUint16(query[4:6], 1)
	for _, label := range strings.Split(name, ".") {
		query = append(query, byte(len(label)))
		query = append(query, label...)
	}
	query = append(query, 0, 0, 1, 0, 1) // root, A, IN
	return query
}
