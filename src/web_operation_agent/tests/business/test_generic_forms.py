from __future__ import annotations

import unittest

from web_operation_agent.business.forms import (
    ApplicationFormDescriptor,
    ApplicationFormField,
    ApplicationFormTools,
    FormChoice,
)
from web_operation_agent.business.runtime import FormDraft, FormDraftField
from web_operation_agent.business.errors import (
    BusinessToolContractError,
    BusinessToolRequestError,
)
from web_operation_agent.schemas import ElementRef, PageObservation


def _observation(*, epoch: int = 1, include_duplicate: bool = False) -> PageObservation:
    elements = [
        ElementRef("e1", "textbox", "Company", "input", epoch, {"field": "company_name"}),
        ElementRef("e2", "select", "State", "select", epoch, {"field": "state"}),
        # The application did not declare this observed field writable.
        ElementRef("e3", "textbox", "Internal note", "input", epoch,
                   {"field": "internal_note"}),
    ]
    if include_duplicate:
        elements.append(ElementRef(
            "e4", "textbox", "Company copy", "input", epoch,
            {"field": "company_name"}))
    return PageObservation(
        schema_version=1, epoch=epoch, url="https://app.test/companies/new",
        title="New company", landmarks=[], elements=elements,
        content="current form")


class _Forms:
    required_scopes = frozenset()

    def __init__(self):
        self.revision = 1
        self.exceed = False

    def describe_form(self, observation, *, context=None):
        fields = (
            ApplicationFormField(
                "company_name", "Company name", controls=("textbox", "combobox"),
                required=True),
            ApplicationFormField(
                "state", "State", kind="choice", controls=("select",),
                choices=(FormChoice("draft", "Draft"), FormChoice("active", "Active"))),
            # Metadata alone is insufficient: this field is not in the page observation.
            ApplicationFormField("email", "Email", kind="email"),
        )
        if self.revision == 2:
            fields = fields[1:]
        return ApplicationFormDescriptor(
            reference=f"company-create-v{self.revision}", title="New company",
            route="/companies/new", fields=fields,
            scope="fields writable by the current actor")

    def prepare_form(self, form, values, *, context=None):
        fields = tuple(FormDraftField(
            item.field.reference, item.field.label, item.value, item.control)
            for item in values)
        if self.exceed:
            fields += (FormDraftField("email", "Email", "invented@example.test"),)
        return FormDraft(route=form.route, fields=fields)


class GenericCurrentFormContract(unittest.TestCase):
    def setUp(self):
        self.port = _Forms()
        self.tools = ApplicationFormTools(
            self.port, application_id="fixture.forms", binding_secret=b"f" * 32)

    def test_description_is_the_page_metadata_intersection_and_hides_native_references(self):
        result = self.tools.describe(_observation(), {})

        self.assertTrue(result["form_available"])
        self.assertEqual([item["label"] for item in result["fields"]],
                         ["Company name", "State"])
        self.assertNotIn("internal_note", str(result))
        self.assertNotIn("company_name", str(result))
        self.assertNotIn("email", str(result).casefold())
        self.assertRegex(result["form_id"], r"^form_[0-9a-f]{32}$")
        self.assertTrue(all(item["field_id"].startswith("form_field_")
                            for item in result["fields"]))

    def test_ambiguous_dom_field_is_not_actionable(self):
        result = self.tools.describe(_observation(include_duplicate=True), {})

        self.assertEqual([item["label"] for item in result["fields"]], ["State"])

    def test_disabled_or_read_only_page_fields_are_not_actionable(self):
        observation = _observation()
        observation.elements[0].attrs["readonly"] = "true"
        observation.elements[1].attrs["disabled"] = "true"

        result = self.tools.describe(observation, {})

        self.assertEqual(result["fields"], [])

    def test_prepare_revalidates_opaque_ids_and_returns_only_selected_fields(self):
        observation = _observation()
        described = self.tools.describe(observation, {})
        by_label = {item["label"]: item["field_id"] for item in described["fields"]}

        draft, result = self.tools.prepare(observation, {
            "form_id": described["form_id"],
            "values": [
                {"field_id": by_label["Company name"], "value": "NovaForge"},
                {"field_id": by_label["State"], "value": "active"},
            ],
        })

        self.assertEqual([(item.field, item.value, item.control) for item in draft.fields], [
            ("company_name", "NovaForge", "textbox"),
            ("state", "active", "select"),
        ])
        self.assertEqual(result["fields"], ["Company name", "State"])
        self.assertNotIn("company_name", str(result))

    def test_page_or_metadata_change_makes_every_old_binding_stale(self):
        observation = _observation()
        described = self.tools.describe(observation, {})
        field_id = described["fields"][0]["field_id"]
        request = {"form_id": described["form_id"],
                   "values": [{"field_id": field_id, "value": "NovaForge"}]}

        with self.assertRaisesRegex(BusinessToolRequestError, "stale"):
            self.tools.prepare(_observation(epoch=2), request)
        self.port.revision = 2
        with self.assertRaisesRegex(BusinessToolRequestError, "stale"):
            self.tools.prepare(observation, request)

    def test_choice_must_be_an_adapter_declared_value(self):
        observation = _observation()
        described = self.tools.describe(observation, {})
        state = next(item for item in described["fields"] if item["label"] == "State")

        with self.assertRaisesRegex(BusinessToolRequestError, "declared choice"):
            self.tools.prepare(observation, {
                "form_id": described["form_id"],
                "values": [{"field_id": state["field_id"], "value": "deleted"}],
            })

    def test_malformed_unhashable_field_id_is_a_typed_request_refusal(self):
        observation = _observation()
        described = self.tools.describe(observation, {})
        with self.assertRaisesRegex(BusinessToolRequestError, "field_ids"):
            self.tools.prepare(observation, {
                "form_id": described["form_id"],
                "values": [{"field_id": [], "value": "NovaForge"}],
            })

    def test_adapter_cannot_add_an_unselected_native_field_to_the_draft(self):
        observation = _observation()
        described = self.tools.describe(observation, {})
        self.port.exceed = True

        with self.assertRaisesRegex(BusinessToolContractError, "exceeds"):
            self.tools.prepare(observation, {
                "form_id": described["form_id"],
                "values": [{"field_id": described["fields"][0]["field_id"],
                            "value": "NovaForge"}],
            })



if __name__ == "__main__":
    unittest.main()
