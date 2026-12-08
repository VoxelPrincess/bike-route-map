# Integrated route quota mock comparison — 2026-12-08

## Command

Run from the repository root:

```sh
cd backend
PYTHONPATH=. ./.venv/bin/python tests/route_quota_load.py --visitors 20 --delay-ms 100
```

This is one local run with 20 distinct deterministic UUIDs per configuration.
The handler uses an in-memory versioned journal with actual ETag comparisons and
an in-process mock ORS delayed by 100 ms. Socket and HTTP network paths are
blocked by the runner. No Azure Blob or live ORS request was made.

## Configuration

- Slot comparison order: 10, 5, 15. The production integration default remains 1.
- ORS attempt window: 10 per 60 seconds.
- Blob check window: 30 per 60 seconds.
- Public daily allowance: 1,500; browser daily allowance: 3.
- Each visitor uses a distinct UUID; every configuration starts with an empty
  in-memory journal and fresh process-local windows.
- Elapsed time uses `time.monotonic()` and covers the integrated ASGI request wave.

## Raw results

```json
{
  "scope": "Integrated endpoint with in-memory ETag journal and mock ORS; no Azure or live ORS",
  "configuration": {
    "blob_checks_per_60_seconds": 30,
    "browser_daily_limit": 3,
    "default_production_slots": 1,
    "mock_ors_delay_seconds": 0.1,
    "ors_attempts_per_60_seconds": 10,
    "public_daily_limit": 1500,
    "slot_order": [10, 5, 15],
    "visitors_per_run": 20
  },
  "runs": [
    {
      "slots": 10,
      "visitors": 20,
      "duration_seconds": 0.11943145794793963,
      "completed_codes": {
        "quota_store_unavailable": 7,
        "route_busy": 10,
        "success": 3
      },
      "conditional_write_conflicts": 24,
      "quota_store_unavailable": 7,
      "mock_ors_calls": 3,
      "mock_ors_peak_concurrency": 3,
      "mock_ors_delay_seconds": 0.1,
      "timing": "time.monotonic; in-process ASGI and mock ORS only",
      "client_ids": "distinct deterministic UUID per visitor"
    },
    {
      "slots": 5,
      "visitors": 20,
      "duration_seconds": 0.10549233295023441,
      "completed_codes": {
        "quota_store_unavailable": 2,
        "route_busy": 15,
        "success": 3
      },
      "conditional_write_conflicts": 9,
      "quota_store_unavailable": 2,
      "mock_ors_calls": 3,
      "mock_ors_peak_concurrency": 3,
      "mock_ors_delay_seconds": 0.1,
      "timing": "time.monotonic; in-process ASGI and mock ORS only",
      "client_ids": "distinct deterministic UUID per visitor"
    },
    {
      "slots": 15,
      "visitors": 20,
      "duration_seconds": 0.10883529181592166,
      "completed_codes": {
        "quota_store_unavailable": 7,
        "route_rate_limited": 10,
        "success": 3
      },
      "conditional_write_conflicts": 24,
      "quota_store_unavailable": 7,
      "mock_ors_calls": 3,
      "mock_ors_peak_concurrency": 3,
      "mock_ors_delay_seconds": 0.1,
      "timing": "time.monotonic; in-process ASGI and mock ORS only",
      "client_ids": "distinct deterministic UUID per visitor"
    }
  ]
}
```

## Observation

In this single simultaneous wave, all three slot settings reached three mock ORS
calls. The 10- and 15-slot runs each recorded 24 ETag conflicts and seven final
`quota_store_unavailable` responses; the 5-slot run recorded nine conflicts and
two such responses. Additional slots did not increase calls reaching mock ORS
in this run. This highlights conditional-write contention under synchronized
reads and the three-write cap; it is not an Azure or live-ORS measurement and
must not be treated as a publication concurrency decision. The temporary
production default remains one slot.
