package budget

import (
	"context"
	_ "embed"
	"fmt"
	"net"
	"regexp"
	"strings"

	"github.com/jackc/pgx/v5"
)

//go:embed migrations/001_ledger.sql
var ledgerSQL string

// SchemaVersion is the version the embedded migration installs.
const SchemaVersion = 1

// ledgerTables are the tables the runtime role may read and write (never DELETE or TRUNCATE).
var ledgerTables = []string{
	"model_policy", "tenant_guard", "agent_guard", "tenant_window", "agent_window",
	"reservation", "correction", "obligation",
}

// insertOnlyTables are immutable once written: the runtime role gets SELECT and INSERT, never UPDATE.
var insertOnlyTables = []string{"unresolved_charge"}

var roleNamePattern = regexp.MustCompile(`^[a-z][a-z0-9_]{0,62}$`)

// runtimeGrants returns the complete grant list for the runtime role. The role name is validated and
// quoted; nothing else is interpolated.
func runtimeGrants(role string) ([]string, error) {
	if !roleNamePattern.MatchString(role) {
		return nil, newErr(KindInvalid, "invalid runtime role name")
	}
	q := pgx.Identifier{role}.Sanitize()
	stmts := []string{"GRANT USAGE ON SCHEMA budget TO " + q, "GRANT SELECT ON budget.schema_version TO " + q}
	for _, t := range ledgerTables {
		stmts = append(stmts, fmt.Sprintf("GRANT SELECT, INSERT, UPDATE ON budget.%s TO %s", t, q))
	}
	for _, t := range insertOnlyTables {
		stmts = append(stmts, fmt.Sprintf("GRANT SELECT, INSERT ON budget.%s TO %s", t, q))
	}
	return stmts, nil
}

// OwnerConfig connects the migration owner. It is never accepted by Open.
type OwnerConfig struct {
	Connection
	// RuntimeRole receives the minimal grants; it must already exist.
	RuntimeRole string
}

// Migrate applies the ledger schema as the migration owner in a single transaction and grants the
// runtime role its minimal privileges. It refuses to run twice (a second run fails and changes nothing).
// The runtime constructor never calls it: there is no migration on connect.
func Migrate(ctx context.Context, cfg OwnerConfig) error {
	grants, err := runtimeGrants(cfg.RuntimeRole)
	if err != nil {
		return err
	}
	ctx, cancel := boundedContext(ctx)
	defer cancel()
	conn, err := connect(ctx, cfg.Connection)
	if err != nil {
		return err
	}
	defer closeConn(conn)
	tx, err := conn.Begin(ctx)
	if err != nil {
		return unavailable("migration could not start", err)
	}
	defer func() { _ = tx.Rollback(context.WithoutCancel(ctx)) }()
	if _, err := tx.Exec(ctx, "SELECT pg_advisory_xact_lock(7240301)"); err != nil {
		return unavailable("migration lock failed", err)
	}
	if _, err := tx.Exec(ctx, ledgerSQL); err != nil {
		return unavailable("migration failed", err)
	}
	for _, g := range grants {
		if _, err := tx.Exec(ctx, g); err != nil {
			return unavailable("migration grant failed", err)
		}
	}
	if err := tx.Commit(ctx); err != nil {
		return unavailable("migration commit failed", err)
	}
	return nil
}

// isLoopbackHost reports whether host is a loopback IP literal (names are never trusted for this).
func isLoopbackHost(host string) bool {
	ip := net.ParseIP(strings.Trim(host, "[]"))
	return ip != nil && ip.IsLoopback()
}
