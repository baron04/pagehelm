"""Yudao convention write port for flat 1:1 symmetric updates and two-state toggles.

Specs are compiled lazily from the deployment's published OpenAPI schema and optional
bound release source tree (`YudaoSource`), never hardcoded to benchmark prompts or IDs:

- ``update_record`` covers ``PUT /admin-api/<entity>/update`` endpoints whose 200 response
  is ``CommonResultBoolean``, that pair with ``GET /admin-api/<entity>/get``, carry ``id``
  on both, require no secret fields, contain only flat scalar or primitive-ID-array fields
  all present at top-level of ``RespVO``, and have zero untraceable or cross-Service
  cascades in ``YudaoSource``.
- ``toggle_record_status`` covers reversible two-state ``PUT /admin-api/<entity>/update-status``
  switches verified to use ``CommonStatusEnum`` (开启/关闭) or ``ProductSpuStatusEnum``
  (上架/下架, refusing -1 回收站).
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import MutableMapping
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import re
from threading import RLock
from zoneinfo import ZoneInfo

from web_operation_agent.business.compiled_writes import (
    CompiledAggregateUpdateSpec,
    CompiledCreateSpec,
    CompiledFieldDefault,
    CompiledRelationSpec,
    compiled_write_tool_definitions,
    is_rejected_ui_sentinel,
)
from web_operation_agent.business.convention_writes import (
    CompanionWriteSpec,
    ConventionFieldSpec,
    ConventionUpdateSpec,
    TwoStateStatusSpec,
    ValidationRuleSpec,
    WRITE_PORT_OPTIONAL,
    WriteRouteCapability,
    _boolean_field_stems,
    _infer_boolean_intent,
    _values_equal,
)

YUDAO_WRITE_ROUTE_CAPABILITY = WriteRouteCapability(
    compiled_api_writes=True,
    inline_row_status_submit=True,
    page_form_mode="prefill_handoff",
)
YUDAO_SKILLS_PLUS_LIGHT_WRITE_ROUTE_CAPABILITY = WriteRouteCapability(
    compiled_api_writes=True,
    compiled_create_update_writes=False,
    inline_row_status_submit=True,
    page_form_mode="prefill_handoff",
)
YUDAO_SKILLS_ONLY_WRITE_ROUTE_CAPABILITY = WriteRouteCapability(
    compiled_api_writes=False,
    inline_row_status_submit=True,
    page_form_mode="prefill_handoff",
)
COMPILED_WRITES_MODES = frozenset({"full", "clean_flat", "skills_plus_light", "skills_only"})
_CLEAN_FLAT_EXCLUDED_PREFIXES = ("ai/", "im/", "mp/", "infra/", "pay/", "statistics/", "iot/")
_ORPHAN_SUBROW_RE = re.compile(r"-(?:line|lines|detail|details)|-plan-(?:machinery|subject)$")
_UNBOUND_FK_FIELD_RE = re.compile(r"(?:Id|Ids)$")
_ORTHO_FOLD_TABLE = str.maketrans({"劵": "券", "帐": "账"})
_ELIDE_ZHI_RE = re.compile(r"之([前后内中外])")


def _fold_dict_label(text: object) -> str:
    return str(text or "").strip().translate(_ORTHO_FOLD_TABLE)


def get_compiled_writes_mode() -> str:
    """Resolve `WOA_COMPILED_WRITES_MODE` (`clean_flat` default | `full` | `skills_plus_light` | `skills_only`)."""
    raw = str(os.environ.get("WOA_COMPILED_WRITES_MODE") or "").strip().lower()
    if not raw:
        return "clean_flat"
    if raw not in COMPILED_WRITES_MODES:
        raise ValueError(
            f"WOA_COMPILED_WRITES_MODE must be one of {', '.join(sorted(COMPILED_WRITES_MODES))}"
        )
    return raw


def get_yudao_write_route_capability() -> WriteRouteCapability:
    mode = get_compiled_writes_mode()
    if mode == "skills_only":
        return YUDAO_SKILLS_ONLY_WRITE_ROUTE_CAPABILITY
    if mode == "skills_plus_light":
        return YUDAO_SKILLS_PLUS_LIGHT_WRITE_ROUTE_CAPABILITY
    return YUDAO_WRITE_ROUTE_CAPABILITY
from web_operation_agent.business.errors import (
    BusinessMutationIndeterminate,
    BusinessToolIdentityError,
    BusinessToolPermissionError,
    BusinessToolReferenceError,
    BusinessToolRequestError,
    BusinessToolUnavailableError,
)
from web_operation_agent.business.write_pipeline import DEFAULT_SECRET_FIELD_PATTERN
from web_operation_agent.execution.submit_contract import scalar_text
from web_operation_agent.execution.value_source import cn_number, note_candidates

from ..reads.bound_data_reads import current_turn_read_scope
from ..reads.client import YudaoReadRefused
from ..rules.compiled_write_source import compile_yudao_write_catalog
from .write_definitions import RECORD_CONTRACTS
from .write_inputs import _PROVINCE_ALIASES, _normalize_area_label
from .write_status_ops import ERP_DOCUMENT_ENTITIES

ENABLE_CAT5_MASTER_DETAIL_CREATES: bool = True

_CACHE_LOCK = RLock()
_COMPILE_SINGLEFLIGHT_LOCK = RLock()
_COMPILED_SPECS_CACHE: OrderedDict[tuple[int, int, int, str, bool, str], dict] = OrderedDict()
_DOCS_OBJECT_CACHE: OrderedDict[tuple[int, bool, str], tuple[object, bool, dict]] = OrderedDict()
_WRITE_DIR_CACHE: OrderedDict[tuple[int, bool, bool, str], tuple[object, list[dict]]] = OrderedDict()

_SECRET = DEFAULT_SECRET_FIELD_PATTERN
_NAME_CANDIDATES = (
    "name", "title", "no", "employeeName", "postName", "companyName", "nickname",
    "username", "voucherNumber", "digest", "subject",
    "code", "jobNumber", "signature", "label",
    "itemName", "spuName", "userNickname", "content",
)
_QUERY_CANDIDATES = (
    "name", "title", "no", "search", "employeeName", "postName", "companyName", "nickname",
    "username", "voucherNumber", "digest", "subject",
    "code", "jobNumber",
)
_ORDINAL_STAGE_RE = re.compile(r"^(?:第\s*)?([0-9]+|[零〇一二两三四五六七八九十百千万]+)\s*[期批轮次]$")
_PARENTHESIZED_ID_RE = re.compile(r"^(.+?)\s*[（(](?:(?:[A-Za-z][A-Za-z0-9_]*Id|ID|编号)\s*[=：:]\s*|#)?(\d+)[）)]\s*$", re.I)


def _parse_period_int(token: str) -> int | None:
    raw = str(token or "").strip()
    m = _ORDINAL_STAGE_RE.fullmatch(raw)
    if not m:
        return None
    inner = m.group(1)
    if inner.isdigit():
        val = int(inner)
        return val if val > 0 else None
    val = cn_number(inner)
    return val if isinstance(val, int) and val > 0 else None


def _active_turn_and_knowledge():
    scope = current_turn_read_scope()
    if not isinstance(scope, dict):
        return None, None
    turn_ctx = scope.get("turn_context")
    policy_turn = getattr(turn_ctx, "executor_turn", None) if turn_ctx is not None else None
    knowledge = scope.get("knowledge")
    return policy_turn if isinstance(policy_turn, MutableMapping) else None, knowledge


def _verified_turn_id(ref_entity: str, target_id: int) -> bool:
    """True only when ``target_id`` was actually read in this turn under ``ref_entity``."""
    policy_turn, knowledge = _active_turn_and_knowledge()
    s_id = str(target_id)
    target_slug = ref_entity.strip("/")
    if policy_turn is not None:
        ledger = policy_turn.get("source_ledger")
        if ledger is None:
            ledger = policy_turn.get("sources")
        if ledger is not None and hasattr(ledger, "candidates"):
            for cand in getattr(ledger, "candidates", ()) or ():
                binding = str(getattr(cand, "binding", "") or "").strip("/")
                val = str(getattr(cand, "value", "") or "").strip()
                if val == s_id and binding == target_slug:
                    return True
    if knowledge is not None:
        turn_targets = getattr(knowledge, "turn_targets", None) or {}
        target_prefix = f"/admin-api/{target_slug}"
        if s_id in (turn_targets.get(target_prefix) or ()):
            return True
    return False


_PREREQUISITE_CREATE_GUARDS: tuple[tuple[str, re.Pattern[str], re.Pattern[str], str], ...] = (
    (
        "crm/receivable-plan",
        re.compile(r"回款"),
        re.compile(r"回款计划|分期计划|收款计划|receivable[-_ ]?plan", re.I),
        "用户请求的是实际回款业务，未明确要求新建回款计划；遇前置回款计划缺失或当前账号无权限时，请直接向用户如实说明原因或使用 need_input 追问，严禁擅自补建回款计划。",
    ),
    (
        "crm/contract",
        re.compile(r"回款"),
        re.compile(r"新建.{0,8}合同|创建.{0,8}合同|新增.{0,8}合同|补录.{0,8}合同|crm/contract", re.I),
        "用户请求涉及回款，未明确要求新建合同；遇前置合同缺失或无权限时，请直接向用户说明或追问，严禁擅自新建合同。",
    ),
    (
        "mes/dv/check-plan",
        re.compile(r"点检单|点检记录|保养单"),
        re.compile(r"点检计划|保养计划|方案|check[-_ ]?plan", re.I),
        "用户请求的是点检单或点检记录，未明确要求新建点检计划/方案；遇前置计划缺失时请直接说明或追问，严禁擅自新建计划。",
    ),
    (
        "mes/wm/stocktaking-plan",
        re.compile(r"盘点单|盘点结果"),
        re.compile(r"盘点方案|盘点计划|stocktaking[-_ ]?plan", re.I),
        "用户请求的是盘点单或盘点结果，未明确要求新建盘点方案；遇前置方案缺失时请直接说明或追问，严禁擅自新建方案。",
    ),
    (
        "hrm/salary/change-template",
        re.compile(r"调薪|定薪|员工薪资"),
        re.compile(r"模板|change[-_ ]?template", re.I),
        "用户请求的是员工定薪或调薪，未明确要求新建调薪模板；请改用 update_record(entity='hrm/salary/employee-info', ...) 或向用户确认。",
    ),
    (
        "hrm/insurance/scheme",
        re.compile(r"员工社保|参保信息"),
        re.compile(r"社保方案|参保方案|scheme", re.I),
        "用户请求的是员工社保或参保办理，未明确要求新建社保方案；遇参保方案缺失时请直接说明或追问，严禁擅自新建方案。",
    ),
)


def check_unrequested_prerequisite_create(entity: str, texts: tuple[str, ...]) -> None:
    """Block creating an upstream prerequisite entity when user texts only ask for a downstream record."""
    clean = str(entity or "").strip().strip("/")
    joined = "\n".join(str(t or "") for t in (texts or ()))
    for guard_ent, downstream_re, explicit_re, message in _PREREQUISITE_CREATE_GUARDS:
        if clean == guard_ent and downstream_re.search(joined) and not explicit_re.search(joined):
            raise BusinessToolRequestError(message)


def _record_ref_candidates(ref_entity: str, rows: list[dict], *, name_keys: tuple[str, ...]) -> None:
    policy_turn, _knowledge = _active_turn_and_knowledge()
    if policy_turn is None or not rows:
        return
    items: list[tuple[str, object]] = []
    for row in rows[:12]:
        rid = row.get("id")
        if rid is not None:
            items.append((ref_entity, str(rid)))
        for nk in name_keys:
            val = row.get(nk)
            if isinstance(val, str) and val.strip():
                items.append((ref_entity, val.strip()))
        period = row.get("period")
        if isinstance(period, int) and period > 0:
            items.append((ref_entity, str(period)))
            items.append((ref_entity, f"第{period}期"))
    if items:
        note_candidates(policy_turn, items)


_CRM_PERMISSION_DENIED_CODE = 1020007001

_CRM_BIZ_TYPES = {
    "crm/clue": 1,
    "crm/customer": 2,
    "crm/contact": 3,
    "crm/business": 4,
    "crm/contract": 5,
    "crm/product": 6,
    "crm/receivable": 7,
    "crm/receivable-plan": 8,
}
_DEDICATED_CREATES = {
    contract.entity: f"{contract.prefix}_create"
    for contract in RECORD_CONTRACTS
    if "create" in contract.operations
}
_DEDICATED_CREATES.update({
    "crm/receivable-plan": "crm_receivable_plan_create",
    "oa/announcement": "oa_announcement_create",
    "crm/follow-up-record": "crm_follow_up_create",
    "oa/supply-apply": "oa_supply_apply_create",
    "oa/schedule": "oa_schedule_create",
    "fms/config/digest": "fms_digest_create",
    "fms/config/subject": "fms_subject_create",
    "fms/voucher": "fms_voucher_create",
    "erp/purchase-order": "erp_purchase_order_create",
    "erp/sale-order": "erp_sale_order_create",
    "erp/purchase-in": "erp_purchase_in_create",
})
_DEDICATED_UPDATES = {
    contract.entity: f"{contract.prefix}_update"
    for contract in RECORD_CONTRACTS
    if "update" in contract.operations
}
_DEDICATED_UPDATES.update({
    "oa/schedule": "oa_schedule_update",
    "fms/config/digest": "fms_digest_update",
    "fms/config/subject": "fms_subject_update",
})
_CLEAN_FLAT_DOMAIN_DEDICATED_UPDATES = {
    "member/user": "member_user_update",
    "oa/schedule": "oa_schedule_update",
    "fms/config/digest": "fms_digest_update",
    "fms/config/subject": "fms_subject_update",
    "system/user": "system_user_update",
    "product/spu": "product_spu_update",
}
_SELF_USER_ALIASES = frozenset({"我自己", "本人", "当前用户", "当前登录用户", "当前账号", "我本人"})
_SAFE_BOUND_ID_ARRAY_ENTITIES = frozenset({"system/user", "system/dept", "hrm/employee"})
_DEDICATED_STATUSES = {
    "promotion/coupon-template": "promotion_coupon_template_status",
    "promotion/seckill-activity": "promotion_seckill_activity_close",
    **{
        ent: "erp_document_status"
        for ent in (
            "erp/purchase-order",
            "erp/purchase-in",
            "erp/purchase-return",
            "erp/sale-order",
            "erp/sale-out",
            "erp/sale-return",
            "erp/stock-in",
            "erp/stock-out",
            "erp/stock-move",
            "erp/stock-check",
            "erp/finance-payment",
            "erp/finance-receipt",
        )
    },
}
_CANDIDATE_SUFFIX = re.compile(r"^(.+?)\s*[（(](?:[A-Za-z][A-Za-z0-9_]*Id\s*[=：:]|ID\s*[=：:]|id\s*[=：:]|编号\s*[=：:]?|#)\s*([A-Za-z0-9_-]+)\s*[）)]$")
_API_IMPORT_RE = re.compile(r"import\s+(?:\*\s+as\s+(\w+)|\{([^}]*)\})\s+from\s+['\"]@/api/([^'\"]+)['\"]")
_PUT_URL_ARROW_RE = re.compile(
    r"\b(\w+)\s*[:=]\s*(?:async\s*)?\([^)]*\)\s*(?::[^=>{]+)?=>\s*\{?\s*"
    r"(?:return\s+)?(?:await\s+)?request\.put(?:<[^>]+>)?\(\{\s*url:\s*[`'\"]([^`'\"?$]+)"
)
_PUT_URL_FN_RE = re.compile(
    r"(?:export\s+)?(?:async\s+)?function\s+(\w+)\s*\([^)]*\)\s*(?::[^{]+)?\{\s*"
    r"(?:return\s+)?(?:await\s+)?request\.put(?:<[^>]+>)?\(\{\s*url:\s*[`'\"]([^`'\"?$]+)"
)
_FORM_ITEM_RE = re.compile(r"<el-form-item\b([^>]*)>(.*?)</el-form-item>", re.S)
_DICT_CALL_RE = re.compile(r"get(?:Int|Str|Bool)?DictOptions\(\s*DICT_TYPE\.([A-Z][A-Z0-9_]*)\s*\)")
_VMODEL_FIELD_RE = re.compile(r"""\bv-model(?:[:.][A-Za-z0-9_]+)?\s*=\s*["'](?:[^"']*\.)?([A-Za-z][A-Za-z0-9_]*)["']""")
_FEN_ASSIGN_RE = re.compile(
    r"(?:(\w+)\s*:\s*(?:convertToInteger|yuanToFen)\(\s*(?:formData(?:\.value)?|data)\.(\w+)"
    r"|(?:formData(?:\.value)?|data|item|row)\.(\w+)\s*=\s*(?:convertToInteger|yuanToFen)\()"
)
_ZHE_ASSIGN_RE = re.compile(r"(\w+)\s*:\s*[^,\n;{}]*formData(?:\.value)?\.(\w+)\s*\*\s*10(?:\.0)?\b")

_UI_META_CACHE: OrderedDict[tuple[str, str], tuple[dict, dict, dict]] = OrderedDict()
_UI_META_LOCK = RLock()


def _clean_desc_label(description: str) -> str:
    if not description:
        return ""
    head = re.split(r"[，,；;（(。!！\n]", description.strip(), maxsplit=1)[0].strip()
    return head[:40] if 0 < len(head) <= 40 else ""


def _compile_ui_metadata(source, ui=None) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]], dict[str, dict[str, tuple[int, str]]]]:
    """Extract (labels, dict_types, unit_scales) per entity from release Vue/TS source."""
    ui_src: Path | None = None
    release_key = ""
    if source is not None and getattr(source, "root", None):
        cand = Path(source.root) / "ui" / "src"
        if (cand / "views").is_dir():
            ui_src = cand
            release_key = str(getattr(source, "release", ""))
    if ui_src is None and ui is not None and getattr(ui, "root", None):
        cand = Path(ui.root) / "src"
        if (cand / "views").is_dir():
            ui_src = cand
            release_key = "ui"
    if ui_src is None:
        return {}, {}, {}
    ui_views = ui_src / "views"
    ui_api = ui_src / "api"
    key = (str(ui_src), release_key)
    with _UI_META_LOCK:
        cached = _UI_META_CACHE.get(key)
        if cached is not None:
            _UI_META_CACHE.move_to_end(key)
            return cached

    dict_map: dict[str, str] = {}
    dict_ts = ui_src / "utils" / "dict.ts"
    if dict_ts.is_file():
        raw_dict = dict_ts.read_text(encoding="utf-8", errors="ignore")
        enum_blocks = re.findall(r"export enum DICT_TYPE\s*\{([^}]+)\}", raw_dict)
        if enum_blocks:
            for const, code in re.findall(r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*['\"]([a-z0-9_]+)['\"]", enum_blocks[0], re.M):
                dict_map[const] = code

    api_puts: dict[str, dict[str, str]] = {}
    if ui_api.is_dir():
        for ts_path in sorted(ui_api.rglob("*.ts")):
            rel = ts_path.relative_to(ui_api).as_posix()
            mod = rel[:-len("/index.ts")] if rel.endswith("/index.ts") else rel[:-len(".ts")]
            text = ts_path.read_text(encoding="utf-8", errors="ignore")
            fn_urls: dict[str, str] = {}
            for pattern in (_PUT_URL_ARROW_RE, _PUT_URL_FN_RE):
                for fn_name, url in pattern.findall(text):
                    cleaned = url.strip().removeprefix("/admin-api").strip("/")
                    if cleaned.endswith("/update"):
                        fn_urls[fn_name] = cleaned[:-len("/update")]
            if fn_urls:
                api_puts[mod] = fn_urls

    labels: dict[str, dict[str, str]] = {}
    dicts: dict[str, dict[str, str]] = {}
    scales: dict[str, dict[str, tuple[int, str]]] = {}

    for vue_path in sorted(ui_views.rglob("*.vue")):
        text = vue_path.read_text(encoding="utf-8", errors="ignore")
        if "update" not in text and "Update" not in text:
            continue
        imports: dict[str, str] = {}
        direct_fns: dict[str, str] = {}
        for alias, named, mod in _API_IMPORT_RE.findall(text):
            if alias:
                imports[alias] = mod
            elif named:
                for token in named.split(","):
                    parts = token.strip().split(" as ")
                    orig = parts[0].strip()
                    local = parts[-1].strip()
                    if orig and local:
                        direct_fns[local] = f"{mod}:{orig}"
                        imports.setdefault(local, mod)

        entities: set[str] = set()
        for obj, fn in re.findall(r"\b(\w+)\.(\w+)\(", text):
            mod = imports.get(obj)
            if mod and mod in api_puts and fn in api_puts[mod]:
                entities.add(api_puts[mod][fn])
        for local, target in direct_fns.items():
            if re.search(r"\b" + re.escape(local) + r"\s*\(", text):
                mod, orig = target.split(":", 1)
                if mod in api_puts and orig in api_puts[mod]:
                    entities.add(api_puts[mod][orig])
        if len(entities) != 1:
            continue
        entity = next(iter(entities))
        ent_labels = labels.setdefault(entity, {})
        ent_dicts = dicts.setdefault(entity, {})
        ent_scales = scales.setdefault(entity, {})

        for head, body in _FORM_ITEM_RE.findall(text):
            m_prop = re.search(r'\bprop="([A-Za-z][A-Za-z0-9_]*)"', head)
            if not m_prop:
                continue
            prop = m_prop.group(1)
            m_label = re.search(r'\blabel="([^"{]+)"', head)
            if m_label:
                lbl = " ".join(m_label.group(1).split()).rstrip(":：").strip()
                if lbl:
                    ent_labels.setdefault(prop, lbl)
            for m_dict in _DICT_CALL_RE.finditer(body):
                dict_const = m_dict.group(1)
                if dict_const not in dict_map:
                    continue
                target_prop = ""
                tag_start = body.rfind("<", 0, m_dict.start())
                tag_end = body.find(">", m_dict.end())
                if tag_start != -1 and tag_end != -1 and "<" not in body[m_dict.end():tag_end]:
                    tag_hits = _VMODEL_FIELD_RE.findall(body[tag_start:tag_end])
                    if tag_hits:
                        target_prop = tag_hits[-1]
                if not target_prop:
                    pre_hits = _VMODEL_FIELD_RE.findall(body[:m_dict.start()])
                    if pre_hits:
                        target_prop = pre_hits[-1]
                ent_dicts.setdefault(target_prop or prop, dict_map[dict_const])

        for p1, p2, p3 in _FEN_ASSIGN_RE.findall(text):
            field_name = p1 or p2 or p3
            if field_name:
                ent_scales[field_name] = (100, "元")
        for p1, p2 in _ZHE_ASSIGN_RE.findall(text):
            if p1 and p1 == p2 and re.search(r"data\." + re.escape(p1) + r"\s*/\s*10", text):
                ent_scales[p1] = (10, "折")

    result = (labels, dicts, scales)
    with _UI_META_LOCK:
        _UI_META_CACHE[key] = result
        while len(_UI_META_CACHE) > 4:
            _UI_META_CACHE.popitem(last=False)
    return result


class YudaoConventionWritePort:
    """Adapter runtime and lazy compiler for 4-category compiled API writes."""

    def __init__(self, client, goal_data):
        self.client = client
        self.goal_data = goal_data
        self._lock = RLock()
        self._creates: dict[str, CompiledCreateSpec] | None = None
        self._excluded_create_reasons: dict[str, str] = {}
        self._updates: dict[str, ConventionUpdateSpec] | None = None
        self._aggregates: dict[str, CompiledAggregateUpdateSpec] | None = None
        self._statuses: dict[str, TwoStateStatusSpec] | None = None
        self._relations: dict[str, tuple[CompiledRelationSpec, ...]] | None = None
        self._immutable_fields: dict[str, frozenset[str]] = {}
        self._nonnull_refusals: dict[str, tuple[tuple[str, str], ...]] = {}
        self._composite_hints: dict[tuple[str, str], dict] = {}

    def _docs(self) -> dict:
        raw = getattr(self.goal_data, "_documents", None)
        docs = raw() if callable(raw) else raw
        return docs if isinstance(docs, dict) else {}

    @staticmethod
    def _deref(schema, schemas: dict) -> dict:
        if not isinstance(schema, dict):
            return {}
        ref = schema.get("$ref")
        return schemas.get(ref.rsplit("/", 1)[-1], {}) if isinstance(ref, str) else schema

    @staticmethod
    def dedicated_tool_for(entity: str, kind: str) -> str | None:
        clean = entity.strip().strip("/")
        if kind == "create":
            return _DEDICATED_CREATES.get(clean)
        if kind == "update":
            if get_compiled_writes_mode() == "clean_flat" and clean in _CLEAN_FLAT_DOMAIN_DEDICATED_UPDATES:
                return _CLEAN_FLAT_DOMAIN_DEDICATED_UPDATES[clean]
            return _DEDICATED_UPDATES.get(clean)
        if kind == "status":
            return _DEDICATED_STATUSES.get(clean)
        return None

    def excluded_create_reason(self, entity: str) -> str:
        with self._lock:
            if self._creates is None:
                self._compile_all()
            return self._excluded_create_reasons.get(entity.strip().strip("/"), "")

    def _compile_all(self) -> None:
        docs = self._docs()
        source = getattr(self.goal_data, "_source", None)
        ui = getattr(self.goal_data, "_ui", None)
        rel = str(getattr(source, "release", "")) if source is not None else ""
        cat5_on = bool(ENABLE_CAT5_MASTER_DETAIL_CREATES)
        mode = get_compiled_writes_mode()
        cache_key = (id(docs), id(source), id(ui), rel, cat5_on, mode)
        with _CACHE_LOCK:
            cached = _COMPILED_SPECS_CACHE.get(cache_key)
            if cached is not None:
                _COMPILED_SPECS_CACHE.move_to_end(cache_key)
        if cached is not None:
            catalog = cached
        else:
            raw_catalog = compile_yudao_write_catalog(
                docs=docs,
                source=source,
                ui=ui,
                dedicated_creates=frozenset(_DEDICATED_CREATES),
                dedicated_updates=frozenset(_DEDICATED_UPDATES),
                dedicated_statuses=frozenset(_DEDICATED_STATUSES),
                ui_metadata_fn=_compile_ui_metadata,
                enable_cat5_master_detail_creates=cat5_on,
            )
            catalog = _prune_catalog_for_mode(raw_catalog, mode)
            _store_cached_catalog(cache_key, docs, source, catalog)

        self._creates = catalog["creates"]
        self._excluded_create_reasons = catalog["excluded_create_reasons"]
        self._updates = catalog["updates"]
        self._aggregates = catalog["aggregates"]
        self._statuses = catalog["statuses"]
        self._relations = catalog["relations"]
        self._immutable_fields = catalog["immutable_fields"]
        self._nonnull_refusals = catalog["nonnull_refusals"]

    @staticmethod
    def capabilities() -> frozenset[str]:
        return WRITE_PORT_OPTIONAL

    def create_specs(self) -> dict[str, CompiledCreateSpec]:
        with self._lock:
            if self._creates is None:
                self._compile_all()
            return self._creates or {}

    def update_specs(self) -> dict[str, ConventionUpdateSpec]:
        with self._lock:
            if self._updates is None:
                self._compile_all()
            return self._updates or {}

    def aggregate_update_specs(self) -> dict[str, CompiledAggregateUpdateSpec]:
        with self._lock:
            if self._aggregates is None:
                self._compile_all()
            return self._aggregates or {}

    def status_specs(self) -> dict[str, TwoStateStatusSpec]:
        with self._lock:
            if self._statuses is None:
                self._compile_all()
            return self._statuses or {}

    def relation_specs(self) -> dict[str, tuple[CompiledRelationSpec, ...]]:
        with self._lock:
            if self._relations is None:
                self._compile_all()
            return self._relations or {}

    def verify_actor(self, context) -> str:
        if context is None:
            raise BusinessToolIdentityError("convention writes require a bound actor")
        context.require_live(application_id="yudao")
        info = self.client.get("system/auth/get-permission-info") or {}
        user = info.get("user") or {}
        if str(user.get("id")) != context.principal.actor_id or self.client.tenant != context.principal.tenant_id:
            raise BusinessToolIdentityError("native client no longer represents the bound actor")
        return str(user["id"])

    def _require_crm_write_if_needed(self, entity: str, record_id) -> None:
        biz_type = _CRM_BIZ_TYPES.get(entity)
        if biz_type is None:
            return
        info = self.client.get("system/auth/get-permission-info") or {}
        roles = info.get("roles")
        if isinstance(roles, list) and "crm_admin" in roles:
            return
        actor_id = str((info.get("user") or {}).get("id") or "")
        grants = self.client.get("crm/permission/list", bizType=biz_type, bizId=record_id)
        if not isinstance(grants, list) or not any(
            isinstance(g, dict) and str(g.get("userId")) == actor_id and str(g.get("level")) in {"1", "3"}
            for g in grants
        ):
            raise BusinessToolPermissionError("当前账号没有该 CRM 记录的修改权限（需负责人或读写团队成员权限）。")

    @staticmethod
    def _spec_id_param(entity: str, spec=None) -> str:
        if entity == "hrm/salary/employee-info":
            return "employeeId"
        if isinstance(spec, TwoStateStatusSpec) and spec.id_param:
            return spec.id_param
        if isinstance(spec, (CompiledAggregateUpdateSpec, CompiledRelationSpec)) and spec.id_field:
            return spec.id_field
        return getattr(spec, "id_field", "id") or "id"

    def _enrich_special_read(self, entity: str, data: dict) -> dict:
        if entity == "hrm/salary/employee-info":
            enriched = dict(data)
            is_adj = enriched.get("id") is not None or enriched.get("regularSalary") not in (None, 0)
            enriched.setdefault("recordType", 2 if is_adj else 1)
            if enriched.get("changeReason") is None:
                enriched["changeReason"] = 8 if is_adj else 0
            return enriched
        if entity == "product/spu" and isinstance(data.get("skus"), list) and data.get("name"):
            enriched = dict(data)
            spu_name = str(data["name"])
            new_skus = []
            changed = False
            for sku in data["skus"]:
                if isinstance(sku, dict) and sku.get("name") in (None, ""):
                    new_skus.append({**sku, "name": spu_name})
                    changed = True
                else:
                    new_skus.append(sku)
            if changed:
                enriched["skus"] = new_skus
                return enriched
        return data

    def read_record(self, entity: str, record_id, *, spec=None, composite_id: dict | None = None) -> dict | None:
        if spec is None and f"/admin-api/{entity}/get" not in (self._docs().get("paths") or {}):
            cand_spec = self.status_specs().get(entity)
            if isinstance(cand_spec, TwoStateStatusSpec) and getattr(cand_spec, "read_list_path", ""):
                spec = cand_spec
        id_field = self._spec_id_param(entity, spec)
        if isinstance(spec, TwoStateStatusSpec) and getattr(spec, "read_list_path", ""):
            try:
                raw_rows = self.client.get(spec.read_list_path)
            except YudaoReadRefused as exc:
                if exc.permission_denied or exc.code == 401:
                    raise BusinessToolPermissionError("当前账号无权读取目标记录列表。") from exc
                if exc.read_failed:
                    raise BusinessToolUnavailableError("目标记录列表接口当前不可用。") from exc
                raise BusinessToolRequestError(f"目标记录列表不可读（code={exc.code}）。") from exc
            rows = raw_rows if isinstance(raw_rows, list) else (raw_rows or {}).get("list") if isinstance(raw_rows, dict) else []
            for row in rows or ():
                if isinstance(row, dict) and str(row.get(id_field)) == str(record_id):
                    return self._enrich_special_read(entity, row)
            return None

        paths = self._docs().get("paths") or {}
        if entity == "product/spu":
            path = "product/spu/get-detail"
        elif isinstance(spec, TwoStateStatusSpec) and getattr(spec, "read_path", ""):
            path = spec.read_path
        elif f"/admin-api/{entity}/get" not in paths and f"/admin-api/{entity}/get-detail" in paths:
            path = f"{entity}/get-detail"
        else:
            path = f"{entity}/get"

        docs = self._docs()
        paths = docs.get("paths") or {}
        get_op = ((paths.get(f"/admin-api/{path}") or {}).get("get") or {})
        extra_req = self._extra_required_query_params(get_op, id_field)
        qparams = dict(composite_id or self._composite_hints.get((entity, str(record_id))) or {})
        qparams[id_field] = record_id
        missing_scope = [p for p in extra_req if p not in qparams]
        if len(missing_scope) == 1:
            scope_param = missing_scope[0]
            for cand_id in self._scope_param_candidate_ids(scope_param, entity=entity, paths=paths):
                try:
                    trial = self.client.get(path, **{**qparams, scope_param: cand_id})
                except YudaoReadRefused:
                    continue
                if isinstance(trial, dict):
                    self._composite_hints[(entity, str(record_id))] = {scope_param: cand_id}
                    return self._enrich_special_read(entity, trial)
            return None
        try:
            data = self.client.get(path, **qparams)
        except YudaoReadRefused as exc:
            if exc.permission_denied or exc.code in (401, _CRM_PERMISSION_DENIED_CODE):
                raise BusinessToolPermissionError("当前账号无权读取目标记录详情。") from exc
            if exc.read_failed:
                raise BusinessToolUnavailableError("目标记录详情接口当前不可用。") from exc
            raise BusinessToolRequestError(f"目标记录详情不可读（code={exc.code}）。") from exc
        if not isinstance(data, dict):
            return None
        comp_hint = {
            p: data[p]
            for p in (*getattr(spec, "composite_id_fields", ()), *extra_req)
            if p != id_field and data.get(p) is not None
        }
        if comp_hint:
            self._composite_hints[(entity, str(record_id))] = comp_hint
        return self._enrich_special_read(entity, data)

    @staticmethod
    def _extra_required_query_params(get_op: dict, id_field: str) -> list[str]:
        return [
            p["name"]
            for p in (get_op.get("parameters") or ())
            if isinstance(p, dict)
            and p.get("in") == "query"
            and p.get("required") is True
            and p.get("name")
            and p.get("name") not in {id_field, "pageNo", "pageSize"}
        ]

    @staticmethod
    def _fk_param_to_entity_stem(param_name: str) -> str:
        raw_stem = param_name[:-2] if param_name.endswith("Id") and len(param_name) > 2 else param_name
        return re.sub(r"(?<!^)(?=[A-Z])", "-", raw_stem).lower()

    def _resolve_fk_list_path(
        self,
        entity: str,
        fk_param: str,
        paths: dict,
        *,
        prefer_simple: bool = True,
    ) -> str | None:
        stem = self._fk_param_to_entity_stem(fk_param)
        if not stem:
            return None
        mod = entity.split("/", 1)[0] if "/" in entity else ""
        candidates: list[tuple[tuple[int, int, int, int], str]] = []
        suffix_order = ("simple-list", "list", "page") if prefer_simple else ("page", "simple-list", "list")
        for full_path, path_item in paths.items():
            if not isinstance(full_path, str) or not full_path.startswith("/admin-api/"):
                continue
            get_def = (path_item or {}).get("get")
            if not isinstance(get_def, dict):
                continue
            rel = full_path[len("/admin-api/"):]
            parts = rel.rsplit("/", 1)
            if len(parts) != 2:
                continue
            ep_entity, leaf = parts
            if leaf not in suffix_order:
                continue
            is_parent_prefix = entity.startswith(ep_entity + "-")
            if (
                ep_entity == stem
                or ep_entity.endswith("/" + stem)
                or (is_parent_prefix and ep_entity.endswith("-" + stem))
            ):
                req_others = [
                    p.get("name")
                    for p in (get_def.get("parameters") or ())
                    if isinstance(p, dict)
                    and p.get("in") == "query"
                    and p.get("required") is True
                    and p.get("name") not in {"pageNo", "pageSize"}
                ]
                if req_others:
                    continue
                prefix_rank = 0 if is_parent_prefix else 1
                same_mod = 0 if (mod and ep_entity.startswith(mod + "/")) else 1
                ep_rank = suffix_order.index(leaf)
                depth_rank = ep_entity.count("/")
                candidates.append(((prefix_rank, same_mod, ep_rank, depth_rank), rel))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1]

    def _scope_param_candidate_ids(self, param_name: str, *, entity: str = "", paths: dict | None = None) -> list[int]:
        all_paths = paths if paths is not None else (self._docs().get("paths") or {})
        ep = self._resolve_fk_list_path(entity, param_name, all_paths, prefer_simple=True)
        if not ep:
            return []
        try:
            if ep.endswith("/page"):
                res = self.client.get(ep, pageNo=1, pageSize=50)
                raw = res.get("list") if isinstance(res, dict) else None
            else:
                raw = self.client.get(ep)
                if isinstance(raw, dict):
                    raw = raw.get("list")
        except Exception:
            return []
        return [r["id"] for r in (raw or ()) if isinstance(r, dict) and type(r.get("id")) is int]

    def _collect_rows_via_fk_parent(self, entity: str, fk_param: str, paths: dict) -> list[dict] | None:
        parent_ep = self._resolve_fk_list_path(entity, fk_param, paths, prefer_simple=True)
        if not parent_ep:
            return None
        try:
            if parent_ep.endswith("/page"):
                p_res = self.client.get(parent_ep, pageNo=1, pageSize=20)
                parent_rows = p_res.get("list") if isinstance(p_res, dict) else ()
            else:
                p_res = self.client.get(parent_ep)
                parent_rows = p_res.get("list") if isinstance(p_res, dict) else p_res
        except Exception:
            return None
        if not isinstance(parent_rows, list):
            return []
        collected: list[dict] = []
        for prow in parent_rows[:60]:
            pid = prow.get("id") if isinstance(prow, dict) else None
            if pid is None:
                continue
            res = self.client.get(f"{entity}/page", **{fk_param: pid, "pageNo": 1, "pageSize": 100})
            if isinstance(res, dict) and isinstance(res.get("list"), list):
                collected.extend(r for r in res["list"] if isinstance(r, dict))
                if len(collected) >= 100:
                    break
        return collected

    @staticmethod
    def _composite_display_tokens(row: dict) -> tuple[str, ...]:
        out: list[str] = []
        for k, word_val in row.items():
            if not isinstance(k, str) or not k.endswith("WordName") or not word_val:
                continue
            num_key = k[:-len("WordName")] + "Number"
            num_val = row.get(num_key)
            if num_val is not None:
                vw = str(word_val).strip()
                vn = str(num_val).strip()
                if vw and vn:
                    out.extend((f"{vw}-{vn}", f"{vw}{vn}", f"{vw}字第{vn}号"))
        return tuple(out)

    def resolve_target(self, entity: str, target: str, *, spec) -> dict:
        raw = target.strip()
        if not raw:
            raise BusinessToolRequestError("请提供目标记录的确切业务名称或单号。")
        m_cand = _CANDIDATE_SUFFIX.fullmatch(raw)
        clean_name = m_cand.group(1).strip() if m_cand else raw
        hint_id = m_cand.group(2) if m_cand else None
        id_field = getattr(spec, "id_field", "id") or "id"
        matched_id = None
        matched_comp: dict[str, object] = {}
        if not m_cand and clean_name.isdigit():
            cand_id = int(clean_name)
            verified = _verified_turn_id(entity, cand_id) or (
                id_field == "employeeId" and _verified_turn_id("hrm/employee", cand_id)
            )
            if not verified:
                raise BusinessToolRequestError("target 请传目标记录的确切业务名称、单号或 '名称（ID=编号）'，不能只传裸数字 ID。")
            hint_id = clean_name
            matched_id = cand_id

        docs = self._docs()
        paths = docs.get("paths") or {}
        page_path = f"/admin-api/{entity}/page"
        list_path = f"/admin-api/{entity}/list"
        simple_path = f"/admin-api/{entity}/simple-list"
        rows: list[dict] = []

        if matched_id is None and page_path in paths:
            get_op = (paths[page_path] or {}).get("get") or {}
            q_names = {
                p["name"] for p in (get_op.get("parameters") or ())
                if isinstance(p, dict) and p.get("in") == "query" and isinstance(p.get("name"), str)
            }
            req_missing = [
                p["name"] for p in (get_op.get("parameters") or ())
                if isinstance(p, dict) and p.get("in") == "query" and p.get("required") is True
                and p.get("name") not in {"pageNo", "pageSize"}
            ]
            if not req_missing:
                narrow = {}
                if hint_id and hint_id.isdigit() and id_field in q_names:
                    narrow[id_field] = int(hint_id)
                else:
                    for qk in (*spec.name_fields, *_QUERY_CANDIDATES):
                        if id_field == "employeeId" and qk == "postName":
                            continue
                        if qk in q_names:
                            narrow[qk] = clean_name
                            break
                try:
                    res = self.client.get(f"{entity}/page", pageNo=1, pageSize=100, **narrow)
                except YudaoReadRefused:
                    fk_rows = None
                    if not req_missing:
                        for qn in q_names:
                            if qn.endswith("Id") and qn != id_field:
                                fk_rows = self._collect_rows_via_fk_parent(entity, qn, paths)
                                if fk_rows is not None:
                                    rows.extend(fk_rows)
                                    res = None
                                    break
                    if fk_rows is None:
                        raise
                if isinstance(res, dict) and isinstance(res.get("list"), list):
                    rows = [r for r in res["list"] if isinstance(r, dict)]
                if not rows and narrow:
                    res_all = self.client.get(f"{entity}/page", pageNo=1, pageSize=100)
                    if isinstance(res_all, dict) and isinstance(res_all.get("list"), list):
                        rows = [r for r in res_all["list"] if isinstance(r, dict)]
            elif req_missing == ["accountSetId"]:
                for aset_id in self._scope_param_candidate_ids("accountSetId", entity=entity, paths=paths):
                    res = self.client.get(f"{entity}/page", accountSetId=aset_id, pageNo=1, pageSize=100)
                    if isinstance(res, dict) and isinstance(res.get("list"), list):
                        for r in res["list"]:
                            if isinstance(r, dict):
                                row_copy = dict(r)
                                row_copy.setdefault("accountSetId", aset_id)
                                rows.append(row_copy)
            elif set(req_missing) == {"accountSetId", "auxiliaryTypeId"} and entity == "fms/config/auxiliary-item":
                type_path = "/admin-api/fms/config/auxiliary-type/simple-list"
                type_ep = "fms/config/auxiliary-type/simple-list" if type_path in paths else "fms/config/auxiliary-type/list"
                for aset_id in self._scope_param_candidate_ids("accountSetId", entity=entity, paths=paths):
                    raw_types = self.client.get(type_ep, accountSetId=aset_id)
                    type_rows = raw_types.get("list") if isinstance(raw_types, dict) else raw_types
                    for trow in type_rows or ():
                        tid = trow.get("id") if isinstance(trow, dict) else None
                        if tid is None:
                            continue
                        res = self.client.get(
                            f"{entity}/page",
                            accountSetId=aset_id,
                            auxiliaryTypeId=tid,
                            pageNo=1,
                            pageSize=100,
                        )
                        if isinstance(res, dict) and isinstance(res.get("list"), list):
                            for r in res["list"]:
                                if isinstance(r, dict):
                                    row_copy = dict(r)
                                    row_copy.setdefault("accountSetId", aset_id)
                                    rows.append(row_copy)
            elif req_missing == ["scope"] and entity == "oa/file-node":
                for scope_val in ("my", "shared"):
                    res = self.client.get(f"{entity}/page", scope=scope_val, pageNo=1, pageSize=100)
                    if isinstance(res, dict) and isinstance(res.get("list"), list) and res["list"]:
                        rows = [r for r in res["list"] if isinstance(r, dict)]
                        break
            elif req_missing == ["tabType"] and entity == "product/spu":
                res = self.client.get("product/spu/page", tabType=0, pageNo=1, pageSize=100)
                if isinstance(res, dict) and isinstance(res.get("list"), list):
                    rows = [r for r in res["list"] if isinstance(r, dict)]
            elif len(req_missing) == 1 and req_missing[0].endswith("Id") and req_missing[0] != id_field:
                fk_rows = self._collect_rows_via_fk_parent(entity, req_missing[0], paths)
                if fk_rows is not None:
                    rows.extend(fk_rows)
            elif req_missing == ["status"]:
                seen_status_ids: set[str] = set()
                for st_val in (0, 1):
                    res = self.client.get(f"{entity}/page", status=st_val, pageNo=1, pageSize=100)
                    if isinstance(res, dict) and isinstance(res.get("list"), list):
                        for r in res["list"]:
                            if not isinstance(r, dict):
                                continue
                            rid_key = str(r.get(id_field))
                            if rid_key not in seen_status_ids:
                                seen_status_ids.add(rid_key)
                                rows.append(r)
        if matched_id is None and not rows:
            pub_rec_eps = (f"/admin-api/{entity}/published-page", f"/admin-api/{entity}/received-page")
            merged_pub_rec: list[dict] = []
            seen_pr_ids: set[str] = set()
            for ep in (
                list_path,
                simple_path,
                f"/admin-api/{entity}/list-all-simple",
                f"/admin-api/{entity}/my-page",
                *pub_rec_eps,
            ):
                if ep not in paths:
                    continue
                get_op = (paths[ep] or {}).get("get") or {}
                ep_req = [
                    p["name"] for p in (get_op.get("parameters") or ())
                    if isinstance(p, dict) and p.get("in") == "query" and p.get("required") is True
                    and p.get("name") not in {"pageNo", "pageSize"}
                ]
                if len(ep_req) == 1 and ep_req[0].endswith("Id") and self._resolve_fk_list_path(entity, ep_req[0], paths, prefer_simple=True) and ep in (list_path, simple_path):
                    sc_param = ep_req[0]
                    acct_rows: list[dict] = []
                    for sc_id in self._scope_param_candidate_ids(sc_param, entity=entity, paths=paths):
                        res = self.client.get(ep.removeprefix("/admin-api/"), **{sc_param: sc_id})
                        items = res if isinstance(res, list) else (res.get("list") if isinstance(res, dict) else None)
                        for r in items or ():
                            if isinstance(r, dict):
                                row_copy = dict(r)
                                row_copy.setdefault(sc_param, sc_id)
                                acct_rows.append(row_copy)
                    if acct_rows:
                        rows = acct_rows
                        break
                    continue
                if ep_req:
                    continue
                qargs = {"pageNo": 1, "pageSize": 100} if ep.endswith(("-page", "/page")) else {}
                res = self.client.get(ep.removeprefix("/admin-api/"), **qargs)
                items = res if isinstance(res, list) else (res.get("list") if isinstance(res, dict) else None)
                if ep in pub_rec_eps:
                    for r in items or ():
                        if isinstance(r, dict):
                            rid_key = str(r.get(id_field))
                            if rid_key not in seen_pr_ids:
                                seen_pr_ids.add(rid_key)
                                merged_pub_rec.append(r)
                    continue
                if isinstance(items, list) and items:
                    rows = [r for r in items if isinstance(r, dict)]
                    break
            if not rows and merged_pub_rec:
                rows = merged_pub_rec
        if not rows and entity == "ai/knowledge/segment" and "/admin-api/ai/knowledge/document/page" in paths:
            doc_res = self.client.get("ai/knowledge/document/page", pageNo=1, pageSize=20)
            for doc in (doc_res.get("list") or ()) if isinstance(doc_res, dict) else ():
                did = doc.get("id")
                if did is None:
                    continue
                seg_res = self.client.get("ai/knowledge/segment/page", documentId=did, pageNo=1, pageSize=100)
                if isinstance(seg_res, dict) and isinstance(seg_res.get("list"), list):
                    rows.extend(r for r in seg_res["list"] if isinstance(r, dict))
        if not rows and id_field == "employeeId" and "/admin-api/hrm/employee/page" in paths:
            res = self.client.get("hrm/employee/page", name=clean_name, pageNo=1, pageSize=100)
            items = res.get("list") if isinstance(res, dict) else None
            if not items:
                res2 = self.client.get("hrm/employee/page", pageNo=1, pageSize=100)
                items = res2.get("list") if isinstance(res2, dict) else None
            rows = [
                {**r, "employeeId": r["id"], "employeeName": r.get("name")}
                for r in (items or ()) if isinstance(r, dict) and r.get("id") is not None
            ]
        if not rows and id_field == "documentId" and "/admin-api/pms/kb/document/search-page" in paths:
            res = self.client.get("pms/kb/document/search-page", keyword=clean_name, pageNo=1, pageSize=100)
            items = res.get("list") if isinstance(res, dict) else None
            if not items:
                res2 = self.client.get("pms/kb/document/search-page", pageNo=1, pageSize=100)
                items = res2.get("list") if isinstance(res2, dict) else None
            rows = [
                {**r, "documentId": r["id"], "title": r.get("title"), "name": r.get("title")}
                for r in (items or ()) if isinstance(r, dict) and r.get("id") is not None
            ]

        comp_fields = tuple(getattr(spec, "composite_id_fields", ()) or ())
        if matched_id is None:
            folded = clean_name.casefold()
            exact_rows = []
            for row in rows:
                rid = row.get(id_field)
                if rid is None:
                    continue
                if hint_id is not None and str(rid) != hint_id:
                    continue
                row_names = [
                    str(row.get(k)).strip()
                    for k in (*spec.name_fields, *_NAME_CANDIDATES)
                    if not (id_field == "employeeId" and k == "postName")
                    and isinstance(row.get(k), (str, int)) and not isinstance(row.get(k), bool) and str(row.get(k)).strip()
                ]
                row_names.extend(self._composite_display_tokens(row))
                if any(n.casefold() == folded for n in row_names):
                    exact_rows.append(row)
            if len(exact_rows) != 1 and hint_id is not None:
                id_rows = [r for r in rows if r.get(id_field) is not None and str(r.get(id_field)) == hint_id]
                if len(id_rows) == 1:
                    exact_rows = id_rows

            if len(exact_rows) == 1:
                chosen_row = exact_rows[0]
                matched_id = chosen_row[id_field]
                get_op = ((paths.get(f"/admin-api/{entity}/get") or {}).get("get") or {})
                extra_req = self._extra_required_query_params(get_op, id_field)
                matched_comp = {
                    cf: chosen_row[cf]
                    for cf in (*comp_fields, *extra_req)
                    if cf != id_field and chosen_row.get(cf) is not None
                }
                if matched_comp:
                    self._composite_hints[(entity, str(matched_id))] = dict(matched_comp)
            elif len(exact_rows) > 1:
                choices = tuple(
                    f"{exact_rows[i].get(spec.name_fields[0]) or clean_name}（ID={exact_rows[i][id_field]}）"
                    for i in range(min(6, len(exact_rows)))
                )
                raise BusinessToolReferenceError(
                    f"找到多条名为「{clean_name}」的{spec.label}，请向用户确认具体哪一条",
                    entity=entity,
                    choices=choices,
                )
            else:
                try:
                    found = self.goal_data.find(entity, raw, limit=8) if m_cand is not None else self.goal_data.find(entity, clean_name, limit=8)
                except Exception:
                    found = ()
                if m_cand is not None and not found:
                    try:
                        found = self.goal_data.find(entity, clean_name, limit=8)
                    except Exception:
                        found = ()
                exact_refs = [
                    r for r in found
                    if (hint_id is None or str(r.id) == hint_id)
                    and (r.name.strip().casefold() == folded or r.display.strip().casefold() == folded)
                ]
                if len(exact_refs) == 1:
                    matched_id = exact_refs[0].id
                elif m_cand is not None and hint_id is not None:
                    cand_id = int(hint_id) if hint_id.isdigit() else hint_id
                    rec = None
                    try:
                        rec = self.read_record(entity, cand_id, spec=spec)
                    except BusinessToolRequestError:
                        rec = None
                    if isinstance(rec, dict) and str(rec.get(id_field)) == str(hint_id):
                        rec_names = [
                            str(rec.get(k)).strip()
                            for k in (*spec.name_fields, *_NAME_CANDIDATES, "description", "remark", "itemCode", "batchCode")
                            if not (id_field == "employeeId" and k == "postName")
                            and isinstance(rec.get(k), (str, int)) and not isinstance(rec.get(k), bool) and str(rec.get(k)).strip()
                        ]
                        rec_names.extend(self._composite_display_tokens(rec))
                        if rec_names:
                            name_ok = any(n.casefold() == folded for n in rec_names)
                        elif hint_id.isdigit() and _verified_turn_id(entity, int(hint_id)):
                            name_ok = clean_name in (entity, hint_id, f"ID={hint_id}")
                        else:
                            name_ok = False
                        if name_ok:
                            matched_id = cand_id
                            matched_comp = {
                                cf: rec[cf]
                                for cf in comp_fields
                                if cf != id_field and rec.get(cf) is not None
                            }
                            get_op = ((paths.get(f"/admin-api/{entity}/get") or {}).get("get") or {})
                            for req_k in self._extra_required_query_params(get_op, id_field):
                                if rec.get(req_k) is not None:
                                    matched_comp.setdefault(req_k, rec[req_k])
                            if matched_comp:
                                self._composite_hints[(entity, str(matched_id))] = dict(matched_comp)
                if matched_id is None:
                    near = tuple(dict.fromkeys((
                        *(r.display for r in found),
                        *(
                            f"{row.get(spec.name_fields[0]) or row.get('name') or row.get('title') or row.get('no')}（ID={row.get(id_field)}）"
                            for row in rows[:6]
                            if row.get(id_field) is not None
                        ),
                    )))[:6]
                    raise BusinessToolReferenceError(
                        f"未找到唯一匹配的{spec.label}「{target}」，请核对确切业务名称或单号",
                        entity=entity,
                        choices=near,
                    )

        record = self.read_record(entity, matched_id, spec=spec, composite_id=matched_comp)
        if not isinstance(record, dict) or str(record.get(id_field)) != str(matched_id):
            raise BusinessToolRequestError(f"目标{spec.label}详情当前不可读。")
        self._require_crm_write_if_needed(entity, matched_id)
        if isinstance(spec, (ConventionUpdateSpec, CompiledAggregateUpdateSpec)):
            self.check_record_updatable(entity, record)
        return record

    def check_record_updatable(self, entity: str, record: dict) -> None:
        self.update_specs()
        self.aggregate_update_specs()
        if entity == "system/role" and record.get("type") == 1:
            raise BusinessToolRequestError("内置系统角色禁止通过通用修改接口变更。")
        if entity == "pms/kb/group" and record.get("type") in (1, 2):
            raise BusinessToolRequestError("内置系统知识库分组禁止通过通用修改接口变更。")
        if entity.startswith("erp/") and record.get("status") == 20:
            raise BusinessToolRequestError("当前 ERP 单据已审核通过，不可直接修改。")
        if entity == "mes/dv/check-plan" and record.get("status") not in (None, 0):
            raise BusinessToolRequestError("当前点检计划已启用，仅草稿状态可直接修改。")
        if entity == "mes/wm/stocktaking-plan" and record.get("status") not in (None, 1):
            raise BusinessToolRequestError("当前盘点方案已启用，仅停用状态可直接修改。")
        if entity.startswith("wms/") and entity != "wms/item" and "status" in record and record.get("status") not in (None, 0):
            raise BusinessToolRequestError("当前 WMS 单据已非草稿状态，不可直接修改。")
        if entity.startswith("crm/") and "auditStatus" in record and record.get("auditStatus") not in (None, 0, 10):
            raise BusinessToolRequestError("当前 CRM 记录已审批完成，不可直接修改。")
        if entity.startswith("oa/") and entity.endswith("-apply"):
            if record.get("processInstanceId") or record.get("status") not in (None, -1, 0):
                raise BusinessToolRequestError("当前 OA 申请已进入审批流程，不可直接修改。")
        for prop, msg in self._nonnull_refusals.get(entity, ()):
            if record.get(prop) is not None:
                raise BusinessToolRequestError(f"目标记录当前不可直接修改：{msg}")

    def _zone(self) -> ZoneInfo:
        tz = getattr(self.goal_data, "time_zone", "Asia/Shanghai")
        tz_name = tz() if callable(tz) else tz
        return ZoneInfo(tz_name)

    def _format_epoch_ms(self, val) -> str:
        if type(val) is int:
            return datetime.fromtimestamp(val / 1000.0, tz=self._zone()).strftime("%Y-%m-%d %H:%M:%S")
        return "（空）" if val in (None, "") else str(val)

    def _parse_epoch_ms(self, raw_text: str, *, shown_label: str) -> tuple[int, str]:
        s_val = raw_text.strip()
        s_val = re.sub(r"^(\d{4}-\d{2}-\d{2})[Tt](\d{2}:\d{2})", r"\1 \2", s_val)
        s_val = re.sub(r"\.0+$", "", s_val)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s_val):
            s_val = s_val + " 00:00:00"
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}", s_val):
            s_val = re.sub(r"\s+", " ", s_val) + ":00"
        else:
            s_val = re.sub(r"\s+", " ", s_val)
        try:
            dt = datetime.strptime(s_val, "%Y-%m-%d %H:%M:%S").replace(tzinfo=self._zone())
        except ValueError as exc:
            raise BusinessToolRequestError(
                f"字段「{shown_label}」时间格式须为 YYYY-MM-DD HH:MM:SS（或 YYYY-MM-DD）。"
            ) from exc
        return int(dt.timestamp() * 1000), dt.strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _format_scaled(val, scale: int, unit: str) -> str:
        if val is None or val == "":
            return "（空）"
        try:
            human = scalar_text(Decimal(str(val)) / Decimal(scale))
            return f"{human}{unit}（接口值 {val}）" if unit else human
        except (InvalidOperation, ValueError):
            return str(val)

    def _enum_labels_for(self, enum_cls: str) -> dict[str, str]:
        source = getattr(self.goal_data, "_source", None)
        if source is not None and hasattr(source, "enum_value_labels"):
            return (source.enum_value_labels() or {}).get(enum_cls) or {}
        return {}

    def _resolve_dict_choice(self, dict_type: str, raw_value, kind: str) -> tuple[int | str | bool, str, dict]:
        if kind == "boolean" and isinstance(raw_value, bool):
            s_val = "true" if raw_value else "false"
        else:
            s_val = str(raw_value).strip()
        if dict_type.startswith("__java_enum__:"):
            enum_cls = dict_type.split(":", 1)[1]
            labels = self._enum_labels_for(enum_cls)
            matches = [(k, lbl) for k, lbl in labels.items() if str(lbl).strip() == s_val]
            if not matches:
                s_fold = _fold_dict_label(s_val)
                matches = [(k, lbl) for k, lbl in labels.items() if _fold_dict_label(lbl) == s_fold]
            if not matches:
                matches = [
                    (k, lbl)
                    for k, lbl in labels.items()
                    if (str(k).strip().lower() == s_val.lower() if kind == "boolean" else str(k).strip() == s_val)
                ]
            if len(matches) != 1:
                allowed = "、".join(f"{lbl}(编码={k})" for k, lbl in list(labels.items())[:20])
                raise BusinessToolRequestError(
                    f"枚举「{enum_cls}」中没有唯一匹配的选项「{raw_value}」（可选：{allowed or '无'}；支持传中文标签或唯一编码）。"
                )
            code_raw, label = matches[0]
            if kind == "integer":
                if not re.fullmatch(r"-?\d+", str(code_raw).strip()):
                    raise BusinessToolRequestError(f"枚举「{enum_cls}」编码不是整数：{code_raw!r}")
                code: int | str | bool = int(code_raw)
            elif kind == "boolean":
                low_raw = str(code_raw).strip().lower()
                if low_raw in {"true", "1"}:
                    code = True
                elif low_raw in {"false", "0"}:
                    code = False
                else:
                    raise BusinessToolRequestError(f"枚举「{enum_cls}」编码不是布尔值：{code_raw!r}")
            else:
                code = str(code_raw)
            return code, label, {"kind": "java_enum", "enum_cls": enum_cls, "label": label, "code": str(code_raw) if kind == "boolean" else code}

        if dict_type == "common_status":
            s_val = {"启用": "开启", "正常": "开启", "停用": "关闭", "禁用": "关闭"}.get(s_val, s_val)
        rows = self.client.get("system/dict-data/simple-list") or []
        if not isinstance(rows, list):
            raise BusinessToolRequestError("当前系统字典不可读，无法核验枚举选项。")
        choices = [r for r in rows if isinstance(r, dict) and r.get("dictType") == dict_type]
        exact = [r for r in choices if str(r.get("label") or "").strip() == s_val]
        if not exact:
            s_fold = _fold_dict_label(s_val)
            exact = [r for r in choices if _fold_dict_label(r.get("label")) == s_fold]
        if not exact:
            exact = [
                r
                for r in choices
                if (
                    str(r.get("value") or "").strip().lower() == s_val.lower()
                    if kind == "boolean"
                    else str(r.get("value") or "").strip() == s_val
                )
            ]
        if len(exact) != 1:
            allowed = "、".join(
                f"{r.get('label')}(编码={r.get('value')})"
                for r in choices[:20] if r.get("label") is not None
            )
            raise BusinessToolRequestError(
                f"字典「{dict_type}」中没有唯一匹配的选项「{raw_value}」（可选：{allowed or '无'}；支持传中文标签或唯一编码）。"
            )
        code_raw = str(exact[0].get("value", "")).strip()
        if kind == "integer":
            if not re.fullmatch(r"-?\d+", code_raw):
                raise BusinessToolRequestError(f"字典「{dict_type}」编码不是整数：{code_raw!r}")
            code = int(code_raw)
        elif kind == "boolean":
            low_raw = code_raw.lower()
            if low_raw in {"true", "1"}:
                code = True
            elif low_raw in {"false", "0"}:
                code = False
            else:
                raise BusinessToolRequestError(f"字典「{dict_type}」编码不是布尔值：{code_raw!r}")
        else:
            code = code_raw
        label = str(exact[0]["label"]).strip()
        return code, label, {"kind": "dict", "dict_type": dict_type, "label": label, "code": code_raw if kind == "boolean" else code}

    def _dict_label_for(self, dict_type: str, code) -> str:
        if code is None:
            return "（空）"
        code_cmp = ("true" if code else "false") if isinstance(code, bool) else str(code)
        if dict_type.startswith("__java_enum__:"):
            labels = self._enum_labels_for(dict_type.split(":", 1)[1])
            if isinstance(code, bool):
                for k, lbl in labels.items():
                    if str(k).strip().lower() == code_cmp:
                        return lbl
            return labels.get(str(code), str(code))
        rows = self.client.get("system/dict-data/simple-list") or []
        if isinstance(rows, list):
            for r in rows:
                if not isinstance(r, dict) or r.get("dictType") != dict_type:
                    continue
                val_s = str(r.get("value") or "")
                if val_s.strip().lower() == code_cmp if isinstance(code, bool) else val_s == code_cmp:
                    return str(r.get("label"))
        return str(code)

    def _ref_endpoint_for(self, ref_entity: str) -> tuple[str, tuple[str, ...]]:
        known = {
            "system/dept": ("system/dept/simple-list", ("name",)),
            "system/user": ("system/user/simple-list", ("nickname", "username")),
            "hrm/employee": ("hrm/employee/page", ("name", "jobNumber")),
            "system/post": ("system/post/simple-list", ("name",)),
            "system/role": ("system/role/simple-list", ("name",)),
            "system/menu": ("system/menu/list-all-simple", ("name",)),
            "pms/pm/work-item-status": ("pms/pm/work-item-status/list", ("name",)),
            "oa/file-node": ("oa/file-node/directory-list", ("name",)),
            "fms/config/account-set": ("fms/config/account-set/list", ("companyName", "name")),
        }
        if ref_entity in known:
            return known[ref_entity]
        docs = self._docs()
        paths = docs.get("paths") or {}
        for tail in ("simple-list", "simple-all-list", "list-all-simple", "list", "tree", "page"):
            cand = f"/admin-api/{ref_entity}/{tail}"
            get_op = (paths.get(cand) or {}).get("get") if cand in paths else None
            if not isinstance(get_op, dict):
                continue
            if tail in {"simple-list", "simple-all-list", "list-all-simple", "list"}:
                req_q = [
                    p.get("name")
                    for p in (get_op.get("parameters") or ())
                    if isinstance(p, dict) and p.get("in") == "query" and p.get("required") is True
                ]
                if "ids" in req_q or (tail == "list" and any(q not in {"accountSetId"} for q in req_q)):
                    continue
            return f"{ref_entity}/{tail}", (
                "name", "postName", "companyName", "employeeName", "nickname",
                "title", "username", "subject", "label", "code", "no", "digest",
                "skuName", "productName", "spuName", "itemName", "barCode",
            )
        raise BusinessToolRequestError(f"不支持解析关联类型：{ref_entity}")

    @staticmethod
    def _flatten_tree_ref_rows(items: list) -> list[dict]:
        """Flatten nested ``children`` nodes on tree responses while preserving ancestor paths."""
        out: list[dict] = []

        def _walk(nodes: list, prefix: tuple[str, ...] = (), parent_id=None, depth: int = 0) -> None:
            if depth > 8:
                return
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                row = dict(node)
                if parent_id is not None and row.get("parentId") is None:
                    row["parentId"] = parent_id
                n_label = next(
                    (str(row.get(k)).strip() for k in ("name", "title", "label") if isinstance(row.get(k), str) and str(row.get(k)).strip()),
                    "",
                )
                path_parts = (*prefix, n_label) if n_label else prefix
                if prefix and path_parts:
                    row.setdefault("_tree_path", "/".join(path_parts))
                if type(row.get("id")) is int:
                    out.append(row)
                children = row.get("children")
                if isinstance(children, list) and children:
                    _walk(children, path_parts, row.get("id", parent_id), depth + 1)

        _walk(items)
        return out

    def _list_ref_rows(self, ref_entity: str, *, query_ctx: dict | None = None) -> tuple[str, tuple[str, ...], list[dict], dict]:
        list_path, name_keys = self._ref_endpoint_for(ref_entity)
        docs = self._docs()
        paths = docs.get("paths") or {}
        get_op = ((paths.get(f"/admin-api/{list_path}") or {}).get("get") or {})
        query_params = [
            p for p in (get_op.get("parameters") or ())
            if isinstance(p, dict) and p.get("in") == "query" and p.get("name")
        ]
        req_params = [p["name"] for p in query_params if p.get("required") is True]
        opt_query_names = {p["name"] for p in query_params}
        call_params: dict[str, object] = {}
        if list_path.endswith("/page"):
            call_params["pageNo"] = 1
            call_params["pageSize"] = 100
        q_ctx = dict(query_ctx or {})
        missing_scopes: list[str] = []
        for rp in req_params:
            if rp in call_params:
                continue
            if rp in q_ctx and q_ctx[rp] is not None:
                call_params[rp] = q_ctx[rp]
            elif rp.endswith("Id") and self._resolve_fk_list_path(ref_entity, rp, paths, prefer_simple=True):
                missing_scopes.append(rp)
            else:
                raise BusinessToolRequestError(f"关联列表 {list_path} 缺少必需查询参数 {rp}。")
        for opt_key, opt_val in q_ctx.items():
            if opt_val is not None and opt_key in opt_query_names and opt_key not in call_params:
                call_params[opt_key] = opt_val

        def _narrow(rows_in: list[dict]) -> list[dict]:
            if not q_ctx:
                return rows_in
            narrowed = []
            for row in rows_in:
                ok = True
                for fk, fv in q_ctx.items():
                    if fv is None or fk not in row or row[fk] is None:
                        continue
                    if str(row[fk]) != str(fv):
                        ok = False
                        break
                if ok:
                    narrowed.append(row)
            return narrowed

        def _fetch_by_scope(scope_param: str) -> list[dict]:
            seen_ids: set[str] = set()
            acc: list[dict] = []
            parent_ep = self._resolve_fk_list_path(ref_entity, scope_param, paths, prefer_simple=True)
            if not parent_ep:
                return acc
            pages = (1, 2, 3) if parent_ep.endswith("/page") else (1,)
            for p_no in pages:
                if parent_ep.endswith("/page"):
                    p_res = self.client.get(parent_ep, pageNo=p_no, pageSize=50)
                    parent_list = (p_res.get("list") or ()) if isinstance(p_res, dict) else ()
                else:
                    p_res = self.client.get(parent_ep)
                    parent_list = p_res.get("list") if isinstance(p_res, dict) else (p_res if isinstance(p_res, list) else ())
                if not parent_list:
                    break
                iter_parents = parent_list if parent_ep.endswith("/page") else parent_list[:150]
                for parent in iter_parents:
                    pid = parent.get("id") if isinstance(parent, dict) else None
                    if pid is None:
                        continue
                    try:
                        raw_rows = self.client.get(list_path, **{**call_params, scope_param: pid})
                    except YudaoReadRefused:
                        continue
                    sub = raw_rows if isinstance(raw_rows, list) else (raw_rows or {}).get("list") if isinstance(raw_rows, dict) else []
                    for row in self._flatten_tree_ref_rows(sub or []):
                        if scope_param not in row:
                            row[scope_param] = pid
                        rk = str(row.get("id")) if row.get("id") is not None else None
                        if rk is not None:
                            if rk in seen_ids:
                                continue
                            seen_ids.add(rk)
                        acc.append(row)
                if acc and parent_ep.endswith("/page"):
                    break
            return acc

        def _try_page_fallback() -> tuple[str, tuple[str, ...], list[dict], dict] | None:
            if (
                not list_path.endswith(("/simple-list", "/simple-all-list", "/list-all-simple"))
                or f"/admin-api/{ref_entity}/page" not in paths
            ):
                return None
            page_get = (paths[f"/admin-api/{ref_entity}/page"] or {}).get("get") or {}
            page_qp = [
                p for p in (page_get.get("parameters") or ())
                if isinstance(p, dict) and p.get("in") == "query" and p.get("name")
            ]
            page_req = [
                p["name"] for p in page_qp
                if p.get("required") is True and p["name"] not in {"pageNo", "pageSize"}
            ]
            page_opt = {p["name"] for p in page_qp}
            if not all(q_ctx.get(rp) is not None for rp in page_req):
                return None
            page_params: dict[str, object] = {"pageNo": 1, "pageSize": 100}
            for opt_k, opt_v in q_ctx.items():
                if opt_v is not None and opt_k in page_opt and opt_k not in page_params:
                    page_params[opt_k] = opt_v
            try:
                page_raw = self.client.get(f"{ref_entity}/page", **page_params)
            except YudaoReadRefused:
                return None
            page_items = (
                page_raw.get("list")
                if isinstance(page_raw, dict)
                else (page_raw if isinstance(page_raw, list) else None)
            )
            if isinstance(page_items, list) and page_items:
                rows = self._flatten_tree_ref_rows(page_items)
                return f"{ref_entity}/page", name_keys, _narrow(rows), page_params
            return None

        if len(missing_scopes) == 1:
            page_res = _try_page_fallback()
            if page_res is not None:
                return page_res
            items_acc = _fetch_by_scope(missing_scopes[0])
            return list_path, name_keys, _narrow(items_acc), call_params
        if missing_scopes:
            page_res = _try_page_fallback()
            if page_res is not None:
                return page_res
            raise BusinessToolRequestError(f"关联列表 {list_path} 缺少多个必需查询参数：{', '.join(missing_scopes)}。")

        try:
            raw_rows = self.client.get(list_path, **call_params) if call_params else self.client.get(list_path)
        except YudaoReadRefused:
            page_res = _try_page_fallback()
            if page_res is not None:
                return page_res
            for fk_opt in sorted(opt_query_names):
                if fk_opt.endswith("Id") and fk_opt not in call_params and fk_opt not in {"pageNo", "pageSize"}:
                    if self._resolve_fk_list_path(ref_entity, fk_opt, paths, prefer_simple=True):
                        items_acc = _fetch_by_scope(fk_opt)
                        return list_path, name_keys, _narrow(items_acc), call_params
            raise
        items = raw_rows if isinstance(raw_rows, list) else (raw_rows or {}).get("list") if isinstance(raw_rows, dict) else None
        if not isinstance(items, list):
            raise BusinessToolRequestError(f"关联列表 {list_path} 当前不可读。")
        if not items:
            page_res = _try_page_fallback()
            if page_res is not None:
                return page_res
        rows = self._flatten_tree_ref_rows(items)
        return list_path, name_keys, _narrow(rows), call_params

    def _resolve_single_ref(
        self,
        ref_entity: str,
        token: str,
        *,
        allow_root: bool = False,
        query_ctx: dict | None = None,
    ) -> tuple[int, str, dict]:
        cleaned = token.strip()
        m_cand = _CANDIDATE_SUFFIX.fullmatch(cleaned)
        m_paren_id = _PARENTHESIZED_ID_RE.fullmatch(cleaned) if m_cand is None else None
        name = m_cand.group(1).strip() if m_cand else (m_paren_id.group(1).strip() if m_paren_id else cleaned)
        hint_id = m_cand.group(2) if m_cand else (m_paren_id.group(2) if m_paren_id else None)
        if allow_root and name == "根节点":
            return 0, "根节点", {"kind": "root", "entity": ref_entity, "id": 0, "name": "根节点"}

        # Support parent/child qualified tokens such as "合同名称/第1期" on crm/receivable-plan.
        if ref_entity == "crm/receivable-plan" and "/" in name and hint_id is None:
            parent_tok, child_tok = (part.strip() for part in name.rsplit("/", 1))
            if parent_tok and child_tok:
                parent_id, _p_label, _p_binding = self._resolve_single_ref("crm/contract", parent_tok)
                child_ctx = {**(query_ctx or {}), "contractId": parent_id}
                return self._resolve_single_ref(
                    ref_entity,
                    child_tok,
                    allow_root=allow_root,
                    query_ctx=child_ctx,
                )

        if ref_entity == "system/user" and hint_id is None:
            user = None
            try:
                profile = self.client.get("system/user/profile/get")
                if isinstance(profile, dict) and profile.get("id") is not None:
                    user = profile
            except Exception:
                user = None
            if not isinstance(user, dict) or user.get("id") is None:
                info = self.client.get("system/auth/get-permission-info") or {}
                cand_user = info.get("user") if isinstance(info, dict) else None
                if isinstance(cand_user, dict) and cand_user.get("id") is not None:
                    user = cand_user
            if isinstance(user, dict) and user.get("id") is not None:
                actor_names = {
                    tok for tok in (
                        *_SELF_USER_ALIASES,
                        str(user.get("nickname") or "").strip(),
                        str(user.get("username") or "").strip(),
                    )
                    if tok
                }
                if name in actor_names:
                    actor_uid = int(user["id"]) if str(user["id"]).isdigit() else user["id"]
                    actor_lbl = str(user.get("nickname") or user.get("username") or user["id"]).strip()
                    try:
                        list_path, name_keys, rows, call_params = self._list_ref_rows("system/user", query_ctx=query_ctx)
                        row_match = next((r for r in rows if str(r.get("id")) == str(actor_uid)), None)
                    except Exception:
                        list_path, name_keys, call_params, row_match = "", ("nickname", "name"), {}, None
                    if row_match is not None:
                        lbl = next((str(row_match.get(k)).strip() for k in name_keys if row_match.get(k)), "") or actor_lbl
                        pk = next((k for k in name_keys if row_match.get(k)), name_keys[0])
                        return row_match["id"], lbl, {
                            "kind": "relation",
                            "list_path": list_path,
                            "query_params": call_params,
                            "name_keys": list(name_keys),
                            "name_key": pk,
                            "id": row_match["id"],
                            "name": lbl,
                        }
                    return actor_uid, actor_lbl, {"kind": "self_actor", "id": actor_uid}
            if name in _SELF_USER_ALIASES:
                raise BusinessToolRequestError("当前登录账号信息不可读，无法绑定当前用户。")

        if name.isdigit() and hint_id is None:
            cand_id = int(name)
            if not _verified_turn_id(ref_entity, cand_id):
                raise BusinessToolRequestError(f"关联对象（{ref_entity}）请传确切业务名称或层级路径，不能传裸数字 ID。")
            hint_id = name

        if ref_entity == "system/area":
            from .write_inputs import _area
            area_id = _area(self.client, name)
            return area_id, name, {"kind": "area", "label": name, "code": area_id}

        list_path, name_keys, rows, call_params = self._list_ref_rows(ref_entity, query_ctx=query_ctx)
        primary_key = next((k for k in name_keys if any(r.get(k) for r in rows)), name_keys[0])

        has_tree = any(r.get("_tree_path") or r.get("parentId") is not None for r in rows)
        by_id = {r["id"]: r for r in rows}

        def full_path(row: dict) -> str:
            if isinstance(row.get("_tree_path"), str) and row["_tree_path"]:
                return row["_tree_path"]
            base = next((str(row.get(k)).strip() for k in ("name", "title", "label") if isinstance(row.get(k), str) and str(row.get(k)).strip()), "")
            parts = [base] if base else []
            pid = row.get("parentId")
            guard = 0
            while pid and pid in by_id and guard < 16:
                p_lbl = next((str(by_id[pid].get(k)).strip() for k in ("name", "title", "label") if isinstance(by_id[pid].get(k), str) and str(by_id[pid].get(k)).strip()), "")
                if p_lbl:
                    parts.append(p_lbl)
                pid = by_id[pid].get("parentId")
                guard += 1
            return "/".join(reversed(parts))

        matches: list[dict] = []
        if hint_id is not None and name.isdigit():
            matches = [r for r in rows if str(r.get("id")) == hint_id]
            if not matches:
                try:
                    rec = self.read_record(ref_entity, int(hint_id))
                except (BusinessToolRequestError, BusinessToolUnavailableError):
                    rec = None
                if isinstance(rec, dict) and str(rec.get("id")) == hint_id:
                    q_ctx = dict(query_ctx or {})
                    if all(str(rec[k]) == str(v) for k, v in q_ctx.items() if k in rec and v is not None and rec[k] is not None):
                        matches = [rec]
        elif has_tree and "/" in name:
            matches = [
                r for r in rows
                if full_path(r) == name and (hint_id is None or str(r["id"]) == hint_id)
            ]
            if not matches:
                matches = [
                    r for r in rows
                    if full_path(r).endswith("/" + name) and (hint_id is None or str(r["id"]) == hint_id)
                ]
        else:
            matches = [
                r for r in rows
                if (hint_id is None or str(r["id"]) == hint_id)
                and any(str(r.get(k) or "").strip() == name for k in name_keys)
            ]
            if not matches:
                period_num = _parse_period_int(name)
                if period_num is not None:
                    matches = [
                        r for r in rows
                        if (hint_id is None or str(r["id"]) == hint_id)
                        and any(r.get(pk) == period_num for pk in ("period", "stage", "installment"))
                    ]
            if not matches and hint_id is not None:
                # Parenthesized display + exact verified ID fallback
                by_hint = [r for r in rows if str(r.get("id")) == hint_id]
                if not by_hint:
                    try:
                        rec = self.read_record(ref_entity, int(hint_id))
                    except (BusinessToolRequestError, BusinessToolUnavailableError, BusinessToolPermissionError):
                        rec = None
                    if isinstance(rec, dict) and str(rec.get("id")) == hint_id:
                        q_ctx = dict(query_ctx or {})
                        if all(
                            str(rec[k]) == str(v)
                            for k, v in q_ctx.items()
                            if k in rec and v is not None and rec[k] is not None
                        ) and (
                            name.isdigit()
                            or not name
                            or any(str(rec.get(k) or "").strip() == name for k in name_keys)
                        ):
                            by_hint = [rec]
                if len(by_hint) == 1:
                    matches = by_hint

        if len(matches) != 1:
            cand_pool = matches if matches else rows
            _record_ref_candidates(ref_entity, cand_pool, name_keys=name_keys)

            def _fmt_cand(r: dict) -> str:
                lbl = next((str(r.get(k)).strip() for k in name_keys if r.get(k)), "")
                if has_tree:
                    fp = full_path(r)
                    if fp:
                        lbl = fp
                if lbl and ("username" in r or "deptName" in r):
                    uname = str(r.get("username") or "").strip()
                    dept = str(r.get("deptName") or "").strip()
                    extra = ", ".join(x for x in (uname if uname and uname != lbl else "", dept) if x)
                    if extra:
                        return f"{lbl}（{extra}，ID={r['id']}）"
                if lbl:
                    return f"{lbl}（ID={r['id']}）"
                if r.get("period") is not None:
                    p_str = f"第{r['period']}期"
                    if r.get("contractId") is not None:
                        p_str = f"contractId={r['contractId']}/{p_str}"
                    return f"{p_str}（ID={r['id']}）"
                return f"ID={r['id']}"

            choices = tuple(dict.fromkeys(_fmt_cand(r) for r in cand_pool[:8]))
            sample = "、".join(choices)
            if len(matches) > 1:
                raise BusinessToolReferenceError(
                    f"在 {ref_entity} 中「{token}」匹配到多个候选（{sample}），请补充父记录限定或选择确切候选。",
                    entity=ref_entity,
                    choices=choices,
                )
            raise BusinessToolReferenceError(
                f"在 {ref_entity} 中未找到唯一匹配的「{token}」（可选示例：{sample}）。",
                entity=ref_entity,
                choices=choices,
            )

        chosen = matches[0]
        label = next((str(chosen.get(k)).strip() for k in name_keys if chosen.get(k)), "")
        if not label and chosen.get("period") is not None:
            label = f"第{chosen['period']}期"
        if not label:
            label = name if not name.isdigit() else f"ID={chosen['id']}"
        expected_fields = {
            k: chosen[k]
            for k in ("contractId", "customerId", "period")
            if chosen.get(k) is not None
        }
        paths = (self._docs() or {}).get("paths") or {}
        list_get_op = ((paths.get(f"/admin-api/{list_path}") or {}).get("get") or {})
        list_q_names = {
            p.get("name")
            for p in (list_get_op.get("parameters") or ())
            if isinstance(p, dict) and p.get("in") == "query" and p.get("name")
        }
        list_req_q = {
            p.get("name")
            for p in (list_get_op.get("parameters") or ())
            if isinstance(p, dict)
            and p.get("in") == "query"
            and p.get("required") is True
            and p.get("name") not in {"pageNo", "pageSize"}
        }
        binding_qp = dict(call_params)
        for sk in sorted(list_req_q | {"projectId", "accountSetId"}):
            if sk in list_q_names and sk not in binding_qp and chosen.get(sk) is not None:
                binding_qp[sk] = chosen[sk]
        binding = {
            "kind": "relation",
            "list_path": list_path,
            "query_params": binding_qp,
            "name_keys": list(name_keys),
            "name_key": primary_key,
            "id": chosen["id"],
            "name": label,
            "read_entity": ref_entity,
        }
        if expected_fields:
            binding["expected_fields"] = expected_fields
        if ref_entity in _CRM_BIZ_TYPES and f"/admin-api/{ref_entity}/get" in paths:
            policy_turn, _knowledge = _active_turn_and_knowledge()
            try:
                detail = self.client.get(f"{ref_entity}/get", id=chosen["id"])
            except YudaoReadRefused as exc:
                if exc.permission_denied or exc.code in (401, 403, _CRM_PERMISSION_DENIED_CODE):
                    if isinstance(policy_turn, MutableMapping):
                        policy_turn.setdefault("_rejected_fk_entities", set()).add(ref_entity)
                    raise BusinessToolRequestError(
                        f"关联对象「{label}（{ref_entity} ID={chosen['id']}）」当前账号没有数据权限（code={exc.code}），"
                        "无法绑定该记录；禁止在同一轮静默省略用户已指定的关联字段或擅自改绑其他记录，"
                        "请直接用 cannot 如实说明无权限或用 need_input 请用户确认。"
                    ) from exc
                if exc.read_failed:
                    raise BusinessToolUnavailableError(f"关联对象（{ref_entity}）详情接口当前不可用。") from exc
                raise BusinessToolRequestError(
                    f"关联对象「{label}（{ref_entity} ID={chosen['id']}）」详情不可读（code={exc.code}），无法绑定。"
                ) from exc
            if not isinstance(detail, dict):
                raise BusinessToolRequestError(
                    f"关联对象「{label}（{ref_entity} ID={chosen['id']}）」详情不存在或不可读。"
                )
            binding["verify_get_path"] = f"{ref_entity}/get"
        return chosen["id"], label, binding

    def encode_field(
        self,
        spec,
        field: ConventionFieldSpec,
        raw_value,
        current_record: dict,
        *,
        allow_status_field: bool = False,
        extra_query_ctx: dict | None = None,
    ) -> tuple[object, str, str, dict | None]:
        if (
            not allow_status_field
            and field.name == "status"
            and isinstance(spec, (ConventionUpdateSpec, CompiledAggregateUpdateSpec))
            and spec.entity in self.status_specs()
        ):
            raise BusinessToolRequestError(
                f"实体「{spec.entity}」的启用/上下架状态开关独立于详情修改，请改用 toggle_record_status 操作。"
            )
        shown_label = field.label or field.name
        if isinstance(spec, (ConventionUpdateSpec, CompiledAggregateUpdateSpec)) and field.name in self._immutable_fields.get(spec.entity, ()):
            raise BusinessToolRequestError(
                f"字段「{shown_label}（{field.name}）」在 {spec.entity}/update 接口中不可修改"
                "（创建后锁定或需走专用转移/变更入口），请改走对应专用操作或页面。"
            )
        old_raw = current_record.get(field.name) if isinstance(current_record, dict) else None
        ref_ctx: dict[str, object] = {}
        if isinstance(current_record, dict):
            for ctx_key in (
                "accountSetId", "contractId", "customerId", "parentId", "warehouseId",
                "supplierId", "taskId", "projectId", "receiptId", "issueId", "noticeId",
                "salesId", "locationId", "workOrderId",
            ):
                if current_record.get(ctx_key) is not None:
                    ref_ctx[ctx_key] = current_record[ctx_key]
        if extra_query_ctx:
            for ctx_key, ctx_val in extra_query_ctx.items():
                if ctx_val is not None:
                    ref_ctx[ctx_key] = ctx_val
        ref_ctx_arg = ref_ctx or None

        if raw_value is None:
            if field.required:
                raise BusinessToolRequestError(f"字段「{shown_label}」为必填项，不能清空为 null。")
            return None, "（空）" if old_raw in (None, "") else str(old_raw), "（清空）", None

        if field.kind == "string_array":
            if not isinstance(raw_value, list):
                raise BusinessToolRequestError(f"字段「{shown_label}」需要字符串数组。")
            arr = []
            for elem in raw_value:
                if not isinstance(elem, str):
                    raise BusinessToolRequestError(f"字段「{shown_label}」元素须为字符串：{elem!r}")
                arr.append(elem)
            return arr, str(old_raw or []), str(arr), None

        # 1. Reference fields (single FK or ID array)
        if field.reference_entity:
            allow_root = getattr(spec, "entity", "") in {"system/dept", "oa/file-node", "product/category"} and field.name == "parentId"
            if field.kind == "id_array":
                if not isinstance(raw_value, list):
                    raise BusinessToolRequestError(f"字段「{shown_label}」须传名称数组。")
                ids: list[int] = []
                labels: list[str] = []
                sub_bindings: list[dict] = []
                for item in raw_value:
                    rid, rlabel, b = self._resolve_single_ref(field.reference_entity, str(item), query_ctx=ref_ctx_arg)
                    if rid in ids:
                        raise BusinessToolRequestError(f"字段「{shown_label}」包含重复关联项：{rlabel}")
                    ids.append(rid)
                    labels.append(rlabel)
                    sub_bindings.append(b)
                old_disp = str(old_raw) if old_raw else "[]"
                new_disp = "、".join(labels) if labels else "[]"
                return ids, old_disp, new_disp, {"kind": "batch", "items": sub_bindings}
            rid, rlabel, b = self._resolve_single_ref(
                field.reference_entity,
                str(raw_value),
                allow_root=allow_root,
                query_ctx=ref_ctx_arg,
            )
            old_disp = "（空）" if old_raw is None else str(old_raw)
            return rid, old_disp, f"{rlabel}（ID={rid}）", b

        # 2. Dictionary-bound & Java @InEnum fields
        if field.enum_type:
            if field.kind == "id_array":
                if not isinstance(raw_value, list):
                    raise BusinessToolRequestError(f"字段「{shown_label}」须传选项数组。")
                codes: list = []
                labels: list[str] = []
                sub_bindings: list[dict] = []
                for item in raw_value:
                    code, dlabel, b = self._resolve_dict_choice(field.enum_type, item, "string")
                    if isinstance(code, str) and re.fullmatch(r"-?\d+", code.strip()):
                        code = int(code.strip())
                    if code in codes:
                        raise BusinessToolRequestError(f"字段「{shown_label}」包含重复选项：{dlabel}")
                    codes.append(code)
                    labels.append(dlabel)
                    sub_bindings.append({**b, "code": code} if isinstance(b, dict) else b)
                old_disp = str(old_raw) if old_raw else "[]"
                new_disp = "、".join(labels) if labels else "[]"
                return codes, old_disp, new_disp, {"kind": "batch", "items": sub_bindings}
            code, dlabel, b = self._resolve_dict_choice(field.enum_type, raw_value, field.kind)
            old_disp = self._dict_label_for(field.enum_type, old_raw)
            return code, old_disp, dlabel, b

        # 3. Scaled integer fields (e.g. unit_scale=100 fen, unit_scale=10 zhe)
        if field.unit_scale == 100:
            old_disp = self._format_scaled(old_raw, 100, field.display_unit or "元")
            s_val = str(raw_value).strip()
            if s_val in {"0", "0.0", "0.00"}:
                return 0, old_disp, "0元（接口值 0）", None
            m_yuan = re.fullmatch(r"(-?\d+(?:\.\d{1,2})?)\s*(?:元|块)", s_val)
            if m_yuan:
                fen = int((Decimal(m_yuan.group(1)) * Decimal(100)).to_integral_value())
                return fen, old_disp, self._format_scaled(fen, 100, "元"), None
            m_fen = re.fullmatch(r"(-?\d+)\s*分", s_val)
            if m_fen:
                fen = int(m_fen.group(1))
                return fen, old_disp, self._format_scaled(fen, 100, "元"), None
            raise BusinessToolRequestError(
                f"字段「{shown_label}（{field.name}）」在接口中按「分」存储（当前值：{old_disp}）。"
                "为避免元/分百倍歧义，请传带明确单位的字符串，例如 '25元' 或 '2500分'。"
            )

        if field.unit_scale == 10:
            old_disp = self._format_scaled(old_raw, 10, field.display_unit or "折")
            s_val = str(raw_value).strip()
            m_zhe = re.fullmatch(r"(\d+(?:\.\d)?)\s*折", s_val)
            if m_zhe:
                scaled = int((Decimal(m_zhe.group(1)) * Decimal(10)).to_integral_value())
                return scaled, old_disp, self._format_scaled(scaled, 10, "折"), None
            m_pct = re.fullmatch(r"(\d+)\s*%", s_val)
            if m_pct:
                scaled = int(m_pct.group(1))
                return scaled, old_disp, self._format_scaled(scaled, 10, "折"), None
            raise BusinessToolRequestError(
                f"字段「{shown_label}（{field.name}）」在接口中按十分比整数存储（如 8.5折=85，当前值：{old_disp}）；"
                "请传带明确单位的字符串，例如 '8.5折' 或 '85%'。"
            )

        # 4. Epoch-ms timestamps (LocalDateTime in Yudao Jackson PUT/POST deserialization always expects epoch ms)
        if field.date_kind == "epoch_ms":
            old_disp = old_raw.strip() if isinstance(old_raw, str) and old_raw.strip() else self._format_epoch_ms(old_raw)
            if type(raw_value) is int and raw_value > 100_000_000_000:
                return raw_value, old_disp, self._format_epoch_ms(raw_value), None
            ms, formatted = self._parse_epoch_ms(str(raw_value), shown_label=shown_label)
            return ms, old_disp, formatted, None

        if field.date_kind == "date":
            s_val = str(raw_value).strip()
            s_val = re.sub(r"[Tt\s]+00:00(?::00(?:\.0+)?)?$", "", s_val)
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s_val):
                raise BusinessToolRequestError(f"字段「{shown_label}」日期格式须为 YYYY-MM-DD。")
            try:
                datetime.strptime(s_val, "%Y-%m-%d")
            except ValueError as exc:
                raise BusinessToolRequestError(f"字段「{shown_label}」不是有效公历日期：{s_val}") from exc
            return s_val, "（空）" if old_raw in (None, "") else str(old_raw), s_val, None

        # 5. Ordinary scalar / primitive array types
        if field.kind == "boolean":
            b_val = _infer_boolean_intent(raw_value, _boolean_field_stems(field))
            if b_val is None:
                raise BusinessToolRequestError(f"字段「{shown_label}」需要布尔值（true/false 或明确肯定/否定词）。")
            return b_val, "（空）" if old_raw is None else str(old_raw), str(b_val), None

        if field.kind == "integer":
            if isinstance(raw_value, bool) or not re.fullmatch(r"-?\d+", str(raw_value).strip()):
                raise BusinessToolRequestError(f"字段「{shown_label}」需要整数。")
            iv = int(str(raw_value).strip())
            return iv, "（空）" if old_raw is None else str(old_raw), str(iv), None

        if field.kind == "number":
            if isinstance(raw_value, bool):
                raise BusinessToolRequestError(f"字段「{shown_label}」需要数值。")
            try:
                dec = Decimal(str(raw_value).strip())
            except (InvalidOperation, ValueError) as exc:
                raise BusinessToolRequestError(f"字段「{shown_label}」数值格式无效：{raw_value!r}") from exc
            fv = int(dec) if dec == dec.to_integral_value() else float(dec)
            return fv, "（空）" if old_raw is None else scalar_text(old_raw), scalar_text(dec), None

        if field.kind == "string_array":
            if not isinstance(raw_value, list):
                raise BusinessToolRequestError(f"字段「{shown_label}」需要字符串数组。")
            arr = []
            for elem in raw_value:
                if not isinstance(elem, str):
                    raise BusinessToolRequestError(f"字段「{shown_label}」元素须为字符串：{elem!r}")
                arr.append(elem)
            return arr, str(old_raw or []), str(arr), None

        if field.kind == "id_array":
            if not isinstance(raw_value, list):
                raise BusinessToolRequestError(f"字段「{shown_label}」需要数组。")
            sample = old_raw[0] if isinstance(old_raw, list) and old_raw else None
            if type(sample) is int or (raw_value and all(not isinstance(x, bool) and re.fullmatch(r"-?\d+", str(x).strip()) for x in raw_value)):
                try:
                    arr = [int(str(x).strip()) for x in raw_value if not isinstance(x, bool) and re.fullmatch(r"-?\d+", str(x).strip())]
                except (TypeError, ValueError) as exc:
                    raise BusinessToolRequestError(f"字段「{shown_label}」包含无效整数元素。") from exc
                if len(arr) != len(raw_value):
                    raise BusinessToolRequestError(f"字段「{shown_label}」要求全部为整数 ID：{raw_value!r}")
            else:
                arr = [str(x) for x in raw_value]
            return arr, str(old_raw or []), str(arr), None

        if not isinstance(raw_value, str):
            raise BusinessToolRequestError(f"字段「{shown_label}」需要字符串文本。")
        if field.max_length is not None and len(raw_value) > field.max_length:
            raise BusinessToolRequestError(f"字段「{shown_label}」长度超过上限 {field.max_length}。")
        old_disp = "（空）" if old_raw in (None, "") else str(old_raw)
        return raw_value, old_disp, raw_value if raw_value else "（空字符串）", None

    def encode_create_field(
        self,
        spec: CompiledCreateSpec,
        field: ConventionFieldSpec,
        raw_value,
        *,
        actor_id: str,
        resolved_fields: dict | None = None,
    ) -> tuple[object, str, dict | None]:
        extra_ctx: dict[str, object] = {}
        if resolved_fields:
            for ctx_key in (
                "accountSetId",
                "contractId",
                "customerId",
                "businessId",
                "parentId",
                "warehouseId",
                "supplierId",
                "spuId",
                "taskId",
                "projectId",
                "receiptId",
                "issueId",
                "noticeId",
                "salesId",
                "locationId",
                "workOrderId",
            ):
                if resolved_fields.get(ctx_key) is not None:
                    extra_ctx[ctx_key] = resolved_fields[ctx_key]
        api_val, _old, disp, binding = self.encode_field(
            spec,
            field,
            raw_value,
            {},
            allow_status_field=True,
            extra_query_ctx=extra_ctx or None,
        )
        return api_val, disp, binding

    def encode_create_default(
        self,
        spec: CompiledCreateSpec,
        field: ConventionFieldSpec,
        default_spec: CompiledFieldDefault,
        *,
        actor_id: str,
    ) -> tuple[object, str, dict | None]:
        if default_spec.kind == "actor":
            actor_int = int(actor_id) if str(actor_id).isdigit() else actor_id
            info = self.client.get("system/auth/get-permission-info") or {}
            nickname = str((info.get("user") or {}).get("nickname") or f"当前账号({actor_id})")
            return actor_int, f"{nickname}（ID={actor_id}）", None
        val = default_spec.value
        if field.enum_type:
            val_cmp = ("true" if val else "false") if isinstance(val, bool) else str(val)
            if field.enum_type.startswith("__java_enum__:"):
                enum_cls = field.enum_type.split(":", 1)[1]
                labels = self._enum_labels_for(enum_cls)
                lbl = labels.get(str(val), "")
                if not lbl and isinstance(val, bool):
                    lbl = next((v_lbl for k, v_lbl in labels.items() if str(k).strip().lower() == val_cmp), "")
                if field.kind == "integer" and re.fullmatch(r"-?\d+", str(val)):
                    code: object = int(val)
                elif field.kind == "boolean":
                    code = val if isinstance(val, bool) else val_cmp.lower() in {"true", "1"}
                else:
                    code = val
                return code, lbl or str(val), (
                    {"kind": "java_enum", "enum_cls": enum_cls, "label": lbl, "code": val_cmp if field.kind == "boolean" else code} if lbl else None
                )
            rows = self.client.get("system/dict-data/simple-list") or []
            if isinstance(rows, list):
                for r in rows:
                    if not isinstance(r, dict) or r.get("dictType") != field.enum_type:
                        continue
                    r_val = str(r.get("value") or "")
                    matched_def = r_val.strip().lower() == val_cmp if isinstance(val, bool) else r_val == str(val)
                    if matched_def:
                        lbl = str(r.get("label") or val).strip()
                        if field.kind == "integer" and re.fullmatch(r"-?\d+", str(val)):
                            code = int(val)
                        elif field.kind == "boolean":
                            code = val if isinstance(val, bool) else r_val.strip().lower() in {"true", "1"}
                        else:
                            code = val
                        return code, lbl, {"kind": "dict", "dict_type": field.enum_type, "label": lbl, "code": r_val if field.kind == "boolean" else code}
            lbl = self._dict_label_for(field.enum_type, val)
            return val, lbl if lbl != str(val) else str(val), None
        if field.unit_scale > 1 and isinstance(val, (int, float)) and not isinstance(val, bool) and val != 0:
            unit = field.display_unit or ("元" if field.unit_scale == 100 else "折")
            val = f"{val}{unit}"
        api_val, _old, disp, binding = self.encode_field(spec, field, val, {}, allow_status_field=True)
        return api_val, disp, binding

    def recheck_bindings(self, bindings: list[dict], *, actor_id: str) -> None:
        from web_operation_agent.business.errors import BusinessMutationRefusedError
        from .write_inputs import _area

        flat: list[dict] = []
        for b in bindings:
            if b.get("kind") == "batch":
                flat.extend(b.get("items") or ())
            else:
                flat.append(b)
        if not flat:
            return
        dict_rows = None
        for b in flat:
            kind = b.get("kind")
            if kind == "root":
                continue
            if kind == "self_actor":
                cur_uid = ((self.client.get("system/auth/get-permission-info") or {}).get("user") or {}).get("id")
                if str(cur_uid) != str(b.get("id")):
                    raise BusinessMutationRefusedError("actor changed after approval", reason="precondition_changed")
                continue
            if kind == "java_enum":
                labels = self._enum_labels_for(b["enum_cls"])
                if labels and str(labels.get(str(b["code"])) or "") != str(b["label"]):
                    raise BusinessMutationRefusedError("enum changed after approval", reason="precondition_changed")
                continue
            if kind == "dict":
                if dict_rows is None:
                    dict_rows = self.client.get("system/dict-data/simple-list")
                    if not isinstance(dict_rows, list):
                        raise BusinessMutationRefusedError("dictionary unavailable on dispatch", reason="precondition_changed")
                matches = [
                    r for r in dict_rows
                    if isinstance(r, dict) and r.get("dictType") == b["dict_type"] and r.get("label") == b["label"]
                ]
                b_code = b.get("code")
                b_cmp = ("true" if b_code else "false") if isinstance(b_code, bool) else str(b_code)
                if len(matches) != 1 or (
                    str(matches[0].get("value") or "").strip().lower() != b_cmp
                    if isinstance(b_code, bool)
                    else str(matches[0].get("value")) != b_cmp
                ):
                    raise BusinessMutationRefusedError("dictionary changed after approval", reason="precondition_changed")
            elif kind == "area":
                if _area(self.client, b["label"]) != b["code"]:
                    raise BusinessMutationRefusedError("region changed after approval", reason="precondition_changed")
            elif kind == "relation":
                qp = b.get("query_params") or {}
                try:
                    raw_rows = self.client.get(b["list_path"], **qp) if qp else self.client.get(b["list_path"])
                except YudaoReadRefused as exc:
                    raise BusinessMutationRefusedError(
                        "related record list unavailable on dispatch",
                        reason="precondition_changed",
                    ) from exc
                items = raw_rows if isinstance(raw_rows, list) else (raw_rows or {}).get("list") if isinstance(raw_rows, dict) else None
                name_keys = b.get("name_keys") or [b["name_key"]]
                expected_fields = b.get("expected_fields") or {}

                def _rel_row_matches(r: dict) -> bool:
                    if not isinstance(r, dict) or r.get("id") != b["id"]:
                        return False
                    if any(str(r.get(nk) or "").strip() == b["name"] for nk in name_keys):
                        return True
                    if expected_fields and all(r.get(fk) == fv for fk, fv in expected_fields.items()):
                        return True
                    if not any(r.get(nk) for nk in name_keys) and b["name"] == f"ID={b['id']}":
                        return True
                    return False

                matched = isinstance(items, list) and any(_rel_row_matches(r) for r in items)
                if not matched and isinstance(b.get("read_entity"), str) and b.get("read_entity"):
                    try:
                        rec = self.read_record(b["read_entity"], b["id"])
                    except (BusinessToolRequestError, BusinessToolUnavailableError, BusinessToolPermissionError):
                        rec = None
                    if isinstance(rec, dict) and _rel_row_matches(rec) and all(
                        str(rec[k]) == str(v)
                        for k, v in qp.items()
                        if k not in {"pageNo", "pageSize"} and k in rec and v is not None and rec[k] is not None
                    ):
                        matched = True
                if not matched:
                    raise BusinessMutationRefusedError("related record changed after approval", reason="precondition_changed")
                verify_get_path = b.get("verify_get_path")
                if isinstance(verify_get_path, str) and verify_get_path:
                    try:
                        detail = self.client.get(verify_get_path, id=b["id"])
                    except YudaoReadRefused as exc:
                        raise BusinessMutationRefusedError(
                            "related CRM record is no longer accessible after approval",
                            reason="precondition_changed",
                        ) from exc
                    if not isinstance(detail, dict):
                        raise BusinessMutationRefusedError(
                            "related CRM record is no longer accessible after approval",
                            reason="precondition_changed",
                        )

    def validate_create_payload(
        self,
        spec: CompiledCreateSpec,
        payload: dict,
        *,
        bindings: list[dict] | None = None,
        actor_id: str = "",
    ) -> None:
        policy_turn, _knowledge = _active_turn_and_knowledge()
        rejected_fks = policy_turn.get("_rejected_fk_entities") if isinstance(policy_turn, MutableMapping) else None
        if isinstance(rejected_fks, (set, frozenset, list, tuple)) and rejected_fks:
            for f_spec in spec.fields:
                if f_spec.reference_entity in rejected_fks and f_spec.name not in payload:
                    raise BusinessToolRequestError(
                        f"本轮前一次提交已指定关联字段「{f_spec.label or f_spec.name}」但因无权限或业务冲突未通过，"
                        "禁止在同一轮静默省略该关联字段强行新建；请向用户如实说明原因或用 need_input 请用户确认。"
                    )

        paths = (self._docs() or {}).get("paths") or {}
        if spec.entity == "crm/receivable":
            contract_id = payload.get("contractId")
            if contract_id is not None and "/admin-api/crm/contract/get" in paths:
                try:
                    contract = self.client.get("crm/contract/get", id=contract_id)
                except YudaoReadRefused as exc:
                    raise BusinessToolRequestError(f"无法核验关联合同（ID={contract_id}）：code={exc.code}") from exc
                if isinstance(contract, dict):
                    audit_status = contract.get("auditStatus")
                    if audit_status is not None and int(audit_status) != 20:
                        raise BusinessToolRequestError(
                            f"关联合同（ID={contract_id}）当前未审核通过（auditStatus={audit_status}），不能登记回款。"
                        )
                    total_price = contract.get("totalPrice")
                    req_price = payload.get("price")
                    if total_price is not None and req_price is not None and "/admin-api/crm/receivable/page" in paths:
                        try:
                            recv_page = self.client.get(
                                "crm/receivable/page",
                                contractId=contract_id,
                                pageNo=1,
                                pageSize=100,
                            )
                        except YudaoReadRefused:
                            recv_page = None
                        if isinstance(recv_page, dict) and isinstance(recv_page.get("list"), list):
                            total_rows = recv_page.get("total")
                            rows = recv_page["list"]
                            if isinstance(total_rows, int) and total_rows <= len(rows):
                                try:
                                    used_sum = sum(
                                        (
                                            Decimal(str(r["price"]))
                                            for r in rows
                                            if isinstance(r, dict)
                                            and r.get("price") is not None
                                            and r.get("auditStatus") in (10, 20)
                                        ),
                                        Decimal(0),
                                    )
                                    remaining = Decimal(str(total_price)) - used_sum
                                    if Decimal(str(req_price)) > remaining:
                                        raise BusinessToolRequestError(
                                            f"回款金额（{req_price}）超过关联合同剩余可回款金额（{scalar_text(remaining)}），"
                                            "请核对合同金额与已登记回款后向用户确认。"
                                        )
                                except (InvalidOperation, ValueError):
                                    pass
            plan_id = payload.get("planId")
            if plan_id is not None and "/admin-api/crm/receivable-plan/get" in paths:
                try:
                    plan = self.client.get("crm/receivable-plan/get", id=plan_id)
                except YudaoReadRefused as exc:
                    if exc.permission_denied or exc.code in (401, 403, _CRM_PERMISSION_DENIED_CODE):
                        if isinstance(policy_turn, MutableMapping):
                            policy_turn.setdefault("_rejected_fk_entities", set()).add("crm/receivable-plan")
                    raise BusinessToolRequestError(
                        f"无法读取所选回款计划（ID={plan_id}，code={exc.code}），不能绑定该计划。"
                    ) from exc
                if isinstance(plan, dict):
                    if (
                        plan.get("contractId") is not None
                        and contract_id is not None
                        and str(plan["contractId"]) != str(contract_id)
                    ):
                        raise BusinessToolRequestError("所选回款计划不属于当前关联合同。")
                    if plan.get("receivableId") not in (None, "", 0):
                        if isinstance(policy_turn, MutableMapping):
                            policy_turn.setdefault("_rejected_fk_entities", set()).add("crm/receivable-plan")
                        raise BusinessToolRequestError(
                            f"所选回款计划（ID={plan_id}）已关联回款（receivableId={plan['receivableId']}），"
                            "不能重复使用；禁止擅自改绑其他期次或静默省略 planId，请如实说明或用 need_input 请用户确认。"
                        )
        elif spec.entity == "hrm/employee":
            if payload.get("type") == 2 and payload.get("status") is None:
                raise BusinessToolRequestError("非正式员工新建时必须指定员工状态（status，如实习/兼职/顾问等）。")
            if "/admin-api/hrm/employee/page" in paths:
                mobile = str(payload.get("mobile") or "").strip()
                if mobile:
                    try:
                        res = self.client.get("hrm/employee/page", mobile=mobile, pageNo=1, pageSize=10)
                    except YudaoReadRefused:
                        res = None
                    if isinstance(res, dict) and isinstance(res.get("list"), list):
                        if any(isinstance(r, dict) and str(r.get("mobile") or "").strip() == mobile for r in res["list"]):
                            raise BusinessToolRequestError(f"手机号「{mobile}」已存在对应员工档案，不能重复新建。")
                job_no = str(payload.get("jobNumber") or "").strip()
                if job_no:
                    try:
                        res = self.client.get("hrm/employee/page", jobNumber=job_no, pageNo=1, pageSize=10)
                    except YudaoReadRefused:
                        res = None
                    if isinstance(res, dict) and isinstance(res.get("list"), list):
                        if any(isinstance(r, dict) and str(r.get("jobNumber") or "").strip() == job_no for r in res["list"]):
                            raise BusinessToolRequestError(f"工号「{job_no}」已存在对应员工档案，不能重复新建。")

    def visible_create_fields(
        self,
        spec: CompiledCreateSpec,
        resolved_fields: dict,
        *,
        actor_id: str = "",
    ) -> frozenset[str] | None:
        if spec.entity == "hrm/employee":
            paths = (self._docs() or {}).get("paths") or {}
            entry_status = resolved_fields.get("entryStatus")
            if entry_status is not None and "/admin-api/hrm/employee/config/create-field/list" in paths:
                try:
                    rows = self.client.get("hrm/employee/config/create-field/list", entryStatus=entry_status)
                except YudaoReadRefused as exc:
                    if exc.read_failed:
                        raise BusinessToolUnavailableError("员工新建字段显隐配置接口当前不可用。") from exc
                    raise BusinessToolRequestError(f"无法读取员工新建字段显隐配置（code={exc.code}）。") from exc
                if isinstance(rows, list) and rows:
                    cfg_names = {str(r["name"]) for r in rows if isinstance(r, dict) and r.get("name")}
                    vis_names = {
                        str(r["name"])
                        for r in rows
                        if isinstance(r, dict) and r.get("name") and r.get("visible") is True
                    }
                    allowed = vis_names | ({f.name for f in spec.fields} - cfg_names) | {"candidateId"}
                    if resolved_fields.get("candidateId") is not None:
                        allowed.add("channelId")
                    return frozenset(allowed)
        return None

    def encode_preserved_field(self, spec, field: ConventionFieldSpec, raw_value):
        if field.date_kind == "epoch_ms" and isinstance(raw_value, str) and raw_value.strip():
            ms, _ = self._parse_epoch_ms(raw_value, shown_label=field.label or field.name)
            return ms
        return raw_value

    def matches_readback_value(self, spec, field: ConventionFieldSpec, readback_value, expected_api_value) -> bool:
        if field.date_kind == "epoch_ms" and type(expected_api_value) is int and isinstance(readback_value, str):
            return readback_value.strip() == self._format_epoch_ms(expected_api_value)
        return _values_equal(readback_value, expected_api_value, kind=field.kind)

    def dispatch_create(self, spec: CompiledCreateSpec, payload: dict):
        if spec.entity == "hrm/employee":
            from web_operation_agent.business.errors import BusinessMutationRefusedError

            try:
                vis = self.visible_create_fields(spec, payload)
            except BusinessToolRequestError as exc:
                raise BusinessMutationRefusedError(
                    "employee visible field config changed after approval",
                    reason="precondition_changed",
                ) from exc
            if vis is not None and any(
                k != "id" and v is not None and v != "" and k not in vis
                for k, v in payload.items()
            ):
                raise BusinessMutationRefusedError(
                    "employee visible field config changed after approval",
                    reason="precondition_changed",
                )
        res = self.client.write_once("POST", f"{spec.entity}/create", body=payload, operation="create_record")
        if isinstance(res, dict):
            return res.get("id", res.get("data"))
        return res

    def read_created_record(self, spec: CompiledCreateSpec, created_id, payload: dict) -> dict | None:
        comp = {"accountSetId": payload["accountSetId"]} if payload.get("accountSetId") is not None else None
        if comp and created_id is not None:
            self._composite_hints[(spec.entity, str(created_id))] = dict(comp)
        return self.read_record(spec.entity, created_id, spec=spec, composite_id=comp)

    def derive_child_inherent_fields(
        self,
        spec: CompiledCreateSpec,
        col_spec,
        line_payload: dict,
        line_bindings: list[dict],
        *,
        actor_id: str = "",
    ) -> list[tuple[str, object, str, dict | None]]:
        """Derive non-free-choice master-data attributes from bound child FKs."""
        del line_bindings, actor_id
        out: list[tuple[str, object, str, dict | None]] = []
        pid = line_payload.get("productId")
        if spec.entity.startswith("erp/") and pid is not None:
            need_unit = any(
                col_spec.resolve_field(cand) is not None and cand not in line_payload
                for cand in ("productUnitId", "unitId")
            )
            if need_unit:
                rec = None
                try:
                    rec = self.read_record("erp/product", pid)
                except (BusinessToolRequestError, BusinessToolUnavailableError):
                    rec = None
                if not isinstance(rec, dict) or rec.get("unitId") is None:
                    try:
                        _, _, rows, _ = self._list_ref_rows("erp/product")
                        rec = next((r for r in rows if str(r.get("id")) == str(pid)), rec)
                    except (BusinessToolRequestError, BusinessToolUnavailableError):
                        pass
                if isinstance(rec, dict) and rec.get("unitId") is not None:
                    uid = int(rec["unitId"])
                    unit_name = str(rec.get("unitName") or "").strip()
                    u_binding: dict | None = None
                    try:
                        lp, nk, urows, qp = self._list_ref_rows("erp/product-unit")
                        matched = next((r for r in urows if r.get("id") == uid), None)
                        if isinstance(matched, dict):
                            u_name = str(matched.get("name") or unit_name).strip()
                            if u_name:
                                unit_name = u_name
                                u_binding = {
                                    "kind": "relation",
                                    "list_path": lp,
                                    "query_params": qp,
                                    "name_keys": list(nk),
                                    "name_key": "name",
                                    "id": uid,
                                    "name": unit_name,
                                }
                    except (BusinessToolRequestError, BusinessToolUnavailableError):
                        pass
                    disp = f"{unit_name}（ID={uid}）" if unit_name else f"ID={uid}"
                    for cand in ("productUnitId", "unitId"):
                        if col_spec.resolve_field(cand) is not None and cand not in line_payload:
                            out.append((cand, uid, disp, dict(u_binding) if u_binding else None))
        elif spec.entity == "crm/contract" and pid is not None and "productPrice" not in line_payload:
            pp_field = col_spec.resolve_field("productPrice")
            if pp_field is not None:
                rec = None
                try:
                    rec = self.read_record("crm/product", pid)
                except (BusinessToolRequestError, BusinessToolUnavailableError):
                    rec = None
                if not isinstance(rec, dict) or rec.get("price") is None:
                    try:
                        _, _, rows, _ = self._list_ref_rows("crm/product")
                        rec = next((r for r in rows if str(r.get("id")) == str(pid)), rec)
                    except (BusinessToolRequestError, BusinessToolUnavailableError):
                        pass
                if isinstance(rec, dict) and rec.get("price") is not None:
                    raw_price = rec["price"]
                    if pp_field.unit_scale == 100 and isinstance(raw_price, (int, float)) and not isinstance(raw_price, bool):
                        api_p = int(raw_price)
                        disp_p = self._format_scaled(api_p, 100, "元")
                    else:
                        api_p = raw_price
                        disp_p = str(raw_price)
                    out.append(("productPrice", api_p, disp_p, None))
        return out

    def dispatch_update(self, spec: ConventionUpdateSpec, record_id, payload: dict) -> None:
        self._require_crm_write_if_needed(spec.entity, record_id)
        self.client.write_once("PUT", f"{spec.entity}/update", body=payload, operation="update_record")

    def read_aggregate_record(self, spec: CompiledAggregateUpdateSpec, record_id, *, composite_id: dict | None = None) -> dict | None:
        return self.read_record(spec.entity, record_id, spec=spec, composite_id=composite_id)

    def dispatch_aggregate_update(self, spec: CompiledAggregateUpdateSpec, record_id, payload: dict, *, current_record: dict):
        self._require_crm_write_if_needed(spec.entity, record_id)
        body = dict(payload)
        if spec.readback_strategy == "change_record_id":
            if body.get("recordType") == 2:
                if body.get("changeReason") is None:
                    body["changeReason"] = 8
                # Guard stale historical salary-set effectTime when user didn't pass an explicit future effectTime
                today_ms = int(datetime.now(self._zone()).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
                cur_eff = body.get("effectTime")
                cur_ms = cur_eff
                if isinstance(cur_eff, str) and cur_eff.strip():
                    cur_ms, _ = self._parse_epoch_ms(cur_eff, shown_label="生效时间")
                orig_eff = current_record.get("effectTime")
                if cur_ms is None or (cur_eff == orig_eff and type(cur_ms) is int and cur_ms < today_ms):
                    body["effectTime"] = today_ms
            return self.client.write_once(
                "PUT", f"{spec.entity}/update", body=body, operation="update_record", expect_result="id",
            )
        return self.client.write_once("PUT", f"{spec.entity}/update", body=body, operation="update_record")

    def read_aggregate_after_update(
        self,
        spec: CompiledAggregateUpdateSpec,
        record_id,
        dispatch_result,
        payload: dict,
        *,
        composite_id: dict | None = None,
    ) -> dict | None:
        if spec.readback_strategy == "change_record_id" and type(dispatch_result) is int:
            info = self.read_record(spec.entity, record_id, spec=spec)
            change_rec = self.client.get("hrm/salary/change-record/get", id=dispatch_result)
            if isinstance(info, dict) and isinstance(change_rec, dict):
                merged = dict(info)
                for key in ("salaryOptions", "probationSalaryOptions", "changeReason", "effectTime", "remark", "recordType"):
                    if key in change_rec and change_rec[key] is not None:
                        merged[key] = change_rec[key]
                return merged
            return info if isinstance(info, dict) else (change_rec if isinstance(change_rec, dict) else None)
        return self.read_record(spec.entity, record_id, spec=spec, composite_id=composite_id)

    def format_change_record_reference(
        self,
        spec: CompiledAggregateUpdateSpec,
        record_id,
        dispatch_result,
        payload: dict,
        after: dict,
        *,
        reference: str,
    ) -> str:
        if spec.entity == "hrm/salary/employee-info":
            return (
                f"{reference}（已生成并回读核实调薪记录 hrm/salary/change-record ID={dispatch_result}；"
                "若生效日期晚于今日，hrm/salary/employee-info 当前档案在到期前保持原薪资，"
                f"调薪明细与调后薪资可经 GET /admin-api/hrm/salary/change-record/get?id={dispatch_result} 核实）"
            )
        return f"{reference}（变更记录ID={dispatch_result}）"

    def dispatch_status(self, spec: TwoStateStatusSpec, record_id, status_code) -> None:
        action_path = spec.action_path or f"{spec.entity}/update-status"
        id_param = spec.id_param or "id"
        status_param = spec.status_param or "status"
        if spec.second_action_path and status_code == spec.states[1][1]:
            action_path = spec.second_action_path
            if spec.param_mode == "query":
                self.client.write_once("PUT", action_path, body={}, params={id_param: record_id}, operation="toggle_record_status")
            else:
                self.client.write_once("PUT", action_path, body={id_param: record_id}, operation="toggle_record_status")
            return
        if spec.param_mode == "query":
            self.client.write_once(
                "PUT", action_path, body={}, params={id_param: record_id, status_param: status_code}, operation="toggle_record_status",
            )
            return
        body: dict[str, object] = {id_param: record_id, status_param: status_code}
        docs = self._docs()
        put_op = (((docs.get("paths") or {}).get(f"/admin-api/{action_path}") or {}).get("put") or {})
        req_schema = self._deref(
            (((put_op.get("requestBody") or {}).get("content") or {}).get("application/json") or {}).get("schema") or {},
            (docs.get("components") or {}).get("schemas") or {},
        )
        req_props = [
            f for f in (req_schema.get("required") or ())
            if isinstance(f, str) and f not in {id_param, status_param}
        ]
        if req_props:
            cur = self.read_record(spec.entity, record_id, spec=spec)
            if isinstance(cur, dict):
                for rp in req_props:
                    if cur.get(rp) is not None:
                        body[rp] = cur[rp]
        self.client.write_once("PUT", action_path, body=body, operation="toggle_record_status")

    def resolve_relation_items(self, spec: CompiledRelationSpec, items: list[str]) -> tuple[list, list[str], list[dict]]:
        return self.resolve_relation_items_for_record(spec, items)

    def resolve_relation_items_for_record(
        self,
        spec: CompiledRelationSpec,
        items: list[str],
        *,
        target_record: dict | None = None,
    ) -> tuple[list, list[str], list[dict]]:
        ids: list = []
        labels: list[str] = []
        bindings: list[dict] = []
        allow_root = spec.entity == "oa/file-node" and spec.items_param == "parentId"
        query_ctx: dict[str, object] | None = None
        if isinstance(target_record, dict):
            try:
                list_path, _ = self._ref_endpoint_for(spec.target_entity)
            except BusinessToolRequestError:
                list_path = ""
            if list_path:
                paths = (self._docs() or {}).get("paths") or {}
                list_op = ((paths.get(f"/admin-api/{list_path}") or {}).get("get") or {})
                ctx: dict[str, object] = {}
                for p in list_op.get("parameters") or ():
                    if (
                        isinstance(p, dict)
                        and p.get("in") == "query"
                        and p.get("required") is True
                        and p.get("name") not in {"pageNo", "pageSize"}
                        and target_record.get(p["name"]) is not None
                    ):
                        ctx[p["name"]] = target_record[p["name"]]
                if ctx:
                    query_ctx = ctx
        for tok in items:
            rid, rlabel, b = self._resolve_single_ref(
                spec.target_entity,
                tok,
                allow_root=allow_root,
                query_ctx=query_ctx,
            )
            if rid in ids:
                raise BusinessToolRequestError(f"关联「{spec.relation_label}」包含重复项：{rlabel}")
            ids.append(rid)
            labels.append(rlabel)
            bindings.append(b)
        return ids, labels, bindings

    def read_relation_ids(self, spec: CompiledRelationSpec, target_id) -> list:
        qkey = spec.target_id_param or spec.target_param or "id"
        res = self.client.get(spec.read_path, **{qkey: target_id})
        if isinstance(res, list):
            return [x for x in res if x is not None]
        if isinstance(res, dict) and spec.read_field:
            val = res.get(spec.read_field)
            if spec.single_value:
                return [val] if val is not None else []
            return [x for x in (val or ()) if x is not None] if isinstance(val, (list, tuple, set)) else []
        return []

    def relation_labels_for_ids(self, spec: CompiledRelationSpec, ids: list) -> list[str]:
        if not ids:
            return []
        try:
            _lp, name_keys, rows, _qp = self._list_ref_rows(spec.target_entity)
        except Exception:
            return [str(x) for x in ids]
        by_id = {str(r["id"]): next((str(r[k]).strip() for k in name_keys if r.get(k)), str(r["id"])) for r in rows}
        return [by_id.get(str(x), str(x)) for x in ids]

    def dispatch_relation(self, spec: CompiledRelationSpec, target_id, item_ids: list) -> None:
        val = (item_ids[0] if item_ids else None) if spec.single_value else list(item_ids)
        payload = {spec.target_param: target_id, spec.items_param: val}
        kwargs = {"expect_result": "bool"} if spec.http_method == "POST" else {}
        if spec.param_mode == "query":
            self.client.write_once(spec.http_method, spec.action_path, body={}, params=payload, operation="assign_record_relations", **kwargs)
        else:
            self.client.write_once(spec.http_method, spec.action_path, body=payload, operation="assign_record_relations", **kwargs)

    def invalidate_reads(self, entities: frozenset[str]) -> None:
        self.goal_data.invalidate_reads(entities)

    def check_create_intent_alignment(self, entity: str, texts: tuple[str, ...]) -> None:
        check_unrequested_prerequisite_create(entity, texts)

    def actor_provenance_tokens(self) -> tuple[str, ...]:
        tokens: list[str] = ["当前账号", "当前用户", "本人"]
        _policy_turn, knowledge = _active_turn_and_knowledge()
        if knowledge is not None:
            uname = str(getattr(knowledge, "user_name", "") or "").strip()
            if uname:
                tokens.append(uname)
        try:
            info = self.client.get("system/auth/get-permission-info") or {}
        except Exception:
            info = {}
        user = info.get("user") if isinstance(info, dict) else None
        if isinstance(user, dict):
            for key in ("nickname", "username"):
                val = str(user.get(key) or "").strip()
                if val:
                    tokens.append(val)
        return tuple(dict.fromkeys(tokens))

    def actor_reference_entities(self) -> tuple[str, ...]:
        return ("system/user", "hrm/employee")

    def session_anchor_dates(self) -> tuple[str, ...]:
        scope = current_turn_read_scope()
        turn_ctx = scope.get("turn_context") if isinstance(scope, dict) else None
        knowledge = scope.get("knowledge") if isinstance(scope, dict) else None
        today_str = (
            str(getattr(turn_ctx, "today", "") or "").strip()
            or str(getattr(knowledge, "session_today", "") or "").strip()
            or str(getattr(self.goal_data, "today", "") or "").strip()
            or datetime.now(self._zone()).strftime("%Y-%m-%d")
        )
        out: list[str] = [today_str]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", today_str):
            out.append(f"{today_str} 00:00:00")
            try:
                dt = datetime.strptime(f"{today_str} 00:00:00", "%Y-%m-%d %H:%M:%S").replace(tzinfo=self._zone())
                out.append(str(int(dt.timestamp() * 1000)))
            except ValueError:
                pass
        return tuple(dict.fromkeys(out))

    def enum_provenance_tokens(self, f_spec: ConventionFieldSpec, raw_val) -> tuple[str, ...]:
        dict_type = str(getattr(f_spec, "enum_type", "") or "").strip()
        if not dict_type or raw_val is None:
            return ()
        s_val = str(raw_val).strip()
        if not s_val:
            return ()
        tokens: list[str] = []

        def _append_label_variants(lbl_tok: str) -> None:
            if not lbl_tok:
                return
            tokens.append(lbl_tok)
            folded = _fold_dict_label(lbl_tok)
            if folded:
                tokens.append(folded)
            elided = _ELIDE_ZHI_RE.sub(r"\1", lbl_tok)
            if elided:
                tokens.append(elided)

        if dict_type.startswith("__java_enum__:"):
            labels = self._enum_labels_for(dict_type.split(":", 1)[1])
            by_label = [(str(k).strip(), str(lbl).strip()) for k, lbl in labels.items() if str(lbl).strip() == s_val]
            if not by_label:
                s_fold = _fold_dict_label(s_val)
                by_label = [(str(k).strip(), str(lbl).strip()) for k, lbl in labels.items() if _fold_dict_label(lbl) == s_fold]
            matches = by_label or [
                (str(k).strip(), str(lbl).strip()) for k, lbl in labels.items() if str(k).strip() == s_val
            ]
            if len(matches) == 1:
                if matches[0][0]:
                    tokens.append(matches[0][0])
                _append_label_variants(matches[0][1])
            return tuple(dict.fromkeys(tokens))
        check_label = (
            {"启用": "开启", "正常": "开启", "停用": "关闭", "禁用": "关闭"}.get(s_val, s_val)
            if dict_type == "common_status"
            else s_val
        )
        try:
            rows = self.client.get("system/dict-data/simple-list") or []
        except Exception:
            rows = []
        if isinstance(rows, list):
            choices = [r for r in rows if isinstance(r, dict) and r.get("dictType") == dict_type]
            exact = [r for r in choices if str(r.get("label") or "").strip() == check_label]
            if not exact:
                chk_fold = _fold_dict_label(check_label)
                exact = [r for r in choices if _fold_dict_label(r.get("label")) == chk_fold]
            if not exact:
                exact = [r for r in choices if str(r.get("value") or "").strip() == s_val]
            if len(exact) == 1:
                val_tok = str(exact[0].get("value") or "").strip()
                lbl_tok = str(exact[0].get("label") or "").strip()
                if val_tok:
                    tokens.append(val_tok)
                _append_label_variants(lbl_tok)
        return tuple(dict.fromkeys(tokens))

    def reference_provenance_variants(self, f_spec: ConventionFieldSpec, raw_token: str) -> tuple[str, ...]:
        """Generate generic hierarchical/administrative label variants for FK provenance checking."""
        ref_ent = str(getattr(f_spec, "reference_entity", "") or "")
        if not ref_ent or not isinstance(raw_token, str):
            return ()
        cleaned = raw_token.strip()
        if not cleaned:
            return ()
        paths = (self._docs() or {}).get("paths") or {}
        is_hier = (
            "/" in cleaned
            or f"/admin-api/{ref_ent}/tree" in paths
            or bool(re.search(r"area|region|district", ref_ent + " " + getattr(f_spec, "name", ""), re.I))
        )
        if not is_hier:
            return ()
        variants: list[str] = [cleaned]
        norm = _normalize_area_label(cleaned)
        if norm and norm not in variants:
            variants.append(norm)
        rev_aliases = {full: short for short, full in _PROVINCE_ALIASES.items()}
        for part in [p.strip() for p in re.split(r"[/\s]+", cleaned) if p.strip()]:
            if part not in variants:
                variants.append(part)
            stripped = re.sub(r"(?:省|市|区|县|自治区|特别行政区)$", "", part).strip()
            if stripped and stripped not in variants:
                variants.append(stripped)
            if part in _PROVINCE_ALIASES:
                variants.append(_PROVINCE_ALIASES[part])
            if part in rev_aliases:
                variants.append(rev_aliases[part])
        if "/" in cleaned:
            leaf = cleaned.rsplit("/", 1)[-1].strip()
            if leaf:
                variants.append(leaf)
        return tuple(dict.fromkeys(v for v in variants if v))

    def _query_companion_list_readback(
        self,
        rb_ent: str,
        rb_qfield: str,
        record_id,
        paths: dict,
    ) -> tuple[str, list[dict], int | None, object | None]:
        if rb_ent.startswith("get-property:"):
            prop_ent = rb_ent.split(":", 1)[1].strip()
            full_p = f"/admin-api/{prop_ent}/get-property"
            if full_p not in paths or "get" not in (paths.get(full_p) or {}):
                return ("no_endpoint", [], None, None)
            param_k = rb_qfield or "id"
            try:
                raw = self.client.get(f"{prop_ent}/get-property", **{param_k: record_id})
            except YudaoReadRefused as exc:
                if exc.permission_denied or exc.code in (401, 403, _CRM_PERMISSION_DENIED_CODE):
                    return ("denied", [], None, exc)
                return ("error", [], None, exc)
            if isinstance(raw, dict):
                rows: list[dict] = []
                for key_cand in ("pages", "items", "lines", "details", "list"):
                    val = raw.get(key_cand)
                    if isinstance(val, list):
                        rows = [r for r in val if isinstance(r, dict)]
                        break
                if not rows:
                    for val in raw.values():
                        if isinstance(val, list):
                            rows = [r for r in val if isinstance(r, dict)]
                            break
                return ("ok", rows, len(rows), None)
            return ("error", [], None, None)

        ep_path = ""
        for full_p, p_item in paths.items():
            if not full_p.startswith(f"/admin-api/{rb_ent}/") or "get" not in (p_item or {}):
                continue
            rel = full_p[len("/admin-api/"):]
            leaf = rel.rsplit("/", 1)[-1]
            if leaf not in {"list", "simple-list", "page"} and not leaf.startswith("list-by-"):
                continue
            q_params = {
                p.get("name")
                for p in ((p_item["get"].get("parameters") or ()))
                if isinstance(p, dict) and p.get("in") == "query"
            }
            if not rb_qfield or rb_qfield in q_params:
                ep_path = rel
                if leaf != "page":
                    break
        if not ep_path:
            for cand in (f"{rb_ent}/list", f"{rb_ent}/simple-list", f"{rb_ent}/page"):
                if f"/admin-api/{cand}" in paths:
                    ep_path = cand
                    break
        if not ep_path:
            return ("no_endpoint", [], None, None)

        qargs: dict[str, object] = {}
        if rb_qfield:
            qargs[rb_qfield] = record_id
        if ep_path.endswith("/page"):
            qargs.update({"pageNo": 1, "pageSize": 50})
        try:
            raw = self.client.get(ep_path, **qargs)
        except YudaoReadRefused as exc:
            if exc.permission_denied or exc.code in (401, 403, _CRM_PERMISSION_DENIED_CODE):
                return ("denied", [], None, exc)
            return ("error", [], None, exc)
        if isinstance(raw, list):
            rows = [r for r in raw if isinstance(r, dict)]
            return ("ok", rows, len(rows), None)
        if isinstance(raw, dict) and isinstance(raw.get("list"), list):
            rows = [r for r in raw["list"] if isinstance(r, dict)]
            tot = raw.get("total")
            return ("ok", rows, tot if isinstance(tot, int) else len(rows), None)
        return ("error", [], None, None)

    def count_companion_rows(
        self,
        spec,
        record_id,
        payload: dict,
        *,
        before_record: dict | None,
        side_effect: dict,
        changed: dict | None = None,
    ) -> int | None:
        """Read live pre-dispatch child row count under the current actor (fail closed -> None)."""
        del changed
        if not isinstance(side_effect, dict):
            return None
        mode = str(side_effect.get("trigger_mode") or "always")
        t_fields = tuple(side_effect.get("trigger_fields") or ())
        if mode == "on_remove" and t_fields and isinstance(before_record, dict) and hasattr(spec, "resolve_field"):
            from web_operation_agent.business.convention_writes import _MISSING, extract_projected_field_value

            removed_total = 0
            checked_proj = False
            for tf in t_fields:
                f_sp = spec.resolve_field(tf)
                if f_sp is not None and f_sp.readback_projection:
                    checked_proj = True
                    b_val = extract_projected_field_value(self, spec, f_sp, before_record)
                elif tf in before_record and isinstance(before_record.get(tf), (list, tuple, set)):
                    checked_proj = True
                    b_val = before_record[tf]
                else:
                    continue
                b_ids = {str(x) for x in (b_val if b_val is not _MISSING and isinstance(b_val, (list, tuple, set)) else ())}
                a_val = payload.get(tf) if isinstance(payload, dict) else ()
                a_ids = {str(x) for x in (a_val if isinstance(a_val, (list, tuple, set)) else ())}
                removed_total += len(b_ids - a_ids)
            if checked_proj:
                return removed_total

        rb_ent = str(side_effect.get("readback_entity") or "").strip()
        rb_qfield = str(side_effect.get("readback_query_field") or "").strip()
        if not rb_ent or not rb_qfield or rb_qfield.startswith("payload:"):
            return None
        paths = (self._docs() or {}).get("paths") or {}
        status, rows, total, _exc = self._query_companion_list_readback(rb_ent, rb_qfield, record_id, paths)
        if status != "ok":
            return None
        if isinstance(total, int) and total >= 0:
            return total
        return len(rows)

    def verify_companion_readback(
        self,
        spec,
        record_id,
        payload: dict,
        *,
        before_record: dict | None,
        after_record: dict,
        side_effects: list[dict] | tuple,
    ) -> list[dict]:
        del before_record, after_record
        paths = (self._docs() or {}).get("paths") or {}
        results: list[dict] = []
        for se in side_effects or ():
            if not isinstance(se, dict):
                results.append({"effect": "companion_write", "target": str(se), "verified": False, "note": "写后未核验（无同账号回读接口）"})
                continue
            if se.get("triggered") is False:
                results.append({
                    "effect": "companion_write",
                    "target": str(se.get("target") or ""),
                    "verified": True,
                    "not_triggered": True,
                    "note": "本次未触发该伴生条件，未执行",
                })
                continue
            target = str(se.get("target") or "")
            rb_ent = str(se.get("readback_entity") or "").strip()
            rb_qfield = str(se.get("readback_query_field") or "").strip()
            expect_field = str(se.get("readback_expect_field") or "").strip()
            cond = str(se.get("condition") or "").strip()
            action = str(se.get("action") or "")
            if not rb_ent or not rb_qfield:
                results.append({"effect": "companion_write", "target": target, "verified": False, "note": "写后未核验（无同账号回读接口）"})
                continue
            if rb_qfield.startswith("payload:"):
                p_key = rb_qfield.split(":", 1)[1]
                fk_val = payload.get(p_key)
                if fk_val in (None, ""):
                    results.append({
                        "effect": "companion_write",
                        "target": target,
                        "verified": True,
                        "not_triggered": True,
                        "note": f"未传 {p_key}，未触发该伴生写入",
                    })
                    continue
                try:
                    comp_rec = self.read_record(rb_ent, fk_val)
                except (BusinessToolRequestError, BusinessToolPermissionError, BusinessToolUnavailableError):
                    results.append({"effect": "companion_write", "target": target, "verified": False, "note": "写后未核验（无同账号回读权限）"})
                    continue
                if not isinstance(comp_rec, dict) or str(comp_rec.get("id")) != str(fk_val):
                    raise BusinessMutationIndeterminate(
                        f"伴生写入目标 {target}（{rb_ent} ID={fk_val}）写后同账号回读失败",
                        phase="postcondition",
                        reconciliation={"entity": getattr(spec, "entity", ""), "companion_entity": rb_ent, "id": fk_val},
                    )
                if expect_field:
                    if str(comp_rec.get(expect_field)) != str(record_id):
                        raise BusinessMutationIndeterminate(
                            f"伴生写入目标 {target}（{expect_field}）写后回读不一致",
                            phase="postcondition",
                            reconciliation={"entity": rb_ent, "id": fk_val, f"expected_{expect_field}": record_id},
                        )
                results.append({"effect": "companion_write", "target": target, "verified": True, "note": f"已同账号回读核验 {rb_ent}#{fk_val}"})
                continue

            status, rows, total, exc = self._query_companion_list_readback(rb_ent, rb_qfield, record_id, paths)
            if status == "no_endpoint":
                results.append({"effect": "companion_write", "target": target, "verified": False, "note": "写后未核验（无同账号回读接口）"})
                continue
            if status == "denied":
                results.append({"effect": "companion_write", "target": target, "verified": False, "note": "写后未核验（同账号无读取权限）"})
                continue
            if status == "error":
                raise BusinessMutationIndeterminate(
                    f"伴生写入目标 {target}（{rb_ent}）写后同账号回读失败（{getattr(exc, 'code', type(exc).__name__ if exc else 'error')}）",
                    phase="postcondition",
                    reconciliation={"entity": rb_ent, rb_qfield: record_id},
                )
            if expect_field:
                matched = [r for r in rows if r.get(expect_field) is not None and str(r.get(expect_field)) == str(record_id)]
            else:
                matched = rows
            if matched:
                cnt = total if (not expect_field and isinstance(total, int) and total >= len(matched)) else len(matched)
                results.append({"effect": "companion_write", "target": target, "verified": True, "note": f"已同账号回读 {rb_ent}（{cnt} 条）"})
                continue

            is_uncond_insert = (
                not cond
                and ("新增" in action or "insert" in action.lower())
                and not se.get("destructive_delete")
                and not expect_field
            )
            if is_uncond_insert:
                raise BusinessMutationIndeterminate(
                    f"伴生写入目标 {target}（{rb_ent}?{rb_qfield}={record_id}）写后同账号回读为空",
                    phase="postcondition",
                    reconciliation={"entity": rb_ent, rb_qfield: record_id},
                )
            results.append({
                "effect": "companion_write",
                "target": target,
                "verified": False,
                "note": "写后未核验（条件或更新型伴生写后回读为空，无法确认是否命中）",
            })
        return results

    def write_route_capability(self) -> WriteRouteCapability:
        return get_yudao_write_route_capability()


def _empty_compiled_catalog() -> dict:
    return {
        "creates": {},
        "excluded_create_reasons": {},
        "updates": {},
        "aggregates": {},
        "statuses": {},
        "relations": {},
        "immutable_fields": {},
        "nonnull_refusals": {},
    }


def _has_unbound_required_fk_create(spec: CompiledCreateSpec) -> bool:
    default_fields, _ = _valid_create_default_fields(spec)
    for f in spec.fields:
        if f.required and f.name not in spec.server_computed_fields and f.name not in default_fields:
            if _UNBOUND_FK_FIELD_RE.search(f.name) and not f.reference_entity:
                return True
    return False


def _has_unbound_required_fk_update(spec: ConventionUpdateSpec) -> bool:
    for f in spec.fields:
        if f.name == spec.id_field:
            continue
        if f.required and _UNBOUND_FK_FIELD_RE.search(f.name) and not f.reference_entity:
            return True
    return False


def _prune_catalog_for_mode(catalog: dict, mode: str) -> dict:
    if mode == "full":
        return catalog
    if mode == "skills_only":
        return {
            **_empty_compiled_catalog(),
            "excluded_create_reasons": dict(catalog.get("excluded_create_reasons") or {}),
            "immutable_fields": dict(catalog.get("immutable_fields") or {}),
            "nonnull_refusals": dict(catalog.get("nonnull_refusals") or {}),
        }
    if mode == "skills_plus_light":
        clean_statuses = {
            ent: spec
            for ent, spec in (catalog.get("statuses") or {}).items()
            if not ent.startswith(_CLEAN_FLAT_EXCLUDED_PREFIXES)
        }
        clean_relations = {
            ent: rels
            for ent, rels in (catalog.get("relations") or {}).items()
            if not ent.startswith(_CLEAN_FLAT_EXCLUDED_PREFIXES)
        }
        return {
            "creates": {},
            "excluded_create_reasons": dict(catalog.get("excluded_create_reasons") or {}),
            "updates": {},
            "aggregates": {},
            "statuses": clean_statuses,
            "relations": clean_relations,
            "immutable_fields": dict(catalog.get("immutable_fields") or {}),
            "nonnull_refusals": dict(catalog.get("nonnull_refusals") or {}),
        }
    if mode == "clean_flat":
        aggregates_raw = catalog.get("aggregates") or {}
        all_ents = (
            set(catalog.get("creates") or ())
            | set(catalog.get("updates") or ())
            | set(aggregates_raw)
        )
        standalone_views = frozenset(catalog.get("standalone_view_entities") or ())

        def _is_orphan_subrow(ent: str) -> bool:
            if _ORPHAN_SUBROW_RE.search(ent):
                return True
            if standalone_views and ent.startswith("mes/") and ent not in standalone_views:
                parent_slash = ent.rsplit("/", 1)[0] if "/" in ent else ""
                parent_dash = ent.rsplit("-", 1)[0] if "-" in ent else ""
                if parent_slash in all_ents or parent_dash in all_ents:
                    return True
            return False

        vue_form_required = catalog.get("vue_form_required") or {}
        java_create_required = catalog.get("java_create_required") or {}
        hidden_req_fields_by_ent: dict[str, set[str]] = {}
        clean_creates: dict[str, CompiledCreateSpec] = {}
        for ent, spec in (catalog.get("creates") or {}).items():
            if (
                ent.startswith(_CLEAN_FLAT_EXCLUDED_PREFIXES)
                or _is_orphan_subrow(ent)
                or spec.collections
                or spec.side_effects
                or _has_unbound_required_fk_create(spec)
            ):
                continue
            if ent in vue_form_required and ent in java_create_required:
                vue_req = vue_form_required[ent]
                java_req = java_create_required[ent]
                default_fields, _ = _valid_create_default_fields(spec)
                hidden = {
                    f.name for f in spec.fields
                    if f.name in java_req
                    and f.name not in default_fields
                    and f.name not in spec.server_computed_fields
                    and f.name not in vue_req
                }
                if hidden:
                    hidden_req_fields_by_ent[ent] = hidden
                    continue
                updated_fields = tuple(
                    replace(f, required=False)
                    if (f.required and f.name not in java_req and f.name not in vue_req)
                    else f
                    for f in spec.fields
                )
                spec = replace(spec, fields=updated_fields)
            clean_creates[ent] = spec

        update_get_props = catalog.get("update_get_props") or {}

        def _has_unsafe_scalar_array_update(ent: str, spec: ConventionUpdateSpec) -> bool:
            arr_fields = [f for f in spec.fields if f.kind in {"string_array", "id_array"}]
            if not arr_fields:
                return False
            # Hard fail-closed lossless gate for clean_flat Update: every scalar array field
            # must be returned verbatim (or via verified 1:N projection) by standard GET */get
            # so pre-submit reread 100% preserves untouched array contents.
            get_props = update_get_props.get(ent)
            if not get_props:
                return True
            for f in arr_fields:
                in_get = f.name in get_props or (
                    bool(f.readback_projection) and f.readback_projection[0] in get_props
                )
                if not in_get:
                    return True
            for f in arr_fields:
                if f.kind == "id_array" and re.search(r"(?:User|Dept|Employee)Ids$", f.name):
                    if f.reference_entity not in _SAFE_BOUND_ID_ARRAY_ENTITIES:
                        return True
                elif f.kind == "id_array" and f.name.endswith("Ids"):
                    if not f.reference_entity and not f.enum_type:
                        return True
            return False

        clean_updates: dict[str, ConventionUpdateSpec] = {}
        for ent, spec in (catalog.get("updates") or {}).items():
            if (
                ent.startswith(_CLEAN_FLAT_EXCLUDED_PREFIXES)
                or ent in _CLEAN_FLAT_DOMAIN_DEDICATED_UPDATES
                or _is_orphan_subrow(ent)
                or ent in aggregates_raw
                or getattr(spec, "side_effects", ())
                or _has_unbound_required_fk_update(spec)
                or _has_unsafe_scalar_array_update(ent, spec)
            ):
                continue
            hidden = hidden_req_fields_by_ent.get(ent)
            if hidden and any(uf.name in hidden and uf.required for uf in spec.fields):
                continue
            clean_updates[ent] = spec

        clean_statuses = {
            ent: spec
            for ent, spec in (catalog.get("statuses") or {}).items()
            if not ent.startswith(_CLEAN_FLAT_EXCLUDED_PREFIXES)
            and not _is_orphan_subrow(ent)
        }
        clean_relations = {
            ent: rels
            for ent, rels in (catalog.get("relations") or {}).items()
            if not ent.startswith(_CLEAN_FLAT_EXCLUDED_PREFIXES)
            and not _is_orphan_subrow(ent)
        }
        return {
            "creates": clean_creates,
            "excluded_create_reasons": dict(catalog.get("excluded_create_reasons") or {}),
            "updates": clean_updates,
            "aggregates": {},
            "statuses": clean_statuses,
            "relations": clean_relations,
            "immutable_fields": dict(catalog.get("immutable_fields") or {}),
            "nonnull_refusals": dict(catalog.get("nonnull_refusals") or {}),
        }
    raise ValueError(f"unsupported compiled writes mode: {mode!r}")


def _store_cached_catalog(cache_key: tuple[int, int, int, str, bool, str], docs: dict, source, catalog: dict) -> None:
    has_rich = source is not None
    cat5_on = bool(cache_key[-2])
    mode = str(cache_key[-1])
    doc_key = (id(docs), cat5_on, mode)
    with _CACHE_LOCK:
        _COMPILED_SPECS_CACHE[cache_key] = catalog
        _COMPILED_SPECS_CACHE.move_to_end(cache_key)
        while len(_COMPILED_SPECS_CACHE) > 12:
            _COMPILED_SPECS_CACHE.popitem(last=False)
        existing = _DOCS_OBJECT_CACHE.get(doc_key)
        if existing is None or has_rich or not existing[1]:
            _DOCS_OBJECT_CACHE[doc_key] = (docs, has_rich, catalog)
            _DOCS_OBJECT_CACHE.move_to_end(doc_key)
            while len(_DOCS_OBJECT_CACHE) > 12:
                _DOCS_OBJECT_CACHE.popitem(last=False)


def warm_yudao_write_catalog(*, docs: dict, source, ui=None) -> None:
    """Precompile the write catalog and write directory once under a single-flight lock."""
    if not isinstance(docs, dict) or not docs.get("paths"):
        return
    rel = str(getattr(source, "release", "")) if source is not None else ""
    cat5_on = bool(ENABLE_CAT5_MASTER_DETAIL_CREATES)
    mode = get_compiled_writes_mode()
    cache_key = (id(docs), id(source), id(ui), rel, cat5_on, mode)
    with _CACHE_LOCK:
        if cache_key in _COMPILED_SPECS_CACHE:
            _COMPILED_SPECS_CACHE.move_to_end(cache_key)
            has_dir = (id(docs), bool(source is not None), cat5_on, mode) in _WRITE_DIR_CACHE
            if has_dir:
                return
    with _COMPILE_SINGLEFLIGHT_LOCK:
        with _CACHE_LOCK:
            cached = _COMPILED_SPECS_CACHE.get(cache_key)
        if cached is None:
            raw_catalog = compile_yudao_write_catalog(
                docs=docs,
                source=source,
                ui=ui,
                dedicated_creates=frozenset(_DEDICATED_CREATES),
                dedicated_updates=frozenset(_DEDICATED_UPDATES),
                dedicated_statuses=frozenset(_DEDICATED_STATUSES),
                ui_metadata_fn=_compile_ui_metadata,
                enable_cat5_master_detail_creates=cat5_on,
            )
            catalog = _prune_catalog_for_mode(raw_catalog, mode)
            _store_cached_catalog(cache_key, docs, source, catalog)
        build_yudao_write_directory(docs=docs, source=source, ui=ui)


def get_yudao_write_catalog(*, docs: dict | None = None, source=None, ui=None) -> dict:
    """Return the pre-warmed (or lazily compiled) Yudao write catalog."""
    cat5_on = bool(ENABLE_CAT5_MASTER_DETAIL_CREATES)
    mode = get_compiled_writes_mode()
    doc_key = (id(docs), cat5_on, mode) if isinstance(docs, dict) else None
    with _CACHE_LOCK:
        if doc_key is not None:
            entry = _DOCS_OBJECT_CACHE.get(doc_key)
            if entry is not None and entry[0] is docs and (source is None or entry[1]):
                _DOCS_OBJECT_CACHE.move_to_end(doc_key)
                return entry[2]
        elif _COMPILED_SPECS_CACHE:
            for ck in reversed(_COMPILED_SPECS_CACHE):
                if ck[-2] is cat5_on and ck[-1] == mode:
                    return _COMPILED_SPECS_CACHE[ck]
    if isinstance(docs, dict) and docs.get("paths"):
        warm_yudao_write_catalog(docs=docs, source=source, ui=ui)
        with _CACHE_LOCK:
            entry = _DOCS_OBJECT_CACHE.get(doc_key)
            if entry is not None and entry[0] is docs:
                return entry[2]
    return _empty_compiled_catalog()


def _openapi_op_label(docs: dict | None, path: str, method: str = "") -> tuple[str, str]:
    """Extract cleaned OpenAPI tag and operation summary for programmatic write indexing."""
    if not isinstance(docs, dict) or not path:
        return "", ""
    path_item = (docs.get("paths") or {}).get(path)
    if not isinstance(path_item, dict):
        return "", ""
    op = path_item.get(method.lower()) if method else None
    if not isinstance(op, dict):
        for cand_m in ("post", "put", "delete"):
            if isinstance(path_item.get(cand_m), dict):
                op = path_item[cand_m]
                break
    if not isinstance(op, dict):
        return "", ""
    raw_tag = str((op.get("tags") or [""])[0] or "").strip()
    if raw_tag.startswith("管理后台 - "):
        raw_tag = raw_tag[len("管理后台 - "):].strip()
    summary = str(op.get("summary") or "").strip()
    return raw_tag, summary


def _merge_label(base_label: str, tag_text: str, summary: str) -> str:
    """Combine spec label with non-redundant OpenAPI tag/summary tokens."""
    parts: list[str] = []
    for cand in (base_label, tag_text, summary):
        tok = str(cand or "").strip()
        if not tok:
            continue
        if any(tok == p or tok in p for p in parts):
            continue
        parts.append(tok)
    return " / ".join(parts)


def _valid_create_default_fields(spec: CompiledCreateSpec) -> tuple[set[str], list[str]]:
    default_fields: set[str] = set()
    auto_defaults: list[str] = []
    for d in spec.defaults:
        f = spec.resolve_field(d.field)
        if f is None:
            continue
        zero_lbl = str(d.display).strip() if (d.display and str(d.display).strip() not in {"", "0"}) else None
        if d.kind == "actor" or not is_rejected_ui_sentinel(
            d.value,
            is_fk=bool(f.reference_entity),
            is_enum=bool(f.enum_type),
            enum_zero_label=zero_lbl,
            is_hierarchy_parent=f.is_hierarchy_parent,
        ):
            if d.field not in default_fields:
                default_fields.add(d.field)
                auto_defaults.append(d.field)
    return default_fields, auto_defaults


def _format_create_req(spec: CompiledCreateSpec) -> tuple[list[str], list[str], list[str]]:
    default_fields, auto_defaults = _valid_create_default_fields(spec)
    req: list[str] = []
    fks: list[str] = []
    for f in spec.fields:
        if f.reference_entity:
            opt_mark = "" if (f.required and f.name not in default_fields) else "(选填)"
            fks.append(f"{f.name}->{f.reference_entity}{opt_mark}")
        if f.required and f.name not in spec.server_computed_fields and f.name not in default_fields:
            req.append(f"{f.name}->{f.reference_entity}" if f.reference_entity else f.name)
    return req, fks, auto_defaults


def _format_create_collections(spec: CompiledCreateSpec) -> tuple[list[str], list[str], list[str]]:
    collections: list[str] = []
    collection_details: list[str] = []
    child_fks: list[str] = []
    for col in spec.collections:
        collections.append(col.name)
        c_defaults = {d.field for d in col.defaults if col.resolve_field(d.field) is not None}
        c_req: list[str] = []
        for cf in col.fields:
            if cf.reference_entity:
                opt_mark = "" if (cf.required and cf.name not in c_defaults) else "(选填)"
                child_fks.append(f"{col.name}.{cf.name}->{cf.reference_entity}{opt_mark}")
            if cf.name == "productUnitId" and spec.entity.startswith("erp/"):
                continue
            if cf.required and cf.name not in col.server_computed_fields and cf.name not in c_defaults:
                c_req.append(f"{cf.name}->{cf.reference_entity}" if cf.reference_entity else cf.name)
        req_str = ",".join(c_req[:6]) or "无"
        extra_sub = f"+{','.join(s.name for s in col.subcollections)}" if col.subcollections else ""
        auto_unit = "(productUnitId随productId自动带出)" if (spec.entity.startswith("erp/") and col.resolve_field("productUnitId")) else ""
        collection_details.append(f"{col.name}[min={col.min_items}](必填:{req_str}){extra_sub}{auto_unit}")
    return collections, collection_details, child_fks


def build_yudao_write_directory(*, docs: dict | None = None, source=None, ui=None) -> list[dict]:
    """Programmatically assemble all Yudao write tools and compiled entities from source/OpenAPI."""
    cat5_on = bool(ENABLE_CAT5_MASTER_DETAIL_CREATES)
    mode = get_compiled_writes_mode()
    has_rich = source is not None
    with _CACHE_LOCK:
        if isinstance(docs, dict):
            dir_key = (id(docs), has_rich, cat5_on, mode)
            hit = _WRITE_DIR_CACHE.get(dir_key)
            if hit is not None and hit[0] is docs:
                _WRITE_DIR_CACHE.move_to_end(dir_key)
                return list(hit[1])
            if not has_rich:
                rich_hit = _WRITE_DIR_CACHE.get((id(docs), True, cat5_on, mode))
                if rich_hit is not None and rich_hit[0] is docs:
                    return list(rich_hit[1])
        elif _WRITE_DIR_CACHE:
            for dkey in reversed(_WRITE_DIR_CACHE):
                if dkey[2] is cat5_on and dkey[3] == mode:
                    return list(_WRITE_DIR_CACHE[dkey][1])
            for dkey in reversed(_DOCS_OBJECT_CACHE):
                if dkey[1] is cat5_on and dkey[2] == mode:
                    docs = _DOCS_OBJECT_CACHE[dkey][0]
                    break
    entries: list[dict] = []
    for c in RECORD_CONTRACTS:
        if "create" in c.operations:
            req = list(dict.fromkeys([
                *c.required,
                *(r.input for r in c.relations if r.field in c.required),
                *(("customer",) if c.prefix == "crm_contact" else ()),
            ]))
            entries.append({
                "tool": f"{c.prefix}_create",
                "mode": "propose_operation",
                "kind": "dedicated_create",
                "entity": c.entity,
                "label": c.label,
                "required": req,
                "relations": [f"{r.input}->{r.entity}" for r in c.relations],
            })
        if "update" in c.operations:
            entries.append({
                "tool": f"{c.prefix}_update",
                "mode": "propose_operation",
                "kind": "dedicated_update",
                "entity": c.entity,
                "label": c.label,
                "required": ["target", "changes"],
                "relations": [],
            })

    special_specs = (
        ("crm_follow_up_create", "crm/follow-up-record", "CRM 跟进记录", ["entity", "target", "type", "content", "nextTime"]),
        ("crm_receivable_plan_create", "crm/receivable-plan", "CRM 回款计划", ["contract->crm/contract", "owner->system/user", "returnTime", "price"]),
        ("oa_announcement_create", "oa/announcement", "OA 公告发布", ["title", "content", "type", "priority", "top", "audience"]),
        ("crm_customer_put_pool", "crm/customer", "CRM 客户放入公海", ["target"]),
        ("crm_customer_receive", "crm/customer", "CRM 公海客户领取", ["target"]),
        ("crm_customer_lock", "crm/customer", "CRM 客户锁定/解锁", ["target", "lockStatus"]),
        ("crm_customer_deal_status", "crm/customer", "CRM 客户成交状态", ["target", "dealStatus"]),
        ("promotion_coupon_template_status", "promotion/coupon-template", "商城优惠券模板启停", ["target", "status"]),
        ("promotion_seckill_activity_close", "promotion/seckill-activity", "关闭商城秒杀活动", ["target"]),
        ("member_user_update", "member/user", "商城会员档案全量合并更新", ["target", "changes"]),
        ("product_comment_reply", "product/comment", "商城商品评价商家回复", ["target", "replyContent"]),
        ("oa_supply_apply_create", "oa/supply-apply", "OA 办公用品领用/借用申请", ["applyTime", "useType", "reason", "items"]),
        ("oa_schedule_create", "oa/schedule", "OA 日程新建", ["title", "type", "priority", "startTime", "endTime", "remind"]),
        ("oa_schedule_update", "oa/schedule", "OA 日程全量合并更新", ["target", "changes"]),
        ("fms_digest_create", "fms/config/digest", "FMS 财务常用摘要新增", ["content"]),
        ("fms_digest_update", "fms/config/digest", "FMS 财务常用摘要更新", ["target", "changes"]),
        ("fms_subject_create", "fms/config/subject", "FMS 会计科目新增", ["code", "name", "type", "category", "balanceDirection"]),
        ("fms_subject_update", "fms/config/subject", "FMS 会计科目全量合并更新", ["target", "changes"]),
        ("fms_voucher_create", "fms/voucher", "FMS 记账凭证录入", ["voucherWord", "voucherNumber", "voucherTime", "entries"]),
        ("erp_purchase_order_create", "erp/purchase-order", "ERP 采购订单新建", ["supplier", "orderTime", "items"]),
        ("erp_sale_order_create", "erp/sale-order", "ERP 销售订单新建", ["customer", "orderTime", "items"]),
        ("erp_purchase_in_create", "erp/purchase-in", "ERP 采购入库单新建", ["order", "inTime", "items"]),
    )
    for tname, entity, label, req in special_specs:
        entries.append({
            "tool": tname,
            "mode": "propose_operation",
            "kind": "dedicated_special",
            "entity": entity,
            "label": label,
            "required": req,
            "relations": [],
        })
    entries.append({
        "tool": "erp_document_status",
        "mode": "propose_operation",
        "kind": "dedicated_status",
        "entity": "erp/document-status",
        "entities": tuple(ERP_DOCUMENT_ENTITIES.values()),
        "label": "ERP 业务单据审批/反审批（" + "、".join(ERP_DOCUMENT_ENTITIES) + "）",
        "required": ["document_type", "no", "action(审批|反审批)"],
        "relations": [],
    })

    cat = get_yudao_write_catalog(docs=docs, source=source, ui=ui)
    for ent, spec in sorted(cat["creates"].items()):
        req, fks, auto_defaults = _format_create_req(spec)
        cols, col_details, child_fks = _format_create_collections(spec)
        op_tag, op_sum = _openapi_op_label(docs, f"/admin-api/{ent}/create", "post")
        entry_dict: dict[str, object] = {
            "tool": "create_record",
            "mode": "direct",
            "kind": "compiled_create",
            "entity": ent,
            "label": _merge_label(spec.label, op_tag, op_sum),
            "tag": op_tag,
            "required": req,
            "defaults": auto_defaults,
            "relations": list(dict.fromkeys([*fks, *child_fks])),
            "field_labels": [f"{f.label}({f.name})" if f.label else f.name for f in spec.fields[:20]],
        }
        if spec.validation_rules:
            entry_dict["validation_rules"] = [r.message for r in spec.validation_rules]
        if spec.side_effects:
            entry_dict["side_effects"] = [
                se.format_card_text() if isinstance(se, CompanionWriteSpec) else str(se)
                for se in spec.side_effects
            ]
        if cols:
            entry_dict["collections"] = cols
            entry_dict["collection_details"] = col_details
        entries.append(entry_dict)
    for ent, spec in sorted(cat["aggregates"].items()):
        extra_lbl = " / 员工定薪调薪" if getattr(spec, "readback_strategy", "") == "change_record_id" else ""
        related_ents = (
            ["hrm/salary/change-record"]
            if getattr(spec, "readback_strategy", "") == "change_record_id" and ent == "hrm/salary/employee-info"
            else []
        )
        op_tag, op_sum = _openapi_op_label(docs, f"/admin-api/{ent}/update", "put")
        agg_entry: dict[str, object] = {
            "tool": "update_record",
            "mode": "direct",
            "kind": "compiled_aggregate_update",
            "entity": ent,
            "label": _merge_label(f"{spec.label}{extra_lbl}", op_tag, op_sum),
            "tag": op_tag,
            "id_field": spec.id_field,
            "collections": [col.name for col in spec.collections],
            "collection_details": [
                f"{col.name}({','.join(f.name for f in col.fields[:6])})"
                for col in spec.collections
            ],
            "field_labels": [f"{f.label}({f.name})" if f.label else f.name for f in spec.fields[:20]],
            "required": ["target", "changes/line_changes"],
            "relations": [],
        }
        if spec.validation_rules:
            agg_entry["validation_rules"] = [r.message for r in spec.validation_rules]
        if spec.side_effects:
            agg_entry["side_effects"] = [
                se.format_card_text() if isinstance(se, CompanionWriteSpec) else str(se)
                for se in spec.side_effects
            ]
        if related_ents:
            agg_entry["related_entities"] = related_ents
        entries.append(agg_entry)
    for ent, spec in sorted(cat["updates"].items()):
        if ent in cat["aggregates"]:
            continue
        op_tag, op_sum = _openapi_op_label(docs, f"/admin-api/{ent}/update", "put")
        upd_entry: dict[str, object] = {
            "tool": "update_record",
            "mode": "direct",
            "kind": "compiled_update",
            "entity": ent,
            "label": _merge_label(spec.label, op_tag, op_sum),
            "tag": op_tag,
            "id_field": spec.id_field,
            "field_labels": [f"{f.label}({f.name})" if f.label else f.name for f in spec.fields[:20]],
            "required": ["target", "changes"],
            "relations": [],
        }
        if spec.validation_rules:
            upd_entry["validation_rules"] = [r.message for r in spec.validation_rules]
        if spec.side_effects:
            upd_entry["side_effects"] = [
                se.format_card_text() if isinstance(se, CompanionWriteSpec) else str(se)
                for se in spec.side_effects
            ]
        entries.append(upd_entry)
    for ent, spec in sorted(cat["statuses"].items()):
        op_tag, op_sum = _openapi_op_label(docs, f"/admin-api/{spec.action_path}", "put")
        entries.append({
            "tool": "toggle_record_status",
            "mode": "direct",
            "kind": "compiled_status",
            "entity": ent,
            "label": _merge_label(spec.label, op_tag, op_sum),
            "tag": op_tag,
            "required": ["target", "status"],
            "relations": [],
        })
    for ent, rels in sorted(cat["relations"].items()):
        lbl = " / ".join(dict.fromkeys(r.relation_label for r in rels if r.relation_label)) or ent
        entries.append({
            "tool": "assign_record_relations",
            "mode": "direct",
            "kind": "compiled_relation",
            "entity": ent,
            "label": lbl,
            "required": ["target", "relation", "items"],
            "relations": [f"{r.relation_label}->{r.target_entity}" for r in rels],
        })
    for ent, reason in sorted(cat["excluded_create_reasons"].items()):
        upd_spec = cat["updates"].get(ent)
        base_lbl = upd_spec.label if upd_spec is not None and upd_spec.label else ""
        op_tag, op_sum = _openapi_op_label(docs, f"/admin-api/{ent}/create", "post")
        merged = _merge_label(base_lbl, op_tag, op_sum) or ent
        entries.append({
            "tool": "EXCLUDED",
            "mode": "boundary",
            "kind": "excluded_create",
            "entity": ent,
            "label": f"{merged} ({ent})",
            "tag": op_tag,
            "reason": reason,
            "required": [],
            "relations": [],
        })
    if isinstance(docs, dict) and docs.get("paths"):
        dir_key = (id(docs), bool(source is not None), cat5_on, mode)
        with _CACHE_LOCK:
            _WRITE_DIR_CACHE[dir_key] = (docs, list(entries))
            _WRITE_DIR_CACHE.move_to_end(dir_key)
            while len(_WRITE_DIR_CACHE) > 12:
                _WRITE_DIR_CACHE.popitem(last=False)
    return entries


def yudao_convention_tools(client, goal_data):
    mode = get_compiled_writes_mode()
    if mode == "skills_only":
        return ()
    port = YudaoConventionWritePort(client, goal_data)
    include = (
        frozenset({"toggle_record_status", "assign_record_relations"})
        if mode == "skills_plus_light"
        else None
    )
    return compiled_write_tool_definitions(
        port,
        scope="yudao.write",
        entity_example="crm/receivable、hrm/employee、promotion/coupon-template、erp/purchase-order、fms/voucher、product/spu",
        include_tools=include,
    )


__all__ = [
    "COMPILED_WRITES_MODES",
    "YUDAO_SKILLS_ONLY_WRITE_ROUTE_CAPABILITY",
    "YUDAO_SKILLS_PLUS_LIGHT_WRITE_ROUTE_CAPABILITY",
    "YUDAO_WRITE_ROUTE_CAPABILITY",
    "YudaoConventionWritePort",
    "build_yudao_write_directory",
    "get_compiled_writes_mode",
    "get_yudao_write_catalog",
    "get_yudao_write_route_capability",
    "warm_yudao_write_catalog",
    "yudao_convention_tools",
]
