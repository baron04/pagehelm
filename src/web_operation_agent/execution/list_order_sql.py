"""SQL default-order enforcement and sort-intent helpers for list_order."""
from __future__ import annotations

from collections.abc import Iterable
import re
from typing import Any

#: Query parameter names that override an endpoint's default sort order.
SORT_QUERY_PARAM_KEYS: frozenset[str] = frozenset({
    "order",
    "ordertype",
    "orderby",
    "sort",
    "sortasc",
    "sortby",
    "sortfield",
    "sorttype",
    "sortingfield",
    "sortingfields",
    "asc",
    "desc",
    "direction",
})

_SORT_PARAM_PREFIXES: tuple[str, ...] = (
    "sortingfield.",
    "sortingfields.",
    "orderby",
    "sortfield",
    "sortby",
)

#: Unit nouns commonly used for items in a delivered list.
_ITEM_UNIT = r"(?:个|条|位|台|辆|单|笔|份|家|张|件|行|项|名|人|组)"

#: Explicit user requests to sort, rank by metric, or pick newest/extremum rows.
_EXPLICIT_SORT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"排序|排一下序|重新排|升序|降序|正序|倒序|逆序|顺排|倒排"
        r"|(?:从|由)(?:小[至到]大|大[至到]小|低[至到]高|高[至到]低|少[至到]多|多[至到]少"
        r"|早[至到]晚|晚[至到]早|新[至到]旧|旧[至到]新|近[至到]远|远[至到]近"
        r"|轻[至到]重|重[至到]轻|短[至到]长|长[至到]短|便宜[至到]贵|贵[至到]便宜)"
        r"|由近及远|由远及近"
    ),
    re.compile(r"按[^，。；！？?\n]{1,16}(?:从|由|顺|逆|升|降)?排(?:序|列)?"),
    re.compile(r"以[^，。；！？?\n]{1,12}(?:升序|降序|顺序|倒序)"),
    re.compile(r"最新|最早|最晚|最旧|最高|最低|最大|最小|最多|最少|最贵|最便宜|最长|最短|最先"),
    re.compile(
        rf"(?:最近|近来)[的]?\s*(?:[一二三四五六七八九十两百千万\d]+|几)\s*{_ITEM_UNIT}"
    ),
    re.compile(r"排行|排名|榜单"),
    re.compile(r"\btop\s*\d+\b", re.IGNORECASE),
    re.compile(r"\b(?:order\s+by|sort\s+by|asc|desc)\b", re.IGNORECASE),
)

_PREFIX_LIMIT_RE = re.compile(
    rf"前\s*([一二三四五六七八九十两\d]+)\s*{_ITEM_UNIT}"
)


#: SQL constructs where ORDER BY serves aggregation/grouping rather than row presentation order.
_SQL_AGGREGATE_CALL_RE = re.compile(
    r"\b(?:COUNT|SUM|AVG|MIN|MAX|TOTAL|GROUP_CONCAT)\s*\(", re.IGNORECASE
)
_SQL_CLAUSE_SKIP_RE = re.compile(
    r"\b(?:GROUP\s+BY|HAVING|UNION(?:\s+ALL)?|INTERSECT|EXCEPT)\b", re.IGNORECASE
)
_SQL_JOIN_RE = re.compile(r"\bJOIN\b", re.IGNORECASE)
_SQL_RIGHT_FULL_JOIN_RE = re.compile(r"\b(?:RIGHT|FULL)\s+(?:OUTER\s+)?JOIN\b", re.IGNORECASE)
_SQL_TOP_CLAUSE_RE = re.compile(
    r"\bORDER\s+BY\b|\bLIMIT\b|\bOFFSET\b|\bGROUP\s+BY\b|\bHAVING\b|\bUNION\b|\bINTERSECT\b|\bEXCEPT\b",
    re.IGNORECASE,
)


_CN_DIGITS: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "壹": 1,
    "二": 2,
    "两": 2,
    "贰": 2,
    "三": 3,
    "叁": 3,
    "四": 4,
    "肆": 4,
    "五": 5,
    "伍": 5,
    "六": 6,
    "陆": 6,
    "七": 7,
    "柒": 7,
    "八": 8,
    "捌": 8,
    "九": 9,
    "玖": 9,
}


def parse_cn_or_int(token: object) -> int | None:
    """Parse an Arabic integer (including negative/zero) or simple Chinese numeral."""
    if isinstance(token, bool):
        return None
    if isinstance(token, int):
        return token
    if not isinstance(token, str):
        return None
    raw = token.strip()
    if not raw:
        return None
    if re.fullmatch(r"-?\d{1,6}", raw):
        return int(raw)
    if all(ch in _CN_DIGITS for ch in raw):
        if len(raw) == 1:
            return _CN_DIGITS[raw]
        return None
    total = 0
    current = 0
    for ch in raw:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch == "十":
            total += (current if current else 1) * 10
            current = 0
        elif ch == "百":
            total += (current if current else 1) * 100
            current = 0
        else:
            return None
    return total + current


def has_explicit_sort_request(prompt: object) -> bool:
    """Return True only when the user explicitly requests sorting, ranking, or extremum/recency order."""
    if not isinstance(prompt, str):
        return False
    text = prompt.strip()
    if not text:
        return False
    if any(pat.search(text) for pat in _EXPLICIT_SORT_PATTERNS):
        return True
    # "按<列/条件>排/列" style phrasing.
    if re.search(
        r"按[^\s，。；！？?\n]{1,12}(?:排序|顺排|倒排|升序|降序|正序|倒序|逆序"
        r"|(?:从|由)(?:小|大|高|低|少|多|早|晚|新|旧|近|远|轻|重|短|长))",
        text,
    ):
        return True
    return False


def extract_prefix_limit(prompt: object) -> int | None:
    """Return N for default-order prefix asks (e.g. '前 3 个'), else None."""
    if not isinstance(prompt, str) or has_explicit_sort_request(prompt):
        return None
    text = prompt.strip()
    if not text:
        return None
    for match in _PREFIX_LIMIT_RE.finditer(text):
        # Ignore ranked/extremum asks such as "排名前 3 个".
        pre = text[max(0, match.start() - 6) : match.start()]
        if re.search(r"排名|排行|按[^，。；\n]{0,8}$", pre):
            continue
        num = parse_cn_or_int(match.group(1))
        if num is not None and 1 <= num <= 200:
            return num
    return None


def is_sort_query_param(key: object) -> bool:
    """Return True if an API query parameter name specifies server-side sorting."""
    if not isinstance(key, str):
        return False
    low = key.strip().lower()
    if not low:
        return False
    if low in SORT_QUERY_PARAM_KEYS:
        return True
    return low.startswith(_SORT_PARAM_PREFIXES)


def strip_unrequested_sort_params(params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Remove sort parameters when the user did not ask to sort, keeping all other filters."""
    if not isinstance(params, dict) or not params:
        return (dict(params) if isinstance(params, dict) else {}), []
    cleaned: dict[str, Any] = {}
    removed: list[str] = []
    for key, value in params.items():
        if is_sort_query_param(key) and value not in (None, "", []):
            removed.append(str(key))
        else:
            cleaned[key] = value
    return cleaned, removed


def _strip_sql_comments(statement: str) -> str:
    """Remove SQL comments while preserving string/quoted literals."""
    out: list[str] = []
    i, end = 0, len(statement)
    while i < end:
        ch = statement[i]
        if ch in "'\"`":
            j = i + 1
            while j < end and (statement[j] != ch or (j + 1 < end and statement[j + 1] == ch)):
                j += 2 if j + 1 < end and statement[j] == ch and statement[j + 1] == ch else 1
            out.append(statement[i : j + 1])
            i = j + 1
            continue
        if ch == "[":
            stop = statement.find("]", i + 1)
            if stop < 0:
                out.append(statement[i:])
                break
            out.append(statement[i : stop + 1])
            i = stop + 1
            continue
        if statement.startswith("--", i):
            stop = statement.find("\n", i)
            i = end if stop < 0 else stop
            continue
        if statement.startswith("/*", i):
            stop = statement.find("*/", i + 2)
            if stop < 0:
                break
            out.append(" ")
            i = stop + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _top_level_sql_skeleton(statement: str) -> str:
    """Mask quoted/bracketed literals and parenthesized bodies with spaces, preserving offsets.

    Top-level ``(`` and ``)`` boundaries stay intact so ``FUNC(...) OVER (...)`` can be
    distinguished cleanly at depth 0 without inspecting inner subqueries or string literals.
    """
    out: list[str] = []
    depth, i, end = 0, 0, len(statement)
    while i < end:
        ch = statement[i]
        if ch in "'\"`":
            stop = i + 1
            while stop < end and (statement[stop] != ch or (stop + 1 < end and statement[stop + 1] == ch)):
                stop += 2 if stop + 1 < end and statement[stop] == ch and statement[stop + 1] == ch else 1
            span_end = min(end, stop + 1)
            out.append(" " * (span_end - i))
            i = span_end
            continue
        if ch == "[":
            stop = statement.find("]", i + 1)
            span_end = end if stop < 0 else stop + 1
            out.append(" " * (span_end - i))
            i = span_end
            continue
        if ch == "(":
            out.append("(" if depth == 0 else " ")
            depth += 1
            i += 1
            continue
        if ch == ")":
            if depth > 0:
                depth -= 1
                out.append(")" if depth == 0 else " ")
            else:
                out.append(")")
            i += 1
            continue
        out.append(ch if depth == 0 else " ")
        i += 1
    return "".join(out)


def _top_level_sql_marks(statement: str, *, skeleton: str | None = None) -> list[tuple[str, int, int]]:
    """Return top-level SQL keyword marks outside parentheses and literals."""
    skel = _top_level_sql_skeleton(statement) if skeleton is None else skeleton
    marks: list[tuple[str, int, int]] = []
    for m in _SQL_TOP_CLAUSE_RE.finditer(skel):
        kw = m.group(0).split()[0].upper()
        marks.append((kw, m.start(), m.end()))
    return marks


_SQL_ALIAS_FORBIDDEN = frozenset({
    "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL",
    "ON", "USING", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT",
    "OFFSET", "UNION", "INTERSECT", "EXCEPT", "WINDOW", "VALUES",
    "SET", "INTO", "SELECT", "FROM", "AS",
})
_SQL_IDENT_RE = re.compile(
    r'^(?:"((?:[^"]|"")+)"|`((?:[^`]|``)+)`|\[([^\]]+)\]|([A-Za-z_][A-Za-z0-9_]*))'
)
_SQL_FROM_CLAUSE_END_RE = re.compile(
    r"\b(?:WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|OFFSET|UNION|INTERSECT|EXCEPT|WINDOW)\b",
    re.IGNORECASE,
)


def _parse_sql_ident(text: str) -> tuple[str, bool, int] | None:
    """Parse one leading SQL identifier, returning ``(unescaped_name, was_quoted, end_pos)``."""
    m = _SQL_IDENT_RE.match(text)
    if m is None:
        return None
    if m.group(1) is not None:
        return m.group(1).replace('""', '"'), True, m.end()
    if m.group(2) is not None:
        return m.group(2).replace("``", "`"), True, m.end()
    if m.group(3) is not None:
        return m.group(3), True, m.end()
    return m.group(4) or "", False, m.end()


def _quote_sql_ident(ident: str) -> str:
    """Quote a SQL identifier when it is not a simple unreserved ASCII identifier."""
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", ident) and ident.upper() not in _SQL_ALIAS_FORBIDDEN:
        return ident
    return '"' + ident.replace('"', '""') + '"'


def _from_clause_span(skeleton: str) -> tuple[int, int] | None:
    """Return ``(from_end, clause_end)`` for the top-level FROM clause on a skeleton string."""
    m_from = re.search(r"\bFROM\b", skeleton, re.IGNORECASE)
    if m_from is None:
        return None
    m_end = _SQL_FROM_CLAUSE_END_RE.search(skeleton, m_from.end())
    return m_from.end(), (m_end.start() if m_end is not None else len(skeleton))


def sql_has_multi_source(statement: str) -> bool:
    """Return True if a top-level SELECT FROM clause joins or lists multiple sources (including self-joins)."""
    if not isinstance(statement, str):
        return False
    stmt = _strip_sql_comments(statement).strip().rstrip(";").strip()
    if not re.match(r"^SELECT\b", stmt, re.IGNORECASE):
        return False
    skel = _top_level_sql_skeleton(stmt)
    span = _from_clause_span(skel)
    if span is None:
        return False
    from_body = skel[span[0] : span[1]]
    return bool(_SQL_JOIN_RE.search(from_body) or "," in from_body)


def primary_from_table_alias(
    statement: str,
    known_tables: Iterable[str],
) -> tuple[str | None, bool]:
    """Extract the primary base table (or its alias) from a top-level SELECT FROM clause.

    Returns ``(qualifier, has_explicit_alias)`` when the first top-level ``FROM`` target
    names one of ``known_tables``; otherwise ``(None, False)`` (e.g. CTEs or subqueries).
    """
    if not isinstance(statement, str) or not known_tables:
        return None, False
    stmt = _strip_sql_comments(statement).strip().rstrip(";").strip()
    if not re.match(r"^SELECT\b", stmt, re.IGNORECASE):
        return None, False
    known_map = {str(t).casefold(): str(t) for t in known_tables if str(t).strip()}
    if not known_map:
        return None, False
    skel = _top_level_sql_skeleton(stmt)
    m_from = re.search(r"\bFROM\b", skel, re.IGNORECASE)
    if m_from is None:
        return None, False
    tail = stmt[m_from.end() :].lstrip()
    if not tail or tail.startswith("("):
        return None, False
    parsed_tbl = _parse_sql_ident(tail)
    if parsed_tbl is None:
        return None, False
    raw_tbl, _tbl_quoted, tbl_end = parsed_tbl
    matched_tbl = known_map.get(raw_tbl.casefold())
    if matched_tbl is None:
        return None, False
    rest = tail[tbl_end:].lstrip()
    if rest.startswith(","):
        return matched_tbl, False
    m_as = re.match(r"^AS\s+", rest, re.IGNORECASE)
    if m_as is not None:
        parsed_alias = _parse_sql_ident(rest[m_as.end() :])
        if parsed_alias is None:
            return None, False
        alias, is_quoted, _ = parsed_alias
        if alias and (is_quoted or alias.upper() not in _SQL_ALIAS_FORBIDDEN):
            return alias, True
        return None, False
    parsed_alias = _parse_sql_ident(rest)
    if parsed_alias is not None:
        cand, is_quoted, _ = parsed_alias
        if cand and (is_quoted or cand.upper() not in _SQL_ALIAS_FORBIDDEN):
            return cand, True
    return matched_tbl, False


def _is_default_row_order(order_expr: str, *, expected_qualifier: str | None = None) -> bool:
    """Return True if an ORDER BY clause orders exclusively by ascending ``[qualifier.]_row``."""
    text = order_expr.strip()
    if not text:
        return False
    first = _parse_sql_ident(text)
    if first is None:
        return False
    ident1, _q1, pos1 = first
    rest = text[pos1:].lstrip()
    if rest.startswith("."):
        after_dot = rest[1:].lstrip()
        second = _parse_sql_ident(after_dot)
        if second is None:
            return False
        qualifier = ident1
        column, _q2, pos2 = second
        tail = after_dot[pos2:].strip()
    else:
        qualifier = None
        column = ident1
        tail = rest.strip()
    if tail.upper() not in {"", "ASC"}:
        return False
    if column.casefold() != "_row":
        return False
    if expected_qualifier:
        return qualifier is not None and qualifier.casefold() == expected_qualifier.casefold()
    return True


def _has_top_level_aggregate(head_proj_skel: str) -> bool:
    """Return True if a SELECT projection skeleton invokes a non-windowed aggregate function."""
    for m in _SQL_AGGREGATE_CALL_RE.finditer(head_proj_skel):
        after_open = head_proj_skel[m.end() :]
        if re.match(r"\s*\)\s*(?:FILTER\s*\(\s*\)\s*)?OVER\s*\(", after_open, re.IGNORECASE):
            continue
        return True
    return False


def enforce_sql_default_order(
    statement: str,
    *,
    allow_sort: bool,
    single_table_alias: str | None = None,
    has_row_column: bool = True,
) -> tuple[str, bool, str]:
    """Ensure non-aggregate SQL queries keep the application's default ``_row`` order unless user asked to sort.

    Returns ``(rewritten_sql, order_changed, original_order_clause)``.
    ``order_changed`` is True only when a non-default ``ORDER BY`` was actually overridden.
    """
    if allow_sort or not has_row_column or not isinstance(statement, str):
        return statement, False, ""
    stripped = _strip_sql_comments(statement).rstrip()
    trailing_semi = ";" if stripped.endswith(";") else ""
    stmt = stripped.rstrip(";").rstrip()
    if not re.match(r"^\s*SELECT\b", stmt, re.IGNORECASE):
        return statement, False, ""
    skel = _top_level_sql_skeleton(stmt)
    if re.match(r"^\s*SELECT\s+DISTINCT\b", skel, re.IGNORECASE):
        return statement, False, ""
    marks = _top_level_sql_marks(stmt, skeleton=skel)
    if any(kw in {"GROUP", "HAVING", "UNION", "INTERSECT", "EXCEPT"} for kw, _, _ in marks):
        return statement, False, ""
    if _SQL_CLAUSE_SKIP_RE.search(skel):
        return statement, False, ""
    from_span = _from_clause_span(skel)
    from_body = skel[from_span[0] : from_span[1]] if from_span is not None else ""
    has_join = bool(_SQL_JOIN_RE.search(from_body))
    has_comma_join = "," in from_body
    if (has_join or has_comma_join) and (not single_table_alias or _SQL_RIGHT_FULL_JOIN_RE.search(from_body)):
        return statement, False, ""
    head_proj_skel = skel[: (from_span[0] - 4)] if from_span is not None else skel
    if _has_top_level_aggregate(head_proj_skel):
        return statement, False, ""

    row_expr = f"{_quote_sql_ident(single_table_alias)}._row" if single_table_alias else "_row"
    order_mark = next((m for m in reversed(marks) if m[0] == "ORDER"), None)
    limit_mark = next((m for m in marks if m[0] in {"LIMIT", "OFFSET"} and (order_mark is None or m[1] > order_mark[1])), None)
    if order_mark is not None:
        order_end = limit_mark[1] if limit_mark is not None else len(stmt)
        original_expr = stmt[order_mark[2] : order_end].strip()
        if _is_default_row_order(original_expr, expected_qualifier=single_table_alias):
            return statement, False, ""
        rewritten = (
            stmt[: order_mark[1]].rstrip()
            + f" ORDER BY {row_expr} ASC"
            + (" " + stmt[order_end:].lstrip() if order_end < len(stmt) else "")
            + trailing_semi
        )
        return rewritten, True, original_expr

    if limit_mark is not None:
        rewritten = (
            stmt[: limit_mark[1]].rstrip()
            + f" ORDER BY {row_expr} ASC "
            + stmt[limit_mark[1] :].lstrip()
            + trailing_semi
        )
        return rewritten, False, ""
    return f"{stmt} ORDER BY {row_expr} ASC{trailing_semi}", False, ""



__all__ = [
    "SORT_QUERY_PARAM_KEYS",
    "enforce_sql_default_order",
    "extract_prefix_limit",
    "has_explicit_sort_request",
    "is_sort_query_param",
    "parse_cn_or_int",
    "primary_from_table_alias",
    "sql_has_multi_source",
    "strip_unrequested_sort_params",
]
