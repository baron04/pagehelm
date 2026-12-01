"""A goal declaration is bounded and typed; the index renders and names its conventions."""
import unittest

from web_operation_agent.goal.index import (ApplicationIndex, IndexConvention, IndexEntity, IndexField,
                                            IndexPage, conventions_named)
from web_operation_agent.goal.spec import GoalSpec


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
