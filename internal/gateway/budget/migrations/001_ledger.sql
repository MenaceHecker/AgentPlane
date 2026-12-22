-- P2-T3 budget ledger, version 1. Applied by the migration owner only, in one transaction.
-- Every identifier is fixed and in the budget schema. No function is created, so the runtime role
-- cannot replace SQL it depends on.

CREATE SCHEMA budget;
REVOKE ALL ON SCHEMA budget FROM PUBLIC;

CREATE TABLE budget.schema_version (
    version integer PRIMARY KEY CHECK (version > 0)
);

CREATE TABLE budget.model_policy (
    model_id        text PRIMARY KEY CHECK (model_id ~ '^[A-Za-z0-9._:-]{1,128}$'),
    h               bigint NOT NULL CHECK (h > 0),
    exec_horizon_ms bigint NOT NULL DEFAULT 0 CHECK (exec_horizon_ms >= 0),
    quarantined     boolean NOT NULL DEFAULT false
);

CREATE TABLE budget.tenant_guard (
    tenant_uid text PRIMARY KEY CHECK (tenant_uid ~ '^[A-Za-z0-9._:-]{1,128}$'),
    generation bigint NOT NULL CHECK (generation > 0),
    cap        bigint NOT NULL CHECK (cap >= 0),
    frozen     boolean NOT NULL DEFAULT false
);

CREATE TABLE budget.agent_guard (
    tenant_uid          text NOT NULL REFERENCES budget.tenant_guard (tenant_uid),
    agent_uid           text NOT NULL CHECK (agent_uid ~ '^[A-Za-z0-9._:-]{1,128}$'),
    generation          bigint NOT NULL CHECK (generation > 0),
    cap                 bigint NOT NULL CHECK (cap >= 0),
    frozen              boolean NOT NULL DEFAULT false,
    slot_reservation_id text,
    PRIMARY KEY (tenant_uid, agent_uid)
);

CREATE TABLE budget.tenant_window (
    tenant_uid text NOT NULL REFERENCES budget.tenant_guard (tenant_uid),
    day        date NOT NULL,
    used       bigint NOT NULL DEFAULT 0 CHECK (used >= 0),
    reserved   bigint NOT NULL DEFAULT 0 CHECK (reserved >= 0),
    PRIMARY KEY (tenant_uid, day)
);

CREATE TABLE budget.agent_window (
    tenant_uid text NOT NULL,
    agent_uid  text NOT NULL,
    day        date NOT NULL,
    used       bigint NOT NULL DEFAULT 0 CHECK (used >= 0),
    reserved   bigint NOT NULL DEFAULT 0 CHECK (reserved >= 0),
    PRIMARY KEY (tenant_uid, agent_uid, day),
    FOREIGN KEY (tenant_uid, agent_uid) REFERENCES budget.agent_guard (tenant_uid, agent_uid)
);

CREATE TABLE budget.reservation (
    id                text PRIMARY KEY CHECK (id ~ '^[A-Za-z0-9._:-]{1,128}$'),
    tenant_uid        text NOT NULL,
    agent_uid         text NOT NULL,
    model_id          text NOT NULL REFERENCES budget.model_policy (model_id),
    day               date NOT NULL,
    reserved          bigint NOT NULL CHECK (reserved > 0),
    input_hash        text NOT NULL,
    state             text NOT NULL CHECK (state IN ('reserved', 'settled', 'unresolved')),
    epoch             bigint NOT NULL CHECK (epoch > 0),
    lease_expires     timestamptz NOT NULL,
    forward_marked    boolean NOT NULL DEFAULT false,
    forward_marked_at timestamptz,
    outcome           text CHECK (outcome IN ('usage', 'no_work', 'unknown', 'recovered_no_work', 'recovered_unknown')),
    charge            bigint CHECK (charge >= 0),
    settle_charge     bigint CHECK (settle_charge >= 0),
    settle_epoch      bigint,
    slot_released     boolean NOT NULL DEFAULT false,
    release_basis     text,
    correction_seq    bigint NOT NULL DEFAULT 0 CHECK (correction_seq >= 0),
    created_at        timestamptz NOT NULL,
    settled_at        timestamptz,
    FOREIGN KEY (tenant_uid, agent_uid) REFERENCES budget.agent_guard (tenant_uid, agent_uid),
    CHECK (state <> 'settled' OR (outcome IS NOT NULL AND charge IS NOT NULL AND settle_charge IS NOT NULL AND settle_epoch IS NOT NULL)),
    CHECK (NOT forward_marked OR forward_marked_at IS NOT NULL)
);

CREATE INDEX reservation_lease_idx ON budget.reservation (lease_expires) WHERE state = 'reserved';

CREATE TABLE budget.correction (
    reservation_id text NOT NULL REFERENCES budget.reservation (id),
    correction_id  text NOT NULL CHECK (correction_id ~ '^[A-Za-z0-9._:-]{1,128}$'),
    usage          bigint NOT NULL CHECK (usage >= 0),
    excess         bigint NOT NULL CHECK (excess >= 0),
    PRIMARY KEY (reservation_id, correction_id)
);

CREATE TABLE budget.obligation (
    key                  text PRIMARY KEY,
    reservation_id       text NOT NULL REFERENCES budget.reservation (id),
    kind                 text NOT NULL CHECK (kind IN ('completion', 'correction', 'violation')),
    seq                  bigint NOT NULL CHECK (seq >= 0),
    content              text NOT NULL,
    state                text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'acknowledged')),
    acknowledged_content text,
    UNIQUE (reservation_id, kind, seq)
);

INSERT INTO budget.schema_version (version) VALUES (1);
