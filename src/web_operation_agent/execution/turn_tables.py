"""Application-neutral per-turn in-memory SQLite engine and API payload fencing.

Provides:
- ``TurnTables``: an isolated ``:memory:`` SQLite database per turn with strict read-only
  SQL authorizer allowlists, row/column/table caps, 1.5s progress timeout, secret field
  stripping, tie-boundary checking, and bounded ``<DataTable>`` export.
- ``date_range``: explicit Gregorian calendar and rolling-day boundary calculation in the
  application actor's time zone.
- ``redact_api_content``, ``fence_untrusted_data``, ``compose_fenced_lines``, and
  ``program_lines``: recursive credential blanking and untrusted-data fencing.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import json
import math
import re
import secrets
import sqlite3
import time
from zoneinfo import ZoneInfo

from ..privacy import (
    BASELINE_SESSION_HANDOFFS,
    has_unredacted_sensitive_assignment,
    redact_sensitive_assignments,
)


MAX_COLUMNS = 128
MAX_ROWS = 20000
MAX_TABLES = 36
MAX_SQL_ROWS = 200
MAX_SQL_CHARS = 14000
EXPORT_MAX_COLS = 24
EXPORT_MAX_ROWS = 2000
EXPORT_CELL_CHARS = 300
EXPORT_TITLE_CHARS = 120

BEGIN_UNTRUSTED = "BEGIN_UNTRUSTED_APPLICATION_DATA"
END_UNTRUSTED = "END_UNTRUSTED_APPLICATION_DATA"
REDACTED = "[redacted]"

_SETTING_NAMES = ("key", "configKey", "name")
_API_SECRET_KEY = re.compile(
    r"(?i)secret|password|passwd|pwd|private_?key|api_?key|aes_?key|token|credential|"
    r"authorization|sign_?key|mch_?key|^config$|config$"
)
_SECRET_WORD = re.compile(r"密码|口令|密钥|令牌")
_SECRET_PROSE = re.compile(
    r"((?:初始|默认|账号)密码(?:\s*(?:配置|项|值|为|是|[|｜：:=]))+\s*(?:[a-z]+(?:\.[a-z0-9_-]+)+\s*[|｜：:=]\s*)?|"
    r"(?:init[-_]?password|default[-_]?password)(?:\s*[|｜：:=\s])+\s*)"
    r"(?!\[redacted\])([A-Za-z0-9!@#$%^&*._\-]{4,64})",
    re.IGNORECASE,
)
_MARKER = re.compile(r"(BEGIN|END)_UNTRUSTED_")

_FUNCTIONS = frozenset("""
-> ->> abs avg coalesce count date datetime dense_rank first_value glob group_concat
ifnull iif instr json_array_length json_extract json_type julianday lag last_value
lead length like lower ltrim match max min nullif rank replace round row_number
rtrim strftime substr substring sum time total trim typeof unixepoch upper
""".split())
_VIRTUAL_JSON_TABLES = frozenset({"json_each", "json_tree"})
_EPOCH_MS_TIME_COL_RE = re.compile(r"(?:time|date|_at|timestamp|deadline|expire)$", re.IGNORECASE)
_LOCAL_TIME_COL_SUFFIX = "（本地时间）"
_SQL_CLAUSE_STOP_WORDS = frozenset({
    "WHERE", "ON", "USING", "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS",
    "GROUP", "ORDER", "HAVING", "LIMIT", "OFFSET", "UNION", "INTERSECT", "EXCEPT", "SET",
})


def _is_epoch_ms_value(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1_000_000_000_000 <= value <= 9_999_999_999_999


def _extract_top_level_select_items(statement: str) -> list[str]:
    """Return comma-separated projection expressions of the outermost SELECT clause."""
    s = statement
    n = len(s)
    depth = 0
    in_quote: str | None = None
    i = 0
    select_end = -1
    from_start = -1
    while i < n:
        ch = s[i]
        if in_quote is not None:
            if ch == in_quote:
                if i + 1 < n and s[i + 1] == in_quote:
                    i += 2
                    continue
                in_quote = None
            i += 1
            continue
        if ch == "-" and i + 1 < n and s[i + 1] == "-":
            nl = s.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
            continue
        if ch == "/" and i + 1 < n and s[i + 1] == "*":
            end_c = s.find("*/", i + 2)
            i = n if end_c < 0 else end_c + 2
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and (ch.isalpha() or ch == "_"):
            j = i
            while j < n and (s[j].isalnum() or s[j] == "_"):
                j += 1
            word = s[i:j].upper()
            if select_end < 0 and word == "SELECT":
                select_end = j
            elif select_end >= 0 and word in {"FROM", "WHERE", "GROUP", "ORDER", "LIMIT", "UNION", "INTERSECT", "EXCEPT"}:
                from_start = i
                break
            i = j
            continue
        i += 1
    if select_end < 0:
        return []
    proj = s[select_end:(from_start if from_start >= 0 else n)].strip()
    proj = re.sub(r"^(?:DISTINCT|ALL)\b\s*", "", proj, flags=re.IGNORECASE)
    if not proj:
        return []
    items: list[str] = []
    cur: list[str] = []
    depth = 0
    in_quote = None
    i = 0
    while i < len(proj):
        ch = proj[i]
        if in_quote is not None:
            cur.append(ch)
            if ch == in_quote:
                if i + 1 < len(proj) and proj[i + 1] == in_quote:
                    cur.append(proj[i + 1])
                    i += 2
                    continue
                in_quote = None
            i += 1
            continue
        if ch == "-" and i + 1 < len(proj) and proj[i + 1] == "-":
            nl = proj.find("\n", i + 2)
            i = len(proj) if nl < 0 else nl + 1
            continue
        if ch == "/" and i + 1 < len(proj) and proj[i + 1] == "*":
            end_c = proj.find("*/", i + 2)
            i = len(proj) if end_c < 0 else end_c + 2
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            cur.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            items.append("".join(cur).strip())
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _strip_sql_alias(expr: str) -> str:
    """Strip a trailing `AS alias` or bare trailing alias from a SELECT projection item."""
    text = expr.strip()
    m = re.match(r"^(.*?)\s+AS\s+(?:\"[^\"]+\"|`[^`]+`|'[^']+'|\[[^\]]+\]|[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]*)$", text, re.IGNORECASE | re.DOTALL)
    if m:
        return m.group(1).strip()
    m2 = re.match(r"^([A-Za-z0-9_.\"`() ]+?)\s+(?:\"[^\"]+\"|`[^`]+`|[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]*)$", text)
    if m2:
        lhs = m2.group(1).strip()
        if lhs.count("(") == lhs.count(")") and not re.search(r"\b(?:CASE|END|WHEN|THEN|ELSE|AND|OR|NOT|IN|IS|LIKE|BETWEEN)\b$", lhs, re.IGNORECASE):
            return lhs
    return text

TURN_SQL_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "sql",
        "description": (
            "在本轮已读取行表（t1..tN）上执行一条只读 SQLite SELECT 或 WITH 查询，"
            "返回列、至多 200 行、截断标记、引用回执及结果句柄 q1..qN"
            "（可通过 finish(status='done', table_ref='q1') 直出结构化 <DataTable>）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 8000},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}

TURN_TABLES_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "tables",
        "description": "列出本轮已读取的内存行表（t1..tN）、查询句柄（q1..qN）、列与完整性。",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
}

DATE_RANGE_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "date_range",
        "description": (
            "按应用日期及时区换算自然日、周（周一到周日）、月、季度、年或滚动天数。"
            "已发生事项默认截至当天，计划/预算用 scope='planned' 覆盖完整周期；"
            "offset=0 当前、-1 上期、1 下期；近 N 天用 unit='rolling_days' 及 days=N；"
            "起止日期用 unit='range' 及 start_date/end_date（YYYY-MM-DD）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "unit": {
                    "type": "string",
                    "enum": ["day", "week", "month", "quarter", "year", "rolling_days", "range"],
                },
                "offset": {"type": "integer", "minimum": -366, "maximum": 366},
                "scope": {"type": "string", "enum": ["occurred", "planned"]},
                "days": {"type": "integer", "minimum": 1, "maximum": 36600},
                "start_date": {"type": "string", "minLength": 10, "maxLength": 10},
                "end_date": {"type": "string", "minLength": 10, "maxLength": 10},
                "elapsed": {"type": "boolean"},
                "year": {"type": "integer", "minimum": 1, "maximum": 9999},
                "month": {"type": "integer", "minimum": 1, "maximum": 12},
                "weekday": {"type": "integer", "minimum": 1, "maximum": 7},
            },
            "required": ["unit"],
            "additionalProperties": False,
        },
    },
}


class TurnReadError(ValueError):
    """A bounded error suitable for returning as tool feedback."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _blank_secrets(value):
    if isinstance(value, str):
        return _SECRET_PROSE.sub(r"\1" + REDACTED, value)
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            # A number or a flag under such a name is a lifetime or a count, not a secret.
            held = isinstance(item, (str, dict, list)) and bool(item)
            out[key] = REDACTED if held and _API_SECRET_KEY.search(str(key)) else _blank_secrets(item)
        if isinstance(out.get("value"), (str, dict, list)) and out["value"] and any(
            isinstance(out.get(name), str)
            and (_API_SECRET_KEY.search(out[name]) or _SECRET_WORD.search(out[name]))
            for name in _SETTING_NAMES
        ):
            out["value"] = REDACTED
        return out
    if isinstance(value, (list, tuple)):
        return [_blank_secrets(item) for item in value]
    return value


def redact_api_content(value, handoffs=BASELINE_SESSION_HANDOFFS):
    """Deep-copy an application payload with secret fields, handoff params, and tokens redacted."""
    return redact_sensitive_assignments(handoffs.redact(_blank_secrets(value)))


def fence_untrusted_data(text: str) -> str:
    """Wrap application data in untrusted delimiters while defusing embedded marker text."""
    return f"{BEGIN_UNTRUSTED}\n{_MARKER.sub(lambda m: m.group(1) + '-UNTRUSTED-', text)}\n{END_UNTRUSTED}"


def compose_fenced_lines(lines) -> str:
    """Group runs of `(is_data, text)` lines so application data stays fenced."""
    out, run = [], []
    for is_data, text in lines:
        if is_data:
            run.append(text)
            continue
        if run:
            out.append(fence_untrusted_data("\n".join(run)))
            run = []
        out.append(text)
    if run:
        out.append(fence_untrusted_data("\n".join(run)))
    return "\n".join(out)


def program_lines(text: str) -> str:
    """Return program-authored lines preceding the first untrusted data fence."""
    return text.split(BEGIN_UNTRUSTED, 1)[0].rstrip("\n")


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _strip_comments(statement: str) -> str:
    """Remove `--` and `/* */` comments, honouring string literals."""
    out, i, end = [], 0, len(statement)
    while i < end:
        ch = statement[i]
        if ch in "'\"`":
            j = i + 1
            while j < end and (statement[j] != ch or j + 1 < end and statement[j + 1] == ch):
                j += 2 if j + 1 < end and statement[j] == ch and statement[j + 1] == ch else 1
            out.append(statement[i : j + 1])
            i = j + 1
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


_KEYWORDS = re.compile(r"(?i)\bORDER\s+BY\b|\bLIMIT\b|\bOFFSET\b")


def _top_level(statement: str):
    """(keyword, start, end) marks outside parentheses and string literals."""
    marks, depth, i, end = [], 0, 0, len(statement)
    while i < end:
        char = statement[i]
        if char in "'\"`":
            stop = i + 1
            while stop < end and (statement[stop] != char or stop + 1 < end and statement[stop + 1] == char):
                stop += 2 if statement[stop] == char else 1
            i = stop + 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            match = _KEYWORDS.match(statement, i)
            if match is not None:
                marks.append((match.group(0).split()[0].upper(), i, match.end()))
                i = match.end()
                continue
        i += 1
    return marks


def _split_top(text: str):
    parts, depth, start, i = [], 0, 0, 0
    while i < len(text):
        char = text[i]
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return parts


def _split_direction(term: str):
    """Split an ORDER BY term into (key part, direction/NULLS suffix)."""
    t = term.strip()
    if t[:1] in "\"'`[":
        close = {'"': '"', "'": "'", "`": "`", "[": "]"}[t[0]]
        i = 1
        while i < len(t):
            if t[i] == "\\":
                i += 2
                continue
            if t[0] == '"' and t[i : i + 2] == '""':
                i += 2
                continue
            if t[i] == close:
                rest = t[i + 1 :].strip()
                if rest and not re.fullmatch(
                    r"(?i)(?:(?:ASC|DESC)(?:\s+NULLS\s+(?:FIRST|LAST))?|NULLS\s+(?:FIRST|LAST))",
                    rest,
                ):
                    return t, ""
                return t[: i + 1], rest
            i += 1
        return t, ""
    core = re.sub(r"(?i)\s+(?:ASC|DESC)\b(?:\s+NULLS\s+(?:FIRST|LAST)\b)?\s*$", "", t)
    return core.rstrip(), t[len(core.rstrip()) :].strip()


def _order_key(core: str) -> str:
    """Resolve the output-column name for an ORDER BY key."""
    t = core.strip()
    while True:
        m = re.match(r'^(?:"(?:[^"]|"")*"|`[^`]*`|\[[^\]]*\]|[\w]+)\s*\.\s*', t)
        if not m:
            break
        t = t[m.end() :]
    if len(t) >= 2 and t[0] == '"' and t[-1] == '"':
        return t[1:-1].replace('""', '"')
    if len(t) >= 2 and ((t[0] == "`" and t[-1] == "`") or (t[0] == "[" and t[-1] == "]")):
        return t[1:-1]
    return t


def _secret_field(key: str) -> bool:
    return bool(_API_SECRET_KEY.search(key) or _SECRET_WORD.search(key))


def _cell(value):
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if type(value) is int:
        return value if -(2**63) <= value < 2**63 else str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _export_cell(value, handoffs) -> str:
    if value is None:
        raw = ""
    elif isinstance(value, bool):
        raw = "true" if value else "false"
    elif isinstance(value, (int, float)):
        raw = str(value)
    elif isinstance(value, str):
        raw = value
    else:
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    cleaned = redact_sensitive_assignments(redact_api_content(raw, handoffs))
    return " ".join(str(cleaned).split())[:EXPORT_CELL_CHARS]


_NON_SUM_COLUMN = re.compile(
    r"(?:^|[a-z_])(?:id|no|code|sort|status|state|type|sex|level|enable|flag|phone|mobile|zip|postal)$"
    r"|(?:time|date)$"
    r"|^(?:_row|id|no|code|sort|status|state|type|sex|level|enable|flag|phone|mobile)$",
    re.IGNORECASE,
)
_ASCII_LABEL_PREFIX = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,31}$")


def _register_small_table_sums(
    target: set[str],
    columns: list[str] | tuple[str, ...],
    rows: list,
    *,
    is_dict_rows: bool,
    excluded_cols: set[str] | frozenset[str] = frozenset(),
) -> None:
    if not (2 <= len(rows) <= 50):
        return
    for col_idx, col_name in enumerate(columns):
        if (
            not isinstance(col_name, str)
            or col_name.casefold() in excluded_cols
            or col_name.endswith("_label")
            or _NON_SUM_COLUMN.search(col_name)
        ):
            continue
        nums: list[Decimal] = []
        non_numeric = False
        for row in rows:
            val = row.get(col_name) if is_dict_rows else (row[col_idx] if col_idx < len(row) else None)
            if val is None or val == "":
                continue
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                non_numeric = True
                break
            try:
                nums.append(Decimal(str(val)))
            except InvalidOperation:
                non_numeric = True
                break
        if not non_numeric and len(nums) >= 2:
            total_val = sum(nums, Decimal(0))
            target.add(format(total_val.normalize(), "f"))


class TurnTables:
    """One per-turn in-memory SQLite database and receipt namespace, discarded at turn end."""

    def __init__(self, handoffs=BASELINE_SESSION_HANDOFFS, *, time_zone: str | ZoneInfo | None = None):
        self.handoffs = handoffs
        if isinstance(time_zone, ZoneInfo):
            self._zone: ZoneInfo | None = time_zone
        elif isinstance(time_zone, str) and time_zone.strip():
            self._zone = ZoneInfo(time_zone.strip())
        else:
            self._zone = None
        self.connection = sqlite3.connect(":memory:", cached_statements=0)
        self.connection.execute("PRAGMA temp_store=MEMORY")
        self.connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2_000_000)
        self.connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 9000)
        self.connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        self.connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, MAX_COLUMNS + 1)
        self.prefix = secrets.token_hex(6)
        self.receipts: set[str] = set()
        self.tables: dict[str, dict] = {}
        self.queries: dict[str, dict] = {}
        self.table_rows: dict[str, list[dict]] = {}
        self.query_rows: dict[str, list[dict]] = {}
        self.table_units: dict[str, dict[str, tuple[str, ...]]] = {}
        self.table_siblings: dict[str, dict[str, tuple[str, ...]]] = {}
        self.decoded_ascii_labels: set[str] = set()
        self.precomputed_column_sums: set[str] = set()
        self.epoch_ms_columns: dict[str, frozenset[str]] = {}

    def __enter__(self) -> "TurnTables":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        self.connection.close()
        self.receipts.clear()
        self.tables.clear()
        self.queries.clear()
        self.table_rows.clear()
        self.query_rows.clear()
        self.table_units.clear()
        self.table_siblings.clear()
        self.decoded_ascii_labels.clear()
        self.precomputed_column_sums.clear()
        self.epoch_ms_columns.clear()

    def issue_receipt(self) -> str:
        reference = f"ev_{self.prefix}_{len(self.receipts) + 1}"
        self.receipts.add(reference)
        return reference

    def add(
        self,
        *,
        path: str,
        params,
        rows,
        total: int,
        complete: bool,
        published=(),
        column_labels=None,
        code_maps=None,
        unit_meta=None,
        sibling_meta=None,
        table_name: str | None = None,
        already_redacted: bool = False,
    ) -> dict:
        if len(self.tables) >= MAX_TABLES or len(rows) > MAX_ROWS:
            raise TurnReadError("table_limit", "本轮行表已达容量上限。")
        clean_source = rows if already_redacted else redact_api_content(rows, self.handoffs)
        rows = [
            row if isinstance(row, dict) else {"value": row}
            for row in clean_source
        ]
        # SQLite resolves column names case insensitively; keep the first spelling.
        columns, seen = [], {"_row"}
        for row in (*rows, dict.fromkeys(published)):
            for key in row:
                if (
                    isinstance(key, str)
                    and 0 < len(key) <= 100
                    and "\x00" not in key
                    and not _secret_field(key)
                    and key.casefold() not in seen
                ):
                    columns.append(key)
                    seen.add(key.casefold())
                    if len(columns) >= MAX_COLUMNS:
                        break
            if len(columns) >= MAX_COLUMNS:
                break
        raw_columns = list(columns)
        derived_maps: list[tuple[str, str, dict[str, str]]] = []
        if isinstance(code_maps, dict):
            for raw_col in raw_columns:
                cmap = code_maps.get(raw_col)
                if not isinstance(cmap, dict) or not cmap:
                    continue
                label_col = f"{raw_col}_label"
                if (
                    len(columns) < MAX_COLUMNS
                    and label_col.casefold() not in seen
                    and not _secret_field(label_col)
                ):
                    columns.append(label_col)
                    seen.add(label_col.casefold())
                    derived_maps.append((
                        label_col,
                        raw_col.casefold(),
                        {str(k): str(v) for k, v in cmap.items()},
                    ))
        if table_name is not None:
            if not re.fullmatch(r"t\d+(?:_sib\d*)?", table_name) or table_name in self.tables:
                raise TurnReadError("table_limit", "本轮行表名称冲突或非法。")
            name = table_name
        else:
            primary_count = sum(1 for k in self.tables if "_sib" not in k)
            name = f"t{primary_count + 1}"
        field_defs = ", ".join(_quoted(key) for key in ("_row", *columns))
        insert = f"INSERT INTO {name} VALUES ({','.join('?' for _ in range(len(columns) + 1))})"
        folded_keys = [key.casefold() for key in raw_columns]

        def _lookup_code_label(cmap: dict[str, str], raw_val: object) -> str | None:
            if raw_val is None or isinstance(raw_val, (dict, list)):
                return None
            if isinstance(raw_val, bool):
                low = "true" if raw_val else "false"
                if low in cmap:
                    return cmap[low]
            return cmap.get(str(raw_val))

        def values(row):
            folded = {}
            for k, v in row.items():
                folded.setdefault(str(k).casefold(), v)
            base_vals = [_cell(folded.get(key)) for key in folded_keys]
            for _lbl_col, raw_folded, cmap in derived_maps:
                raw_val = folded.get(raw_folded)
                mapped = _lookup_code_label(cmap, raw_val)
                base_vals.append(_cell(mapped))
            return tuple(base_vals)

        try:
            with self.connection:
                self.connection.execute(f"CREATE TABLE {name} ({field_defs})")
                self.connection.executemany(
                    insert,
                    ((index, *values(row)) for index, row in enumerate(rows, 1)),
                )
        except (sqlite3.Error, ValueError, OverflowError) as exc:
            self.connection.execute(f"DROP TABLE IF EXISTS {name}")
            raise TurnReadError("table_unavailable", "未能完整保存这份行表；请缩小读取范围。") from exc
        info = {
            "name": name,
            "receipt": self.issue_receipt(),
            "path": path,
            "params": redact_api_content(params, self.handoffs),
            "columns": columns,
            "row_count": len(rows),
            "total": total,
            "complete": complete,
        }
        if isinstance(column_labels, dict) and column_labels:
            clean_labels = {
                col: str(column_labels[col])[:60]
                for col in raw_columns
                if col in column_labels and column_labels[col]
            }
            for lbl_col, raw_folded, _ in derived_maps:
                orig_col = next((c for c in raw_columns if c.casefold() == raw_folded), "")
                base_lbl = clean_labels.get(orig_col, orig_col)
                if base_lbl:
                    clean_labels[lbl_col] = f"{base_lbl}字典标签"
            if clean_labels:
                info["column_labels"] = clean_labels
        if isinstance(code_maps, dict):
            for cmap in code_maps.values():
                if isinstance(cmap, dict):
                    for raw_lbl in cmap.values():
                        lbl_txt = str(raw_lbl or "").strip()
                        if _ASCII_LABEL_PREFIX.fullmatch(lbl_txt):
                            self.decoded_ascii_labels.add(lbl_txt)
        if complete and 2 <= len(rows) <= 50:
            coded_folded = {
                str(k).casefold()
                for k, v in (code_maps or {}).items()
                if isinstance(v, dict) and v
            }
            _register_small_table_sums(
                self.precomputed_column_sums,
                raw_columns,
                rows,
                is_dict_rows=True,
                excluded_cols=coded_folded,
            )
        self.tables[name] = info
        self.table_rows[name] = [dict(row) for row in rows]
        epoch_cols: set[str] = set()
        for col in raw_columns:
            col_low = col.casefold()
            non_null = [
                row.get(col) for row in rows[:50]
                if isinstance(row, dict) and row.get(col) is not None
            ]
            if not non_null:
                continue
            ms_hits = sum(
                1 for v in non_null
                if isinstance(v, int) and not isinstance(v, bool) and 1_000_000_000_000 <= v <= 9_999_999_999_999
            )
            if ms_hits > 0 and ms_hits * 2 >= len(non_null):
                epoch_cols.add(col_low)
        if epoch_cols:
            self.epoch_ms_columns[name] = frozenset(epoch_cols)
        if isinstance(unit_meta, dict):
            self.table_units[name] = {
                str(k): tuple(str(x) for x in (v or ()) if x)
                for k, v in unit_meta.items()
            }
        if isinstance(sibling_meta, dict):
            self.table_siblings[name] = {
                str(k): tuple(str(x) for x in (v or ()) if x)
                for k, v in sibling_meta.items()
            }
        return info

    def describe(self) -> dict:
        queries = [{k: v for k, v in q.items() if k != "rows"} for q in self.queries.values()]
        return {"tables": list(self.tables.values()), **({"queries": queries} if queries else {})}

    def receipt_for_table_ref(self, ref: str) -> str:
        key = str(ref or "").strip()
        if key in self.queries:
            return str(self.queries[key].get("receipt") or "")
        if key in self.tables:
            return str(self.tables[key].get("receipt") or "")
        return ""

    def export_table(self, ref: str) -> dict:
        if not isinstance(ref, str) or not ref.strip():
            raise TurnReadError("table_not_found", "请提供有效的表格句柄（如 t1 或 q1）。")
        key = ref.strip()
        if key in self.queries:
            entry = self.queries[key]
            raw_cols = list(entry.get("columns") or ())[:EXPORT_MAX_COLS]
            cols = [
                " ".join(redact_sensitive_assignments(redact_api_content(str(col), self.handoffs)).split())[:80]
                for col in raw_cols
            ]
            if not cols or any(not col for col in cols):
                raise TurnReadError("table_unavailable", "该查询结果缺少可导出的列名。")
            raw_rows = list(entry.get("rows") or ())[:EXPORT_MAX_ROWS]
            rows = [
                [_export_cell(row[idx] if idx < len(row) else "", self.handoffs) for idx in range(len(cols))]
                for row in raw_rows
            ]
            total_rows = max(len(rows), int(entry.get("total_rows") or len(rows)))
            title = (
                " ".join(
                    redact_sensitive_assignments(
                        redact_api_content(str(entry.get("title") or key), self.handoffs)
                    ).split()
                )[:EXPORT_TITLE_CHARS]
                or key
            )
            return {"title": title, "columns": cols, "rows": rows, "total_rows": total_rows}
        if key in self.tables:
            info = self.tables[key]
            raw_cols = list(info.get("columns") or ())[:EXPORT_MAX_COLS]
            cols = [
                " ".join(redact_sensitive_assignments(redact_api_content(str(col), self.handoffs)).split())[:80]
                for col in raw_cols
            ]
            if not raw_cols or not cols or any(not col for col in cols):
                raise TurnReadError("table_unavailable", "该行表没有可导出的列。")
            select_cols = ", ".join(_quoted(col) for col in raw_cols)
            cursor = self.connection.execute(
                f"SELECT {select_cols} FROM {key} ORDER BY _row LIMIT ?",
                (EXPORT_MAX_ROWS,),
            )
            rows = [
                [_export_cell(row[idx] if idx < len(row) else "", self.handoffs) for idx in range(len(raw_cols))]
                for row in cursor
            ]
            declared_total = info.get("total")
            total_rows = (
                declared_total
                if isinstance(declared_total, int) and declared_total >= len(rows)
                else len(rows)
            )
            title = (
                " ".join(
                    redact_sensitive_assignments(
                        redact_api_content(str(info.get("path") or key), self.handoffs)
                    ).split()
                )[:EXPORT_TITLE_CHARS]
                or key
            )
            return {"title": title, "columns": cols, "rows": rows, "total_rows": total_rows}
        raise TurnReadError("table_not_found", f"本轮不存在表格或查询结果引用：{key}。")

    def _check_epoch_ms_string_comparison(self, statement: str) -> None:
        if not self.epoch_ms_columns:
            return
        # Map referenced table names and SQL aliases in FROM/JOIN clauses to their loaded table names.
        alias_to_table: dict[str, str] = {}
        referenced_tables: set[str] = set()
        for m in re.finditer(
            r"\b(?:FROM|JOIN)\s+\"?([A-Za-z_][A-Za-z0-9_]*)\"?"
            r"(?:\s+(?:AS\s+)?\"?([A-Za-z_][A-Za-z0-9_]*)\"?)?",
            statement,
            re.IGNORECASE,
        ):
            tname = m.group(1)
            if tname not in self.tables and tname not in self.epoch_ms_columns:
                continue
            referenced_tables.add(tname)
            alias_to_table[tname.casefold()] = tname
            alias = m.group(2)
            if alias and alias.upper() not in {
                "WHERE", "ON", "USING", "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS",
                "GROUP", "ORDER", "HAVING", "LIMIT", "OFFSET", "UNION", "INTERSECT", "EXCEPT", "SET",
            }:
                alias_to_table[alias.casefold()] = tname
        if not referenced_tables:
            referenced_tables = set(self.epoch_ms_columns.keys())
            for t in referenced_tables:
                alias_to_table[t.casefold()] = t

        # Collect epoch-ms columns belonging only to tables referenced by this query.
        scoped_epoch_cols: set[str] = set()
        for t in referenced_tables:
            scoped_epoch_cols.update(self.epoch_ms_columns.get(t, ()))
        if not scoped_epoch_cols:
            return

        iso_lit = r"'\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?'"

        def _is_epoch_for_alias(alias: str | None, col: str) -> bool:
            col_low = col.casefold()
            if alias:
                tbl = alias_to_table.get(alias.casefold())
                if tbl is not None:
                    return col_low in {c.casefold() for c in self.epoch_ms_columns.get(tbl, ())}
                return False
            # Unqualified column: flag only if every referenced table exposing this column
            # has it as epoch-ms and no referenced table has it as a non-epoch column.
            owners = [
                t for t in referenced_tables
                if t in self.tables and col_low in {str(c).casefold() for c in (self.tables[t].get("columns") or ())}
            ]
            if owners:
                return all(col_low in {c.casefold() for c in self.epoch_ms_columns.get(t, ())} for t in owners)
            return any(col_low in {c.casefold() for c in self.epoch_ms_columns.get(t, ())} for t in referenced_tables)

        for col in sorted(scoped_epoch_cols):
            # Detect bare column (or alias.column), including inside parentheses like (endTime < '...'),
            # directly compared against an ISO date string literal.
            pat_fwd = re.compile(
                rf"(?<![A-Za-z0-9_/])(?:(?P<alias>[A-Za-z_][A-Za-z0-9_]*)\.)?\"?{re.escape(col)}\"?\s*"
                rf"(?:<=|>=|<>|!=|<|>|=|\bBETWEEN\b)\s*{iso_lit}",
                re.IGNORECASE,
            )
            pat_rev = re.compile(
                rf"{iso_lit}\s*(?:<=|>=|<>|!=|<|>|=)\s*"
                rf"(?:(?P<alias>[A-Za-z_][A-Za-z0-9_]*)\.)?\"?{re.escape(col)}\"?(?![A-Za-z0-9_/])",
                re.IGNORECASE,
            )
            for pat in (pat_fwd, pat_rev):
                for match in pat.finditer(statement):
                    if _is_epoch_for_alias(match.group("alias"), col):
                        raise TurnReadError(
                            "sql_type_mismatch",
                            f"列 `{col}` 存储的是 13 位毫秒级整型时间戳，在 SQLite 中不能直接与日期字符串比较"
                            "（整数恒小于字符串，会导致结果恒真或全空）。请改为毫秒整型边界比较，"
                            f"或使用 `datetime({col}/1000, 'unixepoch', '+8 hours')` 转换后再比较。",
                        )

    def query(self, statement: str, *, preserve_default_order: bool = False) -> dict:
        if not isinstance(statement, str) or not re.match(r"\s*(?:SELECT|WITH)\b", statement, re.IGNORECASE):
            raise TurnReadError("sql_refused", "只接受一条 SQLite SELECT 或 WITH 查询。")
        self._check_epoch_ms_string_comparison(statement)
        order_enforced = False
        default_order_applied = False
        original_order = ""
        if preserve_default_order:
            from .list_order import (
                _strip_sql_comments as _strip_order_comments,
                _top_level_sql_skeleton,
                enforce_sql_default_order,
                primary_from_table_alias,
                sql_has_multi_source,
            )

            clean_for_refs = _top_level_sql_skeleton(_strip_order_comments(statement))
            referenced = [t for t in self.tables if re.search(rf"\b{re.escape(t)}\b", clean_for_refs, re.IGNORECASE)]
            primary_alias, has_explicit_alias = primary_from_table_alias(statement, self.tables.keys())
            multi_source = sql_has_multi_source(statement)
            alias_for_order = primary_alias if (has_explicit_alias or multi_source or len(referenced) > 1) else None
            before_rewrite = statement
            statement, order_enforced, original_order = enforce_sql_default_order(
                statement,
                allow_sort=False,
                single_table_alias=alias_for_order,
                has_row_column=(primary_alias is not None),
            )
            default_order_applied = order_enforced or (statement != before_rewrite)
        deadline = time.monotonic() + 1.5
        expired = False
        sources: set[str] = set()

        def authorize(action, first, second, database, _trigger):
            if action == sqlite3.SQLITE_SELECT:
                return sqlite3.SQLITE_OK
            if (
                action == sqlite3.SQLITE_READ
                and database in {"main", None}
                and str(first).casefold() in _VIRTUAL_JSON_TABLES
            ):
                return sqlite3.SQLITE_OK
            if (
                action == sqlite3.SQLITE_READ
                and database in {"main", None}
                and str(first).casefold() in {name.casefold() for name in self.tables}
            ):
                sources.add(first)
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION and second in _FUNCTIONS:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        def progress():
            nonlocal expired
            expired = time.monotonic() >= deadline
            return int(expired)

        conn = self.connection
        conn.set_authorizer(authorize)
        conn.set_progress_handler(progress, 500)
        try:
            cursor = conn.execute(statement)
            columns = [item[0] for item in cursor.description]
            result = []
            export_rows = []
            total_rows = 0
            size = 0
            truncated = False
            for row in cursor:
                safe_row = [
                    value.hex() if isinstance(value, bytes) else value
                    for value in redact_api_content(list(row), self.handoffs)
                ]
                total_rows += 1
                if len(export_rows) < EXPORT_MAX_ROWS:
                    export_rows.append(safe_row)
                if not truncated:
                    size += len(json.dumps(safe_row, ensure_ascii=False))
                    if len(result) >= MAX_SQL_ROWS or size > MAX_SQL_CHARS:
                        truncated = True
                    else:
                        result.append(safe_row)
                elif len(export_rows) >= EXPORT_MAX_ROWS:
                    if total_rows >= EXPORT_MAX_ROWS + 500:
                        break
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorname", "SQLITE_ERROR")
            raise TurnReadError(
                "sql_timeout" if expired else "sql_refused",
                "查询超过本轮计算时限。"
                if expired
                else f"查询未执行或未能完成（{code}）；核对语句、表和列。",
            ) from exc
        finally:
            conn.set_progress_handler(None, 0)
            conn.set_authorizer(None)
        if not sources or any(_secret_field(col) for col in columns):
            raise TurnReadError("sql_refused", "查询必须读取本轮行表，且不能输出凭据字段。")
        qname = f"q{len(self.queries) + 1}"
        receipt = self.issue_receipt()
        out = {
            "name": qname,
            "table_ref": qname,
            "receipt": receipt,
            "columns": columns,
            "rows": result,
            "returned_rows": len(result),
            "truncated": truncated,
            "sources": [self.tables[name]["receipt"] for name in sorted(sources)],
            "sources_complete": all(self.tables[name]["complete"] for name in sources),
        }
        tie = None if default_order_applied else self._tie_boundary(conn, statement, authorize, deadline)
        if tie is not None:
            out["tie"] = tie
            rows_out = out["rows"]
            verified = tie["complete"] and out["sources_complete"] and not truncated
            if tie["tied"]:
                extra = [row for row in tie["extra_rows"] if row not in rows_out]
                extra = extra[: max(0, MAX_SQL_ROWS - len(rows_out))]
                out["rows"] = rows_out = rows_out + extra
                out["returned_rows"] = len(rows_out)
                for row in extra:
                    if len(export_rows) < EXPORT_MAX_ROWS and row not in export_rows:
                        export_rows.append(row)
                total_rows = max(total_rows, len(export_rows))
                group = "该并列组共" + str(tie["group_rows"]) + "行" if tie.get("group_rows") else "并列组行数未知"
                out["tie_note"] = (
                    f"第 {tie['at']} 行与后续行按排序键同值并列，{group}，已按上限返回 {len(extra)} 行。"
                    if verified
                    else f"第 {tie['at']} 行与后续行同值并列；并列组未读全或来源未读全，排名与并列均标为未查全。"
                )
            elif not verified:
                reason = "来源行表未读全或结果已截断，" if (not out["sources_complete"] or truncated) else ""
                out["tie_note"] = f"{reason}第 {tie['at']} 行之外无法核对并列；排名与并列均标为未查全。"
        else:
            extremum_note = self._scalar_extremum_note(conn, statement, sources, result, authorize, deadline)
            if extremum_note:
                out["tie_note"] = extremum_note
        source_paths = [str(self.tables[name].get("path") or name) for name in sorted(sources)]
        title = " / ".join(dict.fromkeys(source_paths)) if source_paths else qname
        source_table = next(iter(sources)) if len(sources) == 1 else ""
        self.queries[qname] = {
            "name": qname,
            "receipt": receipt,
            "title": title[:EXPORT_TITLE_CHARS],
            "path": source_paths[0] if len(source_paths) == 1 else "",
            "source_table": source_table,
            "sql": statement,
            "columns": list(columns),
            "rows": export_rows,
            "row_count": len(export_rows),
            "total_rows": max(total_rows, len(export_rows)),
            "sources": out["sources"],
            "sources_complete": out["sources_complete"],
        }
        self.query_rows[qname] = self._materialize_query_rows(columns, export_rows, source_table)
        if order_enforced:
            out["order_enforced"] = True
            out["original_order"] = original_order
        if out["sources_complete"] and not truncated and 2 <= len(out["rows"]) <= 50:
            _register_small_table_sums(
                self.precomputed_column_sums,
                columns,
                out["rows"],
                is_dict_rows=False,
            )
        if self._zone is not None and self.epoch_ms_columns and out["columns"]:
            disp_cols, disp_rows = self._append_epoch_ms_local_time_columns(
                statement, sources, out["columns"], out["rows"],
            )
            out["columns"] = disp_cols
            out["rows"] = disp_rows
        return out

    def _append_epoch_ms_local_time_columns(
        self,
        statement: str,
        sources: set[str],
        columns: list[str],
        rows: list[list],
    ) -> tuple[list[str], list[list]]:
        zone = self._zone
        if zone is None or not columns:
            return columns, rows
        ref_tables_cf = {t.casefold(): t for t in sources if t in self.epoch_ms_columns}
        if not ref_tables_cf:
            return columns, rows
        ref_tables = set(ref_tables_cf.values())
        alias_to_table: dict[str, str] = dict(ref_tables_cf)
        for m in re.finditer(
            r"\b(?:FROM|JOIN)\s+\"?([A-Za-z_][A-Za-z0-9_]*)\"?"
            r"(?:\s+(?:AS\s+)?\"?([A-Za-z_][A-Za-z0-9_]*)\"?)?",
            statement,
            re.IGNORECASE,
        ):
            tname_canon = ref_tables_cf.get(m.group(1).casefold())
            if tname_canon is None:
                continue
            alias = m.group(2)
            if alias and alias.upper() not in _SQL_CLAUSE_STOP_WORDS:
                alias_to_table[alias.casefold()] = tname_canon

        def _table_epoch_time_cols(tname: str) -> set[str]:
            return {
                c.casefold()
                for c in self.epoch_ms_columns.get(tname, ())
                if _EPOCH_MS_TIME_COL_RE.search(c)
            }

        scoped_epoch_time_cols: set[str] = set()
        for t in ref_tables:
            scoped_epoch_time_cols.update(_table_epoch_time_cols(t))
        if not scoped_epoch_time_cols:
            return columns, rows

        def _ident_is_epoch_ms(alias: str | None, col: str) -> bool:
            col_low = col.strip('"`[] ').casefold()
            if not col_low or not _EPOCH_MS_TIME_COL_RE.search(col_low):
                return False
            if alias:
                tbl = alias_to_table.get(alias.strip('"`[] ').casefold())
                if tbl is not None:
                    return col_low in _table_epoch_time_cols(tbl)
            return col_low in scoped_epoch_time_cols

        proj_items = _extract_top_level_select_items(statement)
        has_star = any(item == "*" or item.endswith(".*") for item in proj_items)
        use_proj_map = (not has_star) and len(proj_items) == len(columns)

        bare_col_re = re.compile(
            r"^(?:(?P<alias>\"[^\"]+\"|`[^`]+`|[A-Za-z_][A-Za-z0-9_]*)\.)?"
            r"(?P<col>\"[^\"]+\"|`[^`]+`|[A-Za-z_][A-Za-z0-9_]*)$"
        )
        minmax_re = re.compile(
            r"^(?:MIN|MAX)\(\s*(?:DISTINCT\s+)?"
            r"(?:(?P<alias>\"[^\"]+\"|`[^`]+`|[A-Za-z_][A-Za-z0-9_]*)\.)?"
            r"(?P<col>\"[^\"]+\"|`[^`]+`|[A-Za-z_][A-Za-z0-9_]*)\s*\)$",
            re.IGNORECASE,
        )

        traceable_indices: list[int] = []
        existing_cf = {str(c).casefold() for c in columns}
        for idx, col_name in enumerate(columns):
            col_str = str(col_name)
            if col_str.endswith(_LOCAL_TIME_COL_SUFFIX):
                continue
            if f"{col_str}{_LOCAL_TIME_COL_SUFFIX}".casefold() in existing_cf:
                continue
            traced = False
            if use_proj_map:
                base_expr = _strip_sql_alias(proj_items[idx])
                m_bare = bare_col_re.match(base_expr)
                m_agg = minmax_re.match(base_expr) if m_bare is None else None
                if m_bare is not None:
                    traced = _ident_is_epoch_ms(m_bare.group("alias"), m_bare.group("col"))
                elif m_agg is not None:
                    traced = _ident_is_epoch_ms(m_agg.group("alias"), m_agg.group("col"))
            else:
                traced = _ident_is_epoch_ms(None, col_str)
                if not traced:
                    m_agg = minmax_re.match(col_str.strip())
                    if m_agg is not None:
                        traced = _ident_is_epoch_ms(m_agg.group("alias"), m_agg.group("col"))
            if not traced:
                continue
            non_null_vals = [row[idx] for row in rows if idx < len(row) and row[idx] is not None]
            if non_null_vals and not all(_is_epoch_ms_value(v) for v in non_null_vals):
                continue
            traceable_indices.append(idx)

        if not traceable_indices:
            return columns, rows

        trace_set = set(traceable_indices)
        new_cols: list[str] = []
        for idx, col_name in enumerate(columns):
            new_cols.append(col_name)
            if idx in trace_set:
                new_cols.append(f"{col_name}{_LOCAL_TIME_COL_SUFFIX}")

        new_rows: list[list] = []
        for row in rows:
            expanded: list = []
            for idx, val in enumerate(row):
                expanded.append(val)
                if idx in trace_set:
                    if _is_epoch_ms_value(val):
                        expanded.append(datetime.fromtimestamp(val / 1000, zone).strftime("%Y-%m-%d %H:%M:%S"))
                    else:
                        expanded.append(None)
            new_rows.append(expanded)
        return new_cols, new_rows

    def _materialize_query_rows(
        self,
        columns: list[str],
        rows: list[list],
        source_table: str,
    ) -> list[dict]:
        """Map query output rows back to source row dicts when possible (preserving order)."""
        src_rows = self.table_rows.get(source_table, ()) if source_table else ()
        by_id: dict[str, dict] = {}
        for r in src_rows:
            if isinstance(r, dict) and r.get("id") is not None and not isinstance(r.get("id"), bool):
                key = str(r["id"])
                if key not in by_id:
                    by_id[key] = r
        id_col = next((i for i, col in enumerate(columns) if col == "id"), None)
        row_col = next((i for i, col in enumerate(columns) if col == "_row"), None)
        out: list[dict] = []
        for raw_row in rows:
            item = {columns[i]: raw_row[i] for i in range(min(len(columns), len(raw_row)))}
            enriched: dict | None = None
            if row_col is not None and row_col < len(raw_row):
                rnum = raw_row[row_col]
                if isinstance(rnum, int) and 1 <= rnum <= len(src_rows):
                    enriched = src_rows[rnum - 1]
            elif id_col is not None and id_col < len(raw_row):
                rid = raw_row[id_col]
                if rid is not None:
                    enriched = by_id.get(str(rid))
            out.append({**enriched, **item} if isinstance(enriched, dict) else item)
        return out

    def rows_for_ref(self, ref: str) -> tuple[list[dict], dict] | None:
        """Return ordered row dicts and metadata for a ``tK`` or ``qM`` handle."""
        key = str(ref or "").strip()
        if key in self.queries:
            return list(self.query_rows.get(key) or ()), dict(self.queries[key])
        if key in self.tables:
            return list(self.table_rows.get(key) or ()), dict(self.tables[key])
        return None

    def latest_list_tables(self) -> list[tuple[str, list[dict], dict]]:
        """Return query handles and base tables with >= 1 row in reverse chronological order."""
        out: list[tuple[str, list[dict], dict]] = []
        for qname in reversed(list(self.queries)):
            rows = self.query_rows.get(qname) or []
            if rows:
                out.append((qname, rows, dict(self.queries[qname])))
        for tname in reversed(list(self.tables)):
            rows = self.table_rows.get(tname) or []
            if rows:
                out.append((tname, rows, dict(self.tables[tname])))
        return out

    def _scalar_extremum_note(self, conn, statement, sources, rows_out, authorize, deadline) -> str:
        """Remind the caller when scalar MIN/MAX matches multiple rows."""
        if len(sources) != 1 or len(rows_out) != 1 or not rows_out[0]:
            return ""
        stmt = _strip_comments(statement).rstrip().rstrip(";").rstrip()
        if re.search(r"\bGROUP\s+BY\b", stmt, re.IGNORECASE):
            return ""
        stmt = re.sub(r"(?is)\s+(?:ORDER\s+BY\b.*|LIMIT\s+\d+(?:\s*,\s*\d+|\s+OFFSET\s+\d+)?)\s*$", "", stmt)
        m = re.match(
            r"(?is)^\s*SELECT\s+(?:MIN|MAX)\s*\(\s*"
            r"((?:[A-Za-z_][A-Za-z0-9_]*\.)?(?:[A-Za-z_][A-Za-z0-9_]*|\"[^\"]+\"))\s*\)"
            r"(?:\s+(?:AS\s+)?(?:\"[^\"]+\"|[A-Za-z_][A-Za-z0-9_]*))?\s+FROM\s+([A-Za-z_][A-Za-z0-9_]*)"
            r"(?:\s+(?:AS\s+)?(?!WHERE\b|GROUP\b|ORDER\b|LIMIT\b)([A-Za-z_][A-Za-z0-9_]*))?"
            r"(?:\s+WHERE\s+(.+))?\s*$",
            stmt,
        )
        if m is None:
            return ""
        col, table, alias, where = m.group(1), m.group(2), m.group(3), m.group(4)
        value = rows_out[0][0]
        if value is None or table.casefold() not in {name.casefold() for name in self.tables}:
            return ""
        from_clause = f"{table} {alias}" if alias else table
        sql = f"SELECT COUNT(*) FROM {from_clause} WHERE ({col}) = ?" + (f" AND ({where})" if where else "")
        conn.set_authorizer(authorize)
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 500)
        try:
            count = conn.execute(sql, (value,)).fetchone()[0]
        except sqlite3.Error:
            return ""
        finally:
            conn.set_progress_handler(None, 0)
            conn.set_authorizer(None)
        return (
            f"该极值对应的记录在本轮行表中共有 {count} 行同值并列；若需列出对应记录，须完整给出全部 {count} 行并列项。"
            if isinstance(count, int) and count >= 2
            else ""
        )

    def _tie_boundary(self, conn, statement, authorize, deadline):
        """Top-level ``ORDER BY <terms> LIMIT <k>`` tie probe."""
        stmt = _strip_comments(statement).rstrip().rstrip(";").rstrip()
        marks = _top_level(stmt)
        order = next((m for m in reversed(marks) if m[0] == "ORDER"), None)
        limit = next((m for m in reversed(marks) if m[0] == "LIMIT"), None)
        if order is None or limit is None or order[1] > limit[1]:
            return None

        def mark(complete, **fields):
            return {
                "at": start + k,
                "tied": False,
                "complete": complete,
                "extra_rows": [],
                "group_rows": None,
                **fields,
            }

        offset = next((m for m in reversed(marks) if m[0] == "OFFSET" and m[1] > limit[1]), None)
        limit_end = offset[1] if offset is not None else len(stmt)
        m = re.match(r"\s*([0-9]+)\s*$", stmt[limit[2] : limit_end])
        comma = re.match(r"\s*([0-9]+)\s*,\s*([0-9]+)\s*$", stmt[limit[2] : limit_end])
        start = k = 0
        if m is not None:
            k = int(m.group(1))
        elif comma is not None:
            start, k = int(comma.group(1)), int(comma.group(2))
        else:
            return None
        if offset is not None:
            if not re.fullmatch(r"\s*[0-9]+\s*", stmt[offset[2] :]):
                return mark(False, unchecked=True)
            start += int(stmt[offset[2] :].strip())
        if k < 1 or k >= MAX_SQL_ROWS:
            return None
        unchecked = mark(False, unchecked=True)
        if start + k >= MAX_SQL_ROWS:
            return mark(False, unreachable=True)
        order_text = stmt[order[2] : limit[1]]
        terms_full = [t.strip() for t in _split_top(order_text) if t.strip()]
        parsed = [_split_direction(t) for t in terms_full]
        terms = [core for core, _suffix in parsed]
        if not terms or not all(terms):
            return unchecked
        inner = stmt[: order[1]].strip()
        if not re.match(r"(?is)^(?:SELECT|WITH)\b", inner):
            return unchecked
        wrap_terms = []
        for core, suffix in parsed:
            direction = f" {suffix}" if suffix else ""
            if re.fullmatch(r"[0-9]+", core.strip()):
                wrap_terms.append(core.strip() + direction)
            else:
                wrap_terms.append('"' + _order_key(core).replace('"', '""') + '"' + direction)

        def probe(n):
            conn.set_authorizer(authorize)
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 500)
            try:
                cursor = conn.execute(
                    f"SELECT * FROM ({inner}) ORDER BY {', '.join(wrap_terms)} LIMIT {n}"
                )
                cols = [item[0] for item in cursor.description]
                return cols, cursor.fetchall()
            except sqlite3.Error:
                return None, None
            finally:
                conn.set_progress_handler(None, 0)
                conn.set_authorizer(None)

        probe_cols, rows = probe(start + k + 1)
        if rows is None:
            return unchecked
        if len(rows) <= start + k:
            return mark(True)
        lowered = {}
        for i, col in enumerate(probe_cols):
            lowered.setdefault(col.casefold(), i)
        tie_terms = list(terms)
        while len(tie_terms) >= 2:
            tail = tie_terms[-1].strip()
            if not re.fullmatch(r"[0-9]+", tail) and _order_key(tail).casefold() in {"id", "_row"}:
                tie_terms.pop()
            else:
                break
        idx = []
        for term in tie_terms:
            if re.fullmatch(r"[0-9]+", term.strip()):
                idx.append(int(term.strip()) - 1)
            else:
                key = _order_key(term).casefold()
                if key in lowered:
                    idx.append(lowered[key])
                else:
                    return unchecked
        if any(i < 0 or i >= len(probe_cols) for i in idx):
            return unchecked
        key_fn = lambda row: tuple(row[i] for i in idx)  # noqa: E731
        boundary = key_fn(rows[start + k - 1])
        if key_fn(rows[start + k]) != boundary:
            return mark(True)
        leading = start > 0 and key_fn(rows[start - 1]) == boundary
        _, widened = probe(MAX_SQL_ROWS + 1)
        if widened is None:
            return mark(False, tied=True)
        same = [row for row in widened if key_fn(row) == boundary]
        ended = len(widened) <= MAX_SQL_ROWS or key_fn(widened[-1]) != boundary
        extra = [
            redact_api_content(list(row), self.handoffs)
            for row in widened[start + k :]
            if key_fn(row) == boundary
        ]
        return {
            "at": start + k,
            "tied": True,
            "complete": ended and not leading,
            "extra_rows": extra,
            "group_rows": len(same),
            "leading_group": leading,
        }

    def validate_delivery(self, answer: str, items) -> None:
        if any(
            has_unredacted_sensitive_assignment(value) or self.handoffs.has_unredacted(value)
            for value in (answer, *(item["item"] for item in items))
        ):
            raise TurnReadError("delivery_sensitive", "交付内容含凭据；删去后重新交付。")
        for item in items:
            if item.get("kind") == "page":
                continue
            if item["status"] == "delivered" and not item["receipts"]:
                raise TurnReadError("delivery_missing_receipt", "已交付项必须引用至少一份本轮回执。")
            if any(ref not in self.receipts for ref in item["receipts"]):
                raise TurnReadError("delivery_foreign_receipt", "有回执不存在或不属于本轮；请用本轮工具返回的编号。")


def date_range(
    *,
    today: str,
    zone: str,
    unit: str,
    offset: int = 0,
    elapsed: bool | None = None,
    year: int | None = None,
    month: int | None = None,
    weekday: int | None = None,
    scope: str = "occurred",
    days: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """Resolve explicit Gregorian boundaries in the application actor's time zone."""
    if type(offset) is not int or not -366 <= offset <= 366:
        raise TurnReadError("date_range", "日期偏移超出范围。")
    try:
        anchor = date.fromisoformat(today)
        tz = ZoneInfo(zone)
        if scope not in {"occurred", "planned"} or elapsed is not None and type(elapsed) is not bool:
            raise ValueError()
        explicit = start_date is not None or end_date is not None
        if explicit != (unit == "range") or (days is not None) != (unit == "rolling_days"):
            raise ValueError()
        if unit in {"range", "rolling_days"} and (
            offset or year is not None or month is not None or weekday is not None
        ):
            raise ValueError()
        if weekday is not None and (unit != "week" or type(weekday) is not int or not 1 <= weekday <= 7):
            raise ValueError()
        if unit == "range":
            start = date.fromisoformat(start_date)
            stop = date.fromisoformat(end_date) + timedelta(days=1)
            if start >= stop:
                raise ValueError()
        elif unit == "rolling_days":
            if type(days) is not int or not 1 <= days <= 36600:
                raise ValueError()
            start = anchor - timedelta(days=days - 1)
            stop = anchor + timedelta(days=1)
        elif year is not None or month is not None:
            if offset or weekday is not None:
                raise ValueError()
            if unit == "year" and month is None:
                start = date(year, 1, 1)
            elif unit == "month" and month is not None:
                start = date(year if year is not None else anchor.year, month, 1)
            else:
                raise ValueError()
        elif unit == "day":
            start = anchor + timedelta(days=offset)
        elif unit == "week":
            start = anchor - timedelta(days=anchor.weekday()) + timedelta(weeks=offset)
        elif unit in {"month", "quarter", "year"}:
            stride = {"month": 1, "quarter": 3, "year": 12}[unit]
            serial = anchor.year * 12 + (anchor.month - 1) // stride * stride + offset * stride
            start = date(serial // 12, serial % 12 + 1, 1)
        else:
            raise ValueError()
        if unit in {"range", "rolling_days"}:
            pass
        elif weekday is not None:
            start += timedelta(days=weekday - 1)
            stop = start + timedelta(days=1)
        elif unit in {"day", "week"}:
            stop = start + timedelta(days=1 if unit == "day" else 7)
        else:
            serial = start.year * 12 + start.month - 1 + {"month": 1, "quarter": 3, "year": 12}[unit]
            stop = date(serial // 12, serial % 12 + 1, 1)
        to_today = scope == "occurred" if elapsed is None else elapsed
        if to_today and not explicit and weekday is None and start <= anchor < stop:
            stop = anchor + timedelta(days=1)
        begin_dt = datetime(start.year, start.month, start.day, tzinfo=tz)
        stop_dt = datetime(stop.year, stop.month, stop.day, tzinfo=tz)
    except (ValueError, OverflowError, TypeError) as exc:
        raise TurnReadError("date_range", "日期或口径无效；请核对年份、月份和周期。") from exc
    return {
        "start": start.isoformat(),
        "end_inclusive": (stop - timedelta(days=1)).isoformat(),
        "end_exclusive": stop.isoformat(),
        "start_ms": int(begin_dt.timestamp() * 1000),
        "end_exclusive_ms": int(stop_dt.timestamp() * 1000),
        "time_zone": zone,
    }


__all__ = [
    "BEGIN_UNTRUSTED",
    "DATE_RANGE_TOOL_SCHEMA",
    "END_UNTRUSTED",
    "EXPORT_CELL_CHARS",
    "EXPORT_MAX_COLS",
    "EXPORT_MAX_ROWS",
    "EXPORT_TITLE_CHARS",
    "MAX_COLUMNS",
    "MAX_ROWS",
    "MAX_SQL_CHARS",
    "MAX_SQL_ROWS",
    "MAX_TABLES",
    "REDACTED",
    "TURN_SQL_TOOL_SCHEMA",
    "TURN_TABLES_TOOL_SCHEMA",
    "TurnReadError",
    "TurnTables",
    "compose_fenced_lines",
    "date_range",
    "fence_untrusted_data",
    "program_lines",
    "redact_api_content",
]
