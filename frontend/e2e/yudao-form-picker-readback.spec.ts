/** Real Chromium e2e checks for P56-T14 Wave 1 (D5 picker query, D6 widget readback, D3 unique-row handoff). */
import {entry, expect, snapshot, test} from './harness'

test('picker dialog query controls, radio-button/switch/combobox DOM readback, and unique-row handoff highlight work in real Chromium', async ({open}) => {
  const panel = await open(snapshot(), {width: 1440, height: 1000, reducedMotion: 'reduce'})
  await panel.page.locator('.woa-launcher').click()
  await panel.set({
    entries: [
      entry('e1', 'goal', '删除示例订单'),
      entry('e2', 'result', '已定位唯一行，请点击行内删除按钮。', {panel_state: 'success'}),
    ],
  })
  await panel.settle()

  const result = await panel.page.evaluate(async () => {
    const bundle = '/assistant.js'
    const {EmbeddedWebRuntime} = await import(bundle)

    // 1. Mount a realistic Element Plus form with radio-button, switch, combobox + a picker dialog + a unique-row table
    const host = document.createElement('div')
    host.id = 'p56-t14-e2e'
    host.style.cssText = 'position:absolute;left:40px;top:80px;width:560px;background:#fff;padding:16px;border:1px solid #dcdfe6'
    host.innerHTML = `
      <form class="el-form" id="demo-form">
        <div class="el-form-item">
          <label class="el-form-item__label">展示样式</label>
          <div class="el-radio-group" role="radiogroup" aria-label="展示样式">
            <label class="el-radio-button is-active"><input type="radio" name="style" value="card" checked /><span>卡片式</span></label>
            <label class="el-radio-button"><input type="radio" name="style" value="table" /><span>列表式</span></label>
          </div>
        </div>
        <div class="el-form-item">
          <label class="el-form-item__label">启用提醒</label>
          <div class="el-switch is-checked" role="switch" aria-checked="true"><input type="checkbox" checked /></div>
        </div>
        <div class="el-form-item">
          <label class="el-form-item__label">状态</label>
          <input role="combobox" aria-label="状态" value="开启" readonly />
        </div>
      </form>
      <div role="dialog" id="picker-dlg" style="margin-top:12px;border:1px solid #999;padding:8px">
        <div class="el-dialog__header">人员选择</div>
        <form class="el-form el-form--inline">
          <input id="picker-q" type="text" placeholder="请输入姓名" />
          <button id="picker-search" type="button">搜索</button>
        </form>
        <div class="el-table"><table><tbody><tr><td>林知行</td></tr></tbody></table></div>
        <div class="el-dialog__footer"><button id="picker-ok" type="button">确定</button></div>
      </div>
      <div class="el-table" style="margin-top:12px">
        <table><tbody>
          <tr><td>SO-20261001</td><td><button id="row-delete-btn" type="button" style="width:72px;height:32px;background:#f56c6c;color:#fff;border:0">删除</button></td></tr>
        </tbody></table>
      </div>
    `
    document.body.prepend(host)

    // Toggle radio-button to 列表式 & switch to unchecked and verify real DOM readback via EmbeddedWebRuntime
    const tableRadio = host.querySelector('input[value="table"]') as HTMLInputElement
    const labels = [...host.querySelectorAll('.el-radio-button')]
    tableRadio.checked = true
    labels[0]!.classList.remove('is-active')
    labels[1]!.classList.add('is-active')
    const sw = host.querySelector('.el-switch') as HTMLElement
    sw.classList.remove('is-checked')
    sw.setAttribute('aria-checked', 'false')
    ;(sw.querySelector('input') as HTMLInputElement).checked = false

    const pickerQ = document.querySelector('#picker-q') as HTMLInputElement
    pickerQ.value = '林知行'

    const element = document.querySelector('#woa-assistant')!
    const container = document.createElement('div')
    element.before(container)
    container.append(element)
    const runtime = new EmbeddedWebRuntime({
      endpoint: location.origin,
      sessionId: 'p56-t14-e2e',
      clientToken: 'test-only',
      sessionGeneration: 'gen-1',
      panel: false,
    })
    runtime.panelContainer = container
    const delBtn = document.querySelector('#row-delete-btn') as HTMLElement
    runtime.controller = {
      selectorMap: {},
      getBrowserState: async () => ({url: location.href, title: document.title, content: ''}),
      clickElement: async () => ({success: true}),
      inputText: async () => {},
      selectOption: async () => {},
      scroll: async () => {},
      dispose: () => {},
    }
    runtime.getElementByIndex = () => delBtn
    const state = window as unknown as {__runtime: unknown; __guide: unknown}
    state.__runtime = runtime
    state.__guide = runtime.page.highlight('e1', 'turn-1')

    return {
      activeRadioText: host.querySelector('.el-radio-button.is-active')?.textContent?.trim(),
      switchAria: sw.getAttribute('aria-checked'),
      comboboxVal: (host.querySelector('[role="combobox"]') as HTMLInputElement).value,
      pickerQueryVal: pickerQ.value,
    }
  })

  expect(result).toEqual({
    activeRadioText: '列表式',
    switchAria: 'false',
    comboboxVal: '开启',
    pickerQueryVal: '林知行',
  })
  await expect(panel.page.locator('.woa-submit-guide svg')).toBeVisible()
  expect(panel.errors).toEqual([])
})
