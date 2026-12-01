"""Write catalog compilation, mode pruning, UI metadata caching, and write directory extracted verbatim from `convention_writes.py`."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace
import os
from pathlib import Path
import re
from threading import RLock

from web_operation_agent.business.compiled_writes import (
    CompiledCreateSpec,
    is_rejected_ui_sentinel,
)
from web_operation_agent.business.convention_writes import (
    CompanionWriteSpec,
    ConventionUpdateSpec,
    WriteRouteCapability,
)

from ..rules.compiled_write_source import compile_yudao_write_catalog
from .write_definitions import RECORD_CONTRACTS
from .write_status_ops import ERP_DOCUMENT_ENTITIES


YUDAO_WRITE_ROUTE_CAPABILITY = WriteRouteCapability(
    compiled_api_writes=True,
    inline_row_status_submit=True,
    page_form_mode="prefill_handoff",
)
YUDAO_SKILLS_ONLY_WRITE_ROUTE_CAPABILITY = WriteRouteCapability(
    compiled_api_writes=False,
    inline_row_status_submit=True,
    page_form_mode="prefill_handoff",
)
COMPILED_WRITES_MODES = frozenset({"full", "clean_flat", "skills_only"})
_CLEAN_FLAT_EXCLUDED_PREFIXES = ("ai/", "im/", "mp/", "infra/", "pay/", "statistics/", "iot/")
_ORPHAN_SUBROW_RE = re.compile(r"-(?:line|lines|detail|details)|-plan-(?:machinery|subject)$")
_UNBOUND_FK_FIELD_RE = re.compile(r"(?:Id|Ids)$")


def get_compiled_writes_mode() -> str:
    """Resolve `WOA_COMPILED_WRITES_MODE` (`clean_flat` default | `full` | `skills_only`)."""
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
    return YUDAO_WRITE_ROUTE_CAPABILITY


ENABLE_CAT5_MASTER_DETAIL_CREATES: bool = True

_CACHE_LOCK = RLock()
_COMPILE_SINGLEFLIGHT_LOCK = RLock()
_COMPILED_SPECS_CACHE: OrderedDict[tuple[int, int, int, str, bool, str], dict] = OrderedDict()
_DOCS_OBJECT_CACHE: OrderedDict[tuple[int, bool, str], tuple[object, bool, dict]] = OrderedDict()
_WRITE_DIR_CACHE: OrderedDict[tuple[int, bool, bool, str], tuple[object, list[dict]]] = OrderedDict()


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

