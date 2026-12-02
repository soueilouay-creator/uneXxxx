from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from unexpected_runtime.operator_identity import (
    OperatorAuditUnavailable,
    OperatorIdentityError,
    OperatorIdentityService,
)
from unexpected_runtime.postgres_storage import PostgresStateStore
from unexpected_runtime.storage import StateStore


class SQLiteOperatorIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1_800_000_000.0
        self.store = StateStore(Path(self.temp.name) / "state.sqlite3")
        self.service = OperatorIdentityService(self.store, clock=lambda: self.now)
        self.operator_id = "operator-" + uuid.uuid4().hex
        self.service.create_operator(self.operator_id, "Synthetic Operator")

    def issue(self, *, scopes=("workflow:inspect",), expires_in=3600):
        return self.service.issue_credential(
            self.operator_id,
            "test credential",
            list(scopes),
            self.now + expires_in,
        )

    def test_issue_stores_only_hash_and_authorization_is_scoped_and_audited(self):
        issued = self.issue()
        token = issued["token"]
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()

        with self.store._session() as connection:
            row = connection.execute(
                "SELECT token_sha256,scopes_json FROM operator_credentials WHERE credential_id=?",
                (issued["credential_id"],),
            ).fetchone()
        self.assertEqual(row["token_sha256"], token_hash)
        self.assertNotIn(token, str(dict(row)))
        self.assertNotIn("token_sha256", self.service.get_credential(issued["credential_id"]))

        allowed = self.service.authorize(
            token, action="workflow.inspect", resource="workflow:test-1",
            required_scope="workflow:inspect", request_id="request-allow",
        )
        denied = self.service.authorize(
            token, action="workflow.reconcile", resource="workflow:test-1",
            required_scope="workflow:reconcile", request_id="request-deny",
        )
        invalid = self.service.authorize(
            "not-a-valid-operator-token", action="workflow.inspect",
            resource="workflow:test-1", required_scope="workflow:inspect",
        )
        self.assertTrue(allowed["allowed"])
        self.assertEqual(allowed["operator_id"], self.operator_id)
        self.assertFalse(denied["allowed"])
        self.assertEqual(denied["reason_code"], "scope_missing")
        self.assertFalse(invalid["allowed"])
        self.assertEqual(invalid["reason_code"], "invalid_credential")

        attempts = self.service.list_access_attempts()
        self.assertEqual(len(attempts), 5)  # operator creation, issuance and three attempts
        self.assertEqual({item["reason_code"] for item in attempts} & {
            "authorized", "scope_missing", "invalid_credential"
        }, {"authorized", "scope_missing", "invalid_credential"})
        self.assertNotIn(token, str(attempts))

    def test_expiry_revocation_and_operator_suspension_are_enforced(self):
        expiring = self.issue(expires_in=10)
        suspended = self.issue()
        expired = self.service.authorize(
            expiring["token"], action="workflow.inspect", resource="workflow:test-2",
            required_scope="workflow:inspect", now=self.now + 11,
        )
        self.assertFalse(expired["allowed"])
        self.assertEqual(expired["reason_code"], "credential_expired")

        self.assertTrue(self.service.revoke_credential(suspended["credential_id"]))
        revoked = self.service.authorize(
            suspended["token"], action="workflow.inspect", resource="workflow:test-2",
            required_scope="workflow:inspect",
        )
        self.assertFalse(revoked["allowed"])
        self.assertEqual(revoked["reason_code"], "credential_revoked")

        active = self.issue()
        self.assertTrue(self.service.set_operator_status(self.operator_id, "suspended"))
        blocked = self.service.authorize(
            active["token"], action="workflow.inspect", resource="workflow:test-2",
            required_scope="workflow:inspect",
        )
        self.assertFalse(blocked["allowed"])
        self.assertEqual(blocked["reason_code"], "operator_suspended")

    def test_rotation_revokes_old_token_and_preserves_scopes(self):
        old = self.issue(scopes=("workflow:inspect", "audit:read"))
        rotated = self.service.rotate_credential(old["credential_id"], self.now + 7200)

        old_result = self.service.authorize(
            old["token"], action="workflow.inspect", resource="workflow:test-3",
            required_scope="workflow:inspect",
        )
        new_result = self.service.authorize(
            rotated["token"], action="workflow.inspect", resource="workflow:test-3",
            required_scope="workflow:inspect",
        )
        self.assertFalse(old_result["allowed"])
        self.assertEqual(old_result["reason_code"], "credential_revoked")
        self.assertTrue(new_result["allowed"])
        self.assertEqual(rotated["scopes"], ["audit:read", "workflow:inspect"])
        self.assertEqual(rotated["rotated_from_credential_id"], old["credential_id"])
        self.assertIsNotNone(self.service.get_credential(old["credential_id"])["revoked_at"])

    def test_concurrent_authorizations_are_serialized_and_each_is_audited(self):
        issued = self.issue()
        barrier = threading.Barrier(8)
        results = []
        errors = []
        lock = threading.Lock()

        def attempt(index):
            try:
                barrier.wait(timeout=5)
                result = self.service.authorize(
                    issued["token"], action="workflow.inspect",
                    resource="workflow:concurrent-" + str(index),
                    required_scope="workflow:inspect",
                )
                with lock:
                    results.append(result)
            except Exception as exc:
                with lock:
                    errors.append(type(exc).__name__)

        threads = [threading.Thread(target=attempt, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        self.assertTrue(all(item["allowed"] for item in results))
        self.assertEqual(
            sum(item["action"] == "workflow.inspect" for item in self.service.list_access_attempts(100)),
            8,
        )

    def test_audit_failure_fails_closed_and_rolls_back_credential_rotation(self):
        issued = self.issue()
        with self.store._session() as connection:
            connection.execute(
                "CREATE TRIGGER reject_test_operator_audit BEFORE INSERT ON operator_access_attempts "
                "BEGIN SELECT RAISE(ABORT,'injected audit failure'); END"
            )

        with self.assertRaises(OperatorAuditUnavailable):
            self.service.rotate_credential(issued["credential_id"], self.now + 7200)
        old = self.service.get_credential(issued["credential_id"])
        self.assertIsNone(old["revoked_at"])
        with self.store._session() as connection:
            count = connection.execute("SELECT COUNT(*) AS n FROM operator_credentials").fetchone()["n"]
        self.assertEqual(count, 1)

        with self.assertRaises(OperatorAuditUnavailable):
            self.service.authorize(
                issued["token"], action="workflow.inspect", resource="workflow:audit-failure",
                required_scope="workflow:inspect",
            )

    def test_append_only_guards_and_additive_schema_preserve_legacy_rows(self):
        legacy_store = StateStore(Path(self.temp.name) / "legacy.sqlite3")
        with legacy_store._session() as connection:
            connection.execute(
                "INSERT INTO tasks(task_id,agent_id,status,payload_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                ("legacy-operator-audit-task", "orchestrator", "completed", '{"keep":true}', 1.0, 2.0),
            )
            connection.execute(
                "INSERT INTO agent_memory(agent_id,key,value_json,updated_at) VALUES(?,?,?,?)",
                ("orchestrator", "legacy-operator-audit-memory", '{"keep":true}', 3.0),
            )

        # The new service adds only its own tables, indexes, and triggers.
        service = OperatorIdentityService(legacy_store, clock=lambda: self.now)
        legacy_operator_id = "legacy-operator-" + uuid.uuid4().hex
        service.create_operator(legacy_operator_id, "Legacy preservation fixture")
        issued = service.issue_credential(
            legacy_operator_id, "append-only test", ["workflow:inspect"], self.now + 3600
        )
        service.authorize(
            issued["token"], action="workflow.inspect", resource="workflow:append-only",
            required_scope="workflow:inspect",
        )
        attempt = service.list_access_attempts(1)[0]

        with self.assertRaises(sqlite3.IntegrityError):
            with legacy_store._session() as connection:
                connection.execute(
                    "UPDATE operator_access_attempts SET reason_code='tampered' WHERE attempt_id=?",
                    (attempt["attempt_id"],),
                )
        with self.assertRaises(sqlite3.IntegrityError):
            with legacy_store._session() as connection:
                connection.execute(
                    "DELETE FROM operator_access_attempts WHERE attempt_id=?",
                    (attempt["attempt_id"],),
                )
        with self.assertRaises(sqlite3.IntegrityError):
            with legacy_store._session() as connection:
                connection.execute(
                    "DELETE FROM operator_credentials WHERE credential_id=?",
                    (issued["credential_id"],),
                )

        with legacy_store._session() as connection:
            task = connection.execute(
                "SELECT payload_json FROM tasks WHERE task_id=?",
                ("legacy-operator-audit-task",),
            ).fetchone()
            memory = connection.execute(
                "SELECT value_json FROM agent_memory WHERE agent_id=? AND key=?",
                ("orchestrator", "legacy-operator-audit-memory"),
            ).fetchone()
        self.assertEqual(task["payload_json"], '{"keep":true}')
        self.assertEqual(memory["value_json"], '{"keep":true}')


class PostgresOperatorIdentityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.environ.get("TEST_POSTGRES_DSN")
        if not cls.dsn:
            raise unittest.SkipTest("TEST_POSTGRES_DSN is not configured.")

    def setUp(self):
        self.now = 1_800_000_000.0
        self.store = PostgresStateStore(self.dsn)
        self.service = OperatorIdentityService(self.store, clock=lambda: self.now)
        self.operator_id = "pg-operator-" + uuid.uuid4().hex
        self.service.create_operator(self.operator_id, "Synthetic PostgreSQL Operator")

    def issue(self):
        return self.service.issue_credential(
            self.operator_id, "postgres test", ["workflow:inspect", "audit:read"],
            self.now + 3600,
        )

    def test_postgres_issue_authorize_rotate_revoke_and_audit(self):
        issued = self.issue()
        allowed = self.service.authorize(
            issued["token"], action="workflow.inspect", resource="workflow:pg-test",
            required_scope="workflow:inspect",
        )
        self.assertTrue(allowed["allowed"])

        rotated = self.service.rotate_credential(issued["credential_id"], self.now + 7200)
        old = self.service.authorize(
            issued["token"], action="workflow.inspect", resource="workflow:pg-test",
            required_scope="workflow:inspect",
        )
        new = self.service.authorize(
            rotated["token"], action="workflow.inspect", resource="workflow:pg-test",
            required_scope="workflow:inspect",
        )
        self.assertFalse(old["allowed"])
        self.assertTrue(new["allowed"])
        self.assertTrue(self.service.revoke_credential(rotated["credential_id"]))
        revoked = self.service.authorize(
            rotated["token"], action="workflow.inspect", resource="workflow:pg-test",
            required_scope="workflow:inspect",
        )
        self.assertFalse(revoked["allowed"])
        self.assertEqual(revoked["reason_code"], "credential_revoked")
        self.assertGreaterEqual(len(self.service.list_access_attempts(100)), 8)

    def test_postgres_concurrent_rotation_has_one_winner_and_audit_is_append_only(self):
        issued = self.issue()
        barrier = threading.Barrier(8)
        outcomes = []
        lock = threading.Lock()

        def rotate():
            try:
                store = PostgresStateStore(self.dsn)
                service = OperatorIdentityService(store, clock=lambda: self.now)
                barrier.wait(timeout=10)
                result = service.rotate_credential(issued["credential_id"], self.now + 7200)
                value = ("success", result)
            except OperatorIdentityError:
                value = ("rejected", None)
            except Exception as exc:
                value = ("error", type(exc).__name__)
            with lock:
                outcomes.append(value)

        threads = [threading.Thread(target=rotate) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(sum(item[0] == "success" for item in outcomes), 1)
        self.assertEqual(sum(item[0] == "rejected" for item in outcomes), 7)
        self.assertEqual(sum(item[0] == "error" for item in outcomes), 0)

        replacement = next(item[1] for item in outcomes if item[0] == "success")
        self.assertTrue(self.service.authorize(
            replacement["token"], action="workflow.inspect", resource="workflow:pg-race",
            required_scope="workflow:inspect",
        )["allowed"])

        attempt = self.service.list_access_attempts(1)[0]
        with self.assertRaises(Exception):
            with self.store._session() as connection:
                connection.execute(
                    "UPDATE operator_access_attempts SET reason_code='tampered' WHERE attempt_id=%s",
                    (attempt["attempt_id"],),
                )


if __name__ == "__main__":
    unittest.main()
