"""Canonical question-set format parser, validator, and HTML viewer renderer.

Format specification: ``.agents/skills/author-agent-evals/references/question-format.md``.

Supports both:
- Flat question sets: ``<dir>/cases.json`` and/or ``<dir>/questions.json``
- Sealed question sets: ``<dir>/projection.json`` + ``<dir>/private/{cases,questions}.json``
  (blind-excluded from HTML viewer discovery whenever ``.blind`` exists or the path is excluded)
"""
from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Iterable

HERE = Path(__file__).resolve().parent
TEMPLATE_PATH = HERE / "template.html"

GOLD = "cases.json"
INPUTS = ("questions.json",)
SKIP_DIRS = frozenset({"raw", "operations", "logs", "node_modules", "__pycache__", "host", "out"})


def questions_of(path: Path) -> tuple[dict, list[dict]]:
    """Return ``(metadata, questions)`` from a list or ``{"questions": [...]}`` object."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return {}, data
    if isinstance(data, dict) and isinstance(data.get("questions"), list):
        return {k: v for k, v in data.items() if k != "questions"}, data["questions"]
    raise ValueError("neither a list nor an object with a `questions` list")


def shown(value: object, limit: int) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        out = value
    elif isinstance(value, list) and all(isinstance(v, str) for v in value):
        out = "\n".join(f"· {v}" for v in value)
    else:
        out = json.dumps(value, ensure_ascii=False)
    return out if len(out) <= limit else out[:limit] + "…"


def parse_question(row: dict, problems: list[str]) -> dict | None:
    key = str(row.get("id", ""))
    turns = (
        row.get("turns")
        if isinstance(row.get("turns"), list)
        else ([row["prompt"]] if isinstance(row.get("prompt"), str) and row["prompt"] else [])
    )
    if not key or not turns or not all(isinstance(t, str) for t in turns):
        problems.append(f"{key or '(no id)'}: needs `id` and `prompt`, or `turns` as a list of strings")
        return None
    context = row.get("context") if isinstance(row.get("context"), dict) else {}
    page = context.get("page") if isinstance(context.get("page"), dict) else {}
    expected, obligations = row.get("expected_outcome"), row.get("semantic_obligations")
    summary = expected.get("summary") if isinstance(expected, dict) and isinstance(expected.get("summary"), str) else ""
    lead = obligations if isinstance(obligations, list) and obligations else (summary or expected)
    rest = expected if lead is not expected else None
    if rest is not None and summary and lead == summary and len(expected) == 1:
        rest = None
    return {
        "id": key,
        "category": shown(row.get("category"), 80),
        "tag": shown(row.get("module"), 80),
        "turns": turns,
        "start": str(page.get("route") or ""),
        "expected": shown(lead, 1500),
        "detail": shown(rest, 8000),
    }


def parse_record(path: Path) -> dict | None:
    """Read one question's run record from ``result.json``, ``worker-receipt.json``, or a JSON file."""
    files = [path] if path.is_file() else [path / "result.json", path / "worker-receipt.json"]
    for file in files:
        if not (file.is_file() and file.suffix == ".json"):
            continue
        try:
            row = json.loads(file.read_text(encoding="utf-8"))
        except ValueError:
            return None
        if not isinstance(row, dict):
            return None
        turns = row.get("turns") if isinstance(row.get("turns"), list) else []
        answers = [
            str(t.get("answer") or t.get("answer_visible") or "")
            for t in turns
            if isinstance(t, dict)
        ]
        res = row.get("results")
        if isinstance(res, list):
            answers += [str(r.get("answer_visible") or "") for r in res if isinstance(r, dict)]
        outcome = (
            row.get("outcome")
            or row.get("status")
            or row.get("terminal_reason")
            or row.get("terminal")
            or ""
        )
        if not outcome and isinstance(row.get("exit_code"), int):
            outcome = "timeout" if row.get("wall_timeout") else f"exit {row['exit_code']}"
        case = row.get("case") or row.get("task") or row.get("id") or row.get("active_case")
        passed = row.get("passed", row.get("success"))
        return {
            "id": str(case or ""),
            "answer": "\n\n".join(a for a in answers if a) or str(row.get("answer") or ""),
            "outcome": str(outcome),
            "passed": passed if isinstance(passed, bool) else None,
            "verdict": "",
            "reasons": [str(r) for r in row.get("reasons") or ()][:8],
            "seconds": row.get("seconds", row.get("elapsed_s", row.get("wall_s"))),
        }
    return None


def parse_judgements(path: Path, arm: str = "") -> dict[str, dict]:
    """Return ``{question_id: {passed, verdict, reason}}`` from JSON or JSONL judgement files."""
    out: dict[str, dict] = {}

    def put(key, passed=None, verdict="", reason=""):
        if key:
            out[str(key)] = {
                "passed": passed,
                "verdict": str(verdict or ""),
                "reason": str(reason or ""),
            }

    if path.suffix == ".jsonl":
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return out
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or (
                arm and isinstance(row.get("arm"), str) and row["arm"] != arm
            ):
                continue
            put(
                row.get("id") or row.get("case"),
                row.get("correct") if isinstance(row.get("correct"), bool) else None,
                row.get("verdict"),
                row.get("reason") or row.get("note") or row.get("cause"),
            )
        return out

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out

    if not isinstance(data, dict):
        return out
    if isinstance(data.get("cases"), dict):
        for key, row in data["cases"].items():
            if isinstance(row, dict):
                put(
                    key,
                    row.get("ok") if isinstance(row.get("ok"), bool) else None,
                    "",
                    row.get("note") or row.get("cause"),
                )
    elif isinstance(data.get("verdicts"), list):
        for row in data["verdicts"]:
            if isinstance(row, dict):
                put(
                    row.get("id"),
                    row.get("correct") if isinstance(row.get("correct"), bool) else None,
                    "",
                    row.get("reason"),
                )
    elif any(k in data for k in ("correct", "ok", "uncertain", "wrong_completions", "wrong_completion")):
        causes = data.get("causes") or {}
        for key in data.get("correct") or data.get("ok") or ():
            put(key, True)
        for key in data.get("uncertain") or ():
            put(key, None, "", "判定存疑")
        for key in data.get("wrong_completions") or data.get("wrong_completion") or ():
            put(key, False, "", causes.get(key) or "错误完成")
        for key, val in (data.get("boundary") or {}).items():
            if isinstance(val, bool) or val is None:
                put(key, val, "", causes.get(key))
            else:
                text = str(val)
                put(
                    key,
                    True if text.startswith("ok") else False if text.startswith("fail") else None,
                    "",
                    text,
                )
    else:
        for comp, row in data.items():
            head, _, key = str(comp).rpartition("/")
            if head != arm:
                continue
            if isinstance(row, dict):
                put(key, None, row.get("verdict"), row.get("reason"))
            else:
                put(key, None, str(row))
    return out


def runs_of(
    folder: Path,
    problems: list[str],
    *,
    base_root: Path,
    listing: Path | None = None,
    qids: set[str] | frozenset[str] = frozenset(),
    group_filter: str | None = None,
) -> list[dict]:
    """Read runs declared in ``runs.json`` along with any available per-case records and verdicts."""
    path = listing or folder / "runs.json"
    if not path.is_file():
        return []
    out: list[dict] = []
    try:
        listed = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        rel = path.relative_to(base_root) if path.is_relative_to(base_root) else path
        problems.append(f"{rel}: {error}")
        return []
    if not isinstance(listed, list):
        rel = path.relative_to(base_root) if path.is_relative_to(base_root) else path
        problems.append(f"{rel}: expected JSON list")
        return []
    upper = {q.upper() for q in qids}
    for run in listed:
        if not isinstance(run, dict) or not isinstance(run.get("id"), str):
            rel = path.relative_to(base_root) if path.is_relative_to(base_root) else path
            problems.append(f"{rel}: each run entry must be an object with string id")
            continue
        if group_filter is not None and not any(
            isinstance(run.get(field), str) and run[field].startswith(group_filter + "/")
            for field in ("path", "judgement")
        ):
            continue
        homes = [base_root / run["path"]] if isinstance(run.get("path"), str) else []
        rows: dict[str, dict] = {}
        for home in homes:
            if not home.is_dir():
                continue
            for item in sorted(home.iterdir()) + sorted((home / "attempts").glob("*.json")):
                row = parse_record(item)
                if not row:
                    continue
                key = row.pop("id") or item.stem
                if key not in rows or (not rows[key]["answer"] and row["answer"]):
                    rows[key] = row
        if qids:
            rows = {key: row for key, row in rows.items() if key.upper() in upper}
        judged = base_root / run["judgement"] if run.get("judgement") else None
        if judged is not None and judged.is_file():
            for key, verdict in parse_judgements(judged, run.get("judged_as", "")).items():
                if qids and key.upper() not in upper:
                    continue
                row = rows.get(key)
                if row is None:
                    row = rows[key] = {
                        "answer": "",
                        "outcome": "",
                        "passed": None,
                        "verdict": "",
                        "reasons": [],
                        "seconds": None,
                    }
                if verdict["verdict"]:
                    row["verdict"] = verdict["verdict"]
                    row["passed"] = verdict["verdict"].startswith(("完整成功", "正确拒绝"))
                elif verdict["passed"] is not None:
                    row["passed"] = verdict["passed"]
                if verdict["reason"]:
                    row["reasons"] = [verdict["reason"]]
        out.append({
            "id": run["id"],
            "label": run.get("label") or run["id"],
            "path": run.get("path") or "",
            "available": bool(rows),
            "rows": rows,
        })
    return out


def check_set(folder: Path) -> list[str]:
    """Validate one question-set directory (flat or sealed ``private/`` layout) against the canonical format."""
    folder = Path(folder).resolve()
    problems: list[str] = []
    if not folder.is_dir():
        return [f"directory does not exist: {folder}"]

    private_dir = folder / "private"
    is_sealed = private_dir.is_dir() and any((private_dir / name).is_file() for name in (GOLD, *INPUTS))
    target_dir = private_dir if is_sealed else folder

    found = False
    ids_by_file: dict[str, list[str]] = {}
    for name in (GOLD, *INPUTS):
        source = target_dir / name
        if not source.is_file() or source.is_symlink():
            continue
        found = True
        label = f"private/{name}" if is_sealed else name
        try:
            _, rows = questions_of(source)
        except (OSError, ValueError) as error:
            problems.append(f"{label}: {error}")
            continue
        own: list[str] = []
        seen_ids: list[str] = []
        seen_set: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                own.append("entry must be a JSON object")
                continue
            parsed = parse_question(row, own)
            if parsed:
                if parsed["id"] in seen_set:
                    own.append(f"{parsed['id']}: duplicate question id")
                seen_set.add(parsed["id"])
                seen_ids.append(parsed["id"])
            if name == "questions.json" and any(
                k in row
                for k in (
                    "expected_outcome",
                    "semantic_obligations",
                    "gold",
                    "write_shape",
                    "compound_read_write",
                )
            ):
                own.append(f"{row.get('id') or '(no id)'}: questions.json must not contain gold fields")
        ids_by_file[name] = seen_ids
        problems += [f"{label}: {p}" for p in own]

    if not found:
        problems.append(f"no {GOLD} or {INPUTS[0]} here")

    if GOLD in ids_by_file and "questions.json" in ids_by_file:
        if set(ids_by_file[GOLD]) != set(ids_by_file["questions.json"]):
            problems.append("cases.json and questions.json have different question id sets")

    if is_sealed:
        # Public root of a sealed set must not leak gold/prompts directly
        for forbidden in (GOLD, *INPUTS):
            if (folder / forbidden).exists():
                problems.append(f"sealed set root must not contain {forbidden} (keep under private/)")
        proj = folder / "projection.json"
        if not proj.is_file():
            problems.append("sealed set missing projection.json")
        else:
            try:
                proj_data = json.loads(proj.read_text(encoding="utf-8"))
                proj_rows = proj_data if isinstance(proj_data, list) else (
                    proj_data.get("cases") or proj_data.get("questions") or []
                    if isinstance(proj_data, dict) else []
                )
                if not isinstance(proj_rows, list) or not proj_rows:
                    problems.append("projection.json: empty or invalid case list")
                else:
                    for row in proj_rows:
                        if isinstance(row, dict) and (
                            any(
                                k in row
                                for k in (
                                    "prompt",
                                    "expected_outcome",
                                    "semantic_obligations",
                                    "gold",
                                    "write_shape",
                                    "compound_read_write",
                                )
                            )
                            or isinstance(row.get("turns"), list)
                        ):
                            problems.append(
                                f"projection.json: {row.get('id') or '(no id)'} must not expose prompt/turns/gold"
                            )
            except (OSError, ValueError) as error:
                problems.append(f"projection.json: {error}")
    return problems


def discover_sets(
    roots: Iterable[tuple[str, Path, Path | None]],
    *,
    base_root: Path,
    excluded_paths: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[dict], list[str]]:
    """Collect valid non-blind sets from ``(group_name, folder, optional_runs_file)`` tuples."""
    sets: list[dict] = []
    problems: list[str] = []
    for group_name, folder, listing in roots:
        where = (
            folder.relative_to(base_root).as_posix()
            if folder.is_relative_to(base_root)
            else "../" + folder.relative_to(base_root.parent).as_posix()
            if folder.is_relative_to(base_root.parent)
            else folder.as_posix()
        )
        if (folder / ".blind").exists() or where in excluded_paths:
            continue
        source_dir = folder / "private" if (folder / "private").is_dir() and not (folder / GOLD).exists() else folder
        source = source_dir / GOLD if (source_dir / GOLD).exists() else next(
            (source_dir / name for name in INPUTS if (source_dir / name).exists()),
            None,
        )
        if source is None or source.is_symlink():
            continue
        try:
            meta, rows = questions_of(source)
        except (OSError, ValueError) as error:
            problems.append(f"{where}/{source.name}: {error}")
            continue
        own: list[str] = []
        listed = [q for q in (parse_question(r, own) for r in rows if isinstance(r, dict)) if q]
        problems += [f"{where}/{source.name}: {p}" for p in own]
        if listed:
            label = meta.get("label") if isinstance(meta.get("label"), str) else folder.name
            sets.append({
                "phase": group_name,
                "key": group_name + ":" + where,
                "label": label,
                "path": where,
                "gold": source.name == GOLD,
                "questions": listed,
                "runs": runs_of(
                    folder,
                    problems,
                    base_root=base_root,
                    listing=listing,
                    qids={q["id"] for q in listed},
                    group_filter=group_name if where.split("/")[0] != group_name and listing is None else None,
                ),
            })
    return sets, problems


def render_viewer_html(
    sets: list[dict],
    *,
    template_path: Path = TEMPLATE_PATH,
    path_prefix: str = "",
    subtitle: str | None = None,
) -> str:
    """Render the standalone question-set overview HTML page."""
    total = sum(len(s["questions"]) for s in sets)
    data = json.dumps(sets, ensure_ascii=False).replace("</", "<\\/")
    safe_prefix = json.dumps(path_prefix, ensure_ascii=False).replace("</", "<\\/")
    resolved_subtitle = (
        subtitle
        if subtitle is not None
        else f"共 {len(sets)} 个题集入口、{total} 条题目展示，由 <code>evals.question_sets</code> 自动生成。"
    )
    return (
        template_path.read_text(encoding="utf-8")
        .replace("__TOTAL__", str(total))
        .replace("__SETS__", str(len(sets)))
        .replace("__TITLE__", html.escape(f"题集总览（{len(sets)} 个入口，{total} 条展示）"))
        .replace("__PATH_PREFIX__", safe_prefix)
        .replace("__SUBTITLE__", resolved_subtitle)
        .replace("/*__DATA__*/[]", data)
    )
