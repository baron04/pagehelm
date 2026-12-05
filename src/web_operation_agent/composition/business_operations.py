"""Optional business-operation port; the existing read GoalPort is unchanged."""
from __future__ import annotations

from typing import Callable, Protocol, runtime_checkable

from ..business.operation_spec import OperationRegistry
from ..business.tools.registry import ToolRegistry


@runtime_checkable
class BusinessOperationPort(Protocol):
    @property
    def tools(self) -> ToolRegistry: ...
    def invalidate_reads(self, entities: frozenset[str]) -> None: ...


class RegisteredOperations:
    def __init__(self, tools: ToolRegistry, invalidate_reads=None, *,
                 observed_mutation_operations: frozenset[str] = frozenset(),
                 operation_registry: OperationRegistry | None = None,
                 operation_registry_provider: Callable[[], OperationRegistry | None] | None = None,
                 resident_operations: frozenset[str] = frozenset()):
        if not isinstance(tools, ToolRegistry):
            raise TypeError("operations require installed ToolRegistry")
        if invalidate_reads is None:
            invalidate_reads = lambda _entities: None
        if not callable(invalidate_reads):
            raise TypeError("invalidate_reads must be callable")
        if operation_registry is not None and not isinstance(operation_registry, OperationRegistry):
            raise TypeError("operation_registry must be an OperationRegistry or None")
        if operation_registry_provider is not None and not callable(operation_registry_provider):
            raise TypeError("operation_registry_provider must be callable or None")
        if not isinstance(resident_operations, frozenset):
            raise TypeError("resident_operations must be a frozenset")
        self.tools, self._invalidate_reads = tools, invalidate_reads
        writes = frozenset(d.name for d in tools.definitions if d.effect == "write")
        if (not isinstance(observed_mutation_operations, frozenset)
                or not observed_mutation_operations <= writes):
            raise ValueError("observed mutation operations must name registered writes")
        if not resident_operations <= writes:
            raise ValueError("resident_operations must name registered writes")
        self.observed_mutation_operations = observed_mutation_operations
        self.operation_registry = operation_registry
        self._operation_registry_provider = operation_registry_provider
        self.resident_operations = resident_operations

    def resolve_operation_registry(self) -> OperationRegistry | None:
        if self._operation_registry_provider is not None:
            reg = self._operation_registry_provider()
            if reg is not None and not isinstance(reg, OperationRegistry):
                raise TypeError("operation_registry_provider must return OperationRegistry or None")
            return reg
        return self.operation_registry

    def invalidate_reads(self, entities): self._invalidate_reads(entities)
