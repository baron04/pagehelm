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
        self.assertIn('propose_operation("contact_update", {target*})', s1.format_contract_line())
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

    def test_operation_spec_digest_tamper_and_live_removal_fail_closed(self):
        from web_operation_agent.business.errors import BusinessToolRequestError
        from web_operation_agent.business.runtime import BusinessToolRuntime
        from web_operation_agent.business.tools.contracts import BusinessMutationSpec, BusinessToolResult
        from web_operation_agent.business.tools.registry import ToolRegistry

        class _Handler:
            def prepare(self, args, *, context=None):
                return BusinessMutationSpec(args=args, effect="Archive item", targets=("Item 1",))

            def dispatch(self, args, *, context=None):
                return BusinessToolResult(content={"verified": True}, audit={"verified": True})

        base = self._make_def()
        defn = ToolDefinition(
            "archive_item", base.description, base.input_json, base.effect, base.scope, base.operation, _Handler()
        )
        spec_v1 = OperationSpec(name="archive_item", entity="items", label="Archive v1", kind="dedicated_status", definition=defn)
        spec_v2 = OperationSpec(name="archive_item", entity="items", label="Archive v2", kind="dedicated_status", definition=defn)
        holder = {"reg": OperationRegistry((spec_v1,))}
        runtime = BusinessToolRuntime.from_registry(
            ToolRegistry((defn,)),
            application_id="demo.app",
            require_skill_for_writes=False,
            operation_registry_provider=lambda: holder["reg"],
        )
        # 1. Tampered digest rejected at prepare_mutation
        with self.assertRaises(BusinessToolRequestError):
            runtime.prepare_mutation("archive_item", {"target": "Item 1"}, set(), operation_spec_digest="0" * 64)
        # 2. Valid prepare binds spec_v1.spec_sha256, then live spec mutation fails closed at execute_mutation
        prop1 = runtime.prepare_mutation("archive_item", {"target": "Item 1"}, set(), operation_spec_digest=spec_v1.spec_sha256)
        self.assertEqual(prop1.operation_spec_digest, spec_v1.spec_sha256)
        holder["reg"] = OperationRegistry((spec_v2,))
        with self.assertRaises(BusinessToolRequestError):
            runtime.execute_mutation(prop1, prop1.content_digest, set())
        # 3. Live removal of spec from registry fails closed at execute_mutation
        holder["reg"] = OperationRegistry((spec_v1,))
        prop2 = runtime.prepare_mutation("archive_item", {"target": "Item 1"}, set())
        holder["reg"] = OperationRegistry(())
        with self.assertRaises(BusinessToolRequestError):
            runtime.execute_mutation(prop2, prop2.content_digest, set())

    def test_core_dangerous_when_blocks_until_explicit_confirmation(self):
        from types import SimpleNamespace as NS
        from web_operation_agent.execution.model_loop_skills import ModelLoopSkillsMixin

        spec = OperationSpec(
            name="archive_item",
            entity="items",
            label="Archive item",
            kind="dedicated_status",
            dangerous_when=lambda inp: "永久归档（不可逆）" if inp.get("permanent") else "",
        )
        reg = OperationRegistry((spec,))

        class _Loop(ModelLoopSkillsMixin):
            def __init__(self):
                self._earlier_words = []
                self._trace = None

        loop = _Loop()
        writes = NS(spec_for_operation=lambda op, inp=None: reg.resolve(op), resident_definitions=lambda: ())
        events = []
        state = NS(step=0, message=NS(text="把这条永久归档"), ledger=NS(append=lambda e, **kw: events.append((e, kw))))
        turn: dict = {}
        # Unconfirmed first turn -> blocked
        blocked = loop._check_dangerous_operation(state, writes, "archive_item", {"permanent": True}, turn)
        self.assertIsNotNone(blocked)
        assert blocked is not None
        self.assertEqual((blocked.state, blocked.error_code), ("needs_input", "dangerous_unconfirmed"))
        self.assertEqual(turn.get("used_operations"), ["archive_item"])
        # Non-dangerous input -> allowed
        self.assertIsNone(loop._check_dangerous_operation(state, writes, "archive_item", {"permanent": False}, turn))
        # Explicit confirmation on follow-up turn -> unlocked
        loop._earlier_words = ["把这条永久归档"]
        state2 = NS(step=0, message=NS(text="确认执行"), ledger=NS(append=lambda e, **kw: events.append((e, kw))))
        self.assertIsNone(loop._check_dangerous_operation(state2, writes, "archive_item", {"permanent": True}, turn))

    def test_sequential_read_discovered_entities_appends_write_contract_once(self):
        from types import SimpleNamespace as NS
        from web_operation_agent.execution.model_loop import ModelDrivenTurnExecutor
        from web_operation_agent.execution.model_loop_contracts import LoopProcedure, LoopToolResult

        spec = OperationSpec(name="widget_update", entity="demo/widget", label="Update widget", kind="dedicated_update")
        reg = OperationRegistry((spec,))

        class _Proc:
            def execute(self, args, *, context):
                return LoopToolResult("found widget", kind="read", discovered_entities=("demo/widget",))

        proc = LoopProcedure(
            json.dumps({
                "type": "function",
                "function": {"name": "find_widget", "description": "find", "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
            }),
            _Proc(), "read", "demo.read",
        )
        fx = ModelDrivenTurnExecutor.__new__(ModelDrivenTurnExecutor)
        fx.profile = NS(procedures=(proc,))
        fx.application = NS(descriptor=NS(application_id="demo"))
        fx.goal_port = NS(capabilities=lambda: frozenset())
        fx.native_submit = None
        fx._procedure_context = lambda s, name, page_actions=False, turn=None: NS(
            operation=NS(require_live=lambda **kw: None),
            page=NS(checkpoint=lambda: None),
        )
        turn = {
            "writes": NS(operation_registry=lambda: reg, available_definitions=lambda: (), definition_for_operation=lambda _op: None),
            "touched": [],
            "trace": [],
            "reads": [],
            "marked": "",
            "shown_operation_keys": set(),
        }
        s = NS(obs=None, receipt=NS(stage=lambda _n: __import__("contextlib").nullcontext()))
        res = fx._tool(s, "find_widget", {}, turn)
        self.assertEqual(res.discovered_entities, ("demo/widget",))
        # _tool must NOT pre-populate turn["discovered_entities"], so _apply_tool_result sees it as new
        self.assertEqual(turn.get("discovered_entities", []), [])
        note1 = fx._discovered_entity_write_note(s, turn["writes"], res.discovered_entities, turn)
        self.assertIn("widget_update", note1)
        note2 = fx._discovered_entity_write_note(s, turn["writes"], res.discovered_entities, turn)
        self.assertEqual(note2, "")

    def test_extract_existing_values_filters_secrets_and_enforces_bounds(self):
        from web_operation_agent.execution.model_loop_skills import _extract_existing_values
        from web_operation_agent.execution.value_source import SourceLedger, Receipt

        ledger = SourceLedger()
        ledger.add_candidates([
            ("title", "华南节能改造通知（配套）"),
            ("password", "super-secret-123"),
            ("accessToken", "tok_live_abc"),
            ("long_note", "x" * 600),
            ("remark", "v1"),
            ("remark", "v2"),
            ("remark", "v3"),
            ("extra_field", "dropped-by-max-keys"),
        ])
        ledger.receipt(Receipt("summary", "receipt-val"))
        extracted = _extract_existing_values(
            ledger,
            include_receipt_wildcard=False,
            exclude_secret_keys=True,
            max_keys=3,
            max_values_per_key=2,
            max_chars=500,
        )
        self.assertIn("title", extracted)
        self.assertEqual(extracted["title"], ("华南节能改造通知（配套）",))
        self.assertNotIn("password", extracted)
        self.assertNotIn("accessToken", extracted)
        self.assertNotIn("long_note", extracted)
        self.assertNotIn("__receipt__", extracted)
        self.assertEqual(extracted["remark"], ("v1", "v2"))
        self.assertEqual(len(extracted), 3)
        self.assertNotIn("summary", extracted)

    def test_propose_merges_prior_turn_existing_values_for_multiturn_append(self):
        from contextlib import nullcontext
        from types import SimpleNamespace as NS
        from web_operation_agent.execution.model_loop import ModelDrivenTurnExecutor
        from web_operation_agent.execution.value_source import SourceLedger

        captured = {}

        class _FakeWrites:
            context = NS(loaded=())

            def spec_for_operation(self, op, inputs=None):
                return None

            def resident_definitions(self):
                return ()

            def propose(self, operation, inputs, *, step, texts, prefill_port=None,
                        prefill_observation=None, existing_values=None, spec_decorator=None):
                captured["existing_values"] = existing_values
                return NS(state="refused", asked=False, reason="agent_refused", error=None, proposal=None)

        fx = ModelDrivenTurnExecutor.__new__(ModelDrivenTurnExecutor)
        fx.profile = NS(mutation_prefill=None)
        fx._earlier_words = ["查一下华南节能改造通知"]
        fx._prior_existing_values = {"title": ("华南节能改造通知（配套）",)}
        cur_ledger = SourceLedger()
        cur_ledger.add_candidates([("title", "当前轮标题"), ("remark", "当前轮备注")])
        turn = {"skills": set(), "source_ledger": cur_ledger, "used_operations": [], "corrections": 0}
        s = NS(
            step=0,
            obs=None,
            message=NS(text="给它的标题加上（已确认）"),
            budget=NS(check=lambda: None),
            receipt=NS(stage=lambda _n: nullcontext()),
            terminal_reason="",
        )
        fx._propose(s, _FakeWrites(), "notice_update", {"target": "华南节能改造通知（配套）", "changes": {"title": "华南节能改造通知（配套）（已确认）"}}, turn)
        self.assertEqual(captured["existing_values"]["title"], ("当前轮标题", "华南节能改造通知（配套）"))
        self.assertEqual(captured["existing_values"]["remark"], ("当前轮备注",))

    def test_multiturn_append_validates_live_before_map_and_blocks_cross_record_leak(self):
        from dataclasses import replace
        from web_operation_agent.tests.goal.test_skill_writes import SkillWritesTests, SKILL

        helper = SkillWritesTests("test_append_on_update_preserves_target_record_text_and_blocks_overwrite_or_cross_record_leak")
        helper.setUp()
        try:
            original_prepare = helper.notes.prepare

            def prepare_with_before(args, *, context=None):
                spec = original_prepare(args, context=context)
                before = {"body": helper.notes.records[args["target"]]}
                proj = replace(spec.effect_projection, before_json=json.dumps(before, sort_keys=True, ensure_ascii=False))
                return replace(spec, effect_projection=proj)

            helper.notes.records["Cedar"] = "华南节能改造通知（配套）"
            helper.notes.records["Birch"] = "另一条通知"
            helper.notes.prepare = prepare_with_before
            writes = helper.writes()
            writes.load(SKILL, step=1)
            texts = ("查一下华南节能改造通知", "给 Cedar 标题后面加上（已确认）")
            prior_existing = {"body": ("华南节能改造通知（配套）", "另一条通知")}

            # Cross-record value from Turn 1 ("另一条通知") is STILL blocked by live before_map before approval card
            cross = writes.propose(
                "revise_note", {"target": "Cedar", "body": "另一条通知（已确认）"},
                step=2, texts=texts, existing_values=prior_existing,
            )
            self.assertEqual((cross.state, cross.asked), ("refused", False))
            self.assertEqual(helper.person.shown, [])

            # Matching Turn 1 read value + user-supplied suffix succeeds without redundant Turn 2 read
            ok = writes.propose(
                "revise_note", {"target": "Cedar", "body": "华南节能改造通知（配套）（已确认）"},
                step=3, texts=texts, existing_values=prior_existing,
            )
            self.assertEqual((ok.state, ok.asked), ("completed", True))
            self.assertEqual(helper.notes.records["Cedar"], "华南节能改造通知（配套）（已确认）")
        finally:
            helper.tearDown()


if __name__ == "__main__":
    unittest.main()
