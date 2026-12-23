BEGIN;

CREATE TABLE capture.auth_accounts (
    subject_id text PRIMARY KEY,
    password_hash text NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE capture.auth_sessions (
    session_id uuid PRIMARY KEY,
    subject_id text NOT NULL REFERENCES capture.auth_accounts ON DELETE CASCADE,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz
);
CREATE INDEX auth_sessions_subject ON capture.auth_sessions (subject_id);
CREATE INDEX auth_sessions_expiration ON capture.auth_sessions (expires_at);

CREATE TABLE capture.auth_refresh_tokens (
    token_hash bytea PRIMARY KEY CHECK (octet_length(token_hash) = 32),
    session_id uuid NOT NULL REFERENCES capture.auth_sessions ON DELETE CASCADE,
    used_at timestamptz
);
CREATE INDEX auth_refresh_tokens_session ON capture.auth_refresh_tokens (session_id);

CREATE TABLE capture.auth_login_limits (
    scope text PRIMARY KEY,
    resets_at timestamptz NOT NULL,
    attempts integer NOT NULL CHECK (attempts > 0)
);
CREATE INDEX auth_login_limits_reset ON capture.auth_login_limits (resets_at);

COMMIT;
