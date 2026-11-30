package controller

import (
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

func agentNamed(ns, name, uid string) *v1alpha1.Agent {
	return &v1alpha1.Agent{ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: name, UID: types.UID(uid)}}
}

func TestOwnershipOfAnAgentChildNeedsAllFourLabelsAndTheControllerReference(t *testing.T) {
	tn, a := tenantUID("team-a", "t-uid"), agentNamed("team-a", "bot", "a-uid")
	good := func() *corev1.ServiceAccount { return DesiredServiceAccount(tn, a) }
	if !IsOwnedByAgent(good(), tn, a) {
		t.Fatal("the controller's own child must be recognised as owned")
	}
	mutations := map[string]func(*corev1.ServiceAccount){
		"tenant label missing":     func(o *corev1.ServiceAccount) { delete(o.Labels, LabelTenant) },
		"tenant uid label missing": func(o *corev1.ServiceAccount) { delete(o.Labels, LabelTenantUID) },
		"agent label missing":      func(o *corev1.ServiceAccount) { delete(o.Labels, LabelAgent) },
		"agent uid label missing":  func(o *corev1.ServiceAccount) { delete(o.Labels, LabelAgentUID) },
		"another Tenant uid":       func(o *corev1.ServiceAccount) { o.Labels[LabelTenantUID] = "other" },
		"another Agent uid label":  func(o *corev1.ServiceAccount) { o.Labels[LabelAgentUID] = "other" },
		"no ownerReference":        func(o *corev1.ServiceAccount) { o.OwnerReferences = nil },
		"stale Agent uid in ref":   func(o *corev1.ServiceAccount) { o.OwnerReferences[0].UID = "old-agent-uid" },
		"reference is not a controller": func(o *corev1.ServiceAccount) {
			o.OwnerReferences[0].Controller = ptr.To(false)
		},
		"reference names another Agent": func(o *corev1.ServiceAccount) { o.OwnerReferences[0].Name = "someone-else" },
		"reference is another kind":     func(o *corev1.ServiceAccount) { o.OwnerReferences[0].Kind = "Tenant" },
	}
	for what, mutate := range mutations {
		o := good()
		mutate(o)
		if IsOwnedByAgent(o, tn, a) {
			t.Errorf("%s: must not count as owned", what)
		}
	}
	if IsOwnedByAgent(good(), tn, agentNamed("team-a", "bot", "")) || IsOwnedByAgent(good(), tenantUID("team-a", ""), a) {
		t.Error("an Agent or Tenant without a UID can own nothing")
	}
}

func TestAgentChildrenAreOwnedByTheAgentOnlyAndNeverByTheTenant(t *testing.T) {
	tn, a := tenantUID("team-a", "t-uid"), agentNamed("team-a", "bot", "a-uid")
	sa := DesiredServiceAccount(tn, a)
	if sa.Namespace != "team-a" || sa.Name != "bot" || len(sa.OwnerReferences) != 1 {
		t.Fatalf("metadata = %+v", sa.ObjectMeta)
	}
	ref := sa.OwnerReferences[0]
	if ref.Kind != "Agent" || ref.UID != "a-uid" || ref.Controller == nil || !*ref.Controller || ref.BlockOwnerDeletion == nil || *ref.BlockOwnerDeletion {
		t.Errorf("ownerReference = %+v, want the Agent as controller without blockOwnerDeletion", ref)
	}
	if got := AgentLabels(tn, a); len(got) != 4 {
		t.Errorf("labels = %v, want exactly four", got)
	}
}

func TestDesiredServiceAccountDisablesTokenAutomountAndAddsNothingElse(t *testing.T) {
	sa := DesiredServiceAccount(tenantUID("team-a", "t"), agentNamed("team-a", "bot", "a"))
	if sa.AutomountServiceAccountToken == nil || *sa.AutomountServiceAccountToken {
		t.Errorf("automountServiceAccountToken = %v, want false", sa.AutomountServiceAccountToken)
	}
	if len(sa.Secrets) != 0 || len(sa.ImagePullSecrets) != 0 {
		t.Errorf("no Secret may be referenced: %+v", sa)
	}
}

func TestApplyServiceAccountRestoresOnlyTheTokenSetting(t *testing.T) {
	tn, a := tenantUID("team-a", "t"), agentNamed("team-a", "bot", "a")
	desired := DesiredServiceAccount(tn, a)
	same := DesiredServiceAccount(tn, a)
	if ch, _ := applyServiceAccount(same, desired); ch {
		t.Error("an identical ServiceAccount reported a change")
	}
	for name, v := range map[string]*bool{"true": ptr.To(true), "unset": nil} {
		sa := DesiredServiceAccount(tn, a)
		sa.AutomountServiceAccountToken = v
		sa.Annotations = map[string]string{"keep": "me"}
		sa.ImagePullSecrets = []corev1.LocalObjectReference{{Name: "pull"}}
		ch, blocked := applyServiceAccount(sa, desired)
		if !ch || blocked != "" || *sa.AutomountServiceAccountToken || sa.Annotations["keep"] != "me" || len(sa.ImagePullSecrets) != 1 {
			t.Errorf("%s: changed=%v blocked=%q, token not restored or other fields lost: %+v", name, ch, blocked, sa)
		}
	}
}
