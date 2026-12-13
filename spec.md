# KKRenderBridge — Product & Technical Specification

**Status:** Working specification  
**Repository:** `unlikelyregister-hash/kkrenderbridge`  
**Purpose:** Define a stable automation and rendering bridge for Koikatsu tooling.

## 1. Product vision

KKRenderBridge provides a dependable interface for external tools to request controlled operations in a running Koikatsu environment and receive machine-readable results. The first priority is a robust render request/response workflow that can be consumed by tools such as Koikatsu DressMaker.

## 2. Core responsibilities

- Accept and validate external job requests.
- Coordinate work inside the game/plugin runtime.
- Manage a deterministic, single-instance job queue.
- Load or select the requested character and scene state.
- Apply a supported camera preset.
- Wait for the scene/render state to settle.
- Produce the requested output.
- Return a structured result with enough information for a client to decide whether the job succeeded.

The bridge should not contain DressMaker-specific fitting logic.

## 3. Request/response contract

### 3.1 Request
Define a versioned request document containing at least:
- `schema_version`
- `job_id` (unique per request)
- operation/type
- character/card reference
- camera preset identifier
- output destination
- optional operation parameters

Validate all required fields and reject unsupported versions or invalid paths before execution.

### 3.2 Response
Every accepted request must produce exactly one terminal response containing:
- `schema_version`
- `job_id`
- terminal status (`succeeded` or `failed`)
- output path, when applicable
- structured error code/message, when failed
- timestamps and useful execution metadata

Intermediate state may be exposed separately, but must not be confused with a terminal response.

### 3.3 Atomicity and stale data
- Write response files atomically.
- Ensure clients cannot mistake an old response for the current request.
- Associate every response with the exact request/job ID.
- Verify that output exists and belongs to the current job before reporting success.
- A failed job must never leave a success-shaped response.

## 4. Job lifecycle

Recommended lifecycle:
`submitted → validated → queued → running → succeeded | failed`

Requirements:
- Deterministic queue ordering.
- Single-instance execution unless concurrency is explicitly proven safe.
- Duplicate job IDs are rejected or handled idempotently by a documented policy.
- Timeouts and cancellation behavior are explicit.
- A failed job does not prevent later jobs from running.
- Each job has traceable logs and a terminal result.

## 5. Client integration

Provide a small client/helper library or documented reference implementation that:
- creates a unique job ID;
- writes/submits a valid request;
- waits with a bounded timeout;
- validates response schema and matching job ID;
- distinguishes bridge failure from client timeout;
- verifies output availability.

Document compatibility and version negotiation for clients.

## 6. Camera and rendering

- Maintain a documented list of supported camera presets.
- Record calibration provenance and relevant runtime assumptions.
- Keep render-settling logic explicit and testable.
- Report whether the output was created, replaced, or left unchanged.
- Do not report success merely because a request was accepted.

## 7. Reliability and observability

- Structured logs keyed by job ID.
- Clear error categories for validation, runtime, character loading, camera setup, render, and file output.
- Bounded retries only where retrying is safe.
- No silent swallowing of errors.
- No credentials or sensitive local paths in public diagnostics unless needed and intentionally included.

## 8. Testing strategy

Offline tests:
- request/response schema validation;
- invalid and unsupported request versions;
- duplicate and stale job IDs;
- atomic response writing;
- queue ordering and exactly-one-terminal-result behavior;
- output verification;
- timeout and failure recovery.

Live integration tests:
- controlled game/plugin startup;
- character loading;
- camera preset application;
- render completion;
- output verification;
- recovery after a failed job.

Report offline and live results separately.

## 9. Acceptance criteria

- Valid and invalid requests receive deterministic, schema-valid outcomes.
- Clients can correlate every response with its request.
- Stale output or response files cannot produce false success.
- Successful responses are emitted only after output verification.
- Every accepted job reaches one terminal state.
- One failed job does not corrupt or block the queue.
- The protocol and compatibility policy are documented with examples.

## 10. Scope boundaries

- Preserve the existing file-based transport unless evidence demonstrates it cannot meet reliability requirements.
- Keep game-specific behavior inside the plugin/runtime adapter.
- Keep client-specific workflows outside the bridge.
- Do not claim live render success based only on mocked or offline protocol tests.
