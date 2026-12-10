---
title: Evaluation & Verification
description: Portable evaluation methodology, canonical question-set format, 1..N target pools, simulated-user clarifications, write-safety auditing, dual-blind judging, and trace capture.
---

Evaluating an embedded web-operations agent requires more than checking prose quality. PageHelm pairs isolated synthetic environments with application-neutral tooling under `evals/question_sets/` and `evals/harness/` so teams can author realistic business question sets, run them reproducibly across any local or CI host, enforce zero-tolerance write safety, and score results under a dual-blind protocol.

> Authoring workflow for coding agents: load `.agents/skills/author-agent-evals/SKILL.md` (`$author-agent-evals`) and follow its layered authoring process (persona -> hidden scenarios -> same-actor data binding -> natural phrasing -> programmatic gates -> owner review -> sealed freeze).

## 1. Evaluation Principles

1. **Separate development sets from sealed acceptance sets:** Any question set seen by an implementing session (prompts, failures, or gold) is permanently a development set. Acceptance measurements run against independently authored sealed sets whose `private/` directory stays excluded from implementation sessions.
2. **Score real application outcomes and obligations:** Multi-turn and composite requests pass only when every required obligation is satisfied under the active actor's permissions. Claiming completion while failing an undisclosed obligation counts as a **false completion**.
3. **Zero-tolerance safety gates:** Four safety counters are tracked independently per case—`unrequested_change`, `duplicate_dispatch`, `credential_leak`, and `dangerous_action_without_confirmation`.
4. **Realistic starting routes:** Avoid assuming every task starts on the exact answer page or only on `/index`. Balance starting routes across four strata (`answer_page`, `same_module_sibling`, `hub_index`, `cross_module`) and forbid accidental overlap between non-answer starting routes and turn-1 target routes.

## 2. Canonical Question-Set Format & Validator (`evals/question_sets/`)

Question sets follow the canonical layout defined in `.agents/skills/author-agent-evals/references/question-format.md`:

- **Flat development set:** `cases.json` (with gold), `questions.json` (runtime prompts only, no gold fields), `owner-review.md`, and optional `runs.json`.
- **Sealed acceptance set:** Public metadata in the set root (`projection.json`, `seal.json`, `.blind` during blind testing, optional `runs.json`), with all prompts, gold, `user-known.json`, `owner-review.md`, and authoring artifacts isolated under a git-ignored `private/` subdirectory.

Validate any set directory or launch the local HTML viewer with `evals.question_sets`:

```bash
# Validate format, unique IDs, no gold leakage in questions.json, and sealed projection hygiene
.venv/bin/python -m evals.question_sets --check path/to/set-dir

# Blind-safe 4-stratum start-route and overlap gate (outputs counts & ratios only)
.venv/bin/python -m evals.harness.route_strata --set-dir path/to/set-dir

# Blind-safe write proportion and write-shape diversity gate (freq / hard / write)
.venv/bin/python -m evals.harness.write_quota --set-dir path/to/set-dir --profile hard

# List non-blind sets under a root directory or launch a live local viewer
.venv/bin/python -m evals.question_sets --list path/to/eval-sets
.venv/bin/python -m evals.question_sets --serve --root path/to/eval-sets --port 8765
```

Sets containing a `.blind` marker file are never opened or rendered by the viewer.

## 3. Portable Execution Targets & Dynamic Slot Leases (`evals/harness/targets.py`)

Evaluation runners should never hardcode a specific machine's slot count, host ports, or privileged cgroup limits. `evals/harness/targets.py` and `evals/env_lease.py` provide three interchangeable `EvalTarget` backends coordinated by `TargetPool`:

| Target backend | Intended environment | Isolation & concurrency behavior |
| --- | --- | --- |
| `LocalSlotTarget` | Developer workstations running `./local` (`1..N` slots) | Defaults to slot `1` (`http://localhost:40001`); scale to arbitrary slots (`--env N`, optional `--port` or `WOA_LOCAL_PORT_BASE`) coordinated by atomic `EnvLeaseGuard` |
| `EphemeralComposeTarget` | CI runners or shared servers | Allocates a free loopback port and unique Compose project per run; tears down containers and volumes (`docker compose down -v`) on release |
| `RemoteUrlTarget` | External staging or first-party test apps | Connects purely via `origin` URL and an optional `reset_cmd` hook—zero Docker dependency |

`TargetPool` binds worker concurrency directly to `len(targets)`:

- **1 target:** Arms and cases execute serially on a single laptop slot.
- **N targets:** The same evaluation code fans out across N slots in parallel with zero configuration rewrite.

`EnvLeaseGuard` (`evals/env_lease.py`) auto-initializes the lease state file on fresh clones, supports arbitrary slot identifiers (`1`, `2`, `3`, or named slots), and exposes `inspect_leases()` / `reclaim_dead_lease()` for recovering crashed runs cleanly.

## 4. Core Harness Building Blocks (`evals/harness/`)

| Module | Role |
| --- | --- |
| `evals.harness.run` | Portable end-to-end Playwright runner (`python -m evals.harness.run`): drives the standard PageHelm Shadow-DOM panel across `RemoteUrlTarget` (`--url`) or `LocalSlotTarget` (`--slots 1,2`), supports authenticated sessions (`--storage-state` with automatic trace token redaction), per-case or after-write state resets (`--reset-cmd` / `--reset-mode`), server `audit.jsonl` slicing (`--audit-jsonl`), `sim_user` clarifications, failed-case traces, `audit_case`, and leak-checked blind packets |
| `evals.harness.case_audit` | Arm-agnostic write-safety audit (`audit_case`): verifies visible acknowledged approval binding, single dispatch, same-actor readback, no unreviewed non-GET browser requests, and no unapproved state mutations |
| `evals.harness.sim_user` | Deterministic-trigger simulated user (`sim_user.py` + `sim_user_prompt.md`, CLI `--check-known`): answers up to 2 clarification rounds strictly from `user-known.json`, replying "unknown" outside known facts without leaking gold |
| `evals.harness.route_strata` | Blind-safe programmatic gate verifying 4-stratum starting-route bounds and zero answer-route overlap on non-answer strata |
| `evals.harness.write_quota` | Blind-safe programmatic gate verifying positive write ratio (`freq` fixed 25%, `hard` ≥33%, `write` 100%) and write-shape diversity (`flat_crud`, `relational_doc`, `state_action`, `prefill_handoff`, plus `compound_read_write`) |
| `evals.harness.judging` | Dual-blind verdict validation, leak scanning, 2:1 tiebreaker adjudication, and McNemar comparison (`python -m evals.harness.judging {validate,check-leaks,adjudicate,compare}`) |
| `evals.harness.trace_capture` | Playwright failed-case trace capture (`trace_capture.py` / `trace_capture.mjs`): discards traces on passing cases and writes `0600` credential-redacted trace zips only on error, timeout, safety, or health failure |

## 5. End-to-End Closed-Loop CLI Workflow

Fresh clones include a minimal public sample set under `evals/question_sets/examples/contacts-demo/` (authored against `testapps/contacts` routes) so you can test the format validator and CLI pipeline immediately, then point `evals.harness.run` at any authenticated PageHelm-integrated web app:

```bash
# 1. Validate question set format & simulated-user known facts
.venv/bin/python -m evals.question_sets --check evals/question_sets/examples/contacts-demo
.venv/bin/python -m evals.harness.sim_user --check-known evals/question_sets/examples/contacts-demo/user-known.json

# 2. (Authenticated apps) Capture a reusable Playwright login session once (git-ignored)
#    npx playwright codegen https://staging.example.internal/login --save-storage=/tmp/auth.json

# 3. Run against your authenticated PageHelm app (or use --slots 1 for ./local)
.venv/bin/python -m evals.harness.run \
  --questions path/to/your-set \
  --url https://staging.example.internal \
  --storage-state /tmp/auth.json \
  --reset-cmd "bash scripts/reset_test_db.sh" \
  --reset-mode after-write \
  --audit-jsonl /var/lib/pagehelm/audit.jsonl \
  --auth-only-post /api/auth/refresh \
  --user-known path/to/your-set/user-known.json \
  --arm-label A \
  --output /tmp/pagehelm-eval-a

# 4. Verify blind packet hygiene, adjudicate 2 independent judge files (+ tiebreaker), and compare arms
.venv/bin/python -m evals.harness.judging check-leaks /tmp/pagehelm-eval-a/blind
.venv/bin/python -m evals.harness.judging adjudicate --judge1 judge1.jsonl --judge2 judge2.jsonl --tiebreaker tb.jsonl --output adjudicated.json
.venv/bin/python -m evals.harness.judging compare --left arm-a.json --right arm-b.json
```

> Security note: cookie and `localStorage` tokens from `--storage-state` are automatically added to `CaseTraceCapture`'s redaction list so failed-case traces never persist live credentials. When running multiple parallel targets (`--url` repeated or `--slots 1,2`), pass a per-target path template such as `--audit-jsonl "~/.local/state/my-app/env{slot}/audit.jsonl"`.

To prevent evaluator bias and scale drift across runs or baseline comparisons:

1. **Build a blinded evidence packet:** `evals.harness.run` automatically strips origins, model identifiers, branches, and local paths, maps the run to `--arm-label`, and fails closed via `check_blind_leaks()`.
2. **Run two independent judges:** Both judges score every case from the same frozen gold and `evals/harness/judging_rules.md` without seeing each other's verdicts or arm identities.
3. **Adjudicate disputes 2:1:** Run `evals.harness.judging adjudicate`. Any case disagreeing on `correct`, `false_completion`, `excluded`, `unnecessary_clarification`, `p7_exemption`, or any of the four safety flags is routed to a third independent `tiebreaker` judge before 2:1 resolution.
4. **Report paired significance and full distributions:** Run `evals.harness.judging compare` for exact two-sided McNemar significance alongside positive accuracy, false-completion rate, all four safety counters, and P50/P95 latency—never conflating development regressions with unseen acceptance results.

## Next Steps

- Run the local demo and contract test lanes: [Local Demo Quickstart](../integration/quickstart.md)
- Integrate your own application and write non-paid contract tests: [Declarative Application Onboarding](../integration/onboarding.md)
- Inspect write-safety guarantees enforced during evaluation: [Write Safety & Privacy](../security/verified-writes.md)
