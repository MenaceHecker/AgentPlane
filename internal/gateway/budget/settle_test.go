package budget

import (
	"context"
	"math"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

// recTx records Exec statements. Any other pgx.Tx method panics through the nil embedded interface, which
// proves applyTerminal uses nothing but the statements asserted here.
type recTx struct {
	pgx.Tx
	stmts []string
	args  [][]any
}

func (r *recTx) Exec(_ context.Context, sql string, args ...any) (pgconn.CommandTag, error) {
	r.stmts = append(r.stmts, strings.Join(strings.Fields(sql), " "))
	r.args = append(r.args, args)
	return pgconn.NewCommandTag("UPDATE 1"), nil
}

func (r *recTx) find(prefix string) (int, bool) {
	for i, s := range r.stmts {
		if strings.HasPrefix(s, prefix) {
			return i, true
		}
	}
	return 0, false
}

func termFixture(charge int64, release bool) terminal {
	day := time.Date(2026, 12, 21, 0, 0, 0, 0, time.UTC)
	return terminal{
		rr: resRow{ID: "r1", Tenant: "t1", Agent: "a1", Model: "m1", Day: day, Reserved: 100, Epoch: 1},
		tw: window{Used: 40, Reserved: 300}, aw: window{Used: 10, Reserved: 100},
		charge: charge, h: 100, outcome: "usage", epoch: 1, releaseSlot: release, basis: "completion", now: day,
	}
}

func TestBudgetApplyTerminalMovesReservedToUsedWithIndependentTotals(t *testing.T) {
	tx := &recTx{}
	res, err := applyTerminal(context.Background(), tx, termFixture(37, true))
	if err != nil || res.Charge != 37 || !res.SlotReleased || res.Quarantined {
		t.Fatalf("res=%+v err=%v", res, err)
	}
	i, ok := tx.find("UPDATE budget.tenant_window")
	if !ok || tx.args[i][2] != int64(77) || tx.args[i][3] != int64(200) { // used 40+37, reserved 300-100
		t.Fatalf("tenant window args: %v", tx.args[i])
	}
	i, ok = tx.find("UPDATE budget.agent_window")
	if !ok || tx.args[i][3] != int64(47) || tx.args[i][4] != int64(0) { // used 10+37, reserved 100-100
		t.Fatalf("agent window args: %v", tx.args[i])
	}
	if _, ok := tx.find("UPDATE budget.agent_guard SET slot_reservation_id = NULL"); !ok {
		t.Fatal("authoritative completion must release the slot")
	}
	if _, ok := tx.find("INSERT INTO budget.obligation"); !ok {
		t.Fatal("the completion obligation must be persisted with the transition")
	}
}

func TestBudgetApplyTerminalRetainsTheSlotForUnknownWork(t *testing.T) {
	tx := &recTx{}
	tf := termFixture(100, false)
	tf.outcome = "unknown"
	res, err := applyTerminal(context.Background(), tx, tf)
	if err != nil || res.SlotReleased || res.Charge != 100 {
		t.Fatalf("res=%+v err=%v", res, err)
	}
	if _, ok := tx.find("UPDATE budget.agent_guard SET slot_reservation_id = NULL"); ok {
		t.Fatal("unknown work must keep the possibly executing slot")
	}
}

func TestBudgetApplyTerminalQuarantinesAndPersistsViolationForUsageAboveH(t *testing.T) {
	tx := &recTx{}
	tf := termFixture(250, true)
	tf.usage, tf.checkUsage = 250, true
	res, err := applyTerminal(context.Background(), tx, tf)
	if err != nil || !res.Quarantined || res.Charge != 250 {
		t.Fatalf("res=%+v err=%v", res, err)
	}
	i, _ := tx.find("UPDATE budget.tenant_window")
	if tx.args[i][2] != int64(290) { // the FULL representable charge, not a cap at H
		t.Fatalf("usage above H must be charged in full: %v", tx.args[i])
	}
	if _, ok := tx.find("UPDATE budget.model_policy SET quarantined = true"); !ok {
		t.Fatal("model must be quarantined")
	}
	n := 0
	for _, s := range tx.stmts {
		if strings.HasPrefix(s, "INSERT INTO budget.obligation") {
			n++
		}
	}
	if n != 2 {
		t.Fatalf("completion and violation obligations expected, got %d", n)
	}
}

func TestBudgetApplyTerminalFreezesAndRetainsWhenTheChargeCannotBeRepresented(t *testing.T) {
	// Tenant-only, Agent-only and both-counter overflow must all freeze the Tenant AND the Agent, quarantine the
	// model, keep the held slot, leave every counter alone and persist exactly one debt record and obligation.
	for _, c := range []struct {
		name         string
		tenantUsed   int64
		agentUsed    int64
		wantUnapplie int64
	}{
		{"tenant only", math.MaxInt64 - 5, 10, 10},
		{"agent only", 40, math.MaxInt64 - 5, 10},
		{"both", math.MaxInt64 - 5, math.MaxInt64 - 5, 10},
	} {
		t.Run(c.name, func(t *testing.T) {
			tx := &recTx{}
			tf := termFixture(10, true)
			held := "r1"
			tf.chain.agent.Slot = &held
			tf.tw.Used, tf.aw.Used = c.tenantUsed, c.agentUsed
			tf.op = settleOp(OutcomeUsage, 1)
			_, err := applyTerminal(context.Background(), tx, tf)
			cte, ok := err.(*commitThenErr)
			if !ok || KindOf(cte.err) != KindUnavailable {
				t.Fatalf("want commit-then-unavailable, got %T %v", err, err)
			}
			for _, want := range []string{
				"UPDATE budget.tenant_guard SET frozen = true", "UPDATE budget.agent_guard SET frozen = true",
				"UPDATE budget.model_policy SET quarantined = true", "UPDATE budget.reservation SET state = 'unresolved'",
				"INSERT INTO budget.unresolved_charge", "INSERT INTO budget.obligation",
			} {
				if _, ok := tx.find(want); !ok {
					t.Fatalf("missing %q: %v", want, tx.stmts)
				}
			}
			i, _ := tx.find("INSERT INTO budget.unresolved_charge")
			if tx.args[i][5] != phaseTerminal || tx.args[i][6] != "settle:usage:1" || tx.args[i][10] != int64(10) || tx.args[i][11] != slotHeld {
				t.Fatalf("debt record args: %v", tx.args[i])
			}
			i, _ = tx.find("INSERT INTO budget.obligation")
			if tx.args[i][0] != "r1/unresolved/0" || tx.args[i][2] != "unresolved" || tx.args[i][3] != int64(0) {
				t.Fatalf("the stable unresolved obligation identity is wrong: %v", tx.args[i])
			}
			for _, forbidden := range []string{"UPDATE budget.tenant_window", "UPDATE budget.agent_window", "UPDATE budget.agent_guard SET slot_reservation_id", "DELETE"} {
				if _, ok := tx.find(forbidden); ok {
					t.Fatalf("an unrepresentable charge must not %s (no wrap, no clamp, no release)", forbidden)
				}
			}
		})
	}
}

func TestBudgetApplyTerminalFailsClosedWhenTheHeldSlotIsNotTheReservations(t *testing.T) {
	tx := &recTx{}
	tf := termFixture(10, true)
	other := "someone-else"
	tf.chain.agent.Slot = &other
	tf.tw.Used = math.MaxInt64 - 5
	if _, err := applyTerminal(context.Background(), tx, tf); KindOf(err) != KindUnavailable {
		t.Fatalf("want a plain unavailable error, got %v", err)
	}
	if len(tx.stmts) != 0 {
		t.Fatalf("an impossible slot state must write nothing: %v", tx.stmts)
	}
}

func TestBudgetApplyTerminalRefusesInconsistentReservedState(t *testing.T) {
	tx := &recTx{}
	tf := termFixture(0, true)
	tf.aw.Reserved = 50 // below the reservation's H: persisted state is wrong, never repaired by underflow
	if _, err := applyTerminal(context.Background(), tx, tf); KindOf(err) != KindUnavailable {
		t.Fatalf("want unavailable, got %v", err)
	}
	if len(tx.stmts) != 0 {
		t.Fatalf("no write may happen on inconsistent state: %v", tx.stmts)
	}
}

func TestBudgetOwnerOperationsRefuseInvalidInputBeforeTouchingStorage(t *testing.T) {
	s := &Store{}
	ctx := context.Background()
	if _, err := s.Renew(ctx, "", 1); KindOf(err) != KindInvalid {
		t.Errorf("renew: %v", err)
	}
	if _, err := s.MarkForwarding(ctx, "r1", 0); KindOf(err) != KindInvalid {
		t.Errorf("mark: %v", err)
	}
	if _, err := s.Settle(ctx, SettleRequest{ID: "r1", Epoch: 0, Outcome: OutcomeNoWork}); KindOf(err) != KindInvalid {
		t.Errorf("settle: %v", err)
	}
	if _, err := s.ReleaseSlot(ctx, "r1", ReleaseProof("because")); KindOf(err) != KindInvalid {
		t.Errorf("release: %v", err)
	}
	if _, err := s.Correct(ctx, "r1", "c 1", 1); KindOf(err) != KindInvalid {
		t.Errorf("correct id: %v", err)
	}
	if _, err := s.Correct(ctx, "r1", "c1", -1); KindOf(err) != KindInvalid {
		t.Errorf("correct usage: %v", err)
	}
	if _, err := s.Recover(ctx, 0); KindOf(err) != KindInvalid {
		t.Errorf("recover low: %v", err)
	}
	if _, err := s.Recover(ctx, 101); KindOf(err) != KindInvalid {
		t.Errorf("recover high: %v", err)
	}
	if err := s.AckObligation(ctx, "", "x"); KindOf(err) != KindInvalid {
		t.Errorf("ack: %v", err)
	}
	if _, err := s.PendingObligations(ctx, 0); KindOf(err) != KindInvalid {
		t.Errorf("pending: %v", err)
	}
}

func TestBudgetUnresolvedCorrectionOutcomeNeverSucceeds(t *testing.T) {
	debtC1 := debtRow{Phase: phaseCorrection, Operation: correctionOp("c1"), Input: 900}
	debtTerm := debtRow{Phase: phaseTerminal, Operation: settleOp(OutcomeUsage, 1), Input: 50}
	cases := []struct {
		name    string
		receipt bool
		prev    int64
		d       debtRow
		id      string
		usage   int64
		want    Kind
	}{
		{"earlier successful correction replayed with its original report", true, 60, debtC1, "c0", 60, KindUnavailable},
		{"earlier successful correction replayed with a changed report", true, 60, debtC1, "c0", 70, KindConflict},
		{"identical overflowing report retried", false, 0, debtC1, "c1", 900, KindUnavailable},
		{"overflowing identity with a changed report", false, 0, debtC1, "c1", 901, KindConflict},
		{"a new identity never resolves the debt", false, 0, debtC1, "c2", 5, KindUnavailable},
		{"terminal-phase debt, replayed earlier correction", true, 60, debtTerm, "c0", 60, KindUnavailable},
		{"terminal-phase debt, new identity", false, 0, debtTerm, "c9", 60, KindUnavailable},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := KindOf(unresolvedCorrectionOutcome(c.receipt, c.prev, c.d, c.id, c.usage)); got != c.want {
				t.Fatalf("kind=%v want %v", got, c.want)
			}
		})
	}
}
