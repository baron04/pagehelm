---
title: Deployment & Operations
description: Packaging and runtime deployment contract, graceful shutdown probes, SQLite WAL backup and isolated restore, INDETERMINATE reconciliation, spend caps, OTLP telemetry, and troubleshooting.
---

This page covers how PageHelm packages for production and operates at runtime: deployment contract (bring your own CI/CD, container platform, or reverse proxy), health probes and graceful drain, SQLite consistent backups and restores, `INDETERMINATE` write reconciliation, three-tier spend limits, content-free telemetry, and troubleshooting.

## 1. Packaging & Deployment Contract

PageHelm does not prescribe a vendor-specific deployment tool or SSH push script—deploy it through your organization's existing CI/CD pipeline, container platform (Kubernetes, ECS, Cloud Run, Docker), or Python application server:

- **Standard artifact:** Build the frontend runtime bundle and immutable Python wheel (`scripts/build_panel.py --install`, `scripts/build_runtime.py --skip-build`, `bash scripts/check_wheels.sh`). The wheel bundles `assistant.js` and `trace_replay.html` directly inside `web_operation_agent.web_runtime`.
- **Same-origin reverse proxy:** Mount `/woa-agent/*` and `/woa-agent-boot/bootstrap` under the host application's own origin so the browser session stays same-origin and never forwards raw credentials across domains.
- **Persistent state volume & optional ASGI / storage SPIs:** Mount a single-writer local volume for the SQLite WAL state directory (sessions, mutation journal, spend ledger, write rate-limit ledger, audit log) and run a single active writer per SQLite volume (e.g., `replicas: 1` with `Recreate` in Kubernetes). For high-concurrency SSE deployments, expose the zero-dependency pure ASGI 3.0 gateway via `LiveProductServer.create_asgi_app()` or `web_operation_agent.transport.asgi_gateway.create_asgi_app` under Uvicorn/Hypercorn—`RemoteSessionChannel` automatically notifies the attached `SessionEventBus` so both `/events` and `/timeline?wait=1` wait non-blockingly—and extend via the runtime-checkable SPIs in `web_operation_agent.state.ports` (`SessionStorePort`, `MutationJournalPort`, `SpendCapPort`, `SessionEventBus`, `InProcessEventBus`, atomic Lua `RedisWriteRateLimit`, and multiplexed `RedisEventBus`).
- **Write switches & provider resilience:** Form prefill and adapter-reviewed writes (requiring visible single-use confirmation cards and same-actor readback) are enabled by default; control rollout safely via environment variables (`WOA_READ_ONLY=true`, `WOA_WRITE_ACTORS`, `WOA_WRITE_LIMIT_PER_HOUR`, `WOA_DAILY_ALLOWANCE_CNY`) injected from your secret manager, keeping user-facing source lookup disabled in production. Upstream model calls are protected by `ProviderRuntimeGuard` (concurrency semaphore, optional 60s sliding-window RPM limit, and a 3-state `Closed -> Open -> Half-Open` single-probe circuit breaker), optional `FallbackChat` failover, and audited jittered exponential backoff retries inside the turn loop for safe transient errors (honoring `Retry-After` and never retrying unknown post-dispatch timeouts).

## 2. Graceful Shutdown and Health Probes (`/healthz` & `/readyz`)

`gateway.py` exposes unauthenticated probes for container orchestrators and reverse proxies:

| Endpoint | Healthy response | Behavior after `SIGTERM` drain starts |
| --- | --- | --- |
| `GET /healthz` | `200` `{"ok": true, "protocol": 1, "schema_version": 1}` | Process liveness probe |
| `GET /readyz` | `200` `{"ready": true, "accepting_sessions": true, "session_count": N}` | Switches to HTTP `503` (`ready: false`, `accepting_sessions: false`), stops accepting new turns, and waits for in-flight dispatch/readback up to `shutdown_drain_timeout_s` |

## 3. SQLite Consistent Backup and Isolated Restore

Session stores, mutation journals, and spend ledgers use WAL-mode SQLite. **Do not `cp` live `-wal` database files directly.** Use `web_operation_agent.composition.operations` (`src/web_operation_agent/composition/operations.py`):

- **Backup bundle:** Creates a `0o700` directory with `manifest.json` (`BACKUP_SCHEMA_VERSION = 1`), SHA-256 digests for all database files, and `PRAGMA quick_check` validation.
- **No credentials:** Bundles contain runtime ledgers and digests only—no model keys, cookies, or replayable tokens.
- **Isolated restore:** `restore` writes only to a fresh target directory (never overwriting a live runtime directory) and requires `--writer-isolated` to confirm writer isolation. Restored `mutation_journal` records serve as reconciliation evidence only, never replay authority.

```bash
.venv/bin/python -m web_operation_agent.composition.operations inspect --help
.venv/bin/python -m web_operation_agent.composition.operations backup --help
.venv/bin/python -m web_operation_agent.composition.operations verify --help
.venv/bin/python -m web_operation_agent.composition.operations restore --writer-isolated --help
```

## 4. Reconciling `INDETERMINATE` Writes

When a write records `mutation_claimed` (`dispatching` or `indeterminate`) in `SQLiteMutationJournal` and the external call times out or disconnects, the framework **never retries automatically** because a single read cannot prove whether the prior backend transaction rolled back or is still committing.

Use `web_operation_agent.business.operations` (`src/web_operation_agent/business/operations.py`) or the session API to reconcile:

1. **Inspect unresolved items (`list`):** Lists each unresolved item's `proposal_digest`, last stage, captured `result_digest`, and actor digest.
2. **Read-only check (`reconcile`):** Runs a read-only check as the original actor (`dispatches: 0`, `journal_changed: False`) and reports whether human confirmation is still needed (`requires_human`).
3. **Record the resolution:**
   - **Offline/stopped-writer CLI** (dry-run by default; requires both `--apply` and `--writer-stopped` to modify the journal):
     ```bash
     .venv/bin/python -m web_operation_agent.business.operations list --help
     .venv/bin/python -m web_operation_agent.business.operations resolve --writer-stopped --help
     ```
   - **Online session API:** An authorized operator submits the finding to `POST /v1/sessions/<id>/reconciliations`, appending the outcome to the session timeline.

## 5. Three-Tier Budget and Spend Controls

`src/web_operation_agent/modeling/spend.py` and `src/web_operation_agent/execution/budget.py` enforce three independent layers:

| Layer | Component | Scope | Persistence & boundary behavior |
| --- | --- | --- | --- |
| Turn budget | `TurnBudget` | Single turn (`steps`, `seconds`) | Shared atomic step count and monotonic clock across API, SQL, and UI stages; retries count as steps |
| Daily actor allowance | `DailyAllowance` | Per day + per actor principal | Checked before dispatch; reconstructed from persisted daily ledger after process restart |
| Atomic ledger cap | `SQLiteSpendCap` + `SpendMeter` | Process/deployment spend ledger (default `turn_reserve_cny = 0.02`) | Atomically reserves minimum headroom before model calls and records actual token cost on completion |

## 6. Content-Free Telemetry and Turn Diagnostics

### Prometheus `/metrics`, W3C `traceparent`, and OTLP Telemetry (`RuntimeObservability`)

`src/web_operation_agent/modeling/observability.py` provides content-free Prometheus metrics, W3C Trace Context propagation, and asynchronous OTLP/HTTP export (`woa-otel-export` daemon thread, default bounded queue size `1024`) without user prompts, cookies, or business table payloads:

- **Prometheus endpoint (`GET /metrics`):** Exposes standard `0.0.4` text metrics including whitelisted `woa_turns_total{status=...}`, `woa_turn_duration_seconds` histograms, `woa_provider_retries_total`, `woa_indeterminate_writes_total`, `woa_exports_dropped_total`, active sessions, and circuit breaker state.
- **W3C `traceparent` propagation:** Both gateways parse or mint a valid W3C `traceparent` header, echo it in responses, link inbound trace/parent span IDs into OTLP spans, and forward `traceparent` on outbound `ChatModel` requests.
- **Built-in counters & alerts:** Tracks `turns`, `failed_turns`, `provider_failures`, `provider_deadlines`, `provider_retries`, `indeterminate_writes`, `stale_runs_reaped`, `maintenance_failures`, `exports_failed`, `exports_dropped`, and `alerts_failed`; supports `otlp_endpoint`, `alert_webhook`, and `cost_alert_cny` (positive float up to `1_000_000`).

### Single-Turn Diagnostics (`TurnTrace` & `trace_replay.html`)

- **`TurnTrace` (`execution/turn_trace.py`):** Records `stage_timings`, `tool_timings`, `first_route_kind`, `stop_reason`, and `checks`, audited and rescanned at `url_decode_depth=3` before writing.
- **`trace_replay.html` (`state/traceview.py`):** Generates a static redacted replay page from the append-only `SessionLedger`, projecting only `VISIBLE_EVENTS` (`approval_requested`, `approval_decided`, `tool_call`, `application_entered`, `action_receipt`, `write_permitted`, `success_claim`, `run_finished`, `product_verification`, etc.).

## 7. Troubleshooting

| Symptom | Common cause | Diagnosis | Resolution |
| --- | --- | --- | --- |
| `/bootstrap` returns `401` / `403` | Expired host login or proxy stripped auth headers | Check `start.final_statuses` and reverse proxy headers | Re-authenticate in the host app and verify header forwarding |
| `/v1/runtime/assistant.js` returns `404` (`runtime_unavailable`) | Built frontend runtime asset missing | Inspect JSON error `code` | Run `python scripts/build_runtime.py` before starting the gateway |
| Action or approval returns `409` | Duplicate tab triggered Web Locks rotation, or `approval_id` replayed | Inspect `woa.assistant.tab.v1` and latest `/timeline` events | Refresh the panel conversation or confirm a newly generated approval card |
| Turn ends early with `step_budget` or `wall_budget` | Broad query caused repeated pagination or excessive UI exploration | Inspect `TurnTrace` `stage_timings` and `stop_reason` | Narrow filters, use summary/SQL tools, or raise configured budget |
| `INDETERMINATE` entry in journal | Timeout or disconnect after `mutation_claimed` | Run `business.operations list` | Verify outcome in the target system, then run `resolve --writer-stopped --apply` or `POST /reconciliations` |
| `/readyz` returns `503` | Process draining on shutdown or upstream readiness failed | Run `curl -i /readyz` | Wait for drain completion or check model/backend connectivity |
