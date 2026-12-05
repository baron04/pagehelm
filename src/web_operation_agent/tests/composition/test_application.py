from __future__ import annotations

import hashlib
import unittest

from web_operation_agent.composition.binding import bind_application
from web_operation_agent.composition.descriptor import ApplicationDescriptor
from web_operation_agent.composition.ports import DeclaredRoutePort
from web_operation_agent.composition.sources import SourceCapability
from web_operation_agent.business.runtime import BusinessToolContractError, BusinessToolResult
from web_operation_agent.tests.support.application import _InvoiceAdapter, _InvoiceExecutor


class ApplicationAdapterTests(unittest.TestCase):
    def test_second_adapter_exposes_an_unseen_goal_without_core_routing(self):
        bound = bind_application(_InvoiceAdapter())

        self.assertEqual(bound.descriptor.application_id, "ledger-demo")
        self.assertEqual(bound.catalog["schema_version"], 1)
        self.assertEqual(bound.catalog["tools"][0]["name"], "query_invoices")
        self.assertEqual(bound.catalog["tools"][0]["effect"], "read")
        result = bound.business_tools.execute("query_invoices", {})
        self.assertEqual(result.data_classes, ("business.invoice",))
        self.assertEqual(result.allowed_routes, ("/invoices/invoice-1",))

    def test_route_port_rejects_a_tool_route_outside_the_application_contract(self):
        class OutsideRouteExecutor(_InvoiceExecutor):
            def execute(self, name, args):
                return BusinessToolResult(
                    content={"route": "/settings/admin"},
                    audit={"operation": name},
                    allowed_routes=("/settings/admin",),
                )

        bound = bind_application(_InvoiceAdapter(OutsideRouteExecutor()))
        with self.assertRaisesRegex(BusinessToolContractError, "route outside"):
            bound.business_tools.execute("query_invoices", {})

    def test_binding_rejects_a_stale_catalog_descriptor(self):
        adapter = _InvoiceAdapter()
        adapter.descriptor = ApplicationDescriptor(
            **{**adapter.descriptor.to_json(),
               "catalog_sha256": hashlib.sha256(b"stale").hexdigest()})
        with self.assertRaisesRegex(ValueError, "stale"):
            bind_application(adapter)

    def test_goal_scopes_join_the_scopes_the_identity_must_carry(self):
        # An adapter whose goal-directed reads no tool covers declares their scope on its
        # ports; the identity must carry exactly the tools' scopes and those.
        from dataclasses import replace

        class _Identity:
            required = True
            required_scopes = frozenset({"ledger.goal-read"})

            def bind(self, *_a, **_k):
                raise AssertionError

            def validate(self, *_a, **_k):
                return None

        adapter = _InvoiceAdapter()
        adapter.ports = replace(adapter.ports, identity=_Identity())
        with self.assertRaisesRegex(ValueError, "identity port scopes"):
            bind_application(adapter)
        adapter.ports = replace(adapter.ports, goal_scopes=frozenset({"ledger.goal-read"}))
        self.assertEqual(bind_application(adapter).ports.goal_scopes, frozenset({"ledger.goal-read"}))
        with self.assertRaises(TypeError):
            replace(adapter.ports, goal_scopes={"ledger.goal-read"})

    def test_descriptor_rejects_cross_origin_page_controller(self):
        adapter = _InvoiceAdapter()
        with self.assertRaisesRegex(ValueError, "same-origin"):
            ApplicationDescriptor(
                **{**adapter.descriptor.to_json(),
                   "page_controller_module": "https://cdn.example/controller.js"})

    def test_descriptor_page_write_guard_is_optional_and_same_origin(self):
        adapter = _InvoiceAdapter()
        self.assertNotIn("page_write_guard", adapter.descriptor.to_json())
        guarded = ApplicationDescriptor(
            **{**adapter.descriptor.to_json(), "page_write_guard": "/guard"})
        self.assertEqual(guarded.to_json()["page_write_guard"], "/guard")
        for invalid in ("guard", "//evil.example/x", "https://ledger.example/guard", 7):
            with self.subTest(guard=invalid), self.assertRaisesRegex(ValueError, "same-origin"):
                ApplicationDescriptor(
                    **{**adapter.descriptor.to_json(), "page_write_guard": invalid})

    def test_descriptor_origin_matching_normalizes_host_and_default_port(self):
        descriptor = _InvoiceAdapter().descriptor
        self.assertTrue(descriptor.owns_url("https://LEDGER.EXAMPLE:443/invoices/1"))
        self.assertFalse(descriptor.owns_url("https://ledger.example.evil/invoices/1"))
        self.assertFalse(descriptor.owns_url("https://user@ledger.example/invoices/1"))

    def test_route_port_rejects_undeclared_or_session_handoff_queries(self):
        routes = DeclaredRoutePort(
            "ledger-demo", (r"/invoices/[a-z0-9-]+",),
            session_handoff_query_keys=frozenset({"token"}),
            allowed_tool_query_keys=frozenset({"view"}),
        )
        self.assertEqual(
            routes.validate_tool_route("/invoices/invoice-1?view=summary"),
            "/invoices/invoice-1?view=summary")
        for route in (
                "/invoices/invoice-1?token=secret",
                "/invoices/invoice-1?unknown=1",
                "/invoices/invoice-1?view=a&view=b"):
            with self.subTest(route=route), self.assertRaisesRegex(
                    ValueError, "query"):
                routes.validate_tool_route(route)

    def test_generic_route_port_does_not_invent_source_contract_semantics(self):
        routes = _InvoiceAdapter().ports.routes
        self.assertEqual(
            routes.route_identity("https://ledger.example/invoices/invoice-1"),
            "/invoices/invoice-1")
        self.assertEqual(
            routes.contract_route_identity("https://ledger.example/invoices/invoice-1"),
            ("", ""))
        self.assertEqual(routes.discover_source_scopes(object()), frozenset())

    def test_route_port_requires_named_groups_for_contract_identity(self):
        with self.assertRaisesRegex(ValueError, "scope and route"):
            DeclaredRoutePort(
                "ledger-demo", (r"/invoices/[a-z0-9-]+",),
                contract_route_pattern=r"/invoices/(?P<route>[^/]+)")

    def test_contract_route_pattern_and_template_must_be_configured_together(self):
        with self.assertRaisesRegex(ValueError, "configured together"):
            DeclaredRoutePort(
                "ledger-demo", (r"/invoices/[a-z0-9-]+",),
                contract_route_pattern=r"/(?P<scope>[a-z]+)/control/(?P<route>[^/]+)")
        with self.assertRaisesRegex(ValueError, "configured together"):
            DeclaredRoutePort(
                "ledger-demo", (r"/invoices/[a-z0-9-]+",),
                contract_route_template="/{scope}/control/{route}")

    def test_contract_route_template_requires_both_placeholders(self):
        with self.assertRaisesRegex(ValueError, "requires"):
            DeclaredRoutePort(
                "ledger-demo", (r"/invoices/[a-z0-9-]+",),
                contract_route_pattern=r"/(?P<scope>[a-z]+)/control/(?P<route>[^/]+)",
                contract_route_template="/{scope}/control/")

    def test_compose_contract_route_inverts_contract_route_identity(self):
        routes = DeclaredRoutePort(
            "ledger-demo", (r"/invoices/[a-z0-9-]+",),
            contract_route_pattern=r"/(?P<scope>[A-Za-z0-9_]+)/control/(?P<route>[^?;#]+)",
            contract_route_template="/{scope}/control/{route}")
        composed = routes.compose_contract_route("accounting", "findPayments")
        self.assertEqual(composed, "/accounting/control/findPayments")
        self.assertEqual(routes.contract_route_identity(composed),
                         ("accounting", "findpayments"))

    def test_compose_contract_route_refuses_an_unconfigured_adapter(self):
        routes = DeclaredRoutePort("ledger-demo", (r"/invoices/[a-z0-9-]+",))
        with self.assertRaisesRegex(ValueError, "no contract route template"):
            routes.compose_contract_route("accounting", "findPayments")


class SourceCapabilityTests(unittest.TestCase):
    """Four settings that only make sense together, and only with a map behind them."""

    def _map(self):
        from web_operation_agent.schemas import SCHEMA_VERSIONS, SourceMap
        return SourceMap(schema_version=SCHEMA_VERSIONS["SourceMap"],
                         attestation_id="fixture", repository_id="fixture/invented",
                         release="v0", relations=[])

    def test_no_compiler_means_no_source_settings_at_all(self):
        capability = SourceCapability.none()
        self.assertEqual(capability.session_kwargs(), {
            "source_map": None, "source_contract": False,
            "runtime_source": False, "source_affordance_mode": "off"})

    def test_a_source_backed_setting_without_a_map_is_refused(self):
        for kwargs in ({"source_contract": True}, {"runtime_source": True},
                       {"source_affordance_mode": "auto"}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, "version-bound SourceMap"):
                    SourceCapability(**kwargs)

    def test_an_unknown_affordance_mode_is_refused(self):
        with self.assertRaisesRegex(ValueError, "source_affordance_mode"):
            SourceCapability(source_map=self._map(), source_affordance_mode="sometimes")

    def test_the_empty_affordance_mode_needs_no_map(self):
        # "empty" is the paired control: the interface exists and returns nothing, which is
        # how a comparison keeps the tool surface identical across arms.
        self.assertEqual(SourceCapability(source_affordance_mode="empty").source_map, None)

    def test_a_session_takes_the_capability_itself_not_its_keywords(self):
        """`session_kwargs()` survives for adapters that still spread it; turn config does not.

        Spreading four keywords is how a composition came to enable three of them. The
        turn config accepts only the whole value, so there is nothing to pick from.
        """
        import inspect
        from web_operation_agent.execution.product import AgentTurnConfig
        accepted = set(inspect.signature(AgentTurnConfig.__init__).parameters)
        self.assertIn("source", accepted)
        self.assertEqual(accepted & set(SourceCapability.none().session_kwargs()), set())

    def test_raw_reader_is_optional_and_bound_to_the_lookup_release(self):
        class Lookup:
            release = "v0"
            def search(self, query, *, limit=8, route=None):
                return ()

        class Reader:
            release = "v0"
            def read(self, path, *, start_line, end_line):
                raise AssertionError("configuration never reads source")

        lookup, reader = Lookup(), Reader()
        self.assertIsNone(SourceCapability(runtime_source=True, lookup=lookup).reader_lookup())
        self.assertIs(reader, SourceCapability(runtime_source=True, lookup=lookup,
                                              reader=reader).reader_lookup())
        reader.release = "v1"
        with self.assertRaisesRegex(ValueError, "own release"):
            SourceCapability(runtime_source=True, lookup=lookup, reader=reader)
        with self.assertRaisesRegex(TypeError, "SourceReader"):
            SourceCapability(runtime_source=True, lookup=lookup, reader=object())

    def test_binding_rejects_mismatched_operation_registry_or_provider(self):
        from dataclasses import replace
        from web_operation_agent.business.operation_spec import OperationRegistry
        from web_operation_agent.business.tools.registry import ToolRegistry
        from web_operation_agent.composition.business_operations import RegisteredOperations

        reg_a = OperationRegistry(())
        reg_b = OperationRegistry(())
        adapter = _InvoiceAdapter()
        adapter.ports = replace(
            adapter.ports,
            operations=RegisteredOperations(ToolRegistry(()), operation_registry=reg_a),
        )
        adapter.business_tools._operation_registry = reg_b
        with self.assertRaisesRegex(ValueError, "OperationRegistry"):
            bind_application(adapter)

        provider_a = lambda: reg_a
        provider_b = lambda: reg_a
        adapter.business_tools._operation_registry = None
        adapter.business_tools._operation_registry_provider = provider_b
        adapter.ports = replace(
            adapter.ports,
            operations=RegisteredOperations(ToolRegistry(()), operation_registry_provider=provider_a),
        )
        with self.assertRaisesRegex(ValueError, "OperationRegistry provider"):
            bind_application(adapter)

        adapter.business_tools._operation_registry_provider = provider_a
        self.assertEqual(bind_application(adapter).descriptor.application_id, "ledger-demo")


if __name__ == "__main__":
    unittest.main()
