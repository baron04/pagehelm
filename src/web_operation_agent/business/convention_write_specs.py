"""Specs, capability contracts, and argument normalization for convention_writes."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import TYPE_CHECKING, Literal, Protocol

from ..execution.submit_contract import scalar_text
from .effects import canonical
from .errors import BusinessToolRequestError
from .write_pipeline import DEFAULT_SECRET_FIELD_PATTERN, side_effect_detail

if TYPE_CHECKING:
    from ..schemas.approval_details import ApprovalDetail

_SECRET_FIELD = DEFAULT_SECRET_FIELD_PATTERN
_FIELD_KINDS = frozenset({"string", "integer", "number", "boolean", "id_array", "string_array"})
_MISSING = object()
_STRIP_LABEL_UNIT_RE = re.compile(r"\s*[（(][^()（）]{1,24}[）)]\s*$")


@dataclass(frozen=True, slots=True)
class WriteRouteCapability:
    """Declarative write-routing capability driving prompts and fallback errors."""

    compiled_api_writes: bool = False
    compiled_create_update_writes: bool | None = None
    inline_row_status_submit: bool = False
    page_form_mode: Literal["prefill_handoff", "disabled"] = "prefill_handoff"

    @property
    def has_compiled_create_update(self) -> bool:
        return (
            self.compiled_api_writes
            if self.compiled_create_update_writes is None
            else bool(self.compiled_create_update_writes)
        )

    def __post_init__(self) -> None:
        if self.page_form_mode not in {"prefill_handoff", "disabled"}:
            raise ValueError(f"unsupported page_form_mode: {self.page_form_mode!r}")

    def form_fallback_phrase(self) -> str:
        if self.page_form_mode == "prefill_handoff":
            return "打开对应页面表单完成预填并用 then_highlight 标出提交按钮交由用户自行提交（禁止对表单提交按钮调用 request_submit）"
        return "在说明限制后停止，当前部署不开放页面表单提交"

    def unsupported_entity_message(self, entity: str, *, dedicated: str | None = None) -> str:
        if dedicated:
            return (
                f"实体「{entity}」已有已安装的专用修改操作「{dedicated}」，"
                f"请直接用 propose_operation(\"{dedicated}\", ...) 办理。"
            )
        return (
            f"实体「{entity}」不满足扁平对称约定更新条件（可能含明细行、非对称字段或无配对详情接口）；"
            f"请改用已安装的专用操作，或{self.form_fallback_phrase()}。"
        )

    def unsupported_field_message(self, entity: str, raw_field: str, supported: str) -> str:
        return (
            f"实体「{entity}」不支持通过约定更新修改字段「{raw_field}」"
            f"（支持字段（可传中文标签或字段键）：{supported}）。若是状态字段请改用 toggle_record_status 或专用状态操作；"
            f"若是其它表单专属字段请{self.form_fallback_phrase()}。"
        )

    def missing_required_field_message(self, field_name: str) -> str:
        return (
            f"目标记录当前缺少必填原字段「{field_name}」，无法安全构造整条更新请求；"
            f"请{self.form_fallback_phrase()}。"
        )

    def unsupported_status_message(self, entity: str, *, dedicated: str | None = None) -> str:
        if dedicated:
            return (
                f"实体「{entity}」已有已安装的专用状态操作「{dedicated}」，"
                f"请直接用 propose_operation(\"{dedicated}\", ...) 办理。"
            )
        if self.inline_row_status_submit:
            row_hint = "使用已安装的专用状态操作，或对该行按钮调用 request_submit"
        else:
            row_hint = f"使用已安装的专用状态操作，或{self.form_fallback_phrase()}"
        return f"实体「{entity}」不属于通用两态互逆状态开关范围（多态业务流转请{row_hint}）。"

    def unavailable_operation_message(
        self,
        op_name: str,
        *,
        entity: str = "",
        compiled_tools: tuple[str, ...] = (),
    ) -> str:
        if entity and compiled_tools:
            tools_str = " / ".join(compiled_tools)
            return (
                f"当前部署或账号下没有可用的专用写入操作「{op_name}」，"
                f"但实体「{entity}」已在已编译写目录中提供 {tools_str}；"
                f"请直接调用 {compiled_tools[0]}(entity=\"{entity}\", ...) 办理，不要误退回页面表单。"
            )
        return (
            f"当前部署或账号下没有可用的写入操作「{op_name}」；"
            f"请核对“已安装的写入操作”清单，或{self.form_fallback_phrase()}。"
        )

    def unsupported_create_message(
        self,
        entity: str,
        *,
        dedicated: str | None = None,
        excluded_reason: str = "",
    ) -> str:
        if dedicated:
            return (
                f"实体「{entity}」已有已安装的专用新建操作「{dedicated}」，"
                f"请直接用 propose_operation(\"{dedicated}\", ...) 办理。"
            )
        if excluded_reason:
            return f"实体「{entity}」不可通过通用 API 新建（{excluded_reason}）；请{self.form_fallback_phrase()}。"
        return f"实体「{entity}」暂未纳入通用编译新建契约；请改用已安装的专用操作，或{self.form_fallback_phrase()}。"

    def unsupported_relation_message(
        self,
        entity: str,
        relation: str = "",
        *,
        supported_relations: str = "",
    ) -> str:
        if supported_relations:
            return (
                f"实体「{entity}」不支持关联关系「{relation}」（当前支持：{supported_relations}）；"
                f"请确认关系名称，或{self.form_fallback_phrase()}。"
            )
        return f"实体「{entity}」暂未编译支持关联集合维护；请{self.form_fallback_phrase()}。"


def resolve_write_route_capability(source: object) -> WriteRouteCapability:
    """Resolve optional WriteRouteCapability from a port or profile object."""
    attr = getattr(source, "write_route_capability", None)
    if callable(attr):
        attr = attr()
    return attr if isinstance(attr, WriteRouteCapability) else WriteRouteCapability()


_OP_TOKEN_RE = re.compile(r"[A-Z]?[a-z]+\d*|[A-Z]+\d*(?=[A-Z][a-z]|\b)|\d+")
_COMPILED_ACTION_VERBS: dict[str, str] = {
    "create": "create_record",
    "add": "create_record",
    "new": "create_record",
    "update": "update_record",
    "edit": "update_record",
    "modify": "update_record",
    "status": "toggle_record_status",
    "toggle": "toggle_record_status",
    "enable": "toggle_record_status",
    "disable": "toggle_record_status",
}
_NON_COMPILED_ACTION_VERBS = frozenset({
    "delete", "remove", "approve", "audit", "reject", "cancel",
    "export", "import", "submit", "transfer", "lock", "unlock",
})
_COMPILED_TOOL_ORDER = ("create_record", "update_record", "toggle_record_status")


def _norm_entity_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").casefold())


def _compiled_entity_tools(available_definitions: object, goal_port: object = None) -> dict[str, tuple[str, ...]]:
    """Collect ``entity -> available compiled tool names`` from offered definitions and optional neutral port routes."""
    defs = tuple(available_definitions or ())
    offered_names = {getattr(d, "name", "") for d in defs}
    tool_map: dict[str, set[str]] = {}
    spec_getters = {
        "create_record": ("create_specs",),
        "update_record": ("update_specs", "aggregate_update_specs"),
        "toggle_record_status": ("status_specs",),
    }
    for defn in defs:
        tname = getattr(defn, "name", "")
        getters = spec_getters.get(tname)
        if not getters:
            continue
        port = getattr(getattr(defn, "handler", None), "port", None)
        if port is None:
            continue
        for getter_name in getters:
            getter = getattr(port, getter_name, None)
            if callable(getter):
                specs = getter() or {}
                if isinstance(specs, dict):
                    for ent in specs:
                        clean = str(ent).strip().strip("/")
                        if clean:
                            tool_map.setdefault(clean, set()).add(tname)
    routes_fn = getattr(goal_port, "compiled_write_routes", None) if goal_port is not None else None
    if callable(routes_fn):
        extra = routes_fn() or {}
        if isinstance(extra, dict):
            for ent, tools in extra.items():
                clean = str(ent).strip().strip("/")
                if not clean:
                    continue
                for tname in tools or ():
                    if tname in spec_getters and (not offered_names or tname in offered_names):
                        tool_map.setdefault(clean, set()).add(tname)
    return {
        ent: tuple(t for t in _COMPILED_TOOL_ORDER if t in tools)
        for ent, tools in tool_map.items()
        if tools
    }


def resolve_compiled_write_fallback(
    op_name: str,
    op_inputs: object,
    available_definitions: object,
    *,
    goal_port: object = None,
) -> tuple[str, tuple[str, ...]]:
    """Locate compiled write tools for an uninstalled ``propose_operation`` target entity."""
    entity_tools = _compiled_entity_tools(available_definitions, goal_port=goal_port)
    if not entity_tools:
        return "", ()

    tokens = [t.lower() for t in _OP_TOKEN_RE.findall(str(op_name or ""))]
    if tokens and (tokens[0] in _NON_COMPILED_ACTION_VERBS or tokens[-1] in _NON_COMPILED_ACTION_VERBS):
        return "", ()

    preferred_tool = ""
    stem_tokens = list(tokens)
    while len(stem_tokens) > 1 and stem_tokens[-1] in _COMPILED_ACTION_VERBS:
        verb = stem_tokens.pop()
        if not preferred_tool:
            preferred_tool = _COMPILED_ACTION_VERBS[verb]
    if not preferred_tool and len(stem_tokens) > 1 and stem_tokens[0] in _COMPILED_ACTION_VERBS:
        preferred_tool = _COMPILED_ACTION_VERBS[stem_tokens.pop(0)]

    matched_entity = ""
    raw_ent = op_inputs.get("entity") if isinstance(op_inputs, dict) else None
    if isinstance(raw_ent, str) and raw_ent.strip():
        clean_ent = raw_ent.strip().strip("/")
        if clean_ent in entity_tools:
            matched_entity = clean_ent
        else:
            norm_req = _norm_entity_key(clean_ent)
            hits = [e for e in entity_tools if _norm_entity_key(e) == norm_req]
            if len(hits) == 1:
                matched_entity = hits[0]

    if not matched_entity and stem_tokens:
        stem = "".join(stem_tokens)
        exact = [e for e in entity_tools if _norm_entity_key(e) == stem]
        if len(exact) == 1:
            matched_entity = exact[0]
        else:
            variants = {stem, f"{stem}s"}
            if stem.endswith("s") and len(stem) > 1:
                variants.add(stem[:-1])
            approx = [e for e in entity_tools if _norm_entity_key(e) in variants]
            if len(approx) == 1:
                matched_entity = approx[0]

    if not matched_entity:
        return "", ()
    tools = entity_tools[matched_entity]
    if preferred_tool:
        return (matched_entity, (preferred_tool,)) if preferred_tool in tools else ("", ())
    return matched_entity, tools


def effect_value(val: object) -> object:
    """Coerce an arbitrary input value into ``RequestedEffect``'s strict scalar/ref-list domain."""
    if val is None or type(val) in (str, int, float, bool):
        return val
    if isinstance(val, list):
        items: list[str] = []
        seen: set[str] = set()
        for elem in val:
            if not isinstance(elem, str) or not 0 < len(elem) <= 500 or elem in seen:
                return canonical(val)
            seen.add(elem)
            items.append(elem)
        if len(items) <= 80:
            return items
    return canonical(val)


def normalize_field_items(raw: object) -> object:
    """Coerce either ``{field: value}`` or ``[{field, value}]`` into a normalized item list."""
    if not isinstance(raw, dict):
        return raw
    if not raw:
        return []
    converted = []
    for k, v in raw.items():
        if isinstance(v, list):
            v = [str(item) for item in v]
        converted.append({"field": str(k), "value": v})
    return converted


def _normalize_create_line(line: object) -> object:
    if not isinstance(line, dict):
        return line
    out_line = dict(line)
    if isinstance(out_line.get("fields"), dict):
        out_line["fields"] = normalize_field_items(out_line["fields"])
    if isinstance(out_line.get("sublines"), list):
        out_line["sublines"] = [_normalize_create_line(sub) for sub in out_line["sublines"]]
    return out_line


def normalize_create_arguments(args: dict) -> dict:
    """Allow models to pass ``fields`` and nested ``lines`` as item lists or dicts."""
    if not isinstance(args, dict):
        return args
    out = dict(args)
    if "fields" in out and isinstance(out.get("fields"), dict):
        out["fields"] = normalize_field_items(out["fields"])
    if isinstance(out.get("lines"), list):
        out["lines"] = [_normalize_create_line(item) for item in out["lines"]]
    return out


def normalize_update_arguments(args: dict) -> dict:
    """Normalize ``changes`` and optional nested ``line_changes[*].changes`` dicts to item lists."""
    if not isinstance(args, dict):
        return args
    out = dict(args)
    if isinstance(out.get("changes"), dict):
        out["changes"] = normalize_field_items(out["changes"])
    line_changes = out.get("line_changes")
    if isinstance(line_changes, list):
        norm_lines = []
        changed_lines = False
        for item in line_changes:
            if isinstance(item, dict) and isinstance(item.get("changes"), dict):
                norm_lines.append({**item, "changes": normalize_field_items(item["changes"])})
                changed_lines = True
            else:
                norm_lines.append(item)
        if changed_lines:
            out["line_changes"] = norm_lines
    return out


def normalize_changes_argument(args: dict) -> dict:
    """Allow models to pass ``changes`` either as ``[{field, value}]`` or ``{field: value}``."""
    return normalize_update_arguments(args)


@dataclass(frozen=True, slots=True)
class CompanionWriteSpec:
    """Declared secondary write triggered alongside a primary write operation."""

    target: str
    action: str
    source_method: str
    condition: str = ""
    readback_entity: str = ""
    readback_query_field: str = ""
    description: str = ""
    #: True when this companion deletes existing child rows and rebuilds them on trigger.
    destructive_delete: bool = False
    #: Execution trigger condition: ``always``, ``on_field_change``, ``on_field_present``, or ``on_remove``.
    trigger_mode: str = "always"
    #: Field keys whose modification/presence/removal activates this companion write.
    trigger_fields: tuple[str, ...] = ()
    #: Optional expected field key on readback rows used to verify non-trivial companion persistence.
    readback_expect_field: str = ""

    def __post_init__(self) -> None:
        if not self.target or not self.action or not self.source_method:
            raise ValueError("companion write spec requires target, action, and source_method")
        if self.trigger_mode not in {"always", "on_field_change", "on_field_present", "on_remove"}:
            raise ValueError(f"unsupported companion trigger_mode: {self.trigger_mode!r}")

    def format_card_text(self, *, triggered: bool = True, delete_count: int | None = None) -> str:
        if not triggered:
            parts = [f"目标：{self.target}", f"动作：{self.action}", f"来源：{self.source_method}"]
            if self.condition:
                parts.append(f"条件：{self.condition}")
            parts.append("本次未触发（未触及触发字段）")
            if self.description:
                parts.append(self.description)
            return "；".join(parts)
        parts: list[str] = []
        if self.destructive_delete:
            if delete_count is not None:
                parts.append(f"⚠️ 删除并重建子表（写前同账号已读取受影响 {delete_count} 条记录）")
            else:
                parts.append("⚠️ 删除并重建子表（须写前读取受影响记录数）")
        parts.extend([f"目标：{self.target}", f"动作：{self.action}", f"来源：{self.source_method}"])
        if self.condition:
            parts.append(f"条件：{self.condition}")
        if self.readback_entity:
            parts.append(f"写后同账号回读：{self.readback_entity}")
        else:
            parts.append("写后未核验（无同账号回读接口）")
        if self.description:
            parts.append(self.description)
        return "；".join(parts)

    def to_dict(self) -> dict[str, object]:
        return {
            "target": self.target,
            "action": self.action,
            "source_method": self.source_method,
            "condition": self.condition,
            "readback_entity": self.readback_entity,
            "readback_query_field": self.readback_query_field,
            "description": self.description,
            "destructive_delete": self.destructive_delete,
            "trigger_mode": self.trigger_mode,
            "trigger_fields": list(self.trigger_fields),
            "readback_expect_field": self.readback_expect_field,
        }


@dataclass(frozen=True, slots=True)
class ValidationRuleSpec:
    """Declarative pre-card validation rule extracted from form/service constraints."""

    kind: Literal["paired_required", "date_order", "not_equal", "conditional_required", "at_least_one"]
    fields: tuple[str, ...]
    message: str
    condition_field: str = ""
    condition_values: tuple[object, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in {"paired_required", "date_order", "not_equal", "conditional_required", "at_least_one"}:
            raise ValueError(f"unsupported validation rule kind: {self.kind!r}")
        if not self.fields or not self.message:
            raise ValueError("validation rule requires fields and message")
        if self.kind == "date_order" and len(self.fields) != 2:
            raise ValueError("date_order rule requires exactly 2 fields")
        if self.kind == "not_equal" and len(self.fields) != 2:
            raise ValueError("not_equal rule requires exactly 2 fields")
        if self.kind == "conditional_required" and not self.condition_field:
            raise ValueError("conditional_required rule requires condition_field")


def serialize_companion_specs(
    side_effects: tuple[CompanionWriteSpec | str, ...],
    *,
    evaluated: list[tuple[CompanionWriteSpec | str, bool, int | None]] | None = None,
) -> list[dict[str, object]]:
    """Serialize companion write specs to JSON-safe dicts for dispatch verification."""
    items = evaluated if evaluated is not None else [(item, True, None) for item in (side_effects or ())]
    out: list[dict[str, object]] = []
    for item, triggered, delete_count in items:
        if isinstance(item, CompanionWriteSpec):
            entry = item.to_dict()
            entry["triggered"] = triggered
            if delete_count is not None:
                entry["expected_delete_count"] = delete_count
            out.append(entry)
        elif isinstance(item, str) and item.strip():
            out.append({
                "target": item.strip(),
                "action": "伴生写入",
                "source_method": "declared",
                "condition": "",
                "readback_entity": "",
                "readback_query_field": "",
                "description": "",
                "destructive_delete": False,
                "trigger_mode": "always",
                "trigger_fields": [],
                "readback_expect_field": "",
                "triggered": triggered,
            })
    return out


def format_companion_details(
    side_effects: tuple[CompanionWriteSpec | str, ...],
    *,
    evaluated: list[tuple[CompanionWriteSpec | str, bool, int | None]] | None = None,
) -> list[ApprovalDetail]:
    """Render each declared companion write onto the visible approval card."""
    items = evaluated if evaluated is not None else [(item, True, None) for item in (side_effects or ())]
    out: list[ApprovalDetail] = []
    for item, triggered, delete_count in items:
        if isinstance(item, CompanionWriteSpec):
            lbl = f"伴生写入（{item.target}）"[:200]
            out.append(side_effect_detail(lbl, item.format_card_text(triggered=triggered, delete_count=delete_count)))
        elif isinstance(item, str) and item.strip():
            out.append(side_effect_detail("伴生写入", item.strip()))
    return out


def resolve_spec_field(fields: tuple["ConventionFieldSpec", ...], token: str) -> "ConventionFieldSpec | None":
    """Resolve a field by exact key, case-insensitive key, exact label, or unit-stripped label."""
    cleaned = token.strip().rstrip(":：").strip()
    if not cleaned:
        return None
    for f in fields:
        if f.name == cleaned:
            return f
    folded = cleaned.casefold()
    by_case = [f for f in fields if f.name.casefold() == folded]
    if len(by_case) == 1:
        return by_case[0]
    by_label = [f for f in fields if f.label and f.label.strip().rstrip(":：").strip() == cleaned]
    if len(by_label) == 1:
        return by_label[0]
    stripped_tok = _STRIP_LABEL_UNIT_RE.sub("", cleaned).strip()
    if stripped_tok:
        by_stripped = [
            f for f in fields
            if f.label and _STRIP_LABEL_UNIT_RE.sub("", f.label.strip().rstrip(":：").strip()).strip() == stripped_tok
        ]
        if len(by_stripped) == 1:
            return by_stripped[0]
    by_label_case = [
        f for f in fields if f.label and f.label.strip().rstrip(":：").strip().casefold() == folded
    ]
    if len(by_label_case) == 1:
        return by_label_case[0]
    return None


@dataclass(frozen=True, slots=True)
class ConventionFieldSpec:
    """One flat top-level field verified to round-trip 1:1 between update and readback."""

    name: str
    kind: str
    label: str = ""
    required: bool = False
    max_length: int | None = None
    minimum: float | None = None
    maximum: float | None = None
    min_length: int | None = None
    enum_type: str = ""
    reference_entity: str = ""
    #: Multiplicative integer scale from human unit to stored integer (e.g. 100 for cents/fen).
    unit_scale: int = 1
    display_unit: str = ""
    #: Optional server timestamp representation ("epoch_ms", "datetime", "date").
    date_kind: str = ""
    #: True when this field links a tree node to its parent node (e.g., hierarchy parent ID).
    is_hierarchy_parent: bool = False
    #: Optional ``(detail_collection_field, item_id_key)`` for 1:N projected ID arrays.
    readback_projection: tuple[str, str] = ()
    #: Optional server-computed display columns derived from this field (e.g. keeperName from keeperUserId).
    derived_display_fields: tuple[str, ...] = ()
    #: True when a user reference field may bind self-referential cues to the current actor id.
    allow_self_actor: bool = False

    def __post_init__(self) -> None:
        if not self.name or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", self.name):
            raise ValueError(f"invalid convention field name: {self.name!r}")
        if _SECRET_FIELD.search(self.name) or (self.label and _SECRET_FIELD.search(self.label)):
            raise ValueError(f"credential/secret field forbidden in convention updates: {self.name}")
        if self.kind not in _FIELD_KINDS:
            raise ValueError(f"unsupported convention field kind: {self.kind!r}")
        if type(self.unit_scale) is not int or self.unit_scale < 1:
            raise ValueError("unit_scale must be a positive integer")
        if self.readback_projection and (
            len(self.readback_projection) != 2 or not all(isinstance(x, str) and x for x in self.readback_projection)
        ):
            raise ValueError(f"invalid readback_projection: {self.readback_projection!r}")
        if self.derived_display_fields and not all(
            isinstance(x, str) and bool(x.strip()) for x in self.derived_display_fields
        ):
            raise ValueError(f"invalid derived_display_fields: {self.derived_display_fields!r}")


@dataclass(frozen=True, slots=True)
class ConventionUpdateSpec:
    """Flat symmetric update contract for one entity."""

    entity: str
    label: str
    fields: tuple[ConventionFieldSpec, ...]
    id_field: str = "id"
    name_fields: tuple[str, ...] = ("name",)
    volatile_fields: frozenset[str] = frozenset()
    side_effects: tuple[CompanionWriteSpec | str, ...] = ()
    validation_rules: tuple[ValidationRuleSpec, ...] = ()

    def __post_init__(self) -> None:
        if not self.entity or not self.fields:
            raise ValueError("convention update spec requires entity and fields")
        names = [f.name for f in self.fields]
        if len(set(names)) != len(names) or self.id_field in names:
            raise ValueError(f"duplicate or id field in convention update spec: {self.entity}")

    def resolve_field(self, token: str) -> ConventionFieldSpec | None:
        return resolve_spec_field(self.fields, token)


@dataclass(frozen=True, slots=True)
class TwoStateStatusSpec:
    """Reversible two-state status toggle contract for one entity."""

    entity: str
    label: str
    states: tuple[tuple[str, int | str | bool], tuple[str, int | str | bool]]
    id_field: str = "id"
    name_fields: tuple[str, ...] = ("name",)
    status_field: str = "status"
    volatile_fields: frozenset[str] = frozenset()
    synonyms: tuple[tuple[str, str], ...] = ()
    action_path: str = ""
    second_action_path: str = ""
    param_mode: str = "body"
    id_param: str = "id"
    status_param: str = "status"
    read_path: str = ""
    read_list_path: str = ""
    side_effects: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.entity or len(self.states) != 2:
            raise ValueError("two-state status spec requires entity and exactly 2 states")
        if self.param_mode not in {"body", "query"}:
            raise ValueError(f"unsupported status param_mode: {self.param_mode!r}")
        (l1, c1), (l2, c2) = self.states
        if not l1 or not l2 or l1 == l2 or (type(c1) is type(c2) and c1 == c2):
            raise ValueError(f"two-state status spec states must be distinct: {self.entity}")

    def resolve_state(self, label: str) -> tuple[str, int | str | bool] | None:
        wanted = label.strip()
        alias_map = dict(self.synonyms)
        canonical_label = alias_map.get(wanted, wanted)
        for state_label, code in self.states:
            if state_label == canonical_label:
                return state_label, code
        return None

    def label_for_code(self, code) -> str | None:
        for state_label, state_code in self.states:
            if type(state_code) is type(code) and state_code == code:
                return state_label
            if not isinstance(state_code, bool) and not isinstance(code, bool) and str(state_code) == str(code):
                return state_label
        return None


#: Optional write-port capabilities declared via ``ConventionWritePort.capabilities()``.
WRITE_PORT_OPTIONAL = frozenset({
    "companion_readback",
    "preserved_field_extraction",
    "reference_variants",
})


def write_capabilities_of(port: object) -> frozenset[str]:
    """Optional write-port capabilities declared via ``port.capabilities()``, bounded to ``WRITE_PORT_OPTIONAL``."""
    method = getattr(port, "capabilities", None)
    if not callable(method):
        return frozenset()
    return frozenset(str(name) for name in (method() or ())) & WRITE_PORT_OPTIONAL


class ConventionWritePort(Protocol):
    """Adapter-supplied runtime behavior for flat convention updates and two-state toggles.

    Optional hooks (``verify_companion_readback`` / ``count_companion_rows``,
    ``extract_preserved_field``, ``reference_provenance_variants``) are activated
    only when declared in ``capabilities()`` (a subset of ``WRITE_PORT_OPTIONAL``).
    """

    def capabilities(self) -> frozenset[str]: ...
    def update_specs(self) -> dict[str, ConventionUpdateSpec]: ...
    def status_specs(self) -> dict[str, TwoStateStatusSpec]: ...
    def verify_actor(self, context) -> str: ...
    def resolve_target(self, entity: str, target: str, *, spec) -> dict: ...
    def read_record(self, entity: str, record_id) -> dict | None: ...
    def encode_field(
        self,
        spec: ConventionUpdateSpec,
        field: ConventionFieldSpec,
        raw_value,
        current_record: dict,
    ) -> tuple[object, str, str, dict | None]:
        """Return ``(api_value, old_display, new_display, optional_recheck_binding)``."""
        ...

    def recheck_bindings(self, bindings: list[dict], *, actor_id: str) -> None: ...
    def dispatch_update(self, spec: ConventionUpdateSpec, record_id, payload: dict) -> None: ...
    def dispatch_status(self, spec: TwoStateStatusSpec, record_id, status_code) -> None: ...
    def invalidate_reads(self, entities: frozenset[str]) -> None: ...


__all__ = [
    "WRITE_PORT_OPTIONAL",
    "CompanionWriteSpec",
    "ConventionFieldSpec",
    "ConventionUpdateSpec",
    "ConventionWritePort",
    "TwoStateStatusSpec",
    "ValidationRuleSpec",
    "WriteRouteCapability",
    "effect_value",
    "format_companion_details",
    "normalize_changes_argument",
    "normalize_create_arguments",
    "normalize_field_items",
    "normalize_update_arguments",
    "resolve_compiled_write_fallback",
    "resolve_spec_field",
    "resolve_write_route_capability",
    "serialize_companion_specs",
    "write_capabilities_of",
]
