"""Content-free operational telemetry backed by OpenTelemetry SDK, prometheus-client, and httpx."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
import contextvars
from dataclasses import dataclass, field
import hashlib
import json
import queue
import re
import secrets
import threading
import time

import httpx
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.id_generator import IdGenerator
from opentelemetry.trace import (
    NonRecordingSpan,
    SpanContext,
    SpanKind,
    Status,
    StatusCode,
    TraceFlags,
    set_span_in_context,
)
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from .chat import require_chat_port


_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_PROM_LABEL_VALUE = re.compile(r"[^A-Za-z0-9_.:-]")
_BROWSER_TOOLS = frozenset({"observe", "open_route", "click", "fill", "select",
                            "submit", "back", "open_source_route", "apply_facet"})
_TOOL_END = frozenset({"action_receipt", "business_tool_result",
                       "business_tool_rejected", "business_tool_permission_denied"})
_TURN_DURATION_BUCKETS = (0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0, 60.0, 120.0)
_ALLOWED_STATUSES = frozenset({
    "finished", "needs_input", "declined", "cancelled",
    "refused", "indeterminate", "failed", "task_failed", "unknown",
})

_W3C_PROPAGATOR = TraceContextTextMapPropagator()
_TRACEPARENT_VAR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "woa_traceparent", default=""
)
_NEXT_IDS_VAR: contextvars.ContextVar[tuple[int, int] | None] = contextvars.ContextVar(
    "woa_otel_next_ids", default=None
)
_CURRENT_RUN_ID_VAR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "woa_otel_run_id", default=""
)


class _ScopedDeterministicIdGenerator(IdGenerator):
    """OpenTelemetry IdGenerator supporting deterministic run-scoped trace/span IDs."""

    def generate_span_id(self) -> int:
        override = _NEXT_IDS_VAR.get()
        if override is not None and override[1]:
            return override[1]
        return int.from_bytes(secrets.token_bytes(8), "big") or 1

    def generate_trace_id(self) -> int:
        override = _NEXT_IDS_VAR.get()
        if override is not None and override[0]:
            return override[0]
        return int.from_bytes(secrets.token_bytes(16), "big") or 1


class _MemorySpanBuffer(SpanExporter):
    """Collects completed OpenTelemetry SDK ReadableSpans per turn before async OTLP dispatch."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_run: dict[str, list[ReadableSpan]] = {}

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        run_id = _CURRENT_RUN_ID_VAR.get()
        if run_id:
            with self._lock:
                self._by_run.setdefault(run_id, []).extend(spans)
        return SpanExportResult.SUCCESS

    def pop_run(self, run_id: str) -> list[ReadableSpan]:
        with self._lock:
            return self._by_run.pop(run_id, [])

    def shutdown(self) -> None:
        with self._lock:
            self._by_run.clear()


def parse_traceparent(header: str | None) -> tuple[str, str, str] | None:
    """Parse a W3C Trace Context ``traceparent`` header via OpenTelemetry's W3C propagator."""
    if not isinstance(header, str):
        return None
    normalized = header.strip().lower()
    if not normalized:
        return None
    ctx = _W3C_PROPAGATOR.extract(carrier={"traceparent": normalized})
    sc = trace.get_current_span(ctx).get_span_context()
    if not sc.is_valid:
        return None
    return f"{sc.trace_id:032x}", f"{sc.span_id:016x}", f"{int(sc.trace_flags):02x}"


def format_traceparent(trace_id: str, span_id: str, flags: str = "01") -> str:
    parsed = parse_traceparent(f"00-{trace_id}-{span_id}-{flags}")
    if parsed is None:
        raise ValueError("invalid W3C traceparent components")
    t_id, s_id, fl = parsed
    return f"00-{t_id}-{s_id}-{fl}"


def new_traceparent(flags: str = "01") -> str:
    return format_traceparent(secrets.token_hex(16), secrets.token_hex(8), flags)


def current_traceparent() -> str:
    """Return the active W3C traceparent for the current execution context, or empty string."""
    return _TRACEPARENT_VAR.get()


@contextmanager
def bind_traceparent(header: str | None):
    """Bind a validated W3C traceparent (minting one if absent/invalid) for the current scope."""
    parsed = parse_traceparent(header)
    if parsed is None:
        value = new_traceparent()
    else:
        trace_id, _parent_span_id, flags = parsed
        value = format_traceparent(trace_id, secrets.token_hex(8), flags)
    token = _TRACEPARENT_VAR.set(value)
    try:
        yield value
    finally:
        _TRACEPARENT_VAR.reset(token)


def _otel_attr_dict(key: str, value: object) -> dict:
    if isinstance(value, bool):
        encoded = {"boolValue": value}
    elif isinstance(value, int):
        encoded = {"intValue": str(value)}
    elif isinstance(value, float):
        encoded = {"doubleValue": value}
    else:
        encoded = {"stringValue": str(value)}
    return {"key": key, "value": encoded}


def _readable_span_to_otlp_json(span: ReadableSpan) -> dict:
    sc = span.context
    attrs = [
        _otel_attr_dict(k, v)
        for k, v in (span.attributes or {}).items()
    ]
    status_code = 1 if span.status.status_code != StatusCode.ERROR else 2
    payload = {
        "traceId": f"{sc.trace_id:032x}",
        "spanId": f"{sc.span_id:016x}",
        "name": span.name,
        "kind": 1,
        "startTimeUnixNano": str(max(0, int(span.start_time or 0))),
        "endTimeUnixNano": str(max(int(span.start_time or 0), int(span.end_time or 0))),
        "attributes": attrs,
        "status": {"code": status_code},
    }
    if span.parent is not None and span.parent.is_valid:
        payload["parentSpanId"] = f"{span.parent.span_id:016x}"
    return payload


@dataclass
class _Run:
    started_ns: int
    span_count: int = 0
    model_started_ns: int | None = None
    tools: dict[int, tuple[int, str]] = field(default_factory=dict)
    answer_started_ns: int | None = None
    model_wait_ms: float = 0.0
    model_calls: int = 0
    alerts: set[str] = field(default_factory=set)
    trace_id: str = ""
    parent_span_id: str = ""


class RuntimeObservability:
    """Content-free operational telemetry backed by OpenTelemetry SDK and prometheus-client.

    Translates redacted ``SessionLedger`` events into official OpenTelemetry ``TracerProvider`` /
    ``MeterProvider`` signals and ``prometheus_client`` metrics without retaining any prompt,
    tool payload, or business content. Network export runs asynchronously over ``httpx`` so a
    collector outage can never block or fail a user turn.
    """

    def __init__(self, *, service_name: str = "web-operation-agent",
                 otlp_endpoint: str = "", alert_webhook: str = "",
                 cost_alert_cny: float | None = None, timeout_s: float = 2.0,
                 queue_size: int = 1024,
                 span_exporters: Sequence[SpanExporter] = ()):
        if not _LABEL.fullmatch(service_name):
            raise ValueError("telemetry service_name is invalid")
        for name, value in (("otlp_endpoint", otlp_endpoint),
                            ("alert_webhook", alert_webhook)):
            if not isinstance(value, str) or len(value) > 2_000:
                raise ValueError(f"{name} is invalid")
        if cost_alert_cny is not None and (
                isinstance(cost_alert_cny, bool) or not isinstance(cost_alert_cny, (int, float))
                or not 0 < cost_alert_cny <= 1_000_000):
            raise ValueError("cost_alert_cny must be a positive number")
        if isinstance(queue_size, bool) or not isinstance(queue_size, int) or not 1 <= queue_size <= 65_536:
            raise ValueError("queue_size must be an integer from 1 to 65536")
        self.service_name = service_name
        self._prom_service = _PROM_LABEL_VALUE.sub("_", self.service_name)
        self.otlp_endpoint = otlp_endpoint.rstrip("/")
        self.alert_webhook = alert_webhook
        self.cost_alert_cny = float(cost_alert_cny) if cost_alert_cny is not None else None
        self.timeout_s = float(timeout_s)
        self._runs: dict[str, _Run] = {}
        self._lock = threading.RLock()
        self._closed = False
        self._queue: queue.Queue[tuple[str, dict] | None] = queue.Queue(maxsize=queue_size)
        self._counters = {
            "turns": 0, "failed_turns": 0, "provider_failures": 0,
            "provider_deadlines": 0, "provider_retries": 0,
            "indeterminate_writes": 0,
            "stale_runs_reaped": 0, "maintenance_failures": 0,
            "exports_failed": 0, "exports_dropped": 0, "alerts_failed": 0,
        }
        self._provider_failure_streak = 0
        self._provider_deadline_streak = 0

        # Official OpenTelemetry SDK providers
        self._otel_resource = Resource.create({"service.name": self.service_name})
        self._span_buffer = _MemorySpanBuffer()
        self.tracer_provider = TracerProvider(
            resource=self._otel_resource,
            id_generator=_ScopedDeterministicIdGenerator(),
        )
        self.tracer_provider.add_span_processor(SimpleSpanProcessor(self._span_buffer))
        for exporter in span_exporters:
            self.tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
        self._tracer = self.tracer_provider.get_tracer("web_operation_agent")

        self._metric_reader = InMemoryMetricReader()
        self.meter_provider = MeterProvider(
            resource=self._otel_resource,
            metric_readers=[self._metric_reader],
        )
        self._meter = self.meter_provider.get_meter("web_operation_agent")
        self._otel_turn_duration = self._meter.create_gauge(
            "woa.turn.duration", unit="s", description="End-to-end turn duration."
        )
        self._otel_model_wait = self._meter.create_gauge(
            "woa.model.wait", unit="ms", description="Provider admission wait duration."
        )
        self._otel_model_calls = self._meter.create_gauge(
            "woa.model.calls", unit="{call}", description="Model calls in the turn."
        )

        # Official prometheus-client registry and instruments
        self._prom_registry = CollectorRegistry(auto_describe=True)
        self._prom_turns = Counter(
            "woa_turns",
            "Completed agent turns by whitelisted status.",
            ["service", "status"],
            registry=self._prom_registry,
        )
        self._prom_turns.labels(service=self._prom_service, status="finished")
        self._prom_scalar_counters = {
            "failed_turns": Counter(
                "woa_failed_turns", "Failed turns.", ["service"], registry=self._prom_registry
            ),
            "provider_failures": Counter(
                "woa_provider_failures", "Provider failure outcomes.", ["service"], registry=self._prom_registry
            ),
            "provider_deadlines": Counter(
                "woa_provider_deadlines", "Provider deadline outcomes.", ["service"], registry=self._prom_registry
            ),
            "provider_retries": Counter(
                "woa_provider_retries", "Audited transient provider retries.", ["service"], registry=self._prom_registry
            ),
            "indeterminate_writes": Counter(
                "woa_indeterminate_writes",
                "Indeterminate writes requiring reconciliation.",
                ["service"],
                registry=self._prom_registry,
            ),
            "stale_runs_reaped": Counter(
                "woa_stale_runs_reaped",
                "Telemetry runs reaped without terminal event.",
                ["service"],
                registry=self._prom_registry,
            ),
            "exports_failed": Counter(
                "woa_exports_failed", "Failed OTLP export attempts.", ["service"], registry=self._prom_registry
            ),
            "exports_dropped": Counter(
                "woa_exports_dropped",
                "OTLP payloads dropped due to full queue.",
                ["service"],
                registry=self._prom_registry,
            ),
            "alerts_failed": Counter(
                "woa_alerts_failed", "Failed alert webhook deliveries.", ["service"], registry=self._prom_registry
            ),
        }
        for counter in self._prom_scalar_counters.values():
            counter.labels(service=self._prom_service)
        self._prom_duration = Histogram(
            "woa_turn_duration_seconds",
            "End-to-end turn duration histogram.",
            ["service"],
            buckets=_TURN_DURATION_BUCKETS,
            registry=self._prom_registry,
        )
        self._prom_duration.labels(service=self._prom_service)
        self._prom_active_runs = Gauge(
            "woa_active_runs", "Currently active telemetry runs.", ["service"], registry=self._prom_registry
        )
        self._prom_failure_streak = Gauge(
            "woa_provider_failure_streak",
            "Consecutive provider failures.",
            ["service"],
            registry=self._prom_registry,
        )
        self._prom_deadline_streak = Gauge(
            "woa_provider_deadline_streak",
            "Consecutive provider deadlines.",
            ["service"],
            registry=self._prom_registry,
        )
        self._prom_extra_gauges: dict[str, Gauge] = {}

        self._http_client = httpx.Client(
            timeout=self.timeout_s,
            follow_redirects=False,
            trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=4, max_connections=8),
        )
        self._worker = threading.Thread(
            target=self._send_loop, name="woa-otel-export", daemon=True)
        self._worker.start()

    def _inc_counter(self, key: str, amount: int = 1) -> None:
        self._counters[key] += amount
        prom_counter = self._prom_scalar_counters.get(key)
        if prom_counter is not None and amount > 0:
            prom_counter.labels(service=self._prom_service).inc(amount)

    def bind_run_trace(self, run_id: str, traceparent: str | None) -> None:
        """Associate an inbound W3C traceparent with ``run_id`` for OTLP span linkage."""
        if not isinstance(run_id, str) or not _LABEL.fullmatch(run_id):
            return
        parsed = parse_traceparent(traceparent)
        if parsed is None:
            return
        trace_id, parent_span_id, _flags = parsed
        with self._lock:
            run = self._runs.setdefault(run_id, _Run(time.time_ns()))
            run.trace_id = trace_id
            run.parent_span_id = parent_span_id

    @staticmethod
    def _ns(event: dict) -> int:
        value = event.get("t")
        return int(float(value) * 1_000_000_000) if isinstance(value, (int, float)) \
            else time.time_ns()

    @staticmethod
    def _ids(run_id: str, name: str, index: int = 0, *,
             trace_id: str = "") -> tuple[int, int]:
        trace_hex = trace_id or hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:32]
        span_hex = hashlib.sha256(f"{run_id}\0{name}\0{index}".encode("utf-8")).hexdigest()[:16]
        return int(trace_hex, 16) or 1, int(span_hex, 16) or 1

    def _emit_otel_span(self, run_id: str, run: _Run, name: str, started_ns: int, ended_ns: int,
                        *, outcome: str = "ok", attributes: Mapping[str, str | int | float | bool] | None = None) -> None:
        trace_int, span_int = self._ids(run_id, name, run.span_count, trace_id=run.trace_id)
        run.span_count += 1
        parent_ctx = None
        if run.parent_span_id:
            parent_sc = SpanContext(
                trace_id=trace_int,
                span_id=int(run.parent_span_id, 16),
                is_remote=True,
                trace_flags=TraceFlags(TraceFlags.SAMPLED),
            )
            parent_ctx = set_span_in_context(NonRecordingSpan(parent_sc))
        clean_attrs: dict[str, str | int | float | bool] = dict(attributes) if attributes else {}
        id_token = _NEXT_IDS_VAR.set((trace_int, span_int))
        run_token = _CURRENT_RUN_ID_VAR.set(run_id)
        try:
            span = self._tracer.start_span(
                name,
                context=parent_ctx,
                kind=SpanKind.INTERNAL,
                attributes=clean_attrs,
                start_time=max(0, started_ns),
            )
            span.set_status(Status(StatusCode.OK if outcome == "ok" else StatusCode.ERROR))
            span.end(end_time=max(started_ns, ended_ns))
        finally:
            _CURRENT_RUN_ID_VAR.reset(run_token)
            _NEXT_IDS_VAR.reset(id_token)

    def record(self, event: dict) -> None:
        """Consume one already-redacted SessionLedger record."""
        if not isinstance(event, dict):
            return
        run_id = event.get("run_id")
        kind = event.get("event")
        if not isinstance(run_id, str) or not _LABEL.fullmatch(run_id or "") \
                or not isinstance(kind, str):
            return
        now = self._ns(event)
        alert = ""
        export: tuple[dict, dict] | None = None
        with self._lock:
            run = self._runs.setdefault(run_id, _Run(now))
            if not run.trace_id:
                parsed_ctx = parse_traceparent(current_traceparent())
                if parsed_ctx is not None:
                    run.trace_id, run.parent_span_id = parsed_ctx[0], parsed_ctx[1]
            if kind == "provider_retry":
                self._inc_counter("provider_retries")
            elif kind == "provider_egress":
                run.model_started_ns = now
            elif kind in {"provider_failed", "provider_cancelled", "provider_deadline"}:
                if run.model_started_ns is not None:
                    self._emit_otel_span(
                        run_id, run, "woa.model", run.model_started_ns, now,
                        outcome=kind, attributes={"woa.outcome": kind})
                    run.model_started_ns = None
                if kind == "provider_failed":
                    self._inc_counter("provider_failures")
                    self._provider_failure_streak += 1
                    if self._provider_failure_streak == 3:
                        alert = "provider_sustained_failure"
                elif kind == "provider_deadline":
                    self._inc_counter("provider_deadlines")
                    self._provider_deadline_streak += 1
                    if self._provider_deadline_streak == 3:
                        alert = "provider_deadline_sustained"
            elif kind == "tool_call":
                if run.model_started_ns is not None:
                    self._emit_otel_span(run_id, run, "woa.model", run.model_started_ns, now)
                    run.model_started_ns = None
                step = event.get("step")
                tool = event.get("tool")
                if isinstance(step, int) and isinstance(tool, str) and _LABEL.fullmatch(tool):
                    run.tools[step] = (now, tool)
            elif kind in _TOOL_END:
                step = event.get("step")
                started = run.tools.pop(step, None) if isinstance(step, int) else None
                if started is not None:
                    at, tool = started
                    name = "woa.browser" if tool in _BROWSER_TOOLS else "woa.tool"
                    self._emit_otel_span(
                        run_id, run, name, at, now,
                        outcome=("ok" if kind in {"action_receipt", "business_tool_result"} else kind),
                        attributes={"woa.tool": tool, "woa.outcome": kind})
            elif kind == "answer_computed":
                run.answer_started_ns = now
            elif kind in {"answer_verified", "answer_contract_refused"}:
                if run.answer_started_ns is not None:
                    self._emit_otel_span(
                        run_id, run, "woa.answer.verify", run.answer_started_ns, now,
                        outcome=("ok" if kind == "answer_verified" else kind))
                    run.answer_started_ns = None
            elif ((kind == "write_outcome" and event.get("state") == "unknown")
                  or kind == "business_mutation_indeterminate"
                  or (kind == "product_turn_finished"
                      and event.get("terminal_reason") == "indeterminate_write")):
                if "indeterminate_write" not in run.alerts:
                    run.alerts.add("indeterminate_write")
                    self._inc_counter("indeterminate_writes")
                    alert = "indeterminate_write"
            if kind == "product_turn_finished":
                raw_outcome = str(event.get("status") or "unknown")[:64]
                outcome = raw_outcome if raw_outcome in _ALLOWED_STATUSES else "unknown"
                if run.model_started_ns is not None:
                    self._emit_otel_span(
                        run_id, run, "woa.model", run.model_started_ns, now,
                        outcome="incomplete")
                self._emit_otel_span(
                    run_id, run, "woa.turn", run.started_ns, now,
                    outcome="ok" if outcome in {"finished", "needs_input", "declined", "refused"}
                    else outcome,
                    attributes={"woa.status": outcome})
                duration_s = max(0.0, (now - run.started_ns) / 1e9)
                self._prom_duration.labels(service=self._prom_service).observe(duration_s)
                self._prom_turns.labels(service=self._prom_service, status=outcome).inc()
                self._counters["turns"] += 1
                if outcome not in {"finished", "needs_input", "declined", "refused"}:
                    self._inc_counter("failed_turns")

                otel_attrs = {"woa.status": outcome}
                self._otel_turn_duration.set(duration_s, otel_attrs)
                self._otel_model_wait.set(run.model_wait_ms, otel_attrs)
                self._otel_model_calls.set(float(run.model_calls), otel_attrs)

                completed_spans = self._span_buffer.pop_run(run_id)
                if self.otlp_endpoint:
                    export = self._payloads(completed_spans, run, now, outcome)
                self._runs.pop(run_id, None)
        if alert:
            self.alert(alert)
        if export is not None and self.otlp_endpoint:
            self._enqueue("traces", export[0])
            self._enqueue("metrics", export[1])

    def model_wait(self, run_id: str, duration_s: float) -> None:
        if not isinstance(run_id, str) or not _LABEL.fullmatch(run_id):
            return
        with self._lock:
            run = self._runs.setdefault(run_id, _Run(time.time_ns()))
            run.model_wait_ms += max(0.0, float(duration_s) * 1000)

    def model_call(self, run_id: str, duration_s: float, outcome: str,
                   known_cost_cny: float | None = None) -> None:
        if not isinstance(run_id, str) or not _LABEL.fullmatch(run_id):
            return
        with self._lock:
            run = self._runs.setdefault(run_id, _Run(time.time_ns()))
            run.model_calls += 1
            if outcome == "success":
                self._provider_failure_streak = 0
                self._provider_deadline_streak = 0
        if (known_cost_cny is not None and self.cost_alert_cny is not None
                and known_cost_cny >= self.cost_alert_cny):
            self.alert("cost_threshold_exceeded")

    def _payloads(self, completed_spans: Sequence[ReadableSpan], run: _Run, now: int,
                  outcome: str) -> tuple[dict, dict]:
        res_attrs = [
            _otel_attr_dict(k, v)
            for k, v in self._otel_resource.attributes.items()
        ]
        resource = {"attributes": res_attrs}
        traces = {"resourceSpans": [{"resource": resource, "scopeSpans": [{
            "scope": {"name": "web_operation_agent"},
            "spans": [_readable_span_to_otlp_json(sp) for sp in completed_spans],
        }]}]}

        metrics_data = self._metric_reader.get_metrics_data()
        otlp_metrics: list[dict] = []
        if metrics_data is not None:
            for rm in metrics_data.resource_metrics:
                for sm in rm.scope_metrics:
                    for m in sm.metrics:
                        points = getattr(m.data, "data_points", ())
                        matching = [
                            dp for dp in points
                            if dict(dp.attributes or {}).get("woa.status") == outcome
                        ]
                        chosen = matching[-1] if matching else (points[-1] if points else None)
                        if chosen is None:
                            continue
                        otlp_metrics.append({
                            "name": m.name,
                            "unit": m.unit,
                            "gauge": {"dataPoints": [{
                                "timeUnixNano": str(now),
                                "asDouble": float(chosen.value),
                                "attributes": [
                                    _otel_attr_dict(k, v)
                                    for k, v in (chosen.attributes or {}).items()
                                ],
                            }]},
                        })
        return traces, {"resourceMetrics": [{"resource": resource, "scopeMetrics": [{
            "scope": {"name": "web_operation_agent"}, "metrics": otlp_metrics,
        }]}]}

    def _enqueue(self, kind: str, payload: dict) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._queue.put_nowait((kind, payload))
            except queue.Full:
                self._inc_counter("exports_dropped")
                self._inc_counter("exports_failed")

    def alert(self, kind: str) -> None:
        if not _LABEL.fullmatch(kind or "") or not self.alert_webhook:
            return
        self._enqueue("alert", {
            "schema_version": 1, "service": self.service_name,
            "kind": kind, "observed_at_ms": int(time.time() * 1000),
        })

    def maintenance_failed(self) -> None:
        with self._lock:
            self._counters["maintenance_failures"] += 1
        self.alert("retention_maintenance_failure")

    def reap_stale_runs(self, *, max_age_s: int = 900,
                        now_ns: int | None = None) -> int:
        """Close telemetry-only runs whose product terminal event never arrived."""
        if (isinstance(max_age_s, bool) or not isinstance(max_age_s, int)
                or not 60 <= max_age_s <= 86_400):
            raise ValueError("max_age_s must be from 60 to 86400")
        now = time.time_ns() if now_ns is None else now_ns
        if isinstance(now, bool) or not isinstance(now, int) or now < 0:
            raise ValueError("now_ns must be a non-negative integer")
        with self._lock:
            stale = [run_id for run_id, run in self._runs.items()
                     if now - run.started_ns >= max_age_s * 1_000_000_000]
        for run_id in stale:
            self.record({
                "run_id": run_id,
                "event": "product_turn_finished",
                "status": "failed",
                "terminal_reason": "telemetry_terminal_missing",
                "t": now / 1_000_000_000,
            })
        with self._lock:
            self._inc_counter("stale_runs_reaped", len(stale))
        return len(stale)

    def _send_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                kind, payload = item
                url = (self.alert_webhook if kind == "alert" else
                       f"{self.otlp_endpoint}/v1/{kind}")
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                response = self._http_client.post(
                    url,
                    content=body,
                    headers={"Content-Type": "application/json"},
                    timeout=self.timeout_s,
                )
                if not 200 <= response.status_code < 300:
                    raise httpx.HTTPStatusError(
                        "telemetry endpoint refused the signal",
                        request=response.request,
                        response=response,
                    )
            except Exception:
                with self._lock:
                    key = "alerts_failed" if kind == "alert" else "exports_failed"
                    self._inc_counter(key)
            finally:
                self._queue.task_done()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "schema_version": 1,
                "otlp_configured": bool(self.otlp_endpoint),
                "alerts_configured": bool(self.alert_webhook),
                "active_runs": len(self._runs),
                "provider_failure_streak": self._provider_failure_streak,
                "provider_deadline_streak": self._provider_deadline_streak,
                **self._counters,
            }

    def render_prometheus(self, *, extra_gauges: Mapping[str, float | int] | None = None) -> str:
        """Render content-free Prometheus text exposition format via ``prometheus_client``."""
        with self._lock:
            self._prom_active_runs.labels(service=self._prom_service).set(len(self._runs))
            self._prom_failure_streak.labels(service=self._prom_service).set(self._provider_failure_streak)
            self._prom_deadline_streak.labels(service=self._prom_service).set(self._provider_deadline_streak)
            if extra_gauges:
                for k, v in sorted(extra_gauges.items()):
                    if (re.fullmatch(r"woa_[a-z0-9_]{1,64}", str(k))
                            and isinstance(v, (int, float))
                            and not isinstance(v, bool)):
                        name = str(k)
                        gauge = self._prom_extra_gauges.get(name)
                        if gauge is None:
                            gauge = Gauge(
                                name, "Runtime gauge.", ["service"], registry=self._prom_registry
                            )
                            self._prom_extra_gauges[name] = gauge
                        gauge.labels(service=self._prom_service).set(v)
            return generate_latest(self._prom_registry).decode("utf-8")

    def flush(self, timeout_s: float = 5) -> bool:
        deadline = time.monotonic() + timeout_s
        while self._queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(.01)
        return self._queue.unfinished_tasks == 0

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self.flush()
        while True:
            try:
                self._queue.put_nowait(None)
                break
            except queue.Full:
                try:
                    self._queue.get_nowait()
                    self._queue.task_done()
                except queue.Empty:
                    pass
        self._worker.join(timeout=2.0)
        self._http_client.close()
        self.tracer_provider.shutdown()
        self.meter_provider.shutdown()


class ObservedChat:
    """ChatPort decorator that emits only timing, outcome, and accounted cost."""

    def __init__(self, delegate, telemetry: RuntimeObservability):
        self._delegate = require_chat_port(delegate, role="observed chat delegate")
        if not isinstance(telemetry, RuntimeObservability):
            raise TypeError("telemetry must be RuntimeObservability")
        self._telemetry = telemetry
        self.model = delegate.model
        self.meter = getattr(delegate, "meter", None)
        self.options = getattr(delegate, "options", None)
        self.egress_policy = getattr(delegate, "egress_policy", None)
        from .chat import chat_supports_streaming
        self.supports_streaming = chat_supports_streaming(delegate)

    def _finish(self, run_id: str, started: float, outcome: str) -> None:
        try:
            known = None
            if self.meter is not None:
                report = self.meter.run_report(run_id)
                value = report.get("known_cost_cny")
                known = float(value) if isinstance(value, (int, float)) else None
            self._telemetry.model_call(
                run_id, time.monotonic() - started, outcome, known_cost_cny=known)
        except Exception:
            pass

    def complete(self, messages, tools, run_id, max_tokens=None, options=None,
                 timeout_s=None):
        started = time.monotonic()
        try:
            result = self._delegate.complete(
                messages, tools, run_id, max_tokens=max_tokens, options=options,
                timeout_s=timeout_s)
        except BaseException as exc:
            self._finish(run_id, started, getattr(exc, "code", type(exc).__name__))
            raise
        self._finish(run_id, started, "success")
        return result

    def complete_cancellable(self, messages, tools, run_id, *, cancelled,
                             max_tokens=None, options=None, timeout_s=None):
        started = time.monotonic()
        try:
            result = self._delegate.complete_cancellable(
                messages, tools, run_id, cancelled=cancelled, max_tokens=max_tokens,
                options=options, timeout_s=timeout_s)
        except BaseException as exc:
            self._finish(run_id, started, getattr(exc, "code", type(exc).__name__))
            raise
        self._finish(run_id, started, "success")
        return result

    def complete_stream_cancellable(self, messages, tools, run_id, *, cancelled,
                                    on_delta=None, max_tokens=None, options=None,
                                    timeout_s=None):
        from .chat import complete_chat_cancellable
        started = time.monotonic()
        try:
            result = complete_chat_cancellable(
                self._delegate, messages, tools, run_id, cancelled=cancelled,
                on_delta=on_delta, max_tokens=max_tokens, options=options,
                timeout_s=timeout_s)
        except BaseException as exc:
            self._finish(run_id, started, getattr(exc, "code", type(exc).__name__))
            raise
        self._finish(run_id, started, "success")
        return result
