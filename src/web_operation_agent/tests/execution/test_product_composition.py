"""SourceCapability and AgentTurnConfig composition invariants."""
from __future__ import annotations

from pathlib import Path
import unittest

from web_operation_agent.composition.sources import SourceCapability
from web_operation_agent.execution.product import AgentTurnConfig


class SourceCapabilityCompositionTests(unittest.TestCase):
    def test_raw_lookup_still_cannot_arm_a_compiled_contract_or_affordance(self):
        class Lookup:
            release = "fixture-1"

            def search(self, query, *, limit=8, route=None):
                return ()

        for settings in ({"source_contract": True}, {"source_affordance_mode": "auto"}):
            with self.subTest(settings=settings), self.assertRaisesRegex(ValueError, "SourceMap"):
                SourceCapability(runtime_source=True, lookup=Lookup(), **settings)

    def test_raw_lookup_requires_a_release(self):
        class Lookup:
            release = ""

            def search(self, query, *, limit=8, route=None):
                return ()

        with self.assertRaisesRegex(ValueError, "declare its release"):
            SourceCapability(runtime_source=True, lookup=Lookup())

    def test_an_incoherent_capability_is_refused_in_one_place(self):
        with self.assertRaisesRegex(ValueError, "version-bound SourceMap"):
            SourceCapability(runtime_source=True)
        with self.assertRaisesRegex(TypeError, "SourceCapability"):
            AgentTurnConfig(
                supported_scope="Read only.",
                ledger_path=Path("x.jsonl"),
                source="auto",
            )


if __name__ == "__main__":
    unittest.main()
