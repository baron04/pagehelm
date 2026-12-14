"""P57-T10e tests: read-only /draft SSE endpoint, offset appends, same-connection bounce reset, refresh, cancel, lease isolation, and zero SQLite writes."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx

from web_operation_agent.state.identity import PRINCIPAL_CONTEXT_VERSION, PrincipalContext
from web_operation_agent.state.store import SQLiteSessionStore
from web_operation_agent.tests.transport.support import ORIGIN, hello
from web_operation_agent.transport.gateway import EmbeddedGateway
from web_operation_agent.transport.registry import RemoteSessionRegistry


def _parse_sse_frames(raw_text: str) -> list[tuple[str, str, dict | None]]:
    """Return list of (event_name, event_id, json_data) tuples."""
    frames: list[tuple[str, str, dict | None]] = []
    for block in raw_text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        event_name = ""
        event_id = ""
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("id:"):
                event_id = line[3:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        data = json.loads("\n".join(data_lines)) if data_lines else None
        frames.append((event_name, event_id, data))
    return frames


class DraftEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "sessions.sqlite3"
        self.store = SQLiteSessionStore(self.db_path)
        self.registry = RemoteSessionRegistry(durable_store=self.store)
        self.gateway = EmbeddedGateway(self.registry, sse_wait_s=5.0)
        self.gateway.start()
        self.addCleanup(self.gateway.close)
        now = int(time.time() * 1000)
        self.principal = PrincipalContext(
            schema_version=PRINCIPAL_CONTEXT_VERSION,
            application_id="test-app",
            tenant_id="t1",
            workspace_id="w1",
            actor_id="u1",
            delegation_id="dlg-1",
            issued_at=now,
            expires_at=now + 3_600_000,
            scopes=("read",),
        )
        self.grant, self.channel = self.registry.create(
            allowed_origins=(ORIGIN,),
            principal=self.principal,
        )
        self.sid = self.grant.session_id
        self.addCleanup(self.channel.close)
        self.base = self.gateway.base_url

    def tearDown(self) -> None:
        pass

    def _headers(self, lease_id: str = "") -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self.grant.client_token}",
            "Origin": ORIGIN,
        }
        if lease_id:
            h["X-WOA-Lease"] = lease_id
        return h

    def _hello(self, client_id: str = "tab-1", runtime_id: str = "rt-1") -> str:
        with httpx.Client(trust_env=False) as client:
            resp = client.post(
                f"{self.base}/v1/sessions/{self.sid}/hello",
                headers=self._headers(),
                json=hello(
                    self.sid,
                    client_id=client_id,
                    runtime_instance_id=runtime_id,
                    application_id=self.principal.application_id,
                    principal_digest=self.principal.binding_digest,
                ).to_json(),
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            return resp.json()["lease_id"]

    def _sqlite_event_count(self) -> int:
        conn = sqlite3.connect(str(self.db_path))
        try:
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            return sum(int(conn.execute(f"SELECT COUNT(*) FROM \"{t}\"").fetchone()[0]) for t in tables)
        finally:
            conn.close()

    def test_pre_hang_append_same_connection_bounce_reset_and_zero_sqlite_writes(self):
        lease_id = self._hello()
        turn_id = "turn-stream-1"
        events_before = self._sqlite_event_count()
        captured: list[str] = []

        def _read_stream():
            with httpx.Client(trust_env=False) as client:
                with client.stream(
                    "GET",
                    f"{self.base}/v1/sessions/{self.sid}/draft?turn_id={turn_id}",
                    headers=self._headers(lease_id),
                    timeout=10.0,
                ) as resp:
                    self.assertEqual(resp.status_code, 200)
                    for chunk in resp.iter_text():
                        captured.append(chunk)

        reader = threading.Thread(target=_read_stream, daemon=True)
        reader.start()
        # Give /draft time to pre-hang before any draft bytes exist.
        time.sleep(0.08)

        # Push 25 incremental deltas on revision 1, bounce (clear -> revision 2), push revision 2, then complete.
        for idx in range(25):
            self.channel.update_answer_draft(turn_id, revision=1, delta=f"段{idx}，")
            time.sleep(0.004)
        # Zero SQLite writes while streaming 25 chunks!
        self.assertEqual(self._sqlite_event_count(), events_before)

        self.channel.clear_answer_draft(turn_id, revision=2)
        time.sleep(0.04)
        self.channel.update_answer_draft(turn_id, revision=2, delta="核对后的新答复第一句，")
        time.sleep(0.04)
        self.channel.update_answer_draft(turn_id, revision=2, delta="以及第二句。")
        time.sleep(0.04)
        self.assertEqual(self._sqlite_event_count(), events_before)

        self.channel.complete_message(turn_id)
        reader.join(timeout=5.0)
        self.assertFalse(reader.is_alive())

        frames = _parse_sse_frames("".join(captured))
        # No frame on /draft may carry an SSE `id:` line!
        for _name, ev_id, _data in frames:
            self.assertEqual(ev_id, "")

        draft_frames = [data for name, _id, data in frames if name == "draft" and data is not None]
        end_frames = [data for name, _id, data in frames if name == "draft_end" and data is not None]
        self.assertEqual(len(end_frames), 1)
        self.assertTrue(any(f["revision"] == 1 and f["mode"] == "replace" for f in draft_frames))
        self.assertTrue(any(f["revision"] == 2 and f["mode"] == "clear" for f in draft_frames))
        # Reconstruct revision 2 text using protocol semantics.
        rev2_text = ""
        for f in draft_frames:
            if f["revision"] != 2:
                continue
            if f["mode"] == "clear":
                rev2_text = ""
            elif f["mode"] == "replace":
                rev2_text = f["text"]
            elif f["mode"] == "append":
                self.assertEqual(f["offset"], len(rev2_text))
                rev2_text += f["text"]
        self.assertEqual(rev2_text, "核对后的新答复第一句，以及第二句。")

    def test_refresh_receives_full_snapshot_first_then_appends(self):
        lease_id = self._hello()
        turn_id = "turn-refresh-1"
        self.channel.update_answer_draft(turn_id, revision=1, delta="刷新前已生成的文字。")

        captured: list[str] = []

        def _read():
            with httpx.Client(trust_env=False) as client:
                with client.stream(
                    "GET",
                    f"{self.base}/v1/sessions/{self.sid}/draft?turn_id={turn_id}",
                    headers=self._headers(lease_id),
                    timeout=10.0,
                ) as resp:
                    self.assertEqual(resp.status_code, 200)
                    for chunk in resp.iter_text():
                        captured.append(chunk)

        t = threading.Thread(target=_read, daemon=True)
        t.start()
        time.sleep(0.08)
        self.channel.update_answer_draft(turn_id, revision=1, delta="刷新后继续追加。")
        time.sleep(0.05)
        self.channel.complete_message(turn_id)
        t.join(timeout=5.0)

        frames = [data for name, _id, data in _parse_sse_frames("".join(captured)) if name == "draft"]
        self.assertGreaterEqual(len(frames), 2)
        self.assertEqual(frames[0]["mode"], "replace")
        self.assertEqual(frames[0]["offset"], 0)
        self.assertEqual(frames[0]["text"], "刷新前已生成的文字。")
        self.assertEqual(frames[1]["mode"], "append")
        self.assertEqual(frames[1]["offset"], len("刷新前已生成的文字。"))
        self.assertEqual(frames[1]["text"], "刷新后继续追加。")

    def test_cancel_and_lease_replacement_close_draft_stream_and_post_is_rejected(self):
        lease1 = self._hello(client_id="tab-1", runtime_id="rt-1")
        # POST /draft must be rejected (read-only endpoint).
        with httpx.Client(trust_env=False) as client:
            r_post = client.post(
                f"{self.base}/v1/sessions/{self.sid}/draft",
                headers=self._headers(lease1),
                json={},
            )
            self.assertEqual(r_post.status_code, 404)

        # Replacing tab-1 with a new runtime_instance_id retires lease1 and closes its /draft stream.
        closed_flag = threading.Event()

        def _watch_old_lease():
            with httpx.Client(trust_env=False) as client:
                with client.stream(
                    "GET",
                    f"{self.base}/v1/sessions/{self.sid}/draft?turn_id=turn-lease",
                    headers=self._headers(lease1),
                    timeout=10.0,
                ) as resp:
                    self.assertEqual(resp.status_code, 200)
                    for _chunk in resp.iter_text():
                        pass
                    closed_flag.set()

        t = threading.Thread(target=_watch_old_lease, daemon=True)
        t.start()
        time.sleep(0.08)
        # Same client_id with new runtime_instance_id replaces lease1!
        lease2 = self._hello(client_id="tab-1", runtime_id="rt-2")
        self.assertNotEqual(lease1, lease2)
        t.join(timeout=5.0)
        self.assertTrue(closed_flag.is_set())

        # Subsequent request with retired lease1 gets 409 runtime_replaced.
        with httpx.Client(trust_env=False) as client:
            r_old = client.get(
                f"{self.base}/v1/sessions/{self.sid}/draft?turn_id=turn-lease",
                headers=self._headers(lease1),
            )
            self.assertEqual(r_old.status_code, 409)

    def test_complete_without_draft_wakes_prehung_stream_and_reconnect_after_bounce_emits_clear(self):
        lease_id = self._hello()

        # P1 #6: Pre-hung /draft on a turn that never emits a draft closes promptly on complete_message().
        t0 = time.monotonic()
        done_evt = threading.Event()
        frames_no_draft: list[str] = []

        def _read_no_draft():
            with httpx.Client(trust_env=False) as client:
                with client.stream(
                    "GET",
                    f"{self.base}/v1/sessions/{self.sid}/draft?turn_id=turn-no-draft",
                    headers=self._headers(lease_id),
                    timeout=5.0,
                ) as resp:
                    self.assertEqual(resp.status_code, 200)
                    for chunk in resp.iter_text():
                        frames_no_draft.append(chunk)
            done_evt.set()

        th = threading.Thread(target=_read_no_draft, daemon=True)
        th.start()
        time.sleep(0.06)
        self.channel.complete_message("turn-no-draft")
        th.join(timeout=2.0)
        self.assertTrue(done_evt.is_set())
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertTrue(any(name == "draft_end" for name, _id, _d in _parse_sse_frames("".join(frames_no_draft))))

        # P1 #7: Reconnecting to /draft after a bounce clear (rev=2, text="") immediately emits mode="clear".
        self.channel.update_answer_draft("turn-bounce-rec", revision=1, delta="旧草稿内容")
        self.channel.clear_answer_draft("turn-bounce-rec", revision=2)
        captured: list[str] = []

        def _read_after_bounce():
            with httpx.Client(trust_env=False) as client:
                with client.stream(
                    "GET",
                    f"{self.base}/v1/sessions/{self.sid}/draft?turn_id=turn-bounce-rec",
                    headers=self._headers(lease_id),
                    timeout=5.0,
                ) as resp:
                    for chunk in resp.iter_text():
                        captured.append(chunk)

        th2 = threading.Thread(target=_read_after_bounce, daemon=True)
        th2.start()
        time.sleep(0.08)
        self.channel.complete_message("turn-bounce-rec")
        th2.join(timeout=2.0)
        parsed = _parse_sse_frames("".join(captured))
        draft_payloads = [data for name, _id, data in parsed if name == "draft" and data is not None]
        self.assertGreaterEqual(len(draft_payloads), 1)
        self.assertEqual(draft_payloads[0]["mode"], "clear")
        self.assertEqual(draft_payloads[0]["revision"], 2)


if __name__ == "__main__":
    unittest.main()
