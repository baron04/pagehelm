"""Static compiler deriving 4-category API write specs from Yudao Java AST, OpenAPI, and Vue/TS UI."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
import re
from threading import RLock

from web_operation_agent.business.compiled_writes import (
    CompiledAggregateUpdateSpec,
    CompiledChildCollectionSpec,
    CompiledCreateSpec,
    CompiledFieldDefault,
    CompiledRelationSpec,
    is_rejected_ui_sentinel,
)
from web_operation_agent.business.convention_writes import (
    CompanionWriteSpec,
    ConventionFieldSpec,
    ConventionUpdateSpec,
    TwoStateStatusSpec,
    ValidationRuleSpec,
)

from .compiled_write_java_analysis import (
    ControllerEndpointAST,
    JavaFieldAST,
    JavaVOAST,
    _BLOCKED_ENTITY_PREFIXES,
    _CAMEL_TO_KEBAB_RE,
    _COMPILED_ALL_CACHE,
    _COMPILED_ALL_LOCK,
    _DANGEROUS_SERVICE_TYPES,
    _NAME_CANDIDATES,
    _SCHEMA_DESC_RE,
    _SECRET,
    _VOLATILE,
    _analyze_service_method,
    _collect_do_fields,
    _collect_table_mappings,
    _compile_vue_create_defaults,
    _index_java_tree,
    is_child_delete_unsafe,
)
from .compiled_write_ref_inference import (
    _compile_f2_ref_indexes,
    _infer_extended_reference,
    _infer_f2_reference,
)


def _deref(schema, schemas: dict) -> dict:
    if not isinstance(schema, dict):
        return {}
    ref = schema.get("$ref")
    return schemas.get(ref.rsplit("/", 1)[-1], {}) if isinstance(ref, str) else schema


def _resp_schema_props(op: dict, schemas: dict) -> dict:
    try:
        outer_raw = next(iter(op["responses"]["200"]["content"].values()))["schema"]
    except (KeyError, StopIteration, TypeError, AttributeError):
        return {}
    outer = _deref(outer_raw, schemas)
    data_raw = (outer.get("properties") or {}).get("data") or {}
    data_schema = _deref(data_raw, schemas)
    if data_schema.get("type") == "array":
        data_schema = _deref(data_schema.get("items") or {}, schemas)
    return data_schema.get("properties") or {}


def _resolved_resp_props(
    get_path: str,
    get_op: dict,
    schemas: dict,
    ctrl_endpoints: dict[str, ControllerEndpointAST],
    vo_map: dict[str, JavaVOAST],
) -> tuple[dict, JavaVOAST | None]:
    """Return top-level detail response props, synthesizing from package-scoped Java VO when OpenAPI collided."""
    resp_props = _resp_schema_props(get_op, schemas)
    get_ep = ctrl_endpoints.get(f"Get:{get_path}") if get_path else None
    resp_java_vo = vo_map.get(get_ep.response_type) if get_ep and get_ep.response_type else None
    if resp_java_vo and any(f.name not in resp_props for f in resp_java_vo.fields if f.name != "id"):
        resp_props = _synthesize_props_from_java_vo(resp_java_vo, schemas, resp_props)
    return resp_props, resp_java_vo


def _clean_desc_label(desc: str) -> str:
    if not desc:
        return ""
    head = re.split(r"[，,；;（(。!！\n]", desc.strip(), maxsplit=1)[0].strip()
    return head[:40] if 0 < len(head) <= 40 else ""


def _infer_f2_or_extended_ref(
    entity: str,
    fname: str,
    kind: str,
    desc: str,
    available_paths: set[str],
    f2_ctx: dict | None = None,
) -> str:
    ref = _infer_extended_reference(entity, fname, kind, desc, available_paths)
    if ref or not f2_ctx:
        return ref
    return _infer_f2_reference(
        entity,
        fname,
        kind,
        f2_ctx.get("ep_ast"),
        source=f2_ctx.get("source"),
        svc_by_iface=f2_ctx.get("svc_by_iface") or {},
        parsed_svc_cache=f2_ctx.get("parsed_svc_cache") or {},
        listable_entities=f2_ctx.get("listable_entities") or set(),
        unique_svc_entity=f2_ctx.get("unique_svc_entity") or {},
        ui_field_refs=f2_ctx.get("ui_field_refs") or {},
    )


def _detect_1n_readback_projection(
    fname: str,
    raw_fp: dict,
    resp_props: dict,
    schemas: dict,
) -> tuple[str, str]:
    """Detect ``(resp_collection_key, item_id_key)`` for an ``*Ids`` field projected from child rows."""
    if not fname.endswith("Ids") or len(fname) <= 3:
        return ()
    fp = _deref(raw_fp, schemas)
    if fp.get("type") != "array":
        return ()
    it_d = _deref(fp.get("items") or {}, schemas)
    if it_d.get("type") not in {"integer", "number", "string"}:
        return ()
    stem = fname[:-3]
    cands: list[tuple[str, str]] = []
    for col_name, raw_col in resp_props.items():
        col_d = _deref(raw_col, schemas)
        if col_d.get("type") != "array":
            continue
        col_item = _deref(col_d.get("items") or {}, schemas)
        col_props = col_item.get("properties") or {}
        if not col_props:
            continue
        col_sing = col_name[:-1] if col_name.endswith("s") else col_name
        if not col_sing or not stem.lower().startswith(col_sing.lower()):
            continue
        rem = stem[len(col_sing):]
        key_cands = []
        if rem:
            key_cands.append(rem[0].lower() + rem[1:] + "Id")
        key_cands.extend((f"{stem}Id", f"{col_sing}Id", "id"))
        for kc in key_cands:
            if kc in col_props and kc != "id":
                cands.append((col_name, kc))
                break
    return cands[0] if len(cands) == 1 else ()


def _build_field_spec(
    entity: str,
    fname: str,
    raw_prop: dict,
    *,
    schemas: dict,
    available_paths: set[str],
    java_field: JavaFieldAST | None,
    req_required: set[str],
    ent_labels: dict[str, str],
    ent_dicts: dict[str, str],
    ent_scales: dict[str, tuple[int, str]],
    has_java_vo: bool,
    status_in_status_specs: bool,
    known_java_enums: frozenset[str] = frozenset(),
    readback_projection: tuple[str, str] = (),
    derived_display_fields: tuple[str, ...] = (),
    f2_ctx: dict | None = None,
) -> ConventionFieldSpec | None:
    prop = _deref(raw_prop, schemas)
    desc = str(prop.get("description") or raw_prop.get("description") or "")
    lbl = ent_labels.get(fname) or _clean_desc_label(desc)
    if _SECRET.search(fname) or _SECRET.search(desc) or _SECRET.search(lbl):
        return None
    ptype = prop.get("type")
    pformat = prop.get("format") or ""
    if "$ref" in raw_prop or ptype == "object":
        return None

    date_kind = java_field.date_kind if java_field else ""
    if ptype == "array":
        items_raw = prop.get("items") or {}
        items = _deref(items_raw, schemas)
        if "$ref" in items_raw or items.get("type") not in {"integer", "string", "number"}:
            return None
        java_elem = java_field.list_element_class if java_field else ""
        if items.get("type") == "string" and java_elem not in {"Long", "Integer", "Short", "Byte"}:
            kind = "string_array"
        else:
            kind = "id_array"
    elif date_kind == "epoch_ms" or (ptype == "string" and pformat == "date-time"):
        kind = "integer"
        date_kind = "epoch_ms"
    elif date_kind == "date" or (ptype == "string" and pformat == "date"):
        kind = "string"
        date_kind = "date"
    elif ptype in {"string", "integer", "number", "boolean"}:
        kind = ptype
    else:
        return None

    is_req = java_field.required if (has_java_vo and java_field is not None) else (fname in req_required)
    unit_scale, display_unit = ent_scales.get(fname, (1, ""))
    if unit_scale == 1 and kind == "integer" and re.search(r"单位\s*[：:（(]?\s*分\b", desc):
        unit_scale, display_unit = 100, "元"

    enum_type = ent_dicts.get(fname, "")
    if not enum_type and java_field is not None and java_field.enum_class and java_field.enum_class in known_java_enums:
        enum_type = f"__java_enum__:{java_field.enum_class}"
    if (not enum_type and fname == "status" and kind == "integer" and not status_in_status_specs
            and ("CommonStatusEnum" in desc or "开启状态" in desc or "启用状态" in desc)):
        enum_type = "common_status"

    ref_entity = _infer_f2_or_extended_ref(entity, fname, kind, desc, available_paths, f2_ctx)
    max_len = prop.get("maxLength") if type(prop.get("maxLength")) is int else None
    min_val = prop.get("minimum") if type(prop.get("minimum")) in (int, float) else None
    max_val = prop.get("maximum") if type(prop.get("maximum")) in (int, float) else None
    min_len = prop.get("minLength") if type(prop.get("minLength")) is int and prop.get("minLength") > 0 else None
    if java_field is not None:
        if min_val is None and java_field.minimum is not None:
            min_val = java_field.minimum
        if max_val is None and java_field.maximum is not None:
            max_val = java_field.maximum
        if min_len is None and java_field.min_length is not None:
            min_len = java_field.min_length
        if max_len is None and java_field.max_length is not None:
            max_len = java_field.max_length
    try:
        return ConventionFieldSpec(
            name=fname,
            kind=kind,
            label=lbl,
            required=is_req,
            max_length=max_len,
            minimum=min_val,
            maximum=max_val,
            min_length=min_len,
            enum_type=enum_type,
            reference_entity=ref_entity,
            unit_scale=unit_scale,
            display_unit=display_unit,
            date_kind=date_kind,
            is_hierarchy_parent=(fname == "parentId"),
            readback_projection=readback_projection,
            derived_display_fields=derived_display_fields,
        )
    except ValueError:
        return None


def _compile_child_collection(
    entity: str,
    col_name: str,
    raw_arr_prop: dict,
    *,
    schemas: dict,
    available_paths: set[str],
    vo_map: dict[str, JavaVOAST],
    java_list_elem_vo: str,
    resp_list_elem_vo: str = "",
    resp_arr_prop: dict,
    ent_labels: dict[str, str],
    ent_dicts: dict[str, str],
    ent_scales: dict[str, tuple[int, str]],
    depth: int = 1,
    known_java_enums: frozenset[str] = frozenset(),
    f2_ctx: dict | None = None,
) -> CompiledChildCollectionSpec | None:
    if depth > 2:
        return None
    arr_schema = _deref(raw_arr_prop, schemas)
    item_schema = _deref(arr_schema.get("items") or {}, schemas)
    item_props = item_schema.get("properties") or {}
    if not item_props:
        return None
    java_vo = vo_map.get(java_list_elem_vo)
    java_fields = {f.name: f for f in java_vo.fields} if java_vo else {}
    # If OpenAPI's shared schema name ("Item") collided with another module, reconstruct from Java fields!
    if java_vo and any(k not in item_props for k in java_fields if k != "id"):
        item_props = _synthesize_props_from_java_vo(java_vo, schemas, item_props)

    resp_item_schema = _deref((_deref(resp_arr_prop, schemas).get("items") or {}), schemas)
    resp_item_props = resp_item_schema.get("properties") or {}
    resp_java_vo = vo_map.get(resp_list_elem_vo) if resp_list_elem_vo else None
    resp_java_fields = {f.name: f for f in resp_java_vo.fields} if resp_java_vo else {}
    if resp_java_vo and any(k not in resp_item_props for k in resp_java_fields if k != "id"):
        resp_item_props = _synthesize_props_from_java_vo(resp_java_vo, schemas, resp_item_props)
    req_required = set(item_schema.get("required") or ())

    fields: list[ConventionFieldSpec] = []
    subcollections: list[CompiledChildCollectionSpec] = []
    computed: set[str] = set()
    req_add: list[str] = []

    for fname, f_raw in item_props.items():
        if fname == "id":
            continue
        f_schema = _deref(f_raw, schemas)
        jf = java_fields.get(fname)
        rjf = resp_java_fields.get(fname)
        if f_schema.get("type") == "array":
            it_raw = f_schema.get("items") or {}
            it_deref = _deref(it_raw, schemas)
            if "$ref" in it_raw or it_deref.get("type") == "object" or (jf and jf.list_element_class in vo_map):
                if depth == 2:
                    return None
                sub_col = _compile_child_collection(
                    entity,
                    fname,
                    f_raw,
                    schemas=schemas,
                    available_paths=available_paths,
                    vo_map=vo_map,
                    java_list_elem_vo=(jf.list_element_class if jf else ""),
                    resp_list_elem_vo=(rjf.list_element_class if rjf else ""),
                    resp_arr_prop=resp_item_props.get(fname) or {},
                    ent_labels=ent_labels,
                    ent_dicts=ent_dicts,
                    ent_scales=ent_scales,
                    depth=depth + 1,
                    known_java_enums=known_java_enums,
                    f2_ctx=f2_ctx,
                )
                if sub_col is None:
                    return None
                subcollections.append(sub_col)
                continue
        if resp_item_props and fname not in resp_item_props:
            # Skip unverified write-only fields unless explicit known match
            continue
        f_spec = _build_field_spec(
            entity,
            fname,
            f_raw,
            schemas=schemas,
            available_paths=available_paths,
            java_field=jf,
            req_required=req_required,
            ent_labels=ent_labels,
            ent_dicts=ent_dicts,
            ent_scales=ent_scales,
            has_java_vo=bool(java_vo),
            status_in_status_specs=False,
            known_java_enums=known_java_enums,
            f2_ctx=f2_ctx,
        )
        if f_spec is None:
            if jf and jf.required:
                return None
            continue
        fields.append(f_spec)
        if f_spec.required:
            req_add.append(f_spec.name)

    if not fields:
        return None
    for known_comp in ("taxPrice", "totalPrice", "totalProductPrice", "productUnitId"):
        if entity.startswith("erp/") and known_comp in item_props and known_comp not in req_add:
            computed.add(known_comp)
    if entity == "hrm/salary/change-template" and col_name == "options" and "name" in item_props:
        computed.add("name")
    if entity == "product/spu" and col_name == "skus" and "name" in item_props:
        computed.add("name")
    if entity == "promotion/point-activity" and col_name == "products":
        for known_comp in ("activityId", "activityStatus"):
            if known_comp in item_props:
                computed.add(known_comp)
        req_add = [r for r in req_add if r not in computed]
    if entity == "crm/business-status" and col_name == "statuses" and "sort" in item_props:
        computed.add("sort")
        req_add = [r for r in req_add if r != "sort"]
    if entity == "wms/item" and col_name == "skus" and "itemId" in item_props:
        computed.add("itemId")
        req_add = [r for r in req_add if r != "itemId"]
    lbl = _clean_desc_label(str(arr_schema.get("description") or raw_arr_prop.get("description") or "")) or col_name
    min_items = arr_schema.get("minItems") if type(arr_schema.get("minItems")) is int else (2 if col_name == "entries" and entity == "fms/voucher" else 0)
    return CompiledChildCollectionSpec(
        name=col_name,
        label=lbl,
        fields=tuple(fields),
        name_fields=tuple(k for k in ("name", "code", "digest", "productName", "subjectName", "label") if k in item_props or k in resp_item_props) or ("name",),
        min_items=min_items,
        required_on_add=tuple(req_add),
        server_computed_fields=frozenset(computed),
        subcollections=tuple(subcollections),
        volatile_fields=_VOLATILE,
    )


def _synthesize_props_from_java_vo(java_vo: JavaVOAST, schemas: dict, fallback_props: dict) -> dict:
    """Reconstruct properties dict from exact Java AST VO when OpenAPI schema name collided."""
    out: dict[str, dict] = {}
    for jf in java_vo.fields:
        m_desc = _SCHEMA_DESC_RE.search(jf.raw_annotations or "")
        own_desc = m_desc.group(1).strip() if m_desc else ""
        if jf.name in fallback_props and not fallback_props.get(jf.name, {}).get("$ref"):
            prop = dict(fallback_props[jf.name])
            if own_desc:
                prop["description"] = own_desc
            out[jf.name] = prop
            continue
        desc = own_desc or jf.name
        jt = jf.java_type.split("<", 1)[0].strip()
        if jt in {"Long", "Integer", "Short", "Byte", "long", "int"}:
            out[jf.name] = {"type": "integer", "description": desc}
        elif jt in {"BigDecimal", "Double", "Float", "double", "float"}:
            out[jf.name] = {"type": "number", "description": desc}
        elif jt in {"Boolean", "boolean"}:
            out[jf.name] = {"type": "boolean", "description": desc}
        elif jt == "LocalDateTime":
            out[jf.name] = {"type": "string", "format": "date-time", "description": desc}
        elif jt == "LocalDate":
            out[jf.name] = {"type": "string", "format": "date", "description": desc}
        elif jt == "String":
            out[jf.name] = {"type": "string", "description": desc}
        elif jt in {"List", "Set", "Collection"}:
            out[jf.name] = {"type": "array", "items": {"type": "integer"}, "description": desc}
    return out


def _classify_nested_columns(req_props: dict, schemas: dict) -> tuple[bool, list[tuple[str, dict]]]:
    has_opaque_object = False
    nested_cols: list[tuple[str, dict]] = []
    for fn, raw_fp in req_props.items():
        fp = _deref(raw_fp, schemas)
        if "$ref" in raw_fp or fp.get("type") == "object":
            has_opaque_object = True
            break
        if fp.get("type") == "array":
            it_raw = fp.get("items") or {}
            it_d = _deref(it_raw, schemas)
            if "$ref" in it_raw or it_d.get("type") == "object":
                nested_cols.append((fn, raw_fp))
    return has_opaque_object, nested_cols


def _service_required_child_cols(
    ep_ast: ControllerEndpointAST | None,
    col_names: set[str],
    parsed_svc_cache: dict[str, tuple[str, dict[str, str], dict[str, list[tuple[int, int, int]]]]],
) -> set[str]:
    """Detect child collections rejected when empty in Java create service or helper calls."""
    if ep_ast is None or not col_names or not ep_ast.service_iface or ep_ast.service_iface not in parsed_svc_cache:
        return set()
    masked, _svc_fields, sigs = parsed_svc_cache[ep_ast.service_iface]
    entry_spans = sigs.get(ep_ast.service_method) or ()
    if not entry_spans:
        return set()
    chunks = [masked[bs:be] for _s, bs, be in entry_spans]
    for mname, spans in sigs.items():
        if mname != ep_ast.service_method and any(mname in c for c in chunks):
            chunks.extend(masked[bs:be] for _s, bs, be in spans)
    body = "\n".join(chunks)
    required_cols: set[str] = set()
    for cname in col_names:
        cap = cname[0].upper() + cname[1:]
        if re.search(rf"(?:CollUtil|CollectionUtils|ObjectUtil)\.isEmpty\([^)]*\.get{re.escape(cap)}\s*\(", body):
            required_cols.add(cname)
        elif cname == "skus" and re.search(r"\bvalidateSkuList\s*\(", body):
            required_cols.add(cname)
    return required_cols


def _agg_server_computed_fields(entity: str, *, is_salary_special: bool = False) -> set[str]:
    computed: set[str] = set()
    if entity.startswith("erp/"):
        computed |= {"totalCount", "totalPrice", "totalProductPrice", "totalTaxPrice"}
        if entity not in {"erp/finance-receipt", "erp/finance-payment"}:
            computed.add("discountPrice")
    elif entity.startswith("wms/"):
        computed |= {"totalQuantity", "totalPrice", "totalAmount"}
    elif entity in {"oa/travel-reimbursement", "oa/reimbursement"}:
        computed |= {"days", "totalPrice", "invoiceCount"}
    elif entity == "crm/contract":
        computed |= {"totalPrice", "totalProductPrice"}
    elif entity == "fms/voucher":
        computed |= {"debitAmount", "creditAmount", "total"}
    elif entity == "product/spu":
        computed |= {"price", "marketPrice", "costPrice", "stock"}
    elif is_salary_special:
        computed |= {"regularSalary", "probationSalary", "changeType", "recordType"}
    return computed


def _has_unresolvable_required_page_param(entity: str, paths: dict) -> bool:
    """Return True when /page requires a parent task key and no unparametrized list endpoint exists."""
    page_op = (paths.get(f"/admin-api/{entity}/page") or {}).get("get")
    if not isinstance(page_op, dict):
        return False
    req_q = {
        p.get("name") for p in (page_op.get("parameters") or ())
        if isinstance(p, dict) and p.get("in") == "query" and p.get("required") is True
        and p.get("name") not in {"pageNo", "pageSize"}
    }
    if "taskId" not in req_q:
        return False
    for alt in ("list", "simple-list", "list-all-simple", "my-page"):
        alt_op = (paths.get(f"/admin-api/{entity}/{alt}") or {}).get("get")
        if not isinstance(alt_op, dict):
            continue
        alt_req = [
            p.get("name") for p in (alt_op.get("parameters") or ())
            if isinstance(p, dict) and p.get("in") == "query" and p.get("required") is True
            and p.get("name") not in {"pageNo", "pageSize"}
        ]
        if not alt_req:
            return False
    return True


def compile_yudao_write_catalog(
    *,
    docs: dict,
    source,
    ui,
    dedicated_creates: frozenset[str],
    dedicated_updates: frozenset[str],
    dedicated_statuses: frozenset[str],
    ui_metadata_fn,
    enable_cat5_master_detail_creates: bool = True,
) -> dict:
    """Compile all 4–5 write categories from Yudao OpenAPI + Java AST + Vue/TS form sources."""
    src_id = id(source) if source is not None else 0
    docs_id = id(docs)
    rel_key = str(getattr(source, "release", "")) if source is not None else ""
    cat5_flag = bool(enable_cat5_master_detail_creates)
    cache_key = (docs_id, src_id, rel_key, cat5_flag)
    with _COMPILED_ALL_LOCK:
        cached = _COMPILED_ALL_CACHE.get(cache_key)
        if cached is not None:
            _COMPILED_ALL_CACHE.move_to_end(cache_key)
            return cached
        return _compile_yudao_write_catalog_locked(
            docs=docs,
            source=source,
            ui=ui,
            dedicated_creates=dedicated_creates,
            dedicated_updates=dedicated_updates,
            dedicated_statuses=dedicated_statuses,
            ui_metadata_fn=ui_metadata_fn,
            cache_key=cache_key,
            enable_cat5_master_detail_creates=cat5_flag,
        )


def _compile_yudao_write_catalog_locked(
    *,
    docs: dict,
    source,
    ui,
    dedicated_creates: frozenset[str],
    dedicated_updates: frozenset[str],
    dedicated_statuses: frozenset[str],
    ui_metadata_fn,
    cache_key: tuple[int, int, str, bool],
    enable_cat5_master_detail_creates: bool = True,
) -> dict:
    paths = docs.get("paths") or {}
    schemas = (docs.get("components") or {}).get("schemas") or {}
    available_paths = set(paths.keys())

    vo_texts: list[tuple[str, str]] = []
    do_texts: list[tuple[str, str]] = []
    ctrl_texts: list[tuple[str, str]] = []
    svc_entries: list[tuple[str, str]] = []
    enum_labels: dict[str, dict[str, str]] = {}
    refusals: dict = {}
    if source is not None and getattr(source, "root", None):
        src_lock = getattr(source, "_instance_lock", None) or nullcontext()
        with src_lock:
            vo_texts = [
                (rel, source._read(rel))
                for path in source._java_files("VO.java")
                for rel in (source._relative(path),)
            ]
            do_texts = [
                (rel, source._read(rel))
                for path in source._java_files("DO.java")
                for rel in (source._relative(path),)
            ]
            ctrl_texts = [
                (rel, source._read(rel))
                for path in source._java_files("Controller.java")
                for rel in (source._relative(path),)
                if "/controller/app/" not in rel.replace("\\", "/")
            ]
            svc_entries = [
                (path.stem, source._read(source._relative(path)))
                for suffix in ("ServiceImpl.java", "ApiImpl.java")
                for path in source._java_files(suffix)
            ]
            if hasattr(source, "enum_value_labels"):
                enum_labels = source.enum_value_labels()
            if hasattr(source, "_server_rules"):
                refusals = source._server_rules()[1]
            elif hasattr(source, "_refusals") and hasattr(source, "_messages"):
                refusals = source._refusals(source._messages())
    elif source is not None:
        if hasattr(source, "enum_value_labels"):
            enum_labels = source.enum_value_labels()
        if hasattr(source, "_server_rules"):
            refusals = source._server_rules()[1]
        elif hasattr(source, "_refusals") and hasattr(source, "_messages"):
            refusals = source._refusals(source._messages())

    ui_labels, ui_dicts, ui_scales = ui_metadata_fn(source, ui)
    vo_map, ctrl_endpoints = _index_java_tree(source, vo_do_texts=[*vo_texts, *do_texts], ctrl_texts=ctrl_texts)
    do_fields = _collect_do_fields(source, do_texts=do_texts)
    _do_to_table, mapper_to_table = _collect_table_mappings(source, do_texts=do_texts)
    svc_by_iface = {
        stem[:-len("Impl")]: txt for stem, txt in svc_entries if stem.endswith("Impl")
    }
    parsed_svc_cache: dict[str, tuple[str, dict[str, str], dict[str, list[tuple[int, int, int]]]]] = {}
    listable_entities, entity_query_params, unique_svc_entity, ui_field_refs = _compile_f2_ref_indexes(
        paths, ctrl_endpoints, source, svc_by_iface, parsed_svc_cache, ui=ui,
    )

    def _companion_readback_hint(
        mapper_type: str,
        _table: str,
        main_ep_path: str,
        *,
        payload_fk_field: str = "",
        expect_field: str = "",
    ) -> tuple[str, str, str]:
        comp_ent = unique_svc_entity.get(mapper_type, "")
        main_ent = main_ep_path.rsplit("/", 1)[0] if "/" in main_ep_path else main_ep_path
        if not comp_ent or comp_ent == main_ent:
            return "", "", ""
        last_seg = main_ent.rsplit("/", 1)[-1]
        parts = [seg for seg in last_seg.split("-") if seg]
        if parts:
            camel_last = parts[0] + "".join(p.capitalize() for p in parts[1:])
            cq_cands = [f"{camel_last}Id"]
            if len(parts) > 1 and f"{parts[-1]}Id" not in cq_cands:
                cq_cands.append(f"{parts[-1]}Id")
            for cand_q in cq_cands:
                q_kebab = _CAMEL_TO_KEBAB_RE.sub("-", cand_q).lower()
                for tail in ("list", "simple-list", "list-all-simple", f"list-by-{q_kebab}", "page"):
                    op_dict = (paths.get(f"/admin-api/{comp_ent}/{tail}") or {}).get("get")
                    if not isinstance(op_dict, dict):
                        continue
                    params_list = [q for q in (op_dict.get("parameters") or ()) if isinstance(q, dict) and q.get("in") == "query"]
                    q_names = {q.get("name") for q in params_list if q.get("name")}
                    req_others = [
                        q.get("name") for q in params_list
                        if q.get("required") is True and q.get("name") not in {"pageNo", "pageSize", cand_q}
                    ]
                    if not req_others and cand_q in q_names:
                        return comp_ent, cand_q, ""
        if payload_fk_field and expect_field:
            comp_get = (paths.get(f"/admin-api/{comp_ent}/get") or {}).get("get")
            if isinstance(comp_get, dict):
                params_list = [q for q in (comp_get.get("parameters") or ()) if isinstance(q, dict) and q.get("in") == "query"]
                q_names = {q.get("name") for q in params_list if q.get("name")}
                req_others = [q.get("name") for q in params_list if q.get("required") is True and q.get("name") != "id"]
                if not req_others and "id" in q_names:
                    return comp_ent, f"payload:{payload_fk_field}", expect_field
        prop_op = (paths.get(f"/admin-api/{main_ent}/get-property") or {}).get("get")
        if isinstance(prop_op, dict):
            params_list = [q for q in (prop_op.get("parameters") or ()) if isinstance(q, dict) and q.get("in") == "query"]
            q_names = {q.get("name") for q in params_list if q.get("name")}
            req_others = [q.get("name") for q in params_list if q.get("required") is True and q.get("name") != "id"]
            if not req_others and "id" in q_names:
                p_props = _resp_schema_props(prop_op, schemas)
                comp_parts = [p for p in comp_ent.rsplit("/", 1)[-1].split("-") if p]
                comp_compact = "".join(comp_parts).lower()
                for pk, raw_p in p_props.items():
                    p_schema = _deref(raw_p, schemas)
                    if p_schema.get("type") != "array":
                        continue
                    pk_low = pk.lower().rstrip("s")
                    item_ref = str((p_schema.get("items") or {}).get("$ref") or "").rsplit("/", 1)[-1].lower()
                    if (comp_compact and comp_compact in item_ref) or (pk_low and pk_low in comp_parts):
                        return f"get-property:{main_ent}", "id", ""
        return "", "", ""

    def _validation_rules_for_fields(java_vo: JavaVOAST | None, active_names: set[str]) -> tuple[ValidationRuleSpec, ...]:
        if java_vo is None or not java_vo.validation_rules:
            return ()
        kept: list[ValidationRuleSpec] = []
        for rule in java_vo.validation_rules:
            if not set(rule.fields) <= active_names:
                continue
            if rule.condition_field and rule.condition_field not in active_names:
                continue
            kept.append(rule)
        return tuple(kept)
    known_java_enums = frozenset(k for k, v in enum_labels.items() if v)
    enum_by_snake = {
        re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", cls_name.removesuffix("Enum")).lower(): vals
        for cls_name, vals in enum_labels.items()
        if vals
    }

    def _resolve_enum_zero_label(f_spec: ConventionFieldSpec) -> str | None:
        et = f_spec.enum_type
        if not et:
            return None
        if et == "common_status":
            return "开启"
        if et.startswith("__java_enum__:"):
            cls_name = et.split(":", 1)[1]
            return (enum_labels.get(cls_name) or {}).get("0")
        vals = enum_by_snake.get(et)
        if vals and "0" in vals:
            return vals["0"]
        for k_snake, v_map in enum_by_snake.items():
            if (et.endswith("_" + k_snake) or k_snake.endswith("_" + et)) and "0" in v_map:
                return v_map["0"]
        return None

    def _filter_create_defaults(
        raw_defs: tuple[CompiledFieldDefault, ...],
        spec_map: dict[str, ConventionFieldSpec],
        java_fields: dict[str, JavaFieldAST] | None = None,
    ) -> tuple[CompiledFieldDefault, ...]:
        kept: list[CompiledFieldDefault] = []
        for d in raw_defs:
            f_sp = spec_map.get(d.field)
            if f_sp is None:
                continue
            jf_def = java_fields.get(d.field) if java_fields else None
            if d.value == [] and (
                (jf_def is not None and jf_def.non_empty)
                or (f_sp.min_length is not None and f_sp.min_length >= 1)
            ):
                continue
            if d.kind == "actor":
                kept.append(d)
                continue
            zero_lbl = _resolve_enum_zero_label(f_sp) if (f_sp.enum_type and not f_sp.reference_entity and str(d.value).strip() == "0") else None
            if is_rejected_ui_sentinel(
                d.value,
                is_fk=bool(f_sp.reference_entity),
                is_enum=bool(f_sp.enum_type),
                enum_zero_label=zero_lbl,
                is_hierarchy_parent=f_sp.is_hierarchy_parent,
            ):
                continue
            if zero_lbl and str(d.display).strip() in {"", "0"}:
                d = replace(d, display=zero_lbl)
            kept.append(d)
        return tuple(kept)

    form_defaults, form_child_defaults, vue_form_required, standalone_view_entities = _compile_vue_create_defaults(source, ui)

    creates: dict[str, CompiledCreateSpec] = {}
    java_create_required: dict[str, frozenset[str]] = {}
    update_get_props: dict[str, frozenset[str]] = {}
    excluded_create_reasons: dict[str, str] = {}
    updates: dict[str, ConventionUpdateSpec] = {}
    aggregates: dict[str, CompiledAggregateUpdateSpec] = {}
    statuses: dict[str, TwoStateStatusSpec] = {}
    relations: dict[str, tuple[CompiledRelationSpec, ...]] = {}
    immutable_fields: dict[str, frozenset[str]] = {}
    nonnull_refusals: dict[str, tuple[tuple[str, str], ...]] = {}

    def _blocked(entity: str) -> bool:
        return (
            any(entity == p or entity.startswith(p) for p in _BLOCKED_ENTITY_PREFIXES)
            or entity.endswith(("/permission", "-permission"))
        )

    # ------------------------------------------------------------------
    # Category 4a: Reversible two-state status toggles (dedicated + query/body/split/list-read)
    # ------------------------------------------------------------------
    common_synonyms = (
        ("启用", "开启"),
        ("正常", "开启"),
        ("停用", "关闭"),
        ("禁用", "关闭"),
        ("有效", "开启"),
        ("无效", "关闭"),
    )
    bool_synonyms = (
        ("开启", "开启"), ("启用", "开启"), ("打开", "开启"), ("设为默认", "开启"), ("显示", "开启"), ("置顶", "开启"), ("锁定", "开启"), ("冻结", "开启"), ("是", "开启"), ("true", "开启"),
        ("关闭", "关闭"), ("停用", "关闭"), ("取消", "关闭"), ("取消默认", "关闭"), ("隐藏", "关闭"), ("取消置顶", "关闭"), ("解锁", "关闭"), ("解冻", "关闭"), ("否", "关闭"), ("false", "关闭"),
    )
    for p, item in sorted(paths.items()):
        if not p.startswith("/admin-api/") or not isinstance(item, dict):
            continue
        ent_part = p[len("/admin-api/"):]
        if "/" not in ent_part:
            continue
        entity, tail = ent_part.rsplit("/", 1)
        if _blocked(entity) or entity in dedicated_statuses:
            continue
        put = item.get("put")
        if not isinstance(put, dict):
            continue
        try:
            resp_ref = next(iter(put["responses"]["200"]["content"].values()))["schema"].get("$ref", "")
        except (KeyError, StopIteration, TypeError, AttributeError):
            resp_ref = ""
        if not resp_ref.endswith("/CommonResultBoolean"):
            continue
        has_get = f"/admin-api/{entity}/get" in paths or f"/admin-api/{entity}/get-detail" in paths
        has_list = f"/admin-api/{entity}/list" in paths
        if not (has_get or has_list):
            continue
        read_path = "product/spu/get-detail" if entity == "product/spu" and f"/admin-api/{entity}/get-detail" in paths else (f"{entity}/get" if f"/admin-api/{entity}/get" in paths else "")
        read_list_path = f"{entity}/list" if not read_path and has_list else ""
        tag = ((put.get("tags") or [""])[0]).replace("管理后台 - ", "").strip() or entity
        resp_op = (paths.get(f"/admin-api/{read_path or read_list_path}") or {}).get("get") or {}
        resp_props, _ = _resolved_resp_props(read_path or read_list_path, resp_op, schemas, ctrl_endpoints, vo_map)
        name_fields = tuple(k for k in _NAME_CANDIDATES if k in resp_props) or ("name",)
        qparams = [q.get("name") for q in (put.get("parameters") or ()) if isinstance(q, dict) and isinstance(q.get("name"), str)]
        bprops: dict = {}
        if "requestBody" in put:
            try:
                bschema = _deref(next(iter(put["requestBody"]["content"].values()))["schema"], schemas)
                bprops = bschema.get("properties") or {}
            except (KeyError, StopIteration, TypeError, AttributeError):
                bprops = {}

        ep_st_any = ctrl_endpoints.get(f"Put:{ent_part}")
        st_side_effects: tuple[str, ...] = ()
        if ep_st_any is not None and source is not None and getattr(source, "root", None):
            st_safe, _, _, _, st_side_effects = _analyze_service_method(
                source,
                ep_st_any,
                svc_by_iface=svc_by_iface,
                parsed_svc_cache=parsed_svc_cache,
                mode="status",
            )
            if not st_safe:
                continue
            if tail == "enable" and f"Put:{entity}/disable" in ctrl_endpoints:
                dis_safe, _, _, _, dis_effects = _analyze_service_method(
                    source,
                    ctrl_endpoints[f"Put:{entity}/disable"],
                    svc_by_iface=svc_by_iface,
                    parsed_svc_cache=parsed_svc_cache,
                    mode="status",
                )
                if not dis_safe:
                    continue
                st_side_effects = tuple(dict.fromkeys((*st_side_effects, *dis_effects)))

        if tail == "update-status":
            if "ids" in bprops or "statusId" in bprops or "processStatus" in qparams or "stopReason" in bprops:
                continue
            if "accountSetId" in bprops and entity != "fms/config/auxiliary-item":
                continue
            param_mode = "query" if ("status" in qparams and not bprops) else "body"
            if entity == "product/spu":
                statuses[entity] = TwoStateStatusSpec(
                    entity=entity,
                    label=tag,
                    states=(("上架", 1), ("下架", 0)),
                    name_fields=name_fields,
                    volatile_fields=_VOLATILE,
                    synonyms=(("开启", "上架"), ("启用", "上架"), ("关闭", "下架"), ("停用", "下架")),
                    action_path=ent_part,
                    param_mode="body",
                    read_path=read_path,
                    side_effects=st_side_effects,
                )
            elif ("id" in bprops and "status" in bprops) or ("id" in qparams and "status" in qparams):
                # Require verified two-state CommonStatusEnum (exclude ErpAuditStatus & multi-stage workflow enums)
                ep_st = ep_st_any
                req_vo_st = vo_map.get(ep_st.request_vo) if ep_st and ep_st.request_vo else None
                status_enums = [f.enum_class for f in req_vo_st.fields if f.name == "status" and f.enum_class] if req_vo_st else []
                verified_common = "CommonStatusEnum" in status_enums
                if not verified_common and source is not None and not status_enums:
                    svc_cand_stem = None
                    if ep_st and ep_st.service_iface:
                        svc_cand_stem = ep_st.service_iface + "Impl"
                    ent_slug = re.sub(r"[^a-z0-9]", "", entity.lower())
                    for sf_stem, stxt in svc_entries:
                        stem_l = re.sub(r"[^a-z0-9]", "", sf_stem.removesuffix("ServiceImpl").lower())
                        if (svc_cand_stem and sf_stem == svc_cand_stem) or (ent_slug and stem_l.endswith(ent_slug)):
                            if "CommonStatusEnum" in stxt and not re.search(
                                r"(?:AuditStatus|CandidateStatus|PostStatus|BusinessEndStatus)\w*Enum", stxt
                            ):
                                verified_common = True
                                break
                if not verified_common and source is not None:
                    continue
                statuses[entity] = TwoStateStatusSpec(
                    entity=entity,
                    label=tag,
                    states=(("开启", 0), ("关闭", 1)),
                    name_fields=name_fields,
                    volatile_fields=_VOLATILE,
                    synonyms=common_synonyms,
                    action_path=ent_part,
                    param_mode=param_mode,
                    read_path=read_path,
                    read_list_path=read_list_path,
                    side_effects=st_side_effects,
                )
        elif tail == "update-default-status" and "id" in qparams and "defaultStatus" in qparams:
            statuses[entity] = TwoStateStatusSpec(
                entity=entity,
                label=tag,
                states=(("开启", True), ("关闭", False)),
                status_field="defaultStatus",
                name_fields=name_fields,
                volatile_fields=_VOLATILE,
                synonyms=bool_synonyms,
                action_path=ent_part,
                param_mode="query",
                status_param="defaultStatus",
                read_path=read_path,
                read_list_path=read_list_path,
                side_effects=st_side_effects,
            )
        elif tail in {"update-enabled", "update-visible", "update-frozen", "update-favorite", "update-conversation-pinned", "update-brokerage-enable", "mute-all"}:
            if entity in statuses:
                continue
            bool_key = next(
                (k for k, v in bprops.items() if k != "id" and _deref(v, schemas).get("type") == "boolean"),
                None,
            )
            if "id" in bprops and len(bprops) == 2 and bool_key:
                status_field = "brokerageEnabled" if tail == "update-brokerage-enable" and "brokerageEnabled" in resp_props else bool_key
                extra_vol = frozenset({"brokerageTime"}) if tail == "update-brokerage-enable" else frozenset()
                statuses[entity] = TwoStateStatusSpec(
                    entity=entity,
                    label=tag,
                    states=(("开启", True), ("关闭", False)),
                    status_field=status_field,
                    name_fields=name_fields,
                    volatile_fields=_VOLATILE | extra_vol,
                    synonyms=bool_synonyms,
                    action_path=ent_part,
                    param_mode="body",
                    status_param=bool_key,
                    read_path=read_path,
                    read_list_path=read_list_path,
                    side_effects=st_side_effects,
                )
        elif tail == "update-state" and "id" in bprops and "state" in bprops and len(bprops) == 2:
            statuses[entity] = TwoStateStatusSpec(
                entity=entity,
                label=tag,
                states=(("开启", 1), ("关闭", 2)),
                status_field="deploymentState" if "deploymentState" in resp_props else "state",
                name_fields=name_fields,
                volatile_fields=_VOLATILE,
                synonyms=common_synonyms,
                action_path=ent_part,
                param_mode="body",
                status_param="state",
                read_path=read_path,
                read_list_path=read_list_path,
                side_effects=st_side_effects,
            )
        elif tail == "enable" and f"/admin-api/{entity}/disable" in paths and "id" in qparams:
            statuses[entity] = TwoStateStatusSpec(
                entity=entity,
                label=tag,
                states=(("开启", 1), ("关闭", 0)),
                status_field="status",
                name_fields=name_fields,
                volatile_fields=_VOLATILE,
                synonyms=common_synonyms,
                action_path=ent_part,
                second_action_path=f"{entity}/disable",
                param_mode="query",
                read_path=read_path,
                read_list_path=read_list_path,
                side_effects=st_side_effects,
            )

    # ------------------------------------------------------------------
    # Category 4b: Idempotent relation set / single-FK assignment specs
    # ------------------------------------------------------------------
    rel_registry = [
        CompiledRelationSpec(
            entity="system/user", label="用户", relation="roleIds", relation_label="分配角色",
            target_entity="system/role", action_path="system/permission/assign-user-role",
            read_path="system/permission/list-user-roles", target_param="userId", items_param="roleIds",
            param_mode="body", http_method="POST", aliases=("role", "roles", "角色"),
        ),
        CompiledRelationSpec(
            entity="system/role", label="角色", relation="menuIds", relation_label="分配菜单权限",
            target_entity="system/menu", action_path="system/permission/assign-role-menu",
            read_path="system/permission/list-role-menus", target_param="roleId", items_param="menuIds",
            param_mode="body", http_method="POST", aliases=("menu", "menus", "菜单", "权限"),
        ),
        CompiledRelationSpec(
            entity="trade/delivery/pick-up-store", label="自提门店", relation="verifyUserIds", relation_label="核销员",
            target_entity="system/user", action_path="trade/delivery/pick-up-store/bind",
            read_path="trade/delivery/pick-up-store/get", target_param="id", items_param="verifyUserIds",
            param_mode="body", http_method="POST", read_field="verifyUserIds", target_id_param="id",
            aliases=("verifyUsers", "核销员", "绑定核销员"),
        ),
        CompiledRelationSpec(
            entity="oa/note", label="记事本笔记", relation="receiverUserIds", relation_label="共享成员",
            target_entity="system/user", action_path="oa/note/update-share",
            read_path="oa/note/get", target_param="id", items_param="receiverUserIds",
            param_mode="body", http_method="PUT", read_field="receiverUserIds", target_id_param="id",
            name_fields=("title", "name"), aliases=("share", "共享", "接收人"),
        ),
        CompiledRelationSpec(
            entity="hrm/recruit/candidate", label="招聘候选人", relation="postId", relation_label="应聘职位",
            target_entity="hrm/recruit/post", action_path="hrm/recruit/candidate/update-post",
            read_path="hrm/recruit/candidate/get", target_param="id", items_param="postId",
            param_mode="body", http_method="PUT", single_value=True, read_field="postId", target_id_param="id",
            aliases=("post", "职位", "应聘职位"),
        ),
        CompiledRelationSpec(
            entity="hrm/recruit/candidate", label="招聘候选人", relation="channelId", relation_label="招聘渠道",
            target_entity="hrm/recruit/channel", action_path="hrm/recruit/candidate/update-channel",
            read_path="hrm/recruit/candidate/get", target_param="id", items_param="channelId",
            param_mode="body", http_method="PUT", single_value=True, read_field="channelId", target_id_param="id",
            aliases=("channel", "渠道", "招聘渠道"),
        ),
        CompiledRelationSpec(
            entity="hrm/insurance/employee-info", label="员工社保信息", relation="schemeId", relation_label="参保方案",
            target_entity="hrm/insurance/scheme", action_path="hrm/insurance/employee-info/update-scheme",
            read_path="hrm/insurance/employee-info/get", target_param="employeeId", items_param="schemeId",
            param_mode="body", http_method="PUT", single_value=True, id_field="employeeId",
            read_field="schemeId", target_id_param="employeeId", name_fields=("employeeName", "name"),
            aliases=("scheme", "方案", "参保方案"),
        ),
        CompiledRelationSpec(
            entity="member/user", label="会员用户", relation="levelId", relation_label="会员等级",
            target_entity="member/level", action_path="member/user/update-level",
            read_path="member/user/get", target_param="id", items_param="levelId",
            param_mode="body", http_method="PUT", single_value=True, read_field="levelId", target_id_param="id",
            name_fields=("nickname", "name"), aliases=("level", "等级", "会员等级"),
        ),
        CompiledRelationSpec(
            entity="oa/file-node", label="云盘节点", relation="parentId", relation_label="父级目录",
            target_entity="oa/file-node", action_path="oa/file-node/update-parent",
            read_path="oa/file-node/get", target_param="id", items_param="parentId",
            param_mode="body", http_method="PUT", single_value=True, read_field="parentId", target_id_param="id",
            aliases=("parent", "目录", "文件夹"),
        ),
        CompiledRelationSpec(
            entity="pms/pm/work-item", label="项目工作项", relation="iterationId", relation_label="所属迭代",
            target_entity="pms/pm/iteration", action_path="pms/pm/work-item/update-iteration",
            read_path="pms/pm/work-item/get", target_param="id", items_param="iterationId",
            param_mode="body", http_method="PUT", single_value=True, read_field="iterationId", target_id_param="id",
            aliases=("iteration", "迭代"),
        ),
        CompiledRelationSpec(
            entity="pms/kb/document-share", label="知识库文档", relation="shareUserIds", relation_label="共享成员",
            target_entity="system/user", action_path="pms/kb/document-share/update-member-list",
            read_path="pms/kb/document-share/get", target_param="documentId", items_param="shareUserIds",
            param_mode="body", http_method="PUT", id_field="documentId", read_field="shareUserIds",
            target_id_param="documentId", name_fields=("title", "name"), aliases=("members", "共享成员"),
        ),
        CompiledRelationSpec(
            entity="trade/brokerage-user", label="分销用户", relation="bindUserId", relation_label="推广人",
            target_entity="member/user", action_path="trade/brokerage-user/update-bind-user",
            read_path="trade/brokerage-user/get", target_param="id", items_param="bindUserId",
            param_mode="body", http_method="PUT", single_value=True, read_field="bindUserId", target_id_param="id",
            name_fields=("nickname", "name"), target_name_fields=("nickname", "name"),
            aliases=("bindUser", "推广人", "上级推广人"),
        ),
        CompiledRelationSpec(
            entity="pms/pm/work-item", label="项目工作项", relation="statusId", relation_label="工作项状态",
            target_entity="pms/pm/work-item-status", action_path="pms/pm/work-item/update-status",
            read_path="pms/pm/work-item/get", target_param="id", items_param="statusId",
            param_mode="body", http_method="PUT", single_value=True, read_field="statusId", target_id_param="id",
            aliases=("workItemStatus", "工作项状态", "状态"),
        ),
        CompiledRelationSpec(
            entity="im/group", label="IM 群组", relation="newOwnerUserId", relation_label="转让群主",
            target_entity="system/user", action_path="im/group/transfer-owner",
            read_path="im/group/get", target_param="id", items_param="newOwnerUserId",
            param_mode="body", http_method="PUT", single_value=True, read_field="ownerUserId", target_id_param="id",
            target_name_fields=("nickname", "username"), aliases=("owner", "群主", "转让群主"),
        ),
    ]
    for rspec in rel_registry:
        ep_url = f"/admin-api/{rspec.action_path}"
        op_item = paths.get(ep_url)
        if not isinstance(op_item, dict):
            continue
        op_def = op_item.get(rspec.http_method.lower())
        if not isinstance(op_def, dict):
            continue
        extra_req = set()
        if "requestBody" in op_def:
            try:
                rb_raw = next(iter(op_def["requestBody"]["content"].values()))["schema"]
                rb = _deref(rb_raw, schemas)
                extra_req = {k for k in (rb.get("required") or ()) if k not in {rspec.target_param, rspec.items_param}}
            except (KeyError, StopIteration, TypeError, AttributeError):
                pass
        if extra_req:
            continue
        relations[rspec.entity] = (*relations.get(rspec.entity, ()), rspec)

    # ------------------------------------------------------------------
    # Categories 2 & 3: Relaxed Flat Updates + 1-2 Level Aggregate Updates
    # ------------------------------------------------------------------
    nonnull_pat = re.compile(r"^(?:Objects\.nonNull\(\s*\w+\.get([A-Z]\w*)\(\)\s*\)|\w+\.get([A-Z]\w*)\(\)\s*!=\s*null)$")

    for p, item in sorted(paths.items()):
        if not p.startswith("/admin-api/") or not p.endswith("/update") or not isinstance(item, dict):
            continue
        put = item.get("put")
        if not isinstance(put, dict) or "requestBody" not in put:
            continue
        entity = p[len("/admin-api/"):-len("/update")]
        if _blocked(entity) or entity in dedicated_updates:
            continue
        get_path = "product/spu/get-detail" if entity == "product/spu" and f"/admin-api/{entity}/get-detail" in paths else f"{entity}/get"
        get_op = (paths.get(f"/admin-api/{get_path}") or {}).get("get")
        if not isinstance(get_op, dict):
            continue
        try:
            put_resp_ref = next(iter(put["responses"]["200"]["content"].values()))["schema"].get("$ref", "")
            req_raw = next(iter(put["requestBody"]["content"].values()))["schema"]
        except (KeyError, StopIteration, TypeError, AttributeError):
            continue

        is_salary_special = entity == "hrm/salary/employee-info"
        if not is_salary_special and not put_resp_ref.endswith("/CommonResultBoolean"):
            continue
        if is_salary_special and not put_resp_ref.endswith("/CommonResultLong"):
            continue

        ep_ast = ctrl_endpoints.get(f"Put:{p[len('/admin-api/'):]}")
        java_vo = vo_map.get(ep_ast.request_vo) if ep_ast and ep_ast.request_vo else None
        req_schema = _deref(req_raw, schemas)
        raw_req_props = req_schema.get("properties") or {}
        assert_props = java_vo.assert_true_props if java_vo else frozenset()
        req_props = {k: v for k, v in raw_req_props.items() if k not in assert_props}
        resp_props, resp_java_vo_top = _resolved_resp_props(get_path, get_op, schemas, ctrl_endpoints, vo_map)
        req_required = set(req_schema.get("required") or ()) - assert_props

        # Detect nested object-array child collections vs opaque config objects
        has_opaque_object, nested_cols = _classify_nested_columns(req_props, schemas)
        if has_opaque_object:
            continue

        is_aggregate = bool(nested_cols)
        if not is_aggregate and not put_resp_ref.endswith("/CommonResultBoolean"):
            continue
        if not is_aggregate and ("id" not in req_props or "id" not in resp_props):
            continue
        if not is_aggregate and _has_unresolvable_required_page_param(entity, paths):
            continue

        projected_map: dict[str, tuple[str, str]] = {}
        if not is_aggregate:
            for fn, rfp in req_props.items():
                if fn != "id" and fn not in resp_props:
                    proj = _detect_1n_readback_projection(fn, rfp, resp_props, schemas)
                    if proj:
                        projected_map[fn] = proj

        dropped_fields: set[str] = set()
        update_companions: tuple[CompanionWriteSpec, ...] = ()
        dynamic_volatiles: set[str] = set()
        if ep_ast is not None:
            col_mapper_hints: set[str] = set()
            if is_aggregate and ep_ast.service_iface:
                ep_stem = ep_ast.service_iface.removesuffix("Service")
                for c_name, _ in nested_cols:
                    c_sing = c_name[:-1] if c_name.endswith("s") else c_name
                    c_cap = c_sing[0].upper() + c_sing[1:] if c_sing else ""
                    if c_cap:
                        col_mapper_hints.add(f"{ep_stem}{c_cap}Mapper")
                        col_mapper_hints.add(f"{ep_stem[:-1] if ep_stem.endswith('s') else ep_stem}{c_cap}Mapper")
            has_direct_id_list_sync = (
                not is_aggregate
                and any(
                    fname in resp_props
                    and isinstance(raw_fp, dict)
                    and raw_fp.get("type") == "array"
                    and isinstance(raw_fp.get("items"), dict)
                    and raw_fp["items"].get("type") == "integer"
                    for fname, raw_fp in req_props.items()
                )
            )
            a_ctx: dict = {}
            safe_svc, uncond_nulls, dropped_fields, cond_side_effect_fields, raw_side_effects = _analyze_service_method(
                source,
                ep_ast,
                allow_child_mappers=is_aggregate,
                allow_1n_child_sync=bool(projected_map) or has_direct_id_list_sync,
                do_fields=do_fields,
                vo_field_names=tuple(req_props.keys()),
                svc_by_iface=svc_by_iface,
                parsed_svc_cache=parsed_svc_cache,
                mapper_to_table=mapper_to_table,
                child_mapper_names=frozenset(col_mapper_hints),
                companion_readback_fn=_companion_readback_hint,
                analysis_ctx=a_ctx,
            )
            if not safe_svc:
                continue
            update_companions = tuple(x for x in raw_side_effects if isinstance(x, CompanionWriteSpec))
            dynamic_volatiles = set(a_ctx.get("volatiles") or ())
            if uncond_nulls or dropped_fields or cond_side_effect_fields:
                immutable_fields[entity] = frozenset(uncond_nulls | dropped_fields | cond_side_effect_fields)
            guards = []
            for ref in refusals.get((ep_ast.service_iface, ep_ast.service_method), ()):
                cond = (getattr(ref, "condition", "") or "").strip()
                m_nn = nonnull_pat.fullmatch(cond)
                if m_nn:
                    g_prop = m_nn.group(1) or m_nn.group(2)
                    guards.append((g_prop[0].lower() + g_prop[1:], getattr(ref, "message", "") or cond))
            if guards:
                nonnull_refusals[entity] = tuple(guards)

        ent_labels = ui_labels.get(entity, {})
        ent_dicts = ui_dicts.get(entity, {})
        ent_scales = ui_scales.get(entity, {})
        java_fields = {f.name: f for f in java_vo.fields} if java_vo else {}
        tag = ((put.get("tags") or [""])[0]).replace("管理后台 - ", "").strip() or entity
        name_fields = tuple(k for k in _NAME_CANDIDATES if k in resp_props) or ("name",)
        f2_ctx = {
            "ep_ast": ep_ast,
            "source": source,
            "svc_by_iface": svc_by_iface,
            "parsed_svc_cache": parsed_svc_cache,
            "listable_entities": listable_entities,
            "unique_svc_entity": unique_svc_entity,
            "ui_field_refs": ui_field_refs,
        }

        if not is_aggregate:
            field_specs: list[ConventionFieldSpec] = []
            disqualified = False
            for fname, raw_fp in req_props.items():
                if fname == "id" or fname in dropped_fields:
                    continue
                jf = java_fields.get(fname)
                if _SECRET.search(fname):
                    if (jf and jf.required) or fname in req_required:
                        if not (java_vo and java_vo.password_optional_present):
                            disqualified = True
                            break
                    continue
                proj = projected_map.get(fname, ())
                if fname not in resp_props and not proj:
                    disqualified = True
                    break
                derived_disp = ()
                if fname.endswith("Id") and len(fname) > 2:
                    fk_stem = fname[:-2]
                    fk_stems = [fk_stem]
                    if fk_stem.endswith("User") and len(fk_stem) > 4:
                        fk_stems.append(fk_stem[:-4])
                    disp_cands: list[str] = []
                    for st in fk_stems:
                        for sfx in ("Name", "Nickname", "Title", "Label"):
                            cand = f"{st}{sfx}"
                            if (
                                cand in resp_props
                                and cand not in req_props
                                and cand not in _VOLATILE
                                and cand not in disp_cands
                                and _deref(resp_props[cand], schemas).get("type") == "string"
                            ):
                                disp_cands.append(cand)
                    derived_disp = tuple(disp_cands)
                elif fname.endswith("Ids") and len(fname) > 3:
                    fk_stem = fname[:-3]
                    fk_stems = [fk_stem]
                    if fk_stem.endswith("User") and len(fk_stem) > 4:
                        fk_stems.append(fk_stem[:-4])
                    disp_cands = []
                    for st in fk_stems:
                        for sfx in ("Name", "Names", "Nickname", "Nicknames", "Title", "Titles", "Label", "Labels"):
                            cand = f"{st}{sfx}"
                            if (
                                cand in resp_props
                                and cand not in req_props
                                and cand not in _VOLATILE
                                and cand not in disp_cands
                                and _deref(resp_props[cand], schemas).get("type") in {"string", "array"}
                            ):
                                disp_cands.append(cand)
                        obj_cand = f"{st}s"
                        if (
                            obj_cand in resp_props
                            and obj_cand not in req_props
                            and obj_cand not in _VOLATILE
                            and obj_cand not in disp_cands
                        ):
                            obj_schema = _deref(resp_props[obj_cand], schemas)
                            if obj_schema.get("type") == "array":
                                obj_item = _deref(obj_schema.get("items") or {}, schemas)
                                if obj_item.get("type") == "object" or bool(obj_item.get("properties")):
                                    disp_cands.append(obj_cand)
                    derived_disp = tuple(disp_cands)
                f_spec = _build_field_spec(
                    entity, fname, raw_fp, schemas=schemas, available_paths=available_paths,
                    java_field=jf, req_required=req_required, ent_labels=ent_labels,
                    ent_dicts=ent_dicts, ent_scales=ent_scales, has_java_vo=bool(java_vo),
                    status_in_status_specs=(entity in statuses),
                    known_java_enums=known_java_enums,
                    readback_projection=proj,
                    derived_display_fields=derived_disp,
                    f2_ctx=f2_ctx,
                )
                if f_spec is None:
                    disqualified = True
                    break
                field_specs.append(f_spec)
            if not disqualified and field_specs:
                extra_vol = frozenset({"minStock", "maxStock"}) if entity == "mes/md/item" else frozenset()
                if projected_map:
                    req_field_names = {f.name for f in field_specs}
                    child_vols: set[str] = set()
                    for coll_name, _item_key in projected_map.values():
                        stem = coll_name[:-1].lower() if coll_name.endswith("s") and len(coll_name) > 2 else coll_name.lower()
                        for rk in resp_props:
                            if rk != coll_name and rk != "id" and rk not in req_field_names and rk.lower().startswith(stem):
                                child_vols.add(rk)
                    if child_vols:
                        extra_vol = extra_vol | frozenset(child_vols)
                val_rules = _validation_rules_for_fields(java_vo, {f.name for f in field_specs})
                updates[entity] = ConventionUpdateSpec(
                    entity=entity, label=tag, fields=tuple(field_specs),
                    id_field="id", name_fields=name_fields, volatile_fields=_VOLATILE | extra_vol | frozenset(dynamic_volatiles),
                    side_effects=update_companions,
                    validation_rules=val_rules,
                )
                if f"/admin-api/{entity}/get" in paths:
                    update_get_props[entity] = frozenset(resp_props.keys())
        else:
            # Category 3: 1-2 level Aggregate Root update spec
            get_ep = ctrl_endpoints.get(f"Get:{get_path}")
            resp_java_vo = vo_map.get(get_ep.response_type) if get_ep and get_ep.response_type else None
            resp_java_fields = {f.name: f for f in resp_java_vo.fields} if resp_java_vo else {}
            child_specs: list[CompiledChildCollectionSpec] = []
            parent_specs: list[ConventionFieldSpec] = []
            disqualified = False
            col_names = {c for c, _ in nested_cols}
            for fname, raw_fp in req_props.items():
                if fname == "id":
                    continue
                if fname in col_names:
                    if fname not in resp_props:
                        disqualified = True
                        break
                    jf = java_fields.get(fname)
                    rjf = resp_java_fields.get(fname)
                    col_spec = _compile_child_collection(
                        entity, fname, raw_fp, schemas=schemas, available_paths=available_paths,
                        vo_map=vo_map, java_list_elem_vo=(jf.list_element_class if jf else ""),
                        resp_list_elem_vo=(rjf.list_element_class if rjf else ""),
                        resp_arr_prop=resp_props.get(fname) or {},
                        ent_labels=ent_labels, ent_dicts=ent_dicts, ent_scales=ent_scales, depth=1,
                        known_java_enums=known_java_enums,
                        f2_ctx=f2_ctx,
                    )
                    if col_spec is None:
                        disqualified = True
                        break
                    child_specs.append(col_spec)
                    continue
                if fname in dropped_fields:
                    continue
                if fname not in resp_props and not (is_salary_special and fname == "recordType"):
                    disqualified = True
                    break
                f_spec = _build_field_spec(
                    entity, fname, raw_fp, schemas=schemas, available_paths=available_paths,
                    java_field=java_fields.get(fname), req_required=req_required, ent_labels=ent_labels,
                    ent_dicts=ent_dicts, ent_scales=ent_scales, has_java_vo=bool(java_vo),
                    status_in_status_specs=False,
                    known_java_enums=known_java_enums,
                    f2_ctx=f2_ctx,
                )
                if f_spec is None:
                    disqualified = True
                    break
                parent_specs.append(f_spec)

            if not disqualified and child_specs:
                get_qparams = tuple(
                    q.get("name") for q in (get_op.get("parameters") or ())
                    if isinstance(q, dict) and q.get("required") is True and q.get("name")
                )
                comp_ids = tuple(k for k in get_qparams if k != "id") + (("id",) if "id" in get_qparams else ())
                if not comp_ids:
                    comp_ids = ("id",)
                id_field = "employeeId" if is_salary_special else "id"
                computed_parent = _agg_server_computed_fields(entity, is_salary_special=is_salary_special)
                val_rules = _validation_rules_for_fields(java_vo, {f.name for f in parent_specs})
                aggregates[entity] = CompiledAggregateUpdateSpec(
                    entity=entity,
                    label=tag,
                    fields=tuple(parent_specs),
                    collections=tuple(child_specs),
                    id_field=id_field,
                    name_fields=name_fields,
                    volatile_fields=_VOLATILE | {"status", "no"} | frozenset(dynamic_volatiles) | ({"id", "recordType", "changeReason", "effectTime"} if is_salary_special else frozenset()),
                    server_computed_fields=frozenset(computed_parent),
                    omit_root_id_in_payload=is_salary_special,
                    composite_id_fields=comp_ids if len(comp_ids) > 1 else (),
                    readback_strategy="change_record_id" if is_salary_special else "same_record",
                    side_effects=update_companions,
                    validation_rules=val_rules,
                )

    # ------------------------------------------------------------------
    # Categories 1 & 5: Flat POST .../create + 1–2 Level Master-Detail POST .../create
    # ------------------------------------------------------------------
    for p, item in sorted(paths.items()):
        if not p.startswith("/admin-api/") or not p.endswith("/create") or not isinstance(item, dict):
            continue
        post = item.get("post")
        if not isinstance(post, dict) or "requestBody" not in post:
            continue
        entity = p[len("/admin-api/"):-len("/create")]
        if _blocked(entity) or entity in dedicated_creates:
            continue
        get_path = (
            "product/spu/get-detail"
            if entity == "product/spu" and f"/admin-api/{entity}/get-detail" in paths
            else (
                f"{entity}/get"
                if f"/admin-api/{entity}/get" in paths
                else (f"{entity}/get-detail" if f"/admin-api/{entity}/get-detail" in paths else "")
            )
        )
        get_op = (paths.get(f"/admin-api/{get_path}") or {}).get("get") if get_path else None
        if not isinstance(get_op, dict):
            continue
        try:
            resp_ref = next(iter(post["responses"]["200"]["content"].values()))["schema"].get("$ref", "")
            req_raw = next(iter(post["requestBody"]["content"].values()))["schema"]
        except (KeyError, StopIteration, TypeError, AttributeError):
            continue
        if not resp_ref.endswith("/CommonResultLong"):
            continue
        ep_ast = ctrl_endpoints.get(f"Post:{p[len('/admin-api/'):]}")
        java_vo = vo_map.get(ep_ast.request_vo) if ep_ast and ep_ast.request_vo else None
        if java_vo and java_vo.password_create_required:
            excluded_create_reasons[entity] = "新建接口包含必填密码校验字段（@AssertTrue），禁止由助手代填密码"
            continue
        req_schema = _deref(req_raw, schemas)
        raw_req_props = req_schema.get("properties") or {}
        assert_props = java_vo.assert_true_props if java_vo else frozenset()
        req_props = {k: v for k, v in raw_req_props.items() if k not in assert_props}
        has_opaque_object, nested_cols = _classify_nested_columns(req_props, schemas)
        if has_opaque_object:
            continue
        if nested_cols and not enable_cat5_master_detail_creates:
            continue
        resp_props, resp_java_vo_create = _resolved_resp_props(get_path, get_op, schemas, ctrl_endpoints, vo_map)
        req_required = set(req_schema.get("required") or ()) - assert_props
        java_fields = {f.name: f for f in java_vo.fields} if java_vo else {}
        col_names = {c for c, _ in nested_cols}
        svc_req_cols = _service_required_child_cols(ep_ast, col_names, parsed_svc_cache) if ep_ast is not None else set()
        # Filter out optional nested collections that GET response does not return for roundtrip readback
        dropped_optional_cols: set[str] = set()
        req_col_missing = False
        kept_nested_cols: list[tuple[str, dict]] = []
        for cname, cprop in nested_cols:
            if cname not in resp_props:
                jf_c = java_fields.get(cname)
                c_is_req = cname in req_required or (jf_c and jf_c.required) or cname in svc_req_cols
                if c_is_req:
                    req_col_missing = True
                    break
                dropped_optional_cols.add(cname)
            else:
                kept_nested_cols.append((cname, cprop))
        if req_col_missing:
            continue
        nested_cols = kept_nested_cols
        col_names = {c for c, _ in nested_cols}
        create_dropped: set[str] = set(dropped_optional_cols)
        create_companions: tuple[CompanionWriteSpec, ...] = ()
        create_analysis_ctx: dict[str, object] = {}
        if ep_ast is not None:
            col_mapper_hints_c: set[str] = set()
            if nested_cols and ep_ast.service_iface:
                ep_stem = ep_ast.service_iface.removesuffix("Service")
                for c_name, _ in nested_cols:
                    c_sing = c_name[:-1] if c_name.endswith("s") else c_name
                    c_cap = c_sing[0].upper() + c_sing[1:] if c_sing else ""
                    if c_cap:
                        col_mapper_hints_c.add(f"{ep_stem}{c_cap}Mapper")
                        col_mapper_hints_c.add(f"{ep_stem[:-1] if ep_stem.endswith('s') else ep_stem}{c_cap}Mapper")
            safe_svc, _, svc_dropped, _, raw_create_effects = _analyze_service_method(
                source,
                ep_ast,
                allow_child_mappers=bool(nested_cols and enable_cat5_master_detail_creates),
                do_fields=do_fields,
                vo_field_names=tuple(req_props.keys()),
                svc_by_iface=svc_by_iface,
                parsed_svc_cache=parsed_svc_cache,
                mapper_to_table=mapper_to_table,
                child_mapper_names=frozenset(col_mapper_hints_c),
                companion_readback_fn=_companion_readback_hint,
                analysis_ctx=create_analysis_ctx,
            )
            if not safe_svc:
                continue
            create_dropped |= svc_dropped
            create_companions = tuple(x for x in raw_create_effects if isinstance(x, CompanionWriteSpec))
            if col_names and ep_ast.service_iface:
                # Re-run svc_req_cols with parsed_svc_cache populated
                svc_req_cols = _service_required_child_cols(ep_ast, col_names, parsed_svc_cache)

        resp_java_vo = resp_java_vo_create if nested_cols else None
        resp_java_fields = {f.name: f for f in resp_java_vo.fields} if resp_java_vo else {}
        ent_labels = ui_labels.get(entity, {})
        ent_dicts = ui_dicts.get(entity, {})
        ent_scales = ui_scales.get(entity, {})
        raw_child_defaults = form_child_defaults.get(entity, ())
        f2_ctx = {
            "ep_ast": ep_ast,
            "source": source,
            "svc_by_iface": svc_by_iface,
            "parsed_svc_cache": parsed_svc_cache,
            "listable_entities": listable_entities,
            "unique_svc_entity": unique_svc_entity,
            "ui_field_refs": ui_field_refs,
        }

        field_specs: list[ConventionFieldSpec] = []
        child_specs: list[CompiledChildCollectionSpec] = []
        disqualified = False
        req_pwd = False
        for fname, raw_fp in req_props.items():
            if fname == "id":
                continue
            jf = java_fields.get(fname)
            if fname in col_names:
                rjf = resp_java_fields.get(fname)
                col_spec = _compile_child_collection(
                    entity,
                    fname,
                    raw_fp,
                    schemas=schemas,
                    available_paths=available_paths,
                    vo_map=vo_map,
                    java_list_elem_vo=(jf.list_element_class if jf else ""),
                    resp_list_elem_vo=(rjf.list_element_class if rjf else ""),
                    resp_arr_prop=resp_props.get(fname) or {},
                    ent_labels=ent_labels,
                    ent_dicts=ent_dicts,
                    ent_scales=ent_scales,
                    depth=1,
                    known_java_enums=known_java_enums,
                    f2_ctx=f2_ctx,
                )
                if col_spec is None:
                    disqualified = True
                    break
                col_field_map = {cf.name: cf for cf in col_spec.fields}
                filtered_cdefs = _filter_create_defaults(raw_child_defaults, col_field_map)
                req_min = max(col_spec.min_items, 1 if (fname in req_required or (jf and jf.required) or fname in svc_req_cols) else 0)
                if filtered_cdefs or req_min != col_spec.min_items:
                    col_spec = replace(col_spec, defaults=filtered_cdefs, min_items=req_min)
                child_specs.append(col_spec)
                continue
            if fname in create_dropped:
                continue
            if _SECRET.search(fname):
                if (jf and jf.required) or fname in req_required:
                    req_pwd = True
                    break
                continue
            f_spec = _build_field_spec(
                entity, fname, raw_fp, schemas=schemas, available_paths=available_paths,
                java_field=jf, req_required=req_required, ent_labels=ent_labels,
                ent_dicts=ent_dicts, ent_scales=ent_scales, has_java_vo=bool(java_vo),
                status_in_status_specs=False,
                known_java_enums=known_java_enums,
                f2_ctx=f2_ctx,
            )
            if f_spec is None:
                disqualified = True
                break
            field_specs.append(f_spec)
        if req_pwd:
            excluded_create_reasons[entity] = "新建接口包含必填密码或密钥字段，禁止通过通用 API 代填"
            continue
        if disqualified or (not field_specs and not child_specs):
            continue
        if nested_cols and not child_specs:
            continue

        raw_defaults = form_defaults.get(entity, ())
        spec_by_name = {f.name: f for f in field_specs}
        filtered_defaults = _filter_create_defaults(raw_defaults, spec_by_name, java_fields=java_fields)
        defaulted_names = {d.field for d in filtered_defaults}
        extra_attach_defaults: list[CompiledFieldDefault] = []
        for f_sp in field_specs:
            if (
                f_sp.kind == "string_array"
                and f_sp.name in {"fileUrls", "picUrls", "resumeUrls", "sliderPicUrls"}
                and f_sp.name not in defaulted_names
                and not (f_sp.min_length is not None and f_sp.min_length >= 1)
            ):
                jf_att = java_fields.get(f_sp.name)
                if not (jf_att is not None and jf_att.non_empty):
                    extra_attach_defaults.append(
                        CompiledFieldDefault(field=f_sp.name, value=[], display="[]", kind="static")
                    )
        if extra_attach_defaults:
            filtered_defaults = filtered_defaults + tuple(extra_attach_defaults)
        computed = frozenset(k for k in req_props if k != "id" and k not in col_names and k not in dropped_optional_cols and k not in resp_props)
        if child_specs:
            computed = computed | _agg_server_computed_fields(entity)
        if entity == "crm/receivable":
            computed = computed | frozenset({"customerId"})
        elif entity == "hrm/employee":
            computed = computed | frozenset({"age", "regularTime", "status", "companyAge", "companyAgeStartTime"})
        elif entity == "mes/dv/check-plan":
            computed = computed | frozenset({"status"})
        elif entity == "mes/wm/stocktaking-plan":
            computed = computed | frozenset({"status", "startTime", "endTime"})
        elif entity == "ai/knowledge":
            computed = computed | frozenset({"embeddingModel"})
        elif entity == "hrm/insurance/scheme":
            computed = computed | frozenset({"areaId"})
        elif entity == "product/spu":
            computed = computed | frozenset({"status", "salesCount", "browseCount"})
        tag = ((post.get("tags") or [""])[0]).replace("管理后台 - ", "").strip() or entity
        name_fields = tuple(k for k in _NAME_CANDIDATES if k in resp_props) or ("name",)
        cond_req = _hrm_employee_conditional_required if entity == "hrm/employee" else None
        val_rules_c = _validation_rules_for_fields(java_vo, {f.name for f in field_specs})
        creates[entity] = CompiledCreateSpec(
            entity=entity,
            label=tag,
            fields=tuple(field_specs),
            defaults=filtered_defaults,
            collections=tuple(child_specs),
            id_field="id",
            name_fields=name_fields,
            server_computed_fields=computed,
            write_only_fields=frozenset(create_analysis_ctx.get("transformed") or ()),
            conditional_required_fn=cond_req,
            side_effects=create_companions,
            validation_rules=val_rules_c,
        )
        if java_vo is not None:
            java_create_required[entity] = frozenset(name for name, jf in java_fields.items() if jf.required)

    out = {
        "creates": creates,
        "excluded_create_reasons": excluded_create_reasons,
        "updates": updates,
        "aggregates": aggregates,
        "statuses": statuses,
        "relations": relations,
        "immutable_fields": immutable_fields,
        "nonnull_refusals": nonnull_refusals,
        "vue_form_required": vue_form_required,
        "java_create_required": java_create_required,
        "update_get_props": update_get_props,
        "standalone_view_entities": standalone_view_entities,
    }
    with _COMPILED_ALL_LOCK:
        _COMPILED_ALL_CACHE[cache_key] = out
        while len(_COMPILED_ALL_CACHE) > 8:
            _COMPILED_ALL_CACHE.popitem(last=False)
    return out


def _hrm_employee_conditional_required(payload: dict) -> tuple[tuple[str, str], ...]:
    # Mirrors EmployeeForm.vue: when entryStatus == 1 (在职), jobNumber is required.
    if payload.get("entryStatus") == 1 and not payload.get("jobNumber"):
        return (("jobNumber", "在职员工工号（jobNumber）"),)
    return ()


__all__ = ["compile_yudao_write_catalog"]
