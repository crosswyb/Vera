import { useSyncExternalStore } from 'react'

let currentNowMs = Date.now()
let timerId: ReturnType<typeof setInterval> | null = null
const listeners = new Set<() => void>()

function tick() {
  currentNowMs = Date.now()
  listeners.forEach((listener) => listener())
}

function updateVisibility() {
  if (document.hidden || listeners.size === 0) {
    if (timerId !== null) window.clearInterval(timerId)
    timerId = null
    return
  }
  if (timerId === null) {
    tick()
    timerId = window.setInterval(tick, 1000)
  }
}

function subscribeLiveClock(listener: () => void): () => void {
  listeners.add(listener)
  if (listeners.size === 1) {
    document.addEventListener('visibilitychange', updateVisibility)
    updateVisibility()
  }
  return () => {
    listeners.delete(listener)
    if (listeners.size === 0) {
      document.removeEventListener('visibilitychange', updateVisibility)
      updateVisibility()
    }
  }
}

function subscribeNoop(): () => void {
  return () => {}
}

function getLiveClockSnapshot(): number {
  return currentNowMs
}

const STATIC_CLOCK_FALLBACK = 0

function getStaticClockSnapshot(): number {
  return STATIC_CLOCK_FALLBACK
}

/**
 * Subscribe to a single shared 1Hz wall-clock store only in leaf components that
 * actively render ticking second counters (e.g. live meeting duration or running
 * research elapsed time). When no leaf is subscribed, zero timers run.
 *
 * Passing `overrideNowMs` disables subscription and returns the deterministic value
 * directly (preserving fixed-timestamp unit tests).
 */
export function useLiveClock(enabled: boolean, overrideNowMs?: number): number {
  const active = enabled && overrideNowMs === undefined
  const liveNowMs = useSyncExternalStore(
    active ? subscribeLiveClock : subscribeNoop,
    active ? getLiveClockSnapshot : getStaticClockSnapshot,
    getStaticClockSnapshot,
  )
  if (overrideNowMs !== undefined) return overrideNowMs
  return active ? liveNowMs : currentNowMs
}

export { useLiveClock as useLiveClockMs }

export function getLiveClockSubscriberCount(): number {
  return listeners.size
}
