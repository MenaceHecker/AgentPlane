package budget

import (
	"context"
	"errors"

	"github.com/jackc/pgx/v5"
)

// Reserve atomically reserves R=H in the Tenant and Agent daily windows and takes the Agent's single
// execution slot. All effects commit together or not at all. The same id with identical input returns
// the existing reservation (also after an ambiguous COMMIT); the same id with different input conflicts.
//
// Precedence after input/storage errors: quarantine/freeze, Tenant cap, Agent cap, occupied slot.
func (s *Store) Reserve(ctx context.Context, req ReserveRequest) (*Reservation, error) {
	if err := req.Validate(); err != nil {
		return nil, err
	}
	var out *Reservation
	err := s.inTx(ctx, "reserve", func(ctx context.Context, tx pgx.Tx) error {
		out = nil
		p, m := req.Principal, req.Model
		model, err := ensureModel(ctx, tx, m, false)
		if err != nil {
			return err
		}
		tenant, err := ensureTenant(ctx, tx, p.TenantUID, p.TenantGeneration, p.TenantCap)
		if err != nil {
			return err
		}
		agent, err := ensureAgent(ctx, tx, p.TenantUID, p.AgentUID, p.AgentGeneration, p.AgentCap)
		if err != nil {
			return err
		}
		if s.h.afterLocks != nil {
			s.h.afterLocks("reserve")
		}
		// Idempotency: an existing id returns its outcome before any configuration or cap decision.
		if existing, err := scanRes(tx.QueryRow(ctx, `SELECT `+resCols+` FROM budget.reservation WHERE id = $1 FOR UPDATE`, req.ID)); err == nil {
			if existing.InputHash != requestHash(req) {
				return newErr(KindConflict, "reservation id was used with different input")
			}
			out = toReservation(existing, true)
			return nil
		} else if !isNoRows(err) {
			return err
		}

		// Cap snapshots: lower generations never replace newer caps; equal-generation conflicts reject.
		cfgChanged := false
		switch reconcileConfig(tenant.Generation, tenant.Cap, p.TenantGeneration, p.TenantCap) {
		case configStale:
			return newErr(KindStaleConfig, "stale or conflicting tenant cap snapshot")
		case configUpdate:
			if _, err := tx.Exec(ctx, `UPDATE budget.tenant_guard SET generation = $2, cap = $3 WHERE tenant_uid = $1`,
				p.TenantUID, p.TenantGeneration, p.TenantCap); err != nil {
				return err
			}
			tenant.Generation, tenant.Cap, cfgChanged = p.TenantGeneration, p.TenantCap, true
		}
		switch reconcileConfig(agent.Generation, agent.Cap, p.AgentGeneration, p.AgentCap) {
		case configStale:
			if cfgChanged {
				return &commitThenErr{newErr(KindStaleConfig, "stale or conflicting agent cap snapshot")}
			}
			return newErr(KindStaleConfig, "stale or conflicting agent cap snapshot")
		case configUpdate:
			if _, err := tx.Exec(ctx, `UPDATE budget.agent_guard SET generation = $3, cap = $4 WHERE tenant_uid = $1 AND agent_uid = $2`,
				p.TenantUID, p.AgentUID, p.AgentGeneration, p.AgentCap); err != nil {
				return err
			}
			agent.Generation, agent.Cap, cfgChanged = p.AgentGeneration, p.AgentCap, true
		}
		refuse := func(e error) error {
			if cfgChanged {
				return &commitThenErr{e}
			}
			return e
		}
		if model.Quarantined {
			return refuse(newErr(KindQuarantined, "model policy is quarantined"))
		}
		if tenant.Frozen || agent.Frozen {
			sc := ScopeAgent
			if tenant.Frozen {
				sc = ScopeTenant
			}
			e := newErr(KindFrozen, "scope is frozen after an unrepresentable charge")
			e.Scope = sc
			return refuse(e)
		}

		// One decision clock, read after the guard locks and before the dated window rows.
		now, err := s.now(ctx, tx)
		if err != nil {
			return err
		}
		day, reset := dayOf(now)
		tw, err := lockTenantWindow(ctx, tx, p.TenantUID, day)
		if err != nil {
			return err
		}
		aw, err := lockAgentWindow(ctx, tx, p.TenantUID, p.AgentUID, day)
		if err != nil {
			return err
		}
		if !fits(tenant.Cap, tw.Used, tw.Reserved, m.H) {
			e := newErr(KindExhausted, "tenant daily budget exhausted")
			e.Scope, e.ResetAt = ScopeTenant, reset
			return refuse(e)
		}
		if !fits(agent.Cap, aw.Used, aw.Reserved, m.H) {
			e := newErr(KindExhausted, "agent daily budget exhausted")
			e.Scope, e.ResetAt = ScopeAgent, reset
			return refuse(e)
		}
		if agent.Slot != nil {
			return refuse(newErr(KindSlotOccupied, "agent already has a possibly executing request"))
		}
		tw.Reserved += m.H // cannot overflow: fits() proved used+reserved+H <= cap
		aw.Reserved += m.H
		if err := setTenantWindow(ctx, tx, p.TenantUID, day, tw); err != nil {
			return err
		}
		if err := setAgentWindow(ctx, tx, p.TenantUID, p.AgentUID, day, aw); err != nil {
			return err
		}
		lease := now.Add(s.leaseDuration())
		if _, err := tx.Exec(ctx,
			`INSERT INTO budget.reservation (id, tenant_uid, agent_uid, model_id, day, reserved, input_hash, state, epoch, lease_expires, created_at)
			 VALUES ($1, $2, $3, $4, $5, $6, $7, 'reserved', 1, $8, $9)`,
			req.ID, p.TenantUID, p.AgentUID, m.ID, day, m.H, requestHash(req), lease, now); err != nil {
			return err
		}
		tag, err := tx.Exec(ctx,
			`UPDATE budget.agent_guard SET slot_reservation_id = $3 WHERE tenant_uid = $1 AND agent_uid = $2 AND slot_reservation_id IS NULL`,
			p.TenantUID, p.AgentUID, req.ID)
		if err != nil {
			return err
		}
		if tag.RowsAffected() != 1 {
			return newErr(KindUnavailable, "execution slot state is inconsistent")
		}
		out = &Reservation{ID: req.ID, Epoch: 1, Day: day, LeaseExpires: lease, Reserved: m.H, State: StateReserved}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

func isNoRows(err error) bool { return errors.Is(err, pgx.ErrNoRows) }
