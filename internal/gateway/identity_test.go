package gateway

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"testing"

	authv1 "k8s.io/api/authentication/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

// Synthetic fixtures. Every UID, name and token here is invented; nothing is a real credential.
const (
	fxNS       = "team-a"
	fxAgent    = "planner"
	fxTenantID = "uid-tenant-1"
	fxAgentID  = "uid-agent-1"
	fxSAID     = "uid-sa-1"
	fxToken    = "synthetic-token-AAAA"
)

// fakeAPI is a configurable synthetic API. It records every operation in order so tests can assert the exact
// allowed trace, and it never retains anything between calls: every call reads the current fields.
type fakeAPI struct {
	trace []string

	status    *authv1.TokenReviewStatus
	reviewErr error
	ns        *corev1.Namespace
	nsErr     error
	tenant    *v1alpha1.Tenant
	tenantErr error
	agent     *v1alpha1.Agent
	agentErr  error
	sa        *corev1.ServiceAccount
	saErr     error

	lastToken string
	onCall    func(op string)
}

func (f *fakeAPI) rec(op string) {
	f.trace = append(f.trace, op)
	if f.onCall != nil {
		f.onCall(op)
	}
}

func (f *fakeAPI) Review(_ context.Context, token string) (*authv1.TokenReviewStatus, error) {
	f.rec("review")
	f.lastToken = token
	return f.status, f.reviewErr
}
func (f *fakeAPI) Namespace(_ context.Context, name string) (*corev1.Namespace, error) {
	f.rec("namespace/" + name)
	return f.ns, f.nsErr
}
func (f *fakeAPI) Tenant(_ context.Context, name string) (*v1alpha1.Tenant, error) {
	f.rec("tenant/" + name)
	return f.tenant, f.tenantErr
}
func (f *fakeAPI) Agent(_ context.Context, namespace, name string) (*v1alpha1.Agent, error) {
	f.rec("agent/" + namespace + "/" + name)
	return f.agent, f.agentErr
}
func (f *fakeAPI) ServiceAccount(_ context.Context, namespace, name string) (*corev1.ServiceAccount, error) {
	f.rec("serviceaccount/" + namespace + "/" + name)
	return f.sa, f.saErr
}

func yes() *bool { b := true; return &b }

// goodAPI is a fully valid, consistent world.
func goodAPI() *fakeAPI {
	agent := &v1alpha1.Agent{ObjectMeta: metav1.ObjectMeta{Name: fxAgent, Namespace: fxNS, UID: types.UID(fxAgentID)}}
	tenant := &v1alpha1.Tenant{ObjectMeta: metav1.ObjectMeta{Name: fxNS, UID: types.UID(fxTenantID)}}
	return &fakeAPI{
		status: &authv1.TokenReviewStatus{
			Authenticated: true,
			Audiences:     []string{Audience},
			User:          authv1.UserInfo{Username: "system:serviceaccount:" + fxNS + ":" + fxAgent, UID: fxSAID},
		},
		ns: &corev1.Namespace{
			ObjectMeta: metav1.ObjectMeta{Name: fxNS, UID: "uid-ns-1", Labels: map[string]string{labelTenant: fxNS, labelTenantUID: fxTenantID}},
			Status:     corev1.NamespaceStatus{Phase: corev1.NamespaceActive},
		},
		tenant: tenant,
		agent:  agent,
		sa: &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{
			Name: fxAgent, Namespace: fxNS, UID: types.UID(fxSAID),
			Labels: map[string]string{labelTenant: fxNS, labelTenantUID: fxTenantID, labelAgent: fxAgent, labelAgentUID: fxAgentID},
			OwnerReferences: []metav1.OwnerReference{{
				APIVersion: v1alpha1.GroupVersion.String(), Kind: "Agent", Name: fxAgent, UID: types.UID(fxAgentID), Controller: yes(),
			}},
		}},
	}
}

var wantIdentity = Identity{Namespace: fxNS, Tenant: fxNS, TenantUID: fxTenantID, Agent: fxAgent, AgentUID: fxAgentID, ServiceAccountUID: fxSAID}

var goodTrace = []string{"review", "namespace/" + fxNS, "tenant/" + fxNS, "agent/" + fxNS + "/" + fxAgent, "serviceaccount/" + fxNS + "/" + fxAgent}

func identify(f *fakeAPI) (Identity, error) {
	return NewAuthenticator(f).Identify(context.Background(), fxToken)
}

func TestIdentityValidMappingReturnsExactIdentityAndTrace(t *testing.T) {
	f := goodAPI()
	id, err := identify(f)
	if err != nil {
		t.Fatalf("a fully valid world must map: %v", err)
	}
	if id != wantIdentity {
		t.Fatalf("identity = %+v, want %+v", id, wantIdentity)
	}
	if !reflect.DeepEqual(f.trace, goodTrace) {
		t.Fatalf("trace = %v, want exactly %v", f.trace, goodTrace)
	}
	if f.lastToken != fxToken {
		t.Fatal("the credential must reach TokenReview unchanged")
	}
}

// A deny-all or no-op Identifier cannot satisfy the test above; this guards the opposite failure too: a
// permissive one cannot satisfy every denial below.
func TestIdentityNilAndEmptyInputsFailClosed(t *testing.T) {
	var nilAuth *Authenticator
	if _, err := nilAuth.Identify(context.Background(), fxToken); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("nil authenticator: %v", err)
	}
	if _, err := NewAuthenticator(nil).Identify(context.Background(), fxToken); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("nil API: %v", err)
	}
	if _, err := NewAuthenticator(goodAPI()).Identify(context.Background(), ""); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("empty token: %v", err)
	}
}

func TestTokenReviewClassification(t *testing.T) {
	cases := []struct {
		name  string
		edit  func(f *fakeAPI)
		want  error
		reads bool
	}{
		{"api error", func(f *fakeAPI) { f.reviewErr = errors.New("boom") }, ErrUnavailable, false},
		{"api forbidden", func(f *fakeAPI) {
			f.reviewErr = apierrors.NewForbidden(schema.GroupResource{Resource: "tokenreviews"}, "", errors.New("rbac"))
		}, ErrUnavailable, false},
		{"nil status", func(f *fakeAPI) { f.status = nil }, ErrUnavailable, false},
		{"status error beats authenticated", func(f *fakeAPI) { f.status.Error = "verifier down" }, ErrUnavailable, false},
		{"status error with unauthenticated", func(f *fakeAPI) { f.status.Error = "x"; f.status.Authenticated = false }, ErrUnavailable, false},
		{"not authenticated", func(f *fakeAPI) { f.status.Authenticated = false }, ErrUnauthenticated, false},
		{"no audiences", func(f *fakeAPI) { f.status.Audiences = nil }, ErrUnauthenticated, false},
		{"empty audiences", func(f *fakeAPI) { f.status.Audiences = []string{} }, ErrUnauthenticated, false},
		{"api default audience only", func(f *fakeAPI) { f.status.Audiences = []string{"https://kubernetes.default.svc"} }, ErrUnauthenticated, false},
		{"unrelated audience", func(f *fakeAPI) { f.status.Audiences = []string{"other"} }, ErrUnauthenticated, false},
		{"audience prefix not accepted", func(f *fakeAPI) { f.status.Audiences = []string{Audience + "x"} }, ErrUnauthenticated, false},
		{"audience among others", func(f *fakeAPI) { f.status.Audiences = []string{"other", Audience} }, nil, true},
		{"empty username", func(f *fakeAPI) { f.status.User.Username = "" }, ErrForbidden, false},
		{"empty uid", func(f *fakeAPI) { f.status.User.UID = "" }, ErrForbidden, false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			f := goodAPI()
			c.edit(f)
			_, err := identify(f)
			if c.want == nil {
				if err != nil {
					t.Fatalf("unexpected %v", err)
				}
				return
			}
			if !errors.Is(err, c.want) {
				t.Fatalf("err = %v, want %v", err, c.want)
			}
			if len(f.trace) != 1 || f.trace[0] != "review" {
				t.Fatalf("authentication failure must not read any object: %v", f.trace)
			}
		})
	}
}

func TestTokenReviewDoesNotUseEchoedRequestAudience(t *testing.T) {
	// Only status.audiences is evidence; the Authenticator never sees spec.audiences at all.
	f := goodAPI()
	f.status.Audiences = nil
	if _, err := identify(f); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("err = %v", err)
	}
}

func TestIdentityPrincipalMustBeCanonical(t *testing.T) {
	bad := []string{
		"", "alice", "system:node:n1", "system:serviceaccount:", "system:serviceaccount:team-a",
		"system:serviceaccount:team-a:", "system:serviceaccount::planner", "system:serviceaccount:team-a:planner:extra",
		"SYSTEM:serviceaccount:team-a:planner", "system:serviceaccount:Team-A:planner", "system:serviceaccount:team_a:planner",
		"system:serviceaccount:team-a:Planner", " system:serviceaccount:team-a:planner", "system:serviceaccount:team-a:planner ",
		"system:serviceaccount:team-a:planner\n", "system:serviceaccounts:team-a:planner", "system:serviceaccount:team-a:pl/anner",
		"system:serviceaccount:" + strings.Repeat("a", 64) + ":planner",
	}
	for _, name := range bad {
		t.Run(fmt.Sprintf("%q", name), func(t *testing.T) {
			f := goodAPI()
			f.status.User.Username = name
			_, err := identify(f)
			if !errors.Is(err, ErrForbidden) {
				t.Fatalf("err = %v, want forbidden", err)
			}
			if len(f.trace) != 1 {
				t.Fatalf("a non-canonical principal must not trigger any read: %v", f.trace)
			}
		})
	}
}

func TestIdentityGroupsAndExtraDoNotChooseTheMapping(t *testing.T) {
	f := goodAPI()
	f.status.User.Groups = []string{"system:serviceaccounts:other", "agentplane:tenant:other"}
	f.status.User.Extra = map[string]authv1.ExtraValue{"authentication.kubernetes.io/pod-name": {"x"}, "tenant": {"other"}}
	id, err := identify(f)
	if err != nil || id != wantIdentity {
		t.Fatalf("groups/extra must be ignored: %+v, %v", id, err)
	}
	if got := fmt.Sprintf("%+v", id); strings.Contains(got, "other") {
		t.Fatalf("the identity leaked UserInfo: %s", got)
	}
}

func notFound(resource string) error {
	return apierrors.NewNotFound(schema.GroupResource{Resource: resource}, "x")
}

func TestMappingEveryDefectIsForbiddenOrUnavailable(t *testing.T) {
	now := metav1.Now()
	cases := []struct {
		name string
		edit func(f *fakeAPI)
		want error
		last string // the last operation that must have been attempted: nothing later may run
	}{
		{"namespace not found", func(f *fakeAPI) { f.nsErr = notFound("namespaces") }, ErrForbidden, "namespace/" + fxNS},
		{"namespace read 5xx", func(f *fakeAPI) { f.nsErr = apierrors.NewInternalError(errors.New("x")) }, ErrUnavailable, "namespace/" + fxNS},
		{"namespace read 403", func(f *fakeAPI) { f.nsErr = apierrors.NewForbidden(schema.GroupResource{}, "", errors.New("x")) }, ErrUnavailable, "namespace/" + fxNS},
		{"namespace read 429", func(f *fakeAPI) { f.nsErr = apierrors.NewTooManyRequests("x", 1) }, ErrUnavailable, "namespace/" + fxNS},
		{"namespace nil", func(f *fakeAPI) { f.ns = nil }, ErrForbidden, "namespace/" + fxNS},
		{"namespace wrong name", func(f *fakeAPI) { f.ns.Name = "other" }, ErrForbidden, "namespace/" + fxNS},
		{"namespace terminating phase", func(f *fakeAPI) { f.ns.Status.Phase = corev1.NamespaceTerminating }, ErrForbidden, "namespace/" + fxNS},
		{"namespace empty phase", func(f *fakeAPI) { f.ns.Status.Phase = "" }, ErrForbidden, "namespace/" + fxNS},
		{"namespace deleting", func(f *fakeAPI) { f.ns.DeletionTimestamp = &now }, ErrForbidden, "namespace/" + fxNS},
		{"namespace no uid", func(f *fakeAPI) { f.ns.UID = "" }, ErrForbidden, "namespace/" + fxNS},
		{"namespace tenant label missing", func(f *fakeAPI) { delete(f.ns.Labels, labelTenant) }, ErrForbidden, "namespace/" + fxNS},
		{"namespace tenant label wrong", func(f *fakeAPI) { f.ns.Labels[labelTenant] = "other" }, ErrForbidden, "namespace/" + fxNS},
		{"namespace tenant uid label missing", func(f *fakeAPI) { delete(f.ns.Labels, labelTenantUID) }, ErrForbidden, "namespace/" + fxNS},
		{"namespace tenant uid label empty", func(f *fakeAPI) { f.ns.Labels[labelTenantUID] = "" }, ErrForbidden, "namespace/" + fxNS},
		{"tenant not found", func(f *fakeAPI) { f.tenantErr = notFound("tenants") }, ErrForbidden, "tenant/" + fxNS},
		{"tenant read failure", func(f *fakeAPI) { f.tenantErr = errors.New("decode") }, ErrUnavailable, "tenant/" + fxNS},
		{"tenant nil", func(f *fakeAPI) { f.tenant = nil }, ErrForbidden, "tenant/" + fxNS},
		{"tenant wrong name", func(f *fakeAPI) { f.tenant.Name = "other" }, ErrForbidden, "tenant/" + fxNS},
		{"tenant recreated uid differs from label", func(f *fakeAPI) { f.tenant.UID = "uid-tenant-2" }, ErrForbidden, "tenant/" + fxNS},
		{"tenant no uid", func(f *fakeAPI) { f.tenant.UID = ""; f.ns.Labels[labelTenantUID] = "" }, ErrForbidden, "namespace/" + fxNS},
		{"tenant deleting", func(f *fakeAPI) { f.tenant.DeletionTimestamp = &now }, ErrForbidden, "tenant/" + fxNS},
		{"agent not found", func(f *fakeAPI) { f.agentErr = notFound("agents") }, ErrForbidden, "agent/" + fxNS + "/" + fxAgent},
		{"agent read failure", func(f *fakeAPI) { f.agentErr = errors.New("tls") }, ErrUnavailable, "agent/" + fxNS + "/" + fxAgent},
		{"agent nil", func(f *fakeAPI) { f.agent = nil }, ErrForbidden, "agent/" + fxNS + "/" + fxAgent},
		{"agent wrong name", func(f *fakeAPI) { f.agent.Name = "other" }, ErrForbidden, "agent/" + fxNS + "/" + fxAgent},
		{"agent wrong namespace", func(f *fakeAPI) { f.agent.Namespace = "other" }, ErrForbidden, "agent/" + fxNS + "/" + fxAgent},
		{"agent no uid", func(f *fakeAPI) { f.agent.UID = "" }, ErrForbidden, "agent/" + fxNS + "/" + fxAgent},
		{"agent deleting", func(f *fakeAPI) { f.agent.DeletionTimestamp = &now }, ErrForbidden, "agent/" + fxNS + "/" + fxAgent},
		{"serviceaccount not found", func(f *fakeAPI) { f.saErr = notFound("serviceaccounts") }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"serviceaccount read failure", func(f *fakeAPI) { f.saErr = errors.New("x") }, ErrUnavailable, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"serviceaccount nil", func(f *fakeAPI) { f.sa = nil }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"serviceaccount wrong name", func(f *fakeAPI) { f.sa.Name = "other" }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"serviceaccount wrong namespace", func(f *fakeAPI) { f.sa.Namespace = "other" }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"serviceaccount no uid", func(f *fakeAPI) { f.sa.UID = "" }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"serviceaccount recreated (uid differs from token)", func(f *fakeAPI) { f.sa.UID = "uid-sa-2" }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"serviceaccount deleting", func(f *fakeAPI) { f.sa.DeletionTimestamp = &now }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa tenant label missing", func(f *fakeAPI) { delete(f.sa.Labels, labelTenant) }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa tenant label wrong", func(f *fakeAPI) { f.sa.Labels[labelTenant] = "other" }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa tenant uid label wrong", func(f *fakeAPI) { f.sa.Labels[labelTenantUID] = "uid-tenant-2" }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa agent label wrong", func(f *fakeAPI) { f.sa.Labels[labelAgent] = "other" }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa agent label missing", func(f *fakeAPI) { delete(f.sa.Labels, labelAgent) }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa agent uid label wrong (agent recreated)", func(f *fakeAPI) { f.sa.Labels[labelAgentUID] = "uid-agent-0" }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa agent uid label missing", func(f *fakeAPI) { delete(f.sa.Labels, labelAgentUID) }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa no owner", func(f *fakeAPI) { f.sa.OwnerReferences = nil }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa owner not controller", func(f *fakeAPI) { f.sa.OwnerReferences[0].Controller = nil }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa owner controller false", func(f *fakeAPI) { b := false; f.sa.OwnerReferences[0].Controller = &b }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa owner wrong uid", func(f *fakeAPI) { f.sa.OwnerReferences[0].UID = "uid-agent-0" }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa owner wrong name", func(f *fakeAPI) { f.sa.OwnerReferences[0].Name = "other" }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa owner wrong kind", func(f *fakeAPI) { f.sa.OwnerReferences[0].Kind = "Tenant" }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa owner wrong apiVersion", func(f *fakeAPI) { f.sa.OwnerReferences[0].APIVersion = "agentplane.io/v1" }, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa two controller owners", func(f *fakeAPI) {
			second := f.sa.OwnerReferences[0]
			second.Name, second.UID = "other", "uid-other"
			f.sa.OwnerReferences = append(f.sa.OwnerReferences, second)
		}, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
		{"sa duplicate identical controller owners", func(f *fakeAPI) {
			f.sa.OwnerReferences = append(f.sa.OwnerReferences, f.sa.OwnerReferences[0])
		}, ErrForbidden, "serviceaccount/" + fxNS + "/" + fxAgent},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			f := goodAPI()
			c.edit(f)
			id, err := identify(f)
			if !errors.Is(err, c.want) {
				t.Fatalf("err = %v, want %v", err, c.want)
			}
			if id != (Identity{}) {
				t.Fatalf("a failed mapping returned an identity: %+v", id)
			}
			if got := f.trace[len(f.trace)-1]; got != c.last {
				t.Fatalf("last operation = %q, want %q (nothing after a failed check may run); trace %v", got, c.last, f.trace)
			}
		})
	}
}

func TestMappingExtraLabelsAndNonControllerRefsDoNotConfer(t *testing.T) {
	f := goodAPI()
	f.sa.Labels["unrelated"] = "x"
	f.sa.OwnerReferences = append([]metav1.OwnerReference{{APIVersion: "v1", Kind: "ConfigMap", Name: "c", UID: "u"}}, f.sa.OwnerReferences...)
	if id, err := identify(f); err != nil || id != wantIdentity {
		t.Fatalf("extra labels and a non-controller owner are harmless: %+v %v", id, err)
	}
	g := goodAPI()
	g.sa.Labels = map[string]string{"unrelated": "x"}
	if _, err := identify(g); !errors.Is(err, ErrForbidden) {
		t.Fatalf("extra labels must never substitute for the four required ones: %v", err)
	}
}

func TestMappingAgentAndTenantNeedNoChildLabels(t *testing.T) {
	f := goodAPI()
	f.agent.Labels = nil
	f.tenant.Labels = nil
	if _, err := identify(f); err != nil {
		t.Fatalf("Agent and Tenant objects do not need child labels: %v", err)
	}
}

func TestIdentityNoCacheAcrossObjectChanges(t *testing.T) {
	f := goodAPI()
	a := NewAuthenticator(f)
	if _, err := a.Identify(context.Background(), fxToken); err != nil {
		t.Fatal(err)
	}
	// The same credential, after the ServiceAccount is replaced: a stale positive mapping must not be reused.
	f.sa.UID = "uid-sa-2"
	if _, err := a.Identify(context.Background(), fxToken); !errors.Is(err, ErrForbidden) {
		t.Fatalf("UID replacement: %v", err)
	}
	f.sa.UID = types.UID(fxSAID)
	f.agentErr = notFound("agents") // deletion
	if _, err := a.Identify(context.Background(), fxToken); !errors.Is(err, ErrForbidden) {
		t.Fatalf("deletion: %v", err)
	}
	f.agentErr = nil
	f.status.Authenticated = false // the token is no longer valid
	if _, err := a.Identify(context.Background(), fxToken); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("revocation: %v", err)
	}
	f.status.Authenticated = true
	f.trace = nil
	if _, err := a.Identify(context.Background(), fxToken); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(f.trace, goodTrace) {
		t.Fatalf("every attempt must repeat the whole sequence: %v", f.trace)
	}
}

func TestIdentityContextReachesEveryOperation(t *testing.T) {
	type key struct{}
	ctx := context.WithValue(context.Background(), key{}, "marker")
	seen := 0
	api := &ctxAPI{fakeAPI: goodAPI(), check: func(c context.Context) {
		if c.Value(key{}) != "marker" {
			t.Error("an operation ran with a different context")
		}
		seen++
	}}
	if _, err := NewAuthenticator(api).Identify(ctx, fxToken); err != nil {
		t.Fatal(err)
	}
	if seen != 5 {
		t.Fatalf("operations seen = %d, want 5", seen)
	}
}

type ctxAPI struct {
	*fakeAPI
	check func(context.Context)
}

func (c *ctxAPI) Review(ctx context.Context, token string) (*authv1.TokenReviewStatus, error) {
	c.check(ctx)
	return c.fakeAPI.Review(ctx, token)
}
func (c *ctxAPI) Namespace(ctx context.Context, n string) (*corev1.Namespace, error) {
	c.check(ctx)
	return c.fakeAPI.Namespace(ctx, n)
}
func (c *ctxAPI) Tenant(ctx context.Context, n string) (*v1alpha1.Tenant, error) {
	c.check(ctx)
	return c.fakeAPI.Tenant(ctx, n)
}
func (c *ctxAPI) Agent(ctx context.Context, ns, n string) (*v1alpha1.Agent, error) {
	c.check(ctx)
	return c.fakeAPI.Agent(ctx, ns, n)
}
func (c *ctxAPI) ServiceAccount(ctx context.Context, ns, n string) (*corev1.ServiceAccount, error) {
	c.check(ctx)
	return c.fakeAPI.ServiceAccount(ctx, ns, n)
}
