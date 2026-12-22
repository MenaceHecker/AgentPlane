package budget

import (
	"context"
	"testing"
)

// A Store with no pool panics on any storage use, so these cases prove validation precedes storage.
func TestBudgetReserveRefusesInvalidInputBeforeTouchingStorage(t *testing.T) {
	s := &Store{}
	bad := validReq()
	bad.Model.H = 0
	if _, err := s.Reserve(context.Background(), bad); KindOf(err) != KindInvalid {
		t.Fatalf("H=0 must be invalid, got %v", err)
	}
	bad = validReq()
	bad.Principal.TenantCap = -1
	if _, err := s.Reserve(context.Background(), bad); KindOf(err) != KindInvalid {
		t.Fatalf("negative cap must be invalid, got %v", err)
	}
	bad = validReq()
	bad.Principal.AgentUID = ""
	if _, err := s.Reserve(context.Background(), bad); KindOf(err) != KindInvalid {
		t.Fatalf("empty agent UID must be invalid, got %v", err)
	}
}

// The admission decision order is part of the contract: Tenant before Agent before the slot. This pins the
// pure arithmetic each step relies on, with independent expected totals.
func TestBudgetAdmissionArithmeticTenantThenAgentThenSlot(t *testing.T) {
	// Tenant has room for 2 reservations of 100 (cap 250, used 0, reserved 100); Agent cap 150 holds only one.
	if !fits(250, 0, 100, 100) {
		t.Fatal("second reservation fits the tenant cap")
	}
	if fits(250, 0, 200, 100) {
		t.Fatal("third reservation must not fit the tenant cap")
	}
	if fits(150, 0, 100, 100) {
		t.Fatal("second reservation must not fit the agent cap")
	}
	// A lowered cap never refunds: used above the new cap simply denies.
	if fits(50, 80, 0, 1) {
		t.Fatal("a lowered cap below usage must deny")
	}
}
