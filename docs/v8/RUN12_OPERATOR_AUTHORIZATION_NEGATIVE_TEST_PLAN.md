# V8 Run 12 — Operator authorization negative-test gate

Date: 2026-12-20
Repository: `soueilouay-creator/uneXxxx`
Branch: `upgrade/v8-recovery-inspection-20261126`

## Scope and evidence

This is a documentation-only security gate. The inspected implementation is
`unexpected_runtime/operator_identity.py`, with tests in
`tests/test_operator_identity.py`.

The current service exposes administrative operations that accept an optional
`actor_operator_id`. The current `_actor()` helper accepts omission and, when
an ID is supplied, checks only that the operator exists and is active. This is
not proof that the caller is authenticated or has `operator:manage`.

Credential `authorize()` validates a credential's scopes, but the administrative
methods do not require a verified authorization result. Therefore this
credential mechanism must not be treated as a human operator session or as
permission to administer operator identities.

## Required remediation contract

Before exposing operator administration through HTTP, MCP, Studio, or another
remote interface:

1. Resolve the actor from a verified authentication context created by the
   trusted service boundary. Never accept an actor identity asserted in a
   request body, query parameter, tool argument, or model output.
2. Require the explicit `operator:manage` capability for every remote
   create, issue, rotate, revoke, suspend, and status operation.
3. Keep first-operator bootstrap separate from ordinary administration:
   it must be a private, one-time deployment operation, unavailable through
   public HTTP/MCP routes, and disabled after successful initialization.
4. Bind the authenticated actor, target, action, request/idempotency ID and
   outcome to the same transaction as the append-only audit event.
5. Fail closed if actor resolution, authorization, or audit persistence fails.
6. Preserve the existing credential scope checks for runtime operations;
   they do not substitute for operator-management authorization.

## Deterministic negative acceptance tests

The remediation is not accepted until tests prove all of these:

- Missing actor context is rejected for every administrative method.
- A caller-supplied actor ID cannot establish identity.
- An active operator without `operator:manage` is denied.
- A suspended operator is denied even if it previously held the capability.
- A valid operator with `operator:manage` can perform only the permitted action.
- An expired, revoked, malformed, or wrong-scope credential cannot create an
  operator-management context.
- Bootstrap succeeds only through the private one-time bootstrap interface;
  a second bootstrap attempt and all public bootstrap attempts are rejected.
- Audit failure rolls back the protected mutation.
- Concurrent bootstrap/issuance/revocation attempts cannot produce two winners
  or an unaudited state transition.
- Existing operators, credentials, tasks, memory, and workflow records remain
  readable after additive schema changes.

Tests must use disposable SQLite/PostgreSQL fixtures and synthetic identities.
No production credential, live operator, database, or service may be used.

## Release boundary

Until these tests pass on the exact core PR head and the authenticated actor
context is wired through the actual HTTP/MCP boundary, operator provisioning
must remain inaccessible remotely. A successful unit test of credential
scope validation alone is insufficient.

No runtime code, schema, data, deployment, secret, or production setting was
changed in this run.