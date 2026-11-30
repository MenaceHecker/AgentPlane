package controller

import (
	"context"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"

	"github.com/MenaceHecker/AgentPlane/api/v1alpha1"
)

func tenantNamed(name, uid string) *v1alpha1.Tenant {
	return &v1alpha1.Tenant{ObjectMeta: metav1.ObjectMeta{Name: name, UID: types.UID(uid)}}
}

func TestValidateTenantNameAcceptsOnlyDNS1123LabelsOfAtMost63Characters(t *testing.T) {
	ok := []string{"a", "team-a", "a1", strings.Repeat("a", 63), "0abc"}
	bad := map[string]string{
		"empty":            "",
		"dot":              "team.a",
		"uppercase":        "Team-A",
		"underscore":       "team_a",
		"leading hyphen":   "-team",
		"trailing hyphen":  "team-",
		"64 characters":    strings.Repeat("a", 64),
		"253 characters":   strings.Repeat("a", 253),
		"slash":            "team/a",
		"space":            "team a",
		"non-ascii letter": "équipe",
	}
	for _, n := range ok {
		if err := ValidateTenantName(n); err != nil {
			t.Errorf("%q should be a valid namespace name: %v", n, err)
		}
	}
	for what, n := range bad {
		if err := ValidateTenantName(n); err == nil {
			t.Errorf("%s (%q) must be refused", what, n)
		}
	}
}

func TestOwnershipNeedsBothExactMarkers(t *testing.T) {
	tn := tenantNamed("team-a", "uid-1")
	cases := []struct {
		name   string
		labels map[string]string
		want   bool
	}{
		{"both markers", map[string]string{LabelTenant: "team-a", LabelTenantUID: "uid-1"}, true},
		{"no labels", nil, false},
		{"only the name", map[string]string{LabelTenant: "team-a"}, false},
		{"only the uid", map[string]string{LabelTenantUID: "uid-1"}, false},
		{"another uid", map[string]string{LabelTenant: "team-a", LabelTenantUID: "uid-2"}, false},
		{"another name", map[string]string{LabelTenant: "team-b", LabelTenantUID: "uid-1"}, false},
		{"empty values", map[string]string{LabelTenant: "", LabelTenantUID: ""}, false},
	}
	for _, c := range cases {
		ns := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "team-a", Labels: c.labels}}
		if got := IsOwnedBy(ns, tn); got != c.want {
			t.Errorf("%s: IsOwnedBy = %v, want %v", c.name, got, c.want)
		}
	}
	// A Tenant without a UID (never persisted) can own nothing, even an object with empty markers.
	ns := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{LabelTenant: "team-a", LabelTenantUID: ""}}}
	if IsOwnedBy(ns, tenantNamed("team-a", "")) {
		t.Error("an object must not be owned by a Tenant that has no UID")
	}
}

func TestLabelsCarryBothMarkers(t *testing.T) {
	got := Labels(tenantNamed("team-a", "uid-1"))
	if len(got) != 2 || got[LabelTenant] != "team-a" || got[LabelTenantUID] != "uid-1" {
		t.Errorf("Labels = %v", got)
	}
}

func TestTenantOfMapsOnlyLabelledObjects(t *testing.T) {
	ns := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "team-a", Labels: map[string]string{LabelTenant: "team-a"}}}
	reqs := tenantOf(context.Background(), ns)
	if len(reqs) != 1 || reqs[0].Name != "team-a" || reqs[0].Namespace != "" {
		t.Errorf("mapped to %v, want one cluster-scoped request for team-a", reqs)
	}
	if got := tenantOf(context.Background(), &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "x"}}); len(got) != 0 {
		t.Errorf("an unlabelled object mapped to %v", got)
	}
}

func TestCacheSelectorMatchesOnlyTenantLabelledObjects(t *testing.T) {
	s := CacheSelector()
	if !s.Matches(labelSet{LabelTenant: "x"}) || s.Matches(labelSet{"other": "x"}) || s.Matches(labelSet{}) {
		t.Errorf("selector %s matches the wrong objects", s)
	}
}

type labelSet map[string]string

func (l labelSet) Has(k string) bool   { _, ok := l[k]; return ok }
func (l labelSet) Get(k string) string { return l[k] }
func (l labelSet) Lookup(k string) (string, bool) {
	v, ok := l[k]
	return v, ok
}
