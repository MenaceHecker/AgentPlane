package gateway

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/getkin/kin-openapi/openapi3"
)

// recordingIdentifier is a private test double. It is only reachable inside this package: no exported
// constructor accepts an Identifier, so no production mode can use it.
type recordingIdentifier struct {
	calls  atomic.Int32
	tokens []string
	ctxErr []error
	result Identity
	err    error
}

func (r *recordingIdentifier) Identify(ctx context.Context, token string) (Identity, error) {
	r.calls.Add(1)
	r.tokens = append(r.tokens, token)
	r.ctxErr = append(r.ctxErr, ctx.Err())
	return r.result, r.err
}

func handlerWith(id Identifier) *Handler { return &Handler{newID: newRequestID, ident: id} }

// explodingBody fails the test if anything reads it: every outcome must precede application body parsing.
type explodingBody struct {
	t     *testing.T
	reads atomic.Int32
}

func (b *explodingBody) Read([]byte) (int, error) {
	b.reads.Add(1)
	return 0, errors.New("the body was read")
}

func do(t *testing.T, h http.Handler, route string, headers map[string][]string) (response, *explodingBody) {
	t.Helper()
	body := &explodingBody{t: t}
	return serve(h, "POST", route, headers, body), body
}

var identityOutcomes = []struct {
	name   string
	err    error
	status int
	code   string
}{
	{"valid mapped identity", nil, 503, "audit_unavailable"},
	{"rejected credential", ErrUnauthenticated, 401, "unauthenticated"},
	{"not mapped", ErrForbidden, 403, "forbidden"},
	{"verifier unavailable", ErrUnavailable, 503, "identity_unavailable"},
	{"unclassified error fails closed", errors.New("RAW-SENTINEL-4471 something else"), 503, "identity_unavailable"},
	{"wrapped classification", errors.Join(errors.New("ctx"), ErrForbidden), 403, "forbidden"},
}

func TestIdentityHandlerOutcomesOnBothOperationsValidateAgainstTheContract(t *testing.T) {
	doc := loadDoc(t)
	ops := []struct {
		op    *openapi3.Operation
		route string
	}{
		{operation(t, doc, "/v1/chat/completions", "POST"), "/v1/chat/completions"},
		{operation(t, doc, "/v1/tools/{name}", "POST"), "/v1/tools/search"},
	}
	for _, o := range ops {
		for _, c := range identityOutcomes {
			t.Run(o.route+"/"+c.name, func(t *testing.T) {
				id := &recordingIdentifier{err: c.err, result: wantIdentity}
				r, body := do(t, handlerWith(id), o.route, auth(goodBearer))
				assertRefusal(t, r, c.status, c.code)
				if body.reads.Load() != 0 {
					t.Fatal("the request body was read before the refusal")
				}
				if id.calls.Load() != 1 {
					t.Fatalf("identifier calls = %d, want 1", id.calls.Load())
				}
				schema, idSchema := declared(t, o.op, r.status)
				if err := schema.VisitJSON(decodeJSON(t, r.body), openapi3.EnableFormatValidation()); err != nil {
					t.Errorf("body violates the declared %d schema: %v\n%s", r.status, err, r.body)
				}
				if err := idSchema.VisitJSON(r.header.Get("X-Request-Id")); err != nil {
					t.Errorf("request id violates the header schema: %v", err)
				}
				for _, leak := range []string{"RAW-SENTINEL", "team-a", "planner", fxTenantID, fxAgentID, fxSAID, "synthetic-credential"} {
					if strings.Contains(r.body, leak) {
						t.Errorf("the response reflects %q: %s", leak, r.body)
					}
				}
			})
		}
	}
}

func TestIdentityHandlerOriginalCredentialReachesTheIdentifierUnchanged(t *testing.T) {
	for _, cred := range []string{"synthetic-credential.A1-b2_c3~d4+e5/f6==", "a", "AbC==="} {
		for _, scheme := range []string{"Bearer ", "bearer ", "BEARER   "} {
			id := &recordingIdentifier{err: ErrUnauthenticated}
			do(t, handlerWith(id), "/v1/chat/completions", auth(scheme+cred))
			if len(id.tokens) != 1 || id.tokens[0] != cred {
				t.Fatalf("token = %q, want %q verbatim", id.tokens, cred)
			}
		}
	}
}

func TestIdentitySyntaxRoutesMethodsAndProbesNeverReachTheIdentifier(t *testing.T) {
	id := &recordingIdentifier{result: wantIdentity}
	h := handlerWith(id)
	for _, route := range applicationRoutes {
		for _, vs := range [][]string{nil, {""}, {"Bearer"}, {"Basic abc"}, {goodBearer, goodBearer}, {"Bearer a, Bearer b"}, {"Bearer a b"}, {"Bearer\tabc"}, {"Bearer a=b"}} {
			r, body := do(t, h, route, auth(vs...))
			assertRefusal(t, r, 401, "unauthenticated")
			if body.reads.Load() != 0 {
				t.Fatal("body read")
			}
		}
		for _, method := range []string{"GET", "HEAD", "PUT", "DELETE", "PATCH", "OPTIONS"} {
			r := serve(h, method, route, auth(goodBearer), nil)
			if r.status != 405 {
				t.Errorf("%s %s = %d", method, route, r.status)
			}
		}
	}
	for _, target := range []string{"/", "/v1", "/v1/chat/completions/", "/v1/tools/", "/v1/tools/Bad_Name", "/v1/chat%2Fcompletions", "/V1/chat/completions", "/healthz/x", "*"} {
		serve(h, "POST", target, auth(goodBearer), nil)
		serve(h, "OPTIONS", target, auth(goodBearer), nil)
	}
	req := httptest.NewRequest("POST", "/v1/chat/completions", nil)
	req.URL.RawPath = "/v1/chat%2Fcompletions"
	req.Header.Set("Authorization", goodBearer)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != 404 {
		t.Errorf("RawPath request = %d, want 404", rec.Code)
	}
	for _, p := range []string{"/healthz", "/readyz"} {
		serve(h, "GET", p, auth(goodBearer), nil)
		serve(h, "HEAD", p, auth(goodBearer), nil)
	}
	if n := id.calls.Load(); n != 0 {
		t.Fatalf("the identifier was invoked %d times for traffic that is not a well-formed application request", n)
	}
}

func TestIdentityReadinessStaysFalseWithAWorkingIdentityStage(t *testing.T) {
	h := handlerWith(&recordingIdentifier{result: wantIdentity})
	r := serve(h, "GET", "/readyz", auth(goodBearer), nil)
	if r.status != 503 || r.body != "not ready\n" {
		t.Fatalf("/readyz = %d %q", r.status, r.body)
	}
	if r := serve(h, "GET", "/healthz", nil, nil); r.status != 200 {
		t.Fatalf("/healthz = %d", r.status)
	}
}

func TestIdentityNoRequestFieldEstablishesIdentity(t *testing.T) {
	id := &recordingIdentifier{err: ErrUnauthenticated}
	h := handlerWith(id)
	hdrs := map[string][]string{
		"Authorization": {goodBearer}, "X-Tenant": {"team-a"}, "X-Agent": {"planner"}, "X-Forwarded-User": {"system:serviceaccount:team-a:planner"},
		"Impersonate-User": {"system:serviceaccount:team-a:planner"}, "X-Request-Id": {"client-chosen"},
	}
	r := serve(h, "POST", "/v1/tools/search?tenant=team-a&agent=planner", hdrs, strings.NewReader(`{"tenant":"team-a","agent":"planner","user":"x"}`))
	assertRefusal(t, r, 401, "unauthenticated")
	if r.header.Get("X-Request-Id") == "client-chosen" {
		t.Fatal("a client-chosen request id was adopted")
	}
	if len(id.tokens) != 1 || !strings.HasPrefix(goodBearer, "Bearer "+id.tokens[0]) {
		t.Fatalf("the identifier received more than the credential: %q", id.tokens)
	}
}

func TestIdentityRequestContextReachesTheIdentifier(t *testing.T) {
	id := &recordingIdentifier{err: ErrUnavailable}
	h := handlerWith(id)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	req := httptest.NewRequest("POST", "/v1/chat/completions", nil).WithContext(ctx)
	req.Header.Set("Authorization", goodBearer)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if len(id.ctxErr) != 1 || !errors.Is(id.ctxErr[0], context.Canceled) {
		t.Fatalf("the identifier did not receive the request context: %v", id.ctxErr)
	}
	if rec.Code != 503 {
		t.Fatalf("status = %d", rec.Code)
	}
}

func TestIdentityRequestIDFailureStillFailsClosedAfterAValidIdentity(t *testing.T) {
	h := &Handler{newID: func() (string, error) { return "", errors.New("no entropy") }, ident: &recordingIdentifier{result: wantIdentity}}
	r, body := do(t, h, "/v1/chat/completions", auth(goodBearer))
	if r.status != 500 || r.body != "" || r.header.Get("X-Request-Id") != "" || body.reads.Load() != 0 {
		t.Fatalf("a valid identity must not bypass the secure-id requirement: %d %q", r.status, r.body)
	}
}

func TestIdentityOfflineModeIsUnchangedAndNeverAdmits(t *testing.T) {
	h := NewHandler() // identity mode "unavailable"
	for _, route := range applicationRoutes {
		r, body := do(t, h, route, auth(goodBearer))
		assertRefusal(t, r, 503, "identity_unavailable")
		if body.reads.Load() != 0 {
			t.Fatal("body read")
		}
	}
}

// End to end through the real Authenticator over the synthetic API: each class reaches the right status, the
// allowed trace is exact, and a repeated credential is checked again against the then-current objects.
func TestIdentityEndToEndThroughTheAuthenticatorWithoutCaching(t *testing.T) {
	f := goodAPI()
	h := handlerWith(NewAuthenticator(f))
	for _, route := range []string{"/v1/chat/completions", "/v1/tools/search"} {
		f.trace = nil
		r, body := do(t, h, route, auth(goodBearer))
		assertRefusal(t, r, 503, "audit_unavailable")
		if !reflect.DeepEqual(f.trace, goodTrace) || body.reads.Load() != 0 {
			t.Fatalf("trace %v reads %d", f.trace, body.reads.Load())
		}
		f.sa.UID = "uid-sa-2"
		assertRefusal(t, mustDo(t, h, route), 403, "forbidden")
		f.sa.UID = fxSAID
		f.status.Authenticated = false
		assertRefusal(t, mustDo(t, h, route), 401, "unauthenticated")
		f.status.Authenticated = true
		f.reviewErr = errors.New("api down")
		assertRefusal(t, mustDo(t, h, route), 503, "identity_unavailable")
		f.reviewErr = nil
		f.trace = nil
		assertRefusal(t, mustDo(t, h, route), 503, "audit_unavailable")
		if !reflect.DeepEqual(f.trace, goodTrace) {
			t.Fatalf("after recovery the whole sequence must repeat: %v", f.trace)
		}
	}
}

func mustDo(t *testing.T, h http.Handler, route string) response {
	t.Helper()
	r, body := do(t, h, route, auth(goodBearer))
	if body.reads.Load() != 0 {
		t.Fatal("body read")
	}
	return r
}

func TestIdentityNilAuthenticatorBehindTheHandlerFailsClosed(t *testing.T) {
	var nilAuth *Authenticator
	r := mustDo(t, handlerWith(nilAuth), "/v1/chat/completions")
	assertRefusal(t, r, 503, "identity_unavailable")
}

func TestIdentityModeFlagDefaultsToUnavailableAndRejectsEverythingElse(t *testing.T) {
	cfg, err := ParseFlags(nil, io.Discard)
	if err != nil || cfg.IdentityMode != IdentityUnavailable || cfg.Listen != DefaultListen {
		t.Fatalf("defaults = %+v %v", cfg, err)
	}
	for _, mode := range []string{IdentityUnavailable, IdentityInCluster} {
		if cfg, err := ParseFlags([]string{"--identity-mode", mode}, io.Discard); err != nil || cfg.IdentityMode != mode {
			t.Fatalf("%q: %+v %v", mode, cfg, err)
		}
	}
	for _, mode := range []string{"", "In-Cluster", "kubeconfig", "fake", "unavailable ", "in-cluster,unavailable"} {
		if _, err := ParseFlags([]string{"--identity-mode", mode}, io.Discard); err == nil {
			t.Errorf("mode %q was accepted", mode)
		}
	}
	for _, flagName := range []string{"--kubeconfig", "--api-server", "--token-file", "--ca-file", "--insecure"} {
		if _, err := ParseFlags([]string{flagName, "x"}, io.Discard); err == nil {
			t.Errorf("%s was accepted: the gateway has no endpoint, token, CA or kubeconfig option", flagName)
		}
	}
}
