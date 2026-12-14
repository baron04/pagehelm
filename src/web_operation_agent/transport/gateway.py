"""Uvicorn-backed loopback HTTP/SSE gateway for the embedded Web Runtime.

Serves the shared ASGI 3.0 application (`asgi_gateway.create_asgi_app`) on a pre-bound
socket inside a managed background thread using Uvicorn. SSE is server-to-browser only;
observations, action receipts, approvals, and user messages return over authenticated POST
requests.
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import math
import os
import re
import socket
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn

from ..origins import origin_of, validate_page_write_guard
from .channel import SessionGrant
from .panel_view import label_keys, panel_limits
from .registry import RemoteSessionRegistry

MAX_BODY_BYTES = 1024 * 1024
SESSION_PATH = re.compile(
    r"^/v1/sessions/([A-Za-z0-9_-]{1,128})/"
    r"(hello|observations|claims|results|messages|approvals|approval_refusals|"
    r"cancellations|reconciliations|events|timeline|draft|conversation)$"
)
WEB_RUNTIME = Path(__file__).resolve().parent.parent / "web_runtime"
#: The one script a host page includes to have the assistant: the boot supervisor, the
#: Runtime and the panel, built from `frontend/` by `scripts/build_runtime.py`. Nothing else
#: is fetched after it. An explicit map keeps the directory from becoming a served tree by
#: accident.
RUNTIME_PATH = WEB_RUNTIME / "assistant.js"
RUNTIME_MODULES = {
    "/v1/runtime/assistant.js": RUNTIME_PATH,
}
_SENSITIVE_QUERY_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{1,63}\Z")
_STATIC_CACHE_LOCK = threading.Lock()
_STATIC_CACHE: dict[Path, tuple[tuple[int, int, int], bytes, bytes, str]] = {}
_STATIC_CACHE_MAX_ENTRIES = 16


def _load_static_asset(source: Path) -> tuple[bytes, bytes, str]:
    """Load, hash, and precompress a static asset, invalidating on stat changes."""
    st = source.stat()
    stat_key = (st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))
    with _STATIC_CACHE_LOCK:
        cached = _STATIC_CACHE.get(source)
        if cached is not None and cached[0] == stat_key:
            return cached[1], cached[2], cached[3]
    with source.open("rb") as fh:
        actual_stat = os.fstat(fh.fileno())
        body = fh.read()
    actual_key = (actual_stat.st_mtime_ns, actual_stat.st_size, getattr(actual_stat, "st_ino", 0))
    etag = f'"{hashlib.sha256(body).hexdigest()}"'
    gz_body = gzip.compress(body, compresslevel=6, mtime=0)
    with _STATIC_CACHE_LOCK:
        if len(_STATIC_CACHE) >= _STATIC_CACHE_MAX_ENTRIES and source not in _STATIC_CACHE:
            _STATIC_CACHE.pop(next(iter(_STATIC_CACHE)))
        _STATIC_CACHE[source] = (actual_key, body, gz_body, etag)
    return body, gz_body, etag


def _accepts_gzip(header: str) -> bool:
    if not header:
        return False
    for part in header.split(","):
        segments = [seg.strip() for seg in part.split(";")]
        if segments[0].lower() != "gzip":
            continue
        q_zero = False
        for param in segments[1:]:
            if param.lower().startswith("q="):
                try:
                    q_zero = float(param[2:].strip()) == 0.0
                except ValueError:
                    q_zero = False
        if not q_zero:
            return True
    return False


def _etag_matches(header: str, etag: str) -> bool:
    if not header:
        return False
    for raw_token in header.split(","):
        token = raw_token.strip()
        if not token:
            continue
        if token == "*" or token == etag:
            return True
        if token.startswith("W/") and token[2:].strip() == etag:
            return True
    return False


def _panel_labels(value: Mapping[str, str] | None) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise TypeError("panel_labels must be a string mapping")
    if not all(isinstance(key, str) for key in value):
        raise TypeError("panel_labels keys must be strings")
    unknown = set(value) - label_keys()
    if unknown:
        raise ValueError(f"unknown panel label: {sorted(unknown)[0]}")
    maximum = panel_limits()["label_max_chars"]
    labels = {}
    for key, label in value.items():
        if (not isinstance(label, str) or not label.strip() or len(label) > maximum
                or any(ord(character) < 32 for character in label)):
            raise ValueError(
                f"panel label {key} must contain 1-{maximum} display characters")
        labels[key] = label
    return labels


def _sensitive_query_keys(value) -> list[str]:
    if value is None:
        return []
    if (not isinstance(value, (tuple, list, set, frozenset)) or len(value) > 32
            or any(not isinstance(key, str) or not _SENSITIVE_QUERY_KEY.fullmatch(key)
                   for key in value)):
        raise ValueError("sensitive_query_keys must contain at most 32 safe query names")
    return sorted({key.casefold() for key in value})


def _readiness_payload(value: Mapping) -> dict:
    """Project a trusted status callback onto a content-free public schema."""
    if not isinstance(value, Mapping):
        raise TypeError("readiness provider must return a mapping")

    def boolean(name: str) -> bool:
        selected = value.get(name)
        if not isinstance(selected, bool):
            raise ValueError(f"readiness {name} must be a boolean")
        return selected

    def count(source: Mapping, name: str, maximum: int = 1_000_000) -> int:
        selected = source.get(name)
        if (isinstance(selected, bool) or not isinstance(selected, int)
                or not 0 <= selected <= maximum):
            raise ValueError(f"readiness {name} must be a bounded non-negative integer")
        return selected

    payload = {
        "schema_version": 1,
        "protocol": 1,
        "ready": boolean("ready"),
        "accepting_sessions": boolean("accepting_sessions"),
        "session_count": count(value, "session_count"),
    }
    if "session_capacity" in value:
        capacity = count(value, "session_capacity")
        if capacity < 1 or payload["session_count"] > capacity:
            raise ValueError("readiness session capacity is inconsistent")
        payload["session_capacity"] = capacity
    provider = value.get("provider")
    if provider is not None:
        if not isinstance(provider, Mapping):
            raise ValueError("readiness provider status must be a mapping")
        retry_after_s = provider.get("retry_after_s")
        if (isinstance(retry_after_s, bool)
                or not isinstance(retry_after_s, (int, float))
                or not math.isfinite(retry_after_s)
                or not 0 <= retry_after_s <= 86_400):
            raise ValueError("readiness retry_after_s must be a bounded finite number")
        circuit_open = provider.get("circuit_open")
        if not isinstance(circuit_open, bool):
            raise ValueError("readiness circuit_open must be a boolean")
        payload["provider"] = {
            "max_concurrent_requests": count(provider, "max_concurrent_requests", 10_000),
            "in_flight": count(provider, "in_flight", 10_000),
            "consecutive_transient_failures": count(
                provider, "consecutive_transient_failures", 10_000),
            "circuit_open": circuit_open,
            "retry_after_s": round(float(retry_after_s), 3),
        }
        if payload["provider"]["in_flight"] > payload["provider"]["max_concurrent_requests"]:
            raise ValueError("readiness provider concurrency is inconsistent")
        payload["ready"] = payload["ready"] and not circuit_open
    payload["accepting_sessions"] = payload["accepting_sessions"] and payload["ready"]
    return payload


def _bounded_limit(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        return panel_limits()["history_page_size"]
    return min(500, max(1, value))


def _default_gateway_metrics(registry: RemoteSessionRegistry,
                             readiness_provider: Callable[[], Mapping] | None) -> str:
    from prometheus_client import CollectorRegistry, Gauge, generate_latest

    ready = 1
    sessions = registry.session_count
    if readiness_provider is not None:
        try:
            raw = readiness_provider()
            ready = 1 if bool(raw.get("ready")) else 0
            sessions = int(raw.get("session_count", sessions))
        except Exception:
            ready = 0
    prom_reg = CollectorRegistry(auto_describe=True)
    g_ready = Gauge(
        "woa_gateway_ready",
        "Whether the gateway is ready to accept new turns (1 or 0).",
        registry=prom_reg,
    )
    g_ready.set(ready)
    g_sessions = Gauge(
        "woa_active_sessions",
        "Active remote sessions registered on this gateway.",
        registry=prom_reg,
    )
    g_sessions.set(sessions)
    return generate_latest(prom_reg).decode("utf-8")


def _bind_listener_socket(host: str, port: int) -> socket.socket:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    last_error: OSError | None = None
    for family, socktype, proto, _canon, sockaddr in infos:
        sock: socket.socket | None = None
        try:
            sock = socket.socket(family, socktype, proto)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(sockaddr)
            sock.listen(128)
            sock.setblocking(False)
            return sock
        except OSError as exc:
            last_error = exc
            if sock is not None:
                sock.close()
    assert last_error is not None
    raise last_error


class _EmbeddedUvicornServer(uvicorn.Server):
    """Background-thread Uvicorn server with instant event-driven shutdown."""

    def __init__(self, config: uvicorn.Config, *, started_event: threading.Event) -> None:
        super().__init__(config)
        self._started_event = started_event
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_async: asyncio.Event | None = None

    def install_signal_handlers(self) -> None:
        return

    @property
    def stop_event(self) -> asyncio.Event | None:
        return self._stop_async

    async def main_loop(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop_async = asyncio.Event()
        await self.on_tick(0)
        self.started = True
        self._started_event.set()
        while not self.should_exit:
            try:
                await asyncio.wait_for(self._stop_async.wait(), timeout=0.5)
            except TimeoutError:
                pass
            await self.on_tick(0)

    def trigger_stop(self) -> None:
        self.should_exit = True
        loop = self._loop
        stop_ev = self._stop_async
        if loop is not None and stop_ev is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(stop_ev.set)
            except RuntimeError:
                pass


class EmbeddedGateway:
    """Background Uvicorn ASGI HTTP listener sharing a ``RemoteSessionRegistry`` with the Agent."""

    def __init__(self, registry: RemoteSessionRegistry | None = None, *,
                 host: str = "127.0.0.1", port: int = 0, sse_wait_s: float = 15,
                 public_base_url: str | None = None,
                 allow_private_network_bind: bool = False,
                 readiness_provider: Callable[[], Mapping] | None = None,
                 metrics_provider: Callable[[], str] | None = None):
        if not isinstance(allow_private_network_bind, bool):
            raise TypeError("allow_private_network_bind must be boolean")
        if (host not in {"127.0.0.1", "localhost", "::1"}
                and not (allow_private_network_bind and host == "0.0.0.0")):
            raise ValueError("embedded gateway may bind only to loopback")
        if readiness_provider is not None and not callable(readiness_provider):
            raise TypeError("readiness_provider must be callable or None")
        if metrics_provider is not None and not callable(metrics_provider):
            raise TypeError("metrics_provider must be callable or None")
        self.registry = registry or RemoteSessionRegistry()
        self._public_base_url = self._validate_public_base_url(public_base_url)

        from .asgi_gateway import create_asgi_app

        bus = getattr(self.registry, "event_bus", None)
        bus_wait = getattr(bus, "wait_for_event", None)
        self._uvicorn: _EmbeddedUvicornServer | None = None

        async def _interruptible_waiter(session_id: str, cursor: str, wait_s: float) -> bool:
            srv = self._uvicorn
            stop_ev = srv.stop_event if srv is not None else None
            if srv is not None and srv.should_exit:
                return False
            if callable(bus_wait):
                if stop_ev is None:
                    return bool(await bus_wait(session_id, cursor, wait_s))
                wait_task = asyncio.create_task(bus_wait(session_id, cursor, wait_s))
                stop_task = asyncio.create_task(stop_ev.wait())
                done, pending = await asyncio.wait(
                    {wait_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                if wait_task in done and not wait_task.cancelled():
                    return bool(wait_task.result())
                return False
            if stop_ev is not None:
                try:
                    await asyncio.wait_for(stop_ev.wait(), timeout=max(0.0, wait_s))
                except TimeoutError:
                    pass
                return False
            await asyncio.sleep(max(0.0, wait_s))
            return False

        self._asgi_app = create_asgi_app(
            self.registry,
            sse_wait_s=sse_wait_s,
            readiness_provider=readiness_provider,
            metrics_provider=metrics_provider,
            async_event_waiter=_interruptible_waiter if callable(bus_wait) else None,
        )
        self._socket = _bind_listener_socket(host, port)
        sockname = self._socket.getsockname()
        self._bound_host = str(sockname[0])
        self._bound_port = int(sockname[1])
        self._started_event = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def _validate_public_base_url(value: str | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or value != value.strip() or not value:
            raise ValueError("public_base_url must be an absolute HTTPS URL")
        parsed = urlsplit(value)
        loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        if ((parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
                or not parsed.netloc or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment
                or value.endswith("/") or "/../" in parsed.path or "/./" in parsed.path):
            raise ValueError(
                "public_base_url must be HTTPS (or loopback HTTP), without credentials, "
                "query, fragment, trailing slash, or relative path segments")
        return value

    @property
    def address(self) -> tuple[str, int]:
        return self._bound_host, self._bound_port

    @property
    def base_url(self) -> str:
        host, port = self._bound_host, self._bound_port
        shown = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
        if ":" in shown and not shown.startswith("["):
            shown = f"[{shown}]"
        return f"http://{shown}:{port}"

    @property
    def runtime_url(self) -> str:
        return self.public_base_url + "/v1/runtime/assistant.js"

    @property
    def public_base_url(self) -> str:
        """Browser-visible URL; the listener itself remains loopback-only."""
        return self._public_base_url or self.base_url

    def bootstrap_config(self, grant: SessionGrant, *,
                         page_controller_module: str,
                         navigation_mode: str = "document",
                         panel_labels: Mapping[str, str] | None = None,
                         sensitive_query_keys=(),
                         page_write_guard: str = "") -> dict:
        """Return data for the first-party shell to place in ``window.__WOA_EMBED_CONFIG__``."""
        if not isinstance(page_controller_module, str):
            raise ValueError("page_controller_module must be an absolute http(s) URL")
        parsed = urlsplit(page_controller_module)
        if (parsed.scheme not in {"http", "https"} or not parsed.netloc
                or parsed.username is not None or parsed.password is not None):
            raise ValueError("page_controller_module must be an absolute http(s) URL")
        module_origin = origin_of(page_controller_module, name="page_controller_module")
        allowed_module_origins = {origin_of(origin) for origin in grant.allowed_origins}
        if module_origin not in allowed_module_origins:
            raise ValueError(
                "page_controller_module origin must be an allowed session origin")
        if navigation_mode not in {"document", "spa"}:
            raise ValueError("navigation_mode must be document or spa")
        config = {
            "endpoint": self.public_base_url,
            "sessionId": grant.session_id,
            "clientToken": grant.client_token,
            "sessionGeneration": hashlib.sha256(
                grant.client_token.encode("utf-8")).hexdigest()[:32],
            "pageControllerModule": page_controller_module,
            "navigationMode": navigation_mode,
            "applicationId": grant.application_id,
            "principalBinding": grant.principal_digest,
            "principalExpiresAt": grant.expires_at,
            "sessionExpiresAt": grant.session_expires_at,
            "sensitiveQueryKeys": _sensitive_query_keys(sensitive_query_keys),
        }
        labels = _panel_labels(panel_labels)
        if labels:
            config["panelLabels"] = labels
        if validate_page_write_guard(page_write_guard):
            config["pageWriteGuard"] = page_write_guard
        return config

    def bootstrap_script(self, grant: SessionGrant, *,
                         page_controller_module: str,
                         navigation_mode: str = "document",
                         panel_labels: Mapping[str, str] | None = None,
                         sensitive_query_keys=(),
                         page_write_guard: str = "") -> str:
        """Build a harness integration as one ephemeral script: the session, then `assistant.js`."""
        config = self.bootstrap_config(
            grant, page_controller_module=page_controller_module,
            navigation_mode=navigation_mode, panel_labels=panel_labels,
            sensitive_query_keys=sensitive_query_keys, page_write_guard=page_write_guard)
        runtime_url = json.dumps(self.runtime_url)
        allowed_origins = json.dumps(sorted(grant.allowed_origins), separators=(",", ":"))
        safe_config = json.dumps(config, separators=(",", ":")).replace("</", "<\\/")
        return f"""
          (() => {{
            if (window.top !== window || window.__WOA_ASSISTANT__) return;
            if (!new Set({allowed_origins}).has(location.origin)) return;
            window.__WOA_EMBED_CONFIG__ = {safe_config};
            import({runtime_url}).catch(error => console.warn('[woa] assistant.js:', error));
          }})();
        """

    def start(self) -> "EmbeddedGateway":
        if self._thread is not None:
            return self
        self._started_event.clear()
        uv_config = uvicorn.Config(
            self._asgi_app,
            access_log=False,
            log_level="critical",
            lifespan="off",
            timeout_graceful_shutdown=1,
        )
        server = _EmbeddedUvicornServer(uv_config, started_event=self._started_event)
        self._uvicorn = server
        startup_error: list[BaseException] = []

        def _serve() -> None:
            try:
                server.run(sockets=[self._socket])
            except BaseException as exc:
                startup_error.append(exc)
            finally:
                self._started_event.set()

        self._thread = threading.Thread(
            target=_serve,
            name="woa-uvicorn-gateway",
            daemon=True,
        )
        self._thread.start()
        ready = self._started_event.wait(timeout=5.0)
        if not ready or startup_error or not server.started:
            err = startup_error[0] if startup_error else None
            self.close()
            raise RuntimeError("embedded uvicorn gateway failed to start") from err
        return self

    def close(self) -> None:
        if self._thread is None:
            try:
                self._socket.close()
            except OSError:
                pass
            return
        if self._uvicorn is not None:
            self._uvicorn.trigger_stop()
        self._thread.join(timeout=5)
        self._thread = None
        self._uvicorn = None
        try:
            self._socket.close()
        except OSError:
            pass

    def __enter__(self) -> "EmbeddedGateway":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.close()
