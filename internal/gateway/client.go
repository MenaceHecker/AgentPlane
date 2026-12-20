package gateway

import (
	"context"
	"crypto/x509"
	"errors"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"

	authv1 "k8s.io/api/authentication/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/serializer"
	utilnet "k8s.io/apimachinery/pkg/util/net"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

// IdentityTimeout bounds one whole identity operation: TokenReview plus every mapping read, and any SDK
// retry inside them (ADR-012 decision 8). It also respects an earlier caller deadline or cancellation.
const IdentityTimeout = 2 * time.Second

// Fixed errors of client construction. They never carry the underlying cause, a path or a credential.
var (
	ErrNotInCluster = errors.New("in-cluster identity configuration is not available")
	ErrClientConfig = errors.New("in-cluster identity configuration is unusable")
)

// inClusterConfig is the established client-go loader. A package variable only so that a test can prove it is
// the one used; nothing else assigns it.
var inClusterConfig = rest.InClusterConfig

// APIClient is the real, bounded implementation of API. It holds one HTTP client and no object, token or result.
type APIClient struct {
	core *kubernetes.Clientset
	crd  rest.Interface
	http *http.Client
}

// NewInClusterAPI builds the client from the standard in-cluster configuration, or fails.
func NewInClusterAPI() (*APIClient, error) {
	cfg, err := inClusterConfig()
	if err != nil {
		return nil, ErrNotInCluster
	}
	return NewAPIFromConfig(cfg)
}

// NewAPIFromConfig validates cfg against ADR-012 decision 2 and builds the client. It is exported so that the
// command's tests can point a real client at a synthetic loopback TLS server; the production path always
// calls it through NewInClusterAPI.
func NewAPIFromConfig(in *rest.Config) (*APIClient, error) {
	if err := validateConfig(in); err != nil {
		return nil, err
	}
	cfg := rest.CopyConfig(in)
	cfg.UserAgent = "agentplane-gateway"
	// JSON on the wire for every call: one readable, reviewable serialization for built-in and Agent types.
	cfg.ContentType = "application/json"
	cfg.AcceptContentTypes = "application/json"
	cfg.Timeout = IdentityTimeout
	// No client-side throttling: the only bound is the identity deadline; the limiter would add waits inside it.
	cfg.QPS, cfg.Burst = -1, 0
	cfg.RateLimiter = nil
	// No environment proxy: the API is reached directly.
	cfg.Proxy = func(*http.Request) (*url.URL, error) { return nil, nil }
	// Server Warning headers are untrusted text: never print them.
	cfg.WarningHandler = rest.NoWarnings{}

	httpClient, err := rest.HTTPClientFor(cfg)
	if err != nil {
		return nil, ErrClientConfig
	}
	httpClient.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }

	core, err := kubernetes.NewForConfigAndClient(cfg, httpClient)
	if err != nil {
		return nil, ErrClientConfig
	}
	scheme := runtime.NewScheme()
	if err := v1alpha1.AddToScheme(scheme); err != nil {
		return nil, ErrClientConfig
	}
	crdCfg := rest.CopyConfig(cfg)
	crdCfg.GroupVersion = &v1alpha1.GroupVersion
	crdCfg.APIPath = "/apis"
	crdCfg.NegotiatedSerializer = serializer.WithoutConversionCodecFactory{CodecFactory: serializer.NewCodecFactory(scheme)}
	crd, err := rest.RESTClientForConfigAndClient(crdCfg, httpClient)
	if err != nil {
		return nil, ErrClientConfig
	}
	return &APIClient{core: core, crd: crd, http: httpClient}, nil
}

// validateConfig requires HTTPS, a usable mounted CA, a readable nonempty token file, verified TLS and no
// alternative credential mechanism. A loader that merely logged a CA problem cannot downgrade this.
func validateConfig(c *rest.Config) error {
	if c == nil {
		return ErrClientConfig
	}
	u, err := url.Parse(c.Host)
	if err != nil || u.Scheme != "https" || u.Host == "" || u.User != nil {
		return ErrClientConfig
	}
	t := c.TLSClientConfig
	if c.Insecure || t.Insecure || t.CAFile == "" {
		return ErrClientConfig
	}
	pem, err := os.ReadFile(t.CAFile)
	if err != nil || !x509.NewCertPool().AppendCertsFromPEM(pem) {
		return ErrClientConfig
	}
	if c.BearerTokenFile == "" {
		return ErrClientConfig
	}
	tok, err := os.ReadFile(c.BearerTokenFile)
	if err != nil || strings.TrimSpace(string(tok)) == "" {
		return ErrClientConfig
	}
	if c.ExecProvider != nil || c.AuthProvider != nil || c.Username != "" || c.Password != "" || c.AuthConfigPersister != nil ||
		c.Impersonate.UserName != "" || t.CertFile != "" || len(t.CertData) != 0 || len(t.CAData) != 0 {
		return ErrClientConfig
	}
	return nil
}

// Close releases the idle connections this client owns. It is safe to call more than once.
func (c *APIClient) Close() error {
	if c != nil && c.http != nil {
		utilnet.CloseIdleConnectionsFor(c.http.Transport)
	}
	return nil
}

var _ io.Closer = (*APIClient)(nil)

// Review creates one TokenReview whose only payload is the opaque credential and the one gateway audience.
func (c *APIClient) Review(ctx context.Context, token string) (*authv1.TokenReviewStatus, error) {
	tr := &authv1.TokenReview{Spec: authv1.TokenReviewSpec{Token: token, Audiences: []string{Audience}}}
	out, err := c.core.AuthenticationV1().TokenReviews().Create(ctx, tr, metav1.CreateOptions{})
	if err != nil {
		return nil, err
	}
	return &out.Status, nil
}

func (c *APIClient) Namespace(ctx context.Context, name string) (*corev1.Namespace, error) {
	return c.core.CoreV1().Namespaces().Get(ctx, name, metav1.GetOptions{})
}

func (c *APIClient) ServiceAccount(ctx context.Context, namespace, name string) (*corev1.ServiceAccount, error) {
	return c.core.CoreV1().ServiceAccounts(namespace).Get(ctx, name, metav1.GetOptions{})
}

func (c *APIClient) Tenant(ctx context.Context, name string) (*v1alpha1.Tenant, error) {
	out := &v1alpha1.Tenant{}
	if err := c.crd.Get().Resource("tenants").Name(name).Do(ctx).Into(out); err != nil {
		return nil, err
	}
	return out, nil
}

func (c *APIClient) Agent(ctx context.Context, namespace, name string) (*v1alpha1.Agent, error) {
	out := &v1alpha1.Agent{}
	if err := c.crd.Get().Namespace(namespace).Resource("agents").Name(name).Do(ctx).Into(out); err != nil {
		return nil, err
	}
	return out, nil
}

var _ API = (*APIClient)(nil)

// BoundedIdentifier applies the whole-operation deadline around an Identifier.
type BoundedIdentifier struct {
	Inner   Identifier
	Timeout time.Duration
}

// Identify runs the inner identifier under min(caller deadline, Timeout).
func (b BoundedIdentifier) Identify(ctx context.Context, token string) (Identity, error) {
	if b.Inner == nil {
		return Identity{}, ErrUnavailable
	}
	ctx, cancel := context.WithTimeout(ctx, b.Timeout)
	defer cancel()
	id, err := b.Inner.Identify(ctx, token)
	if err == nil && ctx.Err() != nil {
		return Identity{}, ErrUnavailable // never grant a result that completed after the deadline or cancellation
	}
	return id, err
}

// NewInClusterIdentity builds the production identifier and the closer of the client it owns.
func NewInClusterIdentity() (Identifier, io.Closer, error) {
	api, err := NewInClusterAPI()
	if err != nil {
		return nil, nil, err
	}
	return BoundedIdentifier{Inner: NewAuthenticator(api), Timeout: IdentityTimeout}, api, nil
}

// NewIdentityFromConfig is NewInClusterIdentity over an explicit, validated configuration (command tests).
func NewIdentityFromConfig(cfg *rest.Config) (Identifier, io.Closer, error) {
	api, err := NewAPIFromConfig(cfg)
	if err != nil {
		return nil, nil, err
	}
	return BoundedIdentifier{Inner: NewAuthenticator(api), Timeout: IdentityTimeout}, api, nil
}
