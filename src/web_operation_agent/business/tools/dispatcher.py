"""Validated application tool catalog and fail-closed tool dispatch."""
from __future__ import annotations

import hashlib
import inspect
import json
import re
import threading
import time
import uuid
from dataclasses import replace
from typing import Callable

from ...state.identity import OperationContext, PrincipalError
from ..errors import (BusinessMutationBlockedError, BusinessMutationIndeterminate,
                      BusinessToolContractError, BusinessToolDispatchError,
                      BusinessToolError, BusinessToolIdentityError,
                      BusinessToolPermissionError, BusinessToolRequestError,
                      BusinessToolUnavailableError)
from ..mutation import (MemoryMutationJournal, MutationClaimError, MutationJournal,
                        MutationJournalDurability, MutationJournalError)
from .contracts import (_DATA_CLASS, _TOOL_NAME, BusinessDataClassifier,
                        BusinessMutationProposal, BusinessMutationSpec,
                        BusinessPostconditionVerifier, BusinessRouteValidator,
                        BusinessToolExecutor, BusinessToolResult, ForbiddenOperation,
                        MutationPostcondition, ToolOperation)


def _answer_labels(tables: dict) -> dict[str, dict[str, str]]:
    """What the application calls its fields and scopes in each reader language."""
    if not isinstance(tables, dict) or len(tables) > 8:
        raise ValueError("answer labels must map at most eight languages to tables")
    checked = {}
    for language, table in tables.items():
        if (not isinstance(language, str) or not re.fullmatch(r"[a-z]{2}(?:-[A-Z]{2})?", language)
                or not isinstance(table, dict) or len(table) > 500):
            raise ValueError("an answer label table is keyed by a language tag and bounded")
        for key, value in table.items():
            if not all(isinstance(text, str) and 0 < len(text.strip()) <= 200
                       and not re.search(r"[\x00-\x1f\x7f]", text) for text in (key, value)):
                raise ValueError("answer labels are short single-line text")
        checked[language] = dict(table)
    return checked


class BusinessToolRuntime:
    """Validated application tool catalog and fail-closed tool dispatch."""

    def __init__(self, executor: BusinessToolExecutor,
                 *, application_id: str = "",
                 required_scopes: dict[str, str] | None = None,
                 mutation_journal: MutationJournal | None = None,
                 data_classifier: BusinessDataClassifier | None = None,
                 postcondition_verifier: BusinessPostconditionVerifier | None = None,
                 route_validator: BusinessRouteValidator | None = None,
                 max_pending_mutations: int = 1_000,
                 operations: dict[str, ToolOperation] | None = None,
                 forbidden_operations: tuple[ForbiddenOperation, ...] = (),
                 answer_labels: dict[str, dict[str, str]] | None = None,
                 numeric_goal_binding: bool = False,
                 mutation_dispatch_enabled: bool = True,
                 operation_registry=None,
                 operation_registry_provider=None):
        if type(mutation_dispatch_enabled) is not bool:
            raise TypeError("mutation_dispatch_enabled must be boolean")
        self._mutation_dispatch_enabled = mutation_dispatch_enabled
        from ..operation_spec import OperationRegistry
        if operation_registry is not None and not isinstance(operation_registry, OperationRegistry):
            raise TypeError("operation_registry must be an OperationRegistry")
        if operation_registry_provider is not None and not callable(operation_registry_provider):
            raise TypeError("operation_registry_provider must be callable")
        self._operation_registry = operation_registry
        self._operation_registry_provider = operation_registry_provider
        if not isinstance(numeric_goal_binding, bool):
            raise TypeError("numeric_goal_binding must be a boolean")
        self.numeric_goal_binding = numeric_goal_binding
        schemas: dict[str, dict] = {}
        for schema in executor.tool_schemas():
            if not isinstance(schema, dict) or schema.get("type") != "function":
                raise ValueError("business tool schema must have type=function")
            function = schema.get("function")
            name = function.get("name") if isinstance(function, dict) else None
            if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name):
                raise ValueError("business tool name is invalid")
            if name in schemas:
                raise ValueError("business tool names must be unique")
            if not isinstance(function.get("parameters"), dict):
                raise ValueError("business tool schema requires parameters")
            schemas[name] = schema
        effects = executor.tool_effects()
        if (not isinstance(effects, dict) or set(effects) != set(schemas)
                or any(value not in {"read", "write"} for value in effects.values())):
            raise ValueError("executor must declare one read/write effect for every tool")
        if application_id and not re.fullmatch(r"[a-z][a-z0-9.-]{2,79}", application_id):
            raise ValueError("business tool application_id is invalid")
        scopes = dict(required_scopes or {})
        if scopes and set(scopes) != set(schemas):
            raise ValueError("required_scopes must declare every business tool")
        if any(not isinstance(scope, str) or not re.fullmatch(
                r"[a-z][a-z0-9:._-]{1,99}", scope) for scope in scopes.values()):
            raise ValueError("business tool required scope is invalid")
        if (isinstance(max_pending_mutations, bool)
                or not isinstance(max_pending_mutations, int)
                or not 1 <= max_pending_mutations <= 100_000):
            raise ValueError("max_pending_mutations must be an integer from 1 to 100000")
        self._schemas = schemas
        self._effects = dict(effects)
        self._executor = executor
        if data_classifier is not None:
            if (not callable(getattr(data_classifier, "classify", None))
                    or getattr(data_classifier, "tool_names", None) != frozenset(schemas)):
                raise TypeError(
                    "data_classifier must classify every business tool")
        write_tools = frozenset(
            name for name, effect in effects.items() if effect == "write")
        if postcondition_verifier is not None:
            if (not callable(getattr(postcondition_verifier, "verify", None))
                    or getattr(postcondition_verifier, "supported_tools", None) != write_tools):
                raise TypeError(
                    "postcondition_verifier must verify every mutation tool")
        self._operations = self._validated_operations(
            operations, forbidden_operations, schemas, effects)
        self._forbidden_operations = tuple(forbidden_operations)
        self._data_classifier = data_classifier
        self._postcondition_verifier = postcondition_verifier
        if route_validator is not None and not isinstance(
                route_validator, BusinessRouteValidator):
            raise TypeError("route_validator must provide validate_tool_route")
        self._route_validator = route_validator
        self.application_id = application_id
        self.answer_labels = _answer_labels(answer_labels or {})
        self._required_scopes = scopes
        self._mutation_journal = (mutation_journal
                                  if mutation_journal is not None
                                  else MemoryMutationJournal())
        if any(not callable(getattr(self._mutation_journal, method, None))
               for method in ("register", "claim", "finish", "get")):
            raise TypeError("mutation_journal does not implement the journal contract")
        durability = getattr(self._mutation_journal, "durability", None)
        if not isinstance(durability, MutationJournalDurability):
            raise TypeError(
                "mutation_journal must declare a MutationJournalDurability")
        self._mutation_journal_durability = durability
        self._max_pending_mutations = max_pending_mutations
        self._mutation_lock = threading.RLock()
        self._prepared_mutations: dict[
            str, tuple[BusinessMutationProposal, int, bool]] = {}

    @property
    def mutation_journal(self) -> MutationJournal:
        """The mutation journal backing prepare/claim/finish and reconciliation."""
        return self._mutation_journal

    @classmethod
    def from_registry(cls, registry, **kwargs):
        from .registry import ToolRegistry
        if not isinstance(registry, ToolRegistry):
            raise TypeError("registry must contain installed tool definitions")
        return cls(registry,
                   required_scopes={t.name: t.scope for t in registry.definitions},
                   operations={t.name: t.operation for t in registry.definitions}, **kwargs)

    @property
    def tool_names(self) -> frozenset[str]:
        return frozenset(self._schemas)

    @property
    def has_mutations(self) -> bool:
        return "write" in self._effects.values()

    @property
    def mutation_tool_names(self) -> frozenset[str]:
        return frozenset(
            name for name, effect in self._effects.items() if effect == "write")

    @property
    def read_tool_names(self) -> frozenset[str]:
        return frozenset(
            name for name, effect in self._effects.items() if effect == "read")

    @property
    def required_scopes(self) -> dict[str, str]:
        return dict(self._required_scopes)

    @property
    def mutation_journal_durability(self) -> MutationJournalDurability:
        return self._mutation_journal_durability

    @property
    def data_classifier(self) -> BusinessDataClassifier | None:
        return self._data_classifier

    @property
    def postcondition_verifier(self) -> BusinessPostconditionVerifier | None:
        return self._postcondition_verifier

    @property
    def route_validator(self) -> BusinessRouteValidator | None:
        return self._route_validator

    @staticmethod
    def _validated_operations(operations, forbidden, schemas, effects) -> dict:
        """Classify every tool by entity and operation, and refuse a forbidden capability.

        The check is here rather than at dispatch because a capability this deployment
        forbids should not exist in a session at all: a Skill that declares one refuses the
        catalog, with the rule and the tool named, instead of failing the one turn that
        happens to call it.
        """
        if not isinstance(forbidden, tuple) or any(
                not isinstance(rule, ForbiddenOperation) for rule in forbidden):
            raise TypeError("forbidden_operations must be ForbiddenOperation values")
        if operations is None:
            if forbidden:
                raise ValueError(
                    "forbidden operations require an entity and operation for every tool")
            return {}
        if (not isinstance(operations, dict)
                or any(not isinstance(value, ToolOperation) for value in operations.values())):
            raise TypeError("operations must map every tool to a ToolOperation")
        if set(operations) != set(schemas):
            raise ValueError("operations must classify every business tool")
        for name, operation in operations.items():
            if operation.reads_only != (effects[name] == "read"):
                raise ValueError(
                    f"business tool {name} is declared {effects[name]} but classified "
                    f"{operation.operation}")
            for rule in forbidden:
                if rule.matches(operation):
                    raise ValueError(
                        f"business tool {name} performs {rule}, which this deployment "
                        "forbids")
        return dict(operations)

    @property
    def operations(self) -> dict:
        """What each tool does, by entity and operation; empty when none was declared."""
        return dict(self._operations)

    def _classify_result(self, name: str, result: BusinessToolResult) -> BusinessToolResult:
        if self._route_validator is not None:
            try:
                for route in result.allowed_routes:
                    self._route_validator.validate_tool_route(route)
            except Exception as exc:
                raise BusinessToolContractError(
                    "application returned a route outside its adapter contract") from exc
        operation = self._operations.get(name)
        if operation is not None:
            # The server's own words for what this call did, beside whatever the
            # application chose to report about itself.
            result = replace(result, audit={**result.audit,
                                            "server_entity": operation.entity,
                                            "server_operation": operation.operation})
        if self._data_classifier is None:
            return result
        try:
            classes = self._data_classifier.classify(name, result)
        except BusinessToolError:
            raise
        except Exception as exc:
            raise BusinessToolContractError(
                "application data classification failed") from exc
        if (not isinstance(classes, tuple)
                or len(classes) != len(set(classes))
                or any(not isinstance(item, str) or not _DATA_CLASS.fullmatch(item)
                       for item in classes)):
            raise BusinessToolContractError(
                "application data classifier returned invalid classes")
        return replace(result, data_classes=classes)

    def time_zone(self) -> str:
        """The zone the application says its signed-in user is in, as an IANA name.

        The host passes it to the turn so relative dates mean the person's days. An adapter
        that does not know one answers "", and the turn then says nothing about the clock
        rather than claiming UTC is where they are.
        """
        reader = getattr(self._executor, "time_zone", None)
        if not callable(reader):
            return ""
        try:
            zone = reader()
        except Exception:  # an adapter fault must not stop the turn before it starts
            return ""
        return zone if isinstance(zone, str) and len(zone) <= 64 else ""

    @property
    def catalog_manifest(self) -> dict:
        """Return a versioned, non-secret description of installed tools."""
        tools = [{
            "name": name,
            "effect": self._effects[name],
            "required_scope": self._required_scopes.get(name, ""),
            "schema_sha256": hashlib.sha256(json.dumps(
                self._schemas[name], ensure_ascii=False, sort_keys=True,
                separators=(",", ":"), allow_nan=False,
            ).encode("utf-8")).hexdigest(),
        } for name in sorted(self._schemas)]
        return {"schema_version": 1, "tools": tools}

    @property
    def catalog_sha256(self) -> str:
        encoded = json.dumps(
            self.catalog_manifest, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def available_schemas(self, *, allow_mutations: bool,
                          actor_scopes: tuple[str, ...] | None = None,
                          writes: frozenset[str] | None = None) -> list[dict]:
        """Offer deployed tools allowed by this turn.

        Dispatch independently rechecks the live operation context; schema filtering is
        only a bounded discovery surface, not an authorization decision.
        """
        if not isinstance(allow_mutations, bool):
            raise TypeError("allow_mutations must be a boolean")
        scopes = None if actor_scopes is None else set(actor_scopes)
        return [self._schemas[name] for name in sorted(self._schemas)
                if (self._effects[name] == "read"
                    or allow_mutations and (writes is None or name in writes))
                and (scopes is None or not self._required_scopes.get(name)
                     or self._required_scopes[name] in scopes)]

    def is_mutation(self, name: str) -> bool:
        return self._effects.get(name) == "write"

    def _forget_mutation(self, digest: str) -> None:
        with self._mutation_lock:
            self._prepared_mutations.pop(digest, None)

    def _validate_call(self, name: str, args: object,
                       context: OperationContext | None = None) -> dict:
        if name not in self._schemas:
            raise BusinessToolRequestError("unknown business tool")
        if not isinstance(args, dict):
            raise BusinessToolRequestError("business tool arguments must be an object")
        if context is not None:
            if not isinstance(context, OperationContext):
                raise BusinessToolIdentityError(
                    "business tool operation context is invalid")
            try:
                context.require_live(application_id=self.application_id or None)
            except PrincipalError as exc:
                raise BusinessToolIdentityError(str(exc)) from exc
            required_scope = self._required_scopes.get(name)
            if required_scope and required_scope not in context.principal.scopes:
                raise BusinessToolPermissionError(
                    "the current actor is not permitted to use this business tool",
                    layer="tool_authorization", required_scope=required_scope)
        return args

    def execute(self, name: str, args: object, *,
                context: OperationContext | None = None) -> BusinessToolResult:
        args = self._validate_call(name, args, context)
        if self.is_mutation(name):
            raise BusinessToolRequestError(
                "business mutation requires explicit approval")
        try:
            result = (self._executor.execute(name, args)
                      if context is None
                      else self._executor.execute(name, args, context=context))
        except BusinessToolError:
            raise
        except Exception as exc:
            raise BusinessToolUnavailableError(
                f"business tool failed: {type(exc).__name__}") from exc
        if not isinstance(result, BusinessToolResult):
            raise BusinessToolContractError(
                "business tool returned an invalid result")
        return self._classify_result(name, result)

    def _resolve_operation_spec(self, name: str, args: object = None):
        reg = (self._operation_registry_provider()
               if self._operation_registry_provider is not None
               else self._operation_registry)
        if reg is None:
            return None
        entity = str(args.get("entity") or "") if isinstance(args, dict) else ""
        return reg.resolve(name, entity=entity)

    def prepare_mutation(self, name: str, args: object, *,
                         context: OperationContext | None = None,
                         spec_decorator=None,
                         operation_spec_digest: str = "",
                         ) -> BusinessMutationProposal:
        args = self._validate_call(name, args, context)
        if not self.is_mutation(name):
            raise BusinessToolRequestError("business tool is read-only")
        resolved_spec = self._resolve_operation_spec(name, args)
        if resolved_spec is not None:
            if operation_spec_digest and operation_spec_digest != resolved_spec.spec_sha256:
                raise BusinessToolRequestError("write OperationSpec digest does not match registered spec")
            operation_spec_digest = resolved_spec.spec_sha256
        try:
            spec = (self._executor.prepare_mutation(name, args)
                    if context is None
                    else self._executor.prepare_mutation(
                        name, args, context=context))
        except BusinessToolError:
            raise
        except Exception as exc:
            raise BusinessToolUnavailableError(
                f"business mutation preparation failed: {type(exc).__name__}") from exc
        if not isinstance(spec, BusinessMutationSpec):
            raise BusinessToolContractError(
                "business mutation preparation returned an invalid result")
        if resolved_spec is None:
            post_spec = self._resolve_operation_spec(name, spec.args) or self._resolve_operation_spec(name, args)
            if post_spec is not None:
                resolved_spec = post_spec
                operation_spec_digest = post_spec.spec_sha256
        spec_bound_in_registry = resolved_spec is not None
        if spec_decorator is not None:
            spec = spec_decorator(spec)
            if not isinstance(spec, BusinessMutationSpec):
                raise BusinessToolContractError(
                    "business mutation spec decorator returned an invalid result")
        now_ms = int(time.time() * 1000)
        proposal = BusinessMutationProposal(
            tool=name, args=spec.args, effect=spec.effect, targets=spec.targets,
            nonce=uuid.uuid4().hex,
            operation_context_digest=(context.binding_digest if context else ""),
            details=spec.details,
            effect_projection=spec.effect_projection,
            operation_spec_digest=operation_spec_digest)
        principal = context.principal if context is not None else None
        key_payload = [self.application_id, name,
                       principal.tenant_id if principal else "",
                       principal.workspace_id if principal else "",
                       principal.actor_id if principal else "",
                       spec.reconcile_key or spec.args]
        business_key = hashlib.sha256(json.dumps(
            key_payload, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")).encode()).hexdigest()
        expires_at = context.expires_at if context is not None else now_ms + 10 * 60 * 1000
        with self._mutation_lock:
            expired = [digest for digest, (_proposal, item_expires_at, _bound)
                       in self._prepared_mutations.items()
                       if item_expires_at <= now_ms]
            for digest in expired:
                self._prepared_mutations.pop(digest, None)
            if len(self._prepared_mutations) >= self._max_pending_mutations:
                raise BusinessToolError(
                    "too many business mutations are awaiting a decision")
            try:
                self._mutation_journal.register(
                    proposal.content_digest, proposal.operation_context_digest,
                    expires_at=expires_at, now_ms=now_ms, business_key=business_key,
                    reconciliation={"application_id": self.application_id, "tool": name,
                                    "args": (spec.reconciliation if spec.reconciliation is not None else spec.args),
                                    "identity": ({key: value for key, value in
                                        principal.audit_projection().items() if key in {
                                            "tenant_digest", "workspace_digest", "actor_digest"}}
                                        if principal else {})})
            except MutationJournalError as exc:
                raise BusinessToolError(str(exc)) from exc
            self._prepared_mutations[proposal.content_digest] = (proposal, expires_at, spec_bound_in_registry)
        return proposal

    def execute_mutation(self, proposal: BusinessMutationProposal,
                         approved_digest: str, *,
                         context: OperationContext | None = None,
                         on_claimed: Callable[[], None] | None = None) -> BusinessToolResult:
        if not self._mutation_dispatch_enabled:
            raise BusinessMutationBlockedError("mutation dispatch is disabled for preparation",
                                               reason="preparation_only")
        if not isinstance(proposal, BusinessMutationProposal):
            raise BusinessToolError("business mutation proposal is invalid")
        digest = proposal.content_digest
        with self._mutation_lock:
            prepared_entry = self._prepared_mutations.get(digest)
            prepared = prepared_entry[0] if prepared_entry is not None else None
            if prepared != proposal or approved_digest != digest:
                prior = self._mutation_journal.get(digest)
                if prepared is None and prior is not None and prior.state != "prepared":
                    raise BusinessMutationBlockedError(
                        f"business mutation proposal is already {prior.state}",
                        reason="already_consumed", state=prior.state)
                raise BusinessToolError(
                    "business mutation approval does not match the proposal")
            self._validate_call(proposal.tool, proposal.args, context)
            if proposal.operation_spec_digest:
                spec_bound = bool(prepared_entry[2]) if prepared_entry is not None and len(prepared_entry) >= 3 else False
                live_spec = self._resolve_operation_spec(proposal.tool, proposal.args)
                if spec_bound:
                    if live_spec is None or live_spec.spec_sha256 != proposal.operation_spec_digest:
                        raise BusinessToolRequestError("write OperationSpec binding is no longer valid")
                elif live_spec is not None and live_spec.spec_sha256 != proposal.operation_spec_digest:
                    raise BusinessToolRequestError("write OperationSpec binding is no longer valid")
            context_digest = context.binding_digest if context is not None else ""
            if proposal.operation_context_digest != context_digest:
                raise BusinessToolError(
                    "business mutation belongs to another operation context")
            if not self.is_mutation(proposal.tool):
                raise BusinessToolError(
                    "business mutation proposal names a read-only tool")
            # Claim atomically before dispatch. A competing caller, process restart, timeout,
            # or malformed acknowledgement cannot make the same proposal eligible again.
            if on_claimed is not None and not callable(on_claimed):
                raise TypeError("on_claimed must be callable or None")
            try:
                claim_params = inspect.signature(self._mutation_journal.claim).parameters
                if "dispatch_lease_expires_at" in claim_params:
                    self._mutation_journal.claim(
                        digest, proposal.operation_context_digest,
                        dispatch_lease_expires_at=prepared_entry[1])
                else:
                    self._mutation_journal.claim(
                        digest, proposal.operation_context_digest)
            except MutationClaimError as exc:
                raise BusinessMutationBlockedError(
                    str(exc), reason=exc.reason, state=exc.state) from exc
            except MutationJournalError as exc:
                raise BusinessToolError(str(exc)) from exc
            if on_claimed is not None:
                try:
                    on_claimed()
                except Exception as exc:
                    # Nothing reached the application yet.  Release the key with a definite
                    # failed outcome rather than leaving a false in-flight write behind.
                    try:
                        self._mutation_journal.finish(digest, "failed")
                    except MutationJournalError:
                        pass
                    self._forget_mutation(digest)
                    raise BusinessToolUnavailableError(
                        "mutation dispatch audit could not be recorded") from exc
        try:
            result = (self._executor.execute_mutation(proposal.tool, proposal.args)
                      if context is None
                      else self._executor.execute_mutation(
                          proposal.tool, proposal.args, context=context))
        except BusinessToolDispatchError as exc:
            try:
                self._mutation_journal.finish(
                    digest, "indeterminate", reconciliation={"phase": "dispatch"})
            except MutationJournalError:
                pass
            self._forget_mutation(digest)
            raise BusinessMutationIndeterminate(
                "business mutation transport returned no safe outcome",
                phase="dispatch") from exc
        except BusinessToolError:
            try:
                self._mutation_journal.finish(digest, "failed")
            except MutationJournalError:
                pass
            self._forget_mutation(digest)
            raise
        except BusinessMutationIndeterminate as exc:
            try:
                self._mutation_journal.finish(
                    digest, "indeterminate", reconciliation=exc.reconciliation)
            except MutationJournalError:
                pass
            self._forget_mutation(digest)
            raise
        except Exception as exc:
            try:
                self._mutation_journal.finish(
                    digest, "indeterminate", reconciliation={"phase": "dispatch"})
            except MutationJournalError:
                pass
            self._forget_mutation(digest)
            raise BusinessMutationIndeterminate(
                f"business mutation outcome is unknown: {type(exc).__name__}",
                phase="dispatch") from exc
        if not isinstance(result, BusinessToolResult):
            try:
                self._mutation_journal.finish(digest, "indeterminate")
            except MutationJournalError:
                pass
            self._forget_mutation(digest)
            raise BusinessMutationIndeterminate(
                "business mutation returned an invalid acknowledgement")
        try:
            result = self._classify_result(proposal.tool, result)
            if proposal.effect_projection is not None:
                proposal.effect_projection.require_receipt(result.content)
            if self._postcondition_verifier is not None:
                postcondition = self._postcondition_verifier.verify(
                    proposal.tool, proposal.args, result, context=context)
                if not isinstance(postcondition, MutationPostcondition):
                    raise BusinessToolContractError(
                        "application postcondition verifier returned an invalid verdict")
                if not postcondition.verified:
                    raise BusinessMutationIndeterminate(
                        "business mutation postcondition was not verified")
                result = replace(result, audit={
                    **result.audit,
                    "postcondition": {
                        "code": postcondition.code,
                        "verified": True,
                        "evidence": postcondition.evidence,
                    },
                })
        except BusinessMutationIndeterminate as exc:
            try:
                self._mutation_journal.finish(
                    digest, "indeterminate", reconciliation=exc.reconciliation)
            except MutationJournalError:
                pass
            self._forget_mutation(digest)
            raise
        except Exception as exc:
            try:
                self._mutation_journal.finish(
                    digest, "indeterminate", reconciliation={"phase": "postcondition"})
            except MutationJournalError:
                pass
            self._forget_mutation(digest)
            raise BusinessMutationIndeterminate(
                "business mutation postcondition verification failed",
                phase="postcondition") from exc
        try:
            self._mutation_journal.finish(
                digest, "completed", result_digest=result.content_digest)
        except MutationJournalError as exc:
            self._forget_mutation(digest)
            raise BusinessMutationIndeterminate(
                "business mutation completed but its durable outcome was not recorded") from exc
        self._forget_mutation(digest)
        return result
