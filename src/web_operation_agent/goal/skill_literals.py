"""Bind declared inputs to exact user text without another model interpretation.

Source provenance proves copying, not semantic completeness or write authority.
"""
from __future__ import annotations

from copy import deepcopy
import json
import re

from ..business.errors import BusinessToolRequestError
from ..business.tools.registry import validate_input

_QUOTED_TEXT = re.compile(r'''"([^"\n]*)"|(?<!\w)'([^'\n]*)'(?!\w)|“([^”]*)”|‘([^’]*)’|「([^」]*)」|『([^』]*)』|«([^»]*)»''')
_LITERAL_TOKEN = re.compile(r"[A-Za-z0-9_]+(?:[.@+\-][A-Za-z0-9_]+)*")
_PLAIN_LITERAL_SEP = re.compile(r"[\s,，.。;；:：、!！?？\"'“”‘’()（）\[\]【】《》<>「」『』«»-]+")
_BARE_LITERAL_NUM = re.compile(r"-?\d+(?:\.\d+)?")


def _spans(text):
    quoted = [match.span(group) for match in _QUOTED_TEXT.finditer(text)
              for group in range(1, 8) if match.group(group) is not None]
    return quoted, [match.span() for match in _LITERAL_TOKEN.finditer(text)]


def literal_supplied(value, user_texts):
    """Reject invented copies and partial quotes/tokens, without interpreting intent."""
    for text in user_texts:
        if not isinstance(text, str):
            continue
        quoted, tokens = _spans(text)
        for match in re.finditer(re.escape(value), text):
            span = start, end = match.span()
            if any(left <= start and end <= right and span != (left, right)
                   for left, right in quoted):
                continue
            if span in quoted or span in tokens:
                return True
            if not any(left < start < right or left < end < right for left, right in tokens):
                return True
    return False


def _segment_covered_by_plain(segment: str, plain_texts: tuple[str, ...], joined_plain: str) -> bool:
    if not segment:
        return True
    if _BARE_LITERAL_NUM.fullmatch(segment):
        return any(segment in pt for pt in plain_texts)
    if len(segment) == 1:
        return segment in joined_plain
    if segment in joined_plain:
        return True
    pos = 0
    n = len(segment)
    while pos < n:
        matched_end = 0
        for end in range(n, pos + 1, -1):
            if segment[pos:end] in joined_plain:
                matched_end = end
                break
        if matched_end:
            pos = matched_end
            continue
        return False
    return True


def composable_literal_supplied(value: str, user_texts) -> bool:
    """Allow short headings composed verbatim from substrings of the user's messages."""
    if literal_supplied(value, user_texts):
        return True
    val = str(value or "").strip()
    if not val:
        return False
    plain_texts = tuple(
        _PLAIN_LITERAL_SEP.sub("", t)
        for t in user_texts
        if isinstance(t, str) and t
    )
    plain_texts = tuple(p for p in plain_texts if p)
    if not plain_texts:
        return False
    plain_val = _PLAIN_LITERAL_SEP.sub("", val)
    if len(plain_val) >= 2 and not _BARE_LITERAL_NUM.fullmatch(plain_val):
        if any(plain_val in pt for pt in plain_texts):
            return True
    joined_plain = "\n".join(plain_texts)
    segments = [seg for seg in _PLAIN_LITERAL_SEP.split(val) if seg]
    return bool(segments) and all(
        _segment_covered_by_plain(seg, plain_texts, joined_plain) for seg in segments
    )


def user_texts(request, conversation=None):
    return (request, *(item.get("user", "") for item in (conversation or {}).get("prior_turns", [])
        if isinstance(item, dict))) if isinstance(conversation, dict) else (request,)


_APPEND_SEPARATORS = " \t\r\n,，;；:：、/|-—"


def _existing_append_supplied(value: str, texts, existing_values: tuple[str, ...] | list[str]) -> bool:
    """When updating an existing record, keeping a field's read text and appending (or
    prepending) user-supplied text preserves both the existing content and literal origin."""
    val = value.strip()
    if not val:
        return False
    for raw_old in existing_values or ():
        if not isinstance(raw_old, str):
            continue
        old = raw_old.strip()
        if not old:
            continue
        if val == old:
            return True
        rest = ""
        if val.startswith(old):
            rest = val[len(old):].lstrip(_APPEND_SEPARATORS)
        elif val.endswith(old):
            rest = val[:-len(old)].rstrip(_APPEND_SEPARATORS)
        if rest and literal_supplied(rest, texts):
            return True
    return False


def _field_existing_candidates(path: str, definition, existing_values: dict[str, tuple[str, ...]] | None) -> tuple[str, ...]:
    if not existing_values:
        return ()
    leaf = path.split(".")[-1]
    names = [path, leaf]
    for input_path, _entity, target_field in getattr(definition, "input_fields", ()):
        if input_path in {path, leaf}:
            names.append(target_field)
    found: list[str] = []
    for name in names:
        for item in existing_values.get(name) or existing_values.get(name.casefold()) or ():
            if isinstance(item, str) and item not in found:
                found.append(item)
    return tuple(found)


def require_literal_inputs(
    inputs,
    definition,
    texts,
    *,
    existing_values: dict[str, tuple[str, ...]] | None = None,
):
    """Every plain literal input is complete text the person supplied, found by the server.

    For a proposer that writes the installed inputs directly, without the planning source
    envelope. The person's own messages are the only anchor; on updates, preserving a
    field's read value and appending/prepending user-supplied text is also admitted. An
    empty string remains an explicit clearing and missing fields are left to the schema.
    """
    is_update = getattr(getattr(definition, "operation", None), "operation", "") == "update"
    composable = set(getattr(definition, "composable_literal_inputs", ()) or ())
    paths = tuple(dict.fromkeys((*definition.literal_inputs, *composable)))
    for path in paths:
        target = inputs
        keys = path.split(".")
        for key in keys[:-1]:
            target = target.get(key) if isinstance(target, dict) else None
        if not isinstance(target, dict) or keys[-1] not in target:
            continue
        value = target[keys[-1]]
        supplied = composable_literal_supplied(value, texts) if path in composable else literal_supplied(value, texts)
        if isinstance(value, str) and value and not supplied:
            if is_update and _existing_append_supplied(
                value, texts, _field_existing_candidates(path, definition, existing_values)
            ):
                continue
            raise BusinessToolRequestError(
                f"input.{path} must copy a value supplied by the person in full, preserving case")


def bind_input_sources(inputs, definition, texts):
    """Resolve literal source references before validating the installed inputs.

    The task declaration is the only semantic reading. References can select
    current or bounded historical user text, never assistant or application data.
    A source reference cannot change case or copy a visibly truncated value.
    """
    result = deepcopy(inputs)
    for path in definition.literal_inputs:
        target = result
        keys = path.split(".")
        for key in keys[:-1]:
            target = target.get(key) if isinstance(target, dict) else None
        if not isinstance(target, dict) or keys[-1] not in target:
            continue  # The installed schema diagnoses missing required fields.
        source = target[keys[-1]]
        if (not isinstance(source, dict) or set(source) != {"source", "text"}
                or type(source["source"]) is not int or not 0 <= source["source"] < len(texts)
                or not isinstance(source["text"], str)):
            raise BusinessToolRequestError(f"input.{path} requires a user-text source reference")
        value = source["text"]
        if value and not literal_supplied(value, (texts[source["source"]],)):
            raise BusinessToolRequestError(f"input.{path} must copy a value supplied by the person in full, preserving case")
        target[keys[-1]] = value
    validate_input(json.loads(definition.input_json), result)
    return result
