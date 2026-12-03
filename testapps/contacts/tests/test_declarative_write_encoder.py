"""Contract tests for DefaultConventionFieldEncoder and multi-style synthetic OpenAPI parsing."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from web_operation_agent.business.convention_field_encoder import DefaultConventionFieldEncoder
from web_operation_agent.business.convention_write_specs import ConventionFieldSpec, ConventionUpdateSpec
from web_operation_agent.business.errors import BusinessToolReferenceError, BusinessToolRequestError
from web_operation_agent.business.forms import FormChoice
from web_operation_agent.declarative import EntitySpec, FieldSpec, entities_from_openapi
from web_operation_agent.declarative.declarative_writes import DeclarativeConventionWritePort


class DefaultWriteEncoderContractTests(unittest.TestCase):
    def test_enum_reference_self_actor_unit_scale_and_date_encoding(self):
        enums = {"priority": {1: "Low", 2: "High"}}
        users = {101: "Alice", 102: "Bob"}

        def ref_lookup(entity: str, raw):
            self.assertEqual(entity, "users")
            matches = [(uid, nm) for uid, nm in users.items() if str(uid) == str(raw) or nm.casefold() == str(raw).casefold()]
            if len(matches) != 1:
                raise BusinessToolReferenceError("ambiguous", entity=entity, choices=tuple(users.values()))
            uid, nm = matches[0]
            return uid, nm, {"entity": entity, "record_id": str(uid)}

        encoder = DefaultConventionFieldEncoder(
            enum_resolver=lambda t: enums.get(t, {}),
            reference_resolver=ref_lookup,
            current_actor_resolver=lambda: (101, "Alice"),
            time_zone="UTC",
        )
        spec = ConventionUpdateSpec(
            entity="tasks",
            label="Task",
            fields=(
                ConventionFieldSpec("priority", "integer", label="Priority", enum_type="priority"),
                ConventionFieldSpec("owner_id", "integer", label="Owner", reference_entity="users", allow_self_actor=True),
                ConventionFieldSpec("budget_cents", "integer", label="Budget", unit_scale=100, display_unit="USD"),
                ConventionFieldSpec("due_date", "string", label="Due Date", date_kind="date"),
                ConventionFieldSpec("remind_ms", "integer", label="Remind", date_kind="epoch_ms"),
            ),
        )
        cur = {"priority": 1, "owner_id": 102, "budget_cents": 5000, "due_date": "2026-01-01", "remind_ms": 1700000000000}

        # Enum by label
        val, old_d, new_d, _ = encoder.encode(spec, spec.fields[0], "High", cur)
        self.assertEqual((val, old_d, new_d), (2, "Low", "High"))
        with self.assertRaises(BusinessToolRequestError):
            encoder.encode(spec, spec.fields[0], "Unknown", cur)

        # Reference by self-actor alias
        val, _, new_d, binding = encoder.encode(spec, spec.fields[1], "me", cur)
        self.assertEqual((val, new_d), (101, "Alice"))
        self.assertTrue(binding and binding["self_actor"])

        # Reference by name
        val, _, new_d, binding = encoder.encode(spec, spec.fields[1], "Bob", cur)
        self.assertEqual((val, new_d), (102, "Bob"))
        self.assertEqual(binding["record_id"], "102")

        # Decimal-exact unit_scale=100
        val, old_d, new_d, _ = encoder.encode(spec, spec.fields[2], "12.34USD", cur)
        self.assertEqual(val, 1234)
        self.assertEqual(old_d, "50USD")
        self.assertEqual(new_d, "12.34USD")

        # Date & epoch_ms
        val, _, new_d, _ = encoder.encode(spec, spec.fields[3], "2026-12-03T08:30:00Z", cur)
        self.assertEqual((val, new_d), ("2026-12-03", "2026-12-03"))
        val_ms, _, new_ms_d, _ = encoder.encode(spec, spec.fields[4], "2026-12-03 00:00:00", cur)
        self.assertIsInstance(val_ms, int)
        self.assertEqual(new_ms_d, "2026-12-03 00:00:00")

    def test_declarative_convention_write_port_uses_default_encoder_and_self_actor(self):
        dept_spec = EntitySpec(
            name="depts",
            label="Departments",
            fields=(FieldSpec("id", "ID", kind="integer", required=True), FieldSpec("name", "Name", required=True)),
        )
        task_spec = EntitySpec(
            name="tasks",
            label="Tasks",
            convention_update=True,
            fields=(
                FieldSpec("id", "ID", kind="integer", required=True, updateable=False),
                FieldSpec("name", "Name", required=True),
                FieldSpec("status", "Status", kind="choice", choices=(FormChoice("open", "Open"), FormChoice("closed", "Closed"))),
                FieldSpec("dept_id", "Department", kind="integer", reference_entity="depts"),
                FieldSpec("owner_id", "Owner", kind="integer", reference_entity="depts", allow_self_actor=True),
                FieldSpec("amount_cents", "Amount", kind="integer", unit_scale=100, display_unit="CNY"),
            ),
        )
        fake_exec = SimpleNamespace(fetch_rows=lambda ent: [{"id": 7, "name": "Engineering"}] if ent == "depts" else [])
        fake_id = SimpleNamespace(_delegated_resolver=lambda: SimpleNamespace(actor_id="42", display_name="Operator"))
        port = DeclarativeConventionWritePort(
            application_id="test.decl",
            entities=(dept_spec, task_spec),
            status_toggles=(),
            read_executor=fake_exec,
            identity_port=fake_id,
            write_scope="test:write",
        )
        uspec = port.update_specs()["tasks"]
        by_name = {f.name: f for f in uspec.fields}

        val, old_d, new_d, _ = port.encode_field(uspec, by_name["status"], "Closed", {"status": "open"})
        self.assertEqual((val, old_d, new_d), ("closed", "Open", "Closed"))

        val, _, new_d, binding = port.encode_field(uspec, by_name["dept_id"], "Engineering", {"dept_id": 1})
        self.assertEqual((val, new_d), (7, "Engineering"))
        self.assertEqual(binding["record_id"], "7")

        val, _, new_d, binding = port.encode_field(uspec, by_name["owner_id"], "本人", {"owner_id": 1})
        self.assertEqual((val, new_d), ("42", "Operator"))
        self.assertTrue(binding["self_actor"])

        val, old_d, new_d, _ = port.encode_field(uspec, by_name["amount_cents"], "19.99", {"amount_cents": 1000})
        self.assertEqual((val, old_d, new_d), (1999, "10CNY", "19.99CNY"))

    def test_synthetic_multi_style_openapi_fixtures_parse_cleanly(self):
        # 1. DRF style ({count, results}) with $ref
        drf_doc = {
            "openapi": "3.0.3",
            "components": {"schemas": {"Part": {"type": "object", "required": ["id", "name"], "properties": {
                "id": {"type": "integer"}, "name": {"type": "string", "maxLength": 100},
                "status": {"type": "string", "enum": ["active", "archived"]},
                "owner_id": {"type": "integer", "x-woa-reference-entity": "users", "x-woa-allow-self-actor": True},
            }}}},
            "paths": {
                "/api/part/": {"get": {"responses": {"200": {"content": {"application/json": {"schema": {
                    "type": "object", "properties": {"count": {"type": "integer"}, "results": {"type": "array", "items": {"$ref": "#/components/schemas/Part"}}}
                }}}}}}},
                "/api/part/{id}": {"get": {"responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Part"}}}}}}, "put": {"responses": {"200": {}}}},
            },
        }
        # 2. FastAPI style (top-level array)
        fastapi_doc = {
            "openapi": "3.1.0",
            "paths": {
                "/v1/orders": {
                    "get": {
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "array",
                                            "items": {
                                                "type": "object",
                                                "required": ["id", "total_cents"],
                                                "properties": {
                                                    "id": {"type": "string"},
                                                    "total_cents": {"type": "integer", "x-woa-unit-scale": 100, "x-woa-display-unit": "USD"},
                                                    "created_at": {"type": "string", "format": "date-time"},
                                                    "api_secret": {"type": "string"},
                                                },
                                            },
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            },
        }
        # 3. Springdoc nested envelope ({code, data: {list, total}})
        spring_doc = {
            "openapi": "3.0.1",
            "paths": {
                "/admin/items/page": {
                    "get": {
                        "x-woa-entity": "items",
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "code": {"type": "integer"},
                                                "data": {
                                                    "type": "object",
                                                    "properties": {
                                                        "total": {"type": "integer"},
                                                        "list": {
                                                            "type": "array",
                                                            "items": {
                                                                "type": "object",
                                                                "required": ["id", "title"],
                                                                "properties": {
                                                                    "id": {"type": "integer"},
                                                                    "title": {"type": "string"},
                                                                    "due_date": {"type": "string", "format": "date"},
                                                                },
                                                            },
                                                        },
                                                    },
                                                },
                                            },
                                        }
                                    }
                                }
                            }
                        },
                    }
                }
            },
        }

        drf_ents = entities_from_openapi(drf_doc)
        self.assertEqual(len(drf_ents), 1)
        self.assertEqual(drf_ents[0].collection_key, "results")
        self.assertTrue(drf_ents[0].convention_update)
        owner = drf_ents[0].field_by_name("owner_id")
        self.assertEqual(owner.reference_entity, "users")
        self.assertTrue(owner.allow_self_actor)

        fa_ents = entities_from_openapi(fastapi_doc)
        self.assertEqual(len(fa_ents), 1)
        self.assertEqual(fa_ents[0].collection_key, "")
        self.assertIsNone(fa_ents[0].field_by_name("api_secret"))  # secret excluded automatically
        self.assertEqual(fa_ents[0].field_by_name("total_cents").unit_scale, 100)
        self.assertEqual(fa_ents[0].field_by_name("created_at").date_kind, "datetime")

        sp_ents = entities_from_openapi(spring_doc)
        self.assertEqual(len(sp_ents), 1)
        self.assertEqual(sp_ents[0].name, "items")
        self.assertEqual(sp_ents[0].collection_key, "data.list")
        self.assertEqual(sp_ents[0].field_by_name("due_date").date_kind, "date")


if __name__ == "__main__":
    unittest.main()
