import { describe, expect, it, vi, afterEach } from 'vitest'
import { act, render } from '@testing-library/react'
import { useLiveClockMs } from '../hooks/useLiveClock'

function ClockProbe({ active, onParentRender }: { active: boolean; onParentRender?: () => void }) {
  onParentRender?.()
  return (
    <div>
      <ClockLeaf active={active} />
    </div>
  )
}

function ClockLeaf({ active }: { active: boolean }) {
  const now = useLiveClockMs(active)
  return <span data-testid="clock-ms">{now}</span>
}

describe('useLiveClockMs render isolation and visibility pause', () => {
  afterEach(() => {
    vi.useRealTimers()
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
  })

  it('ticks leaf component without re-rendering parent and pauses when document is hidden', () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-12-26T00:00:00.000Z'))
    let parentRenders = 0
    const { getByTestId } = render(
      <ClockProbe active={true} onParentRender={() => { parentRenders += 1 }} />,
    )

    expect(parentRenders).toBe(1)
    const t0 = Number(getByTestId('clock-ms').textContent)

    act(() => {
      vi.advanceTimersByTime(3000)
    })
    const t1 = Number(getByTestId('clock-ms').textContent)
    expect(t1 - t0).toBe(3000)
    // Parent must NOT re-render on leaf 1s ticks.
    expect(parentRenders).toBe(1)

    // Hide document: clock must stop advancing while hidden.
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'))
      expect(vi.getTimerCount()).toBe(0)
      vi.advanceTimersByTime(5000)
    })
    expect(Number(getByTestId('clock-ms').textContent)).toBe(t1)

    // Become visible again: clock immediately catches up on visibilitychange.
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'))
    })
    expect(Number(getByTestId('clock-ms').textContent)).toBe(t1 + 5000)
    expect(vi.getTimerCount()).toBe(1)
    expect(parentRenders).toBe(1)
  })
})
