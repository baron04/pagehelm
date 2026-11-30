"""Application wording never turns draft work into a Skill write."""
import unittest

from web_operation_agent_yudao.executor.page_prompts import SlimTurnContext
from web_operation_agent_yudao.executor.slim_loop import SlimTurnExecutor
from web_operation_agent_yudao.writes.write_intent import classify_write_intent, preceding_draft_handoff


class WriteIntentTests(unittest.TestCase):
    def test_draft_save_mixed_and_follow_up(self):
        examples = {
            "先填一位联系人，名字为顾溪": "draft",
            "预填资料，无须立即保存": "draft",
            "准备给晨岚机电新增联系人": "draft",
            "先填 A 不提交，再新建 B": "draft",
            "先填好，然后提交": "save",
            "替我提交一份新的 CRM 合同": "save",
            "帮我来提交一份新的 CRM 合同": "save",
            "把这份合同存为草稿，我来提交": "draft",
            "把税率改成9%": "save",
            "在 ERP 客户编辑表单里将恒达印务的邮箱改成 sales@hengda.example.test，手机号照旧。": "draft",
            "在客户编辑表单中把邮箱改成新地址，留给我确认": "draft",
            "打开客户编辑表单改好邮箱后保存": "save",
            "在表单里改成新地址并提交": "save",
            "如何在客户编辑表单里改邮箱？": "neutral",
            "把晶华电子的联系人手机号换成新的": "save",
            "把联系人手机号更换为13800000002": "save",
            "如何更换联系人手机号？": "neutral",
            "联系人手机号已经更换了吗？": "neutral",
            "更换后的手机号是什么？": "neutral",
            "新建供应商": "save",
            "打开新建供应商页面": "neutral",
            "怎么新建供应商": "neutral",
            "不用新建供应商，查一下即可": "neutral",
            "不用创建记录，只查已有的": "neutral",
            "未审核的销售订单有几张？": "neutral",
            "我提交的请假申请一共有几条？": "neutral",
            "还没提交审批（草稿）的合同有几份？": "neutral",
            "把合同按审核状态分组：草稿、审批中各几份？": "neutral",
            "草稿状态、金额超过 6 万的合同有几份？": "neutral",
            "办公耗材里停用的产品有哪些？": "neutral",
            "打开关闭状态的仓库列表": "neutral",
            "分别创建了几张采购入库单？": "neutral",
            "查一下供应商": "neutral",
            "用户按创建时间从晚到早，列出姓名和部门": "neutral",
            "按新增日期排序": "neutral",
            "这些已审核订单里还没入库的多少": "neutral",
            "已经审批的申请有多少": "neutral",
            "帮我查下2026年10月待审核和已审核的记账凭证共有多少张，借方发生额合计多少？": "neutral",
            "查一下未审核和已关闭的采购单数量": "neutral",
            "统计待审批和免审核的报销单金额": "neutral",
            "待提交的费用报销单有几张？": "neutral",
            "查一下2026年10月审核通过的记账凭证有哪些，审核人是谁？": "neutral",
            "查询审批通过、审批拒绝和审批中的报销单各有几条？": "neutral",
            "查一下提交人为张三的已提交和未提交报销单数量": "neutral",
            "查询所有已分配和未分配的线索各有多少条": "neutral",
            "统计已领取的优惠券和未领取的优惠券数量": "neutral",
            "查一下已删除或已关闭的合同有哪些？": "neutral",
            "查一下停用原因和关闭时间是什么": "neutral",
            "列出所有审核不通过或已驳回的入库单": "neutral",
            "查询2026年10月待审批的请假单，审批流节点是什么": "neutral",
            "统计一下CRM合同里，审批状态为审核通过的合同数量。": "neutral",
            "创建一个用户": "save",
            "审核这些订单": "save",
            "把该账号关闭": "save",
            "把订单1001审批通过": "save",
            "能帮我把订单1001审批通过吗？": "save",
            "删除客户星河": "save",
            "分配线索给张三": "save",
            "领取公海客户星河": "save",
            "帮我提交这张报销单": "save",
            "把这份合同存为草稿，我来提交": "draft",
            "把这张草稿维修单的备注改成需加急处理": "save",
            "新增一条办公用品领用申请存为草稿：2026年10月26日领用，明细中性签字笔5件": "save",
            "这几张单平均每张含税多少钱，一共多少件，里面有几张还没审核": "neutral",
            "查一下“配件采购优惠券八月”这张优惠券的领取方式、优惠类型和剩余可领数量": "neutral",
            "查一下本月创建的可以直接领取的优惠券模板有哪些": "neutral",
            "统计近30天内审批通过的“客户合同审核”已办任务一共有多少条": "neutral",
            "查一下今年添加的供应商有哪些": "neutral",
            "这几张单里面有几个还没关闭": "neutral",
            "合同已经提交了吗": "neutral",
            "查一下状态为“草稿”的合同": "neutral",
            "统计“把关”环节审批通过一共多少条": "neutral",
            "帮我查一下哪些订单审批通过了": "neutral",
            "统计将近30天审批通过一共多少条": "neutral",
            "新增一个叫“客户合同审核”的岗位": "save",
            "审核一下「客户合同审核」这条待办": "save",
            "把“审核通过”的记录删除": "save",
            "把『审核通过』的记录分配给张三": "save",
            '把"审核通过"的记录关闭': "save",
            "把备注改成“审核通过”": "save",
            "把 John's 的邮箱改成 a@b.com，还有 Mary's": "save",
            "把状态为“草稿”的记录提交": "save",
            "在客户编辑表单里把备注改成“保存”": "draft",
            "添加人员张三": "save",
            "新增记录": "save",
            "帮我删除记录": "save",
            "分配人员张三": "save",
            "帮我领取这条线索": "save",
            "帮我删除这条记录": "save",
        }
        for request, expected in examples.items():
            with self.subTest(request=request):
                self.assertEqual(expected, classify_write_intent(request).mode)
        self.assertEqual("draft", classify_write_intent("把邮箱也清空", prior_draft=True).mode)
        self.assertEqual("save", classify_write_intent("现在保存", prior_draft=True).mode)

    def test_draft_tool_list_hides_skill_and_loaded_operations(self):
        class Writes:
            def definitions(self):
                return [type("Definition", (), {"name": "crm_contact_create"})()]
        executor = SlimTurnExecutor.__new__(SlimTurnExecutor)
        executor.turn_context = SlimTurnContext(write_intent=classify_write_intent("先填联系人，不提交"))
        offered = [{"function": {"name": name}} for name in (
            "find_record", "fill_fields", "load_skill", "read_skill_resource",
            "crm_contact_create", "finish")]
        parent = SlimTurnExecutor.__mro__[1]
        old = parent._tools
        parent._tools = lambda self, turn: offered
        try:
            self.assertEqual([tool["function"]["name"] for tool in executor._tools({"writes": Writes()})],
                             ["find_record", "fill_fields", "finish"])
        finally:
            parent._tools = old

    def test_read_queries_do_not_select_business_review_but_mixed_obligations_do(self):
        from unittest.mock import patch
        parent = SlimTurnExecutor.__mro__[1]
        executor = SlimTurnExecutor.__new__(SlimTurnExecutor)
        cases = {
            "用户按创建时间列出姓名和部门": False,
            "这些已审核订单里还没入库的多少": False,
            "创建一个用户": True,
            "审核这些订单": True,
            "名称甲备注乙先填不保存": True,
            "打开用户页面，并列出姓名和部门": True,
            "列出供应商名称，并查看供应商页面": True,
            "列出供应商名称，并查看供应商详情": True,
            "查看供应商金额": False,
            "查看供应商名单": False,
            "查看供应商名称字段": False,
            "在用户列表筛选财务部门，再统计人数": True,
        }
        for request, expected in cases.items():
            with self.subTest(request=request, verify=False), patch.object(parent, "_tools", return_value=[]):
                executor.verify = False
                executor.turn_context = SlimTurnContext(
                    current_request=request,
                    write_intent=classify_write_intent(request),
                )
                turn = {"writes": None, "query_answers": {"read_1": object()}}
                executor._tools(turn)
                self.assertFalse(bool(turn.get("review_completion")))
            with self.subTest(request=request, verify=True), patch.object(parent, "_tools", return_value=[]):
                executor.verify = True
                executor.turn_context = SlimTurnContext(
                    current_request=request,
                    write_intent=classify_write_intent(request),
                )
                turn = {"writes": None, "query_answers": {"read_1": object()}}
                executor._tools(turn)
                self.assertEqual(expected, bool(turn.get("review_completion")))

    def test_a_read_only_deployment_selects_no_review_for_any_request(self):
        from unittest.mock import patch
        parent = SlimTurnExecutor.__mro__[1]
        executor = SlimTurnExecutor.__new__(SlimTurnExecutor)
        # Recorded turns Q039 and Q109: a count of approved contracts, and an edit the
        # deployment does not offer. Neither may be reviewed by another model.
        for request in ("统计一下CRM合同里，审批状态为审核通过的合同数量。",
                        "帮我把ERP供应商里“甲”这个供应商的联系人改成“乙”。", "审核这些订单"):
            with self.subTest(request=request), patch.object(parent, "_tools", return_value=[]):
                executor.turn_context = SlimTurnContext(
                    current_request=request,
                    write_intent=classify_write_intent(request),
                )
                turn = {"writes": None, "read_only": True}
                executor._tools(turn)
                self.assertNotIn("review_completion", turn)

    def test_without_business_writes_a_save_intent_is_not_read(self):
        import contextlib
        from types import SimpleNamespace as NS
        from unittest.mock import patch
        seen = []
        executor = SlimTurnExecutor.__new__(SlimTurnExecutor)
        executor.knowledge = NS(client=None)
        executor.conversation_state = NS(model_context=lambda: {})
        parent = SlimTurnExecutor.__mro__[1]
        for enabled, expected in ((False, "neutral"), (True, "save")):
            with self.subTest(enabled=enabled), \
                    patch("web_operation_agent_yudao.executor.slim_loop.turn_actor_reads",
                          lambda client, **_kw: contextlib.nullcontext()), \
                    patch.object(parent, "_run", lambda self, state: seen.append(self.turn_context.write_intent.mode)):
                executor._run(NS(message=NS(text="审核这些订单"), approvals=NS(mutations_enabled=enabled)))
                self.assertEqual(seen[-1], expected)

    def test_prepare_does_not_inject_save_skill_instructions(self):
        import contextlib
        from types import SimpleNamespace as NS
        from unittest.mock import patch
        from web_operation_agent_yudao.executor.slim_loop import YudaoLoopProcedures
        knowledge = NS(client=NS(read_window=lambda check: contextlib.nullcontext()),
                       _load=lambda: None, suggest=lambda prompt: "已发布的查询入口")
        owner = YudaoLoopProcedures(
            knowledge, NS(data=object()), "https://synthetic.test",
            turn_context=SlimTurnContext(write_intent=classify_write_intent("创建一个用户")),
        )
        context = NS(operation=object(), page=NS(checkpoint=lambda: None))
        with patch("web_operation_agent_yudao.reads.bound_data_reads.BoundDataReads",
                   return_value=NS(_check=lambda: None)):
            self.assertEqual(owner.prepare("创建一个用户", context), "已发布的查询入口")

    def test_a_plain_navigation_does_not_add_a_data_completion_review(self):
        from unittest.mock import patch
        executor = SlimTurnExecutor.__new__(SlimTurnExecutor)
        executor.turn_context = SlimTurnContext(
            current_request="打开用户页面",
            write_intent=classify_write_intent("打开用户页面"),
        )
        with patch.object(SlimTurnExecutor.__mro__[1], "_tools", return_value=[]):
            turn = {"writes": None}
            executor._tools(turn)
            self.assertFalse(turn.get("review_completion"))

    def test_only_completed_draft_handoff_carries_to_follow_up(self):
        draft = {"user": "先填客户资料，不保存", "assistant": "请检查表单后手动提交。",
                 "status": "finished"}
        self.assertTrue(preceding_draft_handoff([draft]))
        self.assertTrue(preceding_draft_handoff([draft,
            {"user": "把邮箱也清空", "assistant": "请检查表单后手动提交。", "status": "finished"}]))
        self.assertFalse(preceding_draft_handoff([draft,
            {"user": "把邮箱也清空", "assistant": "未能填写", "status": "refused"}]))
        self.assertFalse(preceding_draft_handoff([{"user": draft["user"],
            "assistant": "未能填写", "status": "finished"}]))


if __name__ == "__main__":
    unittest.main()
