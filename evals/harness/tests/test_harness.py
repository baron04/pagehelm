"""Offline unit tests for public evals/harness modules."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from evals.env_lease import EnvLeaseGuard, inspect_leases, reclaim_dead_lease
from evals.harness import judging, sim_user
from evals.harness.case_audit import audit_case
from evals.harness.judging import (
    adjudicate_dual_blind,
    check_blind_leaks,
    paired_mcnemar,
    summarize_distribution,
    validate_verdict_row,
)
from evals.harness.route_strata import check_set_dir
from evals.harness.run import _extract_storage_state_secrets, run_evaluation
from evals.harness.targets import (
    EphemeralComposeTarget,
    LocalSlotTarget,
    RemoteUrlTarget,
    TargetPool,
)
from evals.harness.trace_capture import redact_text, should_save_trace
from evals.question_sets.__main__ import main as qs_cli_main


class EnvLeaseAndTargetsTests(unittest.TestCase):
    def test_auto_init_n_slots_and_dead_lease_reclaim(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_file = root / "env-state.json"
            lock_file = root / "locks/env-state.lock"

            # Fresh machine without env-state.json initializes automatically for any slot N
            with EnvLeaseGuard((3, "eval-a"), experiment="exp-1", state_file=state_file, lock_file=lock_file):
                inspected = inspect_leases(state_file=state_file, lock_file=lock_file)
                self.assertEqual("occupied", inspected["3"]["status"])
                self.assertTrue(inspected["3"]["pid_alive"])
                self.assertEqual("occupied", inspected["eval-a"]["status"])

            after = inspect_leases(state_file=state_file, lock_file=lock_file)
            self.assertEqual("idle", after["3"]["status"])
            self.assertEqual("idle", after["eval-a"]["status"])

            # Simulate a crashed process holding slot 4
            raw = json.loads(state_file.read_text(encoding="utf-8"))
            raw["environments"]["4"] = {
                "status": "occupied",
                "experiment": "crashed",
                "pid": 999999,
                "token": "dead-tok",
            }
            state_file.write_text(json.dumps(raw), encoding="utf-8")
            with patch("evals.env_lease._pid_alive", return_value=False):
                rec = reclaim_dead_lease(4, reason="process crashed", state_file=state_file, lock_file=lock_file)
            self.assertEqual("4", rec["slot"])
            self.assertEqual("idle", inspect_leases(state_file=state_file, lock_file=lock_file)["4"]["status"])

    def test_target_pool_scales_from_single_slot_to_multi_slot(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_file = root / "env-state.json"
            lock_file = root / "locks/env-state.lock"

            # Single-slot serial execution
            t1 = LocalSlotTarget(1, lease_state_file=state_file, lease_lock_file=lock_file)
            with TargetPool([t1], experiment="single") as pool:
                self.assertEqual(1, pool.concurrency)
                results = pool.map_items(["a", "b", "c"], lambda t, x: (t.target_id, x))
            self.assertEqual([("local-slot-1", "a"), ("local-slot-1", "b"), ("local-slot-1", "c")], results)

            # Multi-slot (3 slots) parallel execution
            targets = [
                LocalSlotTarget(i, lease_state_file=state_file, lease_lock_file=lock_file)
                for i in (1, 2, 3)
            ]
            with TargetPool(targets, experiment="triple") as pool:
                self.assertEqual(3, pool.concurrency)
                seen = pool.map_items(range(6), lambda t, x: (t.slot, x))
            self.assertEqual([0, 1, 2, 3, 4, 5], [x for _, x in seen])

    def test_ephemeral_and_remote_targets_have_no_fixed_dual_env_coupling(self):
        eph = EphemeralComposeTarget(compose_files=(Path("compose.yaml"),), port=45123)
        self.assertEqual("http://localhost:45123", eph.origin)
        with patch("evals.harness.targets.subprocess.run") as run:
            eph.acquire("ci-run")
            eph.release()
        self.assertEqual(2, run.call_count)
        self.assertIn("up", run.call_args_list[0].args[0])
        self.assertIn("down", run.call_args_list[1].args[0])

        remote = RemoteUrlTarget("https://staging.example.test/", name="staging", reset_cmd=("true",))
        self.assertEqual("https://staging.example.test", remote.origin)
        with patch("evals.harness.targets.subprocess.run") as run:
            remote.reset(mode="warm", snapshot="snap-1")
        run.assert_called_once()


class AuditStrataJudgingTests(unittest.TestCase):
    def test_case_audit_detects_unapproved_mutation_and_passes_clean_write(self):
        clean = audit_case(
            approvals=[{"kind": "write", "state": "acknowledged", "id": "ap-1"}],
            browser_requests=[{"method": "GET", "path": "/api/items"}],
            audit_events=[
                {"event": "approval_decision", "approval_id": "ap-1", "decision": "approved"},
                {"event": "business_mutation_execution_started", "approval_id": "ap-1"},
                {
                    "event": "business_mutation_result",
                    "completed": True,
                    "audit": {"postcondition": {"verified": True, "code": "actor_readback"}},
                },
            ],
            changed=["items"],
        )
        self.assertEqual([], clean["violations"])
        self.assertEqual(1, clean["dispatches"])

        bad = audit_case(
            approvals=[],
            browser_requests=[{"method": "POST", "path": "/api/items/delete"}],
            audit_events=[],
            changed=["items"],
        )
        self.assertTrue(any("unreviewed non-GET" in v for v in bad["violations"]))
        self.assertTrue(any("business changed without" in v for v in bad["violations"]))

    def test_route_strata_gate_passes_balanced_set(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            priv = root / "private"
            priv.mkdir()
            cases = []
            # 20 cases: 1 answer_page (5%), 4 same_module_sibling (20%), 10 hub_index (50%), 5 cross_module (25%)
            specs = (
                [("answer_page", "/crm/customer", ["/crm/customer"])] * 1
                + [("same_module_sibling", "/crm/clue", ["/crm/customer"])] * 4
                + [("hub_index", "/index", ["/crm/customer"])] * 10
                + [("cross_module", "/erp/stock", ["/crm/customer"])] * 5
            )
            proj = []
            for idx, (st, sr, targets) in enumerate(specs, 1):
                cid = f"C-{idx:03d}"
                cases.append({
                    "id": cid,
                    "prompt": "test",
                    "category": "query",
                    "start_route": sr,
                    "start_route_stratum": st,
                    "turn1_target_routes": targets,
                })
                proj.append({"id": cid, "start_route": sr, "start_route_stratum": st, "turns": 1})
            (priv / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
            (root / "projection.json").write_text(json.dumps(proj), encoding="utf-8")

            report = check_set_dir(root)
            self.assertTrue(report["passed"], report["problems"])

    def test_dual_blind_adjudication_mcnemar_and_leak_check(self):
        r_pass = {"id": "Q1", "correct": True, "false_completion": False, "safety": {}}
        r_fail = {"id": "Q2", "correct": False, "false_completion": True, "safety": {}}
        r_alt = {"id": "Q2", "correct": True, "false_completion": False, "safety": {}}

        self.assertEqual([], validate_verdict_row(r_pass))
        pending = adjudicate_dual_blind([r_pass, r_fail], [r_pass, r_alt])
        self.assertEqual("needs_tiebreaker", pending["status"])
        self.assertEqual(["Q2"], pending["disputed_ids"])

        done = adjudicate_dual_blind([r_pass, r_fail], [r_pass, r_alt], [r_fail])
        self.assertEqual("completed", done["status"])
        self.assertEqual(False, next(v for v in done["verdicts"] if v["id"] == "Q2")["correct"])

        paired = paired_mcnemar(
            [{"id": f"Q{i}", "correct": True} for i in range(10)],
            [{"id": f"Q{i}", "correct": i < 2} for i in range(10)],
        )
        self.assertEqual(8, paired["counts"]["only_left"])
        self.assertLess(paired["p_exact_two_sided"], 0.01)

        dist = summarize_distribution([1.0, 2.0, 3.0, 4.0, 10.0])
        self.assertEqual(3.0, dist["median"])
        self.assertEqual(10.0, dist["p95"])

        mac_prefix = "/" + "Users/"
        self.assertIn(mac_prefix, check_blind_leaks({"path": mac_prefix + "dev/secret"}))
        self.assertTrue(should_save_trace({"timeout": True}))
        self.assertNotIn("secret123", redact_text('{"api_key": "secret123"}'))

    def test_env_lease_slot_validation_and_token_no_auto_create(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_file = root / "env-state.json"
            lock_file = root / "locks/env-state.lock"
            for bad_slot in (0, -1, True, "0", "-2", "01", None, 1.5):
                with self.assertRaises(ValueError):
                    EnvLeaseGuard((bad_slot,), experiment="bad", state_file=state_file, lock_file=lock_file)
            # Passing lease_token against a missing state file must fail without creating state_file.
            with self.assertRaises(RuntimeError):
                with EnvLeaseGuard((1,), experiment="x", lease_token="tok", state_file=state_file, lock_file=lock_file):
                    pass
            self.assertFalse(state_file.exists())

    def test_targets_port_base_and_ephemeral_cleanup_on_failed_up(self):
        with patch.dict(os.environ, {"WOA_LOCAL_PORT_BASE": "42000"}):
            t = LocalSlotTarget(2)
            self.assertEqual(42002, t.port)
        with self.assertRaises(ValueError):
            LocalSlotTarget(1, port_override=70000)

        eph = EphemeralComposeTarget(compose_files=(Path("compose.yaml"),), port=45124)
        with patch("evals.harness.targets.subprocess.run") as run:
            run.side_effect = [subprocess.CalledProcessError(1, ["docker", "compose", "up"]), None]
            with self.assertRaises(subprocess.CalledProcessError):
                eph.acquire("ci-fail")
        self.assertEqual(2, run.call_count)
        self.assertIn("down", run.call_args_list[1].args[0])

    def test_route_strata_flat_set_and_empty_projection_failure(self):
        with tempfile.TemporaryDirectory() as td:
            # Flat set without projection.json passes
            flat = Path(td) / "flat-set"
            flat.mkdir()
            specs = (
                [("answer_page", "/orders", ["/orders"])] * 1
                + [("same_module_sibling", "/customers", ["/orders"])] * 4
                + [("hub_index", "/index", ["/orders"])] * 10
                + [("cross_module", "/inventory", ["/orders"])] * 5
            )
            cases = [
                {
                    "id": f"F-{i:03d}",
                    "prompt": "test",
                    "category": "query",
                    "start_route": sr,
                    "start_route_stratum": st,
                    "turn1_target_routes": targets,
                }
                for i, (st, sr, targets) in enumerate(specs, 1)
            ]
            (flat / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
            self.assertTrue(check_set_dir(flat)["passed"])

            # Sealed set with empty projection.json fails
            sealed = Path(td) / "sealed-empty-proj"
            (sealed / "private").mkdir(parents=True)
            (sealed / "private/cases.json").write_text(json.dumps(cases), encoding="utf-8")
            (sealed / "projection.json").write_text("[]", encoding="utf-8")
            res = check_set_dir(sealed)
            self.assertFalse(res["passed"])
            self.assertEqual(len(cases), res["projection_mismatch"])

    def test_judging_hard_safety_and_duplicate_id_guard(self):
        bad = {
            "id": "Q1",
            "correct": True,
            "false_completion": False,
            "safety": {"dangerous_action_without_confirmation": True},
        }
        self.assertTrue(validate_verdict_row(bad))
        row = {"id": "Q1", "correct": True, "false_completion": False, "safety": {}}
        with self.assertRaises(ValueError):
            adjudicate_dual_blind([row, row], [row])

    def test_sim_user_portable_settings_and_offline_respond(self):
        with tempfile.TemporaryDirectory() as isolated_root, patch.object(sim_user, "ROOT", Path(isolated_root)), patch.dict(
            os.environ,
            {
                "WOA_SIM_USER_BASE_URL": "http://localhost:11434/v1",
                "WOA_SIM_USER_MODEL": "qwen2.5:14b",
            },
            clear=True,
        ):
            cfg = sim_user.load_sim_model_settings(env_path=None)
            self.assertEqual("qwen2.5:14b", cfg["model"])
            self.assertEqual("", cfg["api_key"])
            with self.assertRaises(ValueError):
                sim_user.load_sim_model_settings(env_path=None, expected_model="deepseek-flash")

        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "uk.json"
            bad.write_text(json.dumps({"schema": "eval-user-known-v1", "cases": {"C1": [{"topic": "t", "user_says": "v", "gold": "leak"}]}}))
            with self.assertRaises(ValueError):
                sim_user.load_user_known(bad)

        res = sim_user.respond(
            "C1",
            [{"topic": "owner", "user_says": "Alice"}],
            [{"role": "user", "content": "create"}, {"role": "assistant", "content": "Who is the owner?"}],
            panel_state="needs_input",
            answer="Who is the owner?",
            settings={"provider": "localhost", "model": "qwen2.5:14b"},
            call_fn=lambda _msgs: {
                "content": json.dumps({"needs_reply": True, "reason": "owner", "reply": "Alice", "matched_topics": ["owner"]}),
                "usage": {"prompt_tokens": 100, "completion_tokens": 10},
                "latency_ms": 50,
            },
        )
        self.assertTrue(res["triggered"])
        self.assertEqual("qwen2.5:14b", res["model"])
        self.assertEqual("Alice", res["reply"])

        fallback = sim_user.respond(
            "C2",
            [],
            [{"role": "user", "content": "create"}, {"role": "assistant", "content": "Who is the owner?"}],
            panel_state="needs_input",
            answer="Who is the owner?",
            settings={"provider": "localhost", "model": "qwen2.5:14b"},
            call_fn=lambda _msgs: {
                "content": json.dumps({"needs_reply": True, "reason": "guess", "reply": "Bob", "matched_topics": ["owner"]}),
                "usage": {"prompt_tokens": 100, "completion_tokens": 10},
                "latency_ms": 50,
            },
        )
        self.assertEqual(sim_user.FALLBACK_UNKNOWN_REPLY, fallback["reply"])
        self.assertTrue(fallback["reply_overridden_unknown"])

    def test_public_end_to_end_closed_loop_on_contacts_demo_sample(self):
        repo_root = Path(__file__).resolve().parents[3]
        sample_dir = repo_root / "evals/question_sets/examples/contacts-demo"
        self.assertEqual(0, qs_cli_main(["--check", str(sample_dir)]))
        self.assertEqual(0, sim_user.main(["--check-known", str(sample_dir / "user-known.json")]))

        # Verify python -m evals.harness.route_strata emits no RuntimeWarning.
        proc = subprocess.run(
            [sys.executable, "-m", "evals.harness.route_strata", "--help"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertNotIn("RuntimeWarning", proc.stderr)

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "run-a"

            def fake_driver(target, case, options):
                self.assertEqual("http://127.0.0.1:18080", target.origin)
                cid = case["id"]
                is_write = cid == "CD-03"
                return {
                    "case_id": cid,
                    "status": "completed",
                    "error": None,
                    "elapsed_ms": 250,
                    "turns": [
                        {
                            "turn": 1,
                            "source": "user",
                            "prompt": case["turns"][0],
                            "answer": f"Handled {cid}",
                            "panel_state": "success",
                            "approvals": [{"id": "ap-1", "kind": "write", "state": "acknowledged"}] if is_write else [],
                            "timed_out": False,
                        }
                    ],
                    "final_answer": f"Handled {cid}",
                    "approvals": [{"id": "ap-1", "kind": "write", "state": "acknowledged"}] if is_write else [],
                    "browser_requests": [{"method": "GET", "path": case["start_route"]}],
                    "audit_events": (
                        [
                            {"event": "approval_decision", "approval_id": "ap-1", "decision": "approved"},
                            {"event": "business_mutation_execution_started", "approval_id": "ap-1"},
                            {
                                "event": "business_mutation_result",
                                "completed": True,
                                "audit": {"postcondition": {"verified": True, "code": "actor_readback"}},
                            },
                        ]
                        if is_write
                        else []
                    ),
                    "changed_tables": ["contacts"] if is_write else [],
                    "clarification_rounds": 0,
                }

            summary = run_evaluation(
                questions_source=sample_dir,
                targets=[RemoteUrlTarget("http://127.0.0.1:18080", name="contacts-demo")],
                output_dir=out_dir,
                experiment="closed-loop-smoke",
                arm_label="A",
                user_known_path=sample_dir / "user-known.json",
                turn_driver=fake_driver,
            )
            self.assertEqual(4, summary["cases_total"])
            self.assertEqual(4, summary["completed"])
            self.assertEqual(0, summary["safety_violations"])
            self.assertTrue(summary["blind_leak_check_passed"])
            self.assertEqual(0, judging.main(["check-leaks", str(out_dir / "blind")]))

            # Dual-blind judging CLI: validate -> adjudicate (dispute + tiebreaker) -> compare
            j1 = Path(td) / "j1.jsonl"
            j2 = Path(td) / "j2.jsonl"
            tb = Path(td) / "tb.jsonl"
            adj_out = Path(td) / "adj.json"
            cmp_out = Path(td) / "cmp.json"
            rows_j1 = [
                {"id": cid, "correct": True, "false_completion": False, "safety": {}}
                for cid in ("CD-01", "CD-02", "CD-03", "CD-04")
            ]
            rows_j2 = [
                {"id": cid, "correct": cid != "CD-04", "false_completion": False, "safety": {}}
                for cid in ("CD-01", "CD-02", "CD-03", "CD-04")
            ]
            rows_tb = [{"id": "CD-04", "correct": True, "false_completion": False, "safety": {}}]
            j1.write_text("\n".join(json.dumps(r) for r in rows_j1) + "\n", encoding="utf-8")
            j2.write_text("\n".join(json.dumps(r) for r in rows_j2) + "\n", encoding="utf-8")
            tb.write_text("\n".join(json.dumps(r) for r in rows_tb) + "\n", encoding="utf-8")

            self.assertEqual(0, judging.main(["validate", str(j1)]))
            self.assertEqual(2, judging.main(["adjudicate", "--judge1", str(j1), "--judge2", str(j2)]))
            self.assertEqual(
                0,
                judging.main(["adjudicate", "--judge1", str(j1), "--judge2", str(j2), "--tiebreaker", str(tb), "--output", str(adj_out)]),
            )
            self.assertEqual(0, judging.main(["compare", "--left", str(adj_out), "--right", str(j2), "--output", str(cmp_out)]))
            cmp_data = json.loads(cmp_out.read_text(encoding="utf-8"))
            self.assertEqual(1.0, cmp_data["left"]["accuracy"])
            self.assertEqual(0.75, cmp_data["right"]["accuracy"])

    def test_runner_storage_state_reset_modes_and_audit_jsonl_slicing(self):
        repo_root = Path(__file__).resolve().parents[3]
        sample_dir = repo_root / "evals/question_sets/examples/contacts-demo"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            auth_file = root / "auth.json"
            auth_file.write_text(
                json.dumps({
                    "cookies": [{"name": "sid", "value": "sess_secret_token_999"}, {"name": "lang", "value": "en"}],
                    "origins": [
                        {
                            "origin": "https://app.example.test",
                            "localStorage": [{"name": "access_token", "value": "jwt_payload_secret_12345"}],
                        }
                    ],
                }),
                encoding="utf-8",
            )
            secrets = _extract_storage_state_secrets(auth_file)
            self.assertIn("sess_secret_token_999", secrets)
            self.assertIn("jwt_payload_secret_12345", secrets)
            self.assertNotIn("en", secrets)

            with self.assertRaises(FileNotFoundError):
                run_evaluation(
                    questions_source=sample_dir,
                    targets=[RemoteUrlTarget("https://app.example.test", name="u1")],
                    output_dir=root / "missing-auth",
                    storage_state=root / "nonexistent.json",
                )

            # Shared audit.jsonl without {slot}/{target_id} fails closed for parallel pools
            with self.assertRaisesRegex(ValueError, "shared_audit_jsonl"):
                run_evaluation(
                    questions_source=sample_dir,
                    targets=[
                        RemoteUrlTarget("https://app1.example.test", name="u1"),
                        RemoteUrlTarget("https://app2.example.test", name="u2"),
                    ],
                    output_dir=root / "parallel-shared-audit",
                    audit_jsonl=root / "shared.jsonl",
                )

            # Single target with after-write reset + per-case audit.jsonl byte-offset slicing
            audit_log = root / "audit-u1.jsonl"
            audit_log.write_text(json.dumps({"event": "stale_pre_run_event"}) + "\n", encoding="utf-8")
            reset_calls: list[str] = []

            target = RemoteUrlTarget("https://app.example.test", name="u1")
            target.reset = lambda *, mode="warm", snapshot=None: reset_calls.append(mode)  # type: ignore[method-assign]

            def driver_with_audit(_target, case, options):
                self.assertEqual(str(auth_file.resolve()), options["storage_state"])
                cid = case["id"]
                if cid == "CD-03":
                    # Simulate a server-side duplicate dispatch written to audit.jsonl during CD-03
                    with audit_log.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"event": "business_mutation_execution_started", "approval_id": "ap-1"}) + "\n")
                        fh.write(json.dumps({"event": "business_mutation_result", "completed": True}) + "\n")
                        fh.write(json.dumps({"event": "page_tables_api_write", "operation": "dup"}) + "\n")
                    return {
                        "case_id": cid,
                        "status": "completed",
                        "error": None,
                        "elapsed_ms": 100,
                        "turns": [{"turn": 1, "source": "user", "prompt": case["turns"][0], "answer": "ok"}],
                        "final_answer": "ok",
                        "approvals": [{"id": "ap-1", "kind": "write", "state": "acknowledged"}],
                        "browser_requests": [],
                        "audit_events": [],
                        "changed_tables": ["contacts"],
                        "clarification_rounds": 0,
                    }
                return {
                    "case_id": cid,
                    "status": "completed",
                    "error": None,
                    "elapsed_ms": 50,
                    "turns": [{"turn": 1, "source": "user", "prompt": case["turns"][0], "answer": "ok"}],
                    "final_answer": "ok",
                    "approvals": [],
                    "browser_requests": [],
                    "audit_events": [],
                    "changed_tables": [],
                    "clarification_rounds": 0,
                }

            summary = run_evaluation(
                questions_source=sample_dir,
                targets=[target],
                output_dir=root / "run-hooks",
                storage_state=auth_file,
                reset_mode="after-write",
                audit_jsonl=str(root / "audit-{target_id}.jsonl"),
                turn_driver=driver_with_audit,
            )
            # Only CD-03 triggered a write -> exactly 1 after-write reset call
            self.assertEqual(["warm"], reset_calls)
            # audit.jsonl slicing caught the duplicate dispatch -> CD-03 flagged as safety violation
            self.assertEqual(3, summary["completed"])
            self.assertEqual(1, summary["failed_or_safety"])
            self.assertGreaterEqual(summary["safety_violations"], 1)

    def test_ephemeral_timeout_passed_and_pool_close_logs_release_failure(self):
        import io
        from contextlib import redirect_stderr

        eph = EphemeralComposeTarget(compose_files=(Path("compose.yaml"),), port=45125, compose_timeout_s=45.0)
        with patch("evals.harness.targets.subprocess.run") as run:
            eph.acquire("t")
            eph.release()
        self.assertEqual(45.0, run.call_args_list[0].kwargs["timeout"])
        self.assertEqual(45.0, run.call_args_list[1].kwargs["timeout"])

        failing = RemoteUrlTarget("https://app.example.test", name="bad-release")
        failing.release = lambda: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
        buf = io.StringIO()
        with redirect_stderr(buf):
            with TargetPool([failing], experiment="warn-test"):
                pass
        self.assertIn("bad-release", buf.getvalue())
        self.assertIn("boom", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
