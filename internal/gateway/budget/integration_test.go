//go:build budgetintegration

package budget

import (
	"context"
	"errors"
	"fmt"
	"math"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

func settleOK(t *testing.T, s *Store, res *Reservation, o Outcome, usage int64) SettleResult {
	t.Helper()
	ctx, cancel := ctxT()
	defer cancel()
	out, err := s.Settle(ctx, SettleRequest{ID: res.ID, Epoch: res.Epoch, Outcome: o, Usage: usage})
	if err != nil {
		t.Fatalf("settle %s: %v", res.ID, err)
	}
	return out
}

func reserveErr(s *Store, r rq) error {
	ctx, cancel := ctxT()
	defer cancel()
	_, err := s.Reserve(ctx, r.req())
	return err
}

// ---- admission ----------------------------------------------------------------------------------

func TestBudgetITReserveWritesIndependentlyVerifiedCounters(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	r := newRq("res-1", "agent-1")
	res := mustReserve(t, s, r)
	if res.Epoch != 1 || res.State != StateReserved || res.Reserved != 100 || res.Existing {
		t.Fatalf("reservation: %+v", res)
	}
	if u, rs := l.tenantWin("tenant-a", res.Day); u != 0 || rs != 100 {
		t.Fatalf("tenant window used=%d reserved=%d", u, rs)
	}
	if u, rs := l.agentWin("tenant-a", "agent-1", res.Day); u != 0 || rs != 100 {
		t.Fatalf("agent window used=%d reserved=%d", u, rs)
	}
	if l.slot("tenant-a", "agent-1") != "res-1" || l.resCount() != 1 {
		t.Fatal("slot and reservation row must be committed with the counters")
	}
	if st, _, _, ep := l.resState("res-1"); st != StateReserved || ep != 1 {
		t.Fatalf("state=%s epoch=%d", st, ep)
	}
}

func TestBudgetITExactCapAdmitsAndOneBelowRefusesWithoutHalfReservation(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	exact := newRq("exact", "agent-exact")
	exact.tcap, exact.acap = 100, 100
	res := mustReserve(t, s, exact) // used+reserved+H == cap exactly
	if _, rs := l.tenantWin("tenant-a", res.Day); rs != 100 {
		t.Fatalf("exact cap must reserve H, reserved=%d", rs)
	}

	tight := newRq("tight", "agent-tight")
	tight.tenant = "tenant-b"
	tight.tcap, tight.acap = 99, 1000
	be := wantKind(t, reserveErr(s, tight), KindExhausted)
	if be.Scope != ScopeTenant || be.ResetAt.Hour() != 0 || be.ResetAt.Minute() != 0 || be.ResetAt.Location() != time.UTC || !be.ResetAt.After(l.dbNow()) {
		t.Fatalf("exhaustion must name the scope and the next UTC midnight: %+v", be)
	}
	if l.int(`SELECT count(*) FROM budget.reservation WHERE tenant_uid = 'tenant-b'`) != 0 ||
		l.text(`SELECT max(slot_reservation_id) FROM budget.agent_guard WHERE tenant_uid = 'tenant-b'`) != "" ||
		l.int(`SELECT COALESCE(sum(reserved), 0) FROM budget.tenant_window WHERE tenant_uid = 'tenant-b'`) != 0 ||
		l.int(`SELECT COALESCE(sum(reserved), 0) FROM budget.agent_window WHERE tenant_uid = 'tenant-b'`) != 0 {
		t.Fatal("a refusal must leave no half reservation or slot")
	}
}

func TestBudgetITZeroCapsDenyAndPrecedenceIsTenantThenAgentThenSlot(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	zeroT := newRq("z1", "agent-z1")
	zeroT.tcap = 0
	if be := wantKind(t, reserveErr(s, zeroT), KindExhausted); be.Scope != ScopeTenant {
		t.Fatalf("zero tenant cap: %+v", be)
	}
	zeroA := newRq("z2", "agent-z2")
	zeroA.tenant, zeroA.acap = "tenant-z2", 0
	if be := wantKind(t, reserveErr(s, zeroA), KindExhausted); be.Scope != ScopeAgent {
		t.Fatalf("zero agent cap: %+v", be)
	}
	both := newRq("z3", "agent-z3")
	both.tenant, both.tcap, both.acap = "tenant-z3", 0, 0
	if be := wantKind(t, reserveErr(s, both), KindExhausted); be.Scope != ScopeTenant {
		t.Fatalf("both exhausted: tenant must be reported first: %+v", be)
	}
	// Slot occupied is reported only when both caps fit; an exhausted scope wins over an occupied slot.
	first := newRq("p1", "agent-p")
	first.tenant = "tenant-p"
	mustReserve(t, s, first)
	second := newRq("p2", "agent-p")
	second.tenant, second.tcap = "tenant-p", 150 // 100 reserved + 100 > 150: tenant exhausted AND slot occupied
	wantKind(t, reserveErr(s, second), KindExhausted)
	second.tcap = 10_000
	wantKind(t, reserveErr(s, second), KindSlotOccupied)
}

func TestBudgetITConcurrentClientsOneAgentGetExactlyOneSlot(t *testing.T) {
	l := newLedger(t)
	stores := []*Store{l.open(), l.open(), l.open(), l.open()}
	const n = 24
	var wg sync.WaitGroup
	var ok, occupied, other atomic.Int64
	var day atomic.Pointer[time.Time]
	for i := 0; i < n; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			ctx, cancel := ctxT()
			defer cancel()
			res, err := stores[i%len(stores)].Reserve(ctx, newRq(fmt.Sprintf("c-%d", i), "agent-c").req())
			switch {
			case err == nil:
				ok.Add(1)
				d := res.Day
				day.Store(&d)
			case KindOf(err) == KindSlotOccupied:
				occupied.Add(1)
			default:
				other.Add(1)
			}
		}(i)
	}
	wg.Wait()
	if ok.Load() != 1 || occupied.Load() != n-1 || other.Load() != 0 {
		t.Fatalf("ok=%d occupied=%d other=%d", ok.Load(), occupied.Load(), other.Load())
	}
	d := *day.Load()
	if _, rs := l.tenantWin("tenant-a", d); rs != 100 {
		t.Fatalf("tenant reserved=%d, want exactly one H", rs)
	}
	if _, rs := l.agentWin("tenant-a", "agent-c", d); rs != 100 || l.resCount() != 1 {
		t.Fatalf("agent reserved=%d reservations=%d", rs, l.resCount())
	}
}

func TestBudgetITSeveralAgentsShareOneTenantCap(t *testing.T) {
	l := newLedger(t)
	stores := []*Store{l.open(), l.open(), l.open()}
	const agents = 8
	var wg sync.WaitGroup
	var ok, exhausted, other atomic.Int64
	var day atomic.Pointer[time.Time]
	for i := 0; i < agents; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			r := newRq(fmt.Sprintf("sh-%d", i), fmt.Sprintf("agent-sh-%d", i))
			r.tcap = 250 // room for exactly two reservations of 100
			ctx, cancel := ctxT()
			defer cancel()
			res, err := stores[i%len(stores)].Reserve(ctx, r.req())
			switch {
			case err == nil:
				ok.Add(1)
				d := res.Day
				day.Store(&d)
			case KindOf(err) == KindExhausted:
				exhausted.Add(1)
			default:
				other.Add(1)
			}
		}(i)
	}
	wg.Wait()
	if ok.Load() != 2 || exhausted.Load() != agents-2 || other.Load() != 0 {
		t.Fatalf("ok=%d exhausted=%d other=%d", ok.Load(), exhausted.Load(), other.Load())
	}
	if _, rs := l.tenantWin("tenant-a", *day.Load()); rs != 200 {
		t.Fatalf("tenant reserved=%d, want 200", rs)
	}
}

func TestBudgetITIndependentTenantsDoNotShareAllowance(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	a := newRq("ta", "agent-1")
	a.tcap = 100
	b := newRq("tb", "agent-1")
	b.tenant, b.tcap = "tenant-b", 100
	mustReserve(t, s, a)
	rb := mustReserve(t, s, b) // tenant-a being full must not affect tenant-b
	if _, rs := l.tenantWin("tenant-b", rb.Day); rs != 100 {
		t.Fatalf("tenant-b reserved=%d", rs)
	}
}

func TestBudgetITLargeCapsAndBoundsNeverWrap(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	big := newRq("big1", "agent-big")
	big.h, big.tcap, big.acap = math.MaxInt64, math.MaxInt64, math.MaxInt64
	res := mustReserve(t, s, big)
	if _, rs := l.tenantWin("tenant-a", res.Day); rs != math.MaxInt64 {
		t.Fatalf("reserved=%d", rs)
	}
	other := newRq("big2", "agent-big2")
	other.h, other.tcap, other.acap = math.MaxInt64, math.MaxInt64, math.MaxInt64
	wantKind(t, reserveErr(s, other), KindExhausted) // used+reserved+H would wrap; it must refuse, not wrap
	small := newRq("big3", "agent-big3")
	small.tcap, small.acap = math.MaxInt64, math.MaxInt64
	wantKind(t, reserveErr(s, small), KindExhausted)
	if _, rs := l.tenantWin("tenant-a", res.Day); rs != math.MaxInt64 {
		t.Fatalf("refusals must not change the counter: %d", rs)
	}
}

func TestBudgetITIdempotentReserveReturnsTheExistingOutcomeAndConflictsOnChangedInput(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	r := newRq("idem", "agent-i")
	first := mustReserve(t, s, r)
	again := mustReserve(t, s, r)
	if !again.Existing || again.Epoch != first.Epoch || !again.LeaseExpires.Equal(first.LeaseExpires) || l.resCount() != 1 {
		t.Fatalf("replay must return the stored reservation: %+v vs %+v", again, first)
	}
	if _, rs := l.tenantWin("tenant-a", first.Day); rs != 100 {
		t.Fatalf("a replay must not reserve twice: %d", rs)
	}
	changed := r
	changed.agent = "agent-other"
	wantKind(t, reserveErr(s, changed), KindConflict)
	changed = r
	changed.h = 99
	wantKind(t, reserveErr(s, changed), KindConflict) // model policy is immutable once recorded
}

// ---- identity and caps --------------------------------------------------------------------------

func TestBudgetITRecreatedAgentGetsFreshAllowanceButTenantUsageIsRetained(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	old := newRq("old-res", "agent-old")
	old.tcap = 150
	res := mustReserve(t, s, old)
	mustMark(t, s, res)
	settleOK(t, s, res, OutcomeUsage, 60)

	fresh := newRq("new-res", "agent-new-uid") // same tenant, new Agent UID
	fresh.tcap = 150
	wantKind(t, reserveErr(s, fresh), KindExhausted) // tenant used 60 + H 100 > 150: prior usage retained
	fresh.tcap = 200
	r2 := mustReserve(t, s, fresh)
	if u, rs := l.agentWin("tenant-a", "agent-new-uid", r2.Day); u != 0 || rs != 100 {
		t.Fatalf("a recreated Agent starts with a fresh allowance: used=%d reserved=%d", u, rs)
	}
	if u, rs := l.tenantWin("tenant-a", r2.Day); u != 60 || rs != 100 {
		t.Fatalf("tenant aggregate retains prior charges: used=%d reserved=%d", u, rs)
	}
	if u, _ := l.agentWin("tenant-a", "agent-old", res.Day); u != 60 || l.resCount() != 2 {
		t.Fatal("old Agent rows and reservations must be preserved")
	}
}

func TestBudgetITRecreatedTenantIsAFreshScope(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	a := newRq("ten-1", "agent-1")
	a.tcap = 100
	res := mustReserve(t, s, a)
	mustMark(t, s, res)
	settleOK(t, s, res, OutcomeUsage, 100)
	b := newRq("ten-2", "agent-1")
	b.tenant, b.tcap = "tenant-a-recreated", 100
	r2 := mustReserve(t, s, b)
	if u, rs := l.tenantWin("tenant-a-recreated", r2.Day); u != 0 || rs != 100 {
		t.Fatalf("fresh tenant scope: used=%d reserved=%d", u, rs)
	}
	if u, _ := l.tenantWin("tenant-a", res.Day); u != 100 {
		t.Fatal("old tenant rows must be preserved")
	}
}

func TestBudgetITCapGenerationsNeverLetAStaleSnapshotUndoALowerCap(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	r := newRq("g1", "agent-g")
	r.tgen, r.tcap = 5, 1000
	res := mustReserve(t, s, r)
	mustMark(t, s, res)
	settleOK(t, s, res, OutcomeUsage, 100)

	lower := newRq("g2", "agent-g")
	lower.tgen, lower.tcap = 6, 150 // newer generation lowers the cap below used+H
	wantKind(t, reserveErr(s, lower), KindExhausted)
	if g, c := l.int(`SELECT generation FROM budget.tenant_guard WHERE tenant_uid='tenant-a'`), l.int(`SELECT cap FROM budget.tenant_guard WHERE tenant_uid='tenant-a'`); g != 6 || c != 150 {
		t.Fatalf("the newer snapshot must persist even when the request is refused: gen=%d cap=%d", g, c)
	}
	stale := newRq("g3", "agent-g")
	stale.tgen, stale.tcap = 5, 100000 // older generation with a much higher cap cannot raise it
	wantKind(t, reserveErr(s, stale), KindStaleConfig)
	conflict := newRq("g4", "agent-g")
	conflict.tgen, conflict.tcap = 6, 151 // equal generation, conflicting cap
	wantKind(t, reserveErr(s, conflict), KindStaleConfig)
	if c := l.int(`SELECT cap FROM budget.tenant_guard WHERE tenant_uid='tenant-a'`); c != 150 {
		t.Fatalf("stale callers changed the cap to %d", c)
	}
	// The same applies to the Agent scope.
	ag := newRq("g5", "agent-g")
	ag.tgen, ag.tcap, ag.agen, ag.acap = 6, 150, 1, 1
	if k := KindOf(reserveErr(s, ag)); k != KindExhausted && k != KindStaleConfig {
		t.Fatalf("agent snapshot: %v", k)
	}
}

// ---- time ---------------------------------------------------------------------------------------

func TestBudgetITClockIsReadAfterTheGuardLockWait(t *testing.T) {
	l := newLedger(t)
	setup := l.open()
	res := mustReserve(t, setup, newRq("clk-0", "agent-clk"))
	settleOK(t, setup, res, OutcomeNoWork, 0)

	var seen atomic.Pointer[time.Time]
	s := l.open(func(h *hooks) {
		h.adjustClock = func(t time.Time) time.Time {
			if seen.Load() == nil {
				tt := t
				seen.Store(&tt)
			}
			return t
		}
	})
	d0 := l.dbNow()
	tx, err := l.admin.Begin(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := tx.Exec(context.Background(), `SELECT 1 FROM budget.tenant_guard WHERE tenant_uid = 'tenant-a' FOR UPDATE`); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() { done <- reserveErr(s, newRq("clk-1", "agent-clk")) }()
	time.Sleep(600 * time.Millisecond)
	if err := tx.Commit(context.Background()); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatalf("reserve after the lock wait: %v", err)
	}
	got := seen.Load()
	if got == nil || got.Sub(d0) < 500*time.Millisecond {
		t.Fatalf("the decision clock must be read after the lock wait: first read %v after %v", got, d0)
	}
}

func TestBudgetITUTCMidnightWindowsAndOldDaySettlement(t *testing.T) {
	l := newLedger(t)
	clk := &tclock{}
	s := l.open(clk.install)
	d1 := time.Date(2026, 12, 21, 23, 59, 50, 0, time.UTC)
	clk.fixed.Store(&d1)
	r := newRq("day-1", "agent-day")
	r.tcap, r.acap = 100, 100
	res := mustReserve(t, s, r)
	if res.Day.Format("2006-01-02") != "2026-12-21" {
		t.Fatalf("day=%v", res.Day)
	}
	mustMark(t, s, res)
	d2 := time.Date(2026, 12, 22, 0, 0, 5, 0, time.UTC)
	clk.fixed.Store(&d2)
	// Settlement changes only the stored original window.
	settleOK(t, s, res, OutcomeUsage, 100)
	if u, rs := l.tenantWin("tenant-a", res.Day); u != 100 || rs != 0 {
		t.Fatalf("old-day window used=%d reserved=%d", u, rs)
	}
	if l.int(`SELECT count(*) FROM budget.tenant_window WHERE day = '2026-12-22'`) != 0 {
		t.Fatal("settling an old-day reservation must not create or touch the new day's window")
	}
	// The new UTC day has a fresh allowance for the same caps.
	next := mustReserve(t, s, newRqWithCaps("day-2", "agent-day", 100, 100))
	if next.Day.Format("2006-01-02") != "2026-12-22" {
		t.Fatalf("day=%v", next.Day)
	}
}

func newRqWithCaps(id, agent string, tcap, acap int64) rq {
	r := newRq(id, agent)
	r.tcap, r.acap = tcap, acap
	return r
}

func TestBudgetITExecutionSlotSpansMidnight(t *testing.T) {
	l := newLedger(t)
	clk := &tclock{}
	s := l.open(clk.install)
	d1 := time.Date(2026, 12, 21, 23, 59, 59, 0, time.UTC)
	clk.fixed.Store(&d1)
	res := mustReserve(t, s, newRq("span-1", "agent-span"))
	mustMark(t, s, res)
	d2 := time.Date(2026, 12, 22, 0, 0, 1, 0, time.UTC)
	clk.fixed.Store(&d2)
	// The old-day execution still blocks new-day admission although the new day's window is empty.
	wantKind(t, reserveErr(s, newRq("span-2", "agent-span")), KindSlotOccupied)
	if l.int(`SELECT COALESCE(sum(reserved), 0) FROM budget.agent_window WHERE day = '2026-12-22'`) != 0 {
		t.Fatal("the refused request must not reserve in the new day")
	}
}

func TestBudgetITExecutionHorizonReleasesOnlyWhenValidatedAndNeverByElapsedTimeAlone(t *testing.T) {
	l := newLedger(t)
	clk := &tclock{}
	s := l.open(clk.install)
	withH := newRq("hz-1", "agent-hz")
	withH.horizon = 5 * time.Minute // synthetic test input, not a real backend validation
	res := mustReserve(t, s, withH)
	mustMark(t, s, res)
	settleOK(t, s, res, OutcomeUnknown, 0)
	if l.slot("tenant-a", "agent-hz") != "hz-1" {
		t.Fatal("unknown work must retain the slot")
	}
	ctx, cancel := ctxT()
	defer cancel()
	wantKind(t, errOf(s.ReleaseSlot(ctx, "hz-1", ProofHorizon)), KindRefused) // horizon not elapsed
	clk.off.Store(int64(5*time.Minute + time.Second))
	out, err := s.ReleaseSlot(ctx, "hz-1", ProofHorizon)
	if err != nil || out.AlreadyReleased || l.slot("tenant-a", "agent-hz") != "" {
		t.Fatalf("release after horizon: %+v %v", out, err)
	}
	again, err := s.ReleaseSlot(ctx, "hz-1", ProofHorizon)
	if err != nil || !again.AlreadyReleased {
		t.Fatalf("slot release is exactly-once: %+v %v", again, err)
	}

	// Without a validated horizon, a year of elapsed time never releases a possibly executing slot.
	none := newRq("hz-2", "agent-nohz")
	res2 := mustReserve(t, s, none)
	mustMark(t, s, res2)
	settleOK(t, s, res2, OutcomeUnknown, 0)
	clk.off.Store(int64(366 * 24 * time.Hour))
	wantKind(t, errOf(s.ReleaseSlot(ctx, "hz-2", ProofHorizon)), KindRefused)
	if l.slot("tenant-a", "agent-nohz") != "hz-2" {
		t.Fatal("no validated horizon: the slot must stay retained")
	}
	wantKind(t, reserveErr(s, newRq("hz-3", "agent-nohz")), KindSlotOccupied)
}

func errOf[T any](_ T, err error) error { return err }

// ---- settlement ---------------------------------------------------------------------------------

func TestBudgetITKnownUsageReleasesTheSlotAndPersistsOneObligation(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	res := mustReserve(t, s, newRq("use-1", "agent-u"))
	mustMark(t, s, res)
	out := settleOK(t, s, res, OutcomeUsage, 37)
	if out.Charge != 37 || !out.SlotReleased || out.AlreadySettled {
		t.Fatalf("%+v", out)
	}
	if u, rs := l.tenantWin("tenant-a", res.Day); u != 37 || rs != 0 {
		t.Fatalf("tenant used=%d reserved=%d", u, rs)
	}
	if u, rs := l.agentWin("tenant-a", "agent-u", res.Day); u != 37 || rs != 0 {
		t.Fatalf("agent used=%d reserved=%d", u, rs)
	}
	if l.slot("tenant-a", "agent-u") != "" {
		t.Fatal("authoritative completion releases the slot")
	}
	want := completionContent("use-1", "tenant-a", "agent-u", "model-m1", res.Day, "usage", 37, 1)
	if got := l.text(`SELECT content FROM budget.obligation WHERE key = 'use-1/completion/0'`); got != want {
		t.Fatalf("obligation content\n got %q\nwant %q", got, want)
	}
	mustReserve(t, s, newRq("use-2", "agent-u")) // the slot is reusable
}

func TestBudgetITProvedNoWorkIsZeroChargeAndImpossibleAfterTheMarker(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	res := mustReserve(t, s, newRq("nw-1", "agent-nw"))
	out := settleOK(t, s, res, OutcomeNoWork, 0)
	if out.Charge != 0 || !out.SlotReleased {
		t.Fatalf("%+v", out)
	}
	if u, rs := l.tenantWin("tenant-a", res.Day); u != 0 || rs != 0 {
		t.Fatalf("tenant used=%d reserved=%d", u, rs)
	}
	res2 := mustReserve(t, s, newRq("nw-2", "agent-nw"))
	mustMark(t, s, res2)
	ctx, cancel := ctxT()
	defer cancel()
	_, err := s.Settle(ctx, SettleRequest{ID: "nw-2", Epoch: res2.Epoch, Outcome: OutcomeNoWork})
	wantKind(t, err, KindConflict) // possibly forwarded: no-work cannot be proved
	if st, _, _, _ := l.resState("nw-2"); st != StateReserved {
		t.Fatalf("a refused settlement must not change state: %s", st)
	}
}

func TestBudgetITUnknownWorkChargesHAndRetainsTheSlotUntilProof(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	res := mustReserve(t, s, newRq("unk-1", "agent-unk"))
	mustMark(t, s, res)
	out := settleOK(t, s, res, OutcomeUnknown, 0)
	if out.Charge != 100 || out.SlotReleased {
		t.Fatalf("%+v", out)
	}
	if u, _ := l.tenantWin("tenant-a", res.Day); u != 100 {
		t.Fatalf("unknown consumption must never be refunded: used=%d", u)
	}
	wantKind(t, reserveErr(s, newRq("unk-2", "agent-unk")), KindSlotOccupied)
	ctx, cancel := ctxT()
	defer cancel()
	rel, err := s.ReleaseSlot(ctx, "unk-1", ProofCompleted)
	if err != nil || rel.AlreadyReleased {
		t.Fatalf("%+v %v", rel, err)
	}
	if rel, err = s.ReleaseSlot(ctx, "unk-1", ProofAborted); err != nil || !rel.AlreadyReleased {
		t.Fatalf("second release must be a no-op: %+v %v", rel, err)
	}
	mustReserve(t, s, newRq("unk-3", "agent-unk"))
	if u, _ := l.tenantWin("tenant-a", res.Day); u != 100 {
		t.Fatal("releasing the slot is not a refund")
	}
}

func TestBudgetITRacingSettlementsChargeOnceAndConflictingOutcomesAreRefused(t *testing.T) {
	l := newLedger(t)
	stores := []*Store{l.open(), l.open(), l.open(), l.open()}
	res := mustReserve(t, stores[0], newRq("race-1", "agent-race"))
	mustMark(t, stores[0], res)
	var wg sync.WaitGroup
	var fresh, already, bad atomic.Int64
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			ctx, cancel := ctxT()
			defer cancel()
			out, err := stores[i%len(stores)].Settle(ctx, SettleRequest{ID: "race-1", Epoch: res.Epoch, Outcome: OutcomeUsage, Usage: 42})
			switch {
			case err != nil:
				bad.Add(1)
			case out.AlreadySettled:
				already.Add(1)
			default:
				fresh.Add(1)
			}
		}(i)
	}
	wg.Wait()
	if fresh.Load() != 1 || already.Load() != 11 || bad.Load() != 0 {
		t.Fatalf("fresh=%d already=%d bad=%d", fresh.Load(), already.Load(), bad.Load())
	}
	if u, rs := l.tenantWin("tenant-a", res.Day); u != 42 || rs != 0 {
		t.Fatalf("charged more than once: used=%d reserved=%d", u, rs)
	}
	if l.int(`SELECT count(*) FROM budget.obligation WHERE reservation_id = 'race-1' AND kind = 'completion'`) != 1 {
		t.Fatal("exactly one completion obligation")
	}
	ctx, cancel := ctxT()
	defer cancel()
	_, err := stores[1].Settle(ctx, SettleRequest{ID: "race-1", Epoch: res.Epoch, Outcome: OutcomeUsage, Usage: 43})
	wantKind(t, err, KindConflict)
	_, err = stores[1].Settle(ctx, SettleRequest{ID: "race-1", Epoch: res.Epoch, Outcome: OutcomeUnknown})
	wantKind(t, err, KindConflict)
	_, err = stores[1].Settle(ctx, SettleRequest{ID: "race-1", Epoch: res.Epoch + 1, Outcome: OutcomeUsage, Usage: 42})
	wantKind(t, err, KindFenced)
}

func TestBudgetITUsageAboveHChargesInFullQuarantinesAndPersistsAViolation(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	res := mustReserve(t, s, newRq("over-1", "agent-over"))
	mustMark(t, s, res)
	out := settleOK(t, s, res, OutcomeUsage, 250)
	if out.Charge != 250 || !out.Quarantined {
		t.Fatalf("%+v", out)
	}
	if u, _ := l.tenantWin("tenant-a", res.Day); u != 250 {
		t.Fatalf("full representable charge expected, used=%d", u)
	}
	if l.int(`SELECT count(*) FROM budget.model_policy WHERE model_id='model-m1' AND quarantined`) != 1 ||
		l.int(`SELECT count(*) FROM budget.obligation WHERE reservation_id='over-1' AND kind='violation'`) != 1 {
		t.Fatal("quarantine and violation obligation must commit with the charge")
	}
	wantKind(t, reserveErr(s, newRq("over-2", "agent-over-2")), KindQuarantined)
	wantKind(t, reserveErr(s, newRq("over-3", "agent-over")), KindQuarantined) // no automatic clear
}

func TestBudgetITLateCorrectionsAddOnlyTheExcessOncePerCorrectionID(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	res := mustReserve(t, s, newRq("cor-1", "agent-cor"))
	mustMark(t, s, res)
	settleOK(t, s, res, OutcomeUsage, 50)
	ctx, cancel := ctxT()
	defer cancel()
	c1, err := s.Correct(ctx, "cor-1", "c1", 80)
	if err != nil || c1.Excess != 30 || c1.Charge != 80 || c1.Duplicate {
		t.Fatalf("%+v %v", c1, err)
	}
	if u, _ := l.tenantWin("tenant-a", res.Day); u != 80 {
		t.Fatalf("used=%d", u)
	}
	dup, err := s.Correct(ctx, "cor-1", "c1", 80)
	if err != nil || !dup.Duplicate || dup.Excess != 30 {
		t.Fatalf("%+v %v", dup, err)
	}
	if u, _ := l.tenantWin("tenant-a", res.Day); u != 80 {
		t.Fatalf("a duplicate correction must not charge again: used=%d", u)
	}
	lower, err := s.Correct(ctx, "cor-1", "c2", 70) // lower report: never a refund
	if err != nil || lower.Excess != 0 || lower.Charge != 80 {
		t.Fatalf("%+v %v", lower, err)
	}
	if u, _ := l.tenantWin("tenant-a", res.Day); u != 80 {
		t.Fatalf("a lower report must not refund: used=%d", u)
	}
	_, err = s.Correct(ctx, "cor-1", "c1", 99)
	wantKind(t, err, KindConflict)
	want := correctionContent("cor-1", "tenant-a", "agent-cor", "model-m1", res.Day, 1, 30, 80)
	if got := l.text(`SELECT content FROM budget.obligation WHERE key = 'cor-1/correction/1'`); got != want {
		t.Fatalf("correction obligation\n got %q\nwant %q", got, want)
	}
	if l.int(`SELECT count(*) FROM budget.obligation WHERE reservation_id='cor-1' AND kind='correction'`) != 1 {
		t.Fatal("exactly one correction obligation")
	}
	// A correction above H quarantines the model with a violation obligation.
	c3, err := s.Correct(ctx, "cor-1", "c3", 300)
	if err != nil || c3.Excess != 220 {
		t.Fatalf("%+v %v", c3, err)
	}
	wantKind(t, reserveErr(s, newRq("cor-2", "agent-cor")), KindQuarantined)
}

func TestBudgetITSyntheticHistoricalRLessThanHStillChargesTheModelBoundForUnknownWork(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	// Establish guards and the model policy through the real path, then seed an R<H record as fixture owner.
	setup := mustReserve(t, s, newRq("seed-0", "agent-seed"))
	settleOK(t, s, setup, OutcomeNoWork, 0)
	day := setup.Day
	l.exec(`INSERT INTO budget.reservation (id, tenant_uid, agent_uid, model_id, day, reserved, input_hash, state, epoch, lease_expires,
	        forward_marked, forward_marked_at, created_at) VALUES ('seed-1','tenant-a','agent-seed','model-m1',$1,40,'seeded','reserved',1,
	        clock_timestamp() + interval '1 hour', true, clock_timestamp(), clock_timestamp())`, day)
	l.exec(`UPDATE budget.tenant_window SET reserved = reserved + 40 WHERE tenant_uid='tenant-a' AND day=$1`, day)
	l.exec(`UPDATE budget.agent_window SET reserved = reserved + 40 WHERE tenant_uid='tenant-a' AND agent_uid='agent-seed' AND day=$1`, day)
	l.exec(`UPDATE budget.agent_guard SET slot_reservation_id='seed-1' WHERE tenant_uid='tenant-a' AND agent_uid='agent-seed'`)
	ctx, cancel := ctxT()
	defer cancel()
	out, err := s.Settle(ctx, SettleRequest{ID: "seed-1", Epoch: 1, Outcome: OutcomeUnknown})
	if err != nil || out.Charge != 100 {
		t.Fatalf("unknown work must be charged the model's H (100), not its smaller R (40): %+v %v", out, err)
	}
	if u, rs := l.tenantWin("tenant-a", day); u != 100 || rs != 0 {
		t.Fatalf("used=%d reserved=%d", u, rs)
	}
}

func TestBudgetITUnrepresentableChargeFreezesTheTenantAndRetainsTheSlot(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	res := mustReserve(t, s, newRq("ovf-1", "agent-ovf"))
	mustMark(t, s, res)
	l.exec(`UPDATE budget.tenant_window SET used = $2 WHERE tenant_uid='tenant-a' AND day=$1`, res.Day, int64(math.MaxInt64-10))
	ctx, cancel := ctxT()
	defer cancel()
	_, err := s.Settle(ctx, SettleRequest{ID: "ovf-1", Epoch: 1, Outcome: OutcomeUsage, Usage: 50})
	wantKind(t, err, KindUnavailable)
	if st, _, _, _ := l.resState("ovf-1"); st != StateUnresolved {
		t.Fatalf("state=%s", st)
	}
	if u, rs := l.tenantWin("tenant-a", res.Day); u != math.MaxInt64-10 || rs != 100 {
		t.Fatalf("no wrap, no clamp, reservation still counted: used=%d reserved=%d", u, rs)
	}
	if l.slot("tenant-a", "agent-ovf") != "ovf-1" {
		t.Fatal("the slot must stay retained")
	}
	if l.int(`SELECT count(*) FROM budget.tenant_guard WHERE tenant_uid='tenant-a' AND frozen`) != 1 ||
		l.int(`SELECT count(*) FROM budget.obligation WHERE reservation_id='ovf-1' AND kind='violation'`) != 1 {
		t.Fatal("freeze and violation obligation must persist before reporting unavailable")
	}
	// Another Agent in the frozen Tenant cannot bypass the freeze.
	be := wantKind(t, reserveErr(s, newRq("ovf-2", "agent-other")), KindFrozen)
	if be.Scope != ScopeTenant {
		t.Fatalf("scope=%v", be.Scope)
	}
	// And the unresolved reservation is not silently settled by a retry.
	_, err = s.Settle(ctx, SettleRequest{ID: "ovf-1", Epoch: 1, Outcome: OutcomeUsage, Usage: 50})
	wantKind(t, err, KindUnavailable)
}

func TestBudgetITAgentScopeOverflowFreezesOnlyThatAgent(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	res := mustReserve(t, s, newRq("aovf-1", "agent-a1"))
	mustMark(t, s, res)
	l.exec(`UPDATE budget.agent_window SET used = $2 WHERE tenant_uid='tenant-a' AND agent_uid='agent-a1' AND day=$1`,
		res.Day, int64(math.MaxInt64-10))
	ctx, cancel := ctxT()
	defer cancel()
	_, err := s.Settle(ctx, SettleRequest{ID: "aovf-1", Epoch: 1, Outcome: OutcomeUsage, Usage: 50})
	wantKind(t, err, KindUnavailable)
	wantKind(t, reserveErr(s, newRq("aovf-2", "agent-a1")), KindFrozen)
	mustReserve(t, s, newRq("aovf-3", "agent-a2")) // a different Agent of the same Tenant is unaffected
}

func TestBudgetITInconsistentReservedStateFailsClosedWithoutUnderflow(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	res := mustReserve(t, s, newRq("inc-1", "agent-inc"))
	mustMark(t, s, res)
	l.exec(`UPDATE budget.agent_window SET reserved = 10 WHERE tenant_uid='tenant-a' AND agent_uid='agent-inc'`)
	ctx, cancel := ctxT()
	defer cancel()
	_, err := s.Settle(ctx, SettleRequest{ID: "inc-1", Epoch: 1, Outcome: OutcomeUsage, Usage: 5})
	wantKind(t, err, KindUnavailable)
	if st, _, _, _ := l.resState("inc-1"); st != StateReserved {
		t.Fatalf("state=%s", st)
	}
	if u, rs := l.agentWin("tenant-a", "agent-inc", res.Day); u != 0 || rs != 10 {
		t.Fatalf("no implicit repair: used=%d reserved=%d", u, rs)
	}
}

// ---- recovery and fencing ----------------------------------------------------------------------

func TestBudgetITOldEpochAndExpiredOwnersCannotRenewMarkOrSettle(t *testing.T) {
	l := newLedger(t)
	s := l.open(func(h *hooks) { h.lease = 300 * time.Millisecond })
	res := mustReserve(t, s, newRq("fen-1", "agent-fen"))
	ctx, cancel := ctxT()
	defer cancel()
	if _, err := s.Renew(ctx, "fen-1", 1); err != nil { // within the lease
		t.Fatalf("renew within lease: %v", err)
	}
	time.Sleep(700 * time.Millisecond)
	_, err := s.Renew(ctx, "fen-1", 1)
	wantKind(t, err, KindFenced)
	_, err = s.MarkForwarding(ctx, "fen-1", 1)
	wantKind(t, err, KindFenced)
	_, err = s.Settle(ctx, SettleRequest{ID: "fen-1", Epoch: 1, Outcome: OutcomeNoWork})
	wantKind(t, err, KindFenced)
	rep, err := s.Recover(ctx, 10)
	if err != nil || rep.Recovered != 1 {
		t.Fatalf("%+v %v", rep, err)
	}
	st, outcome, charge, epoch := l.resState("fen-1")
	if st != StateSettled || outcome != "recovered_no_work" || charge != 0 || epoch != 2 {
		t.Fatalf("state=%s outcome=%s charge=%d epoch=%d", st, outcome, charge, epoch)
	}
	// The old owner cannot win after recovery either.
	_, err = s.Settle(ctx, SettleRequest{ID: "fen-1", Epoch: res.Epoch, Outcome: OutcomeNoWork})
	wantKind(t, err, KindFenced)
	_, err = s.Renew(ctx, "fen-1", 1)
	wantKind(t, err, KindRefused)
	if l.slot("tenant-a", "agent-fen") != "" {
		t.Fatal("proved no work releases the slot")
	}
}

func TestBudgetITMarkerIsDurableIdempotentAndSurvivesARestart(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	res := mustReserve(t, s, newRq("mk-1", "agent-mk"))
	ctx, cancel := ctxT()
	defer cancel()
	first, err := s.MarkForwarding(ctx, "mk-1", 1)
	if err != nil || first.AlreadyMarked {
		t.Fatalf("%+v %v", first, err)
	}
	second, err := s.MarkForwarding(ctx, "mk-1", 1)
	if err != nil || !second.AlreadyMarked {
		t.Fatalf("a repeated marker must report already-marked, never fresh permission: %+v %v", second, err)
	}
	s.Close() // simulated gateway restart
	s2 := l.open()
	third, err := s2.MarkForwarding(ctx, "mk-1", 1)
	if err != nil || !third.AlreadyMarked {
		t.Fatalf("marker must survive a restart: %+v %v", third, err)
	}
	if l.int(`SELECT count(*) FROM budget.reservation WHERE id='mk-1' AND forward_marked AND forward_marked_at IS NOT NULL`) != 1 || res.Epoch != 1 {
		t.Fatal("marker row state")
	}
}

func TestBudgetITCrashBeforeAndAfterTheMarkerRecoversDifferently(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	pre := l.startChild("reserve", map[string]string{"ID": "crash-pre", "TENANT": "tenant-a", "AGENT": "agent-pre", "MODEL": "model-m1", "H": "100", "LEASE_MS": "300"})
	if got := pre.line(t); got != "OK 1" {
		t.Fatalf("child: %s", got)
	}
	pre.wait(t)
	post := l.startChild("reserve-mark", map[string]string{"ID": "crash-post", "TENANT": "tenant-a", "AGENT": "agent-post", "MODEL": "model-m1", "H": "100", "LEASE_MS": "300"})
	if got := post.line(t); got != "OK 1" {
		t.Fatalf("child: %s", got)
	}
	post.wait(t)
	if st, _, _, _ := l.resState("crash-pre"); st != StateReserved {
		t.Fatal("the reservation must survive its owner process")
	}
	time.Sleep(700 * time.Millisecond)
	ctx, cancel := ctxT()
	defer cancel()
	rep, err := s.Recover(ctx, 10)
	if err != nil || rep.Recovered != 2 || rep.SlotsRetained != 1 {
		t.Fatalf("%+v %v", rep, err)
	}
	if _, outcome, charge, _ := l.resState("crash-pre"); outcome != "recovered_no_work" || charge != 0 {
		t.Fatalf("pre-marker: %s %d", outcome, charge)
	}
	if _, outcome, charge, _ := l.resState("crash-post"); outcome != "recovered_unknown" || charge != 100 {
		t.Fatalf("post-marker: %s %d", outcome, charge)
	}
	if l.slot("tenant-a", "agent-pre") != "" || l.slot("tenant-a", "agent-post") != "crash-post" {
		t.Fatal("pre-marker releases the slot; post-marker retains it")
	}
	if rep2, err := s.Recover(ctx, 10); err != nil || rep2.Examined != 0 {
		t.Fatalf("a second pass must find nothing: %+v %v", rep2, err)
	}
	// The uncertainty persists across a restart of the gateway's store.
	s.Close()
	s2 := l.open()
	wantKind(t, reserveErr(s2, newRq("crash-next", "agent-post")), KindSlotOccupied)
}

func TestBudgetITCompetingRecoverersSettleEachReservationOnce(t *testing.T) {
	l := newLedger(t)
	setup := l.open(func(h *hooks) { h.lease = 200 * time.Millisecond })
	for i := 0; i < 5; i++ {
		res := mustReserve(t, setup, newRq(fmt.Sprintf("rc-%d", i), fmt.Sprintf("agent-rc-%d", i)))
		if i%2 == 0 {
			mustMark(t, setup, res)
		}
	}
	time.Sleep(600 * time.Millisecond)
	stores := []*Store{l.open(), l.open(), l.open(), l.open(), l.open(), l.open()}
	var wg sync.WaitGroup
	var total atomic.Int64
	var failed atomic.Int64
	for _, s := range stores {
		wg.Add(1)
		go func(s *Store) {
			defer wg.Done()
			ctx, cancel := ctxT()
			defer cancel()
			rep, err := s.Recover(ctx, 10)
			if err != nil {
				failed.Add(1)
				return
			}
			total.Add(int64(rep.Recovered))
		}(s)
	}
	wg.Wait()
	if total.Load() != 5 || failed.Load() != 0 {
		t.Fatalf("recovered=%d failed=%d", total.Load(), failed.Load())
	}
	if got := l.int(`SELECT COALESCE(sum(used), 0) FROM budget.tenant_window`); got != 300 { // 3 marked * H
		t.Fatalf("each reservation is charged at most once: tenant used=%d", got)
	}
	if got := l.int(`SELECT COALESCE(sum(reserved), 0) FROM budget.tenant_window`); got != 0 {
		t.Fatalf("reserved=%d", got)
	}
	if l.int(`SELECT count(*) FROM budget.obligation WHERE kind='completion'`) != 5 {
		t.Fatal("exactly one completion obligation per recovered reservation")
	}
}

func TestBudgetITLostAcknowledgementAfterReserveCommitRecoversTheSameResult(t *testing.T) {
	l := newLedger(t)
	var once atomic.Bool
	s := l.open(func(h *hooks) {
		h.afterCommit = func(op string) error {
			if op == "reserve" && once.CompareAndSwap(false, true) {
				return errors.New("acknowledgement lost")
			}
			return nil
		}
	})
	r := newRq("lost-1", "agent-lost")
	be := wantKind(t, reserveErr(s, r), KindUnavailable)
	if !be.Ambiguous {
		t.Fatal("a lost COMMIT acknowledgement must be reported as ambiguous")
	}
	if l.resCount() != 1 || l.slot("tenant-a", "agent-lost") != "lost-1" {
		t.Fatal("the COMMIT really happened")
	}
	// A fresh id is a different request and must not obtain a second grant while the slot is held.
	wantKind(t, reserveErr(s, newRq("lost-2", "agent-lost")), KindSlotOccupied)
	again := mustReserve(t, s, r) // retry with the SAME id recovers the one result
	if !again.Existing || again.ID != "lost-1" {
		t.Fatalf("%+v", again)
	}
	if _, rs := l.tenantWin("tenant-a", again.Day); rs != 100 || l.resCount() != 1 {
		t.Fatalf("exactly one reservation: reserved=%d rows=%d", rs, l.resCount())
	}
}

func TestBudgetITLostAcknowledgementAfterSettleCommitRetriesWithoutADoubleCharge(t *testing.T) {
	l := newLedger(t)
	var once atomic.Bool
	s := l.open(func(h *hooks) {
		h.afterCommit = func(op string) error {
			if op == "settle" && once.CompareAndSwap(false, true) {
				return errors.New("acknowledgement lost")
			}
			return nil
		}
	})
	res := mustReserve(t, s, newRq("lost-s", "agent-ls"))
	mustMark(t, s, res)
	ctx, cancel := ctxT()
	defer cancel()
	req := SettleRequest{ID: "lost-s", Epoch: res.Epoch, Outcome: OutcomeUsage, Usage: 25}
	_, err := s.Settle(ctx, req)
	if be := wantKind(t, err, KindUnavailable); !be.Ambiguous {
		t.Fatal("ambiguous commit expected")
	}
	out, err := s.Settle(ctx, req)
	if err != nil || !out.AlreadySettled || out.Charge != 25 {
		t.Fatalf("%+v %v", out, err)
	}
	if u, rs := l.tenantWin("tenant-a", res.Day); u != 25 || rs != 0 {
		t.Fatalf("charged once: used=%d reserved=%d", u, rs)
	}
}

func TestBudgetITPendingObligationsSurviveReconnectAndAcknowledgeOnlyMatchingContent(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	res := mustReserve(t, s, newRq("ob-1", "agent-ob"))
	mustMark(t, s, res)
	settleOK(t, s, res, OutcomeUsage, 10)
	s.Close()
	s2 := l.open()
	ctx, cancel := ctxT()
	defer cancel()
	pend, err := s2.PendingObligations(ctx, 10)
	if err != nil || len(pend) != 1 || pend[0].Key != "ob-1/completion/0" || pend[0].Acknowledged {
		t.Fatalf("%+v %v", pend, err)
	}
	wantKind(t, s2.AckObligation(ctx, pend[0].Key, pend[0].Content+"x"), KindConflict)
	if p, _ := s2.PendingObligations(ctx, 10); len(p) != 1 {
		t.Fatal("a mismatched acknowledgement must not clear the obligation")
	}
	if err := s2.AckObligation(ctx, pend[0].Key, pend[0].Content); err != nil {
		t.Fatal(err)
	}
	if err := s2.AckObligation(ctx, pend[0].Key, pend[0].Content); err != nil {
		t.Fatalf("a repeated matching acknowledgement is idempotent: %v", err)
	}
	if p, _ := s2.PendingObligations(ctx, 10); len(p) != 0 {
		t.Fatal("acknowledged obligation must leave the pending list")
	}
	wantKind(t, s2.AckObligation(ctx, "nope/completion/0", "x"), KindNotFound)
}

// ---- SQL, failure and resource behavior ---------------------------------------------------------

func TestBudgetITConstraintFailureRollsBackEveryWrite(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	l.exec(`ALTER TABLE budget.reservation ADD CONSTRAINT p2t3_boom CHECK (id <> 'boom-id') NOT VALID`)
	err := reserveErr(s, newRq("boom-id", "agent-boom"))
	wantKind(t, err, KindUnavailable)
	if l.resCount() != 0 || l.slot("tenant-a", "agent-boom") != "" ||
		l.int(`SELECT COALESCE(sum(reserved), 0) FROM budget.tenant_window`) != 0 ||
		l.int(`SELECT COALESCE(sum(reserved), 0) FROM budget.agent_window`) != 0 {
		t.Fatal("window updates must roll back with the failed reservation insert")
	}
	mustReserve(t, s, newRq("fine-id", "agent-boom")) // the store is healthy afterwards
}

func TestBudgetITLockTimeoutAndCancellationFailBoundedAndLeaveNoState(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	res := mustReserve(t, s, newRq("lk-0", "agent-lk"))
	settleOK(t, s, res, OutcomeNoWork, 0)
	tx, err := l.admin.Begin(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := tx.Exec(context.Background(), `SELECT 1 FROM budget.agent_guard WHERE agent_uid = 'agent-lk' FOR UPDATE`); err != nil {
		t.Fatal(err)
	}
	start := time.Now()
	err = reserveErr(s, newRq("lk-1", "agent-lk"))
	elapsed := time.Since(start)
	wantKind(t, err, KindUnavailable)
	if elapsed > 2500*time.Millisecond {
		t.Fatalf("operation exceeded the 2-second bound: %v", elapsed)
	}
	cctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()
	_, err = s.Reserve(cctx, newRq("lk-2", "agent-lk").req())
	wantKind(t, err, KindUnavailable)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("a caller deadline must remain visible: %v", err)
	}
	if err := tx.Rollback(context.Background()); err != nil {
		t.Fatal(err)
	}
	if l.resCount() != 1 {
		t.Fatalf("failed attempts must leave no reservation: %d", l.resCount())
	}
	mustReserve(t, s, newRq("lk-3", "agent-lk"))
}

func TestBudgetITTerminatedBackendIsReplacedAndStateIsRetained(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	res := mustReserve(t, s, newRq("term-1", "agent-term"))
	mustMark(t, s, res)
	settleOK(t, s, res, OutcomeUsage, 7)
	rows, err := l.admin.Query(context.Background(),
		`SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = $1 AND application_name = 'agentplane-budget'`, l.runtime)
	if err != nil {
		t.Fatal(err)
	}
	n := 0
	for rows.Next() {
		n++
	}
	rows.Close()
	if n == 0 {
		t.Fatal("the fixture admin found no runtime backend to terminate")
	}
	ctx, cancel := ctxT()
	defer cancel()
	var last error
	for i := 0; i < 6; i++ {
		if _, last = s.PendingObligations(ctx, 5); last == nil {
			break
		}
		wantKind(t, last, KindUnavailable)
		time.Sleep(100 * time.Millisecond)
	}
	if last != nil {
		t.Fatalf("the pool did not recover from a terminated backend: %v", last)
	}
	if u, _ := l.tenantWin("tenant-a", res.Day); u != 7 {
		t.Fatalf("state must be retained: used=%d", u)
	}
	mustReserve(t, s, newRq("term-2", "agent-term"))
}

func TestBudgetITKilledClientProcessLeavesStateThatAnotherClientRecovers(t *testing.T) {
	l := newLedger(t)
	s := l.open()
	child := l.startChild("hold", map[string]string{"ID": "kill-1", "TENANT": "tenant-a", "AGENT": "agent-kill", "MODEL": "model-m1", "H": "100", "LEASE_MS": "300"})
	if got := child.line(t); got != "OK 1" {
		t.Fatalf("child: %s", got)
	}
	child.kill() // SIGKILL of this exact owned child
	if st, _, _, _ := l.resState("kill-1"); st != StateReserved || l.slot("tenant-a", "agent-kill") != "kill-1" {
		t.Fatal("state must survive the client process")
	}
	time.Sleep(700 * time.Millisecond)
	ctx, cancel := ctxT()
	defer cancel()
	rep, err := s.Recover(ctx, 10)
	if err != nil || rep.Recovered != 1 || rep.SlotsRetained != 1 {
		t.Fatalf("%+v %v", rep, err)
	}
	if _, outcome, charge, _ := l.resState("kill-1"); outcome != "recovered_unknown" || charge != 100 {
		t.Fatalf("%s %d", outcome, charge)
	}
}

func TestBudgetITRoleGrantsAndDenialsAreEnforcedByTheDatabase(t *testing.T) {
	l := newLedger(t)
	audit := "ba_" + l.suffix
	l.exec(fmt.Sprintf(`CREATE ROLE %s LOGIN PASSWORD 'auditpw%s' NOSUPERUSER`, audit, l.suffix))
	l.exec(fmt.Sprintf(`GRANT CONNECT ON DATABASE %s TO %s`, l.db, audit))
	l.exec(`CREATE SCHEMA auditx`)
	l.exec(`CREATE TABLE auditx.records (id integer PRIMARY KEY, body text)`)
	l.exec(fmt.Sprintf(`GRANT USAGE ON SCHEMA auditx TO %s`, audit))
	l.exec(fmt.Sprintf(`GRANT SELECT, INSERT ON auditx.records TO %s`, audit))
	l.exec(`INSERT INTO auditx.records VALUES (1, 'sentinel')`)
	s := l.open()
	res := mustReserve(t, s, newRq("rg-1", "agent-rg"))
	mustMark(t, s, res)
	settleOK(t, s, res, OutcomeUsage, 5)

	ctx, cancel := ctxT()
	defer cancel()
	rt, err := connectPG(ctx, l.runtimeConn())
	if err != nil {
		t.Fatal(err)
	}
	defer rt.Close(ctx)
	denied := []string{
		`DELETE FROM budget.reservation`, `TRUNCATE budget.reservation`, `DROP TABLE budget.reservation`,
		`CREATE TABLE budget.evil (i integer)`, `CREATE SCHEMA evil`, `ALTER TABLE budget.reservation ADD COLUMN x integer`,
		`SELECT * FROM auditx.records`, `INSERT INTO auditx.records VALUES (2, 'x')`, `DELETE FROM budget.tenant_guard`,
	}
	for _, q := range denied {
		_, err := rt.Exec(ctx, q)
		var pg interface{ SQLState() string }
		if err == nil || !errors.As(err, &pg) || pg.SQLState() != "42501" {
			t.Errorf("runtime role must be denied %q with 42501, got %v", q, err)
		}
	}
	for _, q := range []string{`SELECT count(*) FROM budget.reservation`, `UPDATE budget.model_policy SET quarantined = quarantined WHERE false`,
		`INSERT INTO budget.correction (reservation_id, correction_id, usage, excess) VALUES ('rg-1', 'rgc', 1, 0)`} {
		if _, err := rt.Exec(ctx, q); err != nil {
			t.Errorf("runtime role must be allowed %q: %v", q, err)
		}
	}
	// The audit role has no authority over the budget ledger.
	ac, err := connectPG(ctx, l.fx.conn(l.db, audit, "auditpw"+l.suffix))
	if err != nil {
		t.Fatal(err)
	}
	defer ac.Close(ctx)
	for _, q := range []string{`SELECT * FROM budget.reservation`, `UPDATE budget.tenant_window SET used = 0`} {
		_, err := ac.Exec(ctx, q)
		var pg interface{ SQLState() string }
		if err == nil || !errors.As(err, &pg) || pg.SQLState() != "42501" {
			t.Errorf("audit role must be denied %q, got %v", q, err)
		}
	}
	if l.int(`SELECT count(*) FROM auditx.records`) != 1 || l.text(`SELECT body FROM auditx.records WHERE id = 1`) != "sentinel" {
		t.Fatal("budget operations must never touch the audit table")
	}
}

func TestBudgetITOpenRefusesOwnerElevatedAndOverPrivilegedRoles(t *testing.T) {
	l := newLedger(t)
	su, cd, mem := "su_"+l.suffix, "cd_"+l.suffix, "mem_"+l.suffix
	l.exec(fmt.Sprintf(`CREATE ROLE %s LOGIN PASSWORD 'pw%s' SUPERUSER`, su, l.suffix))
	l.exec(fmt.Sprintf(`CREATE ROLE %s LOGIN PASSWORD 'pw%s' CREATEDB`, cd, l.suffix))
	l.exec(fmt.Sprintf(`CREATE ROLE %s LOGIN PASSWORD 'pw%s'`, mem, l.suffix))
	for _, r := range []string{cd, mem} {
		l.exec(fmt.Sprintf(`GRANT CONNECT ON DATABASE %s TO %s`, l.db, r))
		l.exec(fmt.Sprintf(`GRANT USAGE ON SCHEMA budget TO %s`, r))
	}
	l.exec(fmt.Sprintf(`GRANT %s TO %s`, l.owner, mem)) // member of the schema owner
	refused := map[string]Connection{
		"migration owner": l.ownerConn(),
		"superuser":       l.fx.conn(l.db, su, "pw"+l.suffix),
		"createdb":        l.fx.conn(l.db, cd, "pw"+l.suffix),
		"owner member":    l.fx.conn(l.db, mem, "pw"+l.suffix),
	}
	for name, c := range refused {
		ctx, cancel := ctxT()
		s, err := Open(ctx, Config{Connection: c})
		cancel()
		if err == nil {
			s.Close()
			t.Errorf("%s must be refused", name)
			continue
		}
		wantKind(t, err, KindInvalid)
	}
	// An otherwise correct runtime role granted DELETE is refused too; revoking restores service.
	l.exec(fmt.Sprintf(`GRANT DELETE ON budget.reservation TO %s`, l.runtime))
	ctx, cancel := ctxT()
	if s, err := Open(ctx, Config{Connection: l.runtimeConn()}); err == nil {
		s.Close()
		t.Error("a role that can DELETE ledger rows must be refused")
	} else {
		wantKind(t, err, KindInvalid)
	}
	cancel()
	l.exec(fmt.Sprintf(`REVOKE DELETE ON budget.reservation FROM %s`, l.runtime))
	l.open().Close()
}

func TestBudgetITFailedMigrationLeavesNothingAndRuntimeNeverMigrates(t *testing.T) {
	l := newLedgerUnmigrated(t)
	// No migration on runtime connect: opening an unmigrated database fails and creates nothing.
	ctx, cancel := ctxT()
	defer cancel()
	if _, err := Open(ctx, Config{Connection: l.runtimeConn()}); err == nil {
		t.Fatal("an unmigrated ledger must not be usable")
	} else {
		wantKind(t, err, KindUnavailable)
	}
	if l.int(`SELECT count(*) FROM pg_namespace WHERE nspname = 'budget'`) != 0 {
		t.Fatal("the runtime constructor must never create the schema")
	}
	// A migration that fails part-way leaves nothing behind (single transaction).
	l.exec(`CREATE SCHEMA budget`)
	if err := l.migrate(); err == nil {
		t.Fatal("the migration must fail when the schema already exists")
	} else {
		wantKind(t, err, KindUnavailable)
	}
	if l.int(`SELECT count(*) FROM pg_tables WHERE schemaname = 'budget'`) != 0 {
		t.Fatal("a failed migration must leave no tables")
	}
	l.exec(`DROP SCHEMA budget`)
	if err := l.migrate(); err != nil {
		t.Fatalf("migration after cleanup: %v", err)
	}
	if err := l.migrate(); err == nil {
		t.Fatal("a second migration must fail and change nothing")
	}
	if l.int(`SELECT count(*) FROM budget.schema_version`) != 1 || l.int(`SELECT version FROM budget.schema_version`) != SchemaVersion {
		t.Fatal("schema version record")
	}
}

func TestBudgetITMixedConcurrentWorkloadDoesNotDeadlockAndKeepsTheLedgerConsistent(t *testing.T) {
	l := newLedger(t)
	stores := []*Store{l.open(), l.open(), l.open(), l.open()}
	const agents = 6
	const rounds = 6
	var wg sync.WaitGroup
	var unexpected atomic.Int64
	var charged atomic.Int64
	for a := 0; a < agents; a++ {
		wg.Add(1)
		go func(a int) {
			defer wg.Done()
			s := stores[a%len(stores)]
			for i := 0; i < rounds; i++ {
				r := newRq(fmt.Sprintf("mix-%d-%d", a, i), fmt.Sprintf("agent-mix-%d", a))
				ctx, cancel := ctxT()
				res, err := s.Reserve(ctx, r.req())
				if err != nil {
					cancel()
					unexpected.Add(1)
					return
				}
				if _, err := s.MarkForwarding(ctx, res.ID, res.Epoch); err != nil {
					unexpected.Add(1)
				}
				if _, err := s.Renew(ctx, res.ID, res.Epoch); err != nil {
					unexpected.Add(1)
				}
				usage := int64(10 + a + i)
				if out, err := s.Settle(ctx, SettleRequest{ID: res.ID, Epoch: res.Epoch, Outcome: OutcomeUsage, Usage: usage}); err != nil || out.Charge != usage {
					unexpected.Add(1)
				} else {
					charged.Add(usage)
				}
				cancel()
			}
		}(a)
	}
	wg.Wait()
	if unexpected.Load() != 0 {
		t.Fatalf("unexpected failures: %d", unexpected.Load())
	}
	if got := l.int(`SELECT COALESCE(sum(used), 0) FROM budget.tenant_window`); got != charged.Load() {
		t.Fatalf("tenant used=%d, independently summed charges=%d", got, charged.Load())
	}
	if got := l.int(`SELECT COALESCE(sum(used), 0) FROM budget.agent_window`); got != charged.Load() {
		t.Fatalf("agent used=%d, want %d", got, charged.Load())
	}
	if l.int(`SELECT COALESCE(sum(reserved), 0) FROM budget.tenant_window`) != 0 || l.int(`SELECT count(*) FROM budget.agent_guard WHERE slot_reservation_id IS NOT NULL`) != 0 {
		t.Fatal("nothing may remain reserved or occupying a slot")
	}
}

// Compile-time use of pgx keeps the dependency visible to vet when tests are trimmed.
var _ = pgx.ErrNoRows
