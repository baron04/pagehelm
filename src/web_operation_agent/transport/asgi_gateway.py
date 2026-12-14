"""ASGI 3.0 async HTTP/SSE gateway served by Uvicorn.

Provides ``create_asgi_app`` and ``run_uvicorn_gateway`` for both embedded background
listeners and foreground production deployments. Blocking channel operations run off the
event loop while SSE waits use async event wakeup when available, enabling high-concurrency
SSE fan-out on a single process without thread-per-connection overhead.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from http import HTTPStatus
import json
from pathlib import Path
from urllib.parse import parse_qs

import uvicorn

from ..modeling.observability import bind_traceparent, current_traceparent
from ..origins import origin_of
from ..schemas import (
    ActionResultEnvelope,
    ApprovalDecision,
    ApprovalRefusalReport,
    CancellationRequest,
    ClientHello,
    ObservationEnvelope,
    ReconciliationRequest,
    SchemaError,
    canonical_json,
)
from .gateway import (
    MAX_BODY_BYTES,
    RUNTIME_MODULES,
    SESSION_PATH,
    _accepts_gzip,
    _bounded_limit,
    _default_gateway_metrics,
    _etag_matches,
    _load_static_asset,
    _readiness_payload,
)
from .protocol import RemoteProtocolError
from .registry import RemoteSessionRegistry

AsyncEventWaiter = Callable[[str, str, float], Awaitable[bool]]


def _headers_map(scope: Mapping) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_k, raw_v in scope.get("headers") or ():
        key = raw_k.decode("latin-1").lower()
        val = raw_v.decode("latin-1")
        if key in result:
            result[key] = f"{result[key]}, {val}"
        else:
            result[key] = val
    return result


def _cors_headers(registry: RemoteSessionRegistry, session_id: str | None,
                  origin: str) -> list[tuple[bytes, bytes]]:
    if session_id and origin and registry.origin_allowed(session_id, origin):
        return [
            (b"access-control-allow-origin", origin.encode("latin-1")),
            (b"vary", b"Origin"),
        ]
    return []


async def _send_bytes(send, status: int, body: bytes, content_type: str,
                      *, extra_headers: list[tuple[bytes, bytes]] | None = None) -> None:
    has_custom_cache = any(k.lower() == b"cache-control" for k, _ in (extra_headers or ()))
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", content_type.encode("latin-1")),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if not has_custom_cache:
        headers.append((b"cache-control", b"no-store"))
    active_tp = current_traceparent()
    if active_tp:
        headers.append((b"traceparent", active_tp.encode("ascii")))
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": int(status), "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


async def _read_json_body(receive, headers: Mapping[str, str]) -> dict:
    media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise RemoteProtocolError(
            "Content-Type must be application/json",
            code="unsupported_media_type",
            status=415,
        )
    raw_length = headers.get("content-length")
    if raw_length is not None:
        try:
            declared = int(raw_length)
        except ValueError as exc:
            raise RemoteProtocolError("Content-Length must be an integer", status=400) from exc
        if declared < 0 or declared > MAX_BODY_BYTES:
            raise RemoteProtocolError(
                "request body exceeds 1 MiB", code="payload_too_large", status=413
            )
    chunks: list[bytes] = []
    total = 0
    while True:
        event = await receive()
        if event.get("type") == "http.disconnect":
            raise RemoteProtocolError("client disconnected", code="client_disconnected", status=499)
        chunk = event.get("body") or b""
        if chunk:
            total += len(chunk)
            if total > MAX_BODY_BYTES:
                raise RemoteProtocolError(
                    "request body exceeds 1 MiB", code="payload_too_large", status=413
                )
            chunks.append(chunk)
        if not event.get("more_body", False):
            break
    raw = b"".join(chunks)
    return json.loads(raw.decode("utf-8"))


def create_asgi_app(
    registry: RemoteSessionRegistry,
    *,
    sse_wait_s: float = 15.0,
    readiness_provider: Callable[[], Mapping] | None = None,
    metrics_provider: Callable[[], str] | None = None,
    async_event_waiter: AsyncEventWaiter | None = None,
):
    """Build a pure ASGI 3.0 application serving the PageHelm HTTP/SSE protocol.

    Parameters
    ----------
    registry:
        Shared ``RemoteSessionRegistry`` holding session channels.
    sse_wait_s:
        Long-poll / SSE keepalive wait window in seconds.
    readiness_provider:
        Optional callable returning the ``/readyz`` payload mapping.
    metrics_provider:
        Optional callable returning Prometheus 0.0.4 text exposition metrics.
    async_event_waiter:
        Optional async callable ``(session_id, cursor, wait_s) -> bool`` (for example,
        backed by Redis Pub/Sub or an ``asyncio.Event``) so SSE waiters consume zero
        worker threads while idle.
    """
    if readiness_provider is not None and not callable(readiness_provider):
        raise TypeError("readiness_provider must be callable or None")
    if metrics_provider is not None and not callable(metrics_provider):
        raise TypeError("metrics_provider must be callable or None")
    if async_event_waiter is None:
        bus = getattr(registry, "event_bus", None)
        bus_wait = getattr(bus, "wait_for_event", None)
        if callable(bus_wait):
            async_event_waiter = bus_wait
    elif not callable(async_event_waiter):
        raise TypeError("async_event_waiter must be callable or None")

    def _authenticate(session_id: str, headers: Mapping[str, str], *, require_lease: bool = True):
        authorization = headers.get("authorization", "")
        if not authorization.startswith("Bearer "):
            raise RemoteProtocolError("missing session credential", code="unauthorized", status=401)
        origin = headers.get("origin", "")
        if not origin:
            raise RemoteProtocolError("browser Origin header is required", code="origin_refused", status=403)
        channel = registry.authenticate(session_id, authorization[7:], origin)
        if not require_lease:
            channel.touch_client_activity()
            return channel, ""
        lease_id = headers.get("x-woa-lease", "")
        channel.validate_lease(lease_id)
        channel.touch_client_activity()
        return channel, lease_id

    async def _send_json(send, status: int, payload: dict, *,
                         session_id: str | None = None, origin: str = "") -> None:
        body = canonical_json(payload).encode("utf-8")
        await _send_bytes(
            send, status, body, "application/json; charset=utf-8",
            extra_headers=_cors_headers(registry, session_id, origin),
        )

    async def _send_error(send, exc: Exception, *,
                          session_id: str | None = None, origin: str = "") -> None:
        if isinstance(exc, RemoteProtocolError):
            status, code = exc.status, exc.code
        elif isinstance(exc, (SchemaError, KeyError, TypeError, ValueError, json.JSONDecodeError)):
            status, code = HTTPStatus.BAD_REQUEST, "invalid_message"
        else:
            status, code = HTTPStatus.INTERNAL_SERVER_ERROR, "gateway_error"
        detail = str(exc) if status < 500 else "gateway could not process the request"
        await _send_json(send, int(status), {"error": detail, "code": code},
                         session_id=session_id, origin=origin)

    async def _handle_static(send, source: Path, headers: Mapping[str, str]) -> None:
        if not source.is_file():
            await _send_json(send, 404, {
                "error": ("the assistant runtime is not built in this installation; "
                          "run scripts/build_runtime.py"),
                "code": "runtime_unavailable",
            })
            return
        body, gz_body, etag = await asyncio.to_thread(_load_static_asset, source)
        if _etag_matches(headers.get("if-none-match", ""), etag):
            resp_headers = [
                (b"etag", etag.encode("latin-1")),
                (b"cache-control", b"no-cache"),
                (b"vary", b"Accept-Encoding"),
                (b"x-content-type-options", b"nosniff"),
                (b"access-control-allow-origin", b"*"),
            ]
            await send({"type": "http.response.start", "status": 304, "headers": resp_headers})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        use_gzip = _accepts_gzip(headers.get("accept-encoding", ""))
        payload = gz_body if use_gzip else body
        resp_headers = [
            (b"content-type", b"text/javascript; charset=utf-8"),
            (b"etag", etag.encode("latin-1")),
            (b"vary", b"Accept-Encoding"),
            (b"content-length", str(len(payload)).encode("ascii")),
            (b"cache-control", b"no-cache"),
            (b"x-content-type-options", b"nosniff"),
            (b"access-control-allow-origin", b"*"),
        ]
        if use_gzip:
            resp_headers.append((b"content-encoding", b"gzip"))
        await send({"type": "http.response.start", "status": 200, "headers": resp_headers})
        await send({"type": "http.response.body", "body": payload, "more_body": False})

    async def _dispatch_post(channel, endpoint: str, body: dict, *,
                             lease_id: str, origin: str) -> dict:
        if endpoint == "hello":
            hello = ClientHello.from_json(body)
            if origin_of(hello.page_origin) != origin_of(origin):
                raise RemoteProtocolError(
                    "hello page_origin does not match the request Origin",
                    code="origin_refused",
                    status=403,
                )
            return await asyncio.to_thread(channel.accept_hello, hello)
        if endpoint == "observations":
            return await asyncio.to_thread(
                channel.accept_observation, ObservationEnvelope.from_json(body), lease_id=lease_id
            )
        if endpoint == "claims":
            return await asyncio.to_thread(channel.claim_action, body, lease_id=lease_id)
        if endpoint == "results":
            return await asyncio.to_thread(
                channel.accept_result, ActionResultEnvelope.from_json(body), lease_id=lease_id
            )
        if endpoint == "approvals":
            return await asyncio.to_thread(
                channel.accept_approval, ApprovalDecision.from_json(body), lease_id=lease_id
            )
        if endpoint == "approval_refusals":
            return await asyncio.to_thread(
                channel.accept_approval_refusal, ApprovalRefusalReport.from_json(body), lease_id=lease_id
            )
        if endpoint == "cancellations":
            return await asyncio.to_thread(
                channel.accept_cancellation, CancellationRequest.from_json(body), lease_id=lease_id
            )
        if endpoint == "reconciliations":
            return await asyncio.to_thread(
                channel.accept_reconciliation, ReconciliationRequest.from_json(body), lease_id=lease_id
            )
        if endpoint == "conversation":
            if body != {"action": "new"}:
                raise RemoteProtocolError('conversation takes exactly {"action": "new"}', status=400)
            return await asyncio.to_thread(channel.request_new_conversation, lease_id=lease_id)
        return await asyncio.to_thread(channel.accept_message, body, lease_id=lease_id)

    async def app(scope: Mapping, receive, send) -> None:
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope_type != "http":
            return

        method = str(scope.get("method") or "GET").upper()
        path = str(scope.get("path") or "/")
        headers = _headers_map(scope)
        origin = headers.get("origin", "")

        with bind_traceparent(headers.get("traceparent")):
            if method == "OPTIONS":
                match = SESSION_PATH.fullmatch(path)
                if not match:
                    await _send_json(send, 404, {"error": "unknown endpoint", "code": "not_found"})
                    return
                session_id = match.group(1)
                if not registry.origin_allowed(session_id, origin):
                    await _send_json(send, 403, {
                        "error": "request origin is outside this session", "code": "origin_refused"
                    })
                    return
                resp_headers = _cors_headers(registry, session_id, origin) + [
                    (b"access-control-allow-methods", b"GET, POST, OPTIONS"),
                    (b"access-control-allow-headers",
                     b"Authorization, Content-Type, Last-Event-ID, X-WOA-Lease, traceparent"),
                    (b"access-control-max-age", b"600"),
                    (b"content-length", b"0"),
                ]
                await send({"type": "http.response.start", "status": 204, "headers": resp_headers})
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return

            if method == "GET":
                if path == "/healthz":
                    await _send_json(send, 200, {"ok": True, "protocol": 1, "schema_version": 1})
                    return
                if path == "/metrics":
                    try:
                        rendered = (
                            metrics_provider()
                            if metrics_provider is not None
                            else _default_gateway_metrics(registry, readiness_provider)
                        )
                    except Exception:
                        rendered = _default_gateway_metrics(registry, readiness_provider)
                    await _send_bytes(
                        send, 200, rendered.encode("utf-8"),
                        "text/plain; version=0.0.4; charset=utf-8",
                    )
                    return
                if path == "/readyz":
                    try:
                        raw = (
                            readiness_provider()
                            if readiness_provider is not None
                            else {
                                "ready": True,
                                "accepting_sessions": True,
                                "session_count": registry.session_count,
                            }
                        )
                        status_payload = _readiness_payload(raw)
                    except Exception:
                        status_payload = {
                            "schema_version": 1,
                            "protocol": 1,
                            "ready": False,
                            "accepting_sessions": False,
                            "session_count": registry.session_count,
                            "status_error": True,
                        }
                    await _send_json(send, 200 if status_payload["ready"] else 503, status_payload)
                    return
                if path in RUNTIME_MODULES:
                    await _handle_static(send, RUNTIME_MODULES[path], headers)
                    return
                match = SESSION_PATH.fullmatch(path)
                if not match or match.group(2) not in {"events", "timeline", "draft"}:
                    await _send_json(send, 404, {"error": "unknown endpoint", "code": "not_found"})
                    return
                session_id, endpoint = match.groups()
                try:
                    channel, lease_id = _authenticate(session_id, headers)
                    if endpoint == "draft":
                        raw_qs = (scope.get("query_string") or b"").decode("latin-1")
                        query = parse_qs(raw_qs)
                        turn_id = query.get("turn_id", [""])[0][:128]
                        # Validate lease & initial snapshot before starting the SSE stream
                        # so auth/lease errors return their proper JSON HTTP status codes.
                        initial = channel.draft_snapshot(turn_id, lease_id=lease_id)
                        extra = [
                            (b"content-type", b"text/event-stream; charset=utf-8"),
                            (b"cache-control", b"no-cache, no-store"),
                            (b"x-accel-buffering", b"no"),
                        ] + _cors_headers(registry, session_id, origin)
                        active_tp = current_traceparent()
                        if active_tp:
                            extra.append((b"traceparent", active_tp.encode("ascii")))
                        await send({"type": "http.response.start", "status": 200, "headers": extra})

                        loop = asyncio.get_running_loop()
                        waiter = channel.register_draft_waiter(loop)
                        deadline = loop.time() + max(0.5, float(sse_wait_s or 15.0))
                        sent_rev = -1
                        sent_offset = 0
                        disconnected = False

                        async def _watch_disconnect() -> None:
                            nonlocal disconnected
                            try:
                                while True:
                                    msg = await receive()
                                    if msg.get("type") == "http.disconnect":
                                        disconnected = True
                                        waiter.set()
                                        return
                            except Exception:
                                disconnected = True
                                waiter.set()

                        disconnect_task = asyncio.create_task(_watch_disconnect())
                        try:
                            snap = initial
                            while not disconnected:
                                frames_out: list[str] = []
                                rev = int(snap["revision"])
                                text = str(snap["text"])
                                effective_turn = str(snap["turn_id"] or turn_id)
                                if sent_rev < 0:
                                    if rev > 0:
                                        mode = "replace" if text else "clear"
                                        payload_obj = {
                                            "turn_id": effective_turn,
                                            "revision": rev,
                                            "mode": mode,
                                            "offset": 0,
                                            "text": text,
                                        }
                                        frames_out.append(
                                            f"event: draft\ndata: {canonical_json(payload_obj)}\n\n"
                                        )
                                        sent_rev = rev
                                        sent_offset = len(text)
                                else:
                                    if rev > sent_rev:
                                        mode = "replace" if text else "clear"
                                        payload_obj = {
                                            "turn_id": effective_turn,
                                            "revision": rev,
                                            "mode": mode,
                                            "offset": 0,
                                            "text": text,
                                        }
                                        frames_out.append(
                                            f"event: draft\ndata: {canonical_json(payload_obj)}\n\n"
                                        )
                                        sent_rev = rev
                                        sent_offset = len(text)
                                    elif rev == sent_rev and len(text) > sent_offset:
                                        delta = text[sent_offset:]
                                        payload_obj = {
                                            "turn_id": effective_turn,
                                            "revision": rev,
                                            "mode": "append",
                                            "offset": sent_offset,
                                            "text": delta,
                                        }
                                        frames_out.append(
                                            f"event: draft\ndata: {canonical_json(payload_obj)}\n\n"
                                        )
                                        sent_offset = len(text)

                                if snap["ended"]:
                                    end_obj = {"turn_id": effective_turn}
                                    frames_out.append(
                                        f"event: draft_end\ndata: {canonical_json(end_obj)}\n\n"
                                    )
                                    await send({
                                        "type": "http.response.body",
                                        "body": "".join(frames_out).encode("utf-8"),
                                        "more_body": False,
                                    })
                                    return

                                if frames_out:
                                    await send({
                                        "type": "http.response.body",
                                        "body": "".join(frames_out).encode("utf-8"),
                                        "more_body": True,
                                    })

                                remaining = deadline - loop.time()
                                if remaining <= 0:
                                    await send({
                                        "type": "http.response.body",
                                        "body": b": keepalive\n\n",
                                        "more_body": False,
                                    })
                                    return

                                waiter.clear()
                                # Re-check state immediately after clear() to close lost-wakeup window.
                                try:
                                    recheck = channel.draft_snapshot(turn_id, lease_id=lease_id)
                                except RemoteProtocolError:
                                    await send({
                                        "type": "http.response.body",
                                        "body": b"",
                                        "more_body": False,
                                    })
                                    return
                                if (
                                    recheck["ended"]
                                    or recheck["turn_id"] != snap["turn_id"]
                                    or recheck["revision"] != snap["revision"]
                                    or len(recheck["text"]) != len(snap["text"])
                                ):
                                    snap = recheck
                                    continue

                                try:
                                    await asyncio.wait_for(waiter.wait(), timeout=remaining)
                                except TimeoutError:
                                    await send({
                                        "type": "http.response.body",
                                        "body": b": keepalive\n\n",
                                        "more_body": False,
                                    })
                                    return
                                if disconnected:
                                    return
                                try:
                                    snap = channel.draft_snapshot(turn_id, lease_id=lease_id)
                                except RemoteProtocolError:
                                    await send({
                                        "type": "http.response.body",
                                        "body": b"",
                                        "more_body": False,
                                    })
                                    return
                        finally:
                            channel.unregister_draft_waiter(loop, waiter)
                            disconnect_task.cancel()
                            try:
                                await disconnect_task
                            except BaseException:
                                pass
                        return
                    if endpoint == "timeline":
                        raw_qs = (scope.get("query_string") or b"").decode("latin-1")
                        query = parse_qs(raw_qs)
                        after = query.get("after", [""])[0][:64]
                        before = query.get("before", [""])[0][:64]
                        limit = _bounded_limit(query.get("limit", [""])[0])
                        want_wait = bool(query.get("wait"))
                        if async_event_waiter is not None and want_wait and sse_wait_s > 0:
                            payload = channel.panel_timeline(
                                lease_id=lease_id,
                                after=after,
                                before=before,
                                limit=limit,
                                wait_s=0,
                            )
                            if not payload.get("entries") and payload.get("panel_state") != "ended":
                                wait_cursor = after or str(payload.get("cursor") or "")
                                await async_event_waiter(session_id, wait_cursor, sse_wait_s)
                                payload = channel.panel_timeline(
                                    lease_id=lease_id,
                                    after=after,
                                    before=before,
                                    limit=limit,
                                    wait_s=0,
                                )
                        else:
                            payload = await asyncio.to_thread(
                                channel.panel_timeline,
                                lease_id=lease_id,
                                after=after,
                                before=before,
                                limit=limit,
                                wait_s=sse_wait_s if want_wait else 0,
                            )
                        await _send_json(send, 200, payload, session_id=session_id, origin=origin)
                        return
                    cursor = headers.get("last-event-id", "")
                    if async_event_waiter is not None:
                        # wait_s=0.0 is a pure non-blocking in-memory slice; running it inline
                        # avoids ThreadPoolExecutor hops and closes the SSE lost-wakeup window.
                        events = channel.events_after(cursor, lease_id=lease_id, wait_s=0.0)
                        if not events and sse_wait_s > 0:
                            await async_event_waiter(session_id, cursor, sse_wait_s)
                            events = channel.events_after(cursor, lease_id=lease_id, wait_s=0.0)
                    else:
                        events = await asyncio.to_thread(
                            channel.events_after, cursor, lease_id=lease_id, wait_s=sse_wait_s
                        )
                    frames = []
                    if not cursor:
                        frames.append("retry: 500\n")
                    for event in events:
                        frames.append(
                            f"id: {event.event_id}\n"
                            f"event: {event.kind}\n"
                            f"data: {canonical_json(event.to_json())}\n\n"
                        )
                    if not events:
                        frames.append(": keepalive\n\n")
                    body = "".join(frames).encode("utf-8")
                    extra = [
                        (b"cache-control", b"no-cache, no-store"),
                        (b"x-accel-buffering", b"no"),
                    ] + _cors_headers(registry, session_id, origin)
                    await _send_bytes(
                        send, 200, body, "text/event-stream; charset=utf-8", extra_headers=extra
                    )
                except Exception as exc:
                    await _send_error(send, exc, session_id=session_id, origin=origin)
                return

            if method == "POST":
                match = SESSION_PATH.fullmatch(path)
                if not match or match.group(2) in {"events", "timeline", "draft"}:
                    await _send_json(send, 404, {"error": "unknown endpoint", "code": "not_found"})
                    return
                session_id, endpoint = match.groups()
                try:
                    channel, lease_id = _authenticate(
                        session_id, headers, require_lease=endpoint != "hello"
                    )
                    body = await _read_json_body(receive, headers)
                    reply = await _dispatch_post(
                        channel, endpoint, body, lease_id=lease_id, origin=origin
                    )
                    await _send_json(send, 200, reply, session_id=session_id, origin=origin)
                except Exception as exc:
                    await _send_error(send, exc, session_id=session_id, origin=origin)
                return

            await _send_json(send, 405, {"error": "method not allowed", "code": "method_not_allowed"})

    return app


def run_uvicorn_gateway(
    registry: RemoteSessionRegistry,
    *,
    host: str = "127.0.0.1",
    port: int = 48091,
    allow_private_network_bind: bool = False,
    sse_wait_s: float = 15.0,
    readiness_provider: Callable[[], Mapping] | None = None,
    metrics_provider: Callable[[], str] | None = None,
    async_event_waiter: AsyncEventWaiter | None = None,
) -> None:
    """Serve the ASGI gateway in the foreground with Uvicorn."""
    if not isinstance(allow_private_network_bind, bool):
        raise TypeError("allow_private_network_bind must be boolean")
    if (host not in {"127.0.0.1", "localhost", "::1"}
            and not (allow_private_network_bind and host == "0.0.0.0")):
        raise ValueError("gateway may bind only to loopback unless allow_private_network_bind=True")
    app = create_asgi_app(
        registry,
        sse_wait_s=sse_wait_s,
        readiness_provider=readiness_provider,
        metrics_provider=metrics_provider,
        async_event_waiter=async_event_waiter,
    )
    uvicorn.run(
        app,
        host=host,
        port=port,
        access_log=False,
        log_level="warning",
        lifespan="on",
    )


__all__ = ["AsyncEventWaiter", "create_asgi_app", "run_uvicorn_gateway"]
