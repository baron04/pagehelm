"""Consolidated execution invariants: approval wait, operation confirmation, passive events, tool alternatives, terminal language, and value provenance."""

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
import json
from web_operation_agent import schemas as S
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from web_operation_agent.business.dispatch_evidence import (
    mutation_evidence, mutation_transport, verified_after_readback)
from web_operation_agent.execution.events import TurnEvents, turn_interval
from web_operation_agent.execution.receipt import MeasuredChat, TurnReceipt
from web_operation_agent.tests.execution.test_receipt import Chat
from web_operation_agent.business.errors import BusinessToolRequestError
from web_operation_agent.business.tools.registry import _validate_schema, validate_input
import re
from web_operation_agent.execution import product
from web_operation_agent.execution.product import AgentTurnMessage
from web_operation_agent.tests.execution.product_support import _message
from web_operation_agent.execution.value_source import (
    Entry, Receipt, SourceLedger, amounts_in, check_entries, cn_number, moments_in)

# --- test_approval_wait.py ---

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

# --- test_operation_confirmation.py ---

class ApprovalKindParityTests(unittest.TestCase):
    def test_an_operate_request_round_trips_and_an_unknown_kind_is_refused(self):
        request = S.ApprovalRequest(
            schema_version=1,
            approval_id="approval-operate",
            effect="在页面上帮你完成这件事",
            targets=("会打开页面、点击、填写和选择",),
            expires_at=2_000_000_000_000,
            kind="operate",
        )
        self.assertEqual(S.ApprovalRequest.from_json(request.to_json()), request)
        legacy = request.to_json()
        del legacy["kind"]
        self.assertEqual(
            S.ApprovalRequest.from_json(legacy).kind,
            "write",
            "a request recorded before kinds existed was a write approval",
        )
        for kind in ("maybe", "navigation"):
            with self.assertRaises(S.SchemaError):
                S.ApprovalRequest(
                    schema_version=1,
                    approval_id="approval-x",
                    effect="e",
                    targets=("t",),
                    expires_at=2_000_000_000_000,
                    kind=kind,
                )

    def test_the_panel_and_the_wire_type_know_the_same_kinds(self):
        """Which cards can be declined is the panel's; which kinds exist is the wire's."""
        presentation = json.loads(
            (
                Path(__file__).resolve().parents[4]
                / "frontend"
                / "src"
                / "presentation.json"
            ).read_text(encoding="utf-8")
        )
        kinds = {name for name in presentation["approval_kinds"] if name != "comment"}
        self.assertEqual(kinds, set(S.APPROVAL_KINDS))


if __name__ == "__main__":
    unittest.main()

# --- test_passive_events.py ---

class PassiveEventsTests(unittest.TestCase):
    def test_channel_acceptance_precedes_executor_context_without_duplicate_event(self):
        clock = [10]
        delivered = []
        events = TurnEvents(delivered.append, clock=lambda: clock[0])
        events.accepted("normal-turn")
        clock[0] = 20
        with events.turn("normal-turn"), turn_interval("application"):
            events.accepted("queued-turn")
            self.assertEqual(events.latest_turn_id, "normal-turn")
        snapshot = events.snapshot("normal-turn")
        self.assertEqual(snapshot["events"], [e for e in delivered if e["turn_id"] == "normal-turn"])
        self.assertEqual(snapshot["events"][0]["monotonic_ns"], 10)
        self.assertEqual(sum(e["kind"] == "request_received" for e in snapshot["events"]), 1)
        delivered[0]["kind"] = "observer-owned-copy"
        self.assertEqual(events.snapshot("normal-turn")["events"][0]["kind"], "request_received")

    def test_parallel_model_failure_closes_intervals_on_one_clock_without_content(self):
        class Fails(Chat):
            def complete(self, *args, **kwargs):
                raise RuntimeError("private failure")
        emitted = []
        events = TurnEvents(emitted.append)
        with events.turn("normal-turn"):
            receipt = TurnReceipt()
            model = MeasuredChat(Fails(), receipt, remaining_s=lambda: 10)
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(model.complete, [{"role": "user", "content": "private request"}], [], "run")
                    for _ in range(2)]
                for future in futures:
                    with self.assertRaises(RuntimeError):
                        future.result()
        self.assertEqual(len({e["clock_id"] for e in emitted}), 1)
        self.assertEqual({e["turn_id"] for e in emitted}, {"normal-turn"})
        self.assertEqual(sum(e["kind"] == "model_begin" for e in emitted), 2)
        for begin in [e for e in emitted if e["kind"].endswith("_begin")]:
            end, = [e for e in emitted if e["kind"] == begin["kind"].replace("_begin", "_end")
                and e["interval_id"] == begin["interval_id"]]
            self.assertGreaterEqual(end["monotonic_ns"], begin["monotonic_ns"])
        self.assertNotIn("private", json.dumps(emitted))

    def test_broken_observer_marks_missing_evidence_without_breaking_execution(self):
        def unavailable(event):
            event["kind"] = "modified"
            raise RuntimeError("observer unavailable")
        events = TurnEvents(unavailable)
        with events.turn("normal-turn"), turn_interval("page"):
            completed = True
        self.assertTrue(completed)
        self.assertFalse(events.snapshot("normal-turn")["delivery_complete"])
        self.assertEqual(events.snapshot("normal-turn")["events"][0]["kind"], "request_received")

    def test_actual_transport_is_distinct_from_claim_and_survives_lost_readback(self):
        events = TurnEvents()
        proposal = SimpleNamespace(content_digest="digest")
        approval = SimpleNamespace(approval_id="approval")
        context = SimpleNamespace(operation_id="authorized-effect")
        with events.turn("normal-turn"):
            with mutation_evidence(proposal, approval, context) as evidence:
                evidence.claimed()  # Native prechecks refused before any transport.
            with self.assertRaises(RuntimeError), mutation_evidence(proposal, approval, context) as evidence:
                evidence.claimed()
                with mutation_transport() as transport:
                    transport.applied()
                raise RuntimeError("lost readback")
        before, after = events.snapshot("normal-turn")["receipts"]
        self.assertEqual((before["dispatch_state"], before["dispatch_count"], before["effect_status"]),
            ("not-dispatched", 0, "not-applicable"))
        self.assertEqual((after["dispatch_state"], after["dispatch_count"], after["effect_status"]),
            ("dispatched", 1, "applied"))
        self.assertEqual(before["operation_id"], after["operation_id"])

    def test_unknown_component_duplicate_and_unbound_transports_remain_visible(self):
        events = TurnEvents()
        with events.turn("normal-turn"):
            with mutation_evidence(SimpleNamespace(content_digest="digest"),
                    SimpleNamespace(approval_id="approval"), SimpleNamespace(operation_id="effect")) as evidence:
                evidence.claimed()
                with mutation_transport("first") as transport:
                    transport.applied()
                with mutation_transport("second"):
                    pass  # An uncertain second component is not silently applied.
                with mutation_transport("first") as transport:
                    transport.applied()  # A duplicate is not hidden by component naming.
            with mutation_transport():
                pass
        observed = events.snapshot("normal-turn")
        receipt, = observed["receipts"]
        self.assertEqual(receipt["dispatch_count"], 2)
        self.assertEqual(receipt["effect_status"], "unknown")
        self.assertEqual(len(receipt["components"]), 3)
        self.assertEqual(observed["unbound_mutations"], 1)

    def test_exact_actor_readback_can_prove_one_uncertain_transport(self):
        events = TurnEvents()
        with events.turn("normal-turn"):
            with mutation_evidence(SimpleNamespace(content_digest="digest"),
                    SimpleNamespace(approval_id="approval"), SimpleNamespace(operation_id="effect")):
                with mutation_transport():
                    pass  # The response was lost after native dispatch.
                verified_after_readback()
                with self.assertRaises(ValueError):
                    verified_after_readback()  # Proof is consumed once.
        receipt, = events.snapshot("normal-turn")["receipts"]
        self.assertEqual(receipt["effect_status"], "applied")
        self.assertEqual(receipt["components"][0]["proof"], "actor_readback")

# --- test_product_tool_alternatives.py ---

class ToolAlternativesTests(unittest.TestCase):
    def test_each_scalar_shape_and_a_bounded_scalar_array_is_validated(self):
        scalar = {"anyOf": [{"type": "string", "maxLength": 4}, {"type": "number"},
                             {"type": "boolean"}, {"type": "null"}]}
        schema = {"anyOf": [scalar, {"type": "array", "maxItems": 2, "items": scalar}]}
        _validate_schema(schema)
        for value in ("name", 0, 1.2, True, None, [1, "two"], [None, False]):
            with self.subTest(value=value):
                validate_input(schema, value)
        for value in ({"private": "secret"}, "too long", [1, 2, 3], [[1]], float("nan")):
            with self.subTest(value=value), self.assertRaises(BusinessToolRequestError) as caught:
                validate_input(schema, value)
            self.assertNotIn("secret", str(caught.exception))

    def test_invalid_alternatives_fail_at_installation_including_unknown_branch_keywords(self):
        for schema in ({"anyOf": []}, {"anyOf": [{"type": "string"}]},
                {"anyOf": [{"type": "null"}] * 7},
                {"anyOf": [{"type": "string"}, {"type": "null"}], "type": "string"},
                {"anyOf": [{"type": "string"}, {"type": "object", "patternProperties": {}}]}):
            with self.subTest(schema=schema), self.assertRaises(ValueError):
                _validate_schema(schema)

    def test_number_and_null_branches_do_not_accept_boolean_as_a_number(self):
        schema = {"anyOf": [{"type": "number"}, {"type": "null"}]}
        _validate_schema(schema)
        with self.assertRaises(BusinessToolRequestError):
            validate_input(schema, True)
        with self.assertRaises(BusinessToolRequestError):
            validate_input({"type": "null"}, "null")


if __name__ == "__main__":
    unittest.main()

# --- test_terminal_language.py ---

def _answer(reason: str, text: str) -> str:
    return product.render_neutral_user_answer(product.AgentAnswerContext(
        message=AgentTurnMessage.from_wire({**_message(), "text": text}),
        agent=product.RunResult(run_id="run", task_ref="task", arm="U",
                                terminal_reason=reason,
                                detail="the user stopped this task while the provider was working"),
        business_result=None, max_chars=4_000))


class TheFallbackSpeaksTheReadersLanguage(unittest.TestCase):
    REASONS = {"user_cancelled": "已取消。", "approval_denied": "已取消。",
               "approval_expired": product.panel_contract()["notices"]["approval_expired"],
               "page_observation_failed": "读取页面状态失败，本次请求未完成。请刷新页面后重新发送需求。",
               "operation_not_confirmed": "已取消，助手没有动这个页面。",
               "indeterminate_write": "这次操作的结果不确定，没有自动重试。",
               "step_budget": "任务在完成前就结束了。",
               "wall_clock_budget": "任务在完成前就结束了。",
               "agent_refused": "这个请求没能完成。",
               "agent_finished": "这一轮已结束，但没有给出回答。"}

    def test_a_chinese_turn_ends_in_chinese(self):
        for reason, expected in self.REASONS.items():
            with self.subTest(reason=reason):
                answer = _answer(reason, "逐条列出全部客户的名称、电话和邮箱")
                self.assertEqual(answer, expected)
                self.assertIsNone(re.search(r"[A-Za-z]{3,}", answer))

    def test_an_english_turn_keeps_its_sentences(self):
        self.assertEqual(_answer("user_cancelled", "List every customer."),
                         "The requested action was cancelled.")
        self.assertEqual(_answer("indeterminate_write", "Invoice S00010."),
                         "The action outcome is uncertain. It was not retried automatically.")

    def test_the_internal_detail_is_never_the_answer(self):
        for reason in self.REASONS:
            with self.subTest(reason=reason):
                self.assertNotIn("stopped this task", _answer(reason, "列出客户"))


if __name__ == "__main__":
    unittest.main()

# --- test_value_source.py ---

def verdict(entry, words, receipts=()):
    ledger = SourceLedger([entry], list(receipts))
    return check_entries(ledger, words)[0]


class ValueSourceTests(unittest.TestCase):
    def test_value_in_the_words_passes(self):
        got = verdict(Entry("name", "王小明"), ["给客户新增联系人王小明"])
        self.assertEqual((got.ok, got.source), (True, "user_text"))

    def test_spacing_and_punctuation_are_ignored(self):
        self.assertTrue(verdict(Entry("name", "Acme 科技"), ["客户叫 Acme科技。"]).ok)

    def test_spoken_date_and_time_match_the_form_value(self):
        words = ["把拜访安排在11月12号下午两点"]
        self.assertTrue(verdict(Entry("time", "2026-11-12 14:00:00", kind="datetime"), words).ok)
        self.assertFalse(verdict(Entry("time", "2026-11-12 10:00:00", kind="datetime"), words).ok)
        self.assertFalse(verdict(Entry("time", "2026-11-13 14:00:00", kind="datetime"), words).ok)

    def test_a_date_alone_does_not_license_a_time_of_day(self):
        self.assertFalse(verdict(Entry("time", "2026-11-12 09:30:00"), ["11月12号"]).ok)
        self.assertTrue(verdict(Entry("day", "2026-11-12"), ["11月12号"]).ok)

    def test_amounts_by_meaning(self):
        self.assertTrue(verdict(Entry("amount", "20000"), ["金额两万元"]).ok)
        self.assertTrue(verdict(Entry("amount", "3500"), ["报价3500"]).ok)
        self.assertTrue(verdict(Entry("amount", "12000"), ["1.2万"]).ok)
        self.assertFalse(verdict(Entry("amount", "9999"), ["金额两万元"]).ok)

    def test_a_chosen_candidate_passes_and_an_invented_value_does_not(self):
        self.assertEqual(verdict(Entry("customerId", "3", label="Acme", candidate=True), ["选客户"]).source,
                         "candidate")
        got = verdict(Entry("name", "李雷"), ["新增联系人"])
        self.assertEqual((got.ok, got.reason), (False, "not_from_the_person"))

    def test_receipt_for_the_same_field_only(self):
        receipts = [Receipt("start", "2026-11-13 09:00:00")]
        self.assertTrue(verdict(Entry("start", "2026-11-13 09:00:00"), ["明天上午开始"], receipts).ok)
        self.assertFalse(verdict(Entry("end", "2026-11-13 09:00:00"), ["明天上午开始"], receipts).ok)

    def test_last_entry_for_a_field_wins(self):
        ledger = SourceLedger()
        ledger.add(Entry("name", "编的名字"))
        ledger.add(Entry("name", "王小明"))
        self.assertTrue(all(v.ok for v in check_entries(ledger, ["联系人王小明"])))

    def test_chinese_numbers_and_clock(self):
        self.assertEqual([cn_number(t) for t in ("十二", "两百", "二千四百", "三万五")],
                         [12, 200, 2400, 35000])
        self.assertIn((11, 12, 14, 0), moments_in("11月12号下午两点"))
        self.assertIn((None, None, 9, 30), moments_in("上午九点半"))
        self.assertIn(20000, {int(v) for v in amounts_in("两万")})


class IntervalSourceTests(unittest.TestCase):
    def test_a_time_interval_inherits_its_preceding_period(self):
        from web_operation_agent.execution.value_source import Entry, user_supplied
        words = ["11月12号下午两点到三点"]
        self.assertTrue(user_supplied(Entry("开始", "2026-11-12 14:00:00"), words))
        self.assertTrue(user_supplied(Entry("结束", "2026-11-12 15:00:00"), words))
        self.assertFalse(user_supplied(Entry("结束", "2026-11-12 03:00:00"), words))
        self.assertFalse(user_supplied(Entry("开始", "2026-11-12 14:00:00"), ["11月12号下午"]))


if __name__ == "__main__":
    unittest.main()
