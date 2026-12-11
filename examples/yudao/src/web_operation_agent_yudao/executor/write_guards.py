"""Pre-write deduplication and target-ambiguity guards extracted verbatim from `slim_loop.py`."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import MutableMapping
import hashlib
import json
import re

from web_operation_agent.business.errors import (
    BusinessToolAuthenticationError,
    BusinessToolIdentityError,
    BusinessToolPermissionError,
)
from web_operation_agent.execution.model_loop import LoopToolResult
from web_operation_agent.goal.data import DataRefused
from web_operation_agent.modeling.spend import BudgetExhausted
from web_operation_agent.state.identity import PrincipalError
from web_operation_agent.transport.browser import TurnCancelled

from .domain_toolpacks import is_yudao_hub_route

_FATAL_GUARD_ERRORS = (
    TurnCancelled,
    BudgetExhausted,
    PrincipalError,
    BusinessToolAuthenticationError,
    BusinessToolPermissionError,
    BusinessToolIdentityError,
)
_BUILTIN_PEOPLE_ENTITIES = frozenset({"system/user", "system/dept"})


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



class SlimWriteGuardsMixin:
    """Mixin supplying write deduplication and target-ambiguity guards for `YudaoTurnExecutor`."""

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
        data = getattr(gp, "data", None)
        if data is not None and callable(getattr(data, "outline", None)):
            try:
                outline_schema = data.outline()
                for ent_obj in getattr(outline_schema, "entities", ()) or ():
                    k = str(getattr(ent_obj, "key", "") or "").strip()
                    lbl = str(getattr(ent_obj, "label", "") or "").strip()
                    if k and lbl:
                        labels_map[k] = lbl
                if labels_map:
                    return labels_map
            except _FATAL_GUARD_ERRORS:
                raise
            except Exception:
                pass
        g_ents = getattr(data, "_entities", None)
        if not g_ents and data is not None and callable(getattr(data, "_known", None)):
            try:
                data._known()
            except _FATAL_GUARD_ERRORS:
                raise
            except Exception:
                pass
            g_ents = getattr(data, "_entities", None)
        for k, ent_obj in (g_ents or {}).items():
            lbl = str(getattr(ent_obj, "label", "") or "").strip()
            if k and lbl:
                labels_map[str(k)] = lbl
        if labels_map:
            return labels_map
        try:
            op = getattr(s, "operation", None)
            outline_fn = getattr(gp, "outline_index", None)
            if callable(outline_fn):
                idx = outline_fn(context=op) if op is not None else outline_fn()
            elif data is not None and callable(getattr(data, "outline_view", None)):
                idx, _ = data.outline_view(context=op) if op is not None else data.outline_view()
            else:
                idx = gp.index(context=op) if op is not None else gp.index()
            for ent_obj in getattr(idx, "entities", ()) or ():
                k = str(getattr(ent_obj, "key", "") or "").strip()
                lbl = str(getattr(ent_obj, "label", "") or "").strip()
                if k and lbl:
                    labels_map[k] = lbl
        except _FATAL_GUARD_ERRORS:
            raise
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
            route_key = str(getattr(obs, "page_route", "") or getattr(obs, "url", "") or "").strip()
        else:
            start_route = str((turn or {}).get("start_route") or "").strip()
            from .page_module_context import route_module

            if route_module(start_route) != "hub":
                return None
            obs_or_route = start_route
            route_key = start_route

        from .page_module_context import check_hub_cross_module_write_ambiguity

        ctx = self._ctx() if hasattr(self, "_ctx") else getattr(self, "turn_context", None)
        prop_entity, prop_is_create, prop_target, prop_keys = self._extract_write_operation_shape(operation, inputs)
        if not prop_entity:
            return None
        cur_req = (ctx.current_request if ctx is not None else "") or s.message.text
        earl_reqs = tuple((ctx.earlier_requests if ctx is not None else ()) or tuple(self._earlier_words))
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

        data = getattr(getattr(self, "goal_port", None), "data", None)
        read_generation = getattr(getattr(data, "_client", None), "read_generation", 0)
        written_count = len(turn.get("written") or ()) if isinstance(turn, MutableMapping) else 0
        cache = turn.setdefault("_hub_amb_cache", {}) if isinstance(turn, MutableMapping) else None
        cache_key = (
            operation,
            prop_entity,
            prop_is_create,
            prop_target.strip().casefold(),
            frozenset(prop_keys),
            route_key,
            cur_req,
            earl_reqs,
            read_generation,
            written_count,
        )
        if cache is not None and cache_key in cache:
            return cache[cache_key]

        probe_failed = False
        known_entities: set[str] | None = None
        if data is not None and callable(getattr(data, "outline", None)):
            try:
                outline_schema = data.outline()
                ent_keys = {
                    str(getattr(ent_obj, "key", "") or "").strip()
                    for ent_obj in (getattr(outline_schema, "entities", ()) or ())
                    if getattr(ent_obj, "key", None)
                }
                if ent_keys:
                    known_entities = ent_keys | set(_BUILTIN_PEOPLE_ENTITIES)
            except _FATAL_GUARD_ERRORS:
                raise
            except Exception:
                probe_failed = True
        elif (
            data is not None
            and isinstance(getattr(data, "_entities", None), dict)
            and callable(getattr(data, "_known", None))
        ):
            try:
                data._known()
            except _FATAL_GUARD_ERRORS:
                raise
            except Exception:
                probe_failed = True
            if data._entities:
                known_entities = set(data._entities) | set(_BUILTIN_PEOPLE_ENTITIES)

        action_supported_entities: set[str] | None = None
        if operation in {"toggle_record_status", "assign_record_relations"}:
            c_docs = None
            c_src = getattr(data, "_source", None) if data is not None else None
            c_ui = getattr(data, "_ui", None) if data is not None else None
            proc = getattr(self, "procedures", None)
            compiled_inputs_fn = getattr(proc, "_compiled_catalog_inputs", None) if proc is not None else None
            try:
                if callable(compiled_inputs_fn):
                    c_docs, c_src, c_ui = compiled_inputs_fn()
                else:
                    know = getattr(self, "knowledge", None)
                    loaded = getattr(know, "_loaded_docs", None)
                    if isinstance(loaded, dict):
                        c_docs = loaded
                    else:
                        raw_docs = getattr(know, "_docs", None)
                        if callable(raw_docs):
                            raw_docs = raw_docs()
                        if isinstance(raw_docs, dict):
                            c_docs = raw_docs
                if isinstance(c_docs, dict) and c_docs.get("paths"):
                    from ..writes.convention_catalog import _DEDICATED_STATUSES
                    from ..writes.convention_writes import get_yudao_write_catalog

                    cat = get_yudao_write_catalog(docs=c_docs, source=c_src, ui=c_ui)
                    bucket_key = "statuses" if operation == "toggle_record_status" else "relations"
                    bucket = cat.get(bucket_key)
                    if isinstance(bucket, dict) and prop_entity in bucket:
                        action_supported_entities = set(bucket.keys())
                        if bucket_key == "statuses":
                            action_supported_entities |= set(_DEDICATED_STATUSES.keys())
            except _FATAL_GUARD_ERRORS:
                raise
            except Exception:
                pass

        def _sibling_has_exact_record(sib_ent: str, target_nm: str) -> bool:
            nonlocal probe_failed
            if data is None or not hasattr(data, "find"):
                return False
            if action_supported_entities is not None and sib_ent not in action_supported_entities:
                return False
            # Homonym siblings are top-level business entities (or built-in people tables), never line tables.
            # Skip unknown alias keys before `find()` so they never trigger full `schema()` line-table fetches.
            if known_entities is not None and sib_ent not in known_entities:
                return False
            try:
                found = data.find(sib_ent, target_nm, limit=6)
            except _FATAL_GUARD_ERRORS:
                raise
            except Exception:
                probe_failed = True
                return False
            cf = target_nm.strip().casefold()
            return any(
                str(getattr(r, "name", "") or "").strip().casefold() == cf
                or str(getattr(r, "display", "") or "").strip().casefold() == cf
                for r in (found or ())
            )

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
            res: LoopToolResult | None = None
        else:
            amb_msg, amb_choices = amb
            if not amb_choices:
                err_code = amb.error_code
                res = LoopToolResult(
                    amb_msg,
                    kind="write",
                    state="refused",
                    dispatch="not_dispatched",
                    error_code=err_code,
                )
            else:
                opts = tuple(
                    {
                        "id": f"mod_{idx}",
                        "label": ch[:80],
                        "prompt": f"选择 {ch}",
                    }
                    for idx, ch in enumerate(amb_choices[:4], start=1)
                )
                res = LoopToolResult(
                    amb_msg + "\n可选模块：" + "；".join(amb_choices),
                    kind="write",
                    state="needs_input",
                    dispatch="not_dispatched",
                    error_code="cross_module_ambiguous",
                    input_options=opts,
                )
        if cache is not None and not probe_failed:
            cache[cache_key] = res
        return res

