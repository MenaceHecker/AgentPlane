package gateway

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
)

// Synthetic, obviously fake values. Nothing here is a real credential.
const (
	goodBearer   = "Bearer synthetic-credential.A1-b2_c3~d4+e5/f6=="
	canaryBearer = "Bearer canary-bearer-value-0123"
)

var applicationRoutes = []string{"/v1/chat/completions", "/v1/tools/search", "/v1/tools/a", "/v1/tools/web-search-2"}

type response struct {
	status int
	header http.Header
	body   string
}

func serve(h http.Handler, method, target string, headers map[string][]string, body io.Reader) response {
	req := httptest.NewRequest(method, target, body)
	for k, vs := range headers {
		req.Header[http.CanonicalHeaderKey(k)] = vs
	}
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	res := rec.Result()
	defer func() { _ = res.Body.Close() }()
	b, _ := io.ReadAll(res.Body)
	return response{status: res.StatusCode, header: res.Header, body: string(b)}
}

func auth(vs ...string) map[string][]string { return map[string][]string{"Authorization": vs} }

type errBody struct {
	Error struct {
		Code      string `json:"code"`
		Message   string `json:"message"`
		RequestID string `json:"request_id"`
	} `json:"error"`
}

// decodeError requires exactly the contract envelope: only error.{code,message,request_id}.
func decodeError(t *testing.T, r response) errBody {
	t.Helper()
	dec := json.NewDecoder(strings.NewReader(r.body))
	dec.DisallowUnknownFields()
	var e errBody
	if err := dec.Decode(&e); err != nil {
		t.Fatalf("body is not the error envelope: %v: %q", err, r.body)
	}
	var generic map[string]map[string]any
	if err := json.Unmarshal([]byte(r.body), &generic); err != nil || len(generic) != 1 || len(generic["error"]) != 3 {
		t.Fatalf("envelope has extra or missing fields: %q", r.body)
	}
	return e
}

func assertRefusal(t *testing.T, r response, status int, code string) {
	t.Helper()
	if r.status != status {
		t.Fatalf("status = %d, want %d (%s)", r.status, status, r.body)
	}
	if ct := r.header.Get("Content-Type"); ct != "application/json" {
		t.Errorf("Content-Type = %q", ct)
	}
	if cc := r.header.Get("Cache-Control"); cc != "no-store" {
		t.Errorf("Cache-Control = %q", cc)
	}
	e := decodeError(t, r)
	if e.Error.Code != code || e.Error.Message == "" {
		t.Errorf("error = %+v, want code %q and a message", e.Error, code)
	}
	id := e.Error.RequestID
	if id == "" || len(id) > 128 || r.header.Get("X-Request-Id") != id {
		t.Errorf("request id body %q, header %q", id, r.header.Get("X-Request-Id"))
	}
	if strings.Contains(r.header.Get("Content-Type"), "event-stream") {
		t.Errorf("a refusal must never be an SSE stream")
	}
}

func TestNoCredentialIsUnauthenticatedOnBothOperations(t *testing.T) {
	h := NewHandler()
	for _, route := range applicationRoutes {
		assertRefusal(t, serve(h, "POST", route, nil, strings.NewReader("{}")), 401, "unauthenticated")
	}
}

func TestOnlyExactlyOneBearerShapedCredentialReachesIdentityUnavailable(t *testing.T) {
	h := NewHandler()
	shaped := []string{
		goodBearer, "bearer abc", "BEARER abc", "BeArEr abc", "Bearer a", "Bearer abc===", "Bearer   spaced-out",
		"Bearer " + strings.Repeat("A", 4000), "Bearer a.b-c_d~e+f/g",
	}
	unshaped := []string{
		"", "Bearer", "Bearer ", "Bearer =", "Bearer ===", "Bearerabc", "Bearer\tabc", "Bearer abc ", " Bearer abc",
		"Bearer a b", "Bearer a,b", "Bearer abc, Bearer def", "Bearer a=b", "Bearer a==b=", "Bearer ab\x00c", "Bearer ab\x7fc",
		"Bearer ab\r\nX: y", "Bearer é", "Basic dXNlcjpwYXNz", "Token abc", "Digest abc", "abc", "Bearer: abc",
		"Bearer a;b", "Bearer a\"b", "Bearer a\\b", "Bearer a:b", "Bearer a@b",
	}
	for _, route := range applicationRoutes {
		for _, v := range shaped {
			assertRefusal(t, serve(h, "POST", route, auth(v), nil), 503, "identity_unavailable")
		}
		for _, v := range unshaped {
			assertRefusal(t, serve(h, "POST", route, auth(v), nil), 401, "unauthenticated")
		}
		// Duplicate fields, even two identical valid ones, and an empty second field.
		for _, vs := range [][]string{{goodBearer, goodBearer}, {goodBearer, ""}, {"", goodBearer}, {"Basic x", goodBearer}} {
			assertRefusal(t, serve(h, "POST", route, auth(vs...), nil), 401, "unauthenticated")
		}
	}
}

func TestIdentityLikeInputCannotChangeTheOutcome(t *testing.T) {
	h := NewHandler()
	identity := map[string][]string{
		"X-Tenant": {"acme"}, "X-Agent": {"agent-a"}, "X-User": {"admin"}, "X-Forwarded-User": {"admin"},
		"Impersonate-User": {"system:admin"}, "X-Request-Id": {"client-chosen-id"}, "X-Forwarded-For": {"10.0.0.1"},
	}
	body := `{"tenant":"acme","agent":"a","user":"admin","stream":true,"model":"m","messages":[{"role":"user","content":"hi"}]}`
	for _, route := range applicationRoutes {
		for _, target := range []string{route, route + "?tenant=acme&agent=a&user=admin&stream=true&ready=true"} {
			hd := map[string][]string{}
			for k, v := range identity {
				hd[k] = v
			}
			r := serve(h, "POST", target, hd, strings.NewReader(body))
			assertRefusal(t, r, 401, "unauthenticated")
			hd["Authorization"] = []string{goodBearer}
			r = serve(h, "POST", target, hd, strings.NewReader(body))
			assertRefusal(t, r, 503, "identity_unavailable")
			if strings.Contains(r.header.Get("X-Request-Id"), "client-chosen-id") || strings.Contains(r.body, "client-chosen-id") {
				t.Errorf("a client request id propagated: %v %q", r.header, r.body)
			}
		}
	}
}

// failReader proves the application body is not read at the credential boundary.
type failReader struct {
	t     *testing.T
	reads int
}

func (f *failReader) Read([]byte) (int, error) {
	f.reads++
	f.t.Errorf("the application body was read before identity was established")
	return 0, errors.New("must not be read")
}

func TestRefusalHappensBeforeTheBodyIsRead(t *testing.T) {
	h := NewHandler()
	for _, route := range applicationRoutes {
		for _, hd := range []map[string][]string{nil, auth(goodBearer), auth("Basic x")} {
			req := httptest.NewRequest("POST", route, nil)
			fr := &failReader{t: t}
			req.Body = io.NopCloser(fr)
			for k, v := range hd {
				req.Header[k] = v
			}
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, req)
			if fr.reads != 0 {
				t.Errorf("%s: body read %d times", route, fr.reads)
			}
			if rec.Code != 401 && rec.Code != 503 {
				t.Errorf("%s: status %d", route, rec.Code)
			}
		}
	}
}

func TestMalformedBodiesAreRefusedAtTheCredentialBoundaryNotAs400(t *testing.T) {
	h := NewHandler()
	for _, body := range []string{"{", "not json", "[1,2", `{"messages": 7}`, strings.Repeat("x", 1<<20), "\x00\xff"} {
		assertRefusal(t, serve(h, "POST", "/v1/chat/completions", nil, strings.NewReader(body)), 401, "unauthenticated")
		assertRefusal(t, serve(h, "POST", "/v1/chat/completions", auth(goodBearer), strings.NewReader(body)), 503, "identity_unavailable")
		assertRefusal(t, serve(h, "POST", "/v1/tools/search", auth(goodBearer), strings.NewReader(body)), 503, "identity_unavailable")
	}
}

func TestNoApplicationInputProducesASuccessOrStream(t *testing.T) {
	h := NewHandler()
	for _, route := range applicationRoutes {
		for _, hd := range []map[string][]string{nil, auth(goodBearer), auth(goodBearer, goodBearer), auth("Basic x"), {"Authorization": {goodBearer}, "Accept": {"text/event-stream"}}} {
			r := serve(h, "POST", route, hd, strings.NewReader(`{"stream":true}`))
			if r.status < 400 {
				t.Errorf("%s %v: status %d is not a refusal", route, hd, r.status)
			}
			if strings.Contains(r.header.Get("Content-Type"), "event-stream") || strings.Contains(r.body, "data:") || strings.Contains(r.body, "[DONE]") {
				t.Errorf("%s: streaming bytes in a refusal: %q", route, r.body)
			}
		}
	}
}

func TestResponsesNeverReflectInputOrCredentials(t *testing.T) {
	h := NewHandler()
	canaries := []string{"canary-bearer-value-0123", "canary-query-value-4567", "canary-body-value-8901", "canary-header-value-2345", "canary-path-value"}
	hd := map[string][]string{"Authorization": {canaryBearer}, "X-Tenant": {canaries[3]}, "Cookie": {"s=" + canaries[3]}}
	targets := []string{"/v1/chat/completions?q=" + canaries[1], "/v1/tools/search?q=" + canaries[1], "/nope/" + canaries[4], "/healthz?q=" + canaries[1], "/readyz?q=" + canaries[1]}
	for _, target := range targets {
		for _, method := range []string{"POST", "GET", "HEAD", "PUT"} {
			r := serve(h, method, target, hd, strings.NewReader(`{"x":"`+canaries[2]+`"}`))
			all := r.body
			for k, vs := range r.header {
				all += k + ":" + strings.Join(vs, ",") + "\n"
			}
			for _, c := range canaries {
				if strings.Contains(all, c) {
					t.Errorf("%s %s reflected %q in %q", method, target, c, all)
				}
			}
		}
	}
}

func TestHealthAndReadinessAreIndependentAndReadinessIsNeverTrue(t *testing.T) {
	h := NewHandler()
	r := serve(h, "GET", "/healthz", nil, nil)
	if r.status != 200 || r.body != "ok\n" || r.header.Get("X-Request-Id") != "" {
		t.Errorf("healthz = %d %q %v", r.status, r.body, r.header)
	}
	r = serve(h, "GET", "/readyz", nil, nil)
	if r.status != 503 || r.body != "not ready\n" {
		t.Errorf("readyz = %d %q", r.status, r.body)
	}
	for _, method := range []string{"GET", "HEAD"} {
		for _, hd := range []map[string][]string{nil, auth(goodBearer), {"X-Ready": {"true"}, "X-Tenant": {"a"}, "Authorization": {goodBearer, goodBearer}}} {
			for _, q := range []string{"", "?ready=true", "?force=1&ready=1"} {
				if got := serve(h, method, "/readyz"+q, hd, nil).status; got != 503 {
					t.Errorf("%s /readyz%s %v = %d, readiness must stay 503", method, q, hd, got)
				}
			}
		}
	}
	// Successful application traffic of every kind does not change readiness.
	for _, route := range applicationRoutes {
		serve(h, "POST", route, auth(goodBearer), nil)
		serve(h, "POST", route, nil, nil)
	}
	if got := serve(h, "GET", "/readyz", nil, nil).status; got != 503 {
		t.Errorf("readyz after traffic = %d", got)
	}
}

func TestHeadHasNoBodyAndMatchesGetStatusAndLength(t *testing.T) {
	h := NewHandler()
	for _, path := range []string{"/healthz", "/readyz"} {
		g := serve(h, "GET", path, nil, nil)
		hd := serve(h, "HEAD", path, nil, nil)
		if hd.body != "" || hd.status != g.status || hd.header.Get("Content-Length") != g.header.Get("Content-Length") {
			t.Errorf("%s: HEAD = %d %q len %q; GET = %d len %q", path, hd.status, hd.body, hd.header.Get("Content-Length"), g.status, g.header.Get("Content-Length"))
		}
	}
	if r := serve(h, "HEAD", "/nope", nil, nil); r.body != "" || r.status != 404 {
		t.Errorf("HEAD 404 = %d %q", r.status, r.body)
	}
}

func TestWrongMethodsReturn405WithTheRightAllowHeader(t *testing.T) {
	h := NewHandler()
	for _, method := range []string{"GET", "HEAD", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "CONNECT", "FOO"} {
		for _, route := range applicationRoutes {
			r := serve(h, method, route, auth(goodBearer), nil)
			if r.status != 405 || r.header.Get("Allow") != "POST" {
				t.Errorf("%s %s = %d Allow %q", method, route, r.status, r.header.Get("Allow"))
			}
			if method != "HEAD" {
				e := decodeError(t, r)
				if e.Error.Code != "invalid_request" || r.header.Get("X-Request-Id") != e.Error.RequestID {
					t.Errorf("%s %s envelope %+v", method, route, e)
				}
			}
		}
	}
	for _, method := range []string{"POST", "PUT", "DELETE", "PATCH", "OPTIONS"} {
		for _, path := range []string{"/healthz", "/readyz"} {
			r := serve(h, method, path, nil, nil)
			if r.status != 405 || r.header.Get("Allow") != "GET, HEAD" {
				t.Errorf("%s %s = %d Allow %q", method, path, r.status, r.header.Get("Allow"))
			}
		}
	}
}

func TestPathsAreExactWithNoAliasesRedirectsOrDebugRoutes(t *testing.T) {
	h := NewHandler()
	aliases := []string{
		"/v1/chat/completions/", "/v1//chat/completions", "//v1/chat/completions", "/v1/./chat/completions", "/v1/chat/../chat/completions",
		"/v1/%63hat/completions", "/v1/chat%2Fcompletions", "/v1%2Fchat/completions", "/V1/chat/completions", "/v1/chat/completions.json",
		"/v1/tools/search/", "/v1/tools//search", "/v1/tools/", "/v1/tools", "/v1/tools/a/b", "/v1/tools/Search", "/v1/tools/-a", "/v1/tools/a_b",
		"/v1/tools/%73earch", "/v1/tools/search%2F", "/v1/tools/" + strings.Repeat("a", 64), "/v1/tools/..", "/v1/tools/.",
		"/healthz/", "/healthz.", "/HEALTHZ", "/%68ealthz", "/readyz/", "/ready", "/health", "/live", "/livez",
		"/", "/v1", "/v1/", "/metrics", "/debug/pprof/", "/debug/vars", "/admin", "/openapi.yaml", "/*",
	}
	for _, p := range aliases {
		for _, method := range []string{"GET", "POST", "HEAD"} {
			r := serve(h, method, p, auth(goodBearer), nil)
			if r.status != 404 {
				t.Errorf("%s %s = %d, want 404 (no alias, redirect or extra route)", method, p, r.status)
			}
			if loc := r.header.Get("Location"); loc != "" {
				t.Errorf("%s %s redirected to %q", method, p, loc)
			}
			if method != "HEAD" {
				e := decodeError(t, r)
				if e.Error.Code != "invalid_request" || e.Error.RequestID == "" {
					t.Errorf("%s %s envelope %+v", method, p, e)
				}
			}
		}
	}
	// The longest allowed tool name still reaches the boundary.
	longest := "/v1/tools/a" + strings.Repeat("b", 62)
	assertRefusal(t, serve(h, "POST", longest, auth(goodBearer), nil), 503, "identity_unavailable")
}

func TestRequestIDFailureFailsClosedWithoutAnyAdmission(t *testing.T) {
	broken := []func() (string, error){
		func() (string, error) { return "", errors.New("entropy exhausted") },
		func() (string, error) { return "", nil },
		func() (string, error) { return strings.Repeat("a", 129), nil },
	}
	for i, fn := range broken {
		h := &Handler{newID: fn}
		for _, route := range applicationRoutes {
			for _, hd := range []map[string][]string{nil, auth(goodBearer), auth("Basic x")} {
				r := serve(h, "POST", route, hd, strings.NewReader("{}"))
				if r.status != 500 || r.body != "" || r.header.Get("X-Request-Id") != "" {
					t.Errorf("seam %d %s: %d %q %v; want a bare 500 with no id and no body", i, route, r.status, r.body, r.header)
				}
			}
		}
		for _, p := range []string{"/nope", "/v1/chat/completions"} {
			if r := serve(h, "GET", p, nil, nil); r.status != 500 || r.body != "" {
				t.Errorf("seam %d GET %s: %d %q", i, p, r.status, r.body)
			}
		}
		// Probes do not allocate request ids, so they keep working.
		if r := serve(h, "GET", "/healthz", nil, nil); r.status != 200 {
			t.Errorf("seam %d: healthz = %d", i, r.status)
		}
	}
}

func TestConcurrentRequestsGetDistinctServerGeneratedIDs(t *testing.T) {
	h := NewHandler()
	const workers, each = 32, 25
	var (
		mu  sync.Mutex
		ids = map[string]int{}
		wg  sync.WaitGroup
	)
	for w := 0; w < workers; w++ {
		wg.Add(1)
		go func(w int) {
			defer wg.Done()
			for i := 0; i < each; i++ {
				var hd map[string][]string
				status := 401
				if (w+i)%2 == 0 {
					hd, status = map[string][]string{"Authorization": {goodBearer}, "X-Request-Id": {"client-controlled"}}, 503
				}
				r := serve(h, "POST", applicationRoutes[(w+i)%len(applicationRoutes)], hd, nil)
				var e errBody
				if err := json.Unmarshal([]byte(r.body), &e); err != nil {
					t.Errorf("body: %v", err)
					return
				}
				if r.status != status || r.header.Get("X-Request-Id") != e.Error.RequestID || e.Error.RequestID == "" || e.Error.RequestID == "client-controlled" {
					t.Errorf("status %d id header %q body %q", r.status, r.header.Get("X-Request-Id"), e.Error.RequestID)
				}
				mu.Lock()
				ids[e.Error.RequestID]++
				mu.Unlock()
			}
		}(w)
	}
	wg.Wait()
	if len(ids) != workers*each {
		t.Fatalf("%d distinct ids for %d responses", len(ids), workers*each)
	}
}

func TestBearerShapedUnit(t *testing.T) {
	if bearerShaped(nil) || bearerShaped([]string{}) {
		t.Error("no value must not be bearer-shaped")
	}
	if !bearerShaped([]string{"Bearer abc"}) {
		t.Error("a plain bearer credential must be shaped")
	}
}
