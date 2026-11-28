-- 023: the daily brief. The MVP's one loop, and the instrumentation that makes it measurable.
--
-- brief_runs   one stored brief per (workspace, user, day). Idempotent per day: opening the app
--              twice does not regenerate, and a stored brief is exactly what the user was shown.
-- brief_events what the user did with it. The north-star metric (weekly briefed operators who act
--              on a brief) is computed from this table, not guessed. event_type is a closed set
--              enforced by the database, so a typo in a client cannot create a metric nobody counts.
--
-- Additive and idempotent. Depends on 001 (workspaces, users). Mirrors migrations/sqlite/schema.sql.

CREATE TABLE IF NOT EXISTS brief_runs (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id       UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    brief_date    DATE NOT NULL,
    source        TEXT NOT NULL CHECK (source IN ('deterministic', 'llm')),
    payload       JSONB NOT NULL,
    signal_count  INTEGER NOT NULL DEFAULT 0,
    generation_ms INTEGER,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (workspace_id, user_id, brief_date)
);

CREATE INDEX IF NOT EXISTS brief_runs_user_idx
    ON brief_runs (workspace_id, user_id, brief_date DESC);

CREATE TABLE IF NOT EXISTS brief_events (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    brief_id      UUID NOT NULL REFERENCES brief_runs(id) ON DELETE CASCADE,
    workspace_id  UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id       UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event_type    TEXT NOT NULL CHECK (event_type IN
                    ('viewed', 'item_opened', 'task_created', 'dismissed', 'listened', 'refreshed')),
    item_id       TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS brief_events_user_idx
    ON brief_events (workspace_id, user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS brief_events_brief_idx
    ON brief_events (brief_id);

-- brief_sources  which local repo folders this user pointed the brief at. A table of its own, not
--                users.preferences: `users` belongs to Identity & Access, and a settings write must
--                not reach across that boundary. It is also purged with the workspace like the rest.
CREATE TABLE IF NOT EXISTS brief_sources (
    workspace_id  UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id       UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    repos         JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, user_id)
);
