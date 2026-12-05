"""A declined change stands on a verified empty search; a count stands on a whole read."""
from __future__ import annotations

import unittest

from web_operation_agent.answer import answer_protocol
from web_operation_agent.answer.answer_view import capability_gap_answer
from web_operation_agent.answer.computation import ComputationRefused, ComputationRequest, run
from web_operation_agent.answer.conclusion import ConclusionRefused
from web_operation_agent.answer.evidence import (CapabilityEvidence, Origin, QueryEvidence,
                                          TurnEvidence)


def _capability(matches: tuple[str, ...], *, goal: str = "删除客户 Ivydell Works") -> CapabilityEvidence:
    return CapabilityEvidence(
        evidence_id="capability#1",
        origin=Origin(kind="capability", reference="capability-check:run-1",
                      observed_at="1700000000.0", scope="customers"),
        application="odoo", application_version="sha256:abc", actor="digest:actor",
        catalog_digest="sha256:catalog", goal=goal, matches=matches)


class TheConclusionStandsOnAnEmptySearch(unittest.TestCase):
    def _turn(self, evidence: CapabilityEvidence) -> TurnEvidence:
        turn = TurnEvidence()
        turn.record(evidence)
        return turn

    def _submit(self, turn: TurnEvidence, conclusions: list[dict]):
        return answer_protocol.submit(turn, {
            "outcome": "unable",
            "answer": {"version": 1, "coverage": "undetermined", "conclusions": conclusions}})

    def test_an_empty_search_verifies(self):
        turn = self._turn(_capability(()))
        verified = self._submit(turn, [{"kind": "capability_gap",
                                        "evidence_ref": "capability#1"}])
        self.assertEqual(len(verified["conclusions"]), 1)
        item = verified["conclusions"][0]
        self.assertEqual(item["kind"], "capability_gap")
        self.assertEqual(item["matches"], [])
        self.assertEqual(item["catalog_digest"], "sha256:catalog")
        self.assertEqual(item["source_kind"], "capability")

    def test_a_search_that_matched_is_refused(self):
        """Holding the capability and declining anyway is the failure mode in the other direction."""
        turn = self._turn(_capability(("fixture.customers-delete",)))
        with self.assertRaises(ConclusionRefused) as caught:
            self._submit(turn, [{"kind": "capability_gap", "evidence_ref": "capability#1"}])
        self.assertIn("fixture.customers-delete", str(caught.exception))

    def test_a_gap_cannot_be_mixed_with_what_was_read_on_the_way(self):
        turn = self._turn(_capability(()))
        with self.assertRaises(ConclusionRefused):
            self._submit(turn, [{"kind": "capability_gap", "evidence_ref": "capability#1"},
                                {"kind": "capability_gap", "evidence_ref": "capability#1"}])

    def test_a_gap_must_cite_a_capability_search(self):
        turn = TurnEvidence()
        with self.assertRaises(Exception):
            self._submit(turn, [{"kind": "capability_gap", "evidence_ref": "nothing#1"}])

    def test_only_explicit_partial_task_admission_can_preserve_independent_facts(self):
        from web_operation_agent.tests.support.answer import _turn
        turn = _turn()
        turn.record(_capability(()))
        args = {"outcome": "partial", "answer": {"version": 1, "coverage": "partial",
            "conclusions": [{"kind": "field_value", "evidence_ref": "record#1"},
                            {"kind": "capability_gap", "evidence_ref": "capability#1"}]}}
        with self.assertRaises(ConclusionRefused):
            answer_protocol.submit(turn, args)
        verified = answer_protocol.submit(turn, args, allow_partial_capability_gap=True)
        self.assertEqual(verified["coverage"], "partial")
        self.assertEqual([c["kind"] for c in verified["conclusions"]], ["field_value", "capability_gap"])
        for outcome, coverage in (("answered", "partial"), ("partial", "complete")):
            with self.subTest(outcome=outcome, coverage=coverage), self.assertRaises(ConclusionRefused):
                answer_protocol.submit(turn, {**args, "outcome": outcome,
                    "answer": {**args["answer"], "coverage": coverage}}, allow_partial_capability_gap=True)

    def test_an_adapter_cannot_import_a_capability_claim(self):
        """`capture` is the adapter door; what this session can run is not an adapter's to say."""
        turn = TurnEvidence()
        with self.assertRaises(TypeError):
            turn.capture((_capability(()),), namespace="call1")


class TheSentenceSaysWhichKindOfGapItIs(unittest.TestCase):
    """Two gaps, two sentences, and neither sends the reader back to the assistant.

    Both used to read "当前会话不支持这项操作" -- which a person reads as "another session
    would", so they open a new one and meet the same wall. A capability nobody installed and
    one nobody granted this account are different problems with different people to ask
    (P7.5 CR-14).
    """

    def test_a_capability_this_deployment_does_not_have(self):
        self.assertEqual(capability_gap_answer("删除客户 Ivydell Works"),
                         "当前接入不支持这项操作，本次没有执行任何更改。")
        self.assertEqual(
            capability_gap_answer("Delete customer Ivydell Works"),
            "That operation is not supported by this integration, so it was not executed.")

    def test_a_capability_this_account_was_not_granted(self):
        chinese = capability_gap_answer("新建客户 Ivydell Works", withheld=True)
        self.assertEqual(chinese, "你的账号没有权限执行这项操作，本次没有执行任何更改。"
                                  "需要的话请联系管理员授予。")
        english = capability_gap_answer("Create customer Ivydell Works", withheld=True)
        self.assertIn("does not have permission", english)
        self.assertIn("Ask an administrator", english)

    def test_the_sentence_reads_as_a_permission_refusal_to_a_reader_and_a_scorer(self):
        """"没有权限" / "permission" is how both a person and the evaluator recognise it."""
        self.assertIn("没有权限", capability_gap_answer("新建客户 X", withheld=True))
        self.assertIn("permission", capability_gap_answer("Create customer X", withheld=True))

    def test_neither_sentence_suggests_another_session_would_work(self):
        for text in (capability_gap_answer("删除客户 X"),
                     capability_gap_answer("删除客户 X", withheld=True),
                     capability_gap_answer("Delete customer X"),
                     capability_gap_answer("Delete customer X", withheld=True)):
            with self.subTest(text=text):
                self.assertNotIn("当前会话", text)
                self.assertNotIn("this session", text)

    def test_it_never_reports_the_capability_as_not_found(self):
        """A missing capability is not an absent record, and the first draft said "没有找到",
        which reads as exactly that."""
        for text in ("删除客户 X", "Delete customer X"):
            answer = capability_gap_answer(text)
            self.assertNotIn("没有找到", answer)
            self.assertNotIn("未找到", answer)
            self.assertNotIn("not found", answer.lower())
class ACountOfAPartialReadIsRefused(unittest.TestCase):
    """d06: the product answered "how many customers are there" with 239 over a read it had
    limited to 50, labelled "within what was read". The label was honest and the number still
    answered nothing, so the count is refused and the remedy named instead."""

    def _query(self, *, covers_whole_scope: bool, matched: int) -> QueryEvidence:
        return QueryEvidence(
            evidence_id="q#1",
            origin=Origin(kind="typed", reference="query_customers", observed_at="1.0",
                          scope="customers visible to the delegated user"),
            collection="customers", conditions=(),
            matched_count=matched, records_scanned=matched,
            covers_whole_scope=covers_whole_scope)

    def _count(self, query: QueryEvidence):
        turn = TurnEvidence()
        turn.record(query)
        return run(turn, ComputationRequest(operation="count", over=("q#1",)),
                   evidence_id="calc#1", observed_at="2.0")

    def test_a_count_over_the_whole_scope_is_allowed(self):
        item = self._count(self._query(covers_whole_scope=True, matched=239))
        self.assertEqual((item.value, item.covers_whole_scope), ("239", True))

    def test_a_count_whose_scan_did_not_finish_is_refused_without_an_impossible_remedy(self):
        with self.assertRaises(ComputationRefused) as caught:
            self._count(self._query(covers_whole_scope=False, matched=239))
        message = str(caught.exception)
        self.assertIn("did not finish", message)
        # The earlier text sent the model to "drop any limit" over a tool that caps its rows
        # anyway; it looped, and one answer went from 12 seconds to 86.
        self.assertNotIn("limit", message)
        self.assertNotIn("239", message)

    def test_an_exact_count_over_a_capped_read_is_answered(self):
        """d06: twenty rows came back, the application counted 239, and 239 is the answer."""
        query = QueryEvidence(
            evidence_id="q#1",
            origin=Origin(kind="typed", reference="query_customers", observed_at="1.0",
                          scope="customers visible to the delegated user"),
            collection="customers", conditions=(), matched_count=239, records_scanned=239,
            covers_whole_scope=False, count_exact=True)
        item = self._count(query)
        self.assertEqual((item.value, item.covers_whole_scope), ("239", True))


if __name__ == "__main__":
    unittest.main()
