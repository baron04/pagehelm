"""Consolidated goal contract tests: spec, indexing, form batch spec, and skill literals."""

from __future__ import annotations

import unittest
from web_operation_agent.goal.index import (ApplicationIndex, IndexConvention, IndexEntity, IndexField,
                                            IndexPage, conventions_named)
from web_operation_agent.goal.spec import GoalSpec
from web_operation_agent.goal.data import EntitySchema, FieldSchema, PageSchema, Schema
from web_operation_agent.goal.index import ApplicationIndex, IndexEntity, IndexPage, IndexRule
from web_operation_agent.goal.resolve.indexing import index_from_schema
from types import SimpleNamespace
from unittest.mock import Mock
from web_operation_agent.goal.resolve.resolver import Resolver
from web_operation_agent.goal.index import ApplicationIndex
from web_operation_agent.goal.data import Schema
import json
from web_operation_agent.business.errors import BusinessToolRequestError
from web_operation_agent.business.tools.contracts import ToolOperation
from web_operation_agent.business.tools.registry import ToolDefinition
from web_operation_agent.goal.skill_literals import require_literal_inputs

# --- test_goal_spec.py ---

def _index() -> ApplicationIndex:
    return ApplicationIndex(
        entities=(IndexEntity(
            key="order", label="Sales Order", aliases=("销售订单",),
            fields=(IndexField(key="partner", label="Customer", kind="link", relation="partner"),
                    IndexField(key="total", label="Total", kind="money"),
                    IndexField(key="state", label="Status", kind="choice",
                               choices=("Quotation", "Sales Order"))),
            sections=("Order Lines", "Other Info"), actions=("Confirm", "Send by Email")),),
        pages=(IndexPage(key="p1", label="Orders", breadcrumb="Sales / Orders",
                         entity="order", views=("list", "kanban"),
                         filters=("My Orders",), groups=("Salesperson",),
                         operations=("create",)),),
        source_digest="abc")


class DeclarationTests(unittest.TestCase):
    def test_a_declaration_is_bounded_and_typed(self):
        spec = GoalSpec.from_json({"deliverables": [
            {"kind": "aggregate", "entity": "order", "page": {"key": "p1"},
             "metric": {"op": "count", "filters": [{"field": "Status", "value": "Sales Order"}],
                        "group_by": "Customer", "top": 1}},
            {"kind": "page", "entity": "order", "record": " S00006 ", "via": "Customer"}],
            "write_intent": False})
        self.assertEqual(spec.deliverables[0].metric.filters[0].values, ("Sales Order",))
        self.assertEqual(spec.deliverables[1].record, "S00006")
        self.assertEqual(spec.to_json()["deliverables"][1]["via"], "Customer")
        with self.assertRaises(ValueError):
            GoalSpec.from_json({"deliverables": [{"kind": "delete"}]})
        with self.assertRaises(ValueError):
            GoalSpec.from_json({"deliverables": [{"kind": "aggregate",
                                                  "metric": {"op": "count", "top": 99}}]})
        with self.assertRaisesRegex(ValueError, "four entries"):
            GoalSpec.from_json({"deliverables": [{"kind": "page"}] * 5})
        with self.assertRaisesRegex(ValueError, "exceeds"):
            GoalSpec.from_json({"deliverables": [{"kind": "fact",
                                                  "record": "x" * 121}]})

    def test_the_index_renders_one_line_per_entity_and_page(self):
        text = _index().render()
        self.assertIn("order: Sales Order [销售订单] | fields: Customer->partner, Total(money), "
                      "Status(Quotation/Sales Order) | sections: Order Lines, Other Info | "
                      "actions: Confirm, Send by Email", text)
        self.assertIn("p1: Sales / Orders | entity order | views: list, kanban | "
                      "filters: My Orders | groups: Salesperson", text)
        self.assertEqual(_index().page("Sales / Orders"), _index().pages[0])
        self.assertEqual(_index().entity("销售订单").key, "order")
        self.assertEqual(_index().entities[0].field_by_label("status").key, "state")

    def test_the_conventions_a_request_names_longest_word_first_narrower_first(self):
        every = IndexConvention(terms=("订单", "单子"), meaning="order every status", entity="order")
        confirmed = IndexConvention(terms=("销售订单", "成交"), meaning="order confirmed", entity="order",
                                    conditions=(("Status", ("Sales Order",)),))
        quotes = IndexConvention(terms=("报价",), meaning="order not confirmed", entity="order",
                                 conditions=(("Status", ("Quotation",)),))
        words = IndexConvention(terms=("发票",), meaning="invoice, words only")
        table = (every, confirmed, quotes, words)
        self.assertEqual(conventions_named(table, "Gemini 的订单有几张"), (every,))
        # "订单" inside "销售订单" is the longer word's.
        self.assertEqual(conventions_named(table, "Gemini 的销售订单有几张"), (confirmed,))
        # Every order yields to the narrower word on the same entity.
        self.assertEqual(conventions_named(table, "Joel 的订单和报价都列出来"), (quotes,))
        self.assertEqual(conventions_named(table, "成交的单子总额"), (confirmed,))
        # Words-only conventions are the model's to read, not the resolver's.
        self.assertEqual(conventions_named(table, "这张发票的金额"), ())
        with self.assertRaises(ValueError):
            IndexConvention(terms=("x",), meaning="m", conditions=(("Status", ("A",)),))


if __name__ == "__main__":
    unittest.main()

# --- test_indexing.py ---

class IndexFromSchemaTests(unittest.TestCase):
    def test_all_choice_labels_survive_in_the_focused_declaration_vocabulary(self):
        from web_operation_agent.goal.narrow import neighbourhood
        from web_operation_agent.goal.data import Choice
        choices = tuple(f"Flow {n}" for n in range(12))
        schema = Schema(entities=(EntitySchema(key="movement", label="Movement", fields=(
            FieldSchema("flow", "Flow", "choice", choices=tuple(
                Choice(str(n), label) for n, label in enumerate(choices))),)),))
        index = index_from_schema(schema)
        self.assertEqual(choices, index.entity("movement").fields[0].choices)
        self.assertIn("Flow 11", neighbourhood(index, ("movement",)).render())

    def test_large_index_is_kept_whole_or_rejected_explicitly(self):
        entities = tuple(IndexEntity(key=f"item-{n}", label=f"Item {n}") for n in range(300))
        pages = tuple(IndexPage(key=f"/item/{n}", label=f"Page {n}",
                                breadcrumb=f"Pages / {n}", entity=entities[n % 300].key)
                      for n in range(370))
        index = ApplicationIndex(entities=entities, pages=pages)
        self.assertEqual((len(index.entities), len(index.pages)), (300, 370))
        with self.assertRaisesRegex(ValueError, "exceeds"):
            ApplicationIndex(entities=(entities[0],) * 2001)
        with self.assertRaisesRegex(ValueError, "exceeds"):
            ApplicationIndex(pages=(pages[0],) * 4001)

    def test_rules_from_source_sit_on_their_entity_and_the_rest_render_as_before(self):
        schema = Schema(entities=(EntitySchema(key="contract", label="合同", fields=(
            FieldSchema("name", "合同名称", "text", listed=True),)),),
            pages=(PageSchema(key="/contract", entity="contract", label="合同管理"),))
        rule = IndexRule(id="r1", kind="visibility", about="提交审核", text="显示条件：审批状态 === 0",
                         citation="ui/a.vue:1-2@v1 sha256:" + "0" * 64, subject="contract/submit")
        plain = index_from_schema(schema)
        ruled = index_from_schema(schema, rules={"contract": (rule,)}, source_digest="v1")
        self.assertEqual(ruled.entity("contract").rules, (rule,))
        self.assertEqual(ruled.rule("r1"), (ruled.entity("contract"), rule))
        # The full index never lists rules; only a focused one does.
        self.assertEqual(plain.render(), ruled.render())


    def test_the_person_asking_is_named_and_kept_in_a_neighbourhood(self):
        from web_operation_agent.goal.narrow import neighbourhood
        schema = Schema(entities=(EntitySchema(key="customer", label="客户", fields=(
            FieldSchema("owner", "负责人", "text", listed=True),)),),
            pages=(PageSchema(key="/customer", entity="customer", label="客户管理"),))
        index = index_from_schema(schema, actor="评测员")
        self.assertIn("THE PERSON ASKING is 评测员", index.render())
        self.assertIn("THE PERSON ASKING is 评测员", neighbourhood(index, ("customer",)).render())
        self.assertNotIn("PERSON ASKING", index_from_schema(schema).render())


class ScopedPageReadTests(unittest.TestCase):

    def test_read_only_schema_fields_survive_missing_dynamic_ui_columns_without_becoming_writable(self):
        from dataclasses import replace
        from web_operation_agent.goal.data import EntitySchema, FieldSchema, Schema
        from web_operation_agent.goal.resolve.indexing import index_from_schema

        fields = (FieldSchema("name", "Name", "text", listed=True, on_form=False),
                  FieldSchema("balance", "Balance", "money", listed=False, on_form=False))
        readonly = EntitySchema("report", "Report", fields=fields, operations=frozenset({"read"}))
        self.assertEqual(["name", "balance"], [f.key for f in index_from_schema(Schema((readonly,))).entity("report").fields])
        ordinary = replace(readonly, operations=frozenset({"read", "write"}))
        self.assertEqual(["name"], [f.key for f in index_from_schema(Schema((ordinary,))).entity("report").fields])
        self.assertTrue(all(not f.on_form for f in readonly.fields))


if __name__ == "__main__":
    unittest.main()

# --- test_form_batch_spec.py ---

class FormBatchSpecTests(unittest.TestCase):
    def spec(self, **changes):
        payload = {"kind": "handoff", "entity": "contacts", "field_values":
                   [{"field": "Name", "value": ""}, {"field": "Note", "value": "A\nB"}]}
        return GoalSpec.from_json({"deliverables": [{**payload, **changes}], "write_intent": True})

    def test_batch_preserves_explicit_clear_multiline_and_roundtrips(self):
        spec = self.spec()
        self.assertEqual(spec.deliverables[0].field_values, (("Name", ""), ("Note", "A\nB")))
        self.assertEqual(GoalSpec.from_json(spec.to_json()), spec)
        self.assertFalse(spec.differences(GoalSpec.from_json(spec.to_json())))

    def test_one_value_beside_one_field_is_that_fields_value(self):
        one = GoalSpec.from_json({"write_intent": True, "deliverables": [
            {"kind": "handoff", "entity": "contacts", "record": "Ada", "value": "a@x.invalid",
             "fields": ["Email"]}]}).deliverables[0]
        self.assertEqual((one.field_values, one.value, one.fields), ((("Email", "a@x.invalid"),), "", ()))
        self.assertEqual(GoalSpec.from_json({"write_intent": True, "deliverables": [
            {"kind": "handoff", "entity": "contacts", "record": "Ada",
             "field_values": [{"field": "Email", "value": "a@x.invalid"}]}]}).deliverables[0], one)
        # A named action keeps its own value; several fields, or a field with no value,
        # are still fields that lack a value; another kind is never a form.
        for other in ({"action": "Email", "value": "a@x.invalid"},
                      {"value": "a@x.invalid", "fields": ["Email", "Phone"]},
                      {"fields": ["Email"]}):
            kept = GoalSpec.from_json({"write_intent": True, "deliverables": [
                {"kind": "handoff", "entity": "contacts", **other}]}).deliverables[0]
            self.assertEqual(kept.field_values, ())
        fact = GoalSpec.from_json({"deliverables": [
            {"kind": "fact", "entity": "contacts", "record": "Ada", "fields": ["Email"]}]}).deliverables[0]
        self.assertEqual((fact.field_values, fact.fields), ((), ("Email",)))

    def test_batch_entry_action_remains_for_application_review(self):
        for action in ("edit", "create", "Reviewed entry", "Delete"):
            self.assertEqual(self.spec(action=action).deliverables[0].action, action)

    def test_malformed_batch_is_rejected_without_clipping_requested_work(self):
        cases = [{"kind": "fact"}, {"value": "other"},
                 {"field_values": "bad"}, {"field_values": [{"field":"Name","value":False}]},
                 {"field_values": [{"field":"Note","value":"x" * 4001}]},
                 {"field_values": [{"field":"Name","value":"a"},{"field":" name ","value":"b"}]},
                 {"field_values": [{"field":str(i),"value":"a"} for i in range(21)]},
                 {"field_values": [{"field":"Name","value":"a","selector":"secret"}]}]
        for case in cases:
            with self.subTest(case=case.keys()), self.assertRaises(ValueError): self.spec(**case)

    def test_untranslated_batch_is_not_silently_treated_as_navigation(self):
        port = SimpleNamespace(find=Mock(side_effect=AssertionError("read")))
        result = Resolver(port, ApplicationIndex(), Schema(entities=(),pages=())).resolve(self.spec())
        self.assertEqual(result.deliverables[0].unoffered, "fill")
        self.assertIsNone(result.deliverables[0].page)
        port.find.assert_not_called()

# --- test_skill_literals.py ---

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
