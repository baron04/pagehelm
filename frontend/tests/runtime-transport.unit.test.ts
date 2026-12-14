import {describe, expect, it, vi} from 'vitest'
import {sseBatches} from '../src/runtime/transport'
import {consumeEventStream, refreshTimelineLoop, type TransportClientContext} from '../src/runtime/transportClient'
import {DEFAULT_CONFIGURATION} from '../src/contract/panel'
import {PanelHost} from '../src/runtime/panelHost'

function streamOf(chunks: string[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder()
  return new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk))
      controller.close()
    },
  })
}

async function frames(chunks: string[]) {
  const out: {id: string; data: string}[] = []
  for await (const batch of sseBatches(streamOf(chunks))) out.push(...batch)
  return out
}

describe('sseBatches follows the spec last-event-ID buffer', () => {
  it('inherits the id of the last frame that carried one', async () => {
    const got = await frames(['id: 7\ndata: a\n\n', 'data: b\n\n'])
    expect(got).toEqual([{id: '7', data: 'a'}, {id: '7', data: 'b'}])
  })

  it('carries the buffer across chunk boundaries, not just frames', async () => {
    const got = await frames(['id: 9\ndata: a\n', '\ndata: b\n\n'])
    expect(got).toEqual([{id: '9', data: 'a'}, {id: '9', data: 'b'}])
  })

  it('an empty id line resets the buffer rather than inheriting', async () => {
    const got = await frames(['id: 4\ndata: a\n\n', 'id:\ndata: b\n\n', 'data: c\n\n'])
    expect(got).toEqual([{id: '4', data: 'a'}, {id: '', data: 'b'}, {id: '', data: 'c'}])
  })

  it('a frame with only an id still moves the buffer for the frames after it', async () => {
    const got = await frames(['id: 5\n\n', 'data: a\n\n'])
    expect(got).toEqual([{id: '5', data: 'a'}])
  })

  it('a stream that never sends an id yields empty ids, not stale ones', async () => {
    const got = await frames(['data: a\n\n', 'data: b\n\n'])
    expect(got).toEqual([{id: '', data: 'a'}, {id: '', data: 'b'}])
  })
})

describe('consumeEventStream schedules non-blocking timeline refreshes', () => {
  it('does not block live SSE consumption behind refreshTimeline and coalesces follow-up catch-up', async () => {
    const order: string[] = []
    let releaseFirstRefresh!: () => void
    const firstRefresh = new Promise<void>(resolve => { releaseFirstRefresh = resolve })
    const host = {} as PanelHost
    let refreshCount = 0
    const ctx = {
      stored: {lastEventId: '', cachedResult: null, inFlight: null},
      panelHost: host,
      panelCursor: '',
      timelineRefresh: null as Promise<void> | null,
      stopped: false,
      save: vi.fn(),
      handleEvent: vi.fn(async event => { order.push(`event:${event.payload.n}`) }),
      refreshTimeline: vi.fn(async () => {
        refreshCount += 1
        order.push(`refresh:${refreshCount}`)
        if (refreshCount === 1) {
          ctx.timelineRefresh = firstRefresh
          await firstRefresh
          ctx.panelCursor = 'e1'
          ctx.timelineRefresh = null
          return
        }
        ctx.panelCursor = 'e2'
      }),
    } as unknown as TransportClientContext

    const stream = streamOf([
      'id: e1\ndata: {"kind":"progress","payload":{"n":1}}\n\n',
      'id: e2\ndata: {"kind":"progress","payload":{"n":2}}\n\n',
    ])
    await consumeEventStream(ctx, stream)
    // Both SSE batches were handled before the first slow timeline fetch resolved.
    expect(order).toEqual(['event:1', 'refresh:1', 'event:2'])
    releaseFirstRefresh()
    await new Promise(resolve => setTimeout(resolve, 10))
    // Once the first refresh settles at e1, one coalesced follow-up catches up to e2.
    expect(refreshCount).toBe(2)
    expect(ctx.panelCursor).toBe('e2')
  })

  it('skips refreshTimeline on empty keepalive batches and awaits final refresh when stopped', async () => {
    const host = {} as PanelHost
    let stoppedRefreshDone = false
    const ctx = {
      stored: {lastEventId: '', cachedResult: null, inFlight: null},
      panelHost: host,
      panelCursor: '',
      timelineRefresh: null as Promise<void> | null,
      stopped: false,
      save: vi.fn(),
      handleEvent: vi.fn(async () => { ctx.stopped = true }),
      refreshTimeline: vi.fn(async () => {
        await new Promise(resolve => setTimeout(resolve, 5))
        stoppedRefreshDone = true
      }),
    } as unknown as TransportClientContext

    await consumeEventStream(ctx, streamOf([': keepalive\n\n']))
    expect(ctx.refreshTimeline).not.toHaveBeenCalled()

    await consumeEventStream(ctx, streamOf(['id: e9\ndata: {"kind":"terminal","payload":{}}\n\n']))
    expect(ctx.refreshTimeline).toHaveBeenCalledOnce()
    expect(ctx.refreshTimeline).toHaveBeenCalledWith({allowStopped: true})
    expect(stoppedRefreshDone).toBe(true)
  })

  it('drains final timeline entries when terminal stop arrives while an async refresh is in flight', async () => {
    let releaseFirst!: () => void
    const firstFetch = new Promise<void>(resolve => { releaseFirst = resolve })
    const applied: string[] = []
    const host = {
      timelineVersion: 1,
      applyTimeline: vi.fn((page: {cursor?: string}) => {
        applied.push(String(page.cursor || ''))
        return true
      }),
    } as unknown as PanelHost
    let timelineCalls = 0
    const ctx = {
      stored: {lastEventId: '', cachedResult: null, inFlight: null},
      panelHost: host,
      panelCursor: '',
      timelineRefresh: null as Promise<void> | null,
      stopped: false,
      save: vi.fn(),
      timeline: vi.fn(async () => {
        timelineCalls += 1
        if (timelineCalls === 1) {
          await firstFetch
          return {entries: [], cursor: 'e10', has_newer: false}
        }
        return {entries: [], cursor: 'e11', has_newer: false}
      }),
      handleEvent: vi.fn(async (event: {kind: string}) => {
        if (event.kind === 'terminal') ctx.stopped = true
      }),
      refreshTimeline: (options?: {allowStopped?: boolean}) => refreshTimelineLoop(ctx, options),
    } as unknown as TransportClientContext

    const done = consumeEventStream(ctx, streamOf([
      'id: e10\ndata: {"kind":"progress","payload":{"state":"finished"}}\n\n',
      'id: e11\ndata: {"kind":"terminal","payload":{}}\n\n',
    ]))
    await new Promise(resolve => setTimeout(resolve, 10))
    releaseFirst()
    await done
    expect(applied).toEqual(['e11'])
    expect(ctx.panelCursor).toBe('e11')
  })

  it('retries refreshTimelineLoop when timelineVersion bumps mid-flight (newConversation race)', async () => {
    let releaseFirst!: () => void
    const firstFetch = new Promise<void>(resolve => { releaseFirst = resolve })
    const host = {
      timelineVersion: 1,
      applyTimeline: vi.fn((_page: unknown, opts?: {version?: number}) => opts?.version === host.timelineVersion),
    } as unknown as PanelHost
    let calls = 0
    const ctx = {
      panelHost: host,
      panelCursor: '',
      timelineRefresh: null as Promise<void> | null,
      stopped: false,
      timeline: vi.fn(async () => {
        calls += 1
        if (calls === 1) {
          await firstFetch
          return {entries: [], cursor: 'old', has_newer: false}
        }
        return {entries: [], cursor: 'fresh', has_newer: false}
      }),
    } as unknown as TransportClientContext

    const first = refreshTimelineLoop(ctx)
    await new Promise(resolve => setTimeout(resolve, 5))
    // Simulate newConversation clearing timeline and bumping version while first refresh is in flight.
    ;(host as unknown as {timelineVersion: number}).timelineVersion = 2
    const joined = refreshTimelineLoop(ctx)
    releaseFirst()
    await Promise.all([first, joined])
    expect(calls).toBe(2)
    expect(ctx.panelCursor).toBe('fresh')
  })

  it('triggers a follow-up catch-up refresh even when an interleaved SSE batch omits frame id', async () => {
    let releaseFirst!: () => void
    const firstRefresh = new Promise<void>(resolve => { releaseFirst = resolve })
    const host = {} as PanelHost
    let refreshCount = 0
    const ctx = {
      stored: {lastEventId: '', cachedResult: null, inFlight: null},
      panelHost: host,
      panelCursor: '',
      timelineRefresh: null as Promise<void> | null,
      stopped: false,
      save: vi.fn(),
      handleEvent: vi.fn(async () => {}),
      refreshTimeline: vi.fn(async () => {
        refreshCount += 1
        if (refreshCount === 1) {
          ctx.timelineRefresh = firstRefresh
          await firstRefresh
          ctx.panelCursor = 'e1'
          ctx.timelineRefresh = null
        }
      }),
    } as unknown as TransportClientContext

    await consumeEventStream(ctx, streamOf([
      'id: e1\ndata: {"kind":"progress","payload":{}}\n\n',
      'id:\ndata: {"kind":"progress","payload":{}}\n\n',
    ]))
    releaseFirst()
    await new Promise(resolve => setTimeout(resolve, 10))
    expect(refreshCount).toBe(2)
  })

  it('keeps activeDraft when a pre-terminal in-flight /timeline resolves after busy flips false', async () => {
    const noop = () => undefined
    const host = new PanelHost({
      configuration: DEFAULT_CONFIGURATION,
      actions: {submit: noop, cancel: noop, decide: noop, newConversation: noop, loadOlder: noop},
    })
    host.setConnection({state: 'acting', busy: true, stopping: false, online: true})
    host.applyDraftFrame({turn_id: 't1', revision: 1, mode: 'replace', offset: 0, text: '联系人共有 12 位'})

    let releaseStale!: () => void
    let releaseFinal!: () => void
    const staleFetch = new Promise<void>(resolve => { releaseStale = resolve })
    const finalFetch = new Promise<void>(resolve => { releaseFinal = resolve })
    let fetchCount = 0

    const ctx = {
      stored: {lastEventId: '', cachedResult: null, inFlight: null},
      panelHost: host,
      panelCursor: '',
      timelineRefresh: null as Promise<void> | null,
      stopped: false,
      save: vi.fn(),
      timeline: vi.fn(async () => {
        fetchCount += 1
        if (fetchCount === 1) {
          await staleFetch
          return {
            entries: [{id: 'e1', sequence: 1, turn_id: 't1', at: 1, kind: 'goal', tone: 'neutral', text: 'Q'}],
            cursor: 'e1',
            has_newer: false,
          }
        }
        await finalFetch
        return {
          entries: [{id: 'e2', sequence: 2, turn_id: 't1', at: 2, kind: 'result', tone: 'neutral', text: '联系人共有 12 位。'}],
          cursor: 'e2',
          has_newer: false,
        }
      }),
      handleEvent: vi.fn(async (event: {kind: string; payload?: {state?: string}}) => {
        if (event.kind === 'progress' && event.payload?.state === 'done') {
          host.setConnection({busy: false, stopping: false})
        }
      }),
      refreshTimeline: (options?: {allowStopped?: boolean}) => refreshTimelineLoop(ctx, options),
    } as unknown as TransportClientContext

    await consumeEventStream(ctx, streamOf([
      'id: e1\ndata: {"kind":"progress","payload":{"state":"drafting"}}\n\n',
      'id: e2\ndata: {"kind":"progress","payload":{"state":"done"}}\n\n',
    ]))
    releaseStale()
    await new Promise(resolve => setTimeout(resolve, 10))
    expect(host.snapshot().activeDraft?.text).toBe('联系人共有 12 位')

    releaseFinal()
    await new Promise(resolve => setTimeout(resolve, 10))
    expect(fetchCount).toBe(2)
    expect(host.snapshot().activeDraft).toBeNull()
    expect(host.snapshot().entries.some(entry => entry.kind === 'result' && entry.turn_id === 't1')).toBe(true)
  })
})
