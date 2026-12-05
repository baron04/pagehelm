"""Application-owned click policies narrow a disabled click without widening writes."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from web_operation_agent.business.approvals import ApprovalWatch
from web_operation_agent.business.control import ReadOnlyControl
from web_operation_agent.business.writes import WriteWatch
from web_operation_agent.composition.binding import bind_application
from web_operation_agent.execution.budget import TurnBudget
from web_operation_agent.execution.click_policy import (
    ClickPolicy,
    click_policy_refusal,
    reviewed_destination,
)
from web_operation_agent.execution.harness import HarnessTurnContext, TurnHarness
from web_operation_agent.execution.product import AgentTurnConfig
from web_operation_agent.schemas import (
    SCHEMA_VERSIONS,
    ActionReceipt,
    ElementRef,
    PageObservation,
)
from web_operation_agent.state.ledger import SessionLedger
from web_operation_agent.tests.execution.product_support import _Channel
from web_operation_agent.tests.support.application import _InvoiceAdapter
from web_operation_agent.tests.support.business import _Chat


class _Reviewed:
    def decide(self, observation: PageObservation, element: ElementRef) -> str:
        return "" if element.role == "tab" else "only tabs on this page are reviewed"


class _Broken:
    def decide(self, observation: PageObservation, element: ElementRef) -> str:
        raise RuntimeError("policy failed")


class _WithDestinations(_Reviewed):
    def allows_destination(self, url: str) -> bool:
        return url == "/reviewed"


def _page(epoch: int = 1) -> PageObservation:
    return PageObservation(
        schema_version=SCHEMA_VERSIONS["PageObservation"],
        epoch=epoch,
        url="https://ledger.example/invoices",
        title="Invoices",
        landmarks=["Invoices"],
        elements=[
            ElementRef("e1", "tab", "Overview", "button", epoch),
            ElementRef("e2", "button", "Delete", "button", epoch),
        ],
    )


class ClickPolicyTests(unittest.TestCase):
    def test_protocol_and_refusal_helpers_fail_closed(self):
        obs = _page()
        self.assertIsInstance(_Reviewed(), ClickPolicy)
        self.assertEqual(click_policy_refusal(_Reviewed(), obs, "e1"), "")
        self.assertIn("only tabs", click_policy_refusal(_Reviewed(), obs, "e2"))
        self.assertIn("not on the current page", click_policy_refusal(_Reviewed(), obs, "e99"))
        self.assertIn("RuntimeError", click_policy_refusal(_Broken(), obs, "e1"))
        self.assertTrue(reviewed_destination(_WithDestinations(), "/reviewed"))
        self.assertFalse(reviewed_destination(_WithDestinations(), "/other"))
        self.assertFalse(reviewed_destination(_Reviewed(), "/reviewed"))

    def test_config_rejects_click_policy_when_click_is_not_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(TypeError):
                AgentTurnConfig(
                    supported_scope="Read only.",
                    ledger_path=Path(tmp) / "bad.jsonl",
                    disabled_actions=frozenset({"click", "submit"}),
                    click_policy=object(),
                )
            with self.assertRaises(ValueError):
                AgentTurnConfig(
                    supported_scope="Read only.",
                    ledger_path=Path(tmp) / "a.jsonl",
                    disabled_actions=frozenset({"submit"}),
                    click_policy=_Reviewed(),
                )
            cfg = AgentTurnConfig(
                supported_scope="Read only.",
                ledger_path=Path(tmp) / "a.jsonl",
                disabled_actions=frozenset({"click", "submit"}),
                click_policy=_Reviewed(),
            )
            self.assertIsInstance(cfg.click_policy, _Reviewed)

    def test_harness_dispatch_allows_reviewed_click_and_refuses_unreviewed(self):
        class _Browser:
            def __init__(self):
                self.actions = []

            def execute_with_budget(self, action, args, *, expect_navigation=False, timeout_s=None, **_kw):
                self.actions.append((action, args))
                after = _page(epoch=2)
                return ActionReceipt(
                    schema_version=1,
                    command_id="c1",
                    action=action,
                    args_echo=dict(args),
                    ok=True,
                    url_before=after.url,
                    url_after=after.url,
                    observation=after,
                )

        with tempfile.TemporaryDirectory() as tmp:
            ledger = SessionLedger(Path(tmp) / "audit.jsonl", "click-policy")
            cfg = AgentTurnConfig(
                supported_scope="Read only.",
                ledger_path=Path(tmp) / "audit.jsonl",
                disabled_actions=frozenset({"click", "submit"}),
                click_policy=_Reviewed(),
            )
            harness = TurnHarness(
                channel=_Channel(page_url="https://ledger.example/invoices"),
                config=cfg,
                chat=_Chat([]),
                application=bind_application(_InvoiceAdapter()),
                control=ReadOnlyControl(),
                run_id_factory=lambda _m: "click-policy",
                disabled_page_actions=frozenset({"click", "submit"}),
            )
            browser = _Browser()
            state = HarnessTurnContext(
                message=SimpleNamespace(message_id="m1", text="switch tab"),
                run_id="click-policy",
                ledger=ledger,
                browser=browser,
                writes=WriteWatch(control=ReadOnlyControl(), ledger=ledger, run_id="click-policy"),
                approvals=ApprovalWatch(
                    ledger=ledger, run_id="click-policy", principal=None,
                    session_id="s", turn_id="m1", cancelled=lambda: False,
                ),
                obs=_page(1),
                started_at=0.0,
                budget=TurnBudget(steps=4, seconds=30),
            )
            allowed = harness.dispatch_browser(state, "click", {"ref": "e1"})
            self.assertIsNotNone(allowed)
            self.assertEqual(browser.actions, [("click", {"ref": "e1"})])

            refused = harness.dispatch_browser(state, "click", {"ref": "e2"})
            self.assertIsNone(refused)
            self.assertEqual(state.terminal_reason, "agent_refused")
            self.assertEqual(len(browser.actions), 1)
            decisions = ledger.of_kind("click_policy_decision")
            self.assertEqual([d["allowed"] for d in decisions], [True, False])

    def test_harness_dispatch_fails_closed_on_broken_policy_unknown_ref_or_missing_policy(self):
        class _Browser:
            def __init__(self):
                self.actions = []

            def execute_with_budget(self, action, args, **_kw):
                self.actions.append((action, args))
                raise AssertionError("browser must not execute refused click")

        for label, policy, ref, expect_decision in (
            ("broken_policy", _Broken(), "e1", True),
            ("unknown_ref", _Reviewed(), "e99", True),
            ("no_policy", None, "e1", False),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                ledger = SessionLedger(Path(tmp) / "audit.jsonl", f"click-{label}")
                cfg = AgentTurnConfig(
                    supported_scope="Read only.",
                    ledger_path=Path(tmp) / "audit.jsonl",
                    disabled_actions=frozenset({"click", "submit"}),
                    click_policy=policy,
                )
                harness = TurnHarness(
                    channel=_Channel(page_url="https://ledger.example/invoices"),
                    config=cfg,
                    chat=_Chat([]),
                    application=bind_application(_InvoiceAdapter()),
                    control=ReadOnlyControl(),
                    run_id_factory=lambda _m: f"click-{label}",
                    disabled_page_actions=frozenset({"click", "submit"}),
                )
                browser = _Browser()
                state = HarnessTurnContext(
                    message=SimpleNamespace(message_id="m1", text="switch tab"),
                    run_id=f"click-{label}",
                    ledger=ledger,
                    browser=browser,
                    writes=WriteWatch(control=ReadOnlyControl(), ledger=ledger, run_id=f"click-{label}"),
                    approvals=ApprovalWatch(
                        ledger=ledger, run_id=f"click-{label}", principal=None,
                        session_id="s", turn_id="m1", cancelled=lambda: False,
                    ),
                    obs=_page(1),
                    started_at=0.0,
                    budget=TurnBudget(steps=4, seconds=30),
                )
                self.assertIsNone(harness.dispatch_browser(state, "click", {"ref": ref}))
                self.assertEqual(state.terminal_reason, "agent_refused")
                self.assertEqual(browser.actions, [])
                self.assertEqual(len(ledger.of_kind("goal_action_disabled")), 1)
                decisions = ledger.of_kind("click_policy_decision")
                if expect_decision:
                    self.assertEqual([d["allowed"] for d in decisions], [False])
                else:
                    self.assertEqual(decisions, [])


if __name__ == "__main__":
    unittest.main()
