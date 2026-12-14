"""OpenAI-compatible model client and the server-side chat port."""
from __future__ import annotations

import asyncio
import codecs
import certifi
import httpx
import ipaddress
import json
import math
import os
import queue
import re
import ssl
import threading
import time
import tomllib
from collections.abc import Callable, Mapping
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from .chat import (ChatPort, ChatStreamDelta, KeyedLimitedChat, KeyedProviderAdmission,
                   _ConcreteChatProvider, require_chat_port)
from ..state.quota import SQLiteProviderQuota
from .egress import DEFAULT_PROVIDER_EGRESS_POLICY, ProviderEgressPolicy
from .observability import current_traceparent
from .provider import ProviderError, ProviderOutcome, ProviderRuntimeGuard
from .reasoning import REASONING_FIELDS, request_options
from .spend import (DEFAULT_LEDGER, PRICES, SELF_HOSTED_PRICE, BudgetExhausted, SpendMeter,
                    UnpricedModel, cost_with, price_for, reported_model_string)

REPO_ROOT = Path(__file__).resolve().parents[3]


def load_env(path: str | Path | None = None) -> dict:
    """Read `.env` without echoing anything. Values are returned, never logged."""
    p = Path(path or REPO_ROOT / ".env")
    out: dict[str, str] = {}
    if not p.exists():
        return out
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


HOSTED_PROVIDERS = frozenset({"deepseek", "qwen", "openai"})
_HOSTED_COMMERCIAL_DOMAINS = ("deepseek.com", "dashscope.aliyuncs.com", "openai.com")


def _is_hosted_commercial_url(base_url: str) -> bool:
    host = (urllib.parse.urlsplit(str(base_url or "").strip()).hostname or "").strip().lower()
    if not host:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in _HOSTED_COMMERCIAL_DOMAINS)


def _validate_self_hosted(provider: str, base_url: str, self_hosted: bool) -> None:
    if not self_hosted:
        return
    if provider.strip().casefold() in HOSTED_PROVIDERS:
        raise ValueError(
            "self_hosted cannot be true for hosted commercial providers; "
            "use AGENT_PROVIDER=ollama or AGENT_PROVIDER=openai-compatible"
        )
    if _is_hosted_commercial_url(base_url):
        raise ValueError(
            "self_hosted cannot be true for hosted commercial API endpoints; "
            "register the model price in policies/prices.json instead"
        )

PROVIDER_DEFAULTS: dict[str, dict[str, object]] = {
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",
        "key_envs": ("DEEPSEEK_API_KEY", "AGENT_OPENAI_API_KEY"),
        "require_api_key": True,
        "default_self_hosted": False,
    },
    "qwen": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen3.8-flash",
        "key_envs": ("DASHSCOPE_API_KEY", "QWEN_API_KEY", "AGENT_OPENAI_API_KEY"),
        "require_api_key": True,
        "default_self_hosted": False,
    },
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-6.1-sol",
        "key_envs": ("OPENAI_API_KEY", "AGENT_OPENAI_API_KEY"),
        "require_api_key": True,
        "default_self_hosted": False,
    },
    "ollama": {
        "base_url": "http://localhost:11434/v1",
        "model": "",
        "key_envs": ("OLLAMA_API_KEY", "AGENT_OPENAI_API_KEY"),
        "require_api_key": False,
        "default_self_hosted": True,
    },
    "openai-compatible": {
        "base_url": "",
        "model": "",
        "key_envs": ("AGENT_OPENAI_API_KEY",),
        "require_api_key": False,
        "default_self_hosted": False,
    },
}

_ALLOWED_TOML_KEYS = frozenset({
    "provider",
    "model",
    "base_url",
    "self_hosted",
    "read_only",
    "daily_allowance_cny",
    "daily_total_cap_cny",
    "monthly_total_cap_cny",
    "max_sessions",
    "turn_timeout_s",
    "write_limit_per_hour",
    "write_actors",
})
_CREDENTIAL_KEY_RE = re.compile(r"(?i)(?:api_?key|secret|token|password)")


def expand_write_policy(*, read_only: bool = False) -> dict[str, object]:
    """Expand the optional read-only kill-switch into explicit host integration switches.

    Form prefill is always enabled. Adapter-registered writes/Skills are enabled by default
    (each write still requires human confirmation) unless `read_only=True`.
    """
    if type(read_only) is not bool:
        raise ValueError("read_only must be a boolean")
    return {
        "native_page_admission": "read-only-window",
        "native_writes": not read_only,
        "native_submit": not read_only,
        "native_write_preparation": False,
        "native_edit_prefill": True,
    }


def _reject_credential_keys(mapping: object) -> None:
    if not isinstance(mapping, dict):
        return
    for key, value in mapping.items():
        if isinstance(key, str) and _CREDENTIAL_KEY_RE.search(key):
            raise ValueError("credentials belong in .env, never pagehelm.toml")
        if isinstance(value, dict):
            _reject_credential_keys(value)


def parse_pagehelm_toml(data: dict) -> dict[str, object]:
    """Validate and normalize parsed `pagehelm.toml` configuration strictly."""
    if not isinstance(data, dict):
        raise ValueError("pagehelm.toml root must be a table")
    _reject_credential_keys(data)
    unknown = sorted(set(data) - _ALLOWED_TOML_KEYS)
    if unknown:
        raise ValueError(f"unknown pagehelm.toml setting: {', '.join(unknown)}")
    parsed: dict[str, object] = {}
    if "provider" in data:
        provider = data["provider"]
        if type(provider) is not str or provider not in PROVIDER_DEFAULTS:
            raise ValueError(f"provider must be one of {', '.join(PROVIDER_DEFAULTS)}")
        parsed["provider"] = provider
    if "read_only" in data:
        read_only = data["read_only"]
        if type(read_only) is not bool:
            raise ValueError("read_only must be a boolean")
        parsed["read_only"] = read_only
    if "model" in data:
        raw_model = data["model"]
        model = reported_model_string(raw_model) if type(raw_model) is str else None
        if not model:
            raise ValueError("model must be a non-empty valid model identifier")
        parsed["model"] = model
    if "base_url" in data:
        base_url = data["base_url"]
        if type(base_url) is not str or not base_url.strip():
            raise ValueError("base_url must be a non-empty string")
        try:
            parsed["base_url"] = _provider_base_url(base_url.strip())
        except ProviderError as exc:
            raise ValueError(str(exc)) from exc
    if "self_hosted" in data:
        self_hosted = data["self_hosted"]
        if type(self_hosted) is not bool:
            raise ValueError("self_hosted must be a boolean")
        parsed["self_hosted"] = self_hosted
    provider_spec = PROVIDER_DEFAULTS.get(str(parsed.get("provider") or "").casefold())
    effective_self_hosted = (
        bool(parsed["self_hosted"]) if "self_hosted" in parsed
        else bool(provider_spec.get("default_self_hosted", False)) if provider_spec else False
    )
    _validate_self_hosted(
        str(parsed.get("provider") or ""),
        str(parsed.get("base_url") or ""),
        effective_self_hosted,
    )
    for key in ("daily_allowance_cny", "daily_total_cap_cny", "monthly_total_cap_cny"):
        if key in data:
            value = data[key]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or not 0 < float(value) <= 1_000_000.0):
                raise ValueError(f"{key} must be a positive finite number")
            parsed[key] = float(value)
    bounds = {"max_sessions": (1, 100_000), "turn_timeout_s": (1, 3_600),
              "write_limit_per_hour": (1, 10_000)}
    for key, (low, high) in bounds.items():
        if key in data:
            value = data[key]
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{key} must be an integer between {low} and {high}")
            parsed[key] = value
    if "write_actors" in data:
        value = data["write_actors"]
        if not isinstance(value, str) or not value.strip() or len(value) > 100_000:
            raise ValueError("write_actors must be a non-empty comma-separated string")
        parsed["write_actors"] = value.strip()
    return parsed


def load_pagehelm_toml(path: str | Path) -> dict[str, object]:
    """Load and strictly validate a `pagehelm.toml` configuration file."""
    with Path(path).open("rb") as handle:
        raw = tomllib.load(handle)
    return parse_pagehelm_toml(raw)


def _parse_optional_bool_env(raw: str, name: str) -> bool | None:
    text = raw.strip().lower()
    if not text:
        return None
    if text == "true":
        return True
    if text == "false":
        return False
    raise ValueError(f"{name} must be true or false")


def _parse_optional_float_env(raw: str, name: str) -> float | None:
    text = raw.strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive finite number") from exc
    if not math.isfinite(value) or not 0 < value <= 1_000_000.0:
        raise ValueError(f"{name} must be a positive finite number")
    return value


def _parse_optional_int_env(raw: str, name: str, low: int, high: int) -> int | None:
    text = raw.strip()
    if not text:
        return None
    if not re.fullmatch(r"[+-]?\d+", text):
        raise ValueError(f"{name} must be an integer between {low} and {high}")
    value = int(text)
    if not low <= value <= high:
        raise ValueError(f"{name} must be an integer between {low} and {high}")
    return value


def _infer_provider_from_env(env: Mapping[str, str]) -> str:
    hits = [
        name for name, spec in PROVIDER_DEFAULTS.items()
        if any(key != "AGENT_OPENAI_API_KEY" and str(env.get(key) or "").strip()
               for key in spec["key_envs"])  # type: ignore[index]
    ]
    if len(hits) > 1:
        raise ProviderError("multiple provider API keys are set; specify AGENT_PROVIDER in .env")
    return hits[0] if hits else ""


def resolve_pagehelm_environment(
    root: str | Path | None = None,
    *,
    env_values: Mapping[str, str] | None = None,
    toml_path: str | Path | None = None,
    load_toml: bool = True,
    default_read_only: bool = False,
) -> dict[str, object]:
    """Resolve `.env` (and optional legacy `pagehelm.toml`) into normalized host settings."""
    expand_write_policy(read_only=default_read_only)
    base_root = Path(root) if root is not None else REPO_ROOT
    env = dict(env_values) if env_values is not None else load_env(base_root / ".env")
    if toml_path is not None:
        config_file = Path(toml_path)
        if not config_file.is_file():
            raise FileNotFoundError(f"config file not found: {config_file}")
        toml = load_pagehelm_toml(config_file)
    elif load_toml:
        config_file = base_root / "pagehelm.toml"
        toml = load_pagehelm_toml(config_file) if config_file.is_file() else {}
    else:
        toml = {}

    raw_env_url = str(env.get("AGENT_OPENAI_BASE_URL") or "").strip()
    raw_env_model = str(env.get("AGENT_OPENAI_MODEL") or "").strip()
    raw_generic_key = str(env.get("AGENT_OPENAI_API_KEY") or "").strip()
    raw_env_provider = str(env.get("AGENT_PROVIDER") or "").strip()
    toml_provider = str(toml.get("provider") or "").strip()
    if toml_provider and raw_env_provider and toml_provider.casefold() != raw_env_provider.casefold():
        raise ValueError(f"provider={toml_provider!r} conflicts with AGENT_PROVIDER={raw_env_provider!r}")

    provider = toml_provider or raw_env_provider
    if not provider and not (raw_env_url and raw_generic_key):
        provider = _infer_provider_from_env(env)
    provider_key = provider.casefold()
    if provider_key in PROVIDER_DEFAULTS:
        provider = provider_key

    spec = PROVIDER_DEFAULTS.get(provider_key)
    env_self_hosted = _parse_optional_bool_env(
        str(env.get("AGENT_MODEL_SELF_HOSTED") or ""), "AGENT_MODEL_SELF_HOSTED"
    )
    if "self_hosted" in toml:
        self_hosted = bool(toml["self_hosted"])
        if env_self_hosted is not None and env_self_hosted != self_hosted:
            raise ValueError(
                f"self_hosted={self_hosted!r} conflicts with AGENT_MODEL_SELF_HOSTED="
                f"{str(env.get('AGENT_MODEL_SELF_HOSTED') or '')!r}"
            )
    elif env_self_hosted is not None:
        self_hosted = env_self_hosted
    else:
        self_hosted = bool(spec.get("default_self_hosted", False)) if spec else False

    spec_url = str(spec["base_url"]) if spec else ""
    spec_model = str(spec["model"]) if spec else ""
    if "provider" in toml:
        raw_base_url = str(toml.get("base_url") or spec_url or raw_env_url).strip()
        raw_model = str(toml.get("model") or spec_model or raw_env_model).strip()
    else:
        raw_base_url = str(toml.get("base_url") or raw_env_url or spec_url).strip()
        raw_model = str(toml.get("model") or raw_env_model or spec_model).strip()

    _validate_self_hosted(provider, raw_base_url, self_hosted)

    key_candidates = spec["key_envs"] if spec else ("AGENT_OPENAI_API_KEY",)
    api_key = next((str(env.get(k) or "").strip() for k in key_candidates if str(env.get(k) or "").strip()), "")
    require_api_key = bool(spec.get("require_api_key", True)) if spec is not None else (not self_hosted)

    missing = []
    if not raw_base_url:
        missing.append("AGENT_PROVIDER or AGENT_OPENAI_BASE_URL")
    if require_api_key and not api_key:
        missing.append(f"{key_candidates[0]} or AGENT_OPENAI_API_KEY")
    if not raw_model:
        missing.append("AGENT_OPENAI_MODEL")
    if missing:
        raise ProviderError("missing model configuration: " + ", ".join(missing))

    base_url = _provider_base_url(raw_base_url)
    model = reported_model_string(raw_model)
    if not model:
        raise ProviderError("invalid AGENT_OPENAI_MODEL")

    env_read_only = _parse_optional_bool_env(str(env.get("WOA_READ_ONLY") or ""), "WOA_READ_ONLY")
    if "read_only" in toml:
        read_only = bool(toml["read_only"])
        if env_read_only is not None and env_read_only != read_only:
            raise ValueError(
                f"read_only={read_only!r} conflicts with WOA_READ_ONLY="
                f"{str(env.get('WOA_READ_ONLY') or '')!r}"
            )
    elif env_read_only is not None:
        read_only = env_read_only
    else:
        read_only = default_read_only

    options = expand_write_policy(read_only=read_only)

    resolved: dict[str, object] = {
        "AGENT_OPENAI_BASE_URL": base_url,
        "AGENT_OPENAI_API_KEY": api_key,
        "AGENT_OPENAI_MODEL": model,
        "AGENT_MODEL_SELF_HOSTED": "true" if self_hosted else "false",
        "WOA_READ_ONLY": "true" if read_only else "false",
        "write_options": options,
    }
    if provider:
        resolved["AGENT_PROVIDER"] = provider

    float_env_map = {
        "daily_allowance_cny": "WOA_DAILY_ALLOWANCE_CNY",
        "daily_total_cap_cny": "WOA_DAILY_TOTAL_CAP_CNY",
        "monthly_total_cap_cny": "WOA_MONTHLY_TOTAL_CAP_CNY",
    }
    for key, env_name in float_env_map.items():
        env_val = _parse_optional_float_env(str(env.get(env_name) or ""), env_name)
        if key in toml:
            if env_val is not None and env_val != float(toml[key]):  # type: ignore[arg-type]
                raise ValueError(f"{key}={toml[key]!r} conflicts with {env_name}={env.get(env_name)!r}")
            resolved[key] = toml[key]
        elif env_val is not None:
            resolved[key] = env_val

    int_env_map = {
        "max_sessions": ("WOA_MAX_SESSIONS", 1, 100_000),
        "turn_timeout_s": ("WOA_TURN_TIMEOUT_S", 1, 3_600),
        "write_limit_per_hour": ("WOA_WRITE_LIMIT_PER_HOUR", 1, 10_000),
    }
    for key, (env_name, low, high) in int_env_map.items():
        env_int = _parse_optional_int_env(str(env.get(env_name) or ""), env_name, low, high)
        if key in toml:
            if env_int is not None and env_int != int(toml[key]):  # type: ignore[arg-type]
                raise ValueError(f"{key}={toml[key]!r} conflicts with {env_name}={env.get(env_name)!r}")
            resolved[key] = toml[key]
        elif env_int is not None:
            resolved[key] = env_int

    env_actors = str(env.get("WOA_WRITE_ACTORS") or "").strip()
    if "write_actors" in toml:
        if env_actors and env_actors != toml["write_actors"]:
            raise ValueError("write_actors conflicts with WOA_WRITE_ACTORS")
        resolved["write_actors"] = toml["write_actors"]
    elif env_actors:
        resolved["write_actors"] = env_actors

    return resolved


class _ProviderHTTPStatus(Exception):
    def __init__(self, status: int, *, retry_after_s: float | None = None):
        super().__init__(f"provider returned HTTP {status}")
        self.status = status
        self.retry_after_s = retry_after_s


def _parse_retry_after(value: object, *, max_s: float = 60.0) -> float | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        parsed = float(raw)
    except ValueError:
        return None
    if not math.isfinite(parsed) or parsed < 0:
        return None
    return min(parsed, max_s)


def _provider_http_error_code(status: int) -> str:
    """Classify HTTP failures without retaining provider response content."""
    if status == 429:
        return "provider_rate_limited"
    if status in {408, 425} or 500 <= status <= 599:
        return "provider_unavailable"
    if status in {401, 403}:
        return "provider_authentication"
    return "provider_http"


#: Compatibility options only. Reasoning mode belongs to the server call site.
MODEL_OPTIONS = json.loads(
    (Path(__file__).parents[1] / "policies" / "model_options.json").read_text())

#: Fields the caller owns; a policy may never reach in and rewrite the request itself.
_RESERVED_BODY = (
    "model", "messages", "tools", "tool_choice", "max_tokens", "temperature", "stream")
MAX_PROVIDER_REQUEST_BYTES = 2 * 1024 * 1024
MAX_PROVIDER_RESPONSE_BYTES = 4 * 1024 * 1024


def options_for(model: str) -> dict:
    """Extra body fields for a model. Unknown models get none, deliberately."""
    opt = MODEL_OPTIONS.get(model)
    return {k: v for k, v in opt.items() if k not in _RESERVED_BODY and k not in REASONING_FIELDS} \
        if isinstance(opt, dict) else {}


def _host_label(base_url: str) -> str:
    """A short, stable label from an endpoint's host, for the ledger only."""
    try:
        host = urllib.parse.urlsplit(base_url).hostname or ""
    except Exception:
        return "openai-compatible"
    parts = [p for p in host.split(".") if p not in ("www", "api", "com", "cn", "io", "ai", "co")]
    return parts[0] if parts else (host or "openai-compatible")


def _provider_base_url(value: str) -> str:
    parsed = urllib.parse.urlsplit(value)
    if (not parsed.hostname or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        raise ProviderError("AGENT_OPENAI_BASE_URL must be an absolute provider base URL")
    loopback = parsed.hostname.casefold() in {"localhost", "host.docker.internal"}
    try:
        loopback = loopback or ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        pass
    if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
        raise ProviderError(
            "AGENT_OPENAI_BASE_URL must use HTTPS except for a loopback development endpoint")
    return value.rstrip("/")


_SSL_CONTEXT_CACHE_LOCK = threading.Lock()
_SSL_CONTEXT_CACHE: dict[tuple[str, int, int], ssl.SSLContext] = {}


def _resolve_ca_bundle(scheme: str) -> tuple[tuple[str, int, int] | None, ssl.SSLContext | bool]:
    if scheme.lower() != "https":
        return None, False
    env_ca = os.environ.get("SSL_CERT_FILE") or ""
    cafile = env_ca if env_ca else certifi.where()
    try:
        st = os.stat(cafile)
        key = (cafile, st.st_mtime_ns, st.st_size)
    except OSError:
        key = (cafile, 0, 0)
    with _SSL_CONTEXT_CACHE_LOCK:
        cached = _SSL_CONTEXT_CACHE.get(key)
        if cached is not None:
            return key, cached
    try:
        ctx = ssl.create_default_context(cafile=cafile if cafile else None)
    except (OSError, ssl.SSLError) as exc:
        raise ProviderError(
            f"provider connection failed: {type(exc).__name__}",
            code="provider_transport",
            retryable=True,
            dispatched=False,
        ) from exc
    with _SSL_CONTEXT_CACHE_LOCK:
        if len(_SSL_CONTEXT_CACHE) >= 16:
            _SSL_CONTEXT_CACHE.clear()
        _SSL_CONTEXT_CACHE[key] = ctx
    return key, ctx


def _resolve_proxy_url(target_url: str) -> str | None:
    parsed = urllib.parse.urlsplit(target_url)
    proxy_url = urllib.request.getproxies().get(parsed.scheme, "")
    if not proxy_url or urllib.request.proxy_bypass(parsed.hostname or ""):
        return None
    proxy = urllib.parse.urlsplit(proxy_url)
    if proxy.scheme != "http" or not proxy.hostname:
        raise ProviderError(
            "cancellable provider transport requires an HTTP CONNECT proxy",
            code="provider_configuration",
            retryable=False,
            dispatched=False,
        )
    return proxy_url


def _conn_owns_stream(conn: object, stream: object) -> bool:
    if getattr(conn, "stream", None) is stream or getattr(conn, "_network_stream", None) is stream:
        return True
    inner = getattr(conn, "_connection", None)
    if inner is not None:
        return getattr(inner, "stream", None) is stream or getattr(inner, "_network_stream", None) is stream
    return False


class ProviderConnectionPool:
    """Shared ``httpx`` connection pool for OpenAI-compatible provider calls.

    Runs ``httpx.AsyncClient`` transports on a dedicated background event loop so
    concurrent synchronous callers share keep-alive connections and TLS/CONNECT
    tunnels while per-call cancellation aborts only the cancelled in-flight stream.
    """

    MAX_IDLE = 2
    IDLE_S = 30.0

    def __init__(self, *, max_idle: int = MAX_IDLE, idle_s: float = IDLE_S) -> None:
        if isinstance(max_idle, bool) or not isinstance(max_idle, int) or not 1 <= max_idle <= 1_000:
            raise ValueError("max_idle must be an integer from 1 to 1000")
        if (isinstance(idle_s, bool) or not isinstance(idle_s, (int, float))
                or not math.isfinite(idle_s) or not 0 < idle_s <= 3_600):
            raise ValueError("idle_s must be a positive finite number up to 3600")
        self.MAX_IDLE = max_idle
        self.IDLE_S = float(idle_s)
        self._lock = threading.Lock()
        self._clients: dict[tuple, httpx.AsyncClient] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None

    def _ensure_loop_locked(self) -> asyncio.AbstractEventLoop:
        if self._loop is not None and self._loop.is_running():
            return self._loop
        ready = threading.Event()
        holder: list[asyncio.AbstractEventLoop] = []

        def _run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            holder.append(loop)
            ready.set()
            try:
                loop.run_forever()
            finally:
                loop.close()

        thread = threading.Thread(target=_run, name="woa-httpx-pool", daemon=True)
        thread.start()
        ready.wait()
        self._loop = holder[0]
        self._loop_thread = thread
        return self._loop

    def _get_client_and_loop(self, target_url: str) -> tuple[httpx.AsyncClient, asyncio.AbstractEventLoop]:
        scheme = urllib.parse.urlsplit(target_url).scheme or "https"
        ca_key, ssl_verify = _resolve_ca_bundle(scheme)
        proxy_url = _resolve_proxy_url(target_url)
        client_key = (ca_key, proxy_url)
        evicted: httpx.AsyncClient | None = None
        with self._lock:
            loop = self._ensure_loop_locked()
            existing = self._clients.get(client_key)
            if existing is not None and not existing.is_closed:
                return existing, loop
            if len(self._clients) >= 16 and client_key not in self._clients:
                oldest_key = next(iter(self._clients))
                evicted = self._clients.pop(oldest_key, None)
            transport = httpx.AsyncHTTPTransport(
                verify=ssl_verify,
                proxy=proxy_url,
                retries=0,
                limits=httpx.Limits(
                    max_keepalive_connections=self.MAX_IDLE,
                    max_connections=max(32, self.MAX_IDLE * 4),
                    keepalive_expiry=self.IDLE_S,
                ),
            )
            client = httpx.AsyncClient(
                transport=transport,
                follow_redirects=False,
                trust_env=False,
            )
            self._clients[client_key] = client
        if evicted is not None and not evicted.is_closed and loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(evicted.aclose(), loop)
            except Exception:
                pass
        return client, loop

    def idle_connections(self) -> list[object]:
        """Return currently idle, open pooled connections across active transports."""
        with self._lock:
            clients = list(self._clients.values())
        idle: list[object] = []
        for client in clients:
            pool = getattr(getattr(client, "_transport", None), "_pool", None)
            if pool is None:
                continue
            for conn in list(getattr(pool, "connections", ())):
                if conn.is_idle() and not conn.is_closed():
                    idle.append(conn)
        return idle

    def _evict_stream(self, client: httpx.AsyncClient, loop: asyncio.AbstractEventLoop, stream: object) -> None:
        if stream is None or not loop.is_running():
            return

        async def _close_matching() -> None:
            pool = getattr(getattr(client, "_transport", None), "_pool", None)
            owned_by_active = False
            if pool is not None:
                for conn in list(getattr(pool, "connections", ())):
                    if _conn_owns_stream(conn, stream):
                        if conn.is_idle():
                            try:
                                await conn.aclose()
                            except Exception:
                                pass
                        elif not conn.is_closed():
                            owned_by_active = True
            if not owned_by_active:
                try:
                    aclose = getattr(stream, "aclose", None)
                    if callable(aclose):
                        await aclose()
                except Exception:
                    pass

        try:
            asyncio.run_coroutine_threadsafe(_close_matching(), loop).result(timeout=1.0)
        except Exception:
            pass

    def post(
        self,
        url: str,
        *,
        payload: bytes,
        headers: Mapping[str, str],
        timeout_s: float,
        cancelled: Callable[[], bool] | None = None,
        on_retry: Callable[[], None] | None = None,
        on_chunk: Callable[[bytes], None] | None = None,
    ) -> bytes:
        """Dispatch one POST via ``httpx``, retrying at most once before any bytes are sent."""
        if cancelled is not None and cancelled():
            raise ProviderError(
                "provider call cancelled before dispatch",
                code="provider_cancelled",
                retryable=False,
                dispatched=False,
            )
        client, loop = self._get_client_and_loop(url)
        started = time.monotonic()
        retries_used = 0

        for attempt in (1, 2):
            remaining = timeout_s - (time.monotonic() - started)
            if remaining <= 0:
                raise ProviderError(
                    "provider deadline elapsed before dispatch",
                    code="provider_deadline",
                    retryable=False,
                    dispatched=False,
                )
            if cancelled is not None and cancelled():
                raise ProviderError(
                    "provider call cancelled before dispatch",
                    code="provider_cancelled",
                    retryable=False,
                    dispatched=False,
                )

            attempt_dispatched = False
            last_stream: list[object] = []
            was_cancelled = threading.Event()
            finished = threading.Event()

            async def _trace(event_name: str, info: object) -> None:
                nonlocal attempt_dispatched
                if event_name.endswith("send_request_headers.started"):
                    req_obj = info.get("request") if isinstance(info, Mapping) else None
                    if getattr(req_obj, "method", None) != b"CONNECT":
                        attempt_dispatched = True

            chunk_queue: queue.SimpleQueue[bytes | None] | None = (
                queue.SimpleQueue() if on_chunk is not None else None
            )

            async def _run_attempt(budget_s: float) -> bytes:
                req = client.build_request(
                    "POST",
                    url,
                    content=payload,
                    headers=dict(headers),
                    timeout=httpx.Timeout(max(0.001, budget_s)),
                    extensions={"trace": _trace},
                )

                async def _send_and_read() -> bytes:
                    response = await client.send(req, stream=True)
                    stream = response.extensions.get("network_stream")
                    if stream is not None:
                        last_stream.append(stream)
                    keep_open = False
                    try:
                        if not 200 <= response.status_code <= 299:
                            retry_after_s = _parse_retry_after(response.headers.get("Retry-After"))
                            raise _ProviderHTTPStatus(response.status_code, retry_after_s=retry_after_s)
                        if chunk_queue is not None:
                            total_bytes = 0
                            async for chunk in response.aiter_bytes():
                                if not chunk:
                                    continue
                                total_bytes += len(chunk)
                                if total_bytes > MAX_PROVIDER_RESPONSE_BYTES:
                                    raise ProviderError(
                                        "provider response exceeds the 4 MiB limit",
                                        code="provider_response",
                                        retryable=False,
                                        dispatched=True,
                                    )
                                chunk_queue.put(chunk)
                            keep_open = not was_cancelled.is_set()
                            return b""
                        chunks = bytearray()
                        async for chunk in response.aiter_bytes():
                            chunks.extend(chunk)
                            if len(chunks) > MAX_PROVIDER_RESPONSE_BYTES:
                                break
                        else:
                            keep_open = not was_cancelled.is_set()
                        return bytes(chunks)
                    finally:
                        if not keep_open and stream is not None:
                            pool = getattr(getattr(client, "_transport", None), "_pool", None)
                            if pool is not None:
                                for conn in list(getattr(pool, "connections", ())):
                                    if _conn_owns_stream(conn, stream):
                                        try:
                                            await conn.aclose()
                                        except Exception:
                                            pass
                            try:
                                await stream.aclose()
                            except Exception:
                                pass
                        await response.aclose()

                return await asyncio.wait_for(_send_and_read(), timeout=max(0.001, budget_s))

            future = asyncio.run_coroutine_threadsafe(_run_attempt(remaining), loop)
            if chunk_queue is not None:
                future.add_done_callback(lambda _f, q=chunk_queue: q.put(None))
            watcher: threading.Thread | None = None
            if cancelled is not None:
                def _watch(fut=future, flag=was_cancelled, done=finished) -> None:
                    while not done.wait(0.025):
                        if cancelled():
                            flag.set()
                            loop.call_soon_threadsafe(fut.cancel)
                            return

                watcher = threading.Thread(target=_watch, name="woa-provider-cancel", daemon=True)
                watcher.start()

            try:
                if chunk_queue is not None and on_chunk is not None:
                    while True:
                        item = chunk_queue.get()
                        if item is None:
                            break
                        on_chunk(item)
                body = future.result()
            except _ProviderHTTPStatus:
                raise
            except ProviderError:
                raise
            except BaseException as exc:
                is_cancel = (
                    was_cancelled.is_set()
                    or isinstance(exc, asyncio.CancelledError)
                    or type(exc).__name__ == "CancelledError"
                    or (cancelled is not None and cancelled())
                )
                if is_cancel:
                    msg = (
                        "provider call cancelled"
                        if attempt_dispatched
                        else "provider call cancelled while connecting"
                    )
                    raise ProviderError(
                        msg,
                        code="provider_cancelled",
                        retryable=False,
                        dispatched=attempt_dispatched,
                    ) from exc
                if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                    msg = (
                        "provider deadline elapsed"
                        if attempt_dispatched
                        else "provider deadline elapsed while connecting"
                    )
                    raise ProviderError(
                        msg,
                        code="provider_deadline",
                        retryable=False,
                        dispatched=attempt_dispatched,
                    ) from exc
                if not attempt_dispatched and isinstance(exc, (httpx.ConnectError, httpx.ProxyError)):
                    if attempt == 1 and (time.monotonic() - started) < timeout_s:
                        retries_used += 1
                        if on_retry is not None:
                            on_retry()
                        continue
                    cause = exc.__cause__ or exc
                    raise ProviderError(
                        f"provider connection failed: {type(cause).__name__}",
                        code="provider_transport",
                        retryable=True,
                        dispatched=False,
                    ) from exc
                raise ProviderError(
                    f"provider call failed: {type(exc).__name__}",
                    code="provider_transport",
                    retryable=False,
                    dispatched=attempt_dispatched,
                ) from exc
            finally:
                finished.set()
                if not future.done():
                    was_cancelled.set()
                    try:
                        loop.call_soon_threadsafe(future.cancel)
                    except RuntimeError:
                        pass
                    try:
                        future.result(timeout=0.5)
                    except BaseException:
                        pass
                    if not future.done() and last_stream:
                        self._evict_stream(client, loop, last_stream[-1])
                if watcher is not None:
                    watcher.join(timeout=0.05)
                    if watcher.is_alive() and last_stream:
                        self._evict_stream(client, loop, last_stream[-1])

            return body
        raise AssertionError("unreachable")

    def close_all(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
            loop = self._loop
            thread = self._loop_thread
            self._loop = None
            self._loop_thread = None
        if loop is not None and loop.is_running():
            if clients:
                async def _close_clients() -> None:
                    for client in clients:
                        try:
                            await client.aclose()
                        except Exception:
                            pass

                try:
                    asyncio.run_coroutine_threadsafe(_close_clients(), loop).result(timeout=2.0)
                except Exception:
                    pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)


_ConnectionCache = ProviderConnectionPool


class _SseCompletionAccumulator:
    """Incrementally parse OpenAI-compatible SSE chunks into a standard completion dict."""

    def __init__(self, on_delta: Callable[[ChatStreamDelta], None] | None = None):
        self._on_delta = on_delta
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buf = ""
        self._frames = 0
        self.done = False
        self._id = ""
        self._model: object = None
        self._role = ""
        self._content: list[str] = []
        self._reasoning: list[str] = []
        self._has_reasoning_content = False
        self._tool_calls: dict[int, dict[str, object]] = {}
        self._finish_reason = ""
        self._usage: dict | None = None

    def _emit(self, delta: ChatStreamDelta) -> None:
        if self._on_delta is None:
            return
        try:
            self._on_delta(delta)
        except Exception:
            pass

    def feed_bytes(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._buf += self._decoder.decode(chunk, final=False)
        self._drain_lines()

    def finish(self) -> dict:
        tail = self._decoder.decode(b"", final=True)
        if tail:
            self._buf += tail
        self._drain_lines(final=True)
        if self._frames == 0:
            raise ProviderError(
                "provider stream ended without completion data",
                code="provider_response",
                retryable=False,
                dispatched=True,
            )
        if not self.done and not self._finish_reason:
            raise ProviderError(
                "provider stream ended before completion",
                code="provider_response",
                retryable=False,
                dispatched=True,
            )
        message: dict[str, object] = {
            "role": self._role or "assistant",
            "content": "".join(self._content) if self._content else "",
        }
        if self._has_reasoning_content:
            message["reasoning_content"] = "".join(self._reasoning)
        if self._tool_calls:
            ordered = []
            for idx in sorted(self._tool_calls):
                tc = self._tool_calls[idx]
                fn = tc["function"]
                ordered.append({
                    "id": tc["id"],
                    "type": tc["type"],
                    "function": {
                        "name": "".join(fn["name"]),
                        "arguments": "".join(fn["arguments"]),
                    },
                })
            message["tool_calls"] = ordered
        out: dict[str, object] = {
            "id": self._id,
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": self._finish_reason,
                }
            ],
        }
        if self._model is not None:
            out["model"] = self._model
        if self._usage is not None:
            out["usage"] = self._usage
        return out

    def _drain_lines(self, *, final: bool = False) -> None:
        while "\n" in self._buf:
            raw_line, self._buf = self._buf.split("\n", 1)
            self._process_line(raw_line.rstrip("\r"))
        if final and self._buf.strip():
            self._process_line(self._buf.rstrip("\r"))
            self._buf = ""

    def _process_line(self, line: str) -> None:
        if not line or line.startswith(":"):
            return
        if not line.startswith("data:"):
            return
        payload = line[5:].strip()
        if not payload:
            return
        if payload == "[DONE]":
            self.done = True
            return
        try:
            obj = json.loads(payload)
        except ValueError as exc:
            raise ProviderError(
                "provider stream returned invalid JSON",
                code="provider_response",
                retryable=False,
                dispatched=True,
            ) from exc
        if not isinstance(obj, dict):
            raise ProviderError(
                "provider stream chunk must be a JSON object",
                code="provider_response",
                retryable=False,
                dispatched=True,
            )
        if "error" in obj and obj["error"] is not None:
            raise ProviderError(
                "provider stream returned an error",
                code="provider_response",
                retryable=False,
                dispatched=True,
            )
        self._frames += 1
        if isinstance(obj.get("id"), str) and obj["id"] and not self._id:
            self._id = obj["id"]
        if "model" in obj and obj["model"] is not None and self._model is None:
            self._model = obj["model"]
        usage = obj.get("usage")
        if isinstance(usage, dict) and usage:
            self._usage = usage
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices:
            return
        choice = choices[0]
        if not isinstance(choice, dict):
            return
        if choice.get("finish_reason"):
            self._finish_reason = str(choice["finish_reason"])
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            return
        if isinstance(delta.get("role"), str) and delta["role"] and not self._role:
            self._role = delta["role"]
        content = delta.get("content")
        if isinstance(content, str) and content:
            self._content.append(content)
            self._emit(ChatStreamDelta(content=content))
        reasoning = delta.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            self._has_reasoning_content = True
            self._reasoning.append(reasoning)
            self._emit(ChatStreamDelta(reasoning=reasoning))
        elif isinstance(delta.get("reasoning"), str) and delta["reasoning"]:
            r_text = delta["reasoning"]
            self._has_reasoning_content = True
            self._reasoning.append(r_text)
            self._emit(ChatStreamDelta(reasoning=r_text))
        raw_tcs = delta.get("tool_calls")
        if isinstance(raw_tcs, list):
            for raw_tc in raw_tcs:
                if not isinstance(raw_tc, dict):
                    continue
                idx = raw_tc.get("index", 0)
                if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
                    idx = 0
                slot = self._tool_calls.setdefault(
                    idx,
                    {
                        "id": "",
                        "type": "function",
                        "function": {"name": [], "arguments": []},
                    },
                )
                tc_id = ""
                if isinstance(raw_tc.get("id"), str) and raw_tc["id"] and not slot["id"]:
                    slot["id"] = raw_tc["id"]
                    tc_id = raw_tc["id"]
                if isinstance(raw_tc.get("type"), str) and raw_tc["type"]:
                    slot["type"] = raw_tc["type"]
                fn_delta = raw_tc.get("function")
                name_delta = ""
                args_delta = ""
                if isinstance(fn_delta, dict):
                    if isinstance(fn_delta.get("name"), str) and fn_delta["name"]:
                        cur_name = "".join(slot["function"]["name"])
                        if fn_delta["name"] != cur_name:
                            slot["function"]["name"].append(fn_delta["name"])
                            name_delta = fn_delta["name"]
                    if isinstance(fn_delta.get("arguments"), str) and fn_delta["arguments"]:
                        slot["function"]["arguments"].append(fn_delta["arguments"])
                        args_delta = fn_delta["arguments"]
                if tc_id or name_delta or args_delta:
                    self._emit(
                        ChatStreamDelta(
                            tool_call_index=idx,
                            tool_call_id=tc_id,
                            tool_name=name_delta,
                            arguments_delta=args_delta,
                        )
                    )


class ChatModel(_ConcreteChatProvider):
    """A single OpenAI-compatible chat endpoint with native tool calling."""

    def __init__(self, meter: SpendMeter, *, env: dict | None = None, model: str | None = None,
                 max_completion_tokens: int = 2048, temperature: float = 0.0,
                 timeout: int = 180, provider: str | None = None,
                 self_hosted: bool | None = None,
                 options: dict | None = None,
                 egress_policy: ProviderEgressPolicy | None = None,
                 runtime_guard: ProviderRuntimeGuard | None = None,
                 shared_quota: SQLiteProviderQuota | None = None,
                 connection_pool: ProviderConnectionPool | None = None):
        env = env if env is not None else load_env()
        raw_base = env.get("AGENT_OPENAI_BASE_URL") or ""
        self._key = env.get("AGENT_OPENAI_API_KEY") or ""
        self.model = model or env.get("AGENT_OPENAI_MODEL") or ""
        env_provider = (provider or env.get("AGENT_PROVIDER") or "").strip()
        provider_key = env_provider.casefold()
        if self_hosted is None:
            parsed_self_hosted = _parse_optional_bool_env(
                str(env.get("AGENT_MODEL_SELF_HOSTED") or ""), "AGENT_MODEL_SELF_HOSTED"
            )
            if parsed_self_hosted is not None:
                self.self_hosted = parsed_self_hosted
            else:
                self.self_hosted = (provider_key == "ollama")
        elif type(self_hosted) is not bool:
            raise TypeError("self_hosted must be a boolean or None")
        else:
            self.self_hosted = self_hosted
        self.supports_streaming = True
        allow_no_key = self.self_hosted or provider_key in {"ollama", "openai-compatible"}
        # A label for the ledger, nothing more. It has no behavioural meaning -- the code path
        # is the same for every OpenAI-compatible endpoint -- and defaults to the host in the
        # base URL so switching providers needs no code change, only .env.
        if not (raw_base and self.model and (self._key or allow_no_key)):
            raise ProviderError(
                "AGENT_OPENAI_BASE_URL / _API_KEY / _MODEL are not all set. "
                "`AGENT_OPENAI_MODEL_PRO` was renamed to `AGENT_OPENAI_MODEL`: nothing "
                "ever used a second tier, and the old name made a flash model only "
                "settable through a key called PRO. It is not read as a fallback -- an "
                "unnoticed old name would silently pick a different model than intended.")
        if (not isinstance(raw_base, str) or not isinstance(self._key, str)
                or not isinstance(self.model, str)
                or any(re.search(r"[\x00-\x1f\x7f]", value)
                       for value in (raw_base, self._key, self.model))):
            raise ProviderError("provider endpoint, credential, and model must be safe strings")
        self.base = _provider_base_url(raw_base)
        try:
            _validate_self_hosted(env_provider, self.base, self.self_hosted)
        except ValueError as exc:
            raise ProviderError(str(exc), code="provider_configuration") from exc
        provider = env_provider or _host_label(self.base)
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("provider timeout must be a positive finite number")
        if (isinstance(max_completion_tokens, bool)
                or not isinstance(max_completion_tokens, int)
                or not 1 <= max_completion_tokens <= 1_000_000):
            raise ValueError("max_completion_tokens must be an integer from 1 to 1000000")
        if (isinstance(temperature, bool) or not isinstance(temperature, (int, float))
                or not math.isfinite(temperature) or not 0 <= temperature <= 2):
            raise ValueError("temperature must be a finite number from 0 to 2")
        if shared_quota is not None and not isinstance(shared_quota, SQLiteProviderQuota):
            raise TypeError("shared_quota must be SQLiteProviderQuota or None")
        self.shared_quota = shared_quota
        self.meter = meter
        # Fail now, loudly, rather than book a run at another model's rates.
        meter.price = price_for(self.model, self_hosted=self.self_hosted)
        self.provider = provider
        self.max_completion_tokens = max_completion_tokens
        self.temperature = temperature
        self.timeout = timeout
        self.egress_policy = egress_policy or DEFAULT_PROVIDER_EGRESS_POLICY
        self.runtime_guard = (ProviderRuntimeGuard()
                              if runtime_guard is None else runtime_guard)
        if not isinstance(self.runtime_guard, ProviderRuntimeGuard):
            raise TypeError("runtime_guard must be ProviderRuntimeGuard or None")
        if connection_pool is not None and not isinstance(connection_pool, ProviderConnectionPool):
            raise TypeError("connection_pool must be ProviderConnectionPool or None")
        if connection_pool is not None:
            self._connections = connection_pool
            self._owns_connections = False
            self._transport_retries = 0
        else:
            self._owns_connections = True
        if options is not None and not isinstance(options, dict):
            raise ValueError("provider options must be an object or None")
        selected = ({k: v for k, v in options.items()
                     if k not in _RESERVED_BODY and k not in REASONING_FIELDS}
                    if options is not None else options_for(self.model))
        self.options = request_options(self.model, self.base, selected)

    def complete(self, messages: list[dict], tools: list[dict] | None, run_id: str,
                 max_tokens: int | None = None, options: dict | None = None,
                 timeout_s: float | None = None) -> dict:
        return self._complete(
            messages, tools, run_id, max_tokens=max_tokens, options=options,
            timeout_s=timeout_s, cancelled=None)

    def complete_cancellable(
            self, messages: list[dict], tools: list[dict] | None, run_id: str,
            *, cancelled, max_tokens: int | None = None, options: dict | None = None,
            timeout_s: float | None = None) -> dict:
        """Complete one call while allowing the owning turn to abort its socket."""
        if not callable(cancelled):
            raise TypeError("cancelled must be callable")
        return self._complete(
            messages, tools, run_id, max_tokens=max_tokens, options=options,
            timeout_s=timeout_s, cancelled=cancelled)

    def complete_stream_cancellable(
            self, messages: list[dict], tools: list[dict] | None, run_id: str,
            *, cancelled, on_delta: Callable[[ChatStreamDelta], None] | None = None,
            max_tokens: int | None = None, options: dict | None = None,
            timeout_s: float | None = None) -> dict:
        """Complete one call using SSE streaming when ``on_delta`` is provided."""
        if not callable(cancelled):
            raise TypeError("cancelled must be callable")
        if on_delta is not None and not callable(on_delta):
            raise TypeError("on_delta must be callable or None")
        use_stream = on_delta is not None
        return self._complete(
            messages, tools, run_id, max_tokens=max_tokens, options=options,
            timeout_s=timeout_s, cancelled=cancelled,
            stream=use_stream, on_delta=on_delta)

    def _complete(self, messages: list[dict], tools: list[dict] | None, run_id: str,
                  *, max_tokens: int | None, options: dict | None,
                  timeout_s: float | None, cancelled,
                  stream: bool = False,
                  on_delta: Callable[[ChatStreamDelta], None] | None = None) -> dict:
        """`max_tokens` overrides the per-call ceiling for this one request.

        The action loop's 2,048 is frozen: one structured tool call never needs more, and a
        model that spends thousands of reasoning tokens per click buys nothing. A contract
        document is a different shape of answer, and the shared ceiling truncated it mid-JSON
        in four of six source-arm runs, which measured the ceiling rather than the contract.

        Ordinary calls explicitly disable reasoning for supported endpoints. A server call
        site can select a complex-plan scenario through options; answer-budget growth does
        not increase reasoning effort. Model configuration cannot select the scenario.
        """
        effective_max_tokens = self.max_completion_tokens if max_tokens is None else max_tokens
        if (isinstance(effective_max_tokens, bool)
                or not isinstance(effective_max_tokens, int)
                or not 1 <= effective_max_tokens <= 1_000_000):
            raise ValueError("max_tokens must be an integer from 1 to 1000000")
        if options is not None and not isinstance(options, dict):
            raise ValueError("provider options must be an object or None")
        body = {"model": self.model, "messages": messages, "temperature": self.temperature,
                "max_tokens": effective_max_tokens}
        tool_choice = (options or {}).get("tool_choice", "auto")
        if not isinstance(tool_choice, str) or tool_choice not in {"auto", "required"}:
            raise ValueError("tool_choice must be auto or required")
        if tool_choice == "required" and not tools:
            raise ValueError("required tool_choice needs offered tools")
        selected = dict(self.options)
        if options:
            selected.update({k: v for k, v in options.items() if k not in _RESERVED_BODY})
        ropts = request_options(self.model, self.base, selected)
        body.update(ropts)
        if self.model.startswith("gpt-") and "reasoning_effort" in ropts:
            body.pop("temperature", None)
            if max_tokens is None:
                body["max_tokens"] = max(effective_max_tokens, 8192)
            body["messages"] = [
                {k: v for k, v in m.items() if k != "reasoning_content"}
                for m in messages
            ]
        if tools:
            body["tools"] = tools
            body["tool_choice"] = tool_choice
            # This deployment rejects required even with thinking disabled.
            # Preserve the caller's required response contract below; only the
            # wire encoding changes, and a text response still fails closed.
            if (tool_choice == "required" and self.model == "deepseek-v4.1-flash"
                    and urllib.parse.urlsplit(self.base).hostname == "token-plan.cn-beijing.maas.aliyuncs.com"):
                body["tool_choice"] = "auto"
        if stream:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
        data, request_id = self._request_completion_with_receipt(
            body, run_id, timeout_s=timeout_s, cancelled=cancelled,
            allow_stream=stream, on_delta=on_delta)
        choices = data.get("choices") or []
        if not isinstance(choices, list) or not choices:
            raise ProviderError("provider returned no choices", request_id=request_id)
        choice = choices[0]
        if not isinstance(choice, dict):
            raise ProviderError("provider choice must be an object", request_id=request_id)
        message = choice.get("message") or {}
        if not isinstance(message, dict):
            raise ProviderError("provider message must be an object", request_id=request_id)
        if tool_choice == "required" and not (
                isinstance(message.get("tool_calls"), list) and message["tool_calls"]):
            raise ProviderError("provider did not return a required tool declaration",
                code="provider_tool_response", retryable=False, dispatched=True,
                request_id=request_id)
        message["finish_reason"] = choice.get("finish_reason") or ""
        message.setdefault("reasoning",
                           message.get("reasoning_content") or message.get("reasoning") or "")
        return message

    def request_completion(self, body: dict, run_id: str,
                           *, timeout_s: float | None = None) -> dict:
        """Dispatch one caller-serialized chat completion through the protected provider path.

        This entry point exists for a pinned framework adapter such as PageAgent that owns its
        native message and tool-choice serialization. It neither injects nor rewrites request
        fields; it enforces the configured endpoint/model, data boundary, budgets and spend
        accounting, then returns the full OpenAI-compatible response.
        """
        data, _request_id = self._request_completion_with_receipt(
            body, run_id, timeout_s=timeout_s)
        return data

    def _request_completion_with_receipt(
            self, body: dict, run_id: str,
            *, timeout_s: float | None = None, cancelled=None,
            allow_stream: bool = False,
            on_delta: Callable[[ChatStreamDelta], None] | None = None) -> tuple[dict, str]:
        if timeout_s is not None and (
                isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
                or not math.isfinite(timeout_s) or timeout_s <= 0):
            raise ValueError("timeout_s must be a positive finite number")
        if not isinstance(body, dict):
            raise ProviderError("provider request body must be an object")
        if body.get("model") != self.model:
            raise ProviderError("provider request model must match the configured model")
        want_stream = body.get("stream") is True
        if body.get("stream") not in (None, False) and not (allow_stream and want_stream):
            raise ProviderError("streaming provider responses are unsupported")
        getattr(
            self, "egress_policy", DEFAULT_PROVIDER_EGRESS_POLICY
        ).inspect_completion_body(body)
        request_timeout = self.timeout if timeout_s is None else min(self.timeout, timeout_s)
        try:
            payload = json.dumps(
                body, ensure_ascii=False, separators=(",", ":"),
                allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, OverflowError) as exc:
            raise ProviderError("provider request body must be finite JSON") from exc
        if len(payload) > MAX_PROVIDER_REQUEST_BYTES:
            raise ProviderError("provider request body exceeds the 2 MiB limit")
        if cancelled is not None and cancelled():
            raise ProviderError(
                "provider call cancelled before dispatch", code="provider_cancelled",
                retryable=False, dispatched=False)
        within_allowance = getattr(self.meter, "within_allowance", None)
        if within_allowance is not None and not within_allowance():
            raise ProviderError("the daily model allowance is spent",
                                code="provider_allowance_spent", retryable=False,
                                dispatched=False)
        guard = getattr(self, "runtime_guard", None)
        acquired = False
        request_id = ""
        request_dispatched = False
        try:
            waited_s = (
                guard.acquire(request_timeout, cancelled=cancelled)
                if guard is not None and cancelled is not None else
                guard.acquire(request_timeout) if guard is not None else 0.0)
            acquired = guard is not None
            socket_timeout = request_timeout - waited_s
            if socket_timeout <= 0:
                raise ProviderError(
                    "provider concurrency wait exhausted the request deadline",
                    code="provider_capacity",
                )
            quota = getattr(self, "shared_quota", None)
            if quota is not None and not quota.reserve():
                raise ProviderError("shared provider request quota exhausted",
                                    code="provider_capacity", dispatched=False)
            request_id = uuid.uuid4().hex
            url = f"{self.base}/chat/completions"
            headers = {"content-type": "application/json",
                       "user-agent": "web-operation-agent/0.3",
                       "x-woa-request-id": request_id}
            if want_stream:
                headers["accept"] = "text/event-stream"
            active_tp = current_traceparent()
            if active_tp:
                headers["traceparent"] = active_tp
            if self._key:
                headers["authorization"] = f"Bearer {self._key}"
            try:
                if want_stream:
                    accumulator = _SseCompletionAccumulator(on_delta=on_delta)
                    self._post_completion(
                        url, payload, headers, socket_timeout,
                        cancelled=cancelled, on_chunk=accumulator.feed_bytes)
                    request_dispatched = True
                    data = accumulator.finish()
                else:
                    raw_response = self._post_completion(
                        url, payload, headers, socket_timeout, cancelled=cancelled)
                    request_dispatched = True
                    if len(raw_response) > MAX_PROVIDER_RESPONSE_BYTES:
                        raise ProviderError(
                            "provider response exceeds the 4 MiB limit",
                            code="provider_response",
                            request_id=request_id,
                        )
                    data = json.loads(raw_response)
            except _ProviderHTTPStatus as e:
                transient = e.status in {408, 425, 429} or 500 <= e.status <= 599
                error_code = _provider_http_error_code(e.status)
                if guard is not None:
                    guard.record_outcome(
                        ProviderOutcome.TRANSIENT_PROVIDER_FAILURE if transient
                        else ProviderOutcome.PERMANENT_PROVIDER_FAILURE)
                self.meter.record_unmetered(
                    provider=self.provider, model=self.model, run_id=run_id,
                    request_id=request_id, error_code=error_code)
                raise ProviderError(
                    f"provider returned HTTP {e.status}", code=error_code,
                    retryable=transient, request_id=request_id, dispatched=True,
                    retry_after_s=e.retry_after_s) from e
            except ProviderError as exc:
                if guard is not None:
                    guard.record_outcome(self._provider_outcome(exc))
                dispatched = (request_dispatched
                              if exc.dispatched is None else exc.dispatched)
                exc.dispatched = dispatched
                if dispatched:
                    exc.request_id = exc.request_id or request_id
                    self.meter.record_unmetered(
                        provider=self.provider, model=self.model, run_id=run_id,
                        request_id=request_id, error_code=exc.code)
                else:
                    exc.request_id = ""
                raise
            except Exception as e:
                deadline = self._is_deadline_error(e)
                if guard is not None:
                    guard.record_outcome(
                        ProviderOutcome.DEADLINE if deadline
                        else ProviderOutcome.TRANSIENT_PROVIDER_FAILURE)
                error_code = "provider_deadline" if deadline else "provider_transport"
                self.meter.record_unmetered(
                    provider=self.provider, model=self.model, run_id=run_id,
                    request_id=request_id, error_code=error_code)
                # A missing reply cannot distinguish a failed send from a lost
                # response. The ledger keeps the ID and unknown usage.
                raise ProviderError(
                    f"provider call failed: {type(e).__name__}",
                    code=error_code, retryable=False,
                    request_id=request_id, dispatched=True,
                ) from e
            else:
                if guard is not None:
                    guard.record_outcome(ProviderOutcome.SUCCESS)
        finally:
            if acquired:
                guard.release()
        if not isinstance(data, dict):
            self.meter.record_unmetered(
                provider=self.provider, model=self.model, run_id=run_id,
                request_id=request_id, error_code="provider_response")
            raise ProviderError(
                "provider response must be a JSON object",
                code="provider_response", request_id=request_id)
        usage = data.get("usage") or {}
        if (not isinstance(usage, dict)
                or "prompt_tokens" not in usage
                or "completion_tokens" not in usage):
            reported_model = data.get("model")
            try:
                reported_model = SpendMeter._reported_model(reported_model)
            except ValueError:
                reported_model = ""
            self.meter.record_unmetered(
                provider=self.provider, model=self.model, run_id=run_id,
                request_id=request_id, error_code="provider_usage",
                reported_model=reported_model or None)
            raise ProviderError(
                "provider usage must report prompt_tokens and completion_tokens",
                code="provider_usage", request_id=request_id)
        # Record before inspecting the answer: a malformed reply still cost money.
        try:
            reported_model = data.get("model")
            if reported_model is not None and not isinstance(reported_model, str):
                raise ValueError("provider reported model is invalid")
            self.meter.record(
                provider=self.provider, model=self.model, run_id=run_id, usage=usage,
                request_id=request_id, reported_model=reported_model)
        except ValueError as exc:
            self.meter.record_unmetered(
                provider=self.provider, model=self.model, run_id=run_id,
                request_id=request_id, error_code="provider_usage")
            raise ProviderError(
                "provider usage is invalid",
                code="provider_usage", request_id=request_id) from exc
        return data, request_id

    @staticmethod
    def _provider_outcome(error: ProviderError) -> ProviderOutcome:
        if error.code == "provider_cancelled":
            return ProviderOutcome.CANCELLED
        if error.code == "provider_deadline":
            return ProviderOutcome.DEADLINE
        return (ProviderOutcome.TRANSIENT_PROVIDER_FAILURE if error.retryable
                else ProviderOutcome.PERMANENT_PROVIDER_FAILURE)

    @staticmethod
    def _is_deadline_error(error: BaseException) -> bool:
        return isinstance(error, (TimeoutError, httpx.TimeoutException))

    def _post_completion(
        self,
        url: str,
        payload: bytes,
        headers: dict[str, str],
        timeout_s: float,
        *,
        cancelled=None,
        on_chunk: Callable[[bytes], None] | None = None,
    ) -> bytes:
        """POST through the pooled ``httpx`` provider transport with optional cancellation."""
        cache = self._connection_cache()

        def _count_retry() -> None:
            self._transport_retries = self.__dict__.get("_transport_retries", 0) + 1

        return cache.post(
            url,
            payload=payload,
            headers=headers,
            timeout_s=timeout_s,
            cancelled=cancelled,
            on_retry=_count_retry,
            on_chunk=on_chunk,
        )

    def close_connections(self) -> None:
        """Close the idle provider connections this model owns for reuse."""
        if not self.__dict__.get("_owns_connections", True):
            return
        cache = self.__dict__.get("_connections")
        if cache is not None:
            cache.close_all()

    def _connection_cache(self) -> ProviderConnectionPool:
        cache = self.__dict__.get("_connections")
        if cache is None:
            cache = self.__dict__.setdefault("_connections", ProviderConnectionPool())
            self.__dict__.setdefault("_owns_connections", True)
            self.__dict__.setdefault("_transport_retries", 0)
        return cache
