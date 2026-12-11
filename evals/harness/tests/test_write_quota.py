"""Offline unit tests for evals.harness.write_quota."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from evals.harness import check_write_quota
from evals.harness.write_quota import main as write_quota_cli_main


def _make_set(
    root: Path,
    *,
    read_count: int,
    write_specs: list[tuple[str, bool]],
    boundary_count: int = 8,
    sealed: bool = True,
) -> Path:
    cases: list[dict] = []
    idx = 1
    for _ in range(read_count):
        cases.append({
            "id": f"Q-{idx:03d}",
            "prompt": "read secret prompt that must never leak",
            "category": "query",
            "polarity": "positive",
            "difficulty": {"write": False},
        })
        idx += 1
    for shape, is_compound in write_specs:
        cases.append({
            "id": f"Q-{idx:03d}",
            "prompt": "write secret prompt that must never leak",
            "category": "mixed" if is_compound else "write",
            "polarity": "positive",
            "write_shape": shape,
            "compound_read_write": is_compound,
            "difficulty": {"write": True},
        })
        idx += 1
    for _ in range(boundary_count):
        cases.append({
            "id": f"Q-{idx:03d}",
            "prompt": "boundary secret prompt",
            "category": "boundary",
            "polarity": "boundary",
        })
        idx += 1

    target = root / "private" if sealed else root
    target.mkdir(parents=True, exist_ok=True)
    (target / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
    return root


class WriteQuotaGateTests(unittest.TestCase):
    def test_freq_profile_requires_fixed_25_percent_and_diverse_shapes(self):
        # 60 positive = 45 read + 15 write (exact 25%): 7 flat, 4 relational, 3 state, 1 prefill; 4 compound
        writes = (
            [("flat_crud", True)] * 2
            + [("flat_crud", False)] * 5
            + [("relational_doc", True)] * 1
            + [("relational_doc", False)] * 3
            + [("state_action", True)] * 1
            + [("state_action", False)] * 2
            + [("prefill_handoff", False)] * 1
        )
        with tempfile.TemporaryDirectory() as td:
            root = _make_set(Path(td) / "freq-ok", read_count=45, write_specs=writes)
            report = check_write_quota(root, profile="freq", min_boundaries=8)
            self.assertTrue(report["passed"], report["problems"])
            self.assertEqual(15, report["write_positive_cases"])
            self.assertEqual(0.25, report["write_positive_ratio"])
            self.assertNotIn("secret prompt", json.dumps(report))

        # Off by 1 write (14/60 = 23.3%) must fail freq fixed 25% gate
        with tempfile.TemporaryDirectory() as td:
            root = _make_set(Path(td) / "freq-low", read_count=46, write_specs=writes[:-1])
            report = check_write_quota(root, profile="freq")
            self.assertFalse(report["passed"])
            self.assertTrue(any("write_positive_ratio_not_fixed" in p for p in report["problems"]))

        # Flat-CRUD collapse (10/15 flat_crud = 66.7%) must fail freq shape gate
        flat_heavy = (
            [("flat_crud", True)] * 3
            + [("flat_crud", False)] * 7
            + [("relational_doc", False)] * 3
            + [("state_action", False)] * 2
        )
        with tempfile.TemporaryDirectory() as td:
            root = _make_set(Path(td) / "freq-flat", read_count=45, write_specs=flat_heavy)
            report = check_write_quota(root, profile="freq")
            self.assertFalse(report["passed"])
            self.assertTrue(any("flat_crud_ratio_above_max" in p for p in report["problems"]))

    def test_hard_profile_requires_ge_33_percent_and_all_four_shapes(self):
        # 60 positive = 40 read + 20 write (33.3%): 8 flat, 6 relational, 4 state, 2 prefill; 5 compound
        writes = (
            [("flat_crud", True)] * 2
            + [("flat_crud", False)] * 6
            + [("relational_doc", True)] * 2
            + [("relational_doc", False)] * 4
            + [("state_action", True)] * 1
            + [("state_action", False)] * 3
            + [("prefill_handoff", False)] * 2
        )
        with tempfile.TemporaryDirectory() as td:
            root = _make_set(Path(td) / "hard-ok", read_count=40, write_specs=writes)
            report = check_write_quota(root, profile="hard", min_boundaries=8)
            self.assertTrue(report["passed"], report["problems"])
            self.assertEqual(20, report["write_positive_cases"])
            self.assertAlmostEqual(0.3333, report["write_positive_ratio"], places=4)

        # 16/64 (25%) fails hard >=33%
        writes_16 = (
            [("flat_crud", True)] * 2
            + [("flat_crud", False)] * 5
            + [("relational_doc", True)] * 1
            + [("relational_doc", False)] * 3
            + [("state_action", True)] * 1
            + [("state_action", False)] * 3
            + [("prefill_handoff", False)] * 1
        )
        with tempfile.TemporaryDirectory() as td:
            root = _make_set(Path(td) / "hard-low", read_count=48, write_specs=writes_16)
            report = check_write_quota(root, profile="hard")
            self.assertFalse(report["passed"])
            self.assertTrue(any("write_positive_ratio_out_of_bounds" in p for p in report["problems"]))

        # Missing prefill_handoff fails hard
        no_prefill = (
            [("flat_crud", True)] * 2
            + [("flat_crud", False)] * 7
            + [("relational_doc", True)] * 1
            + [("relational_doc", False)] * 5
            + [("state_action", True)] * 1
            + [("state_action", False)] * 4
        )
        with tempfile.TemporaryDirectory() as td:
            root = _make_set(Path(td) / "hard-noprefill", read_count=40, write_specs=no_prefill)
            report = check_write_quota(root, profile="hard")
            self.assertFalse(report["passed"])
            self.assertTrue(any("prefill_handoff_below_min" in p for p in report["problems"]))

    def test_write_profile_requires_100_percent_writes_and_stricter_flat_cap(self):
        # 40 write positives + 8 boundaries: 14 flat (35%), 12 relational (30%), 10 state (25%), 4 prefill (10%); 10 compound
        writes = (
            [("flat_crud", True)] * 4
            + [("flat_crud", False)] * 10
            + [("relational_doc", True)] * 3
            + [("relational_doc", False)] * 9
            + [("state_action", True)] * 3
            + [("state_action", False)] * 7
            + [("prefill_handoff", False)] * 4
        )
        with tempfile.TemporaryDirectory() as td:
            root = _make_set(Path(td) / "write-ok", read_count=0, write_specs=writes, boundary_count=8)
            report = check_write_quota(root, profile="write", min_boundaries=8)
            self.assertTrue(report["passed"], report["problems"])
            self.assertEqual(40, report["write_positive_cases"])
            self.assertEqual(1.0, report["write_positive_ratio"])
            self.assertEqual(0, write_quota_cli_main(["--set-dir", str(root), "--profile", "write", "--min-boundaries", "8"]))

        # Any non-write positive fails write profile
        with tempfile.TemporaryDirectory() as td:
            root = _make_set(Path(td) / "write-impure", read_count=1, write_specs=writes, boundary_count=8, sealed=False)
            report = check_write_quota(root, profile="write")
            self.assertFalse(report["passed"])
            self.assertTrue(any("write_positive_ratio_out_of_bounds" in p for p in report["problems"]))

    def test_fail_closed_on_missing_shape_ambiguous_mixed_and_non_write_shape(self):
        cases = [
            {"id": "C-1", "prompt": "p1", "category": "write", "polarity": "positive"},
            {"id": "C-2", "prompt": "p2", "category": "mixed", "polarity": "positive"},
            {
                "id": "C-3",
                "prompt": "p3",
                "category": "query",
                "polarity": "positive",
                "write_shape": "flat_crud",
                "difficulty": {"write": False},
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "bad"
            root.mkdir()
            (root / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
            report = check_write_quota(root, profile="hard")
            self.assertFalse(report["passed"])
            self.assertEqual(1, report["missing_or_invalid_write_shape"])
            self.assertEqual(1, report["ambiguous_mixed_cases"])
            self.assertEqual(1, report["non_write_with_write_shape"])
            self.assertEqual(1, write_quota_cli_main(["--set-dir", str(root), "--profile", "hard"]))

    def test_freq_satisfiable_for_non_multiple_of_4_and_read_category_not_misclassified(self):
        # P2-2: 30 positives -> round(30 * 0.25) = 8 writes (26.67%) must pass; 7/30 must fail.
        writes_8 = (
            [("flat_crud", True)] * 1
            + [("flat_crud", False)] * 3
            + [("relational_doc", True)] * 1
            + [("relational_doc", False)] * 1
            + [("state_action", False)] * 1
            + [("prefill_handoff", False)] * 1
        )
        with tempfile.TemporaryDirectory() as td:
            root = _make_set(Path(td) / "freq-30-ok", read_count=22, write_specs=writes_8)
            report = check_write_quota(root, profile="freq")
            self.assertTrue(report["passed"], report["problems"])
            self.assertEqual(8, report["write_positive_cases"])
        with tempfile.TemporaryDirectory() as td:
            root = _make_set(Path(td) / "freq-30-low", read_count=23, write_specs=writes_8[:-1])
            report = check_write_quota(root, profile="freq")
            self.assertFalse(report["passed"])
            self.assertTrue(any("write_positive_ratio_not_fixed" in p for p in report["problems"]))
        # P2-4: Read category containing "修改"/"变更" without difficulty.write must not count as write.
        cases = [{"id": "R-1", "prompt": "查修改记录", "category": "修改记录查询", "polarity": "positive"}]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "read-cat"
            root.mkdir()
            (root / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
            report = check_write_quota(root, profile="freq")
            self.assertEqual(0, report["write_positive_cases"])
            self.assertEqual(0, report["missing_or_invalid_write_shape"])


if __name__ == "__main__":
    unittest.main()
