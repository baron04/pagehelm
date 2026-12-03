"""Protocol-parity and async non-blocking SSE tests for the pure ASGI 3.0 gateway."""
from __future__ import annotations

import asyncio
import json
import unittest

from web_operation_agent.modeling.observability import RuntimeObservability, parse_traceparent
from web_operation_agent.state.ports import InProcessEventBus
from web_operation_agent.transport.asgi_gateway import create_asgi_app
from web_operation_agent.transport.registry import RemoteSessionRegistry


async def _call_asgi(
    app,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    query_string: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    if body and "content-length" not in {k.lower() for k in (headers or {})}:
        raw_headers.append((b"content-length", str(len(body)).encode("ascii")))
    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status = 0
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = int(message["status"])
            for k, v in message.get("headers") or ():
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body") or b"")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "query_string": query_string,
        "headers": raw_headers,
    }
    await app(scope, receive, send)
    return status, resp_headers, b"".join(chunks)


class ASGIGatewayTests(unittest.TestCase):
    def test_healthz_readyz_metrics_and_traceparent(self):
        registry = RemoteSessionRegistry()
        obs = RuntimeObservability()
        obs.record({"run_id": "run-asgi", "event": "product_turn_finished", "status": "finished", "t": 1.0})
        ready = {"ready": True, "accepting_sessions": True, "session_count": 0}
        app = create_asgi_app(
            registry,
            sse_wait_s=0.1,
            readiness_provider=lambda: ready,
            metrics_provider=obs.render_prometheus,
        )
        try:
            async def run():
                tp = "00-1234567890abcdef1234567890abcdef-fedcba0987654321-01"
                st, hdrs, body = await _call_asgi(app, "GET", "/healthz", headers={"traceparent": tp})
                self.assertEqual(st, 200)
                self.assertTrue(json.loads(body)["ok"])
                self.assertEqual(parse_traceparent(hdrs["traceparent"])[0], "1234567890abcdef1234567890abcdef")

                st2, _, body2 = await _call_asgi(app, "GET", "/readyz")
                self.assertEqual(st2, 200)
                self.assertTrue(json.loads(body2)["ready"])

                ready["ready"] = False
                st3, _, body3 = await _call_asgi(app, "GET", "/readyz")
                self.assertEqual(st3, 503)
                self.assertFalse(json.loads(body3)["ready"])

                st4, hdrs4, body4 = await _call_asgi(app, "GET", "/metrics")
                self.assertEqual(st4, 200)
                self.assertIn("text/plain", hdrs4["content-type"])
                self.assertIn('woa_turns_total{service="web-operation-agent",status="finished"} 1', body4.decode())

            asyncio.run(run())
        finally:
            obs.close()

    def test_full_session_hello_message_and_async_sse_wakeup(self):
        registry = RemoteSessionRegistry()
        grant, channel = registry.create(allowed_origins=["https://app.example"], session_id="sess-asgi-1")
        wake = asyncio.Event()

        async def waiter(_sid: str, _cursor: str, timeout_s: float) -> bool:
            try:
                await asyncio.wait_for(wake.wait(), timeout=timeout_s)
                return True
            except TimeoutError:
                return False

        app = create_asgi_app(registry, sse_wait_s=2.0, async_event_waiter=waiter)

        async def run():
            # OPTIONS CORS preflight includes traceparent
            st_opt, hdr_opt, _ = await _call_asgi(
                app, "OPTIONS", f"/v1/sessions/{grant.session_id}/events",
                headers={"Origin": "https://app.example"},
            )
            self.assertEqual(st_opt, 204)
            self.assertIn("traceparent", hdr_opt["access-control-allow-headers"])

            # Hello handshake
            hello_payload = json.dumps({
                "schema_version": 1,
                "session_id": grant.session_id,
                "client_id": "tab-1",
                "runtime_instance_id": "rt-1",
                "runtime": "woa-embedded-runtime",
                "capabilities": ["observe"],
                "page_origin": "https://app.example",
            }).encode()
            st_h, _, body_h = await _call_asgi(
                app, "POST", f"/v1/sessions/{grant.session_id}/hello",
                headers={
                    "Authorization": f"Bearer {grant.client_token}",
                    "Origin": "https://app.example",
                    "Content-Type": "application/json",
                },
                body=hello_payload,
            )
            self.assertEqual(st_h, 200)
            lease_id = json.loads(body_h)["lease_id"]
            self.assertTrue(lease_id)

            # Drain initial hello event to get valid cursor
            st_init, _, body_init = await _call_asgi(
                app, "GET", f"/v1/sessions/{grant.session_id}/events",
                headers={
                    "Authorization": f"Bearer {grant.client_token}",
                    "Origin": "https://app.example",
                    "X-WOA-Lease": lease_id,
                },
            )
            self.assertEqual(st_init, 200)
            last_id = ""
            for line in body_init.decode("utf-8").splitlines():
                if line.startswith("id: "):
                    last_id = line[4:].strip()
            self.assertTrue(last_id)

            # Start SSE wait concurrently and wake it cleanly via async_event_waiter
            sse_task = asyncio.create_task(_call_asgi(
                app, "GET", f"/v1/sessions/{grant.session_id}/events",
                headers={
                    "Authorization": f"Bearer {grant.client_token}",
                    "Origin": "https://app.example",
                    "X-WOA-Lease": lease_id,
                    "Last-Event-ID": last_id,
                },
            ))
            await asyncio.sleep(0.02)
            channel.publish("progress", {"label": "async-ping"})
            wake.set()
            st_sse, hdr_sse, body_sse = await sse_task
            self.assertEqual(st_sse, 200)
            self.assertIn("text/event-stream", hdr_sse["content-type"])
            self.assertIn("async-ping", body_sse.decode("utf-8"))

            # Reject oversized > 1 MiB body with 413
            st_big, _, body_big = await _call_asgi(
                app, "POST", f"/v1/sessions/{grant.session_id}/messages",
                headers={
                    "Authorization": f"Bearer {grant.client_token}",
                    "Origin": "https://app.example",
                    "X-WOA-Lease": lease_id,
                    "Content-Type": "application/json",
                },
                body=b"x" * (1024 * 1024 + 10),
            )
            self.assertEqual(st_big, 413)
            self.assertEqual(json.loads(body_big)["code"], "payload_too_large")

        asyncio.run(run())

    def test_in_process_event_bus_eliminates_sse_lost_wakeup_race(self):
        registry = RemoteSessionRegistry()
        bus = InProcessEventBus()
        grant, channel = registry.create(allowed_origins=["https://app.example"], session_id="sess-race-1")
        app = create_asgi_app(registry, sse_wait_s=1.0, async_event_waiter=bus.wait_for_event)

        async def run():
            hello_payload = json.dumps({
                "schema_version": 1,
                "session_id": grant.session_id,
                "client_id": "tab-race",
                "runtime_instance_id": "rt-race",
                "runtime": "woa-embedded-runtime",
                "capabilities": ["observe"],
                "page_origin": "https://app.example",
            }).encode()
            st_h, _, body_h = await _call_asgi(
                app, "POST", f"/v1/sessions/{grant.session_id}/hello",
                headers={
                    "Authorization": f"Bearer {grant.client_token}",
                    "Origin": "https://app.example",
                    "Content-Type": "application/json",
                },
                body=hello_payload,
            )
            self.assertEqual(st_h, 200)
            lease_id = json.loads(body_h)["lease_id"]
            st_i, _, body_i = await _call_asgi(
                app, "GET", f"/v1/sessions/{grant.session_id}/events",
                headers={
                    "Authorization": f"Bearer {grant.client_token}",
                    "Origin": "https://app.example",
                    "X-WOA-Lease": lease_id,
                },
            )
            self.assertEqual(st_i, 200)
            cursor = [l[4:].strip() for l in body_i.decode().splitlines() if l.startswith("id: ")][-1]

            # Publish and notify BEFORE GET /events enters waiter: must return immediately, never stall
            ev = channel.publish("progress", {"label": "race-free"})
            bus.notify(grant.session_id, ev.event_id)
            st_r, _, body_r = await _call_asgi(
                app, "GET", f"/v1/sessions/{grant.session_id}/events",
                headers={
                    "Authorization": f"Bearer {grant.client_token}",
                    "Origin": "https://app.example",
                    "X-WOA-Lease": lease_id,
                    "Last-Event-ID": cursor,
                },
            )
            self.assertEqual(st_r, 200)
            self.assertIn("race-free", body_r.decode("utf-8"))

        asyncio.run(run())

    def test_channel_auto_notifies_event_bus_and_nonblocking_timeline_wait(self):
        bus = InProcessEventBus()
        registry = RemoteSessionRegistry(event_bus=bus)
        grant, channel = registry.create(allowed_origins=["https://app.example"], session_id="sess-auto-1")
        # create_asgi_app auto-binds registry.event_bus.wait_for_event
        app = create_asgi_app(registry, sse_wait_s=2.0)

        async def run():
            hello_payload = json.dumps({
                "schema_version": 1,
                "session_id": grant.session_id,
                "client_id": "tab-auto",
                "runtime_instance_id": "rt-auto",
                "runtime": "woa-embedded-runtime",
                "capabilities": ["observe"],
                "page_origin": "https://app.example",
            }).encode()
            st_h, _, body_h = await _call_asgi(
                app, "POST", f"/v1/sessions/{grant.session_id}/hello",
                headers={
                    "Authorization": f"Bearer {grant.client_token}",
                    "Origin": "https://app.example",
                    "Content-Type": "application/json",
                },
                body=hello_payload,
            )
            self.assertEqual(st_h, 200)
            lease_id = json.loads(body_h)["lease_id"]
            st_t0, _, body_t0 = await _call_asgi(
                app, "GET", f"/v1/sessions/{grant.session_id}/timeline",
                headers={
                    "Authorization": f"Bearer {grant.client_token}",
                    "Origin": "https://app.example",
                    "X-WOA-Lease": lease_id,
                },
            )
            self.assertEqual(st_t0, 200)
            cursor = json.loads(body_t0)["cursor"]

            # Wait on /timeline?after=...&wait=1 and publish WITHOUT manual bus.notify()
            tl_task = asyncio.create_task(_call_asgi(
                app, "GET", f"/v1/sessions/{grant.session_id}/timeline",
                headers={
                    "Authorization": f"Bearer {grant.client_token}",
                    "Origin": "https://app.example",
                    "X-WOA-Lease": lease_id,
                },
                query_string=f"after={cursor}&wait=1".encode("ascii"),
            ))
            await asyncio.sleep(0.02)
            channel.publish("progress", {"state": "step", "message": "auto-woke"})
            st_tl, _, body_tl = await tl_task
            self.assertEqual(st_tl, 200)
            self.assertIn("auto-woke", body_tl.decode("utf-8"))

            # Retiring the session clears tracked cursor in event_bus
            self.assertTrue(registry.retire(grant.session_id, "done"))
            woke_after_retire = await bus.wait_for_event(grant.session_id, "", 0.02)
            self.assertFalse(woke_after_retire)

        asyncio.run(run())

    def test_failing_event_bus_notify_never_breaks_channel_publish(self):
        class _BrokenBus:
            def notify(self, _sid: str, _eid: str = "") -> None:
                raise RuntimeError("transient bus outage")

        registry = RemoteSessionRegistry(event_bus=_BrokenBus())
        _grant, channel = registry.create(allowed_origins=["https://app.example"], session_id="sess-broken-bus")
        ev = channel.publish("progress", {"label": "still-succeeds"})
        self.assertEqual(ev.payload["label"], "still-succeeds")

    def test_live_product_server_create_asgi_app(self):
        from web_operation_agent.composition.live import LiveProductServer

        server = LiveProductServer(sse_wait_s=0.5)
        try:
            app = server.create_asgi_app()

            async def run():
                st_h, _, body_h = await _call_asgi(app, "GET", "/healthz")
                self.assertEqual(st_h, 200)
                self.assertTrue(json.loads(body_h)["ok"])
                st_r, _, body_r = await _call_asgi(app, "GET", "/readyz")
                self.assertEqual(st_r, 200)
                self.assertTrue(json.loads(body_r)["ready"])
                st_m, _, body_m = await _call_asgi(app, "GET", "/metrics")
                self.assertEqual(st_m, 200)
                self.assertIn("woa_gateway_ready 1", body_m.decode("utf-8"))

            asyncio.run(run())
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
