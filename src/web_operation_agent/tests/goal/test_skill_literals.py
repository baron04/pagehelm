"""Literal write inputs must come from the person's own messages; invented values stop."""
import json
import unittest

from web_operation_agent.business.errors import BusinessToolRequestError
from web_operation_agent.business.tools.contracts import ToolOperation
from web_operation_agent.business.tools.registry import ToolDefinition
from web_operation_agent.goal.skill_literals import require_literal_inputs


class LiteralBindingTests(unittest.TestCase):
    def definition(self):
        class NoEffects:
            def prepare(self, *args, **kwargs):
                raise AssertionError("source binding must not prepare effects")
            dispatch = prepare
        return ToolDefinition("create_contact", "Create a contact", json.dumps({
            "type": "object", "properties": {"name": {"type": "string", "minLength": 1},
                "email": {"type": "string", "minLength": 3}},
            "required": ["name", "email"], "additionalProperties": False}),
            "write", "synthetic.write", ToolOperation("contact", "create"), NoEffects(),
            literal_inputs=("name", "email"))

    def test_plain_literal_inputs_are_found_in_the_person_s_own_messages(self):
        definition = self.definition()
        texts = ("Name it Original Cedar Research.", "Create it with cedar@example.test.")
        require_literal_inputs({"name": "Original Cedar Research", "email": "cedar@example.test"},
                               definition, texts)
        # An explicit clearing and a field the proposal leaves out are the schema's to judge.
        require_literal_inputs({"name": ""}, definition, texts)
        for name in ("Invented Cedar", "original cedar research", "Cedar Resear"):
            with self.subTest(name=name), self.assertRaises(BusinessToolRequestError):
                require_literal_inputs({"name": name, "email": "cedar@example.test"}, definition, texts)
        with self.assertRaises(BusinessToolRequestError):
            require_literal_inputs({"name": "Original Cedar Research", "email": "cedar@example.test"},
                                   definition, ("Create it.",))

    def test_composable_literal_inputs_allow_substring_heading_and_reject_invention(self):
        definition = ToolDefinition("publish_notice", "Publish notice", json.dumps({
            "type": "object",
            "properties": {"title": {"type": "string", "minLength": 1}, "content": {"type": "string", "minLength": 1}},
            "required": ["title", "content"], "additionalProperties": False}),
            "write", "synthetic.write", ToolOperation("notice", "create"), self.definition().handler,
            literal_inputs=("title", "content"), composable_literal_inputs=("title",))
        msg = "发条通知：周五下午全员消防演练，下午3点在南广场集合"
        # Short heading composed verbatim from segments of user's message passes `title`
        require_literal_inputs(
            {"title": "全员消防演练通知", "content": "周五下午全员消防演练，下午3点在南广场集合"},
            definition,
            (msg,),
        )
        # Strict literal field `content` still rejects partial/composed paraphrase
        with self.assertRaises(BusinessToolRequestError):
            require_literal_inputs(
                {"title": "全员消防演练通知", "content": "全员消防演练通知"},
                definition,
                (msg,),
            )
        # Invented words inside composable `title` still fail closed
        for bad_title in ("系统升级维护", "全员安全演习"):
            with self.subTest(bad_title=bad_title), self.assertRaises(BusinessToolRequestError):
                require_literal_inputs(
                    {"title": bad_title, "content": "周五下午全员消防演练，下午3点在南广场集合"},
                    definition,
                    (msg,),
                )
