"""Control-plane witnessing and read-only write-guard invariants in WriteWatch."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from web_operation_agent.business.controlplane import ControlPlaneError
from web_operation_agent.business.writes import PRE_DISPATCH_ERRORS, WriteWatch
from web_operation_agent.execution.grounding import (
    WRITE_NONE,
    WRITE_PERMITTED,
    WRITE_REFUSED,
    WRITE_UNKNOWN,
)
from web_operation_agent.schemas import ActionReceipt
from web_operation_agent.state.ledger import SessionLedger
from web_operation_agent.tests.support.execution import _Control, _page

PERMIT = {
    "event": "permit_consumed",
    "method": "POST",
    "webapp": "ordermgr",
    "uri": "addShippingAddress",
    "permit_id": "p-1",
}
REFUSAL = {
    "event": "write_blocked",
    "method": "POST",
    "webapp": "ordermgr",
    "uri": "updateOrderContactMech",
}


def _receipt(
    action: str = "click",
    *,
    ok: bool = True,
    error_code: str = "",
    write_guard_held: bool = False,
) -> ActionReceipt:
    return ActionReceipt(
        schema_version=1,
        command_id="cmd-1",
        action=action,
        args_echo={},
        ok=ok,
        error_code=error_code,
        url_before="http://app/a",
        url_after="http://app/b",
        navigated=ok,
        write_guard_held=write_guard_held,
        observation=_page(1),
    )


class LateDecisions(unittest.TestCase):
    def _watch(self, windows, *, write_guard_declared: bool = False, unreadable_after: int | None = None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ledger = SessionLedger(Path(tmp.name) / "audit.jsonl", "run-1")
        control = _Control(windows, unreadable_after=unreadable_after)
        watch = WriteWatch(
            control=control,
            ledger=ledger,
            run_id="run-1",
            write_guard_declared=write_guard_declared,
        )
        watch.begin_control()
        watch.start_observing()
        return watch, control, ledger

    def test_late_permit_after_observe_becomes_uncertain(self):
        watch, _, _ = self._watch([[], [PERMIT]])
        out = watch.write_outcome(_receipt("observe"), step=1)
        self.assertEqual(out["state"], WRITE_UNKNOWN)
        self.assertIn("late write permission", out["detail"])
        self.assertEqual(watch.settle_write(out)[0], "indeterminate_write")

    def test_mixed_permit_and_refusal_in_one_window_is_uncertain(self):
        watch, _, _ = self._watch([[], [PERMIT, REFUSAL]])
        out = watch.write_outcome(_receipt("click"), step=1)
        self.assertEqual(out["state"], WRITE_UNKNOWN)
        self.assertIn("partial change", out["detail"])
        self.assertEqual(watch.settle_write(out)[0], "indeterminate_write")
        self.assertTrue(watch.uncertain_write)

    def test_refusal_while_a_permit_is_pending_becomes_uncertain(self):
        watch, _, _ = self._watch([[], [PERMIT], [REFUSAL]])
        first = watch.write_outcome(_receipt("click"), step=1)
        self.assertEqual(first["state"], WRITE_PERMITTED)
        self.assertEqual(watch.settle_write(first), ("", ""))
        second = watch.write_outcome(_receipt("observe"), step=2)
        self.assertEqual(second["state"], WRITE_UNKNOWN)
        self.assertEqual(watch.write_refusals, 1)

    def test_control_plane_error_distinguishes_idle_from_pending_or_awaiting_write(self):
        idle_watch, _, _ = self._watch([[]], unreadable_after=1)
        idle_out = idle_watch.write_outcome(_receipt("observe"), step=1)
        self.assertEqual(idle_out["state"], "control_error")
        self.assertEqual(idle_watch.settle_write(idle_out)[0], "control_plane_error")

        awaiting_watch, _, _ = self._watch([[]], unreadable_after=1)
        awaiting_watch.expect_decision(True)
        awaiting_out = awaiting_watch.write_outcome(_receipt("click"), step=1)
        self.assertEqual(awaiting_out["state"], WRITE_UNKNOWN)
        self.assertEqual(awaiting_watch.settle_write(awaiting_out)[0], "indeterminate_write")

        pending_watch, _, _ = self._watch([[], [PERMIT]], unreadable_after=2)
        pending_watch.write_outcome(_receipt("click"), step=1)
        pending_out = pending_watch.write_outcome(_receipt("observe"), step=2)
        self.assertEqual(pending_out["state"], WRITE_UNKNOWN)
        pending_watch.mark_control_unavailable()
        self.assertIn("control evidence unavailable", pending_watch.uncertain_write)

    def test_pre_dispatch_errors_stay_safe_while_ambiguous_failures_stay_uncertain(self):
        for code in sorted(PRE_DISPATCH_ERRORS):
            with self.subTest(pre_dispatch=code):
                watch, _, _ = self._watch([[], []])
                out = watch.write_outcome(_receipt("click", ok=False, error_code=code), step=1)
                self.assertEqual(out["state"], WRITE_NONE)
                self.assertEqual(watch.settle_write(out), ("", ""))

        for code in ("navigation_timeout", "element_not_actionable", "page_error", ""):
            with self.subTest(ambiguous=code):
                watch, _, _ = self._watch([[], []])
                out = watch.write_outcome(_receipt("click", ok=False, error_code=code), step=1)
                self.assertEqual(out["state"], WRITE_UNKNOWN)
                self.assertEqual(watch.settle_write(out)[0], "indeterminate_write")

    def test_late_decision_arriving_in_refresh_control_marks_uncertain_write(self):
        watch, control, ledger = self._watch([[], [PERMIT]])
        watch.write_outcome(_receipt("click"), step=1)
        control._events.append(REFUSAL)
        watch.refresh_control()
        self.assertTrue(watch.uncertain_write)
        self.assertEqual(watch.write_refusals, 1)
        self.assertEqual(len(ledger.of_kind("write_reconciled")), 1)

    def test_refresh_control_rejects_rewound_trace_counts(self):
        watch, control, _ = self._watch([[], [PERMIT]])
        watch.write_outcome(_receipt("click"), step=1)
        control._events.clear()
        with self.assertRaisesRegex(ControlPlaneError, "rewound"):
            watch.refresh_control()

    def test_a_refusal_before_a_later_permit_is_not_a_partial_write(self):
        watch, _, _ = self._watch([[], [REFUSAL], [PERMIT]])
        first = watch.write_outcome(_receipt("click"), step=1)
        self.assertEqual(first["state"], WRITE_REFUSED)
        second = watch.write_outcome(_receipt("click"), step=2)
        self.assertEqual(second["state"], WRITE_PERMITTED)
        self.assertEqual(second["detail"], "")


class ReadOnlyWindow(unittest.TestCase):
    """An action the application ran with the session read-only cannot have written."""

    def test_a_timed_out_click_under_the_guard_is_not_an_uncertain_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = SessionLedger(Path(tmp) / "audit.jsonl", "guard-1")
            watch = WriteWatch(
                control=_Control([[], []]),
                ledger=ledger,
                run_id="guard-1",
                write_guard_declared=True,
            )
            watch.begin_control()
            watch.start_observing()
            out = watch.write_outcome(
                _receipt("click", ok=False, error_code="navigation_timeout", write_guard_held=True),
                step=1,
            )
            self.assertNotEqual(out["state"], WRITE_UNKNOWN)
            self.assertEqual(out["detail"], "")
            logged = ledger.of_kind("write_outcome")[0]
            self.assertTrue(logged["write_guard_held"])

    def test_every_other_combination_stays_uncertain(self):
        cases = {
            "claimed without a declared guard": (True, False, [[], []]),
            "declared but not held": (False, True, [[], []]),
            "a permitted write is pending": (True, True, [[], [PERMIT]]),
        }
        for reason, (held, declared, windows) in cases.items():
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                ledger = SessionLedger(Path(tmp) / "audit.jsonl", "guard-uncertain")
                watch = WriteWatch(
                    control=_Control(windows),
                    ledger=ledger,
                    run_id="guard-uncertain",
                    write_guard_declared=declared,
                )
                watch.begin_control()
                watch.start_observing()
                out = watch.write_outcome(
                    _receipt("click", ok=False, error_code="navigation_timeout", write_guard_held=held),
                    step=1,
                )
                self.assertEqual(out["state"], WRITE_UNKNOWN)


if __name__ == "__main__":
    unittest.main()
