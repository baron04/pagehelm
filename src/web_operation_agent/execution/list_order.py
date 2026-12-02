"""Application-neutral list default-order enforcement and ordinal reference binding."""
from __future__ import annotations

from collections.abc import Iterable
import json
import re
from typing import Any

from ..privacy import (
    BASELINE_SESSION_HANDOFFS,
    SessionHandoffPolicy,
    redact_sensitive_assignments,
)
from .list_order_ordinals import (
    DeliveredList,
    DeliveredListItem,
    OrdinalReference,
    OrdinalResolution,
    _ALIAS_KEY_RE,
    _DISPLAY_KEYS_PRIORITY,
    _DISPLAY_KEY_SUFFIX_RE,
    _DOC_NOUN_PRECEDING_RE,
    _DOC_SERIAL_PRECEDING_RE,
    _FIRST_ORDINAL_RE,
    _FORWARD_ORDINAL_RE,
    _ID_KEY_EXACT,
    _LAST_ORDINAL_RE,
    _NON_LIST_ORDINAL_FOLLOW,
    _RANKING_METRIC_CONTEXT_RE,
    _RANKING_PRECEDING_RE,
    _REVERSE_ORDINAL_RE,
    _SKIP_IDENTITY_KEY_RE,
    _identity_tokens_for_row,
    _match_line_to_row_indices,
    extract_row_identity,
    parse_ordinal_reference,
    resolve_ordinal_binding,
    target_matches_bound,
    value_matches_other_row,
)
from .list_order_sql import (
    SORT_QUERY_PARAM_KEYS,
    _CN_DIGITS,
    _EXPLICIT_SORT_PATTERNS,
    _ITEM_UNIT,
    _PREFIX_LIMIT_RE,
    _SORT_PARAM_PREFIXES,
    _SQL_AGGREGATE_CALL_RE,
    _SQL_ALIAS_FORBIDDEN,
    _SQL_CLAUSE_SKIP_RE,
    _SQL_FROM_CLAUSE_END_RE,
    _SQL_IDENT_RE,
    _SQL_JOIN_RE,
    _SQL_RIGHT_FULL_JOIN_RE,
    _SQL_TOP_CLAUSE_RE,
    _from_clause_span,
    _has_top_level_aggregate,
    _is_default_row_order,
    _parse_sql_ident,
    _quote_sql_ident,
    _strip_sql_comments,
    _top_level_sql_marks,
    _top_level_sql_skeleton,
    enforce_sql_default_order,
    extract_prefix_limit,
    has_explicit_sort_request,
    is_sort_query_param,
    parse_cn_or_int,
    primary_from_table_alias,
    sql_has_multi_source,
    strip_unrequested_sort_params,
)

_BEGIN_UNTRUSTED = "BEGIN_UNTRUSTED_APPLICATION_DATA"
_END_UNTRUSTED = "END_UNTRUSTED_APPLICATION_DATA"


#: Structured list-line parsers for verifying and repairing delivery order.
_NUMBERED_LINE_RE = re.compile(r"^(\s*)(\d+)\s*([.、)）])(\s*)(.+)$")
_BULLET_LINE_RE = re.compile(r"^(\s*)([-*•])(\s+)(.+)$")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?(?:\s*\|\s*:?-{2,}:?)*\s*\|?\s*$")


def _extract_list_blocks(lines: list[str]) -> list[tuple[str, int, int, list[int]]]:
    """Identify contiguous markdown table / numbered / bulleted blocks in ``lines``."""
    blocks: list[tuple[str, int, int, list[int]]] = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        # Markdown table block: header line with '|', separator line '---', then data lines with '|'
        if (
            "|" in line
            and i + 1 < n
            and _MD_TABLE_SEP_RE.match(lines[i + 1])
        ):
            j = i + 2
            data_lines: list[int] = []
            while j < n and "|" in lines[j] and lines[j].strip():
                data_lines.append(j)
                j += 1
            if data_lines:
                blocks.append(("table", data_lines[0], data_lines[-1] + 1, data_lines))
                i = j
                continue
        # Numbered list block: consecutive lines matching 1. / 1、 / 1)
        if _NUMBERED_LINE_RE.match(line):
            j = i
            item_lines: list[int] = []
            while j < n and _NUMBERED_LINE_RE.match(lines[j]):
                item_lines.append(j)
                j += 1
            if len(item_lines) >= 2:
                blocks.append(("numbered", item_lines[0], item_lines[-1] + 1, item_lines))
                i = j
                continue
        # Bulleted list block
        if _BULLET_LINE_RE.match(line):
            j = i
            item_lines = []
            while j < n and _BULLET_LINE_RE.match(lines[j]):
                item_lines.append(j)
                j += 1
            if len(item_lines) >= 2:
                blocks.append(("bullet", item_lines[0], item_lines[-1] + 1, item_lines))
                i = j
                continue
        i += 1
    return blocks


def check_answer_list_order(
    answer: str,
    source_rows: list[dict],
    *,
    prefix_limit: int | None = None,
) -> dict[str, Any]:
    """Verify whether list items rendered in ``answer`` match ``source_rows`` order (and prefix)."""
    if not isinstance(answer, str) or not answer.strip() or not source_rows:
        return {"matched_indices": [], "in_order": True, "prefix_ok": True, "format": "none"}
    lines = answer.splitlines()
    row_tokens = [_identity_tokens_for_row(row, idx) for idx, row in enumerate(source_rows)]
    blocks = _extract_list_blocks(lines)

    best_block: tuple[str, list[int], list[int]] | None = None
    for fmt, _start, _end, line_idxs in blocks:
        matched: list[int] = []
        matched_line_idxs: list[int] = []
        seen_rows: set[int] = set()
        for li in line_idxs:
            row_idx = _match_line_to_row_indices(lines[li], row_tokens, source_rows)
            if row_idx is not None and row_idx not in seen_rows:
                seen_rows.add(row_idx)
                matched.append(row_idx)
                matched_line_idxs.append(li)
        if matched and (best_block is None or len(matched) > len(best_block[1])):
            best_block = (fmt, matched, matched_line_idxs)

    if best_block is not None and (len(best_block[1]) >= 2 or (prefix_limit is not None and best_block[1])):
        fmt, matched, _ = best_block
    else:
        # Fallback: scan prose mentions by earliest character offset of each unique row's display name.
        fmt = "prose"
        hits: list[tuple[int, int]] = []
        for idx, row in enumerate(source_rows):
            _rid, display, aliases = extract_row_identity(row)
            pos = -1
            if display and len(display) >= 2:
                pos = answer.find(display)
            if pos < 0:
                for alias in aliases:
                    if not alias.isdigit() and len(alias) >= 3:
                        pos = answer.find(alias)
                        if pos >= 0:
                            break
            if pos >= 0:
                hits.append((pos, idx))
        hits.sort(key=lambda item: item[0])
        matched = [idx for _pos, idx in hits]

    in_order = len(matched) < 2 or all(matched[k] < matched[k + 1] for k in range(len(matched) - 1))
    prefix_ok = True
    if prefix_limit is not None and matched:
        expected_k = min(prefix_limit, len(source_rows))
        expected_prefix = list(range(expected_k))
        if matched != expected_prefix:
            prefix_ok = False
    return {
        "matched_indices": matched,
        "in_order": in_order,
        "prefix_ok": prefix_ok,
        "format": fmt,
    }


def _reformat_row_as_line(row: dict, position: int, *, fmt: str, col_count: int = 0) -> str:
    record_id, display, aliases = extract_row_identity(row)
    extra = next((a for a in aliases if a != record_id and a != display), "")
    id_part = f"（ID={record_id}）" if record_id and record_id != display else ""
    summary = f"{display}{id_part}" + (f" / {extra}" if extra else "")
    if fmt == "table":
        if col_count <= 2:
            return f"| {position} | {summary} |"
        cells = [str(position), display]
        if col_count >= 3:
            cells.append(record_id or extra or "-")
        while len(cells) < col_count:
            cells.append("-")
        return "| " + " | ".join(cells[:col_count]) + " |"
    if fmt == "bullet":
        return f"- {summary}"
    return f"{position}. {summary}"


def reorder_answer_to_default(
    answer: str,
    source_rows: list[dict],
    *,
    prefix_limit: int | None = None,
) -> tuple[str, bool]:
    """Deterministically repair a re-ordered or wrong-prefix list in ``answer`` to default order."""
    if not isinstance(answer, str) or not answer.strip() or not source_rows:
        return answer, False
    lines = answer.splitlines()
    row_tokens = [_identity_tokens_for_row(row, idx) for idx, row in enumerate(source_rows)]
    blocks = _extract_list_blocks(lines)

    best: tuple[str, int, int, list[int], list[tuple[int, str]]] | None = None
    for fmt, start, end, line_idxs in blocks:
        pairs: list[tuple[int, str]] = []
        seen: set[int] = set()
        for li in line_idxs:
            row_idx = _match_line_to_row_indices(lines[li], row_tokens, source_rows)
            if row_idx is not None and row_idx not in seen:
                seen.add(row_idx)
                pairs.append((row_idx, lines[li]))
        if len(pairs) >= 2 and (best is None or len(pairs) > len(best[4])):
            best = (fmt, start, end, line_idxs, pairs)

    if best is None:
        return answer, False
    fmt, start, end, line_idxs, pairs = best
    if len(pairs) != len(line_idxs):
        # Some lines did not cleanly resolve; avoid corrupting unmapped lines.
        return answer, False

    matched_indices = [idx for idx, _ in pairs]
    if prefix_limit is not None:
        expected_k = min(prefix_limit, len(source_rows))
        expected = list(range(expected_k))
        if matched_indices == expected:
            return answer, False
        row_by_idx = {idx: raw_line for idx, raw_line in pairs}
        col_count = len([c for c in lines[start].strip().strip("|").split("|")]) if fmt == "table" else 0
        rebuilt: list[str] = []
        for pos_idx in expected:
            raw_line = row_by_idx.get(pos_idx)
            if raw_line is None:
                rebuilt.append(_reformat_row_as_line(source_rows[pos_idx], pos_idx + 1, fmt=fmt, col_count=col_count))
            else:
                rebuilt.append(raw_line)
        new_block = _renumber_block(rebuilt, fmt=fmt)
    else:
        if all(matched_indices[k] < matched_indices[k + 1] for k in range(len(matched_indices) - 1)):
            return answer, False
        sorted_pairs = sorted(pairs, key=lambda pair: pair[0])
        new_block = _renumber_block([raw_line for _idx, raw_line in sorted_pairs], fmt=fmt)

    updated_lines = [*lines[:start], *new_block, *lines[end:]]
    new_answer = "\n".join(updated_lines)
    return new_answer, new_answer != answer


def _renumber_block(block_lines: list[str], *, fmt: str) -> list[str]:
    if fmt != "numbered":
        return list(block_lines)
    out: list[str] = []
    for pos, raw_line in enumerate(block_lines, start=1):
        m = _NUMBERED_LINE_RE.match(raw_line)
        if m:
            indent, _num, sep, space, rest = m.groups()
            out.append(f"{indent}{pos}{sep}{space}{rest}")
        else:
            out.append(f"{pos}. {raw_line.lstrip('-*• ').strip()}")
    return out


def build_delivered_items_from_rows(
    rows: list[dict],
    *,
    max_items: int = 50,
) -> tuple[DeliveredListItem, ...]:
    """Convert ordered row dicts to 1-based ``DeliveredListItem`` entries."""
    items: list[DeliveredListItem] = []
    for pos, row in enumerate(rows[:max_items], start=1):
        record_id, display, aliases = extract_row_identity(row)
        if not record_id and not display:
            continue
        items.append(
            DeliveredListItem(
                position=pos,
                record_id=record_id,
                display=display or record_id,
                aliases=aliases,
            )
        )
    return tuple(items)


def extract_delivered_list_from_answer(
    answer: str,
    source_rows: list[dict],
    *,
    entity: str,
    source_path: str,
    label: str,
    total_rows: int,
    ordered_by_user: bool,
    prefix_limit: int | None = None,
) -> DeliveredList | None:
    """Build a ``DeliveredList`` reflecting the exact rows and order shown in ``answer``."""
    if not source_rows:
        return None
    check = check_answer_list_order(answer, source_rows, prefix_limit=prefix_limit)
    matched_indices: list[int] = check["matched_indices"]
    if matched_indices:
        chosen_rows = [source_rows[idx] for idx in matched_indices[:50] if 0 <= idx < len(source_rows)]
    elif len(source_rows) <= 50 and any(
        (extract_row_identity(row)[1] and extract_row_identity(row)[1] in answer)
        for row in source_rows
    ):
        chosen_rows = [
            row
            for row in source_rows[:50]
            if extract_row_identity(row)[1] and extract_row_identity(row)[1] in answer
        ]
    else:
        return None
    items = build_delivered_items_from_rows(chosen_rows)
    if not items:
        return None
    return DeliveredList(
        entity=entity,
        source_path=source_path,
        label=label,
        total_rows=max(len(items), total_rows),
        ordered_by_user=ordered_by_user,
        items=items,
    )


_LABEL_DISPLAY_RE = re.compile(
    r"(?:名称|名字|标题|姓名|单号|编号|编码|主题|name|title|subject|no|code)",
    re.IGNORECASE,
)
_LABEL_SKIP_RE = re.compile(
    r"(?:时间|日期|状态|类型|备注|说明|排序|创建|更新|操作|time|date|status|state|remark|desc|sort|creator|updater)",
    re.IGNORECASE,
)
_LABEL_ID_RE = re.compile(r"^(?:id|编号|记录\s*id|record_id)$", re.IGNORECASE)
_LABEL_INDEX_RE = re.compile(r"^(?:序号|行号|#|no\.?)$", re.IGNORECASE)
_KV_HEADER_LEFT_RE = re.compile(r"^(?:字段|属性|项目|key|field)$", re.IGNORECASE)
_KV_HEADER_RIGHT_RE = re.compile(r"^(?:值|内容|value)$", re.IGNORECASE)
_INLINE_ID_RE = re.compile(r"(?:[（(]\s*(?:id|编号)\s*[=:：#]?\s*([A-Za-z0-9_.:@-]+)\s*[）)]|\bID\s*[=:：]\s*([A-Za-z0-9_.:@-]+))", re.IGNORECASE)
_DATE_OR_TIME_VAL_RE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?$")
_SUMMARY_ROW_RE = re.compile(r"^(?:合计|总计|小计|total|sum)\b", re.IGNORECASE)
_KV_LINE_RE = re.compile(r"^\s*[-*•]?\s*([^：:\n]{1,10})\s*[：:]\s*\S")


def _clean_text_cell(raw: object) -> str:
    text = str(raw or "").strip()
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_record_value_pairs(raw: object) -> list[tuple[str, str]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    pairs: list[tuple[str, str]] = []
    if isinstance(raw, dict):
        for k, v in raw.items():
            label = _clean_text_cell(k)
            val = _clean_text_cell(v)
            if label or val:
                pairs.append((label, val))
        return pairs
    if isinstance(raw, (list, tuple)):
        for entry in raw:
            if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                label = _clean_text_cell(entry[0])
                val = _clean_text_cell(entry[1])
                if label or val:
                    pairs.append((label, val))
    return pairs


def _build_item_from_label_pairs(
    position: int,
    record_id: str,
    pairs: list[tuple[str, str]],
) -> DeliveredListItem | None:
    rid = str(record_id or "").strip()[:120]
    display = ""
    if not rid:
        for label, val in pairs:
            if label and _LABEL_ID_RE.match(label) and val and re.fullmatch(r"[A-Za-z0-9_.:@-]{1,60}", val):
                rid = val[:120]
                break
    for label, val in pairs:
        if not val or val in {"-", "--", "—", "(空)"}:
            continue
        if _LABEL_ID_RE.match(label):
            continue
        if label and _LABEL_DISPLAY_RE.search(label) and not _LABEL_SKIP_RE.search(label):
            display = val[:240]
            break
    if not display:
        for label, val in pairs:
            if not val or val in {"-", "--", "—", "(空)"}:
                continue
            if _LABEL_INDEX_RE.match(label) or _LABEL_SKIP_RE.search(label):
                continue
            if _DATE_OR_TIME_VAL_RE.match(val):
                continue
            display = val[:240]
            break
    if not display:
        for _label, val in pairs:
            if val and val not in {"-", "--", "—", "(空)"}:
                display = val[:240]
                break
    if not display and rid:
        display = rid
    if not display and not rid:
        return None
    aliases: list[str] = []
    for label, val in pairs:
        if not val or val == display or val in {"-", "--", "—", "(空)"} or len(val) > 160:
            continue
        if label and (_LABEL_SKIP_RE.search(label) or _LABEL_INDEX_RE.match(label)):
            continue
        if _DATE_OR_TIME_VAL_RE.match(val):
            continue
        aliases.append(val)
    if rid and rid != display and rid not in aliases:
        aliases.append(rid)
    return DeliveredListItem(
        position=position,
        record_id=rid,
        display=display,
        aliases=tuple(dict.fromkeys(aliases))[:8],
    )


def extract_delivered_list_from_observation(
    observation: object,
    *,
    entity: str = "",
    source_path: str = "",
    ordered_by_user: bool = False,
    max_items: int = 50,
) -> DeliveredList | None:
    """Extract an ordered ``DeliveredList`` from native page elements carrying table row bindings."""
    if observation is None:
        return None
    elements = getattr(observation, "elements", ()) or ()
    by_table: dict[str, list[tuple[str, list[tuple[str, str]]]]] = {}
    seen_by_table: dict[str, set[str]] = {}
    for elem in elements:
        attrs = getattr(elem, "attrs", None)
        if not isinstance(attrs, dict):
            continue
        table_name = str(attrs.get("record_table") or "").strip()
        rec_id = str(attrs.get("record_id") or "").strip()
        if not table_name or not rec_id:
            continue
        seen = seen_by_table.setdefault(table_name, set())
        if rec_id in seen:
            continue
        seen.add(rec_id)
        pairs = _parse_record_value_pairs(attrs.get("record_values"))
        if not pairs:
            name = _clean_text_cell(getattr(elem, "name", ""))
            if name:
                pairs = [("name", name)]
        by_table.setdefault(table_name, []).append((rec_id, pairs))

    if not by_table:
        return None
    _best_table, rows = max(by_table.items(), key=lambda kv: len(kv[1]))
    items: list[DeliveredListItem] = []
    for pos, (rec_id, pairs) in enumerate(rows[:max_items], start=1):
        item = _build_item_from_label_pairs(pos, rec_id, pairs)
        if item is not None:
            items.append(item)
    if not items:
        return None

    page_read = getattr(observation, "page_read", None)
    read_path = page_read.get("path") if isinstance(page_read, dict) else ""
    page_route = str(getattr(observation, "page_route", "") or "").strip()
    resolved_path = str(source_path or read_path or page_route or "").strip()[:240]
    stripped_path = resolved_path.strip("/")
    resolved_entity = (entity or (stripped_path.rsplit("/", 1)[0] if "/" in stripped_path else "")).strip()[:120]
    title = _clean_text_cell(getattr(observation, "title", ""))
    label = (title or resolved_path or "页面列表")[:200]
    raw_total = page_read.get("total") if isinstance(page_read, dict) else None
    total_rows = raw_total if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total >= len(items) else len(items)
    return DeliveredList(
        entity=resolved_entity,
        source_path=resolved_path,
        label=label,
        total_rows=total_rows,
        ordered_by_user=ordered_by_user,
        items=tuple(items),
    )


def _split_md_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [_clean_text_cell(cell) for cell in stripped.split("|")]


def _looks_like_header_row(cells: list[str]) -> bool:
    if len(cells) < 2:
        return False
    header_hits = 0
    for cell in cells:
        if not cell or len(cell) > 16:
            return False
        if re.search(r"\d{3,}", cell):
            return False
        if _LABEL_DISPLAY_RE.search(cell) or _LABEL_SKIP_RE.search(cell) or _LABEL_ID_RE.match(cell) or _LABEL_INDEX_RE.match(cell) or re.search(r"金额|数量|价格|费用|部门|员工|客户|供应商|人|日期|时间", cell):
            header_hits += 1
    return header_hits >= max(2, (len(cells) + 1) // 2)


def _items_from_tabular_rows(headers: list[str], data_rows: list[list[str]], *, max_items: int) -> list[DeliveredListItem]:
    if len(headers) == 2 and _KV_HEADER_LEFT_RE.match(headers[0]) and _KV_HEADER_RIGHT_RE.match(headers[1]):
        return []
    items: list[DeliveredListItem] = []
    for cells in data_rows[:max_items]:
        if not cells or all(not c for c in cells):
            continue
        if _SUMMARY_ROW_RE.match(cells[0]):
            continue
        pairs: list[tuple[str, str]] = []
        for idx, val in enumerate(cells):
            lbl = headers[idx] if idx < len(headers) else ""
            pairs.append((lbl, val))
        item = _build_item_from_label_pairs(len(items) + 1, "", pairs)
        if item is not None:
            items.append(item)
    return items


def _extract_items_from_text_blocks(answer: str, *, max_items: int) -> list[DeliveredListItem]:
    lines = answer.splitlines()
    blocks = _extract_list_blocks(lines)

    best_items: list[DeliveredListItem] = []

    # 1. Markdown tables
    for fmt, start, _end, line_idxs in blocks:
        if fmt != "table":
            continue
        header_idx = start - 2
        headers = _split_md_row(lines[header_idx]) if header_idx >= 0 else []
        data_rows = [_split_md_row(lines[li]) for li in line_idxs]
        items = _items_from_tabular_rows(headers, data_rows, max_items=max_items)
        if len(items) > len(best_items):
            best_items = items

    # 2. Tab-separated (\t) data blocks (with optional inline header row or stacked header above)
    i, n = 0, len(lines)
    while i < n:
        if "\t" not in lines[i]:
            i += 1
            continue
        j = i
        tsv_rows: list[list[str]] = []
        while j < n and "\t" in lines[j] and lines[j].strip():
            cells = [_clean_text_cell(c) for c in lines[j].split("\t")]
            if len(cells) >= 2:
                tsv_rows.append(cells)
            j += 1
        if len(tsv_rows) >= 2:
            col_len = len(tsv_rows[0])
            consistent = [row for row in tsv_rows if len(row) == col_len]
            if len(consistent) >= 2:
                headers: list[str] = []
                data_rows = consistent
                if _looks_like_header_row(consistent[0]) and len(consistent) >= 3:
                    headers = consistent[0]
                    data_rows = consistent[1:]
                else:
                    # Check stacked single-cell header block separated by literal "\t" lines right above
                    raw_above = [c.strip() for c in lines[max(0, i - col_len * 3) : i] if c.strip() and c.strip() != "\t"]
                    if len(raw_above) >= col_len:
                        tail_headers = [_clean_text_cell(c) for c in raw_above[-col_len:]]
                        if _looks_like_header_row(tail_headers):
                            headers = tail_headers
                items = _items_from_tabular_rows(headers, data_rows, max_items=max_items)
                if len(items) > len(best_items):
                    best_items = items
        i = j + 1

    # 3. Numbered / bulleted lists (rejecting single-record key-value detail summaries)
    for fmt, _start, _end, line_idxs in blocks:
        if fmt not in {"numbered", "bullet"}:
            continue
        raw_texts = [lines[li] for li in line_idxs]
        kv_hits = [m.group(1).strip() for txt in raw_texts if (m := _KV_LINE_RE.match(txt))]
        if fmt == "bullet" and len(kv_hits) >= max(2, (len(raw_texts) + 1) // 2) and len(set(kv_hits)) == len(kv_hits):
            continue
        items = []
        for raw_line in raw_texts[:max_items]:
            body = re.sub(r"^\s*\d+\s*[.、)）]\s*", "", raw_line.strip())
            body = re.sub(r"^\s*[-*•]\s+", "", body)
            body = _clean_text_cell(body)
            if not body:
                continue
            rid = ""
            m_id = _INLINE_ID_RE.search(body)
            if m_id:
                rid = (m_id.group(1) or m_id.group(2) or "").strip()[:120]
            clean_body = _INLINE_ID_RE.sub("", body).strip(" ，,;；:：")
            segs = [s.strip() for s in re.split(r"\s+(?:/|\||—)\s+", clean_body) if s.strip()]
            if not segs:
                segs = [re.split(r"[（(：:]", clean_body, maxsplit=1)[0].strip() or clean_body]
            display = segs[0][:240]
            if not display and not rid:
                continue
            aliases = [s[:160] for s in segs[1:] if s and s != display and not _DATE_OR_TIME_VAL_RE.match(s)]
            if rid and rid != display and rid not in aliases:
                aliases.append(rid)
            items.append(
                DeliveredListItem(
                    position=len(items) + 1,
                    record_id=rid,
                    display=display or rid,
                    aliases=tuple(dict.fromkeys(aliases))[:8],
                )
            )
        if len(items) > len(best_items):
            best_items = items

    # 4. Contiguous slash-separated row lines ("标题 / 属性 / 申请人 / 时间 / 状态")
    i = 0
    while i < n:
        line = lines[i].strip()
        if line.count(" / ") >= 2 and not line.endswith(("。", "？", "！")):
            j = i
            slash_lines: list[str] = []
            while j < n:
                cur = lines[j].strip()
                if cur.count(" / ") >= 2 and not cur.endswith(("。", "？", "！")):
                    slash_lines.append(cur)
                    j += 1
                else:
                    break
            if len(slash_lines) >= 2:
                items = []
                for row_line in slash_lines[:max_items]:
                    rid = ""
                    m_id = _INLINE_ID_RE.search(row_line)
                    if m_id:
                        rid = (m_id.group(1) or m_id.group(2) or "").strip()[:120]
                    segs = [_clean_text_cell(s) for s in row_line.split(" / ") if _clean_text_cell(s)]
                    if not segs:
                        continue
                    display = segs[0][:240]
                    aliases = [s[:160] for s in segs[1:] if s and s != display and not _DATE_OR_TIME_VAL_RE.match(s)]
                    if rid and rid != display and rid not in aliases:
                        aliases.append(rid)
                    items.append(
                        DeliveredListItem(
                            position=len(items) + 1,
                            record_id=rid,
                            display=display or rid,
                            aliases=tuple(dict.fromkeys(aliases))[:8],
                        )
                    )
                if len(items) > len(best_items):
                    best_items = items
            i = j + 1
            continue
        i += 1

    return best_items if len(best_items) >= 2 else []


def extract_delivered_list_from_text(
    answer: str,
    *,
    entity: str = "",
    source_path: str = "",
    label: str = "",
    total_rows: int = 0,
    ordered_by_user: bool = False,
    max_items: int = 50,
) -> DeliveredList | None:
    """Extract a ``DeliveredList`` directly from structured rows rendered in answer prose."""
    if not isinstance(answer, str) or not answer.strip():
        return None
    items = _extract_items_from_text_blocks(answer, max_items=max_items)
    if len(items) < 2:
        return None
    return DeliveredList(
        entity=entity,
        source_path=source_path,
        label=label or source_path or "文本列表",
        total_rows=max(len(items), total_rows),
        ordered_by_user=ordered_by_user,
        items=tuple(items),
    )


def _sanitize_untrusted_hint_value(
    value: object,
    *,
    handoffs: SessionHandoffPolicy = BASELINE_SESSION_HANDOFFS,
    limit: int = 200,
) -> str:
    """Collapse whitespace/newlines, redact credentials/handoffs, and defuse data fence markers."""
    text = " ".join(str(value or "").split())
    if not text:
        return ""
    text = redact_sensitive_assignments(handoffs.redact(text))
    text = text.replace(_BEGIN_UNTRUSTED, "[fence]").replace(_END_UNTRUSTED, "[fence]")
    return text[:limit].strip()


def format_delivered_list_ordinal_hint(
    prompt: object,
    raw_delivered_list: dict | None,
    *,
    max_preview: int = 8,
    handoffs: SessionHandoffPolicy = BASELINE_SESSION_HANDOFFS,
) -> tuple[str, dict | None]:
    """Build a concise, fenced, redacted session-level ordinal anchor hint from the latest delivered list.

    Returns ``(hint_text, audit_meta)`` when ``prompt`` contains an ordinal reference that resolves
    cleanly against ``raw_delivered_list``; otherwise ``("", None)``.
    """
    if not isinstance(raw_delivered_list, dict):
        return "", None
    ref = parse_ordinal_reference(prompt)
    if ref is None:
        return "", None
    try:
        delivered = DeliveredList.from_dict(raw_delivered_list)
    except ValueError:
        return "", None
    resolution = resolve_ordinal_binding(ref, delivered)
    if resolution.status != "bound" or resolution.item is None or resolution.resolved_position is None:
        return "", None

    def _clean(val: object, *, limit: int = 200) -> str:
        return _sanitize_untrusted_hint_value(val, handoffs=handoffs, limit=limit)

    def _fmt_item(it: DeliveredListItem) -> str:
        disp = _clean(it.display, limit=180)
        rid = _clean(it.record_id, limit=120)
        name = disp or rid
        extras: list[str] = []
        if rid and rid != name:
            extras.append(f"ID={rid}")
        for al in it.aliases:
            al_s = _clean(al, limit=120)
            if al_s and al_s != name and al_s != rid and al_s not in extras:
                extras.append(al_s)
            if len(extras) >= 3:
                break
        return f"{name} ({', '.join(extras)})" if extras else name

    pos = resolution.resolved_position
    bound = resolution.item
    preview_items: list[str] = []
    shown_positions: set[int] = set()
    for it in delivered.items[: max(1, max_preview)]:
        preview_items.append(f"{it.position}) {_fmt_item(it)}")
        shown_positions.add(it.position)
    if pos not in shown_positions:
        preview_items.append(f"...; {pos}) {_fmt_item(bound)}")
    safe_source = _clean(delivered.source_path, limit=200)
    safe_phrase = _clean(ref.raw_phrase, limit=60)
    safe_record_id = _clean(bound.record_id, limit=120)
    safe_display = _clean(bound.display, limit=180)
    data_lines = []
    if safe_source:
        data_lines.append(f"来源: {safe_source}")
    data_lines.append(f"上轮交付顺序（共 {len(delivered.items)} 行）: {'; '.join(preview_items)}")
    data_lines.append(f"第 {pos} 行锚定记录: {_fmt_item(bound)}")
    data_block = redact_sensitive_assignments(handoffs.redact("\n".join(data_lines)))
    hint = (
        f"[上一轮交付列表序号锚点] 本轮「{safe_phrase}」对应上轮交付列表第 {pos} 行（共 {len(delivered.items)} 行）。\n"
        f"{_BEGIN_UNTRUSTED}\n"
        f"{data_block}\n"
        f"{_END_UNTRUSTED}\n"
        f"查询详情、关联数据或办理操作时，请直接核对第 {pos} 行锚定记录，不要因重新排序而切到其他行。"
    )
    meta = {
        "phrase": safe_phrase,
        "position": pos,
        "record_id": safe_record_id,
        "display": safe_display,
        "list_size": len(delivered.items),
        "source_path": safe_source,
    }
    return hint, meta


_COLLECTIVE_ANAPHORA_RE = re.compile(
    r"(?:这些|上述|以上|刚才那批|刚才这些|上面这些|上轮这些|这批|那批|这几个|这几条|这几家|这几位|这几笔|这几单|它们)"
)


def format_delivered_list_collective_hint(
    prompt: object,
    raw_delivered_list: dict | None,
    *,
    handoffs: SessionHandoffPolicy = BASELINE_SESSION_HANDOFFS,
) -> tuple[str, dict | None]:
    """Build a concise read-only reference of the prior delivered set when follow-up uses collective anaphora.

    Never rewrites SQL or binds single-record writes; stays out of `turn.tool_texts`.
    """
    if not isinstance(prompt, str) or not isinstance(raw_delivered_list, dict):
        return "", None
    match = _COLLECTIVE_ANAPHORA_RE.search(prompt)
    if match is None:
        return "", None
    if parse_ordinal_reference(prompt) is not None:
        return "", None
    try:
        delivered = DeliveredList.from_dict(raw_delivered_list)
    except ValueError:
        return "", None
    if len(delivered.items) < 2:
        return "", None
    record_ids = [
        _sanitize_untrusted_hint_value(it.record_id, handoffs=handoffs, limit=80)
        for it in delivered.items
        if str(it.record_id or "").strip()
    ]
    if len(record_ids) < 2:
        return "", None
    safe_source = _sanitize_untrusted_hint_value(delivered.source_path, handoffs=handoffs, limit=200)
    safe_entity = _sanitize_untrusted_hint_value(delivered.entity, handoffs=handoffs, limit=120)
    safe_phrase = _sanitize_untrusted_hint_value(match.group(0), handoffs=handoffs, limit=40)
    data_lines: list[str] = []
    if safe_entity:
        data_lines.append(f"实体: {safe_entity}")
    if safe_source:
        data_lines.append(f"来源: {safe_source}")
    data_lines.append(f"上轮交付记录数: {len(delivered.items)}（total_rows={delivered.total_rows}）")
    ids_preview = ", ".join(record_ids[:50]) + (f"…（仅展示前 50 / {len(record_ids)} 条）" if len(record_ids) > 50 else "")
    data_lines.append(f"记录 ID 集合（共 {len(record_ids)} 条）: {ids_preview}")
    data_block = redact_sensitive_assignments(handoffs.redact("\n".join(data_lines)))
    hint = (
        f"[上轮已交付集合参考] 本轮出现集体指代「{safe_phrase}」，供核对范围使用（本参考不替代实时读取，不自动改写 SQL）。\n"
        f"{_BEGIN_UNTRUSTED}\n"
        f"{data_block}\n"
        f"{_END_UNTRUSTED}\n"
        "若本轮仅针对上轮交付的这批记录做进一步汇总或明细统计，请严格按上述记录集合（或与上轮完全一致的筛选条件）核对，避免无意扩大范围。"
    )
    meta = {
        "phrase": safe_phrase,
        "entity": safe_entity,
        "source_path": safe_source,
        "list_size": len(delivered.items),
        "id_count": len(record_ids),
    }
    return hint, meta


__all__ = [
    "DeliveredList",
    "DeliveredListItem",
    "OrdinalReference",
    "OrdinalResolution",
    "SORT_QUERY_PARAM_KEYS",
    "build_delivered_items_from_rows",
    "check_answer_list_order",
    "enforce_sql_default_order",
    "extract_delivered_list_from_answer",
    "extract_delivered_list_from_observation",
    "extract_delivered_list_from_text",
    "extract_prefix_limit",
    "extract_row_identity",
    "format_delivered_list_collective_hint",
    "format_delivered_list_ordinal_hint",
    "has_explicit_sort_request",
    "is_sort_query_param",
    "parse_cn_or_int",
    "parse_ordinal_reference",
    "primary_from_table_alias",
    "reorder_answer_to_default",
    "resolve_ordinal_binding",
    "sql_has_multi_source",
    "strip_unrequested_sort_params",
    "target_matches_bound",
    "value_matches_other_row",
]
