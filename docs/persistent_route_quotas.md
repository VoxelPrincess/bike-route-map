# Persistent route quotas

Backend contract for `POST /api/v1/route`. Implemented in PR 2; deployment and
frontend integration are separate release steps. The journal stores reservations,
not routes or coordinates.

## 1. Limits

| # | Control | Default | Scope / Python constant |
| --- | --- | --- | --- |
| **1** | **Concurrent routes** | **10 slots, no queue** | Process; `DEFAULT_SLOTS` |
| **2** | **Browser allowance** | **3 attempts / rolling 24 h** | Shared journal; `DEFAULT_BROWSER_LIMIT` |
| **3** | **ORS attempt window** | **10 / rolling 60 s** | Process; `DEFAULT_ORS_ATTEMPTS` |
| 4 | Blob check window | 30 / rolling 60 s | Process; `DEFAULT_BLOB_CHECKS` |
| 5 | Public allowance | 1,500 attempts / rolling 24 h | Shared journal; `DEFAULT_PUBLIC_LIMIT` |
| 6 | Blob operation deadline | 1 s for the complete reservation | `DEFAULT_OPERATION_DEADLINE_SECONDS` |
| 7 | Conditional writes | At most 3 per reservation | `MAX_CONDITIONAL_WRITES` |

The first three controls are the immediate constraints for a visitor or burst;
this is not a forecast of real traffic. The working default is ten slots, without
a queue.

Listed test clients have a separate browser allowance: by default, 30 reservations
per rolling 24 hours instead of 3. Their reservations still consume the shared
1,500 allowance; slot, ORS minute and Blob-check limits remain unchanged.

Defaults are defined in [quota_accounting.py](../backend/quota_accounting.py).
Limits and slots can be injected through Python constructors. Environment
overrides are supported only for the test-client list and its browser allowance
(see Configuration below); other limits and slots are not read from environment
variables. Process limits reset on restart and multiply with workers/replicas.
They are not global spending caps.

The intended 500-attempt provider reserve is not a separate application counter
or a guaranteed remaining ORS balance. Calls outside this journal are not counted.

## 2. Admission

![Route quota admission](diagrams/route_quota_flow.png)

[Graphviz source](diagrams/route_quota_flow.dot)

1. Validate API availability, request, ORS configuration and `X-Route-Client`.
2. Acquire a slot without waiting. Reserve an ORS minute mark, then a Blob check
   mark. A full local window rejects the request before any Blob operation.
3. Read one journal body and its matching ETag. Discard expired entries in memory
   and check both the public and browser allowances.
4. Append one reservation, counted by both allowances, and write with `If-Match`.
   A confirmed 412 restarts the read/check/write sequence, up to three writes total.
5. Only a confirmed write permits one ORS call. Release the slot on exit.

The client ID is a soft-limit key, not authentication. Trim outer whitespace,
accept one optional brace pair and normalize to lowercase `8-4-4-4-12` UUID form.
Missing/invalid IDs are rejected; the server does not assign a replacement.
Frontend generation and persistence in origin-local `localStorage` belong to #42.

## 3. Journal and failures

Use one private Azure Blob journal. The planned deployment is Hot LRS in Sweden
Central; this document does not establish that the resource exists.

Before enabling traffic, initialize `{"reservations":[]}` once. Each entry contains
`reservation_id`, normalized `client_id` and a UTC `timestamp` ending in `Z`.
An entry expires at age 86,400 seconds, not at midnight. Successful reservation
writes omit expired entries; budget denials do not rewrite the journal.
Missing or malformed journals fail closed and are never automatically recreated.

| Outcome | ORS minute mark | Daily reservation | ORS call |
| --- | --- | --- | --- |
| Busy / full ORS window | Not added | Not added | No |
| Full Blob-check window | Rolled back | Not added | No |
| Daily denial, read failure or confirmed third 412 | Rolled back | Not added by this request | No |
| Write started, outcome unknown | Retained until local expiry/restart | Retained if persisted | No |
| Confirmed write, including later ORS error/timeout | Retained until local expiry/restart | Retained until expiry | Once |

Rollback removes this request's minute mark by reservation ID. An already placed
Blob-check mark is never refunded. Confirmed 412 retries share that mark and the
same overall deadline. They do not retry ORS.

The accountant holds a process-local `asyncio.Lock` during the journal read,
quota check and conditional write. The lock is released before the route
handler calls ORS. ETag checks still protect writes across accountants or replicas.

`asyncio.wait_for` controls the overall deadline and cancels the reservation
operation on expiry. The deadline includes lock acquisition, `download_blob()`, complete
body consumption through sequential `chunks()`, conditional writes and
confirmed-412 retries. A read timeout does not replace this deadline.

Connection/read timeout values passed to each SDK operation are bounded by the
remaining budget at its start. A server-side SDK timeout is separate.
Cancellation cannot prove that Azure did not persist a write. Unknown writes
are not retried or compensated, and must not lead to ORS. The Azure SDK retry
policy is configured with all retry counters set to zero.

## 4. API and logs

Quota errors retain the route envelope:

```json
{"status":"error","mode":"live","route":null,"surface":null,"error":{"code":"<code>","message":"<message>"}}
```

| Code | HTTP | `Retry-After` in seconds |
| --- | ---: | --- |
| `client_id_required` | 400 | Absent |
| `route_busy` | 429 | 1; does not promise a free slot |
| `route_rate_limited` | 429 | Next ORS minute-mark expiry |
| `quota_check_rate_limited` | 429 | Next Blob-check mark expiry |
| `browser_quota_exhausted` | 429 | Next browser reservation expiry |
| `public_quota_exhausted` | 429 | Next public expiry; later expiry if both budgets are full |
| `quota_store_unavailable` | 503 | Absent |

`Retry-After` is rounded up to at least one second and means when to check again,
not guaranteed admission. CORS exposes it to JavaScript. Production origins and
browser verification remain #42 work. Clients should branch on `error.code`;
screen wording and browser-console behavior are not defined by backend messages.

| Event | Level |
| --- | --- |
| `route_completed`, HTTP 200, `status=ok` | INFO |
| Expected limits; `client_id_required` | INFO |
| `status=partial`; transient storage/ORS failure; missing journal | WARNING |
| Corrupt journal; unexpected route exception | ERROR |

For expected limits, emit the first event immediately and summarize only suppressed
repeats after 10 seconds: `code`, `interval_seconds`, `count`. The first event is
not counted again; summaries have no `request_id`. Client-ID errors and service
failures are not aggregated. This does not suppress Uvicorn access logs.

Individual events contain `request_id`, `code`, `http_status`,
`retry_after_seconds`, `duration_seconds`, `conditional_write_conflicts`,
`ors_call_started` and `reservation_outcome` (`confirmed`, `rejected`, `unknown`,
`not_attempted`). `lock_wait_ms` measures elapsed time before the
accountant acquires the lock. `reservation_ms` includes that wait and
measures the complete reservation. If the lock wait times out, both fields
cover that wait. Both are unset when admission rejects the request before
reservation. `failure_kind` is included where applicable. A started ORS call
does not prove provider receipt. Do not log keys, coordinates or browser UUIDs,
including fragments. Log retention and email alerts are unchanged.

## 5. Configuration and evidence

| Environment setting | Purpose / default |
| --- | --- |
| `ENABLE_ROUTE_API` | Existing operator switch |
| `AZURE_STORAGE_CONNECTION_STRING` | Server-side storage credential; never expose or commit it |
| `ROUTE_QUOTA_CONTAINER` | `route-quota` |
| `ROUTE_QUOTA_BLOB` | `journal.json` |
| `ROUTE_TEST_CLIENT_IDS` | Comma-separated UUIDs, normalized by the backend; empty by default (no exceptions). Invalid entries are ignored. |
| `ROUTE_TEST_BROWSER_LIMIT` | Positive integer; default `30` reservations per rolling 24 h for listed clients |

Test-client settings are server-side only. Keep actual UUIDs out of committed
files and frontend configuration.

Missing storage configuration fails closed. Keep the legacy `/analyze-surface`
endpoint disabled in public deployment; this quota accounting covers `/api/v1/route`.

Run the backend gates from `backend/`:

```sh
./.venv/bin/python -m mypy --config-file mypy.ini
./.venv/bin/python -m unittest discover -s tests -v
```

See [integration tests](../backend/tests/test_route_quota_integration.py),
[accounting tests](../backend/tests/test_quota_accounting.py),
[adapter tests](../backend/tests/test_quota_store.py) and the
[integrated mock report](../backend/tests/route_quota_load_2026-12-08.md).
That single local comparison reached three mock ORS calls at each slot setting;
ETag conflicts caused additional 503 responses. It does not validate Azure,
live ORS or a publication slot count. Current CI results must be checked on the
final PR revision, not inferred from this document.

## 6. Release boundary

- **PR 2:** backend accounting, HTTP contract, logs and local tests.
- **#42:** stable UUID/header, screen messages, `Retry-After` countdown, manual
  retry, A/B persistence and expected-limit console behavior are implemented.
  Production CORS is on `main`. Remaining release steps are in [DEPLOY.md](../DEPLOY.md).
- **Before public traffic:** storage provisioning and journal initialization,
  secret configuration, Azure cancellation/contention and scale-to-zero checks,
  publication slot selection, cost alerts and a tested stop procedure. Live ORS
  calls require separate approval. No queue or automatic route retry is added.

[← README](../README.md)
