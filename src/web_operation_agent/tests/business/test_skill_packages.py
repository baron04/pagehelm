"""ToolDefinition, ToolRegistry, input validation, and exact-approval proposal contracts."""
import json
import unittest
from dataclasses import replace

from web_operation_agent.business.effects import RequestedEffect, canonical
from web_operation_agent.business.errors import BusinessToolRequestError
from web_operation_agent.business.runtime import BusinessMutationSpec, BusinessToolResult, BusinessToolRuntime
from web_operation_agent.business.tools.contracts import ToolOperation
from web_operation_agent.business.tools.registry import ToolDefinition, ToolRegistry, validate_input
from web_operation_agent.schemas import ApprovalRequest
from web_operation_agent.schemas.approval_details import ApprovalDetail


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
