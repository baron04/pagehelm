"""Application-neutral evaluation harness utilities for PageHelm integrations.

Provides portable evaluation environment targets (local 1..N slots, ephemeral Compose,
or remote URL), write-safety auditing, 4-stratum start-route validation, simulated user
clarification, dual-blind adjudication + McNemar reporting, and Playwright trace capture.
"""
from __future__ import annotations

from evals.env_lease import (
    DEFAULT_LEASE_LOCK_FILE,
    DEFAULT_LEASE_STATE_FILE,
    EnvLeaseGuard,
    inspect_leases,
    reclaim_dead_lease,
)
from evals.harness.case_audit import audit_case
from evals.harness.route_strata import check_set_dir as check_route_strata
from evals.harness.targets import (
    EphemeralComposeTarget,
    EvalTarget,
    LocalSlotTarget,
    RemoteUrlTarget,
    TargetPool,
)

__all__ = [
    "DEFAULT_LEASE_LOCK_FILE",
    "DEFAULT_LEASE_STATE_FILE",
    "EnvLeaseGuard",
    "EphemeralComposeTarget",
    "EvalTarget",
    "LocalSlotTarget",
    "RemoteUrlTarget",
    "TargetPool",
    "audit_case",
    "check_route_strata",
    "inspect_leases",
    "reclaim_dead_lease",
]
