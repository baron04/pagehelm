"""A model-driven turn's registered write operations over a synthetic application; no model, no browser."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from web_operation_agent.business.approvals import ApprovalWatch
from web_operation_agent.business.effects import EffectProjection, RequestedEffect, canonical
from web_operation_agent.business.errors import (BusinessMutationIndeterminate,
                                                 BusinessMutationRefusedError,
                                                 BusinessToolPermissionError,
                                                 BusinessToolReferenceError)
from web_operation_agent.business.operation_spec import OperationRegistry, OperationSpec
from web_operation_agent.business.runtime import BusinessToolRuntime
from web_operation_agent.business.tools.contracts import (BusinessMutationSpec, BusinessToolResult,
                                                          ToolOperation)
from web_operation_agent.business.tools.registry import ToolDefinition, ToolRegistry
from web_operation_agent.composition.business_operations import RegisteredOperations
from web_operation_agent.goal.skill_writes import SkillWrites
from web_operation_agent.schemas.approval_details import ApprovalDetail
from web_operation_agent.state.identity import PrincipalContext
from web_operation_agent.state.ledger import SessionLedger

REQUEST = "Revise Cedar: the body becomes Reviewed in May."


class Notes:
    """Named notes whose body one operation revises; also that operation's effect contract."""

    def __init__(self):
        self.records = {"Cedar": "draft", "Birch": "draft"}
        self.prepared, self.dispatched = [], []
        self.prepare_error = self.dispatch_error = None
        self.drift = ""

    def project_inputs(self, inputs):
        return RequestedEffect("note", "update", "note", inputs["target"],
                               canonical({"body": inputs["body"]}))

    def prepare(self, args, *, context=None):
        self.prepared.append(dict(args))
        if self.prepare_error is not None:
            raise self.prepare_error
        if args["target"] not in self.records:
            raise BusinessToolReferenceError("note is missing or ambiguous", entity="note",
                                             choices=tuple(sorted(self.records)))
        change = self.project_inputs({**args, "body": args["body"] + self.drift})
        return BusinessMutationSpec(
            dict(args), "Revise note", (args["target"],),
            details=(ApprovalDetail("change", "body", f"{self.records[args['target']]} → {args['body']}"),),
            effect_projection=EffectProjection(change, required_receipts=("record",)))

    def dispatch(self, args, *, context=None):
        self.dispatched.append(dict(args))
        if self.dispatch_error is not None:
            raise self.dispatch_error
        self.records[args["target"]] = args["body"]
        return BusinessToolResult(
            {"verified": True, "entity": "note", "record_id": args["target"],
             "reference": args["target"], "effects": [{"effect": "record", "verified": True}]},
            {"verified": True})


class Person:
    """Answers each approval as scripted and keeps what was shown."""

    def __init__(self, decision="approved"):
        self.decision, self.shown = decision, []

    def __call__(self, proposal, *, context=None):
        self.shown.append(proposal)
        return NS(decision=self.decision, plan_digest=proposal.content_digest,
                  operation_context_digest=context.binding_digest, approval_id=f"a{len(self.shown)}")


class SkillWritesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.notes, self.person, self.invalidated = Notes(), Person(), []
        defn = ToolDefinition("revise_note", "Revise the body of one existing note", json.dumps({
            "type": "object", "properties": {"target": {"type": "string", "minLength": 1},
                                             "body": {"type": "string", "maxLength": 2000}},
            "required": ["target", "body"], "additionalProperties": False}),
            "write", "notes.write", ToolOperation("note", "update"), self.notes,
            reference_inputs=("target",), literal_inputs=("body",), effect_contract=self.notes)
        tools = ToolRegistry((defn,))
        self.spec = OperationSpec(
            name="revise_note",
            entity="note",
            label="Revise an existing note",
            kind="typed_update",
            mode="propose_operation",
            required=("target", "body"),
            definition=defn,
        )
        op_registry = OperationRegistry((self.spec,))
        runtime = BusinessToolRuntime.from_registry(
            tools, application_id="notes", operation_registry=op_registry
        )
        self.application = NS(business_tools=runtime, ports=NS(
            operations=RegisteredOperations(
                tools, self.invalidated.append, operation_registry=op_registry
            )))

    def writes(self, *, scopes=("notes.write",), enabled=True):
        now = int(time.time() * 1000)
        principal = PrincipalContext(1, "notes", "1", "7", "9", "synthetic", now - 1000, now + 60000, scopes)
        self.ledger = SessionLedger(Path(self.tmp.name) / "audit.jsonl", "run")
        approvals = ApprovalWatch(ledger=self.ledger, run_id="run", principal=principal,
                                  session_id="session", turn_id="turn",
                                  business_approval=self.person if enabled else None,
                                  cancelled=lambda: False, approval_hold_s=30)
        approvals.start_turn(now + 30000)
        return SkillWrites(self.application, approvals)

    def events(self):
        return [event["event"] for event in self.ledger.events]

    def propose(self, writes, body="Reviewed in May", target="Cedar", step=1):
        return writes.propose("revise_note", {"target": target, "body": body}, step=step, texts=(REQUEST,))

    def test_preparation_can_reach_real_approval_but_cannot_dispatch_at_either_boundary(self):
        from web_operation_agent.business.errors import BusinessToolRequestError
        original = self.application.ports.operations
        tools = ToolRegistry(original.tools.definitions, mutation_dispatch_enabled=False)
        runtime = BusinessToolRuntime.from_registry(
            tools, application_id="notes",
            operation_registry=original.operation_registry,
            mutation_dispatch_enabled=False,
        )
        self.application.business_tools = runtime
        self.application.ports.operations = RegisteredOperations(
            tools, self.invalidated.append, operation_registry=original.operation_registry
        )
        writes = self.writes()
        outcome = self.propose(writes)
        self.assertEqual(outcome.state, "refused")
        self.assertEqual(len(self.person.shown), 1)
        self.assertTrue(self.notes.prepared)
        self.assertEqual(self.notes.dispatched, [])
        with self.assertRaises(BusinessToolRequestError):
            tools.execute_mutation("revise_note", {"target": "Cedar", "body": "bypass"})
        self.assertEqual(self.notes.dispatched, [])
        self.assertEqual(self.notes.records["Cedar"], "draft")

    def test_actor_scopes_and_enablement_bound_available_operations(self):
        self.assertEqual([d.name for d in self.writes().available_definitions()], ["revise_note"])
        self.assertEqual(self.writes(scopes=("notes.read",)).available_definitions(), ())
        self.assertIsNone(self.writes(scopes=("notes.read",)).operation_registry())
        self.assertEqual(self.writes(enabled=False).available_definitions(), ())
        outcome = self.propose(self.writes(scopes=("notes.read",)))
        self.assertEqual((outcome.state, outcome.asked), ("refused", False))
        self.assertEqual((self.notes.prepared, self.person.shown), ([], []))

    def test_an_approved_proposal_is_dispatched_once_and_its_result_is_the_application_s(self):
        writes = self.writes()
        outcome = self.propose(writes, step=1)
        self.assertEqual((outcome.state, outcome.asked, outcome.reason), ("completed", True, ""))
        self.assertEqual(outcome.result.content["reference"], "Cedar")
        self.assertEqual(self.notes.records["Cedar"], "Reviewed in May")
        self.assertEqual(len(self.person.shown), 1)
        self.assertEqual(self.person.shown[0].details[0].text, "draft → Reviewed in May")
        self.assertEqual(self.person.shown[0].operation_spec_digest, self.spec.spec_sha256)
        self.assertEqual(self.invalidated, [frozenset({"note"})])
        self.assertEqual(self.events(), [
            "operation_spec_proposed", "skill_effect_bound", "business_mutation_proposed",
            "business_mutation_execution_started", "business_mutation_result"])
        # The same proposal again in this turn asks nobody and writes nothing.
        again = self.propose(writes, step=2)
        self.assertEqual((again.state, again.asked), ("repeated", False))
        self.assertEqual((len(self.person.shown), len(self.notes.dispatched)), (1, 1))

    def test_each_further_write_needs_its_own_approval(self):
        writes = self.writes()
        self.propose(writes, step=1)
        outcome = writes.propose("revise_note", {"target": "Birch", "body": "Reviewed in May"},
                                 step=2, texts=(REQUEST,))
        self.assertEqual(outcome.state, "completed")
        self.assertEqual(len(self.person.shown), 2)
        self.assertNotEqual(self.person.shown[0].content_digest, self.person.shown[1].content_digest)

    def test_text_the_person_did_not_supply_is_refused_before_preparation(self):
        writes = self.writes()
        for body in ("Reviewed in June", "reviewed in may", "Review"):
            with self.subTest(body=body):
                outcome = self.propose(writes, body=body)
                self.assertEqual((outcome.state, outcome.asked), ("refused", False))
        self.assertEqual((self.notes.prepared, self.person.shown), ([], []))
        self.assertIn("skill_operation_refused", self.events())

    def test_inputs_outside_the_installed_schema_are_refused_before_preparation(self):
        writes = self.writes()
        for inputs in ({"target": "Cedar"}, {"target": "Cedar", "body": "Reviewed in May", "id": 7}, "Cedar"):
            with self.subTest(inputs=inputs):
                outcome = writes.propose("revise_note", inputs, step=1, texts=(REQUEST,))
                self.assertEqual((outcome.state, outcome.asked), ("refused", False))
        self.assertEqual(self.notes.prepared, [])

    def test_a_prepared_effect_that_is_not_the_proposed_one_never_reaches_the_person(self):
        writes = self.writes()
        self.notes.drift = " and more"
        outcome = self.propose(writes)
        self.assertEqual((outcome.state, outcome.asked, outcome.reason), ("refused", False, "agent_refused"))
        self.assertEqual((self.person.shown, self.notes.dispatched), ([], []))

    def test_an_unresolved_target_returns_its_candidates_and_asks_nobody(self):
        writes = self.writes()
        outcome = self.propose(writes, target="Ced")
        self.assertEqual((outcome.state, outcome.asked), ("reference", False))
        self.assertEqual(outcome.error.choices, ("Birch", "Cedar"))
        self.assertEqual((self.person.shown, self.notes.dispatched), ([], []))

    def test_a_declined_proposal_is_not_dispatched(self):
        self.person.decision = "denied"
        writes = self.writes()
        outcome = self.propose(writes)
        self.assertEqual((outcome.state, outcome.asked, outcome.reason),
                         ("not_approved", True, "approval_denied"))
        self.assertEqual(self.notes.dispatched, [])
        self.assertEqual(self.notes.records["Cedar"], "draft")

    def test_an_uncertain_write_is_recorded_and_never_sent_again(self):
        writes = self.writes()
        self.notes.dispatch_error = BusinessMutationIndeterminate("acknowledged; readback failed",
                                                                  phase="postcondition")
        outcome = self.propose(writes)
        self.assertEqual((outcome.state, outcome.reason), ("indeterminate", "indeterminate_write"))
        self.assertEqual(len(self.notes.dispatched), 1)
        self.assertEqual(writes.approvals.business_result()["mutation_indeterminate"], 1)
        self.assertIn("business_mutation_indeterminate", self.events())
        # The unresolved key blocks the same write for as long as it is unsettled.
        self.notes.dispatch_error = None
        blocked = self.propose(writes, step=2)
        self.assertEqual((blocked.state, blocked.reason), ("refused", "business_mutation_blocked"))
        self.assertEqual(len(self.notes.dispatched), 1)

    def test_the_actor_s_refusal_and_a_change_after_approval_end_the_proposal(self):
        writes = self.writes()
        self.notes.prepare_error = BusinessToolPermissionError("the actor may not revise this note")
        denied = self.propose(writes)
        self.assertEqual((denied.state, denied.reason, denied.asked),
                         ("permission_denied", "permission_denied", False))
        self.notes.prepare_error = None
        self.notes.dispatch_error = BusinessMutationRefusedError("the note changed after approval",
                                                                 reason="precondition_changed")
        changed = self.propose(writes, step=2)
        self.assertEqual((changed.state, changed.reason, changed.asked),
                         ("refused", "business_mutation_refused", True))
        self.assertEqual(self.notes.records["Cedar"], "draft")

    def test_append_on_update_preserves_target_record_text_and_blocks_overwrite_or_cross_record_leak(self):
        original_prepare = self.notes.prepare

        def prepare_with_before(args, *, context=None):
            spec = original_prepare(args, context=context)
            from dataclasses import replace
            before = {"body": self.notes.records[args["target"]]}
            proj = replace(spec.effect_projection, before_json=canonical(before))
            return replace(spec, effect_projection=proj)

        self.notes.records["Cedar"] = "主结算户"
        self.notes.records["Birch"] = "备用金户"
        self.notes.prepare = prepare_with_before
        writes = self.writes()
        prompt = "在 Cedar 的备注里追加：限额五万"

        # 1. Destructive overwrite ("限额五万" drops "主结算户") is refused before asking
        overwritten = writes.propose("revise_note", {"target": "Cedar", "body": "限额五万"},
                                     step=1, texts=(prompt,))
        self.assertEqual((overwritten.state, overwritten.asked), ("refused", False))
        self.assertEqual(self.person.shown, [])

        # 2. Cross-record prefix leak ("备用金户；限额五万" on Cedar) is refused before asking
        cross = writes.propose(
            "revise_note", {"target": "Cedar", "body": "备用金户；限额五万"},
            step=2, texts=(prompt,), existing_values={"body": ("主结算户", "备用金户")},
        )
        self.assertEqual((cross.state, cross.asked), ("refused", False))
        self.assertEqual(self.person.shown, [])

        # 3. Preserving Cedar's own current text + user addition succeeds
        ok = writes.propose(
            "revise_note", {"target": "Cedar", "body": "主结算户；限额五万"},
            step=3, texts=(prompt,), existing_values={"body": ("主结算户", "备用金户")},
        )
        self.assertEqual((ok.state, ok.asked), ("completed", True))
        self.assertEqual(self.notes.records["Cedar"], "主结算户；限额五万")


if __name__ == "__main__":
    unittest.main()
