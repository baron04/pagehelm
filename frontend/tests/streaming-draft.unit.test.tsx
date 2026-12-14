import {act, createElement} from 'react'
import {createRoot, type Root} from 'react-dom/client'
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest'
import type {PanelSnapshot} from '../src/bridge/host'
import {Answer, prepareStreamingMarkdown} from '../src/components/Answer'
import {Thread} from '../src/components/Thread'
import {DEFAULT_CONFIGURATION, type TimelineEntry} from '../src/contract/panel'
import {runDraftStream} from '../src/runtime/draftStream'
import {PanelHost} from '../src/runtime/panelHost'
import {SessionClient} from '../src/runtime/transport'
import {MAX_CHARS_PER_SECOND} from '../src/state/typewriter'

const labels = DEFAULT_CONFIGURATION.labels
const limits = DEFAULT_CONFIGURATION.limits

function makeEntry(id: string, kind: TimelineEntry['kind'], text: string,
                   extra: Partial<TimelineEntry> = {}): TimelineEntry {
  return {
    id,
    sequence: Number(id.replace(/\D/g, '')) || 1,
    turn_id: 't1',
    at: 1757000000000,
    kind,
    tone: 'neutral',
    text,
    ...extra,
  }
}

function makeSnapshot(patch: Partial<PanelSnapshot> = {}): PanelSnapshot {
  return {
    connection: {state: 'acting', busy: true, stopping: false, online: true},
    activeDraft: null,
    entries: [],
    pendingApproval: null,
    notice: null,
    hasOlder: false,
    loadingOlder: false,
    closed: false,
    optimistic: null,
    ...patch,
  }
}

function makePanelHost(): PanelHost {
  return new PanelHost({
    configuration: DEFAULT_CONFIGURATION,
    actions: {
      submit: () => undefined,
      cancel: () => undefined,
      decide: () => undefined,
      newConversation: () => undefined,
      loadOlder: () => undefined,
    },
  })
}

function sseStreamFrom(chunks: string[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder()
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk))
      }
      controller.close()
    },
  })
}

describe('P57-T10f streaming draft rendering and transport isolation', () => {
  let hostEl: HTMLDivElement
  let root: Root

  beforeEach(() => {
    hostEl = document.createElement('div')
    document.body.appendChild(hostEl)
    root = createRoot(hostEl)
  })

  afterEach(() => {
    act(() => { root.unmount() })
    hostEl.remove()
    vi.restoreAllMocks()
  })

  it('prepareStreamingMarkdown holds back incomplete headers, delimiters, and partial table rows', () => {
    expect(prepareStreamingMarkdown('汇总如下：\n\n| 区域 | 订单')).toBe('汇总如下：\n')
    expect(prepareStreamingMarkdown('汇总如下：\n\n| 区域 | 订单 |\n| ---')).toBe('汇总如下：\n')
    expect(prepareStreamingMarkdown('汇总如下：\n\n| 区域 | 订单 |\n| --- | --- |\n| 华东 | 12')).toBe(
      '汇总如下：\n\n| 区域 | 订单 |\n| --- | --- |',
    )
    expect(
      prepareStreamingMarkdown('汇总如下：\n\n| 区域 | 订单 |\n| --- | --- |\n| 华东 | 12 |\n| 华南 | 8'),
    ).toBe('汇总如下：\n\n| 区域 | 订单 |\n| --- | --- |\n| 华东 | 12 |')
    expect(
      prepareStreamingMarkdown('汇总如下：\n\n| 区域 | 订单 |\n| --- | --- |\n| 华东 | 12 |\n'),
    ).toBe('汇总如下：\n\n| 区域 | 订单 |\n| --- | --- |\n| 华东 | 12 |')
  })

  it('runDraftStream updates PanelHost without writing sessionStorage or calling /timeline', async () => {
    const panelHost = makePanelHost()
    const storageSetSpy = vi.spyOn(Storage.prototype, 'setItem')
    const fetchMock = vi.fn<(input: string | URL | Request, init?: RequestInit) => Promise<Response>>(async () => new Response(sseStreamFrom([
      'event: draft\ndata: {"turn_id":"t1","revision":1,"mode":"replace","offset":0,"text":"第一句，"}\n\n',
      'event: draft\ndata: {"turn_id":"t1","revision":1,"mode":"append","offset":4,"text":"第二句。"}\n\n',
      'event: draft\ndata: {"turn_id":"t1","revision":2,"mode":"clear","offset":0,"text":""}\n\n',
      // Stale revision 1 frame after bounce must be ignored.
      'event: draft\ndata: {"turn_id":"t1","revision":1,"mode":"append","offset":8,"text":"过期"}\n\n',
      'event: draft\ndata: {"turn_id":"t1","revision":2,"mode":"replace","offset":0,"text":"核对后的新答复。"}\n\n',
      'event: draft_end\ndata: {"turn_id":"t1"}\n\n',
    ]), {status: 200, headers: {'content-type': 'text/event-stream'}}))
    vi.stubGlobal('fetch', fetchMock)

    const client = new SessionClient({
      endpoint: 'http://127.0.0.1:48091',
      sessionId: 'sess-1',
      token: 'tok-1',
      lease: () => 'lease-1',
    })
    const controller = new AbortController()
    await runDraftStream({
      client,
      turnId: 't1',
      panelHost,
      isStopped: () => false,
      isTurnActive: () => true,
      signal: controller.signal,
    })

    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(String(fetchMock.mock.calls[0]?.[0])).toContain('/draft?turn_id=t1')
    expect(storageSetSpy).not.toHaveBeenCalled()
    expect(panelHost.snapshot().activeDraft).toEqual({
      turnId: 't1',
      revision: 2,
      text: '核对后的新答复。',
    })

    // Settling: setConnection({busy: false}) keeps activeDraft visible until applyTimeline lands
    // (P1 #2 regression: zero blank flash across the /timeline RTT).
    panelHost.setConnection({busy: false, stopping: false})
    expect(panelHost.snapshot().activeDraft).toEqual({
      turnId: 't1',
      revision: 2,
      text: '核对后的新答复。',
    })

    // Settling the turn via timeline clears activeDraft atomically and blocks late draft frames.
    panelHost.applyTimeline({
      incarnation: 'inc-1',
      entries: [
        makeEntry('e1', 'goal', '查订单'),
        makeEntry('e2', 'result', '核对后的新答复。', {panel_state: 'success', authored: 'model'}),
      ],
    })
    expect(panelHost.snapshot().activeDraft).toBeNull()
    panelHost.applyDraftFrame({turn_id: 't1', revision: 3, mode: 'replace', offset: 0, text: '晚到草稿'})
    expect(panelHost.snapshot().activeDraft).toBeNull()
  })

  it('renders streaming draft with caret, busy marker, whole-row table, bounce withdraw, and seamless settlement', () => {
    // Enable reduced motion so batches render immediately in deterministic assertions.
    vi.stubGlobal('matchMedia', vi.fn(() => ({
      matches: true,
      media: '(prefers-reduced-motion: reduce)',
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    })))

    const baseEntries = [
      makeEntry('g1', 'goal', '汇总订单'),
      makeEntry('s1', 'progress', '正在整理答复', {step: {stage: 'drafting'}, transient: true}),
    ]

    // 1. Streaming prose + table with 1 complete row and 1 incomplete row.
    act(() => {
      root.render(createElement(Thread, {
        snapshot: makeSnapshot({
          entries: baseEntries,
          activeDraft: {
            turnId: 't1',
            revision: 1,
            text: '华东区汇总如下：\n\n| 区域 | 订单 |\n| --- | --- |\n| 华东 | 12 |\n| 华南 | 8',
          },
        }),
        labels, limits, allowedOrigins: [],
        onLoadOlder: () => undefined, onRetry: () => undefined,
      }))
    })
    const streamBox = hostEl.querySelector('.woa-result[data-streaming="true"]')
    expect(streamBox).not.toBeNull()
    expect(streamBox?.getAttribute('aria-busy')).toBe('true')
    // No block-level blinking caret below prose/tables; WorkProcess signals active streaming.
    expect(hostEl.querySelector('.woa-md__caret')).toBeNull()
    // Copy button and actions must remain deferred while streaming.
    expect(hostEl.querySelector('.woa-answer-actions')).toBeNull()
    // Complete first row renders in table; partial second row does NOT appear!
    expect(hostEl.querySelectorAll('tbody tr')).toHaveLength(1)
    expect(hostEl.textContent).toContain('华东')
    expect(hostEl.textContent).not.toContain('华南')

    // 2. Bounce clears activeDraft cleanly and leaves only the step progress line.
    act(() => {
      root.render(createElement(Thread, {
        snapshot: makeSnapshot({
          entries: [
            makeEntry('g1', 'goal', '汇总订单'),
            makeEntry('s2', 'progress', '正在核对结果', {step: {stage: 'thinking'}, transient: true}),
          ],
          activeDraft: null,
        }),
        labels, limits, allowedOrigins: [],
        onLoadOlder: () => undefined, onRetry: () => undefined,
      }))
    })
    expect(hostEl.querySelector('.woa-result')).toBeNull()
    expect(hostEl.querySelector('.woa-work__now')?.textContent).toBe('正在核对结果')

    // 3. Revision 2 streams then settles: copy button mounts, no re-fade replay.
    act(() => {
      root.render(createElement(Thread, {
        snapshot: makeSnapshot({
          entries: baseEntries,
          activeDraft: {turnId: 't1', revision: 2, text: '最终核对结果：华东 12 笔，'},
        }),
        labels, limits, allowedOrigins: [],
        onLoadOlder: () => undefined, onRetry: () => undefined,
      }))
    })
    expect(hostEl.querySelector('.woa-result[data-streaming="true"]')).not.toBeNull()
    expect(hostEl.querySelector('.woa-md__caret')).toBeNull()

    act(() => {
      root.render(createElement(Thread, {
        snapshot: makeSnapshot({
          connection: {state: 'ready', busy: false, stopping: false, online: true},
          activeDraft: null,
          entries: [
            makeEntry('g1', 'goal', '汇总订单'),
            makeEntry('r1', 'result', '最终核对结果：华东 12 笔，华南 8 笔。', {
              panel_state: 'success', authored: 'model', replayed: false,
            }),
          ],
        }),
        labels, limits, allowedOrigins: [],
        onLoadOlder: () => undefined, onRetry: () => undefined,
      }))
    })
    expect(hostEl.querySelector('.woa-md__caret')).toBeNull()
    expect(hostEl.querySelector('.woa-answer-actions')).not.toBeNull()
    // Because turn t1 already streamed, settled Answer skips fade-in replay.
    expect(hostEl.querySelector('.woa-md')?.getAttribute('data-enter')).toBeNull()
    expect(hostEl.querySelector('.woa-md')?.textContent).toBe('最终核对结果：华东 12 笔，华南 8 笔。')
  })

  it('catch-up reveal advances smoothly when streaming text grows without resetting to 0', () => {
    const callbacks: FrameRequestCallback[] = []
    let now = 100
    vi.spyOn(performance, 'now').mockImplementation(() => now)
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation(cb => {
      callbacks.push(cb)
      return callbacks.length
    })
    vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => undefined)
    vi.stubGlobal('matchMedia', vi.fn(() => ({
      matches: false,
      media: '(prefers-reduced-motion: reduce)',
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    })))

    act(() => {
      root.render(createElement(Answer, {
        text: '这是一段流式测试文本',
        authored: 'model',
        live: false,
        streaming: true,
        labels,
        allowedOrigins: [],
      }))
    })
    // Advance one frame (80 ms): partial text becomes visible.
    now = 180
    act(() => { callbacks.shift()?.(now) })
    const len1 = (hostEl.querySelector('.woa-md')?.textContent ?? '').length
    expect(len1).toBeGreaterThan(0)

    // Append more text: visible length must NEVER reset back to 0!
    act(() => {
      root.render(createElement(Answer, {
        text: '这是一段流式测试文本，继续追加更多内容。',
        authored: 'model',
        live: false,
        streaming: true,
        labels,
        allowedOrigins: [],
      }))
    })
    const lenAfterGrow = (hostEl.querySelector('.woa-md')?.textContent ?? '').length
    expect(lenAfterGrow).toBeGreaterThanOrEqual(len1)
  })

  it('caps burst reveal speed via buffered queue and drains short settlement tail smoothly', () => {
    const callbacks: FrameRequestCallback[] = []
    let now = 100
    vi.spyOn(performance, 'now').mockImplementation(() => now)
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation(cb => {
      callbacks.push(cb)
      return callbacks.length
    })
    vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => undefined)
    vi.stubGlobal('matchMedia', vi.fn(() => ({
      matches: false,
      media: '(prefers-reduced-motion: reduce)',
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    })))

    // Deliver a 200-char burst (e.g. after server numeric gate releases).
    const burst = '甲'.repeat(200)
    act(() => {
      root.render(createElement(Answer, {
        text: burst,
        authored: 'model',
        live: false,
        streaming: true,
        labels,
        allowedOrigins: [],
      }))
    })

    // One 16 ms frame must respect MAX_CHARS_PER_SECOND (~2-3 chars, never popping 30+ chars).
    now = 116
    act(() => { callbacks.shift()?.(now) })
    const afterFrame1 = (hostEl.querySelector('.woa-md')?.textContent ?? '').length
    expect(afterFrame1).toBeGreaterThan(0)
    expect(afterFrame1).toBeLessThanOrEqual(Math.ceil((MAX_CHARS_PER_SECOND * 16) / 1000))

    // Normal short post-settlement tail (<= 120 chars remaining) drains smoothly over frames.
    act(() => {
      root.render(createElement(Answer, {
        text: '乙'.repeat(60),
        authored: 'model',
        live: false,
        streaming: false,
        initialVisible: 20,
        labels,
        allowedOrigins: [],
      }))
    })
    const settledStart = (hostEl.querySelector('.woa-md')?.textContent ?? '').length
    expect(settledStart).toBeLessThan(60)
    // Click skips straight to full settled text.
    act(() => {
      hostEl.querySelector<HTMLElement>('.woa-md')?.click()
    })
    expect((hostEl.querySelector('.woa-md')?.textContent ?? '').length).toBe(60)
  })

  it('auto-follows scroll during streaming growth and detaches immediately when user scrolls up', () => {
    vi.stubGlobal('matchMedia', vi.fn(() => ({
      matches: true,
      media: '(prefers-reduced-motion: reduce)',
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    })))

    const baseEntries = [
      makeEntry('g1', 'goal', '列出订单'),
      makeEntry('s1', 'progress', '正在整理答复', {step: {stage: 'drafting'}, transient: true}),
    ]
    act(() => {
      root.render(createElement(Thread, {
        snapshot: makeSnapshot({
          entries: baseEntries,
          activeDraft: {turnId: 't1', revision: 1, text: '第一段内容。'},
        }),
        labels, limits, allowedOrigins: [],
        onLoadOlder: () => undefined, onRetry: () => undefined,
      }))
    })

    const scroller = hostEl.querySelector<HTMLElement>('.woa-thread')!
    let scrollHeight = 800
    let scrollTop = 400
    const clientHeight = 400
    Object.defineProperty(scroller, 'scrollHeight', {get: () => scrollHeight, configurable: true})
    Object.defineProperty(scroller, 'clientHeight', {get: () => clientHeight, configurable: true})
    Object.defineProperty(scroller, 'scrollTop', {
      get: () => scrollTop,
      set: (value: number) => { scrollTop = value },
      configurable: true,
    })
    scroller.scrollTo = ((opts?: ScrollToOptions | number) => {
      if (typeof opts === 'object' && opts.top !== undefined) scrollTop = opts.top
    }) as typeof scroller.scrollTo

    // While following, streaming text growth pins scrollTop to the new scrollHeight synchronously.
    scrollHeight = 1100
    act(() => {
      root.render(createElement(Thread, {
        snapshot: makeSnapshot({
          entries: baseEntries,
          activeDraft: {turnId: 't1', revision: 1, text: '第一段内容。\n\n第二段内容继续输出。'},
        }),
        labels, limits, allowedOrigins: [],
        onLoadOlder: () => undefined, onRetry: () => undefined,
      }))
    })
    expect(scrollTop).toBe(1100)

    // User scrolls upward mid-stream: must detach immediately and never yank scrollTop back down.
    act(() => {
      scroller.dispatchEvent(new Event('wheel'))
      scrollTop = 650
      scroller.dispatchEvent(new Event('scroll'))
    })
    scrollHeight = 1400
    act(() => {
      root.render(createElement(Thread, {
        snapshot: makeSnapshot({
          entries: baseEntries,
          activeDraft: {turnId: 't1', revision: 1, text: '第一段内容。\n\n第二段内容继续输出。\n\n第三段新增内容。'},
        }),
        labels, limits, allowedOrigins: [],
        onLoadOlder: () => undefined, onRetry: () => undefined,
      }))
    })
    expect(scrollTop).toBe(650)
    expect(hostEl.querySelector('.woa-jump')).not.toBeNull()

    // Clicking jump-to-latest re-engages auto-follow and scrolls to bottom.
    act(() => {
      hostEl.querySelector<HTMLButtonElement>('.woa-jump')?.click()
    })
    expect(scrollTop).toBe(1400)
    expect(hostEl.querySelector('.woa-jump')).toBeNull()
  })

  it('preserves user bubble DOM node identity across cold-boot optimistic turnId assignment and server accept', () => {
    // 1. Cold-boot submit starts with empty turnId (`''`) before session connects.
    act(() => {
      root.render(createElement(Thread, {
        snapshot: makeSnapshot({
          connection: {state: 'connecting', busy: false, stopping: false, online: true},
          optimistic: {turnId: '', text: 'CRM 联系人一共有多少个？', failed: false},
        }),
        labels, limits, allowedOrigins: [],
        onLoadOlder: () => undefined, onRetry: () => undefined,
      }))
    })
    const li1 = hostEl.querySelector('li.woa-turn')
    const bubble1 = hostEl.querySelector('p.woa-user')
    expect(li1).not.toBeNull()
    expect(bubble1?.textContent).toBe('CRM 联系人一共有多少个？')

    // 2. Session binds and assigns a real UUID turnId to the optimistic echo.
    act(() => {
      root.render(createElement(Thread, {
        snapshot: makeSnapshot({
          connection: {state: 'observing', busy: true, stopping: false, online: true},
          optimistic: {turnId: 'turn-uuid-1', text: 'CRM 联系人一共有多少个？', failed: false},
        }),
        labels, limits, allowedOrigins: [],
        onLoadOlder: () => undefined, onRetry: () => undefined,
      }))
    })
    expect(hostEl.querySelector('li.woa-turn')).toBe(li1)
    expect(hostEl.querySelector('p.woa-user')).toBe(bubble1)

    // 3. Server accepts the message and replaces optimistic echo with timeline entry.
    act(() => {
      root.render(createElement(Thread, {
        snapshot: makeSnapshot({
          connection: {state: 'acting', busy: true, stopping: false, online: true},
          optimistic: null,
          entries: [
            makeEntry('g1', 'goal', 'CRM 联系人一共有多少个？', {turn_id: 'turn-uuid-1'}),
          ],
        }),
        labels, limits, allowedOrigins: [],
        onLoadOlder: () => undefined, onRetry: () => undefined,
      }))
    })
    expect(hostEl.querySelector('li.woa-turn')).toBe(li1)
    expect(hostEl.querySelector('p.woa-user')).toBe(bubble1)
  })
})
