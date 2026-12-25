//go:build budgetintegration

package budget

// Tenant-wide overflow freeze and immutable unresolved debt (plan P2-T3 Revision 3, finding 2).
//
// Test-integrity note: TestBudgetITAgentScopeOverflowFreezesOnlyThatAgent used to assert that a different Agent of
// the same Tenant is still admitted after an Agent-only arithmetic overflow. Review r1 (finding 2) and the owner's
// approved Revision 3 decision 2 reject that boundary because it lets work bypass an unrepresentable charge. That
// test contradicted the approved behavior, so it is replaced (not deleted) by TestBudgetITAgentOnlyOverflowFreezesTenant,
// which keeps its refusal of the affected Agent and strengthens it with the cross-Agent, cross-model, new-day and
// recreated-Agent refusals. Every assertion below reads independent SQL state, not only the returned error.

import (
	"context"
	"errors"
	"fmt"
	"math"
	"testing"
	"time"
)

const nearMax = int64(math.MaxInt64 - 10)

// overflowScope selects which counter is pushed to the edge of int64.
type overflowScope int

const (
	overflowTenant overflowScope = iota
	overflowAgent
	overflowBoth
)

func (l *ledger) pushToEdge(scope overflowScope, tenant, agent string, day time.Time) {
	l.t.Helper()
	if scope == overflowTenant || scope == overflowBoth {
		l.exec(`UPDATE budget.tenant_window SET used = $3 WHERE tenant_uid = $1 AND day = $2`, tenant, day, nearMax)
	}
	if scope == overflowAgent || scope == overflowBoth {
		l.exec(`UPDATE budget.agent_window SET used = $4 WHERE tenant_uid = $1 AND agent_uid = $2 AND day = $3`, tenant, agent, day, nearMax)
	}
}

func (l *ledger) frozen(tenant, agent string) (tenantFrozen, agentFrozen int64) {
	l.t.Helper()
	return l.int(`SELECT count(*) FROM budget.tenant_guard WHERE tenant_uid = $1 AND frozen`, tenant),
		l.int(`SELECT count(*) FROM budget.agent_guard WHERE tenant_uid = $1 AND agent_uid = $2 AND frozen`, tenant, agent)
}

func (l *ledger) quarantined(model string) int64 {
	l.t.Helper()
	return l.int(`SELECT count(*) FROM budget.model_policy WHERE model_id = $1 AND quarantined`, model)
}

func (l *ledger) debtCount(id string) int64 {
	l.t.Helper()
	return l.int(`SELECT count(*) FROM budget.unresolved_charge WHERE reservation_id = $1`, id)
}

func (l *ledger) unresolvedObligations(id string) int64 {
	l.t.Helper()
	return l.int(`SELECT count(*) FROM budget.obligation WHERE reservation_id = $1 AND kind = 'unresolved'`, id)
}

// assertDebt checks the immutable debt record's exact content.
func (l *ledger) assertDebt(t *testing.T, id, phase, op, slot string, previous, authoritative, unapplied int64) {
	t.Helper()
	if n := l.debtCount(id); n != 1 {
		t.Fatalf("%s: want exactly one debt record, have %d", id, n)
	}
	if got := l.text(`SELECT phase FROM budget.unresolved_charge WHERE reservation_id = $1`, id); got != phase {
		t.Fatalf("%s: phase %q want %q", id, got, phase)
	}
	if got := l.text(`SELECT operation_id FROM budget.unresolved_charge WHERE reservation_id = $1`, id); got != op {
		t.Fatalf("%s: operation %q want %q", id, got, op)
	}
	if got := l.text(`SELECT slot_disposition FROM budget.unresolved_charge WHERE reservation_id = $1`, id); got != slot {
		t.Fatalf("%s: slot disposition %q want %q", id, got, slot)
	}
	if got := l.int(`SELECT previous_charge FROM budget.unresolved_charge WHERE reservation_id = $1`, id); got != previous {
		t.Fatalf("%s: previous charge %d want %d", id, got, previous)
	}
	if got := l.int(`SELECT authoritative_charge FROM budget.unresolved_charge WHERE reservation_id = $1`, id); got != authoritative {
		t.Fatalf("%s: authoritative %d want %d", id, got, authoritative)
	}
	if got := l.int(`SELECT unapplied_amount FROM budget.unresolved_charge WHERE reservation_id = $1`, id); got != unapplied {
		t.Fatalf("%s: unapplied %d want %d", id, got, unapplied)
	}
	if n := l.unresolvedObligations(id); n != 1 {
		t.Fatalf("%s: want exactly one unresolved obligation, have %d", id, n)
	}
	if n := l.int(`SELECT count(*) FROM budget.obligation WHERE key = $1 AND kind = 'unresolved' AND seq = 0 AND state = 'pending'`, id+"/unresolved/0"); n != 1 {
		t.Fatalf("%s: the stable obligation key %s/unresolved/0 must be pending", id, id)
	}
}

func (l *ledger) wantCounters(t *testing.T, tenant, agent string, day time.Time, tUsed, tRes, aUsed, aRes int64) {
	t.Helper()
	if u, r := l.tenantWin(tenant, day); u != tUsed || r != tRes {
		t.Fatalf("tenant counters used=%d reserved=%d want %d/%d", u, r, tUsed, tRes)
	}
	if u, r := l.agentWin(tenant, agent, day); u != aUsed || r != aRes {
		t.Fatalf("agent counters used=%d reserved=%d want %d/%d", u, r, aUsed, aRes)
	}
}

// assertTenantStaysFrozen proves nothing in the frozen Tenant can obtain a fresh reservation: another Agent, another
// model, a recreated Agent UID, and a later UTC date. The implicated model is quarantined for every Tenant.
func assertTenantStaysFrozen(t *testing.T, l *ledger, s *Store, clk *tclock, tag string) {
	t.Helper()
	other := newRq(tag+"-other-agent", "agent-other-"+tag)
	other.model = "model-m2"
	if be := wantKind(t, reserveErr(s, other), KindFrozen); be.Scope != ScopeTenant {
		t.Fatalf("scope=%v want tenant", be.Scope)
	}
	sameModel := newRq(tag+"-same-model", "agent-sm-"+tag)
	wantKind(t, reserveErr(s, sameModel), KindQuarantined)
	recreated := newRq(tag+"-recreated", "agent-recreated-"+tag)
	recreated.model, recreated.agen = "model-m2", 7
	wantKind(t, reserveErr(s, recreated), KindFrozen)
	clk.off.Store(int64(48 * time.Hour))
	defer clk.off.Store(0)
	nextDay := newRq(tag+"-next-day", "agent-nd-"+tag)
	nextDay.model = "model-m2"
	wantKind(t, reserveErr(s, nextDay), KindFrozen)
}

func TestBudgetITAgentOnlyOverflowFreezesTenant(t *testing.T) {
	for _, c := range []struct {
		name  string
		scope overflowScope
	}{{"agent only", overflowAgent}, {"tenant only", overflowTenant}, {"both counters", overflowBoth}} {
		t.Run(c.name, func(t *testing.T) {
			l := newLedger(t)
			clk := &tclock{}
			s := l.open(clk.install)
			id := "ovf-" + fmt.Sprint(int(c.scope))
			res := mustReserve(t, s, newRq(id, "agent-a1"))
			mustMark(t, s, res)
			l.pushToEdge(c.scope, "tenant-a", "agent-a1", res.Day)
			tUsed, _ := l.tenantWin("tenant-a", res.Day)
			aUsed, _ := l.agentWin("tenant-a", "agent-a1", res.Day)
			ctx, cancel := ctxT()
			defer cancel()
			_, err := s.Settle(ctx, SettleRequest{ID: id, Epoch: 1, Outcome: OutcomeUsage, Usage: 50})
			wantKind(t, err, KindUnavailable)

			if st, _, _, _ := l.resState(id); st != StateUnresolved {
				t.Fatalf("state=%s", st)
			}
			if tf, af := l.frozen("tenant-a", "agent-a1"); tf != 1 || af != 1 {
				t.Fatalf("both the Tenant and the Agent must freeze, got tenant=%d agent=%d", tf, af)
			}
			if l.quarantined("model-m1") != 1 {
				t.Fatal("the implicated model must be quarantined")
			}
			l.wantCounters(t, "tenant-a", "agent-a1", res.Day, tUsed, 100, aUsed, 100) // no wrap, no clamp, no refund
			if l.slot("tenant-a", "agent-a1") != id {
				t.Fatal("the held slot must be retained")
			}
			l.assertDebt(t, id, phaseTerminal, "settle:usage:1", slotHeld, 0, 50, 50)
			assertTenantStaysFrozen(t, l, s, clk, "c"+fmt.Sprint(int(c.scope)))

			// The affected Agent (still frozen) is refused, an unaffected Tenant on another model is not,
			// and the quarantined model stays refused for that unaffected Tenant too (documented conservative effect).
			wantKind(t, reserveErr(s, newRq("again-"+id, "agent-a1")), KindQuarantined)
			b := newRq("tenant-b-"+id, "agent-b1")
			b.tenant, b.model = "tenant-b", "model-m2"
			mustReserve(t, s, b)
			b2 := newRq("tenant-b2-"+id, "agent-b2")
			b2.tenant = "tenant-b"
			wantKind(t, reserveErr(s, b2), KindQuarantined)
			if tf, _ := l.frozen("tenant-b", "agent-b1"); tf != 0 {
				t.Fatal("an unaffected Tenant must not be frozen")
			}
		})
	}
}

// lateOverflow settles reservation id with an outcome, optionally lets the old slot be released or taken by a
// second request, pushes the Tenant counter to the edge and applies an unrepresentable late correction.
type lateFixture struct {
	l    *ledger
	s    *Store
	a    *Reservation
	b    *Reservation
	day  time.Time
	corr string
}

func newLateFixture(t *testing.T, mode string) *lateFixture {
	t.Helper()
	l := newLedger(t)
	s := l.open()
	f := &lateFixture{l: l, s: s, corr: "late-corr-1"}
	f.a = mustReserve(t, s, newRq("late-a", "agent-late"))
	mustMark(t, s, f.a)
	f.day = f.a.Day
	switch mode {
	case "held": // unknown work keeps the slot; charge is H=100
		ctx, cancel := ctxT()
		defer cancel()
		if _, err := s.Settle(ctx, SettleRequest{ID: "late-a", Epoch: 1, Outcome: OutcomeUnknown}); err != nil {
			t.Fatalf("settle: %v", err)
		}
	case "empty", "occupied": // authoritative usage releases the slot; charge is 50
		settleOK(t, s, f.a, OutcomeUsage, 50)
		if mode == "occupied" {
			f.b = mustReserve(t, s, newRq("late-b", "agent-late"))
		}
	default:
		t.Fatalf("unknown mode %q", mode)
	}
	l.pushToEdge(overflowTenant, "tenant-a", "agent-late", f.day)
	return f
}

func (f *lateFixture) correct(t *testing.T, id string, usage int64) (CorrectResult, error) {
	t.Helper()
	ctx, cancel := ctxT()
	defer cancel()
	return f.s.Correct(ctx, "late-a", id, usage)
}

func TestBudgetITCorrectionOverflowRetainsUnreleasedSlot(t *testing.T) {
	f := newLateFixture(t, "held")
	l := f.l
	tUsed, tRes := l.tenantWin("tenant-a", f.day)
	aUsed, aRes := l.agentWin("tenant-a", "agent-late", f.day)
	_, err := f.correct(t, f.corr, 250) // recorded 100 (H) -> excess 150, not representable
	wantKind(t, err, KindUnavailable)
	if st, _, charge, _ := l.resState("late-a"); st != StateUnresolved || charge != 100 {
		t.Fatalf("state=%s charge=%d: the applied charge must be preserved", st, charge)
	}
	l.wantCounters(t, "tenant-a", "agent-late", f.day, tUsed, tRes, aUsed, aRes)
	if l.slot("tenant-a", "agent-late") != "late-a" {
		t.Fatal("the old, never-released slot must stay held")
	}
	l.assertDebt(t, "late-a", phaseCorrection, "correction:"+f.corr, slotHeld, 100, 250, 150)
	if tf, af := l.frozen("tenant-a", "agent-late"); tf != 1 || af != 1 || l.quarantined("model-m1") != 1 {
		t.Fatalf("freeze tenant=%d agent=%d quarantine=%d", tf, af, l.quarantined("model-m1"))
	}
	if l.int(`SELECT count(*) FROM budget.correction WHERE reservation_id = 'late-a'`) != 0 {
		t.Fatal("an unapplied correction is not a recorded correction")
	}
	// A never-released slot is not released on someone's behalf while accounting is unresolved.
	ctx, cancel := ctxT()
	defer cancel()
	_, err = f.s.ReleaseSlot(ctx, "late-a", ProofCompleted)
	wantKind(t, err, KindUnavailable)
	if l.slot("tenant-a", "agent-late") != "late-a" {
		t.Fatal("ReleaseSlot must not clear the held slot of unresolved accounting")
	}
}

func TestBudgetITCorrectionOverflowAfterReleaseLeavesEmptySlot(t *testing.T) {
	f := newLateFixture(t, "empty")
	l := f.l
	if l.slot("tenant-a", "agent-late") != "" {
		t.Fatal("precondition: the slot was released")
	}
	tUsed, tRes := l.tenantWin("tenant-a", f.day)
	aUsed, aRes := l.agentWin("tenant-a", "agent-late", f.day)
	_, err := f.correct(t, f.corr, 250) // recorded 50 -> excess 200
	wantKind(t, err, KindUnavailable)
	l.wantCounters(t, "tenant-a", "agent-late", f.day, tUsed, tRes, aUsed, aRes)
	if tRes != 0 || aRes != 0 {
		t.Fatalf("precondition: nothing reserved, got %d/%d", tRes, aRes)
	}
	if l.slot("tenant-a", "agent-late") != "" {
		t.Fatal("the empty guard must stay empty: the old execution is not recreated and R is not re-reserved")
	}
	if l.int(`SELECT count(*) FROM budget.reservation WHERE id = 'late-a' AND slot_released AND release_basis = 'completion'`) != 1 {
		t.Fatal("the recorded release and its basis must be preserved")
	}
	l.assertDebt(t, "late-a", phaseCorrection, "correction:"+f.corr, slotReleasedEmpty, 50, 250, 200)
	// The empty guard does not reopen admission: the durable Tenant freeze refuses a new request.
	n := newRq("late-new", "agent-late")
	n.model = "model-m2"
	wantKind(t, reserveErr(f.s, n), KindFrozen)
	if l.slot("tenant-a", "agent-late") != "" || l.resCount() != 1 {
		t.Fatal("a refused request must not obtain a slot or a reservation")
	}
	// Repeated release reads the recorded release and performs no guard update.
	ctx, cancel := ctxT()
	defer cancel()
	rel, err := f.s.ReleaseSlot(ctx, "late-a", ProofCompleted)
	if err != nil || !rel.AlreadyReleased {
		t.Fatalf("%+v %v", rel, err)
	}
}

func TestBudgetITCorrectionOverflowDoesNotOverwriteLiveSlot(t *testing.T) {
	f := newLateFixture(t, "occupied")
	l := f.l
	if l.slot("tenant-a", "agent-late") != "late-b" {
		t.Fatal("precondition: request B owns the guard")
	}
	bEpoch := l.int(`SELECT epoch FROM budget.reservation WHERE id = 'late-b'`)
	bLease := l.text(`SELECT lease_expires::text FROM budget.reservation WHERE id = 'late-b'`)
	tUsed, tRes := l.tenantWin("tenant-a", f.day)
	aUsed, aRes := l.agentWin("tenant-a", "agent-late", f.day)
	if tRes != 100 || aRes != 100 {
		t.Fatalf("precondition: only B's R is reserved, got %d/%d", tRes, aRes)
	}
	_, err := f.correct(t, f.corr, 250)
	wantKind(t, err, KindUnavailable)
	l.wantCounters(t, "tenant-a", "agent-late", f.day, tUsed, tRes, aUsed, aRes)
	if l.slot("tenant-a", "agent-late") != "late-b" {
		t.Fatal("B's exact slot ownership must be preserved")
	}
	if st, _, _, ep := l.resState("late-b"); st != StateReserved || ep != bEpoch {
		t.Fatalf("B state=%s epoch=%d want reserved/%d", st, ep, bEpoch)
	}
	if got := l.text(`SELECT lease_expires::text FROM budget.reservation WHERE id = 'late-b'`); got != bLease {
		t.Fatal("B's lease must not change")
	}
	l.assertDebt(t, "late-a", phaseCorrection, "correction:"+f.corr, slotReleasedOccupied, 50, 250, 200)
	if l.debtCount("late-b") != 0 {
		t.Fatal("the debt belongs to A only")
	}
	// A repeated release of A reads A's recorded release and never touches B's guard.
	ctx, cancel := ctxT()
	defer cancel()
	rel, err := f.s.ReleaseSlot(ctx, "late-a", ProofCompleted)
	if err != nil || !rel.AlreadyReleased || l.slot("tenant-a", "agent-late") != "late-b" {
		t.Fatalf("%+v %v slot=%q", rel, err, l.slot("tenant-a", "agent-late"))
	}
	// B may finish under its own fencing, but that never unfreezes the Tenant or admits request C.
	if _, err := f.s.Renew(ctx, "late-b", f.b.Epoch); err != nil {
		t.Fatalf("B may renew after the freeze: %v", err)
	}
	if _, err := f.s.MarkForwarding(ctx, "late-b", f.b.Epoch); err != nil {
		t.Fatalf("B may mark after the freeze: %v", err)
	}
	if _, err := f.s.Settle(ctx, SettleRequest{ID: "late-b", Epoch: f.b.Epoch, Outcome: OutcomeUsage, Usage: 5}); err != nil {
		t.Fatalf("B may settle after the freeze: %v", err)
	}
	if l.slot("tenant-a", "agent-late") != "" {
		t.Fatal("B's own completion releases B's slot")
	}
	if tf, af := l.frozen("tenant-a", "agent-late"); tf != 1 || af != 1 {
		t.Fatalf("B completing must not clear the freeze: tenant=%d agent=%d", tf, af)
	}
	c := newRq("late-c", "agent-late")
	c.model = "model-m2"
	wantKind(t, reserveErr(f.s, c), KindFrozen)
	wantKind(t, reserveErr(f.s, newRq("late-c2", "agent-late")), KindQuarantined)
	if l.debtCount("late-a") != 1 || l.unresolvedObligations("late-a") != 1 {
		t.Fatal("A's debt and obligation remain exactly one")
	}
}

func TestBudgetITUnresolvedDebtRetriesAndReconnect(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	// Terminal-phase debt: identical retries are the same unavailable outcome, different input conflicts.
	res := mustReserve(t, s, newRq("rt-1", "agent-rt"))
	mustMark(t, s, res)
	l.pushToEdge(overflowTenant, "tenant-a", "agent-rt", res.Day)
	ctx, cancel := ctxT()
	defer cancel()
	req := SettleRequest{ID: "rt-1", Epoch: 1, Outcome: OutcomeUsage, Usage: 50}
	_, err := s.Settle(ctx, req)
	wantKind(t, err, KindUnavailable)
	l.assertDebt(t, "rt-1", phaseTerminal, "settle:usage:1", slotHeld, 0, 50, 50)
	tUsed, tRes := l.tenantWin("tenant-a", res.Day)
	for i := 0; i < 2; i++ {
		_, err = s.Settle(ctx, req)
		wantKind(t, err, KindUnavailable)
	}
	wantKind(t, errOf(s.Settle(ctx, SettleRequest{ID: "rt-1", Epoch: 1, Outcome: OutcomeUsage, Usage: 51})), KindConflict)
	wantKind(t, errOf(s.Settle(ctx, SettleRequest{ID: "rt-1", Epoch: 1, Outcome: OutcomeUnknown})), KindConflict)
	_, err = s.Correct(ctx, "rt-1", "rt-c", 500)
	wantKind(t, err, KindUnavailable)
	rep, err := s.Recover(ctx, 10)
	if err != nil || rep.Examined != 0 {
		t.Fatalf("recovery must skip unresolved accounting: %+v %v", rep, err)
	}
	_, err = s.ReleaseSlot(ctx, "rt-1", ProofCompleted)
	wantKind(t, err, KindUnavailable)
	l.assertDebt(t, "rt-1", phaseTerminal, "settle:usage:1", slotHeld, 0, 50, 50)
	if u, r := l.tenantWin("tenant-a", res.Day); u != tUsed || r != tRes {
		t.Fatal("retries must not change counters")
	}
	if l.slot("tenant-a", "agent-rt") != "rt-1" {
		t.Fatal("the slot stays held")
	}

	// Reconnect: a brand new store sees the same durable state and the same answers.
	s.Close()
	s2 := l.open()
	_, err = s2.Settle(ctx, req)
	wantKind(t, err, KindUnavailable)
	l.assertDebt(t, "rt-1", phaseTerminal, "settle:usage:1", slotHeld, 0, 50, 50)
	pend, err := s2.PendingObligations(ctx, 100)
	if err != nil {
		t.Fatal(err)
	}
	found := 0
	for _, o := range pend {
		if o.Key == "rt-1/unresolved/0" && o.Kind == "unresolved" && o.Seq == 0 {
			found++
		}
	}
	if found != 1 {
		t.Fatalf("exactly one pending unresolved obligation expected, got %d in %+v", found, pend)
	}
	// Acknowledging delivery of the obligation does not resolve the debt.
	for _, o := range pend {
		if o.Key == "rt-1/unresolved/0" {
			if err := s2.AckObligation(ctx, o.Key, o.Content); err != nil {
				t.Fatal(err)
			}
		}
	}
	if st, _, _, _ := l.resState("rt-1"); st != StateUnresolved {
		t.Fatalf("an acknowledgement must not resolve the debt: %s", st)
	}
	n := newRq("rt-new", "agent-rt")
	n.model = "model-m2"
	wantKind(t, reserveErr(s2, n), KindFrozen)

	// Correction-phase debt: duplicate and conflicting correction identities and the replayed settlement.
	f := newLateFixture(t, "empty")
	_, err = f.correct(t, "dup-1", 250)
	wantKind(t, err, KindUnavailable)
	l2 := f.l
	l2.assertDebt(t, "late-a", phaseCorrection, "correction:dup-1", slotReleasedEmpty, 50, 250, 200)
	_, err = f.correct(t, "dup-1", 250) // identical retry: same outcome, no new record
	wantKind(t, err, KindUnavailable)
	_, err = f.correct(t, "dup-1", 300) // same identity, different report
	wantKind(t, err, KindConflict)
	_, err = f.correct(t, "dup-2", 900) // a different report never resolves implicitly
	wantKind(t, err, KindUnavailable)
	l2.assertDebt(t, "late-a", phaseCorrection, "correction:dup-1", slotReleasedEmpty, 50, 250, 200)
	cctx, ccancel := ctxT()
	defer ccancel()
	_, err = f.s.Settle(cctx, SettleRequest{ID: "late-a", Epoch: 1, Outcome: OutcomeUsage, Usage: 50})
	wantKind(t, err, KindUnavailable) // the historical settlement is not replayed as a fresh success
	_, err = f.s.Settle(cctx, SettleRequest{ID: "late-a", Epoch: 2, Outcome: OutcomeUsage, Usage: 50})
	wantKind(t, err, KindFenced)
	_, err = f.s.Settle(cctx, SettleRequest{ID: "late-a", Epoch: 1, Outcome: OutcomeUsage, Usage: 51})
	wantKind(t, err, KindConflict)
}

func TestBudgetITUnresolvedDebtCommitFailureAndLostAck(t *testing.T) {
	t.Run("failure before commit leaves no half freeze or debt", func(t *testing.T) {
		l := newLedger(t)
		s := l.open()
		res := mustReserve(t, s, newRq("cf-1", "agent-cf"))
		mustMark(t, s, res)
		l.pushToEdge(overflowBoth, "tenant-a", "agent-cf", res.Day)
		tUsed, tRes := l.tenantWin("tenant-a", res.Day)
		aUsed, aRes := l.agentWin("tenant-a", "agent-cf", res.Day)
		// The debt insert is the LAST write; denying it fails the transaction after the freeze updates ran.
		l.exec(fmt.Sprintf(`REVOKE INSERT ON budget.unresolved_charge FROM %s`, l.runtime))
		ctx, cancel := ctxT()
		defer cancel()
		req := SettleRequest{ID: "cf-1", Epoch: 1, Outcome: OutcomeUsage, Usage: 50}
		_, err := s.Settle(ctx, req)
		wantKind(t, err, KindUnavailable)
		if tf, af := l.frozen("tenant-a", "agent-cf"); tf != 0 || af != 0 || l.quarantined("model-m1") != 0 {
			t.Fatalf("no half-freeze: tenant=%d agent=%d quarantine=%d", tf, af, l.quarantined("model-m1"))
		}
		if st, _, _, _ := l.resState("cf-1"); st != StateReserved {
			t.Fatalf("state=%s", st)
		}
		if l.debtCount("cf-1") != 0 || l.unresolvedObligations("cf-1") != 0 || l.slot("tenant-a", "agent-cf") != "cf-1" {
			t.Fatal("a rolled-back transaction leaves no debt, obligation or slot change")
		}
		l.wantCounters(t, "tenant-a", "agent-cf", res.Day, tUsed, tRes, aUsed, aRes)
		// Restore the privilege and retry with the SAME operation identity: one durable record results.
		l.exec(fmt.Sprintf(`GRANT SELECT, INSERT ON budget.unresolved_charge TO %s`, l.runtime))
		_, err = s.Settle(ctx, req)
		wantKind(t, err, KindUnavailable)
		l.assertDebt(t, "cf-1", phaseTerminal, "settle:usage:1", slotHeld, 0, 50, 50)
		if tf, af := l.frozen("tenant-a", "agent-cf"); tf != 1 || af != 1 {
			t.Fatalf("freeze after the successful retry: tenant=%d agent=%d", tf, af)
		}
	})
	t.Run("lost acknowledgement after terminal commit yields one record without replay", func(t *testing.T) {
		l := newLedger(t)
		lost := true
		s := l.open(func(h *hooks) {
			h.afterCommit = func(op string) error {
				if op == "settle" && lost {
					lost = false
					return errors.New("acknowledgement lost")
				}
				return nil
			}
		})
		res := mustReserve(t, s, newRq("la-1", "agent-la"))
		mustMark(t, s, res)
		l.pushToEdge(overflowTenant, "tenant-a", "agent-la", res.Day)
		ctx, cancel := ctxT()
		defer cancel()
		req := SettleRequest{ID: "la-1", Epoch: 1, Outcome: OutcomeUsage, Usage: 50}
		_, err := s.Settle(ctx, req)
		if be := wantKind(t, err, KindUnavailable); !be.Ambiguous {
			t.Fatal("a lost acknowledgement is ambiguous")
		}
		l.assertDebt(t, "la-1", phaseTerminal, "settle:usage:1", slotHeld, 0, 50, 50) // the commit really happened
		_, err = s.Settle(ctx, req)
		if be := wantKind(t, err, KindUnavailable); be.Ambiguous {
			t.Fatal("the replayed retry is a definite unresolved outcome, not another ambiguous commit")
		}
		l.assertDebt(t, "la-1", phaseTerminal, "settle:usage:1", slotHeld, 0, 50, 50) // no second record or event
	})
	t.Run("lost acknowledgement after correction commit yields one record without replay", func(t *testing.T) {
		l := newLedger(t)
		lost := true
		s := l.open(func(h *hooks) {
			h.afterCommit = func(op string) error {
				if op == "correct" && lost {
					lost = false
					return errors.New("acknowledgement lost")
				}
				return nil
			}
		})
		res := mustReserve(t, s, newRq("lc-1", "agent-lc"))
		mustMark(t, s, res)
		settleOK(t, s, res, OutcomeUsage, 50)
		l.pushToEdge(overflowTenant, "tenant-a", "agent-lc", res.Day)
		ctx, cancel := ctxT()
		defer cancel()
		_, err := s.Correct(ctx, "lc-1", "lc-corr", 250)
		if be := wantKind(t, err, KindUnavailable); !be.Ambiguous {
			t.Fatal("a lost acknowledgement is ambiguous")
		}
		l.assertDebt(t, "lc-1", phaseCorrection, "correction:lc-corr", slotReleasedEmpty, 50, 250, 200)
		_, err = s.Correct(ctx, "lc-1", "lc-corr", 250)
		if be := wantKind(t, err, KindUnavailable); be.Ambiguous {
			t.Fatal("the retry is a definite unresolved outcome")
		}
		l.assertDebt(t, "lc-1", phaseCorrection, "correction:lc-corr", slotReleasedEmpty, 50, 250, 200)
	})
}

func TestBudgetITUnresolvedChargeRoleDenials(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	res := mustReserve(t, s, newRq("rd-1", "agent-rd"))
	mustMark(t, s, res)
	l.pushToEdge(overflowTenant, "tenant-a", "agent-rd", res.Day)
	ctx, cancel := ctxT()
	defer cancel()
	_, err := s.Settle(ctx, SettleRequest{ID: "rd-1", Epoch: 1, Outcome: OutcomeUsage, Usage: 50})
	wantKind(t, err, KindUnavailable)
	l.assertDebt(t, "rd-1", phaseTerminal, "settle:usage:1", slotHeld, 0, 50, 50)

	rc, err := connectPG(ctx, l.runtimeConn())
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = rc.Close(ctx) }()
	sqlState := func(err error) string {
		var pg interface{ SQLState() string }
		if err != nil && errors.As(err, &pg) {
			return pg.SQLState()
		}
		return ""
	}
	for _, q := range []string{
		`UPDATE budget.unresolved_charge SET unapplied_amount = 0`,
		`UPDATE budget.unresolved_charge SET phase = 'correction'`,
		`DELETE FROM budget.unresolved_charge`,
		`TRUNCATE budget.unresolved_charge`,
	} {
		if _, err := rc.Exec(ctx, q); sqlState(err) != "42501" {
			t.Errorf("the runtime role must be denied %q (42501), got %v", q, err)
		}
	}
	var n int64
	if err := rc.QueryRow(ctx, `SELECT count(*) FROM budget.unresolved_charge`).Scan(&n); err != nil || n != 1 {
		t.Fatalf("the runtime role reads the record: %d %v", n, err)
	}
	// One immutable first record per reservation, and checked components.
	dup := `INSERT INTO budget.unresolved_charge (reservation_id, tenant_uid, agent_uid, model_id, day, phase, operation_id, input_usage,
	        previous_charge, authoritative_charge, unapplied_amount, slot_disposition, created_at)
	        SELECT reservation_id, tenant_uid, agent_uid, model_id, day, phase, operation_id, input_usage,
	        previous_charge, authoritative_charge, unapplied_amount, slot_disposition, created_at FROM budget.unresolved_charge`
	if _, err := rc.Exec(ctx, dup); sqlState(err) != "23505" {
		t.Errorf("a second record for the same reservation must violate the primary key, got %v", err)
	}
	bad := map[string]string{
		"negative amount": `UPDATE budget.unresolved_charge SET unapplied_amount = -1`,
		"unknown phase":   `UPDATE budget.unresolved_charge SET phase = 'other'`,
		"unknown slot":    `UPDATE budget.unresolved_charge SET slot_disposition = 'stolen'`,
	}
	for name, q := range bad {
		if _, err := l.admin.Exec(context.Background(), q); sqlState(err) != "23514" {
			t.Errorf("%s: the table constraint must reject it (23514), got %v", name, err)
		}
	}
	if l.int(`SELECT count(*) FROM budget.unresolved_charge`) != 1 {
		t.Fatal("the record must still be exactly one")
	}
}

func TestBudgetITCollectionProofCountsOtherBudgetSession(t *testing.T) {
	l := newLedger(t)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	inspector, err := connectPG(ctx, theFixture.conn("postgres", theFixture.adminUser, theFixture.adminPass))
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = inspector.Close(ctx) }()
	count := func() (int, error) {
		var n int
		err := inspector.QueryRow(ctx, otherBudgetSessionsSQL).Scan(&n)
		return n, err
	}
	none := func() {}

	// The inspector itself carries the budget application name yet is never counted: a clean fixture proves collection.
	var own int
	if err := inspector.QueryRow(ctx, `SELECT count(*) FROM pg_stat_activity WHERE application_name = 'agentplane-budget' AND pid = pg_backend_pid()`).Scan(&own); err != nil || own != 1 {
		t.Fatalf("the inspection session must itself carry the budget application name (got %d, %v): the pid exclusion is what is under test", own, err)
	}
	// newLedger keeps its own setup session (l.admin), which also carries the budget application name. It is a genuine
	// other budget session: it must be counted now, and the inspector-only baseline exists only once it is closed.
	if n, err := count(); err != nil || n != 1 {
		t.Fatalf("the fixture's setup session must be counted as the one other budget session: %d %v", n, err)
	}
	if leakVerdict(0, count, 2, none) == nil {
		t.Fatal("the open setup session must suppress the proof")
	}
	if err := l.admin.Close(ctx); err != nil {
		t.Fatal(err)
	}
	l.admin = nil // t.Cleanup tolerates a closed or absent setup session and drops the database through its own connection
	if err := leakVerdict(0, count, 50, func() { time.Sleep(100 * time.Millisecond) }); err != nil {
		t.Fatalf("the inspector alone must allow the proof: %v", err)
	}
	if proofLine(nil) != collectedMarker {
		t.Fatal("the marker must be printable for a passing verdict")
	}

	// A genuine second budget session suppresses the proof while present.
	extra, err := connectPG(ctx, l.runtimeConn())
	if err != nil {
		t.Fatal(err)
	}
	if n, err := count(); err != nil || n < 1 {
		t.Fatalf("another budget session must be counted: %d %v", n, err)
	}
	verdict := leakVerdict(0, count, 3, none)
	if verdict == nil || proofLine(verdict) != "" {
		t.Fatalf("a live extra budget session must suppress the proof: %v", verdict)
	}
	// A real runtime pool connection counts too.
	st := l.open()
	mustReserve(t, st, newRq("proof-1", "agent-proof"))
	if n, err := count(); err != nil || n < 2 {
		t.Fatalf("the extra session and the pool connection must both count: %d %v", n, err)
	}

	// Only after both are closed is the proof permitted again.
	if err := extra.Close(ctx); err != nil {
		t.Fatal(err)
	}
	st.Close()
	if err := leakVerdict(0, count, 100, func() { time.Sleep(100 * time.Millisecond) }); err != nil {
		t.Fatalf("after collection the proof must hold: %v", err)
	}
	// Uncollected helpers and an observation failure never prove collection.
	if leakVerdict(1, count, 1, none) == nil {
		t.Fatal("an uncollected helper must prevent the proof")
	}
	if leakVerdict(0, func() (int, error) { return 0, errors.New("driver detail") }, 1, none) == nil {
		t.Fatal("an observation failure must prevent the proof")
	}
}

// An earlier successful correction C0 keeps its receipt after a later correction C1 overflows; replaying C0 must be
// unavailable (never a Duplicate success), must not add a charge, record or event, and must keep every counter.
func TestBudgetITSuccessfulCorrectionReplayAfterOverflowIsUnavailable(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	a := mustReserve(t, s, newRq("c0-a", "agent-c0"))
	mustMark(t, s, a)
	settleOK(t, s, a, OutcomeUsage, 50)
	ctx, cancel := ctxT()
	defer cancel()
	c0, err := s.Correct(ctx, "c0-a", "corr-0", 60) // excess 10, representable
	if err != nil || c0.Excess != 10 || c0.Duplicate {
		t.Fatalf("C0: %+v err=%v", c0, err)
	}
	l.pushToEdge(overflowTenant, "tenant-a", "agent-c0", a.Day)
	_, err = s.Correct(ctx, "c0-a", "corr-1", 900) // C1 overflows: the reservation becomes unresolved
	wantKind(t, err, KindUnavailable)
	if st, _, _, _ := l.resState("c0-a"); st != StateUnresolved {
		t.Fatalf("state=%s", st)
	}
	tUsed, tRes := l.tenantWin("tenant-a", a.Day)
	aUsed, aRes := l.agentWin("tenant-a", "agent-c0", a.Day)
	receipts := l.int(`SELECT count(*) FROM budget.correction WHERE reservation_id = 'c0-a'`)
	debts, obls := l.debtCount("c0-a"), l.unresolvedObligations("c0-a")
	all := l.int(`SELECT count(*) FROM budget.obligation WHERE reservation_id = 'c0-a'`)

	r, err := s.Correct(ctx, "c0-a", "corr-0", 60) // original input, historical success
	wantKind(t, err, KindUnavailable)
	if r.Duplicate || r.Excess != 0 {
		t.Fatalf("a replay must not be reported as success: %+v", r)
	}
	_, err = s.Correct(ctx, "c0-a", "corr-0", 70) // same identity, changed input
	wantKind(t, err, KindConflict)
	l.wantCounters(t, "tenant-a", "agent-c0", a.Day, tUsed, tRes, aUsed, aRes)
	if l.int(`SELECT count(*) FROM budget.correction WHERE reservation_id = 'c0-a'`) != receipts ||
		l.debtCount("c0-a") != debts || l.unresolvedObligations("c0-a") != obls ||
		l.int(`SELECT count(*) FROM budget.obligation WHERE reservation_id = 'c0-a'`) != all {
		t.Fatal("the replay created or removed a receipt, debt or obligation")
	}
	if got := l.int(`SELECT excess FROM budget.correction WHERE reservation_id = 'c0-a' AND correction_id = 'corr-0'`); got != 10 {
		t.Fatalf("the historical receipt must be preserved, excess=%d", got)
	}
}
