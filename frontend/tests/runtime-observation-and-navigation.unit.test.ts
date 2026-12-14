import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest'
import {hasLocalDraft, tryOpenAnswerInPlace} from '../src/runtime/answerNavigation'
import {Page, type PageControllerApi} from '../src/runtime/page'
import {createRedactor} from '../src/runtime/redaction'
import {selectedControlsFromPage} from '../src/runtime/pageSelection'
import {renderState} from '../src/runtime/renderState'

// --- runtime-answerNavigation.unit.test.ts ---
afterEach(() => { document.body.replaceChildren() })

function fallbackWindow() {
  const tab = {closed: false, opener: window as Window | null,
    close: vi.fn(), location: {replace: vi.fn()}}
  const view = {open: vi.fn(() => tab)} as unknown as Window
  return {tab, view}
}

describe('a user click on a structured answer link', () => {
  it('preserves an unsubmitted input and an open application dialog', () => {
    const input = document.createElement('input')
    document.body.append(input)
    input.value = 'unsaved'
    const opener = vi.fn(async () => true)
    const {view} = fallbackWindow()
    expect(hasLocalDraft(document)).toBe(true)
    expect(tryOpenAnswerInPlace('/contacts/grace', opener, document, view)).toBe(false)
    expect(opener).not.toHaveBeenCalled()
    expect(view.open).not.toHaveBeenCalled()
    input.remove()
    const dialog = document.createElement('div')
    dialog.setAttribute('role', 'dialog')
    document.body.append(dialog)
    expect(hasLocalDraft(document)).toBe(true)
  })

  it('uses the application route when clean and closes its reserved fallback', async () => {
    const {tab, view} = fallbackWindow()
    const opener = vi.fn(async () => true)
    expect(tryOpenAnswerInPlace('/contacts/grace', opener, document, view)).toBe(true)
    await vi.waitFor(() => expect(tab.close).toHaveBeenCalledOnce())
    expect(opener).toHaveBeenCalledWith('/contacts/grace')
    expect(tab.location.replace).not.toHaveBeenCalled()
    expect(tab.opener).toBeNull()
  })

  it('sends the reserved tab to the application route when its router refuses', async () => {
    const {tab, view} = fallbackWindow()
    expect(tryOpenAnswerInPlace('/contacts/grace', async () => false, document, view)).toBe(true)
    await vi.waitFor(() => expect(tab.location.replace).toHaveBeenCalledWith('/contacts/grace'))
    expect(tab.close).not.toHaveBeenCalled()
  })
})

// --- runtime-panelObservation.unit.test.ts ---
describe('assistant self-occlusion during synchronous page extraction', () => {
  async function read(fail = false, yieldBeforeSample = false) {
    const panel = document.createElement('div'), appDialog = document.createElement('dialog')
    const shadow = panel.attachShadow({mode: 'open'})
    const button = document.createElement('button')
    button.style.setProperty('pointer-events', 'auto', 'important')
    shadow.append(button)
    document.body.append(panel, appDialog)
    const events = new EventTarget()
    let sample = '', application = ''
    const controller = {
      selectorMap: {}, addEventListener: events.addEventListener.bind(events),
      removeEventListener: events.removeEventListener.bind(events),
      async getBrowserState() {
        events.dispatchEvent(new Event('beforeUpdate'))
        if (yieldBeforeSample) await Promise.resolve()
        sample = button.style.getPropertyValue('pointer-events')
        application = appDialog.style.getPropertyValue('pointer-events')
        if (fail) throw new Error('extractor failed')
        events.dispatchEvent(new Event('afterUpdate'))
        expect(button.style.getPropertyValue('pointer-events')).toBe('auto')
        return {url: location.href, title: '', content: ''}
      },
    } as unknown as PageControllerApi
    const page = new Page(controller, () => null, createRedactor(), undefined, undefined,
      undefined, undefined, undefined, undefined, undefined, undefined, undefined,
      undefined, undefined, undefined, panel)
    try {
      if (fail) await expect(page.read()).rejects.toThrow('extractor failed')
      else await page.read()
      expect(sample).toBe(yieldBeforeSample ? 'auto' : 'none')
      expect(application).toBe('')
      expect(button.style.getPropertyValue('pointer-events')).toBe('auto')
      expect(button.style.getPropertyPriority('pointer-events')).toBe('important')
      expect(panel.style.getPropertyValue('pointer-events')).toBe('')
      // A stale event after the sample cannot disable the restored panel.
      events.dispatchEvent(new Event('beforeUpdate'))
      expect(button.style.getPropertyValue('pointer-events')).toBe('auto')
    } finally { panel.remove(); appDialog.remove() }
  }
  it('excludes only the owned panel and restores exact styles before returning', async () => { await read() })
  it('restores panel interaction on extraction errors', async () => { await read(true) })
  it('ends the exclusion before an asynchronous controller continues', async () => { await read(false, true) })
})

// --- runtime-pageSelection.unit.test.ts ---
const redactor = createRedactor()

beforeEach(() => { document.body.innerHTML = '' })

function visible(group: Element): void {
  Object.defineProperty(group, 'getBoundingClientRect', {configurable: true, value: () => ({
    width: 200, height: 30, top: 10, left: 10, bottom: 40, right: 210,
  })})
}

describe('selectedControlsFromPage', () => {
  it('reports a visible exclusive view even if PageController omitted its buttons', () => {
    document.body.innerHTML = '<nav><button data-tooltip="List"></button>' +
      '<button class="active" data-tooltip="Pivot"></button></nav>'
    visible(document.querySelector('nav')!)
    expect(selectedControlsFromPage(document, redactor)).toEqual(['Pivot'])
  })

  it('ignores lone, hidden, offscreen and ambiguous active buttons', () => {
    document.body.innerHTML = '<nav id="lone"><button class="active">List</button></nav>' +
      '<nav id="hidden" hidden><button class="active">Graph</button><button>List</button></nav>' +
      '<nav id="ambiguous"><button class="active">List</button>' +
      '<button class="active">Kanban</button></nav>' +
      '<nav id="offscreen"><button class="active">Calendar</button><button>List</button></nav>'
    for (const group of document.querySelectorAll('nav')) visible(group)
    Object.defineProperty(document.querySelector('#offscreen'), 'getBoundingClientRect', {
      value: () => ({width: 200, height: 30, top: 2000, left: 10, bottom: 2030, right: 210}),
    })
    expect(selectedControlsFromPage(document, redactor)).toEqual([])
  })

  it('accepts explicit pressed state and does not report a sensitive name', () => {
    document.body.innerHTML = '<div role="group"><button aria-pressed="true" ' +
      'aria-label="Calendar"></button><button aria-pressed="false">List</button></div>' +
      '<nav><button class="active">API Key</button><button>Other</button></nav>'
    for (const group of document.querySelectorAll('nav, [role="group"]')) visible(group)
    expect(selectedControlsFromPage(document, redactor)).toEqual(['Calendar'])
  })

  it('does not report a toolbar covered by a different top layer', () => {
    document.body.innerHTML = '<nav><button class="active">Graph</button>' +
      '<button>List</button></nav><div id="cover"></div>'
    visible(document.querySelector('nav')!)
    const original = Object.getOwnPropertyDescriptor(document, 'elementFromPoint')
    Object.defineProperty(document, 'elementFromPoint', {
      configurable: true, value: () => document.querySelector('#cover'),
    })
    try {
      expect(selectedControlsFromPage(document, redactor)).toEqual([])
    } finally {
      if (original) Object.defineProperty(document, 'elementFromPoint', original)
      else Reflect.deleteProperty(document, 'elementFromPoint')
    }
  })
})

// --- runtime-renderState.unit.test.ts ---
const page = (url: string, content: string, title = 'Application') =>
  ({url, content, title})

describe('page render state across SPA routes', () => {
  it('keeps a new URL with the old view pending until a later observation replaces it', () => {
    const before = page('https://app.test/inbox', 'Inbox rows')
    const early = page('https://app.test/orders', 'Inbox rows')
    const pending = renderState(before, early)
    expect(pending.state).toBe('pending')
    expect(renderState(early, early, pending.pendingView).state).toBe('pending')
    expect(renderState(early, page(early.url, 'Sales orders'),
      pending.pendingView).state).toBe('ready')
  })

  it('accepts a route whose page projection was already replaced', () => {
    expect(renderState(page('https://app.test/inbox', 'Inbox'),
      page('https://app.test/orders', 'Orders')).state).toBe('ready')
  })

  it('does not call a fragment-only change a pending route', () => {
    expect(renderState(page('https://app.test/order#top', 'Order'),
      page('https://app.test/order#terms', 'Order')).state).toBe('ready')
  })

  it('clears pending if the user returns to the preceding route', () => {
    const before = page('https://app.test/inbox', 'Inbox')
    const early = page('https://app.test/orders', 'Inbox')
    const pending = renderState(before, early)
    expect(renderState(early, before, pending.pendingView).state).toBe('ready')
  })

  it('never calls an application-reported error screen ready', () => {
    const before = page('https://app.test/inbox', 'Inbox')
    const failed = page('https://app.test/orders', 'Error dialog')
    expect(renderState(before, failed, null, true).state).toBe('blocked')
    expect(renderState(failed, failed, null, false).state).toBe('ready')
  })

  it('waits for same-route application loading and retains blocked precedence', () => {
    const current = page('https://app.test/editor', 'Editor controls')
    expect(renderState(current, current, null, false, true).state).toBe('pending')
    expect(renderState(current, current, null, true, true).state).toBe('blocked')
    expect(renderState(current, current, null, false, false).state).toBe('ready')
  })
})
