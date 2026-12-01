"""Complete comparisons must not mistake a truncated sample or mode for an extreme."""
import unittest
from datetime import date

from web_operation_agent.goal.data import (DataRefused, EntitySchema, FieldSchema, LinkValue,
                                           Row, Schema, matches)
from web_operation_agent.goal.resolve.extrema import resolve_extreme
from web_operation_agent.goal.spec import Deliverable, GoalSpec, Metric
from web_operation_agent.goal.resolve.indexing import index_from_schema
from web_operation_agent.goal.resolve.resolver import Resolver


class ExtremeTests(unittest.TestCase):
    def resolve(self, amounts, *, operation="max", units=None, after=None):
        rows = tuple(Row(str(i), f"Record {i}", {"amount": v},
                         {"amount": str(v)}, {"amount": (units or [""] * len(amounts))[i]})
                     for i, v in enumerate(amounts))
        return resolve_extreme(operation=operation, label="Amount", key="amount", subject="Records",
                               count=len(rows), after=len(rows) if after is None else after, rows=rows)

    def test_minimum_includes_negative_and_zero_and_excludes_missing(self):
        self.assertEqual(self.resolve([None, "", 0, -2, -2], operation="min").aggregate.records,
                         ("Record 3", "Record 4"))
        self.assertEqual(self.resolve([None, 0], operation="min").aggregate.extreme[2], "0")

    def test_invalid_values_units_and_incomplete_reads_refuse(self):
        for value in (True, float("inf"), float("nan"), "123"):
            with self.subTest(value=value):
                self.assertTrue(self.resolve([value]).problem)
        self.assertTrue(self.resolve([1, 2], units=["USD", "EUR"]).problem)
        self.assertTrue(self.resolve([1, 2], units=["USD", ""]).problem)
        self.assertTrue(self.resolve([1], units=["unknown-currency"]).problem)
        self.assertTrue(self.resolve([1], after=2).problem)
        for rows in ((Row("1", "A", {"amount": 2}),),
                     (Row("1", "A", {"amount": 2}), Row("1", "B", {"amount": 2})),
                     (Row("", "A", {"amount": 2}), Row("2", "B", {"amount": 2})),
                     (Row("1", "A"), Row("2", "B", {"amount": 2}))):
            self.assertTrue(resolve_extreme(operation="max", label="Amount", key="amount",
                                           subject="Records", count=2, after=2, rows=rows).problem)

    def test_model_contract_accepts_min_max(self):
        for op in ("min", "max"):
            self.assertEqual(Metric.from_json({"op": op, "field": "Amount"}).op, op)


_FIELDS_SCHEMA = Schema(entities=(
    EntitySchema("record", "Records", fields=(
        FieldSchema("name", "Name", "text", listed=True),
        FieldSchema("amount", "Amount", "money", listed=True),
        FieldSchema("customer", "Customer", "link", relation="customer", listed=True),
        FieldSchema("note", "Note", "text", listed=True),
        FieldSchema("status", "Status", "text", listed=True),
        FieldSchema("unrequested", "Unrequested", "text", listed=True))),
    EntitySchema("customer", "Customers", fields=(FieldSchema("name", "Name", "text"),))))


class _FieldsPort:
    """A bound actor's projected rows; another actor's larger record stays hidden."""
    def __init__(self, *, operation="max"):
        value = 20 if operation == "max" else -20
        self.visible = tuple(Row(rid, "Shared name", {
            "name": name, "amount": amount, "customer": LinkValue(customer, "Raw name"),
            "note": note, "status": "Active" if rid in ("a", "b") else "Other",
            "unrequested": "private unrequested value"}, {
            "name": name, "amount": f"{amount:.2f} EUR", "customer": shown,
            **({"note": "Presented note"} if note is not None else {})}, {"amount": "EUR"})
            for rid, name, amount, customer, shown, note in (
                ("b", "Exact B", value, "party-b", "Displayed B", "raw note"),
                ("a", "Exact A", value, "party-a", "Displayed A", None),
                ("c", "Nonwinner", 0, "party-c", "Displayed C", "raw note")))
        self.hidden = Row("hidden", "Other actor", {"amount": value * 100})
        self.row_calls, self.count_calls = [], 0
        self.after = None
        self.refused = False

    def name_of(self, text):
        return text

    def count(self, entity, where):
        self.count_calls += 1
        count = sum(matches(where, row) for row in self.visible)
        return self.after if self.count_calls > 1 and self.after is not None else count

    def rows(self, entity, where, *, fields=(), order=(), limit=80):
        self.row_calls.append((entity, fields, limit))
        if self.refused:
            raise DataRefused("actor was refused", permission_denied=True)
        return tuple(Row(row.id, row.display,
            {key: value for key, value in row.values.items() if key in fields},
            {key: value for key, value in row.shown.items() if key in fields},
            {key: value for key, value in row.units.items() if key in fields})
            for row in self.visible if matches(where, row))[:limit]


class ExtremeFieldResolutionTests(unittest.TestCase):
    def resolve(self, port, *, operation="max", kind="list",
                fields=("Customer", "customer", "Name", "Amount", "Note"), filters=()):
        resolver = Resolver(port, index_from_schema(_FIELDS_SCHEMA), _FIELDS_SCHEMA,
                            today=date(2026, 10, 3))
        return resolver.resolve(GoalSpec(deliverables=(Deliverable(
            kind=kind, entity="record", fields=fields, limit=1,
            metric=Metric(op=operation, field="Amount", filters=filters)),))).deliverables[0]

    def test_no_extra_fields_keeps_name_only_extreme_contract(self):
        port = _FieldsPort()
        result = self.resolve(port, fields=())
        self.assertEqual(port.row_calls[0][1], ("amount",))
        self.assertEqual(result.aggregate.records, ("Shared name", "Shared name"))

    def test_unknown_declared_field_is_explicit_and_does_not_broaden_read(self):
        port = _FieldsPort()
        result = self.resolve(port, fields=("Customer", "Missing exact field"))
        self.assertEqual(result.missing_fields, ("Missing exact field",))
        self.assertIsNone(result.aggregate)
        self.assertEqual(port.row_calls, [])

    def test_extra_columns_do_not_weaken_completeness_values_units_or_authority(self):
        from dataclasses import replace
        for failure in ("count", "value", "invalid", "unit", "unknown-unit", "duplicate", "permission"):
            with self.subTest(failure=failure):
                port = _FieldsPort()
                if failure == "count":
                    port.after = 4
                elif failure == "value":
                    port.visible = (replace(port.visible[0], values={"customer": LinkValue("b", "B")}),
                                    *port.visible[1:])
                elif failure == "invalid":
                    port.visible = (replace(port.visible[0], values={**port.visible[0].values, "amount": True}),
                                    *port.visible[1:])
                elif failure in ("unit", "unknown-unit"):
                    unit = "GBP" if failure == "unit" else "unknown-currency"
                    port.visible = (replace(port.visible[0], units={"amount": unit}), *port.visible[1:])
                elif failure == "duplicate":
                    port.visible = (replace(port.visible[0], id="a"), *port.visible[1:])
                else:
                    port.refused = True
                result = self.resolve(port)
                self.assertTrue(result.problem)
                self.assertIsNone(result.aggregate)
                if failure == "permission":
                    self.assertEqual(result.denied, "read")

    def test_comparison_limit_is_checked_before_reading_any_requested_columns(self):
        port = _FieldsPort()
        port.count = lambda *args: 4001
        result = self.resolve(port)
        self.assertIn("limit", result.problem)
        self.assertIsNone(result.aggregate)
        self.assertEqual(port.row_calls, [])


if __name__ == "__main__":
    unittest.main()
