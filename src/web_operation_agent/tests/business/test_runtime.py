"""Business Skill loading and read-only runtime-tool transitions."""
import json
import tempfile
import unittest
from pathlib import Path

from web_operation_agent.business.runtime import (
    BusinessMutationBlockedError, BusinessMutationIndeterminate,
    BusinessSkill, BusinessToolContractError,
    BusinessToolError, BusinessToolIdentityError,
    BusinessToolPermissionError, BusinessToolRequestError, BusinessToolResult,
    BusinessToolRuntime, BusinessToolUnavailableError, Citation,
)
from web_operation_agent.composition.ports import ResultPostconditionVerifier
from web_operation_agent.business.mutation import MemoryMutationJournal, MutationJournalError
from web_operation_agent.tests.support.business import (
    _Executor, _MutationExecutor, _operation_context, _skill, _write_skill,
)


class SkillCitations(unittest.TestCase):
    """`provenance` is what makes a hand-written playbook checkable, so it has a grammar.

    Before this it was validated as "a non-empty list of strings", and four spellings had
    accumulated across nine shipped artifacts. Nothing could resolve any of them, so a
    citation that had rotted looked exactly like one that never pointed anywhere.
    """

    def _artifact(self, provenance, path: Path) -> Path:
        path.write_text(json.dumps({
            "schema_version": 1, "skill_id": "fixture.companies-query",
            "title": "Query companies", "intent": "Read current companies.",
            "triggers": ["companies"], "instructions": ["Call query_companies."],
            "tool_names": ["query_companies"], "provenance": provenance,
            "read_only": True,
        }) + "\n")
        return path

    def test_a_citation_round_trips_through_its_parts(self):
        for text in ("src:odoo@18.0:addons/sale/views/sale_order_views.xml#action_orders",
                     "src:sample@v2:packages/sample-server/src/x.ts",
                     "api:odoo@18.0:/jsonrpc#object.execute_kw",
                     "api:sample@v2:/rest/open-api/core#/paths/~1companies/post"):
            with self.subTest(text=text):
                self.assertEqual(Citation.parse(text).text, text)

    def test_every_spelling_this_repository_used_to_ship_is_now_refused(self):
        """The point of the grammar is that the old entries do not survive it."""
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

    def test_a_skill_whose_provenance_does_not_parse_does_not_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._artifact(["fixture:companies"], Path(tmp) / "skill.json")
            with self.assertRaisesRegex(ValueError, "provenance entry must read"):
                BusinessSkill.load(path)

    def test_a_repeated_citation_does_not_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._artifact(["src:fixture@v1:a.json#x", "src:fixture@v1:a.json#x"],
                                  Path(tmp) / "skill.json")
            with self.assertRaisesRegex(ValueError, "unique"):
                BusinessSkill.load(path)

    def test_every_shipped_skill_artifact_parses(self):
        """Shipped Markdown packages parse without importing an application.

        Read as files, never imported: the core suite must still run with no application
        distribution installed, which is the boundary `check_core_boundary.py` guards.
        Any shipped example SKILL.md is validated when present, alongside a synthetic
        package verifying the legacy `SkillArtifact.load()` contract directly.
        """
        from web_operation_agent.skills import SkillArtifact
        root = Path(__file__).resolve().parents[4] / "examples"
        if root.is_dir():
            artifacts = [path for path in root.rglob("SKILL.md")
                         if "skills" in path.parts and "build" not in path.parts]
            for path in artifacts:
                with self.subTest(path=str(path.relative_to(root))):
                    namespace = path.relative_to(root).parts[0]
                    skill = SkillArtifact.load(path.parent, namespace=namespace)
                    self.assertTrue(skill.body.strip())
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "sample-op"
            (pkg / "agents").mkdir(parents=True)
            (pkg / "SKILL.md").write_text(
                "---\nname: sample-op\ndescription: Sample legacy Skill package.\n---\n\nFollow the verified flow.\n",
                encoding="utf-8",
            )
            (pkg / "agents" / "woa.toml").write_text(
                'schema_version = 1\nscope_entities = ["item"]\nwrite_operations = ["create_item"]\n',
                encoding="utf-8",
            )
            skill = SkillArtifact.load(pkg, namespace="synthetic")
            self.assertEqual(skill.name, "sample-op")
            self.assertEqual(skill.write_operations, ("create_item",))
            self.assertTrue(skill.body.strip())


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

        with tempfile.TemporaryDirectory() as tmp:
            skill = _skill(Path(tmp) / "query-skill.json")
            loaded = {skill.skill_id}
            runtime = BusinessToolRuntime((skill,), _Executor(), application_id="fixture")
            with self.assertRaises(BusinessToolRequestError) as request:
                runtime.execute("not_registered", {}, set())
            self.assertEqual(request.exception.code, "business_request")
            with self.assertRaises(BusinessToolIdentityError) as identity:
                runtime.execute(
                    "query_companies", {}, loaded,
                    context=_operation_context(application_id="another-app"))
            self.assertEqual(identity.exception.code, "business_identity")
            unavailable_runtime = BusinessToolRuntime((skill,), FailingExecutor())
            with self.assertRaises(BusinessToolUnavailableError) as unavailable:
                unavailable_runtime.execute("query_companies", {}, loaded)
            self.assertEqual(unavailable.exception.code, "business_unavailable")
            contract_runtime = BusinessToolRuntime((skill,), InvalidResultExecutor())
            with self.assertRaises(BusinessToolContractError) as contract:
                contract_runtime.execute("query_companies", {}, loaded)
            self.assertEqual(contract.exception.code, "business_contract")

    def test_bound_tool_requires_application_and_declared_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = _skill(Path(tmp) / "query-skill.json")
            runtime = BusinessToolRuntime(
                (skill,), _Executor(), application_id="fixture",
                required_scopes={"query_companies": "companies:read"})
            loaded = {skill.skill_id}
            result = runtime.execute(
                "query_companies", {}, loaded,
                context=_operation_context(scopes=("companies:read",)))
            self.assertEqual(result.content["matched_count"], 1)
            with self.assertRaises(BusinessToolPermissionError) as refused:
                runtime.execute(
                    "query_companies", {}, loaded,
                    context=_operation_context(scopes=("companies:write",)))
            self.assertEqual(refused.exception.required_scope, "companies:read")
            with self.assertRaisesRegex(BusinessToolError, "another application"):
                runtime.execute(
                    "query_companies", {}, loaded,
                    context=_operation_context(application_id="another-app"))

    def test_mutation_proposal_cannot_cross_operation_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = _write_skill(Path(tmp) / "write-skill.json")
            executor = _MutationExecutor()
            runtime = BusinessToolRuntime(
                (skill,), executor, application_id="fixture",
                required_scopes={"create_company": "companies:write"})
            loaded = {skill.skill_id}
            first = _operation_context(operation_id="op-1")
            second = _operation_context(operation_id="op-2")
            proposal = runtime.prepare_mutation(
                "create_company", {"name": "Acme"}, loaded, context=first)
            self.assertEqual(
                proposal.operation_context_digest, first.binding_digest)
            with self.assertRaisesRegex(BusinessToolError, "another operation context"):
                runtime.execute_mutation(
                    proposal, proposal.content_digest, loaded, context=second)
            self.assertEqual(executor.executions, 0)

    def test_skill_can_load_from_bytes_with_a_logical_artifact_uri(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "skill.json"
            from_path = _skill(path)
            raw = path.read_bytes()
            from_bytes = BusinessSkill.from_bytes(
                raw, artifact_uri="memory://fixture/companies-query.json")

            self.assertEqual(from_bytes.loaded_card(), from_path.loaded_card())
            self.assertEqual(from_bytes.artifact_sha256, from_path.artifact_sha256)
            self.assertEqual(
                from_bytes.artifact_uri, "memory://fixture/companies-query.json")
            self.assertEqual(from_bytes.artifact_path, from_bytes.artifact_uri)
            with self.assertRaisesRegex(TypeError, "must be bytes"):
                BusinessSkill.from_bytes(  # type: ignore[arg-type]
                    raw.decode(), artifact_uri="memory://fixture/skill.json")
            with self.assertRaisesRegex(ValueError, "artifact_uri"):
                BusinessSkill.from_bytes(raw, artifact_uri="")

    def test_registered_tool_is_available_without_loading_a_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = _skill(Path(tmp) / "skill.json")
            runtime = BusinessToolRuntime((skill,), _Executor())
            relevant = runtime.relevant("Which companies are in this workspace?")
            self.assertEqual([item.skill_id for item in relevant], [skill.skill_id])
            self.assertEqual(
                [item["function"]["name"] for item in runtime.available_schemas(
                    allow_mutations=False)], ["query_companies"])
            self.assertIsInstance(runtime.execute("query_companies", {}, set()),
                                  BusinessToolResult)
            loaded, error = runtime.load(skill.skill_id, {skill.skill_id})
            self.assertEqual(error, "")
            self.assertEqual(loaded, skill)
            self.assertEqual(
                [item["function"]["name"] for item in runtime.available_schemas(
                    allow_mutations=False)],
                ["query_companies"])

    def test_tool_catalog_filters_write_and_actor_scope_without_consulting_skills(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = _write_skill(Path(tmp) / "write-skill.json")
            runtime = BusinessToolRuntime(
                (skill,), _MutationExecutor(),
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
            # Only the writes the request asks for are offered.
            self.assertEqual(names(allow_mutations=True, writes=frozenset()), [])
            self.assertEqual(names(allow_mutations=True,
                                   writes=runtime.requested_writes("Create company Acme")),
                             ["create_company"])
            self.assertEqual(runtime.requested_writes("List the companies"), frozenset())

    def test_empty_trigger_match_uses_a_bounded_read_only_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = _skill(Path(tmp) / "skill.json")
            runtime = BusinessToolRuntime((skill,), _Executor())
            selection = runtime.select(
                "Show the current workspace overview", allow_mutations=False)

            self.assertTrue(selection.fallback_used)
            self.assertEqual(selection.trigger_matches, ())
            self.assertEqual(selection.candidate_ids, (skill.skill_id,))

    def test_skill_instruction_cannot_reference_an_unavailable_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "skill.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "skill_id": "fixture.invalid-tool",
                "title": "Invalid tool reference",
                "intent": "Prove instruction and callable surfaces stay aligned.",
                "triggers": ["invalid"],
                "instructions": ["Call delete_everything before answering."],
                "tool_names": ["query_companies"],
                "provenance": ["src:fixture@v1:invalid.json#invalid"],
                "read_only": True,
            }))
            with self.assertRaisesRegex(ValueError, "unavailable.*delete_everything"):
                BusinessToolRuntime((BusinessSkill.load(path),), _Executor())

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

    def test_skill_cannot_recommend_a_tool_missing_from_the_executor(self):
        class EmptyExecutor:
            @staticmethod
            def tool_schemas():
                return ()

            @staticmethod
            def tool_effects():
                return {}

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "not registered"):
                BusinessToolRuntime((_skill(Path(tmp) / "skill.json"),), EmptyExecutor())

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

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(TypeError, "MutationJournalDurability"):
                BusinessToolRuntime(
                    (_skill(Path(tmp) / "skill.json"),), _Executor(),
                    mutation_journal=UnclassifiedJournal())

    def test_read_only_skill_cannot_expose_a_write_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "skill.json"
            data = json.loads(Path(_skill(path).artifact_path).read_text())
            data["tool_names"] = ["create_company"]
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "read-only"):
                BusinessToolRuntime((BusinessSkill.load(path),), _MutationExecutor())

    def test_separate_runtimes_share_normalized_business_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = _write_skill(Path(tmp) / "write-skill.json")
            journal = MemoryMutationJournal()
            executors = [_MutationExecutor(), _MutationExecutor()]
            runtimes = [BusinessToolRuntime((skill,), executor, mutation_journal=journal)
                        for executor in executors]
            proposals = [runtime.prepare_mutation(
                "create_company", {"name": name}, {skill.skill_id})
                for runtime, name in zip(runtimes, (" Acme ", "Acme"))]
            self.assertNotEqual(proposals[0].content_digest, proposals[1].content_digest)
            journal.claim(proposals[0].content_digest, "")
            with self.assertRaisesRegex(BusinessMutationBlockedError, "business key") as blocked:
                runtimes[1].execute_mutation(
                    proposals[1], proposals[1].content_digest, {skill.skill_id})
            self.assertEqual(blocked.exception.reason, "business_key_unresolved")
            self.assertEqual(executors[1].executions, 0)

    def test_preparation_only_refuses_even_exact_approval_before_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = _write_skill(Path(tmp) / "write-skill.json")
            executor = _MutationExecutor()
            journal = MemoryMutationJournal()
            runtime = BusinessToolRuntime((skill,), executor, mutation_journal=journal,
                                          mutation_dispatch_enabled=False)
            loaded = {skill.skill_id}
            proposal = runtime.prepare_mutation("create_company", {"name": "Acme"}, loaded)
            for digest in ("0" * 64, proposal.content_digest, proposal.content_digest):
                with self.assertRaises(BusinessMutationBlockedError) as error:
                    runtime.execute_mutation(proposal, digest, loaded)
                self.assertEqual(error.exception.reason, "preparation_only")
            self.assertEqual(executor.executions, 0)
            self.assertEqual(journal.get(proposal.content_digest).state, "prepared")

    def test_mutation_requires_exact_approval_and_is_single_use(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = _write_skill(Path(tmp) / "write-skill.json")
            executor = _MutationExecutor()
            journal = MemoryMutationJournal()
            runtime = BusinessToolRuntime(
                (skill,), executor, mutation_journal=journal)
            loaded = {skill.skill_id}
            with self.assertRaisesRegex(BusinessToolError, "explicit approval"):
                runtime.execute("create_company", {"name": " Acme "}, loaded)
            proposal = runtime.prepare_mutation(
                "create_company", {"name": " Acme "}, loaded)
            self.assertEqual(proposal.args, {"name": "Acme"})
            with self.assertRaisesRegex(BusinessToolError, "does not match"):
                runtime.execute_mutation(proposal, "0" * 64, loaded)
            self.assertEqual(executor.executions, 0)
            result = runtime.execute_mutation(
                proposal, proposal.content_digest, loaded)
            self.assertTrue(result.content["created"])
            self.assertEqual(executor.executions, 1)
            self.assertEqual(
                journal.get(proposal.content_digest).state, "completed")
            self.assertEqual(
                journal.get(proposal.content_digest).result_digest,
                result.content_digest)
            with self.assertRaisesRegex(BusinessMutationBlockedError, "already completed") as reused:
                runtime.execute_mutation(proposal, proposal.content_digest, loaded)
            self.assertEqual(reused.exception.reason, "already_consumed")
            self.assertEqual(executor.executions, 1)

    def test_indeterminate_mutation_is_consumed_and_cannot_be_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = _write_skill(Path(tmp) / "write-skill.json")
            executor = _MutationExecutor(indeterminate=True)
            journal = MemoryMutationJournal()
            runtime = BusinessToolRuntime(
                (skill,), executor, mutation_journal=journal)
            proposal = runtime.prepare_mutation(
                "create_company", {"name": "Acme"}, {skill.skill_id})
            with self.assertRaises(BusinessMutationIndeterminate):
                runtime.execute_mutation(
                    proposal, proposal.content_digest, {skill.skill_id})
            self.assertEqual(
                journal.get(proposal.content_digest).state, "indeterminate")
            with self.assertRaisesRegex(BusinessToolError, "already indeterminate"):
                runtime.execute_mutation(
                    proposal, proposal.content_digest, {skill.skill_id})
            self.assertEqual(executor.executions, 1)

    def test_unverified_adapter_postcondition_keeps_acknowledged_write_indeterminate(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = _write_skill(Path(tmp) / "write-skill.json")
            executor = _MutationExecutor()
            journal = MemoryMutationJournal()
            runtime = BusinessToolRuntime(
                (skill,), executor, mutation_journal=journal,
                postcondition_verifier=ResultPostconditionVerifier((
                    ("create_company", ("content.readback_verified",)),
                )))
            loaded = {skill.skill_id}
            proposal = runtime.prepare_mutation(
                "create_company", {"name": "Acme"}, loaded)

            with self.assertRaisesRegex(
                    BusinessMutationIndeterminate, "not verified"):
                runtime.execute_mutation(
                    proposal, proposal.content_digest, loaded)

            self.assertEqual(executor.executions, 1)
            self.assertEqual(
                journal.get(proposal.content_digest).state, "indeterminate")

    def test_missing_durable_completion_turns_success_into_indeterminate(self):
        class BrokenFinishJournal(MemoryMutationJournal):
            def finish(self, proposal_digest, state, *, result_digest="", now_ms=None):
                if state == "completed":
                    raise MutationJournalError("disk unavailable")
                return super().finish(
                    proposal_digest, state, result_digest=result_digest,
                    now_ms=now_ms)

        with tempfile.TemporaryDirectory() as tmp:
            skill = _write_skill(Path(tmp) / "write-skill.json")
            executor = _MutationExecutor()
            journal = BrokenFinishJournal()
            runtime = BusinessToolRuntime(
                (skill,), executor, mutation_journal=journal)
            proposal = runtime.prepare_mutation(
                "create_company", {"name": "Acme"}, {skill.skill_id})
            with self.assertRaisesRegex(
                    BusinessMutationIndeterminate, "durable outcome"):
                runtime.execute_mutation(
                    proposal, proposal.content_digest, {skill.skill_id})
            self.assertEqual(executor.executions, 1)
            self.assertEqual(
                journal.get(proposal.content_digest).state, "dispatching")
