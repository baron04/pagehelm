"""Application-neutral structured write operation declarations and deterministic hashing."""
from __future__ import annotations

from dataclasses import dataclass
import functools
import hashlib
import json
from types import MappingProxyType
from typing import Any, Callable

from .tools.registry import ToolDefinition

_STR_TUPLE_FIELDS = (
    "entities",
    "related_entities",
    "required",
    "relations",
    "defaults",
    "collections",
    "collection_details",
    "field_labels",
    "preserved_fields",
    "preconditions",
    "validation_rules",
    "side_effects",
    "value_hints",
)


def _callable_identity(fn: Callable[..., Any] | None) -> str:
    if fn is None:
        return ""
    if isinstance(fn, functools.partial):
        return f"partial({_callable_identity(fn.func)})"
    mod = getattr(fn, "__module__", "") or ""
    qual = getattr(fn, "__qualname__", "") or getattr(fn, "__name__", "") or type(fn).__qualname__
    return f"{mod}.{qual}" if mod else qual


def _canonical_sha256(payload: object) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _compact_definition_signature(definition: ToolDefinition) -> str:
    """Format compact parameter signature (k*, k, k∈[a|b]) from a ToolDefinition schema."""
    try:
        params = json.loads(definition.input_json)
    except (TypeError, ValueError):
        return ""
    if not isinstance(params, dict):
        return ""
    props = params.get("properties")
    if not isinstance(props, dict) or not props:
        return ""
    req = set(params.get("required") or ())
    parts: list[str] = []
    for k, prop_schema in props.items():
        head = f"{k}*" if k in req else str(k)
        if isinstance(prop_schema, dict) and isinstance(prop_schema.get("enum"), list):
            choices = prop_schema["enum"]
            if 1 <= len(choices) <= 15:
                vals = "|".join(str(x) for x in choices)
                if len(vals) <= 140:
                    head += f"∈[{vals}]"
        parts.append(head)
    return ", ".join(parts)


def _require_str_tuple(name: str, value: object) -> None:
    if not isinstance(value, tuple) or any(not isinstance(item, str) for item in value):
        raise TypeError(f"{name} must be a tuple of strings")


@dataclass(frozen=True, slots=True)
class OperationSpec:
    """Single source of truth for one registered write operation's metadata, rules, and audit hash."""

    name: str
    entity: str
    label: str
    kind: str
    mode: str = "propose_operation"
    entities: tuple[str, ...] = ()
    related_entities: tuple[str, ...] = ()
    domain_id: str = ""
    required: tuple[str, ...] = ()
    relations: tuple[str, ...] = ()
    defaults: tuple[str, ...] = ()
    collections: tuple[str, ...] = ()
    collection_details: tuple[str, ...] = ()
    id_field: str = ""
    tag: str = ""
    field_labels: tuple[str, ...] = ()
    enum_sources: tuple[tuple[str, str], ...] = ()
    preserved_fields: tuple[str, ...] = ()
    preconditions: tuple[str, ...] = ()
    validation_rules: tuple[str, ...] = ()
    side_effects: tuple[str, ...] = ()
    value_hints: tuple[str, ...] = ()
    use_when: str = ""
    not_for: str = ""
    dangerous_when: Callable[[dict[str, Any]], str | bool] | None = None
    atomicity: tuple[bool, str] | None = None
    definition: ToolDefinition | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name or self.name != self.name.strip():
            raise ValueError("OperationSpec.name must be a non-empty stripped string")
        if not isinstance(self.entity, str) or not self.entity or self.entity != self.entity.strip():
            raise ValueError("OperationSpec.entity must be a non-empty stripped string")
        if not isinstance(self.label, str):
            raise TypeError("OperationSpec.label must be a string")
        if not isinstance(self.kind, str) or not self.kind.strip():
            raise ValueError("OperationSpec.kind must be a non-empty string")
        if self.mode not in {"propose_operation", "direct"}:
            raise ValueError(f"unsupported OperationSpec.mode: {self.mode!r}")
        for attr in ("domain_id", "id_field", "tag", "use_when", "not_for"):
            if not isinstance(getattr(self, attr), str):
                raise TypeError(f"OperationSpec.{attr} must be a string")
        for attr in _STR_TUPLE_FIELDS:
            _require_str_tuple(f"OperationSpec.{attr}", getattr(self, attr))
        if not isinstance(self.enum_sources, tuple) or any(
            not isinstance(pair, tuple) or len(pair) != 2
            or not isinstance(pair[0], str) or not isinstance(pair[1], str)
            for pair in self.enum_sources
        ):
            raise TypeError("OperationSpec.enum_sources must be a tuple of (str, str) pairs")
        if self.dangerous_when is not None and not callable(self.dangerous_when):
            raise TypeError("OperationSpec.dangerous_when must be callable or None")
        if self.atomicity is not None:
            if (
                not isinstance(self.atomicity, tuple)
                or len(self.atomicity) != 2
                or type(self.atomicity[0]) is not bool
                or not isinstance(self.atomicity[1], str)
            ):
                raise TypeError("OperationSpec.atomicity must be (bool, str) or None")
        if self.definition is not None and not isinstance(self.definition, ToolDefinition):
            raise TypeError("OperationSpec.definition must be a ToolDefinition or None")

    @property
    def spec_sha256(self) -> str:
        """Deterministic content hash over static declaration fields and callable qualified names."""
        payload = {
            "schema_version": 1,
            "name": self.name,
            "entity": self.entity,
            "label": self.label,
            "kind": self.kind,
            "mode": self.mode,
            "entities": list(self.entities),
            "related_entities": list(self.related_entities),
            "domain_id": self.domain_id,
            "required": list(self.required),
            "relations": list(self.relations),
            "defaults": list(self.defaults),
            "collections": list(self.collections),
            "collection_details": list(self.collection_details),
            "id_field": self.id_field,
            "tag": self.tag,
            "field_labels": list(self.field_labels),
            "enum_sources": [list(item) for item in self.enum_sources],
            "preserved_fields": list(self.preserved_fields),
            "preconditions": list(self.preconditions),
            "validation_rules": list(self.validation_rules),
            "side_effects": list(self.side_effects),
            "value_hints": list(self.value_hints),
            "use_when": self.use_when,
            "not_for": self.not_for,
            "dangerous_when": _callable_identity(self.dangerous_when),
            "atomicity": list(self.atomicity) if self.atomicity is not None else None,
            "definition": (
                {
                    "name": self.definition.name,
                    "description": self.definition.description,
                    "input_json": self.definition.input_json,
                    "effect": self.definition.effect,
                    "scope": self.definition.scope,
                    "version": self.definition.version,
                    "operation": [self.definition.operation.entity, self.definition.operation.operation],
                    "reference_inputs": list(self.definition.reference_inputs),
                    "literal_inputs": list(self.definition.literal_inputs),
                    "composable_literal_inputs": list(self.definition.composable_literal_inputs),
                    "input_fields": [list(f) for f in self.definition.input_fields],
                    "scope_entities": list(self.definition.scope_entities),
                    "preservation_fields": list(self.definition.preservation_fields),
                    "preserves_unmentioned": self.definition.preserves_unmentioned,
                }
                if self.definition is not None
                else None
            ),
        }
        return _canonical_sha256(payload)

    def all_entities(self) -> tuple[str, ...]:
        """All entity identifiers associated with this operation (primary, multi-entity, related)."""
        out: list[str] = []
        for raw in (self.entity, *self.entities, *self.related_entities):
            clean = str(raw or "").strip().strip("/")
            if clean and clean not in out:
                out.append(clean)
        return tuple(out)

    def danger_reason(self, inputs: dict[str, Any] | object) -> str:
        """Return a non-empty danger description when ``inputs`` requires prior explicit confirmation."""
        if self.dangerous_when is None or not isinstance(inputs, dict):
            return ""
        verdict = self.dangerous_when(inputs)
        if isinstance(verdict, str):
            return verdict.strip()
        if verdict is True:
            return self.label or self.name
        return ""

    def to_directory_entry(self) -> dict[str, object]:
        """Project this declaration to a directory mapping for contract-line formatting and lookup."""
        entry: dict[str, object] = {
            "tool": self.name,
            "mode": self.mode,
            "kind": self.kind,
            "entity": self.entity,
            "label": self.label,
            "required": list(self.required),
            "relations": list(self.relations),
        }
        if self.kind in {"compiled_create", "compiled_aggregate_update", "compiled_update", "compiled_status"}:
            entry["tag"] = self.tag
        elif self.tag:
            entry["tag"] = self.tag
        if self.kind == "compiled_create":
            entry["defaults"] = list(self.defaults)
            entry["field_labels"] = list(self.field_labels)
        elif self.kind == "compiled_aggregate_update":
            entry["id_field"] = self.id_field
            entry["collections"] = list(self.collections)
            entry["collection_details"] = list(self.collection_details)
            entry["field_labels"] = list(self.field_labels)
        elif self.kind == "compiled_update":
            entry["id_field"] = self.id_field
            entry["field_labels"] = list(self.field_labels)
        else:
            if self.defaults:
                entry["defaults"] = list(self.defaults)
            if self.field_labels:
                entry["field_labels"] = list(self.field_labels)
            if self.id_field:
                entry["id_field"] = self.id_field
        if self.entities:
            entry["entities"] = self.entities
        if self.related_entities:
            entry["related_entities"] = list(self.related_entities)
        if self.collections and "collections" not in entry:
            entry["collections"] = list(self.collections)
        if self.collection_details and "collection_details" not in entry:
            entry["collection_details"] = list(self.collection_details)
        if self.validation_rules:
            entry["validation_rules"] = list(self.validation_rules)
        if self.side_effects:
            entry["side_effects"] = list(self.side_effects)
        if self.value_hints:
            entry["value_hints"] = list(self.value_hints)
        if self.use_when:
            entry["use_when"] = self.use_when
        if self.not_for:
            entry["not_for"] = self.not_for
        if self.domain_id:
            entry["domain_id"] = self.domain_id
        return entry

    def format_contract_line(self, *, definition: ToolDefinition | None = None) -> str:
        """Render a concise model-facing contract line directly from this declaration."""
        active_def = definition if definition is not None else self.definition
        if self.mode == "propose_operation":
            sig = _compact_definition_signature(active_def) if active_def is not None else ""
            if not sig:
                sig = ", ".join(f"{r}*" for r in self.required)
            base = f'[写入契约] propose_operation("{self.name}", {{{sig}}}) — {self.label}（{self.entity}）'
        elif self.kind == "compiled_create":
            req = ", ".join(self.required) or "无（均有默认值或均为选填）"
            lines_sig = ', lines=[{"collection":"...","fields":[...]}]' if self.collections else ""
            base = f'[写入契约] {self.name}(entity="{self.entity}", fields=[...]{lines_sig}) — {self.label} | 必填: {req}'
        elif self.kind == "compiled_aggregate_update":
            cols = "、".join(self.collection_details or self.collections)
            id_note = f" [id={self.id_field}]" if self.id_field and self.id_field != "id" else ""
            base = f'[写入契约] {self.name}(entity="{self.entity}", target=..., changes/line_changes=[...]){id_note} — {self.label} | 子表(line_changes): {cols}'
        elif self.kind == "compiled_update":
            base = f'[写入契约] {self.name}(entity="{self.entity}", target=..., changes=[...]) — {self.label}'
        elif self.kind == "compiled_status":
            base = f'[写入契约] {self.name}(entity="{self.entity}", target=..., status=...) — {self.label}'
        elif self.kind == "compiled_relation":
            rels = ", ".join(self.relations) or self.label
            base = f'[写入契约] {self.name}(entity="{self.entity}", target=..., relation=..., items=[...]) — {rels}'
        else:
            req = ", ".join(self.required)
            base = f"[写入契约] {self.name}({req}) — {self.label}（{self.entity}）"

        extras: list[str] = []
        if self.defaults and self.kind == "compiled_create":
            extras.append("默认自动补齐: " + ", ".join(self.defaults[:6]))
        if self.relations and self.kind == "compiled_create":
            extras.append("外键: " + ", ".join(self.relations[:6]))
        if self.validation_rules:
            extras.append("校验: " + "；".join(self.validation_rules[:2]))
        if self.side_effects:
            briefs = [s.split("，来源：")[0].split(" | 来源：")[0].strip() for s in self.side_effects[:2]]
            more = f"等{len(self.side_effects)}项" if len(self.side_effects) > 2 else ""
            extras.append("伴生写: " + "；".join(briefs) + more)
        if self.value_hints:
            extras.append("提示: " + "；".join(self.value_hints[:2]))
        if self.use_when:
            extras.append("适用: " + self.use_when)
        if self.not_for:
            extras.append("不用于: " + self.not_for)
        return base + (" | " + " | ".join(extras) if extras else "")


@dataclass(frozen=True, slots=True)
class OperationExclusionSpec:
    """Non-callable negative write boundary (e.g. sensitive-field create exclusion)."""

    entity: str
    label: str
    reason: str
    kind: str = "excluded_create"
    tag: str = ""
    domain_id: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.entity, str) or not self.entity or self.entity != self.entity.strip():
            raise ValueError("OperationExclusionSpec.entity must be a non-empty stripped string")
        if not isinstance(self.label, str):
            raise TypeError("OperationExclusionSpec.label must be a string")
        if not isinstance(self.reason, str):
            raise TypeError("OperationExclusionSpec.reason must be a string")
        if not isinstance(self.kind, str) or not self.kind.strip():
            raise ValueError("OperationExclusionSpec.kind must be a non-empty string")
        if not isinstance(self.tag, str) or not isinstance(self.domain_id, str):
            raise TypeError("OperationExclusionSpec.tag and domain_id must be strings")

    @property
    def spec_sha256(self) -> str:
        return _canonical_sha256({
            "schema_version": 1,
            "kind": self.kind,
            "entity": self.entity,
            "label": self.label,
            "reason": self.reason,
            "tag": self.tag,
            "domain_id": self.domain_id,
        })

    def to_directory_entry(self) -> dict[str, object]:
        entry: dict[str, object] = {
            "tool": "EXCLUDED",
            "mode": "boundary",
            "kind": self.kind,
            "entity": self.entity,
            "label": self.label,
            "tag": self.tag,
            "reason": self.reason,
            "required": [],
            "relations": [],
        }
        if self.domain_id:
            entry["domain_id"] = self.domain_id
        return entry

    def format_exclusion_line(self) -> str:
        reason = self.reason or "安全边界排除"
        return f"[写入边界] {self.entity} 不开放直接 API 写入（{reason}）：仅允许按策略在页面表单预填非受限字段，直接提交请报 cannot。"


class OperationRegistry:
    """Immutable collection of declared write operations and negative boundaries."""

    def __init__(
        self,
        specs: tuple[OperationSpec, ...] = (),
        exclusions: tuple[OperationExclusionSpec, ...] = (),
    ):
        if not isinstance(specs, tuple) or any(not isinstance(s, OperationSpec) for s in specs):
            raise TypeError("OperationRegistry.specs must be a tuple of OperationSpec")
        if not isinstance(exclusions, tuple) or any(not isinstance(e, OperationExclusionSpec) for e in exclusions):
            raise TypeError("OperationRegistry.exclusions must be a tuple of OperationExclusionSpec")
        self._specs = specs
        self._exclusions = exclusions
        dedicated_names: set[str] = set()
        direct_names: set[str] = set()
        seen_direct_keys: set[tuple[str, str, str]] = set()
        by_name: dict[str, OperationSpec] = {}
        for spec in self._specs:
            if spec.mode == "propose_operation":
                if spec.name in dedicated_names or spec.name in direct_names:
                    raise ValueError(f"duplicate OperationSpec name: {spec.name}")
                dedicated_names.add(spec.name)
                by_name[spec.name] = spec
            else:
                if spec.name in dedicated_names:
                    raise ValueError(f"OperationSpec name collides across modes: {spec.name}")
                dkey = (spec.name, spec.entity.strip("/").casefold(), spec.kind)
                if dkey in seen_direct_keys:
                    raise ValueError(f"duplicate direct OperationSpec: {dkey}")
                seen_direct_keys.add(dkey)
                direct_names.add(spec.name)
                by_name.setdefault(spec.name, spec)
        seen_excl: set[tuple[str, str]] = set()
        for excl in self._exclusions:
            ekey = (excl.entity.strip("/").casefold(), excl.kind)
            if ekey in seen_excl:
                raise ValueError(f"duplicate OperationExclusionSpec: {ekey}")
            seen_excl.add(ekey)
        self._by_name = MappingProxyType(by_name)
        by_entity: dict[str, list[OperationSpec]] = {}
        for spec in self._specs:
            for ent in spec.all_entities():
                by_entity.setdefault(ent.casefold(), []).append(spec)
        self._by_entity = MappingProxyType({k: tuple(v) for k, v in by_entity.items()})
        excl_by_entity: dict[str, list[OperationExclusionSpec]] = {}
        for excl in self._exclusions:
            excl_by_entity.setdefault(excl.entity.strip("/").casefold(), []).append(excl)
        self._excl_by_entity = MappingProxyType({k: tuple(v) for k, v in excl_by_entity.items()})

    @property
    def specs(self) -> tuple[OperationSpec, ...]:
        return self._specs

    @property
    def exclusions(self) -> tuple[OperationExclusionSpec, ...]:
        return self._exclusions

    def get(self, name: str) -> OperationSpec | None:
        return self._by_name.get(str(name or "").strip())

    def for_entity(self, entity: str) -> tuple[OperationSpec, ...]:
        key = str(entity or "").strip().strip("/").casefold()
        return self._by_entity.get(key, ())

    def exclusions_for_entity(self, entity: str) -> tuple[OperationExclusionSpec, ...]:
        key = str(entity or "").strip().strip("/").casefold()
        return self._excl_by_entity.get(key, ())

    def dedicated_specs(self) -> tuple[OperationSpec, ...]:
        return tuple(s for s in self._specs if s.mode == "propose_operation")

    def direct_specs(self) -> tuple[OperationSpec, ...]:
        return tuple(s for s in self._specs if s.mode == "direct")

    def direct_tool_names(self) -> frozenset[str]:
        return frozenset(s.name for s in self._specs if s.mode == "direct")

    def resolve(self, name: str, entity: str = "") -> OperationSpec | None:
        """Resolve one spec by operation name, disambiguating direct tools by ``entity``."""
        clean_name = str(name or "").strip()
        if not clean_name:
            return None
        clean_entity = str(entity or "").strip().strip("/").casefold()
        if clean_entity:
            for spec in self._by_entity.get(clean_entity, ()):
                if spec.name == clean_name:
                    return spec
        spec = self._by_name.get(clean_name)
        if spec is not None and (spec.mode == "propose_operation" or not clean_entity):
            return spec
        return None

    def filter_allowed(self, allowed_names: frozenset[str]) -> "OperationRegistry":
        """Return a sub-registry limited to actor-allowed operation names (exclusions kept)."""
        allowed = frozenset(allowed_names)
        kept = tuple(s for s in self._specs if s.name in allowed)
        if len(kept) == len(self._specs):
            return self
        return OperationRegistry(kept, self._exclusions)

    def to_directory_entries(self) -> list[dict[str, object]]:
        return [
            *(s.to_directory_entry() for s in self._specs),
            *(e.to_directory_entry() for e in self._exclusions),
        ]

    @property
    def catalog_sha256(self) -> str:
        manifest = {
            "specs": sorted((s.name, s.entity, s.kind, s.spec_sha256) for s in self._specs),
            "exclusions": sorted((e.entity, e.kind, e.spec_sha256) for e in self._exclusions),
        }
        return _canonical_sha256(manifest)


__all__ = [
    "OperationExclusionSpec",
    "OperationRegistry",
    "OperationSpec",
]
