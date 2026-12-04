import {describe, expect, it, vi} from 'vitest'
import {sseBatches} from '../src/runtime/transport'
import {consumeEventStream, type TransportClientContext} from '../src/runtime/transportClient'
import type {PanelHost} from '../src/runtime/panelHost'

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
    expect(stoppedRefreshDone).toBe(true)
  })
})
