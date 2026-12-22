package budget

import (
	"context"
	"errors"
	"time"

	"github.com/jackc/pgx/v5"
)

// Lock order, everywhere: model policy/quarantine row, Tenant guard, Agent execution guard, window rows,
// reservation, then obligation/correction rows. No operation locks a second Tenant or model, and no
// shared model lock is upgraded after a guard is held (paths that mutate the model take it exclusive
// first).

type modelRow struct {
	H           int64
	Horizon     time.Duration
	Quarantined bool
}

type tenantRow struct {
	Generation, Cap int64
	Frozen          bool
}

type agentRow struct {
	Generation, Cap int64
	Frozen          bool
	Slot            *string
}

// ref is the immutable identity of a reservation, read without locks so the chain can be locked in order.
type ref struct {
	ID, Tenant, Agent, Model string
	Day                      time.Time
}

// ensureModel creates the policy row if absent (unique-constraint safe), then locks it. An existing
// policy must match the caller's immutable snapshot.
func ensureModel(ctx context.Context, tx pgx.Tx, mp ModelPolicy, exclusive bool) (modelRow, error) {
	if _, err := tx.Exec(ctx,
		`INSERT INTO budget.model_policy (model_id, h, exec_horizon_ms) VALUES ($1, $2, $3) ON CONFLICT (model_id) DO NOTHING`,
		mp.ID, mp.H, mp.ExecutionHorizon.Milliseconds()); err != nil {
		return modelRow{}, err
	}
	m, err := lockModel(ctx, tx, mp.ID, exclusive)
	if err != nil {
		return modelRow{}, err
	}
	if m.H != mp.H || m.Horizon != mp.ExecutionHorizon {
		return modelRow{}, newErr(KindConflict, "model policy differs from the recorded immutable policy")
	}
	return m, nil
}

func lockModel(ctx context.Context, tx pgx.Tx, id string, exclusive bool) (modelRow, error) {
	q := `SELECT h, exec_horizon_ms, quarantined FROM budget.model_policy WHERE model_id = $1 FOR SHARE`
	if exclusive {
		q = `SELECT h, exec_horizon_ms, quarantined FROM budget.model_policy WHERE model_id = $1 FOR UPDATE`
	}
	var m modelRow
	var ms int64
	if err := tx.QueryRow(ctx, q, id).Scan(&m.H, &ms, &m.Quarantined); err != nil {
		if errors.Is(err, pgx.ErrNoRows) {
			return modelRow{}, newErr(KindNotFound, "model policy not found")
		}
		return modelRow{}, err
	}
	m.Horizon = time.Duration(ms) * time.Millisecond
	return m, nil
}

func ensureTenant(ctx context.Context, tx pgx.Tx, uid string, gen, limit int64) (tenantRow, error) {
	if _, err := tx.Exec(ctx,
		`INSERT INTO budget.tenant_guard (tenant_uid, generation, cap) VALUES ($1, $2, $3) ON CONFLICT (tenant_uid) DO NOTHING`,
		uid, gen, limit); err != nil {
		return tenantRow{}, err
	}
	return lockTenant(ctx, tx, uid)
}

func lockTenant(ctx context.Context, tx pgx.Tx, uid string) (tenantRow, error) {
	var t tenantRow
	if err := tx.QueryRow(ctx,
		`SELECT generation, cap, frozen FROM budget.tenant_guard WHERE tenant_uid = $1 FOR UPDATE`, uid,
	).Scan(&t.Generation, &t.Cap, &t.Frozen); err != nil {
		if errors.Is(err, pgx.ErrNoRows) {
			return tenantRow{}, newErr(KindNotFound, "tenant guard not found")
		}
		return tenantRow{}, err
	}
	return t, nil
}

func ensureAgent(ctx context.Context, tx pgx.Tx, tenant, agent string, gen, limit int64) (agentRow, error) {
	if _, err := tx.Exec(ctx,
		`INSERT INTO budget.agent_guard (tenant_uid, agent_uid, generation, cap) VALUES ($1, $2, $3, $4) ON CONFLICT (tenant_uid, agent_uid) DO NOTHING`,
		tenant, agent, gen, limit); err != nil {
		return agentRow{}, err
	}
	return lockAgent(ctx, tx, tenant, agent)
}

func lockAgent(ctx context.Context, tx pgx.Tx, tenant, agent string) (agentRow, error) {
	var a agentRow
	if err := tx.QueryRow(ctx,
		`SELECT generation, cap, frozen, slot_reservation_id FROM budget.agent_guard WHERE tenant_uid = $1 AND agent_uid = $2 FOR UPDATE`,
		tenant, agent).Scan(&a.Generation, &a.Cap, &a.Frozen, &a.Slot); err != nil {
		if errors.Is(err, pgx.ErrNoRows) {
			return agentRow{}, newErr(KindNotFound, "agent guard not found")
		}
		return agentRow{}, err
	}
	return a, nil
}

type window struct{ Used, Reserved int64 }

func lockTenantWindow(ctx context.Context, tx pgx.Tx, tenant string, day time.Time) (window, error) {
	if _, err := tx.Exec(ctx,
		`INSERT INTO budget.tenant_window (tenant_uid, day) VALUES ($1, $2) ON CONFLICT (tenant_uid, day) DO NOTHING`, tenant, day); err != nil {
		return window{}, err
	}
	var w window
	err := tx.QueryRow(ctx, `SELECT used, reserved FROM budget.tenant_window WHERE tenant_uid = $1 AND day = $2 FOR UPDATE`,
		tenant, day).Scan(&w.Used, &w.Reserved)
	return w, err
}

func lockAgentWindow(ctx context.Context, tx pgx.Tx, tenant, agent string, day time.Time) (window, error) {
	if _, err := tx.Exec(ctx,
		`INSERT INTO budget.agent_window (tenant_uid, agent_uid, day) VALUES ($1, $2, $3) ON CONFLICT (tenant_uid, agent_uid, day) DO NOTHING`,
		tenant, agent, day); err != nil {
		return window{}, err
	}
	var w window
	err := tx.QueryRow(ctx,
		`SELECT used, reserved FROM budget.agent_window WHERE tenant_uid = $1 AND agent_uid = $2 AND day = $3 FOR UPDATE`,
		tenant, agent, day).Scan(&w.Used, &w.Reserved)
	return w, err
}

func setTenantWindow(ctx context.Context, tx pgx.Tx, tenant string, day time.Time, w window) error {
	_, err := tx.Exec(ctx, `UPDATE budget.tenant_window SET used = $3, reserved = $4 WHERE tenant_uid = $1 AND day = $2`,
		tenant, day, w.Used, w.Reserved)
	return err
}

func setAgentWindow(ctx context.Context, tx pgx.Tx, tenant, agent string, day time.Time, w window) error {
	_, err := tx.Exec(ctx,
		`UPDATE budget.agent_window SET used = $4, reserved = $5 WHERE tenant_uid = $1 AND agent_uid = $2 AND day = $3`,
		tenant, agent, day, w.Used, w.Reserved)
	return err
}

// resRow is a locked reservation.
type resRow struct {
	ID, Tenant, Agent, Model string
	Day                      time.Time
	Reserved                 int64
	InputHash, State         string
	Epoch                    int64
	LeaseExpires             time.Time
	Marked                   bool
	MarkedAt                 *time.Time
	Outcome                  *string
	Charge                   *int64
	SettleEpoch              *int64
	SettleCharge             *int64
	SlotReleased             bool
	CorrectionSeq            int64
}

const resCols = `id, tenant_uid, agent_uid, model_id, day, reserved, input_hash, state, epoch, lease_expires,
	forward_marked, forward_marked_at, outcome, charge, settle_epoch, settle_charge, slot_released, correction_seq`

func scanRes(row pgx.Row) (resRow, error) {
	var r resRow
	err := row.Scan(&r.ID, &r.Tenant, &r.Agent, &r.Model, &r.Day, &r.Reserved, &r.InputHash, &r.State, &r.Epoch,
		&r.LeaseExpires, &r.Marked, &r.MarkedAt, &r.Outcome, &r.Charge, &r.SettleEpoch, &r.SettleCharge, &r.SlotReleased, &r.CorrectionSeq)
	return r, err
}

// readRef reads the immutable identity of a reservation without locking it.
func readRef(ctx context.Context, tx pgx.Tx, id string) (ref, error) {
	r := ref{ID: id}
	err := tx.QueryRow(ctx, `SELECT tenant_uid, agent_uid, model_id, day FROM budget.reservation WHERE id = $1`, id).
		Scan(&r.Tenant, &r.Agent, &r.Model, &r.Day)
	if errors.Is(err, pgx.ErrNoRows) {
		return ref{}, newErr(KindNotFound, "reservation not found")
	}
	return r, err
}

func lockRes(ctx context.Context, tx pgx.Tx, id string) (resRow, error) {
	r, err := scanRes(tx.QueryRow(ctx, `SELECT `+resCols+` FROM budget.reservation WHERE id = $1 FOR UPDATE`, id))
	if errors.Is(err, pgx.ErrNoRows) {
		return resRow{}, newErr(KindNotFound, "reservation not found")
	}
	return r, err
}

func toReservation(r resRow, existing bool) *Reservation {
	return &Reservation{ID: r.ID, Epoch: r.Epoch, Day: r.Day, LeaseExpires: r.LeaseExpires, Reserved: r.Reserved,
		State: r.State, ForwardMarked: r.Marked, Existing: existing}
}

// lockedChain holds the guards of one reservation in lock order.
type lockedChain struct {
	model  modelRow
	tenant tenantRow
	agent  agentRow
}

// lockChainFor locks model (exclusive or shared), Tenant guard and Agent guard for an existing reservation.
func lockChainFor(ctx context.Context, tx pgx.Tx, r ref, exclusiveModel bool) (lockedChain, error) {
	var c lockedChain
	var err error
	if c.model, err = lockModel(ctx, tx, r.Model, exclusiveModel); err != nil {
		return c, err
	}
	if c.tenant, err = lockTenant(ctx, tx, r.Tenant); err != nil {
		return c, err
	}
	c.agent, err = lockAgent(ctx, tx, r.Tenant, r.Agent)
	return c, err
}
