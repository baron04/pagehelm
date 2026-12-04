"""Data, record, SQL, and concurrent-read procedures extracted verbatim from `procedures.py`."""
from __future__ import annotations

from collections.abc import MutableMapping
import contextlib
from dataclasses import replace
import json
import re
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from web_operation_agent.business.errors import (
    BusinessToolPermissionError,
    BusinessToolUnavailableError,
)
from web_operation_agent.execution.model_loop_contracts import AnswerTarget, LoopToolResult
from web_operation_agent.execution.read_summary import SummaryRefused
from web_operation_agent.execution.turn_tables import _strip_comments
from web_operation_agent.execution.value_source import note_candidates, note_receipt
from web_operation_agent.goal.data import DataRefused

from ..reads import bound_data_reads
from web_operation_agent.execution.turn_tables import fence_untrusted_data as fenced, redact_api_content as redacted
from web_operation_agent.execution.turn_tables import TurnReadError
from ..writes.write_intent import WriteIntent, classify_write_intent
from .actor_knowledge import ActorKnowledge, QueryParametersError
from .page_prompts import (
    VERIFY_SYSTEM,
    VERIFY_WRITES,
    _fields,
    _lines,
    _name_parts,
    _of_kind,
    _own_list_facts,
    _own_list_path,
    _precomputed_dates,
    _record_page,
    conventions_text,
    page_text,
)


_FMS_DUAL_MONTH_TRIGGER = re.compile(
    r"凭证|账套|会计期间?|科目余额|总账|明细账|资产负债表|利润表|现金流量表|结账|期初|损益|试算|fms"
)
_VALIDITY_COL_RE = re.compile(r"\b(valid(?:Start|End)?Time|expire(?:d|ation)?Time|invalidTime)\b", re.I)
_VALIDITY_PROMPT_CUE_RE = re.compile(r"有效期|过期|失效|到期|截止|时间窗|生效|有效期内|已过|未过|时间范围")
_SQL_WHERE_CLAUSE_RE = re.compile(
    r"\bWHERE\b([\s\S]*?)(?=\bGROUP\s+BY\b|\bORDER\s+BY\b|\bHAVING\b|\bLIMIT\b|\bUNION\b|\)|$)",
    re.I,
)
_SQL_AGG_RE = re.compile(r"\b(?:COUNT|SUM|AVG|TOTAL)\s*\(|\bGROUP\s+BY\b", re.I)
_SQL_EXTREMUM_RE = re.compile(r"\bORDER\s+BY\b[\s\S]*\bLIMIT\s+\d+|\b(?:MAX|MIN)\s*\(", re.I)
_OVERALL_EXTREMUM_CUE_RE = re.compile(r"全部.{0,6}(?:最|排|单)|所有.{0,6}(?:最|排|单)|整体.{0,6}(?:最|排|单)")


def _kind_grounded_in_requests(kind: str, current_request: str, earlier_requests: tuple[str, ...] = ()) -> bool:
    """Return whether a `find_record(kind=...)` filter is grounded in user request text."""
    clean_kind = str(kind or "").strip()
    if not clean_kind:
        return True
    combined = " ".join(part for part in (*(earlier_requests or ()), current_request or "") if part).strip()
    if not combined:
        return True
    combined_cf = combined.casefold()
    if clean_kind.casefold() in combined_cf:
        return True
    tokens = re.findall(r"[\u4e00-\u9fff]{2,}|[a-z0-9]{2,}", clean_kind.casefold())
    return any(tok in combined_cf for tok in tokens)


def _norm_api_path(raw: object) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    return txt if txt.startswith("/admin-api/") else "/admin-api/" + txt.lstrip("/")


def _norm_filter_scalar(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    txt = str(value if value is not None else "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}\s+(?:00:00:00|23:59:59)", txt):
        return txt[:10]
    return txt


def _normalized_query_filters(params: dict | None) -> dict[str, tuple[str, ...]]:
    """Canonicalize query parameters across page_query string indices and JSON lists/scalars."""
    indexed: dict[str, list[tuple[int, str]]] = {}
    out: dict[str, tuple[str, ...]] = {}
    for k, v in (params or {}).items():
        if not isinstance(k, str) or k in {"pageNo", "pageSize"} or v in (None, "", [], ()):
            continue
        m_idx = re.fullmatch(r"([A-Za-z][A-Za-z0-9_]*)\[(\d+)\]", k)
        if m_idx:
            base, idx = m_idx.group(1), int(m_idx.group(2))
            indexed.setdefault(base, []).append((idx, _norm_filter_scalar(v)))
        elif isinstance(v, (list, tuple)):
            vals = tuple(_norm_filter_scalar(item) for item in v if item not in (None, ""))
            if vals:
                out[k] = vals
        else:
            val = _norm_filter_scalar(v)
            if val:
                out[k] = (val,)
    for base, items in indexed.items():
        items.sort(key=lambda pair: pair[0])
        out[base] = tuple(val for _idx, val in items if val)
    return out


def _outer_where_text(clean_sql: str) -> str:
    """Extract the top-level (depth 0) WHERE clause from `clean_sql`, ignoring CTEs/subqueries."""
    out: list[str] = []
    depth = 0
    i, n = 0, len(clean_sql)
    while i < n:
        ch = clean_sql[i]
        if ch in "'\"`":
            j = i + 1
            while j < n and (clean_sql[j] != ch or (j + 1 < n and clean_sql[j + 1] == ch)):
                j += 2 if (j + 1 < n and clean_sql[j] == ch and clean_sql[j + 1] == ch) else 1
            if depth == 0:
                out.append(clean_sql[i:j + 1])
            i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(ch)
        i += 1
    top_sql = "".join(out)
    m = _SQL_WHERE_CLAUSE_RE.search(top_sql)
    return m.group(1) if m else ""


def _found_candidate_pairs(found: list) -> list[tuple[str, object]]:
    pairs: list[tuple[str, object]] = []
    for item in found or ():
        if isinstance(item, tuple) and len(item) == 2:
            ent_slug, val = item
            if ent_slug:
                pairs.append((ent_slug, val))
            pairs.append(("", val))
        else:
            pairs.append(("", item))
    return pairs


def _attach_fms_dual_month_receipt(store, note: str, vals: tuple[str, ...], *, policy_turn=None) -> str:
    bucket = getattr(store, "precomputed_date_values", None)
    if bucket is None:
        bucket = []
        store.precomputed_date_values = bucket
    for val in vals:
        if val and val not in bucket:
            bucket.append(val)
        if policy_turn is not None and val:
            note_receipt(policy_turn, "", val)
    ref = store.issue_receipt()
    return f"{note}（回执 {ref}）"


def _draft_only_request(text: str) -> bool:
    """A current-turn request to prepare a form without a persistent write."""
    return classify_write_intent(text).mode == "draft"


def _new_form_draft_request(text: str) -> bool:
    """Distinguish a new draft from editing an existing record in this turn."""
    return _draft_only_request(text) and not re.search(r"编辑|修改|已有|原值|当前值|改成|改为", text)


class YudaoDataProceduresMixin:
    """Mixin supplying API/record/SQL/skill and concurrent-read procedures for `YudaoProceduresBase`."""

    def _entity_rules(self, s, target: str, operation: str = "") -> str:
        rules_fn = (getattr(self.goal_port, "rules_index", None)
                    or getattr(getattr(self.goal_port, "data", None), "rules_index", None))
        index = rules_fn(context=s.operation) if callable(rules_fn) else self.goal_port.index(context=s.operation)
        query = (target or "").strip().casefold()
        op_filter = (operation or "").strip().casefold()
        if not query:
            return "请提供要查询的业务对象名或接口前缀。"
        scored = []
        for entity in index.entities:
            if not entity.rules:
                continue
            hay = " ".join((entity.key, entity.label, *entity.aliases)).casefold()
            if query == entity.key.casefold() or query == entity.label.casefold():
                score = 0
            elif query in hay or any(query in (r.subject or "").casefold() for r in entity.rules):
                score = 1
            else:
                continue
            scored.append((score, entity))
        if not scored and not self._writes_active(getattr(s, "operation", None)):
            if not any(e.rules for e in index.entities):
                return "当前部署未附带编译期源码规则。"
            return f"未找到与“{target}”匹配的源码规则。"
        scored.sort(key=lambda item: (item[0], item[1].key))
        lines = []
        kind_order = {"refusal": 0, "cascade": 1, "visibility": 2, "editability": 3}
        for _, entity in scored[:3]:
            rules = sorted(entity.rules, key=lambda r: (kind_order.get(r.kind, 9), r.subject, r.about))
            note = ""
            if op_filter:
                filtered = [r for r in rules if op_filter in r.about.casefold()
                            or op_filter in (r.subject or "").casefold()
                            or op_filter in r.text.casefold()]
                if filtered:
                    rules = filtered
                else:
                    note = f"（未命中操作词“{operation.strip()}”，以下展示该对象全部主要规则）"
            lines.append(f"【{entity.label}（{entity.key}）编译期源码规则】{note}")
            for rule in rules[:15]:
                subj = f" [{rule.subject}]" if rule.subject else ""
                lines.append(f"- ({rule.kind}) {rule.about}{subj}: {rule.text}")
        if self._writes_active(getattr(s, "operation", None)):
            write_lines = self._entity_compiled_write_lines(
                target,
                operation,
                matched_entities=[e.key for _, e in scored[:3]],
            )
            lines.extend(write_lines)
        if not lines:
            if not any(e.rules for e in index.entities):
                return "当前部署未附带编译期源码规则。"
            return f"未找到与“{target}”匹配的源码规则。"
        output = "\n".join(lines)
        if len(output) > 12_000:
            output = output[:11_900].rsplit("\n", 1)[0] + "\n…（其余规则已省略，请指定更具体的 target 或 operation 缩小范围）"
        return output

    def _entity_compiled_write_lines(
        self,
        target: str,
        operation: str = "",
        *,
        matched_entities: list[str] | None = None,
    ) -> list[str]:
        docs, source, ui = self._compiled_catalog_inputs()
        if not isinstance(docs, dict):
            return []
        from ..writes.convention_writes import build_yudao_write_directory, get_yudao_write_catalog
        from .domain_toolpacks import format_write_entry_line, search_write_directory

        cat = get_yudao_write_catalog(docs=docs, source=source, ui=ui)
        directory = build_yudao_write_directory(docs=docs, source=source, ui=ui)
        q = str(target or "").strip().casefold()
        matched_set = set(matched_entities or ())
        hits: list[dict] = []
        prioritized: list[dict] = []
        for entry in directory:
            ent = str(entry.get("entity") or "")
            lbl = str(entry.get("label") or "").casefold()
            rel_ents = [
                str(x).strip().strip("/").casefold()
                for x in (*(entry.get("related_entities") or ()), *(entry.get("entities") or ()))
                if str(x or "").strip()
            ]
            if q and (q == ent.casefold() or q in rel_ents):
                prioritized.append(entry)
            elif ent in matched_set or (q and (q in ent.casefold() or q in lbl or any(q in r for r in rel_ents))):
                hits.append(entry)
        hits = prioritized + [e for e in hits if e not in prioritized]
        if not hits:
            hits = search_write_directory(f"{target} {operation}".strip(), docs=docs, source=source, ui=ui, limit=4)
        if not hits:
            return []
        out = ["", "【编译写契约（API 写入优先级高于页面表单，有默认值的必填项未指明时自动补齐）】"]
        for entry in hits[:6]:
            out.append(format_write_entry_line(entry))
            ent = str(entry.get("entity") or "")
            kind = str(entry.get("kind") or "")
            if kind == "compiled_create" and ent in cat["creates"]:
                spec = cat["creates"][ent]
                if spec.defaults:
                    d_parts = [f"{d.field}={d.display or d.value or '当前账号'}" for d in spec.defaults[:10]]
                    out.append("  默认自动补齐（用户未指明可省略，自动标「（页面默认值）」上批准卡）: " + "、".join(d_parts))
                opt_names = [f"{f.name}({f.label})" if f.label else f.name for f in spec.fields if not f.required and f.name not in spec.server_computed_fields]
                if opt_names:
                    out.append("  选填字段: " + "、".join(opt_names[:16]))
            elif kind == "compiled_aggregate_update" and ent in cat["aggregates"]:
                spec = cat["aggregates"][ent]
                p_fields = [f"{f.name}({f.label})" if f.label else f.name for f in spec.fields if f.name not in spec.server_computed_fields]
                out.append("  主表 changes 可改字段: " + ("、".join(p_fields[:16]) or "无"))
                for col in spec.collections:
                    c_fields = [f"{f.name}({f.label})" if f.label else f.name for f in col.fields[:16]]
                    out.append(f"  子表 line_changes[collection='{col.name}'] ({col.label}): " + "、".join(c_fields))
        return out

    def _find_record(self, s, name: str, kind: str = "", *,
                     answer_targets: list[AnswerTarget] | None = None,
                     found_values: list | None = None,
                     preview_commits: list | None = None,
                     hub_options_out: list[dict[str, str]] | None = None) -> str:
        """Where the application has a record of this name, through the goal port."""
        ctx = self._ctx()
        if not name:
            return "请给出要找的名称。"
        scope_notes = []
        try:
            with s.measure("business"):
                context = s.operation
                index = getattr(self.goal_port, "outline_index", self.goal_port.index)(context=context)
                among = _of_kind(index, kind)
                diagnostic = getattr(self.goal_port, "records_named_diagnostics", None)
                if diagnostic:
                    hits, failures = diagnostic(name, context=context, entities=among)
                else:
                    hits = self.goal_port.records_named(name, context=context, entities=among)
                    failures = ()
                if (
                    hits
                    and among
                    and not _kind_grounded_in_requests(
                        kind, ctx.current_request or "", ctx.earlier_requests or ()
                    )
                ):
                    if diagnostic:
                        extra_hits, extra_failures = diagnostic(name, context=context, entities=None)
                    else:
                        extra_hits = self.goal_port.records_named(name, context=context, entities=None)
                        extra_failures = ()
                    seen_hit_ents = {ent for ent, _ in hits}
                    hits = tuple(hits) + tuple((ent, recs) for ent, recs in extra_hits if ent not in seen_hit_ents)
                    failures = tuple(failures) + tuple(extra_failures)
                hits = hits[:12]
                scope_notes.extend(f"{entity} 的列表读取" + ("被应用明确拒绝" if denied else "未完成")
                                   for entity, denied, _read_failed in failures)
                near, lists = [], []
                if not hits:
                    for entity in among or tuple(dict.fromkeys(p.entity for p in index.pages if p.entity)):
                        try:
                            candidates = self.knowledge.outside_actor_scope_records(entity, name)
                        except DataRefused as exc:
                            scope_notes.append(f"{entity} 的普通列表读取被应用拒绝" if exc.permission_denied
                                               else f"{entity} 的普通列表读取未完成")
                            continue
                        readable = []
                        for rid, display in candidates:
                            try:
                                row = self.knowledge.client.get("crm/customer/get", id=rid)
                            except DataRefused as exc:
                                scope_notes.append(f"{entity} 的“{display}”（编号 {rid}）详情读取"
                                                   + ("被应用明确拒绝" if exc.permission_denied else "未完成"))
                                continue
                            if isinstance(row, dict) and str(row.get("id")) == rid:
                                readable.append((rid, display, f"/crm/customer/detail/{rid}"))
                            else:
                                scope_notes.append(f"{entity} 的“{display}”（编号 {rid}）详情结果无法核实")
                        if readable:
                            hits += ((entity, tuple(readable)),)
                if not hits and among:
                    for part in _name_parts(name):
                        near += self.goal_port.records_named(part, context=context, entities=among)
                    for entity in among[:3]:
                        try:
                            if preview_commits is not None:
                                preview, preview_prepared = self.knowledge._prepare_list_preview(entity)
                                if preview_prepared is not None:
                                    preview_commits.append(preview_prepared)
                                    if "error" in preview_prepared:
                                        raise preview_prepared["error"]
                            else:
                                preview = self.knowledge.list_preview(entity)
                        except DataRefused as exc:
                            scope_notes.append(f"{entity} 的列表预览" +
                                               ("被应用明确拒绝" if exc.permission_denied else "未完成"))
                            continue
                        if preview:
                            lists.append((entity, preview))
        except DataRefused as exc:
            if exc.permission_denied or exc.read_failed:
                raise
            return f"查找失败：{redacted(str(exc)[:160], self.knowledge.handoffs)}"
        labels = {e.key: e.label for e in index.entities}
        pages = {}
        for page in index.pages:
            if page.entity:
                pages.setdefault(page.entity, page.breadcrumb or page.label)
        if not hits and among and len(name.strip()) >= 2 and not re.fullmatch(r"(?:[A-Z]{2,10})?[0-9]{4,}", name.strip()):
            if diagnostic:
                global_hits, global_failures = diagnostic(name, context=context, entities=None)
            else:
                global_hits = self.goal_port.records_named(name, context=context, entities=None)
                global_failures = ()
            global_hits = global_hits[:12]
            if global_hits:
                hits = global_hits
                scope_notes.extend(
                    f"{entity} 的列表读取" + ("被应用明确拒绝" if denied else "未完成")
                    for entity, denied, _read_failed in global_failures
                )
                global_fallback_kind = kind
            else:
                global_fallback_kind = ""
        else:
            global_fallback_kind = ""
        skipped_req_note = ""
        if not hits:
            skipped_fn = getattr(getattr(self.goal_port, "data", None), "unsearchable_required_entities", None)
            if callable(skipped_fn):
                shown_ents = among or tuple(dict.fromkeys(p.entity for p in index.pages if p.entity))
                skipped = skipped_fn(shown_ents)
                if skipped:
                    skipped_summary = "、".join(
                        f"{ent}（缺必填参数 {', '.join(reqs)}）"
                        for ent, reqs in skipped[:6]
                    )
                    extra = f"等共 {len(skipped)} 个模块" if len(skipped) > 6 else ""
                    skipped_req_note = f"\n未纳入全局名称查找的带必填上下文模块：{skipped_summary}{extra}。"
        if not hits and among:
            if scope_notes:
                return redacted("；".join(scope_notes) + "。不能凭负责范围列表的空结果判断详情权限或记录状态。" + skipped_req_note,
                                self.knowledge.handoffs)
            where = "、".join(labels.get(e, e) for e in among)
            parts = "”“".join(_name_parts(name))
            looked = f"按名称“{name}”" + (f"和它的一部分（“{parts}”）" if parts else "")
            told = [f"在名称里有“{kind}”的模块（{where}）及全局模块里，{looked}查列表，都没有名称是或包含“{name}”的记录。"]
            if near:
                names = sorted({display for _entity, records in near for _rid, display, _address in records})[:8]
                told += ["按名称的一部分查到的记录，名称与用户说的不同，不是它：", fenced("、".join(names))]
            for entity, text in lists:
                told += [f"{labels.get(entity, entity)} 的列表第一页（看现有的名称用；不用再读）：", text[:2500]]
            if _new_form_draft_request(ctx.current_request):
                told.append("这是已有记录的查找结果，不是新增草稿的可行性判断。用户本轮要先填新资料；"
                            "不要因为没有同名旧记录而拒绝。现在打开对应页面的新增表单，填入用户给出的值并交接提交。")
            else:
                told.append("以上只核对了名称，不证明原生ID或业务编号不存在；编号需用已发布接口的对应参数读取。"
                            "这些已查模块及全局索引模块均没有该名称（cannot），不要再缩短名称或换 kind 重查。")
            if skipped_req_note:
                told.append(skipped_req_note.strip())
            return redacted("\n".join(told), self.knowledge.handoffs)
        if not hits:
            if scope_notes:
                return redacted("；".join(scope_notes) + "。记录的详情状态尚未全部核实。" + skipped_req_note,
                                self.knowledge.handoffs)
            if _new_form_draft_request(ctx.current_request):
                return ("这是已有记录的查找结果；用户本轮要先填新资料，不应因为查不到旧记录而拒绝。"
                        "现在打开对应页面的新增表单，填入用户给出的值并交接提交。")
            return redacted(f"索引已涵盖的模块里，没有名称是（或以它开头的）“{name}”的记录。"
                    "这不是全部应用模块的不存在证明，也未核对原生ID或业务编号；不要缩短名称反复做全局查找。"
                    "下面只是按文字检索的接口候选，不是记录事实。用户给的是确切名称时，选最贴合对象的模块按名称查一次，"
                    "该模块成功完整读取且无匹配后，立即 cannot 并说明查过的范围，不要再换关键词重查、读无条件列表或打开列表来确认。不存在的记录无需打开页面；不要穷举其它模块或点击不同名称的记录。"
                    + skipped_req_note + "\n"
                    + self.knowledge.search_api(name), self.knowledge.handoffs)
        from .page_module_context import prioritize_find_record_hits

        hits, primary_hits, module_banner, hub_options = prioritize_find_record_hits(
            hits,
            name=name,
            obs_or_route=getattr(s, "obs", None),
            prompt=ctx.current_request or "",
            earlier_requests=ctx.earlier_requests or (),
            turn_targets=getattr(self.knowledge, "turn_targets", None),
            labels=labels,
        )
        if hub_options_out is not None and hub_options:
            hub_options_out.extend(hub_options[:4])
        told, lists, several = [], [], False
        for entity, records in hits:
            if found_values is not None:
                slug = str(entity or "").strip("/")
                found_values += [(slug, value) for rid, display, _address in records
                                 for value in (rid, display) if value]
            page = pages.get(entity, "")
            path = self.knowledge.page_path(page) if page else ""
            status_hint = ""
            codes = self.knowledge._names(f"{entity.strip('/')}/page") or self.knowledge._names(f"{entity.strip('/')}/list")
            for skey in ("status", "state", "auditStatus", "bizType", "type"):
                smap = codes.get(skey)
                if isinstance(smap, dict) and smap:
                    labels_list = list(dict.fromkeys(str(v) for v in smap.values() if v))[:8]
                    if labels_list:
                        status_hint = f"；{skey}字典：{'/'.join(labels_list)}"
                        break
            head = f"{labels.get(entity, entity)}（{entity}；页面：{page or '无'}{' ' + path if path else ''}{status_hint}）"
            if len(records) == 1:
                rid, display, address = records[0]
                told.append(f"{head}：{display}（编号 {rid}）" + (f"；这条记录的详情页 {address}" if _record_page(address, rid, path) else ""))
            else:
                several = True
                told.append(f"{head}：有 {len(records)} 条可能是它（同名或名称相近）：")
                told += [f"    {display}（编号 {rid}" + (f"；详情页 {address}" if _record_page(address, rid, path) else "") + "）"
                         for rid, display, address in records]
            api = self.knowledge.list_api(entity)
            if api and api not in lists:
                lists.append(api)
        intro = (
            f"在名称包含“{global_fallback_kind}”的模块中未找到“{name}”，已自动扩大为全局检索并在以下模块命中（模块；页面：记录名称）："
            if global_fallback_kind else
            "找到的记录（模块；页面：记录名称）："
        )
        out = ([module_banner] if module_banner else []) + [intro, fenced(redacted("\n".join(told), self.knowledge.handoffs))]
        if hub_options:
            opt_preview = "；".join(o["label"] for o in hub_options[:4])
            out.append(f"可供 need_input 点选的跨模块候选（2~4项）：{opt_preview}")
        if several:
            out.append(
                "同一个模块里有几条可能是它：用户要的是其中一条时，不要自己挑，用 need_input"
                "（调用 finish(status='need_input', answer=..., options=[...])，在 options 提供 2 到 4 个候选"
                " {id, label, prompt}，标明名称和编号）让用户选。"
            )
        if lists:
            out += ["这些模块的列表接口：", *("    " + api.replace("\n", "\n    ") for api in lists)]
        if scope_notes:
            out.append("另有未查完的模块：" + "；".join(scope_notes))
        target_pool = primary_hits if (primary_hits and len(primary_hits) == 1 and len(primary_hits[0][1]) == 1) else (
            hits if (len(hits) == 1 and len(hits[0][1]) == 1) else ()
        )
        if answer_targets is not None and target_pool:
            entity, records = target_pool[0]
            rid, display, address = records[0]
            page = pages.get(entity, "")
            list_path = self.knowledge.page_path(page) if page else ""
            data = getattr(self.goal_port, "data", None)
            if data is not None and _record_page(address, rid, list_path):
                try:
                    bound = self._bound_reads(data, s.operation, s.page.checkpoint)
                    row = bound.read(entity, rid, ())
                    current_address = bound.record_address(entity, rid)
                    if (row.id == rid and row.display and row.display in display
                            and _record_page(current_address, rid, list_path)):
                        answer_targets.append(AnswerTarget("record", current_address, display, f"{entity}:{rid}"))
                except (DataRefused, BusinessToolPermissionError, BusinessToolUnavailableError, ValueError):
                    pass
        return "\n".join(out)

    def verification_messages(self, prompt, answer, turn, obs, history):
        ctx = self._ctx()
        said = re.sub(r"[\s,，。.：:]", "", " ".join(history))
        stray = [f"{label}←{value}" for label, value in turn["touched"]
                 if value and re.sub(r"[\s,，。.：:]", "", value) not in said]
        list_path = _own_list_path(getattr(self, "goal_port", None), obs)
        read, query = _own_list_facts(obs, list_path)
        state = {
            "path": urlsplit(obs.url).path, "title": obs.title,
            "selected": list(obs.selected_controls),
            "list": ({k: read[k] for k in ("page", "page_size", "rows", "total")} if read is not None else None),
            "applied_query": query, "form": _fields(obs),
            "form_lines": {f"第{row}行": cells for row, cells in sorted(_lines(obs).items())},
            "highlighted": turn["marked"], "messages": list(obs.messages[:4]),
            "page_text": page_text(obs, handoffs=self.knowledge.handoffs, list_path=list_path)[-2500:],
        }
        content = ("用户本轮原话：" + prompt
                   + ("\n此前各轮原话：" + " / ".join(history[:-1]) if len(history) > 1 else "")
                   + "\n助手答复：" + answer
                   + "\n助手本轮的操作轨迹：\n" + ("\n".join(turn["trace"][-14:]) or "无")
                   + "\n助手本轮填写/选择过的控件（程序记录，按先后）："
                   + ("；".join(f"{label}←{value or '(清空)'}" for label, value in turn["touched"][-20:]) or "无")
                   + "\n助手本轮读过的接口：" + ("\n".join(f"call_api({a}) → {r}" for a, r in turn["reads"][-4:]) or "无")
                   + ("\n本轮已由用户批准、程序执行并回读核对的写入（程序记录）：\n"
                      + ("\n".join(turn["written"]) or "无") if turn.get("writes") is not None else "")
                   + ("\n程序检出：助手填入的这些值没有原样出现在用户原话里：" + "；".join(stray)
                      + "。逐个判断：是用户要求的另一种写法（如日期补全年份、名称补全全称）或应用自动联动（合计、天数、自动带出的关联）就不算问题；是助手自己编的值就算问题，要求恢复原值。"
                      if stray else "")
                   + "\n页面真实状态：" + json.dumps(state, ensure_ascii=False)[:7000])
        policy = VERIFY_SYSTEM
        if turn.get("writes") is not None:
            policy = policy.replace("\n只输出一个 JSON", VERIFY_WRITES + "\n只输出一个 JSON", 1)
        elif isinstance(ctx.write_intent, WriteIntent) and ctx.write_intent.mode == "save":
            policy += ("\n本轮没有持久写入工具。办理请求可以降级为交接：须定位用户指定的确切记录，"
                       "标出相应业务控件，并明确尚未实际办理。只打开列表、给手工建议或标出不相干控件，"
                       "都不算完成交接；不得要求执行已被禁用的写入。")
        return [{"role": "system", "content": policy}, {"role": "user", "content": content}]

    def _maybe_fms_dual_month_note(
        self,
        context,
        trigger_text: str = "",
        *,
        policy_turn=None,
    ) -> str:
        table_ctx = self._ctx().turn_tables
        if table_ctx is None:
            return ""
        store, today, _zone = table_ctx
        if getattr(store, "fms_dual_month_done", False):
            return ""
        obs = getattr(context, "obs", None)
        obs_path = urlsplit(getattr(obs, "url", "") or "").path if obs is not None else ""
        if not (
            obs_path.startswith("/fms")
            or "/admin-api/fms/" in trigger_text
            or _FMS_DUAL_MONTH_TRIGGER.search(trigger_text or "")
        ):
            return ""
        store.fms_dual_month_done = True
        note, vals = self.knowledge.fms_dual_month_context(today)
        if not note:
            return ""
        return _attach_fms_dual_month_receipt(store, note, vals, policy_turn=policy_turn)

    def _combined_request_text(self) -> str:
        ctx = self._ctx()
        return "\n".join(
            p for p in (getattr(ctx, "current_request", ""), *(getattr(ctx, "earlier_requests", ()) or ())) if p
        )

    def _post_call_api_guard_notes(
        self,
        context,
        called_path: str,
        params: dict,
        *,
        policy_turn: MutableMapping[str, Any] | None = None,
    ) -> str:
        notes: list[str] = []
        last_read = getattr(getattr(self, "knowledge", None), "last_read", None)
        last_count = last_read.get("count") if isinstance(last_read, dict) else None
        obs = getattr(context, "obs", None)
        page_read = getattr(obs, "page_read", None) if obs is not None else None
        page_query = getattr(obs, "page_query", None) if obs is not None else None
        api_norm = _normalized_query_filters(params)
        same_page_path = (
            isinstance(page_read, dict)
            and isinstance(page_query, dict)
            and _norm_api_path(page_read.get("path")) == called_path
            and _norm_api_path(page_query.get("path")) == called_path
        )
        pq_norm = _normalized_query_filters(page_query.get("parameters")) if same_page_path else {}
        if (
            last_count == 0
            and same_page_path
            and isinstance(page_read.get("total"), int)
            and page_read["total"] > 0
            and pq_norm
            and api_norm != pq_norm
        ):
            pq_filters = {
                k: v for k, v in (page_query.get("parameters") or {}).items()
                if k not in {"pageNo", "pageSize"} and v not in (None, "")
            }
            api_filters = {
                k: v for k, v in (params or {}).items()
                if k not in {"pageNo", "pageSize"} and v not in (None, "")
            }
            if isinstance(policy_turn, MutableMapping):
                policy_turn["page_vs_empty_api_conflict"] = {
                    "path": called_path,
                    "page_total": page_read["total"],
                    "page_params": dict(pq_filters),
                    "api_params": dict(api_filters),
                }
            notes.append(
                f"【页面已生效筛选提示】当前页面接口 {called_path} 已带筛选条件"
                f"（{json.dumps(pq_filters, ensure_ascii=False)}）返回 total={page_read['total']} 条，"
                f"但本次 call_api 传参 {json.dumps(api_filters, ensure_ascii=False)} 返回 0 条；"
                "请核对页面已生效参数或以页面筛选结果为准，切勿直接报 0 条。"
            )
        elif (
            isinstance(policy_turn, MutableMapping)
            and (policy_turn.get("page_vs_empty_api_conflict") or {}).get("path") == called_path
            and ((isinstance(last_count, int) and last_count > 0) or (pq_norm and api_norm == pq_norm))
        ):
            policy_turn.pop("page_vs_empty_api_conflict", None)

        bad_pcols = [
            k for k, v in (params or {}).items()
            if isinstance(k, str) and _VALIDITY_COL_RE.search(k) and v not in (None, "", [], ())
        ]
        combined_req = self._combined_request_text()
        if bad_pcols and not _VALIDITY_PROMPT_CUE_RE.search(combined_req):
            if isinstance(policy_turn, MutableMapping):
                policy_turn["unrequested_validity_filter"] = (bad_pcols[0], called_path)
            notes.append(
                f"【隐式条件警示】用户未提及有效期、过期或时间限制，但本次查询附加了参数 {', '.join(bad_pcols)}；"
                "请去掉该未请求过滤条件重查，以免遗漏记录。"
            )
        elif isinstance(policy_turn, MutableMapping):
            prev_val = policy_turn.get("unrequested_validity_filter")
            if isinstance(prev_val, tuple) and len(prev_val) >= 2 and prev_val[1] == called_path:
                policy_turn.pop("unrequested_validity_filter", None)
        return "\n".join(notes)

    def _post_sql_guard_notes(
        self,
        store,
        query_sql: str,
        data: dict,
        *,
        policy_turn: MutableMapping[str, Any] | None = None,
    ) -> str:
        notes: list[str] = []
        clean_sql = _strip_comments(query_sql or "")
        qref = str(data.get("table_ref") or "")
        if isinstance(policy_turn, MutableMapping) and qref and clean_sql:
            policy_turn.setdefault("_sql_statements", []).append((qref, clean_sql))
        tables = getattr(store, "tables", None) or {}
        ref_tables = [t for t in tables if re.search(rf"\b{re.escape(t)}\b", clean_sql, re.I)]
        table_units = getattr(store, "table_units", None) or {}
        yuan_cols = sorted({
            c for t in ref_tables for c in ((table_units.get(t) or {}).get("yuan_cols") or ())
        })
        bad_yuan: list[str] = []
        for col in yuan_cols:
            div_pat = (
                rf"(?:(?:SUM|AVG|TOTAL|MAX|MIN|COALESCE|IFNULL|NULLIF|ABS|ROUND|CAST)\s*\(\s*)*"
                rf"(?:[A-Za-z_]\w*\.)?\"?{re.escape(col)}\"?"
                rf"(?:\s*\)*(?:\s*,\s*-?\d+(?:\.\d+)?|\s+AS\s+[A-Za-z]+)?)*"
                rf"\s*(?:/\s*100(?:\.0+)?\b|\*\s*0\.01\b)"
            )
            if re.search(div_pat, clean_sql, re.I):
                bad_yuan.append(col)
        if bad_yuan:
            if isinstance(policy_turn, MutableMapping):
                policy_turn["sql_misdivided_yuan"] = (qref, tuple(bad_yuan), tuple(ref_tables))
            notes.append(
                f"【单位误除警告】字段 {', '.join(bad_yuan)} 在行表中已为「元」，不得再除以 100（或乘 0.01）；"
                "请改用原值重算后再交付！"
            )
        elif isinstance(policy_turn, MutableMapping):
            prev_div = policy_turn.get("sql_misdivided_yuan")
            if (
                isinstance(prev_div, tuple)
                and len(prev_div) >= 3
                and set(prev_div[2]) & set(ref_tables)
                and any(re.search(rf"\b{re.escape(c)}\b", clean_sql, re.I) for c in prev_div[1])
            ):
                policy_turn.pop("sql_misdivided_yuan", None)

        where_clauses = _SQL_WHERE_CLAUSE_RE.findall(clean_sql)
        combined_req = self._combined_request_text()
        m_val = next((_VALIDITY_COL_RE.search(w) for w in where_clauses if _VALIDITY_COL_RE.search(w)), None)
        if m_val is not None and not _VALIDITY_PROMPT_CUE_RE.search(combined_req):
            if isinstance(policy_turn, MutableMapping):
                policy_turn["unrequested_validity_filter"] = (m_val.group(1), qref)
            notes.append(
                f"【隐式条件警示】用户未要求按有效期/过期筛选，但本次 SQL WHERE 附加了 `{m_val.group(1)}`；"
                "请去掉该未请求过滤条件重算。"
            )
        elif isinstance(policy_turn, MutableMapping):
            prev_val = policy_turn.get("unrequested_validity_filter")
            if isinstance(prev_val, tuple) and len(prev_val) >= 2 and str(prev_val[1]).startswith("q"):
                policy_turn.pop("unrequested_validity_filter", None)

        outer_where = _outer_where_text(clean_sql).strip()
        if len(ref_tables) == 1 and isinstance(policy_turn, MutableMapping):
            tname = ref_tables[0]
            has_agg = bool(_SQL_AGG_RE.search(clean_sql))
            has_extremum = bool(_SQL_EXTREMUM_RE.search(clean_sql))
            rows_out = data.get("rows") or ()
            empty_agg = (not rows_out) or (
                len(rows_out) == 1 and all(v in (0, None, "") for v in (rows_out[0] or ()))
            )
            hist = policy_turn.setdefault("sql_table_history", {}).setdefault(tname, [])
            if (
                has_extremum
                and not outer_where
                and not _OVERALL_EXTREMUM_CUE_RE.search(combined_req)
            ):
                last_agg = next(
                    ((pq, pw) for pq, pw, p_agg, _p_ext in reversed(hist) if p_agg),
                    None,
                )
                if last_agg is not None and last_agg[1]:
                    policy_turn["unfiltered_extremum_subset"] = (tname, qref, last_agg[1][:120])
                    notes.append(
                        f"【子集口径警示】本轮先在 {tname} 上带 WHERE 条件（{last_agg[1][:80]}）做了统计，"
                        "而本次极值/排序 SQL 未继承该 WHERE 条件；若用户询问的是该统计子集下的极值记录，"
                        "须带上相同的过滤条件（并注意区分已付=0与部分付款等互斥口径）！"
                    )
            elif has_extremum and outer_where:
                prev_sub = policy_turn.get("unfiltered_extremum_subset")
                if isinstance(prev_sub, tuple) and prev_sub[0] == tname:
                    policy_turn.pop("unfiltered_extremum_subset", None)
            if not (has_agg and empty_agg):
                hist.append((qref, outer_where, has_agg, has_extremum))
        if not re.search(r"\bSELECT\s+(?:\w+\.)?\*", clean_sql, re.I):
            current_req = str(getattr(self._ctx(), "current_request", "") or "")
            if current_req:
                omit_skip_cols = frozenset({
                    "id", "name", "title", "code", "no", "status", "status_label",
                    "sort", "createTime", "updateTime", "deleted", "tenantId", "creator", "updater",
                })
                table_rows = getattr(store, "table_rows", None) or {}
                omitted: list[tuple[str, str, str, str]] = []
                for tname in ref_tables:
                    info = tables.get(tname) or {}
                    col_labels = info.get("column_labels") or {}
                    rows = table_rows.get(tname) or ()
                    if not isinstance(col_labels, dict) or not rows:
                        continue
                    tpath = str(info.get("path") or tname)
                    for col_name, raw_lbl in col_labels.items():
                        if col_name in omit_skip_cols:
                            continue
                        lbl = str(raw_lbl or "").strip()
                        if len(lbl) < 2 or not re.search(r"[\u4e00-\u9fff]{2,}", lbl) or lbl not in current_req:
                            continue
                        if re.search(rf"\b{re.escape(col_name)}\b", clean_sql, re.I):
                            continue
                        if any(isinstance(r, dict) and r.get(col_name) not in (None, "", [], {}) for r in rows):
                            omitted.append((tname, tpath, col_name, lbl))
                if omitted:
                    notes.append(
                        "【漏列提示】以下已读原表包含与用户提问相关的非空字段，但本次 SQL 未选取，答复中请勿遗漏或误称无值："
                        + "；".join(f"{t}（{p}）的「{lbl}」（{col}）" for t, p, col, lbl in omitted[:6])
                    )
        return "\n".join(notes)

    def _writes_active(self, operation=None) -> bool:
        principal = getattr(operation, "principal", None)
        return bool(
            getattr(self, "writes_enabled", False)
            and (principal is None or "yudao.write" in getattr(principal, "scopes", ()))
        )

    def _compiled_catalog_inputs(self):
        loaded = getattr(self.knowledge, "_loaded_docs", None)
        docs = loaded if isinstance(loaded, dict) else None
        if docs is None:
            raw_docs = getattr(self.knowledge, "_docs", None)
            if callable(raw_docs):
                try:
                    raw_docs = raw_docs()
                except Exception:
                    raw_docs = None
            if isinstance(raw_docs, dict):
                docs = raw_docs
        data = getattr(getattr(self, "goal_port", None), "data", None)
        return docs, getattr(data, "_source", None), getattr(data, "_ui", None)

    def operation_selector_hints(self) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
        """Build cached zero-network (entity_aliases, route_to_entities) for operation selection."""
        cached = getattr(self, "_selector_hints_cache", None)
        if cached is not None:
            return cached
        entity_aliases: dict[str, list[str]] = {}
        route_to_entities: dict[str, list[str]] = {}
        data = getattr(getattr(self, "goal_port", None), "data", None)
        index = (
            (getattr(data, "_index", None) or getattr(data, "_outline_index", None))
            if data is not None
            else None
        )
        if index is not None:
            for ent in getattr(index, "entities", ()) or ():
                key = str(getattr(ent, "key", "") or "").strip().strip("/")
                if not key:
                    continue
                vals = entity_aliases.setdefault(key, [])
                for raw in (getattr(ent, "label", ""), *(getattr(ent, "aliases", ()) or ())):
                    s = str(raw or "").strip()
                    if s and s not in vals:
                        vals.append(s)
            for page in getattr(index, "pages", ()) or ():
                ent_key = str(getattr(page, "entity", "") or "").strip().strip("/")
                if not ent_key:
                    continue
                raw_route = str(getattr(page, "key", "") or "").strip()
                if raw_route.startswith("/"):
                    r_norm = raw_route.split("?", 1)[0].rstrip("/").casefold()
                    if r_norm and r_norm != "/":
                        bucket = route_to_entities.setdefault(r_norm, [])
                        if ent_key not in bucket:
                            bucket.append(ent_key)
                vals = entity_aliases.setdefault(ent_key, [])
                for raw in (getattr(page, "label", ""), *(getattr(page, "aliases", ()) or ())):
                    lbl = str(raw or "").strip()
                    if lbl and lbl not in vals:
                        vals.append(lbl)
        result = (
            {k: tuple(v) for k, v in entity_aliases.items()},
            {k: tuple(v) for k, v in route_to_entities.items()},
        )
        if entity_aliases or route_to_entities:
            self._selector_hints_cache = result
        return result

    @staticmethod
    def write_domain_contracts(domain_ids: tuple[str, ...], turn: dict) -> str:
        from .domain_toolpacks import format_domain_write_notes

        return format_domain_write_notes(domain_ids, turn)

    @staticmethod
    def _entity_from_api_path(path: str) -> str:
        clean = str(path or "").strip().split("?", 1)[0]
        if clean.startswith("/admin-api/"):
            clean = clean[len("/admin-api/"):]
        parts = [p for p in clean.strip("/").split("/") if p]
        if len(parts) < 2:
            return ""
        return "/".join(parts[:-1])

    def resolve_unknown_skill(self, skill_name: str, s, turn: dict) -> str | None:
        """Activate matching business domain & write directory entries on fuzzy domain skill loads."""
        if not self._writes_active(getattr(s, "operation", None)):
            return None
        from .domain_toolpacks import (
            format_domain_contract,
            format_write_entry_line,
            resolve_yudao_domain_fuzzy,
            search_write_directory,
        )

        pack = resolve_yudao_domain_fuzzy(skill_name)
        docs, source, ui = self._compiled_catalog_inputs()
        hits = search_write_directory(skill_name, docs=docs, source=source, ui=ui, limit=5)
        if pack is None and not hits:
            return None
        lines: list[str] = []
        if pack is not None:
            for holder in (turn, self._ctx().executor_turn):
                if isinstance(holder, MutableMapping):
                    pinned = holder.setdefault("pinned_domains", [])
                    if pack.domain_id not in pinned:
                        pinned.append(pack.domain_id)
            lines.append(
                f"「{skill_name}」不是单个专用 Skill；已为你自动激活业务域【{pack.label}】，请直接调用常驻工具 "
                "create_record / update_record / toggle_record_status / assign_record_relations 或专用操作 propose_operation："
            )
            lines.append(
                format_domain_contract(
                    pack,
                    writes_enabled=True,
                    prompt=self._ctx().current_request or "",
                    docs=docs,
                    source=source,
                    ui=ui,
                )
            )
        else:
            lines.append(f"「{skill_name}」对应已编译写契约如下，请直接调用对应写入工具：")
        for entry in hits:
            lines.append(format_write_entry_line(entry))
        return "\n".join(lines)

    def prepare(self, prompt, context):
        bound = self._bound_reads(self.goal_port.data, context.operation, context.page.checkpoint)
        fms_note = ""
        conventions_note = ""
        obs = getattr(context, "obs", None)
        obs_url = str(getattr(obs, "url", "") or "")
        split_url = urlsplit(obs_url) if obs_url else None
        active_route = ""
        if split_url is not None:
            active_route = split_url.path or ""
            if active_route in {"", "/"} and split_url.fragment.startswith("/"):
                active_route = split_url.fragment.split("?", 1)[0]
        if active_route in {"", "/"}:
            active_route = str(getattr(obs, "page_route", "") or active_route)
        policy_turn = self._ctx().executor_turn
        client = getattr(getattr(self, "knowledge", None), "client", None)
        data_obj = getattr(getattr(self, "goal_port", None), "data", None)
        data_client = getattr(data_obj, "_client", None)
        with contextlib.ExitStack() as stack:
            if client is not None and hasattr(client, "read_window"):
                stack.enter_context(client.read_window(bound._check))
            if data_client is not None and data_client is not client and hasattr(data_client, "read_window"):
                stack.enter_context(data_client.read_window(bound._check))
            self.knowledge._load()
            if isinstance(self.knowledge, ActorKnowledge):
                suggested = self.knowledge.suggest(prompt, page_route=active_route)
            else:
                suggested = self.knowledge.suggest(prompt)
            fms_note = self._maybe_fms_dual_month_note(
                context,
                f"{prompt}\n{suggested}",
                policy_turn=policy_turn,
            )
            conventions = tuple(getattr(self, "conventions", ()) or ())
            if conventions:
                from ..conventions.resolver import resolve_turn_conventions

                try:
                    resolution = resolve_turn_conventions(
                        conventions,
                        prompt=prompt,
                        goal_data=data_obj,
                        knowledge=self.knowledge,
                        active_route=active_route,
                    )
                except DataRefused:
                    resolution = None
                active_conventions = resolution.active if resolution is not None else conventions
                conventions_note = conventions_text(active_conventions).strip()
                if isinstance(policy_turn, MutableMapping):
                    policy_turn["conventions_resolution"] = {
                        "source": resolution.source if resolution is not None else "fallback",
                        "target_entities": list(resolution.target_entities) if resolution is not None else [],
                        "target_routes": list(resolution.target_routes) if resolution is not None else [],
                        "active": [list(getattr(c, "terms", ())) for c in active_conventions],
                        "suppressed": [
                            {
                                "terms": list(getattr(item.convention, "terms", ())),
                                "matched_words": list(item.matched_words),
                                "target_entities": list(item.target_entities),
                                "target_routes": list(item.target_routes),
                            }
                            for item in (resolution.suppressed if resolution is not None else ())
                        ],
                    }
        dates = _precomputed_dates(prompt, self._ctx().turn_tables)
        table_ctx = self._ctx().turn_tables
        policy_turn = self._ctx().executor_turn
        if table_ctx is not None and isinstance(policy_turn, MutableMapping):
            pre_vals = getattr(table_ctx[0], "precomputed_date_values", ()) or ()
            if pre_vals:
                from web_operation_agent.execution.value_source import note_receipt
                for val in pre_vals:
                    note_receipt(policy_turn, "", val)
                policy_turn["_seeded_precomputed_dates"] = True
        domain_note = ""
        if getattr(self, "enable_domain_packs", False):
            from .domain_toolpacks import active_domain_contract_block
            obs = getattr(context, "obs", None)
            obs_url = str(getattr(obs, "url", "") or "")
            policy_turn = self._ctx().executor_turn
            pinned = tuple((policy_turn or {}).get("pinned_domains") or ())
            writes_on = self._writes_active(getattr(context, "operation", None))
            docs, source, ui = self._compiled_catalog_inputs()
            domain_note = active_domain_contract_block(
                page_url=obs_url,
                prompt=prompt,
                pinned_domains=pinned,
                writes_enabled=writes_on,
                docs=docs,
                source=source,
                ui=ui,
            )
        ordinal_note = ""
        binding = getattr(self._ctx(), "ordinal_binding", None)
        if binding is not None and getattr(binding, "status", "") == "bound" and binding.item is not None:
            item = binding.item
            delivered = binding.delivered_list
            total_in_list = len(delivered.items) if delivered is not None else binding.resolved_position
            id_part = f"（ID={item.record_id}）" if item.record_id else ""
            src_part = f"，来源 {delivered.source_path}" if delivered and delivered.source_path else ""
            ordinal_note = (
                f"[程序序号绑定] 用户所指「{binding.reference.raw_phrase}」已由程序锁定为"
                f"最近交付列表（共 {total_in_list} 行{src_part}）第 {binding.resolved_position} 行："
                f"{item.display}{id_part}。读详情、打开页面或提出写入提案时，必须严格针对该绑定记录；"
                "不得擅自改换为列表中的其它行。"
            )
            if isinstance(policy_turn, MutableMapping):
                note_candidates(policy_turn, [(binding.delivered_list.entity if binding.delivered_list else "", v) for v in (item.display, item.record_id, *item.aliases) if v])
        for extra in (ordinal_note, dates, fms_note, domain_note, conventions_note):
            if extra:
                suggested = (suggested + "\n\n" + extra) if suggested else extra
        return suggested

    def execute(self, name, arguments, context):
        turn = {"reads": [], "marked": "", "trace": [], "touched": []}
        context.page.checkpoint()
        if name in {"search_menu", "search_api", "entity_rules", "find_record", "call_api"}:
            bound = self._bound_reads(self.goal_port.data, context.operation, context.page.checkpoint)
            with self.knowledge.client.read_window(bound._check):
                result = self._tool(context, name, arguments, turn)
        else:
            result = self._tool(context, name, arguments, turn)
        context.page.checkpoint()
        return replace(result, entered=tuple(turn["touched"]), trace=tuple(turn["trace"]),
                       read_summary=turn["reads"][-1] if turn["reads"] else None, marked=turn["marked"])

    @contextlib.contextmanager
    def _worker_read_scope(self, operation):
        client = getattr(getattr(self, "knowledge", None), "client", None)
        data = getattr(getattr(self, "goal_port", None), "data", None)
        data_client = getattr(data, "_client", None)
        actor_client = data_client or client
        with contextlib.ExitStack() as stack:
            if actor_client is not None and hasattr(actor_client, "read_generation"):
                seed_scope = getattr(self._ctx(), "actor_reads", None)
                stack.enter_context(bound_data_reads.turn_actor_reads(actor_client, seed_scope=seed_scope))
            if (operation is not None and data is not None and data_client is not None
                    and hasattr(data_client, "read_generation")):
                def checkpoint():
                    operation.require_live(application_id="yudao", required_scope="yudao.read")

                bound = bound_data_reads.BoundDataReads(data, operation, checkpoint)
                if hasattr(data_client, "read_window"):
                    stack.enter_context(data_client.read_window(bound._check))
                if client is not None and client is not data_client and hasattr(client, "read_window"):
                    stack.enter_context(client.read_window(bound._check))
            yield

    def prepare_read(self, name: str, arguments: dict, *, observation=None, operation=None):
        """Pure-read worker preparation; never mutates `TurnTables`, `ActorKnowledge`, or `SlimTurnContext`."""
        if name == "load_domain_guide":
            from ..rules.skill_packages import domain_playbooks
            domain = str(arguments.get("domain") or "").strip()
            return {"domain": domain, "guide": domain_playbooks().get(domain)}
        with self._worker_read_scope(operation):
            if name == "search_api":
                from .page_module_context import extract_clean_route

                _docs, cat_src, cat_ui = self._compiled_catalog_inputs()
                if isinstance(self.knowledge, ActorKnowledge):
                    api_txt = self.knowledge.search_api(
                        arguments["keyword"],
                        include_writes=self._writes_active(operation),
                        source=cat_src,
                        ui=cat_ui,
                        page_route=extract_clean_route(observation),
                        prompt=self._ctx().current_request or "",
                    )
                else:
                    api_txt = self.knowledge.search_api(
                        arguments["keyword"],
                        include_writes=self._writes_active(operation),
                        source=cat_src,
                        ui=cat_ui,
                    )
                return {
                    "keyword": arguments["keyword"],
                    "text": api_txt,
                }
            if name == "entity_rules":
                return {
                    "target": arguments["target"],
                    "text": self._entity_rules(
                        SimpleNamespace(operation=operation, obs=observation),
                        arguments["target"],
                        arguments.get("operation", ""),
                    ),
                }
            if name == "find_record":
                targets: list[AnswerTarget] = []
                found: list = []
                preview_commits: list = []
                hub_options: list[dict[str, str]] = []

                def checkpoint():
                    if operation is not None:
                        operation.require_live(application_id="yudao", required_scope="yudao.read")

                worker_state = SimpleNamespace(
                    operation=operation,
                    obs=observation,
                    measure=lambda _name: contextlib.nullcontext(),
                    page=SimpleNamespace(checkpoint=checkpoint),
                )
                effective_name, ord_override = self._find_record_ordinal_override(arguments["name"].strip())
                try:
                    text = self._find_record(
                        worker_state,
                        effective_name,
                        arguments.get("kind", "").strip(),
                        answer_targets=targets,
                        found_values=found,
                        preview_commits=preview_commits,
                        hub_options_out=hub_options,
                    )
                except QueryParametersError as exc:
                    return {"error": exc, "preview_commits": preview_commits}
                if ord_override is not None:
                    text = (
                        f"[程序序号绑定已纠正查找目标] 已将“{ord_override['model_target']}”纠正为"
                        f"第 {ord_override['bound_position']} 行「{ord_override['bound_display']}」。\n{text}"
                    )
                return {
                    "text": text,
                    "targets": targets,
                    "found": found,
                    "preview_commits": preview_commits,
                    "ord_override": ord_override,
                    "hub_options": hub_options,
                }
            if name == "call_api":
                params = json.loads(arguments.get("params", "{}"))
                if not isinstance(params, dict):
                    raise ValueError("query parameters must be an object")
                called_path = "/admin-api/" + arguments["path"].removeprefix("/admin-api/").lstrip("/")
                params, removed_sort, ord_override = self._prepare_call_api_order_and_ordinal(called_path, params)
                use_table_sink = self._ctx().turn_tables is not None
                actor_digest = (
                    operation.principal.actor_authority_digest
                    if "summary" in arguments and operation is not None
                    else ""
                )
                api_prepared = self.knowledge._prepare_call_api(
                    arguments["path"],
                    params,
                    arguments.get("fields", ()),
                    use_row_sink=use_table_sink,
                    row_offset=arguments.get("row_offset", 0),
                    allow_user_writing_gets=True,
                    allow_cluster_probe=True,
                    current_request=self._ctx().current_request,
                    **({"summary": arguments["summary"]} if "summary" in arguments else {}),
                    **({"actor_digest": actor_digest} if "summary" in arguments else {}),
                )
                fms_prepared = None
                table_ctx = self._ctx().turn_tables
                if (called_path.startswith("/admin-api/fms/") and table_ctx is not None
                        and not getattr(table_ctx[0], "fms_dual_month_done", False)):
                    fms_prepared = self.knowledge.fms_dual_month_context(table_ctx[1])
                return {
                    "called_path": called_path,
                    "params": params,
                    "api": api_prepared,
                    "fms_prepared": fms_prepared,
                    "removed_sort": removed_sort,
                    "ord_override": ord_override,
                }
        raise ValueError(f"unsupported concurrent read tool: {name}")

    def commit_read(self, name: str, prepared: dict, arguments: dict, context) -> LoopToolResult:
        """Main-thread sequential commit for a prepared pure-read result."""
        ctx = self._ctx()
        policy_turn = ctx.executor_turn
        table_context = ctx.turn_tables
        said = {
            key: value for key, value in arguments.items()
            if isinstance(value, (str, int, float)) and not isinstance(value, bool)
        }
        if name == "search_api":
            self._note(context, stage="search", what="source", term=prepared["keyword"], tool=name, arguments=said)
            return LoopToolResult(prepared["text"])
        if name == "entity_rules":
            self._note(context, stage="search", what="rules", term=prepared["target"], tool=name, arguments=said)
            return LoopToolResult(prepared["text"], kind="read")
        if name == "find_record":
            self._note(context, stage="search", what="record", term=arguments["name"], tool=name, arguments=said)
            if prepared.get("ord_override") is not None and hasattr(context, "audit"):
                context.audit("list_ordinal_override", stage="find_record", **prepared["ord_override"])
            for preview_prepared in prepared.get("preview_commits", ()):
                try:
                    self.knowledge._commit_call_api(preview_prepared)
                except DataRefused:
                    pass
            if "error" in prepared:
                exc = prepared["error"]
                return LoopToolResult(
                    "查找未完成：" + str(exc) + "。用 search_api 核对接口，再用 call_api 读取。",
                    kind="read", state="refused", error_code="invalid_arguments",
                )
            hub_opts = prepared.get("hub_options") or ()
            if policy_turn is not None:
                note_candidates(policy_turn, _found_candidate_pairs(prepared["found"]))
                if hub_opts:
                    policy_turn["pending_tool_input_options"] = [dict(opt) for opt in hub_opts]
            disc_ents = tuple(dict.fromkeys(
                str(ent or "").strip("/") for ent, _val in (prepared.get("found") or ())
                if str(ent or "").strip("/")
            ))[:16]
            return LoopToolResult(
                prepared["text"],
                kind="read",
                answer_targets=tuple(prepared["targets"]),
                discovered_entities=disc_ents,
            )
        if name == "call_api":
            know = self.knowledge
            called_path = prepared["called_path"]
            params = prepared["params"]
            removed_sort = prepared.get("removed_sort") or []
            ord_override = prepared.get("ord_override")
            if removed_sort and hasattr(context, "audit"):
                context.audit("list_order_enforced", stage="call_api_strip_sort", path=called_path, removed_params=removed_sort)
            if ord_override is not None and hasattr(context, "audit"):
                context.audit("list_ordinal_override", stage="call_api", path=called_path, **ord_override)
            self._note(context, stage="tool", tool=name, arguments=said)
            for page_no in prepared["api"].get("pages_read", ()):
                self._publish_read_page(context, page_no)
            try:
                sink = table_context[0].add if table_context is not None else None
                text = know._commit_call_api(prepared["api"], row_sink=sink)
                fms_pair = prepared.get("fms_prepared")
                if fms_pair and table_context is not None and not getattr(table_context[0], "fms_dual_month_done", False):
                    table_context[0].fms_dual_month_done = True
                    fms_note_raw, fms_vals = fms_pair
                    if fms_note_raw:
                        text += "\n" + _attach_fms_dual_month_receipt(
                            table_context[0], fms_note_raw, fms_vals, policy_turn=policy_turn
                        )
                guard_note = self._post_call_api_guard_notes(
                    context, called_path, params, policy_turn=policy_turn
                )
                if guard_note:
                    text += "\n" + guard_note
            except TurnReadError as exc:
                return LoopToolResult(str(exc), kind="read", state="unverified", error_code=exc.code)
            except SummaryRefused as exc:
                return LoopToolResult("程序汇总未能核实：" + exc.detail, kind="read", state="unverified", error_code=exc.code)
            except QueryParametersError as exc:
                return LoopToolResult("未执行：" + str(exc), kind="read", state="refused", error_code="invalid_arguments")
            except DataRefused as exc:
                if not exc.permission_denied:
                    raise
                context.audit("yudao_api_read_refused", path=called_path, reason="permission_denied")
                return LoopToolResult(
                    "此只读接口明确拒绝了当前账号。这次拒绝只说明该接口本次不可读，"
                    "不影响其它已读到的结果；不能据此断定其它接口、整类数据或整个问题都无权限。"
                    "已有的成功读取能回答用户问题时照常作答，只说明这个接口未能读取；"
                    "还需要补充证据时，依据已发布的只读接口和当前账号范围寻找。",
                    kind="read", state="refused", error_code="permission_denied",
                )
            if know.last_read:
                def valid_key(key):
                    return isinstance(key, str) and bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", key))

                published_fields = know._row_schema(called_path)
                paging = {
                    key: int(params[key]) for key in ("pageNo", "pageSize")
                    if key in params and re.fullmatch(r"[1-9][0-9]{0,5}", str(params[key]))
                }
                context.audit(
                    "yudao_api_read",
                    path=called_path,
                    query_keys=sorted(key for key in params if valid_key(key))[:32],
                    paging=paging,
                    field_keys=sorted({
                        key for key in arguments.get("fields") or ()
                        if valid_key(key) and key in published_fields
                    })[:12],
                    read_count=know.last_read["count"],
                    declared_total=know.last_read["declared_total"],
                    complete=know.last_read["complete"],
                    **({"writing_get_allowed": True} if prepared["api"].get("writing_get_allowed") else {}),
                )
            review = getattr(self.goal_port, "review", None)
            obs = context.obs
            if know.last_read and review and obs and obs.page_read is not None:
                route = urlsplit(obs.url).path
                observed_path = obs.page_read.get("path")
                if obs.page_route == route and observed_path == called_path:
                    labels = review.labels_on(route)
                    named = [f"{key}→{labels[key]}" for key in know.last_keys if key in labels][:30]
                    if named:
                        text += "\n本页表格列名（接口字段→页面列）：" + "、".join(named)
            if know.last_read and policy_turn is not None:
                note_candidates(policy_turn, know.last_read.get("values") or ())
            if removed_sort:
                text += f"\n[程序顺序约束] 用户未指定排序方式，已移除参数 {', '.join(removed_sort)}，按应用默认顺序返回。"
            if ord_override is not None:
                text += f"\n[程序序号绑定] 已按列表第 {ord_override['bound_position']} 行覆盖参数 id 为 {ord_override['bound_id']}（{ord_override['bound_display']}）。"
            if not ctx.explicit_sort and know.last_read:
                main_sub = self._main_list_substitute_for_simple(called_path)
                if main_sub:
                    if policy_turn is not None:
                        policy_turn.setdefault("simple_list_substitutes", {})[called_path] = main_sub
                    text += f"\n[列表默认顺序提示] 精简接口（{called_path}）顺序可能与列表页默认顺序不一致；如需交付默认顺序列表，请改用 {main_sub}。"
                elif policy_turn is not None and called_path.endswith(("/page", "/list", "/tree")):
                    policy_turn.setdefault("main_list_paths_called", set()).add(called_path)
            if know.last_read:
                self._note(
                    context,
                    stage="read_done",
                    tool=name,
                    **{k: v for k, v in know.last_read.items() if k != "values"},
                )
            call_ent = self._entity_from_api_path(called_path)
            return LoopToolResult(
                text,
                kind="read",
                state="completed" if know.last_read else "refused",
                query_answer=getattr(know, "last_query_answer", None) if "summary" in arguments else None,
                read_key=called_path if know.last_read else "",
                read_count=know.last_read["count"] if know.last_read else None,
                read_summary=(json.dumps(arguments, ensure_ascii=False)[:160], text[:1500]),
                discovered_entities=((call_ent,) if call_ent and know.last_read else ()),
            )
        raise ValueError(f"unsupported concurrent read tool: {name}")
