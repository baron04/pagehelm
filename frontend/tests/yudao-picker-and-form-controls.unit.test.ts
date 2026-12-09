import {beforeEach, describe, expect, it} from 'vitest'
// @ts-expect-error Framework-free application modules are served separately from the Runtime.
import {readElementPageControl} from '../src/integrations/yudao/page-facts.js'
// @ts-expect-error Framework-free application modules are served separately from the Runtime.
import {acceptReadSource} from '../src/integrations/yudao/form-surface.js'
// @ts-expect-error Framework-free Element Plus adapter module.
import {readElFormFacets, readElFormModel} from '../src/integrations/element-plus/form.js'
import {hydrateFormFacts} from '../src/runtime/pageModel'
import {createRedactor} from '../src/runtime/redaction'

function mockBox(root: Element) {
  for (const el of [root, ...root.querySelectorAll('*')]) {
    ;(el as HTMLElement).getBoundingClientRect = () => ({width: 80, height: 28, top: 0, left: 0, right: 80, bottom: 28} as DOMRect)
  }
}

describe('Yudao picker dialog and Element Plus form controls', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
  })

  it('D4: accepts non-simple business view list reads and rejects simple-list endpoints', () => {
    expect(acceptReadSource('/admin-api/oa/task/published-page')).toBe(true)
    expect(acceptReadSource('/admin-api/oa/task/received-page')).toBe(true)
    expect(acceptReadSource('/admin-api/oa/schedule/my-page')).toBe(true)
    expect(acceptReadSource('/admin-api/bpm/task/todo-page')).toBe(true)
    expect(acceptReadSource('/admin-api/system/user/simple-list')).toBe(false)
    expect(acceptReadSource('/admin-api/product/brand/list-all-simple')).toBe(false)
  })

  it('D5: classifies picker dialog query inputs and search buttons as query controls while excluding permission dialogs', () => {
    const outer = document.createElement('div')
    outer.className = 'el-dialog'
    outer.setAttribute('role', 'dialog')
    outer.innerHTML = '<div class="el-dialog__header">新建任务</div>'
    document.body.append(outer)
    mockBox(outer)

    const dialog = document.createElement('div')
    dialog.className = 'el-dialog'
    dialog.setAttribute('role', 'dialog')
    dialog.innerHTML = `
      <div class="el-dialog__header">人员选择</div>
      <form class="el-form el-form--inline">
        <div class="el-form-item">
          <label class="el-form-item__label">用户名称</label>
          <input class="el-input__inner" type="text" placeholder="请输入用户名称" />
        </div>
        <button type="button" class="el-button">搜索</button>
        <button type="button" class="el-button">重置</button>
      </form>
      <div class="el-table"><table><tbody><tr><td>张三</td></tr></tbody></table></div>
      <div class="el-dialog__footer">
        <button type="button" class="el-button el-button--primary">确定</button>
      </div>
    `
    document.body.append(dialog)
    mockBox(dialog)

    const input = dialog.querySelector('input')!
    const searchBtn = dialog.querySelectorAll('form button')[0]!
    const resetBtn = dialog.querySelectorAll('form button')[1]!
    const confirmBtn = dialog.querySelector('.el-dialog__footer button')!

    expect(readElementPageControl(input)).toEqual({kind: 'query'})
    expect(readElementPageControl(searchBtn)).toEqual({kind: 'query'})
    expect(readElementPageControl(resetBtn)).toEqual({kind: 'query'})
    expect(readElementPageControl(confirmBtn)).toEqual({kind: 'picker_confirm'})

    // Permission / assignment dialogs must NOT be classified as pickers
    dialog.querySelector('.el-dialog__header')!.textContent = '分配角色权限'
    expect(readElementPageControl(input)).not.toEqual({kind: 'query'})
    expect(readElementPageControl(confirmBtn)).not.toEqual({kind: 'picker_confirm'})
  })

  it('D6: reads el-radio-button.is-active, el-checkbox-button.is-checked, and el-switch states cleanly', () => {
    const form = document.createElement('form')
    form.className = 'el-form'
    form.innerHTML = `
      <div class="el-form-item">
        <label class="el-form-item__label">展示方式</label>
        <div class="el-radio-group" role="radiogroup">
          <label class="el-radio-button is-active"><input type="radio" value="1" checked /><span>卡片</span></label>
          <label class="el-radio-button"><input type="radio" value="2" /><span>列表</span></label>
        </div>
      </div>
      <div class="el-form-item">
        <label class="el-form-item__label">配送方式</label>
        <div class="el-checkbox-group">
          <label class="el-checkbox-button is-checked"><input type="checkbox" value="1" checked /><span>快递发货</span></label>
          <label class="el-checkbox-button"><input type="checkbox" value="2" /><span>门店自提</span></label>
        </div>
      </div>
      <div class="el-form-item">
        <label class="el-form-item__label">允许预定</label>
        <div class="el-switch is-checked" role="switch" aria-checked="true"><input type="checkbox" checked /></div>
      </div>
    `
    document.body.append(form)
    mockBox(form)

    const facets = readElFormFacets(form)
    expect(facets).toEqual([
      {kind: 'filter', name: '展示方式'},
      {kind: 'filter', name: '配送方式'},
      {kind: 'filter', name: '允许预定'},
    ])

    // radio.ts closest('label') fallback for Element Plus radio-button without aria-label
    const inputs = [...form.querySelectorAll<HTMLInputElement>('.el-radio-button input')]
    const hydrated = hydrateFormFacts(
      inputs.map((_, i) => ({ref: `e${i + 1}`, role: 'radio', name: '', tag: 'input', epoch: 1, attrs: {}})),
      {},
      (_m, idx) => inputs[idx - 1],
      createRedactor(),
    )
    const rg = hydrated.find(el => el.role === 'radiogroup')
    expect(rg).toBeDefined()
    expect(rg?.attrs.value).toBe('卡片')
    expect(JSON.parse(rg!.attrs.radio_options!)).toEqual([
      {label: '卡片', value: '1'},
      {label: '列表', value: '2'},
    ])

    // Verify readElFormModel returns clean display values via shownInFormItem
    const items = [...form.querySelectorAll('.el-form-item')]
    const fakeFormInst = {
      type: {name: 'ElForm'},
      props: {model: {mode: 1, deliveryTypes: [1], allowBooking: true}},
      subTree: {
        children: items.map((el, i) => ({
          component: {
            type: {name: 'ElFormItem'},
            props: {prop: ['mode', 'deliveryTypes', 'allowBooking'][i]},
            subTree: {el},
          },
        })),
      },
    }
    const model = readElFormModel(form, {
      findComponent: () => ({instance: fakeFormInst}),
      readSource: () => undefined,
    })
    expect(
      Object.fromEntries(model?.items.map((x: {prop: string; display: string}) => [x.prop, x.display]) ?? []),
    ).toEqual({
      mode: '卡片',
      deliveryTypes: '快递发货',
      allowBooking: '开启',
    })
  })

  it('D5 nested: classifies controls inside a picker dialog mounted within a parent el-form', () => {
    const parentDialog = document.createElement('div')
    parentDialog.setAttribute('role', 'dialog')
    parentDialog.className = 'el-dialog'
    parentDialog.innerHTML = `
      <div class="el-dialog__header"><span class="el-dialog__title">新增工单</span></div>
      <form class="el-form">
        <div class="el-form-item is-required"><label class="el-form-item__label">工单编码</label><input /></div>
      </form>
    `
    // Vue mounts child dialog components via createElement inside parent el-form (nested <form> exists in live DOM)
    const nested = document.createElement('div')
    nested.setAttribute('role', 'dialog')
    nested.className = 'el-dialog'
    nested.id = 'nested-picker'
    nested.innerHTML = `
      <div class="el-dialog__header"><span class="el-dialog__title">物料产品选择</span></div>
      <form class="el-form el-form--inline">
        <div class="el-form-item">
          <input id="nested-name" type="text" placeholder="请输入物料名称" />
        </div>
        <button id="nested-search" type="button">搜索</button>
      </form>
      <div class="el-table">
        <div class="el-table__body-wrapper">
          <table><tbody><tr><td><label class="el-radio"><input id="nested-row" type="radio" /></label></td></tr></tbody></table>
        </div>
      </div>
      <div class="el-dialog__footer">
        <button id="nested-ok" type="button">确 定</button>
      </div>
    `
    parentDialog.querySelector('form.el-form')!.append(nested)
    document.body.append(parentDialog)
    mockBox(parentDialog)

    expect(readElementPageControl(document.getElementById('nested-ok')!)).toEqual({kind: 'picker_confirm'})
    expect(readElementPageControl(document.getElementById('nested-row')!)).toEqual({kind: 'picker_row'})
    expect(readElementPageControl(document.getElementById('nested-name')!)).toEqual({kind: 'query'})
    expect(readElementPageControl(document.getElementById('nested-search')!)).toEqual({kind: 'query'})
  })
})
