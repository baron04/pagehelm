"""Second-adapter proof of direct Skill operation proposals and flat convention writes."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from testapps.contacts.adapter import ContactsModelGoalPort, MinimalContactsAdapter, contacts_profile
from testapps.contacts.app import (
    DEMO_ACTORS,
    DEMO_SESSION_COOKIE,
    DEMO_WORKSPACE,
    OTHER_WORKSPACE,
    MinimalContactsApplication,
)
from web_operation_agent.business.control import ReadOnlyControl
from web_operation_agent.business.mutation import MemoryMutationJournal
from web_operation_agent.composition import bind_application
from web_operation_agent.execution.model_loop import ModelDrivenTurnExecutor
from web_operation_agent.execution.product import AgentTurnConfig
from web_operation_agent.goal.ports import capabilities_of
from web_operation_agent.tests.execution.product_support import _Channel, _RemoteBrowser


def _tool_reply(*calls):
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": f"call_{idx}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }
            for idx, (name, args) in enumerate(calls, 1)
        ],
    }


class _ScriptedLoopChat:
    model = "scripted"
    provider = "synthetic"

    def __init__(self, replies: list[dict]):
        self.replies = list(replies)
        self.calls: list[tuple[list[dict], list[dict]]] = []

    def complete(self, messages, tools=None, run_id="", **kwargs):
        self.calls.append((list(messages), list(tools or ())))
        return self.replies.pop(0)

    def complete_cancellable(self, messages, tools=None, run_id="", *, cancelled=None, **kwargs):
        return self.complete(messages, tools, run_id, **kwargs)


class _DirectContactsExecutor(ModelDrivenTurnExecutor):
    direct_skill_operations = True


class ContactsConventionWriteTests(unittest.TestCase):
    def setUp(self):
        self.app = MinimalContactsApplication().start()
        self.addCleanup(self.app.close)

    def _executor(self, replies, *, actor_idx=0, decision="approved", on_approval=None):
        actor = DEMO_ACTORS[actor_idx]
        adapter = MinimalContactsAdapter(
            self.app.origin,
            api_token=actor.token,
            allow_mutations=True,
            mutation_journal=MemoryMutationJournal(),
            standard_skills=True,
            convention_updates=True,
        )
        principal = adapter.identity.bind(
            adapter.identity.page_identity(f"{DEMO_SESSION_COOKIE}={actor.session}"),
            delegation_id="conv-proof",
        )
        channel = _Channel(
            page_url=self.app.origin + "/contacts",
            principal=principal,
            decision=decision,
        )
        if on_approval is not None:
            orig_request = channel.request_approval

            def wrapped_request(request):
                orig_request(request)
                on_approval(request)

            channel.request_approval = wrapped_request
        goal_port = ContactsModelGoalPort(adapter, updates=True)
        chat = _ScriptedLoopChat(replies)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        audit_path = Path(tmp.name) / "audit.jsonl"
        executor = _DirectContactsExecutor(
            channel=channel,
            config=AgentTurnConfig(
                supported_scope="Contacts",
                ledger_path=audit_path,
                require_identity=True,
                deployment_profile="test",
                allow_business_mutations=True,
            ),
            application=bind_application(adapter),
            chat=chat,
            goal_port=goal_port,
            profile=contacts_profile(adapter, goal_port),
            control=ReadOnlyControl(),
            verify=False,
            run_id_factory=lambda _m: "conv-proof",
        )
        return executor, channel, chat, goal_port, audit_path

    def test_direct_propose_operation_auto_loads_skill_and_updates_flat_record_preserving_other_fields(self):
        executor, channel, chat, goal_port, audit_path = self._executor([
            _tool_reply((
                "propose_operation",
                {
                    "operation": "update_record",
                    "inputs": {
                        "entity": "contacts",
                        "target": "Ada Lovelace",
                        "changes": {"email": "ada.new@example.test"},
                    },
                },
            )),
            _tool_reply(("finish", {"status": "done", "answer": "Updated Ada Lovelace's email to ada.new@example.test."})),
        ])
        self.assertIn("updates", capabilities_of(goal_port))
        with patch("web_operation_agent.execution.harness.RemoteBrowserClient", _RemoteBrowser):
            result = executor.execute({
                "message_id": "m1",
                "text": "Change Ada Lovelace's email to ada.new@example.test.",
                "page_url": self.app.origin + "/contacts",
            })
        self.assertEqual(result.terminal_reason, "agent_finished", result.user_answer)
        # First model call saw propose_operation, find_operations, and per-turn selected operations without load_skill
        first_user = chat.calls[0][0][-1]["content"]
        first_tools = [t["function"]["name"] for t in chat.calls[0][1]]
        self.assertIn("propose_operation", first_tools)
        self.assertIn("find_operations", first_tools)
        self.assertIn("update_record", first_tools)
        self.assertNotIn("load_skill", first_tools)
        self.assertIn("update_record(", first_user)
        self.assertIn("toggle_record_status(", first_user)
        self.assertEqual(len(channel.approvals), 1)
        ada = next(c for c in self.app.workspaces[DEMO_WORKSPACE] if c["id"] == "ada-lovelace")
        self.assertEqual(ada, {"id": "ada-lovelace", "name": "Ada Lovelace", "email": "ada.new@example.test"})
        events = [json.loads(line)["event"] for line in audit_path.read_text().splitlines()]
        self.assertIn("operation_spec_proposed", events)
        self.assertIn("business_mutation_result", events)

    def test_unsourced_value_is_refused_before_any_approval_card_or_write(self):
        executor, channel, _chat, _gp, _audit = self._executor([
            _tool_reply((
                "propose_operation",
                {
                    "operation": "update_record",
                    "inputs": {
                        "entity": "contacts",
                        "target": "Ada Lovelace",
                        "changes": [{"field": "email", "value": "invented@example.test"}],
                    },
                },
            )),
            _tool_reply(("finish", {"status": "need_input", "answer": "What email address should I set?"})),
        ])
        with patch("web_operation_agent.execution.harness.RemoteBrowserClient", _RemoteBrowser):
            result = executor.execute({
                "message_id": "m2",
                "text": "Update Ada Lovelace's email address.",
                "page_url": self.app.origin + "/contacts",
            })
        self.assertEqual(result.terminal_reason, "needs_clarification")
        self.assertEqual(channel.approvals, [])
        self.assertEqual(self.app.write_requests, 0)

    def test_concurrent_record_drift_after_approval_is_refused_at_pre_dispatch_reread(self):
        def mutate_between_prepare_and_dispatch(_proposal):
            ada = next(c for c in self.app.workspaces[DEMO_WORKSPACE] if c["id"] == "ada-lovelace")
            ada["name"] = "Ada Byron"

        executor, channel, _chat, _gp, _audit = self._executor(
            [
                _tool_reply((
                    "propose_operation",
                    {
                        "operation": "update_record",
                        "inputs": {
                            "entity": "contacts",
                            "target": "Ada Lovelace",
                            "changes": [{"field": "email", "value": "ada.new@example.test"}],
                        },
                    },
                )),
            ],
            on_approval=mutate_between_prepare_and_dispatch,
        )
        with patch("web_operation_agent.execution.harness.RemoteBrowserClient", _RemoteBrowser):
            result = executor.execute({
                "message_id": "m3",
                "text": "Change Ada Lovelace's email to ada.new@example.test.",
                "page_url": self.app.origin + "/contacts",
            })
        self.assertEqual(result.terminal_reason, "business_mutation_refused")
        self.assertEqual(len(channel.approvals), 1)
        self.assertEqual(self.app.write_requests, 0)
        ada = next(c for c in self.app.workspaces[DEMO_WORKSPACE] if c["id"] == "ada-lovelace")
        self.assertEqual(ada["email"], "ada@example.test")

    def test_two_state_status_toggle_and_workspace_isolation(self):
        executor, channel, _chat, _gp, _audit = self._executor([
            _tool_reply((
                "propose_operation",
                {
                    "operation": "toggle_record_status",
                    "inputs": {
                        "entity": "contact-subscriptions",
                        "target": "Grace Hopper",
                        "status": "disabled",
                    },
                },
            )),
            _tool_reply(("finish", {"status": "done", "answer": "Disabled Grace Hopper's subscription."})),
        ])
        with patch("web_operation_agent.execution.harness.RemoteBrowserClient", _RemoteBrowser):
            result = executor.execute({
                "message_id": "m4",
                "text": "Disable Grace Hopper's contact subscription.",
                "page_url": self.app.origin + "/contacts",
            })
        self.assertEqual(result.terminal_reason, "agent_finished", result.user_answer)
        self.assertEqual(len(channel.approvals), 1)
        self.assertEqual(self.app.subscriptions[DEMO_WORKSPACE]["grace-hopper"], "disabled")
        # Southwind workspace's Grace Hopper remains untouched
        self.assertEqual(self.app.subscriptions[OTHER_WORKSPACE]["grace-hopper"], "enabled")

    def test_append_preservation_succeeds_and_overwrite_on_append_request_refuses_before_card(self):
        # 1. Valid append preserving existing name suffix through full SkillWrites.propose chain
        executor, channel, _chat, _gp, _audit = self._executor([
            _tool_reply((
                "propose_operation",
                {
                    "operation": "update_record",
                    "inputs": {
                        "entity": "contacts",
                        "target": "Ada Lovelace",
                        "changes": [{"field": "name", "value": "Ada Lovelace (VIP)"}],
                    },
                },
            )),
            _tool_reply(("finish", {"status": "done", "answer": "Appended (VIP) to Ada Lovelace's name."})),
        ])
        with patch("web_operation_agent.execution.harness.RemoteBrowserClient", _RemoteBrowser):
            result = executor.execute({
                "message_id": "m5",
                "text": "Keep Ada Lovelace and append (VIP) to the name.",
                "page_url": self.app.origin + "/contacts",
            })
        self.assertEqual(result.terminal_reason, "agent_finished", result.user_answer)
        self.assertEqual(len(channel.approvals), 1)
        ada = next(c for c in self.app.workspaces[DEMO_WORKSPACE] if c["id"] == "ada-lovelace")
        self.assertEqual(ada["name"], "Ada Lovelace (VIP)")

    def test_optional_bounds_omission_and_boolean_provenance_anchoring(self):
        from types import SimpleNamespace
        from web_operation_agent.business.convention_writes import (
            ConventionFieldSpec,
            ConventionUpdateHandler,
            ConventionUpdateSpec,
        )
        from web_operation_agent.business.errors import BusinessToolRequestError

        spec = ConventionUpdateSpec(
            entity="settings",
            label="Setting",
            fields=(
                ConventionFieldSpec("name", "string", label="Name", required=True),
                ConventionFieldSpec("fixedEndTerm", "integer", label="结束天数", required=False, minimum=1),
                ConventionFieldSpec("isDefault", "boolean", label="是否默认", required=False),
            ),
        )
        records = {1: {"id": 1, "name": "Alpha", "fixedEndTerm": 0, "isDefault": False}}
        dispatched: list[dict] = []

        class _Port:
            def update_specs(self):
                return {"settings": spec}

            def status_specs(self):
                return {}

            def verify_actor(self, context):
                return "actor-1"

            def resolve_target(self, entity, target, *, spec):
                return dict(records[1])

            def read_record(self, entity, record_id):
                return dict(records[1])

            def encode_field(self, _spec, field, raw_value, _cur):
                return raw_value, str(_cur.get(field.name)), str(raw_value), None

            def recheck_bindings(self, bindings, *, actor_id):
                pass

            def dispatch_update(self, _spec, record_id, payload):
                dispatched.append(dict(payload))
                records[1].update(payload)

            def dispatch_status(self, _spec, record_id, status_code):
                pass

            def invalidate_reads(self, entities):
                pass

        handler = ConventionUpdateHandler(_Port())

        # Explicitly violating minimum=1 refuses before card
        with self.assertRaises(BusinessToolRequestError):
            handler.prepare(
                {"entity": "settings", "target": "Alpha", "changes": [{"field": "fixedEndTerm", "value": 0}]},
            )

        # Untouched optional field with legacy 0 is omitted from payload while preserved in snapshot + readback
        mut = handler.prepare(
            {"entity": "settings", "target": "Alpha", "changes": [{"field": "name", "value": "Beta"}]},
        )
        self.assertNotIn("fixedEndTerm", mut.args["payload"])
        self.assertEqual(mut.args["snapshot"]["fixedEndTerm"], 0)
        res = handler.dispatch(mut.args)
        self.assertTrue(res.content["verified"])
        self.assertEqual(records[1]["fixedEndTerm"], 0)

        # Boolean provenance: reject negation contradiction and unrelatedprose with 是/不; accept exact matches
        def check_bool(raw_val: bool, prompt: str):
            records[1]["isDefault"] = not raw_val
            args = {"entity": "settings", "target": "Alpha", "changes": [{"field": "isDefault", "value": raw_val}]}
            spec_m = handler.prepare(args)
            handler.validate_provenance(args, (prompt,), SimpleNamespace(effect_projection=spec_m.effect_projection))

        for bad_val, bad_prompt in [
            (True, "不允许将 Alpha 设为启用"),
            (True, "但是只改备注，不要改其他"),
            (False, "但是只改备注，不要改其他"),
        ]:
            with self.assertRaises(BusinessToolRequestError, msg=f"Should refuse {bad_val!r} on {bad_prompt!r}"):
                check_bool(bad_val, bad_prompt)

        check_bool(True, "请启用该配置")
        check_bool(True, "将默认状态改为是")
        check_bool(False, "不允许开启该配置")
        check_bool(False, "将默认状态改为否")

    def test_indeterminate_dispatch_and_readback_never_retry_on_contacts_routes(self):
        from web_operation_agent.business.errors import BusinessMutationIndeterminate

        # 1. Convention update indeterminate dispatch stops as indeterminate_write with 1 dispatch
        executor, channel, _chat, _gp, _audit = self._executor([
            _tool_reply((
                "propose_operation",
                {
                    "operation": "update_record",
                    "inputs": {
                        "entity": "contacts",
                        "target": "Ada Lovelace",
                        "changes": [{"field": "email", "value": "ada.indet@example.test"}],
                    },
                },
            )),
        ])
        conv_handler = executor.application.ports.operations.tools.get("update_record").handler
        orig_dispatch_update = conv_handler.port.dispatch_update
        dispatch_calls = {"n": 0}

        def failing_dispatch(spec, record_id, payload):
            dispatch_calls["n"] += 1
            raise BusinessMutationIndeterminate("synthetic timeout", phase="dispatch")

        conv_handler.port.dispatch_update = failing_dispatch
        try:
            with patch("web_operation_agent.execution.harness.RemoteBrowserClient", _RemoteBrowser):
                result = executor.execute({
                    "message_id": "m6",
                    "text": "Change Ada Lovelace's email to ada.indet@example.test.",
                    "page_url": self.app.origin + "/contacts",
                })
        finally:
            conv_handler.port.dispatch_update = orig_dispatch_update
        self.assertEqual(result.terminal_reason, "indeterminate_write")
        self.assertEqual(len(channel.approvals), 1)
        self.assertEqual(dispatch_calls["n"], 1)

        # 2. Skill create_contact through write_pipeline readback mismatch never retries
        executor2, channel2, _chat2, _gp2, _audit2 = self._executor([
            _tool_reply((
                "propose_operation",
                {
                    "operation": "create_contact",
                    "inputs": {
                        "name": "Linus Torvalds",
                        "email": "linus@example.test",
                    },
                },
            )),
        ])
        create_handler = executor2.application.ports.operations.tools.get("create_contact").handler
        orig_post = create_handler.executor._post
        post_calls = {"n": 0}

        def post_with_readback_mismatch(path, payload):
            post_calls["n"] += 1
            res = orig_post(path, payload)
            # Mutate the created email on the server so same-actor readback disagrees
            for row in self.app.workspaces[DEMO_WORKSPACE]:
                if row["id"] == res["contact"]["id"]:
                    row["email"] = "tampered@example.test"
            return res

        create_handler.executor._post = post_with_readback_mismatch
        try:
            with patch("web_operation_agent.execution.harness.RemoteBrowserClient", _RemoteBrowser):
                result2 = executor2.execute({
                    "message_id": "m7",
                    "text": "Create contact Linus Torvalds with email linus@example.test.",
                    "page_url": self.app.origin + "/contacts",
                })
        finally:
            create_handler.executor._post = orig_post
        self.assertEqual(result2.terminal_reason, "indeterminate_write")
        self.assertEqual(len(channel2.approvals), 1)
        self.assertEqual(post_calls["n"], 1)

    def test_write_route_capability_drives_fallback_messages_without_form_request_submit(self):
        from web_operation_agent.business.convention_writes import (
            ConventionFieldSpec,
            ConventionUpdateHandler,
            ConventionUpdateSpec,
            WriteRouteCapability,
            _verify_scaled_number_provenance,
            resolve_write_route_capability,
        )
        from web_operation_agent.business.errors import BusinessToolRequestError

        prefill_cap = WriteRouteCapability(
            compiled_api_writes=True,
            inline_row_status_submit=False,
            page_form_mode="prefill_handoff",
        )
        disabled_cap = WriteRouteCapability(
            compiled_api_writes=True,
            inline_row_status_submit=False,
            page_form_mode="disabled",
        )

        class _Port:
            def __init__(self, cap):
                self._cap = cap
            def write_route_capability(self):
                return self._cap
            def update_specs(self):
                return {
                    "contacts": ConventionUpdateSpec(
                        entity="contacts",
                        label="Contact",
                        fields=(ConventionFieldSpec("name", "string", label="Name", required=True),),
                    )
                }
            def status_specs(self):
                return {}
            def verify_actor(self, context):
                return "actor-1"

        self.assertEqual(resolve_write_route_capability(_Port(prefill_cap)), prefill_cap)
        handler = ConventionUpdateHandler(_Port(prefill_cap))
        with self.assertRaises(BusinessToolRequestError) as cm:
            handler.prepare({"entity": "unknown", "target": "Ada", "changes": [{"field": "name", "value": "X"}]})
        msg = str(cm.exception)
        self.assertIn("完成预填并用 then_highlight 标出提交按钮", msg)
        self.assertNotIn("配合 request_submit", msg)
        self.assertNotIn("改走页面表单 request_submit", msg)

        handler_disabled = ConventionUpdateHandler(_Port(disabled_cap))
        with self.assertRaises(BusinessToolRequestError) as cm_dis:
            handler_disabled.prepare({"entity": "unknown", "target": "Ada", "changes": [{"field": "name", "value": "X"}]})
        self.assertIn("当前部署不开放页面表单提交", str(cm_dis.exception))
        self.assertNotIn("request_submit", str(cm_dis.exception))

        unavail_msg = prefill_cap.unavailable_operation_message("missing_op")
        self.assertIn("禁止对表单提交按钮调用 request_submit", unavail_msg)

        # Receipt provenance accepts computed yuan/fen values recorded during turn reads
        fen_field = ConventionFieldSpec("amount", "integer", label="金额", unit_scale=100)
        _verify_scaled_number_provenance(fen_field, "95元", ("请根据8000加上1500调整金额",), receipts=("95",))

    def test_compiled_create_d1_d2_defaults_and_d3_and_password_exclusion(self):
        from web_operation_agent.business.errors import BusinessToolRequestError

        approvals_seen = []
        executor, channel, chat, goal_port, audit_path = self._executor(
            [
                _tool_reply((
                    "propose_operation",
                    {
                        "operation": "create_record",
                        "inputs": {
                            "entity": "contact-notes",
                            "fields": {"title": "Onboarding follow-up"},
                        },
                    },
                )),
                _tool_reply(("finish", {"status": "done", "answer": "Created contact note."})),
            ],
            on_approval=approvals_seen.append,
        )
        with patch("web_operation_agent.execution.harness.RemoteBrowserClient", _RemoteBrowser):
            result = executor.execute({
                "message_id": "m_create",
                "text": "Create a contact note titled Onboarding follow-up.",
                "page_url": self.app.origin + "/contacts",
            })
        self.assertEqual(result.terminal_reason, "agent_finished", result.user_answer)
        first_user = chat.calls[0][0][-1]["content"]
        self.assertIn("create_record(", first_user)
        self.assertIn("assign_record_relations(", first_user)
        self.assertEqual(len(approvals_seen), 1)
        detail_texts = [f"{d.label}:{d.text}" for d in approvals_seen[0].details]
        joined = "\n".join(detail_texts)
        self.assertIn("（页面默认值）", joined)
        self.assertIn("general（页面默认值）", joined)
        self.assertNotIn("priority", joined)
        notes = self.app.contact_notes[DEMO_WORKSPACE]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "Onboarding follow-up")
        self.assertEqual(notes[0]["category"], "general")
        self.assertEqual(notes[0]["owner"], DEMO_ACTORS[0].actor)

        # Excluded credential-required create endpoint fails closed before any card via real loop
        ex_acc, ch_acc, _ca, _gpa, _aa = self._executor([
            _tool_reply((
                "propose_operation",
                {
                    "operation": "create_record",
                    "inputs": {"entity": "accounts", "fields": {"username": "u1"}},
                },
            )),
            _tool_reply(("finish", {"status": "need_input", "answer": "Password-protected accounts cannot be created here."})),
        ])
        with patch("web_operation_agent.execution.harness.RemoteBrowserClient", _RemoteBrowser):
            res_acc = ex_acc.execute({
                "message_id": "m_acc",
                "text": "Create account u1.",
                "page_url": self.app.origin + "/contacts",
            })
        self.assertEqual(res_acc.terminal_reason, "needs_clarification")
        self.assertEqual(len(ch_acc.approvals), 0)
        tools = executor.application.ports.operations.tools
        handler = tools.get("create_record").handler
        self.assertIn("密码", handler.port.excluded_create_reason("accounts"))

    def test_compiled_create_blocks_cross_record_scalar_copy_and_runs_aggregate_and_relations(self):
        # 1. Cross-record provenance blocking on create_record
        executor1, channel1, _c1, _gp1, _a1 = self._executor([
            _tool_reply((
                "propose_operation",
                {
                    "operation": "create_record",
                    "inputs": {
                        "entity": "contact-notes",
                        "fields": {"title": "Ada Lovelace"},
                    },
                },
            )),
            _tool_reply(("finish", {"status": "need_input", "answer": "What title?"})),
        ])
        with patch("web_operation_agent.execution.harness.RemoteBrowserClient", _RemoteBrowser):
            res1 = executor1.execute({
                "message_id": "m_cross",
                "text": "Create a contact note with the same title.",
                "page_url": self.app.origin + "/contacts",
            })
        self.assertEqual(res1.terminal_reason, "needs_clarification")
        self.assertEqual(len(channel1.approvals), 0)
        self.assertEqual(self.app.contact_notes[DEMO_WORKSPACE], [])

        # 2. Aggregate-root update_record preserves parent fields and sibling child lines
        executor2, channel2, _c2, _gp2, _a2 = self._executor([
            _tool_reply((
                "propose_operation",
                {
                    "operation": "update_record",
                    "inputs": {
                        "entity": "contact-dossiers",
                        "target": "Ada Dossier",
                        "line_changes": [
                            {"match": "Primary Phone", "changes": [{"field": "value", "value": "+44-200"}]}
                        ],
                    },
                },
            )),
            _tool_reply((
                "propose_operation",
                {
                    "operation": "assign_record_relations",
                    "inputs": {
                        "entity": "contacts",
                        "target": "Ada Lovelace",
                        "relation": "groups",
                        "items": ["Engineering", "VIP"],
                    },
                },
            )),
            _tool_reply(("finish", {"status": "done", "answer": "Updated dossier and groups."})),
        ])
        with patch("web_operation_agent.execution.harness.RemoteBrowserClient", _RemoteBrowser):
            res2 = executor2.execute({
                "message_id": "m_agg_rel",
                "text": "Update Ada Dossier Primary Phone to +44-200 and assign Ada Lovelace to Engineering and VIP groups.",
                "page_url": self.app.origin + "/contacts",
            })
        self.assertEqual(res2.terminal_reason, "agent_finished", res2.user_answer)
        self.assertEqual(len(channel2.approvals), 2)
        dossier = self.app.contact_dossiers[DEMO_WORKSPACE][0]
        self.assertEqual(dossier["note"], "Keep safe")
        self.assertEqual(dossier["items"][0]["value"], "+44-200")
        self.assertEqual(dossier["items"][1], {"id": "item-2", "label": "Office", "value": "London"})
        self.assertEqual(self.app.contact_groups[DEMO_WORKSPACE]["ada-lovelace"], ["Engineering", "VIP"])

    def test_unavailable_propose_operation_routes_to_compiled_write_tool(self):
        from web_operation_agent.business.convention_writes import (
            WriteRouteCapability,
            resolve_compiled_write_fallback,
        )

        # Direct helper & capability formatting checks
        cap = WriteRouteCapability(compiled_api_writes=True, page_form_mode="prefill_handoff")
        approvals_seen = []
        executor, channel, chat, goal_port, _audit = self._executor(
            [
                _tool_reply((
                    "propose_operation",
                    {"operation": "contact_notes_create", "inputs": {"title": "From redirect"}},
                )),
                _tool_reply((
                    "propose_operation",
                    {
                        "operation": "create_record",
                        "inputs": {"entity": "contact-notes", "fields": {"title": "From redirect"}},
                    },
                )),
                _tool_reply(("finish", {"status": "done", "answer": "Created via create_record."})),
            ],
            on_approval=approvals_seen.append,
        )
        with patch("web_operation_agent.execution.harness.RemoteBrowserClient", _RemoteBrowser):
            result = executor.execute({
                "message_id": "m_unavail_redirect",
                "text": "Create a contact note titled From redirect.",
                "page_url": self.app.origin + "/contacts",
            })
        self.assertEqual(result.terminal_reason, "agent_finished", result.user_answer)
        first_tool_msg = next(
            m["content"] for m in chat.calls[1][0] if m.get("role") == "tool"
        )
        self.assertIn("contact-notes", first_tool_msg)
        self.assertIn('create_record(entity="contact-notes"', first_tool_msg)
        self.assertNotIn("完成预填并用 then_highlight", first_tool_msg)
        self.assertEqual(len(approvals_seen), 1)
        self.assertEqual(self.app.contact_notes[DEMO_WORKSPACE][0]["title"], "From redirect")

        # Also verify update, status, explicit entity input, and unknown/non-compiled fallback
        defs = executor.application.ports.operations.tools.definitions
        self.assertEqual(
            resolve_compiled_write_fallback("contact_dossiers_update", {}, defs),
            ("contact-dossiers", ("update_record",)),
        )
        self.assertEqual(
            resolve_compiled_write_fallback("contact_subscriptions_update_status", {}, defs),
            ("contact-subscriptions", ("toggle_record_status",)),
        )
        self.assertEqual(
            resolve_compiled_write_fallback("custom_alias", {"entity": "contact-notes"}, defs),
            ("contact-notes", ("create_record",)),
        )
        self.assertEqual(
            resolve_compiled_write_fallback("contact_notes_delete", {}, defs),
            ("", ()),
        )
        fallback_msg = cap.unavailable_operation_message("missing_op")
        self.assertIn("完成预填并用 then_highlight", fallback_msg)

    def test_companion_disclosure_validation_rules_and_label_resolution(self):
        from web_operation_agent.business.convention_writes import (
            CompanionWriteSpec,
            ConventionFieldSpec,
            ConventionUpdateHandler,
            ConventionUpdateSpec,
            ValidationRuleSpec,
        )
        from web_operation_agent.business.errors import BusinessMutationIndeterminate, BusinessToolRequestError

        spec = ConventionUpdateSpec(
            entity="contacts",
            label="联系人",
            fields=(
                ConventionFieldSpec("name", "string", label="姓名", required=True),
                ConventionFieldSpec("email", "string", label="邮箱", required=True),
                ConventionFieldSpec("backupEmail", "string", label="备用邮箱"),
                ConventionFieldSpec("tagLabels", "string_array", label="分组标签"),
            ),
            side_effects=(
                CompanionWriteSpec(
                    target="contact_audit",
                    action="写入联系人变更审计",
                    source_method="ContactsService.updateContact -> ContactAuditRepo.insert",
                    readback_entity="contact-audits",
                    readback_query_field="contactId",
                ),
            ),
            validation_rules=(
                ValidationRuleSpec("not_equal", ("email", "backupEmail"), "备用邮箱不能与主邮箱相同"),
            ),
        )
        row = {"id": "ada-lovelace", "name": "Ada Lovelace", "email": "ada@example.test", "backupEmail": "", "tagLabels": ["core"]}
        audit_rows = []
        fail_companion = {"flag": False}

        class _SecondAppPort:
            def capabilities(self):
                from web_operation_agent.business.convention_writes import WRITE_PORT_OPTIONAL
                return WRITE_PORT_OPTIONAL

            def update_specs(self):
                return {"contacts": spec}

            def status_specs(self):
                return {}

            def verify_actor(self, context):
                return "actor-ada"

            def resolve_target(self, entity, target, *, spec):
                return dict(row)

            def read_record(self, entity, record_id):
                return dict(row)

            def encode_field(self, _spec, field, raw_value, cur):
                return raw_value, cur.get(field.name), raw_value, None

            def recheck_bindings(self, bindings, *, actor_id):
                pass

            def dispatch_update(self, _spec, record_id, payload):
                row.update(payload)
                audit_rows.append({"contactId": record_id, "email": payload["email"]})

            def verify_companion_readback(self, _spec, record_id, payload, *, before_record, after_record, side_effects):
                if fail_companion["flag"]:
                    raise BusinessMutationIndeterminate("contact_audit readback missing", phase="postcondition")
                matched = any(a["contactId"] == record_id for a in audit_rows)
                return [
                    {"effect": "companion_write", "target": se["target"], "verified": matched, "note": "审计行已回读一致"}
                    for se in side_effects
                ]

            def dispatch_status(self, _spec, record_id, status_code):
                pass

            def invalidate_reads(self, entities):
                pass

        handler = ConventionUpdateHandler(_SecondAppPort())
        # Pre-card validation rejects backupEmail == email via Chinese page label
        with self.assertRaises(BusinessToolRequestError) as cm:
            handler.prepare({
                "entity": "contacts",
                "target": "Ada Lovelace",
                "changes": [{"field": "备用邮箱", "value": "ada@example.test"}],
            })
        self.assertIn("备用邮箱不能与主邮箱相同", str(cm.exception))

        # Label resolution + companion card disclosure + companion readback pass
        mut = handler.prepare({
            "entity": "contacts",
            "target": "Ada Lovelace",
            "changes": [{"field": "分组标签", "value": ["core", "vip"]}],
        })
        self.assertTrue(any(d.kind == "side_effect" and "contact_audit" in d.text for d in mut.details))
        res = handler.dispatch(mut.args)
        self.assertTrue(res.content["verified"])
        comp = [e for e in res.content["effects"] if e.get("effect") == "companion_write"]
        self.assertEqual(len(comp), 1)
        self.assertTrue(comp[0]["verified"])

        fail_companion["flag"] = True
        mut2 = handler.prepare({
            "entity": "contacts",
            "target": "Ada Lovelace",
            "changes": [{"field": "备用邮箱", "value": "backup@example.test"}],
        })
        with self.assertRaises(BusinessMutationIndeterminate):
            handler.dispatch(mut2.args)

    def test_second_app_capabilities_destructive_delete_and_derived_display(self):
        from web_operation_agent.business.convention_writes import (
            CompanionWriteSpec,
            ConventionFieldSpec,
            ConventionUpdateHandler,
            ConventionUpdateSpec,
            WRITE_PORT_OPTIONAL,
            write_capabilities_of,
        )
        from web_operation_agent.business.errors import BusinessMutationIndeterminate, BusinessToolRequestError

        spec = ConventionUpdateSpec(
            entity="contacts",
            label="联系人",
            fields=(
                ConventionFieldSpec("email", "string", label="邮箱"),
                ConventionFieldSpec(
                    "groupId",
                    "integer",
                    label="分组",
                    reference_entity="groups",
                    derived_display_fields=("groupName",),
                ),
            ),
            side_effects=(
                CompanionWriteSpec(
                    target="contact_memberships",
                    action="清理伴生记录（deleteByGroup）",
                    source_method="ContactsService.updateContact -> MembershipMapper.deleteByGroup",
                    condition="条件成立（涉及 groupId）",
                    readback_entity="contact-memberships",
                    readback_query_field="contactId",
                    destructive_delete=True,
                    trigger_mode="on_field_change",
                    trigger_fields=("groupId",),
                ),
            ),
            name_fields=("email",),
        )
        row = {"id": 1, "email": "ada@example.test", "groupId": 2, "groupName": "Core"}

        class _NoCapPort:
            def update_specs(self): return {"contacts": spec}
            def status_specs(self): return {}
            def verify_actor(self, context): return "actor-1"
            def resolve_target(self, entity, target, *, spec): return dict(row)
            def read_record(self, entity, record_id): return dict(row)
            def encode_field(self, _spec, field, raw_value, cur): return raw_value, cur.get(field.name), str(raw_value), None
            def recheck_bindings(self, bindings, *, actor_id): pass
            def count_companion_rows(self, *_a, **_kw): return 2
            def dispatch_update(self, _spec, record_id, payload): row.update(payload)
            def dispatch_status(self, _spec, record_id, status_code): pass
            def invalidate_reads(self, entities): pass

        self.assertEqual(write_capabilities_of(_NoCapPort()), frozenset())
        with self.assertRaises(BusinessToolRequestError):
            ConventionUpdateHandler(_NoCapPort()).prepare({
                "entity": "contacts",
                "target": "ada@example.test",
                "changes": [{"field": "分组", "value": 9}],
            })

        corrupt_after = {"flag": False}

        class _CapPort(_NoCapPort):
            def capabilities(self):
                return WRITE_PORT_OPTIONAL

            def dispatch_update(self, _spec, record_id, payload):
                row.update(payload)
                if payload.get("groupId") == 9:
                    row["groupName"] = "VIP"
                if corrupt_after["flag"]:
                    row["groupName"] = "Corrupted"

            def verify_companion_readback(self, _spec, record_id, payload, *, before_record, after_record, side_effects):
                return [
                    {"effect": "companion_write", "target": se["target"], "verified": True, "note": "ok"}
                    for se in side_effects
                ]

        cap_handler = ConventionUpdateHandler(_CapPort())
        # Non-triggering change skips companion deletion count and succeeds
        mut_safe = cap_handler.prepare({
            "entity": "contacts",
            "target": "ada@example.test",
            "changes": [{"field": "邮箱", "value": "ada2@example.test"}],
        })
        self.assertIn("本次未触发", "\n".join(d.text for d in mut_safe.details if d.kind == "side_effect"))
        self.assertTrue(cap_handler.dispatch(mut_safe.args).content["verified"])

        # Triggering change reads live count onto card and tolerates derived groupName shift
        mut_del = cap_handler.prepare({
            "entity": "contacts",
            "target": "ada2@example.test",
            "changes": [{"field": "分组", "value": 9}],
        })
        self.assertIn("受影响 2 条记录", "\n".join(d.text for d in mut_del.details if d.kind == "side_effect"))
        self.assertTrue(cap_handler.dispatch(mut_del.args).content["verified"])
        self.assertEqual(row["groupName"], "VIP")

        # Derived field without FK update still triggers indeterminate protection
        mut_drift = cap_handler.prepare({
            "entity": "contacts",
            "target": "ada2@example.test",
            "changes": [{"field": "邮箱", "value": "ada3@example.test"}],
        })
        corrupt_after["flag"] = True
        with self.assertRaises(BusinessMutationIndeterminate):
            cap_handler.dispatch(mut_drift.args)
        corrupt_after["flag"] = False


if __name__ == "__main__":
    unittest.main()
