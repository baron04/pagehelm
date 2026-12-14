"""P57-T10c tests: streaming SSE completion aggregation, accounting, cancellation, and decorators."""
from __future__ import annotations

import http.server
import json
import socketserver
import tempfile
import threading
import time
import unittest
from pathlib import Path

from web_operation_agent.composition.production import ProductionGuardedChat
from web_operation_agent.execution.receipt import MeasuredChat, TurnReceipt
from web_operation_agent.execution.turn_trace import TurnTrace, _TracedChat
from web_operation_agent.modeling.chat import (
    ChatStreamDelta,
    FallbackChat,
    KeyedLimitedChat,
    KeyedProviderAdmission,
    chat_supports_streaming,
    complete_chat_cancellable,
)
from web_operation_agent.modeling.client import (
    ChatModel,
    MAX_PROVIDER_RESPONSE_BYTES,
)
from web_operation_agent.modeling.egress import DEFAULT_PROVIDER_EGRESS_POLICY, AuditedChat
from web_operation_agent.modeling.observability import ObservedChat, RuntimeObservability
from web_operation_agent.modeling.provider import ProviderError
from web_operation_agent.modeling.spend import SpendMeter


class _LedgerStub:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def append(self, event: str, **fields) -> None:
        self.events.append((event, fields))


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_sse_server(handler_cls):
    server = _ThreadedHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_address[1]}/v1"


class StreamingClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_model(self, base_url: str, *, ledger: Path | None = None):
        meter = SpendMeter(ledger=ledger or (self.tmp / "spend.jsonl"))
        return ChatModel(
            meter,
            env={
                "AGENT_OPENAI_BASE_URL": base_url,
                "AGENT_OPENAI_API_KEY": "test-key",
                "AGENT_OPENAI_MODEL": "deepseek-flash",
                "AGENT_MODEL_SELF_HOSTED": "true",
            },
            timeout=10,
        ), meter

    def test_stream_aggregation_matches_whole_response_and_forwards_through_production_chain(self):
        received_bodies: list[dict] = []
        full_args = json.dumps({"status": "done", "answer": "华东区共 12 笔订单，合计 58400 元。"}, ensure_ascii=False)
        usage = {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length))
                received_bodies.append(body)
                if not body.get("stream"):
                    resp = {
                        "id": "cmpl-1",
                        "object": "chat.completion",
                        "model": "deepseek-flash",
                        "choices": [{
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "reasoning_content": "先汇总再答复。",
                                "tool_calls": [{
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "finish", "arguments": full_args},
                                }],
                            },
                            "finish_reason": "tool_calls",
                        }],
                        "usage": usage,
                    }
                    raw = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.end_headers()
                frames = [
                    {"id": "cmpl-1", "model": "deepseek-flash", "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "先汇总"}}]},
                    {"id": "cmpl-1", "model": "deepseek-flash", "choices": [{"index": 0, "delta": {"reasoning_content": "再答复。"}}]},
                    {"id": "cmpl-1", "model": "deepseek-flash", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "finish", "arguments": ""}}]}}]},
                ]
                # Split UTF-8 arguments into tiny 5-byte chunks (splitting multi-byte CJK chars too).
                raw_args_chunks = [full_args[i:i + 3] for i in range(0, len(full_args), 3)]
                for piece in raw_args_chunks:
                    frames.append({
                        "id": "cmpl-1",
                        "model": "deepseek-flash",
                        "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": piece}}]}}],
                    })
                frames.append({"id": "cmpl-1", "model": "deepseek-flash", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
                frames.append({"id": "cmpl-1", "model": "deepseek-flash", "choices": [], "usage": usage})
                payload_bytes = ("".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames) + "data: [DONE]\n\n").encode("utf-8")
                # Deliver in arbitrary 17-byte TCP chunks to exercise incremental UTF-8 + line buffering.
                for idx in range(0, len(payload_bytes), 17):
                    self.wfile.write(payload_bytes[idx:idx + 17])
                    self.wfile.flush()

        server, _t, base_url = _start_sse_server(Handler)
        try:
            whole_model, whole_meter = self._make_model(base_url, ledger=self.tmp / "whole.jsonl")
            stream_model, stream_meter = self._make_model(base_url, ledger=self.tmp / "stream.jsonl")
            try:
                tools = [{"type": "function", "function": {"name": "finish", "parameters": {"type": "object"}}}]
                messages = [{"role": "user", "content": "汇总订单"}]
                whole_msg = whole_model.complete_cancellable(
                    messages, tools, "run-whole", cancelled=lambda: False, options={"tool_choice": "required"}
                )

                # Wrap stream_model in the full production decorator stack!
                obs = RuntimeObservability()
                try:
                    ledger_stub = _LedgerStub()
                    receipt = TurnReceipt()
                    trace = TurnTrace(self.tmp, DEFAULT_PROVIDER_EGRESS_POLICY.handoffs)
                    fallback_stub, _ = self._make_model(base_url, ledger=self.tmp / "fb.jsonl")
                    try:
                        chain = KeyedLimitedChat(stream_model, KeyedProviderAdmission(2), "tenant-1")
                        chain = FallbackChat(chain, fallback_stub)
                        chain = ProductionGuardedChat(chain, egress_policy=DEFAULT_PROVIDER_EGRESS_POLICY)
                        chain = AuditedChat(chain, ledger_stub)
                        chain = ObservedChat(chain, obs)
                        chain = MeasuredChat(chain, receipt, remaining_s=lambda: 10.0)
                        chain = _TracedChat(chain, trace)

                        self.assertTrue(chat_supports_streaming(chain))
                        deltas: list[ChatStreamDelta] = []
                        stream_msg = complete_chat_cancellable(
                            chain,
                            messages,
                            tools,
                            "run-stream",
                            cancelled=lambda: False,
                            options={"tool_choice": "required"},
                            on_delta=deltas.append,
                        )
                    finally:
                        fallback_stub.close_connections()
                finally:
                    obs.close()

                self.assertEqual(stream_msg, whole_msg)
                self.assertTrue(any(d.tool_name == "finish" for d in deltas))
                self.assertEqual("".join(d.arguments_delta for d in deltas), full_args)
                self.assertFalse(received_bodies[0].get("stream"))
                self.assertTrue(received_bodies[1].get("stream"))
                self.assertEqual(received_bodies[1].get("stream_options"), {"include_usage": True})
                self.assertEqual(
                    (stream_meter.run_report("run-stream")["known_input_tokens"],
                     stream_meter.run_report("run-stream")["known_output_tokens"]),
                    (whole_meter.run_report("run-whole")["known_input_tokens"],
                     whole_meter.run_report("run-whole")["known_output_tokens"]),
                )
                with self.assertRaises(ProviderError):
                    whole_model.request_completion({"model": "deepseek-flash", "messages": [], "stream": True}, "run-bad")
            finally:
                whole_model.close_connections()
                stream_model.close_connections()
        finally:
            server.shutdown()
            server.server_close()

    def test_mid_stream_missing_usage_cancellation_and_size_limit_record_unmetered(self):
        mode = {"kind": "no_usage"}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_POST(self):
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if mode["kind"] == "no_usage":
                    self.wfile.write(b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n')
                    self.wfile.flush()
                    return
                if mode["kind"] == "cancel":
                    self.wfile.write(b'data: {"id":"2","choices":[{"index":0,"delta":{"content":"start"}}]}\n\n')
                    self.wfile.flush()
                    time.sleep(2.0)
                    return
                if mode["kind"] == "oversize":
                    big = "x" * 65536
                    frame = f'data: {{"id":"3","choices":[{{"index":0,"delta":{{"content":"{big}"}}}}]}}\n\n'.encode("utf-8")
                    repeats = (MAX_PROVIDER_RESPONSE_BYTES // len(frame)) + 3
                    for _ in range(repeats):
                        try:
                            self.wfile.write(frame)
                            self.wfile.flush()
                        except BrokenPipeError:
                            return

        server, _t, base_url = _start_sse_server(Handler)
        try:
            model, meter = self._make_model(base_url)
            try:
                # 1. Stream ends without usage chunk -> provider_usage + unmetered record.
                with self.assertRaises(ProviderError) as ctx1:
                    model.complete_stream_cancellable(
                        [{"role": "user", "content": "hi"}], None, "run-nousage",
                        cancelled=lambda: False, on_delta=lambda _d: None,
                    )
                self.assertEqual(ctx1.exception.code, "provider_usage")
                self.assertEqual(meter.run_report("run-nousage")["usage_unavailable_calls"], 1)

                # 2. Mid-stream cancel -> provider_cancelled, dispatched=True, unmetered record.
                mode["kind"] = "cancel"
                cancel_flag = threading.Event()
                with self.assertRaises(ProviderError) as ctx2:
                    model.complete_stream_cancellable(
                        [{"role": "user", "content": "hi"}], None, "run-cancel",
                        cancelled=cancel_flag.is_set,
                        on_delta=lambda _d: cancel_flag.set(),
                    )
                self.assertEqual(ctx2.exception.code, "provider_cancelled")
                self.assertTrue(ctx2.exception.dispatched)
                self.assertEqual(meter.run_report("run-cancel")["usage_unavailable_calls"], 1)

                # 3. Oversize SSE stream (> 4 MiB) -> provider_response + unmetered record.
                mode["kind"] = "oversize"
                with self.assertRaises(ProviderError) as ctx3:
                    model.complete_stream_cancellable(
                        [{"role": "user", "content": "hi"}], None, "run-big",
                        cancelled=lambda: False, on_delta=lambda _d: None,
                    )
                self.assertEqual(ctx3.exception.code, "provider_response")
                self.assertEqual(meter.run_report("run-big")["usage_unavailable_calls"], 1)
            finally:
                model.close_connections()
        finally:
            server.shutdown()
            server.server_close()

    def test_repeated_tool_id_name_deduplicated_truncated_stream_rejected_and_no_failover_after_delta(self):
        from web_operation_agent.modeling.client import _SseCompletionAccumulator

        # P1 #5a: repeated tool_calls[].id and function.name across chunks do not concatenate.
        acc = _SseCompletionAccumulator()
        chunks = [
            {"id": "c1", "model": "deepseek-flash", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "finish", "arguments": '{"status":'}}]}}]},
            {"id": "c1", "model": "deepseek-flash", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "finish", "arguments": '"done","answer":"ok"}'}}]}}]},
            {"id": "c1", "model": "deepseek-flash", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 5, "completion_tokens": 5}},
        ]
        for obj in chunks:
            acc.feed_bytes(f"data: {json.dumps(obj)}\n\n".encode("utf-8"))
        acc.feed_bytes(b"data: [DONE]\n\n")
        comp = acc.finish()
        tc = comp["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual(tc["id"], "call_1")
        self.assertEqual(tc["function"]["name"], "finish")

        # P1 #5b: truncated stream with neither [DONE] nor finish_reason fails closed.
        acc_trunc = _SseCompletionAccumulator()
        acc_trunc.feed_bytes(b'data: {"id":"c2","choices":[{"index":0,"delta":{"content":"half"}}],"usage":{"prompt_tokens":5,"completion_tokens":2}}\n\n')
        with self.assertRaises(ProviderError) as ctx_trunc:
            acc_trunc.finish()
        self.assertEqual(ctx_trunc.exception.code, "provider_response")

        # P1 #3: FallbackChat never fails over after partial deltas were already emitted.
        secondary_called = {"count": 0}

        class _PartialFailChat:
            model = "primary-m"
            supports_streaming = True

            def complete(self, *_a, **_kw):
                return {}

            def complete_cancellable(self, *_a, cancelled, **_kw):
                return {}

            def complete_stream_cancellable(self, *_a, cancelled, on_delta=None, **_kw):
                if on_delta is not None:
                    on_delta(ChatStreamDelta(tool_call_index=0, tool_name="finish", arguments_delta='{"answer":"hi'))
                raise ProviderError("mid-stream 503", code="provider_unavailable", retryable=True, dispatched=True)

        class _SecondaryChat:
            model = "secondary-m"
            supports_streaming = True

            def complete(self, *_a, **_kw):
                secondary_called["count"] += 1
                return {}

            def complete_cancellable(self, *_a, cancelled, **_kw):
                secondary_called["count"] += 1
                return {}

            def complete_stream_cancellable(self, *_a, cancelled, on_delta=None, **_kw):
                secondary_called["count"] += 1
                return {}

        fb = FallbackChat(_PartialFailChat(), _SecondaryChat())
        with self.assertRaises(ProviderError):
            fb.complete_stream_cancellable([], None, "r-fb", cancelled=lambda: False, on_delta=lambda _d: None)
        self.assertEqual(secondary_called["count"], 0)

    def test_malformed_json_on_hanging_sse_cancels_background_stream_promptly(self):
        release_server = threading.Event()

        class HangingBadJsonHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_POST(self):
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b"data: {malformed-json\n\n")
                self.wfile.flush()
                # Hold the socket open; the client must abort promptly without waiting.
                release_server.wait(timeout=5.0)

        server, _t, base_url = _start_sse_server(HangingBadJsonHandler)
        try:
            model, meter = self._make_model(base_url)
            try:
                t0 = time.monotonic()
                with self.assertRaises(ProviderError) as ctx:
                    model.complete_stream_cancellable(
                        [{"role": "user", "content": "hi"}],
                        None,
                        "run-bad-json-hang",
                        cancelled=lambda: False,
                        on_delta=lambda _d: None,
                    )
                elapsed = time.monotonic() - t0
                self.assertEqual(ctx.exception.code, "provider_response")
                self.assertLess(elapsed, 1.5)
                self.assertEqual(meter.run_report("run-bad-json-hang")["usage_unavailable_calls"], 1)
            finally:
                release_server.set()
                model.close_connections()
        finally:
            server.shutdown()
            server.server_close()

    def test_non_streaming_decompresses_gzip_response(self):
        import gzip
        from http.server import BaseHTTPRequestHandler

        payload = {
            "id": "chatcmpl-gzip-1",
            "model": "deepseek-flash",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "压缩响应正常解码"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9},
        }
        compressed = gzip.compress(json.dumps(payload).encode("utf-8"))

        class _GzipHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(compressed)))
                self.end_headers()
                self.wfile.write(compressed)

            def log_message(self, *_args):
                pass

        server = _ThreadedHTTPServer(("127.0.0.1", 0), _GzipHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"
            model, meter = self._make_model(base_url)
            try:
                msg = model.complete([{"role": "user", "content": "hi"}], None, "run-gzip")
                self.assertEqual(msg["content"], "压缩响应正常解码")
                self.assertEqual(meter.run_report("run-gzip")["known_input_tokens"], 5)
                self.assertEqual(meter.run_report("run-gzip")["known_output_tokens"], 4)
            finally:
                model.close_connections()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
