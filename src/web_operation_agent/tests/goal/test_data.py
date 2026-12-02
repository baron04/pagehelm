"""Conditions over the data port: combination and in-memory evaluation."""
from __future__ import annotations

import unittest
from datetime import date, datetime

from web_operation_agent.goal.data import (EVERYTHING, All, Any, Compare, LinkValue, Native, Not,
                                            NotEvaluable, Row, all_of, any_of, as_bool, is_native,
                                            matches, parts)


def _row(**values) -> Row:
    return Row(id="1", display="S00001", values=values)


class CombinationTests(unittest.TestCase):
    def test_permission_refusal_is_typed_and_never_inferred_from_error_text(self):
        from web_operation_agent.goal.data import DataRefused
        from web_operation_agent.goal.spec import Deliverable, Filter, Metric
        from web_operation_agent.goal.resolve.resolver import Resolver
        from unittest.mock import Mock
        resolver = Resolver.__new__(Resolver)
        resolver._resolve_one = Mock()
        requested = Deliverable(kind="aggregate", entity="restricted", metric=Metric(
            op="count", filters=(Filter("a", ("x",)), Filter("b", ("y",)))))
        refused = resolver._refused_read(requested, DataRefused(
            "opaque application denial", permission_denied=True))
        self.assertEqual(refused.denied, "read")
        resolver._resolve_one.assert_not_called()
        # Transient failures and even permission-looking prose carry no authority.
        refused = resolver._refused_read(Deliverable(kind="aggregate"), DataRefused("403 permission denied"))
        self.assertEqual(refused.denied, "")
        with self.assertRaises(TypeError):
            DataRefused("bad flag", permission_denied="yes")

    def test_all_of_flattens_and_drops_everything(self):
        a, b = Compare("state", "eq", "sale"), Compare("total", "gt", 10)
        self.assertEqual(all_of(EVERYTHING, a, None, all_of(b)), All((a, b)))
        self.assertEqual(all_of(a), a)
        self.assertEqual(all_of(), EVERYTHING)
        self.assertEqual(parts(All((a, b))), (a, b))

    def test_any_of_with_everything_is_everything(self):
        a = Compare("state", "eq", "sale")
        self.assertEqual(any_of(a, EVERYTHING), EVERYTHING)
        self.assertEqual(any_of(a, any_of(Compare("state", "eq", "done"))),
                         Any((a, Compare("state", "eq", "done"))))

    def test_native_is_seen_through_combinations(self):
        self.assertTrue(is_native(Not(all_of(Compare("a", "set"), Native([["x", "=", 1]])))))
        self.assertFalse(is_native(all_of(Compare("a", "set"))))

    def test_unknown_operator_is_refused(self):
        with self.assertRaises(ValueError):
            Compare("a", "ilike", "x")


class MatchTests(unittest.TestCase):
    def test_numbers_text_and_emptiness(self):
        row = _row(total="1,250.50", name="Office Chair", note=None, qty=3)
        self.assertTrue(matches(Compare("total", "gt", 1000), row))
        self.assertTrue(matches(Compare("qty", "le", 3), row))
        self.assertTrue(matches(Compare("name", "eq", "office chair"), row))
        self.assertTrue(matches(Compare("name", "contains", "CHAIR"), row))
        self.assertTrue(matches(Compare("name", "starts", "off"), row))
        self.assertTrue(matches(Compare("note", "unset"), row))
        self.assertFalse(matches(Compare("note", "gt", 1), row))
        self.assertTrue(matches(Compare("note", "ne", "x"), row))

    def test_a_yes_no_field_compares_by_its_value_and_by_the_words_for_it(self):
        # `false` is a value the application holds, not an empty field; and a word that is
        # not a yes/no word matches neither side rather than turning into `true`.
        paid, unpaid = _row(payStatus=True), _row(payStatus=False)
        self.assertTrue(matches(Compare("payStatus", "eq", False), unpaid))
        self.assertFalse(matches(Compare("payStatus", "eq", False), paid))
        for word in ("no", "false", "否", 0):
            self.assertTrue(matches(Compare("payStatus", "eq", word), unpaid), word)
        for word in ("yes", "true", "是", 1):
            self.assertTrue(matches(Compare("payStatus", "eq", word), paid), word)
        for word in ("未支付", "已发货", None, 2):
            self.assertFalse(matches(Compare("payStatus", "eq", word), unpaid), word)
            self.assertFalse(matches(Compare("payStatus", "eq", word), paid), word)
        # The field holds a value either way, so it is set, and only "not equal" holds
        # for a value it does not carry.
        self.assertTrue(matches(Compare("payStatus", "set"), unpaid))
        self.assertFalse(matches(Compare("payStatus", "unset"), unpaid))
        self.assertTrue(matches(Compare("payStatus", "ne", True), unpaid))
        self.assertEqual([as_bool(v) for v in (True, "no", "是", 0, "未支付", None, 2)],
                         [True, False, True, False, None, None, None])

    def test_links_compare_by_id_or_by_name(self):
        row = _row(customer=LinkValue("7", "Gemini Furniture"))
        self.assertTrue(matches(Compare("customer", "eq", "7"), row))
        self.assertTrue(matches(Compare("customer", "in", ("3", 7)), row))
        self.assertTrue(matches(Compare("customer", "contains", "gemini"), row))
        self.assertFalse(matches(Compare("customer", "not_in", ("7",)), row))

    def test_dates_and_datetimes(self):
        row = _row(day=date(2026, 9, 12), at="2026-09-12T08:30:00")
        self.assertTrue(matches(Compare("day", "ge", date(2026, 9, 1)), row))
        self.assertTrue(matches(Compare("day", "lt", "2026-10-01"), row))
        self.assertTrue(matches(Compare("at", "lt", datetime(2026, 9, 13)), row))

    def test_boolean_structure(self):
        row = _row(state="sale", total=5)
        cond = all_of(any_of(Compare("state", "eq", "draft"), Compare("state", "eq", "sale")),
                      Not(Compare("total", "gt", 10)))
        self.assertTrue(matches(cond, row))
        self.assertTrue(matches(EVERYTHING, row))

    def test_native_cannot_be_evaluated(self):
        with self.assertRaises(NotEvaluable):
            matches(Native([["state", "=", "sale"]], "Sales Orders"), _row(state="sale"))


class TabularTests(unittest.TestCase):
    def test_duplicates_are_rows_and_handles_bind_contents_and_query(self):
        from web_operation_agent.goal.tabular import table_rows

        rows = [{"Name": "Cash", "Amount": 10}, {"Name": "Cash", "Amount": 10},
                {"Name": "Cash", "Amount": 20}]
        first = table_rows(rows, binding="actor-a:query-a", max_rows=4)
        self.assertEqual(3, len({row.reference for row in first}))
        self.assertEqual(first, table_rows(rows, binding="actor-a:query-a", max_rows=4))
        for binding in ("actor-b:query-a", "actor-a:query-b", "actor-a:credential-2"):
            self.assertTrue(set(row.reference for row in first).isdisjoint(
                row.reference for row in table_rows(rows, binding=binding, max_rows=4)))
        changed = table_rows([{**rows[0], "Amount": 11}], binding="actor-a:query-a", max_rows=4)
        self.assertNotEqual(first[0].reference, changed[0].reference)
        rows[0]["Amount"] = 999
        self.assertEqual(10, first[0].values["Amount"])
        self.assertEqual((), table_rows([], binding="a", max_rows=1))

    def test_invalid_or_incomplete_shapes_do_not_return_partial_tables(self):
        from web_operation_agent.goal.data import DataRefused
        from web_operation_agent.goal.tabular import table_rows

        for rows in (None, {}, [{}] * 3, [{}, None], [{1: "invalid key"}],
                     [{"Amount": float("nan")}], [{"Amount": float("inf")}], [{"x": object()}]):
            with self.subTest(rows=rows), self.assertRaises(DataRefused) as error:
                table_rows(rows, binding="a", max_rows=2)
            self.assertTrue(error.exception.read_failed)
        for args in ({"binding": "", "max_rows": 1}, {"binding": "a", "max_rows": True}):
            with self.assertRaises(ValueError):
                table_rows([], **args)


if __name__ == "__main__":
    unittest.main()
