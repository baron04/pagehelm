/**
 * Smooth buffered character reveal for streaming answers.
 *
 * Incoming streaming text acts as a FIFO character buffer `[visible, total)`:
 * - While streaming (`active === true`), characters drain on `requestAnimationFrame`
 *   using a fractional accumulator (refresh-rate independent across 60 Hz / 120 Hz)
 *   with an adaptive speed clamped between `MIN_CHARS_PER_SECOND` and
 *   `MAX_CHARS_PER_SECOND` so burst releases from server gating glide smoothly
 *   instead of popping in chunks.
 * - On normal prefix settlement (`active === false` with a small remaining tail
 *   `<= SETTLE_DRAIN_MAX_CHARS`), the remaining characters finish smoothly within
 *   `SETTLE_DRAIN_WINDOW_MS` instead of snapping abruptly or stalling completion.
 * - Large jumps, replacements, non-streaming replies, and `prefers-reduced-motion`
 *   render at full length immediately.
 */
import {useEffect, useRef, useState} from 'react'

/** Gentle floor rate when small chunks arrive, in characters per second. */
export const MIN_CHARS_PER_SECOND = 60
/** Peak burst ceiling during streaming so large chunks never pop in all at once. */
export const MAX_CHARS_PER_SECOND = 240
/** Adaptive catch-up window while streaming, in milliseconds. */
export const CATCH_UP_WINDOW_MS = 240
/** Maximum trailing buffer smoothly drained after settlement; larger deltas snap. */
export const SETTLE_DRAIN_MAX_CHARS = 120
/** Target duration for draining a small post-settlement tail, in milliseconds. */
export const SETTLE_DRAIN_WINDOW_MS = 180
/** Clamp frame delta so background tab resumes never jump huge chunks in one tick. */
const MAX_FRAME_DT_MS = 50

function prefersReducedMotion(): boolean {
  return typeof window !== 'undefined'
    && typeof window.matchMedia === 'function'
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches
}

export interface Reveal {
  /** How many characters of the entry are currently visible. */
  visible: number
  done: boolean
  /** Show all received text immediately. */
  skip: () => void
}

export function useReveal(total: number, active: boolean, initialVisible?: number): Reveal {
  const [visible, setVisible] = useState(() => {
    if (prefersReducedMotion()) return total
    if (active) return 0
    if (
      typeof initialVisible === 'number'
      && initialVisible > 0
      && initialVisible < total
      && (total - initialVisible) <= SETTLE_DRAIN_MAX_CHARS
    ) {
      return initialVisible
    }
    return total
  })
  const visibleRef = useRef(visible)
  const targetRef = useRef(total)
  const activeRef = useRef(active)
  const carryRef = useRef(0)
  const frame = useRef(0)
  const lastFrameAt = useRef(0)

  visibleRef.current = visible
  targetRef.current = total
  activeRef.current = active

  useEffect(() => {
    const stopLoop = () => {
      if (frame.current) {
        cancelAnimationFrame(frame.current)
        frame.current = 0
      }
      carryRef.current = 0
    }

    if (prefersReducedMotion()) {
      stopLoop()
      visibleRef.current = total
      setVisible(total)
      return
    }

    if (total < visibleRef.current) {
      // Draft was reset/cleared or replaced with shorter text.
      stopLoop()
      visibleRef.current = total
      setVisible(total)
      return
    }

    const behindNow = total - visibleRef.current
    if (!active) {
      if (behindNow <= 0 || behindNow > SETTLE_DRAIN_MAX_CHARS) {
        stopLoop()
        visibleRef.current = total
        setVisible(total)
        return
      }
    } else if (behindNow <= 0) {
      return
    }

    if (frame.current) return

    lastFrameAt.current = performance.now()
    const step = (now: number) => {
      const dtMs = Math.min(MAX_FRAME_DT_MS, Math.max(1, now - lastFrameAt.current))
      lastFrameAt.current = now
      const target = targetRef.current
      const behind = target - visibleRef.current
      if (behind <= 0) {
        frame.current = 0
        carryRef.current = 0
        return
      }
      const isStreaming = activeRef.current
      const charsPerMs = isStreaming
        ? Math.min(
            MAX_CHARS_PER_SECOND / 1000,
            Math.max(MIN_CHARS_PER_SECOND / 1000, behind / CATCH_UP_WINDOW_MS),
          )
        : Math.max(MAX_CHARS_PER_SECOND / 1000, behind / SETTLE_DRAIN_WINDOW_MS)
      carryRef.current += charsPerMs * dtMs
      const whole = Math.floor(carryRef.current)
      if (whole > 0) {
        carryRef.current -= whole
        const next = Math.min(target, visibleRef.current + whole)
        visibleRef.current = next
        setVisible(next)
        if (next >= target) {
          frame.current = 0
          carryRef.current = 0
          return
        }
      }
      frame.current = requestAnimationFrame(step)
    }
    frame.current = requestAnimationFrame(step)
  }, [active, total])

  useEffect(() => () => {
    if (frame.current) {
      cancelAnimationFrame(frame.current)
      frame.current = 0
    }
    carryRef.current = 0
  }, [])

  const shown = Math.min(visible, total)
  return {
    visible: shown,
    done: shown >= total,
    skip: () => {
      if (frame.current) {
        cancelAnimationFrame(frame.current)
        frame.current = 0
      }
      carryRef.current = 0
      visibleRef.current = targetRef.current
      setVisible(targetRef.current)
    },
  }
}
