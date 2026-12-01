"""Host-wide admission for business writes: which actors may write, and how often.

The host creates one `WriteAdmission` for the process and hands it to every write
pipeline, so every route -- Skill, typed and convention writes as well as native form
submits -- answers to the same policy. Admission is checked before an approval card is
shown, so the person is never asked to approve a write that would then be refused.

- `actors` limits writes to listed tenants or tenant:actor pairs (a gradual roll-out);
  other actors keep every read and are told their account is not enabled for writes.
- `rate` caps the writes one actor dispatches over a rolling window. A write counts
  once it is approved and its dispatch begins, whatever its outcome; refusals before
  approval, declined cards and admission refusals do not. The count is in memory and
  resets with the process.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import re
import threading
import time
from typing import Callable

from .errors import BusinessToolRequestError


class WriteNotAdmitted(BusinessToolRequestError):
    """The host does not admit this write; nothing was asked or dispatched."""


class WriteNotEnabled(WriteNotAdmitted):
    """This actor is outside the host's write roll-out."""


class WriteRateLimited(WriteNotAdmitted):
    """This actor reached its write ceiling."""


def _key(context) -> tuple[str, str, str] | None:
    principal = getattr(context, "principal", None)
    if principal is None:
        return None
    return (principal.tenant_id, principal.workspace_id, principal.actor_id)


class WriteRateLimit:
    def __init__(self, max_writes: int, *, window_s: int = 3600,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if type(max_writes) is not int or not 1 <= max_writes <= 10_000:
            raise ValueError("max_writes must be an integer between 1 and 10000")
        if type(window_s) is not int or not 1 <= window_s <= 86_400:
            raise ValueError("window_s must be an integer between 1 and 86400")
        self.max_writes, self.window_s, self._clock = max_writes, window_s, clock
        self._lock = threading.Lock()
        self._dispatched: dict[tuple[str, str, str], deque[float]] = {}

    def _recent(self, key, now: float) -> deque[float]:
        times = self._dispatched.setdefault(key, deque())
        while times and times[0] <= now - self.window_s:
            times.popleft()
        return times

    def admit(self, context) -> None:
        key = _key(context)
        if key is None:
            return
        with self._lock:
            if len(self._recent(key, self._clock())) >= self.max_writes:
                raise WriteRateLimited(
                    f"this account reached its limit of {self.max_writes} writes per "
                    f"{self.window_s // 60} minutes; nothing was submitted, try again later")

    def record(self, context) -> None:
        key = _key(context)
        if key is None:
            return
        with self._lock:
            now = self._clock()
            self._recent(key, now).append(now)


_ENTRY = re.compile(r"[^\s,:]{1,128}(?::[^\s,:]{1,128})?")


def parse_write_actors(text: str) -> frozenset[str]:
    """`tenant` or `tenant:actor` entries, comma-separated, as the identity port reports them."""
    entries = [part.strip() for part in str(text).split(",") if part.strip()]
    if not entries or len(entries) > 1_000 or not all(_ENTRY.fullmatch(e) for e in entries):
        raise ValueError("write actors must be 1-1000 comma-separated tenant or tenant:actor entries")
    return frozenset(entries)


@dataclass(frozen=True)
class WriteAdmission:
    #: Tenants (`tenant`) and actors (`tenant:actor`) admitted to write; None admits every actor.
    actors: frozenset[str] | None = None
    rate: WriteRateLimit | None = None

    def __post_init__(self) -> None:
        if self.actors is not None and (not isinstance(self.actors, frozenset) or not self.actors
                                        or not all(isinstance(e, str) and _ENTRY.fullmatch(e)
                                                   for e in self.actors)):
            raise ValueError("write actors must be a non-empty set of tenant or tenant:actor entries")
        if self.rate is not None and not isinstance(self.rate, WriteRateLimit):
            raise TypeError("rate must be a WriteRateLimit")

    def admit(self, context) -> None:
        """Refuse before approval when this actor may not write now."""
        key = _key(context)
        if key is None:
            return
        tenant, _workspace, actor = key
        if (self.actors is not None and tenant not in self.actors
                and f"{tenant}:{actor}" not in self.actors):
            raise WriteNotEnabled("writes are not enabled for this account on this deployment; "
                                  "nothing was submitted")
        if self.rate is not None:
            self.rate.admit(context)

    def record(self, context) -> None:
        """Count one write whose dispatch begins."""
        if self.rate is not None:
            self.rate.record(context)


__all__ = ["WriteAdmission", "WriteNotAdmitted", "WriteNotEnabled", "WriteRateLimit",
           "WriteRateLimited", "parse_write_actors"]
