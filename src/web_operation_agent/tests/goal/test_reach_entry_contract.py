"""Form drafts keep their scope, enter a date into a time control once, and bound plan words."""
from types import SimpleNamespace
import unittest

from web_operation_agent.business.runtime import FormDraft, FormDraftField
from web_operation_agent.business.tools.contracts import validate_form_scope
from web_operation_agent.execution.form_tools import apply_form_draft
from web_operation_agent.goal.ports import FormPlan
from web_operation_agent.schemas import ActionReceipt, ElementRef, PageObservation


SCOPE = "form_instance:9f2c1a7e-0000-4000-8000-000000000001"


class DatesAndScopes(unittest.TestCase):
    def run_date(self, behaviour):
        values, calls = {"v": ""}, []

        def execute(action, args):
            calls.append((action, args["fields"][0]["value"] if action == "handoff_form" else args.get("value")))
            if action == "fill":
                given = args["value"]
                values["v"] = {"keeps": given, "completes": given + " 00:00:00" if len(given) == 10 else given,
                               "needs_time": given if len(given) > 10 else ""}[behaviour]
            epoch = len(calls) + 1
            return ActionReceipt(1, "c" + str(epoch), action, {}, True, observation=PageObservation(
                schema_version=1, epoch=epoch, url="https://app.test/leave/create", title="t", landmarks=[],
                render_state="ready", elements=[
                    ElementRef("e1", "combobox", "开始时间", "input", epoch,
                               {"field_label": "开始时间", "form_scope": SCOPE, "value": values["v"]}),
                    ElementRef("e2", "button", "确 定", "button", epoch, {"form_scope": SCOPE})]))

        session = SimpleNamespace(
            _cancel_requested=lambda: False, _browser_attempts=0, page_actions=0,
            _approvals=SimpleNamespace(confirm_operation=lambda *a, **k: ("", ""), settle_operation=lambda: None),
            _writes=SimpleNamespace(write_outcome=lambda *a, **k: {"state": "not_written"},
                                    settle_write=lambda write: ("", "")),
            ledger=SimpleNamespace(append=lambda *a, **k: None), browser=SimpleNamespace(execute=execute))
        draft = FormDraft("/leave/create", (FormDraftField("start", "开始时间", "2026-10-20", "combobox",
                                                           binding="label"),),
                          control_scope=SCOPE, submit_label="确 定")
        _, reason, _ = apply_form_draft(session, draft, execute("observe", {}).observation, 1)
        handed = [value for action, value in calls if action == "handoff_form"]
        return reason, [value for action, value in calls if action == "fill"], handed

    def test_a_form_scope_named_by_its_lifetime_is_a_scope(self):
        validate_form_scope(SCOPE, "确 定", label_binding=True)
        for bad in ("form_instance:", "form_instance:a b", "window:x"):
            with self.assertRaises(ValueError):
                validate_form_scope(bad, "确 定", label_binding=True)

    def test_a_control_that_keeps_a_time_gets_the_date_at_midnight_once(self):
        # (what was typed, the value the handoff then agrees with the page on)
        self.assertEqual(self.run_date("keeps"), ("", ["2026-10-20"], ["2026-10-20"]))
        self.assertEqual(self.run_date("completes"), ("", ["2026-10-20"], ["2026-10-20 00:00:00"]))
        self.assertEqual(self.run_date("needs_time"),
                         ("", ["2026-10-20", "2026-10-20 00:00:00"], ["2026-10-20 00:00:00"]))

    def test_form_plan_words_are_bounded(self):
        with self.assertRaises(ValueError):
            FormPlan("ref", (("k", "v"),), title="x" * 201)
        with self.assertRaises(ValueError):
            FormPlan("ref", (("k", "v"),), record=7)


if __name__ == "__main__":
    unittest.main()
