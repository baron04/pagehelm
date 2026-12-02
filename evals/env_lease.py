"""Portable atomic lease guard for dynamic 1..N evaluation environment slots.

Supports any slot identifier (positive integers like ``1, 2, 3`` or string names like
``"eval-a"``), auto-initializes the state file on first use (compatible with legacy
``version: 1`` state files), and provides dead-PID inspection and explicit lease reclaim.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import signal
import tempfile
import threading
import uuid
from typing import Iterable

_STATE_ROOT = (
    Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    / "web-operation-agent/eval-leases"
)
DEFAULT_LEASE_STATE_FILE = _STATE_ROOT / "env-state.json"
DEFAULT_LEASE_LOCK_FILE = _STATE_ROOT / "locks/env-state.lock"

_ACTIVE_GUARDS: list["EnvLeaseGuard"] = []
_ORIGINAL_HANDLERS: dict[int, object] = {}


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat()


def _normalize_slot(slot: int | str) -> str:
    if isinstance(slot, bool):
        raise ValueError(f"invalid_environment_slot: {slot!r}")
    if isinstance(slot, int):
        if slot < 1:
            raise ValueError(f"invalid_environment_slot: {slot!r}")
        return str(slot)
    if not isinstance(slot, str):
        raise ValueError(f"invalid_environment_slot: {slot!r}")
    text = slot.strip()
    if not text:
        raise ValueError(f"invalid_environment_slot: {slot!r}")
    if text.lstrip("+-").isdigit():
        if text.startswith(("-", "+")) or text.startswith("0"):
            raise ValueError(f"invalid_environment_slot: {slot!r}")
        return str(int(text))
    return text


def _slot_label(slot_key: str) -> str:
    return f"env{slot_key}" if slot_key.isdigit() else slot_key


def _pid_alive(pid: object) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _load_or_init_state(state_file: Path, *, create: bool = True) -> dict:
    if state_file.is_file():
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("version") not in (1, 2):
            raise RuntimeError(f"invalid_env_state_file: {state_file}")
        envs = data.get("environments")
        if not isinstance(envs, dict):
            raise RuntimeError(f"invalid_env_state_file: {state_file}")
        return data
    if not create:
        return {"version": 2, "environments": {}}
    state = {"version": 2, "environments": {}}
    _atomic_write(state_file, state)
    return state


def inspect_leases(
    *,
    state_file: Path = DEFAULT_LEASE_STATE_FILE,
    lock_file: Path = DEFAULT_LEASE_LOCK_FILE,
) -> dict[str, dict]:
    """Return all registered slot states annotated with ``pid_alive`` when occupied."""
    state_path = Path(state_file)
    lock_path = Path(lock_file)
    if not state_path.is_file():
        return {}
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        try:
            state = _load_or_init_state(state_path, create=False)
        finally:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
    out: dict[str, dict] = {}
    for key, entry in state["environments"].items():
        row = dict(entry) if isinstance(entry, dict) else {}
        if row.get("status") == "occupied":
            row["pid_alive"] = _pid_alive(row.get("pid"))
        out[key] = row
    return out


def reclaim_dead_lease(
    slot: int | str,
    *,
    reason: str,
    state_file: Path = DEFAULT_LEASE_STATE_FILE,
    lock_file: Path = DEFAULT_LEASE_LOCK_FILE,
) -> dict:
    """Safely release a stale slot lease whose owner PID is confirmed dead."""
    slot_key = _normalize_slot(slot)
    if not str(reason or "").strip():
        raise ValueError("reclaim_reason_required")
    state_path = Path(state_file)
    lock_path = Path(lock_file)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        try:
            state = _load_or_init_state(state_path, create=False)
            entry = state["environments"].get(slot_key)
            if not isinstance(entry, dict) or entry.get("status") != "occupied":
                raise RuntimeError(f"environment_not_occupied: {_slot_label(slot_key)}")
            old_pid = entry.get("pid")
            if _pid_alive(old_pid):
                raise RuntimeError(f"lease_owner_still_alive: {_slot_label(slot_key)} pid={old_pid}")
            old_exp = entry.get("experiment")
            entry.update(
                status="idle",
                experiment=None,
                last_experiment=old_exp,
                ended_at=_now_iso(),
                note=f"reclaimed dead lease (pid={old_pid}): {reason.strip()}",
            )
            entry.pop("token", None)
            entry.pop("pid", None)
            _atomic_write(state_path, state)
            return {
                "slot": slot_key,
                "previous_experiment": old_exp,
                "previous_pid": old_pid,
                "reason": reason.strip(),
            }
        finally:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)


class EnvLeaseGuard:
    """Enforce atomic exclusive leases over dynamic 1..N environment slots."""

    def __init__(
        self,
        envs: Iterable[int | str],
        *,
        experiment: str = "eval",
        lease_token: str | None = None,
        state_file: Path = DEFAULT_LEASE_STATE_FILE,
        lock_file: Path = DEFAULT_LEASE_LOCK_FILE,
        auto_init: bool = True,
    ):
        self.slots = tuple(dict.fromkeys(_normalize_slot(e) for e in envs))
        self.envs = tuple(int(s) if s.isdigit() else s for s in self.slots)
        self.experiment = experiment
        self.lease_token = lease_token
        self.state_file = Path(state_file)
        self.lock_file = Path(lock_file)
        self.auto_init = auto_init
        self._acquired_token: str | None = None
        self._prior_meta: dict[str, tuple[object, object]] = {}
        self._prev_handlers: dict[int, object] = {}

    @property
    def active_token(self) -> str | None:
        return self.lease_token or self._acquired_token

    @staticmethod
    def _atomic_write(path: Path, data: dict) -> None:
        _atomic_write(path, data)

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        if self not in _ACTIVE_GUARDS:
            _ACTIVE_GUARDS.append(self)
        if _ORIGINAL_HANDLERS:
            return

        def _handle(signum: int, _frame) -> None:
            for guard in list(_ACTIVE_GUARDS):
                guard.release()
            if signum == signal.SIGINT:
                raise KeyboardInterrupt
            raise SystemExit(128 + signum)

        for sig in (signal.SIGTERM, signal.SIGINT):
            _ORIGINAL_HANDLERS[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle)

    def _restore_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        if self in _ACTIVE_GUARDS:
            _ACTIVE_GUARDS.remove(self)
        if _ACTIVE_GUARDS or not _ORIGINAL_HANDLERS:
            return
        for sig, handler in list(_ORIGINAL_HANDLERS.items()):
            signal.signal(sig, handler)
        _ORIGINAL_HANDLERS.clear()

    def release(self) -> None:
        """Atomically release any lease acquired by this guard instance (idempotent)."""
        token = self._acquired_token
        if not token or not self.state_file.is_file():
            self._restore_signal_handlers()
            return
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_file.open("a", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
            try:
                state = _load_or_init_state(self.state_file, create=False)
                environments = state["environments"]
                stamp = _now_iso()
                changed = False
                for key in self.slots:
                    entry = environments.get(key)
                    if isinstance(entry, dict) and entry.get("token") == token:
                        snap, fp = self._prior_meta.get(key, (entry.get("snapshot"), entry.get("fingerprint")))
                        entry.update(
                            status="idle",
                            experiment=None,
                            last_experiment=self.experiment,
                            ended_at=stamp,
                            snapshot=snap,
                            fingerprint=fp,
                            note="lease released",
                        )
                        entry.pop("token", None)
                        entry.pop("pid", None)
                        changed = True
                if changed:
                    _atomic_write(self.state_file, state)
            finally:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
        self._acquired_token = None
        self._restore_signal_handlers()

    def __enter__(self) -> "EnvLeaseGuard":
        if not self.slots:
            return self
        if not self.auto_init and not self.state_file.is_file():
            raise RuntimeError(f"missing_env_state_file: {self.state_file}")
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_file.open("a", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
            try:
                state = _load_or_init_state(self.state_file, create=self.auto_init and not self.lease_token)
                environments = state["environments"]
                if self.lease_token:
                    changed = False
                    pid = os.getpid()
                    for key in self.slots:
                        entry = environments.get(key)
                        if (
                            not isinstance(entry, dict)
                            or entry.get("status") != "occupied"
                            or entry.get("token") != self.lease_token
                        ):
                            raise RuntimeError(
                                f"environment_lease_mismatch: {_slot_label(key)} "
                                f"status={entry.get('status') if isinstance(entry, dict) else None!r}"
                            )
                        if entry.get("pid") != pid:
                            entry["pid"] = pid
                            changed = True
                    if changed:
                        _atomic_write(self.state_file, state)
                    return self

                for key in self.slots:
                    entry = environments.get(key)
                    if entry is None:
                        if not self.auto_init:
                            raise RuntimeError(f"unknown_environment_slot: {_slot_label(key)}")
                        entry = {"status": "idle", "experiment": None}
                        environments[key] = entry
                    if not isinstance(entry, dict) or entry.get("status") != "idle":
                        raise RuntimeError(
                            f"environment_occupied: {_slot_label(key)} held by "
                            f"{entry.get('experiment') if isinstance(entry, dict) else None!r} "
                            f"pid={entry.get('pid') if isinstance(entry, dict) else None}"
                        )
                    self._prior_meta[key] = (entry.get("snapshot"), entry.get("fingerprint"))

                token = uuid.uuid4().hex
                stamp = _now_iso()
                for key in self.slots:
                    snap, fp = self._prior_meta[key]
                    environments[key] = {
                        "status": "occupied",
                        "experiment": self.experiment,
                        "pid": os.getpid(),
                        "token": token,
                        "started_at": stamp,
                        "snapshot": snap,
                        "fingerprint": fp,
                    }
                _atomic_write(self.state_file, state)
                self._acquired_token = token
            finally:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
        self._install_signal_handlers()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


__all__ = [
    "DEFAULT_LEASE_LOCK_FILE",
    "DEFAULT_LEASE_STATE_FILE",
    "EnvLeaseGuard",
    "inspect_leases",
    "reclaim_dead_lease",
]
