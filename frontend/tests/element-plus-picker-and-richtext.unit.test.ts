import {afterEach, describe, expect, it} from 'vitest'
import {formInstance} from '../src/runtime/formInstance'
import {EnteredControlTracker, verifyFormFields} from '../src/runtime/pageForm'
import {formControlLabel, registerControlLabelReader} from '../src/runtime/pageModel'
import {describeBrowserState} from '../src/runtime/pageSnapshot'
import {createRedactor} from '../src/runtime/redaction'
// @ts-expect-error Element Plus integration helper is plain JS
import {annotateElRequiredControls, isElPickerConfirmButton, readElControlLabel, readElFormModel, withElFormSwitches} from '../src/integrations/element-plus/form.js'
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
})
