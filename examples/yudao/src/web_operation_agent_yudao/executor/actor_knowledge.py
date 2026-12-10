"""Actor-scoped menu and OpenAPI read-only knowledge for Yudao."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
import json
import math
import re
import threading
from zoneinfo import ZoneInfo

from web_operation_agent.goal.data import DataRefused
from web_operation_agent.privacy import BASELINE_SESSION_HANDOFFS

from web_operation_agent.execution.turn_tables import fence_untrusted_data as fenced, redact_api_content as redacted
from ..reads.client import cached_permission_info

from .actor_knowledge_calls import (
    USER_READ_WRITING_GET_ALLOWLIST,
    ActorKnowledgeCallsMixin,
    QueryParametersError,
    _cell_values,
    _entity_slug_for_path,
)


def _grams(text: str) -> set[str]:
    text = re.sub(r"\s+", "", text.lower())
    return {text[i:i + 2] for i in range(len(text) - 1)} | set(text)


_API_EXPORT_RE = re.compile(r"(?:^|/|-)(?:export)(?:$|/|-)", re.I)
_API_IMPORT_TEMPLATE_RE = re.compile(r"(?:^|/|-)(?:import-template|get-import-template)(?:$|/|-)", re.I)
_API_STATS_PATH_RE = re.compile(
    r"(?:^|/|-)(?:statistics|stat|summary|count|counts|chart|trend|analysis|rank|dashboard|overview)(?:$|/|-)",
    re.I,
)
_API_STATS_SUMMARY_RE = re.compile(r"统计|汇总|趋势|排行|占比|概况|看板|(?:数量|总数|个数)$")
_QUERY_STATS_RE = re.compile(r"统计|排行|汇总|报表")
_API_SIMPLE_LIST_RE = re.compile(r"(?:^|/|-)(?:simple-list|list-all-simple)(?:$|/|-)|-simple$", re.I)
_SUMMARY_PREFIX_RE = re.compile(r"^(?:分页(?:获得|获取|查询|查看)|获得|获取|查询|查看)")
_SUMMARY_SUFFIX_RE = re.compile(r"(?:列表|分页|详情|信息)$")
_COLUMN_LABEL_SPLIT_RE = re.compile(r"[\s,，;；:：、]+")
_GENERIC_COLUMN_NOISE = frozenset({
    "id", "编号", "名称", "状态", "备注", "创建时间", "更新时间", "删除时间",
    "创建者", "更新者", "操作", "排序", "是否", "类型", "描述",
    "公司", "时间", "日期", "金额", "数量", "原因", "说明", "方式", "结果",
    "人员", "部门", "用户",
})


def _bigrams(text: str) -> set[str]:
    compact = re.sub(r"\s+", "", text.lower())
    return {compact[i:i + 2] for i in range(len(compact) - 1)}


def _clean_column_label(text: object) -> str:
    if not isinstance(text, str):
        return ""
    base = re.sub(r"[（(][^（）()]*[）)]", "", text).strip()
    head = _COLUMN_LABEL_SPLIT_RE.split(base)[0].strip() if base else ""
    if len(head) < 2 or len(head) > 18:
        return ""
    return head


def _endpoint_class_multiplier(
    path: str,
    summary: str,
    *,
    is_ui_main: bool,
    allow_stats: bool = False,
) -> float:
    """Boost main page lists; demote export, import-template, and statistics endpoints."""
    tail = path.removeprefix("/admin-api/")
    if _API_EXPORT_RE.search(tail) or "导出" in summary:
        return 0.22
    if _API_IMPORT_TEMPLATE_RE.search(tail) or "导入模板" in summary:
        return 0.22
    is_ui_main_list = is_ui_main and path.endswith(("/page", "/list", "/tree"))
    if _API_SIMPLE_LIST_RE.search(tail) or "精简列表" in summary:
        base = 0.78
    elif is_ui_main_list:
        base = 1.55
    elif is_ui_main:
        base = 1.35
    elif path.endswith("/page"):
        base = 1.42
    elif path.endswith(("/list", "/tree")):
        base = 1.28
    else:
        base = 0.92
    # Main /page, /list, /tree lists backing a UI page should not lose rank just because
    # their OpenAPI summary uses wording like "统计"; demote stats by path or non-main summary.
    is_stats = (
        bool(_API_STATS_PATH_RE.search(tail))
        if is_ui_main_list
        else bool(_API_STATS_PATH_RE.search(tail) or _API_STATS_SUMMARY_RE.search(summary))
    )
    if is_stats and not allow_stats:
        return 0.28
    return base


def _score(query: str, *fields) -> float:
    terms = [t for t in re.split(r"[\s,，、/]+", query.lower()) if t]
    score = 0.0
    for weight, field in fields:
        if not field:
            continue
        low = field.lower()
        for term in terms:
            if term in low:
                score += 6 * weight * (1 + len(term) / 8)
        want, have = _grams("".join(terms)), _grams(low)
        if want:
            score += weight * 3 * len(want & have) / len(want)
    return score




_OPENAPI_INDEX_LOCK = threading.Lock()
_OPENAPI_INDEX_CACHE: OrderedDict[int, tuple[dict, dict, tuple[dict, ...], dict[str, dict]]] = OrderedDict()
_OPENAPI_INDEX_CACHE_LIMIT = 8


def _compiled_openapi_index(docs: dict) -> tuple[dict, tuple[dict, ...], dict[str, dict]]:
    """Build or reuse the actor-independent OpenAPI GET index for a loaded docs object."""
    doc_id = id(docs)
    with _OPENAPI_INDEX_LOCK:
        hit = _OPENAPI_INDEX_CACHE.get(doc_id)
        if hit is not None and hit[0] is docs:
            _OPENAPI_INDEX_CACHE.move_to_end(doc_id)
            return hit[1], hit[2], hit[3]
    schemas = (docs.get("components") or {}).get("schemas") or {}
    ops_list = []
    for path, item in (docs.get("paths") or {}).items():
        op = item.get("get") if isinstance(item, dict) else None
        if not path.startswith("/admin-api/") or not isinstance(op, dict):
            continue
        if any(mark in path for mark in ("/export", "/import", "/download")):
            continue
        ops_list.append({
            "path": path,
            "summary": op.get("summary") or "",
            "tag": (op.get("tags") or [""])[0].replace("管理后台 - ", ""),
            "op": op,
        })
    ops = tuple(ops_list)
    by_path = {op["path"]: op for op in ops}
    with _OPENAPI_INDEX_LOCK:
        _OPENAPI_INDEX_CACHE[doc_id] = (docs, schemas, ops, by_path)
        _OPENAPI_INDEX_CACHE.move_to_end(doc_id)
        while len(_OPENAPI_INDEX_CACHE) > _OPENAPI_INDEX_CACHE_LIMIT:
            _OPENAPI_INDEX_CACHE.popitem(last=False)
    return schemas, ops, by_path


class ActorKnowledge(ActorKnowledgeCallsMixin):
    """The signed-in actor's menu pages and the application's read-only API, searchable."""

    def __init__(self, client, api_docs, writing_gets=frozenset(), time_zone: str = "Asia/Shanghai",
                 codes=None, money_review=None, filter_semantics=None, columns=None, query_choices=None,
                 derived_columns=None, ui=None,
                 writing_get_read_allowlist=None, relation_names=None):
        self.client, self._docs, self.writing_gets = client, api_docs, frozenset(writing_gets)
        self._writing_get_read_allowlist = (
            USER_READ_WRITING_GET_ALLOWLIST
            if writing_get_read_allowlist is None
            else frozenset(writing_get_read_allowlist)
        )
        self._relation_name_map = None if relation_names is None else relation_names
        #: `codes(list_path)`: the names of a list's coded values by field, when the
        #: application names them ({"bizType": {"50": "销售出库"}}).
        self._codes = codes
        self._columns = columns
        self._derived_columns = derived_columns
        self._query_choices = query_choices
        self.money_review = money_review
        #: What each published query parameter's condition means, compiled from the
        #: deployed release's source. Direct identity bindings may also be reapplied
        #: in summaries; comparison labels alone are not executable bindings.
        self.filter_semantics = filter_semantics
        self._ui = ui
        self._zone = ZoneInfo(time_zone)
        self._menu = self._ops = self._by_path = self._schemas = self._s3_index = self._loaded_docs = None
        self._search_index = self._search_index_ui_id = None
        #: The host may load this ahead of the first turn, or concurrent read threads may race _load().
        self._loading = threading.RLock()
        self.user_name = ""
        #: The session parameters of the application this actor is signed in to; the turn
        #: sets its own, so a read is redacted of them like a page is.
        self.handoffs = BASELINE_SESSION_HANDOFFS
        #: What the last `call_api` read, for whoever is watching the turn: how many rows
        #: (one for a single record) and which of the application's lists; None when the
        #: read was refused or named no interface.
        self.last_read: dict | None = None
        self.last_keys: tuple[str, ...] = ()
        self.turn_targets: dict[str, set[str]] = {}
        self.probed_s3_edges: set[str] = set()
        self.last_writing_get_allowed: bool = False

    def _load(self):
        with self._loading:
            if self._ops is None:
                self._learn()

    def _learn(self):
        docs = self._docs() if callable(self._docs) else self._docs
        self._loaded_docs = docs if isinstance(docs, dict) else None
        if isinstance(docs, dict):
            self._schemas, ops, self._by_path = _compiled_openapi_index(docs)
        else:
            self._schemas, ops, self._by_path = {}, (), {}
        info = cached_permission_info(self.client)
        self.user_name = str((info.get("user") or {}).get("nickname") or "")
        self._menu = []
        self._walk(info.get("menus") or [], [], "")
        self._ops = ops

    def _s3_bridge(self):
        self._load()
        with self._loading:
            if self._s3_index is None:
                from ..reads.evidence_sheet import S3ErpStockRecordIndex

                def safe_codes(rel: str) -> dict:
                    if self._codes is None:
                        return {}
                    try:
                        return self._codes(rel) or {}
                    except (DataRefused, LookupError, ValueError):
                        return {}

                self._s3_index = S3ErpStockRecordIndex.build(
                    self._by_path, self.writing_gets, codes_fn=safe_codes
                )
            return self._s3_index

    def fms_dual_month_context(self, today: str) -> tuple[str, tuple[str, ...]]:
        """Read non-writing FMS account-sets & closing period for dual-month alignment."""
        self._load()
        acct_path = "/admin-api/fms/config/account-set/list"
        curr_path = "/admin-api/fms/closing/period/current-month"
        if (acct_path not in self._by_path or curr_path not in self._by_path
                or acct_path in self.writing_gets or curr_path in self.writing_gets):
            return "", ()
        try:
            acct_sets = self._read("fms/config/account-set/list")
        except DataRefused:
            return "", ()
        if not isinstance(acct_sets, list) or not acct_sets:
            return "", ()
        ordered = sorted(
            (a for a in acct_sets if isinstance(a, dict) and a.get("id") is not None),
            key=lambda a: (0 if a.get("defaultStatus") else 1, str(a.get("id"))),
        )[:3]
        if not ordered:
            return "", ()
        cal_month = str(today or "")[:7]
        parts: list[str] = []
        vals: list[str] = []
        if re.fullmatch(r"\d{4}-\d{2}", cal_month):
            parts.append(f"系统当前日历月={cal_month}")
            vals.extend((cal_month, cal_month[:4], str(int(cal_month[5:7]))))
        for acct in ordered:
            aid = acct["id"]
            cname = str(acct.get("companyName") or f"账套#{aid}").strip()
            try:
                raw_month = self._read("fms/closing/period/current-month", accountSetId=aid)
            except DataRefused:
                continue
            period_str = str(raw_month or "").strip()
            m = re.fullmatch(r"(\d{4})-?(\d{2})", period_str)
            if m:
                y, mo = m.group(1), int(m.group(2))
                norm = f"{y}-{mo:02d}"
                parts.append(f"账套「{cname}」(accountSetId={aid}) 当前会计期={norm}（year={y}，period={mo}）")
                vals.extend((str(aid), norm, y, str(mo), f"{y}{mo:02d}"))
            elif period_str:
                parts.append(f"账套「{cname}」(accountSetId={aid}) 当前会计期={period_str}")
                vals.extend((str(aid), period_str))
        if len(parts) <= 1 and not any("当前会计期=" in p for p in parts):
            return "", ()
        note = (
            "财务域双重月份上下文（同账号只读）："
            + "；".join(parts)
            + "。查账套总账/明细账/报表或结账期间时，区分系统当前日历月与账套当前会计期（year/period）。"
        )
        return note, tuple(dict.fromkeys(vals))

    def _walk(self, nodes, names, base):
        for node in nodes or []:
            path = node.get("path") or ""
            full = path if path.startswith("/") else f"{base.rstrip('/')}/{path}"
            trail = names + [node.get("name") or ""]
            children = node.get("children") or []
            if children:
                self._walk(children, trail, full)
            elif node.get("visible", True) and node.get("component"):
                component = str(node.get("component") or "").strip().lstrip("/").removesuffix(".vue")
                self._menu.append({
                    "name": " > ".join(trail),
                    "path": full,
                    "leaf": trail[-1],
                    "component": component,
                })

    def has_page(self, path: str) -> bool:
        self._load()
        return any(m["path"] == path for m in self._menu)

    def menu_matches(self, keyword: str) -> list[dict]:
        self._load()
        ranked = sorted(((_score(keyword, (2, m["leaf"]), (1, m["name"])), m) for m in self._menu),
                        key=lambda pair: -pair[0])
        return [m for score, m in ranked[:8] if score > 2]

    def search_menu(self, keyword: str) -> str:
        hits = self.menu_matches(keyword)
        if not hits:
            return "没有匹配的菜单页面。换一个更短的业务词再试。"
        records = getattr(getattr(self, "_ui", None), "records", None)
        lines = []
        for m in hits:
            line = f"{m['path']}  {m['name']}"
            detail = records.get(m["path"]) if isinstance(records, Mapping) else ""
            if detail:
                line += f"  (详情页: {detail})"
            lines.append(line)
        return "\n".join(lines)

    def _get_search_index(self, ui=None):
        self._load()
        effective_ui = ui if ui is not None else self._ui
        ui_key = id(effective_ui) if effective_ui is not None else None
        with self._loading:
            if self._search_index is not None and self._search_index_ui_id == ui_key:
                return self._search_index
            menu_by_component: dict[str, list[dict]] = {}
            for m in self._menu or ():
                comp = m.get("component") or ""
                if comp:
                    menu_by_component.setdefault(comp, []).append(m)

            ui_titles: dict[str, list[str]] = {}
            ui_cols: dict[str, list[str]] = {}
            ui_main_paths: set[str] = set()
            views = getattr(effective_ui, "views", None) if effective_ui is not None else None
            if isinstance(views, dict):
                for comp, view in views.items():
                    ep = str(getattr(view, "endpoint", "") or "").strip()
                    if not ep:
                        continue
                    norm_ep = ep if ep.startswith("/admin-api/") else "/admin-api/" + ep.lstrip("/")
                    matched_menus = menu_by_component.get(comp, ())
                    if matched_menus or not self._menu:
                        ui_main_paths.add(norm_ep)
                    for m in matched_menus:
                        titles = ui_titles.setdefault(norm_ep, [])
                        titles.append(m["leaf"])
                        stem_leaf = self._stem(m["leaf"])
                        if stem_leaf and stem_leaf != m["leaf"]:
                            titles.append(stem_leaf)
                        for part in m["name"].split(">"):
                            cleaned_part = part.strip()
                            if cleaned_part:
                                titles.append(cleaned_part)
                    for _prop, col_label in getattr(view, "column_labels", ()) or ():
                        cleaned_col = _clean_column_label(col_label)
                        if cleaned_col:
                            ui_cols.setdefault(norm_ep, []).append(cleaned_col)

            raw_entries = []
            col_doc_freq: dict[str, int] = {}
            for op in self._ops or ():
                path = op["path"]
                rel = path.removeprefix("/admin-api/")
                summary = op["summary"]
                summary_core = _SUMMARY_SUFFIX_RE.sub("", _SUMMARY_PREFIX_RE.sub("", summary)).strip()

                tag_phrases: list[str] = []
                for part in re.split(r"[\s\-—/>]+", op["tag"]):
                    part = part.strip()
                    if not part:
                        continue
                    tag_phrases.append(part)
                    stemmed = self._stem(part)
                    if stemmed and stemmed != part:
                        tag_phrases.append(stemmed)
                if rel == "system/user/profile/get":
                    tag_phrases.extend(("当前用户", "当前登录用户", "个人信息", "本人", "我自己", "个人中心"))
                seen_tags = tuple(dict.fromkeys(p.lower() for p in tag_phrases if len(p) >= 2))

                titles = list(ui_titles.get(path, ()))
                seen_titles = tuple(dict.fromkeys(t.lower() for t in titles if len(t) >= 2))

                col_candidates: list[str] = list(ui_cols.get(path, ()))
                if self._columns is not None:
                    try:
                        col_map = self._columns(rel) or {}
                    except (DataRefused, LookupError, ValueError, TypeError, AttributeError):
                        col_map = {}
                    if isinstance(col_map, dict):
                        for label in col_map.values():
                            cleaned_col = _clean_column_label(label)
                            if cleaned_col:
                                col_candidates.append(cleaned_col)
                props = self._row_schema(path)
                if isinstance(props, dict):
                    for prop_spec in props.values():
                        if isinstance(prop_spec, dict):
                            cleaned_col = _clean_column_label(prop_spec.get("description"))
                            if cleaned_col:
                                col_candidates.append(cleaned_col)
                unique_cols = tuple(dict.fromkeys(c.lower() for c in col_candidates))
                for col in unique_cols:
                    col_doc_freq[col] = col_doc_freq.get(col, 0) + 1

                tail_tokens = tuple(
                    tok for tok in re.split(r"[/\-_]+", rel.lower())
                    if len(tok) >= 2 and tok not in {"page", "list", "tree", "get", "simple", "all"}
                )
                is_ui_main = path in ui_main_paths
                raw_entries.append({
                    "op": op,
                    "path": path,
                    "path_low": path.lower(),
                    "summary_low": summary.lower(),
                    "summary_core_low": summary_core.lower(),
                    "summary_core_grams": _bigrams(summary_core) if len(summary_core) >= 2 else set(),
                    "tag_phrases": seen_tags,
                    "tag_grams": tuple((p, _bigrams(p)) for p in seen_tags if len(p) >= 3),
                    "page_titles": seen_titles,
                    "page_grams": tuple((t, _bigrams(t)) for t in seen_titles if len(t) >= 3),
                    "columns": unique_cols,
                    "tail_tokens": tail_tokens,
                    "multiplier": _endpoint_class_multiplier(path, summary, is_ui_main=is_ui_main, allow_stats=False),
                    "stats_multiplier": _endpoint_class_multiplier(path, summary, is_ui_main=is_ui_main, allow_stats=True),
                })

            total_ops = max(len(raw_entries), 1)
            col_idf = {
                col: (0.12 if col in _GENERIC_COLUMN_NOISE else min(3.0, max(0.25, math.log((total_ops + 1) / (df + 1)))))
                for col, df in col_doc_freq.items()
            }
            built = (tuple(raw_entries), col_idf)
            self._search_index = built
            self._search_index_ui_id = ui_key
            return built

    @staticmethod
    def _score_api_entry(terms: list[str], compact: str, want_grams: set[str],
                         entry: dict, col_idf: dict[str, float], *,
                         allow_stats: bool = False) -> float:
        score = 0.0
        for label in entry["tag_phrases"]:
            if label == compact:
                score += 22.0
            elif len(label) >= 2 and label in compact:
                score += 4.5 + 3.2 * min(len(label), 6)
            else:
                for term in terms:
                    if term in label:
                        score += 12.0 * (len(term) / len(label)) * (1.0 + len(term) / 8.0)
        for _label, label_grams in entry["tag_grams"]:
            if label_grams and want_grams:
                overlap = len(label_grams & want_grams)
                if overlap:
                    recall = overlap / len(label_grams)
                    if recall >= 0.5:
                        score += 6.0 * (recall ** 1.4)

        for title in entry["page_titles"]:
            if title == compact:
                score += 18.0
            elif len(title) >= 2 and title in compact:
                score += 4.0 + 2.8 * min(len(title), 6)
            else:
                for term in terms:
                    if term in title:
                        score += 10.0 * (len(term) / len(title)) * (1.0 + len(term) / 8.0)
        for _title, title_grams in entry["page_grams"]:
            if title_grams and want_grams:
                overlap = len(title_grams & want_grams)
                if overlap:
                    recall = overlap / len(title_grams)
                    if recall >= 0.5:
                        score += 5.0 * (recall ** 1.4)

        summary_low = entry["summary_low"]
        summary_core = entry["summary_core_low"]
        if summary_core and summary_core == compact:
            score += 12.0
        elif len(summary_core) >= 2 and summary_core in compact:
            score += 3.5 + 2.5 * min(len(summary_core), 6)
        elif entry["summary_core_grams"] and want_grams:
            sc_grams = entry["summary_core_grams"]
            overlap = len(sc_grams & want_grams)
            if overlap and (overlap / len(sc_grams)) >= 0.5:
                score += 4.5 * ((overlap / len(sc_grams)) ** 1.4)
        for term in terms:
            if term in summary_low:
                score += 7.0 * (1.0 + len(term) / 8.0)
            if term in entry["path_low"]:
                score += 5.0 * (1.0 + len(term) / 8.0)
        for tok in entry["tail_tokens"]:
            if len(tok) >= 3 and tok in compact:
                score += 4.5

        col_score = 0.0
        for col in entry["columns"]:
            weight = col_idf.get(col, 0.5)
            len_scale = 0.55 if len(col) == 2 else 1.0
            if col == compact:
                col_score += 5.5 * weight
            elif len(col) >= 2 and col in compact:
                col_score += (1.2 + 0.45 * min(len(col), 8)) * weight * len_scale
            else:
                for term in terms:
                    if len(term) >= 2 and term in col:
                        col_score += 3.0 * (len(term) / len(col)) * weight * len_scale
        score += min(col_score, 12.0)
        mult = entry["stats_multiplier"] if allow_stats else entry["multiplier"]
        return score * mult

    def search_api(self, keyword: str, *, include_writes: bool = False, source=None, ui=None,
                   page_route: str = "", prompt: str = "") -> str:
        from .page_module_context import MODULE_LABELS, entity_module, resolve_effective_module

        entries, col_idf = self._get_search_index(ui=ui)
        terms = [t for t in re.split(r"[\s,，、；;：:？?！!。/]+", str(keyword or "").lower()) if t]
        compact = "".join(terms)
        want_grams = _bigrams(compact)
        allow_stats = bool(_QUERY_STATS_RE.search(compact))
        lines = []
        if compact:
            scored_raw = [
                (self._score_api_entry(terms, compact, want_grams, entry, col_idf, allow_stats=allow_stats), entry["op"])
                for entry in entries
            ]
            hit_mods = {
                entity_module(op["path"])
                for sc, op in scored_raw
                if sc > 3.2 and entity_module(op["path"])
            }
            eff_mod, eff_source = (
                resolve_effective_module(
                    obs_or_route=page_route,
                    prompt=prompt or keyword,
                    candidate_modules=hit_mods,
                )
                if (page_route or prompt) and len(hit_mods) > 1
                else ("", "")
            )
            ranked = sorted(
                (
                    (sc * (1.35 if eff_mod and entity_module(op["path"]) == eff_mod else 1.0), op)
                    for sc, op in scored_raw
                ),
                key=lambda pair: (
                    0 if (eff_mod and pair[0] > 3.2 and entity_module(pair[1]["path"]) == eff_mod) else 1,
                    -pair[0],
                    len(pair[1]["path"]),
                    pair[1]["path"],
                ),
            )
            top_ranked = [(score, op) for score, op in ranked[:8] if score > 3.2]
            lines = [self._api_line(op) for _score_val, op in top_ranked]
            if (
                eff_mod
                and eff_source == "page"
                and len(hit_mods) > 1
                and any(entity_module(op["path"]) == eff_mod for _sc_val, op in top_ranked)
            ):
                mod_lbl = MODULE_LABELS.get(eff_mod, eff_mod)
                lines.insert(0, f"【页面模块上下文：当前页面位于 {mod_lbl}，跨模块同名接口优先使用本模块，无需追问模块】")
            if not lines:
                legacy_ranked = sorted(
                    ((_score(keyword, (2, o["summary"]), (2, o["tag"]), (1, o["path"])), o)
                     for o in (self._ops or ())),
                    key=lambda pair: -pair[0],
                )
                lines = [self._api_line(op) for score, op in legacy_ranked[:8] if score > 2]
        if include_writes:
            from .domain_toolpacks import format_write_entry_line, search_write_directory

            docs = self._loaded_docs if isinstance(self._loaded_docs, dict) else (
                self._docs if isinstance(self._docs, dict) else None
            )
            effective_ui = ui if ui is not None else self._ui
            write_hits = search_write_directory(
                keyword,
                docs=docs,
                source=source,
                ui=effective_ui,
                limit=6,
                page_route=page_route,
                prompt=prompt or keyword,
            )
            lines.extend(format_write_entry_line(entry) for entry in write_hits)
        return "\n".join(lines) or "没有匹配的只读接口。换一个业务词再试。"

    def _choice_keys_fit_schema(self, keys, schema) -> bool:
        resolved = self._deref(schema or {})
        kind = resolved.get("type")
        if kind == "array":
            resolved = self._deref(resolved.get("items") or {})
            kind = resolved.get("type")
        if kind in {"object", "array"}:
            return False
        if kind == "boolean" and not (set(keys) <= {"true", "false"}):
            return False
        if kind == "integer" and not all(re.fullmatch(r"-?[0-9]{1,20}", k) for k in keys):
            return False
        if kind == "number":
            try:
                if not all(math.isfinite(float(k)) for k in keys):
                    return False
            except ValueError:
                return False
        enum_vals = resolved.get("enum")
        if enum_vals and not (set(keys) <= {str(v) for v in enum_vals}):
            return False
        return True

    def _api_line(self, op) -> str:
        semantics = self.filter_semantics.params_for(op["path"]) if self.filter_semantics else {}
        params = []
        published = sorted(op["op"].get("parameters") or [], key=lambda p: p.get("required") is not True)
        for p in published:
            if p.get("in") != "query":
                continue
            desc = " ".join((p.get("description") or "").split())[:80]
            if p.get("name") == "id":
                desc = "原生记录ID" + (f"；接口说明：{desc}" if desc else "")
            kind = self._deref(p.get("schema") or {}).get("type")
            params.append(f"{p['name']}{'*' if p.get('required') else ''}({desc}"
                          + (f"; {kind}" if kind in {"string", "integer", "number", "boolean", "array"} else "")
                          + (f"; {semantics[p['name']]}" if p["name"] in semantics else "") + ")")
        line = (f"GET {op['path']}  [{op['tag']}] {op['summary']}\n    参数: "
                + (", ".join(params[:14]) or "无"))
        if self._query_choices is not None:
            try:
                offered = self._query_choices(op["path"].removeprefix("/admin-api/"))
                query_schemas = {p["name"]: p.get("schema") or {} for p in published if p.get("in") == "query"}
                choices = {key: values for key, values in offered.items() if key in query_schemas
                    and isinstance(values, dict) and 0 < len(values) <= 50
                    and all(isinstance(k, str) and 0 < len(k) <= 120 and isinstance(v, str)
                            and 0 < len(v) <= 160 for k, v in values.items())
                    and self._choice_keys_fit_schema(values.keys(), query_schemas[key])}
            except (DataRefused, ValueError, TypeError, AttributeError):
                choices = {}
            if choices:
                line += "\n原生查询选项（代码=显示名；不是页面就绪或权限证明）：\n" + fenced(
                    redacted(json.dumps(choices, ensure_ascii=False), self.handoffs))
        return line

    def page_path(self, breadcrumb: str) -> str:
        """The path of the menu page the application's navigation shows under these names."""
        self._load()
        wanted = [part.strip() for part in re.split(r"[/>]", breadcrumb) if part.strip()]
        return next((m["path"] for m in self._menu
                     if [part.strip() for part in m["name"].split(">")] == wanted), "")

    def list_path(self, entity: str) -> str:
        """The path of the paged list an entity key names, when the application publishes one."""
        self._load()
        path = f"/admin-api/{entity.strip('/')}/page"
        return path if path in self._by_path else ""

    def _prepare_list_preview(self, entity: str):
        """Prepare optional name context without mutating turn-scoped knowledge state."""
        path = self.list_path(entity)
        if not path:
            return "", None
        published = {p["name"]: p for p in self._by_path[path]["op"].get("parameters", ())
                     if isinstance(p, dict) and p.get("in") == "query" and isinstance(p.get("name"), str)}
        params = {key: value for key, value in (("pageNo", 1), ("pageSize", 20)) if key in published}
        if any(p.get("required") is True and key not in params for key, p in published.items()):
            return "", None
        prepared = self._prepare_call_api(path, params)
        if "error" in prepared:
            return "", prepared
        return prepared["text"], prepared

    def list_preview(self, entity: str) -> str:
        """Optional name context uses only the endpoint's own query contract."""
        _text, prepared = self._prepare_list_preview(entity)
        if prepared is None:
            return ""
        return self._commit_call_api(prepared)

    def list_api(self, entity: str) -> str:
        """The paged list an entity key names, when the application publishes one."""
        self._load()
        op = self._by_path.get(f"/admin-api/{entity.strip('/')}/page")
        return self._api_line(op) if op else ""

    def outside_actor_scope(self, entity: str, name: str) -> bool:
        """Distinguish a scoped miss from a record this actor cannot open."""
        return bool(self.outside_actor_scope_records(entity, name))

    def outside_actor_scope_records(self, entity: str, name: str) -> tuple[tuple[str, str], ...]:
        """Ordinary-list candidates, not a permission verdict about their details."""
        if entity != "crm/customer":
            return ()
        path = self.list_path(entity)
        if not path or path in self.writing_gets:
            return ()
        published = {p["name"]: p for p in self._by_path[path]["op"].get("parameters", ())
                     if isinstance(p, dict) and p.get("in") == "query" and isinstance(p.get("name"), str)}
        params = {"name": name, "pageNo": 1, "pageSize": 5}
        if entity == "crm/customer" and "pool" in published:
            params["pool"] = False
        if (not {"sceneType", *params} <= published.keys()
                or any(p.get("required") is True and key not in params for key, p in published.items())):
            return ()
        self._validate_params(path, params)
        data = self._read(path[len("/admin-api/"):], **params)
        wanted = name.strip().casefold()
        if not wanted or not isinstance(data, dict):
            return ()
        return tuple((str(row["id"]), row["name"]) for row in data.get("list") or ()
                     if isinstance(row, dict) and type(row.get("id")) is int and row["id"] > 0
                     and isinstance(row.get("name"), str)
                     and wanted in row["name"].strip().casefold())[:5]

    @staticmethod
    def _stem(label: str) -> str:
        core = re.sub(r"^(?:ERP|CRM|HRM|OA|BPM|FMS|WMS|PMS|商城|系统|会员|交易|财务|人事)\s*", "", label).strip()
        core = re.sub(r"(?:管理|列表|记录|信息|模板|档案|设置|配置|台账)$", "", core).strip()
        if len(core) >= 4 and core.startswith("库存") and core.endswith("单"):
            return core[2:]
        return core

    @staticmethod
    def _has_independent_token_occurrence(text: str, token: str, all_tokens: list[str]) -> bool:
        working = text
        longer = sorted(
            {other for other in all_tokens if len(other) > len(token) and token in other},
            key=len,
            reverse=True,
        )
        for other in longer:
            working = working.replace(other, "\x00" * len(other))
        return token in working

    def suggest(self, sentence: str, *, page_route: str = "") -> str:
        """Pages and lists whose own names the person's words contain, found without a
        model request. A first step usually asks for exactly these."""
        from .page_module_context import (
            MODULE_LABELS,
            entity_module,
            extract_clean_route,
            resolve_effective_module,
            route_module,
        )

        self._load()
        said = re.sub(r"\s+", "", sentence)
        exact_pages = [m for m in self._menu if len(m["leaf"]) >= 2 and re.sub(r"\s+", "", m["leaf"]) in said]
        stem_pages = [m for m in self._menu if m not in exact_pages
                      and len(self._stem(m["leaf"])) >= 2 and self._stem(m["leaf"]) in said]
        all_matched_pages = exact_pages + stem_pages
        cand_page_mods = {route_module(m["path"]) for m in all_matched_pages if route_module(m["path"]) != "hub"}
        eff_page_mod, eff_page_src = (
            resolve_effective_module(obs_or_route=page_route, prompt=sentence, candidate_modules=cand_page_mods)
            if page_route and len(cand_page_mods) > 1
            else ("", "")
        )
        exact_page_set = {m["path"] for m in exact_pages}
        matched_pages = sorted(
            all_matched_pages,
            key=lambda m: (
                0 if (eff_page_mod and route_module(m["path"]) == eff_page_mod) else 1,
                0 if m["path"] in exact_page_set else 1,
                -len(m["leaf"] if m["path"] in exact_page_set else self._stem(m["leaf"])),
            ),
        )
        if eff_page_mod and eff_page_src == "page" and len(cand_page_mods) > 1:
            eff_page_stems = {
                self._stem(m["leaf"]) for m in matched_pages if route_module(m["path"]) == eff_page_mod
            }
            matched_pages = [
                m for m in matched_pages
                if route_module(m["path"]) == eff_page_mod or self._stem(m["leaf"]) not in eff_page_stems
            ]
        pages = matched_pages[:4]
        lists = []
        for op in self._ops:
            if not op["path"].endswith(("/page", "/list")):
                continue
            noun = op["tag"].split()[-1] if op["tag"].split() else ""
            stem = self._stem(noun)
            token = noun if (len(noun) >= 2 and noun in said) else (stem if (len(stem) >= 2 and stem in said) else "")
            if token:
                lists.append((len(noun in said and noun or ""), len(token), op["path"].endswith("/page"), op, token))
        cand_api_mods = {entity_module(item[3]["path"]) for item in lists if entity_module(item[3]["path"])}
        eff_api_mod, eff_api_src = (
            resolve_effective_module(obs_or_route=page_route, prompt=sentence, candidate_modules=cand_api_mods)
            if page_route and len(cand_api_mods) > 1
            else ("", "")
        )
        lists.sort(
            key=lambda item: (
                -int(bool(eff_api_mod and entity_module(item[3]["path"]) == eff_api_mod)),
                -item[0],
                -item[1],
                -int(item[2]),
            )
        )
        nouns = [item[4] for item in lists]
        eff_api_tokens = (
            {item[4] for item in lists if entity_module(item[3]["path"]) == eff_api_mod}
            if eff_api_mod and eff_api_src == "page" and len(cand_api_mods) > 1
            else set()
        )
        picked, seen_paths = [], set()
        for _exact_len, _tok_len, _is_page, op, noun in lists:
            if not self._has_independent_token_occurrence(said, noun, nouns):
                continue
            if eff_api_tokens and entity_module(op["path"]) != eff_api_mod and noun in eff_api_tokens:
                continue
            if op["path"] not in seen_paths:
                seen_paths.add(op["path"])
                picked.append(op)
            if len(picked) >= 5:
                break
        if not pages and not picked:
            return ""
        out = []
        page_banner_mod = (
            eff_api_mod if (eff_api_mod and eff_api_src == "page" and len(cand_api_mods) > 1)
            else eff_page_mod if (eff_page_mod and eff_page_src == "page" and len(cand_page_mods) > 1)
            else ""
        )
        if page_banner_mod:
            mod_lbl = MODULE_LABELS.get(page_banner_mod, page_banner_mod)
            clean_route = extract_clean_route(page_route) or page_route
            out.append(
                f"【页面模块上下文：当前页面位于 {mod_lbl}（{clean_route}），"
                f"用户未提及跨模块时直接优先使用本模块（{mod_lbl}）的页面与接口作答，无需跨模块穷举或反问模块】"
            )
        elif (
            page_route
            and route_module(page_route) == "hub"
            and not eff_api_mod
            and not eff_page_mod
            and (len(cand_page_mods) > 1 or len(cand_api_mods) > 1)
            and re.search(r"新建|新增|创建|添加|发布|修改|编辑|更新|更改", said)
        ):
            out.append(
                "【跨模块首页提示：当前位于应用首页且可能涉及跨模块同名实体，若用户未指明所属业务模块，请先通过 finish(status='need_input', options=[...]) 让用户点选模块，切勿直接代选某一模块的表单或索要该模块专属字段】"
            )
        out.append("程序按字面先找到的（可能不全、也可能不是用户指的那个；不合适就用 search_menu / search_api 自己找）:")
        out += [f"页面 {m['path']}  {m['name']}" for m in pages]
        out += [self._api_line(op) for op in picked]
        return "\n".join(out)

    def _deref(self, schema):
        from web_operation_agent.declarative.openapi import resolve_schema_ref
        return resolve_schema_ref(schema, self._schemas)

