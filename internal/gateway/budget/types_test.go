package budget

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"errors"
	"fmt"
	"math"
	"math/big"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

func validReq() ReserveRequest {
	return ReserveRequest{
		ID: "req-1",
		Principal: Principal{TenantUID: "t-uid", AgentUID: "a-uid", TenantGeneration: 1, AgentGeneration: 1,
			TenantCap: 1000, AgentCap: 500},
		Model: ModelPolicy{ID: "synthetic-model", H: 100, ExecutionHorizon: 0},
	}
}

func TestBudgetValidateAcceptsAValidRequestAndRejectsEachDefect(t *testing.T) {
	if err := validReq().Validate(); err != nil {
		t.Fatalf("valid request rejected: %v", err)
	}
	defects := map[string]func(*ReserveRequest){
		"empty id":         func(r *ReserveRequest) { r.ID = "" },
		"bad id charset":   func(r *ReserveRequest) { r.ID = "a b" },
		"overlong id":      func(r *ReserveRequest) { r.ID = strings.Repeat("a", 129) },
		"empty tenant uid": func(r *ReserveRequest) { r.Principal.TenantUID = "" },
		"empty agent uid":  func(r *ReserveRequest) { r.Principal.AgentUID = "" },
		"zero tenant gen":  func(r *ReserveRequest) { r.Principal.TenantGeneration = 0 },
		"negative agent g": func(r *ReserveRequest) { r.Principal.AgentGeneration = -1 },
		"negative tenant":  func(r *ReserveRequest) { r.Principal.TenantCap = -1 },
		"negative agent":   func(r *ReserveRequest) { r.Principal.AgentCap = -1 },
		"empty model":      func(r *ReserveRequest) { r.Model.ID = "" },
		"zero H":           func(r *ReserveRequest) { r.Model.H = 0 },
		"negative H":       func(r *ReserveRequest) { r.Model.H = -5 },
		"negative horizon": func(r *ReserveRequest) { r.Model.ExecutionHorizon = -time.Second },
	}
	for name, mutate := range defects {
		r := validReq()
		mutate(&r)
		err := r.Validate()
		if KindOf(err) != KindInvalid {
			t.Errorf("%s: want KindInvalid, got %v", name, err)
		}
	}
}

func TestBudgetFitsIsExactAtTheCapAndNeverWraps(t *testing.T) {
	cases := []struct {
		name                     string
		limit, used, reserved, h int64
		want                     bool
	}{
		{"fits exactly", 100, 0, 0, 100, true},
		{"one over", 100, 0, 0, 101, false},
		{"used plus reserved plus H equals cap", 100, 30, 20, 50, true},
		{"used plus reserved plus H exceeds by one", 100, 30, 20, 51, false},
		{"zero cap denies", 0, 0, 0, 1, false},
		{"already over cap after a lowered cap", 50, 80, 0, 1, false},
		{"reserved alone fills the room", 100, 10, 90, 1, false},
		{"no room left exactly", 100, 100, 0, 1, false},
		{"huge cap and counters do not wrap", math.MaxInt64, math.MaxInt64 - 5, 0, 5, true},
		{"huge counters one over do not wrap", math.MaxInt64, math.MaxInt64 - 5, 0, 6, false},
		{"huge reserved and used fit one more", math.MaxInt64, math.MaxInt64 / 2, math.MaxInt64 / 2, 1, true},
		{"huge reserved and used one over", math.MaxInt64, math.MaxInt64 / 2, math.MaxInt64 / 2, 2, false},
		{"negative cap is invalid", -1, 0, 0, 1, false},
		{"negative used is invalid state", 100, -1, 0, 1, false},
		{"nonpositive H is invalid", 100, 0, 0, 0, false},
	}
	for _, c := range cases {
		if got := fits(c.limit, c.used, c.reserved, c.h); got != c.want {
			t.Errorf("%s: fits(%d,%d,%d,%d)=%v want %v", c.name, c.limit, c.used, c.reserved, c.h, got, c.want)
		}
	}
}

func TestBudgetCheckedAddDetectsOverflowBothWays(t *testing.T) {
	if v, ok := checkedAdd(1, 2); !ok || v != 3 {
		t.Fatalf("1+2 = %d,%v", v, ok)
	}
	if _, ok := checkedAdd(math.MaxInt64, 1); ok {
		t.Fatal("MaxInt64+1 must not be representable")
	}
	if _, ok := checkedAdd(math.MinInt64, -1); ok {
		t.Fatal("MinInt64-1 must not be representable")
	}
	if v, ok := checkedAdd(math.MaxInt64, 0); !ok || v != math.MaxInt64 {
		t.Fatal("MaxInt64+0 must be representable")
	}
}

func TestBudgetReconcileConfigNeverLetsAStaleSnapshotLowerACap(t *testing.T) {
	cases := []struct {
		name                 string
		storedGen, storedCap int64
		gen, cap             int64
		want                 configAction
	}{
		{"same snapshot", 5, 100, 5, 100, configKeep},
		{"newer generation lowers the cap", 5, 100, 6, 40, configUpdate},
		{"newer generation raises the cap", 5, 100, 6, 900, configUpdate},
		{"older generation with a higher cap cannot raise it", 5, 100, 4, 900, configStale},
		{"older generation with a lower cap is also stale", 5, 100, 4, 10, configStale},
		{"equal generation with a conflicting cap", 5, 100, 5, 101, configStale},
	}
	for _, c := range cases {
		if got := reconcileConfig(c.storedGen, c.storedCap, c.gen, c.cap); got != c.want {
			t.Errorf("%s: got %v want %v", c.name, got, c.want)
		}
	}
}

func TestBudgetChargeForEveryOutcomeAndMarkerState(t *testing.T) {
	type tc struct {
		name   string
		o      Outcome
		marked bool
		usage  int64
		want   int64
		kind   Kind
	}
	for _, c := range []tc{
		{"no work, never marked: zero", OutcomeNoWork, false, 0, 0, 0},
		{"no work after the marker is not provable", OutcomeNoWork, true, 0, 0, KindConflict},
		{"unknown after the marker charges H", OutcomeUnknown, true, 0, 100, 0},
		{"unknown without a marker is inconsistent", OutcomeUnknown, false, 0, 0, KindConflict},
		{"usage after the marker charges usage", OutcomeUsage, true, 37, 37, 0},
		{"usage zero is a legitimate charge", OutcomeUsage, true, 0, 0, 0},
		{"usage above H is charged in full", OutcomeUsage, true, 250, 250, 0},
		{"usage without a marker is inconsistent", OutcomeUsage, false, 5, 0, KindConflict},
		{"negative usage is invalid", OutcomeUsage, true, -1, 0, KindInvalid},
		{"unknown outcome is invalid", Outcome("refund"), true, 0, 0, KindInvalid},
	} {
		got, err := chargeFor(c.o, 100, c.usage, c.marked)
		if KindOf(err) != c.kind || (c.kind == 0 && got != c.want) {
			t.Errorf("%s: got %d,%v want %d kind %d", c.name, got, err, c.want, c.kind)
		}
	}
}

func TestBudgetScopeAfterMovesReservedToUsedAndRefusesUnrepresentableState(t *testing.T) {
	if u, r, ok := scopeAfter(10, 100, 100, 37); !ok || u != 47 || r != 0 {
		t.Fatalf("settle 37 of H=100: used=%d reserved=%d ok=%v", u, r, ok)
	}
	if u, r, ok := scopeAfter(10, 150, 100, 0); !ok || u != 10 || r != 50 {
		t.Fatalf("zero charge: used=%d reserved=%d ok=%v", u, r, ok)
	}
	if _, _, ok := scopeAfter(math.MaxInt64-1, 100, 100, 2); ok {
		t.Fatal("overflowing used must not be representable")
	}
	if _, _, ok := scopeAfter(0, 50, 100, 10); ok {
		t.Fatal("reserved below H is inconsistent state, never an underflow")
	}
	if _, _, ok := scopeAfter(0, 100, 100, -1); ok {
		t.Fatal("negative charge must be refused")
	}
}

func TestBudgetCorrectionExcessNeverRefunds(t *testing.T) {
	for _, c := range []struct{ recorded, usage, want int64 }{
		{100, 100, 0}, {100, 99, 0}, {100, 0, 0}, {100, 101, 1}, {100, 250, 150}, {0, 7, 7},
	} {
		if got := correctionExcess(c.recorded, c.usage); got != c.want {
			t.Errorf("recorded=%d usage=%d: got %d want %d", c.recorded, c.usage, got, c.want)
		}
	}
}

func TestBudgetRequestHashBindsImmutableInputOnly(t *testing.T) {
	base := validReq()
	h := requestHash(base)
	if h != requestHash(base) || len(h) != 64 {
		t.Fatal("hash must be stable sha256 hex")
	}
	moved := base
	moved.Principal.TenantCap, moved.Principal.AgentCap = 1, 1
	moved.Principal.TenantGeneration, moved.Principal.AgentGeneration = 9, 9
	if requestHash(moved) != h {
		t.Fatal("caps and generations are not part of the immutable operation input")
	}
	for name, mutate := range map[string]func(*ReserveRequest){
		"id":      func(r *ReserveRequest) { r.ID = "other" },
		"tenant":  func(r *ReserveRequest) { r.Principal.TenantUID = "t2" },
		"agent":   func(r *ReserveRequest) { r.Principal.AgentUID = "a2" },
		"model":   func(r *ReserveRequest) { r.Model.ID = "m2" },
		"H":       func(r *ReserveRequest) { r.Model.H++ },
		"horizon": func(r *ReserveRequest) { r.Model.ExecutionHorizon = time.Second },
	} {
		r := base
		mutate(&r)
		if requestHash(r) == h {
			t.Errorf("changing %s must change the hash", name)
		}
	}
	// Field boundaries are unambiguous: moving a character between adjacent fields changes the hash.
	a, b := base, base
	a.Principal.TenantUID, a.Principal.AgentUID = "ab", "c"
	b.Principal.TenantUID, b.Principal.AgentUID = "a", "bc"
	if requestHash(a) == requestHash(b) {
		t.Fatal("adjacent fields must not be concatenated ambiguously")
	}
}

func TestBudgetDayOfUsesUTCMidnightAndResetTime(t *testing.T) {
	loc := time.FixedZone("UTC+14", 14*3600)
	cases := []struct {
		name      string
		at        time.Time
		day, next string
	}{
		{"just before midnight UTC", time.Date(2026, 12, 21, 23, 59, 59, 999999999, time.UTC), "2026-12-21", "2026-12-22"},
		{"exactly midnight UTC", time.Date(2026, 12, 22, 0, 0, 0, 0, time.UTC), "2026-12-22", "2026-12-23"},
		{"local date differs from UTC date", time.Date(2026, 12, 22, 5, 0, 0, 0, loc), "2026-12-21", "2026-12-22"},
		{"year end", time.Date(2026, 12, 31, 12, 0, 0, 0, time.UTC), "2026-12-31", "2027-01-01"},
	}
	for _, c := range cases {
		day, reset := dayOf(c.at)
		if day.Format("2006-01-02") != c.day || reset.Format("2006-01-02") != c.next || reset.Hour() != 0 || day.Location() != time.UTC {
			t.Errorf("%s: day=%v reset=%v", c.name, day, reset)
		}
	}
}

func TestBudgetSlotNeverReleasesByElapsedTimeWithoutAValidatedHorizon(t *testing.T) {
	marked := time.Date(2026, 12, 21, 10, 0, 0, 0, time.UTC)
	horizon := 5 * time.Minute
	cases := []struct {
		name    string
		marked  bool
		now     time.Time
		horizon time.Duration
		want    bool
	}{
		{"no horizon, a year later", true, marked.Add(365 * 24 * time.Hour), 0, false},
		{"horizon not elapsed", true, marked.Add(horizon - time.Nanosecond), horizon, false},
		{"horizon exactly elapsed", true, marked.Add(horizon), horizon, true},
		{"never marked is not measured from a marker", false, marked.Add(time.Hour), horizon, false},
	}
	for _, c := range cases {
		if got := slotReleasableByHorizon(c.marked, marked, c.now, c.horizon); got != c.want {
			t.Errorf("%s: got %v want %v", c.name, got, c.want)
		}
	}
	if slotReleasableByHorizon(true, time.Time{}, marked, horizon) {
		t.Error("a missing marker time cannot start a horizon")
	}
}

func TestBudgetObligationContentIsFixedAndNonsensitive(t *testing.T) {
	day := time.Date(2026, 12, 21, 0, 0, 0, 0, time.UTC)
	got := completionContent("r1", "t1", "a1", "m1", day, "usage", 37, 2)
	want := "v1|completion|reservation=r1|tenant=t1|agent=a1|model=m1|day=2026-12-21|outcome=usage|charge=37|epoch=2"
	if got != want {
		t.Fatalf("completion content\n got %q\nwant %q", got, want)
	}
	if obligationKey("r1", "correction", 3) != "r1/correction/3" {
		t.Fatal("obligation key format changed")
	}
	for _, s := range []string{got, correctionContent("r1", "t1", "a1", "m1", day, 1, 5, 105), violationContent("r1", "m1", "usage_exceeds_h", "model", 250, 100)} {
		for _, bad := range []string{"password", "token", "secret", "prompt", "bearer"} {
			if strings.Contains(strings.ToLower(s), bad) {
				t.Errorf("obligation content %q mentions %q", s, bad)
			}
		}
	}
}

func TestBudgetCommitAmbiguityClassification(t *testing.T) {
	if commitAmbiguous(nil) {
		t.Error("success is not ambiguous")
	}
	if commitAmbiguous(pgx.ErrTxCommitRollback) {
		t.Error("a server rollback answer is definite, not ambiguous")
	}
	for _, err := range []error{context.DeadlineExceeded, context.Canceled, errors.New("connection reset"), fmt.Errorf("wrapped: %w", errors.New("eof"))} {
		if !commitAmbiguous(err) {
			t.Errorf("%v: a failed or lost COMMIT may have been applied", err)
		}
	}
}

func TestBudgetErrorsAreFixedAndHideDriverDetail(t *testing.T) {
	secret := "password=hunter2 host=db.internal"
	e := unavailable("storage operation failed", errors.New(secret))
	if strings.Contains(e.Error(), "hunter2") || strings.Contains(e.Error(), "db.internal") || e.Unwrap() != nil {
		t.Fatalf("driver detail leaked: %q unwrap=%v", e.Error(), e.Unwrap())
	}
	if !errors.Is(unavailable("x", context.DeadlineExceeded), context.DeadlineExceeded) {
		t.Fatal("deadline causes stay visible to callers")
	}
	for _, in := range []error{errors.New(secret), context.Canceled} {
		out := wrapStorage(in)
		if strings.Contains(out.Error(), "hunter2") {
			t.Fatalf("wrapStorage leaked: %v", out)
		}
	}
	if KindOf(errors.New("plain")) != 0 || KindOf(newErr(KindFenced, "x")) != KindFenced {
		t.Fatal("KindOf misclassifies")
	}
}

func TestBudgetConnectionRequiresExplicitSafeConfiguration(t *testing.T) {
	ca := writeTestCA(t)
	ok := Connection{Host: "db.example", Port: 5432, Database: "ledger", User: "budget_rt", Password: "pw", TLSCAFile: ca}
	if _, err := ok.connConfig(); err != nil {
		t.Fatalf("valid remote configuration rejected: %v", err)
	}
	cc, err := ok.connConfig()
	if err != nil || len(cc.Fallbacks) != 0 {
		t.Fatalf("fallback hosts must be empty: %v %v", cc, err)
	}
	for name, mutate := range map[string]func(*Connection){
		"no host":              func(c *Connection) { c.Host = "" },
		"host list":            func(c *Connection) { c.Host = "a,b" },
		"no port":              func(c *Connection) { c.Port = 0 },
		"no database":          func(c *Connection) { c.Database = "" },
		"no user":              func(c *Connection) { c.User = "" },
		"no password":          func(c *Connection) { c.Password = "" },
		"remote without CA":    func(c *Connection) { c.TLSCAFile = "" },
		"plain on remote host": func(c *Connection) { c.loopbackPlain = true },
	} {
		c := ok
		mutate(&c)
		if _, err := c.connConfig(); KindOf(err) != KindInvalid {
			t.Errorf("%s: want KindInvalid, got %v", name, err)
		}
	}
	plain := Connection{Host: "127.0.0.1", Port: 5432, Database: "d", User: "u", Password: "p", loopbackPlain: true}
	if _, err := plain.connConfig(); err != nil {
		t.Fatalf("loopback fixture exception rejected: %v", err)
	}
	// The exception is not reachable from outside the package and never covers names.
	if isLoopbackHost("localhost") || isLoopbackHost("db.example") || !isLoopbackHost("127.0.0.1") || !isLoopbackHost("::1") {
		t.Fatal("loopback detection must accept only IP literals")
	}
	// A parse failure must not echo the password.
	bad := Connection{Host: "h", Port: 1, Database: "d", User: "u", Password: "p'w\\", TLSCAFile: ca}
	if _, err := bad.connConfig(); err != nil && strings.Contains(err.Error(), "p'w") {
		t.Fatalf("password echoed: %v", err)
	}
}

func TestBudgetMigrationAndGrantsGiveTheRuntimeRoleOnlyWhatItNeeds(t *testing.T) {
	grants, err := runtimeGrants("budget_runtime")
	if err != nil {
		t.Fatal(err)
	}
	all := strings.ToUpper(strings.Join(grants, "\n"))
	for _, forbidden := range []string{"DELETE", "TRUNCATE", "ALL PRIVILEGES", "CREATE", "SUPERUSER", "PUBLIC", "WITH GRANT OPTION", "OWNER", " AUDIT"} {
		if strings.Contains(all, forbidden) {
			t.Errorf("runtime grants must not contain %q:\n%s", forbidden, all)
		}
	}
	for _, table := range ledgerTables {
		if !strings.Contains(all, "BUDGET."+strings.ToUpper(table)) {
			t.Errorf("table %s has no grant", table)
		}
		if !strings.Contains(ledgerSQL, "CREATE TABLE budget."+table+" ") {
			t.Errorf("table %s is not created by the embedded migration", table)
		}
	}
	for _, table := range insertOnlyTables {
		if !strings.Contains(ledgerSQL, "CREATE TABLE budget."+table+" ") {
			t.Errorf("immutable table %s is not created by the embedded migration", table)
		}
		want := "GRANT SELECT, INSERT ON BUDGET." + strings.ToUpper(table) + " TO"
		if !strings.Contains(all, want) {
			t.Errorf("immutable table %s must be granted SELECT, INSERT only: %s", table, all)
		}
		for _, g := range grants {
			if strings.Contains(strings.ToUpper(g), "BUDGET."+strings.ToUpper(table)) && strings.Contains(strings.ToUpper(g), "UPDATE") {
				t.Errorf("immutable table %s must not be updatable by the runtime role: %s", table, g)
			}
		}
	}
	if !strings.Contains(ledgerSQL, "'unresolved'))") && !strings.Contains(ledgerSQL, "'violation', 'unresolved'") {
		t.Error("the obligation kinds must include 'unresolved'")
	}
	for _, bad := range []string{"", "Budget", "a b", "x;DROP", `a"b`, strings.Repeat("a", 64), "1abc"} {
		if _, err := runtimeGrants(bad); KindOf(err) != KindInvalid {
			t.Errorf("role %q must be refused", bad)
		}
	}
	sql := strings.ToUpper(ledgerSQL)
	for _, forbidden := range []string{"CREATE FUNCTION", "CREATE OR REPLACE", "CREATE ROLE", "CREATE USER", "SUPERUSER", "GRANT ", "SECURITY DEFINER", "CREATE EXTENSION"} {
		if strings.Contains(sql, forbidden) {
			t.Errorf("migration must not contain %q", forbidden)
		}
	}
	if !strings.Contains(sql, "REVOKE ALL ON SCHEMA BUDGET FROM PUBLIC") {
		t.Error("PUBLIC must be revoked from the schema")
	}
	if !strings.Contains(ledgerSQL, "VALUES (1)") || SchemaVersion != 1 {
		t.Error("schema version record must match SchemaVersion")
	}
}

func TestBudgetOpenRefusesBadConfigurationBeforeAnyNetwork(t *testing.T) {
	ctx := context.Background()
	if _, err := Open(ctx, Config{}); KindOf(err) != KindInvalid {
		t.Fatalf("empty config: %v", err)
	}
	if _, err := Open(ctx, Config{Connection: Connection{Host: "db.example", Port: 5432, Database: "d", User: "u", Password: "p"}}); KindOf(err) != KindInvalid {
		t.Fatalf("remote host without verified TLS must be refused: %v", err)
	}
	if err := Migrate(ctx, OwnerConfig{RuntimeRole: "Bad Role"}); KindOf(err) != KindInvalid {
		t.Fatalf("invalid runtime role: %v", err)
	}
}

func TestBudgetTimingPolicyMatchesTheAcceptedSettings(t *testing.T) {
	if LeaseDuration != 30*time.Second || RenewInterval != 10*time.Second || OperationTimeout != 2*time.Second {
		t.Fatalf("timing policy changed: %v %v %v", LeaseDuration, RenewInterval, OperationTimeout)
	}
	if RenewInterval >= LeaseDuration {
		t.Fatal("renewal must be required well inside the lease")
	}
	s := &Store{}
	if s.leaseDuration() != LeaseDuration {
		t.Fatal("production lease must be the accepted 30 seconds")
	}
}

// writeTestCA writes a throwaway self-signed CA certificate; pgx parses the file when it is configured.
func writeTestCA(t *testing.T) string {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "budget-test-ca"}, NotBefore: time.Now().Add(-time.Hour),
		NotAfter: time.Now().Add(time.Hour), IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "ca.pem")
	if err := os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// poisonPGEnvironment points every libpq-style variable at something that would break or redirect a
// connection if the driver consulted it.
func poisonPGEnvironment(t *testing.T) {
	t.Helper()
	missing := filepath.Join(t.TempDir(), "absent")
	for k, v := range map[string]string{
		"PGSERVICE": "codex_missing_service", "PGSERVICEFILE": missing, "PGPASSFILE": missing,
		"PGHOST": "evil.invalid", "PGPORT": "1", "PGUSER": "evil", "PGPASSWORD": "evil", "PGDATABASE": "evil",
		"PGSSLMODE": "disable", "PGSSLROOTCERT": missing, "PGSSLCERT": missing, "PGSSLKEY": missing,
		"PGSSLCERTMODE": "require", "PGSSLPASSWORD": "x", "PGSSLSNI": "0", "PGSSLNEGOTIATION": "direct",
		"PGCONNECT_TIMEOUT": "999", "PGTARGETSESSIONATTRS": "bogus", "PGOPTIONS": "-c search_path=evil",
		"PGTZ": "bogus", "PGAPPNAME": "evil", "PGMINPROTOCOLVERSION": "bogus", "PGMAXPROTOCOLVERSION": "bogus",
		"PGCHANNELBINDING": "bogus", "PGREQUIREAUTH": "bogus", "HOME": t.TempDir(),
	} {
		t.Setenv(k, v)
	}
}

func TestBudgetConnectionIgnoresAmbientPostgresDiscovery(t *testing.T) {
	poisonPGEnvironment(t)
	ca := writeTestCA(t)
	remote := Connection{Host: "db.example", Port: 5432, Database: "ledger", User: "budget_rt", Password: "pw", TLSCAFile: ca}
	loop := Connection{Host: "127.0.0.1", Port: 55432, Database: "ledger", User: "budget_rt", Password: "pw", loopbackPlain: true}
	for name, c := range map[string]Connection{"remote": remote, "loopback": loop} {
		cc, err := c.connConfig()
		if err != nil {
			t.Fatalf("%s: explicit configuration rejected under poisoned environment: %v", name, err)
		}
		pc, err := c.poolConfig(0)
		if err != nil {
			t.Fatalf("%s: pool configuration rejected under poisoned environment: %v", name, err)
		}
		for what, got := range map[string]*pgx.ConnConfig{"conn": cc, "pool": pc.ConnConfig} {
			if got.Host != c.Host || got.Port != c.Port || got.User != c.User || got.Password != "pw" || got.Database != c.Database {
				t.Errorf("%s/%s: endpoint or identity taken from the environment: %s:%d %s/%s", name, what, got.Host, got.Port, got.User, got.Database)
			}
			if len(got.Fallbacks) != 0 || len(got.RuntimeParams) != 1 || got.RuntimeParams["application_name"] != "agentplane-budget" {
				t.Errorf("%s/%s: fallbacks or runtime parameters leaked: %v %v", name, what, got.Fallbacks, got.RuntimeParams)
			}
			if got.ConnectTimeout != OperationTimeout {
				t.Errorf("%s/%s: connect timeout %v", what, name, got.ConnectTimeout)
			}
			if name == "remote" && (got.TLSConfig == nil || got.TLSConfig.RootCAs == nil || got.TLSConfig.InsecureSkipVerify || got.TLSConfig.ServerName != c.Host || len(got.TLSConfig.Certificates) != 0) {
				t.Errorf("%s/%s: verified TLS with the explicit CA was not preserved", name, what)
			}
			if name == "loopback" && got.TLSConfig != nil {
				t.Errorf("%s/%s: loopback fixture must stay plaintext", name, what)
			}
		}
		if pc.MaxConns != 8 {
			t.Errorf("%s: default pool size %d", name, pc.MaxConns)
		}
	}
	if pc, _ := remote.poolConfig(3); pc == nil || pc.MaxConns != 3 {
		t.Error("explicit pool size lost")
	}
	if matches, _ := filepath.Glob(filepath.Join(os.TempDir(), "agentplane-budget-svc-*")); len(matches) != 0 {
		t.Errorf("private service files were not removed: %v", matches)
	}
}

func TestBudgetSlotDispositionObservesButNeverAssigns(t *testing.T) {
	a, b := "res-a", "res-b"
	cases := []struct {
		name     string
		released bool
		guard    *string
		want     string
		ok       bool
	}{
		{"still held by the reservation", false, &a, slotHeld, true},
		{"unreleased but the guard is empty", false, nil, slotHeld, false},
		{"unreleased but the guard names another request", false, &b, slotHeld, false},
		{"released and the guard is empty", true, nil, slotReleasedEmpty, true},
		{"released and another request owns the guard", true, &b, slotReleasedOccupied, true},
		{"released yet the guard still names it", true, &a, "", false},
	}
	for _, c := range cases {
		got, ok := slotDisposition(c.released, c.guard, "res-a")
		if got != c.want && c.ok || ok != c.ok {
			t.Errorf("%s: got (%q, %v) want (%q, %v)", c.name, got, ok, c.want, c.ok)
		}
	}
}

func TestBudgetUnresolvedIdentityAndContentAreStableAndNonsensitive(t *testing.T) {
	day := time.Date(2026, 12, 21, 0, 0, 0, 0, time.UTC)
	if obligationKey("r1", "unresolved", 0) != "r1/unresolved/0" {
		t.Fatal("the unresolved obligation key must be <reservation>/unresolved/0")
	}
	if settleOp(OutcomeUsage, 2) != "settle:usage:2" || recoverOp(3) != "recover:3" || correctionOp("c-1") != "correction:c-1" {
		t.Fatal("operation identities changed")
	}
	if settleOp(OutcomeUsage, 1) == settleOp(OutcomeUnknown, 1) || settleOp(OutcomeUsage, 1) == recoverOp(1) {
		t.Fatal("distinct operations must have distinct identities")
	}
	got := unresolvedContent("r1", "t1", "a1", "m1", day, phaseCorrection, correctionOp("c-1"), 100, 250, 150, slotReleasedOccupied)
	want := "v1|unresolved|reservation=r1|tenant=t1|agent=a1|model=m1|day=2026-12-21|phase=correction|op=correction:c-1|previous=100|authoritative=250|unapplied=150|slot=released_occupied"
	if got != want {
		t.Fatalf("unresolved content\n got %q\nwant %q", got, want)
	}
	for _, bad := range []string{"password", "token", "secret", "prompt", "bearer"} {
		if strings.Contains(strings.ToLower(got), bad) {
			t.Errorf("unresolved content mentions %q", bad)
		}
	}
	// The debt components are int64 as given: no wrapped aggregate is ever constructed from them.
	if !strings.Contains(unresolvedContent("r", "t", "a", "m", day, phaseTerminal, "settle:usage:1", 0, math.MaxInt64, math.MaxInt64, slotHeld), "unapplied=9223372036854775807") {
		t.Fatal("a maximal int64 component must be recorded exactly")
	}
}
