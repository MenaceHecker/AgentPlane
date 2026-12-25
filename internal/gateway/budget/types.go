package budget

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"time"
)

// Accepted timing policy (ADR-013 section 2.3). These are design settings, not measured results.
const (
	// LeaseDuration is how long a reservation owner may act without renewing.
	LeaseDuration = 30 * time.Second
	// RenewInterval is the longest a caller that owns work may go between renewals.
	RenewInterval = 10 * time.Second
	// OperationTimeout bounds every connect/SQL operation, or the caller's earlier deadline.
	OperationTimeout = 2 * time.Second
)

// Kind classifies a refusal or failure without exposing driver detail.
type Kind int

const (
	// KindInvalid is a malformed or inconsistent input.
	KindInvalid Kind = iota + 1
	// KindStaleConfig is a cap snapshot older than, or conflicting with, the ledger's latest observation.
	KindStaleConfig
	// KindExhausted is a Tenant or Agent daily budget that cannot hold the reservation (see Scope, ResetAt).
	KindExhausted
	// KindSlotOccupied means the Agent already has a possibly executing request.
	KindSlotOccupied
	// KindUnavailable is a storage or state failure; Ambiguous reports an unknown COMMIT outcome.
	KindUnavailable
	// KindConflict is a repeated operation id with different input, or an inconsistent request.
	KindConflict
	// KindQuarantined means the model policy was quarantined after usage above H.
	KindQuarantined
	// KindFrozen means a Tenant or Agent is frozen after an unrepresentable charge.
	KindFrozen
	// KindFenced means the caller is a stale or expired owner of the reservation.
	KindFenced
	// KindNotFound means a named reservation or obligation does not exist.
	KindNotFound
	// KindRefused means the request is valid but the current state does not allow it.
	KindRefused
)

// Scope names the budget that refused a reservation.
type Scope string

// Budget scopes.
const (
	ScopeTenant Scope = "tenant"
	ScopeAgent  Scope = "agent"
)

// Error is the only error type this package returns for ledger decisions.
type Error struct {
	Kind Kind
	// Scope and ResetAt are set for KindExhausted and KindFrozen (ResetAt is the next UTC midnight).
	Scope   Scope
	ResetAt time.Time
	// Ambiguous is true when a COMMIT may or may not have been applied. The caller must retry with the
	// SAME operation id (or run Recover); a fresh id would be a different request.
	Ambiguous bool
	msg       string
	cause     error
}

func (e *Error) Error() string { return "budget: " + e.msg }

// Unwrap exposes only context cancellation/deadline causes; driver errors are never exposed.
func (e *Error) Unwrap() error {
	if errors.Is(e.cause, context.Canceled) || errors.Is(e.cause, context.DeadlineExceeded) {
		return e.cause
	}
	return nil
}

// KindOf returns the Kind of err, or 0 when err is not an *Error.
func KindOf(err error) Kind {
	var be *Error
	if errors.As(err, &be) {
		return be.Kind
	}
	return 0
}

func newErr(k Kind, msg string) *Error { return &Error{Kind: k, msg: msg} }

func unavailable(msg string, cause error) *Error {
	return &Error{Kind: KindUnavailable, msg: msg, cause: cause}
}

// Principal is a trusted snapshot of one Agent in one Tenant with the caps in force at the time.
type Principal struct {
	TenantUID        string
	AgentUID         string
	TenantGeneration int64
	AgentGeneration  int64
	TenantCap        int64
	AgentCap         int64
}

// ModelPolicy is a validated model policy snapshot. H is the hard bound reserved for every request.
// ExecutionHorizon is zero unless an independent validation established a hard execution horizon; with
// zero the ledger never releases an uncertain execution slot because time elapsed.
type ModelPolicy struct {
	ID               string
	H                int64
	ExecutionHorizon time.Duration
}

// ReserveRequest asks for one reservation of R=H. ID is a server-generated, stable operation key.
type ReserveRequest struct {
	ID        string
	Principal Principal
	Model     ModelPolicy
}

// Reservation is the durable state of one reservation.
type Reservation struct {
	ID            string
	Epoch         int64
	Day           time.Time
	LeaseExpires  time.Time
	Reserved      int64
	State         string
	ForwardMarked bool
	// Existing is true when the id already had a reservation and this call returned it unchanged.
	Existing bool
}

// Reservation states.
const (
	StateReserved   = "reserved"
	StateSettled    = "settled"
	StateUnresolved = "unresolved"
)

// Outcome is the caller's report for terminal settlement.
type Outcome string

// Settlement outcomes.
const (
	// OutcomeUsage charges authoritative actual usage; work must have been possibly forwarded.
	OutcomeUsage Outcome = "usage"
	// OutcomeNoWork releases with zero charge; only valid when nothing was possibly forwarded.
	OutcomeNoWork Outcome = "no_work"
	// OutcomeUnknown charges H for work that may have run with unknown usage.
	OutcomeUnknown Outcome = "unknown"
)

// SettleRequest is a terminal transition by the current owner.
type SettleRequest struct {
	ID      string
	Epoch   int64
	Outcome Outcome
	Usage   int64 // OutcomeUsage only
}

// SettleResult reports the single terminal transition.
type SettleResult struct {
	Charge         int64
	AlreadySettled bool
	SlotReleased   bool
	Quarantined    bool
}

// MarkResult reports the possible-forward marker. AlreadyMarked is NOT permission to forward again.
type MarkResult struct{ AlreadyMarked bool }

// CorrectResult reports a late authoritative-usage correction.
type CorrectResult struct {
	Excess    int64 // charge added by this operation (0 when the report was not above the recorded charge)
	Charge    int64 // recorded charge after the operation
	Duplicate bool  // the correction id was already applied
}

// ReleaseProof is the basis for releasing an uncertain execution slot.
type ReleaseProof string

// Slot release proofs.
const (
	ProofCompleted ReleaseProof = "completed"
	ProofAborted   ReleaseProof = "aborted"
	ProofHorizon   ReleaseProof = "horizon"
)

// ReleaseResult reports exactly-once slot release.
type ReleaseResult struct{ AlreadyReleased bool }

// RecoverReport summarizes one bounded recovery pass.
type RecoverReport struct {
	Examined  int
	Recovered int
	// SlotsRetained counts recovered reservations whose possibly executing slot was kept.
	SlotsRetained int
}

// Obligation is a stable, nonsensitive accounting obligation persisted with an accounting effect. It is
// not a delivered or chained audit record.
type Obligation struct {
	Key           string
	ReservationID string
	Kind          string
	Seq           int64
	Content       string
	Acknowledged  bool
}

var idPattern = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)

func validID(s string) bool { return idPattern.MatchString(s) }

// Validate checks the request without touching storage.
func (r ReserveRequest) Validate() error {
	switch {
	case !validID(r.ID):
		return newErr(KindInvalid, "invalid reservation id")
	case !validID(r.Principal.TenantUID) || !validID(r.Principal.AgentUID):
		return newErr(KindInvalid, "invalid tenant or agent uid")
	case r.Principal.TenantGeneration <= 0 || r.Principal.AgentGeneration <= 0:
		return newErr(KindInvalid, "generation must be positive")
	case r.Principal.TenantCap < 0 || r.Principal.AgentCap < 0:
		return newErr(KindInvalid, "cap must not be negative")
	case !validID(r.Model.ID):
		return newErr(KindInvalid, "invalid model policy id")
	case r.Model.H <= 0:
		return newErr(KindInvalid, "model bound H must be positive")
	case r.Model.ExecutionHorizon < 0:
		return newErr(KindInvalid, "execution horizon must not be negative")
	}
	return nil
}

// requestHash is the immutable operation input persisted with a reservation. Caps and generations are
// excluded on purpose: a retry after a configuration change must still find its reservation.
func requestHash(r ReserveRequest) string {
	h := sha256.New()
	for _, part := range []string{
		"v1", r.ID, r.Principal.TenantUID, r.Principal.AgentUID, r.Model.ID,
		strconv.FormatInt(r.Model.H, 10), strconv.FormatInt(r.Model.ExecutionHorizon.Milliseconds(), 10),
	} {
		h.Write([]byte(part))
		h.Write([]byte{0})
	}
	return hex.EncodeToString(h.Sum(nil))
}

// dayOf returns the UTC date of t (as a UTC midnight) and the next UTC midnight (the reset time).
func dayOf(t time.Time) (day, reset time.Time) {
	u := t.UTC()
	day = time.Date(u.Year(), u.Month(), u.Day(), 0, 0, 0, 0, time.UTC)
	return day, day.AddDate(0, 0, 1)
}

func checkedAdd(a, b int64) (int64, bool) {
	if (b > 0 && a > math.MaxInt64-b) || (b < 0 && a < math.MinInt64-b) {
		return 0, false
	}
	return a + b, true
}

// fits reports whether used+reserved+h <= cap using only operations that cannot wrap. Counters are
// nonnegative, so cap-used cannot overflow and each step is bounded below by zero.
func fits(limit, used, reserved, h int64) bool {
	if limit < 0 || used < 0 || reserved < 0 || h <= 0 || used >= limit {
		return false
	}
	room := limit - used
	if reserved >= room {
		return false
	}
	return h <= room-reserved
}

type configAction int

const (
	configKeep configAction = iota
	configUpdate
	configStale
)

// reconcileConfig decides how a caller's cap snapshot relates to the latest observation: a lower
// generation never replaces a newer cap, an equal generation with a different cap is rejected.
func reconcileConfig(storedGen, storedCap, gen, limit int64) configAction {
	switch {
	case gen < storedGen:
		return configStale
	case gen == storedGen && limit != storedCap:
		return configStale
	case gen > storedGen:
		return configUpdate
	}
	return configKeep
}

// chargeFor derives the terminal charge for an outcome. marked is the durable possible-forward marker.
func chargeFor(o Outcome, h, usage int64, marked bool) (int64, error) {
	switch o {
	case OutcomeNoWork:
		if marked {
			return 0, newErr(KindConflict, "work was possibly forwarded; no-work is not provable")
		}
		return 0, nil
	case OutcomeUnknown:
		if !marked {
			return 0, newErr(KindConflict, "unknown usage requires a possible-forward marker")
		}
		return h, nil
	case OutcomeUsage:
		if !marked {
			return 0, newErr(KindConflict, "authoritative usage requires a possible-forward marker")
		}
		if usage < 0 {
			return 0, newErr(KindInvalid, "usage must not be negative")
		}
		return usage, nil
	}
	return 0, newErr(KindInvalid, "unknown outcome")
}

// scopeAfter applies a terminal charge to a window: reserved -= h, used += charge, all checked. ok is
// false when the result is not representable or the state is inconsistent (never wrapped or clamped).
func scopeAfter(used, reserved, h, charge int64) (newUsed, newReserved int64, ok bool) {
	if reserved < h || used < 0 || charge < 0 {
		return 0, 0, false
	}
	nu, ok := checkedAdd(used, charge)
	if !ok {
		return 0, 0, false
	}
	return nu, reserved - h, true
}

// correctionExcess is the only amount a late authoritative report may add: never negative, never a refund.
func correctionExcess(recorded, usage int64) int64 {
	if usage > recorded {
		return usage - recorded
	}
	return 0
}

func slotReleasableByHorizon(marked bool, markedAt, now time.Time, horizon time.Duration) bool {
	if !marked || horizon <= 0 || markedAt.IsZero() {
		return false
	}
	return !now.Before(markedAt.Add(horizon))
}

// obligationKey and the content builders produce fixed, nonsensitive text: identifiers and numbers only.
func obligationKey(reservationID, kind string, seq int64) string {
	return fmt.Sprintf("%s/%s/%d", reservationID, kind, seq)
}

func completionContent(res, tenant, agent, model string, day time.Time, outcome string, charge, epoch int64) string {
	return fmt.Sprintf("v1|completion|reservation=%s|tenant=%s|agent=%s|model=%s|day=%s|outcome=%s|charge=%d|epoch=%d",
		res, tenant, agent, model, day.UTC().Format("2006-01-02"), outcome, charge, epoch)
}

func correctionContent(res, tenant, agent, model string, day time.Time, seq, excess, charge int64) string {
	return fmt.Sprintf("v1|correction|reservation=%s|tenant=%s|agent=%s|model=%s|day=%s|seq=%d|excess=%d|charge=%d",
		res, tenant, agent, model, day.UTC().Format("2006-01-02"), seq, excess, charge)
}

func violationContent(res, model, reason, scope string, usage, h int64) string {
	return fmt.Sprintf("v1|violation|reservation=%s|model=%s|reason=%s|scope=%s|usage=%d|h=%d", res, model, reason, scope, usage, h)
}

// Debt phases and the observed execution-slot dispositions recorded with an unresolved charge.
const (
	phaseTerminal   = "terminal"
	phaseCorrection = "correction"

	slotHeld             = "held"
	slotReleasedEmpty    = "released_empty"
	slotReleasedOccupied = "released_occupied"
)

// slotDisposition classifies the execution slot of a reservation whose charge cannot be applied. It only
// observes: the slot is never reassigned, released or re-reserved. ok is false for a state that cannot be
// reached through the ledger's own transitions (the caller then fails closed without writing anything).
func slotDisposition(released bool, guardSlot *string, id string) (string, bool) {
	switch {
	case !released:
		return slotHeld, guardSlot != nil && *guardSlot == id
	case guardSlot == nil:
		return slotReleasedEmpty, true
	case *guardSlot == id:
		return "", false
	}
	return slotReleasedOccupied, true
}

// settleOp and correctionOp are the stable operation identities stored with an unresolved charge, so an
// identical retry is recognised and a different input for the same reservation conflicts.
func settleOp(o Outcome, epoch int64) string  { return fmt.Sprintf("settle:%s:%d", o, epoch) }
func recoverOp(epoch int64) string            { return fmt.Sprintf("recover:%d", epoch) }
func correctionOp(correctionID string) string { return "correction:" + correctionID }

// unresolvedContent is the fixed, nonsensitive obligation text for an unresolved charge: identifiers and
// numbers only.
func unresolvedContent(res, tenant, agent, model string, day time.Time, phase, op string, previous, authoritative, unapplied int64, slot string) string {
	return fmt.Sprintf("v1|unresolved|reservation=%s|tenant=%s|agent=%s|model=%s|day=%s|phase=%s|op=%s|previous=%d|authoritative=%d|unapplied=%d|slot=%s",
		res, tenant, agent, model, day.UTC().Format("2006-01-02"), phase, op, previous, authoritative, unapplied, slot)
}

func validateOpID(id string) error {
	if !validID(id) {
		return newErr(KindInvalid, "invalid identifier")
	}
	return nil
}
