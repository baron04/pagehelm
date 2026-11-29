"""Offline roundtrip, unmodified-field preservation, and refusal tests for Stage 3B domain write operations."""
from __future__ import annotations

import copy
import time
import unittest

from web_operation_agent.business.errors import (
    BusinessMutationIndeterminate,
    BusinessToolReferenceError,
    BusinessToolRequestError,
)
from web_operation_agent.state.identity import OperationContext, PrincipalContext
from web_operation_agent_yudao.writes.writes import native_tools


def _ctx() -> OperationContext:
    now_ms = int(time.time() * 1000)
    principal = PrincipalContext(
        schema_version=1,
        application_id="yudao",
        tenant_id="1",
        workspace_id="100",
        actor_id="1",
        delegation_id="d1",
        issued_at=now_ms - 5000,
        expires_at=now_ms + 300_000,
        scopes=("yudao.write", "yudao.read"),
    )
    return OperationContext(principal, "s-dom", "t-dom", "op-dom", principal.issued_at, principal.expires_at)


class _DomainFakeClient:
    tenant = "1"

    def __init__(self):
        self.next_id = 900
        self.puts: list[tuple[str, dict]] = []
        self.posts: list[tuple[str, dict]] = []
        self.members: dict[int, dict] = {
            101: {
                "id": 101,
                "nickname": "星辰会员",
                "mobile": "13800138000",
                "status": 0,
                "email": "star@example.com",
                "avatar": "https://cdn.example.com/a.png",
                "name": "张三",
                "sex": 1,
                "areaId": 110101,
                "birthday": "1995-05-01 00:00:00",
                "mark": "老客户",
                "tagIds": [11, 12],
                "levelId": 3,
                "groupId": 2,
            }
        }
        self.comments: dict[int, dict] = {
            201: {"id": 201, "spuName": "降噪耳机", "content": "音质很好", "replyStatus": False, "replyContent": ""}
        }
        self.schedules: dict[int, dict] = {
            301: {
                "id": 301,
                "type": 1,
                "priority": 2,
                "title": "项目周会",
                "description": "对齐迭代目标",
                "startTime": 1793412000000,
                "endTime": 1793415600000,
                "remind": True,
                "participantUserIds": [1, 2],
            }
        }
        self.digests: dict[int, dict] = {
            401: {"id": 401, "accountSetId": 10, "content": "日常差旅报销"},
        }
        self.subjects: dict[int, dict] = {
            501: {
                "id": 501,
                "accountSetId": 10,
                "code": "1405",
                "name": "库存商品",
                "parentId": 0,
                "type": 1,
                "category": 1,
                "balanceDirection": 1,
                "auxiliaryTypeIds": [7],
                "currencyIds": [1],
                "quantityAccounting": True,
                "quantityUnit": "台",
                "cash": False,
            },
            502: {
                "id": 502,
                "accountSetId": 10,
                "code": "1002",
                "name": "银行存款",
                "parentId": 0,
                "type": 1,
                "category": 1,
                "balanceDirection": 1,
                "auxiliaryTypeIds": [],
                "currencyIds": [],
                "quantityAccounting": False,
                "quantityUnit": "",
                "cash": True,
            },
        }
        self.vouchers: dict[int, dict] = {}
        self.supply_applies: dict[int, dict] = {}
        self.purchase_orders: dict[int, dict] = {
            601: {
                "id": 601,
                "no": "CGDD-2026-001",
                "supplierId": 701,
                "orderTime": 1793412000000,
                "items": [
                    {"id": 6001, "productId": 801, "productUnitId": 901, "productName": "工业传感器", "count": 5},
                ],
            }
        }
        self.sale_orders: dict[int, dict] = {}
        self.purchase_ins: dict[int, dict] = {}
        self.accounts: list[dict] = [{"id": 704, "name": "工商银行主户", "defaultStatus": True}]

    def get(self, path: str, **params):
        if path == "system/auth/get-permission-info":
            return {"user": {"id": 1, "nickname": "管理员", "deptId": 100}, "roles": ["admin"], "menus": []}
        if path == "member/user/page":
            return {"total": len(self.members), "list": [copy.deepcopy(v) for v in self.members.values()]}
        if path == "member/user/get":
            return copy.deepcopy(self.members.get(int(params["id"])))
        if path == "member/tag/list-all-simple":
            return [{"id": 11, "name": "VIP"}, {"id": 12, "name": "高潜"}]
        if path == "product/comment/page":
            return {"total": len(self.comments), "list": [copy.deepcopy(v) for v in self.comments.values()]}
        if path == "product/comment/get":
            return copy.deepcopy(self.comments.get(int(params["id"])))
        if path == "oa/supply-item/select-page":
            return {"total": 1, "list": [{"id": 11, "name": "A4打印纸"}]}
        if path == "oa/supply-apply/get":
            return copy.deepcopy(self.supply_applies.get(int(params["id"])))
        if path == "oa/schedule/my-page":
            return {"total": len(self.schedules), "list": [copy.deepcopy(v) for v in self.schedules.values()]}
        if path == "oa/schedule/get":
            return copy.deepcopy(self.schedules.get(int(params["id"])))
        if path == "system/user/simple-list":
            return [{"id": 1, "nickname": "管理员"}, {"id": 2, "nickname": "李四"}]
        if path == "fms/config/account-set/list":
            return [{"id": 10, "name": "总部主账套"}]
        if path == "fms/config/digest/list":
            return [copy.deepcopy(v) for v in self.digests.values() if v["accountSetId"] == int(params["accountSetId"])]
        if path == "fms/config/subject/list":
            return [copy.deepcopy(v) for v in self.subjects.values() if v["accountSetId"] == int(params["accountSetId"])]
        if path == "fms/config/subject/get":
            assert "accountSetId" in params, "accountSetId is required for fms/config/subject/get"
            rec = self.subjects.get(int(params["id"]))
            if rec is not None and rec["accountSetId"] != int(params["accountSetId"]):
                return None
            return copy.deepcopy(rec)
        if path == "fms/config/voucher-word/list":
            return [{"id": 15, "word": "记", "name": "记"}]
        if path == "fms/voucher/get":
            assert "accountSetId" in params, "accountSetId is required for fms/voucher/get"
            rec = self.vouchers.get(int(params["id"]))
            if rec is not None and rec["accountSetId"] != int(params["accountSetId"]):
                return None
            return copy.deepcopy(rec)
        if path == "erp/supplier/simple-list":
            return [{"id": 701, "name": "华东精工"}]
        if path == "erp/customer/simple-list":
            return [{"id": 702, "name": "瑞宁电力"}]
        if path == "erp/warehouse/simple-list":
            return [{"id": 703, "name": "一号主仓"}]
        if path == "erp/account/simple-list":
            return copy.deepcopy(self.accounts)
        if path == "erp/product/page":
            return {"total": 1, "list": [{"id": 801, "name": "工业传感器", "barCode": "SN-801", "unitId": 901}]}
        if path == "erp/purchase-order/page":
            return {"total": len(self.purchase_orders), "list": [copy.deepcopy(v) for v in self.purchase_orders.values()]}
        if path == "erp/purchase-order/get":
            return copy.deepcopy(self.purchase_orders.get(int(params["id"])))
        if path == "erp/sale-order/get":
            return copy.deepcopy(self.sale_orders.get(int(params["id"])))
        if path == "erp/purchase-in/get":
            return copy.deepcopy(self.purchase_ins.get(int(params["id"])))
        return []

    def write_once(self, method: str, path: str, *, body: dict, params=None, operation: str = "", expect_result: str = ""):
        _ = (params, operation, expect_result)
        if method == "PUT":
            self.puts.append((path, copy.deepcopy(body)))
            if path == "member/user/update":
                self.members[body["id"]].update(copy.deepcopy(body))
                return True
            if path == "product/comment/reply":
                self.comments[body["id"]].update({"replyStatus": True, "replyContent": body["replyContent"]})
                return True
            if path == "oa/schedule/update":
                self.schedules[body["id"]].update(copy.deepcopy(body))
                return True
            if path == "fms/config/digest/update":
                self.digests[body["id"]].update(copy.deepcopy(body))
                return True
            if path == "fms/config/subject/update":
                self.subjects[body["id"]].update(copy.deepcopy(body))
                return True
        if method == "POST":
            self.posts.append((path, copy.deepcopy(body)))
            self.next_id += 1
            nid = self.next_id
            rec = {"id": nid, **copy.deepcopy(body)}
            if path == "oa/supply-apply/create":
                self.supply_applies[nid] = rec
            elif path == "oa/schedule/create":
                self.schedules[nid] = rec
            elif path == "fms/config/digest/create":
                self.digests[nid] = rec
            elif path == "fms/config/subject/create":
                self.subjects[nid] = rec
            elif path == "fms/voucher/create":
                tot = sum(e.get("debitAmount", 0) for e in body["entries"])
                rec["total"] = tot
                rec["debitAmount"] = tot
                self.vouchers[nid] = rec
            elif path == "erp/purchase-order/create":
                self.purchase_orders[nid] = rec
            elif path == "erp/sale-order/create":
                self.sale_orders[nid] = rec
            elif path == "erp/purchase-in/create":
                self.purchase_ins[nid] = rec
            return nid
        return False


class _GoalData:
    def invalidate_reads(self, _entities):
        return None


class DomainWriteOpsTests(unittest.TestCase):
    def setUp(self):
        self.client = _DomainFakeClient()
        self.tools = native_tools(self.client, _GoalData())

    def _run(self, op: str, inputs: dict):
        ctx = _ctx()
        spec = self.tools.prepare_mutation(op, inputs, context=ctx)
        res = self.tools.execute_mutation(op, spec.args, context=ctx)
        return spec, res

    def test_member_user_update_full_merge_preserves_unmodified_tags_level_group(self):
        spec, res = self._run("member_user_update", {"target": "星辰会员", "changes": {"mark": "重点VIP客户"}})
        self.assertTrue(res.content["verified"])
        self.assertTrue(spec.effect_projection.preserves_unmentioned)
        self.assertTrue(spec.effect_projection.before_json)
        self.assertIn("老客户", spec.effect_projection.before_json)
        put_path, put_body = self.client.puts[-1]
        self.assertEqual(put_path, "member/user/update")
        self.assertEqual(put_body["tagIds"], [11, 12])
        self.assertEqual(put_body["levelId"], 3)
        self.assertEqual(put_body["groupId"], 2)
        self.assertEqual(put_body["mobile"], "13800138000")
        self.assertIsInstance(put_body["birthday"], int)
        for field in ("levelId", "groupId", "birthday"):
            with self.assertRaises(BusinessToolRequestError):
                self.tools.prepare_mutation("member_user_update", {"target": "星辰会员", "changes": {field: None}}, context=_ctx())
        # If backend drops preserved tagIds, readback fails closed as Indeterminate
        orig_update = self.client.write_once

        def _wipes_tags(method, path, *, body, params=None, operation="", expect_result=""):
            res_w = orig_update(method, path, body=body, params=params, operation=operation)
            if path == "member/user/update":
                self.client.members[body["id"]]["tagIds"] = []
            return res_w

        self.client.write_once = _wipes_tags
        with self.assertRaises(BusinessMutationIndeterminate):
            self._run("member_user_update", {"target": "星辰会员", "changes": {"mark": "再改一次"}})

    def test_oa_schedule_and_fms_subject_and_digest_updates_preserve_unmodified_fields(self):
        self._run("oa_schedule_update", {"target": "项目周会", "changes": {"title": "周会（改期）"}})
        self.assertEqual(self.client.puts[-1][1]["participantUserIds"], [1, 2])
        self.assertTrue(self.client.puts[-1][1]["remind"])

        spec_sub, res_sub = self._run("fms_subject_update", {"target": "库存商品", "changes": {"name": "库存成品"}})
        self.assertTrue(res_sub.content["verified"])
        self.assertTrue(spec_sub.effect_projection.before_json)
        sub_body = self.client.puts[-1][1]
        self.assertEqual(sub_body["auxiliaryTypeIds"], [7])
        self.assertEqual(sub_body["currencyIds"], [1])
        self.assertTrue(sub_body["quantityAccounting"])
        self.assertEqual(sub_body["quantityUnit"], "台")

        _, res_sub_off = self._run("fms_subject_update", {"target": "库存成品", "changes": {"quantityAccounting": False}})
        self.assertTrue(res_sub_off.content["verified"])
        self.assertEqual(self.client.puts[-1][1]["quantityUnit"], "")

        _, res_dig = self._run("fms_digest_update", {"target": "日常差旅报销", "changes": {"content": "国内差旅报销"}})
        self.assertTrue(res_dig.content["verified"])
        self.assertEqual(self.client.puts[-1][1]["accountSetId"], 10)

    def test_all_domain_creates_and_comment_reply_roundtrip(self):
        _, r1 = self._run("product_comment_reply", {"target": "#201", "replyContent": "感谢支持！"})
        self.assertTrue(r1.content["verified"])

        _, r2 = self._run("oa_supply_apply_create", {
            "applyTime": "2026-10-30 09:00:00",
            "useType": "领用",
            "pickupMethod": "自取",
            "reason": "部门日常办公",
            "items": [{"item": "A4打印纸", "applyQuantity": 3}],
        })
        self.assertTrue(r2.content["verified"])
        self.assertEqual(self.client.posts[-1][1]["useType"], 1)
        self.assertEqual(self.client.posts[-1][1]["pickupMethod"], 1)

        _, r3 = self._run("oa_schedule_create", {
            "title": "季度复盘",
            "type": "日程提醒",
            "priority": "重要",
            "startTime": "2026-10-30 14:00:00",
            "endTime": "2026-10-30 15:00:00",
            "remind": True,
            "participantUserIds": ["李四"],
        })
        self.assertTrue(r3.content["verified"])

        _, r4 = self._run("fms_digest_create", {"content": "支付物业费"})
        self.assertTrue(r4.content["verified"])

        _, r5 = self._run("fms_subject_create", {
            "code": "1001", "name": "库存现金", "type": "资产", "category": "流动资产", "balanceDirection": "借", "cash": True,
        })
        self.assertTrue(r5.content["verified"])

        _, r6 = self._run("fms_voucher_create", {
            "voucherWord": "记",
            "voucherNumber": 1,
            "voucherTime": "2026-10-30 10:00:00",
            "entries": [
                {"digest": "提现", "subject": "库存现金", "debitAmount": 500},
                {"digest": "银行取出", "subject": "银行存款", "creditAmount": 500},
            ],
        })
        self.assertTrue(r6.content["verified"])

        _, r7 = self._run("erp_purchase_order_create", {
            "supplier": "华东精工",
            "orderTime": "2026-10-30 10:00:00",
            "items": [{"product": "工业传感器", "count": 4, "productPrice": 120}],
        })
        self.assertTrue(r7.content["verified"])

        _, r8 = self._run("erp_sale_order_create", {
            "customer": "瑞宁电力",
            "orderTime": "2026-10-30 11:00:00",
            "saleUser": "李四",
            "items": [{"product": "工业传感器", "count": 2, "productPrice": 180}],
        })
        self.assertTrue(r8.content["verified"])

        _, r9 = self._run("erp_purchase_in_create", {
            "order": "CGDD-2026-001",
            "inTime": "2026-10-30 16:00:00",
            "warehouse": "一号主仓",
            "items": [{"product": "工业传感器", "count": 5}],
        })
        self.assertTrue(r9.content["verified"])
        in_body = self.client.posts[-1][1]
        self.assertEqual(in_body["accountId"], 704)
        self.assertEqual(in_body["otherPrice"], 0)
        self.assertEqual(in_body["discountPercent"], 0)
        self.assertNotIn("productUnit", in_body["items"][0])

    def test_purchase_in_requires_account_when_no_default_and_exposes_input_fields(self):
        defs = {d.name: d for d in self.tools.definitions}
        self.assertTrue(defs["member_user_update"].input_fields)
        self.assertTrue(defs["fms_subject_update"].input_fields)
        self.client.accounts = [{"id": 705, "name": "非默认账户", "defaultStatus": False}]
        with self.assertRaises(BusinessToolReferenceError):
            self.tools.prepare_mutation("erp_purchase_in_create", {
                "order": "CGDD-2026-001",
                "inTime": "2026-10-30 16:00:00",
                "warehouse": "一号主仓",
                "items": [{"product": "工业传感器", "count": 5}],
            }, context=_ctx())

    def test_refusal_cases_unbalanced_voucher_invalid_schedule_time_bad_subject_category(self):
        with self.assertRaises(BusinessToolRequestError):
            self.tools.prepare_mutation("fms_voucher_create", {
                "voucherWord": "记",
                "voucherNumber": 2,
                "voucherTime": "2026-10-30 10:00:00",
                "entries": [
                    {"digest": "A", "subject": "库存商品", "debitAmount": 100},
                    {"digest": "B", "subject": "银行存款", "creditAmount": 80},
                ],
            }, context=_ctx())
        with self.assertRaises(BusinessToolRequestError):
            self.tools.prepare_mutation("oa_schedule_create", {
                "title": "倒挂时间", "type": 1, "priority": 1,
                "startTime": "2026-10-30 15:00:00", "endTime": "2026-10-30 14:00:00", "remind": False,
            }, context=_ctx())
        with self.assertRaises(BusinessToolRequestError):
            self.tools.prepare_mutation("fms_subject_create", {
                "code": "9999", "name": "错配科目", "type": "资产", "category": "营业收入", "balanceDirection": "借",
            }, context=_ctx())
        with self.assertRaises(BusinessToolReferenceError):
            self.tools.prepare_mutation("member_user_update", {
                "target": "不存在的会员", "changes": {"mark": "test"},
            }, context=_ctx())


if __name__ == "__main__":
    unittest.main()
