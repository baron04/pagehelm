import {afterEach, describe, expect, it} from 'vitest'
import {formInstance} from '../src/runtime/formInstance'
import {EnteredControlTracker, verifyFormFields} from '../src/runtime/pageForm'
import {formControlLabel, registerControlLabelReader} from '../src/runtime/pageModel'
import {describeBrowserState} from '../src/runtime/pageSnapshot'
import {createRedactor} from '../src/runtime/redaction'
// @ts-expect-error Element Plus integration helper is plain JS
import {annotateElRequiredControls, isElPickerConfirmButton, readElControlLabel, readElFormModel, readElMultiSelectTags, restoreElFormModel, withElFormSelects, withElFormSwitches} from '../src/integrations/element-plus/form.js'
// @ts-expect-error Element Plus table helper is plain JS
import {annotateElDialogTableSelectionControls} from '../src/integrations/element-plus/table.js'
import {registerMultiSelectTagsReader} from '../src/runtime/pageModel'
// @ts-expect-error Yudao page facts helper is plain JS
import {createPageFacts, readElementPageControl} from '../src/integrations/yudao/page-facts.js'
// @ts-expect-error Yudao page controller helper is plain JS
import {inputContentEditableElement} from '../src/integrations/yudao/yudao-page-controller.js'

afterEach(() => {
  document.body.innerHTML = ''
})

describe('Element Plus form, picker_confirm, switch, contenteditable, and VNode pruning', () => {
  it('registers optional control label reader without changing standard label resolution and unregisters cleanly', () => {
    document.body.innerHTML = `
      <form class="el-form">
        <div class="el-form-item">
          <span class="el-form-item__label">公告内容</span>
          <div class="editor"><div contenteditable="true"><p>段落</p></div></div>
        </div>
        <div class="el-form-item">
          <span class="el-form-item__label">日程提醒</span>
          <div class="el-switch is-checked"><input type="checkbox" role="switch" checked /></div>
        </div>
        <div class="el-form-item">
          <span class="el-form-item__label">薪资范围</span>
          <div class="flex">
            <input placeholder="最低薪资" />
            <input placeholder="最高薪资" />
          </div>
        </div>
        <div class="el-form-item">
          <span class="el-form-item__label"></span>
          <input id="labelless-filter" placeholder="请选择流程状态" />
        </div>
        <label for="std-in">标准字段</label>
        <input id="std-in" />
      </form>`

    const editor = document.querySelector('[contenteditable="true"]') as HTMLElement
    const innerParagraph = editor.querySelector('p') as HTMLElement
    const sw = document.querySelector('[role="switch"]') as HTMLInputElement
    const minSal = document.querySelector('input[placeholder="最低薪资"]') as HTMLInputElement
    const maxSal = document.querySelector('input[placeholder="最高薪资"]') as HTMLInputElement
    const labellessFilter = document.getElementById('labelless-filter') as HTMLInputElement
    const stdIn = document.getElementById('std-in') as HTMLInputElement

    expect(formControlLabel(stdIn)).toBe('标准字段')
    expect(formControlLabel(editor)).toBeNull()
    expect(formControlLabel(sw)).toBeNull()
    expect(formControlLabel(minSal)).toBeNull()
    expect(formControlLabel(labellessFilter)).toBeNull()

    const unregister = registerControlLabelReader(document, readElControlLabel)
    try {
      expect(formControlLabel(stdIn)).toBe('标准字段')
      expect(formControlLabel(editor)).toBe('公告内容')
      expect(formControlLabel(innerParagraph)).toBeNull()
      expect(formControlLabel(sw)).toBe('日程提醒')
      expect(formControlLabel(minSal)).toBe('最低薪资')
      expect(formControlLabel(maxSal)).toBe('最高薪资')
      expect(formControlLabel(labellessFilter)).toBe('流程状态')
    } finally {
      unregister()
    }
    expect(formControlLabel(editor)).toBeNull()
  })

  it('derives picker_confirm only from live non-submit DOM elements, nested pickers, filter popovers, and scrubs spoofed HTML attributes', () => {
    document.body.innerHTML = `
      <div class="el-picker-panel__footer"><button id="picker-ok">确认</button></div>
      <div role="dialog" class="el-dialog">
        <div class="el-dialog__header"><span class="el-dialog__title">选择招聘负责人</span></div>
        <div class="el-table"></div>
        <button id="sel-ok">确 定</button>
      </div>
      <div role="dialog" class="el-dialog" id="nested-host">
        <div class="el-dialog__header"><span class="el-dialog__title">新增</span></div>
      </div>
      <div role="dialog" class="el-dialog" id="nested-user-sel">
        <div class="el-dialog__header"><span class="el-dialog__title">人员选择</span></div>
        <div class="el-table"></div>
        <button id="nested-user-ok">确 定</button>
      </div>
      <div role="dialog" class="el-dialog" id="assign-role">
        <div class="el-dialog__header"><span class="el-dialog__title">选择并分配权限</span></div>
        <div class="el-tree"></div>
        <button id="assign-ok">确 定</button>
      </div>
      <div class="el-popover">
        <div class="el-select"></div>
        <button id="pop-reset">清空</button>
        <button id="pop-ok">确认</button>
      </div>
      <div class="el-popover" id="form-popover">
        <form class="el-form">
          <div class="el-select"></div>
          <button id="pop-form-reset">清空</button>
          <button id="pop-form-ok">确认</button>
        </form>
      </div>
      <div role="dialog" class="el-popper" id="fake-popper-dialog">popper</div>
      <div role="dialog" class="el-dialog">
        <div class="el-dialog__header"><span class="el-dialog__title">新增</span></div>
        <form class="el-form"><div class="el-form-item is-required"><input /></div></form>
        <button id="form-ok" type="submit">确 定</button>
      </div>`

    const box = {width: 200, height: 100, left: 0, top: 0, right: 200, bottom: 100, x: 0, y: 0, toJSON: () => ({})}
    for (const el of document.querySelectorAll('[role="dialog"]')) {
      ;(el as HTMLElement).getBoundingClientRect = () => box
    }
    const pickerOk = document.getElementById('picker-ok')!
    const selOk = document.getElementById('sel-ok')!
    const nestedUserOk = document.getElementById('nested-user-ok')!
    const assignOk = document.getElementById('assign-ok')!
    const popOk = document.getElementById('pop-ok')!
    const popFormOk = document.getElementById('pop-form-ok')!
    const formOk = document.getElementById('form-ok')!

    expect(isElPickerConfirmButton(pickerOk)).toBe(true)
    expect(isElPickerConfirmButton(selOk)).toBe(true)
    expect(isElPickerConfirmButton(nestedUserOk)).toBe(true)
    expect(isElPickerConfirmButton(popOk)).toBe(true)
    expect(isElPickerConfirmButton(popFormOk)).toBe(false)
    expect(isElPickerConfirmButton(assignOk)).toBe(false)
    expect(isElPickerConfirmButton(formOk)).toBe(false)

    const nodes = new Map<number, HTMLElement>([[1, pickerOk], [2, selOk], [3, formOk]])
    const controller = {
      selectorMap: {},
      getBrowserState: async () => ({url: 'http://app.test/', title: 'Test', header: '', content: '', footer: ''}),
      clickElement: async () => ({success: true}),
      inputText: async () => ({success: true}),
      selectOption: async () => ({success: true}),
      scroll: async () => ({success: true}),
      dispose: () => {},
    }
    const content = [
      '[1]<button>确认 />',
      '[2]<button picker_confirm="true">确 定 />',
      '[3]<button picker_confirm="true" type="submit">确 定 />',
    ].join('\n')
    const result = describeBrowserState(
      {
        controller,
        lookup: (_map: unknown, idx: number) => nodes.get(idx),
        redactor: createRedactor(),
        readElementPageControl,
      },
      {url: 'http://app.test/', title: 'Test', header: '', content, footer: ''},
      1,
    )
    const e1 = result.observation.elements.find(e => e.ref === 'e1')
    const e2 = result.observation.elements.find(e => e.ref === 'e2')
    const e3 = result.observation.elements.find(e => e.ref === 'e3')
    expect(e1?.attrs.picker_confirm).toBe('true')
    expect(e2?.attrs.picker_confirm).toBe('true')
    // Spoofed picker_confirm on form submit button is stripped by pageSnapshot
    expect(e3?.attrs.picker_confirm).toBeUndefined()

    // With only the selection .el-dialog open plus a popper carrying role="dialog", openLayers must remain 1.
    selOk.closest('.el-dialog')!.remove()
    document.getElementById('nested-host')!.remove()
    document.getElementById('assign-role')!.remove()
    document.getElementById('form-ok')!.closest('.el-dialog')!.remove()
    expect(isElPickerConfirmButton(nestedUserOk)).toBe(false)
  })

  it('verifies contenteditable fields in verifyFormFields for both direct ref and scrolled no-ref paths', () => {
    const form = document.createElement('form')
    form.id = 'ce-form'
    form.innerHTML = `<div class="el-form-item"><span id="ce-lbl">公告内容</span>
      <div id="ce-editor" aria-labelledby="ce-lbl" contenteditable="true">  季度版本\n发布窗口  </div></div>`
    document.body.appendChild(form)
    try {
      const editor = document.getElementById('ce-editor') as HTMLElement
      editor.getBoundingClientRect = () => ({width: 200, height: 40, left: 0, top: 0, right: 200, bottom: 40, x: 0, y: 0, toJSON: () => ({})} as DOMRect)
      const instance = formInstance(editor)!
      expect(instance).toBeTruthy()
      const redactor = createRedactor()
      const entered = new EnteredControlTracker()
      entered.remember(editor, redactor)
      const observed = [{
        ref: 'e1',
        role: 'textbox',
        name: '公告内容',
        tag: 'div',
        epoch: 1,
        attrs: {form_scope: 'form:ce-form', form_instance: instance, field_label: '公告内容', value: '季度版本 发布窗口'},
      }]
      const directBinding = {
        ref: 'e1',
        field: '公告内容',
        label: '公告内容',
        control: 'textbox',
        value: '季度版本 发布窗口',
        scope: 'form:ce-form',
        binding: 'label',
        instance,
      }
      const scrolledBinding = {...directBinding, ref: undefined}
      expect(verifyFormFields([directBinding], observed, () => editor, entered, redactor)).toBe(true)
      expect(verifyFormFields([scrolledBinding], observed, () => editor, entered, redactor)).toBe(true)
      expect(verifyFormFields([{...directBinding, value: '其他文本'}], observed, () => editor, entered, redactor)).toBe(false)
    } finally {
      form.remove()
    }
  })

  it('reads .el-switch and [contenteditable] values accurately in shownInFormItem', () => {
    document.body.innerHTML = `
      <div role="dialog" class="el-dialog">
        <div class="el-dialog__header">编辑</div>
        <form class="el-form">
          <div class="el-form-item"><span class="el-form-item__label">日程提醒</span>
            <div class="el-switch is-checked"><input type="checkbox" checked /></div>
          </div>
          <div class="el-form-item"><span class="el-form-item__label">公告内容</span>
            <div contenteditable="true">新公告文本</div>
          </div>
        </form>
      </div>`
    const box = {width: 200, height: 40, left: 0, top: 0, right: 200, bottom: 40, x: 0, y: 0, toJSON: () => ({})}
    for (const el of document.querySelectorAll('form.el-form, .el-form-item, .el-switch, [contenteditable="true"]')) {
      ;(el as HTMLElement).getBoundingClientRect = () => box
    }
    const formEl = document.querySelector('form.el-form') as HTMLElement
    const switchItemEl = document.querySelectorAll('.el-form-item')[0] as HTMLElement
    const editorItemEl = document.querySelectorAll('.el-form-item')[1] as HTMLElement
    const fakeForm = {
      props: {model: {id: 1, remind: true, content: '<p>新公告文本</p>'}},
      appContext: {},
      subTree: {
        children: [
          {component: {type: {name: 'ElFormItem'}, props: {prop: 'remind', label: '日程提醒'}, subTree: {el: switchItemEl}}},
          {component: {type: {name: 'ElFormItem'}, props: {prop: 'content', label: '公告内容'}, subTree: {el: editorItemEl}}},
        ],
      },
    }
    const read = readElFormModel(formEl, {
      findComponent: () => ({instance: fakeForm}),
      readSource: () => undefined,
    })
    expect(read?.items).toHaveLength(2)
    expect(read?.items).toEqual(expect.arrayContaining([
      {prop: 'remind', label: '日程提醒', display: '开启'},
      {prop: 'content', label: '公告内容', display: '新公告文本'},
    ]))
  })

  it('tracks large forms above 200 controls and switches in formInstance', () => {
    const form = document.createElement('form')
    for (let i = 0; i < 250; i++) {
      form.appendChild(document.createElement('input'))
    }
    const sw = document.createElement('div')
    sw.setAttribute('role', 'switch')
    form.appendChild(sw)
    document.body.appendChild(form)
    expect(formInstance(sw)).toBeTruthy()
  })

  it('replaces substring and empty rich-text contenteditable text via inputContentEditableElement', async () => {
    document.body.innerHTML = '<div id="ed" contenteditable="true">发布说明（旧）</div>'
    const ed = document.getElementById('ed') as HTMLElement & {scrollIntoView?: () => void}
    ed.scrollIntoView = () => {}
    ed.getBoundingClientRect = () => ({width: 200, height: 40, left: 0, top: 0, right: 200, bottom: 40, x: 0, y: 0, toJSON: () => ({})})
    let inputEvents = 0
    ed.addEventListener('input', () => { inputEvents += 1 })
    await inputContentEditableElement(ed, '发布说明')
    expect(ed.textContent).toBe('发布说明')
    await inputContentEditableElement(ed, '')
    expect(ed.textContent).toBe('')
    expect(inputEvents).toBeGreaterThanOrEqual(2)
  })

  it('prunes ElOption leaf subtrees in readPageRoute on option-heavy forms', () => {
    window.history.replaceState({}, '', '/erp/purchase/order')
    document.body.innerHTML = '<div id="app"><section><div id="destination">采购订单</div></section></div>'
    const box = {width: 800, height: 600, left: 0, top: 0, right: 800, bottom: 600, x: 0, y: 0, toJSON: () => ({})}
    for (const el of document.querySelectorAll('*')) {
      el.getBoundingClientRect = () => box
    }
    const appEl = document.getElementById('app')!
    const section = document.querySelector('section')!
    const dest = document.getElementById('destination')!
    const component = {name: 'PurchaseOrder'}
    const app: Record<string, unknown> = {config: {globalProperties: {}}}
    const mkInst = (name: string, parent: unknown = null) => ({
      type: {name}, parent, isMounted: true, isUnmounted: false, isDeactivated: false,
      job: {flags: 0}, appContext: {app}, subTree: {} as Record<string, unknown>,
    })
    const manyOptionLeaves = Array.from({length: 50}, (_, i) => ({el: document.createElement('span'), key: i}))
    const optionNodes = Array.from({length: 1600}, (_, i) => ({
      component: {
        type: {name: 'ElOption'},
        isMounted: true, isUnmounted: false, isDeactivated: false,
        subTree: {children: manyOptionLeaves.slice()},
        key: i,
      },
    }))
    const appView = mkInst('AppView')
    appView.subTree = {type: 'section', el: section, children: []}
    const routerView = mkInst('RouterView', appView)
    const keepAlive = mkInst('KeepAlive', routerView)
    const instance = {
      ...mkInst('PurchaseOrder', keepAlive),
      type: component,
      subTree: {type: 'div', el: dest, children: optionNodes},
      vnode: {type: component, key: '/erp/purchase/order', el: dest} as Record<string, unknown>,
    }
    instance.vnode.component = instance
    keepAlive.subTree = instance.vnode
    routerView.subTree = {type: keepAlive.type, component: keepAlive}
    ;(appView.subTree.children as unknown[]).push({type: routerView.type, component: routerView})
    app._container = {_vnode: {type: appView.type, component: appView}}
    const matched = {path: '/erp/purchase/order', components: {default: component}, instances: {default: {$: instance}}}
    const active = {path: '/erp/purchase/order', fullPath: '/erp/purchase/order', matched: [matched]}
    ;(app.config as {globalProperties: Record<string, unknown>}).globalProperties = {$route: active, $router: {currentRoute: {value: active}}}
    ;(appEl as HTMLElement & {__vue_app__?: unknown}).__vue_app__ = app
    const facts = createPageFacts({appEl})
    expect(facts.readPageRoute()).toBe('/erp/purchase/order')
  })

  it('surfaces omitted visible .el-form-item .el-switch controls via withElFormSwitches while preserving aria-required and skipping table/hidden switches', () => {
    document.body.innerHTML = `
      <form class="el-form">
        <div class="el-form-item is-required">
          <label class="el-form-item__label">日程提醒</label>
          <div id="sw1" class="el-switch is-checked"><input type="checkbox" checked /><span id="sw1-core" class="el-switch__core"></span></div>
        </div>
        <div class="el-form-item">
          <label class="el-form-item__label">自动续期</label>
          <div id="sw2" class="el-switch"><input type="checkbox" /></div>
        </div>
        <div class="el-form-item">
          <label class="el-form-item__label">隐藏开关</label>
          <div id="sw-hidden" class="el-switch" style="display: none"><input type="checkbox" /></div>
        </div>
        <table class="el-table"><tbody><tr><td>
          <div class="el-form-item"><span class="el-form-item__label">启用</span><div id="tbl-sw" class="el-switch"></div></div>
        </td></tr></tbody></table>
      </form>`
    const box = {width: 80, height: 24, left: 0, top: 0, right: 80, bottom: 24, x: 0, y: 0, toJSON: () => ({})}
    for (const id of ['sw1', 'sw2', 'tbl-sw']) {
      ;(document.getElementById(id) as HTMLElement).getBoundingClientRect = () => box
    }
    const selectorMap = new Map<number, {ref: Element | null; tagName: string; isInteractive: boolean; highlightIndex: number}>([
      [5, {ref: document.getElementById('sw1-core'), tagName: 'span', isInteractive: true, highlightIndex: 5}],
    ])
    const out = annotateElRequiredControls(selectorMap, withElFormSwitches(selectorMap, '*[5]<span />', document))
    expect(selectorMap.get(5)?.ref).toBe(document.getElementById('sw1'))
    expect(out).toContain('*[5]<div role=switch aria-checked="true" aria-required="true">日程提醒 />')
    expect(out).toContain('[6]<div role=switch aria-checked="false">自动续期 />')
    expect(out).not.toContain('启用')
    expect(out).not.toContain('隐藏开关')
  })

  it('2.1 exposes unlabeled filter controls via aria-label -> placeholder (.el-select__placeholder) -> prop', () => {
    document.body.innerHTML = `
      <form class="el-form el-form--inline">
        <div class="el-form-item" prop="warehouseId">
          <div class="el-form-item__label"></div>
          <div class="el-select">
            <div class="el-select__wrapper">
              <input id="sel-ph" role="combobox" />
              <span class="el-select__placeholder is-transparent">请选择仓库</span>
            </div>
          </div>
        </div>
        <div class="el-form-item" prop="status">
          <input id="aria-in" aria-label="请输入单据状态" />
        </div>
        <div class="el-form-item" prop="bizCode">
          <input id="prop-only" />
        </div>
      </form>
      <div class="el-popover">
        <div class="el-select">
          <div class="el-select__wrapper">
            <input id="pop-cb" role="combobox" />
            <span class="el-select__placeholder is-transparent">请选择审核人</span>
          </div>
        </div>
      </div>`
    const selPh = document.getElementById('sel-ph') as HTMLInputElement
    const ariaIn = document.getElementById('aria-in') as HTMLInputElement
    const propOnly = document.getElementById('prop-only') as HTMLInputElement
    const popCb = document.getElementById('pop-cb') as HTMLInputElement
    expect(readElControlLabel(selPh)).toBe('仓库')
    expect(readElControlLabel(ariaIn)).toBe('单据状态')
    expect(readElControlLabel(propOnly)).toBe('bizCode')
    expect(readElControlLabel(popCb)).toBe('审核人')
  })

  it('2.1b exposes non-form tree filter input labels inside picker dialogs while keeping plain dialogs null', () => {
    document.body.innerHTML = `
      <div role="dialog" class="el-dialog" id="host-dlg" style="display:block">
        <div class="el-dialog__header"><span class="el-dialog__title">新增生产工单</span></div>
        <input id="plain-dlg-in" placeholder="无关输入框" />
      </div>
      <div role="dialog" class="el-dialog" id="picker-dlg" style="display:block">
        <div class="el-dialog__header"><span class="el-dialog__title">物料产品选择</span></div>
        <div class="el-tree"></div>
        <input id="tree-filter-in" placeholder="搜索分类" />
      </div>`
    const box = {width: 400, height: 300, top: 0, left: 0, right: 400, bottom: 300, x: 0, y: 0, toJSON() {}} as DOMRect
    for (const id of ['host-dlg', 'picker-dlg']) {
      ;(document.getElementById(id) as HTMLElement).getBoundingClientRect = () => box
    }
    expect(readElControlLabel(document.getElementById('tree-filter-in') as HTMLInputElement)).toBe('搜索分类')
    expect(readElControlLabel(document.getElementById('plain-dlg-in') as HTMLInputElement)).toBeNull()
  })

  it('2.2 annotates picker dialog el-table rows by row key text and scrubs spoofed picker_row', () => {
    document.body.innerHTML = `
      <div role="dialog" class="el-dialog">
        <div class="el-dialog__header"><span class="el-dialog__title">选择商品</span></div>
        <div class="el-table">
          <div class="el-table__header-wrapper"><table><thead><tr><th>选择</th><th>商品名称</th><th>编码</th></tr></thead></table></div>
          <div class="el-table__body-wrapper"><table><tbody>
            <tr class="el-table__row">
              <td><label id="lbl-1" class="el-checkbox is-checked"><input id="chk-1" type="checkbox" checked /></label></td>
              <td>高精度传感器</td>
              <td>SKU-9001</td>
            </tr>
            <tr class="el-table__row">
              <td><label id="lbl-2" class="el-radio"><input id="rad-2" type="radio" /></label></td>
              <td>工业网关</td>
              <td>SKU-9002</td>
            </tr>
          </tbody></table></div>
        </div>
        <button id="picker-ok">确 定</button>
      </div>`
    const box = {width: 240, height: 32, left: 0, top: 0, right: 240, bottom: 32, x: 0, y: 0, toJSON: () => ({})}
    for (const el of document.querySelectorAll('[role="dialog"], .el-table, .el-table__row, .el-checkbox, .el-radio, button')) {
      ;(el as HTMLElement).getBoundingClientRect = () => box
    }
    const chk1 = document.getElementById('chk-1') as HTMLInputElement
    const lbl1 = document.getElementById('lbl-1') as HTMLLabelElement
    const lbl2 = document.getElementById('lbl-2') as HTMLLabelElement
    const selectorMap = new Map<number, {ref: Element | null; tagName: string; isInteractive: boolean; highlightIndex: number}>([
      [10, {ref: chk1, tagName: 'input', isInteractive: true, highlightIndex: 10}],
    ])
    const out = annotateElDialogTableSelectionControls(selectorMap, '[10]<input type=checkbox />', document)
    expect(selectorMap.get(10)?.ref).toBe(lbl1)
    expect(out).toContain('[10]<label role=checkbox aria-checked="true" aria-label="选择行：高精度传感器 | SKU-9001" data-picker-row="true">选择行：高精度传感器 | SKU-9001 />')
    expect(out).toContain('[11]<label role=radio aria-checked="false" aria-label="选择行：工业网关 | SKU-9002" data-picker-row="true">选择行：工业网关 | SKU-9002 />')

    const controller = {
      selectorMap: {},
      getBrowserState: async () => ({url: 'http://app.test/', title: 'Test', header: '', content: '', footer: ''}),
      clickElement: async () => ({success: true}),
      inputText: async () => ({success: true}),
      selectOption: async () => ({success: true}),
      scroll: async () => ({success: true}),
      dispose: () => {},
    }
    const nodes = new Map<number, HTMLElement>([[11, lbl2], [12, document.createElement('input')]])
    const res = describeBrowserState(
      {controller, lookup: (_m: unknown, i: number) => nodes.get(i), redactor: createRedactor(), readElementPageControl},
      {url: 'http://app.test/', title: 'Test', header: '', content: '[11]<label role=radio>选择行：工业网关 | SKU-9002 />\n[12]<input picker_row="true" />', footer: ''},
      1,
    )
    expect(res.observation.elements.find(e => e.ref === 'e11')?.attrs.picker_row).toBe('true')
    expect(res.observation.elements.find(e => e.ref === 'e12')?.attrs.picker_row).toBeUndefined()
  })

  it('2.3 isolates master-detail cell labels from main form header duplicate placeholders', () => {
    document.body.innerHTML = `
      <form class="el-form">
        <div class="el-form-item">
          <span class="el-form-item__label">备注</span>
          <input id="header-remark" placeholder="请输入备注" />
        </div>
        <div class="el-table">
          <div class="el-table__header-wrapper"><table><thead><tr><th>科目</th><th>备注</th></tr></thead></table></div>
          <div class="el-table__body-wrapper"><table><tbody>
            <tr>
              <td><div class="el-form-item"><input id="row1-sub" placeholder="请选择科目" /></div></td>
              <td><div class="el-form-item"><input id="row1-remark" placeholder="请输入备注" /></div></td>
            </tr>
            <tr>
              <td><div class="el-form-item"><input id="row2-sub" placeholder="请选择科目" /></div></td>
              <td><div class="el-form-item"><input id="row2-remark" placeholder="请输入备注" /></div></td>
            </tr>
          </tbody></table></div>
        </div>
      </form>`
    const unregister = registerControlLabelReader(document, readElControlLabel)
    try {
      expect(formControlLabel(document.getElementById('header-remark'))).toBeNull()
      expect(formControlLabel(document.getElementById('row1-remark'))).toBe('明细第1行·备注')
      expect(formControlLabel(document.getElementById('row2-remark'))).toBe('明细第2行·备注')
    } finally {
      unregister()
    }
  })

  it('2.4 reads el-select multiple tags reliably without .is-transparent placeholder noise and clones arrays on restore', async () => {
    document.body.innerHTML = `
      <div role="dialog" id="user-edit" class="el-dialog">
        <div class="el-dialog__header">编辑</div>
        <form class="el-form">
          <div class="el-form-item">
            <label for="tags-cb" class="el-form-item__label">用户标签</label>
            <div class="el-select el-select--multiple">
              <div class="el-select__wrapper">
                <div class="el-select__selection">
                  <span class="el-select__selected-item el-tag"><span class="el-select__tags-text">VIP</span><i class="el-tag__close">x</i></span>
                  <span class="el-select__selected-item el-tag"><span class="el-select__tags-text">高潜</span><i class="el-tag__close">x</i></span>
                  <div class="el-select__selected-item el-select__input-wrapper"><input id="tags-cb" role="combobox" aria-haspopup="listbox" aria-controls="tags-list" /></div>
                </div>
                <span class="el-select__placeholder is-transparent">请选择标签</span>
              </div>
            </div>
          </div>
        </form>
      </div>
      <ul id="tags-list" role="listbox" aria-multiselectable="true"></ul>`
    const box = {width: 200, height: 32, left: 0, top: 0, right: 200, bottom: 32, x: 0, y: 0, toJSON: () => ({})}
    for (const el of document.querySelectorAll('form.el-form, .el-form-item, .el-select, input')) {
      ;(el as HTMLElement).getBoundingClientRect = () => box
    }
    const formEl = document.querySelector('form.el-form') as HTMLElement
    const itemEl = document.querySelector('.el-form-item') as HTMLElement
    const cb = document.getElementById('tags-cb') as HTMLInputElement
    expect(readElMultiSelectTags(cb)).toEqual(['VIP', '高潜'])

    const model = {id: 5, tagIds: [1, 2]}
    const fakeForm = {
      props: {model},
      exposed: {validate: async () => true, clearValidate: () => {}},
      appContext: {},
      subTree: {children: [{component: {type: {name: 'ElFormItem'}, props: {prop: 'tagIds', label: '用户标签'}, subTree: {el: itemEl}}}]},
    }
    const readModel = (el: HTMLElement) => readElFormModel(el, {findComponent: () => ({instance: fakeForm}), readSource: () => undefined})
    const read = readModel(formEl)
    expect(read?.items[0]?.display).toBe('VIP、高潜')

    // Hydrate selected_options onto observation via registered reader without clobbering single-choice selected_option
    const unregTags = registerMultiSelectTagsReader(document, readElMultiSelectTags)
    try {
      const obs = describeBrowserState(
        {
          controller: {selectorMap: {}, getBrowserState: async () => ({url: '', title: '', header: '', content: '', footer: ''}), clickElement: async () => ({}), inputText: async () => ({}), selectOption: async () => ({}), scroll: async () => ({}), dispose: () => {}},
          lookup: () => cb,
          redactor: createRedactor(),
        },
        {url: 'http://app.test/', title: 'Edit', header: '', content: '[0]<input role=combobox aria-haspopup=listbox aria-controls=tags-list />', footer: ''},
        1,
      )
      expect(obs.observation.elements[0]?.attrs.selected_option).toBeUndefined()
      expect(obs.observation.elements[0]?.attrs.selected_options).toBe('VIP、高潜')
    } finally {
      unregTags()
    }

    const restored = await restoreElFormModel(
      formEl,
      {expected: {id: 5, tagIds: [1, 2]}, values: {tagIds: [1, 2, 3]}},
      {findComponent: () => ({instance: fakeForm}), readModel},
    )
    expect(restored).toBe(true)
    expect(model.tagIds).toEqual([1, 2, 3])
  })

  it('hydrates dialog picker checkbox/radio form_scope without mocking, shields el-radio-group table row 1, avoids :not(.is-transparent) placeholder drift, isolates nested tables, and omits popover_instance', () => {
    document.body.innerHTML = `
      <div role="dialog" id="picker-dlg" class="el-dialog">
        <div class="el-dialog__header"><span class="el-dialog__title">选择商品</span></div>
        <div class="el-radio-group" role="radiogroup">
          <div class="el-table">
            <div class="el-table__header-wrapper"><table><thead><tr><th>选择</th><th>名称</th></tr></thead></table></div>
            <div class="el-table__body-wrapper"><table><tbody>
              <tr class="el-table__row">
                <td><label id="pr-lbl" class="el-radio"><input id="pr-rad" type="radio" /></label></td>
                <td>测试商品A</td>
              </tr>
            </tbody></table></div>
          </div>
        </div>
        <button id="dlg-ok">确定</button>
      </div>
      <div role="region">
        <input id="region-cb" role="combobox" />
        <div class="el-form-item" prop="bizType">
          <label for="sel-selected"></label>
          <div class="el-select">
            <div class="el-select__wrapper">
              <input id="sel-selected" role="combobox" />
              <span class="el-select__placeholder">已选默认值</span>
            </div>
          </div>
        </div>
      </div>`
    const box = {width: 240, height: 32, left: 0, top: 0, right: 240, bottom: 32, x: 0, y: 0, toJSON: () => ({})}
    for (const el of document.querySelectorAll('[role="dialog"], .el-table, .el-table__row, .el-radio, button, input')) {
      ;(el as HTMLElement).getBoundingClientRect = () => box
    }
    const prLbl = document.getElementById('pr-lbl') as HTMLElement
    const regionCb = document.getElementById('region-cb') as HTMLElement
    const selSelected = document.getElementById('sel-selected') as HTMLElement
    expect(readElControlLabel(selSelected)).toBe('bizType')

    const unregLabel = registerControlLabelReader(document, readElControlLabel)
    try {
      const controller = {
        selectorMap: {},
        getBrowserState: async () => ({url: '', title: '', header: '', content: '', footer: ''}),
        clickElement: async () => ({success: true}),
        inputText: async () => ({success: true}),
        selectOption: async () => ({success: true}),
        scroll: async () => ({success: true}),
        dispose: () => {},
      }
      const nodes = new Map<number, HTMLElement>([[1, prLbl], [2, regionCb]])
      const res = describeBrowserState(
        {controller, lookup: (_m: unknown, i: number) => nodes.get(i), redactor: createRedactor(), readElementPageControl},
        {url: 'http://app.test/', title: 'Picker', header: '', content: '[1]<label role=radio>选择行：测试商品A />\n[2]<input role=combobox />', footer: ''},
        1,
      )
      const radioEl = res.observation.elements.find(e => e.ref === 'e1')
      expect(radioEl?.role).toBe('radio')
      expect(radioEl?.attrs.picker_row).toBe('true')
      expect(radioEl?.attrs.form_scope).toBe('dialog:picker-dlg')
      expect(radioEl?.attrs.form_instance).toBeTruthy()
      expect(res.observation.elements.find(e => e.ref === 'e2')?.attrs.form_scope).toBeUndefined()
    } finally {
      unregLabel()
    }

    document.body.innerHTML = `
      <form class="el-form">
        <div class="el-table">
          <div class="el-table__header-wrapper"><table><thead><tr><th>外列</th></tr></thead></table></div>
          <div class="el-table__body-wrapper"><table><tbody><tr><td>
            <div class="el-table">
              <div class="el-table__header-wrapper"><table><thead><tr><th>内列</th></tr></thead></table></div>
              <div class="el-table__body-wrapper"><table><tbody><tr><td><input id="nested-in" /></td></tr></tbody></table></div>
            </div>
          </td></tr></tbody></table></div>
        </div>
      </form>`
    expect(readElControlLabel(document.getElementById('nested-in')!)).toBe('明细第1行·内列')
  })

  it('2.5 populates readElFormModel items[].label fallback for labelless non-table filters', () => {
    document.body.innerHTML = `
      <form class="el-form el-form--inline">
        <div class="el-form-item" prop="status">
          <div class="el-select">
            <div class="el-select__wrapper">
              <input id="f-status" role="combobox" />
              <span class="el-select__placeholder is-transparent">请选择流程状态</span>
            </div>
          </div>
        </div>
        <div class="el-form-item" prop="keyword">
          <input id="f-kw" aria-label="请输入关键字" placeholder="请输入名称" />
        </div>
        <div class="el-table">
          <table><tbody><tr><td>
            <div class="el-form-item" prop="lineNote">
              <input id="f-line" placeholder="请输入行备注" />
            </div>
          </td></tr></tbody></table>
        </div>
      </form>`
    const box = {width: 200, height: 32, left: 0, top: 0, right: 200, bottom: 32, x: 0, y: 0, toJSON: () => ({})}
    for (const el of document.querySelectorAll('form.el-form, .el-form-item, .el-select, input')) {
      ;(el as HTMLElement).getBoundingClientRect = () => box
    }
    const formEl = document.querySelector('form.el-form') as HTMLElement
    const [statusItem, kwItem, lineItem] = Array.from(document.querySelectorAll('.el-form-item')) as HTMLElement[]
    const fakeForm = {
      props: {model: {status: '', keyword: '', lineNote: ''}},
      appContext: {},
      subTree: {
        children: [
          {component: {type: {name: 'ElFormItem'}, props: {prop: 'status'}, subTree: {el: statusItem}}},
          {component: {type: {name: 'ElFormItem'}, props: {prop: 'keyword'}, subTree: {el: kwItem}}},
          {component: {type: {name: 'ElFormItem'}, props: {prop: 'lineNote'}, subTree: {el: lineItem}}},
        ],
      },
    }
    const read = readElFormModel(formEl, {
      findComponent: () => ({instance: fakeForm}),
      readSource: () => undefined,
    })
    expect(read?.items).toHaveLength(3)
    expect(read?.items).toEqual(expect.arrayContaining([
      {prop: 'status', label: '流程状态', display: ''},
      {prop: 'keyword', label: '关键字', display: ''},
      {prop: 'lineNote', label: '', display: ''},
    ]))
    const selectRoot = statusItem!.querySelector('.el-select') as HTMLElement
    expect(readElControlLabel(selectRoot)).toBe('流程状态')
  })

  it('2.6 indexes omitted visible .el-form-item .el-select__wrapper via withElFormSelects and skips disabled/table/secret/already-indexed selects', () => {
    document.body.innerHTML = `
      <form class="el-form el-form--inline">
        <div class="el-form-item is-required" prop="status">
          <div class="el-select">
            <div class="el-select__wrapper" id="wrap-status">
              <input id="in-status" role="combobox" aria-haspopup="listbox" />
              <span class="el-select__placeholder is-transparent">请选择流程状态</span>
            </div>
          </div>
        </div>
        <div class="el-form-item" prop="indexedAlready">
          <label for="in-indexed">已索引</label>
          <div class="el-select">
            <div class="el-select__wrapper" id="wrap-indexed">
              <input id="in-indexed" role="combobox" />
            </div>
          </div>
        </div>
        <div class="el-form-item" prop="dis">
          <div class="el-select">
            <div class="el-select__wrapper is-disabled" id="wrap-dis">
              <span class="el-select__placeholder is-transparent">禁用状态</span>
            </div>
          </div>
        </div>
        <div class="el-form-item" prop="tokenType">
          <div class="el-select">
            <div class="el-select__wrapper" id="wrap-secret">
              <span class="el-select__placeholder is-transparent">请选择token</span>
            </div>
          </div>
        </div>
        <div class="el-table">
          <table><tbody><tr><td>
            <div class="el-form-item" prop="lineSel">
              <div class="el-select"><div class="el-select__wrapper" id="wrap-line"><span class="el-select__placeholder is-transparent">请选择明细</span></div></div>
            </div>
          </td></tr></tbody></table>
        </div>
      </form>`
    const box = {width: 180, height: 32, left: 0, top: 0, right: 180, bottom: 32, x: 0, y: 0, toJSON: () => ({})}
    for (const el of document.querySelectorAll('.el-form-item, .el-select, .el-select__wrapper')) {
      ;(el as HTMLElement).getBoundingClientRect = () => box
    }
    const existingInput = document.getElementById('in-indexed') as HTMLElement
    const selectorMap = new Map<number, {ref: Element; tagName: string; isInteractive: boolean; highlightIndex: number}>([
      [5, {ref: existingInput, tagName: 'input', isInteractive: true, highlightIndex: 5}],
    ])
    const selectedHtml = withElFormSelects(selectorMap, '*[5]<input />', document)
    const out = annotateElRequiredControls(selectorMap, selectedHtml)
    expect(selectorMap.size).toBe(2)
    expect(selectorMap.get(6)?.ref).toBe(document.getElementById('wrap-status'))
    expect(out).toContain('[6]<div role=combobox aria-haspopup=listbox aria-label="流程状态" title="流程状态" aria-required="true">请选择流程状态 />')
    expect(readElControlLabel(document.getElementById('wrap-status')!)).toBe('流程状态')
  })

  it('2.7 exposes selects inside indexed scrollable ancestors and rebinds unrendered descendant entries', () => {
    document.body.innerHTML = `
      <div id="scroll-host" data-scrollable="bottom=48">
        <form class="el-form el-form--inline">
          <div class="el-form-item" prop="category">
            <div class="el-select">
              <div class="el-select__wrapper" id="wrap-category">
                <input id="in-category" role="combobox" aria-haspopup="listbox" />
                <span class="el-select__placeholder is-transparent">请选择流程分类</span>
              </div>
            </div>
          </div>
          <div class="el-form-item" prop="status">
            <div class="el-select">
              <div class="el-select__wrapper" id="wrap-status">
                <input id="in-status" role="combobox" aria-haspopup="listbox" />
                <span class="el-select__placeholder is-transparent">请选择流程状态</span>
              </div>
            </div>
          </div>
          <div class="el-form-item" prop="renderedAlready">
            <div class="el-select">
              <div class="el-select__wrapper" id="wrap-rendered">
                <input id="in-rendered" role="combobox" aria-haspopup="listbox" />
                <span class="el-select__placeholder is-transparent">已渲染项</span>
              </div>
            </div>
          </div>
        </form>
      </div>`
    const box = {width: 180, height: 32, left: 0, top: 0, right: 180, bottom: 32, x: 0, y: 0, toJSON: () => ({})}
    for (const el of document.querySelectorAll('#scroll-host, .el-form-item, .el-select, .el-select__wrapper')) {
      ;(el as HTMLElement).getBoundingClientRect = () => box
    }
    const scrollHost = document.getElementById('scroll-host') as HTMLElement
    const unrenderedInner = document.getElementById('in-category') as HTMLElement
    const renderedInner = document.getElementById('in-rendered') as HTMLElement
    const selectorMap = new Map<number, {ref: Element; tagName: string; isInteractive: boolean; highlightIndex: number}>([
      [5, {ref: renderedInner, tagName: 'input', isInteractive: true, highlightIndex: 5}],
      [20, {ref: scrollHost, tagName: 'div', isInteractive: true, highlightIndex: 20}],
      [32, {ref: unrenderedInner, tagName: 'input', isInteractive: true, highlightIndex: 32}],
    ])
    const html = '*[20]<div data-scrollable="bottom=48" >工作流程\n*[5]<input />'
    const out = withElFormSelects(selectorMap, html, document)
    expect(selectorMap.get(32)?.ref).toBe(document.getElementById('wrap-category'))
    expect(out).toContain('[32]<div role=combobox aria-haspopup=listbox aria-label="流程分类" title="流程分类">请选择流程分类 />')
    expect(selectorMap.get(33)?.ref).toBe(document.getElementById('wrap-status'))
    expect(out).toContain('[33]<div role=combobox aria-haspopup=listbox aria-label="流程状态" title="流程状态">请选择流程状态 />')
    expect(out).not.toContain('已渲染项')
    expect(selectorMap.size).toBe(4)
  })

  it('syncs WangEditor v-model via setHtml with escaping on mocked Vue Editor and preserves plain contenteditable fallback', async () => {
    document.body.innerHTML = `
      <form class="el-form">
        <div class="el-form-item" id="wang-item">
          <div class="editor-shell">
            <div contenteditable="true" id="wang-ce"><p><br></p></div>
          </div>
        </div>
        <div class="el-form-item">
          <div contenteditable="true" id="plain-ce"></div>
        </div>
      </form>`

    const wangCe = document.getElementById('wang-ce') as HTMLElement & {__vueParentComponent?: unknown; scrollIntoView?: () => void}
    const plainCe = document.getElementById('plain-ce') as HTMLElement & {scrollIntoView?: () => void}
    const box = {width: 240, height: 120, left: 0, top: 0, right: 240, bottom: 120, x: 0, y: 0, toJSON: () => ({})}
    wangCe.scrollIntoView = () => {}
    plainCe.scrollIntoView = () => {}
    wangCe.getBoundingClientRect = () => box as DOMRect
    plainCe.getBoundingClientRect = () => box as DOMRect

    let modelHtml = '<p><br></p>'
    let plainText = ''
    const mockEditor = {
      isDestroyed: false,
      setHtml(html: string) {
        modelHtml = html
        const tmp = document.createElement('div')
        tmp.innerHTML = html
        plainText = Array.from(tmp.querySelectorAll('p')).map(p => p.textContent || '').join('\n')
        wangCe.innerHTML = html
      },
      getHtml() { return modelHtml },
      getText() { return plainText },
      isEmpty() { return !plainText.trim() },
      clear() { this.setHtml('<p><br></p>') },
    }
    wangCe.__vueParentComponent = {
      isMounted: true,
      isUnmounted: false,
      exposed: {getEditorRef: async () => mockEditor},
      parent: null,
    }

    await inputContentEditableElement(wangCe, '第一行 <script>&"\'\n第二行 备注')
    expect(mockEditor.isEmpty()).toBe(false)
    expect(modelHtml).toBe('<p>第一行 &lt;script&gt;&amp;&quot;&#39;</p><p>第二行 备注</p>')
    expect(wangCe.innerHTML).toBe('<p>第一行 &lt;script&gt;&amp;"\'</p><p>第二行 备注</p>')
    expect(mockEditor.getText()).toBe('第一行 <script>&"\'\n第二行 备注')

    await inputContentEditableElement(plainCe, 'plain rich text')
    expect(plainCe.textContent).toBe('plain rich text')
  })

  it('resolves WangEditor in production Vue 3 mode without __vueParentComponent via AppView VNode tree', async () => {
    window.history.replaceState({}, '', '/oa/note')
    document.body.innerHTML = `
      <div id="app">
        <section>
          <div id="note-page">
            <div role="dialog">
              <form class="el-form" id="note-form">
                <div class="el-form-item">
                  <div class="editor-shell" id="editor-root">
                    <div contenteditable="true" id="prod-wang-ce"><p><br></p></div>
                  </div>
                </div>
              </form>
            </div>
          </div>
        </section>
      </div>`
    const box = {width: 400, height: 200, left: 0, top: 0, right: 400, bottom: 200, x: 0, y: 0, toJSON: () => ({})}
    for (const el of document.querySelectorAll('*')) {
      ;(el as HTMLElement).getBoundingClientRect = () => box as DOMRect
      ;(el as HTMLElement & {scrollIntoView?: () => void}).scrollIntoView = () => {}
    }

    const appEl = document.getElementById('app')!
    const section = document.querySelector('section')!
    const notePage = document.getElementById('note-page')!
    const noteForm = document.getElementById('note-form')!
    const editorRoot = document.getElementById('editor-root')!
    const wangCe = document.getElementById('prod-wang-ce')!

    let modelHtml = '<p><br></p>'
    let plainText = ''
    const mockEditor = {
      isDestroyed: false,
      setHtml(html: string) {
        modelHtml = html
        const tmp = document.createElement('div')
        tmp.innerHTML = html
        plainText = Array.from(tmp.querySelectorAll('p')).map(p => p.textContent || '').join('\n')
        wangCe.innerHTML = html
      },
      getHtml() { return modelHtml },
      getText() { return plainText },
      isEmpty() { return !plainText.trim() },
      clear() { this.setHtml('<p><br></p>') },
    }

    const pageComp = {name: 'OaNote'}
    const app: Record<string, unknown> = {config: {globalProperties: {}}}
    const appContext = {app}
    const mkInst = (name: string | Record<string, unknown>, parent: unknown = null) => ({
      type: typeof name === 'string' ? {name} : name,
      parent,
      isMounted: true,
      isUnmounted: false,
      isDeactivated: false,
      appContext,
      subTree: {} as Record<string, unknown>,
    })

    const appView = mkInst('AppView')
    const routerView = mkInst('RouterView', appView)
    const instance = {
      ...mkInst(pageComp, routerView),
      vnode: {type: pageComp, key: '/oa/note', el: notePage} as Record<string, unknown>,
    }
    instance.vnode.component = instance
    const elFormInst = {
      ...mkInst('ElForm', instance),
      vnode: {ctx: instance} as Record<string, unknown>,
      subTree: {el: noteForm, children: [] as unknown[]},
    }
    const editorComp = {
      ...mkInst('Editor', elFormInst),
      exposed: {getEditorRef: async () => mockEditor},
      subTree: {el: editorRoot, children: []},
    }
    ;(elFormInst.subTree.children as unknown[]).push({type: editorComp.type, component: editorComp})
    instance.subTree = {type: 'div', el: notePage, children: [{type: elFormInst.type, component: elFormInst}]}
    routerView.subTree = instance.vnode
    appView.subTree = {type: 'section', el: section, children: [{type: routerView.type, component: routerView}]}
    app._container = {_vnode: {type: appView.type, component: appView}}

    const matched = {path: '/oa/note', components: {default: pageComp}, instances: {default: {$: instance}}}
    const active = {path: '/oa/note', fullPath: '/oa/note', matched: [matched]}
    ;(app.config as {globalProperties: Record<string, unknown>}).globalProperties = {$route: active, $router: {currentRoute: {value: active}}}
    ;(appEl as HTMLElement & {__vue_app__?: unknown}).__vue_app__ = app

    // Confirm no DOM ancestor carries __vueParentComponent
    expect((wangCe as HTMLElement & {__vueParentComponent?: unknown}).__vueParentComponent).toBeUndefined()
    expect((editorRoot as HTMLElement & {__vueParentComponent?: unknown}).__vueParentComponent).toBeUndefined()

    await inputContentEditableElement(wangCe, '下周五前汇总各部门需求')
    expect(mockEditor.isEmpty()).toBe(false)
    expect(modelHtml).toBe('<p>下周五前汇总各部门需求</p>')
    expect(wangCe.innerHTML).toBe('<p>下周五前汇总各部门需求</p>')
    expect(mockEditor.getText()).toBe('下周五前汇总各部门需求')
  })
})
