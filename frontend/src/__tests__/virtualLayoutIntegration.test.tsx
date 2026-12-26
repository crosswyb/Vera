import { useRef } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { ClaimAuditPane } from '../components/meeting/ClaimAuditPane'
import { MeetingSearchPane } from '../components/meeting/MeetingSearchPane'
import { useVirtualWindow } from '../hooks/useVirtualWindow'
import type { ClaimAuditItem, MeetingRecord } from '../lib/types'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

function watchLayout() {
  const observers = new Map<ResizeObserver, ResizeObserverCallback>()
  class TestResizeObserver implements ResizeObserver {
    targets = new Set<Element>()
    constructor(callback: ResizeObserverCallback) {
      observers.set(this, callback)
    }
    observe(node: Element) { this.targets.add(node) }
    unobserve(node: Element) { this.targets.delete(node) }
    disconnect() { this.targets.clear() }
  }
  vi.stubGlobal('ResizeObserver', TestResizeObserver)
  return (node: Element, height: number) => {
    act(() => {
      for (const [observer, notify] of observers) {
        if (!(observer as TestResizeObserver).targets.has(node)) continue
        notify([{
          target: node,
          contentRect: new DOMRect(0, 0, 720, height),
          borderBoxSize: [{ blockSize: height, inlineSize: 720 }],
        } as unknown as ResizeObserverEntry], observer)
      }
    })
  }
}

it('recomputes the list origin after a preceding block grows or disappears, with no reads on stable scroll', async () => {
  const resize = watchLayout()
  let headerHeight = 240
  const rect = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    if (this.id === 'rows') return new DOMRect(0, headerHeight - this.parentElement!.scrollTop, 720, 800000)
    return new DOMRect(0, 0, 720, 400)
  })
  function Host({ showHeader }: { showHeader: boolean }) {
    const rows = useRef<HTMLDivElement>(null)
    const v = useVirtualWindow({ listRef: rows, count: 8000, estimateSize: 100, overscan: 3, viewportHeightOverride: 400 })
    return (
      <div ref={v.scrollRef} data-testid="scroll">
        {showHeader && <header />}
        <div id="rows" ref={rows}>
          {Array.from({ length: v.endIndex - v.startIndex }, (_, i) => <div key={i}>行{v.startIndex + i}</div>)}
        </div>
      </div>
    )
  }
  const { rerender } = render(<Host showHeader />)
  const scroller = screen.getByTestId('scroll')
  scroller.scrollTop = 10240
  fireEvent.scroll(scroller)
  expect(screen.getByText('行100')).toBeInTheDocument()
  headerHeight = 2240
  resize(scroller.querySelector('header')!, headerHeight)
  scroller.scrollTop += 100
  fireEvent.scroll(scroller)
  expect(screen.getByText('行81')).toBeInTheDocument()
  headerHeight = 0
  rerender(<Host showHeader={false} />)
  await act(async () => {})
  expect(screen.getByText('行103')).toBeInTheDocument()
  rect.mockClear()
  for (let i = 0; i < 50; i++) {
    scroller.scrollTop += 100
    fireEvent.scroll(scroller)
  }
  expect(screen.getByText('行153')).toBeInTheDocument()
  expect(rect).not.toHaveBeenCalled()
})

function auditRows(tier: 'P0' | 'P1', count: number): ClaimAuditItem[] {
  return Array.from({ length: count }, (_, i) => ({
    id: tier + '-' + i, tier, title: '合成主张 ' + i, impact: '待定', route: 'internal',
    needed_evidence: '合成证明', origins: [], source_refs: [], number_warnings: [],
    disposition: 'open', promoted_question_id: null,
  }))
}

function renderSharedAudit() {
  const resize = watchLayout()
  const scroller = document.createElement('div')
  document.body.append(scroller)
  const scrollContainerRef = { current: scroller }
  Object.defineProperties(scroller, { clientHeight: { value: 400 }, clientWidth: { value: 720 } })
  let p1Top = 20000
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    if (this === scroller) return new DOMRect(0, 0, 720, 400)
    if (this.tagName === 'ARTICLE') return new DOMRect(0, 0, 720, 184)
    const top = this.parentElement?.dataset.testid === 'claim-audit-p1-scroller' ? p1Top : 240
    return new DOMRect(0, top - scroller.scrollTop, 720, 19390)
  })
  const meeting: MeetingRecord = {
    id: 'test', title: '合成会议', state: 'ended',
    permissions: { model: true, model_recipient: 'test', search: false, auto_search: false },
  }
  const pane = (count: number) => (
    <ClaimAuditPane
      meeting={meeting}
      doc={{
        meeting_id: meeting.id, state: 'completed', generation: 1, basis_stale: false,
        p0_count: count, p1_count: 100, unresolved_p0_count: count,
        items: [...auditRows('P0', count), ...auditRows('P1', 100)],
      }}
      loading={false} error={null} hasTranscript scrollContainerRef={scrollContainerRef}
      onRunAudit={vi.fn()} onItemAction={vi.fn()} onPromoteItem={vi.fn()} onInspectSource={vi.fn()}
      onSelectQuestion={vi.fn()} onRetryLoad={vi.fn()}
    />
  )
  const { rerender } = render(pane(100), { container: scroller })
  const toggle = screen.getByRole('button', { name: /重要审校（P1/ })
  fireEvent.click(toggle)
  scroller.scrollTop = p1Top + 50 * 194
  fireEvent.scroll(scroller)
  expect(screen.getByTestId('claim-audit-card-P1-50')).toBeInTheDocument()
  const p0 = screen.getByTestId('claim-audit-p0-scroller').closest('section')!
  return {
    scroller, toggle,
    moveP1(delta: number, count?: number) {
      p1Top += delta
      if (count !== undefined) rerender(pane(count))
      resize(p0, p1Top - 240)
    },
  }
}

it('keeps P1 virtual rows aligned after P0 reflows, including collapse and reopen', () => {
  const { scroller, toggle, moveP1 } = renderSharedAudit()
  moveP1(20 * 194)
  scroller.scrollTop += 194
  fireEvent.scroll(scroller)
  expect(screen.getByTestId('claim-audit-card-P1-31')).toBeInTheDocument()
  fireEvent.click(toggle)
  expect(screen.queryByTestId('claim-audit-p1-scroller')).toBeNull()
  fireEvent.click(toggle)
  expect(screen.getByTestId('claim-audit-card-P1-31')).toBeInTheDocument()
})

it('does not clamp the shared scroll container to the end of P0 when P0 shrinks while reading P1', () => {
  const { scroller, moveP1 } = renderSharedAudit()
  const previous = scroller.scrollTop
  moveP1(-10 * 194, 90)
  expect(scroller.scrollTop).toBe(previous)
  expect(screen.getByTestId('claim-audit-card-P1-60')).toBeInTheDocument()
})

it('preserves exactly one gap between consecutive audit rows across virtual padding', () => {
  renderSharedAudit()
  const list = screen.getByTestId('claim-audit-p1-scroller').firstElementChild as HTMLElement
  const rows = list.children.length
  expect(rows).toBeGreaterThan(1)
  expect(rows).toBeLessThan(100)
  const visibleHeight = rows * 184 + (rows - 1) * 10
  expect(parseFloat(list.style.paddingTop) + visibleHeight + parseFloat(list.style.paddingBottom)).toBe(100 * 194 - 10)
})

it('keeps a tall search hit visible when loading more crosses the threshold, and resets on a new query', async () => {
  watchLayout()
  const select = vi.fn()
  const pane = (count: number, query: string) => (
    <MeetingSearchPane
      query={query} filter="segments" questions={[]} loading={false} effectiveTheme="light"
      result={{
        segments: Array.from({ length: count }, (_, i) => ({ id: 'seg' + i, text: query + i, source: 'manual' })),
        questions: [], segment_offset: 0, question_offset: 0, segment_total: 99, question_total: 0,
        more_segments: count < 99, more_questions: false,
      }}
      onSelectSegment={select} onSelectQuestion={vi.fn()} onLoadMore={vi.fn()}
      onFilterChange={vi.fn()} onClose={vi.fn()}
    />
  )
  const { rerender } = render(pane(39, '发言'))
  const list = screen.getByText('会议发言').parentElement!
  const scroller = list.parentElement!
  scroller.getBoundingClientRect = () => new DOMRect(0, 0, 720, 400)
  list.getBoundingClientRect = () => new DOMRect(0, -scroller.scrollTop, 720, 9000)
  vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(function (this: HTMLElement) {
    if (this.parentElement !== list) return 0
    return this.tagName === 'BUTTON' ? 220 : 20
  })
  scroller.scrollTop = 28 + 19 * 228
  fireEvent.scroll(scroller)
  await act(async () => rerender(pane(99, '发言')))
  expect(list.children.length).toBeLessThan(40)
  fireEvent.click(screen.getByText('发言19'))
  expect(select).toHaveBeenCalledWith('seg19')
  expect(scroller.scrollTop).toBe(28 + 19 * 228)
  const height = list.children.length * 228 - 8
  expect(parseFloat(list.style.paddingTop) + height + parseFloat(list.style.paddingBottom))
    .toBe(28 + 39 * 228 + 60 * 86 - 8)
  await act(async () => rerender(pane(99, '预算')))
  expect(scroller.scrollTop).toBe(0)
  expect(screen.getByText('预算0')).toBeInTheDocument()
})
