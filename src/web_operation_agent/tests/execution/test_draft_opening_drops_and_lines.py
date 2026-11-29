"""Core neutral tests for edit-form opening field drops and nested draft line addition."""
from __future__ import annotations

from dataclasses import replace
import json
from types import SimpleNamespace as NS
import unittest

from web_operation_agent.business.errors import BusinessToolRequestError
from web_operation_agent.execution.draft_handoff import add_draft_lines
from web_operation_agent.execution.model_loop import ModelDrivenTurnExecutor
from web_operation_agent.execution.model_loop_contracts import PageActionOutcome
from web_operation_agent.execution.native_submit import NativeSubmitMixin
from web_operation_agent.execution.submit_contract import SubmitConventions
from web_operation_agent.schemas import ActionReceipt, ElementRef, PageObservation


def _conventions():
    return SubmitConventions(
        volatile_keys=frozenset({"updateTime"}),
        record_key="id",
        line_key="id",
        name_key="name",
        epoch_zone=None,
        decode_write=lambda status, body: ("accepted", None),
    )


class _Harness(NativeSubmitMixin):
    def __init__(self, port, form_reader):
        self.native_submit = port
        self._form_reader = form_reader

    def _dispatch(self, s, action, args):
        assert action == "form_model"
        return NS(ok=True, form_data=self._form_reader(args), error_detail="")


class DraftOpeningDropsAndLinesTests(unittest.TestCase):
    def test_detect_opening_field_drops_catches_blanked_visible_field_even_with_withheld_password(self):
        conventions = _conventions()
        loaded_raw = {
            "mode": "update",
            "record_id": "230",
            "title": "编辑",
            "withheld": ["password"],
            "model": {"id": 230, "note": "已回访", "labelIds": [], "password": ""},
            "items": [
                {"prop": "note", "label": "备注", "display": "已回访"},
                {"prop": "labelIds", "label": "关联标签", "display": ""},
            ],
        }
        current_state = [dict(loaded_raw)]
        port = NS(
            contract=lambda: conventions,
            recent_reads=lambda: (),
            prefixes=lambda reads, **kw: ("contacts/profile",),
            read_record=lambda prefixes, rid: {
                "id": 230,
                "note": "旧备注",
                "labelIds": [2],
                "tierName": "标准档",
            },
        )
        harness = _Harness(port, lambda args: current_state[0])
        element = ElementRef(
            "e14",
            "button",
            "确 定",
            "button",
            1,
            {"form_scope": "dialog:1", "form_instance": "inst1", "form_lifetime": "lt1"},
        )
        session = NS(ledger=NS(append=lambda *a, **k: None), step=1)
        turn = {}
        harness.capture_form_baseline(session, turn, element)
        key = harness._form_key(element)
        self.assertEqual(turn["form_opening_dropped_labels"][key], frozenset({"关联标签"}))

        drops = harness.detect_opening_field_drops(session, turn, element, request_text="把备注改成已回访")
        self.assertEqual(len(drops), 1)
        self.assertEqual(drops[0][:3], ("labelIds", "关联标签", [2]))

        # Negated clear wording still refuses the drop.
        negated = harness.detect_opening_field_drops(
            session,
            turn,
            element,
            request_text="不要清空关联标签，只把备注改成已回访",
        )
        self.assertEqual(len(negated), 1)

        # Restoring labelIds in live form clears the drop guard.
        current_state[0] = {**loaded_raw, "model": {**loaded_raw["model"], "labelIds": [2]}}
        self.assertEqual(harness.detect_opening_field_drops(session, turn, element, request_text="把备注改成已回访"), [])

        # Explicitly asking to clear the field skips refusal.
        current_state[0] = dict(loaded_raw)
        self.assertEqual(
            harness.detect_opening_field_drops(session, turn, element, request_text="清空关联标签并把备注改成已回访"),
            [],
        )

    def test_detect_opening_field_drops_works_through_procedure_context(self):
        conventions = _conventions()
        loaded_raw = {
            "mode": "update",
            "record_id": "230",
            "title": "编辑",
            "model": {"id": 230, "note": "已回访", "labelIds": []},
            "items": [
                {"prop": "note", "label": "备注", "display": "已回访"},
                {"prop": "labelIds", "label": "关联标签", "display": ""},
            ],
        }
        element = ElementRef(
            "e14",
            "button",
            "确 定",
            "button",
            1,
            {"form_scope": "dialog:1", "form_instance": "inst1", "form_lifetime": "lt1"},
        )
        obs = PageObservation(1, 1, "http://app.test/contacts/profile", "Profile", [], [element], page_route="/contacts/profile", render_state="ready")
        executor = object.__new__(ModelDrivenTurnExecutor)
        executor.application = NS(descriptor=NS(application_id="contacts"))
        executor.profile = NS(draft_steps=None)
        executor.native_submit = NS(
            contract=lambda: conventions,
            recent_reads=lambda: (),
            prefixes=lambda reads, **kw: ("contacts/profile",),
            read_record=lambda prefixes, rid: {"id": 230, "note": "旧备注", "labelIds": [2]},
        )

        def fake_dispatch(s, action, args, *, navigating=False):
            receipt = ActionReceipt(1, "cmd1", "form_model", args, True, form_data=loaded_raw)
            executor._page_action_outcome = PageActionOutcome("completed", "acknowledged", receipt_json=json.dumps(receipt.to_json()))

        executor._dispatch = fake_dispatch
        op_ctx = NS(require_live=lambda **kw: None)
        session_state = NS(
            step=1,
            cancelled=lambda: False,
            budget=NS(check=lambda: None),
            approvals=NS(context=lambda step, name: op_ctx),
            obs=obs,
            terminal_reason="",
            ledger=NS(append=lambda *a, **k: None),
            receipt=NS(stage=lambda *a, **k: None),
        )
        proc_ctx = executor._procedure_context(session_state, "fill_fields", operation_context=op_ctx, turn={})
        turn = {
            "form_baselines": {("dialog:1", "lt1"): NS(mode="update", model=loaded_raw["model"])},
            "form_record_baselines": {("dialog:1", "lt1"): {"id": 230, "note": "旧备注", "labelIds": [2]}},
        }
        drops = executor.detect_opening_field_drops(proc_ctx, turn, element, request_text="把备注改成已回访")
        self.assertEqual(len(drops), 1)
        self.assertEqual(drops[0][:3], ("labelIds", "关联标签", [2]))
        with self.assertRaises(BusinessToolRequestError):
            proc_ctx.page.execute("form_model", {"ref": "e14", "kind": "restore"})

    def test_add_draft_lines_allows_nested_forms_sharing_scope_and_flags_picker_dialog(self):
        before = PageObservation(
            1,
            1,
            "http://app.test/orders",
            "Orders",
            [],
            [
                ElementRef("e5", "textbox", "", "input", 1, {"form_scope": "dialog:main", "form_instance": "i1", "form_lifetime": "parent_lt", "field": "orderDate", "value": "2026-10-25"}),
                ElementRef("e17", "spinbutton", "", "input", 1, {"form_scope": "dialog:main", "form_instance": "i2", "form_lifetime": "child_lt", "title": "明细第1行·数量", "value": "10"}),
                ElementRef("e73", "button", "+ 添加明细", "button", 1, {"form_scope": "dialog:main", "form_instance": "i1", "form_lifetime": "parent_lt"}),
            ],
            page_route="/orders",
            render_state="ready",
        )
        after = PageObservation(
            1,
            2,
            "http://app.test/orders",
            "Orders",
            [],
            [
                ElementRef("e5", "textbox", "", "input", 2, {"form_scope": "dialog:main", "form_instance": "i1b", "form_lifetime": "parent_lt", "field": "orderDate", "value": "2026-10-25"}),
                ElementRef("e17", "spinbutton", "", "input", 2, {"form_scope": "dialog:main", "form_instance": "i2b", "form_lifetime": "child_lt", "title": "明细第1行·数量", "value": "10"}),
                ElementRef("e27", "spinbutton", "", "input", 2, {"form_scope": "dialog:main", "form_instance": "i2b", "form_lifetime": "child_lt", "title": "明细第2行·数量", "value": ""}),
                ElementRef("e73", "button", "+ 添加明细", "button", 2, {"form_scope": "dialog:main", "form_instance": "i1b", "form_lifetime": "parent_lt"}),
            ],
            page_route="/orders",
            render_state="ready",
        )

        def _ok_click(next_obs):
            receipt = ActionReceipt(1, "cmd1", "click", {"ref": "e73"}, True, observation=next_obs)
            return lambda action, args: (setattr(ctx, "obs", next_obs) or PageActionOutcome(
                "completed", "acknowledged", receipt_json=json.dumps(receipt.to_json())))

        ctx = NS(obs=before, audit=lambda *a, **k: None)
        ctx.page = NS(checkpoint=lambda: None, execute=_ok_click(after))
        self.assertIsNone(add_draft_lines(ctx, "+ 添加明细", 1))

        opened_dialog = PageObservation(
            1,
            2,
            "http://app.test/requests",
            "Requests",
            [],
            [
                *(replace(e, epoch=2) for e in before.elements),
                ElementRef("e90", "textbox", "", "input", 2, {"form_scope": "dialog:picker", "form_instance": "p1", "form_lifetime": "p_lt", "field_label": "物品名称"}),
            ],
            page_route="/requests",
            render_state="ready",
        )
        ctx2 = NS(obs=before, audit=lambda *a, **k: None)
        receipt2 = ActionReceipt(1, "cmd2", "click", {"ref": "e73"}, True, observation=opened_dialog)
        ctx2.page = NS(
            checkpoint=lambda: None,
            execute=lambda action, args: (setattr(ctx2, "obs", opened_dialog) or PageActionOutcome(
                "completed", "acknowledged", receipt_json=json.dumps(receipt2.to_json()))),
        )
        res = add_draft_lines(ctx2, "+ 添加明细", 1)
        self.assertIsNotNone(res)
        self.assertEqual(res.error_code, "picker_dialog_opened")
