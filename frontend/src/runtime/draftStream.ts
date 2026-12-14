/**
 * Ephemeral read-only answer draft SSE consumer for one active turn.
 *
 * Intentionally separated from `/events` and `/timeline`: frames carry no event id,
 * never write to `sessionStorage`, never touch `lastEventId`, and never trigger a
 * `/timeline` refresh. On terminal HTTP status (401/403/404/409/410) or multi-process
 * miss, it exits quietly and lets normal settlement deliver the final answer.
 */
import {listen} from './contain'
import type {DraftFrame, PanelHost} from './panelHost'
import {sseBatches, TransportError, type SessionClient} from './transport'

const TERMINAL_DRAFT_STATUS = new Set([401, 403, 404, 409, 410])
const RETRY_DELAY_MS = 120

export interface DraftStreamOptions {
  client: SessionClient
  turnId: string
  panelHost: PanelHost
  isStopped: () => boolean
  isTurnActive: () => boolean
  signal: AbortSignal
}

function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === 'AbortError'
}

function delay(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise(resolve => {
    if (signal.aborted) { resolve(); return }
    let cancelAbort: (() => void) | null = null
    const timer = window.setTimeout(() => {
      cancelAbort?.()
      resolve()
    }, ms)
    cancelAbort = listen('draft retry abort', signal, 'abort', () => {
      window.clearTimeout(timer)
      resolve()
    }, {once: true})
  })
}

export async function runDraftStream(opts: DraftStreamOptions): Promise<void> {
  const {client, turnId, panelHost, isStopped, isTurnActive, signal} = opts
  let consecutiveErrors = 0
  while (!signal.aborted && !isStopped() && isTurnActive()) {
    const openedAt = Date.now()
    let frameCount = 0
    try {
      const stream = await client.draft(turnId, signal)
      if (!stream) return
      let ended = false
      for await (const batch of sseBatches(stream, () => signal.aborted || isStopped())) {
        if (signal.aborted || isStopped()) return
        for (const frame of batch) {
          if (signal.aborted || isStopped()) return
          let parsed: Record<string, unknown>
          try {
            parsed = JSON.parse(frame.data) as Record<string, unknown>
          } catch {
            continue
          }
          frameCount += 1
          if (typeof parsed.mode === 'string') {
            panelHost.applyDraftFrame(parsed as unknown as DraftFrame)
          } else if (typeof parsed.turn_id === 'string') {
            // `draft_end` frame: turn settled or cancelled on server.
            ended = true
            break
          }
        }
        if (ended) return
      }
      if (frameCount > 0 || (Date.now() - openedAt) >= 250) {
        consecutiveErrors = 0
      } else {
        // Immediate empty HTTP 200 EOF (e.g. broken proxy) -> back off instead of hot-looping.
        consecutiveErrors += 1
        if (consecutiveErrors > 5) return
        await delay(RETRY_DELAY_MS * consecutiveErrors, signal)
      }
    } catch (error) {
      if (signal.aborted || isStopped() || isAbortError(error)) return
      if (error instanceof TransportError && TERMINAL_DRAFT_STATUS.has(error.status)) {
        return
      }
      consecutiveErrors += 1
      if (consecutiveErrors > 5) return
      await delay(RETRY_DELAY_MS * consecutiveErrors, signal)
    }
  }
}
