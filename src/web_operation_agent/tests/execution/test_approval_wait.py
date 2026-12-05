"""Time spent waiting on a person's answer is theirs, not the turn's."""
from __future__ import annotations

import tempfile
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from web_operation_agent.business.approvals import ApprovalWatch
from web_operation_agent.business.control import ReadOnlyControl
from web_operation_agent.composition.binding import bind_application
from web_operation_agent.execution import harness as harness_mod
from web_operation_agent.execution.harness import TurnHarness
from web_operation_agent.execution.product import AgentTurnConfig
from web_operation_agent.state.ledger import SessionLedger
from web_operation_agent.tests.execution.product_support import (
    _Channel,
    _RemoteBrowser,
    _message,
    _principal,
)
from web_operation_agent.tests.support.application import _InvoiceAdapter
from web_operation_agent.tests.support.business import _Chat
from web_operation_agent.tests.support.execution import _obs


@dataclass
class _Grant:
    decision: str
    plan_digest: str
    approval_id: str = "approval-nav"


class _SlowPerson:
    """Takes `seconds` to approve, and remembers the context it was asked under."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.contexts = []

    def __call__(self, plan, *, context=None):
        self.contexts.append(context)
        time.sleep(self.seconds)
        return _Grant(decision="approved", plan_digest=plan.content_digest)


class WaitingOnAPersonMovesTheDeadline(unittest.TestCase):
    def test_the_wait_is_given_back_and_the_waiting_operation_outlives_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            person = _SlowPerson(0.2)
            watch = ApprovalWatch(
                ledger=SessionLedger(Path(tmp) / "audit.jsonl", "wait"), run_id="run",
                principal=_principal(), session_id="session", turn_id="turn",
                operation_confirmation=person, cancelled=lambda: False,
                operation_hold_s=30)
            deadline = int(time.time() * 1000) + 5_000
            watch.start_turn(deadline)

            reason, _ = watch.confirm_operation(1, _obs(1), action="goto", url="/y")

            self.assertEqual(reason, "")
            self.assertEqual(person.contexts[0].expires_at, deadline + 30_000)
            self.assertGreaterEqual(watch.waited_ms, 200)
            self.assertEqual(watch.deadline_ms, deadline + watch.waited_ms)
            self.assertEqual(watch.context(2, "read").expires_at, watch.deadline_ms)

    def test_turn_harness_budget_is_not_exhausted_by_the_time_a_person_took(self):
        url = "https://ledger.example/invoices"

        class _SlowApprovalChannel(_Channel):
            def wait_for_approval(self, request, *, timeout_s: float):
                time.sleep(0.35)
                return super().wait_for_approval(request, timeout_s=timeout_s)

        with tempfile.TemporaryDirectory() as tmp:
            channel = _SlowApprovalChannel(
                page_url=url,
                principal=_principal(application_id="ledger-demo"),
            )
            harness = TurnHarness(
                channel=channel,
                config=AgentTurnConfig(
                    supported_scope="Open the invoice.",
                    ledger_path=Path(tmp) / "audit.jsonl",
                    wall_budget_s=1,
                    confirm_page_operations=True,
                ),
                chat=_Chat([]),
                application=bind_application(_InvoiceAdapter()),
                control=ReadOnlyControl(),
                run_id_factory=lambda _m: "wait-harness",
            )
            with patch.object(harness_mod, "RemoteBrowserClient", _RemoteBrowser):
                state, _ = harness.bind_turn(_message(url))
            state.approvals.start_turn(int((state.started_at + 1.0) * 1000))
            # Shrink the bound TurnBudget wall window below the approval wait to prove
            # TurnHarness.bind_turn wired TurnBudget.clock to subtract approvals.waited_ms.
            state.budget.seconds = 0.25

            reason, _ = state.approvals.confirm_operation(1, state.obs, action="goto", url="/invoices/1")

            self.assertEqual(reason, "")
            self.assertGreaterEqual(state.approvals.waited_ms, 350)
            state.budget.check()
            self.assertGreater(state.budget.remaining(), 0.0)


if __name__ == "__main__":
    unittest.main()
