"""Wire and presentation contracts for operate/write approval kinds."""
from __future__ import annotations

import json
from pathlib import Path
import unittest

from web_operation_agent import schemas as S


class ApprovalKindParityTests(unittest.TestCase):
    def test_an_operate_request_round_trips_and_an_unknown_kind_is_refused(self):
        request = S.ApprovalRequest(
            schema_version=1,
            approval_id="approval-operate",
            effect="在页面上帮你完成这件事",
            targets=("会打开页面、点击、填写和选择",),
            expires_at=2_000_000_000_000,
            kind="operate",
        )
        self.assertEqual(S.ApprovalRequest.from_json(request.to_json()), request)
        legacy = request.to_json()
        del legacy["kind"]
        self.assertEqual(
            S.ApprovalRequest.from_json(legacy).kind,
            "write",
            "a request recorded before kinds existed was a write approval",
        )
        for kind in ("maybe", "navigation"):
            with self.assertRaises(S.SchemaError):
                S.ApprovalRequest(
                    schema_version=1,
                    approval_id="approval-x",
                    effect="e",
                    targets=("t",),
                    expires_at=2_000_000_000_000,
                    kind=kind,
                )

    def test_the_panel_and_the_wire_type_know_the_same_kinds(self):
        """Which cards can be declined is the panel's; which kinds exist is the wire's."""
        presentation = json.loads(
            (
                Path(__file__).resolve().parents[4]
                / "frontend"
                / "src"
                / "presentation.json"
            ).read_text(encoding="utf-8")
        )
        kinds = {name for name in presentation["approval_kinds"] if name != "comment"}
        self.assertEqual(kinds, set(S.APPROVAL_KINDS))


if __name__ == "__main__":
    unittest.main()
