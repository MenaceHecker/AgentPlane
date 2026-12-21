package gateway

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"regexp"
	"strconv"
	"strings"

	"k8s.io/client-go/rest"
)

// Fixed, nonsensitive messages. They never contain input from the request.
const (
	msgUnauthenticated = "missing or malformed bearer credential"
	msgIdentity        = "identity verification is not available"
	msgRejected        = "bearer credential was not accepted"
	msgForbidden       = "identity is not permitted"
	msgAudit           = "request admission is not available"
	msgNoRoute         = "no such route"
	msgMethod          = "method not allowed"

	maxRequestIDLen = 128
)

// toolPath is the tool-name shape the Phase 0 contract fixes for POST /v1/tools/{name}.
var toolPath = regexp.MustCompile(`^/v1/tools/[a-z0-9][a-z0-9-]{0,62}$`)

type errorEnvelope struct {
	Error errorDetail `json:"error"`
}

type errorDetail struct {
	Code      string `json:"code"`
	Message   string `json:"message"`
	RequestID string `json:"request_id"`
}

// Handler refuses every application request. newID is a test seam proving that a failing random source
// fails closed. ident is nil in the default unavailable mode; otherwise it is the production identity
// stage (NewInClusterHandler) or, inside this package only, a test double. No configuration of the
// process can make a nil ident succeed.
type Handler struct {
	newID func() (string, error)
	ident Identifier
}

// NewHandler returns the offline handler (identity mode "unavailable"): a bearer-shaped credential is
// answered 503 identity_unavailable and nothing is ever admitted. Readiness is always false.
func NewHandler() http.Handler {
	return &Handler{newID: newRequestID}
}

// NewInClusterHandler returns the handler whose identity stage is the real in-cluster TokenReview client,
// and the closer of the client it owns. It fails, with a fixed error, when the in-cluster configuration is
// absent or unusable; it never falls back to another mode.
func NewInClusterHandler() (http.Handler, io.Closer, error) {
	id, closer, err := NewInClusterIdentity()
	if err != nil {
		return nil, nil, err
	}
	return &Handler{newID: newRequestID, ident: id}, closer, nil
}

// NewHandlerFromConfig is NewInClusterHandler over an explicit configuration, validated identically. It
// exists so a command test can aim the real client at a synthetic loopback server.
func NewHandlerFromConfig(cfg *rest.Config) (http.Handler, io.Closer, error) {
	id, closer, err := NewIdentityFromConfig(cfg)
	if err != nil {
		return nil, nil, err
	}
	return &Handler{newID: newRequestID, ident: id}, closer, nil
}

// newRequestID returns 128 bits from the operating system's secure random
// source, hex encoded (32 characters, within the contract's 128).
func newRequestID() (string, error) {
	var b [16]byte
	if _, err := io.ReadFull(rand.Reader, b[:]); err != nil {
		return "", err
	}
	return hex.EncodeToString(b[:]), nil
}

// ServeHTTP routes by exact match on the already-decoded path. A request whose
// path needed percent-encoding (RawPath set) matches nothing, so an encoded
// alias of a route is a 404, never the route. There are no redirects.
func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	path := r.URL.Path
	if r.URL.RawPath != "" {
		h.notFound(w, r)
		return
	}
	switch {
	case path == "/healthz":
		h.probe(w, r, http.StatusOK, "ok\n")
	case path == "/readyz":
		// Readiness never becomes true in this build: no identity, budget or audit gate exists.
		h.probe(w, r, http.StatusServiceUnavailable, "not ready\n")
	case path == "/v1/chat/completions" || toolPath.MatchString(path):
		h.application(w, r)
	default:
		h.notFound(w, r)
	}
}

func (h *Handler) probe(w http.ResponseWriter, r *http.Request, status int, body string) {
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		h.errorResponse(w, r, http.StatusMethodNotAllowed, "invalid_request", msgMethod, "GET, HEAD")
		return
	}
	hd := w.Header()
	hd.Set("Content-Type", "text/plain; charset=utf-8")
	hd.Set("Cache-Control", "no-store")
	hd.Set("Content-Length", strconv.Itoa(len(body)))
	w.WriteHeader(status)
	if r.Method == http.MethodGet {
		_, _ = io.WriteString(w, body)
	}
}

// application is the single refusal boundary for both application routes. It
// never reads the request body, never decodes a credential and never forwards:
// the only outcomes are 401, 403 and 503. Without an identity stage a well-formed
// credential is 503 identity_unavailable. With one, a validated and mapped
// identity is still refused with 503 audit_unavailable, because no admission
// gate (budget, audit) exists yet.
func (h *Handler) application(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		h.errorResponse(w, r, http.StatusMethodNotAllowed, "invalid_request", msgMethod, "POST")
		return
	}
	token, ok := bearerCredential(r.Header.Values("Authorization"))
	if !ok {
		h.errorResponse(w, r, http.StatusUnauthorized, "unauthenticated", msgUnauthenticated, "")
		return
	}
	if h.ident == nil {
		h.errorResponse(w, r, http.StatusServiceUnavailable, "identity_unavailable", msgIdentity, "")
		return
	}
	_, err := h.ident.Identify(r.Context(), token)
	switch {
	case err == nil:
		// A proven identity is not admission: nothing else is checked, read or forwarded.
		h.errorResponse(w, r, http.StatusServiceUnavailable, "audit_unavailable", msgAudit, "")
	case errors.Is(err, ErrUnauthenticated):
		h.errorResponse(w, r, http.StatusUnauthorized, "unauthenticated", msgRejected, "")
	case errors.Is(err, ErrForbidden):
		h.errorResponse(w, r, http.StatusForbidden, "forbidden", msgForbidden, "")
	default: // ErrUnavailable and anything unclassified fail closed as unavailable
		h.errorResponse(w, r, http.StatusServiceUnavailable, "identity_unavailable", msgIdentity, "")
	}
}

func (h *Handler) notFound(w http.ResponseWriter, r *http.Request) {
	h.errorResponse(w, r, http.StatusNotFound, "invalid_request", msgNoRoute, "")
}

// errorResponse writes the contract error envelope with a fresh server-generated
// request id. If a secure id cannot be generated it writes a bare 500 with no
// body and no id: it never invents or reuses one and never lets a request pass.
func (h *Handler) errorResponse(w http.ResponseWriter, r *http.Request, status int, code, message, allow string) {
	id, err := h.newID()
	if err != nil || id == "" || len(id) > maxRequestIDLen {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Content-Length", "0")
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	body, err := json.Marshal(errorEnvelope{Error: errorDetail{Code: code, Message: message, RequestID: id}})
	if err != nil { // a struct of three strings cannot fail to marshal; fail closed anyway
		w.Header().Set("Content-Length", "0")
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	hd := w.Header()
	hd.Set("Content-Type", "application/json")
	hd.Set("Cache-Control", "no-store")
	hd.Set("X-Request-Id", id)
	hd.Set("Content-Length", strconv.Itoa(len(body)))
	if allow != "" {
		hd.Set("Allow", allow)
	}
	w.WriteHeader(status)
	if r.Method != http.MethodHead { // HEAD never carries a body
		_, _ = w.Write(body)
	}
}

// bearerShaped reports whether the Authorization header values are exactly one
// "Bearer <credential>" field (ADR-011 decision 3). The scheme is
// case-insensitive; one or more ASCII spaces separate it from a nonempty
// credential of ASCII letters, digits and -._~+/ with optional trailing "=".
// Anything else (missing, duplicate, comma-combined, other scheme, a tab
// separator, whitespace or control characters in the value as given to this
// function) is false. net/http has already trimmed surrounding SP/HTAB from a
// wire field value before the handler runs (ADR-011 decision 3, clarified), so
// only embedded whitespace is refused on the wire. This is
// syntax only: the credential is never decoded, logged or compared.
func bearerShaped(values []string) bool {
	_, ok := bearerCredential(values)
	return ok
}

// bearerCredential applies the bearerShaped syntax and returns the opaque credential exactly as sent.
func bearerCredential(values []string) (string, bool) {
	if len(values) != 1 {
		return "", false
	}
	v := values[0]
	const scheme = "bearer"
	if len(v) <= len(scheme) || !strings.EqualFold(v[:len(scheme)], scheme) {
		return "", false
	}
	rest := v[len(scheme):]
	spaces := 0
	for spaces < len(rest) && rest[spaces] == ' ' {
		spaces++
	}
	if spaces == 0 {
		return "", false
	}
	cred := rest[spaces:]
	if cred == "" {
		return "", false
	}
	body := strings.TrimRight(cred, "=")
	if body == "" {
		return "", false
	}
	for i := 0; i < len(body); i++ {
		if !tokenChar(body[i]) {
			return "", false
		}
	}
	return cred, true
}

func tokenChar(c byte) bool {
	switch {
	case c >= 'a' && c <= 'z', c >= 'A' && c <= 'Z', c >= '0' && c <= '9':
		return true
	}
	return strings.IndexByte("-._~+/", c) >= 0
}
