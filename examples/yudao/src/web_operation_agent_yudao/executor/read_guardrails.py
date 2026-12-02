"""Read-result guardrail checks extracted verbatim from `slim_loop.py`."""
from __future__ import annotations

import json
import math
import re

from web_operation_agent.execution.model_loop import (
    DeliveryFeedback,
    _selective_thinking_config,
)
from web_operation_agent.execution.turn_tables import TurnTables
from ..writes.write_intent import WriteIntent
from .page_prompts import _ALL_ROWS


_ARITHMETIC_AGG_RE = re.compile(
    r"合计|总和|总计|总额|求和|平均|均值|均价|差额|环比|同比|占比|人均|每[单笔条个].{0,4}(?:平均|均价|金额|多少)|累计"
    r"|总(?:金额|价|费用?|成本|支出|收入|余额|人数|数量)"
)
_SINGLE_PAGE_OR_TOPN_RE = re.compile(r"第\s*\d+\s*页|前\s*\d+\s*[条个项行名]|top\s*\d+", re.I)
_FULL_SCOPE_OR_FILTER_RE = re.compile(
    r"全部|所有|列出|有哪些|清单|明细|合计|总计|总额|总金额|总价|筛选|最高|最低|最大|最小|最[早晚]"
)
_LIST_OR_EXTREMUM_RE = re.compile(
    r"列出|有哪些|清单|明细|合计|总计|总额|总金额|总价|筛选|最高|最低|最大|最小|最[早晚]"
)
_PURE_COUNT_CUE_RE = re.compile(r"总数|多少[条个张笔单]|几[条个张笔单]|多少行")
_ZERO_OR_EMPTY_ANSWER_RE = re.compile(r"0\s*[条个笔]|没有|暂无|为空|未找到|不存在")
_ZERO_RESULT_ANSWER_RE = re.compile(
    r"(?:^|[^\d.])0(?:\.0+)?\s*(?:条|笔|个|件|单|次|行|项|份|元|张|台|名|人)"
    r"|(?:共|合计|总计|总数|总数量|数量|笔数|记录数|为|是|结果[为是]?)\s*0(?:\.0+)?(?=$|[^\d.])"
    r"|无(?:符合|相关|匹配|入库|出库|采购|销售|记录|数据|明细)"
    r"|没有(?:符合|查到|找到|相关|匹配|记录|数据|明细)"
)
_SCORE_PROMPT_RE = re.compile(r"评分|打分|星级|描述|服务")
_RAW_FEN_PROMPT_RE = re.compile(r"单位[为是]?分|以分为单位|原始分值|按分展示")
_STATUS_MODIFIER_PROMPT_RE = re.compile(
    r"新(?:候选|报名|入职|登记)人|待审核|待审批|待处理|审批中|进行中|已完成|未完成|已关闭|已取消|已作废|已启用|已停用|"
    r"草稿|在职|离职|未付款|已付款|未发货|待发货|已发货|待付款|已支付|未支付|已通过|已驳回|待面试|已录用|已淘汰|已过期|未过期|待确认|已确认"
)
_ALL_STATUS_EXEMPT_RE = re.compile(r"(?:全部|所有|不限|各)状态|按状态")
_STATUS_COL_RE = re.compile(
    r"^(?:status|state|stage|payed|audit_?status|pay_?status|refund_?status|process_?status|deliver_?status|[a-z][A-Za-z0-9_]*Status)$",
    re.I,
)
_STATUS_PARAM_RE = re.compile(r"(?:status|state|stage|sceneType|tab)", re.I)
_SQL_DIV_100_RE = re.compile(r"(?:/\s*100(?:\.0+)?\b|\*\s*0\.01\b)")
_MONEY_RESULT_COL_RE = re.compile(
    r"(?:/\s*100|\*\s*0\.01|price|amount|pay|yuan|fee|money|cost|salary|balance|income|expense|refund|"
    r"金额|总额|实付|应付|总价|单价|均价|原价|售价|费用|余额|货款|尾款|退款|薪资|薪酬|工资|元$)",
    re.I,
)
_COUNT_OR_ID_COL_RE = re.compile(
    r"^(?:id|.*(?:_id|Id)|cnt|count|total_count|row_count|qty|quantity|.*(?:笔数|人数|次数|条数|数量|天数|率|比|号))$",
    re.I,
)
_SQL_FILTER_CLAUSE_RE = re.compile(r"\b(?:WHERE|GROUP\s+BY|HAVING|CASE)\b.*", re.I | re.S)
_SAFE_SQL_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class SlimReadGuardrailsMixin:
    """Mixin supplying read-result verification guardrails for `YudaoTurnExecutor`."""

    @staticmethod
    def _quote_ident(ident: str) -> str:
        return '"' + ident.replace('"', '""') + '"'

    @classmethod
    def _candidate_tables_for_guard(cls, tables: TurnTables) -> tuple[list[tuple[str, dict]], list[tuple[str, dict]]]:
        table_map = getattr(tables, "tables", None) or {}
        if not table_map:
            return [], []
        receipt_to_tname = {
            str(t.get("receipt") or ""): k for k, t in table_map.items() if t.get("receipt")
        }
        queried_tables: set[str] = set()
        for qinfo in (getattr(tables, "queries", None) or {}).values():
            st = str(qinfo.get("source_table") or "")
            if st:
                queried_tables.add(st)
            for srec in qinfo.get("sources") or ():
                if srec in receipt_to_tname:
                    queried_tables.add(receipt_to_tname[srec])
        primary_tables = [
            (k, t) for k, t in table_map.items()
            if "_sib" not in k or k in queried_tables
        ]
        if queried_tables:
            scoped = [(k, t) for k, t in primary_tables if k in queried_tables]
            return scoped, scoped
        return (primary_tables[-1:] if primary_tables else []), primary_tables

    @classmethod
    def _safe_num_col_values(cls, conn, tname: str, col: str, valid_cols: set[str]) -> list[int | float]:
        if col not in valid_cols or not (_SAFE_SQL_IDENT_RE.fullmatch(tname) and _SAFE_SQL_IDENT_RE.fullmatch(col)):
            return []
        qtbl, qcol = cls._quote_ident(tname), cls._quote_ident(col)
        try:
            rows = conn.execute(
                f"SELECT DISTINCT {qcol} FROM {qtbl} WHERE {qcol} IS NOT NULL LIMIT 200"
            ).fetchall()
            if not isinstance(rows, (list, tuple)):
                return []
        except Exception:  # noqa: BLE001 -- advisory unit check never breaks delivery
            return []
        out: list[int | float] = []
        for row in rows:
            if not isinstance(row, (tuple, list)) or not row:
                continue
            val = row[0]
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                out.append(val)
        return out

    @classmethod
    def _unconverted_fen_pairs(
        cls,
        tables: TurnTables,
        fen_tables: list[tuple[str, dict]],
        answer_text: str,
        *,
        sql_statements: tuple[tuple[str, str], ...] | list[tuple[str, str]] = (),
    ) -> list[tuple[str, int | float, float]]:
        conn = getattr(tables, "connection", None)
        table_units = getattr(tables, "table_units", None) or {}
        has_currency = any(tok in answer_text for tok in ("元", "¥", "￥"))
        if conn is None or not callable(getattr(conn, "execute", None)) or not has_currency:
            return []
        table_queries = getattr(tables, "queries", None) or {}
        if not table_units and not (sql_statements and table_queries):
            return []

        def _norm_num(v: object) -> float | None:
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return None
            f = float(v)
            return round(f, 6) if math.isfinite(f) else None

        yuan_values: set[float] = set()
        for tname, tinfo in (getattr(tables, "tables", None) or {}).items():
            valid_cols = set(tinfo.get("columns") or ())
            for ycol in (table_units.get(tname) or {}).get("yuan_cols") or ():
                for val in cls._safe_num_col_values(conn, tname, ycol, valid_cols):
                    nv = _norm_num(val)
                    if nv is not None:
                        yuan_values.add(nv)

        fen_col_values: list[tuple[str, int]] = []
        all_fen_ints: set[int] = set()
        for tname, tinfo in fen_tables:
            valid_cols = set(tinfo.get("columns") or ())
            for col in (table_units.get(tname) or {}).get("fen_cols") or ():
                for val in cls._safe_num_col_values(conn, tname, col, valid_cols):
                    if isinstance(val, int):
                        all_fen_ints.add(val)
                        fen_col_values.append((col, val))
        all_fen_yuan = {round(fv / 100.0, 6) for fv in all_fen_ints}

        all_q_nums: set[float] = set()
        if isinstance(table_queries, dict):
            for qinfo in table_queries.values():
                if not isinstance(qinfo, dict):
                    continue
                for r in qinfo.get("rows") or ():
                    if isinstance(r, (list, tuple)):
                        for c in r:
                            nv = _norm_num(c)
                            if nv is not None:
                                all_q_nums.add(nv)

        def _printed_num_as_yuan(num_val: float, *, allow_zero_dec: bool = True) -> bool:
            if abs(num_val - round(num_val)) < 1e-6:
                iv = int(round(num_val))
                comma = f"{iv:,}"
                alts = [str(iv)] + ([comma] if comma != str(iv) else [])
                num_alt = "|".join(re.escape(a) for a in alts)
                dec_opt = r"(?:\.0+)?" if allow_zero_dec else ""
                pat = (
                    rf"(?:[¥￥]\s*[*_`]*\s*(?:{num_alt}){dec_opt}(?![0-9.])"
                    rf"|(?<![0-9.,])(?:{num_alt}){dec_opt}\s*[*_`]*\s*元)"
                )
                return bool(re.search(pat, answer_text))
            s_val = round(num_val, 2)
            forms = [f"{s_val:.2f}", f"{s_val:.2f}".rstrip("0").rstrip(".")]
            if round(s_val * 10) == s_val * 10:
                forms.append(f"{s_val:.1f}")
            if abs(s_val) >= 1000:
                forms.extend([f"{s_val:,.2f}", f"{s_val:,.2f}".rstrip("0").rstrip(".")])
            return any(
                re.search(
                    rf"(?:[¥￥]\s*[*_`]*\s*{re.escape(f)}(?![0-9.])"
                    rf"|(?<![0-9.,]){re.escape(f)}\s*[*_`]*\s*元)",
                    answer_text,
                )
                for f in dict.fromkeys(forms)
            )

        unconverted: list[tuple[str, int | float, float]] = []
        seen_pairs: set[tuple[str, int | float]] = set()
        for col, val in fen_col_values:
            if val < 100 or round(float(val), 6) in yuan_values or round(float(val), 6) in all_q_nums:
                continue
            if not _printed_num_as_yuan(float(val), allow_zero_dec=(val % 100 != 0)):
                continue
            if _printed_num_as_yuan(val / 100.0):
                continue
            if (val * 100) in all_fen_ints:
                continue
            if (col, val) not in seen_pairs:
                seen_pairs.add((col, val))
                unconverted.append((col, val, round(val / 100.0, 2)))

        if isinstance(table_queries, dict) and sql_statements:
            for qref, qsql in sql_statements:
                if not _SQL_DIV_100_RE.search(qsql or ""):
                    continue
                qinfo = table_queries.get(qref)
                if not isinstance(qinfo, dict):
                    continue
                cols = list(qinfo.get("columns") or ())
                rows = list(qinfo.get("rows") or ())
                if not rows or len(rows) > 50:
                    continue
                for row in rows:
                    if not isinstance(row, (list, tuple)):
                        continue
                    for idx, cell in enumerate(row):
                        nv = _norm_num(cell)
                        if nv is None or nv <= 0:
                            continue
                        cname = str(cols[idx]) if idx < len(cols) else ""
                        if not cname or _COUNT_OR_ID_COL_RE.match(cname) or not _MONEY_RESULT_COL_RE.search(cname):
                            continue
                        for mult in (10, 100):
                            scaled = round(nv * mult, 6)
                            if scaled < 1.0 or scaled in all_q_nums or scaled in yuan_values or scaled in all_fen_yuan:
                                continue
                            if _printed_num_as_yuan(scaled):
                                rep: int | float = int(round(scaled)) if abs(scaled - round(scaled)) < 1e-6 else round(scaled, 2)
                                tag = f"sql:{qref}.{cname or f'c{idx}'}_{mult}x"
                                if (tag, rep) not in seen_pairs:
                                    seen_pairs.add((tag, rep))
                                    unconverted.append((tag, rep, round(nv, 2)))
        return unconverted

    @staticmethod
    def _norm_score_cell(val: object) -> object:
        if val is None or isinstance(val, bool):
            return None
        if isinstance(val, (int, float)):
            f = float(val)
            if not math.isfinite(f):
                return None
            return int(f) if f == int(f) else round(f, 6)
        if isinstance(val, str):
            s = val.strip()
            try:
                f = float(s)
                if math.isfinite(f):
                    return int(f) if f == int(f) else round(f, 6)
            except ValueError:
                return s
        return str(val)

    @classmethod
    def _divergent_score_columns(
        cls,
        tables: TurnTables,
        candidate_tables: list[tuple[str, dict]],
    ) -> tuple[str, list[str], int] | None:
        conn = getattr(tables, "connection", None)
        table_siblings = getattr(tables, "table_siblings", None) or {}
        if conn is None or not callable(getattr(conn, "execute", None)) or not table_siblings:
            return None
        for tname, tinfo in candidate_tables:
            if not _SAFE_SQL_IDENT_RE.fullmatch(tname):
                continue
            valid_cols = set(tinfo.get("columns") or ())
            raw_scores = (table_siblings.get(tname) or {}).get("scores") or ()
            score_cols = [c for c in raw_scores if c in valid_cols and _SAFE_SQL_IDENT_RE.fullmatch(c)][:3]
            if len(score_cols) < 2:
                continue
            qcols = ", ".join(cls._quote_ident(c) for c in score_cols)
            qtbl = cls._quote_ident(tname)
            try:
                rows = conn.execute(f"SELECT {qcols} FROM {qtbl} LIMIT 200").fetchall()
                if not isinstance(rows, (list, tuple)):
                    continue
            except Exception:  # noqa: BLE001
                continue
            diff_rows = 0
            for row in rows:
                if not isinstance(row, (tuple, list)) or len(row) < len(score_cols):
                    continue
                vals = row[:len(score_cols)]
                if any(not isinstance(c, (int, float, str, type(None))) or isinstance(c, bool) for c in vals):
                    continue
                normed = {cls._norm_score_cell(c) for c in vals}
                if len(normed) >= 2:
                    diff_rows += 1
            if diff_rows > 0:
                return (tname, score_cols, diff_rows)
        return None

    @staticmethod
    def _turn_sql_statements(turn: dict, table_queries: dict) -> list[tuple[str, str]]:
        """Merge SQL statements recorded on `turn` with statements retained in `TurnTables.queries`."""
        merged: list[tuple[str, str]] = []
        seen_qrefs: set[str] = set()
        for qref, qsql in (turn.get("_sql_statements") or ()):
            ref = str(qref or "")
            sql = str(qsql or "")
            if ref and sql and ref not in seen_qrefs:
                seen_qrefs.add(ref)
                merged.append((ref, sql))
        if isinstance(table_queries, dict):
            for qref, qinfo in table_queries.items():
                ref = str(qref or "")
                if not ref or ref in seen_qrefs or not isinstance(qinfo, dict):
                    continue
                sql = str(qinfo.get("sql") or "")
                if sql:
                    seen_qrefs.add(ref)
                    merged.append((ref, sql))
        return merged

    def _check_read_guardrails(self, s, turn: dict, args: dict, ctx, tables: TurnTables) -> DeliveryFeedback | None:
        """One-shot deterministic guardrails catching silent calculation/pagination/unit/filter errors."""
        if (
            turn.get("written")
            or turn.get("handoff")
            or (isinstance(ctx.write_intent, WriteIntent) and ctx.write_intent.mode in {"draft", "save"})
        ):
            return None
        prompt_text = str(getattr(getattr(s, "message", None), "text", "") or "")
        answer_text = str(args.get("answer") or "")
        if "items" in args and isinstance(args.get("items"), (list, tuple)):
            item_lines = " ".join(
                str(it.get("item") or "") for it in args["items"] if isinstance(it, dict)
            )
            answer_text = f"{answer_text}\n{item_lines}".strip()
        table_map = getattr(tables, "tables", None) or {}
        table_queries = getattr(tables, "queries", None) or {}
        sql_statements = self._turn_sql_statements(turn, table_queries)
        candidate_tables, fen_tables = self._candidate_tables_for_guard(tables)
        st_enabled, st_max_calls, _ef, _mt = _selective_thinking_config()

        def _fire(code: str, msg: str, **meta) -> DeliveryFeedback:
            if st_enabled and st_max_calls > 0 and turn.get("_st_used", 0) < st_max_calls:
                turn["_st_pre_finish_review"] = True
            s.ledger.append("read_guard_fired", guard=code, **meta)
            return DeliveryFeedback(code, msg)

        div_bad = turn.get("sql_misdivided_yuan")
        if div_bad and not turn.get("unit_misdiv_bounced"):
            turn["unit_misdiv_bounced"] = True
            qref, bad_cols, _refs = div_bad
            return _fire(
                "money_unit_misdivided",
                f"SQL 查询 {qref} 对本就以「元」存储的字段（{', '.join(bad_cols)}）除以了 100（或乘 0.01）；"
                "请去掉 `/ 100` 用原值重新调用 sql 计算后再交付。",
                table_ref=qref,
                columns=list(bad_cols)[:6],
            )

        if not turn.get("fen_unconverted_bounced") and not _RAW_FEN_PROMPT_RE.search(prompt_text):
            fen_pairs = self._unconverted_fen_pairs(
                tables,
                fen_tables,
                answer_text,
                sql_statements=sql_statements,
            )
            if fen_pairs:
                turn["fen_unconverted_bounced"] = True
                cols_txt = "、".join(dict.fromkeys(c for c, _v, _e in fen_pairs[:6]))
                examples = "，".join(f"{c}={v} 应为 {exp:.2f} 元" for c, v, exp in fen_pairs[:4])
                return _fire(
                    "money_fen_not_converted",
                    f"金额换算或单位核对异常（{cols_txt}：例如 {examples}）；"
                    "请核对 sql 元值与「分 ÷ 100 = 元」口径，确认无 10×/100× 错位后再重新 finish。",
                    pairs=[(c, v) for c, v, _e in fen_pairs[:6]],
                )

        val_bad = turn.get("unrequested_validity_filter")
        if val_bad and not turn.get("unrequested_filter_bounced"):
            turn["unrequested_filter_bounced"] = True
            col_name, src_ref = val_bad
            return _fire(
                "unrequested_implicit_filter",
                f"用户未询问有效期或是否过期，禁止在查询条件中擅自附加 `{col_name}` 过滤（来自 {src_ref}）；"
                "请移除该隐式过期过滤重查后再交付。",
                column=col_name,
                source=str(src_ref)[:120],
            )

        conflict = turn.get("page_vs_empty_api_conflict")
        if (
            conflict
            and not turn.get("page_filter_conflict_bounced")
            and _ZERO_OR_EMPTY_ANSWER_RE.search(answer_text)
        ):
            turn["page_filter_conflict_bounced"] = True
            return _fire(
                "page_filter_conflict",
                f"当前页面 {conflict['path']} 已按筛选参数 {json.dumps(conflict['page_params'], ensure_ascii=False)} "
                f"返回 total={conflict['page_total']} 条记录，而后续 call_api 传参不同导致返回 0 条；"
                "请使用与页面一致的参数重新读取或核对页面有效行后再交付，不得误报 0 条。",
                path=conflict["path"],
                page_total=conflict["page_total"],
            )

        if not turn.get("unqueried_sib_bounced") and _ZERO_RESULT_ANSWER_RE.search(answer_text):
            queried_tables: set[str] = set()
            queried_receipts: set[str] = set()
            for qinfo in table_queries.values():
                if not isinstance(qinfo, dict):
                    continue
                st = str(qinfo.get("source_table") or "")
                if st:
                    queried_tables.add(st)
                for srec in (qinfo.get("sources") or ()):
                    if srec:
                        queried_receipts.add(str(srec))
            for tname, info in table_map.items():
                if "_sib" not in tname:
                    continue
                sib_rows = max(int(info.get("total") or 0), int(info.get("row_count") or 0))
                if sib_rows <= 0:
                    continue
                base_info = table_map.get(re.sub(r"_sib\d*$", "", tname)) or {}
                base_rows = max(int(base_info.get("total") or 0), int(base_info.get("row_count") or 0))
                if base_rows != 0:
                    continue
                sib_receipt = str(info.get("receipt") or "")
                if (
                    tname in queried_tables
                    or (sib_receipt and sib_receipt in queried_receipts)
                    or any(re.search(rf"\b{re.escape(tname)}\b", qsql) for _qr, qsql in sql_statements)
                ):
                    continue
                sib_path = str(info.get("path") or "").strip("/")
                if sib_path and any(
                    "_sib" not in other_name and str(other_info.get("path") or "").strip("/") == sib_path
                    for other_name, other_info in table_map.items()
                ):
                    continue
                if tname in answer_text or (sib_path and sib_path in answer_text):
                    continue
                turn["unqueried_sib_bounced"] = True
                return _fire(
                    "unqueried_sibling_table",
                    f"主接口返回 0 条，但同账号关联旁路表 {tname}（/{sib_path}）已读到 {sib_rows} 条记录且本轮尚未通过 sql 查询。"
                    f"请先用 sql 检查 {tname} 并结合业务口径核实后再重新 finish。",
                    sibling_table=tname,
                    sibling_path=sib_path,
                    sibling_rows=sib_rows,
                )

        sub_bad = turn.get("unfiltered_extremum_subset")
        if sub_bad and not turn.get("extremum_subset_bounced"):
            turn["extremum_subset_bounced"] = True
            tname, qref, prev_where = sub_bad
            return _fire(
                "extremum_subset_mismatch",
                f"极值查询 {qref}（表 {tname}）未继承本轮先前统计 SQL 的过滤条件（{prev_where}）；"
                "请核对用户提问是否针对同一过滤子集（尤其区分已付=0与部分付款），在极值 SQL 中补齐 WHERE 条件后再交付。",
                table=tname,
                table_ref=qref,
            )

        max_rows = max((int(t.get("row_count") or 0) for t in table_map.values()), default=0)
        if (
            _ARITHMETIC_AGG_RE.search(prompt_text)
            and max_rows >= 2
            and not table_queries
            and not turn.get("sql_agg_bounced")
        ):
            turn["sql_agg_bounced"] = True
            return _fire(
                "sql_aggregation_required",
                "多行求和、合计、均值或差额计算严禁心算或直接引用概数；"
                "请先在本轮行表上调用 sql（如 SELECT SUM(...) / COUNT(...)）计算精确结果后再交付。",
                max_rows=max_rows,
            )

        complete_paths = {
            str(t.get("path") or "") for t in table_map.values() if t.get("complete")
        }
        incomplete_tables = [
            t for _k, t in candidate_tables
            if (
                t.get("complete") is False
                and isinstance(t.get("total"), int)
                and t["total"] > int(t.get("row_count") or 0)
                and str(t.get("path") or "") not in complete_paths
            )
        ]
        if (
            incomplete_tables
            and ctx.prefix_limit is None
            and not _SINGLE_PAGE_OR_TOPN_RE.search(prompt_text)
            and not turn.get("incomplete_read_bounced")
        ):
            tinfo = incomplete_tables[-1]
            row_n, tot_n = int(tinfo.get("row_count") or 0), int(tinfo["total"])
            disclosed = bool(
                re.search(rf"未读全|未翻页|超过.*上限|超限|{row_n}\s*/\s*{tot_n}|(?:仅|只)[读含展列返].*{row_n}", answer_text)
            )
            answer_digits = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", answer_text)
            has_total = str(tot_n) in answer_digits
            pure_count_prompt = (
                bool(_PURE_COUNT_CUE_RE.search(prompt_text))
                and not bool(_ARITHMETIC_AGG_RE.search(prompt_text))
                and not bool(_LIST_OR_EXTREMUM_RE.search(prompt_text))
            )
            wants_scope = (
                bool(_FULL_SCOPE_OR_FILTER_RE.search(prompt_text)) and not pure_count_prompt
            ) or ("统计" in prompt_text and not _PURE_COUNT_CUE_RE.search(prompt_text))
            needs_full = wants_scope or not has_total
            if needs_full and not disclosed:
                turn["incomplete_read_bounced"] = True
                if tot_n > _ALL_ROWS:
                    return _fire(
                        "incomplete_pagination_read",
                        f"接口 {tinfo.get('path')} 共有 total={tot_n} 条，超过单次全量读取上限（{_ALL_ROWS} 条），"
                        f"本轮行表仅读到首页 {row_n} 条（complete=False）；"
                        f"不得把首页截断结果当作全量聚合/完整名单交付。请先补充接口原生筛选条件将范围缩小至 {_ALL_ROWS} 条以内，"
                        "或如实说明超限未读全；若用户仅问当前接口条件下的总数，可直接准确引用服务端返回的 total。",
                        path=str(tinfo.get("path") or ""),
                        row_count=row_n,
                        total=tot_n,
                    )
                return _fire(
                    "incomplete_pagination_read",
                    f"接口 {tinfo.get('path')} 共有 total={tot_n} 条，本轮行表仅读到 {row_n} 条（complete=False）；"
                    "请传 fields 或增大 pageSize 翻页读全后再汇总/列全，不得把单页截断结果当作全量交付。",
                    path=str(tinfo.get("path") or ""),
                    row_count=row_n,
                    total=tot_n,
                )

        table_siblings = getattr(tables, "table_siblings", None) or {}
        if not turn.get("semantic_review_bounced"):
            reasons: list[str] = []
            if table_siblings and _SCORE_PROMPT_RE.search(prompt_text):
                score_diff = self._divergent_score_columns(tables, candidate_tables)
                if score_diff is not None:
                    _stbl, scols, diff_n = score_diff
                    reasons.append(
                        f"多列评分字段存在 {diff_n} 行取值差异（{' vs '.join(scols)}），"
                        "按不同评分列筛选结果不同；请核对业务页面实际展示的评分列或同时核对各评分列差异"
                    )
            if (
                candidate_tables
                and _STATUS_MODIFIER_PROMPT_RE.search(prompt_text)
                and not _ALL_STATUS_EXEMPT_RE.search(prompt_text)
            ):
                conn = getattr(tables, "connection", None)
                sql_clause_texts = [
                    m.group(0)
                    for _qr, qsql in sql_statements
                    for m in (_SQL_FILTER_CLAUSE_RE.search(qsql),)
                    if m is not None
                ]
                status_cols_found: list[str] = []
                any_status_filtered = any(
                    _STATUS_PARAM_RE.search(str(pk)) and pv not in (None, "", [])
                    for _tname, tinfo in candidate_tables
                    for pk, pv in ((tinfo.get("params") if isinstance(tinfo.get("params"), dict) else {}).items())
                )
                if not any_status_filtered:
                    for tname, tinfo in candidate_tables:
                        row_n = int(tinfo.get("row_count") or 0)
                        if row_n <= 0:
                            continue
                        cols = [str(c) for c in (tinfo.get("columns") or ())]
                        scols = [c for c in cols if not c.endswith("_label") and _STATUS_COL_RE.match(c)]
                        if not scols:
                            continue
                        if any(
                            re.search(rf"\b{re.escape(sc)}(?:_label)?\b", clause, re.I)
                            for sc in scols
                            for clause in sql_clause_texts
                        ):
                            any_status_filtered = True
                            break
                        # Skip single-row lookups or complete tables whose status values are all uniform
                        is_incomplete = tinfo.get("complete") is False
                        has_mixed_status = False
                        if not is_incomplete and row_n >= 2 and conn is not None and callable(getattr(conn, "execute", None)):
                            for sc in scols:
                                if _SAFE_SQL_IDENT_RE.fullmatch(tname) and _SAFE_SQL_IDENT_RE.fullmatch(sc):
                                    try:
                                        cnt_row = conn.execute(
                                            f"SELECT COUNT(DISTINCT {self._quote_ident(sc)}) FROM {self._quote_ident(tname)} "
                                            f"WHERE {self._quote_ident(sc)} IS NOT NULL"
                                        ).fetchone()
                                        if cnt_row and isinstance(cnt_row[0], int) and cnt_row[0] >= 2:
                                            has_mixed_status = True
                                            break
                                    except Exception:
                                        pass
                        if is_incomplete or has_mixed_status:
                            status_cols_found.extend(scols)
                if status_cols_found and not any_status_filtered:
                    uniq_scols = list(dict.fromkeys(status_cols_found))
                    reasons.append(
                        f"用户请求包含状态/阶段条件，但本轮接口参数与 SQL WHERE/GROUP BY 均未筛选状态列（{', '.join(uniq_scols[:4])}），"
                        "请核对状态枚举取值并补充筛选或明确区分各状态数量"
                    )
            if reasons:
                turn["semantic_review_bounced"] = True
                return _fire(
                    "semantic_column_review",
                    "交付前请结合本轮回执中的真实列名复核：" + "；".join(reasons) + "，确认口径与用户要求及界面展示一致后再 finish。",
                    reasons=reasons,
                )
        return None
