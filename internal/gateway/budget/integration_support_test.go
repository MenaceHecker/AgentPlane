//go:build budgetintegration

package budget

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

// The integration matrix runs against one disposable PostgreSQL fixture started by
// scripts/test-budget-store.py. The fixture is described only by environment variables; a missing
// variable is a test FAILURE, never a skip. Every test creates its own database and roles inside the
// fixture, so tests are isolated and the fixture container is the only thing the harness removes.

type fixture struct {
	host      string
	port      uint16
	adminUser string
	adminPass string
}

var (
	theFixture fixture
	fixtureErr error

	childMu   sync.Mutex
	childList []*childProc
)

func loadFixture() (fixture, error) {
	var f fixture
	for _, k := range []string{"BUDGET_IT_HOST", "BUDGET_IT_PORT", "BUDGET_IT_ADMIN_USER", "BUDGET_IT_PASSWORD_FILE"} {
		if os.Getenv(k) == "" {
			return f, fmt.Errorf("integration fixture variable %s is not set", k)
		}
	}
	port, err := strconv.ParseUint(os.Getenv("BUDGET_IT_PORT"), 10, 16)
	if err != nil {
		return f, fmt.Errorf("integration fixture port is invalid")
	}
	pw, err := os.ReadFile(os.Getenv("BUDGET_IT_PASSWORD_FILE"))
	if err != nil {
		return f, fmt.Errorf("integration fixture password file is unreadable")
	}
	f = fixture{host: os.Getenv("BUDGET_IT_HOST"), port: uint16(port), adminUser: os.Getenv("BUDGET_IT_ADMIN_USER"), adminPass: strings.TrimSpace(string(pw))}
	if !isLoopbackHost(f.host) {
		return f, fmt.Errorf("integration fixture must be a loopback address")
	}
	return f, nil
}

func TestMain(m *testing.M) {
	if mode := os.Getenv("BUDGET_IT_CHILD"); mode != "" {
		os.Exit(runChild(mode))
	}
	theFixture, fixtureErr = loadFixture()
	code := m.Run()
	if fixtureErr == nil {
		if err := leakCheck(); err != nil {
			fmt.Fprintln(os.Stderr, "LEAK:", err)
			code = 1
		} else {
			// Positive proof for the harness: every owned helper was collected and no budget backend remains.
			fmt.Fprintln(os.Stderr, "BUDGET-IT-COLLECTED: helpers=all backends=0")
		}
	}
	os.Exit(code)
}

func mustFixture(t *testing.T) fixture {
	t.Helper()
	if fixtureErr != nil {
		t.Fatalf("integration fixture missing: %v", fixtureErr)
	}
	return theFixture
}

func TestBudgetITFixtureIsPresent(t *testing.T) { mustFixture(t) }

func rnd(n int) string {
	b := make([]byte, n)
	if _, err := rand.Read(b); err != nil {
		panic(err)
	}
	return hex.EncodeToString(b)
}

func (f fixture) conn(db, user, pass string) Connection {
	return Connection{Host: f.host, Port: f.port, Database: db, User: user, Password: pass, loopbackPlain: true}
}

func connectPG(ctx context.Context, c Connection) (*pgx.Conn, error) {
	cc, err := c.connConfig()
	if err != nil {
		return nil, err
	}
	return pgx.ConnectConfig(ctx, cc)
}

// leakCheck proves every runtime pool and owned child was collected: no budget backend remains.
func leakCheck() error {
	childMu.Lock()
	for _, c := range childList {
		if !c.waited.Load() {
			childMu.Unlock()
			return fmt.Errorf("an owned test child was not collected")
		}
	}
	childMu.Unlock()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	conn, err := connectPG(ctx, theFixture.conn("postgres", theFixture.adminUser, theFixture.adminPass))
	if err != nil {
		return fmt.Errorf("leak check could not connect")
	}
	defer conn.Close(ctx)
	for i := 0; i < 100; i++ {
		var n int
		if err := conn.QueryRow(ctx, `SELECT count(*) FROM pg_stat_activity WHERE application_name = 'agentplane-budget'`).Scan(&n); err != nil {
			return fmt.Errorf("leak check query failed")
		}
		if n == 0 {
			return nil
		}
		time.Sleep(100 * time.Millisecond)
	}
	return fmt.Errorf("runtime budget connections remain open")
}

// ledger is one isolated database with its own roles.
type ledger struct {
	t                  *testing.T
	fx                 fixture
	db                 string
	owner, ownerPW     string
	runtime, runtimePW string
	suffix             string
	admin              *pgx.Conn
}

func newLedgerUnmigrated(t *testing.T) *ledger {
	t.Helper()
	fx := mustFixture(t)
	l := &ledger{t: t, fx: fx, suffix: rnd(5)}
	l.db, l.owner, l.runtime = "bud_"+l.suffix, "bo_"+l.suffix, "br_"+l.suffix
	l.ownerPW, l.runtimePW = rnd(12), rnd(12)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	boot, err := connectPG(ctx, fx.conn("postgres", fx.adminUser, fx.adminPass))
	if err != nil {
		t.Fatalf("fixture admin connection failed")
	}
	// Register cleanup BEFORE anything is created.
	t.Cleanup(func() {
		cctx, ccancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer ccancel()
		if l.admin != nil {
			_ = l.admin.Close(cctx)
		}
		c, err := connectPG(cctx, fx.conn("postgres", fx.adminUser, fx.adminPass))
		if err != nil {
			t.Errorf("cleanup connection failed")
			return
		}
		defer c.Close(cctx)
		_, _ = c.Exec(cctx, `DROP DATABASE IF EXISTS `+l.db+` WITH (FORCE)`)
		for _, r := range l.extraRoles() {
			_, _ = c.Exec(cctx, `DROP ROLE IF EXISTS `+r)
		}
	})
	defer boot.Close(ctx)
	for _, s := range []string{
		fmt.Sprintf(`CREATE ROLE %s LOGIN PASSWORD '%s' NOSUPERUSER NOCREATEDB NOCREATEROLE`, l.owner, l.ownerPW),
		fmt.Sprintf(`CREATE ROLE %s LOGIN PASSWORD '%s' NOSUPERUSER NOCREATEDB NOCREATEROLE`, l.runtime, l.runtimePW),
		fmt.Sprintf(`CREATE DATABASE %s OWNER %s`, l.db, l.owner),
		fmt.Sprintf(`REVOKE CONNECT ON DATABASE %s FROM PUBLIC`, l.db),
		fmt.Sprintf(`GRANT CONNECT ON DATABASE %s TO %s`, l.db, l.runtime),
	} {
		if _, err := boot.Exec(ctx, s); err != nil {
			t.Fatalf("fixture setup failed: %v", err)
		}
	}
	l.admin, err = connectPG(ctx, fx.conn(l.db, fx.adminUser, fx.adminPass))
	if err != nil {
		t.Fatalf("fixture database connection failed")
	}
	return l
}

// extraRoles are the independent audit, elevated and member roles a test may create (dropped on cleanup).
func (l *ledger) extraRoles() []string {
	return []string{l.runtime, l.owner, "ba_" + l.suffix, "su_" + l.suffix, "cd_" + l.suffix, "mem_" + l.suffix}
}

func (l *ledger) ownerConn() Connection {
	return l.fx.conn(l.db, l.owner, l.ownerPW)
}

func (l *ledger) runtimeConn() Connection {
	return l.fx.conn(l.db, l.runtime, l.runtimePW)
}

func (l *ledger) migrate() error {
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	return Migrate(ctx, OwnerConfig{Connection: l.ownerConn(), RuntimeRole: l.runtime})
}

func newLedger(t *testing.T) *ledger {
	t.Helper()
	l := newLedgerUnmigrated(t)
	if err := l.migrate(); err != nil {
		t.Fatalf("migration failed: %v", err)
	}
	return l
}

// open opens a runtime store with an independent pool (a separate client).
func (l *ledger) open(mod ...func(*hooks)) *Store {
	l.t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	s, err := Open(ctx, Config{Connection: l.runtimeConn(), MaxConns: 4})
	if err != nil {
		l.t.Fatalf("open runtime store: %v", err)
	}
	for _, m := range mod {
		m(&s.h)
	}
	l.t.Cleanup(s.Close)
	return s
}

func (l *ledger) exec(sql string, args ...any) {
	l.t.Helper()
	if _, err := l.admin.Exec(context.Background(), sql, args...); err != nil {
		l.t.Fatalf("admin exec failed: %v\n%s", err, sql)
	}
}

func (l *ledger) int(sql string, args ...any) int64 {
	l.t.Helper()
	var n int64
	if err := l.admin.QueryRow(context.Background(), sql, args...).Scan(&n); err != nil {
		l.t.Fatalf("admin query failed: %v\n%s", err, sql)
	}
	return n
}

func (l *ledger) text(sql string, args ...any) string {
	l.t.Helper()
	var s *string
	if err := l.admin.QueryRow(context.Background(), sql, args...).Scan(&s); err != nil {
		l.t.Fatalf("admin query failed: %v\n%s", err, sql)
	}
	if s == nil {
		return ""
	}
	return *s
}

// tenantWin and agentWin read the SQL counters directly, independent of any API return value.
func (l *ledger) tenantWin(tenant string, day time.Time) (used, reserved int64) {
	l.t.Helper()
	err := l.admin.QueryRow(context.Background(),
		`SELECT used, reserved FROM budget.tenant_window WHERE tenant_uid = $1 AND day = $2`, tenant, day).Scan(&used, &reserved)
	if err != nil && err != pgx.ErrNoRows {
		l.t.Fatalf("tenant window read: %v", err)
	}
	return
}

func (l *ledger) agentWin(tenant, agent string, day time.Time) (used, reserved int64) {
	l.t.Helper()
	err := l.admin.QueryRow(context.Background(),
		`SELECT used, reserved FROM budget.agent_window WHERE tenant_uid = $1 AND agent_uid = $2 AND day = $3`, tenant, agent, day).Scan(&used, &reserved)
	if err != nil && err != pgx.ErrNoRows {
		l.t.Fatalf("agent window read: %v", err)
	}
	return
}

func (l *ledger) slot(tenant, agent string) string {
	return l.text(`SELECT max(slot_reservation_id) FROM budget.agent_guard WHERE tenant_uid = $1 AND agent_uid = $2`, tenant, agent)
}

func (l *ledger) resCount() int64 { return l.int(`SELECT count(*) FROM budget.reservation`) }

func (l *ledger) resState(id string) (state, outcome string, charge, epoch int64) {
	l.t.Helper()
	var o *string
	var c *int64
	err := l.admin.QueryRow(context.Background(), `SELECT state, outcome, charge, epoch FROM budget.reservation WHERE id = $1`, id).Scan(&state, &o, &c, &epoch)
	if err != nil {
		l.t.Fatalf("reservation %s read: %v", id, err)
	}
	if o != nil {
		outcome = *o
	}
	if c != nil {
		charge = *c
	}
	return
}

// dbNow reads the database clock through the admin connection.
func (l *ledger) dbNow() time.Time {
	l.t.Helper()
	var t time.Time
	if err := l.admin.QueryRow(context.Background(), `SELECT clock_timestamp()`).Scan(&t); err != nil {
		l.t.Fatalf("clock read: %v", err)
	}
	return t
}

// ---- request builders -------------------------------------------------------------------------

type rq struct {
	id, tenant, agent, model string
	h, tcap, acap            int64
	tgen, agen               int64
	horizon                  time.Duration
}

func newRq(id, agent string) rq {
	return rq{id: id, tenant: "tenant-a", agent: agent, model: "model-m1", h: 100, tcap: 10_000, acap: 5_000, tgen: 1, agen: 1}
}

func (r rq) req() ReserveRequest {
	return ReserveRequest{ID: r.id, Principal: Principal{TenantUID: r.tenant, AgentUID: r.agent, TenantGeneration: r.tgen, AgentGeneration: r.agen,
		TenantCap: r.tcap, AgentCap: r.acap}, Model: ModelPolicy{ID: r.model, H: r.h, ExecutionHorizon: r.horizon}}
}

func ctxT() (context.Context, context.CancelFunc) {
	return context.WithTimeout(context.Background(), 15*time.Second)
}

func mustReserve(t *testing.T, s *Store, r rq) *Reservation {
	t.Helper()
	ctx, cancel := ctxT()
	defer cancel()
	res, err := s.Reserve(ctx, r.req())
	if err != nil {
		t.Fatalf("reserve %s: %v", r.id, err)
	}
	return res
}

func mustMark(t *testing.T, s *Store, res *Reservation) {
	t.Helper()
	ctx, cancel := ctxT()
	defer cancel()
	if _, err := s.MarkForwarding(ctx, res.ID, res.Epoch); err != nil {
		t.Fatalf("mark %s: %v", res.ID, err)
	}
}

func wantKind(t *testing.T, err error, k Kind) *Error {
	t.Helper()
	var be *Error
	if err == nil || !errors.As(err, &be) || be.Kind != k {
		t.Fatalf("want kind %d, got %v", k, err)
	}
	return be
}

// tclock is a shared test clock seam: real database time plus an offset, or a fixed instant.
type tclock struct {
	off   atomic.Int64
	fixed atomic.Pointer[time.Time]
}

func (c *tclock) adjust(t time.Time) time.Time {
	if f := c.fixed.Load(); f != nil {
		return *f
	}
	return t.Add(time.Duration(c.off.Load()))
}

func (c *tclock) install(h *hooks) { h.adjustClock = c.adjust }

// ---- child processes (directly owned, registered, collected) --------------------------------------

type childProc struct {
	cmd    *exec.Cmd
	stdin  interface{ Close() error }
	out    *bufio.Reader
	waited atomic.Bool
}

// startChild runs this same test binary in child mode. The child performs one ledger operation against
// the same database through its own runtime pool and either exits abruptly or blocks until killed.
func (l *ledger) startChild(mode string, extra map[string]string) *childProc {
	l.t.Helper()
	cmd := exec.Command(os.Args[0])
	env := []string{"BUDGET_IT_CHILD=" + mode, "BUDGET_IT_HOST=" + l.fx.host, "BUDGET_IT_PORT=" + strconv.Itoa(int(l.fx.port)),
		"BUDGET_IT_DB=" + l.db, "BUDGET_IT_USER=" + l.runtime, "BUDGET_IT_PASS=" + l.runtimePW}
	for k, v := range extra {
		env = append(env, "BUDGET_IT_"+k+"="+v)
	}
	cmd.Env = env
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		l.t.Fatalf("child pipe: %v", err)
	}
	stdin, err := cmd.StdinPipe()
	if err != nil {
		l.t.Fatalf("child pipe: %v", err)
	}
	cp := &childProc{cmd: cmd, stdin: stdin, out: bufio.NewReader(stdout)}
	childMu.Lock()
	childList = append(childList, cp)
	childMu.Unlock()
	if err := cmd.Start(); err != nil {
		cp.waited.Store(true)
		l.t.Fatalf("child start: %v", err)
	}
	l.t.Cleanup(func() { cp.collect() })
	return cp
}

// collect kills (only this owned child) if needed and waits for it exactly once.
func (c *childProc) collect() {
	if c.waited.Load() {
		return
	}
	_ = c.stdin.Close()
	_ = c.cmd.Process.Kill()
	_ = c.cmd.Wait()
	c.waited.Store(true)
}

// line reads one output line with a deadline.
func (c *childProc) line(t *testing.T) string {
	t.Helper()
	type res struct {
		s   string
		err error
	}
	ch := make(chan res, 1)
	go func() { s, err := c.out.ReadString('\n'); ch <- res{strings.TrimSpace(s), err} }()
	select {
	case r := <-ch:
		if r.err != nil {
			t.Fatalf("child output ended: %v", r.err)
		}
		return r.s
	case <-time.After(15 * time.Second):
		t.Fatalf("child produced no output")
	}
	return ""
}

// wait collects a child that is expected to exit by itself.
func (c *childProc) wait(t *testing.T) {
	t.Helper()
	done := make(chan struct{})
	go func() { _ = c.cmd.Wait(); close(done) }()
	select {
	case <-done:
		c.waited.Store(true)
	case <-time.After(15 * time.Second):
		t.Fatalf("child did not exit")
	}
}

// kill is SIGKILL of this exact owned child, then collection.
func (c *childProc) kill() {
	_ = c.cmd.Process.Kill()
	_ = c.cmd.Wait()
	c.waited.Store(true)
}

func runChild(mode string) int {
	e := func(k string) string { return os.Getenv("BUDGET_IT_" + k) }
	port, _ := strconv.ParseUint(e("PORT"), 10, 16)
	conn := Connection{Host: e("HOST"), Port: uint16(port), Database: e("DB"), User: e("USER"), Password: e("PASS"), loopbackPlain: true}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	s, err := Open(ctx, Config{Connection: conn, MaxConns: 2})
	if err != nil {
		fmt.Println("ERR open")
		return 2
	}
	if ms, _ := strconv.Atoi(e("LEASE_MS")); ms > 0 {
		s.h.lease = time.Duration(ms) * time.Millisecond
	}
	h, _ := strconv.ParseInt(e("H"), 10, 64)
	r := rq{id: e("ID"), tenant: e("TENANT"), agent: e("AGENT"), model: e("MODEL"), h: h, tcap: 10_000, acap: 5_000, tgen: 1, agen: 1}
	res, err := s.Reserve(ctx, r.req())
	if err != nil {
		fmt.Println("ERR reserve", KindOf(err))
		return 3
	}
	if mode != "reserve" {
		if _, err := s.MarkForwarding(ctx, res.ID, res.Epoch); err != nil {
			fmt.Println("ERR mark", KindOf(err))
			return 4
		}
	}
	fmt.Printf("OK %d\n", res.Epoch)
	if mode == "hold" {
		_, _ = bufio.NewReader(os.Stdin).ReadString('\n') // blocks until the parent closes or kills us
	}
	os.Exit(0) // abrupt: no pool close, no deferred cleanup
	return 0
}
