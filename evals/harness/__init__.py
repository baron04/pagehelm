"""Application-neutral evaluation harness utilities for PageHelm integrations.

Provides portable evaluation environment targets (local 1..N slots, ephemeral Compose,
or remote URL), write-safety auditing, 4-stratum start-route validation, write-quota
and write-shape diversity validation, simulated user clarification, dual-blind
adjudication + McNemar reporting, Playwright trace capture, and a portable end-to-end
evaluation runner (``python -m evals.harness.run``).
"""
from __future__ import annotations

import importlib
from typing import Any

_EXPORTS: dict[str, tuple[str, str]] = {
    "DEFAULT_LEASE_LOCK_FILE": ("evals.env_lease", "DEFAULT_LEASE_LOCK_FILE"),
    "DEFAULT_LEASE_STATE_FILE": ("evals.env_lease", "DEFAULT_LEASE_STATE_FILE"),
    "EnvLeaseGuard": ("evals.env_lease", "EnvLeaseGuard"),
    "inspect_leases": ("evals.env_lease", "inspect_leases"),
    "reclaim_dead_lease": ("evals.env_lease", "reclaim_dead_lease"),
    "EphemeralComposeTarget": ("evals.harness.targets", "EphemeralComposeTarget"),
    "EvalTarget": ("evals.harness.targets", "EvalTarget"),
    "LocalSlotTarget": ("evals.harness.targets", "LocalSlotTarget"),
    "RemoteUrlTarget": ("evals.harness.targets", "RemoteUrlTarget"),
    "TargetPool": ("evals.harness.targets", "TargetPool"),
    "audit_case": ("evals.harness.case_audit", "audit_case"),
    "check_route_strata": ("evals.harness.route_strata", "check_set_dir"),
    "check_write_quota": ("evals.harness.write_quota", "check_set_dir"),
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    return getattr(mod, attr_name)
