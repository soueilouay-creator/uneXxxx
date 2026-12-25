-- Additive per-person operator identities, credential lifecycle and immutable access audit.
-- Existing tasks, events, memories, approvals and workflow checkpoints are not rewritten.
BEGIN;

CREATE TABLE IF NOT EXISTS operators (
    operator_id TEXT PRIMARY KEY CHECK (length(btrim(operator_id)) BETWEEN 1 AND 128),
    display_name TEXT NOT NULL CHECK (length(btrim(display_name)) BETWEEN 1 AND 160),
    status TEXT NOT NULL CHECK (status IN ('active', 'suspended')),
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS operator_credentials (
    credential_id TEXT PRIMARY KEY,
    operator_id TEXT NOT NULL REFERENCES operators(operator_id) ON DELETE RESTRICT,
    label TEXT NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 80),
    token_sha256 TEXT NOT NULL UNIQUE CHECK (token_sha256 ~ '^[0-9a-f]{64}$'),
    scopes_json TEXT NOT NULL CHECK (jsonb_typeof(scopes_json::jsonb) = 'array'),
    created_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL CHECK (expires_at > created_at),
    revoked_at DOUBLE PRECISION,
    rotated_from_credential_id TEXT
        REFERENCES operator_credentials(credential_id) ON DELETE RESTRICT,
    CHECK (revoked_at IS NULL OR revoked_at >= created_at)
);

CREATE INDEX IF NOT EXISTS idx_operator_credentials_operator_created
    ON operator_credentials(operator_id, created_at);

CREATE TABLE IF NOT EXISTS operator_access_attempts (
    attempt_id TEXT PRIMARY KEY,
    occurred_at DOUBLE PRECISION NOT NULL,
    actor_operator_id TEXT REFERENCES operators(operator_id) ON DELETE RESTRICT,
    operator_id TEXT REFERENCES operators(operator_id) ON DELETE RESTRICT,
    credential_id TEXT REFERENCES operator_credentials(credential_id) ON DELETE RESTRICT,
    action TEXT NOT NULL,
    resource TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('allowed', 'denied', 'error')),
    reason_code TEXT NOT NULL,
    required_scope TEXT NOT NULL,
    request_id TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_operator_access_attempts_operator_time
    ON operator_access_attempts(operator_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_operator_access_attempts_credential_time
    ON operator_access_attempts(credential_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_operator_access_attempts_outcome_time
    ON operator_access_attempts(outcome, occurred_at);

CREATE OR REPLACE FUNCTION reject_operator_access_attempt_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'operator_access_attempts is append-only';
END;
$$;

CREATE OR REPLACE FUNCTION reject_operator_identity_delete()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'operator identities and credentials cannot be deleted';
END;
$$;

CREATE OR REPLACE FUNCTION guard_operator_credential_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF OLD.credential_id IS DISTINCT FROM NEW.credential_id
       OR OLD.operator_id IS DISTINCT FROM NEW.operator_id
       OR OLD.label IS DISTINCT FROM NEW.label
       OR OLD.token_sha256 IS DISTINCT FROM NEW.token_sha256
       OR OLD.scopes_json IS DISTINCT FROM NEW.scopes_json
       OR OLD.created_at IS DISTINCT FROM NEW.created_at
       OR OLD.expires_at IS DISTINCT FROM NEW.expires_at
       OR OLD.rotated_from_credential_id IS DISTINCT FROM NEW.rotated_from_credential_id
       OR OLD.revoked_at IS NOT NULL
       OR NEW.revoked_at IS NULL
       OR NEW.revoked_at < OLD.created_at THEN
        RAISE EXCEPTION 'operator credential fields are immutable; only one-way revocation is allowed';
    END IF;
    RETURN NEW;
END;
$$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname = 'operator_access_attempts_no_update'
          AND tgrelid = 'operator_access_attempts'::regclass
    ) THEN
        CREATE TRIGGER operator_access_attempts_no_update
        BEFORE UPDATE ON operator_access_attempts
        FOR EACH ROW EXECUTE FUNCTION reject_operator_access_attempt_mutation();
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname = 'operator_access_attempts_no_delete'
          AND tgrelid = 'operator_access_attempts'::regclass
    ) THEN
        CREATE TRIGGER operator_access_attempts_no_delete
        BEFORE DELETE ON operator_access_attempts
        FOR EACH ROW EXECUTE FUNCTION reject_operator_access_attempt_mutation();
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname = 'operator_credentials_no_delete'
          AND tgrelid = 'operator_credentials'::regclass
    ) THEN
        CREATE TRIGGER operator_credentials_no_delete
        BEFORE DELETE ON operator_credentials
        FOR EACH ROW EXECUTE FUNCTION reject_operator_identity_delete();
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname = 'operators_no_delete'
          AND tgrelid = 'operators'::regclass
    ) THEN
        CREATE TRIGGER operators_no_delete
        BEFORE DELETE ON operators
        FOR EACH ROW EXECUTE FUNCTION reject_operator_identity_delete();
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname = 'operator_credentials_revoke_only'
          AND tgrelid = 'operator_credentials'::regclass
    ) THEN
        CREATE TRIGGER operator_credentials_revoke_only
        BEFORE UPDATE ON operator_credentials
        FOR EACH ROW EXECUTE FUNCTION guard_operator_credential_update();
    END IF;
END;
$$;

INSERT INTO schema_migrations(version, name, applied_at)
VALUES (9, '009_operator_identity_access_audit.sql', EXTRACT(EPOCH FROM clock_timestamp()))
ON CONFLICT(version) DO NOTHING;

COMMIT;
