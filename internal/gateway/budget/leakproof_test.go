package budget

import (
	"errors"
	"fmt"
	"strings"
	"testing"
)

// collectedMarker is the line the integration binary prints, only after its leak check passes, so the harness can
// distinguish a binary that collected every helper and database session from one that was terminated.
const collectedMarker = "BUDGET-IT-COLLECTED: helpers=all backends=0"

// otherBudgetSessionsSQL counts budget sessions other than the inspection session issuing the query. The inspection
// connection is built by the same configuration as the runtime store, so it carries the same application name and
// must be excluded by its own backend pid, never by name alone, or no run could ever prove collection.
const otherBudgetSessionsSQL = `SELECT count(*) FROM pg_stat_activity WHERE application_name = 'agentplane-budget' AND pid <> pg_backend_pid()`

// leakVerdict is the pure decision behind the collection proof: it holds only when every owned helper was collected
// and no budget session other than the inspector remains, after the bounded wait.
func leakVerdict(uncollectedHelpers int, otherSessions func() (int, error), attempts int, pause func()) error {
	if uncollectedHelpers > 0 {
		return fmt.Errorf("an owned test child was not collected")
	}
	for i := 0; i < attempts; i++ {
		n, err := otherSessions()
		if err != nil {
			return fmt.Errorf("leak check query failed")
		}
		if n == 0 {
			return nil
		}
		pause()
	}
	return fmt.Errorf("runtime budget connections remain open")
}

// proofLine returns the marker only for a passing verdict.
func proofLine(verdict error) string {
	if verdict != nil {
		return ""
	}
	return collectedMarker
}

func TestBudgetLeakProofAllowsOnlyTheInspectionSession(t *testing.T) {
	// The inspector is excluded by pid in SQL, so a clean fixture reports zero other sessions on the first look.
	calls := 0
	err := leakVerdict(0, func() (int, error) { calls++; return 0, nil }, 100, func() { t.Fatal("no wait is needed when nothing else remains") })
	if err != nil || calls != 1 || proofLine(err) != collectedMarker {
		t.Fatalf("a clean fixture must emit the proof: err=%v calls=%d line=%q", err, calls, proofLine(err))
	}
	for _, want := range []string{"pg_backend_pid()", "application_name = 'agentplane-budget'"} {
		if !strings.Contains(otherBudgetSessionsSQL, want) {
			t.Errorf("the query must exclude exactly the inspection backend and still target budget sessions: missing %q", want)
		}
	}
}

func TestBudgetLeakProofIsSuppressedByAnotherBudgetSession(t *testing.T) {
	pauses := 0
	err := leakVerdict(0, func() (int, error) { return 1, nil }, 5, func() { pauses++ })
	if err == nil || proofLine(err) != "" || pauses != 5 {
		t.Fatalf("a remaining runtime session must suppress the proof after the bounded wait: err=%v pauses=%d", err, pauses)
	}
	// A session that closes during the wait is a collected session.
	left := 3
	err = leakVerdict(0, func() (int, error) { left--; return max(left, 0), nil }, 10, func() {})
	if err != nil || proofLine(err) != collectedMarker {
		t.Fatalf("sessions that close within the bound are collected: %v", err)
	}
}

func TestBudgetLeakProofIsSuppressedByUncollectedHelpers(t *testing.T) {
	queried := false
	err := leakVerdict(1, func() (int, error) { queried = true; return 0, nil }, 5, func() {})
	if err == nil || proofLine(err) != "" || queried {
		t.Fatalf("an uncollected helper must suppress the proof without consulting the database: err=%v queried=%v", err, queried)
	}
}

func TestBudgetLeakProofIsSuppressedWhenInspectionFails(t *testing.T) {
	err := leakVerdict(0, func() (int, error) { return 0, errors.New("driver detail") }, 5, func() {})
	if err == nil || proofLine(err) != "" || err.Error() != "leak check query failed" {
		t.Fatalf("an unobservable fixture is not proof, and driver detail stays hidden: %v", err)
	}
}
