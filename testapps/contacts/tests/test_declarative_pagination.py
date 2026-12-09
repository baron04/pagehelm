"""Contract tests for declarative pagination, dotted envelopes, pushdown, truncation, and keep-alive."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

from web_operation_agent.business.entities import EntityField, EntityFilter, EntityQuery
from web_operation_agent.business.errors import BusinessMutationIndeterminate
from web_operation_agent.declarative import (
    CollectionReadResult,
    EntitySpec,
    FieldSpec,
    PaginationSpec,
)
from web_operation_agent.declarative.declarative_client import DeclarativeRestClient
from web_operation_agent.declarative.declarative_reads import DeclarativeEntityReadPort, DeclarativeReadExecutor


class _PaginatedTestServer:
    """In-process synthetic REST server exposing page, offset, cursor, and multi-scene endpoints."""

    def __init__(self):
        self.items = [
            {"id": i, "name": f"Item {i}", "status": "open" if i % 2 == 0 else "closed", "scene": (i % 3) + 1}
            for i in range(1, 26)
        ]
        self.calls: list[tuple[str, dict[str, list[str]], str]] = []
        self.put_calls = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                return

            def _send_json(self, code: int, payload: dict):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                parsed = urlsplit(self.path)
                qs = parse_qs(parsed.query)
                outer.calls.append((parsed.path, qs, self.headers.get("Authorization", "")))
                rows = list(outer.items)
                if "status" in qs:
                    wanted = qs["status"][0]
                    rows = [r for r in rows if r["status"] == wanted]
                if "sceneType" in qs:
                    sc = int(qs["sceneType"][0])
                    rows = [r for r in rows if r["scene"] == sc]

                if parsed.path == "/api/page":
                    pno = int(qs.get("pageNo", ["1"])[0])
                    psize = int(qs.get("pageSize", ["10"])[0])
                    start = (pno - 1) * psize
                    self._send_json(200, {"code": 0, "data": {"list": rows[start:start + psize], "total": len(rows)}})
                    return
                if parsed.path == "/api/offset":
                    off = int(qs.get("offset", ["0"])[0])
                    lim = int(qs.get("limit", ["10"])[0])
                    self._send_json(200, {"count": len(rows), "results": rows[off:off + lim]})
                    return
                if parsed.path == "/api/cursor":
                    lim = int(qs.get("limit", ["10"])[0])
                    idx = int(qs.get("cursor", ["0"])[0])
                    chunk = rows[idx:idx + lim]
                    nxt = str(idx + lim) if idx + lim < len(rows) else ""
                    self._send_json(200, {"items": chunk, "meta": {"next_cursor": nxt}})
                    return
                self._send_json(404, {"error": "not found"})

            def do_PUT(self):
                outer.put_calls += 1
                # Simulate unexpected 500 after dispatch: must never be retried
                self._send_json(500, {"error": "server error"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(2)


class DeclarativePaginationContractTests(unittest.TestCase):
    def setUp(self):
        self.srv = _PaginatedTestServer()

    def tearDown(self):
        self.srv.close()

    def test_page_offset_and_cursor_pagination_with_dotted_envelopes(self):
        with DeclarativeRestClient(self.srv.origin, api_token="tok-1", keep_alive=True) as client:
            r_page = client.get_collection_result(
                "/api/page",
                collection_key="data.list",
                pagination=PaginationSpec(style="page", page_size=7, total_path="data.total"),
            )
            self.assertIsInstance(r_page, CollectionReadResult)
            self.assertFalse(r_page.truncated)
            self.assertEqual(len(r_page.rows), 25)
            self.assertEqual(r_page.total_rows, 25)

            r_off = client.get_collection_result(
                "/api/offset",
                collection_key="results",
                pagination=PaginationSpec(style="offset", page_size=8, total_path="count"),
            )
            self.assertFalse(r_off.truncated)
            self.assertEqual(len(r_off.rows), 25)

            r_cur = client.get_collection_result(
                "/api/cursor",
                collection_key="items",
                pagination=PaginationSpec(style="cursor", page_size=9, next_cursor_path="meta.next_cursor"),
            )
            self.assertFalse(r_cur.truncated)
            self.assertEqual([r["id"] for r in r_cur.rows], list(range(1, 26)))

    def test_truncation_caps_and_same_actor_multi_scene_merge(self):
        client = DeclarativeRestClient(self.srv.origin, api_token="tok-1")

        # Hard max_rows cap sets explicit truncated flag
        r_cap = client.get_collection_result(
            "/api/offset",
            collection_key="results",
            pagination=PaginationSpec(style="offset", page_size=5, max_rows=12, total_path="count"),
        )
        self.assertTrue(r_cap.truncated)
        self.assertEqual(r_cap.truncated_reason, "max_rows")
        self.assertEqual(len(r_cap.rows), 12)
        self.assertEqual(r_cap.total_rows, 25)

        # Multi-scene merge under same actor deduplicates and combines all 3 scenes
        r_scenes = client.get_collection_result(
            "/api/page",
            collection_key="data.list",
            pagination=PaginationSpec(
                style="page", page_size=5, scene_param="sceneType", scene_values=(1, 2, 3)
            ),
        )
        self.assertFalse(r_scenes.truncated)
        self.assertEqual(len(r_scenes.rows), 25)
        self.assertTrue(all(auth == "Bearer tok-1" for _, _, auth in self.srv.calls))

    def test_entity_read_port_pushdown_and_truncation_consistency_note(self):
        client = DeclarativeRestClient(self.srv.origin, api_token="tok-1")
        spec = EntitySpec(
            name="items",
            label="Items",
            fields=(
                FieldSpec("id", "ID", kind="integer", required=True),
                FieldSpec("name", "Name", required=True),
                FieldSpec("status", "Status"),
            ),
            list_endpoint="/api/offset",
            collection_key="results",
            pagination=PaginationSpec(style="offset", page_size=4, max_rows=6, total_path="count"),
            filter_params=(("status", "status"),),
        )
        executor = DeclarativeReadExecutor(
            application_id="test.paged", client=client, entities=(spec,), pages=()
        )
        port = DeclarativeEntityReadPort(executor, (spec,), application_id="test.paged")
        cat = port.catalog()
        ent = cat.entities[0]
        fields = port.fields(ent)
        status_field = next(f for f in fields if f.reference == "status")
        page = port.query(
            EntityQuery(
                entity=ent,
                fields=fields,
                filters=(EntityFilter(field=status_field, operator="=", value="open"),),
                offset=0,
                limit=20,
            )
        )
        # Filter was pushed down to server query param
        self.assertTrue(any(qs.get("status") == ["open"] for _, qs, _ in self.srv.calls))
        # Open items are 12, capped at max_rows=6 -> consistency explicitly notes truncation
        self.assertIn("truncated", page.consistency)
        self.assertEqual(page.matched_count, 6)

    def test_write_never_retries_on_http_500(self):
        client = DeclarativeRestClient(self.srv.origin, api_token="tok-1", keep_alive=True)
        with self.assertRaises(BusinessMutationIndeterminate):
            client.put_once("/api/items/1", {"name": "Updated"})
        self.assertEqual(self.srv.put_calls, 1)

    def test_keep_alive_preserves_origin_base_path_prefix(self):
        with DeclarativeRestClient(f"{self.srv.origin}/api", api_token="tok-1", keep_alive=True) as client:
            res = client.get_collection_result(
                "/offset",
                collection_key="results",
                pagination=PaginationSpec(style="offset", page_size=10, total_path="count"),
            )
            self.assertFalse(res.truncated)
            self.assertEqual(len(res.rows), 25)

    def test_unpaginated_envelope_total_marks_partial_page_truncation(self):
        client = DeclarativeRestClient(self.srv.origin, api_token="tok-1")
        # Default /api/page returns 10 rows with data.total = 25 even when pagination is None.
        res_nested = client.get_collection_result("/api/page", collection_key="data.list", pagination=None)
        self.assertTrue(res_nested.truncated)
        self.assertEqual(res_nested.truncated_reason, "partial_page")
        self.assertEqual(res_nested.fetched_rows, 10)
        self.assertEqual(res_nested.total_rows, 25)

        # Explicit style="none" with total_path also marks truncation when total_rows > len(rows).
        res_explicit = client.get_collection_result(
            "/api/offset",
            collection_key="results",
            pagination=PaginationSpec(style="none", total_path="count"),
        )
        self.assertTrue(res_explicit.truncated)
        self.assertEqual(res_explicit.truncated_reason, "partial_page")
        self.assertEqual(res_explicit.fetched_rows, 10)
        self.assertEqual(res_explicit.total_rows, 25)

        # When all rows fit in one response (limit=30 -> 25 rows, count=25), truncated stays False.
        res_complete = client.get_collection_result(
            "/api/offset",
            collection_key="results",
            params={"limit": 30},
            pagination=None,
        )
        self.assertFalse(res_complete.truncated)
        self.assertEqual(res_complete.truncated_reason, "")
        self.assertEqual(res_complete.fetched_rows, 25)
        self.assertEqual(res_complete.total_rows, 25)

        # EntityReadPort consistency AND DeclarativeReadExecutor.execute() list tool surface truncation.
        spec = EntitySpec(
            name="items",
            label="Items",
            fields=(
                FieldSpec("id", "ID", kind="integer", required=True),
                FieldSpec("name", "Name", required=True),
            ),
            list_endpoint="/api/page",
            collection_key="data.list",
            list_tool_name="list_items",
            pagination=None,
        )
        executor = DeclarativeReadExecutor(
            application_id="test.unpaged", client=client, entities=(spec,), pages=()
        )
        port = DeclarativeEntityReadPort(executor, (spec,), application_id="test.unpaged")
        ent = port.catalog().entities[0]
        page = port.query(EntityQuery(entity=ent, fields=port.fields(ent), filters=(), offset=0, limit=20))
        self.assertIn("truncated (partial_page)", page.consistency)

        list_res = executor.execute("list_items", {})
        self.assertEqual(
            list_res.content["completeness"],
            {"source_complete": False, "result_truncated": True, "incomplete_reason": "partial_page"},
        )
        self.assertEqual(list_res.content["source_total"], 25)
        self.assertFalse(list_res.audit["source_complete"])
        self.assertFalse(list_res.evidence[0].covers_whole_scope)

        # Multi-scene style="none" and server-capped paginated reads also mark partial_page truncation.
        res_scene = client.get_collection_result(
            "/api/page",
            collection_key="data.list",
            params={"pageSize": 5},
            pagination=PaginationSpec(style="none", scene_param="sceneType", scene_values=(1,)),
        )
        self.assertTrue(res_scene.truncated)
        self.assertEqual(res_scene.truncated_reason, "partial_page")
        self.assertEqual(res_scene.fetched_rows, 5)
        self.assertEqual(res_scene.total_rows, 8)

        # Server silently caps pageSize=200 to 10 when param not honored -> infer total & mark partial_page.
        res_capped = client.get_collection_result(
            "/api/page",
            collection_key="data.list",
            pagination=PaginationSpec(style="page", page_size=200, size_param="ignoredSize"),
        )
        self.assertTrue(res_capped.truncated)
        self.assertEqual(res_capped.truncated_reason, "partial_page")
        self.assertEqual(res_capped.fetched_rows, 10)
        self.assertEqual(res_capped.total_rows, 25)


if __name__ == "__main__":
    unittest.main()
