import {describe, expect, it, vi} from 'vitest'
import {formatFullTime, formatTime} from '../src/state/clock'
import {narrowPage} from '../src/state/pagePush'
import {createElement} from 'react'
import {createRoot} from 'react-dom/client'
import {act} from 'react'
import {useVisibilityGate, type VisibilityGate} from '../src/state/visibility'

// --- clock.unit.test.ts ---
// Local wall-clock dates, so the expectations hold in any time zone the suite runs in.
const at = (year: number, month: number, day: number, hour = 14, minute = 5) =>
  new Date(year, month - 1, day, hour, minute).getTime()
const NOW = at(2026, 9, 24, 16, 30) // a Thursday

describe('formatTime', () => {
  it('says only the time today, on a 24-hour clock', () => {
    expect(formatTime(at(2026, 9, 24, 9, 3), NOW, 'zh-CN')).toBe('09:03')
    expect(formatTime(at(2026, 9, 24, 0, 0), NOW, 'zh-CN')).toBe('00:00')
  })

  it('says yesterday by calendar day, not by 24 hours', () => {
    expect(formatTime(at(2026, 9, 23, 23, 59), NOW, 'zh-CN')).toBe('昨天 23:59')
    expect(formatTime(at(2026, 9, 23, 0, 1), NOW, 'zh-CN')).toBe('昨天 00:01')
  })

  it('names the weekday within the past week', () => {
    expect(formatTime(at(2026, 9, 22), NOW, 'zh-CN')).toBe('星期二 14:05')
    expect(formatTime(at(2026, 9, 18), NOW, 'zh-CN')).toBe('星期五 14:05')
  })

  it('gives the month and day this year, and the year before that', () => {
    expect(formatTime(at(2026, 9, 17), NOW, 'zh-CN')).toBe('9月17日 14:05')
    expect(formatTime(at(2026, 1, 2), NOW, 'zh-CN')).toBe('1月2日 14:05')
    expect(formatTime(at(2025, 12, 31), NOW, 'zh-CN')).toBe('2025年12月31日 14:05')
  })

  it('speaks the locale it is given', () => {
    expect(formatTime(at(2026, 9, 23), NOW, 'en-US')).toBe('yesterday 14:05')
  })

  it('says nothing for a moment it was not told', () => {
    expect(formatTime(0, NOW, 'zh-CN')).toBe('')
    expect(formatFullTime(0, 'zh-CN')).toBe('')
  })

  it('spells the whole moment out for the tooltip', () => {
    expect(formatFullTime(at(2026, 9, 24, 9, 3), 'zh-CN')).toBe('2026年9月24日星期四 09:03:00')
  })
})

// --- pagePush.unit.test.ts ---
describe('narrowing the host page', () => {
  it('narrows the root by the drawer, sets --woa-drawer-offset and data-woa-drawer-push, and leaves no trace when it gives the width back', () => {
    const root = document.createElement('html')
    const restore = narrowPage(root, 420)
    expect(root.style.getPropertyValue('width')).toBe('calc(100% - 420px)')
    expect(root.style.getPropertyPriority('width')).toBe('important')
    expect(root.style.getPropertyValue('--woa-drawer-offset')).toBe('420px')
    expect(root.hasAttribute('data-woa-drawer-push')).toBe(true)
    restore()
    expect(root.style.getPropertyValue('--woa-drawer-offset')).toBe('')
    expect(root.hasAttribute('style')).toBe(false)
    expect(root.hasAttribute('data-woa-drawer-push')).toBe(false)
  })

  it('puts back a width, drawer offset, and push attribute the page had set itself', () => {
    const root = document.createElement('html')
    root.style.setProperty('width', '100%')
    root.style.setProperty('--woa-drawer-offset', '12px')
    root.setAttribute('data-woa-drawer-push', 'custom')
    narrowPage(root, 300)()
    expect(root.style.getPropertyValue('width')).toBe('100%')
    expect(root.style.getPropertyPriority('width')).toBe('')
    expect(root.style.getPropertyValue('--woa-drawer-offset')).toBe('12px')
    expect(root.getAttribute('data-woa-drawer-push')).toBe('custom')
  })

  it('leaves a width or push attribute the application changed afterwards to the application while cleaning up its offset', () => {
    const root = document.createElement('html')
    const restore = narrowPage(root, 300)
    root.style.setProperty('width', '50%')
    root.setAttribute('data-woa-drawer-push', 'app-owned')
    restore()
    expect(root.style.getPropertyValue('width')).toBe('50%')
    expect(root.style.getPropertyValue('--woa-drawer-offset')).toBe('')
    expect(root.getAttribute('data-woa-drawer-push')).toBe('app-owned')
  })
})

// --- visibility.unit.test.ts ---
describe('useVisibilityGate tall approval card coverage', () => {
  it('unlocks approval after scrolling a card taller than 1.33x the panel scrollport into view', () => {
    const ioState: {cb: ((records: IntersectionObserverEntry[]) => void) | null; thresholds: readonly number[]} = {
      cb: null,
      thresholds: [],
    }
    const OriginalIO = globalThis.IntersectionObserver
    class MockIO {
      readonly thresholds: readonly number[]
      constructor(cb: (records: IntersectionObserverEntry[]) => void, opts?: IntersectionObserverInit) {
        ioState.cb = cb
        const t = opts?.threshold
        this.thresholds = Array.isArray(t) ? t : typeof t === 'number' ? [t] : [0]
        ioState.thresholds = this.thresholds
      }
      observe() {}
      unobserve() {}
      disconnect() {}
      takeRecords(): IntersectionObserverEntry[] { return [] }
    }
    globalThis.IntersectionObserver = MockIO as unknown as typeof IntersectionObserver

    let now = 1_000
    const nowSpy = vi.spyOn(performance, 'now').mockImplementation(() => now)
    Object.defineProperty(window, 'innerWidth', {value: 1280, configurable: true})
    Object.defineProperty(window, 'innerHeight', {value: 800, configurable: true})

    const scrollport = document.createElement('div')
    scrollport.style.overflowY = 'auto'
    scrollport.getBoundingClientRect = () => ({
      left: 880, top: 100, right: 1240, bottom: 500, width: 360, height: 400, x: 880, y: 100, toJSON: () => ({}),
    } as DOMRect)
    const card = document.createElement('div')
    // Card height is 700px (> 1.33x the 400px scrollport -> max intersectionRatio = 400/700 = 0.571 < 0.75)
    let cardTop = 460
    card.getBoundingClientRect = () => ({
      left: 890, top: cardTop, right: 1230, bottom: cardTop + 700, width: 340, height: 700, x: 890, y: cardTop, toJSON: () => ({}),
    } as DOMRect)
    scrollport.append(card)
    document.body.append(scrollport)

    let gate: VisibilityGate | null = null
    function Probe() {
      gate = useVisibilityGate({minVisibleRatio: 0.75, minVisibleMs: 250})
      return createElement('div')
    }

    const host = document.createElement('div')
    document.body.append(host)
    const root = createRoot(host)
    try {
      act(() => { root.render(createElement(Probe)) })
      expect(gate).not.toBeNull()
      act(() => { gate!.attach(card) })
      expect(ioState.thresholds.length).toBeGreaterThanOrEqual(21)

      // Initially only 40px of the 700px card shows at the bottom of the 400px scrollport (40/400 = 0.10 < 0.75)
      ioState.cb?.([{
        isIntersecting: true,
        intersectionRatio: 40 / 700,
        intersectionRect: {width: 340, height: 40} as DOMRectReadOnly,
      } as IntersectionObserverEntry])
      now = 1_500
      expect(gate!.refusalFor({isTrusted: true})).toBe('insufficient_coverage')

      // User scrolls the tall card so it fills the entire 400px scrollport (coverage = 400/400 = 1.0 >= 0.75)
      cardTop = 50
      scrollport.dispatchEvent(new Event('scroll'))
      // Immediately before dwell elapses, click is still refused
      now = 1_600
      expect(gate!.refusalFor({isTrusted: true})).toBe('insufficient_dwell')
      // Once minVisibleMs (250ms) elapses, approval succeeds!
      now = 1_800
      expect(gate!.refusalFor({isTrusted: true})).toBe('')
    } finally {
      act(() => { root.unmount() })
      host.remove()
      scrollport.remove()
      nowSpy.mockRestore()
      globalThis.IntersectionObserver = OriginalIO
    }
  })
})
