"""Lifecycle, capacity, lease, and durable-journal state for a remote channel."""
from __future__ import annotations

import sqlite3

from ..state.store import DurableStateError
from ..state.identity import OperationContext, PrincipalContext, PrincipalError, PrincipalRevokedError
from ..schemas import SCHEMA_VERSIONS, ActionEnvelope, ObservationEnvelope, TaskEvent, canonical_json
from .protocol import (RemoteProtocolError, RemoteSessionClosed, _MAX_EVENT_BYTES,
                       _copy_json, _copy_wire)


#: Events only the page a turn runs on is handed: its commands, and the card asking to work it.
TURN_PAGE_EVENTS = frozenset({"action", "approval_required"})

_TRANSIENT_SQLITE_PRIMARY_CODES = frozenset({
    sqlite3.SQLITE_BUSY,
    sqlite3.SQLITE_LOCKED,
    sqlite3.SQLITE_IOERR,
    sqlite3.SQLITE_PROTOCOL,
    sqlite3.SQLITE_INTERRUPT,
})


def _is_transient_sqlite_error(exc: BaseException) -> bool:
    """Return whether a storage failure reflects transient contention/I/O vs corruption."""
    if isinstance(exc, DurableStateError):
        return False
    if isinstance(exc, sqlite3.DatabaseError):
        code = getattr(exc, "sqlite_errorcode", None)
        if code is None:
            return False
        return (code & 0xFF) in _TRANSIENT_SQLITE_PRIMARY_CODES
    return isinstance(exc, (BlockingIOError, InterruptedError, TimeoutError))


class ChannelState:
    def _renew_owner(self):
        while not self._heartbeat_stop.wait(self._durable_store.lease_ms / 3000):
            try:
                self.validate_live()
            except RemoteProtocolError as exc:
                if exc.status >= 500:
                    continue
                with self._condition:
                    self._closed = True
                    self._close_reason = "owner_fenced"
                    self._condition.notify_all()
                return
            except (RemoteSessionClosed, DurableStateError, OSError, sqlite3.Error) as exc:
                if _is_transient_sqlite_error(exc):
                    continue
                with self._condition:
                    self._closed = True
                    self._close_reason = "owner_fenced"
                    self._condition.notify_all()
                return

    def set_reconciler(self, reconciler) -> None:
        if reconciler is not None and not callable(reconciler):
            raise TypeError("reconciler must be callable or None")
        with self._condition:
            self._reconciler = reconciler

    def record_turn_proposal(self, turn_id: str, proposal_digest: str) -> None:
        if not isinstance(turn_id, str) or not turn_id:
            return
        if not isinstance(proposal_digest, str) or not proposal_digest:
            return
        with self._condition:
            self._turn_proposal_digests[turn_id] = proposal_digest

    @property
    def latest_event_id(self) -> str:
        with self._condition:
            return self._events[-1].event_id if self._events else ""

    @property
    def close_reason(self) -> str:
        """Return the bounded reason code for operator and host lifecycle decisions."""
        with self._condition:
            return self._close_reason

    @property
    def last_client_activity_ms(self) -> int:
        with self._condition:
            return self._last_client_activity_ms

    @property
    def active_instance(self) -> str:
        """The guard window (or runtime instance) of the page the current turn runs on.

        The window a turn's reads, refusals and permits belong to is the guard window
        the page that asked declares in hello, keeping runtime_instance_id distinct per
        document so reloads and duplicated tabs still retire the old document's lease.
        """
        with self._condition:
            hello = self._lease_hellos.get(self._active_lease_id or "")
            if hello is None:
                return ""
            return hello.window_id or hello.runtime_instance_id

    @property
    def idle(self) -> bool:
        """Nothing queued and nothing in flight: closing now drops no work the page asked for."""
        with self._condition:
            return (not self._closed and not self._active_message_id
                    and not self._pending_approval_id and not self._pending_action_id
                    and not self._messages)

    def close_if_idle(self, reason: str) -> bool:
        """Close only while still idle: the check and the close share one condition hold."""
        with self._condition:
            if self._closed:
                return True
            if (self._active_message_id or self._pending_approval_id
                    or self._pending_action_id or self._messages):
                return False
            self._terminate(reason)
            return True

    def touch_client_activity(self, *, now_ms: int | None = None) -> None:
        """Record an authenticated browser request, never an internal owner heartbeat."""
        now = self._now_ms() if now_ms is None else now_ms
        if isinstance(now, bool) or not isinstance(now, int) or now < 0:
            raise ValueError("client activity time must be a non-negative integer")
        with self._condition:
            self._ensure_open()
            self._last_client_activity_ms = max(self._last_client_activity_ms, now)

    @property
    def latest_observation_envelope(self) -> ObservationEnvelope | None:
        with self._condition:
            return (_copy_wire(self._latest_observation)
                    if self._latest_observation is not None else None)

    def page_for_read(self, context: OperationContext) -> ObservationEnvelope:
        """Read only the active turn's authenticated document, never an actor-global page."""
        with self._condition:
            self._ensure_open()
            if not isinstance(context, OperationContext):
                raise PrincipalError("page read requires an operation context")
            context.require_live()
            if (self.principal is None or context.principal.binding_digest != self.principal.binding_digest
                    or context.session_id != self.session_id or context.turn_id != self._active_message_id
                    or context.turn_id in self._cancelled_message_ids or not self._active_lease_id):
                raise PrincipalError("page read is not bound to the current actor/session/turn")
            self._require_active_lease(self._active_lease_id)
            envelope = self._lease_observations.get(self._active_lease_id)
            if envelope is None:
                raise PrincipalError("the active document has no page reading")
            return _copy_wire(envelope)

    @property
    def pending_action(self) -> ActionEnvelope | None:
        with self._condition:
            action = self._actions.get(self._pending_action_id)
            return _copy_wire(action) if action is not None else None

    def _ensure_open(self) -> None:
        if self._closed:
            detail = (f": {self._close_reason}" if self._close_reason else "")
            raise RemoteSessionClosed(f"remote session is closed{detail}")
        if self._durable_store is not None:
            try:
                self._durable_store.renew(self._owner)
            except (DurableStateError, sqlite3.Error, OSError) as exc:
                if _is_transient_sqlite_error(exc):
                    raise RemoteProtocolError(
                        "durable session store is temporarily unavailable",
                        code="gateway_error",
                        status=503,
                    ) from exc
                self._closed = True
                self._heartbeat_stop.set()
                raise RemoteSessionClosed("durable session owner was fenced") from exc
        now_ms = self._now_ms()
        if self.principal is not None and now_ms >= self.principal.expires_at:
            self._terminate("principal_expired")
            raise RemoteSessionClosed("session principal is no longer valid")
        if now_ms >= self.expires_at:
            self._terminate("session_expired")
            raise RemoteSessionClosed("remote session expired")
        if self.principal is not None:
            try:
                self.principal.require_live(now_ms=now_ms)
                if self._principal_validator is not None:
                    self._principal_validator(self.principal)
            except PrincipalRevokedError as exc:
                self._terminate("principal_revoked")
                raise RemoteSessionClosed("session principal has been revoked") from exc
            except PrincipalError as exc:
                self._terminate("principal_expired")
                raise RemoteSessionClosed("session principal is no longer valid") from exc
            except Exception as exc:
                self._terminate("principal_validation_failed")
                raise RemoteSessionClosed("session principal validation failed closed") from exc

    @property
    def expired(self) -> bool:
        return self._now_ms() >= self.expires_at

    def _remaining_lifetime_s(self) -> float:
        return max(0.0, (self.expires_at - self._now_ms()) / 1000)

    def _bounded_wait(self, timeout_s: float) -> float:
        return min(timeout_s, self._remaining_lifetime_s())

    def _new_event(self, kind: str, payload: dict, *, turn_id: str = "") -> TaskEvent:
        sequence = len(self._events) + 1
        event = TaskEvent(
            schema_version=SCHEMA_VERSIONS["TaskEvent"],
            event_id=f"e{sequence:08d}",
            session_id=self.session_id,
            sequence=sequence,
            kind=kind,
            turn_id=turn_id,
            payload=_copy_json(payload),
        )
        if len(canonical_json(event.to_json()).encode("utf-8")) > _MAX_EVENT_BYTES:
            raise RemoteProtocolError(
                "task event exceeds 256 KiB", code="payload_too_large", status=413)
        if self._durable_store is not None:
            # Store user-visible progress only. No action/approval capability survives restart.
            persisted = {"kind": kind, "turn_id": turn_id,
                         "payload": (_copy_json(payload) if kind == "progress"
                                     else {"state": "not_replayable"})}
            try:
                self._event_durable_sequences[sequence] = self._durable_store.append(
                    self._owner, persisted)
            except (DurableStateError, sqlite3.Error, OSError) as exc:
                if _is_transient_sqlite_error(exc):
                    raise RemoteProtocolError(
                        "durable session store is temporarily unavailable",
                        code="gateway_error",
                        status=503,
                    ) from exc
                self._closed = True
                self._heartbeat_stop.set()
                self._condition.notify_all()
                self._notify_event_bus("")
                raise RemoteSessionClosed("durable event commit failed") from exc
        self._events.append(event)
        self._event_times[event.sequence] = self._now_ms()
        if kind in TURN_PAGE_EVENTS:
            self._event_leases[event.sequence] = self._active_lease_id
        self._condition.notify_all()
        self._notify_event_bus(event.event_id)
        return _copy_wire(event)

    def _notify_event_bus(self, event_id: str) -> None:
        bus = getattr(self, "_event_bus", None)
        if bus is None:
            return
        try:
            bus.notify(self.session_id, event_id)
        except Exception:
            # Event bus wakeup is a best-effort acceleration; callers fall back to timeout polling.
            pass

    def _terminate(self, reason: str) -> None:
        if self._closed:
            return
        if (not isinstance(reason, str) or not reason or len(reason) > 100
                or any(not (char.isalnum() or char in "-_") for char in reason)):
            reason = "session_closed"
        self._close_reason = reason
        if len(self._events) < self.limits.max_events:
            self._new_event("terminal", {"reason": reason})
        self._closed = True
        self._draft_text = ""
        self._heartbeat_stop.set()
        if self._durable_store is not None:
            self._durable_store.release(self._owner)
        self._notify_draft_waiters()
        self._condition.notify_all()
        self._notify_event_bus("")

    def _capacity_exhausted(self, resource: str) -> None:
        self._terminate(f"{resource}_capacity_exhausted")
        raise RemoteSessionClosed(f"remote session {resource} capacity exhausted")

    def validate_live(self) -> None:
        with self._condition:
            self._ensure_open()

    def renew_principal(self, principal: PrincipalContext) -> None:
        """Replace a short-lived assertion after the trusted host reauthenticates it.

        Capabilities, leases and durable history stay attached to the same logical actor.
        Renewal is refused while a turn or approval is in flight because their authority is
        bound to the old principal digest.
        """
        if not isinstance(principal, PrincipalContext):
            raise TypeError("principal must be a PrincipalContext")
        with self._condition:
            self._ensure_open()
            previous = self.principal
            if previous is None:
                raise PrincipalError("an unbound session cannot acquire a principal")
            stable = ("application_id", "tenant_id", "workspace_id", "actor_id",
                      "delegation_id", "scopes")
            if any(getattr(principal, name) != getattr(previous, name) for name in stable):
                raise PrincipalError("renewed principal changed the bound authority")
            now_ms = self._now_ms()
            principal.require_live(now_ms=now_ms)
            if principal.issued_at < previous.issued_at:
                raise PrincipalError("renewed principal was issued before the current principal")
            if principal.expires_at < previous.expires_at:
                raise PrincipalError("renewed principal shortens the current principal")
            blocker = ("turn" if self._active_message_id else
                       "action" if self._pending_action_id else
                       "approval" if self._pending_approval_id else "")
            if blocker:
                raise RemoteProtocolError(
                    f"principal renewal requires an idle session ({blocker} in flight)",
                    code=f"session_busy_{blocker}", status=409)
            if self._principal_validator is not None:
                self._principal_validator(principal)
            self._principal_grace[previous.binding_digest] = previous.expires_at
            for digest in [digest for digest, until in self._principal_grace.items()
                           if until <= now_ms]:
                del self._principal_grace[digest]
            while len(self._principal_grace) > 4:
                self._principal_grace.pop(next(iter(self._principal_grace)))
            self.principal = principal
            self.expires_at = min(
                now_ms + self.limits.session_ttl_s * 1000, principal.expires_at)
            self._condition.notify_all()

    def _append_event(self, kind: str, payload: dict, *, turn_id: str = "") -> TaskEvent:
        with self._condition:
            if kind != "terminal" and len(self._events) >= self.limits.max_events - 1:
                self._capacity_exhausted("event")
            if len(self._events) >= self.limits.max_events:
                self._capacity_exhausted("event")
            return self._new_event(kind, payload, turn_id=turn_id)

    def _require_lease(self, lease_id: str) -> None:
        """Any page the session is open on: it follows the conversation and may send."""
        if not isinstance(lease_id, str) or not lease_id:
            raise RemoteProtocolError("X-WOA-Lease is required", code="invalid_lease", status=401)
        if lease_id not in self._lease_hellos:
            if lease_id in self._evicted_leases:
                raise RemoteProtocolError(
                    "the runtime lease was evicted to make room for another page",
                    code="lease_evicted",
                    status=409,
                )
            raise RemoteProtocolError(
                "the runtime lease is no longer held by this session",
                code="runtime_replaced",
                status=409,
            )
        self._lease_seen[lease_id] = self._now_ms()

    def _require_active_lease(self, lease_id: str) -> None:
        """The page the current turn runs on: only it executes that turn's actions."""
        self._require_lease(lease_id)
        if lease_id != self._active_lease_id:
            raise RemoteProtocolError(
                "this page does not run the current task",
                code="not_turn_page",
                status=409,
            )

    def _activate_lease(self, lease_id: str) -> None:
        """Make `lease_id` the page the next turn observes and acts on. Holds the condition."""
        if lease_id not in self._lease_hellos:
            return
        self._active_lease_id = lease_id
        self._hello = self._lease_hellos[lease_id]
        self._latest_observation = self._lease_observations.get(lease_id)
        self._condition.notify_all()

    def _release_lease(self, lease_id: str, *, evicted: bool = False) -> None:
        """Forget one page's lease; the caller holds the condition."""
        for instance, held in list(self._runtime_leases.items()):
            if held == lease_id:
                del self._runtime_leases[instance]
        self._lease_hellos.pop(lease_id, None)
        self._lease_observations.pop(lease_id, None)
        self._lease_seen.pop(lease_id, None)
        if evicted:
            self._evicted_leases[lease_id] = self._now_ms()
            while len(self._evicted_leases) > self.limits.max_runtime_instances:
                self._evicted_leases.pop(next(iter(self._evicted_leases)))
        self._notify_draft_waiters()

    def validate_lease(self, lease_id: str) -> None:
        with self._condition:
            self._require_lease(lease_id)
