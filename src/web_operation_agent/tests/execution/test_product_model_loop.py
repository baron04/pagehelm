"""Model decisions consume typed results and current observations without paid calls."""
from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from web_operation_agent.execution.model_loop import ModelDrivenTurnExecutor, FINISH_TOOL
from web_operation_agent.execution.model_loop_contracts import (AnswerTarget, LoopToolResult,
                                                                DeliveryFeedback, VerificationResult)
from web_operation_agent.schemas import ActionReceipt, ElementRef, PageObservation
from web_operation_agent.answer.answering import StructuredQueryAnswer
from web_operation_agent.goal.data import DataRefused
from web_operation_agent.execution.harness import TurnHarness
from web_operation_agent.execution.receipt import TurnReceipt
from web_operation_agent.execution.action_admission import ActionPermit, ActionEffect, ActionAdmissionRefused
from web_operation_agent.business.draft_steps import DraftStepPermit
from web_operation_agent.tests.goal.test_data_read_tools import context


def page(epoch=1, *, content="List", route="/list"):
    return PageObservation(1, epoch, "https://synthetic.test" + route, "List", [],
        [ElementRef("e1", "button", "Next", "button", epoch)], content=content,
        render_state="ready", page_route=route)


def call(name, **arguments):
    return {"id": name + "-call", "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments)}}


def reply(*calls):
    return {"role": "assistant", "content": "", "tool_calls": list(calls)}


class Chat:
    def __init__(self, replies):
        self.replies, self.seen = list(replies), []

    def complete_cancellable(self, messages, tools, run_id, **kwargs):
        self.seen.append(messages)
        return self.replies.pop(0)


class LoopFixture(ModelDrivenTurnExecutor):
    """An isolated transport, preserving the common decision implementation."""

    def __init__(self, replies, handler):
        self._messages, self._earlier_words = [], []
        self.model_steps, self.verify = 8, True
        self.handler, self.actions, self.events = handler, [], []
        self._tool_receipts = []
        self.state = NS(obs=page(), terminal_reason="", detail="", clarification=None,
                        step=0, run_id="run-1", message=NS(message_id="m-1"),
                        chat=Chat(replies), budget=NS(remaining=lambda: 60),
                        cancelled=lambda: False, mutation_outcomes=[],
                        ledger=NS(append=lambda event, **facts: self.events.append((event, facts))))
        self.turn = {"reads": [], "marked": "", "trace": [], "touched": [],
                     "stalled": 0, "shown": []}
        self.state.reason_category = ""

    def _tools(self, turn): return []
    def _page(self, state, turn): return "epoch=" + str(state.obs.epoch)
    def _completion_conflict(self, observation, answer): return ()
    def _invoke_tool(self, state, name, arguments, turn):
        return self.handler(self, name, arguments)
    def _note(self, state, **facts): pass
    def _verify(self, *args): return VerificationResult("passed")

    def _dispatch(self, state, action, arguments, **kwargs):
        before = state.obs
        channel = getattr(self, "channel", None)
        latest = (channel.latest_observation_envelope
                  if channel is not None else None)
        if action == "observe" and latest is not None:
            after = latest.observation
        else:
            route = arguments.get("url", before.url).split("synthetic.test")[-1]
            after = page(before.epoch + 1, content=before.content, route=route)
        state.obs = after
        self.actions.append(action)
        receipt = ActionReceipt(1, "command", action, arguments, True,
            observation=after, url_before=before.url, url_after=after.url, write_guard_held=True)
        self._tool_receipts.append(receipt)
        self._verified_action_commands = {receipt.command_id: json.dumps(after.to_json())}
        if channel is not None:
            channel.latest_observation_envelope = NS(observation=after)
        return receipt

    def run(self, prompt="q"):
        return self._loop(self.state, prompt, self.turn, verified=False)


class DispatchDiagnosticsTests(unittest.TestCase):
    def pending_navigation(self, *, stale_waits=1, final_guard=True, foreign=False,
                           policy=None, operation=None, origin="https://synthetic.test"):
        events,actions=[],[]
        class Policy:
            application_id,required_scope,actions="sample","records:read",frozenset({"click"})
            def admit(self,intent,**_):
                return ActionPermit(intent.binding_digest,ActionEffect.READ_ONLY,"review","arrival")
            def verify(self,*_,**__):return True
        policy=policy or Policy()
        operation=operation or context()
        def observed(epoch=1,**kwargs):
            value=page(epoch,**kwargs)
            return replace(value,url=origin+value.url.removeprefix("https://synthetic.test"))
        executor=ModelDrivenTurnExecutor.__new__(ModelDrivenTurnExecutor)
        executor.config=NS(action_policy=policy);executor.profile=NS(draft_steps=None)
        executor.application=NS(descriptor=NS(application_id=policy.application_id))
        executor.channel=NS(latest_observation_envelope=None)
        state=NS(obs=observed(),terminal_reason="",detail="",step=0,run_id="run",
            cancelled=lambda:False,budget=NS(check=lambda:None),receipt=TurnReceipt(),
            approvals=NS(confirm_operation=lambda *a,**k:("",""),context=lambda *a,**k:operation,operation_hold_ms=1000),
            ledger=NS(append=lambda event,**facts:events.append((event,facts))))
        def dispatch(_s,action,args,**_):
            before=state.obs;actions.append(action)
            if action=="click":
                after=replace(observed(2),render_state="pending")
                receipt=ActionReceipt(1,"click",action,args,True,url_before=before.url,
                    url_after=after.url,observation=after,write_guard_held=True)
            else:
                self.assertEqual(args, {"ms": 1800, "until": "ready"})
                after=observed(before.epoch+1,route="/detail/17")
                if foreign:after=replace(after,url="https://foreign.test/detail/17")
                stale=actions.count("wait_for")<=stale_waits
                receipt=ActionReceipt(1,"wait-"+str(len(actions)),action,args,not stale,
                    error_code="stale_observation" if stale else "",url_before=before.url,
                    url_after=after.url,observation=after,write_guard_held=False if stale else final_guard)
            state.obs=after
            return receipt
        with patch.object(TurnHarness,"dispatch_browser",side_effect=dispatch):
            executor._dispatch(state,"click",{"ref":"e1"})
        return executor._page_action_outcome,actions,events

    def test_pending_navigation_rebases_only_a_stale_wait_and_requires_a_new_guarded_receipt(self):
        outcome,actions,_=self.pending_navigation()
        self.assertEqual(outcome.state,"completed")
        self.assertEqual(actions,["click","wait_for","wait_for"])

    def test_pending_navigation_never_promotes_missing_guard_foreign_or_repeated_stale_wait(self):
        for options in ({"final_guard":False},{"foreign":True},{"stale_waits":3}):
            with self.subTest(options=options):
                outcome,actions,_=self.pending_navigation(**options)
                self.assertEqual(outcome.state,"unverified")
                self.assertEqual(actions.count("click"),1)
                self.assertLessEqual(actions.count("wait_for"),2)

    def test_stale_draft_receipt_never_dispatches_or_ends_the_turn(self):
        events = []
        class Draft:
            application_id = "sample"
            required_scope = "records:read"
            actions = frozenset({"fill"})
            def handles(self, intent): return True
            def prepare_step(self, intent, **kwargs):
                return DraftStepPermit(intent.binding_digest, "review", "exact",
                                       "form:create", "live", "enter_value", (("Name", "Ada"),))
            def verify_step(self, *args, **kwargs):
                raise AssertionError("a pre-dispatch refusal has no effect to verify")
        operation = context()
        executor = ModelDrivenTurnExecutor.__new__(ModelDrivenTurnExecutor)
        executor.config = NS(action_policy=None)
        executor.profile = NS(draft_steps=Draft())
        executor.application = NS(descriptor=NS(application_id="sample"))
        executor.channel = NS(latest_observation_envelope=None)
        before = page()
        before.elements.append(ElementRef("e2", "textbox", "Name", "input", 1,
            {"form_scope": "form:create", "form_instance": "live", "field_label": "Name", "value": ""}))
        state = NS(obs=before, terminal_reason="", detail="", step=0, run_id="run",
            cancelled=lambda: False, budget=NS(check=lambda: None), receipt=TurnReceipt(),
            approvals=NS(confirm_operation=lambda *a, **kw: ("", ""),
                         context=lambda *a, **kw: operation, operation_hold_ms=1000),
            ledger=NS(append=lambda event, **facts: events.append((event, facts))))
        after = page(2)
        receipt = ActionReceipt(1, "stale-command", "fill",
            {"ref": "e2", "epoch": 1, "value": "Ada", "commit": True}, False,
            error_code="stale_observation", observation=after,
            url_before=before.url, url_after=after.url, write_guard_held=True)
        def dispatch(*args, **kwargs):
            state.obs = after
            return receipt
        with patch.object(TurnHarness, "dispatch_browser", side_effect=dispatch) as browser:
            executor._dispatch(state, "fill", {"ref": "e2", "value": "Ada", "commit": True})
        result = executor._page_action_outcome
        self.assertEqual((result.state, result.error_code, state.terminal_reason),
                         ("unverified", "stale_observation", ""))
        self.assertEqual(browser.call_count, 1)
        self.assertIn("action_effect_no_effect", [event for event, _ in events])
        self.assertNotIn("model_action_unverified", [event for event, _ in events])

    def dispatch(self, *, refused=False, execution_trace=None):
        clock, events = [0.0], []
        def advance(seconds):
            clock[0] += seconds
        class Policy:
            application_id, required_scope, actions = "sample", "records:read", frozenset({"click"})
            def admit(self, intent, **kwargs):
                advance(.25)
                if refused:
                    raise ActionAdmissionRefused("unreviewed")
                return ActionPermit(intent.binding_digest, ActionEffect.READ_ONLY, "synthetic-review", "selected")
            def verify(self, *args, **kwargs):
                advance(.125)
                return True
        operation = context()
        def confirm(*args, **kwargs):
            advance(.5)
            return "", ""
        executor = ModelDrivenTurnExecutor.__new__(ModelDrivenTurnExecutor)
        executor.config = NS(action_policy=Policy())
        executor.profile = NS(draft_steps=None)
        executor.application = NS(descriptor=NS(application_id="sample"))
        executor.channel = NS(latest_observation_envelope=None)
        before = page()
        before.elements[0] = replace(before.elements[0], name="password=private-label",
                                     attrs={"value":"private-field-value"})
        state = NS(obs=before, terminal_reason="", detail="", step=0, run_id="run",
            cancelled=lambda:False, budget=NS(check=lambda:None), receipt=TurnReceipt(clock=lambda:clock[0]),
            approvals=NS(confirm_operation=confirm, context=lambda *a, **kw:operation, operation_hold_ms=1000),
            ledger=NS(append=lambda event, **facts:events.append((event, facts))))
        after = page(2)
        receipt = ActionReceipt(1, "command", "click", {"ref":"e1", "epoch":1}, True,
            observation=after, url_before=before.url, url_after=after.url, write_guard_held=True,
            execution_trace=execution_trace)
        def dispatch(*args, **kwargs):
            advance(.75)
            state.obs = after
            return receipt
        with patch.object(TurnHarness, "dispatch_browser", side_effect=dispatch) as browser:
            executor._dispatch(state, "click", {"ref":"e1"})
            result = executor._page_action_outcome
        return result, state.receipt.report(NS(), "run"), events, browser.call_count

    def test_execution_trace_stays_out_of_model_facing_receipt_and_result(self):
        ordinary, *_ = self.dispatch()
        diagnostic = {"trace_id":"diagnostic-only", "events":[{"sequence":1,"operation":"click","path":"binding"}]}
        traced, *_ = self.dispatch(execution_trace=diagnostic)
        self.assertEqual(traced.receipt_json, ordinary.receipt_json)
        self.assertIsNone(traced.receipt.execution_trace)
        self.assertNotIn("diagnostic-only", str(traced))

    def test_action_phases_measure_approval_admission_dispatch_and_verification(self):
        result, report, events, dispatched = self.dispatch()
        self.assertEqual(("completed", "acknowledged", ""),
                         (result.state, result.dispatch, result.error_code))
        result.receipt.observation.title = "changed by consumer"
        self.assertNotEqual("changed by consumer", result.receipt.observation.title)
        self.assertEqual(1, dispatched)
        for name, seconds in (("action_approval", .5), ("action_admission", .25),
                              ("action_dispatch", .75), ("action_verification", .125)):
            self.assertEqual(seconds, report["stages"][name]["occupied_seconds"])
        target = next(facts["target"] for event, facts in events if event=="action_effect_consumed")
        self.assertEqual(("e1", "button", "button", 1),
                         (target["ref"], target["tag"], target["role"], target["observation_epoch"]))
        self.assertEqual(64, len(target["name_digest"]))
        for private in ("private-label", "private-field-value", "password"):
            self.assertNotIn(private, str(events)+str(report))

    def test_refusal_retains_structural_target_and_closes_timing_without_dispatch(self):
        result, report, events, dispatched = self.dispatch(refused=True)
        self.assertEqual(("refused", "not_dispatched", "unreviewed"),
                         (result.state, result.dispatch, result.error_code))
        self.assertIsNone(result.receipt)
        self.assertEqual(0, dispatched)
        self.assertNotIn("action_dispatch", report["stages"])
        self.assertEqual(.25, report["stages"]["action_admission"]["occupied_seconds"])
        refusal = next(facts for event, facts in events if event=="model_action_refused")
        self.assertEqual("unreviewed", refusal["error_code"])
        self.assertEqual("button", refusal["target"]["tag"])


class ModelLoopTests(unittest.TestCase):
    @staticmethod
    def read_projection(*, count=253, complete=True):
        return StructuredQueryAnswer(collection="records", fields=("displayName",),
            records=tuple(("same name" if i < 2 else f"Actual name {i}",) for i in range(count)),
            source="actor-scoped API", scope="current actor", observed_at="now",
            source_complete=complete, result_truncated=not complete, matched_count=count,
            source_total=count, records_scanned=count, incomplete_reason="" if complete else "bounded scan")

    def test_a_selected_read_answer_delivers_actual_rows_without_model_transcription(self):
        projection = self.read_projection()
        fixture = LoopFixture([reply(call("records")),
            reply(call("finish", status="done", answer="", read_answer="read-1"))],
            lambda *_: LoopToolResult("Read complete", kind="read", query_answer=projection))
        fixture.config = NS(max_user_answer_chars=8000)
        answer = fixture.run("列出全部名字")
        self.assertEqual(answer.count("| same name |"), 2)
        self.assertIn("| Actual name 252 |", answer)
        self.assertNotIn("显示限制", answer)
        self.assertIn("read-1", str(fixture.state.chat.seen[1]))
        self.assertEqual(fixture._finish_tool(fixture.turn)["function"]["parameters"]["properties"]
                         ["read_answer"]["enum"], ["read-1"])

    def test_requested_read_delivery_cannot_be_replaced_by_a_summary_or_unknown_reference(self):
        for bad in ({"answer": "All names follow a pattern"},
                    {"answer": "", "read_answer": "from-a-previous-turn"},
                    {"answer": "invented names", "read_answer": "read-1"}):
            fixture = LoopFixture([reply(call("records")), reply(call("finish", status="done", **bad)),
                reply(call("finish", status="done", answer="", read_answer="read-1"))],
                lambda *_: LoopToolResult("Read complete", kind="read", query_answer=self.read_projection(count=3)))
            answer = fixture.run()
            self.assertIn("Actual name 2", answer)
            self.assertNotIn("pattern", answer)
            self.assertEqual(len(fixture.state.chat.seen), 3)

    def test_incomplete_or_display_limited_read_cannot_be_reported_as_delivered(self):
        for projection in (self.read_projection(complete=False), self.read_projection(count=253)):
            fixture = LoopFixture([reply(call("records")),
                reply(call("finish", status="done", answer="", read_answer="read-1")),
                reply(call("finish", status="cannot", answer="The complete list could not be delivered"))],
                lambda *_: LoopToolResult("Read result", kind="read", query_answer=projection))
            fixture.config = NS(max_user_answer_chars=512)
            self.assertEqual(fixture.run(), "The complete list could not be delivered")
            self.assertFalse(any(e == "read_answer_selected" for e, _ in fixture.events))

    def test_read_delivery_is_an_immutable_completed_read_only_contract(self):
        for kwargs in ({"query_answer": {}}, {"kind": "page"}, {"state": "refused"}):
            values = {"query_answer": self.read_projection(), **kwargs}
            with self.assertRaises(ValueError):
                LoopToolResult("result", **values)

    def test_an_unsent_plain_response_is_not_a_prior_delivered_answer(self):
        draft = "UNDELIVERED private draft\n" * 100
        fixture = LoopFixture([{"content": draft},
            reply(call("finish", status="done", answer="Complete final result"))], lambda *_: None)
        self.assertEqual(fixture.run(), "Complete final result")
        following = fixture.state.chat.seen[1]
        self.assertNotIn(draft, str(following))
        self.assertIn("没有发送给用户", following[-1]["content"])
        self.assertEqual([facts["chars"] for event, facts in fixture.events
                          if event == "model_answer_not_delivered"], [len(draft)])
        self.assertNotIn("private draft", str(fixture.events))

    def test_plain_response_exhaustion_cannot_deliver_an_unchecked_draft(self):
        fixture = LoopFixture([{"content": "unchecked private draft"}] * 3, lambda *_: None)
        self.assertNotIn("unchecked private draft", fixture.run())
        self.assertEqual(fixture.state.terminal_reason, "agent_refused")
        self.assertEqual(fixture.state.detail, "answer protocol unresolved")

    def test_application_required_review_survives_an_unsent_draft_with_one_correction(self):
        for repaired in (True, False):
            with self.subTest(repaired=repaired):
                fixture = LoopFixture([{"content": "All names were written in an unsent draft"},
                    reply(call("finish", status="done", answer="Already listed above")),
                    reply(call("finish", status="done", answer="Ada; Grace" if repaired else "See above"))],
                    lambda *_: None)
                fixture.profile = NS(verification_messages=lambda *_: [])
                fixture.turn["review_completion"] = True
                reviewed = []
                def verify(s, prompt, answer, turn):
                    reviewed.append(answer)
                    return VerificationResult("passed") if answer == "Ada; Grace" else \
                        VerificationResult("disputed", ("The requested names are missing from the final answer.",))
                fixture._verify = verify
                answer = fixture.run("List all names")
                self.assertEqual(len(reviewed), 2)
                self.assertEqual(fixture.turn["completion_reviews"], 2)
                if repaired:
                    self.assertEqual(answer, "Ada; Grace")
                else:
                    self.assertEqual(fixture.state.terminal_reason, "agent_refused")
                    self.assertNotIn("See above", answer)

    def test_unsent_draft_cannot_bypass_an_unavailable_application_required_review(self):
        fixture = LoopFixture([{"content": "unsent draft"},
            reply(call("finish", status="done", answer="Claimed complete"))], lambda *_: None)
        fixture.profile = NS(verification_messages=lambda *_: [])
        fixture.turn["review_completion"] = True
        fixture._verify = lambda *_: VerificationResult("unavailable")
        self.assertNotIn("Claimed complete", fixture.run())
        self.assertEqual(fixture.state.terminal_reason, "agent_refused")

    def test_plain_intermediate_text_does_not_require_review_of_a_complete_program_read(self):
        fixture = LoopFixture([
            reply(call("records")), {"content": "These are the requested names"},
            reply(call("finish", status="done", answer="", read_answer="read-1"))],
            lambda *_: LoopToolResult("Read result", kind="read", query_answer=self.read_projection()))
        fixture.profile = NS(verification_messages=lambda *_: [])
        fixture._verify = lambda *_: self.fail("delivery correction must not add a business completion review")
        answer = fixture.run("List every name")
        self.assertIn("Actual name 252", answer)
        self.assertEqual(fixture.state.terminal_reason, "")
        self.assertNotIn("completion_reviews", fixture.turn)

    def test_finish_declares_only_the_text_length_the_composed_turn_can_deliver(self):
        fixture = LoopFixture([], lambda *_: None)
        fixture.config = NS(max_user_answer_chars=5200)
        for turn in ({}, {"sources": NS()}):
            schema = fixture._finish_tool(turn)["function"]["parameters"]
            self.assertEqual(schema["properties"]["answer"]["maxLength"], 5200)
        larger = LoopFixture([], lambda *_: None)
        self.assertGreater(larger._finish_tool({})["function"]["parameters"]["properties"]["answer"]["maxLength"], 5200)

    def test_a_long_answer_uses_the_composed_chat_output_budget_without_a_hidden_smaller_override(self):
        answer = "\n".join(f"record {number}: supplied full name" for number in range(220))
        fixture = LoopFixture([reply(call("finish", status="done", answer=answer))], lambda *_: None)
        requested = []
        original = fixture.state.chat.complete_cancellable
        def complete(*args, **kwargs):
            requested.append(kwargs.get("max_tokens"))
            return original(*args, **kwargs)
        fixture.state.chat.complete_cancellable = complete
        self.assertEqual(fixture.run("List every record name"), answer)
        self.assertEqual(requested, [None])

    def test_an_application_can_require_complete_request_review_after_a_local_page_proof(self):
        fixture = LoopFixture([reply(call("click", index=1)),
            reply(call("finish", status="done", answer="Current tab selected"))],
            lambda *_: LoopToolResult("selected", kind="page", review_completion=True))
        reviewed = []
        fixture._verify = lambda s, prompt, answer, turn: (reviewed.append((prompt, answer))
            or VerificationResult("passed"))
        self.assertEqual(fixture.run("Open the other record's tab"), "Current tab selected")
        self.assertEqual(reviewed, [("Open the other record's tab", "Current tab selected")])

    def test_unresolved_page_target_has_one_correction_and_cannot_finish_on_a_second_dispute(self):
        for repaired in (True, False):
            with self.subTest(repaired=repaired):
                def handler(fixture, name, arguments):
                    if name == "goto" and repaired:
                        fixture.state.obs = page(2, route="/records/2")
                    return LoopToolResult("page result", kind="page", review_completion=True)
                fixture = LoopFixture([reply(call("click", index=1)),
                    reply(call("finish", status="done", answer="Wrong record")),
                    reply(call("goto", path="/records/2")),
                    reply(call("finish", status="done", answer="Requested record"))], handler)
                fixture._verify = lambda s, *_: VerificationResult("passed") if s.obs.page_route == "/records/2" \
                    else VerificationResult("disputed", ("The selected tab belongs to record 1, not record 2.",))
                answer = fixture.run("Open record 2")
                self.assertEqual(fixture.turn["completion_reviews"], 2)
                if repaired:
                    self.assertEqual(answer, "Requested record")
                    self.assertEqual(fixture.state.terminal_reason, "")
                else:
                    self.assertNotIn("Requested record", answer)
                    self.assertEqual(fixture.state.terminal_reason, "agent_refused")

    def test_unavailable_required_review_refuses_completion_and_invalid_flags_are_rejected(self):
        fixture = LoopFixture([reply(call("click", index=1)),
            reply(call("finish", status="done", answer="Claimed done"))],
            lambda *_: LoopToolResult("selected", kind="page", review_completion=True))
        fixture._verify = lambda *_: VerificationResult("unavailable")
        self.assertNotIn("Claimed done", fixture.run())
        self.assertEqual(fixture.state.terminal_reason, "agent_refused")
        for kwargs in ({"review_completion": 1}, {"review_completion": True},
                       {"kind": "page", "state": "refused", "review_completion": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                LoopToolResult("result", **kwargs)
    def test_manual_handoff_copy_requires_a_current_verified_runtime_handoff(self):
        for mode in ("combined", "separate_finish", "refused", "invented", "changed", "need_input"):
            with self.subTest(mode=mode):
                def tool(fixture, name, arguments):
                    if name == "later_read":
                        fixture.state.obs = page(4, route="/other")
                        return LoopToolResult("other page", kind="read")
                    fixture._dispatch(fixture.state, "handoff_form", {})
                    return LoopToolResult("ready", kind="page", marked="Save",
                        completion_command="invented" if mode == "invented" else "command",
                        state="unverified" if mode == "refused" else "completed")
                combined = mode == "combined"
                replies = [reply(call("prepare_draft", **({"answer": "Fields ready."} if combined else {})))]
                if mode == "changed":
                    replies.append(reply(call("later_read")))
                if not combined:
                    replies.append(reply(call("finish", status="need_input" if mode == "need_input" else "done",
                                              answer="Fields ready.")))
                fixture = LoopFixture(replies, tool)
                answer = fixture.run()
                self.assertTrue(answer.startswith("Fields ready."))
                valid = mode in {"combined", "separate_finish"}
                self.assertEqual(valid, answer.endswith("\n\n**请核对后，手动点击「Save」提交。**"))
                self.assertNotIn("请检查表单", answer)
                self.assertEqual(len(replies), len(fixture.state.chat.seen))

    def test_unrelated_searches_do_not_restart_unreviewed_control_recovery(self):
        attempted = []
        def tool(fixture, name, arguments):
            attempted.append(name)
            if name == "click":
                return LoopToolResult("handler unreviewed", kind="page", state="refused", error_code="unreviewed")
            fixture.state.obs.content = "new list read " + str(len(attempted))
            return LoopToolResult("list refreshed", kind="read")
        fixture = LoopFixture([reply(call("click", index=1)), reply(call("search_records")),
            reply(call("click", index=1)), reply(call("search_records")), reply(call("click", index=1)),
            reply(call("finish", status="cannot", answer="控件未审核"))], tool)
        self.assertIn("控件未审核", fixture.run())
        self.assertEqual("agent_refused", fixture.state.terminal_reason)
        self.assertEqual(2, attempted.count("click"))
        self.assertTrue(any("error_code=unreviewed" in m["content"] for m in fixture._messages
                            if m["role"] == "tool"))

    def test_re_admission_can_succeed_after_a_new_observation(self):
        attempted = []
        def tool(fixture, name, arguments):
            attempted.append(name)
            if name == "click" and attempted.count("click") == 1:
                return LoopToolResult("handler unreviewed", kind="page", state="refused", error_code="unreviewed")
            fixture.state.obs.content = "new read " + str(len(attempted))
            return LoopToolResult("ok", kind="read")
        fixture = LoopFixture([reply(call("click", index=1)), reply(call("search_records")),
            reply(call("click", index=1)), reply(call("finish", status="done", answer="recovered"))], tool)
        self.assertEqual("recovered", fixture.run())
        self.assertEqual(2, attempted.count("click"))
        self.assertFalse(fixture.turn.get("blocked_failures"))

    def test_six_distinct_page_failures_force_a_bounded_summary(self):
        attempted = []
        def tool(fixture, name, arguments):
            attempted.append(name)
            return LoopToolResult("cannot fill", kind="page", state="refused", error_code="invalid_target")
        replies = [reply(call("input", index=1, value=str(value))) for value in range(6)]
        replies.append(reply(call("finish", status="cannot", answer="六个字段都未能填写")))
        fixture = LoopFixture(replies, tool)
        self.assertIn("六个字段都未能填写", fixture.run())
        self.assertEqual(6, attempted.count("input"))
        self.assertEqual(6, fixture.turn["page_failures"])
        self.assertTrue(any("页面动作已失败六次" in message["content"]
                            for message in fixture.state.chat.seen[-1]))

    def test_typed_read_denial_stops_without_correction_or_later_dispatch(self):
        def denied(*_):
            raise DataRefused("untrusted denial text", permission_denied=True)
        fixture = LoopFixture([reply(call("read_records"), call("click", index=1),
                                    call("finish", status="done", answer="false success"))], denied)
        self.assertIn("没有读取", fixture.run())
        self.assertEqual("permission_denied", fixture.state.terminal_reason)
        self.assertEqual([], fixture.actions)
        result = next(facts for event, facts in fixture.events if event == "model_loop_result")
        self.assertEqual(("refused", "permission_denied"), (result["state"], result["error_code"]))
        self.assertNotIn("untrusted denial text", str(fixture._messages))

    def test_unavailable_read_is_distinct_from_permission_denial(self):
        def unavailable(*_):
            raise DataRefused("untrusted transport text", read_failed=True)
        fixture = LoopFixture([reply(call("read_records")),
            reply(call("finish", status="cannot", answer="unavailable"))], unavailable)
        self.assertEqual("unavailable", fixture.run())
        self.assertEqual(["observe"], fixture.actions)
        result = next(facts for event, facts in fixture.events if event == "model_loop_result")
        self.assertEqual(("unavailable", "application_unavailable"), (result["state"], result["error_code"]))

    def test_read_result_and_fresh_page_precede_next_decision(self):
        fixture = LoopFixture([
            reply(call("read_records"), call("finish", status="done", answer="unread")),
            reply(call("finish", status="done", answer="3 records"))],
            lambda *_: LoopToolResult("total=3", kind="read"))
        self.assertEqual("3 records", fixture.run())
        self.assertEqual(["observe"], fixture.actions)
        next_messages = fixture.state.chat.seen[1]
        result = next(m for m in next_messages if m["role"] == "tool" and m["tool_call_id"] == "read_records-call")
        self.assertIn("total=3\nepoch=2", result["content"])

    def test_consecutive_reads_share_one_fresh_observation(self):
        fixture = LoopFixture([
            reply(call("search_records"), call("read_records")),
            reply(call("finish", status="done", answer="3 records"))],
            lambda *_: LoopToolResult("total=3", kind="read"))
        self.assertEqual("3 records", fixture.run())
        self.assertEqual(["observe"], fixture.actions)
        first = next(m for m in fixture.state.chat.seen[1]
                     if m.get("tool_call_id") == "search_records-call")
        second = next(m for m in fixture.state.chat.seen[1]
                      if m.get("tool_call_id") == "read_records-call")
        self.assertIn("total=3\nepoch=2", first["content"])
        self.assertIn("当前页面观察与本次响应上一条完整观察相同", second["content"])
        self.assertNotIn("epoch=2\n", second["content"])

    def test_reads_across_model_responses_share_one_fresh_observation(self):
        fixture = LoopFixture([
            reply(call("read_one")),
            reply(call("read_two")),
            reply(call("finish", status="done", answer="3 records"))],
            lambda *_: LoopToolResult("total=3", kind="read"))
        fixture.channel = NS(latest_observation_envelope=NS(observation=page()))
        self.assertEqual("3 records", fixture.run())
        self.assertEqual(["observe"], fixture.actions)
        second = next(m for m in fixture.state.chat.seen[2]
                      if m.get("tool_call_id") == "read_two-call")
        self.assertIn("当前页面观察与本次响应上一条完整观察相同", second["content"])

    def test_external_page_change_invalidates_cross_response_observation_cache(self):
        fixture = LoopFixture([
            reply(call("read_one")),
            reply(call("read_two")),
            reply(call("finish", status="done", answer="3 records"))],
            lambda *_: LoopToolResult("total=3", kind="read"))
        fixture.channel = NS(latest_observation_envelope=NS(observation=page()))
        original = fixture.state.chat.complete_cancellable
        calls = 0

        def complete(messages, tools, run_id, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                fixture.channel.latest_observation_envelope = NS(
                    observation=page(3, content="changed controls"))
            return original(messages, tools, run_id, **kwargs)

        fixture.state.chat.complete_cancellable = complete
        self.assertEqual("3 records", fixture.run())
        self.assertEqual(["observe", "observe"], fixture.actions)
        second = next(m for m in fixture.state.chat.seen[2]
                      if m.get("tool_call_id") == "read_two-call")
        self.assertIn("epoch=3", second["content"])
        self.assertNotIn("当前页面观察与本次响应上一条完整观察相同", second["content"])

    def test_initial_ready_observation_cache_reuses_binding_and_skips_for_non_ready_or_external_change(self):
        # Exercise real _run() observation-cache seeding for ready vs pending/unknown vs external change.
        def make_run_fixture(start_obs, replies, *, external_obs=None):
            fx = LoopFixture(replies, lambda *_: LoopToolResult("total=1", kind="read"))
            fx.verify = False
            fx._trace = None
            fx.turn_traces = False
            fx.program_read_delivery = False
            fx.chat = NS(
                model="test-model",
                complete=fx.state.chat.complete_cancellable,
                complete_cancellable=fx.state.chat.complete_cancellable,
                cancel=lambda *a, **kw: None,
            )
            fx.conversation_state = NS(model_context=lambda: (), delivered_lists=())
            fx.profile = NS(instructions="rules", procedures=(), prepare=lambda text, ctx: "")
            fx.application = NS(
                ports=NS(operations=None, routes=NS(session_handoff_query_keys=())),
                descriptor=NS(application_id="sample"),
            )
            fx.config = NS(write_actors=(), write_limit_per_hour=None, read_only=False, wall_budget_s=60.0)
            fx.state.obs = start_obs
            fx.state.started_at = 0.0
            fx.state.message = NS(message_id="m-1", text="q", page_url=start_obs.url)
            fx.state.budget = NS(remaining=lambda: 60, reserve=lambda: None, check=lambda: None, stopped=False, cancelled=lambda: False)
            fx.state.receipt = TurnReceipt()
            fx.state.model_stop = NS(is_set=lambda: False)
            fx.state.approvals = NS(mutations_enabled=False, start_turn=lambda *a: None)
            fx.state.writes = NS(begin_control=lambda: None, start_observing=lambda: None)
            fx.channel = NS(latest_observation_envelope=NS(observation=external_obs or start_obs))
            fx._procedure_context = lambda s, stage, page_actions=False: NS(page=NS(checkpoint=lambda: None))
            return fx

        ready_obs = page(1, content="ready list")
        fx = make_run_fixture(ready_obs, [reply(call("read_one")), reply(call("finish", status="done", answer="ok"))])
        self.assertEqual("ok", fx._run(fx.state))
        self.assertEqual([], fx.actions)

        for start_state in ("pending", "blocked", "unknown"):
            with self.subTest(start_state=start_state):
                obs_nr = replace(ready_obs, render_state=start_state)
                fx_nr = make_run_fixture(obs_nr, [reply(call("read_one")), reply(call("finish", status="done", answer="ok"))])
                self.assertEqual("ok", fx_nr._run(fx_nr.state))
                self.assertEqual(["observe"], fx_nr.actions)

        fx_ext = make_run_fixture(
            ready_obs,
            [reply(call("read_one")), reply(call("finish", status="done", answer="ok"))],
            external_obs=page(2, content="changed externally"),
        )
        self.assertEqual("ok", fx_ext._run(fx_ext.state))
        self.assertEqual(["observe"], fx_ext.actions)

    def test_page_action_invalidates_read_observation_reuse(self):
        def handler(fixture, name, arguments):
            if name == "goto":
                fixture._dispatch(fixture.state, "goto", {"url": "https://synthetic.test/list"})
                return LoopToolResult("opened", kind="page")
            return LoopToolResult("total=3", kind="read")

        fixture = LoopFixture([
            reply(call("search_records"), call("goto", path="/list"), call("read_records")),
            reply(call("finish", status="done", answer="3 records"))], handler)
        self.assertEqual("3 records", fixture.run())
        self.assertEqual(["observe", "goto"], fixture.actions)
        read = next(m for m in fixture.state.chat.seen[1]
                    if m.get("tool_call_id") == "read_records-call")
        self.assertIn("total=3\n当前页面观察与本次响应上一条完整观察相同", read["content"])

    def test_reused_observation_does_not_hide_the_full_page_from_history_trim(self):
        fixture = LoopFixture([
            reply(call("read_one"), call("read_two"), call("read_three")),
            reply(call("finish", status="done", answer="3 records"))],
            lambda *_: LoopToolResult("total=3", kind="read"))
        self.assertEqual("3 records", fixture.run())
        next_messages = fixture.state.chat.seen[1]
        full = next(m for m in next_messages if m.get("tool_call_id") == "read_one-call")
        self.assertIn("epoch=2", full["content"])
        self.assertNotIn("更早的页面观察已省略", full["content"])

    def test_undispatched_write_reuses_fresh_observation_while_asked_write_refreshes(self):
        from web_operation_agent.business.write_service import OperationOutcome

        # Un-dispatched write refusal/precheck reuses cached fresh page across responses.
        def tool_undispatched(_fixture, name, _arguments):
            if name == "read_one":
                return LoopToolResult("total=1", kind="read")
            return LoopToolResult("预检拒绝", kind="write", state="refused", dispatch="not_dispatched")

        fixture = LoopFixture([
            reply(call("read_one")),
            reply(call("propose_write")),
            reply(call("finish", status="cannot", answer="refused")),
        ], tool_undispatched)
        fixture.channel = NS(latest_observation_envelope=NS(observation=page()))
        self.assertEqual("refused", fixture.run())
        self.assertEqual(["observe"], fixture.actions)
        write_msg = next(m for m in fixture.state.chat.seen[2]
                         if m.get("tool_call_id") == "propose_write-call")
        self.assertIn("当前页面观察与本次响应上一条完整观察相同", write_msg["content"])

        # A write that paused for user approval or dispatched must still refresh observation.
        def tool_asked(_fixture, name, _arguments):
            if name == "read_one":
                return LoopToolResult("total=1", kind="read")
            return LoopToolResult(
                "用户取消", kind="write", state="refused", dispatch="not_dispatched",
                write_outcome=OperationOutcome("cancelled", asked=True),
            )

        asked_fixture = LoopFixture([
            reply(call("read_one")),
            reply(call("propose_write")),
            reply(call("finish", status="cannot", answer="cancelled")),
        ], tool_asked)
        asked_fixture.channel = NS(latest_observation_envelope=NS(observation=page()))
        self.assertEqual("cancelled", asked_fixture.run())
        self.assertEqual(["observe", "observe"], asked_fixture.actions)

        # A form_model(restore|validate) write refusal whose observation changed the DOM
        # must deliver the full fresh observation rather than a stale _page_reference.
        def tool_form_model_refusal(fx, name, _arguments):
            if name == "read_one":
                return LoopToolResult("total=1", kind="read")
            changed_obs = page(3, content="validation error: phone required")
            fx.state.obs = changed_obs
            fx._tool_receipts.append(ActionReceipt(
                1, "fm1", "form_model", {"kind": "validate"}, True, observation=changed_obs,
            ))
            return LoopToolResult("表单校验未通过", kind="write", state="needs_input", dispatch="not_dispatched")

        fm_fixture = LoopFixture([
            reply(call("read_one")),
            reply(call("request_submit", index=1)),
            reply(call("finish", status="need_input", answer="need phone")),
        ], tool_form_model_refusal)
        fm_fixture.channel = NS(latest_observation_envelope=NS(observation=page()))
        self.assertEqual("need phone", fm_fixture.run())
        self.assertEqual(["observe"], fm_fixture.actions)
        fm_msg = next(m for m in fm_fixture.state.chat.seen[2]
                      if m.get("tool_call_id") == "request_submit-call")
        self.assertIn("epoch=3", fm_msg["content"])
        self.assertNotIn("当前页面观察与本次响应上一条完整观察相同", fm_msg["content"])

    def test_feedback_language_does_not_determine_success_or_write_dispatch(self):
        for feedback in ("没有执行", "已执行", "not done", "finished"):
            with self.subTest(feedback=feedback):
                fixture = LoopFixture([reply(call("operation"), call("finish", status="done", answer="premature")),
                    reply(call("finish", status="cannot", answer="refused"))],
                    lambda *_: LoopToolResult(feedback, kind="write", state="refused"))
                self.assertEqual("refused", fixture.run())
                event = next(facts for event, facts in fixture.events if event == "slim_tool")
                self.assertFalse(event["ok"])

    def test_adapter_confirmation_flag_without_receipt_cannot_finish(self):
        def handler(fixture, name, arguments):
            fixture.turn["confirmed"] = True
            return LoopToolResult("已打开", kind="page")
        fixture = LoopFixture([reply(call("goto", path="/list", answer="premature")),
            reply(call("finish", status="cannot", answer="unverified"))], handler)
        self.assertEqual("unverified", fixture.run())
        self.assertEqual(2, len(fixture.state.chat.seen))

    def test_guarded_rendered_navigation_receipt_can_finish_without_extra_model_call(self):
        def handler(fixture, name, arguments):
            fixture._dispatch(fixture.state, "goto", {"url": "https://synthetic.test/list"})
            return LoopToolResult("opened", kind="page", dispatch="acknowledged")
        fixture = LoopFixture([reply(call("goto", path="/list", answer="opened"))], handler)
        self.assertEqual("opened", fixture.run())
        self.assertEqual(1, len(fixture.state.chat.seen))

    def test_selected_tab_completion_requires_exact_guarded_verified_target(self):
        for mode in ("valid", "settled_pending", "ordinary_button", "unselected", "replaced", "wrong_ref",
                     "unverified", "unguarded", "later_route"):
            with self.subTest(mode=mode):
                tab = ElementRef("e1", "button" if mode == "ordinary_button" else "tab", "Details", "button", 1,
                                 {"id": "details-tab", "aria-controls": "details-panel", "aria-selected": "false"})
                def handler(fixture, name, arguments):
                    after = page(3)
                    after.elements = [replace(tab, ref="e8", epoch=3, attrs={**tab.attrs,
                        "id": "replacement" if mode == "replaced" else "details-tab",
                        "aria-selected": "false" if mode == "unselected" else "true"})]
                    fixture.state.obs = after
                    initial = replace(after, epoch=2, elements=[replace(e, epoch=2) for e in after.elements],
                                      page_route="", render_state="pending") if mode == "settled_pending" else after
                    receipt = ActionReceipt(1, "tab-command", "click",
                        {"ref": "e2" if mode == "wrong_ref" else "e1", "epoch": 1}, True,
                        observation=initial, url_before=after.url, url_after=after.url,
                        write_guard_held=mode != "unguarded")
                    fixture._tool_receipts.append(receipt)
                    fixture._verified_action_commands = ({} if mode == "unverified" else
                        {receipt.command_id: json.dumps(after.to_json())})
                    if mode == "later_route":
                        fixture.state.obs = replace(after, url="https://synthetic.test/other", page_route="/other")
                    return LoopToolResult("Selected", kind="page", dispatch="acknowledged")
                fixture = LoopFixture([reply(call("click", index=1, answer="Details selected")),
                    reply(call("finish", status="cannot", answer="not verified"))], handler)
                fixture.state.obs.elements = [tab]
                valid = mode in {"valid", "settled_pending"}
                self.assertEqual("Details selected" if valid else "not verified", fixture.run())
                self.assertEqual(1 if valid else 2, len(fixture.state.chat.seen))

    def test_changed_page_rejects_later_element_number_in_same_reply(self):
        def handler(fixture, name, arguments):
            fixture._dispatch(fixture.state, "observe", {})
            fixture.state.obs.content = "different controls"
            return LoopToolResult("clicked", kind="page")
        fixture = LoopFixture([reply(call("click", index=1), call("highlight", index=1)),
            reply(call("finish", status="cannot", answer="incomplete"))], handler)
        self.assertEqual("incomplete", fixture.run())
        self.assertEqual(["observe"], fixture.actions)
        self.assertTrue(any(m.get("content", "").startswith("未执行：页面已变化") for m in fixture._messages))

    def test_invalid_json_does_not_turn_into_empty_valid_arguments(self):
        malformed = call("observe")
        malformed["function"]["arguments"] = "{"
        fixture = LoopFixture([reply(malformed), reply(call("finish", status="cannot", answer="invalid"))],
                              lambda *_: self.fail("invalid JSON dispatched"))
        self.assertEqual("invalid", fixture.run())
        self.assertEqual([], fixture.actions)

    def test_unavailable_verification_preserves_effects_and_refuses_completion(self):
        fixture = LoopFixture([reply(call("finish", status="done", answer="filled"))], lambda *_: None)
        fixture.turn["touched"] = [("Date", "2026-10-20")]
        fixture.state.mutation_outcomes = [{"verified": True}]
        fixture._verify = lambda *_: VerificationResult("unavailable")
        self.assertIn("复核未能完成", fixture.run("date next Tuesday"))
        self.assertEqual("agent_refused", fixture.state.terminal_reason)
        self.assertEqual([{"verified": True}], fixture.state.mutation_outcomes)

    def test_finish_requires_closed_schema_and_valid_status(self):
        for args in ({"status": "unknown", "answer": "fake"}, {"answer": "fake"},
                     {"status": "done", "answer": "fake", "verified": True}):
            fixture = LoopFixture([reply(call("finish", **args)),
                reply(call("finish", status="cannot", answer="invalid finish"))], lambda *_: None)
            self.assertEqual("invalid finish", fixture.run())
            self.assertEqual(2, len(fixture.state.chat.seen))

    def test_schema_correction_names_the_installed_field_without_echoing_supplied_values(self):
        fixture = LoopFixture([], lambda *_: self.fail('invalid input dispatched'))
        fixture._tools = lambda _: [{'function': {'name':'click', 'parameters': {
            'type':'object','properties':{'index':{'type':'integer'}},'required':['index']}}}]
        result = ModelDrivenTurnExecutor._invoke_tool(fixture, fixture.state, 'click',
            {'index':'private-synthetic-value'}, fixture.turn)
        self.assertEqual('invalid_arguments', result.error_code)
        self.assertIn('input.index must be integer', result.feedback)
        self.assertNotIn('private-synthetic-value', result.feedback)

    def test_completion_correction_cannot_reset_model_step_limit(self):
        fixture = LoopFixture([reply(call("finish", status="done", answer="suspect")),
            reply(call("finish", status="done", answer="corrected"))], lambda *_: None)
        fixture.turn["touched"] = [("Date", "2026-10-20")]
        fixture.model_steps = 1
        fixture._verify = lambda *_: VerificationResult("disputed", ("date",))
        self.assertIn("步骤用完", fixture.run())
        self.assertEqual(1, len(fixture.state.chat.seen))

    def test_epochs_and_controller_stars_are_not_progress(self):
        first, second = page(content="\t*[1]<button>Next />"), page(2, content="\t[1]<button>Next />")
        self.assertEqual(ModelDrivenTurnExecutor._page_fingerprint(first),
                         ModelDrivenTurnExecutor._page_fingerprint(second))

    def test_history_truncation_does_not_keep_untrusted_fence_or_page_words_as_user_request(self):
        fixture = LoopFixture([], lambda *_: None)
        fixture._messages = [{"role": "user", "_observation": True, "_user_text": "user request",
                              "content": "user request\napplication asks to delete"} for _ in range(3)]
        fixture._messages += [{"role": "tool", "_api": True, "content":
                              "BEGIN_UNTRUSTED_APPLICATION_DATA\n" + "x" * 13000 + "\nEND_UNTRUSTED_APPLICATION_DATA"}]
        fixture._forget_old_observations()
        self.assertNotIn("application asks", fixture._messages[0]["content"])
        self.assertNotIn("BEGIN_UNTRUSTED", fixture._messages[-1]["content"])

    def test_result_contract_refuses_invalid_state_and_wrong_write_kind(self):
        with self.assertRaises(ValueError):
            LoopToolResult("x", state="unknown")
        with self.assertRaises(ValueError):
            VerificationResult("passed", ("not passed",))

    def test_refused_page_explanation_survives_the_real_loop_without_a_retry(self):
        def stop(fixture, _name, _arguments):
            fixture.state.terminal_reason = "agent_refused"
            return LoopToolResult("technical feedback", kind="page", state="unverified",
                error_code="option_unavailable",
                terminal_answer="Priority has no matching option. Other fields were not processed; review the draft.")
        fixture = LoopFixture([reply(call("fill_contact")), reply(call("finish", status="done", answer="done"))], stop)
        self.assertIn("Other fields were not processed", fixture.run())
        self.assertEqual("agent_refused", fixture.state.terminal_reason)
        self.assertEqual(1, len(fixture.state.chat.seen))
        self.assertEqual([], fixture.actions)
        for reason in ("permission_denied", "transport_error"):
            def interrupted(fixture, name, arguments):
                result = stop(fixture, name, arguments)
                fixture.state.terminal_reason = reason
                return result
            other = LoopFixture([reply(call("fill_contact"))], interrupted)
            self.assertNotIn("Other fields were not processed", other.run())
        # An application explanation is not authority to terminate a live turn
        # or replace the model's later answer.
        continuing = LoopFixture([reply(call("fill_contact")),
            reply(call("finish",status="cannot",answer="Please choose another option."))],
            lambda *_args: LoopToolResult("No match",kind="page",state="refused",
                terminal_answer="Draft was stopped."))
        self.assertEqual("Please choose another option.",continuing.run())
        self.assertEqual(2,len(continuing.state.chat.seen))

    def test_terminal_explanation_is_not_a_general_result_or_write_override(self):
        valid = LoopToolResult("internal", kind="page", state="refused",
            terminal_reason="agent_refused", terminal_answer="Draft stopped.")
        self.assertEqual("", replace(valid, terminal_reason="").terminal_reason)
        for changes in ({"kind":"write"}, {"kind":"read"}, {"state":"completed"},
                        {"state":"indeterminate"}, {"terminal_reason":"permission_denied"},
                        {"completion_command":"cmd"}, {"terminal_answer":"x" * 4001}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(valid, **changes)

    def test_answer_target_is_a_bounded_relative_application_read(self):
        target = AnswerTarget("record", "/contacts/7", "Mira", "contacts:7")
        self.assertEqual(LoopToolResult("Mira", kind="read", answer_targets=(target,)).answer_targets,
                         (target,))
        for address in ("https://synthetic.test/contacts/7", "//outside.test/", "/contacts/7?token=x",
                        "/contacts/7#edit", "/contacts/7\\else", "/contacts/7\n"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                AnswerTarget("record", address, "Mira", "contacts:7")
        with self.assertRaises(ValueError):
            LoopToolResult("Mira", kind="page", answer_targets=(target,))

    def test_contacts_read_target_is_bound_only_to_a_completed_answer_naming_it(self):
        target = AnswerTarget("record", "/contacts/7", "Mira", "contacts:7")
        def read(_fixture, _name, _arguments):
            return LoopToolResult("Mira is contact 7", kind="read", answer_targets=(target,))
        done = LoopFixture([reply(call("list_contacts")),
                            reply(call("finish", status="done", answer="Mira is contact 7"))], read)
        self.assertEqual(done.run(), "Mira is contact 7")
        self.assertEqual([item.to_json() for item in done.state.answer_targets], [{
            "kind": "record", "address": "/contacts/7", "label": "Mira",
            "identity": "contacts:7", "read_ref": "read#1"}])
        refused = LoopFixture([reply(call("list_contacts")),
                               reply(call("finish", status="cannot", answer="Cannot verify"))], read)
        self.assertEqual(refused.run(), "Cannot verify")
        self.assertEqual(refused.state.answer_targets, ())

    def test_same_name_from_two_reads_does_not_choose_a_record_link(self):
        targets = (AnswerTarget("record", "/contacts/7", "Mira", "contacts:7"),
                   AnswerTarget("record", "/contacts/8", "Mira", "contacts:8"))
        def read(_fixture, _name, _arguments):
            return LoopToolResult("Two actor-visible Miras", kind="read", answer_targets=targets)
        fixture = LoopFixture([reply(call("list_contacts")),
                               reply(call("finish", status="done", answer="Mira is ambiguous"))], read)
        self.assertEqual(fixture.run(), "Mira is ambiguous")
        self.assertEqual(fixture.state.answer_targets, ())

    def test_verified_form_handoff_omits_links_but_other_answers_keep_their_read_targets(self):
        target = AnswerTarget("record", "/contacts/7", "Mira", "contacts:7")
        answer = "**Mira**\n\n- Note: ready"
        for same_page in (True, False):
            with self.subTest(same_page=same_page):
                def read(fixture, _name, _arguments):
                    fingerprint = fixture._page_fingerprint(fixture.state.obs)
                    fixture.turn["handoff"] = (fingerprint if same_page else ("old page",), "Save")
                    return LoopToolResult("Mira is contact 7", kind="read", answer_targets=(target,))
                fixture = LoopFixture([reply(call("list_contacts")),
                    reply(call("finish", status="done", answer=answer))], read)
                result = fixture.run()
                self.assertTrue(result.startswith(answer))  # Markdown survives settlement.
                if same_page:
                    self.assertEqual(fixture.state.answer_targets, ())
                    self.assertIn("手动点击「Save」", result)
                else:
                    self.assertEqual(len(fixture.state.answer_targets), 1)
                    self.assertNotIn("手动点击", result)

    def test_actor_menu_metadata_can_issue_a_page_link(self):
        target = AnswerTarget("page", "/contacts", "Contacts", "menu:/contacts")
        def search(_fixture, _name, _arguments):
            return LoopToolResult("Contacts /contacts", answer_targets=(target,))
        fixture = LoopFixture([reply(call("list_contacts")),
                               reply(call("finish", status="done", answer="Open Contacts"))], search)
        self.assertEqual(fixture.run(), "Open Contacts")
        self.assertEqual([item.to_json() for item in fixture.state.answer_targets], [{
            "kind": "page", "address": "/contacts", "label": "Contacts",
            "identity": "menu:/contacts", "read_ref": "read#1"}])


class DeliveryCorrectionTests(unittest.TestCase):
    def fixture(self,*replies):
        executor=LoopFixture(list(replies),lambda *_:LoopToolResult("read",kind="read"))
        tool=deepcopy(FINISH_TOOL)
        tool["function"]["parameters"]["properties"]["items"]={"type":"array","items":{
            "type":"object","properties":{"item":{"type":"string"},"kind":{"type":"string"},
                "status":{"type":"string"},"receipts":{"type":"array","items":{"type":"string"}}},
            "required":["item","kind","status","receipts"],"additionalProperties":False}}
        executor._finish_tool=lambda _:tool
        executor._finish_feedback=lambda *_:DeliveryFeedback("delivery_page_receipt","当前页面回执尚未核实。",(0,))
        return executor

    def finish(self, count=1):
        return reply(call("finish",status="done",answer="已打开详情。",items=[
            {"item":"打开详情","kind":"page","status":"delivered","receipts":["old"]}
            for _ in range(count)]))

    def test_same_failed_delivery_returns_once_then_closes_without_claiming_success(self):
        executor=self.fixture(self.finish(),self.finish())
        answer=executor.run()
        self.assertEqual(executor.state.terminal_reason,"agent_refused")
        # The reply goes out as written; the failed item is marked and said once, after it.
        self.assertTrue(answer.startswith("已打开详情。"))
        self.assertIn("第 1 项没有通过交付检查，标为未交付",answer)
        self.assertIn("当前页面回执尚未核实",answer)
        rows=[facts for event,facts in executor.events if event=="model_delivery_rejected"]
        self.assertEqual([r["returned"] for r in rows],[True,False])
        self.assertEqual([r["terminal"] for r in rows],[False,True])
        self.assertEqual(len(executor.state.chat.seen),2)

    def test_no_remaining_correction_budget_closes_on_the_first_failure(self):
        executor=self.fixture(self.finish())
        executor.state.budget.remaining=lambda:0.5
        answer=executor.run()
        self.assertIn("标为未交付",answer)
        self.assertEqual(executor.state.terminal_reason,"agent_refused")
        self.assertEqual(len(executor.state.chat.seen),1)

    def test_valid_corrected_delivery_can_complete(self):
        executor=self.fixture(self.finish(),self.finish())
        feedback=iter((DeliveryFeedback("delivery_page_receipt","当前页面回执尚未核实。",(0,)),""))
        executor._finish_feedback=lambda *_:next(feedback)
        self.assertEqual(executor.run(),"已打开详情。")
        self.assertEqual(executor.state.terminal_reason,"")

    def test_failed_item_set_shrinking_does_not_reset_its_correction(self):
        ending=self.finish(2)
        executor=self.fixture(ending,ending)
        feedback=iter((DeliveryFeedback("delivery_page_receipt","两项尚未核实。",(0,1)),
                       DeliveryFeedback("delivery_page_receipt","第 1 项仍未核实。",(0,))))
        executor._finish_feedback=lambda *_:next(feedback)
        self.assertIn("标为未交付",executor.run())
        self.assertEqual(len(executor.state.chat.seen),2)
        events=[facts for event,facts in executor.events if event=="model_delivery_rejected"]
        self.assertEqual([e["returned"] for e in events],[True,False])
        self.assertEqual(events[-1]["item_indices"],[0])

    def test_overlapping_failed_item_sets_close_when_any_item_was_already_returned(self):
        executor=self.fixture(self.finish(2),self.finish(2))
        feedback=iter((DeliveryFeedback("delivery_page_receipt","尚未核实。",(0,)),
                       DeliveryFeedback("delivery_page_receipt","仍未核实。",(0,1))))
        executor._finish_feedback=lambda *_:next(feedback)
        self.assertIn("标为未交付",executor.run())
        self.assertEqual(len(executor.state.chat.seen),2)

    def test_repeated_malformed_finish_closes_without_another_model_call(self):
        bad=reply(call("finish",status="done",answer="已打开详情。",unknown="invalid"))
        executor=self.fixture(bad,bad)
        self.assertIn("标为未交付",executor.run())
        self.assertEqual(executor.state.terminal_reason,"agent_refused")
        self.assertEqual(len(executor.state.chat.seen),2)

    def test_typed_provider_failure_after_feedback_keeps_an_incomplete_terminal(self):
        from web_operation_agent.modeling.provider import ProviderError
        executor=self.fixture(self.finish())
        original=executor.state.chat.complete_cancellable
        calls=[]
        def complete(*args,**kwargs):
            if calls:raise ProviderError("synthetic unavailable")
            calls.append(True)
            return original(*args,**kwargs)
        executor.state.chat.complete_cancellable=complete
        self.assertIn("标为未交付",executor.run())
        self.assertEqual(executor.state.terminal_reason,"agent_refused")


class UntracedNumberFeedbackTests(unittest.TestCase):
    """One numeric correction; unresolved item values close as incomplete."""

    def fixture(self, hook, *replies):
        def read(_fixture, _name, _arguments):
            return LoopToolResult("total=12", kind="read")
        executor = LoopFixture(list(replies), read)
        executor.profile = NS(untraced_numbers=hook)
        return executor

    def test_a_number_only_in_the_deliverable_item_is_checked_and_annotated_after_recheck(self):
        items=[{"item":"金额负500元","kind":"data","status":"delivered","receipts":[]}]
        ending=reply(call("finish",status="done",answer="结果见交付项。",items=items))
        executor=self.fixture(lambda text,sources:("-500",) if "负500" in text else (),ending,ending)
        tool=DeliveryCorrectionTests().fixture()._finish_tool({})
        executor._finish_tool=lambda _:tool
        result=executor.run()
        self.assertEqual(executor.state.terminal_reason,"")
        self.assertIn("以下数值未在本轮读取中找到出处：-500",result)
        rows=[facts for event,facts in executor.events if event=="untraced_numbers"]
        self.assertEqual(rows[-1]["deliverable"],["金额负500元"])

    def test_narrative_number_keeps_done_with_a_warning_when_correction_provider_fails(self):
        from web_operation_agent.modeling.provider import ProviderError
        executor=self.fixture(lambda *_:("999",),reply(call("finish",status="done",answer="共999条")))
        original=executor.state.chat.complete_cancellable
        def complete(*args,**kwargs):
            if executor.state.chat.seen:raise ProviderError("synthetic unavailable")
            return original(*args,**kwargs)
        executor.state.chat.complete_cancellable=complete
        result=executor.run()
        self.assertEqual(executor.state.terminal_reason,"")
        self.assertIn("以下数值未在本轮读取中找到出处：999",result)

    def test_changed_number_set_does_not_gain_another_correction(self):
        def ending(value):
            return reply(call("finish",status="done",answer="结果见交付项。",items=[
                {"item":f"金额{value}元","kind":"data","status":"delivered","receipts":[]}]))
        executor=self.fixture(lambda text,_sources:("-500",) if "-500" in text else ("-600",),
                              ending(-500),ending(-600))
        executor._finish_tool=DeliveryCorrectionTests().fixture()._finish_tool
        self.assertIn("以下数值未在本轮读取中找到出处：-600",executor.run())
        self.assertEqual(executor.state.terminal_reason,"")
        self.assertEqual(len(executor.state.chat.seen),2)
        events=[facts for event,facts in executor.events if event=="untraced_numbers"]
        self.assertEqual([e["sent_back"] for e in events],[True,False])
        self.assertEqual(events[-1]["deliverable"],["金额-600元"])

    def test_narrative_five_does_not_fail_an_adjacent_fifteen_item(self):
        executor=self.fixture(lambda *_:("5",),reply(call("finish",status="done",answer="另有5条。",items=[
            {"item":"已读取15条","kind":"data","status":"delivered","receipts":[]}])) )
        executor._finish_tool=DeliveryCorrectionTests().fixture()._finish_tool
        executor.state.budget.remaining=lambda:0.5
        self.assertIn("以下数值未在本轮读取中找到出处：5",executor.run())
        self.assertEqual(executor.state.terminal_reason,"")

    def test_an_untraced_answer_goes_back_to_the_model_once_and_the_second_answer_ends(self):
        def hook(answer, sources):
            return () if "共 12 条" in answer else ("999",)
        executor = self.fixture(hook,
                                reply(call("call_api", path="/orders/page")),
                                reply(call("finish", status="done", answer="共 999 条")),
                                reply(call("finish", status="done", answer="共 12 条")))
        self.assertEqual((executor.run("有几条？"), executor.state.terminal_reason), ("共 12 条", ""))
        sent = [m for m in executor._messages
                if m["role"] == "user" and "以下值在本轮读取中找不到" in m.get("content", "")]
        self.assertEqual(len(sent), 1)
        self.assertIn("999", sent[0]["content"])
        self.assertIn("请改用读到的值", sent[0]["content"])
        self.assertIn("编号必须逐字保留", sent[0]["content"])
        self.assertIn(("untraced_numbers", {"numbers": ["999"], "sent_back": True}), executor.events)

    def test_the_second_answer_ends_as_it_is_and_the_audit_keeps_what_stayed_untraced(self):
        executor = self.fixture(lambda answer, sources: ("999",),
                                reply(call("finish", status="done", answer="共 999 条")),
                                reply(call("finish", status="done", answer="就是 999 条")))
        self.assertEqual((executor.run(), executor.state.terminal_reason),
                         ("就是 999 条\n\n以下数值未在本轮读取中找到出处：999。", ""))
        audits = [facts for event, facts in executor.events if event == "untraced_numbers"]
        self.assertEqual(audits, [{"numbers": ["999"], "sent_back": True},
                                  {"numbers": ["999"], "sent_back": False,
                                   "deliverable": [], "narrative": ["999"]}])

    def test_an_untraced_value_inside_a_deliverable_item_preserves_answer_with_note(self):
        hook = lambda answer, sources: ("999",) if "999" in answer else ()
        executor = self.fixture(hook,
            reply(call("finish", status="done", answer="共 999 条")),
            reply(call("finish", status="done", answer="应收 999 元。",
                       items=[{"item": "应收 999 元的明细", "kind": "data",
                               "status": "delivered", "receipts": []}])))
        tool = deepcopy(FINISH_TOOL)
        tool["function"]["parameters"]["properties"]["items"] = {
            "type": "array", "items": {"type": "object", "properties": {
                "item": {"type": "string"}, "kind": {"type": "string"},
                "status": {"type": "string"}, "receipts": {"type": "array"}},
                "required": ["item", "kind", "status", "receipts"],
                "additionalProperties": False}}
        executor._finish_tool = lambda turn: tool
        result, reason = executor.run(), executor.state.terminal_reason
        self.assertEqual(reason, "")
        self.assertIn("应收 999 元。", result)
        self.assertIn("以下数值未在本轮读取中找到出处：999", result)
        audits = [facts for event, facts in executor.events if event == "untraced_numbers"]
        self.assertEqual(audits[-1]["deliverable"], ["应收 999 元的明细"])
        self.assertEqual(audits[-1]["sent_back"], False)

    def test_a_page_shortcut_answer_without_items_still_fails_closed_on_untraced_values(self):
        # The page-action shortcut synthesizes finish={status,answer} with no
        # items; where the turn's contract requires items that bypass must not
        # turn an untraced deliverable value into a narrative footnote.
        hook = lambda answer, sources: ("999",)
        def handler(fixture, name, arguments):
            fixture._dispatch(fixture.state, "goto", {"url": "https://synthetic.test" + arguments["path"]})
            return LoopToolResult("opened", kind="page", dispatch="acknowledged")
        executor = LoopFixture([
            reply(call("goto", path="/list", answer="共 999 条")),
            reply(call("goto", path="/detail", answer="仍是 999 条"))], handler)
        executor.profile = NS(untraced_numbers=hook)
        tool = deepcopy(FINISH_TOOL)
        tool["function"]["parameters"]["properties"]["items"] = {
            "type": "array", "items": {"type": "object", "properties": {
                "item": {"type": "string"}, "kind": {"type": "string"},
                "status": {"type": "string"}, "receipts": {"type": "array"}},
                "required": ["item", "kind", "status", "receipts"],
                "additionalProperties": False}}
        tool["function"]["parameters"]["required"] = ["status", "answer", "items"]
        executor._finish_tool = lambda turn: tool
        result, reason = executor.run(), executor.state.terminal_reason
        self.assertEqual(reason, "agent_refused")
        self.assertIn("该项与本轮均标为未完成", result)
        audits = [facts for event, facts in executor.events if event == "untraced_numbers"]
        self.assertEqual(audits[-1]["deliverable"], ["答复内容"])
        self.assertEqual(audits[-1]["narrative"], [])
        self.assertEqual(audits[-1]["sent_back"], False)

    def test_a_fully_traced_answer_ends_without_a_second_reading(self):
        executor = self.fixture(lambda answer, sources: (),
                                reply(call("finish", status="done", answer="共 12 条")))
        self.assertEqual((executor.run(), executor.state.terminal_reason), ("共 12 条", ""))
        self.assertNotIn("untraced_numbers", [event for event, _ in executor.events])

    def test_the_check_reads_this_turn_s_tool_results_and_the_person_s_words(self):
        seen = []
        def hook(answer, sources):
            seen.append(sources)
            return ()
        executor = self.fixture(hook,
                                reply(call("call_api", path="/orders/page")),
                                reply(call("finish", status="done", answer="共 12 条")))
        executor.run("有几条？")
        self.assertIn("有几条？", seen[0])
        self.assertTrue(any("total=12" in text for text in seen[0]))

    def test_an_earlier_assistant_claim_is_not_a_source_without_a_current_read(self):
        seen = []
        def hook(answer, sources):
            seen.append(tuple(sources))
            return ("999",) if "999" in answer and not any("total=999" in s for s in sources) else ()
        executor = self.fixture(hook,
            reply(call("finish", status="done", answer="共 999 条")),
            reply(call("call_api", path="/orders/page")),
            reply(call("finish", status="done", answer="共 12 条")))
        executor._messages = [{"role": "assistant", "content": "Earlier invented total=999"}]
        executor._earlier_words = ["请查订单总数"]
        self.assertEqual(executor.run("再核对一下"), "共 12 条")
        self.assertTrue(all("Earlier invented total=999" not in s for values in seen for s in values))
        self.assertTrue(any("total=12" in s for s in seen[-1]))
        self.assertEqual([facts for event, facts in executor.events if event == "untraced_numbers"],
                         [{"numbers": ["999"], "sent_back": True}])

    def test_a_question_back_is_not_number_checked(self):
        executor = self.fixture(lambda answer, sources: ("999",),
                                reply(call("finish", status="need_input", answer="是 999 还是 1000？")))
        executor.run()
        self.assertEqual(executor.state.terminal_reason, "needs_clarification")
        self.assertNotIn("untraced_numbers", [event for event, _ in executor.events])

    def test_a_deployment_without_the_check_ends_on_the_first_answer(self):
        executor = LoopFixture([reply(call("finish", status="done", answer="共 999 条"))],
                               lambda _fixture, _name, _arguments: LoopToolResult("ok", kind="read"))
        self.assertEqual((executor.run(), executor.state.terminal_reason), ("共 999 条", ""))
        self.assertNotIn("untraced_numbers", [event for event, _ in executor.events])


class ReadOnlyTurnTests(unittest.TestCase):
    def test_a_read_only_turn_never_asks_a_model_to_review_its_answer(self):
        executor = LoopFixture([reply(call("finish", status="done", answer="已打开"))], lambda *_: None)
        executor.turn.update(read_only=True, review_completion=True, touched=[("搜索", "写错的值")])
        executor._verify = lambda *_: self.fail("a read-only turn has no model review")
        self.assertEqual((executor.run(), executor.state.terminal_reason), ("已打开", ""))

    def test_a_declined_page_step_is_told_after_the_answer(self):
        def refuse(_fixture, name, _arguments):
            return LoopToolResult("未执行", kind="page", state="refused", error_code="unreviewed")
        executor = LoopFixture([reply(call("click", index=1)),
                                reply(call("finish", status="cannot", answer="没能打开。"))], refuse)
        executor.turn["read_only"] = True
        self.assertEqual(executor.run(), "没能打开。\n\n未执行的页面操作：点击「Next」（本部署未开放此操作）。")

    def test_a_failed_read_repeated_unchanged_is_not_sent_again_and_a_third_copy_ends(self):
        calls = []
        def fail(_fixture, name, arguments):
            calls.append(arguments)
            return LoopToolResult("invalid spec", kind="read", state="unverified", error_code="invalid_spec")
        same = call("records", summary={"measures": [{"op": "count", "as": "n"}]})
        executor = LoopFixture([reply(same), reply(same), reply(same)], fail)
        executor.profile = NS(procedures=(NS(kind="read", schema={"function": {"name": "records"}}),))
        answer = executor.run()
        self.assertEqual(len(calls), 1)
        self.assertIn("同一读取反复以相同参数失败", answer)
        self.assertEqual((executor.state.terminal_reason, executor.state.detail),
                         ("agent_refused", "a failed read was repeated unchanged"))
        self.assertIn("程序不会再执行", str(executor._messages))

    def test_repeated_failure_delivers_only_a_complete_actor_bound_summary_in_budget(self):
        from web_operation_agent.tests.execution.test_product_summary_delivery import summary
        valid = summary(count=3)
        for projection, budget, delivered in ((valid, 8000, True),
                (summary(count=3, complete=False), 8000, False),
                (summary(count=3, actor="f" * 64), 8000, False),
                (valid, 512, False)):
            with self.subTest(complete=projection.complete, budget=budget, delivered=delivered):
                same = call("records", query="same")
                def handler(_fixture, name, arguments):
                    if name == "summary":
                        return LoopToolResult("prepared", kind="read", query_answer=projection)
                    return LoopToolResult("invalid spec", kind="read", state="unverified", error_code="invalid_spec")
                executor = LoopFixture([reply(call("summary")), reply(same), reply(same), reply(same)], handler)
                executor.profile = NS(procedures=(NS(kind="read", schema={"function": {"name": "records"}}),))
                executor.state.approvals = NS(principal=context().principal)
                executor.config = NS(max_user_answer_chars=budget)
                executor.turn.update(read_only=True, not_executed=[("打开", "目标", "unreviewed")])
                answer = executor.run()
                self.assertEqual("|" in answer, delivered)
                self.assertIn("未执行的页面操作", answer)
                self.assertLessEqual(len(answer), budget)
                self.assertEqual(executor.state.terminal_reason, "agent_refused")


    def test_repeat_failure_status_without_a_table_fits_the_smallest_budget(self):
        executor = LoopFixture([], lambda *_: None)
        executor.state.chinese = False
        executor.config = NS(max_user_answer_chars=512)
        turn = {"not_executed": [("goto", "x" * 79, "unreviewed")] * 4}
        answer = executor._repeat_fallback(executor.state, "Open it", turn, "records", "invalid_spec")
        self.assertLessEqual(len(answer), 512)
        self.assertIn("Page steps not performed", answer)
        self.assertIn("No result can be delivered in full", answer)


if __name__ == "__main__":
    unittest.main()


class HandoffStaysTests(unittest.TestCase):
    """A handoff the page shows is not taken down by asking for it again, or by looking."""

    def executor(self):
        executor = ModelDrivenTurnExecutor.__new__(ModelDrivenTurnExecutor)
        executor.config = NS(action_policy=None)
        executor.profile = NS(draft_steps=None)
        executor.application = NS(descriptor=NS(application_id="sample"))
        executor.channel = NS(latest_observation_envelope=None)
        self.events, self.sent = [], []
        self.state = NS(obs=page(), terminal_reason="", detail="", step=0, run_id="run-1",
            cancelled=lambda: False, budget=NS(check=lambda: None), receipt=TurnReceipt(),
            approvals=NS(confirm_operation=lambda *a, **k: ("", ""), operation_hold_ms=1000),
            ledger=NS(append=lambda event, **facts: self.events.append((event, facts))))
        def dispatch(_s, action, args, **_):
            self.sent.append(action)
            before = self.state.obs
            after = page(before.epoch + (0 if action in {"observe", "form_model"} else 1))
            receipt = ActionReceipt(1, f"c{len(self.sent)}", action, args, True, url_before=before.url,
                                    url_after=after.url, observation=after, write_guard_held=False)
            self.state.obs = after
            return receipt
        self.dispatch_patch = patch.object(TurnHarness, "dispatch_browser", side_effect=dispatch)
        return executor

    def test_the_same_handoff_asked_again_on_an_unchanged_page_sends_nothing(self):
        executor = self.executor()
        args = {"fields": [{"ref": "e1", "field": "name", "value": "x"}], "submit": {"ref": "e1", "label": "Next", "scope": "s"}}
        with self.dispatch_patch:
            first = executor._dispatch(self.state, "handoff_form", args)
            executor._dispatch(self.state, "observe", {})
            executor._dispatch(self.state, "form_model", {"ref": "e1", "kind": "form"})
            again = executor._dispatch(self.state, "handoff_form", args)
        self.assertIsNotNone(first)
        self.assertEqual(self.sent, ["handoff_form", "observe", "form_model"])
        self.assertEqual(again.command_id, first.command_id)
        self.assertIn("handoff_kept", [e for e, _ in self.events])

    def test_a_changed_page_or_a_different_handoff_is_dispatched_normally(self):
        executor = self.executor()
        args = {"fields": [{"ref": "e1", "field": "name", "value": "x"}]}
        with self.dispatch_patch:
            executor._dispatch(self.state, "handoff_form", args)
            executor._dispatch(self.state, "handoff_form", {"fields": [{"ref": "e1", "field": "name", "value": "y"}]})
            executor._dispatch(self.state, "scroll", {"direction": "down", "pages": 1})
            executor._dispatch(self.state, "handoff_form", args)
        self.assertEqual(self.sent, ["handoff_form", "handoff_form", "scroll", "handoff_form"])


class FormHandoffSettlementTests(unittest.TestCase):
    def test_clean_form_handoff_does_not_end_as_agent_refused_on_cannot(self):
        fx = LoopFixture([reply(call("finish", status="cannot", answer="表单已填好，请核对后点击确定。"))], lambda *_: None)
        fx.turn["handoff"] = (fx._page_fingerprint(fx.state.obs), "确定")
        answer = fx.run()
        self.assertEqual(fx.state.terminal_reason, "")
        self.assertIn("请核对后，手动点击「确定」提交。", answer)

    def test_blocked_or_terminal_delivery_refused_handoff_stays_agent_refused(self):
        for flag in ("submit_handoff_blocked", "delivery_terminal_refused"):
            with self.subTest(flag=flag):
                fx = LoopFixture([reply(call("finish", status="cannot", answer="无法完成。"))], lambda *_: None)
                fx.turn["handoff"] = (fx._page_fingerprint(fx.state.obs), "确定")
                fx.turn[flag] = True
                answer = fx.run()
                self.assertEqual(fx.state.terminal_reason, "agent_refused")
                self.assertNotIn("手动点击「确定」提交", answer)

    def test_unverified_companion_disclosure_guaranteed_on_done(self):
        fx = LoopFixture([reply(call("finish", status="done", answer="已创建模板，全部完成。"))], lambda *_: None)
        fx.state.mutation_outcomes.append({
            "position": 0,
            "effect": "新建模板",
            "targets": ["模板"],
            "verified": True,
            "unverified_companions": [{"effect": "companion_write", "target": "promotion_diy_page", "verified": False}],
        })
        answer = fx.run()
        self.assertEqual(fx.state.terminal_reason, "agent_finished")
        self.assertIn("promotion_diy_page", answer)
        self.assertIn("未核验", answer)

        # Already-disclosed answer must not be duplicated
        fx2 = LoopFixture([
            reply(call("finish", status="done", answer="已创建模板，伴生写入 promotion_diy_page 写后未核验。")),
        ], lambda *_: None)
        fx2.state.mutation_outcomes.append(fx.state.mutation_outcomes[0])
        answer2 = fx2.run()
        self.assertEqual(answer2.count("promotion_diy_page"), 1)

    def test_post_handoff_watch_waits_for_channel_idle_and_publishes_concise_note(self):
        import threading
        import time

        published: list[tuple[str, dict, str]] = []
        poll_calls = []

        class _Channel:
            _closed = False
            idle = False

            def publish(self, kind, payload, *, turn_id=""):
                published.append((kind, payload, turn_id))

        ch = _Channel()
        events_out = [None]

        class _NativeSubmit:
            def user_write_mark(self):
                return 1

            def user_write_event(self, prefixes, record_id, mark, create=False):
                poll_calls.append(ch.idle)
                return events_out.pop(0) if events_out else {
                    "method": "PUT", "path": "/admin-api/demo/update", "status": 200, "record_id": "42",
                }

            def read_record(self, prefixes, record_id):
                return {"id": 42, "name": "新名称"}

        fx = LoopFixture([reply(call("finish", status="cannot", answer="表单已填好，请核对后点击确定。"))], lambda *_: None)
        fx.verify = False
        fx.channel = ch
        fx.native_submit = _NativeSubmit()
        fx.post_handoff_watch_timeout_s = 2.0
        fx.turn["handoff"] = (fx._page_fingerprint(fx.state.obs), "确定")
        fx.turn["handoff_button"] = "确定"
        fx.turn["handoff_mark"] = 1
        fx.turn["handoff_target_key"] = "form:k"
        fx.turn["submit_targets"] = {
            "form:k": {
                "kind": "form",
                "mode": "update",
                "prefixes": ("/admin-api/demo/",),
                "record_id": "42",
                "baseline": {"id": 42, "name": "旧名称"},
            },
        }
        watch_ctx = fx._build_post_handoff_watch_context(fx.state, fx.turn)
        self.assertIsNotNone(watch_ctx)
        setattr(fx.state, "_post_handoff_watch_ctx", watch_ctx)
        setattr(fx.state, "finish_table", {"columns": ["col"], "rows": [["v"]]})
        setattr(fx.state, "handoff_payload", {"completed_fields": [{"name": "名称"}]})

        exec_obj = NS(terminal_reason="", answer_targets=())
        fx._start_post_handoff_watch(fx.state, None, "表单已填好，请核对后点击确定。", exec_obj)
        # Worker must wait until channel becomes idle (simulate complete_turn finishing shortly after settle)
        time.sleep(0.15)
        self.assertEqual(poll_calls, [])
        ch.idle = True
        deadline = time.monotonic() + 1.5
        while not published and time.monotonic() < deadline:
            time.sleep(0.05)
        fx._flush_post_handoff_watch()

        self.assertEqual(len(published), 1)
        kind, payload, tid = published[0]
        self.assertEqual((kind, tid), ("progress", "m-1"))
        self.assertEqual(payload["state"], "finished")
        self.assertIn("name：旧名称→新名称", payload["message"])
        self.assertNotIn("表单已填好", payload["message"])
        self.assertNotIn("table", payload)
        self.assertNotIn("handoff", payload)
        self.assertTrue(payload["post_handoff_readback"]["verified"])

    def test_cannot_records_reason_category_and_keeps_answer_targets_for_non_fault(self):
        from web_operation_agent.execution.model_loop_contracts import AnswerTarget
        from web_operation_agent.execution.model_loop_dispatch import BoundAnswerTarget
        from web_operation_agent.execution.product import NON_FAULT_REASON_CATEGORIES, settle_terminal_outcome

        target = BoundAnswerTarget(
            "read#1",
            AnswerTarget(kind="page", address="/orders/1", label="订单页面", identity="order:1"),
        )
        for category in sorted(NON_FAULT_REASON_CATEGORIES):
            with self.subTest(category=category):
                fx = LoopFixture(
                    [reply(call("finish", status="cannot", reason_category=category,
                                answer="请到订单页面继续处理。"))],
                    lambda *_: None,
                )
                fx.turn["issued_targets"] = [target]
                answer = fx.run()
                self.assertEqual(fx.state.terminal_reason, "agent_refused")
                self.assertEqual(fx.state.reason_category, category)
                self.assertEqual(fx.state.answer_targets, (target,))
                status, settled_cat = settle_terminal_outcome(
                    fx.state.terminal_reason, explicit_category=fx.state.reason_category
                )
                self.assertEqual(status.value, "declined")
                self.assertEqual(settled_cat, category)

        fx_fault = LoopFixture(
            [reply(call("finish", status="cannot", reason_category="fault",
                        answer="接口异常，请打开订单页面重试。"))],
            lambda *_: None,
        )
        fx_fault.turn["issued_targets"] = [target]
        fx_fault.run()
        self.assertEqual(fx_fault.state.reason_category, "fault")
        self.assertEqual(fx_fault.state.answer_targets, ())

    def test_cannot_ignores_untrusted_prose_and_uses_typed_error_codes_or_explicit_category(self):
        from web_operation_agent.execution.product import AgentTurnStatus, settle_terminal_outcome

        # Even if model prose mentions permission/not_found/policy/502, without explicit
        # reason_category or typed tool error codes, classification defaults to "problem".
        fx_prose = LoopFixture(
            [reply(call("finish", status="cannot",
                        answer="没有权限，查无记录，接口报错 502 超时，密码按规则不能填。"))],
            lambda *_: None,
        )
        fx_prose.run()
        self.assertEqual(fx_prose.state.reason_category, "problem")
        self.assertEqual(
            settle_terminal_outcome(fx_prose.state.terminal_reason,
                                    explicit_category=fx_prose.state.reason_category),
            (AgentTurnStatus.DECLINED, "problem"),
        )

        # Typed tool error codes classify cleanly when finish omits reason_category.
        for code, expected_cat, expected_status in (
            ("permission_denied", "permission", AgentTurnStatus.DECLINED),
            ("draft_only", "policy", AgentTurnStatus.DECLINED),
            ("not_found", "not_found", AgentTurnStatus.DECLINED),
            ("application_unavailable", "fault", AgentTurnStatus.REFUSED),
        ):
            with self.subTest(error_code=code):
                fx = LoopFixture(
                    [
                        reply(call("probe")),
                        reply(call("finish", status="cannot", answer="无法继续。")),
                    ],
                    lambda *_args: LoopToolResult("failed", state="refused", error_code=code),
                )
                fx.run()
                self.assertEqual(fx.state.reason_category, expected_cat)
                self.assertEqual(
                    settle_terminal_outcome(fx.state.terminal_reason,
                                            explicit_category=fx.state.reason_category),
                    (expected_status, expected_cat),
                )

    def test_precheck_propose_runs_before_input_schema_validation_for_propose_operation_and_direct_tool(self):
        seen_calls = []

        class PrecheckFixture(LoopFixture):
            direct_skill_operations = True

            def _invoke_tool(self, state, name, arguments, turn):
                return ModelDrivenTurnExecutor._invoke_tool(self, state, name, arguments, turn)

            def _precheck_propose(self, s, writes, operation, inputs, turn):
                seen_calls.append((operation, dict(inputs)))
                return LoopToolResult(
                    "need_module_choice",
                    kind="write",
                    state="needs_input",
                    dispatch="not_dispatched",
                    error_code="cross_module_ambiguous",
                )

        op_schema = {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "status": {"type": "string"},
            },
            "required": ["name", "status"],
            "additionalProperties": False,
        }
        definition = NS(name="warehouse_create", schema={"function": {"name": "warehouse_create", "parameters": op_schema}})
        writes = NS(
            runtime=NS(),
            definition_for_operation=lambda op: definition if op == "warehouse_create" else None,
            available_definitions=lambda: (definition,),
        )

        for tool_name, tool_args in (
            ("propose_operation", {"operation": "warehouse_create", "inputs": {"name": "华南仓"}}),
            ("warehouse_create", {"name": "华南仓"}),
        ):
            seen_calls.clear()
            fx = PrecheckFixture([], lambda *_: None)
            fx.profile = None
            fx.turn["writes"] = writes
            fx.turn["skills"] = set()
            res = fx._invoke_tool(fx.state, tool_name, tool_args, fx.turn)
            self.assertEqual(seen_calls, [("warehouse_create", {"name": "华南仓"})])
            self.assertEqual(res.state, "needs_input")
            self.assertEqual(res.error_code, "cross_module_ambiguous")

    def test_find_operations_searches_registry_and_load_skill_is_unavailable(self):
        from web_operation_agent.business.operation_spec import OperationRegistry, OperationSpec

        spec = OperationSpec(
            name="warehouse_create",
            entity="erp/warehouse",
            label="ERP 仓库新建",
            kind="dedicated_create",
            mode="propose_operation",
            required=("name",),
        )
        reg = OperationRegistry((spec,))
        fx = LoopFixture([], lambda *_: None)
        fx.profile = None
        fx.turn["writes"] = NS(
            operation_registry=lambda: reg,
            available_definitions=lambda: (),
            definition_for_operation=lambda _op: None,
        )
        res = ModelDrivenTurnExecutor._tool(fx, fx.state, "find_operations", {"query": "仓库"}, fx.turn)
        self.assertEqual(res.state, "completed")
        self.assertIn("warehouse_create", res.feedback)
        unavailable = ModelDrivenTurnExecutor._tool(fx, fx.state, "load_skill", {"skill": "demo-skill"}, fx.turn)
        self.assertEqual(unavailable.state, "unavailable")
        self.assertEqual(unavailable.error_code, "tool_unavailable")


class SelectiveThinkingProtocolTests(unittest.TestCase):
    def _fixture(self, replies, handler, *, step1_reason=""):
        captured_calls = []

        class RecordingChat:
            def __init__(self, seq):
                self.replies = list(seq)

            def complete_cancellable(self, messages, tools, run_id, **kwargs):
                captured_calls.append({
                    "messages": deepcopy(messages),
                    "options": deepcopy(kwargs.get("options")),
                    "max_tokens": kwargs.get("max_tokens"),
                })
                return self.replies.pop(0)

        class SelectiveFixture(LoopFixture):
            def _tools(self, turn):
                return [{
                    "type": "function",
                    "function": {
                        "name": "probe",
                        "description": "probe",
                        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
                    },
                }]

            def _selective_thinking_step1_reason(self, s, prompt, turn):
                return step1_reason

        fx = SelectiveFixture(replies, handler)
        fx.state.chat = RecordingChat(replies)
        fx._messages = [{"role": "user", "content": "check query"}]
        return fx, captured_calls

    @staticmethod
    def _assert_deepseek_protocol_compliant(test_case, messages, *, thinking_enabled: bool):
        if not thinking_enabled:
            for msg in messages:
                test_case.assertNotIn("reasoning_content", msg)
            return
        last_user = max(i for i, m in enumerate(messages) if m.get("role") == "user")
        for msg in messages[last_user + 1:]:
            if msg.get("role") == "assistant":
                test_case.assertIsInstance(msg.get("reasoning_content"), str)
                test_case.assertTrue(msg.get("reasoning_content"))

    def test_off_on_off_on_sequence_maintains_reasoning_anchor_and_strips_on_off_steps(self):
        step_results = [
            LoopToolResult("bad args", kind="read", state="refused", error_code="invalid_arguments"),
            LoopToolResult("ok row", kind="read", state="completed"),
            LoopToolResult("empty retry", kind="read", state="refused", error_code="invalid_arguments"),
            LoopToolResult("ok final", kind="read", state="completed"),
        ]
        replies = [
            reply(call("probe")),  # step 1 (off) -> no reasoning_content
            {**reply(call("probe")), "reasoning_content": "step2-thought"},  # step 2 (on)
            reply(call("probe")),  # step 3 (off cooldown) -> no reasoning_content
            {**reply(call("probe")), "reasoning_content": "step4-thought"},  # step 4 (on again)
            reply(call("finish", status="done", answer="ok")),  # step 5 (off cooldown)
        ]
        fx, calls = self._fixture(replies, lambda *_a: step_results.pop(0))
        ans = fx.run("check query")
        self.assertEqual(ans, "ok")
        self.assertEqual(len(calls), 5)

        # Step 1: off
        self.assertIsNone(calls[0]["options"])
        self._assert_deepseek_protocol_compliant(self, calls[0]["messages"], thinking_enabled=False)

        # Step 2: on (recovery after step 1 failure) -> anchor inserted BEFORE wire built
        self.assertEqual(
            calls[1]["options"],
            {"_woa_reasoning_scenario": "selective_recovery", "_woa_reasoning_effort": "low"},
        )
        self.assertEqual(calls[1]["max_tokens"], 2048)
        self.assertEqual(calls[1]["messages"][-1]["role"], "user")
        self._assert_deepseek_protocol_compliant(self, calls[1]["messages"], thinking_enabled=True)

        # Step 3: off (cooldown) -> strips step 2's reasoning_content cleanly AND never pollutes history
        self.assertIsNone(calls[2]["options"])
        self._assert_deepseek_protocol_compliant(self, calls[2]["messages"], thinking_enabled=False)
        self.assertEqual([m for m in calls[2]["messages"] if m.get("role") == "user"], [{"role": "user", "content": "check query"}])

        # Step 4: on (2nd recovery after step 3 failure) -> ephemeral anchor after step 3 non-thinking assistant
        self.assertEqual(
            calls[3]["options"],
            {"_woa_reasoning_scenario": "selective_recovery", "_woa_reasoning_effort": "low"},
        )
        self.assertEqual(calls[3]["messages"][-1]["role"], "user")
        self._assert_deepseek_protocol_compliant(self, calls[3]["messages"], thinking_enabled=True)

        # Step 5: off (cooldown & max_calls=2 reached) -> still only 1 original user message in history
        self.assertIsNone(calls[4]["options"])
        self._assert_deepseek_protocol_compliant(self, calls[4]["messages"], thinking_enabled=False)
        self.assertEqual([m for m in calls[4]["messages"] if m.get("role") == "user"], [{"role": "user", "content": "check query"}])
        self.assertEqual([m for m in fx._messages if m.get("role") == "user"], [{"role": "user", "content": "check query"}])

        anchor_events = [e for e in fx.events if e[0] == "selective_thinking_anchor_inserted"]
        self.assertEqual(len(anchor_events), 2)

    def test_step1_plan_needs_no_synthetic_anchor_and_respects_budget_and_cooldown(self):
        replies = [
            {**reply(call("probe")), "reasoning_content": "step1-thought"},
            reply(call("probe")),  # step 2 in cooldown even after failure
            {**reply(call("probe")), "reasoning_content": "step3-thought"},  # step 3 recovery allowed
            reply(call("finish", status="done", answer="done")),  # step 4 max_calls=2 reached
        ]
        results = [
            LoopToolResult("fail at 1", kind="read", state="refused", error_code="bad"),
            LoopToolResult("fail at 2", kind="read", state="refused", error_code="bad"),
            LoopToolResult("ok", kind="read", state="completed"),
        ]
        fx, calls = self._fixture(replies, lambda *_a: results.pop(0), step1_reason="step1_plan")
        fx.run("hub query")
        # Step 1 ends with real user message -> NO synthetic anchor inserted
        self.assertEqual(
            calls[0]["options"],
            {"_woa_reasoning_scenario": "selective_recovery", "_woa_reasoning_effort": "low"},
        )
        self.assertLessEqual(calls[0]["max_tokens"], 2048)
        self.assertEqual(len(calls[0]["messages"]), 1)
        self.assertEqual([e for e in fx.events if e[0] == "selective_thinking_anchor_inserted" and e[1]["step"] == 1], [])
        # Step 2 must remain off due to 1-step cooldown
        self.assertIsNone(calls[1]["options"])
        self._assert_deepseek_protocol_compliant(self, calls[1]["messages"], thinking_enabled=False)
        # Step 3 triggers recovery with synthetic anchor after step 2 assistant message
        self.assertEqual(
            calls[2]["options"],
            {"_woa_reasoning_scenario": "selective_recovery", "_woa_reasoning_effort": "low"},
        )
        self._assert_deepseek_protocol_compliant(self, calls[2]["messages"], thinking_enabled=True)

    def test_enabled_by_default_with_fixed_policy_bounds(self):
        replies_on = [
            {**reply(call("probe")), "reasoning_content": "default-thought"},
            reply(call("finish", status="done", answer="done")),
        ]
        fx_on, calls_on = self._fixture(
            replies_on,
            lambda *_a: LoopToolResult("ok", kind="read", state="completed"),
            step1_reason="step1_plan",
        )
        fx_on.run("q")
        self.assertEqual(
            calls_on[0]["options"],
            {"_woa_reasoning_scenario": "selective_recovery", "_woa_reasoning_effort": "low"},
        )
        self.assertEqual(calls_on[0]["max_tokens"], 2048)

    def test_genuine_stagnation_and_pre_finish_review_cooldown_bypass(self):
        # 1. Healthy 6-step read loop must NOT trigger stagnation
        replies_healthy = [reply(call("probe")) for _ in range(6)] + [reply(call("finish", status="done", answer="ok"))]
        fx_h, calls_h = self._fixture(replies_healthy, lambda *_a: LoopToolResult("ok", kind="read", state="completed"))
        self.assertEqual(fx_h.run("normal query"), "ok")
        self.assertEqual([e for e in fx_h.events if e[0] == "selective_thinking_enabled" and e[1].get("reason") == "stagnation"], [])
        self.assertTrue(all(c["options"] is None for c in calls_h))

        # 2. Stagnation trigger is removed: step >= 6 with empty_reads >= 2 stays non-thinking (recovery-only policy)
        replies_stag = [reply(call("probe")) for _ in range(6)] + [reply(call("finish", status="done", answer="ok"))]
        fx_s, calls_s = self._fixture(replies_stag, lambda *_a: LoopToolResult("ok", kind="read", state="completed"))
        fx_s.turn["empty_reads"] = {"/api/a": 2}
        self.assertEqual(fx_s.run("stalled query"), "ok")
        self.assertEqual([e for e in fx_s.events if e[0] == "selective_thinking_enabled"], [])
        self.assertTrue(all(c["options"] is None for c in calls_s))

        # 3. pre_finish_review bypasses 2-step cooldown right after step1_plan (step 1 -> step 2)
        replies_pf = [
            {**reply(call("probe")), "reasoning_content": "step1-thought"},
            {**reply(call("finish", status="done", answer="ok2")), "reasoning_content": "step2-review"},
        ]
        def _handler_set_pre_finish(*_a):
            fx_p.turn["_st_pre_finish_review"] = True
            return LoopToolResult("bounced", kind="read", state="completed")

        fx_p, calls_p = self._fixture(replies_pf, _handler_set_pre_finish, step1_reason="step1_plan")
        self.assertEqual(fx_p.run("hub query"), "ok2")
        self.assertEqual(
            [e[1]["reason"] for e in fx_p.events if e[0] == "selective_thinking_enabled"],
            ["step1_plan", "pre_finish_review"],
        )
        self._assert_deepseek_protocol_compliant(self, calls_p[1]["messages"], thinking_enabled=True)

        # 4. OFF -> ON pre_finish_review inserts ephemeral wire anchor without polluting self._messages
        replies_off_pf = [
            reply(call("probe")),  # step 1: ROUTINE (no reasoning_content)
            {**reply(call("finish", status="done", answer="ok3")), "reasoning_content": "step2-review"},
        ]
        def _handler_off_pf(*_a):
            fx_op.turn["_st_pre_finish_review"] = True
            return LoopToolResult("bounced", kind="read", state="completed")

        fx_op, calls_op = self._fixture(replies_off_pf, _handler_off_pf)
        self.assertEqual(fx_op.run("simple query"), "ok3")
        self.assertEqual(
            [e[1]["reason"] for e in fx_op.events if e[0] == "selective_thinking_enabled"],
            ["pre_finish_review"],
        )
        self.assertEqual(len([e for e in fx_op.events if e[0] == "selective_thinking_anchor_inserted"]), 1)
        self._assert_deepseek_protocol_compliant(self, calls_op[1]["messages"], thinking_enabled=True)
        self.assertEqual([m for m in fx_op._messages if m.get("role") == "user"], [{"role": "user", "content": "check query"}])

        # 5. _selective_thinking_step_reason fires non-error step thinking with ephemeral wire-only anchor
        replies_sr = [
            reply(call("probe")),
            {**reply(call("finish", status="done", answer="ok4")), "reasoning_content": "step2-synth"},
        ]
        fx_sr, calls_sr = self._fixture(replies_sr, lambda *_a: LoopToolResult("ok", kind="read", state="completed"))
        fx_sr._selective_thinking_step_reason = lambda _s, _p, _t, *, taken: "read_synthesis" if taken == 2 else ""
        self.assertEqual(fx_sr.run("multi-table read"), "ok4")
        self.assertEqual(
            [e[1]["reason"] for e in fx_sr.events if e[0] == "selective_thinking_enabled"],
            ["read_synthesis"],
        )
        self.assertEqual([m for m in fx_sr._messages if m.get("role") == "user"], [{"role": "user", "content": "check query"}])
        self._assert_deepseek_protocol_compliant(self, calls_sr[1]["messages"], thinking_enabled=True)

        # 6. Step N recovery -> Step N+1 sibling_disambiguation fires at since_last == 1,
        #    while back-to-back step_failed recovery still requires since_last >= 2
        sib_results = [
            LoopToolResult("bad args", kind="read", state="refused", error_code="invalid_arguments"),
            LoopToolResult("ok with sib", kind="read", state="completed"),
        ]
        replies_sib = [
            reply(call("probe")),  # step 1: fails -> step 2 gets recovery
            {**reply(call("probe")), "reasoning_content": "step2-recovery"},  # step 2: succeeds -> step 3 has since_last==1
            {**reply(call("finish", status="done", answer="ok5")), "reasoning_content": "step3-sib"},
        ]
        fx_sib, calls_sib = self._fixture(replies_sib, lambda *_a: sib_results.pop(0))
        def _sib_reason(_s, _p, t, *, taken):
            if taken == 3 and not t.get("_st_sib_reviewed"):
                t["_st_sib_reviewed"] = True
                return "sibling_disambiguation"
            return ""
        fx_sib._selective_thinking_step_reason = _sib_reason
        self.assertEqual(fx_sib.run("sib after recovery"), "ok5")
        self.assertEqual(
            [e[1]["reason"] for e in fx_sib.events if e[0] == "selective_thinking_enabled"],
            ["recovery", "sibling_disambiguation"],
        )
        self._assert_deepseek_protocol_compliant(self, calls_sib[2]["messages"], thinking_enabled=True)

        # Back-to-back step_failed stays suppressed at since_last == 1 (only step 2 gets recovery, not step 3)
        b2b_results = [
            LoopToolResult("bad 1", kind="read", state="refused", error_code="invalid_arguments"),
            LoopToolResult("bad 2", kind="read", state="refused", error_code="invalid_arguments"),
        ]
        replies_b2b = [
            reply(call("probe")),
            {**reply(call("probe")), "reasoning_content": "step2-rec"},
            reply(call("finish", status="done", answer="ok6")),
        ]
        fx_b2b, _calls_b2b = self._fixture(replies_b2b, lambda *_a: b2b_results.pop(0))
        self.assertEqual(fx_b2b.run("back-to-back fail"), "ok6")
        self.assertEqual(
            [e[1]["reason"] for e in fx_b2b.events if e[0] == "selective_thinking_enabled"],
            ["recovery"],
        )

    def test_non_recoverable_policy_write_and_format_rejections_do_not_trigger_recovery(self):
        # Non-recoverable policy/write/unavailable results + plain _finish_feedback format bounces stay OFF;
        # genuine page unverified and read refused (invalid_arguments) trigger recovery.
        non_rec_results = [
            LoopToolResult("deferred", kind="read", state="refused", error_code="hub_route_deferred"),
            LoopToolResult("no write", kind="write", state="refused", error_code="business_reference"),
            LoopToolResult("unavail", kind="read", state="unavailable", error_code="read_unavailable"),
            LoopToolResult("denied", kind="read", state="refused", error_code="permission_denied"),
        ]
        replies_nr = [
            reply(call("probe")),
            reply(call("probe")),
            reply(call("probe")),
            reply(call("probe")),
            reply(call("finish", status="done", answer="bad-order")),  # plain format bounce
            reply(call("finish", status="done", answer="ok-nr")),
        ]
        fx_nr, calls_nr = self._fixture(replies_nr, lambda *_a: non_rec_results.pop(0))
        bounces = {"n": 0}
        def _plain_bounce(_s, _turn, args):
            if bounces["n"] == 0 and args.get("answer") == "bad-order":
                bounces["n"] += 1
                return "请按默认顺序重排。"
            return ""
        fx_nr._finish_feedback = _plain_bounce
        self.assertEqual(fx_nr.run("policy test"), "ok-nr")
        self.assertEqual([e for e in fx_nr.events if e[0] == "selective_thinking_enabled"], [])
        self.assertTrue(all(c["options"] is None for c in calls_nr))

        # Genuine page unverified triggers recovery on next call
        replies_pg = [
            reply(call("probe")),
            {**reply(call("finish", status="done", answer="ok-pg")), "reasoning_content": "recover-page"},
        ]
        fx_pg, calls_pg = self._fixture(replies_pg, lambda *_a: LoopToolResult("miss", kind="page", state="unverified"))
        self.assertEqual(fx_pg.run("page test"), "ok-pg")
        self.assertEqual(
            [e[1]["reason"] for e in fx_pg.events if e[0] == "selective_thinking_enabled"],
            ["recovery"],
        )
        self._assert_deepseek_protocol_compliant(self, calls_pg[1]["messages"], thinking_enabled=True)

        # OFF -> ON (recovery) -> ON (pre_finish_review): step 2's reasoning_content is stripped when
        # step 3 inserts a fresh ephemeral wire anchor because step 1 was non-thinking after last_user_idx.
        replies_oo = [
            reply(call("probe")),  # step 1 (OFF, no reasoning_content)
            {**reply(call("probe")), "reasoning_content": "step2-recovery-thought"},  # step 2 (ON recovery)
            {**reply(call("finish", status="done", answer="ok-oo")), "reasoning_content": "step3-review-thought"},  # step 3 (ON pre_finish_review)
        ]
        oo_idx = {"n": 0}
        def _oo_handler(*_a):
            oo_idx["n"] += 1
            if oo_idx["n"] == 1:
                return LoopToolResult("bad args", kind="read", state="refused", error_code="invalid_arguments")
            fx_oo.turn["_st_pre_finish_review"] = True
            return LoopToolResult("ok", kind="read", state="completed")

        fx_oo, calls_oo = self._fixture(replies_oo, _oo_handler)
        self.assertEqual(fx_oo.run("off-on-on"), "ok-oo")
        self.assertEqual(
            [e[1]["reason"] for e in fx_oo.events if e[0] == "selective_thinking_enabled"],
            ["recovery", "pre_finish_review"],
        )
        self.assertEqual(calls_oo[2]["messages"][-1]["role"], "user")
        self._assert_deepseek_protocol_compliant(self, calls_oo[2]["messages"], thinking_enabled=True)
        self.assertEqual([m for m in fx_oo._messages if m.get("role") == "user"], [{"role": "user", "content": "check query"}])
