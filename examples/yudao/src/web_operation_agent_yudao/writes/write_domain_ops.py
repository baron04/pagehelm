"""Verified domain write handlers for non-flat / multi-table / full-merge entities."""
from __future__ import annotations

from web_operation_agent.business.errors import (
    BusinessToolAuthenticationError as _WoaAuthError,
    BusinessToolPermissionError as _WoaPermError,
)
from web_operation_agent.modeling.spend import BudgetExhausted as _WoaBudgetExhausted
from web_operation_agent.transport.browser import TurnCancelled as _WoaTurnCancelled
_FATAL_READ_ERRORS = (_WoaTurnCancelled, _WoaBudgetExhausted, _WoaAuthError, _WoaPermError)

from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import re
import secrets
from typing import Any
from zoneinfo import ZoneInfo

from web_operation_agent.business.effects import EffectProjection, RequestedEffect, canonical
from web_operation_agent.business.errors import (
    BusinessMutationIndeterminate,
    BusinessMutationRefusedError,
    BusinessToolPermissionError,
    BusinessToolReferenceError,
    BusinessToolRequestError,
)
from web_operation_agent.business.tools.contracts import BusinessMutationSpec, BusinessToolResult, ToolOperation
from web_operation_agent.business.tools.registry import ToolDefinition
from web_operation_agent.business.write_pipeline import (
    ProposalDiff,
    change_detail,
    create_detail,
    execute_verified_handler_write,
    preserved_detail,
)
from .write_definitions import object_schema, text
from .write_inputs import normalize_local_datetime

_REF_ID_RE = re.compile(r"^(.+?)\s*[（(](?:(?:ID|编号)\s*[=：:]\s*|#)?(\d+)[）)]\s*$")
_PLAIN_ID_RE = re.compile(r"^#?(\d+)$")
_TZ = ZoneInfo("Asia/Shanghai")

_OA_SCHEDULE_TYPES = {"1": 1, "日程提醒": 1, "2": 2, "假日安排": 2}
_OA_PRIORITIES = {"1": 1, "一般": 1, "2": 2, "重要": 2, "3": 3, "紧急": 3}
_OA_SUPPLY_USE_TYPES = {"1": 1, "领用": 1, "2": 2, "借用": 2}
_FMS_DIRECTIONS = {"1": 1, "借": 1, "借方": 1, "2": 2, "贷": 2, "贷方": 2}
_WMS_RECEIPT_TYPES = {
    "100": 100, "生产入库": 100, "生产入库单": 100,
    "101": 101, "采购入库": 101, "采购入库单": 101,
    "102": 102, "退货入库": 102, "退货入库单": 102,
    "103": 103, "归还入库": 103, "归还入库单": 103,
}
_WMS_RECEIPT_TYPE_LABELS = {100: "生产入库", 101: "采购入库", 102: "退货入库", 103: "归还入库"}
_WMS_SHIPMENT_TYPES = {
    "200": 200, "退货出库": 200, "退货出库单": 200,
    "201": 201, "销售出库": 201, "销售出库单": 201,
    "202": 202, "生产出库": 202, "生产出库单": 202,
}
_WMS_SHIPMENT_TYPE_LABELS = {200: "退货出库", 201: "销售出库", 202: "生产出库"}
_MES_WORK_ORDER_TYPES = {
    "1": 1, "自行生产": 1, "自产": 1,
    "2": 2, "代工": 2, "委外生产": 2, "委外": 2,
    "3": 3, "采购": 3, "外购": 3,
}
_MES_WORK_ORDER_TYPE_LABELS = {1: "自行生产", 2: "代工", 3: "采购"}
_MES_WORK_ORDER_SOURCE_TYPES = {
    "1": 1, "客户订单": 1, "销售订单": 1, "订单": 1,
    "2": 2, "库存备货": 2, "备货": 2,
}
_MES_WORK_ORDER_SOURCE_LABELS = {1: "客户订单", 2: "库存备货"}
_FMS_SUBJECT_TYPES = {"1": 1, "资产": 1, "2": 2, "负债": 2, "3": 3, "所有者权益": 3, "4": 4, "成本": 4, "5": 5, "损益": 5, "6": 6, "共同": 6}
_FMS_SUBJECT_CATEGORIES: dict[str, tuple[int, int, str]] = {
    "流动资产": (1, 1, "资产"),
    "非流动资产": (1, 2, "资产"),
    "流动负债": (2, 1, "负债"),
    "非流动负债": (2, 2, "负债"),
    "所有者权益": (3, 1, "所有者权益"),
    "成本": (4, 1, "成本"),
    "营业收入": (5, 1, "损益"),
    "其他收益": (5, 2, "损益"),
    "期间费用": (5, 3, "损益"),
    "其他损失": (5, 4, "损益"),
    "营业成本及税金": (5, 5, "损益"),
    "以前年度损益调整": (5, 6, "损益"),
    "所得税": (5, 7, "损益"),
    "共同": (6, 1, "共同"),
}
_VALID_SUBJECT_CATS = {(t, c) for (t, c, _tn) in _FMS_SUBJECT_CATEGORIES.values()}
_SELF_USER_ALIASES = frozenset({"我自己", "本人", "当前用户", "当前登录用户", "当前账号", "我本人"})
_MEMBER_PRESERVED = (
    "mobile", "status", "email", "avatar", "name", "sex", "areaId",
    "birthday", "mark", "tagIds", "levelId", "groupId", "nickname",
)
_SYSTEM_USER_PRESERVED = (
    "username", "nickname", "remark", "deptId", "postIds",
    "email", "mobile", "sex", "avatar",
)
_SPU_PUT_SCALARS = (
    "name", "keyword", "introduction", "description", "categoryId", "brandId",
    "picUrl", "sliderPicUrls", "sort", "specType", "deliveryTypes",
    "deliveryTemplateId", "giveIntegral", "subCommissionType",
    "virtualSalesCount", "salesCount", "browseCount",
)
_SPU_PRESERVED = (
    "name", "keyword", "introduction", "description", "categoryId", "brandId",
    "picUrl", "sliderPicUrls", "sort", "specType", "deliveryTypes",
    "deliveryTemplateId", "giveIntegral", "subCommissionType",
    "virtualSalesCount", "skus", "status", "price", "marketPrice", "costPrice", "stock",
)
_SKU_SAVE_KEYS = (
    "name", "price", "marketPrice", "costPrice", "barCode", "picUrl",
    "stock", "weight", "volume", "firstBrokeragePrice", "secondBrokeragePrice", "properties",
)
_SCHEDULE_PRESERVED = ("type", "priority", "title", "description", "startTime", "endTime", "remind", "participantUserIds")
_SUBJECT_PRESERVED = (
    "accountSetId", "code", "name", "parentId", "type", "category", "balanceDirection",
    "auxiliaryTypeIds", "currencyIds", "quantityAccounting", "quantityUnit", "cash",
)


def _to_epoch_ms(raw: Any, *, field_label: str) -> int:
    if type(raw) is int and raw > 0:
        return raw
    txt = str(raw or "").strip()
    if not txt:
        raise BusinessToolRequestError(f"{field_label} 不能为空")
    if re.fullmatch(r"\d{10,16}", txt):
        return int(txt)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", txt):
        txt = f"{txt} 00:00:00"
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}", txt):
        txt = f"{txt.replace('T', ' ')}:00"
    else:
        txt = txt.replace("T", " ")
    norm = normalize_local_datetime(txt)
    return int(datetime.strptime(norm, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_TZ).timestamp() * 1000)


def _format_epoch_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _ts_matches(expected_ms: int, actual_val: Any) -> bool:
    if type(actual_val) is int:
        return actual_val == expected_ms
    if isinstance(actual_val, str) and actual_val.strip():
        try:
            return _to_epoch_ms(actual_val, field_label="timestamp") == expected_ms
        except BusinessToolRequestError:
            return False
    return False


def _dec(raw: Any, *, field_label: str) -> Decimal:
    if raw is None or isinstance(raw, bool):
        raise BusinessToolRequestError(f"{field_label} 须为有效数字")
    try:
        return Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise BusinessToolRequestError(f"{field_label} 须为有效数字") from exc


def _dec_matches(expected: Any, actual: Any) -> bool:
    if expected is None or expected == "":
        return actual is None or actual == ""
    try:
        return Decimal(str(expected)) == Decimal(str(actual))
    except (InvalidOperation, ValueError):
        return expected == actual


def _map_enum(raw: Any, table: dict[str, int], *, field_label: str) -> int:
    if type(raw) is int and raw in set(table.values()):
        return raw
    key = str(raw or "").strip()
    if key in table:
        return table[key]
    raise BusinessToolRequestError(f"{field_label} 值无效: {raw!r}")


def _parse_id_hint(raw: Any) -> tuple[str, int | None]:
    txt = str(raw or "").strip()
    if not txt:
        return "", None
    # 11-digit PRC mobile numbers are lookup strings, never bare record IDs.
    if re.fullmatch(r"1\d{10}", txt):
        return txt, None
    m_plain = _PLAIN_ID_RE.fullmatch(txt)
    if m_plain:
        return "", int(m_plain.group(1))
    m_ref = _REF_ID_RE.fullmatch(txt)
    if m_ref:
        return m_ref.group(1).strip(), int(m_ref.group(2))
    return txt, None


def _list_rows(client, path: str, *, paged: bool = False, **params) -> list[dict]:
    if not paged:
        res = client.get(path, **params)
        if not isinstance(res, list):
            raise BusinessToolRequestError(f"native list {path} is unavailable")
        return [r for r in res if isinstance(r, dict)]
    rows, total = [], None
    for page in range(1, 6):
        res = client.get(path, **params, pageNo=page, pageSize=100)
        if not isinstance(res, dict) or not isinstance(res.get("list"), list):
            raise BusinessToolRequestError(f"native page {path} is unavailable")
        cur_total = res.get("total")
        if total is None and type(cur_total) is int:
            total = cur_total
        rows.extend(r for r in res["list"] if isinstance(r, dict))
        if total is None or len(rows) >= total or not res["list"]:
            break
    return rows


def _pick_unique(rows: list[dict], raw: Any, *, entity: str, keys: tuple[str, ...]) -> dict:
    name_hint, id_hint = _parse_id_hint(raw)
    if id_hint is not None:
        id_hits = [r for r in rows if str(r.get("id")) == str(id_hint)]
        if len(id_hits) == 1:
            return id_hits[0]
    exact = [
        r for r in rows
        if any(str(r.get(k) or "").strip() == name_hint for k in keys if r.get(k) is not None)
    ] if name_hint else []
    if len(exact) == 1:
        return exact[0]
    cands = exact or rows
    choices = tuple(
        dict.fromkeys(
            f"{next((str(r[k]) for k in keys if r.get(k)), r.get('id'))}（ID={r['id']}）"
            for r in cands if r.get("id") is not None
        )
    )[:6]
    raise BusinessToolReferenceError(f"{entity} 记录不存在或存在同名歧义，请提供明确名称或 ID", entity=entity, choices=choices)


def _resolve_account_set(client, raw: Any) -> dict:
    rows = _list_rows(client, "fms/config/account-set/list")
    if not raw or not str(raw).strip():
        if len(rows) == 1:
            return rows[0]
        choices = tuple(f"{r.get('name', '')}（ID={r['id']}）" for r in rows if r.get("id") is not None)[:6]
        raise BusinessToolReferenceError("存在多个账套，请明确指定 accountSet", entity="fms/config/account-set", choices=choices)
    return _pick_unique(rows, raw, entity="fms/config/account-set", keys=("name",))


def _resolve_product_and_unit(client, product_raw: Any) -> tuple[dict, int]:
    name_hint, id_hint = _parse_id_hint(product_raw)
    prod: dict | None = None
    if id_hint is not None:
        try:
            detail = client.get("erp/product/get", id=id_hint)
            if isinstance(detail, dict) and str(detail.get("id")) == str(id_hint):
                prod = detail
        except _FATAL_READ_ERRORS:
            raise
        except Exception:
            prod = None
    if prod is None:
        prod_rows: list[dict] = []
        if name_hint:
            try:
                prod_rows = _list_rows(client, "erp/product/page", paged=True, name=name_hint)
            except _FATAL_READ_ERRORS:
                raise
            except Exception:
                prod_rows = []
            if not prod_rows:
                try:
                    prod_rows = _list_rows(client, "erp/product/page", paged=True, barCode=name_hint)
                except _FATAL_READ_ERRORS:
                    raise
                except Exception:
                    prod_rows = []
        if not prod_rows:
            try:
                prod_rows = _list_rows(client, "erp/product/simple-list")
            except _FATAL_READ_ERRORS:
                raise
            except Exception:
                prod_rows = []
        if not prod_rows:
            prod_rows = _list_rows(client, "erp/product/page", paged=True)
        prod = _pick_unique(prod_rows, product_raw, entity="erp/product", keys=("name", "barCode"))
    uid = prod.get("unitId")
    if type(uid) is not int:
        detail = client.get("erp/product/get", id=prod["id"])
        uid = detail.get("unitId") if isinstance(detail, dict) else None
    if type(uid) is not int:
        raise BusinessToolRequestError(f"产品 {prod.get('name')} 缺少默认计量单位 unitId")
    return prod, uid


def _member_put_body(record: dict) -> dict:
    body: dict[str, Any] = {"id": record["id"]}
    for key in _MEMBER_PRESERVED:
        if key not in record:
            continue
        val = record[key]
        if key == "birthday" and isinstance(val, str) and val.strip():
            body[key] = _to_epoch_ms(val, field_label="birthday")
        elif key == "tagIds":
            body[key] = list(val) if isinstance(val, list) else ([] if val is None else val)
        else:
            body[key] = val
    return body


def _normalize_spu_skus(raw_skus: Any, *, fallback_name: str = "") -> list[dict[str, Any]]:
    if not isinstance(raw_skus, list):
        return []
    out: list[dict[str, Any]] = []
    for sku in raw_skus:
        if not isinstance(sku, dict):
            continue
        item: dict[str, Any] = {}
        for k in _SKU_SAVE_KEYS:
            if k == "properties":
                props = sku.get("properties")
                if isinstance(props, list):
                    item["properties"] = [
                        {
                            pk: p[pk]
                            for pk in ("propertyId", "propertyName", "valueId", "valueName")
                            if pk in p
                        }
                        for p in props
                        if isinstance(p, dict)
                    ]
                else:
                    item["properties"] = []
            elif k in sku:
                item[k] = sku[k]
        if not item.get("name") and fallback_name:
            item["name"] = fallback_name
        out.append(item)
    return out


def _spu_put_body(record: dict) -> dict[str, Any]:
    body: dict[str, Any] = {"id": record["id"]}
    for key in _SPU_PUT_SCALARS:
        if key not in record:
            continue
        val = record[key]
        if key in ("sliderPicUrls", "deliveryTypes"):
            body[key] = list(val) if isinstance(val, list) else ([] if val is None else val)
        else:
            body[key] = val
    body["skus"] = _normalize_spu_skus(record.get("skus"), fallback_name=str(record.get("name") or ""))
    return body


def _system_user_put_body(record: dict) -> dict[str, Any]:
    body: dict[str, Any] = {"id": record["id"]}
    for key in _SYSTEM_USER_PRESERVED:
        if key not in record:
            continue
        val = record[key]
        if key == "postIds":
            body[key] = list(val) if isinstance(val, list) else ([] if val is None else val)
        else:
            body[key] = val
    return body


def _fields_equal(field: str, expected: Any, actual: Any) -> bool:
    if field in ("birthday", "startTime", "endTime", "applyTime", "voucherTime", "orderTime", "inTime"):
        if expected is None:
            return actual is None
        return _ts_matches(int(expected), actual)
    if field in ("tagIds", "postIds", "participantUserIds", "auxiliaryTypeIds", "currencyIds", "deliveryTypes"):
        exp_list = sorted(expected) if isinstance(expected, list) else []
        act_list = sorted(actual) if isinstance(actual, list) else []
        return exp_list == act_list
    if field == "sliderPicUrls":
        exp_list = list(expected) if isinstance(expected, list) else []
        act_list = list(actual) if isinstance(actual, list) else []
        return exp_list == act_list
    if field == "skus":
        exp_skus = _normalize_spu_skus(expected)
        act_skus = _normalize_spu_skus(actual)
        if len(exp_skus) != len(act_skus):
            return False
        for e_s, a_s in zip(exp_skus, act_skus):
            if not e_s.get("name"):
                e_cmp = {k: v for k, v in e_s.items() if k != "name"}
                a_cmp = {k: v for k, v in a_s.items() if k != "name"}
                if e_cmp != a_cmp:
                    return False
            elif e_s != a_s:
                return False
        return True
    return expected == actual


def _effect_values(raw: dict) -> dict:
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if v is None or type(v) in (str, int, float, bool):
            out[k] = v
        elif isinstance(v, list):
            out[k] = [
                f"{idx}:{canonical(item) if isinstance(item, dict) else item}"[:500]
                for idx, item in enumerate(v[:80], 1)
            ]
        else:
            out[k] = str(v)[:500]
    return out


class DomainEffects:
    def __init__(self, operation: str):
        if operation not in DOMAIN_OP_NAMES:
            raise ValueError(f"unknown domain operation: {operation}")
        self.operation = operation

    def project_inputs(self, inputs: dict) -> RequestedEffect:
        ent = _OP_ENTITIES[self.operation]
        if self.operation.endswith("_update") or self.operation == "product_comment_reply":
            vals = dict(inputs.get("changes") or {}) if self.operation.endswith("_update") else {
                k: v for k, v in inputs.items() if k != "target"
            }
            return RequestedEffect(ent, "update", ent, str(inputs.get("target", "")), canonical(_effect_values(vals)))
        return RequestedEffect(ent, "create", values_json=canonical(_effect_values(inputs)))


class _DomainOpsHandler:
    def __init__(self, client, operation: str, goal_data, base_factory, *, dictionary_rows=None):
        self.client, self.operation, self.goal_data = client, operation, goal_data
        self.base = base_factory(client, operation, goal_data)
        self.dictionary_rows = dictionary_rows

    def _resolve_member(self, target: Any) -> dict:
        name_hint, id_hint = _parse_id_hint(target)
        if id_hint is not None:
            try:
                rec = self.client.get("member/user/get", id=id_hint)
            except _FATAL_READ_ERRORS:
                raise
            except Exception:
                rec = None
            if isinstance(rec, dict) and str(rec.get("id")) == str(id_hint):
                return rec
        params = {"mobile": name_hint} if re.fullmatch(r"1\d{10}", name_hint) else ({"nickname": name_hint} if name_hint else {})
        rows = _list_rows(self.client, "member/user/page", paged=True, **params)
        hit = _pick_unique(rows, target, entity="member/user", keys=("nickname", "mobile", "name"))
        rec = self.client.get("member/user/get", id=hit["id"])
        if not isinstance(rec, dict) or str(rec.get("id")) != str(hit["id"]):
            raise BusinessToolRequestError("member user detail is unavailable")
        return rec

    def _resolve_comment(self, target: Any) -> dict:
        _, id_hint = _parse_id_hint(target)
        if id_hint is not None:
            rec = self.client.get("product/comment/get", id=id_hint)
            if isinstance(rec, dict) and str(rec.get("id")) == str(id_hint):
                return rec
        rows = _list_rows(self.client, "product/comment/page", paged=True)
        hit = _pick_unique(rows, target, entity="product/comment", keys=("content", "userNickname", "spuName"))
        rec = self.client.get("product/comment/get", id=hit["id"])
        if not isinstance(rec, dict) or str(rec.get("id")) != str(hit["id"]):
            raise BusinessToolRequestError("product comment detail is unavailable")
        return rec

    def _resolve_schedule(self, target: Any) -> dict:
        name_hint, id_hint = _parse_id_hint(target)
        if id_hint is not None:
            rec = self.client.get("oa/schedule/get", id=id_hint)
            if isinstance(rec, dict) and str(rec.get("id")) == str(id_hint):
                return rec
        rows: list[dict] = []
        if name_hint:
            try:
                rows = _list_rows(self.client, "oa/schedule/my-page", paged=True, title=name_hint)
            except _FATAL_READ_ERRORS:
                raise
            except Exception:
                rows = []
        if not rows:
            rows = _list_rows(self.client, "oa/schedule/my-page", paged=True)
        hit = _pick_unique(rows, target, entity="oa/schedule", keys=("title",))
        rec = self.client.get("oa/schedule/get", id=hit["id"])
        if not isinstance(rec, dict) or str(rec.get("id")) != str(hit["id"]):
            raise BusinessToolRequestError("schedule detail is unavailable")
        return rec

    def _resolve_self_user_id(self) -> int:
        try:
            profile = self.client.get("system/user/profile/get")
            if isinstance(profile, dict) and type(profile.get("id")) is int:
                return int(profile["id"])
        except _FATAL_READ_ERRORS:
            raise
        except Exception:
            pass
        from ..reads.client import cached_permission_info
        info = cached_permission_info(self.client)
        user = info.get("user") if isinstance(info, dict) else None
        if isinstance(user, dict) and type(user.get("id")) is int:
            return int(user["id"])
        raise BusinessToolRequestError("当前登录账号信息不可读，无法绑定当前用户。")

    def _resolve_users(self, raw_users: Any) -> list[int]:
        if raw_users is None:
            return []
        if not isinstance(raw_users, list):
            raise BusinessToolRequestError("参与人列表格式无效")
        if all(type(u) is int for u in raw_users):
            return list(raw_users)
        users: list[dict] | None = None
        out: list[int] = []
        for u in raw_users:
            if type(u) is int:
                out.append(u)
                continue
            if str(u or "").strip() in _SELF_USER_ALIASES:
                out.append(self._resolve_self_user_id())
                continue
            if users is None:
                users = _list_rows(self.client, "system/user/simple-list")
            out.append(int(_pick_unique(users, u, entity="system/user", keys=("nickname", "username"))["id"]))
        return out

    def _resolve_system_user(self, target: Any) -> dict:
        name_hint, id_hint = _parse_id_hint(target)
        if id_hint is not None:
            try:
                rec = self.client.get("system/user/get", id=id_hint)
            except _FATAL_READ_ERRORS:
                raise
            except Exception:
                rec = None
            if isinstance(rec, dict) and str(rec.get("id")) == str(id_hint):
                return rec
        if name_hint in _SELF_USER_ALIASES:
            uid = self._resolve_self_user_id()
            rec = self.client.get("system/user/get", id=uid)
            if isinstance(rec, dict) and str(rec.get("id")) == str(uid):
                return rec
        rows: list[dict] = []
        try:
            page_params = {"mobile": name_hint} if re.fullmatch(r"1\d{10}", name_hint) else {}
            rows = _list_rows(self.client, "system/user/page", paged=True, **page_params)
        except _FATAL_READ_ERRORS:
            raise
        except Exception:
            rows = []
        if not rows:
            rows = _list_rows(self.client, "system/user/simple-list")
        hit = _pick_unique(rows, target, entity="system/user", keys=("username", "nickname", "mobile"))
        rec = self.client.get("system/user/get", id=hit["id"])
        if not isinstance(rec, dict) or str(rec.get("id")) != str(hit["id"]):
            raise BusinessToolRequestError("system user detail is unavailable")
        return rec

    def _prepare_system_user_update(self, inputs: dict) -> tuple[dict, list, list[str], dict]:
        changes = dict(inputs.get("changes") or {})
        if not changes:
            raise BusinessToolRequestError("changes 不能为空")
        if "password" in changes:
            raise BusinessToolRequestError("system_user_update 不支持修改密码，请通过独立密码接口办理")
        before = self._resolve_system_user(inputs["target"])
        body = _system_user_put_body(before)
        details: list = []
        changed_keys: list[str] = []
        for k, v in changes.items():
            if k not in _SYSTEM_USER_PRESERVED:
                raise BusinessToolRequestError(f"system_user_update 不支持修改字段 {k}")
            if k == "sex":
                sex_map = {"1": 1, "男": 1, "2": 2, "女": 2, "0": 0, "未知": 0}
                new_val: Any = v if type(v) is int and v in (0, 1, 2) else sex_map.get(str(v).strip())
                if new_val is None:
                    raise BusinessToolRequestError(f"性别值无效: {v!r}")
            elif k == "deptId":
                if v in ("", None):
                    new_val = None
                elif type(v) is int:
                    new_val = v
                else:
                    depts = _list_rows(self.client, "system/dept/simple-list")
                    dept_token = str(v).strip().rsplit("/", 1)[-1]
                    new_val = int(_pick_unique(depts, dept_token, entity="system/dept", keys=("name",))["id"])
            elif k == "postIds":
                if not isinstance(v, list):
                    raise BusinessToolRequestError("postIds 须为数组")
                if all(type(x) is int for x in v):
                    new_val = list(dict.fromkeys(v))
                else:
                    posts = _list_rows(self.client, "system/post/simple-list")
                    new_val = list(dict.fromkeys(
                        int(_pick_unique(posts, x, entity="system/post", keys=("name", "code"))["id"]) for x in v
                    ))
            else:
                new_val = v
            old_val = body.get(k)
            body[k] = new_val
            changed_keys.append(k)
            details.append(change_detail(k, str(old_val), str(new_val)))
        preserved_keys = [k for k in _SYSTEM_USER_PRESERVED if k not in changed_keys and k in body]
        preserved_snap = {k: body[k] for k in preserved_keys}
        if preserved_keys:
            details.append(preserved_detail("未提及字段", "、".join(preserved_keys) + "（保留原值，不修改密码）"))
        return {
            "entity": "system/user",
            "method": "PUT",
            "path": "system/user/update",
            "readback": "get",
            "record_id": before["id"],
            "body": body,
            "before_snapshot": _system_user_put_body(before),
            "expected": {k: body[k] for k in changed_keys},
            "preserved": preserved_snap,
            "preserved_keys": preserved_keys,
        }, details, [f"{before.get('nickname') or before.get('username')}（ID={before['id']}）"], dict(changes)

    def _resolve_product_spu(self, target: Any) -> dict:
        name_hint, id_hint = _parse_id_hint(target)
        if id_hint is not None:
            rec = self.client.get("product/spu/get-detail", id=id_hint)
            if isinstance(rec, dict) and str(rec.get("id")) == str(id_hint):
                return rec
        seen: set[str] = set()
        rows: list[dict] = []
        for tab_type in (0, 1, 2, 3, 4):
            params: dict[str, Any] = {"tabType": tab_type}
            if name_hint:
                params["name"] = name_hint
            try:
                part = _list_rows(self.client, "product/spu/page", paged=True, **params)
            except _FATAL_READ_ERRORS:
                raise
            except Exception:
                part = []
            for r in part:
                rk = str(r.get("id"))
                if rk not in seen:
                    seen.add(rk)
                    rows.append(r)
        hit = _pick_unique(rows, target, entity="product/spu", keys=("name",))
        rec = self.client.get("product/spu/get-detail", id=hit["id"])
        if not isinstance(rec, dict) or str(rec.get("id")) != str(hit["id"]):
            raise BusinessToolRequestError("product spu detail is unavailable")
        return rec

    def _prepare_product_spu_update(self, inputs: dict) -> tuple[dict, list, list[str], dict]:
        changes = dict(inputs.get("changes") or {})
        if not changes:
            raise BusinessToolRequestError("changes 不能为空")
        before = self._resolve_product_spu(inputs["target"])
        body = _spu_put_body(before)
        if not body.get("skus"):
            raise BusinessToolRequestError("目标商品缺少 SKU 明细，拒绝提交无损更新")
        editable = {
            "name", "keyword", "introduction", "description", "categoryId", "brandId",
            "picUrl", "sort", "deliveryTemplateId", "giveIntegral", "subCommissionType",
            "virtualSalesCount",
        }
        details: list = []
        changed_keys: list[str] = []
        for k, v in changes.items():
            if k not in editable:
                raise BusinessToolRequestError(f"product_spu_update 仅支持顶层标量字段修改，不支持 {k}")
            if k == "categoryId":
                if type(v) is int:
                    new_val: Any = v
                else:
                    cats = _list_rows(self.client, "product/category/list")
                    cat_token = str(v).strip().rsplit("/", 1)[-1]
                    new_val = int(_pick_unique(cats, cat_token, entity="product/category", keys=("name",))["id"])
            elif k == "brandId":
                if type(v) is int:
                    new_val = v
                else:
                    try:
                        brands = _list_rows(self.client, "product/brand/list-all-simple")
                    except _FATAL_READ_ERRORS:
                        raise
                    except Exception:
                        brands = _list_rows(self.client, "product/brand/page", paged=True)
                    new_val = int(_pick_unique(brands, v, entity="product/brand", keys=("name",))["id"])
            elif k == "deliveryTemplateId":
                if v in ("", None):
                    new_val = None
                elif type(v) is int:
                    new_val = v
                else:
                    tpls = _list_rows(self.client, "trade/delivery/express-template/list-all-simple")
                    new_val = int(_pick_unique(tpls, v, entity="trade/delivery/express-template", keys=("name",))["id"])
            elif k in ("sort", "giveIntegral", "virtualSalesCount"):
                if isinstance(v, bool) or not re.fullmatch(r"-?\d+", str(v).strip()):
                    raise BusinessToolRequestError(f"字段 {k} 须为整数")
                new_val = int(str(v).strip())
            elif k == "subCommissionType":
                if isinstance(v, bool):
                    new_val = v
                else:
                    sv = str(v).strip().lower()
                    if sv in ("true", "1", "单独设置", "手动"):
                        new_val = True
                    elif sv in ("false", "0", "默认设置", "自动"):
                        new_val = False
                    else:
                        raise BusinessToolRequestError(f"分销类型 subCommissionType 值无效: {v!r}")
            else:
                new_val = v
            old_val = body.get(k)
            body[k] = new_val
            changed_keys.append(k)
            details.append(change_detail(k, str(old_val), str(new_val)))
        before_snap = {k: before[k] for k in _SPU_PRESERVED if k in before}
        before_snap["skus"] = _normalize_spu_skus(before.get("skus"))
        preserved_keys = [k for k in _SPU_PRESERVED if k not in changed_keys and k in before_snap]
        preserved_snap = {k: before_snap[k] for k in preserved_keys}
        details.append(
            preserved_detail(
                "未提及字段与子表",
                f"保留既有 {len(body['skus'])} 条 SKU、sliderPicUrls({len(body.get('sliderPicUrls') or [])})、deliveryTypes({body.get('deliveryTypes') or []}) 及全部未改标量",
            )
        )
        return {
            "entity": "product/spu",
            "method": "PUT",
            "path": "product/spu/update",
            "readback": "get_detail",
            "record_id": before["id"],
            "body": body,
            "before_snapshot": before_snap,
            "expected": {k: body[k] for k in changed_keys},
            "preserved": preserved_snap,
            "preserved_keys": preserved_keys,
        }, details, [f"{before.get('name')}（ID={before['id']}）"], dict(changes)

    def _prepare_coupon_send(self, inputs: dict) -> tuple[dict, list, list[str], dict]:
        tpl_raw = inputs.get("template")
        users_raw = inputs.get("users")
        if not tpl_raw or not str(tpl_raw).strip():
            raise BusinessToolRequestError("template 不能为空")
        if not isinstance(users_raw, list) or not users_raw:
            raise BusinessToolRequestError("users 须为非空会员用户数组")
        name_hint, tpl_id_hint = _parse_id_hint(tpl_raw)
        if tpl_id_hint is not None:
            tpl = self.client.get("promotion/coupon-template/get", id=tpl_id_hint)
            if not isinstance(tpl, dict) or str(tpl.get("id")) != str(tpl_id_hint):
                raise BusinessToolRequestError("优惠券模板详情不可读")
        else:
            tpls: list[dict] = []
            if name_hint:
                try:
                    tpls = _list_rows(self.client, "promotion/coupon-template/page", paged=True, name=name_hint)
                except _FATAL_READ_ERRORS:
                    raise
                except Exception:
                    tpls = []
            if not tpls:
                tpls = _list_rows(self.client, "promotion/coupon-template/page", paged=True)
            hit = _pick_unique(tpls, tpl_raw, entity="promotion/coupon-template", keys=("name",))
            tpl = self.client.get("promotion/coupon-template/get", id=hit["id"])
            if not isinstance(tpl, dict) or str(tpl.get("id")) != str(hit["id"]):
                tpl = hit
        if tpl.get("status") not in (None, 0):
            raise BusinessToolRequestError(f"优惠券模板「{tpl.get('name')}」当前非开启状态（status={tpl.get('status')}），无法发放")
        user_ids: list[int] = []
        user_labels: list[str] = []
        for u in users_raw:
            m = self._resolve_member(u)
            uid = int(m["id"])
            if uid in user_ids:
                raise BusinessToolRequestError(f"目标会员重复：{m.get('nickname') or m.get('mobile')}（ID={uid}）")
            user_ids.append(uid)
            user_labels.append(f"{m.get('nickname') or m.get('mobile') or uid}（ID={uid}）")
        existing_coupons = _list_rows(self.client, "promotion/coupon/page", paged=True, templateId=tpl["id"])
        before_counts = {
            str(uid): sum(1 for c in existing_coupons if str(c.get("userId")) == str(uid))
            for uid in user_ids
        }
        before_ids = sorted(
            int(c["id"]) for c in existing_coupons
            if c.get("id") is not None and str(c.get("userId")) in before_counts
        )
        body = {"templateId": int(tpl["id"]), "userIds": user_ids}
        details = [
            create_detail("优惠券模板", f"{tpl.get('name')}（ID={tpl['id']}）"),
            create_detail("发放目标会员", "、".join(user_labels)),
        ]
        return {
            "entity": "promotion/coupon",
            "method": "POST",
            "path": "promotion/coupon/send",
            "readback": "coupon_send",
            "record_id": None,
            "body": body,
            "before_snapshot": {"before_counts": before_counts, "before_ids": before_ids},
            "expected": {"templateId": int(tpl["id"]), "userIds": user_ids},
            "preserved": {},
            "preserved_keys": [],
        }, details, [f"发放优惠券「{tpl.get('name')}」→ {'、'.join(user_labels)}"], {"template": str(tpl.get("name") or tpl["id"]), "users": user_labels}

    def _prepare_member_update(self, inputs: dict) -> tuple[dict, list, list[str], dict]:
        changes = dict(inputs.get("changes") or {})
        if not changes:
            raise BusinessToolRequestError("changes 不能为空")
        before = self._resolve_member(inputs["target"])
        body = _member_put_body(before)
        details: list = []
        changed_keys: list[str] = []
        for k, v in changes.items():
            if k == "status":
                new_val: Any = 0 if str(v).strip() == "开启" else (1 if str(v).strip() == "关闭" else int(v))
            elif k == "sex":
                sex_map = {"1": 1, "男": 1, "2": 2, "女": 2, "0": 0, "未知": 0}
                new_val = sex_map.get(str(v).strip(), v)
            elif k == "birthday":
                if v in ("", None):
                    raise BusinessToolRequestError("更新接口不支持清空出生日期 birthday")
                new_val = _to_epoch_ms(v, field_label="出生日期")
            elif k == "tagIds":
                if not isinstance(v, list):
                    raise BusinessToolRequestError("tagIds 须为数组")
                if all(type(x) is int for x in v):
                    new_val = list(v)
                else:
                    tags = _list_rows(self.client, "member/tag/list-all-simple")
                    new_val = [int(_pick_unique(tags, x, entity="member/tag", keys=("name",))["id"]) for x in v]
            elif k == "levelId":
                if v in ("", None):
                    raise BusinessToolRequestError("更新接口不支持将等级设为 null")
                elif type(v) is int:
                    new_val = v
                else:
                    levels = _list_rows(self.client, "member/level/list-all-simple")
                    new_val = int(_pick_unique(levels, v, entity="member/level", keys=("name",))["id"])
            elif k == "groupId":
                if v in ("", None):
                    raise BusinessToolRequestError("更新接口不支持清空用户分组 groupId")
                elif type(v) is int:
                    new_val = v
                else:
                    groups = _list_rows(self.client, "member/group/list-all-simple")
                    new_val = int(_pick_unique(groups, v, entity="member/group", keys=("name",))["id"])
            elif k == "areaId" and v is None:
                raise BusinessToolRequestError("更新接口不支持将地区 areaId 设为 null")
            else:
                new_val = v
            old_val = body.get(k)
            body[k] = new_val
            changed_keys.append(k)
            details.append(change_detail(k, str(old_val), str(new_val)))
        preserved_keys = [k for k in _MEMBER_PRESERVED if k not in changed_keys and k in body]
        preserved_snap = {k: body[k] for k in preserved_keys}
        if preserved_keys:
            details.append(preserved_detail("未提及字段", "、".join(preserved_keys) + "（保留原值）"))
        return {
            "entity": "member/user",
            "method": "PUT",
            "path": "member/user/update",
            "readback": "get",
            "record_id": before["id"],
            "body": body,
            "before_snapshot": _member_put_body(before),
            "expected": {k: body[k] for k in changed_keys},
            "preserved": preserved_snap,
            "preserved_keys": preserved_keys,
        }, details, [f"{before.get('nickname') or before.get('mobile')}（ID={before['id']}）"], dict(changes)

    def _prepare_comment_reply(self, inputs: dict) -> tuple[dict, list, list[str], dict]:
        reply = str(inputs.get("replyContent") or "").strip()
        if not reply:
            raise BusinessToolRequestError("replyContent 不能为空")
        comment = self._resolve_comment(inputs["target"])
        body = {"id": comment["id"], "replyContent": reply}
        details = [change_detail("replyContent", str(comment.get("replyContent") or ""), reply)]
        return {
            "entity": "product/comment",
            "method": "PUT",
            "path": "product/comment/reply",
            "readback": "get",
            "record_id": comment["id"],
            "body": body,
            "before_snapshot": {"id": comment["id"], "replyStatus": comment.get("replyStatus"), "replyContent": comment.get("replyContent")},
            "expected": {"replyStatus": True, "replyContent": reply},
            "preserved": {},
            "preserved_keys": [],
        }, details, [f"评价#{comment['id']}({comment.get('spuName') or ''})"], {"replyContent": reply}

    def _prepare_oa_supply_apply(self, inputs: dict) -> tuple[dict, list, list[str], dict]:
        apply_ms = _to_epoch_ms(inputs["applyTime"], field_label="领用日期")
        use_type = _map_enum(inputs["useType"], _OA_SUPPLY_USE_TYPES, field_label="使用类型")
        pm_raw = inputs.get("pickupMethod", 1)
        pickup_map = {"1": 1, "自取": 1, "自领": 1, "个人领取": 1, "2": 2, "代领": 2, "派发": 2, "配送": 2}
        if self.dictionary_rows:
            for row in self.dictionary_rows:
                if isinstance(row, dict) and row.get("dictType") == "oa_supply_pickup_method":
                    lbl = str(row.get("label") or "").strip()
                    val = str(row.get("value") or "").strip()
                    if lbl and val.isdigit():
                        pickup_map[lbl] = int(val)
        pickup = pm_raw if (type(pm_raw) is int and pm_raw >= 1) else pickup_map.get(str(pm_raw).strip(), 1 if str(pm_raw).strip() == "" else None)
        if type(pickup) is not int or pickup < 1:
            raise BusinessToolRequestError(f"领取方式无效: {pm_raw!r}")
        reason = str(inputs.get("reason") or "").strip()
        if not reason:
            raise BusinessToolRequestError("申请事由不能为空")
        raw_items = inputs.get("items") or []
        if not isinstance(raw_items, list) or not raw_items:
            raise BusinessToolRequestError("领用明细 items 不能为空")
        supply_rows = _list_rows(self.client, "oa/supply-item/select-page", paged=True)
        items_body = []
        for idx, it in enumerate(raw_items, 1):
            prod = _pick_unique(supply_rows, it["item"], entity="oa/supply-item", keys=("name", "itemName"))
            qty = int(it["applyQuantity"])
            if qty < 1:
                raise BusinessToolRequestError(f"第{idx}行领用数量须大于等于 1")
            items_body.append({"itemId": prod["id"], "applyQuantity": qty})
        body: dict[str, Any] = {
            "applyTime": apply_ms,
            "useType": use_type,
            "pickupMethod": pickup,
            "reason": reason,
            "items": items_body,
            "fileUrls": list(inputs.get("fileUrls") or []),
        }
        if inputs.get("remark"):
            body["remark"] = str(inputs["remark"])
        details = [
            create_detail("applyTime", _format_epoch_ms(apply_ms)),
            create_detail("useType", str(use_type)),
            create_detail("pickupMethod", str(pickup)),
            create_detail("reason", reason),
            create_detail("items", f"{len(items_body)}项用品"),
        ]
        return {
            "entity": "oa/supply-apply",
            "method": "POST",
            "path": "oa/supply-apply/create",
            "readback": "get",
            "record_id": None,
            "body": body,
            "expected": {"useType": use_type, "pickupMethod": pickup, "reason": reason, "applyTime": apply_ms, "_items_len": len(items_body)},
            "preserved": {},
            "preserved_keys": [],
        }, details, [reason], inputs

    def _prepare_oa_schedule(self, inputs: dict, *, is_update: bool) -> tuple[dict, list, list[str], dict]:
        if is_update:
            before = self._resolve_schedule(inputs["target"])
            existing_pids = before.get("participantUserIds")
            if existing_pids is None and isinstance(before.get("participants"), list):
                existing_pids = [p["userId"] for p in before["participants"] if isinstance(p, dict) and p.get("userId") is not None]
            base_body = {
                "id": before["id"],
                "type": before.get("type"),
                "priority": before.get("priority"),
                "title": before.get("title"),
                "description": before.get("description"),
                "startTime": _to_epoch_ms(before["startTime"], field_label="startTime"),
                "endTime": _to_epoch_ms(before["endTime"], field_label="endTime"),
                "remind": bool(before.get("remind", False)),
                "participantUserIds": list(existing_pids or []),
            }
            changes = dict(inputs.get("changes") or {})
            if not changes:
                raise BusinessToolRequestError("changes 不能为空")
            snap = dict(base_body)
            details: list = []
            changed_keys: list[str] = []
            for k, v in changes.items():
                old_v = base_body.get(k)
                if k == "type":
                    nv: Any = _map_enum(v, _OA_SCHEDULE_TYPES, field_label="日程类型")
                elif k == "priority":
                    nv = _map_enum(v, _OA_PRIORITIES, field_label="优先级")
                elif k in ("startTime", "endTime"):
                    nv = _to_epoch_ms(v, field_label=k)
                elif k == "participantUserIds":
                    nv = self._resolve_users(v)
                else:
                    nv = v
                base_body[k] = nv
                changed_keys.append(k)
                details.append(change_detail(k, str(old_v), str(nv)))
            if base_body["startTime"] >= base_body["endTime"]:
                raise BusinessToolRequestError("日程结束时间必须晚于开始时间")
            preserved_keys = [k for k in _SCHEDULE_PRESERVED if k not in changed_keys]
            if preserved_keys:
                details.append(preserved_detail("未提及字段", "、".join(preserved_keys) + "（保留原值）"))
            return {
                "entity": "oa/schedule",
                "method": "PUT",
                "path": "oa/schedule/update",
                "readback": "get",
                "record_id": before["id"],
                "body": base_body,
                "before_snapshot": snap,
                "expected": {k: base_body[k] for k in changed_keys},
                "preserved": {k: base_body[k] for k in preserved_keys},
                "preserved_keys": preserved_keys,
            }, details, [f"{before.get('title')}（ID={before['id']}）"], dict(changes)

        sched_type = _map_enum(inputs["type"], _OA_SCHEDULE_TYPES, field_label="日程类型")
        prio = _map_enum(inputs["priority"], _OA_PRIORITIES, field_label="优先级")
        title = str(inputs.get("title") or "").strip()
        if not title:
            raise BusinessToolRequestError("日程标题不能为空")
        start_ms = _to_epoch_ms(inputs["startTime"], field_label="开始时间")
        end_ms = _to_epoch_ms(inputs["endTime"], field_label="结束时间")
        if start_ms >= end_ms:
            raise BusinessToolRequestError("日程结束时间必须晚于开始时间")
        remind = bool(inputs["remind"])
        pids = self._resolve_users(inputs.get("participantUserIds") or inputs.get("participants"))
        body: dict[str, Any] = {
            "type": sched_type,
            "priority": prio,
            "title": title,
            "startTime": start_ms,
            "endTime": end_ms,
            "remind": remind,
            "participantUserIds": pids,
        }
        if inputs.get("description") is not None:
            body["description"] = str(inputs["description"])
        details = [
            create_detail("title", title),
            create_detail("startTime", _format_epoch_ms(start_ms)),
            create_detail("endTime", _format_epoch_ms(end_ms)),
            create_detail("remind", str(remind)),
        ]
        sched_expected: dict[str, Any] = {
            "title": title, "type": sched_type, "priority": prio,
            "startTime": start_ms, "endTime": end_ms, "remind": remind,
            "_participants": pids,
        }
        if body.get("description") is not None:
            sched_expected["description"] = body["description"]
        return {
            "entity": "oa/schedule",
            "method": "POST",
            "path": "oa/schedule/create",
            "readback": "get",
            "record_id": None,
            "body": body,
            "expected": sched_expected,
            "preserved": {},
            "preserved_keys": [],
        }, details, [title], inputs

    def _prepare_fms_digest(self, inputs: dict, *, is_update: bool) -> tuple[dict, list, list[str], dict]:
        acct = _resolve_account_set(self.client, inputs.get("accountSet"))
        if is_update:
            changes = dict(inputs.get("changes") or {})
            content = str(changes.get("content") or "").strip()
            if not content:
                raise BusinessToolRequestError("摘要 content 不能为空")
            rows = _list_rows(self.client, "fms/config/digest/list", accountSetId=acct["id"])
            row = _pick_unique(rows, inputs["target"], entity="fms/config/digest", keys=("content",))
            body = {"id": row["id"], "accountSetId": row.get("accountSetId", acct["id"]), "content": content}
            details = [
                change_detail("content", str(row.get("content") or ""), content),
                preserved_detail("未提及字段", "accountSetId（保留所属账套）"),
            ]
            return {
                "entity": "fms/config/digest",
                "method": "PUT",
                "path": "fms/config/digest/update",
                "readback": "digest_list",
                "record_id": row["id"],
                "account_set_id": body["accountSetId"],
                "body": body,
                "before_snapshot": {"id": row["id"], "accountSetId": body["accountSetId"], "content": row.get("content")},
                "expected": {"content": content},
                "preserved": {"accountSetId": body["accountSetId"]},
                "preserved_keys": ["accountSetId"],
            }, details, [f"{row.get('content')}（ID={row['id']}）"], dict(changes)
        content = str(inputs.get("content") or "").strip()
        if not content:
            raise BusinessToolRequestError("摘要 content 不能为空")
        body = {"accountSetId": acct["id"], "content": content}
        return {
            "entity": "fms/config/digest",
            "method": "POST",
            "path": "fms/config/digest/create",
            "readback": "digest_list",
            "record_id": None,
            "account_set_id": acct["id"],
            "body": body,
            "expected": {"accountSetId": acct["id"], "content": content},
            "preserved": {},
            "preserved_keys": [],
        }, [create_detail("content", content)], [content], inputs

    def _prepare_fms_subject(self, inputs: dict, *, is_update: bool) -> tuple[dict, list, list[str], dict]:
        if is_update:
            acct = _resolve_account_set(self.client, inputs.get("accountSet"))
            rows = _list_rows(self.client, "fms/config/subject/list", accountSetId=acct["id"])
            hit = _pick_unique(rows, inputs["target"], entity="fms/config/subject", keys=("name", "code"))
            before = self.client.get("fms/config/subject/get", id=hit["id"], accountSetId=acct["id"])
            if not isinstance(before, dict) or str(before.get("id")) != str(hit["id"]):
                raise BusinessToolRequestError("subject detail is unavailable")
            changes = dict(inputs.get("changes") or {})
            if not changes:
                raise BusinessToolRequestError("changes 不能为空")
            if "parentId" in changes:
                raise BusinessToolRequestError("会计科目创建后禁止修改上级科目 parentId")
            acct_id = before.get("accountSetId", acct["id"])
            base_body = {
                "id": before["id"],
                "accountSetId": acct_id,
                "code": before.get("code"),
                "name": before.get("name"),
                "parentId": before.get("parentId", 0),
                "type": before.get("type"),
                "category": before.get("category"),
                "balanceDirection": before.get("balanceDirection"),
                "auxiliaryTypeIds": list(before.get("auxiliaryTypeIds") or []),
                "currencyIds": list(before.get("currencyIds") or []),
                "quantityAccounting": bool(before.get("quantityAccounting", False)),
                "quantityUnit": before.get("quantityUnit") or "",
                "cash": bool(before.get("cash", False)),
            }
            snap = {k: list(v) if isinstance(v, list) else v for k, v in base_body.items()}
            details: list = []
            changed_keys: list[str] = []
            cat_expected_type: int | None = None
            for k, v in changes.items():
                old_v = base_body.get(k)
                if k == "balanceDirection":
                    nv: Any = _map_enum(v, _FMS_DIRECTIONS, field_label="余额方向")
                elif k == "type":
                    nv = _map_enum(v, _FMS_SUBJECT_TYPES, field_label="科目类型")
                elif k == "category":
                    cat_str = str(v).strip()
                    if cat_str in _FMS_SUBJECT_CATEGORIES:
                        cat_expected_type, nv, _ = _FMS_SUBJECT_CATEGORIES[cat_str]
                    else:
                        nv = int(v)
                else:
                    nv = v
                base_body[k] = nv
                changed_keys.append(k)
                details.append(change_detail(k, str(old_v), str(nv)))
            if (cat_expected_type is not None and cat_expected_type != base_body["type"]) or (
                base_body["type"], base_body["category"]
            ) not in _VALID_SUBJECT_CATS:
                raise BusinessToolRequestError("科目类别与科目类型不匹配")
            if not base_body["quantityAccounting"]:
                base_body["quantityUnit"] = ""
            elif not str(base_body.get("quantityUnit") or "").strip():
                raise BusinessToolRequestError("启用数量核算时数量单位不能为空")
            expected_map = {k: base_body[k] for k in changed_keys}
            if "quantityAccounting" in changed_keys and not base_body["quantityAccounting"]:
                expected_map["quantityUnit"] = ""
            preserved_keys = [k for k in _SUBJECT_PRESERVED if k not in changed_keys and k not in expected_map]
            if preserved_keys:
                details.append(preserved_detail("未提及字段", "、".join(preserved_keys) + "（保留原值）"))
            return {
                "entity": "fms/config/subject",
                "method": "PUT",
                "path": "fms/config/subject/update",
                "readback": "get",
                "account_set_id": acct_id,
                "record_id": before["id"],
                "body": base_body,
                "before_snapshot": snap,
                "expected": expected_map,
                "preserved": {k: base_body[k] for k in preserved_keys},
                "preserved_keys": preserved_keys,
            }, details, [f"{before.get('name')}（ID={before['id']}）"], dict(changes)

        acct = _resolve_account_set(self.client, inputs.get("accountSet"))
        code = str(inputs.get("code") or "").strip()
        name = str(inputs.get("name") or "").strip()
        if not code or not name:
            raise BusinessToolRequestError("科目编码和科目名称不能为空")
        subj_type = _map_enum(inputs["type"], _FMS_SUBJECT_TYPES, field_label="科目类型")
        cat_raw = str(inputs["category"]).strip()
        if cat_raw in _FMS_SUBJECT_CATEGORIES:
            cat_owner_type, cat, _ = _FMS_SUBJECT_CATEGORIES[cat_raw]
            if cat_owner_type != subj_type:
                raise BusinessToolRequestError("科目类别与科目类型不匹配")
        else:
            cat = int(inputs["category"])
            if (subj_type, cat) not in _VALID_SUBJECT_CATS:
                raise BusinessToolRequestError("科目类别与科目类型不匹配")
        direction = _map_enum(inputs["balanceDirection"], _FMS_DIRECTIONS, field_label="余额方向")
        parent_id = 0
        if inputs.get("parent"):
            p_raw = str(inputs["parent"]).strip()
            if p_raw not in ("0", "无", "顶级"):
                rows = _list_rows(self.client, "fms/config/subject/list", accountSetId=acct["id"])
                parent_id = int(_pick_unique(rows, p_raw, entity="fms/config/subject", keys=("name", "code"))["id"])
        qty_acc = bool(inputs.get("quantityAccounting", False))
        qty_unit = str(inputs.get("quantityUnit") or "").strip()
        if qty_acc and not qty_unit:
            raise BusinessToolRequestError("启用数量核算时数量单位不能为空")
        body = {
            "accountSetId": acct["id"],
            "code": code,
            "name": name,
            "parentId": parent_id,
            "type": subj_type,
            "category": cat,
            "balanceDirection": direction,
            "auxiliaryTypeIds": list(inputs.get("auxiliaryTypeIds") or []),
            "currencyIds": list(inputs.get("currencyIds") or []),
            "quantityAccounting": qty_acc,
            "quantityUnit": qty_unit or None,
            "cash": bool(inputs.get("cash", False)),
        }
        details = [
            create_detail("code", code),
            create_detail("name", name),
            create_detail("type", str(subj_type)),
            create_detail("balanceDirection", str(direction)),
        ]
        subj_expected: dict[str, Any] = {
            "accountSetId": acct["id"], "code": code, "name": name,
            "parentId": parent_id, "type": subj_type, "category": cat,
            "balanceDirection": direction, "quantityAccounting": qty_acc,
            "cash": bool(inputs.get("cash", False)),
        }
        if qty_acc:
            subj_expected["quantityUnit"] = qty_unit
        return {
            "entity": "fms/config/subject",
            "method": "POST",
            "path": "fms/config/subject/create",
            "readback": "get",
            "account_set_id": acct["id"],
            "record_id": None,
            "body": body,
            "expected": subj_expected,
            "preserved": {},
            "preserved_keys": [],
        }, details, [f"{code} {name}"], inputs

    def _prepare_fms_voucher(self, inputs: dict) -> tuple[dict, list, list[str], dict]:
        acct = _resolve_account_set(self.client, inputs.get("accountSet"))
        words = _list_rows(self.client, "fms/config/voucher-word/list", accountSetId=acct["id"])
        word = _pick_unique(words, inputs["voucherWord"], entity="fms/config/voucher-word", keys=("word", "name", "printTitle"))
        vnum = int(inputs["voucherNumber"])
        if vnum < 1:
            raise BusinessToolRequestError("voucherNumber 必须大于 0")
        vtime = _to_epoch_ms(inputs["voucherTime"], field_label="凭证日期")
        att = int(inputs.get("attachmentCount", 0))
        raw_entries = inputs.get("entries") or []
        if not isinstance(raw_entries, list) or len(raw_entries) < 2:
            raise BusinessToolRequestError("凭证至少需要两条分录")
        subjects = _list_rows(self.client, "fms/config/subject/list", accountSetId=acct["id"])
        entries_body = []
        tot_d, tot_c = Decimal("0"), Decimal("0")
        for idx, ent in enumerate(raw_entries, 1):
            dig = str(ent.get("digest") or "").strip()
            if not dig:
                raise BusinessToolRequestError(f"第{idx}行分录摘要不能为空")
            subj = _pick_unique(subjects, ent["subject"], entity="fms/config/subject", keys=("name", "code"))
            d_amt = _dec(ent.get("debitAmount", 0), field_label=f"第{idx}行借方金额")
            c_amt = _dec(ent.get("creditAmount", 0), field_label=f"第{idx}行贷方金额")
            if d_amt < 0 or c_amt < 0 or (d_amt == 0 and c_amt == 0) or (d_amt > 0 and c_amt > 0):
                raise BusinessToolRequestError(f"第{idx}行分录借贷金额须有且仅有一侧为正数")
            tot_d += d_amt
            tot_c += c_amt
            row_e: dict[str, Any] = {
                "digest": dig,
                "subjectId": subj["id"],
                "debitAmount": float(d_amt),
                "creditAmount": float(c_amt),
            }
            if ent.get("quantity") is not None:
                row_e["quantity"] = float(_dec(ent["quantity"], field_label="数量"))
            if ent.get("unitPrice") is not None:
                row_e["unitPrice"] = float(_dec(ent["unitPrice"], field_label="单价"))
            entries_body.append(row_e)
        if tot_d != tot_c or tot_d <= 0:
            raise BusinessToolRequestError(f"借贷不平衡（借方={tot_d}，贷方={tot_c}）")
        body = {
            "accountSetId": acct["id"],
            "voucherWordId": word["id"],
            "voucherNumber": vnum,
            "voucherTime": vtime,
            "attachmentCount": att,
            "entries": entries_body,
        }
        details = [
            create_detail("voucherNumber", f"{word.get('word') or word.get('name', '')}-{vnum}"),
            create_detail("voucherTime", _format_epoch_ms(vtime)),
            create_detail("entries", f"{len(entries_body)}条分录（借贷合计 {tot_d}）"),
        ]
        return {
            "entity": "fms/voucher",
            "method": "POST",
            "path": "fms/voucher/create",
            "readback": "get",
            "account_set_id": acct["id"],
            "record_id": None,
            "body": body,
            "expected": {
                "accountSetId": acct["id"], "voucherWordId": word["id"], "voucherNumber": vnum,
                "_entries_expected": [
                    {"subjectId": e["subjectId"], "digest": e["digest"], "debitAmount": e["debitAmount"], "creditAmount": e["creditAmount"]}
                    for e in entries_body
                ],
                "_total": str(tot_d),
            },
            "preserved": {},
            "preserved_keys": [],
        }, details, [f"凭证号{vnum}"], inputs

    def _prepare_erp_order(self, inputs: dict, *, is_sale: bool) -> tuple[dict, list, list[str], dict]:
        partner_ent = "erp/customer" if is_sale else "erp/supplier"
        partner_field = "customerId" if is_sale else "supplierId"
        partner_input = "customer" if is_sale else "supplier"
        partners = _list_rows(self.client, f"{partner_ent}/simple-list")
        partner = _pick_unique(partners, inputs[partner_input], entity=partner_ent, keys=("name",))
        order_ms = _to_epoch_ms(inputs["orderTime"], field_label="订单时间")
        raw_items = inputs.get("items") or []
        if not isinstance(raw_items, list) or not raw_items:
            raise BusinessToolRequestError("订单明细 items 不能为空")
        items_body = []
        for idx, it in enumerate(raw_items, 1):
            prod, unit_id = _resolve_product_and_unit(self.client, it["product"])
            cnt = _dec(it["count"], field_label=f"第{idx}行数量")
            if cnt <= 0:
                raise BusinessToolRequestError(f"第{idx}行产品数量必须大于 0")
            item_row: dict[str, Any] = {"productId": prod["id"], "productUnitId": unit_id, "count": float(cnt)}
            if it.get("productPrice") is not None:
                item_row["productPrice"] = float(_dec(it["productPrice"], field_label="单价"))
            if it.get("taxPercent") is not None:
                item_row["taxPercent"] = float(_dec(it["taxPercent"], field_label="税率"))
            if it.get("remark") is not None:
                item_row["remark"] = str(it["remark"])
            items_body.append(item_row)
        ent = "erp/sale-order" if is_sale else "erp/purchase-order"
        body: dict[str, Any] = {partner_field: partner["id"], "orderTime": order_ms, "items": items_body}
        if inputs.get("account"):
            accts = _list_rows(self.client, "erp/account/simple-list")
            body["accountId"] = int(_pick_unique(accts, inputs["account"], entity="erp/account", keys=("name", "no"))["id"])
        if is_sale and inputs.get("saleUser"):
            users = _list_rows(self.client, "system/user/simple-list")
            body["saleUserId"] = int(_pick_unique(users, inputs["saleUser"], entity="system/user", keys=("nickname", "username"))["id"])
        for opt in ("discountPercent", "depositPrice"):
            if inputs.get(opt) is not None:
                body[opt] = float(_dec(inputs[opt], field_label=opt))
        if inputs.get("remark") is not None:
            body["remark"] = str(inputs["remark"])
        details = [
            create_detail(partner_field, str(partner.get("name") or partner["id"])),
            create_detail("orderTime", _format_epoch_ms(order_ms)),
            create_detail("items", f"{len(items_body)}行明细"),
        ]
        return {
            "entity": ent,
            "method": "POST",
            "path": f"{ent}/create",
            "readback": "get",
            "record_id": None,
            "body": body,
            "expected": {
                partner_field: partner["id"], "orderTime": order_ms,
                "_items_expected": [{"productId": r["productId"], "productUnitId": r["productUnitId"], "count": r["count"]} for r in items_body],
            },
            "preserved": {},
            "preserved_keys": [],
        }, details, [f"{partner.get('name')}订单"], inputs

    def _prepare_erp_purchase_in(self, inputs: dict) -> tuple[dict, list, list[str], dict]:
        order_raw = inputs["order"]
        no_hint, id_hint = _parse_id_hint(order_raw)
        order_detail = None
        if id_hint is not None:
            try:
                rec = self.client.get("erp/purchase-order/get", id=id_hint)
                if isinstance(rec, dict) and str(rec.get("id")) == str(id_hint):
                    order_detail = rec
            except _FATAL_READ_ERRORS:
                raise
            except Exception:
                order_detail = None
        if order_detail is None:
            orders: list[dict] = []
            if no_hint:
                try:
                    orders = _list_rows(self.client, "erp/purchase-order/page", paged=True, no=no_hint)
                except _FATAL_READ_ERRORS:
                    raise
                except Exception:
                    orders = []
            if not orders:
                orders = _list_rows(self.client, "erp/purchase-order/page", paged=True)
            order_hit = _pick_unique(orders, order_raw, entity="erp/purchase-order", keys=("no",))
            order_detail = self.client.get("erp/purchase-order/get", id=order_hit["id"])
        if not isinstance(order_detail, dict) or not isinstance(order_detail.get("items"), list):
            raise BusinessToolRequestError("采购订单明细不可用")
        in_ms = _to_epoch_ms(inputs["inTime"], field_label="入库时间")
        warehouses = _list_rows(self.client, "erp/warehouse/simple-list")
        default_wh_id = None
        if inputs.get("warehouse"):
            default_wh_id = int(_pick_unique(warehouses, inputs["warehouse"], entity="erp/warehouse", keys=("name",))["id"])
        raw_items = inputs.get("items") or []
        if not isinstance(raw_items, list) or not raw_items:
            raise BusinessToolRequestError("入库清单 items 不能为空")
        items_body = []
        for idx, it in enumerate(raw_items, 1):
            p_name_hint, p_id_hint = _parse_id_hint(it["product"])
            matches = [
                oi for oi in order_detail["items"]
                if isinstance(oi, dict) and (
                    (p_id_hint is not None and str(oi.get("productId")) == str(p_id_hint))
                    or (p_name_hint and str(oi.get("productName") or "").strip() == p_name_hint)
                )
            ]
            if len(matches) != 1:
                raise BusinessToolReferenceError(
                    f"第{idx}行产品在采购订单 {order_detail.get('no')} 中不存在或存在多行歧义",
                    entity="erp/purchase-order",
                    choices=tuple(str(oi.get("productName") or oi.get("productId")) for oi in order_detail["items"])[:6],
                )
            oi = matches[0]
            wh_id = default_wh_id
            if it.get("warehouse"):
                wh_id = int(_pick_unique(warehouses, it["warehouse"], entity="erp/warehouse", keys=("name",))["id"])
            if wh_id is None:
                raise BusinessToolRequestError(f"第{idx}行入库明细缺少仓库 warehouse")
            cnt = _dec(it["count"], field_label=f"第{idx}行入库数量")
            if cnt <= 0:
                raise BusinessToolRequestError(f"第{idx}行入库数量必须大于 0")
            item_row: dict[str, Any] = {
                "orderItemId": oi["id"],
                "warehouseId": wh_id,
                "productId": oi["productId"],
                "productUnitId": oi["productUnitId"],
                "count": float(cnt),
            }
            if it.get("productPrice") is not None:
                item_row["productPrice"] = float(_dec(it["productPrice"], field_label="单价"))
            if it.get("taxPercent") is not None:
                item_row["taxPercent"] = float(_dec(it["taxPercent"], field_label="税率"))
            if it.get("remark") is not None:
                item_row["remark"] = str(it["remark"])
            items_body.append(item_row)
        body: dict[str, Any] = {
            "orderId": order_detail["id"],
            "inTime": in_ms,
            "items": items_body,
            "discountPercent": float(_dec(inputs.get("discountPercent", 0), field_label="discountPercent")),
            "otherPrice": float(_dec(inputs.get("otherPrice", 0), field_label="otherPrice")),
        }
        accts = _list_rows(self.client, "erp/account/simple-list")
        if inputs.get("account"):
            body["accountId"] = int(_pick_unique(accts, inputs["account"], entity="erp/account", keys=("name", "no"))["id"])
        else:
            def_accts = [a for a in accts if a.get("defaultStatus") is True and a.get("id") is not None]
            if len(def_accts) == 1:
                body["accountId"] = int(def_accts[0]["id"])
            else:
                choices = tuple(f"{a.get('name', '')}（ID={a['id']}）" for a in accts if a.get("id") is not None)[:6]
                raise BusinessToolReferenceError("采购入库单必须绑定结算账户 account", entity="erp/account", choices=choices)
        if inputs.get("remark") is not None:
            body["remark"] = str(inputs["remark"])
        details = [
            create_detail("orderId", str(order_detail.get("no") or order_detail["id"])),
            create_detail("inTime", _format_epoch_ms(in_ms)),
            create_detail("accountId", str(body["accountId"])),
            create_detail("items", f"{len(items_body)}行入库"),
        ]
        return {
            "entity": "erp/purchase-in",
            "method": "POST",
            "path": "erp/purchase-in/create",
            "readback": "get",
            "record_id": None,
            "body": body,
            "expected": {
                "orderId": order_detail["id"], "inTime": in_ms, "accountId": body["accountId"],
                "_items_expected": [
                    {"productId": r["productId"], "productUnitId": r["productUnitId"], "warehouseId": r["warehouseId"], "count": r["count"]}
                    for r in items_body
                ],
            },
            "preserved": {},
            "preserved_keys": [],
        }, details, [f"采购入库({order_detail.get('no')})"], inputs

    def _resolve_wms_sku(self, item_ref: Any, spec_ref: Any = None) -> tuple[int, str]:
        """Resolve one WMS item + optional SKU spec uniquely to (sku_id, display_label)."""
        def _norm(s: Any) -> str:
            return re.sub(r"\s+", "", str(s or "")).casefold()

        spec_clean = str(spec_ref or "").strip()
        name_hint, id_hint = _parse_id_hint(item_ref)
        if id_hint is not None and not spec_clean:
            sku_rows = _list_rows(self.client, "wms/item-sku/page", paged=True)
            hit = next((r for r in sku_rows if str(r.get("id")) == str(id_hint)), None)
            if hit is not None:
                lbl = f"{hit.get('itemName') or ''} / {hit.get('name') or ''}".strip(" /") or str(hit["id"])
                return int(hit["id"]), lbl

        item_rows = _list_rows(self.client, "wms/item/page", paged=True, name=name_hint) if name_hint else []
        if not item_rows:
            item_rows = _list_rows(self.client, "wms/item/page", paged=True)
        matched_item = None
        try:
            matched_item = _pick_unique(item_rows, item_ref, entity="wms/item", keys=("name", "code"))
        except BusinessToolReferenceError:
            # Try matching SKU directly (e.g. combined "itemName / spec" or sku code/name).
            sku_rows = _list_rows(self.client, "wms/item-sku/page", paged=True)
            q_norm = _norm(item_ref)
            combo_hits = [
                r for r in sku_rows
                if q_norm in {
                    _norm(r.get("name")),
                    _norm(r.get("code")),
                    _norm(f"{r.get('itemName', '')}{r.get('name', '')}"),
                    _norm(f"{r.get('itemName', '')}/{r.get('name', '')}"),
                }
            ]
            if len(combo_hits) == 1:
                h = combo_hits[0]
                return int(h["id"]), f"{h.get('itemName') or ''} / {h.get('name') or ''}".strip(" /")
            raise

        item_id = int(matched_item["id"])
        item_name = str(matched_item.get("name") or item_id)
        item_detail = self.client.get("wms/item/get", id=item_id)
        skus = (
            [s for s in (item_detail.get("skus") or []) if isinstance(s, dict) and s.get("id") is not None]
            if isinstance(item_detail, dict) else []
        )
        if not skus:
            all_skus = _list_rows(self.client, "wms/item-sku/page", paged=True, itemId=item_id)
            skus = [s for s in all_skus if isinstance(s, dict) and str(s.get("itemId")) == str(item_id)]
        if not skus:
            raise BusinessToolReferenceError(
                f"WMS 货品「{item_name}」下没有可用规格 SKU", entity="wms/item-sku", choices=(),
            )
        if spec_clean:
            sn = _norm(spec_clean)
            exact = [s for s in skus if _norm(s.get("name")) == sn or _norm(s.get("code")) == sn]
            if not exact:
                exact = [s for s in skus if sn in _norm(s.get("name")) or _norm(s.get("name")) in sn]
            if len(exact) == 1:
                chosen = exact[0]
                return int(chosen["id"]), f"{item_name}（{chosen.get('name') or chosen['id']}）"
            choices = tuple(f"{item_name} / {s.get('name') or s.get('code') or s['id']}（ID={s['id']}）" for s in skus)[:6]
            raise BusinessToolReferenceError(
                f"货品「{item_name}」下按规格「{spec_clean}」找不到唯一 SKU",
                entity="wms/item-sku", choices=choices,
            )
        if len(skus) == 1:
            chosen = skus[0]
            return int(chosen["id"]), f"{item_name}（{chosen.get('name') or chosen['id']}）"
        choices = tuple(f"{item_name} / {s.get('name') or s.get('code') or s['id']}（ID={s['id']}）" for s in skus)[:6]
        raise BusinessToolReferenceError(
            f"货品「{item_name}」有多个规格 SKU，请指定 spec", entity="wms/item-sku", choices=choices,
        )

    def _prepare_wms_order(self, inputs: dict, *, is_shipment: bool):
        entity = "wms/shipment-order" if is_shipment else "wms/receipt-order"
        kind_label = "WMS 出库单" if is_shipment else "WMS 入库单"
        type_map = _WMS_SHIPMENT_TYPES if is_shipment else _WMS_RECEIPT_TYPES
        type_labels = _WMS_SHIPMENT_TYPE_LABELS if is_shipment else _WMS_RECEIPT_TYPE_LABELS
        raw_type = str(inputs.get("type") or "").strip()
        if raw_type not in type_map:
            allowed = "、".join(type_labels.values())
            raise BusinessToolRequestError(f"{kind_label}类型 type 无效（可选：{allowed}）")
        order_type = type_map[raw_type]

        wh_rows = _list_rows(self.client, "wms/warehouse/simple-list")
        if not wh_rows:
            wh_rows = _list_rows(self.client, "wms/warehouse/page", paged=True)
        wh = _pick_unique(wh_rows, inputs["warehouse"], entity="wms/warehouse", keys=("name", "code"))
        wh_id = int(wh["id"])
        wh_name = str(wh.get("name") or wh_id)

        merchant_id = None
        merchant_name = ""
        if inputs.get("merchant") not in (None, ""):
            m_name_hint, _ = _parse_id_hint(inputs["merchant"])
            m_rows = _list_rows(self.client, "wms/merchant/page", paged=True, name=m_name_hint) if m_name_hint else []
            if not m_rows:
                m_rows = _list_rows(self.client, "wms/merchant/page", paged=True)
            merchant = _pick_unique(m_rows, inputs["merchant"], entity="wms/merchant", keys=("name", "code"))
            m_type = merchant.get("type")
            if is_shipment and m_type not in (None, 1, 3):
                raise BusinessToolRequestError(f"往来企业「{merchant.get('name')}」不是客户类型，不能用于出库单")
            if not is_shipment and m_type not in (None, 2, 3):
                raise BusinessToolRequestError(f"往来企业「{merchant.get('name')}」不是供应商类型，不能用于入库单")
            merchant_id = int(merchant["id"])
            merchant_name = str(merchant.get("name") or merchant_id)

        if inputs.get("orderTime") not in (None, ""):
            order_ms = _to_epoch_ms(inputs["orderTime"], field_label="单据日期")
        else:
            now_dt = datetime.now(_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
            order_ms = int(now_dt.timestamp() * 1000)

        order_no = str(inputs.get("no") or "").strip()
        if not order_no:
            now_dt = datetime.now(_TZ)
            prefix = "CK" if is_shipment else "RK"
            order_no = f"{prefix}{now_dt:%m%d}{secrets.randbelow(10000):04d}"

        raw_details = inputs.get("details") or []
        if not isinstance(raw_details, list) or not raw_details:
            raise BusinessToolRequestError(f"{kind_label}至少需要一条明细 details")

        inv_by_sku: dict[int, Decimal] | None = None
        if is_shipment:
            try:
                inv_rows = _list_rows(self.client, "wms/inventory/list", warehouseId=wh_id)
                inv_by_sku = {}
                for r in inv_rows:
                    if isinstance(r, dict) and r.get("skuId") is not None:
                        sid = int(r["skuId"])
                        inv_by_sku[sid] = inv_by_sku.get(sid, Decimal("0")) + _dec(r.get("quantity", 0), field_label="库存")
            except _FATAL_READ_ERRORS:
                raise
            except Exception:
                inv_by_sku = None

        details_body: list[dict[str, Any]] = []
        detail_previews: list[str] = []
        for idx, it in enumerate(raw_details, 1):
            sku_ref = it.get("sku") if it.get("sku") not in (None, "") else it.get("item")
            if sku_ref in (None, ""):
                raise BusinessToolRequestError(f"第{idx}行明细缺少货品 item/sku")
            sku_id, sku_disp = self._resolve_wms_sku(sku_ref, it.get("spec"))
            qty = _dec(it["quantity"], field_label=f"第{idx}行数量")
            if qty <= 0:
                raise BusinessToolRequestError(f"第{idx}行数量必须大于 0")
            if is_shipment and inv_by_sku is not None:
                avail = inv_by_sku.get(sku_id, Decimal("0"))
                if avail < qty:
                    raise BusinessMutationRefusedError(
                        f"仓库「{wh_name}」中「{sku_disp}」当前库存为 {avail}，不足出库数量 {qty}。",
                        reason="insufficient_inventory",
                    )
            row: dict[str, Any] = {"skuId": sku_id, "quantity": float(qty)}
            if it.get("price") is not None:
                price_dec = _dec(it["price"], field_label=f"第{idx}行单价")
                if price_dec < 0:
                    raise BusinessToolRequestError(f"第{idx}行单价不能为负")
                row["price"] = float(price_dec)
                row["totalPrice"] = float((qty * price_dec).quantize(Decimal("0.01")))
                detail_previews.append(f"{sku_disp} × {qty} @ {price_dec}元")
            else:
                detail_previews.append(f"{sku_disp} × {qty}")
            details_body.append(row)

        body: dict[str, Any] = {
            "no": order_no,
            "type": order_type,
            "orderTime": order_ms,
            "warehouseId": wh_id,
            "details": details_body,
        }
        if merchant_id is not None:
            body["merchantId"] = merchant_id
        if inputs.get("bizOrderNo") not in (None, ""):
            body["bizOrderNo"] = str(inputs["bizOrderNo"]).strip()
        if inputs.get("remark") not in (None, ""):
            body["remark"] = str(inputs["remark"])

        diff_details = [
            create_detail("单号", order_no),
            create_detail("单据类型", type_labels[order_type]),
            create_detail("仓库", wh_name),
            create_detail("单据日期", _format_epoch_ms(order_ms)),
        ]
        if merchant_name:
            diff_details.append(create_detail("往来企业", merchant_name))
        if body.get("remark"):
            diff_details.append(create_detail("备注", str(body["remark"])))
        diff_details.append(create_detail("明细", "；".join(detail_previews)))

        expected: dict[str, Any] = {
            "no": order_no,
            "type": order_type,
            "warehouseId": wh_id,
            "_details_expected": [{"skuId": r["skuId"], "quantity": r["quantity"]} for r in details_body],
        }
        if merchant_id is not None:
            expected["merchantId"] = merchant_id
        return {
            "entity": entity,
            "method": "POST",
            "path": f"{entity}/create",
            "readback": "get",
            "record_id": None,
            "body": body,
            "expected": expected,
            "preserved": {},
            "preserved_keys": [],
        }, diff_details, [f"{type_labels[order_type]}({order_no})"], inputs

    def _prepare_mes_work_order(self, inputs: dict):
        name = str(inputs.get("name") or "").strip()
        if not name:
            raise BusinessToolRequestError("工单名称 name 不能为空")
        raw_type = str(inputs.get("type") or "").strip()
        if raw_type not in _MES_WORK_ORDER_TYPES:
            raise BusinessToolRequestError("工单类型 type 无效（可选：自行生产、代工、采购）")
        wo_type = _MES_WORK_ORDER_TYPES[raw_type]
        raw_src = str(inputs.get("orderSourceType") or "").strip()
        if raw_src not in _MES_WORK_ORDER_SOURCE_TYPES:
            raise BusinessToolRequestError("来源类型 orderSourceType 无效（可选：客户订单、库存备货）")
        src_type = _MES_WORK_ORDER_SOURCE_TYPES[raw_src]

        prod_hint, _ = _parse_id_hint(inputs["product"])
        prod_rows = _list_rows(self.client, "mes/md/item/page", paged=True, name=prod_hint) if prod_hint else []
        if not prod_rows:
            prod_rows = _list_rows(self.client, "mes/md/item/page", paged=True)
        product = _pick_unique(prod_rows, inputs["product"], entity="mes/md/item", keys=("name", "code"))
        product_id = int(product["id"])
        product_name = str(product.get("name") or product_id)

        qty = _dec(inputs["quantity"], field_label="生产数量")
        if qty <= 0:
            raise BusinessToolRequestError("生产数量 quantity 必须大于 0")
        req_ms = _to_epoch_ms(inputs["requestDate"], field_label="需求日期")

        explicit_code = str(inputs.get("code") or "").strip()
        auto_code_rule = "" if explicit_code else "PRO_WORK_ORDER_CODE"

        body: dict[str, Any] = {
            "name": name,
            "type": wo_type,
            "orderSourceType": src_type,
            "productId": product_id,
            "quantity": float(qty),
            "requestDate": req_ms,
        }
        if explicit_code:
            body["code"] = explicit_code
        if inputs.get("orderSourceCode") not in (None, ""):
            body["orderSourceCode"] = str(inputs["orderSourceCode"]).strip()
        if inputs.get("client") not in (None, ""):
            c_hint, _ = _parse_id_hint(inputs["client"])
            c_rows = _list_rows(self.client, "mes/md/client/page", paged=True, name=c_hint) if c_hint else []
            if not c_rows:
                c_rows = _list_rows(self.client, "mes/md/client/page", paged=True)
            client_rec = _pick_unique(c_rows, inputs["client"], entity="mes/md/client", keys=("name", "code"))
            body["clientId"] = int(client_rec["id"])
        if inputs.get("vendor") not in (None, ""):
            v_hint, _ = _parse_id_hint(inputs["vendor"])
            v_rows = _list_rows(self.client, "mes/md/vendor/page", paged=True, name=v_hint) if v_hint else []
            if not v_rows:
                v_rows = _list_rows(self.client, "mes/md/vendor/page", paged=True)
            vendor_rec = _pick_unique(v_rows, inputs["vendor"], entity="mes/md/vendor", keys=("name", "code"))
            body["vendorId"] = int(vendor_rec["id"])
        if inputs.get("batchCode") not in (None, ""):
            body["batchCode"] = str(inputs["batchCode"]).strip()
        if inputs.get("remark") not in (None, ""):
            body["remark"] = str(inputs["remark"])

        diff_details = [
            create_detail("工单编码", explicit_code or "自动生成（编码规则 PRO_WORK_ORDER_CODE）"),
            create_detail("工单名称", name),
            create_detail("工单类型", _MES_WORK_ORDER_TYPE_LABELS[wo_type]),
            create_detail("来源类型", _MES_WORK_ORDER_SOURCE_LABELS[src_type]),
            create_detail("产品", product_name),
            create_detail("生产数量", str(qty)),
            create_detail("需求日期", _format_epoch_ms(req_ms)),
        ]
        if body.get("remark"):
            diff_details.append(create_detail("备注", str(body["remark"])))

        expected: dict[str, Any] = {
            "name": name,
            "type": wo_type,
            "orderSourceType": src_type,
            "productId": product_id,
            "quantity": float(qty),
        }
        if explicit_code:
            expected["code"] = explicit_code
        else:
            expected["_auto_code"] = True
        return {
            "entity": "mes/pro/work-order",
            "method": "POST",
            "path": "mes/pro/work-order/create",
            "readback": "get",
            "record_id": None,
            "auto_code_rule": auto_code_rule,
            "body": body,
            "expected": expected,
            "preserved": {},
            "preserved_keys": [],
        }, diff_details, [name], inputs

    def prepare(self, inputs, *, context=None) -> BusinessMutationSpec:
        actor = self.base._actor(context)
        builders = {
            "member_user_update": lambda: self._prepare_member_update(inputs),
            "system_user_update": lambda: self._prepare_system_user_update(inputs),
            "product_spu_update": lambda: self._prepare_product_spu_update(inputs),
            "promotion_coupon_send": lambda: self._prepare_coupon_send(inputs),
            "product_comment_reply": lambda: self._prepare_comment_reply(inputs),
            "oa_supply_apply_create": lambda: self._prepare_oa_supply_apply(inputs),
            "oa_schedule_create": lambda: self._prepare_oa_schedule(inputs, is_update=False),
            "oa_schedule_update": lambda: self._prepare_oa_schedule(inputs, is_update=True),
            "fms_digest_create": lambda: self._prepare_fms_digest(inputs, is_update=False),
            "fms_digest_update": lambda: self._prepare_fms_digest(inputs, is_update=True),
            "fms_subject_create": lambda: self._prepare_fms_subject(inputs, is_update=False),
            "fms_subject_update": lambda: self._prepare_fms_subject(inputs, is_update=True),
            "fms_voucher_create": lambda: self._prepare_fms_voucher(inputs),
            "erp_purchase_order_create": lambda: self._prepare_erp_order(inputs, is_sale=False),
            "erp_sale_order_create": lambda: self._prepare_erp_order(inputs, is_sale=True),
            "erp_purchase_in_create": lambda: self._prepare_erp_purchase_in(inputs),
            "wms_receipt_order_create": lambda: self._prepare_wms_order(inputs, is_shipment=False),
            "wms_shipment_order_create": lambda: self._prepare_wms_order(inputs, is_shipment=True),
            "mes_work_order_create": lambda: self._prepare_mes_work_order(inputs),
        }
        private, details, targets, vals = builders[self.operation]()
        private["actor"] = str(actor["id"])
        private["operation"] = self.operation
        declared = DomainEffects(self.operation).project_inputs(inputs)
        change = RequestedEffect(declared.entity, declared.action, declared.target_entity, declared.target, canonical(_effect_values(vals)))
        key = hashlib.sha256(canonical(private).encode()).hexdigest()
        reconcile_meta = {"entity": private["entity"], "operation": self.operation, "body_digest": key}
        if private.get("record_id") is not None:
            reconcile_meta["id"] = private["record_id"]
        diff = ProposalDiff.from_details(targets, details)
        preserves_unmentioned = self.operation.endswith("_update")
        is_update_op = preserves_unmentioned or self.operation == "product_comment_reply"
        snap_before = private.get("before_snapshot") or {}
        before_map = (
            {k: snap_before.get(k) for k in vals if k in snap_before}
            if is_update_op and snap_before else {}
        )
        duties = ("record", "unrelated_field_preservation") if preserves_unmentioned else ("record",)
        return BusinessMutationSpec(
            private,
            _OP_DESCRIPTIONS[self.operation],
            diff.targets,
            details=diff.details(),
            reconcile_key=key,
            reconciliation=reconcile_meta,
            effect_projection=EffectProjection(
                change, canonical([]), canonical(private.get("preserved") or {}), canonical({}), duties,
                preserves_unmentioned=preserves_unmentioned,
                before_json=canonical(before_map),
            ),
        )

    def dispatch(self, args, *, context=None):
        def verify_actor():
            actor = self.base._actor(context)
            if str(actor["id"]) != args["actor"] or args["operation"] != self.operation:
                raise BusinessToolPermissionError("prepared mutation has a different actor or operation")
            return actor

        def _get_record(rid: Any) -> dict | None:
            params: dict[str, Any] = {"id": rid}
            if args.get("account_set_id") is not None:
                params["accountSetId"] = args["account_set_id"]
            tail = "/get-detail" if args.get("readback") == "get_detail" else "/get"
            rec = self.client.get(args["entity"] + tail, **params)
            return rec if isinstance(rec, dict) else None

        def pre_dispatch_reread(_actor):
            if args.get("readback") == "coupon_send":
                tpl_id = args["body"]["templateId"]
                target_uids = list(args["body"]["userIds"])
                cur_rows = _list_rows(self.client, "promotion/coupon/page", paged=True, templateId=tpl_id)
                cur_rows = [c for c in cur_rows if c.get("templateId") in (None, tpl_id)]
                before_counts = {
                    str(uid): sum(1 for c in cur_rows if str(c.get("userId")) == str(uid))
                    for uid in target_uids
                }
                before_ids = sorted(
                    int(c["id"]) for c in cur_rows
                    if type(c.get("id")) is int and str(c.get("userId")) in before_counts
                )
                return {
                    "record_id": None,
                    "preserved": {},
                    "before_counts": before_counts,
                    "before_ids": before_ids,
                }
            if args.get("method") == "PUT":
                rid = args["record_id"]
                if args["readback"] == "digest_list":
                    rows = _list_rows(self.client, "fms/config/digest/list", accountSetId=args["account_set_id"])
                    cur = next((r for r in rows if str(r.get("id")) == str(rid)), None)
                else:
                    cur = _get_record(rid)
                if not isinstance(cur, dict) or str(cur.get("id")) != str(rid):
                    raise BusinessMutationRefusedError("target disappeared after approval", reason="precondition_changed")
                for k, exp_v in (args.get("before_snapshot") or {}).items():
                    if k == "participantUserIds" and cur.get(k) is None and isinstance(cur.get("participants"), list):
                        cur_val = [p["userId"] for p in cur["participants"] if isinstance(p, dict) and p.get("userId") is not None]
                    else:
                        cur_val = cur.get(k)
                    if not _fields_equal(k, exp_v, cur_val):
                        raise BusinessMutationRefusedError(f"target field {k} changed after approval", reason="precondition_changed")
            return {"record_id": args.get("record_id"), "preserved": args.get("preserved") or {}}

        def dispatch_once(_actor, reread_state):
            body = dict(args["body"]) if isinstance(args.get("body"), dict) else args.get("body")
            rule_code = str(args.get("auto_code_rule") or "").strip()
            if rule_code and isinstance(body, dict) and not body.get("code"):
                gen = self.client.write_once(
                    "POST",
                    "mes/md/auto-code-record/generate",
                    body={"ruleCode": rule_code},
                    params={},
                    operation=self.operation,
                )
                code_val = str(gen.get("data") if isinstance(gen, dict) else (gen or "")).strip()
                if not code_val:
                    raise BusinessMutationIndeterminate(
                        f"auto-code generation for rule {rule_code} returned empty code",
                        phase="dispatch",
                        reconciliation={"entity": args["entity"], "ruleCode": rule_code},
                    )
                body["code"] = code_val
                if isinstance(reread_state, dict):
                    reread_state["generated_code"] = code_val
            return self.client.write_once(
                args["method"], args["path"], body=body, params={}, operation=self.operation,
            )

        def verify_readback(_actor, reread_state, dispatch_result, _uncertain):
            if args.get("readback") == "coupon_send":
                tpl_id = args["body"]["templateId"]
                target_uids = list(args["body"]["userIds"])
                before_snap = args.get("before_snapshot") or {}
                before_counts = reread_state["before_counts"] if "before_counts" in reread_state else (before_snap.get("before_counts") or {})
                before_ids = set(reread_state["before_ids"] if "before_ids" in reread_state else (before_snap.get("before_ids") or ()))
                after_rows = _list_rows(self.client, "promotion/coupon/page", paged=True, templateId=tpl_id)
                after_rows = [c for c in after_rows if c.get("templateId") in (None, tpl_id)]
                missing_uids: list[int] = []
                new_ids: list[int] = []
                for uid in target_uids:
                    user_rows = [c for c in after_rows if str(c.get("userId")) == str(uid)]
                    if len(user_rows) <= int(before_counts.get(str(uid), 0)):
                        missing_uids.append(uid)
                    for c in user_rows:
                        cid = c.get("id")
                        if type(cid) is int and cid not in before_ids:
                            new_ids.append(cid)
                if missing_uids:
                    raise BusinessMutationIndeterminate(
                        f"coupon send readback count did not increase for users {missing_uids}",
                        phase="postcondition",
                        reconciliation={"entity": args["entity"], "templateId": tpl_id, "missing_user_ids": missing_uids},
                    )
                new_ids.sort()
                primary_id = str(new_ids[-1]) if new_ids else f"template:{tpl_id}"
                effects = [{"effect": "record", "verified": True, "id": primary_id, "coupon_ids": new_ids}]
                return BusinessToolResult(
                    {
                        "verified": True,
                        "record_id": primary_id,
                        "coupon_ids": new_ids,
                        "entity": args["entity"],
                        "reference": f"优惠券发放（templateId={tpl_id}，新增 {len(new_ids) or len(target_uids)} 张）",
                        "effects": effects,
                    },
                    {"verified": True, "operation": self.operation, "effects": effects},
                )
            record_id = reread_state["record_id"] if reread_state["record_id"] is not None else dispatch_result
            if args["readback"] == "digest_list":
                rows = _list_rows(self.client, "fms/config/digest/list", accountSetId=args["account_set_id"])
                actual = next((r for r in rows if str(r.get("id")) == str(record_id)), None)
            else:
                actual = _get_record(record_id)
            if not isinstance(actual, dict) or str(actual.get("id")) != str(record_id):
                raise BusinessMutationIndeterminate("native readback record missing", phase="postcondition", reconciliation={"id": record_id})
            for k, v in (args.get("expected") or {}).items():
                if k == "_items_len":
                    if not isinstance(actual.get("items"), list) or len(actual["items"]) != v:
                        raise BusinessMutationIndeterminate("items count mismatch", phase="postcondition", reconciliation={"id": record_id})
                elif k == "_items_expected":
                    act_items = actual.get("items")
                    if not isinstance(act_items, list) or len(act_items) != len(v):
                        raise BusinessMutationIndeterminate("items count mismatch", phase="postcondition", reconciliation={"id": record_id})
                    for exp_it, act_it in zip(v, act_items):
                        if not isinstance(act_it, dict):
                            raise BusinessMutationIndeterminate("invalid readback item", phase="postcondition", reconciliation={"id": record_id})
                        for ik, iv in exp_it.items():
                            ok = _dec_matches(iv, act_it.get(ik)) if ik == "count" else (act_it.get(ik) == iv)
                            if not ok:
                                raise BusinessMutationIndeterminate(f"readback item mismatch on {ik}", phase="postcondition", reconciliation={"id": record_id})
                elif k == "_entries_expected":
                    act_ents = actual.get("entries")
                    if not isinstance(act_ents, list) or len(act_ents) != len(v):
                        raise BusinessMutationIndeterminate("entries count mismatch", phase="postcondition", reconciliation={"id": record_id})
                    for exp_e, act_e in zip(v, act_ents):
                        if not isinstance(act_e, dict):
                            raise BusinessMutationIndeterminate("invalid readback entry", phase="postcondition", reconciliation={"id": record_id})
                        for ek, ev in exp_e.items():
                            ok = _dec_matches(ev, act_e.get(ek)) if ek in ("debitAmount", "creditAmount") else (act_e.get(ek) == ev)
                            if not ok:
                                raise BusinessMutationIndeterminate(f"readback entry mismatch on {ek}", phase="postcondition", reconciliation={"id": record_id})
                elif k == "_participants":
                    act_p = actual.get("participantUserIds")
                    if act_p is None and isinstance(actual.get("participants"), list):
                        act_p = [p["userId"] for p in actual["participants"] if isinstance(p, dict) and p.get("userId") is not None]
                    if sorted(v) != sorted(act_p or []):
                        raise BusinessMutationIndeterminate("participants mismatch", phase="postcondition", reconciliation={"id": record_id})
                elif k == "_details_expected":
                    act_details = actual.get("details")
                    if not isinstance(act_details, list) or len(act_details) != len(v):
                        raise BusinessMutationIndeterminate("details count mismatch", phase="postcondition", reconciliation={"id": record_id})
                    for exp_d, act_d in zip(v, act_details):
                        if not isinstance(act_d, dict):
                            raise BusinessMutationIndeterminate("invalid readback detail", phase="postcondition", reconciliation={"id": record_id})
                        for dk, dv in exp_d.items():
                            ok = _dec_matches(dv, act_d.get(dk)) if dk in ("quantity", "price", "totalPrice") else (act_d.get(dk) == dv)
                            if not ok:
                                raise BusinessMutationIndeterminate(f"readback detail mismatch on {dk}", phase="postcondition", reconciliation={"id": record_id})
                elif k == "_auto_code":
                    gen_code = reread_state.get("generated_code") if isinstance(reread_state, dict) else None
                    if not gen_code or str(actual.get("code") or "").strip() != str(gen_code).strip():
                        raise BusinessMutationIndeterminate("readback auto-generated code mismatch", phase="postcondition", reconciliation={"id": record_id})
                elif k == "_total":
                    if not _dec_matches(v, actual.get("total")) and not _dec_matches(v, actual.get("debitAmount")):
                        raise BusinessMutationIndeterminate("voucher total mismatch", phase="postcondition", reconciliation={"id": record_id})
                else:
                    if not _fields_equal(k, v, actual.get(k)):
                        raise BusinessMutationIndeterminate(f"readback mismatch on {k}", phase="postcondition", reconciliation={"id": record_id})
            for pk, pv in (reread_state.get("preserved") or {}).items():
                if pk == "participantUserIds" and actual.get(pk) is None and isinstance(actual.get("participants"), list):
                    act_pv = [p["userId"] for p in actual["participants"] if isinstance(p, dict) and p.get("userId") is not None]
                else:
                    act_pv = actual.get(pk)
                if not _fields_equal(pk, pv, act_pv):
                    raise BusinessMutationIndeterminate(
                        f"update mutated preserved field {pk}", phase="postcondition",
                        reconciliation={"id": record_id, "entity": args["entity"], "unverified_effect": "unrelated_field_preservation"},
                    )
            effects = [{"effect": "record", "verified": True, "id": record_id}]
            if reread_state.get("preserved"):
                effects.append({"effect": "unrelated_field_preservation", "verified": True})
            disp = actual.get("name") or actual.get("title") or actual.get("nickname") or actual.get("no") or actual.get("content") or str(record_id)
            return BusinessToolResult(
                {"verified": True, "record_id": str(record_id), "entity": args["entity"], "reference": f"{disp}（ID={record_id}）", "effects": effects},
                {"verified": True, "operation": self.operation, "effects": effects},
            )

        return execute_verified_handler_write(
            verify_actor=verify_actor,
            pre_dispatch_reread=pre_dispatch_reread,
            dispatch_once=dispatch_once,
            verify_readback=verify_readback,
            invalidate_reads=lambda: self.goal_data.invalidate_reads(frozenset({args["entity"]})),
            allow_readback_recovery=(args.get("method") == "PUT"),
            use_verification_interval=True,
            readback_failure_message="native write acknowledged; same-actor readback failed",
            readback_reconciliation=lambda rs, dr: {"id": rs["record_id"] if rs["record_id"] is not None else dr, "entity": args["entity"]},
        )


_OP_ENTITIES = {
    "member_user_update": "member/user",
    "system_user_update": "system/user",
    "product_spu_update": "product/spu",
    "promotion_coupon_send": "promotion/coupon",
    "product_comment_reply": "product/comment",
    "oa_supply_apply_create": "oa/supply-apply",
    "oa_schedule_create": "oa/schedule",
    "oa_schedule_update": "oa/schedule",
    "fms_digest_create": "fms/config/digest",
    "fms_digest_update": "fms/config/digest",
    "fms_subject_create": "fms/config/subject",
    "fms_subject_update": "fms/config/subject",
    "fms_voucher_create": "fms/voucher",
    "erp_purchase_order_create": "erp/purchase-order",
    "erp_sale_order_create": "erp/sale-order",
    "erp_purchase_in_create": "erp/purchase-in",
    "wms_receipt_order_create": "wms/receipt-order",
    "wms_shipment_order_create": "wms/shipment-order",
    "mes_work_order_create": "mes/pro/work-order",
}
DOMAIN_OP_NAMES = tuple(_OP_ENTITIES)
_OP_DESCRIPTIONS = {
    "member_user_update": "全量合并更新商城会员档案（保留未提及标签/分组/等级/状态等字段）",
    "system_user_update": "去密码全量合并更新系统用户档案（保留既有 postIds/部门/邮箱/手机等未提及字段，不改密码）",
    "product_spu_update": "全量合并更新商城商品 SPU 顶层标量字段（完整保留既有 skus/sliderPicUrls/deliveryTypes）",
    "promotion_coupon_send": "按优惠券模板向指定商城会员发放优惠券（发后回读核验领券记录）",
    "product_comment_reply": "回复商城商品评价",
    "oa_supply_apply_create": "提交 OA 办公用品领用/借用申请（含申请明细）",
    "oa_schedule_create": "新建 OA 日程安排（仅限个人/共享日程 oa/schedule；勿用于会议室预定 oa/meeting-room-booking 或 OA 任务 oa/task）",
    "oa_schedule_update": "全量合并更新 OA 日程安排（保留未提及字段与参与人）",
    "fms_digest_create": "新增 FMS 财务常用摘要",
    "fms_digest_update": "更新 FMS 财务常用摘要（保留所属账套）",
    "fms_subject_create": "新增 FMS 会计科目（校验类型与类别合法性）",
    "fms_subject_update": "全量合并更新 FMS 会计科目（保留未提及核算设置）",
    "fms_voucher_create": "录入 FMS 记账凭证（校验至少两条分录且借贷平衡）",
    "erp_purchase_order_create": "新建 ERP 采购订单（含多行产品明细）",
    "erp_sale_order_create": "新建 ERP 销售订单（含多行产品明细）",
    "erp_purchase_in_create": "按采购订单新建 ERP 采购入库单（绑定订单行与仓库）",
    "wms_receipt_order_create": "新建 WMS 入库单（支持采购入库/生产入库/退货入库/归还入库，绑定 WMS 仓库、往来企业与货品规格 SKU 明细）",
    "wms_shipment_order_create": "新建 WMS 出库单（支持销售出库/退货出库/生产出库，校验仓库库存并绑定往来企业与货品规格 SKU 明细）",
    "mes_work_order_create": "新建 MES 生产工单（工单编码 code 省略时按编码规则自动生成，并由后端自动生成工单 BOM 与条码）",
}


def domain_op_tools(client, goal_data, handler_factory, *, dictionary_rows=None) -> tuple[ToolDefinition, ...]:
    """Return ToolDefinitions for the 13 domain-specific special/non-flat write operations."""
    num = {"type": "number"}
    str_or_int = {"anyOf": [{"type": "string"}, {"type": "integer"}]}
    erp_item = object_schema({
        "product": text(300, description="ERP 产品确切名称、条码或完整候选引用。"),
        "count": {"type": "number", "minimum": 0, "description": "数量，须大于 0。"},
        "productPrice": {"type": "number", "minimum": 0},
        "taxPercent": {"type": "number", "minimum": 0},
        "remark": text(500),
    }, ("product", "count"))
    in_item = object_schema({
        "product": text(300, description="对应采购订单中的产品名称或产品ID引用。"),
        "warehouse": text(200, description="入库仓库确切名称或ID；省略时使用顶层 warehouse。"),
        "count": {"type": "number", "minimum": 0},
        "productPrice": {"type": "number", "minimum": 0},
        "taxPercent": {"type": "number", "minimum": 0},
        "remark": text(500),
    }, ("product", "count"))
    specs: list[tuple[str, dict, tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = [
        ("member_user_update", object_schema({
            "target": text(300, description="会员用户确切昵称、手机号或 ID 引用。"),
            "changes": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "nickname": text(100), "mobile": text(30), "email": text(100),
                    "name": text(100), "sex": str_or_int,
                    "birthday": text(30), "mark": text(1000),
                    "status": str_or_int,
                    "tagIds": {"type": "array", "items": str_or_int},
                    "levelId": str_or_int,
                    "groupId": str_or_int,
                    "areaId": {"type": "integer"},
                },
            },
        }, ("target", "changes")), ("target",), ("changes.mark", "changes.nickname", "changes.email"), ("member/user", "member/tag", "member/level", "member/group")),
        ("system_user_update", object_schema({
            "target": text(300, description="系统用户确切账号(username)、昵称、手机号或 ID 引用。"),
            "changes": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "username": text(64), "nickname": text(64), "remark": text(500),
                    "deptId": str_or_int,
                    "postIds": {"type": "array", "items": str_or_int},
                    "email": text(100), "mobile": text(30),
                    "sex": str_or_int, "avatar": text(500),
                },
            },
        }, ("target", "changes")), ("target",), ("changes.nickname", "changes.remark", "changes.email", "changes.mobile"), ("system/user", "system/dept", "system/post")),
        ("product_spu_update", object_schema({
            "target": text(300, description="商品 SPU 确切名称或 ID 引用。"),
            "changes": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "name": text(255), "keyword": text(255),
                    "introduction": text(500), "description": text(5000),
                    "categoryId": str_or_int, "brandId": str_or_int,
                    "picUrl": text(500), "sort": {"type": "integer"},
                    "deliveryTemplateId": str_or_int,
                    "giveIntegral": {"type": "integer", "minimum": 0},
                    "subCommissionType": {"anyOf": [{"type": "boolean"}, {"type": "string"}]},
                    "virtualSalesCount": {"type": "integer", "minimum": 0},
                },
            },
        }, ("target", "changes")), ("target",), ("changes.name", "changes.keyword", "changes.introduction", "changes.description"), ("product/spu", "product/category", "product/brand", "trade/delivery/express-template")),
        ("promotion_coupon_send", object_schema({
            "template": text(300, description="优惠券模板确切名称或 ID 引用。"),
            "users": {"type": "array", "minItems": 1, "items": text(300, description="商城会员确切昵称、手机号或 ID 引用。")},
        }, ("template", "users")), ("template", "users"), (), ("promotion/coupon", "promotion/coupon-template", "member/user")),
        ("product_comment_reply", object_schema({
            "target": text(300, description="商品评价 ID 引用或确切评价内容/昵称。"),
            "replyContent": text(2000, description="商家回复正文。"),
        }, ("target", "replyContent")), ("target",), ("replyContent",), ("product/comment",)),
        ("oa_supply_apply_create", object_schema({
            "applyTime": text(30, description="领用日期 YYYY-MM-DD HH:MM:SS。"),
            "useType": str_or_int,
            "pickupMethod": str_or_int,
            "reason": text(500, description="申请事由。"),
            "items": {"type": "array", "minItems": 1, "items": object_schema({"item": text(300), "applyQuantity": {"type": "integer", "minimum": 1}}, ("item", "applyQuantity"))},
            "remark": text(500),
        }, ("applyTime", "useType", "reason", "items")), (), ("reason", "remark"), ("oa/supply-apply", "oa/supply-item")),
        ("oa_schedule_create", object_schema({
            "title": text(255), "type": str_or_int,
            "priority": str_or_int,
            "startTime": text(30), "endTime": text(30),
            "remind": {"type": "boolean"}, "description": text(1000),
            "participantUserIds": {"type": "array", "items": str_or_int},
        }, ("title", "type", "priority", "startTime", "endTime", "remind")), (), ("title", "description"), ("oa/schedule", "system/user")),
        ("oa_schedule_update", object_schema({
            "target": text(300, description="已有 OA 日程标题或 ID 引用。"),
            "changes": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "title": text(255), "type": str_or_int,
                    "priority": str_or_int, "startTime": text(30), "endTime": text(30),
                    "remind": {"type": "boolean"}, "description": text(1000),
                    "participantUserIds": {"type": "array", "items": str_or_int},
                },
            },
        }, ("target", "changes")), ("target",), ("changes.title", "changes.description"), ("oa/schedule", "system/user")),
        ("fms_digest_create", object_schema({
            "accountSet": text(200, description="账套名称或ID；唯一账套可省略。"),
            "content": text(500, description="常用摘要正文。"),
        }, ("content",)), ("accountSet",), ("content",), ("fms/config/digest", "fms/config/account-set")),
        ("fms_digest_update", object_schema({
            "target": text(300), "accountSet": text(200),
            "changes": object_schema({"content": text(500)}, ("content",)),
        }, ("target", "changes")), ("target", "accountSet"), ("changes.content",), ("fms/config/digest", "fms/config/account-set")),
        ("fms_subject_create", object_schema({
            "accountSet": text(200), "code": text(64), "name": text(255),
            "parent": text(200), "type": str_or_int,
            "category": str_or_int, "balanceDirection": str_or_int,
            "quantityAccounting": {"type": "boolean"}, "quantityUnit": text(64), "cash": {"type": "boolean"},
        }, ("code", "name", "type", "category", "balanceDirection")), ("accountSet", "parent"), ("code", "name", "quantityUnit"), ("fms/config/subject", "fms/config/account-set")),
        ("fms_subject_update", object_schema({
            "target": text(300), "accountSet": text(200),
            "changes": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "code": text(64), "name": text(255),
                    "type": str_or_int, "category": str_or_int,
                    "balanceDirection": str_or_int,
                    "quantityAccounting": {"type": "boolean"}, "quantityUnit": text(64), "cash": {"type": "boolean"},
                },
            },
        }, ("target", "changes")), ("target", "accountSet"), ("changes.code", "changes.name"), ("fms/config/subject", "fms/config/account-set")),
        ("fms_voucher_create", object_schema({
            "accountSet": text(200), "voucherWord": text(100), "voucherNumber": {"type": "integer", "minimum": 1},
            "voucherTime": text(30), "attachmentCount": {"type": "integer", "minimum": 0},
            "entries": {
                "type": "array", "minItems": 2,
                "items": object_schema({
                    "digest": text(500), "subject": text(200),
                    "debitAmount": num, "creditAmount": num, "quantity": num, "unitPrice": num,
                }, ("digest", "subject")),
            },
        }, ("voucherWord", "voucherNumber", "voucherTime", "entries")), ("accountSet", "voucherWord"), (), ("fms/voucher", "fms/config/account-set", "fms/config/voucher-word", "fms/config/subject")),
        ("erp_purchase_order_create", object_schema({
            "supplier": text(300), "orderTime": text(30), "account": text(200),
            "discountPercent": num, "depositPrice": num, "remark": text(500),
            "items": {"type": "array", "minItems": 1, "items": erp_item},
        }, ("supplier", "orderTime", "items")), ("supplier", "account"), ("remark",), ("erp/purchase-order", "erp/supplier", "erp/product", "erp/product-unit", "erp/account")),
        ("erp_sale_order_create", object_schema({
            "customer": text(300), "orderTime": text(30), "saleUser": text(200), "account": text(200),
            "discountPercent": num, "depositPrice": num, "remark": text(500),
            "items": {"type": "array", "minItems": 1, "items": erp_item},
        }, ("customer", "orderTime", "items")), ("customer", "saleUser", "account"), ("remark",), ("erp/sale-order", "erp/customer", "erp/product", "erp/product-unit", "erp/account", "system/user")),
        ("erp_purchase_in_create", object_schema({
            "order": text(300, description="关联采购订单编号 no 或 ID 引用。"),
            "inTime": text(30), "warehouse": text(200), "account": text(200),
            "discountPercent": num, "otherPrice": num, "remark": text(500),
            "items": {"type": "array", "minItems": 1, "items": in_item},
        }, ("order", "inTime", "items")), ("order", "warehouse", "account"), ("remark",), ("erp/purchase-in", "erp/purchase-order", "erp/warehouse", "erp/account")),
        ("wms_receipt_order_create", object_schema({
            "type": str_or_int,
            "warehouse": text(200, description="WMS 仓库确切名称或编码。"),
            "merchant": text(300, description="WMS 往来企业（供应商）确切名称或编码，选填。"),
            "orderTime": text(30, description="单据日期 YYYY-MM-DD（省略时默认当天）。"),
            "no": text(64, description="入库单号（省略时自动生成 RK 单号）。"),
            "bizOrderNo": text(64),
            "remark": text(500),
            "details": {
                "type": "array", "minItems": 1,
                "items": object_schema({
                    "item": text(300, description="WMS 货品名称、编码或 SKU ID 引用。"),
                    "sku": text(300, description="SKU 名称/ID 引用（可替代 item）。"),
                    "spec": text(200, description="货品规格名称，如“标准版 / 10 型”；货品多规格时必填。"),
                    "quantity": {"type": "number", "minimum": 0, "description": "入库数量，须大于 0。"},
                    "price": {"type": "number", "minimum": 0, "description": "单价（元），选填。"},
                }, ("quantity",)),
            },
        }, ("type", "warehouse", "details")), ("warehouse", "merchant"), ("remark", "bizOrderNo"), ("wms/receipt-order", "wms/warehouse", "wms/merchant", "wms/item", "wms/item-sku")),
        ("wms_shipment_order_create", object_schema({
            "type": str_or_int,
            "warehouse": text(200, description="WMS 仓库确切名称或编码。"),
            "merchant": text(300, description="WMS 往来企业（客户）确切名称或编码，选填。"),
            "orderTime": text(30, description="单据日期 YYYY-MM-DD（省略时默认当天）。"),
            "no": text(64, description="出库单号（省略时自动生成 CK 单号）。"),
            "bizOrderNo": text(64),
            "remark": text(500),
            "details": {
                "type": "array", "minItems": 1,
                "items": object_schema({
                    "item": text(300, description="WMS 货品名称、编码或 SKU ID 引用。"),
                    "sku": text(300, description="SKU 名称/ID 引用（可替代 item）。"),
                    "spec": text(200, description="货品规格名称；货品多规格时必填。"),
                    "quantity": {"type": "number", "minimum": 0, "description": "出库数量，须大于 0。"},
                    "price": {"type": "number", "minimum": 0, "description": "单价（元），选填。"},
                }, ("quantity",)),
            },
        }, ("type", "warehouse", "details")), ("warehouse", "merchant"), ("remark", "bizOrderNo"), ("wms/shipment-order", "wms/warehouse", "wms/merchant", "wms/item", "wms/item-sku", "wms/inventory")),
        ("mes_work_order_create", object_schema({
            "name": text(200, description="生产工单名称。"),
            "type": str_or_int,
            "orderSourceType": str_or_int,
            "product": text(300, description="MES 产品/物料确切名称、编码或 ID 引用。"),
            "quantity": {"type": "number", "minimum": 0, "description": "生产数量，须大于 0。"},
            "requestDate": text(30, description="需求日期 YYYY-MM-DD。"),
            "code": text(64, description="工单编码（省略时提交后按编码规则 PRO_WORK_ORDER_CODE 自动生成）。"),
            "orderSourceCode": text(64),
            "client": text(300),
            "vendor": text(300),
            "batchCode": text(64),
            "remark": text(500),
        }, ("name", "type", "orderSourceType", "product", "quantity", "requestDate")), ("product", "client", "vendor"), ("name", "remark", "code", "orderSourceCode", "batchCode"), ("mes/pro/work-order", "mes/md/item", "mes/md/client", "mes/md/vendor")),
    ]
    out: list[ToolDefinition] = []
    for op, schema_dict, ref_in, lit_in, scopes in specs:
        ent = _OP_ENTITIES[op]
        act = "update" if (op.endswith("_update") or op == "product_comment_reply") else "create"
        pres_fields: tuple[str, ...] = ()
        if op == "member_user_update":
            pres_fields = _MEMBER_PRESERVED
        elif op == "system_user_update":
            pres_fields = _SYSTEM_USER_PRESERVED
        elif op == "product_spu_update":
            pres_fields = _SPU_PRESERVED
        elif op == "oa_schedule_update":
            pres_fields = _SCHEDULE_PRESERVED
        elif op == "fms_subject_update":
            pres_fields = _SUBJECT_PRESERVED
        elif op == "fms_digest_update":
            pres_fields = ("accountSetId",)
        props = schema_dict["properties"]
        if op.endswith("_update") and isinstance(props.get("changes"), dict):
            in_fields = tuple((f"changes.{k}", ent, k) for k in props["changes"]["properties"])
        else:
            in_fields = tuple((k, ent, k) for k in props if k not in ref_in)
        out.append(ToolDefinition(
            op, _OP_DESCRIPTIONS[op], json_dumps(schema_dict), "write", "yudao.write",
            ToolOperation(ent.replace("/", "_").replace("-", "_"), act),
            _DomainOpsHandler(client, op, goal_data, handler_factory, dictionary_rows=dictionary_rows),
            reference_inputs=ref_in, literal_inputs=lit_in,
            input_fields=in_fields,
            effect_contract=DomainEffects(op), scope_entities=scopes,
            preservation_fields=pres_fields, preserves_unmentioned=op.endswith("_update"),
        ))
    return tuple(out)


def json_dumps(obj: dict) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False)


__all__ = ["DOMAIN_OP_NAMES", "DomainEffects", "domain_op_tools"]
