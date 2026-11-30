package webhook

import (
	"context"
	"errors"
	"math"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
	"github.com/MenaceHecker/AgentPlane/internal/controller"
)

// stubReader serves one namespace and one Tenant, or errors. It counts reads so a test can show that
// a path never looked anything up.
type stubReader struct {
	ns     *corev1.Namespace
	tenant *v1alpha1.Tenant
	nsErr  error
	tErr   error
	block  bool
	gets   int
}

func (r *stubReader) Get(ctx context.Context, key client.ObjectKey, obj client.Object, _ ...client.GetOption) error {
	r.gets++
	if r.block {
		<-ctx.Done()
		return ctx.Err()
	}
	switch o := obj.(type) {
	case *corev1.Namespace:
		if r.nsErr != nil {
			return r.nsErr
		}
		if r.ns == nil || r.ns.Name != key.Name {
			return apierrors.NewNotFound(schema.GroupResource{Resource: "namespaces"}, key.Name)
		}
		r.ns.DeepCopyInto(o)
	case *v1alpha1.Tenant:
		if r.tErr != nil {
			return r.tErr
		}
		if r.tenant == nil || r.tenant.Name != key.Name {
			return apierrors.NewNotFound(schema.GroupResource{Resource: "tenants"}, key.Name)
		}
		r.tenant.DeepCopyInto(o)
	default:
		return errors.New("unexpected type")
	}
	return nil
}

func (r *stubReader) List(context.Context, client.ObjectList, ...client.ListOption) error {
	return errors.New("List must not be used: a list is a cache-style lookup")
}

func tenant(tokens int64, rpm int32) *v1alpha1.Tenant {
	return &v1alpha1.Tenant{
		ObjectMeta: metav1.ObjectMeta{Name: "team-a", UID: types.UID("t-uid")},
		Spec:       v1alpha1.TenantSpec{Budget: v1alpha1.Budget{TokensPerDay: tokens, RequestsPerMinute: rpm}},
	}
}

func ownedNS() *corev1.Namespace {
	return &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "team-a", Labels: map[string]string{controller.LabelTenant: "team-a", controller.LabelTenantUID: "t-uid"}}}
}

func agent(tokens int64, rpm int32) *v1alpha1.Agent {
	return &v1alpha1.Agent{
		ObjectMeta: metav1.ObjectMeta{Namespace: "team-a", Name: "bot"},
		Spec:       v1alpha1.AgentSpec{Budget: v1alpha1.Budget{TokensPerDay: tokens, RequestsPerMinute: rpm}},
	}
}

func okReader(tokens int64, rpm int32) *stubReader {
	return &stubReader{ns: ownedNS(), tenant: tenant(tokens, rpm)}
}

func causes(t *testing.T, err error) []string {
	t.Helper()
	if !apierrors.IsInvalid(err) {
		t.Fatalf("want an Invalid status, got %v", err)
	}
	var out []string
	for _, c := range err.(apierrors.APIStatus).Status().Details.Causes {
		out = append(out, c.Field)
	}
	return out
}

func TestBudgetEachDimensionIsComparedIndependentlyEqualityAndZeroAreValid(t *testing.T) {
	cases := []struct {
		name      string
		tenantTok int64
		tenantRPM int32
		agentTok  int64
		agentRPM  int32
		want      []string // fields named in the causes, nil when admitted
	}{
		{"both below", 1000, 60, 500, 30, nil},
		{"both equal", 1000, 60, 1000, 60, nil},
		{"agent zero under a positive tenant", 1000, 60, 0, 0, nil},
		{"tenant zero and agent zero", 0, 0, 0, 0, nil},
		{"tenant zero, agent one token", 0, 0, 1, 0, []string{"spec.budget.tokensPerDay"}},
		{"tenant zero, agent one request per minute", 0, 0, 0, 1, []string{"spec.budget.requestsPerMinute"}},
		{"tokens over only", 1000, 60, 1001, 60, []string{"spec.budget.tokensPerDay"}},
		{"requests over only", 1000, 60, 1000, 61, []string{"spec.budget.requestsPerMinute"}},
		{"both over", 1000, 60, 2000, 120, []string{"spec.budget.tokensPerDay", "spec.budget.requestsPerMinute"}},
		{"tokens far above int32 and over", 5_000_000_000, 60, 5_000_000_001, 60, []string{"spec.budget.tokensPerDay"}},
		{"int64 maximum equal", math.MaxInt64, math.MaxInt32, math.MaxInt64, math.MaxInt32, nil},
		{"one below the int64 maximum tenant", math.MaxInt64 - 1, 60, math.MaxInt64, 60, []string{"spec.budget.tokensPerDay"}},
		{"int32 maximum requests over", 1000, math.MaxInt32 - 1, 1000, math.MaxInt32, []string{"spec.budget.requestsPerMinute"}},
	}
	for _, c := range cases {
		v := &AgentBudgetValidator{Reader: okReader(c.tenantTok, c.tenantRPM)}
		a := agent(c.agentTok, c.agentRPM)
		for op, run := range map[string]func() error{
			"create": func() error { _, err := v.ValidateCreate(context.Background(), a); return err },
			"update": func() error { _, err := v.ValidateUpdate(context.Background(), agent(0, 0), a); return err },
		} {
			err := run()
			if c.want == nil {
				if err != nil {
					t.Errorf("%s %s: unexpectedly denied: %v", c.name, op, err)
				}
				continue
			}
			got := causes(t, err)
			if strings.Join(got, ",") != strings.Join(c.want, ",") {
				t.Errorf("%s %s: causes %v, want %v", c.name, op, got, c.want)
			}
		}
	}
}

func TestBudgetDenialNamesTheAgentTheFieldTheValueAndTheTenantLimit(t *testing.T) {
	v := &AgentBudgetValidator{Reader: okReader(1000, 60)}
	_, err := v.ValidateCreate(context.Background(), agent(1500, 90))
	if err == nil {
		t.Fatal("want a denial")
	}
	st := err.(apierrors.APIStatus).Status()
	if st.Details == nil || st.Details.Name != "bot" || st.Details.Kind != "Agent" || st.Details.Group != "agentplane.io" {
		t.Errorf("details = %+v, want the Agent named", st.Details)
	}
	msg := err.Error()
	for _, w := range []string{`"bot"`, "spec.budget.tokensPerDay", "1500", `Tenant "team-a"`, "(1000)", "spec.budget.requestsPerMinute", "90", "(60)"} {
		if !strings.Contains(msg, w) {
			t.Errorf("the message %q does not contain %q", msg, w)
		}
	}
}

func TestAnAgentWhoseNamespaceIsNotAProvedTenantNamespaceIsDeniedWithItsReason(t *testing.T) {
	now := metav1.Now()
	terminating := ownedNS()
	terminating.DeletionTimestamp = &now
	deleting := tenant(1000, 60)
	deleting.DeletionTimestamp = &now
	noUID := tenant(1000, 60)
	noUID.UID = ""
	cases := []struct {
		name   string
		reader *stubReader
		reason string
	}{
		{"namespace missing", &stubReader{tenant: tenant(1000, 60)}, controller.ReasonNamespaceNotManaged},
		{"no tenant label", &stubReader{ns: &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "team-a"}}, tenant: tenant(1000, 60)}, controller.ReasonNamespaceNotManaged},
		{"Tenant missing", &stubReader{ns: ownedNS()}, controller.ReasonTenantNotFound},
		{"namespace terminating", &stubReader{ns: terminating, tenant: tenant(1000, 60)}, controller.ReasonNamespaceTerminating},
		{"Tenant deleting", &stubReader{ns: ownedNS(), tenant: deleting}, controller.ReasonTenantTerminating},
		{"another uid label", &stubReader{ns: func() *corev1.Namespace { n := ownedNS(); n.Labels[controller.LabelTenantUID] = "other"; return n }(), tenant: tenant(1000, 60)}, controller.ReasonOwnershipConflict},
		{"uid label missing", &stubReader{ns: func() *corev1.Namespace { n := ownedNS(); delete(n.Labels, controller.LabelTenantUID); return n }(), tenant: tenant(1000, 60)}, controller.ReasonOwnershipConflict},
		{"Tenant with an empty uid", &stubReader{ns: func() *corev1.Namespace { n := ownedNS(); n.Labels[controller.LabelTenantUID] = ""; return n }(), tenant: noUID}, controller.ReasonOwnershipConflict},
	}
	for _, c := range cases {
		v := &AgentBudgetValidator{Reader: c.reader}
		// A zero budget would pass the inequality: only the ownership gate can deny it.
		_, err := v.ValidateCreate(context.Background(), agent(0, 0))
		if !apierrors.IsForbidden(err) || !strings.Contains(err.Error(), c.reason) {
			t.Errorf("%s: want Forbidden naming %s, got %v", c.name, c.reason, err)
		}
		// Parity: the controller's gate reaches the same answer from the same reader state.
		p, perr := controller.ResolvePlacement(context.Background(), c.reader, "team-a")
		if perr != nil || p.Reason != c.reason {
			t.Errorf("%s: the shared gate says %q (%v), the test expects %q", c.name, p.Reason, perr, c.reason)
		}
	}
}

func TestLookupFailuresDenyAndNeverAdmit(t *testing.T) {
	boom := errors.New("the API server is unreachable")
	for name, r := range map[string]*stubReader{
		"namespace read fails": {ns: ownedNS(), tenant: tenant(1000, 60), nsErr: boom},
		"tenant read fails":    {ns: ownedNS(), tenant: tenant(1000, 60), tErr: boom},
	} {
		v := &AgentBudgetValidator{Reader: r}
		_, err := v.ValidateCreate(context.Background(), agent(0, 0))
		if err == nil || !apierrors.IsInternalError(err) || !strings.Contains(err.Error(), "unreachable") {
			t.Errorf("%s: want a denial carrying the cause, got %v", name, err)
		}
		if _, err := v.ValidateUpdate(context.Background(), agent(0, 0), agent(0, 0)); err == nil {
			t.Errorf("%s: an update was admitted on a failed lookup", name)
		}
	}
	if _, err := (&AgentBudgetValidator{}).ValidateCreate(context.Background(), agent(0, 0)); err == nil {
		t.Error("a validator without a reader admitted an Agent")
	}
}

func TestTheLookupIsBounded(t *testing.T) {
	v := &AgentBudgetValidator{Reader: &stubReader{block: true}, Timeout: 50 * time.Millisecond}
	start := time.Now()
	_, err := v.ValidateCreate(context.Background(), agent(0, 0))
	if err == nil || time.Since(start) > 2*time.Second {
		t.Errorf("a blocked lookup must end in a denial within the timeout, took %v, err %v", time.Since(start), err)
	}
}

func TestDeleteIsAlwaysAllowedAndATerminatingAgentUpdateIsNotBlocked(t *testing.T) {
	failing := &stubReader{nsErr: errors.New("down")}
	v := &AgentBudgetValidator{Reader: failing}
	if _, err := v.ValidateDelete(context.Background(), agent(1<<40, 1<<20)); err != nil {
		t.Errorf("delete denied: %v", err)
	}
	now := metav1.Now()
	dying := agent(1<<40, 1<<20) // over any budget, and the lookup is failing
	dying.DeletionTimestamp = &now
	if _, err := v.ValidateUpdate(context.Background(), dying, dying); err != nil {
		t.Errorf("an update of an Agent that is being deleted (finalizer removal) was denied: %v", err)
	}
	if failing.gets != 0 {
		t.Errorf("a delete or a terminating update looked something up (%d reads)", failing.gets)
	}
}

func TestTheValidatorNeverMutatesTheAgentAndReadsOnlyThroughGet(t *testing.T) {
	a := agent(500, 30)
	a.Labels = map[string]string{"x": "y"}
	before := a.DeepCopy()
	v := &AgentBudgetValidator{Reader: okReader(1000, 60)}
	if _, err := v.ValidateCreate(context.Background(), a); err != nil {
		t.Fatal(err)
	}
	if _, err := v.ValidateUpdate(context.Background(), a, a); err != nil {
		t.Fatal(err)
	}
	if !equalAgents(before, a) {
		t.Error("the validator changed the Agent")
	}
	// stubReader.List fails the test run by returning an error: the validator passed above, so it never listed.
}

func equalAgents(a, b *v1alpha1.Agent) bool {
	return a.Name == b.Name && a.Namespace == b.Namespace && a.Spec.Budget == b.Spec.Budget && len(a.Labels) == len(b.Labels) && a.Labels["x"] == b.Labels["x"] && a.Spec.Image == b.Spec.Image
}
