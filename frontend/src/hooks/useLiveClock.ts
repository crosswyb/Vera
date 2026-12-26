import { useEffect, useState } from 'react'

/**
 * Localized 1-second clock ticker for live duration and research elapsed badges.
 * - Keeps 1s ticks inside small leaf components instead of re-rendering the root App/TranscriptPane.
 * - Honors explicit `overrideMs` for deterministic unit tests without allocating timers.
 * - Pauses ticks while `document.hidden` is true and syncs immediately on `visibilitychange`.
 */
export function useLiveClockMs(active: boolean, overrideMs?: number): number {
  const [tickMs, setTickMs] = useState(() => Date.now())
  useEffect(() => {
    if (overrideMs !== undefined || !active) return
    let timer: number | undefined
    const syncIfVisible = () => {
      if (!document.hidden) setTickMs(Date.now())
    }
    const syncVisibility = () => {
      window.clearInterval(timer)
      if (document.hidden) return
      syncIfVisible()
      timer = window.setInterval(syncIfVisible, 1000)
    }
    syncVisibility()
    document.addEventListener('visibilitychange', syncVisibility)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', syncVisibility)
    }
  }, [active, overrideMs])
  return overrideMs ?? tickMs
}
