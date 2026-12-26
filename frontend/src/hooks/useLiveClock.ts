import { useSyncExternalStore } from 'react'

let currentNowMs = Date.now()
let timerId: ReturnType<typeof setInterval> | null = null
const listeners = new Set<() => void>()

function startClockIfNeeded() {
  if (timerId !== null || typeof window === 'undefined') return
  currentNowMs = Date.now()
  timerId = window.setInterval(() => {
    currentNowMs = Date.now()
    listeners.forEach((listener) => listener())
  }, 1000)
}

function stopClockIfIdle() {
  if (listeners.size === 0 && timerId !== null && typeof window !== 'undefined') {
    window.clearInterval(timerId)
    timerId = null
  }
}

function subscribeLiveClock(listener: () => void): () => void {
  listeners.add(listener)
  startClockIfNeeded()
  return () => {
    listeners.delete(listener)
    stopClockIfIdle()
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

export function getLiveClockSubscriberCount(): number {
  return listeners.size
}
