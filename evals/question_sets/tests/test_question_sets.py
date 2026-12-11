"""Tests for public question-set format validation and HTML viewer rendering."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from evals.question_sets.__main__ import main as cli_main
from evals.question_sets.format import check_set, discover_sets, render_viewer_html


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


class QuestionSetsTests(unittest.TestCase):
    def test_flat_set_passes_and_rejects_gold_leak_in_questions(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good = root / "dev-set"
            _write_json(good / "cases.json", [
                {"id": "D-001", "prompt": "查客户数量", "expected_outcome": {"summary": "共 5 家"}},
            ])
            _write_json(good / "questions.json", [
                {"id": "D-001", "prompt": "查客户数量", "context": {"page": {"route": "/index"}}},
            ])
            self.assertEqual([], check_set(good))
            self.assertEqual(0, cli_main(["--check", str(good)]))

            leaked = root / "leaked-set"
            _write_json(leaked / "questions.json", [
                {"id": "L-001", "prompt": "查数量", "expected_outcome": {"summary": "5"}},
            ])
            problems = check_set(leaked)
            self.assertTrue(any("must not contain gold fields" in p for p in problems))
            self.assertEqual(1, cli_main(["--check", str(leaked)]))

    def test_sealed_set_validates_private_layout_and_respects_blind_marker(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sealed = root / "sealed-set"
            _write_json(sealed / "projection.json", [
                {"id": "S-001", "start_route": "/index", "start_route_stratum": "hub_index", "turns": 1},
            ])
            _write_json(sealed / "private/cases.json", [
                {"id": "S-001", "prompt": "查客户数量", "expected_outcome": {"summary": "5"}},
            ])
            _write_json(sealed / "private/questions.json", [
                {"id": "S-001", "prompt": "查客户数量"},
            ])
            (sealed / ".blind").write_text("", encoding="utf-8")

            self.assertEqual([], check_set(sealed))
            sets, problems = discover_sets([("sealed", sealed, None)], base_root=root)
            self.assertEqual([], sets)
            self.assertEqual([], problems)

            # Removing .blind reveals the set in discovery and viewer HTML
            (sealed / ".blind").unlink()
            sets, problems = discover_sets([("sealed", sealed, None)], base_root=root)
            self.assertEqual(1, len(sets))
            html_out = render_viewer_html(sets)
            self.assertIn("S-001", html_out)

    def test_sealed_set_rejects_prompt_in_projection_and_id_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad = root / "bad-sealed"
            _write_json(bad / "projection.json", [
                {"id": "B-001", "prompt": "leaked prompt"},
            ])
            _write_json(bad / "private/cases.json", [{"id": "B-001", "prompt": "q1"}])
            _write_json(bad / "private/questions.json", [{"id": "B-002", "prompt": "q2"}])
            problems = check_set(bad)
            self.assertTrue(any("must not expose prompt/turns/gold" in p for p in problems))
            self.assertTrue(any("different question id sets" in p for p in problems))

    def test_rejects_write_shape_leak_in_questions_and_projection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad = root / "leaked-write-shape"
            _write_json(bad / "projection.json", [
                {"id": "W-001", "start_route": "/index", "write_shape": "state_action"},
            ])
            _write_json(bad / "private/cases.json", [
                {"id": "W-001", "prompt": "审核单据", "write_shape": "state_action"},
            ])
            _write_json(bad / "private/questions.json", [
                {"id": "W-001", "prompt": "审核单据", "compound_read_write": True},
            ])
            problems = check_set(bad)
            self.assertTrue(any("questions.json must not contain gold fields" in p for p in problems))
            self.assertTrue(any("must not expose prompt/turns/gold" in p for p in problems))

            # P2-3: nested difficulty.write_shape / compound_read_write leaks must also be rejected.
            nested = root / "leaked-nested-difficulty"
            _write_json(nested / "projection.json", [
                {"id": "W-002", "difficulty": {"write": True, "write_shape": "relational_doc"}},
            ])
            _write_json(nested / "private/cases.json", [
                {"id": "W-002", "prompt": "建销售单", "difficulty": {"write": True, "write_shape": "relational_doc"}},
            ])
            _write_json(nested / "private/questions.json", [
                {"id": "W-002", "prompt": "建销售单", "difficulty": {"compound_read_write": True}},
            ])
            nested_problems = check_set(nested)
            self.assertTrue(any("questions.json must not contain gold fields" in p for p in nested_problems))
            self.assertTrue(any("must not expose prompt/turns/gold" in p for p in nested_problems))

    def test_cli_list_accepts_positional_dir_and_viewer_preserves_placeholders(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ds = root / "set-a"
            _write_json(ds / "cases.json", [{"id": "A-1", "prompt": "contains __SUBTITLE__ token"}])
            self.assertEqual(0, cli_main(["--list", str(root)]))
            _write_json(ds / "runs.json", {"not": "a list"})
            self.assertEqual(1, cli_main(["--list", str(root)]))
            sets, problems = discover_sets([("group", ds, None)], base_root=root)
            self.assertEqual(1, len(sets))
            self.assertTrue(any("expected JSON list" in p for p in problems))
            html_out = render_viewer_html(sets, subtitle="CUSTOM_SUB")
            self.assertIn("CUSTOM_SUB", html_out)
            self.assertIn("contains __SUBTITLE__ token", html_out)


if __name__ == "__main__":
    unittest.main()
