"""Product turn config validation and ModelDrivenTurnExecutor boundary contracts."""
from __future__ import annotations

import dataclasses
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from web_operation_agent.business.control import ReadOnlyControl
from web_operation_agent.business.mutation import SQLiteMutationJournal
from web_operation_agent.business.runtime import BusinessToolRuntime
from web_operation_agent.composition.binding import bind_application
from web_operation_agent.execution import harness as harness_mod
from web_operation_agent.execution.model_loop import ModelDrivenTurnExecutor
from web_operation_agent.execution.model_loop_contracts import ModelLoopProfile
from web_operation_agent.execution.product import (
    AgentTurnConfig,
    AgentTurnError,
    AgentTurnErrorCode,
)
from web_operation_agent.schemas import POTENTIALLY_WRITING_ACTIONS
from web_operation_agent.tests.execution.product_support import (
    _Channel,
    _PageChangingBrowser,
    _message,
    _principal,
)
from web_operation_agent.tests.support.application import _InvoiceAdapter
from web_operation_agent.tests.support.business import _Chat, _MutationExecutor, _write_skill


class _EmptyGoalPort:
    def capabilities(self):
        return frozenset()


def _profile() -> ModelLoopProfile:
    return ModelLoopProfile("Read company data.", (), lambda obs, _m: obs.content, lambda _r, _c: "")


class AgentTurnConfigTests(unittest.TestCase):
    def test_config_is_immutable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "turn.jsonl"
            config = AgentTurnConfig(
                supported_scope="Read company data.", ledger_path=path)
            self.assertEqual(config.disabled_actions, POTENTIALLY_WRITING_ACTIONS)
            with self.assertRaises(dataclasses.FrozenInstanceError):
                config.step_budget = 9

    def test_config_rejects_unsafe_or_unbounded_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "turn.jsonl"
            for kwargs in (
                {"supported_scope": ""},
                {"step_budget": True},
                {"wall_budget_s": 0},
                {"transport_timeout_s": float("inf")},
                {"approval_ttl_s": 601},
                {"operation_approval_ttl_s": 601},
                {"operation_approval_ttl_s": 0},
                {"disabled_actions": {"fill"}},
                {"scope_first_policy": 1},
                {"allow_application_entry": "yes"},
                {"allow_business_mutations": 1},
                {"allow_clarification": 1},
                {"allow_form_prefill": 1},
                {"deterministic_read_navigation": 1},
                {"policy_block_limit": 0},
                {"policy_block_limit": True},
                {"no_progress_repeat_limit": 1},
                {"allow_page_facets": True},
                {"allow_page_facets": True, "page_facet_policy": lambda _obs: True,
                 "disabled_actions": frozenset({"apply_facet"})},
                {"require_identity": 1},
                {"deployment_profile": "staging"},
                {"plain_business_answer_min_page_actions": -1},
                {"max_user_answer_chars": 511},
            ):
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                    AgentTurnConfig(
                        supported_scope=kwargs.pop(
                            "supported_scope", "Read company data."),
                        ledger_path=path,
                        **kwargs,
                    )

    def test_mutation_policy_requires_identity_even_in_the_test_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "verified session identity"):
                AgentTurnConfig(
                    supported_scope="Create one company.",
                    ledger_path=Path(tmp) / "turn.jsonl",
                    allow_business_mutations=True,
                    deployment_profile="test",
                )

    def test_production_mutation_composition_requires_operations_and_durable_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = _write_skill(root / "write-skill.json")
            config = AgentTurnConfig(
                supported_scope="Create one company.",
                ledger_path=root / "turn.jsonl",
                allow_business_mutations=True,
                require_identity=True,
            )
            adapter = _InvoiceAdapter()
            bound = bind_application(adapter)
            with self.assertRaisesRegex(ValueError, "registered operations"):
                ModelDrivenTurnExecutor(
                    channel=_Channel(principal=_principal()),
                    config=config,
                    chat=_Chat([]),
                    application=bound,
                    goal_port=_EmptyGoalPort(),
                    profile=_profile(),
                    control=ReadOnlyControl(),
                    run_id_factory=lambda _message: "missing-ops",
                )

            class _OpsPort:
                skills = None
                tools = None

                def invalidate_reads(self, entities=frozenset()):
                    return None

            memory_tools = BusinessToolRuntime((skill,), _MutationExecutor())
            durable_tools = BusinessToolRuntime(
                (skill,), _MutationExecutor(),
                mutation_journal=SQLiteMutationJournal(root / "mutations.sqlite3"),
            )
            with_ops_mem = dataclasses.replace(
                bound,
                business_tools=memory_tools,
                ports=dataclasses.replace(bound.ports, operations=_OpsPort()),
            )
            with self.assertRaisesRegex(ValueError, "durable journal"):
                ModelDrivenTurnExecutor(
                    channel=_Channel(principal=_principal()),
                    config=config,
                    chat=_Chat([]),
                    application=with_ops_mem,
                    goal_port=_EmptyGoalPort(),
                    profile=_profile(),
                    control=ReadOnlyControl(),
                    run_id_factory=lambda _message: "unsafe-write",
                )

            with_ops_durable = dataclasses.replace(
                bound,
                business_tools=durable_tools,
                ports=dataclasses.replace(bound.ports, operations=_OpsPort()),
            )
            executor = ModelDrivenTurnExecutor(
                channel=_Channel(principal=_principal()),
                config=config,
                chat=_Chat([]),
                application=with_ops_durable,
                goal_port=_EmptyGoalPort(),
                profile=_profile(),
                control=ReadOnlyControl(),
                run_id_factory=lambda _message: "durable-write",
            )
            self.assertIs(executor.application.business_tools, durable_tools)

            test_config = AgentTurnConfig(
                supported_scope="Create one company.",
                ledger_path=root / "turn-test.jsonl",
                allow_business_mutations=True,
                require_identity=True,
                deployment_profile="test",
            )
            test_executor = ModelDrivenTurnExecutor(
                channel=_Channel(principal=_principal()),
                config=test_config,
                chat=_Chat([]),
                application=with_ops_mem,
                goal_port=_EmptyGoalPort(),
                profile=_profile(),
                control=ReadOnlyControl(),
                run_id_factory=lambda _message: "test-write",
            )
            self.assertIs(test_executor.application.business_tools, memory_tools)


class AgentTurnBoundaryTests(unittest.TestCase):
    URL = "https://ledger.example/invoices"

    def _executor(self, root: Path, channel: _Channel, **config_kwargs) -> ModelDrivenTurnExecutor:
        return ModelDrivenTurnExecutor(
            channel=channel,
            config=AgentTurnConfig(
                supported_scope="Read invoices.",
                ledger_path=root / "session.jsonl",
                **config_kwargs,
            ),
            chat=_Chat([]),
            application=bind_application(_InvoiceAdapter()),
            goal_port=_EmptyGoalPort(),
            profile=_profile(),
            control=ReadOnlyControl(),
            run_id_factory=lambda _message: "turn-boundary",
            verify=False,
        )

    def test_invalid_or_unbound_messages_raise_typed_errors_without_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel = _Channel(page_url=self.URL, observation=False)
            with self.assertRaises(AgentTurnError) as caught:
                self._executor(root, channel).execute(_message(self.URL))
            self.assertEqual(
                caught.exception.code, AgentTurnErrorCode.OBSERVATION_UNAVAILABLE)
            self.assertTrue(caught.exception.retryable)
            self.assertFalse((root / "session.jsonl").exists())

            channel = _Channel(page_url=self.URL)
            with self.assertRaises(AgentTurnError) as caught:
                self._executor(root, channel).execute(
                    {**_message(self.URL), "unexpected": True})
            self.assertEqual(caught.exception.code, AgentTurnErrorCode.INVALID_MESSAGE)

    def test_message_from_an_old_page_is_rejected_before_a_run_id_is_allocated(self):
        channel = _Channel(page_url="https://ledger.example/current")
        called = []
        with tempfile.TemporaryDirectory() as tmp:
            executor = ModelDrivenTurnExecutor(
                channel=channel,
                config=AgentTurnConfig(
                    supported_scope="Read invoices.",
                    ledger_path=Path(tmp) / "session.jsonl"),
                chat=_Chat([]),
                application=bind_application(_InvoiceAdapter()),
                goal_port=_EmptyGoalPort(),
                profile=_profile(),
                control=ReadOnlyControl(),
                run_id_factory=lambda message: called.append(message) or "must-not-run",
                verify=False,
            )
            with self.assertRaises(AgentTurnError) as caught:
                executor.execute(_message("https://ledger.example/old"))
        self.assertEqual(caught.exception.code, AgentTurnErrorCode.STALE_MESSAGE)
        self.assertEqual(called, [])

    def test_bound_application_rejects_another_origin_before_browser_or_artifacts(self):
        called = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executor = ModelDrivenTurnExecutor(
                channel=_Channel(),
                config=AgentTurnConfig(
                    supported_scope="Read invoices.",
                    ledger_path=root / "session.jsonl"),
                chat=_Chat([]),
                application=bind_application(_InvoiceAdapter()),
                goal_port=_EmptyGoalPort(),
                profile=_profile(),
                control=ReadOnlyControl(),
                run_id_factory=lambda message: called.append(message) or "must-not-run",
                verify=False,
            )
            with self.assertRaises(AgentTurnError) as caught:
                executor.execute(_message())
        self.assertEqual(
            caught.exception.code, AgentTurnErrorCode.APPLICATION_MISMATCH)
        self.assertEqual(called, [])
        self.assertFalse((root / "session.jsonl").exists())

    def test_identity_required_rejects_an_unbound_channel_before_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executor = self._executor(root, _Channel(page_url=self.URL), require_identity=True)
            with self.assertRaises(AgentTurnError) as caught:
                executor.execute(_message(self.URL))
            self.assertEqual(
                caught.exception.code, AgentTurnErrorCode.IDENTITY_UNAVAILABLE)
            self.assertFalse((root / "session.jsonl").exists())

    def test_page_change_during_browser_start_is_rejected_before_planning(self):
        channel = _Channel(page_url=self.URL)
        with tempfile.TemporaryDirectory() as tmp:
            executor = self._executor(Path(tmp), channel)
            with patch.object(harness_mod, "RemoteBrowserClient", _PageChangingBrowser):
                with self.assertRaises(AgentTurnError) as caught:
                    executor.execute(_message(self.URL))
            events = [json.loads(line) for line in
                      (Path(tmp) / "session.jsonl").read_text().splitlines()]
        self.assertEqual(caught.exception.code, AgentTurnErrorCode.STALE_MESSAGE)
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(events[-1]["event"], "turn_binding_rejected")


if __name__ == "__main__":
    unittest.main()
