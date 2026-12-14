"""Incremental finish.answer extraction, stable-prefix formatting, and lookahead numeric gating."""
from __future__ import annotations

import re
from collections.abc import Callable

from ..modeling.chat import ChatStreamDelta
from ..privacy import redact_sensitive_assignments, redact_session_handoffs

#: Hold back this many trailing characters before releasing formatted draft text so
#: partial receipts, redaction spans, and numeric suffixes resolve before display.
DEFAULT_TAIL_MARGIN = 20
#: Number of characters after a numeric/identifier token that allow safe grounding even
#: without a clause punctuation mark.
NUMERIC_LOOKAHEAD_CHARS = 12
#: CJK clause / sentence boundaries and newlines that close a numeric/date/list token.
#: ASCII `, . - : /` are deliberately excluded because they occur inside numbers,
#: dates (2026-12-14), times (14:30), and mixed identifiers (PO-2026-001).
_CLAUSE_BOUNDARY_RE = re.compile(r"[，。；！？、\n）)】]")
#: Candidate numeric or mixed letter/digit spans in prose.
_NUMERIC_OR_ID_RE = re.compile(
    r"(?:[A-Za-z0-9_./-]*\d[A-Za-z0-9_.,，:/\-+%−]*)"
)
#: Unclosed parenthetical near the tail that may still be a receipt citation stripped on close.
_UNCLOSED_PAREN_RE = re.compile(r"[（(][^（）()\n]{0,80}$")


def default_format_draft(text: str, handoffs=None) -> str:
    """Core default draft formatter: generic credential and session-handoff redaction."""
    if not text:
        return ""
    cleaned = redact_sensitive_assignments(text)
    if handoffs is not None and callable(getattr(handoffs, "redact", None)):
        cleaned = handoffs.redact(cleaned)
    else:
        cleaned = redact_session_handoffs(cleaned)
    return cleaned


def _common_prefix_len(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    idx = 0
    while idx < limit and a[idx] == b[idx]:
        idx += 1
    return idx


class FinishAnswerExtractor:
    """Streaming JSON lexer that extracts top-level ``finish.answer`` incrementally.

    Only activates when the response emits a single tool call (index 0) named ``finish``
    without a non-empty ``read_answer`` field. Any other tool call, parallel tool call,
    or ``read_answer`` selection disables streaming immediately.
    """

    def __init__(self) -> None:
        self._tool_name = ""
        self._disabled = False
        self._is_finish = False
        self._answer_chars: list[str] = []
        self._answer_started = False
        self._answer_closed = False

        # Top-level JSON object lexer state
        self._state = "start"  # start | expect_key | in_key | after_key | expect_val | in_answer | skip_val | expect_comma | done
        self._key_buf: list[str] = []
        self._current_key = ""
        self._escape = False
        self._unicode_buf: list[str] | None = None
        self._pending_high_surrogate: int | None = None
        # Nested value skipping state (for keys other than "answer")
        self._skip_depth = 0
        self._skip_in_str = False
        self._skip_escape = False
        self._read_answer_buf: list[str] = []

    @property
    def disabled(self) -> bool:
        return self._disabled

    @property
    def is_finish(self) -> bool:
        return self._is_finish and not self._disabled

    @property
    def raw_answer(self) -> str:
        return "".join(self._answer_chars)

    @property
    def answer_closed(self) -> bool:
        return self._answer_closed

    def feed(self, delta: ChatStreamDelta) -> bool:
        """Feed one stream delta; return True if ``raw_answer`` grew."""
        if self._disabled:
            return False
        if delta.tool_call_index is None:
            return False
        if delta.tool_call_index != 0:
            self._disabled = True
            return False
        if delta.tool_name:
            self._tool_name += delta.tool_name
            if not "finish".startswith(self._tool_name):
                self._disabled = True
                return False
            if self._tool_name == "finish":
                self._is_finish = True
        if not delta.arguments_delta:
            return False
        if self._tool_name != "finish":
            # Arguments arrived for an unrecognized or non-finish tool name.
            self._disabled = True
            return False
        self._is_finish = True
        before = len(self._answer_chars)
        for ch in delta.arguments_delta:
            if self._disabled or self._state == "done":
                break
            self._step_char(ch)
        return len(self._answer_chars) > before and not self._disabled

    def _decode_string_char(self, ch: str, target: list[str]) -> bool:
        """Decode one character inside a JSON string; return True when closing quote hit."""
        if self._unicode_buf is not None:
            if ch in "0123456789abcdefABCDEF":
                self._unicode_buf.append(ch)
                if len(self._unicode_buf) == 4:
                    code = int("".join(self._unicode_buf), 16)
                    self._unicode_buf = None
                    if 0xD800 <= code <= 0xDBFF:
                        if self._pending_high_surrogate is not None:
                            target.append("\ufffd")
                        self._pending_high_surrogate = code
                    elif 0xDC00 <= code <= 0xDFFF:
                        if self._pending_high_surrogate is not None:
                            hi = self._pending_high_surrogate
                            self._pending_high_surrogate = None
                            cp = 0x10000 + ((hi - 0xD800) << 10) + (code - 0xDC00)
                            target.append(chr(cp))
                        else:
                            target.append("\ufffd")
                    else:
                        if self._pending_high_surrogate is not None:
                            target.append("\ufffd")
                            self._pending_high_surrogate = None
                        target.append(chr(code))
                return False
            # Malformed \u escape: disable streaming safely.
            self._disabled = True
            return False

        if self._escape:
            self._escape = False
            if ch == "u":
                self._unicode_buf = []
                return False
            if self._pending_high_surrogate is not None:
                target.append("\ufffd")
                self._pending_high_surrogate = None
            simple = {
                '"': '"',
                "\\": "\\",
                "/": "/",
                "b": "\b",
                "f": "\f",
                "n": "\n",
                "r": "\r",
                "t": "\t",
            }
            if ch in simple:
                target.append(simple[ch])
                return False
            self._disabled = True
            return False

        if ch == "\\":
            self._escape = True
            return False

        if self._pending_high_surrogate is not None:
            target.append("\ufffd")
            self._pending_high_surrogate = None

        if ch == '"':
            return True
        target.append(ch)
        return False

    def _step_char(self, ch: str) -> None:
        st = self._state
        if st == "start":
            if ch.isspace():
                return
            if ch == "{":
                self._state = "expect_key"
            else:
                self._disabled = True
            return

        if st == "expect_key":
            if ch.isspace():
                return
            if ch == "}":
                self._state = "done"
            elif ch == '"':
                self._key_buf = []
                self._escape = False
                self._unicode_buf = None
                self._pending_high_surrogate = None
                self._state = "in_key"
            else:
                self._disabled = True
            return

        if st == "in_key":
            if self._decode_string_char(ch, self._key_buf):
                self._current_key = "".join(self._key_buf)
                self._state = "after_key"
            return

        if st == "after_key":
            if ch.isspace():
                return
            if ch == ":":
                self._state = "expect_val"
            else:
                self._disabled = True
            return

        if st == "expect_val":
            if ch.isspace():
                return
            if self._current_key == "answer":
                if ch == '"':
                    self._answer_started = True
                    self._escape = False
                    self._unicode_buf = None
                    self._pending_high_surrogate = None
                    self._state = "in_answer"
                    return
                if ch == "n":
                    # "answer": null -> skip value
                    self._skip_depth = 0
                    self._skip_in_str = False
                    self._skip_escape = False
                    self._state = "skip_val"
                    return
                self._disabled = True
                return
            if self._current_key == "read_answer":
                if ch == '"':
                    # Non-null read_answer string: inspect characters to check non-empty.
                    self._read_answer_buf = []
                    self._skip_depth = 0
                    self._skip_in_str = True
                    self._skip_escape = False
                    self._state = "skip_val"
                    return
                if ch == "n":
                    # null read_answer is allowed.
                    self._read_answer_buf = []
                    self._skip_depth = 0
                    self._skip_in_str = False
                    self._skip_escape = False
                    self._state = "skip_val"
                    return
                # Any other truthy value disables streaming.
                self._disabled = True
                return
            # Any other top-level key: skip its JSON value.
            self._skip_depth = 0
            self._skip_in_str = False
            self._skip_escape = False
            if ch == '"':
                self._skip_in_str = True
            elif ch in "{[":
                self._skip_depth = 1
            self._state = "skip_val"
            return

        if st == "in_answer":
            if self._decode_string_char(ch, self._answer_chars):
                self._answer_closed = True
                self._state = "expect_comma"
            return

        if st == "skip_val":
            if self._skip_in_str:
                if self._skip_escape:
                    self._skip_escape = False
                    if self._current_key == "read_answer" and self._skip_depth == 0:
                        self._read_answer_buf.append(ch)
                    return
                if ch == "\\":
                    self._skip_escape = True
                    return
                if ch == '"':
                    self._skip_in_str = False
                    if self._skip_depth == 0:
                        if self._current_key == "read_answer" and "".join(self._read_answer_buf).strip():
                            self._disabled = True
                            return
                        self._state = "expect_comma"
                    return
                if self._current_key == "read_answer" and self._skip_depth == 0:
                    self._read_answer_buf.append(ch)
                    if "".join(self._read_answer_buf).strip():
                        self._disabled = True
                return
            if self._skip_depth > 0:
                if ch == '"':
                    self._skip_in_str = True
                elif ch in "{[":
                    self._skip_depth += 1
                elif ch in "}]":
                    self._skip_depth -= 1
                    if self._skip_depth == 0:
                        self._state = "expect_comma"
                return
            # Primitive value (number, true, false, null) ends at whitespace, comma, or '}'.
            if ch == ",":
                self._state = "expect_key"
            elif ch == "}":
                self._state = "done"
            elif ch.isspace():
                self._state = "expect_comma"
            return

        if st == "expect_comma":
            if ch.isspace():
                return
            if ch == ",":
                self._state = "expect_key"
            elif ch == "}":
                self._state = "done"
            else:
                self._disabled = True


class DraftTextGate:
    """Compute the monotonically growing, formatted, numerically grounded draft prefix.

    Guarantees:
    1. Every emitted character has passed the exact same formatting and redaction function
       used at turn finalization, confirmed stable across two evaluations plus tail margin.
    2. Numeric and mixed-identifier tokens wait for sufficient following context
       (clause punctuation / newline or ``lookahead_chars``) before being evaluated against
       ``check_untraced``; any untraced token pauses output strictly before that token.
    3. Whole-string redaction fallbacks (``[redacted]``) immediately halt further emission.
    """

    def __init__(
        self,
        *,
        format_draft: Callable[[str], str],
        check_untraced: Callable[[str], tuple[str, ...]] | None = None,
        tail_margin: int = DEFAULT_TAIL_MARGIN,
        lookahead_chars: int = NUMERIC_LOOKAHEAD_CHARS,
        max_chars: int = 4000,
    ) -> None:
        self._format_draft = format_draft
        self._check_untraced = check_untraced
        self._tail_margin = max(0, int(tail_margin))
        self._lookahead_chars = max(1, int(lookahead_chars))
        self._max_chars = max(1, int(max_chars))
        self._prev_formatted = ""
        self._published = ""
        self._halted = False
        self._paused_on_untraced = False

    @property
    def published(self) -> str:
        return self._published

    @property
    def halted(self) -> bool:
        return self._halted

    @property
    def paused_on_untraced(self) -> bool:
        return self._paused_on_untraced

    def advance(self, raw_answer: str) -> str:
        """Re-evaluate ``raw_answer`` and return any newly safe delta to append."""
        if self._halted or not raw_answer:
            return ""
        formatted = self._format_draft(raw_answer)
        if not formatted or formatted == "[redacted]":
            if self._published:
                self._halted = True
            return ""
        if len(formatted) > self._max_chars:
            formatted = formatted[:self._max_chars]
        if self._published and not formatted.startswith(self._published):
            # A later chunk changed already-published text (e.g. whole-string redaction or
            # retroactive cleanup). Stop advancing; final settlement will replace cleanly.
            self._halted = True
            return ""

        prev = self._prev_formatted
        self._prev_formatted = formatted
        if not prev:
            # Need two consecutive stable evaluations before emitting to guard against
            # single-chunk regex shifts at the right boundary.
            return ""

        stable_end = min(_common_prefix_len(prev, formatted), max(0, len(formatted) - self._tail_margin))

        # Guard against an unclosed parenthetical near the tail that could be stripped once closed.
        paren_match = _UNCLOSED_PAREN_RE.search(formatted)
        if paren_match is not None:
            stable_end = min(stable_end, paren_match.start())

        # Avoid splitting an ASCII word/number/identifier token right at the margin.
        if (
            0 < stable_end < len(formatted)
            and formatted[stable_end - 1].isascii()
            and formatted[stable_end - 1].isalnum()
            and formatted[stable_end].isascii()
            and formatted[stable_end].isalnum()
        ):
            while (
                stable_end > len(self._published)
                and formatted[stable_end - 1].isascii()
                and formatted[stable_end - 1].isalnum()
            ):
                stable_end -= 1

        if stable_end <= len(self._published):
            return ""

        safe_end = stable_end
        self._paused_on_untraced = False
        if self._check_untraced is not None:
            safe_end = self._apply_numeric_gate(formatted, safe_end)

        if safe_end <= len(self._published):
            return ""
        delta = formatted[len(self._published):safe_end]
        self._published = formatted[:safe_end]
        return delta

    def _apply_numeric_gate(self, formatted: str, safe_end: int) -> int:
        # 1. Hold back any numeric/identifier span that either straddles `safe_end`
        # (e.g. `58,400`, `2026-12-14`, `PO-2026-001`) or lacks lookahead context.
        pub_len = len(self._published)
        for match in _NUMERIC_OR_ID_RE.finditer(formatted, pub_len):
            if match.start() >= safe_end:
                break
            if match.end() > safe_end:
                safe_end = min(safe_end, match.start())
                break
            tail = formatted[match.end():]
            has_clause = _CLAUSE_BOUNDARY_RE.search(tail) is not None
            if not has_clause and len(tail) < self._lookahead_chars:
                safe_end = min(safe_end, match.start())
                break
        if safe_end <= pub_len:
            return pub_len

        # 2. Evaluate the adapter's untraced check on the full formatted text so dates,
        # list markers, labeled IDs, and mixed identifiers see their full surrounding context.
        assert self._check_untraced is not None
        untraced = tuple(str(tok) for tok in (self._check_untraced(formatted) or ()) if str(tok))
        if not untraced:
            return safe_end

        # Locate the earliest occurrence of any untraced token at or after pub_len.
        # For negative numbers, always check both ASCII `-N` and Chinese `负 N` and take
        # the earliest match so a later traced ID (`ID-500`) never masks an earlier `负 500`.
        for tok in untraced:
            search_from = max(0, pub_len - len(tok) + 1)
            candidates: list[int] = []
            ascii_pos = formatted.find(tok, search_from)
            if ascii_pos != -1:
                candidates.append(ascii_pos)
            if tok.startswith("-") and len(tok) > 1:
                neg_from = max(0, pub_len - len(tok) - 2)
                m_neg = re.search(r"负\s*" + re.escape(tok[1:]), formatted[neg_from:])
                if m_neg is not None:
                    candidates.append(neg_from + m_neg.start())
            if not candidates:
                self._paused_on_untraced = True
                return pub_len
            pos = min(candidates)
            if pos < safe_end:
                self._paused_on_untraced = True
                safe_end = min(safe_end, max(pub_len, pos))
        return safe_end


__all__ = [
    "DEFAULT_TAIL_MARGIN",
    "NUMERIC_LOOKAHEAD_CHARS",
    "DraftTextGate",
    "FinishAnswerExtractor",
    "default_format_draft",
]
