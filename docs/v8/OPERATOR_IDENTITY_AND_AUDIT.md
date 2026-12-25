# Operator identity and access audit

## Purpose

This increment adds a per-person operator identity and credential lifecycle foundation to the existing V8 runtime. It is additive and does not replace the current runtime bearer token, read-only recovery token, approval authority, or HTTP route contracts.

## Data model

- operators: stable operator subject ID, display name, and active/suspended state.
- operator_credentials: one credential per operator/device or integration, a SHA-256 digest of a high-entropy bearer token, explicit scopes, creation/expiry timestamps, one-way revocation, and an optional predecessor credential ID.
- operator_access_attempts: append-only issue, rotate, revoke, status-change, allow, and deny records.

Audit rows contain the actor and subject IDs, credential ID when known, bounded action/resource labels, outcome, reason code, required scope, request ID, and timestamp. They do not contain raw credentials, request bodies, prompts, provider payloads, IP addresses, or user-agent strings.

## Credential lifecycle

- Credentials are generated as high-entropy uxop_ tokens. The raw token is returned once by the issuance/rotation method and is never stored.
- Only the SHA-256 digest is persisted. Credential metadata reads omit the digest.
- Scopes are explicit and unique. Expiry must be in the future and no more than 90 days away.
- Rotation revokes the predecessor and inserts its replacement in one database transaction. The predecessor cannot be used after the rotation commits.
- Revocation is one-way. Credential rows cannot be deleted or have identity, scope, token digest, label, or expiry rewritten.
- Suspending an operator denies all of that operator's credentials without deleting records. Re-activation is an explicit state change; individual credentials can still be revoked separately.

## Audit and transaction guarantees

- Every authorization decision is audited, including invalid-token, expired, revoked, suspended-operator, and missing-scope denials.
- Authorization and its audit insert share one transaction. If the audit insert fails, no authorization result is returned.
- Credential issue, rotation, revocation, operator creation, and operator status changes share a transaction with their audit records. Audit failure rolls the state change back.
- SQLite uses BEGIN IMMEDIATE for serialized writes. PostgreSQL uses row locks and the same transaction boundary.
- Database triggers reject update/delete of access attempts, deletion of operator/credential records, and credential updates other than a single transition from active to revoked.
- PostgreSQL migration 009_operator_identity_access_audit.sql is additive and idempotent. SQLite creates only new tables, indexes, and triggers with IF NOT EXISTS.

## Verification

The deterministic suite covers:

- token hashing and non-disclosure;
- scoped allow/deny decisions;
- invalid, expired, revoked, and suspended-operator denial;
- atomic credential rotation and revocation;
- concurrent SQLite authorization and one-winner PostgreSQL rotation;
- append-only audit and no-delete constraints;
- injected audit-write failure and transaction rollback;
- preservation of pre-existing SQLite task and memory rows.

Run:

    python -m unittest tests.test_operator_identity -v

The CI PostgreSQL 16 full suite and PostgreSQL 17 release-proof job both execute the same parity tests.

## Explicit limits

This is a storage/service foundation, not a completed operator login system.

- It is not yet wired into http_api.py, /mcp, the Studio UI, or the shared-token authorization path.
- No public operator-provisioning endpoint or bootstrap administrator was added.
- The service methods are internal provisioning primitives. actor_operator_id is audit attribution, not proof of an operator:manage permission; callers must remain trusted local provisioning code until a separate role/scope/approval gate is implemented.
- No external identity provider, MFA, session management, or human login flow is configured.
- Existing shared bearer credentials remain in effect until a separately reviewed, backwards-compatible cutover can be performed.
- The hosted PostgreSQL environment is not active or backed up, and the hosted runtime DNS/TLS/authentication path remains unverified. Do not apply migration 009 to hosted data or expose these credentials to the Studio until those prerequisites are independently verified.

No user data, hosted database, secret, deployment, provider API, or production setting was changed. No dependency or paid infrastructure was added.
