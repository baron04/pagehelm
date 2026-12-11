"""Fine-grained 9-module page context and cross-module homonym disambiguation for Yudao.

Design invariants (Phase 56):
1. Separate the 9 first-level business modules (`crm`, `erp`, `wms`, `mall`, `fms`, `hrm`,
   `oa`, `mes`, `system`; plus `hub` for `/` and `/index`) from the coarse 8-domain packs.
2. Evaluate explicit session/prior-turn context (Layer 1) and explicit module or exclusive
   entity/field/dictionary clues in the user's non-literal prompt text (Layer 2) BEFORE
   applying current-page module priority (`M_page`), preventing cross-module requests made
   from an unrelated page from being hijacked by `M_page`.
3. When standing on a module page (`M_page != "hub"`) and Layer 1/2 do not point elsewhere,
   prioritize `M_page` entities/records deterministically without asking cross-module
   clarification questions.
4. On `/index` (`M_page == "hub"`), preserve reviewed `reference.json` conventions on reads,
   deduplicate physical `(entity, record_id)` pairs, never treat single-resource entities
   such as `system/dept` as cross-module ambiguous, never ask twice across turns, and emit
   2..4 clickable module choices when a cross-module write or exact multi-module record hit
   remains genuinely ambiguous.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from web_operation_agent.business.errors import (
    BusinessToolAuthenticationError,
    BusinessToolIdentityError,
    BusinessToolPermissionError,
)
from web_operation_agent.modeling.spend import BudgetExhausted
from web_operation_agent.state.identity import PrincipalError
from web_operation_agent.transport.browser import TurnCancelled

_FATAL_PROBE_ERRORS = (
    TurnCancelled,
    BudgetExhausted,
    PrincipalError,
    BusinessToolAuthenticationError,
    BusinessToolPermissionError,
    BusinessToolIdentityError,
)

MODULE_LABELS: dict[str, str] = {
    "crm": "CRM 客户管理",
    "erp": "ERP 进销存",
    "wms": "WMS 仓储管理",
    "mall": "商城交易与会员营销",
    "fms": "FMS 财务与支付",
    "hrm": "HRM 人力资源",
    "oa": "OA 办公协同与审批",
    "mes": "MES 生产制造与物联",
    "system": "系统组织与通知设置",
    "hub": "应用首页",
}

_PREFIX_TO_MODULE: dict[str, str] = {
    "crm": "crm",
    "erp": "erp",
    "wms": "wms",
    "mall": "mall",
    "product": "mall",
    "trade": "mall",
    "promotion": "mall",
    "member": "mall",
    "statistics": "mall",
    "fms": "fms",
    "pay": "fms",
    "hrm": "hrm",
    "oa": "oa",
    "bpm": "oa",
    "pms": "oa",
    "im": "oa",
    "mes": "mes",
    "iot": "mes",
    "system": "system",
    "infra": "system",
    "ai": "system",
    "mp": "system",
}

#: True cross-module homonym entity families (never includes single-table `system/dept`).
HOMONYM_ENTITY_FAMILIES: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "customer",
        ("客户", "往来单位", "客户资料", "客户信息"),
        ("crm/customer", "erp/customer", "wms/merchant", "mes/md-client", "mes/md/client"),
    ),
    (
        "supplier",
        ("供应商", "供货商"),
        ("erp/supplier", "wms/merchant", "mes/md-vendor", "mes/md/vendor"),
    ),
    (
        "warehouse",
        ("仓库", "库房", "仓库信息"),
        ("erp/warehouse", "wms/warehouse", "mes/wm-warehouse", "mes/wm/warehouse"),
    ),
    (
        "product",
        ("产品", "商品", "物料", "货品"),
        ("erp/product", "crm/product", "product/spu", "wms/item", "mes/md-item", "mes/md/item"),
    ),
    (
        "product_category",
        ("产品分类", "商品分类", "物料分类"),
        ("erp/product-category", "product/category", "mes/md/item-type"),
    ),
    (
        "product_unit",
        ("计量单位", "单位"),
        ("erp/product-unit", "mes/md/unit-measure"),
    ),
    (
        "notice",
        ("公告", "通知公告"),
        ("system/notice", "oa/announcement"),
    ),
    (
        "person",
        ("用户", "员工", "人员"),
        ("system/user", "hrm/employee", "member/user"),
    ),
)

_FAMILY_NOUNS_LONGEST_FIRST: tuple[str, ...] = tuple(
    sorted(
        {noun for _fam_id, nouns, _members in HOMONYM_ENTITY_FAMILIES for noun in nouns},
        key=len,
        reverse=True,
    )
)

_CONVENTION_HUB_DEFAULTS: tuple[tuple[str, str], ...] = (
    ("客户", "crm/customer"),
    ("产品", "erp/product"),
    ("公告", "system/notice"),
)


def resolve_unique_label_noun_entity(
    prompt: str,
    entities: tuple[str, ...] | list[str],
    labels: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Return `(matched_entity, noun)` when prompt noun uniquely matches one entity's label."""
    masked = mask_literal_payloads(prompt)
    if not masked.strip() or not entities or not labels:
        return "", ""
    unique_hits: dict[str, str] = {}
    for noun in _FAMILY_NOUNS_LONGEST_FIRST:
        if noun not in masked:
            continue
        matched = [
            ent
            for ent in dict.fromkeys(entities)
            if noun in str(labels.get(ent, "") or "")
        ]
        if len(matched) == 1:
            unique_hits.setdefault(matched[0], noun)
    if len(unique_hits) == 1:
        ent, noun = next(iter(unique_hits.items()))
        return ent, noun
    return "", ""

_ENTITY_TO_FAMILY: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    ent: (fam_id, nouns, members)
    for fam_id, nouns, members in HOMONYM_ENTITY_FAMILIES
    for ent in members
}

#: High-collision `/index` create families where bare shared nouns without module/field clues
#: risk writing into the wrong module table (`p51f-024`, `p51f-044`, `h1-058`).
_CREATE_COLLISION_PEERS: dict[str, tuple[tuple[str, str], ...]] = {
    "crm/customer": (
        ("crm/customer", "CRM 客户管理（crm/customer）"),
        ("erp/customer", "ERP 进销存销售客户（erp/customer）"),
    ),
    "erp/customer": (
        ("erp/customer", "ERP 进销存销售客户（erp/customer）"),
        ("crm/customer", "CRM 客户管理（crm/customer）"),
    ),
    "erp/warehouse": (
        ("erp/warehouse", "ERP 进销存仓库（erp/warehouse）"),
        ("wms/warehouse", "WMS 仓储管理仓库（wms/warehouse）"),
    ),
    "wms/warehouse": (
        ("wms/warehouse", "WMS 仓储管理仓库（wms/warehouse）"),
        ("erp/warehouse", "ERP 进销存仓库（erp/warehouse）"),
    ),
    "mes/wm/warehouse": (
        ("mes/wm/warehouse", "MES 生产仓储仓库（mes/wm/warehouse）"),
        ("wms/warehouse", "WMS 仓储管理仓库（wms/warehouse）"),
        ("erp/warehouse", "ERP 进销存仓库（erp/warehouse）"),
    ),
    "erp/product": (
        ("erp/product", "ERP 进销存产品（erp/product）"),
        ("crm/product", "CRM 产品（crm/product）"),
        ("product/spu", "商城商品 SPU（product/spu）"),
    ),
    "crm/product": (
        ("crm/product", "CRM 产品（crm/product）"),
        ("erp/product", "ERP 进销存产品（erp/product）"),
    ),
    "system/notice": (
        ("system/notice", "系统管理通知公告（system/notice）"),
        ("oa/announcement", "OA 办公协同公告（oa/announcement）"),
    ),
    "oa/announcement": (
        ("oa/announcement", "OA 办公协同公告（oa/announcement）"),
        ("system/notice", "系统管理通知公告（system/notice）"),
    ),
}

#: Exclusive module / domain / field / dictionary cues (evaluated on literal-masked user text).
_MODULE_CUE_PATTERNS: dict[str, re.Pattern[str]] = {
    "crm": re.compile(
        r"(?<![a-z0-9])crm(?![a-z0-9])|客户管理|销售线索|公海|商机|回款计划|回款|跟进记录|写跟进|"
        r"成交状态|锁定客户|解锁客户|放入公海|领取客户|关键决策人|下次联系时间|客户行业|客户来源|客户级别",
        re.I,
    ),
    "erp": re.compile(
        r"(?<![a-z0-9])erp(?![a-z0-9])|进销存|采购订单|采购单|采购退货|销售订单|销售单|"
        r"销售出库|销售退货|其他入库|其他出库|库存调拨|库存盘点|结算账户|付款单|收款单|"
        r"仓储费|搬运费|产品条码|条形码|保质期|采购价|销售价|最低价|纳税人识别号|税号|税率|开户行",
        re.I,
    ),
    "wms": re.compile(
        r"(?<![a-z0-9])wms(?![a-z0-9])|仓储管理|仓库系统|仓储系统|往来企业|货品|库存台账|"
        r"入库管理|出库管理|待入库|待出库|完成入库|完成出库|"
        r"库区|库位|货位|货架|入库通知|出库通知|"
        r"收货单|入库单|出库单|移库单|盘点任务|波次|拣货|承运商|仓库编码",
        re.I,
    ),
    "mall": re.compile(
        r"商城|(?<![a-z0-9])(?:spu|sku)(?![a-z0-9])|商品品牌|商品分类|商品规格|商品属性|"
        r"上架|下架|秒杀|优惠券|拼团|砍价|满减|分销|佣金|售后|会员等级|会员标签|会员分组|会员积分",
        re.I,
    ),
    "fms": re.compile(
        r"(?<![a-z0-9])fms(?![a-z0-9])|财务总账|财务|常用摘要|会计期间|币别|科目余额|总账|明细账|会计科目|记账凭证|凭证字|账套|辅助核算|"
        r"资产负债表|利润表|现金流量表|期末结账|支付订单|支付渠道|支付商户|钱包充值",
        re.I,
    ),
    "hrm": re.compile(
        r"(?<![a-z0-9])hrm(?![a-z0-9])|人力资源|人事管理|人事档案|员工花名册|花名册|"
        r"入职|离职|转正|试用期|工号|薪资|薪酬|调薪|定薪|工资条|社保|公积金|考勤|打卡|排班|假期|招聘|候选人",
        re.I,
    ),
    "oa": re.compile(
        r"(?<![a-z0-9])(?:oa|bpm|pms)(?![a-z0-9])|办公协同|协同办公|审批流|流程实例|流程分类|"
        r"置顶|紧急程度|重要程度|重要(?:通知|公告)|紧急(?:通知|公告)|普通公告|"
        r"发布受众|公告栏|会议室|用车申请|印章|报销单|外出申请|出差申请|督办|日程安排|办公用品",
        re.I,
    ),
    "mes": re.compile(
        r"(?<![a-z0-9])(?:mes|iot)(?![a-z0-9])|生产制造|生产工单|工艺路线|工序|工作站|车间|"
        r"点检|保养计划|质检|来料检验|过程检验|出货检验|报工|物料台账|设备台账|物联设备|产品物模型",
        re.I,
    ),
    "system": re.compile(
        r"系统管理|系统设置|系统通知|通知类型|站内信|角色权限|菜单权限|数据权限|"
        r"字典管理|字典类型|系统岗位|岗位编码|登录日志|操作日志|定时任务|租户套餐|"
        r"登录账号|系统账号|后台账号|管理账号|用户账号",
        re.I,
    ),
}

#: Schema field keys exclusive among sibling create operations (used on `/index` create precheck).
_EXCLUSIVE_CREATE_INPUT_KEYS: dict[str, frozenset[str]] = {
    "crm/customer": frozenset({"industryId", "level", "source", "qq", "wechat", "areaId", "detailAddress", "contactNextTime", "owner"}),
    "erp/customer": frozenset({"taxNo", "taxPercent", "bankName", "bankAccount", "bankAddress", "fax", "contact"}),
    "erp/warehouse": frozenset({"warehousePrice", "truckagePrice", "principal"}),
    "wms/warehouse": frozenset({"code", "chargeUserId", "warehouseType"}),
    "erp/product": frozenset({"barCode", "unitId", "purchasePrice", "salePrice", "minPrice", "expiryDay", "standard", "weight"}),
    "crm/product": frozenset({"no", "price", "ownerUserId"}),
    "oa/announcement": frozenset({"priority", "top", "audience"}),
}

_QUOTED_LITERAL_RE = re.compile(
    r"“[^”]{1,400}”|\"[^\"]{1,400}\"|「[^」]{1,400}」|『[^』]{1,400}』|'[^']{1,400}'"
)
_TRAILING_BODY_CLAUSE_RE = re.compile(
    r"(?:内容|正文|备注|说明|描述)\s*(?:为|是|写|填|改成|改为|设为|追加|补充)\s*[：:]?\s*.+$",
    re.S,
)


def extract_clean_route(obs_or_route: object) -> str:
    """Extract normalized `/module/...` route from an observation, URL, or route string."""
    if obs_or_route is None:
        return ""
    if isinstance(obs_or_route, str):
        raw = obs_or_route.strip()
    else:
        raw = str(getattr(obs_or_route, "page_route", "") or "").strip()
        if not raw or raw == "/":
            raw = str(getattr(obs_or_route, "url", "") or "").strip()
    if not raw:
        return ""
    if "://" in raw or raw.startswith("#"):
        parsed = urlsplit(raw)
        frag = parsed.fragment or ""
        if frag.startswith("/"):
            raw = frag
        elif parsed.path:
            raw = parsed.path
    raw = raw.split("?", 1)[0].split("#", 1)[0].strip()
    if not raw:
        return ""
    if not raw.startswith("/"):
        raw = "/" + raw
    norm = raw.rstrip("/") or "/"
    return norm


def route_module(obs_or_route: object) -> str:
    """Return one of the 9 first-level Yudao modules, `'hub'` for `/` or `/index`, or `''` if unknown."""
    norm = extract_clean_route(obs_or_route)
    if not norm:
        return ""
    if norm in {"/", "/index"}:
        return "hub"
    seg = norm.lstrip("/").split("/", 1)[0].casefold()
    return _PREFIX_TO_MODULE.get(seg, "hub")


def entity_module(entity_or_path: str) -> str:
    """Return the first-level module for an entity slug or `/admin-api/...` path."""
    clean = str(entity_or_path or "").strip().removeprefix("/admin-api/").strip("/")
    if not clean:
        return ""
    seg = clean.split("/", 1)[0].casefold()
    return _PREFIX_TO_MODULE.get(seg, "")


def mask_literal_payloads(prompt: str) -> str:
    """Mask quoted strings and trailing body/remark clauses before scanning module cues."""
    text = str(prompt or "")
    if not text:
        return ""
    masked = _QUOTED_LITERAL_RE.sub(" ", text)
    masked = _TRAILING_BODY_CLAUSE_RE.sub(" ", masked)
    return masked


def resolve_prompt_module_clues(
    prompt: str,
    candidate_modules: set[str] | frozenset[str] | None = None,
) -> set[str]:
    """Return modules explicitly cued by non-literal words in `prompt`."""
    masked = mask_literal_payloads(prompt)
    if not masked.strip():
        return set()
    matched: set[str] = set()
    for mod, pattern in _MODULE_CUE_PATTERNS.items():
        if candidate_modules is not None and mod not in candidate_modules:
            continue
        if pattern.search(masked):
            matched.add(mod)
    # Explicit slug mention like `wms/warehouse` or `oa/announcement`
    for slug_match in re.findall(r"\b([a-z]{2,10})/[a-z0-9_-]+", masked.casefold()):
        mod = _PREFIX_TO_MODULE.get(slug_match)
        if mod and (candidate_modules is None or mod in candidate_modules):
            matched.add(mod)
    return matched


def resolve_session_module_lock(
    earlier_requests: tuple[str, ...],
    turn_targets: dict[str, set[str]] | None,
    candidate_modules: set[str] | frozenset[str],
) -> str:
    """Layer 1: return unique module locked by earlier user turns or single-module read targets."""
    if not candidate_modules:
        return ""
    earlier_mods: set[str] = set()
    for req in earlier_requests or ():
        earlier_mods |= resolve_prompt_module_clues(req, candidate_modules)
    if len(earlier_mods) == 1:
        return next(iter(earlier_mods))
    if turn_targets:
        read_mods: set[str] = set()
        for api_prefix, ids in turn_targets.items():
            if not ids:
                continue
            mod = entity_module(api_prefix)
            if mod in candidate_modules:
                read_mods.add(mod)
        if len(read_mods) == 1:
            return next(iter(read_mods))
    return ""


def resolve_effective_module(
    *,
    obs_or_route: object,
    prompt: str,
    earlier_requests: tuple[str, ...] = (),
    turn_targets: dict[str, set[str]] | None = None,
    candidate_modules: set[str] | frozenset[str],
) -> tuple[str, str]:
    """Return `(effective_module, source)` where `source` is `'prompt'`, `'session'`, `'page'`, or `''`.

    Anti-hijack order:
    1. Layer 2 explicit prompt cues (`'prompt'`) — wins even on a cross-module page!
    2. Layer 1 session/prior-turn lock (`'session'`).
    3. Current page module `M_page` (`'page'`) — ONLY if `M_page != 'hub'` and `M_page` is in `candidate_modules`.
    """
    if not candidate_modules:
        return "", ""
    prompt_mods = resolve_prompt_module_clues(prompt, candidate_modules)
    if len(prompt_mods) == 1:
        return next(iter(prompt_mods)), "prompt"
    if len(prompt_mods) > 1:
        page_mod = route_module(obs_or_route)
        if page_mod != "hub" and page_mod in prompt_mods:
            return page_mod, "prompt"
        return "", ""
    sess_mod = resolve_session_module_lock(earlier_requests, turn_targets, candidate_modules)
    if sess_mod:
        return sess_mod, "session"
    page_mod = route_module(obs_or_route)
    if page_mod != "hub" and page_mod in candidate_modules:
        return page_mod, "page"
    return "", ""


def dedup_record_hits(hits: tuple | list) -> list[tuple[str, tuple]]:
    """Deduplicate `(entity, records)` by physical `(entity_slug, record_id)` preserving order."""
    merged: dict[str, list[tuple]] = {}
    seen_pairs: set[tuple[str, str]] = set()
    order: list[str] = []
    for entity, records in hits or ():
        slug = str(entity or "").strip().strip("/")
        if not slug:
            continue
        bucket = merged.get(slug)
        if bucket is None:
            bucket = []
            merged[slug] = bucket
            order.append(slug)
        for rec in records or ():
            rid = str(rec[0])
            key = (slug, rid)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            bucket.append(rec)
    return [(slug, tuple(merged[slug])) for slug in order if merged[slug]]


def _rank_hub_exact_hits(exact_hits: list[tuple[str, str, str, str]]) -> list[tuple[str, str, str, str]]:
    """Order multi-family exact hits round-robin so top-4 hub options preserve role diversity."""
    family_buckets: dict[str, list[tuple[str, str, str, str]]] = {}
    other: list[tuple[str, str, str, str]] = []
    for item in exact_hits:
        fam = _ENTITY_TO_FAMILY.get(item[1])
        if fam is None:
            other.append(item)
        else:
            family_buckets.setdefault(fam[0], []).append(item)
    if len(family_buckets) <= 1 and not other:
        return exact_hits
    ranked: list[tuple[str, str, str, str]] = []
    buckets = list(family_buckets.values())
    idx = 0
    while True:
        progressed = False
        for bucket in buckets:
            if idx < len(bucket):
                ranked.append(bucket[idx])
                progressed = True
        if not progressed:
            break
        idx += 1
    ranked.extend(other)
    return ranked


def prioritize_find_record_hits(
    hits: tuple | list,
    *,
    name: str,
    obs_or_route: object,
    prompt: str,
    earlier_requests: tuple[str, ...] = (),
    turn_targets: dict[str, set[str]] | None = None,
    labels: dict[str, str] | None = None,
) -> tuple[list[tuple[str, tuple]], list[tuple[str, tuple]], str, list[dict[str, str]]]:
    """Apply physical deduplication, anti-hijack module priority, and `/index` homonym options.

    Returns `(ordered_hits, primary_hits_for_answer_target, context_banner, hub_options)`.
    """
    deduped = dedup_record_hits(hits)
    if len(deduped) <= 1:
        return deduped, deduped, "", []

    cand_modules = {entity_module(ent) for ent, _ in deduped if entity_module(ent)}
    eff_mod, eff_source = resolve_effective_module(
        obs_or_route=obs_or_route,
        prompt=prompt,
        earlier_requests=earlier_requests,
        turn_targets=turn_targets,
        candidate_modules=cand_modules,
    )
    labels_map = labels or {}

    if eff_mod:
        in_mod = [(ent, recs) for ent, recs in deduped if entity_module(ent) == eff_mod]
        out_mod = [(ent, recs) for ent, recs in deduped if entity_module(ent) != eff_mod]
        ordered = in_mod + out_mod
        if in_mod and out_mod and eff_source == "page":
            mod_lbl = MODULE_LABELS.get(eff_mod, eff_mod)
            ent_desc = "、".join(f"{labels_map.get(ent, ent)}（{ent}）" for ent, _ in in_mod[:2])
            banner = (
                f"【页面模块上下文：当前页面位于{mod_lbl}，跨模块同名记录默认优先本模块的 "
                f"{ent_desc}，无需向用户追问模块归属】"
            )
        else:
            banner = ""
        return ordered, in_mod, banner, []

    # On `/index` (`hub`) with no Layer 1/2 resolution: check if >= 2 distinct entities
    # have exact name matches for `name` inside a cross-module homonym family.
    page_mod = route_module(obs_or_route)
    if page_mod != "hub" or earlier_requests:
        return deduped, [], "", []

    wanted_cf = str(name or "").strip().casefold()
    exact_hits: list[tuple[str, str, str, str]] = []
    seen_ents: set[str] = set()
    for ent, recs in deduped:
        mod = entity_module(ent)
        if not mod or ent in seen_ents:
            continue
        for rid, display, _addr in recs:
            disp_str = str(display or "").strip()
            plain_disp = re.sub(r"\s*[（(][^（）()]*[）)]\s*$", "", disp_str).strip()
            if wanted_cf and (disp_str.casefold() == wanted_cf or plain_disp.casefold() == wanted_cf):
                seen_ents.add(ent)
                exact_hits.append((mod, ent, str(rid), disp_str))
                break

    if len(exact_hits) < 2:
        return deduped, [], "", []

    noun_ent, noun_word = resolve_unique_label_noun_entity(
        prompt, [ent for _m, ent, _rid, _d in exact_hits], labels_map
    )
    if noun_ent:
        in_ent = [(ent, recs) for ent, recs in deduped if ent == noun_ent]
        out_ent = [(ent, recs) for ent, recs in deduped if ent != noun_ent]
        ent_lbl = labels_map.get(noun_ent, noun_ent)
        banner = (
            f"【对象类别匹配：用户原话指明「{noun_word}」，同名命中记录中仅「{ent_lbl}（{noun_ent}）」"
            "名称直接匹配，优先操作该记录，无需追问模块归属】"
        )
        return in_ent + out_ent, in_ent, banner, []

    # Check if all matched entities belong to cross-module homonym families (or distinct modules)
    ranked_hits = _rank_hub_exact_hits(exact_hits)
    options: list[dict[str, str]] = []
    for idx, (mod, ent, rid, disp_str) in enumerate(ranked_hits[:4], start=1):
        mod_lbl = MODULE_LABELS.get(mod, mod)
        ent_lbl = labels_map.get(ent, ent)
        opt_label = f"{mod_lbl} · {ent_lbl}（编号 {rid}）"[:80]
        opt_prompt = f"选择{mod_lbl}下的{ent_lbl}「{disp_str}」（{ent}，编号 {rid}）"[:280]
        options.append({"id": f"mod_{idx}", "label": opt_label, "prompt": opt_prompt})
    masked_prompt = mask_literal_payloads(prompt)
    has_convention_term = any(term in masked_prompt for term, _ent in _CONVENTION_HUB_DEFAULTS)
    if has_convention_term:
        banner = (
            f"【跨模块同名提示：当前在应用首页，“{name}”在 {len(exact_hits)} 个不同模块实体均存在同名记录。"
            "若是按组织默认约定做只读汇总可按约定说明；若需打开单条详情或执行修改/状态变更且用户未指明模块，"
            "请勿静默代选，调用 finish(status='need_input', options=[...]) 让用户点选目标模块】"
        )
    else:
        banner = (
            f"【跨模块同名提示：当前在应用首页，“{name}”在 {len(exact_hits)} 个不同模块实体均存在同名记录，"
            "且用户原话未指明业务模块或对象角色（非默认约定词）。不得只按单个模块静默作答或代选："
            "若是只读查询，请一并核对并分模块汇总各同名记录的对应信息（或调用 finish(status='need_input', options=[...]) 让用户点选目标模块）；"
            "若需打开单条详情或执行修改/状态变更，必须先调用 finish(status='need_input', options=[...]) 让用户点选目标模块】"
        )
    return deduped, [], banner, options


def sibling_entities_in_module(entity: str, target_module: str) -> tuple[str, ...]:
    """Return homonym sibling entities of `entity` that belong to `target_module`."""
    clean = str(entity or "").strip().strip("/")
    fam = _ENTITY_TO_FAMILY.get(clean)
    if fam is None or not target_module or target_module == "hub":
        return ()
    _fam_id, _nouns, members = fam
    return tuple(m for m in members if m != clean and entity_module(m) == target_module)


_WRITE_VERB_RE = re.compile(
    r"新建|新增|创建|添加|发布|修改|编辑|更新|更改|改成|改为|设为|删除|停用|启用|关闭|审批"
)
_UNCERTAIN_REPLY_RE = re.compile(
    r"不清楚|不知道|不确定|说不准"
)
_CLARIFY_DISMISS_RE = re.compile(
    r"随便|都行|你决定|确认|就是这|改这|都改"
)


class HubWriteAmbiguity(tuple):
    """Typed cross-module write ambiguity result (2-tuple compatible: ``(message, choices)``)."""

    def __new__(cls, message: str, choices: tuple[str, ...], *, error_code: str):
        obj = super().__new__(cls, (message, choices))
        obj.message = message
        obj.choices = choices
        obj.error_code = error_code
        return obj


def check_hub_cross_module_write_ambiguity(
    *,
    entity: str,
    is_create: bool,
    target_name: str = "",
    supplied_keys: set[str] | frozenset[str] = frozenset(),
    obs_or_route: object = None,
    current_request: str = "",
    earlier_requests: tuple[str, ...] = (),
    turn_targets: dict[str, set[str]] | None = None,
    sibling_record_checker=None,
    labels: dict[str, str] | None = None,
) -> HubWriteAmbiguity | None:
    """Check whether a write proposal initiated from `/index` has unresolved cross-module ambiguity."""
    clean_ent = str(entity or "").strip().strip("/")
    if not clean_ent or clean_ent == "system/dept":
        return None
    page_mod = route_module(obs_or_route)
    if page_mod != "hub":
        return None

    fam = _ENTITY_TO_FAMILY.get(clean_ent)
    if fam is None:
        return None
    _fam_id, shared_nouns, members = fam
    fam_modules = {entity_module(m) for m in members if entity_module(m)}
    ent_mod = entity_module(clean_ent)

    # Check Layer 2 explicit cues across all modules in this homonym family
    prompt_mods = resolve_prompt_module_clues(current_request, fam_modules)
    if len(prompt_mods) == 1:
        cued_mod = next(iter(prompt_mods))
        if cued_mod == ent_mod:
            return None
        # User's prompt explicitly cued a DIFFERENT sibling module (e.g. OA 置顶 vs system/notice)!
        cued_siblings = [m for m in members if entity_module(m) == cued_mod]
        if cued_siblings:
            sib_str = " / ".join(cued_siblings)
            mod_lbl = MODULE_LABELS.get(cued_mod, cued_mod)
            return HubWriteAmbiguity(
                f"用户原话中的业务特征指向【{mod_lbl}】（{sib_str}），而非当前提案的 {clean_ent}；"
                f"请改用 {sib_str} 对应的写入操作办理，无需向用户重复追问。",
                (),
                error_code="wrong_module_for_cue",
            )

    clean_target = re.sub(r"\s*[（(][^（）()]*[）)]\s*$", "", str(target_name or "").strip()).strip()
    sibling_exact_entities: list[str] = []
    if not is_create and clean_target and callable(sibling_record_checker):
        for sib in members:
            sib_mod = entity_module(sib)
            if sib == clean_ent or sib_mod == ent_mod:
                continue
            try:
                if sibling_record_checker(sib, clean_target):
                    sibling_exact_entities.append(sib)
            except _FATAL_PROBE_ERRORS:
                raise
            except Exception:
                continue

    combined_prompt = "\n".join((*earlier_requests, current_request))
    if not is_create and len(prompt_mods) != 1 and labels:
        matched_exact = [clean_ent, *sibling_exact_entities]
        if len(matched_exact) >= 2:
            noun_ent, noun_word = resolve_unique_label_noun_entity(combined_prompt, matched_exact, labels)
            if noun_ent and noun_ent != clean_ent:
                ent_lbl = labels.get(noun_ent, noun_ent)
                return HubWriteAmbiguity(
                    f"用户原话使用「{noun_word}」，同名记录中仅「{ent_lbl}（{noun_ent}）」名称直接匹配，"
                    f"而非当前提案的 {clean_ent}；请改为操作 {noun_ent}。",
                    (),
                    error_code="wrong_module_for_cue",
                )
            if noun_ent == clean_ent:
                return None

    if earlier_requests:
        earlier_mods: set[str] = set()
        for req in earlier_requests:
            earlier_mods |= resolve_prompt_module_clues(req, fam_modules)
        if len(earlier_mods) == 1 and next(iter(earlier_mods)) == ent_mod:
            return None
        if is_create:
            return None
        if _UNCERTAIN_REPLY_RE.search(current_request) and not _CLARIFY_DISMISS_RE.search(current_request):
            masked_combined = mask_literal_payloads(combined_prompt)
            convention_matched = any(
                term in masked_combined and clean_ent == default_ent
                for term, default_ent in _CONVENTION_HUB_DEFAULTS
            )
            if not convention_matched and sibling_exact_entities:
                return HubWriteAmbiguity(
                    "用户已明确表示不清楚目标模块，且多个模块存在同名记录；不得擅自择一写入，"
                    "请直接调用 finish(status='cannot', ...) 如实说明无法确认目标模块并终止写入。",
                    (),
                    error_code="unresolved_module_ambiguity",
                )
        if (
            len(earlier_requests) >= 2
            or any(_WRITE_VERB_RE.search(req) for req in earlier_requests)
            or _CLARIFY_DISMISS_RE.search(current_request)
        ):
            return None

    # Check exclusive input keys for create
    excl_keys = _EXCLUSIVE_CREATE_INPUT_KEYS.get(clean_ent, frozenset())
    if supplied_keys and (supplied_keys & excl_keys):
        return None

    # Check Layer 1 (turn_targets single-module read lock, ONLY if only one module in the family was read)
    if turn_targets:
        fam_read_mods = {
            entity_module(prefix)
            for prefix, ids in turn_targets.items()
            if ids and entity_module(prefix) in fam_modules
        }
        # Note: if the agent itself only read one module without prompt cues on `/index`, that is the
        # agent guessing, NOT user intent — so on `/index` we only exempt if sibling tables do NOT
        # contain the record (checked below for update) or if prompt cues resolved it above.
        _ = fam_read_mods

    if is_create:
        peers = _CREATE_COLLISION_PEERS.get(clean_ent)
        if not peers:
            return None
        if not any(noun in current_request for noun in shared_nouns):
            return None
        choices = tuple(label for _pe, label in peers[:4])
        return HubWriteAmbiguity(
            f"当前在应用首页（/index），用户未指明所属业务模块，且「{shared_nouns[0]}」在多个模块均可新建；"
            "请调用 finish(status='need_input', answer=..., options=[...]) 提供以下模块选项让用户点选后再执行写入：",
            choices,
            error_code="cross_module_ambiguous",
        )

    # Update / status on `/index`: only ask if another sibling module ALSO has an exact-name record!
    if not clean_target or not callable(sibling_record_checker):
        return None
    if not sibling_exact_entities:
        return None
    matched_choices: list[str] = [
        f"{MODULE_LABELS.get(ent_mod, ent_mod)} · {clean_target}（{clean_ent}）"
    ]
    for sib in sibling_exact_entities:
        sib_mod = entity_module(sib)
        matched_choices.append(
            f"{MODULE_LABELS.get(sib_mod, sib_mod)} · {clean_target}（{sib}）"
        )
    return HubWriteAmbiguity(
        f"当前在应用首页（/index），名称「{clean_target}」在多个业务模块均存在同名记录且提示词未指明模块；"
        "请勿静默代选，调用 finish(status='need_input', answer=..., options=[...]) 提供以下候选让用户点选：",
        tuple(matched_choices[:4]),
        error_code="cross_module_ambiguous",
    )


__all__ = [
    "HOMONYM_ENTITY_FAMILIES",
    "MODULE_LABELS",
    "check_hub_cross_module_write_ambiguity",
    "dedup_record_hits",
    "entity_module",
    "extract_clean_route",
    "mask_literal_payloads",
    "prioritize_find_record_hits",
    "resolve_effective_module",
    "resolve_prompt_module_clues",
    "resolve_session_module_lock",
    "resolve_unique_label_noun_entity",
    "route_module",
    "sibling_entities_in_module",
]
