"""ModelDrivenTurnExecutor proposes registered operations over the real REST chain."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from testapps.contacts.adapter import (
    ContactsModelGoalPort, MinimalContactsAdapter, contacts_profile,
)
from testapps.contacts.app import MinimalContactsApplication, DEMO_API_TOKEN, DEMO_SESSION_COOKIE, DEMO_ACTORS
from web_operation_agent.business.control import ReadOnlyControl
from web_operation_agent.business.mutation import MemoryMutationJournal
from web_operation_agent.composition import bind_application
from web_operation_agent.execution import harness
from web_operation_agent.execution.events import TurnEvents
from web_operation_agent.execution.model_loop import ModelDrivenTurnExecutor
from web_operation_agent.execution.product import AgentTurnConfig
from web_operation_agent.tests.execution.product_support import _Channel, _RemoteBrowser
from web_operation_agent.tests.support.business import _Chat


class AgentSkillWriteTests(unittest.TestCase):
    def test_agent_operation_creation_uses_same_rest_chain(self):
        with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1,localhost"}), tempfile.TemporaryDirectory() as tmp:
            application = MinimalContactsApplication().start()
            try:
                adapter = MinimalContactsAdapter(application.origin, api_token=DEMO_API_TOKEN,
                    allow_mutations=True, mutation_journal=MemoryMutationJournal(), standard_skills=True)
                bound = bind_application(adapter)
                observed = TurnEvents()
                principal = adapter.identity.bind(adapter.identity.page_identity(
                    f"{DEMO_SESSION_COOKIE}={DEMO_ACTORS[0].session}"), delegation_id="skill-agent-proof")
                channel = _Channel(page_url=application.origin + "/contacts", principal=principal)
                chat = _Chat([
                    ("propose_operation", {"operation": "create_contact",
                        "inputs": {"name": "Synthetic Ocean", "email": "ocean@example.test"}}),
                    ("finish", {"status": "done", "answer": "Created and verified Synthetic Ocean."}),
                ])
                goal_port = ContactsModelGoalPort(adapter)
                executor = ModelDrivenTurnExecutor(
                    channel=channel,
                    config=AgentTurnConfig(supported_scope="Create contacts",
                        ledger_path=Path(tmp) / "audit.jsonl", require_identity=True, deployment_profile="test",
                        allow_business_mutations=True),
                    application=bound, chat=chat, control=ReadOnlyControl(),
                    run_id_factory=lambda m: "skill-agent-rest-proof", turn_events=observed,
                    goal_port=goal_port, profile=contacts_profile(adapter, goal_port), verify=False)
                with patch.object(harness, "RemoteBrowserClient", _RemoteBrowser):
                    result = executor.execute({"message_id": "m1", "text": "Create Synthetic Ocean with ocean@example.test",
                                               "page_url": application.origin + "/contacts"})
                self.assertEqual(result.terminal_reason, "agent_finished", result.user_answer)
                self.assertEqual(len(channel.approvals), 1)
                self.assertEqual({d.label for d in channel.approvals[0].details}, {"name", "email"})
                self.assertEqual(len([r for r in application.contacts if r["name"] == "Synthetic Ocean"]), 1)
                self._assert_dispatched(observed.snapshot("m1"))
            finally:
                application.close()

    def _assert_dispatched(self, observed):
        self.assertTrue(observed["delivery_complete"])
        self.assertEqual(observed["unbound_mutations"], 0)
        receipt, = observed["receipts"]
        self.assertEqual(receipt["dispatch_state"], "dispatched")
        self.assertEqual(receipt["dispatch_count"], 1)
        self.assertEqual(receipt["approval_consumed_count"], 1)
        self.assertEqual(receipt["effect_status"], "applied")
        self.assertTrue(receipt["approval_id"])
        self.assertEqual(receipt["source"], "application-mutation-boundary")
        self.assertEqual(observed["events"][0]["kind"], "request_received")
        kinds = {e["kind"] for e in observed["events"]}
        for stage in ("model", "application", "verification"):
            self.assertIn(stage + "_begin", kinds)
            self.assertIn(stage + "_end", kinds)


if __name__ == "__main__":
    unittest.main()
