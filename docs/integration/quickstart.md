---
title: Local Demo Quickstart
description: Start the bundled examples/yudao synthetic environment locally and run development checks.
---

This guide starts PageHelm locally against the repository's bundled reference application (`examples/yudao`, a full back-office web app) so you can test same-actor reads, UI actions, and approval-gated writes.

> If you are integrating PageHelm into your own application, you do not need the `yudao` cache—start with [Declarative Application Onboarding](./onboarding.md). For online deployment, backups, and reconciliation, see [Deployment & Operations](../security/operations-and-observability.md).

## 1. Prerequisites and Installation

Install **Python 3.13**, **Node.js (>=22)**, **npm**, and **Docker Compose 2.30+**.

1. Prepare the reference application cache under `.q0-cache/yudao/` following `examples/yudao/deploy/README.md` (backend JAR, admin `ui/dist-prod/`, DDL, and pinned `PageController`).
2. Create the Python environment and build the panel and browser Runtime bundles:

```bash
python3.13 -m venv .venv
. .venv/bin/activate
PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 python -m pip install --editable ".[browser]"
python -m pip install --no-deps --editable examples/yudao
python scripts/build_panel.py --install
python scripts/build_runtime.py --skip-build
```

## 2. Configure Model and Mode (`.env`)

Copy `.env.example` at the repository root (`.env` is git-ignored; never commit credentials):

```bash
cp .env.example .env
```

Configure your model source in `.env` (see [Configuration & Protocol](../reference/protocol-and-configuration.md) for all variables and defaults):

```dotenv
# 1) Cloud provider: set one API key to derive official base_url & default model automatically
DEEPSEEK_API_KEY=your-key-here
# DASHSCOPE_API_KEY=your-key-here
# OPENAI_API_KEY=your-key-here

# Optional: override host (base_url) or model name explicitly:
# AGENT_OPENAI_BASE_URL=https://api.deepseek.com
# AGENT_OPENAI_MODEL=deepseek-flash

# Optional: global read-only kill-switch (form prefill and adapter-registered writes are enabled by default):
# WOA_READ_ONLY=true
```

Every hosted cloud model must have a pricing entry in `src/web_operation_agent/policies/prices.json`. (Legacy `pagehelm.toml` files remain supported if present.)

### Local / Private Models (Ollama, vLLM, LM Studio)

For on-premise or offline inference without cloud API keys or `prices.json` entries, configure `.env` directly:

```dotenv
# Local Ollama (defaults to http://localhost:11434/v1 with self-hosted zero-cost pricing)
AGENT_PROVIDER=ollama
AGENT_OPENAI_MODEL=qwen3:14b
# When running `./local` (Docker) against an Ollama server on the host machine, also set:
# AGENT_OPENAI_BASE_URL=http://host.docker.internal:11434/v1
```

Or connect a private OpenAI-compatible gateway (e.g., vLLM / LM Studio) and run the synthetic tool-calling preflight before launch:

```dotenv
AGENT_PROVIDER=openai-compatible
AGENT_OPENAI_BASE_URL=https://vllm.internal.example/v1
AGENT_OPENAI_MODEL=Qwen/Qwen3-32B
AGENT_MODEL_SELF_HOSTED=true
# AGENT_OPENAI_API_KEY=your-internal-token
```

```bash
.venv/bin/python -m web_operation_agent.modeling.preflight --probe
```

## 3. Start the Local Reference Environment (`./local`)

`./local` starts one isolated Docker Compose slot by default (`slot 1` at `http://localhost:40001`), and scales to any positive slot number (`--env N`) when you want parallel isolated environments for evaluation or A/B runs:

| Usage | Command | Default URL | Compose project |
| --- | --- | --- | --- |
| Default single slot | `./local` | `http://localhost:40001` | `woa-yudao-env1` |
| Additional slot `N` | `./local --env 2` (or `3`, `4`, …) | `http://localhost:<40000+N>` | `woa-yudao-env<N>` |
| Custom host port | `./local --env 2 --port 42002` | `http://localhost:42002` | `woa-yudao-env2` |

By default, `./local` uses `--resource-mode auto` (no privileged Docker VM cgroup manipulation), so it runs cleanly on macOS Docker Desktop, OrbStack, Colima, rootless Docker, Linux hosts, and CI runners. Pass `--resource-mode cgroup` (configurable via `WOA_LOCAL_CPUS` / `WOA_LOCAL_MEMORY_GIB`) only when running strict equal-quota benchmarks on a host with cgroup v2 support. You can also shift default ports via `WOA_LOCAL_PORT_BASE`.

Common commands:

```bash
./local check             # Read-only preflight: Docker, cache pins, .env config, pricing, policies
./local                   # Start or update slot 1 (default)
./local --synthetic-clock # Align app and MySQL clocks to synthetic baseline (2026-10-25T09:00:00+08:00)
./local status            # Verify API, /readyz, and live assistant.js SHA-256
./local logs              # Tail assistant logs (`./local logs app` for app, MySQL, and Redis)
./local stop              # Stop only the assistant container, keeping database and state volumes
```

Per-slot state is stored outside the repository under `$XDG_STATE_HOME/web-operation-agent/yudao/env<N>/` (default `~/.local/state/web-operation-agent/yudao/`). Python changes restart only the assistant container and frontend changes rebuild `assistant.js` without resetting database volumes.

## 4. Synthetic Data Utilities (Manual)

Scripts in `examples/yudao/deploy/` populate and verify demo datasets when run explicitly with the local base URL, MySQL backup path, and `--apply` (accounts are read from git-ignored `.private/yudao-accounts.json`):

- `demo_data.py`, `seed_scale.py`: Seed multi-module demo records, paginated list scale data, and the read-only `demoexplorer` account.
- `verify_demo_data.py`, `verify_demo_browser.py`: Verify stock balances, accounting totals, and browser pagination rendering.

For production packaging contracts, health probes, SQLite backups, and `INDETERMINATE` reconciliation, see [Deployment & Operations](../security/operations-and-observability.md).

## 5. Development Checks

Run repository checks inside `.venv` (Python 3.13). Automated tests do not call paid models or modify the spend ledger:

```bash
.venv/bin/python scripts/check.py --plan                     # Preview diff-selected checks
.venv/bin/python scripts/check.py                            # Run the dev check lane
.venv/bin/python scripts/check.py --profile ci --base main   # Pre-merge CI gate
bash scripts/check_wheels.sh                                 # Required for packaging or dependency changes
scripts/qualify.sh --require-browser                         # Full release-candidate qualification
```

After changing frontend source or switching worktrees, rebuild the panel and Runtime assets:

```bash
.venv/bin/python scripts/build_panel.py && .venv/bin/python scripts/build_runtime.py --skip-build
```
