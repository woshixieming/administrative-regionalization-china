-- 维护后台迁移：不修改 divisions 中的区划数据。
CREATE SCHEMA IF NOT EXISTS divisions_admin;
REVOKE ALL ON SCHEMA divisions_admin FROM PUBLIC;
CREATE TABLE IF NOT EXISTS divisions_admin.migrations (
    version integer PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS divisions_admin.users (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username text NOT NULL UNIQUE,
    display_name text NOT NULL,
    password_hash text NOT NULL,
    role text NOT NULL CHECK (role IN ('viewer','editor','operator','admin')),
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS divisions_admin.sessions (
    token_hash text PRIMARY KEY,
    user_id bigint NOT NULL REFERENCES divisions_admin.users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS admin_sessions_user_idx ON divisions_admin.sessions(user_id);
CREATE INDEX IF NOT EXISTS admin_sessions_expiry_idx ON divisions_admin.sessions(expires_at);
CREATE TABLE IF NOT EXISTS divisions_admin.login_limits (
    bucket text PRIMARY KEY,
    attempts integer NOT NULL,
    window_start timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS admin_login_limits_window_idx ON divisions_admin.login_limits(window_start);
CREATE TABLE IF NOT EXISTS divisions_admin.patches (
    id text PRIMARY KEY CHECK (id ~ '^[a-f0-9]{24}$'),
    record jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('draft','approved','rejected')),
    created_by bigint NOT NULL REFERENCES divisions_admin.users(id),
    reviewed_by bigint REFERENCES divisions_admin.users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    reviewed_at timestamptz,
    CHECK (reviewed_by IS NULL OR reviewed_by <> created_by)
);
CREATE INDEX IF NOT EXISTS admin_patches_status_idx ON divisions_admin.patches(status,created_at);
CREATE TABLE IF NOT EXISTS divisions_admin.task_requests (
    id text PRIMARY KEY CHECK (id ~ '^[a-f0-9]{32}$'),
    action text NOT NULL CHECK (action IN ('refresh','import-sql','backup')),
    skip_fetch boolean NOT NULL DEFAULT false,
    requested_by bigint NOT NULL REFERENCES divisions_admin.users(id),
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','succeeded','failed','skipped','interrupted','cancelled')),
    task_id text,
    worker_pid integer,
    worker_instance text,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    reason text NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS admin_task_requests_created_idx ON divisions_admin.task_requests(created_at DESC);
CREATE TABLE IF NOT EXISTS divisions_admin.audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor_id bigint REFERENCES divisions_admin.users(id),
    actor_name text NOT NULL,
    action text NOT NULL,
    target text NOT NULL DEFAULT '',
    result text NOT NULL CHECK (result IN ('success','failed','denied')),
    details jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS admin_audit_created_idx ON divisions_admin.audit(created_at DESC);
CREATE INDEX IF NOT EXISTS admin_audit_actor_idx ON divisions_admin.audit(actor_id);
INSERT INTO divisions_admin.migrations(version) VALUES(1) ON CONFLICT DO NOTHING;
