"""Turn closing and delivery verification extracted verbatim from `slim_loop.py`."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from web_operation_agent.execution.draft_handoff import unrestorable_form
from web_operation_agent.execution.list_order import (
    DeliveredList,
    build_delivered_items_from_rows,
    check_answer_list_order,
    extract_delivered_list_from_answer,
    extract_delivered_list_from_observation,
    extract_delivered_list_from_text,
    reorder_answer_to_default,
)
from web_operation_agent.execution.model_loop import ModelDrivenTurnExecutor
from web_operation_agent.execution.model_loop_contracts import DeliveryFeedback
from web_operation_agent.privacy import (
    BASELINE_SESSION_HANDOFFS,
    has_unredacted_sensitive_assignment,
)

from web_operation_agent.execution.turn_tables import TurnReadError
from ..writes.live_forms import SUBMIT_WORDS, plain
from ..writes.write_intent import WriteIntent
from .page_prompts import _control_name, _words
from .procedures import _business_scope, build_handoff_facts


_NON_SUBMIT_HANDOFF_RE = re.compile(r"取消|关闭|返回|重置|搜索|查询|清空")
_SUBMIT_SUFFIX_PREFIX_WORDS = ("保存", "提交", "确认", "确定")


def _is_submit_handoff_label(label: object) -> bool:
    """Recognize standalone or compound submit/save button labels for post-handoff watch."""
    p = plain(label)
    if not p or _NON_SUBMIT_HANDOFF_RE.search(p):
        return False
    return p in SUBMIT_WORDS or any(
        p.startswith(word) or p.endswith(word) for word in _SUBMIT_SUFFIX_PREFIX_WORDS
    )


def _matches_actionable_submit_control(obs, label: object) -> bool:
    """Reject non-button/query controls matching `label` when present in `obs`."""
    elements = getattr(obs, "elements", None) or ()
    target = str(label or "")
    named = [
        e for e in elements
        if (e.name.splitlines()[0][:60] if e.name else "(控件)") == target
    ]
    if not named:
        return True
    return any(
        (e.role in {"button", "link", "menuitem", "switch"} or e.tag in {"button", "a"})
        and e.attrs.get("page_control") != "query"
        for e in named
    )


def _normalize_input_options(options) -> list[dict[str, str]]:
    if not isinstance(options, list) or not (2 <= len(options) <= 4):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for idx, opt in enumerate(options, start=1):
        if not isinstance(opt, dict):
            return []
        label = str(opt.get("label") or "").strip()
        if not label or label in seen:
            return []
        seen.add(label)
        item: dict[str, str] = {
            "id": str(opt.get("id") or f"opt_{idx}").strip()[:64],
            "label": label[:120],
        }
        prompt = str(opt.get("prompt") or "").strip()
        if prompt:
            item["prompt"] = prompt[:500]
        out.append(item)
    return out


def _handoff_key(observation, marked: str):
    """The (scope, instance) key of the form holding the marked control, else "row"."""
    for element in getattr(observation, "elements", ()):
        if _control_name(element) == marked and _business_scope(element.attrs.get("form_scope")):
            return (element.attrs.get("form_scope"),
                    element.attrs.get("form_lifetime") or element.attrs.get("form_instance") or "")
    return "row"


_LIST_ENDPOINT_SUFFIX_RE = re.compile(r"(?:/page|/list|/tree|/simple-list|/list-all-simple|-simple)$", re.I)


def _match_turn_list_table(
    tables_store,
    answer: str,
    *,
    min_matches: int = 2,
    prefix_limit: int | None = None,
) -> tuple[str, list[dict], dict, list[int]] | None:
    """Find the most recently populated TurnTable/query matching rows in ``answer``."""
    if tables_store is None or not hasattr(tables_store, "latest_list_tables"):
        return None
    best = None
    best_count = 0
    for ref, rows, meta in tables_store.latest_list_tables():
        check = check_answer_list_order(answer, rows, prefix_limit=prefix_limit)
        matched = check["matched_indices"]
        if len(matched) < min_matches:
            continue
        if len(matched) > best_count:
            best = (ref, rows, meta, matched)
            best_count = len(matched)
    return best


_PAGE_OBLIGATION = re.compile(
    r"调出|(?:帮我|请)?(?:打开|进入|跳转到?|定位到?|切到|切换到)[^，。；！？?\n]{0,24}"
    r"(?:页面|列表页?|详情|台账|看板|页签|栏目|菜单|视图|界面)"
    r"|在[^，。；！？?\n]{0,12}(?:页面|列表页?|台账)(?:上|里|中)?(?:筛选|过滤|按条件筛)"
)
_META_PAGE_QUESTION = re.compile(r"(?:怎么|如何|怎样|能否|能不能|是否|为什么)[^，。；！？?\n]{0,12}(?:打开|调出|进入|跳转|切到)")
_NEGATED_PAGE_OBLIGATION = re.compile(
    r"(?:不要|不用|无需|无须|不必|不需|别|勿)[^，。；！？?\n]{0,8}(?:打开|调出|进入|跳转|定位|切到|切换|筛选)"
)
_ALREADY_SATISFIED = re.compile(r"已是|已经为|已经是|无需修改|原本就是|保持一致|未发生变化")
_WRITE_UNEXECUTED = re.compile(
    r"未(?:执行|完成|成功|修改|写入)"
    r"|未(?:提交|保存)(?!(?:的|状态|单据|凭证|报销|申请|审批|订单|合同|记录|\s*[、,，/（(]|\s*\d))"
    r"|尚未(?!审核|审批|入库|出库|付款|收款|发货|开票|结算|回款|分配|领取)"
    r"|未能"
)
_WRITE_CLAIMED = re.compile(
    r"(?:"
    r"(?:已(?:为您|经|成功)(?:成功)?[^，。；！？\n]{0,16}?(?:处理|完成|修改|更新|更改|改为|改成|设为|置为|新建|创建|添加|"
    r"删除|关闭|启用|停用|审批|审核|反审批|提交|保存|写入|清空|分配|领取|放入公海|登记|记入))"
    r"|"
    r"(?:已[^，。；！？|\n]{0,16}?(?:修改|更新|更改|改为|改成|设为|置为|新建|创建|添加|删除|清空|分配|领取|放入公海|写入|登记|记入))"
    r"|"
    r"(?:已(?:把|将|对|替|给)[^，。；！？|\n]{1,20}?(?:处理|完成|关闭|启用|停用|审批|审核|反审批|提交|保存))"
    r"|"
    r"(?:已(?:处理|完成|关闭|启用|停用|审批|审核|反审批|提交|保存)"
    r"(?!(?:的|通过|拒绝|驳回|\s*(?:[|｜:：—*\-_`()（）【】\[\]、,，;；/]|\d|共|合计|总计|笔数|张数|条数|数量|金额|状态|单据|凭证|记录|订单|合同|流程|客户|任务|账号|商品|产品|活动|员工|用户|供应商|仓库|部门|岗位|线索|商机|联系人|优惠券|明细|条目))))"
    r")(?!的)"
)
_WRITE_HANDOFF_DISCLAIMER = re.compile(r"尚未提交|未提交|手动点击|预填")
_QUESTION_PROMPT = re.compile(r"[?？]|什么|哪些|多少|几个|能否|能不能|是否|为什么|怎么|如何|查一下|查询|统计|列出")
_PURE_OPEN_PAGE_RE = re.compile(
    r"^(?:请|帮我|麻烦|我想|我要|给我|能不能帮我|可以帮我)?\s*"
    r"(?:打开|进入|跳转到?|切到|切换到|定位到?|回到|前往|去到?)\s*"
    r"(?:一下|下)?\s*([^\n]{2,40})$"
)
_NON_PURE_PAGE_OPEN_RE = re.compile(
    r"[，,、；;]|(?:并且?|然后|接着|之后|顺便|同时|再去?|再帮我|还要|以及)|"
    r"筛选|过滤|调出|搜索|查询|查一下|查看|看下|看看|统计|列出|排序|重置|翻页|翻到|下一页|上一页|展开|点击|"
    r"新建|新增|创建|添加|编辑|修改|更新|删除|作废|审批|审核|提交|保存|预填|填写|办理|导出|"
    r"详情|页签|标签页|弹窗|表单|第\s*\d+|#\d+|\d{2,}|状态为|属于|等于|大于|小于|本月|今天|今年|最近|"
    r"[?？]|什么|哪些|多少|几个"
)
_PAGE_NOUN_SUFFIX_RE = re.compile(r"(?:列表页|页面|列表|界面|菜单|视图|页)$")


def _normalize_page_name(text: str) -> str:
    clean = re.sub(r"[\s「」“”\"'‘’【】()（）]+", "", str(text or "")).lower()
    stripped = _PAGE_NOUN_SUFFIX_RE.sub("", clean)
    return stripped if len(stripped) >= 2 else clean


def _has_active_list_filters(obs) -> bool:
    """True when the live observation shows active list filters, facets, or page > 1."""
    if getattr(obs, "page_facets", None):
        return True
    page_read = getattr(obs, "page_read", None)
    if isinstance(page_read, dict):
        try:
            if int(page_read.get("page") or 1) > 1:
                return True
        except (TypeError, ValueError):
            return True
    page_query = getattr(obs, "page_query", None)
    if isinstance(page_query, dict):
        params = page_query.get("parameters")
        if isinstance(params, dict) and any(
            k not in {"pageNo", "pageSize"} and str(v or "").strip()
            for k, v in params.items()
        ):
            return True
    return False


def _already_on_requested_page(executor, s, prompt: str, facts: dict) -> bool:
    """True only when a pure page-open request already matches the live ready route."""
    if facts.get("home") or facts.get("masked"):
        return False
    obs = getattr(s, "obs", None)
    if obs is None or getattr(obs, "render_state", "") != "ready":
        return False
    route = str(getattr(obs, "page_route", "") or "").strip()
    parsed = urlsplit(getattr(obs, "url", "") or "")
    if not route or route != parsed.path or parsed.query or "/detail/" in route:
        return False
    if _has_active_list_filters(obs):
        return False
    said = _words(prompt or "").strip().rstrip("。！! ")
    if not said or _NON_PURE_PAGE_OPEN_RE.search(said):
        return False
    match = _PURE_OPEN_PAGE_RE.match(said)
    if not match:
        return False
    wanted = _normalize_page_name(match.group(1))
    if len(wanted) < 2:
        return False
    labels: list[str] = []
    knowledge = (
        getattr(getattr(executor, "procedures", None), "knowledge", None)
        or getattr(executor, "knowledge", None)
    )
    if knowledge is not None:
        menu = getattr(knowledge, "_menu", None)
        if not menu and callable(getattr(knowledge, "_load", None)):
            try:
                knowledge._load()
                menu = getattr(knowledge, "_menu", None)
            except Exception:
                menu = None
        for item in menu or ():
            if isinstance(item, dict) and item.get("path") == route:
                leaf = str(item.get("leaf") or "").strip()
                if leaf:
                    labels.append(leaf)
                full_name = str(item.get("name") or "").strip()
                if full_name:
                    labels.append(full_name.split(">")[-1].strip())
                    labels.append(full_name.replace(">", ""))
    raw_title = str(getattr(obs, "title", "") or "").strip()
    if raw_title:
        labels.append(re.split(r"\s*[-|—]\s*", raw_title)[0].strip())
    for label in labels:
        norm = _normalize_page_name(label)
        if len(norm) >= 2 and wanted == norm:
            return True
    return False


def _requires_page_delivery(prompt: str) -> bool:
    said = _words(prompt or "").strip()
    if not said:
        return False
    for clause in re.split(r"[，,；;。！？!\n]+", said):
        if not clause or not _PAGE_OBLIGATION.search(clause):
            continue
        if _META_PAGE_QUESTION.search(clause) or _NEGATED_PAGE_OBLIGATION.search(clause):
            continue
        return True
    return False


def _closing(self, s, turn, args, *, super_closing=None):
    args = super_closing(s, turn, args) if super_closing is not None else ModelDrivenTurnExecutor._closing(self, s, turn, args)
    ctx = self._ctx()
    table_ctx = ctx.turn_tables
    table_ref = str(args.get("table_ref") or "").strip()
    if args.get("status") == "done" and table_ctx is not None and not ctx.explicit_sort and not table_ref:
        matched_tbl = _match_turn_list_table(
            table_ctx[0],
            str(args.get("answer") or ""),
            min_matches=(1 if ctx.prefix_limit is not None else 2),
            prefix_limit=ctx.prefix_limit,
        )
        if matched_tbl is not None:
            m_ref, m_rows, _m_meta, _m_indices = matched_tbl
            chk = check_answer_list_order(str(args.get("answer") or ""), m_rows, prefix_limit=ctx.prefix_limit)
            if not chk["in_order"] or not chk["prefix_ok"]:
                repaired, changed = reorder_answer_to_default(
                    str(args.get("answer") or ""),
                    m_rows,
                    prefix_limit=ctx.prefix_limit,
                )
                if changed:
                    args = {**args, "answer": repaired}
                    s.ledger.append(
                        "list_order_enforced",
                        stage="delivery_rewrite",
                        table_ref=m_ref,
                        prefix_limit=ctx.prefix_limit,
                    )
    if table_ref:
        exported = self._resolve_finish_table(s, args)
        if exported is not None:
            turn["finish_table"] = exported
            setattr(s, "finish_table", exported)
            trace = getattr(self, "_trace", None)
            if trace is not None and hasattr(trace, "record_delivery") and not turn.get("finish_table_trace_recorded"):
                try:
                    trace.record_delivery(
                        reference=table_ref,
                        projection=exported,
                        rendered_text=str(args.get("answer") or ""),
                        presented_records=len(exported["rows"]),
                        presentation_complete=len(exported["rows"]) >= exported["total_rows"],
                        source_reference=table_ref,
                        structured_table=exported,
                    )
                    turn["finish_table_trace_recorded"] = True
                except Exception:
                    pass
            receipt = table_ctx[0].receipt_for_table_ref(table_ref) if table_ctx else ""
            s.ledger.append("finish_table_attached", ref=table_ref, rows=len(exported["rows"]),
                            total_rows=exported["total_rows"], receipt=receipt)
            if table_ctx and hasattr(s, "delivered_list"):
                ref_data = table_ctx[0].rows_for_ref(table_ref)
                if ref_data is not None:
                    ref_rows, ref_meta = ref_data
                    items = build_delivered_items_from_rows(ref_rows)
                    if items:
                        src_path = str(ref_meta.get("path") or ref_meta.get("title") or "")
                        entity = src_path.removeprefix("/admin-api/").rsplit("/", 1)[0] if "/" in src_path else ""
                        delivered = DeliveredList(
                            entity=entity,
                            source_path=src_path,
                            label=str(ref_meta.get("title") or src_path or table_ref)[:200],
                            total_rows=int(exported.get("total_rows") or len(ref_rows)),
                            ordered_by_user=ctx.explicit_sort,
                            items=items,
                        )
                        s.delivered_list = delivered.to_dict()
                        s.ledger.append(
                            "delivered_list_recorded",
                            count=len(delivered.items),
                            total_rows=delivered.total_rows,
                            source_path=delivered.source_path,
                            ordered_by_user=delivered.ordered_by_user,
                        )
    elif args.get("status") == "done" and table_ctx is not None and hasattr(s, "delivered_list"):
        binding = getattr(ctx, "ordinal_binding", None)
        min_rec = 2 if (binding is not None and getattr(binding, "status", "") == "bound") else 1
        matched_tbl = _match_turn_list_table(
            table_ctx[0],
            str(args.get("answer") or ""),
            min_matches=min_rec,
            prefix_limit=ctx.prefix_limit,
        )
        if matched_tbl is not None:
            m_ref, m_rows, m_meta, _m_indices = matched_tbl
            src_path = str(m_meta.get("path") or m_meta.get("title") or "")
            is_list_source = bool(m_ref.startswith("q") or _LIST_ENDPOINT_SUFFIX_RE.search(src_path))
            if is_list_source:
                entity = src_path.removeprefix("/admin-api/").rsplit("/", 1)[0] if "/" in src_path else ""
                delivered = extract_delivered_list_from_answer(
                    str(args.get("answer") or ""),
                    m_rows,
                    entity=entity,
                    source_path=src_path,
                    label=str(m_meta.get("title") or src_path or m_ref)[:200],
                    total_rows=int(m_meta.get("total") or m_meta.get("total_rows") or len(m_rows)),
                    ordered_by_user=ctx.explicit_sort,
                    prefix_limit=ctx.prefix_limit,
                )
                if delivered is not None and (binding is None or getattr(binding, "status", "") != "bound" or len(delivered.items) >= 2):
                    s.delivered_list = delivered.to_dict()
                    s.ledger.append(
                        "delivered_list_recorded",
                        count=len(delivered.items),
                        total_rows=delivered.total_rows,
                        source_path=delivered.source_path,
                        ordered_by_user=delivered.ordered_by_user,
                    )
    if args.get("status") == "done" and hasattr(s, "delivered_list") and getattr(s, "delivered_list", None) is None and not turn.get("written"):
        binding = getattr(ctx, "ordinal_binding", None)
        already_bound = binding is not None and getattr(binding, "status", "") == "bound"
        if not already_bound:
            obs = getattr(s, "obs", None)
            if obs is not None:
                obs_route = str(getattr(obs, "page_route", "") or urlsplit(getattr(obs, "url", "") or "").path).strip()
                obs_record_route = str(getattr(obs, "record_route", "") or "").strip()
                has_dialog = any(
                    str((getattr(e, "attrs", None) or {}).get("form_scope", "")).startswith("dialog")
                    or getattr(e, "role", "") == "dialog"
                    for e in getattr(obs, "elements", ()) or ()
                )
                if obs_route.rstrip("/") not in {"", "/index"} and not has_dialog and not (obs_record_route and obs_record_route == obs_route):
                    page_read_meta = getattr(obs, "page_read", None)
                    obs_source_path = str((page_read_meta.get("path") if isinstance(page_read_meta, dict) else "") or obs_route).strip()[:240]
                    obs_entity = obs_source_path.removeprefix("/admin-api/").rsplit("/", 1)[0] if "/" in obs_source_path else ""
                    obs_list = extract_delivered_list_from_observation(
                        obs,
                        entity=obs_entity,
                        source_path=obs_source_path,
                        ordered_by_user=ctx.explicit_sort,
                    )
                    min_obs_rows = 1 if isinstance(page_read_meta, dict) else 2
                    if obs_list is not None and len(obs_list.items) >= min_obs_rows:
                        s.delivered_list = obs_list.to_dict()
                        s.ledger.append(
                            "delivered_list_recorded",
                            source="page_table",
                            count=len(obs_list.items),
                            total_rows=obs_list.total_rows,
                            source_path=obs_list.source_path,
                            ordered_by_user=obs_list.ordered_by_user,
                        )
            if getattr(s, "delivered_list", None) is None:
                page_read = getattr(obs, "page_read", None) if obs is not None else None
                read_path = page_read.get("path") if isinstance(page_read, dict) else ""
                obs_route = str(getattr(obs, "page_route", "") or urlsplit(getattr(obs, "url", "") or "").path).strip() if obs is not None else ""
                fallback_path = str(read_path or obs_route or "").strip()[:240]
                fallback_entity = fallback_path.removeprefix("/admin-api/").rsplit("/", 1)[0] if "/" in fallback_path else ""
                fallback_label = str(getattr(obs, "title", "") or fallback_path or "")[:200] if obs is not None else ""
                raw_total = page_read.get("total") if isinstance(page_read, dict) else 0
                fallback_total = raw_total if isinstance(raw_total, int) and not isinstance(raw_total, bool) else 0
                text_list = extract_delivered_list_from_text(
                    str(args.get("answer") or ""),
                    entity=fallback_entity,
                    source_path=fallback_path,
                    label=fallback_label,
                    total_rows=fallback_total,
                    ordered_by_user=ctx.explicit_sort,
                )
                if text_list is not None:
                    s.delivered_list = text_list.to_dict()
                    s.ledger.append(
                        "delivered_list_recorded",
                        source="text_list",
                        count=len(text_list.items),
                        total_rows=text_list.total_rows,
                        source_path=text_list.source_path,
                        ordered_by_user=text_list.ordered_by_user,
                    )
    if args.get("status") == "need_input" and args.get("options"):
        normalized = _normalize_input_options(args.get("options"))
        if normalized:
            turn["input_options"] = normalized
            setattr(s, "input_options", normalized)
    handoff_facts = getattr(self._ctx(), "handoff_facts", None) or turn.get("handoff_facts")
    if handoff_facts is None and (turn.get("applied_fields") or turn.get("rejected_fields") or turn.get("restricted_fields")
                                  or (turn.get("handoff") and getattr(s, "obs", None) is not None)):
        handoff_facts = build_handoff_facts(turn, getattr(s, "obs", None))
    if handoff_facts is not None:
        turn["handoff_facts"] = handoff_facts
        setattr(s, "handoff_facts", handoff_facts)
        setattr(s, "handoff_payload", handoff_facts)
    if args.get("status") == "done":
        self._prune_noop_update_form_state(s, turn)
    if (args.get("status") == "done"
            and getattr(getattr(self, "procedures", None), "form_fill", None)
            and not turn.get("submit_started")
            and not turn.get("written")
            and not turn.get("submit_handoff_blocked")):
        label = self._default_handoff(s, turn)
        if label:
            turn["_default_handoff_label"] = label
        else:
            said = str(args.get("answer") or "")
            if not ("尚未提交" in said or "还没有提交" in said or "没有提交" in said or "停在提交前" in said):
                note = "表单已按你的要求填写，但程序没能核验并标出提交按钮；尚未提交，请核对表单后自己提交。"
                args = {**args, "answer": (said.rstrip() + "\n\n" + note).strip()}
    return self._close_with_notes(s, turn, args)

def _close_with_notes(self, s, turn, args):
    """The two additions a closing answer may still need."""
    unrestorable = next(iter((turn.get("unrestorable_forms") or {}).values()), None)
    said = str(args.get("answer") or "")
    if unrestorable is not None and "无法还原" not in said:
        effects = "；".join(str(e) for e in (unrestorable.get("effects") or ())[:8]) \
                  or str(unrestorable.get("detail") or "")
        args = {**args, "answer": (said.rstrip()
                + "\n\n未标出提交按钮：表单打开时页面自动修改了字段且无法还原，"
                + (f"直接保存会把 {effects}；" if effects else "直接保存会带入未核对的变化；")
                + "请核对后自己提交。").strip()}
    if self.native_submit is not None and not turn.get("handoff_button") and not turn.get("submit_handoff_blocked"):
        handoff = turn.get("handoff")
        btn_label = ""
        if isinstance(handoff, tuple) and len(handoff) > 1 and handoff[1]:
            btn_label = str(handoff[1])
        elif turn.get("verified_highlight_handoff"):
            btn_label = str(turn.get("verified_highlight_handoff") or "")
        if btn_label:
            turn["handoff_button"] = btn_label
            if not turn.get("handoff_target_key") and getattr(s, "obs", None) is not None:
                hkey = _handoff_key(s.obs, btn_label)
                turn["handoff_target_key"] = hkey
            mark_fn = getattr(self.native_submit, "user_write_mark", None)
            if turn.get("handoff_mark") is None and callable(mark_fn):
                turn["handoff_mark"] = mark_fn()
    if turn.get("handoff_target_key") is not None:
        self._ensure_handoff_target_prefixes(s, turn, turn.get("handoff_target_key"))
    will_await = (
        unrestorable is None
        and not turn.get("submit_handoff_blocked")
        and not turn.get("handoff_awaited")
        and args.get("status") in ("done", "cannot")
        and self._submit_allowed(turn)
        and bool(turn.get("handoff_button") or turn.get("handoff"))
        and callable(getattr(self.native_submit, "user_write_mark", None))
        and callable(getattr(self.native_submit, "user_write_event", None))
    )
    if not will_await:
        label = turn.get("_default_handoff_label") or ""
        said_now = str(args.get("answer") or "")
        if (args.get("status") == "done" and label
                and not ("尚未提交" in said_now or "还没有提交" in said_now
                         or "没有提交" in said_now or "停在提交前" in said_now)):
            note = f"「{label}」已标出（尚未提交）。"
            args = {**args, "answer": (said_now.rstrip() + "\n\n" + note).strip()}
    return args

def _after_verified_finish(self, s, turn, args):
    """Run user-save wait & readback only after pre-close checks approve the finish draft."""
    unrestorable = next(iter((turn.get("unrestorable_forms") or {}).values()), None)
    pressed = ""
    if (unrestorable is None
            and not turn.get("submit_handoff_blocked")
            and not turn.get("handoff_awaited")
            and args.get("status") in ("done", "cannot")
            and self._submit_allowed(turn)
            and (turn.get("handoff_button") or turn.get("handoff"))):
        pressed = self._await_handoff_press(s, turn)
    outcome = turn.get("handoff_wait_outcome")
    if pressed:
        args = {**args, "answer": (str(args.get("answer") or "").rstrip() + "\n\n" + pressed).strip()}
    if outcome in ("rejected", "no_press", "readback_failed"):
        turn["handoff_incomplete"] = True
        args = {**args, "status": "cannot"}
    elif outcome != "verified":
        label = turn.get("_default_handoff_label") or ""
        said_now = str(args.get("answer") or "")
        if (args.get("status") == "done" and label
                and not ("尚未提交" in said_now or "还没有提交" in said_now
                         or "没有提交" in said_now or "停在提交前" in said_now)):
            note = f"「{label}」已标出（尚未提交）。"
            args = {**args, "answer": (said_now.rstrip() + "\n\n" + note).strip()}
    return args

def _finish_tool(self, turn, *, super_finish_tool=None):
    tool = super_finish_tool(turn) if super_finish_tool is not None else ModelDrivenTurnExecutor._finish_tool(self, turn)
    parameters = tool["function"]["parameters"]
    parameters["properties"]["table_ref"] = {
        "type": "string", "minLength": 2, "maxLength": 12,
        "description": "可选：引用 sql 返回的 q1..qN 或 t1..tN 表句柄，由服务端直接渲染完整数据表格。",
    }
    parameters["properties"]["options"] = {
        "type": "array", "minItems": 2, "maxItems": 4,
        "description": "仅 status=need_input 时可选：2 到 4 个让用户直接点选的候选或确认选项。",
        "items": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "minLength": 1, "maxLength": 64},
                "label": {"type": "string", "minLength": 1, "maxLength": 120},
                "prompt": {"type": "string", "minLength": 1, "maxLength": 500},
            },
            "required": ["label"],
            "additionalProperties": False,
        },
    }
    return tool

def _completion_proved(self, s, name, args, result=None, *, target=None, super_completion_proved=None):
    if args.get("answer") and result is not None and result.kind == "page":
        if not any(receipt.action == "handoff_form" and receipt.command_id == result.completion_command
                   for receipt in self._tool_receipts):
            return False
    if super_completion_proved is not None:
        return super_completion_proved(s, name, args, result, target=target)
    return ModelDrivenTurnExecutor._completion_proved(self, s, name, args, result, target=target)

def _finish_feedback(self, s, turn, args, *, super_finish_feedback=None):
    if (args.get("status") in ("done", "cannot")
            and not turn.get("submit_started") and not turn.get("written")):
        self._default_handoff(s, turn)
    if (args.get("status") == "need_input" and turn.get("handoff") is not None
            and not turn.get("need_input_handoff_bounced")):
        turn["need_input_handoff_bounced"] = True
        return DeliveryFeedback(
            "handoff_with_need_input",
            "本轮已标出表单提交按钮，不得与 need_input 同时交付以免触发重复提交；"
            "若已填齐可交接请改为 status='done'，若仍缺必填信息请说明缺项且勿标出提交按钮。",
        )
    mismatch = turn.get("wrong_row_handoff_reason") or self._ordinal_wrong_row_target(turn)
    if args.get("status") == "done" and mismatch is not None and not turn.get("wrong_row_bounced"):
        turn["wrong_row_bounced"] = True
        return DeliveryFeedback(
            "wrong_row_binding",
            f"当前表单或交接目标对应记录 #{mismatch[1]} 与用户指定序号绑定的目标记录 #{mismatch[0]} 不一致，"
            "禁止交付或标出提交按钮；请返回列表核对并重新操作正确的目标记录。",
        )
    if args.get("status") == "done":
        self._prune_noop_update_form_state(s, turn)
    entered = turn.get("draft_form_entries")
    if entered and turn.get("unrestorable_forms"):
        entered = {binding for binding in entered
                   if not (isinstance(binding, tuple) and len(binding) >= 5
                           and unrestorable_form(turn["unrestorable_forms"], binding[2], binding[4]))}
    if args.get("status") == "done" and entered and not turn.get("submit_handoff_blocked"):
        handoff = turn.get("handoff")
        if (not handoff or handoff[0] != self._page_fingerprint(s.obs) or not turn.get("draft_handoff_form")
                or entered != {turn.get("draft_handoff_form")}):
            if self._default_handoff(s, turn):
                receipt = next((r for r in reversed(self._tool_receipts) if r.action == "handoff_form"), None)
                if receipt is not None:
                    submit = receipt.args_echo.get("submit", {})
                    targets = [e for e in receipt.observation.elements if isinstance(submit, dict)
                               and e.role == "button" and plain(e.name) == plain(str(submit.get("label") or ""))
                               and e.attrs.get("form_scope") == submit.get("scope")]
                    if len(targets) == 1:
                        turn["draft_handoff_form"] = self._handoff_form_binding(receipt.observation, targets[0])
            if (not turn.get("handoff") or turn["handoff"][0] != self._page_fingerprint(s.obs)
                    or entered != {turn.get("draft_handoff_form")}):
                return DeliveryFeedback("draft_handoff_required",
                    "已填写的业务表单尚未完成同一实时表单的回读与提交控件交接。"
                    "请核对当前表单，用 fill_fields 的 then_highlight 完成审核交接；"
                    "不能交接时用 cannot 如实说明，不能仅凭填写或普通高亮声称完成。")
    feedback = (super_finish_feedback(s, turn, args)
                if super_finish_feedback is not None
                else ModelDrivenTurnExecutor._finish_feedback(self, s, turn, args))
    if feedback:
        return feedback
    ctx = self._ctx()
    table_ctx = ctx.turn_tables
    if args.get("status") == "done":
        answer_text = str(args.get("answer") or "")
        simple_subs = turn.get("simple_list_substitutes") or {}
        main_called = turn.get("main_list_paths_called") or set()
        if (
            not turn.get("written")
            and not turn.get("handoff")
            and not (isinstance(ctx.write_intent, WriteIntent) and ctx.write_intent.mode in {"draft", "save"})
            and not ctx.explicit_sort
            and simple_subs
            and not turn.get("simple_list_bounced")
            and table_ctx is not None
        ):
            matched_simple = _match_turn_list_table(table_ctx[0], answer_text, min_matches=2)
            if matched_simple is not None:
                src_p = "/" + str(matched_simple[2].get("path") or "").lstrip("/")
                if src_p and not src_p.startswith("/admin-api/"):
                    src_p = "/admin-api" + src_p
                sub_main = simple_subs.get(src_p)
                if sub_main and sub_main not in main_called:
                    turn["simple_list_bounced"] = True
                    s.ledger.append("list_order_enforced", stage="simple_list_bounce", simple_path=src_p, main_path=sub_main)
                    return DeliveryFeedback(
                        "list_default_order_source",
                        f"用户未指定自定义排序，请改用应用页面主列表接口 {sub_main} 读取列表默认顺序后再交付。",
                    )
        binding = getattr(ctx, "ordinal_binding", None)
        if (
            binding is not None
            and getattr(binding, "status", "") == "bound"
            and binding.item is not None
            and binding.delivered_list is not None
            and not turn.get("written")
            and not turn.get("ordinal_read_bounced")
        ):
            bound_item = binding.item
            has_bound = (
                (bound_item.display and bound_item.display in answer_text)
                or (bound_item.record_id and bound_item.record_id in answer_text)
            )
            wrong_row = next(
                (
                    other
                    for other in binding.delivered_list.items
                    if other.position != binding.resolved_position
                    and other.display
                    and len(other.display) >= 2
                    and other.display in answer_text
                ),
                None,
            )
            if wrong_row is not None and not has_bound:
                turn["ordinal_read_bounced"] = True
                s.ledger.append(
                    "list_ordinal_override",
                    stage="read_answer_bounce",
                    model_target=wrong_row.display,
                    bound_position=binding.resolved_position,
                    bound_id=bound_item.record_id,
                    bound_display=bound_item.display,
                )
                return DeliveryFeedback(
                    "ordinal_target_mismatch",
                    f"用户要求查看最近交付列表第 {binding.resolved_position} 行（{bound_item.display}），"
                    f"但当前答复引用了其它行（{wrong_row.display}）。请基于第 {binding.resolved_position} 行"
                    f"（{bound_item.display}）的真实读取结果重新作答。",
                )
        if (
            not turn.get("written")
            and not turn.get("handoff")
            and not (isinstance(ctx.write_intent, WriteIntent) and ctx.write_intent.mode in {"draft", "save"})
            and not ctx.explicit_sort
            and not args.get("table_ref")
            and not turn.get("list_order_bounced")
            and table_ctx is not None
        ):
            matched_tbl = _match_turn_list_table(
                table_ctx[0],
                answer_text,
                min_matches=(1 if ctx.prefix_limit is not None else 2),
                prefix_limit=ctx.prefix_limit,
            )
            if matched_tbl is not None:
                m_ref, m_rows, _m_meta, _m_idx = matched_tbl
                chk = check_answer_list_order(answer_text, m_rows, prefix_limit=ctx.prefix_limit)
                if not chk["in_order"] or not chk["prefix_ok"]:
                    turn["list_order_bounced"] = True
                    s.ledger.append(
                        "list_order_enforced",
                        stage="delivery_bounce",
                        table_ref=m_ref,
                        in_order=chk["in_order"],
                        prefix_ok=chk["prefix_ok"],
                        prefix_limit=ctx.prefix_limit,
                    )
                    preview_n = ctx.prefix_limit or min(len(m_rows), 20)
                    preview_items = build_delivered_items_from_rows(m_rows[:preview_n], max_items=preview_n)
                    expected_text = "、".join(f"{it.position}. {it.display}" for it in preview_items)
                    return DeliveryFeedback(
                        "list_delivery_order_mismatch",
                        f"用户未要求重新排序；交付列表须严格按应用默认顺序"
                        + (f"取前 {preview_n} 项" if ctx.prefix_limit else "")
                        + f"（程序核对顺序：{expected_text}）。请按该顺序重新交付。",
                    )
        read_guard = self._check_read_guardrails(s, turn, args, ctx, table_ctx[0]) if table_ctx is not None else None
        if read_guard is not None:
            return read_guard
    if args.get("table_ref"):
        if args.get("status") != "done":
            return DeliveryFeedback("invalid_table_ref", "table_ref 仅可在 status=done 时使用。")
        if self.export_table(str(args["table_ref"])) is None:
            return DeliveryFeedback("invalid_table_ref",
                f"表句柄 {args['table_ref']} 不存在或未生成；请引用 sql 返回的 q1..qN / t1..tN。")
    if args.get("options"):
        if args.get("status") != "need_input":
            return DeliveryFeedback("invalid_input_options", "options 仅可在 status=need_input 时使用。")
        if not _normalize_input_options(args.get("options")):
            return DeliveryFeedback("invalid_input_options", "options 必须包含 2 到 4 个非空且不重复 label 的候选项。")
    page_state = {}

    def page_facts():
        if not page_state:
            route = getattr(s.obs, "page_route", "") or urlsplit(
                getattr(s.obs, "url", "") or "").path
            page_state["home"] = route.rstrip("/") in {"", "/index"}
            page_state["masked"] = any(
                str(getattr(e, "attrs", {}).get("form_scope", "")).startswith("dialog")
                or getattr(e, "role", "") == "dialog"
                for e in getattr(s.obs, "elements", ()) or ())
        return page_state

    if "items" not in args:
        answer_str = str(args.get("answer") or "")
        handoffs = (
            table_ctx[0].handoffs
            if table_ctx is not None
            else (getattr(getattr(self, "knowledge", None), "handoffs", None) or BASELINE_SESSION_HANDOFFS)
        )
        if has_unredacted_sensitive_assignment(answer_str) or handoffs.has_unredacted(answer_str):
            return DeliveryFeedback("delivery_sensitive", "交付内容含凭据；删去后重新交付。")
        if args.get("status") == "done":
            handoff_made = turn.get("handoff")
            if (handoff_made and handoff_made[0] != self._page_fingerprint(s.obs)
                    and re.search(r"交接|标出|高亮|已填|提交按钮", answer_str)):
                return DeliveryFeedback(
                    "delivery_page_handoff",
                    "答复说已交接，但交接的表单或提交按钮已不在用户页上；核对当前页面，必要时重新交接。",
                )
            prompt_text = getattr(getattr(s, "message", None), "text", "") or ""
            words_prompt = _words(prompt_text)
            intent = ctx.write_intent
            is_save_request = (
                (isinstance(intent, WriteIntent) and intent.mode == "save")
                or (
                    turn.get("writes") is not None
                    and bool(re.search(r"修改|更新|更改", words_prompt))
                    and not _QUESTION_PROMPT.search(words_prompt)
                )
            )
            obs_elements = s.obs.elements if s.obs is not None else ()
            has_open_dialog_form = any(
                str(e.attrs.get("form_scope") or "").startswith("dialog")
                and e.attrs.get("page_control") != "query"
                for e in obs_elements
            )
            has_scoped_submit = any(
                _business_scope(e.attrs.get("form_scope"))
                and e.attrs.get("page_control") != "query"
                and e.role == "button"
                and plain(e.name) in SUBMIT_WORDS
                for e in obs_elements
            )
            verified_highlight_handoff = (
                bool(turn.get("marked"))
                and not turn.get("submit_handoff_blocked")
                and bool(_WRITE_HANDOFF_DISCLAIMER.search(answer_str))
                and (
                    turn.get("verified_switch_handoff") == turn.get("marked")
                    or (
                        not turn.get("draft_form_entries")
                        and not _business_scope(turn.get("marked_form_scope"))
                        and not has_open_dialog_form
                        and not has_scoped_submit
                        and _is_submit_handoff_label(turn.get("marked"))
                        and _matches_actionable_submit_control(s.obs, turn.get("marked"))
                    )
                )
            )
            if verified_highlight_handoff:
                turn["verified_highlight_handoff"] = str(turn.get("marked") or "")
            else:
                turn.pop("verified_highlight_handoff", None)
            if (is_save_request
                    and not turn.get("written")
                    and not turn.get("handoff")
                    and not verified_highlight_handoff
                    and not turn.get("submit_started")
                    and not turn.get("review_completion")
                    and getattr(getattr(self, "procedures", None), "form_fill", None) is None):
                satisfied = bool(_ALREADY_SATISFIED.search(answer_str) and not _WRITE_UNEXECUTED.search(answer_str))
                if not satisfied:
                    claimed_write = bool(
                        _WRITE_CLAIMED.search(answer_str)
                        and not _WRITE_HANDOFF_DISCLAIMER.search(answer_str)
                    )
                    unexecuted_write = bool(_WRITE_UNEXECUTED.search(answer_str))
                    no_read_direct_done = (
                        not turn.get("read_tables_used")
                        and not _QUESTION_PROMPT.search(words_prompt)
                    )
                    if claimed_write or unexecuted_write or no_read_direct_done:
                        return DeliveryFeedback(
                            "delivery_write_unverified",
                            "答复声称已完成写入或变更，但本轮没有已核验的写入结果或表单交接；"
                            "请先完成批准提交，或以 status=cannot 如实说明未执行。",
                        )
            if ("goto" not in getattr(getattr(self, "config", None), "disabled_actions", frozenset())
                    and not turn.get("written") and not turn.get("handoff")
                    and _requires_page_delivery(prompt_text)):
                facts = page_facts()
                page_acted = not facts["home"] and (
                    bool(turn.get("page_action_completed"))
                    or _already_on_requested_page(self, s, prompt_text, facts)
                    or any(getattr(r, "ok", False)
                           and getattr(r, "action", "") in {"goto", "click", "fill", "select", "highlight"}
                           for r in self._tool_receipts)
                )
                if facts["home"] or not page_acted:
                    return DeliveryFeedback(
                        "delivery_page_obligation",
                        "用户的请求要求在页面上调出、打开或筛选，不能仅用接口文字代替页面落点。"
                        "请在用户页完成对应导航与筛选；若页面本身无对应入口或筛选控件，请以 status=cannot 如实说明。",
                    )
                if facts["masked"] and "调出" in _words(prompt_text):
                    return DeliveryFeedback(
                        "delivery_page_masked",
                        "“调出”请求须停在已筛选列表页，当前页面仍有弹窗遮罩未关闭；请关闭弹窗回到列表后再交付。",
                    )
        s.ledger.append("model_delivery_validated", status=str(args.get("status") or "done"))
        return ""
    try:
        self._ctx().turn_tables[0].validate_delivery(args["answer"], args["items"])
        for item in args["items"]:
            if item["kind"] == "page" and item["status"] == "delivered":
                facts = page_facts()
                handoff_made = turn.get("handoff")
                if (handoff_made and handoff_made[0] != self._page_fingerprint(s.obs)
                        and re.search(r"交接|标出|高亮|已填|提交按钮", str(args.get("answer") or ""))):
                    raise TurnReadError("delivery_page_handoff",
                                        "答复说已交接，但交接的表单或提交按钮已不在用户页上；"
                                        "核对当前页面，必要时重新交接。")
                if facts["home"]:
                    raise TurnReadError("delivery_page_home",
                                        "用户页仍在首页；先到达交付要求的页面再标为已交付。")
                handoff = turn.get("handoff")
                delivered_dialog = (item.get("container") == "dialog" or
                    bool(handoff and handoff[0] == self._page_fingerprint(s.obs)))
                if item.get("container") == "dialog" and not facts["masked"]:
                    raise TurnReadError("delivery_dialog_missing",
                                        "交付声明为弹窗，但当前用户页没有这个弹窗。")
                if facts["masked"] and not delivered_dialog:
                    raise TurnReadError("delivery_page_masked",
                                        "当前页面仍有弹窗遮罩未关闭；等页面落定后再标为已交付。")
            elif item["kind"] == "write" and item["status"] == "delivered":
                ans = str(args.get("answer") or "")
                satisfied = bool(_ALREADY_SATISFIED.search(ans) and not _WRITE_UNEXECUTED.search(ans))
                if not turn.get("written") and not turn.get("handoff") and not satisfied:
                    raise TurnReadError("delivery_write_unverified",
                                        "交付项声明为已完成写入（kind=write），但本轮没有已核验的写入结果或表单交接；"
                                        "请先完成批准提交或如实标为 undelivered / cannot。")
        if (args.get("status") == "done"
                and "goto" not in getattr(getattr(self, "config", None), "disabled_actions", frozenset())
                and not turn.get("written") and not turn.get("handoff")
                and _requires_page_delivery(getattr(getattr(s, "message", None), "text", ""))):
            facts = page_facts()
            prompt_text = getattr(getattr(s, "message", None), "text", "") or ""
            has_page_item = any(item.get("kind") == "page" and item.get("status") == "delivered"
                                for item in args["items"])
            page_acted = (
                not facts["home"]
                and not facts["masked"]
                and (
                    bool(turn.get("page_action_completed"))
                    or _already_on_requested_page(self, s, prompt_text, facts)
                    or any(r.ok and r.action in {"goto", "click", "fill", "select"}
                           for r in self._tool_receipts)
                )
            )
            if facts["home"] or (not has_page_item and not page_acted):
                raise TurnReadError("delivery_page_obligation",
                                    "用户的请求要求在页面上调出、打开或筛选，不能仅用接口文字代替页面落点。"
                                    "请在用户页完成对应导航与筛选并加入 kind=page 的交付项；"
                                    "若页面本身无对应入口或筛选控件，将该页面项标为 undelivered 并以 status=cannot 如实说明。")
        if (args.get("status") == "done"
                and any(item["status"] != "delivered" for item in args["items"])):
            raise TurnReadError("delivery_incomplete",
                                "仍有交付项未交付或在等澄清、批准；本轮如实标为未完成。")
    except TurnReadError as exc:
        if exc.code.startswith(("delivery_page_", "delivery_dialog_")):
            affected = tuple(i for i, item in enumerate(args["items"]) if item["kind"] == "page")
        elif exc.code == "delivery_write_unverified":
            affected = tuple(i for i, item in enumerate(args["items"]) if item["kind"] == "write")
        elif exc.code == "delivery_incomplete":
            affected = tuple(i for i, item in enumerate(args["items"]) if item["status"] != "delivered")
        else:
            affected = ()
        return DeliveryFeedback(exc.code, str(exc), affected)
    s.ledger.append("model_delivery_validated", items=[{
        "kind": item["kind"], "status": item["status"], "receipts": item["receipts"]}
        for item in args["items"]])
    return ""
