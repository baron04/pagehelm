"""Verified domain write handlers for non-flat / multi-table / full-merge entities."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import re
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
_MEMBER_PRESERVED = (
    "mobile", "status", "email", "avatar", "name", "sex", "areaId",
    "birthday", "mark", "tagIds", "levelId", "groupId", "nickname",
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


def _fields_equal(field: str, expected: Any, actual: Any) -> bool:
    if field in ("birthday", "startTime", "endTime", "applyTime", "voucherTime", "orderTime", "inTime"):
        if expected is None:
            return actual is None
        return _ts_matches(int(expected), actual)
    if field in ("tagIds", "participantUserIds", "auxiliaryTypeIds", "currencyIds"):
        exp_list = sorted(expected) if isinstance(expected, list) else []
        act_list = sorted(actual) if isinstance(actual, list) else []
        return exp_list == act_list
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
            rec = self.client.get("member/user/get", id=id_hint)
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
        _, id_hint = _parse_id_hint(target)
        if id_hint is not None:
            rec = self.client.get("oa/schedule/get", id=id_hint)
            if isinstance(rec, dict) and str(rec.get("id")) == str(id_hint):
                return rec
        rows = _list_rows(self.client, "oa/schedule/my-page", paged=True)
        hit = _pick_unique(rows, target, entity="oa/schedule", keys=("title",))
        rec = self.client.get("oa/schedule/get", id=hit["id"])
        if not isinstance(rec, dict) or str(rec.get("id")) != str(hit["id"]):
            raise BusinessToolRequestError("schedule detail is unavailable")
        return rec

    def _resolve_users(self, raw_users: Any) -> list[int]:
        if raw_users is None:
            return []
        if not isinstance(raw_users, list):
            raise BusinessToolRequestError("参与人列表格式无效")
        if all(type(u) is int for u in raw_users):
            return list(raw_users)
        users = _list_rows(self.client, "system/user/simple-list")
        return [int(_pick_unique(users, u, entity="system/user", keys=("nickname", "username"))["id"]) for u in raw_users]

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
        orders = _list_rows(self.client, "erp/purchase-order/page", paged=True)
        order_hit = _pick_unique(orders, inputs["order"], entity="erp/purchase-order", keys=("no",))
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

    def prepare(self, inputs, *, context=None) -> BusinessMutationSpec:
        actor = self.base._actor(context)
        builders = {
            "member_user_update": lambda: self._prepare_member_update(inputs),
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
            rec = self.client.get(args["entity"] + "/get", **params)
            return rec if isinstance(rec, dict) else None

        def pre_dispatch_reread(_actor):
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

        def dispatch_once(_actor, _reread_state):
            return self.client.write_once(
                args["method"], args["path"], body=args["body"], params={}, operation=self.operation,
            )

        def verify_readback(_actor, reread_state, dispatch_result, _uncertain):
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
}
DOMAIN_OP_NAMES = tuple(_OP_ENTITIES)
_OP_DESCRIPTIONS = {
    "member_user_update": "全量合并更新商城会员档案（保留未提及标签/分组/等级/状态等字段）",
    "product_comment_reply": "回复商城商品评价",
    "oa_supply_apply_create": "提交 OA 办公用品领用/借用申请（含申请明细）",
    "oa_schedule_create": "新建 OA 日程安排",
    "oa_schedule_update": "全量合并更新 OA 日程安排（保留未提及字段与参与人）",
    "fms_digest_create": "新增 FMS 财务常用摘要",
    "fms_digest_update": "更新 FMS 财务常用摘要（保留所属账套）",
    "fms_subject_create": "新增 FMS 会计科目（校验类型与类别合法性）",
    "fms_subject_update": "全量合并更新 FMS 会计科目（保留未提及核算设置）",
    "fms_voucher_create": "录入 FMS 记账凭证（校验至少两条分录且借贷平衡）",
    "erp_purchase_order_create": "新建 ERP 采购订单（含多行产品明细）",
    "erp_sale_order_create": "新建 ERP 销售订单（含多行产品明细）",
    "erp_purchase_in_create": "按采购订单新建 ERP 采购入库单（绑定订单行与仓库）",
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
    ]
    out: list[ToolDefinition] = []
    for op, schema_dict, ref_in, lit_in, scopes in specs:
        ent = _OP_ENTITIES[op]
        act = "update" if (op.endswith("_update") or op == "product_comment_reply") else "create"
        pres_fields: tuple[str, ...] = ()
        if op == "member_user_update":
            pres_fields = _MEMBER_PRESERVED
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
