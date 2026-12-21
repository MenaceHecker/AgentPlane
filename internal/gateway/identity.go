package gateway

import (
	"context"
	"errors"
	"strings"

	authv1 "k8s.io/api/authentication/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/validation"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

// Audience is the only TokenReview audience the gateway sends and requires (ADR-012 decision 3).
const Audience = "agentplane-gateway"

// Label keys the Tenant and Agent controllers put on the namespace and on every Agent child
// (ADR-008, ADR-009). They are repeated here, not imported: the gateway never imports the controller package.
const (
	labelTenant    = "agentplane.io/tenant"
	labelTenantUID = "agentplane.io/tenant-uid"
	labelAgent     = "agentplane.io/agent"
	labelAgentUID  = "agentplane.io/agent-uid"

	saPrefix = "system:serviceaccount:"
)

// Identity is the only product of authentication: names and current UIDs, never the token or any UserInfo extra.
type Identity struct {
	Namespace         string
	Tenant            string
	TenantUID         string
	Agent             string
	AgentUID          string
	ServiceAccountUID string
}

// Identifier turns one opaque caller credential into a current, provably owned identity.
type Identifier interface {
	Identify(ctx context.Context, token string) (Identity, error)
}

// Classifications of an identity failure. They never carry raw API payloads.
var (
	// ErrUnauthenticated: the credential was rejected or lacks the gateway audience (401).
	ErrUnauthenticated = errors.New("credential rejected")
	// ErrForbidden: authenticated, but not mapped to a current, owned Tenant and Agent (403).
	ErrForbidden = errors.New("identity is not mapped")
	// ErrUnavailable: the verifier or the API could not decide (503).
	ErrUnavailable = errors.New("identity verification unavailable")
)

// API is the complete set of Kubernetes operations the identity stage may perform: one TokenReview create
// and four targeted GETs. Implementations must not cache.
type API interface {
	Review(ctx context.Context, token string) (*authv1.TokenReviewStatus, error)
	Namespace(ctx context.Context, name string) (*corev1.Namespace, error)
	Tenant(ctx context.Context, name string) (*v1alpha1.Tenant, error)
	Agent(ctx context.Context, namespace, name string) (*v1alpha1.Agent, error)
	ServiceAccount(ctx context.Context, namespace, name string) (*corev1.ServiceAccount, error)
}

// Authenticator implements Identifier over an API with no state of its own: every call is fresh.
type Authenticator struct{ api API }

// NewAuthenticator returns an Identifier over api. A nil api fails closed on every call.
func NewAuthenticator(api API) *Authenticator { return &Authenticator{api: api} }

// Identify performs the ADR-012 sequence. Precedence: API/verifier error, nil status or status.error is
// unavailable; then unauthenticated or a missing response audience is 401; then every mapping defect is
// forbidden and every read failure other than NotFound is unavailable.
func (a *Authenticator) Identify(ctx context.Context, token string) (Identity, error) {
	if a == nil || a.api == nil || token == "" {
		return Identity{}, ErrUnavailable
	}
	st, err := a.api.Review(ctx, token)
	if err != nil || st == nil || st.Error != "" {
		return Identity{}, ErrUnavailable
	}
	if !st.Authenticated || !containsString(st.Audiences, Audience) {
		return Identity{}, ErrUnauthenticated
	}
	ns, sa, ok := canonicalServiceAccount(st.User.Username)
	if !ok || st.User.UID == "" {
		return Identity{}, ErrForbidden
	}
	return a.mapObjects(ctx, ns, sa, st.User.UID)
}

func containsString(list []string, want string) bool {
	for _, s := range list {
		if s == want {
			return true
		}
	}
	return false
}

// canonicalServiceAccount accepts exactly system:serviceaccount:<namespace>:<name> with valid DNS names.
func canonicalServiceAccount(username string) (namespace, name string, ok bool) {
	rest, found := strings.CutPrefix(username, saPrefix)
	if !found {
		return "", "", false
	}
	parts := strings.Split(rest, ":")
	if len(parts) != 2 || len(validation.IsDNS1123Label(parts[0])) != 0 || len(validation.IsDNS1123Subdomain(parts[1])) != 0 {
		return "", "", false
	}
	return parts[0], parts[1], true
}

// readFailure classifies a failed GET: NotFound after authentication is a mapping failure, anything else is unavailable.
func readFailure(err error) error {
	if apierrors.IsNotFound(err) {
		return ErrForbidden
	}
	return ErrUnavailable
}

func live(m metav1.Object, name, namespace string) bool {
	return m.GetName() == name && m.GetNamespace() == namespace && m.GetUID() != "" && m.GetDeletionTimestamp() == nil
}

func (a *Authenticator) mapObjects(ctx context.Context, ns, saName, userUID string) (Identity, error) {
	nsObj, err := a.api.Namespace(ctx, ns)
	if err != nil {
		return Identity{}, readFailure(err)
	}
	if nsObj == nil || !live(nsObj, ns, "") || nsObj.Status.Phase != corev1.NamespaceActive {
		return Identity{}, ErrForbidden
	}
	tenantUID := nsObj.Labels[labelTenantUID]
	if nsObj.Labels[labelTenant] != ns || tenantUID == "" {
		return Identity{}, ErrForbidden
	}
	tenant, err := a.api.Tenant(ctx, ns)
	if err != nil {
		return Identity{}, readFailure(err)
	}
	if tenant == nil || !live(tenant, ns, "") || string(tenant.UID) != tenantUID {
		return Identity{}, ErrForbidden
	}
	agent, err := a.api.Agent(ctx, ns, saName)
	if err != nil {
		return Identity{}, readFailure(err)
	}
	if agent == nil || !live(agent, saName, ns) {
		return Identity{}, ErrForbidden
	}
	sa, err := a.api.ServiceAccount(ctx, ns, saName)
	if err != nil {
		return Identity{}, readFailure(err)
	}
	if sa == nil || !live(sa, saName, ns) || string(sa.UID) != userUID {
		return Identity{}, ErrForbidden
	}
	l := sa.Labels
	if l[labelTenant] != tenant.Name || l[labelTenantUID] != string(tenant.UID) ||
		l[labelAgent] != agent.Name || l[labelAgentUID] != string(agent.UID) {
		return Identity{}, ErrForbidden
	}
	if !controlledBy(sa.OwnerReferences, agent) {
		return Identity{}, ErrForbidden
	}
	return Identity{
		Namespace: ns, Tenant: tenant.Name, TenantUID: string(tenant.UID),
		Agent: agent.Name, AgentUID: string(agent.UID), ServiceAccountUID: string(sa.UID),
	}, nil
}

// controlledBy requires exactly one controller reference and that it names this Agent (name and current UID).
func controlledBy(refs []metav1.OwnerReference, agent *v1alpha1.Agent) bool {
	var found *metav1.OwnerReference
	for i := range refs {
		if refs[i].Controller != nil && *refs[i].Controller {
			if found != nil {
				return false // ambiguous
			}
			found = &refs[i]
		}
	}
	return found != nil && found.APIVersion == v1alpha1.GroupVersion.String() && found.Kind == "Agent" &&
		found.Name == agent.Name && found.UID == agent.UID
}
