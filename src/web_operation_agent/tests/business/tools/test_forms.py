"""Business Skill loading and read-only runtime-tool transitions."""
import unittest

from web_operation_agent.business.runtime import (
    BusinessSelectionOption,
    BusinessToolResult, FormDraft, FormDraftField,
)
from web_operation_agent.answer.evidence import Origin, RecordEvidence


class SelectionOptionContract(unittest.TestCase):
    def test_options_require_bounded_unique_application_record_references(self):
        evidence = (RecordEvidence(
            evidence_id="record#1",
            origin=Origin(kind="typed", reference="fixture", observed_at="now",
                          scope="current workspace"),
            record_id="company/1", field_name="name", field_meaning="company name",
            field_was_read=True, value="Acme", value_type="text"),)
        result = BusinessToolResult(
            content={"companies": []}, audit={},
            evidence=evidence,
            selection_options=(BusinessSelectionOption("company/1", "Acme — London"),))
        self.assertEqual(result.selection_options[0].label, "Acme — London")
        with self.assertRaisesRegex(ValueError, "unique record references"):
            BusinessToolResult(
                content={"companies": []}, audit={},
                evidence=evidence,
                selection_options=(
                    BusinessSelectionOption("company/1", "Acme — London"),
                    BusinessSelectionOption("company/1", "Acme — Paris"),
                ))

    def test_an_option_cannot_name_a_record_absent_from_evidence(self):
        with self.assertRaisesRegex(ValueError, "established by evidence"):
            BusinessToolResult(
                content={"companies": []}, audit={},
                selection_options=(BusinessSelectionOption("company/1", "Acme"),))

    def test_a_navigation_target_must_be_an_authorized_route(self):
        result = BusinessToolResult(
            content={"ui_path": "/object/company/1"}, audit={},
            allowed_routes=("/object/company/1",),
            navigation_target="/object/company/1")
        self.assertEqual(result.navigation_target, "/object/company/1")
        with self.assertRaisesRegex(ValueError, "one of the allowed routes"):
            BusinessToolResult(
                content={"ui_path": "/object/company/1"}, audit={},
                allowed_routes=("/object/company/1",),
                navigation_target="/object/company/2")
        with self.assertRaisesRegex(ValueError, "must be a string"):
            BusinessToolResult(content={}, audit={}, navigation_target=None)


class FormDraftContract(unittest.TestCase):
    def test_a_draft_is_bound_to_an_allowed_route_and_exact_non_secret_fields(self):
        draft = FormDraft(
            route="/object/company/new",
            fields=(FormDraftField("name", "Company name", "Acme"),))
        result = BusinessToolResult(
            content={"form_ui_path": "/object/company/new",
                     "fields": [item.to_json() for item in draft.fields]}, audit={},
            allowed_routes=("/object/company/new",), form_draft=draft)
        self.assertEqual(result.form_draft.content_digest, draft.content_digest)

        with self.assertRaisesRegex(ValueError, "allowed route"):
            BusinessToolResult(content={"form_ui_path": "/object/company/new"}, audit={},
                               form_draft=draft)
        with self.assertRaisesRegex(ValueError, "credential-shaped"):
            FormDraftField("password", "Password", "secret")
        with self.assertRaisesRegex(ValueError, "unique fields"):
            FormDraft(route="/object/company/new", fields=(
                FormDraftField("name", "Name", "A"),
                FormDraftField("name", "Name", "B"),
            ))




if __name__ == "__main__":
    unittest.main()
