"""Finish verification, untraced-number guard, companion disclosure, and verified-write fallback."""
from __future__ import annotations

from . import answer_check
from .answer_check import UNTRACED_NUMBERS_SPEC
from .checks import ProgramCheckSpec, record_check_fired
from .model_loop_contracts import normalize_input_options
from .model_loop_dispatch import answer_targets_for
from .product import NON_FAULT_REASON_CATEGORIES, classify_cannot_reason

COMPLETION_REVIEW_SPEC = ProgramCheckSpec(
    name="completion_review",
    checks_what="independent completion verification confirms the final answer satisfies the full request when required",
    retry_guidance="return disputed verification problems with current observation once for target or answer correction",
    terminal_delivery="block completion as agent_refused when verification is unavailable or remains disputed on the second attempt",
)

SLIM_VERIFY_SPEC = ProgramCheckSpec(
    name="slim_verify",
    checks_what="independent review confirms unsaid page-entered values match the user's request",
    retry_guidance="return disputed review points as non-binding second-reading guidance with current observation",
    terminal_delivery="block completion as agent_refused when independent verification is unavailable",
)


class ModelLoopDeliveryMixin:
    """Mixin supplying finish verification, numeric tracing, and terminal delivery projection."""

    @staticmethod
    def _verified_mutation_completion_summary(s, turn) -> str | None:
        """Synthesize a deterministic summary only when all mutations are verified via readback."""
        outcomes = getattr(s, "mutation_outcomes", None) or ()
        if not outcomes:
            return None
        if any(not isinstance(m, dict) or m.get("verified") is not True for m in outcomes):
            return None
        approvals = getattr(s, "approvals", None)
        if getattr(approvals, "business_counts", {}).get("mutation_indeterminate", 0) > 0:
            return None
        if getattr(s, "terminal_reason", "") not in {"", "agent_finished"}:
            return None
        if turn.get("submit_handoff_blocked"):
            return None
        if (turn.get("corrections", 0) > 0
                or bool(turn.get("failed_reads"))
                or turn.get("page_failures", 0) > 0
                or turn.get("completion_reviews", 0) > 0
                or bool(turn.get("numbers_sent_back"))
                or turn.get("tool_calls", 0) > (turn.get("last_verified_mutation_call") or 0)):
            return None
        written = [str(line).strip() for line in (turn.get("written") or ()) if str(line).strip()]
        if not written:
            for item in outcomes:
                effect = str(item.get("effect") or "").strip()
                targets = "、".join(str(t) for t in (item.get("targets") or ()) if str(t).strip())
                details = "；".join(str(d) for d in (item.get("details") or ()) if str(d).strip())
                receipt = item.get("receipt")
                ref = str(receipt.get("reference") or "").strip() if isinstance(receipt, dict) else ""
                line = f"{effect} — {targets}" if effect and targets else (effect or targets)
                if details:
                    line += f"（{details}）"
                if ref:
                    line += f"；记录：{ref}"
                if line:
                    written.append(line)
        if not written:
            return None
        chinese = getattr(s, "chinese", True)
        header = "以下修改已获批准执行，并经同账号应用回读确认：" if chinese else "The approved changes completed and were verified via same-actor readback:"
        summary = header + "\n" + "\n".join(f"- {line}" for line in written)
        unverified_targets: list[str] = []
        for item in outcomes:
            for comp in item.get("unverified_companions") or ():
                if isinstance(comp, dict) and str(comp.get("target") or "").strip():
                    tgt = str(comp["target"]).strip()
                    if tgt not in unverified_targets:
                        unverified_targets.append(tgt)
        if unverified_targets:
            t_str = "、".join(unverified_targets)
            summary += (
                f"\n\n注意：以下关联伴生写入写后未核验（无同账号回读接口或未能确认）：{t_str}。"
                if chinese
                else f"\n\nNote: companion writes could not be verified via same-actor readback: {t_str}."
            )
        return summary

    def _delivery_correction(self, s, turn, args, feedback, *, terminal=False):
        """One correction per check/item position; then close with an honest result."""
        return answer_check.delivery_correction(self, s, turn, args, feedback, terminal=terminal)

    def _finalize_untraced(self, s, turn, finish, untraced):
        return answer_check.finalize_untraced(self, s, turn, finish, untraced)

    def _finalize_finish(
        self, s, prompt: str, turn: dict, finish: dict, *, verified: bool, harness, trace
    ) -> str:
        status, answer = str(finish.get("status") or "done"), str(finish.get("answer") or "").strip()
        if status == "done" and (answer or finish.get("items")) and not finish.get("read_answer"):
            number_text = "\n".join([answer, *(str(item.get("item") or "")
                for item in finish.get("items", ()) if isinstance(item, dict))])
            untraced = self._untraced_numbers(prompt, number_text, turn)
            if untraced:
                if (not turn.get("numbers_sent_back") and turn.get("model_calls", 0) < self.model_steps
                        and s.budget.remaining() > 1):
                    turn["numbers_sent_back"] = True
                    turn["pending_numeric_finish"] = (dict(finish), tuple(untraced))
                    s.ledger.append("untraced_numbers", numbers=list(untraced), sent_back=True)
                    record_check_fired(
                        s.ledger,
                        s=s,
                        trace=trace,
                        check=UNTRACED_NUMBERS_SPEC.name,
                        outcome="returned",
                        attempt=1,
                        answer_preserved=False,
                    )
                    turn["_st_step_failed"] = True
                    turn["_last_step_kind"] = "check"
                    reset_draft = getattr(self, "_reset_answer_draft", None)
                    if callable(reset_draft):
                        reset_draft(s, turn, reason="untraced_numbers")
                    self._messages.append({"role": "user", "content":
                        "以下值在本轮读取中找不到：" + "、".join(untraced)
                        + "；请改用读到的值。编号必须逐字保留；若需多行合计、差额或比例，请先调用 sql（如 SELECT SUM(...)）在内存行表上算出结果后再交付；其它数值可说明计算依据或无法核实，然后重新调用 finish。"})
                    return self._loop(s, prompt, turn, verified=verified)
                finish = self._finalize_untraced(s, turn, finish, untraced)
                status, answer = finish["status"], finish["answer"]
        turn.pop("pending_numeric_finish", None)
        if status == "done" and turn.get("review_completion") and not turn.get("read_only"):
            self._note(s, stage="check")
            review = self._verify(s, prompt, answer, turn)
            count = turn["completion_reviews"] = turn.get("completion_reviews", 0) + 1
            s.ledger.append("completion_review", state=review.state, attempt=count)
            if review.state == "unavailable" or review.state == "disputed" and count >= 2:
                record_check_fired(
                    s.ledger,
                    s=s,
                    trace=trace,
                    check=COMPLETION_REVIEW_SPEC.name,
                    outcome="blocked",
                    attempt=count,
                    answer_preserved=False,
                )
                s.terminal_reason, s.detail = "agent_refused", "completion verification unresolved"
                harness.set_stop_reason(s, "completion_review_unresolved", trace=trace)
                return ("尚未核对到用户要求的完整结果，请核对当前记录后重新发起。"
                        if getattr(s, "chinese", True) else
                        "The complete requested result could not be verified. Check the current record and try again.")
            if review.state == "disputed":
                reset_draft = getattr(self, "_reset_answer_draft", None)
                if callable(reset_draft):
                    reset_draft(s, turn, reason="completion_review")
                record_check_fired(
                    s.ledger,
                    s=s,
                    trace=trace,
                    check=COMPLETION_REVIEW_SPEC.name,
                    outcome="returned",
                    attempt=count,
                    answer_preserved=False,
                )
                self._messages.append({"role": "user", "_observation": True, "content":
                    "尚未完成原请求：" + "；".join(review.problems)
                    + "。请核对完整原话和当前真实页面，修正目标后再结束；已执行的写入不能重发。\n"
                    + self._page(s, turn)})
                return self._loop(s, prompt, turn, verified=True)
            turn.pop("review_completion", None)
        if status == "done" and not verified and not turn.get("read_only") and self._unsaid(prompt, turn):
            self._note(s, stage="check")
            verification = self._verify(s, prompt, answer, turn)
            if verification.state == "unavailable":
                s.terminal_reason, s.detail = "agent_refused", "completion verification unavailable"
                harness.set_stop_reason(s, "completion_verification_unavailable", trace=trace)
                s.ledger.append("model_loop_verification_unavailable")
                record_check_fired(
                    s.ledger,
                    s=s,
                    trace=trace,
                    check=SLIM_VERIFY_SPEC.name,
                    outcome="blocked",
                    attempt=1,
                    answer_preserved=False,
                )
                return "结果复核未能完成，请核对当前页面；已执行的操作不会重发。"
            problems = verification.problems
            if verification.state == "disputed":
                reset_draft = getattr(self, "_reset_answer_draft", None)
                if callable(reset_draft):
                    reset_draft(s, turn, reason="slim_verify")
                s.ledger.append("slim_verify_sent_back", problems=len(problems))
                record_check_fired(
                    s.ledger,
                    s=s,
                    trace=trace,
                    check=SLIM_VERIFY_SPEC.name,
                    outcome="returned",
                    attempt=1,
                    answer_preserved=False,
                )
                self._messages.append({"role": "user", "_observation": True, "content":
                                       "验收提出了疑点（只是复核意见，可能有错）：" + "；".join(problems)
                                       + "。逐条对照你手里的证据：意见对，就修正；意见不对，就保持原来的结果，"
                                       "不要为了迁就它去改答案、改页面或改表单。然后重新 finish；"
                                       "确实做不到的，用 cannot 或 need_input 如实说明。\n"
                                       + self._page(s, turn)})
                return self._loop(s, prompt, turn, verified=True)
        finish = self._after_verified_finish(s, turn, finish)
        status, answer = str(finish.get("status") or "done"), str(finish.get("answer") or "").strip()
        handoff = turn.get("handoff")
        form_handed_over = bool(handoff and handoff[0] == self._page_fingerprint(s.obs))
        handed_off_cleanly = (
            form_handed_over
            and not turn.get("submit_handoff_blocked")
            and not turn.get("handoff_incomplete")
            and not turn.get("not_executed")
            and not turn.get("delivery_terminal_refused")
            and not s.mutation_outcomes
            and not any(
                isinstance(item, dict)
                and item.get("status") == "undelivered"
                and item.get("kind") == "data"
                for item in (finish.get("items") or ())
            )
        )
        effective_status = "done" if status == "cannot" and handed_off_cleanly else status
        if effective_status == "need_input":
            s.terminal_reason = "needs_clarification"
            harness.set_stop_reason(s, "needs_clarification", trace=trace)
            cleaned_question = self._clean_answer(answer or "请补充信息。")
            s.clarification = {"schema_version": 1, "clarification_id": f"{s.run_id}-ask"[:100],
                               "task_id": s.run_id[:100], "question": (cleaned_question or "请补充信息。")[:500],
                               "response_kind": "free_text", "choices": []}
            raw_opts = finish.get("options") or turn.get("pending_tool_input_options")
            if raw_opts and hasattr(s, "input_options"):
                try:
                    s.input_options = [dict(opt) for opt in normalize_input_options(raw_opts)]
                except ValueError:
                    pass
        elif effective_status == "cannot":
            s.terminal_reason = "agent_refused"
            harness.set_stop_reason(s, "agent_refused", trace=trace)
            if hasattr(s, "reason_category"):
                s.reason_category = (
                    "fault"
                    if turn.get("delivery_terminal_refused")
                    else classify_cannot_reason(
                        explicit=str(finish.get("reason_category") or ""),
                        tool_error_codes=tuple(turn.get("tool_error_codes") or ()),
                        terminal_reason=s.terminal_reason,
                        stop_reason=getattr(s, "stop_reason", ""),
                        detail=getattr(s, "detail", ""),
                        has_restricted_handoff=bool(
                            (getattr(s, "handoff_payload", None) or {}).get("restricted_controls")
                        ),
                    )
                )
        elif s.mutation_outcomes:
            s.terminal_reason = "agent_finished"
            harness.set_stop_reason(s, "agent_finished", trace=trace)
        else:
            harness.set_stop_reason(s, "agent_finished", trace=trace)
        answer = answer or "已完成。"
        reason_cat = getattr(s, "reason_category", "")
        allow_targets = (
            (effective_status == "done" and not s.terminal_reason)
            or (effective_status == "cannot" and reason_cat in NON_FAULT_REASON_CATEGORIES)
        )
        s.answer_targets = answer_targets_for(tuple(turn.get("issued_targets", ())),
            answer[:getattr(getattr(self, "config", None), "max_user_answer_chars", 4000)],
            finished=allow_targets and not form_handed_over and not s.mutation_outcomes)
        if (
            effective_status == "done"
            and form_handed_over
            and turn.get("handoff_wait_outcome") not in ("verified", "rejected")
        ):
            answer += f"\n\n**请核对后，手动点击「{handoff[1]}」提交。**"
        if effective_status == "done":
            answer = self._ensure_unverified_companion_disclosure(s, answer)
            answer = self._ensure_unverified_handoff_disclosure(turn, form_handed_over, answer)
        delivered = self._with_not_executed(s, turn, answer)
        published_draft = str(turn.pop("_draft_published", "") or "")
        if published_draft:
            mode = "prefix" if delivered.startswith(published_draft) else "replaced"
            s.ledger.append(
                "answer_draft_settled",
                revision=int(turn.get("_draft_revision", 1)),
                mode=mode,
                published_chars=len(published_draft),
                final_chars=len(delivered),
            )
        return delivered

    @staticmethod
    def _ensure_unverified_handoff_disclosure(turn: dict, form_handed_over: bool, answer: str) -> str:
        if form_handed_over or not turn.get("handoff_unverified_feedback"):
            return answer
        has_phrase = any(tok in answer for tok in ("未通过最终回读", "尚未交接", "未核验", "未能核验", "未标出提交", "unverified"))
        if has_phrase:
            return answer
        return (
            answer
            + "\n\n> 核验说明：本次表单交接未通过最终回读核验，提交按钮尚未标出交接，请人工核对表单字段后自行提交。"
        )

    @staticmethod
    def _ensure_unverified_companion_disclosure(s, answer: str) -> str:
        outcomes = getattr(s, "mutation_outcomes", None) or ()
        missing_targets: list[str] = []
        for item in outcomes:
            if not isinstance(item, dict):
                continue
            for comp in item.get("unverified_companions") or ():
                if isinstance(comp, dict):
                    tgt = str(comp.get("target") or "").strip()
                    if tgt and tgt not in missing_targets:
                        missing_targets.append(tgt)
        if not missing_targets:
            return answer
        has_phrase = any(tok in answer for tok in ("未核验", "未能核验", "未回读", "无法确认伴生", "unverified"))
        uncovered = [t for t in missing_targets if not has_phrase or t not in answer]
        if not uncovered:
            return answer
        t_str = "、".join(uncovered if uncovered else missing_targets)
        chinese = getattr(s, "chinese", True)
        note = (
            f"\n\n注：本次变更触发的伴生写入（{t_str}）写后未核验（无同账号回读接口或未能确认），无法确认该关联子表是否同步生效。"
            if chinese
            else f"\n\nNote: companion writes triggered by this mutation ({t_str}) could not be verified via same-actor readback."
        )
        return (answer or "").rstrip() + note

    def _unsaid(self, prompt: str, turn: dict) -> list[str]:
        return answer_check.unsaid_entries(self, prompt, turn)

    def _untraced_numbers(self, prompt: str, answer: str, turn: dict) -> tuple[str, ...]:
        return answer_check.untraced_numbers(self, prompt, answer, turn)

    @staticmethod
    def _clean_answer(answer: str) -> str:
        return answer

    def _with_not_executed(self, s, turn, answer):
        return answer_check.with_not_executed(s, turn, answer)

    def _repeat_fallback(self, s, prompt, turn, name, code):
        return answer_check.repeat_fallback(self, s, prompt, turn, name, code)
