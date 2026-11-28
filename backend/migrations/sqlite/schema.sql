-- Consolidated SQLite schema for the desktop build (DATABASE_BACKEND=sqlite).
-- Translated directly from the real live Postgres schema (pg_dump --schema-only
-- against the actual running local-prod database, not hand-traced through the
-- 18 incremental Postgres migrations -- the live schema is the real end-state,
-- migrations could have added/altered/dropped things along the way).
--
-- Translation rules applied throughout:
--   uuid                        -> TEXT (app already generates UUIDs in Python
--                                  for most inserts; DEFAULT (gen_random_uuid())
--                                  covers the few places that rely on a DB-side
--                                  default -- see sqlite.py's registered function)
--   jsonb                       -> TEXT (JSON string; app already does
--                                  json.dumps/json.loads at the call sites for
--                                  jsonb params, since asyncpg needs that too)
--   boolean                     -> INTEGER (0/1)
--   text[]                      -> TEXT (JSON array string)
--   vector(1024)                -> TEXT (JSON array of floats; similarity search
--                                  done in Python at query time for the one real,
--                                  tested vector path -- knowledge_items -- see
--                                  document_retrieval.py's backend branch.
--                                  Deliberately NOT sqlite-vec: that needs a
--                                  compiled native extension loaded at runtime,
--                                  real packaging complexity for an Electron-
--                                  bundled Python environment, for a workload
--                                  (one user's personal knowledge base, realistically
--                                  hundreds to low-thousands of rows) where a
--                                  brute-force Python cosine pass is fast enough
--                                  and has zero extra dependency.)
--   timestamp with time zone    -> TEXT (ISO8601 string, datetime('now') default)
--   date                        -> TEXT
--   numeric(p,s), real          -> REAL
--   CHECK (x = ANY (ARRAY[...])) -> CHECK (x IN (...))
--   Postgres GIN/ivfflat indexes (full-text search, vector index) -> dropped.
--   docs_fts_idx/knowledge_fts (full-text search on an unused/dead `docs`
--   table and on knowledge_items) aren't in any real, currently-exercised
--   query path this whole project -- knowledge retrieval goes through
--   document_retrieval.py's embedding similarity, not FTS. Not translating
--   a feature nothing calls.
--
-- PRAGMA foreign_keys must be turned ON by the connection layer (sqlite.py) --
-- SQLite ignores FK constraints by default unless a session explicitly enables
-- them, unlike Postgres where they're always enforced.

CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    name TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    description TEXT,
    onboarding_step INTEGER NOT NULL DEFAULT 0,
    plan TEXT,
    plan_updated_at TEXT,
    onboarding_completed_at TEXT,
    last_digest_sent_at TEXT
);
CREATE INDEX IF NOT EXISTS workspaces_digest_idx ON workspaces (last_digest_sent_at);

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    email TEXT NOT NULL UNIQUE,
    workspace_id TEXT REFERENCES workspaces(id),
    role TEXT DEFAULT 'owner',
    preferences TEXT DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now')),
    password_hash TEXT,
    display_name TEXT,
    avatar_color TEXT DEFAULT '#E8231F',
    email_verified INTEGER NOT NULL DEFAULT 0,
    deleted_at TEXT,
    terms_accepted_at TEXT
);

CREATE TABLE IF NOT EXISTS workspace_members (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT REFERENCES workspaces(id),
    user_id TEXT REFERENCES users(id),
    role TEXT NOT NULL DEFAULT 'member',
    joined_at TEXT DEFAULT (datetime('now')),
    UNIQUE (workspace_id, user_id)
);
CREATE INDEX IF NOT EXISTS workspace_members_user_idx ON workspace_members (user_id);
CREATE INDEX IF NOT EXISTS workspace_members_ws_idx ON workspace_members (workspace_id);

CREATE TABLE IF NOT EXISTS workspace_invitations (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT REFERENCES workspaces(id),
    invited_by TEXT REFERENCES users(id),
    email TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    token TEXT NOT NULL UNIQUE DEFAULT (gen_random_hex_token(24)),
    accepted INTEGER DEFAULT 0,
    expires_at TEXT DEFAULT (datetime('now', '+7 days')),
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS email_verification_tokens (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token TEXT NOT NULL UNIQUE DEFAULT (gen_random_hex_token(32)),
    expires_at TEXT NOT NULL DEFAULT (datetime('now', '+24 hours')),
    used INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_email_verification_token ON email_verification_tokens (token);

CREATE TABLE IF NOT EXISTS password_reset_tokens (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    user_id TEXT NOT NULL REFERENCES users(id),
    token TEXT NOT NULL UNIQUE DEFAULT (gen_random_hex_token(32)),
    expires_at TEXT NOT NULL DEFAULT (datetime('now', '+1 hours')),
    used INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_password_reset_token ON password_reset_tokens (token);

CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    price_monthly INTEGER NOT NULL DEFAULT 0,
    price_yearly INTEGER NOT NULL DEFAULT 0,
    limits TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL UNIQUE,
    plan_id TEXT NOT NULL DEFAULT 'spark',
    status TEXT NOT NULL DEFAULT 'active',
    billing_cycle TEXT NOT NULL DEFAULT 'monthly',
    stripe_customer_id TEXT,
    stripe_subscription_id TEXT,
    current_period_start TEXT NOT NULL DEFAULT (datetime('now')),
    current_period_end TEXT NOT NULL DEFAULT (datetime('now', '+30 days')),
    canceled_at TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS usage_tracking (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL,
    period_start TEXT NOT NULL,
    copilot_messages INTEGER NOT NULL DEFAULT 0,
    agent_runs INTEGER NOT NULL DEFAULT 0,
    forge_operations INTEGER NOT NULL DEFAULT 0,
    pipeline_runs INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (workspace_id, period_start)
);
CREATE INDEX IF NOT EXISTS usage_tracking_ws_period_idx ON usage_tracking (workspace_id, period_start DESC);

CREATE TABLE IF NOT EXISTS ventures (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL,
    name TEXT NOT NULL,
    slug TEXT,
    owner_id TEXT,
    h3ros_vertical_tag TEXT,
    status TEXT DEFAULT 'active',
    description TEXT,
    metadata TEXT DEFAULT '{}',
    deleted_at TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (workspace_id, slug)
);
CREATE INDEX IF NOT EXISTS ventures_owner_idx ON ventures (owner_id);
CREATE INDEX IF NOT EXISTS ventures_workspace_idx ON ventures (workspace_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT,
    user_id TEXT,
    title TEXT NOT NULL,
    plan TEXT,
    status TEXT DEFAULT 'active',
    embedding TEXT,
    metadata TEXT DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
    visibility TEXT NOT NULL DEFAULT 'private',
    clearance_level INTEGER NOT NULL DEFAULT 0,
    notes TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS projects_workspace_idx ON projects (workspace_id, created_at DESC);
-- Phase 7a: projects_touch (column backfill for pre-7a DBs is in sqlite.py)
-- Phase 7c: millisecond precision (not datetime('now')'s whole-second
-- truncation) -- cloud_sync's last-write-wins compares this against
-- Postgres's microsecond-precision NOW(); two edits in the same second
-- (a pull immediately followed by a local edit is a realistic case)
-- must still compare correctly. Retrofit for pre-7c DBs is in sqlite.py.
CREATE TRIGGER IF NOT EXISTS projects_touch AFTER UPDATE ON projects
WHEN NEW.updated_at = OLD.updated_at
BEGIN
    UPDATE projects SET updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now') WHERE id = NEW.id;
END;

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT,
    user_id TEXT,
    title TEXT NOT NULL,
    description TEXT,
    status TEXT DEFAULT 'todo',
    priority TEXT DEFAULT 'medium',
    project_id TEXT,
    due_date TEXT,
    source TEXT DEFAULT 'manual',
    metadata TEXT DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    assignee_id TEXT
);
CREATE INDEX IF NOT EXISTS tasks_assignee_idx ON tasks (assignee_id);
CREATE INDEX IF NOT EXISTS tasks_project_idx ON tasks (project_id);
CREATE INDEX IF NOT EXISTS tasks_status_idx ON tasks (workspace_id, status);
CREATE INDEX IF NOT EXISTS tasks_workspace_idx ON tasks (workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS knowledge_items (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT,
    user_id TEXT,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    summary TEXT,
    type TEXT DEFAULT 'text',
    tags TEXT,
    embedding TEXT,
    source_url TEXT,
    metadata TEXT DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    visibility TEXT NOT NULL DEFAULT 'team'
);
CREATE INDEX IF NOT EXISTS knowledge_workspace_idx ON knowledge_items (workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS knowledge (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL,
    user_id TEXT,
    title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT 'note',
    source TEXT,
    source_url TEXT,
    source_id TEXT,
    metadata TEXT DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS knowledge_workspace_source_id ON knowledge (workspace_id, source, source_id) WHERE source_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS docs (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    venture_id TEXT REFERENCES ventures(id) ON DELETE SET NULL,
    source TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_url TEXT,
    title TEXT,
    body TEXT,
    embedding TEXT,
    metadata TEXT DEFAULT '{}',
    author_person_id TEXT REFERENCES persons(id) ON DELETE SET NULL,
    source_created_at TEXT,
    source_updated_at TEXT,
    deleted_at TEXT,
    ingested_at TEXT DEFAULT (datetime('now')),
    UNIQUE (workspace_id, source, source_id)
);
CREATE INDEX IF NOT EXISTS docs_source_idx ON docs (workspace_id, source, source_kind);
CREATE INDEX IF NOT EXISTS docs_venture_idx ON docs (venture_id, source_updated_at DESC);
CREATE INDEX IF NOT EXISTS docs_workspace_idx ON docs (workspace_id, source_updated_at DESC);

CREATE TABLE IF NOT EXISTS persons (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL,
    name TEXT,
    email TEXT,
    user_id TEXT,
    avatar_url TEXT,
    metadata TEXT DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (workspace_id, email)
);
CREATE INDEX IF NOT EXISTS persons_user_idx ON persons (user_id);
CREATE INDEX IF NOT EXISTS persons_workspace_idx ON persons (workspace_id);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL,
    venture_id TEXT,
    source TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    title TEXT,
    payload TEXT DEFAULT '{}',
    author_person_id TEXT,
    occurred_at TEXT NOT NULL,
    ingested_at TEXT DEFAULT (datetime('now')),
    UNIQUE (workspace_id, source, source_id)
);
CREATE INDEX IF NOT EXISTS events_source_idx ON events (workspace_id, source, source_kind);
CREATE INDEX IF NOT EXISTS events_venture_occurred_idx ON events (venture_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS events_workspace_occurred_idx ON events (workspace_id, occurred_at DESC);

CREATE TABLE IF NOT EXISTS graph_tasks (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL,
    venture_id TEXT,
    source TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_url TEXT,
    title TEXT NOT NULL,
    body TEXT,
    status TEXT,
    priority TEXT,
    assignee_person_id TEXT,
    due_at TEXT,
    metadata TEXT DEFAULT '{}',
    source_created_at TEXT,
    source_updated_at TEXT,
    completed_at TEXT,
    deleted_at TEXT,
    ingested_at TEXT DEFAULT (datetime('now')),
    UNIQUE (workspace_id, source, source_id)
);
CREATE INDEX IF NOT EXISTS graph_tasks_assignee_idx ON graph_tasks (assignee_person_id);
CREATE INDEX IF NOT EXISTS graph_tasks_venture_idx ON graph_tasks (venture_id, status);
CREATE INDEX IF NOT EXISTS graph_tasks_workspace_idx ON graph_tasks (workspace_id, source_updated_at DESC);

CREATE TABLE IF NOT EXISTS edges (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('participates_in', 'authored_by', 'mentions', 'derived_from')),
    subject_kind TEXT NOT NULL CHECK (subject_kind IN ('person', 'doc', 'graph_task', 'event', 'venture')),
    subject_id TEXT NOT NULL,
    object_kind TEXT NOT NULL CHECK (object_kind IN ('person', 'doc', 'graph_task', 'event', 'venture')),
    object_id TEXT NOT NULL,
    confidence REAL DEFAULT 1.0,
    metadata TEXT DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE (workspace_id, kind, subject_kind, subject_id, object_kind, object_id)
);
CREATE INDEX IF NOT EXISTS edges_object_idx ON edges (object_kind, object_id);
CREATE INDEX IF NOT EXISTS edges_subject_idx ON edges (subject_kind, subject_id);
CREATE INDEX IF NOT EXISTS edges_workspace_idx ON edges (workspace_id, kind);

CREATE TABLE IF NOT EXISTS revenue (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL,
    venture_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    currency TEXT DEFAULT 'USD',
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    source TEXT DEFAULT 'manual',
    metadata TEXT DEFAULT '{}',
    recorded_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS revenue_venture_period_idx ON revenue (venture_id, period_end DESC);

CREATE TABLE IF NOT EXISTS copilot_messages (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    project_id TEXT REFERENCES projects(id) ON DELETE CASCADE,
    model_used TEXT DEFAULT 'claude-sonnet-4',
    thread_id TEXT DEFAULT (gen_random_uuid())
);
CREATE INDEX IF NOT EXISTS copilot_messages_project_idx ON copilot_messages (project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS copilot_messages_ws_idx ON copilot_messages (workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS agent_memory (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    content TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (workspace_id, user_id)
);
CREATE TRIGGER IF NOT EXISTS agent_memory_touch AFTER UPDATE ON agent_memory
WHEN NEW.updated_at = OLD.updated_at
BEGIN
    UPDATE agent_memory SET updated_at = datetime('now') WHERE id = NEW.id;
END;

CREATE TABLE IF NOT EXISTS agent_runs (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT,
    user_id TEXT,
    agent_id TEXT NOT NULL,
    context TEXT NOT NULL,
    output TEXT,
    tokens_used INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS forge_outputs (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    type TEXT NOT NULL,
    input TEXT NOT NULL,
    output TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS forge_outputs_ws_idx ON forge_outputs (workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT,
    pipeline_id TEXT NOT NULL,
    status TEXT DEFAULT 'pending',
    current_step INTEGER DEFAULT 0,
    step_outputs TEXT DEFAULT '[]',
    input TEXT NOT NULL,
    started_at TEXT DEFAULT (datetime('now')),
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS pipeline_step_logs (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    run_id TEXT,
    step_index INTEGER NOT NULL,
    agent TEXT NOT NULL,
    status TEXT DEFAULT 'pending',
    input TEXT,
    output TEXT,
    tokens_used INTEGER DEFAULT 0,
    started_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS blueprint_canvas (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT UNIQUE REFERENCES workspaces(id) ON DELETE CASCADE,
    nodes TEXT NOT NULL DEFAULT '[]',
    edges TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT DEFAULT (datetime('now')),
    updated_by TEXT REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS blueprint_canvas_ws_idx ON blueprint_canvas (workspace_id);

CREATE TABLE IF NOT EXISTS blueprint_ops (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id TEXT REFERENCES users(id),
    op_type TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS blueprint_ops_ws_idx ON blueprint_ops (workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS command_history (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT REFERENCES workspaces(id),
    raw_input TEXT NOT NULL,
    parsed_action TEXT DEFAULT '{}',
    executed INTEGER DEFAULT 0,
    ts TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS notifications (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT,
    user_id TEXT,
    type TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT,
    read INTEGER DEFAULT 0,
    metadata TEXT DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS notifications_user_idx ON notifications (user_id, read, created_at DESC);

CREATE TABLE IF NOT EXISTS activity_events (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT REFERENCES workspaces(id),
    user_id TEXT REFERENCES users(id),
    type TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT,
    entity_type TEXT,
    entity_id TEXT,
    metadata TEXT DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS activity_workspace ON activity_events (workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS ideas (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT,
    user_id TEXT,
    domains TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata TEXT DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
    visibility TEXT NOT NULL DEFAULT 'private',
    clearance_level INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ideas_workspace_idx ON ideas (workspace_id, created_at DESC);
-- Phase 7a: ideas_touch (column backfill for pre-7a DBs is in sqlite.py)
-- Phase 7c: millisecond precision -- see projects_touch's comment above.
CREATE TRIGGER IF NOT EXISTS ideas_touch AFTER UPDATE ON ideas
WHEN NEW.updated_at = OLD.updated_at
BEGIN
    UPDATE ideas SET updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now') WHERE id = NEW.id;
END;

CREATE TABLE IF NOT EXISTS oauth_connections (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    provider_user_id TEXT,
    provider_user_login TEXT,
    access_token_encrypted TEXT NOT NULL,
    refresh_token_encrypted TEXT,
    scopes TEXT DEFAULT '[]',
    expires_at TEXT,
    metadata TEXT DEFAULT '{}',
    last_sync_at TEXT,
    last_sync_error TEXT,
    revoked_at TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (user_id, provider)
);
CREATE INDEX IF NOT EXISTS oauth_connections_user_idx ON oauth_connections (user_id);
CREATE INDEX IF NOT EXISTS oauth_connections_workspace_idx ON oauth_connections (workspace_id, provider);

CREATE TABLE IF NOT EXISTS sync_jobs (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    connection_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    phase TEXT,
    progress TEXT DEFAULT '{}',
    error TEXT,
    started_at TEXT,
    completed_at TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS sync_jobs_connection_idx ON sync_jobs (connection_id, created_at DESC);
CREATE INDEX IF NOT EXISTS sync_jobs_status_idx ON sync_jobs (status, started_at);

CREATE TABLE IF NOT EXISTS webhook_events (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    provider TEXT NOT NULL,
    delivery_id TEXT,
    event_type TEXT,
    payload TEXT NOT NULL,
    signature_valid INTEGER,
    processed_at TEXT,
    processing_error TEXT,
    received_at TEXT DEFAULT (datetime('now')),
    UNIQUE (provider, delivery_id)
);
CREATE INDEX IF NOT EXISTS webhook_events_received_idx ON webhook_events (received_at DESC);
CREATE INDEX IF NOT EXISTS webhook_events_unprocessed_idx ON webhook_events (provider, received_at) WHERE processed_at IS NULL;

CREATE TABLE IF NOT EXISTS model_registry (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    label TEXT NOT NULL,
    provider_name TEXT NOT NULL,
    provider_class TEXT NOT NULL CHECK (provider_class IN ('anthropic', 'openai_compatible')),
    base_url TEXT,
    api_key_env_var TEXT NOT NULL,
    model_name TEXT NOT NULL,
    capability_tags TEXT NOT NULL DEFAULT '{}',
    priority INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1,
    measured_fitness TEXT NOT NULL DEFAULT '{}',
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS model_registry_active_label_uidx ON model_registry (label) WHERE is_active;
CREATE INDEX IF NOT EXISTS model_registry_label_priority_idx ON model_registry (label, priority DESC);
CREATE TRIGGER IF NOT EXISTS model_registry_touch AFTER UPDATE ON model_registry
WHEN NEW.updated_at = OLD.updated_at
BEGIN
    UPDATE model_registry SET updated_at = datetime('now') WHERE id = NEW.id;
END;

CREATE TABLE IF NOT EXISTS model_usage_log (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT,
    model TEXT NOT NULL,
    query_type TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    latency_ms REAL,
    efficiency_score REAL,
    tokens_per_second REAL,
    created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS model_usage_log_created_idx ON model_usage_log (created_at DESC);
CREATE INDEX IF NOT EXISTS model_usage_log_model_idx ON model_usage_log (model);

-- Phase 6b: proactive watches (user-created topics re-checked in background)
CREATE TABLE IF NOT EXISTS watches (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    query TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_checked_at TEXT,
    last_seen_summary TEXT,
    pending_notice TEXT,
    notice_at TEXT,
    cancelled_at TEXT
);
CREATE INDEX IF NOT EXISTS watches_active_idx ON watches (workspace_id, user_id) WHERE cancelled_at IS NULL;
CREATE INDEX IF NOT EXISTS watches_due_idx ON watches (last_checked_at) WHERE cancelled_at IS NULL;
CREATE INDEX IF NOT EXISTS watches_notice_idx ON watches (workspace_id, user_id) WHERE pending_notice IS NOT NULL AND cancelled_at IS NULL;

-- Phase 7a/7c: cloud account link pairing (tokens live in Electron safeStorage, not here)
CREATE TABLE IF NOT EXISTS cloud_sync_link (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE,
    cloud_workspace_id TEXT NOT NULL,
    cloud_user_id TEXT NOT NULL,
    cloud_email TEXT,
    linked_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_synced_at TEXT,
    last_pulled_at TEXT
);
CREATE INDEX IF NOT EXISTS cloud_sync_link_cloud_ws_idx ON cloud_sync_link (cloud_workspace_id);

-- ─── Stage 1: Identity & Access (parity with migrations/019_identity_access.sql)
-- The desktop build gets the same identity model as the server, not a reduced
-- one. A backend where permission checks fail closed against missing tables is
-- not a degraded build, it is a broken one: it either authenticates nobody or
-- enforces nothing, and both are worse than the shared admin password this
-- replaces.
--
-- Translations from the Postgres original, and why each is safe:
--   UUID          -> TEXT with DEFAULT (gen_random_uuid()); the adapter
--                    registers that function (app/db/sqlite.py).
--   TIMESTAMPTZ   -> TEXT via datetime('now'), matching every other table here.
--   BOOLEAN       -> INTEGER 0/1, compared explicitly as = 1 in partial
--                    indexes rather than relying on truthiness.
--   BIGSERIAL     -> INTEGER PRIMARY KEY AUTOINCREMENT.
--   JSONB         -> TEXT. The adapter strips ::jsonb casts already.
--   plpgsql RAISE -> RAISE(ABORT, ...). SQLite needs one trigger per event,
--                    so the single Postgres BEFORE UPDATE OR DELETE trigger
--                    becomes two here. Same guarantee, two statements.
-- Partial indexes and RAISE(ABORT) are both supported by SQLite, so the
-- append-only and built-in-role guarantees stay structural on this backend
-- rather than being downgraded to application-layer convention.

CREATE TABLE IF NOT EXISTS teams (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    description TEXT,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (workspace_id, name)
);
CREATE INDEX IF NOT EXISTS teams_workspace_idx ON teams (workspace_id);
CREATE UNIQUE INDEX IF NOT EXISTS teams_one_default_per_workspace
    ON teams (workspace_id) WHERE is_default = 1;

CREATE TABLE IF NOT EXISTS permissions (
    key TEXT PRIMARY KEY,
    description TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

INSERT INTO permissions (key, description) VALUES
    ('admin.read',     'View admin dashboard, health, and model statistics'),
    ('admin.write',    'Trigger admin operations: digests, registry refresh'),
    ('trace.read',     'Read execution traces and observability data'),
    ('deploy.execute', 'Deploy and restart services'),
    ('model.read',     'Read model registry, routing, and fitness data'),
    ('model.write',    'Modify model registry entries and routing configuration'),
    ('memory.read',    'Read agent memory and provenance'),
    ('memory.write',   'Write or compact agent memory'),
    ('access.manage',  'Create and modify teams, roles, and role assignments'),
    ('audit.read',     'Read the audit log')
ON CONFLICT (key) DO NOTHING;

CREATE TABLE IF NOT EXISTS roles (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT REFERENCES workspaces(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    description TEXT,
    is_builtin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS roles_builtin_name_uniq
    ON roles (name) WHERE workspace_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS roles_org_name_uniq
    ON roles (workspace_id, name) WHERE workspace_id IS NOT NULL;

INSERT INTO roles (workspace_id, name, description, is_builtin) VALUES
    (NULL, 'owner',    'Full access including access control and audit log', 1),
    (NULL, 'engineer', 'Full code, deploy, trace, dashboard and health access', 1),
    (NULL, 'observer', 'Read-only across everything', 1)
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS role_permissions (
    role_id TEXT NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    permission_key TEXT NOT NULL REFERENCES permissions(key) ON DELETE CASCADE,
    granted_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (role_id, permission_key)
);

INSERT INTO role_permissions (role_id, permission_key)
SELECT r.id, p.key FROM roles r CROSS JOIN permissions p
WHERE r.workspace_id IS NULL AND r.name = 'owner'
ON CONFLICT DO NOTHING;

INSERT INTO role_permissions (role_id, permission_key)
SELECT r.id, p.key FROM roles r CROSS JOIN permissions p
WHERE r.workspace_id IS NULL AND r.name = 'engineer'
  AND p.key IN ('admin.read', 'admin.write', 'trace.read', 'deploy.execute',
                'model.read', 'model.write', 'memory.read')
ON CONFLICT DO NOTHING;

INSERT INTO role_permissions (role_id, permission_key)
SELECT r.id, p.key FROM roles r CROSS JOIN permissions p
WHERE r.workspace_id IS NULL AND r.name = 'observer'
  AND p.key IN ('admin.read', 'trace.read', 'model.read', 'memory.read')
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS team_members (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    team_id TEXT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role_id TEXT NOT NULL REFERENCES roles(id) ON DELETE RESTRICT,
    added_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (team_id, user_id)
);
CREATE INDEX IF NOT EXISTS team_members_user_idx ON team_members (user_id);
CREATE INDEX IF NOT EXISTS team_members_team_idx ON team_members (team_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id TEXT REFERENCES workspaces(id) ON DELETE SET NULL,
    actor_id TEXT REFERENCES users(id) ON DELETE SET NULL,
    actor_email TEXT,
    action TEXT NOT NULL,
    target_type TEXT,
    target_id TEXT,
    before_state TEXT,
    after_state TEXT,
    outcome TEXT NOT NULL DEFAULT 'allowed',
    trace_id TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS audit_log_workspace_idx ON audit_log (workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS audit_log_actor_idx ON audit_log (actor_id, created_at DESC);
CREATE INDEX IF NOT EXISTS audit_log_action_idx ON audit_log (action, created_at DESC);

CREATE TRIGGER IF NOT EXISTS audit_log_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: UPDATE is not permitted');
END;

CREATE TRIGGER IF NOT EXISTS audit_log_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: DELETE is not permitted');
END;

CREATE TRIGGER IF NOT EXISTS roles_no_delete_builtin
BEFORE DELETE ON roles
WHEN OLD.is_builtin = 1
BEGIN
    SELECT RAISE(ABORT, 'built-in role cannot be deleted');
END;

-- Backfill, same as the Postgres migration: every workspace gets a default team,
-- every existing workspace_member gets a mapped role. This runs on every startup
-- because schema.sql is re-applied each time; the ON CONFLICT clauses make that
-- idempotent rather than duplicating rows.
INSERT INTO teams (workspace_id, name, description, is_default)
SELECT w.id, 'Default', 'Default team created by the Stage 1 identity migration', 1
FROM workspaces w
WHERE NOT EXISTS (SELECT 1 FROM teams t WHERE t.workspace_id = w.id AND t.is_default = 1)
ON CONFLICT DO NOTHING;

INSERT INTO team_members (team_id, user_id, role_id)
SELECT t.id, wm.user_id, r.id
FROM workspace_members wm
JOIN teams t ON t.workspace_id = wm.workspace_id AND t.is_default = 1
JOIN roles r ON r.workspace_id IS NULL AND r.name = CASE
        WHEN wm.role IN ('owner', 'admin') THEN 'owner'
        WHEN wm.role = 'viewer' THEN 'observer'
        ELSE 'engineer'
    END
WHERE wm.user_id IS NOT NULL
ON CONFLICT DO NOTHING;

-- ─── Stage 2: Observability (parity with migrations/020_observability.sql) ───
-- Same reasoning as the Stage 1 parity block: the desktop build runs the same
-- tracing code, and a backend where every span write fails against a missing
-- table produces a system that looks healthy and is unobservable.
--
-- Translations: UUID -> TEXT, JSONB -> TEXT, DOUBLE PRECISION -> REAL,
-- BIGSERIAL -> INTEGER PRIMARY KEY AUTOINCREMENT, TIMESTAMPTZ -> TEXT.
-- No triggers or partial indexes needed here, so the translation is mechanical.
--
-- Deliberately no foreign keys to workspaces/users, matching the Postgres
-- migration: spans reference workspace_id and actor_id by value so that a
-- retention sweep can never cascade into identity data.

CREATE TABLE IF NOT EXISTS spans (
    span_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    parent_span_id TEXT,
    service TEXT NOT NULL,
    name TEXT NOT NULL,
    workspace_id TEXT,
    actor_id TEXT,
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    ended_at TEXT,
    duration_ms REAL,
    status TEXT NOT NULL DEFAULT 'ok',
    error TEXT,
    attributes TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS spans_trace_idx ON spans (trace_id, started_at);
CREATE INDEX IF NOT EXISTS spans_created_at_idx ON spans (started_at);
CREATE INDEX IF NOT EXISTS spans_workspace_idx ON spans (workspace_id, started_at DESC);
CREATE INDEX IF NOT EXISTS spans_name_idx ON spans (service, name, started_at DESC);

CREATE TABLE IF NOT EXISTS metric_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    metric TEXT NOT NULL,
    value REAL NOT NULL,
    labels TEXT NOT NULL DEFAULT '{}',
    trace_id TEXT,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS metric_samples_metric_idx ON metric_samples (metric, recorded_at DESC);
CREATE INDEX IF NOT EXISTS metric_samples_recorded_idx ON metric_samples (recorded_at);

-- ─── V-11: memory provenance, enforced (parity with 022) ────────────────────
-- SQLite cannot put a subquery in a CHECK either, and json_each requires a FROM
-- clause, so the guarantee is a pair of triggers. Same rule, same effect: an
-- entry with no recognised `source` is rejected by the database rather than by
-- whichever writer happens to be well behaved.
--
-- Unlike Postgres there is no NOT VALID equivalent, so these apply to every
-- write from creation. Desktop databases carrying legacy provenance-free
-- entries will reject the next UPDATE to that row -- which is the correct
-- failure: it is visible, it names the problem, and the row can be repaired.

DROP TRIGGER IF EXISTS agent_memory_provenance_insert;
CREATE TRIGGER agent_memory_provenance_insert
BEFORE INSERT ON agent_memory
WHEN EXISTS (
    SELECT 1 FROM json_each(NEW.content)
    WHERE json_extract(value, '$.source') IS NULL
       OR json_extract(value, '$.source') NOT IN
          ('user_stated', 'agent_inferred', 'conversation_digest')
)
BEGIN
    SELECT RAISE(ABORT, 'agent_memory: every entry must declare a recognised source (V-11)');
END;

DROP TRIGGER IF EXISTS agent_memory_provenance_update;
CREATE TRIGGER agent_memory_provenance_update
BEFORE UPDATE ON agent_memory
WHEN EXISTS (
    SELECT 1 FROM json_each(NEW.content)
    WHERE json_extract(value, '$.source') IS NULL
       OR json_extract(value, '$.source') NOT IN
          ('user_stated', 'agent_inferred', 'conversation_digest')
)
BEGIN
    SELECT RAISE(ABORT, 'agent_memory: every entry must declare a recognised source (V-11)');
END;


-- ─── Daily brief (023). Mirrors migrations/023_daily_brief.sql ─────────────────
-- One stored brief per (workspace, user, day); brief_events is the instrumentation the
-- north-star metric is computed from. event_type is a closed set enforced here, as on Postgres.
CREATE TABLE IF NOT EXISTS brief_runs (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    brief_date TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('deterministic', 'llm')),
    payload TEXT NOT NULL,
    signal_count INTEGER NOT NULL DEFAULT 0,
    generation_ms INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (workspace_id, user_id, brief_date)
);

CREATE INDEX IF NOT EXISTS brief_runs_user_idx
    ON brief_runs (workspace_id, user_id, brief_date DESC);

CREATE TABLE IF NOT EXISTS brief_events (
    id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    brief_id TEXT NOT NULL REFERENCES brief_runs(id) ON DELETE CASCADE,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL CHECK (event_type IN
        ('viewed', 'item_opened', 'task_created', 'dismissed', 'listened', 'refreshed')),
    item_id TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS brief_events_user_idx
    ON brief_events (workspace_id, user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS brief_events_brief_idx
    ON brief_events (brief_id);

CREATE TABLE IF NOT EXISTS brief_sources (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    repos TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (workspace_id, user_id)
);
