"""Installed Skills and their approved writes, as steps of a model-driven turn.

A turn that decides its own steps loads a Skill when the request asks for a change the
Skill covers, reads its knowledge, and proposes one typed operation at a time. Each
proposal runs the shared chain of `BusinessWriteService.run`: read-only preparation
under the actor, the application's projection of what it prepared compared with the
proposed inputs, one fresh visible approval, one dispatch and the application's readback.

Loading grants nothing. What may be proposed is decided by the deployment's enablement,
the actor's scopes and the packages loaded in this turn; what may run, by the person's
approval of that exact proposal. Skill text is knowledge and never a permission.
"""
from __future__ import annotations

import hashlib
import json
import re

from ..business.effects import canonical
from ..business.errors import BusinessToolError, BusinessToolRequestError
from ..business.operation_spec import OperationRegistry, OperationSpec
from ..business.tools.registry import validate_input
from ..business.write_pipeline import WritePipeline
from ..business.write_service import BusinessWriteService, OperationOutcome
from ..execution.value_source import append_overwrites_existing
from ..skills import SkillContext
from .skill_literals import _existing_append_supplied, literal_supplied, require_literal_inputs


def _definition_fallback_digest(definition) -> str:
    payload = canonical([
        definition.name,
        definition.description,
        definition.input_json,
        definition.scope,
        definition.operation.entity,
        definition.operation.operation,
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _synthesize_registry(definitions: tuple, resident_names: frozenset[str]) -> OperationRegistry:
    specs: list[OperationSpec] = []
    for d in definitions:
        try:
            schema = json.loads(d.input_json)
            req = tuple(str(r) for r in (schema.get("required") or ()))
        except (TypeError, ValueError):
            req = ()
        mode = "direct" if d.name in resident_names else "propose_operation"
        specs.append(OperationSpec(
            name=d.name,
            entity=d.operation.entity,
            label=d.description or d.name,
            kind=f"typed_{d.operation.operation}",
            mode=mode,
            required=req,
            definition=d,
        ))
    return OperationRegistry(tuple(specs))


_CLEAR_INTENT_RE = re.compile(
    r"清空|置空|留空|(?:设|改|置|变|填)为空|清除|清掉|抹掉|抹除|擦掉|"
    r"删除|删掉|去掉|拿掉|移除|空字符串|"
    r'""|\'\'|“”|‘’|「」|『』|'
    r"\b(?:clear|empty|blank|unset|wipe|erase|remove|delete|null|none)\b",
    re.I,
)
_NEW_MUTATION_REQUEST_RE = re.compile(r"改成|改为|修改为|设为|更新为|新增|新建|创建")


class SkillWrites:
    """One turn's loaded Skills and the operations they let it propose."""

    def __init__(self, application, approvals, *, write_admission=None):
        self.runtime = application.business_tools
        self.operations = application.ports.operations
        self.approvals = approvals
        self.context = SkillContext(self.operations.skills)
        #: Shared with the write service: the runtime binds every write to one of these.
        self.loaded_ids: set[str] = set()
        self._resident_ids: set[str] = set()
        self.service = BusinessWriteService(self.runtime, approvals, self.loaded_ids,
                                            pipeline=WritePipeline(admission=write_admission))
        #: Proposals this turn completed, so that the same one is not asked for twice.
        self._completed: set[str] = set()
        default_ids = getattr(self.operations, "default_loaded_skill_ids", frozenset())
        if default_ids:
            offered_skills = {skill.skill_id for skill, _ in self.catalog()}
            for skill_id in sorted(default_ids):
                if skill_id in offered_skills:
                    self.context.load(skill_id)
                    self.loaded_ids.add(skill_id)
                    self._resident_ids.add(skill_id)

    def _actor_allowed_write_map(self) -> dict:
        """All write definitions allowed by deployment enablement and actor scopes."""
        if not self.approvals.mutations_enabled:
            return {}
        principal = self.approvals.principal
        if self.runtime.require_skill_for_writes:
            allowed: dict = {}
            for _skill, definitions in self.catalog():
                for d in definitions:
                    allowed.setdefault(d.name, d)
            return allowed
        names = {schema["function"]["name"] for schema in self.runtime.available_schemas(
            allow_mutations=self.approvals.mutations_enabled,
            actor_scopes=principal.scopes if principal is not None else (),
        )}
        return {d.name: d for d in self.operations.tools.definitions
                if d.effect == "write" and d.name in names}

    def _resident_operation_names(self) -> frozenset[str]:
        names: set[str] = set(getattr(self.operations, "resident_operations", frozenset()) or ())
        if self._resident_ids:
            names.update(self._offered(self._resident_ids).keys())
        resolve_reg = getattr(self.operations, "resolve_operation_registry", None)
        reg = resolve_reg() if callable(resolve_reg) else getattr(self.operations, "operation_registry", None)
        if reg is not None:
            names.update(reg.direct_tool_names())
        return frozenset(names)

    def resident_definitions(self) -> tuple:
        """Operations exposed directly as top-level tools at turn start."""
        if self.runtime.require_skill_for_writes:
            return tuple(self._offered(self._resident_ids).values()) if self._resident_ids else ()
        allowed = self._actor_allowed_write_map()
        resident = self._resident_operation_names()
        return tuple(d for name, d in allowed.items() if name in resident)

    def dedicated_definitions(self) -> tuple:
        """Non-resident write operations invoked via ``propose_operation``."""
        allowed = self._actor_allowed_write_map()
        resident = self._resident_operation_names()
        return tuple(d for name, d in allowed.items() if name not in resident)

    def dynamic_definitions(self) -> tuple:
        """Operations exposed by skills loaded dynamically mid-turn (legacy Skill mode)."""
        dynamic_ids = self.loaded_ids - self._resident_ids
        return tuple(self._offered(dynamic_ids).values()) if dynamic_ids else ()

    def has_operation_registry(self) -> bool:
        if not self._actor_allowed_write_map():
            return False
        resolve_reg = getattr(self.operations, "resolve_operation_registry", None)
        reg = resolve_reg() if callable(resolve_reg) else getattr(self.operations, "operation_registry", None)
        return reg is not None or bool(self.available_definitions())

    def operation_registry(self) -> OperationRegistry | None:
        """Actor-scoped OperationRegistry (filtered to actor-allowed write tool names)."""
        allowed = self._actor_allowed_write_map()
        if not allowed:
            return None
        resolve_reg = getattr(self.operations, "resolve_operation_registry", None)
        reg = resolve_reg() if callable(resolve_reg) else getattr(self.operations, "operation_registry", None)
        if reg is not None:
            return reg.filter_allowed(frozenset(allowed))
        return _synthesize_registry(tuple(allowed.values()), self._resident_operation_names())

    def spec_for_operation(self, operation: str, inputs: dict | None = None) -> OperationSpec | None:
        reg = self.operation_registry()
        if reg is None:
            return None
        entity = str(inputs.get("entity") or "") if isinstance(inputs, dict) else ""
        return reg.resolve(operation, entity=entity)

    def definition_for_operation(self, operation: str):
        return self._actor_allowed_write_map().get(str(operation or "").strip())

    def _offered(self, skill_ids) -> dict:
        """The write definitions these Skills support that this deployment and actor may use."""
        principal = self.approvals.principal
        names = {schema["function"]["name"] for schema in self.runtime.available_schemas(
            allow_mutations=self.approvals.mutations_enabled,
            actor_scopes=principal.scopes if principal is not None else (),
            loaded_ids=set(skill_ids))}
        supported = {name for skill in self.operations.skills.artifacts
                     if skill.skill_id in skill_ids for name in skill.write_operations}
        return {d.name: d for d in self.operations.tools.definitions
                if d.effect == "write" and d.name in names and d.name in supported}

    def catalog(self) -> tuple:
        """(Skill, its offered definitions) for every installed Skill that offers a write."""
        found = []
        for skill in self.operations.skills.artifacts:
            offered = self._offered({skill.skill_id})
            definitions = tuple(offered[name] for name in skill.write_operations if name in offered)
            if definitions:
                found.append((skill, definitions))
        return tuple(found)

    def load(self, skill_id: str, *, step: int):
        """Load one installed Skill into this turn; raises ValueError when it offers nothing."""
        if not isinstance(skill_id, str) or not self._offered({skill_id}):
            raise ValueError("no installed Skill of this identity offers an operation here")
        skill = self.context.load(skill_id)
        if skill_id not in self.loaded_ids:
            self.loaded_ids.add(skill_id)
            self.approvals.ledger.append("business_skill_loaded", step=step, skill_id=skill_id,
                                         skill_sha256=skill.artifact_sha256, side_effect_possible=False)
        return skill

    def resource(self, skill_id: str, path: str, *, step: int) -> str:
        text = self.context.read_resource(skill_id, path)
        skill = self.context.get_loaded(skill_id)
        self.approvals.ledger.append(
            "business_skill_resource_loaded", step=step, skill_id=skill_id,
            skill_sha256=skill.artifact_sha256, resource=path,
            resource_sha256=hashlib.sha256(text.encode()).hexdigest(), side_effect_possible=False)
        return text

    def definitions(self) -> tuple:
        """The operations the Skills loaded so far let this turn propose."""
        return tuple(self._offered(self.loaded_ids).values())

    def available_definitions(self) -> tuple:
        """Every offered write definition available to the current actor."""
        return tuple(self._actor_allowed_write_map().values())

    def owner_for_operation(self, operation: str):
        """Return the unique ``(skill, definition)`` supporting ``operation``, or None."""
        matches = [
            (skill, d)
            for skill, definitions in self.catalog()
            for d in definitions
            if d.name == operation
        ]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _validate_prepared_update(definition, inputs: dict, texts, proposal,
                                  existing_values: dict[str, tuple[str, ...]] | None = None) -> None:
        provenance_fn = getattr(definition.handler, "validate_provenance", None)
        if callable(provenance_fn):
            provenance_fn(inputs, tuple(texts), proposal, existing_values=existing_values)
        if definition.operation.operation != "update" or proposal.effect_projection is None:
            return
        before_map = json.loads(proposal.effect_projection.before_json)
        if not before_map:
            return
        changed_values = proposal.effect_projection.change.values
        prompt = texts[-1] if texts else ""
        prev_prompt = texts[-2] if len(texts) >= 2 and isinstance(texts[-2], str) else ""
        clear_intent = bool(
            _CLEAR_INTENT_RE.search(prompt)
            or (prev_prompt and not _NEW_MUTATION_REQUEST_RE.search(prompt)
                and _CLEAR_INTENT_RE.search(prev_prompt))
        )
        field_map = {path: target_field for path, _entity, target_field in definition.input_fields}
        for path in definition.literal_inputs:
            target = inputs
            keys = path.split(".")
            for key in keys[:-1]:
                target = target.get(key) if isinstance(target, dict) else None
            if not isinstance(target, dict) or keys[-1] not in target:
                continue
            value = target[keys[-1]]
            if not isinstance(value, str) or not value:
                continue
            app_field = field_map.get(path) or field_map.get(keys[-1]) or keys[-1]
            if not literal_supplied(value, texts):
                old_val = before_map.get(app_field, before_map.get(keys[-1]))
                allowed = (old_val,) if isinstance(old_val, str) else ()
                if not _existing_append_supplied(value, texts, allowed):
                    raise BusinessToolRequestError(
                        f"input.{path} must copy a value supplied by the person in full, preserving case"
                    )
        for app_field, new_val in changed_values.items():
            old_val = before_map.get(app_field)
            if append_overwrites_existing(prompt, app_field, old_val, new_val):
                raise BusinessToolRequestError(
                    f"用户要求在 {app_field} 中追加或补充内容，当前修改覆盖了原有内容；"
                    f"请先读取并保留目标记录该字段原值，再在其后追加本次内容。"
                )
            is_blank_clear = (
                (isinstance(new_val, str) and not new_val.strip())
                or (new_val is None and definition.operation.entity == "convention_record")
            )
            if old_val not in (None, "") and is_blank_clear and not clear_intent:
                raise BusinessToolRequestError(
                    f"字段 {app_field} 原有非空值，用户未要求清空该字段，不能擅自置空。"
                )

    def propose(self, operation: str, inputs: dict, *, step: int, texts,
                prefill_port=None, prefill_observation=None,
                existing_values: dict[str, tuple[str, ...]] | None = None,
                spec_decorator=None) -> OperationOutcome:
        """One proposed operation, to its verified result or to the reason it did not run.

        `texts` are the person's own messages: a registered literal input must copy one of
        them in full (or append user-supplied text to a read existing value on update).
        The expected change is the application's own reading of the inputs, and what it
        then prepares must be that change before anyone is asked.
        """
        ledger = self.approvals.ledger
        require_skill = bool(self.runtime.require_skill_for_writes)
        definition = (self._offered(self.loaded_ids).get(operation)
                      if require_skill else self.definition_for_operation(operation))
        supporting_skill_id = ""
        spec_digest = ""
        resolved_spec = None
        try:
            if definition is None:
                if require_skill:
                    raise BusinessToolRequestError("operation requires a loaded supporting Skill")
                raise BusinessToolRequestError("operation is not available for the current actor")
            if not isinstance(inputs, dict):
                raise BusinessToolRequestError("operation inputs must be an object")
            if require_skill:
                supporters = [skill.skill_id for skill in self.context.loaded
                              if operation in skill.write_operations]
                if len(supporters) != 1:
                    raise BusinessToolRequestError("operation requires exactly one loaded supporting Skill")
                supporting_skill_id = supporters[0]
            else:
                resolved_spec = self.spec_for_operation(operation, inputs)
                spec_digest = (resolved_spec.spec_sha256 if resolved_spec is not None
                               else _definition_fallback_digest(definition))
            key = canonical([operation, inputs])
            if key in self._completed:
                return OperationOutcome("repeated")
            validate_input(json.loads(definition.input_json), inputs)
            align_fn = getattr(definition.handler, "validate_intent_alignment", None)
            if callable(align_fn):
                align_fn(inputs, tuple(texts))
            require_literal_inputs(inputs, definition, texts, existing_values=existing_values)
            expected = (definition.effect_contract.project_inputs(inputs)
                        if definition.effect_contract is not None else None)
        except (BusinessToolError, ValueError) as exc:
            ledger.append("skill_operation_refused", step=step, tool=str(operation)[:64],
                          error_code=getattr(exc, "code", "skill_proposal"),
                          detail=str(exc)[:300], side_effect_possible=False)
            return OperationOutcome("refused", reason="agent_refused", error=exc)
        if spec_digest:
            ledger.append(
                "operation_spec_proposed",
                step=step,
                tool=operation,
                spec_sha256=spec_digest,
                entity=(resolved_spec.entity if resolved_spec is not None else definition.operation.entity),
                mode=(resolved_spec.mode if resolved_spec is not None else "direct"),
                side_effect_possible=False,
            )
        context = self.approvals.context(step, operation, hold_ms=self.approvals.approval_hold_ms)
        outcome = self.service.run(
            operation, inputs, step=step, context=context,
            skill_id=supporting_skill_id, expected=expected,
            prefill_port=prefill_port,
            prefill_observation=prefill_observation,
            check_proposal=lambda proposal: self._validate_prepared_update(
                definition, inputs, texts, proposal, existing_values=existing_values
            ),
            **({"spec_decorator": spec_decorator} if spec_decorator is not None else {}),
            **({"operation_spec_digest": spec_digest} if spec_digest else {}),
        )
        if outcome.state == "completed":
            self._completed.add(key)
            self.operations.invalidate_reads(frozenset({outcome.result.content.get("entity", "")}))
        elif outcome.error is not None and outcome.state != "indeterminate":
            ledger.append("skill_operation_refused", step=step, tool=operation,
                          error_code=getattr(outcome.error, "code", "skill_proposal"),
                          detail=str(outcome.error)[:300], asked=outcome.asked,
                          side_effect_possible=False)
        return outcome


__all__ = ["SkillWrites"]
