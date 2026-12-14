"""Consolidated goal read invariant tests: fact equivalence, related list facts, missing fields, and read failures."""

from dataclasses import replace
import unittest
from web_operation_agent.goal.spec import Deliverable, Filter, GoalSpec, Metric, PageSpec
from web_operation_agent.goal.data import DataRefused, EntitySchema, FieldSchema, LinkValue, Row, Schema, matches
from web_operation_agent.goal.resolve.indexing import index_from_schema
from web_operation_agent.goal.resolve.resolver import Resolver
from web_operation_agent.goal.spec import Deliverable, GoalSpec, Metric
from types import SimpleNamespace
from unittest.mock import Mock
from web_operation_agent.goal.data import Choice, EntitySchema, FieldSchema, Ref, Row, Schema
from web_operation_agent.goal.spec import Deliverable, GoalSpec
from web_operation_agent.goal.data import DataRefused, Ref
from web_operation_agent.goal.resolve.resolver import Ambiguous, Resolver
from web_operation_agent.goal.spec import Deliverable, Filter, Metric

# --- test_fact_equivalence.py ---

class FactEquivalenceTests(unittest.TestCase):
    def setUp(self):
        self.read = Deliverable(kind="fact", entity="ticket", record="T1", fields=("Status", "Amount"))

    def test_split_reordered_and_repeated_fields_agree_without_rewriting_the_goal(self):
        first = GoalSpec((self.read,))
        second = GoalSpec((replace(self.read, fields=("Amount",)),
                           replace(self.read, fields=("Status", "Amount"))))
        self.assertEqual(first.differences(second), [])
        self.assertEqual(second.differences(first), [])
        self.assertEqual(len(second.to_json()["deliverables"]), 2)

    def test_changed_scope_or_missing_field_is_never_equivalent(self):
        for change in ({"record": "T2"}, {"entity": "team"}, {"via": "Owner"},
                       {"metric": Metric(op="count", filters=(Filter("Owner", ("Alpha",), "!="),))},
                       {"page": PageSpec(key="mine")}, {"action": "edit"}):
            split = GoalSpec((replace(self.read, fields=("Status",)),
                              replace(self.read, fields=("Amount",), **change)))
            self.assertTrue(GoalSpec((self.read,)).differences(split), change)
        self.assertTrue(GoalSpec((self.read,)).differences(
            GoalSpec((replace(self.read, fields=("Status",)),))))

    def test_rules_navigation_handoffs_and_intervening_goals_are_not_merged(self):
        for kind, rules in (("page", ()), ("handoff", ()), ("fact", ("guard",))):
            combined = replace(self.read, kind=kind, rules=rules)
            split = (replace(combined, fields=("Status",)), replace(combined, fields=("Amount",)))
            self.assertTrue(GoalSpec((combined,)).differences(GoalSpec(split)))
        page = Deliverable(kind="page", entity="ticket", record="T1")
        self.assertTrue(GoalSpec((self.read, page)).differences(GoalSpec((
            replace(self.read, fields=("Status",)), page, replace(self.read, fields=("Amount",))))))

    def test_write_intent_still_differs(self):
        self.assertTrue(GoalSpec((self.read,), write_intent=True).differences(
            GoalSpec((replace(self.read, fields=("Amount", "Status")),))))

# --- test_list_related_facts.py ---

class Port:
    def __init__(self):
        self.schema = Schema(entities=(
            EntitySchema('task', 'Tasks', fields=(
                FieldSchema('score', 'Score', 'number', listed=True),
                FieldSchema('owner', 'Owner', 'link', relation='person', listed=True, aliases=('负责人',)))),
            EntitySchema('person', 'People', fields=(FieldSchema('email', 'Email', 'text'),))), pages=())
        self.tasks = tuple(Row(str(i), f'Task {i}', {'score': n, 'owner': LinkValue(f'p{i}', 'Same display')},
                              {'score': str(n), 'owner': 'Same display'}) for i, n in enumerate((9, 9, 3)))
        self.reads = []
        self.refuse = False
        self.truncate = False

    def name_of(self, entity): return entity
    def time_zone(self): return 'UTC'
    def count(self, entity, where):
        if entity == 'task': return sum(matches(where, row) for row in self.tasks)
        return 2
    def rows(self, entity, where, *, fields=(), order=(), limit=80):
        if entity != 'task':
            return (Row('p0', 'Same display'), Row('p1', 'Same display'))[:limit]
        rows = [replace(row, values={f:row.values[f] for f in fields},
                        shown={f:row.shown[f] for f in fields}) for row in self.tasks if matches(where, row)]
        return tuple(rows[:1] if self.truncate else rows[:limit])
    def read(self, entity, rid, fields):
        self.reads.append((entity, rid, tuple(fields)))
        if self.refuse: raise DataRefused('actor denies linked record', permission_denied=True)
        return Row(rid, 'Same display', {'email': f'{rid}@x.invalid'}, {'email': f'{rid}@x.invalid'})


class ListRelatedFactsTests(unittest.TestCase):
    def setUp(self):
        self.port = Port()
        self.resolver = Resolver(self.port, index_from_schema(self.port.schema), self.port.schema)
        self.list = Deliverable('list', entity='task', fields=('Score','Owner'), metric=Metric('max','Score'))
        self.fact = Deliverable('fact', entity='person', via='Owner', fields=('Email',))

    def resolve(self, listed=None, fact=None):
        return self.resolver.resolve(GoalSpec((listed or self.list, fact or self.fact)))

    def test_every_tied_record_keeps_its_link_and_reads_by_id_despite_duplicate_names(self):
        result = self.resolve()
        self.assertEqual(result.deliverables[0].aggregate.count, 3)
        self.assertEqual([f.value for f in result.deliverables[1].facts], ['p0@x.invalid','p1@x.invalid'])
        self.assertEqual(self.port.reads, [('person','p0',('email',)),('person','p1',('email',))])
        self.assertTrue(all('Task 2' not in f.subject for f in result.deliverables[1].facts))

    def test_complete_ordinary_list_follows_only_its_returned_links(self):
        result = self.resolve(replace(self.list, metric=Metric('count')))
        self.assertEqual(len(result.deliverables[1].facts),3)

    def test_unread_link_column_never_becomes_a_global_customer_query(self):
        result = self.resolve(replace(self.list, fields=('Score',)))
        self.assertIn('unread',result.deliverables[1].problem)
        self.assertEqual(self.port.reads,[])

    def test_incomplete_numeric_read_does_not_bind_an_invented_winner(self):
        self.port.truncate=True
        result=self.resolve()
        self.assertTrue(result.deliverables[0].problem)
        self.assertTrue(result.deliverables[1].problem)
        self.assertEqual(self.port.reads,[])

    def test_truncated_ordinary_list_cannot_fall_back_to_a_global_target(self):
        self.port.truncate = True
        result = self.resolve(replace(self.list, metric=Metric('count')))
        self.assertIn('complete', result.deliverables[1].problem)
        self.assertEqual(self.port.reads, [])

    def test_unshown_rows_of_a_limited_list_are_not_followed(self):
        result = self.resolve(replace(self.list, metric=Metric('count'), limit=2))
        self.assertFalse(result.deliverables[0].aggregate.complete)
        self.assertIn('complete', result.deliverables[1].problem)
        self.assertEqual(self.port.reads, [])

    def test_empty_complete_list_returns_zero_without_reading_any_target(self):
        self.port.tasks = ()
        result = self.resolve(replace(self.list, metric=Metric('count')))
        self.assertEqual(result.deliverables[1].aggregate.count, 0)
        self.assertEqual(self.port.reads, [])

    def test_link_labels_match_exact_names_and_aliases(self):
        self.assertTrue(self.resolve(fact=replace(self.fact,via='Own')).deliverables[1].problem)
        self.assertEqual(self.port.reads,[])
        self.assertEqual(len(self.resolve(fact=replace(self.fact,via='负责人')).deliverables[1].facts),2)

    def test_named_filtered_rule_and_navigation_deliverables_are_not_rebound(self):
        for change in ({'record':'Specific'}, {'metric':Metric('count')}, {'rules':('r1',)}, {'kind':'page'}):
            with self.subTest(change=change):
                self.assertIsNone(self.resolver._linked_list_facts(replace(self.fact,**change),('task',self.port.tasks)))

    def test_permission_denial_does_not_return_partial_related_facts(self):
        self.port.refuse=True
        result=self.resolve().deliverables[1]
        self.assertEqual(result.denied,'read')
        self.assertEqual(result.facts,())

    def test_list_context_does_not_survive_a_separate_resolution(self):
        self.resolve()
        self.port.reads.clear()
        result=self.resolver.resolve(GoalSpec((self.fact,))).deliverables[0]
        self.assertTrue(result.problem)
        self.assertEqual(self.port.reads,[])


if __name__=='__main__': unittest.main()

# --- test_missing_fields.py ---

class MissingFieldTests(unittest.TestCase):
    def resolve(self, fields, *, via=""):
        schema = Schema(entities=(
            EntitySchema("order", "Order", fields=(FieldSchema("customer", "Customer", "link", relation="contact"),)),
            EntitySchema("contact", "Contact", fields=(FieldSchema("name", "Name", "text"),))), pages=())
        port=SimpleNamespace(find=Mock(side_effect=AssertionError("unrelated lookup")),
                             rows=Mock(side_effect=AssertionError("unrelated candidates")))
        resolver=Resolver(port,index_from_schema(schema),schema)
        result=resolver.resolve(GoalSpec(deliverables=(Deliverable(
            kind="fact",entity="order" if via else "contact",via=via,fields=fields),)))
        port.find.assert_not_called();port.rows.assert_not_called()
        return result.deliverables[0]

    def test_linked_target_schema_is_used_without_guessing_its_record(self):
        result=self.resolve(("Phone",),via="Customer")
        self.assertEqual(result.missing_fields,("Phone",))
        self.assertFalse(result.candidates)

    def test_owner_link_cannot_silently_redirect_fields_of_the_named_entity(self):
        schema = Schema(entities=(
            EntitySchema("ticket", "Ticket", fields=(
                FieldSchema("owner", "Assigned team", "link", relation="team"),
                FieldSchema("priority", "Priority", "text"))),
            EntitySchema("team", "Team", fields=(FieldSchema("name", "Name", "text"),))), pages=())
        port = SimpleNamespace(find=Mock(return_value=(Ref("ticket", "1", "T-1"),)),
            read=Mock(return_value=Row("1", "T-1", {"priority": "High"}, {"priority": "High"})),
            name_of=lambda text: text)
        resolver = Resolver(port, index_from_schema(schema), schema)
        bad = Deliverable(kind="fact", entity="ticket", record="T-1",
                          via="Assigned team", fields=("Priority",))
        result = resolver.resolve(GoalSpec(deliverables=(bad,))).deliverables[0]
        self.assertFalse(result.facts)
        self.assertIn("omit via", result.repair)
        self.assertIn("Assigned team", result.repair)
        self.assertFalse(result.missing_fields)
        port.find.assert_not_called(); port.read.assert_not_called()
        # Only an explicit corrected declaration can read the original record.
        from dataclasses import replace
        result = resolver.resolve(GoalSpec(deliverables=(replace(bad, via=""),))).deliverables[0]
        self.assertEqual(result.facts[0].value, "High")
        port.read.assert_called_once()

    def test_only_observed_declared_choice_codes_are_forwarded(self):
        schema=Schema(entities=(EntitySchema("record","Record",fields=(
            FieldSchema("state","Status","choice",choices=(Choice("0","Draft"),Choice("1","Review"))),
            FieldSchema("note","Note","text")),),),pages=())
        for raw, expected in ((0,"0"),(1,"1"),("1","1"),(True,""),("unknown",""),(None,"")):
            with self.subTest(raw=raw):
                port=SimpleNamespace(read=lambda *a,**kw: Row("1","R",{"state":raw,"note":"text"},
                                                             {"state":"Shown","note":"text"}))
                resolver=Resolver(port,index_from_schema(schema),schema)
                facts=resolver._facts("record","1","R",("Status","Note")).facts
                self.assertEqual(facts[0].native_value,expected)
                self.assertEqual(facts[0].field_key,"state")
                self.assertEqual(facts[1].native_value,"")

# --- test_read_failures.py ---

class ReadFailureTests(unittest.TestCase):
    def test_operational_failure_is_unavailable_and_never_probes_conditions(self):
        resolver = Resolver.__new__(Resolver)
        resolver._resolve_one = Mock()
        d = Deliverable(kind="aggregate", metric=Metric("sum", field="金额", filters=(
            Filter("Date", ("today",)), Filter("Owner", ("Ada",)))))
        result = resolver._refused_read(d, DataRefused("private endpoint details", read_failed=True))
        resolver._resolve_one.assert_not_called()
        self.assertEqual(result.read_failure, "unavailable")
        self.assertIsNone(result.aggregate)
        self.assertEqual((result.read_operation, result.read_fields), ("sum", ("金额",)))

    def test_unclassified_refusal_is_refused_not_a_permission_denial(self):
        resolver = Resolver.__new__(Resolver)
        result = resolver._refused_read(Deliverable(kind="aggregate", metric=Metric("count")),
                                        DataRefused("403 permission denied"))
        self.assertEqual(result.read_failure, "refused")
        self.assertFalse(result.denied)

    def test_typed_denial_and_user_facing_requirement_remain_distinct(self):
        resolver = Resolver.__new__(Resolver)
        d = Deliverable(kind="list")
        denied = resolver._refused_read(d, DataRefused("opaque", permission_denied=True))
        self.assertEqual(denied.denied, "read")
        self.assertFalse(denied.read_failure)
        required = resolver._refused_read(d, DataRefused("opaque", reason="请选择时间范围"))
        self.assertEqual(required.refused, "请选择时间范围")
        self.assertFalse(required.denied)

    def test_operational_flag_is_not_truthy_prose(self):
        with self.assertRaises(TypeError):
            DataRefused("bad", read_failed="yes")

    def test_duplicate_names_on_different_ids_are_never_a_unique_record(self):
        resolver = Resolver.__new__(Resolver)
        resolver.port = SimpleNamespace(name_of=lambda x: x)
        resolver._chosen = frozenset()
        resolver._find = Mock(return_value=(Ref("people", "1", "Alex"), Ref("people", "2", "Alex")))
        self.assertIsInstance(resolver._find_record("people", "Alex"), Ambiguous)
