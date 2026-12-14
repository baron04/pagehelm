"""Consolidated Yudao form and draft contracts: draft readback, form choices, form open actions, and mutation prefill."""

from dataclasses import replace
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from web_operation_agent.execution.draft_handoff import field_identity, handoff_draft
from web_operation_agent.schemas import ElementRef, PageObservation
from web_operation_agent_yudao.writes.draft_readback import product_price_readback
from types import SimpleNamespace
from web_operation_agent.business.errors import (
    BusinessToolRequestError, BusinessToolAuthenticationError,
    BusinessToolPermissionError, BusinessToolUnavailableError)
from web_operation_agent_yudao.reads.client import YudaoReadRefused
from web_operation_agent_yudao.writes.form_choices import NativeFormChoices
from . import test_forms as fixture
from .test_source_forms import _PATH
from web_operation_agent.business.errors import (
    BusinessToolIdentityError, BusinessToolPermissionError, BusinessToolRequestError)
from web_operation_agent.execution.action_admission import (
    ActionIntent, ActionAdmissionRefused, ActionEffect, ActionResultPending)
from web_operation_agent_yudao.writes.form_open_actions import NativeFormOpenActions
from web_operation_agent_yudao.writes.form_entries import NativeEntryFormPort, NativeEntryVerifiers, REVIEWED_FILES
from . import test_form_entries as entries
import time
from web_operation_agent.business.tools.contracts import BusinessMutationProposal
from web_operation_agent.execution.draft_handoff import field_identity
from web_operation_agent.state.identity import OperationContext, PrincipalContext
from web_operation_agent_yudao.writes.mutation_prefill import (
    YudaoMutationPrefill, _customer_choice_settled)

# --- test_draft_readback.py ---

class ProductPriceReadbackTests(unittest.TestCase):
    def test_only_exact_unique_product_and_reviewed_price_can_change(self):
        attrs = {"form_scope": "dialog:x", "form_instance": "live"}
        fields = [ElementRef("e1", "combobox", "", "input", 1,
                    {**attrs, "title": "明细第1行·产品名称", "selected_option": ""}),
                  ElementRef("e2", "spinbutton", "", "input", 1,
                    {**attrs, "title": "明细第1行·产品单价", "value": ""})]
        before = PageObservation(1, 1, "http://app.test/erp/sale/order", "", [], fields, "",
                                 page_route="/erp/sale/order", render_state="ready")
        after = replace(before, epoch=2, elements=[replace(e, epoch=2, attrs={**e.attrs,
            **({"selected_option": "Exact product"} if e.ref == "e1" else {"value": "12.50"})}) for e in fields])
        expected = [(field_identity(fields[0]), "Exact product")]
        context = NS(obs=after, operation=object(), page=NS(checkpoint=lambda: None), audit=lambda *a, **k: None)
        for rows, valid in [([{"name": "Exact product", "salePrice": 12.5}], True),
                            ([{"name": "Exact product", "salePrice": 99}], False),
                            ([{"name": "Exactproduct", "salePrice": 12.5}], False),
                            ([{"name": "Exact product", "salePrice": 12.5}] * 2, False)]:
            with self.subTest(rows=rows), patch("web_operation_agent_yudao.writes.draft_readback.BoundDataReads") as bound:
                bound.return_value._invoke.return_value = rows
                result = product_price_readback(context, before, expected, object())
                self.assertEqual(2 if valid else 1, len(result))
                if valid: self.assertEqual((field_identity(fields[1]), "12.5"), result[-1])
        with patch("web_operation_agent_yudao.writes.draft_readback.BoundDataReads") as bound:
            self.assertEqual(expected, product_price_readback(context, replace(before, page_route="/other"), expected, object()))
            self.assertEqual([], product_price_readback(context, before, [], object()))
            bound.assert_not_called()

    def test_distinct_el_form_item_props_on_erp_stock_in_and_sale_order(self):
        # Real Element Plus line tables bind distinct `:prop` keys (`0.productId` vs `0.productPrice`),
        # so matching the row's product combobox must not require `field` prop equality.
        attrs = {"form_scope": "dialog:add", "form_instance": "live"}
        fields = [
            ElementRef(
                "e1", "combobox", "", "input", 1,
                {**attrs, "field": "0.productId", "title": "明细第1行·产品名称", "selected_option": ""},
            ),
            ElementRef(
                "e2", "spinbutton", "", "input", 1,
                {**attrs, "field": "0.productPrice", "title": "明细第1行·产品单价", "value": ""},
            ),
        ]
        for route, price_field in [("/erp/stock/in", "minPrice"), ("/erp/sale/order", "salePrice")]:
            before = PageObservation(
                1, 1, f"http://app.test{route}", "", [], fields, "",
                page_route=route, render_state="ready",
            )
            after = replace(
                before,
                epoch=2,
                elements=[
                    replace(
                        e,
                        epoch=2,
                        attrs={
                            **e.attrs,
                            **({"selected_option": "南序变频器 VF-830"} if e.ref == "e1" else {"value": "1.00"}),
                        },
                    )
                    for e in fields
                ],
            )
            expected = [(field_identity(fields[0]), "南序变频器 VF-830")]
            context = NS(obs=after, operation=object(), page=NS(checkpoint=lambda: None), audit=lambda *a, **k: None)
            with self.subTest(route=route), patch("web_operation_agent_yudao.writes.draft_readback.BoundDataReads") as bound:
                bound.return_value._invoke.return_value = [{"name": "南序变频器 VF-830", price_field: 1}]
                result = product_price_readback(context, before, expected, object())
                self.assertEqual(2, len(result))
                self.assertEqual((field_identity(fields[1]), "1"), result[-1])
            # Wrong auto-filled price must still be rejected.
            with self.subTest(route=route, wrong_price=True), patch("web_operation_agent_yudao.writes.draft_readback.BoundDataReads") as bound:
                bound.return_value._invoke.return_value = [{"name": "南序变频器 VF-830", price_field: 99}]
                result = product_price_readback(context, before, expected, object())
                self.assertEqual(1, len(result))

# --- test_form_choices.py ---

class FormChoiceReads(unittest.TestCase):
    def setUp(self):
        fixture.FormsTests.setUp(self)
        self.calls = []
        self.rows = [{'dictType':'synthetic','value':'0','label':'普通'},
                     {'dictType':'other','value':'1','label':'不属于此字段'}]
        def get(path):
            self.calls.append(path)
            return self.rows
        self.verifier.client = SimpleNamespace(get=get)
        self.reader_choices = NativeFormChoices(self.verifier)
        self.fact = replace(self.reader.read(_PATH).fields[0], input_type='choice',
                            choice_source='dictionary', choice_reference='synthetic')

    def test_dictionary_read_is_fixed_actor_scoped_and_preserves_zero(self):
        choices = self.reader_choices(self.fact,self.state,self.context)
        self.assertEqual([(c.value,c.label) for c in choices],[('0','普通')])
        self.assertEqual(self.calls,['system/dict-data/simple-list'])
        self.verifier.allowed = False
        with self.assertRaises(BusinessToolRequestError):
            self.reader_choices(self.fact,self.state,self.context)
        self.assertEqual(len(self.calls),1)

    def test_invalid_values_duplicate_labels_and_overlarge_lists_are_not_declared(self):
        for rows in ([{'dictType':'synthetic','value':'1x','label':'普通'}],
                     [{'dictType':'synthetic','value':str(i),'label':'同名'} for i in range(2)],
                     [{'dictType':'synthetic','value':str(i),'label':str(i)} for i in range(51)]):
            self.rows = rows
            self.assertEqual(self.reader_choices(self.fact,self.state,self.context),())

    def test_relation_read_binds_exact_record_ids_and_rechecks_actor_after_read(self):
        self.rows = [{'id':17,'nickname':'合成负责人'}]
        fact = replace(self.fact,choice_source='users',choice_reference='')
        result = self.reader_choices(fact,self.state,self.context)
        self.assertEqual([(c.value,c.label) for c in result],[('17','合成负责人')])
        self.assertEqual(self.calls,['system/user/simple-list'])
        def changed(path):
            self.verifier.allowed = False
            return self.rows
        self.verifier.client.get = changed
        self.assertEqual(self.reader_choices(fact,self.state,self.context),())

    def test_denied_expired_and_failed_reads_preserve_distinct_error_types(self):
        for code, error in ((401, BusinessToolAuthenticationError),
                            (403, BusinessToolPermissionError), (503, BusinessToolUnavailableError)):
            def refused(path):
                raise YudaoReadRefused('synthetic refusal', code=code)
            self.verifier.client.get = refused
            with self.subTest(code=code), self.assertRaises(error):
                self.reader_choices(self.fact,self.state,self.context)

# --- test_form_open_actions.py ---

class NativeFormOpenTests(unittest.TestCase):
    setUp = entries.EntryTests.setUp
    creation = entries.CreationEntryTests.creation

    def admission(self, verifier=None, before=None, reference='customer-update:12'):
        verifier, before = verifier or self.verifier, before or self.before
        port = NativeEntryFormPort(NativeEntryVerifiers(verifier))
        entry = port.plan_entry(reference,before,context=self.context)
        actions = NativeFormOpenActions(port)
        intent = ActionIntent.create('click',{'ref':entry.control.ref},before,self.context)
        permit = actions.admit(intent,context=self.context,checkpoint=lambda:None)
        return actions,port,entry,intent,permit

    def test_navigation_verification_preserves_form_binding_for_one_acceptance(self):
        actions,port,entry,intent,permit=self.admission()
        self.assertEqual(permit.effect,ActionEffect.NAVIGATION)
        self.assertTrue(actions.verify(permit,intent,self.receipt,observation=self.after,
                                      context=self.context,checkpoint=lambda:None))
        self.assertIsNone(self.verifier._current)
        self.assertIsNotNone(self.verifier._planned)
        self.assertTrue(port.accept_entry(entry,self.before,self.receipt,self.after,context=self.context))
        self.assertIsNone(self.verifier._planned)
        self.assertFalse(actions.verify(permit,intent,self.receipt,observation=self.after,
                                       context=self.context,checkpoint=lambda:None))

    def test_creation_uses_its_own_review_and_consumes_only_on_form_acceptance(self):
        _,_,verifier,before,after=self.creation()
        actions,port,entry,intent,permit=self.admission(verifier,before,'customer-create')
        self.assertTrue(actions.verify(permit,intent,self.receipt,observation=after,
                                      context=self.context,checkpoint=lambda:None))
        self.assertTrue(port.accept_entry(entry,before,self.receipt,after,context=self.context))

    def test_reviewed_creation_query_location_is_preserved_and_cannot_switch_tabs(self):
        _,_,verifier,before,after=self.creation('project-create')
        before=replace(before,url=before.url+'?tabs=participate')
        after=replace(after,url=before.url)
        actions,port,entry,intent,permit=self.admission(verifier,before,'project-create')
        self.assertTrue(actions.verify(permit,intent,self.receipt,observation=after,
                                      context=self.context,checkpoint=lambda:None))
        self.assertFalse(actions.verify(permit,intent,self.receipt,
            observation=replace(after,url=after.url.replace('participate','owner')),
            context=self.context,checkpoint=lambda:None))

    def test_raw_click_fill_wrong_actor_and_wrong_turn_do_not_gain_entry_authority(self):
        actions=NativeFormOpenActions(self.port)
        intent=ActionIntent.create('click',{'ref':'e1'},self.before,self.context)
        self.assertFalse(actions.matches(intent))
        with self.assertRaises(ActionAdmissionRefused):
            actions.admit(intent,context=self.context,checkpoint=lambda:None)
        self.port.plan_entry('customer-update:12',self.before,context=self.context)
        self.assertFalse(actions.matches(ActionIntent.create('fill',{'ref':'e1','value':'Draft'},self.before,self.context)))
        for context in (replace(self.context,turn_id='other'),
                        replace(self.context,principal=replace(self.context.principal,actor_id='3'))):
            with self.subTest(context=context.turn_id),self.assertRaises(ActionAdmissionRefused):
                actions.admit(intent,context=context,checkpoint=lambda:None)

    def test_mounting_waits_on_original_receipt_and_mismatched_dialog_refuses(self):
        actions,_,_,intent,permit=self.admission()
        with self.assertRaises(ActionResultPending):
            actions.verify(permit,intent,self.receipt,observation=replace(self.before,epoch=2,elements=[]),
                           context=self.context,checkpoint=lambda:None)
        for after in (replace(self.after,record_route='/crm/customer/detail/13'),
                      replace(self.after,elements=[replace(e,attrs={**e.attrs,'form_instance':''}) for e in self.after.elements])):
            self.assertFalse(actions.verify(permit,intent,self.receipt,observation=after,
                                            context=self.context,checkpoint=lambda:None))

    def test_authority_and_review_are_rechecked_after_acknowledgement(self):
        actions,_,_,intent,permit=self.admission()
        self.client.level=2
        with self.assertRaises(BusinessToolPermissionError):
            actions.verify(permit,intent,self.receipt,observation=self.after,context=self.context,checkpoint=lambda:None)
        self.client.level=3;self.client.actor=3
        with self.assertRaises(BusinessToolIdentityError):
            actions.verify(permit,intent,self.receipt,observation=self.after,context=self.context,checkpoint=lambda:None)
        self.client.actor=2
        self.tree.resolve(REVIEWED_FILES[2]).write_text('<template>replaced</template>')
        with self.assertRaises(BusinessToolRequestError):
            actions.verify(permit,intent,self.receipt,observation=self.after,context=self.context,checkpoint=lambda:None)

    def test_failed_unguarded_or_other_receipt_never_verifies(self):
        actions,_,_,intent,permit=self.admission()
        for changes in ({'ok':False},{'write_guard_held':False},{'action':'observe'},
                        {'args_echo':{'ref':'other','epoch':1}},{'navigated':True}):
            with self.subTest(changes=changes):
                self.assertFalse(actions.verify(permit,intent,replace(self.receipt,**changes),
                    observation=self.after,context=self.context,checkpoint=lambda:None))

# --- test_mutation_prefill.py ---

class _Client:
    def __init__(self):
        self.rows = [{"id": 20, "name": "合成星河"}]

    def get(self, path, **kwargs):
        if path == "crm/customer/simple-list":
            return self.rows
        raise AssertionError(path)


class _Review:
    def permits(self, kind, path, control=""):
        return path == "/crm/contact" and kind in {"form_entry", "fields"}


def _context():
    now = int(time.time() * 1000)
    actor = PrincipalContext(1, "yudao", "1", "7", "9", "synthetic", now - 1000,
                             now + 60000, ("yudao.read", "yudao.write"))
    return OperationContext.create(actor, session_id="s", turn_id="t", operation_id="o",
                                   deadline_ms=now + 30000)


def _observation(route="/crm/contact"):
    return PageObservation(1, 1, "http://synthetic.invalid" + route, "CRM", [],
                           [ElementRef("e1", "button", "新增", "button", 1, {})],
                           "synthetic", render_state="ready", page_route=route)


def _proposal(context, **changes):
    body = {"name": "周思远", "mobile": "13911113332", "post": "项目协调员",
            "customerId": 20, "ownerUserId": 9}
    body.update(changes)
    return BusinessMutationProposal("crm_contact_create", {
        "body": body, "before": {}, "entity": "crm/contact", "actor": "9",
        "operation": "crm_contact_create", "choices": [],
        "relations": [{"entity": "crm/customer", "id": 20, "name": "合成星河"}]},
        "新建CRM 联系人资料", ("周思远",), "1" * 32,
        operation_context_digest=context.binding_digest)


def _form(customer="", owner="当前账号", parent=None):
    elements = [ElementRef("e1", "combobox", "客户名称", "input", 1,
                {"form_scope": "dialog", "form_instance": "one", "field_label": "客户名称",
                 "selected_option": customer}),
                ElementRef("e2", "combobox", "负责人", "input", 1,
                {"form_scope": "dialog", "form_instance": "one", "field_label": "负责人",
                 "selected_option": owner})]
    if parent is not None:
        elements.append(ElementRef("e3", "combobox", "直属上级", "input", 1,
            {"form_scope": "dialog", "form_instance": "one", "field_label": "直属上级",
             "selected_option": parent}))
    return PageObservation(1, 1, "http://synthetic.invalid/crm/contact", "CRM", [],
                           elements, "synthetic", render_state="ready", page_route="/crm/contact")


class YudaoMutationPrefillTests(unittest.TestCase):
    def setUp(self):
        self.context = _context()
        self.client = _Client()
        self.port = YudaoMutationPrefill(self.client, object(), _Review())

    def test_exact_actor_customer_and_visible_entry_offer(self):
        proposal = _proposal(self.context)
        offer = self.port.offer(proposal, context=self.context,
                                observation=_observation())
        self.assertEqual(offer.target, "/crm/contact#crm/customer/20")
        self.assertEqual(dict(offer.fields)["customer"], "合成星河")
        self.assertEqual(dict(offer.fields)["ownerUserId"], "9")

    def test_wrong_page_or_ambiguous_customer_never_offers(self):
        proposal = _proposal(self.context)
        self.assertIsNone(self.port.offer(proposal, context=self.context,
                                          observation=_observation("/crm/customer")))
        self.client.rows.append({"id": 21, "name": "合成星河"})
        self.assertIsNone(self.port.offer(proposal, context=self.context,
                                          observation=_observation()))

    def test_unmapped_effect_and_wrong_actor_never_offer(self):
        self.assertIsNone(self.port.offer(_proposal(self.context, email="new@example.test"),
                                          context=self.context, observation=_observation()))
        self.assertIsNone(self.port.offer(_proposal(self.context, ownerUserId=8),
                                          context=self.context, observation=_observation()))
        self.assertIsNone(self.port.offer(replace(_proposal(self.context),
                                                  targets=("其他联系人",)),
                                          context=self.context, observation=_observation()))

    def test_customer_choice_may_reveal_only_an_empty_parent(self):
        before = _form()
        key = field_identity(before.elements[0])
        self.assertTrue(_customer_choice_settled(before, _form("合成星河", parent=""),
                                                 key, "合成星河"))
        self.assertFalse(_customer_choice_settled(before, _form("合成星河", parent="林舟"),
                                                  key, "合成星河"))
        self.assertFalse(_customer_choice_settled(before, _form("合成星河", owner="其他账号",
                                                         parent=""), key, "合成星河"))


if __name__ == "__main__":
    unittest.main()
