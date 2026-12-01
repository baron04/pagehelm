"""A model-driven turn for the native host: one conversation over a small fixed tool set.

The shared model-driven core owns the decision loop. The turn's binding,
its one leave to work the page, the write watch, the application's read-only window,
receipts, budget and settlement are `GoalTurnExecutor`'s, unchanged; only what decides the
next step differs. Here the model chooses it: it finds a page in the actor's own menu,
reads through the application's read-only API as the actor, works the page with the
runtime's fixed actions, and marks a submit control for the person instead of pressing it.
Each result and each fresh observation returns to the same conversation.

Where the deployment enables business writes, the same conversation may also load an
installed Skill and propose one of its typed operations (`goal.skill_writes`). A proposal
is prepared read-only, shown to the person in full, dispatched once after their approval
and read back by the application; its outcome returns to the conversation like any other
result. The page's own submit controls stay unpressed either way.

Read-only deployments review completion claims for draft and business requests against
all the person's requirements. This uses the shared bounded review, as do unresolved
record-tab targets. Typed values absent from the person's words may also prompt a
review; untraced business numbers are fed back once to the same decision conversation.
These model readings can miss intent; native receipts still prove only their own effects.

A turn's conversation with the model lasts that turn. What later turns keep of it is the
executor's bounded conversation state: the person's words, the answer each turn gave and
the writes it verified, persisted by the host under the session's identifier. A new turn
starts from those and reads the page and the data again.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import MutableMapping
from dataclasses import replace
import hashlib
import json
import math
import re
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

from web_operation_agent.business.convention_writes import resolve_write_route_capability
from web_operation_agent.business.errors import (
    BusinessToolContractError,
    BusinessToolIdentityError,
    BusinessToolRequestError,
    BusinessToolUnavailableError,
)
from web_operation_agent.execution.checks import ProgramCheckSpec, record_check_fired
from web_operation_agent.execution.draft_handoff import field_identity, handoff_draft, unrestorable_form
from web_operation_agent.execution.list_order import (
    DeliveredList,
    OrdinalResolution,
    build_delivered_items_from_rows,
    check_answer_list_order,
    extract_delivered_list_from_answer,
    extract_delivered_list_from_observation,
    extract_delivered_list_from_text,
    extract_prefix_limit,
    extract_row_identity,
    has_explicit_sort_request,
    parse_ordinal_reference,
    reorder_answer_to_default,
    resolve_ordinal_binding,
    target_matches_bound,
)
from web_operation_agent.execution.model_loop import (
    ModelDrivenTurnExecutor,
    _selective_thinking_config,
    history_messages,
)
from web_operation_agent.execution.value_source import note_candidates
from web_operation_agent.schemas.approval_details import ApprovalDetail
from web_operation_agent.execution.model_loop_contracts import (
    DeliveryFeedback,
    LoopProcedure,
    LoopToolResult,
    ModelLoopProfile,
)
from web_operation_agent.execution.native_submit import _confirm_words
from web_operation_agent.execution.value_source import note_receipt
from web_operation_agent.goal.data import DataRefused
from web_operation_agent.privacy import (
    BASELINE_SESSION_HANDOFFS,
    SessionHandoffPolicy,
    has_unredacted_sensitive_assignment,
)
from web_operation_agent.schemas.browser import FORM_INPUT_CONTROLS

from ..reads.answer_numbers import untraced as untraced_answer_numbers
from ..reads.api_content import redacted
from ..reads.bound_data_reads import turn_actor_reads
from ..reads.record_access import contact_can_edit, customer_can_edit
from ..reads.turn_tables import TurnReadError, TurnTables
from ..writes.draft_readback import product_price_readback
from ..writes.live_forms import SUBMIT_WORDS, plain
from ..writes.write_intent import WriteIntent, classify_write_intent, preceding_draft_handoff
from .actor_knowledge import ActorKnowledge, QueryParametersError
from .domain_toolpacks import YUDAO_DEFERRED_DOM_TOOLS, is_yudao_hub_route
from .page_prompts import (
    MODEL_STEPS,
    NATIVE_SUBMIT_RULES,
    PAGE_DELIVERY_RULES,
    SYSTEM,
    SYSTEM_READ,
    TABLE_READ_RULES,
    TABLE_TOOLS,
    TOOLS,
    VERIFY_SYSTEM,
    SlimTurnContext,
    _DEPTH,
    _LINE,
    _PAGING,
    _SCROLL,
    _TABLE_TOOLS,
    _control_name,
    _native_input_text,
    _own_list_path,
    _precomputed_dates,
    _scroll_anchor,
    _table_tool_schemas,
    _tabs_not_shown,
    _today,
    _tool,
    _unavailable_already_matches,
    _words,
    apply_write_route_capability,
    conventions_text,
    page_scope_notice,
    page_text,
    scoped_page_tools,
    skills_text,
    system_text,
)
from .procedures import (
    YudaoProceduresBase,
    _ConcurrentReadProcedure,
    _Procedure,
    _business_scope,
    _draft_field_named,
    _draft_only_request,
    _new_form_draft_request,
    _unrequested_draft_fields,
    build_handoff_facts,
)

_STATUS_READ_TOOLS = frozenset({"find_record", "search_api", "call_api", "entity_rules", "switch_domain", "finish"})
_CONCURRENT_READ_TOOLS = frozenset({"call_api", "find_record", "search_api", "entity_rules"})
_NON_SUBMIT_HANDOFF_RE = re.compile(r"取消|关闭|返回|重置|搜索|查询|清空")
_SUBMIT_SUFFIX_PREFIX_WORDS = ("保存", "提交", "确认", "确定")
_ARITHMETIC_AGG_RE = re.compile(
    r"合计|总和|总计|总额|求和|平均|均值|均价|差额|环比|同比|占比|人均|每[单笔条个].{0,4}(?:平均|均价|金额|多少)|累计"
    r"|总(?:金额|价|费用?|成本|支出|收入|余额|人数|数量)"
)
_SINGLE_PAGE_OR_TOPN_RE = re.compile(r"第\s*\d+\s*页|前\s*\d+\s*[条个项行名]|top\s*\d+", re.I)
_FULL_SCOPE_OR_FILTER_RE = re.compile(
    r"全部|所有|列出|有哪些|清单|明细|合计|总计|总额|总金额|总价|筛选|最高|最低|最大|最小|最[早晚]"
)
_PURE_COUNT_CUE_RE = re.compile(r"总数|多少[条个张笔单]|几[条个张笔单]|多少行")
_ZERO_OR_EMPTY_ANSWER_RE = re.compile(r"0\s*[条个笔]|没有|暂无|为空|未找到|不存在")
_ZERO_RESULT_ANSWER_RE = re.compile(
    r"(?:^|[^\d.])0(?:\.0+)?\s*(?:条|笔|个|件|单|次|行|项|份|元|张|台|名|人)"
    r"|(?:共|合计|总计|总数|总数量|数量|笔数|记录数|为|是|结果[为是]?)\s*0(?:\.0+)?(?=$|[^\d.])"
    r"|无(?:符合|相关|匹配|入库|出库|采购|销售|记录|数据|明细)"
    r"|没有(?:符合|查到|找到|相关|匹配|记录|数据|明细)"
)
_SCORE_PROMPT_RE = re.compile(r"评分|打分|星级|描述|服务")
_RAW_FEN_PROMPT_RE = re.compile(r"单位[为是]?分|以分为单位|原始分值|按分展示")
_STATUS_MODIFIER_PROMPT_RE = re.compile(
    r"新(?:候选|报名|入职|登记)人|待审核|待审批|待处理|审批中|进行中|已完成|未完成|已关闭|已取消|已作废|已启用|已停用|"
    r"草稿|在职|离职|未付款|已付款|未发货|待发货|已发货|待付款|已支付|未支付|已通过|已驳回|待面试|已录用|已淘汰|已过期|未过期|待确认|已确认"
)
_ALL_STATUS_EXEMPT_RE = re.compile(r"(?:全部|所有|不限|各)状态|按状态")
_STATUS_COL_RE = re.compile(
    r"^(?:status|state|stage|payed|audit_?status|pay_?status|refund_?status|process_?status|deliver_?status|[a-z][A-Za-z0-9_]*Status)$",
    re.I,
)
_STATUS_PARAM_RE = re.compile(r"(?:status|state|stage|sceneType|tab)", re.I)
_SQL_DIV_100_RE = re.compile(r"(?:/\s*100(?:\.0+)?\b|\*\s*0\.01\b)")
_MONEY_RESULT_COL_RE = re.compile(
    r"(?:/\s*100|\*\s*0\.01|price|amount|pay|yuan|fee|money|cost|salary|balance|income|expense|refund|"
    r"金额|总额|实付|应付|总价|单价|均价|原价|售价|费用|余额|货款|尾款|退款|薪资|薪酬|工资|元$)",
    re.I,
)
_COUNT_OR_ID_COL_RE = re.compile(
    r"^(?:id|.*(?:_id|Id)|cnt|count|total_count|row_count|qty|quantity|.*(?:笔数|人数|次数|条数|数量|天数|率|比|号))$",
    re.I,
)
_SQL_FILTER_CLAUSE_RE = re.compile(r"\b(?:WHERE|GROUP\s+BY|HAVING|CASE)\b.*", re.I | re.S)
_SAFE_SQL_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_AMBIGUITY_ACTION_RE = re.compile(r"^(?:开启|关闭|启用|停用|打开|删除|移除|作废|修改|编辑|更新|查询|查看|新增|创建)$")
_EXPLICIT_REPEAT_CREATE_RE = re.compile(
    r"再建|再来|第二条|两条|另建|再新增|再创建|再加一个|(?<!不)(?<!勿)(?<!别)(?<!要)(?<!须)(?<!用)重复"
)


def _extract_create_primary_name(operation: str, inputs: dict) -> tuple[str, str]:
    """Return `(casefolded_name, raw_name)` from a create proposal's primary name/title field."""
    if not isinstance(inputs, dict):
        return "", ""
    if operation == "create_record":
        raw_fields = inputs.get("fields")
        if isinstance(raw_fields, dict):
            for key in ("name", "title"):
                val = raw_fields.get(key)
                if isinstance(val, str) and val.strip():
                    raw = val.strip()
                    return raw.casefold(), raw
        elif isinstance(raw_fields, list):
            for key in ("name", "title"):
                for item in raw_fields:
                    if isinstance(item, dict) and str(item.get("field") or "").strip() == key:
                        val = item.get("value")
                        if isinstance(val, str) and val.strip():
                            raw = val.strip()
                            return raw.casefold(), raw
        return "", ""
    for key in ("name", "title"):
        val = inputs.get(key)
        if isinstance(val, str) and val.strip():
            raw = val.strip()
            return raw.casefold(), raw
    return "", ""


def _canonical_json_value(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return {str(k): _canonical_json_value(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_canonical_json_value(v) for v in value]
    return value


def _canonical_inputs_sha256(inputs: dict, *, operation: str = "") -> str:
    norm = _canonical_json_value(inputs)
    if (
        operation == "create_record"
        and isinstance(norm, dict)
        and isinstance(norm.get("fields"), list)
        and all(isinstance(item, dict) and "field" in item for item in norm["fields"])
    ):
        norm["fields"] = sorted(
            norm["fields"],
            key=lambda item: (
                str(item.get("field") or ""),
                json.dumps(item, sort_keys=True, ensure_ascii=False),
            ),
        )
    payload = json.dumps(
        norm,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


_ORDINAL_MISSING_BLOCK_MSG = "目标没定，不能办理；请给出编号或名称，或者让我先列出记录。"
_MUTATING_HANDOFF_CONTROL_RE = re.compile(
    r"(?:提交|保存|确定|确认|删除|移除|作废|撤销|审批|审核|通过|驳回|拒绝|发起|发送|发布|启用|停用|开启|关闭|完成|结案|办理|退回|终止|转移|分配|领取|签收|回退|重置密码)"
)
_NON_MUTATING_CONTROL_RE = re.compile(
    r"^(?:搜索|查询|查看|重置|展开|收起|详情|返回|上一页|下一页|刷新|筛选|过滤)$"
    r"|^(?:查看|查询)"
    r"|(?:详情|记录|日志|进度)$"
)
_EXPLICIT_TARGET_ID_RE = re.compile(
    r"(?:编号|ID|id|单号|工单号|合同号|记录号)\s*[:：=#为是]?\s*[A-Za-z0-9_-]*\d+"
    r"|#\d{1,12}\b"
    r"|(?<![A-Za-z0-9_])第\s*\d{1,12}\s*号"
    r"|\b[A-Z]{2,}[A-Z0-9_-]*\d+[A-Z0-9_-]*\b"
)
_BARE_ID_IN_ACTION_RE = re.compile(
    r"(?:把|将|选|用|改|提交|删除|审批|审核|处理|办理|是)\s*(\d{1,12})(?!\s*(?:条|个|项|份|笔|页|行|次|天|元|年|月|日|小时|分钟|%|块|件|单))"
)
_QUOTED_TARGET_NAME_RE = re.compile(
    r"(?:「([^」]{2,80})」|“([^”]{2,80})”|\"([^\"]{2,80})\"|《([^》]{2,80})》|‘([^’]{2,80})’|'([^']{2,80})'|【([^】]{2,80})】)"
)
_VAGUE_OR_REFUSAL_REPLY_RE = re.compile(
    r"(?:不清楚|不知道|忘了|记不清|没记住|记不得|没有编号|没记下|想不起|挑一个|选一个|看着办|你定|你看|随便|都可以|默认|最上面|最前面|其中一条|任选|任意|先列出|帮我列|列出来|给我看|直接提交|继续提交|直接发起|按默认|哪条都行|哪个都行|无所谓)"
)
_TOPIC_SWITCH_NEW_TASK_RE = re.compile(
    r"^(?:算了|不用了|换个|换一个|改查|不提交了|不删了|不改了|先不管).*(?:新建|创建|新增|预填|打开|查|看|统计|列出)"
    r"|(?:新建|创建|新增|预填)(?:一条|一个|一份)?新"
)
_LEAD_ACTION_WRAPPER_RE = re.compile(
    r"^(?:请|帮我|麻烦|那就|那|就|选|选择|用|改|把|将|提交审批|提交|删除|审批|审核|修改|处理|办理|确认|是|叫|名字是|名称是|标题是|目标是|[:：\s])+"
)
_TAIL_ACTION_WRAPPER_RE = re.compile(
    r"(?:提交审批|提交|审批|审核|删除|修改|处理|办理|这条|那条|这个|那个|吧|一下|谢谢|好的|可以|行|是的|对|[，。！？\s])+$"
)
_VAGUE_CORE_TARGET_RE = re.compile(
    r"^(?:这|那|某|任|第一条|第二条|第三条|最后一条|第\d+[条个项份]|上面|下面|前面|后面|其中|任意|其他|别的|所有|全部|列表|记录|数据|内容|东西|这个|那个|它|他|她|我们|你们|我|你|不|没|无|无所谓|随便|都|还|再|先|直接|就按|序号|默认)"
)
_ACTIONABLE_CLICK_ROLES = frozenset({"button", "link", "menuitem", "switch"})
_ACTIONABLE_CLICK_TAGS = frozenset({"button", "a"})


def _safe_element(procedures, obs, index):
    if procedures is None or obs is None:
        return None
    if isinstance(index, bool):
        return None
    if isinstance(index, int):
        idx = index
    elif isinstance(index, str) and index.strip().isdigit():
        idx = int(index.strip())
    else:
        return None
    return procedures._element(SimpleNamespace(obs=obs), idx)


def _is_mutating_handoff_control(label: object, element=None) -> bool:
    if element is not None:
        attrs = getattr(element, "attrs", None) or {}
        if attrs.get("page_control") == "query":
            return False
        if getattr(element, "role", "") == "switch":
            return True
    p = plain(label)
    if not p or _NON_MUTATING_CONTROL_RE.search(p):
        return False
    return _is_submit_handoff_label(p) or bool(_MUTATING_HANDOFF_CONTROL_RE.search(p))


def _reply_names_unique_target(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    from .page_module_context import _UNCERTAIN_REPLY_RE

    uncertain = bool(_UNCERTAIN_REPLY_RE.search(s) or _VAGUE_OR_REFUSAL_REPLY_RE.search(s))
    if not uncertain:
        if re.fullmatch(r"#?\d{1,12}", s) or _EXPLICIT_TARGET_ID_RE.search(s) or _BARE_ID_IN_ACTION_RE.search(s):
            return True
    for m in _QUOTED_TARGET_NAME_RE.finditer(s):
        inner = next((g.strip() for g in m.groups() if g and g.strip()), "")
        if inner and parse_ordinal_reference(inner) is None and not _VAGUE_OR_REFUSAL_REPLY_RE.search(inner):
            return True
    if uncertain:
        return False
    # Strip polite/action wrappers from both ends (and mid-sentence filler like "这条"/"那条")
    rem = _LEAD_ACTION_WRAPPER_RE.sub("", s)
    rem = _TAIL_ACTION_WRAPPER_RE.sub("", rem).strip()
    rem = re.sub(r"^(?:的)?(?:这条|那条|这个|那个)", "", rem).strip()
    if not rem or not (2 <= len(rem) <= 60):
        return False
    if parse_ordinal_reference(rem) is not None:
        return False
    if _VAGUE_CORE_TARGET_RE.search(rem):
        return False
    if re.search(r"(?:列出|列表|看看|查一下|查看|显示|给我看|继续|确认一下|算了|不用)", rem):
        return False
    return True


def _carry_over_missing_ordinal(context: dict, current_text: str, delivered):
    pending = context.get("pending_clarification")
    prior_turns = context.get("prior_turns")
    if not (isinstance(pending, dict) and pending and isinstance(prior_turns, list) and prior_turns):
        return None
    if _TOPIC_SWITCH_NEW_TASK_RE.search(str(current_text or "").strip()):
        return None
    prior_ref = None
    for prior in reversed(prior_turns):
        if not isinstance(prior, dict) or prior.get("status") != "needs_input":
            break
        user_text = prior.get("user")
        if isinstance(user_text, str):
            parsed = parse_ordinal_reference(user_text)
            if parsed is not None:
                prior_ref = parsed
                break
            if _reply_names_unique_target(user_text):
                break
    if prior_ref is None:
        return None
    resolution = resolve_ordinal_binding(prior_ref, delivered)
    if resolution.status != "missing_list":
        return None
    if _reply_names_unique_target(current_text):
        return None
    return resolution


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

YUDAO_CHECK_SPECS: dict[str, ProgramCheckSpec] = {
    "read_only_question": ProgramCheckSpec(
        name="read_only_question",
        checks_what="Status-only questions refuse page mutation or navigation tools.",
        retry_guidance="本轮只询问状态；请根据当前账号的只读接口结果直接回答，不操作页面。",
        terminal_delivery="Only verified read-only API status facts are delivered; page actions remain refused.",
    ),
    "draft_only": ProgramCheckSpec(
        name="draft_only",
        checks_what="Draft-only form prefill requests block Skill write tools and persistent proposals.",
        retry_guidance="用户本轮只要求预填表单；请改用页面表单步骤，停在提交前。",
        terminal_delivery="No persistent write is proposed or dispatched; only transient form prefill is allowed.",
    ),
    "dangerous_unconfirmed": ProgramCheckSpec(
        name="dangerous_unconfirmed",
        checks_what="Irreversible or reverse status actions require explicit user confirmation from an earlier turn.",
        retry_guidance="请先在对话里说明动作对目标记录及关联库存/活动的具体影响，并用 finish(need_input) 请用户确认。",
        terminal_delivery="The turn stops with need_input before creating an approval card until the user confirms.",
    ),
    "unrequested_draft_field": ProgramCheckSpec(
        name="unrequested_draft_field",
        checks_what="Draft form entries may only set fields explicitly named or valued by the user.",
        retry_guidance="这些表单字段没有得到用户请求支持，未填写；请只填用户指定的字段。",
        terminal_delivery="Unrequested draft values are refused before touching page controls.",
    ),
    "draft_handoff_required": ProgramCheckSpec(
        name="draft_handoff_required",
        checks_what="Entered draft business forms must complete same-form readback and submit-control handoff before done.",
        retry_guidance="已填写的业务表单尚未完成同一实时表单的回读与提交控件交接；请用 then_highlight 完成交接或如实说明 cannot。",
        terminal_delivery="After a failed retry, the reply is preserved and annotated as undelivered with status=cannot.",
    ),
    "delivery_sensitive": ProgramCheckSpec(
        name="delivery_sensitive",
        checks_what="Delivery answers and item descriptions must not contain unredacted credentials.",
        retry_guidance="交付内容含凭据；删去后重新交付。",
        terminal_delivery="After a failed retry, the reply is annotated as undelivered with status=cannot.",
    ),
    "delivery_missing_receipt": ProgramCheckSpec(
        name="delivery_missing_receipt",
        checks_what="Delivered non-page items must cite at least one current-turn receipt.",
        retry_guidance="已交付项必须引用至少一份本轮回执。",
        terminal_delivery="After a failed retry, the affected item is marked undelivered with status=cannot.",
    ),
    "delivery_foreign_receipt": ProgramCheckSpec(
        name="delivery_foreign_receipt",
        checks_what="Every cited delivery receipt must exist in this turn's TurnTables namespace.",
        retry_guidance="有回执不存在或不属于本轮；请用本轮工具返回的编号。",
        terminal_delivery="After a failed retry, the affected item is marked undelivered with status=cannot.",
    ),
    "delivery_page_handoff": ProgramCheckSpec(
        name="delivery_page_handoff",
        checks_what="Answers claiming form handoff must match a handoff still active on the current page.",
        retry_guidance="交接的表单或提交按钮已不在用户页上；核对当前页面并必要时重新交接。",
        terminal_delivery="After a failed retry, the page item is marked undelivered with status=cannot.",
    ),
    "delivery_page_home": ProgramCheckSpec(
        name="delivery_page_home",
        checks_what="Delivered page items must not remain on the application home route.",
        retry_guidance="用户页仍在首页；先到达交付要求的页面再标为已交付。",
        terminal_delivery="After a failed retry, the page item is marked undelivered with status=cannot.",
    ),
    "delivery_dialog_missing": ProgramCheckSpec(
        name="delivery_dialog_missing",
        checks_what="Page items declaring container=dialog require an active dialog on the current page.",
        retry_guidance="交付声明为弹窗，但当前用户页没有这个弹窗。",
        terminal_delivery="After a failed retry, the page item is marked undelivered with status=cannot.",
    ),
    "delivery_page_masked": ProgramCheckSpec(
        name="delivery_page_masked",
        checks_what="Non-dialog page delivery requires no unexpected blocking dialog mask on the current page.",
        retry_guidance="当前页面仍有弹窗遮罩未关闭；等页面落定后再标为已交付。",
        terminal_delivery="After a failed retry, the page item is marked undelivered with status=cannot.",
    ),
    "delivery_write_unverified": ProgramCheckSpec(
        name="delivery_write_unverified",
        checks_what="Delivered kind=write items require a verified write outcome, handoff, or verified satisfaction.",
        retry_guidance="交付项声明为已完成写入（kind=write），但本轮没有已核验的写入结果或表单交接；请先完成或如实标为 undelivered / cannot。",
        terminal_delivery="After a failed retry, the write item is marked undelivered with status=cannot.",
    ),
    "delivery_page_obligation": ProgramCheckSpec(
        name="delivery_page_obligation",
        checks_what="Requests asking to open, pull up, or filter a page cannot be satisfied by API text alone.",
        retry_guidance="请在用户页完成对应导航与筛选并加入 kind=page 交付项，或标为 undelivered 并以 cannot 说明。",
        terminal_delivery="After a failed retry, the reply is annotated as undelivered with status=cannot.",
    ),
    "delivery_incomplete": ProgramCheckSpec(
        name="delivery_incomplete",
        checks_what="finish(status=done) requires every declared delivery item to have status=delivered.",
        retry_guidance="仍有交付项未交付或在等澄清、批准；本轮如实标为未完成。",
        terminal_delivery="After a failed retry, undelivered items close the turn as status=cannot.",
    ),
}


class YudaoLoopProcedures(YudaoProceduresBase):
    """Application knowledge and bounded page procedures with actor-bound handoff checks."""

    def _record_access(self, s, path):
        ctx = self._ctx()
        customer = re.fullmatch(r"/crm/customer/detail/([1-9][0-9]{0,19})", path)
        contact = re.fullmatch(r"/crm/contact/detail/([1-9][0-9]{0,19})", path)
        if customer and "联系人" in ctx.current_request:
            return ""
        intent = ctx.write_intent
        if contact and (not isinstance(intent, WriteIntent) or intent.mode not in {"draft", "save"}):
            return ""
        if not customer and not contact:
            return ""
        record = customer or contact
        biz_type, can_edit_record = (2, customer_can_edit) if customer else (3, contact_can_edit)
        bound = self._bound_reads(self.goal_port.data, s.operation, s.page.checkpoint)
        identity = bound._invoke(self.knowledge.client.get, "system/auth/get-permission-info")
        user = identity.get("user") if isinstance(identity, dict) else None
        principal = s.operation.principal
        if (not isinstance(user, dict) or str(user.get("id")) != principal.actor_id
                or str(user.get("deptId") or "none") != principal.workspace_id):
            raise BusinessToolIdentityError("the customer permission actor changed")
        team = bound._invoke(self.knowledge.client.get, "crm/permission/list", bizType=biz_type, bizId=record[1])
        try:
            can_edit = can_edit_record(identity, team, record[1], principal.actor_id)
        except BusinessToolContractError:
            raise BusinessToolUnavailableError("the application edit permission could not be verified") from None
        if contact:
            if can_edit:
                return "\n应用实时权限：当前账号有此联系人记录本身的编辑资格；页面动作仍须单独审核，写入仍须新的批准。"
            return "\n应用实时权限：当前账号没有此联系人记录本身的编辑权限，不能修改该联系人；这是联系人权限限制，不是客户记录不存在。无需为编辑该联系人而滚动或更换入口重试。"
        if can_edit:
            return "\n应用实时权限：当前账号有此客户记录本身的编辑资格；不代表可编辑其联系人。页面动作仍须单独审核，写入仍须新的批准。"
        return "\n应用实时权限：当前账号没有此客户记录本身的编辑权限；不代表其联系人不能修改。这是客户记录的权限限制，不是记录不存在。无需为编辑客户而滚动或更换入口重试。"

    @staticmethod
    def _request_names_conflicting_identifier(request: str, identifier: str, values: tuple[str, ...]) -> bool:
        """Return True if `request` explicitly names a different serial/record ID than the target row."""
        allowed = {identifier, *(v for v in values if v)}
        for m in re.finditer(r"(?:编号|ID)\s*[=:：#]?\s*([0-9]+)(?![0-9])", request, re.I):
            if m.group(1) not in allowed:
                return True
        for m in re.finditer(r"(?<![A-Za-z0-9_-])([A-Za-z]{2,10}-?\d{5,32})(?![A-Za-z0-9_-])", request):
            if m.group(1) not in allowed:
                return True
        return False

    def _detail_handoff_target(self, s, request: str, *, earlier_requests: tuple[str, ...] = ()) -> bool:
        """Bind a detail button to the actor-read record the person actually named."""
        observation = s.obs
        path = urlsplit(observation.url).path
        if (observation.render_state != "ready" or observation.page_route != path
                or observation.record_route != path):
            return False
        data = self.goal_port.data
        candidates = []
        for page in self.goal_port.index(context=s.operation).pages:
            template = data._ui.records.get(page.key, "")
            if not page.entity or template.count("{id}") != 1:
                continue
            match = re.fullmatch(re.escape(template).replace(r"\{id\}", r"([1-9][0-9]*)"), path)
            if match:
                candidates.append((page.entity, match[1]))
        if len(candidates) != 1:
            return False
        entity, identifier = candidates[0]
        spec = data._entities.get(entity)
        if spec is None or not spec.has_get:
            return False
        bound = self._bound_reads(data, s.operation, s.page.checkpoint)
        try:
            record = bound._invoke(data._client.get, spec.get_path, id=identifier)
            if (not isinstance(record, dict) or str(record.get("id")) != identifier
                    or bound.record_address(entity, identifier) != path):
                return False
            if identifier in getattr(self.knowledge, "turn_targets", {}).get(
                    "/admin-api/" + spec.get_path.rpartition("/")[0], set()):
                return True
            display = data._display(entity, record).strip()
            if not display:
                return False
            rec_no = str(record.get("no") or "").strip()
            candidate_texts = [request]
            if earlier_requests and not self._request_names_conflicting_identifier(
                request, identifier, (display, rec_no)
            ):
                candidate_texts.extend(reversed(earlier_requests))
            for req_text in candidate_texts:
                if re.search(r"(?:编号|ID)\s*[=:：#]?\s*" + re.escape(identifier) + r"(?![0-9])",
                             req_text, re.I):
                    return True
                if rec_no and re.search(
                    r"(?<![A-Za-z0-9_-])" + re.escape(rec_no) + r"(?![A-Za-z0-9_-])", req_text
                ):
                    return True
                if not display.isdecimal() and display in req_text:
                    named = [ref for ref in bound.find(entity, display, limit=2) if ref.name == display]
                    if len(named) == 1 and named[0].id == identifier:
                        return True
            return False
        except DataRefused as exc:
            if exc.permission_denied or exc.read_failed:
                raise
            return False
        except ValueError:
            return False

    def _list_handoff_target(self, s, element, request: str, *, earlier_requests: tuple[str, ...] = ()) -> bool:
        """Bind the clicked row to the exact applied page GET and a fresh same-actor query."""
        obs, read = s.obs, s.obs.page_read
        recent = getattr(self, "page_reads", None)
        if (not callable(recent) or not read or read["page"] != 1 or read["total"] != 1
                or read["rows"] != 1 or obs.render_state != "ready"
                or obs.page_route != urlsplit(obs.url).path):
            return False
        matching = []
        for path, query in recent():
            if path != read["path"]:
                continue
            pairs = parse_qsl(query, keep_blank_values=True)
            groups = {}
            for key, value in pairs:
                groups.setdefault(key, []).append(value)
            if groups.get("pageNo") != ["1"] or groups.get("pageSize") != [str(read["page_size"])]:
                continue
            filters = {k: v for k, v in groups.items() if k not in {"pageNo", "pageSize"}}
            hashes = {key: hashlib.sha256(json.dumps(values, ensure_ascii=False,
                separators=(",", ":")).encode()).hexdigest() for key, values in filters.items()}
            if hashes == read["query_fields"]:
                matching.append((path, groups))
        if not matching:
            return False
        path, groups = matching[-1]
        params = {key: values[0] if len(values) == 1 else values for key, values in groups.items()}
        self.knowledge._load()
        if path in getattr(self.knowledge, "writing_gets", ()):
            return False
        validation_params, indexed = {}, {}
        for key, value in params.items():
            match = re.fullmatch(r"(.+)\[([0-9]+)\]", key)
            if match:
                indexed.setdefault(match[1], {})[int(match[2])] = value
            else:
                validation_params[key] = value
        for key, values in indexed.items():
            if key in validation_params or sorted(values) != list(range(len(values))):
                return False
            validation_params[key] = [values[i] for i in range(len(values))]
        try:
            self.knowledge._validate_params(path, validation_params)
        except (QueryParametersError, KeyError):
            return False
        data = self.goal_port.data
        bound = self._bound_reads(data, s.operation, s.page.checkpoint)
        outcome = s.page.execute("form_model", {"ref": element.ref, "kind": "row"})
        row = getattr(getattr(outcome, "receipt", None), "form_data", None)
        fresh = next((e for e in s.obs.elements if e.ref == element.ref), None)
        if (outcome.state != "completed" or not isinstance(row, dict) or row.get("source") != path
                or not str(row.get("record_id") or "") or s.obs.page_read != read
                or element.attrs.get("record_id") not in {None, "", str(row.get("record_id"))}
                or s.obs.page_route != obs.page_route or s.obs.render_state != "ready"
                or fresh is None or (fresh.role, fresh.name, fresh.tag) != (element.role, element.name, element.tag)):
            return False
        listed = bound._invoke(data._client.get, path.removeprefix("/admin-api/"), **params)
        if (not isinstance(listed, dict) or type(listed.get("total")) is not int or listed["total"] != 1
                or not isinstance(listed.get("list"), list) or len(listed["list"]) != 1
                or not isinstance(listed["list"][0], dict)
                or str(listed["list"][0].get("id")) != str(row["record_id"])):
            return False
        record, identifier = listed["list"][0], str(row["record_id"])
        prefix = path.rpartition("/")[0]
        if identifier in getattr(self.knowledge, "turn_targets", {}).get(prefix, set()):
            return True
        row_values = tuple(
            str(record.get(f) or "").strip() for f in ("name", "no") if isinstance(record.get(f), str) and record.get(f).strip()
        )
        candidate_texts = [request]
        if earlier_requests and not self._request_names_conflicting_identifier(request, identifier, row_values):
            candidate_texts.extend(reversed(earlier_requests))
        for req_text in candidate_texts:
            if re.search(r"(?:编号|ID)\s*[=:：#]?\s*" + re.escape(identifier) + r"(?![0-9])", req_text, re.I):
                return True
            if any(isinstance(value := record.get(field), str) and value.strip() and (
                bool(re.search(r"(?<![A-Za-z0-9_-])" + re.escape(value) + r"(?![A-Za-z0-9_-])", req_text))
                if field == "no" else value in req_text) for field in ("name", "no")):
                return True
        return False

    def _user_status_target(self, s, element, request: str) -> bool:
        obs = s.obs
        match = re.fullmatch(r"woa-user-status-([1-9][0-9]{0,19})", element.attrs.get("id", ""))
        read = obs.page_read
        if (not match or obs.page_route != "/system/user" or urlsplit(obs.url).path != obs.page_route
                or obs.render_state != "ready" or not read or read["path"] != "/admin-api/system/user/page"
                or read["page"] != 1 or read["rows"] != 1 or read["total"] != 1
                or not obs.page_query or obs.page_query["path"] != read["path"]
                or len([e for e in obs.elements if e.role == "switch"]) != 1):
            return False
        data = self.goal_port.data
        bound = self._bound_reads(data, s.operation, s.page.checkpoint)
        record = bound._invoke(data._client.get, "system/user/get", id=match[1])
        if (not isinstance(record, dict) or str(record.get("id")) != match[1]
                or type(record.get("status")) is not int or record["status"] not in (0, 1)):
            return False
        username, nickname = record.get("username"), record.get("nickname")
        if (not isinstance(username, str) or not username or not isinstance(nickname, str) or not nickname
                or element.name != f"状态开关：{nickname}（{username}）"
                or element.attrs.get("aria-checked") != str(record["status"] == 0).lower()):
            return False
        params = {"pageNo": 1, "pageSize": read["page_size"]}
        for field, digest in read["query_fields"].items():
            values = {value for e in obs.elements if e.attrs.get("page_control") == "query"
                      and e.attrs.get("query_field") == field
                      and isinstance(value := e.attrs.get("query_value", e.attrs.get("value")), str)}
            matched = [value for value in values if hashlib.sha256(
                json.dumps([value], ensure_ascii=False, separators=(",", ":")).encode()).hexdigest() == digest]
            if len(matched) != 1:
                return False
            params[field] = matched[0]
        self.knowledge._load()
        try:
            self.knowledge._validate_params("/admin-api/system/user/page", params)
        except QueryParametersError:
            return False
        listed = bound._invoke(data._client.get, "system/user/page", **params)
        if (not isinstance(listed, dict) or type(listed.get("total")) is not int or listed["total"] != 1
                or not isinstance(listed.get("list"), list) or len(listed["list"]) != 1
                or not isinstance(listed["list"][0], dict)
                or str(listed["list"][0].get("id")) != match[1]
                or any(listed["list"][0].get(key) != record[key] for key in ("username", "nickname", "status"))):
            return False
        if re.search(r"(?:编号|ID)\s*[=:：#]?\s*" + match[1] + r"(?![0-9])", request, re.I):
            return True
        if username in request:
            return True
        if not nickname or nickname not in request:
            return False
        named = [r for r in bound.find("system/user", nickname, limit=2) if r.name == nickname]
        return len(named) == 1 and named[0].id == match[1]


def _requirements(name, arguments, observation, review=None):
    if name == "highlight":
        return frozenset({"handoffs"})
    if name == "goto" and arguments.get("open"):
        return (frozenset() if {"fields", "lines"} <= getattr(review, "disabled_handlers", frozenset())
                else frozenset({"fill"}))
    if name == "fill_fields":
        return frozenset({"paging" if item["label"] in _PAGING else
            "lines" if _LINE.match(item["label"]) else
            "facets" if any(e.attrs.get("page_control") == "query" and
                item["label"] in {e.attrs.get("field_label"), e.attrs.get("title")} for e in observation.elements)
            else "fill" for item in arguments["fields"]}) | (frozenset({"handoffs"})
                if arguments.get("then_highlight") else frozenset()) | (frozenset({"lines"})
                if arguments.get("add_lines") else frozenset()) | (frozenset({"facets"})
                if arguments.get("then_click") else frozenset())
    if name in {"input", "select", "click"}:
        element = next((e for e in observation.elements if e.ref == "e" + str(arguments["index"])), None)
        if element:
            if element.role == "tab":
                return frozenset({"sections"})
            if element.attrs.get("page_control") == "query":
                return frozenset({"facets"})
            if element.attrs.get("page_control") in {"page_size", "pagination"} or element.role == "option":
                return frozenset({"paging"})
            if _LINE.match(element.attrs.get("title", "")):
                return frozenset({"lines"})
            if str(element.attrs.get("form_scope", "")).startswith("dialog"):
                if review is not None and element.tag == "button" and review.permits(
                        "lines", urlsplit(observation.url).path, element.name.strip()):
                    return frozenset({"lines"})
                return frozenset({"fill"})
    return frozenset()


def _read_only_status_question(text: str) -> bool:
    """Only unmistakable status questions; mixed page, money and write requests retain tools."""
    return (bool(re.search(r"状态|进度|情况", text))
            and bool(re.search(r"[?？]|什么|如何|怎样|目前|现在|当前", text))
            and not re.search(r"金额|价格|单价|费用|余额|打开|进入|跳转|页面|筛选|过滤|点击|选择|选中|填写|切换|翻页|定位|显示在|修改|改成|改为|变更|调整|设为|置为|标记|更新|设置|保存|提交|创建|新建|删除|取消|执行|办理", text))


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


def _draft_form_binding(observation, element):
    attrs = element.attrs
    scope = attrs.get("form_scope")
    instance = attrs.get("form_lifetime") or attrs.get("form_instance")
    if (isinstance(scope, str) and _business_scope(scope)
            and isinstance(instance, str) and instance.strip() and attrs.get("page_control") != "query"):
        return (observation.url, observation.page_route, scope,
                "lifetime" if attrs.get("form_lifetime") else "instance", instance)
    return None


def _handoff_key(observation, marked: str):
    """The (scope, instance) key of the form holding the marked control, else "row"."""
    for element in getattr(observation, "elements", ()):
        if _control_name(element) == marked and _business_scope(element.attrs.get("form_scope")):
            return (element.attrs.get("form_scope"),
                    element.attrs.get("form_lifetime") or element.attrs.get("form_instance") or "")
    return "row"


def _emit_yudao_check_fired(executor, s, check: str, *, outcome: str = "blocked",
                            attempt: int = 1, answer_preserved: bool = False) -> None:
    model_state = s if getattr(s, "ledger", None) is not None else getattr(executor, "_active_model_state", s)
    ledger = getattr(model_state, "ledger", None)
    if ledger is None:
        return
    record_check_fired(
        ledger,
        s=model_state,
        trace=getattr(executor, "_trace", None),
        check=check,
        outcome=outcome,
        attempt=attempt,
        answer_preserved=answer_preserved,
    )


_ORDINAL_TARGET_KEYS = ("target", "no", "record", "record_id", "id")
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


def _prepared_reconciled_record_id(spec) -> str:
    reconcile = getattr(spec, "reconciliation", None)
    if isinstance(reconcile, dict):
        for key in ("id", "bizId", "recordId", "record_id"):
            val = reconcile.get(key)
            if val is not None and not isinstance(val, (bool, dict, list)) and str(val).strip():
                return str(val).strip()
    args = getattr(spec, "args", None)
    if isinstance(args, dict):
        body = args.get("body") if isinstance(args.get("body"), dict) else args
        for key in ("id", "bizId", "recordId", "record_id"):
            val = body.get(key)
            if val is not None and not isinstance(val, (bool, dict, list)) and str(val).strip():
                return str(val).strip()
    return ""


def _ordinal_spec_decorator(resolution: OrdinalResolution, s, operation: str):
    """Build a MutationSpec decorator enforcing ID match and approval card row disclosure."""
    pos = resolution.resolved_position
    item = resolution.item

    def _decorate(spec):
        prepared_id = _prepared_reconciled_record_id(spec)
        if item.record_id and prepared_id and prepared_id != item.record_id:
            s.ledger.append(
                "list_ordinal_mismatch_refused",
                operation=operation,
                bound_position=pos,
                bound_id=item.record_id,
                bound_display=item.display,
                prepared_id=prepared_id,
                side_effect_possible=False,
            )
            raise BusinessToolRequestError(
                f"写入目标（ID={prepared_id}）与程序绑定的列表第 {pos} 行"
                f"（{item.display}，ID={item.record_id}）不一致，已拒绝提案。"
            )
        label_prefix = f"列表第 {pos} 行"
        new_targets: list[str] = []
        for idx, tgt in enumerate(spec.targets):
            if idx == 0:
                if label_prefix in tgt and (not item.display or item.display in tgt):
                    annotated = tgt
                elif not item.display or item.display in tgt:
                    annotated = f"{label_prefix}：{tgt}"
                else:
                    annotated = f"{label_prefix}：{item.display}（{tgt}）"
                new_targets.append(annotated[:300])
            else:
                new_targets.append(tgt)
        id_note = f"（ID={item.record_id}）" if item.record_id and item.record_id != item.display else ""
        detail_text = f"最近交付列表第 {pos} 行：{item.display}{id_note}"[:500]
        binding_detail = ApprovalDetail("target_rule", "列表序号绑定", detail_text)
        new_details = (binding_detail, *spec.details[:199])
        return replace(spec, targets=tuple(new_targets), details=new_details)

    return _decorate


def _override_write_inputs_for_ordinal(inputs: dict, definition, resolution: OrdinalResolution, s, turn: dict) -> dict:
    """Enforce program ordinal target on existing-record write inputs when model disagrees."""
    item = resolution.item
    delivered = resolution.delivered_list
    if item is None or not isinstance(inputs, dict):
        return inputs
    ref_inputs = set(getattr(definition, "reference_inputs", ()) or ()) if definition is not None else set()
    cand_keys = [k for k in _ORDINAL_TARGET_KEYS if k in inputs and (not ref_inputs or k in ref_inputs)]
    if not cand_keys and ref_inputs:
        schema_props = {}
        try:
            schema_props = json.loads(definition.input_json).get("properties", {})
        except Exception:
            schema_props = {}
        cand_keys = [k for k in _ORDINAL_TARGET_KEYS if k in ref_inputs and k in schema_props and k in inputs]
    if not cand_keys:
        return inputs
    key = cand_keys[0]
    raw_target = inputs.get(key)
    out = dict(inputs)
    if key in ("id", "record_id") and item.record_id:
        replacement = item.record_id
    elif key == "no":
        no_alias = next((a for a in item.aliases if a and a != item.record_id and not a.isdigit()), "")
        replacement = no_alias or item.display or item.record_id
    else:
        has_dup_display = (
            delivered is not None
            and bool(item.display)
            and sum(1 for row in delivered.items if row.display == item.display) > 1
        )
        op_name = getattr(definition, "name", "") if definition is not None else ""
        if has_dup_display and item.record_id and op_name in {"update_record", "toggle_record_status", "assign_record_relations"}:
            replacement = f"{item.display}（ID={item.record_id}）"
        else:
            replacement = item.display or item.record_id
    if not target_matches_bound(raw_target, item):
        s.ledger.append(
            "list_ordinal_override",
            stage="write_propose",
            operation=getattr(definition, "name", ""),
            field=key,
            model_target=str(raw_target)[:120],
            bound_position=resolution.resolved_position,
            bound_id=item.record_id,
            bound_display=item.display,
        )
        out[key] = replacement
    entity = delivered.entity if delivered is not None else ""
    note_candidates(turn, [(entity, v) for v in (replacement, item.display, item.record_id, *item.aliases) if v])
    return out


class YudaoTurnExecutor(ModelDrivenTurnExecutor):
    """Canonical Yudao composition of the application-neutral model-driven executor."""

    program_read_delivery = False
    direct_skill_operations = True

    def _ctx(self) -> SlimTurnContext:
        ctx = getattr(self, "turn_context", None)
        if ctx is None:
            ctx = SlimTurnContext()
            self.turn_context = ctx
        return ctx

    def _run(self, state):
        ctx = self._ctx()
        prev_request = ctx.current_request
        prev_earlier = ctx.earlier_requests
        prev_intent = ctx.write_intent
        prev_tables = ctx.turn_tables
        prev_explicit_sort = ctx.explicit_sort
        prev_prefix_limit = ctx.prefix_limit
        prev_ordinal = ctx.ordinal_binding
        prev_model_state = getattr(self, "_active_model_state", None)
        ctx.current_request = state.message.text
        ctx.explicit_sort = has_explicit_sort_request(state.message.text)
        ctx.prefix_limit = extract_prefix_limit(state.message.text)
        ctx.ordinal_binding = None
        self._active_model_state = state
        self.knowledge.turn_targets = {}
        self.knowledge.probed_s3_edges = set()
        self.knowledge.last_writing_get_allowed = False
        context = self.conversation_state.model_context() or {}
        ctx.earlier_requests = tuple(str(turn["user"]) for turn in context.get("prior_turns", ()))
        self._sync_verified_creates_for_session(
            self._session_idempotency_key(state),
            prior_turns=context.get("prior_turns"),
        )
        prior_draft = preceding_draft_handoff(context.get("prior_turns"))
        intent = classify_write_intent(state.message.text, prior_draft=prior_draft)
        if intent.mode == "save" and not state.approvals.mutations_enabled:
            # Nothing can be saved here; words like 审核 or 改成 only describe data.
            intent = WriteIntent("neutral")
        ctx.write_intent = intent
        if getattr(self, "procedures", None) is not None:
            self.procedures.form_fill = None
            self.procedures.turn_context = ctx
        ordinal_ref = parse_ordinal_reference(state.message.text)
        if ordinal_ref is not None:
            raw_list = self.conversation_state.latest_delivered_list()
            try:
                delivered = DeliveredList.from_dict(raw_list) if raw_list is not None else None
            except ValueError:
                delivered = None
            resolution = resolve_ordinal_binding(ordinal_ref, delivered)
            ctx.ordinal_binding = resolution
            if resolution.status == "missing_list":
                state.ledger.append(
                    "list_ordinal_missing",
                    phrase=ordinal_ref.raw_phrase,
                    write_intent=intent.mode,
                )
                if intent.mode in {"save", "draft"}:
                    question = (
                        f"当前对话里还没有已交付的列表可供按「{ordinal_ref.raw_phrase}」定位写入目标。"
                        "请先让我列出相关记录，或直接告诉我具体的记录名称或编号。"
                    )
                    state.terminal_reason = "needs_clarification"
                    state.stop_reason = "needs_clarification"
                    state.clarification = {
                        "schema_version": 1,
                        "clarification_id": f"{state.run_id}-ordinal"[:100],
                        "task_id": state.run_id[:100],
                        "question": question[:500],
                        "response_kind": "free_text",
                        "choices": [],
                    }
                    try:
                        return question
                    finally:
                        ctx.ordinal_binding = prev_ordinal
                        ctx.prefix_limit = prev_prefix_limit
                        ctx.explicit_sort = prev_explicit_sort
                        ctx.turn_tables = prev_tables
                        self._active_model_state = prev_model_state
                        ctx.write_intent = prev_intent
                        ctx.earlier_requests = prev_earlier
                        ctx.current_request = prev_request
            elif resolution.status == "out_of_range":
                n_items = len(delivered.items) if delivered is not None else 0
                state.ledger.append(
                    "list_ordinal_out_of_range",
                    phrase=ordinal_ref.raw_phrase,
                    requested_position=ordinal_ref.position,
                    from_end=ordinal_ref.from_end,
                    list_size=n_items,
                )
                question = (
                    f"最近交付的列表共有 {n_items} 行，不存在「{ordinal_ref.raw_phrase}」"
                    f"（有效范围为第 1 行至第 {n_items} 行）。请确认要查看或操作第几行，或直接提供记录名称。"
                )
                state.terminal_reason = "needs_clarification"
                state.stop_reason = "needs_clarification"
                state.clarification = {
                    "schema_version": 1,
                    "clarification_id": f"{state.run_id}-ordinal"[:100],
                    "task_id": state.run_id[:100],
                    "question": question[:500],
                    "response_kind": "free_text",
                    "choices": [],
                }
                try:
                    return question
                finally:
                    ctx.ordinal_binding = prev_ordinal
                    ctx.prefix_limit = prev_prefix_limit
                    ctx.explicit_sort = prev_explicit_sort
                    ctx.turn_tables = prev_tables
                    self._active_model_state = prev_model_state
                    ctx.write_intent = prev_intent
                    ctx.earlier_requests = prev_earlier
                    ctx.current_request = prev_request
            bound_item = resolution.item
            if bound_item is not None and resolution.delivered_list is not None:
                state.ledger.append(
                    "list_ordinal_bound",
                    phrase=ordinal_ref.raw_phrase,
                    position=resolution.resolved_position,
                    record_id=bound_item.record_id,
                    display=bound_item.display,
                    source_path=resolution.delivered_list.source_path,
                    list_size=len(resolution.delivered_list.items),
                )
                if bound_item.record_id and "/" in resolution.delivered_list.source_path:
                    src_prefix = resolution.delivered_list.source_path.rsplit("/", 1)[0]
                    if not src_prefix.startswith("/admin-api/"):
                        src_prefix = "/admin-api/" + src_prefix.lstrip("/")
                    self.knowledge.turn_targets.setdefault(src_prefix, set()).add(bound_item.record_id)
        else:
            latest_fn = getattr(self.conversation_state, "latest_delivered_list", None)
            raw_list = latest_fn() if callable(latest_fn) else None
            try:
                delivered = DeliveredList.from_dict(raw_list) if raw_list is not None else None
            except ValueError:
                delivered = None
            carried = _carry_over_missing_ordinal(context, state.message.text, delivered)
            if carried is not None:
                ctx.ordinal_binding = carried
                state.ledger.append(
                    "list_ordinal_missing_carried_over",
                    phrase=carried.reference.raw_phrase,
                    write_intent=intent.mode,
                )
        handoffs = getattr(self.knowledge, "handoffs", BASELINE_SESSION_HANDOFFS)
        date_override = getattr(self, "_date_override", getattr(self, "today", ""))
        time_zone = getattr(self, "_time_zone", "Asia/Shanghai")
        today_val = _today(date_override, time_zone)
        tables = TurnTables(handoffs, time_zone=getattr(self.knowledge, "_zone", time_zone))
        ctx.today = today_val
        self.knowledge.session_today = today_val
        ctx.turn_tables = (tables, today_val, time_zone)
        try:
            with turn_actor_reads(self.knowledge.client, turn_context=ctx, knowledge=self.knowledge):
                return super()._run(state)
        finally:
            ctx.ordinal_binding = prev_ordinal
            ctx.prefix_limit = prev_prefix_limit
            ctx.explicit_sort = prev_explicit_sort
            ctx.turn_tables = prev_tables
            self._record_session_read_targets(state, tables)
            tables.close()
            self._active_model_state = prev_model_state
            ctx.write_intent = prev_intent
            ctx.earlier_requests = prev_earlier
            ctx.current_request = prev_request

    def _tools(self, turn):
        ctx = self._ctx()
        intent = ctx.write_intent
        if getattr(self, "verify", False):
            page_request = re.search(
                r"打开|进入|跳转|切到|切换.{0,20}(?:页签|视图)|翻页|翻到|标出|高亮|"
                r"(?:查看|看看|看一下).{0,30}(?:页面|详情)|"
                r"(?:在|把).{0,30}(?:页面|列表).{0,20}(?:筛选|过滤)", ctx.current_request)
            if (turn.get("writes") is None and not turn.get("read_only") and (page_request and turn.get("query_answers") or
                    isinstance(intent, WriteIntent) and intent.mode in {"draft", "save"})):
                turn["review_completion"] = True
        offered = super()._tools(turn)
        if _read_only_status_question(ctx.current_request):
            return [tool for tool in offered
                    if tool["function"]["name"] in (_STATUS_READ_TOOLS | (_TABLE_TOOLS if ctx.turn_tables else frozenset()))]
        if not isinstance(intent, WriteIntent) or intent.mode != "draft":
            return offered
        names = {"load_skill", "read_skill_resource", "propose_operation", "request_submit"}
        writes = turn.get("writes")
        if writes is not None:
            avail = getattr(writes, "available_definitions", writes.definitions)
            names.update(definition.name for definition in avail())
        return [tool for tool in offered if tool["function"]["name"] not in names]

    def _publish_step(self, facts: dict, turn_id: str = "") -> None:
        if getattr(self, "harness", None) is not None:
            super()._publish_step(facts, turn_id)
            return
        channel = getattr(self, "channel", None)
        if channel is not None and hasattr(channel, "publish"):
            from web_operation_agent.transport.panel_view import describe_step, step_facts
            text = describe_step(facts)
            if text:
                channel.publish(
                    "progress",
                    {"state": "step", "message": text, "step": step_facts(facts)},
                    turn_id=turn_id,
                )

    def _submit_allowed(self, turn):
        ctx = self._ctx()
        intent = ctx.write_intent
        return not (isinstance(intent, WriteIntent) and intent.mode == "draft") \
            and not _draft_only_request(ctx.current_request or "")

    def _emit_check_fired(self, s, check: str, *, outcome: str = "blocked",
                          attempt: int = 1, answer_preserved: bool = False) -> None:
        _emit_yudao_check_fired(self, s, check, outcome=outcome, attempt=attempt, answer_preserved=answer_preserved)

    def _concurrent_read_commit(self, s, name: str, args: dict, prepared, turn) -> LoopToolResult:
        ctx = self._ctx()
        prev_turn = ctx.executor_turn
        ctx.executor_turn = turn
        try:
            return super()._concurrent_read_commit(s, name, args, prepared, turn)
        finally:
            ctx.executor_turn = prev_turn

    def _invoke_tool(self, s, name, args, turn):
        ctx = self._ctx()
        if _read_only_status_question(ctx.current_request):
            if name not in (_STATUS_READ_TOOLS | (_TABLE_TOOLS if ctx.turn_tables else frozenset())):
                self._emit_check_fired(s, "read_only_question")
                return LoopToolResult("本轮只询问状态；请根据当前账号的只读接口结果直接回答，不操作页面。",
                                      kind="read", state="refused", error_code="read_only_question")
        intent = ctx.write_intent
        if isinstance(intent, WriteIntent) and intent.mode == "draft":
            writes = turn.get("writes")
            avail = getattr(writes, "available_definitions", writes.definitions) if writes is not None else (lambda: ())
            operations = {definition.name for definition in avail()}
            if name in {"load_skill", "read_skill_resource", "propose_operation"} | operations:
                self._emit_check_fired(s, "draft_only")
                return LoopToolResult("用户本轮只要求预填表单；Skill 写入工具不可用。",
                                      kind="write", state="refused", error_code="draft_only")
        before = getattr(s, "obs", None)
        ordinal_binding = getattr(ctx, "ordinal_binding", None)
        if ordinal_binding is not None and getattr(ordinal_binding, "status", "") == "missing_list":
            blocked_label = ""
            if name == "request_submit":
                blocked_label = str(args.get("label") or args.get("button") or "request_submit")
            elif name == "highlight":
                target_el = _safe_element(getattr(self, "procedures", None), before, args.get("index"))
                lbl = _control_name(target_el) if target_el is not None else str(args.get("label") or "")
                if _is_mutating_handoff_control(lbl, target_el):
                    blocked_label = lbl or ("switch" if getattr(target_el, "role", "") == "switch" else "highlight")
            elif name == "fill_fields":
                for arg_key in ("then_highlight", "then_click"):
                    val = str(args.get(arg_key) or "").strip()
                    if val and _is_mutating_handoff_control(val):
                        blocked_label = val
                        break
            elif name == "click":
                target_el = _safe_element(getattr(self, "procedures", None), before, args.get("index"))
                if target_el is not None and (
                    getattr(target_el, "role", "") in _ACTIONABLE_CLICK_ROLES
                    or getattr(target_el, "tag", "") in _ACTIONABLE_CLICK_TAGS
                ):
                    lbl = _control_name(target_el)
                    if _is_mutating_handoff_control(lbl, target_el):
                        blocked_label = lbl or ("switch" if getattr(target_el, "role", "") == "switch" else "click")
            if blocked_label:
                s.ledger.append(
                    "list_ordinal_missing_handoff_blocked",
                    tool=name,
                    label=blocked_label,
                    phrase=ordinal_binding.reference.raw_phrase,
                )
                return LoopToolResult(
                    _ORDINAL_MISSING_BLOCK_MSG,
                    kind="write",
                    state="needs_input",
                    dispatch="not_dispatched",
                    error_code="list_ordinal_missing",
                )
        receipt_start = len(getattr(self, "_tool_receipts", ()))
        if self.native_submit is not None and name in {"fill_fields", "input", "select"} and before is not None:
            anchor = next((e for e in before.elements
                           if _business_scope(e.attrs.get("form_scope"))
                           and e.attrs.get("page_control") != "query"), None)
            if anchor is not None:
                self.capture_form_baseline(s, turn, anchor)
            else:
                s.ledger.append("native_submit_baseline", captured=False, reason="no_business_form_on_the_page",
                                sample=[{k: str(v)[:40] for k, v in e.attrs.items() if k.startswith(("form", "field", "page_c"))}
                                        for e in before.elements if e.attrs.get("field_label")][:4])
        marked_before = str(turn.get("marked") or "")
        prev_turn = ctx.executor_turn
        ctx.executor_turn = turn
        try:
            result = super()._invoke_tool(s, name, args, turn)
        finally:
            ctx.executor_turn = prev_turn
        if result.review_completion and not getattr(self, "verify", False):
            result = replace(result, review_completion=False)
        if result.state == "refused" and result.error_code == "unrequested_draft_field":
            self._emit_check_fired(s, "unrequested_draft_field")
        if self.native_submit is not None:
            marked_now = str(turn.get("marked") or getattr(result, "marked", None) or "")
            if (marked_now and not turn.get("submit_handoff_blocked")
                    and (marked_now != marked_before or not turn.get("handoff_button"))):
                obs_now = getattr(s, "obs", None) or before
                key = _handoff_key(obs_now, marked_now)
                target = (turn.get("submit_targets") or {}).get(key) or {}
                self._ensure_handoff_target_prefixes(s, turn, key)
                target = (turn.get("submit_targets") or {}).get(key) or {}
                if (target.get("kind") == "row"
                        or (_is_submit_handoff_label(marked_now)
                            and _matches_actionable_submit_control(obs_now, marked_now))
                        or turn.get("verified_switch_handoff") == marked_now):
                    turn["handoff_button"] = marked_now
                    turn["handoff_target_key"] = key
                    mark_fn = getattr(self.native_submit, "user_write_mark", None)
                    if callable(mark_fn) and (turn.get("handoff_mark") is None or marked_now != marked_before):
                        turn["handoff_mark"] = mark_fn()
        if self.native_submit is not None and result.entered:
            table_ctx = ctx.turn_tables
            if table_ctx is not None and not turn.get("_seeded_precomputed_dates"):
                turn["_seeded_precomputed_dates"] = True
                for val in getattr(table_ctx[0], "precomputed_date_values", ()):
                    note_receipt(turn, "", val)
            self.note_entries(s, turn, result.entered, before,
                              receipts=self._tool_receipts[receipt_start:])
            ledger = turn.get("source_ledger")
            observed = before
            for receipt in self._tool_receipts[receipt_start:]:
                target = next((e for e in getattr(observed, "elements", ())
                               if e.ref == receipt.args_echo.get("ref")), None)
                if (receipt.ok and receipt.action == "select" and target is not None
                        and target.attrs.get("form_scope") and target.attrs.get("page_control") != "query"):
                    label = _control_name(target)
                    selected = [e for e in getattr(receipt.observation, "elements", ())
                                if e.attrs.get("form_scope") == target.attrs.get("form_scope")
                                and _control_name(e) == label and e.attrs.get("selected_option")]
                    if len(selected) == 1:
                        value = selected[0].attrs["selected_option"]
                        ledger.entries = [replace(entry, candidate=True) if entry.field == label
                                          and entry.value == value else entry for entry in ledger.entries]
                observed = receipt.observation or observed
        if result.entered and name in {"input", "select"} and getattr(self, "procedures", None) is not None:
            entered = dict(result.entered)
            target = self.procedures._element(SimpleNamespace(obs=before), args["index"])
            if (target is not None and target.role in FORM_INPUT_CONTROLS
                    and _business_scope(target.attrs.get("form_scope"))
                    and target.attrs.get("page_control") != "query" and _control_name(target) in entered):
                fill = self.procedures.form_fill
                identity = field_identity(target)
                if fill is None:
                    self.procedures.form_fill = {"before": before,
                        "expected": [(identity, entered[_control_name(target)])]}
                elif any(key[:2] == identity[:2] for key, _ in fill["expected"]):
                    fill["expected"] = [(key, value) for key, value in fill["expected"] if key != identity] + [
                        (identity, entered[_control_name(target)])]
        if isinstance(intent, WriteIntent) and intent.mode == "draft":
            if result.entered:
                observed = before
                for receipt in self._tool_receipts:
                    if receipt.ok and receipt.action in {"fill", "select"}:
                        target = next((e for e in getattr(observed, "elements", ())
                                       if e.ref == receipt.args_echo.get("ref") and e.role in FORM_INPUT_CONTROLS), None)
                        if target is not None and target.attrs.get("form_scope") and target.attrs.get("page_control") != "query":
                            turn.setdefault("draft_form_entries", set()).add(_draft_form_binding(observed, target))
                    observed = receipt.observation or observed
            if (result.marked and result.state == "completed" and result.completion_command
                    and self._completion_proved(s, name, args, result)):
                receipt = next((r for r in self._tool_receipts
                    if r.action == "handoff_form" and r.command_id == result.completion_command), None)
                if receipt is not None:
                    turn.pop("draft_handoff_form", None)
                    submit = receipt.args_echo.get("submit", {})
                    targets = [e for e in receipt.observation.elements if isinstance(submit, dict) and e.role == "button"
                               and plain(e.name) == plain(str(submit.get("label") or ""))
                               and e.attrs.get("form_scope") == submit.get("scope")]
                    if len(targets) == 1:
                        turn["draft_handoff_form"] = self._handoff_form_binding(receipt.observation, targets[0])
        return result

    def _handoff_form_binding(self, observation, target):
        scope = target.attrs.get("form_scope")
        instance = target.attrs.get("form_instance")
        carrier = next(
            (e for e in observation.elements
             if e.role in FORM_INPUT_CONTROLS
             and e.attrs.get("form_scope") == scope
             and e.attrs.get("form_instance") == instance
             and e.attrs.get("form_lifetime")),
            None,
        )
        if carrier is None and not target.attrs.get("form_lifetime"):
            for past in reversed(getattr(self, "_tool_receipts", ())):
                past_obs = getattr(past, "observation", None)
                if past_obs is None:
                    continue
                carrier = next(
                    (e for e in past_obs.elements
                     if e.role in FORM_INPUT_CONTROLS
                     and e.attrs.get("form_scope") == scope
                     and e.attrs.get("form_instance") == instance
                     and e.attrs.get("form_lifetime")),
                    None,
                )
                if carrier is not None:
                    return _draft_form_binding(past_obs, carrier)
        return _draft_form_binding(observation, carrier or target)

    def _ordinal_wrong_row_target(self, turn) -> tuple[str, str] | None:
        ctx = self._ctx() if hasattr(self, "_ctx") else getattr(self, "turn_context", None)
        binding = getattr(ctx, "ordinal_binding", None) if ctx is not None else None
        if binding is None or getattr(binding, "status", "") != "bound" or getattr(binding, "item", None) is None:
            return None
        bound_id = str(getattr(binding.item, "record_id", "") or "").strip()
        if not bound_id or not isinstance(turn, MutableMapping):
            return None
        for target in (turn.get("submit_targets") or {}).values():
            if not isinstance(target, dict):
                continue
            kind = str(target.get("kind") or "")
            if kind == "form" and target.get("mode") != "update":
                continue
            if kind not in {"form", "row"}:
                continue
            actual_id = str(target.get("record_id") or "").strip()
            if actual_id and actual_id != bound_id:
                return (bound_id, actual_id)
        return None

    def _prune_noop_update_form_state(self, _s, turn: dict | None) -> bool:
        """Clear pending draft handoff state for exact no-op `update` `(scope, instance)` forms."""
        if not isinstance(turn, dict):
            return False
        baselines = turn.get("form_baselines") or {}
        changed = turn.get("form_changed_keys") or ()
        noop_keys = {
            k for k, loaded in baselines.items()
            if isinstance(k, tuple) and getattr(loaded, "mode", None) == "update" and k not in changed
        }
        if not noop_keys:
            return False
        pruned = False
        procs = getattr(self, "procedures", None)
        fill = getattr(procs, "form_fill", None) if procs is not None else None
        if isinstance(fill, dict) and fill.get("expected"):
            expected_pairs = {(identity[0], identity[1]) for identity, _v in fill["expected"]}
            fill_keys = {
                fk for el in getattr(fill.get("before"), "elements", ())
                if (fk := self._form_key(el)) is not None
                and (el.attrs.get("form_scope"), el.attrs.get("form_instance")) in expected_pairs
            }
            if not fill_keys:
                fill_keys = expected_pairs
            if fill_keys & noop_keys:
                procs.form_fill = None
                pruned = True
        entries = turn.get("draft_form_entries")
        if isinstance(entries, set):
            kept = {
                b for b in entries
                if not (isinstance(b, tuple) and len(b) >= 5 and (b[2], b[4]) in noop_keys)
            }
            if len(kept) != len(entries):
                turn["draft_form_entries"] = kept
                pruned = True
        return pruned

    def _default_handoff(self, s, turn) -> str:
        """A filled business form that nothing submitted gets its submit control marked by the program."""
        mismatch = self._ordinal_wrong_row_target(turn)
        if mismatch is not None:
            turn["wrong_row_handoff_reason"] = mismatch
            s.ledger.append("wrong_row_handoff_blocked", bound_id=mismatch[0], actual_id=mismatch[1])
            return ""
        if self._prune_noop_update_form_state(s, turn):
            return ""
        fill = getattr(getattr(self, "procedures", None), "form_fill", None)
        if not fill or s.obs is None or turn.get("submit_handoff_blocked"):
            return ""
        handoff = turn.get("handoff")
        if handoff and handoff[0] == self._page_fingerprint(s.obs):
            return str(handoff[1] or "")
        if turn.get("default_handoff_tried") == self._page_fingerprint(s.obs):
            return ""
        turn["default_handoff_tried"] = self._page_fingerprint(s.obs)
        scopes = {(identity[0], identity[1]) for identity, _value in fill["expected"]}
        if len(scopes) != 1:
            return ""
        scope, _instance = next(iter(scopes))
        buttons = [e for e in s.obs.elements if e.role == "button" and e.attrs.get("form_scope") == scope
                   and e.attrs.get("picker_confirm") != "true" and plain(e.name) in SUBMIT_WORDS]
        labels = {e.name.strip() for e in buttons}
        if len(labels) != 1:
            return ""
        req_text = str(
            getattr(getattr(self, "turn_context", None), "current_request", "")
            or getattr(getattr(s, "message", None), "text", "")
            or ""
        )
        drops = self.detect_opening_field_drops(s, turn, buttons[0], request_text=req_text)
        if drops:
            self._note_unrestorable(
                turn,
                self._form_key(buttons[0]),
                buttons[0],
                "编辑表单打开时页面自动清空了已有字段",
                [f"{lbl}：{orig}→空" for _, lbl, orig, _ in drops],
            )
            return ""
        amb_edit = self._check_edit_form_target_ambiguity(s, turn, buttons[0], request_text=req_text)
        if amb_edit is not None:
            turn["submit_handoff_blocked"] = "ambiguous_same_module_target"
            return ""
        chosen_label = next(iter(labels))
        context = self._procedure_context(s, "default_handoff", page_actions=True)
        before = fill["before"]
        restored = turn.get("restored_form_labels", ())
        if restored:
            now = {field_identity(e): e for e in s.obs.elements}
            before = replace(before, elements=[replace(e, attrs=now[field_identity(e)].attrs)
                if _control_name(e) in restored and field_identity(e) in now else e for e in before.elements])
        try:
            expected = product_price_readback(context, before, fill["expected"], self.goal_port.data)
            result = handoff_draft(context, before, expected, chosen_label,
                                   blocked=turn.get("unrestorable_forms"))
        except Exception as exc:  # noqa: BLE001 -- the reply then says it was not done
            s.ledger.append("default_handoff_failed", error_type=type(exc).__name__)
            return ""
        s.ledger.append("default_handoff", marked=result.marked, state=result.state,
                        command=result.completion_command, code=result.error_code)
        if result.marked and result.state == "completed":
            turn["handoff"] = (self._page_fingerprint(s.obs), result.marked)
            turn["marked"] = result.marked
            if self.native_submit is not None:
                turn["handoff_button"] = str(result.marked)
                hkey = _handoff_key(s.obs, str(result.marked))
                turn["handoff_target_key"] = hkey
                self._ensure_handoff_target_prefixes(s, turn, hkey)
                mark_fn = getattr(self.native_submit, "user_write_mark", None)
                if callable(mark_fn):
                    turn["handoff_mark"] = mark_fn()
            return result.marked
        return ""

    def _ensure_handoff_target_prefixes(self, s, turn, key) -> None:
        from web_operation_agent.execution.native_submit import _infer_handoff_prefixes

        if self.native_submit is None or key is None:
            return
        targets = turn.setdefault("submit_targets", {})
        target = targets.get(key)
        if isinstance(target, dict) and target.get("prefixes"):
            return
        record_id = str((target or {}).get("record_id") or "") if isinstance(target, dict) else ""
        inferred = _infer_handoff_prefixes(self.native_submit, s, record_id)
        if not inferred or len(inferred) > 4:
            return
        if not isinstance(target, dict):
            target = {}
            targets[key] = target
        target["prefixes"] = inferred
        target.setdefault("record_id", record_id)

    def export_table(self, ref: str) -> dict | None:
        table_ctx = self._ctx().turn_tables
        if table_ctx is None:
            return None
        try:
            return table_ctx[0].export_table(ref)
        except TurnReadError:
            return None

    def _resolve_finish_table(self, s, arguments: dict) -> dict | None:
        del s
        ref = str((arguments or {}).get("table_ref") or "").strip()
        if not ref or str((arguments or {}).get("status") or "") != "done":
            return None
        return self.export_table(ref)

    def _settle(self, s, current, text):
        table_payload = getattr(s, "finish_table", None)
        input_options = getattr(s, "input_options", None)
        handoff_facts = getattr(s, "handoff_payload", None) or getattr(s, "handoff_facts", None)
        if handoff_facts is not None and getattr(s, "handoff_payload", None) is None:
            setattr(s, "handoff_payload", handoff_facts)
        channel = getattr(self, "channel", None)
        if channel is None or not hasattr(channel, "publish") or (
                table_payload is None and input_options is None and handoff_facts is None):
            return super()._settle(s, current, text)
        orig_publish = channel.publish

        def enriched_publish(kind, payload, **kw):
            if kind == "progress" and isinstance(payload, dict) and "terminal_reason" in payload:
                merged = dict(payload)
                if table_payload is not None:
                    merged.setdefault("table", table_payload)
                if input_options is not None:
                    merged.setdefault("input_options", list(input_options))
                if handoff_facts is not None:
                    merged.setdefault("handoff", dict(handoff_facts))
                return orig_publish(kind, merged, **kw)
            return orig_publish(kind, payload, **kw)

        channel.publish = enriched_publish
        try:
            return super()._settle(s, current, text)
        finally:
            channel.publish = orig_publish

    def _request_submit(self, s, args, turn):
        element = self._element(s, args.get("index")) if isinstance(args, dict) else None
        if (element is not None and _business_scope(element.attrs.get("form_scope"))
                and element.attrs.get("page_control") != "query"
                and not element.attrs.get("row_id")
                and plain(element.name) in SUBMIT_WORDS
                and not turn.get("submit_handoff_blocked")
                and getattr(getattr(self, "procedures", None), "form_fill", None) is not None):
            mismatch = self._ordinal_wrong_row_target(turn)
            if mismatch is not None:
                turn["wrong_row_handoff_reason"] = mismatch
                s.ledger.append("wrong_row_handoff_blocked", bound_id=mismatch[0], actual_id=mismatch[1])
                return LoopToolResult(
                    f"当前打开的编辑表单对应记录编号 #{mismatch[1]} 与用户指定序号绑定的目标记录 #{mismatch[0]} 不一致，"
                    "未标出提交按钮；请返回列表重新定位并打开目标记录后再试。",
                    kind="page",
                    state="refused",
                    error_code="wrong_row_binding",
                )
            label = self._default_handoff(s, turn)
            if label:
                return LoopToolResult(
                    f"本部署对页面表单只做预填交接，已核验并标出「{label}」，停在提交前交给用户自己点击；"
                    "请如实说明已填内容和尚未提交，直接调用 finish(status='done') 结束。",
                    kind="page",
                    state="completed",
                    marked=label,
                )
        res = super()._request_submit(s, args, turn)
        mismatch = self._ordinal_wrong_row_target(turn)
        if mismatch is not None and getattr(res, "state", "") == "completed":
            turn["wrong_row_handoff_reason"] = mismatch
            s.ledger.append("wrong_row_handoff_blocked", bound_id=mismatch[0], actual_id=mismatch[1])
        return res

    def _closing(self, s, turn, args):
        args = super()._closing(s, turn, args)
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

    def _finish_tool(self, turn):
        tool = super()._finish_tool(turn)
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

    def _completion_proved(self, s, name, args, result=None, *, target=None):
        if args.get("answer") and result is not None and result.kind == "page":
            if not any(receipt.action == "handoff_form" and receipt.command_id == result.completion_command
                       for receipt in self._tool_receipts):
                return False
        return super()._completion_proved(s, name, args, result, target=target)

    def _finish_feedback(self, s, turn, args):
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
        feedback = super()._finish_feedback(s, turn, args)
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
                has_page_item = any(item.get("kind") == "page" and item.get("status") == "delivered"
                                    for item in args["items"])
                page_acted = (
                    not facts["home"]
                    and not facts["masked"]
                    and any(r.ok and r.action in {"goto", "click", "fill", "select"}
                            for r in self._tool_receipts)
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

    def _tool_feedback(self, s, turn, name, result, text):
        if name in {"call_api", "tables", "sql"}:
            turn["read_tables_used"] = True
        if result.kind == "page" and any(
            getattr(r, "ok", False)
            and getattr(r, "action", "") in {"goto", "click", "fill", "select", "highlight"}
            for r in self._tool_receipts
        ):
            turn["page_action_completed"] = True
        if result.state == "completed" and result.kind in {"read", "page", "write"} and name != "tables":
            reference = self._ctx().turn_tables[0].issue_receipt()
            s.ledger.append("model_delivery_receipt", tool=name, reference=reference)
            if result.kind == "page":
                observed = [receipt for receipt in self._tool_receipts
                            if receipt.ok and receipt.observation is not None]
                if observed and self._page_fingerprint(observed[-1].observation) == self._page_fingerprint(s.obs):
                    digest = hashlib.sha256(self._page_fingerprint(s.obs).encode()).hexdigest()
                    turn.setdefault("page_delivery_receipts", {})[reference] = digest
                    s.ledger.append("model_page_delivery_receipt", reference=reference,
                                    command_id=observed[-1].command_id, state_sha256=digest)
        return text

    def _selective_thinking_step1_reason(self, s, prompt: str, turn: dict) -> str:
        """Disable blind step-1 thinking before runtime schema/DOM observations arrive."""
        return ""

    def _selective_thinking_step_reason(self, s, prompt: str, turn: dict, *, taken: int) -> str:
        """Trigger lightweight thinking on unqueried non-empty sibling tables when primary returned 0."""
        ctx = self._ctx() if hasattr(self, "_ctx") else getattr(self, "turn_context", None)
        write_intent = getattr(ctx, "write_intent", None) if ctx is not None else None
        if (
            not isinstance(turn, MutableMapping)
            or getattr(s, "write_intent", False)
            or getattr(s, "mutation_outcomes", None)
            or turn.get("written")
            or turn.get("handoff")
            or turn.get("form_field_outcomes")
            or turn.get("_compiled_write_failures")
            or (isinstance(write_intent, WriteIntent) and write_intent.mode in {"draft", "save"})
        ):
            return ""
        tt = getattr(ctx, "turn_tables", None) if ctx is not None else None
        tables = tt[0] if isinstance(tt, tuple) and tt else None
        table_map = getattr(tables, "tables", None) or {}
        if not table_map:
            return ""
        queries = getattr(tables, "queries", None) or {}
        queried_tables: set[str] = set()
        queried_receipts: set[str] = set()
        for qinfo in queries.values():
            if not isinstance(qinfo, dict):
                continue
            st = str(qinfo.get("source_table") or "")
            if st:
                queried_tables.add(st)
            for rec in (qinfo.get("sources") or ()):
                if rec:
                    queried_receipts.add(str(rec))
        if not turn.get("_st_sib_reviewed"):
            for tname, info in table_map.items():
                if "_sib" not in tname:
                    continue
                sib_rows = max(int(info.get("total") or 0), int(info.get("row_count") or 0))
                if (
                    sib_rows <= 0
                    or tname in queried_tables
                    or str(info.get("receipt") or "") in queried_receipts
                ):
                    continue
                base_info = table_map.get(re.sub(r"_sib\d*$", "", tname)) or {}
                base_rows = max(int(base_info.get("total") or 0), int(base_info.get("row_count") or 0))
                if base_rows == 0 or sib_rows > base_rows:
                    turn["_st_sib_reviewed"] = True
                    return "sibling_disambiguation"
        return ""

    def _is_recoverable_st_failure(self, name: str, result: LoopToolResult) -> bool:
        if getattr(result, "error_code", "") in {
            "compiled_write_fallback_to_form",
            "duplicate_sql_query",
            "duplicate_create_already_verified",
            "duplicate_create_same_name_in_session",
            "noop_form_already_matches",
            "unresolved_module_ambiguity",
            "unresolved_target_ambiguity",
            "wrong_module_for_cue",
        }:
            return False
        return super()._is_recoverable_st_failure(name, result)

    @staticmethod
    def _quote_ident(ident: str) -> str:
        return '"' + ident.replace('"', '""') + '"'

    @classmethod
    def _candidate_tables_for_guard(cls, tables: TurnTables) -> tuple[list[tuple[str, dict]], list[tuple[str, dict]]]:
        table_map = getattr(tables, "tables", None) or {}
        if not table_map:
            return [], []
        receipt_to_tname = {
            str(t.get("receipt") or ""): k for k, t in table_map.items() if t.get("receipt")
        }
        queried_tables: set[str] = set()
        for qinfo in (getattr(tables, "queries", None) or {}).values():
            st = str(qinfo.get("source_table") or "")
            if st:
                queried_tables.add(st)
            for srec in qinfo.get("sources") or ():
                if srec in receipt_to_tname:
                    queried_tables.add(receipt_to_tname[srec])
        primary_tables = [
            (k, t) for k, t in table_map.items()
            if "_sib" not in k or k in queried_tables
        ]
        if queried_tables:
            scoped = [(k, t) for k, t in primary_tables if k in queried_tables]
            return scoped, scoped
        return (primary_tables[-1:] if primary_tables else []), primary_tables

    @classmethod
    def _safe_num_col_values(cls, conn, tname: str, col: str, valid_cols: set[str]) -> list[int | float]:
        if col not in valid_cols or not (_SAFE_SQL_IDENT_RE.fullmatch(tname) and _SAFE_SQL_IDENT_RE.fullmatch(col)):
            return []
        qtbl, qcol = cls._quote_ident(tname), cls._quote_ident(col)
        try:
            rows = conn.execute(
                f"SELECT DISTINCT {qcol} FROM {qtbl} WHERE {qcol} IS NOT NULL LIMIT 200"
            ).fetchall()
            if not isinstance(rows, (list, tuple)):
                return []
        except Exception:  # noqa: BLE001 -- advisory unit check never breaks delivery
            return []
        out: list[int | float] = []
        for row in rows:
            if not isinstance(row, (tuple, list)) or not row:
                continue
            val = row[0]
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                out.append(val)
        return out

    @classmethod
    def _unconverted_fen_pairs(
        cls,
        tables: TurnTables,
        fen_tables: list[tuple[str, dict]],
        answer_text: str,
        *,
        sql_statements: tuple[tuple[str, str], ...] | list[tuple[str, str]] = (),
    ) -> list[tuple[str, int | float, float]]:
        conn = getattr(tables, "connection", None)
        table_units = getattr(tables, "table_units", None) or {}
        has_currency = any(tok in answer_text for tok in ("元", "¥", "￥"))
        if conn is None or not callable(getattr(conn, "execute", None)) or not has_currency:
            return []
        table_queries = getattr(tables, "queries", None) or {}
        if not table_units and not (sql_statements and table_queries):
            return []

        def _norm_num(v: object) -> float | None:
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return None
            f = float(v)
            return round(f, 6) if math.isfinite(f) else None

        yuan_values: set[float] = set()
        for tname, tinfo in (getattr(tables, "tables", None) or {}).items():
            valid_cols = set(tinfo.get("columns") or ())
            for ycol in (table_units.get(tname) or {}).get("yuan_cols") or ():
                for val in cls._safe_num_col_values(conn, tname, ycol, valid_cols):
                    nv = _norm_num(val)
                    if nv is not None:
                        yuan_values.add(nv)

        fen_col_values: list[tuple[str, int]] = []
        all_fen_ints: set[int] = set()
        for tname, tinfo in fen_tables:
            valid_cols = set(tinfo.get("columns") or ())
            for col in (table_units.get(tname) or {}).get("fen_cols") or ():
                for val in cls._safe_num_col_values(conn, tname, col, valid_cols):
                    if isinstance(val, int):
                        all_fen_ints.add(val)
                        fen_col_values.append((col, val))
        all_fen_yuan = {round(fv / 100.0, 6) for fv in all_fen_ints}

        all_q_nums: set[float] = set()
        if isinstance(table_queries, dict):
            for qinfo in table_queries.values():
                if not isinstance(qinfo, dict):
                    continue
                for r in qinfo.get("rows") or ():
                    if isinstance(r, (list, tuple)):
                        for c in r:
                            nv = _norm_num(c)
                            if nv is not None:
                                all_q_nums.add(nv)

        def _printed_num_as_yuan(num_val: float, *, allow_zero_dec: bool = True) -> bool:
            if abs(num_val - round(num_val)) < 1e-6:
                iv = int(round(num_val))
                comma = f"{iv:,}"
                alts = [str(iv)] + ([comma] if comma != str(iv) else [])
                num_alt = "|".join(re.escape(a) for a in alts)
                dec_opt = r"(?:\.0+)?" if allow_zero_dec else ""
                pat = (
                    rf"(?:[¥￥]\s*[*_`]*\s*(?:{num_alt}){dec_opt}(?![0-9.])"
                    rf"|(?<![0-9.,])(?:{num_alt}){dec_opt}\s*[*_`]*\s*元)"
                )
                return bool(re.search(pat, answer_text))
            s_val = round(num_val, 2)
            forms = [f"{s_val:.2f}", f"{s_val:.2f}".rstrip("0").rstrip(".")]
            if round(s_val * 10) == s_val * 10:
                forms.append(f"{s_val:.1f}")
            if abs(s_val) >= 1000:
                forms.extend([f"{s_val:,.2f}", f"{s_val:,.2f}".rstrip("0").rstrip(".")])
            return any(
                re.search(
                    rf"(?:[¥￥]\s*[*_`]*\s*{re.escape(f)}(?![0-9.])"
                    rf"|(?<![0-9.,]){re.escape(f)}\s*[*_`]*\s*元)",
                    answer_text,
                )
                for f in dict.fromkeys(forms)
            )

        unconverted: list[tuple[str, int | float, float]] = []
        seen_pairs: set[tuple[str, int | float]] = set()
        for col, val in fen_col_values:
            if val < 100 or round(float(val), 6) in yuan_values or round(float(val), 6) in all_q_nums:
                continue
            if not _printed_num_as_yuan(float(val), allow_zero_dec=(val % 100 != 0)):
                continue
            if _printed_num_as_yuan(val / 100.0):
                continue
            if (val * 100) in all_fen_ints:
                continue
            if (col, val) not in seen_pairs:
                seen_pairs.add((col, val))
                unconverted.append((col, val, round(val / 100.0, 2)))

        if isinstance(table_queries, dict) and sql_statements:
            for qref, qsql in sql_statements:
                if not _SQL_DIV_100_RE.search(qsql or ""):
                    continue
                qinfo = table_queries.get(qref)
                if not isinstance(qinfo, dict):
                    continue
                cols = list(qinfo.get("columns") or ())
                rows = list(qinfo.get("rows") or ())
                if not rows or len(rows) > 50:
                    continue
                for row in rows:
                    if not isinstance(row, (list, tuple)):
                        continue
                    for idx, cell in enumerate(row):
                        nv = _norm_num(cell)
                        if nv is None or nv <= 0:
                            continue
                        cname = str(cols[idx]) if idx < len(cols) else ""
                        if not cname or _COUNT_OR_ID_COL_RE.match(cname) or not _MONEY_RESULT_COL_RE.search(cname):
                            continue
                        for mult in (10, 100):
                            scaled = round(nv * mult, 6)
                            if scaled < 1.0 or scaled in all_q_nums or scaled in yuan_values or scaled in all_fen_yuan:
                                continue
                            if _printed_num_as_yuan(scaled):
                                rep: int | float = int(round(scaled)) if abs(scaled - round(scaled)) < 1e-6 else round(scaled, 2)
                                tag = f"sql:{qref}.{cname or f'c{idx}'}_{mult}x"
                                if (tag, rep) not in seen_pairs:
                                    seen_pairs.add((tag, rep))
                                    unconverted.append((tag, rep, round(nv, 2)))
        return unconverted

    @staticmethod
    def _norm_score_cell(val: object) -> object:
        if val is None or isinstance(val, bool):
            return None
        if isinstance(val, (int, float)):
            f = float(val)
            if not math.isfinite(f):
                return None
            return int(f) if f == int(f) else round(f, 6)
        if isinstance(val, str):
            s = val.strip()
            try:
                f = float(s)
                if math.isfinite(f):
                    return int(f) if f == int(f) else round(f, 6)
            except ValueError:
                return s
        return str(val)

    @classmethod
    def _divergent_score_columns(
        cls,
        tables: TurnTables,
        candidate_tables: list[tuple[str, dict]],
    ) -> tuple[str, list[str], int] | None:
        conn = getattr(tables, "connection", None)
        table_siblings = getattr(tables, "table_siblings", None) or {}
        if conn is None or not callable(getattr(conn, "execute", None)) or not table_siblings:
            return None
        for tname, tinfo in candidate_tables:
            if not _SAFE_SQL_IDENT_RE.fullmatch(tname):
                continue
            valid_cols = set(tinfo.get("columns") or ())
            raw_scores = (table_siblings.get(tname) or {}).get("scores") or ()
            score_cols = [c for c in raw_scores if c in valid_cols and _SAFE_SQL_IDENT_RE.fullmatch(c)][:3]
            if len(score_cols) < 2:
                continue
            qcols = ", ".join(cls._quote_ident(c) for c in score_cols)
            qtbl = cls._quote_ident(tname)
            try:
                rows = conn.execute(f"SELECT {qcols} FROM {qtbl} LIMIT 200").fetchall()
                if not isinstance(rows, (list, tuple)):
                    continue
            except Exception:  # noqa: BLE001
                continue
            diff_rows = 0
            for row in rows:
                if not isinstance(row, (tuple, list)) or len(row) < len(score_cols):
                    continue
                vals = row[:len(score_cols)]
                if any(not isinstance(c, (int, float, str, type(None))) or isinstance(c, bool) for c in vals):
                    continue
                normed = {cls._norm_score_cell(c) for c in vals}
                if len(normed) >= 2:
                    diff_rows += 1
            if diff_rows > 0:
                return (tname, score_cols, diff_rows)
        return None

    @staticmethod
    def _turn_sql_statements(turn: dict, table_queries: dict) -> list[tuple[str, str]]:
        """Merge SQL statements recorded on `turn` with statements retained in `TurnTables.queries`."""
        merged: list[tuple[str, str]] = []
        seen_qrefs: set[str] = set()
        for qref, qsql in (turn.get("_sql_statements") or ()):
            ref = str(qref or "")
            sql = str(qsql or "")
            if ref and sql and ref not in seen_qrefs:
                seen_qrefs.add(ref)
                merged.append((ref, sql))
        if isinstance(table_queries, dict):
            for qref, qinfo in table_queries.items():
                ref = str(qref or "")
                if not ref or ref in seen_qrefs or not isinstance(qinfo, dict):
                    continue
                sql = str(qinfo.get("sql") or "")
                if sql:
                    seen_qrefs.add(ref)
                    merged.append((ref, sql))
        return merged

    def _check_read_guardrails(self, s, turn: dict, args: dict, ctx, tables: TurnTables) -> DeliveryFeedback | None:
        """One-shot deterministic guardrails catching silent calculation/pagination/unit/filter errors."""
        if (
            turn.get("written")
            or turn.get("handoff")
            or (isinstance(ctx.write_intent, WriteIntent) and ctx.write_intent.mode in {"draft", "save"})
        ):
            return None
        prompt_text = str(getattr(getattr(s, "message", None), "text", "") or "")
        answer_text = str(args.get("answer") or "")
        if "items" in args and isinstance(args.get("items"), (list, tuple)):
            item_lines = " ".join(
                str(it.get("item") or "") for it in args["items"] if isinstance(it, dict)
            )
            answer_text = f"{answer_text}\n{item_lines}".strip()
        table_map = getattr(tables, "tables", None) or {}
        table_queries = getattr(tables, "queries", None) or {}
        sql_statements = self._turn_sql_statements(turn, table_queries)
        candidate_tables, fen_tables = self._candidate_tables_for_guard(tables)
        st_enabled, st_max_calls, _ef, _mt = _selective_thinking_config()

        def _fire(code: str, msg: str, **meta) -> DeliveryFeedback:
            if st_enabled and st_max_calls > 0 and turn.get("_st_used", 0) < st_max_calls:
                turn["_st_pre_finish_review"] = True
            s.ledger.append("read_guard_fired", guard=code, **meta)
            return DeliveryFeedback(code, msg)

        div_bad = turn.get("sql_misdivided_yuan")
        if div_bad and not turn.get("unit_misdiv_bounced"):
            turn["unit_misdiv_bounced"] = True
            qref, bad_cols, _refs = div_bad
            return _fire(
                "money_unit_misdivided",
                f"SQL 查询 {qref} 对本就以「元」存储的字段（{', '.join(bad_cols)}）除以了 100（或乘 0.01）；"
                "请去掉 `/ 100` 用原值重新调用 sql 计算后再交付。",
                table_ref=qref,
                columns=list(bad_cols)[:6],
            )

        if not turn.get("fen_unconverted_bounced") and not _RAW_FEN_PROMPT_RE.search(prompt_text):
            fen_pairs = self._unconverted_fen_pairs(
                tables,
                fen_tables,
                answer_text,
                sql_statements=sql_statements,
            )
            if fen_pairs:
                turn["fen_unconverted_bounced"] = True
                cols_txt = "、".join(dict.fromkeys(c for c, _v, _e in fen_pairs[:6]))
                examples = "，".join(f"{c}={v} 应为 {exp:.2f} 元" for c, v, exp in fen_pairs[:4])
                return _fire(
                    "money_fen_not_converted",
                    f"金额换算或单位核对异常（{cols_txt}：例如 {examples}）；"
                    "请核对 sql 元值与「分 ÷ 100 = 元」口径，确认无 10×/100× 错位后再重新 finish。",
                    pairs=[(c, v) for c, v, _e in fen_pairs[:6]],
                )

        val_bad = turn.get("unrequested_validity_filter")
        if val_bad and not turn.get("unrequested_filter_bounced"):
            turn["unrequested_filter_bounced"] = True
            col_name, src_ref = val_bad
            return _fire(
                "unrequested_implicit_filter",
                f"用户未询问有效期或是否过期，禁止在查询条件中擅自附加 `{col_name}` 过滤（来自 {src_ref}）；"
                "请移除该隐式过期过滤重查后再交付。",
                column=col_name,
                source=str(src_ref)[:120],
            )

        conflict = turn.get("page_vs_empty_api_conflict")
        if (
            conflict
            and not turn.get("page_filter_conflict_bounced")
            and _ZERO_OR_EMPTY_ANSWER_RE.search(answer_text)
        ):
            turn["page_filter_conflict_bounced"] = True
            return _fire(
                "page_filter_conflict",
                f"当前页面 {conflict['path']} 已按筛选参数 {json.dumps(conflict['page_params'], ensure_ascii=False)} "
                f"返回 total={conflict['page_total']} 条记录，而后续 call_api 传参不同导致返回 0 条；"
                "请使用与页面一致的参数重新读取或核对页面有效行后再交付，不得误报 0 条。",
                path=conflict["path"],
                page_total=conflict["page_total"],
            )

        if not turn.get("unqueried_sib_bounced") and _ZERO_RESULT_ANSWER_RE.search(answer_text):
            queried_tables: set[str] = set()
            queried_receipts: set[str] = set()
            for qinfo in table_queries.values():
                if not isinstance(qinfo, dict):
                    continue
                st = str(qinfo.get("source_table") or "")
                if st:
                    queried_tables.add(st)
                for srec in (qinfo.get("sources") or ()):
                    if srec:
                        queried_receipts.add(str(srec))
            for tname, info in table_map.items():
                if "_sib" not in tname:
                    continue
                sib_rows = max(int(info.get("total") or 0), int(info.get("row_count") or 0))
                if sib_rows <= 0:
                    continue
                base_info = table_map.get(re.sub(r"_sib\d*$", "", tname)) or {}
                base_rows = max(int(base_info.get("total") or 0), int(base_info.get("row_count") or 0))
                if base_rows != 0:
                    continue
                sib_receipt = str(info.get("receipt") or "")
                if (
                    tname in queried_tables
                    or (sib_receipt and sib_receipt in queried_receipts)
                    or any(re.search(rf"\b{re.escape(tname)}\b", qsql) for _qr, qsql in sql_statements)
                ):
                    continue
                sib_path = str(info.get("path") or "").strip("/")
                if sib_path and any(
                    "_sib" not in other_name and str(other_info.get("path") or "").strip("/") == sib_path
                    for other_name, other_info in table_map.items()
                ):
                    continue
                if tname in answer_text or (sib_path and sib_path in answer_text):
                    continue
                turn["unqueried_sib_bounced"] = True
                return _fire(
                    "unqueried_sibling_table",
                    f"主接口返回 0 条，但同账号关联旁路表 {tname}（/{sib_path}）已读到 {sib_rows} 条记录且本轮尚未通过 sql 查询。"
                    f"请先用 sql 检查 {tname} 并结合业务口径核实后再重新 finish。",
                    sibling_table=tname,
                    sibling_path=sib_path,
                    sibling_rows=sib_rows,
                )

        sub_bad = turn.get("unfiltered_extremum_subset")
        if sub_bad and not turn.get("extremum_subset_bounced"):
            turn["extremum_subset_bounced"] = True
            tname, qref, prev_where = sub_bad
            return _fire(
                "extremum_subset_mismatch",
                f"极值查询 {qref}（表 {tname}）未继承本轮先前统计 SQL 的过滤条件（{prev_where}）；"
                "请核对用户提问是否针对同一过滤子集（尤其区分已付=0与部分付款），在极值 SQL 中补齐 WHERE 条件后再交付。",
                table=tname,
                table_ref=qref,
            )

        max_rows = max((int(t.get("row_count") or 0) for t in table_map.values()), default=0)
        if (
            _ARITHMETIC_AGG_RE.search(prompt_text)
            and max_rows >= 2
            and not table_queries
            and not turn.get("sql_agg_bounced")
        ):
            turn["sql_agg_bounced"] = True
            return _fire(
                "sql_aggregation_required",
                "多行求和、合计、均值或差额计算严禁心算或直接引用概数；"
                "请先在本轮行表上调用 sql（如 SELECT SUM(...) / COUNT(...)）计算精确结果后再交付。",
                max_rows=max_rows,
            )

        complete_paths = {
            str(t.get("path") or "") for t in table_map.values() if t.get("complete")
        }
        incomplete_tables = [
            t for _k, t in candidate_tables
            if (
                t.get("complete") is False
                and isinstance(t.get("total"), int)
                and t["total"] > int(t.get("row_count") or 0)
                and str(t.get("path") or "") not in complete_paths
            )
        ]
        if (
            incomplete_tables
            and ctx.prefix_limit is None
            and not _SINGLE_PAGE_OR_TOPN_RE.search(prompt_text)
            and not turn.get("incomplete_read_bounced")
        ):
            tinfo = incomplete_tables[-1]
            row_n, tot_n = int(tinfo.get("row_count") or 0), int(tinfo["total"])
            disclosed = bool(
                re.search(rf"未读全|未翻页|{row_n}\s*/\s*{tot_n}|(?:仅|只)[读含展列返].*{row_n}", answer_text)
            )
            wants_scope = bool(_FULL_SCOPE_OR_FILTER_RE.search(prompt_text)) or (
                "统计" in prompt_text and not _PURE_COUNT_CUE_RE.search(prompt_text)
            )
            needs_full = wants_scope or (str(tot_n) not in answer_text)
            if needs_full and not disclosed:
                turn["incomplete_read_bounced"] = True
                return _fire(
                    "incomplete_pagination_read",
                    f"接口 {tinfo.get('path')} 共有 total={tot_n} 条，本轮行表仅读到 {row_n} 条（complete=False）；"
                    "请传 fields 或增大 pageSize 翻页读全后再汇总/列全，不得把单页截断结果当作全量交付。",
                    path=str(tinfo.get("path") or ""),
                    row_count=row_n,
                    total=tot_n,
                )

        table_siblings = getattr(tables, "table_siblings", None) or {}
        if not turn.get("semantic_review_bounced"):
            reasons: list[str] = []
            if table_siblings and _SCORE_PROMPT_RE.search(prompt_text):
                score_diff = self._divergent_score_columns(tables, candidate_tables)
                if score_diff is not None:
                    _stbl, scols, diff_n = score_diff
                    reasons.append(
                        f"多列评分字段存在 {diff_n} 行取值差异（{' vs '.join(scols)}），"
                        "按不同评分列筛选结果不同；请核对业务页面实际展示的评分列或同时核对各评分列差异"
                    )
            if (
                candidate_tables
                and _STATUS_MODIFIER_PROMPT_RE.search(prompt_text)
                and not _ALL_STATUS_EXEMPT_RE.search(prompt_text)
            ):
                conn = getattr(tables, "connection", None)
                sql_clause_texts = [
                    m.group(0)
                    for _qr, qsql in sql_statements
                    for m in (_SQL_FILTER_CLAUSE_RE.search(qsql),)
                    if m is not None
                ]
                status_cols_found: list[str] = []
                any_status_filtered = any(
                    _STATUS_PARAM_RE.search(str(pk)) and pv not in (None, "", [])
                    for _tname, tinfo in candidate_tables
                    for pk, pv in ((tinfo.get("params") if isinstance(tinfo.get("params"), dict) else {}).items())
                )
                if not any_status_filtered:
                    for tname, tinfo in candidate_tables:
                        row_n = int(tinfo.get("row_count") or 0)
                        if row_n <= 0:
                            continue
                        cols = [str(c) for c in (tinfo.get("columns") or ())]
                        scols = [c for c in cols if not c.endswith("_label") and _STATUS_COL_RE.match(c)]
                        if not scols:
                            continue
                        if any(
                            re.search(rf"\b{re.escape(sc)}(?:_label)?\b", clause, re.I)
                            for sc in scols
                            for clause in sql_clause_texts
                        ):
                            any_status_filtered = True
                            break
                        # Skip single-row lookups or complete tables whose status values are all uniform
                        is_incomplete = tinfo.get("complete") is False
                        has_mixed_status = False
                        if not is_incomplete and row_n >= 2 and conn is not None and callable(getattr(conn, "execute", None)):
                            for sc in scols:
                                if _SAFE_SQL_IDENT_RE.fullmatch(tname) and _SAFE_SQL_IDENT_RE.fullmatch(sc):
                                    try:
                                        cnt_row = conn.execute(
                                            f"SELECT COUNT(DISTINCT {self._quote_ident(sc)}) FROM {self._quote_ident(tname)} "
                                            f"WHERE {self._quote_ident(sc)} IS NOT NULL"
                                        ).fetchone()
                                        if cnt_row and isinstance(cnt_row[0], int) and cnt_row[0] >= 2:
                                            has_mixed_status = True
                                            break
                                    except Exception:
                                        pass
                        if is_incomplete or has_mixed_status:
                            status_cols_found.extend(scols)
                if status_cols_found and not any_status_filtered:
                    uniq_scols = list(dict.fromkeys(status_cols_found))
                    reasons.append(
                        f"用户请求包含状态/阶段条件，但本轮接口参数与 SQL WHERE/GROUP BY 均未筛选状态列（{', '.join(uniq_scols[:4])}），"
                        "请核对状态枚举取值并补充筛选或明确区分各状态数量"
                    )
            if reasons:
                turn["semantic_review_bounced"] = True
                return _fire(
                    "semantic_column_review",
                    "交付前请结合本轮回执中的真实列名复核：" + "；".join(reasons) + "，确认口径与用户要求及界面展示一致后再 finish。",
                    reasons=reasons,
                )
        return None

    def _page(self, s, turn):
        ctx = self._ctx() if hasattr(self, "_ctx") else getattr(self, "turn_context", None)
        table_ctx = getattr(ctx, "turn_tables", None) if ctx is not None else None
        if table_ctx is not None:
            turn["turn_tables_ref"] = table_ctx[0]
            if not turn.get("_seeded_precomputed_dates"):
                if not getattr(table_ctx[0], "precomputed_date_values", None):
                    from .page_prompts import _precomputed_dates
                    _precomputed_dates(str(getattr(getattr(s, "message", None), "text", "") or ""), table_ctx)
                turn["_seeded_precomputed_dates"] = True
                for val in getattr(table_ctx[0], "precomputed_date_values", ()) or ():
                    note_receipt(turn, "", val)
        return super()._page(s, turn)

    def _untraced_numbers(self, prompt, answer, turn):
        ctx = self._ctx() if hasattr(self, "_ctx") else getattr(self, "turn_context", None)
        table_ctx = getattr(ctx, "turn_tables", None) if ctx is not None else None
        if table_ctx is not None and "turn_tables_ref" not in turn:
            turn["turn_tables_ref"] = table_ctx[0]
        stripped = _TABLE_TOKEN.sub("", _BARE_RECEIPT.sub("", answer or ""))
        return super()._untraced_numbers(prompt, stripped, turn)

    def _clean_answer(self, answer: str) -> str:
        handoffs = getattr(getattr(self, "knowledge", None), "handoffs", BASELINE_SESSION_HANDOFFS)
        return _clean_user_answer(answer, handoffs)

    def _with_not_executed(self, s, turn, answer):
        return self._clean_answer(super()._with_not_executed(s, turn, answer))

    def _precheck_load_skill(self, s, writes, skill_name: str, turn: dict) -> LoopToolResult | None:
        if writes is None or not str(skill_name or "").strip():
            return None
        token = str(skill_name).strip()
        ops: list[str] = []
        catalog = getattr(writes, "catalog", None)
        if callable(catalog):
            for skill, defs in catalog():
                def_names = [getattr(d, "name", "") for d in (defs or ()) if getattr(d, "name", "")]
                if token in (skill.name, skill.skill_id) or token in def_names:
                    ops = def_names or list(getattr(skill, "write_operations", ()) or ())
                    break
        if not ops and hasattr(writes, "owner_for_operation"):
            if writes.owner_for_operation(token) is not None:
                ops = [token]
        if not ops:
            return None
        ctx = self._ctx() if hasattr(self, "_ctx") else getattr(self, "turn_context", None)
        req = str((ctx.current_request if ctx is not None else "") or getattr(getattr(s, "message", None), "text", "") or "")
        is_create_req = bool(re.search(r"新建|新增|创建|添加|建立|发布|录[一]?[张条份笔]|登记", req))
        prioritized = (
            [op for op in ops if op.endswith("_create")]
            if is_create_req and any(op.endswith("_create") for op in ops)
            else ops
        )
        for op in prioritized:
            amb = self._check_hub_write_ambiguity(s, op, {}, turn=turn)
            if amb is not None:
                return amb
        return None

    def _verified_creates_store(self) -> OrderedDict:
        store = getattr(self, "_verified_creates", None)
        if not isinstance(store, OrderedDict):
            store = OrderedDict()
            self._verified_creates = store
        return store

    def _session_read_targets_store(self) -> OrderedDict:
        store = getattr(self, "_session_read_targets", None)
        if not isinstance(store, OrderedDict):
            store = OrderedDict()
            self._session_read_targets = store
        return store

    def _record_session_read_targets(self, s, tables) -> None:
        if tables is None:
            return
        session_key = self._session_idempotency_key(s)
        table_meta = getattr(tables, "tables", None) or {}
        table_rows = getattr(tables, "table_rows", None) or {}
        store = self._session_read_targets_store()
        for tname, info in table_meta.items():
            if not isinstance(info, dict):
                continue
            rows = table_rows.get(tname) or ()
            if not (2 <= len(rows) <= 20):
                continue
            try:
                total_n = int(info.get("total") if info.get("total") is not None else len(rows))
            except (TypeError, ValueError):
                total_n = len(rows)
            if total_n > 20 or not info.get("complete", len(rows) == total_n):
                continue
            tpath = str(info.get("path") or "").removeprefix("/admin-api/").strip("/")
            entity_slug = tpath.rsplit("/", 1)[0] if "/" in tpath else ""
            if not entity_slug:
                continue
            pairs: list[tuple[str, str]] = []
            seen_rids: set[str] = set()
            for r in rows:
                if not isinstance(r, dict):
                    continue
                rid = str(r.get("id") or "").strip()
                if not rid or rid in seen_rids:
                    continue
                seen_rids.add(rid)
                disp = str(r.get("name") or r.get("title") or r.get("nickname") or "").strip()
                pairs.append((rid, disp))
            if len(pairs) < 2:
                continue
            sess_bucket = store.get(session_key)
            if not isinstance(sess_bucket, OrderedDict):
                sess_bucket = OrderedDict()
                store[session_key] = sess_bucket
            ent_map = sess_bucket.get(entity_slug)
            if not isinstance(ent_map, OrderedDict):
                ent_map = OrderedDict()
            for rid, disp in pairs:
                ent_map[rid] = disp
                ent_map.move_to_end(rid)
                while len(ent_map) > 32:
                    ent_map.popitem(last=False)
            sess_bucket[entity_slug] = ent_map
            sess_bucket.move_to_end(entity_slug)
            while len(sess_bucket) > 64:
                sess_bucket.popitem(last=False)
            store.move_to_end(session_key)
            while len(store) > 64:
                store.popitem(last=False)

    def _session_idempotency_key(self, s) -> str:
        channel_sid = getattr(getattr(self, "channel", None), "session_id", "")
        if channel_sid:
            return str(channel_sid)
        conv = getattr(self, "conversation_state", None)
        conv_id = getattr(conv, "conversation_id", "") if conv is not None else ""
        if conv_id:
            return str(conv_id)
        msg = getattr(s, "message", None)
        sid = getattr(msg, "session_id", "") or getattr(s, "session_id", "")
        if sid:
            return str(sid)
        return str(id(conv if conv is not None else self))

    def _sync_verified_creates_for_session(self, session_key: str, *, prior_turns=None, turn=None) -> None:
        if prior_turns is None:
            conv = getattr(self, "conversation_state", None)
            if conv is None or not hasattr(conv, "model_context"):
                return
            ctx_map = conv.model_context() or {}
            prior_turns = ctx_map.get("prior_turns")
        if not prior_turns:
            self._session_read_targets_store().pop(session_key, None)
            if not (isinstance(turn, MutableMapping) and turn.get("_recorded_verified_create")):
                self._verified_creates_store().pop(session_key, None)

    def _record_verified_create(self, s, operation: str, inputs: dict, result: LoopToolResult, *, turn=None) -> None:
        if (
            not isinstance(inputs, dict)
            or result.write_outcome is None
            or result.write_outcome.state != "completed"
            or result.dispatch != "acknowledged"
        ):
            return
        prop_entity, prop_is_create, _, _ = self._extract_write_operation_shape(operation, inputs)
        if not prop_is_create:
            return
        b_res = getattr(result.write_outcome, "result", None)
        content = b_res.content if b_res is not None and isinstance(getattr(b_res, "content", None), dict) else {}
        audit = b_res.audit if b_res is not None and isinstance(getattr(b_res, "audit", None), dict) else {}
        if content.get("verified") is not True and audit.get("verified") is not True:
            return
        record_id = str(content.get("record_id") or content.get("id") or "").strip()
        if not record_id:
            for eff in content.get("effects") or ():
                if isinstance(eff, dict) and eff.get("verified") is True and eff.get("id") not in (None, ""):
                    record_id = str(eff["id"]).strip()
                    break
        sig = (operation, prop_entity, _canonical_inputs_sha256(inputs, operation=operation))
        session_key = self._session_idempotency_key(s)
        store = self._verified_creates_store()
        bucket = store.get(session_key)
        if not isinstance(bucket, OrderedDict):
            bucket = OrderedDict()
        bucket[sig] = record_id
        bucket.move_to_end(sig)
        name_cf, name_raw = _extract_create_primary_name(operation, inputs)
        if name_cf:
            name_sig = ("__name__", operation, prop_entity, name_cf)
            bucket[name_sig] = (record_id, name_raw)
            bucket.move_to_end(name_sig)
        while len(bucket) > 64:
            bucket.popitem(last=False)
        store[session_key] = bucket
        store.move_to_end(session_key)
        while len(store) > 64:
            store.popitem(last=False)
        if isinstance(turn, MutableMapping):
            turn["_recorded_verified_create"] = True

    def _check_duplicate_verified_create(
        self,
        s,
        operation: str,
        inputs: dict,
        *,
        turn=None,
    ) -> LoopToolResult | None:
        if not isinstance(inputs, dict):
            return None
        prop_entity, prop_is_create, _, _ = self._extract_write_operation_shape(operation, inputs)
        if not prop_is_create:
            return None
        session_key = self._session_idempotency_key(s)
        self._sync_verified_creates_for_session(session_key, turn=turn)
        bucket = self._verified_creates_store().get(session_key)
        if not isinstance(bucket, OrderedDict):
            return None
        ctx = self._ctx() if hasattr(self, "_ctx") else getattr(self, "turn_context", None)
        current_request = str(
            (ctx.current_request if ctx is not None else "")
            or getattr(getattr(s, "message", None), "text", "")
            or ""
        )
        sig = (operation, prop_entity, _canonical_inputs_sha256(inputs, operation=operation))
        if sig in bucket:
            if _EXPLICIT_REPEAT_CREATE_RE.search(current_request):
                return None
            record_id = str(bucket.get(sig) or "").strip()
            id_hint = f"（已生成记录 ID={record_id}）" if record_id else ""
            return LoopToolResult(
                f"完全相同的新建操作（{operation}，实体 {prop_entity or '-'}）已在本会话先前轮次执行并通过回读核验{id_hint}，"
                "本次未重复派发；请直接基于已完成状态回复用户，切勿重复创建。"
                "仅当用户明确要求再新建一条或改建其他模块时，才可重新提案。",
                kind="write",
                state="refused",
                dispatch="not_dispatched",
                error_code="duplicate_create_already_verified",
            )
        name_cf, name_raw = _extract_create_primary_name(operation, inputs)
        if name_cf:
            name_sig = ("__name__", operation, prop_entity, name_cf)
            if name_sig in bucket and not _EXPLICIT_REPEAT_CREATE_RE.search(current_request):
                entry = bucket.get(name_sig)
                if isinstance(entry, tuple) and len(entry) >= 2:
                    record_id, recorded_name = str(entry[0] or "").strip(), str(entry[1] or name_raw).strip()
                else:
                    record_id, recorded_name = str(entry or "").strip(), name_raw
                id_desc = f"ID={record_id}" if record_id else "ID=（见前序回执）"
                return LoopToolResult(
                    f"本会话先前轮次已新建并核验同名记录（{operation}，实体 {prop_entity or '-'}，"
                    f"名称「{recorded_name}」，记录 {id_desc}）。"
                    f"若用户是在为该记录补充或修改字段，请改用对应的修改操作更新该记录（{id_desc}），切勿重复新建第二条同名记录。"
                    "仅当用户明确要求再新建一条时才可重复创建。",
                    kind="write",
                    state="refused",
                    dispatch="not_dispatched",
                    error_code="duplicate_create_same_name_in_session",
                )
        return None

    def _precheck_propose(self, s, writes, operation: str, inputs: dict, turn: dict) -> LoopToolResult | None:
        dup_create = self._check_duplicate_verified_create(s, operation, inputs, turn=turn)
        if dup_create is not None:
            return dup_create
        hub_amb = self._check_hub_write_ambiguity(s, operation, inputs, turn=turn)
        if hub_amb is not None:
            return hub_amb
        return self._check_same_module_target_ambiguity(s, operation, inputs, turn=turn)

    @staticmethod
    def _extract_write_operation_shape(operation: str, inputs: dict) -> tuple[str, bool, str, set[str]]:
        from ..writes.write_definitions import RECORD_OPERATIONS
        from ..writes.write_domain_ops import _OP_ENTITIES
        from ..writes.write_special import STATE_PATHS

        prop_entity = ""
        prop_is_create = False
        prop_target = ""
        prop_keys: set[str] = set()
        if operation in RECORD_OPERATIONS:
            rc = RECORD_OPERATIONS[operation]
            prop_entity = rc.entity
            prop_is_create = operation.endswith("_create")
            if prop_is_create:
                prop_keys = {k for k, v in inputs.items() if v not in (None, "")}
            else:
                prop_target = str(inputs.get("target") or "")
                chg = inputs.get("changes")
                if isinstance(chg, dict):
                    prop_keys = {k for k, v in chg.items() if v not in (None, "")}
        elif operation == "crm_follow_up_create":
            prop_entity = "crm/follow-up-record"
            prop_is_create = True
            prop_keys = {k for k, v in inputs.items() if v not in (None, "")}
        elif operation == "crm_receivable_plan_create":
            prop_entity, prop_is_create = "crm/receivable-plan", True
            prop_keys = {k for k, v in inputs.items() if v not in (None, "")}
        elif operation == "oa_announcement_create":
            prop_entity, prop_is_create = "oa/announcement", True
            prop_keys = {k for k, v in inputs.items() if v not in (None, "")}
        elif operation in _OP_ENTITIES:
            prop_entity = _OP_ENTITIES[operation]
            prop_is_create = operation.endswith("_create")
            if prop_is_create:
                prop_keys = {k for k, v in inputs.items() if v not in (None, "")}
            else:
                prop_target = str(inputs.get("target") or "")
        elif operation in STATE_PATHS:
            prop_entity, prop_is_create = "crm/customer", False
            prop_target = str(inputs.get("target") or "")
        elif operation == "create_record":
            prop_entity = str(inputs.get("entity") or "")
            prop_is_create = True
            raw_fields = inputs.get("fields")
            if isinstance(raw_fields, list):
                prop_keys = {
                    str(item.get("field") or "")
                    for item in raw_fields
                    if isinstance(item, dict) and item.get("value") not in (None, "")
                }
            elif isinstance(raw_fields, dict):
                prop_keys = {k for k, v in raw_fields.items() if v not in (None, "")}
        elif operation in {"update_record", "toggle_record_status", "assign_record_relations"}:
            prop_entity = str(inputs.get("entity") or "")
            prop_is_create = False
            prop_target = str(inputs.get("target") or "")
        return prop_entity, prop_is_create, prop_target, prop_keys

    @staticmethod
    def _longest_common_substring(left: str, right: str) -> str:
        """Longest case-insensitive contiguous substring (ignoring whitespace) shared by both strings."""
        a = re.sub(r"\s+", "", left or "")
        b = re.sub(r"\s+", "", right or "").casefold()
        if not a or not b:
            return ""
        a_low = a.casefold()
        best_start, best_len = 0, 0
        # Standard O(|a|*|b|) DP over short record names (< 100 chars).
        dp = [0] * (len(b) + 1)
        for i, ch in enumerate(a_low, 1):
            next_dp = [0] * (len(b) + 1)
            for j, cb in enumerate(b, 1):
                if ch == cb:
                    length = dp[j - 1] + 1
                    next_dp[j] = length
                    if length > best_len:
                        best_len = length
                        best_start = i - length
            dp = next_dp
        return a[best_start:best_start + best_len]

    _GENERIC_AMBIGUITY_STEMS = frozenset({
        "有限公司", "有限责任公司", "股份有限公司", "集团有限公司",
        "供应商", "采购订单", "销售订单", "联系人", "客户",
    })
    _AMBIGUITY_PUNCT_RE = re.compile(r"[\s（）()【】\[\]「」『』《》\-_—·、，,。:：;；]+")

    def _find_ambiguous_same_module_matches(
        self,
        entity: str,
        target_name: str,
        *,
        current_request: str,
        earlier_requests: tuple[str, ...],
        ordinal_binding,
        unique_identifiers: tuple[str, ...] = (),
    ) -> tuple[str, list[tuple[str, str]]] | None:
        target_clean = (target_name or "").strip()
        target_compact = re.sub(r"\s+", "", target_clean).casefold()
        target_norm = self._AMBIGUITY_PUNCT_RE.sub("", target_clean).casefold()
        if not entity or not target_compact or target_clean.isdigit():
            return None
        combined = "\n".join((*earlier_requests, current_request))
        combined_compact = re.sub(r"\s+", "", combined).casefold()
        combined_norm = self._AMBIGUITY_PUNCT_RE.sub("", combined).casefold()
        if (
            target_compact in combined_compact
            or (target_norm and target_norm in combined_norm)
            or any(ident_cf in combined_compact for ident in unique_identifiers
                   if (ident_cf := re.sub(r"\s+", "", str(ident or "")).casefold()) and len(ident_cf) >= 3)
            or re.search(r"全部|所有|都改|批量|逐条|依次", current_request)
        ):
            return None
        if (
            ordinal_binding is not None
            and getattr(ordinal_binding, "status", "") == "bound"
            and getattr(ordinal_binding, "item", None) is not None
        ):
            return None
        stem = self._longest_common_substring(target_norm, combined_norm)
        stem_cf = stem.casefold()
        if len(stem_cf) < 3 or stem_cf == target_norm or stem_cf in self._GENERIC_AMBIGUITY_STEMS:
            return None
        data = getattr(self.goal_port, "data", None)
        if data is None or not hasattr(data, "find"):
            return None
        try:
            found = data.find(entity, stem, limit=6) or ()
        except Exception:  # noqa: BLE001 -- lookup failures fall through to normal resolution
            return None
        matches: list[tuple[str, str]] = []
        seen_ids: set[str] = set()
        for rec in found:
            rid = str(getattr(rec, "id", "") or "").strip()
            rname = str(getattr(rec, "name", "") or getattr(rec, "display", "") or "").strip()
            if not rid or not rname or rid in seen_ids:
                continue
            rname_norm = self._AMBIGUITY_PUNCT_RE.sub("", rname).casefold()
            if stem_cf in rname_norm:
                seen_ids.add(rid)
                matches.append((rid, rname))
        if len(matches) < 2:
            return None
        cands: list[tuple[str, str, str]] = []
        for rid, rname in matches:
            rname_norm = self._AMBIGUITY_PUNCT_RE.sub("", rname).casefold()
            if rname_norm == target_norm and re.search(
                r"(?:编号|ID|#)\s*[=:：]?\s*" + re.escape(rid) + r"(?![0-9])", combined, re.I
            ):
                return None
            rem = rname_norm.replace(stem_cf, "", 1) if stem_cf in rname_norm else ""
            cands.append((rid, rname_norm, rem))
        rems = [rem for _, _, rem in cands]
        if (
            all(len(rem) >= 2 and not rem.isdigit() and not _AMBIGUITY_ACTION_RE.fullmatch(rem) for rem in rems)
            and len(set(rems)) == len(rems)
            and not any(a != b and a in b for a in rems for b in rems)
        ):
            hits = [(rid, rname_norm) for rid, rname_norm, rem in cands if rem in combined_norm]
            if len(hits) == 1 and hits[0][1] == target_norm:
                return None
        return stem, matches

    @staticmethod
    def _ambiguous_target_result(
        stem: str,
        entity: str,
        matches: list[tuple[str, str]],
        *,
        kind: str = "write",
    ) -> LoopToolResult:
        opts = tuple(
            {
                "id": f"cand_{idx}",
                "label": f"{rname}（ID={rid}）"[:80],
                "prompt": f"修改「{rname}」（ID={rid}）",
            }
            for idx, (rid, rname) in enumerate(matches[:4], start=1)
        )
        prefix = "未提出写入提案也未执行任何修改" if kind == "write" else "不得直接标出提交按钮"
        return LoopToolResult(
            f"同模块（{entity}）中与「{stem}」匹配的记录不止一条，且用户未指明具体哪一条："
            + "；".join(f"{rname}（ID={rid}）" for rid, rname in matches[:4])
            + f"。{prefix}；请先用 finish(status='need_input', ...) 列出候选记录请用户确认目标后再操作。",
            kind=kind,
            state="needs_input",
            dispatch="not_dispatched",
            error_code="ambiguous_same_module_target",
            input_options=opts,
        )

    def _check_edit_form_target_ambiguity(
        self,
        s,
        turn: dict | None,
        element,
        *,
        request_text: str = "",
    ) -> LoopToolResult | None:
        if not turn or element is None or self.native_submit is None:
            return None
        key = self._form_key(element)
        if key is None:
            return None
        loaded = (turn.get("form_baselines") or {}).get(key)
        baseline = (turn.get("form_record_baselines") or {}).get(key)
        target_meta = (turn.get("submit_targets") or {}).get(key) or {}
        if loaded is None or loaded.mode != "update" or not isinstance(baseline, dict):
            return None
        prefixes = target_meta.get("prefixes") or ()
        if not prefixes:
            return None
        entity = str(prefixes[0]).removeprefix("/admin-api/").strip("/")
        target_name = str(
            baseline.get("name") or baseline.get("title") or baseline.get("nickname") or ""
        ).strip()
        ctx = self._ctx() if hasattr(self, "_ctx") else getattr(self, "turn_context", None)
        current_request = str(
            request_text
            or (ctx.current_request if ctx is not None else "")
            or getattr(getattr(s, "message", None), "text", "")
            or ""
        )
        earlier_requests = (
            (ctx.earlier_requests if ctx is not None else ())
            or tuple(getattr(self, "_earlier_words", ()))
        )
        unique_idents = tuple(
            str(baseline.get(k))
            for k in ("code", "no", "mobile", "username", "sn")
            if baseline.get(k) not in (None, "")
        )
        hit = self._find_ambiguous_same_module_matches(
            entity,
            target_name,
            current_request=current_request,
            earlier_requests=earlier_requests,
            ordinal_binding=getattr(ctx, "ordinal_binding", None) if ctx is not None else None,
            unique_identifiers=unique_idents,
        )
        if hit is not None:
            stem, matches = hit
            return self._ambiguous_target_result(stem, entity, matches, kind="page")
        # D1: When editing a `promotion/*` wrapper entity whose target matches a real `product/spu`
        # primary record and the user request never mentioned a promotional activity, prompt to verify
        # entity type rather than silently mutating the wrapper.
        if entity.startswith("promotion/") and entity != "promotion/coupon-template" and target_name:
            combined_req = " ".join((*earlier_requests, current_request))
            if not re.search(r"秒杀|活动|限时|拼团|砍价|满减|促销|积分商城|优惠|轮播|banner|文章", combined_req, re.I):
                spu_id = baseline.get("spuId")
                spu_hits: list[tuple[str, str]] = []
                try:
                    if isinstance(spu_id, int) and spu_id > 0:
                        spu_row = self.knowledge.client.get("product/spu/get-detail", id=spu_id)
                        if isinstance(spu_row, dict) and spu_row.get("name"):
                            spu_name = str(spu_row["name"]).strip()
                            if spu_name and (spu_name in combined_req or spu_name in target_name):
                                spu_hits.append((str(spu_row.get("id") or spu_id), spu_name))
                    if not spu_hits and self.goal_port is not None:
                        stem = re.sub(r"(?:限时|秒杀|拼团|砍价|满减|促销|特惠|优惠|活动).*$", "", target_name).strip()
                        probe = stem if len(stem) >= 3 else target_name
                        found = self.goal_port.records_named(probe, context=s.operation, entities=("product/spu",))
                        for _ent, recs in found:
                            for rid, disp, _addr in recs[:3]:
                                if disp and (disp in combined_req or disp in target_name):
                                    spu_hits.append((str(rid), str(disp)))
                except (DataRefused, KeyError, ValueError, TypeError, AttributeError):
                    spu_hits = []
                if spu_hits:
                    spu_desc = "、".join(f"商城商品 SPU「{disp}」（ID={rid}）" for rid, disp in spu_hits[:3])
                    return LoopToolResult(
                        f"暂未标出提交按钮：当前编辑的是营销活动「{entity}」（{target_name}），"
                        f"但系统中存在同名主实体 {spu_desc}，且用户原话未指向营销活动。"
                        "请先核实目标究竟是商城商品 SPU 还是该营销活动；若应修改商城商品请改为操作 `product/spu`（或向用户确认对象类别）。",
                        kind="page",
                        state="refused",
                        error_code="ambiguous_target",
                    )
        return None

    def _multi_read_unmentioned_target_guard(
        self,
        s,
        *,
        prop_entity: str,
        prop_target: str,
        current_request: str,
        earlier_requests: tuple[str, ...],
        ordinal_binding,
        ctx,
    ) -> LoopToolResult | None:
        if not prop_entity or not prop_target:
            return None
        combined = "\n".join((*earlier_requests, current_request))
        if not combined.strip():
            return None
        if (
            ordinal_binding is not None
            and getattr(ordinal_binding, "status", "") == "bound"
            and getattr(ordinal_binding, "item", None) is not None
        ):
            return None
        if re.search(r"全部|所有|都改|批量|逐条|依次", current_request):
            return None

        m_id = re.search(r"[（(]\s*(?:ID|id|编号)\s*[=:：]?\s*(\d+)\s*[)）]\s*$", prop_target)
        target_id = m_id.group(1) if m_id else (prop_target.strip() if prop_target.strip().isdigit() else "")
        clean_target = re.sub(r"\s*[（(][^（）()]*[）)]\s*$", "", prop_target).strip()

        combined_compact = re.sub(r"\s+", "", combined).casefold()
        combined_norm = self._AMBIGUITY_PUNCT_RE.sub("", combined).casefold()
        if target_id and re.search(rf"(?<!\d){re.escape(target_id)}(?!\d)", combined):
            return None
        clean_compact = re.sub(r"\s+", "", clean_target).casefold()
        clean_norm = self._AMBIGUITY_PUNCT_RE.sub("", clean_target).casefold()
        if (clean_compact and clean_compact in combined_compact) or (clean_norm and clean_norm in combined_norm):
            return None

        # Exempt records created and verified in the same session.
        if target_id:
            session_key = self._session_idempotency_key(s)
            bucket = self._verified_creates_store().get(session_key)
            if isinstance(bucket, OrderedDict):
                for val in bucket.values():
                    rec_id = val[0] if isinstance(val, tuple) and val else val
                    if str(rec_id or "").strip() == target_id:
                        return None

        turn_targets = getattr(getattr(self, "knowledge", None), "turn_targets", None) or {}
        read_ids: list[str] = []
        seen_ids: set[str] = set()
        for prefix, ids in turn_targets.items():
            norm_pref = str(prefix or "").removeprefix("/admin-api/").strip("/")
            if norm_pref != prop_entity:
                continue
            for rid in ids or ():
                rid_s = str(rid or "").strip()
                if rid_s and rid_s not in seen_ids:
                    seen_ids.add(rid_s)
                    read_ids.append(rid_s)
        session_key = self._session_idempotency_key(s)
        sess_entity_map = (self._session_read_targets_store().get(session_key) or {}).get(prop_entity) or {}
        for rid_s in sess_entity_map:
            if rid_s and rid_s not in seen_ids:
                seen_ids.add(rid_s)
                read_ids.append(rid_s)
        if len(read_ids) < 2:
            return None

        rows_by_id: dict[str, dict] = {}
        table_ctx = getattr(ctx, "turn_tables", None) if ctx is not None else None
        if table_ctx is not None:
            store = table_ctx[0]
            table_meta = getattr(store, "tables", None) or {}
            table_rows = getattr(store, "table_rows", None) or {}
            for tname, info in table_meta.items():
                tpath = str(info.get("path") or "").removeprefix("/admin-api/").strip("/")
                if not tpath.startswith(prop_entity + "/"):
                    continue
                for row in table_rows.get(tname) or ():
                    if not isinstance(row, dict):
                        continue
                    rid_s = str(row.get("id") or "").strip()
                    if rid_s in seen_ids and rid_s not in rows_by_id:
                        rows_by_id[rid_s] = row

        if target_id and target_id in rows_by_id:
            trow = rows_by_id[target_id]
            for ident_key in ("code", "no", "barCode", "mobile", "username", "sn"):
                val = trow.get(ident_key)
                val_cf = re.sub(r"\s+", "", str(val or "")).casefold()
                if len(val_cf) >= 3 and val_cf in combined_compact:
                    return None

        display_by_id: dict[str, str] = {}
        for rid_s in read_ids[:6]:
            row = rows_by_id.get(rid_s)
            disp = ""
            if isinstance(row, dict):
                disp = str(row.get("name") or row.get("title") or row.get("nickname") or "").strip()
            if not disp:
                disp = str(sess_entity_map.get(rid_s) or "").strip()
            if not disp:
                data = getattr(self.goal_port, "data", None)
                if data is not None and hasattr(data, "read"):
                    try:
                        rec = data.read(prop_entity, rid_s, ())
                        disp = str(getattr(rec, "display", "") or getattr(rec, "name", "") or "").strip()
                    except Exception:
                        disp = ""
            display_by_id[rid_s] = disp or f"记录 {rid_s}"

        if earlier_requests:
            from .page_module_context import _CLARIFY_DISMISS_RE, _UNCERTAIN_REPLY_RE

            if _UNCERTAIN_REPLY_RE.search(current_request) and not _CLARIFY_DISMISS_RE.search(current_request):
                return LoopToolResult(
                    "用户已明确表示不清楚具体是哪一条记录；不得擅自择一修改，"
                    "请直接调用 finish(status='cannot', ...) 如实说明无法确认目标记录并终止写入。",
                    kind="write",
                    state="refused",
                    dispatch="not_dispatched",
                    error_code="unresolved_target_ambiguity",
                )

        if clean_norm:
            stem = self._longest_common_substring(clean_norm, combined_norm)
            stem_cf = stem.casefold()
            if len(stem_cf) >= 3 and stem_cf not in self._GENERIC_AMBIGUITY_STEMS:
                other_hits = [
                    rid_s
                    for rid_s in read_ids
                    if rid_s != target_id
                    and stem_cf in self._AMBIGUITY_PUNCT_RE.sub("", display_by_id.get(rid_s, "")).casefold()
                ]
                if not other_hits:
                    return None

        ordered_ids = ([target_id] + [r for r in read_ids if r != target_id]) if target_id else list(read_ids)
        matches = [
            (rid_s, (clean_target if (rid_s == target_id and clean_target) else display_by_id.get(rid_s, f"记录 {rid_s}")))
            for rid_s in ordered_ids[:4]
        ]
        return self._ambiguous_target_result(clean_target or "目标记录", prop_entity, matches, kind="write")

    def _check_same_module_target_ambiguity(
        self,
        s,
        operation: str,
        inputs: dict,
        *,
        turn: dict | None = None,
    ) -> LoopToolResult | None:
        if not isinstance(inputs, dict):
            return None
        prop_entity, prop_is_create, prop_target, _ = self._extract_write_operation_shape(operation, inputs)
        if prop_is_create:
            return None
        cache_key = (operation, prop_entity, prop_target)
        cache = turn.setdefault("_same_module_amb_cache", {}) if isinstance(turn, MutableMapping) else None
        if cache is not None and cache_key in cache:
            return cache[cache_key]
        ctx = self._ctx() if hasattr(self, "_ctx") else getattr(self, "turn_context", None)
        current_request = str(
            (ctx.current_request if ctx is not None else "")
            or getattr(getattr(s, "message", None), "text", "")
            or ""
        )
        earlier_requests = (
            (ctx.earlier_requests if ctx is not None else ())
            or tuple(getattr(self, "_earlier_words", ()))
        )
        ordinal_binding = getattr(ctx, "ordinal_binding", None) if ctx is not None else None
        hit = self._find_ambiguous_same_module_matches(
            prop_entity,
            prop_target,
            current_request=current_request,
            earlier_requests=earlier_requests,
            ordinal_binding=ordinal_binding,
        )
        if hit is not None:
            res = self._ambiguous_target_result(hit[0], prop_entity, hit[1], kind="write")
        else:
            res = self._multi_read_unmentioned_target_guard(
                s,
                prop_entity=prop_entity,
                prop_target=prop_target,
                current_request=current_request,
                earlier_requests=earlier_requests,
                ordinal_binding=ordinal_binding,
                ctx=ctx,
            )
        if cache is not None:
            cache[cache_key] = res
        return res

    def _goal_entity_labels(self, s) -> dict[str, str]:
        labels_map: dict[str, str] = {}
        gp = getattr(self, "goal_port", None)
        if gp is None:
            return labels_map
        g_ents = getattr(getattr(gp, "data", None), "_entities", None) or {}
        for k, ent_obj in g_ents.items():
            lbl = str(getattr(ent_obj, "label", "") or "").strip()
            if k and lbl:
                labels_map[str(k)] = lbl
        if labels_map:
            return labels_map
        try:
            op = getattr(s, "operation", None)
            idx = getattr(gp, "outline_index", gp.index)(context=op) if op is not None else gp.index()
            for ent_obj in getattr(idx, "entities", ()) or ():
                k = str(getattr(ent_obj, "key", "") or "").strip()
                lbl = str(getattr(ent_obj, "label", "") or "").strip()
                if k and lbl:
                    labels_map[k] = lbl
        except Exception:
            pass
        return labels_map

    def _check_hub_write_ambiguity(
        self,
        s,
        operation: str,
        inputs: dict,
        *,
        turn: dict | None = None,
    ) -> LoopToolResult | None:
        if not isinstance(inputs, dict):
            return None
        obs = getattr(s, "obs", None)
        if obs is not None:
            if not is_yudao_hub_route(obs):
                return None
            obs_or_route: object = obs
        else:
            start_route = str((turn or {}).get("start_route") or "").strip()
            from .page_module_context import route_module

            if route_module(start_route) != "hub":
                return None
            obs_or_route = start_route

        from .page_module_context import check_hub_cross_module_write_ambiguity

        ctx = self._ctx() if hasattr(self, "_ctx") else getattr(self, "turn_context", None)
        prop_entity, prop_is_create, prop_target, prop_keys = self._extract_write_operation_shape(operation, inputs)

        def _sibling_has_exact_record(sib_ent: str, target_nm: str) -> bool:
            data = getattr(self.goal_port, "data", None)
            if data is None or not hasattr(data, "find"):
                return False
            found = data.find(sib_ent, target_nm, limit=6)
            cf = target_nm.strip().casefold()
            return any(
                str(getattr(r, "name", "") or "").strip().casefold() == cf
                or str(getattr(r, "display", "") or "").strip().casefold() == cf
                for r in (found or ())
            )

        if not prop_entity:
            return None
        cur_req = (ctx.current_request if ctx is not None else "") or s.message.text
        earl_reqs = (ctx.earlier_requests if ctx is not None else ()) or tuple(self._earlier_words)
        if not prop_is_create and prop_target.strip().isdigit():
            num_id = prop_target.strip()
            combined_req = "\n".join((*earl_reqs, cur_req))
            if not re.search(rf"(?<!\d){re.escape(num_id)}(?!\d)", combined_req):
                resolved_nm = ""
                table_ctx = getattr(ctx, "turn_tables", None) if ctx is not None else None
                if table_ctx is not None:
                    store = table_ctx[0]
                    tmeta = getattr(store, "tables", None) or {}
                    trows = getattr(store, "table_rows", None) or {}
                    for tname, info in tmeta.items():
                        tpath = str(info.get("path") or "").removeprefix("/admin-api/").strip("/")
                        if not tpath.startswith(prop_entity + "/"):
                            continue
                        for row in trows.get(tname) or ():
                            if isinstance(row, dict) and str(row.get("id") or "").strip() == num_id:
                                resolved_nm = str(row.get("name") or row.get("title") or row.get("nickname") or "").strip()
                                if resolved_nm:
                                    break
                        if resolved_nm:
                            break
                if not resolved_nm:
                    resolved_nm = str(
                        ((self._session_read_targets_store().get(self._session_idempotency_key(s)) or {}).get(prop_entity) or {}).get(num_id)
                        or ""
                    ).strip()
                if resolved_nm:
                    prop_target = resolved_nm
        amb = check_hub_cross_module_write_ambiguity(
            entity=prop_entity,
            is_create=prop_is_create,
            target_name=prop_target,
            supplied_keys=prop_keys,
            obs_or_route=obs_or_route,
            current_request=cur_req,
            earlier_requests=earl_reqs,
            turn_targets=getattr(self.knowledge, "turn_targets", None),
            sibling_record_checker=_sibling_has_exact_record,
            labels=self._goal_entity_labels(s),
        )
        if amb is None:
            return None
        amb_msg, amb_choices = amb
        if not amb_choices:
            err_code = "unresolved_module_ambiguity" if "无法确认目标模块" in amb_msg else "wrong_module_for_cue"
            return LoopToolResult(
                amb_msg,
                kind="write",
                state="refused",
                dispatch="not_dispatched",
                error_code=err_code,
            )
        opts = tuple(
            {
                "id": f"mod_{idx}",
                "label": ch[:80],
                "prompt": f"选择 {ch}",
            }
            for idx, ch in enumerate(amb_choices[:4], start=1)
        )
        return LoopToolResult(
            amb_msg + "\n可选模块：" + "；".join(amb_choices),
            kind="write",
            state="needs_input",
            dispatch="not_dispatched",
            error_code="cross_module_ambiguous",
            input_options=opts,
        )

    def _propose(self, s, writes, operation: str, inputs: dict, turn: dict) -> LoopToolResult:
        ctx = self._ctx() if hasattr(self, "_ctx") else getattr(self, "turn_context", None)
        table_ctx = getattr(ctx, "turn_tables", None) if ctx is not None else None
        if table_ctx is not None and not turn.get("_seeded_precomputed_dates"):
            turn["_seeded_precomputed_dates"] = True
            for val in getattr(table_ctx[0], "precomputed_date_values", ()) or ():
                note_receipt(turn, "", val)
        intent = ctx.write_intent if ctx is not None else None
        if (isinstance(intent, WriteIntent) and intent.mode == "draft") or _draft_only_request(s.message.text):
            _emit_yudao_check_fired(self, s, "draft_only")
            return LoopToolResult(
                "用户本轮只要求预填表单。未提出写入提案，也未执行写入；请改用页面表单步骤，停在提交前。",
                kind="write", state="refused", dispatch="not_dispatched", error_code="draft_only")
        dangerous_op = (
            operation == "promotion_seckill_activity_close"
            or (operation == "erp_document_status" and isinstance(inputs, dict) and inputs.get("action") == "反审批")
        )
        if dangerous_op and (not self._earlier_words or not _confirm_words(s.message.text)):
            action_label = ("关闭秒杀活动（不可逆）" if operation == "promotion_seckill_activity_close"
                            else "反审批单据（回退库存或核销状态）")
            s.ledger.append("skill_operation_refused", step=s.step + 1, tool=operation,
                            error_code="dangerous_unconfirmed", detail=action_label, side_effect_possible=False)
            _emit_yudao_check_fired(self, s, "dangerous_unconfirmed")
            return LoopToolResult(
                f"「{action_label}」属于不可逆或逆向状态变更。请先在对话里向用户说明该动作对目标记录及关联库存/活动的具体影响，"
                "并用 finish(status='need_input', answer=..., options=[{'id': 'confirm', 'label': '确认执行', 'prompt': '确认执行该不可逆操作'}, "
                "{'id': 'cancel', 'label': '取消操作', 'prompt': '暂不执行，取消'}]) 请用户明确确认；用户确认后下一轮再提出写入提案。",
                kind="write", state="needs_input", dispatch="not_dispatched", error_code="dangerous_unconfirmed",
            )
        orig_inputs = inputs
        dup_create = self._check_duplicate_verified_create(s, operation, inputs, turn=turn)
        if dup_create is not None:
            return dup_create
        amb_result = self._check_hub_write_ambiguity(s, operation, inputs, turn=turn)
        if amb_result is not None:
            return amb_result
        same_amb = self._check_same_module_target_ambiguity(s, operation, inputs, turn=turn)
        if same_amb is not None:
            return same_amb
        prefill_port = getattr(getattr(self, "profile", None), "mutation_prefill", None)
        if prefill_port is not None and hasattr(prefill_port, "last_handoff_facts"):
            prefill_port.last_handoff_facts = None
        if prefill_port is not None and hasattr(prefill_port, "last_field_outcomes"):
            prefill_port.last_field_outcomes = None
        spec_decorator = None
        binding = getattr(ctx, "ordinal_binding", None) if ctx is not None else None
        if binding is not None and getattr(binding, "status", "") == "missing_list":
            owned = writes.owner_for_operation(operation)
            definition = owned[1] if owned is not None else None
            ref_inputs = set(getattr(definition, "reference_inputs", ()) or ()) if definition is not None else set()
            is_non_create = (operation != "create_record" and not str(operation).endswith("_create"))
            if isinstance(inputs, dict) and (
                any(k in inputs for k in _ORDINAL_TARGET_KEYS)
                or bool(ref_inputs & set(inputs))
                or is_non_create
            ):
                s.ledger.append(
                    "list_ordinal_missing_write_blocked",
                    operation=operation,
                    phrase=binding.reference.raw_phrase,
                )
                return LoopToolResult(
                    _ORDINAL_MISSING_BLOCK_MSG,
                    kind="write",
                    state="needs_input",
                    dispatch="not_dispatched",
                    error_code="list_ordinal_missing",
                )
        if binding is not None and getattr(binding, "status", "") == "bound" and binding.item is not None:
            owned = writes.owner_for_operation(operation)
            definition = owned[1] if owned is not None else None
            inputs = _override_write_inputs_for_ordinal(inputs, definition, binding, s, turn)
            spec_decorator = _ordinal_spec_decorator(binding, s, operation)
        compiled_fallback_key: tuple[str, str] | None = None
        if operation in ("create_record", "update_record"):
            from ..writes.convention_writes import get_compiled_writes_mode

            if get_compiled_writes_mode() == "clean_flat":
                prop_entity, _, _, _ = self._extract_write_operation_shape(operation, inputs if isinstance(inputs, dict) else {})
                compiled_fallback_key = (operation, prop_entity or "__unknown__")
                fails = turn.setdefault("_compiled_write_failures", {})
                if fails.get(compiled_fallback_key, 0) >= 2:
                    return LoopToolResult(
                        f"该实体的编译写（{operation}）本轮已连续 2 次预检未通过，已暂停继续重试 compiled write（未触发熔断）。"
                        "若缺少用户业务字段或枚举值请立即调用 finish(status='need_input', ...) 询问；"
                        "若因结构/复合字段/字典映射受阻，请立即调用 goto 打开目标业务页面并改用原生表单 fill_fields + then_highlight 交接。",
                        kind="write",
                        state="refused",
                        dispatch="not_dispatched",
                        error_code="compiled_write_fallback_to_form",
                    )
        result = super()._propose(s, writes, operation, inputs, turn, spec_decorator=spec_decorator)
        self._record_verified_create(s, operation, orig_inputs, result, turn=turn)
        if (
            compiled_fallback_key is not None
            and result.write_outcome is not None
            and not result.write_outcome.asked
            and result.write_outcome.state in ("reference", "refused")
            and not getattr(s, "terminal_reason", "")
        ):
            fails = turn.setdefault("_compiled_write_failures", {})
            fails[compiled_fallback_key] = fails.get(compiled_fallback_key, 0) + 1
            if fails[compiled_fallback_key] >= 2:
                result = replace(
                    result,
                    feedback=(
                        result.feedback
                        + "\n提示：该实体编译写已连续 2 次预检未通过。如缺用户业务值请调用 finish(status='need_input', ...)；"
                        "如因结构/枚举/复合条件受阻，请立即 goto 打开目标业务页面改用原生表单 fill_fields + then_highlight 交接，不要继续重试编译写。"
                    ),
                )
        field_outcomes = getattr(prefill_port, "last_field_outcomes", None)
        if isinstance(field_outcomes, dict):
            target_outcomes = turn.setdefault("form_field_outcomes", {})
            for dict_key in ("applied_fields", "rejected_fields"):
                val = field_outcomes.get(dict_key)
                if isinstance(val, dict) and val:
                    target_outcomes.setdefault(dict_key, {}).update(val)
            prev_val = field_outcomes.get("previous_fields")
            if isinstance(prev_val, dict) and prev_val:
                prev_bucket = target_outcomes.setdefault("previous_fields", {})
                for k, v in prev_val.items():
                    prev_bucket.setdefault(k, v)
            restr_val = field_outcomes.get("restricted_fields")
            if restr_val:
                existing = list(target_outcomes.get("restricted_fields") or ())
                for item in restr_val:
                    if item not in existing:
                        existing.append(item)
                target_outcomes["restricted_fields"] = tuple(existing)
        handoff_facts = getattr(prefill_port, "last_handoff_facts", None) or (
            getattr(ctx, "handoff_facts", None) if ctx is not None else None
        )
        if handoff_facts is not None:
            turn["handoff_facts"] = handoff_facts
            setattr(s, "handoff_facts", handoff_facts)
            setattr(s, "handoff_payload", handoff_facts)
        if result.state == "needs_input" and "options" not in result.feedback:
            result = replace(
                result,
                feedback=result.feedback + "\n多个候选需要用户选择时，请在 finish(status='need_input', answer=..., options=[...]) 中提供 2 到 4 个候选 {id, label, prompt}。",
            )
        return result

    def __init__(self, *, knowledge, actor_name="", today="", time_zone="Asia/Shanghai", conventions=(),
                 draft_steps=None, mutation_prefill=None, native_submit=None, page_reads=None,
                 enable_domain_packs: bool = True, **kwargs):
        self._date_override, self._time_zone = today, time_zone
        self.conventions = tuple(conventions or ())
        kwargs.setdefault("model_steps", MODEL_STEPS)
        kwargs.setdefault("verify", False)
        application, goal_port = kwargs["application"], kwargs["goal_port"]
        self.knowledge = knowledge
        self.turn_context = SlimTurnContext()
        knowledge.handoffs = SessionHandoffPolicy.extending(application.ports.routes.session_handoff_query_keys)
        self.procedures = owner = YudaoLoopProcedures(
            knowledge, goal_port, application.descriptor.origin,
            turn_context=self.turn_context,
            conventions=self.conventions,
            publish_step=lambda facts, tid="": self._publish_step(facts, tid),
            check_fired=self._emit_check_fired,
            check_opening_drops=lambda proc_s, pturn, el, req="": self.detect_opening_field_drops(
                proc_s, pturn, el, request_text=req
            ),
            check_edit_ambiguity=lambda proc_s, pturn, el, req="": self._check_edit_form_target_ambiguity(
                proc_s, pturn, el, request_text=req
            ),
        )
        owner.page_reads = page_reads
        review = getattr(goal_port, "review", None)
        schemas = _table_tool_schemas(review, include_domain_switch=bool(enable_domain_packs))
        procedures = tuple(LoopProcedure(json.dumps(schema, ensure_ascii=False),
            (_ConcurrentReadProcedure if schema["function"]["name"] in _CONCURRENT_READ_TOOLS else _Procedure)(
                owner, schema["function"]["name"]),
            "read" if schema["function"]["name"] in {"call_api", "find_record", "entity_rules", "switch_domain"} | _TABLE_TOOLS else
            "metadata" if schema["function"]["name"] in {"search_menu", "search_api"} else "page",
            "yudao.read", frozenset({"handoffs"}) if schema["function"]["name"] == "highlight" else frozenset(),
            lambda arguments, observation, name=schema["function"]["name"]:
                _requirements(name, arguments, observation, getattr(goal_port, "review", None)))
                for schema in schemas if schema["function"]["name"] != "finish")
        has_compiled_rules = "source" in getattr(goal_port, "capabilities", lambda: frozenset())()
        profile = ModelLoopProfile(
            system_text(user=actor_name or "当前用户", date=_today(today, time_zone), tz=time_zone,
                        conventions=(),
                        runtime_source=bool(getattr(getattr(kwargs.get("config"), "source", None),
                                                    "runtime_source", False)),
                        compiled_rules=has_compiled_rules)
                + page_scope_notice(review), procedures,
            lambda observation, marked: page_text(observation, handoffs=knowledge.handoffs, marked=marked,
                                                  list_path=_own_list_path(goal_port, observation)),
            owner.prepare, lambda observation, answer: tuple(
                _tabs_not_shown(observation, answer, request=self.turn_context.current_request)),
            owner.verification_messages, draft_steps, mutation_prefill,
            is_hub_route=is_yudao_hub_route,
            deferred_dom_tools=YUDAO_DEFERRED_DOM_TOOLS,
            suppress_system_operation_catalog=True,
            resolve_unknown_skill=owner.resolve_unknown_skill,
            untraced_numbers=untraced_answer_numbers)
        super().__init__(profile=profile, **kwargs)
        ops_port = getattr(getattr(application, "ports", None), "operations", None)
        ops_available = bool(ops_port is not None and getattr(getattr(ops_port, "tools", None), "definitions", ()))
        owner.writes_enabled = bool(ops_available and native_submit is not None)
        owner.enable_domain_packs = bool(enable_domain_packs)
        if native_submit is not None:
            self.native_submit = native_submit
            if hasattr(self.channel, "read_only_mode"):
                self.channel.read_only_mode = False
            cap = resolve_write_route_capability(kwargs.get("goal_port"))
            updated_instructions = apply_write_route_capability(
                self.profile.instructions,
                cap,
                native_submit=True,
                direct_skill_operations=bool(self.direct_skill_operations),
                ops_available=ops_available,
            )
            self.profile = replace(self.profile, instructions=updated_instructions + PAGE_DELIVERY_RULES)
        else:
            self.profile = replace(self.profile, instructions=self.profile.instructions + PAGE_DELIVERY_RULES)


SlimTurnExecutor = YudaoTurnExecutor
TableReadTurnExecutor = YudaoTurnExecutor


_RECEIPT_PAREN = re.compile(
    r"[（(][^（）()\n]{0,32}?(?:ev_[0-9a-f]{12}_\d+|(?:本轮)?行表\s*`?t\d{1,2}(?:_sib\d*)?`?)[^（）()\n]{0,120}?[）)]"
)
_RECEIPT_INLINE = re.compile(
    r"(?:[，,；;、]\s*)?(?:依据|来源|引用|参考|见)?(?:本轮)?(?:读取|工具|页面状态)?回执"
    r"(?:号|编号)?[:：=\s]*`?ev_[0-9a-f]{12}_\d+`?(?:[、,，/\s]+`?ev_[0-9a-f]{12}_\d+`?)*"
)
_BARE_RECEIPT = re.compile(r"`?ev_[0-9a-f]{12}_\d+`?")
_RECEIPT_STUB = re.compile(r"[（(]\s*(?:依据|来源|引用|参考|见)?(?:本轮)?(?:读取|工具)?回执[，,、\s]*(?:详见)?(?:本轮读取数据)?\s*[）)]")
_EMPTY_PARENS = re.compile(r"[（(]\s*[）)]")
_TABLE_TOKEN = re.compile(r"(?:(?:本轮)?行表|数据表|临时表|表)\s*`?t\d{1,2}(?:_sib\d*)?`?|`t\d{1,2}(?:_sib\d*)?`")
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


def _clean_user_answer(answer: str, handoffs) -> str:
    if not answer:
        return answer
    cleaned = redacted(answer, handoffs)
    cleaned = _RECEIPT_PAREN.sub("", cleaned)
    cleaned = _RECEIPT_INLINE.sub("", cleaned)
    cleaned = _BARE_RECEIPT.sub("", cleaned)
    cleaned = _TABLE_TOKEN.sub("本轮读取数据", cleaned)
    cleaned = _RECEIPT_STUB.sub("", cleaned)
    cleaned = _EMPTY_PARENS.sub("", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([，。；：！？])", r"\1", cleaned)
    return cleaned.strip()


__all__ = [
    "ActorKnowledge",
    "SlimTurnContext",
    "SlimTurnExecutor",
    "TableReadTurnExecutor",
    "YUDAO_CHECK_SPECS",
    "YudaoLoopProcedures",
    "YudaoTurnExecutor",
    "conventions_text",
    "history_messages",
    "page_text",
    "skills_text",
    "system_text",
]
