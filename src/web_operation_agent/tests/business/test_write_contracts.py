"""Consolidated business write contracts: approvals, effect projection, prefill choice, SQLite rate limit, and write semantics."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from web_operation_agent.business.approvals import ApprovalWatch
from web_operation_agent.business.control import ApprovalGrant
from web_operation_agent.business.runtime import BusinessMutationProposal
from web_operation_agent.schemas import SCHEMA_VERSIONS, PageObservation
from web_operation_agent.state.ledger import SessionLedger
import json
from dataclasses import replace
from web_operation_agent.business.effects import RequestedEffect, EffectProjection, canonical
from web_operation_agent.business.errors import (BusinessMutationIndeterminate, BusinessToolError,
                                                 BusinessToolRequestError)
from web_operation_agent.business.mutation import MemoryMutationJournal
from web_operation_agent.business.runtime import BusinessToolRuntime
from web_operation_agent.tests.support import business as fixture
from types import SimpleNamespace
from web_operation_agent.business.prefill_conversion import MutationPrefillOffer
from web_operation_agent.business.tools.contracts import BusinessMutationProposal
from web_operation_agent.business.write_service import BusinessWriteService
from web_operation_agent.schemas import PageObservation
from web_operation_agent.tests.support.business import _operation_context
import sqlite3
import threading
from web_operation_agent.business.write_admission import (
    SQLiteWriteRateLimit,
    WriteAdmission,
    WriteRateLimited,
)
from web_operation_agent.business.controlplane import ControlPlaneClient
from web_operation_agent.execution.grounding import (
    WRITE_MIXED,
    WRITE_NONE,
    WRITE_PERMITTED,
    WRITE_REFUSED,
)

# --- test_approvals.py ---

def _observation(url: str = "http://app.test/orders") -> PageObservation:
    return PageObservation(
        schema_version=SCHEMA_VERSIONS["PageObservation"],
        epoch=1,
        url=url,
        title="Orders",
        landmarks=["Orders"],
        elements=[],
        content="",
    )


def _proposal(nonce: str) -> BusinessMutationProposal:
    return BusinessMutationProposal(
        tool="update_order",
        args={"id": 1, "note": "updated"},
        effect="Update order",
        targets=("Order #1",),
        nonce=nonce,
    )


class ApprovalWatchTests(unittest.TestCase):
    def test_operation_consent_carries_across_turns_while_writes_stay_per_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = SessionLedger(Path(tmp) / "session.jsonl", "run-1")
            op_calls: list[str] = []
            write_calls: list[str] = []
            persisted: list[bool] = []

            def confirm_op(plan, *, context=None):
                op_calls.append(plan.action)
                return ApprovalGrant(
                    approval_id="op-1",
                    decision="approved",
                    plan_digest=plan.content_digest,
                    decided_at=1.0,
                )

            def approve_write(proposal, *, context=None, offer_prefill=False):
                write_calls.append(proposal.nonce)
                return ApprovalGrant(
                    approval_id=f"w-{len(write_calls)}",
                    decision="approved",
                    plan_digest=proposal.content_digest,
                    decided_at=1.0,
                )

            first_turn = ApprovalWatch(
                ledger=ledger,
                run_id="run-1",
                principal=None,
                session_id="s-1",
                turn_id="t-1",
                business_approval=approve_write,
                operation_confirmation=confirm_op,
                cancelled=lambda: False,
                initial_operation_granted=False,
                on_operation_granted=lambda: persisted.append(True),
            )
            obs = _observation()
            self.assertEqual(first_turn.confirm_operation(1, obs, action="click"), ("", ""))
            self.assertEqual(first_turn.confirm_operation(2, obs, action="fill"), ("", ""))
            self.assertEqual(op_calls, ["click"])
            self.assertEqual(persisted, [True])

            second_turn = ApprovalWatch(
                ledger=ledger,
                run_id="run-2",
                principal=None,
                session_id="s-1",
                turn_id="t-2",
                business_approval=approve_write,
                operation_confirmation=confirm_op,
                cancelled=lambda: False,
                initial_operation_granted=bool(persisted),
                on_operation_granted=lambda: persisted.append(True),
            )
            self.assertTrue(second_turn.operation_granted)
            self.assertEqual(second_turn.confirm_operation(1, obs, action="click"), ("", ""))
            self.assertEqual(op_calls, ["click"])

            # Every business write approval still asks per write.
            p1 = _proposal("1" * 32)
            p2 = _proposal("2" * 32)
            self.assertTrue(second_turn.approve_mutation(
                p1, step=2, tool=p1.tool, context=None, identity={}).approved)
            self.assertTrue(second_turn.approve_mutation(
                p2, step=3, tool=p2.tool, context=None, identity={}).approved)
            self.assertEqual(write_calls, ["1" * 32, "2" * 32])

            # invalidate_operation still revokes page operation consent within the turn.
            second_turn.invalidate_operation()
            self.assertFalse(second_turn.operation_granted)
            self.assertEqual(second_turn.confirm_operation(4, obs, action="click"), ("", ""))
            self.assertEqual(op_calls, ["click", "click"])


if __name__ == "__main__":
    unittest.main()

# --- test_effect_projection.py ---

class EffectProjectionTests(unittest.TestCase):
    def test_incomplete_acknowledgement_is_journaled_once_and_cannot_be_replayed(self):
        class Executor(fixture._MutationExecutor):
            @staticmethod
            def prepare_mutation(name, args, **kwargs):
                spec = fixture._MutationExecutor.prepare_mutation(name, args, **kwargs)
                effect = RequestedEffect("companies", "create", values_json=canonical(spec.args))
                return replace(spec, effect_projection=EffectProjection(effect,
                    required_receipts=("record", "related_record")))
            def execute_mutation(self, name, args, **kwargs):
                result = super().execute_mutation(name, args, **kwargs)
                return replace(result, content={**result.content, "record_id": "2", "verified": True,
                    "effects": [{"effect": "record", "verified": True, "id": "2"}]})
        journal, executor = MemoryMutationJournal(), Executor()
        runtime = BusinessToolRuntime(executor, mutation_journal=journal)
        proposal = runtime.prepare_mutation("create_company", {"name": "Synthetic Harbor"})
        projection = proposal.effect_projection
        forged = replace(proposal, effect_projection=replace(projection, required_receipts=("record",)))
        self.assertNotEqual(proposal.content_digest, forged.content_digest)
        with self.assertRaises(BusinessToolError):
            runtime.execute_mutation(forged, proposal.content_digest)
        self.assertEqual(executor.executions, 0)
        with self.assertRaises(BusinessMutationIndeterminate):
            runtime.execute_mutation(proposal, proposal.content_digest)
        entry = journal.get(proposal.content_digest)
        self.assertEqual(entry.state, "indeterminate")
        self.assertEqual(json.loads(entry.reconciliation_json)["record_id"], "2")
        with self.assertRaises(BusinessToolError):
            runtime.execute_mutation(proposal, proposal.content_digest)
        self.assertEqual(executor.executions, 1)


    def test_prepared_effect_preservation_and_all_receipts_are_required(self):
        requested = RequestedEffect("contacts", "update", "contacts", "Harbor", canonical({"remark": ""}), ("email",))
        projection = EffectProjection(replace(requested, preserve=()), preserved_json=canonical({"email": "h@example.test"}),
            required_receipts=("record", "unrelated_field_preservation"))
        projection.require(requested)
        with self.assertRaises(BusinessToolRequestError):
            replace(projection, preserved_json="{}").require(requested)
        all_others = replace(requested, preserve=("*",))
        with self.assertRaises(BusinessToolRequestError):
            projection.require(all_others)
        replace(projection, preserves_unmentioned=True).require(all_others)
        with self.assertRaises(BusinessToolRequestError):
            projection.require(replace(requested, values_json=canonical({"remark": "extra"})))
        partial = {"verified": True, "record_id": "7", "effects": [{"effect": "record", "verified": True}]}
        with self.assertRaises(BusinessMutationIndeterminate) as caught:
            projection.require_receipt(partial)
        self.assertEqual(caught.exception.reconciliation["record_id"], "7")
        projection.require_receipt({**partial, "effects": [*partial["effects"],
            {"effect": "unrelated_field_preservation", "verified": True}]})


if __name__ == "__main__":
    unittest.main()

# --- test_mutation_prefill_choice.py ---

class _Runtime:
    def __init__(self, proposal):
        self.proposal = proposal
        self.dispatched = 0

    def prepare_mutation(self, *args, **kwargs):
        return self.proposal

    def execute_mutation(self, *args, **kwargs):
        self.dispatched += 1
        raise AssertionError("the form choice must not dispatch a write")


class _PrefillPort:
    required_scope = "test.read"

    def __init__(self, *, offered=True, wrong_digest=False):
        self.offered, self.wrong_digest = offered, wrong_digest

    def offer(self, proposal, *, context, observation):
        if not self.offered:
            return None
        return MutationPrefillOffer(
            "0" * 64 if self.wrong_digest else proposal.content_digest,
            context.binding_digest, "company:new", (("name", proposal.args["name"]),))

    def handoff(self, offer, proposal, *, context):
        raise AssertionError("approval settlement does not enter a form")


class PrefillChoiceTests(unittest.TestCase):
    def _run(self, *, offered=True, digest=True, binding=True, wrong_offer=False):
        context = _operation_context()
        proposal = BusinessMutationProposal(
            "create_company", {"name": "Synthetic Acme"}, "Create company",
            ("Synthetic Acme",), "1" * 32,
            operation_context_digest=context.binding_digest)
        seen = []

        def decide(current, *, context, offer_prefill=False):
            seen.append(offer_prefill)
            return SimpleNamespace(
                decision="prefill", approval_id="choice-1",
                plan_digest=current.content_digest if digest else "0" * 64,
                operation_context_digest=context.binding_digest if binding else "0" * 64)

        with tempfile.TemporaryDirectory() as directory:
            ledger = SessionLedger(Path(directory) / "run.jsonl", "prefill-choice")
            approvals = ApprovalWatch(
                ledger=ledger, run_id="prefill-choice", principal=context.principal,
                session_id=context.session_id, turn_id=context.turn_id,
                business_approval=decide, cancelled=lambda: False)
            approvals.start_turn(context.expires_at - 1)
            runtime = _Runtime(proposal)
            outcome = BusinessWriteService(runtime, approvals).run(
                proposal.tool, {"name": "Synthetic Acme"}, step=1,
                context=context, prefill_port=_PrefillPort(
                    offered=offered, wrong_digest=wrong_offer),
                prefill_observation=PageObservation(1, 1, "https://synthetic.test/companies",
                                                   "Companies", [], [], "Companies"))
            return outcome, runtime.dispatched, seen, ledger.events, approvals.business_counts

    def test_exact_offered_choice_is_distinct_and_never_dispatches(self):
        outcome, dispatched, seen, events, counts = self._run()
        self.assertEqual((outcome.state, outcome.reason, outcome.asked),
                         ("prefill_selected", "prefill_selected", True))
        self.assertEqual(outcome.prefill_offer.fields, (("name", "Synthetic Acme"),))
        self.assertEqual((dispatched, seen), (0, [True]))
        self.assertEqual(counts["mutation_execution_started"], 0)
        self.assertEqual(counts["approval_denied"], 0)
        self.assertEqual(len([e for e in events if e["event"] == "business_mutation_prefill_selected"]), 1)
        self.assertFalse(any(e["event"] == "business_mutation_result" for e in events))

    def test_unoffered_or_mismatched_choice_fails_closed(self):
        for options in ({"offered": False}, {"digest": False}, {"binding": False}):
            with self.subTest(options):
                outcome, dispatched, _, events, _ = self._run(**options)
                self.assertEqual((outcome.state, outcome.reason, dispatched),
                                 ("not_approved", "approval_failed", 0))
                self.assertFalse(any(e["event"] == "business_mutation_prefill_selected"
                                     for e in events))

    def test_wrong_offer_fails_before_approval(self):
        outcome, dispatched, seen, _, _ = self._run(wrong_offer=True)
        self.assertEqual((outcome.state, outcome.asked, dispatched, seen),
                         ("refused", False, 0, []))


if __name__ == "__main__":
    unittest.main()

# --- test_write_admission_sqlite.py ---

def _ctx(tenant: str, actor: str, workspace: str = "default"):
    return SimpleNamespace(
        principal=SimpleNamespace(tenant_id=tenant, workspace_id=workspace, actor_id=actor)
    )


class SQLiteWriteRateLimitTests(unittest.TestCase):
    def test_persists_across_restarts_and_expires_after_window(self):
        now = [1_700_000_000.0]
        clock = lambda: now[0]
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "write-rate.sqlite3"
            limiter1 = SQLiteWriteRateLimit(2, path=db_path, window_s=60, clock=clock)
            admission1 = WriteAdmission(rate=limiter1)

            alice = _ctx("t1", "alice")
            bob = _ctx("t1", "bob")
            admission1.admit(alice)
            admission1.record(alice)
            now[0] += 10.0
            admission1.admit(alice)
            admission1.record(alice)

            # Simulate process restart with brand new SQLiteWriteRateLimit instance
            limiter2 = SQLiteWriteRateLimit(2, path=db_path, window_s=60, clock=clock)
            admission2 = WriteAdmission(rate=limiter2)

            with self.assertRaises(WriteRateLimited):
                admission2.admit(alice)

            # Other actor is unaffected
            admission2.admit(bob)
            admission2.record(bob)

            # First write expires after 60s
            now[0] += 51.0
            admission2.admit(alice)
            admission2.record(alice)
            with self.assertRaises(WriteRateLimited):
                admission2.admit(alice)

            # Confirm WAL journal mode
            con = sqlite3.connect(db_path)
            try:
                mode = con.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(str(mode).lower(), "wal")
            finally:
                con.close()

    def test_concurrent_records_are_thread_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "concurrent.sqlite3"
            limiter = SQLiteWriteRateLimit(100, path=db_path, window_s=3600)
            actor = _ctx("t1", "worker")
            errors: list[BaseException] = []

            def worker():
                try:
                    for _ in range(10):
                        limiter.admit(actor)
                        limiter.record(actor)
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)

            self.assertEqual(errors, [])
            # Reload with limit=40 -> must now be at capacity
            reloaded = SQLiteWriteRateLimit(40, path=db_path, window_s=3600)
            with self.assertRaises(WriteRateLimited):
                reloaded.admit(actor)


if __name__ == "__main__":
    unittest.main()

# --- test_write_semantics.py ---

PERMIT = {
    "event": "permit_consumed",
    "method": "POST",
    "webapp": "ordermgr",
    "uri": "addShippingAddress",
    "permit_id": "p-1",
}
REFUSAL = {
    "event": "write_blocked",
    "method": "POST",
    "webapp": "ordermgr",
    "uri": "updateOrderContactMech",
}
ALLOWED = {
    "event": "read_allowed",
    "method": "GET",
    "webapp": "ordermgr",
    "uri": "main",
}


class OneWindowOneMeaning(unittest.TestCase):
    """`outcome_of` classifies a window of control decisions."""

    def test_a_permit_alone_is_permitted(self):
        self.assertEqual(ControlPlaneClient.outcome_of([PERMIT])["state"], WRITE_PERMITTED)

    def test_a_refusal_alone_is_refused(self):
        self.assertEqual(ControlPlaneClient.outcome_of([REFUSAL])["state"], WRITE_REFUSED)

    def test_nothing_relevant_is_none(self):
        self.assertEqual(ControlPlaneClient.outcome_of([ALLOWED])["state"], WRITE_NONE)

    def test_mixed_permit_and_refusal(self):
        """A permit and refusal together mean a partial or uncertain change, not success."""
        out = ControlPlaneClient.outcome_of([PERMIT, REFUSAL])
        self.assertEqual(out["state"], WRITE_MIXED)
        self.assertEqual((out["permitted"], out["refused"]), (1, 1))

    def test_every_decision_keeps_its_own_identity(self):
        """No collapsing: the report must be able to name what was allowed and what was not."""
        out = ControlPlaneClient.outcome_of([PERMIT, REFUSAL])
        self.assertEqual(out["permitted_requests"], ["ordermgr/addShippingAddress"])
        self.assertEqual(out["refused_requests"], ["ordermgr/updateOrderContactMech"])

    def test_two_permits_in_one_window_are_both_kept(self):
        other = dict(PERMIT, uri="createPostalAddress")
        out = ControlPlaneClient.outcome_of([PERMIT, other])
        self.assertEqual(out["permitted"], 2)
        self.assertEqual(len(out["permitted_requests"]), 2)


if __name__ == "__main__":
    unittest.main()
