/** Generic Element Plus form, dialog, message-box, loading/error, pagination, and overlay helpers. */
import {isElDateOrDatetimeRangeInput} from './date-picker.js'
import {collectLiveVNodes, isElAvailable, isElRendered, isElVisible} from './vue.js'

const FORM_SECRET = /pass(word)?|pwd|secret|token|credential|api[_-]?key|authorization|密码|密钥|令牌/i
const FORM_LIMITS = {depth: 8, nodes: 6000, bytes: 200000}
const PLACEHOLDER_PREFIX = /^(?:请输入|请选择)\s*/
const ASCII_PROP_NAME = /^[A-Za-z][A-Za-z0-9_.-]{0,40}$/

const CONFIRM_BOX = '.el-message-box'
const BUSY_SELECTORS = '.el-loading-mask, .el-button.is-loading, [aria-busy="true"]'
const OVERLAY_OFFSET_CSS = [
  '.el-overlay, .el-drawer__wrapper, .el-overlay-dialog, .is-message-box .el-overlay-message-box, .el-modal-dialog, .el-modal-drawer, .el-dialog__wrapper, .el-image-viewer__wrapper { right: var(--woa-drawer-offset, 0px) !important; }',
  ':root[data-woa-drawer-push] .el-overlay-dialog .el-dialog:not(.is-fullscreen), :root[data-woa-drawer-push] .el-dialog__wrapper .el-dialog:not(.is-fullscreen) { max-width: calc(100% - 32px) !important; }',
  ':root[data-woa-drawer-push] .el-overlay-dialog .el-dialog.is-fullscreen, :root[data-woa-drawer-push] .el-dialog__wrapper .el-dialog.is-fullscreen { max-width: 100% !important; }',
  ':root[data-woa-drawer-push] .el-overlay.is-drawer .el-drawer.rtl, :root[data-woa-drawer-push] .el-overlay.is-drawer .el-drawer.ltr, :root[data-woa-drawer-push] .el-modal-drawer .el-drawer.rtl, :root[data-woa-drawer-push] .el-modal-drawer .el-drawer.ltr, :root[data-woa-drawer-push] .el-drawer__wrapper .el-drawer.rtl, :root[data-woa-drawer-push] .el-drawer__wrapper .el-drawer.ltr { max-width: 100% !important; }',
  ':root[data-woa-drawer-push] .el-notification.right, :root[data-woa-drawer-push] .el-message.is-right { right: calc(16px + var(--woa-drawer-offset, 0px)) !important; }',
  ':root[data-woa-drawer-push] .el-message.is-center { left: calc((100% - var(--woa-drawer-offset, 0px)) / 2) !important; }',
].join('\n')
const OVERLAY_OFFSET_OWNERS_KEY = Symbol.for('woa.elOverlayOffsetOwners')

function overlayOffsetRegistry() {
  let owners = globalThis[OVERLAY_OFFSET_OWNERS_KEY]
  if (!(owners instanceof WeakMap)) {
    owners = new WeakMap()
    globalThis[OVERLAY_OFFSET_OWNERS_KEY] = owners
  }
  return owners
}

export function hasVisibleElLoading(doc) {
  return Array.from(doc.querySelectorAll('.el-loading-mask,.el-loading-spinner,[aria-busy="true"]')).some(isElVisible)
}

export function hasVisibleElError(doc) {
  return Array.from(doc.querySelectorAll('.el-message--error, .el-notification--error')).some(isElVisible)
}

function annotateSelectorLines(selectorMap, html, attrName, attrValue, predicate) {
  if (!html || !selectorMap?.size) return html
  const texts = html.split('\n')
  const posByIndex = new Map()
  for (let i = 0; i < texts.length; i++) {
    const m = /^\s*\*?\[(\d+)\]<(\w+)([^>]*?)(\s*\/?>.*)$/.exec(texts[i])
    if (m) posByIndex.set(Number(m[1]), i)
  }
  const attrRx = new RegExp(`\\b${attrName}=`)
  for (const [index, node] of selectorMap) {
    const el = node?.ref
    if (!el || !predicate(el, node)) continue
    const pos = posByIndex.get(index)
    if (pos === undefined) continue
    const line = texts[pos]
    const rec = /^(\s*\*?\[\d+\]<\w+)([^>]*?)(\s*(?:\/>|>.*))$/.exec(line)
    if (!rec || attrRx.test(rec[2])) continue
    texts[pos] = `${rec[1]}${rec[2]} ${attrName}="${attrValue}"${rec[3]}`
  }
  return texts.join('\n')
}

/** Annotate Element Plus required form controls (`.el-form-item.is-required`) with `aria-required="true"` in the observed tree. */
export function annotateElRequiredControls(selectorMap, html) {
  return annotateSelectorLines(selectorMap, html, 'aria-required', 'true', el =>
    String(el.tagName || '').toUpperCase() !== 'BUTTON' && Boolean(el.closest?.('.el-form-item.is-required')))
}

/** Expose `.el-form-item .el-switch` controls omitted or collapsed by inner checkboxes so form prefill sees `role=switch`. */
export function withElFormSwitches(selectorMap, html, doc = document) {
  if (!doc || !selectorMap) return html
  const texts = (html || '').split('\n')
  const byRef = new Map()
  for (const [index, node] of selectorMap) {
    if (node?.ref) byRef.set(node.ref, index)
  }
  const posByIndex = new Map()
  for (let i = 0; i < texts.length; i++) {
    const m = /^\s*\*?\[(\d+)\]</.exec(texts[i])
    if (m) posByIndex.set(Number(m[1]), i)
  }
  let top = Math.max(0, ...selectorMap.keys())
  const appended = []
  for (const sw of doc.querySelectorAll('.el-form-item .el-switch')) {
    if (!isElVisible(sw) || sw.closest('.el-table')) continue
    const item = sw.closest('.el-form-item')
    if (!item || item.querySelectorAll('.el-switch').length !== 1) continue
    const rawLabel = String(item?.querySelector?.('.el-form-item__label')?.textContent || '')
      .replace(/\s+/g, ' ').replace(/[：:]+$/, '').trim()
    if (!rawLabel || rawLabel.length > 80 || /[<>\r\n]/.test(rawLabel)) continue
    const inner = sw.querySelector('input[type="checkbox"]')
    const checked = sw.classList.contains('is-checked')
      || sw.getAttribute('aria-checked') === 'true'
      || Boolean(inner?.checked)
    let matchedIndex = byRef.get(sw)
    if (matchedIndex === undefined && inner) matchedIndex = byRef.get(inner)
    if (matchedIndex === undefined) {
      for (const [idx, node] of selectorMap) {
        if (node?.ref && sw.contains(node.ref)) {
          matchedIndex = idx
          break
        }
      }
    }
    if (matchedIndex !== undefined) {
      const entry = selectorMap.get(matchedIndex)
      if (entry) entry.ref = sw
      byRef.set(sw, matchedIndex)
      const pos = posByIndex.get(matchedIndex)
      if (pos !== undefined) {
        const prefix = /^(\s*\*?)\[\d+\]</.exec(texts[pos])?.[1] ?? ''
        texts[pos] = `${prefix}[${matchedIndex}]<div role=switch aria-checked="${checked}">${rawLabel} />`
      }
      continue
    }
    const index = ++top
    selectorMap.set(index, {ref: sw, tagName: 'div', isInteractive: true, highlightIndex: index})
    byRef.set(sw, index)
    appended.push(`[${index}]<div role=switch aria-checked="${checked}">${rawLabel} />`)
  }
  const updated = texts.join('\n')
  return appended.length ? (updated ? updated + '\n' + appended.join('\n') : appended.join('\n')) : updated
}

/** Expose visible `.el-form-item .el-select__wrapper` controls omitted from the interactive DOM snapshot (e.g. labelless filter selects). */
export function withElFormSelects(selectorMap, html, doc = document, {findComponent} = {}) {
  if (!doc || !selectorMap) return html
  const texts = (html || '').split('\n')
  const byRef = new Map()
  for (const [index, node] of selectorMap) {
    if (node?.ref) byRef.set(node.ref, index)
  }
  const posByIndex = new Map()
  for (let i = 0; i < texts.length; i++) {
    const m = /^\s*\*?\[(\d+)\]</.exec(texts[i])
    if (m) posByIndex.set(Number(m[1]), i)
  }
  const collectDescendantIndices = (wrapper, selectRoot) => {
    const indices = []
    for (const [index, node] of selectorMap) {
      const ref = node?.ref
      if (!(ref instanceof Element)) continue
      if (ref === wrapper || ref === selectRoot
          || wrapper.contains(ref) || (selectRoot && selectRoot.contains(ref))) {
        indices.push(index)
      }
    }
    return indices
  }
  const escAttr = (val) => String(val || '').replace(/"/g, '&quot;').replace(/[<>\r\n]/g, ' ').trim()
  let top = Math.max(0, ...selectorMap.keys())
  const appended = []
  for (const wrapper of doc.querySelectorAll('.el-form-item .el-select__wrapper')) {
    if (!isElVisible(wrapper) || wrapper.closest('.el-table')) continue
    if (wrapper.classList.contains('is-disabled') || wrapper.getAttribute('aria-disabled') === 'true') continue
    const item = wrapper.closest('.el-form-item')
    if (!item || item.querySelectorAll('.el-select__wrapper').length !== 1) continue
    const selectRoot = wrapper.closest('.el-select')
    const descendantIndices = collectDescendantIndices(wrapper, selectRoot)
    if (descendantIndices.some(idx => posByIndex.has(idx))) continue
    const rawItemLabel = String(item.querySelector?.('.el-form-item__label')?.textContent || '')
      .replace(/\s+/g, ' ').replace(/[：:]+$/, '').trim()
    const rawLabel = rawItemLabel || String(readElFormItemFallbackLabel(item, wrapper, {findComponent, allowProp: false}) || '').trim()
    const innerInput = wrapper.querySelector('input')
    const secretIdent = [
      rawLabel,
      item.getAttribute?.('prop'),
      innerInput?.getAttribute?.('name'),
      innerInput?.id,
    ].some(v => v && FORM_SECRET.test(String(v)))
    if (!rawLabel || rawLabel.length > 80 || /[<>\r\n]/.test(rawLabel) || secretIdent) continue
    const itemLabelEl = item.querySelector?.('.el-form-item__label')
    if (itemLabelEl && byRef.has(itemLabelEl) && posByIndex.has(byRef.get(itemLabelEl))) continue
    const cleanShown = (val) => String(val || '').replace(/\s+/g, ' ').replace(/[<>\r\n]/g, ' ').trim()
    const selectedText = Array.from(wrapper.querySelectorAll('.el-select__selected-item'))
      .filter(el =>
        !el.classList.contains('el-select__placeholder')
        && !el.classList.contains('is-transparent')
        && !el.classList.contains('el-select__input-wrapper'))
      .map(el => cleanShown(el.textContent))
      .filter(Boolean)
      .join('、')
    const placeholderText = cleanShown(wrapper.querySelector('.el-select__placeholder')?.textContent)
    const shown = (selectedText || placeholderText || cleanShown(rawLabel)).slice(0, 80)
    const escLabel = escAttr(rawLabel)
    const matchedIndex = descendantIndices[0]
    if (matchedIndex !== undefined) {
      const entry = selectorMap.get(matchedIndex)
      if (entry) entry.ref = wrapper
      byRef.set(wrapper, matchedIndex)
      appended.push(`[${matchedIndex}]<div role=combobox aria-haspopup=listbox aria-label="${escLabel}" title="${escLabel}">${shown} />`)
      continue
    }
    const index = ++top
    selectorMap.set(index, {ref: wrapper, tagName: 'div', isInteractive: true, highlightIndex: index})
    byRef.set(wrapper, index)
    appended.push(`[${index}]<div role=combobox aria-haspopup=listbox aria-label="${escLabel}" title="${escLabel}">${shown} />`)
  }
  const updated = texts.join('\n')
  return appended.length ? (updated ? updated + '\n' + appended.join('\n') : appended.join('\n')) : updated
}

function isElPickerDialog(dialog, doc) {
  if (!dialog) return false
  const title = String(
    dialog.querySelector?.('.el-dialog__title,.el-dialog__header')?.textContent || '',
  ).replace(/\s+/g, ' ').trim()
  if (/分配|授权|权限|绑定/.test(title)) return false
  if (!dialog.querySelector?.('.el-table,.el-tree,.el-transfer')
      || dialog.querySelector?.('form.el-form .el-form-item.is-required')) return false
  if (/^选择/.test(title)) return true
  if (/选择/.test(title)) {
    const openLayers = doc
      ? Array.from(doc.querySelectorAll('.el-dialog,.el-drawer,dialog[open]')).filter(isElVisible).length
      : 0
    return openLayers >= 2
  }
  return false
}

/** Return whether an element is a live non-submit confirmation button in a picker, filter popover, or selection sub-dialog. */
export function isElPickerConfirmButton(element) {
  if (!(element instanceof Element)) return false
  if (String(element.tagName || '').toUpperCase() !== 'BUTTON') return false
  if (String(element.getAttribute?.('type') || '').toLowerCase() === 'submit') return false
  const label = String(element.textContent || '').replace(/\s+/g, '')
  if (!['确定', '确认', 'OK'].includes(label)) return false
  const dialog = element.closest?.('[role="dialog"],.el-dialog')
  const outerForm = element.closest?.('form')
  if (outerForm && (!dialog || dialog.contains(outerForm))) return false
  if (element.closest?.('.el-picker-panel__footer')) return true
  const popover = element.closest?.('.el-popover,.el-popper')
  if (popover && !dialog && !popover.querySelector?.('form')) {
    const hasFilterControl = Boolean(popover.querySelector?.('.el-select,.el-input,.el-date-editor'))
    const hasResetBtn = Array.from(popover.querySelectorAll?.('button') || []).some(btn => {
      if (btn === element) return false
      const t = String(btn.textContent || '').replace(/\s+/g, '')
      return t === '清空' || t === '重置'
    })
    if (hasFilterControl && hasResetBtn) return true
  }
  return isElPickerDialog(dialog, element.ownerDocument)
}

function cleanElHint(value) {
  return String(value || '').replace(/\s+/g, ' ').replace(PLACEHOLDER_PREFIX, '').replace(/[：:]+$/, '').trim()
}

function elSelectPlaceholderText(root, findComponent) {
  const selectRoot = root?.matches?.('.el-select') ? root : root?.closest?.('.el-select')
  if (!selectRoot) return ''
  const attrPh = cleanElHint(
    selectRoot.getAttribute?.('placeholder')
    || selectRoot.querySelector?.('input[placeholder]')?.getAttribute?.('placeholder')
    || '',
  )
  if (attrPh) return attrPh
  const compPh = cleanElHint(
    typeof findComponent === 'function' ? (findComponent(selectRoot, 'ElSelect', true)?.instance?.props?.placeholder || '') : '',
  )
  if (compPh) return compPh
  const ph = selectRoot.querySelector('.el-select__placeholder.is-transparent')
  return ph ? cleanElHint(ph.textContent || '') : ''
}

function readElHintLabel(target, findComponent) {
  const aria = cleanElHint(target.getAttribute?.('aria-label') || target.closest?.('.el-select,.el-input')?.getAttribute?.('aria-label') || '')
  if (aria && aria.length <= 40) return aria
  const ph = cleanElHint(target.getAttribute?.('placeholder') || '') || elSelectPlaceholderText(target, findComponent)
  if (ph && ph.length <= 40) return ph
  return null
}

function readElFormItemFallbackLabel(item, element, {findComponent, allowProp = false, hasItemLabel = false} = {}) {
  if (!item || item.closest?.('.el-table')) return null
  const isNodeVisible = node =>
    !node.disabled && !node.closest?.('[hidden],[aria-hidden="true"],[style*="display: none"],[style*="display:none"]')
  const visibleInputs = Array.from(
    item.querySelectorAll('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="file"]):not([type="button"]):not([type="submit"]),textarea'),
  ).filter(isNodeVisible)
  const cleanPh = el => cleanElHint(el.getAttribute?.('placeholder') || '') || elSelectPlaceholderText(el, findComponent)
  if (element && visibleInputs.length >= 2) {
    const ph = cleanPh(element)
    if (ph && ph.length <= 40 && visibleInputs.filter(n => cleanPh(n) === ph).length === 1) {
      return ph
    }
    return null
  }
  if (hasItemLabel) return null
  const matchesSingleControl = (ctrl) =>
    !element || ctrl === element || Boolean(element.contains?.(ctrl) || ctrl.contains?.(element))
  const visibleSelects = visibleInputs.length === 0
    ? Array.from(item.querySelectorAll('.el-select,.el-select__wrapper,[role="combobox"]')).filter(node =>
        isNodeVisible(node) && !node.parentElement?.closest?.('.el-select,.el-select__wrapper,[role="combobox"]'))
    : []
  if (visibleInputs.length === 1 && matchesSingleControl(visibleInputs[0])) {
    const hint = readElHintLabel(visibleInputs[0], findComponent)
    if (hint) return hint
  } else if (visibleInputs.length === 0 && visibleSelects.length === 1 && matchesSingleControl(visibleSelects[0])) {
    const hint = readElHintLabel(visibleSelects[0], findComponent)
    if (hint) return hint
  }
  const hasSingleControl =
    (visibleInputs.length === 1 && matchesSingleControl(visibleInputs[0]))
    || (visibleInputs.length === 0 && visibleSelects.length === 1 && matchesSingleControl(visibleSelects[0]))
  if (allowProp && hasSingleControl) {
    const rawProp = String(
      item.getAttribute?.('prop')
      || item.getAttribute?.('data-prop')
      || (typeof findComponent === 'function' ? findComponent(item, 'ElFormItem', true)?.instance?.props?.prop : '')
      || '',
    ).trim()
    if (rawProp && ASCII_PROP_NAME.test(rawProp) && !FORM_SECRET.test(rawProp)) return rawProp
  }
  return null
}

/** Read an Element Plus form-item fallback label when DOM labels are shared/absent (line tables, rich text, switches, multi-input items, labelless filters). */
export function readElControlLabel(element, {findComponent} = {}) {
  if (!(element instanceof Element)) return null
  // Master-detail table cells inside an el-form must never collapse to bare placeholder/label (e.g. "备注").
  const formTableRow = element.closest?.('.el-form .el-table .el-table__body-wrapper tbody > tr')
  if (formTableRow) {
    const table = formTableRow.closest?.('.el-table')
    const cell = element.closest?.('td,th')
    if (table && cell instanceof HTMLTableCellElement && cell.closest?.('tr') === formTableRow) {
      const headerRow = table.querySelector(':scope > .el-table__inner-wrapper > .el-table__header-wrapper thead tr:last-child, :scope > .el-table__header-wrapper thead tr:last-child')
      const heads = headerRow ? [...headerRow.querySelectorAll('th')] : []
      const colHeader = (heads[cell.cellIndex]?.textContent || '').replace(/\s+/g, '').trim()
      const rows = [...table.querySelectorAll('.el-table__body-wrapper tbody > tr')]
        .filter(r => r.closest?.('.el-table') === table)
      const rowIdx = rows.indexOf(formTableRow) + 1
      if (rowIdx >= 1 && colHeader && colHeader.length <= 40) {
        return `明细第${rowIdx}行·${colHeader}`
      }
    }
    return null
  }
  const item = element.closest?.('.el-form-item')
  if (!item) {
    const popover = element.closest?.('.el-popover,.el-popper')
    if (popover && !popover.closest?.('[role="dialog"],dialog')) {
      return readElHintLabel(element, findComponent)
    }
    const dialog = element.closest?.('[role="dialog"],.el-dialog')
    if (dialog && !element.closest?.('form') && isElPickerDialog(dialog, element.ownerDocument)
        && element.matches?.('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="file"]):not([type="button"]):not([type="submit"])')) {
      return readElHintLabel(element, findComponent)
    }
    return null
  }
  const cleanItemLabel = () => String(item.querySelector?.('.el-form-item__label')?.textContent || '')
    .replace(/\s+/g, ' ').replace(/[：:]+$/, '').trim()
  const isEditableRoot = (node) => node.getAttribute?.('contenteditable') === 'true'
    || (Boolean(node.isContentEditable) && !node.parentElement?.isContentEditable)
  if (isEditableRoot(element)) {
    const roots = Array.from(item.querySelectorAll('[contenteditable="true"]')).filter(isEditableRoot)
    if (roots.length === 1 && roots[0] === element) {
      return cleanItemLabel() || null
    }
    return null
  }
  if (element.getAttribute?.('role') === 'switch' || element.closest?.('.el-switch')) {
    const switches = item.querySelectorAll('.el-switch')
    const singleSwitch = (switches.length === 1 && switches[0].contains(element))
      || (!switches.length && item.querySelectorAll('[role="switch"]').length === 1)
    if (singleSwitch) return cleanItemLabel() || null
    return null
  }
  if (element.matches?.('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="file"]):not([type="button"]):not([type="submit"]),textarea,.el-select,.el-select__wrapper,[role="combobox"]')
      && !element.closest?.('.el-date-editor--daterange,.el-date-editor--datetimerange,.el-date-editor--monthrange')) {
    return readElFormItemFallbackLabel(item, element, {findComponent, allowProp: true, hasItemLabel: Boolean(cleanItemLabel())})
  }
  return null
}

export function readElPaginationTotals(doc) {
  return Array.from(doc.querySelectorAll('.el-pagination__total'))
    .filter(element => isElVisible(element) && !element.closest('[role="dialog"],dialog'))
    .map(element => Number((element.textContent || '').replace(/[^0-9]/g, '')))
}

export function readElPaginationControl(element, findComponent) {
  const root = element.closest('.el-pagination')
  if (!root) return undefined
  // The rows-per-page choice of the same pagination: its own select, nothing else in it.
  const sizes = element.closest('.el-pagination__sizes')
  if (sizes && root.contains(sizes)) {
    const owner = findComponent(root, 'ElPagination')
    const size = owner?.instance.props?.pageSize
    // Only the select's own hit area or input: what is inside them is not a control.
    if (!owner || !Number.isSafeInteger(size) || size < 1 ||
        !element.matches('.el-select__wrapper,input[role="combobox"]') ||
        element.matches(':disabled,.is-disabled,[aria-disabled="true"]')) return undefined
    return {kind: 'page_size', pageSize: size}
  }
  const target = element.closest('button.btn-prev,button.btn-next,li.number')
  if (!target || !root.contains(target) || target.matches(':disabled,.is-disabled,[aria-disabled="true"]')) return undefined
  const binding = findComponent(root, 'ElPagination')
  if (!binding) return undefined
  const {currentPage, pageSize, total} = binding.instance.props
  if (![currentPage, pageSize, total].every(Number.isSafeInteger) || currentPage < 1 || pageSize < 1 || total < 0) return undefined
  const page = target.matches('.btn-prev') ? currentPage - 1 : target.matches('.btn-next') ? currentPage + 1 : Number(target.textContent.trim())
  if (!Number.isSafeInteger(page) || page < 1 || page > Math.ceil(total / pageSize) || page === currentPage) return undefined
  return {kind: 'pagination', page, pageSize}
}

export function readElFormFacets(doc, visibleFn = isElVisible) {
  const facts = []
  for (const item of Array.from(doc.querySelectorAll('.el-form-item')).filter(visibleFn)) {
    if (item.closest('[role="dialog"],dialog')) continue
    const label = item.querySelector('.el-form-item__label')?.textContent?.trim()
    if (!label) continue
    const filled = item.querySelector(
      '.el-select__selected-item:not(.is-hidden), .el-radio.is-checked, .el-radio-button.is-active, .el-checkbox.is-checked, .el-checkbox-button.is-checked, .el-switch.is-checked')
      || Array.from(item.querySelectorAll('input:not([type="hidden"]), textarea'))
        .filter(visibleFn).some(input => input.value !== '')
    if (filled && facts.length < 16) facts.push({kind: 'filter', name: label})
  }
  return facts
}

/** A plain-data copy of the form's model: bounded, no functions, credentials named and left out. */
function cloneElFormModel(model) {
  const withheld = [], active = new Set()
  let nodes = 0
  const walk = (value, depth, path) => {
    if (++nodes > FORM_LIMITS.nodes) throw new Error('too_many_values')
    if (depth > FORM_LIMITS.depth) throw new Error('too_deep')
    if (value === null || typeof value === 'string' || typeof value === 'boolean') return value
    // As JSON.stringify, which is what the page sends: a number that is not finite is null.
    // Strip binary64 floating-point tail noise (e.g. 1370.13 + 1381.43 = 2751.5600000000004).
    if (typeof value === 'number') {
      if (!Number.isFinite(value)) return null
      return Number.isInteger(value) ? value : Number(value.toPrecision(15))
    }
    if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value.toISOString()
    if (typeof value !== 'object') return undefined
    if (active.has(value)) throw new Error('cyclic')
    active.add(value)
    try {
      if (Array.isArray(value)) return value.map((item, index) => walk(item, depth + 1, path + '.' + index) ?? null)
      const out = {}
      for (const key of Object.keys(value)) {
        if (FORM_SECRET.test(key)) { withheld.push(path ? path + '.' + key : key); continue }
        const item = walk(value[key], depth + 1, path ? path + '.' + key : key)
        if (item !== undefined) out[key] = item
      }
      return out
    } finally { active.delete(value) }
  }
  try {
    const data = walk(model, 0, '')
    return JSON.stringify(data).length <= FORM_LIMITS.bytes ? {data, withheld} : {unreadable: 'too_large'}
  } catch (error) { return {unreadable: String(error?.message || 'not_data').slice(0, 40)} }
}

/** JSON structure equality: property order is immaterial, scalar types and arrays are exact. */
export function sameElFormStructure(left, right) {
  if (left === right) return true
  if (left === null || right === null || typeof left !== 'object' || typeof right !== 'object') return false
  if (Array.isArray(left) || Array.isArray(right)) return Array.isArray(left) && Array.isArray(right) &&
    left.length === right.length && left.every((value, index) => sameElFormStructure(value, right[index]))
  const keys = Object.keys(left)
  return keys.length === Object.keys(right).length && keys.every(key =>
    Object.hasOwn(right, key) && sameElFormStructure(left[key], right[key]))
}

/** Read visible tag chip texts inside an Element Plus multi-select (`.el-select`). */
export function readElMultiSelectTags(element) {
  if (!(element instanceof Element) || !element.isConnected) return []
  const selectRoot = element.matches?.('.el-select') ? element : element.closest?.('.el-select')
  if (!selectRoot) return []
  const popupId = element.getAttribute?.('aria-controls') || element.getAttribute?.('aria-owns')
  const popup = popupId && /^[A-Za-z][A-Za-z0-9_:.-]{0,199}$/.test(popupId)
    ? element.ownerDocument?.querySelector?.(`[id="${popupId}"]`)
    : null
  const isMultiple = selectRoot.matches('.el-select--multiple')
    || Boolean(selectRoot.querySelector('.el-select__tags,.el-tag'))
    || element.getAttribute?.('aria-multiselectable') === 'true'
    || popup?.getAttribute?.('aria-multiselectable') === 'true'
  if (!isMultiple) return []
  const tags = []
  const seen = new Set()
  const chipNodes = selectRoot.querySelectorAll('.el-select__selection .el-tag, .el-select__tags .el-tag, .el-select__selected-item.el-tag, .el-tag')
  for (const tag of chipNodes) {
    if (tag.classList?.contains('is-transparent') || tag.closest?.('[hidden],[aria-hidden="true"]')) continue
    const labelNode = tag.querySelector?.('.el-select__tags-text') ?? tag
    const clone = labelNode.cloneNode(true)
    if (clone instanceof Element) {
      for (const rm of clone.querySelectorAll('.el-tag__close,.el-icon')) rm.remove()
    }
    const text = (clone.textContent || '').replace(/\s+/g, ' ').trim()
    if (!text || seen.has(text)) continue
    seen.add(text)
    tags.push(text)
  }
  return tags
}

function shownInFormItem(root) {
  const parts = []
  for (const sel of root.querySelectorAll('.el-select')) {
    const tags = readElMultiSelectTags(sel)
    if (tags.length) {
      parts.push(...tags)
      continue
    }
    for (const node of sel.querySelectorAll('.el-select__selected-item:not(.is-transparent)')) {
      if (node.closest?.('[hidden],[aria-hidden="true"]') || node.querySelector?.('.el-select__input')) continue
      const text = (node.textContent || '').replace(/\s+/g, ' ').trim()
      if (text) parts.push(text)
    }
  }
  for (const node of root.querySelectorAll('.el-radio.is-checked,.el-radio-button.is-active,.el-checkbox.is-checked,.el-checkbox-button.is-checked,.el-tag')) {
    if (node.closest('.el-select')) continue
    const text = (node.textContent || '').replace(/\s+/g, ' ').trim()
    if (text) parts.push(text)
  }
  for (const sw of root.querySelectorAll('.el-switch')) {
    if (!isElRendered(sw)) continue
    const checked = sw.classList.contains('is-checked')
      || sw.getAttribute('aria-checked') === 'true'
      || Boolean(sw.querySelector('input')?.checked)
    parts.push(checked ? '开启' : '关闭')
  }
  for (const ce of root.querySelectorAll('[contenteditable="true"]')) {
    if (!isElRendered(ce)) continue
    const text = (ce.textContent || '').replace(/\s+/g, ' ').trim()
    if (text) parts.push(text)
  }
  for (const node of root.querySelectorAll('input:not([type="hidden"]):not([type="password"]),textarea')) {
    if (node.closest('.el-select,.el-switch,.el-radio,.el-radio-button,.el-checkbox,.el-checkbox-button')) continue
    const text = String(node.value || '').trim()
    if (text) parts.push(text)
  }
  return [...new Set(parts)].join('、').slice(0, 200)
}

export function readElFormModel(element, {findComponent, readSource}) {
  if (!(element instanceof HTMLElement) || !element.isConnected) return undefined
  const dialog = element.closest('[role="dialog"],dialog') || element.closest('form.el-form')
  if (!dialog) return undefined
  const forms = (dialog.matches('form.el-form') ? [dialog] : Array.from(dialog.querySelectorAll('form.el-form'))).filter(isElRendered)
  const roots = forms.filter(form => !forms.some(other => other !== form && other.contains(form)))
  if (Array.from(dialog.querySelectorAll('.el-loading-mask')).some(isElRendered)) return {unreadable: 'still_loading'}
  if (forms.length > 32 || roots.length !== 1) return {unreadable: roots.length ? 'several_forms' : 'no_form'}
  const form = roots[0], bound = findComponent(form, 'ElForm', true)
  if (!bound) return {unreadable: 'form_component_not_found'}
  const model = bound.instance.props?.model
  if (!model || typeof model !== 'object' || Array.isArray(model)) return {unreadable: 'model_not_an_object'}
  const copy = cloneElFormModel(model)
  if (copy.unreadable) return {unreadable: copy.unreadable}
  const id = model.id
  const hasId = id !== undefined && id !== null && id !== ''
  if (hasId && !(typeof id === 'number' && Number.isSafeInteger(id) && id > 0
      || typeof id === 'string' && /^[1-9][0-9]{0,19}$/.test(id))) return {unreadable: 'record_id_not_plain'}
  const items = [], invalid = []
  for (const node of collectLiveVNodes(bound.instance)) {
    const component = node.component
    if (!component || (component.type?.name || component.type?.__name) !== 'ElFormItem') continue
    const prop = component.props?.prop, root = component.subTree?.el
    if (typeof prop !== 'string' || !prop || !(root instanceof HTMLElement) || !root.isConnected) continue
    let label = String(component.props.label || root.querySelector('.el-form-item__label')?.textContent || '')
      .replace(/\s+/g, ' ').trim().slice(0, 120)
    if (!label && !root.closest('.el-table')) {
      label = String(readElFormItemFallbackLabel(root, null, {findComponent, allowProp: false}) || '').slice(0, 120)
    }
    items.push({prop, label, display: isElRendered(root) ? shownInFormItem(root) : ''})
    if (root.classList.contains('is-error')) invalid.push(prop)
    if (items.length >= 400) break
  }
  const title = (dialog.querySelector('.el-dialog__header')?.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 120)
  return {
    model: copy.data, withheld: copy.withheld, invalid: invalid.slice(0, 40), items, title,
    mode: hasId ? 'update' : 'create', record_id: hasId ? String(id) : '',
    source: readSource?.(hasId ? id : ''),
  }
}

export async function restoreElFormModel(element, request, {findComponent, readModel}) {
  const allowInvalid = request?.allowInvalid === true
  const before = readModel(element)
  if (!before || before.unreadable || (!allowInvalid && before.withheld?.length) || !request ||
      !sameElFormStructure(before.model, request.expected) ||
      !request.values || typeof request.values !== 'object' || Array.isArray(request.values)) return false
  const rawUnset = request.unset === undefined ? [] : request.unset
  if (!Array.isArray(rawUnset) || (!allowInvalid && rawUnset.length > 0)) return false
  const area = element.closest('[role="dialog"],dialog') || element.closest('form.el-form')
  const forms = area?.matches('form.el-form') ? [area] : [...(area?.querySelectorAll('form.el-form') || [])]
  const root = forms.find(form => !forms.some(other => other !== form && other.contains(form)))
  const bound = root && findComponent(root, 'ElForm', true)
  const model = bound?.instance.props?.model
  const values = cloneElFormModel(request.values)
  const badKey = key => key === 'id' || key === '__proto__' || key === 'constructor' || key === 'prototype' || FORM_SECRET.test(key)
  if (!model || values.unreadable || values.withheld.length || Object.keys(values.data).some(key =>
      badKey(key) || (!allowInvalid && !Object.hasOwn(model, key)))) return false
  const unset = []
  for (const key of rawUnset) {
    if (typeof key !== 'string' || !key || badKey(key) || Object.hasOwn(values.data, key)) return false
    unset.push(key)
  }
  const validate = bound.instance.exposed?.validate || bound.instance.proxy?.validate
  const clearValidate = bound.instance.exposed?.clearValidate || bound.instance.proxy?.clearValidate
  if (!allowInvalid && typeof validate !== 'function') return false
  const keys = Object.keys(values.data)
  if (!keys.length && !unset.length) return false
  const draftExpected = {...before.model, ...values.data}
  for (const key of unset) delete draftExpected[key]
  const expected = cloneElFormModel(draftExpected).data
  const hadTouchedKey = Object.create(null)
  const priorTouchedValue = Object.create(null)
  for (const key of [...keys, ...unset]) {
    hadTouchedKey[key] = Object.hasOwn(model, key)
    if (hadTouchedKey[key]) priorTouchedValue[key] = model[key]
  }
  const cloneFormValue = (val, depth = 0) => {
    if (depth >= 6 || val === null || typeof val !== 'object') return val
    if (Array.isArray(val)) return val.map(item => cloneFormValue(item, depth + 1))
    const proto = Object.getPrototypeOf(val)
    if (proto === Object.prototype || proto === null) {
      const copy = {}
      for (const [k, v] of Object.entries(val)) copy[k] = cloneFormValue(v, depth + 1)
      return copy
    }
    return val
  }
  const applyBaselineValues = () => {
    for (const key of unset) model[key] = undefined
    for (const key of keys) {
      model[key] = cloneFormValue(values.data[key])
    }
  }
  try {
    applyBaselineValues()
    await Promise.resolve()
    if (allowInvalid) {
      const mid = readModel(element)
      if (mid && !mid.unreadable && !sameElFormStructure(mid.model, expected)) {
        // Reactive watchers triggered by unsetting/restoring a driving key can overwrite
        // derived fields in the first microtask; one idempotent reapply settles them.
        applyBaselineValues()
        await Promise.resolve()
      }
      if (typeof clearValidate === 'function') {
        try { clearValidate([...keys, ...unset]) } catch { clearValidate() }
      }
    } else if (await validate() === false) {
      throw new Error('application validation refused')
    }
    await Promise.resolve()
    const after = readModel(element)
    if (!after || after.unreadable || (!allowInvalid && (after.withheld?.length || after.invalid?.length)) ||
        !sameElFormStructure(after.model, expected)) throw new Error('restored form changed')
    return true
  } catch {
    // Validation and reactive dependencies can modify other fields too. Restore the complete
    // before-image, never leave a partially restored business form for an accidental save.
    for (const key of Object.keys(model)) {
      if (FORM_SECRET.test(key) && before.withheld?.length) continue
      if (Object.hasOwn(hadTouchedKey, key)) {
        if (hadTouchedKey[key]) model[key] = cloneFormValue(priorTouchedValue[key])
        else delete model[key]
      } else if (!Object.hasOwn(before.model, key)) {
        delete model[key]
      }
    }
    for (const [key, value] of Object.entries(before.model)) {
      model[key] = cloneFormValue(value)
    }
    await Promise.resolve()
    return false
  }
}

export async function bindElInput(element, text, invoked = () => {}, {
  readControl,
  bindRangeInput,
  currentPageOwner,
}) {
  if (!isElAvailable(element) || element.readOnly || readControl(element)?.kind !== 'query' ||
      !element.matches('input:not([type="password"]):not([type="file"]),textarea')) return false
  if (isElDateOrDatetimeRangeInput(element)) {
    return bindRangeInput(element, text, invoked)
  }
  if (element.getAttribute('role') === 'combobox') return false
  const nodes = collectLiveVNodes(currentPageOwner()).filter(node => typeof node.type === 'string' && node.el === element
    && typeof node.props?.onInput === 'function')
  if (nodes.length !== 1) return false
  const node = nodes[0]
  try { invoked() } catch { /* Diagnostic collection is not part of the input. */ }
  element.value = text
  const event = new Event('input', {bubbles: false})
  Object.defineProperties(event, {target: {value: element}, currentTarget: {value: element}})
  await node.props.onInput(event)
  if (typeof node.props.onChange === 'function') await node.props.onChange(event)
  await Promise.resolve()
  return true
}

export async function bindElClick(element, invoked = () => {}, {
  readControl,
  readRow,
  currentPageOwner,
}) {
  if (!isElAvailable(element)) return false
  const query = readControl(element)
  const row = readRow(element)
  const list = element.closest('[role="listbox"]')
  const owners = list?.id ? [...document.querySelectorAll('input[role="combobox"][aria-controls]')]
    .filter(input => input.getAttribute('aria-controls') === list.id && isElAvailable(input) &&
      ['query', 'page_size'].includes(readControl(input)?.kind)) : []
  const family = element.closest('[role="tab"],.el-pagination') || query?.kind === 'query'
    || row && element.matches('button,a') || element.getAttribute('role') === 'option' && owners.length === 1
  // Modal editors, business controls and unclassified structures retain the
  // ordinary path; binding cannot widen their server-side admission.
  if (!family || element.closest('[role="dialog"],dialog')) return false
  const nodes = collectLiveVNodes(currentPageOwner()).filter(node => typeof node.type === 'string' &&
    node.el instanceof HTMLElement && (node.el === element || node.el.contains(element)) &&
    typeof node.props?.onClick === 'function')
    .sort((a, b) => a.el === b.el ? 0 : a.el.contains(b.el) ? 1 : -1)
  if (!nodes.length || nodes.length > 1 && nodes[0].el === nodes[1].el) return false
  const node = nodes[0]
  const event = new MouseEvent('click', {bubbles: false, cancelable: true})
  Object.defineProperties(event, {target: {value: element}, currentTarget: {value: node.el}})
  try { invoked() } catch { /* Diagnostic collection is not part of the click. */ }
  await node.props.onClick(event)
  // A callback may navigate; never replay it when arrival is still pending.
  await Promise.resolve()
  return true
}

/** The open Element Plus message box, if one is on the page. */
export function readElConfirmBox(doc = document) {
  const box = Array.from(doc.querySelectorAll(CONFIRM_BOX)).find(isElRendered)
  if (!box) return {open: false}
  return {
    open: true,
    title: (box.querySelector('.el-message-box__title')?.textContent ?? '').trim(),
    text: (box.querySelector('.el-message-box__message')?.textContent ?? '').trim(),
    buttons: Array.from(box.querySelectorAll('.el-message-box__btns button'))
      .map(button => (button.textContent ?? '').trim()).filter(Boolean),
  }
}

/** Press one button of the open Element Plus message box by its exact label; false if not offered. */
export function pressElConfirmButton(label, doc = document) {
  const box = Array.from(doc.querySelectorAll(CONFIRM_BOX)).find(isElRendered)
  const matches = Array.from(box?.querySelectorAll('.el-message-box__btns button') ?? [])
    .filter(button => (button.textContent ?? '').replace(/\s+/g, ' ').trim() === label && !button.disabled)
  if (matches.length !== 1) return false
  matches[0].click()
  return true
}

export function hasElBusyIndicator(doc = document) {
  return Array.from(doc.querySelectorAll(BUSY_SELECTORS)).some(isElRendered)
}

function discoverCspNonce(doc) {
  const withNonce = doc.querySelector?.('style[nonce], script[nonce]')
  const attr = withNonce?.nonce || withNonce?.getAttribute?.('nonce')
  if (attr) return attr
  return doc.querySelector?.('meta[property="csp-nonce"], meta[name="csp-nonce"]')?.getAttribute?.('content') || ''
}

/** Keep Element Plus fixed overlays/drawers clear of the side-by-side assistant drawer. */
export function installElOverlayOffset(doc = document, {styleId = 'woa-el-overlay-offset'} = {}) {
  if (!doc || !doc.documentElement) return () => {}
  const overlayOffsetOwners = overlayOffsetRegistry()
  let entry = overlayOffsetOwners.get(doc)
  if (!entry) {
    let sheet = null
    let styleEl = null
    const win = doc.defaultView
    const SheetCtor = win?.CSSStyleSheet ?? globalThis.CSSStyleSheet
    if (typeof SheetCtor === 'function' && Array.isArray(doc.adoptedStyleSheets)) {
      try {
        sheet = new SheetCtor()
        sheet.replaceSync(OVERLAY_OFFSET_CSS)
        doc.adoptedStyleSheets = [...doc.adoptedStyleSheets, sheet]
      } catch {
        sheet = null
      }
    }
    if (!sheet) {
      const existing = doc.getElementById?.(styleId)
      styleEl = existing || doc.createElement('style')
      styleEl.id = styleId
      const nonce = discoverCspNonce(doc)
      if (nonce) styleEl.nonce = nonce
      styleEl.textContent = OVERLAY_OFFSET_CSS
      if (!existing) (doc.head || doc.documentElement).appendChild(styleEl)
    }
    const teardown = () => {
      const current = overlayOffsetOwners.get(doc)
      if (!current) return
      overlayOffsetOwners.delete(doc)
      if (current.sheet && Array.isArray(doc.adoptedStyleSheets)) {
        doc.adoptedStyleSheets = doc.adoptedStyleSheets.filter(item => item !== current.sheet)
      }
      if (current.styleEl && current.styleEl.parentNode) {
        current.styleEl.parentNode.removeChild(current.styleEl)
      }
      if (win?.removeEventListener) {
        win.removeEventListener('pagehide', current.teardown)
        win.removeEventListener('unload', current.teardown)
      }
    }
    entry = {count: 0, sheet, styleEl, teardown}
    overlayOffsetOwners.set(doc, entry)
    if (win?.addEventListener) {
      win.addEventListener('pagehide', teardown, {once: true})
      win.addEventListener('unload', teardown, {once: true})
    }
  }
  entry.count += 1
  let released = false
  return () => {
    if (released) return
    released = true
    const current = overlayOffsetOwners.get(doc)
    if (!current) return
    current.count = Math.max(0, current.count - 1)
    if (current.count === 0) current.teardown()
  }
}

/** Collect restricted password/file controls inside an Element Plus form/dialog root. */
export function findElRestrictedControls(root) {
  if (!(root instanceof Element) || !root.isConnected) return []
  const out = []
  const seen = new Set()
  for (const input of root.querySelectorAll('input[type="password"], input[type="file"]')) {
    if (!(input instanceof HTMLInputElement) || !input.isConnected || input.disabled) continue
    const kind = input.type.toLowerCase() === 'file' ? 'file' : 'password'
    const formItem = input.closest('.el-form-item')
    const itemLabel = formItem?.querySelector('.el-form-item__label')?.textContent?.replace(/\s+/g, ' ').trim()
    const explicitLabel = itemLabel ||
      (input.labels?.[0]?.textContent || '').replace(/\s+/g, ' ').trim() ||
      (input.getAttribute('aria-label') || '').trim() ||
      (input.getAttribute('placeholder') || '').trim() ||
      (input.name || '').trim() ||
      (kind === 'file' ? '文件上传' : '密码')
    const uploadWrap = kind === 'file' ? input.closest('.el-upload') : null
    const focusTarget = (uploadWrap && uploadWrap instanceof HTMLElement ? uploadWrap : input)
    if (seen.has(input)) continue
    seen.add(input)
    out.push({label: explicitLabel.slice(0, 120), kind, element: input, focusTarget})
  }
  return out
}

/** Smooth-scroll and focus a restricted password/file control (or its `.el-upload` trigger). */
export function focusElRestrictedControl(target) {
  if (!(target instanceof HTMLElement) || !target.isConnected) return false
  const focusable = target.matches('input[type="file"]')
    ? (target.closest('.el-upload')?.querySelector('button,[tabindex]') ?? target.closest('.el-upload') ?? target)
    : target
  if (!(focusable instanceof HTMLElement) || !focusable.isConnected) return false
  focusable.scrollIntoView?.({behavior: 'smooth', block: 'center', inline: 'nearest'})
  if (!focusable.matches('input,button,textarea,select,a,[tabindex]')) {
    focusable.setAttribute('tabindex', '-1')
  }
  focusable.focus?.({preventScroll: true})
  return true
}
