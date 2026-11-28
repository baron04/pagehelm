"""Release review and exact query/paging/form readback, without provider calls."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest

from web_operation_agent.business.draft_steps import DraftStepAdmission
from web_operation_agent.execution.action_admission import ActionAdmission, ActionAdmissionRefused, ActionResultPending
from web_operation_agent.schemas import ElementRef, ActionReceipt
from web_operation_agent.transport.protocol import _remote_args_echo
from web_operation_agent_yudao.executor.model_page_policy import (NativePageReview, NativeModelReadActions,
    NativeDraftSteps, _unsafe_button)
from web_operation_agent_yudao.executor.method_fenced_actions import MethodFencedPageActions, MethodFencedPageReview
from web_operation_agent_yudao.host.deployment_validation import validate_native_deployment
from . import test_read_actions as read_fixture


def review_document():
    return {"schema_version": 1, "release": "synthetic-v1", "review": "synthetic-explicit-submit-review",
        "handlers": [{"kind": kind, "route": "/crm/customer", "evidence": "reviewed-source.vue", "sha256": "a"*64,
                         "controls": ["新增", "编辑"] if kind == "form_entry" else ["添加一行"] if kind == "lines" else []}
                     for kind in ("navigation", "query", "paging", "fields", "lines", "form_entry")]}


def _json_digest(value, **kwargs):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                                     **kwargs).encode()).hexdigest()


def tiered_document(excluded=(), handlers=()):
    """A schema-2 policy whose menu routes carry no handler entries of their own."""
    routes = ["/crm/customer", "/eam/asset/list", "/pms/pm/project/list", "/system/user"]
    return {"schema_version": 2, "release": "synthetic-v2", "review": "synthetic-tiered-review",
            "handlers": list(handlers),
            "generated": {"routes": routes, "excluded": [list(item) for item in excluded],
                          "menu_sha256": _json_digest(routes), "fence_sha256": "f" * 64,
                          "columns": {}, "columns_sha256": _json_digest({}, sort_keys=True)}}


def router_handler(kind, route="/crm/customer/detail/{id}"):
    return {"kind": kind, "route": route, "evidence": "src/router/modules/remaining.ts",
            "sha256": "b" * 64, "controls": []}


def deployment_review():
    path = Path(__file__).resolve().parents[3] / "deploy/cloud/native-policy/pages.json"
    document = json.loads(path.read_text())
    return NativePageReview.load(document, document["release"])


class ReviewTests(unittest.TestCase):
    def test_pinned_yudao_review_covers_actor_menu_and_blocks_unsafe_controls(self):
        policy = Path(__file__).resolve().parents[3] / "deploy/cloud/native-policy/pages.json"
        review = NativePageReview.load(json.loads(policy.read_text()), "v2026.09")
        for route in ("/erp/purchase/supplier", "/erp/stock/warehouse", "/erp/product/product"):
            for kind in ("navigation", "query", "paging", "form_entry", "fields"):
                self.assertTrue(review.permits(kind, route), (kind, route))
            self.assertTrue(review.permits("form_entry", route, "新增"))
            self.assertTrue(review.permits("form_entry", route))
        for route in ("/erp/sale/order", "/erp/purchase/order"):
            self.assertTrue(review.permits("query", route))
            self.assertTrue(review.permits("paging", route))
            self.assertTrue(review.permits("form_entry", route, "详情"))
        self.assertEqual(len(review.menu_routes), 506)
        self.assertEqual(review.labels_on("/erp/sale/order")["totalPrice"], "含税金额")
        self.assertTrue(review.reviewed_control("lines", "/erp/sale/order", "+ 添加销售产品"))
        self.assertFalse(review.reviewed_control("lines", "/erp/sale/order", "保存"))
        # D2 counter-example (the /system/user navigation incident): read-shaped
        # families ride the actor menu; excluded routes stay refused.
        self.assertTrue(review.permits("navigation", "/system/user"))
        self.assertTrue(review.permits("query", "/system/user"))
        self.assertFalse(review.permits("form_entry", "/mes/pro/feedback", "新增"))
        self.assertFalse(review.permits("fields", "/mes/pro/feedback"))
        self.assertTrue(review.explicitly_reviewed("tabs", "/crm/customer"))
        self.assertFalse(review.explicitly_reviewed("tabs", "/system/user"))
        self.assertFalse(review.permits("query", "/not-in-actor-menu"))
        self.assertTrue(_unsafe_button(ElementRef("e1", "button", "批量删除", "button", 1)))
        self.assertTrue(_unsafe_button(ElementRef("e1", "button", "", "button", 1,
                                              {"action_icon": "ep:download"})))
        document = json.loads(policy.read_text())
        document["generated"]["excluded"].append(["/erp/stock/warehouse", "form_entry"])
        document["generated"]["excluded"].append(["/crm/customer/detail/{id}", "fields"])
        narrowed = NativePageReview.load(document, "v2026.09")
        self.assertFalse(narrowed.permits("form_entry", "/erp/stock/warehouse"))
        self.assertFalse(narrowed.permits("fields", "/crm/customer/detail/42"))
        self.assertFalse(review.permits("fields", "/erp/stock/warehouse/unknown"))

    def test_wallet_balance_menu_route_is_readable_and_unsupported_routes_stay_excluded(self):
        review = deployment_review()
        route = "/pay/wallet/wallet-balance"
        self.assertIn(route, review.menu_routes)
        for kind in ("navigation", "tabs", "query", "paging"):
            self.assertTrue(review.permits(kind, route), kind)
        self.assertFalse(review.permits("navigation", route + "/detail/1"))
        excluded_routes = {item[0] for item in review.excluded}
        self.assertIn("/pms/pm/project/list", excluded_routes)
        self.assertIn("/mes/pro/feedback", excluded_routes)
        sourceless = sorted(item for item in excluded_routes if item.startswith(("/eam/", "/cms/")))
        self.assertEqual(108, len(sourceless))
        for kind in ("navigation", "tabs", "query", "paging"):
            self.assertFalse(review.permits(kind, "/pms/pm/project/list"), kind)
            self.assertFalse(review.permits(kind, sourceless[0]), kind)
        self.assertFalse(review.permits("form_entry", "/mes/pro/feedback", "新增"))

    def test_release_exact_routes_and_capability_declarations(self):
        review = NativePageReview.load(review_document(), "synthetic-v1")
        self.assertTrue(review.permits("fields", "/crm/customer"))
        self.assertFalse(review.permits("fields", "/crm/customer/unknown"))
        self.assertFalse(review.permits("tabs", "/crm/customer"))
        self.assertEqual(frozenset({"fill", "lines", "facets", "paging", "handoffs"}), review.capabilities)
        self.assertEqual(64, len(review.digest))

    def test_generated_page_catalog_is_bound_to_the_deployed_method_fence(self):
        native = Path(__file__).resolve().parents[3] / "deploy/cloud/native-policy"
        with tempfile.TemporaryDirectory() as folder:
            changed = Path(folder) / "fence.json"
            changed.write_text((native / "fence.json").read_text() + "\n")
            config = NS(native_read_policy=changed, native_page_policy=native / "pages.json",
                        source_release="v2026.09")
            with self.assertRaisesRegex(ValueError, "different method fence"):
                validate_native_deployment(config)
            config.native_read_policy = native / "fence.json"
            self.assertEqual(506, len(validate_native_deployment(config).page_review.menu_routes))

    def test_unknown_duplicate_or_wrong_release_is_not_a_grant(self):
        for change in (lambda d: d.update(release="wrong"),
                       lambda d: d["handlers"].append(d["handlers"][0]),
                       lambda d: d["handlers"][0].update(kind="submit"),
                       lambda d: d["handlers"][0].update(route="/**")):
            doc = review_document(); change(doc)
            with self.assertRaises(ValueError): NativePageReview.load(doc, "synthetic-v1")


class TieredReviewTests(unittest.TestCase):
    """D2 tiers: the menu grants read-shaped families; entries grant form families."""

    def review(self, **kwargs):
        return NativePageReview.load(tiered_document(**kwargs), "synthetic-v2")

    def test_menu_route_grants_read_shaped_families_without_handler_entries(self):
        review = self.review()
        for kind in ("navigation", "tabs", "query", "paging"):
            self.assertTrue(review.permits(kind, "/system/user"), kind)
        for kind in ("form_entry", "fields", "lines"):
            self.assertFalse(review.permits(kind, "/system/user"), kind)
        self.assertFalse(review.permits("form_entry", "/system/user", "新增"))
        self.assertFalse(review.permits("query", "/system/user/unknown"))
        self.assertFalse(review.permits("query", "/not-in-actor-menu"))

    def test_excluded_route_wins_over_the_menu_grant_per_family(self):
        review = self.review(excluded=[("/pms/pm/project/list", "navigation"),
                                       ("/eam/asset/list", "query")])
        self.assertFalse(review.permits("navigation", "/pms/pm/project/list"))
        self.assertTrue(review.permits("query", "/pms/pm/project/list"))
        self.assertFalse(review.permits("query", "/eam/asset/list"))
        self.assertTrue(review.permits("navigation", "/eam/asset/list"))

    def test_record_detail_template_entries_keep_admitting_read_families(self):
        review = self.review(handlers=[router_handler(kind) for kind in
                                       ("navigation", "tabs", "query", "paging")])
        self.assertTrue(review.permits("navigation", "/crm/customer/detail/42"))
        self.assertTrue(review.permits("tabs", "/crm/customer/detail/42"))
        self.assertFalse(review.permits("navigation", "/crm/customer/detail/abc"))
        excluded = self.review(excluded=[("/crm/customer/detail/{id}", "navigation")],
                               handlers=[router_handler("navigation")])
        self.assertFalse(excluded.permits("navigation", "/crm/customer/detail/42"))

    def test_menu_grant_declares_read_capabilities_without_scopes(self):
        review = self.review()
        self.assertEqual(frozenset({"handoffs", "sections", "facets", "paging"}),
                         review.capabilities)


class QueryTests(unittest.TestCase):
    page = read_fixture.NativeReadActionTests.page
    def setUp(self):
        read_fixture.NativeReadActionTests.setUp(self)
        review = NativePageReview.load(review_document(), "synthetic-v1")
        data = self.policy.data
        self.policy = NativeModelReadActions("https://fixture.test", data, {},
                                             NS(outline_index=lambda **kw: data.index(context=kw["context"])), review)
        self.runtime = ActionAdmission(self.policy, "yudao")
        self.proof = {"path": "/admin-api/crm/customer/page", "query_digest": "b"*64, "query_fields": {},
                      "revision": 1, "page": 1, "page_size": 10, "rows": 10, "total": 30}

    def method_fenced(self, review=None):
        data = self.policy.data
        self.policy = MethodFencedPageActions("https://fixture.test", data, {},
            NS(outline_index=lambda **kw: data.index(context=kw["context"])),
            MethodFencedPageReview.from_review(review or self.policy.page_review))
        self.runtime = ActionAdmission(self.policy, "yudao")

    def test_method_fence_allows_unregistered_ordinary_controls_with_bound_receipts(self):
        button = ElementRef("e1", "button", "展开摘要", "button", 1)
        textbox = ElementRef("e1", "textbox", "查找", "input", 1)
        combo = ElementRef("e1", "combobox", "类型", "select", 1)
        with self.assertRaisesRegex(ActionAdmissionRefused, "unreviewed"):
            self.runtime.prepare("click", {"ref": "e1"}, self.page(elements=(button,)),
                                 context=self.context, checkpoint=lambda: None)
        self.method_fenced()
        for element, action, args in ((button, "click", {"ref": "e1"}),
                                       (textbox, "fill", {"ref": "e1", "value": "synthetic"}),
                                       (combo, "select", {"ref": "e1", "value": "one", "option_label": "One"})):
            with self.subTest(action=action):
                self.runtime = ActionAdmission(self.policy, "yudao")
                before = self.page(elements=(element,))
                after = self.page(2, elements=(replace(element, epoch=2),))
                self.transact(before, after, action, args)

    def test_method_fence_preserves_write_refusals_and_invalid_target_binding(self):
        self.method_fenced()
        for label, role, attrs in (("提交", "button", {}), ("审核", "button", {}), ("删除", "button", {}),
                                   ("Continue", "button", {"native_submit": "true"}),
                                   ("状态", "switch", {}), ("", "button", {"action_icon": "ep:delete"})):
            before = self.page(elements=(ElementRef("e1", role, label, "button", 1, attrs),))
            with self.subTest(label=label), self.assertRaisesRegex(ActionAdmissionRefused, "unsafe_effect"):
                self.runtime.prepare("click", {"ref": "e1"}, before, context=self.context, checkpoint=lambda: None)
        valid = ElementRef("e1", "button", "展开摘要", "button", 1)
        for before, args in ((self.page(elements=(valid,)), {"ref": "e2"}),
                             (self.page(elements=(valid,)), {"ref": "e1", "epoch": 2}),
                             (replace(self.page(elements=(valid,)), page_route="/different"), {"ref": "e1"}),
                             (self.page(elements=(replace(valid, attrs={"disabled": "true"}),)), {"ref": "e1"})):
            with self.assertRaises(ActionAdmissionRefused):
                self.runtime.prepare("click", args, before, context=self.context, checkpoint=lambda: None)
        with self.assertRaises(ActionAdmissionRefused):
            self.runtime.prepare("goto", {"url": "https://fixture.test/not-in-menu"}, self.page(),
                                 context=self.context, checkpoint=lambda: None)

    def test_method_fence_allows_an_unregistered_tab_but_checks_the_owned_panel_and_read(self):
        tab = ElementRef("e1", "tab", "审批历史", "button", 1,
                         {"id": "tab-2", "aria-controls": "pane-2", "aria-selected": "false"})
        before = replace(self.page(path="/crm/customer", elements=(tab,)), page_read=self.proof,
                         page_query={"path": self.proof["path"], "parameters": {"sceneType": "1"}})
        selected = replace(tab, epoch=2, attrs={**tab.attrs, "aria-selected": "true", "panel_ready": "true"})
        after = replace(self.page(2, path="/crm/customer", elements=(selected,)),
                        page_read={**self.proof, "revision": 2, "query_digest": "c" * 64},
                        page_query={"path": self.proof["path"], "parameters": {"sceneType": "2"}})
        self.method_fenced()
        self.transact(before, after, "click", {"ref": "e1"})
        with self.assertRaises(ActionAdmissionRefused):
            self.runtime.prepare("click", {"ref": "e1"}, replace(before, elements=[replace(tab, attrs={})]),
                                 context=self.context, checkpoint=lambda: None)
        denied = replace(self.policy.page_review, excluded=(("/crm/customer", "tabs"),))
        self.method_fenced(denied)
        with self.assertRaises(ActionAdmissionRefused):
            self.runtime.prepare("click", {"ref": "e1"}, before, context=self.context, checkpoint=lambda: None)

    def test_model_list_tab_needs_explicit_handler_review(self):
        tab = ElementRef("e1", "tab", "我参与的", "div", 1,
                         {"id": "tab-2", "aria-controls": "pane-2", "aria-selected": "false"})
        before = replace(self.page(path="/crm/customer", elements=(tab,)), page_read=self.proof,
            page_query={"path": self.proof["path"], "parameters": {"sceneType": "1"}})
        with self.assertRaisesRegex(ActionAdmissionRefused, "unreviewed"):
            self.runtime.prepare("click", {"ref": "e1"}, before,
                                 context=self.context, checkpoint=lambda: None)
        document = review_document()
        document["handlers"].append({"kind": "tabs", "route": "/crm/customer",
            "evidence": "reviewed-source.vue", "sha256": "a" * 64, "controls": []})
        data = self.policy.data
        self.policy = NativeModelReadActions("https://fixture.test", data, {},
            NS(outline_index=lambda **kw: data.index(context=kw["context"])),
            NativePageReview.load(document, "synthetic-v1"))
        self.runtime = ActionAdmission(self.policy, "yudao")
        selected = replace(tab, epoch=2, attrs={**tab.attrs,
                                                "aria-selected": "true", "panel_ready": "true"})
        after = replace(self.page(2, path="/crm/customer", elements=(selected,)),
            page_read={**self.proof, "revision": 2, "query_digest": "c" * 64},
            page_query={"path": self.proof["path"], "parameters": {"sceneType": "2"}})
        self.transact(before, after, "click", {"ref": "e1"})

    def test_list_tab_on_a_menu_route_needs_no_tabs_entry(self):
        tab = ElementRef("e1", "tab", "我参与的", "div", 1,
                         {"id": "tab-2", "aria-controls": "pane-2", "aria-selected": "false"})
        before = replace(self.page(path="/crm/customer", elements=(tab,)), page_read=self.proof,
            page_query={"path": self.proof["path"], "parameters": {"sceneType": "1"}})
        data = self.policy.data
        self.policy = NativeModelReadActions("https://fixture.test", data, {},
            NS(outline_index=lambda **kw: data.index(context=kw["context"])),
            NativePageReview.load(tiered_document(), "synthetic-v2"))
        self.runtime = ActionAdmission(self.policy, "yudao")
        selected = replace(tab, epoch=2, attrs={**tab.attrs,
                                                "aria-selected": "true", "panel_ready": "true"})
        after = replace(self.page(2, path="/crm/customer", elements=(selected,)),
            page_read={**self.proof, "revision": 2, "query_digest": "c" * 64},
            page_query={"path": self.proof["path"], "parameters": {"sceneType": "2"}})
        self.transact(before, after, "click", {"ref": "e1"})

    def input(self, epoch, value=""):
        return ElementRef("e1", "textbox", "名称", "input", epoch,
            {"page_control": "query", "query_field": "name", "form_scope": "form:query", "form_instance": "live",
             "field_label": "名称", "value": value})

    def test_tree_filter_requires_explicit_field_review_selection_and_exact_applied_get(self):
        document = review_document()
        next(h for h in document["handlers"] if h["kind"] == "query")["controls"] = ["deptId"]
        self.policy.page_review = NativePageReview.load(document, "synthetic-v1")
        def node(epoch, selected):
            return ElementRef("e1", "treeitem", "研发部门", "div", epoch,
                {"page_control":"query", "query_field":"deptId", "query_value":"103",
                 "aria-selected":str(selected).lower()})
        before = replace(self.page(path="/crm/customer",elements=(node(1,False),)), page_read=self.proof)
        digest=_json_digest(["103"])
        after=replace(before,epoch=2,elements=[node(2,True)],page_read={**self.proof,
            "revision":2,"query_fields":{"deptId":digest}})
        self.transact(before,after,"click",{"ref":"e1"})
        self.assertTrue(self.runtime.query_verified(after,command_id="command"))
        for broken in (replace(after,elements=[node(2,False)]),
                       replace(after,page_read={**after.page_read,"revision":1}),
                       replace(after,page_read={**after.page_read,"query_fields":{"deptId":_json_digest(["104"])}}),
                       replace(after,page_read={**after.page_read,"query_fields":{"deptId":digest,"status":_json_digest(["1"])}})):
            self.runtime = ActionAdmission(self.policy, "yudao")
            with self.subTest(broken=broken),self.assertRaises(ActionAdmissionRefused):
                self.transact(before,broken,"click",{"ref":"e1"})
        cleared=replace(after,epoch=3,elements=[node(3,False)],page_read={**after.page_read,"revision":3,"query_fields":{}})
        self.runtime = ActionAdmission(self.policy, "yudao")
        self.transact(after,cleared,"click",{"ref":"e1"})
        self.policy.page_review=NativePageReview.load(review_document(),"synthetic-v1")
        with self.assertRaises(ActionAdmissionRefused):
            self.runtime.prepare("click",{"ref":"e1"},before,context=self.context,checkpoint=lambda:None)

    def test_record_navigation_reads_exact_detail_without_compiling_line_tables(self):
        self.policy.record_routes = {"/crm/customer":"/crm/customer/detail/{id}"}
        data = self.policy.data
        self.policy.goal_port = NS(outline_index=lambda **kw: data.outline_view(context=kw["context"])[0])
        document = review_document()
        document["handlers"].append({"kind":"navigation", "route":"/crm/customer/detail/{id}",
            "evidence":"reviewed-source.vue", "sha256":"b"*64, "controls":[]})
        self.policy.page_review = NativePageReview.load(document, "synthetic-v1")
        data.outline_view(context=self.context)  # exclude the catalog's own first permission read
        from unittest.mock import patch
        with patch.object(data, "schema", side_effect=AssertionError("line tables not needed")), \
                patch.object(self.client, "_request", side_effect=self.request) as requests:
            self.transact(self.page(), self.page(2, path="/crm/customer/detail/5"),
                          "goto", {"url":"https://fixture.test/crm/customer/detail/5"})
        detail = [c for c in requests.call_args_list if c.args[1]=="crm/customer/get"]
        self.assertEqual(2, len(detail))
        self.assertTrue(all(str(c.kwargs["params"]["id"])=="5" for c in detail))
        assertions = [c for c in requests.call_args_list if c.args[1]=="system/auth/get-permission-info"]
        self.assertEqual(2, len(assertions))  # fresh actor assertion before and after dispatch

    def transact(self, before, after, action, args):
        intent, permit = self.runtime.prepare(action, args, before, context=self.context, checkpoint=lambda: None)
        self.runtime.consume(intent, permit, before, context=self.context, checkpoint=lambda: None)
        receipt = ActionReceipt(1, "command", action, _remote_args_echo({**args, "epoch": before.epoch}), True,
            observation=after, url_before=before.url, url_after=after.url, write_guard_held=True)
        self.runtime.verify(intent, permit, receipt, context=self.context, checkpoint=lambda: None)

    def test_query_requires_exact_applied_value_digest(self):
        before = replace(self.page(elements=(self.input(1),), path="/crm/customer"), page_read=self.proof)
        after = replace(before, epoch=2, elements=[self.input(2, "Synthetic")])
        self.transact(before, after, "fill", {"ref": "e1", "value": "Synthetic", "commit": True})
        button = ElementRef("e2", "button", "搜索", "button", 2,
                            {"page_control": "query", "form_scope": "form:query", "form_instance": "live"})
        before = replace(after, elements=[self.input(2, "Synthetic"), button])
        self.runtime = ActionAdmission(self.policy, "yudao")
        proof = {**self.proof, "revision": 2, "query_fields": {"name": hashlib.sha256(b'["Synthetic"]').hexdigest()}}
        after = replace(before, epoch=3, elements=[self.input(3, "Synthetic"), replace(button, epoch=3)], page_read=proof)
        self.transact(before, after, "click", {"ref": "e2"})
        self.runtime = ActionAdmission(self.policy, "yudao")
        with self.assertRaisesRegex(ActionAdmissionRefused, "unverified"):
            self.transact(before, replace(after, page_read={**proof, "query_fields": {}}), "click", {"ref": "e2"})

    def test_query_reset_reads_back_live_empty_field_and_preserves_hidden_scene(self):
        digest = lambda value: hashlib.sha256(json.dumps([value], ensure_ascii=False,
            separators=(",", ":")).encode()).hexdigest()
        button = ElementRef("e2", "button", "重置", "button", 1,
                            {"page_control": "query", "form_scope": "form:query", "form_instance": "live"})
        before_fields = {"name": digest("Synthetic"), "sceneType": digest("1")}
        before = replace(self.page(elements=(self.input(1, "Synthetic"), button), path="/crm/customer"),
                         page_read={**self.proof, "query_fields": before_fields})
        after_fields = {"name": digest(""), "sceneType": digest("1")}
        empty_input = self.input(2)
        empty_input = replace(empty_input, attrs={k: v for k, v in empty_input.attrs.items() if k != "value"})
        after = replace(before, epoch=2, elements=[empty_input, replace(button, epoch=2)],
                        page_read={**self.proof, "revision": 2, "query_fields": after_fields})
        self.transact(before, after, "click", {"ref": "e2"})
        self.runtime = ActionAdmission(self.policy, "yudao")
        with self.assertRaisesRegex(ActionAdmissionRefused, "unverified"):
            self.transact(before, replace(after, page_read={**after.page_read,
                "query_fields": before_fields}), "click", {"ref": "e2"})

    def test_live_query_choice_binds_label_native_code_and_applied_read_without_source(self):
        attrs = {"page_control":"query", "query_field":"productId", "form_scope":"form:query",
                 "form_instance":"live", "field_label":"Product", "aria-haspopup":"listbox",
                 "aria-controls":"owned-options"}
        choice = ElementRef("e1", "combobox", "Product", "input", 1, attrs)
        before = replace(self.page(elements=(choice,), path="/crm/customer"), page_read=self.proof)
        selected = replace(choice, epoch=2, attrs={**attrs, "selected_option":"Synthetic", "query_value":"7"})
        after = replace(before, epoch=2, elements=[selected])
        self.transact(before, after, "select", {"ref":"e1", "value":"Synthetic", "option_label":"Synthetic"})
        button = ElementRef("e2", "button", "搜索", "button", 2,
                            {"page_control":"query", "form_scope":"form:query", "form_instance":"live"})
        before = replace(after, elements=[selected, button])
        proof = {**self.proof, "revision":2,
                 "query_fields":{"productId":hashlib.sha256(b'["7"]').hexdigest()}}
        after = replace(before, epoch=3, elements=[replace(selected, epoch=3), replace(button, epoch=3)], page_read=proof)
        self.runtime = ActionAdmission(self.policy, "yudao")
        self.transact(before, after, "click", {"ref":"e2"})
        for native in (None, "private-text"):
            self.runtime = ActionAdmission(self.policy, "yudao")
            initial = replace(before, epoch=1, elements=[choice])
            selected_attrs = {**attrs, "selected_option":"Synthetic"}
            if native is not None: selected_attrs["query_value"] = native
            changed = replace(initial, epoch=2, elements=[replace(choice, epoch=2, attrs=selected_attrs)])
            with self.assertRaisesRegex(ActionAdmissionRefused, "unverified"):
                self.transact(initial, changed, "select", {"ref":"e1", "value":"Synthetic", "option_label":"Synthetic"})

    def test_query_toggle_uses_live_form_instance_and_readback(self):
        attrs = {"page_control":"query", "form_scope":"form:query", "form_instance":"live"}
        button = ElementRef("e1", "button", "展开", "button", 1, attrs)
        before = replace(self.page(elements=(button,), path="/crm/customer"), page_read=self.proof)
        after = replace(before, epoch=2, elements=[replace(button, epoch=2, name="收起")])
        self.transact(before, after, "click", {"ref":"e1"})
        for changed in (replace(after, page_read={**self.proof,"revision":2}),
                        replace(after, elements=[replace(button, epoch=2, name="收起", attrs={**attrs,"form_instance":"other"})])):
            self.runtime = ActionAdmission(self.policy, "yudao")
            with self.assertRaisesRegex(ActionAdmissionRefused, "unverified"):
                self.transact(before, changed, "click", {"ref":"e1"})

    def test_query_row_export_and_delete_are_refused_before_dispatch(self):
        attrs = {"page_control": "query", "form_scope": "form:query", "form_instance": "live"}
        for name, icon in (("导出", "ep:download"), ("批量删除", "ep:delete"),
                           ("", "ep:download")):
            with self.subTest(name=name, icon=icon):
                button = ElementRef("e1", "button", name, "button", 1,
                                    {**attrs, "action_icon": icon})
                before = replace(self.page(elements=(button,), path="/crm/customer"), page_read=self.proof)
                with self.assertRaisesRegex(ActionAdmissionRefused, "unreviewed"):
                    self.transact(before, replace(before, epoch=2, elements=[replace(button, epoch=2)]),
                                  "click", {"ref": "e1"})

    def test_menu_authorization_binds_reviewed_destination_from_any_page(self):
        menu = ElementRef("e1", "menuitem", "Customers", "li", 1,
            {"navigation_kind":"page", "navigation_path":"/crm/customer", "href":"/crm/customer"})
        before = self.page(elements=(menu,))
        after = self.page(2, path="/crm/customer")
        self.transact(before, after, "click", {"ref":"e1"})
        self.runtime = ActionAdmission(self.policy, "yudao")
        unknown = replace(menu, attrs={**menu.attrs,"navigation_path":"/unreviewed","href":"/unreviewed"})
        with self.assertRaisesRegex(ActionAdmissionRefused, "unreviewed"):
            self.transact(replace(before, elements=[unknown]), after, "click", {"ref":"e1"})

    def test_menu_address_navigation_still_requires_the_actor_page_index(self):
        route = "/pay/wallet/wallet-balance"
        self.policy.page_review = deployment_review()
        self.policy.goal_port = NS(outline_index=lambda **kw: NS(pages=[NS(key=route)]))
        before = self.page()
        after = self.page(2, path=route)
        self.transact(before, after, "goto", {"url": "https://fixture.test" + route})
        self.policy.goal_port = NS(outline_index=lambda **kw: NS(pages=[]))
        self.runtime = ActionAdmission(self.policy, "yudao")
        with self.assertRaisesRegex(ActionAdmissionRefused, "unreviewed"):
            self.transact(before, after, "goto", {"url": "https://fixture.test" + route})

    def test_reviewed_navigation_leaves_blocked_source_but_still_requires_arrival(self):
        route = "/crm/customer"
        self.policy.page_review = deployment_review()
        self.policy.goal_port = NS(outline_index=lambda **kw: NS(pages=[NS(key=route)]))
        source = replace(self.page(path="/erp/sale/order"), render_state="blocked", page_route="")
        arrived = self.page(2, path=route)
        self.transact(source, arrived, "goto", {"url": "https://fixture.test" + route})
        self.runtime = ActionAdmission(self.policy, "yudao")
        for rejected_source in (replace(source, render_state="pending"),
                                replace(source, render_state="ready"),
                                replace(source, page_route="/another")):
            with self.subTest(state=rejected_source.render_state, route=rejected_source.page_route), \
                    self.assertRaisesRegex(ActionAdmissionRefused, "invalid_target"):
                self.transact(rejected_source, arrived, "goto", {"url": "https://fixture.test" + route})
        with self.assertRaisesRegex(ActionAdmissionRefused, "unreviewed"):
            self.transact(source, arrived, "goto", {"url": "https://fixture.test/system/secret"})
        self.runtime = ActionAdmission(self.policy, "yudao")
        with self.assertRaises(ActionResultPending):
            self.transact(source, replace(arrived, page_route=""), "goto",
                          {"url": "https://fixture.test" + route})
        self.runtime = ActionAdmission(self.policy, "yudao")
        with self.assertRaisesRegex(ActionAdmissionRefused, "unverified"):
            self.transact(source, replace(arrived, render_state="blocked"), "goto",
                          {"url": "https://fixture.test" + route})

    def test_meeting_room_field_admits_without_offscreen_submit(self):
        from web_operation_agent_yudao.writes.live_forms import FenceEvidence, LiveFormPort
        from web_operation_agent_yudao.host.page_guard import NativePageGuard
        actor, owner = "a" * 64, "c" * 64
        guard = NativePageGuard(frozenset(), writing_gets=frozenset())
        guard.begin(actor, owner)
        forms = LiveFormPort(FenceEvidence(guard, lambda: actor))
        attrs = {"form_scope": "dialog_describedby:meeting-room",
                 "form_instance": "live", "form_lifetime": "dialog-one"}
        name = ElementRef("e1", "textbox", "请输入名称", "input", 1,
                          {**attrs, "field_label": "会议室名称"})
        location = ElementRef("e2", "textbox", "请输入位置", "input", 1,
                              {**attrs, "field_label": "会议室位置"})
        before = self.page(path="/oa/meetingroom/room", elements=(name, location))
        admission = DraftStepAdmission(NativeDraftSteps(
            self.policy.data, forms, deployment_review()), "yudao")
        intent, permit = admission.prepare("fill", {"ref": "e1", "value": "云台厅"}, before,
                                           context=self.context, checkpoint=lambda: None)
        self.assertEqual(permit.step, "enter_value")
        self.assertEqual(permit.values, (("会议室名称", "云台厅"),))
        admission.consume(intent, permit, before, context=self.context, checkpoint=lambda: None)

    def test_paging_option_requires_owned_popup_and_fresh_matching_read(self):
        owner = ElementRef("e1", "combobox", "每页", "input", 1,
                           {"page_control": "page_size", "aria-controls": "owned-list"})
        option = ElementRef("e2", "option", "20 条/页", "li", 1, {"listbox_owner": "owned-list"})
        before = replace(self.page(path="/crm/customer", elements=(owner, option)), page_read=self.proof)
        after = replace(before, epoch=2, elements=[replace(owner, epoch=2)],
                        page_read={**self.proof, "revision": 2, "page_size": 20, "rows": 20})
        self.transact(before, after, "click", {"ref": "e2"})
        self.runtime = ActionAdmission(self.policy, "yudao")
        with self.assertRaisesRegex(ActionAdmissionRefused, "unreviewed"):
            self.transact(replace(before, elements=[owner, replace(option, attrs={})]), after, "click", {"ref": "e2"})

    def test_date_pair_binds_commit_and_exact_endpoint_and_never_submit(self):
        scope = {"form_scope": "dialog:editor", "form_instance": "live", "aria-haspopup": "dialog", "aria-controls": "calendar"}
        first = ElementRef("e1", "combobox", "开始", "input", 1, {**scope, "field_label": "期间", "value": ""})
        second = ElementRef("e2", "combobox", "结束", "input", 1, {**scope, "value": ""})
        before = self.page(path="/crm/customer", elements=(first, second))
        forms = NS(_evidence=NS(mark=lambda: 0, since=lambda mark: ()))
        port = NativeDraftSteps(self.policy.data, forms, self.policy.page_review)
        admission = DraftStepAdmission(port, "yudao")
        with self.assertRaisesRegex(ActionAdmissionRefused, "invalid_target"):
            admission.prepare("fill", {"ref": "e1", "value": "2026-10-20", "commit": True}, before,
                              context=self.context, checkpoint=lambda: None)
        args = {"ref": "e1", "value": "2026-10-20", "commit": False}
        intent, permit = admission.prepare("fill", args, before, context=self.context, checkpoint=lambda: None)
        admission.consume(intent, permit, before, context=self.context, checkpoint=lambda: None)
        after = replace(before, epoch=2, elements=[replace(first, epoch=2, attrs={**first.attrs, "value": args["value"]}), replace(second, epoch=2)])
        receipt = ActionReceipt(1, "draft", "fill", _remote_args_echo({**args, "epoch": 1}), True,
                               observation=after, url_before=before.url, url_after=after.url, write_guard_held=True)
        admission.verify(intent, permit, receipt, context=self.context, checkpoint=lambda: None)
        swapped = replace(after, elements=[replace(first, epoch=2), replace(second, epoch=2, attrs={**second.attrs, "value": args["value"]})])
        with self.assertRaisesRegex(ActionAdmissionRefused, "unverified"):
            admission.verify(intent, permit, replace(receipt, observation=swapped), context=self.context, checkpoint=lambda: None)
        with self.assertRaises(ActionAdmissionRefused):
            admission.prepare("submit", {"ref": "e1"}, before, context=self.context, checkpoint=lambda: None)

    def test_line_numeric_readback_accepts_formatting_but_rejects_changed_value(self):
        field = ElementRef("e1", "spinbutton", "数量", "input", 1,
            {"form_scope": "dialog:editor", "form_instance": "live", "title": "明细第1行·数量", "value": "1.000"})
        before = self.page(path="/crm/customer", elements=(field,))
        forms = NS(_evidence=NS(mark=lambda: 0, since=lambda mark: ()))
        port = NativeDraftSteps(self.policy.data, forms, self.policy.page_review)
        admission = DraftStepAdmission(port, "yudao")
        args = {"ref": "e1", "value": "2", "commit": True}
        intent, permit = admission.prepare("fill", args, before, context=self.context, checkpoint=lambda: None)
        admission.consume(intent, permit, before, context=self.context, checkpoint=lambda: None)
        for value, valid in (("2.000", True), ("2.001", False), ("NaN", False)):
            with self.subTest(value=value):
                after = replace(before, epoch=2, elements=[replace(field, epoch=2, attrs={**field.attrs, "value": value})])
                receipt = ActionReceipt(1, "draft", "fill", _remote_args_echo({**args, "epoch": 1}), True,
                    observation=after, url_before=before.url, url_after=after.url, write_guard_held=True)
                if valid:
                    admission.verify(intent, permit, receipt, context=self.context, checkpoint=lambda: None)
                else:
                    with self.assertRaises(ActionAdmissionRefused):
                        admission.verify(intent, permit, receipt, context=self.context, checkpoint=lambda: None)

    def test_exact_reviewed_line_button_can_add_one_transient_row(self):
        document = review_document()
        next(item for item in document["handlers"] if item["kind"] == "lines")["controls"] = ["+ 添加销售产品"]
        review = NativePageReview.load(document, "synthetic-v1")
        forms = NS(_evidence=NS(mark=lambda: 0, since=lambda mark: ()))
        admission = DraftStepAdmission(NativeDraftSteps(self.policy.data, forms, review), "yudao")
        attrs = {"form_scope": "dialog:editor", "form_instance": "live", "form_lifetime": "dialog-1"}
        button = ElementRef("e1", "button", "+ 添加销售产品", "button", 1, attrs)
        first = ElementRef("e2", "textbox", "产品", "input", 1,
                           {**attrs, "title": "明细第1行·产品名称"})
        before = self.page(path="/crm/customer", elements=(button, first))
        submit = replace(before, elements=[replace(button, attrs={**attrs, "native_submit": "true"}), first])
        fenced = DraftStepAdmission(NativeDraftSteps(self.policy.data, forms,
            MethodFencedPageReview.from_review(review)), "yudao")
        with self.assertRaisesRegex(ActionAdmissionRefused, "unsafe_effect"):
            fenced.prepare("click", {"ref": "e1"}, submit, context=self.context, checkpoint=lambda: None)
        intent, permit = admission.prepare("click", {"ref": "e1"}, before,
                                           context=self.context, checkpoint=lambda: None)
        self.assertEqual(permit.step, "add_line")
        admission.consume(intent, permit, before, context=self.context, checkpoint=lambda: None)
        second = ElementRef("e3", "textbox", "产品", "input", 2,
                            {**attrs, "title": "明细第2行·产品名称"})
        after = replace(before, epoch=2, elements=[replace(button, epoch=2),
                                                    replace(first, epoch=2), second])
        receipt = ActionReceipt(1, "draft", "click", {"ref": "e1", "epoch": 1}, True,
                                observation=after, url_before=before.url, url_after=after.url,
                                write_guard_held=True)
        admission.verify(intent, permit, receipt, context=self.context, checkpoint=lambda: None)
        for name in ("保存", "删除", "未经审核的按钮"):
            with self.subTest(name=name), self.assertRaises(ActionAdmissionRefused):
                unreviewed = replace(button, name=name)
                admission.prepare("click", {"ref": "e1"}, replace(before, elements=[unreviewed, first]),
                                  context=self.context, checkpoint=lambda: None)

    def test_no_effect_choice_requires_unchanged_entire_bound_form_and_write_evidence(self):
        attrs = {"form_scope":"dialog:editor", "form_instance":"live", "title":"明细第1行·产品名称",
                 "aria-controls":"products-1", "aria-haspopup":"listbox", "aria-expanded":"false"}
        choice = ElementRef("e1", "combobox", "产品名称", "input", 1, attrs)
        other = ElementRef("e2", "textbox", "备注", "input", 1,
                           {"form_scope":"dialog:editor", "form_instance":"live", "field_label":"备注", "value":"untouched"})
        before = self.page(path="/crm/customer", elements=(choice, other))
        evidence = NS(mark=lambda:0, since=lambda mark:())
        admission = DraftStepAdmission(NativeDraftSteps(self.policy.data, NS(_evidence=evidence), self.policy.page_review), "yudao")
        args = {"ref":"e1", "value":"Missing", "option_label":"Missing"}
        intent, permit = admission.prepare("select", args, before, context=self.context, checkpoint=lambda:None)
        admission.consume(intent, permit, before, context=self.context, checkpoint=lambda:None)
        after = replace(before, epoch=2, elements=[replace(choice, epoch=2), replace(other, epoch=2)])
        receipt = ActionReceipt(1, "choice", "select", _remote_args_echo({**args, "epoch":1}), False,
            error_code="option_unavailable", no_effect=True, candidate_labels=("Exact option",),
            observation=after, url_before=before.url, url_after=after.url, write_guard_held=True)
        admission.verify_no_effect(intent, permit, receipt, context=self.context, checkpoint=lambda:None)
        for changed in (replace(after, elements=[replace(choice, epoch=2), replace(other, epoch=2,
                           attrs={**other.attrs,"value":"changed"})]),
                        replace(after, elements=[replace(choice, epoch=2, attrs={**attrs,"form_instance":"replaced"}), replace(other, epoch=2)])):
            with self.assertRaises(ActionAdmissionRefused):
                admission.verify_no_effect(intent, permit, replace(receipt, observation=changed), context=self.context, checkpoint=lambda:None)
        evidence.since = lambda mark: ("write",)
        with self.assertRaises(ActionAdmissionRefused):
            admission.verify_no_effect(intent, permit, receipt, context=self.context, checkpoint=lambda:None)

    def test_opening_a_line_choice_binds_its_title_form_and_owned_listbox(self):
        attrs = {"form_scope":"dialog:editor", "form_instance":"live", "title":"明细第1行·产品名称",
                 "aria-controls":"products-1", "aria-expanded":"false"}
        field = ElementRef("e1", "combobox", "产品名称", "input", 1, attrs)
        before = self.page(path="/crm/customer", elements=(field,))
        forms = NS(_evidence=NS(mark=lambda:0, since=lambda mark:()))
        admission = DraftStepAdmission(NativeDraftSteps(self.policy.data, forms, self.policy.page_review), "yudao")
        intent, permit = admission.prepare("click", {"ref":"e1"}, before,
            context=self.context, checkpoint=lambda:None)
        admission.consume(intent, permit, before, context=self.context, checkpoint=lambda:None)
        opened = replace(field, ref="e7", epoch=2, attrs={**attrs,"aria-expanded":"true"})
        for elements, valid in (([opened], True),
                ([replace(opened, attrs={**opened.attrs,"aria-controls":"another"})], False),
                ([replace(opened, attrs={**opened.attrs,"form_instance":"replaced"})], False),
                ([replace(opened, attrs={**opened.attrs,"title":"明细第2行·产品名称"})], False),
                ([opened, replace(opened, ref="e8")], False)):
            with self.subTest(elements=elements):
                after = replace(before, epoch=2, elements=elements)
                receipt = ActionReceipt(1,"draft","click",{"ref":"e1","epoch":1},True,
                    observation=after,url_before=before.url,url_after=after.url,write_guard_held=True)
                if valid:
                    admission.verify(intent,permit,receipt,context=self.context,checkpoint=lambda:None)
                else:
                    with self.assertRaises(ActionAdmissionRefused):
                        admission.verify(intent,permit,receipt,context=self.context,checkpoint=lambda:None)

    def test_dialog_datetimerange_start_uncommitted_and_end_datetime_readback_verify(self):
        start_attrs = {
            "form_scope": "dialog:coupon", "form_instance": "live", "form_mode": "create",
            "field_label": "固定日期", "aria-haspopup": "dialog", "aria-controls": "dt-pop",
            "aria-expanded": "false", "value": "",
        }
        end_attrs = {
            "form_scope": "dialog:coupon", "form_instance": "live", "form_mode": "create",
            "aria-haspopup": "dialog", "aria-controls": "dt-pop", "aria-expanded": "false", "value": "",
        }
        start_el = ElementRef("e38", "combobox", "", "input", 1, start_attrs)
        end_el = ElementRef("e39", "combobox", "", "input", 1, end_attrs)
        before = self.page(path="/crm/customer", elements=[start_el, end_el])
        forms = NS(
            _evidence=NS(mark=lambda: 0, since=lambda mark: ()),
            adopt_open=lambda obs, pairs, context=None: (None, ()),
        )
        admission0 = DraftStepAdmission(NativeDraftSteps(self.policy.data, forms, self.policy.page_review), "yudao")

        args0 = {"ref": "e38", "value": "2026-10-25", "commit": False}
        intent0, permit0 = admission0.prepare(
            "fill", args0, before,
            context=self.context, checkpoint=lambda: None,
        )
        admission0.consume(intent0, permit0, before, context=self.context, checkpoint=lambda: None)
        mid = replace(
            before, epoch=2,
            elements=[
                replace(start_el, epoch=2, attrs={**start_attrs, "aria-expanded": "true", "value": ""}),
                replace(end_el, epoch=2, attrs={**end_attrs, "aria-expanded": "true", "value": ""}),
            ],
        )
        r0 = ActionReceipt(
            1, "dt-start", "fill", _remote_args_echo({**args0, "epoch": 1}), True,
            observation=mid, url_before=before.url, url_after=mid.url, write_guard_held=True,
        )
        admission0.verify(intent0, permit0, r0, context=self.context, checkpoint=lambda: None)

        admission1 = DraftStepAdmission(NativeDraftSteps(self.policy.data, forms, self.policy.page_review), "yudao")
        args1 = {"ref": "e39", "value": "2026-11-15", "commit": True}
        intent1, permit1 = admission1.prepare(
            "fill", args1, mid,
            context=self.context, checkpoint=lambda: None,
        )
        admission1.consume(intent1, permit1, mid, context=self.context, checkpoint=lambda: None)
        after = replace(
            before, epoch=3,
            elements=[
                replace(start_el, epoch=3, attrs={**start_attrs, "value": "2026-10-25 00:00:00"}),
                replace(end_el, epoch=3, attrs={**end_attrs, "value": "2026-11-15 23:59:59"}),
            ],
        )
        r1 = ActionReceipt(
            1, "dt-end", "fill", _remote_args_echo({**args1, "epoch": 2}), True,
            observation=after, url_before=mid.url, url_after=after.url, write_guard_held=True,
        )
        admission1.verify(intent1, permit1, r1, context=self.context, checkpoint=lambda: None)
