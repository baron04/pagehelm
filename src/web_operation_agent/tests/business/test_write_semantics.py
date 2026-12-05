"""Write outcomes preserve the difference between authorisation and application state."""
from __future__ import annotations

import unittest

from web_operation_agent.business.controlplane import ControlPlaneClient
from web_operation_agent.execution.grounding import (
    WRITE_MIXED,
    WRITE_NONE,
    WRITE_PERMITTED,
    WRITE_REFUSED,
)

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
ALLOWED = {
    "event": "read_allowed",
    "method": "GET",
    "webapp": "ordermgr",
    "uri": "main",
}


class OneWindowOneMeaning(unittest.TestCase):
    """`outcome_of` classifies a window of control decisions."""

    def test_a_permit_alone_is_permitted(self):
        self.assertEqual(ControlPlaneClient.outcome_of([PERMIT])["state"], WRITE_PERMITTED)

    def test_a_refusal_alone_is_refused(self):
        self.assertEqual(ControlPlaneClient.outcome_of([REFUSAL])["state"], WRITE_REFUSED)

    def test_nothing_relevant_is_none(self):
        self.assertEqual(ControlPlaneClient.outcome_of([ALLOWED])["state"], WRITE_NONE)

    def test_mixed_permit_and_refusal(self):
        """A permit and refusal together mean a partial or uncertain change, not success."""
        out = ControlPlaneClient.outcome_of([PERMIT, REFUSAL])
        self.assertEqual(out["state"], WRITE_MIXED)
        self.assertEqual((out["permitted"], out["refused"]), (1, 1))

    def test_every_decision_keeps_its_own_identity(self):
        """No collapsing: the report must be able to name what was allowed and what was not."""
        out = ControlPlaneClient.outcome_of([PERMIT, REFUSAL])
        self.assertEqual(out["permitted_requests"], ["ordermgr/addShippingAddress"])
        self.assertEqual(out["refused_requests"], ["ordermgr/updateOrderContactMech"])

    def test_two_permits_in_one_window_are_both_kept(self):
        other = dict(PERMIT, uri="createPostalAddress")
        out = ControlPlaneClient.outcome_of([PERMIT, other])
        self.assertEqual(out["permitted"], 2)
        self.assertEqual(len(out["permitted_requests"]), 2)


if __name__ == "__main__":
    unittest.main()
