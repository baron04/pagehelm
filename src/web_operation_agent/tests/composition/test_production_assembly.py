"""Tests for shared core ProductionAssembly and DeclarativeSessionHost controls."""
from __future__ import annotations

from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from web_operation_agent.business.approvals import ApprovalWatch
from web_operation_agent.business.control import ApprovalGrant
from web_operation_agent.business.write_admission import WriteNotEnabled, WriteRateLimited
from web_operation_agent.declarative import (
    DeclarativeAppSpec,
    DeclarativeApplicationAdapter,
    DeclarativeHostConfig,
    DeclarativeModelGoalPort,
    DeclarativeSessionHost,
    EntitySpec,
    FieldSpec,
    PageSpec,
    ResolvedActor,
    TypedWriteSpec,
    build_declarative_profile,
)
from web_operation_agent.execution.business_mutations import execute_business_mutation
from web_operation_agent.execution.product import AgentTurnError, AgentTurnErrorCode, AgentTurnExecution
from web_operation_agent.execution.receipt import MeasuredChat, TurnReceipt
from web_operation_agent.execution.runstate import _Turn
from web_operation_agent.execution.turn_trace import TurnTrace
from web_operation_agent.goal.skill_writes import SkillWrites
from web_operation_agent.modeling.chat import FallbackChat
from web_operation_agent.modeling.client import (
    ChatModel,
    KeyedLimitedChat,
    ProviderConnectionPool,
    ProviderError,
    SpendMeter,
)
from web_operation_agent.modeling.egress import AuditedChat, ProviderEgressError, ProviderEgressPolicy
from web_operation_agent.privacy import SessionHandoffPolicy
from web_operation_agent.schemas import PageObservation
from web_operation_agent.state.conversation import SQLiteConversationState
from web_operation_agent.state.identity import OperationContext
from web_operation_agent.state.ledger import SessionLedger

_WOA_ENV_KEYS = (
    "WOA_READ_ONLY",
    "WOA_DAILY_ALLOWANCE_CNY",
    "WOA_DAILY_TOTAL_CAP_CNY",
    "WOA_MONTHLY_TOTAL_CAP_CNY",
    "WOA_WRITE_LIMIT_PER_HOUR",
    "WOA_WRITE_ACTORS",
)
_TEST_PRICE = {"input_per_m": 1.0, "output_per_m": 1.0, "cache_read_per_m": 0.5}
_OBS = PageObservation(
    schema_version=1,
    epoch=1,
    url="https://app.example.test/items",
    title="Items",
    landmarks=[],
    elements=[],
)


class _StubChat:
    model = "stub-model"

    def __init__(self):
        self.calls: list[str] = []

    def complete(self, messages, tools, run_id, max_tokens=None, options=None, timeout_s=None):
        self.calls.append(run_id)
        return {"role": "assistant", "content": "ok", "tool_calls": []}

    def complete_cancellable(self, messages, tools, run_id, *, cancelled, max_tokens=None, options=None, timeout_s=None):
        self.calls.append(run_id)
        return {"role": "assistant", "content": "ok", "tool_calls": []}


def _clean_env(**extra: str) -> dict[str, str]:
    base = {k: v for k, v in os.environ.items() if k not in _WOA_ENV_KEYS}
    base.update(extra)
    return base


def _write_skill(skills_dir: Path) -> Path:
    skill_dir = skills_dir / "create-item"
    (skill_dir / "agents").mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: create-item\ndescription: Create one synthetic item.\n---\n# Create Item\n",
        encoding="utf-8",
    )
    (skill_dir / "agents" / "woa.toml").write_text(
        'schema_version = 1\nscope_entities = ["items"]\nwrite_operations = ["create_item"]\n',
        encoding="utf-8",
    )
    return skills_dir


def _make_adapter(
    *,
    actor_id: str,
    dispatched: list[dict],
    allow_mutations: bool,
    mutation_journal=None,
    skills_dir: Path | None = None,
) -> DeclarativeApplicationAdapter:
    resolved = ResolvedActor(
        actor_id=actor_id,
        permissions=frozenset({"items:read", "items:write"}),
        tenant_id="tenant-a",
        workspace_id="ws-1",
    )

    def _dispatch(_executor, proposed: dict) -> str:
        rec_id = f"item-{len(dispatched) + 1}"
        dispatched.append({"id": rec_id, **proposed})
        return rec_id

    write_spec = TypedWriteSpec(
        name="create_item",
        description="Create one synthetic item.",
        parameters={
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
        },
        entity="items",
        operation_action="create",
        required_scope="items:write",
        normalizer=lambda args: {"name": str(args.get("name") or "").strip()},
        effect_summary="Create one item",
        targets_fn=lambda proposed: (proposed["name"],),
        reconcile_key_fn=lambda proposed: f"item:{proposed['name']}",
        dispatch_fn=_dispatch,
        readback_fn=lambda _ex, proposed, rec_id: {"id": rec_id, "name": proposed["name"]},
    )
    spec = DeclarativeAppSpec(
        application_id="synthetic.items",
        display_name="Synthetic Items",
        entities=(
            EntitySpec(
                name="items",
                label="Items",
                list_endpoint="/api/items",
                fields=(FieldSpec(name="id", label="ID"), FieldSpec(name="name", label="Name")),
                read_scope="items:read",
                write_scope="items:write",
            ),
        ),
        pages=(PageSpec(key="items", label="Items", route="/items", entity="items"),),
        page_resolver=lambda _cred: resolved,
        delegated_resolver=lambda: resolved,
        tool_route_patterns=(r"/items",),
        session_handoff_query_keys=frozenset({"customTicket"}),
        skills_dir=skills_dir,
        write_specs=(write_spec,) if allow_mutations else (),
        default_read_scope="items:read",
        default_write_scope="items:write",
    )
    return DeclarativeApplicationAdapter(
        spec,
        "https://app.example.test",
        api_token=f"api-tok-{actor_id}",
        allow_mutations=allow_mutations,
        mutation_journal=mutation_journal,
        standard_skills=bool(allow_mutations and skills_dir is not None),
    )


def _open_session(host: DeclarativeSessionHost, actor_id: str, dispatched: list[dict]):
    skills_dir = _write_skill(host.config.state_dir / "skills") if host.config.allow_mutations else None
    host.open_or_reuse_session(
        actor_id=actor_id,
        runtime_instance_id="tab-1",
        session_token=f"tok-{actor_id}",
        session_prefix="synth",
        adapter_factory=lambda: _make_adapter(
            actor_id=actor_id,
            dispatched=dispatched,
            allow_mutations=host.config.allow_mutations,
            mutation_journal=host.mutation_journal if host.config.allow_mutations else None,
            skills_dir=skills_dir,
        ),
        page_credential=f"session={actor_id}",
        delegation_prefix="synth-del",
        supported_scope="Read and create synthetic items.",
        goal_port_factory=lambda adapter: DeclarativeModelGoalPort(adapter),
        profile_factory=lambda adapter, gp: build_declarative_profile(adapter, gp),
    )
    return host._sessions[(actor_id, "tab-1")]


def _make_approvals(ledger: SessionLedger, principal, session_id: str, turn_id: str, prompts: list[str]) -> ApprovalWatch:
    def _approve(proposal, context=None, **_kw):
        prompts.append(proposal.content_digest)
        return ApprovalGrant(
            approval_id=f"ap-{len(prompts)}",
            decision="approved",
            plan_digest=proposal.content_digest,
            decided_at=time.time(),
            operation_context_digest=context.binding_digest if context is not None else "",
        )

    watch = ApprovalWatch(
        ledger=ledger,
        run_id=f"run-{turn_id}",
        principal=principal,
        session_id=session_id,
        turn_id=turn_id,
        business_approval=_approve,
        cancelled=lambda: False,
    )
    watch.start_turn(int(time.time() * 1000) + 60_000)
    return watch


def _make_context(principal, session_id: str, turn_id: str) -> OperationContext:
    now_ms = int(time.time() * 1000)
    return OperationContext(
        principal=principal,
        session_id=session_id,
        turn_id=turn_id,
        operation_id=f"op-{turn_id}",
        issued_at=now_ms,
        expires_at=now_ms + 60_000,
    )


def _run_skill_write(executor, principal, session_id: str, name: str, ledger_path: Path, prompts: list[str]):
    approvals = _make_approvals(SessionLedger(ledger_path, name), principal, session_id, name, prompts)
    writes = SkillWrites(executor.application, approvals, write_admission=executor.write_admission)
    writes.load(writes.catalog()[0][0].skill_id, step=1)
    return writes.propose("create_item", {"name": name}, step=1, texts=(f"Create {name}",))


@contextmanager
def _loopback_chat_server():
    calls: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            calls.append(body)
            payload = json.dumps(
                {
                    "id": "chatcmpl-local-1",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 50_000, "completion_tokens": 20_000},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", calls
    finally:
        server.shutdown()
        server.server_close()


def _make_local_chat_model(run_dir: Path, base_url: str, guard=None) -> tuple[ChatModel, SpendMeter]:
    meter = SpendMeter(ledger=run_dir / "inner.jsonl", price=_TEST_PRICE)
    cm = ChatModel(
        meter,
        env={
            "AGENT_OPENAI_BASE_URL": base_url,
            "AGENT_OPENAI_API_KEY": "",
            "AGENT_OPENAI_MODEL": "local-metered-model",
            "AGENT_MODEL_SELF_HOSTED": "true",
        },
        self_hosted=True,
        runtime_guard=guard,
    )
    cm.meter.price = _TEST_PRICE
    return cm, meter


class DeclarativeProductionAssemblyTests(unittest.TestCase):
    def test_env_and_model_env_controls_presets_and_fail_closed_validation(self):
        with tempfile.TemporaryDirectory() as td:
            # model_env file supplies provider preset + WOA_* production controls.
            ollama_env = Path(td) / "ollama.env"
            ollama_env.write_text(
                "AGENT_PROVIDER=ollama\nAGENT_OPENAI_MODEL=local-qwen\n"
                "WOA_DAILY_ALLOWANCE_CNY=2.5\nWOA_DAILY_TOTAL_CAP_CNY=10\n"
                "WOA_MONTHLY_TOTAL_CAP_CNY=50\nWOA_WRITE_LIMIT_PER_HOUR=7\n"
                "WOA_WRITE_ACTORS=tenant-a, tenant-b:alice\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, _clean_env(), clear=True):
                cfg = DeclarativeHostConfig(
                    state_dir=Path(td) / "s1", port=0, model_env=ollama_env, allow_mutations=True
                )
                host = DeclarativeSessionHost(cfg)
                try:
                    self.assertEqual(cfg.daily_allowance_cny, 2.5)
                    self.assertEqual(cfg.write_limit_per_hour, 7)
                    self.assertEqual(cfg.write_actors, frozenset({"tenant-a", "tenant-b:alice"}))
                    self.assertIsNotNone(host.allowance)
                    self.assertIsNotNone(host.spend_cap)
                    self.assertIsNotNone(host.write_admission)
                    self.assertIsInstance(host.connection_pool, ProviderConnectionPool)
                    resolved = host._model_env_dict()
                    self.assertEqual(resolved["AGENT_OPENAI_BASE_URL"], "http://localhost:11434/v1")
                    self.assertEqual(resolved["AGENT_MODEL_SELF_HOSTED"], "true")
                finally:
                    host.close()

            # Vendor key alone expands official preset without AGENT_OPENAI_BASE_URL.
            ds_env = Path(td) / "deepseek.env"
            ds_env.write_text("DEEPSEEK_API_KEY=synthetic-test-key\n", encoding="utf-8")
            with patch.dict(os.environ, _clean_env(), clear=True):
                host_ds = DeclarativeSessionHost(
                    DeclarativeHostConfig(state_dir=Path(td) / "s2", port=0, model_env=ds_env)
                )
                try:
                    resolved_ds = host_ds._model_env_dict()
                    self.assertEqual(resolved_ds["AGENT_PROVIDER"], "deepseek")
                    self.assertEqual(resolved_ds["AGENT_OPENAI_BASE_URL"], "https://api.deepseek.com")
                    self.assertEqual(resolved_ds["AGENT_OPENAI_MODEL"], "deepseek-flash")
                finally:
                    host_ds.close()

            # Invalid env values and WOA_READ_ONLY conflicts/typos fail closed.
            for bad_env in (
                {"WOA_WRITE_LIMIT_PER_HOUR": "0"},
                {"WOA_DAILY_ALLOWANCE_CNY": "-1"},
                {"WOA_DAILY_TOTAL_CAP_CNY": "nan"},
                {"WOA_WRITE_ACTORS": "invalid actor"},
                {"WOA_READ_ONLY": "tru"},
            ):
                with patch.dict(os.environ, _clean_env(**bad_env), clear=True):
                    with self.assertRaises(ValueError):
                        DeclarativeHostConfig(state_dir=Path(td) / "bad", port=0)
            ro_env = Path(td) / "ro.env"
            ro_env.write_text("WOA_READ_ONLY=true\n", encoding="utf-8")
            with patch.dict(os.environ, _clean_env(), clear=True):
                with self.assertRaises(ValueError):
                    DeclarativeHostConfig(state_dir=Path(td) / "ro", port=0, model_env=ro_env, allow_mutations=True)

    def test_write_rollout_and_persistent_rate_limit_across_model_loop_and_step_executor(self):
        with tempfile.TemporaryDirectory() as td:
            dispatched: list[dict] = []
            env = _clean_env(WOA_WRITE_ACTORS="tenant-a:alice", WOA_WRITE_LIMIT_PER_HOUR="1")
            with patch.dict(os.environ, env, clear=True):
                # 1. model_loop=True: unlisted actor refused before approval; listed actor passes once.
                state_ml = Path(td) / "ml"
                host1 = DeclarativeSessionHost(
                    DeclarativeHostConfig(state_dir=state_ml, port=0, allow_mutations=True, model_loop=True),
                    chat_factory=lambda _c, _d, _g: (_StubChat(), None),
                )
                try:
                    bob_s, bob_p = _open_session(host1, "bob", dispatched)
                    bob_prompts: list[str] = []
                    bob_out = _run_skill_write(bob_s.runner.executor, bob_p, bob_s.channel.session_id, "BobNope", state_ml / "b.jsonl", bob_prompts)
                    self.assertEqual(bob_out.state, "refused")
                    self.assertIsInstance(bob_out.error, WriteNotEnabled)
                    self.assertEqual(bob_prompts, [])

                    alice_s, alice_p = _open_session(host1, "alice", dispatched)
                    alice_prompts: list[str] = []
                    alice_out = _run_skill_write(alice_s.runner.executor, alice_p, alice_s.channel.session_id, "First", state_ml / "a1.jsonl", alice_prompts)
                    self.assertEqual(alice_out.state, "completed")
                    self.assertEqual((len(alice_prompts), len(dispatched)), (1, 1))
                finally:
                    host1.close()

                # Simulated restart on same state_dir: Alice's 2nd write is rate-limited before approval.
                host2 = DeclarativeSessionHost(
                    DeclarativeHostConfig(state_dir=state_ml, port=0, allow_mutations=True, model_loop=True),
                    chat_factory=lambda _c, _d, _g: (_StubChat(), None),
                )
                try:
                    alice_s2, alice_p2 = _open_session(host2, "alice", dispatched)
                    prompts2: list[str] = []
                    out2 = _run_skill_write(alice_s2.runner.executor, alice_p2, alice_s2.channel.session_id, "Second", state_ml / "a2.jsonl", prompts2)
                    self.assertEqual(out2.state, "refused")
                    self.assertIsInstance(out2.error, WriteRateLimited)
                    self.assertEqual((prompts2, len(dispatched)), ([], 1))
                finally:
                    host2.close()

                # 2. model_loop=False (AgentTurnExecutor / execute_business_mutation): typed audit error codes + record().
                step_dispatched: list[dict] = []
                state_step = Path(td) / "step"
                host_step = DeclarativeSessionHost(
                    DeclarativeHostConfig(state_dir=state_step, port=0, allow_mutations=True, model_loop=False),
                    chat_factory=lambda _c, _d, _g: (_StubChat(), None),
                )
                try:
                    bob_s, bob_p = _open_session(host_step, "bob", step_dispatched)
                    skill_id = next(iter(bob_s.runner.executor.application.ports.operations.skills.artifacts)).skill_id
                    bob_ledger = state_step / "bob-step.jsonl"
                    bob_prompts = []
                    bob_ctx = _make_context(bob_p, bob_s.channel.session_id, "t-bob")
                    execute_business_mutation(
                        self._make_step_session(bob_s.runner.executor, SessionLedger(bob_ledger, "rb"), _make_approvals(SessionLedger(bob_ledger, "rb"), bob_p, bob_s.channel.session_id, "t-bob", bob_prompts), skill_id),
                        _Turn(result=MagicMock(), started_at=time.monotonic(), step=1, messages=[], obs=_OBS, successful_business_tools=0),
                        {"id": "c-bob", "function": {"name": "create_item", "arguments": "{}"}},
                        "create_item",
                        {"intent": "execute", "supporting_skill": skill_id, "name": "Nope"},
                        bob_ctx,
                        bob_ctx.audit_projection(),
                    )
                    self.assertEqual(bob_prompts, [])
                    self.assertIn('"error_code": "write_not_enabled"', bob_ledger.read_text(encoding="utf-8"))

                    alice_s, alice_p = _open_session(host_step, "alice", step_dispatched)
                    alice_ledger_path = state_step / "alice-step.jsonl"
                    alice_ledger = SessionLedger(alice_ledger_path, "ra")
                    alice_prompts = []
                    alice_step = self._make_step_session(
                        alice_s.runner.executor,
                        alice_ledger,
                        _make_approvals(alice_ledger, alice_p, alice_s.channel.session_id, "t-a1", alice_prompts),
                        skill_id,
                    )
                    ctx1 = _make_context(alice_p, alice_s.channel.session_id, "t-a1")
                    with patch(
                        "web_operation_agent.execution.business_mutations.observe_after_business_mutation",
                        return_value=(MagicMock(observation=_OBS), {"state": "clean", "refused_requests": []}, True),
                    ):
                        execute_business_mutation(
                            alice_step,
                            _Turn(result=MagicMock(), started_at=time.monotonic(), step=1, messages=[], obs=_OBS, successful_business_tools=0),
                            {"id": "c-a1", "function": {"name": "create_item", "arguments": "{}"}},
                            "create_item",
                            {"intent": "execute", "supporting_skill": skill_id, "name": "StepFirst"},
                            ctx1,
                            ctx1.audit_projection(),
                        )
                    ctx2 = _make_context(alice_p, alice_s.channel.session_id, "t-a2")
                    execute_business_mutation(
                        alice_step,
                        _Turn(result=MagicMock(), started_at=time.monotonic(), step=2, messages=[], obs=_OBS, successful_business_tools=1),
                        {"id": "c-a2", "function": {"name": "create_item", "arguments": "{}"}},
                        "create_item",
                        {"intent": "execute", "supporting_skill": skill_id, "name": "StepSecond"},
                        ctx2,
                        ctx2.audit_projection(),
                    )
                    self.assertEqual((len(step_dispatched), len(alice_prompts)), (1, 1))
                    self.assertIn('"error_code": "write_rate_limited"', alice_ledger_path.read_text(encoding="utf-8"))
                finally:
                    host_step.close()

    def test_real_chat_model_metering_rebinds_factory_subclass_fallback_and_pool(self):
        with _loopback_chat_server() as (base_url, http_calls), tempfile.TemporaryDirectory() as td:
            env = _clean_env(WOA_DAILY_ALLOWANCE_CNY="0.05", WOA_DAILY_TOTAL_CAP_CNY="0.06")
            with patch.dict(os.environ, env, clear=True):
                # Case A: custom chat_factory returning real ChatModel (and checking pool reuse + actor isolation).
                http_calls.clear()
                host_a = DeclarativeSessionHost(
                    DeclarativeHostConfig(state_dir=Path(td) / "a", port=0, model_loop=True),
                    chat_factory=lambda _c, d, g: _make_local_chat_model(d, base_url, g),
                )
                try:
                    alice_s, _ = _open_session(host_a, "alice", [])
                    chat_a = alice_s.runner.executor.chat
                    inner_cm = chat_a._delegate._delegate
                    self.assertIs(inner_cm._connections, host_a.connection_pool)
                    self.assertFalse(inner_cm._owns_connections)

                    self.assertEqual(chat_a.complete([{"role": "user", "content": "hi"}], None, "r1")["content"], "ok")
                    self.assertEqual((len(http_calls), chat_a.meter.calls), (1, 1))
                    self.assertTrue(host_a.ledger.is_file())
                    with self.assertRaises(ProviderError) as err:
                        chat_a.complete([{"role": "user", "content": "hi2"}], None, "r2")
                    self.assertEqual(err.exception.code, "provider_allowance_spent")
                    cap_res = alice_s.runner.executor.execute(
                        {"message_id": "m-a", "text": "next", "page_url": "https://app.example.test/items"}
                    )
                    self.assertIsInstance(cap_res, AgentTurnExecution)
                    self.assertEqual(cap_res.terminal_reason, "daily_cap_exceeded")
                    self.assertEqual(len(http_calls), 1)
                finally:
                    host_a.close()

                # Case B: subclass overriding _new_chat (like NativeContactsHost) & FallbackChat recursion.
                http_calls.clear()

                class _SubclassHost(DeclarativeSessionHost):
                    def _new_chat(self, run_dir: Path, principal_key: str):
                        p1, m1 = _make_local_chat_model(run_dir, base_url, self.provider_guard)
                        p2, _ = _make_local_chat_model(run_dir, base_url, self.provider_guard)
                        return KeyedLimitedChat(FallbackChat(p1, p2), self.principal_admission, principal_key), m1

                host_b = _SubclassHost(DeclarativeHostConfig(state_dir=Path(td) / "b", port=0, model_loop=True))
                try:
                    alice_s, _ = _open_session(host_b, "alice", [])
                    chat_b = alice_s.runner.executor.chat
                    chat_b.complete([{"role": "user", "content": "hi"}], None, "rb1")
                    self.assertEqual((len(http_calls), chat_b.meter.calls), (1, 1))
                    with self.assertRaises(ProviderError) as err_b:
                        chat_b.complete([{"role": "user", "content": "hi2"}], None, "rb2")
                    self.assertEqual(err_b.exception.code, "provider_allowance_spent")
                    self.assertEqual(len(http_calls), 1)
                finally:
                    host_b.close()

                # Case C: subclass calling super()._new_chat keeps one consistent allowance key.
                http_calls.clear()

                class _SuperHost(DeclarativeSessionHost):
                    def _new_chat(self, run_dir: Path, principal_key: str):
                        return super()._new_chat(run_dir, principal_key)

                host_c = _SuperHost(
                    DeclarativeHostConfig(state_dir=Path(td) / "c", port=0, model_loop=True),
                    chat_factory=lambda _c, d, g: _make_local_chat_model(d, base_url, g),
                )
                try:
                    alice_s, alice_p = _open_session(host_c, "alice", [])
                    bob_s, _ = _open_session(host_c, "bob", [])
                    expected_key = host_c.production.actor_allowance_key(alice_p.tenant_id, alice_p.actor_id)
                    self.assertEqual(alice_s.runner.executor.chat.meter.allowance_key, expected_key)
                    alice_s.runner.executor.chat.complete([{"role": "user", "content": "hi"}], None, "rc1")
                    with self.assertRaises(ProviderError) as err_c:
                        alice_s.runner.executor.chat.complete_cancellable(
                            [{"role": "user", "content": "hi2"}], None, "rc2", cancelled=lambda: False
                        )
                    self.assertEqual(err_c.exception.code, "provider_allowance_spent")
                    # Without global cap blocking bob (only daily allowance 0.05; increase cap check via fresh allowance):
                    self.assertNotEqual(bob_s.runner.executor.chat.meter.allowance_key, expected_key)
                finally:
                    host_c.close()

    def test_global_spend_cap_monthly_refusal_and_invalid_message_guard(self):
        with tempfile.TemporaryDirectory() as td:
            stub = _StubChat()
            env = _clean_env(WOA_DAILY_TOTAL_CAP_CNY="10.0", WOA_MONTHLY_TOTAL_CAP_CNY="0.10")
            with patch.dict(os.environ, env, clear=True):
                host = DeclarativeSessionHost(
                    DeclarativeHostConfig(state_dir=Path(td), port=0, model_loop=True),
                    chat_factory=lambda _c, _d, _g: (stub, None),
                )
                try:
                    session, _ = _open_session(host, "alice", [])
                    host.spend_cap.record_spend(0.10)
                    res = session.runner.executor.execute(
                        {"message_id": "m-mon", "text": "list items", "page_url": "https://app.example.test/items"}
                    )
                    self.assertIsInstance(res, AgentTurnExecution)
                    self.assertEqual(res.to_json()["terminal_reason"], "monthly_cap_exceeded")
                    self.assertEqual(stub.calls, [])
                    with self.assertRaises(AgentTurnError) as bad_msg:
                        session.runner.executor.execute("not-a-mapping")
                    self.assertEqual(bad_msg.exception.code, AgentTurnErrorCode.INVALID_MESSAGE)
                finally:
                    host.close()

    def test_egress_policy_blocks_handoff_keys_and_credentials_across_chat_wrappers(self):
        with tempfile.TemporaryDirectory() as td:
            stub = _StubChat()
            with patch.dict(os.environ, _clean_env(), clear=True):
                host = DeclarativeSessionHost(
                    DeclarativeHostConfig(state_dir=Path(td), port=0, model_loop=True),
                    chat_factory=lambda _c, _d, _g: (stub, None),
                )
                try:
                    session, _ = _open_session(host, "alice", [])
                    chat = session.runner.executor.chat
                    self.assertIsInstance(chat.egress_policy, ProviderEgressPolicy)
                    self.assertIn("customticket", chat.egress_policy.handoffs.query_keys)

                    leaking_handoff = [{"role": "user", "content": "open https://app.example.test/?customTicket=secret123"}]
                    leaking_secret = [{"role": "user", "content": "api_key=sk-live-secret-999"}]
                    for msg in (leaking_handoff, leaking_secret):
                        with self.assertRaises(ProviderEgressError):
                            chat.complete(msg, None, "r-direct")
                    with self.assertRaises(ProviderEgressError):
                        chat.complete_cancellable(leaking_handoff, None, "r-cancel", cancelled=lambda: False)

                    # MeasuredChat and _TracedChat both preserve egress_policy into AuditedChat.
                    for label, wrapped in (
                        ("measured", MeasuredChat(chat, TurnReceipt(), remaining_s=lambda: 30.0)),
                        ("traced", TurnTrace(Path(td) / "traces", SessionHandoffPolicy.extending(())).chat(chat)),
                    ):
                        ledger_path = Path(td) / f"{label}.jsonl"
                        audited = AuditedChat(wrapped, SessionLedger(ledger_path, f"r-{label}"))
                        with self.assertRaises(ProviderEgressError):
                            audited.complete(leaking_handoff, None, f"r-{label}")
                        self.assertNotIn("provider_egress", ledger_path.read_text(encoding="utf-8") if ledger_path.exists() else "")

                    self.assertEqual(stub.calls, [])
                    self.assertEqual(chat.complete([{"role": "user", "content": "list items"}], None, "r-ok")["content"], "ok")
                    self.assertEqual(len(stub.calls), 1)
                finally:
                    host.close()

    def test_conversation_persistence_pruning_and_default_chat_wiring(self):
        with tempfile.TemporaryDirectory() as td:
            captured: dict = {}

            class _FakeChatModel(_StubChat):
                def __init__(self, meter, **kwargs):
                    super().__init__()
                    self.meter = meter
                    self.egress_policy = kwargs.get("egress_policy")
                    captured.update(kwargs, meter=meter)

            env = _clean_env(
                WOA_DAILY_ALLOWANCE_CNY="3.0",
                WOA_DAILY_TOTAL_CAP_CNY="15.0",
                AGENT_OPENAI_BASE_URL="http://127.0.0.1:11434/v1",
                AGENT_OPENAI_MODEL="local-test-model",
                AGENT_MODEL_SELF_HOSTED="true",
            )
            with (
                patch.dict(os.environ, env, clear=True),
                patch("web_operation_agent.composition.production.ChatModel", _FakeChatModel),
            ):
                host = DeclarativeSessionHost(
                    DeclarativeHostConfig(state_dir=Path(td), port=0, model_loop=True, session_retention_days=7)
                )
                try:
                    session, _ = _open_session(host, "alice", [])
                    self.assertIsInstance(session.runner.executor.conversation_state, SQLiteConversationState)
                    self.assertIs(captured["runtime_guard"], host.provider_guard)
                    self.assertIs(captured["connection_pool"], host.connection_pool)
                    self.assertIs(captured["meter"].allowance, host.allowance)
                    self.assertIs(captured["meter"].global_cap, host.spend_cap)
                    self.assertIn("customticket", captured["egress_policy"].handoffs.query_keys)

                    now_ms = int(time.time() * 1000)
                    old_ms = now_ms - 10 * 86_400_000
                    conv_db = Path(td) / "conversation-state.sqlite3"
                    with closing(sqlite3.connect(conv_db)) as db, db:
                        db.execute(
                            "CREATE TABLE IF NOT EXISTS conversation_contexts "
                            "(conversation_id TEXT PRIMARY KEY, payload TEXT NOT NULL, "
                            "updated INTEGER NOT NULL, page_operation_granted INTEGER NOT NULL DEFAULT 0)"
                        )
                        db.execute("INSERT OR REPLACE INTO conversation_contexts VALUES (?, ?, ?, 0)", ("old-c", "{}", old_ms))
                        db.execute("INSERT OR REPLACE INTO conversation_contexts VALUES (?, ?, ?, 0)", ("new-c", "{}", now_ms))
                    self.assertEqual(host.cleanup(now_ms=now_ms)["conversations_removed"], 1)
                    with closing(sqlite3.connect(conv_db)) as db:
                        remaining = [r[0] for r in db.execute("SELECT conversation_id FROM conversation_contexts").fetchall()]
                    self.assertIn("new-c", remaining)
                    self.assertNotIn("old-c", remaining)
                finally:
                    host.close()

    @staticmethod
    def _make_step_session(executor, ledger: SessionLedger, approvals: ApprovalWatch, skill_id: str):
        class _FakeStepSession:
            def __init__(self):
                self.business_tools = executor.application.business_tools
                self._approvals = approvals
                self._loaded_business_skill_ids = {skill_id}
                self.write_admission = executor.write_admission
                self.ledger = ledger
                self.keep_observations = 2
                self._read_digests = set()
                self._business_routes = set()
                self.evidence = MagicMock()
                self._answers = MagicMock()
                self._feed = MagicMock()
                self.page_actions = 0
                self._evidence_feedback = ""
                self._clarification_feedback = ""

            def _ground(self, *_args, **_kwargs):
                return ""

            def _sync_plan_message(self, _messages):
                return None

            def _render(self, *_args, **_kwargs):
                return "rendered"

            def _resume(self, _turn, messages, _obs, _successful):
                self.resumed_messages = messages
                return messages

        return _FakeStepSession()


if __name__ == "__main__":
    unittest.main()
