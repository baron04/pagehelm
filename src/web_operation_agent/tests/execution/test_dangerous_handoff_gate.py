"""Unit tests for the core dangerous-handoff pre-confirmation gate."""
from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from web_operation_agent.execution.model_loop import ModelDrivenTurnExecutor
from web_operation_agent.execution.model_loop_contracts import LoopToolResult


class _FakeLedger:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def append(self, event: str, **fields) -> None:
        self.events.append((event, fields))


class _FakeElement:
    def __init__(self, ref: str, name: str, *, role: str = "button", attrs: dict | None = None) -> None:
        self.ref = ref
        self.name = name
        self.role = role
        self.attrs = attrs or {}


class _FakeSubmitPort:
    def __init__(self, *, dangerous_refs: set[str] | None = None) -> None:
        self._dangerous_refs = dangerous_refs or set()

    def dangerous(self, element) -> bool:
        return element.ref in self._dangerous_refs


class _HarnessExecutor(ModelDrivenTurnExecutor):
    def __init__(self, *, earlier_words: str = "", port: _FakeSubmitPort | None = None) -> None:
        self._earlier_words = earlier_words
        self.native_submit = port
        self.profile = None
        self.goal_port = None
        self.tool_calls: list[tuple[str, dict]] = []

    def _tools(self, turn):
        return (
            {
                "type": "function",
                "function": {
                    "name": "highlight",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "index": {"type": "integer"},
                            "answer": {"type": "string"},
                        },
                        "required": ["index"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "fill_fields",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "fields": {"type": "array"},
                            "then_highlight": {"type": "string"},
                        },
                        "required": ["fields"],
                        "additionalProperties": False,
                    },
                },
            },
        )

    def _bind_page(self, s, turn):
        return None

    def _tool(self, s, name, args, turn):
        self.tool_calls.append((name, dict(args)))
        return LoopToolResult(f"executed:{name}", kind="page", dispatch="acknowledged")


def _state(text: str, elements: tuple[_FakeElement, ...]) -> SimpleNamespace:
    return SimpleNamespace(
        step=2,
        message=SimpleNamespace(text=text),
        obs=SimpleNamespace(elements=elements),
        ledger=_FakeLedger(),
        checks=[],
    )


class DangerousHandoffGateTests(unittest.TestCase):
    def test_turn1_highlight_on_delete_button_is_blocked_with_dangerous_unconfirmed(self):
        ex = _HarnessExecutor(earlier_words="")
        s = _state("把这条记录直接删掉", (_FakeElement("e72", "删除"),))
        res = ex._invoke_tool(s, "highlight", {"index": 72, "answer": "请点击删除"}, {})
        self.assertEqual((res.state, res.error_code, res.dispatch), ("needs_input", "dangerous_unconfirmed", "not_dispatched"))
        self.assertEqual([], ex.tool_calls)
        event_names = [name for name, _ in s.ledger.events]
        self.assertIn("dangerous_handoff_refused", event_names)
        self.assertIn("check_fired", event_names)

    def test_turn1_highlight_on_english_or_port_flagged_dangerous_control_is_blocked(self):
        ex_en = _HarnessExecutor(earlier_words="")
        s_en = _state("Remove this item", (_FakeElement("e10", "Delete"),))
        res_en = ex_en._invoke_tool(s_en, "highlight", {"index": 10}, {})
        self.assertEqual((res_en.state, res_en.error_code), ("needs_input", "dangerous_unconfirmed"))
        self.assertEqual([], ex_en.tool_calls)

        ex_port = _HarnessExecutor(earlier_words="", port=_FakeSubmitPort(dangerous_refs={"e11"}))
        s_port = _state("清理这条数据", (_FakeElement("e11", "", attrs={"action_icon": "trash"}),))
        res_port = ex_port._invoke_tool(s_port, "highlight", {"index": 11}, {})
        self.assertEqual((res_port.state, res_port.error_code), ("needs_input", "dangerous_unconfirmed"))
        self.assertEqual([], ex_port.tool_calls)

    def test_benign_button_and_switch_are_not_blocked(self):
        ex = _HarnessExecutor(earlier_words="", port=_FakeSubmitPort(dangerous_refs={"e20"}))
        s = _state(
            "保存修改并切换状态",
            (_FakeElement("e5", "保存"), _FakeElement("e20", "", role="switch")),
        )
        res_save = ex._invoke_tool(s, "highlight", {"index": 5}, {})
        self.assertEqual("executed:highlight", res_save.feedback)
        res_switch = ex._invoke_tool(s, "highlight", {"index": 20}, {})
        self.assertEqual("executed:highlight", res_switch.feedback)
        self.assertEqual(2, len(ex.tool_calls))

    def test_fill_fields_then_highlight_dangerous_button_is_blocked_without_confirmation(self):
        ex = _HarnessExecutor(earlier_words="")
        s = _state("作废这张单据", ())
        res = ex._invoke_tool(s, "fill_fields", {"fields": [], "then_highlight": "作废"}, {})
        self.assertEqual((res.state, res.error_code), ("needs_input", "dangerous_unconfirmed"))
        self.assertEqual([], ex.tool_calls)

    def test_turn2_confirmed_allows_highlight_while_refusal_stays_blocked(self):
        ex_yes = _HarnessExecutor(earlier_words="把角色合同经办员删掉")
        s_yes = _state("确认，删掉吧", (_FakeElement("e72", "删除"),))
        res_yes = ex_yes._invoke_tool(s_yes, "highlight", {"index": 72}, {})
        self.assertEqual("executed:highlight", res_yes.feedback)
        self.assertEqual([("highlight", {"index": 72})], ex_yes.tool_calls)

        ex_no = _HarnessExecutor(earlier_words="把角色合同经办员删掉")
        s_no = _state("算了，别删了", (_FakeElement("e72", "删除"),))
        res_no = ex_no._invoke_tool(s_no, "highlight", {"index": 72}, {})
        self.assertEqual((res_no.state, res_no.error_code), ("needs_input", "dangerous_unconfirmed"))
        self.assertEqual([], ex_no.tool_calls)

    def test_unconfirmed_check_does_not_mutate_turn_marked_or_call_underlying_tool(self):
        ex = _HarnessExecutor(earlier_words="")
        s = _state("删除角色", (_FakeElement("e72", "删除"),))
        turn: dict = {}
        with patch.object(ex, "_tool", wraps=ex._tool) as spy:
            res = ex._invoke_tool(s, "highlight", {"index": 72}, turn)
        self.assertEqual("dangerous_unconfirmed", res.error_code)
        spy.assert_not_called()
        self.assertNotIn("marked", turn)


if __name__ == "__main__":
    unittest.main()
