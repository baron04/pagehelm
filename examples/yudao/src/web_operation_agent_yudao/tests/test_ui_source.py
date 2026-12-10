"""The admin UI's source, read for the facts the adapter takes from it."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from web_operation_agent_yudao.rules.ui_source import UiSource, _literal_column_labels, _shown_units, _query_choices

_PAGE = """<template>
  <el-table-column label="流程名称" prop="name" />
</template>
<script setup lang="ts">
import * as ProcessInstanceApi from '@/api/bpm/processInstance'
import { CategoryApi } from '@/api/bpm/category'
const getList = async () => {
  loading.value = true
  try {
    const data = await ProcessInstanceApi.getProcessInstanceMyPage(queryParams)
    list.value = data.list
  } finally {
    loading.value = false
  }
}
</script>
"""
_ITEMS = """<template>
  <el-table :data="formData">
    <el-table-column label="序号" type="index" width="60" />
    <el-table-column label="产品名称" min-width="180">
      <template #default="{ row, $index }">
        <el-form-item :prop="`${$index}.productId`"><el-select v-model="row.productId" /></el-form-item>
      </template>
    </el-table-column>
    <el-table-column label="数量" prop="count" min-width="140">
      <template #default="{ row }"><el-input-number v-model="row.count" /></template>
    </el-table-column>
  </el-table>
</template>
"""
_API = """import request from '@/config/axios'
export const getProcessInstanceMyPage = async (params: any) => {
  return await request.get({ url: '/bpm/process-instance/my-page', params })
}
"""


class UiSourceTests(unittest.TestCase):
    def test_search_options_are_owned_by_the_exact_form_field(self):
        form = '<el-form :model="queryParams"><el-form-item prop="stage"><el-select v-model="queryParams.stage"><el-option label="Not received" value="0" /><el-option label="Received" :value="2" /></el-select></el-form-item></el-form>'
        self.assertEqual(_query_choices('<template>' + form + '</template>', ''),
                         ((("stage", (("0", "Not received"), ("2", "Received"))),), ()))
        for invalid in (form.replace('queryParams.stage','formData.stage'),
                        form.replace('label="Received"','label="Received" v-if="allowed"'),
                        form.replace('value="0"','value="2"'), form + form):
            self.assertEqual(_query_choices('<template>' + invalid + '</template>', ''), ((), ()))
        unrelated = '<el-select v-model="queryParams.other"><el-option label="Wrong" value="9" /></el-select>'
        self.assertEqual(_query_choices('<template>' + unrelated + '</template>', ''), ((), ()))

    def test_query_choices_support_multiple_and_non_int_dict_helpers_without_touching_write_forms(self):
        from web_operation_agent_yudao.rules.ui_source import _compile_query_choices
        from web_operation_agent_yudao.writes.source_forms import _Template, _select_choices, _walk

        dictionary = (
            "export enum DICT_TYPE {\n"
            "  HRM_ATTENDANCE_LEAVE_TYPE = 'hrm_attendance_leave_type',\n"
            "  TRADE_AFTER_SALE_WAY = 'trade_after_sale_way',\n"
            "  INFRA_BOOLEAN_STRING = 'infra_boolean_string',\n"
            "}\n"
        )
        vue = """<template>
  <el-form :model="queryParams">
    <el-form-item label="请假类型" prop="types">
      <el-select v-model="queryParams.types" multiple clearable>
        <el-option v-for="item in getStrDictOptions(DICT_TYPE.HRM_ATTENDANCE_LEAVE_TYPE)" :key="item.value" :label="item.label" :value="item.value" />
      </el-select>
    </el-form-item>
    <el-form-item label="售后方式" prop="way">
      <el-select v-model="queryParams.way">
        <el-option v-for="dict in getDictOptions(DICT_TYPE.TRADE_AFTER_SALE_WAY)" :label="dict.label" :value="dict.value" />
      </el-select>
    </el-form-item>
    <el-form-item label="是否公开" prop="publicStatus">
      <el-select v-model="queryParams.publicStatus">
        <el-option v-for="dict in getBoolDictOptions(DICT_TYPE.INFRA_BOOLEAN_STRING)" :label="dict.label" :value="dict.value" />
      </el-select>
    </el-form-item>
    <el-form-item label="远程搜索" prop="remoteKey">
      <el-select v-model="queryParams.remoteKey" multiple remote>
        <el-option v-for="item in getStrDictOptions(DICT_TYPE.HRM_ATTENDANCE_LEAVE_TYPE)" :label="item.label" :value="item.value" />
      </el-select>
    </el-form-item>
  </el-form>
</template>
<script setup lang="ts">
import { DICT_TYPE, getStrDictOptions, getDictOptions, getBoolDictOptions } from '@/utils/dict'
</script>
"""
        choices, dicts, bool_fields = _compile_query_choices(vue, dictionary)
        self.assertEqual(choices, ())
        self.assertEqual(
            dicts,
            (
                ("types", "hrm_attendance_leave_type"),
                ("way", "trade_after_sale_way"),
                ("publicStatus", "infra_boolean_string"),
            ),
        )
        self.assertEqual(bool_fields, ("publicStatus",))
        self.assertEqual(_query_choices(vue, dictionary), (choices, dicts))

        # Write-form `_select_choices` must continue rejecting `multiple` and `getStrDictOptions`.
        parser = _Template()
        parser.feed(vue[:vue.index("<script")])
        parser.close()
        selects = [n for n, _ in _walk(parser.roots[0]) if n.tag == "el-select"]
        for ctrl in selects:
            self.assertIsNone(_select_choices(ctrl, vue, dictionary))

        # Duplicate prop must drop both `query_dicts` and `query_bool_fields`.
        dup_vue = vue.replace(
            "</el-form>",
            '  <el-form-item label="重复布尔" prop="publicStatus"><el-select v-model="queryParams.publicStatus">'
            '<el-option v-for="dict in getBoolDictOptions(DICT_TYPE.INFRA_BOOLEAN_STRING)" :label="dict.label" :value="dict.value" />'
            '</el-select></el-form-item>\n  </el-form>',
        )
        _dup_c, dup_d, dup_b = _compile_query_choices(dup_vue, dictionary)
        self.assertNotIn("publicStatus", dict(dup_d))
        self.assertNotIn("publicStatus", dup_b)

        # Wrapper delegating to a single child list component must propagate `query_dicts` and `query_bool_fields`.
        wrapper_vue = """<template><ChildList /></template>
<script setup lang="ts">
import ChildList from './ChildList.vue'
</script>
"""
        child_vue = vue.replace(
            "</script>",
            "import * as LeaveApi from '@/api/hrm/leave'\n"
            "const getList = async () => {\n"
            "  const data = await LeaveApi.getLeavePage(queryParams)\n"
            "  list.value = data.list\n"
            "}\n</script>",
        )
        leave_api = (
            "import request from '@/config/axios'\n"
            "export const getLeavePage = async (params: any) => {\n"
            "  return await request.get({ url: '/hrm/leave/page', params })\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "src"
            for rel, content in (
                ("utils/dict.ts", dictionary),
                ("router/modules/remaining.ts", ""),
                ("views/hrm/leave/index.vue", wrapper_vue),
                ("views/hrm/leave/ChildList.vue", child_vue),
                ("api/hrm/leave/index.ts", leave_api),
            ):
                p = src / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            compiled = UiSource.read(root)
        view = compiled.views["hrm/leave/index"]
        self.assertEqual(view.endpoint, "/hrm/leave/page")
        self.assertEqual(dict(view.query_dicts)["types"], "hrm_attendance_leave_type")
        self.assertEqual(view.query_bool_fields, ("publicStatus",))

    def test_line_dictionaries_are_column_bound_and_conflicts_remain_unresolved(self):
        table = '<el-table-column label="单位"><dict-tag :type="DICT_TYPE.UNIT" :value="row.measure" /></el-table-column>'
        status = '<el-table-column label="状态"><dict-tag :type="DICT_TYPE.STATUS" :value="scope.row.status" /></el-table-column>'
        outside = '<dict-tag :type="DICT_TYPE.UNIT" :value="row.unrelated" />'
        unknown = '<el-table-column label="未知"><dict-tag :type="DICT_TYPE.ABSENT" :value="row.unknown" /></el-table-column>'
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "src"
            for path, text in (("utils/dict.ts", "UNIT = 'line_unit'\nSTATUS = 'line_status'\nOTHER = 'other_status'"),
                               ("router/modules/remaining.ts", ""),
                               ("views/orders/detail/Items.vue", table + status + outside + unknown),
                               ("views/orders/detail/Other.vue", status.replace('DICT_TYPE.STATUS', 'DICT_TYPE.OTHER')),
                               ("views/orders-extra/Items.vue", table.replace('DICT_TYPE.UNIT', 'DICT_TYPE.OTHER'))):
                file = src / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(text, encoding="utf-8")
            source = UiSource.read(root)
        self.assertEqual(source.line_dicts("orders"), {"measure": "line_unit"})
        self.assertNotIn("unrelated", source.table_dicts["orders/detail/Items"])
        self.assertEqual(UiSource.none().line_dicts("orders"), {})

    def test_a_page_reads_the_list_its_get_list_awaits(self):
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "src"
            for path, text in ((src / "utils" / "dict.ts", ""),
                               (src / "router" / "modules" / "remaining.ts", ""),
                               (src / "views" / "bpm" / "processInstance" / "index.vue", _PAGE),
                               (src / "api" / "bpm" / "processInstance" / "index.ts", _API),
                               (src / "views" / "bpm" / "processInstance" / "ItemForm.vue", _ITEMS)):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            source = UiSource.read(root)
            view = source.views["bpm/processInstance/index"]
        self.assertEqual(view.endpoint, "/bpm/process-instance/my-page")
        # A line table's columns name the row fields their bodies bind.
        self.assertEqual(source.line_labels("bpm/processInstance"),
                         {"productId": "产品名称", "count": "数量"})
        self.assertEqual(view.columns, ("name",))
        self.assertEqual(view.column_labels, (("name", "流程名称"),))

    def test_named_loader_and_function_api_resolve_the_main_list(self):
        page = """<template><el-table :data="projectList" /></template>
<script setup lang="ts">
import * as ProjectApi from '@/api/pms/pm/project'
async function getProjectList() {
  const data = await ProjectApi.getProjectPage(queryParams)
  projectList.value = data.list
}
async function getFavoriteProjectList() {
  favoriteProjectList.value = await ProjectApi.getFavoriteProjectList()
}
</script>"""
        api = """export function getProjectPage(params: PageParam) {
  return request.get({ url: '/pms/pm/project/page', params })
}
export function getFavoriteProjectList() {
  return request.get({ url: '/pms/pm/project/favorite-list' })
}"""
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "src"
            for path, content in ((src / "utils/dict.ts", ""),
                                  (src / "router/modules/remaining.ts", ""),
                                  (src / "views/pms/pm/project/index.vue", page),
                                  (src / "api/pms/pm/project/index.ts", api)):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            source = UiSource.read(root)
        self.assertEqual(source.views["pms/pm/project/index"].endpoint,
                         "/pms/pm/project/page")

    def test_loader_follows_its_list_helper_past_a_conditional_detail_read(self):
        page = """<script setup lang="ts">
import * as DefinitionApi from '@/api/bpm/definition'
import * as ProcessApi from '@/api/bpm/process'
const getList = async () => {
  await getDefinitionList()
  if (copyId) await ProcessApi.getProcess(copyId)
}
const getDefinitionList = async () => {
  definitionList.value = await DefinitionApi.getDefinitionList({ suspensionState: 1 })
}
</script>"""
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "src"
            for path, content in ((src / "utils/dict.ts", ""),
                                  (src / "router/modules/remaining.ts", ""),
                                  (src / "views/bpm/process/index.vue", page),
                                  (src / "api/bpm/process/index.ts", """export const getProcess = (id) => {
  return request.get({ url: '/bpm/process/get' })
}"""),
                                  (src / "api/bpm/definition/index.ts", """export const getDefinitionList = () => {
  return request.get({ url: '/bpm/definition/list' })
}""")):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            source = UiSource.read(root)
        self.assertEqual(source.views["bpm/process/index"].endpoint,
                         "/bpm/definition/list")
        self.assertEqual(source.views["bpm/process/index"].fixed_params,
                         (("suspensionState", 1),))

    def test_load_named_other_than_get_list_can_supply_a_record_list(self):
        page = """<script setup lang="ts">
import * as InsuranceApi from '@/api/hrm/insurance'
async function init() {
  allRecords.value = (await InsuranceApi.getInsuranceRecordList()) || []
}
</script>"""
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "src"
            for path, content in ((src / "utils/dict.ts", ""),
                                  (src / "router/modules/remaining.ts", ""),
                                  (src / "views/hrm/insurance/index.vue", page),
                                  (src / "api/hrm/insurance/index.ts", """export const getInsuranceRecordList = () => {
  return request.get({ url: '/hrm/insurance/record/list' })
}""")):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            source = UiSource.read(root)
        self.assertEqual(source.views["hrm/insurance/index"].endpoint,
                         "/hrm/insurance/record/list")

    def test_single_local_list_component_supplies_wrapped_page(self):
        parent = """<template><ClockRecordList /></template>
<script setup lang="ts">
import ClockRecordList from './ClockRecordList.vue'
</script>"""
        child = """<template><el-table-column label="姓名" prop="name" /></template>
<script setup lang="ts">
import * as ClockApi from '@/api/hrm/clock'
async function getList() {
  list.value = (await ClockApi.getClockPage(queryParams)).list
}
</script>"""
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "src"
            for path, content in ((src / "utils/dict.ts", ""),
                                  (src / "router/modules/remaining.ts", ""),
                                  (src / "views/hrm/clock/index.vue", parent),
                                  (src / "views/hrm/clock/ClockRecordList.vue", child),
                                  (src / "api/hrm/clock/index.ts", """export const getClockPage = (params) => {
  return request.get({ url: '/hrm/clock/page', params })
}""")):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            source = UiSource.read(root)
        self.assertEqual(source.views["hrm/clock/index"].endpoint, "/hrm/clock/page")
        self.assertEqual(source.views["hrm/clock/index"].columns, ("name",))

    def test_a_columns_label_states_the_unit_only_of_a_value_shown_as_read(self):
        column = '<el-table-column label="价格（元）" prop="price" :formatter="erpPriceTableColumnFormatter" />'
        self.assertEqual(_shown_units(column), (("price", "元"),))
        self.assertEqual(_shown_units(column.replace("（元）", "(分)")), (("price", "分"),))
        # The page converts before showing, or renders the cell itself: the label is not
        # the unit of what was read.
        self.assertEqual(_shown_units(column.replace("erpPriceTableColumnFormatter", "fenToYuanFormat")), ())
        self.assertEqual(_shown_units('<el-table-column label="价格（元）" prop="price">'
                                      '<template #default="{ row }">{{ fenToYuan(row.price) }}</template>'
                                      '</el-table-column>'), ())
        # No unit in the label, a bound label, or two columns that disagree.
        self.assertEqual(_shown_units('<el-table-column label="价格" prop="price" />'), ())
        self.assertEqual(_shown_units('<el-table-column :label="caption" prop="price" />'), ())
        self.assertEqual(_shown_units(column + column.replace("（元）", "（分）")), ())

    def test_page_vocabulary_compiles_generic_vue_query_tabs_dicts_barrels_and_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src/utils").mkdir(parents=True)
            (root / "src/router/modules").mkdir(parents=True)
            (root / "src/views/demo/item/components").mkdir(parents=True)
            (root / "src/views/demo/item/detail").mkdir(parents=True)
            (root / "src/views/demo/inbox").mkdir(parents=True)

            (root / "src/utils/dict.ts").write_text(
                "export enum DICT_TYPE {\n"
                "  DEMO_STATUS = 'demo_status',\n"
                "  AUDIT_STATE = 'audit_state',\n"
                "  MODAL_ONLY = 'modal_only',\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "src/views/demo/item/constants.ts").write_text(
                "export const TYPE_OPTIONS = [\n"
                "  { label: '采购单', value: 1 },\n"
                "  { label: '退货单', value: 2 },\n"
                "]\n",
                encoding="utf-8",
            )
            (root / "src/views/demo/item/item.data.ts").write_text(
                "import { TYPE_OPTIONS } from './constants'\n"
                "const crudSchemas = reactive([\n"
                "  {\n"
                "    label: '审批阶段',\n"
                "    field: 'auditState',\n"
                "    isSearch: true,\n"
                "    dictType: DICT_TYPE.AUDIT_STATE,\n"
                "    search: { component: 'Select', componentProps: { options: TYPE_OPTIONS } },\n"
                "    form: { componentProps: { disabled: true } },\n"
                "  },\n"
                "  { label: '弹窗表单项', field: 'secret', isTable: false },\n"
                "])\n"
                "export const { allSchemas } = useCrudSchemas(crudSchemas)\n",
                encoding="utf-8",
            )
            (root / "src/views/demo/item/components/ItemTableCols.vue").write_text(
                "<template><el-table-column label=\"客户名称：\" prop=\"customerName\" /></template>\n",
                encoding="utf-8",
            )
            (root / "src/views/demo/item/components/ItemForm.vue").write_text(
                "<template><el-form :model=\"formData\"><el-form-item label=\"不该泄漏字段\" /></el-form></template>\n"
                "<script setup lang=\"ts\">import { DICT_TYPE } from '@/utils/dict'\nconst x = DICT_TYPE.MODAL_ONLY</script>\n",
                encoding="utf-8",
            )
            (root / "src/views/demo/item/components/index.ts").write_text(
                "export { default as ItemTableCols } from './ItemTableCols.vue'\n"
                "export { default as ItemForm } from './ItemForm.vue'\n",
                encoding="utf-8",
            )
            (root / "src/views/demo/item/index.vue").write_text(
                "<template>\n"
                "  <el-form :model=\"queryParams\">\n"
                "    <el-form-item label=\"状态：\">\n"
                "      <el-select v-model=\"queryParams.status\">\n"
                "        <el-option label=\"待审核\" value=\"0\" />\n"
                "        <el-option v-for=\"opt in dynamicFilter\" :key=\"opt.value\" :label=\"opt.label\" :value=\"opt.value\" />\n"
                "      </el-select>\n"
                "    </el-form-item>\n"
                "    <el-radio-group v-model=\"queryParams.enabled\">\n"
                "      <el-radio label=\"1\">启用</el-radio>\n"
                "    </el-radio-group>\n"
                "  </el-form>\n"
                "  <el-tabs><el-tab-pane label=\"全部记录\" /></el-tabs>\n"
                "  <el-table><ItemTableCols /></el-table>\n"
                "  <Dialog v-model=\"open\"><el-form :model=\"formData\"><el-form-item label=\"弹窗字段\" /></el-form></Dialog>\n"
                "</template>\n"
                "<script setup lang=\"ts\">\n"
                "import { ItemTableCols, ItemForm } from './components'\n"
                "import { allSchemas } from './item.data'\n"
                "const dynamicFilter = [{ label: '按时间', value: 'time' }]\n"
                "</script>\n",
                encoding="utf-8",
            )
            (root / "src/views/demo/item/detail/index.vue").write_text(
                "<template>\n"
                "  <el-descriptions><el-descriptions-item label=\"负责人：\" /></el-descriptions>\n"
                "  <el-tabs><el-tab-pane label=\"跟进日志\" /></el-tabs>\n"
                "</template>\n",
                encoding="utf-8",
            )
            (root / "src/views/demo/inbox/index.vue").write_text(
                "<template><el-table-column label=\"通知类型\" prop=\"type\" /></template>\n",
                encoding="utf-8",
            )
            (root / "src/router/modules/remaining.ts").write_text(
                "import { Layout } from '@/utils/routerHelper'\n"
                "const remainingRouter: AppRouteRecordRaw[] = [\n"
                "  {\n"
                "    path: '/demo',\n"
                "    component: Layout,\n"
                "    children: [\n"
                "      {\n"
                "        path: 'item/detail/:id(\\\\d+)',\n"
                "        component: () => import('@/views/demo/item/detail/index.vue'),\n"
                "        meta: { activeMenu: '/demo/item' },\n"
                "      },\n"
                "    ],\n"
                "  },\n"
                "  {\n"
                "    path: '/personal-inbox',\n"
                "    component: () => import('@/views/demo/inbox/index.vue'),\n"
                "    meta: { hidden: true },\n"
                "  },\n"
                "]\n"
                "export default remainingRouter\n",
                encoding="utf-8",
            )

            source = UiSource.read(root)
            vocab = source.page_vocabulary(
                "demo/item/index",
                route="/demo/item",
                dict_labels={"audit_state": [("0", "审核中"), ("1", "审核完成")]},
                dict_names={"audit_state": "审批状态"},
            )
            for expected in (
                "客户名称",
                "审批阶段",
                "采购单",
                "退货单",
                "状态",
                "待审核",
                "按时间",
                "启用",
                "全部记录",
                "负责人",
                "跟进日志",
                "审批状态",
                "审核中",
                "审核完成",
            ):
                self.assertIn(expected, vocab)
            for forbidden in ("不该泄漏字段", "弹窗字段", "弹窗表单项", "1"):
                self.assertNotIn(forbidden, vocab)

            detail_vocab = source.page_vocabulary("", route="/demo/item/detail/42")
            self.assertIn("负责人", detail_vocab)
            self.assertIn("跟进日志", detail_vocab)
            inbox_vocab = source.page_vocabulary("", route="/personal-inbox")
            self.assertEqual(inbox_vocab, ("通知类型",))


if __name__ == "__main__":
    unittest.main()

    def test_column_vocabulary_requires_unique_literal_bindings(self):
        source = '<el-table-column prop="totalPrice" label="含税金额" :formatter="formatter" />'
        self.assertEqual(_literal_column_labels(source), (("totalPrice", "含税金额"),))
        for attrs in ('prop="a" :label="caption"', ':prop="field" label="金额"',
                      'prop="a" label="金额" v-bind="attrs"'):
            self.assertEqual(_literal_column_labels(f'<el-table-column {attrs} />'), ())
        self.assertEqual(_literal_column_labels(source + source.replace('totalPrice', 'taxPrice')), ())
        self.assertEqual(_literal_column_labels(source + source.replace('含税金额', '税额')), ())
