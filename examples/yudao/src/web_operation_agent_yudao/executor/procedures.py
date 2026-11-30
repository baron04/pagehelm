"""Application knowledge and bounded page procedures for YudaoTurnExecutor."""
from __future__ import annotations

from collections.abc import MutableMapping
import contextlib
from dataclasses import replace
import hashlib
import json
import re
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from web_operation_agent.business.errors import (
    BusinessToolIdentityError,
    BusinessToolPermissionError,
    BusinessToolUnavailableError,
)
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

from web_operation_agent.execution.turn_tables import _strip_comments
from ..reads import bound_data_reads
from ..reads.api_content import fenced, redacted
from ..reads.record_access import contact_can_edit, customer_can_edit
from ..reads.turn_tables import TurnReadError, date_range
from ..writes.live_forms import SUBMIT_WORDS, observed_radio_choices, plain
from ..writes.write_intent import WriteIntent, classify_write_intent
from .actor_knowledge import ActorKnowledge, QueryParametersError
from .page_prompts import (
    VERIFY_SYSTEM,
    VERIFY_WRITES,
    SlimTurnContext,
    _DEPTH,
    _FORM_BATCH_FIELDS,
    _LINE,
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
    _fields,
    _lines,
    _list_scroll_region,
    _name_parts,
    _native_input_text,
    _of_kind,
    _own_list_facts,
    _own_list_path,
    _page_lines,
    _precomputed_dates,
    _record_handoff_control,
    _record_page,
    _scroll_anchor,
    _shown,
    _unavailable_already_matches,
    conventions_text,
    page_text,
)

_SCOPE = re.compile(r"(?:form|dialog|dialog_labelledby|dialog_describedby):")
_FMS_DUAL_MONTH_TRIGGER = re.compile(
    r"凭证|账套|会计期间?|科目余额|总账|明细账|资产负债表|利润表|现金流量表|结账|期初|损益|试算|fms"
)
_VALIDITY_COL_RE = re.compile(r"\b(valid(?:Start|End)?Time|expire(?:d|ation)?Time|invalidTime)\b", re.I)
_VALIDITY_PROMPT_CUE_RE = re.compile(r"有效期|过期|失效|到期|截止|时间窗|生效|有效期内|已过|未过|时间范围")
_SQL_WHERE_CLAUSE_RE = re.compile(
    r"\bWHERE\b([\s\S]*?)(?=\bGROUP\s+BY\b|\bORDER\s+BY\b|\bHAVING\b|\bLIMIT\b|\bUNION\b|\)|$)",
    re.I,
)
_SQL_AGG_RE = re.compile(r"\b(?:COUNT|SUM|AVG|TOTAL)\s*\(|\bGROUP\s+BY\b", re.I)
_SQL_EXTREMUM_RE = re.compile(r"\bORDER\s+BY\b[\s\S]*\bLIMIT\s+\d+|\b(?:MAX|MIN)\s*\(", re.I)
_OVERALL_EXTREMUM_CUE_RE = re.compile(r"全部.{0,6}(?:最|排|单)|所有.{0,6}(?:最|排|单)|整体.{0,6}(?:最|排|单)")


def _kind_grounded_in_requests(kind: str, current_request: str, earlier_requests: tuple[str, ...] = ()) -> bool:
    """Return whether a `find_record(kind=...)` filter is grounded in user request text."""
    clean_kind = str(kind or "").strip()
    if not clean_kind:
        return True
    combined = " ".join(part for part in (*(earlier_requests or ()), current_request or "") if part).strip()
    if not combined:
        return True
    combined_cf = combined.casefold()
    if clean_kind.casefold() in combined_cf:
        return True
    tokens = re.findall(r"[\u4e00-\u9fff]{2,}|[a-z0-9]{2,}", clean_kind.casefold())
    return any(tok in combined_cf for tok in tokens)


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


def _norm_api_path(raw: object) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    return txt if txt.startswith("/admin-api/") else "/admin-api/" + txt.lstrip("/")


def _norm_filter_scalar(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    txt = str(value if value is not None else "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}\s+(?:00:00:00|23:59:59)", txt):
        return txt[:10]
    return txt


def _normalized_query_filters(params: dict | None) -> dict[str, tuple[str, ...]]:
    """Canonicalize query parameters across page_query string indices and JSON lists/scalars."""
    indexed: dict[str, list[tuple[int, str]]] = {}
    out: dict[str, tuple[str, ...]] = {}
    for k, v in (params or {}).items():
        if not isinstance(k, str) or k in {"pageNo", "pageSize"} or v in (None, "", [], ()):
            continue
        m_idx = re.fullmatch(r"([A-Za-z][A-Za-z0-9_]*)\[(\d+)\]", k)
        if m_idx:
            base, idx = m_idx.group(1), int(m_idx.group(2))
            indexed.setdefault(base, []).append((idx, _norm_filter_scalar(v)))
        elif isinstance(v, (list, tuple)):
            vals = tuple(_norm_filter_scalar(item) for item in v if item not in (None, ""))
            if vals:
                out[k] = vals
        else:
            val = _norm_filter_scalar(v)
            if val:
                out[k] = (val,)
    for base, items in indexed.items():
        items.sort(key=lambda pair: pair[0])
        out[base] = tuple(val for _idx, val in items if val)
    return out


def _outer_where_text(clean_sql: str) -> str:
    """Extract the top-level (depth 0) WHERE clause from `clean_sql`, ignoring CTEs/subqueries."""
    out: list[str] = []
    depth = 0
    i, n = 0, len(clean_sql)
    while i < n:
        ch = clean_sql[i]
        if ch in "'\"`":
            j = i + 1
            while j < n and (clean_sql[j] != ch or (j + 1 < n and clean_sql[j + 1] == ch)):
                j += 2 if (j + 1 < n and clean_sql[j] == ch and clean_sql[j + 1] == ch) else 1
            if depth == 0:
                out.append(clean_sql[i:j + 1])
            i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(ch)
        i += 1
    top_sql = "".join(out)
    m = _SQL_WHERE_CLAUSE_RE.search(top_sql)
    return m.group(1) if m else ""


def _found_candidate_pairs(found: list) -> list[tuple[str, object]]:
    pairs: list[tuple[str, object]] = []
    for item in found or ():
        if isinstance(item, tuple) and len(item) == 2:
            ent_slug, val = item
            if ent_slug:
                pairs.append((ent_slug, val))
            pairs.append(("", val))
        else:
            pairs.append(("", item))
    return pairs


def _attach_fms_dual_month_receipt(store, note: str, vals: tuple[str, ...], *, policy_turn=None) -> str:
    bucket = getattr(store, "precomputed_date_values", None)
    if bucket is None:
        bucket = []
        store.precomputed_date_values = bucket
    for val in vals:
        if val and val not in bucket:
            bucket.append(val)
        if policy_turn is not None and val:
            note_receipt(policy_turn, "", val)
    ref = store.issue_receipt()
    return f"{note}（回执 {ref}）"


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


def _draft_only_request(text: str) -> bool:
    """A current-turn request to prepare a form without a persistent write."""
    return classify_write_intent(text).mode == "draft"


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
    return any(word in text for word in aliases.get(label, (label,)))


def _value_mentioned_in_request(value: str, compact_request: str) -> bool:
    """Match an entered field value against the user's request, including common date notations."""
    compact_val = re.sub(r"\s+", "", value or "")
    if not compact_val:
        return False
    if compact_val in compact_request:
        return True
    date_m = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:$|T|\s)", value.strip())
    if date_m:
        y, mo, d = int(date_m.group(1)), int(date_m.group(2)), int(date_m.group(3))
        variants = (
            f"{y}年{mo}月{d}日",
            f"{y}年{mo:02d}月{d:02d}日",
            f"{mo}月{d}日",
            f"{mo:02d}月{d:02d}日",
            f"{y}/{mo}/{d}",
            f"{y}/{mo:02d}/{d:02d}",
        )
        if any(v in compact_request for v in variants):
            return True
    return False


def _unrequested_draft_fields(
    fields: list[dict],
    current: str,
    earlier: tuple[str, ...] | list[str],
    *,
    other_labels: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """Reject extra draft fields before any page action, using only the person's words."""
    current = re.sub(r"\s+", "", current)
    history = re.sub(r"\s+", "", " ".join(earlier))
    items = [(str(item.get("label", "")).strip().rstrip(":：").strip(), str(item.get("value", ""))) for item in fields]
    labels = {label for label, _ in items if label and label not in _PAGING} | {label for label in other_labels if label}
    named_now = {label for label in labels if _draft_field_named(label, current, labels=labels)}
    return [
        label for label, value in items
        if label in labels and label not in named_now
        and not _value_mentioned_in_request(value, current)
        and (named_now or not _draft_field_named(label, history, labels=labels))
    ]


def _new_form_draft_request(text: str) -> bool:
    """Distinguish a new draft from editing an existing record in this turn."""
    return _draft_only_request(text) and not re.search(r"编辑|修改|已有|原值|当前值|改成|改为", text)


def _is_settled_action_receipt(action: str, receipt, *, expected_path: str = "") -> bool:
    if action not in {"click", "select", "goto"} or receipt is None or not getattr(receipt, "ok", False):
        return False
    obs = getattr(receipt, "observation", None)
    summary = getattr(receipt, "observation_summary", None)
    if obs is None or getattr(obs, "render_state", "") != "ready" or not isinstance(summary, dict) or not summary:
        return False
    if expected_path:
        return urlsplit(obs.url).path == expected_path and getattr(obs, "page_route", "") == expected_path
    return True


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


class YudaoProceduresBase:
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
    def _settled(self, s, *, path: str = "", waits: int = 8) -> str:
        """Let the page finish what the last step started before it is read again."""
        looks, last = 0, None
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
            arrived = not path or (urlsplit(obs.url).path == path and obs.page_route == path)
            if arrived and obs.render_state == "blocked":
                return "blocked"
            ready = arrived and obs.render_state != "pending" and (not path or obs.render_state == "ready")
            if ready:
                shown = _shown(obs)
                if shown == last:
                    return "still"
                if looks == _STILL_LOOKS:
                    return "moving"
                looks, last = looks + 1, shown
            else:
                looks, last = 0, None
            if s.page.execute("wait_for", {"ms": _LOOK_MS if ready else _PENDING_MS}).state != "completed":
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
            if getattr(receipt, "observation", None) is not None and not isinstance(getattr(type(s), "obs", None), property):
                s.obs = receipt.observation
            if policy_turn is not None:
                if isinstance(getattr(receipt, "observation_summary", None), dict) and receipt.observation_summary:
                    policy_turn["last_observation_summary"] = dict(receipt.observation_summary)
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
                    getattr(receipt, "observation_summary", None),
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
        s.progress(facts)

    def _tool(self, s, name: str, args: dict, turn: dict) -> LoopToolResult:
        know = self.knowledge
        ctx = self._ctx()
        policy_turn = ctx.executor_turn
        table_context = ctx.turn_tables
        if name in _TABLE_TOOLS and table_context is not None:
            store, today, zone = table_context
            try:
                if name == "tables":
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
                    data = store.query(args["query"], preserve_default_order=not ctx.explicit_sort)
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
            writes_on = self._writes_active(getattr(s, "operation", None))
            docs, source, ui = self._compiled_catalog_inputs()
            return LoopToolResult(
                "已激活业务域契约（保留本轮已读数据）：\n"
                + format_domain_contract(
                    pack,
                    writes_enabled=writes_on,
                    prompt=ctx.current_request or "",
                    docs=docs,
                    source=source,
                    ui=ui,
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
            return LoopToolResult(
                text,
                kind="read",
                answer_targets=tuple(targets),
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
            return LoopToolResult(text, kind="read", state="completed" if know.last_read else "refused",
                                  query_answer=getattr(know, "last_query_answer", None)
                                  if "summary" in args else None,
                                  read_key=called_path if know.last_read else "",
                                  read_count=know.last_read["count"] if know.last_read else None)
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
            failed = self._act(s, "goto", {"url": self.application.descriptor.origin + path}, navigating=True)
            if failed:
                return failed
            goto_receipt = getattr(self, "_last_action_receipt", None)
            if _is_settled_action_receipt("goto", goto_receipt, expected_path=path):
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
            summary_note = _format_observation_summary(getattr(goto_receipt, "observation_summary", None), handoffs)
            opening = str(args.get("open", "")).strip()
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
                if not _is_settled_action_receipt("click", open_receipt):
                    self._settled(s)
                open_note = _format_observation_summary(getattr(open_receipt, "observation_summary", None), handoffs)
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
                if not _is_settled_action_receipt("click", click_receipt):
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
                summary_note = _format_observation_summary(getattr(click_receipt, "observation_summary", None), handoffs)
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
            if (isinstance(intent, WriteIntent) and intent.mode == "draft"
                    and _business_scope(scope)
                    and element.attrs.get("page_control") != "query"):
                unrequested = _unrequested_draft_fields(
                    [{"label": label, "value": value}],
                    ctx.current_request, ctx.earlier_requests,
                    other_labels=[str(e.attrs.get("field_label") or "") for e in s.obs.elements
                                  if e.attrs.get("form_scope") == scope])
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
                if not (name == "select" and _is_settled_action_receipt("select", act_receipt)):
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
                summary_note = _format_observation_summary(getattr(act_receipt, "observation_summary", None), handoffs)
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
                        handoff_facts = build_handoff_facts(policy_turn or turn, s.obs)
                        if handoff_facts is not None:
                            turn["handoff_facts"] = handoff_facts
                            policy_turn["handoff_facts"] = handoff_facts
                    return result
            request = ctx.current_request
            earlier_reqs = tuple(getattr(ctx, "earlier_requests", None) or ())
            needs_target = _record_handoff_control(element)
            if needs_target and s.obs.record_route == urlsplit(s.obs.url).path:
                try:
                    detail_target = self._detail_handoff_target(s, request, earlier_requests=earlier_reqs)
                except TypeError:
                    detail_target = self._detail_handoff_target(s, request)
            else:
                detail_target = False
            status_target = element.role == "switch" and self._user_status_target(s, element, request)
            if needs_target and not detail_target and not status_target:
                try:
                    list_target = self._list_handoff_target(s, element, request, earlier_requests=earlier_reqs)
                except TypeError:
                    list_target = self._list_handoff_target(s, element, request)
            else:
                list_target = False
            if not _business_handoff_ready(s.obs, element, request, detail_target=detail_target,
                                           status_target=status_target, list_target=list_target):
                return LoopToolResult("未标出：业务按钮须在已核对用户目标的记录详情页，或先把列表筛选到已核验的唯一一行。"
                                      "请核对目标记录和按钮归属；不能在多行列表上直接交接。",
                                      kind="page", state="refused", error_code="invalid_target")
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
            unrequested = _unrequested_draft_fields(
                fields, ctx.current_request, ctx.earlier_requests,
                other_labels=[str(e.attrs.get("field_label") or "") for e in s.obs.elements
                              if _business_scope(e.attrs.get("form_scope"))
                              and e.attrs.get("page_control") != "query"])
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
                    if not (kind in ("〔下拉〕", "〔单选〕") and _is_settled_action_receipt("select", last_rcpt)):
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
                handoff_facts = build_handoff_facts(policy_turn or turn, s.obs)
                if handoff_facts is not None:
                    turn["handoff_facts"] = handoff_facts
                    policy_turn["handoff_facts"] = handoff_facts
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

    def _entity_rules(self, s, target: str, operation: str = "") -> str:
        rules_fn = (getattr(self.goal_port, "rules_index", None)
                    or getattr(getattr(self.goal_port, "data", None), "rules_index", None))
        index = rules_fn(context=s.operation) if callable(rules_fn) else self.goal_port.index(context=s.operation)
        query = (target or "").strip().casefold()
        op_filter = (operation or "").strip().casefold()
        if not query:
            return "请提供要查询的业务对象名或接口前缀。"
        scored = []
        for entity in index.entities:
            if not entity.rules:
                continue
            hay = " ".join((entity.key, entity.label, *entity.aliases)).casefold()
            if query == entity.key.casefold() or query == entity.label.casefold():
                score = 0
            elif query in hay or any(query in (r.subject or "").casefold() for r in entity.rules):
                score = 1
            else:
                continue
            scored.append((score, entity))
        if not scored and not self._writes_active(getattr(s, "operation", None)):
            if not any(e.rules for e in index.entities):
                return "当前部署未附带编译期源码规则。"
            return f"未找到与“{target}”匹配的源码规则。"
        scored.sort(key=lambda item: (item[0], item[1].key))
        lines = []
        kind_order = {"refusal": 0, "cascade": 1, "visibility": 2, "editability": 3}
        for _, entity in scored[:3]:
            rules = sorted(entity.rules, key=lambda r: (kind_order.get(r.kind, 9), r.subject, r.about))
            note = ""
            if op_filter:
                filtered = [r for r in rules if op_filter in r.about.casefold()
                            or op_filter in (r.subject or "").casefold()
                            or op_filter in r.text.casefold()]
                if filtered:
                    rules = filtered
                else:
                    note = f"（未命中操作词“{operation.strip()}”，以下展示该对象全部主要规则）"
            lines.append(f"【{entity.label}（{entity.key}）编译期源码规则】{note}")
            for rule in rules[:15]:
                subj = f" [{rule.subject}]" if rule.subject else ""
                lines.append(f"- ({rule.kind}) {rule.about}{subj}: {rule.text}")
        if self._writes_active(getattr(s, "operation", None)):
            write_lines = self._entity_compiled_write_lines(
                target,
                operation,
                matched_entities=[e.key for _, e in scored[:3]],
            )
            lines.extend(write_lines)
        if not lines:
            if not any(e.rules for e in index.entities):
                return "当前部署未附带编译期源码规则。"
            return f"未找到与“{target}”匹配的源码规则。"
        output = "\n".join(lines)
        if len(output) > 12_000:
            output = output[:11_900].rsplit("\n", 1)[0] + "\n…（其余规则已省略，请指定更具体的 target 或 operation 缩小范围）"
        return output

    def _entity_compiled_write_lines(
        self,
        target: str,
        operation: str = "",
        *,
        matched_entities: list[str] | None = None,
    ) -> list[str]:
        docs, source, ui = self._compiled_catalog_inputs()
        if not isinstance(docs, dict):
            return []
        from ..writes.convention_writes import build_yudao_write_directory, get_yudao_write_catalog
        from .domain_toolpacks import format_write_entry_line, search_write_directory

        cat = get_yudao_write_catalog(docs=docs, source=source, ui=ui)
        directory = build_yudao_write_directory(docs=docs, source=source, ui=ui)
        q = str(target or "").strip().casefold()
        matched_set = set(matched_entities or ())
        hits: list[dict] = []
        prioritized: list[dict] = []
        for entry in directory:
            ent = str(entry.get("entity") or "")
            lbl = str(entry.get("label") or "").casefold()
            rel_ents = [
                str(x).strip().strip("/").casefold()
                for x in (*(entry.get("related_entities") or ()), *(entry.get("entities") or ()))
                if str(x or "").strip()
            ]
            if q and (q == ent.casefold() or q in rel_ents):
                prioritized.append(entry)
            elif ent in matched_set or (q and (q in ent.casefold() or q in lbl or any(q in r for r in rel_ents))):
                hits.append(entry)
        hits = prioritized + [e for e in hits if e not in prioritized]
        if not hits:
            hits = search_write_directory(f"{target} {operation}".strip(), docs=docs, source=source, ui=ui, limit=4)
        if not hits:
            return []
        out = ["", "【编译写契约（API 写入优先级高于页面表单，有默认值的必填项未指明时自动补齐）】"]
        for entry in hits[:6]:
            out.append(format_write_entry_line(entry))
            ent = str(entry.get("entity") or "")
            kind = str(entry.get("kind") or "")
            if kind == "compiled_create" and ent in cat["creates"]:
                spec = cat["creates"][ent]
                if spec.defaults:
                    d_parts = [f"{d.field}={d.display or d.value or '当前账号'}" for d in spec.defaults[:10]]
                    out.append("  默认自动补齐（用户未指明可省略，自动标「（页面默认值）」上批准卡）: " + "、".join(d_parts))
                opt_names = [f"{f.name}({f.label})" if f.label else f.name for f in spec.fields if not f.required and f.name not in spec.server_computed_fields]
                if opt_names:
                    out.append("  选填字段: " + "、".join(opt_names[:16]))
            elif kind == "compiled_aggregate_update" and ent in cat["aggregates"]:
                spec = cat["aggregates"][ent]
                p_fields = [f"{f.name}({f.label})" if f.label else f.name for f in spec.fields if f.name not in spec.server_computed_fields]
                out.append("  主表 changes 可改字段: " + ("、".join(p_fields[:16]) or "无"))
                for col in spec.collections:
                    c_fields = [f"{f.name}({f.label})" if f.label else f.name for f in col.fields[:16]]
                    out.append(f"  子表 line_changes[collection='{col.name}'] ({col.label}): " + "、".join(c_fields))
        return out

    def _find_record(self, s, name: str, kind: str = "", *,
                     answer_targets: list[AnswerTarget] | None = None,
                     found_values: list | None = None,
                     preview_commits: list | None = None,
                     hub_options_out: list[dict[str, str]] | None = None) -> str:
        """Where the application has a record of this name, through the goal port."""
        ctx = self._ctx()
        if not name:
            return "请给出要找的名称。"
        scope_notes = []
        try:
            with s.measure("business"):
                context = s.operation
                index = getattr(self.goal_port, "outline_index", self.goal_port.index)(context=context)
                among = _of_kind(index, kind)
                diagnostic = getattr(self.goal_port, "records_named_diagnostics", None)
                if diagnostic:
                    hits, failures = diagnostic(name, context=context, entities=among)
                else:
                    hits = self.goal_port.records_named(name, context=context, entities=among)
                    failures = ()
                if (
                    hits
                    and among
                    and not _kind_grounded_in_requests(
                        kind, ctx.current_request or "", ctx.earlier_requests or ()
                    )
                ):
                    if diagnostic:
                        extra_hits, extra_failures = diagnostic(name, context=context, entities=None)
                    else:
                        extra_hits = self.goal_port.records_named(name, context=context, entities=None)
                        extra_failures = ()
                    seen_hit_ents = {ent for ent, _ in hits}
                    hits = tuple(hits) + tuple((ent, recs) for ent, recs in extra_hits if ent not in seen_hit_ents)
                    failures = tuple(failures) + tuple(extra_failures)
                hits = hits[:12]
                scope_notes.extend(f"{entity} 的列表读取" + ("被应用明确拒绝" if denied else "未完成")
                                   for entity, denied, _read_failed in failures)
                near, lists = [], []
                if not hits:
                    for entity in among or tuple(dict.fromkeys(p.entity for p in index.pages if p.entity)):
                        try:
                            candidates = self.knowledge.outside_actor_scope_records(entity, name)
                        except DataRefused as exc:
                            scope_notes.append(f"{entity} 的普通列表读取被应用拒绝" if exc.permission_denied
                                               else f"{entity} 的普通列表读取未完成")
                            continue
                        readable = []
                        for rid, display in candidates:
                            try:
                                row = self.knowledge.client.get("crm/customer/get", id=rid)
                            except DataRefused as exc:
                                scope_notes.append(f"{entity} 的“{display}”（编号 {rid}）详情读取"
                                                   + ("被应用明确拒绝" if exc.permission_denied else "未完成"))
                                continue
                            if isinstance(row, dict) and str(row.get("id")) == rid:
                                readable.append((rid, display, f"/crm/customer/detail/{rid}"))
                            else:
                                scope_notes.append(f"{entity} 的“{display}”（编号 {rid}）详情结果无法核实")
                        if readable:
                            hits += ((entity, tuple(readable)),)
                if not hits and among:
                    for part in _name_parts(name):
                        near += self.goal_port.records_named(part, context=context, entities=among)
                    for entity in among[:3]:
                        try:
                            if preview_commits is not None:
                                preview, preview_prepared = self.knowledge._prepare_list_preview(entity)
                                if preview_prepared is not None:
                                    preview_commits.append(preview_prepared)
                                    if "error" in preview_prepared:
                                        raise preview_prepared["error"]
                            else:
                                preview = self.knowledge.list_preview(entity)
                        except DataRefused as exc:
                            scope_notes.append(f"{entity} 的列表预览" +
                                               ("被应用明确拒绝" if exc.permission_denied else "未完成"))
                            continue
                        if preview:
                            lists.append((entity, preview))
        except DataRefused as exc:
            if exc.permission_denied or exc.read_failed:
                raise
            return f"查找失败：{redacted(str(exc)[:160], self.knowledge.handoffs)}"
        labels = {e.key: e.label for e in index.entities}
        pages = {}
        for page in index.pages:
            if page.entity:
                pages.setdefault(page.entity, page.breadcrumb or page.label)
        if not hits and among and len(name.strip()) >= 2 and not re.fullmatch(r"(?:[A-Z]{2,10})?[0-9]{4,}", name.strip()):
            if diagnostic:
                global_hits, global_failures = diagnostic(name, context=context, entities=None)
            else:
                global_hits = self.goal_port.records_named(name, context=context, entities=None)
                global_failures = ()
            global_hits = global_hits[:12]
            if global_hits:
                hits = global_hits
                scope_notes.extend(
                    f"{entity} 的列表读取" + ("被应用明确拒绝" if denied else "未完成")
                    for entity, denied, _read_failed in global_failures
                )
                global_fallback_kind = kind
            else:
                global_fallback_kind = ""
        else:
            global_fallback_kind = ""
        skipped_req_note = ""
        if not hits:
            skipped_fn = getattr(getattr(self.goal_port, "data", None), "unsearchable_required_entities", None)
            if callable(skipped_fn):
                shown_ents = among or tuple(dict.fromkeys(p.entity for p in index.pages if p.entity))
                skipped = skipped_fn(shown_ents)
                if skipped:
                    skipped_summary = "、".join(
                        f"{ent}（缺必填参数 {', '.join(reqs)}）"
                        for ent, reqs in skipped[:6]
                    )
                    extra = f"等共 {len(skipped)} 个模块" if len(skipped) > 6 else ""
                    skipped_req_note = f"\n未纳入全局名称查找的带必填上下文模块：{skipped_summary}{extra}。"
        if not hits and among:
            if scope_notes:
                return redacted("；".join(scope_notes) + "。不能凭负责范围列表的空结果判断详情权限或记录状态。" + skipped_req_note,
                                self.knowledge.handoffs)
            where = "、".join(labels.get(e, e) for e in among)
            parts = "”“".join(_name_parts(name))
            looked = f"按名称“{name}”" + (f"和它的一部分（“{parts}”）" if parts else "")
            told = [f"在名称里有“{kind}”的模块（{where}）及全局模块里，{looked}查列表，都没有名称是或包含“{name}”的记录。"]
            if near:
                names = sorted({display for _entity, records in near for _rid, display, _address in records})[:8]
                told += ["按名称的一部分查到的记录，名称与用户说的不同，不是它：", fenced("、".join(names))]
            for entity, text in lists:
                told += [f"{labels.get(entity, entity)} 的列表第一页（看现有的名称用；不用再读）：", text[:2500]]
            if _new_form_draft_request(ctx.current_request):
                told.append("这是已有记录的查找结果，不是新增草稿的可行性判断。用户本轮要先填新资料；"
                            "不要因为没有同名旧记录而拒绝。现在打开对应页面的新增表单，填入用户给出的值并交接提交。")
            else:
                told.append("以上只核对了名称，不证明原生ID或业务编号不存在；编号需用已发布接口的对应参数读取。"
                            "这些已查模块及全局索引模块均没有该名称（cannot），不要再缩短名称或换 kind 重查。")
            if skipped_req_note:
                told.append(skipped_req_note.strip())
            return redacted("\n".join(told), self.knowledge.handoffs)
        if not hits:
            if scope_notes:
                return redacted("；".join(scope_notes) + "。记录的详情状态尚未全部核实。" + skipped_req_note,
                                self.knowledge.handoffs)
            if _new_form_draft_request(ctx.current_request):
                return ("这是已有记录的查找结果；用户本轮要先填新资料，不应因为查不到旧记录而拒绝。"
                        "现在打开对应页面的新增表单，填入用户给出的值并交接提交。")
            return redacted(f"索引已涵盖的模块里，没有名称是（或以它开头的）“{name}”的记录。"
                    "这不是全部应用模块的不存在证明，也未核对原生ID或业务编号；不要缩短名称反复做全局查找。"
                    "下面只是按文字检索的接口候选，不是记录事实。用户给的是确切名称时，选最贴合对象的模块按名称查一次，"
                    "该模块成功完整读取且无匹配后，立即 cannot 并说明查过的范围，不要再换关键词重查、读无条件列表或打开列表来确认。不存在的记录无需打开页面；不要穷举其它模块或点击不同名称的记录。"
                    + skipped_req_note + "\n"
                    + self.knowledge.search_api(name), self.knowledge.handoffs)
        from .page_module_context import prioritize_find_record_hits

        hits, primary_hits, module_banner, hub_options = prioritize_find_record_hits(
            hits,
            name=name,
            obs_or_route=getattr(s, "obs", None),
            prompt=ctx.current_request or "",
            earlier_requests=ctx.earlier_requests or (),
            turn_targets=getattr(self.knowledge, "turn_targets", None),
            labels=labels,
        )
        if hub_options_out is not None and hub_options:
            hub_options_out.extend(hub_options[:4])
        told, lists, several = [], [], False
        for entity, records in hits:
            if found_values is not None:
                slug = str(entity or "").strip("/")
                found_values += [(slug, value) for rid, display, _address in records
                                 for value in (rid, display) if value]
            page = pages.get(entity, "")
            path = self.knowledge.page_path(page) if page else ""
            status_hint = ""
            codes = self.knowledge._names(f"{entity.strip('/')}/page") or self.knowledge._names(f"{entity.strip('/')}/list")
            for skey in ("status", "state", "auditStatus", "bizType", "type"):
                smap = codes.get(skey)
                if isinstance(smap, dict) and smap:
                    labels_list = list(dict.fromkeys(str(v) for v in smap.values() if v))[:8]
                    if labels_list:
                        status_hint = f"；{skey}字典：{'/'.join(labels_list)}"
                        break
            head = f"{labels.get(entity, entity)}（{entity}；页面：{page or '无'}{' ' + path if path else ''}{status_hint}）"
            if len(records) == 1:
                rid, display, address = records[0]
                told.append(f"{head}：{display}（编号 {rid}）" + (f"；这条记录的详情页 {address}" if _record_page(address, rid, path) else ""))
            else:
                several = True
                told.append(f"{head}：有 {len(records)} 条可能是它（同名或名称相近）：")
                told += [f"    {display}（编号 {rid}" + (f"；详情页 {address}" if _record_page(address, rid, path) else "") + "）"
                         for rid, display, address in records]
            api = self.knowledge.list_api(entity)
            if api and api not in lists:
                lists.append(api)
        intro = (
            f"在名称包含“{global_fallback_kind}”的模块中未找到“{name}”，已自动扩大为全局检索并在以下模块命中（模块；页面：记录名称）："
            if global_fallback_kind else
            "找到的记录（模块；页面：记录名称）："
        )
        out = ([module_banner] if module_banner else []) + [intro, fenced(redacted("\n".join(told), self.knowledge.handoffs))]
        if hub_options:
            opt_preview = "；".join(o["label"] for o in hub_options[:4])
            out.append(f"可供 need_input 点选的跨模块候选（2~4项）：{opt_preview}")
        if several:
            out.append(
                "同一个模块里有几条可能是它：用户要的是其中一条时，不要自己挑，用 need_input"
                "（调用 finish(status='need_input', answer=..., options=[...])，在 options 提供 2 到 4 个候选"
                " {id, label, prompt}，标明名称和编号）让用户选。"
            )
        if lists:
            out += ["这些模块的列表接口：", *("    " + api.replace("\n", "\n    ") for api in lists)]
        if scope_notes:
            out.append("另有未查完的模块：" + "；".join(scope_notes))
        target_pool = primary_hits if (primary_hits and len(primary_hits) == 1 and len(primary_hits[0][1]) == 1) else (
            hits if (len(hits) == 1 and len(hits[0][1]) == 1) else ()
        )
        if answer_targets is not None and target_pool:
            entity, records = target_pool[0]
            rid, display, address = records[0]
            page = pages.get(entity, "")
            list_path = self.knowledge.page_path(page) if page else ""
            data = getattr(self.goal_port, "data", None)
            if data is not None and _record_page(address, rid, list_path):
                try:
                    bound = self._bound_reads(data, s.operation, s.page.checkpoint)
                    row = bound.read(entity, rid, ())
                    current_address = bound.record_address(entity, rid)
                    if (row.id == rid and row.display and row.display in display
                            and _record_page(current_address, rid, list_path)):
                        answer_targets.append(AnswerTarget("record", current_address, display, f"{entity}:{rid}"))
                except (DataRefused, BusinessToolPermissionError, BusinessToolUnavailableError, ValueError):
                    pass
        return "\n".join(out)

    def verification_messages(self, prompt, answer, turn, obs, history):
        ctx = self._ctx()
        said = re.sub(r"[\s,，。.：:]", "", " ".join(history))
        stray = [f"{label}←{value}" for label, value in turn["touched"]
                 if value and re.sub(r"[\s,，。.：:]", "", value) not in said]
        list_path = _own_list_path(getattr(self, "goal_port", None), obs)
        read, query = _own_list_facts(obs, list_path)
        state = {
            "path": urlsplit(obs.url).path, "title": obs.title,
            "selected": list(obs.selected_controls),
            "list": ({k: read[k] for k in ("page", "page_size", "rows", "total")} if read is not None else None),
            "applied_query": query, "form": _fields(obs),
            "form_lines": {f"第{row}行": cells for row, cells in sorted(_lines(obs).items())},
            "highlighted": turn["marked"], "messages": list(obs.messages[:4]),
            "page_text": page_text(obs, handoffs=self.knowledge.handoffs, list_path=list_path)[-2500:],
        }
        content = ("用户本轮原话：" + prompt
                   + ("\n此前各轮原话：" + " / ".join(history[:-1]) if len(history) > 1 else "")
                   + "\n助手答复：" + answer
                   + "\n助手本轮的操作轨迹：\n" + ("\n".join(turn["trace"][-14:]) or "无")
                   + "\n助手本轮填写/选择过的控件（程序记录，按先后）："
                   + ("；".join(f"{label}←{value or '(清空)'}" for label, value in turn["touched"][-20:]) or "无")
                   + "\n助手本轮读过的接口：" + ("\n".join(f"call_api({a}) → {r}" for a, r in turn["reads"][-4:]) or "无")
                   + ("\n本轮已由用户批准、程序执行并回读核对的写入（程序记录）：\n"
                      + ("\n".join(turn["written"]) or "无") if turn.get("writes") is not None else "")
                   + ("\n程序检出：助手填入的这些值没有原样出现在用户原话里：" + "；".join(stray)
                      + "。逐个判断：是用户要求的另一种写法（如日期补全年份、名称补全全称）或应用自动联动（合计、天数、自动带出的关联）就不算问题；是助手自己编的值就算问题，要求恢复原值。"
                      if stray else "")
                   + "\n页面真实状态：" + json.dumps(state, ensure_ascii=False)[:7000])
        policy = VERIFY_SYSTEM
        if turn.get("writes") is not None:
            policy = policy.replace("\n只输出一个 JSON", VERIFY_WRITES + "\n只输出一个 JSON", 1)
        elif isinstance(ctx.write_intent, WriteIntent) and ctx.write_intent.mode == "save":
            policy += ("\n本轮没有持久写入工具。办理请求可以降级为交接：须定位用户指定的确切记录，"
                       "标出相应业务控件，并明确尚未实际办理。只打开列表、给手工建议或标出不相干控件，"
                       "都不算完成交接；不得要求执行已被禁用的写入。")
        return [{"role": "system", "content": policy}, {"role": "user", "content": content}]

    def _maybe_fms_dual_month_note(
        self,
        context,
        trigger_text: str = "",
        *,
        policy_turn=None,
    ) -> str:
        table_ctx = self._ctx().turn_tables
        if table_ctx is None:
            return ""
        store, today, _zone = table_ctx
        if getattr(store, "fms_dual_month_done", False):
            return ""
        obs = getattr(context, "obs", None)
        obs_path = urlsplit(getattr(obs, "url", "") or "").path if obs is not None else ""
        if not (
            obs_path.startswith("/fms")
            or "/admin-api/fms/" in trigger_text
            or _FMS_DUAL_MONTH_TRIGGER.search(trigger_text or "")
        ):
            return ""
        store.fms_dual_month_done = True
        note, vals = self.knowledge.fms_dual_month_context(today)
        if not note:
            return ""
        return _attach_fms_dual_month_receipt(store, note, vals, policy_turn=policy_turn)

    def _combined_request_text(self) -> str:
        ctx = self._ctx()
        return "\n".join(
            p for p in (getattr(ctx, "current_request", ""), *(getattr(ctx, "earlier_requests", ()) or ())) if p
        )

    def _post_call_api_guard_notes(
        self,
        context,
        called_path: str,
        params: dict,
        *,
        policy_turn: MutableMapping[str, Any] | None = None,
    ) -> str:
        notes: list[str] = []
        last_read = getattr(getattr(self, "knowledge", None), "last_read", None)
        last_count = last_read.get("count") if isinstance(last_read, dict) else None
        obs = getattr(context, "obs", None)
        page_read = getattr(obs, "page_read", None) if obs is not None else None
        page_query = getattr(obs, "page_query", None) if obs is not None else None
        api_norm = _normalized_query_filters(params)
        same_page_path = (
            isinstance(page_read, dict)
            and isinstance(page_query, dict)
            and _norm_api_path(page_read.get("path")) == called_path
            and _norm_api_path(page_query.get("path")) == called_path
        )
        pq_norm = _normalized_query_filters(page_query.get("parameters")) if same_page_path else {}
        if (
            last_count == 0
            and same_page_path
            and isinstance(page_read.get("total"), int)
            and page_read["total"] > 0
            and pq_norm
            and api_norm != pq_norm
        ):
            pq_filters = {
                k: v for k, v in (page_query.get("parameters") or {}).items()
                if k not in {"pageNo", "pageSize"} and v not in (None, "")
            }
            api_filters = {
                k: v for k, v in (params or {}).items()
                if k not in {"pageNo", "pageSize"} and v not in (None, "")
            }
            if isinstance(policy_turn, MutableMapping):
                policy_turn["page_vs_empty_api_conflict"] = {
                    "path": called_path,
                    "page_total": page_read["total"],
                    "page_params": dict(pq_filters),
                    "api_params": dict(api_filters),
                }
            notes.append(
                f"【页面已生效筛选提示】当前页面接口 {called_path} 已带筛选条件"
                f"（{json.dumps(pq_filters, ensure_ascii=False)}）返回 total={page_read['total']} 条，"
                f"但本次 call_api 传参 {json.dumps(api_filters, ensure_ascii=False)} 返回 0 条；"
                "请核对页面已生效参数或以页面筛选结果为准，切勿直接报 0 条。"
            )
        elif (
            isinstance(policy_turn, MutableMapping)
            and (policy_turn.get("page_vs_empty_api_conflict") or {}).get("path") == called_path
            and ((isinstance(last_count, int) and last_count > 0) or (pq_norm and api_norm == pq_norm))
        ):
            policy_turn.pop("page_vs_empty_api_conflict", None)

        bad_pcols = [
            k for k, v in (params or {}).items()
            if isinstance(k, str) and _VALIDITY_COL_RE.search(k) and v not in (None, "", [], ())
        ]
        combined_req = self._combined_request_text()
        if bad_pcols and not _VALIDITY_PROMPT_CUE_RE.search(combined_req):
            if isinstance(policy_turn, MutableMapping):
                policy_turn["unrequested_validity_filter"] = (bad_pcols[0], called_path)
            notes.append(
                f"【隐式条件警示】用户未提及有效期、过期或时间限制，但本次查询附加了参数 {', '.join(bad_pcols)}；"
                "请去掉该未请求过滤条件重查，以免遗漏记录。"
            )
        elif isinstance(policy_turn, MutableMapping):
            prev_val = policy_turn.get("unrequested_validity_filter")
            if isinstance(prev_val, tuple) and len(prev_val) >= 2 and prev_val[1] == called_path:
                policy_turn.pop("unrequested_validity_filter", None)
        return "\n".join(notes)

    def _post_sql_guard_notes(
        self,
        store,
        query_sql: str,
        data: dict,
        *,
        policy_turn: MutableMapping[str, Any] | None = None,
    ) -> str:
        notes: list[str] = []
        clean_sql = _strip_comments(query_sql or "")
        qref = str(data.get("table_ref") or "")
        if isinstance(policy_turn, MutableMapping) and qref and clean_sql:
            policy_turn.setdefault("_sql_statements", []).append((qref, clean_sql))
        tables = getattr(store, "tables", None) or {}
        ref_tables = [t for t in tables if re.search(rf"\b{re.escape(t)}\b", clean_sql, re.I)]
        table_units = getattr(store, "table_units", None) or {}
        yuan_cols = sorted({
            c for t in ref_tables for c in ((table_units.get(t) or {}).get("yuan_cols") or ())
        })
        bad_yuan: list[str] = []
        for col in yuan_cols:
            div_pat = (
                rf"(?:(?:SUM|AVG|TOTAL|MAX|MIN|COALESCE|IFNULL|NULLIF|ABS|ROUND|CAST)\s*\(\s*)*"
                rf"(?:[A-Za-z_]\w*\.)?\"?{re.escape(col)}\"?"
                rf"(?:\s*\)*(?:\s*,\s*-?\d+(?:\.\d+)?|\s+AS\s+[A-Za-z]+)?)*"
                rf"\s*(?:/\s*100(?:\.0+)?\b|\*\s*0\.01\b)"
            )
            if re.search(div_pat, clean_sql, re.I):
                bad_yuan.append(col)
        if bad_yuan:
            if isinstance(policy_turn, MutableMapping):
                policy_turn["sql_misdivided_yuan"] = (qref, tuple(bad_yuan), tuple(ref_tables))
            notes.append(
                f"【单位误除警告】字段 {', '.join(bad_yuan)} 在行表中已为「元」，不得再除以 100（或乘 0.01）；"
                "请改用原值重算后再交付！"
            )
        elif isinstance(policy_turn, MutableMapping):
            prev_div = policy_turn.get("sql_misdivided_yuan")
            if (
                isinstance(prev_div, tuple)
                and len(prev_div) >= 3
                and set(prev_div[2]) & set(ref_tables)
                and any(re.search(rf"\b{re.escape(c)}\b", clean_sql, re.I) for c in prev_div[1])
            ):
                policy_turn.pop("sql_misdivided_yuan", None)

        where_clauses = _SQL_WHERE_CLAUSE_RE.findall(clean_sql)
        combined_req = self._combined_request_text()
        m_val = next((_VALIDITY_COL_RE.search(w) for w in where_clauses if _VALIDITY_COL_RE.search(w)), None)
        if m_val is not None and not _VALIDITY_PROMPT_CUE_RE.search(combined_req):
            if isinstance(policy_turn, MutableMapping):
                policy_turn["unrequested_validity_filter"] = (m_val.group(1), qref)
            notes.append(
                f"【隐式条件警示】用户未要求按有效期/过期筛选，但本次 SQL WHERE 附加了 `{m_val.group(1)}`；"
                "请去掉该未请求过滤条件重算。"
            )
        elif isinstance(policy_turn, MutableMapping):
            prev_val = policy_turn.get("unrequested_validity_filter")
            if isinstance(prev_val, tuple) and len(prev_val) >= 2 and str(prev_val[1]).startswith("q"):
                policy_turn.pop("unrequested_validity_filter", None)

        outer_where = _outer_where_text(clean_sql).strip()
        if len(ref_tables) == 1 and isinstance(policy_turn, MutableMapping):
            tname = ref_tables[0]
            has_agg = bool(_SQL_AGG_RE.search(clean_sql))
            has_extremum = bool(_SQL_EXTREMUM_RE.search(clean_sql))
            rows_out = data.get("rows") or ()
            empty_agg = (not rows_out) or (
                len(rows_out) == 1 and all(v in (0, None, "") for v in (rows_out[0] or ()))
            )
            hist = policy_turn.setdefault("sql_table_history", {}).setdefault(tname, [])
            if (
                has_extremum
                and not outer_where
                and not _OVERALL_EXTREMUM_CUE_RE.search(combined_req)
            ):
                last_agg = next(
                    ((pq, pw) for pq, pw, p_agg, _p_ext in reversed(hist) if p_agg),
                    None,
                )
                if last_agg is not None and last_agg[1]:
                    policy_turn["unfiltered_extremum_subset"] = (tname, qref, last_agg[1][:120])
                    notes.append(
                        f"【子集口径警示】本轮先在 {tname} 上带 WHERE 条件（{last_agg[1][:80]}）做了统计，"
                        "而本次极值/排序 SQL 未继承该 WHERE 条件；若用户询问的是该统计子集下的极值记录，"
                        "须带上相同的过滤条件（并注意区分已付=0与部分付款等互斥口径）！"
                    )
            elif has_extremum and outer_where:
                prev_sub = policy_turn.get("unfiltered_extremum_subset")
                if isinstance(prev_sub, tuple) and prev_sub[0] == tname:
                    policy_turn.pop("unfiltered_extremum_subset", None)
            if not (has_agg and empty_agg):
                hist.append((qref, outer_where, has_agg, has_extremum))
        if not re.search(r"\bSELECT\s+(?:\w+\.)?\*", clean_sql, re.I):
            current_req = str(getattr(self._ctx(), "current_request", "") or "")
            if current_req:
                omit_skip_cols = frozenset({
                    "id", "name", "title", "code", "no", "status", "status_label",
                    "sort", "createTime", "updateTime", "deleted", "tenantId", "creator", "updater",
                })
                table_rows = getattr(store, "table_rows", None) or {}
                omitted: list[tuple[str, str, str, str]] = []
                for tname in ref_tables:
                    info = tables.get(tname) or {}
                    col_labels = info.get("column_labels") or {}
                    rows = table_rows.get(tname) or ()
                    if not isinstance(col_labels, dict) or not rows:
                        continue
                    tpath = str(info.get("path") or tname)
                    for col_name, raw_lbl in col_labels.items():
                        if col_name in omit_skip_cols:
                            continue
                        lbl = str(raw_lbl or "").strip()
                        if len(lbl) < 2 or not re.search(r"[\u4e00-\u9fff]{2,}", lbl) or lbl not in current_req:
                            continue
                        if re.search(rf"\b{re.escape(col_name)}\b", clean_sql, re.I):
                            continue
                        if any(isinstance(r, dict) and r.get(col_name) not in (None, "", [], {}) for r in rows):
                            omitted.append((tname, tpath, col_name, lbl))
                if omitted:
                    notes.append(
                        "【漏列提示】以下已读原表包含与用户提问相关的非空字段，但本次 SQL 未选取，答复中请勿遗漏或误称无值："
                        + "；".join(f"{t}（{p}）的「{lbl}」（{col}）" for t, p, col, lbl in omitted[:6])
                    )
        return "\n".join(notes)

    def _writes_active(self, operation=None) -> bool:
        principal = getattr(operation, "principal", None)
        return bool(
            getattr(self, "writes_enabled", False)
            and (principal is None or "yudao.write" in getattr(principal, "scopes", ()))
        )

    def _compiled_catalog_inputs(self):
        loaded = getattr(self.knowledge, "_loaded_docs", None)
        docs = loaded if isinstance(loaded, dict) else None
        if docs is None:
            raw_docs = getattr(self.knowledge, "_docs", None)
            if callable(raw_docs):
                try:
                    raw_docs = raw_docs()
                except Exception:
                    raw_docs = None
            if isinstance(raw_docs, dict):
                docs = raw_docs
        data = getattr(getattr(self, "goal_port", None), "data", None)
        return docs, getattr(data, "_source", None), getattr(data, "_ui", None)

    def resolve_unknown_skill(self, skill_name: str, s, turn: dict) -> str | None:
        """Activate matching business domain & write directory entries on fuzzy domain skill loads."""
        if not self._writes_active(getattr(s, "operation", None)):
            return None
        from .domain_toolpacks import (
            format_domain_contract,
            format_write_entry_line,
            resolve_yudao_domain_fuzzy,
            search_write_directory,
        )

        pack = resolve_yudao_domain_fuzzy(skill_name)
        docs, source, ui = self._compiled_catalog_inputs()
        hits = search_write_directory(skill_name, docs=docs, source=source, ui=ui, limit=5)
        if pack is None and not hits:
            return None
        lines: list[str] = []
        if pack is not None:
            from ..writes.convention_writes import get_compiled_writes_mode

            for holder in (turn, self._ctx().executor_turn):
                if isinstance(holder, MutableMapping):
                    pinned = holder.setdefault("pinned_domains", [])
                    if pack.domain_id not in pinned:
                        pinned.append(pack.domain_id)
            if get_compiled_writes_mode() == "skills_only":
                lines.append(
                    f"「{skill_name}」不是单个专用 Skill；已为你自动激活业务域【{pack.label}】，"
                    "命中专用操作时请调 propose_operation，未覆盖实体请直接打开目标页面原生表单预填并用 then_highlight 标出提交按钮："
                )
            else:
                lines.append(
                    f"「{skill_name}」不是单个专用 Skill；已为你自动激活业务域【{pack.label}】，请直接调用常驻工具 "
                    "create_record / update_record / toggle_record_status / assign_record_relations 或专用操作 propose_operation："
                )
            lines.append(
                format_domain_contract(
                    pack,
                    writes_enabled=True,
                    prompt=self._ctx().current_request or "",
                    docs=docs,
                    source=source,
                    ui=ui,
                )
            )
        else:
            lines.append(f"「{skill_name}」对应已编译写契约如下，请直接调用对应写入工具：")
        for entry in hits:
            lines.append(format_write_entry_line(entry))
        return "\n".join(lines)

    def prepare(self, prompt, context):
        bound = self._bound_reads(self.goal_port.data, context.operation, context.page.checkpoint)
        fms_note = ""
        conventions_note = ""
        obs = getattr(context, "obs", None)
        obs_url = str(getattr(obs, "url", "") or "")
        split_url = urlsplit(obs_url) if obs_url else None
        active_route = ""
        if split_url is not None:
            active_route = split_url.path or ""
            if active_route in {"", "/"} and split_url.fragment.startswith("/"):
                active_route = split_url.fragment.split("?", 1)[0]
        if active_route in {"", "/"}:
            active_route = str(getattr(obs, "page_route", "") or active_route)
        policy_turn = self._ctx().executor_turn
        client = getattr(getattr(self, "knowledge", None), "client", None)
        data_obj = getattr(getattr(self, "goal_port", None), "data", None)
        data_client = getattr(data_obj, "_client", None)
        with contextlib.ExitStack() as stack:
            if client is not None and hasattr(client, "read_window"):
                stack.enter_context(client.read_window(bound._check))
            if data_client is not None and data_client is not client and hasattr(data_client, "read_window"):
                stack.enter_context(data_client.read_window(bound._check))
            self.knowledge._load()
            if isinstance(self.knowledge, ActorKnowledge):
                suggested = self.knowledge.suggest(prompt, page_route=active_route)
            else:
                suggested = self.knowledge.suggest(prompt)
            fms_note = self._maybe_fms_dual_month_note(
                context,
                f"{prompt}\n{suggested}",
                policy_turn=policy_turn,
            )
            conventions = tuple(getattr(self, "conventions", ()) or ())
            if conventions:
                from ..conventions.resolver import resolve_turn_conventions

                try:
                    resolution = resolve_turn_conventions(
                        conventions,
                        prompt=prompt,
                        goal_data=data_obj,
                        knowledge=self.knowledge,
                        active_route=active_route,
                    )
                except DataRefused:
                    resolution = None
                active_conventions = resolution.active if resolution is not None else conventions
                conventions_note = conventions_text(active_conventions).strip()
                if isinstance(policy_turn, MutableMapping):
                    policy_turn["conventions_resolution"] = {
                        "source": resolution.source if resolution is not None else "fallback",
                        "target_entities": list(resolution.target_entities) if resolution is not None else [],
                        "target_routes": list(resolution.target_routes) if resolution is not None else [],
                        "active": [list(getattr(c, "terms", ())) for c in active_conventions],
                        "suppressed": [
                            {
                                "terms": list(getattr(item.convention, "terms", ())),
                                "matched_words": list(item.matched_words),
                                "target_entities": list(item.target_entities),
                                "target_routes": list(item.target_routes),
                            }
                            for item in (resolution.suppressed if resolution is not None else ())
                        ],
                    }
        dates = _precomputed_dates(prompt, self._ctx().turn_tables)
        table_ctx = self._ctx().turn_tables
        policy_turn = self._ctx().executor_turn
        if table_ctx is not None and isinstance(policy_turn, MutableMapping):
            pre_vals = getattr(table_ctx[0], "precomputed_date_values", ()) or ()
            if pre_vals:
                from web_operation_agent.execution.value_source import note_receipt
                for val in pre_vals:
                    note_receipt(policy_turn, "", val)
                policy_turn["_seeded_precomputed_dates"] = True
        domain_note = ""
        if getattr(self, "enable_domain_packs", False):
            from .domain_toolpacks import active_domain_contract_block
            obs = getattr(context, "obs", None)
            obs_url = str(getattr(obs, "url", "") or "")
            policy_turn = self._ctx().executor_turn
            pinned = tuple((policy_turn or {}).get("pinned_domains") or ())
            writes_on = self._writes_active(getattr(context, "operation", None))
            docs, source, ui = self._compiled_catalog_inputs()
            domain_note = active_domain_contract_block(
                page_url=obs_url,
                prompt=prompt,
                pinned_domains=pinned,
                writes_enabled=writes_on,
                docs=docs,
                source=source,
                ui=ui,
            )
        ordinal_note = ""
        binding = getattr(self._ctx(), "ordinal_binding", None)
        if binding is not None and getattr(binding, "status", "") == "bound" and binding.item is not None:
            item = binding.item
            delivered = binding.delivered_list
            total_in_list = len(delivered.items) if delivered is not None else binding.resolved_position
            id_part = f"（ID={item.record_id}）" if item.record_id else ""
            src_part = f"，来源 {delivered.source_path}" if delivered and delivered.source_path else ""
            ordinal_note = (
                f"[程序序号绑定] 用户所指「{binding.reference.raw_phrase}」已由程序锁定为"
                f"最近交付列表（共 {total_in_list} 行{src_part}）第 {binding.resolved_position} 行："
                f"{item.display}{id_part}。读详情、打开页面或提出写入提案时，必须严格针对该绑定记录；"
                "不得擅自改换为列表中的其它行。"
            )
            if isinstance(policy_turn, MutableMapping):
                note_candidates(policy_turn, [(binding.delivered_list.entity if binding.delivered_list else "", v) for v in (item.display, item.record_id, *item.aliases) if v])
        for extra in (ordinal_note, dates, fms_note, domain_note, conventions_note):
            if extra:
                suggested = (suggested + "\n\n" + extra) if suggested else extra
        return suggested

    def execute(self, name, arguments, context):
        turn = {"reads": [], "marked": "", "trace": [], "touched": []}
        context.page.checkpoint()
        if name in {"search_menu", "search_api", "entity_rules", "find_record", "call_api"}:
            bound = self._bound_reads(self.goal_port.data, context.operation, context.page.checkpoint)
            with self.knowledge.client.read_window(bound._check):
                result = self._tool(context, name, arguments, turn)
        else:
            result = self._tool(context, name, arguments, turn)
        context.page.checkpoint()
        return replace(result, entered=tuple(turn["touched"]), trace=tuple(turn["trace"]),
                       read_summary=turn["reads"][-1] if turn["reads"] else None, marked=turn["marked"])

    @contextlib.contextmanager
    def _worker_read_scope(self, operation):
        client = getattr(getattr(self, "knowledge", None), "client", None)
        data = getattr(getattr(self, "goal_port", None), "data", None)
        data_client = getattr(data, "_client", None)
        actor_client = data_client or client
        with contextlib.ExitStack() as stack:
            if actor_client is not None and hasattr(actor_client, "read_generation"):
                seed_scope = getattr(self._ctx(), "actor_reads", None)
                stack.enter_context(bound_data_reads.turn_actor_reads(actor_client, seed_scope=seed_scope))
            if (operation is not None and data is not None and data_client is not None
                    and hasattr(data_client, "read_generation")):
                def checkpoint():
                    operation.require_live(application_id="yudao", required_scope="yudao.read")

                bound = bound_data_reads.BoundDataReads(data, operation, checkpoint)
                if hasattr(data_client, "read_window"):
                    stack.enter_context(data_client.read_window(bound._check))
                if client is not None and client is not data_client and hasattr(client, "read_window"):
                    stack.enter_context(client.read_window(bound._check))
            yield

    def prepare_read(self, name: str, arguments: dict, *, observation=None, operation=None):
        """Pure-read worker preparation; never mutates `TurnTables`, `ActorKnowledge`, or `SlimTurnContext`."""
        if name == "load_domain_guide":
            from ..rules.skill_packages import domain_playbooks
            domain = str(arguments.get("domain") or "").strip()
            return {"domain": domain, "guide": domain_playbooks().get(domain)}
        with self._worker_read_scope(operation):
            if name == "search_api":
                from .page_module_context import extract_clean_route

                _docs, cat_src, cat_ui = self._compiled_catalog_inputs()
                if isinstance(self.knowledge, ActorKnowledge):
                    api_txt = self.knowledge.search_api(
                        arguments["keyword"],
                        include_writes=self._writes_active(operation),
                        source=cat_src,
                        ui=cat_ui,
                        page_route=extract_clean_route(observation),
                        prompt=self._ctx().current_request or "",
                    )
                else:
                    api_txt = self.knowledge.search_api(
                        arguments["keyword"],
                        include_writes=self._writes_active(operation),
                        source=cat_src,
                        ui=cat_ui,
                    )
                return {
                    "keyword": arguments["keyword"],
                    "text": api_txt,
                }
            if name == "entity_rules":
                return {
                    "target": arguments["target"],
                    "text": self._entity_rules(
                        SimpleNamespace(operation=operation, obs=observation),
                        arguments["target"],
                        arguments.get("operation", ""),
                    ),
                }
            if name == "find_record":
                targets: list[AnswerTarget] = []
                found: list = []
                preview_commits: list = []
                hub_options: list[dict[str, str]] = []

                def checkpoint():
                    if operation is not None:
                        operation.require_live(application_id="yudao", required_scope="yudao.read")

                worker_state = SimpleNamespace(
                    operation=operation,
                    obs=observation,
                    measure=lambda _name: contextlib.nullcontext(),
                    page=SimpleNamespace(checkpoint=checkpoint),
                )
                effective_name, ord_override = self._find_record_ordinal_override(arguments["name"].strip())
                try:
                    text = self._find_record(
                        worker_state,
                        effective_name,
                        arguments.get("kind", "").strip(),
                        answer_targets=targets,
                        found_values=found,
                        preview_commits=preview_commits,
                        hub_options_out=hub_options,
                    )
                except QueryParametersError as exc:
                    return {"error": exc, "preview_commits": preview_commits}
                if ord_override is not None:
                    text = (
                        f"[程序序号绑定已纠正查找目标] 已将“{ord_override['model_target']}”纠正为"
                        f"第 {ord_override['bound_position']} 行「{ord_override['bound_display']}」。\n{text}"
                    )
                return {
                    "text": text,
                    "targets": targets,
                    "found": found,
                    "preview_commits": preview_commits,
                    "ord_override": ord_override,
                    "hub_options": hub_options,
                }
            if name == "call_api":
                params = json.loads(arguments.get("params", "{}"))
                if not isinstance(params, dict):
                    raise ValueError("query parameters must be an object")
                called_path = "/admin-api/" + arguments["path"].removeprefix("/admin-api/").lstrip("/")
                params, removed_sort, ord_override = self._prepare_call_api_order_and_ordinal(called_path, params)
                use_table_sink = self._ctx().turn_tables is not None
                actor_digest = (
                    operation.principal.actor_authority_digest
                    if "summary" in arguments and operation is not None
                    else ""
                )
                api_prepared = self.knowledge._prepare_call_api(
                    arguments["path"],
                    params,
                    arguments.get("fields", ()),
                    use_row_sink=use_table_sink,
                    row_offset=arguments.get("row_offset", 0),
                    allow_user_writing_gets=True,
                    allow_cluster_probe=True,
                    current_request=self._ctx().current_request,
                    **({"summary": arguments["summary"]} if "summary" in arguments else {}),
                    **({"actor_digest": actor_digest} if "summary" in arguments else {}),
                )
                fms_prepared = None
                table_ctx = self._ctx().turn_tables
                if (called_path.startswith("/admin-api/fms/") and table_ctx is not None
                        and not getattr(table_ctx[0], "fms_dual_month_done", False)):
                    fms_prepared = self.knowledge.fms_dual_month_context(table_ctx[1])
                return {
                    "called_path": called_path,
                    "params": params,
                    "api": api_prepared,
                    "fms_prepared": fms_prepared,
                    "removed_sort": removed_sort,
                    "ord_override": ord_override,
                }
        raise ValueError(f"unsupported concurrent read tool: {name}")

    def commit_read(self, name: str, prepared: dict, arguments: dict, context) -> LoopToolResult:
        """Main-thread sequential commit for a prepared pure-read result."""
        ctx = self._ctx()
        policy_turn = ctx.executor_turn
        table_context = ctx.turn_tables
        said = {
            key: value for key, value in arguments.items()
            if isinstance(value, (str, int, float)) and not isinstance(value, bool)
        }
        if name == "search_api":
            self._note(context, stage="search", what="source", term=prepared["keyword"], tool=name, arguments=said)
            return LoopToolResult(prepared["text"])
        if name == "entity_rules":
            self._note(context, stage="search", what="rules", term=prepared["target"], tool=name, arguments=said)
            return LoopToolResult(prepared["text"], kind="read")
        if name == "find_record":
            self._note(context, stage="search", what="record", term=arguments["name"], tool=name, arguments=said)
            if prepared.get("ord_override") is not None and hasattr(context, "audit"):
                context.audit("list_ordinal_override", stage="find_record", **prepared["ord_override"])
            for preview_prepared in prepared.get("preview_commits", ()):
                try:
                    self.knowledge._commit_call_api(preview_prepared)
                except DataRefused:
                    pass
            if "error" in prepared:
                exc = prepared["error"]
                return LoopToolResult(
                    "查找未完成：" + str(exc) + "。用 search_api 核对接口，再用 call_api 读取。",
                    kind="read", state="refused", error_code="invalid_arguments",
                )
            hub_opts = prepared.get("hub_options") or ()
            if policy_turn is not None:
                note_candidates(policy_turn, _found_candidate_pairs(prepared["found"]))
                if hub_opts:
                    policy_turn["pending_tool_input_options"] = [dict(opt) for opt in hub_opts]
            return LoopToolResult(
                prepared["text"],
                kind="read",
                answer_targets=tuple(prepared["targets"]),
            )
        if name == "call_api":
            know = self.knowledge
            called_path = prepared["called_path"]
            params = prepared["params"]
            removed_sort = prepared.get("removed_sort") or []
            ord_override = prepared.get("ord_override")
            if removed_sort and hasattr(context, "audit"):
                context.audit("list_order_enforced", stage="call_api_strip_sort", path=called_path, removed_params=removed_sort)
            if ord_override is not None and hasattr(context, "audit"):
                context.audit("list_ordinal_override", stage="call_api", path=called_path, **ord_override)
            self._note(context, stage="tool", tool=name, arguments=said)
            for page_no in prepared["api"].get("pages_read", ()):
                self._publish_read_page(context, page_no)
            try:
                sink = table_context[0].add if table_context is not None else None
                text = know._commit_call_api(prepared["api"], row_sink=sink)
                fms_pair = prepared.get("fms_prepared")
                if fms_pair and table_context is not None and not getattr(table_context[0], "fms_dual_month_done", False):
                    table_context[0].fms_dual_month_done = True
                    fms_note_raw, fms_vals = fms_pair
                    if fms_note_raw:
                        text += "\n" + _attach_fms_dual_month_receipt(
                            table_context[0], fms_note_raw, fms_vals, policy_turn=policy_turn
                        )
                guard_note = self._post_call_api_guard_notes(
                    context, called_path, params, policy_turn=policy_turn
                )
                if guard_note:
                    text += "\n" + guard_note
            except TurnReadError as exc:
                return LoopToolResult(str(exc), kind="read", state="unverified", error_code=exc.code)
            except SummaryRefused as exc:
                return LoopToolResult("程序汇总未能核实：" + exc.detail, kind="read", state="unverified", error_code=exc.code)
            except QueryParametersError as exc:
                return LoopToolResult("未执行：" + str(exc), kind="read", state="refused", error_code="invalid_arguments")
            except DataRefused as exc:
                if not exc.permission_denied:
                    raise
                context.audit("yudao_api_read_refused", path=called_path, reason="permission_denied")
                return LoopToolResult(
                    "此只读接口明确拒绝了当前账号。这次拒绝只说明该接口本次不可读，"
                    "不影响其它已读到的结果；不能据此断定其它接口、整类数据或整个问题都无权限。"
                    "已有的成功读取能回答用户问题时照常作答，只说明这个接口未能读取；"
                    "还需要补充证据时，依据已发布的只读接口和当前账号范围寻找。",
                    kind="read", state="refused", error_code="permission_denied",
                )
            if know.last_read:
                def valid_key(key):
                    return isinstance(key, str) and bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", key))

                published_fields = know._row_schema(called_path)
                paging = {
                    key: int(params[key]) for key in ("pageNo", "pageSize")
                    if key in params and re.fullmatch(r"[1-9][0-9]{0,5}", str(params[key]))
                }
                context.audit(
                    "yudao_api_read",
                    path=called_path,
                    query_keys=sorted(key for key in params if valid_key(key))[:32],
                    paging=paging,
                    field_keys=sorted({
                        key for key in arguments.get("fields") or ()
                        if valid_key(key) and key in published_fields
                    })[:12],
                    read_count=know.last_read["count"],
                    declared_total=know.last_read["declared_total"],
                    complete=know.last_read["complete"],
                    **({"writing_get_allowed": True} if prepared["api"].get("writing_get_allowed") else {}),
                )
            review = getattr(self.goal_port, "review", None)
            obs = context.obs
            if know.last_read and review and obs and obs.page_read is not None:
                route = urlsplit(obs.url).path
                observed_path = obs.page_read.get("path")
                if obs.page_route == route and observed_path == called_path:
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
            if know.last_read:
                self._note(
                    context,
                    stage="read_done",
                    tool=name,
                    **{k: v for k, v in know.last_read.items() if k != "values"},
                )
            return LoopToolResult(
                text,
                kind="read",
                state="completed" if know.last_read else "refused",
                query_answer=getattr(know, "last_query_answer", None) if "summary" in arguments else None,
                read_key=called_path if know.last_read else "",
                read_count=know.last_read["count"] if know.last_read else None,
                read_summary=(json.dumps(arguments, ensure_ascii=False)[:160], text[:1500]),
            )
        raise ValueError(f"unsupported concurrent read tool: {name}")
