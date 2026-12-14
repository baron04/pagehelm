"""Application knowledge and bounded page procedures for YudaoTurnExecutor."""
from __future__ import annotations

import calendar
from collections.abc import MutableMapping
from dataclasses import replace
from datetime import date, timedelta
import json
import re
from types import SimpleNamespace
from urllib.parse import urlsplit

from web_operation_agent.execution.checks import record_check_fired
from web_operation_agent.execution.list_order import (
    strip_unrequested_sort_params,
    value_matches_other_row,
)
from web_operation_agent.execution.draft_handoff import (
    add_draft_lines,
    field_identity,
    handoff_draft,
    opening_changes_refusal,
    unrestorable_form,
    value_matches,
)
from web_operation_agent.execution.model_loop_contracts import AnswerTarget, LoopToolResult
from web_operation_agent.execution.read_summary import SummaryRefused
from web_operation_agent.execution.value_source import note_candidates, note_receipt
from web_operation_agent.goal.data import DataRefused
from web_operation_agent.privacy import redact_sensitive_assignments
from web_operation_agent.schemas.browser import MAX_SCROLL_PAGES

from ..reads import bound_data_reads
from web_operation_agent.execution.turn_tables import fence_untrusted_data as fenced, redact_api_content as redacted
from web_operation_agent.execution.turn_tables import TurnReadError, date_range
from ..writes.live_forms import SUBMIT_WORDS, observed_radio_choices, plain
from ..writes.write_inputs import session_today_dt
from ..writes.write_intent import WriteIntent
from .actor_knowledge import ActorKnowledge, QueryParametersError
from .page_prompts import (
    SlimTurnContext,
    _DEPTH,
    _FORM_BATCH_FIELDS,
    _LOOK_MS,
    _PAGING,
    _PENDING_MS,
    _STILL_LOOKS,
    _TABLE_TOOLS,
    _business_handoff_ready,
    _control_kind,
    _control_name,
    _commits,
    _date_pair,
    _date_range_receipt_values,
    _list_scroll_region,
    _native_input_text,
    _page_lines,
    _record_handoff_control,
    _scroll_anchor,
    _shown,
    _unavailable_already_matches,
)

_SCOPE = re.compile(r"(?:form|form_instance|dialog|dialog_labelledby|dialog_describedby|dialog_instance):")
from .procedures_data import (
    YudaoDataProceduresMixin,
    _draft_only_request,
    _found_candidate_pairs,
    _new_form_draft_request,
)


def _form_baseline_key(element) -> tuple[str, str] | None:
    """Return the `(form_scope, form_lifetime_or_instance)` baseline key for a form element."""
    if element is None:
        return None
    attrs = getattr(element, "attrs", None) or {}
    scope = attrs.get("form_scope")
    instance = attrs.get("form_lifetime") or attrs.get("form_instance")
    return (str(scope), str(instance)) if scope and instance else None


def _is_noop_update_form(policy_turn: dict | None, element) -> bool:
    """Return True when `element` belongs to an `update` form with zero actual changes yet."""
    if not isinstance(policy_turn, dict):
        return False
    key = _form_baseline_key(element)
    if key is None:
        return False
    loaded = (policy_turn.get("form_baselines") or {}).get(key)
    if getattr(loaded, "mode", None) != "update":
        return False
    return key not in (policy_turn.get("form_changed_keys") or ())


def _scope_control_snapshot(obs, scope: str) -> tuple[tuple[str, ...], ...]:
    """Return a normalized snapshot of non-button controls in `scope` to detect click mutations."""
    items: list[tuple[str, ...]] = []
    for e in getattr(obs, "elements", ()) or ():
        attrs = getattr(e, "attrs", None) or {}
        if attrs.get("form_scope") != scope or e.role == "button":
            continue
        items.append((
            str(e.role or ""),
            str(attrs.get("field") or ""),
            str(attrs.get("field_label") or ""),
            str(attrs.get("title") or ""),
            str(attrs.get("value") or ""),
            str(attrs.get("selected_option") or ""),
            str(attrs.get("selected_options") or ""),
            str(attrs.get("aria-checked") or ""),
        ))
    items.sort()
    return tuple(items)




def _note_sql_receipt_values(policy_turn, data: dict) -> None:
    noted = 0
    for row in (data.get("rows") or ())[:20]:
        cells = (
            list(row.values())[:12] if isinstance(row, dict)
            else list(row)[:12] if isinstance(row, (list, tuple))
            else ()
        )
        for val in cells:
            if val is None or isinstance(val, (bool, dict, list)):
                continue
            if isinstance(val, (int, float)):
                text_val = f"{val:g}" if isinstance(val, float) and val.is_integer() else str(val)
            elif isinstance(val, str) and re.fullmatch(
                r"-?\d+(?:\.\d+)?|\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?",
                val.strip(),
            ):
                text_val = val.strip()
            else:
                continue
            note_receipt(policy_turn, "", text_val)
            noted += 1
            if noted >= 40:
                return


def _business_scope(scope) -> bool:
    """A form or dialog scope as the Runtime names it, whichever way the dialog is labelled."""
    return isinstance(scope, str) and _SCOPE.match(scope) is not None




_DATE_LABEL_RE = re.compile(r"(?:时间|日期|期限|周期|年月|截止|到期)")
_START_DATE_LABEL_RE = re.compile(r"(?:开始|起始|生效|计划开始)(?:时间|日期)$")
_END_DATE_LABEL_RE = re.compile(r"(?:结束|终止|截止|到期|计划结束)(?:时间|日期)$")
_TIME_RANGE_REQUEST_RE = re.compile(
    r"(?:(?:时间|日期|周期|期间|期限)\s*(?:从.{1,16}[到至~～—]|起止|为?.{1,12}[~～—])|"
    r"起止(?:时间|日期)|"
    r"从\s*(?:下周|本周|这周|上周|今天|今日|明天|明日|后天|昨天|周[一二三四五六日天]|星期[一二三四五六日天]|礼拜[一二三四五六日天]|\d{4}[-/年]\d{1,2}|\d{1,2}[月日号/-]).{0,14}[到至~～—])"
)
_WEEKDAY_CN = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7}
_SINGLE_DATE_EXPR_PAT = (
    r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}[日号]?"
    r"|\d{1,2}月\d{1,2}[日号]"
    r"|[本这上下]个?(?:周|星期|礼拜)[一二三四五六日天]"
    r"|(?:周|星期|礼拜)[一二三四五六日天]"
    r"|[本这上下]个?月(?:初|底|末|\d{1,2}[日号])"
    r"|今天|今日|明天|明日|次日|大后天|后天|昨天|昨日|前天"
    r"|\d{1,3}天[后前]"
    r"|\d{1,2}周[后前]"
)
_SINGLE_DATE_EXPR_RE = re.compile(_SINGLE_DATE_EXPR_PAT)
_DATE_RANGE_PAIR_RE = re.compile(
    rf"(?:从\s*(?P<s1>{_SINGLE_DATE_EXPR_PAT})\s*(?:到|至|~|～|—)\s*(?P<e1>{_SINGLE_DATE_EXPR_PAT})"
    rf"|(?P<s2>{_SINGLE_DATE_EXPR_PAT})\s*(?:~|～|—|至)\s*(?P<e2>{_SINGLE_DATE_EXPR_PAT}))"
)


def _anchor_date_for_draft(today: str = "") -> date:
    raw = str(today or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    return session_today_dt().date()


def _resolve_single_date_expr(expr: str, anchor: date) -> str | None:
    tok = str(expr or "").strip()
    if not tok:
        return None
    if tok in {"今天", "今日"}:
        return anchor.isoformat()
    if tok in {"明天", "明日", "次日"}:
        return (anchor + timedelta(days=1)).isoformat()
    if tok == "后天":
        return (anchor + timedelta(days=2)).isoformat()
    if tok == "大后天":
        return (anchor + timedelta(days=3)).isoformat()
    if tok in {"昨天", "昨日"}:
        return (anchor - timedelta(days=1)).isoformat()
    if tok == "前天":
        return (anchor - timedelta(days=2)).isoformat()
    if m := re.fullmatch(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})[日号]?", tok):
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return None
    if m := re.fullmatch(r"(\d{1,2})月(\d{1,2})[日号]", tok):
        try:
            return date(anchor.year, int(m.group(1)), int(m.group(2))).isoformat()
        except ValueError:
            return None
    if m := re.fullmatch(r"([本这上下])个?(?:周|星期|礼拜)([一二三四五六日天])", tok):
        week_off = {"上": -1, "本": 0, "这": 0, "下": 1}[m.group(1)]
        wd = _WEEKDAY_CN[m.group(2)]
        this_monday = anchor - timedelta(days=anchor.weekday())
        return (this_monday + timedelta(weeks=week_off, days=wd - 1)).isoformat()
    if m := re.fullmatch(r"(?:周|星期|礼拜)([一二三四五六日天])", tok):
        wd = _WEEKDAY_CN[m.group(1)]
        delta = (wd - 1 - anchor.weekday()) % 7
        return (anchor + timedelta(days=delta)).isoformat()
    if m := re.fullmatch(r"([本这上下])个?月(初|底|末|(\d{1,2})[日号])", tok):
        mo_off = {"上": -1, "本": 0, "这": 0, "下": 1}[m.group(1)]
        total_mo = anchor.year * 12 + (anchor.month - 1) + mo_off
        y, mo = divmod(total_mo, 12)
        mo += 1
        last_day = calendar.monthrange(y, mo)[1]
        tail = m.group(2)
        day = 1 if tail == "初" else (last_day if tail in {"底", "末"} else int(m.group(3)))
        if 1 <= day <= last_day:
            return date(y, mo, day).isoformat()
        return None
    if m := re.fullmatch(r"(\d{1,3})天([后前])", tok):
        days = int(m.group(1))
        return (anchor + timedelta(days=days if m.group(2) == "后" else -days)).isoformat()
    if m := re.fullmatch(r"(\d{1,2})周([后前])", tok):
        weeks = int(m.group(1))
        return (anchor + timedelta(weeks=weeks if m.group(2) == "后" else -weeks)).isoformat()
    return None


def _extract_resolved_dates(compact_text: str, anchor: date) -> tuple[list[tuple[str, str]], list[str]]:
    ranges: list[tuple[str, str]] = []
    used_spans: list[tuple[int, int]] = []
    for m in _DATE_RANGE_PAIR_RE.finditer(compact_text):
        s_raw = m.group("s1") or m.group("s2")
        e_raw = m.group("e1") or m.group("e2")
        s_iso = _resolve_single_date_expr(s_raw, anchor)
        e_iso = _resolve_single_date_expr(e_raw, anchor)
        if s_iso and e_iso and s_iso <= e_iso:
            ranges.append((s_iso, e_iso))
            used_spans.append((m.start(), m.end()))
    singles: list[str] = []
    for m in _SINGLE_DATE_EXPR_RE.finditer(compact_text):
        if any(a <= m.start() and m.end() <= b for a, b in used_spans):
            continue
        iso = _resolve_single_date_expr(m.group(0), anchor)
        if iso:
            singles.append(iso)
    return ranges, singles


def _extract_iso_date_prefix(value: str) -> str:
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:$|T|\s)", (value or "").strip())
    return m.group(1) if m else ""


def _draft_field_named(label: str, text: str, *, labels=()) -> bool:
    def base(value):
        return re.sub(r"\s*[（(]\s*(?:%|％|元|万元|千元|KG|kg|吨|千克|公斤|件|个)\s*[）)]$", "", value)

    plain_label = base(label)
    if plain_label != label and not any(other != label and base(other) == plain_label for other in labels):
        label = plain_label
    aliases = {
        "手机号码": ("手机号码", "手机号", "手机"),
        "联系电话": ("联系电话", "固定电话", "电话"),
        "下次联系时间": ("下次联系时间", "下次联系日期"),
    }
    if any(word in text for word in aliases.get(label, (label,))):
        return True
    if _START_DATE_LABEL_RE.search(label) and re.search(r"(?:开始|起始|生效)(?:时间|日期|于|从)", text):
        return True
    if _END_DATE_LABEL_RE.search(label) and re.search(r"(?:结束|终止|截止|到期)(?:时间|日期|于|至|到)", text):
        return True
    return False


def _iso_date_matches_request(date_str: str, compact_request: str) -> bool:
    date_m = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:$|T|\s)", date_str.strip())
    if not date_m:
        return False
    y, mo, d = int(date_m.group(1)), int(date_m.group(2)), int(date_m.group(3))
    variants = (
        f"{y}-{mo:02d}-{d:02d}",
        f"{y}年{mo}月{d}日",
        f"{y}年{mo:02d}月{d:02d}日",
        f"{mo}月{d}日",
        f"{mo:02d}月{d:02d}日",
        f"{y}/{mo}/{d}",
        f"{y}/{mo:02d}/{d:02d}",
    )
    return any(v in compact_request for v in variants)


def _value_mentioned_in_request(
    value: str,
    compact_request: str,
    *,
    label: str = "",
    named_labels: set[str] | frozenset[str] = frozenset(),
    today: str = "",
    resolved_ranges: list[tuple[str, str]] | None = None,
    resolved_singles: list[str] | None = None,
    range_slots: list[list[str | None]] | None = None,
) -> bool:
    """Match an entered field value against the user's request, including deterministic relative dates."""
    compact_val = re.sub(r"\s+", "", value or "")
    if not compact_val:
        return False
    if compact_val in compact_request:
        return True
    raw = (value or "").strip()
    parts = [part.strip() for part in re.split(r"\s*(?:~|～|至|到)\s*", raw)]
    iso_single = _extract_iso_date_prefix(raw)
    iso_pair = (
        (_extract_iso_date_prefix(parts[0]), _extract_iso_date_prefix(parts[1]))
        if len(parts) == 2
        else ("", "")
    )
    is_iso_range = bool(iso_pair[0] and iso_pair[1])
    if iso_single and _iso_date_matches_request(raw, compact_request):
        return True
    if is_iso_range and all(_iso_date_matches_request(p, compact_request) for p in parts):
        return True
    if not (iso_single or is_iso_range):
        return False
    if label and not _DATE_LABEL_RE.search(label):
        return False
    other_date_named = any(
        other != label and _DATE_LABEL_RE.search(other)
        for other in named_labels
    )
    if resolved_ranges is None or resolved_singles is None:
        anchor = _anchor_date_for_draft(today)
        resolved_ranges, resolved_singles = _extract_resolved_dates(compact_request, anchor)
    if range_slots is None:
        range_slots = [[s, e] for s, e in resolved_ranges]
    if is_iso_range:
        for slot in range_slots:
            if slot[0] == iso_pair[0] and slot[1] == iso_pair[1]:
                slot[0], slot[1] = None, None
                return True
        return False
    if _START_DATE_LABEL_RE.search(label or "") and _TIME_RANGE_REQUEST_RE.search(compact_request):
        for slot in range_slots:
            if slot[0] == iso_single:
                slot[0] = None
                return True
    if _END_DATE_LABEL_RE.search(label or "") and _TIME_RANGE_REQUEST_RE.search(compact_request):
        for slot in range_slots:
            if slot[1] == iso_single:
                slot[1] = None
                return True
    if not other_date_named and iso_single in resolved_singles:
        resolved_singles.remove(iso_single)
        return True
    return False


def _unrequested_draft_fields(
    fields: list[dict],
    current: str,
    earlier: tuple[str, ...] | list[str],
    *,
    other_labels: list[str] | tuple[str, ...] = (),
    today: str = "",
) -> list[str]:
    """Reject extra draft fields before any page action, using only the person's words."""
    current = re.sub(r"\s+", "", current)
    history = re.sub(r"\s+", "", " ".join(earlier))
    anchor = _anchor_date_for_draft(today)
    cur_ranges, cur_singles = _extract_resolved_dates(current, anchor)
    cur_range_slots: list[list[str | None]] = [[s, e] for s, e in cur_ranges]
    hist_ranges, hist_singles = _extract_resolved_dates(history, anchor) if history else ([], [])
    hist_range_slots: list[list[str | None]] = [[s, e] for s, e in hist_ranges]
    items = [(str(item.get("label", "")).strip().rstrip(":：").strip(), str(item.get("value", ""))) for item in fields]
    labels = {label for label, _ in items if label and label not in _PAGING} | {label for label in other_labels if label}
    named_now = {label for label in labels if _draft_field_named(label, current, labels=labels)}
    named_history = {label for label in labels if _draft_field_named(label, history, labels=labels)} if history else set()
    # Consume any single date already accounted for by an explicitly named date field.
    for label, value in items:
        if label in named_now and _DATE_LABEL_RE.search(label):
            iso = _extract_iso_date_prefix(value)
            if iso and iso in cur_singles:
                cur_singles.remove(iso)
        elif label in named_history and _DATE_LABEL_RE.search(label):
            iso = _extract_iso_date_prefix(value)
            if iso and iso in hist_singles:
                hist_singles.remove(iso)
    rejected: list[str] = []
    for label, value in items:
        if label not in labels or label in named_now:
            continue
        if _value_mentioned_in_request(
            value, current, label=label, named_labels=named_now, today=today,
            resolved_ranges=cur_ranges, resolved_singles=cur_singles, range_slots=cur_range_slots,
        ):
            continue
        if not named_now and (
            label in named_history
            or _value_mentioned_in_request(
                value, history, label=label, named_labels=named_history, today=today,
                resolved_ranges=hist_ranges, resolved_singles=hist_singles, range_slots=hist_range_slots,
            )
        ):
            continue
        rejected.append(label)
    return rejected




def _is_settled_action_receipt(action: str, receipt, *, expected_path: str = "", latest_obs=None) -> bool:
    if action not in {"click", "select", "goto"} or receipt is None or not getattr(receipt, "ok", False):
        return False
    receipt_obs = getattr(receipt, "observation", None)
    obs = (
        latest_obs
        if latest_obs is not None and (receipt_obs is None or getattr(latest_obs, "epoch", 0) >= getattr(receipt_obs, "epoch", 0))
        else receipt_obs
    )
    summary = getattr(receipt, "observation_summary", None)
    if obs is None or getattr(obs, "render_state", "") != "ready" or not isinstance(summary, dict) or not summary:
        return False
    if expected_path:
        return urlsplit(obs.url).path == expected_path and getattr(obs, "page_route", "") == expected_path
    return True


def _fresh_receipt_summary(receipt, latest_obs=None) -> dict | None:
    """Return `receipt.observation_summary` only when it matches `latest_obs` (not a stale pending snapshot)."""
    summary = getattr(receipt, "observation_summary", None)
    if not isinstance(summary, dict) or not summary:
        return None
    receipt_obs = getattr(receipt, "observation", None)
    if (
        latest_obs is not None
        and receipt_obs is not None
        and getattr(latest_obs, "epoch", 0) > getattr(receipt_obs, "epoch", 0)
    ):
        return None
    return summary


def _format_observation_summary(summary: dict | None, handoffs=None) -> str:
    if not isinstance(summary, dict) or not summary:
        return ""
    parts: list[str] = []
    if summary.get("url_changed"):
        parts.append("页面已跳转")
    if summary.get("active_view"):
        parts.append(f"当前视图={summary['active_view']}")
    if summary.get("dialog_title"):
        parts.append(f"弹窗={summary['dialog_title']}")
    if isinstance(summary.get("row_count"), int):
        parts.append(f"可见行数={summary['row_count']}")
    msgs = summary.get("new_messages")
    if isinstance(msgs, (list, tuple)) and msgs:
        parts.append("提示=" + " | ".join(str(m) for m in msgs[:2]))
    if not parts:
        return ""
    line = "页面变化摘要：" + "；".join(parts)
    if handoffs is not None:
        line = redacted(line, handoffs)
    return redact_sensitive_assignments(line)[:400]


def _is_restricted_control(element) -> str:
    if element is None:
        return ""
    attrs = getattr(element, "attrs", {}) or {}
    for key in ("restricted", "form_input_kind", "input_type", "type"):
        val = str(attrs.get(key) or "").strip().lower()
        if val in {"password", "file"}:
            return val
    if attrs.get("restricted") in {True, "true"}:
        return "restricted"
    return ""


def _collect_restricted_controls(observation, scope: str = "") -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    seen_refs: set[str] = set()
    for e in getattr(observation, "elements", ()) or ():
        attrs = getattr(e, "attrs", {}) or {}
        if scope and attrs.get("form_scope") != scope:
            continue
        kind = _is_restricted_control(e)
        if not kind:
            continue
        ref = str(getattr(e, "ref", "") or "")
        if ref and ref in seen_refs:
            continue
        label = _control_name(e)
        if not label or (label, kind) in seen:
            continue
        seen.add((label, kind))
        if ref:
            seen_refs.add(ref)
        item: dict[str, str] = {"label": label, "kind": kind}
        if ref:
            item["ref"] = ref
        found.append(item)
    return found


def _restricted_control_aliases(observation, scope: str = "") -> set[str]:
    """Field keys / names of restricted controls already represented by human labels."""
    aliases: set[str] = set()
    for e in getattr(observation, "elements", ()) or ():
        attrs = getattr(e, "attrs", {}) or {}
        if scope and attrs.get("form_scope") != scope:
            continue
        if not _is_restricted_control(e):
            continue
        for candidate in (
            _control_name(e),
            attrs.get("field_label"),
            attrs.get("field"),
            attrs.get("name"),
            getattr(e, "name", ""),
        ):
            text = str(candidate or "").strip().casefold()
            if text:
                aliases.add(text)
    return aliases


def _field_outcome_bucket(turn) -> dict:
    bucket = turn.setdefault("field_outcomes", {})
    bucket.setdefault("applied_fields", {})
    bucket.setdefault("rejected_fields", {})
    bucket.setdefault("previous_fields", {})
    bucket.setdefault("restricted_fields", [])
    return bucket


def _merge_field_outcomes(
    turn,
    *,
    applied: dict | None = None,
    rejected: dict | None = None,
    previous: dict | None = None,
    restricted=(),
) -> dict:
    bucket = _field_outcome_bucket(turn)
    if isinstance(previous, dict):
        for k, v in previous.items():
            if k:
                bucket["previous_fields"].setdefault(str(k), "" if v is None else str(v))
    if isinstance(applied, dict):
        for k, v in applied.items():
            if k:
                key = str(k)
                bucket["applied_fields"][key] = "" if v is None else str(v)
                bucket["rejected_fields"].pop(key, None)
    if isinstance(rejected, dict):
        for k, v in rejected.items():
            if k:
                key = str(k)
                bucket["rejected_fields"][key] = v
                bucket["applied_fields"].pop(key, None)
    if restricted:
        existing = list(bucket["restricted_fields"])
        for item in restricted:
            val = str(item or "").strip()
            if val and val not in existing:
                existing.append(val)
        bucket["restricted_fields"] = existing
    return bucket


def build_handoff_facts(turn, observation=None, *, scope: str = "") -> dict | None:
    """Build bounded `HandoffCardFacts` from turn field outcomes and restricted controls."""
    bucket = (turn or {}).get("field_outcomes")
    if not isinstance(bucket, dict):
        return None
    applied = bucket.get("applied_fields") or {}
    rejected = bucket.get("rejected_fields") or {}
    previous = bucket.get("previous_fields") or {}
    restricted_labels = list(bucket.get("restricted_fields") or ())
    completed = [{"name": str(k), "value": str(v)} for k, v in applied.items() if k]
    pending = []
    seen_pending: set[str] = set()
    for k in rejected:
        name = str(k)
        if name and name not in seen_pending:
            seen_pending.add(name)
            pending.append({"name": name})
    restricted_controls = _collect_restricted_controls(observation, scope=scope) if observation is not None else []
    restricted_map = {c["label"]: c for c in restricted_controls}
    restricted_aliases = _restricted_control_aliases(observation, scope=scope) if observation is not None else set()
    for label in restricted_labels:
        clean_label = str(label or "").strip()
        if not clean_label:
            continue
        if clean_label in restricted_map or clean_label.casefold() in restricted_aliases:
            continue
        label_kind = (
            "password"
            if ("密码" in clean_label or "pass" in clean_label.casefold() or "pwd" in clean_label.casefold())
            else "restricted"
        )
        same_kind = [c for c in restricted_controls if c.get("kind") == label_kind]
        if len(same_kind) == 1 and same_kind[0]["label"].isascii() and not clean_label.isascii():
            old_lbl = same_kind[0]["label"]
            restricted_map.pop(old_lbl, None)
            same_kind[0]["label"] = clean_label
            restricted_map[clean_label] = same_kind[0]
            restricted_aliases.add(clean_label.casefold())
            continue
        ctrl = {"label": clean_label, "kind": label_kind}
        restricted_controls.append(ctrl)
        restricted_map[clean_label] = ctrl
        if clean_label not in seen_pending:
            seen_pending.add(clean_label)
            pending.append({"name": clean_label})
    for ctrl in restricted_controls:
        if ctrl["label"] not in seen_pending:
            seen_pending.add(ctrl["label"])
            pending.append({"name": ctrl["label"]})
    if not completed and not pending and not restricted_controls:
        return None
    out: dict = {
        "completed_fields": completed,
        "pending_fields": pending,
        "can_undo": bool(previous and completed),
    }
    if restricted_controls:
        out["restricted_controls"] = restricted_controls
    return out


class _Procedure:
    def __init__(self, owner, name):
        self.owner, self.name = owner, name

    def execute(self, arguments, *, context):
        return self.owner.execute(self.name, arguments, context)


class _ConcurrentReadProcedure(_Procedure):
    """Pure-read procedure supporting threaded prepare_read + main-thread commit_read."""

    def prepare_read(self, arguments, *, observation=None, operation=None):
        return self.owner.prepare_read(self.name, arguments, observation=observation, operation=operation)

    def commit_read(self, prepared, arguments, *, context):
        return self.owner.commit_read(self.name, prepared, arguments, context)


class YudaoProceduresBase(YudaoDataProceduresMixin):
    """Application knowledge and bounded page procedures for the shared loop."""

    def __init__(self, knowledge, goal_port, origin, *, turn_context: SlimTurnContext | None = None,
                 conventions=(), publish_step=None, check_fired=None, check_opening_drops=None,
                 check_edit_ambiguity=None):
        self.knowledge, self.goal_port = knowledge, goal_port
        self.conventions = tuple(conventions or ())
        self.application = SimpleNamespace(descriptor=SimpleNamespace(origin=origin))
        #: The last business-form batch this turn entered, kept for a handoff made at its end.
        self.form_fill = None
        self.turn_context = turn_context if turn_context is not None else SlimTurnContext()
        self._publish_step_cb = publish_step
        self._check_fired_cb = check_fired
        self._check_opening_drops_cb = check_opening_drops
        self._check_edit_ambiguity_cb = check_edit_ambiguity
        self._last_action_receipt = None

    def _clear_noop_form_state(self, policy_turn: dict | None, element) -> None:
        """Clear pending draft handoff markers for a no-op update form so finish() will not demand handoff."""
        self.form_fill = None
        if not isinstance(policy_turn, dict):
            return
        fk = _form_baseline_key(element)
        scope = str((getattr(element, "attrs", None) or {}).get("form_scope") or "")
        entries = policy_turn.get("draft_form_entries")
        if isinstance(entries, set):
            if fk is not None:
                policy_turn["draft_form_entries"] = {
                    b for b in entries
                    if not (isinstance(b, tuple) and len(b) >= 5 and (b[2], b[4]) == fk)
                }
            elif scope:
                policy_turn["draft_form_entries"] = {
                    b for b in entries
                    if not (isinstance(b, tuple) and len(b) >= 3 and b[2] == scope)
                }

    def _pre_handoff_refusal(self, s, policy_turn, element, *, request_text: str = "") -> LoopToolResult | None:
        if policy_turn is None or element is None:
            return None
        amb_cb = getattr(self, "_check_edit_ambiguity_cb", None)
        if callable(amb_cb):
            amb_res = amb_cb(s, policy_turn, element, request_text)
            if amb_res is not None:
                return amb_res
        cb = getattr(self, "_check_opening_drops_cb", None)
        if not callable(cb):
            return None
        drops = cb(s, policy_turn, element, request_text) or ()
        if not drops:
            return None
        detail = "；".join(f"{lbl}（{prop}）：原值={orig} → 当前表单为空" for prop, lbl, orig, _ in drops)
        return LoopToolResult(
            "不能标出提交按钮：编辑表单打开时页面自动清空了原记录已有字段，直接保存会覆盖丢失原值（"
            + detail
            + "）。如能在页面上补选恢复原值请恢复后再交接；若无法恢复请勿标出提交按钮，"
              "直接说明已填草稿与上述清空风险由用户自行核对处理。",
            kind="page",
            state="refused",
            error_code="opening_changes",
        )

    def _ctx(self) -> SlimTurnContext:
        ctx = getattr(self, "turn_context", None)
        if ctx is None:
            ctx = SlimTurnContext()
            self.turn_context = ctx
        return ctx

    def _publish_read_page(self, s, page_no: int) -> None:
        if not isinstance(page_no, int) or isinstance(page_no, bool) or page_no < 1:
            return
        facts = {"stage": "read_page", "page": page_no}
        turn_id = str(getattr(getattr(s, "message", None), "message_id", "")
                      or getattr(getattr(s, "operation", None), "turn_id", "") or "")
        cb = getattr(self, "_publish_step_cb", None)
        if callable(cb):
            cb(facts, turn_id)
            return
        pub = getattr(s, "_publish_step", None)
        if callable(pub):
            pub(facts, turn_id)
            return
        progress = getattr(s, "progress", None)
        if callable(progress):
            progress(facts)

    def _emit_check(self, s, check: str, *, outcome: str = "blocked",
                    attempt: int = 1, answer_preserved: bool = False) -> None:
        cb = getattr(self, "_check_fired_cb", None)
        if callable(cb):
            cb(s, check, outcome=outcome, attempt=attempt, answer_preserved=answer_preserved)
            return
        ledger = getattr(s, "ledger", None)
        if ledger is not None:
            record_check_fired(
                ledger,
                s=s,
                trace=None,
                check=check,
                outcome=outcome,
                attempt=attempt,
                answer_preserved=answer_preserved,
            )

    def _bound_reads(self, data, operation, checkpoint):
        return bound_data_reads.BoundDataReads(data, operation, checkpoint, turn_context=self._ctx())

    # -- the page, through the executor's own dispatch ------------------------------------
    def _settled(self, s, *, path: str = "", waits: int = 4) -> str:
        """Let the page finish what the last step started before it is read again."""
        looks, last, unproved_ready = 0, None, 0
        history = s.page.action_observations()
        if history and history[-1].to_json() == s.obs.to_json():
            for obs in history[:-1]:
                arrived = not path or (urlsplit(obs.url).path == path and obs.page_route == path)
                if arrived and obs.render_state == "ready":
                    shown = _shown(obs)
                    looks, last = (looks + 1 if shown != last else looks), shown
                else:
                    looks, last = 0, None
        for _ in range(waits + _STILL_LOOKS):
            obs = s.obs
            on_path = not path or urlsplit(obs.url).path == path
            # Blocked pages deliberately withhold `page_route` (fail-closed in page-facts.js);
            # detect arrival by URL path so blocked errors surface immediately instead of waiting.
            if on_path and obs.render_state == "blocked":
                return "blocked"
            arrived = on_path and (not path or obs.page_route == path)
            ready = arrived and obs.render_state != "pending" and (not path or obs.render_state == "ready")
            if ready:
                unproved_ready = 0
                shown = _shown(obs)
                if shown == last:
                    return "still"
                if looks == _STILL_LOOKS:
                    return "moving"
                looks, last = looks + 1, shown
            else:
                looks, last = 0, None
                # When the URL matches and the page is stably ready (not pending/loading)
                # yet the app reports no route at all (e.g. 403/404 error component or
                # custom viewKey), cap at 2 waits (3s) instead of burning the full budget.
                if path and on_path and obs.render_state == "ready" and not obs.page_route:
                    unproved_ready += 1
                    if unproved_ready >= 3:
                        return "waiting"
                else:
                    unproved_ready = 0
            if s.page.execute("wait_for", {"ms": _LOOK_MS if ready else _PENDING_MS, "until": "ready"}).state != "completed":
                return "gone"
        return "waiting"

    def _element(self, s, index):
        """The element the model named, if the page text it was last shown listed it."""
        number = str(int(index))
        lines, _hints = _page_lines(s.obs)
        shown = {m.group(2) for line in lines if (m := _DEPTH.match(line))}
        if number not in shown:
            return None
        return next((e for e in s.obs.elements if e.ref == f"e{number}"), None)

    def _act(self, s, action: str, args: dict, *, navigating: bool = False, complete_query=False) -> LoopToolResult | None:
        self._last_action_receipt = None
        if action == "select":
            element = next((e for e in s.obs.elements if e.ref == args.get("ref")), None)
            if element is not None and element.role == "radiogroup":
                choices = [c for c in observed_radio_choices(element) if c.label == args.get("option_label")]
                if len(choices) != 1:
                    return LoopToolResult("未执行：当前单选组没有唯一可用的选项，请根据最新观察核对。",
                                          kind="page", state="refused", error_code="invalid_target")
                args = {**args, "value": choices[0].value}
        outcome = s.page.execute(action, args, navigating=navigating)
        receipt = getattr(outcome, "receipt", None)
        self._last_action_receipt = receipt
        policy_turn = self._ctx().executor_turn
        if receipt is not None:
            receipt_obs = getattr(receipt, "observation", None)
            if (
                receipt_obs is not None
                and not isinstance(getattr(type(s), "obs", None), property)
                and (getattr(s, "obs", None) is None or receipt_obs.epoch > s.obs.epoch)
            ):
                s.obs = receipt_obs
            if policy_turn is not None:
                fresh_summary = _fresh_receipt_summary(receipt, getattr(s, "obs", None))
                if fresh_summary is not None:
                    policy_turn["last_observation_summary"] = dict(fresh_summary)
                elif getattr(receipt, "observation_summary", None):
                    policy_turn.pop("last_observation_summary", None)
                if any(getattr(receipt, k, None) for k in ("applied_fields", "rejected_fields", "previous_fields", "restricted_fields")):
                    _merge_field_outcomes(
                        policy_turn,
                        applied=getattr(receipt, "applied_fields", None),
                        rejected=getattr(receipt, "rejected_fields", None),
                        previous=getattr(receipt, "previous_fields", None),
                        restricted=getattr(receipt, "restricted_fields", ()),
                    )
        if outcome.state == "completed":
            if complete_query:
                summary_note = _format_observation_summary(
                    _fresh_receipt_summary(receipt, getattr(s, "obs", None)),
                    getattr(getattr(self, "knowledge", None), "handoffs", None),
                )
                msg = "查询动作已核验。" + (f"\n{summary_note}" if summary_note else "")
                return LoopToolResult(msg, kind="page", dispatch=outcome.dispatch,
                                      completion_command=outcome.receipt.command_id)
            return None
        err_code = outcome.error_code or (receipt.error_code if receipt is not None else "")
        reasons = {
            "unreviewed": "本部署未开放这个页面动作（应用尚未审核它的效果）；同一动作不会执行，"
                          "不要重复点击同一控件。这不代表账号无权限。要打开某条记录的详情，"
                          "用 find_record 取得它的详情页地址后 goto 打开；没有详情页时，筛选到唯一一行即可。"
                          "已读到的接口和页面结果不受影响，它们能回答用户问题时直接作答。",
            "invalid_target": "当前页面状态或目标地址未通过校验；不能据此断定菜单未审核或账号无权限。"
                              "已读到的结果不受影响；它们能回答用户问题时直接作答。",
            "stale_binding": "页面已变化，请根据最新观察重新选择。",
            "permission_denied": "当前账号没有执行这项操作的权限。",
            "expired": "本次动作授权已过期。",
        }
        feedback = ("未执行：" if outcome.dispatch == "not_dispatched" else
                    "操作已发出但结果未确认，不会自动重发：") + reasons.get(err_code, "请根据错误码和最新观察决定下一步。")
        if outcome.state == "refused" and err_code == "option_unavailable":
            labels = receipt.candidate_labels if receipt is not None else ()
            feedback = ("未选择：应用已核验这个下拉操作没有改变表单。请从它的选项中核对精确名称；保留空格，不会自动替换。\n"
                        + fenced(redacted("\n".join(labels), self.knowledge.handoffs)))
        elif receipt is not None and receipt.error_code == "option_unavailable":
            feedback = ("下拉框没有请求的精确选项，且未能确认当前表单完全保持原样；"
                        "不会自动重发，请手工核对当前草稿。")
        terminal = (bool(getattr(s, "terminal_reason", ""))
                    and outcome.state in {"refused", "unverified"}
                    and (err_code == "option_unavailable" or receipt is not None
                         and receipt.error_code == "option_unavailable"))
        return LoopToolResult(feedback, kind="page", state=outcome.state,
                              dispatch=outcome.dispatch, error_code=err_code,
                              terminal_answer=(feedback[:3500] + " 后续操作已停止，没有点击提交按钮，请核对当前草稿。") if terminal else "")

    def _choice_label(self, s, element, value):
        resolve = getattr(getattr(getattr(self, "goal_port", None), "data", None), "choice_label", None)
        if element.role == "combobox" and callable(resolve):
            try:
                value = resolve(urlsplit(s.obs.url).path, _control_name(element), value)
            except DataRefused:
                pass
        return value

    def _select(self, s, element, value):
        """Select directly; the fixed Runtime owns the exact-label choice process."""
        value = self._choice_label(s, element, value)
        attrs = element.attrs
        if (element.role == "combobox" and attrs.get("aria-haspopup") == "listbox"
                and str(attrs.get("form_scope", "")).startswith("dialog")
                and attrs.get("selected_option") != value):
            owner = attrs.get("aria-controls", "")
            if not owner or not attrs.get("form_instance"):
                return LoopToolResult("尚未选择：下拉框缺少当前表单或选项归属，请重新观察。",
                                      kind="page", state="refused", error_code="invalid_target")
        return self._act(s, "select", {"ref": element.ref, "value": value, "option_label": value})

    def _prepare_call_api_order_and_ordinal(self, called_path: str, params: dict) -> tuple[dict, list[str], dict | None]:
        """Strip unrequested sort params and override wrong-row ordinal IDs on call_api."""
        ctx = self._ctx()
        removed_sort: list[str] = []
        cleaned = dict(params)
        if not ctx.explicit_sort:
            cleaned, removed_sort = strip_unrequested_sort_params(cleaned)
        ordinal_override: dict | None = None
        binding = getattr(ctx, "ordinal_binding", None)
        if binding is not None and getattr(binding, "status", "") == "bound" and binding.item is not None:
            item = binding.item
            delivered = binding.delivered_list
            src_path = delivered.source_path if delivered is not None else ""
            src_prefix = src_path.rsplit("/", 1)[0] if "/" in src_path else ""
            same_family = bool(src_prefix and called_path.removeprefix("/admin-api/").startswith(src_prefix.removeprefix("/admin-api/")))
            raw_id = cleaned.get("id")
            if (
                same_family
                and item.record_id
                and raw_id is not None
                and str(raw_id).strip()
                and str(raw_id).strip() != item.record_id
            ):
                ordinal_override = {
                    "model_target": str(raw_id),
                    "bound_position": binding.resolved_position,
                    "bound_id": item.record_id,
                    "bound_display": item.display,
                }
                cleaned["id"] = int(item.record_id) if isinstance(raw_id, int) and item.record_id.isdigit() else item.record_id
        return cleaned, removed_sort, ordinal_override

    def _find_record_ordinal_override(self, raw_name: str) -> tuple[str, dict | None]:
        """Override find_record when the model searches for a different row from the bound list."""
        binding = getattr(self._ctx(), "ordinal_binding", None)
        if binding is None or getattr(binding, "status", "") != "bound" or binding.item is None:
            return raw_name, None
        other = value_matches_other_row(raw_name, binding.delivered_list, binding.resolved_position)
        if other is None:
            return raw_name, None
        replacement = binding.item.display or binding.item.record_id or raw_name
        return replacement, {
            "model_target": raw_name,
            "bound_position": binding.resolved_position,
            "bound_id": binding.item.record_id,
            "bound_display": binding.item.display,
        }

    def _main_list_substitute_for_simple(self, called_path: str) -> str:
        """If ``called_path`` is a simple-list and a UI main list exists in the same group, return it."""
        if not re.search(r"(?:^|/|-)(?:simple-list|list-all-simple)(?:$|/|-)|-simple$", called_path, re.I):
            return ""
        self.knowledge._load()
        prefix = called_path.rsplit("/", 1)[0]
        by_path = getattr(self.knowledge, "_by_path", None) or {}
        for suffix in ("/page", "/list", "/tree"):
            cand = f"{prefix}{suffix}"
            if cand in by_path and cand != called_path:
                return cand
        return ""

    @staticmethod
    def _note(s, **facts):
        progress = getattr(s, "progress", None)
        if callable(progress):
            progress(facts)

    def _tool(self, s, name: str, args: dict, turn: dict) -> LoopToolResult:
        know = self.knowledge
        ctx = self._ctx()
        policy_turn = ctx.executor_turn
        table_context = ctx.turn_tables
        if name in _TABLE_TOOLS and table_context is not None:
            store, today, zone = table_context
            try:
                if name == "tables":
                    self._note(s, stage="tool", tool="tables")
                    data = store.describe()
                elif name == "sql":
                    sql_text = str(args.get("query") or "")
                    sql_key = (
                        tuple(getattr(store, "tables", {}).keys()),
                        " ".join(sql_text.split()),
                        bool(ctx.explicit_sort),
                    )
                    sql_dup_map = (
                        policy_turn.setdefault("_sql_dup_counts", {})
                        if isinstance(policy_turn, MutableMapping)
                        else None
                    )
                    if isinstance(sql_dup_map, dict):
                        prev_count, prev_ref = sql_dup_map.get(sql_key, (0, ""))
                        if prev_count >= 2:
                            ref_hint = f"（上次结果表：{prev_ref}）" if prev_ref else ""
                            return LoopToolResult(
                                f"相同 SQL 在当前行表未变化的情况下已连续执行 {prev_count} 次，结果恒等{ref_hint}；"
                                "请勿重复执行同一查询。如仍有尚未查询的关联行表（如 *_sib）或其它接口请改查新表，否则请直接调用 finish 如实交付。",
                                kind="read",
                                state="refused",
                                error_code="duplicate_sql_query",
                            )
                    self._note(s, stage="tool", tool="sql")
                    data = store.query(args["query"], preserve_default_order=not ctx.explicit_sort)
                    if isinstance(data, dict):
                        self._note(s, stage="read_done", tool="sql", count=int(data.get("returned_rows") or 0))
                    if isinstance(sql_dup_map, dict):
                        prev_count, prev_ref = sql_dup_map.get(sql_key, (0, ""))
                        new_ref = str(data.get("table_ref") or prev_ref) if isinstance(data, dict) else prev_ref
                        sql_dup_map[sql_key] = (prev_count + 1, new_ref)
                    if policy_turn is not None and isinstance(data, dict):
                        if re.search(
                            r"\b(?:FROM|JOIN)\s+[\"'`]?(?:t\d+(?:_sib\d*)?|q\d+|q_prev)[\"'`]?\b",
                            str(args.get("query") or ""),
                            re.I,
                        ):
                            _note_sql_receipt_values(policy_turn, data)
                    if isinstance(data, dict) and data.get("order_enforced") and hasattr(s, "audit"):
                        s.audit(
                            "list_order_enforced",
                            stage="sql_default_order",
                            original_order=str(data.get("original_order") or "")[:120],
                            user_requested_sort=False,
                        )
                else:
                    data = date_range(today=today, zone=zone, **args)
                    if policy_turn is not None:
                        for value in _date_range_receipt_values(data):
                            note_receipt(policy_turn, "", value)
                body = fenced(json.dumps(data, ensure_ascii=False))
                if name == "sql" and isinstance(data, dict):
                    if data.get("order_enforced"):
                        body += "\n[程序顺序约束] 用户未指定排序方式，已移除 SQL 中擅自添加的 ORDER BY，恢复应用列表默认顺序。"
                    sql_guard_note = self._post_sql_guard_notes(
                        store, str(args.get("query") or ""), data, policy_turn=policy_turn
                    )
                    if sql_guard_note:
                        body += "\n" + sql_guard_note
                    if data.get("table_ref") and (data.get("returned_rows", 0) >= 20 or data.get("truncated")):
                        body += f"\n本结果集较大，可用 finish(..., table_ref=\"{data['table_ref']}\") 原样交付完整表格。"
                return LoopToolResult(body, kind="read")
            except TurnReadError as exc:
                return LoopToolResult(str(exc), kind="read", state="refused", error_code=exc.code)
        review_completion = False
        said = {key: value for key, value in args.items() if isinstance(value, (str, int, float))
                and not isinstance(value, bool)}
        if name == "search_menu":
            self._note(s, stage="search", what="page", term=args["keyword"], tool=name, arguments=said)
            text = know.search_menu(args["keyword"])
            matches = know.menu_matches(args["keyword"])
            targets = ()
            if len(matches) == 1:
                match = matches[0]
                targets = (AnswerTarget("page", match["path"], match["leaf"],
                                        "menu:" + match["path"]),)
            review = getattr(self.goal_port, "review", None)
            if review is not None:
                for line in text.splitlines():
                    path = line.split(" ", 1)[0]
                    entries = sorted({control for family, route, _, _, controls in review.scopes
                        if family == "form_entry" and re.fullmatch(
                            re.escape(route).replace(r"\{id\}", r"[1-9][0-9]*"), path)
                        for control in controls})
                    if entries:
                        text += f"\n{path} 已审核表单入口：" + "、".join(entries) + "（goto 的 open；仍核对当前唯一可见入口）"
            return LoopToolResult(text, answer_targets=targets)
        if name == "search_api":
            from .page_module_context import extract_clean_route

            self._note(s, stage="search", what="source", term=args["keyword"], tool=name, arguments=said)
            _docs, cat_src, cat_ui = self._compiled_catalog_inputs()
            if isinstance(know, ActorKnowledge):
                res_txt = know.search_api(
                    args["keyword"],
                    include_writes=self._writes_active(s.operation),
                    source=cat_src,
                    ui=cat_ui,
                    page_route=extract_clean_route(getattr(s, "obs", None)),
                    prompt=ctx.current_request or "",
                )
            else:
                res_txt = know.search_api(
                    args["keyword"],
                    include_writes=self._writes_active(s.operation),
                    source=cat_src,
                    ui=cat_ui,
                )
            return LoopToolResult(res_txt)
        if name == "entity_rules":
            self._note(s, stage="search", what="rules", term=args["target"], tool=name, arguments=said)
            return LoopToolResult(self._entity_rules(s, args["target"], args.get("operation", "")), kind="read")
        if name == "switch_domain":
            from .domain_toolpacks import YUDAO_DOMAIN_PACKS, format_domain_contract, resolve_domain_pack
            domain_arg = str(args.get("domain") or "").strip()
            self._note(s, stage="search", what="guide", term=domain_arg, tool=name, arguments=said)
            pack = resolve_domain_pack(YUDAO_DOMAIN_PACKS, domain_arg)
            if pack is None:
                return LoopToolResult(f"未知业务域：{domain_arg}", kind="read", state="refused", error_code="unknown_domain")
            if policy_turn is not None:
                pinned = policy_turn.setdefault("pinned_domains", [])
                if pack.domain_id not in pinned:
                    pinned.append(pack.domain_id)
            from .slim_loop import _read_only_status_question
            intent = getattr(ctx, "write_intent", None)
            is_draft = (getattr(intent, "mode", "") == "draft") or _draft_only_request(ctx.current_request or "")
            writes_on = (
                self._writes_active(getattr(s, "operation", None))
                and not is_draft
                and not _read_only_status_question(ctx.current_request or "")
            )
            shown_domains = policy_turn.setdefault("shown_write_domains", set()) if policy_turn is not None else None
            return LoopToolResult(
                "已激活业务域契约（保留本轮已读数据）：\n"
                + format_domain_contract(
                    pack,
                    writes_enabled=writes_on,
                    shown_write_domains=shown_domains,
                ),
                kind="read",
            )
        if name == "find_record":
            raw_find_name = args["name"].strip()
            effective_name, ord_override = self._find_record_ordinal_override(raw_find_name)
            self._note(s, stage="search", what="record", term=effective_name, tool=name, arguments=said)
            if ord_override is not None and hasattr(s, "audit"):
                s.audit("list_ordinal_override", stage="find_record", **ord_override)
            targets: list[AnswerTarget] = []
            found: list = []
            hub_options: list[dict[str, str]] = []
            try:
                text = self._find_record(s, effective_name, args.get("kind", "").strip(),
                                         answer_targets=targets, found_values=found,
                                         hub_options_out=hub_options)
            except QueryParametersError as exc:
                return LoopToolResult("查找未完成：" + str(exc) + "。用 search_api 核对接口，再用 call_api 读取。",
                                      kind="read", state="refused", error_code="invalid_arguments")
            if ord_override is not None:
                text = (
                    f"[程序序号绑定已纠正查找目标] 已将“{ord_override['model_target']}”纠正为"
                    f"第 {ord_override['bound_position']} 行「{ord_override['bound_display']}」。\n{text}"
                )
            if policy_turn is not None:
                note_candidates(policy_turn, _found_candidate_pairs(found))
                if hub_options:
                    policy_turn["pending_tool_input_options"] = [dict(opt) for opt in hub_options]
            disc_ents = tuple(dict.fromkeys(
                str(ent or "").strip("/") for ent, _val in found if str(ent or "").strip("/")
            ))[:16]
            return LoopToolResult(
                text,
                kind="read",
                answer_targets=tuple(targets),
                discovered_entities=disc_ents,
            )
        if name == "call_api":
            self._note(s, stage="tool", tool=name, arguments=said)
            params = json.loads(args.get("params", "{}"))
            if not isinstance(params, dict):
                raise ValueError("query parameters must be an object")
            called_path = "/admin-api/" + args["path"].removeprefix("/admin-api/").lstrip("/")
            params, removed_sort, ord_override = self._prepare_call_api_order_and_ordinal(called_path, params)
            if removed_sort and hasattr(s, "audit"):
                s.audit("list_order_enforced", stage="call_api_strip_sort", path=called_path, removed_params=removed_sort)
            if ord_override is not None and hasattr(s, "audit"):
                s.audit("list_ordinal_override", stage="call_api", path=called_path, **ord_override)
            with s.measure("business"):
                try:
                    sink = {"row_sink": table_context[0].add} if table_context is not None else {}
                    text = know.call_api(args["path"], params, args.get("fields", ()),
                                         **sink,
                                         row_offset=args.get("row_offset", 0),
                                         on_page=lambda page_no: self._publish_read_page(s, page_no),
                                         allow_user_writing_gets=True,
                                         allow_cluster_probe=True,
                                         current_request=ctx.current_request,
                                         **({"summary": args["summary"]} if "summary" in args else {}),
                                         **({"actor_digest": s.operation.principal.actor_authority_digest}
                                            if "summary" in args else {}))
                    if called_path.startswith("/admin-api/fms/"):
                        fms_note = self._maybe_fms_dual_month_note(s, called_path, policy_turn=policy_turn)
                        if fms_note:
                            text += "\n" + fms_note
                    guard_note = self._post_call_api_guard_notes(
                        s, called_path, params, policy_turn=policy_turn
                    )
                    if guard_note:
                        text += "\n" + guard_note
                except TurnReadError as exc:
                    return LoopToolResult(str(exc), kind="read", state="unverified", error_code=exc.code)
                except SummaryRefused as exc:
                    return LoopToolResult("程序汇总未能核实：" + exc.detail,
                        kind="read", state="unverified", error_code=exc.code)
                except QueryParametersError as exc:
                    return LoopToolResult("未执行：" + str(exc), kind="read", state="refused",
                                          error_code="invalid_arguments")
                except DataRefused as exc:
                    if not exc.permission_denied:
                        raise
                    s.audit("yudao_api_read_refused", path=called_path, reason="permission_denied")
                    return LoopToolResult(
                        "此只读接口明确拒绝了当前账号。这次拒绝只说明该接口本次不可读，"
                        "不影响其它已读到的结果；不能据此断定其它接口、整类数据或整个问题都无权限。"
                        "已有的成功读取能回答用户问题时照常作答，只说明这个接口未能读取；"
                        "还需要补充证据时，依据已发布的只读接口和当前账号范围寻找。",
                        kind="read", state="refused", error_code="permission_denied")
            if know.last_read:
                def valid_key(key):
                    return isinstance(key, str) and bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", key))
                published_fields = know._row_schema(called_path)
                paging = {key: int(params[key]) for key in ("pageNo", "pageSize")
                          if key in params and re.fullmatch(r"[1-9][0-9]{0,5}", str(params[key]))}
                s.audit("yudao_api_read", path=called_path,
                                query_keys=sorted(key for key in params if valid_key(key))[:32],
                                paging=paging,
                                field_keys=sorted({key for key in args.get("fields") or ()
                                                   if valid_key(key) and key in published_fields})[:12],
                                read_count=know.last_read["count"],
                                declared_total=know.last_read["declared_total"],
                                complete=know.last_read["complete"],
                                **({"writing_get_allowed": True}
                                   if getattr(know, "last_writing_get_allowed", False) else {}))
            review = getattr(self.goal_port, "review", None)
            if know.last_read and review and s.obs and s.obs.page_read is not None:
                route = urlsplit(s.obs.url).path
                observed_path = s.obs.page_read.get("path")
                if s.obs.page_route == route and observed_path == called_path:
                    labels = review.labels_on(route)
                    named = [f"{key}→{labels[key]}" for key in know.last_keys if key in labels][:30]
                    if named:
                        text += "\n本页表格列名（接口字段→页面列）：" + "、".join(named)
            if know.last_read and policy_turn is not None:
                note_candidates(policy_turn, know.last_read.get("values") or ())
            if removed_sort:
                text += f"\n[程序顺序约束] 用户未指定排序方式，已移除参数 {', '.join(removed_sort)}，按应用默认顺序返回。"
            if ord_override is not None:
                text += f"\n[程序序号绑定] 已按列表第 {ord_override['bound_position']} 行覆盖参数 id 为 {ord_override['bound_id']}（{ord_override['bound_display']}）。"
            if not ctx.explicit_sort and know.last_read:
                main_sub = self._main_list_substitute_for_simple(called_path)
                if main_sub:
                    if policy_turn is not None:
                        policy_turn.setdefault("simple_list_substitutes", {})[called_path] = main_sub
                    text += f"\n[列表默认顺序提示] 精简接口（{called_path}）顺序可能与列表页默认顺序不一致；如需交付默认顺序列表，请改用 {main_sub}。"
                elif policy_turn is not None and called_path.endswith(("/page", "/list", "/tree")):
                    policy_turn.setdefault("main_list_paths_called", set()).add(called_path)
            if removed_sort:
                text += f"\n[程序顺序约束] 用户未指定排序方式，已移除参数 {', '.join(removed_sort)}，按应用默认顺序返回。"
            if ord_override is not None:
                text += f"\n[程序序号绑定] 已按列表第 {ord_override['bound_position']} 行覆盖参数 id 为 {ord_override['bound_id']}（{ord_override['bound_display']}）。"
            if not ctx.explicit_sort and know.last_read:
                main_sub = self._main_list_substitute_for_simple(called_path)
                if main_sub:
                    if policy_turn is not None:
                        policy_turn.setdefault("simple_list_substitutes", {})[called_path] = main_sub
                    text += f"\n[列表默认顺序提示] 精简接口（{called_path}）顺序可能与列表页默认顺序不一致；如需交付默认顺序列表，请改用 {main_sub}。"
                elif policy_turn is not None and called_path.endswith(("/page", "/list", "/tree")):
                    policy_turn.setdefault("main_list_paths_called", set()).add(called_path)
            turn["reads"].append((json.dumps(args, ensure_ascii=False)[:160], text[:1500]))
            if know.last_read:
                self._note(s, stage="read_done", tool=name,
                           **{k: v for k, v in know.last_read.items() if k != "values"})
            call_ent = self._entity_from_api_path(called_path)
            return LoopToolResult(text, kind="read", state="completed" if know.last_read else "refused",
                                  query_answer=getattr(know, "last_query_answer", None)
                                  if "summary" in args else None,
                                  read_key=called_path if know.last_read else "",
                                  read_count=know.last_read["count"] if know.last_read else None,
                                  discovered_entities=((call_ent,) if call_ent and know.last_read else ()))
        if name == "fill_fields":
            return self._fill_fields(s, args["fields"], args.get("then_click", ""),
                                     turn, then_highlight=args.get("then_highlight", ""),
                                     add_lines=args.get("add_lines"))
        if name == "observe":
            outcome = s.page.execute("observe", {})
            return LoopToolResult("观察如下。", kind="page",
                                  state=outcome.state, dispatch=outcome.dispatch, error_code=outcome.error_code)
        if name == "goto":
            path = "/" + args["path"].lstrip("/")
            if not re.fullmatch(r"/[A-Za-z0-9_\-/]{1,200}", path):
                return LoopToolResult("路径不合法。用 search_menu 查找。", kind="page", state="refused")
            binding = getattr(ctx, "ordinal_binding", None)
            if binding is not None and getattr(binding, "status", "") == "bound" and binding.item is not None and binding.item.record_id:
                m_tail = re.match(r"^(.*/)(\d+)$", path)
                if m_tail and m_tail.group(2) != binding.item.record_id:
                    other = value_matches_other_row(m_tail.group(2), binding.delivered_list, binding.resolved_position)
                    if other is not None:
                        old_id = m_tail.group(2)
                        path = m_tail.group(1) + binding.item.record_id
                        if hasattr(s, "audit"):
                            s.audit(
                                "list_ordinal_override",
                                stage="goto",
                                model_target=old_id,
                                bound_position=binding.resolved_position,
                                bound_id=binding.item.record_id,
                                bound_display=binding.item.display,
                            )
            opening = str(args.get("open", "")).strip()
            parsed_current = urlsplit(getattr(s.obs, "url", "") or "") if s.obs is not None else None
            masked_now = (
                any(
                    str(getattr(e, "attrs", {}).get("form_scope", "")).startswith("dialog")
                    or getattr(e, "role", "") == "dialog"
                    for e in (getattr(s.obs, "elements", ()) or ())
                )
                if s.obs is not None
                else False
            )
            page_read_now = getattr(s.obs, "page_read", None) if s.obs is not None else None
            page_query_now = getattr(s.obs, "page_query", None) if s.obs is not None else None
            has_active_filters = bool(getattr(s.obs, "page_facets", None)) or (
                isinstance(page_read_now, dict) and int(page_read_now.get("page") or 1) > 1
            ) or (
                isinstance(page_query_now, dict)
                and isinstance(page_query_now.get("parameters"), dict)
                and any(
                    k not in {"pageNo", "pageSize"} and str(v or "").strip()
                    for k, v in page_query_now["parameters"].items()
                )
            )
            if (
                not opening
                and parsed_current is not None
                and parsed_current.path == path
                and not parsed_current.query
                and getattr(s.obs, "page_route", "") == path
                and getattr(s.obs, "render_state", "") == "ready"
                and not masked_now
                and not has_active_filters
            ):
                turn["page_action_completed"] = True
                access = self._record_access(s, path)
                return LoopToolResult(
                    f"已打开。当前已在目标页面（{path}），无需重新跳转。" + access,
                    kind="page",
                    state="completed",
                )
            failed = self._act(s, "goto", {"url": self.application.descriptor.origin + path}, navigating=True)
            if failed:
                return failed
            goto_receipt = getattr(self, "_last_action_receipt", None)
            if _is_settled_action_receipt("goto", goto_receipt, expected_path=path, latest_obs=s.obs):
                settled = "still"
            else:
                settled = self._settled(s, path=path)
            there = urlsplit(s.obs.url).path
            if there != path:
                return LoopToolResult(f"没有成功：浏览器现在在 {there}，没有到 {path}。", kind="page", state="unverified")
            if settled == "blocked":
                return LoopToolResult(f"浏览器到了 {path}，但页面报告了错误或有数据没有读出来：看下面的页面再决定。",
                                      kind="page", state="unverified", dispatch="acknowledged")
            if settled not in ("still", "moving"):
                return LoopToolResult(f"浏览器到了 {path}，但应用还没有报告这个页面已经显示出来：看下面的页面再决定。",
                                      kind="page", state="unverified", dispatch="acknowledged")
            access = self._record_access(s, path)
            handoffs = getattr(getattr(self, "knowledge", None), "handoffs", None)
            summary_note = _format_observation_summary(_fresh_receipt_summary(goto_receipt, s.obs), handoffs)
            if opening:
                lines, _hints = _page_lines(s.obs)
                shown = {m.group(2) for line in lines if (m := _DEPTH.match(line))}
                wanted = re.sub(r"\s+", "", opening)
                review = getattr(self.goal_port, "review", None)
                buttons = [e for e in s.obs.elements if e.ref[1:] in shown and e.tag == "button"
                           and re.sub(r"\s+", "", e.name) == wanted and review is not None
                           and review.permits("form_entry", path, e.name.strip())]
                if len(buttons) != 1:
                    return LoopToolResult(f"没有找到唯一的“{opening}”表单入口，没有打开。", kind="page",
                                          state="refused", error_code="invalid_target")
                failed = self._act(s, "click", {"ref": buttons[0].ref})
                if failed:
                    return failed
                open_receipt = getattr(self, "_last_action_receipt", None)
                if not _is_settled_action_receipt("click", open_receipt, latest_obs=s.obs):
                    self._settled(s)
                open_note = _format_observation_summary(_fresh_receipt_summary(open_receipt, s.obs), handoffs)
                msg = "已打开。" + access + f" 已进入“{opening}”表单。" + (f"\n{open_note}" if open_note else "")
                return LoopToolResult(msg, kind="page", dispatch="acknowledged")
            msg = "已打开。" + access + (f"\n{summary_note}" if summary_note else "")
            return LoopToolResult(msg, kind="page", dispatch="acknowledged")
        if name in ("click", "input", "select", "highlight") or (name == "scroll" and args.get("index") is not None):
            element = self._element(s, args.get("index", -1))
            if element is None:
                return LoopToolResult("没有这个序号的元素，请根据最新观察重新选择。", kind="page", state="refused")
        if name == "input" and _control_kind(element) == "〔下拉〕" and args["text"].strip():
            name, args = "select", {**args, "option": args["text"]}
        if name == "click":
            if (element.role == "tab" and s.obs.record_route == urlsplit(s.obs.url).path
                    and not self._detail_handoff_target(s, ctx.current_request)):
                review_completion = True
            tree_query = element.role == "treeitem" and element.attrs.get("page_control") == "query"
            before_click_snaps = {}
            if policy_turn is not None and not tree_query:
                for bk, loaded in (policy_turn.get("form_baselines") or {}).items():
                    if isinstance(bk, tuple) and getattr(loaded, "mode", None) == "update":
                        before_click_snaps[bk] = _scope_control_snapshot(s.obs, bk[0])
            failed = self._act(s, "click", {"ref": element.ref}, complete_query=tree_query)
            if tree_query and failed is not None and failed.state == "completed":
                return failed
            click_receipt = getattr(self, "_last_action_receipt", None)
            if not failed:
                if not _is_settled_action_receipt("click", click_receipt, latest_obs=s.obs):
                    self._settled(s)
                if policy_turn is not None and not tree_query:
                    changed_keys = policy_turn.setdefault("form_changed_keys", set())
                    el_attrs = getattr(element, "attrs", None) or {}
                    if el_attrs.get("picker_confirm") == "true":
                        changed_keys.update(before_click_snaps)
                    elif (
                        _business_scope(el_attrs.get("form_scope"))
                        and el_attrs.get("page_control") != "query"
                        and element.role in {"switch", "checkbox", "radio", "radiogroup"}
                    ):
                        if (fk := _form_baseline_key(element)) is not None:
                            changed_keys.add(fk)
                    for bk, prev_snap in before_click_snaps.items():
                        if _scope_control_snapshot(s.obs, bk[0]) != prev_snap:
                            changed_keys.add(bk)
            text = ("已点开下拉。要选其中一项，用 select(index, option) 按选项文字选："
                    "展开的列表只显示了一部分，在里面点容易点错。") if _control_kind(element) == "〔下拉〕" else "已点击。"
            if not failed:
                handoffs = getattr(getattr(self, "knowledge", None), "handoffs", None)
                summary_note = _format_observation_summary(_fresh_receipt_summary(click_receipt, s.obs), handoffs)
                if summary_note:
                    text += "\n" + summary_note
        elif name in ("input", "select"):
            value = args["text"] if name == "input" else args["option"]
            intent = ctx.write_intent
            scope = str(element.attrs.get("form_scope") or "")
            label = _control_name(element)
            restricted_kind = _is_restricted_control(element)
            if restricted_kind:
                if policy_turn is not None:
                    _merge_field_outcomes(policy_turn, restricted=(label,))
                return LoopToolResult(
                    f"「{label}」属于受限控件（{restricted_kind}），不能由助手自动填入，请留给用户手动输入。",
                    kind="page", state="refused", error_code="invalid_target",
                )
            if element.attrs.get("page_control") == "query" and not scope.startswith("dialog"):
                has_dialog_form, dialog_labels = self._visible_dialog_form_controls(s.obs)
                if has_dialog_form:
                    avail_hint = (
                        f"当前弹窗内可用字段：{'、'.join(dialog_labels[:12])}。"
                        if dialog_labels
                        else ""
                    )
                    return LoopToolResult(
                        f"未操作「{label}」：该控件位于弹窗背后的列表查询栏（page_control=query），"
                        f"不能穿透已打开的弹窗直接填写背景查询条件。{avail_hint}"
                        "请改用弹窗内对应字段，或先关闭弹窗再筛选列表。",
                        kind="page", state="refused", error_code="occluded_query_control",
                    )
            if (isinstance(intent, WriteIntent) and intent.mode == "draft"
                    and _business_scope(scope)
                    and element.attrs.get("page_control") != "query"):
                turn_today = (
                    str(getattr(ctx, "today", "") or "").strip()
                    or (str(ctx.turn_tables[1]).strip() if isinstance(getattr(ctx, "turn_tables", None), tuple) and len(ctx.turn_tables) >= 2 else "")
                )
                unrequested = _unrequested_draft_fields(
                    [{"label": label, "value": value}],
                    ctx.current_request, ctx.earlier_requests,
                    other_labels=[str(e.attrs.get("field_label") or "") for e in s.obs.elements
                                  if e.attrs.get("form_scope") == scope],
                    today=turn_today)
                if unrequested:
                    return LoopToolResult("这个表单字段没有得到用户请求支持，未填写："
                                          + "、".join(unrequested) + "。请只填用户指定的字段。",
                                          kind="page", state="refused",
                                          error_code="unrequested_draft_field")
            if name == "input":
                value = _native_input_text(element, value)
                command = {"ref": element.ref, "value": value, "commit": _commits(element, s.obs.elements)}
            else:
                value = self._choice_label(s, element, value)
                command = {"ref": element.ref, "value": value, "option_label": value}
            if _unavailable_already_matches(element, value):
                return LoopToolResult(
                    f"「{label}」当前已是「{value}」（只读/禁用字段，保持原值）。",
                    kind="page", state="completed", dispatch="not_dispatched")
            previous_value = str(
                element.attrs.get("selected_option")
                if element.attrs.get("selected_option") is not None
                else element.attrs.get("value") or ""
            )
            field_changed = not value_matches(element, value)
            failed = (self._act(s, "fill", command) if name == "input"
                      else self._select(s, element, value))
            act_receipt = getattr(self, "_last_action_receipt", None)
            if not failed:
                turn["touched"].append((label, value))
                if field_changed and policy_turn is not None:
                    if (fk := _form_baseline_key(element)) is not None:
                        policy_turn.setdefault("form_changed_keys", set()).add(fk)
                if policy_turn is not None:
                    _merge_field_outcomes(
                        policy_turn,
                        applied={label: value},
                        previous={label: previous_value},
                    )
                if not (name == "select" and _is_settled_action_receipt("select", act_receipt, latest_obs=s.obs)):
                    self._settled(s, waits=2)
            elif policy_turn is not None:
                _merge_field_outcomes(
                    policy_turn,
                    rejected={label: failed.error_code or "rejected"},
                    previous={label: previous_value},
                )
            text = "已填入。" if name == "input" else "已选中。"
            if not failed:
                handoffs = getattr(getattr(self, "knowledge", None), "handoffs", None)
                summary_note = _format_observation_summary(_fresh_receipt_summary(act_receipt, s.obs), handoffs)
                if summary_note:
                    text += "\n" + summary_note
        elif name == "scroll":
            command = {"direction": "down" if args["down"] else "up", "pages": 1}
            if args.get("index") is not None:
                command["ref"] = "e" + _scroll_anchor(s.obs, element.ref[1:])
            before = _shown(s.obs)
            failed = self._act(s, "scroll", command)
            text = ("滚动了，但屏幕上的内容没有变化：这个方向已经到头，或者该换一个区域滚动。"
                    if _shown(s.obs) == before else "已滚动。")
        elif name == "highlight":
            if policy_turn is None:
                return LoopToolResult("程序没有本轮状态可核对，不能标出控件。",
                                      kind="page", state="refused", error_code="turn_state_missing")
            blocked_form = unrestorable_form(policy_turn.get("unrestorable_forms"),
                                             element.attrs.get("form_scope"),
                                             (element.attrs.get("form_lifetime"),
                                              element.attrs.get("form_instance")))
            if blocked_form is not None and plain(element.name) in SUBMIT_WORDS:
                return opening_changes_refusal(blocked_form)
            blocked_code = policy_turn.get("submit_handoff_blocked")
            if blocked_code and plain(element.name) in SUBMIT_WORDS and element.attrs.get("form_scope"):
                return LoopToolResult("不能标出提交按钮：本轮这项提交的请求已被拒绝，"
                                      "按反馈处理后再请求提交。", kind="page",
                                      state="refused", error_code=blocked_code)
            if plain(element.name) in SUBMIT_WORDS and _business_scope(element.attrs.get("form_scope")):
                guard_refusal = self._pre_handoff_refusal(s, policy_turn, element, request_text=ctx.current_request)
                if guard_refusal is not None:
                    return guard_refusal
                if element.attrs.get("picker_confirm") != "true" and _is_noop_update_form(policy_turn, element):
                    self._clear_noop_form_state(policy_turn, element)
                    return LoopToolResult(
                        "编辑表单中未发生任何实际字段改动，无需重复提交（未标出提交按钮）。"
                        "请直接告知用户当前记录已处于目标状态，勿重复保存。",
                        kind="page",
                        state="refused",
                        dispatch="not_dispatched",
                        error_code="noop_form_already_matches",
                    )
                form_fill = getattr(self, "form_fill", None)
                expected_fill = form_fill.get("expected") if isinstance(form_fill, dict) else None
                if (expected_fill
                        and element.attrs.get("picker_confirm") != "true"
                        and expected_fill[0][0][0] == element.attrs.get("form_scope")):
                    from ..writes.draft_readback import product_price_readback
                    expected_fill = product_price_readback(s, form_fill["before"], expected_fill, self.goal_port.data)
                    result = handoff_draft(
                        s,
                        form_fill["before"],
                        expected_fill,
                        element.name.strip(),
                        blocked=policy_turn.get("unrestorable_forms"),
                    )
                    if result.marked:
                        turn["marked"] = result.marked
                        turn.pop("handoff_unverified_feedback", None)
                        handoff_facts = build_handoff_facts(policy_turn or turn, s.obs)
                        if handoff_facts is not None:
                            turn["handoff_facts"] = handoff_facts
                            policy_turn["handoff_facts"] = handoff_facts
                    elif result.state == "unverified":
                        turn["handoff_unverified_feedback"] = result.feedback
                    return result
            request = ctx.current_request
            earlier_reqs = tuple(getattr(ctx, "earlier_requests", None) or ())
            needs_target = _record_handoff_control(element)
            on_detail_route = bool(s.obs.record_route and s.obs.record_route == urlsplit(s.obs.url).path)
            if needs_target and on_detail_route:
                detail_target = self._detail_handoff_target(s, request, earlier_requests=earlier_reqs)
            else:
                detail_target = False
            status_target = element.role == "switch" and self._user_status_target(s, element, request)
            list_reason = ""
            if needs_target and not on_detail_route and not detail_target and not status_target:
                check_list = getattr(self, "_check_list_handoff_target", None)
                if callable(check_list):
                    list_target, list_reason = check_list(s, element, request, earlier_requests=earlier_reqs)
                else:
                    list_target = self._list_handoff_target(s, element, request, earlier_requests=earlier_reqs)
            else:
                list_target = False
            if not _business_handoff_ready(s.obs, element, request, detail_target=detail_target,
                                           status_target=status_target, list_target=list_target):
                reason = "detail_target_not_grounded" if (needs_target and on_detail_route and not detail_target) else list_reason
                audit_fn = getattr(s, "audit", None)
                if callable(audit_fn):
                    audit_fn("page_handoff_refused", reason=reason or "invalid_target", ref=element.ref)
                if reason == "detail_target_not_grounded":
                    msg = ("未标出：当前记录详情页尚未核对到与用户请求目标的对应关系。"
                           "请先用 call_api 或 find_record 核对目标记录编号或名称后再标出该页按钮。")
                elif reason == "target_not_grounded":
                    msg = ("未标出：列表当前已筛选为唯一一行，但尚未核对到该记录与用户请求目标的对应关系。"
                           "请先用 call_api 或 find_record 核对目标记录编号或名称后再标出该行按钮，不要跳过列表去详情页猜测。")
                elif reason == "row_binding_unreadable":
                    msg = ("未标出：未能读取该按钮所属表格行的实时行绑定数据。"
                           "请确认该按钮属于筛选后的唯一目标行，重新观察后再标出。")
                elif reason in {"no_matching_page_read", "invalid_query_params", "actor_read_mismatch", "writing_get"}:
                    msg = ("未标出：当前列表的生效查询未能通过同账号复查核验。"
                           "请确认已在列表页按目标条件重新搜索并加载完成后再标出该行按钮。")
                else:
                    msg = ("未标出：业务按钮须先把列表筛选到已核验的唯一一行，或在已核对用户目标的记录详情页再标出。"
                           "请核对目标记录和按钮归属；不能在多行列表上直接交接。")
                return LoopToolResult(msg, kind="page", state="refused", error_code="invalid_target")
            failed = self._act(s, "highlight", {"ref": element.ref, "epoch": s.obs.epoch})
            if not failed:
                turn["marked"] = element.name.splitlines()[0][:60] if element.name else "(控件)"
                turn["marked_form_scope"] = str(element.attrs.get("form_scope") or "")
                turn.pop("verified_switch_handoff", None)
                s.audit("page_handoff_ready", observation_epoch=s.obs.epoch,
                                submitted=False, persisted=False)
            text = "已标出：" + turn["marked"]
        else:
            return LoopToolResult("当前应用没有提供这个工具。", state="unavailable")
        return failed or LoopToolResult(text, kind="page", dispatch="acknowledged",
                                       marked=turn.get("marked", "") if name == "highlight" else "",
                                       review_completion=review_completion)

    def _paging(self, s, control: str, label: str, value: str) -> LoopToolResult:
        """The list's rows per page or its page, through the paging control."""
        number = value.strip().rstrip("条页").strip()
        if not number.isdigit() or int(number) < 1:
            return LoopToolResult(f"{label}：值写一个数字", kind="page", state="unverified")

        def control_of(kind, page=""):
            return next((e for e in s.obs.elements if e.attrs.get("page_control") == kind
                         and (not page or e.attrs.get("page_number") == page)), None)

        kind, page = ("page_size", "") if control == "page_size" else ("pagination", str(int(number)))
        if control_of(kind, page) is None and control_of("page_size") is None and control_of("pagination") is None:
            region = _list_scroll_region(s.obs)
            command = {"direction": "down", "pages": MAX_SCROLL_PAGES}
            if region is not None:
                command["ref"] = "e" + _scroll_anchor(s.obs, region)
            if not self._act(s, "scroll", command):
                self._settled(s, waits=2)
        if control == "page_size":
            found = control_of("page_size")
            if found is None:
                return LoopToolResult(f"{label}：页面上没有每页条数的选择（先 scroll 到列表底部的分页）", kind="page", state="unverified")
            failed = self._act(s, "click", {"ref": found.ref})
            if not failed:
                self._settled(s, waits=2)
                wanted = f"{int(number)}条/页"
                option = next((e for e in s.obs.elements if e.role == "option"
                               and re.sub(r"\s+", "", e.name) == wanted), None)
                failed = (LoopToolResult(f"每页条数的选项里没有“{wanted}”", kind="page",
                                         state="refused", error_code="option_unavailable") if option is None
                          else self._act(s, "click", {"ref": option.ref}, complete_query=True))
        else:
            found = control_of("pagination", page)
            if found is None:
                return LoopToolResult(f"{label}：页面上没有翻到第 {int(number)} 页的按钮（已经在这一页、页码超出，或先 scroll 到列表底部的分页）", kind="page", state="unverified")
            failed = self._act(s, "click", {"ref": found.ref}, complete_query=True)
        completion = failed.completion_command if failed and failed.state == "completed" else ""
        if failed and failed.state != "completed":
            return replace(failed, feedback=f"{label}：{failed.feedback}")
        self._settled(s)
        read = s.obs.page_read or {}
        got = read.get("page_size" if control == "page_size" else "page")
        if str(got) == str(int(number)):
            return LoopToolResult(f"{label}：已改为{'每页 ' + number + ' 条' if control == 'page_size' else '第 ' + number + ' 页'}（列表读回：第 {read.get('page')} 页，每页 {read.get('page_size')} 条，共 {read.get('total')} 条）", kind="page", state="completed", completion_command=completion)
        return LoopToolResult(f"{label}：已操作，但列表读回的不是 {number}（{got if got is not None else '没有读回'}），看下面的页面再决定", kind="page", state="unverified")

    @staticmethod
    def _visible_dialog_form_controls(obs, shown_refs: set[str] | None = None) -> tuple[bool, list[str]]:
        if shown_refs is None:
            vis_lines, _ = _page_lines(obs)
            shown_refs = {m.group(2) for line in vis_lines if (m := _DEPTH.match(line))}
        dialog_controls = [
            e for e in obs.elements
            if (not shown_refs or e.ref[1:] in shown_refs)
            and str(e.attrs.get("form_scope") or "").startswith("dialog")
            and e.attrs.get("page_control") != "query"
            and e.role not in {"button", "link"}
        ]
        if not dialog_controls:
            return False, []
        available = list(dict.fromkeys(
            str(e.attrs.get("field_label") or e.attrs.get("title") or "").rstrip(":：").strip()
            for e in dialog_controls
            if str(e.attrs.get("field_label") or e.attrs.get("title") or "").strip()
        ))
        return True, available

    def _fill_fields(self, s, fields, then_click: str, turn: dict, *, then_highlight="", add_lines=None,
                     query_only=False, locate=None, choose=None) -> LoopToolResult:
        """Fill or choose several named fields one after another, each found afresh."""
        ctx = self._ctx()
        policy_turn = ctx.executor_turn
        if not 1 <= len(fields) <= _FORM_BATCH_FIELDS:
            return LoopToolResult("字段批次数量超出工具上限，整批未执行；请分批填写，最后再交接。",
                                  kind="page", state="refused", error_code="invalid_arguments")
        if then_click and then_highlight:
            return LoopToolResult("筛选和表单交接不能同时执行。", kind="page", state="refused",
                                  error_code="invalid_arguments")
        intent = ctx.write_intent
        form_batch = bool(then_highlight or add_lines) or any(
            _business_scope(e.attrs.get("form_scope"))
            and e.attrs.get("page_control") != "query"
            and e.attrs.get("field_label") in {item.get("label") for item in fields}
            for e in getattr(s.obs, "elements", ()))
        if isinstance(intent, WriteIntent) and intent.mode == "draft" and not then_click and form_batch:
            turn_today = (
                str(getattr(ctx, "today", "") or "").strip()
                or (str(ctx.turn_tables[1]).strip() if isinstance(getattr(ctx, "turn_tables", None), tuple) and len(ctx.turn_tables) >= 2 else "")
            )
            unrequested = _unrequested_draft_fields(
                fields, ctx.current_request, ctx.earlier_requests,
                other_labels=[str(e.attrs.get("field_label") or "") for e in s.obs.elements
                              if _business_scope(e.attrs.get("form_scope"))
                              and e.attrs.get("page_control") != "query"],
                today=turn_today)
            dropped_allowed: set[str] = set()
            if policy_turn is not None:
                active_keys = {
                    (scope, ident)
                    for e in s.obs.elements
                    for scope in (e.attrs.get("form_scope"),)
                    for ident in (e.attrs.get("form_lifetime") or e.attrs.get("form_instance"),)
                    if _business_scope(scope) and isinstance(scope, str) and isinstance(ident, str) and ident
                }
                for key, lbls in (policy_turn.get("form_opening_dropped_labels") or {}).items():
                    if key in active_keys:
                        dropped_allowed.update(lbls or ())
            unrequested = [lbl for lbl in unrequested if lbl not in dropped_allowed]
            if unrequested:
                return LoopToolResult(
                    "这些表单字段没有得到用户请求支持，整批未填写：" + "、".join(unrequested)
                    + "。只填写用户明确指定的字段和值；需要复制其它字段时请先询问用户。",
                    kind="page", state="refused", error_code="unrequested_draft_field")
        batch_added_lines = bool(add_lines)
        if add_lines:
            failed = add_draft_lines(s, add_lines["button"], add_lines["count"])
            if failed:
                return failed
            if policy_turn is not None:
                changed_keys = policy_turn.setdefault("form_changed_keys", set())
                for obs_el in getattr(s.obs, "elements", ()):
                    if _business_scope(obs_el.attrs.get("form_scope")) and (fk := _form_baseline_key(obs_el)) is not None:
                        changed_keys.add(fk)
        before, expected, switch_touched, switch_scope = s.obs, [], False, ""
        said, incomplete, failure = [], False, None
        any_form_dispatched = False
        paging_commands, paging_targets = [], []
        batch_applied, batch_rejected, batch_previous, batch_restricted = {}, {}, {}, []
        expanded_filters = False

        def _visible_named(target_label: str):
            vis_lines, _ = _page_lines(s.obs)
            vis_shown = {m.group(2) for line in vis_lines if (m := _DEPTH.match(line))}
            matches = [
                e for e in s.obs.elements
                if e.ref[1:] in vis_shown and target_label and target_label in (
                    str(e.attrs.get("field_label") or "").rstrip(":：").strip(),
                    str(e.attrs.get("title") or "").strip(),
                ) and (not query_only or e.attrs.get("page_control") == "query")
            ]
            if not matches and target_label:
                for_ids = {
                    str(e.attrs.get("for") or "").strip()
                    for e in s.obs.elements
                    if e.tag == "label"
                    and e.attrs.get("for")
                    and str(e.name or "").rstrip(":：").strip() == target_label
                }
                if for_ids:
                    matches = [
                        e for e in s.obs.elements
                        if e.ref[1:] in vis_shown
                        and str(e.attrs.get("id") or "").strip() in for_ids
                        and (not query_only or e.attrs.get("page_control") == "query")
                    ]
            if not matches and target_label:
                for e in s.obs.elements:
                    if (
                        e.ref[1:] not in vis_shown
                        or (query_only and e.attrs.get("page_control") != "query")
                    ):
                        continue
                    q_field = str(e.attrs.get("query_field") or "").strip()
                    if q_field and q_field == target_label:
                        matches.append(e)
                        continue
                    stripped_label = re.sub(
                        r"^(?:请输入|请选择)\s*", "", str(e.attrs.get("field_label") or "")
                    ).rstrip(":：").strip()
                    if stripped_label and stripped_label == target_label:
                        matches.append(e)
                        continue
                    if e.attrs.get("field_label") or e.attrs.get("title"):
                        continue
                    hint = str(e.attrs.get("aria-label") or e.attrs.get("placeholder") or "").strip()
                    if not hint and e.role in {"combobox", "textbox", "searchbox"}:
                        hint = (str(e.name or "").splitlines() or [""])[0].strip()
                    stripped = re.sub(r"^(?:请输入|请选择)\s*", "", hint).rstrip(":：").strip()
                    if stripped == target_label:
                        matches.append(e)
            if len(matches) > 1 and not query_only:
                non_query = [e for e in matches if e.attrs.get("page_control") != "query"]
                if non_query:
                    matches = non_query
                if len(matches) > 1:
                    dialog_only = [
                        e for e in matches
                        if str(e.attrs.get("form_scope") or "").startswith("dialog")
                    ]
                    if dialog_only:
                        matches = dialog_only
                if len(matches) > 1 and not re.match(r"^明细第\d+行·", target_label):
                    master_only = [
                        e for e in matches
                        if not re.match(r"^明细第\d+行·", str(e.attrs.get("title") or ""))
                    ]
                    if master_only:
                        matches = master_only
            return vis_shown, matches

        def _occluded_query_guard(shown_refs, found_els) -> tuple[bool, list[str]]:
            """Reject single-hit fallthrough to a background query bar when filling an open dialog form."""
            if not (form_batch and not query_only and not then_click and found_els):
                return False, []
            if not all(
                e.attrs.get("page_control") == "query"
                and not str(e.attrs.get("form_scope") or "").startswith("dialog")
                for e in found_els
            ):
                return False, []
            return self._visible_dialog_form_controls(s.obs, shown_refs)

        if (
            form_batch
            and then_highlight
            and not then_click
            and not query_only
            and not batch_added_lines
            and policy_turn is not None
            and locate is None
        ):
            all_noop = True
            shared_fk = None
            first_pre_el = None
            for item in fields:
                lbl = str(item.get("label", "")).strip().rstrip(":：").strip()
                val = str(item.get("value", ""))
                if not lbl or lbl in _PAGING:
                    all_noop = False
                    break
                _, pre_found = _visible_named(lbl)
                if len(pre_found) != 1:
                    all_noop = False
                    break
                pre_el = pre_found[0]
                if first_pre_el is None:
                    first_pre_el = pre_el
                if _is_restricted_control(pre_el) or (
                    _control_kind(pre_el) == "〔日期〕"
                    and (_date_pair(pre_el, s.obs.elements) or re.search(r"[~～至到]", val))
                ):
                    all_noop = False
                    break
                fk = _form_baseline_key(pre_el)
                if fk is None or (shared_fk is not None and fk != shared_fk) or not _is_noop_update_form(policy_turn, pre_el):
                    all_noop = False
                    break
                shared_fk = fk
                pre_text = _native_input_text(pre_el, val)
                pre_kind = _control_kind(pre_el)
                if (
                    pre_el.role == "switch"
                    and str(pre_el.attrs.get("form_scope", "")).startswith("dialog")
                    and not (pre_el.attrs.get("row_id") or pre_el.attrs.get("record_id") or pre_el.attrs.get("record_table"))
                ):
                    norm_sw = pre_text.strip().casefold()
                    if norm_sw in {"true", "1", "on", "yes", "是", "开", "开启", "启用", "打开", "勾选"}:
                        desired_sw = True
                    elif norm_sw in {"false", "0", "off", "no", "否", "关", "关闭", "停用", "取消"}:
                        desired_sw = False
                    else:
                        all_noop = False
                        break
                    cur_sw = (pre_el.attrs.get("aria-checked") or pre_el.attrs.get("value") or "").strip().lower() == "true"
                    if desired_sw != cur_sw:
                        all_noop = False
                        break
                elif pre_kind in ("〔下拉〕", "〔单选〕") and val.strip():
                    wanted_val = self._choice_label(s, pre_el, pre_text)
                    if not value_matches(pre_el, wanted_val):
                        all_noop = False
                        break
                elif not value_matches(pre_el, pre_text):
                    all_noop = False
                    break
            if all_noop and shared_fk is not None:
                self._clear_noop_form_state(policy_turn, first_pre_el)
                return LoopToolResult(
                    "编辑表单中本次要求的字段在打开时就已经是目标值，没有任何实际改动，无需重复填写或提交（未标出提交按钮）。"
                    "请直接告知用户当前记录已处于目标状态，勿重复保存。",
                    kind="page",
                    state="refused",
                    dispatch="not_dispatched",
                    error_code="noop_form_already_matches",
                )

        for field_idx, item in enumerate(fields):
            label, value = str(item.get("label", "")).strip().rstrip(":：").strip(), str(item.get("value", ""))
            if label in _PAGING:
                paging = self._paging(s, _PAGING[label], label, value)
                said.append(paging.feedback)
                incomplete = incomplete or paging.state != "completed"
                if paging.state != "completed":
                    failure = failure or paging
                else:
                    paging_targets.append(("page_size" if _PAGING[label] == "page_size" else "page",
                                           str(int(value.strip().rstrip("条页").strip()))))
                paging_commands.append(paging.completion_command)
                if s.terminal_reason:
                    return LoopToolResult("操作没有完成。", kind="page", state="unverified")
                continue
            if locate is not None:
                missing = locate(s, label)
                if missing:
                    return missing
            shown, found = _visible_named(label)
            if not found and (query_only or bool(then_click)) and not expanded_filters:
                expanded_filters = True
                expand_tokens = ("展开", "更多", "高级筛选", "更多筛选", "展开筛选", "更多条件", "高级搜索")
                expand_btns = [
                    e for e in s.obs.elements
                    if e.ref[1:] in shown
                    and e.tag in {"button", "a"}
                    and re.sub(r"\s+", "", str(e.name or e.attrs.get("title") or "")) in expand_tokens
                ]
                if len(expand_btns) == 1 and self._act(s, "click", {"ref": expand_btns[0].ref}) is None:
                    self._settled(s, waits=2)
                    shown, found = _visible_named(label)
            if not found:
                incomplete = True
                batch_rejected[label] = "missing_control"
                said.append(f"{label}：屏幕上没有这个字段（先 scroll 让它出现，或核对字段名）")
                continue
            blocked_query, dialog_labels = _occluded_query_guard(shown, found)
            if blocked_query:
                incomplete = True
                batch_rejected[label] = "occluded_query_control"
                hint = ("；当前弹窗内可用字段：" + "、".join(dialog_labels[:12])) if dialog_labels else ""
                said.append(f"{label}：当前打开的弹窗内没有这个字段（不能穿透弹窗去填背后列表的筛选栏{hint}）")
                continue
            kind = _control_kind(found[0])
            anchor = found[0]
            restricted_kind = _is_restricted_control(anchor)
            if restricted_kind:
                incomplete = True
                if label not in batch_restricted:
                    batch_restricted.append(label)
                batch_rejected[label] = f"restricted_{restricted_kind}"
                said.append(f"{label}：属于受限控件（{restricted_kind}），不能由助手自动填入，请由用户手动填写")
                continue
            pair = _date_pair(anchor, s.obs.elements)
            if kind == "〔日期〕" and (pair or re.search(r"[~～至到]", value)):
                if not pair or any(e.ref[1:] not in shown for e in pair) or any(e not in pair for e in found):
                    incomplete = True
                    batch_rejected[label] = "missing_date_range"
                    said.append(f"{label}：屏幕上没有唯一的日期范围两个框（先 scroll 让它们出现，或核对字段名）")
                    continue
                ends = [part.strip() for part in re.split(r"\s*(?:~|～|至|到)\s*", value)]
                if len(ends) != 2 or not all(ends):
                    incomplete = True
                    batch_rejected[label] = "invalid_date_range"
                    said.append(f"{label}：这是日期范围，值写成“开始 ~ 结束”")
                    continue
                steps = list(zip(pair, ends))
                batch_previous.setdefault(
                    label,
                    " ~ ".join(str(e.attrs.get("value") or "") for e in pair).strip(" ~"),
                )
            else:
                if len(found) != 1:
                    incomplete = True
                    batch_rejected[label] = "ambiguous_control"
                    said.append(f"{label}：屏幕上有多个同名字段，尚未填写")
                    continue
                steps = [(found[0], value)]
                batch_previous.setdefault(
                    label,
                    str(found[0].attrs.get("selected_option")
                        if found[0].attrs.get("selected_option") is not None
                        else found[0].attrs.get("value") or ""),
                )
            failed = ""
            dispatched_any = False
            already_matched_switch = False
            for at, (element, text) in enumerate(steps):
                if pair:
                    current = _date_pair(anchor, s.obs.elements)
                    lines, _hints = _page_lines(s.obs)
                    visible = {m.group(2) for line in lines if (m := _DEPTH.match(line))}
                    if not current or any(e.ref[1:] not in visible for e in current):
                        failed = LoopToolResult("日期范围控件已变化，请根据最新观察重新填写",
                                                kind="page", state="refused", error_code="stale_binding")
                        break
                    element = current[at]
                text = _native_input_text(element, text)
                is_dialog_switch = (
                    element.role == "switch"
                    and str(element.attrs.get("form_scope", "")).startswith("dialog")
                    and not (element.attrs.get("row_id") or element.attrs.get("record_id") or element.attrs.get("record_table"))
                )
                if is_dialog_switch:
                    norm_sw = text.strip().casefold()
                    if norm_sw in {"true", "1", "on", "yes", "是", "开", "开启", "启用", "打开", "勾选"}:
                        desired_sw = True
                    elif norm_sw in {"false", "0", "off", "no", "否", "关", "关闭", "停用", "取消"}:
                        desired_sw = False
                    else:
                        failed = LoopToolResult(f"{label}：开关值请写开启/关闭", kind="page",
                                                state="refused", error_code="invalid_arguments")
                        break
                    cur_sw = (element.attrs.get("aria-checked") or element.attrs.get("value") or "").strip().lower() == "true"
                    if desired_sw != cur_sw:
                        failed = self._act(s, "click", {"ref": element.ref})
                        if failed or s.terminal_reason:
                            break
                        dispatched_any = True
                        if policy_turn is not None:
                            if (fk := _form_baseline_key(element)) is not None:
                                policy_turn.setdefault("form_changed_keys", set()).add(fk)
                    else:
                        already_matched_switch = True
                    switch_touched = True
                    switch_scope = switch_scope or str(element.attrs.get("form_scope") or "")
                    if not pair and desired_sw != cur_sw:
                        self._settled(s, waits=2)
                    continue
                if kind in ("〔下拉〕", "〔单选〕") and text.strip():
                    text = self._choice_label(s, element, text)
                    if _unavailable_already_matches(element, text):
                        continue
                    step_changed = not value_matches(element, text)
                    failed = (choose or self._select)(s, element, text)
                else:
                    if _unavailable_already_matches(element, text):
                        continue
                    step_changed = not value_matches(element, text)
                    commit = False if (pair and at == 0) else _commits(element, s.obs.elements)
                    failed = self._act(s, "fill", {"ref": element.ref, "value": text, "commit": commit})
                if failed or s.terminal_reason:
                    break
                dispatched_any = True
                if step_changed and policy_turn is not None:
                    if (fk := _form_baseline_key(element)) is not None:
                        policy_turn.setdefault("form_changed_keys", set()).add(fk)
                if not pair:
                    expected.append((field_identity(element), text))
                if pair and at == 0:
                    continue
                coalesce_plain = False
                if kind == "" and not pair and field_idx + 1 < len(fields):
                    nxt_label = str(fields[field_idx + 1].get("label", "")).strip().rstrip(":：").strip()
                    if nxt_label and nxt_label not in _PAGING:
                        _, nxt_found = _visible_named(nxt_label)
                        if (len(nxt_found) == 1 and _control_kind(nxt_found[0]) == ""
                                and not _date_pair(nxt_found[0], s.obs.elements)):
                            coalesce_plain = True
                if not coalesce_plain:
                    last_rcpt = getattr(self, "_last_action_receipt", None)
                    if not (kind in ("〔下拉〕", "〔单选〕") and _is_settled_action_receipt("select", last_rcpt, latest_obs=s.obs)):
                        self._settled(s, waits=2)
                if pair and at == 1:
                    committed = _date_pair(anchor, s.obs.elements)
                    if committed:
                        for el_i, end_text, suffix in (
                            (committed[0], ends[0], " 00:00:00"),
                            (committed[1], ends[1], " 23:59:59"),
                        ):
                            obs_val = str(el_i.attrs.get("value") or "")
                            val = obs_val if obs_val in {end_text, end_text + suffix} else end_text
                            expected.append((field_identity(el_i), val))
                    else:
                        expected.append((field_identity(element), text))
            if s.terminal_reason:
                detail = "；".join(said)
                detail += ("；" if detail else "") + f"{label}：" + (
                    failed.feedback if failed else "本次处理已停止，当前字段结果未确认。")
                detail = detail[:3500] + " 后续字段未继续处理，没有点击提交按钮，请核对当前草稿。"
                return (replace(failed, feedback=detail,
                                terminal_answer=detail if failed.terminal_answer else "") if failed else LoopToolResult(
                    detail, kind="page", state="unverified", dispatch="uncertain", error_code="interrupted"))
            if failed:
                any_form_dispatched = any_form_dispatched or dispatched_any
                incomplete = True
                failure = failure or failed
                batch_rejected[label] = failed.error_code or "rejected"
                said.append(f"{label}：{failed.feedback}")
            else:
                any_form_dispatched = any_form_dispatched or dispatched_any
                if not dispatched_any:
                    batch_applied[label] = value
                    said.append(
                        f"{label}：已是「{value}」（目标状态，无需切换）"
                        if already_matched_switch
                        else f"{label}：已是「{value}」（只读/禁用字段，保持原值）"
                    )
                else:
                    batch_applied[label] = value
                    turn["touched"].append((label, value))
                    turn["trace"].append(f"fill_fields[{label}]({json.dumps(value, ensure_ascii=False)[:60]})")
                    said.append(f"{label}：已{'选' if kind in ('〔下拉〕', '〔单选〕') else '填'}")
        _merge_field_outcomes(
            turn,
            applied=batch_applied,
            rejected=batch_rejected,
            previous=batch_previous,
            restricted=batch_restricted,
        )
        if policy_turn is not None:
            _merge_field_outcomes(
                policy_turn,
                applied=batch_applied,
                rejected=batch_rejected,
                previous=batch_previous,
                restricted=batch_restricted,
            )
        wanted = re.sub(r"\s+", "", then_click or "")
        if wanted and not incomplete and not failure:
            if locate is not None:
                missing = locate(s, then_click, button=True)
                if missing:
                    return missing
            lines, _hints = _page_lines(s.obs)
            shown = {m.group(2) for line in lines if (m := _DEPTH.match(line))}
            buttons = [e for e in s.obs.elements if e.ref[1:] in shown and e.tag == "button"
                       and re.sub(r"\s+", "", e.name) == wanted
                       and (not query_only or e.attrs.get("page_control") == "query")]
            if len(buttons) != 1:
                incomplete = True
                said.append(f"没有找到“{then_click}”按钮，没有点")
            else:
                result = self._act(s, "click", {"ref": buttons[0].ref}, complete_query=True)
                if result.completion_command:
                    self._settled(s)
                    return replace(result, feedback="；".join(said) + "；" + result.feedback)
                failed = result
                incomplete = incomplete or bool(failed)
                failure = failure or failed
                said.append(failed.feedback if failed else f"已点“{then_click}”")
        text = "；".join(said) + "。"
        if form_batch and not query_only and expected and not then_click and not incomplete and not failure:
            self.form_fill = {"before": before, "expected": list(expected)}
        if then_highlight and not then_click and not incomplete and not failure:
            if policy_turn is None:
                return LoopToolResult(text + "程序没有本轮状态可核对，不标出提交按钮。",
                                      kind="page", state="refused", error_code="turn_state_missing")
            if policy_turn.get("submit_handoff_blocked"):
                return LoopToolResult(text + "提交已被拒绝，不标出提交按钮。", kind="page",
                                      state="refused", error_code=str(policy_turn["submit_handoff_blocked"]))
            target_scope = expected[0][0][0] if expected else switch_scope
            submit_candidates = [
                e for e in s.obs.elements
                if e.role == "button"
                and _business_scope(e.attrs.get("form_scope"))
                and e.attrs.get("picker_confirm") != "true"
                and plain(e.name) == plain(then_highlight)
                and (not target_scope or e.attrs.get("form_scope") == target_scope)
            ]
            drop_anchor = submit_candidates[0] if submit_candidates else next(
                (e for e in s.obs.elements if _business_scope(e.attrs.get("form_scope"))
                 and e.attrs.get("page_control") != "query"),
                None,
            )
            guard_refusal = self._pre_handoff_refusal(s, policy_turn, drop_anchor, request_text=ctx.current_request)
            if guard_refusal is not None:
                return replace(guard_refusal, feedback=text + guard_refusal.feedback)
            if _is_noop_update_form(policy_turn, drop_anchor):
                self._clear_noop_form_state(policy_turn, drop_anchor)
                return LoopToolResult(
                    text
                    + "编辑表单中本次要求的字段在打开时就已经是目标值，没有任何实际改动，无需重复提交（未标出提交按钮）。"
                    + "请直接告知用户当前记录已处于目标状态，勿重复保存。",
                    kind="page",
                    state="refused",
                    dispatch="acknowledged" if any_form_dispatched else "not_dispatched",
                    error_code="noop_form_already_matches",
                )
            if not expected and switch_touched:
                if len(submit_candidates) != 1:
                    return LoopToolResult(text + f"未找到唯一的“{then_highlight}”按钮，尚未交接；请核对当前表单。",
                                          kind="page", state="unverified", error_code="unverified")
                btn = submit_candidates[0]
                blocked_form = unrestorable_form(
                    policy_turn.get("unrestorable_forms"),
                    btn.attrs.get("form_scope"),
                    (btn.attrs.get("form_lifetime"), btn.attrs.get("form_instance")),
                )
                if blocked_form is not None:
                    return replace(opening_changes_refusal(blocked_form),
                                   feedback=text + opening_changes_refusal(blocked_form).feedback)
                failed = self._act(s, "highlight", {"ref": btn.ref, "epoch": s.obs.epoch})
                if not failed:
                    marked_lbl = btn.name.splitlines()[0][:60] if btn.name else "(控件)"
                    turn["marked"] = marked_lbl
                    turn["verified_switch_handoff"] = marked_lbl
                    turn.pop("marked_form_scope", None)
                    s.audit("page_handoff_ready", observation_epoch=s.obs.epoch, submitted=False, persisted=False)
                    handoff_facts = build_handoff_facts(policy_turn or turn, s.obs)
                    if handoff_facts is not None:
                        turn["handoff_facts"] = handoff_facts
                        policy_turn["handoff_facts"] = handoff_facts
                    return LoopToolResult(text + f"已标出提交按钮「{marked_lbl}」（尚未提交）。",
                                          kind="page", dispatch="acknowledged", marked=marked_lbl)
                return replace(failed, feedback=text + failed.feedback)
            from ..writes.draft_readback import product_price_readback
            expected = product_price_readback(s, before, expected, self.goal_port.data)
            result = handoff_draft(s, before, expected, then_highlight,
                                   blocked=policy_turn.get("unrestorable_forms"))
            if result.marked:
                turn["marked"] = result.marked
                turn.pop("handoff_unverified_feedback", None)
                handoff_facts = build_handoff_facts(policy_turn or turn, s.obs)
                if handoff_facts is not None:
                    turn["handoff_facts"] = handoff_facts
                    policy_turn["handoff_facts"] = handoff_facts
            elif result.state == "unverified":
                turn["handoff_unverified_feedback"] = result.feedback
            return replace(result, feedback=text + result.feedback)
        if (not incomplete and not failure and not then_click and not then_highlight
                and len(paging_commands) == len(fields) and all(paging_commands)):
            read = s.obs.page_read or {}
            if all(str(read.get(key)) == value for key, value in paging_targets):
                return LoopToolResult(text, kind="page", completion_command=paging_commands[-1])
            return LoopToolResult(text + "最后一次分页使前面的要求发生变化，请核对当前页码和每页条数。",
                                  kind="page", state="unverified")
        return (replace(failure, feedback=text) if failure else
                LoopToolResult(text, kind="page", state="unverified" if incomplete else "completed"))

