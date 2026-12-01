"""Specs, protocol, effect contracts, and shared helpers extracted verbatim from `compiled_writes.py`."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import re
from typing import Any, Callable, Literal, Protocol

from ..execution.submit_contract import same_value, scalar_text
from .convention_writes import (
    CompanionWriteSpec,
    ConventionFieldSpec,
    ConventionUpdateSpec,
    TwoStateStatusSpec,
    ValidationRuleSpec,
    _values_equal,
    effect_value as _effect_value,
    resolve_spec_field,
)
from .effects import EffectProjection, RequestedEffect, canonical
from .errors import (
    BusinessMutationIndeterminate,
    BusinessToolRequestError,
)
from .write_pipeline import DEFAULT_SECRET_FIELD_PATTERN


PAGE_DEFAULT_ANNOTATION = "（页面默认值）"
INHERENT_MASTER_ATTR_ANNOTATION = "（主数据属性）"
DefaultValueKind = Literal["actor", "literal"]
_SECRET_FIELD = DEFAULT_SECRET_FIELD_PATTERN
_INDEX_MATCH = re.compile(r"^(?:#|第\s*)(\d+)(?:\s*[行条项])?$")
_CANDIDATE_ID_SUFFIX = re.compile(
    r"^(.+?)\s*[（(](?:[A-Za-z][A-Za-z0-9_]*Id\s*[=：:]|ID\s*[=：:]|id\s*[=：:]|编号\s*[=：:]?|#)\s*([^）)]+)\s*[）)]$"
)


_PLACEHOLDER_ENUM_ZERO_LABELS = frozenset({
    "未知", "无", "未选择", "未设置", "未指定", "未定",
    "默认", "请选择", "空", "不详",
    "unknown", "none", "unset", "unselected", "default", "null", "n/a",
})


def is_placeholder_enum_label(label: str | None) -> bool:
    if label is None:
        return True
    cleaned = str(label).strip().casefold()
    if not cleaned:
        return True
    return cleaned in _PLACEHOLDER_ENUM_ZERO_LABELS or cleaned.startswith(("未知", "未选择", "未设置", "未定", "请选择"))


def is_rejected_ui_sentinel(
    value: object,
    *,
    is_fk: bool = False,
    is_enum: bool = False,
    enum_zero_label: str | None = None,
    is_fk_or_enum: bool = False,
    is_hierarchy_parent: bool = False,
) -> bool:
    """Return True when a UI/schema initial value is a sentinel that must never fill silently."""
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    eff_fk = bool(is_fk or (is_fk_or_enum and not is_enum))
    if isinstance(value, str):
        cleaned = value.strip().casefold()
        if cleaned in {"", "undefined", "null", "nan"}:
            return True
        if cleaned == "-1" and (eff_fk or is_enum or is_fk_or_enum or is_hierarchy_parent):
            return True
        if cleaned == "0":
            if eff_fk or is_hierarchy_parent:
                return True
            if is_enum:
                return is_placeholder_enum_label(enum_zero_label)
        return False
    if not isinstance(value, bool) and isinstance(value, (int, float)):
        if value == -1 and (eff_fk or is_enum or is_fk_or_enum or is_hierarchy_parent):
            return True
        if value == 0:
            if eff_fk or is_hierarchy_parent:
                return True
            if is_enum:
                return is_placeholder_enum_label(enum_zero_label)
    return False


def _resolve_field_from(fields: tuple[ConventionFieldSpec, ...], token: str) -> ConventionFieldSpec | None:
    return resolve_spec_field(fields, token)


def _record_display_name(record: dict, name_fields: tuple[str, ...], id_field: str) -> str:
    for key in name_fields:
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return str(record.get(id_field, ""))


def _violates_optional_bounds(f_spec: ConventionFieldSpec, val: object) -> bool:
    if val is None or isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        if f_spec.minimum is not None and val < f_spec.minimum:
            return True
        if f_spec.maximum is not None and val > f_spec.maximum:
            return True
    if isinstance(val, str):
        if f_spec.min_length is not None and len(val) < f_spec.min_length:
            return True
        if f_spec.max_length is not None and len(val) > f_spec.max_length:
            return True
    return False


def _check_explicit_bounds(f_spec: ConventionFieldSpec, api_val: object) -> None:
    label = f_spec.label or f_spec.name
    if isinstance(api_val, (int, float)) and not isinstance(api_val, bool):
        if f_spec.minimum is not None and api_val < f_spec.minimum:
            raise BusinessToolRequestError(f"字段「{label}」不能小于 {f_spec.minimum}。")
        if f_spec.maximum is not None and api_val > f_spec.maximum:
            raise BusinessToolRequestError(f"字段「{label}」不能大于 {f_spec.maximum}。")
    if isinstance(api_val, str):
        if f_spec.min_length is not None and len(api_val) < f_spec.min_length:
            raise BusinessToolRequestError(f"字段「{label}」长度不能少于 {f_spec.min_length}。")
        if f_spec.max_length is not None and len(api_val) > f_spec.max_length:
            raise BusinessToolRequestError(f"字段「{label}」长度超过上限 {f_spec.max_length}。")


def _strip_secrets_deep(obj: object) -> object:
    if isinstance(obj, dict):
        return {
            k: _strip_secrets_deep(v)
            for k, v in obj.items()
            if isinstance(k, str) and not _SECRET_FIELD.search(k)
        }
    if isinstance(obj, list):
        return [_strip_secrets_deep(item) for item in obj]
    return obj


@dataclass(frozen=True, slots=True)
class CompiledFieldDefault:
    """Explicit create-form default surfaced on the visible approval card."""

    field: str
    kind: DefaultValueKind
    value: object = None
    display: str = ""


def _resolve_collection_from(
    collections: tuple["CompiledChildCollectionSpec", ...],
    token: str | None,
) -> "CompiledChildCollectionSpec | None":
    if token is None or not str(token).strip():
        return collections[0] if len(collections) == 1 else None
    cleaned = str(token).strip().casefold()
    for col in collections:
        if col.name.casefold() == cleaned or (col.label and col.label.strip().casefold() == cleaned):
            return col
    return None


@dataclass(frozen=True, slots=True)
class CompiledCreateSpec:
    """Compiled flat or 1–2 level master-detail creation contract with D1–D3 default rules."""

    entity: str
    label: str
    fields: tuple[ConventionFieldSpec, ...]
    defaults: tuple[CompiledFieldDefault, ...] = ()
    collections: tuple["CompiledChildCollectionSpec", ...] = ()
    id_field: str = "id"
    name_fields: tuple[str, ...] = ("name",)
    server_computed_fields: frozenset[str] = frozenset()
    write_only_fields: frozenset[str] = frozenset()
    conditional_required_fn: Callable[[dict], tuple[tuple[str, str], ...]] | None = None
    side_effects: tuple[CompanionWriteSpec | str, ...] = ()
    validation_rules: tuple[ValidationRuleSpec, ...] = ()

    def __post_init__(self) -> None:
        if not self.entity or (not self.fields and not self.collections):
            raise ValueError("compiled create spec requires entity and fields or collections")
        names = [f.name for f in self.fields]
        if len(set(names)) != len(names):
            raise ValueError(f"duplicate field in compiled create spec: {self.entity}")

    def resolve_field(self, token: str) -> ConventionFieldSpec | None:
        return _resolve_field_from(self.fields, token)

    def resolve_collection(self, token: str | None) -> "CompiledChildCollectionSpec | None":
        return _resolve_collection_from(self.collections, token)

    def default_map(self) -> dict[str, CompiledFieldDefault]:
        return {d.field: d for d in self.defaults}


@dataclass(frozen=True, slots=True)
class CompiledChildCollectionSpec:
    """One 1st- or 2nd-level child line schema within an aggregate-root create/update."""

    name: str
    label: str
    fields: tuple[ConventionFieldSpec, ...]
    id_field: str = "id"
    name_fields: tuple[str, ...] = ("name",)
    min_items: int = 0
    required_on_add: tuple[str, ...] = ()
    server_computed_fields: frozenset[str] = frozenset()
    allow_add: bool = True
    allow_remove: bool = True
    subcollections: tuple["CompiledChildCollectionSpec", ...] = ()
    volatile_fields: frozenset[str] = frozenset()
    defaults: tuple[CompiledFieldDefault, ...] = ()

    def resolve_field(self, token: str) -> ConventionFieldSpec | None:
        return _resolve_field_from(self.fields, token)

    def default_map(self) -> dict[str, CompiledFieldDefault]:
        return {d.field: d for d in self.defaults}

    def resolve_subcollection(self, token: str | None) -> "CompiledChildCollectionSpec | None":
        return _resolve_collection_from(self.subcollections, token)


@dataclass(frozen=True, slots=True)
class CompiledAggregateUpdateSpec:
    """Master-detail aggregate-root update contract supporting 1–2 levels of child lines."""

    entity: str
    label: str
    fields: tuple[ConventionFieldSpec, ...]
    collections: tuple[CompiledChildCollectionSpec, ...]
    id_field: str = "id"
    name_fields: tuple[str, ...] = ("name",)
    volatile_fields: frozenset[str] = frozenset()
    server_computed_fields: frozenset[str] = frozenset()
    omit_root_id_in_payload: bool = False
    composite_id_fields: tuple[str, ...] = ()
    readback_strategy: Literal["same_record", "change_record_id"] = "same_record"
    side_effects: tuple[CompanionWriteSpec | str, ...] = ()
    validation_rules: tuple[ValidationRuleSpec, ...] = ()

    def __post_init__(self) -> None:
        if not self.entity or not self.collections:
            raise ValueError("compiled aggregate update spec requires entity and child collections")
        names = [f.name for f in self.fields]
        if len(set(names)) != len(names):
            raise ValueError(f"duplicate field in compiled aggregate update spec: {self.entity}")

    def resolve_field(self, token: str) -> ConventionFieldSpec | None:
        return _resolve_field_from(self.fields, token)

    def resolve_collection(self, token: str | None) -> CompiledChildCollectionSpec | None:
        return _resolve_collection_from(self.collections, token)


@dataclass(frozen=True, slots=True)
class CompiledRelationSpec:
    """Idempotent many-to-many / batch relation assignment contract."""

    entity: str
    label: str
    relation: str
    relation_label: str
    target_entity: str
    action_path: str
    read_path: str
    target_param: str
    items_param: str
    param_mode: str = "body"
    http_method: str = "POST"
    id_field: str = "id"
    name_fields: tuple[str, ...] = ("name", "nickname", "username")
    target_name_fields: tuple[str, ...] = ("name",)
    aliases: tuple[str, ...] = ()
    single_value: bool = False
    read_field: str = ""
    target_id_param: str = ""

    def __post_init__(self) -> None:
        if self.param_mode not in {"body", "query"} or self.http_method not in {"POST", "PUT"}:
            raise ValueError(f"invalid compiled relation transport: {self.action_path}")

    def matches_relation(self, token: str) -> bool:
        cleaned = token.strip().casefold()
        candidates = {self.relation, self.relation_label, self.items_param, *self.aliases}
        return any(c and c.strip().casefold() == cleaned for c in candidates)


class CompiledWritePort(Protocol):
    """Extended adapter protocol for 4-category compiled writes (backwards-compatible with ConventionWritePort)."""

    def update_specs(self) -> dict[str, ConventionUpdateSpec]: ...
    def status_specs(self) -> dict[str, TwoStateStatusSpec]: ...
    def create_specs(self) -> dict[str, CompiledCreateSpec]: ...
    def aggregate_update_specs(self) -> dict[str, CompiledAggregateUpdateSpec]: ...
    def relation_specs(self) -> dict[str, tuple[CompiledRelationSpec, ...]]: ...
    def verify_actor(self, context) -> str: ...
    def resolve_target(self, entity: str, target: str, *, spec) -> dict: ...
    def read_record(self, entity: str, record_id) -> dict | None: ...
    def encode_field(self, spec, field: ConventionFieldSpec, raw_value, current_record: dict) -> tuple[object, str, str, dict | None]: ...
    def recheck_bindings(self, bindings: list[dict], *, actor_id: str) -> None: ...
    def dispatch_update(self, spec: ConventionUpdateSpec, record_id, payload: dict) -> None: ...
    def dispatch_status(self, spec: TwoStateStatusSpec, record_id, status_code) -> None: ...
    def dispatch_create(self, spec: CompiledCreateSpec, payload: dict) -> object: ...
    def dispatch_aggregate_update(self, spec: CompiledAggregateUpdateSpec, record_id, payload: dict, *, current_record: dict) -> object: ...
    def resolve_relation_items(self, spec: CompiledRelationSpec, items: list[str]) -> tuple[list, list[str], list[dict]]: ...
    def read_relation_ids(self, spec: CompiledRelationSpec, target_id) -> list: ...
    def relation_labels_for_ids(self, spec: CompiledRelationSpec, ids: list) -> list[str]: ...
    def dispatch_relation(self, spec: CompiledRelationSpec, target_id, item_ids: list) -> None: ...
    def invalidate_reads(self, entities: frozenset[str]) -> None: ...


def _project_create_lines(
    spec: CompiledCreateSpec | None,
    col_spec: CompiledChildCollectionSpec | None,
    col_name: str,
    raw_lines: list | tuple,
    *,
    mapped: dict[str, object],
    parent_idx: int = -1,
    parent_col: str = "",
) -> None:
    for idx, line in enumerate(raw_lines or ()):
        if not isinstance(line, dict):
            continue
        if parent_idx < 0:
            cur_col = spec.resolve_collection(line.get("collection")) if spec is not None else None
            c_name = cur_col.name if cur_col is not None else str(line.get("collection") or (col_name or "items")).strip()
        else:
            cur_col = col_spec.resolve_subcollection(line.get("collection")) if col_spec is not None else None
            c_name = cur_col.name if cur_col is not None else str(line.get("collection") or "sublines").strip()
        for item in line.get("fields") or ():
            raw_field = str(item.get("field") or "").strip()
            f_spec = cur_col.resolve_field(raw_field) if cur_col is not None else None
            fname = f_spec.name if f_spec is not None else raw_field
            ekey = (
                _line_change_effect_key(c_name, idx, f"#{idx + 1}", "", "", fname)
                if parent_idx < 0
                else _line_change_effect_key(parent_col, parent_idx, f"#{parent_idx + 1}", c_name, f"#{idx + 1}", fname)
            )
            mapped[ekey] = _effect_value(item.get("value"))
        if parent_idx < 0 and line.get("sublines"):
            _project_create_lines(
                spec,
                cur_col,
                "",
                line.get("sublines") or (),
                mapped=mapped,
                parent_idx=idx,
                parent_col=c_name,
            )


def _project_create_values(
    spec: CompiledCreateSpec | None,
    raw_fields: list | tuple,
    raw_lines: list | tuple = (),
) -> dict[str, object]:
    mapped: dict[str, object] = {}
    for item in raw_fields or ():
        raw_field = str(item.get("field") or "").strip()
        f_spec = spec.resolve_field(raw_field) if spec is not None else None
        key = (f_spec.name if f_spec is not None else raw_field)[:80]
        if key:
            mapped[key] = _effect_value(item.get("value"))
    if raw_lines:
        default_col = spec.collections[0].name if (spec is not None and len(spec.collections) == 1) else ""
        _project_create_lines(spec, None, default_col, raw_lines, mapped=mapped)
    return mapped


def _line_change_effect_key(
    col_name: str,
    idx: int,
    match_token: str,
    subcollection: str,
    submatch: str,
    field_name: str,
) -> str:
    base = f"{col_name}[{idx}:{match_token[:14]}]"
    if subcollection:
        base = f"{base}.{subcollection[:14]}[{submatch[:10]}]"
    candidate = f"{base}.{field_name}"
    if len(candidate) <= 80:
        return candidate
    digest = hashlib.sha256(candidate.encode()).hexdigest()[:8]
    return f"{candidate[:71]}#{digest}"


def _project_aggregate_values(
    spec: CompiledAggregateUpdateSpec | None,
    raw_changes: list | tuple,
    raw_line_changes: list | tuple,
) -> dict[str, object]:
    mapped: dict[str, object] = {}
    for item in raw_changes or ():
        raw_field = str(item.get("field") or "").strip()
        f_spec = spec.resolve_field(raw_field) if spec is not None else None
        key = (f_spec.name if f_spec is not None else raw_field)[:80]
        if key:
            mapped[key] = _effect_value(item.get("value"))
    for idx, lc in enumerate(raw_line_changes or ()):
        raw_col = lc.get("collection")
        col_spec = spec.resolve_collection(raw_col) if spec is not None else None
        col_name = col_spec.name if col_spec is not None else str(raw_col or "items").strip()
        match_token = str(lc.get("match") or "").strip()
        subcol_raw = str(lc.get("subcollection") or "").strip()
        subcol_spec = col_spec.resolve_subcollection(subcol_raw) if (col_spec and subcol_raw) else None
        subcol_name = subcol_spec.name if subcol_spec is not None else subcol_raw
        submatch = str(lc.get("submatch") or "").strip()
        target_spec = subcol_spec or col_spec
        for item in lc.get("changes") or ():
            raw_field = str(item.get("field") or "").strip()
            f_spec = target_spec.resolve_field(raw_field) if target_spec is not None else None
            fname = f_spec.name if f_spec is not None else raw_field
            ekey = _line_change_effect_key(col_name, idx, match_token, subcol_name, submatch, fname)
            mapped[ekey] = _effect_value(item.get("value"))
    return mapped


class CompiledWriteEffects:
    """EffectContract projecting ``create_record``, ``update_record``, ``toggle_record_status``, and ``assign_record_relations``."""

    def __init__(self, tool_name: str, port: CompiledWritePort):
        self.tool_name = tool_name
        self.port = port

    def project_inputs(self, inputs: dict) -> RequestedEffect:
        entity = str(inputs["entity"]).strip().strip("/")
        if self.tool_name == "create_record":
            create_fn = getattr(self.port, "create_specs", None)
            spec = create_fn().get(entity) if callable(create_fn) else None
            return RequestedEffect(
                entity,
                "create",
                "",
                "",
                canonical(_project_create_values(spec, inputs.get("fields") or (), inputs.get("lines") or ())),
            )
        target = str(inputs["target"]).strip()
        if self.tool_name == "toggle_record_status":
            spec = self.port.status_specs().get(entity)
            resolved = spec.resolve_state(str(inputs["status"])) if spec is not None else None
            label = resolved[0] if resolved is not None else str(inputs["status"]).strip()
            field_name = spec.status_field if spec is not None else "status"
            return RequestedEffect(entity, "state_change", entity, target, canonical({field_name: label}))
        if self.tool_name == "assign_record_relations":
            rel_name = str(inputs["relation"]).strip()
            rel_spec = _find_relation_spec(self.port, entity, rel_name)
            rel_key = (rel_spec.items_param if rel_spec is not None else rel_name)[:80]
            raw_items = [str(x).strip() for x in (inputs.get("items") or ()) if isinstance(x, str) and str(x).strip()]
            return RequestedEffect(
                entity,
                "update",
                entity,
                target,
                canonical({rel_key: _effect_value(raw_items)}),
            )
        # update_record: flat or aggregate
        agg_fn = getattr(self.port, "aggregate_update_specs", None)
        agg_spec = agg_fn().get(entity) if callable(agg_fn) else None
        if agg_spec is not None:
            values = _project_aggregate_values(
                agg_spec,
                inputs.get("changes") or (),
                inputs.get("line_changes") or (),
            )
            return RequestedEffect(entity, "update", entity, target, canonical(values))
        spec = self.port.update_specs().get(entity)
        mapped: dict[str, object] = {}
        for item in inputs.get("changes") or ():
            raw_field = str(item["field"]).strip()
            f_spec = spec.resolve_field(raw_field) if spec is not None else None
            key = f_spec.name if f_spec is not None else raw_field
            mapped[key] = _effect_value(item["value"])
        return RequestedEffect(entity, "update", entity, target, canonical(mapped))


def _match_child_line(
    col_spec: CompiledChildCollectionSpec,
    items: list[dict],
    match_token: str,
) -> tuple[int, dict]:
    token = match_token.strip()
    if not token:
        raise BusinessToolRequestError(f"修改「{col_spec.label}」明细行时 match 不能为空。")
    m_idx = _INDEX_MATCH.fullmatch(token)
    if m_idx:
        idx = int(m_idx.group(1)) - 1
        if 0 <= idx < len(items):
            return idx, items[idx]
        raise BusinessToolRequestError(
            f"「{col_spec.label}」共有 {len(items)} 条明细，行号「{match_token}」超出范围。"
        )
    m_cand = _CANDIDATE_ID_SUFFIX.fullmatch(token)
    clean_name = m_cand.group(1).strip() if m_cand else token
    hint_id = m_cand.group(2).strip() if m_cand else None
    folded = clean_name.casefold()
    matches: list[tuple[int, dict]] = []
    for idx, row in enumerate(items):
        rid = row.get(col_spec.id_field)
        if hint_id is not None and str(rid) != hint_id:
            continue
        names = [
            str(row.get(nf)).strip()
            for nf in (*col_spec.name_fields, "code", "name", "digest", "subjectName", "productName")
            if row.get(nf) not in (None, "")
        ]
        if any(n.casefold() == folded for n in names):
            matches.append((idx, row))
        elif hint_id is None and rid is not None and str(rid) == clean_name:
            matches.append((idx, row))
    if len(matches) == 1:
        return matches[0]
    choices = [
        f"#{i + 1}: {_record_display_name(row, col_spec.name_fields, col_spec.id_field)}"
        for i, row in enumerate(items[:8])
    ]
    if len(matches) > 1:
        raise BusinessToolRequestError(
            f"「{col_spec.label}」中有多条匹配「{match_token}」，请改用明确行号（如 '#1'）或带 ID 后缀：{'；'.join(choices)}。"
        )
    raise BusinessToolRequestError(
        f"在「{col_spec.label}」中未找到匹配「{match_token}」的明细行（当前明细：{'；'.join(choices) or '空'}）。"
    )


def _project_child_item(
    col_spec: CompiledChildCollectionSpec,
    raw_row: dict,
    *,
    encode_preserved_fn=None,
    agg_spec: CompiledAggregateUpdateSpec | None = None,
) -> dict:
    out: dict[str, object] = {}
    if col_spec.id_field in raw_row and raw_row[col_spec.id_field] is not None:
        out[col_spec.id_field] = raw_row[col_spec.id_field]
    for f_spec in col_spec.fields:
        if f_spec.name in raw_row and raw_row[f_spec.name] is not None:
            val = raw_row[f_spec.name]
            if not f_spec.required and _violates_optional_bounds(f_spec, val):
                continue
            out[f_spec.name] = (
                encode_preserved_fn(agg_spec, f_spec, val)
                if callable(encode_preserved_fn)
                else val
            )
    for sub in col_spec.subcollections:
        sub_list = raw_row.get(sub.name)
        if isinstance(sub_list, list):
            out[sub.name] = [
                _project_child_item(sub, r, encode_preserved_fn=encode_preserved_fn, agg_spec=agg_spec)
                for r in sub_list
                if isinstance(r, dict)
            ]
    return out


def _verify_collection_match(
    port: CompiledWritePort,
    spec,
    col: CompiledChildCollectionSpec,
    expected_rows: list[dict],
    actual_rows: object,
    *,
    op_label: str = "aggregate update",
) -> None:
    if not isinstance(actual_rows, list) or len(actual_rows) != len(expected_rows):
        raise BusinessMutationIndeterminate(
            f"{op_label} readback count mismatch on collection {col.name}",
            phase="postcondition",
            reconciliation={"entity": spec.entity, "collection": col.name},
        )
    match_fn = getattr(port, "matches_readback_value", None)
    col_ignored = col.server_computed_fields | col.volatile_fields | {col.id_field}
    for idx, (exp_row, act_row) in enumerate(zip(expected_rows, actual_rows)):
        if not isinstance(act_row, dict):
            raise BusinessMutationIndeterminate(
                f"{op_label} readback row #{idx + 1} invalid on {col.name}",
                phase="postcondition",
                reconciliation={"entity": spec.entity, "collection": col.name},
            )
        for f_spec in col.fields:
            if f_spec.name in col_ignored or f_spec.name not in exp_row:
                continue
            matched = (
                match_fn(col, f_spec, act_row.get(f_spec.name), exp_row[f_spec.name])
                if callable(match_fn)
                else _values_equal(act_row.get(f_spec.name), exp_row[f_spec.name], kind=f_spec.kind)
            )
            if not matched:
                raise BusinessMutationIndeterminate(
                    f"{op_label} readback mismatch on {col.name}[{idx}].{f_spec.name}",
                    phase="postcondition",
                    reconciliation={"entity": spec.entity, "collection": col.name, "field": f_spec.name},
                )
        for sub in col.subcollections:
            if sub.name in exp_row:
                _verify_collection_match(
                    port,
                    spec,
                    sub,
                    exp_row[sub.name],
                    act_row.get(sub.name),
                    op_label=op_label,
                )


def _find_relation_spec(port: object, entity: str, relation: str) -> CompiledRelationSpec | None:
    rel_fn = getattr(port, "relation_specs", None)
    if not callable(rel_fn):
        return None
    specs = rel_fn().get(entity) or ()
    matches = [s for s in specs if s.matches_relation(relation)]
    if len(matches) == 1:
        return matches[0]
    if not relation and len(specs) == 1:
        return specs[0]
    return None
