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
        # 1. Step 1 selective thinking triggers on hub + aggregation/semantic queries, skips simple lookups
        loop_hub, _p_hub, s_hub, _t_hub, _c_hub, _e_hub = _make_loop(
            "查询未付款账单的总金额及金额最高的一条", page_route="/index"
        )
        self.assertEqual(loop_hub._selective_thinking_step1_reason(s_hub, "查询未付款账单的总金额及金额最高的一条", {}), "step1_plan")

        loop_simple, _p_s, s_simple, _t_s, _c_s, _e_s = _make_loop("打开用户管理页面", page_route="/index")
        self.assertEqual(loop_simple._selective_thinking_step1_reason(s_simple, "打开用户管理页面", {}), "")

        # 2. Multi-score and multi-doc-no sibling metadata triggers 1-shot semantic_column_review when ST is enabled
        rows = [{"id": 1, "scores": 5, "descriptionScores": 2, "no": "P001", "merchantOrderId": "M001"}]
        docs = {"paths": {"/admin-api/product/comment/page": {"get": {"parameters": [], "responses": {}}}}}
        know = _make_knowledge(docs, lambda *_a, **_kw: ({"list": rows}, rows, 1, True, 1))
        loop_sem, _p_sem, s_sem, tables_sem, _ctx_sem, _ev_sem = _make_loop(
            "列出描述评分低于3分的评价并给出对应支付单号", know=know, page_route="/mall/comment"
        )
        txt = know.call_api("/admin-api/product/comment/page", {}, row_sink=tables_sem.add)
        self.assertIn("多个评分列", txt)
        self.assertIn("多个单号/编号列", txt)

        turn_off = {"read_tables_used": True, "_st_used": 0}
        with patch.dict(os.environ, {"WOA_SELECTIVE_THINKING": "false"}, clear=False):
            self.assertEqual(
                loop_sem._finish_feedback(s_sem, turn_off, {"status": "done", "answer": "共1条，评分5，单号P001。"}),
                "",
            )

        turn_on = {"read_tables_used": True, "_st_used": 0}
        with patch.dict(os.environ, {"WOA_SELECTIVE_THINKING": "true"}, clear=False):
            fb_sem = loop_sem._finish_feedback(s_sem, turn_on, {"status": "done", "answer": "共1条，评分5，单号P001。"})
            self.assertNotEqual(fb_sem, "")
            self.assertEqual(fb_sem.code, "semantic_column_review")
            self.assertTrue(turn_on.get("_st_pre_finish_review"))

        # With MAX_CALLS=0, semantic_column_review must NOT fire even when WOA_SELECTIVE_THINKING=true
        turn_zero = {"read_tables_used": True, "_st_used": 0}
        with patch.dict(
            os.environ,
            {"WOA_SELECTIVE_THINKING": "true", "WOA_SELECTIVE_THINKING_MAX_CALLS": "0"},
            clear=False,
        ):
            self.assertEqual(
                loop_sem._finish_feedback(s_sem, turn_zero, {"status": "done", "answer": "共1条，评分5，单号P001。"}),
                "",
            )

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


if __name__ == "__main__":
    unittest.main()
