"""The goal turn also runs over a REST application with actor-scoped data."""
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from testapps.contacts.adapter import MinimalContactsAdapter
from testapps.contacts.app import (ACTORS_BY_ID, DEMO_SESSION_COOKIE,
                                   MinimalContactsApplication)
from testapps.contacts.goal import ContactsGoalPort
from web_operation_agent.goal.spec import GoalSpec
from web_operation_agent.state.identity import OperationContext


class ContactsGoalPortTests(unittest.TestCase):
    def test_current_entityless_help_page_needs_no_record_read_or_repository(self):
        with MinimalContactsApplication() as application:
            adapter, principal, context = self._bound(application, "ada-lovelace")
            port = ContactsGoalPort(adapter)
            page = port.index(context=context).page("help")
            self.assertEqual("", page.entity)
            self.assertFalse(page.views)
            spec = GoalSpec.from_json({"deliverables": [{"kind": "page", "page": {"key": "help"}}]})
            with patch.object(port._executor, "_contact_rows", side_effect=AssertionError("not a data page")):
                result = port.resolve(spec, context=context)
                found = adapter.business_tools._executor.execute("find_page_entries", {"query": "Help"}, context=context)
            self.assertEqual("/contacts/help", result.deliverables[0].page.url)
            self.assertEqual((), result.reads)
            self.assertEqual(("/contacts/help",), found.allowed_routes)
            self.assertTrue(found.content["catalog_complete"])
            # This route is a real application page under the same page-session actor.
            request = urllib.request.Request(application.origin + "/contacts/help",
                headers={"Cookie": f"{DEMO_SESSION_COOKIE}={ACTORS_BY_ID[principal.actor_id].session}"})
            with urllib.request.urlopen(request, timeout=3) as response:
                self.assertIn("Workspace help", response.read().decode())

    def test_entityless_help_refuses_every_data_or_form_request_without_reads(self):
        with MinimalContactsApplication() as application:
            adapter, _principal, context = self._bound(application, "ada-lovelace")
            port = ContactsGoalPort(adapter, form_prefill=True)
            for declaration in ({"kind": "fact", "fields": ["Email"]},
                    {"kind": "aggregate", "entity": "contacts", "metric": {"op": "count"}},
                    {"kind": "list", "entity": "contacts"},
                    {"kind": "page", "record": "Ada Lovelace"},
                    {"kind": "page", "page": {"filters_on": ["Mine"]}},
                    {"kind": "page", "rules": ["unverified-rule"]},
                    {"kind": "handoff", "action": "create"},
                    {"kind": "handoff", "field_values": [{"field": "Name", "value": "Synthetic"}]}):
                with self.subTest(declaration=declaration), patch.object(port._executor, "_contact_rows",
                        side_effect=AssertionError("not a data page")):
                    spec = GoalSpec.from_json({"deliverables": [{**declaration,
                        "page": {"key": "help", **declaration.get("page", {})}}]})
                    resolved = port.resolve(spec, context=context)
                    self.assertEqual("refused", resolved.deliverables[0].read_failure)
                    self.assertIn("navigation only", resolved.deliverables[0].problem)
                    self.assertIsNone(resolved.deliverables[0].page)
                    self.assertEqual((), resolved.reads)
            self.assertEqual(0, application.write_requests)

    def test_page_visibility_revocation_rechecks_current_actor_menu(self):
        with MinimalContactsApplication() as application:
            adapter, principal, context = self._bound(application, "ada-lovelace")
            port = ContactsGoalPort(adapter)
            before = port.index(context=context)
            application.hidden_pages[principal.actor_id] = {"help"}
            after = port.index(context=context)
            self.assertIsNone(after.page("help"))
            self.assertNotEqual(before.source_digest, after.source_digest)
            found = adapter.business_tools._executor.execute("find_page_entries", {"query": "Help"}, context=context)
            self.assertEqual((), found.allowed_routes)
            self.assertEqual([], found.content["candidates"])
            denied = port.resolve(GoalSpec.from_json({"deliverables": [
                {"kind": "page", "page": {"key": "help"}}]}), context=context)
            self.assertIsNone(denied.deliverables[0].page)
            other, _other_principal, other_context = self._bound(application, "rosalind-franklin")
            self.assertIsNotNone(ContactsGoalPort(other).index(context=other_context).page("help"))
            request = urllib.request.Request(application.origin + "/contacts/help",
                headers={"Cookie": f"{DEMO_SESSION_COOKIE}={ACTORS_BY_ID[principal.actor_id].session}"})
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(request, timeout=3)
            self.assertEqual(403, error.exception.code)

    def test_actor_menu_metadata_cannot_add_an_unreviewed_route(self):
        with MinimalContactsApplication() as application, patch("testapps.contacts.app.PAGE_MENUS", (
                {"key": "unknown", "label": "Unreviewed page", "path": "/contacts/unreviewed"},)):
            adapter, _principal, context = self._bound(application, "ada-lovelace")
            found = adapter.business_tools._executor.execute("find_page_entries", {"query": "Unreviewed page"}, context=context)
            self.assertEqual((), found.allowed_routes)
            self.assertFalse(found.content["candidates"][0]["openable"])
            self.assertEqual("unreviewed_route", found.content["candidates"][0]["unavailable_reason"])
            self.assertEqual((), ContactsGoalPort(adapter).index(context=context).pages)

    def _bound(self, application, actor_id):
        actor = ACTORS_BY_ID[actor_id]
        adapter = MinimalContactsAdapter(application.origin, api_token=actor.token)
        page = adapter.identity.page_identity(
            f"{DEMO_SESSION_COOKIE}={actor.session}")
        principal = adapter.identity.bind(page, delegation_id="goal-test")
        context = OperationContext.create(
            principal, session_id="goal-session", turn_id="goal-turn",
            operation_id="goal-resolve", deadline_ms=int(time.time() * 1000) + 60_000)
        return adapter, principal, context

    def test_an_exact_reference_resolves_by_actor_read_name_and_id(self):
        with MinimalContactsApplication() as application:
            adapter, _principal, context = self._bound(application, "ada-lovelace")
            port = ContactsGoalPort(adapter)
            path = "/contacts/grace-hopper"
            current = "Grace Hopper（ID=grace-hopper）"
            spec = GoalSpec.from_json({"deliverables": [
                {"kind": "page", "entity": "contacts", "record": current},
                {"kind": "fact", "entity": "contacts", "record": current, "fields": ["Email"]}]})
            result = port.resolve(spec, context=context)
            self.assertEqual(path, result.deliverables[0].page.url)
            self.assertEqual("grace@example.test", result.deliverables[1].facts[0].value)
            # A same-name record cannot capture the exact reference.
            rows = port._executor._contact_rows()
            rows.append({"id": "another-grace", "name": "Grace Hopper", "email": "another@example.test"})
            with patch.object(port._executor, "_contact_rows", return_value=rows):
                self.assertEqual(path, port.resolve(spec, context=context).deliverables[0].page.url)
            self.assertEqual(0, application.write_requests)

    def test_rest_page_and_counts_require_supported_scope(self):
        with MinimalContactsApplication() as application:
            adapter, _principal, context = self._bound(application, "ada-lovelace")
            port = ContactsGoalPort(adapter)
            spec = GoalSpec.from_json({"deliverables": [
                {"kind": "page", "entity": "contacts", "record": "Ada Lovelace"},
                {"kind": "aggregate", "entity": "contacts",
                 "metric": {"op": "count"}},
                {"kind": "page", "page": {"key": "contacts", "search": "Ada"}}]})
            result = port.resolve(spec, context=context)
            self.assertEqual(result.deliverables[0].page.url, "/contacts/ada-lovelace")
            self.assertEqual(result.deliverables[1].aggregate.count, 3)
            self.assertIn("no verified search", result.deliverables[2].problem)

    def test_create_handoff_is_actor_scoped_and_does_not_search_proposed_name(self):
        with MinimalContactsApplication() as application:
            writer, _principal, writer_context = self._bound(application, "ada-lovelace")
            reader, _reader_principal, reader_context = self._bound(
                application, "rosalind-franklin")
            spec = GoalSpec.from_json({"deliverables": [{
                "kind": "handoff", "entity": "contacts", "page": {"key": "contacts"},
                "record": "New Person", "action": "create"}], "write_intent": True})
            writer_port, reader_port = ContactsGoalPort(writer), ContactsGoalPort(reader)
            self.assertEqual(writer_port.index(context=writer_context).pages[0].operations,
                             ("create",))
            self.assertEqual(reader_port.index(context=reader_context).pages[0].operations,
                             ())
            permitted = writer_port.resolve(spec, context=writer_context).deliverables[0]
            self.assertEqual((permitted.page.url, permitted.page.highlight),
                             ("/contacts/new", "Name"))
            denied = reader_port.resolve(spec, context=reader_context).deliverables[0]
            self.assertIn("not available", denied.problem)

    def test_a_change_to_one_record_opens_it_and_names_the_control(self):
        with MinimalContactsApplication() as application:
            writer, _principal, context = self._bound(application, "ada-lovelace")
            spec = GoalSpec.from_json({"deliverables": [{
                "kind": "handoff", "entity": "contacts", "record": "Grace Hopper",
                "action": "Delete"}], "write_intent": True})
            resolved = ContactsGoalPort(writer).resolve(spec, context=context).deliverables[0]
            self.assertEqual((resolved.page.url, resolved.page.label, resolved.page.highlight),
                             ("/contacts/grace-hopper", "Grace Hopper", "Delete"))
            missing = GoalSpec.from_json({"deliverables": [{
                "kind": "handoff", "entity": "contacts", "record": "Nobody Here",
                "action": "Delete"}], "write_intent": True})
            self.assertTrue(ContactsGoalPort(writer).resolve(
                missing, context=context).deliverables[0].problem)


if __name__ == "__main__":
    unittest.main()
