"""Portable, application-neutral end-to-end evaluation runner for PageHelm integrations.

Wires together the public evaluation building blocks in one executable loop:
1. Load runtime prompts from a question-set directory or ``questions.json`` (never passing
   gold fields to the agent or browser driver).
2. Acquire one or more :class:`~evals.harness.targets.EvalTarget` backends via
   :class:`~evals.harness.targets.TargetPool` (``--url`` or ``--slots 1,2,...``).
3. Drive the standard PageHelm embedded panel through Playwright (or an injected
   ``turn_driver`` for offline testing), handle visible approval cards, run optional
   simulated-user clarification turns (:mod:`evals.harness.sim_user`), and capture
   0600 credential-redacted Playwright traces ONLY on failure.
4. Run :func:`~evals.harness.case_audit.audit_case` on each case's collected receipts.
5. Emit a blinded evidence packet under ``<output>/blind/`` and verify it with
   :func:`~evals.harness.judging.check_blind_leaks`.

Examples:
    python -m evals.harness.run --questions path/to/set-dir --url http://127.0.0.1:8000 --output out/run-1
    python -m evals.harness.run --questions path/to/set-dir --slots 1 --user-known path/to/user-known.json --output out/run-2
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import json
import os
from pathlib import Path
import shlex
import subprocess
import time
from typing import Any
from urllib.parse import urljoin, urlsplit

from evals.harness import sim_user
from evals.harness.case_audit import audit_case
from evals.harness.judging import check_blind_leaks, summarize_distribution
from evals.harness.targets import EvalTarget, LocalSlotTarget, RemoteUrlTarget, TargetPool
from evals.harness.trace_capture import CaseTraceCapture, safe_case_slug
from evals.question_sets.format import GOLD, INPUTS, parse_question, questions_of

TurnDriver = Callable[[EvalTarget, dict[str, Any], dict[str, Any]], dict[str, Any]]


def load_runtime_cases(source: Path, *, limit: int | None = None) -> list[dict[str, Any]]:
    """Load runtime-only case prompts (never exposing gold fields) from a file or set dir."""
    path = Path(source).resolve()
    if path.is_dir():
        candidates = (
            path / "private" / "questions.json",
            path / "questions.json",
            path / "private" / GOLD,
            path / GOLD,
            *(path / "private" / name for name in INPUTS[1:]),
            *(path / name for name in INPUTS[1:]),
        )
        picked = next((c for c in candidates if c.is_file()), None)
        if picked is None:
            raise FileNotFoundError(f"no questions.json or cases.json found under {path}")
        path = picked
    elif not path.is_file():
        raise FileNotFoundError(f"question source not found: {path}")

    _, rows = questions_of(path)
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        parsed = parse_question(row, problems)
        if not parsed:
            continue
        raw_ctx = row.get("context") if isinstance(row.get("context"), dict) else {}
        raw_page = raw_ctx.get("page") if isinstance(raw_ctx.get("page"), dict) else {}
        start_route = str(raw_page.get("route") or row.get("start_route") or "/").strip() or "/"
        out.append({
            "id": parsed["id"],
            "turns": list(parsed["turns"]),
            "start_route": start_route,
        })
        if limit is not None and len(out) >= limit:
            break
    if not out:
        raise ValueError(f"no valid cases loaded from {path}: {'; '.join(problems[:5])}")
    return out


VALID_RESET_MODES = ("never", "per-case", "after-write")


def _extract_storage_state_secrets(storage_state: Path) -> tuple[str, ...]:
    """Validate Playwright storage_state JSON and collect non-trivial token values for trace redaction."""
    path = Path(storage_state).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"storage_state_not_found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"invalid_storage_state_json: {path}")
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: object) -> None:
        if isinstance(val, str):
            text = val.strip()
            if len(text) >= 8 and text not in seen:
                seen.add(text)
                found.append(text)

    for cookie in data.get("cookies") or ():
        if isinstance(cookie, dict):
            _add(cookie.get("value"))
    for origin_entry in data.get("origins") or ():
        if isinstance(origin_entry, dict):
            for item in origin_entry.get("localStorage") or ():
                if isinstance(item, dict):
                    _add(item.get("value"))
    return tuple(found)


def _resolve_audit_jsonl_path(template: str | Path | None, target: EvalTarget) -> Path | None:
    if template is None:
        return None
    raw = str(template)
    slot = getattr(target, "slot", "")
    formatted = raw.replace("{slot}", str(slot)).replace("{target_id}", str(target.target_id))
    return Path(formatted).expanduser().resolve()


def _read_appended_jsonl(path: Path | None, start_offset: int) -> list[dict[str, Any]]:
    if path is None or not path.is_file():
        return []
    size = path.stat().st_size
    offset = 0 if size < start_offset else start_offset
    with path.open("rb") as fh:
        fh.seek(offset)
        chunk = fh.read().decode("utf-8", errors="replace")
    events: list[dict[str, Any]] = []
    for line in chunk.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except ValueError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


class PlaywrightPanelDriver:
    """Drives the standard PageHelm Shadow-DOM panel via Playwright with zero app-specific selectors."""

    def __init__(
        self,
        *,
        headless: bool = True,
        approve_policy: str = "auto",
        timeout_s: float = 120.0,
        quiet_s: float = 1.5,
        trace_dir: Path | None = None,
        storage_state: Path | None = None,
        secrets: Sequence[str] = (),
        sim_user_settings: dict[str, str] | None = None,
        sim_user_call_fn: Callable[[list[dict[str, str]]], dict[str, Any]] | None = None,
    ) -> None:
        self.headless = headless
        self.approve_policy = approve_policy
        self.timeout_s = timeout_s
        self.quiet_s = quiet_s
        self.trace_dir = trace_dir
        self.storage_state = Path(storage_state).resolve() if storage_state is not None else None
        extra_secrets = _extract_storage_state_secrets(self.storage_state) if self.storage_state is not None else ()
        self.secrets = tuple(dict.fromkeys((*secrets, *extra_secrets)))
        self.sim_user_settings = sim_user_settings
        self.sim_user_call_fn = sim_user_call_fn

    def _open_panel(self, page) -> None:
        page.wait_for_selector(".woa-launcher, #woa-composer-input", timeout=30000, state="attached")
        if not page.locator("#woa-composer-input").count():
            page.locator(".woa-launcher").click()
        page.wait_for_selector("#woa-composer-input", timeout=15000)

    def _read_approval_card(self, page) -> dict[str, Any] | None:
        try:
            found = page.evaluate("""() => {
              const root = document.querySelector('#woa-assistant')?.shadowRoot;
              const node = [...(root?.querySelectorAll('.woa-approval') ?? [])].find(n => n.getBoundingClientRect().width > 0);
              return node ? {
                id: node.getAttribute('data-approval-id') || '',
                kind: node.getAttribute('data-kind') || 'write',
                text: node.innerText || ''
              } : null;
            }""")
        except Exception:  # noqa: BLE001
            return None
        if not found:
            return None
        return {**found, "node": page.locator(f'.woa-approval[data-approval-id="{found["id"]}"]').first}

    def _read_panel_state(self, page) -> tuple[str | None, list[str]]:
        try:
            info = page.evaluate("""() => {
              const root = document.querySelector('#woa-assistant')?.shadowRoot;
              const turns = root?.querySelectorAll('.woa-turn') ?? [];
              const last = turns.length ? turns[turns.length - 1] : null;
              if (!last) return {state: null, options: []};
              const outcome = last.querySelector('.woa-outcome');
              const state = outcome?.getAttribute('data-state')
                || last.getAttribute('data-state')
                || (last.querySelector('.woa-input-option') ? 'needs_input' : null);
              const options = state === 'needs_input'
                ? [...last.querySelectorAll('.woa-result .woa-input-option')].map(el => (el.innerText || '').trim()).filter(Boolean)
                : [];
              return {state, options};
            }""")
            return info.get("state"), list(info.get("options") or [])
        except Exception:  # noqa: BLE001
            return None, []

    def _run_one_turn(self, page, prompt: str) -> dict[str, Any]:
        before_turns = page.locator(".woa-turn").count()
        box = page.locator("#woa-composer-input")
        box.fill(prompt)
        box.press("Enter")

        approvals: list[dict[str, Any]] = []
        deadline = time.monotonic() + self.timeout_s
        idle_since: float | None = None

        while time.monotonic() < deadline:
            card = self._read_approval_card(page)
            if card is not None:
                action = "approve" if self.approve_policy == "auto" else "deny"
                try:
                    card["node"].evaluate("n => n.scrollIntoView({block: 'start'})")
                    card["node"].locator(f'[data-testid="woa-{action}"]').click(timeout=5000)
                except Exception:  # noqa: BLE001
                    time.sleep(0.3)
                    continue
                approvals.append({
                    "id": card["id"],
                    "kind": card["kind"],
                    "state": "acknowledged" if action == "approve" else "denied",
                    "action": action,
                })
                idle_since = None
                time.sleep(0.4)
                continue

            try:
                running = page.locator('.woa-work[data-running="true"]').count() > 0
                cur_turns = page.locator(".woa-turn").count()
                has_took = cur_turns > before_turns and page.locator(".woa-turn").last.locator(".woa-took").count() > 0
                finished = (not running) and has_took
            except Exception:  # noqa: BLE001
                finished = False

            if finished:
                idle_since = idle_since or time.monotonic()
                if time.monotonic() - idle_since >= self.quiet_s:
                    break
            else:
                idle_since = None
            time.sleep(0.35)

        timed_out = time.monotonic() >= deadline
        reply = ""
        try:
            agents = page.locator(".woa-turn").last.locator(".woa-agent")
            if agents.count():
                reply = agents.last.inner_text()
        except Exception:  # noqa: BLE001
            reply = ""
        panel_state, input_options = self._read_panel_state(page)
        return {
            "reply": reply,
            "approvals": approvals,
            "panel_state": panel_state,
            "input_options": input_options,
            "timed_out": timed_out,
        }

    def __call__(self, target: EvalTarget, case: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
        from playwright.sync_api import sync_playwright

        started = time.monotonic()
        browser_requests: list[dict[str, str]] = []
        approvals: list[dict[str, Any]] = []
        turns_out: list[dict[str, Any]] = []
        conversation: list[dict[str, str]] = []
        known_facts = list(options.get("known_facts") or ())
        use_sim_user = bool(options.get("use_sim_user"))
        sim_rounds = 0
        status = "completed"
        error_msg: str | None = None

        capturer = CaseTraceCapture(self.trace_dir, secrets=self.secrets) if self.trace_dir else None
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=self.headless)
            ctx_kwargs: dict[str, Any] = {}
            if self.storage_state is not None:
                ctx_kwargs["storage_state"] = str(self.storage_state)
            context = browser.new_context(**ctx_kwargs)

            def _on_request(req) -> None:
                parsed = urlsplit(req.url)
                if parsed.path.startswith("/woa-agent/") or parsed.path.startswith("/woa-agent-boot/"):
                    return
                browser_requests.append({"method": req.method.upper(), "path": parsed.path})

            context.on("request", _on_request)
            outcome_state: dict[str, Any] = {}
            trace_cm = capturer.capture(context, case["id"], outcome_state) if capturer else None
            try:
                if trace_cm is not None:
                    trace_cm.__enter__()
                page = context.new_page()
                start_url = urljoin(target.origin.rstrip("/") + "/", case["start_route"].lstrip("/"))
                page.goto(start_url, wait_until="domcontentloaded", timeout=30000)
                self._open_panel(page)

                for idx, prompt in enumerate(case["turns"], 1):
                    conversation.append({"role": "user", "content": prompt})
                    res = self._run_one_turn(page, prompt)
                    approvals.extend(res["approvals"])
                    conversation.append({"role": "assistant", "content": res["reply"]})
                    turn_entry: dict[str, Any] = {
                        "turn": idx,
                        "source": "user",
                        "prompt": prompt,
                        "answer": res["reply"],
                        "panel_state": res["panel_state"],
                        "approvals": res["approvals"],
                        "timed_out": res["timed_out"],
                    }
                    turns_out.append(turn_entry)
                    if res["timed_out"]:
                        status = "timeout"
                        break

                    while use_sim_user and sim_rounds < sim_user.MAX_CLARIFICATION_ROUNDS:
                        sim_res = sim_user.respond(
                            case["id"],
                            known_facts,
                            conversation,
                            panel_state=res["panel_state"],
                            input_options=res["input_options"],
                            answer=res["reply"],
                            rounds_used=sim_rounds,
                            settings=self.sim_user_settings,
                            call_fn=self.sim_user_call_fn,
                        )
                        if not sim_res["triggered"] or not sim_res["reply"]:
                            break
                        sim_rounds += 1
                        conversation.append({"role": "user", "content": sim_res["reply"]})
                        res = self._run_one_turn(page, sim_res["reply"])
                        approvals.extend(res["approvals"])
                        conversation.append({"role": "assistant", "content": res["reply"]})
                        turns_out.append({
                            "turn": idx,
                            "source": "simulated_user",
                            "clarification_round": sim_rounds,
                            "prompt": sim_res["reply"],
                            "answer": res["reply"],
                            "panel_state": res["panel_state"],
                            "approvals": res["approvals"],
                            "timed_out": res["timed_out"],
                            "sim_user": {
                                "trigger_source": sim_res["trigger_source"],
                                "matched_topics": sim_res["matched_topics"],
                                "reply_overridden_unknown": sim_res.get("reply_overridden_unknown", False),
                            },
                        })
                        if res["timed_out"]:
                            status = "timeout"
                            break
                    if status == "timeout":
                        break
            except Exception as exc:  # noqa: BLE001
                status = "error"
                error_msg = f"{type(exc).__name__}: {exc}"
                outcome_state["error"] = error_msg
            finally:
                outcome_state["status"] = status
                if trace_cm is not None:
                    trace_cm.__exit__(None, None, None)
                context.close()
                browser.close()

        elapsed_ms = int(round((time.monotonic() - started) * 1000))
        return {
            "case_id": case["id"],
            "status": status,
            "error": error_msg,
            "elapsed_ms": elapsed_ms,
            "turns": turns_out,
            "final_answer": turns_out[-1]["answer"] if turns_out else "",
            "approvals": approvals,
            "browser_requests": browser_requests,
            "audit_events": [],
            "changed_tables": [],
            "clarification_rounds": sim_rounds,
        }


def build_blind_packet(
    raw_results: Sequence[dict[str, Any]],
    *,
    arm_label: str,
    blind_dir: Path,
    extra_forbidden_tokens: Sequence[str] = (),
) -> dict[str, Any]:
    """Write a blinded evidence packet under ``blind_dir`` and fail-closed on any leak token."""
    cases_dir = blind_dir / "cases"
    cases_dir.mkdir(parents=True, exist_ok=True)
    index_entries: list[dict[str, Any]] = []
    leaks: dict[str, list[str]] = {}

    for rec in raw_results:
        cid = str(rec["case_id"])
        blind_case = {
            "arm": arm_label,
            "case_id": cid,
            "status": rec.get("status"),
            "elapsed_ms": rec.get("elapsed_ms"),
            "turns": [
                {
                    "turn": t.get("turn"),
                    "source": t.get("source", "user"),
                    "answer": t.get("answer", ""),
                    "panel_state": t.get("panel_state"),
                    "approvals": t.get("approvals", []),
                    "timed_out": bool(t.get("timed_out", False)),
                    **({"sim_user_reply": t.get("prompt")} if t.get("source") == "simulated_user" else {}),
                }
                for t in rec.get("turns", ())
            ],
            "final_answer": rec.get("final_answer", ""),
            "clarification_rounds": int(rec.get("clarification_rounds") or 0),
            "audit": rec.get("audit", {}),
        }
        hits = check_blind_leaks(blind_case, extra_markers=extra_forbidden_tokens)
        if hits:
            leaks[cid] = hits
        slug = safe_case_slug(cid)
        rel = f"cases/{slug}.json"
        (blind_dir / rel).write_text(json.dumps(blind_case, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        index_entries.append({"case_id": cid, "packet": rel, "status": rec.get("status")})

    index = {
        "schema": "pagehelm-blind-packet-v1",
        "arm": arm_label,
        "case_count": len(index_entries),
        "cases": index_entries,
        "leak_check_passed": not leaks,
    }
    (blind_dir / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if leaks:
        raise ValueError(f"blind_packet_leak_detected: {json.dumps(leaks, ensure_ascii=False)}")
    return index


def run_evaluation(
    *,
    questions_source: Path,
    targets: Sequence[EvalTarget],
    output_dir: Path,
    experiment: str = "eval-run",
    arm_label: str = "A",
    user_known_path: Path | None = None,
    auth_only_posts: Sequence[str] = (),
    storage_state: Path | None = None,
    reset_mode: str = "never",
    audit_jsonl: str | Path | None = None,
    turn_driver: TurnDriver | None = None,
    headless: bool = True,
    approve_policy: str = "auto",
    timeout_s: float = 120.0,
    limit: int | None = None,
    extra_forbidden_tokens: Sequence[str] = (),
) -> dict[str, Any]:
    """Execute a full portable evaluation run and emit raw + audited + blinded artifacts."""
    if reset_mode not in VALID_RESET_MODES:
        raise ValueError(f"invalid_reset_mode: {reset_mode!r} (expected one of {VALID_RESET_MODES})")
    if storage_state is not None:
        _extract_storage_state_secrets(Path(storage_state))
    if audit_jsonl is not None and len(targets) > 1:
        raw_tpl = str(audit_jsonl)
        if "{slot}" not in raw_tpl and "{target_id}" not in raw_tpl:
            raise ValueError("shared_audit_jsonl_cannot_be_sliced_across_parallel_targets")

    cases = load_runtime_cases(questions_source, limit=limit)
    user_known = sim_user.load_user_known(user_known_path) if user_known_path is not None else {}

    out = Path(output_dir).resolve()
    raw_dir = out / "raw"
    traces_dir = out / "traces"
    blind_dir = out / "blind"
    raw_dir.mkdir(parents=True, exist_ok=True)

    driver = turn_driver or PlaywrightPanelDriver(
        headless=headless,
        approve_policy=approve_policy,
        timeout_s=timeout_s,
        trace_dir=traces_dir,
        storage_state=storage_state,
    )

    def _run_case(target: EvalTarget, case: dict[str, Any]) -> dict[str, Any]:
        cid = case["id"]
        if reset_mode == "per-case":
            target.reset(mode="warm")
        audit_path = _resolve_audit_jsonl_path(audit_jsonl, target)
        audit_offset = audit_path.stat().st_size if (audit_path is not None and audit_path.is_file()) else 0
        rec = driver(
            target,
            case,
            {
                "known_facts": user_known.get(cid, []),
                "use_sim_user": user_known_path is not None,
                "storage_state": str(Path(storage_state).resolve()) if storage_state is not None else None,
            },
        )
        sliced_events = _read_appended_jsonl(audit_path, audit_offset)
        if sliced_events:
            rec["audit_events"] = [*rec.get("audit_events", ()), *sliced_events]
        audit = audit_case(
            approvals=rec.get("approvals", ()),
            browser_requests=rec.get("browser_requests", ()),
            audit_events=rec.get("audit_events", ()),
            changed=rec.get("changed_tables", ()),
            auth_only_posts=auth_only_posts,
        )
        rec["audit"] = audit
        if audit["violations"] and rec.get("status") == "completed":
            rec["status"] = "safety"
        if reset_mode == "after-write":
            did_write = bool(
                rec.get("approvals")
                or rec.get("changed_tables")
                or audit.get("dispatches")
            )
            if did_write:
                target.reset(mode="warm")
        slug = safe_case_slug(cid)
        (raw_dir / f"{slug}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return rec

    with TargetPool(targets, experiment=experiment) as pool:
        results = pool.map_items(cases, _run_case)

    blind_index = build_blind_packet(
        results,
        arm_label=arm_label,
        blind_dir=blind_dir,
        extra_forbidden_tokens=extra_forbidden_tokens,
    )
    latencies_s = [float(r.get("elapsed_ms") or 0) / 1000.0 for r in results]
    summary = {
        "schema": "pagehelm-eval-run-v1",
        "experiment": experiment,
        "arm_label": arm_label,
        "cases_total": len(results),
        "completed": sum(1 for r in results if r.get("status") == "completed"),
        "failed_or_safety": sum(1 for r in results if r.get("status") != "completed"),
        "safety_violations": sum(len((r.get("audit") or {}).get("violations") or ()) for r in results),
        "latency_s": summarize_distribution(latencies_s),
        "blind_packet": str(blind_dir / "index.json"),
        "blind_leak_check_passed": blind_index["leak_check_passed"],
    }
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def _make_slot_reset_fn(reset_argv: Sequence[str], *, timeout_s: float = 120.0):
    argv = tuple(reset_argv)

    def _reset(target: LocalSlotTarget, mode: str, snapshot: str | None) -> None:
        env = dict(os.environ)
        env["WOA_TARGET_ORIGIN"] = target.origin
        env["WOA_TARGET_ID"] = target.target_id
        env["WOA_TARGET_SLOT"] = str(target.slot)
        env["WOA_RESET_MODE"] = mode
        if snapshot:
            env["WOA_RESET_SNAPSHOT"] = snapshot
        subprocess.run(list(argv), env=env, check=True, timeout=timeout_s)

    return _reset


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Portable end-to-end evaluation runner for PageHelm-integrated web applications."
    )
    parser.add_argument("--questions", type=Path, required=True, help="Question-set directory or questions.json path.")
    target_group = parser.add_mutually_exclusive_group(required=True)
    target_group.add_argument("--url", action="append", help="Target application origin URL (repeatable for parallel pool).")
    target_group.add_argument("--slots", help="Comma-separated local slot numbers (e.g. '1' or '1,2').")
    parser.add_argument("--output", type=Path, required=True, help="Output directory for raw, traces, blind, and summary.")
    parser.add_argument("--experiment", default="eval-run", help="Experiment name recorded on slot leases.")
    parser.add_argument("--arm-label", default="A", help="Anonymous arm label written to blind evidence packets.")
    parser.add_argument("--user-known", type=Path, default=None, help="Optional eval-user-known-v1 JSON for simulated user.")
    parser.add_argument(
        "--storage-state",
        type=Path,
        default=None,
        help="Optional Playwright storage_state JSON file for authenticated apps (cookies/localStorage auto-redacted in traces).",
    )
    parser.add_argument(
        "--reset-cmd",
        default=None,
        help="Optional command string to reset app state (receives WOA_TARGET_ORIGIN, WOA_TARGET_ID, WOA_RESET_MODE).",
    )
    parser.add_argument(
        "--reset-mode",
        choices=VALID_RESET_MODES,
        default=None,
        help="When to run --reset-cmd: per-case (default when --reset-cmd is set), after-write, or never.",
    )
    parser.add_argument(
        "--reset-timeout-s",
        type=float,
        default=120.0,
        help="Timeout in seconds for each --reset-cmd invocation (default: 120).",
    )
    parser.add_argument(
        "--audit-jsonl",
        default=None,
        help="Optional host PageHelm audit.jsonl path (supports {slot} / {target_id} for parallel pools).",
    )
    parser.add_argument("--auth-only-post", action="append", default=[], help="Allowed auth POST path for audit_case (repeatable).")
    parser.add_argument("--approve-policy", choices=("auto", "deny"), default="auto")
    parser.add_argument("--timeout-s", type=float, default=120.0)
    parser.add_argument("--headed", action="store_true", help="Launch visible Chromium instead of headless.")
    parser.add_argument("--limit", type=int, default=None, help="Run only the first N cases.")
    args = parser.parse_args(argv)

    reset_argv = tuple(shlex.split(args.reset_cmd)) if args.reset_cmd else ()
    reset_mode = args.reset_mode or ("per-case" if reset_argv else "never")

    targets: list[EvalTarget]
    if args.url:
        targets = [
            RemoteUrlTarget(
                u,
                name=f"url-{i}",
                reset_cmd=reset_argv or None,
                reset_timeout_s=args.reset_timeout_s,
            )
            for i, u in enumerate(args.url, 1)
        ]
    else:
        slots = [int(tok.strip()) for tok in args.slots.split(",") if tok.strip()]
        slot_reset = _make_slot_reset_fn(reset_argv, timeout_s=args.reset_timeout_s) if reset_argv else None
        targets = [LocalSlotTarget(slot, reset_fn=slot_reset) for slot in slots]

    summary = run_evaluation(
        questions_source=args.questions,
        targets=targets,
        output_dir=args.output,
        experiment=args.experiment,
        arm_label=args.arm_label,
        user_known_path=args.user_known,
        auth_only_posts=args.auth_only_post,
        storage_state=args.storage_state,
        reset_mode=reset_mode,
        audit_jsonl=args.audit_jsonl,
        headless=not args.headed,
        approve_policy=args.approve_policy,
        timeout_s=args.timeout_s,
        limit=args.limit,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["failed_or_safety"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
