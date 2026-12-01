"""F2 and extended foreign-key reference inference extracted verbatim from `compiled_write_source.py`."""
from __future__ import annotations

from pathlib import Path
import re

from web_operation_agent.business.compiled_writes import CompiledFieldDefault

from .compiled_write_java_analysis import (
    ControllerEndpointAST,
    _API_IMPORT_RE,
    _CAMEL_TO_KEBAB_RE,
    _GET_URL_ARROW_RE,
    _GET_URL_FN_RE,
    _POLYMORPHIC_REF_STEMS,
    _POST_URL_ARROW_RE,
    _POST_URL_FN_RE,
    _collect_reachable_bodies,
    _expand_expr_vars,
    _extract_local_var_defs,
    _load_parsed_service,
)



def _compile_f2_ref_indexes(
    paths: dict,
    ctrl_endpoints: dict[str, ControllerEndpointAST],
    source,
    svc_by_iface: dict[str, str],
    parsed_svc_cache: dict,
    ui=None,
):
    """Build dual-source F2 reference resolver indexes (backend AST + Vue selector + module schema)."""
    listable_entities: set[str] = set()
    entity_query_params: dict[str, set[str]] = {}
    for p, item in sorted(paths.items()):
        if not p.startswith("/admin-api/") or not isinstance(item, dict) or "get" not in item:
            continue
        rel = p[len("/admin-api/"):]
        if "/" not in rel:
            continue
        ent, tail = rel.rsplit("/", 1)
        if tail in {"page", "list", "simple-list", "list-all-simple", "tree"}:
            listable_entities.add(ent)
            if tail in {"list", "page"}:
                op = item.get("get") or {}
                qnames = {
                    q.get("name") for q in (op.get("parameters") or ())
                    if isinstance(q, dict) and q.get("in") == "query" and isinstance(q.get("name"), str)
                }
                entity_query_params.setdefault(ent, set()).update(qnames)

    svc_sets: dict[str, set[str]] = {}
    for _key, ep in ctrl_endpoints.items():
        if ep.service_iface and "/" in ep.path:
            e = ep.path.rsplit("/", 1)[0]
            if e in listable_entities:
                svc_sets.setdefault(ep.service_iface, set()).add(e)
                if ep.service_iface.endswith("Service"):
                    svc_sets.setdefault(ep.service_iface[:-7] + "Mapper", set()).add(e)
    unique_svc_entity = {k: next(iter(v)) for k, v in svc_sets.items() if len(v) == 1}

    # Vue selector index: component / option-var -> listable entity
    ui_field_refs: dict[tuple[str, str], str] = {}
    ui_src: Path | None = None
    if source is not None and getattr(source, "root", None):
        cand = Path(source.root) / "ui" / "src"
        if (cand / "views").is_dir():
            ui_src = cand
    if ui_src is None and ui is not None and getattr(ui, "root", None):
        cand = Path(ui.root) / "src"
        if (cand / "views").is_dir():
            ui_src = cand
    if ui_src is not None:
        ui_api = ui_src / "api"
        api_gets: dict[str, dict[str, str]] = {}
        api_writes: dict[str, dict[str, str]] = {}
        if ui_api.is_dir():
            for ts_path in sorted(ui_api.rglob("*.ts")):
                rel = ts_path.relative_to(ui_api).as_posix()
                mod = "api/" + (rel[:-len("/index.ts")] if rel.endswith("/index.ts") else rel[:-len(".ts")])
                txt = ts_path.read_text(encoding="utf-8", errors="ignore")
                g_map: dict[str, str] = {}
                for pat in (_GET_URL_ARROW_RE, _GET_URL_FN_RE):
                    for fn_name, url in pat.findall(txt):
                        cleaned = url.strip().removeprefix("/admin-api").strip("/")
                        if "/" in cleaned:
                            ent_g, tail_g = cleaned.rsplit("/", 1)
                            if tail_g in {"page", "list", "simple-list", "list-all-simple", "tree"} and ent_g in listable_entities:
                                g_map[fn_name] = ent_g
                if g_map:
                    api_gets[mod] = g_map
                w_map: dict[str, str] = {}
                for pat in (_POST_URL_ARROW_RE, _POST_URL_FN_RE):
                    for fn_name, url in pat.findall(txt):
                        cleaned = url.strip().removeprefix("/admin-api").strip("/")
                        if cleaned.endswith("/create"):
                            w_map[fn_name] = cleaned[:-len("/create")]
                if w_map:
                    api_writes[mod] = w_map

        comp_to_entity: dict[str, str] = {}
        form_item_re = re.compile(r"<el-form-item\b([^>]*)>([\s\S]*?)</el-form-item>")
        comp_import_re = re.compile(r"import\s+(\w+)\s+from\s+['\"][^'\"]+/(\w+)\.vue['\"]")
        for search_dir in (ui_src / "views", ui_src / "components"):
            if not search_dir.is_dir():
                continue
            for vp in sorted(search_dir.rglob("*.vue")):
                txt = vp.read_text(encoding="utf-8", errors="ignore")
                if "Select" not in vp.stem and "select" not in vp.stem:
                    continue
                g_hits: set[str] = set()
                aliases: dict[str, str] = {}
                directs: dict[str, str] = {}
                for alias, named, mod in _API_IMPORT_RE.findall(txt):
                    if alias and mod in api_gets:
                        aliases[alias] = mod
                    elif named and mod in api_gets:
                        for tok in named.split(","):
                            parts = tok.strip().split(" as ")
                            orig = parts[0].strip()
                            local = parts[-1].strip()
                            if orig in api_gets[mod] and local:
                                directs[local] = api_gets[mod][orig]
                for obj, fn in re.findall(r"\b(\w+)\.(\w+)\(", txt):
                    mod = aliases.get(obj)
                    if mod and fn in api_gets.get(mod, {}):
                        g_hits.add(api_gets[mod][fn])
                for local, ent_g in directs.items():
                    if re.search(r"\b" + re.escape(local) + r"\s*\(", txt):
                        g_hits.add(ent_g)
                if len(g_hits) == 1:
                    comp_to_entity[vp.stem] = next(iter(g_hits))

        for vp in sorted((ui_src / "views").rglob("*.vue")):
            txt = vp.read_text(encoding="utf-8", errors="ignore")
            if "create" not in txt and "Create" not in txt and "update" not in txt and "Update" not in txt:
                continue
            w_aliases: dict[str, str] = {}
            w_directs: dict[str, str] = {}
            g_aliases: dict[str, str] = {}
            g_directs: dict[str, str] = {}
            for alias, named, mod in _API_IMPORT_RE.findall(txt):
                if alias:
                    if mod in api_writes:
                        w_aliases[alias] = mod
                    if mod in api_gets:
                        g_aliases[alias] = mod
                elif named:
                    for tok in named.split(","):
                        parts = tok.strip().split(" as ")
                        orig = parts[0].strip()
                        local = parts[-1].strip()
                        if mod in api_writes and orig in api_writes[mod] and local:
                            w_directs[local] = api_writes[mod][orig]
                        if mod in api_gets and orig in api_gets[mod] and local:
                            g_directs[local] = api_gets[mod][orig]
            matched_w: set[str] = set()
            for obj, fn in re.findall(r"\b(\w+)\.(\w+)\(", txt):
                mod = w_aliases.get(obj)
                if mod and fn in api_writes[mod]:
                    matched_w.add(api_writes[mod][fn])
            for local, ent_w in w_directs.items():
                if re.search(r"\b" + re.escape(local) + r"\s*\(", txt):
                    matched_w.add(ent_w)
            if len(matched_w) != 1:
                continue
            form_ent = next(iter(matched_w))
            local_comps = {local: stem for local, stem in comp_import_re.findall(txt) if stem in comp_to_entity}
            # Map reactive option variables (`fooList.value = await Api.getSimple...()`)
            var_to_ent: dict[str, str] = {}
            for vm in re.finditer(r"(\w+)(?:\.value)?\s*=\s*(?:await\s+)?(\w+)\.(\w+)\(", txt):
                vname, obj, fn = vm.group(1), vm.group(2), vm.group(3)
                mod = g_aliases.get(obj)
                if mod and fn in api_gets[mod]:
                    var_to_ent[vname] = api_gets[mod][fn]
            for vm2 in re.finditer(r"(\w+)(?:\.value)?\s*=\s*(?:await\s+)?(\w+)\(", txt):
                vname, local = vm2.group(1), vm2.group(2)
                if local in g_directs:
                    var_to_ent[vname] = g_directs[local]
            for head, body in form_item_re.findall(txt):
                m_prop = re.search(r'\bprop="([A-Za-z][A-Za-z0-9_]*)"', head)
                if not m_prop:
                    continue
                fprop = m_prop.group(1)
                cands: set[str] = set()
                for local, stem in local_comps.items():
                    if re.search(rf"<{re.escape(local)}\b|<{re.escape(_CAMEL_TO_KEBAB_RE.sub('-', local))}\b", body):
                        cands.add(comp_to_entity[stem])
                for vn, target_e in var_to_ent.items():
                    if re.search(rf"\bin\s+{re.escape(vn)}\b|:data=\"{re.escape(vn)}\"", body):
                        cands.add(target_e)
                if len(cands) == 1:
                    ui_field_refs[(form_ent, fprop)] = next(iter(cands))

    return listable_entities, entity_query_params, unique_svc_entity, ui_field_refs


def _split_top_level_call_args(text: str, open_paren_pos: int) -> list[str] | None:
    """Extract top-level call arguments starting at '(' using balanced parens."""
    depth = 0
    in_arg_start = open_paren_pos + 1
    args: list[str] = []
    i = open_paren_pos
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                tail = text[in_arg_start:i].strip()
                if tail:
                    args.append(tail)
                return args
        elif ch == "," and depth == 1:
            args.append(text[in_arg_start:i].strip())
            in_arg_start = i + 1
        elif ch in "{};" and depth == 1:
            return None
        i += 1
    return None


def _infer_f2_reference(
    entity: str,
    prop: str,
    kind: str,
    ep_ast: ControllerEndpointAST | None,
    *,
    source,
    svc_by_iface: dict[str, str],
    parsed_svc_cache: dict,
    listable_entities: set[str],
    unique_svc_entity: dict[str, str],
    ui_field_refs: dict[tuple[str, str], str],
) -> str:
    """Infer reference_entity using dual-source agreement (backend AST + UI selector + module OpenAPI)."""
    if kind not in {"integer", "id_array"} or prop == "id":
        return ""
    m_stem = re.fullmatch(r"(.+?)(?:Ids|Id)", prop)
    if not m_stem:
        return ""
    stem = m_stem.group(1)
    if not stem or stem in _POLYMORPHIC_REF_STEMS:
        return ""

    # Source A: Backend service AST validation / single-arg PK lookup calls (+ 1-hop helper forwarding)
    backend_hits: set[str] = set()
    if ep_ast and ep_ast.service_iface:
        loaded = _load_parsed_service(ep_ast.service_iface, source, svc_by_iface, parsed_svc_cache)
        if loaded is not None:
            masked, svc_fields, sigs = loaded
            bodies = _collect_reachable_bodies(masked, sigs, ep_ast.service_method)
            all_txt = "\n".join(masked[bs:be] for _mn, _s, bs, be in bodies)
            cap = prop[0].upper() + prop[1:]
            getter_re = re.compile(rf"(?:\b\w+\s*\.\s*)?get{re.escape(cap)}\s*\(\s*\)\s*$")
            dep_call_re = re.compile(r"\b(\w+)\s*\.\s*(validate\w*|get(?!\w*By(?!Id\b))\w*|selectById)\s*\(")

            all_vdefs = _extract_local_var_defs(all_txt, len(all_txt))
            alias_vars = {
                vname
                for vname, vrhs in all_vdefs.items()
                if re.search(rf"\.get{re.escape(cap)}\s*\(\s*\)", _expand_expr_vars(vrhs, all_vdefs, depth=2))
            }

            def _scan_dep_calls(scan_txt: str, var_names: set[str]) -> None:
                for m in dep_call_re.finditer(scan_txt):
                    dep_type = svc_fields.get(m.group(1), "")
                    te = unique_svc_entity.get(dep_type, "")
                    if not te or te == entity:
                        continue
                    c_args = _split_top_level_call_args(scan_txt, m.end() - 1)
                    if not c_args:
                        continue
                    m_name = m.group(2)
                    if m_name.startswith("validate") and not m_name.endswith("Unique"):
                        if not (1 <= len(c_args) <= 2):
                            continue
                    elif len(c_args) != 1:
                        continue
                    arg0 = c_args[0].strip()
                    if getter_re.search(arg0) or arg0 in var_names:
                        backend_hits.add(te)

            _scan_dep_calls(all_txt, alias_vars)

            # 1-hop private helper parameter forwarding: helper(reqVO.getProp()) -> dep.validate...(param_i)
            for h_name, sig_pos, bs, be in bodies[1:]:
                sig_hdr = masked[sig_pos:bs]
                m_params = re.search(r"\(([^)]*)\)", sig_hdr)
                if not m_params or not m_params.group(1).strip():
                    continue
                p_names = [
                    tok.strip().split()[-1].strip("[] ")
                    for tok in m_params.group(1).split(",")
                    if tok.strip()
                ]
                if not p_names:
                    continue
                forwarded_params: set[str] = set()
                for cm in re.finditer(rf"\b{re.escape(h_name)}\s*\(", all_txt):
                    c_args = _split_top_level_call_args(all_txt, cm.end() - 1)
                    if not c_args:
                        continue
                    for p_idx, a_expr in enumerate(c_args):
                        a_s = a_expr.strip()
                        if p_idx < len(p_names) and p_names[p_idx] and (getter_re.search(a_s) or a_s in alias_vars):
                            forwarded_params.add(p_names[p_idx])
                if forwarded_params:
                    _scan_dep_calls(masked[bs:be], forwarded_params)

    # Source B: Vue selector + tiered structural OpenAPI entity match
    ui_hit = ui_field_refs.get((entity, prop), "")
    ui_hits: set[str] = {ui_hit} if (ui_hit and ui_hit != entity) else set()

    mod = entity.split("/", 1)[0]
    sub_prefix = entity.rsplit("/", 1)[0] if entity.count("/") >= 2 else mod
    kebab = _CAMEL_TO_KEBAB_RE.sub("-", stem).lower()
    mod_prefix = mod + "/"
    schema_hits: set[str] = set()

    # Tier 1: exact sub_prefix/mod/entity/master-data sibling match
    for cand in (
        f"{sub_prefix}/{kebab}",
        f"{mod}/{kebab}",
        f"{mod}/md/{kebab}",
        f"{mod}/md-{kebab}",
        f"{entity}-{kebab}",
    ):
        if cand in listable_entities and cand != entity:
            schema_hits.add(cand)
    if not schema_hits and kebab == "product":
        md_item = f"{mod}/md/item"
        if md_item in listable_entities and md_item != entity:
            schema_hits.add(md_item)

    # Tier 2: child-to-parent prefix & detail/activity sibling match
    if not schema_hits:
        for cand in listable_entities:
            if cand != entity and entity.startswith(cand + "-") and (cand.endswith("/" + kebab) or cand.endswith("-" + kebab)):
                schema_hits.add(cand)
        if not schema_hits and entity.endswith("-detail") and prop == "lineId":
            sib = entity[:-len("-detail")] + "-line"
            if sib in listable_entities:
                schema_hits.add(sib)
        if not schema_hits and entity.endswith("-activity") and kebab == "config":
            sib = entity[:-len("-activity")] + "-config"
            if sib in listable_entities:
                schema_hits.add(sib)

    def _tier_suffix(prefix: str, kb: str) -> set[str]:
        slash_hits = {
            cand
            for cand in listable_entities
            if cand != entity
            and cand.startswith(prefix)
            and cand.count("/") <= 2
            and cand.endswith("/" + kb)
        }
        if slash_hits:
            return slash_hits
        return {
            cand
            for cand in listable_entities
            if cand != entity
            and cand.startswith(prefix)
            and cand.count("/") <= 2
            and cand.endswith("-" + kb)
        }

    def _tier3_mod_suffix(kb: str) -> set[str]:
        if sub_prefix != mod:
            sub_hits = _tier_suffix(sub_prefix + "/", kb)
            if sub_hits:
                return sub_hits
        return _tier_suffix(mod_prefix, kb)

    # Tier 2.5 / 3: submodule-scoped then module-scoped unique suffix match
    if not schema_hits:
        schema_hits = _tier3_mod_suffix(kebab)

    # Tier 4: directional-prefix normalized match
    if not schema_hits:
        for dir_pfx in ("from-", "to-", "source-", "target-", "bom-"):
            if kebab.startswith(dir_pfx) and len(kebab) > len(dir_pfx):
                k_norm = kebab[len(dir_pfx):]
                cand_t4 = _tier3_mod_suffix(k_norm)
                if cand_t4:
                    schema_hits = cand_t4
                    break

    # Tier 5: cross-module conventional fallbacks
    if not schema_hits and re.search(r"(?:^|[a-z])(?:[Uu]ser)(?:Id|Ids)$", prop):
        for cand in listable_entities:
            if cand.endswith("/user") and cand.startswith("system/"):
                schema_hits.add(cand)
    elif not schema_hits and re.search(r"(?:^|[a-z])(?:[Dd]ept)(?:Id|Ids)$", prop):
        for cand in listable_entities:
            if cand.endswith("/dept") and cand.startswith("system/"):
                schema_hits.add(cand)
    elif not schema_hits and re.search(r"(?:^|[a-z])(?:[Ee]mployee)(?:Id|Ids)$", prop):
        for cand in listable_entities:
            if cand.endswith("/employee") and cand.startswith("hrm/"):
                schema_hits.add(cand)
    elif not schema_hits and re.search(r"Warehouse(?:Id|Ids)$", prop):
        for suffix in (f"{sub_prefix}/warehouse", f"{mod}/wm/warehouse", f"{mod}/warehouse"):
            if suffix in listable_entities and suffix != entity:
                schema_hits.add(suffix)
                break

    if backend_hits and ui_hits and not (backend_hits & ui_hits):
        return ""
    if len(backend_hits) == 1:
        te = next(iter(backend_hits))
        if not ui_hits or te in ui_hits:
            return te
        return ""
    if len(ui_hits) == 1:
        te = next(iter(ui_hits))
        if not schema_hits or te in schema_hits:
            return te
        return ""
    if not backend_hits and not ui_hits and len(schema_hits) == 1:
        return next(iter(schema_hits))
    return ""


def _infer_extended_reference(entity: str, prop: str, kind: str, desc: str, available_paths: set[str]) -> str:
    if kind == "integer":
        if prop in {"deptId", "keeperDeptId", "receiveDeptId"} or (entity.startswith("system/dept") and prop == "parentId"):
            return "system/dept"
        if prop in {
            "leaderUserId", "ownerUserId", "managerUserId", "moderatorUserId",
            "keeperUserId", "handoverUserId", "handlerUserId", "userId", "bindUserId",
            "witnessUserId", "financeUserId", "saleUserId", "purchaseUserId",
        }:
            return "system/user"
        if prop in {"leaderEmployeeId", "employeeId", "interviewEmployeeId"}:
            return "hrm/employee"
        if (prop == "areaId" or prop.endswith("AreaId")) and ("地区" in desc or "省" in desc or "区域" in desc):
            return "system/area"
        if prop == "customerId":
            if entity.startswith("erp/") and "/admin-api/erp/customer/simple-list" in available_paths:
                return "erp/customer"
            if "/admin-api/crm/customer/page" in available_paths:
                return "crm/customer"
        if prop == "contractId" and "/admin-api/crm/contract/page" in available_paths:
            return "crm/contract"
        if prop == "businessId" and "/admin-api/crm/business/page" in available_paths:
            return "crm/business"
        if prop == "planId" and entity.startswith("crm/") and "/admin-api/crm/receivable-plan/page" in available_paths:
            return "crm/receivable-plan"
        if prop == "supplierId" and "/admin-api/erp/supplier/simple-list" in available_paths:
            return "erp/supplier"
        if prop == "accountId" and entity.startswith("erp/") and "/admin-api/erp/account/simple-list" in available_paths:
            return "erp/account"
        if prop in {"warehouseId", "sourceWarehouseId", "targetWarehouseId", "fromWarehouseId", "toWarehouseId"}:
            if entity.startswith("wms/") and "/admin-api/wms/warehouse/simple-list" in available_paths:
                return "wms/warehouse"
            if entity.startswith("mes/"):
                mes_wh = f"{entity.split('/', 1)[0]}/wm/warehouse"
                if f"/admin-api/{mes_wh}/simple-list" in available_paths:
                    return mes_wh
                return ""
            if "/admin-api/erp/warehouse/simple-list" in available_paths:
                return "erp/warehouse"
        if entity.startswith("wms/"):
            if prop == "skuId" and "/admin-api/wms/item-sku/page" in available_paths:
                return "wms/item-sku"
            if prop == "categoryId" and "/admin-api/wms/item-category/simple-list" in available_paths:
                return "wms/item-category"
            if prop == "brandId" and "/admin-api/wms/item-brand/simple-list" in available_paths:
                return "wms/item-brand"
            if prop == "merchantId" and "/admin-api/wms/merchant/simple-list" in available_paths:
                return "wms/merchant"
        if prop == "orderId":
            if entity in {"erp/purchase-in", "erp/purchase-return"} and "/admin-api/erp/purchase-order/page" in available_paths:
                return "erp/purchase-order"
            if entity in {"erp/sale-out", "erp/sale-return"} and "/admin-api/erp/sale-order/page" in available_paths:
                return "erp/sale-order"
        if prop == "itemId" and entity.startswith("oa/supply") and "/admin-api/oa/supply-item/page" in available_paths:
            return "oa/supply-item"
        if prop == "spuId" and entity.startswith(("product/", "promotion/")) and "/admin-api/product/spu/page" in available_paths:
            return "product/spu"
        if prop == "brandId" and entity.startswith("product/") and "/admin-api/product/brand/list" in available_paths:
            return "product/brand"
        if prop == "deliveryTemplateId" and entity.startswith("product/") and "/admin-api/trade/delivery/express-template/list-all-simple" in available_paths:
            return "trade/delivery/express-template"
        if prop == "productId":
            if entity.startswith("erp/") and "/admin-api/erp/product/simple-list" in available_paths:
                return "erp/product"
            if entity.startswith("crm/") and ("/admin-api/crm/product/simple-list" in available_paths or "/admin-api/crm/product/page" in available_paths):
                return "crm/product"
        if prop == "productUnitId" and "/admin-api/erp/product-unit/simple-list" in available_paths:
            return "erp/product-unit"
        if prop == "accountSetId" and (
            "/admin-api/fms/config/account-set/simple-list" in available_paths
            or "/admin-api/fms/config/account-set/list" in available_paths
        ):
            return "fms/config/account-set"
        if prop == "voucherWordId" and "/admin-api/fms/config/voucher-word/simple-list" in available_paths:
            return "fms/config/voucher-word"
        if prop == "subjectId" and entity.startswith("fms/") and "/admin-api/fms/config/subject/simple-list" in available_paths:
            return "fms/config/subject"
        if prop == "channelId" and entity.startswith("hrm/") and "/admin-api/hrm/recruit/channel/simple-list" in available_paths:
            return "hrm/recruit/channel"
        if prop == "postId":
            if entity.startswith("hrm/recruit") and "/admin-api/hrm/recruit/post/page" in available_paths:
                return "hrm/recruit/post"
            if "/admin-api/system/post/simple-list" in available_paths:
                return "system/post"
        if prop == "categoryId":
            mod_prefix = entity.split("/", 1)[0]
            cand = f"{mod_prefix}/category"
            if f"/admin-api/{cand}/simple-list" in available_paths or f"/admin-api/{cand}/list" in available_paths:
                return cand
            cand_p = f"{mod_prefix}/product-category"
            if f"/admin-api/{cand_p}/list" in available_paths:
                return cand_p
    if kind == "id_array":
        if prop.endswith("UserIds"):
            return "system/user"
        if prop.endswith("DeptIds"):
            return "system/dept"
        if prop.endswith("EmployeeIds"):
            return "hrm/employee"
        if prop == "postIds":
            return "system/post"
        if prop == "roleIds":
            return "system/role"
        if prop == "menuIds":
            return "system/menu"
    return ""
