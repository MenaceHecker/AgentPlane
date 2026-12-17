package gateway

import (
	"bytes"
	"errors"
	"flag"
	"strings"
	"testing"
)

func TestParseFlagsDefaultsAndAcceptedAddresses(t *testing.T) {
	cfg, err := ParseFlags(nil, &bytes.Buffer{})
	if err != nil || cfg.Listen != DefaultListen || DefaultListen != "127.0.0.1:8080" {
		t.Fatalf("default = %+v, %v", cfg, err)
	}
	for _, addr := range []string{"127.0.0.1:0", "127.0.0.1:65535", "127.1.2.3:9", "[::1]:0", "[::1]:8080", "127.0.0.1:8080"} {
		for _, form := range [][]string{{"--listen", addr}, {"--listen=" + addr}, {"-listen", addr}} {
			cfg, err := ParseFlags(form, &bytes.Buffer{})
			if err != nil || cfg.Listen != addr {
				t.Errorf("ParseFlags(%v) = %+v, %v; want accepted", form, cfg, err)
			}
		}
	}
}

func TestParseFlagsRejectsEverythingUnsafeBeforeListening(t *testing.T) {
	bad := []string{
		"0.0.0.0:8080", "[::]:8080", ":8080", "8080", "localhost:8080", "gateway.example:80",
		"10.0.0.1:8080", "192.168.1.1:80", "8.8.8.8:53", "[2001:db8::1]:80", "[fe80::1%lo0]:80",
		"127.0.0.1", "127.0.0.1:", "127.0.0.1:65536", "127.0.0.1:-1", "127.0.0.1:http", "127.0.0.1:80:80",
		"", " 127.0.0.1:80", "127.0.0.1:80 ", "[::1]", "::1:80", "0:80", "127.0.0.1.:80",
	}
	for _, addr := range bad {
		if cfg, err := ParseFlags([]string{"--listen", addr}, &bytes.Buffer{}); err == nil {
			t.Errorf("--listen %q was accepted as %+v", addr, cfg)
		}
	}
	for _, args := range [][]string{
		{"extra"}, {"--listen", "127.0.0.1:0", "extra"}, {"--upstream", "http://x"}, {"--allow-all"},
		{"--ready"}, {"--insecure"}, {"--kubeconfig", "/x"}, {"--listen"}, {"-x"},
	} {
		if _, err := ParseFlags(args, &bytes.Buffer{}); err == nil {
			t.Errorf("ParseFlags(%v) succeeded; only --listen is allowed", args)
		}
	}
}

func TestParseFlagsHelpIsReportedAsHelp(t *testing.T) {
	for _, arg := range []string{"-h", "--help", "-help"} {
		var out bytes.Buffer
		_, err := ParseFlags([]string{arg}, &out)
		if !errors.Is(err, flag.ErrHelp) {
			t.Errorf("%s: err = %v, want flag.ErrHelp", arg, err)
		}
		if !strings.Contains(out.String(), "-listen") {
			t.Errorf("%s: usage does not mention the listen option: %q", arg, out.String())
		}
	}
}

func TestConfigurationIgnoresTheEnvironment(t *testing.T) {
	for _, name := range []string{"GATEWAY_LISTEN", "LISTEN", "LISTEN_ADDR", "PORT", "KUBECONFIG", "GATEWAY_UPSTREAM", "UPSTREAM_URL"} {
		t.Setenv(name, "0.0.0.0:80")
	}
	cfg, err := ParseFlags(nil, &bytes.Buffer{})
	if err != nil || cfg.Listen != DefaultListen {
		t.Fatalf("environment changed the configuration: %+v, %v", cfg, err)
	}
}
