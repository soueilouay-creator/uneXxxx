# Read-only operator recovery-inspection scope

**Date:** 2026-11-29  
**Status:** Implemented on the core feature branch; not configured on Render and not deployed.

## Purpose

Provide a least-privilege credential for inspecting one explicitly identified workflow's persisted recovery evidence. This is a scoped service credential, not proof of a named human's identity. It must not be treated as approval authority.

## Route and response

`GET /v1/operator/workflows/{workflow_id}/recovery-inspection`

- The path identifier is restricted to 1–128 ASCII letters, digits, dot, underscore, colon or hyphen; slash and query-derived identifiers are not accepted.
- The handler calls the existing `inspect_workflow_recovery` read-only helper.
- The response contains only its sanitized checkpoint/stage/approval projection. It never returns payloads, results, provider prompts, raw attempt tokens or secrets.
- `automatic_replay_permitted` and `inspection_is_authorization` remain false.
- A per-client-IP in-memory limiter applies at the existing 30-request/minute default.
- A missing workflow returns the helper's `not_found` diagnostic; it does not create or mutate a record.

## Credential configuration

Optional environment variable:

`UNEXPECTED_RUNTIME_READONLY_API_TOKEN`

The value must be at least 32 ASCII characters. Store it only in the host secret manager. Do not commit a value, print it in logs, or pass it through the browser's local storage.

## Authorization matrix

| Credential | Exact recovery-inspection GET | Existing `/v1/*` GET routes | POST routes | `POST /mcp` |
|---|---:|---:|---:|---:|
| Full runtime API token | Allow | Existing behavior | Existing behavior | Existing behavior |
| Read-only token | Allow | Deny (401) | Deny (401) | Deny (401) |
| Missing/invalid configured credentials | Deny | Deny | Deny | Deny |

The read-only credential is accepted only by the new exact route. The existing full API token remains unchanged and retains its existing behavior. When the read-only token is absent, the new route remains accessible to the full API token only; existing endpoints are unaffected.

## Boundaries and deployment status

- This route is not wired to the Studio UI, MCP, scheduler, worker or any state-changing operation.
- It does not list all workflows; the caller must already know the workflow ID.
- It does not authorize reconciliation, replay, approval, task invocation or external effects.
- The credential identifies a single configured read-only service principal only by possession of its secret. Per-human identity, rotation, revocation workflow and durable access-attempt auditing remain future requirements.
- No Render environment variable was added, no hosted service was restarted, and no deployment was triggered.
- Live TLS, DNS, authentication and persistence checks remain blocked by the previously documented network/hosted-runtime verification boundary.
