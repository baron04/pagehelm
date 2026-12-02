#!/usr/bin/env python3
"""Blind-safe 4-stratum start-route and answer-page overlap gate for evaluation sets.

Verifies balanced starting-route strata without printing prompts or gold:
  - ``answer_page``         : 3%..7.5%  (target ~5%), excludes pure navigation cases
  - ``same_module_sibling`` : 15%..25%  (target ~20%), 0% overlap with turn-1 target routes
  - ``hub_index``           : 45%..55%  (target ~50%), start_route matches hub route (default ``/index``)
  - ``cross_module``        : 20%..30%  (target ~25%), 0% overlap with turn-1 target routes

Outputs only aggregate counts, ratios, and structural violation codes.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path

VALID_STRATA = frozenset({"answer_page", "same_module_sibling", "hub_index", "cross_module"})
PURE_NAV_CATEGORIES = frozenset({"navigate", "navigation", "页面定位", "导航", "打开页面"})


def _norm_route(route: object) -> str:
    raw = str(route or "").strip().split("?")[0].split("#")[0].rstrip("/")
    return raw or "/"


def _routes_overlap(start_route: str, target_routes: list[str], *, hub_route: str = "/index") -> bool:
    sr = _norm_route(start_route)
    if sr in ("/", hub_route):
        return False
    for tr_raw in target_routes:
        tr = _norm_route(tr_raw)
        if tr in ("/", hub_route):
            continue
        if sr == tr or sr.startswith(tr + "/") or tr.startswith(sr + "/"):
            return True
    return False


def _load_list(doc: object) -> list[dict]:
    if isinstance(doc, list):
        return [x for x in doc if isinstance(x, dict)]
    if isinstance(doc, dict):
        for key in ("cases", "items", "entries", "questions"):
            if isinstance(doc.get(key), list):
                return [x for x in doc[key] if isinstance(x, dict)]
    return []


def _extract_start_route(case: dict) -> str:
    if isinstance(case.get("start_route"), str) and case["start_route"].strip():
        return _norm_route(case["start_route"])
    ctx = case.get("context")
    if isinstance(ctx, dict):
        page = ctx.get("page")
        if isinstance(page, dict) and page.get("route"):
            return _norm_route(page["route"])
    return ""


def _extract_stratum(case: dict) -> str:
    val = case.get("start_route_stratum") or case.get("route_stratum") or ""
    return str(val).strip()


def _extract_target_routes(case: dict) -> list[str]:
    out: list[str] = []
    for key in ("turn1_target_routes", "target_routes", "answer_routes"):
        val = case.get(key)
        if isinstance(val, list):
            out.extend(_norm_route(x) for x in val if isinstance(x, str) and x.strip())
        elif isinstance(val, str) and val.strip():
            out.append(_norm_route(val))
    for key in ("turn1_target_route", "target_route", "answer_route"):
        val = case.get(key)
        if isinstance(val, str) and val.strip():
            out.append(_norm_route(val))
    return sorted(set(out))


def _is_pure_navigation(case: dict) -> bool:
    cat = str(case.get("category") or "").strip().lower()
    if cat in PURE_NAV_CATEGORIES:
        diff = case.get("difficulty") or {}
        has_conditions = isinstance(diff, dict) and int(diff.get("conditions") or 0) >= 2
        has_write = isinstance(diff, dict) and bool(diff.get("write"))
        has_multi = isinstance(diff, dict) and bool(diff.get("multi_turn"))
        if not (has_conditions or has_write or has_multi):
            return True
    return False


def check_set_dir(
    set_dir: Path,
    *,
    hub_route: str = "/index",
    min_answer_pct: float = 0.03,
    max_answer_pct: float = 0.075,
    min_sibling_pct: float = 0.15,
    max_sibling_pct: float = 0.25,
    min_hub_pct: float = 0.45,
    max_hub_pct: float = 0.55,
    min_cross_pct: float = 0.20,
    max_cross_pct: float = 0.30,
) -> dict:
    set_dir = Path(set_dir).resolve()
    priv = set_dir / "private"
    source_dir = priv if (priv / "cases.json").is_file() else set_dir
    cases_path = source_dir / "cases.json"
    questions_path = source_dir / "questions.json"
    proj_path = set_dir / "projection.json"

    problems: list[str] = []
    if not cases_path.is_file():
        raise FileNotFoundError(f"missing_cases_json:{cases_path}")
    cases = _load_list(json.loads(cases_path.read_text(encoding="utf-8")))
    if not cases:
        raise ValueError(f"empty_cases_json:{cases_path}")

    q_by_id: dict[str, dict] = {}
    if questions_path.is_file():
        for q in _load_list(json.loads(questions_path.read_text(encoding="utf-8"))):
            if q.get("id"):
                q_by_id[str(q["id"])] = q

    proj_by_id: dict[str, dict] = {}
    has_projection = proj_path.is_file()
    if has_projection:
        for p in _load_list(json.loads(proj_path.read_text(encoding="utf-8"))):
            if p.get("id"):
                proj_by_id[str(p["id"])] = p
    elif source_dir == priv:
        problems.append("missing_projection_json")

    norm_hub = _norm_route(hub_route)
    counts: Counter[str] = Counter()
    overlap_violations = 0
    missing_targets = 0
    missing_stratum = 0
    pure_nav_in_answer = 0
    hub_route_mismatch = 0
    answer_not_overlapping = 0
    projection_mismatch = 0
    questions_mismatch = 0

    for c in cases:
        cid = str(c.get("id") or "")
        sr = _extract_start_route(c)
        stratum = _extract_stratum(c)
        targets = _extract_target_routes(c)

        if not sr:
            problems.append(f"missing_start_route:{cid}")
        if stratum not in VALID_STRATA:
            missing_stratum += 1
        else:
            counts[stratum] += 1

        if not targets and str(c.get("polarity") or "positive") != "boundary":
            missing_targets += 1

        overlaps = _routes_overlap(sr, targets, hub_route=norm_hub) if (sr and targets) else False
        if stratum == "hub_index" and sr != norm_hub:
            hub_route_mismatch += 1
        elif stratum == "answer_page":
            if targets and not overlaps:
                answer_not_overlapping += 1
            if _is_pure_navigation(c):
                pure_nav_in_answer += 1
        elif stratum in ("same_module_sibling", "cross_module"):
            if overlaps:
                overlap_violations += 1

        if cid in q_by_id:
            q_sr = _extract_start_route(q_by_id[cid])
            if q_sr and q_sr != sr:
                questions_mismatch += 1
        if has_projection:
            p_row = proj_by_id.get(cid)
            if p_row is None:
                projection_mismatch += 1
            else:
                p_sr = _extract_start_route(p_row)
                p_st = _extract_stratum(p_row)
                if p_sr != sr or p_st != stratum:
                    projection_mismatch += 1

    total = len(cases)
    ratios = {k: round(counts[k] / total, 4) for k in sorted(VALID_STRATA)}

    if missing_stratum:
        problems.append(f"invalid_or_missing_stratum_count={missing_stratum}")
    if missing_targets:
        problems.append(f"missing_turn1_target_routes_count={missing_targets}")
    if overlap_violations:
        problems.append(f"non_answer_stratum_overlaps_target_count={overlap_violations}")
    if answer_not_overlapping:
        problems.append(f"answer_page_does_not_match_target_count={answer_not_overlapping}")
    if pure_nav_in_answer:
        problems.append(f"pure_navigation_in_answer_page_count={pure_nav_in_answer}")
    if hub_route_mismatch:
        problems.append(f"hub_index_not_slash_index_count={hub_route_mismatch}")
    if questions_mismatch:
        problems.append(f"questions_json_start_route_mismatch_count={questions_mismatch}")
    if projection_mismatch:
        problems.append(f"projection_json_mismatch_count={projection_mismatch}")

    bounds = [
        ("answer_page", min_answer_pct, max_answer_pct),
        ("same_module_sibling", min_sibling_pct, max_sibling_pct),
        ("hub_index", min_hub_pct, max_hub_pct),
        ("cross_module", min_cross_pct, max_cross_pct),
    ]
    for name, lo, hi in bounds:
        r = counts[name] / total
        if r < lo or r > hi:
            problems.append(f"stratum_ratio_out_of_bounds:{name}={r:.4f} (allowed {lo:.3f}..{hi:.3f})")

    return {
        "schema": "route-strata-gate-v1",
        "set_dir": set_dir.name,
        "total_cases": total,
        "counts": {k: counts[k] for k in sorted(VALID_STRATA)},
        "ratios": ratios,
        "overlap_violations": overlap_violations,
        "pure_nav_in_answer": pure_nav_in_answer,
        "missing_targets": missing_targets,
        "projection_mismatch": projection_mismatch,
        "passed": len(problems) == 0,
        "problems": problems,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Blind-safe gate check for 4-stratum start-route rules.")
    parser.add_argument("--set-dir", required=True, help="Path to evaluation set directory.")
    parser.add_argument("--hub-route", default="/index", help="Application home/hub route (default: /index).")
    args = parser.parse_args(argv)
    result = check_set_dir(Path(args.set_dir), hub_route=args.hub_route)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
