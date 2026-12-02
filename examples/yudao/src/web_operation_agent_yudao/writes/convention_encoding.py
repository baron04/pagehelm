"""Reference/dictionary resolution and field encoding extracted verbatim from `convention_writes.py`."""
from __future__ import annotations

from web_operation_agent.business.errors import (
    BusinessToolAuthenticationError as _WoaAuthError,
    BusinessToolPermissionError as _WoaPermError,
)
from web_operation_agent.modeling.spend import BudgetExhausted as _WoaBudgetExhausted
from web_operation_agent.transport.browser import TurnCancelled as _WoaTurnCancelled
_FATAL_READ_ERRORS = (_WoaTurnCancelled, _WoaBudgetExhausted, _WoaAuthError, _WoaPermError)

from collections.abc import MutableMapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
import re

from web_operation_agent.business.compiled_writes import (
    CompiledAggregateUpdateSpec,
    CompiledCreateSpec,
    CompiledFieldDefault,
)
from web_operation_agent.business.convention_writes import (
    ConventionFieldSpec,
    ConventionUpdateSpec,
    _boolean_field_stems,
    _infer_boolean_intent,
)
from web_operation_agent.business.errors import (
    BusinessToolPermissionError,
    BusinessToolReferenceError,
    BusinessToolRequestError,
    BusinessToolUnavailableError,
)
from web_operation_agent.execution.submit_contract import scalar_text
from web_operation_agent.execution.value_source import cn_number, note_candidates

from ..reads.bound_data_reads import current_turn_read_scope
from ..reads.client import YudaoReadRefused, cached_permission_info


_ORTHO_FOLD_TABLE = str.maketrans({"劵": "券", "帐": "账"})
_ELIDE_ZHI_RE = re.compile(r"之([前后内中外])")


def _fold_dict_label(text: object) -> str:
    return str(text or "").strip().translate(_ORTHO_FOLD_TABLE)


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

_SELF_USER_ALIASES = frozenset({"我自己", "本人", "当前用户", "当前登录用户", "当前账号", "我本人"})
_CANDIDATE_SUFFIX = re.compile(r"^(.+?)\s*[（(](?:[A-Za-z][A-Za-z0-9_]*Id\s*[=：:]|ID\s*[=：:]|id\s*[=：:]|编号\s*[=：:]?|#)\s*([A-Za-z0-9_-]+)\s*[）)]$")


class YudaoConventionEncodingMixin:
    """Mixin supplying reference/dictionary lookup and field encoding for `YudaoConventionWritePort`."""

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
            except _FATAL_READ_ERRORS:
                raise
            except Exception:
                user = None
            if not isinstance(user, dict) or user.get("id") is None:
                info = cached_permission_info(self.client)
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
                    except _FATAL_READ_ERRORS:
                        raise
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
            info = cached_permission_info(self.client)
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
