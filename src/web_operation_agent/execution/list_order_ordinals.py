"""Cross-turn ordinal reference resolution and row-identity extraction for list_order."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import re
from typing import Any

from .list_order_sql import _ITEM_UNIT, parse_cn_or_int

#: Ordinal reference expressions: reverse ordinal, last item, positive/non-positive ordinal, head item.
_REVERSE_ORDINAL_RE = re.compile(
    rf"倒数\s*第\s*([零〇一二三四五六七八九十两百\d]+)\s*{_ITEM_UNIT}?"
)
_LAST_ORDINAL_RE = re.compile(
    rf"最后\s*(?:一|1)?\s*({_ITEM_UNIT})"
)
_FORWARD_ORDINAL_RE = re.compile(
    rf"第\s*(-?\d+|[零〇一二三四五六七八九十两百]+)\s*({_ITEM_UNIT})?"
)
_FIRST_ORDINAL_RE = re.compile(
    rf"(?:首|头一)\s*({_ITEM_UNIT})"
)

#: Nouns immediately following "第 N" that are NOT list-item ordinal references.
_NON_LIST_ORDINAL_FOLLOW = re.compile(
    r"^\s*(?:季度?|季|周|星期|天|日|月|年|小时|分钟|秒|页|步|阶段|期|轮|级|层|次|遍|回|天内|版|节|章|题"
    r"|号|卷|册|款|档|套|批|类|车间|部门|分部|事业部|工厂|仓库|分厂|分店|门店|医院|中学|小学|大学|楼|栋|号楼)"
)

#: Preceding cues indicating "第 N" is part of a document/voucher serial (e.g. "记字第2号").
_DOC_SERIAL_PRECEDING_RE = re.compile(r"(?:字|编号|流水)\s*$")
_DOC_NOUN_PRECEDING_RE = re.compile(r"(?:凭证|单据|发票|合同|文件|通知|公告|卷|册)\s*$")

#: Preceding cues indicating "第 N" expresses a metric ranking rather than an ordinal in the prior list.
_RANKING_PRECEDING_RE = re.compile(
    r"(?:排在?|排名在?|排行|位列|名列|列居|居于?|排到|占|排第)\s*$"
)
_RANKING_METRIC_CONTEXT_RE = re.compile(
    r"(?:金额|数量|销量|营收|收入|利润|成本|费用|总额|合计|得分|分数|成绩|权重|比例|占比|排序)"
    r"[^，。；！？?\n]{0,8}$"
)


#: Preferred generic display column keys ordered from most human-meaningful to fallback identifiers.
_DISPLAY_KEYS_PRIORITY: tuple[str, ...] = (
    "name",
    "title",
    "subject",
    "nickname",
    "realName",
    "fullName",
    "userName",
    "username",
    "label",
    "no",
    "code",
    "number",
    "sn",
)
_DISPLAY_KEY_SUFFIX_RE = re.compile(r"(?:Name|Title|Subject|No|Code)$")

_ID_KEY_EXACT = frozenset({"id"})
_SKIP_IDENTITY_KEY_RE = re.compile(
    r"(?:time|date|remark|memo|desc|description|status|state|type|sort|deleted|tenant|"
    r"creator|updater|createby|updateby|avatar|url|pic|image|logo|token|secret|password)",
    re.IGNORECASE,
)
_ALIAS_KEY_RE = re.compile(
    r"^(?:id|no|code|sn|number|name|title|subject|nickname|username|mobile|phone|email)$"
    r"|(?:Name|Title|Subject|No|Code|Number|Sn|Plate)$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class DeliveredListItem:
    """One row inside a program-owned delivered list snapshot."""

    position: int
    record_id: str
    display: str
    aliases: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "record_id": self.record_id,
            "display": self.display,
            "aliases": list(self.aliases),
        }

    @classmethod
    def from_dict(cls, raw: object) -> "DeliveredListItem":
        if not isinstance(raw, dict):
            raise ValueError("delivered list item must be an object")
        pos = raw.get("position")
        if isinstance(pos, bool) or not isinstance(pos, int) or pos < 1:
            raise ValueError("delivered list item position must be a positive integer")
        record_id = str(raw.get("record_id") or "").strip()[:120]
        display = str(raw.get("display") or "").strip()[:240]
        if not record_id and not display:
            raise ValueError("delivered list item requires record_id or display")
        raw_aliases = raw.get("aliases") or ()
        if not isinstance(raw_aliases, (list, tuple)):
            raise ValueError("delivered list item aliases must be a list")
        aliases = tuple(
            dict.fromkeys(
                str(a).strip()[:200]
                for a in raw_aliases[:8]
                if isinstance(a, (str, int)) and not isinstance(a, bool) and str(a).strip()
            )
        )
        return cls(position=pos, record_id=record_id, display=display, aliases=aliases)


@dataclass(frozen=True, slots=True)
class DeliveredList:
    """Authoritative server snapshot of the rows delivered in a list answer."""

    entity: str
    source_path: str
    label: str
    total_rows: int
    ordered_by_user: bool
    items: tuple[DeliveredListItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity": self.entity[:120],
            "source_path": self.source_path[:240],
            "label": self.label[:200],
            "total_rows": max(len(self.items), int(self.total_rows)),
            "ordered_by_user": bool(self.ordered_by_user),
            "items": [item.to_dict() for item in self.items[:50]],
        }

    @classmethod
    def from_dict(cls, raw: object) -> "DeliveredList":
        if not isinstance(raw, dict):
            raise ValueError("delivered list must be an object")
        raw_items = raw.get("items")
        if not isinstance(raw_items, (list, tuple)) or not raw_items or len(raw_items) > 50:
            raise ValueError("delivered list requires 1 to 50 items")
        items = tuple(DeliveredListItem.from_dict(item) for item in raw_items)
        total_rows = raw.get("total_rows", len(items))
        if isinstance(total_rows, bool) or not isinstance(total_rows, int) or total_rows < 0:
            raise ValueError("delivered list total_rows is invalid")
        ordered_by_user = raw.get("ordered_by_user", False)
        if not isinstance(ordered_by_user, bool):
            raise ValueError("delivered list ordered_by_user must be boolean")
        return cls(
            entity=str(raw.get("entity") or "").strip()[:120],
            source_path=str(raw.get("source_path") or "").strip()[:240],
            label=str(raw.get("label") or "").strip()[:200],
            total_rows=max(len(items), total_rows),
            ordered_by_user=ordered_by_user,
            items=items,
        )


@dataclass(frozen=True, slots=True)
class OrdinalReference:
    """One parsed ordinal reference in user prose (e.g. '第 2 个', '最后一个')."""

    raw_phrase: str
    position: int
    from_end: bool = False


@dataclass(frozen=True, slots=True)
class OrdinalResolution:
    """Program resolution result for an ``OrdinalReference`` against ``DeliveredList``."""

    status: str  # "bound" | "missing_list" | "out_of_range"
    reference: OrdinalReference
    item: DeliveredListItem | None = None
    delivered_list: DeliveredList | None = None
    resolved_position: int | None = None


def parse_ordinal_reference(prompt: object) -> OrdinalReference | None:
    """Parse an unambiguous list-item ordinal reference from user prose, else return None."""
    if not isinstance(prompt, str):
        return None
    text = prompt.strip()
    if not text:
        return None

    m_rev = _REVERSE_ORDINAL_RE.search(text)
    if m_rev is not None:
        after = text[m_rev.end() :]
        if not _NON_LIST_ORDINAL_FOLLOW.match(after):
            num = parse_cn_or_int(m_rev.group(1))
            if num is not None:
                return OrdinalReference(raw_phrase=m_rev.group(0).strip(), position=num, from_end=True)

    m_last = _LAST_ORDINAL_RE.search(text)
    if m_last is not None:
        after = text[m_last.end() :]
        if not _NON_LIST_ORDINAL_FOLLOW.match(after) and not re.search(
            r"一次|一天|一夜|一步|一页|一期|一轮|一场|一季度|一月|一周|一年", m_last.group(0)
        ):
            return OrdinalReference(raw_phrase=m_last.group(0).strip(), position=1, from_end=True)

    for m_fwd in _FORWARD_ORDINAL_RE.finditer(text):
        after = text[m_fwd.end() :]
        if _NON_LIST_ORDINAL_FOLLOW.match(after):
            continue
        unit = m_fwd.group(2) or ""
        before = text[max(0, m_fwd.start() - 16) : m_fwd.start()]
        # If no item unit ("第 2" vs "第 2 个"), require stronger disambiguation and avoid "排第 2" / "记字第2号".
        if _DOC_SERIAL_PRECEDING_RE.search(before):
            continue
        if not unit and _DOC_NOUN_PRECEDING_RE.search(before):
            continue
        if not unit and _RANKING_PRECEDING_RE.search(before):
            continue
        if _RANKING_PRECEDING_RE.search(before) or _RANKING_METRIC_CONTEXT_RE.search(before):
            continue
        # Require an item unit or clear action/reference context when unit is omitted.
        if not unit and not re.search(r"^(?:$|[\s，。；！？?,.;:：的在把给看查改删停关开])", after):
            continue
        if not unit:
            # Bare "第2" without unit can be ambiguous (e.g. "排名第2", "把...记字第2号");
            # require the demonstratives or action verb to sit immediately before "第N".
            if not re.search(r"(?:^|[\s，。；！？])(?:那|这|上面|列表|刚才|上面第|把|将|给|查看|打开|修改|改为|改成|删除|停用|启用)\s*$", before) and before.strip():
                continue
        num = parse_cn_or_int(m_fwd.group(1))
        if num is not None:
            return OrdinalReference(raw_phrase=m_fwd.group(0).strip(), position=num, from_end=False)

    m_first = _FIRST_ORDINAL_RE.search(text)
    if m_first is not None:
        after = text[m_first.end() :]
        before = text[max(0, m_first.start() - 12) : m_first.start()]
        if not _NON_LIST_ORDINAL_FOLLOW.match(after) and not _RANKING_PRECEDING_RE.search(before):
            return OrdinalReference(raw_phrase=m_first.group(0).strip(), position=1, from_end=False)

    return None


def resolve_ordinal_binding(
    ref: OrdinalReference,
    delivered_list: DeliveredList | None,
) -> OrdinalResolution:
    """Resolve an ordinal reference against the most recently delivered list."""
    if delivered_list is None or not delivered_list.items:
        return OrdinalResolution(status="missing_list", reference=ref)
    count = len(delivered_list.items)
    if ref.position <= 0:
        return OrdinalResolution(status="out_of_range", reference=ref, delivered_list=delivered_list)
    pos = (count - ref.position + 1) if ref.from_end else ref.position
    if pos < 1 or pos > count:
        return OrdinalResolution(status="out_of_range", reference=ref, delivered_list=delivered_list)
    return OrdinalResolution(
        status="bound",
        reference=ref,
        item=delivered_list.items[pos - 1],
        delivered_list=delivered_list,
        resolved_position=pos,
    )


def target_matches_bound(value: object, item: DeliveredListItem) -> bool:
    """Return True when a proposed target string/ID refers to the program-bound item."""
    if item is None:
        return False
    raw = str(value or "").strip()
    if not raw:
        return False
    folded = re.sub(r"\s+", "", raw).casefold()
    # Extract "(ID=123)" suffix if supplied by caller.
    m_id = re.search(r"[（(]\s*(?:id|编号)\s*[=:：#]?\s*([0-9]+)\s*[）)]$", raw, re.I)
    if m_id and item.record_id and m_id.group(1) == item.record_id:
        return True
    if item.record_id and raw == item.record_id:
        return True
    for candidate in (item.display, *item.aliases):
        c_text = re.sub(r"\s+", "", str(candidate or "")).casefold()
        if not c_text:
            continue
        if folded == c_text:
            return True
        if len(c_text) >= 2 and c_text in folded and m_id is None:
            return True
    return False


def value_matches_other_row(
    value: object,
    delivered_list: DeliveredList | None,
    bound_position: int | None,
) -> DeliveredListItem | None:
    """Return a different item from ``delivered_list`` if ``value`` unambiguously identifies it."""
    if delivered_list is None or not delivered_list.items or bound_position is None:
        return None
    raw = str(value or "").strip()
    if not raw:
        return None
    bound_item = delivered_list.items[bound_position - 1]
    if target_matches_bound(raw, bound_item):
        return None
    for candidate_item in delivered_list.items:
        if candidate_item.position == bound_position:
            continue
        if target_matches_bound(raw, candidate_item):
            return candidate_item
    return None


def extract_row_identity(row: object) -> tuple[str, str, tuple[str, ...]]:
    """Extract ``(record_id, display, aliases)`` from a row dict without entity-specific rules."""
    if not isinstance(row, dict):
        text = str(row or "").strip()[:240]
        return "", text, ((text,) if text else ())
    record_id = ""
    raw_id = row.get("id")
    if raw_id is not None and not isinstance(raw_id, (bool, dict, list)) and str(raw_id).strip():
        record_id = str(raw_id).strip()[:120]
    else:
        for k, v in row.items():
            if (
                isinstance(k, str)
                and (k in _ID_KEY_EXACT or k.endswith("Id"))
                and v is not None
                and not isinstance(v, (bool, dict, list))
                and str(v).strip()
            ):
                record_id = str(v).strip()[:120]
                break

    display = ""
    folded_map = {str(k).casefold(): (str(k), v) for k, v in row.items() if isinstance(k, str)}
    for key_pref in _DISPLAY_KEYS_PRIORITY:
        pair = folded_map.get(key_pref.casefold())
        if pair is None:
            continue
        val = pair[1]
        if isinstance(val, str) and val.strip():
            display = val.strip()[:240]
            break
    if not display:
        for k, v in row.items():
            if (
                isinstance(k, str)
                and _DISPLAY_KEY_SUFFIX_RE.search(k)
                and not _SKIP_IDENTITY_KEY_RE.search(k)
                and isinstance(v, str)
                and v.strip()
            ):
                display = v.strip()[:240]
                break
    if not display:
        for k, v in row.items():
            if not isinstance(k, str) or _SKIP_IDENTITY_KEY_RE.search(k):
                continue
            if k.endswith(("Id", "id")) and not k.casefold().endswith("code"):
                continue
            if isinstance(v, str) and v.strip():
                display = v.strip()[:240]
                break
    if not display and record_id:
        display = record_id

    aliases_list: list[str] = []
    for k, v in row.items():
        if not isinstance(k, str) or _SKIP_IDENTITY_KEY_RE.search(k):
            continue
        if isinstance(v, (bool, dict, list)) or v is None:
            continue
        txt = str(v).strip()
        if not txt or txt == display or len(txt) > 160:
            continue
        if _ALIAS_KEY_RE.search(k):
            aliases_list.append(txt)
    if record_id and record_id != display and record_id not in aliases_list:
        aliases_list.append(record_id)
    # Also synthesize "<wordName>-<number>" if composite document keys exist (domain-agnostic).
    for k, word_val in row.items():
        if isinstance(k, str) and k.endswith("WordName") and word_val:
            num_val = row.get(k[: -len("WordName")] + "Number")
            if num_val is not None:
                aliases_list.append(f"{str(word_val).strip()}-{str(num_val).strip()}")
    return record_id, display, tuple(dict.fromkeys(aliases_list))[:8]


def _identity_tokens_for_row(row: dict, idx: int) -> tuple[str, ...]:
    record_id, display, aliases = extract_row_identity(row)
    tokens: list[str] = []
    if display and len(display) >= 2:
        tokens.append(display)
    for alias in aliases:
        # Skip short pure integers (e.g. "1", "2") as standalone prose match tokens to avoid
        # colliding with row numbers "1.", "2."; only keep IDs of 3+ chars or labeled IDs.
        if alias.isdigit() and len(alias) < 3:
            continue
        if len(alias) >= 2:
            tokens.append(alias)
    if record_id and (not record_id.isdigit() or len(record_id) >= 3):
        tokens.append(record_id)
    # Include all non-trivial unique string cell values (>= 2 chars) as secondary signals
    if not tokens:
        for v in row.values():
            if isinstance(v, str) and 2 <= len(v.strip()) <= 80:
                tokens.append(v.strip())
    del idx
    return tuple(dict.fromkeys(tokens))


def _match_line_to_row_indices(
    line_text: str,
    row_tokens: list[tuple[str, ...]],
    source_rows: list[dict],
) -> int | None:
    """Match one rendered line/row to a unique index in ``source_rows``."""
    compact_line = re.sub(r"\s+", " ", line_text).strip()
    if not compact_line:
        return None
    # Remove leading numbering like "1. " or "1、" before matching short numeric IDs
    body = re.sub(r"^\s*\d+\s*[.、)）]\s*", "", compact_line)
    body = re.sub(r"^\s*[-*•]\s+", "", body)

    scores: list[tuple[int, int]] = []
    for idx, tokens in enumerate(row_tokens):
        row = source_rows[idx]
        rec_id, display, aliases = extract_row_identity(row)
        best = 0
        if display and display in body:
            best = max(best, len(display) * 10 + 50)
        for alias in aliases:
            if alias in body:
                if alias.isdigit():
                    if re.search(rf"(?:ID|id|编号|#|No\.?)\s*[=:：#]?\s*{re.escape(alias)}(?![0-9])", body):
                        best = max(best, len(alias) * 10 + 40)
                    elif f"| {alias} |" in compact_line or f"|{alias}|" in compact_line:
                        best = max(best, len(alias) * 8 + 20)
                else:
                    best = max(best, len(alias) * 8 + 30)
        if rec_id and re.search(rf"(?:ID|id|编号|#)\s*[=:：#]?\s*{re.escape(rec_id)}(?![0-9])", body):
            best = max(best, len(rec_id) * 10 + 35)
        elif not display and tokens:
            for tok in tokens:
                if tok in body:
                    best = max(best, len(tok) * 5)
        if best > 0:
            scores.append((best, idx))
    if not scores:
        return None
    scores.sort(key=lambda pair: (-pair[0], pair[1]))
    if len(scores) >= 2 and scores[0][0] == scores[1][0]:
        return None
    return scores[0][1]



__all__ = [
    "DeliveredList",
    "DeliveredListItem",
    "OrdinalReference",
    "OrdinalResolution",
    "extract_row_identity",
    "parse_ordinal_reference",
    "resolve_ordinal_binding",
    "target_matches_bound",
    "value_matches_other_row",
]
