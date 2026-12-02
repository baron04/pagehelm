---
title: Configuration & Protocol
description: .env validation rules, write policy expansion, HTTP/SSE endpoints and JSON payloads, panel_contract.json v2, presentation.json, and system hard bounds.
---

This reference covers PageHelm configuration rules, the HTTP/SSE transport protocol, `panel_contract.json` (`protocol: 2`), `presentation.json` UI constants, and system hard limits.

## 1. Configuration (`.env`)

`resolve_pagehelm_environment()` resolves model endpoints, safety modes, and host limits directly from `.env` (or process environment variables), enforcing numeric bounds, HTTPS remote URLs (loopback `http://localhost` / `127.0.0.1` / `host.docker.internal` permitted), and conflict checks. Legacy `pagehelm.toml` files remain supported if present or passed via `--config` (credentials remain forbidden in TOML).

### `.env` Variables

| Variable | Type & constraint | Default & behavior |
| --- | --- | --- |
| `DEEPSEEK_API_KEY`, `DASHSCOPE_API_KEY` / `QWEN_API_KEY`, `OPENAI_API_KEY`, `OLLAMA_API_KEY` | Secret string | Setting a single provider key automatically infers `AGENT_PROVIDER`, official `base_url`, and default `model` |
| `AGENT_PROVIDER` | `"deepseek"` \| `"qwen"` \| `"openai"` \| `"ollama"` \| `"openai-compatible"` | Selects a built-in provider preset explicitly (used for local Ollama or custom gateways) |
| `AGENT_OPENAI_BASE_URL` | `https://...` (or loopback `http://localhost` / `127.0.0.1` / `host.docker.internal`), no userinfo or query | Overrides preset `base_url` (required explicitly for `"openai-compatible"`) |
| `AGENT_OPENAI_MODEL` | Non-empty string (`<= 120` chars), must exist in `policies/prices.json` unless self-hosted | Overrides preset `model` (required explicitly for `"ollama"` and `"openai-compatible"`) |
| `AGENT_OPENAI_API_KEY` | Secret string | Generic OpenAI-compatible API key (optional for `"ollama"` and self-hosted endpoints) |
| `AGENT_MODEL_SELF_HOSTED` | `"true"` \| `"false"`; rejected for `"deepseek"`, `"qwen"`, `"openai"` | `"true"` for `"ollama"`, `"false"` otherwise; uses explicit zero-cost reference pricing instead of `policies/prices.json` |
| `WOA_READ_ONLY` | `"true"` \| `"false"` | Optional kill-switch: defaults to `"false"` (form prefill and adapter-registered writes enabled); set `"true"` to disable all backend writes (conflicts with `WOA_NATIVE_WRITES` fail at startup) |
| `WOA_COMPILED_WRITES_MODE` | `"clean_flat"` \| `"skills_only"` \| `"full"` | Yudao reference adapter setting (`convention_catalog.py`): defaults to `"clean_flat"` (reviewed Skills + statically vetted symmetric flat compiled writes + automatic prefill handover fallback); set `"skills_only"` to restrict API writes strictly to explicit Skills |
| `WOA_SELECTIVE_THINKING` | `"true"` \| `"false"` | Defaults to `"true"`: enables bounded low-effort recovery thinking on supported models (`WOA_SELECTIVE_THINKING_EFFORT=low`, `MAX_CALLS=2`, `MAX_TOKENS=2048`); silently ignored for unsupported/self-hosted models; set `"false"` to disable |
| `WOA_LOCAL_PORT_BASE` / `WOA_LOCAL_RESOURCE_MODE` | Integer port base / `"auto"` \| `"cgroup"` | `./local` launcher overrides: default port is `40000 + slot` and default resource mode is `"auto"` (no privileged cgroup setup); pass `"cgroup"` only for equal-quota cgroup v2 benchmarks |
| `WOA_DAILY_ALLOWANCE_CNY` | Finite float `> 0` and `<= 1,000,000` | Per-actor daily CNY cap (`5.0` hosted, `20.0` local) |
| `WOA_DAILY_TOTAL_CAP_CNY` | Finite float `> 0` and `<= 1,000,000` | Process-wide daily atomic reserve cap (unset = disabled) |
| `WOA_MONTHLY_TOTAL_CAP_CNY` | Finite float `> 0` and `<= 1,000,000` | Process-wide monthly atomic reserve cap (unset = disabled) |
| `WOA_MAX_SESSIONS` | Integer `1..100,000` | Default `300` active sessions per host |
| `WOA_TURN_TIMEOUT_S` | Integer `1..3,600` | Wall-clock turn budget in seconds (default `120`, excluding approval wait) |
| `WOA_WRITE_LIMIT_PER_HOUR` | Integer `1..10,000` | Per-actor ceiling on approved business writes (API writes and native submits) over a rolling hour, shared across that actor's sessions and checked before the approval card; supports `SQLiteWriteRateLimit` (WAL-persisted across restarts) and pluggable `RedisWriteRateLimit` (unset = unlimited) |
| `WOA_WRITE_ACTORS` | Comma-separated `tenant` or `tenant:actor` entries (up to 1,000), as the adapter's identity port reports them | Rolls business writes out to the listed tenants or people only; everyone else keeps reads and is told writes are not enabled for their account, before any approval card (unset = everyone) |

### `AGENT_PROVIDER` Defaults

| `AGENT_PROVIDER` | Default `AGENT_OPENAI_BASE_URL` | Default `AGENT_OPENAI_MODEL` | `.env` key lookup order | API key / Self-hosted |
| --- | --- | --- | --- | --- |
| `deepseek` | `https://api.deepseek.com` | `deepseek-flash` | `DEEPSEEK_API_KEY`, `AGENT_OPENAI_API_KEY` | Required / `false` |
| `qwen` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen3.8-flash` | `DASHSCOPE_API_KEY`, `QWEN_API_KEY`, `AGENT_OPENAI_API_KEY` | Required / `false` |
| `openai` | `https://api.openai.com/v1` | `gpt-6.1-sol` | `OPENAI_API_KEY`, `AGENT_OPENAI_API_KEY` | Required / `false` |
| `ollama` | `http://localhost:11434/v1` | None (set `AGENT_OPENAI_MODEL`) | `OLLAMA_API_KEY`, `AGENT_OPENAI_API_KEY` | Optional / `true` |
| `openai-compatible` | None (set `AGENT_OPENAI_BASE_URL`) | None (set `AGENT_OPENAI_MODEL`) | `AGENT_OPENAI_API_KEY` | Optional / `false` |

Run `.venv/bin/python -m web_operation_agent.modeling.preflight --probe` to validate config resolution, pricing/self-hosted status, usage accounting, and native tool calling without altering the real spend ledger.

### Write Policy Expansion (`expand_write_policy`)

| `WOA_READ_ONLY` | `native_page_admission` | `native_writes` | `native_submit` | `native_edit_prefill` |
| --- | --- | --- | --- | --- |
| `false` (default) | `read-only-window` | `true` | `true` | `true` |
| `true` (read-only kill-switch) | `read-only-window` | `false` | `false` | `true` |

## 2. Gateway HTTP and SSE Endpoints

After exchanging a host session at `/bootstrap`, browser traffic goes through the gateway prefix (default `/woa-agent`):

| Endpoint | Method | Auth & headers | Purpose |
| --- | --- | --- | --- |
| `/healthz`, `/readyz` | `GET` | None | Liveness and drain-aware readiness (`503` while draining) |
| `/metrics` | `GET` | None | Content-free Prometheus 0.0.4 text exposition metrics (turn status, retries, latency histogram, indeterminate writes, sessions, breaker state) |
| `/v1/runtime/assistant.js` | `GET` | Same-origin static asset | Embedded IIFE bundle with `ETag`, `304`, and `.gz` (`404 runtime_unavailable` if unbuilt) |
| `/v1/sessions/<id>/hello` | `POST` | `Authorization: Bearer`, `Origin` | Validates `ClientHello` origin and principal digest; issues unique active `lease_id` |
| `/v1/sessions/<id>/observations` | `POST` | Bearer, `Origin`, `X-WOA-Lease` | Uploads redacted `ObservationEnvelope` and `PageObservation` |
| `/v1/sessions/<id>/messages` | `POST` | Bearer, `Origin`, `X-WOA-Lease` | Submits an idempotent user task (`429` if busy) |
| `/v1/sessions/<id>/claims`, `results` | `POST` | Bearer, `Origin`, `X-WOA-Lease` | Claims pending browser actions and returns `ActionResultEnvelope` |
| `/v1/sessions/<id>/approvals` | `POST` | Bearer, `Origin`, `X-WOA-Lease` | Submits single-use `ApprovalDecision` (`approved`, `denied`, `prefill`) |
| `/v1/sessions/<id>/cancellations` | `POST` | Bearer, `Origin`, `X-WOA-Lease` | Cancels an active turn or records a pre-cancellation race |
| `/v1/sessions/<id>/reconciliations` | `POST` | Bearer, `Origin`, `X-WOA-Lease` | Runs same-actor read-only reconciliation for `INDETERMINATE` writes |
| `/v1/sessions/<id>/conversation` | `POST` | Bearer, `Origin`, `X-WOA-Lease` | Accepts `{"action": "new"}` to clear conversation memory without deleting ledgers |
| `/v1/sessions/<id>/events`, `timeline` | `GET` | Bearer, `Origin`, `X-WOA-Lease` | Unidirectional SSE stream (`Last-Event-ID`) and v2 timeline projection |

All `POST` requests require `Content-Type: application/json`, a valid `Content-Length` (`<= 1 MiB`), and typed validation (`SCHEMA_VERSIONS = 1`). Payloads containing unredacted handoff parameters or credentials fail with HTTP `400` (`code: "privacy_boundary"`). Every endpoint (served by either the default `EmbeddedGateway` or the pure ASGI 3.0 `create_asgi_app`) accepts and echoes standard W3C `traceparent` headers for cross-service trace correlation.

## 3. Wire Protocol JSON Examples

### `POST /v1/sessions/<id>/hello` (`ClientHello`)

```json
{
  "schema_version": 1,
  "session_id": "sess_01HZX8R9A2B3C4",
  "client_id": "tab_7d92b41f",
  "runtime_instance_id": "rt_9f18c30a",
  "runtime": "woa-embedded-runtime",
  "capabilities": ["observe", "click", "fill", "select", "scroll", "handoff_form"],
  "page_origin": "https://admin.example.com",
  "application_id": "yudao-admin",
  "principal_digest": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "last_event_id": "e00000012"
}
```

### `POST /v1/sessions/<id>/observations` (`ObservationEnvelope`)

```json
{
  "schema_version": 1,
  "session_id": "sess_01HZX8R9A2B3C4",
  "observation_id": "obs_0004",
  "page_epoch": 4,
  "caused_by_action_id": "act_0003",
  "events": [],
  "observation": {
    "schema_version": 1,
    "epoch": 4,
    "url": "https://admin.example.com/crm/clue",
    "title": "CRM Clue Management",
    "landmarks": ["main", "dialog"],
    "elements": [
      {
        "ref": "e1",
        "role": "textbox",
        "name": "Lead Name",
        "tag": "input",
        "epoch": 4,
        "attrs": {"type": "text"}
      }
    ],
    "selected_controls": ["Active"],
    "render_state": "ready",
    "truncated": false
  }
}
```

### `POST /v1/sessions/<id>/results` (`ActionResultEnvelope`)

```json
{
  "schema_version": 1,
  "session_id": "sess_01HZX8R9A2B3C4",
  "turn_id": "turn_0002",
  "action_id": "act_0003",
  "based_on_observation_id": "obs_0003",
  "page_epoch": 3,
  "command_digest": "9c56cc51b374c3ba189210d5b6d4bf57790d351c96c47c02190ecf1e430635ab",
  "status": "completed",
  "observation_after": { "...": "Full ObservationEnvelope at page_epoch 4" },
  "receipt": { "...": "ActionReceipt (applied_fields, rejected_fields, previous_fields, restricted_fields)" },
  "error_code": "",
  "error_detail": ""
}
```

### `POST /v1/sessions/<id>/approvals` (`ApprovalDecision`)

```json
{
  "schema_version": 1,
  "session_id": "sess_01HZX8R9A2B3C4",
  "approval_id": "apr_92c17f08",
  "decision": "approved",
  "principal_digest": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "turn_id": "turn_0002",
  "operation_id": "op_update_clue_81"
}
```

Valid `decision` values: `"approved"`, `"denied"`, or `"prefill"`.

## 4. `panel_contract.json` and `presentation.json`

The server and Shadow DOM panel share `src/web_operation_agent/web_runtime/panel_contract.json` (`protocol: 2`) to validate all projections:

- **Default copy keys (`label_keys`):** `product: "PageHelm"`, `emptyIntro: "你好，我是 PageHelm"`; DOM classes and CSS prefixes stay `woa-*`.
- **State enums:** Non-terminal: `waiting_for_runtime`, `session_recovered`, `message_accepted`, `new_conversation`, `agent_started`, `step`, `approval_recorded`, `cancelling`. Terminal: `needs_input` (neutral tone; auto-focuses the composer when newly received), `finished` (success), `declined` (neutral non-fault explanation with optional `handoff` and `answer_targets`), `cancelled` (neutral), `refused` (error), `indeterminate` (warning), `failed` (error), `task_failed` (error). Unregistered states are rejected.
- **Reason categories (`reason_categories`):** Contract map shared with `_panel_configuration()` covering `policy`, `problem`, `not_found`, `permission` (neutral tone), and `fault` (error tone), projected on terminal timeline entries via `reason_category`.
- **Lapse codes & terminal mappings:**
  - `lapse_codes`: `principal_expired`, `session_expired`, `browser_inactive`, `host_stopped`, `server_stopped`, `bootstrap_replaced`, `native_bootstrap_replaced`, `unknown_session`, `not_found`.
  - `terminal_panel_state_by_code`: `session_closed` / `unknown_session` / `not_found` / `principal_expired` / `session_expired` -> `"ended"`; `runtime_replaced` -> `"replaced"`; `unauthorized` / `invalid_lease` / `principal_mismatch` / `origin_refused` -> `"error"`.
- **v2 structured payloads:** `table` (`StructuredTable` -> `<DataTable>`), `input_options` (2–4 `ClarificationOption` buttons), `handoff` (redacted applied/remaining/restricted fields and `can_undo`), plus local-dev `debug_trace` (`first_route_kind`, `stop_reason`, `stage_timings`, `tool_timings`, `checks`).

Frontend interaction and geometry constants live in `frontend/src/presentation.json`:

| Constant | Value | Purpose |
| --- | --- | --- |
| `overlay_z_index` | `2147483646` | Keeps the Shadow DOM panel above host drawers and modals |
| `launcher_inset` | `20` | Floating launcher edge inset (px) |
| `launcher_size` | `48` | Floating launcher width and height (px) |
| `approval_visibility.min_visible_ratio` | `0.9` | Minimum visible ratio within clipping containers before approval clicks count |
| `approval_visibility.min_visible_ms` | `400` | Minimum continuous visible dwell (ms) before approval clicks count |
| `start.final_statuses` | `[401, 403]` | Terminal HTTP status codes indicating host session expiry |

## 5. System Hard Limits

| Boundary | Hard limit | Source module |
| --- | --- | --- |
| User message length | `2000` chars | `panel_contract.json` / gateway validation |
| POST request body (`MAX_BODY_BYTES`) | `1 MiB` (`1,048,576` bytes) | `transport/gateway.py` |
| Event frame size (`_MAX_EVENT_BYTES`) | `256 KiB` | `transport/protocol.py` |
| DOM observation elements | `200` (`max_elements`) | `browser_contract.json` |
| Per-turn `TurnTables` SQLite | `36` tables, `5000` rows/table, `128` cols, `1.5s` query timeout | `execution/turn_tables.py` |
| `<DataTable>` export | `24` cols, `2000` rows, `300` chars/cell | `execution/turn_tables.py` / `panel_view.py` |
| Answer Protocol bounds | `50` items, `2` repair passes, `50` displayed records | `answer/answer_protocol.py` |
| Turn model step cap | `24` (core default) / `33` (`YudaoTurnExecutor`) | `panel_contract.json` / `page_prompts.py` |
