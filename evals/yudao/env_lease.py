"""Shared atomic lease guard for local Yudao reference environment slots (1..N).

Wraps :mod:`evals.env_lease` with the Yudao local cache defaults
(``.q0-cache/yudao-local/env-state.json``).
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

from evals.env_lease import (
    EnvLeaseGuard as _BaseEnvLeaseGuard,
    inspect_leases as _base_inspect_leases,
    reclaim_dead_lease as _base_reclaim_dead_lease,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LEASE_STATE_FILE = _REPO_ROOT / ".q0-cache/yudao-local/env-state.json"
DEFAULT_LEASE_LOCK_FILE = _REPO_ROOT / ".q0-cache/yudao-local/locks/env-state.lock"


def inspect_leases(
    *,
    state_file: Path = DEFAULT_LEASE_STATE_FILE,
    lock_file: Path = DEFAULT_LEASE_LOCK_FILE,
) -> dict[str, dict]:
    return _base_inspect_leases(state_file=state_file, lock_file=lock_file)


def reclaim_dead_lease(
    slot: int | str,
    *,
    reason: str,
    state_file: Path = DEFAULT_LEASE_STATE_FILE,
    lock_file: Path = DEFAULT_LEASE_LOCK_FILE,
) -> dict:
    return _base_reclaim_dead_lease(
        slot,
        reason=reason,
        state_file=state_file,
        lock_file=lock_file,
    )


class EnvLeaseGuard(_BaseEnvLeaseGuard):
    def __init__(
        self,
        envs: Iterable[int | str],
        *,
        experiment: str = "eval",
        lease_token: str | None = None,
        state_file: Path = DEFAULT_LEASE_STATE_FILE,
        lock_file: Path = DEFAULT_LEASE_LOCK_FILE,
        auto_init: bool = True,
    ) -> None:
        super().__init__(
            envs,
            experiment=experiment,
            lease_token=lease_token,
            state_file=state_file,
            lock_file=lock_file,
            auto_init=auto_init,
        )


__all__ = [
    "DEFAULT_LEASE_LOCK_FILE",
    "DEFAULT_LEASE_STATE_FILE",
    "EnvLeaseGuard",
    "inspect_leases",
    "reclaim_dead_lease",
]
