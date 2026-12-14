"""P57-T10d tests: finish extractor, stable-prefix formatting, lookahead numeric gate, and loop eligibility."""
from __future__ import annotations

import json
import random
import re
import unittest

from web_operation_agent.execution.finish_stream import (
    DraftTextGate,
    FinishAnswerExtractor,
    default_format_draft,
)
from web_operation_agent.execution.model_loop import ModelDrivenTurnExecutor
from web_operation_agent.execution.model_loop_contracts import ModelLoopProfile
from web_operation_agent.execution.receipt import TurnReceipt
from web_operation_agent.modeling.chat import ChatStreamDelta


def _simple_untraced(answer: str, sources: tuple[str, ...]) -> tuple[str, ...]:
    """Application-neutral stand-in exercising dates, list markers, labeled IDs, mixed IDs, and values."""
    non_values = (
        re.compile(r"\d{4}\s*年(?:\s*\d{1,2}\s*月)?(?:\s*\d{1,2}\s*日?)?|(?:19|20)\d{2}-\d{1,2}(?:-\d{1,2})?"),
        re.compile(r"(?:编号|单号)[：:]\s*[\d\-]{3,}"),
        re.compile(r"(?<![\d.])\d+\s*[、.](?!\d)"),
    )
    mixed_re = re.compile(r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*[A-Za-z])(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")
    shown_ids = {m for src in sources for m in mixed_re.findall(src)}
    missing_ids = [m for m in dict.fromkeys(mixed_re.findall(answer)) if m not in shown_ids]

    cleaned = re.sub(r"负\s*(?=\d)", "-", answer)
    cleaned = mixed_re.sub(" ", cleaned)
    for pat in non_values:
        cleaned = pat.sub(" ", cleaned)
    num_re = re.compile(r"(?<![\d.A-Za-z_-])-?\d+(?:,\d{3})*(?:\.\d+)?")
    shown_nums = {n.replace(",", "") for src in sources for n in num_re.findall(src)}
    missing_nums = [n for n in dict.fromkeys(num_re.findall(cleaned)) if n.replace(",", "") not in shown_nums]
    return tuple(missing_ids + missing_nums)


class FinishStreamExtractorTests(unittest.TestCase):
    def test_extracts_answer_across_single_byte_splits_escapes_and_surrogate_pairs(self):
        expected = '第一行 "报价" \\ 路径\n第二行\t表情 😀 与中文。'
        # Force \uD83D\uDE00 surrogate pair encoding with ensure_ascii=True.
        payload = json.dumps(
            {
                "status": "done",
                "options": [{"id": "a", "label": "选项A"}],
                "answer": expected,
                "table_ref": "q1",
            },
            ensure_ascii=True,
        )
        ext = FinishAnswerExtractor()
        ext.feed(ChatStreamDelta(tool_call_index=0, tool_name="fin"))
        self.assertFalse(ext.is_finish)
        ext.feed(ChatStreamDelta(tool_call_index=0, tool_name="ish"))
        self.assertTrue(ext.is_finish)
        for ch in payload:
            ext.feed(ChatStreamDelta(tool_call_index=0, arguments_delta=ch))
        self.assertFalse(ext.disabled)
        self.assertTrue(ext.answer_closed)
        self.assertEqual(ext.raw_answer, expected)

    def test_disables_on_non_finish_parallel_call_or_read_answer(self):
        # Non-finish tool
        ext1 = FinishAnswerExtractor()
        ext1.feed(ChatStreamDelta(tool_call_index=0, tool_name="call_api", arguments_delta='{"path":"/a"}'))
        self.assertTrue(ext1.disabled)

        # Parallel tool call (index 1)
        ext2 = FinishAnswerExtractor()
        ext2.feed(ChatStreamDelta(tool_call_index=0, tool_name="finish", arguments_delta='{"status":"done","answer":"hi"}'))
        ext2.feed(ChatStreamDelta(tool_call_index=1, tool_name="observe", arguments_delta="{}"))
        self.assertTrue(ext2.disabled)

        # Non-empty read_answer before answer
        ext3 = FinishAnswerExtractor()
        ext3.feed(ChatStreamDelta(tool_call_index=0, tool_name="finish", arguments_delta='{"status":"done","read_answer":"q1","answer":""}'))
        self.assertTrue(ext3.disabled)

        # Null read_answer is allowed
        ext4 = FinishAnswerExtractor()
        ext4.feed(ChatStreamDelta(tool_call_index=0, tool_name="finish", arguments_delta='{"status":"done","read_answer":null,"answer":"正常回答"}'))
        self.assertFalse(ext4.disabled)
        self.assertEqual(ext4.raw_answer, "正常回答")


class DraftTextGateTests(unittest.TestCase):
    def test_randomized_chunks_always_stay_prefix_of_final_and_block_untraced_numbers(self):
        receipt_re = re.compile(r"（依据本轮读取回执\s*ev_[0-9a-f]{12}_\d+）")
        def fmt(text: str) -> str:
            return receipt_re.sub("", default_format_draft(text)).strip()

        raw_ok = (
            "截至 2026 年 12 月 14 日，已为您核对本轮订单（依据本轮读取回执 ev_0123456789ab_1）：\n"
            "1、单号 PO-2026-001 归属华东区，数量 12 笔，金额 58,400 元。\n"
            "2、编号：987654 状态正常，处理完成。"
        )
        sources = ("PO-2026-001 华东区 12 58400",)
        final_ok = fmt(raw_ok)

        rng = random.Random(42)
        for _trial in range(25):
            gate = DraftTextGate(
                format_draft=fmt,
                check_untraced=lambda t: _simple_untraced(t, sources),
                tail_margin=20,
                lookahead_chars=12,
            )
            pos = 0
            streamed = []
            while pos < len(raw_ok):
                step = rng.randint(1, 9)
                pos = min(len(raw_ok), pos + step)
                delta = gate.advance(raw_ok[:pos])
                if delta:
                    streamed.append(delta)
            published = "".join(streamed)
            self.assertTrue(final_ok.startswith(published), f"not prefix: {published!r} vs {final_ok!r}")
            # Must have streamed the vast majority of the answer including date, list marker,
            # hyphenated ID, and labeled ID!
            self.assertIn("2026 年 12 月 14 日", published)
            self.assertIn("1、单号 PO-2026-001", published)
            self.assertIn("58,400", published)

    def test_single_char_splits_never_false_alarm_dates_lists_ids_or_labeled_numbers(self):
        samples = [
            ("截至 2026 年 12 月 14 日的统计已经核对完成，后续无新增异常记录。", ()),
            ("时间范围 2026-12-14 的全部工单已经核对完毕，当前无需额外处理。", ()),
            ("汇总说明如下：\n1、华东区正常完成。\n2、华南区正常完成，可以归档。", ()),
            ("已查到单号 PO-2026-001 的最新状态为已完成，且没有关联异常记录。", ("PO-2026-001",)),
            ("记录编号：987654 的审批已经结束，当前状态正常可以继续下一步。", ()),
        ]
        for text, sources in samples:
            gate = DraftTextGate(
                format_draft=default_format_draft,
                check_untraced=lambda t, s=sources: _simple_untraced(t, s),
                tail_margin=16,
                lookahead_chars=10,
            )
            for i in range(1, len(text) + 1):
                gate.advance(text[:i])
            self.assertTrue(text.startswith(gate.published))
            # Core body before the final 16-char tail must have streamed out cleanly.
            self.assertGreaterEqual(len(gate.published), len(text) - 20, f"stalled on: {text!r}, got {gate.published!r}")

    def test_untraced_numbers_blocked_including_negative_chinese_and_compound_tokens_stay_whole(self):
        for raw, bad, traced in [
            ("华东区本月合计 99999 元，已经核对完毕，其余数据全部正常。", "99999", ("华东区 12",)),
            ("华东区本月差额为 -777 元，已经核对完毕，其余数据全部正常。", "-777", ("华东区 12",)),
            ("差额为负 500 元，关联单号 ID-500 已核对完成，全部处理完毕。", "500", ("ID-500",)),
            ("关联单号 PO-9999-888 尚未完成，其余数据全部正常。", "PO-9999-888", ("华东区 12",)),
        ]:
            gate = DraftTextGate(
                format_draft=default_format_draft,
                check_untraced=lambda t, _tr=traced: _simple_untraced(t, _tr),
                tail_margin=10,
                lookahead_chars=6,
            )
            for i in range(1, len(raw) + 1):
                gate.advance(raw[:i])
            self.assertNotIn(bad, gate.published)
            self.assertTrue(gate.paused_on_untraced)

        raw_ok = "华东区单号 PO-2026-001 合计 58,400 元，全部订单核对完成并归档。"
        gate_ok = DraftTextGate(
            format_draft=default_format_draft,
            check_untraced=lambda t: _simple_untraced(t, ("PO-2026-001", "58400")),
            tail_margin=12,
            lookahead_chars=8,
        )
        deltas = [d for i in range(1, len(raw_ok) + 1) if (d := gate_ok.advance(raw_ok[:i]))]
        self.assertTrue(any("PO-2026-001" in d for d in deltas), deltas)
        self.assertTrue(any("58,400" in d for d in deltas), deltas)

    def test_secret_redaction_and_whole_string_redacted_halt_cleanly(self):
        fake_secret = "synthetic-tok-1234567890abcdef"
        raw = f"查询完成，接口返回正常，凭据 token={fake_secret} 请勿外泄，处理完毕。"
        gate = DraftTextGate(format_draft=default_format_draft, tail_margin=20)
        for i in range(1, len(raw) + 1):
            gate.advance(raw[:i])
        self.assertNotIn(fake_secret, gate.published)

        # Whole-string fallback "[redacted]" halts emission safely.
        def harsh_fmt(t: str) -> str:
            return "[redacted]" if "SECRET" in t else t

        gate2 = DraftTextGate(format_draft=harsh_fmt, tail_margin=8)
        raw2 = "这是一段很长的正常前置说明文字，然后出现 SECRET 后整段脱敏。"
        for i in range(1, len(raw2) + 1):
            gate2.advance(raw2[:i])
        self.assertNotIn("SECRET", gate2.published)
        self.assertTrue(gate2.halted)


class StreamingEligibilityAndReceiptTests(unittest.TestCase):
    def test_eligibility_covers_every_section_4_3_exclusion_and_ignores_global_read_only_flag(self):
        profile = ModelLoopProfile(
            "Read.",
            (),
            lambda obs, _m: "",
            lambda _r, _c: "",
            allow_answer_stream=lambda turn: not turn.get("adapter_blocks_stream"),
        )
        ex = ModelDrivenTurnExecutor.__new__(ModelDrivenTurnExecutor)
        ex.profile = profile

        class _Chan:
            def update_answer_draft(self, *_a, **_kw):
                pass

        class _Chat:
            supports_streaming = True

            def complete_stream_cancellable(self, *_a, **_kw):
                return {}

        class _State:
            chat = _Chat()
            mutation_outcomes = []
            approvals = type("A", (), {"business_counts": {}})()

        ex.channel = _Chan()
        s = _State()
        base_turn = {"read_only": False, "touched": [], "written": []}
        # Must stream even when turn["read_only"] is False!
        self.assertTrue(ex._can_stream_model_step(s, "查订单", dict(base_turn)))

        # Each section 4.3 exclusion blocks streaming.
        self.assertFalse(ex._can_stream_model_step(s, "填表", {**base_turn, "touched": [("名称", "测试")]}))
        self.assertFalse(ex._can_stream_model_step(s, "交接", {**base_turn, "handoff": ("fp", "保存")}))
        self.assertFalse(ex._can_stream_model_step(s, "交接", {**base_turn, "handoff_button": "保存"}))
        self.assertFalse(ex._can_stream_model_step(s, "写入", {**base_turn, "written": ["修改客户"]}))
        self.assertFalse(ex._can_stream_model_step(s, "复核", {**base_turn, "review_completion": True}))
        self.assertFalse(ex._can_stream_model_step(s, "适配", {**base_turn, "adapter_blocks_stream": True}))

        s.mutation_outcomes = [{"verified": True}]
        self.assertFalse(ex._can_stream_model_step(s, "写入", dict(base_turn)))
        s.mutation_outcomes = []

        s.approvals.business_counts = {"mutation_proposed": 1}
        self.assertFalse(ex._can_stream_model_step(s, "写入", dict(base_turn)))
        s.approvals.business_counts = {}

        s.chat.supports_streaming = False
        self.assertFalse(ex._can_stream_model_step(s, "查订单", dict(base_turn)))
        s.chat.supports_streaming = True

        ex.channel = None
        self.assertFalse(ex._can_stream_model_step(s, "查订单", dict(base_turn)))

    def test_receipt_records_first_draft_timing(self):
        t = [100.0]
        receipt = TurnReceipt(clock=lambda: t[0])
        t[0] = 101.25
        receipt.record_first_draft(since_call_s=0.65)
        rep = receipt.report(type("C", (), {"model": "m", "provider": "p", "meter": None, "options": {}})(), "r1")
        self.assertAlmostEqual(rep["first_draft_seconds"], 1.25)
        self.assertAlmostEqual(rep["last_model_to_first_draft_seconds"], 0.65)

    def test_end_to_end_declarative_default_stream_and_untraced_bounce_reset(self):
        """Exercises core default formatter + untraced-number bounce + revision increment on RemoteSessionChannel."""
        from web_operation_agent.execution.budget import TurnBudget
        from web_operation_agent.execution.harness import TurnHarness
        from web_operation_agent.modeling.egress import DEFAULT_PROVIDER_EGRESS_POLICY
        from web_operation_agent.schemas import PageObservation, SCHEMA_VERSIONS
        from web_operation_agent.state.ledger import SessionLedger
        from web_operation_agent.transport.channel import RemoteSessionChannel

        class _StreamingScriptChat:
            model = "deepseek-flash"
            supports_streaming = True
            egress_policy = DEFAULT_PROVIDER_EGRESS_POLICY

            def __init__(self, answers: list[str]) -> None:
                self._answers = list(answers)

            def complete(self, *_a, **_kw):
                raise AssertionError("expected streaming cancellable call")

            def complete_cancellable(self, *_a, **_kw):
                raise AssertionError("expected streaming cancellable call")

            def complete_stream_cancellable(self, _messages, _tools, _run_id, *, cancelled, on_delta=None, **_kw):
                ans = self._answers.pop(0)
                raw_args = json.dumps({"status": "done", "answer": ans}, ensure_ascii=False)
                if on_delta is not None:
                    on_delta(ChatStreamDelta(tool_call_index=0, tool_call_id="c1", tool_name="finish", arguments_delta=""))
                    for idx in range(0, len(raw_args), 6):
                        on_delta(ChatStreamDelta(tool_call_index=0, arguments_delta=raw_args[idx:idx + 6]))
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "finish", "arguments": raw_args},
                    }],
                    "finish_reason": "tool_calls",
                }

        channel = RemoteSessionChannel("sess-e2e-stream", ("https://app.test",))
        self.addCleanup(channel.close)
        # First finish cites untraced 99999 -> blocked by numeric gate & bounced;
        # second finish cites traced 12 -> streams cleanly as revision 2 and settles as prefix.
        chat = _StreamingScriptChat([
            "华东区本月订单汇总如下，总额为 99999 元，已经核对完毕并且全部归档。",
            "华东区本月订单汇总如下，共有 12 笔订单，已经核对完毕并且全部归档。",
        ])
        profile = ModelLoopProfile(
            "Read orders.",
            (),
            lambda obs, _m: obs.title,
            lambda _r, _c: "",
            untraced_numbers=_simple_untraced,
        )
        ex = ModelDrivenTurnExecutor.__new__(ModelDrivenTurnExecutor)
        ex.profile = profile
        ex.channel = channel
        ex.model_steps = 4
        ex.program_read_delivery = False
        ex.config = type("Cfg", (), {"max_user_answer_chars": 4000})()
        ex._messages = [{"role": "system", "content": "Read orders."}, {"role": "user", "content": "华东区订单有 12 笔"}]
        ex._earlier_words = ()
        ex._trace = None
        ex._harness = None
        ex.harness = None
        ex.goal_port = None
        ex.direct_skill_operations = False
        ex._active_turn = None

        draft_updates: list[tuple[int, str]] = []
        draft_clears: list[int] = []
        orig_update = channel.update_answer_draft
        orig_clear = channel.clear_answer_draft

        def _rec_update(tid, *, revision, delta):
            draft_updates.append((revision, delta))
            return orig_update(tid, revision=revision, delta=delta)

        def _rec_clear(tid, *, revision):
            draft_clears.append(revision)
            return orig_clear(tid, revision=revision)

        channel.update_answer_draft = _rec_update
        channel.clear_answer_draft = _rec_clear

        class _MemLedger:
            def __init__(self) -> None:
                self.events: list[dict] = []

            def append(self, event: str, **fields) -> None:
                self.events.append({"event": event, **fields})

        ledger = _MemLedger()
        receipt = TurnReceipt()
        obs = PageObservation(
            schema_version=SCHEMA_VERSIONS["PageObservation"],
            epoch=1,
            url="https://app.test/orders",
            title="Orders",
            landmarks=["Orders"],
            elements=[],
            content="华东区订单有 12 笔",
        )
        state = type("S", (), {
            "run_id": "run-1",
            "chat": chat,
            "obs": obs,
            "ledger": ledger,
            "receipt": receipt,
            "budget": type("B", (), {"remaining": lambda self=None: 30.0, "check": lambda self=None: None})(),
            "cancelled": lambda self=None: False,
            "message": type("M", (), {"message_id": "m-stream-1", "text": "华东区订单有 12 笔"})(),
            "terminal_reason": "",
            "detail": "",
            "stop_reason": "",
            "chinese": True,
            "mutation_outcomes": [],
            "approvals": type("A", (), {"mutations_enabled": True, "business_counts": {}})(),
            "answer_targets": (),
        })()
        turn = {
            "read_only": False,
            "touched": [],
            "written": [],
            "tool_texts": [],
            "reads": [],
            "issued_targets": [],
            "model_calls": 0,
            "tool_calls": 0,
            "corrections": 0,
            "page_failures": 0,
            "completion_reviews": 0,
        }
        final_text = ex._loop(state, "华东区订单有 12 笔", turn, verified=False)
        self.assertEqual(final_text, "华东区本月订单汇总如下，共有 12 笔订单，已经核对完毕并且全部归档。")
        # Untraced 99999 was NEVER pushed in revision 1!
        rev1_text = "".join(delta for rev, delta in draft_updates if rev == 1)
        self.assertNotIn("99999", rev1_text)
        # Bounce incremented revision to 2 and cleared!
        self.assertIn(2, draft_clears)
        rev2_text = "".join(delta for rev, delta in draft_updates if rev == 2)
        self.assertTrue(len(rev2_text) > 0)
        self.assertTrue(final_text.startswith(rev2_text))
        # Ledger recorded reset, first_char, and settled(mode='prefix').
        settled_events = [e for e in ledger.events if e["event"] == "answer_draft_settled"]
        self.assertEqual(len(settled_events), 1)
        self.assertEqual(settled_events[0]["mode"], "prefix")
        self.assertEqual(settled_events[0]["revision"], 2)


if __name__ == "__main__":
    unittest.main()
