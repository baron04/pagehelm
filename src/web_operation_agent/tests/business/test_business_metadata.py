"""Consolidated business metadata contracts: text normalization, goal candidates, and skill packages."""

from __future__ import annotations

import unittest
from web_operation_agent.business.runtime import (BusinessToolRequestError, business_text_key,
                                          normalize_business_text)
from web_operation_agent.business.goal_candidates import (
    GoalCandidateTools, RESOLVE_GOAL_CANDIDATES_SCHEMA)
from web_operation_agent.business.runtime import (BusinessToolRequestError,
                                                  BusinessToolResult)
import json
from dataclasses import replace
from web_operation_agent.business.effects import RequestedEffect, canonical
from web_operation_agent.business.errors import BusinessToolRequestError
from web_operation_agent.business.runtime import BusinessMutationSpec, BusinessToolResult, BusinessToolRuntime
from web_operation_agent.business.tools.contracts import ToolOperation
from web_operation_agent.business.tools.registry import ToolDefinition, ToolRegistry, validate_input
from web_operation_agent.schemas import ApprovalRequest
from web_operation_agent.schemas.approval_details import ApprovalDetail

# --- test_business_text.py ---

def _normalize(value):
    return normalize_business_text(value, field="company name", maximum=200)


class InvisibleAndDirectionalCharactersAreRefused(unittest.TestCase):
    def test_zero_width_and_bidirectional_overrides_are_refused(self):
        for value in ("Acme​Corp", "Acme Corp‮", "Acme⁠Corp", "Acme﻿Corp"):
            with self.assertRaisesRegex(BusinessToolRequestError, "invisible or directional"):
                _normalize(value)

    def test_an_ordinary_space_is_not_refused(self):
        """U+0020 is category Zs; refusing that category would refuse every real name."""
        self.assertEqual(_normalize("Acme Corp"), "Acme Corp")


class VisuallyIdenticalNamesFoldToOneKey(unittest.TestCase):
    def test_compatibility_forms_and_exotic_spaces_fold_to_the_plain_name(self):
        for value in ("Acme Corp", "Ａｃｍｅ Corp", "  Acme   Corp  ", "Acme　Corp"):
            self.assertEqual(_normalize(value), "Acme Corp", value)
            self.assertEqual(business_text_key(value), business_text_key("Acme Corp"), value)

    def test_a_latin_cyrillic_homograph_is_refused_outright(self):
        with self.assertRaisesRegex(BusinessToolRequestError, "visually identical alphabet"):
            _normalize("Аcme Corp")

    def test_a_name_written_in_one_alphabet_is_accepted(self):
        for value in ("Акме", "Acme 中国", "Ακμη"):
            self.assertEqual(_normalize(value), value)

    def test_the_comparison_key_never_raises_on_a_record_we_did_not_create(self):
        for value in (None, 42, "Acme​Corp", ""):
            business_text_key(value)


class BoundsStillHold(unittest.TestCase):
    def test_empty_and_oversized_names_are_refused(self):
        for value in ("", "   ", " "):
            with self.assertRaisesRegex(BusinessToolRequestError, "must not be empty"):
                _normalize(value)
        with self.assertRaisesRegex(BusinessToolRequestError, "1 to 200"):
            _normalize("A" * 201)

    def test_a_non_string_is_refused(self):
        with self.assertRaisesRegex(BusinessToolRequestError, "must be a string"):
            _normalize(None)


if __name__ == "__main__":
    unittest.main()

# --- test_goal_candidates.py ---

class _Entities:
    def __init__(self):
        self.calls = []

    def execute(self, name, args, *, context=None):
        self.calls.append((name, args))
        if name == "discover_entities":
            return BusinessToolResult(content={
                "candidates": [{"entity_id": "entity_" + "1" * 32,
                                "label": "Work Items"}],
                "matched_count": 1,
                "catalog_complete": True}, audit={})
        if name == "describe_entity":
            return BusinessToolResult(content={
                "fields": [{"field_id": "field_" + "2" * 32,
                            "label": "Status", "type": "choice"}],
                "fields_truncated": False}, audit={})
        raise AssertionError(name)


class _References:
    def __init__(self):
        self.calls = []

    def execute(self, args, *, context=None):
        self.calls.append(args)
        return BusinessToolResult(content={
            "candidates": [{"record_id": "42", "ui_path": "/work/items/42"}],
            "truncated_or_incomplete": False}, audit={},
            allowed_routes=("/work/items/42",))


class _Pages:
    def __init__(self):
        self.calls = []

    def execute(self, args, *, context=None):
        self.calls.append(args)
        return BusinessToolResult(content={
            "candidates": [{"entry_id": "page_" + "3" * 32,
                            "label": "Work Items", "openable": True,
                            "ui_path": "/work/items"}],
            "matched_count": 1,
            "catalog_complete": True}, audit={}, allowed_routes=("/work/items",))


class GoalCandidateTests(unittest.TestCase):
    def setUp(self):
        self.entities, self.references, self.pages = _Entities(), _References(), _Pages()
        self.tools = GoalCandidateTools(
            self.entities, self.references, self.pages, application_id="fixture")

    def test_answer_and_page_deliverables_keep_distinct_candidates_and_routes(self):
        result = self.tools.execute({"goals": [
            {"delivery": "answer", "subject_query": "Work Items",
             "reference": "WI-42", "detail_query": "Status"},
            {"delivery": "page", "subject_query": "Work Items"}]})
        answer, page = result.content["goals"]
        self.assertEqual(answer["field_candidates"][0]["fields"][0]["label"], "Status")
        self.assertEqual(answer["record_candidates"][0]["record_id"], "42")
        self.assertEqual(page["page_candidates"][0]["label"], "Work Items")
        self.assertEqual(result.allowed_routes, ("/work/items/42", "/work/items"))
        self.assertNotIn("chosen_candidate", result.content)
        self.assertEqual(len(self.references.calls), 1)
        self.assertEqual(len(self.pages.calls), 1)
        self.assertEqual([name for name, _args in self.entities.calls],
                         ["discover_entities", "describe_entity", "discover_entities"])

    def test_handoff_uses_only_page_metadata(self):
        result = self.tools.execute({"goals": [
            {"delivery": "handoff", "subject_query": "Work Items"}]})
        self.assertIn("page_candidates", result.content["goals"][0])
        self.assertEqual(self.entities.calls, [])
        self.assertEqual(self.references.calls, [])

    def test_invalid_goal_is_rejected_before_any_lookup(self):
        for args in ({"goals": []}, {"goals": [{"delivery": "write",
                     "subject_query": "Work Items"}]},
                     {"goals": [{"delivery": [], "subject_query": "Work Items"}]},
                     {"goals": [{"delivery": "answer", "subject_query": " "}]},
                     {"goals": [{"delivery": "answer", "subject_query": "Work Items",
                                 "reference": " "}]},
                     {"goals": [{"delivery": "answer", "subject_query": "Work Items",
                                 "model": "internal.work.item"}]}):
            with self.subTest(args=args), self.assertRaises(BusinessToolRequestError):
                self.tools.execute(args)
        self.assertEqual(self.entities.calls, [])
        self.assertEqual(self.pages.calls, [])

    def test_schema_requires_bounded_goals_not_native_model_names(self):
        parameters = RESOLVE_GOAL_CANDIDATES_SCHEMA["function"]["parameters"]
        self.assertEqual(parameters["required"], ["goals"])
        self.assertEqual(parameters["properties"]["goals"]["maxItems"], 3)
        item = parameters["properties"]["goals"]["items"]
        self.assertEqual(item["required"], ["delivery", "subject_query"])
        self.assertNotIn("model", item["properties"])


if __name__ == "__main__":
    unittest.main()

# --- test_skill_packages.py ---

class Handler:
    def __init__(self):
        self.calls = []

    def prepare(self, args, *, context=None):
        return BusinessMutationSpec(
            args, "Publish a note", ("Current team",),
            details=(ApprovalDetail("body", "正文", args["body"]),),
            reconciliation={"kind": "team_note"},
        )

    def dispatch(self, args, *, context=None):
        self.calls.append(args)
        return BusinessToolResult({"published": True}, {"published": True})


class ToolRegistryContracts(unittest.TestCase):
    def test_input_shape_errors_name_missing_schema_fields_and_hide_unexpected_keys(self):
        schema = {"type": "object", "properties": {"target": {"type": "string"},
            "changes": {"type": "object", "properties": {}, "additionalProperties": False}},
            "required": ["target", "changes"], "additionalProperties": False}
        with self.assertRaises(BusinessToolRequestError) as raised:
            validate_input(schema, {"private-record-key": "private-field-value"})
        self.assertIn("missing required fields: changes, target", str(raised.exception))
        self.assertIn("unsupported field count: 1", str(raised.exception))
        self.assertNotIn("private-record-key", str(raised.exception))
        self.assertNotIn("private-field-value", str(raised.exception))

    def test_literal_field_contract_rejects_missing_nonstrings_duplicates_and_reference_overlap(self):
        schema = json.dumps({"type": "object", "properties": {"body": {"type": "string"},
            "count": {"type": "integer"}}, "additionalProperties": False})
        for paths in (("unknown",), ("count",), ("body", "body"), ("body",)):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                ToolDefinition("publish_note", "Publish", schema, "write", "contacts.write",
                    ToolOperation("note", "create"), Handler(), literal_inputs=paths,
                    reference_inputs=("body",) if paths == ("body",) else ())

    def test_registry_backed_mutation_requires_exact_approval_and_preserves_long_body(self):
        handler = Handler()
        tools = ToolRegistry((ToolDefinition("publish_note", "Publish one team note", json.dumps({
            "type": "object", "properties": {"body": {"type": "string", "maxLength": 20000}},
            "required": ["body"], "additionalProperties": False}), "write", "contacts.write",
            ToolOperation("note", "create"), handler),))
        runtime = BusinessToolRuntime.from_registry(tools, application_id="contacts")
        body = "长正文\n" * 1000
        proposal = runtime.prepare_mutation("publish_note", {"body": body})
        self.assertEqual(proposal.details[0].text, body)
        self.assertEqual(handler.calls, [])
        with self.assertRaises(Exception):
            runtime.execute_mutation(proposal, "0" * 64)
        self.assertEqual(handler.calls, [])
        runtime.execute_mutation(proposal, proposal.content_digest)
        self.assertEqual(handler.calls, [{"body": body}])
        with self.assertRaises(Exception):
            runtime.execute_mutation(proposal, proposal.content_digest)
        self.assertEqual(len(handler.calls), 1)
        request = ApprovalRequest(1, "review", "Publish", ("Current team",), 1000,
                                  details=proposal.details)
        self.assertEqual(ApprovalRequest.from_json(request.to_json()).details[0].text, body)

    def test_tool_input_refuses_raw_native_payload(self):
        handler = Handler()
        registry = ToolRegistry((ToolDefinition("publish_note", "Publish", json.dumps({
            "type": "object", "properties": {"body": {"type": "string"}},
            "required": ["body"], "additionalProperties": False}), "write", "contacts.write",
            ToolOperation("note", "create"), handler),))
        with self.assertRaises(BusinessToolRequestError):
            registry.prepare_mutation("publish_note", {"body": "a", "url": "/native"})
        self.assertEqual(handler.calls, [])

    def test_preservation_metadata_requires_bounded_identities_and_an_effect_contract(self):
        class Projector:
            def project_inputs(self, inputs):
                return RequestedEffect("note", "create", values_json=canonical(inputs))
        definition = ToolDefinition("publish_note", "Publish", json.dumps({
            "type": "object", "properties": {"body": {"type": "string"}},
            "required": ["body"], "additionalProperties": False}), "write", "contacts.write",
            ToolOperation("note", "create"), Handler(), effect_contract=Projector())
        for fields in (["phone"], ("phone", "phone"), ([],), ("Phone number",), ("*",)):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                replace(definition, preservation_fields=fields)
        with self.assertRaises(ValueError):
            replace(definition, effect_contract=None, preserves_unmentioned=True)
        with self.assertRaises(ValueError):
            replace(definition, preserves_unmentioned=1)


if __name__ == "__main__":
    unittest.main()
