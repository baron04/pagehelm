"""Compiled record creation handler extracted verbatim from `compiled_writes.py`."""
from __future__ import annotations

import hashlib
import inspect
from typing import Callable

from .compiled_write_specs import (
    INHERENT_MASTER_ATTR_ANNOTATION,
    PAGE_DEFAULT_ANNOTATION,
    CompiledChildCollectionSpec,
    CompiledCreateSpec,
    CompiledWritePort,
    _check_explicit_bounds,
    _project_create_values,
    _record_display_name,
    _resolve_collection_from,
    _verify_collection_match,
    is_rejected_ui_sentinel,
)
from .convention_writes import (
    ConventionFieldSpec,
    _values_equal,
    collect_provenance_context,
    evaluate_validation_rules,
    format_companion_details,
    resolve_write_route_capability,
    run_companion_readback,
    serialize_companion_specs,
    validate_single_field_provenance,
    write_capabilities_of,
)
from .effects import EffectProjection, RequestedEffect, canonical
from .errors import (
    BusinessMutationIndeterminate,
    BusinessToolIdentityError,
    BusinessToolReferenceError,
    BusinessToolRequestError,
)
from .tools.contracts import BusinessMutationSpec, BusinessToolResult
from .write_pipeline import (
    ProposalDiff,
    create_detail,
    execute_verified_handler_write,
)


class CompiledCreateHandler:
    """Prepare / provenance-check / single-dispatch / readback handler for ``create_record``."""

    def __init__(self, port: CompiledWritePort):
        self.port = port

    def validate_intent_alignment(self, inputs: dict, texts: tuple[str, ...]) -> None:
        """Run optional adapter guard rejecting unrequested prerequisite/upstream creates."""
        align_fn = getattr(self.port, "check_create_intent_alignment", None)
        if callable(align_fn):
            entity = str(inputs.get("entity") or "").strip().strip("/")
            align_fn(entity, tuple(texts))

    def execute(self, args: dict, *, context=None) -> BusinessToolResult:
        raise BusinessToolRequestError("create_record is a write proposal tool")

    def _spec_for(self, entity: str) -> CompiledCreateSpec:
        create_fn = getattr(self.port, "create_specs", None)
        spec = create_fn().get(entity) if callable(create_fn) else None
        if spec is None:
            cap = resolve_write_route_capability(self.port)
            dedicated_fn = getattr(self.port, "dedicated_tool_for", None)
            dedicated = dedicated_fn(entity, "create") if callable(dedicated_fn) else None
            excluded_fn = getattr(self.port, "excluded_create_reason", None)
            excluded = excluded_fn(entity) if callable(excluded_fn) else ""
            raise BusinessToolRequestError(
                cap.unsupported_create_message(entity, dedicated=dedicated, excluded_reason=excluded)
            )
        return spec

    @staticmethod
    def _encode_field_batch(
        port: CompiledWritePort,
        root_spec: CompiledCreateSpec,
        target_spec,
        raw_items: list | tuple,
        *,
        actor_id: str,
        initial_resolved: dict[str, object],
        unsupported_msg_fn: Callable[[str], str],
        errors: list[str],
        ref_errors: list[BusinessToolReferenceError],
    ) -> tuple[list[tuple[int, ConventionFieldSpec, object, object, dict | None]], set[str], dict[str, object]]:
        seen_fields: set[str] = set()
        indexed_items: list[tuple[int, ConventionFieldSpec, object]] = []
        for idx, item in enumerate(raw_items or ()):
            raw_field = str(item.get("field") or "").strip()
            f_spec = target_spec.resolve_field(raw_field)
            if f_spec is None:
                errors.append(unsupported_msg_fn(raw_field))
                continue
            if f_spec.name in seen_fields:
                errors.append(f"字段「{f_spec.name}」在同一次新建中重复出现。")
                continue
            seen_fields.add(f_spec.name)
            raw_val = item.get("value")
            if raw_val is None or raw_val == "":
                if f_spec.required:
                    shown = f"{f_spec.label}（{f_spec.name}）" if f_spec.label else f_spec.name
                    errors.append(f"新建{target_spec.label}必填字段「{shown}」不能为空或 null，请向用户确认后再提交。")
                continue
            indexed_items.append((idx, f_spec, raw_val))

        encode_create_fn = getattr(port, "encode_create_field", None)
        accepts_resolved = False
        if callable(encode_create_fn):
            try:
                sig = inspect.signature(encode_create_fn)
                accepts_resolved = "resolved_fields" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except (ValueError, TypeError):
                accepts_resolved = False

        resolved_fields = dict(initial_resolved)

        def _encode_one(f_spec: ConventionFieldSpec, raw_val: object):
            if callable(encode_create_fn):
                if accepts_resolved:
                    return encode_create_fn(
                        root_spec,
                        f_spec,
                        raw_val,
                        actor_id=actor_id,
                        resolved_fields=dict(resolved_fields),
                    )
                return encode_create_fn(root_spec, f_spec, raw_val, actor_id=actor_id)
            api_val, _old, disp, binding = port.encode_field(root_spec, f_spec, raw_val, {})
            return api_val, disp, binding

        resolved_entries: list[tuple[int, ConventionFieldSpec, object, object, dict | None]] = []
        deferred: list[tuple[int, ConventionFieldSpec, object]] = []
        for pos, (idx, f_spec, raw_val) in enumerate(indexed_items):
            try:
                api_val, disp, binding = _encode_one(f_spec, raw_val)
                _check_explicit_bounds(f_spec, api_val)
            except BusinessToolReferenceError as exc:
                if f_spec.reference_entity and pos + 1 < len(indexed_items):
                    deferred.append((idx, f_spec, raw_val))
                else:
                    ref_errors.append(exc)
                continue
            except BusinessToolRequestError as exc:
                if f_spec.reference_entity and pos + 1 < len(indexed_items):
                    deferred.append((idx, f_spec, raw_val))
                else:
                    errors.append(str(exc))
                continue
            resolved_fields[f_spec.name] = api_val
            resolved_entries.append((idx, f_spec, api_val, disp, binding))

        while deferred:
            progress = False
            next_deferred: list[tuple[int, ConventionFieldSpec, object]] = []
            for idx, f_spec, raw_val in deferred:
                try:
                    api_val, disp, binding = _encode_one(f_spec, raw_val)
                    _check_explicit_bounds(f_spec, api_val)
                except (BusinessToolRequestError, BusinessToolReferenceError):
                    next_deferred.append((idx, f_spec, raw_val))
                    continue
                resolved_fields[f_spec.name] = api_val
                resolved_entries.append((idx, f_spec, api_val, disp, binding))
                progress = True
            if not progress:
                for _idx, f_spec, raw_val in next_deferred:
                    try:
                        api_val, _d, _b = _encode_one(f_spec, raw_val)
                        _check_explicit_bounds(f_spec, api_val)
                    except BusinessToolReferenceError as exc:
                        ref_errors.append(exc)
                    except BusinessToolRequestError as exc:
                        errors.append(str(exc))
                break
            deferred = next_deferred
        return sorted(resolved_entries, key=lambda entry: entry[0]), seen_fields, resolved_fields

    def _apply_defaults(
        self,
        root_spec: CompiledCreateSpec,
        target_spec,
        *,
        seen_fields: set[str],
        visible_fields: frozenset[str] | None,
        actor_id: str,
        payload: dict[str, object],
        expected: dict[str, object],
        bindings: list[dict],
        details: list,
        detail_prefix: str = "",
        derived_key_prefix: str = "",
        derived_defaults: dict[str, object] | None = None,
    ) -> None:
        encode_default_fn = getattr(self.port, "encode_create_default", None)
        for d_spec in getattr(target_spec, "defaults", ()) or ():
            if d_spec.field in seen_fields or d_spec.field in payload:
                continue
            if visible_fields is not None and d_spec.field not in visible_fields:
                continue
            f_spec = target_spec.resolve_field(d_spec.field)
            if f_spec is None:
                continue
            zero_lbl: str | None = None
            if f_spec.enum_type and not f_spec.reference_entity and str(d_spec.value).strip() == "0":
                if d_spec.display and str(d_spec.display).strip() not in {"", "0"}:
                    zero_lbl = str(d_spec.display).strip()
                else:
                    tokens_fn = getattr(self.port, "enum_provenance_tokens", None)
                    if callable(tokens_fn):
                        toks = [str(t).strip() for t in (tokens_fn(f_spec, 0) or ()) if str(t).strip() and str(t).strip() != "0"]
                        if toks:
                            zero_lbl = toks[0]
            if d_spec.kind != "actor" and is_rejected_ui_sentinel(
                d_spec.value,
                is_fk=bool(f_spec.reference_entity),
                is_enum=bool(f_spec.enum_type),
                enum_zero_label=zero_lbl,
                is_hierarchy_parent=f_spec.is_hierarchy_parent,
            ):
                continue
            if callable(encode_default_fn):
                api_val, disp, binding = encode_default_fn(root_spec, f_spec, d_spec, actor_id=actor_id)
            elif d_spec.kind == "actor":
                api_val = int(actor_id) if str(actor_id).isdigit() else actor_id
                disp = str(d_spec.display or f"当前账号({actor_id})")
                binding = None
            else:
                api_val, _old, disp, binding = self.port.encode_field(root_spec, f_spec, d_spec.value, {})
            if api_val is None or api_val == "":
                continue
            if api_val == [] and d_spec.display:
                disp = d_spec.display
            payload[f_spec.name] = api_val
            expected[f_spec.name] = api_val
            if binding is not None:
                bindings.append(binding)
            annotated = f"{disp}{PAGE_DEFAULT_ANNOTATION}"
            shown_label = f"{f_spec.label}（{f_spec.name}）" if f_spec.label else f_spec.name
            if detail_prefix:
                shown_label = f"{detail_prefix}.{shown_label}"
            if derived_defaults is not None:
                dkey = f"{derived_key_prefix}.{f_spec.name}" if derived_key_prefix else f_spec.name
                derived_defaults[dkey] = annotated
            details.append(create_detail(shown_label, annotated))

    def _prepare_child_level(
        self,
        root_spec: CompiledCreateSpec,
        collections: tuple[CompiledChildCollectionSpec, ...],
        raw_lines: list[dict],
        *,
        actor_id: str,
        parent_resolved: dict[str, object],
        bindings: list[dict],
        details: list,
        derived_defaults: dict[str, object],
        errors: list[str],
        ref_errors: list[BusinessToolReferenceError],
        depth: int,
        prefix_base: str = "",
    ) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
        grouped_raw: dict[str, list[dict]] = {c.name: [] for c in collections}
        for line in raw_lines:
            if not isinstance(line, dict):
                errors.append("lines 元素必须为对象。")
                continue
            raw_col = line.get("collection")
            col_spec = _resolve_collection_from(collections, raw_col)
            if col_spec is None:
                avail = "、".join(f"{c.name}({c.label})" if c.label else c.name for c in collections)
                errors.append(f"新建{root_spec.label}未识别明细集合「{raw_col or ''}」（支持：{avail}）。")
                continue
            grouped_raw[col_spec.name].append(line)

        payload_cols: dict[str, list[dict]] = {}
        expected_cols: dict[str, list[dict]] = {}
        derive_inherent_fn = getattr(self.port, "derive_child_inherent_fields", None)

        for col_spec in collections:
            lines_for_col = grouped_raw[col_spec.name]
            if len(lines_for_col) < col_spec.min_items:
                errors.append(f"新建{root_spec.label}的「{col_spec.label}」至少需要 {col_spec.min_items} 条明细行，请补充 lines 参数。")
                continue
            if not lines_for_col:
                continue
            built_rows: list[dict] = []
            exp_rows: list[dict] = []
            col_supported = "、".join(f"{f.name}({f.label})" if f.label else f.name for f in col_spec.fields[:20])
            for idx, line in enumerate(lines_for_col):
                line_prefix = f"{prefix_base}{col_spec.label}#{idx + 1}"
                line_fields = list(line.get("fields") or ())
                if not line_fields:
                    errors.append(f"{line_prefix} 缺少 fields 明细字段。")
                    continue
                entries, seen_line, _res_map = self._encode_field_batch(
                    self.port,
                    root_spec,
                    col_spec,
                    line_fields,
                    actor_id=actor_id,
                    initial_resolved=parent_resolved,
                    unsupported_msg_fn=lambda rf, cs=col_spec, sup=col_supported: f"明细「{cs.label}」不支持字段「{rf}」（支持：{sup}）。",
                    errors=errors,
                    ref_errors=ref_errors,
                )
                line_payload: dict[str, object] = {}
                line_exp: dict[str, object] = {}
                line_bindings: list[dict] = []
                for _i, f_spec, api_val, disp, b in entries:
                    line_payload[f_spec.name] = api_val
                    line_exp[f_spec.name] = api_val
                    if b is not None:
                        line_bindings.append(b)
                        bindings.append(b)
                    shown = f"{f_spec.label}（{f_spec.name}）" if f_spec.label else f_spec.name
                    details.append(create_detail(f"{line_prefix}.{shown}", str(disp)))

                if callable(derive_inherent_fn) and not errors and not ref_errors:
                    for df_name, d_api_val, d_disp, d_binding in derive_inherent_fn(
                        root_spec, col_spec, dict(line_payload), list(line_bindings), actor_id=actor_id
                    ) or ():
                        if df_name in seen_line or df_name in line_payload or d_api_val is None or d_api_val == "":
                            continue
                        df_spec = col_spec.resolve_field(df_name)
                        if df_spec is None:
                            continue
                        line_payload[df_spec.name] = d_api_val
                        line_exp[df_spec.name] = d_api_val
                        if d_binding is not None:
                            bindings.append(d_binding)
                        shown = f"{df_spec.label}（{df_spec.name}）" if df_spec.label else df_spec.name
                        details.append(create_detail(f"{line_prefix}.{shown}", f"{d_disp}{INHERENT_MASTER_ATTR_ANNOTATION}"))
                        derived_defaults[f"{col_spec.name}[{idx}].{df_spec.name}"] = f"{d_disp}{INHERENT_MASTER_ATTR_ANNOTATION}"

                self._apply_defaults(
                    root_spec,
                    col_spec,
                    seen_fields=seen_line,
                    visible_fields=None,
                    actor_id=actor_id,
                    payload=line_payload,
                    expected=line_exp,
                    bindings=bindings,
                    details=details,
                    detail_prefix=line_prefix,
                    derived_key_prefix=f"{col_spec.name}[{idx}]",
                    derived_defaults=derived_defaults,
                )

                col_default_map = col_spec.default_map()
                missing_line = []
                for f_spec in col_spec.fields:
                    is_req = f_spec.required or f_spec.name in col_spec.required_on_add
                    if not is_req or f_spec.name in line_payload or f_spec.name in seen_line or f_spec.name in col_spec.server_computed_fields:
                        continue
                    lbl = f"{f_spec.label}（{f_spec.name}）" if f_spec.label else f_spec.name
                    hint = "（页面为占位值，不静默代填）" if f_spec.name in col_default_map else ""
                    missing_line.append(lbl + hint)
                if missing_line:
                    errors.append(f"{line_prefix} 缺少必填字段：{'、'.join(missing_line)}。")

                raw_subs = list(line.get("sublines") or ())
                if raw_subs:
                    if depth >= 2 or not col_spec.subcollections:
                        errors.append(f"{line_prefix} 不支持更深层级的 sublines 子表。")
                    else:
                        sub_p, sub_e = self._prepare_child_level(
                            root_spec,
                            col_spec.subcollections,
                            raw_subs,
                            actor_id=actor_id,
                            parent_resolved={**parent_resolved, **line_payload},
                            bindings=bindings,
                            details=details,
                            derived_defaults=derived_defaults,
                            errors=errors,
                            ref_errors=ref_errors,
                            depth=depth + 1,
                            prefix_base=f"{line_prefix}.",
                        )
                        line_payload.update(sub_p)
                        line_exp.update(sub_e)
                elif col_spec.subcollections:
                    for sub in col_spec.subcollections:
                        if sub.min_items > 0:
                            errors.append(f"{line_prefix}.{sub.label} 至少需要 {sub.min_items} 条二级明细。")
                built_rows.append(line_payload)
                exp_rows.append(line_exp)
            payload_cols[col_spec.name] = built_rows
            expected_cols[col_spec.name] = exp_rows
        return payload_cols, expected_cols

    def prepare(self, args: dict, *, context=None) -> BusinessMutationSpec:
        actor_id = self.port.verify_actor(context)
        entity = str(args.get("entity") or "").strip().strip("/")
        spec = self._spec_for(entity)
        cap = resolve_write_route_capability(self.port)
        raw_fields = list(args.get("fields") or ())
        raw_lines = list(args.get("lines") or ())
        if raw_lines and not spec.collections:
            raise BusinessToolRequestError(f"实体「{entity}」为平铺实体，不支持传 lines 明细子行参数。")
        if not raw_fields and not raw_lines:
            raise BusinessToolRequestError("fields 与 lines 不能同时为空，请提供新建记录所需的字段值。")

        payload: dict[str, object] = {}
        expected_created: dict[str, object] = {}
        bindings: list[dict] = []
        details = []
        default_lookup = spec.default_map()
        errors: list[str] = []
        ref_errors: list[BusinessToolReferenceError] = []

        supported = "、".join(f"{f.label}（{f.name}）" if f.label else f.name for f in spec.fields[:25])
        resolved_entries, seen_fields, _resolved_fields = self._encode_field_batch(
            self.port,
            spec,
            spec,
            raw_fields,
            actor_id=actor_id,
            initial_resolved={},
            unsupported_msg_fn=lambda rf: (
                f"实体「{entity}」不支持在新建时传入字段「{rf}」（支持字段：{supported}）；"
                f"如需其他表单专属字段，请{cap.form_fallback_phrase()}。"
            ),
            errors=errors,
            ref_errors=ref_errors,
        )

        for _idx, f_spec, api_val, disp, binding in resolved_entries:
            payload[f_spec.name] = api_val
            expected_created[f_spec.name] = api_val
            if binding is not None:
                bindings.append(binding)
            shown_label = f"{f_spec.label}（{f_spec.name}）" if f_spec.label else f_spec.name
            details.append(create_detail(shown_label, str(disp)))

        visible_fields: frozenset[str] | None = None
        visible_fields_fn = getattr(self.port, "visible_create_fields", None)
        if callable(visible_fields_fn) and not errors and not ref_errors:
            try:
                vis_raw = visible_fields_fn(spec, dict(payload), actor_id=actor_id)
                if vis_raw is not None:
                    visible_fields = frozenset(vis_raw)
            except BusinessToolRequestError as exc:
                errors.append(str(exc))
        if visible_fields is not None:
            for _idx, f_spec, _api_val, _disp, _binding in resolved_entries:
                if f_spec.name not in visible_fields:
                    lbl = f"{f_spec.label}（{f_spec.name}）" if f_spec.label else f_spec.name
                    errors.append(f"新建{spec.label}当前状态下字段「{lbl}」未开启显示，不能提交该字段。")

        # Apply static D1/D2 defaults ONLY for omitted fields and always surface with （页面默认值）
        derived_defaults: dict[str, object] = {}
        self._apply_defaults(
            spec,
            spec,
            seen_fields=seen_fields,
            visible_fields=visible_fields,
            actor_id=actor_id,
            payload=payload,
            expected=expected_created,
            bindings=bindings,
            details=details,
            derived_defaults=derived_defaults,
        )

        # Fail closed when required fields (or conditional required form rules) remain missing
        missing: list[str] = []
        for f_spec in spec.fields:
            if not f_spec.required or f_spec.name in payload or f_spec.name in seen_fields or f_spec.name in spec.server_computed_fields:
                continue
            lbl = f"{f_spec.label}（{f_spec.name}）" if f_spec.label else f_spec.name
            hint = "（页面为占位值，不静默代填）" if f_spec.name in default_lookup else ""
            missing.append(lbl + hint)
        if spec.conditional_required_fn is not None and not errors and not ref_errors:
            for req_field, reason in spec.conditional_required_fn(payload):
                if payload.get(req_field) in (None, ""):
                    missing.append(reason)
        if missing:
            errors.append(f"新建{spec.label}还缺少以下必填信息，请先向用户确认：{'、'.join(missing)}。")

        expected_collections: dict[str, list[dict]] = {}
        if spec.collections:
            col_payloads, col_expected = self._prepare_child_level(
                spec,
                spec.collections,
                raw_lines,
                actor_id=actor_id,
                parent_resolved=dict(payload),
                bindings=bindings,
                details=details,
                derived_defaults=derived_defaults,
                errors=errors,
                ref_errors=ref_errors,
                depth=1,
            )
            payload.update(col_payloads)
            expected_collections = col_expected

        validate_create_fn = getattr(self.port, "validate_create_payload", None)
        if callable(validate_create_fn) and not errors and not ref_errors:
            try:
                validate_create_fn(spec, payload, bindings=bindings, actor_id=actor_id)
            except BusinessToolRequestError as exc:
                errors.append(str(exc))

        if spec.validation_rules:
            errors.extend(evaluate_validation_rules(spec.validation_rules, payload, spec.resolve_field))

        if not errors and len(ref_errors) == 1:
            raise ref_errors[0]
        combined_errors = list(dict.fromkeys([*errors, *(str(e) for e in ref_errors)]))
        if combined_errors:
            raise BusinessToolRequestError("；".join(combined_errors))

        details.extend(format_companion_details(spec.side_effects))
        diff = ProposalDiff.from_details((f"新建{spec.label}",), details)
        change = RequestedEffect(
            entity,
            "create",
            "",
            "",
            canonical(_project_create_values(spec, raw_fields, raw_lines)),
        )
        projection = EffectProjection(
            change,
            canonical(bindings),
            canonical({}),
            canonical(derived_defaults),
            ("record",),
            preserves_unmentioned=False,
        )
        key = hashlib.sha256(canonical([entity, "create", payload]).encode()).hexdigest()
        private = {
            "actor": actor_id,
            "entity": entity,
            "payload": payload,
            "expected": expected_created,
            "expected_collections": expected_collections,
            "bindings": bindings,
            "side_effects": serialize_companion_specs(spec.side_effects),
        }
        return BusinessMutationSpec(
            private,
            f"新建{spec.label}",
            diff.targets,
            details=diff.details(),
            reconcile_key=key,
            reconciliation={"entity": entity, "operation": "create_record", "body_digest": key},
            effect_projection=projection,
        )

    def _validate_lines_provenance(
        self,
        collections: tuple[CompiledChildCollectionSpec, ...],
        raw_lines: list | tuple,
        *,
        texts: tuple[str, ...],
        prompt: str,
        joined_words: str,
        ledger,
        receipt_vals: tuple[str, ...],
        existing_values: dict[str, tuple[str, ...]] | None,
        enum_tokens_fn,
        reference_variants_fn=None,
        prov_errors: list[str],
        depth: int = 1,
    ) -> None:
        for line in raw_lines or ():
            if not isinstance(line, dict):
                continue
            col_spec = _resolve_collection_from(collections, line.get("collection"))
            if col_spec is None:
                continue
            for item in line.get("fields") or ():
                f_spec = col_spec.resolve_field(str(item.get("field") or "").strip())
                if f_spec is None:
                    continue
                try:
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
                        allow_existing_candidates=False,
                        allow_fk_candidates=bool(f_spec.reference_entity),
                        enum_tokens_fn=enum_tokens_fn,
                        reference_variants_fn=reference_variants_fn,
                    )
                except BusinessToolRequestError as exc:
                    prov_errors.append(str(exc))
            if depth == 1 and col_spec.subcollections and line.get("sublines"):
                self._validate_lines_provenance(
                    col_spec.subcollections,
                    line.get("sublines") or (),
                    texts=texts,
                    prompt=prompt,
                    joined_words=joined_words,
                    ledger=ledger,
                    receipt_vals=receipt_vals,
                    existing_values=existing_values,
                    enum_tokens_fn=enum_tokens_fn,
                    reference_variants_fn=reference_variants_fn,
                    prov_errors=prov_errors,
                    depth=2,
                )

    def validate_provenance(
        self,
        inputs: dict,
        texts: tuple[str, ...],
        proposal: BusinessMutationProposal,
        *,
        existing_values: dict[str, tuple[str, ...]] | None = None,
    ) -> None:
        """Verify user-supplied create inputs without borrowing scalar fields from other records."""
        if proposal.effect_projection is None:
            return
        entity = str(inputs.get("entity") or "").strip().strip("/")
        create_fn = getattr(self.port, "create_specs", None)
        spec = create_fn().get(entity) if callable(create_fn) else None
        if spec is None:
            return
        prompt = texts[-1] if texts else ""
        joined_words = "\n".join(texts)
        ledger, receipt_vals = collect_provenance_context(existing_values)

        actor_tokens_fn = getattr(self.port, "actor_provenance_tokens", None)
        actor_entities_fn = getattr(self.port, "actor_reference_entities", None)
        if callable(actor_tokens_fn):
            actor_tokens = tuple(str(t).strip() for t in (actor_tokens_fn() or ()) if str(t).strip())
            if actor_tokens:
                actor_ents = set(actor_entities_fn() or ()) if callable(actor_entities_fn) else set()
                for d_spec in spec.defaults:
                    if d_spec.kind == "actor":
                        df = spec.resolve_field(d_spec.field)
                        if df is not None and df.reference_entity:
                            actor_ents.add(df.reference_entity)
                if actor_ents:
                    ledger.add_candidates([(ent, tok) for ent in sorted(actor_ents) for tok in actor_tokens])

        anchor_dates_fn = getattr(self.port, "session_anchor_dates", None)
        if callable(anchor_dates_fn):
            extra_dates = tuple(str(d).strip() for d in (anchor_dates_fn() or ()) if str(d).strip())
            if extra_dates:
                receipt_vals = tuple(dict.fromkeys([*receipt_vals, *extra_dates]))

        enum_tokens_fn = getattr(self.port, "enum_provenance_tokens", None)
        ref_variants_fn = (
            getattr(self.port, "reference_provenance_variants", None)
            if "reference_variants" in write_capabilities_of(self.port)
            else None
        )
        prov_errors: list[str] = []
        for item in inputs.get("fields") or ():
            f_spec = spec.resolve_field(str(item.get("field") or "").strip())
            if f_spec is None:
                continue
            try:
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
                    allow_existing_candidates=False,
                    allow_fk_candidates=bool(f_spec.reference_entity),
                    enum_tokens_fn=enum_tokens_fn,
                    reference_variants_fn=ref_variants_fn,
                )
            except BusinessToolRequestError as exc:
                prov_errors.append(str(exc))
        if spec.collections and inputs.get("lines"):
            self._validate_lines_provenance(
                spec.collections,
                inputs.get("lines") or (),
                texts=texts,
                prompt=prompt,
                joined_words=joined_words,
                ledger=ledger,
                receipt_vals=receipt_vals,
                existing_values=existing_values,
                enum_tokens_fn=enum_tokens_fn,
                reference_variants_fn=ref_variants_fn,
                prov_errors=prov_errors,
                depth=1,
            )
        if prov_errors:
            raise BusinessToolRequestError("；".join(dict.fromkeys(prov_errors)))

    def dispatch(self, args: dict, *, context=None) -> BusinessToolResult:
        entity = args["entity"]

        def verify_actor():
            actor_id = self.port.verify_actor(context)
            if actor_id != args.get("actor"):
                raise BusinessToolIdentityError("prepared compiled create belongs to a different actor")
            spec = self._spec_for(entity)
            return actor_id, spec

        def pre_dispatch_reread(actor_state):
            actor_id, _spec = actor_state
            self.port.recheck_bindings(args.get("bindings") or [], actor_id=actor_id)
            return None

        def dispatch_once(actor_state, _reread):
            _actor_id, spec = actor_state
            return self.port.dispatch_create(spec, args["payload"])

        def verify_readback(actor_state, _reread, dispatch_result, _uncertain):
            _actor_id, spec = actor_state
            created_id = dispatch_result
            if created_id is None or created_id == "":
                raise BusinessMutationIndeterminate(
                    "compiled create dispatch did not return a record id",
                    phase="postcondition",
                    reconciliation={"entity": entity},
                )
            read_created_fn = getattr(self.port, "read_created_record", None)
            after = (
                read_created_fn(spec, created_id, args["payload"])
                if callable(read_created_fn)
                else self.port.read_record(entity, created_id)
            )
            if not isinstance(after, dict):
                raise BusinessMutationIndeterminate(
                    "compiled create readback returned no record",
                    phase="postcondition",
                    reconciliation={"entity": entity, "id": created_id},
                )
            field_kinds = {f.name: f.kind for f in spec.fields}
            spec_fields = {f.name: f for f in spec.fields}
            match_fn = getattr(self.port, "matches_readback_value", None)
            ignored = spec.server_computed_fields | spec.write_only_fields
            for key, expected_val in (args.get("expected") or {}).items():
                if key in ignored:
                    continue
                matched = (
                    match_fn(spec, spec_fields[key], after.get(key), expected_val)
                    if callable(match_fn) and key in spec_fields
                    else _values_equal(after.get(key), expected_val, kind=field_kinds.get(key, ""))
                )
                if not matched:
                    raise BusinessMutationIndeterminate(
                        f"compiled create readback did not confirm field {key}",
                        phase="postcondition",
                        reconciliation={"entity": entity, "id": created_id, "field": key},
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
                        op_label="compiled create",
                    )
            disp_name = _record_display_name(after, spec.name_fields, spec.id_field)
            reference = f"{disp_name}（ID={created_id}）" if disp_name and disp_name != str(created_id) else f"ID={created_id}"
            effects = [{"effect": "record", "verified": True, "id": created_id}]
            effects.extend(
                run_companion_readback(
                    self.port,
                    spec,
                    created_id,
                    args["payload"],
                    before_record=None,
                    after_record=after,
                    side_effects=args.get("side_effects") or (),
                )
            )
            return BusinessToolResult(
                {"verified": True, "record_id": str(created_id), "entity": entity, "reference": reference, "effects": effects},
                {"verified": True, "operation": "create_record", "effects": effects},
            )

        return execute_verified_handler_write(
            verify_actor=verify_actor,
            pre_dispatch_reread=pre_dispatch_reread,
            dispatch_once=dispatch_once,
            verify_readback=verify_readback,
            invalidate_reads=lambda: self.port.invalidate_reads(frozenset({entity})),
            allow_readback_recovery=False,
            use_verification_interval=False,
            readback_failure_message="compiled create acknowledged; same-actor readback failed",
            readback_reconciliation=lambda _rs, dr: {"entity": entity, "id": dr},
        )
