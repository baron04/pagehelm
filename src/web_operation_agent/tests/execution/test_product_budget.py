"""ModelDrivenTurnExecutor shares one step/wall budget and carries page leave across turns."""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from web_operation_agent.business.control import ReadOnlyControl
from web_operation_agent.composition.binding import bind_application
from web_operation_agent.execution import harness as harness_mod
from web_operation_agent.execution import model_loop_thinking
from web_operation_agent.execution.action_admission import ActionEffect, ActionPermit
from web_operation_agent.execution.model_loop import ModelDrivenTurnExecutor
from web_operation_agent.execution.model_loop_contracts import (
    LoopProcedure,
    LoopToolResult,
    ModelLoopProfile,
)
from web_operation_agent.execution.product import AgentTurnConfig
from web_operation_agent.modeling.client import ProviderError
from web_operation_agent.schemas import POTENTIALLY_WRITING_ACTIONS
from web_operation_agent.tests.execution.product_support import (
    _Channel,
    _RemoteBrowser,
    _message,
    _principal,
)
from web_operation_agent.tests.support.application import _InvoiceAdapter
from web_operation_agent.tests.support.chat_port_contract import CancellableChatDouble


def _finish_reply(status: str = "cannot", answer: str = "stopped"):
    return {"tool_calls": [{"id": "finish-1", "function": {
        "name": "finish", "arguments": json.dumps({"status": status, "answer": answer})}}]}


class _Chat(CancellableChatDouble):
    def __init__(self, replies, *, after_call=lambda: None):
        self.replies = list(replies)
        self.after_call = after_call
        self.calls = []

    def complete(self, messages, tools, run_id, **kwargs):
        self.calls.append({"run_id": run_id, "timeout_s": kwargs.get("timeout_s")})
        reply = self.replies.pop(0)
        self.after_call()
        if isinstance(reply, Exception):
            raise reply
        return reply


class _GoalPort:
    def capabilities(self):
        return frozenset()


class _GotoPolicy:
    application_id = "ledger-demo"
    required_scope = "companies:read"
    actions = frozenset({"goto"})

    def admit(self, intent, *, context, checkpoint):
        checkpoint()
        return ActionPermit(
            intent.binding_digest,
            ActionEffect.NAVIGATION,
            "ledger-nav-v1",
            intent.arguments["url"],
        )

    def verify(self, permit, intent, receipt, *, observation, context, checkpoint):
        checkpoint()
        return observation.url == permit.postcondition


class _GuardedRemoteBrowser(_RemoteBrowser):
    def execute(self, action, args=None, expect_navigation=False):
        before_url = self.channel.latest_observation_envelope.observation.url
        receipt = super().execute(action, args, expect_navigation=expect_navigation)
        if action == "goto" and args and args.get("url"):
            after = replace(receipt.observation, url=args["url"], render_state="ready")
            self.url = args["url"]
            receipt = replace(
                receipt,
                url_before=before_url,
                url_after=args["url"],
                observation=after,
                write_guard_held=True,
                navigated=True,
            )
            self.channel.latest_observation_envelope = replace(
                self.channel.latest_observation_envelope,
                page_epoch=after.epoch,
                observation=after,
            )
        else:
            after = replace(receipt.observation, url=before_url, render_state="ready")
            receipt = replace(
                receipt,
                url_before=before_url,
                url_after=before_url,
                observation=after,
                write_guard_held=True,
            )
        return receipt


def _profile() -> ModelLoopProfile:
    class _ReadProc:
        def execute(self, arguments, *, context):
            return LoopToolResult("read ok", kind="read")

    class _GotoProc:
        def execute(self, arguments, *, context):
            outcome = context.page.execute("goto", {"url": arguments["url"]}, navigating=True)
            return LoopToolResult("navigated", kind="page", state=outcome.state, error_code=outcome.error_code)

    read_schema = json.dumps({"type": "function", "function": {
        "name": "read_step", "description": "Read", "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}})
    goto_schema = json.dumps({"type": "function", "function": {
        "name": "open_page", "description": "Open", "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"], "additionalProperties": False}}})
    return ModelLoopProfile(
        "Read only.",
        (
            LoopProcedure(read_schema, _ReadProc(), "read", "companies:read"),
            LoopProcedure(goto_schema, _GotoProc(), "page", "companies:read"),
        ),
        lambda obs, _m: obs.content,
        lambda _r, _c: "",
    )


def _guarded_channel(cls=_Channel, *, url: str):
    channel = cls(page_url=url, principal=_principal(application_id="ledger-demo"))
    obs = replace(channel.latest_observation_envelope.observation, render_state="ready")
    channel.latest_observation_envelope = replace(
        channel.latest_observation_envelope, observation=obs
    )
    channel.page_write_guard = "/guard"
    return channel


class ProductSharedBudgetTests(unittest.TestCase):
    URL = "https://ledger.example/invoices"

    def _execute(self, chat, *, steps=3, seconds=60, channel=None, clock=None, action_policy=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.jsonl"
            bound_channel = channel or _guarded_channel(url=self.URL)
            executor = ModelDrivenTurnExecutor(
                channel=bound_channel,
                chat=chat,
                control=ReadOnlyControl(),
                application=bind_application(_InvoiceAdapter()),
                goal_port=_GoalPort(),
                profile=_profile(),
                run_id_factory=lambda _m: "budget-test",
                config=AgentTurnConfig(
                    supported_scope="Read the page only.",
                    ledger_path=path,
                    step_budget=steps,
                    wall_budget_s=seconds,
                    disabled_actions=POTENTIALLY_WRITING_ACTIONS - {"goto"},
                    confirm_page_operations=True,
                    require_identity=True,
                    action_policy=action_policy,
                ),
                verify=False,
            )
            browser_cls = _GuardedRemoteBrowser if action_policy is not None else _RemoteBrowser
            with (
                patch.object(harness_mod, "RemoteBrowserClient", browser_cls),
                patch.object(model_loop_thinking, "MODEL_RETRY_BASE_DEFAULT_S", 0),
            ):
                if clock is None:
                    result = executor.execute(_message(self.URL))
                else:
                    with (
                        patch.object(harness_mod.time, "monotonic", lambda: clock[0]),
                        patch("web_operation_agent.business.approvals.time.monotonic", lambda: clock[0]),
                    ):
                        result = executor.execute(_message(self.URL))
            events = [json.loads(line) for line in path.read_text().splitlines()]
            return result, events, browser_cls.instances[-1]

    def test_transient_retry_cannot_exceed_the_request_limit(self):
        chat = _Chat([ProviderError("synthetic outage", code="provider_unavailable"), _finish_reply()])
        result, events, browser = self._execute(chat, steps=1)
        self.assertEqual(result.terminal_reason, "step_budget")
        self.assertEqual(len(chat.calls), 1)
        self.assertEqual(browser.actions, [])
        receipt = next(e for e in events if e["event"] == "goal_run_receipt")
        self.assertEqual(receipt["model_requests"], 1)
        self.assertEqual(receipt["budget"]["terminal_reason"], "step_budget")
        self.assertEqual(sum(e["event"] == "goal_run_receipt" for e in events), 1)

    def test_the_last_allowed_retry_may_finish_without_another_request(self):
        chat = _Chat([ProviderError("synthetic outage", code="provider_unavailable"), _finish_reply()])
        result, events, _ = self._execute(chat, steps=2)
        self.assertEqual(result.terminal_reason, "agent_refused")
        self.assertEqual(len(chat.calls), 2)
        receipt = next(e for e in events if e["event"] == "goal_run_receipt")
        self.assertEqual(receipt["model_outcomes"], {"failed": 1, "succeeded": 1})
        self.assertEqual(receipt["budget"]["model_requests_used"], 2)

    def test_default_two_minute_turn_stops_after_late_model_reply(self):
        budget = AgentTurnConfig(supported_scope="Read the page only.",
                                 ledger_path=Path("unused-audit.jsonl")).wall_budget_s
        self.assertEqual(budget, 120)
        clock = [100.0]
        chat = _Chat(
            [{"tool_calls": [{"id": "r1", "function": {"name": "read_step", "arguments": "{}"}}]}, _finish_reply()],
            after_call=lambda: clock.__setitem__(0, clock[0] + 121),
        )
        result, events, browser = self._execute(chat, seconds=budget, clock=clock)
        self.assertEqual(result.terminal_reason, "wall_clock_budget")
        self.assertEqual(len(chat.calls), 1)
        self.assertEqual(browser.actions, [])
        self.assertTrue(any(event["event"] == "goal_run_receipt" for event in events))

    def test_cancellation_during_model_call_stops_before_next_call(self):
        channel = _guarded_channel(url=self.URL)
        chat = _Chat(
            [{"tool_calls": [{"id": "r1", "function": {"name": "read_step", "arguments": "{}"}}]}, _finish_reply()],
            after_call=lambda: setattr(channel, "cancelled", True),
        )
        result, _, browser = self._execute(chat, channel=channel)
        self.assertEqual(result.terminal_reason, "user_cancelled")
        self.assertEqual(len(chat.calls), 1)
        self.assertEqual(browser.actions, [])

    def test_waiting_for_authenticated_approval_does_not_spend_the_turn_deadline(self):
        clock = [100.0]

        class _SlowPerson(_Channel):
            def wait_for_approval(self, *args, **kwargs):
                clock[0] += 2.0
                return super().wait_for_approval(*args, **kwargs)

        channel = _guarded_channel(_SlowPerson, url=self.URL)
        chat = _Chat([
            {"tool_calls": [{"id": "nav", "function": {
                "name": "open_page",
                "arguments": json.dumps({"url": "https://ledger.example/invoices/invoice-1"}),
            }}]},
            _finish_reply("done", "Opened invoice 1."),
        ])
        result, _, browser = self._execute(
            chat, steps=4, seconds=1, channel=channel, clock=clock, action_policy=_GotoPolicy()
        )
        self.assertIn("goto", browser.actions)
        self.assertEqual(result.terminal_reason, "agent_finished")
        self.assertEqual(len(chat.calls), 2)
        self.assertEqual([a.kind for a in channel.approvals], ["operate"])


class ProductPageLeaveTests(unittest.TestCase):
    def test_leave_to_work_the_page_carries_across_turns_until_new_conversation(self):
        url = "https://ledger.example/invoices"
        targets = (
            "https://ledger.example/invoices/invoice-1",
            "https://ledger.example/invoices/invoice-2",
            "https://ledger.example/invoices/invoice-3",
        )
        channel = _guarded_channel(url=url)
        replies = []
        for target in targets:
            replies.extend((
                {"tool_calls": [{"id": "nav", "function": {
                    "name": "open_page", "arguments": json.dumps({"url": target})}}]},
                _finish_reply("done", "Opened."),
            ))
        chat = _Chat(replies)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.jsonl"
            executor = ModelDrivenTurnExecutor(
                channel=channel,
                chat=chat,
                control=ReadOnlyControl(),
                application=bind_application(_InvoiceAdapter()),
                goal_port=_GoalPort(),
                profile=_profile(),
                run_id_factory=lambda m: "leave-" + m.message_id,
                config=AgentTurnConfig(
                    supported_scope="Read the page only.",
                    ledger_path=path,
                    step_budget=4,
                    wall_budget_s=60,
                    disabled_actions=POTENTIALLY_WRITING_ACTIONS - {"goto"},
                    confirm_page_operations=True,
                    require_identity=True,
                    action_policy=_GotoPolicy(),
                ),
                verify=False,
            )
            gone = []
            with patch.object(harness_mod, "RemoteBrowserClient", _GuardedRemoteBrowser):
                for i, fresh in enumerate((False, False, True)):
                    channel.new_conversation_pending = fresh
                    page_url = channel.latest_observation_envelope.observation.url
                    result = executor.execute({**_message(page_url), "message_id": f"message-{i}"})
                    self.assertEqual(result.terminal_reason, "agent_finished")
                    gone.append("goto" in _GuardedRemoteBrowser.instances[-1].actions)
        self.assertEqual(gone, [True, True, True])
        # Turn 0 asks once, Turn 1 (fresh=False) reuses granted leave, Turn 2 (fresh=True) resets.
        self.assertEqual([a.kind for a in channel.approvals], ["operate", "operate"])


if __name__ == "__main__":
    unittest.main()
