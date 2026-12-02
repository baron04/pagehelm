"""Application-neutral contract for symmetric flat record updates and two-state toggles.

An adapter that declares the ``"updates"`` capability may derive flat 1:1 record update
and two-state reversible status-toggle specs from its published schema and compiled rules.
Nothing here names an application, endpoint convention, or UI framework. Every proposal
runs through the shared ``BusinessWriteService`` chain:

1. Verify the live bound actor and resolve exactly one readable target record.
2. Check every changed value against the person's own words, safe append preservation,
   read candidates, or verified unit conversions before any card is shown.
3. Project the exact target and ``before -> after`` changes onto one visible approval card.
4. Re-read the full record under the same actor immediately before dispatch; refuse if
   any non-volatile field changed since preparation.
5. Dispatch at most once (never retrying uncertain transport outcomes) and read the full
   record back under the same actor, requiring changed fields to match and all other
   non-volatile fields to remain unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re

from ..execution.submit_contract import scalar_text
from .convention_write_rules import (
    _ORDINAL_STAGE_RE,
    _PAREN_REF_RE,
    _TEXT_ORDINAL_RE,
    _boolean_field_stems,
    _companion_is_triggered,
    _cond_value_matches,
    _entry_provenance_ok,
    _infer_boolean_intent,
    _is_empty_rule_val,
    _non_volatile_snapshot,
    _parse_ordinal_int,
    _record_display_name,
    _reference_token_variants,
    _restricted_snapshot_digests,
    _snapshot_preserved,
    _sortable_date_value,
    _stem_pattern,
    _values_equal,
    _verify_scaled_number_provenance,
    _violates_optional_bounds,
    collect_provenance_context,
    evaluate_update_companions,
    evaluate_validation_rules,
    extract_projected_field_value,
    run_companion_readback,
    validate_single_field_provenance,
)
from .convention_write_specs import (
    WRITE_PORT_OPTIONAL,
    _COMPILED_TOOL_ORDER,
    _FIELD_KINDS,
    _MISSING,
    _NON_COMPILED_ACTION_VERBS,
    _OP_TOKEN_RE,
    _SECRET_FIELD,
    _STRIP_LABEL_UNIT_RE,
    CompanionWriteSpec,
    ConventionFieldSpec,
    ConventionUpdateSpec,
    ConventionWritePort,
    TwoStateStatusSpec,
    ValidationRuleSpec,
    WriteRouteCapability,
    _compiled_entity_tools,
    _norm_entity_key,
    _normalize_create_line,
    effect_value,
    format_companion_details,
    normalize_changes_argument,
    normalize_create_arguments,
    normalize_field_items,
    normalize_update_arguments,
    resolve_compiled_write_fallback,
    resolve_spec_field,
    resolve_write_route_capability,
    serialize_companion_specs,
    write_capabilities_of,
)
from .effects import EffectProjection, RequestedEffect, canonical
from .errors import (
    BusinessMutationIndeterminate,
    BusinessMutationRefusedError,
    BusinessToolIdentityError,
    BusinessToolRequestError,
)
from .tools.contracts import BusinessMutationSpec, BusinessToolResult, ToolOperation
from .tools.registry import ToolDefinition
from .write_pipeline import (
    ProposalDiff,
    change_detail,
    execute_verified_handler_write,
    preserved_detail,
    side_effect_detail,
    verify_preservation_snapshot,
)

class ConventionWriteEffects:
    def __init__(self, tool_name: str, port: ConventionWritePort):
        self.tool_name = tool_name
        self.port = port

    def project_inputs(self, inputs: dict) -> RequestedEffect:
        entity = str(inputs["entity"]).strip().strip("/")
        target = str(inputs["target"]).strip()
        if self.tool_name == "toggle_record_status":
            spec = self.port.status_specs().get(entity)
            resolved = spec.resolve_state(str(inputs["status"])) if spec is not None else None
            label = resolved[0] if resolved is not None else str(inputs["status"]).strip()
            field_name = spec.status_field if spec is not None else "status"
            return RequestedEffect(entity, "state_change", entity, target, canonical({field_name: label}))
        spec = self.port.update_specs().get(entity)
        mapped: dict[str, object] = {}
        for item in inputs.get("changes") or ():
            raw_field = str(item["field"]).strip()
            f_spec = spec.resolve_field(raw_field) if spec is not None else None
            key = f_spec.name if f_spec is not None else raw_field
            mapped[key] = effect_value(item["value"])
        return RequestedEffect(entity, "update", entity, target, canonical(mapped))


class ConventionUpdateHandler:
    """Shared prepare / provenance-check / reread / single-dispatch / full-readback handler."""

    def __init__(self, port: ConventionWritePort):
        self.port = port

    def execute(self, args: dict, *, context=None) -> BusinessToolResult:
        raise BusinessToolRequestError("update_record is a write proposal tool")

    def prepare(self, args: dict, *, context=None) -> BusinessMutationSpec:
        actor_id = self.port.verify_actor(context)
        entity = str(args.get("entity") or "").strip().strip("/")
        specs = self.port.update_specs()
        spec = specs.get(entity)
        cap = resolve_write_route_capability(self.port)
        if spec is None:
            dedicated_fn = getattr(self.port, "dedicated_tool_for", None)
            dedicated = dedicated_fn(entity, "update") if callable(dedicated_fn) else None
            raise BusinessToolRequestError(cap.unsupported_entity_message(entity, dedicated=dedicated))
        raw_changes = args.get("changes") or ()
        if not raw_changes:
            raise BusinessToolRequestError("changes 不能为空，请提供用户明确要求修改的字段。")
        record = self.port.resolve_target(entity, str(args["target"]).strip(), spec=spec)
        record_id = record.get(spec.id_field)
        if record_id is None or record_id == "":
            raise BusinessToolRequestError("目标记录缺少唯一主键，无法执行约定修改。")

        seen_fields: set[str] = set()
        encoded_updates: dict[str, object] = {}
        input_projection: dict[str, object] = {}
        provenance_items: list[dict] = []
        bindings: list[dict] = []
        details: list[ApprovalDetail] = []
        match_fn = getattr(self.port, "matches_readback_value", None)

        for item in raw_changes:
            raw_field = str(item.get("field") or "").strip()
            f_spec = spec.resolve_field(raw_field)
            if f_spec is None:
                supported = "、".join(
                    f"{f.label}（{f.name}）" if f.label else f.name for f in spec.fields[:25]
                )
                raise BusinessToolRequestError(
                    cap.unsupported_field_message(entity, raw_field, supported)
                )
            if f_spec.name in seen_fields:
                raise BusinessToolRequestError(f"字段「{f_spec.name}」在同一次修改中重复出现。")
            seen_fields.add(f_spec.name)
            cur_val = extract_projected_field_value(self.port, spec, f_spec, record)
            encode_rec = (
                {**record, f_spec.name: cur_val}
                if cur_val is not _MISSING and f_spec.name not in record
                else record
            )
            api_val, old_disp, new_disp, binding = self.port.encode_field(
                spec, f_spec, item.get("value"), encode_rec
            )
            if isinstance(api_val, (int, float)) and not isinstance(api_val, bool):
                if f_spec.minimum is not None and api_val < f_spec.minimum:
                    raise BusinessToolRequestError(f"字段「{f_spec.label or f_spec.name}」不能小于 {f_spec.minimum}。")
                if f_spec.maximum is not None and api_val > f_spec.maximum:
                    raise BusinessToolRequestError(f"字段「{f_spec.label or f_spec.name}」不能大于 {f_spec.maximum}。")
            if isinstance(api_val, str) and f_spec.min_length is not None and len(api_val) < f_spec.min_length:
                raise BusinessToolRequestError(f"字段「{f_spec.label or f_spec.name}」长度不能少于 {f_spec.min_length}。")
            if isinstance(api_val, str) and f_spec.max_length is not None and len(api_val) > f_spec.max_length:
                raise BusinessToolRequestError(f"字段「{f_spec.label or f_spec.name}」长度超过上限 {f_spec.max_length}。")
            existing_val = None if cur_val is _MISSING else cur_val
            same_now = (
                match_fn(spec, f_spec, existing_val, api_val)
                if callable(match_fn)
                else _values_equal(existing_val, api_val, kind=f_spec.kind)
            )
            if same_now:
                continue
            encoded_updates[f_spec.name] = api_val
            input_projection[f_spec.name] = item.get("value")
            if binding is not None:
                bindings.append(binding)
            shown_label = f"{f_spec.label}（{f_spec.name}）" if f_spec.label else f_spec.name
            details.append(change_detail(shown_label, str(old_disp), str(new_disp)))
            provenance_items.append({
                "field": f_spec.name,
                "label": f_spec.label or f_spec.name,
                "kind": f_spec.kind,
                "unit_scale": f_spec.unit_scale,
                "display_unit": f_spec.display_unit,
                "raw_input": item.get("value"),
                "api_value": api_val,
                "new_display": new_disp,
                "bound_choice": binding is not None,
            })

        if not encoded_updates:
            raise BusinessMutationRefusedError(
                "目标记录相关字段已是请求的目标值，无需重复修改。",
                reason="already_in_target_state",
            )

        # Construct complete flat 1:1 payload preserving every unmentioned writable field
        payload: dict[str, object] = {spec.id_field: record_id}
        encode_preserved_fn = getattr(self.port, "encode_preserved_field", None)
        for f_spec in spec.fields:
            if f_spec.name in encoded_updates:
                payload[f_spec.name] = encoded_updates[f_spec.name]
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
                    raise BusinessToolRequestError(
                        cap.missing_required_field_message(f_spec.name)
                    )

        rule_errors = evaluate_validation_rules(spec.validation_rules, payload, spec.resolve_field)
        if rule_errors:
            raise BusinessToolRequestError("；".join(rule_errors))

        snapshot = _non_volatile_snapshot(record, spec.volatile_fields)
        restricted_digests = _restricted_snapshot_digests(record, spec.volatile_fields)
        disp_name = _record_display_name(record, spec.name_fields, spec.id_field)
        target_label = f"{disp_name}（{spec.label} #{record_id}）" if disp_name != str(record_id) else f"{spec.label} #{record_id}"
        preserved_count = len([k for k in payload if k != spec.id_field and k not in encoded_updates])
        details.append(
            preserved_detail("其余字段保留", f"保持同账号读取的其余 {preserved_count} 个字段原值不变")
        )
        evaluated_companions = evaluate_update_companions(
            self.port,
            spec,
            record_id,
            payload,
            before_record=record,
            changed=encoded_updates,
        )
        details.extend(format_companion_details(spec.side_effects, evaluated=evaluated_companions))
        diff = ProposalDiff.from_details((target_label,), details)
        # Project ALL requested inputs from `args` so EffectProjection.require(expected) matches 1:1
        all_projected = {}
        for item in raw_changes:
            f_spec = spec.resolve_field(str(item["field"]).strip())
            all_projected[f_spec.name if f_spec else str(item["field"]).strip()] = effect_value(item["value"])
        before_projected = {}
        for k in all_projected:
            if _SECRET_FIELD.search(k):
                continue
            f_sp = spec.resolve_field(k)
            if f_sp is not None:
                v = extract_projected_field_value(self.port, spec, f_sp, record)
                if v is not _MISSING:
                    before_projected[k] = v
            elif k in record:
                before_projected[k] = record.get(k)
        change = RequestedEffect(entity, "update", entity, str(args["target"]).strip(), canonical(all_projected))
        projection = EffectProjection(
            change,
            canonical(bindings),
            canonical(snapshot),
            canonical({}),
            ("record", "unrelated_field_preservation"),
            preserves_unmentioned=True,
            before_json=canonical(before_projected),
        )
        private = {
            "actor": actor_id,
            "entity": entity,
            "record_id": record_id,
            "payload": payload,
            "changed": encoded_updates,
            "snapshot": snapshot,
            "restricted_field_digests": restricted_digests,
            "bindings": bindings,
            "provenance": provenance_items,
            "side_effects": serialize_companion_specs(spec.side_effects, evaluated=evaluated_companions),
        }
        key = hashlib.sha256(canonical([entity, record_id, encoded_updates]).encode()).hexdigest()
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
        """Verify every changed value has an honest user/candidate/unit source before showing a card."""
        if proposal.effect_projection is None:
            return
        before_map = json.loads(proposal.effect_projection.before_json)
        spec = self.port.update_specs().get(str(inputs.get("entity") or "").strip().strip("/"))
        if spec is None:
            return
        prompt = texts[-1] if texts else ""
        joined_words = "\n".join(texts)
        ledger, receipt_vals = collect_provenance_context(existing_values)

        for item in inputs.get("changes") or ():
            f_spec = spec.resolve_field(str(item.get("field") or "").strip())
            if f_spec is None:
                continue
            raw_val = item.get("value")
            old_val = before_map.get(f_spec.name)
            validate_single_field_provenance(
                f_spec,
                raw_val,
                old_val=old_val,
                texts=texts,
                prompt=prompt,
                joined_words=joined_words,
                ledger=ledger,
                receipt_vals=receipt_vals,
                existing_values=existing_values,
                allow_append=True,
                allow_existing_candidates=True,
                enum_tokens_fn=getattr(self.port, "enum_provenance_tokens", None),
                reference_variants_fn=(
                    getattr(self.port, "reference_provenance_variants", None)
                    if "reference_variants" in write_capabilities_of(self.port)
                    else None
                ),
            )

    def dispatch(self, args: dict, *, context=None) -> BusinessToolResult:
        entity = args["entity"]
        record_id = args["record_id"]

        def verify_actor():
            actor_id = self.port.verify_actor(context)
            if actor_id != args.get("actor"):
                raise BusinessToolIdentityError("prepared convention update belongs to a different actor")
            spec = self.port.update_specs().get(entity)
            if spec is None:
                raise BusinessToolRequestError("convention update spec is no longer available")
            return actor_id, spec

        def pre_dispatch_reread(actor_state):
            actor_id, spec = actor_state
            self.port.recheck_bindings(args.get("bindings") or [], actor_id=actor_id)
            current = self.port.read_record(entity, record_id)
            if not isinstance(current, dict):
                raise BusinessMutationRefusedError(
                    "target record is no longer readable before dispatch",
                    reason="precondition_changed",
                )
            current_snap = _non_volatile_snapshot(current, spec.volatile_fields)
            if verify_preservation_snapshot(
                args["snapshot"],
                current_snap,
                ignore=spec.volatile_fields,
                restricted_before=args.get("restricted_field_digests", {}),
                restricted_after=_restricted_snapshot_digests(current, spec.volatile_fields),
                values_equal=_values_equal,
            ):
                raise BusinessMutationRefusedError(
                    "current record changed after approval; prepare again",
                    reason="precondition_changed",
                )
            destructive = [
                se
                for se in (args.get("side_effects") or ())
                if isinstance(se, dict) and se.get("destructive_delete") and se.get("triggered", True)
            ]
            if destructive:
                if "companion_readback" not in write_capabilities_of(self.port):
                    raise BusinessMutationRefusedError(
                        "companion row count capability unavailable before destructive companion write",
                        reason="precondition_changed",
                    )
                count_fn = getattr(self.port, "count_companion_rows", None)
                if not callable(count_fn):
                    raise BusinessMutationRefusedError(
                        "companion row count reader unavailable before destructive companion write",
                        reason="precondition_changed",
                    )
                for se in destructive:
                    now_count = count_fn(
                        spec,
                        record_id,
                        args["payload"],
                        before_record=current,
                        side_effect=se,
                        changed=args.get("changed"),
                    )
                    if (
                        now_count is None
                        or isinstance(now_count, bool)
                        or not isinstance(now_count, int)
                        or now_count != se.get("expected_delete_count")
                    ):
                        raise BusinessMutationRefusedError(
                            "待删除重建的子表记录数在确认后发生变化，请重新查询并确认。",
                            reason="precondition_changed",
                        )
            return current_snap, current

        def dispatch_once(actor_state, _reread_state):
            _actor_id, spec = actor_state
            self.port.dispatch_update(spec, record_id, args["payload"])

        def verify_readback(actor_state, reread_state, _dispatch_result, _uncertain):
            _actor_id, spec = actor_state
            current_snap, current_record = reread_state
            after = self.port.read_record(entity, record_id)
            if not isinstance(after, dict) or str(after.get(spec.id_field)) != str(record_id):
                raise BusinessMutationIndeterminate(
                    "convention update readback missed target record",
                    phase="postcondition",
                    reconciliation={"entity": entity, "id": record_id},
                )
            changed: dict = args["changed"]
            field_kinds = {f.name: f.kind for f in spec.fields}
            spec_fields = {f.name: f for f in spec.fields}
            match_fn = getattr(self.port, "matches_readback_value", None)
            projected_cols_ignored: set[str] = set()
            for key, expected_val in changed.items():
                f_sp = spec_fields.get(key)
                actual_val = extract_projected_field_value(self.port, spec, f_sp, after) if f_sp is not None else after.get(key)
                if actual_val is _MISSING:
                    actual_val = None
                if f_sp is not None and f_sp.readback_projection:
                    projected_cols_ignored.add(f_sp.readback_projection[0])
                if f_sp is not None and f_sp.derived_display_fields:
                    projected_cols_ignored.update(f_sp.derived_display_fields)
                matched = (
                    match_fn(spec, spec_fields[key], actual_val, expected_val)
                    if callable(match_fn) and key in spec_fields
                    else _values_equal(actual_val, expected_val, kind=field_kinds.get(key, ""))
                )
                if not matched:
                    raise BusinessMutationIndeterminate(
                        f"convention update readback did not confirm field {key}",
                        phase="postcondition",
                        reconciliation={"entity": entity, "id": record_id, "field": key},
                    )
            ignore = frozenset(spec.volatile_fields) | frozenset(changed.keys()) | frozenset(projected_cols_ignored)
            drifted = verify_preservation_snapshot(
                current_snap,
                _non_volatile_snapshot(after, spec.volatile_fields),
                ignore=ignore,
                restricted_before=args.get("restricted_field_digests", {}),
                restricted_after=_restricted_snapshot_digests(after, spec.volatile_fields),
                values_equal=_values_equal,
            )
            if drifted:
                raise BusinessMutationIndeterminate(
                    "convention update altered unmentioned fields: " + ", ".join(drifted[:6]),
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
            return BusinessToolResult(
                {"verified": True, "record_id": str(record_id), "entity": entity, "reference": reference, "effects": effects},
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
            readback_failure_message="convention update acknowledged; same-actor readback failed",
            readback_reconciliation=lambda _rs, _dr: {"entity": entity, "id": record_id},
        )


class ConventionStatusHandler:
    """Shared handler for reversible two-state status toggles."""

    def __init__(self, port: ConventionWritePort):
        self.port = port

    def execute(self, args: dict, *, context=None) -> BusinessToolResult:
        raise BusinessToolRequestError("toggle_record_status is a write proposal tool")

    def prepare(self, args: dict, *, context=None) -> BusinessMutationSpec:
        actor_id = self.port.verify_actor(context)
        entity = str(args.get("entity") or "").strip().strip("/")
        spec = self.port.status_specs().get(entity)
        cap = resolve_write_route_capability(self.port)
        if spec is None:
            dedicated_fn = getattr(self.port, "dedicated_tool_for", None)
            dedicated = dedicated_fn(entity, "status") if callable(dedicated_fn) else None
            if not dedicated:
                update_spec = self.port.update_specs().get(entity)
                if update_spec is not None and update_spec.resolve_field("status") is not None:
                    raise BusinessToolRequestError(
                        f"实体「{entity}」无独立两态状态接口，但其 status 字段可通过 propose_operation(\"update_record\", ...) 直接修改。"
                    )
            raise BusinessToolRequestError(cap.unsupported_status_message(entity, dedicated=dedicated))
        resolved = spec.resolve_state(str(args.get("status") or ""))
        if resolved is None:
            allowed = " / ".join(label for label, _ in spec.states)
            raise BusinessToolRequestError(
                f"实体「{entity}」仅支持两态切换：{allowed}（收到：{args.get('status')!r}）。"
            )
        after_label, target_code = resolved
        record = self.port.resolve_target(entity, str(args["target"]).strip(), spec=spec)
        record_id = record.get(spec.id_field)
        if record_id is None or record_id == "":
            raise BusinessToolRequestError("目标记录缺少唯一主键。")
        current_code = record.get(spec.status_field)
        before_label = spec.label_for_code(current_code)
        if before_label is None:
            raise BusinessToolRequestError(
                f"目标记录当前状态值（{current_code!r}）不在两态可逆范围内，拒绝通过两态开关修改。"
            )
        if before_label == after_label:
            raise BusinessMutationRefusedError(
                f"{spec.label}当前已是「{after_label}」状态，无需重复操作。",
                reason="already_in_target_state",
            )
        snapshot = _non_volatile_snapshot(record, spec.volatile_fields)
        restricted_digests = _restricted_snapshot_digests(record, spec.volatile_fields)
        disp_name = _record_display_name(record, spec.name_fields, spec.id_field)
        target_label = f"{disp_name}（{spec.label} #{record_id}）" if disp_name != str(record_id) else f"{spec.label} #{record_id}"
        diff = ProposalDiff.from_details(
            (target_label,),
            (
                preserved_detail(spec.label, disp_name),
                change_detail("状态", before_label, after_label),
                *(side_effect_detail("连带影响", note) for note in spec.side_effects if note),
            ),
        )
        change = RequestedEffect(
            entity, "state_change", entity, str(args["target"]).strip(), canonical({spec.status_field: after_label})
        )
        projection = EffectProjection(
            change,
            canonical([]),
            canonical(snapshot),
            canonical({}),
            ("record", "unrelated_field_preservation"),
            preserves_unmentioned=True,
        )
        private = {
            "actor": actor_id,
            "entity": entity,
            "record_id": record_id,
            "target_code": target_code,
            "after_label": after_label,
            "snapshot": snapshot,
            "restricted_field_digests": restricted_digests,
        }
        key = hashlib.sha256(canonical([entity, record_id, spec.status_field, target_code]).encode()).hexdigest()
        return BusinessMutationSpec(
            private,
            f"将{spec.label}「{disp_name}」状态设为{after_label}",
            diff.targets,
            details=diff.details(),
            reconcile_key=key,
            reconciliation={"entity": entity, "id": record_id, "operation": "toggle_record_status", "body_digest": key},
            effect_projection=projection,
        )

    def dispatch(self, args: dict, *, context=None) -> BusinessToolResult:
        entity = args["entity"]
        record_id = args["record_id"]

        def verify_actor():
            actor_id = self.port.verify_actor(context)
            if actor_id != args.get("actor"):
                raise BusinessToolIdentityError("prepared status toggle belongs to a different actor")
            spec = self.port.status_specs().get(entity)
            if spec is None:
                raise BusinessToolRequestError("two-state status spec is no longer available")
            return spec

        def pre_dispatch_reread(spec):
            current = self.port.read_record(entity, record_id)
            if not isinstance(current, dict):
                raise BusinessMutationRefusedError(
                    "target record is no longer readable before dispatch",
                    reason="precondition_changed",
                )
            current_snap = _non_volatile_snapshot(current, spec.volatile_fields)
            if verify_preservation_snapshot(
                args["snapshot"],
                current_snap,
                ignore=spec.volatile_fields,
                restricted_before=args.get("restricted_field_digests", {}),
                restricted_after=_restricted_snapshot_digests(current, spec.volatile_fields),
                values_equal=_values_equal,
            ):
                raise BusinessMutationRefusedError(
                    "current record changed after approval; prepare again",
                    reason="precondition_changed",
                )
            return current_snap

        def dispatch_once(spec, _current_snap):
            self.port.dispatch_status(spec, record_id, args["target_code"])

        def verify_readback(spec, current_snap, _dispatch_result, _uncertain):
            after = self.port.read_record(entity, record_id)
            if not isinstance(after, dict) or str(after.get(spec.id_field)) != str(record_id):
                raise BusinessMutationIndeterminate(
                    "status toggle readback missed target record",
                    phase="postcondition",
                    reconciliation={"entity": entity, "id": record_id},
                )
            if spec.label_for_code(after.get(spec.status_field)) != args["after_label"]:
                raise BusinessMutationIndeterminate(
                    "status toggle readback did not confirm target status",
                    phase="postcondition",
                    reconciliation={"entity": entity, "id": record_id},
                )
            ignore = frozenset(spec.volatile_fields) | {spec.status_field}
            drifted = verify_preservation_snapshot(
                current_snap,
                _non_volatile_snapshot(after, spec.volatile_fields),
                ignore=ignore,
                restricted_before=args.get("restricted_field_digests", {}),
                restricted_after=_restricted_snapshot_digests(after, spec.volatile_fields),
                values_equal=_values_equal,
            )
            if drifted:
                raise BusinessMutationIndeterminate(
                    "status toggle altered unmentioned fields: " + ", ".join(drifted[:6]),
                    phase="postcondition",
                    reconciliation={"entity": entity, "id": record_id, "unverified_effect": "unrelated_field_preservation"},
                )
            disp_name = _record_display_name(after, spec.name_fields, spec.id_field)
            reference = f"{disp_name}（ID={record_id}）" if disp_name and disp_name != str(record_id) else f"ID={record_id}"
            effects = [
                {"effect": "record", "verified": True, "id": record_id},
                {"effect": "unrelated_field_preservation", "verified": True, "id": record_id},
            ]
            return BusinessToolResult(
                {"verified": True, "record_id": str(record_id), "entity": entity, "reference": reference, "effects": effects},
                {"verified": True, "operation": "toggle_record_status", "effects": effects},
            )

        return execute_verified_handler_write(
            verify_actor=verify_actor,
            pre_dispatch_reread=pre_dispatch_reread,
            dispatch_once=dispatch_once,
            verify_readback=verify_readback,
            invalidate_reads=lambda: self.port.invalidate_reads(frozenset({entity})),
            allow_readback_recovery=True,
            use_verification_interval=False,
            readback_failure_message="status toggle acknowledged; same-actor readback failed",
            readback_reconciliation=lambda _rs, _dr: {"entity": entity, "id": record_id},
        )


def convention_tool_definitions(
    port: ConventionWritePort,
    *,
    scope: str,
    entity_example: str = "records",
) -> tuple[ToolDefinition, ...]:
    """Build bounded typed ``ToolDefinition`` entries for ``update_record`` and ``toggle_record_status``."""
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
                "description": "仅列出用户明确要求修改的字段及新值；未列出的字段程序自动按同账号现值原样保留。按分存储的金额字段请传带单位字符串（如 '25元' 或 '2500分'），按十分比存储的折扣字段传如 '8.5折'。",
                "items": {
                    "type": "object",
                    "properties": {
                        "field": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 80,
                            "description": "接口字段名或表单中文标签。",
                        },
                        "value": {
                            "anyOf": [
                                {"type": "string", "maxLength": 20000},
                                {"type": "integer"},
                                {"type": "number"},
                                {"type": "boolean"},
                                {"type": "null"},
                                {
                                    "type": "array",
                                    "maxItems": 50,
                                    "items": {"type": "string", "maxLength": 200},
                                },
                            ]
                        },
                    },
                    "required": ["field", "value"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["entity", "target", "changes"],
        "additionalProperties": False,
    }
    status_schema = {
        "type": "object",
        "properties": {
            "entity": {
                "type": "string",
                "minLength": 1,
                "maxLength": 120,
                "description": f"支持两态互逆状态切换的实体路径键（如 {entity_example}）。",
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
    update_handler = ConventionUpdateHandler(port)
    status_handler = ConventionStatusHandler(port)
    return (
        ToolDefinition(
            "update_record",
            "修改满足扁平对称约定的单条现有记录字段（同账号读取全记录→仅替换指定字段→批准后单次提交并全字段回读核验；不含明细行实体与密码字段）。",
            json.dumps(update_schema, ensure_ascii=False),
            "write",
            scope,
            ToolOperation("convention_record", "update"),
            update_handler,
            reference_inputs=("target",),
            effect_contract=ConventionWriteEffects("update_record", port),
            preserves_unmentioned=True,
        ),
        ToolDefinition(
            "toggle_record_status",
            "切换两态互逆状态开关（开启/关闭、启用/停用、上架/下架；批准后单次提交并全字段回读核验，不含多态审批流转）。",
            json.dumps(status_schema, ensure_ascii=False),
            "write",
            scope,
            ToolOperation("convention_record", "state_change"),
            status_handler,
            reference_inputs=("target",),
            effect_contract=ConventionWriteEffects("toggle_record_status", port),
            preserves_unmentioned=True,
        ),
    )


__all__ = [
    "CompanionWriteSpec",
    "ConventionFieldSpec",
    "ConventionStatusHandler",
    "ConventionUpdateHandler",
    "ConventionUpdateSpec",
    "ConventionWriteEffects",
    "ConventionWritePort",
    "TwoStateStatusSpec",
    "ValidationRuleSpec",
    "WRITE_PORT_OPTIONAL",
    "WriteRouteCapability",
    "collect_provenance_context",
    "convention_tool_definitions",
    "effect_value",
    "evaluate_update_companions",
    "evaluate_validation_rules",
    "extract_projected_field_value",
    "format_companion_details",
    "normalize_changes_argument",
    "normalize_create_arguments",
    "normalize_field_items",
    "normalize_update_arguments",
    "resolve_compiled_write_fallback",
    "resolve_spec_field",
    "resolve_write_route_capability",
    "run_companion_readback",
    "serialize_companion_specs",
    "validate_single_field_provenance",
    "write_capabilities_of",
]
