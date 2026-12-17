package gateway

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/getkin/kin-openapi/openapi3"
)

// These tests check the REAL handler responses against the response schema the
// Phase 0 OpenAPI file declares for each operation and status, loaded with
// external references disabled (no network, no file outside the document).

func repoRoot(t *testing.T) string {
	t.Helper()
	dir, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	for {
		if _, err := os.Stat(filepath.Join(dir, "go.mod")); err == nil {
			return dir
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			t.Fatal("go.mod not found above the test directory")
		}
		dir = parent
	}
}

func loadDoc(t *testing.T) *openapi3.T {
	t.Helper()
	loader := openapi3.NewLoader()
	loader.IsExternalRefsAllowed = false
	doc, err := loader.LoadFromFile(filepath.Join(repoRoot(t), "docs", "gateway", "openapi.yaml"))
	if err != nil {
		t.Fatalf("load openapi.yaml: %v", err)
	}
	if err := doc.Validate(context.Background()); err != nil {
		t.Fatalf("openapi.yaml is not valid: %v", err)
	}
	return doc
}

func operation(t *testing.T, doc *openapi3.T, path, method string) *openapi3.Operation {
	t.Helper()
	item := doc.Paths.Find(path)
	if item == nil {
		t.Fatalf("path %q is not in the document", path)
	}
	op := item.GetOperation(method)
	if op == nil {
		t.Fatalf("%s %s is not declared", method, path)
	}
	return op
}

// declared returns the JSON schema and X-Request-Id header schema the operation declares for status.
func declared(t *testing.T, op *openapi3.Operation, status int) (*openapi3.Schema, *openapi3.Schema) {
	t.Helper()
	resp := op.Responses.Status(status)
	if resp == nil || resp.Value == nil {
		t.Fatalf("%s declares no %d response", op.OperationID, status)
	}
	mt := resp.Value.Content.Get("application/json")
	if mt == nil || mt.Schema == nil || mt.Schema.Value == nil {
		t.Fatalf("%s %d declares no application/json schema", op.OperationID, status)
	}
	h := resp.Value.Headers["X-Request-Id"]
	if h == nil || h.Value == nil || h.Value.Schema == nil || h.Value.Schema.Value == nil {
		t.Fatalf("%s %d declares no X-Request-Id header", op.OperationID, status)
	}
	return mt.Schema.Value, h.Value.Schema.Value
}

func decodeJSON(t *testing.T, s string) any {
	t.Helper()
	var v any
	if err := json.Unmarshal([]byte(s), &v); err != nil {
		t.Fatalf("not JSON: %v: %q", err, s)
	}
	return v
}

func TestRealRefusalsValidateAgainstTheOperationSpecificSchemas(t *testing.T) {
	doc := loadDoc(t)
	h := NewHandler()
	ops := []struct {
		operation *openapi3.Operation
		route     string
	}{
		{operation(t, doc, "/v1/chat/completions", "POST"), "/v1/chat/completions"},
		{operation(t, doc, "/v1/tools/{name}", "POST"), "/v1/tools/search"},
		{operation(t, doc, "/v1/tools/{name}", "POST"), "/v1/tools/a"},
	}
	cases := []struct {
		name    string
		headers map[string][]string
		status  int
		code    string
	}{
		{"no credential", nil, 401, "unauthenticated"},
		{"malformed", auth("Basic dXNlcjpwYXNz"), 401, "unauthenticated"},
		{"duplicate", auth(goodBearer, goodBearer), 401, "unauthenticated"},
		{"comma combined", auth("Bearer a, Bearer b"), 401, "unauthenticated"},
		{"bearer shaped", auth(goodBearer), 503, "identity_unavailable"},
		{"alternate case", auth("bEaReR abc"), 503, "identity_unavailable"},
		{"identity-like headers", map[string][]string{"Authorization": {goodBearer}, "X-Tenant": {"a"}, "X-Agent": {"b"}}, 503, "identity_unavailable"},
	}
	for _, op := range ops {
		for _, c := range cases {
			r := serve(h, "POST", op.route, c.headers, strings.NewReader(`{"stream":true}`))
			if r.status != c.status {
				t.Fatalf("%s %s: status %d, want %d", op.route, c.name, r.status, c.status)
			}
			schema, idSchema := declared(t, op.operation, r.status)
			body := decodeJSON(t, r.body)
			if err := schema.VisitJSON(body, openapi3.EnableFormatValidation()); err != nil {
				t.Errorf("%s %s: body does not satisfy the declared %d schema: %v\n%s", op.route, c.name, r.status, err, r.body)
			}
			if err := idSchema.VisitJSON(r.header.Get("X-Request-Id")); err != nil {
				t.Errorf("%s %s: X-Request-Id %q violates the declared header schema: %v", op.route, c.name, r.header.Get("X-Request-Id"), err)
			}
			if e := decodeError(t, r); e.Error.Code != c.code {
				t.Errorf("%s %s: code %q, want %q", op.route, c.name, e.Error.Code, c.code)
			}
		}
	}
}

// The schema check must discriminate: the schema for 401 rejects the 503 body and the reverse,
// and an extra field or an over-long request id is rejected. Otherwise the test above proves nothing.
func TestTheSchemaChecksRejectWrongBodies(t *testing.T) {
	doc := loadDoc(t)
	h := NewHandler()
	for _, route := range []string{"/v1/chat/completions", "/v1/tools/search"} {
		op := operation(t, doc, route2path(route), "POST")
		s401, id := declared(t, op, 401)
		s503, _ := declared(t, op, 503)
		unauth := decodeJSON(t, serve(h, "POST", route, nil, nil).body)
		unavailable := decodeJSON(t, serve(h, "POST", route, auth(goodBearer), nil).body)
		if err := s401.VisitJSON(unavailable, openapi3.EnableFormatValidation()); err == nil {
			t.Errorf("%s: the 401 schema accepted an identity_unavailable body", route)
		}
		if err := s503.VisitJSON(unauth, openapi3.EnableFormatValidation()); err == nil {
			t.Errorf("%s: the 503 schema accepted an unauthenticated body", route)
		}
		extra := decodeJSON(t, serve(h, "POST", route, nil, nil).body).(map[string]any)
		extra["error"].(map[string]any)["detail"] = "extra"
		if err := s401.VisitJSON(extra, openapi3.EnableFormatValidation()); err == nil {
			t.Errorf("%s: the schema accepted an extra error field", route)
		}
		if err := id.VisitJSON(strings.Repeat("a", 129)); err == nil {
			t.Errorf("%s: the header schema accepted a 129-character id", route)
		}
		if err := id.VisitJSON(""); err == nil {
			t.Errorf("%s: the header schema accepted an empty id", route)
		}
	}
}

func route2path(route string) string {
	if strings.HasPrefix(route, "/v1/tools/") {
		return "/v1/tools/{name}"
	}
	return route
}

// 404 and 405 are transport behavior; the contract declares no such response, and this test
// stops anyone claiming otherwise from this task's evidence.
func TestTransportErrorsAreNotDeclaredOpenAPIResponses(t *testing.T) {
	doc := loadDoc(t)
	for _, p := range []string{"/v1/chat/completions", "/v1/tools/{name}"} {
		op := operation(t, doc, p, "POST")
		for _, status := range []int{404, 405} {
			if op.Responses.Status(status) != nil {
				t.Errorf("%s now declares %d; revisit ADR-011 decision 5", p, status)
			}
		}
		if op.Responses.Status(200) == nil {
			t.Errorf("%s no longer declares its success response", p)
		}
	}
	if doc.Paths.Find("/healthz") != nil || doc.Paths.Find("/readyz") != nil {
		t.Error("the Phase 0 contract unexpectedly declares the probes")
	}
}
