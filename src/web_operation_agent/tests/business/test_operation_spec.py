"""Tests for application-neutral OperationSpec, OperationExclusionSpec, and OperationRegistry."""
from __future__ import annotations

from dataclasses import FrozenInstanceError
import functools
import json
import unittest

from web_operation_agent.business.operation_spec import (
    OperationExclusionSpec,
    OperationRegistry,
    OperationSpec,
)
from web_operation_agent.business.tools.contracts import ToolOperation
from web_operation_agent.business.tools.registry import ToolDefinition


def _reverse_danger(inputs: dict) -> str:
    return "reverse action" if inputs.get("action") == "reverse" else ""


def _bool_danger(inputs: dict, *, flag: str = "yes") -> bool:
    return inputs.get("force") == flag


class _DummyHandler:
    def prepare(self, args, *, context=None):
        raise NotImplementedError

    def dispatch(self, args, *, context=None):
        raise NotImplementedError


class OperationSpecTests(unittest.TestCase):
    def _make_def(self, *, version: str = "1") -> ToolDefinition:
        return ToolDefinition(
            name="contact_update",
            description="Update a contact",
            input_json=json.dumps(
                {
                    "type": "object",
                    "properties": {"target": {"type": "string"}},
                    "required": ["target"],
                    "additionalProperties": False,
                }
            ),
            effect="write",
            scope="contacts.write",
            operation=ToolOperation("contacts", "update"),
            handler=_DummyHandler(),
            version=version,
        )

    def test_spec_sha256_is_deterministic_and_sensitive_to_definition_fields(self):
        d1 = self._make_def(version="1")
        d2 = self._make_def(version="2")
        s1 = OperationSpec(
            name="contact_update",
            entity="contacts",
            label="Update contact",
            kind="dedicated_update",
            required=("target", "changes"),
            preserved_fields=("owner",),
            value_hints=("Use exact email",),
            use_when="Modify existing contact",
            not_for="Do not create a new contact",
            dangerous_when=_reverse_danger,
            atomicity=(True, "ContactService#update"),
            definition=d1,
        )
        s1_copy = OperationSpec(
            name="contact_update",
            entity="contacts",
            label="Update contact",
            kind="dedicated_update",
            required=("target", "changes"),
            preserved_fields=("owner",),
            value_hints=("Use exact email",),
            use_when="Modify existing contact",
            not_for="Do not create a new contact",
            dangerous_when=_reverse_danger,
            atomicity=(True, "ContactService#update"),
            definition=d1,
        )
        s2 = OperationSpec(
            name="contact_update",
            entity="contacts",
            label="Update contact",
            kind="dedicated_update",
            required=("target", "changes"),
            preserved_fields=("owner",),
            value_hints=("Use exact email",),
            use_when="Modify existing contact",
            not_for="Do not create a new contact",
            dangerous_when=_reverse_danger,
            atomicity=(True, "ContactService#update"),
            definition=d2,
        )
        self.assertEqual(s1.spec_sha256, s1_copy.spec_sha256)
        self.assertNotEqual(s1.spec_sha256, s2.spec_sha256)
        self.assertEqual(len(s1.spec_sha256), 64)
        self.assertEqual(s1.danger_reason({"action": "reverse"}), "reverse action")
        self.assertEqual(s1.danger_reason({"action": "normal"}), "")
        self.assertEqual(s1.danger_reason("not-a-dict"), "")
        self.assertIn('propose_operation("contact_update", {target, changes})', s1.format_contract_line())
        self.assertIn("适用: Modify existing contact", s1.format_contract_line())
        self.assertIn("不用于: Do not create a new contact", s1.format_contract_line())

        partial_spec = OperationSpec(
            name="item_close",
            entity="items",
            label="Close item",
            kind="dedicated_status",
            dangerous_when=functools.partial(_bool_danger, flag="now"),
        )
        self.assertEqual(partial_spec.danger_reason({"force": "now"}), "Close item")
        self.assertEqual(partial_spec.danger_reason({"force": "later"}), "")

    def test_validation_and_frozen_immutability(self):
        spec = OperationSpec(name="item_create", entity="items", label="Create item", kind="dedicated_create")
        with self.assertRaises(FrozenInstanceError):
            spec.label = "changed"  # type: ignore[misc]
        with self.assertRaises(ValueError):
            OperationSpec(name=" padded ", entity="items", label="x", kind="dedicated_create")
        with self.assertRaises(ValueError):
            OperationSpec(name="ok", entity="items", label="x", kind="")
        with self.assertRaises(TypeError):
            OperationSpec(name="ok", entity="items", label="x", kind="k", required=["a"])  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            OperationSpec(name="ok", entity="items", label="x", kind="k", atomicity=("yes", "src"))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            OperationSpec(name="ok", entity="items", label="x", kind="k", dangerous_when="nope")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            OperationExclusionSpec(entity=" users ", label="u", reason="r")

    def test_compiled_contract_lines_and_directory_keys(self):
        create = OperationSpec(
            name="create_record",
            entity="orders",
            label="Order",
            kind="compiled_create",
            mode="direct",
            required=("code",),
            defaults=("status=0",),
            relations=("customerId->customers",),
            collections=("items",),
            validation_rules=("amount > 0",),
            side_effects=("updates stock",),
        )
        agg = OperationSpec(
            name="update_record",
            entity="orders",
            label="Order",
            kind="compiled_aggregate_update",
            mode="direct",
            id_field="orderId",
            collections=("items",),
            collection_details=("items(qty)",),
        )
        upd = OperationSpec(name="update_record", entity="notes", label="Note", kind="compiled_update", mode="direct")
        st = OperationSpec(name="toggle_record_status", entity="notes", label="Note", kind="compiled_status", mode="direct")
        rel = OperationSpec(
            name="assign_record_relations",
            entity="users",
            label="Roles",
            kind="compiled_relation",
            mode="direct",
            relations=("Role->roles",),
        )
        self.assertIn("lines=", create.format_contract_line())
        self.assertIn("默认自动补齐:", create.format_contract_line())
        self.assertIn("子表(line_changes):", agg.format_contract_line())
        self.assertIn("[id=orderId]", agg.format_contract_line())
        self.assertIn("changes=[...]", upd.format_contract_line())
        self.assertIn("status=...", st.format_contract_line())
        self.assertIn("Role->roles", rel.format_contract_line())

        c_entry = create.to_directory_entry()
        for key in ("tag", "defaults", "field_labels"):
            self.assertIn(key, c_entry)
        u_entry = upd.to_directory_entry()
        for key in ("tag", "id_field", "field_labels"):
            self.assertIn(key, u_entry)

    def test_registry_lookup_order_independent_hash_and_symmetric_collisions(self):
        op1 = OperationSpec(
            name="item_create",
            entity="items",
            entities=("sub_items",),
            related_entities=("tags",),
            label="Item create",
            kind="dedicated_create",
        )
        op2 = OperationSpec(name="update_record", entity="items", label="Item update", kind="compiled_update", mode="direct")
        excl = OperationExclusionSpec(entity="users", label="Users (users)", reason="restricted field", domain_id="auth")
        reg_a = OperationRegistry((op1, op2), (excl,))
        reg_b = OperationRegistry((op2, op1), (excl,))
        self.assertEqual(reg_a.catalog_sha256, reg_b.catalog_sha256)
        self.assertIs(reg_a.get(" item_create "), op1)
        self.assertEqual(reg_a.for_entity("/ITEMS/"), (op1, op2))
        self.assertEqual(reg_a.for_entity("sub_items"), (op1,))
        self.assertEqual(reg_a.for_entity("tags"), (op1,))
        self.assertEqual(reg_a.exclusions_for_entity("/USERS/"), (excl,))
        self.assertEqual(excl.to_directory_entry()["domain_id"], "auth")
        self.assertIn("users", excl.format_exclusion_line())

        # Symmetric cross-mode collision rejection
        collide_direct = OperationSpec(name="item_create", entity="items", label="x", kind="compiled_create", mode="direct")
        with self.assertRaises(ValueError):
            OperationRegistry((op1, collide_direct))
        with self.assertRaises(ValueError):
            OperationRegistry((collide_direct, op1))
        # Duplicate direct (name, entity, kind) rejection
        with self.assertRaises(ValueError):
            OperationRegistry((op2, op2))
        # Duplicate exclusion rejection
        with self.assertRaises(ValueError):
            OperationRegistry((), (excl, excl))


if __name__ == "__main__":
    unittest.main()
