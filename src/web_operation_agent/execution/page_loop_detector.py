"""Application-neutral semantic page-loop and oscillation detection for model-driven turns."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import re
from urllib.parse import urlsplit

from ..privacy import (
    SENSITIVE_CREDENTIAL_NAME,
    redact_sensitive_assignments,
    redact_session_handoffs,
)
from .loop_guard import _TRANSIENT_FAILURES, target_name

_BEGIN_UNTRUSTED = "BEGIN_UNTRUSTED_APPLICATION_DATA"
_END_UNTRUSTED = "END_UNTRUSTED_APPLICATION_DATA"
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_FENCE_TOKEN_RE = re.compile(r"(?:BEGIN|END)_UNTRUSTED_[A-Z0-9_]*", re.IGNORECASE)
_MAX_LABEL_CHARS = 32
_MAX_PATH_CHARS = 48
_MAX_TRACE_STEPS = 6
_CONSECUTIVE_STALL_LIMIT = 3
_TOTAL_STALL_LIMIT = 5

_SCROLL_BUCKET_PX = 50
_CONTENT_INDEX_RE = re.compile(r"(?m)^(\s*)\*?\[\d+\]")
_TAG_OPEN_RE = re.compile(r"<[A-Za-z][^>]*>")
_EPHEMERAL_INLINE_ATTR_RE = re.compile(
    r'\s+(?:id|aria-controls|aria-owns|aria-labelledby|aria-describedby|for)=(?:"[^"]*"|\'[^\']*\'|[^\s/>]+)'
)
_SCROLL_CONTAINER_PX_RE = re.compile(r"\b(scroll_up_px|scroll_down_px)=(\d{1,9})\b")
_DATA_SCROLLABLE_PX_RE = re.compile(r"\b(top|bottom|left|right)=(\d{1,9})\b")
_DATA_SCROLLABLE_ATTR_RE = re.compile(r'data-scrollable="([^"]*)"')
_TRANSIENT_LOOP_ERRORS = _TRANSIENT_FAILURES | frozenset({"stale_ref"})
_SEMANTIC_ELEMENT_ATTRS = (
    "field_label", "field", "value", "selected_option", "selected_options",
    "aria-selected", "selected", "aria-checked", "aria-expanded",
    "disabled", "readonly", "page_control", "page_number", "page_size",
    "query_field", "query_value", "record_id", "form_mode", "form_record_id",
    "href", "navigation_path", "navigation_kind", "picker_confirm", "picker_row",
)
_STRUCTURAL_ELEMENT_ATTRS = (
    "field_label", "field", "value", "selected_option", "selected_options",
    "aria-selected", "selected", "aria-checked", "aria-expanded",
    "page_number", "page_size", "query_field", "query_value", "record_id",
    "href", "navigation_path", "form_mode", "form_record_id",
)


def _normalize_route_and_query(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
        if parsed.fragment.startswith("/"):
            parsed = urlsplit(parsed.fragment)
    except ValueError:
        return text
    path = parsed.path.rstrip("/") or "/"
    return f"{path}?{parsed.query}" if parsed.query else path


def goto_cycle_route(name: str, args: dict) -> str:
    """Return normalized SPA route + query for plain navigations (without `open`)."""
    if name != "goto" or not isinstance(args, dict) or args.get("open"):
        return ""
    return _normalize_route_and_query(str(args.get("path") or args.get("url") or ""))


def _normalize_form_scope(scope: str) -> str:
    clean = str(scope or "").strip()
    if not clean:
        return ""
    if clean.startswith("dialog"):
        return "dialog"
    if clean.startswith("form_instance:"):
        return "form"
    return clean


def _quantize_scroll_content(content: str) -> tuple[str, tuple[tuple[str, int], ...]]:
    """Quantize scroll pixel hints to 50px buckets and strip ephemeral DOM refs/IDs."""
    if not content:
        return "", ()
    buckets: list[tuple[str, int]] = []

    def _sub_container_px(match: re.Match[str]) -> str:
        key, bucket = match.group(1), int(match.group(2)) // _SCROLL_BUCKET_PX
        buckets.append((key, bucket))
        return f"{key}={bucket}"

    def _sub_data_scrollable(match: re.Match[str]) -> str:
        def _axis(m: re.Match[str]) -> str:
            bucket = int(m.group(2)) // _SCROLL_BUCKET_PX
            buckets.append((m.group(1), bucket))
            return f"{m.group(1)}={bucket}"

        return f'data-scrollable="{_DATA_SCROLLABLE_PX_RE.sub(_axis, match.group(1))}"'

    normalized = _CONTENT_INDEX_RE.sub(r"\1[]", content)
    normalized = _TAG_OPEN_RE.sub(lambda m: _EPHEMERAL_INLINE_ATTR_RE.sub("", m.group(0)), normalized)
    normalized = _SCROLL_CONTAINER_PX_RE.sub(_sub_container_px, normalized)
    normalized = _DATA_SCROLLABLE_ATTR_RE.sub(_sub_data_scrollable, normalized)
    return normalized, tuple(buckets)


def _observation_scroll_buckets(
    observation,
    content_buckets: tuple[tuple[str, int], ...],
) -> tuple[tuple[str, int], ...]:
    buckets = list(content_buckets)
    for elem in getattr(observation, "elements", ()) or ():
        attrs = getattr(elem, "attrs", None) or {}
        for key in ("scroll_up_px", "scroll_down_px"):
            raw = attrs.get(key)
            raw_text = str(raw).strip() if raw is not None else ""
            if raw_text.isascii() and raw_text.isdigit() and len(raw_text) <= 9:
                buckets.append((key, int(raw_text) // _SCROLL_BUCKET_PX))
    return tuple(buckets)


def _page_read_without_revision(observation) -> dict | None:
    read = getattr(observation, "page_read", None)
    if not isinstance(read, dict):
        return None
    cleaned = dict(read)
    cleaned.pop("revision", None)
    return cleaned


def _observation_route_key(observation) -> str:
    if observation is None:
        return ""
    rec = str(getattr(observation, "record_route", "") or "").strip()
    if rec:
        return rec
    url_norm = _normalize_route_and_query(str(getattr(observation, "url", "") or ""))
    page_route = str(getattr(observation, "page_route", "") or "").strip()
    if page_route:
        query = url_norm.split("?", 1)[1] if "?" in url_norm else ""
        base = page_route.rstrip("/") or "/"
        return f"{base}?{query}" if query and "?" not in base else base
    return url_norm


def semantic_state_digest(observation) -> str:
    """Noise-free semantic page digest for loop detection.

    Ignores monotonic counters (`epoch`, `page_read.revision`), temporary DOM refs/indices,
    focus markers, ephemeral dialog/form instance IDs, and sub-50px scroll jitter, while
    retaining semantic page structure, normalized elements, queries, and content.
    """
    if observation is None:
        return "no-page-observation"
    norm_content, content_buckets = _quantize_scroll_content(str(getattr(observation, "content", "") or ""))
    scroll_buckets = _observation_scroll_buckets(observation, content_buckets)
    norm_elements = []
    for elem in getattr(observation, "elements", ()) or ():
        attrs = getattr(elem, "attrs", None) or {}
        kept = {k: attrs[k] for k in _SEMANTIC_ELEMENT_ATTRS if k in attrs}
        scope = _normalize_form_scope(str(attrs.get("form_scope") or ""))
        if scope:
            kept["form_scope"] = scope
        norm_elements.append((
            str(getattr(elem, "role", "") or ""),
            str(getattr(elem, "tag", "") or ""),
            str(getattr(elem, "name", "") or ""),
            kept,
        ))
    payload = {
        "url": _normalize_route_and_query(str(getattr(observation, "url", "") or "")),
        "page_route": str(getattr(observation, "page_route", "") or ""),
        "record_route": str(getattr(observation, "record_route", "") or ""),
        "render_state": str(getattr(observation, "render_state", "") or ""),
        "active_view": str(getattr(observation, "active_view", "") or ""),
        "selected_controls": list(getattr(observation, "selected_controls", ()) or ()),
        "page_facets": getattr(observation, "page_facets", None),
        "page_query": getattr(observation, "page_query", None),
        "page_read": _page_read_without_revision(observation),
        "messages": list(getattr(observation, "messages", ()) or ()),
        "scroll_buckets": scroll_buckets,
        "elements": norm_elements,
        "content": norm_content,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def structural_state_digest(observation) -> str:
    """Content-independent structural digest resilient to noisy dynamic clocks/labels."""
    if observation is None:
        return "no-page-observation"
    _, content_buckets = _quantize_scroll_content(str(getattr(observation, "content", "") or ""))
    scroll_buckets = _observation_scroll_buckets(observation, content_buckets)
    elements = getattr(observation, "elements", ()) or ()
    control_states = []
    for elem in elements:
        attrs = getattr(elem, "attrs", None) or {}
        kept = {k: attrs[k] for k in _STRUCTURAL_ELEMENT_ATTRS if k in attrs}
        scope = _normalize_form_scope(str(attrs.get("form_scope") or ""))
        if scope:
            kept["form_scope"] = scope
        if kept:
            control_states.append((str(getattr(elem, "role", "") or ""), kept))
    payload = {
        "url": _normalize_route_and_query(str(getattr(observation, "url", "") or "")),
        "page_route": str(getattr(observation, "page_route", "") or ""),
        "record_route": str(getattr(observation, "record_route", "") or ""),
        "render_state": str(getattr(observation, "render_state", "") or ""),
        "active_view": str(getattr(observation, "active_view", "") or ""),
        "selected_controls": list(getattr(observation, "selected_controls", ()) or ()),
        "page_facets": getattr(observation, "page_facets", None),
        "page_query": getattr(observation, "page_query", None),
        "page_read": _page_read_without_revision(observation),
        "scroll_buckets": scroll_buckets,
        "element_count": len(elements),
        "control_states": control_states,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _element_semantic_base(element) -> tuple[str, str, str, str]:
    attrs = getattr(element, "attrs", None) or {}
    role = str(getattr(element, "role", "") or "")
    label = str(attrs.get("field_label") or attrs.get("field") or target_name(element) or "").strip()
    scope = _normalize_form_scope(str(attrs.get("form_scope") or ""))
    stable_id = str(
        attrs.get("record_id")
        or attrs.get("navigation_path")
        or attrs.get("href")
        or attrs.get("query_field")
        or attrs.get("page_number")
        or ""
    ).strip()
    return role, label, scope, stable_id


def semantic_action_key(name: str, args: dict, target=None, observation=None) -> tuple:
    """Index-independent semantic key for a page tool call (excluding prose `answer`)."""
    args = args if isinstance(args, dict) else {}
    if name == "observe":
        return ("observe",)
    if name == "goto":
        return (
            "goto",
            _normalize_route_and_query(str(args.get("path") or args.get("url") or "")),
            str(args.get("open") or "").strip(),
        )
    if name == "fill_fields":
        raw_fields = args.get("fields")
        field_items = raw_fields if isinstance(raw_fields, (list, tuple)) else ()
        fields = tuple(sorted(
            (str(item.get("label") or "").strip(), str(item.get("value") or ""))
            for item in field_items
            if isinstance(item, dict)
        ))
        raw_add = args.get("add_lines")
        add_lines = (
            (str(raw_add.get("button") or "").strip(), str(raw_add.get("count") or 0))
            if isinstance(raw_add, dict)
            else None
        )
        return (
            "fill_fields",
            fields,
            add_lines,
            str(args.get("then_click") or "").strip(),
            str(args.get("then_highlight") or "").strip(),
        )
    if name == "scroll" and target is None and args.get("index") is None:
        return ("scroll", bool(args.get("down", True)))
    if target is not None and name in {"click", "input", "select", "highlight", "scroll"}:
        base = _element_semantic_base(target)
        ordinal = ""
        elements = getattr(observation, "elements", ()) or ()
        if elements:
            matches = [e for e in elements if _element_semantic_base(e) == base]
            if len(matches) > 1:
                rank = next(
                    (idx for idx, e in enumerate(matches) if getattr(e, "ref", None) == getattr(target, "ref", None)),
                    -1,
                )
                if rank >= 0:
                    ordinal = f"#{rank}"
        if name == "input":
            payload: object = str(args["text"] if "text" in args else args.get("value", ""))
        elif name == "select":
            payload = str(args["option"] if "option" in args else args.get("value", ""))
        elif name == "scroll":
            payload = bool(args.get("down", True))
        else:
            payload = ""
        return (name, *base, ordinal, payload)
    filtered = {k: v for k, v in args.items() if k != "answer"}
    return (name, json.dumps(filtered, sort_keys=True, ensure_ascii=False, default=str))


def _sanitize_untrusted_text(raw: str, *, limit: int = _MAX_LABEL_CHARS) -> str:
    """Flatten control chars/whitespace, redact secrets/handoffs, and defuse data-fence markers."""
    text = " ".join(_CONTROL_CHARS_RE.sub(" ", str(raw or "")).split())
    if not text:
        return ""
    if SENSITIVE_CREDENTIAL_NAME.search(text):
        return "受限控件"
    text = redact_sensitive_assignments(redact_session_handoffs(text))
    text = _FENCE_TOKEN_RE.sub("[fence]", text)
    text = " ".join(text.split()).strip()
    if len(text) > limit:
        text = text[: max(1, limit - 1)].rstrip() + "…"
    return text


def _step_descriptor(name: str, args: dict, target=None) -> str:
    """Bounded, value-free step descriptor safe for diagnostic feedback inside an untrusted fence."""
    args = args if isinstance(args, dict) else {}
    if name == "observe":
        return "检查当前页面"
    if name == "goto":
        norm = _normalize_route_and_query(str(args.get("path") or args.get("url") or ""))
        path_only = norm.split("?", 1)[0] if norm else ""
        safe_path = _sanitize_untrusted_text(path_only, limit=_MAX_PATH_CHARS)
        return f"跳转 {safe_path}" if safe_path else "跳转页面"
    if name == "fill_fields":
        return "批量填写表单"
    if name == "scroll":
        return "向下滚动" if bool(args.get("down", True)) else "向上滚动"
    if name in {"click", "input", "select", "highlight"}:
        attrs = getattr(target, "attrs", None) or {}
        raw_label = str(
            attrs.get("field_label")
            or attrs.get("field")
            or (target_name(target) if target is not None else "")
            or ""
        ).strip()
        if not raw_label and attrs.get("page_number") is not None:
            raw_label = f"第{attrs['page_number']}页"
        label = _sanitize_untrusted_text(raw_label) or "控件"
        if name == "click":
            return f"点击「{label}」"
        if name == "highlight":
            return f"标记「{label}」"
        if name == "input":
            return f"在「{label}」输入值"
        return f"选择「{label}」"
    safe_tool = _sanitize_untrusted_text(name, limit=24) or "页面操作"
    return f"执行 {safe_tool}"


def _format_untrusted_trace(steps: list[str], *, repeated: str = "") -> str:
    """Wrap untrusted DOM-derived step descriptions inside the standard data fence."""
    lines: list[str] = []
    if repeated:
        lines.append(f"重复动作：{repeated}")
    if steps:
        prefix = "… → " if len(steps) > _MAX_TRACE_STEPS else ""
        lines.append("最近路径：" + prefix + " → ".join(steps[-_MAX_TRACE_STEPS:]))
    if not lines:
        return ""
    body = redact_sensitive_assignments(redact_session_handoffs("\n".join(lines)))
    body = _FENCE_TOKEN_RE.sub("[fence]", body)
    return f"{_BEGIN_UNTRUSTED}\n{body}\n{_END_UNTRUSTED}"


def _find_stagnant_period(
    history: list[tuple[str, tuple, str, str]],
    *,
    next_action: tuple | None,
    min_repeats: int,
    single_min_repeats: int = 6,
    max_period: int = 8,
) -> tuple[str, ...] | None:
    """Return repeated cycle step descriptors if `history` ends with a stagnant action cycle.

    Multi-action cycles (`period >= 2`, at least two distinct actions) use `min_repeats`.
    Single-action repeats (`period == 1`) require the higher `single_min_repeats` bar so
    legitimate multi-click steppers (client-side pagination, calendar next-month) on apps
    without structured query metadata never false-positive.
    """
    n = len(history)
    for period in range(1, max_period + 1):
        repeats = single_min_repeats if period == 1 else min_repeats
        needed = period * repeats
        if n < needed:
            continue
        tail = history[-needed:]
        chunks = [tail[i * period : (i + 1) * period] for i in range(repeats)]
        first_actions = [a for _, a, _, _ in chunks[0]]
        if period > 1 and len(set(first_actions)) == 1:
            continue
        if next_action is not None and next_action != first_actions[0]:
            continue
        if any([a for _, a, _, _ in chunk] != first_actions for chunk in chunks[1:]):
            continue
        first_structs = {st for _, _, st, _ in chunks[0]}
        if all(st in first_structs for chunk in chunks[1:] for _, _, st, _ in chunk):
            return tuple(desc for _, _, _, desc in chunks[-1])
    return None


@dataclass(frozen=True, slots=True)
class LoopVerdict:
    action: str  # "allow" | "nudge" | "force_finish" | "block"
    reason: str = ""
    message: str = ""


@dataclass
class PageLoopDetector:
    """Two-layer, application-neutral loop and oscillation detector for one turn.

    Layer 1 (Clean-State Graph): exact `(semantic_state, semantic_action)` edge revisits
    and aperiodic completed-action `revisit_streak` on already-visited states.
    Layer 2 (Noisy-DOM Backstop): periodic action cycles with zero structural state
    progress, plus plain-`goto` revisit caps reset on any novel route or real progress.
    """

    seen_edges: set[tuple[str, tuple]] = field(default_factory=set)
    edge_dest: dict[tuple[str, tuple], str] = field(default_factory=dict)
    edge_revisits: dict[tuple[str, tuple], int] = field(default_factory=dict)
    state_last_obs_seq: dict[str, int] = field(default_factory=dict)
    obs_seq: int = 0
    consecutive_noop_observes: int = 0
    visited_states: set[str] = field(default_factory=set)
    visited_structs: set[str] = field(default_factory=set)
    revisit_streak: int = 0
    action_history: list[tuple[str, tuple, str, str]] = field(default_factory=list)
    goto_route_counts: dict[str, int] = field(default_factory=dict)
    seen_routes: set[str] = field(default_factory=set)
    seen_progress_reads: set[tuple[str, str]] = field(default_factory=set)
    last_written_count: int = 0
    last_handoff_raw: tuple | None = None
    last_handoff_semantic: tuple[str, str] | None = None
    consecutive_stalls: int = 0
    total_stalls: int = 0

    def _reset_trajectory(self, obs=None) -> None:
        self.seen_edges.clear()
        self.edge_dest.clear()
        self.edge_revisits.clear()
        self.state_last_obs_seq.clear()
        self.obs_seq = 0
        self.consecutive_noop_observes = 0
        self.visited_states.clear()
        self.visited_structs.clear()
        self.revisit_streak = 0
        self.action_history.clear()
        self.goto_route_counts.clear()
        self.seen_routes.clear()
        if obs is not None:
            sem = semantic_state_digest(obs)
            self.visited_states.add(sem)
            self.state_last_obs_seq[sem] = 0
            self.visited_structs.add(structural_state_digest(obs))
            route = _observation_route_key(obs)
            if route:
                self.seen_routes.add(route)

    def note_progress(self, turn, *, tool_name: str = "", args: dict | None = None, result=None, obs=None) -> bool:
        """Reset loop trajectory on verified writes, updated handoffs, or unseen non-empty reads.

        Major progress (verified writes or a semantically new form handoff) resets both
        `consecutive_stalls` and `total_stalls`; unseen non-empty reads reset trajectory
        and `consecutive_stalls` while preserving `total_stalls`.
        """
        major_progress = False
        read_progress = False
        written_count = len(turn.get("written") or ())
        if written_count > self.last_written_count:
            self.last_written_count = written_count
            major_progress = True
        handoff = turn.get("handoff")
        if isinstance(handoff, tuple) and handoff and handoff != self.last_handoff_raw:
            self.last_handoff_raw = handoff
            handoff_state = semantic_state_digest(obs) if obs is not None else str(handoff[0])
            handoff_note = str(handoff[1]) if len(handoff) > 1 else ""
            handoff_sem = (handoff_state, handoff_note)
            if handoff_sem != self.last_handoff_semantic:
                self.last_handoff_semantic = handoff_sem
                major_progress = True
        if result is not None and getattr(result, "kind", "") == "read" and getattr(result, "state", "") == "completed":
            read_count = getattr(result, "read_count", None)
            query_answer = getattr(result, "query_answer", None)
            structured_table = getattr(result, "structured_table", None)
            answer_targets = getattr(result, "answer_targets", ())
            has_data = bool(
                (isinstance(read_count, int) and read_count > 0)
                or (query_answer is not None and bool(getattr(query_answer, "records", ())))
                or (isinstance(structured_table, dict) and int(structured_table.get("total_rows") or 0) > 0)
                or bool(answer_targets)
            )
            if has_data:
                sig = (tool_name, json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str))
                if sig not in self.seen_progress_reads:
                    self.seen_progress_reads.add(sig)
                    read_progress = True
        if major_progress:
            self._reset_trajectory(obs)
            self.consecutive_stalls = 0
            if turn.get("stalled_summary_at") is None:
                self.total_stalls = 0
                turn["stalled"] = 0
            return True
        if read_progress:
            # Unseen non-empty reads forgive consecutive stalls and wandering streak,
            # but preserve seen_edges/action_history/goto_route_counts so interleaved
            # reads cannot bypass page loop detection.
            self.consecutive_stalls = 0
            self.revisit_streak = 0
            self.consecutive_noop_observes = 0
            return True
        return False

    def check_before(self, *, name: str, args: dict, target, obs, turn, taken: int, channel=None) -> LoopVerdict:
        """Pre-dispatch guard against exact edge revisits, noisy periodic cycles, and goto loops."""
        # Mirror externally pre-seeded turn["stalled"] into total_stalls only; never overwrite consecutive_stalls.
        self.total_stalls = max(self.total_stalls, int(turn.get("stalled", 0)))
        if name == "observe" and obs is not None and getattr(obs, "render_state", "") == "pending":
            return LoopVerdict("allow")
        pre_sem = semantic_state_digest(obs)
        if not self.visited_states and obs is not None:
            self.visited_states.add(pre_sem)
            self.state_last_obs_seq[pre_sem] = self.obs_seq
            self.visited_structs.add(structural_state_digest(obs))
            route = _observation_route_key(obs)
            if route:
                self.seen_routes.add(route)
        if name == "observe":
            latest_env = getattr(channel, "latest_observation_envelope", None) if channel is not None else None
            latest_obs = getattr(latest_env, "observation", None) if latest_env is not None else None
            if latest_obs is not None and semantic_state_digest(latest_obs) != pre_sem:
                self.consecutive_noop_observes = 0
                return LoopVerdict("allow")
            if self.consecutive_noop_observes < 2:
                return LoopVerdict("allow")
            self.consecutive_stalls += 1
            self.total_stalls += 1
            turn["stalled"] = self.total_stalls
            if self.consecutive_stalls > _CONSECUTIVE_STALL_LIMIT or self.total_stalls > _TOTAL_STALL_LIMIT:
                return LoopVerdict("block", "same_edge")
            if self.consecutive_stalls >= _CONSECUTIVE_STALL_LIMIT or self.total_stalls >= _TOTAL_STALL_LIMIT:
                if turn.get("stalled_summary_at") is None:
                    turn["stalled_summary_at"] = taken
                return LoopVerdict(
                    "force_finish",
                    "same_edge",
                    "未执行：已连续多次重复检查当前页面但页面状态未发生变化。"
                    "下一步只允许调用 finish：把已核实的数据照实写出，未完成的页面部分用 cannot 如实说明。",
                )
            trace_block = _format_untrusted_trace([], repeated="检查当前页面")
            return LoopVerdict(
                "nudge",
                "same_edge",
                "未执行：已连续多次重复检查当前页面，页面状态未发生变化。\n"
                f"{trace_block}\n"
                "请直接基于当前观察执行下一步页面操作、改用只读查询工具，或调用 finish 如实说明。",
            )
        action_key = semantic_action_key(name, args, target, obs)
        desc = _step_descriptor(name, args, target)

        # Layer 2 folded plain-goto route revisit cap (resets on novel route or progress).
        goto_route = goto_cycle_route(name, args)
        if goto_route and not turn.get("handoff"):
            seen_count = self.goto_route_counts.get(goto_route, 0)
            if seen_count >= 3:
                self.consecutive_stalls = max(self.consecutive_stalls, _CONSECUTIVE_STALL_LIMIT) + (
                    1 if seen_count > 3 else 0
                )
                self.total_stalls = max(self.total_stalls, _CONSECUTIVE_STALL_LIMIT) + (
                    1 if seen_count > 3 else 0
                )
                self.goto_route_counts[goto_route] = seen_count + 1
                turn["stalled"] = self.total_stalls
                if self.consecutive_stalls > _CONSECUTIVE_STALL_LIMIT or self.total_stalls > _TOTAL_STALL_LIMIT:
                    return LoopVerdict("block", "goto_cycle")
                if turn.get("stalled_summary_at") is None:
                    turn["stalled_summary_at"] = taken
                return LoopVerdict(
                    "force_finish",
                    "goto_cycle",
                    "未执行：本轮已连续多次重复跳转同一页面但未取得新进展。"
                    "下一步只允许调用 finish：把已核实的数据照实写出，未完成的页面部分用 cannot 如实说明。",
                )

        # Layer 1 exact (semantic_state, semantic_action) edge revisit.
        edge = (pre_sem, action_key)
        if edge in self.seen_edges:
            # Allow one re-check when the edge genuinely transitioned to another view
            # whose full observation has since been elided from the 2-observation context
            # window (e.g. A->B->C->A->B tab review or closing and reopening a dialog).
            dest_sem = self.edge_dest.get(edge)
            dest_evicted = (
                dest_sem is not None
                and dest_sem != pre_sem
                and (self.obs_seq - self.state_last_obs_seq.get(dest_sem, 0)) >= 2
            )
            if dest_evicted and self.edge_revisits.get(edge, 0) == 0 and self.revisit_streak < 3:
                self.edge_revisits[edge] = 1
                return LoopVerdict("allow")
            self.consecutive_stalls += 1
            self.total_stalls += 1
            turn["stalled"] = self.total_stalls
            if self.consecutive_stalls > _CONSECUTIVE_STALL_LIMIT or self.total_stalls > _TOTAL_STALL_LIMIT:
                return LoopVerdict("block", "same_edge")
            if self.consecutive_stalls >= _CONSECUTIVE_STALL_LIMIT or self.total_stalls >= _TOTAL_STALL_LIMIT:
                if turn.get("stalled_summary_at") is None:
                    turn["stalled_summary_at"] = taken
                reason_lead = (
                    "未执行：这一步在同样的页面状态下已经连续重复三次，没有带来进展。"
                    if self.consecutive_stalls >= _CONSECUTIVE_STALL_LIMIT
                    else "未执行：本轮多次页面操作反复停滞，没有带来进展。"
                )
                return LoopVerdict(
                    "force_finish",
                    "same_edge",
                    reason_lead + "下一步只允许调用 finish：把已核实的数据照实写出，未完成的页面部分用 cannot 如实说明。",
                )
            last_idx = None
            for i in range(len(self.action_history) - 1, -1, -1):
                h_pre, h_action, _, _ = self.action_history[i]
                if h_pre == pre_sem and h_action == action_key:
                    last_idx = i
                    break
            if last_idx is not None and last_idx < len(self.action_history) - 1:
                cycle_descs = [d for _, _, _, d in self.action_history[last_idx:]]
                trace_block = _format_untrusted_trace(cycle_descs, repeated=desc)
                msg = (
                    "未执行：检测到页面操作循环，这一步在同样的页面状态下已经做过，没有带来进展。\n"
                    f"{trace_block}\n"
                    "以上视图或路径均已核查过且未产生新结果。请跳出该循环：改用只读查询工具/接口、调整筛选条件、切换到其它相关页面，或直接调用 finish 如实说明。"
                )
            else:
                trace_block = _format_untrusted_trace([], repeated=desc)
                msg = (
                    "未执行：这一步在同样的页面状态下已经做过，没有带来进展。\n"
                    f"{trace_block}\n"
                    "该操作未引起页面变化，请换一种做法（检查是否需先展开/选下拉/先 scroll 定位控件，用 input 直接填值、用 select 选，或改用只读查询工具/其它范围核实），或者调用 finish 如实说明。"
                )
            return LoopVerdict("nudge", "same_edge", msg)

        # Layer 2 pre-dispatch stagnant periodic cycle (P * 3 + P[0]).
        if name != "observe" and _find_stagnant_period(
            self.action_history, next_action=action_key, min_repeats=3,
        ):
            already_forced = (
                self.consecutive_stalls >= _CONSECUTIVE_STALL_LIMIT
                or self.total_stalls >= _TOTAL_STALL_LIMIT
            )
            self.consecutive_stalls = max(self.consecutive_stalls, _CONSECUTIVE_STALL_LIMIT) + (
                1 if already_forced else 0
            )
            self.total_stalls = max(self.total_stalls, _CONSECUTIVE_STALL_LIMIT) + (
                1 if already_forced else 0
            )
            turn["stalled"] = self.total_stalls
            if self.consecutive_stalls > _CONSECUTIVE_STALL_LIMIT or self.total_stalls > _TOTAL_STALL_LIMIT:
                return LoopVerdict("block", "periodic_cycle")
            if turn.get("stalled_summary_at") is None:
                turn["stalled_summary_at"] = taken
            return LoopVerdict(
                "force_finish",
                "periodic_cycle",
                "未执行：页面操作已连续多轮重复相同动作序列但未取得新进展。"
                "下一步只允许调用 finish：把已核实的数据照实写出，未完成的页面部分用 cannot 如实说明。",
            )

        return LoopVerdict("allow")

    def record_after(
        self,
        *,
        name: str,
        args: dict,
        target,
        pre_obs,
        post_obs,
        result,
        turn,
        taken: int,
    ) -> LoopVerdict:
        """Post-dispatch trajectory recording, recovery forgiveness, revisit streak, and soft nudges."""
        if getattr(result, "error_code", "") in _TRANSIENT_LOOP_ERRORS:
            return LoopVerdict("allow")
        if (
            getattr(result, "dispatch", "") == "not_dispatched"
            and getattr(result, "state", "") == "refused"
            and getattr(result, "error_code", "") == "invalid_target"
        ):
            # Pre-dispatch target validation refusals (e.g. row_binding_unreadable)
            # never touched the browser and may carry explicit recovery guidance
            # (re-observe / ground target, then retry).
            return LoopVerdict("allow")
        pre_sem = semantic_state_digest(pre_obs)
        if not self.visited_states and pre_obs is not None:
            self.visited_states.add(pre_sem)
            self.state_last_obs_seq[pre_sem] = self.obs_seq
            self.visited_structs.add(structural_state_digest(pre_obs))
            pre_route = _observation_route_key(pre_obs)
            if pre_route:
                self.seen_routes.add(pre_route)
        post_sem = semantic_state_digest(post_obs)
        post_struct = structural_state_digest(post_obs)
        if name == "observe":
            if post_obs is not None:
                self.obs_seq += 1
                self.state_last_obs_seq[post_sem] = self.obs_seq
                self.visited_states.add(post_sem)
                self.visited_structs.add(post_struct)
            if pre_obs is not None and getattr(pre_obs, "render_state", "") == "pending":
                self.consecutive_noop_observes = 0
            elif post_sem != pre_sem:
                self.consecutive_noop_observes = 0
                self.consecutive_stalls = 0
            else:
                self.consecutive_noop_observes += 1
            return LoopVerdict("allow")
        self.consecutive_noop_observes = 0
        action_key = semantic_action_key(name, args, target, pre_obs)
        desc = _step_descriptor(name, args, target)

        # Reset goto route counts whenever a genuinely novel route is reached.
        post_route = _observation_route_key(post_obs)
        novel_route = bool(post_route and post_route not in self.seen_routes)
        if novel_route:
            self.seen_routes.add(post_route)
            self.goto_route_counts.clear()
        novel_struct = post_obs is not None and post_struct not in self.visited_structs
        if post_obs is not None:
            self.obs_seq += 1
            self.state_last_obs_seq[post_sem] = self.obs_seq
            self.visited_structs.add(post_struct)
        goto_route = goto_cycle_route(name, args)
        if goto_route and not turn.get("handoff"):
            self.goto_route_counts[goto_route] = self.goto_route_counts.get(goto_route, 0) + 1

        edge = (pre_sem, action_key)
        self.seen_edges.add(edge)
        if post_obs is not None:
            self.edge_dest[edge] = post_sem

        self.action_history.append((pre_sem, action_key, post_struct, desc))
        if len(self.action_history) > 32:
            del self.action_history[:-32]

        # Layer 1 aperiodic wandering detector + post-recovery consecutive_stalls forgiveness.
        if getattr(result, "state", "") == "completed" and name not in {"scroll", "observe"}:
            if post_sem in self.visited_states:
                self.revisit_streak += 1
            else:
                self.visited_states.add(post_sem)
                self.revisit_streak = 0
                if novel_route or novel_struct:
                    self.consecutive_stalls = 0
            if self.revisit_streak >= 5:
                self.consecutive_stalls = max(self.consecutive_stalls, _CONSECUTIVE_STALL_LIMIT)
                self.total_stalls = max(self.total_stalls, _CONSECUTIVE_STALL_LIMIT)
                turn["stalled"] = self.total_stalls
                if turn.get("stalled_summary_at") is None:
                    turn["stalled_summary_at"] = taken
                return LoopVerdict(
                    "force_finish",
                    "revisit_streak",
                    "\n提示：页面已连续多次在之前访问过的状态间来回切换，未产生新进展。"
                    "下一步只允许调用 finish：把已核实的数据照实写出，未完成的页面部分用 cannot 如实说明。",
                )
            if self.revisit_streak == 4:
                recent_descs = [d for _, _, _, d in self.action_history[-min(self.revisit_streak, _MAX_TRACE_STEPS):]]
                trace_block = _format_untrusted_trace(recent_descs)
                return LoopVerdict(
                    "nudge",
                    "revisit_streak",
                    "\n提示：最近连续多步操作均回到之前访问过的页面状态，没有带来进展。\n"
                    f"{trace_block}\n"
                    "请跳出当前视图范围，改用只读查询工具/接口、调整筛选条件、切换到其它相关页面，或直接调用 finish 如实说明。",
                )
        elif post_obs is not None:
            self.visited_states.add(post_sem)

        # Early non-blocking diagnostic hint on the 3rd plain goto to the same route without visiting a new route.
        if goto_route and not turn.get("handoff") and self.goto_route_counts.get(goto_route, 0) == 3:
            return LoopVerdict(
                "nudge",
                "goto_cycle",
                "\n提示：本轮已连续三次跳转回同一页面而未进入新页面；"
                "若当前页未找到目标，请改用只读查询工具/接口或切换到其它相关页面，再次重复跳转同一页面将触发收口总结。",
            )

        # Layer 2 soft post-dispatch nudge after 2 stagnant repetitions on noisy pages.
        if name != "observe":
            period_descs = _find_stagnant_period(self.action_history, next_action=None, min_repeats=2)
            if period_descs:
                trace_block = _format_untrusted_trace(list(period_descs))
                return LoopVerdict(
                    "nudge",
                    "periodic_cycle",
                    "\n提示：最近连续两轮重复了相同的页面操作序列且页面结构未取得新进展。\n"
                    f"{trace_block}\n"
                    "请跳出该重复序列：改用只读查询工具/接口、调整筛选条件、切换到其它相关页面，或直接调用 finish 如实说明。",
                )

        return LoopVerdict("allow")
