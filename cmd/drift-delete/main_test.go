package main

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/dynamic"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	clienttesting "k8s.io/client-go/testing"
)

// These tests use the client-go fake dynamic client and never touch a cluster. The fake records the actual
// DELETE action (resource, namespace, name and DeleteOptions), which is what the helper's contract is: the
// request itself carries the recorded UID as a precondition. The fake does not enforce preconditions, so the
// tests that need the API server's behavior install a reactor that emulates it (a precondition UID that
// differs from the stored object's UID is a 409 Conflict); that emulation is the server's documented
// semantics, not a measurement of a real server.

func obj(apiVersion, kind, ns, name, uid string) *unstructured.Unstructured {
	u := &unstructured.Unstructured{Object: map[string]any{"apiVersion": apiVersion, "kind": kind, "metadata": map[string]any{"name": name, "uid": uid}}}
	if ns != "" {
		u.SetNamespace(ns)
	}
	return u
}

var fixtures = map[string]*unstructured.Unstructured{
	"Agent":     obj("agentplane.io/v1alpha1", "Agent", "p1t6-abc", "drift-agent", "uid-agent"),
	"ConfigMap": obj("v1", "ConfigMap", "p1t6-abc", "drift-sentinel", "uid-sentinel"),
	"Tenant":    obj("agentplane.io/v1alpha1", "Tenant", "", "p1t6-abc", "uid-tenant"),
}

func newFake(objs ...runtime.Object) *dynamicfake.FakeDynamicClient {
	return dynamicfake.NewSimpleDynamicClient(runtime.NewScheme(), objs...)
}

func factoryFor(c dynamic.Interface, calls *[][2]string) ClientFactory {
	return func(kubeconfig, context string) (dynamic.Interface, error) {
		*calls = append(*calls, [2]string{kubeconfig, context})
		return c, nil
	}
}

func args(kind string) []string {
	f := fixtures[kind]
	a := []string{"--kubeconfig", "/private/kubeconfig", "--context", Context, "--kind", kind, "--name", f.GetName(), "--uid", string(f.GetUID())}
	if f.GetNamespace() != "" {
		a = append(a, "--namespace", f.GetNamespace())
	}
	return a
}

// emulateServerPreconditions makes the fake behave like the API server for DeleteOptions.preconditions.uid:
// a mismatch is a 409 Conflict and deletes nothing.
func emulateServerPreconditions(c *dynamicfake.FakeDynamicClient) {
	c.PrependReactor("delete", "*", func(a clienttesting.Action) (bool, runtime.Object, error) {
		d := a.(clienttesting.DeleteActionImpl)
		stored, err := c.Tracker().Get(d.GetResource(), d.GetNamespace(), d.GetName())
		if err != nil {
			return true, nil, err
		}
		if p := d.DeleteOptions.Preconditions; p != nil && p.UID != nil {
			if got := stored.(*unstructured.Unstructured).GetUID(); got != *p.UID {
				return true, nil, apierrors.NewConflict(d.GetResource().GroupResource(), d.GetName(),
					errors.New("Precondition failed: UID in precondition: "+string(*p.UID)+", UID in object meta: "+string(got)))
			}
		}
		return false, nil, nil // fall through to the tracker, which deletes
	})
}

func run(t *testing.T, c dynamic.Interface, a []string) (int, string, string, [][2]string) {
	t.Helper()
	var out, errb bytes.Buffer
	var calls [][2]string
	code := Run(a, &out, &errb, factoryFor(c, &calls))
	return code, out.String(), errb.String(), calls
}

func TestTheAllowlistIsExactlyAgentConfigMapAndTenant(t *testing.T) {
	want := map[string]schema.GroupVersionResource{
		"Agent":     {Group: "agentplane.io", Version: "v1alpha1", Resource: "agents"},
		"ConfigMap": {Group: "", Version: "v1", Resource: "configmaps"},
		"Tenant":    {Group: "agentplane.io", Version: "v1alpha1", Resource: "tenants"},
	}
	if len(Allowlist) != len(want) {
		t.Fatalf("the allowlist has %d entries, want exactly %d", len(Allowlist), len(want))
	}
	for k, gvr := range want {
		if got, ok := Allowlist[k]; !ok || got.gvr != gvr {
			t.Errorf("%s: %+v (present %v), want %+v", k, got.gvr, ok, gvr)
		}
	}
	if !Allowlist["Agent"].namespaced || !Allowlist["ConfigMap"].namespaced || Allowlist["Tenant"].namespaced {
		t.Error("Agent and ConfigMap are namespaced, Tenant is cluster-scoped")
	}
}

func TestEveryAllowedKindSendsOneDeleteWithTheRecordedUIDPreconditionAndNothingElse(t *testing.T) {
	for kind, f := range fixtures {
		t.Run(kind, func(t *testing.T) {
			c := newFake(f.DeepCopy())
			code, out, errs, calls := run(t, c, args(kind))
			if code != 0 || !strings.Contains(out, "deleted "+kind) {
				t.Fatalf("exit %d, out %q, err %q", code, out, errs)
			}
			if len(calls) != 1 || calls[0] != [2]string{"/private/kubeconfig", Context} {
				t.Errorf("the client factory got %v, want exactly the explicit kubeconfig and context", calls)
			}
			acts := c.Actions()
			if len(acts) != 1 {
				t.Fatalf("want exactly one API action, got %d: %v", len(acts), acts)
			}
			d, ok := acts[0].(clienttesting.DeleteActionImpl)
			if !ok || d.GetVerb() != "delete" {
				t.Fatalf("the action is %T %s, want a delete", acts[0], acts[0].GetVerb())
			}
			gvr := Allowlist[kind].gvr
			if d.GetResource() != gvr || d.GetNamespace() != f.GetNamespace() || d.GetName() != f.GetName() {
				t.Errorf("the delete targets %v %q/%q, want %v %q/%q", d.GetResource(), d.GetNamespace(), d.GetName(), gvr, f.GetNamespace(), f.GetName())
			}
			p := d.DeleteOptions.Preconditions
			if p == nil || p.UID == nil || *p.UID != types.UID(f.GetUID()) {
				t.Fatalf("DeleteOptions.Preconditions = %+v, want the recorded UID %s", p, f.GetUID())
			}
			if p.ResourceVersion != nil {
				t.Error("the helper preconditions the UID only")
			}
			if d.DeleteOptions.PropagationPolicy == nil || *d.DeleteOptions.PropagationPolicy != metav1.DeletePropagationBackground {
				t.Errorf("propagation = %v, want background (no waiting, no foreground)", d.DeleteOptions.PropagationPolicy)
			}
			if d.DeleteOptions.GracePeriodSeconds != nil {
				t.Error("nothing is forced: no grace period override")
			}
			if _, err := c.Tracker().Get(gvr, f.GetNamespace(), f.GetName()); !apierrors.IsNotFound(err) {
				t.Errorf("the object should be gone: %v", err)
			}
		})
	}
}

func TestAStaleUIDIsRejectedAndTheSameNameReplacementSurvives(t *testing.T) {
	for kind, f := range fixtures {
		t.Run(kind, func(t *testing.T) {
			replacement := f.DeepCopy()
			replacement.SetUID("uid-of-the-replacement") // same name, same namespace, another instance
			c := newFake(replacement)
			emulateServerPreconditions(c)

			code, out, errs, _ := run(t, c, args(kind)) // the helper holds the RECORDED uid, not the replacement's
			if code != 3 {
				t.Fatalf("exit %d, want 3 (precondition failed); out %q err %q", code, out, errs)
			}
			if !strings.Contains(errs, "precondition failed") || strings.Contains(out, "deleted") {
				t.Errorf("message: out %q err %q", out, errs)
			}
			gvr := Allowlist[kind].gvr
			got, err := c.Tracker().Get(gvr, f.GetNamespace(), f.GetName())
			if err != nil {
				t.Fatalf("the replacement was deleted: %v", err)
			}
			if got.(*unstructured.Unstructured).GetUID() != "uid-of-the-replacement" {
				t.Errorf("the replacement changed: %v", got)
			}
			// the request that reached the (emulated) server carried the precondition
			d := c.Actions()[0].(clienttesting.DeleteActionImpl)
			if d.DeleteOptions.Preconditions == nil || *d.DeleteOptions.Preconditions.UID != types.UID(f.GetUID()) {
				t.Errorf("the delete did not carry the recorded UID: %+v", d.DeleteOptions)
			}
		})
	}
}

func TestControlTheEmulatedServerAcceptsTheMatchingUIDAndWouldDeleteWithoutAPrecondition(t *testing.T) {
	// The emulation must discriminate: it deletes on a matching UID...
	f := fixtures["Agent"]
	c := newFake(f.DeepCopy())
	emulateServerPreconditions(c)
	if code, _, errs, _ := run(t, c, args("Agent")); code != 0 {
		t.Fatalf("a matching UID must delete: exit %d %s", code, errs)
	}
	// ...and a name-only delete (no precondition) of a replacement succeeds, which is exactly the race the
	// precondition closes. Without this control the stale-UID test above could pass for the wrong reason.
	replacement := f.DeepCopy()
	replacement.SetUID("uid-of-the-replacement")
	c2 := newFake(replacement)
	emulateServerPreconditions(c2)
	gvr := Allowlist["Agent"].gvr
	if err := c2.Resource(gvr).Namespace(f.GetNamespace()).Delete(context.Background(), f.GetName(), metav1.DeleteOptions{}); err != nil {
		t.Fatalf("a delete without a precondition must succeed on the emulated server: %v", err)
	}
	if _, err := c2.Tracker().Get(gvr, f.GetNamespace(), f.GetName()); !apierrors.IsNotFound(err) {
		t.Error("the name-only delete should have removed the replacement")
	}
}

func TestNotFoundIsSuccessfulCleanup(t *testing.T) {
	for kind := range fixtures {
		c := newFake() // nothing there
		code, out, errs, _ := run(t, c, args(kind))
		if code != 0 || !strings.Contains(out, "absent "+kind) || errs != "" {
			t.Errorf("%s: exit %d out %q err %q, want success and 'absent'", kind, code, out, errs)
		}
		if n := len(c.Actions()); n != 1 || c.Actions()[0].GetVerb() != "delete" {
			t.Errorf("%s: actions %v, want only the delete", kind, c.Actions())
		}
	}
}

func TestAnyOtherServerErrorIsAFailure(t *testing.T) {
	c := newFake(fixtures["Agent"].DeepCopy())
	c.PrependReactor("delete", "*", func(clienttesting.Action) (bool, runtime.Object, error) {
		return true, nil, apierrors.NewForbidden(schema.GroupResource{Resource: "agents"}, "drift-agent", errors.New("no"))
	})
	code, _, errs, _ := run(t, c, args("Agent"))
	if code != 1 || !strings.Contains(errs, "failed") {
		t.Errorf("exit %d err %q, want 1", code, errs)
	}
}

func TestInvalidOrMissingArgumentsAreUsageErrorsAndNoClientIsBuilt(t *testing.T) {
	good := args("Agent")
	with := func(drop string, repl ...string) []string {
		var out []string
		for i := 0; i < len(good); i++ {
			if good[i] == drop {
				i++
				continue
			}
			out = append(out, good[i])
		}
		return append(out, repl...)
	}
	cases := map[string][]string{
		"no arguments":                          {},
		"no kubeconfig":                         with("--kubeconfig"),
		"no context":                            with("--context"),
		"another context":                       with("--context", "--context", "kind-agentplane"),
		"the user's own context":                with("--context", "--context", "gke_prod"),
		"no kind":                               with("--kind"),
		"a kind outside the allowlist":          with("--kind", "--kind", "Secret"),
		"Namespace":                             with("--kind", "--kind", "Namespace"),
		"Deployment":                            with("--kind", "--kind", "Deployment"),
		"lowercase kind":                        with("--kind", "--kind", "agent"),
		"no name":                               with("--name"),
		"no uid":                                with("--uid"),
		"an empty uid":                          with("--uid", "--uid", ""),
		"a namespaced kind without a namespace": with("--namespace"),
		"a positional argument":                 append(append([]string{}, good...), "extra"),
		"an unknown flag":                       append(append([]string{}, good...), "--all"),
		"Tenant with a namespace":               {"--kubeconfig", "/k", "--context", Context, "--kind", "Tenant", "--name", "t", "--uid", "u", "--namespace", "ns"},
	}
	for name, a := range cases {
		c := newFake()
		code, _, _, calls := run(t, c, a)
		if code != 2 {
			t.Errorf("%s: exit %d, want 2", name, code)
		}
		if len(calls) != 0 || len(c.Actions()) != 0 {
			t.Errorf("%s: a client or an API call happened (%v, %v)", name, calls, c.Actions())
		}
	}
}

func writeKubeconfig(t *testing.T, path, current string, contexts map[string]string) {
	t.Helper()
	var b strings.Builder
	b.WriteString("apiVersion: v1\nkind: Config\ncurrent-context: " + current + "\nclusters:\n")
	for ctx, server := range contexts {
		b.WriteString("- name: c-" + ctx + "\n  cluster:\n    server: " + server + "\n")
	}
	b.WriteString("users:\n- name: u\n  user:\n    token: not-a-real-token\ncontexts:\n")
	for ctx := range contexts {
		b.WriteString("- name: " + ctx + "\n  context:\n    cluster: c-" + ctx + "\n    user: u\n")
	}
	if err := os.WriteFile(path, []byte(b.String()), 0o600); err != nil {
		t.Fatal(err)
	}
}

func TestOnlyTheExplicitKubeconfigAndContextAreUsedNeverTheAmbientOnes(t *testing.T) {
	dir := t.TempDir()
	explicit := filepath.Join(dir, "explicit")
	ambient := filepath.Join(dir, "ambient-env")
	home := filepath.Join(dir, "home")
	if err := os.MkdirAll(filepath.Join(home, ".kube"), 0o700); err != nil {
		t.Fatal(err)
	}
	// the explicit file: the wanted context points at server A, its current-context is another one (server B)
	writeKubeconfig(t, explicit, "someone-elses-context", map[string]string{Context: "https://127.0.0.1:6001", "someone-elses-context": "https://127.0.0.1:6002"})
	// a different file in $KUBECONFIG and another in the default location, each with the same context name
	writeKubeconfig(t, ambient, Context, map[string]string{Context: "https://127.0.0.1:6003"})
	writeKubeconfig(t, filepath.Join(home, ".kube", "config"), Context, map[string]string{Context: "https://127.0.0.1:6004"})
	t.Setenv("KUBECONFIG", ambient)
	t.Setenv("HOME", home)

	cfg, err := ExplicitRESTConfig(explicit, Context)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Host != "https://127.0.0.1:6001" {
		t.Errorf("host = %s: the explicit file's wanted context is https://127.0.0.1:6001; the current context (6002), $KUBECONFIG (6003) and the default file (6004) must not be used", cfg.Host)
	}
	if _, err := ExplicitRESTConfig(explicit, "no-such-context"); err == nil {
		t.Error("an unknown context must be an error, not a fallback to the current context")
	}
	if _, err := ExplicitRESTConfig(filepath.Join(dir, "missing"), Context); err == nil {
		t.Error("a missing explicit file must be an error, not a fallback to the default file")
	}
}
