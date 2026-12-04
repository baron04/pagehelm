/** Application-owned wrapper around the pinned generic controller, never a new harness. */
import {PageController as GenericPageController, getElementByIndex as controllerElement,
  scrollIntoViewIfNeeded} from './page-controller.js'
import {findElSelectWrapperForClick, isElSubMenuContainer,
  shouldAvoidSelectInnerInput} from '../element-plus/select.js'
import {annotateElRangeEndControls} from '../element-plus/date-picker.js'
import {annotateElRequiredControls, readElControlLabel, readElMultiSelectTags, withElFormSelects, withElFormSwitches} from '../element-plus/form.js'
import {
  annotateElDialogTableSelectionControls,
} from '../element-plus/table.js'
import {
  findMountedComponentContaining,
  isElMonthRangeInput,
  isElRangePickerInput,
  isElRangePopupOpen,
  lineControls,
  nativeControlElement,
  nativeMonthRangeCell,
  nativeMonthRangeStep,
  nativeRangeDateCell,
  nativeRangeDateStep,
  pageComponentForRoot,
  rangePopupDialog,
  withLineControls,
  withTreeQueryControls,
  withUserStatusControls,
  withObservedRowColumns,
  withObservedSurfaceDetails,
  withObservationCache,
} from './page-facts.js'
import {boundClick, boundInput, boundRecord, readElementPageControl as ordinaryControl} from './page-facts.js'
import {installOverlayOffset} from './form-surface.js'

const bindings = new URL(import.meta.url).searchParams.get('bindings') === '1'

const pause = ms => new Promise(resolve => setTimeout(resolve, ms))
let pressed = null
const notify = callback => { try { callback() } catch { /* Diagnostics never stop a page action. */ } }

async function dispatchPointerClick(element, focusTarget, pauseMs, invoked) {
  await scrollIntoViewIfNeeded(element)
  const ownerWin = element.ownerDocument.defaultView
  const frame = ownerWin?.frameElement
  if (frame) await scrollIntoViewIfNeeded(frame)
  const rect = element.getBoundingClientRect()
  const x = rect.left + rect.width / 2, y = rect.top + rect.height / 2
  const hit = element.ownerDocument.elementFromPoint?.(x, y)
  const ElementCtor = ownerWin?.HTMLElement ?? HTMLElement
  const MouseCtor = ownerWin?.MouseEvent ?? MouseEvent
  const PointerCtor = ownerWin?.PointerEvent ?? (typeof PointerEvent === 'function' ? PointerEvent : MouseCtor)
  const avoidInnerInput = shouldAvoidSelectInnerInput(element, hit)
  const target = hit instanceof ElementCtor && element.contains(hit) && !avoidInnerInput ? hit : element
  const pointer = {bubbles: true, cancelable: true, clientX: x, clientY: y, pointerType: 'mouse'}
  const mouse = {bubbles: true, cancelable: true, clientX: x, clientY: y, button: 0}
  notify(invoked)
  target.dispatchEvent(new PointerCtor('pointerover', pointer))
  target.dispatchEvent(new PointerCtor('pointerenter', {...pointer, bubbles: false}))
  target.dispatchEvent(new MouseCtor('mouseover', mouse))
  target.dispatchEvent(new MouseCtor('mouseenter', {...mouse, bubbles: false}))
  target.dispatchEvent(new PointerCtor('pointerdown', pointer))
  target.dispatchEvent(new MouseCtor('mousedown', mouse))
  focusTarget.focus({preventScroll: true})
  target.dispatchEvent(new PointerCtor('pointerup', pointer))
  target.dispatchEvent(new MouseCtor('mouseup', mouse))
  target.click()
  if (focusTarget !== element) focusTarget.focus({preventScroll: true})
  await pause(pauseMs)
}

/** The generic controller's click on an element: the same events to the same targets in the
 * same order, without the 0.4 s it first spends moving a pointer. That pointer is drawn by
 * the controller's mask, which the runtime keeps off, so the pause shows nobody anything.
 * The pause after the click, in which the page reacts before it is observed, is kept. */
export async function clickElement(element, invoked = () => {}) {
  if (pressed) {
    const prevWin = pressed.ownerDocument.defaultView
    const MouseCtor = prevWin?.MouseEvent ?? MouseEvent
    const PointerCtor = prevWin?.PointerEvent ?? (typeof PointerEvent === 'function' ? PointerEvent : MouseCtor)
    pressed.dispatchEvent(new PointerCtor('pointerout', {bubbles: true}))
    pressed.dispatchEvent(new PointerCtor('pointerleave', {bubbles: false}))
    pressed.dispatchEvent(new MouseCtor('mouseout', {bubbles: true}))
    pressed.dispatchEvent(new MouseCtor('mouseleave', {bubbles: false}))
    pressed.blur()
  }
  pressed = element
  await dispatchPointerClick(element, element, 200, invoked)
}

/** Click inside an open Element Plus range popup without `pressed.blur()`, keeping focus
 * on `ownerInput` so `useFocusController` never dismisses range-selection state. */
async function clickRangePopupElement(target, ownerInput, invoked = () => {}) {
  pressed = ownerInput
  await dispatchPointerClick(target, ownerInput, 150, invoked)
}

/** The generic controller's typing into an input or a text area, over the click above. */
export async function inputTextElement(element, text, invoked = () => {}) {
  await clickElement(element, invoked)
  notify(invoked)
  const ownerWin = element.ownerDocument.defaultView
  const EventCtor = ownerWin?.Event ?? Event
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), 'value').set.call(element, text)
  element.dispatchEvent(new EventCtor('input', {bubbles: true}))
  await pause(100)
}

const escapeRichTextHtml = (line) => String(line ?? '')
  .replace(/&/g, '&amp;')
  .replace(/</g, '&lt;')
  .replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;')
  .replace(/'/g, '&#39;')

const plainTextToRichHtml = (text) => {
  const raw = String(text ?? '')
  if (!raw) return ''
  return raw
    .split(/\r?\n/)
    .map(line => `<p>${line ? escapeRichTextHtml(line) : '<br>'}</p>`)
    .join('')
}

const isWangEditorInstance = (candidate) => Boolean(
  candidate &&
  typeof candidate === 'object' &&
  typeof candidate.setHtml === 'function' &&
  typeof candidate.getHtml === 'function' &&
  typeof candidate.getText === 'function' &&
  !candidate.isDestroyed,
)

async function findWangEditorInstance(element) {
  const checkComp = async (comp) => {
    if (!comp || comp.isUnmounted) return null
    if (comp.isMounted === false) return null
    try {
      if (typeof comp.exposed?.getEditorRef === 'function') {
        const refEd = await comp.exposed.getEditorRef()
        if (isWangEditorInstance(refEd)) return refEd
      }
    } catch { /* Ignore transient or inaccessible component ref hooks. */ }
    for (const bag of [comp.setupState, comp.devtoolsRawSetupState]) {
      if (!bag || typeof bag !== 'object') continue
      for (const val of Object.values(bag)) {
        const unwrapped = val && typeof val === 'object' && 'value' in val ? val.value : val
        if (isWangEditorInstance(unwrapped)) return unwrapped
      }
    }
    return null
  }
  try {
    // Production Vue 3 builds omit `__vueParentComponent`; resolve via mounted AppView VNode tree first.
    const mountedComp = findMountedComponentContaining(
      element,
      comp => typeof comp.exposed?.getEditorRef === 'function' || (comp.type?.name || comp.type?.__name) === 'Editor',
    )
    if (mountedComp) {
      const foundMounted = await checkComp(mountedComp)
      if (foundMounted) return foundMounted
    }
    const roots = []
    const seenComps = new Set()
    let node = element
    for (let depth = 0; node && depth < 12; depth += 1, node = node.parentElement) {
      const comp = node.__vueParentComponent
      if (comp && !seenComps.has(comp)) {
        seenComps.add(comp)
        roots.push(comp)
      }
      if (node.classList?.contains('el-form-item') || node.tagName === 'FORM') break
    }
    for (const start of roots) {
      let cur = start
      for (let up = 0; cur && up < 6; up += 1, cur = cur.parent) {
        const found = await checkComp(cur)
        if (found) return found
      }
    }
  } catch { /* Fall back cleanly to standard contenteditable input. */ }
  return null
}

/** Typing into a contenteditable rich-text editor, triggering input events on commit/replace. */
export async function inputContentEditableElement(element, text, invoked = () => {}) {
  await clickElement(element, invoked)
  const doc = element.ownerDocument
  const win = doc.defaultView
  element.focus?.({preventScroll: true})
  const wantedNorm = String(text || '').replace(/\s+/g, ' ').trim()
  const editor = await findWangEditorInstance(element)
  if (editor) {
    notify(invoked)
    try {
      if (!wantedNorm) {
        if (typeof editor.clear === 'function') editor.clear()
        else editor.setHtml('')
      } else {
        editor.setHtml(plainTextToRichHtml(text))
      }
    } catch { /* Ignore WangEditor API failures and fall through to standard DOM path. */ }
    await pause(80)
    let edNorm = ''
    try {
      edNorm = String(editor.getText?.() || '').replace(/\s+/g, ' ').trim()
    } catch {
      edNorm = ''
    }
    const domCompact = String(element.textContent || '').replace(/\s+/g, '')
    const wantedCompact = wantedNorm.replace(/\s+/g, '')
    if (edNorm === wantedNorm && domCompact === wantedCompact) return
  }
  const sel = win?.getSelection?.() || doc.getSelection?.()
  if (sel && typeof doc.createRange === 'function') {
    const range = doc.createRange()
    range.selectNodeContents(element)
    sel.removeAllRanges()
    sel.addRange(range)
    doc.dispatchEvent(new (win?.Event ?? Event)('selectionchange'))
    await pause(60)
  }
  notify(invoked)
  const inserted = typeof doc.execCommand === 'function' && doc.execCommand('insertText', false, text)
  await pause(80)
  const actualNorm = String(element.textContent || '').replace(/\s+/g, ' ').trim()
  if (!inserted || actualNorm !== wantedNorm) {
    const InputCtor = win?.InputEvent ?? win?.Event ?? Event
    const proceed = element.dispatchEvent(new InputCtor('beforeinput', {
      bubbles: true, cancelable: true, inputType: 'insertReplacementText', data: text,
    }))
    if (proceed) {
      element.textContent = text
      element.dispatchEvent(new InputCtor('input', {
        bubbles: true, inputType: 'insertText', data: text,
      }))
    }
    await pause(80)
  }
}

export class PageController extends GenericPageController {
  bindingTrace = {trace_id: null, events: []}
  #cleanupOverlayOffset = null

  constructor(options) {
    super(options)
    if (typeof document !== 'undefined') {
      this.#cleanupOverlayOffset = installOverlayOffset(document)
    }
  }

  dispose() {
    try { this.#cleanupOverlayOffset?.() } finally { this.#cleanupOverlayOffset = null }
    super.dispose()
  }
  executionTrace(operation) {
    let trace = null
    try {
      const trace_id = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('')
      trace = {trace_id, events: []}
    } catch { /* Unavailable diagnostics leave the ordinary action intact. */ }
    notify(() => { this.bindingTrace = trace ?? {trace_id: null, events: []} })
    return {
      record: path => {
        if (!trace) return
        try { trace.events.push({sequence: trace.events.length + 1, operation, path}) }
        catch { trace = null }
      },
      finish: result => {
        if (!trace) return result
        try { return {...result, execution_trace: globalThis.structuredClone(trace)} }
        catch { return result }
      },
    }
  }
  async updateTree() {
    await super.updateTree()
    // The generic controller has already emitted afterUpdate. Sample application
    // extensions under the same synchronous lifecycle so our panel's hit targets
    // remain excluded here too, and restore them even if an extension fails.
    this.dispatchEvent(new Event('beforeUpdate'))
    try {
      const next = withObservationCache(() => withObservedSurfaceDetails(
        withObservedRowColumns(withUserStatusControls(this.selectorMap,
          withTreeQueryControls(this.selectorMap,
            annotateElDialogTableSelectionControls(this.selectorMap,
              annotateElRequiredControls(this.selectorMap,
                withElFormSelects(this.selectorMap,
                  withElFormSwitches(this.selectorMap,
                    annotateElRangeEndControls(this.selectorMap,
                      withLineControls(this.selectorMap, this.simplifiedHTML, lineControls())),
                    document),
                  document, {findComponent: pageComponentForRoot})),
              document))), document, this.selectorMap),
        document,
      ))
      this.simplifiedHTML = next
      for (const line of next.split('\n')) {
        const mark = /^\s*\*?\[(\d+)\]</.exec(line)
        if (mark && !this.elementTextMap.has(Number(mark[1]))) this.elementTextMap.set(Number(mark[1]), line.trim())
      }
      return this.simplifiedHTML
    } finally {
      this.dispatchEvent(new Event('afterUpdate'))
    }
  }

  async inputText(index, text) {
    const {record, finish} = this.executionTrace('fill')
    const element = controllerElement(this.selectorMap, index)
    if (bindings && await boundInput(element, text, () => record('binding'))) {
      return finish({success: true, message: 'component input binding'})
    }
    if (isElRangePickerInput(element)) {
      const monthRange = isElMonthRangeInput(element)
      const root = element.closest('.el-date-editor')
      const inputs = root ? [...root.querySelectorAll(':scope > .el-range-input')] : []
      const end = inputs.indexOf(element)
      if (!isElRangePopupOpen(element)) {
        await clickElement(element, () => record('ordinary'))
      }
      const findCell = () => monthRange ? nativeMonthRangeCell(element, text) : nativeRangeDateCell(element, text)
      const findStep = () => monthRange ? nativeMonthRangeStep(element, text) : nativeRangeDateStep(element, text)
      let cell = findCell()
      for (let turns = 0; !cell && turns < 48; turns++) {
        const step = findStep()
        if (!step) break
        await clickRangePopupElement(step, element, () => record('ordinary'))
        cell = findCell()
      }
      if (!cell || !cell.isConnected || !cell.getBoundingClientRect().width) {
        return finish({success: false, message: 'Failed to input text: the exact native calendar day is unavailable'})
      }
      await clickRangePopupElement(cell, element, () => record('ordinary'))
      if (root?.classList.contains('el-date-editor--datetimerange') && end >= 0) {
        const popup = rangePopupDialog(element)
        const ownerWin = element.ownerDocument.defaultView
        const InputCtor = ownerWin?.HTMLInputElement ?? HTMLInputElement
        const ButtonCtor = ownerWin?.HTMLButtonElement ?? HTMLButtonElement
        const EventCtor = ownerWin?.Event ?? Event
        const timeMatch = / (\d{2}:\d{2}:\d{2})$/.exec(text || '')
        const desiredTime = timeMatch ? timeMatch[1] : (end === 1 ? '23:59:59' : '')
        if (popup && desiredTime) {
          const wraps = [...popup.querySelectorAll('.el-date-range-picker__time-header .el-date-range-picker__editors-wrap')]
          const timeInput = wraps[end]?.querySelectorAll('input')?.[1]
          if (timeInput instanceof InputCtor && !timeInput.readOnly && !timeInput.disabled) {
            if (timeMatch || (end === 1 && timeInput.value === '00:00:00')) {
              Object.getOwnPropertyDescriptor(InputCtor.prototype, 'value').set.call(timeInput, desiredTime)
              timeInput.dispatchEvent(new EventCtor('input', {bubbles: true}))
              timeInput.dispatchEvent(new EventCtor('change', {bubbles: true}))
            }
          }
        }
        if (popup && end === 1) {
          const confirmBtn = popup.querySelector('.el-picker-panel__footer button.is-plain:not(.is-text)')
          if (confirmBtn instanceof ButtonCtor && !confirmBtn.disabled && confirmBtn.isConnected) {
            await dispatchPointerClick(confirmBtn, confirmBtn, 250, () => record('ordinary'))
            pressed = confirmBtn
            element.blur()
          }
        }
      }
      return finish({success: true, message: `Input text (${text}) into element (${this.elementTextMap.get(index) ?? index}).`})
    }
    const result = await this.typed(index, element, text, () => record('ordinary'))
    return finish(result)
  }

  /** The generic `inputText`; what is neither an input nor a text area is left to it unless contenteditable. */
  async typed(index, element, text, invoked = () => {}) {
    if (!['INPUT', 'TEXTAREA'].includes(element.tagName)) {
      if (element.isContentEditable || element.getAttribute?.('contenteditable') === 'true') {
        try {
          await inputContentEditableElement(element, text, invoked)
          return {success: true, message: `Input text (${text}) into element (${this.elementTextMap.get(index) ?? index}).`}
        } catch (error) {
          return {success: false, message: `Failed to input text: ${error}`}
        }
      }
      notify(invoked)
      return super.inputText(index, text)
    }
    try {
      await inputTextElement(element, text, invoked)
      return {success: true, message: `Input text (${text}) into element (${this.elementTextMap.get(index) ?? index}).`}
    } catch (error) {
      return {success: false, message: `Failed to input text: ${error}`}
    }
  }

  async clickElement(index) {
    const {record, finish} = this.executionTrace('click')
    const element = controllerElement(this.selectorMap, index)
    const target = nativeControlElement(element)
    if (bindings && await boundClick(target, () => record('binding'))) {
      return finish({success: true, message: 'component click binding'})
    }
    const wrapper = findElSelectWrapperForClick(element, target, nativeControlElement)
    if (wrapper) {
      await clickElement(wrapper, () => record('ordinary'))
      return finish({success: true})
    }
    // The indexed submenu container's handler lives on its owned title.
    if (isElSubMenuContainer(element, target)) {
      record('ordinary')
      target.click()
      return finish({success: true})
    }
    try {
      await clickElement(element, () => record('ordinary'))
      return finish({success: true, message: `Clicked element (${this.elementTextMap.get(index) ?? index}).`})
    } catch (error) {
      return finish({success: false, message: `Failed to click element: ${error}`})
    }
  }
}
export function getElementByIndex(selectorMap, index) {
  return nativeControlElement(controllerElement(selectorMap, index))
}
export function readElementPageControl(element, options) {
  if (options?.onlyKind === 'page_size') return ordinaryControl(element, options)
  const record = bindings && boundRecord(element)
  return record ? {kind: 'record', ...record} : ordinaryControl(element, options)
}
export function readElementControlLabel(element) {
  return readElControlLabel(element, {findComponent: pageComponentForRoot})
}
export {readElMultiSelectTags as readElementMultiSelectTags}
export {readPageBlocker, readPageRecordRoute, readPageRoute, readPageQuery, readPageRead,
  readElementNavigation, readElementFormModel, restoreElementFormModel, readElementRowRecord, openPage,
  withObservationCache} from './page-facts.js'
export {acceptReadSource, installOverlayOffset, readConfirmBox, pressConfirmButton, readSubmitBusy} from './form-surface.js'
