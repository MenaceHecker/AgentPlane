package main

import (
	"context"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"k8s.io/client-go/rest"

	"github.com/MenaceHecker/AgentPlane/internal/manager"
)

// neverStart fails the test if the manager would have been started.
func neverStart(t *testing.T) starter {
	return func(context.Context, *rest.Config, manager.Options) error {
		t.Error("the manager was started although the command line is invalid")
		return nil
	}
}

// kubeconfigFile writes a kubeconfig that is only parsed, never connected to.
func kubeconfigFile(t *testing.T) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "kubeconfig")
	cfg := "apiVersion: v1\nkind: Config\ncurrent-context: c\nclusters:\n- name: c\n  cluster:\n    server: https://127.0.0.1:1\nusers:\n- name: u\n  user:\n    token: not-a-real-token\ncontexts:\n- name: c\n  context:\n    cluster: c\n    user: u\n"
	if err := os.WriteFile(path, []byte(cfg), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestRefusesToGuessACluster(t *testing.T) {
	// No --kubeconfig and not in a cluster: it must not fall back to $KUBECONFIG or ~/.kube/config.
	t.Setenv("KUBERNETES_SERVICE_HOST", "")
	t.Setenv("KUBERNETES_SERVICE_PORT", "")
	t.Setenv("KUBECONFIG", t.TempDir()+"/does-not-matter")
	err := run(context.Background(), []string{"--leader-election-namespace", "default"}, neverStart(t))
	if err == nil || !strings.Contains(err.Error(), "refusing to guess a cluster") {
		t.Fatalf("run without --kubeconfig = %v, want a refusal to guess a cluster", err)
	}
}

func TestRefusesNonLoopbackAndConflictingAddressesBeforeLoadingAnyConfig(t *testing.T) {
	for _, args := range [][]string{
		{"--metrics-bind-address", "0.0.0.0:8082"},
		{"--health-probe-bind-address", ":8083"},
		{"--metrics-bind-address", "127.0.0.1:9000", "--health-probe-bind-address", "127.0.0.1:9000"},
		{"--health-probe-bind-address", "127.0.0.1:99999"},
	} {
		// A nonexistent --kubeconfig proves the address check happens first: that error would differ.
		err := run(context.Background(), append(args, "--leader-election-namespace", "default", "--kubeconfig", "/nonexistent/kubeconfig"), neverStart(t))
		if err == nil || strings.Contains(err.Error(), "/nonexistent/kubeconfig") {
			t.Errorf("run(%v) = %v, want an address error before any kubeconfig is read", args, err)
		}
	}
}

func TestAMissingKubeconfigFileIsAnError(t *testing.T) {
	err := run(context.Background(), []string{"--leader-election-namespace", "default", "--kubeconfig", "/nonexistent/kubeconfig"}, neverStart(t))
	if err == nil || !strings.Contains(err.Error(), "/nonexistent/kubeconfig") {
		t.Fatalf("run = %v, want an error naming the missing file", err)
	}
}

func TestWebhookFlagsNeedBothAndStayOnLoopbackBeforeAnyConfigIsLoaded(t *testing.T) {
	for _, args := range [][]string{
		{"--webhook-bind-address", "127.0.0.1:9443"},
		{"--webhook-cert-dir", "/certs"},
		{"--webhook-bind-address", "0.0.0.0:9443", "--webhook-cert-dir", "/certs"},
		{"--webhook-bind-address", "127.0.0.1:8082", "--webhook-cert-dir", "/certs"},
	} {
		err := run(context.Background(), append(args, "--leader-election-namespace", "default", "--kubeconfig", "/nonexistent/kubeconfig"), neverStart(t))
		if err == nil || strings.Contains(err.Error(), "/nonexistent/kubeconfig") {
			t.Errorf("run(%v) = %v, want an option error before any kubeconfig is read", args, err)
		}
	}
}

func TestTheLeaderElectionNamespaceIsRequiredAndValidatedBeforeAnyConfigIsLoaded(t *testing.T) {
	for name, args := range map[string][]string{
		"missing":          {},
		"empty":            {"--leader-election-namespace", ""},
		"uppercase":        {"--leader-election-namespace", "Default"},
		"has a dot":        {"--leader-election-namespace", "a.b"},
		"has a slash":      {"--leader-election-namespace", "a/b"},
		"starts with dash": {"--leader-election-namespace", "-x"},
		"too long":         {"--leader-election-namespace", strings.Repeat("a", 64)},
	} {
		err := run(context.Background(), append(args, "--kubeconfig", "/nonexistent/kubeconfig"), neverStart(t))
		if err == nil || strings.Contains(err.Error(), "/nonexistent/kubeconfig") || !strings.Contains(err.Error(), "leader election namespace") {
			t.Errorf("%s: run = %v, want a leader election namespace error before any kubeconfig is read", name, err)
		}
	}
}

func TestNoFlagOrEnvironmentVariableCanDisableLeaderElection(t *testing.T) {
	for _, flagName := range []string{"--leader-elect=false", "--leader-election=false", "--disable-leader-election", "--enable-leader-election=false", "--leader-election-disable"} {
		err := run(context.Background(), []string{flagName, "--leader-election-namespace", "default", "--kubeconfig", kubeconfigFile(t)}, neverStart(t))
		if err == nil || !strings.Contains(err.Error(), "flag provided but not defined") {
			t.Errorf("%s: run = %v, want the unknown-flag error", flagName, err)
		}
	}
	for _, v := range []string{"LEADER_ELECT", "LEADER_ELECTION", "ENABLE_LEADER_ELECTION", "DISABLE_LEADER_ELECTION", "LEADER_ELECTION_DISABLE", "LEADER_ELECTION_NAMESPACE", "POD_NAMESPACE"} {
		t.Setenv(v, "false")
	}
	var got manager.Options
	called := false
	err := run(context.Background(), []string{"--leader-election-namespace", "default", "--kubeconfig", kubeconfigFile(t)}, func(_ context.Context, _ *rest.Config, o manager.Options) error {
		got, called = o, true
		return nil
	})
	if err != nil || !called {
		t.Fatalf("run = %v, called %v", err, called)
	}
	if got.DisableLeaderElection {
		t.Error("election was disabled by the command")
	}
	if got.LeaderElectionNamespace != "default" {
		t.Errorf("the election namespace = %q, want the explicit flag value, not an environment variable", got.LeaderElectionNamespace)
	}
}

func TestRunReturnsAsSoonAsTheManagerReturnsAndPropagatesItsError(t *testing.T) {
	args := []string{"--leader-election-namespace", "default", "--kubeconfig", kubeconfigFile(t)}
	for _, want := range []error{nil, context.Canceled} {
		after := false
		err := run(context.Background(), args, func(context.Context, *rest.Config, manager.Options) error { return want })
		after = true // reached only once run has returned
		if err != want || !after {
			t.Errorf("run returned %v, want %v", err, want)
		}
	}
}

// With election on, nothing may run after manager.Run returns (a stop may have timed out with work still
// running), so the command must do nothing but exit. main must therefore consist of exactly one statement: run, then exit.
func TestMainDoesNothingAfterTheManagerReturnsExceptExit(t *testing.T) {
	fset := token.NewFileSet()
	f, err := parser.ParseFile(fset, "main.go", nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	var body *ast.BlockStmt
	for _, d := range f.Decls {
		if fn, ok := d.(*ast.FuncDecl); ok && fn.Name.Name == "main" {
			body = fn.Body
		}
	}
	if body == nil || len(body.List) != 1 {
		t.Fatalf("main must be a single `if err := run(...); err != nil { report; os.Exit(1) }` statement")
	}
	ifs, ok := body.List[0].(*ast.IfStmt)
	if !ok || ifs.Else != nil || len(ifs.Body.List) != 2 {
		t.Fatal("main must be one if statement that prints the error and exits, with no else branch or extra work")
	}
	init, ok := ifs.Init.(*ast.AssignStmt)
	if !ok || len(init.Rhs) != 1 {
		t.Fatal("main must start with err := run(...)")
	}
	call, ok := init.Rhs[0].(*ast.CallExpr)
	if !ok || call.Fun.(*ast.Ident).Name != "run" {
		t.Fatal("main must call run directly")
	}
	last, ok := ifs.Body.List[1].(*ast.ExprStmt)
	if !ok {
		t.Fatal("the last statement of the error branch must be os.Exit(1)")
	}
	sel := last.X.(*ast.CallExpr).Fun.(*ast.SelectorExpr)
	if sel.Sel.Name != "Exit" || sel.X.(*ast.Ident).Name != "os" {
		t.Fatal("the last statement of the error branch must be os.Exit(1)")
	}
}
