"""Portable evaluation target abstractions decoupled from fixed dual-env hosts.

Three target backends share a single :class:`EvalTarget` contract:
- :class:`LocalSlotTarget`: local Compose slot ``1..N`` (defaults to 1 slot, extends via ``--env N``)
  with atomic :class:`~evals.env_lease.EnvLeaseGuard` coordination.
- :class:`EphemeralComposeTarget`: CI/server ephemeral Compose stack allocated on a free loopback
  port and destroyed via ``docker compose down -v`` on teardown.
- :class:`RemoteUrlTarget`: externally hosted test instance accessed solely by ``origin`` and an
  optional shell reset hook, with zero Docker dependency.

:class:`TargetPool` automatically scales concurrency to ``len(targets)``: a single laptop slot runs
work serially, while N slots or ephemeral workers run N tasks in parallel with identical code.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
from typing import Callable, Iterable, Protocol, Sequence, TypeVar
import urllib.request
import uuid

from evals.env_lease import (
    DEFAULT_LEASE_LOCK_FILE,
    DEFAULT_LEASE_STATE_FILE,
    EnvLeaseGuard,
)

T = TypeVar("T")
R = TypeVar("R")


def find_free_loopback_port() -> int:
    """Bind an ephemeral loopback port and return its number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class EvalTarget(Protocol):
    """Application-neutral runtime target for executing evaluation cases."""

    @property
    def target_id(self) -> str: ...

    @property
    def origin(self) -> str: ...

    def acquire(self, experiment: str) -> None: ...

    def release(self) -> None: ...

    def reset(self, *, mode: str = "warm", snapshot: str | None = None) -> None: ...

    def health_check(self, timeout_s: float = 5.0) -> bool: ...


@dataclass
class LocalSlotTarget:
    """A persistent local Docker Compose slot ``1..N`` coordinated via :class:`EnvLeaseGuard`."""

    slot: int
    port_base: int | None = None
    port_override: int | None = None
    project_prefix: str = "woa-eval-env"
    state_root: Path | None = None
    resource_mode: str = "auto"
    health_path: str = "/woa-agent/readyz"
    lease_state_file: Path = DEFAULT_LEASE_STATE_FILE
    lease_lock_file: Path = DEFAULT_LEASE_LOCK_FILE
    lease_token: str | None = None
    reset_fn: Callable[["LocalSlotTarget", str, str | None], None] | None = None
    _guard: EnvLeaseGuard | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if isinstance(self.slot, bool) or not isinstance(self.slot, int) or self.slot < 1:
            raise ValueError(f"slot must be a positive integer, got {self.slot!r}")
        if self.port_override is not None:
            if (
                isinstance(self.port_override, bool)
                or not isinstance(self.port_override, int)
                or not (1 <= self.port_override <= 65535)
            ):
                raise ValueError(f"port_override must be in 1..65535, got {self.port_override!r}")
        if self.port_base is not None and (
            isinstance(self.port_base, bool) or not isinstance(self.port_base, int) or self.port_base < 0
        ):
            raise ValueError(f"port_base must be a non-negative integer, got {self.port_base!r}")
        _ = self.port

    @property
    def target_id(self) -> str:
        return f"local-slot-{self.slot}"

    @property
    def port(self) -> int:
        if self.port_override is not None:
            return self.port_override
        if self.port_base is not None:
            base = self.port_base
        else:
            raw = os.environ.get("WOA_LOCAL_PORT_BASE", "").strip()
            if raw:
                try:
                    base = int(raw)
                except ValueError as exc:
                    raise ValueError(f"invalid WOA_LOCAL_PORT_BASE: {raw!r}") from exc
            else:
                base = 40000
        resolved = base + self.slot
        if not (1 <= resolved <= 65535):
            raise ValueError(f"resolved port out of range 1..65535: {resolved}")
        return resolved

    @property
    def origin(self) -> str:
        return f"http://localhost:{self.port}"

    @property
    def compose_project(self) -> str:
        return f"{self.project_prefix}{self.slot}"

    @property
    def state_dir(self) -> Path:
        root = self.state_root or (
            Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
            / "web-operation-agent/eval"
        )
        return root / f"env{self.slot}"

    def acquire(self, experiment: str) -> None:
        if self._guard is not None:
            return
        guard = EnvLeaseGuard(
            (self.slot,),
            experiment=experiment,
            lease_token=self.lease_token,
            state_file=self.lease_state_file,
            lock_file=self.lease_lock_file,
        )
        guard.__enter__()
        self._guard = guard

    def release(self) -> None:
        if self._guard is not None:
            self._guard.release()
            self._guard = None

    def reset(self, *, mode: str = "warm", snapshot: str | None = None) -> None:
        if self.reset_fn is not None:
            self.reset_fn(self, mode, snapshot)

    def health_check(self, timeout_s: float = 5.0) -> bool:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(self.origin + self.health_path, timeout=timeout_s) as resp:
                return 200 <= resp.status < 300
        except OSError:
            return False


@dataclass
class EphemeralComposeTarget:
    """Ephemeral Docker Compose target created per run and removed cleanly on release."""

    compose_files: tuple[Path, ...]
    project_prefix: str = "woa-eval-eph"
    port: int = 0
    env_vars: dict[str, str] = field(default_factory=dict)
    cwd: Path | None = None
    health_path: str = "/woa-agent/readyz"
    compose_timeout_s: float = 300.0
    reset_fn: Callable[["EphemeralComposeTarget", str, str | None], None] | None = None
    _project: str = field(default="", init=False)
    _bound_port: int = field(default=0, init=False)
    _started: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self._project = f"{self.project_prefix}-{uuid.uuid4().hex[:8]}"
        self._bound_port = self.port or find_free_loopback_port()

    @property
    def target_id(self) -> str:
        return self._project

    @property
    def compose_project(self) -> str:
        return self._project

    @property
    def origin(self) -> str:
        return f"http://localhost:{self._bound_port}"

    def _compose_cmd(self, *args: str) -> list[str]:
        cmd = ["docker", "compose", "-p", self._project]
        for cf in self.compose_files:
            cmd.extend(["-f", str(cf)])
        cmd.extend(args)
        return cmd

    def _compose_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(self.env_vars)
        env["LOCAL_PUBLIC_PORT"] = str(self._bound_port)
        env["LOCAL_PUBLIC_ORIGIN"] = self.origin
        return env

    def acquire(self, experiment: str) -> None:
        del experiment
        if self._started:
            return
        try:
            subprocess.run(
                self._compose_cmd("up", "-d"),
                cwd=self.cwd,
                env=self._compose_env(),
                check=True,
                timeout=self.compose_timeout_s,
            )
        except BaseException:
            subprocess.run(
                self._compose_cmd("down", "-v", "--remove-orphans"),
                cwd=self.cwd,
                env=self._compose_env(),
                check=False,
                timeout=self.compose_timeout_s,
            )
            raise
        self._started = True

    def release(self) -> None:
        if not self._started:
            return
        try:
            subprocess.run(
                self._compose_cmd("down", "-v", "--remove-orphans"),
                cwd=self.cwd,
                env=self._compose_env(),
                check=False,
                timeout=self.compose_timeout_s,
            )
        finally:
            self._started = False

    def reset(self, *, mode: str = "warm", snapshot: str | None = None) -> None:
        if self.reset_fn is not None:
            self.reset_fn(self, mode, snapshot)

    def health_check(self, timeout_s: float = 5.0) -> bool:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(self.origin + self.health_path, timeout=timeout_s) as resp:
                return 200 <= resp.status < 300
        except OSError:
            return False


@dataclass
class RemoteUrlTarget:
    """External HTTP target with zero Docker requirement and optional reset command hook."""

    origin_url: str
    name: str = "remote"
    health_path: str = "/woa-agent/readyz"
    reset_cmd: Sequence[str] | None = None
    reset_timeout_s: float = 120.0

    @property
    def target_id(self) -> str:
        return self.name

    @property
    def origin(self) -> str:
        return self.origin_url.rstrip("/")

    def acquire(self, experiment: str) -> None:
        del experiment

    def release(self) -> None:
        return

    def reset(self, *, mode: str = "warm", snapshot: str | None = None) -> None:
        if not self.reset_cmd:
            return
        env = dict(os.environ, WOA_EVAL_RESET_MODE=mode)
        if snapshot:
            env["WOA_EVAL_SNAPSHOT"] = snapshot
        subprocess.run(list(self.reset_cmd), env=env, check=True, timeout=self.reset_timeout_s)

    def health_check(self, timeout_s: float = 5.0) -> bool:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(self.origin + self.health_path, timeout=timeout_s) as resp:
                return 200 <= resp.status < 300
        except OSError:
            return False


class TargetPool:
    """Acquire 1..N targets and run tasks with concurrency automatically bound to ``len(targets)``."""

    def __init__(self, targets: Sequence[EvalTarget], *, experiment: str = "eval") -> None:
        if not targets:
            raise ValueError("TargetPool requires at least one EvalTarget")
        self.targets = tuple(targets)
        self.experiment = experiment
        self._acquired: list[EvalTarget] = []

    @property
    def concurrency(self) -> int:
        return len(self.targets)

    def __enter__(self) -> "TargetPool":
        try:
            for target in self.targets:
                target.acquire(self.experiment)
                self._acquired.append(target)
        except Exception:
            self.close()
            raise
        return self

    def close(self) -> None:
        while self._acquired:
            target = self._acquired.pop()
            try:
                target.release()
            except Exception as exc:  # noqa: BLE001
                print(
                    f"warning: failed to release target {target.target_id}: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )

    def __exit__(self, *_exc) -> None:
        self.close()

    def map_items(self, items: Iterable[T], worker: Callable[[EvalTarget, T], R]) -> list[R]:
        """Run ``worker(target, item)`` over ``items`` using ``len(targets)`` concurrent workers."""
        item_list = list(items)
        if not item_list:
            return []
        if len(self.targets) == 1:
            target = self.targets[0]
            return [worker(target, item) for item in item_list]

        available: queue.Queue[EvalTarget] = queue.Queue()
        for target in self.targets:
            available.put(target)

        def run_one(item: T) -> R:
            target = available.get()
            try:
                return worker(target, item)
            finally:
                available.put(target)

        with ThreadPoolExecutor(max_workers=len(self.targets)) as pool:
            return list(pool.map(run_one, item_list))
