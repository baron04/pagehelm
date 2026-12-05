"""Citation grammar and BusinessToolRuntime read/mutation contracts."""
import unittest

from web_operation_agent.business.runtime import (
    BusinessMutationBlockedError, BusinessMutationIndeterminate,
    BusinessToolContractError, BusinessToolError, BusinessToolIdentityError,
    BusinessToolPermissionError, BusinessToolRequestError, BusinessToolResult,
    BusinessToolRuntime, BusinessToolUnavailableError, Citation,
)
from web_operation_agent.composition.ports import ResultPostconditionVerifier
from web_operation_agent.business.mutation import MemoryMutationJournal, MutationJournalError
from web_operation_agent.tests.support.business import (
    _Executor, _MutationExecutor, _operation_context,
)


class CitationGrammarTests(unittest.TestCase):
    def test_a_citation_round_trips_through_its_parts(self):
        for text in ("src:odoo@18.0:addons/sale/views/sale_order_views.xml#action_orders",
                     "src:sample@v2:packages/sample-server/src/x.ts",
                     "api:odoo@18.0:/jsonrpc#object.execute_kw",
                     "api:sample@v2:/rest/open-api/core#/paths/~1companies/post"):
            with self.subTest(text=text):
                self.assertEqual(Citation.parse(text).text, text)

    def test_every_spelling_this_repository_used_to_ship_is_now_refused(self):
        for legacy in ("odoo:18.0:addons/sale/views/sale_order_views.xml#action_orders",
                       "sample/v2:packages/sample-docs/x.mdx",
                       "minimal-demo://contacts/v1",
                       "Odoo external API: /jsonrpc object.execute_kw",
                       "Sample self-hosted /rest/companies API"):
            with self.subTest(legacy=legacy):
                with self.assertRaises(ValueError):
                    Citation.parse(legacy)

    def test_a_source_citation_cannot_escape_the_repository(self):
        for escape in ("src:odoo@18.0:/etc/passwd",
                       "src:odoo@18.0:addons/../../etc/passwd"):
            with self.subTest(escape=escape):
                with self.assertRaisesRegex(ValueError, "relative path inside"):
                    Citation.parse(escape)

    def test_an_api_citation_must_name_a_path_on_the_origin(self):
        with self.assertRaisesRegex(ValueError, "path on the application's origin"):
            Citation.parse("api:odoo@18.0:jsonrpc")


class BusinessRuntimeValidation(unittest.TestCase):
    def test_read_failures_have_stable_machine_classification(self):
        class FailingExecutor(_Executor):
            @staticmethod
            def execute(*_args, **_kwargs):
                raise OSError("private transport detail")

        class InvalidResultExecutor(_Executor):
            @staticmethod
            def execute(*_args, **_kwargs):
                return None

        runtime = BusinessToolRuntime(_Executor(), application_id="fixture")
        with self.assertRaises(BusinessToolRequestError) as request:
            runtime.execute("not_registered", {})
        self.assertEqual(request.exception.code, "business_request")
        with self.assertRaises(BusinessToolIdentityError) as identity:
            runtime.execute(
                "query_companies", {},
                context=_operation_context(application_id="another-app"))
        self.assertEqual(identity.exception.code, "business_identity")
        unavailable_runtime = BusinessToolRuntime(FailingExecutor())
        with self.assertRaises(BusinessToolUnavailableError) as unavailable:
            unavailable_runtime.execute("query_companies", {})
        self.assertEqual(unavailable.exception.code, "business_unavailable")
        contract_runtime = BusinessToolRuntime(InvalidResultExecutor())
        with self.assertRaises(BusinessToolContractError) as contract:
            contract_runtime.execute("query_companies", {})
        self.assertEqual(contract.exception.code, "business_contract")

    def test_bound_tool_requires_application_and_declared_scope(self):
        runtime = BusinessToolRuntime(
            _Executor(), application_id="fixture",
            required_scopes={"query_companies": "companies:read"})
        result = runtime.execute(
            "query_companies", {},
            context=_operation_context(scopes=("companies:read",)))
        self.assertEqual(result.content["matched_count"], 1)
        with self.assertRaises(BusinessToolPermissionError) as refused:
            runtime.execute(
                "query_companies", {},
                context=_operation_context(scopes=("companies:write",)))
        self.assertEqual(refused.exception.required_scope, "companies:read")
        with self.assertRaisesRegex(BusinessToolError, "another application"):
            runtime.execute(
                "query_companies", {},
                context=_operation_context(application_id="another-app"))

    def test_mutation_proposal_cannot_cross_operation_context(self):
        executor = _MutationExecutor()
        runtime = BusinessToolRuntime(
            executor, application_id="fixture",
            required_scopes={"create_company": "companies:write"})
        first = _operation_context(operation_id="op-1")
        second = _operation_context(operation_id="op-2")
        proposal = runtime.prepare_mutation(
            "create_company", {"name": "Acme"}, context=first)
        self.assertEqual(
            proposal.operation_context_digest, first.binding_digest)
        with self.assertRaisesRegex(BusinessToolError, "another operation context"):
            runtime.execute_mutation(
                proposal, proposal.content_digest, context=second)
        self.assertEqual(executor.executions, 0)

    def test_registered_tool_is_available_directly(self):
        runtime = BusinessToolRuntime(_Executor())
        self.assertEqual(
            [item["function"]["name"] for item in runtime.available_schemas(
                allow_mutations=False)], ["query_companies"])
        self.assertIsInstance(runtime.execute("query_companies", {}), BusinessToolResult)

    def test_tool_catalog_filters_write_and_actor_scope(self):
        runtime = BusinessToolRuntime(
            _MutationExecutor(),
            required_scopes={"create_company": "companies:write"})
        names = lambda **options: [item["function"]["name"]
                                   for item in runtime.available_schemas(**options)]
        self.assertEqual(names(allow_mutations=False), [])
        self.assertEqual(names(allow_mutations=True,
                               actor_scopes=("companies:read",)), [])
        self.assertEqual(names(allow_mutations=True,
                               actor_scopes=("companies:write",)),
                         ["create_company"])
        self.assertEqual(names(allow_mutations=True), ["create_company"])
        self.assertEqual(names(allow_mutations=True, writes=frozenset()), [])
        self.assertEqual(names(allow_mutations=True, writes=frozenset({"create_company"})),
                         ["create_company"])

    def test_result_rejects_credential_shaped_fields(self):
        with self.assertRaisesRegex(ValueError, "credential-shaped"):
            BusinessToolResult(content={"access_token": "leak"}, audit={})

    def test_result_routes_are_safe_and_must_be_visible_to_the_model(self):
        with self.assertRaisesRegex(ValueError, "safe relative"):
            BusinessToolResult(
                content={"ui_path": "https://other.test/record/1"}, audit={},
                allowed_routes=("https://other.test/record/1",))
        with self.assertRaisesRegex(ValueError, "safe relative"):
            BusinessToolResult(
                content={"ui_path": "/\\other.test/record/1"}, audit={},
                allowed_routes=("/\\other.test/record/1",))
        with self.assertRaisesRegex(ValueError, "must appear"):
            BusinessToolResult(
                content={"companies": []}, audit={},
                allowed_routes=("/object/company/company-1",))

    def test_custom_mutation_journal_must_declare_restart_behavior(self):
        class UnclassifiedJournal:
            def register(self, *_args, **_kwargs):
                pass

            def claim(self, *_args, **_kwargs):
                pass

            def finish(self, *_args, **_kwargs):
                pass

            def get(self, *_args, **_kwargs):
                return None

        with self.assertRaisesRegex(TypeError, "MutationJournalDurability"):
            BusinessToolRuntime(_Executor(), mutation_journal=UnclassifiedJournal())

    def test_separate_runtimes_share_normalized_business_key(self):
        journal = MemoryMutationJournal()
        executors = [_MutationExecutor(), _MutationExecutor()]
        runtimes = [BusinessToolRuntime(executor, mutation_journal=journal)
                    for executor in executors]
        proposals = [runtime.prepare_mutation("create_company", {"name": name})
                     for runtime, name in zip(runtimes, (" Acme ", "Acme"))]
        self.assertNotEqual(proposals[0].content_digest, proposals[1].content_digest)
        journal.claim(proposals[0].content_digest, "")
        with self.assertRaisesRegex(BusinessMutationBlockedError, "business key") as blocked:
            runtimes[1].execute_mutation(proposals[1], proposals[1].content_digest)
        self.assertEqual(blocked.exception.reason, "business_key_unresolved")
        self.assertEqual(executors[1].executions, 0)

    def test_preparation_only_refuses_even_exact_approval_before_claim(self):
        executor = _MutationExecutor()
        journal = MemoryMutationJournal()
        runtime = BusinessToolRuntime(executor, mutation_journal=journal,
                                      mutation_dispatch_enabled=False)
        proposal = runtime.prepare_mutation("create_company", {"name": "Acme"})
        for digest in ("0" * 64, proposal.content_digest, proposal.content_digest):
            with self.assertRaises(BusinessMutationBlockedError) as error:
                runtime.execute_mutation(proposal, digest)
            self.assertEqual(error.exception.reason, "preparation_only")
        self.assertEqual(executor.executions, 0)
        self.assertEqual(journal.get(proposal.content_digest).state, "prepared")

    def test_mutation_requires_exact_approval_and_is_single_use(self):
        executor = _MutationExecutor()
        journal = MemoryMutationJournal()
        runtime = BusinessToolRuntime(executor, mutation_journal=journal)
        with self.assertRaisesRegex(BusinessToolError, "explicit approval"):
            runtime.execute("create_company", {"name": " Acme "})
        proposal = runtime.prepare_mutation("create_company", {"name": " Acme "})
        self.assertEqual(proposal.args, {"name": "Acme"})
        with self.assertRaisesRegex(BusinessToolError, "does not match"):
            runtime.execute_mutation(proposal, "0" * 64)
        self.assertEqual(executor.executions, 0)
        result = runtime.execute_mutation(proposal, proposal.content_digest)
        self.assertTrue(result.content["created"])
        self.assertEqual(executor.executions, 1)
        self.assertEqual(journal.get(proposal.content_digest).state, "completed")
        self.assertEqual(journal.get(proposal.content_digest).result_digest, result.content_digest)
        with self.assertRaisesRegex(BusinessMutationBlockedError, "already completed") as reused:
            runtime.execute_mutation(proposal, proposal.content_digest)
        self.assertEqual(reused.exception.reason, "already_consumed")
        self.assertEqual(executor.executions, 1)

    def test_indeterminate_mutation_is_consumed_and_cannot_be_retried(self):
        executor = _MutationExecutor(indeterminate=True)
        journal = MemoryMutationJournal()
        runtime = BusinessToolRuntime(executor, mutation_journal=journal)
        proposal = runtime.prepare_mutation("create_company", {"name": "Acme"})
        with self.assertRaises(BusinessMutationIndeterminate):
            runtime.execute_mutation(proposal, proposal.content_digest)
        self.assertEqual(journal.get(proposal.content_digest).state, "indeterminate")
        with self.assertRaisesRegex(BusinessToolError, "already indeterminate"):
            runtime.execute_mutation(proposal, proposal.content_digest)
        self.assertEqual(executor.executions, 1)

    def test_unverified_adapter_postcondition_keeps_acknowledged_write_indeterminate(self):
        executor = _MutationExecutor()
        journal = MemoryMutationJournal()
        runtime = BusinessToolRuntime(
            executor, mutation_journal=journal,
            postcondition_verifier=ResultPostconditionVerifier((
                ("create_company", ("content.readback_verified",)),
            )))
        proposal = runtime.prepare_mutation("create_company", {"name": "Acme"})
        with self.assertRaisesRegex(BusinessMutationIndeterminate, "not verified"):
            runtime.execute_mutation(proposal, proposal.content_digest)
        self.assertEqual(executor.executions, 1)
        self.assertEqual(journal.get(proposal.content_digest).state, "indeterminate")

    def test_missing_durable_completion_turns_success_into_indeterminate(self):
        class BrokenFinishJournal(MemoryMutationJournal):
            def finish(self, proposal_digest, state, *, result_digest="", now_ms=None):
                if state == "completed":
                    raise MutationJournalError("disk unavailable")
                return super().finish(
                    proposal_digest, state, result_digest=result_digest,
                    now_ms=now_ms)

        executor = _MutationExecutor()
        journal = BrokenFinishJournal()
        runtime = BusinessToolRuntime(executor, mutation_journal=journal)
        proposal = runtime.prepare_mutation("create_company", {"name": "Acme"})
        with self.assertRaisesRegex(BusinessMutationIndeterminate, "durable outcome"):
            runtime.execute_mutation(proposal, proposal.content_digest)
        self.assertEqual(executor.executions, 1)
        self.assertEqual(journal.get(proposal.content_digest).state, "dispatching")


if __name__ == "__main__":
    unittest.main()
