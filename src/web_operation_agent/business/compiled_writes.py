"""Application-neutral contract for four-category compiled API writes.

Extends the symmetric flat convention-write layer with:
1. Compiled record creation (``create_record``) with D1/D2 explicit approval-card page defaults
   (annotated with ``（页面默认值）``) and D3 placeholder sentinel refusal.
2. Unified single-record & 1–2 level aggregate-root updates (``update_record``) merging
   untouched parent fields and untouched nested child lines verbatim before single dispatch
   and same-actor readback verification.
3. Reversible status toggles (``toggle_record_status``) across parameterized endpoints.
4. Idempotent relation set assignments (``assign_record_relations``) over same-actor readback.

Zero application names, URL conventions, or UI framework strings live here.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import inspect
import json
import math
import re
from typing import Any, Callable, Literal, Protocol

from ..execution.submit_contract import scalar_text
from ..execution.value_source import Entry
from ..goal.skill_literals import literal_supplied
from .convention_writes import (
    _MISSING,
    CompanionWriteSpec,
    ConventionFieldSpec,
    ConventionStatusHandler,
    ConventionUpdateHandler,
    ConventionUpdateSpec,
    TwoStateStatusSpec,
    ValidationRuleSpec,
    _values_equal,
    collect_provenance_context,
    effect_value as _effect_value,
    evaluate_validation_rules,
    extract_projected_field_value,
    format_companion_details,
    normalize_create_arguments,
    normalize_update_arguments,
    resolve_spec_field,
    resolve_write_route_capability,
    run_companion_readback,
    serialize_companion_specs,
    validate_single_field_provenance,
    write_capabilities_of,
)
from .effects import EffectProjection, RequestedEffect, canonical
from .errors import (
    BusinessMutationIndeterminate,
    BusinessMutationRefusedError,
    BusinessToolIdentityError,
    BusinessToolReferenceError,
    BusinessToolRequestError,
)
from .tools.contracts import BusinessMutationSpec, BusinessToolResult, ToolOperation
from .tools.registry import ToolDefinition
from .write_pipeline import (
    DEFAULT_SECRET_FIELD_PATTERN,
    ProposalDiff,
    change_detail,
    create_detail,
    derived_detail,
    execute_verified_handler_write,
    non_volatile_snapshot,
    preserved_detail,
    restricted_snapshot_digests,
    verify_preservation_snapshot,
)
from ..execution.submit_contract import same_value

from .compiled_create_handler import CompiledCreateHandler
from .compiled_write_specs import (
    INHERENT_MASTER_ATTR_ANNOTATION,
    PAGE_DEFAULT_ANNOTATION,
    CompiledAggregateUpdateSpec,
    CompiledChildCollectionSpec,
    CompiledCreateSpec,
    CompiledFieldDefault,
    CompiledRelationSpec,
    CompiledWriteEffects,
    CompiledWritePort,
    DefaultValueKind,
    _CANDIDATE_ID_SUFFIX,
    _INDEX_MATCH,
    _SECRET_FIELD,
    _check_explicit_bounds,
    _find_relation_spec,
    _line_change_effect_key,
    _match_child_line,
    _project_aggregate_values,
    _project_child_item,
    _project_create_lines,
    _project_create_values,
    _record_display_name,
    _resolve_collection_from,
    _resolve_field_from,
    _strip_secrets_deep,
    _verify_collection_match,
    _violates_optional_bounds,
    is_placeholder_enum_label,
    is_rejected_ui_sentinel,
)

class CompiledAggregateUpdateHandler:
    """1–2 level master-detail aggregate-root merge, verification, and dispatch."""

    def __init__(self, port: CompiledWritePort):
        self.port = port

    def prepare(self, args: dict, *, context=None) -> BusinessMutationSpec:
        actor_id = self.port.verify_actor(context)
        entity = str(args.get("entity") or "").strip().strip("/")
        agg_fn = getattr(self.port, "aggregate_update_specs", None)
        spec = agg_fn().get(entity) if callable(agg_fn) else None
        cap = resolve_write_route_capability(self.port)
        if spec is None:
            dedicated_fn = getattr(self.port, "dedicated_tool_for", None)
            dedicated = dedicated_fn(entity, "update") if callable(dedicated_fn) else None
            raise BusinessToolRequestError(cap.unsupported_entity_message(entity, dedicated=dedicated))
        raw_changes = list(args.get("changes") or ())
        raw_line_changes = list(args.get("line_changes") or ())
        if not raw_changes and not raw_line_changes:
            raise BusinessToolRequestError("changes 与 line_changes 不能同时为空。")

        record = self.port.resolve_target(entity, str(args["target"]).strip(), spec=spec)
        record_id = record.get(spec.id_field)
        if record_id in (None, ""):
            raise BusinessToolRequestError("目标记录缺少唯一主键，无法执行聚合修改。")

        encode_preserved_fn = getattr(self.port, "encode_preserved_field", None)
        match_fn = getattr(self.port, "matches_readback_value", None)

        seen_parent: set[str] = set()
        changed_parent: dict[str, object] = {}
        bindings: list[dict] = []
        details = []

        # 1. Encode requested parent field changes
        for item in raw_changes:
            raw_field = str(item.get("field") or "").strip()
            f_spec = spec.resolve_field(raw_field)
            if f_spec is None:
                supported = "、".join(f"{f.name}({f.label})" if f.label else f.name for f in spec.fields[:20])
                col_desc = "；".join(
                    f"{c.name}({c.label})[{', '.join(f'{cf.name}({cf.label})' if cf.label else cf.name for cf in c.fields[:15])}]"
                    for c in spec.collections
                )
                raise BusinessToolRequestError(
                    f"实体「{entity}」主表 changes 不支持字段「{raw_field}」（主表支持：{supported}）。"
                    f"此实体支持通过同一 update_record 工具修改子表/明细项，请先读取目标记录现有明细行，再在参数 line_changes 中传"
                    f"[{{\"collection\": \"<集合名>\", \"match\": \"<明细行名或#行号>\", \"mode\": \"update|add|remove\", \"changes\": [{{\"field\": \"<子字段>\", \"value\": ...}}]}}]："
                    f"可用子集合：{col_desc}。"
                )
            if f_spec.name in seen_parent:
                raise BusinessToolRequestError(f"主表字段「{f_spec.name}」在同一次修改中重复出现。")
            seen_parent.add(f_spec.name)
            cur_val = extract_projected_field_value(self.port, spec, f_spec, record)
            encode_rec = (
                {**record, f_spec.name: cur_val}
                if cur_val is not _MISSING and f_spec.name not in record
                else record
            )
            api_val, old_disp, new_disp, binding = self.port.encode_field(spec, f_spec, item.get("value"), encode_rec)
            _check_explicit_bounds(f_spec, api_val)
            existing_val = None if cur_val is _MISSING else cur_val
            same_now = (
                match_fn(spec, f_spec, existing_val, api_val)
                if callable(match_fn)
                else _values_equal(existing_val, api_val, kind=f_spec.kind)
            )
            if same_now:
                continue
            changed_parent[f_spec.name] = api_val
            if binding is not None:
                bindings.append(binding)
            shown_label = f"{f_spec.label}（{f_spec.name}）" if f_spec.label else f_spec.name
            details.append(change_detail(shown_label, str(old_disp), str(new_disp)))

        # 2. Construct full preserved parent payload & deep-projected child collections
        payload: dict[str, object] = {}
        if not spec.omit_root_id_in_payload:
            payload[spec.id_field] = record_id
        for cid_f in spec.composite_id_fields:
            if cid_f != spec.id_field and cid_f in record and record[cid_f] is not None:
                payload[cid_f] = record[cid_f]
        for f_spec in spec.fields:
            if f_spec.name in changed_parent:
                payload[f_spec.name] = changed_parent[f_spec.name]
            else:
                rec_val = extract_projected_field_value(self.port, spec, f_spec, record)
                if rec_val is not _MISSING:
                    if not f_spec.required and _violates_optional_bounds(f_spec, rec_val):
                        continue
                    payload[f_spec.name] = (
                        encode_preserved_fn(spec, f_spec, rec_val)
                        if callable(encode_preserved_fn)
                        else rec_val
                    )
                elif f_spec.required:
                    raise BusinessToolRequestError(cap.missing_required_field_message(f_spec.name))

        projected_collections: dict[str, list[dict]] = {}
        raw_collections: dict[str, list[dict]] = {}
        for col in spec.collections:
            orig_list = [r for r in (record.get(col.name) or ()) if isinstance(r, dict)]
            raw_collections[col.name] = orig_list
            projected_collections[col.name] = [
                _project_child_item(col, r, encode_preserved_fn=encode_preserved_fn, agg_spec=spec)
                for r in orig_list
            ]

        # 3. Apply 1st- and 2nd-level child line changes while keeping untouched sibling items/lines
        line_changed = False
        touched_cols: set[str] = set()
        for lc in raw_line_changes:
            col_spec = spec.resolve_collection(lc.get("collection"))
            if col_spec is None:
                avail = "、".join(c.name for c in spec.collections)
                raise BusinessToolRequestError(
                    f"实体「{entity}」包含多个明细集合，请通过 collection 明确指定（可选：{avail}）。"
                )
            touched_cols.add(col_spec.name)
            mode = str(lc.get("mode") or "update").strip()
            if mode != "remove" and not (lc.get("changes") or ()):
                raise BusinessToolRequestError(f"明细「{col_spec.label}」非删除操作必须提供非空的 changes。")
            subcol_tok = str(lc.get("subcollection") or "").strip()
            items = projected_collections[col_spec.name]
            raw_items = raw_collections[col_spec.name]

            if subcol_tok:
                sub_spec = col_spec.resolve_subcollection(subcol_tok)
                if sub_spec is None:
                    raise BusinessToolRequestError(f"明细「{col_spec.label}」不存在二级子表「{subcol_tok}」。")
                p_idx, _p_proj = _match_child_line(col_spec, raw_items, str(lc.get("match") or ""))
                parent_raw = raw_items[p_idx]
                parent_proj = items[p_idx]
                sub_raw_list = [r for r in (parent_raw.get(sub_spec.name) or ()) if isinstance(r, dict)]
                sub_proj_list = parent_proj.setdefault(sub_spec.name, [])
                if mode == "remove":
                    s_idx, _ = _match_child_line(sub_spec, sub_raw_list, str(lc.get("submatch") or ""))
                    if len(sub_proj_list) - 1 < sub_spec.min_items:
                        raise BusinessToolRequestError(f"二级明细「{sub_spec.label}」至少需保留 {sub_spec.min_items} 条。")
                    sub_proj_list.pop(s_idx)
                    raw_sub_name = _record_display_name(sub_raw_list[s_idx], sub_spec.name_fields, sub_spec.id_field)
                    details.append(change_detail(f"{col_spec.label}#{p_idx + 1}.{sub_spec.label}", raw_sub_name, "（已移除）"))
                    line_changed = True
                elif mode == "add":
                    if not sub_spec.allow_add:
                        raise BusinessToolRequestError(f"二级明细「{sub_spec.label}」不支持新增行。")
                    new_sub: dict[str, object] = {}
                    for ch in lc.get("changes") or ():
                        f_spec = sub_spec.resolve_field(str(ch.get("field") or "").strip())
                        if f_spec is None:
                            raise BusinessToolRequestError(f"二级明细「{sub_spec.label}」不支持字段「{ch.get('field')}」。")
                        api_val, _o, new_d, b = self.port.encode_field(sub_spec, f_spec, ch.get("value"), {})
                        _check_explicit_bounds(f_spec, api_val)
                        new_sub[f_spec.name] = api_val
                        if b is not None:
                            bindings.append(b)
                        details.append(create_detail(f"{col_spec.label}#{p_idx + 1}.新增{sub_spec.label}.{f_spec.label or f_spec.name}", str(new_d)))
                    for req_f in sub_spec.required_on_add:
                        if new_sub.get(req_f) is None:
                            raise BusinessToolRequestError(f"新增二级明细「{sub_spec.label}」缺少必填字段「{req_f}」。")
                    sub_proj_list.append(new_sub)
                    line_changed = True
                else:
                    s_idx, s_raw = _match_child_line(sub_spec, sub_raw_list, str(lc.get("submatch") or ""))
                    s_proj = sub_proj_list[s_idx]
                    for ch in lc.get("changes") or ():
                        f_spec = sub_spec.resolve_field(str(ch.get("field") or "").strip())
                        if f_spec is None:
                            raise BusinessToolRequestError(f"二级明细「{sub_spec.label}」不支持字段「{ch.get('field')}」。")
                        api_val, old_d, new_d, b = self.port.encode_field(sub_spec, f_spec, ch.get("value"), s_raw)
                        _check_explicit_bounds(f_spec, api_val)
                        if not _values_equal(s_raw.get(f_spec.name), api_val, kind=f_spec.kind):
                            s_proj[f_spec.name] = api_val
                            line_changed = True
                            if b is not None:
                                bindings.append(b)
                            details.append(change_detail(f"{col_spec.label}#{p_idx + 1}.{sub_spec.label}#{s_idx + 1}.{f_spec.label or f_spec.name}", str(old_d), str(new_d)))
                continue

            if mode == "remove":
                if not col_spec.allow_remove:
                    raise BusinessToolRequestError(f"明细「{col_spec.label}」不支持删除行。")
                l_idx, l_raw = _match_child_line(col_spec, raw_items, str(lc.get("match") or ""))
                if len(items) - 1 < col_spec.min_items:
                    raise BusinessToolRequestError(f"「{col_spec.label}」至少需保留 {col_spec.min_items} 条明细。")
                items.pop(l_idx)
                raw_items.pop(l_idx)
                details.append(change_detail(f"{col_spec.label}#{l_idx + 1}", _record_display_name(l_raw, col_spec.name_fields, col_spec.id_field), "（已移除）"))
                line_changed = True
            elif mode == "add":
                if not col_spec.allow_add:
                    raise BusinessToolRequestError(f"明细「{col_spec.label}」不支持新增行。")
                new_line: dict[str, object] = {}
                for ch in lc.get("changes") or ():
                    f_spec = col_spec.resolve_field(str(ch.get("field") or "").strip())
                    if f_spec is None:
                        raise BusinessToolRequestError(f"明细「{col_spec.label}」不支持字段「{ch.get('field')}」。")
                    api_val, _o, new_d, b = self.port.encode_field(col_spec, f_spec, ch.get("value"), {})
                    _check_explicit_bounds(f_spec, api_val)
                    new_line[f_spec.name] = api_val
                    if b is not None:
                        bindings.append(b)
                    details.append(create_detail(f"新增{col_spec.label}.{f_spec.label or f_spec.name}", str(new_d)))
                for req_f in col_spec.required_on_add:
                    if new_line.get(req_f) is None:
                        raise BusinessToolRequestError(f"新增「{col_spec.label}」缺少必填字段「{req_f}」。")
                items.append(new_line)
                line_changed = True
            else:
                l_idx, l_raw = _match_child_line(col_spec, raw_items, str(lc.get("match") or ""))
                l_proj = items[l_idx]
                for ch in lc.get("changes") or ():
                    f_spec = col_spec.resolve_field(str(ch.get("field") or "").strip())
                    if f_spec is None:
                        supported_line = "、".join(f"{f.name}({f.label})" if f.label else f.name for f in col_spec.fields[:20])
                        raise BusinessToolRequestError(f"明细「{col_spec.label}」不支持字段「{ch.get('field')}」（支持：{supported_line}）。")
                    api_val, old_d, new_d, b = self.port.encode_field(col_spec, f_spec, ch.get("value"), l_raw)
                    _check_explicit_bounds(f_spec, api_val)
                    if callable(match_fn) and match_fn(col_spec, f_spec, l_raw.get(f_spec.name), api_val):
                        continue
                    if not callable(match_fn) and _values_equal(l_raw.get(f_spec.name), api_val, kind=f_spec.kind):
                        continue
                    l_proj[f_spec.name] = api_val
                    line_changed = True
                    if b is not None:
                        bindings.append(b)
                    details.append(change_detail(f"{col_spec.label}#{l_idx + 1}.{f_spec.label or f_spec.name}", str(old_d), str(new_d)))

        if not changed_parent and not line_changed:
            raise BusinessMutationRefusedError(
                "目标记录及其明细字段已是请求的目标值，无需重复修改。",
                reason="already_in_target_state",
            )

        for col in spec.collections:
            payload[col.name] = projected_collections[col.name]

        rule_errors = evaluate_validation_rules(spec.validation_rules, payload, spec.resolve_field)
        if rule_errors:
            raise BusinessToolRequestError("；".join(rule_errors))

        preserved_lines = sum(len(projected_collections[c.name]) for c in spec.collections)
        details.append(
            preserved_detail("主子表其余字段保留", f"同账号拉取完整聚合根，原样保留未改主表字段及共 {preserved_lines} 条明细行")
        )
        details.extend(format_companion_details(spec.side_effects))

        # Strip secrets before persisting proposal args/snapshots
        clean_record = _strip_secrets_deep(record)
        snapshot = non_volatile_snapshot(clean_record, spec.volatile_fields, secret_pattern=_SECRET_FIELD)
        restricted_digests = restricted_snapshot_digests(record, spec.volatile_fields, secret_pattern=_SECRET_FIELD)
        disp_name = _record_display_name(record, spec.name_fields, spec.id_field)
        target_label = f"{disp_name}（{spec.label} #{record_id}）" if disp_name != str(record_id) else f"{spec.label} #{record_id}"
        diff = ProposalDiff.from_details((target_label,), details)

        effect_values = _project_aggregate_values(spec, raw_changes, raw_line_changes)
        before_projected = {}
        for k in changed_parent:
            if _SECRET_FIELD.search(k):
                continue
            f_sp = spec.resolve_field(k)
            if f_sp is not None:
                v = extract_projected_field_value(self.port, spec, f_sp, clean_record)
                if v is not _MISSING:
                    before_projected[k] = v
            elif k in clean_record:
                before_projected[k] = clean_record.get(k)
        change = RequestedEffect(entity, "update", entity, str(args["target"]).strip(), canonical(effect_values))
        projection = EffectProjection(
            change,
            canonical(bindings),
            canonical(snapshot),
            canonical({}),
            ("record", "unrelated_field_preservation"),
            preserves_unmentioned=True,
            before_json=canonical(before_projected),
        )
        key = hashlib.sha256(canonical([entity, record_id, changed_parent, projected_collections]).encode()).hexdigest()
        private = {
            "_handler_kind": "aggregate",
            "actor": actor_id,
            "entity": entity,
            "record_id": record_id,
            "composite_id": {k: record.get(k) for k in spec.composite_id_fields if k in record},
            "payload": payload,
            "changed_parent": changed_parent,
            "expected_collections": projected_collections,
            "touched_collections": sorted(touched_cols),
            "snapshot": snapshot,
            "restricted_field_digests": restricted_digests,
            "bindings": bindings,
            "side_effects": serialize_companion_specs(spec.side_effects),
        }
        return BusinessMutationSpec(
            private,
            f"修改{spec.label}「{disp_name}」",
            diff.targets,
            details=diff.details(),
            reconcile_key=key,
            reconciliation={"entity": entity, "id": record_id, "operation": "update_record", "body_digest": key},
            effect_projection=projection,
        )

    def validate_provenance(
        self,
        inputs: dict,
        texts: tuple[str, ...],
        proposal: BusinessMutationProposal,
        *,
        existing_values: dict[str, tuple[str, ...]] | None = None,
    ) -> None:
        if proposal.effect_projection is None:
            return
        entity = str(inputs.get("entity") or "").strip().strip("/")
        agg_fn = getattr(self.port, "aggregate_update_specs", None)
        spec = agg_fn().get(entity) if callable(agg_fn) else None
        if spec is None:
            return
        before_map = json.loads(proposal.effect_projection.before_json)
        prompt = texts[-1] if texts else ""
        joined_words = "\n".join(texts)
        ledger, receipt_vals = collect_provenance_context(existing_values)

        ref_variants_fn = (
            getattr(self.port, "reference_provenance_variants", None)
            if "reference_variants" in write_capabilities_of(self.port)
            else None
        )
        for item in inputs.get("changes") or ():
            f_spec = spec.resolve_field(str(item.get("field") or "").strip())
            if f_spec is None:
                continue
            validate_single_field_provenance(
                f_spec,
                item.get("value"),
                old_val=before_map.get(f_spec.name),
                texts=texts,
                prompt=prompt,
                joined_words=joined_words,
                ledger=ledger,
                receipt_vals=receipt_vals,
                existing_values=existing_values,
                allow_append=True,
                allow_existing_candidates=True,
                enum_tokens_fn=getattr(self.port, "enum_provenance_tokens", None),
                reference_variants_fn=ref_variants_fn,
            )

        for lc in inputs.get("line_changes") or ():
            col_spec = spec.resolve_collection(lc.get("collection"))
            if col_spec is None:
                continue
            subcol = str(lc.get("subcollection") or "").strip()
            target_spec = col_spec.resolve_subcollection(subcol) if subcol else col_spec
            if target_spec is None:
                continue
            for item in lc.get("changes") or ():
                f_spec = target_spec.resolve_field(str(item.get("field") or "").strip())
                if f_spec is None:
                    continue
                validate_single_field_provenance(
                    f_spec,
                    item.get("value"),
                    old_val=None,
                    texts=texts,
                    prompt=prompt,
                    joined_words=joined_words,
                    ledger=ledger,
                    receipt_vals=receipt_vals,
                    existing_values=existing_values,
                    allow_append=False,
                    allow_existing_candidates=True,
                    enum_tokens_fn=getattr(self.port, "enum_provenance_tokens", None),
                    reference_variants_fn=ref_variants_fn,
                )

    def dispatch(self, args: dict, *, context=None) -> BusinessToolResult:
        entity = args["entity"]
        record_id = args["record_id"]

        def verify_actor():
            actor_id = self.port.verify_actor(context)
            if actor_id != args.get("actor"):
                raise BusinessToolIdentityError("prepared aggregate update belongs to a different actor")
            agg_fn = getattr(self.port, "aggregate_update_specs", None)
            spec = agg_fn().get(entity) if callable(agg_fn) else None
            if spec is None:
                raise BusinessToolRequestError("compiled aggregate update spec is no longer available")
            return actor_id, spec

        def pre_dispatch_reread(actor_state):
            actor_id, spec = actor_state
            self.port.recheck_bindings(args.get("bindings") or [], actor_id=actor_id)
            read_agg_fn = getattr(self.port, "read_aggregate_record", None)
            current = (
                read_agg_fn(spec, record_id, composite_id=args.get("composite_id") or {})
                if callable(read_agg_fn)
                else self.port.read_record(entity, record_id)
            )
            if not isinstance(current, dict):
                raise BusinessMutationRefusedError(
                    "target aggregate record is no longer readable before dispatch",
                    reason="precondition_changed",
                )
            clean_cur = _strip_secrets_deep(current)
            current_snap = non_volatile_snapshot(clean_cur, spec.volatile_fields, secret_pattern=_SECRET_FIELD)
            if verify_preservation_snapshot(
                args["snapshot"],
                current_snap,
                ignore=spec.volatile_fields,
                restricted_before=args.get("restricted_field_digests", {}),
                restricted_after=restricted_snapshot_digests(current, spec.volatile_fields, secret_pattern=_SECRET_FIELD),
                values_equal=_values_equal,
            ):
                raise BusinessMutationRefusedError(
                    "target aggregate record changed after approval; prepare again",
                    reason="precondition_changed",
                )
            return current_snap, current

        def dispatch_once(actor_state, reread_state):
            _actor_id, spec = actor_state
            _snap, current_record = reread_state
            dispatch_agg_fn = getattr(self.port, "dispatch_aggregate_update", None)
            if callable(dispatch_agg_fn):
                return dispatch_agg_fn(spec, record_id, args["payload"], current_record=current_record)
            return self.port.dispatch_update(spec, record_id, args["payload"])

        def verify_readback(actor_state, reread_state, dispatch_result, _uncertain):
            _actor_id, spec = actor_state
            current_snap, current_record = reread_state
            read_after_fn = getattr(self.port, "read_aggregate_after_update", None)
            after = (
                read_after_fn(spec, record_id, dispatch_result, args["payload"], composite_id=args.get("composite_id") or {})
                if callable(read_after_fn)
                else self.port.read_record(entity, record_id)
            )
            if not isinstance(after, dict):
                raise BusinessMutationIndeterminate(
                    "aggregate update readback missed target record",
                    phase="postcondition",
                    reconciliation={"entity": entity, "id": record_id},
                )
            changed_parent: dict = args.get("changed_parent") or {}
            spec_fields = {f.name: f for f in spec.fields}
            match_fn = getattr(self.port, "matches_readback_value", None)
            projected_cols_ignored: set[str] = set()
            for key, expected_val in changed_parent.items():
                if key in spec.server_computed_fields:
                    continue
                f_spec = spec_fields.get(key)
                actual_val = extract_projected_field_value(self.port, spec, f_spec, after) if f_spec is not None else after.get(key)
                if actual_val is _MISSING:
                    actual_val = None
                if f_spec is not None and f_spec.readback_projection:
                    projected_cols_ignored.add(f_spec.readback_projection[0])
                matched = (
                    match_fn(spec, f_spec, actual_val, expected_val)
                    if callable(match_fn) and f_spec is not None
                    else _values_equal(actual_val, expected_val, kind=(f_spec.kind if f_spec else ""))
                )
                if not matched:
                    raise BusinessMutationIndeterminate(
                        f"aggregate update readback did not confirm field {key}",
                        phase="postcondition",
                        reconciliation={"entity": entity, "id": record_id, "field": key},
                    )
            expected_collections = args.get("expected_collections") or {}
            for col in spec.collections:
                if col.name in expected_collections:
                    _verify_collection_match(
                        self.port,
                        spec,
                        col,
                        expected_collections[col.name],
                        after.get(col.name),
                        op_label="aggregate update",
                    )

            col_names = {c.name for c in spec.collections}
            ignore = (
                frozenset(spec.volatile_fields)
                | frozenset(spec.server_computed_fields)
                | frozenset(changed_parent.keys())
                | frozenset(projected_cols_ignored)
                | col_names
            )
            clean_after = _strip_secrets_deep(after)
            drifted = verify_preservation_snapshot(
                current_snap,
                non_volatile_snapshot(clean_after, spec.volatile_fields, secret_pattern=_SECRET_FIELD),
                ignore=ignore,
                restricted_before=args.get("restricted_field_digests", {}),
                restricted_after=restricted_snapshot_digests(after, spec.volatile_fields, secret_pattern=_SECRET_FIELD),
                values_equal=_values_equal,
            )
            if drifted:
                raise BusinessMutationIndeterminate(
                    "aggregate update altered unmentioned fields: " + ", ".join(drifted[:6]),
                    phase="postcondition",
                    reconciliation={"entity": entity, "id": record_id, "unverified_effect": "unrelated_field_preservation"},
                )
            disp_name = _record_display_name(after, spec.name_fields, spec.id_field)
            reference = f"{disp_name}（ID={record_id}）" if disp_name and disp_name != str(record_id) else f"ID={record_id}"
            effects = [
                {"effect": "record", "verified": True, "id": record_id},
                {"effect": "unrelated_field_preservation", "verified": True, "id": record_id},
            ]
            effects.extend(
                run_companion_readback(
                    self.port,
                    spec,
                    record_id,
                    args["payload"],
                    before_record=current_record,
                    after_record=after,
                    side_effects=args.get("side_effects") or (),
                )
            )
            content_payload = {"verified": True, "record_id": str(record_id), "entity": entity, "reference": reference, "effects": effects}
            if spec.readback_strategy == "change_record_id" and dispatch_result not in (None, ""):
                content_payload["change_record_id"] = str(dispatch_result)
                fmt_fn = getattr(self.port, "format_change_record_reference", None)
                if callable(fmt_fn):
                    reference = str(
                        fmt_fn(
                            spec,
                            record_id,
                            dispatch_result,
                            args.get("payload") or {},
                            after,
                            reference=reference,
                        )
                    )
                else:
                    reference = f"{reference}（变更记录ID={dispatch_result}）"
                content_payload["reference"] = reference
            return BusinessToolResult(
                content_payload,
                {"verified": True, "operation": "update_record", "effects": effects},
            )

        return execute_verified_handler_write(
            verify_actor=verify_actor,
            pre_dispatch_reread=pre_dispatch_reread,
            dispatch_once=dispatch_once,
            verify_readback=verify_readback,
            invalidate_reads=lambda: self.port.invalidate_reads(frozenset({entity})),
            allow_readback_recovery=True,
            use_verification_interval=False,
            readback_failure_message="aggregate update acknowledged; same-actor readback failed",
            readback_reconciliation=lambda _rs, _dr: {"entity": entity, "id": record_id},
        )


class UnifiedUpdateHandler:
    """Router between symmetric flat ``update_record`` and 1–2 level aggregate-root updates."""

    def __init__(self, port: CompiledWritePort):
        self.port = port
        self._flat = ConventionUpdateHandler(port)
        self._agg = CompiledAggregateUpdateHandler(port)

    def execute(self, args: dict, *, context=None) -> BusinessToolResult:
        return self._flat.execute(args, context=context)

    def _is_aggregate(self, entity: str) -> bool:
        agg_fn = getattr(self.port, "aggregate_update_specs", None)
        return callable(agg_fn) and entity in agg_fn()

    def prepare(self, args: dict, *, context=None) -> BusinessMutationSpec:
        entity = str(args.get("entity") or "").strip().strip("/")
        if self._is_aggregate(entity):
            return self._agg.prepare(args, context=context)
        if args.get("line_changes"):
            if entity in self.port.update_specs():
                raise BusinessToolRequestError(
                    f"实体「{entity}」仅支持扁平主表字段修改（changes），不支持明细行 line_changes。"
                )
        return self._flat.prepare(args, context=context)

    def validate_provenance(
        self,
        inputs: dict,
        texts: tuple[str, ...],
        proposal: BusinessMutationProposal,
        *,
        existing_values: dict[str, tuple[str, ...]] | None = None,
    ) -> None:
        entity = str(inputs.get("entity") or "").strip().strip("/")
        if self._is_aggregate(entity):
            self._agg.validate_provenance(inputs, texts, proposal, existing_values=existing_values)
            return
        self._flat.validate_provenance(inputs, texts, proposal, existing_values=existing_values)

    def dispatch(self, args: dict, *, context=None) -> BusinessToolResult:
        if args.get("_handler_kind") == "aggregate":
            return self._agg.dispatch(args, context=context)
        return self._flat.dispatch(args, context=context)


class CompiledRelationHandler:
    """Shared prepare / provenance-check / reread / single-dispatch / readback handler for ``assign_record_relations``."""

    def __init__(self, port: CompiledWritePort):
        self.port = port

    def execute(self, args: dict, *, context=None) -> BusinessToolResult:
        raise BusinessToolRequestError("assign_record_relations is a write proposal tool")

    def _spec_for(self, entity: str, relation: str) -> CompiledRelationSpec:
        rel_fn = getattr(self.port, "relation_specs", None)
        specs = rel_fn().get(entity) if callable(rel_fn) else None
        spec = _find_relation_spec(self.port, entity, relation)
        if spec is None:
            cap = resolve_write_route_capability(self.port)
            supported = "、".join(f"{s.relation}({s.relation_label})" for s in (specs or ()))
            raise BusinessToolRequestError(
                cap.unsupported_relation_message(entity, relation, supported_relations=supported)
            )
        return spec

    def prepare(self, args: dict, *, context=None) -> BusinessMutationSpec:
        actor_id = self.port.verify_actor(context)
        entity = str(args.get("entity") or "").strip().strip("/")
        relation = str(args.get("relation") or "").strip()
        spec = self._spec_for(entity, relation)

        target_token = str(args.get("target") or "").strip()
        record = self.port.resolve_target(entity, target_token, spec=spec)
        record_id = record.get(spec.id_field)
        if record_id in (None, ""):
            raise BusinessToolRequestError("目标记录缺少唯一主键，无法分配关联集合。")

        raw_items = [str(x).strip() for x in (args.get("items") or ()) if str(x).strip()]
        if spec.single_value and len(raw_items) > 1:
            raise BusinessToolRequestError(
                f"关系「{spec.relation_label}」一次仅支持关联 1 个目标对象，请只传入 1 项。"
            )
        resolve_for_rec = getattr(self.port, "resolve_relation_items_for_record", None)
        after_ids, after_labels, bindings = (
            resolve_for_rec(spec, raw_items, target_record=record)
            if callable(resolve_for_rec)
            else self.port.resolve_relation_items(spec, raw_items)
        )
        before_ids = list(self.port.read_relation_ids(spec, record_id))
        if {str(x) for x in before_ids} == {str(x) for x in after_ids}:
            raise BusinessMutationRefusedError(
                f"{spec.label}当前的「{spec.relation_label}」集合已与目标一致，无需重复操作。",
                reason="already_in_target_state",
            )
        before_labels = list(self.port.relation_labels_for_ids(spec, before_ids))
        disp_name = _record_display_name(record, spec.name_fields, spec.id_field)
        target_label = f"{disp_name}（{spec.label} #{record_id}）" if disp_name != str(record_id) else f"{spec.label} #{record_id}"
        before_text = "、".join(before_labels) if before_labels else "（空）"
        after_text = "、".join(after_labels) if after_labels else "（空）"
        diff = ProposalDiff.from_details(
            (target_label,),
            (
                preserved_detail(spec.label, disp_name),
                change_detail(spec.relation_label, before_text, after_text),
            ),
        )
        change = RequestedEffect(
            entity,
            "update",
            entity,
            target_token,
            canonical({spec.items_param: _effect_value(raw_items)}),
        )
        projection = EffectProjection(
            change,
            canonical(bindings),
            canonical({"before_ids": before_ids}),
            canonical({}),
            ("record",),
            preserves_unmentioned=True,
        )
        key = hashlib.sha256(canonical([entity, record_id, spec.items_param, after_ids]).encode()).hexdigest()
        private = {
            "actor": actor_id,
            "entity": entity,
            "relation": spec.relation,
            "record_id": record_id,
            "before_ids": before_ids,
            "after_ids": after_ids,
            "bindings": bindings,
        }
        return BusinessMutationSpec(
            private,
            f"设置{spec.label}「{disp_name}」的{spec.relation_label}",
            diff.targets,
            details=diff.details(),
            reconcile_key=key,
            reconciliation={"entity": entity, "id": record_id, "operation": "assign_record_relations", "body_digest": key},
            effect_projection=projection,
        )

    def validate_provenance(
        self,
        inputs: dict,
        texts: tuple[str, ...],
        proposal: BusinessMutationProposal,
        *,
        existing_values: dict[str, tuple[str, ...]] | None = None,
    ) -> None:
        if proposal.effect_projection is None:
            return
        entity = str(inputs.get("entity") or "").strip().strip("/")
        spec = _find_relation_spec(self.port, entity, str(inputs.get("relation") or "").strip())
        if spec is None:
            return
        ledger, _receipts = collect_provenance_context(existing_values)
        scoped_vals = {
            cand.value for cand in ledger.candidates
            if cand.binding in {spec.target_entity, spec.relation, spec.relation_label, spec.items_param}
        }
        for tok in inputs.get("items") or ():
            s_tok = str(tok).strip()
            if not s_tok:
                continue
            m_cand = _CANDIDATE_ID_SUFFIX.fullmatch(s_tok)
            clean = m_cand.group(1).strip() if m_cand else s_tok
            if literal_supplied(s_tok, texts) or literal_supplied(clean, texts) or s_tok in scoped_vals or clean in scoped_vals:
                continue
            raise BusinessToolRequestError(
                f"关联项「{s_tok[:60]}」未在用户原话或已读候选中找到依据。"
            )

    def dispatch(self, args: dict, *, context=None) -> BusinessToolResult:
        entity = args["entity"]
        relation = args["relation"]
        record_id = args["record_id"]

        def verify_actor():
            actor_id = self.port.verify_actor(context)
            if actor_id != args.get("actor"):
                raise BusinessToolIdentityError("prepared relation assignment belongs to a different actor")
            return self._spec_for(entity, relation)

        def pre_dispatch_reread(spec: CompiledRelationSpec):
            self.port.recheck_bindings(args.get("bindings") or [], actor_id=args["actor"])
            current_ids = list(self.port.read_relation_ids(spec, record_id))
            if {str(x) for x in current_ids} != {str(x) for x in (args.get("before_ids") or ())}:
                raise BusinessMutationRefusedError(
                    "current relation set changed after approval; prepare again",
                    reason="precondition_changed",
                )
            return current_ids

        def dispatch_once(spec: CompiledRelationSpec, _before):
            self.port.dispatch_relation(spec, record_id, list(args.get("after_ids") or ()))

        def verify_readback(spec: CompiledRelationSpec, _before, _disp, _uncertain):
            after_ids = list(self.port.read_relation_ids(spec, record_id))
            if {str(x) for x in after_ids} != {str(x) for x in (args.get("after_ids") or ())}:
                raise BusinessMutationIndeterminate(
                    "relation assignment readback did not confirm target set",
                    phase="postcondition",
                    reconciliation={"entity": entity, "id": record_id, "relation": spec.relation},
                )
            effects = [{"effect": "record", "verified": True, "id": record_id}]
            return BusinessToolResult(
                {"verified": True, "record_id": str(record_id), "entity": entity, "effects": effects},
                {"verified": True, "operation": "assign_record_relations", "effects": effects},
            )

        return execute_verified_handler_write(
            verify_actor=verify_actor,
            pre_dispatch_reread=pre_dispatch_reread,
            dispatch_once=dispatch_once,
            verify_readback=verify_readback,
            invalidate_reads=lambda: self.port.invalidate_reads(frozenset({entity})),
            allow_readback_recovery=True,
            use_verification_interval=False,
            readback_failure_message="relation assignment acknowledged; same-actor readback failed",
            readback_reconciliation=lambda _rs, _dr: {"entity": entity, "id": record_id, "relation": relation},
        )


_VALUE_ANYOF = {
    "anyOf": [
        {"type": "string", "maxLength": 20000},
        {"type": "integer"},
        {"type": "number"},
        {"type": "boolean"},
        {"type": "null"},
        {
            "type": "array",
            "maxItems": 50,
            "items": {
                "anyOf": [
                    {"type": "string", "maxLength": 200},
                    {"type": "integer"},
                ]
            },
        },
    ]
}

_FIELD_CHANGE_ITEM = {
    "type": "object",
    "properties": {
        "field": {
            "type": "string",
            "minLength": 1,
            "maxLength": 80,
            "description": "接口字段名或表单中文标签。",
        },
        "value": _VALUE_ANYOF,
    },
    "required": ["field", "value"],
    "additionalProperties": False,
}


_CREATE_SUBLINE_ITEM = {
    "type": "object",
    "properties": {
        "collection": {
            "type": "string",
            "minLength": 1,
            "maxLength": 80,
            "description": "二级子表集合字段名（单子集合时可省略）。",
        },
        "fields": {
            "type": "array",
            "minItems": 1,
            "maxItems": 30,
            "description": "二级子行字段列表（或传 {字段名: 值} 对象）。",
            "items": _FIELD_CHANGE_ITEM,
        },
    },
    "required": ["fields"],
    "additionalProperties": False,
}


def compiled_write_tool_definitions(
    port: CompiledWritePort,
    *,
    scope: str,
    entity_example: str = "records",
    include_tools: frozenset[str] | None = None,
) -> tuple[ToolDefinition, ...]:
    """Build all 4 compiled write ``ToolDefinition`` entries (create, flat/aggregate update, status, relation)."""
    create_schema = {
        "type": "object",
        "properties": {
            "entity": {
                "type": "string",
                "minLength": 1,
                "maxLength": 120,
                "description": f"支持编译新建的实体路径键（如 {entity_example}，不含 /create 后缀）。",
            },
            "fields": {
                "type": "array",
                "minItems": 0,
                "maxItems": 40,
                "description": "主表新建字段列表（或传 {字段名: 值} 对象）。标量业务字段按用户原话填写（页面合法初始默认值如当前负责人、默认类型将自动补齐并标为「（页面默认值）」上批准卡）；外键关联字段允许绑定本轮同账号已核实读取的目标实体记录（确切业务名称、父名称/第N期 或已读候选ID）；非外键标量属性不跨记录借用；占位哨兵或缺失必填项将追问补充。",
                "items": _FIELD_CHANGE_ITEM,
            },
            "lines": {
                "type": "array",
                "minItems": 1,
                "maxItems": 30,
                "description": "仅用于 1–2 层主子表新建时的明细子行（平铺实体勿传）：每行填 fields（子行外键、数量/金额等）及可选二级 sublines；主数据衍生固有属性（如所选商品计量单位）与子行页面默认初值将自动补齐并标注上批准卡。",
                "items": {
                    "type": "object",
                    "properties": {
                        "collection": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 80,
                            "description": "子表集合字段名（单子表实体可省略，多子表必传）。",
                        },
                        "fields": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 30,
                            "description": "子行字段列表（或传 {字段名: 值} 对象）。",
                            "items": _FIELD_CHANGE_ITEM,
                        },
                        "sublines": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 30,
                            "description": "可选二级子行列表（仅 2 层主子表实体使用）。",
                            "items": _CREATE_SUBLINE_ITEM,
                        },
                    },
                    "required": ["fields"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["entity", "fields"],
        "additionalProperties": False,
    }
    update_schema = {
        "type": "object",
        "properties": {
            "entity": {
                "type": "string",
                "minLength": 1,
                "maxLength": 120,
                "description": f"目标实体路径键（如 {entity_example}，不含详情或更新动作后缀）。",
            },
            "target": {
                "type": "string",
                "minLength": 1,
                "maxLength": 200,
                "description": "目标记录的确切业务名称、单据号或唯一候选显示名（如 '名称（ID=123）'）。",
            },
            "changes": {
                "type": "array",
                "minItems": 1,
                "maxItems": 20,
                "description": "主表要修改的字段及新值；未列出字段自动保留同账号现值。按分金额传带单位字符串（如 '25元'），折扣传如 '8.5折'。",
                "items": _FIELD_CHANGE_ITEM,
            },
            "line_changes": {
                "type": "array",
                "minItems": 1,
                "maxItems": 20,
                "description": "仅用于含 1–2 层明细子表的聚合单据修改：逐行指定 match（如 '#1' 或行名称），未提及的明细字段及其他明细行原样保留。",
                "items": {
                    "type": "object",
                    "properties": {
                        "collection": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 80,
                            "description": "明细集合字段名（单子表可省略，多子表必传如 items / entries / salaryOptions）。",
                        },
                        "match": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 200,
                            "description": "目标明细行匹配标识（如 '#1'、编码或名称；新增可传 '+'）。",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["update", "add", "remove"],
                            "description": "行操作模式：update（默认修改匹配行）、add（新增行）或 remove（移除匹配行）。",
                        },
                        "subcollection": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 80,
                            "description": "二级子表集合名（如 entries 下的 auxiliaries，仅修改二级明细时填写）。",
                        },
                        "submatch": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 200,
                            "description": "二级子行匹配标识（如 '#1' 或项目名）。",
                        },
                        "changes": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 20,
                            "description": "该行要修改或新增的字段及新值。",
                            "items": _FIELD_CHANGE_ITEM,
                        },
                    },
                    "required": ["match"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["entity", "target"],
        "additionalProperties": False,
    }
    status_schema = {
        "type": "object",
        "properties": {
            "entity": {
                "type": "string",
                "minLength": 1,
                "maxLength": 120,
                "description": f"支持同步两态互逆状态切换的实体路径键（如 {entity_example}）。",
            },
            "target": {
                "type": "string",
                "minLength": 1,
                "maxLength": 200,
                "description": "目标记录的确切业务名称或唯一候选显示名。",
            },
            "status": {
                "type": "string",
                "minLength": 1,
                "maxLength": 40,
                "description": "目标状态标签（如 开启/关闭、启用/停用、上架/下架）。",
            },
        },
        "required": ["entity", "target", "status"],
        "additionalProperties": False,
    }
    relation_schema = {
        "type": "object",
        "properties": {
            "entity": {
                "type": "string",
                "minLength": 1,
                "maxLength": 120,
                "description": "主实体路径键（如 system/user、system/role）。",
            },
            "target": {
                "type": "string",
                "minLength": 1,
                "maxLength": 200,
                "description": "目标记录的确切业务名称或唯一候选显示名。",
            },
            "relation": {
                "type": "string",
                "minLength": 1,
                "maxLength": 80,
                "description": "关联关系键名或中文标签（如 分配角色 / roleIds / 分配菜单 / menuIds）。",
            },
            "items": {
                "type": "array",
                "minItems": 0,
                "maxItems": 50,
                "description": "目标完整关联对象名称集合（全量替换；清空传 []）。",
                "items": {"type": "string", "minLength": 1, "maxLength": 200},
            },
        },
        "required": ["entity", "target", "relation", "items"],
        "additionalProperties": False,
    }

    create_handler = CompiledCreateHandler(port)
    update_handler = UnifiedUpdateHandler(port)
    status_handler = ConventionStatusHandler(port)
    relation_handler = CompiledRelationHandler(port)

    all_tools = (
        ToolDefinition(
            "create_record",
            "通过已编译 API 创建业务记录（覆盖平铺实体及 1–2 层主子表 lines；支持为外键关联字段绑定本轮同账号已核实的目标实体记录；页面合法初始默认值与主数据固有衍生属性自动补齐并显式标出「（页面默认值）」/「（主数据属性）」上批准卡；缺失必填值或占位哨兵将追问；严禁代填含密码新建接口，非外键标量属性不跨记录借用）。",
            json.dumps(create_schema, ensure_ascii=False),
            "write",
            scope,
            ToolOperation("convention_record", "create"),
            create_handler,
            effect_contract=CompiledWriteEffects("create_record", port),
            preserves_unmentioned=False,
        ),
        ToolDefinition(
            "update_record",
            "修改单条现有记录（覆盖扁平对称记录与 1–2 层嵌套明细单据：同账号拉取完整聚合根→仅替换指定主/子表字段并原样保留其余主表字段及未改明细行→自动剥离密码→批准后单次提交并全量回读核验）。",
            json.dumps(update_schema, ensure_ascii=False),
            "write",
            scope,
            ToolOperation("convention_record", "update"),
            update_handler,
            reference_inputs=("target",),
            effect_contract=CompiledWriteEffects("update_record", port),
            preserves_unmentioned=True,
        ),
        ToolDefinition(
            "toggle_record_status",
            "切换同步两态互逆状态开关（开启/关闭、启用/停用、上架/下架；批准后单次提交并全字段回读核验，不含多态审批流转）。",
            json.dumps(status_schema, ensure_ascii=False),
            "write",
            scope,
            ToolOperation("convention_record", "state_change"),
            status_handler,
            reference_inputs=("target",),
            effect_contract=CompiledWriteEffects("toggle_record_status", port),
            preserves_unmentioned=True,
        ),
        ToolDefinition(
            "assign_record_relations",
            "维护记录的多对多关联集合（如为用户分配角色或为角色分配菜单：按确切名称解析关联项、展示前后集合变化、批准后单次提交并同账号回读集合一致性核验）。",
            json.dumps(relation_schema, ensure_ascii=False),
            "write",
            scope,
            ToolOperation("convention_record", "update"),
            relation_handler,
            reference_inputs=("target", "items"),
            effect_contract=CompiledWriteEffects("assign_record_relations", port),
            preserves_unmentioned=True,
        ),
    )
    if include_tools is None:
        return all_tools
    return tuple(td for td in all_tools if td.name in include_tools)


__all__ = [
    "CompiledAggregateUpdateHandler",
    "CompiledAggregateUpdateSpec",
    "CompiledChildCollectionSpec",
    "CompiledCreateHandler",
    "CompiledCreateSpec",
    "CompiledFieldDefault",
    "CompiledRelationHandler",
    "CompiledRelationSpec",
    "CompiledWriteEffects",
    "CompiledWritePort",
    "DefaultValueKind",
    "INHERENT_MASTER_ATTR_ANNOTATION",
    "PAGE_DEFAULT_ANNOTATION",
    "UnifiedUpdateHandler",
    "compiled_write_tool_definitions",
    "is_rejected_ui_sentinel",
    "normalize_create_arguments",
    "normalize_update_arguments",
]
