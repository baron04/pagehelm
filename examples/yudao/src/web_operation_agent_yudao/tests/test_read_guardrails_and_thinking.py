"""Unit tests for Yudao deterministic read guardrails, metadata hints, and selective thinking hooks."""
from __future__ import annotations

import os
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from web_operation_agent.schemas.browser import PageObservation
from web_operation_agent_yudao.executor.actor_knowledge import ActorKnowledge
from web_operation_agent_yudao.executor.procedures import YudaoProceduresBase
from web_operation_agent_yudao.executor.slim_loop import YudaoTurnExecutor
from web_operation_agent_yudao.reads.turn_tables import TurnTables


def _make_knowledge(docs: dict, pages_fn):
    know = object.__new__(ActorKnowledge)
    know._docs = lambda: docs
    know._by_path = {}
    know._load = lambda: None
    know._pages = pages_fn
    know._names = lambda _rel: {}
    know._columns = lambda _rel: {}
    know._relation_names = lambda _rel, _rows, _cols: ({}, [])
    know._validate_params = lambda _path, _params: None
    know._read_vocabulary = lambda *_a, **_kw: ""
    know._deref = lambda s: s if isinstance(s, dict) else {}
    know._row_schema = lambda p: (
        docs.get("paths", {}).get(p, {}).get("get", {})
        .get("responses", {}).get("200", {}).get("content", {})
        .get("*/*", {}).get("schema", {}).get("properties", {})
        .get("data", {}).get("properties", {}).get("list", {})
        .get("items", {}).get("properties", {})
    )
    know._row = lambda r, fields=(): (
        {k: r[k] for k in fields if isinstance(r, dict) and k in r}
        if fields and isinstance(r, dict)
        else (dict(r) if isinstance(r, dict) else r)
    )
    know._s3_bridge = lambda: NS(edges_for=lambda _p: ())
    know._zone = None
    know.money_review = None
    know.filter_semantics = None
    know.writing_gets = frozenset()
    know.handoffs = None
    know.probed_s3_edges = set()
    know.last_read = None
    know.last_keys = ()
    know.last_query_answer = None
    know.turn_targets = {}
    for p, spec in (docs.get("paths") or {}).items():
        if isinstance(spec, dict) and "get" in spec:
            know._by_path[p] = {"op": spec["get"], "tag": p}
    know._told = lambda out, _dl=None: "\n".join(out)
    return know


def _make_loop(prompt: str, know=None, *, page_route: str = "/index", obs: PageObservation | None = None):
    tables = TurnTables()
    loop = object.__new__(YudaoTurnExecutor)
    loop.knowledge = know
    loop.native_submit = None
    loop.procedures = NS(form_fill=None)
    loop.config = NS(disabled_actions=frozenset())
    events = []
    ledger = NS(append=lambda kind, **kw: events.append((kind, kw)))
    ctx = NS(
        current_request=prompt,
        earlier_requests=(),
        write_intent=None,
        turn_tables=(tables, "2026-11-29", "Asia/Shanghai"),
        executor_turn=None,
        explicit_sort=False,
        prefix_limit=None,
        ordinal_binding=None,
    )
    loop._ctx = lambda: ctx
    loop.turn_context = ctx
    procs = object.__new__(YudaoProceduresBase)
    procs.knowledge = know
    procs._ctx = lambda: ctx
    if obs is None:
        obs = PageObservation(
            1, 1, f"http://app.test{page_route}", "Page", [], [],
            page_route=page_route, render_state="ready",
        )
    s = NS(obs=obs, message=NS(text=prompt), ledger=ledger, step=1)
    return loop, procs, s, tables, ctx, events


class ReadGuardrailsAndThinkingTests(unittest.TestCase):
    def test_money_unit_classification_and_sql_misdivision_guard(self):
        docs = {
            "paths": {
                "/admin-api/fms/subject/balance": {
                    "get": {
                        "parameters": [],
                        "responses": {
                            "200": {
                                "content": {
                                    "*/*": {
                                        "schema": {
                                            "properties": {
                                                "data": {
                                                    "properties": {
                                                        "list": {
                                                            "items": {
                                                                "properties": {
                                                                    "debitBalance": {"type": "number", "description": "借方余额"},
                                                                    "scores": {"type": "integer", "description": "评分星级 1-5 分"},
                                                                    "channelFeeRate": {"type": "number", "description": "手续费百分比"},
                                                                }
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        },
                    }
                },
                "/admin-api/pay/order/page": {
                    "get": {
                        "parameters": [],
                        "responses": {
                            "200": {
                                "content": {
                                    "*/*": {
                                        "schema": {
                                            "properties": {
                                                "data": {
                                                    "properties": {
                                                        "list": {
                                                            "items": {
                                                                "properties": {
                                                                    "price": {"type": "integer", "description": "支付金额，单位：分"},
                                                                }
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        },
                    }
                },
            }
        }
        rows_fms = [{"id": 1, "debitBalance": 1200.5, "scores": 5, "channelFeeRate": 0.6}]
        know = _make_knowledge(docs, lambda rel, *_a, **_kw: ({"list": rows_fms}, rows_fms, 1, True, 1))
        txt_fms = know.call_api("/admin-api/fms/subject/balance", {}, row_sink=None)
        unit_line = next(line for line in txt_fms.splitlines() if "已为「元」" in line)
        self.assertIn("debitBalance", unit_line)
        self.assertNotIn("scores", unit_line)
        self.assertNotIn("channelFeeRate", unit_line)

        loop, procs, s, tables, ctx, events = _make_loop("查借方余额合计", know=know, page_route="/fms/balance")
        know_t1 = _make_knowledge(docs, lambda rel, *_a, **_kw: ({"list": rows_fms}, rows_fms, 1, True, 1))
        loop.knowledge = know_t1
        procs.knowledge = know_t1
        out_txt = know_t1.call_api("/admin-api/fms/subject/balance", {}, row_sink=tables.add)
        self.assertIn("已为「元」（debitBalance）", out_txt)
        self.assertEqual(tables.table_units["t1"]["yuan_cols"], ("debitBalance",))

        turn = {"read_tables_used": True}
        ctx.executor_turn = turn
        q_bad = tables.query("SELECT SUM(debitBalance) / 100.0 AS amt FROM t1")
        warn_bad = procs._post_sql_guard_notes(tables, "SELECT SUM(debitBalance) / 100.0 AS amt FROM t1", q_bad, policy_turn=turn)
        self.assertIn("单位误除警告", warn_bad)
        fb = loop._finish_feedback(s, turn, {"status": "done", "answer": "合计 12.01 元。"})
        self.assertNotEqual(fb, "")
        self.assertEqual(fb.code, "money_unit_misdivided")

        # Clean SQL clears sql_misdivided_yuan
        q_clean = tables.query("SELECT SUM(debitBalance) AS amt FROM t1")
        warn_clean = procs._post_sql_guard_notes(tables, "SELECT SUM(debitBalance) AS amt FROM t1", q_clean, policy_turn=turn)
        self.assertEqual(warn_clean, "")
        self.assertIsNone(turn.get("sql_misdivided_yuan"))

        # Integer '单位：分' field emits fen hint
        rows_pay = [{"id": 9, "price": 2500}]
        know_pay = _make_knowledge(docs, lambda rel, *_a, **_kw: ({"list": rows_pay}, rows_pay, 1, True, 1))
        txt_pay = know_pay.call_api("/admin-api/pay/order/page", {}, row_sink=tables.add)
        self.assertIn("接口原值为「分」（price）", txt_pay)
        self.assertEqual(tables.table_units["t2"]["fen_cols"], ("price",))

    def test_sql_aggregation_and_incomplete_pagination_and_nested_hints(self):
        rows = [
            {"id": i, "name": f"岗位{i}", "headcount": i, "processInstance": {"startUser": {"nickname": "张三"}}}
            for i in range(1, 11)
        ]
        docs = {"paths": {"/admin-api/hrm/post/page": {"get": {"parameters": [], "responses": {}}}}}
        know = _make_knowledge(docs, lambda *_a, **_kw: ({"list": rows}, rows, 12, False, 1))
        loop, _procs, s, tables, ctx, _events = _make_loop("查全部岗位名称及合计人数", know=know, page_route="/hrm/post")
        txt = know.call_api("/admin-api/hrm/post/page", {"pageNo": 1, "pageSize": 10}, row_sink=tables.add)
        self.assertIn("【未读全警告】本接口共有 total=12 条，当前仅读到 10 条", txt)
        self.assertIn("json_extract(processInstance, '$.startUser.nickname')", txt)

        # 1. Without SQL on multi-row sum prompt -> sql_aggregation_required
        turn = {"read_tables_used": True}
        fb1 = loop._finish_feedback(s, turn, {"status": "done", "answer": "合计 55 人，共 10 个岗位。"})
        self.assertNotEqual(fb1, "")
        self.assertEqual(fb1.code, "sql_aggregation_required")

        # 2. After SQL, still incomplete pagination (10/12) -> incomplete_pagination_read
        tables.query("SELECT SUM(headcount) AS total FROM t1")
        fb2 = loop._finish_feedback(s, turn, {"status": "done", "answer": "岗位合计 55 人。"})
        self.assertNotEqual(fb2, "")
        self.assertEqual(fb2.code, "incomplete_pagination_read")

        # 3. Unfiltered pure count ("共有几条") does not demand SQL aggregation
        loop_cnt, _p_cnt, s_cnt, tables_cnt, _ctx_cnt, _ev_cnt = _make_loop("共有几条岗位记录", page_route="/hrm/post")
        tables_cnt.add(path="hrm/post/page", params={}, rows=[{"id": 1}, {"id": 2}], total=2, complete=True)
        self.assertEqual(loop_cnt._finish_feedback(s_cnt, {"read_tables_used": True}, {"status": "done", "answer": "共有 2 条。"}), "")

        # 3b. Over-cap table (>2000): warns about cap, accepts comma-formatted pure total count,
        # and still rejects undisclosed full-list claims with over-cap guidance.
        docs_crm = {"paths": {"/admin-api/crm/contact/page": {"get": {"parameters": [], "responses": {}}}}}
        know_crm = _make_knowledge(docs_crm, lambda *_a, **_kw: ({"list": rows, "total": 10257}, rows, 10257, False, 1))
        loop_crm, _p_crm, s_crm, tables_crm, _ctx_crm, _ev_crm = _make_loop(
            "所有 CRM 联系人一共有多少个?", know=know_crm, page_route="/crm/contact",
        )
        txt_crm = know_crm.call_api("/admin-api/crm/contact/page", {"pageNo": 1, "pageSize": 10}, row_sink=tables_crm.add)
        self.assertIn("【超过单次全量读取上限】本接口共有 total=10257 条", txt_crm)
        self.assertIn("超过单次全量读取上限（2000 条）", txt_crm)
        self.assertEqual(
            loop_crm._finish_feedback(s_crm, {"read_tables_used": True}, {"status": "done", "answer": "CRM 联系人共 10,257 个。"}),
            "",
        )
        loop_list, _p_list, s_list, tables_list, _ctx_list, _ev_list = _make_loop(
            "列出所有 CRM 联系人", know=know_crm, page_route="/crm/contact",
        )
        tables_list.add(path="crm/contact/page", params={}, rows=rows, total=10257, complete=False)
        fb_over = loop_list._finish_feedback(s_list, {"read_tables_used": True}, {"status": "done", "answer": "以下是全部联系人名单。"})
        self.assertNotEqual(fb_over, "")
        self.assertEqual(fb_over.code, "incomplete_pagination_read")
        self.assertIn("超过单次全量读取上限（2000 条）", fb_over.message)
        self.assertNotIn("请传 fields 或增大 pageSize 翻页读全", fb_over.message)

        # 4. Single-record detail read preserves list[dict] arrays (e.g. products/receivers) and emits nested SQL hints, while filtering secrets
        detail = {
            "id": 11,
            "name": "活动A",
            "password": "secret-val",
            "products": [
                {"skuId": 101, "seckillPrice": 199900, "stock": 8, "apiKey": "leaked-key"},
                {"skuId": 102, "seckillPrice": 299900, "stock": 5},
            ],
        }
        docs_det = {"paths": {"/admin-api/promotion/seckill-activity/get": {"get": {"parameters": [], "responses": {}}}}}
        know_det = _make_knowledge(docs_det, lambda *_a, **_kw: (detail, None, None, True, 1))
        del know_det._row
        _loop_d, _pd, _sd, tables_det, _cd, _ed = _make_loop("查看秒杀活动详情", know=know_det, page_route="/mall/promotion/seckill")
        txt_det = know_det.call_api("/admin-api/promotion/seckill-activity/get", {"id": 11}, row_sink=tables_det.add)
        self.assertIn("json_extract(products, '$[0].seckillPrice')", txt_det)
        self.assertIn("199900", txt_det)
        self.assertNotIn("secret-val", txt_det)
        self.assertNotIn("leaked-key", txt_det)

    def test_page_filter_conflict_guard(self):
        obs = PageObservation(
            1, 1, "http://app.test/erp/purchase/in", "Purchase In", [], [],
            page_route="/erp/purchase/in", render_state="ready",
            page_read={
                "path": "/admin-api/erp/purchase-in/page",
                "query_digest": "a" * 64,
                "query_fields": {},
                "revision": 1,
                "page": 1,
                "page_size": 10,
                "total": 12,
                "rows": 10,
            },
            page_query={"path": "/admin-api/erp/purchase-in/page", "parameters": {"inTime[0]": "2026-10-01", "inTime[1]": "2026-10-31"}},
        )
        know = _make_knowledge(
            {"paths": {"/admin-api/erp/purchase-in/page": {"get": {"parameters": [], "responses": {}}}}},
            lambda *_a, **_kw: ({"list": []}, [], 0, True, 1),
        )
        loop, procs, s, tables, ctx, _ev = _make_loop("统计这12条入库单金额", know=know, page_route="/erp/purchase/in", obs=obs)
        know.call_api("/admin-api/erp/purchase-in/page", {"status": 99}, row_sink=tables.add)
        turn = {"read_tables_used": True}
        note = procs._post_call_api_guard_notes(
            s, "/admin-api/erp/purchase-in/page", {"status": 99}, policy_turn=turn
        )
        self.assertIn("页面已生效筛选提示", note)
        fb = loop._finish_feedback(s, turn, {"status": "done", "answer": "当前条件下有 0 条记录。"})
        self.assertNotEqual(fb, "")
        self.assertEqual(fb.code, "page_filter_conflict")

        # Clears when subsequent read returns rows on same path
        know.last_read = {"count": 12}
        procs._post_call_api_guard_notes(
            s, "/admin-api/erp/purchase-in/page", {"inTime": ["2026-10-01", "2026-10-31"]}, policy_turn=turn
        )
        self.assertIsNone(turn.get("page_vs_empty_api_conflict"))

    def test_unrequested_validity_filter_and_extremum_subset_guards(self):
        loop, procs, s, tables, ctx, _ev = _make_loop("统计会员领取的优惠券总张数和最高金额优惠券", page_route="/promotion/coupon")
        tables.add(
            path="promotion/coupon/page",
            params={},
            rows=[{"id": 1, "payStatus": 0, "price": 100, "validEndTime": "2026-09-01"}],
            total=1,
            complete=True,
        )
        turn = {"read_tables_used": True}
        sql1 = "SELECT COUNT(*) AS cnt FROM t1 WHERE validEndTime > '2026-11-29'"
        q1 = tables.query(sql1)
        w1 = procs._post_sql_guard_notes(tables, sql1, q1, policy_turn=turn)
        self.assertIn("隐式条件警示", w1)
        fb_val = loop._finish_feedback(s, turn, {"status": "done", "answer": "共 0 张。"})
        self.assertNotEqual(fb_val, "")
        self.assertEqual(fb_val.code, "unrequested_implicit_filter")

        # Allowed when user explicitly asks about validity/expiration
        loop_exp, procs_exp, _s_exp, tables_exp, _ctx_exp, _ev_exp = _make_loop("查有效期内的优惠券有几张", page_route="/promotion/coupon")
        tables_exp.add(path="promotion/coupon/page", params={}, rows=[{"id": 1, "validEndTime": "2026-12-01"}], total=1, complete=True)
        q_exp = tables_exp.query("SELECT COUNT(*) FROM t1 WHERE validEndTime > '2026-11-29'")
        turn_exp = {"read_tables_used": True}
        self.assertEqual(
            procs_exp._post_sql_guard_notes(tables_exp, "SELECT COUNT(*) FROM t1 WHERE validEndTime > '2026-11-29'", q_exp, policy_turn=turn_exp),
            "",
        )

        # Extrema inheriting turn filter subset
        turn_sub = {"read_tables_used": True}
        sql_agg = "SELECT COUNT(*) FROM t1 WHERE payStatus = 0"
        q_agg = tables.query(sql_agg)
        procs._post_sql_guard_notes(tables, sql_agg, q_agg, policy_turn=turn_sub)
        sql_ext = "SELECT id, price FROM t1 ORDER BY price DESC LIMIT 1"
        q_ext = tables.query(sql_ext)
        w_ext = procs._post_sql_guard_notes(tables, sql_ext, q_ext, policy_turn=turn_sub)
        self.assertIn("子集口径警示", w_ext)
        fb_ext = loop._finish_feedback(s, turn_sub, {"status": "done", "answer": "最高为 id=1。"})
        self.assertNotEqual(fb_ext, "")
        self.assertEqual(fb_ext.code, "extremum_subset_mismatch")

    def test_sibling_columns_disambiguation_and_step1_thinking_hooks(self):
        from web_operation_agent.execution.model_loop_contracts import LoopToolResult

        # 1. Step 1 blind planning is disabled even on hub aggregation queries
        loop_hub, _p_hub, s_hub, _t_hub, _c_hub, _e_hub = _make_loop(
            "查询未付款账单的总金额及金额最高的一条", page_route="/index"
        )
        self.assertEqual(loop_hub._selective_thinking_step1_reason(s_hub, "查询未付款账单的总金额及金额最高的一条", {}), "")

        loop_simple, _p_s, s_simple, _t_s, _c_s, _e_s = _make_loop("打开用户管理页面", page_route="/index")
        self.assertEqual(loop_simple._selective_thinking_step1_reason(s_simple, "打开用户管理页面", {}), "")

        # Yudao-specific compiled_write_fallback_to_form is not treated as recoverable ST failure
        self.assertFalse(
            loop_hub._is_recoverable_st_failure(
                "create_record",
                LoopToolResult("fallback", kind="write", state="refused", error_code="compiled_write_fallback_to_form"),
            )
        )
        self.assertTrue(
            loop_hub._is_recoverable_st_failure(
                "call_api",
                LoopToolResult("bad", kind="read", state="refused", error_code="invalid_arguments"),
            )
        )

        # Trigger A (sibling_disambiguation) fires on live ModelTurnState(); Trigger B (read_synthesis) is removed
        from web_operation_agent.execution.harness import ModelTurnState
        from web_operation_agent.execution.model_loop import _recovery_anchor_text

        self.assertIn("旁路行表", _recovery_anchor_text("sibling_disambiguation"))

        # Trivial 1-table small lookup without sibling never fires
        loop_triv, _pt, s_triv, tables_triv, _ct, _et = _make_loop("查部门列表", page_route="/system/dept")
        tables_triv.add(path="system/dept/list", params={}, rows=[{"id": 1}, {"id": 2}], total=2, complete=True)
        self.assertEqual(
            loop_triv._selective_thinking_step_reason(s_triv, "查部门列表", ModelTurnState(), taken=3),
            "",
        )

        # Sibling table with rows when primary table is empty fires sibling_disambiguation once on ModelTurnState
        tables_triv.add(path="erp/purchase-in/page", params={}, rows=[], total=0, complete=True, table_name="t2")
        tables_triv.add(path="erp/stock-record/page", params={}, rows=[{"id": 10}], total=181, complete=False, table_name="t2_sib")
        turn_st = ModelTurnState()
        self.assertEqual(
            loop_triv._selective_thinking_step_reason(s_triv, "查采购入库数量", turn_st, taken=2),
            "sibling_disambiguation",
        )
        self.assertTrue(turn_st.get("_st_sib_reviewed"))
        self.assertEqual(
            loop_triv._selective_thinking_step_reason(s_triv, "查采购入库数量", turn_st, taken=3),
            "",
        )
        # Additional primary tables without unqueried _sib must NOT fire broad read_synthesis
        tables_triv.add(path="erp/stock/page", params={}, rows=[{"id": 1}], total=1, complete=True, table_name="t3")
        self.assertEqual(
            loop_triv._selective_thinking_step_reason(s_triv, "查采购入库数量", turn_st, taken=3),
            "",
        )
        # Suppressed when write phase started or write intent is active
        turn_wf = ModelTurnState()
        turn_wf["_compiled_write_failures"] = {("create_record", "x"): 1}
        self.assertEqual(
            loop_triv._selective_thinking_step_reason(s_triv, "修改记录", turn_wf, taken=3),
            "",
        )
        from web_operation_agent_yudao.writes.write_intent import WriteIntent

        ctx_w = NS(
            current_request="修改并保存",
            earlier_requests=(),
            write_intent=WriteIntent("save", "test"),
            turn_tables=(tables_triv, "2026-11-29", "Asia/Shanghai"),
        )
        loop_w, _pw, s_w, _tw, _cw, _ew = _make_loop("修改并保存", page_route="/crm/customer")
        loop_w._ctx = lambda: ctx_w
        self.assertEqual(loop_w._selective_thinking_step_reason(s_w, "修改并保存", {}, taken=3), "")

        # 2. Divergent score columns fire semantic_column_review identically regardless of WOA_SELECTIVE_THINKING;
        #    when ST is enabled & budget remains, genuine guardrails opt into _st_pre_finish_review.
        rows_diff = [{"id": 1, "scores": 5, "descriptionScores": 2, "no": "P001", "merchantOrderId": "M001"}]
        rows_same = [{"id": 1, "scores": 5, "descriptionScores": 5, "no": "P001", "merchantOrderId": "M001"}]
        docs = {"paths": {"/admin-api/product/comment/page": {"get": {"parameters": [], "responses": {}}}}}
        know = _make_knowledge(docs, lambda *_a, **_kw: ({"list": rows_diff}, rows_diff, 1, True, 1))
        loop_sem, _p_sem, s_sem, tables_sem, _ctx_sem, _ev_sem = _make_loop(
            "列出描述评分低于3分的评价并给出对应支付单号", know=know, page_route="/mall/comment"
        )
        txt = know.call_api("/admin-api/product/comment/page", {}, row_sink=tables_sem.add)
        self.assertIn("多个评分列", txt)
        self.assertIn("多个单号/编号列", txt)

        turn_off = {"read_tables_used": True, "_st_used": 0}
        with patch.dict(os.environ, {"WOA_SELECTIVE_THINKING": "false"}, clear=False):
            fb_off = loop_sem._finish_feedback(s_sem, turn_off, {"status": "done", "answer": "共1条，评分5，单号P001。"})
            self.assertNotEqual(fb_off, "")
            self.assertEqual(fb_off.code, "semantic_column_review")
            self.assertFalse(bool(turn_off.get("_st_pre_finish_review")))

        turn_on = {"read_tables_used": True, "_st_used": 1}
        with patch.dict(os.environ, {"WOA_SELECTIVE_THINKING": "true", "WOA_SELECTIVE_THINKING_MAX_CALLS": "2"}, clear=False):
            fb_sem = loop_sem._finish_feedback(s_sem, turn_on, {"status": "done", "answer": "共1条，评分5，单号P001。"})
            self.assertNotEqual(fb_sem, "")
            self.assertEqual(fb_sem.code, "semantic_column_review")
            self.assertTrue(turn_on.get("_st_pre_finish_review"))

        # 3. Ceteris paribus: when score columns are identical, doc_nos/clocks do NOT trigger extra bounces under ST=true either
        know_same = _make_knowledge(docs, lambda *_a, **_kw: ({"list": rows_same}, rows_same, 1, True, 1))
        loop_same, _p2, s_same, tables_same, _ctx2, _ev2 = _make_loop(
            "列出本月评价并给出对应支付单号", know=know_same, page_route="/mall/comment"
        )
        know_same.call_api("/admin-api/product/comment/page", {}, row_sink=tables_same.add)
        with patch.dict(os.environ, {"WOA_SELECTIVE_THINKING": "false"}, clear=False):
            self.assertEqual(
                loop_same._finish_feedback(s_same, {"read_tables_used": True, "_st_used": 0}, {"status": "done", "answer": "共1条，评分5，单号P001。"}),
                "",
            )
        with patch.dict(os.environ, {"WOA_SELECTIVE_THINKING": "true", "WOA_SELECTIVE_THINKING_MAX_CALLS": "2"}, clear=False):
            turn_same_on = {"read_tables_used": True, "_st_used": 0}
            self.assertEqual(
                loop_same._finish_feedback(s_same, turn_same_on, {"status": "done", "answer": "共1条，单号P001。"}),
                "",
            )
            self.assertFalse(bool(turn_same_on.get("_st_pre_finish_review")))

    def test_p1_edge_cases_money_filters_sql_pagination_and_cte(self):
        # 1. P1-2: discountPrice / accountBalance / partialPayAmount not dropped by 'count'/'部分'
        docs = {
            "paths": {
                "/admin-api/trade/order/page": {
                    "get": {
                        "parameters": [],
                        "responses": {
                            "200": {
                                "content": {
                                    "*/*": {
                                        "schema": {
                                            "properties": {
                                                "data": {
                                                    "properties": {
                                                        "list": {
                                                            "items": {
                                                                "properties": {
                                                                    "discountPrice": {"type": "integer", "description": "折扣金额，单位：分"},
                                                                    "accountBalance": {"type": "number", "description": "账户余额（元）"},
                                                                    "partialPayAmount": {"type": "number", "description": "部分付款金额（元）"},
                                                                }
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        },
                    }
                }
            }
        }
        rows_u = [{"id": 1, "discountPrice": 200, "accountBalance": 500, "partialPayAmount": 100.5}]
        know_u = _make_knowledge(docs, lambda *_a, **_kw: ({"list": rows_u}, rows_u, 1, True, 1))
        t_u = TurnTables()
        know_u.call_api("/admin-api/trade/order/page", {}, row_sink=t_u.add)
        self.assertEqual(set(t_u.table_units["t1"]["fen_cols"]), {"discountPrice"})
        self.assertEqual(set(t_u.table_units["t1"]["yuan_cols"]), {"accountBalance", "partialPayAmount"})

        # 2. P1-1: normalized page_query matches equivalent call_api date/int filters (no false page_filter_conflict)
        obs = PageObservation(
            1, 1, "http://app.test/erp/purchase/in", "Purchase In", [], [],
            page_route="/erp/purchase/in", render_state="ready",
            page_read={
                "path": "/admin-api/erp/purchase-in/page",
                "query_digest": "a" * 64,
                "query_fields": {},
                "revision": 1,
                "page": 1,
                "page_size": 10,
                "total": 12,
                "rows": 10,
            },
            page_query={
                "path": "/admin-api/erp/purchase-in/page",
                "parameters": {"inTime[0]": "2026-10-01 00:00:00", "inTime[1]": "2026-10-31 23:59:59", "status": "0"},
            },
        )
        know_eq = _make_knowledge(
            {"paths": {"/admin-api/erp/purchase-in/page": {"get": {"parameters": [], "responses": {}}}}},
            lambda *_a, **_kw: ({"list": []}, [], 0, True, 1),
        )
        loop_eq, procs_eq, s_eq, tables_eq, _ctx_eq, _ev_eq = _make_loop(
            "查询这12条", know=know_eq, page_route="/erp/purchase/in", obs=obs
        )
        know_eq.call_api("/admin-api/erp/purchase-in/page", {"inTime": ["2026-10-01", "2026-10-31"], "status": 0}, row_sink=tables_eq.add)
        t_eq = {"read_tables_used": True}
        self.assertEqual(
            procs_eq._post_call_api_guard_notes(
                s_eq, "/admin-api/erp/purchase-in/page", {"inTime": ["2026-10-01", "2026-10-31"], "status": 0}, policy_turn=t_eq
            ),
            "",
        )
        self.assertIsNone(t_eq.get("page_vs_empty_api_conflict"))

        # 3. P1-3: COALESCE(SUM(yuan), 0) / 100.0 IS caught, while yuan + fen / 100.0 does NOT false-positive
        turn_sql = {"read_tables_used": True}
        t_u.add(path="pay/order/page", params={}, rows=[{"id": 1, "fenPrice": 500}], total=1, complete=True)
        q_co = t_u.query("SELECT COALESCE(SUM(accountBalance), 0) / 100.0 FROM t1")
        w_co = procs_eq._post_sql_guard_notes(t_u, "SELECT COALESCE(SUM(accountBalance), 0) / 100.0 FROM t1", q_co, policy_turn=turn_sql)
        self.assertIn("单位误除警告", w_co)

        turn_sql2 = {"read_tables_used": True}
        q_mix = t_u.query("SELECT SUM(accountBalance) + SUM(fenPrice / 100.0) FROM t1, t2")
        self.assertEqual(
            procs_eq._post_sql_guard_notes(t_u, "SELECT SUM(accountBalance) + SUM(fenPrice / 100.0) FROM t1, t2", q_mix, policy_turn=turn_sql2),
            "",
        )

        # 4. P1-4 & P2: _sib / abandoned helper / count-only '入库单总数' / '每个部门的负责人' no false positive
        loop_cnt, _p, s_cnt, tables_cnt, _c, _e = _make_loop("入库单总数有多少", page_route="/erp/purchase/in")
        tables_cnt.add(path="system/user/page", params={}, rows=[{"id": 1}], total=50, complete=False)  # helper
        tables_cnt.add(path="erp/purchase-in/page", params={}, rows=[{"id": 1}], total=120, complete=False)
        tables_cnt.add(path="erp/stock/page", params={}, rows=[{"id": 1}], total=300, complete=False, table_name="t2_sib")
        self.assertEqual(loop_cnt._finish_feedback(s_cnt, {"read_tables_used": True}, {"status": "done", "answer": "入库单总数为 120 条。"}), "")

        loop_each, _p2, s_each, tables_each, _c2, _e2 = _make_loop("列出每个部门的负责人", page_route="/system/dept")
        tables_each.add(path="system/dept/list", params={}, rows=[{"id": 1, "name": "A"}, {"id": 2, "name": "B"}], total=2, complete=True)
        self.assertEqual(loop_each._finish_feedback(s_each, {"read_tables_used": True}, {"status": "done", "answer": "部门A、B。"}), "")

        # 5. P1-5: 0-row exploratory SQL ignored; comment ignored; CTE filtered stats + unfiltered outer extremum caught
        t_sub = TurnTables()
        t_sub.add(path="trade/order/page", params={}, rows=[{"id": 1, "payStatus": 0, "price": 100}], total=1, complete=True)
        turn_probe = {"read_tables_used": True}
        q_zero = t_sub.query("SELECT COUNT(*) FROM t1 WHERE payStatus = 99 -- validEndTime")
        self.assertEqual(
            procs_eq._post_sql_guard_notes(t_sub, "SELECT COUNT(*) FROM t1 WHERE payStatus = 99 -- validEndTime", q_zero, policy_turn=turn_probe),
            "",
        )
        q_ext_ok = t_sub.query("SELECT id, price FROM t1 ORDER BY price DESC LIMIT 1")
        self.assertEqual(
            procs_eq._post_sql_guard_notes(t_sub, "SELECT id, price FROM t1 ORDER BY price DESC LIMIT 1", q_ext_ok, policy_turn=turn_probe),
            "",
        )

        # Now non-zero filtered aggregate + CTE with outer unfiltered extremum MUST catch mismatch
        turn_cte = {"read_tables_used": True}
        q_nz = t_sub.query("SELECT COUNT(*) FROM t1 WHERE payStatus = 0")
        procs_eq._post_sql_guard_notes(t_sub, "SELECT COUNT(*) FROM t1 WHERE payStatus = 0", q_nz, policy_turn=turn_cte)
        cte_sql = "WITH stats AS (SELECT COUNT(*) AS c FROM t1 WHERE payStatus = 0) SELECT id, price FROM t1 ORDER BY price DESC LIMIT 1"
        q_cte = t_sub.query(cte_sql)
        w_cte = procs_eq._post_sql_guard_notes(t_sub, cte_sql, q_cte, policy_turn=turn_cte)
        self.assertIn("子集口径警示", w_cte)

    def test_integer_fen_classification_and_guard_4c_money_fen_not_converted(self):
        from unittest.mock import MagicMock

        docs = {
            "paths": {
                "/admin-api/promotion/coupon/page": {
                    "get": {
                        "parameters": [],
                        "responses": {
                            "200": {
                                "content": {
                                    "*/*": {
                                        "schema": {
                                            "properties": {
                                                "data": {
                                                    "properties": {
                                                        "list": {
                                                            "items": {
                                                                "properties": {
                                                                    "usePrice": {"type": "integer", "description": "是否设置满多少金额可用"},
                                                                    "discountPrice": {"type": "integer", "description": "优惠金额"},
                                                                    "discountLimitPrice": {"type": "integer", "description": "折扣上限"},
                                                                    "marketPrice": {"type": "integer", "description": "市场价"},
                                                                    "pointPrice": {"type": "integer", "description": "积分抵扣金额（分）"},
                                                                    "couponAmount": {"type": "integer", "description": "优惠券张数"},
                                                                    "quotaBalance": {"type": "integer", "description": "剩余名额数量"},
                                                                    "orderAmount": {"type": "number", "description": "订单金额（元）"},
                                                                }
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        },
                    }
                }
            }
        }
        rows = [{
            "id": 1,
            "usePrice": 1000,
            "discountPrice": 100,
            "discountLimitPrice": 500,
            "marketPrice": 2000,
            "pointPrice": 100,
            "couponAmount": 300,
            "quotaBalance": 400,
            "orderAmount": 1200,
        }]
        know = _make_knowledge(docs, lambda *_a, **_kw: ({"list": rows}, rows, 1, True, 1))
        loop, _procs, s, tables, _ctx, _events = _make_loop("查询林清禾的优惠券门槛和优惠金额", know=know, page_route="/member/user")
        txt = know.call_api("/admin-api/promotion/coupon/page", {}, row_sink=tables.add)
        self.assertEqual(
            set(tables.table_units["t1"]["fen_cols"]),
            {"usePrice", "discountPrice", "discountLimitPrice", "marketPrice", "pointPrice"},
        )
        self.assertEqual(set(tables.table_units["t1"]["yuan_cols"]), {"orderAmount"})
        self.assertIn("接口原值为「分」", txt)

        # 1. Raw fen output ("满 1000 元减 100 元" or "¥1000") bounces once via money_fen_not_converted
        turn_bad = {"read_tables_used": True, "_st_used": 0}
        with patch.dict(os.environ, {"WOA_SELECTIVE_THINKING": "true", "WOA_SELECTIVE_THINKING_MAX_CALLS": "2"}, clear=False):
            fb = loop._finish_feedback(s, turn_bad, {"status": "done", "answer": "满 1000 元可用，减免 100 元。"})
            self.assertNotEqual(fb, "")
            self.assertEqual(fb.code, "money_fen_not_converted")
            self.assertTrue(turn_bad.get("_st_pre_finish_review"))

        turn_yen = {"read_tables_used": True, "_st_used": 0}
        self.assertEqual(
            loop._finish_feedback(s, turn_yen, {"status": "done", "answer": "满¥1000可用"}).code,
            "money_fen_not_converted",
        )

        # 2. Converted yuan, "100.00 元" (from 10000/100), and "1,100 元" do NOT false-positive
        for safe_ans in (
            "满 10.00 元可用，减免 1.00 元。",
            "订单 100.00 元，优惠券 1,100 元。",
        ):
            self.assertEqual(
                loop._finish_feedback(s, {"read_tables_used": True}, {"status": "done", "answer": safe_ans}),
                "",
                msg=f"must not false-positive on: {safe_ans}",
            )

        # 3. Value matching a yuan_col (1200) or explicit raw-fen prompt does NOT false-positive
        loop_yuan, _p2, s_yuan, tables_yuan, _c2, _e2 = _make_loop("查询订单金额", know=know, page_route="/member/user")
        know.call_api("/admin-api/promotion/coupon/page", {}, row_sink=tables_yuan.add)
        self.assertEqual(
            loop_yuan._finish_feedback(s_yuan, {"read_tables_used": True}, {"status": "done", "answer": "订单金额 1200 元。"}),
            "",
        )

        loop_raw, _p3, s_raw, tables_raw, _c3, _e3 = _make_loop("请以分为单位展示优惠券金额", know=know, page_route="/member/user")
        know.call_api("/admin-api/promotion/coupon/page", {}, row_sink=tables_raw.add)
        self.assertEqual(
            loop_raw._finish_feedback(s_raw, {"read_tables_used": True}, {"status": "done", "answer": "优惠 100 元。"}),
            "",
        )

        # 4. MagicMock / partial TurnTables must never crash or false-positive
        mock_tables = NS(
            tables={"t1": {"columns": ["id", "scores", "descriptionScores", "discountPrice"], "row_count": 1}},
            queries={},
            connection=MagicMock(),
            table_units={"t1": {"yuan_cols": (), "fen_cols": ("discountPrice",)}},
            table_siblings={"t1": {"scores": ("scores", "descriptionScores"), "doc_nos": (), "clocks": ("createTime", "updateTime")}},
        )
        self.assertIsNone(YudaoTurnExecutor._divergent_score_columns(mock_tables, [("t1", mock_tables.tables["t1"])]))
        self.assertEqual(YudaoTurnExecutor._unconverted_fen_pairs(mock_tables, [("t1", mock_tables.tables["t1"])], "100 元"), [])

        # 5. Helper-table clocks must NOT pollute candidate table sibling checks
        loop_clk, _pc, s_clk, tables_clk, _cc, _ec = _make_loop("统计本月主表数量", page_route="/erp/order")
        tables_clk.add(path="helper/user/list", params={}, rows=[{"id": 1}], total=1, complete=True,
                       sibling_meta={"scores": (), "doc_nos": (), "clocks": ("createTime", "updateTime")})
        tables_clk.add(path="erp/order/page", params={}, rows=[{"id": 1}], total=1, complete=True,
                       sibling_meta={"scores": (), "doc_nos": (), "clocks": ("orderTime",)})
        with patch.dict(os.environ, {"WOA_SELECTIVE_THINKING": "true", "WOA_SELECTIVE_THINKING_MAX_CALLS": "2"}, clear=False):
            self.assertEqual(loop_clk._finish_feedback(s_clk, {"read_tables_used": True, "_st_used": 0}, {"status": "done", "answer": "共 1 条。"}), "")

    def test_t12b_fen_decimal_and_10x_100x_scale_plus_unfiltered_status_review(self):
        # A1: raw fen with .00 or 10x/100x SQL scale conflict bounces once; accurate SQL yuan & 100-row sum pass.
        docs_pay = {
            "paths": {
                "/admin-api/trade/order/page": {
                    "get": {
                        "parameters": [],
                        "responses": {
                            "200": {
                                "content": {
                                    "*/*": {
                                        "schema": {
                                            "properties": {
                                                "data": {
                                                    "properties": {
                                                        "list": {
                                                            "items": {
                                                                "properties": {
                                                                    "payPrice": {"type": "integer", "description": "实付金额（分）"}
                                                                }
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        },
                    }
                }
            }
        }
        rows_ord = [{"id": i, "payPrice": 3375} for i in range(1, 11)]
        know_ord = _make_knowledge(docs_pay, lambda *_a, **_kw: ({"list": rows_ord}, rows_ord, 10, True, 1))
        loop_a1, procs_a1, s_a1, tables_a1, _c1, _e1 = _make_loop("统计这10笔订单实付合计", know=know_ord, page_route="/trade/order")
        know_ord.call_api("/admin-api/trade/order/page", {}, row_sink=tables_a1.add)
        sql_sum = "SELECT COUNT(*) AS cnt, SUM(payPrice)/100.0 AS total_yuan FROM t1"
        q_sum = tables_a1.query(sql_sum)
        turn_a1 = {"read_tables_used": True}
        procs_a1._post_sql_guard_notes(tables_a1, sql_sum, q_sum, policy_turn=turn_a1)
        with patch.dict(os.environ, {"WOA_SELECTIVE_THINKING": "false"}, clear=False):
            fb_bad = loop_a1._finish_feedback(s_a1, turn_a1, {"status": "done", "answer": "共 10 笔，合计 3375.00 元。"})
            self.assertNotEqual(fb_bad, "")
            self.assertEqual(fb_bad.code, "money_fen_not_converted")
            self.assertIn("337.50", fb_bad.message)
            # Second time (bounced once) or correct answer does not block
            turn_ok = {"read_tables_used": True}
            procs_a1._post_sql_guard_notes(tables_a1, sql_sum, q_sum, policy_turn=turn_ok)
            self.assertEqual(loop_a1._finish_feedback(s_a1, turn_ok, {"status": "done", "answer": "共 10 笔，合计 337.50 元。"}), "")

        # A2: explicit status modifier without status filter in call_api params or SQL triggers semantic_column_review once
        docs_cand = {
            "paths": {
                "/admin-api/hrm/recruit/candidate/page": {
                    "get": {
                        "parameters": [],
                        "responses": {
                            "200": {
                                "content": {
                                    "*/*": {
                                        "schema": {
                                            "properties": {
                                                "data": {
                                                    "properties": {
                                                        "list": {
                                                            "items": {
                                                                "properties": {
                                                                    "education": {"type": "integer"},
                                                                    "status": {"type": "integer"},
                                                                }
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        },
                    }
                }
            }
        }
        rows_cand = [{"id": 1, "education": 4, "status": 1}, {"id": 2, "education": 4, "status": 2}]
        know_cand = _make_knowledge(docs_cand, lambda *_a, **_kw: ({"list": rows_cand}, rows_cand, 2, True, 1))
        loop_a2, procs_a2, s_a2, tables_a2, _c2, _e2 = _make_loop(
            "查询大专学历的新候选人有多少人", know=know_cand, page_route="/hrm/recruit/candidate"
        )
        know_cand.call_api("/admin-api/hrm/recruit/candidate/page", {"education": 4}, row_sink=tables_a2.add)
        turn_a2 = {"read_tables_used": True}
        with patch.dict(os.environ, {"WOA_SELECTIVE_THINKING": "false"}, clear=False):
            fb_st = loop_a2._finish_feedback(s_a2, turn_a2, {"status": "done", "answer": "共 2 人。"})
            self.assertNotEqual(fb_st, "")
            self.assertEqual(fb_st.code, "semantic_column_review")
            # Now run SQL with WHERE status = 1 -> clean pass
            sql_st = "SELECT COUNT(*) AS cnt FROM t1 WHERE status = 1"
            q_st = tables_a2.query(sql_st)
            turn_a2_ok = {"read_tables_used": True}
            procs_a2._post_sql_guard_notes(tables_a2, sql_st, q_st, policy_turn=turn_a2_ok)
            self.assertEqual(loop_a2._finish_feedback(s_a2, turn_a2_ok, {"status": "done", "answer": "共 1 人。"}), "")

        # Passing status in API params or asking for 全部状态 skips review cleanly
        loop_all, _p_all, s_all, tables_all, _ca, _ea = _make_loop("查询全部状态的大专候选人有多少人", know=know_cand)
        know_cand.call_api("/admin-api/hrm/recruit/candidate/page", {"education": 4}, row_sink=tables_all.add)
        self.assertEqual(loop_all._finish_feedback(s_all, {"read_tables_used": True}, {"status": "done", "answer": "共 2 人。"}), "")

        loop_prm, _p_prm, s_prm, tables_prm, _cp, _ep = _make_loop("查询大专学历的新候选人有多少人", know=know_cand)
        know_cand.call_api("/admin-api/hrm/recruit/candidate/page", {"education": 4, "status": 1}, row_sink=tables_prm.add)
        self.assertEqual(loop_prm._finish_feedback(s_prm, {"read_tables_used": True}, {"status": "done", "answer": "共 1 人。"}), "")

        # Review edge cases (P1/P2 fixes):
        # 1) Non-money column (days=10) in a /100 SQL query must NOT trigger false 10x/100x scaling bounce
        t_days = TurnTables()
        know_ord.call_api("/admin-api/trade/order/page", {}, row_sink=t_days.add)
        rows_days = [{"id": 1, "days": 10, "payPrice": 3375}]
        know_days = _make_knowledge(
            {
                "paths": {
                    "/admin-api/trade/order/page": docs_pay["paths"]["/admin-api/trade/order/page"]
                }
            },
            lambda *_a, **_kw: ({"list": rows_days}, rows_days, 1, True, 1),
        )
        loop_d, procs_d, s_d, tables_d, _cd, _ed = _make_loop("统计", know=know_days)
        know_days.call_api("/admin-api/trade/order/page", {}, row_sink=tables_d.add)
        q_d_sql = "SELECT MAX(days) AS days, SUM(payPrice)/100.0 AS total_yuan FROM t1"
        q_d = tables_d.query(q_d_sql)
        turn_d = {"read_tables_used": True}
        procs_d._post_sql_guard_notes(tables_d, q_d_sql, q_d, policy_turn=turn_d)
        self.assertEqual(loop_d._finish_feedback(s_d, turn_d, {"status": "done", "answer": "共 10 天，满 100 元可用，合计 33.75 元。"}), "")

        # 2) Raw non-100-multiple fen with .00 (3375.00 元) is caught even without SQL
        loop_f0, _pf0, s_f0, tables_f0, _cf0, _ef0 = _make_loop("查金额", know=know_ord)
        know_ord.call_api("/admin-api/trade/order/page", {}, row_sink=tables_f0.add)
        self.assertEqual(
            loop_f0._finish_feedback(s_f0, {"read_tables_used": True}, {"status": "done", "answer": "实付 3375.00 元。"}).code,
            "money_fen_not_converted",
        )

        # 3) A2: 0-row filtered retry (`statuses=[1]`) and 1-row complete lookup must NOT false-positive
        know_retry = _make_knowledge(docs_cand, lambda _p, prm, *_a, **_kw: (
            ({"list": []}, [], 0, True, 1) if "statuses" in prm else ({"list": rows_cand}, rows_cand, 2, True, 1)
        ))
        loop_r, _pr, s_r, tables_r, _cr, _er = _make_loop("查询大专学历的新候选人有多少人", know=know_retry)
        know_retry.call_api("/admin-api/hrm/recruit/candidate/page", {"education": 4}, row_sink=tables_r.add)
        know_retry.call_api("/admin-api/hrm/recruit/candidate/page", {"education": 4, "statuses": [1]}, row_sink=tables_r.add)
        self.assertEqual(loop_r._finish_feedback(s_r, {"read_tables_used": True}, {"status": "done", "answer": "共 0 人。"}), "")

        know_one = _make_knowledge(docs_cand, lambda *_a, **_kw: ({"list": [rows_cand[0]]}, [rows_cand[0]], 1, True, 1))
        loop_1, _p1, s_1, tables_1, _c1, _e1 = _make_loop("新候选人张三的记录", know=know_one)
        know_one.call_api("/admin-api/hrm/recruit/candidate/page", {"name": "张三"}, row_sink=tables_1.add)
        self.assertEqual(loop_1._finish_feedback(s_1, {"read_tables_used": True}, {"status": "done", "answer": "id=1。"}), "")

        # 4) h2-024 shape: markdown-bold number (**3375.00** 元) caught directly from TurnTables.queries['q1']['sql']
        #    without calling _post_sql_guard_notes manually, and Chinese SQL alias 实付总额 works identically.
        t_h2 = TurnTables()
        know_ord.call_api("/admin-api/trade/order/page", {}, row_sink=t_h2.add)
        t_h2.query("SELECT COUNT(*) AS cnt, SUM(payPrice)/100.0 AS 实付总额 FROM t1")
        loop_h2, _ph2, s_h2, _th2, _ch2, _eh2 = _make_loop("查订单实付总额", know=know_ord)
        with patch.dict(os.environ, {"WOA_SELECTIVE_THINKING": "false"}, clear=False):
            fb_h2 = loop_h2._check_read_guardrails(
                s_h2,
                {"read_tables_used": True},
                {"status": "done", "answer": "共 10 笔，合计 **3375.00** 元（每笔均为 **33.75** 元）。"},
                _ch2,
                t_h2,
            )
            self.assertIsNotNone(fb_h2)
            self.assertEqual(fb_h2.code, "money_fen_not_converted")
            self.assertIn("337.50", fb_h2.message)

        # 5) Chinese count alias (`付款笔数 = 10`) in a /100 SQL query must NOT false-positive as 10x money
        t_cnt = TurnTables()
        know_ord.call_api("/admin-api/trade/order/page", {}, row_sink=t_cnt.add)
        t_cnt.query("SELECT COUNT(*) AS 付款笔数, SUM(payPrice)/100.0 AS 实付总额 FROM t1")
        loop_cnt, _pcnt, s_cnt, _tcnt, _ccnt, _ecnt = _make_loop("查订单付款笔数和实付总额", know=know_ord)
        with patch.dict(os.environ, {"WOA_SELECTIVE_THINKING": "false"}, clear=False):
            self.assertEqual(
                loop_cnt._check_read_guardrails(
                    s_cnt,
                    {"read_tables_used": True},
                    {"status": "done", "answer": "满 100 元可用，共 10 笔，实付 337.50 元。"},
                    _ccnt,
                    t_cnt,
                ),
                None,
            )

    def test_unqueried_sibling_table_and_duplicate_sql_stoploss(self):
        from web_operation_agent.execution.harness import ModelTurnState

        # 1. unqueried_sibling_table (h3-038 shape): primary empty + non-empty unqueried _sib + zero answer -> bounce once
        loop_sib, _psib, s_sib, tables_sib, _csib, events_sib = _make_loop(
            "本月华南周转仓采购入库明细有几笔、总数量多少？", page_route="/erp/finance/account"
        )
        tables_sib.add(path="erp/purchase-in/page", params={"warehouseId": 998028}, rows=[], total=0, complete=True, table_name="t2")
        tables_sib.add(
            path="erp/stock-record/page",
            params={"warehouseId": 998028, "bizType": 70},
            rows=[{"id": 173, "count": 55}],
            total=43,
            complete=True,
            table_name="t2_sib",
        )
        turn_zero = ModelTurnState()
        turn_zero["read_tables_used"] = True
        turn_zero["_st_used"] = 0
        with patch.dict(os.environ, {"WOA_SELECTIVE_THINKING": "true", "WOA_SELECTIVE_THINKING_MAX_CALLS": "2"}, clear=False):
            fb_sib = loop_sib._finish_feedback(
                s_sib,
                turn_zero,
                {"status": "done", "answer": "本月华南周转仓采购入库共有 0 笔，总数量为 0。"},
            )
            self.assertNotEqual(fb_sib, "")
            self.assertEqual(fb_sib.code, "unqueried_sibling_table")
            self.assertTrue(turn_zero.get("unqueried_sib_bounced"))
            self.assertTrue(turn_zero.get("_st_pre_finish_review"))
            self.assertTrue(any(k == "read_guard_fired" and kw.get("guard") == "unqueried_sibling_table" for k, kw in events_sib))
            # One-shot: second attempt passes through without looping
            self.assertEqual(
                loop_sib._finish_feedback(s_sib, turn_zero, {"status": "done", "answer": "本月华南周转仓采购入库共有 0 笔。"}),
                "",
            )

        # Does not fire once t2_sib has been queried via sql
        tables_sib.query("SELECT COUNT(*) AS cnt, SUM(count) AS qty FROM t2_sib")
        turn_queried = ModelTurnState()
        turn_queried["read_tables_used"] = True
        self.assertEqual(
            loop_sib._finish_feedback(s_sib, turn_queried, {"status": "done", "answer": "筛选后共 0 笔。"}),
            "",
        )

        # 2. Negative unqueried_sibling_table: sibling endpoint already fetched directly into primary table t3
        loop_sib2, _psib2, s_sib2, tables_sib2, _csib2, _esib2 = _make_loop(
            "本月华南周转仓采购入库明细有几笔？", page_route="/erp/finance/account"
        )
        tables_sib2.add(path="erp/purchase-in/page", params={"warehouseId": 998028}, rows=[], total=0, complete=True, table_name="t2")
        tables_sib2.add(
            path="erp/stock-record/page",
            params={"warehouseId": 998028, "bizType": 70},
            rows=[{"id": 173, "count": 55}],
            total=43,
            complete=True,
            table_name="t2_sib",
        )
        tables_sib2.add(
            path="erp/stock-record/page",
            params={},
            rows=[{"id": 200}],
            total=1,
            complete=True,
            table_name="t3",
        )
        turn_sib_direct = ModelTurnState()
        turn_sib_direct["read_tables_used"] = True
        self.assertEqual(
            loop_sib2._finish_feedback(s_sib2, turn_sib_direct, {"status": "done", "answer": "共有 0 笔。"}),
            "",
        )

        # 3. Byte-identical sql >= 3x with unchanged tables returns duplicate_sql_query without terminating turn
        loop_dup, procs_dup, s_dup, tables_dup, ctx_dup, _ev_dup = _make_loop("查库存汇总", page_route="/erp/stock")
        tables_dup.add(path="erp/stock/page", params={}, rows=[{"id": 1, "count": 10}], total=1, complete=True, table_name="t1")
        dup_turn = ModelTurnState()
        ctx_dup.executor_turn = dup_turn
        sql_a = "SELECT COUNT(*) AS cnt FROM t1"
        r1 = procs_dup._tool(s_dup, "sql", {"query": sql_a}, {})
        self.assertEqual(r1.state, "completed")
        self.assertIn("q1", r1.feedback)
        r2 = procs_dup._tool(s_dup, "sql", {"query": "SELECT  COUNT(*)  AS  cnt  FROM  t1"}, {})
        self.assertEqual(r2.state, "completed")
        self.assertIn("q2", r2.feedback)
        # 3rd identical call is refused with duplicate_sql_query and does not increment qN or terminate turn
        r3 = procs_dup._tool(s_dup, "sql", {"query": sql_a}, {})
        self.assertEqual(r3.state, "refused")
        self.assertEqual(r3.error_code, "duplicate_sql_query")
        self.assertIn("q2", r3.feedback)
        self.assertEqual(len(tables_dup.queries), 2)
        self.assertFalse(hasattr(s_dup, "terminal_reason"))
        # Excluded from recoverable ST failures so it does not burn recovery thinking budget
        self.assertFalse(loop_dup._is_recoverable_st_failure("sql", r3))
        # Different SQL passes
        r4 = procs_dup._tool(s_dup, "sql", {"query": "SELECT SUM(count) AS total FROM t1"}, {})
        self.assertEqual(r4.state, "completed")
        # Adding a new table allows the original SQL again
        tables_dup.add(path="erp/stock-record/page", params={}, rows=[{"id": 2, "count": 5}], total=1, complete=True, table_name="t2")
        r5 = procs_dup._tool(s_dup, "sql", {"query": sql_a}, {})
        self.assertEqual(r5.state, "completed")

    def test_model_turn_state_compatibility(self):
        from web_operation_agent.execution.harness import ModelTurnState
        from web_operation_agent_yudao.reads.bound_data_reads import turn_actor_reads
        from web_operation_agent_yudao.writes.convention_writes import _active_turn_and_knowledge

        # 1. procedures._post_call_api_guard_notes and _post_sql_guard_notes write into live ModelTurnState
        loop, procs, s, tables, ctx, _ev = _make_loop("统计优惠券总张数和金额", page_route="/promotion/coupon")
        tables.add(
            path="promotion/coupon/page",
            params={},
            rows=[{"id": 1, "price": 500, "validEndTime": "2026-09-01"}],
            total=1,
            complete=True,
        )
        tables.table_units["t1"] = {"yuan_cols": ("price",), "fen_cols": ()}
        mturn = ModelTurnState()
        procs._post_call_api_guard_notes(s, "/admin-api/promotion/coupon/page", {"validEndTime": "2026-11-30"}, policy_turn=mturn)
        self.assertEqual(mturn.get("unrequested_validity_filter"), ("validEndTime", "/admin-api/promotion/coupon/page"))

        sql_div = "SELECT SUM(price)/100.0 AS amt FROM t1"
        q_div = tables.query(sql_div)
        procs._post_sql_guard_notes(tables, sql_div, q_div, policy_turn=mturn)
        self.assertTrue(mturn.get("_sql_statements"))
        self.assertIsNotNone(mturn.get("sql_misdivided_yuan"))

        # 2. convention_writes._active_turn_and_knowledge recognizes live ModelTurnState on ctx.executor_turn
        ctx.executor_turn = mturn
        know_dummy = NS(client=NS(read_generation=1))
        with turn_actor_reads(know_dummy.client, turn_context=ctx, knowledge=know_dummy):
            got_turn, got_know = _active_turn_and_knowledge()
        self.assertIs(got_turn, mturn)
        self.assertIs(got_know, know_dummy)

    def test_same_session_verified_create_idempotency(self):
        from web_operation_agent.execution.harness import ModelTurnState
        from web_operation_agent.execution.model_loop_contracts import LoopToolResult

        prior_turns_box = {"turns": [{"user": "帮我新建个客户，南星智能科技有限公司，手机13811223344"}]}
        loop, _procs, s1, _tables, ctx, _ev = _make_loop("这个我不清楚", page_route="/crm/customer")
        loop.goal_port = NS(data=None)
        loop.conversation_state = NS(model_context=lambda: {"prior_turns": list(prior_turns_box["turns"])})
        s1.message = NS(text="这个我不清楚", session_id="sess-A")

        def _ok_create_result(verified: bool, record_id: str = "1003336") -> LoopToolResult:
            b_res = NS(
                content={"verified": verified, "record_id": record_id},
                audit={"verified": verified},
            )
            wo = NS(state="completed", asked=True, result=b_res)
            return LoopToolResult("created", kind="write", state="completed", dispatch="acknowledged", write_outcome=wo)

        inputs_a = {"name": "南星智能科技有限公司", "mobile": "13811223344"}
        turn_t2 = ModelTurnState()
        # 1. Pre-record unverified outcome -> MUST NOT block next create
        loop._record_verified_create(s1, "crm_customer_create", inputs_a, _ok_create_result(False), turn=turn_t2)
        self.assertIsNone(loop._precheck_propose(s1, None, "crm_customer_create", inputs_a, ModelTurnState()))

        # 2. Verified create recorded -> same session + same operation/entity/inputs (even with whitespace diff) blocks
        loop._record_verified_create(s1, "crm_customer_create", inputs_a, _ok_create_result(True, "1003336"), turn=turn_t2)
        turn_t3 = ModelTurnState()
        inputs_ws = {"mobile": " 13811223344 ", "name": "南星智能科技有限公司"}
        blocked = loop._precheck_propose(s1, None, "crm_customer_create", inputs_ws, turn_t3)
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked.state, "refused")
        self.assertEqual(blocked.dispatch, "not_dispatched")
        self.assertEqual(blocked.error_code, "duplicate_create_already_verified")
        self.assertIn("1003336", blocked.feedback)
        self.assertFalse(hasattr(s1, "terminal_reason"))
        self.assertFalse(loop._is_recoverable_st_failure("propose_operation", blocked))

        # 3. Different entity (e.g. erp_customer_create) -> allowed
        self.assertIsNone(loop._precheck_propose(s1, None, "erp_customer_create", inputs_a, turn_t3))

        # 4a. Different record name (different inputs) -> allowed
        self.assertIsNone(
            loop._precheck_propose(s1, None, "crm_customer_create", {"name": "北辰智能科技有限公司", "mobile": "13900000000"}, turn_t3)
        )

        # 4b. Same session + same operation/entity/name with modified mobile (field supplement) -> refused
        same_name_blocked = loop._precheck_propose(
            s1, None, "crm_customer_create", {"name": "南星智能科技有限公司", "mobile": "13900000000"}, turn_t3
        )
        self.assertIsNotNone(same_name_blocked)
        self.assertEqual(same_name_blocked.state, "refused")
        self.assertEqual(same_name_blocked.dispatch, "not_dispatched")
        self.assertEqual(same_name_blocked.error_code, "duplicate_create_same_name_in_session")
        self.assertIn("1003336", same_name_blocked.feedback)
        self.assertFalse(loop._is_recoverable_st_failure("propose_operation", same_name_blocked))

        # 5. Different session_id -> allowed
        s_other = NS(obs=s1.obs, message=NS(text="这个我不清楚", session_id="sess-B"), ledger=s1.ledger, step=1)
        self.assertIsNone(loop._precheck_propose(s_other, None, "crm_customer_create", inputs_a, ModelTurnState()))

        # 6. Negated repeat phrase ("不要重复创建") stays blocked; explicit repeat cue allows both exact and modified inputs
        ctx.current_request = "不要重复创建，请只汇报结果"
        self.assertIsNotNone(loop._precheck_propose(s1, None, "crm_customer_create", inputs_a, ModelTurnState()))
        ctx.current_request = "请帮我再建一条南星智能科技有限公司"
        self.assertIsNone(loop._precheck_propose(s1, None, "crm_customer_create", inputs_a, ModelTurnState()))
        self.assertIsNone(
            loop._precheck_propose(
                s1, None, "crm_customer_create", {"name": "南星智能科技有限公司", "mobile": "13900000000"}, ModelTurnState()
            )
        )

        # 7. After conversation_state.clear() (prior_turns empty), session cache is cleared -> allowed
        ctx.current_request = "这个我不清楚"
        prior_turns_box["turns"] = []
        self.assertIsNone(loop._precheck_propose(s1, None, "crm_customer_create", inputs_a, ModelTurnState()))

        # 8. Coverage for non-RECORD_OPERATIONS creates (crm_follow_up_create, crm_receivable_plan_create, domain op)
        #    plus /index non-collision on crm_follow_up_create, reordered create_record fields, and real channel.session_id
        loop_hub_fu, _pfu, s_fu, _tfu, _cfu, _efu = _make_loop("给客户 A 登记一条联系记录", page_route="/index")
        loop_hub_fu.goal_port = NS(data=None)
        loop_hub_fu._earlier_words = ()
        self.assertIsNone(
            loop_hub_fu._precheck_propose(
                s_fu,
                None,
                "crm_follow_up_create",
                {"entity": "crm/customer", "target": "A", "type": "电话", "content": "回访", "nextTime": "2026-12-01"},
                ModelTurnState(),
            )
        )
        loop.channel = NS(session_id="chan-99")
        prior_turns_box["turns"] = [{"user": "写跟进并新建采购订单"}]
        for op_name, op_inputs, rec_id in (
            ("crm_follow_up_create", {"entity": "crm/customer", "target": "A", "content": "跟进"}, "8801"),
            ("crm_receivable_plan_create", {"contract": "HT01", "price": 100}, "8802"),
            ("erp_purchase_order_create", {"supplier": "S1", "items": [{"product": "P1", "count": 2}]}, "8803"),
        ):
            loop._record_verified_create(s1, op_name, op_inputs, _ok_create_result(True, rec_id), turn=ModelTurnState())
            dup = loop._precheck_propose(s1, None, op_name, op_inputs, ModelTurnState())
            self.assertIsNotNone(dup, msg=f"Expected duplicate guard on {op_name}")
            self.assertEqual(dup.error_code, "duplicate_create_already_verified")

        cr_inputs_1 = {
            "entity": "crm/clue",
            "fields": [{"field": "name", "value": "线索A"}, {"field": "mobile", "value": "13800001111"}],
        }
        cr_inputs_2 = {
            "entity": "crm/clue",
            "fields": [{"field": "mobile", "value": "13800001111"}, {"field": "name", "value": "线索A"}],
        }
        loop._record_verified_create(s1, "create_record", cr_inputs_1, _ok_create_result(True, "8804"), turn=ModelTurnState())
        self.assertIsNotNone(loop._precheck_propose(s1, None, "create_record", cr_inputs_2, ModelTurnState()))
        loop.channel = NS(session_id="chan-100")
        self.assertIsNone(loop._precheck_propose(s1, None, "create_record", cr_inputs_2, ModelTurnState()))

    def test_call_api_out_of_range_page_no_hint(self):
        from web_operation_agent_yudao.executor.actor_knowledge import ActorKnowledge

        docs = {"paths": {"/admin-api/erp/stock-record/page": {"get": {"parameters": [], "responses": {}}}}}

        # 1. pageNo=2, pageSize=200, total=181, list=[] -> single-page overflow hint (using real ActorKnowledge._pages)
        know_over1 = _make_knowledge(docs, lambda *_a, **_kw: None)
        know_over1._pages = ActorKnowledge._pages.__get__(know_over1, ActorKnowledge)
        know_over1._read = lambda *_a, **_kw: {"list": [], "total": 181}
        txt1 = know_over1.call_api("/admin-api/erp/stock-record/page", {"pageNo": 2, "pageSize": 200})
        self.assertIn(
            "total=181（符合条件的总数），本次读了 0 行（当前请求的 pageNo=2 超出总页数，有效记录位于第 1 页，如需读取请改传 pageNo=1）",
            txt1,
        )

        # 2. Multi-page overflow (pageNo=11, pageSize=20, total=181, list=[]) -> states total pages (10)
        txt2 = know_over1.call_api("/admin-api/erp/stock-record/page", {"pageNo": 11, "pageSize": 20})
        self.assertIn(
            "total=181（符合条件的总数），本次读了 0 行（当前请求的 pageNo=11 超出总页数（共 10 页），如需读取请改传 pageNo=1）",
            txt2,
        )

        # 3. Non-empty page -> no overflow hint
        know_nonempty = _make_knowledge(docs, lambda *_a, **_kw: ({"list": [{"id": 1}], "total": 181}, [{"id": 1}], 181, False, 1))
        txt3 = know_nonempty.call_api("/admin-api/erp/stock-record/page", {"pageNo": 2, "pageSize": 200})
        self.assertNotIn("超出总页数", txt3)

        # 4. total=0 -> no overflow hint
        know_zero = _make_knowledge(docs, lambda *_a, **_kw: ({"list": [], "total": 0}, [], 0, False, 1))
        txt4 = know_zero.call_api("/admin-api/erp/stock-record/page", {"pageNo": 2, "pageSize": 200})
        self.assertNotIn("超出总页数", txt4)

        # 5. pageNo=1 -> no overflow hint
        txt5 = know_over1.call_api("/admin-api/erp/stock-record/page", {"pageNo": 1, "pageSize": 200})
        self.assertNotIn("超出总页数", txt5)


if __name__ == "__main__":
    unittest.main()
