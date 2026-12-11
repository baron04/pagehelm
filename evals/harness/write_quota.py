#!/usr/bin/env python3
"""Blind-safe write-proportion and write-shape diversity gate for evaluation sets.

Verifies positive write ratios and write-shape composition without printing prompts,
case IDs, or gold answers:
  - ``freq``  : fixed 25% positive writes (``round(positive * 0.25)``),
                ``flat_crud <= 50%``, ``relational_doc >= 20%``, ``state_action >= 12.5%``,
                ``compound_read_write >= 20%``
  - ``hard``  : ``>= 33%`` positive writes,
                ``flat_crud <= 45%``, ``relational_doc >= 25%``, ``state_action >= 20%``,
                ``prefill_handoff >= 5%`` (at least 1), ``compound_read_write >= 20%``
  - ``write`` : ``100%`` positive writes,
                ``flat_crud <= 40%``, ``relational_doc >= 25%``, ``state_action >= 20%``,
                ``prefill_handoff >= 5%`` (at least 2), ``compound_read_write >= 20%``

Outputs only aggregate counts, ratios, and structural violation codes.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path

VALID_WRITE_SHAPES = frozenset({
    "flat_crud",
    "relational_doc",
    "state_action",
    "prefill_handoff",
})

_EXPLICIT_WRITE_CATEGORIES = frozenset({
    "write",
    "writes",
    "record_create",
    "record_update",
    "prefill",
    "prefill_handoff",
    "写入",
    "预填",
})
_MIXED_CATEGORIES = frozenset({"mixed", "hybrid", "compound", "mixed_read_write", "compound_read_write", "混合"})
_BOUNDARY_TOKENS = ("boundary", "边界")


@dataclass(frozen=True)
class WriteQuotaProfile:
    name: str
    exact_write_ratio: float | None = None
    exact_write_tolerance: float = 0.01
    min_write_ratio: float = 0.0
    max_write_ratio: float = 1.0
    max_flat_crud_ratio: float = 0.50
    min_relational_doc_ratio: float = 0.20
    min_state_action_ratio: float = 0.125
    min_prefill_handoff_ratio: float = 0.0
    min_prefill_handoff_count: int = 0
    min_compound_read_write_ratio: float = 0.20


PROFILES: dict[str, WriteQuotaProfile] = {
    "freq": WriteQuotaProfile(
        name="freq",
        exact_write_ratio=0.25,
        max_flat_crud_ratio=0.50,
        min_relational_doc_ratio=0.20,
        min_state_action_ratio=0.125,
        min_prefill_handoff_ratio=0.0,
        min_prefill_handoff_count=0,
        min_compound_read_write_ratio=0.20,
    ),
    "hard": WriteQuotaProfile(
        name="hard",
        min_write_ratio=0.33,
        max_write_ratio=1.0,
        max_flat_crud_ratio=0.45,
        min_relational_doc_ratio=0.25,
        min_state_action_ratio=0.20,
        min_prefill_handoff_ratio=0.05,
        min_prefill_handoff_count=1,
        min_compound_read_write_ratio=0.20,
    ),
    "write": WriteQuotaProfile(
        name="write",
        min_write_ratio=1.0,
        max_write_ratio=1.0,
        max_flat_crud_ratio=0.40,
        min_relational_doc_ratio=0.25,
        min_state_action_ratio=0.20,
        min_prefill_handoff_ratio=0.05,
        min_prefill_handoff_count=2,
        min_compound_read_write_ratio=0.20,
    ),
}


def _load_list(doc: object) -> list[dict]:
    if isinstance(doc, list):
        return [x for x in doc if isinstance(x, dict)]
    if isinstance(doc, dict):
        for key in ("cases", "items", "entries", "questions"):
            if isinstance(doc.get(key), list):
                return [x for x in doc[key] if isinstance(x, dict)]
    return []


def _is_boundary(case: dict) -> bool:
    pol = str(case.get("polarity") or "").strip().lower()
    if pol == "boundary" or case.get("is_boundary") is True:
        return True
    cat = str(case.get("category") or "").strip().lower()
    return any(tok in cat for tok in _BOUNDARY_TOKENS)


def _extract_write_shape(case: dict) -> str:
    diff = case.get("difficulty") if isinstance(case.get("difficulty"), dict) else {}
    raw = case.get("write_shape")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = diff.get("write_shape")
    return str(raw or "").strip().lower()


def _classify_positive_write(case: dict) -> tuple[bool | None, str]:
    """Return ``(is_write, write_shape)`` where ``None`` indicates an ambiguous mixed case."""
    diff = case.get("difficulty") if isinstance(case.get("difficulty"), dict) else {}
    write_shape = _extract_write_shape(case)
    if isinstance(diff.get("write"), bool):
        return diff["write"], write_shape
    if write_shape:
        return True, write_shape
    cat = str(case.get("category") or "").strip().lower()
    if cat in _EXPLICIT_WRITE_CATEGORIES:
        return True, write_shape
    if cat in _MIXED_CATEGORIES:
        return None, write_shape
    return False, write_shape


def _is_compound_read_write(case: dict) -> bool:
    diff = case.get("difficulty") if isinstance(case.get("difficulty"), dict) else {}
    for container in (case, diff):
        if isinstance(container.get("compound_read_write"), bool):
            return container["compound_read_write"]
    if isinstance(diff.get("mixed_read_write"), bool):
        return diff["mixed_read_write"]
    cat = str(case.get("category") or "").strip().lower()
    return cat in _MIXED_CATEGORIES


def check_set_dir(
    set_dir: Path,
    *,
    profile: str,
    min_boundaries: int = 0,
    allow_legacy_missing_shapes: bool = False,
) -> dict:
    """Validate positive write proportion and write-shape composition for a question set."""
    if profile not in PROFILES:
        raise ValueError(f"unknown_profile:{profile} (expected one of {sorted(PROFILES)})")
    spec = PROFILES[profile]

    set_dir = Path(set_dir).resolve()
    priv = set_dir / "private"
    source_dir = priv if (priv / "cases.json").is_file() else set_dir
    cases_path = source_dir / "cases.json"
    if not cases_path.is_file():
        raise FileNotFoundError(f"missing_cases_json:{cases_path}")
    cases = _load_list(json.loads(cases_path.read_text(encoding="utf-8")))
    if not cases:
        raise ValueError(f"empty_cases_json:{cases_path}")

    problems: list[str] = []
    positive_cases = 0
    boundary_cases = 0
    write_positive_cases = 0
    compound_read_write_count = 0
    missing_or_invalid_write_shape = 0
    ambiguous_mixed_cases = 0
    non_write_with_write_shape = 0
    shape_counts: Counter[str] = Counter()

    for case in cases:
        if _is_boundary(case):
            boundary_cases += 1
            continue
        positive_cases += 1
        is_write, shape = _classify_positive_write(case)
        if is_write is None:
            ambiguous_mixed_cases += 1
            continue
        if not is_write:
            if shape:
                non_write_with_write_shape += 1
            continue
        write_positive_cases += 1
        if _is_compound_read_write(case):
            compound_read_write_count += 1
        if shape in VALID_WRITE_SHAPES:
            shape_counts[shape] += 1
        else:
            missing_or_invalid_write_shape += 1

    if positive_cases == 0:
        problems.append("no_positive_cases")
    if boundary_cases < min_boundaries:
        problems.append(f"boundary_count_below_min:{boundary_cases} (min {min_boundaries})")
    if ambiguous_mixed_cases:
        problems.append(f"ambiguous_mixed_case_count={ambiguous_mixed_cases}")
    if non_write_with_write_shape:
        problems.append(f"non_write_case_has_write_shape_count={non_write_with_write_shape}")

    write_ratio = (write_positive_cases / positive_cases) if positive_cases else 0.0
    if positive_cases > 0:
        if spec.exact_write_ratio is not None:
            expected_count = round(positive_cases * spec.exact_write_ratio)
            effective_tol = max(spec.exact_write_tolerance, 0.5 / positive_cases)
            if (
                write_positive_cases != expected_count
                or abs(write_ratio - spec.exact_write_ratio) > effective_tol + 1e-9
            ):
                problems.append(
                    f"write_positive_ratio_not_fixed:{write_positive_cases}/{positive_cases}"
                    f" ({write_ratio:.4f}; expected {expected_count}/{positive_cases}"
                    f" = {spec.exact_write_ratio:.2f})"
                )
        else:
            if write_ratio < spec.min_write_ratio - 1e-9 or write_ratio > spec.max_write_ratio + 1e-9:
                problems.append(
                    f"write_positive_ratio_out_of_bounds:{write_positive_cases}/{positive_cases}"
                    f" ({write_ratio:.4f}; allowed {spec.min_write_ratio:.3f}..{spec.max_write_ratio:.3f})"
                )

    shape_ratios = {
        k: round(shape_counts[k] / write_positive_cases, 4) if write_positive_cases else 0.0
        for k in sorted(VALID_WRITE_SHAPES)
    }
    compound_ratio = (
        round(compound_read_write_count / write_positive_cases, 4) if write_positive_cases else 0.0
    )

    if write_positive_cases == 0:
        if (spec.exact_write_ratio or 0.0) > 0 or spec.min_write_ratio > 0:
            problems.append("no_write_positive_cases")
    else:
        if missing_or_invalid_write_shape and not allow_legacy_missing_shapes:
            problems.append(
                f"invalid_or_missing_write_shape_count={missing_or_invalid_write_shape}"
            )
        if not (missing_or_invalid_write_shape and allow_legacy_missing_shapes):
            flat_ratio = shape_counts["flat_crud"] / write_positive_cases
            if flat_ratio > spec.max_flat_crud_ratio + 1e-9:
                problems.append(
                    f"flat_crud_ratio_above_max:{shape_counts['flat_crud']}/{write_positive_cases}"
                    f" ({flat_ratio:.4f}; max {spec.max_flat_crud_ratio:.3f})"
                )
            rel_ratio = shape_counts["relational_doc"] / write_positive_cases
            if rel_ratio < spec.min_relational_doc_ratio - 1e-9:
                problems.append(
                    f"relational_doc_ratio_below_min:{shape_counts['relational_doc']}/{write_positive_cases}"
                    f" ({rel_ratio:.4f}; min {spec.min_relational_doc_ratio:.3f})"
                )
            state_ratio = shape_counts["state_action"] / write_positive_cases
            if state_ratio < spec.min_state_action_ratio - 1e-9:
                problems.append(
                    f"state_action_ratio_below_min:{shape_counts['state_action']}/{write_positive_cases}"
                    f" ({state_ratio:.4f}; min {spec.min_state_action_ratio:.3f})"
                )
            prefill_count = shape_counts["prefill_handoff"]
            prefill_ratio = prefill_count / write_positive_cases
            if (
                prefill_count < spec.min_prefill_handoff_count
                or prefill_ratio < spec.min_prefill_handoff_ratio - 1e-9
            ):
                problems.append(
                    f"prefill_handoff_below_min:{prefill_count}/{write_positive_cases}"
                    f" ({prefill_ratio:.4f}; min count {spec.min_prefill_handoff_count},"
                    f" min ratio {spec.min_prefill_handoff_ratio:.3f})"
                )
        comp_actual = compound_read_write_count / write_positive_cases
        if comp_actual < spec.min_compound_read_write_ratio - 1e-9:
            problems.append(
                f"compound_read_write_ratio_below_min:{compound_read_write_count}/{write_positive_cases}"
                f" ({comp_actual:.4f}; min {spec.min_compound_read_write_ratio:.3f})"
            )

    return {
        "schema": "write-quota-gate-v1",
        "set_dir": set_dir.name,
        "profile": profile,
        "total_cases": len(cases),
        "positive_cases": positive_cases,
        "boundary_cases": boundary_cases,
        "write_positive_cases": write_positive_cases,
        "write_positive_ratio": round(write_ratio, 4),
        "write_shape_counts": {k: shape_counts[k] for k in sorted(VALID_WRITE_SHAPES)},
        "write_shape_ratios": shape_ratios,
        "compound_read_write_count": compound_read_write_count,
        "compound_read_write_ratio": compound_ratio,
        "missing_or_invalid_write_shape": missing_or_invalid_write_shape,
        "ambiguous_mixed_cases": ambiguous_mixed_cases,
        "non_write_with_write_shape": non_write_with_write_shape,
        "passed": len(problems) == 0,
        "problems": problems,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Blind-safe gate check for positive write ratios and write-shape diversity."
    )
    parser.add_argument("--set-dir", required=True, help="Path to evaluation set directory.")
    parser.add_argument(
        "--profile",
        required=True,
        choices=sorted(PROFILES),
        help="Quota profile: freq (fixed 25%%), hard (>=33%%), or write (100%%).",
    )
    parser.add_argument(
        "--min-boundaries",
        type=int,
        default=0,
        help="Optional minimum boundary case count (default: 0).",
    )
    args = parser.parse_args(argv)
    result = check_set_dir(
        Path(args.set_dir),
        profile=args.profile,
        min_boundaries=args.min_boundaries,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
