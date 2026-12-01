"""Scoped reads refresh the same Agent state; read-only fields remain declarable."""
from dataclasses import replace
import unittest

from web_operation_agent.goal.data import EntitySchema, FieldSchema, Schema
from web_operation_agent.goal.resolve.indexing import index_from_schema


class ScopedPageReadTests(unittest.TestCase):

    def test_read_only_schema_fields_survive_missing_dynamic_ui_columns_without_becoming_writable(self):
        fields=(FieldSchema("name","Name","text",listed=True,on_form=False),
                FieldSchema("balance","Balance","money",listed=False,on_form=False))
        readonly=EntitySchema("report","Report",fields=fields,operations=frozenset({"read"}))
        self.assertEqual(["name","balance"],[f.key for f in index_from_schema(Schema((readonly,))).entity("report").fields])
        ordinary=replace(readonly,operations=frozenset({"read","write"}))
        self.assertEqual(["name"],[f.key for f in index_from_schema(Schema((ordinary,))).entity("report").fields])
        self.assertTrue(all(not f.on_form for f in readonly.fields))
