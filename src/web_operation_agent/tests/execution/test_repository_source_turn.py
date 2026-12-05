"""Raw repository evidence reaches TurnSources without a compiled source map."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from web_operation_agent.business.control import ReadOnlyControl
from web_operation_agent.composition.binding import bind_application
from web_operation_agent.composition.sources import SourceCapability
from web_operation_agent.execution import harness as harness_mod
from web_operation_agent.execution.model_loop import ModelDrivenTurnExecutor
from web_operation_agent.execution.model_loop_contracts import (
    LoopProcedure,
    LoopToolResult,
    ModelLoopProfile,
)
from web_operation_agent.execution.model_sources import SOURCE_NAMES, SOURCE_TOOLS, TurnSources
from web_operation_agent.execution.product import AgentTurnConfig
from web_operation_agent.planning.repository_source import RepositorySourceLookup
from web_operation_agent.planning.sourcetree import SourceTree
from web_operation_agent.privacy import SessionHandoffPolicy
from web_operation_agent.state.ledger import SessionLedger
from web_operation_agent.tests.execution.product_support import (
    _Channel,
    _RemoteBrowser,
    _message,
    _principal,
)
from web_operation_agent.tests.support.application import _InvoiceAdapter
from web_operation_agent.tests.support.business import _Chat


class RepositorySourceTurns(unittest.TestCase):
    def _source(self, root: Path, path: str, text: str):
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
        lookup = RepositorySourceLookup(SourceTree({
            "repository_id": "fixture/repository", "release": "fixture-1",
            "allow_globs": ["src/**"], "deny_globs": ["**/.env*", "**/tests/**"],
        }, root))
        return SourceCapability(runtime_source=True, lookup=lookup)

    def test_cited_answers_in_two_different_source_shapes_require_no_compiled_map(self):
        cases = (
            ("src/policy.py", "batch_limit = 125\n", "batch limit",
             "The declared batch limit is 125.", "batch_limit = 125"),
            ("src/CustomerDetails.vue", '<el-tab-pane label="回款" />\n', "回款",
             "客户详情提供回款页签。", '<el-tab-pane label="回款" />'),
        )
        for path, text, query, statement, support in cases:
            with self.subTest(path=path), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = self._source(root, path, text)
                ledger = SessionLedger(root / "audit.jsonl", "raw-source")
                tools = TurnSources(source, SessionHandoffPolicy.extending(()), ledger)
                found = tools.execute("lookup_source", {"query": query})
                self.assertIn("source#1", found.feedback)
                answer = tools.finish(
                    {
                        "status": "done",
                        "answer": "",
                        "source_conclusions": [{
                            "kind": "source_excerpt",
                            "evidence_ref": "source#1",
                            "statement": statement,
                            "support": support,
                        }],
                    },
                    runtime_used=False,
                    user_text=statement,
                    max_chars=4_000,
                )
                self.assertIn(statement, answer)
                evidence = tools.evidence.get("source#1")
                self.assertEqual(path, evidence.path)
                self.assertEqual("fixture-1", evidence.release)
                self.assertIsNone(source.source_map)
                events = ledger.of_kind("model_source_retrieved")
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["release"], "fixture-1")

    def test_source_bytes_do_not_license_navigation_or_expose_navigation_tools(self):
        self.assertEqual(SOURCE_NAMES, frozenset({"lookup_source", "read_source", "lookup_source_history"}))
        tool_names = {tool["function"]["name"] for tool in SOURCE_TOOLS}
        self.assertEqual(tool_names, SOURCE_NAMES)
        self.assertTrue({"goto", "click", "open_source_route"}.isdisjoint(tool_names))

        url = "https://ledger.example/invoices"

        class _GoalPort:
            def capabilities(self):
                return frozenset()

        class _GotoProc:
            def execute(self, arguments, *, context):
                outcome = context.page.execute("goto", {"url": "https://ledger.example" + arguments["path"]}, navigating=True)
                return LoopToolResult("nav", kind="page", state=outcome.state, error_code=outcome.error_code)

        goto_schema = json.dumps({"type": "function", "function": {
            "name": "goto", "description": "Open route.", "parameters": {
                "type": "object", "properties": {"path": {"type": "string"}},
                "required": ["path"], "additionalProperties": False,
            }}})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = self._source(root, "src/routes.js", "const route = '/hidden/admin';\n")
            chat = _Chat([
                ("lookup_source", {"query": "hidden admin"}),
                ("goto", {"path": "/hidden/admin"}),
                ("finish", {
                    "status": "done",
                    "answer": "",
                    "source_conclusions": [{
                        "kind": "source_excerpt",
                        "evidence_ref": "source#1",
                        "statement": "The source declares a route.",
                        "support": "const route = '/hidden/admin';",
                    }],
                }),
            ])
            executor = ModelDrivenTurnExecutor(
                channel=_Channel(page_url=url, principal=_principal(application_id="ledger-demo")),
                chat=chat,
                control=ReadOnlyControl(),
                application=bind_application(_InvoiceAdapter()),
                goal_port=_GoalPort(),
                profile=ModelLoopProfile(
                    "Answer source questions only.",
                    (LoopProcedure(goto_schema, _GotoProc(), "page", "companies:read"),),
                    lambda obs, _m: obs.content,
                    lambda _r, _c: "",
                ),
                config=AgentTurnConfig(
                    supported_scope="Read source only.",
                    ledger_path=root / "audit.jsonl",
                    source=source,
                ),
                run_id_factory=lambda _m: "raw-route",
                verify=False,
            )
            with patch.object(harness_mod, "RemoteBrowserClient", _RemoteBrowser):
                result = executor.execute(_message(url))
            browser = _RemoteBrowser.instances[-1]
            self.assertNotIn("goto", browser.actions)
            self.assertEqual(result.agent.page_actions, 0)
            events = [json.loads(line) for line in (root / "audit.jsonl").read_text().splitlines()]
            self.assertTrue(any(
                e.get("event") == "model_action_refused" and e.get("error_code") == "unreviewed"
                for e in events
            ))


if __name__ == "__main__":
    unittest.main()
