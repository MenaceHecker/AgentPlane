package budget

import (
	"context"
	"time"

	"github.com/jackc/pgx/v5"
)

func insertObligation(ctx context.Context, tx pgx.Tx, resID, kind string, seq int64, content string) error {
	_, err := tx.Exec(ctx,
		`INSERT INTO budget.obligation (key, reservation_id, kind, seq, content) VALUES ($1, $2, $3, $4, $5) ON CONFLICT (key) DO NOTHING`,
		obligationKey(resID, kind, seq), resID, kind, seq, content)
	return err
}

// debtRow is the stored first unresolved record of a reservation.
type debtRow struct {
	Phase, Operation string
	Input            int64
}

func loadDebt(ctx context.Context, tx pgx.Tx, id string) (debtRow, error) {
	var d debtRow
	err := tx.QueryRow(ctx, `SELECT phase, operation_id, input_usage FROM budget.unresolved_charge WHERE reservation_id = $1`, id).
		Scan(&d.Phase, &d.Operation, &d.Input)
	if isNoRows(err) {
		return debtRow{}, newErr(KindUnavailable, "unresolved reservation has no durable debt record")
	}
	return d, err
}

// unresolvedDebt describes one charge that cannot be represented.
type unresolvedDebt struct {
	rr                                  resRow
	phase, op                           string
	input, previous, authoritative, due int64
	slot                                string
	now                                 time.Time
}

// recordUnresolved is the single place an unrepresentable charge becomes durable state. In the caller's
// transaction (existing lock order: model, Tenant guard, Agent guard, windows, reservation) it freezes the
// Tenant AND the affected Agent, quarantines the implicated model, marks the reservation unresolved, stores
// one immutable debt record and one stable pending 'unresolved' obligation. It never touches counters or the
// Agent's execution slot, so a released slot that now belongs to another request keeps its owner.
func recordUnresolved(ctx context.Context, tx pgx.Tx, d unresolvedDebt) error {
	rr := d.rr
	if _, err := tx.Exec(ctx, `UPDATE budget.tenant_guard SET frozen = true WHERE tenant_uid = $1`, rr.Tenant); err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, `UPDATE budget.agent_guard SET frozen = true WHERE tenant_uid = $1 AND agent_uid = $2`, rr.Tenant, rr.Agent); err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, `UPDATE budget.model_policy SET quarantined = true WHERE model_id = $1`, rr.Model); err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, `UPDATE budget.reservation SET state = 'unresolved' WHERE id = $1`, rr.ID); err != nil {
		return err
	}
	if _, err := tx.Exec(ctx,
		`INSERT INTO budget.unresolved_charge (reservation_id, tenant_uid, agent_uid, model_id, day, phase, operation_id, input_usage,
		        previous_charge, authoritative_charge, unapplied_amount, slot_disposition, created_at)
		 VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13) ON CONFLICT (reservation_id) DO NOTHING`,
		rr.ID, rr.Tenant, rr.Agent, rr.Model, rr.Day, d.phase, d.op, d.input, d.previous, d.authoritative, d.due, d.slot, d.now); err != nil {
		return err
	}
	return insertObligation(ctx, tx, rr.ID, "unresolved", 0,
		unresolvedContent(rr.ID, rr.Tenant, rr.Agent, rr.Model, rr.Day, d.phase, d.op, d.previous, d.authoritative, d.due, d.slot))
}

// activeOwner loads the chain and reservation for an owner operation (renew/mark) and fences stale or
// expired owners. The model row is taken shared (these paths never mutate it).
func (s *Store) activeOwner(ctx context.Context, tx pgx.Tx, op, id string, epoch int64) (resRow, time.Time, error) {
	r0, err := readRef(ctx, tx, id)
	if err != nil {
		return resRow{}, time.Time{}, err
	}
	if _, err := lockChainFor(ctx, tx, r0, false); err != nil {
		return resRow{}, time.Time{}, err
	}
	if s.h.afterLocks != nil {
		s.h.afterLocks(op)
	}
	rr, err := lockRes(ctx, tx, id)
	if err != nil {
		return resRow{}, time.Time{}, err
	}
	now, err := s.now(ctx, tx)
	if err != nil {
		return resRow{}, time.Time{}, err
	}
	switch {
	case rr.State != StateReserved:
		return resRow{}, time.Time{}, newErr(KindRefused, "reservation is not active")
	case rr.Epoch != epoch:
		return resRow{}, time.Time{}, newErr(KindFenced, "stale reservation epoch")
	case !now.Before(rr.LeaseExpires):
		return resRow{}, time.Time{}, newErr(KindFenced, "reservation lease expired")
	}
	return rr, now, nil
}

// Renew extends the lease of the current owner. A stale epoch or an expired lease cannot renew.
func (s *Store) Renew(ctx context.Context, id string, epoch int64) (time.Time, error) {
	if err := validateOpID(id); err != nil || epoch <= 0 {
		return time.Time{}, newErr(KindInvalid, "invalid renewal request")
	}
	var lease time.Time
	err := s.inTx(ctx, "renew", func(ctx context.Context, tx pgx.Tx) error {
		_, now, err := s.activeOwner(ctx, tx, "renew", id, epoch)
		if err != nil {
			return err
		}
		lease = now.Add(s.leaseDuration())
		_, err = tx.Exec(ctx, `UPDATE budget.reservation SET lease_expires = $2 WHERE id = $1`, id, lease)
		return err
	})
	return lease, err
}

// MarkForwarding durably records, before any backend byte, that the work may have been dispatched.
// Repeating it returns AlreadyMarked, which is information, never permission to dispatch twice.
func (s *Store) MarkForwarding(ctx context.Context, id string, epoch int64) (MarkResult, error) {
	if err := validateOpID(id); err != nil || epoch <= 0 {
		return MarkResult{}, newErr(KindInvalid, "invalid marker request")
	}
	var res MarkResult
	err := s.inTx(ctx, "mark", func(ctx context.Context, tx pgx.Tx) error {
		res = MarkResult{}
		rr, now, err := s.activeOwner(ctx, tx, "mark", id, epoch)
		if err != nil {
			return err
		}
		if rr.Marked {
			res.AlreadyMarked = true
			return nil
		}
		_, err = tx.Exec(ctx, `UPDATE budget.reservation SET forward_marked = true, forward_marked_at = $2 WHERE id = $1`, id, now)
		return err
	})
	if err != nil {
		return MarkResult{}, err
	}
	return res, nil
}

// terminal carries one terminal transition to applyTerminal.
type terminal struct {
	rr          resRow
	chain       lockedChain
	tw, aw      window
	charge      int64
	outcome     string
	epoch       int64
	releaseSlot bool
	basis       string
	usage       int64  // authoritative usage, for the quarantine check (OutcomeUsage only)
	op          string // stable operation identity, stored if the charge turns out to be unrepresentable
	h           int64  // the locked model policy's hard bound; unknown work is charged H, never a smaller R
	checkUsage  bool
	now         time.Time
}

// applyTerminal performs the single terminal transition. If the charge cannot be represented in either
// scope (even only the Agent's), it freezes the Tenant and the Agent, quarantines the model, retains the
// reservation and its held slot as unresolved with a durable debt record and obligation, and returns a
// commitThenErr (unavailable). Counters are left exactly as they were.
func applyTerminal(ctx context.Context, tx pgx.Tx, t terminal) (SettleResult, error) {
	rr := t.rr
	if t.tw.Reserved < rr.Reserved || t.aw.Reserved < rr.Reserved {
		return SettleResult{}, newErr(KindUnavailable, "ledger state is inconsistent")
	}
	nuT, nrT, okT := scopeAfter(t.tw.Used, t.tw.Reserved, rr.Reserved, t.charge)
	nuA, nrA, okA := scopeAfter(t.aw.Used, t.aw.Reserved, rr.Reserved, t.charge)
	if !okT || !okA {
		slot, ok := slotDisposition(false, t.chain.agent.Slot, rr.ID)
		if !ok {
			return SettleResult{}, newErr(KindUnavailable, "execution slot state is inconsistent")
		}
		if err := recordUnresolved(ctx, tx, unresolvedDebt{rr: rr, phase: phaseTerminal, op: t.op, input: t.usage, previous: 0,
			authoritative: t.charge, due: t.charge, slot: slot, now: t.now}); err != nil {
			return SettleResult{}, err
		}
		return SettleResult{}, &commitThenErr{unavailable("charge is not representable; tenant frozen and reservation unresolved", nil)}
	}
	if err := setTenantWindow(ctx, tx, rr.Tenant, rr.Day, window{Used: nuT, Reserved: nrT}); err != nil {
		return SettleResult{}, err
	}
	if err := setAgentWindow(ctx, tx, rr.Tenant, rr.Agent, rr.Day, window{Used: nuA, Reserved: nrA}); err != nil {
		return SettleResult{}, err
	}
	basis := any(nil)
	if t.releaseSlot {
		basis = t.basis
		tag, err := tx.Exec(ctx,
			`UPDATE budget.agent_guard SET slot_reservation_id = NULL WHERE tenant_uid = $1 AND agent_uid = $2 AND slot_reservation_id = $3`,
			rr.Tenant, rr.Agent, rr.ID)
		if err != nil {
			return SettleResult{}, err
		}
		if tag.RowsAffected() != 1 {
			return SettleResult{}, newErr(KindUnavailable, "execution slot state is inconsistent")
		}
	}
	if _, err := tx.Exec(ctx,
		`UPDATE budget.reservation SET state = 'settled', outcome = $2, charge = $3, settle_charge = $3, epoch = $4, settle_epoch = $4,
		        settled_at = $5, slot_released = $6, release_basis = $7 WHERE id = $1`,
		rr.ID, t.outcome, t.charge, t.epoch, t.now, t.releaseSlot, basis); err != nil {
		return SettleResult{}, err
	}
	if err := insertObligation(ctx, tx, rr.ID, "completion", 0,
		completionContent(rr.ID, rr.Tenant, rr.Agent, rr.Model, rr.Day, t.outcome, t.charge, t.epoch)); err != nil {
		return SettleResult{}, err
	}
	res := SettleResult{Charge: t.charge, SlotReleased: t.releaseSlot}
	if t.checkUsage && t.usage > t.h {
		if _, err := tx.Exec(ctx, `UPDATE budget.model_policy SET quarantined = true WHERE model_id = $1`, rr.Model); err != nil {
			return SettleResult{}, err
		}
		if err := insertObligation(ctx, tx, rr.ID, "violation", 0,
			violationContent(rr.ID, rr.Model, "usage_exceeds_h", "model", t.usage, t.h)); err != nil {
			return SettleResult{}, err
		}
		res.Quarantined = true
	}
	return res, nil
}

// loadTerminalContext locks everything a terminal transition needs in the fixed order.
func (s *Store) loadTerminalContext(ctx context.Context, tx pgx.Tx, op, id string) (resRow, lockedChain, window, window, time.Time, error) {
	r0, err := readRef(ctx, tx, id)
	if err != nil {
		return resRow{}, lockedChain{}, window{}, window{}, time.Time{}, err
	}
	c, err := lockChainFor(ctx, tx, r0, true) // exclusive model lock up front; never upgraded later
	if err != nil {
		return resRow{}, lockedChain{}, window{}, window{}, time.Time{}, err
	}
	if s.h.afterLocks != nil {
		s.h.afterLocks(op)
	}
	tw, err := lockTenantWindow(ctx, tx, r0.Tenant, r0.Day)
	if err != nil {
		return resRow{}, lockedChain{}, window{}, window{}, time.Time{}, err
	}
	aw, err := lockAgentWindow(ctx, tx, r0.Tenant, r0.Agent, r0.Day)
	if err != nil {
		return resRow{}, lockedChain{}, window{}, window{}, time.Time{}, err
	}
	rr, err := lockRes(ctx, tx, id)
	if err != nil {
		return resRow{}, lockedChain{}, window{}, window{}, time.Time{}, err
	}
	now, err := s.now(ctx, tx)
	return rr, c, tw, aw, now, err
}

// Settle performs the single terminal transition of the current, unexpired owner: authoritative usage,
// zero only for proved no work, or H for unknown work after a possible-forward marker. Authoritative
// usage and proved no work also release the Agent's slot; unknown work retains it. A retry that repeats
// the recorded transition returns it; a stale or expired owner is fenced.
func (s *Store) Settle(ctx context.Context, req SettleRequest) (SettleResult, error) {
	if err := validateOpID(req.ID); err != nil || req.Epoch <= 0 {
		return SettleResult{}, newErr(KindInvalid, "invalid settlement request")
	}
	var res SettleResult
	err := s.inTx(ctx, "settle", func(ctx context.Context, tx pgx.Tx) error {
		res = SettleResult{}
		rr, c, tw, aw, now, err := s.loadTerminalContext(ctx, tx, "settle", req.ID)
		if err != nil {
			return err
		}
		switch rr.State {
		case StateUnresolved:
			return unresolvedSettleRetry(ctx, tx, rr, c, req)
		case StateSettled:
			if rr.SettleEpoch == nil || *rr.SettleEpoch != req.Epoch {
				return newErr(KindFenced, "stale reservation epoch")
			}
			want, err := chargeFor(req.Outcome, c.model.H, req.Usage, rr.Marked)
			if err != nil || rr.Outcome == nil || *rr.Outcome != string(req.Outcome) || rr.SettleCharge == nil || *rr.SettleCharge != want {
				return newErr(KindConflict, "reservation was settled with a different outcome")
			}
			res = SettleResult{Charge: *rr.Charge, AlreadySettled: true, SlotReleased: rr.SlotReleased}
			return nil
		}
		if rr.Epoch != req.Epoch {
			return newErr(KindFenced, "stale reservation epoch")
		}
		if !now.Before(rr.LeaseExpires) {
			return newErr(KindFenced, "reservation lease expired; recovery owns settlement")
		}
		charge, err := chargeFor(req.Outcome, c.model.H, req.Usage, rr.Marked)
		if err != nil {
			return err
		}
		release := req.Outcome == OutcomeUsage || req.Outcome == OutcomeNoWork
		basis := "completion"
		if req.Outcome == OutcomeNoWork {
			basis = "no_work"
		}
		res, err = applyTerminal(ctx, tx, terminal{rr: rr, chain: c, tw: tw, aw: aw, charge: charge, outcome: string(req.Outcome),
			epoch: rr.Epoch, releaseSlot: release, basis: basis, h: c.model.H, usage: req.Usage, checkUsage: req.Outcome == OutcomeUsage,
			op: settleOp(req.Outcome, rr.Epoch), now: now})
		return err
	})
	if err != nil {
		return SettleResult{}, err
	}
	return res, nil
}

// ReleaseSlot releases an uncertain execution slot exactly once, only with positive completion/abort proof
// or after a separately validated execution horizon measured from the possible-forward marker. Without a
// validated horizon, elapsed time never releases a possibly executing slot.
func (s *Store) ReleaseSlot(ctx context.Context, id string, proof ReleaseProof) (ReleaseResult, error) {
	if err := validateOpID(id); err != nil {
		return ReleaseResult{}, err
	}
	if proof != ProofCompleted && proof != ProofAborted && proof != ProofHorizon {
		return ReleaseResult{}, newErr(KindInvalid, "unknown release proof")
	}
	var res ReleaseResult
	err := s.inTx(ctx, "release", func(ctx context.Context, tx pgx.Tx) error {
		res = ReleaseResult{}
		r0, err := readRef(ctx, tx, id)
		if err != nil {
			return err
		}
		c, err := lockChainFor(ctx, tx, r0, false)
		if err != nil {
			return err
		}
		rr, err := lockRes(ctx, tx, id)
		if err != nil {
			return err
		}
		// A recorded release is read first: it is a historical fact even while the accounting is unresolved, and
		// reporting it never touches the guard (which may now belong to another request).
		if rr.SlotReleased && (rr.State == StateSettled || rr.State == StateUnresolved) {
			res.AlreadyReleased = true
			return nil
		}
		if rr.State == StateUnresolved {
			return newErr(KindUnavailable, "reservation is unresolved; its held slot waits for operator resolution")
		}
		if rr.State != StateSettled {
			return newErr(KindRefused, "reservation must be settled before its slot is released")
		}
		if proof == ProofHorizon {
			now, err := s.now(ctx, tx)
			if err != nil {
				return err
			}
			var markedAt time.Time
			if rr.MarkedAt != nil {
				markedAt = *rr.MarkedAt
			}
			if !slotReleasableByHorizon(rr.Marked, markedAt, now, c.model.Horizon) {
				return newErr(KindRefused, "no validated execution horizon has elapsed")
			}
		}
		tag, err := tx.Exec(ctx,
			`UPDATE budget.agent_guard SET slot_reservation_id = NULL WHERE tenant_uid = $1 AND agent_uid = $2 AND slot_reservation_id = $3`,
			rr.Tenant, rr.Agent, rr.ID)
		if err != nil {
			return err
		}
		if tag.RowsAffected() != 1 {
			return newErr(KindUnavailable, "execution slot state is inconsistent")
		}
		_, err = tx.Exec(ctx, `UPDATE budget.reservation SET slot_released = true, release_basis = $2 WHERE id = $1`, id, string(proof))
		return err
	})
	if err != nil {
		return ReleaseResult{}, err
	}
	return res, nil
}

// Correct applies a late authoritative usage report to a terminal reservation. Only the excess above the
// recorded charge is added, once per stable correction id; a lower or repeated report never refunds.
func (s *Store) Correct(ctx context.Context, id, correctionID string, usage int64) (CorrectResult, error) {
	if err := validateOpID(id); err != nil {
		return CorrectResult{}, err
	}
	if err := validateOpID(correctionID); err != nil || usage < 0 {
		return CorrectResult{}, newErr(KindInvalid, "invalid correction")
	}
	var res CorrectResult
	err := s.inTx(ctx, "correct", func(ctx context.Context, tx pgx.Tx) error {
		res = CorrectResult{}
		rr, c, tw, aw, now, err := s.loadTerminalContext(ctx, tx, "correct", id)
		if err != nil {
			return err
		}
		if rr.State != StateSettled && rr.State != StateUnresolved {
			return newErr(KindRefused, "only a settled reservation can be corrected")
		}
		var prevUsage, prevExcess int64
		haveReceipt := false
		switch err := tx.QueryRow(ctx, `SELECT usage, excess FROM budget.correction WHERE reservation_id = $1 AND correction_id = $2`,
			id, correctionID).Scan(&prevUsage, &prevExcess); {
		case err == nil:
			haveReceipt = true
		case !isNoRows(err):
			return err
		}
		if rr.State == StateUnresolved {
			// Unresolved accounting is never answered with success, even for a correction that succeeded earlier: the
			// historical receipt and counters are preserved (nothing is written) and the outcome is unavailable, or a
			// conflict when the same identity carries a different report.
			d, err := loadDebt(ctx, tx, id)
			if err != nil {
				return err
			}
			return unresolvedCorrectionOutcome(haveReceipt, prevUsage, d, correctionID, usage)
		}
		if haveReceipt {
			if prevUsage != usage {
				return newErr(KindConflict, "correction id was used with a different report")
			}
			var charge int64
			if rr.Charge != nil {
				charge = *rr.Charge
			}
			res = CorrectResult{Excess: prevExcess, Charge: charge, Duplicate: true}
			return nil
		}
		recorded := *rr.Charge
		excess := correctionExcess(recorded, usage)
		if excess == 0 {
			if _, err := tx.Exec(ctx, `INSERT INTO budget.correction (reservation_id, correction_id, usage, excess) VALUES ($1, $2, $3, 0)`,
				id, correctionID, usage); err != nil {
				return err
			}
			res = CorrectResult{Charge: recorded}
			return nil
		}
		nuT, okT := checkedAdd(tw.Used, excess)
		nuA, okA := checkedAdd(aw.Used, excess)
		seq := rr.CorrectionSeq + 1
		if !okT || !okA {
			slot, ok := slotDisposition(rr.SlotReleased, c.agent.Slot, rr.ID)
			if !ok {
				return newErr(KindUnavailable, "execution slot state is inconsistent")
			}
			if err := recordUnresolved(ctx, tx, unresolvedDebt{rr: rr, phase: phaseCorrection, op: correctionOp(correctionID), input: usage,
				previous: recorded, authoritative: usage, due: excess, slot: slot, now: now}); err != nil {
				return err
			}
			return &commitThenErr{unavailable("correction is not representable; tenant frozen and reservation unresolved", nil)}
		}
		if err := setTenantWindow(ctx, tx, rr.Tenant, rr.Day, window{Used: nuT, Reserved: tw.Reserved}); err != nil {
			return err
		}
		if err := setAgentWindow(ctx, tx, rr.Tenant, rr.Agent, rr.Day, window{Used: nuA, Reserved: aw.Reserved}); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `UPDATE budget.reservation SET charge = $2, correction_seq = $3 WHERE id = $1`, id, usage, seq); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `INSERT INTO budget.correction (reservation_id, correction_id, usage, excess) VALUES ($1, $2, $3, $4)`,
			id, correctionID, usage, excess); err != nil {
			return err
		}
		if err := insertObligation(ctx, tx, id, "correction", seq,
			correctionContent(id, rr.Tenant, rr.Agent, rr.Model, rr.Day, seq, excess, usage)); err != nil {
			return err
		}
		if usage > c.model.H {
			if _, err := tx.Exec(ctx, `UPDATE budget.model_policy SET quarantined = true WHERE model_id = $1`, rr.Model); err != nil {
				return err
			}
			if err := insertObligation(ctx, tx, id, "violation", seq,
				violationContent(id, rr.Model, "usage_exceeds_h", "model", usage, c.model.H)); err != nil {
				return err
			}
		}
		res = CorrectResult{Excess: excess, Charge: usage}
		return nil
	})
	if err != nil {
		return CorrectResult{}, err
	}
	return res, nil
}

// Recover is an explicit, bounded pass (limit 1..100) over reservations whose lease expired. For each it
// re-checks under the full lock order, bumps the epoch (fencing the old owner) and settles: proved no work
// with zero charge and slot release when nothing was possibly forwarded; H charged and the slot RETAINED
// when it was. It is not started automatically.
func (s *Store) Recover(ctx context.Context, limit int) (RecoverReport, error) {
	if limit < 1 || limit > 100 {
		return RecoverReport{}, newErr(KindInvalid, "recovery limit must be between 1 and 100")
	}
	var ids []string
	err := s.inTx(ctx, "recover-scan", func(ctx context.Context, tx pgx.Tx) error {
		ids = nil
		now, err := s.now(ctx, tx)
		if err != nil {
			return err
		}
		rows, err := tx.Query(ctx,
			`SELECT id FROM budget.reservation WHERE state = 'reserved' AND lease_expires <= $1 ORDER BY lease_expires, id LIMIT $2`, now, limit)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var id string
			if err := rows.Scan(&id); err != nil {
				return err
			}
			ids = append(ids, id)
		}
		return rows.Err()
	})
	if err != nil {
		return RecoverReport{}, err
	}
	rep := RecoverReport{Examined: len(ids)}
	for _, id := range ids {
		var recovered, retained bool
		err := s.inTx(ctx, "recover", func(ctx context.Context, tx pgx.Tx) error {
			recovered, retained = false, false
			rr, c, tw, aw, now, err := s.loadTerminalContext(ctx, tx, "recover", id)
			if err != nil {
				return err
			}
			if rr.State != StateReserved || now.Before(rr.LeaseExpires) {
				return nil // renewed or settled since the scan
			}
			t := terminal{rr: rr, chain: c, tw: tw, aw: aw, epoch: rr.Epoch + 1, h: c.model.H, now: now, op: recoverOp(rr.Epoch + 1)}
			if rr.Marked {
				t.charge, t.outcome, t.releaseSlot = c.model.H, "recovered_unknown", false
				retained = true
			} else {
				t.charge, t.outcome, t.releaseSlot, t.basis = 0, "recovered_no_work", true, "no_work"
			}
			if _, err := applyTerminal(ctx, tx, t); err != nil {
				retained = false
				return err
			}
			recovered = true
			return nil
		})
		if err != nil {
			return rep, err
		}
		if recovered {
			rep.Recovered++
		}
		if retained {
			rep.SlotsRetained++
		}
	}
	return rep, nil
}

// PendingObligations lists unacknowledged accounting obligations in key order.
func (s *Store) PendingObligations(ctx context.Context, limit int) ([]Obligation, error) {
	if limit < 1 || limit > 1000 {
		return nil, newErr(KindInvalid, "limit must be between 1 and 1000")
	}
	var out []Obligation
	err := s.inTx(ctx, "pending", func(ctx context.Context, tx pgx.Tx) error {
		out = nil
		rows, err := tx.Query(ctx,
			`SELECT key, reservation_id, kind, seq, content FROM budget.obligation WHERE state = 'pending' ORDER BY key LIMIT $1`, limit)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var o Obligation
			if err := rows.Scan(&o.Key, &o.ReservationID, &o.Kind, &o.Seq, &o.Content); err != nil {
				return err
			}
			out = append(out, o)
		}
		return rows.Err()
	})
	return out, err
}

// AckObligation acknowledges an obligation only when the supplied content matches what was persisted.
func (s *Store) AckObligation(ctx context.Context, key, content string) error {
	if key == "" || content == "" {
		return newErr(KindInvalid, "key and content are required")
	}
	return s.inTx(ctx, "ack", func(ctx context.Context, tx pgx.Tx) error {
		var stored, state string
		var acked *string
		err := tx.QueryRow(ctx, `SELECT content, state, acknowledged_content FROM budget.obligation WHERE key = $1 FOR UPDATE`, key).
			Scan(&stored, &state, &acked)
		if isNoRows(err) {
			return newErr(KindNotFound, "obligation not found")
		}
		if err != nil {
			return err
		}
		if stored != content {
			return newErr(KindConflict, "acknowledgement content does not match the obligation")
		}
		if state == "acknowledged" {
			return nil
		}
		_, err = tx.Exec(ctx, `UPDATE budget.obligation SET state = 'acknowledged', acknowledged_content = $2 WHERE key = $1`, key, content)
		return err
	})
}

// unresolvedSettleRetry answers a Settle on an unresolved reservation. It never settles, refunds or reopens:
// an identical retry of the failed operation is the same unavailable outcome (no new record or event) and
// anything else conflicts or is fenced.
// unresolvedCorrectionOutcome is the answer to any correction on an unresolved reservation. A changed report under a
// correction identity that already has a receipt or is the recorded debt operation conflicts; everything else,
// including a replay of an earlier successful correction, is unavailable.
func unresolvedCorrectionOutcome(haveReceipt bool, receiptUsage int64, d debtRow, correctionID string, usage int64) error {
	if haveReceipt && receiptUsage != usage {
		return newErr(KindConflict, "correction id was used with a different report")
	}
	if d.Phase == phaseCorrection && d.Operation == correctionOp(correctionID) && d.Input != usage {
		return newErr(KindConflict, "correction id was used with a different report")
	}
	return newErr(KindUnavailable, "reservation is unresolved; no further report resolves it implicitly")
}

func unresolvedSettleRetry(ctx context.Context, tx pgx.Tx, rr resRow, c lockedChain, req SettleRequest) error {
	d, err := loadDebt(ctx, tx, rr.ID)
	if err != nil {
		return err
	}
	if d.Phase == phaseTerminal {
		if d.Operation != settleOp(req.Outcome, req.Epoch) || d.Input != req.Usage {
			return newErr(KindConflict, "reservation is unresolved by a different operation")
		}
		return newErr(KindUnavailable, "reservation is unresolved")
	}
	// A late correction made an earlier successful settlement unresolved: its recorded receipt is not rerun.
	if rr.SettleEpoch == nil || *rr.SettleEpoch != req.Epoch {
		return newErr(KindFenced, "stale reservation epoch")
	}
	want, err := chargeFor(req.Outcome, c.model.H, req.Usage, rr.Marked)
	if err != nil || rr.Outcome == nil || *rr.Outcome != string(req.Outcome) || rr.SettleCharge == nil || *rr.SettleCharge != want {
		return newErr(KindConflict, "reservation was settled with a different outcome")
	}
	return newErr(KindUnavailable, "reservation is unresolved")
}
