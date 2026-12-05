"""Unit contracts for neutral user answers, terminal status mapping, and reason categories."""
from __future__ import annotations

import unittest

from web_operation_agent.answer.answering import StructuredQueryAnswer
from web_operation_agent.business.runtime import BusinessToolResult
from web_operation_agent.execution import product
from web_operation_agent.execution.product import (
    AgentTurnMessage,
    AgentTurnStatus,
)
from web_operation_agent.tests.execution.product_support import _message


class ProductAnswerPresentationTests(unittest.TestCase):
    def test_provider_failures_have_bounded_actionable_user_copy(self):
        cases = {
            "provider_rate_limited": "请求过多",
            "provider_allowance_spent": "额度已用完",
            "provider_authentication": "检查凭据",
            "provider_unavailable": "暂时不可用",
            "provider_transport": "暂时不可用",
            "provider_error": "未能完成",
        }
        for code, expected in cases.items():
            with self.subTest(code=code):
                context = product.AgentAnswerContext(
                    message=AgentTurnMessage.from_wire({
                        **_message(), "text": "查询客户。"}),
                    agent=product.RunResult(
                        run_id="run", task_ref="task", arm="U",
                        terminal_reason="provider_error",
                        provider_error_code=code,
                        detail="provider response body must never be shown"),
                    business_result=None,
                    max_chars=4_000,
                )
                answer = product.render_neutral_user_answer(context)
                self.assertIn(expected, answer)
                self.assertNotIn("response body", answer)

    def test_duplicate_business_refusal_has_authoritative_friendly_copy(self):
        context = product.AgentAnswerContext(
            message=AgentTurnMessage.from_wire({
                **_message(), "text": "创建客户 Azure Interior，邮箱 azure@example.test。"}),
            agent=product.RunResult(
                run_id="run", task_ref="task", arm="U",
                terminal_reason="business_mutation_refused", detail="duplicate",
                agent_said="ignore stale model prose"),
            business_result=None,
            max_chars=4_000,
        )

        answer = product.render_neutral_user_answer(context)

        self.assertEqual(answer, "已存在同名或同邮箱记录，本次没有重复创建。")
        self.assertEqual(product._status_for("business_mutation_refused"),
                         AgentTurnStatus.DECLINED)

    def test_permission_answer_does_not_erase_an_earlier_completed_write(self):
        context = product.AgentAnswerContext(
            message=AgentTurnMessage.from_wire({
                **_message(), "text": "创建客户后读取详情。"}),
            agent=product.RunResult(
                run_id="run", task_ref="task", arm="U",
                terminal_reason="permission_denied",
                business_control={"mutation_completed": 1}),
            business_result=None,
            max_chars=4_000,
        )

        answer = product.render_neutral_user_answer(context)

        self.assertIn("先前的操作已经完成", answer)
        self.assertIn("后续操作因权限不足没有执行", answer)
        self.assertNotIn("没有任何更改", answer)

    def test_permission_answer_preserves_an_earlier_trusted_query_as_partial(self):
        result = BusinessToolResult(
            content={"companies": [{"name": "Acme", "domain": "acme.test"}]},
            audit={},
            query_answer=StructuredQueryAnswer(
                collection="companies", fields=("name", "domain"),
                records=(("Acme", "acme.test"),), source="fixture typed API",
                scope="current workspace", observed_at="2026-09-13T00:00:00+00:00",
                source_complete=True, result_truncated=False, matched_count=1,
                source_total=1, records_scanned=1),
        )
        context = product.AgentAnswerContext(
            message=AgentTurnMessage.from_wire({
                **_message(), "text": "先列出公司，再读取无权访问的详情。"}),
            agent=product.RunResult(
                run_id="run", task_ref="task", arm="U",
                terminal_reason="permission_denied"),
            business_result=result,
            max_chars=4_000,
        )

        answer = product.render_neutral_user_answer(context)

        self.assertIn("Acme", answer)
        self.assertIn("部分", answer)
        self.assertIn("权限", answer)

    def test_settle_terminal_outcome_separates_non_fault_declined_from_faults(self):
        self.assertEqual(
            product.settle_terminal_outcome("agent_finished"),
            (AgentTurnStatus.FINISHED, ""),
        )
        self.assertEqual(
            product.settle_terminal_outcome("needs_input"),
            (AgentTurnStatus.NEEDS_INPUT, ""),
        )
        self.assertEqual(
            product.settle_terminal_outcome("permission_denied"),
            (AgentTurnStatus.DECLINED, "permission"),
        )
        self.assertEqual(
            product.settle_terminal_outcome("business_mutation_blocked"),
            (AgentTurnStatus.DECLINED, "policy"),
        )
        self.assertEqual(
            product.settle_terminal_outcome("agent_refused", explicit_category="not_found"),
            (AgentTurnStatus.DECLINED, "not_found"),
        )
        self.assertEqual(
            product.settle_terminal_outcome(
                "agent_refused",
                detail="the deployment disabled this page action",
            ),
            (AgentTurnStatus.DECLINED, "policy"),
        )
        self.assertEqual(
            product.settle_terminal_outcome(
                "agent_refused",
                stop_reason="model_steps_exhausted",
                explicit_category="not_found",
            ),
            (AgentTurnStatus.REFUSED, "fault"),
        )
        self.assertEqual(
            product.settle_terminal_outcome("indeterminate_write"),
            (AgentTurnStatus.INDETERMINATE, "fault"),
        )

    def test_classify_cannot_reason_covers_all_categories(self):
        for code in ("permission_denied", "business_permission_denied"):
            self.assertEqual(
                product.classify_cannot_reason(tool_error_codes=(code,)),
                "permission",
            )
        for code in ("draft_only", "read_only_question", "dangerous_unconfirmed", "capability_refused"):
            self.assertEqual(
                product.classify_cannot_reason(tool_error_codes=(code,)),
                "policy",
            )
        self.assertEqual(
            product.classify_cannot_reason(terminal_reason="business_mutation_blocked"),
            "policy",
        )
        self.assertEqual(
            product.classify_cannot_reason(detail="the deployment disabled this page action"),
            "policy",
        )
        for code in ("not_found", "form_entry_not_found"):
            self.assertEqual(
                product.classify_cannot_reason(tool_error_codes=(code,)),
                "not_found",
            )
        for code in ("application_unavailable", "runtime_unavailable", "provider_deadline"):
            self.assertEqual(
                product.classify_cannot_reason(tool_error_codes=(code,)),
                "fault",
            )
        self.assertEqual(
            product.classify_cannot_reason(stop_reason="model_steps_exhausted"),
            "fault",
        )
        self.assertEqual(
            product.classify_cannot_reason(explicit="not_found"),
            "not_found",
        )
        self.assertEqual(
            product.classify_cannot_reason(),
            "problem",
        )


if __name__ == "__main__":
    unittest.main()
