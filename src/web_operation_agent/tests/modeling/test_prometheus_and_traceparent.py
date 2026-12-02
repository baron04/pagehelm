"""Tests for Prometheus /metrics exposition, OTLP drop tracking, and W3C traceparent propagation."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from web_operation_agent.modeling import client as M
from web_operation_agent.modeling.observability import (
    RuntimeObservability,
    bind_traceparent,
    current_traceparent,
    parse_traceparent,
)
from web_operation_agent.modeling.spend import SpendMeter
from web_operation_agent.transport.gateway import EmbeddedGateway


class TraceparentAndPrometheusTests(unittest.TestCase):
    def test_parse_and_bind_traceparent(self):
        valid = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        parsed = parse_traceparent(valid)
        self.assertEqual(parsed, ("4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7", "01"))
        self.assertIsNone(parse_traceparent("00-" + "0" * 32 + "-00f067aa0ba902b7-01"))
        self.assertIsNone(parse_traceparent("invalid-header"))

        self.assertEqual(current_traceparent(), "")
        with bind_traceparent(valid) as active:
            t_id, s_id, flags = parse_traceparent(active)
            self.assertEqual(t_id, "4bf92f3577b34da6a3ce929d0e0e4736")
            self.assertNotEqual(s_id, "00f067aa0ba902b7")
            self.assertEqual(flags, "01")
            self.assertEqual(current_traceparent(), active)
        self.assertEqual(current_traceparent(), "")

    def test_observability_links_traceparent_and_renders_prometheus(self):
        received: list[dict] = []

        class Collector(BaseHTTPRequestHandler):
            def do_POST(self):
                size = int(self.headers.get("Content-Length", "0"))
                received.append(json.loads(self.rfile.read(size)))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        obs = RuntimeObservability(otlp_endpoint=f"http://127.0.0.1:{server.server_port}")
        try:
            inbound = "00-11111111111111111111111111111111-2222222222222222-01"
            obs.bind_run_trace("run-42", inbound)
            obs.record({"run_id": "run-42", "event": "provider_retry", "t": 100.0})
            obs.record({"run_id": "run-42", "event": "product_turn_finished", "status": "finished", "t": 103.5})
            obs.flush(3.0)

            prom = obs.render_prometheus(extra_gauges={"woa_active_sessions": 7})
            self.assertIn('woa_turns_total{service="web-operation-agent",status="finished"} 1', prom)
            self.assertIn('woa_provider_retries_total{service="web-operation-agent"} 1', prom)
            self.assertIn('woa_turn_duration_seconds_count{service="web-operation-agent"} 1', prom)
            self.assertIn('woa_active_sessions{service="web-operation-agent"} 7', prom)

            # Verify OTLP spans preserved upstream W3C traceId and parentSpanId
            trace_payloads = [p for p in received if "resourceSpans" in p]
            self.assertTrue(trace_payloads)
            span = trace_payloads[0]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
            self.assertEqual(span["traceId"], "11111111111111111111111111111111")
            self.assertEqual(span["parentSpanId"], "2222222222222222")
        finally:
            obs.close()
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_gateway_metrics_endpoint_and_traceparent_echo(self):
        obs = RuntimeObservability()
        obs.record({"run_id": "run-gw", "event": "product_turn_finished", "status": "needs_input", "t": 10.0})
        gateway = EmbeddedGateway(metrics_provider=obs.render_prometheus)
        gateway.start()
        try:
            inbound = "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01"
            req = urllib.request.Request(
                f"{gateway.base_url}/metrics", headers={"traceparent": inbound}
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/plain", resp.headers.get("Content-Type", ""))
                echoed = resp.headers.get("traceparent", "")
                self.assertIsNotNone(parse_traceparent(echoed))
                self.assertEqual(parse_traceparent(echoed)[0], "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
                body = resp.read().decode("utf-8")
                self.assertIn('woa_turns_total{service="web-operation-agent",status="needs_input"} 1', body)
        finally:
            gateway.close()
            obs.close()

    def test_chat_model_forwards_active_traceparent_header(self):
        seen_headers: list[str] = []

        class ProviderStub(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                seen_headers.append(self.headers.get("traceparent", ""))
                reply = json.dumps({
                    "id": "cmpl-1",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), ProviderStub)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                meter = SpendMeter(ledger=Path(tmp) / "spend.jsonl")
                cm = M.ChatModel(meter, env={
                    "AGENT_PROVIDER": "openai-compatible",
                    "AGENT_OPENAI_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                    "AGENT_OPENAI_MODEL": "local-test",
                    "AGENT_MODEL_SELF_HOSTED": "true",
                })
                inbound = "00-cccccccccccccccccccccccccccccccc-dddddddddddddddd-01"
                with bind_traceparent(inbound):
                    cm.complete_cancellable(
                        [{"role": "user", "content": "ping"}], None, "r-tp", cancelled=lambda: False
                    )
                cm.close_connections()
            self.assertEqual(len(seen_headers), 1)
            self.assertEqual(parse_traceparent(seen_headers[0])[0], "cccccccccccccccccccccccccccccccc")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)


if __name__ == "__main__":
    unittest.main()
