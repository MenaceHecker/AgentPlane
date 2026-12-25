package budget

import (
	"context"
	"errors"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Connection is an explicit database connection description. There is no ambient discovery, no DSN
// string input and no fallback host. A non-loopback host requires a CA file and full verification.
type Connection struct {
	Host      string
	Port      uint16
	Database  string
	User      string
	Password  string
	TLSCAFile string

	// loopbackPlain permits an unencrypted loopback connection. Only in-package tests can set it.
	loopbackPlain bool
}

// Config configures the runtime store. It never carries migration-owner authority: Open refuses an
// elevated or owner role after connecting.
type Config struct {
	Connection
	MaxConns int32
}

// hooks are private test seams. They are nil in production.
type hooks struct {
	// afterCommit runs after a COMMIT really succeeded and may return an error to simulate a lost
	// acknowledgement.
	afterCommit func(op string) error
	// adjustClock maps the database clock to a test clock for every decision.
	adjustClock func(time.Time) time.Time
	// lease overrides LeaseDuration.
	lease time.Duration
	// afterLocks runs after the guard locks of an operation are held (to prove clock/lock ordering).
	afterLocks func(op string)
}

// Store is the runtime ledger client.
type Store struct {
	pool *pgxpool.Pool
	h    hooks
}

func quoteKV(v string) string {
	return "'" + strings.NewReplacer(`\`, `\\`, `'`, `\'`).Replace(v) + "'"
}

func (c Connection) validate() error {
	switch {
	case c.Host == "" || strings.ContainsAny(c.Host, ", \t\r\n"):
		return newErr(KindInvalid, "invalid database host")
	case c.Port == 0:
		return newErr(KindInvalid, "invalid database port")
	case c.Database == "" || c.User == "":
		return newErr(KindInvalid, "database and user are required")
	case c.Password == "":
		// A missing password would let the driver consult ambient password files.
		return newErr(KindInvalid, "password is required")
	}
	if c.loopbackPlain {
		if !isLoopbackHost(c.Host) {
			return newErr(KindInvalid, "unencrypted connections are loopback-only")
		}
		return nil
	}
	if c.TLSCAFile == "" {
		return newErr(KindInvalid, "verified TLS requires a CA file")
	}
	return nil
}

// isolatedServiceName names the section of a private, otherwise empty service file that replaces any
// PGSERVICE/PGSERVICEFILE selection. pgx cannot be told to ignore PG* variables, but explicit
// connection-string keys outrank them, so every environment-overridable key is pinned here.
const isolatedServiceName = "agentplane-budget"

// isolatedConnString renders every setting pgx would otherwise take from PG* environment variables,
// ~/.pg_service.conf, ~/.pgpass or ~/.postgresql, so none of them can influence the connection. The returned
// cleanup removes the private service file and must be called after parsing.
func (c Connection) isolatedConnString() (string, func(), error) {
	f, err := os.CreateTemp("", "agentplane-budget-svc-*")
	if err != nil {
		return "", nil, newErr(KindInvalid, "invalid database configuration")
	}
	name := f.Name()
	cleanup := func() { _ = os.Remove(name) }
	if _, err := f.WriteString("[" + isolatedServiceName + "]\n"); err != nil {
		_ = f.Close()
		cleanup()
		return "", nil, newErr(KindInvalid, "invalid database configuration")
	}
	if err := f.Close(); err != nil {
		cleanup()
		return "", nil, newErr(KindInvalid, "invalid database configuration")
	}
	kv := []string{
		"host=" + quoteKV(c.Host), "port=" + strconv.Itoa(int(c.Port)), "user=" + quoteKV(c.User),
		"password=" + quoteKV(c.Password), "dbname=" + quoteKV(c.Database),
		"connect_timeout=2", "application_name=agentplane-budget",
		"service=" + isolatedServiceName, "servicefile=" + quoteKV(name), "passfile=" + quoteKV(name),
		"sslcertmode=disable", "sslcert=''", "sslkey=''", "sslpassword=''", "sslsni=1", "sslnegotiation=postgres",
		"target_session_attrs=any", "min_protocol_version=3.0", "max_protocol_version=3.0",
		"channel_binding=prefer", "require_auth=''", "options=''", "timezone=UTC",
	}
	if c.loopbackPlain {
		kv = append(kv, "sslmode=disable", "sslrootcert=''")
	} else {
		kv = append(kv, "sslmode=verify-full", "sslrootcert="+quoteKV(c.TLSCAFile))
	}
	return strings.Join(kv, " "), cleanup, nil
}

// harden applies the fixed post-parse settings shared by single connections and the pool.
func harden(cc *pgx.ConnConfig) {
	cc.Fallbacks = nil
	cc.RuntimeParams = map[string]string{"application_name": "agentplane-budget"}
	cc.ConnectTimeout = OperationTimeout
}

// connConfig builds the pgx configuration from explicit fields only.
func (c Connection) connConfig() (*pgx.ConnConfig, error) {
	if err := c.validate(); err != nil {
		return nil, err
	}
	dsn, cleanup, err := c.isolatedConnString()
	if err != nil {
		return nil, err
	}
	defer cleanup()
	cc, err := pgx.ParseConfig(dsn)
	if err != nil {
		return nil, newErr(KindInvalid, "invalid database configuration")
	}
	harden(cc)
	return cc, nil
}

// poolConfig builds the pool configuration from the same isolated settings; pgxpool.ParseConfig("") would
// consult the environment again.
func (c Connection) poolConfig(maxConns int32) (*pgxpool.Config, error) {
	if err := c.validate(); err != nil {
		return nil, err
	}
	dsn, cleanup, err := c.isolatedConnString()
	if err != nil {
		return nil, err
	}
	defer cleanup()
	pc, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		return nil, newErr(KindInvalid, "invalid database configuration")
	}
	harden(pc.ConnConfig)
	pc.MaxConns = maxConns
	if pc.MaxConns <= 0 {
		pc.MaxConns = 8
	}
	pc.MinConns = 0
	pc.MaxConnLifetime = 30 * time.Minute
	return pc, nil
}

func connect(ctx context.Context, c Connection) (*pgx.Conn, error) {
	cc, err := c.connConfig()
	if err != nil {
		return nil, err
	}
	conn, err := pgx.ConnectConfig(ctx, cc)
	if err != nil {
		return nil, unavailable("database connection failed", err)
	}
	return conn, nil
}

func closeConn(c *pgx.Conn) {
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	_ = c.Close(ctx)
}

// boundedContext applies the 2-second whole-operation bound, or the caller's earlier deadline.
func boundedContext(ctx context.Context) (context.Context, context.CancelFunc) {
	return context.WithTimeout(ctx, OperationTimeout)
}

const roleCheckSQL = `
SELECT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls),
       has_schema_privilege(current_user, 'budget', 'CREATE'),
       has_database_privilege(current_user, current_database(), 'CREATE'),
       COALESCE(pg_has_role(current_user, (SELECT nspowner FROM pg_namespace WHERE nspname = 'budget'), 'USAGE'), false),
       COALESCE((SELECT bool_or(has_table_privilege(current_user, format('%I.%I', schemaname, tablename), 'DELETE')
                             OR has_table_privilege(current_user, format('%I.%I', schemaname, tablename), 'TRUNCATE'))
                 FROM pg_tables WHERE schemaname = 'budget'), false),
       EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'budget')
FROM pg_roles r WHERE r.rolname = current_user`

// Open connects the runtime store and refuses an elevated, migration-owner or over-privileged role.
// It performs no migration and no ambient discovery.
func Open(ctx context.Context, cfg Config) (*Store, error) {
	pc, err := cfg.poolConfig(cfg.MaxConns)
	if err != nil {
		return nil, err
	}
	ctx, cancel := boundedContext(ctx)
	defer cancel()
	pool, err := pgxpool.NewWithConfig(ctx, pc)
	if err != nil {
		return nil, unavailable("database pool failed", err)
	}
	s := &Store{pool: pool}
	if err := s.refuseElevated(ctx); err != nil {
		pool.Close()
		return nil, err
	}
	return s, nil
}

func (s *Store) refuseElevated(ctx context.Context) error {
	var elevated, schemaCreate, dbCreate, ownerMember, canDelete, schemaExists bool
	err := s.pool.QueryRow(ctx, roleCheckSQL).Scan(&elevated, &schemaCreate, &dbCreate, &ownerMember, &canDelete, &schemaExists)
	if err != nil {
		return unavailable("role check failed", err)
	}
	if !schemaExists {
		return unavailable("ledger schema is not installed", nil)
	}
	if elevated || schemaCreate || dbCreate || ownerMember || canDelete {
		return newErr(KindInvalid, "database role is not the restricted budget runtime role")
	}
	return nil
}

// Close releases every pooled connection.
func (s *Store) Close() { s.pool.Close() }

// commitThenErr makes inTx commit the transaction's writes and then return err (a refusal that must
// still persist a configuration observation, a freeze or an obligation).
type commitThenErr struct{ err error }

func (c *commitThenErr) Error() string { return c.err.Error() }

func (s *Store) leaseDuration() time.Duration {
	if s.h.lease > 0 {
		return s.h.lease
	}
	return LeaseDuration
}

// now reads the authoritative database clock; tests may map it through a private seam.
func (s *Store) now(ctx context.Context, tx pgx.Tx) (time.Time, error) {
	var t time.Time
	if err := tx.QueryRow(ctx, "SELECT clock_timestamp()").Scan(&t); err != nil {
		return time.Time{}, wrapStorage(err)
	}
	if s.h.adjustClock != nil {
		t = s.h.adjustClock(t)
	}
	return t, nil
}

// wrapStorage converts any driver error into a fixed Error.
func wrapStorage(err error) error {
	var be *Error
	if errors.As(err, &be) {
		return err
	}
	var pg *pgconn.PgError
	switch {
	case errors.Is(err, context.DeadlineExceeded):
		return unavailable("storage operation timed out", err)
	case errors.Is(err, context.Canceled):
		return unavailable("storage operation canceled", err)
	case errors.As(err, &pg) && pg.Code == "55P03":
		return unavailable("storage lock timeout", nil)
	case errors.As(err, &pg) && pg.Code == "40P01":
		return unavailable("storage deadlock", nil)
	case errors.As(err, &pg) && pg.Code == "23514":
		return unavailable("ledger state violates a constraint", nil)
	case errors.As(err, &pg) && pg.Code == "42501":
		return unavailable("storage permission denied", nil)
	}
	return unavailable("storage operation failed", nil)
}

// commitAmbiguous reports whether a COMMIT error leaves the outcome unknown. Only the server's own
// "commit turned into rollback" answer is definite; every other failure may have been applied.
func commitAmbiguous(err error) bool {
	return err != nil && !errors.Is(err, pgx.ErrTxCommitRollback)
}

// inTx runs fn in one READ COMMITTED transaction under the 2-second bound. A refusal wrapped in
// commitThenErr is committed and then returned. A failed or lost COMMIT is reported as ambiguous.
func (s *Store) inTx(ctx context.Context, op string, fn func(ctx context.Context, tx pgx.Tx) error) (err error) {
	ctx, cancel := boundedContext(ctx)
	defer cancel()
	tx, err := s.pool.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.ReadCommitted})
	if err != nil {
		return wrapStorage(err)
	}
	done := false
	defer func() {
		if !done {
			rb, cancel := context.WithTimeout(context.WithoutCancel(ctx), time.Second)
			defer cancel()
			_ = tx.Rollback(rb)
		}
	}()
	if _, err := tx.Exec(ctx, "SET LOCAL lock_timeout = '1500ms'"); err != nil {
		return wrapStorage(err)
	}
	fnErr := fn(ctx, tx)
	var after error
	if fnErr != nil {
		var cte *commitThenErr
		if !errors.As(fnErr, &cte) {
			return wrapStorage(fnErr)
		}
		after = cte.err
	}
	done = true
	if cerr := tx.Commit(ctx); cerr != nil {
		e := wrapStorage(cerr)
		if be, ok := e.(*Error); ok {
			be.Ambiguous = commitAmbiguous(cerr)
			if be.Ambiguous {
				be.msg = "commit outcome unknown"
			}
		}
		return e
	}
	if s.h.afterCommit != nil {
		if herr := s.h.afterCommit(op); herr != nil {
			e := unavailable("commit outcome unknown", herr)
			e.Ambiguous = true
			return e
		}
	}
	return after
}
