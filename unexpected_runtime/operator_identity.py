from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import time
import uuid
from typing import Any, Callable


MAX_CREDENTIAL_TTL_SECONDS = 90 * 24 * 60 * 60
_SCOPE_RE = re.compile(r"^[a-z][a-z0-9:_-]{0,63}$")
_ACTION_RE = re.compile(r"^[a-z][a-z0-9:._-]{0,63}$")


class OperatorIdentityError(ValueError):
    """A requested operator or credential transition is not permitted."""


class OperatorAuditUnavailable(RuntimeError):
    """An operation was rolled back because its audit event could not be committed."""


SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS operators (
    operator_id TEXT PRIMARY KEY CHECK(length(trim(operator_id)) BETWEEN 1 AND 128),
    display_name TEXT NOT NULL CHECK(length(trim(display_name)) BETWEEN 1 AND 160),
    status TEXT NOT NULL CHECK(status IN ('active','suspended')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS operator_credentials (
    credential_id TEXT PRIMARY KEY,
    operator_id TEXT NOT NULL REFERENCES operators(operator_id) ON DELETE RESTRICT,
    label TEXT NOT NULL CHECK(length(trim(label)) BETWEEN 1 AND 80),
    token_sha256 TEXT NOT NULL UNIQUE
        CHECK(length(token_sha256)=64 AND token_sha256 NOT GLOB '*[^0-9a-f]*'),
    scopes_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL CHECK(expires_at > created_at),
    revoked_at REAL,
    rotated_from_credential_id TEXT REFERENCES operator_credentials(credential_id) ON DELETE RESTRICT,
    CHECK(revoked_at IS NULL OR revoked_at >= created_at)
);
CREATE INDEX IF NOT EXISTS idx_operator_credentials_operator_created
    ON operator_credentials(operator_id, created_at);
CREATE TABLE IF NOT EXISTS operator_access_attempts (
    attempt_id TEXT PRIMARY KEY,
    occurred_at REAL NOT NULL,
    actor_operator_id TEXT REFERENCES operators(operator_id) ON DELETE RESTRICT,
    operator_id TEXT REFERENCES operators(operator_id) ON DELETE RESTRICT,
    credential_id TEXT REFERENCES operator_credentials(credential_id) ON DELETE RESTRICT,
    action TEXT NOT NULL,
    resource TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK(outcome IN ('allowed','denied','error')),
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
CREATE TRIGGER IF NOT EXISTS operator_access_attempts_no_update
    BEFORE UPDATE ON operator_access_attempts
    BEGIN SELECT RAISE(ABORT,'operator_access_attempts is append-only'); END;
CREATE TRIGGER IF NOT EXISTS operator_access_attempts_no_delete
    BEFORE DELETE ON operator_access_attempts
    BEGIN SELECT RAISE(ABORT,'operator_access_attempts is append-only'); END;
CREATE TRIGGER IF NOT EXISTS operator_credentials_no_delete
    BEFORE DELETE ON operator_credentials
    BEGIN SELECT RAISE(ABORT,'operator_credentials cannot be deleted; revoke instead'); END;
CREATE TRIGGER IF NOT EXISTS operator_credentials_revoke_only
    BEFORE UPDATE ON operator_credentials
    WHEN NEW.credential_id IS NOT OLD.credential_id
      OR NEW.operator_id IS NOT OLD.operator_id
      OR NEW.label IS NOT OLD.label
      OR NEW.token_sha256 IS NOT OLD.token_sha256
      OR NEW.scopes_json IS NOT OLD.scopes_json
      OR NEW.created_at IS NOT OLD.created_at
      OR NEW.expires_at IS NOT OLD.expires_at
      OR NEW.rotated_from_credential_id IS NOT OLD.rotated_from_credential_id
      OR OLD.revoked_at IS NOT NULL
      OR NEW.revoked_at IS NULL
      OR NEW.revoked_at < OLD.created_at
    BEGIN SELECT RAISE(ABORT,'operator credential fields are immutable; only one-way revocation is allowed'); END;
CREATE TRIGGER IF NOT EXISTS operators_no_delete
    BEFORE DELETE ON operators
    BEGIN SELECT RAISE(ABORT,'operator identities cannot be deleted; suspend instead'); END;
"""


class OperatorIdentityService:
    """Per-person credentials and fail-closed auditing over StateStore._session().

    SQLite installs additive tables on first use. PostgreSQL requires migration 009.
    Raw bearer tokens are returned once at issuance and are never persisted.
    """

    def __init__(
        self,
        store: Any,
        *,
        clock: Callable[[], float] = time.time,
        token_factory: Callable[[], str] | None = None,
    ):
        if not callable(getattr(store, "_session", None)):
            raise TypeError("store must provide the uneXpected StateStore _session() contract.")
        self.store = store
        self.clock = clock
        self.token_factory = token_factory or (lambda: "uxop_" + secrets.token_urlsafe(32))
        self.postgres = getattr(store, "backend", "") == "postgres"
        if self.postgres:
            self._require_postgres_schema()
        else:
            self._ensure_sqlite_schema()

    def _sql(self, statement: str) -> str:
        return statement.replace("?", "%s") if self.postgres else statement

    def _execute(self, connection: Any, statement: str, params: tuple = ()):
        return connection.execute(self._sql(statement), params)

    def _begin(self, connection: Any):
        if not self.postgres:
            connection.execute("BEGIN IMMEDIATE")

    def _lock(self, statement: str, aliases: str | None = None) -> str:
        if not self.postgres:
            return statement
        return statement + (" FOR UPDATE OF " + aliases if aliases else " FOR UPDATE")

    def _ensure_sqlite_schema(self):
        with self.store._session() as connection:
            connection.executescript(SQLITE_SCHEMA)

    def _require_postgres_schema(self):
        with self.store._session() as connection:
            row = connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1"
            ).fetchone()
            if not row or int(row["version"]) < 9:
                raise OperatorIdentityError(
                    "PostgreSQL operator identity schema is not installed; apply migration 009 first."
                )

    @staticmethod
    def _text(value: Any, field: str, maximum: int, pattern: re.Pattern | None = None) -> str:
        if not isinstance(value, str):
            raise ValueError(field + " must be a string.")
        cleaned = value.strip()
        if not cleaned or len(cleaned) > maximum or any(ord(char) < 32 for char in cleaned):
            raise ValueError(field + " must be non-empty, bounded and free of control characters.")
        if pattern is not None and not pattern.fullmatch(cleaned):
            raise ValueError(field + " has an invalid format.")
        return cleaned

    @classmethod
    def _scopes(cls, scopes: Any) -> list[str]:
        if not isinstance(scopes, (list, tuple, set, frozenset)) or not scopes:
            raise ValueError("scopes must contain at least one scope.")
        values = [cls._text(item, "scope", 64, _SCOPE_RE) for item in scopes]
        if len(values) != len(set(values)):
            raise ValueError("scopes must be unique.")
        return sorted(values)

    def _expiry(self, expires_at: Any, now: float) -> float:
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
            raise ValueError("expires_at must be a finite Unix timestamp.")
        value = float(expires_at)
        if not math.isfinite(value) or value <= now or value > now + MAX_CREDENTIAL_TTL_SECONDS:
            raise ValueError("Credential expiry must be in the future and no more than 90 days away.")
        return value

    def _request_id(self, request_id: str | None) -> str:
        return self._text(request_id, "request_id", 128) if request_id is not None else str(uuid.uuid4())

    def _actor(self, connection: Any, actor_operator_id: str | None):
        if actor_operator_id is None:
            return
        row = self._execute(
            connection,
            self._lock("SELECT status FROM operators WHERE operator_id=?"),
            (actor_operator_id,),
        ).fetchone()
        if not row or row["status"] != "active":
            raise OperatorIdentityError("The acting operator is missing or suspended.")

    def _append_attempt(
        self,
        connection: Any,
        *,
        actor_operator_id: str | None,
        operator_id: str | None,
        credential_id: str | None,
        action: str,
        resource: str,
        outcome: str,
        reason_code: str,
        required_scope: str = "",
        request_id: str | None = None,
        occurred_at: float | None = None,
    ):
        try:
            self._execute(
                connection,
                "INSERT INTO operator_access_attempts "
                "(attempt_id,occurred_at,actor_operator_id,operator_id,credential_id,action,resource,"
                "outcome,reason_code,required_scope,request_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(uuid.uuid4()), float(self.clock() if occurred_at is None else occurred_at),
                    actor_operator_id, operator_id, credential_id, action, resource,
                    outcome, reason_code, required_scope, self._request_id(request_id),
                ),
            )
        except Exception:
            raise OperatorAuditUnavailable(
                "Operator audit persistence failed; the operation was rolled back."
            ) from None

    def create_operator(
        self,
        operator_id: str,
        display_name: str,
        *,
        actor_operator_id: str | None = None,
        request_id: str | None = None,
    ) -> dict:
        operator_id = self._text(operator_id, "operator_id", 128)
        display_name = self._text(display_name, "display_name", 160)
        now = float(self.clock())
        with self.store._session() as connection:
            self._begin(connection)
            self._actor(connection, actor_operator_id)
            self._execute(
                connection,
                "INSERT INTO operators(operator_id,display_name,status,created_at,updated_at) "
                "VALUES(?,?,'active',?,?)",
                (operator_id, display_name, now, now),
            )
            self._append_attempt(
                connection, actor_operator_id=actor_operator_id, operator_id=operator_id,
                credential_id=None, action="operator.create", resource="operator:" + operator_id,
                outcome="allowed", reason_code="operator_created", request_id=request_id,
                occurred_at=now,
            )
        return self.get_operator(operator_id)

    def get_operator(self, operator_id: str) -> dict | None:
        operator_id = self._text(operator_id, "operator_id", 128)
        with self.store._session() as connection:
            row = self._execute(
                connection,
                "SELECT operator_id,display_name,status,created_at,updated_at "
                "FROM operators WHERE operator_id=?",
                (operator_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_credential(self, credential_id: str) -> dict | None:
        credential_id = self._text(credential_id, "credential_id", 128)
        with self.store._session() as connection:
            row = self._execute(
                connection,
                "SELECT credential_id,operator_id,label,scopes_json,created_at,expires_at,"
                "revoked_at,rotated_from_credential_id FROM operator_credentials WHERE credential_id=?",
                (credential_id,),
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["scopes"] = json.loads(item.pop("scopes_json"))
        return item

    def issue_credential(
        self,
        operator_id: str,
        label: str,
        scopes: Any,
        expires_at: float,
        *,
        actor_operator_id: str | None = None,
        request_id: str | None = None,
    ) -> dict:
        operator_id = self._text(operator_id, "operator_id", 128)
        label = self._text(label, "label", 80)
        scopes_list = self._scopes(scopes)
        now = float(self.clock())
        expiry = self._expiry(expires_at, now)
        token = self._text(self.token_factory(), "generated token", 128)
        if not token.startswith("uxop_") or len(token) < 32:
            raise ValueError("Token factory must return a high-entropy uxop_ credential.")
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        credential_id = str(uuid.uuid4())
        with self.store._session() as connection:
            self._begin(connection)
            operator = self._execute(
                connection,
                self._lock("SELECT status FROM operators WHERE operator_id=?"),
                (operator_id,),
            ).fetchone()
            if not operator or operator["status"] != "active":
                raise OperatorIdentityError("Credential target operator is missing or suspended.")
            self._actor(connection, actor_operator_id)
            self._execute(
                connection,
                "INSERT INTO operator_credentials"
                "(credential_id,operator_id,label,token_sha256,scopes_json,created_at,expires_at,revoked_at,rotated_from_credential_id) "
                "VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                (credential_id, operator_id, label, token_hash,
                 json.dumps(scopes_list, separators=(",", ":")), now, expiry),
            )
            self._append_attempt(
                connection, actor_operator_id=actor_operator_id, operator_id=operator_id,
                credential_id=credential_id, action="credential.issue", resource="credential:" + credential_id,
                outcome="allowed", reason_code="credential_issued", request_id=request_id,
                occurred_at=now,
            )
        return {
            "credential_id": credential_id, "operator_id": operator_id, "label": label,
            "scopes": scopes_list, "created_at": now, "expires_at": expiry, "token": token,
        }

    def rotate_credential(
        self,
        credential_id: str,
        expires_at: float,
        *,
        actor_operator_id: str | None = None,
        request_id: str | None = None,
    ) -> dict:
        credential_id = self._text(credential_id, "credential_id", 128)
        now = float(self.clock())
        expiry = self._expiry(expires_at, now)
        new_token = self._text(self.token_factory(), "generated token", 128)
        if not new_token.startswith("uxop_") or len(new_token) < 32:
            raise ValueError("Token factory must return a high-entropy uxop_ credential.")
        new_hash = hashlib.sha256(new_token.encode("utf-8")).hexdigest()
        new_id = str(uuid.uuid4())
        with self.store._session() as connection:
            self._begin(connection)
            old = self._execute(
                connection,
                self._lock(
                    "SELECT c.credential_id,c.operator_id,c.label,c.scopes_json,c.revoked_at,"
                    "o.status AS operator_status FROM operator_credentials c "
                    "JOIN operators o ON o.operator_id=c.operator_id WHERE c.credential_id=?",
                    "c,o",
                ),
                (credential_id,),
            ).fetchone()
            if not old:
                raise OperatorIdentityError("Credential does not exist.")
            if old["revoked_at"] is not None:
                raise OperatorIdentityError("Credential is already revoked.")
            if old["operator_status"] != "active":
                raise OperatorIdentityError("Credential owner is suspended.")
            self._actor(connection, actor_operator_id)
            updated = self._execute(
                connection,
                "UPDATE operator_credentials SET revoked_at=? WHERE credential_id=? AND revoked_at IS NULL",
                (now, credential_id),
            )
            if updated.rowcount != 1:
                raise OperatorIdentityError("Credential rotation lost its concurrency claim.")
            scopes_list = json.loads(old["scopes_json"])
            self._execute(
                connection,
                "INSERT INTO operator_credentials"
                "(credential_id,operator_id,label,token_sha256,scopes_json,created_at,expires_at,revoked_at,rotated_from_credential_id) "
                "VALUES(?,?,?,?,?,?,?,NULL,?)",
                (new_id, old["operator_id"], old["label"], new_hash,
                 json.dumps(scopes_list, separators=(",", ":")), now, expiry, credential_id),
            )
            self._append_attempt(
                connection, actor_operator_id=actor_operator_id, operator_id=old["operator_id"],
                credential_id=credential_id, action="credential.rotate", resource="credential:" + credential_id,
                outcome="allowed", reason_code="credential_revoked_by_rotation", request_id=request_id,
                occurred_at=now,
            )
            self._append_attempt(
                connection, actor_operator_id=actor_operator_id, operator_id=old["operator_id"],
                credential_id=new_id, action="credential.rotate", resource="credential:" + new_id,
                outcome="allowed", reason_code="replacement_credential_issued", request_id=request_id,
                occurred_at=now,
            )
        return {
            "credential_id": new_id, "operator_id": old["operator_id"], "label": old["label"],
            "scopes": scopes_list, "created_at": now, "expires_at": expiry,
            "rotated_from_credential_id": credential_id, "token": new_token,
        }

    def revoke_credential(
        self,
        credential_id: str,
        *,
        actor_operator_id: str | None = None,
        request_id: str | None = None,
    ) -> bool:
        credential_id = self._text(credential_id, "credential_id", 128)
        now = float(self.clock())
        with self.store._session() as connection:
            self._begin(connection)
            self._actor(connection, actor_operator_id)
            row = self._execute(
                connection,
                self._lock("SELECT operator_id,revoked_at FROM operator_credentials WHERE credential_id=?"),
                (credential_id,),
            ).fetchone()
            if not row:
                self._append_attempt(
                    connection, actor_operator_id=actor_operator_id, operator_id=None,
                    credential_id=None, action="credential.revoke", resource="credential:" + credential_id,
                    outcome="denied", reason_code="credential_not_found", request_id=request_id,
                    occurred_at=now,
                )
                return False
            if row["revoked_at"] is not None:
                self._append_attempt(
                    connection, actor_operator_id=actor_operator_id, operator_id=row["operator_id"],
                    credential_id=credential_id, action="credential.revoke", resource="credential:" + credential_id,
                    outcome="denied", reason_code="credential_already_revoked", request_id=request_id,
                    occurred_at=now,
                )
                return False
            updated = self._execute(
                connection,
                "UPDATE operator_credentials SET revoked_at=? WHERE credential_id=? AND revoked_at IS NULL",
                (now, credential_id),
            )
            if updated.rowcount != 1:
                raise OperatorIdentityError("Credential revocation lost its concurrency claim.")
            self._append_attempt(
                connection, actor_operator_id=actor_operator_id, operator_id=row["operator_id"],
                credential_id=credential_id, action="credential.revoke", resource="credential:" + credential_id,
                outcome="allowed", reason_code="credential_revoked", request_id=request_id,
                occurred_at=now,
            )
        return True

    def set_operator_status(
        self,
        operator_id: str,
        status: str,
        *,
        actor_operator_id: str | None = None,
        request_id: str | None = None,
    ) -> bool:
        operator_id = self._text(operator_id, "operator_id", 128)
        if status not in {"active", "suspended"}:
            raise ValueError("Operator status must be active or suspended.")
        now = float(self.clock())
        with self.store._session() as connection:
            self._begin(connection)
            self._actor(connection, actor_operator_id)
            row = self._execute(
                connection,
                self._lock("SELECT status FROM operators WHERE operator_id=?"),
                (operator_id,),
            ).fetchone()
            if not row:
                self._append_attempt(
                    connection, actor_operator_id=actor_operator_id, operator_id=None,
                    credential_id=None, action="operator.status", resource="operator:" + operator_id,
                    outcome="denied", reason_code="operator_not_found", request_id=request_id,
                    occurred_at=now,
                )
                return False
            self._execute(
                connection,
                "UPDATE operators SET status=?,updated_at=? WHERE operator_id=?",
                (status, now, operator_id),
            )
            self._append_attempt(
                connection, actor_operator_id=actor_operator_id, operator_id=operator_id,
                credential_id=None, action="operator.status", resource="operator:" + operator_id,
                outcome="allowed", reason_code="operator_" + status, request_id=request_id,
                occurred_at=now,
            )
        return True

    def authorize(
        self,
        token: Any,
        *,
        action: str,
        resource: str,
        required_scope: str,
        request_id: str | None = None,
        now: float | None = None,
    ) -> dict:
        action = self._text(action, "action", 64, _ACTION_RE)
        resource = self._text(resource, "resource", 256)
        required_scope = self._text(required_scope, "required_scope", 64, _SCOPE_RE)
        request_id = self._request_id(request_id)
        if isinstance(now, bool) or (now is not None and not isinstance(now, (int, float))):
            raise ValueError("now must be a finite Unix timestamp.")
        occurred_at = float(self.clock() if now is None else now)
        if not math.isfinite(occurred_at):
            raise ValueError("now must be a finite Unix timestamp.")
        malformed = not isinstance(token, str) or not token.startswith("uxop_") or len(token) < 32 or len(token) > 512
        token_hash = hashlib.sha256(
            (token if isinstance(token, str) and not malformed else "invalid-operator-token").encode("utf-8")
        ).hexdigest()

        with self.store._session() as connection:
            self._begin(connection)
            row = None
            if not malformed:
                row = self._execute(
                    connection,
                    self._lock(
                        "SELECT c.credential_id,c.operator_id,c.scopes_json,c.expires_at,c.revoked_at,"
                        "o.status AS operator_status FROM operator_credentials c "
                        "JOIN operators o ON o.operator_id=c.operator_id WHERE c.token_sha256=?",
                        "c,o",
                    ),
                    (token_hash,),
                ).fetchone()
            operator_id = row["operator_id"] if row else None
            credential_id = row["credential_id"] if row else None
            scopes = json.loads(row["scopes_json"]) if row else []
            if not row:
                reason = "invalid_credential"
            elif row["revoked_at"] is not None:
                reason = "credential_revoked"
            elif float(row["expires_at"]) <= occurred_at:
                reason = "credential_expired"
            elif row["operator_status"] != "active":
                reason = "operator_suspended"
            elif required_scope not in scopes:
                reason = "scope_missing"
            else:
                reason = "authorized"
            allowed = reason == "authorized"
            self._append_attempt(
                connection, actor_operator_id=operator_id, operator_id=operator_id,
                credential_id=credential_id, action=action, resource=resource,
                outcome="allowed" if allowed else "denied", reason_code=reason,
                required_scope=required_scope, request_id=request_id, occurred_at=occurred_at,
            )
        return {
            "allowed": allowed, "operator_id": operator_id, "credential_id": credential_id,
            "scopes": scopes, "reason_code": reason, "request_id": request_id,
        }

    def list_access_attempts(self, limit: int = 100) -> list[dict]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer between 1 and 500.")
        with self.store._session() as connection:
            rows = self._execute(
                connection,
                "SELECT attempt_id,occurred_at,actor_operator_id,operator_id,credential_id,action,"
                "resource,outcome,reason_code,required_scope,request_id "
                "FROM operator_access_attempts ORDER BY occurred_at DESC,attempt_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]
