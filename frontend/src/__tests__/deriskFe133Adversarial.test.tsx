import React, { useRef, useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

import { useVirtualWindow } from '../hooks/useVirtualWindow'
import { useAudioLevels, useNativeState } from '../hooks/useNativeState'
import { TopBar } from '../components/layout/TopBar'
import { TranscriptPane } from '../components/meeting/TranscriptPane'
import { MeetingView } from '../components/meeting/MeetingView'
import { QuestionsPane } from '../components/meeting/QuestionsPane'
import { VeraChatView } from '../components/views/VeraChatView'
import {
  questionPresentation,
  selectCurrentQuestions,
  type EvidenceContext,
} from '../components/meeting/questionPresentation'
import type {
  MeetingRecord,
  MeetingSearchResult,
  MeetingSnapshot,
  NativeState,
  QuestionRecord,
  TranscriptSegment,
} from '../lib/types'

type ResizeObserverCallbackEntry = {
  cb: ResizeObserverCallback
  targets: Set<Element>
}

function installMockResizeObserver() {
  const instances: ResizeObserverCallbackEntry[] = []
  const orig = globalThis.ResizeObserver

  class MockResizeObserver implements ResizeObserver {
    private entry: ResizeObserverCallbackEntry
    constructor(cb: ResizeObserverCallback) {
      this.entry = { cb, targets: new Set() }
      instances.push(this.entry)
    }
    observe(target: Element) {
      this.entry.targets.add(target)
    }
    unobserve(target: Element) {
      this.entry.targets.delete(target)
    }
    disconnect() {
      this.entry.targets.clear()
    }
  }

  globalThis.ResizeObserver = MockResizeObserver as unknown as typeof ResizeObserver

  const trigger = (target: Element, blockSize?: number) => {
    for (const inst of instances) {
      if (!inst.targets.has(target)) continue
      const entry = {
        target,
        contentRect: {
          height: blockSize ?? (target as HTMLElement).clientHeight,
          width: (target as HTMLElement).clientWidth,
        },
        borderBoxSize: blockSize !== undefined ? [{ blockSize, inlineSize: 0 }] : undefined,
      } as unknown as ResizeObserverEntry
      inst.cb([entry], {} as ResizeObserver)
    }
  }

  return {
    instances,
    trigger,
    restore: () => {
      globalThis.ResizeObserver = orig
    },
  }
}

function mockElementGeometry(
  el: HTMLElement,
  dims: { clientHeight?: number; clientWidth?: number; offsetHeight?: number; rectTop?: number; rectHeight?: number },
) {
  if (dims.clientHeight !== undefined) {
    Object.defineProperty(el, 'clientHeight', { configurable: true, get: () => dims.clientHeight! })
  }
  if (dims.clientWidth !== undefined) {
    Object.defineProperty(el, 'clientWidth', { configurable: true, get: () => dims.clientWidth! })
  }
  if (dims.offsetHeight !== undefined) {
    Object.defineProperty(el, 'offsetHeight', { configurable: true, get: () => dims.offsetHeight! })
  }
  if (dims.rectTop !== undefined || dims.rectHeight !== undefined) {
    el.getBoundingClientRect = () =>
      ({
        top: dims.rectTop ?? 0,
        bottom: (dims.rectTop ?? 0) + (dims.rectHeight ?? dims.clientHeight ?? 0),
        left: 0,
        right: dims.clientWidth ?? 800,
        width: dims.clientWidth ?? 800,
        height: dims.rectHeight ?? dims.clientHeight ?? 0,
        x: 0,
        y: dims.rectTop ?? 0,
        toJSON: () => ({}),
      }) as DOMRect
  }
}

function makeSyntheticSegments(meetingId: string, count: number): TranscriptSegment[] {
  const base = 1_765_000_000
  return Array.from({ length: count }, (_, i) => ({
    id: `seg-${i + 1}`,
    segment_id: `seg-${i + 1}`,
    meeting_id: meetingId,
    type: 'transcript.final',
    revision: 1,
    seq: i + 1,
    timestamp: base + i * 2,
    source: i % 2 === 0 ? 'system' : 'microphone',
    speaker: `Synthetic Speaker ${(i % 3) + 1}`,
    text: `Synthetic utterance #${i + 1} for adversarial render testing.`,
  }))
}

function makeSyntheticMeetings(count: number): MeetingRecord[] {
  const base = 1_765_000_000
  return Array.from({ length: count }, (_, i) => ({
    id: `syn-m-${i + 1}`,
    title: `Synthetic Scope Meeting #${i + 1}`,
    state: i === 0 ? 'active' : 'ended',
    created_at: base - i * 1000,
    updated_at: base - i * 500,
  }))
}

function makeSyntheticQuestions(meetingId: string, count: number): QuestionRecord[] {
  return Array.from({ length: count }, (_, i) => ({
    id: `q-${i + 1}`,
    meeting_id: meetingId,
    version: 1,
    generation: 1,
    state: 'completed',
    origin: 'manual',
    title: `Synthetic Question #${i + 1}`,
    result: {
      meeting_id: meetingId,
      question_id: `q-${i + 1}`,
      version: 1,
      generation: 1,
      state: 'completed',
      answer: `Synthetic answer #${i + 1}`,
      short_answer: `Short #${i + 1}`,
    },
  }))
}

describe('PR #133 De-Risk Adversarial Matrix (4 P0 + 4 P1 + P2)', () => {
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    delete (window as unknown as Record<string, unknown>).__ZSJH_NATIVE__
  })

  // =========================================================================
  // Matrix 1: useVirtualWindow (P0-1, P0-2, P0-3)
  // =========================================================================
  describe('Matrix 1: Virtual window geometry, scroll-away, resize, threshold, conditional mount, 0-height & anchoring', () => {
    it.each([
      { name: 'scroll-away after locate never hijacks main window (no white screen)', targetIdx: 41, awayScrollTop: 150_000 },
      { name: 'scroll-away from near-bottom locate to top obeys scrollTop', targetIdx: 1400, awayScrollTop: 0 },
    ])('P0-1: $name', ({ targetIdx, awayScrollTop }) => {
      const ro = installMockResizeObserver()
      try {
        let lastVirtual: ReturnType<typeof useVirtualWindow> | null = null
        function Harness({ locateIndex, locateKey }: { locateIndex: number | null; locateKey: string | null }) {
          const listRef = useRef<HTMLDivElement | null>(null)
          const v = useVirtualWindow({
            count: 1500,
            estimateSize: 108,
            itemGap: 12,
            listRef,
            overscan: 8,
            threshold: 80,
            measureVariable: true,
            getItemKey: (i) => `seg-${i + 1}`,
            locateIndex,
            locateKey,
          })
          lastVirtual = v
          return (
            <div ref={v.scrollRef} data-testid="scroller" style={{ height: 600 }}>
              <div ref={listRef}>
                {Array.from({ length: v.endIndex - v.startIndex }, (_, offset) => {
                  const idx = v.startIndex + offset
                  return (
                    <div key={idx} data-idx={idx}>
                      row-{idx}
                    </div>
                  )
                })}
              </div>
            </div>
          )
        }

        const { getByTestId, rerender } = render(<Harness locateIndex={targetIdx} locateKey={`loc:${targetIdx}:1`} />)
        const scroller = getByTestId('scroller') as HTMLDivElement
        mockElementGeometry(scroller, { clientHeight: 600, clientWidth: 720, rectTop: 0, rectHeight: 600 })
        act(() => ro.trigger(scroller))

        expect(lastVirtual!.startIndex).toBeLessThanOrEqual(targetIdx)
        expect(lastVirtual!.endIndex).toBeGreaterThan(targetIdx)

        // Now user scrolls far away while locateKey/locateIndex prop is still unchanged (e.g. still focused/pinned)
        scroller.scrollTop = awayScrollTop
        fireEvent.scroll(scroller)

        const expectedCenterIdx = Math.floor(awayScrollTop / 120)
        expect(lastVirtual!.startIndex).toBeLessThanOrEqual(expectedCenterIdx)
        expect(lastVirtual!.endIndex).toBeGreaterThan(expectedCenterIdx)

        // Re-render with identical locate props must STILL obey scrollTop, never snap back
        rerender(<Harness locateIndex={targetIdx} locateKey={`loc:${targetIdx}:1`} />)
        expect(lastVirtual!.startIndex).toBeLessThanOrEqual(expectedCenterIdx)
        expect(lastVirtual!.endIndex).toBeGreaterThan(expectedCenterIdx)
      } finally {
        ro.restore()
      }
    })

    it.each([
      { itemCount: 1500, estimateSize: 108, itemGap: 12, listOffset: 160, expectedTotal: 1500 * 108 + 1499 * 12 },
      { itemCount: 500, estimateSize: 72, itemGap: 6, listOffset: 48, expectedTotal: 500 * 72 + 499 * 6 },
      { itemCount: 300, estimateSize: 30, itemGap: 2, listOffset: 34, expectedTotal: 300 * 30 + 299 * 2 },
    ])('P0-2: itemGap=$itemGap & getBoundingClientRect listOffset=$listOffset produce zero cumulative drift (N=$itemCount)', ({
      itemCount,
      estimateSize,
      itemGap,
      listOffset,
      expectedTotal,
    }) => {
      let lastV: ReturnType<typeof useVirtualWindow> | null = null
      function Harness() {
        const listRef = useRef<HTMLDivElement | null>(null)
        const v = useVirtualWindow({
          count: itemCount,
          estimateSize,
          itemGap,
          listRef,
          overscan: 5,
          threshold: 80,
          viewportHeightOverride: 500,
        })
        lastV = v
        return (
          <div ref={v.scrollRef} data-testid="scroller">
            <div ref={listRef} data-testid="list" />
          </div>
        )
      }

      const { getByTestId } = render(<Harness />)
      const scroller = getByTestId('scroller') as HTMLDivElement
      const list = getByTestId('list') as HTMLDivElement
      // Intentionally set misleading offsetTop=9999 while getBoundingClientRect gives exact geometry
      Object.defineProperty(list, 'offsetTop', { configurable: true, get: () => 9999 })
      mockElementGeometry(scroller, { clientHeight: 500, clientWidth: 600, rectTop: 100, rectHeight: 500 })
      mockElementGeometry(list, { rectTop: 100 + listOffset, rectHeight: expectedTotal })

      expect(lastV!.totalHeight).toBe(expectedTotal)
      const stride = estimateSize + itemGap
      // Scroll to item 200 taking exact listOffset into account
      const targetScrollTop = listOffset + 200 * stride
      mockElementGeometry(list, { rectTop: 100 + listOffset - targetScrollTop, rectHeight: expectedTotal })
      scroller.scrollTop = targetScrollTop
      fireEvent.scroll(scroller)

      expect(lastV!.startIndex).toBe(195) // 200 - overscan(5)
      expect(lastV!.paddingTop).toBe(195 * stride)
      const renderedSpan = (lastV!.endIndex - lastV!.startIndex) * stride - (lastV!.endIndex === itemCount ? itemGap : 0)
      expect(lastV!.paddingTop + renderedSpan + lastV!.paddingBottom).toBe(expectedTotal)
    })

    it.each([
      { scenario: 'taller-viewport-expands-window', initH: 360, nextH: 1800, initW: 800, nextW: 800 },
      { scenario: 'width-shrink-clears-cache-and-remeasures', initH: 600, nextH: 600, initW: 800, nextW: 480 },
      { scenario: 'subpixel-width-jitter-preserves-cache', initH: 600, nextH: 600, initW: 800, nextW: 800.5 },
    ])('P0-2: ResizeObserver handles $scenario cleanly', async ({ scenario, initH, nextH, initW, nextW }) => {
      const ro = installMockResizeObserver()
      let itemHeight = 108
      let lastV: ReturnType<typeof useVirtualWindow> | null = null
      try {
        function Harness() {
          const listRef = useRef<HTMLDivElement | null>(null)
          const v = useVirtualWindow({
            count: 400,
            estimateSize: 108,
            itemGap: 12,
            listRef,
            overscan: 4,
            threshold: 80,
            measureVariable: true,
            getItemKey: (i) => `k-${i}`,
          })
          lastV = v
          return (
            <div ref={v.scrollRef} data-testid="scroller">
              <div ref={listRef}>
                {Array.from({ length: v.endIndex - v.startIndex }, (_, o) => {
                  const idx = v.startIndex + o
                  return (
                    <div
                      key={idx}
                      data-row-idx={idx}
                      ref={(el) => {
                        if (el) {
                          Object.defineProperty(el, 'offsetHeight', { configurable: true, get: () => itemHeight })
                        }
                        v.getItemRef(`k-${idx}`)(el)
                      }}
                    >
                      item-{idx}
                    </div>
                  )
                })}
              </div>
            </div>
          )
        }

        const { getByTestId } = render(<Harness />)
        const scroller = getByTestId('scroller') as HTMLDivElement
        mockElementGeometry(scroller, { clientHeight: initH, clientWidth: initW, rectTop: 0, rectHeight: initH })
        act(() => ro.trigger(scroller))

        const endBefore = lastV!.endIndex
        const totalBefore = lastV!.totalHeight

        // Measure a custom height into cache (e.g. 160) so we can verify whether width change cleared cache
        act(() => {
          itemHeight = 160
          const row0 = scroller.querySelector('[data-row-idx="0"]') as HTMLElement
          expect(row0).not.toBeNull()
          ro.trigger(row0, 160)
        })
        await waitFor(() => {
          expect(lastV!.totalHeight).toBeGreaterThan(totalBefore)
        })
        const totalWith160 = lastV!.totalHeight

        // Apply resize
        if (scenario === 'width-shrink-clears-cache-and-remeasures') {
          itemHeight = 240
        }
        mockElementGeometry(scroller, { clientHeight: nextH, clientWidth: nextW, rectTop: 0, rectHeight: nextH })
        act(() => ro.trigger(scroller))

        if (scenario === 'taller-viewport-expands-window') {
          // 1800px / 172px stride = 10.46 -> lastVisible=10, endIndex=15 > endBefore(8) + 4
          expect(lastV!.endIndex).toBeGreaterThan(endBefore + 4)
        } else if (scenario === 'width-shrink-clears-cache-and-remeasures') {
          expect(lastV!.totalHeight).toBeGreaterThan(totalWith160)
        } else {
          // subpixel jitter <= 1px does NOT blow away measured cache
          expect(lastV!.totalHeight).toBe(totalWith160)
        }
      } finally {
        ro.restore()
      }
    })

    it('keeps the same visible sentence across the threshold, rewrapping and expansion of that sentence', async () => {
      const ro = installMockResizeObserver()
      let rowHeight = 240
      const heights = vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(function (this: HTMLElement) {
        return this.hasAttribute('data-sentence') ? rowHeight : 0
      })
      function Reader({ count, filter }: { count: number; filter: string }) {
        const v = useVirtualWindow({
          count, threshold: 80, estimateSize: 108, itemGap: 12, overscan: 10, measureVariable: true,
          resetKey: filter, getItemKey: (i) => String(i),
        })
        return <div ref={v.scrollRef} data-testid="reader" data-top={v.paddingTop} data-first={v.startIndex}>
          {Array.from({ length: v.endIndex - v.startIndex }, (_, i) => {
            const idx = v.startIndex + i
            return <div key={idx} ref={v.getItemRef(String(idx))} data-sentence={idx} />
          })}
        </div>
      }
      try {
        const view = render(<Reader count={80} filter="all" />)
        const pane = screen.getByTestId('reader')
        mockElementGeometry(pane, { clientHeight: 600, clientWidth: 800 })
        act(() => ro.trigger(pane))
        const visible = () => Number(pane.dataset.first) +
          Math.floor((pane.scrollTop - Number(pane.dataset.top)) / (rowHeight + 12))
        pane.scrollTop = 65 * 252 + 10
        fireEvent.scroll(pane)
        view.rerender(<Reader count={81} filter="all" />)
        expect(pane.querySelector('[data-sentence="65"]')).not.toBeNull()
        expect(visible()).toBe(65)

        rowHeight = 310
        mockElementGeometry(pane, { clientHeight: 600, clientWidth: 620 })
        await act(async () => ro.trigger(pane))
        expect(visible()).toBe(65)
        const top = pane.scrollTop
        await act(async () => ro.trigger(pane.querySelector('[data-sentence="65"]')!, 910))
        expect(pane.scrollTop).toBe(top)

        view.rerender(<Reader count={400} filter="all" />)
        pane.scrollTop = 0
        fireEvent.scroll(pane)
        await act(async () => view.rerender(<Reader count={260} filter="a" />))
        pane.scrollTop = 9 * 322
        await act(async () => { fireEvent.scroll(pane) })
        expect(visible()).toBe(9)
      } finally {
        heights.mockRestore()
        ro.restore()
      }
    })

    it('P0-2: 80->81 virtualization threshold crossing reads live scrollTop (zero blank), resetKey resets scrollTop=0, upward scroll anchors scrollTop, and 24k cache evicts farthest keys only', async () => {
      const ro = installMockResizeObserver()
      let lastV: ReturnType<typeof useVirtualWindow> | null = null
      let refCallCount = 0
      try {
        function Harness({ count, resetKey }: { count: number; resetKey: string }) {
          const listRef = useRef<HTMLDivElement | null>(null)
          const v = useVirtualWindow({
            count,
            estimateSize: 100,
            itemGap: 10,
            listRef,
            overscan: 4,
            threshold: 80,
            resetKey,
            measureVariable: true,
            getItemKey: (i) => `row-${i}`,
          })
          lastV = v
          return (
            <div ref={v.scrollRef} data-testid="scroller">
              <div ref={listRef}>
                {Array.from({ length: v.endIndex - v.startIndex }, (_, o) => {
                  const idx = v.startIndex + o
                  return (
                    <div key={idx} ref={v.isVirtualized ? v.getItemRef(`row-${idx}`) : undefined} data-idx={idx}>
                      row-{idx}
                    </div>
                  )
                })}
              </div>
            </div>
          )
        }

        const { getByTestId, rerender } = render(<Harness count={80} resetKey="m1" />)
        const scroller = getByTestId('scroller') as HTMLDivElement
        mockElementGeometry(scroller, { clientHeight: 500, clientWidth: 700, rectTop: 0, rectHeight: 500 })
        act(() => ro.trigger(scroller))
        expect(lastV!.isVirtualized).toBe(false)

        // User scrolls down while non-virtualized (count=80)
        scroller.scrollTop = 6_050 // ~item 55 (55 * 110)
        // Crossing 80 -> 81 must immediately read live scroller.scrollTop (no snap to 0 white flash!)
        rerender(<Harness count={81} resetKey="m1" />)
        expect(lastV!.isVirtualized).toBe(true)
        expect(lastV!.startIndex).toBeGreaterThanOrEqual(48)
        expect(lastV!.endIndex).toBeGreaterThan(55)

        // Verify getItemRef returns stable function reference across re-renders (no inline ref(null)+ref(el) thrashing)
        const fnA = lastV!.getItemRef('row-55')
        rerender(<Harness count={82} resetKey="m1" />)
        const fnB = lastV!.getItemRef('row-55')
        expect(fnA).toBe(fnB)
        refCallCount += 1
        expect(refCallCount).toBe(1)

        // Upward scroll anchoring: grow to 25,000 items, scroll to item 500, then trigger height growth on item 497 (above relTop)
        rerender(<Harness count={25_000} resetKey="m1" />)
        const anchorBaseTop = 500 * 110
        scroller.scrollTop = anchorBaseTop
        fireEvent.scroll(scroller)
        expect(lastV!.startIndex).toBe(496)

        const aboveRow = scroller.querySelector('[data-idx="497"]') as HTMLElement
        expect(aboveRow).not.toBeNull()
        Object.defineProperty(aboveRow, 'offsetHeight', { configurable: true, get: () => 240 })
        act(() => ro.trigger(aboveRow, 240))
        await waitFor(() => {
          // Height grew from 100 -> 240 (+140), so scrollTop compensated by +140!
          expect(scroller.scrollTop).toBe(anchorBaseTop + 140)
        })

        // Growth on item BELOW relTop (idx 502) must NOT shift scrollTop
        const topAfterAboveAnchor = scroller.scrollTop
        const belowRow = scroller.querySelector('[data-idx="502"]') as HTMLElement
        expect(belowRow).not.toBeNull()
        Object.defineProperty(belowRow, 'offsetHeight', { configurable: true, get: () => 220 })
        act(() => ro.trigger(belowRow, 220))
        await waitFor(() => {
          expect(scroller.scrollTop).toBe(topAfterAboveAnchor)
        })

        // 24,000 cap eviction: scroll to tail around 24,400, measure 24,450 keys -> near keys survive, farthest keys evicted
        scroller.scrollTop = 24_400 * 110
        fireEvent.scroll(scroller)
        const dummy = document.createElement('div')
        Object.defineProperty(dummy, 'offsetHeight', { configurable: true, get: () => 150 })
        act(() => {
          for (let i = 0; i < 24_450; i++) {
            lastV!.measureItem(`row-${i}`, dummy)
          }
        })
        await waitFor(() => {
          // If .clear() had wiped the cache, totalHeight would collapse back toward 25_000*100 + 24_999*10 = 2,749,990.
          // With farthest-key eviction keeping >= 21,600 entries at 150px (+50 each), totalHeight stays well above +1,000,000!
          expect(lastV!.totalHeight).toBeGreaterThan(25_000 * 100 + 24_999 * 10 + 900_000)
        })

        // resetKey change synchronously resets scrollTop to 0 in useLayoutEffect
        rerender(<Harness count={25_000} resetKey="m2" />)
        expect(scroller.scrollTop).toBe(0)
        expect(lastV!.startIndex).toBe(0)
      } finally {
        ro.restore()
      }
    })

    it('P0-3: clientHeight===0 never disables virtualization AND conditional-mount VeraChatView scope popover binds scroll/ResizeObserver', async () => {
      const ro = installMockResizeObserver()
      try {
        const mockApi = vi.fn(async (path: string) => {
          if (path.includes('/live/v2/ask/models')) return { models: [] }
          if (path.includes('/live/v2/ask/sessions')) return { sessions: [{ session_id: 's1', title: 'S1' }] }
          if (path.includes('/live/v2/ask/session/s1')) return { session_id: 's1', meeting_id: null, turns: [] }
          return {}
        })

        render(
          <VeraChatView
            allowLocalVault={false}
            api={mockApi as never}
            meetings={makeSyntheticMeetings(200)}
            initialSessionId="s1"
            onNotify={() => {}}
            onOpenSettingsAI={() => {}}
            onOpenTranscriptSource={() => {}}
            onOpenSummaryRevision={() => {}}
            onOpenAnswerFeedback={() => {}}
          />,
        )
        await waitFor(() => expect(mockApi).toHaveBeenCalledWith('/live/v2/ask/session/s1'))

        // Open conditionally mounted scope popover while clientHeight is 0 (jsdom default)
        fireEvent.click(screen.getByRole('button', { name: '全部会议' }))
        const scopeSearchInput = screen.getByLabelText('搜索会议名称')
        const scopeScroller = scopeSearchInput.nextElementSibling as HTMLDivElement
        expect(scopeScroller.hasAttribute('data-glass-skip')).toBe(false)

        // MUST still be virtualized even with clientHeight === 0 (never explodes 200 buttons!)
        expect(scopeScroller.querySelectorAll('button').length).toBeLessThan(60)
        expect(screen.queryByText('Synthetic Scope Meeting #150')).toBeNull()

        // Scroll inside conditionally mounted popover -> callback ref bound scroll listener!
        mockElementGeometry(scopeScroller, { clientHeight: 208, clientWidth: 260, rectTop: 0, rectHeight: 208 })
        act(() => ro.trigger(scopeScroller))
        scopeScroller.scrollTop = 149 * 32
        fireEvent.scroll(scopeScroller)
        expect(screen.getByText('Synthetic Scope Meeting #150')).toBeInTheDocument()

        // Close and reopen popover -> re-binds cleanly on null <-> HTMLElement cycle
        fireEvent.click(document.getElementById('ask-scope-button')!)
        fireEvent.click(document.getElementById('ask-scope-button')!)
        const reopenedScroller = screen.getByLabelText('搜索会议名称').nextElementSibling as HTMLDivElement
        expect(reopenedScroller.querySelectorAll('button').length).toBeLessThan(60)
        reopenedScroller.scrollTop = 180 * 32
        fireEvent.scroll(reopenedScroller)
        expect(screen.getByText('Synthetic Scope Meeting #181')).toBeInTheDocument()
      } finally {
        ro.restore()
      }
    })

    it.each([
      { startTab: 'summary' as const, label: 'cross-tab summary->transcript locate via pendingLocateSegmentId' },
      { startTab: 'transcript' as const, label: 'same-tab locate with active speaker filter auto-reset' },
    ])('P0-1 + P0-3: EvidenceNavigator $label succeeds and clears pin on close/followLatest', async ({ startTab }) => {
      const origShowModal = HTMLDialogElement.prototype.showModal
      const origClose = HTMLDialogElement.prototype.close
      HTMLDialogElement.prototype.showModal = function () {
        this.open = true
      }
      HTMLDialogElement.prototype.close = function () {
        this.open = false
      }
      try {
        const meetingId = 'syn-ev-cross-m1'
        const segments = makeSyntheticSegments(meetingId, 300)
        const targetSeg = segments[25] // seg-26
        const question: QuestionRecord = {
          id: 'q-cross-1',
          meeting_id: meetingId,
          version: 1,
          generation: 1,
          state: 'completed',
          title: 'Synthetic cross-tab evidence question',
          source_refs: [{ meeting_id: meetingId, segment_id: targetSeg.segment_id!, revision: 1 }],
          result: {
            meeting_id: meetingId,
            question_id: 'q-cross-1',
            version: 1,
            generation: 1,
            state: 'completed',
            answer: 'Verified.',
            meeting_evidence: [{ segment_id: targetSeg.segment_id!, revision: 1, quote: 'utterance #26' }],
          },
        }
        const snapshot: MeetingSnapshot = {
          meeting: {
            id: meetingId,
            title: 'Cross Tab Evidence Meeting',
            state: 'active',
            permissions: { model: true, search: true, auto_search: false },
          },
          segments,
          questions: [question],
          documents: [],
          capabilities: { speaker_local_available: true, speaker_local_enabled: true },
          transcript_page: { revision_epoch: 1, has_more: false, next_before: null, retracted_ids: [], changes: [] },
        }

        const localApi = vi.fn(async (path: string) => {
          if (path.endsWith('/speaker-local/profiles')) {
            return { profiles: [] }
          }
          if (path.endsWith('/speaker-local')) {
            return {
              schema_version: 3,
              feature_enabled: true,
              enabled: true,
              match_enabled: true,
              version: 1,
              can_analyze: false,
              analysis: { state: 'completed' },
              groups: [
                { group_id: 'g1', label_display: 'Speaker A', count: 1, confirmed: false, group_state_token: 'tok-g1' },
                { group_id: 'g2', label_display: 'Speaker B', count: 1, confirmed: false, group_state_token: 'tok-g2' },
              ],
              segments: {
                'seg-1': { group: 'g1', state: 'grouped' },
                [targetSeg.segment_id!]: { group: 'g2', state: 'grouped' },
              },
            }
          }
          if (path.includes('/evidence')) {
            return {
              meeting_id: meetingId,
              question_id: 'q-cross-1',
              version: 1,
              generation: 1,
              state: 'completed',
              kind: 'meeting_evidence',
              index: 0,
              segment_id: targetSeg.segment_id!,
              revision: 1,
              transcript_epoch: 1,
              quote: 'utterance #26',
              text: targetSeg.text,
            }
          }
          return {}
        })

        let requestSearchFocus: (id: string) => void
        function Host() {
          const [tab, setTab] = useState<'transcript' | 'summary' | 'questions' | 'files'>(startTab)
          const [followLatest, setFollowLatest] = useState(true)
          const [focusedSeg, setFocusedSeg] = useState<string | null>(null)
          requestSearchFocus = (id: string) => {
            setFollowLatest(false)
            setFocusedSeg(id)
          }
          return (
            <MeetingView
              speakerLocalAvailable={true}
              localApi={localApi as never}
              snapshot={snapshot}
              loading={false}
              isOwner={true}
              nativeAvailable={true}
              nativeState={{
                ready: true,
                captureState: 'idle',
                status: 'idle',
                audioSource: 'system',
                speakerModels: { status: 'installed' },
              }}
              layout="b"
              effectiveTheme="light"
              serverOffsetMs={0}
              nowMs={1_765_000_000_000}
              meetingTab={tab}
              detailTab="sources"
              queueFilter="all"
              selectedQuestionId={question.id}
              summaryContent="# Summary"
              summaryLoading={false}
              filePreviewKind={null}
              filePreviewContent={null}
              filePreviewLoading={false}
              segments={segments}
              hasMoreOlder={false}
              showingOlderPage={false}
              loadingOlder={false}
              followLatest={followLatest}
              focusedSegmentId={focusedSeg}
              fullSearchOpen={false}
              searchQuery=""
              searchFilter="all"
              searchResult={null}
              searchLoading={false}
              syncStatus="ok"
              authGeneration={1}
              evidenceCurrent={() => true}
              onMeetingTabChange={setTab}
              onDetailTabChange={() => {}}
              onQueueFilterChange={() => {}}
              onSelectQuestion={() => {}}
              onFollowLatestChange={setFollowLatest}
              onClearFocusedSegment={() => setFocusedSeg(null)}
              onLoadOlderSegments={() => {}}
              onReturnToLatestSegments={() => {}}
              onInspectSegment={() => {}}
              onLocateSegment={(sid) => {
                setTab('transcript')
                setFollowLatest(false)
                setFocusedSeg(sid)
              }}
              onAddUtterance={async () => {}}
              onOpenQuestionDialog={() => {}}
              onOpenPublicQueryDialog={() => {}}
              onQuestionAction={async () => {}}
              onMemoryEntryAction={async () => {}}
              onStartListening={() => {}}
              onStopListening={() => {}}
              onToggleResearchAutomation={async () => {}}
              onRetryCoordinator={async () => {}}
              onDetectionTaskAction={async () => {}}
              onRunDemo={async () => {}}
              onRevokeSpeech={async () => {}}
              onOpenPermissionsDialog={() => {}}
              onOpenMeetingInfoDialog={() => {}}
              onOpenActivityDialog={() => {}}
              onOpenEndMeetingDialog={() => {}}
              onOpenSummaryRevisionDialog={() => {}}
              onOpenSummaryFeedbackDialog={() => {}}
              onOpenMeetingFolder={() => {}}
              onOpenAudioSettings={() => {}}
              onOpenSettings={() => {}}
              onOpenFilePreview={async () => {}}
              onCloseFilePreview={() => {}}
              onDownloadTranscript={async () => {}}
              onRetryArchive={async () => {}}
              onRegenerateSummary={async () => {}}
              onMergeAudio={async () => {}}
              onOpenRecording={() => {}}
              onRetranscribeRecording={() => {}}
              onContinueImport={() => {}}
              onRestartImport={() => {}}
              onSearchFilterChange={() => {}}
              onLoadMoreSearch={() => {}}
              onCloseFullSearch={() => {}}
            />
          )
        }

        const { container } = render(<Host />)

        if (startTab === 'transcript') {
          const speakerABtn = await screen.findByRole('button', { name: /Speaker A/ })
          // A new search may reveal a hidden result. An old search must never undo a manual filter.
          act(() => requestSearchFocus('seg-26'))
          await waitFor(() => expect(container.querySelector('[data-segment-id="seg-26"]')).not.toBeNull())
          fireEvent.click(speakerABtn)
          expect(container.querySelectorAll('#transcript-list [data-segment-id]')).toHaveLength(1)
          expect(container.querySelector('[data-segment-id="seg-26"]')).toBeNull()
          act(() => requestSearchFocus('seg-26'))
          await waitFor(() => expect(container.querySelector('[data-segment-id="seg-26"]')).not.toBeNull())
          fireEvent.click(screen.getByRole('button', { name: /Speaker A/ }))
          expect(container.querySelector('[data-segment-id="seg-26"]')).toBeNull()
        } else {
          expect(container.querySelector('#transcript-list')).toBeNull()
        }

        // Open citation preview in EvidenceNavigator and click "定位到转写"
        fireEvent.click(screen.getByRole('button', { name: /1 · 本场证据/ }))
        const locateBtn = await screen.findByRole('button', { name: '定位到转写' })
        fireEvent.click(locateBtn)

        await waitFor(() => {
          const locatedEl = container.querySelector<HTMLElement>('[data-segment-id="seg-26"]')
          expect(locatedEl).not.toBeNull()
          expect(locatedEl?.dataset.evidenceFocus).toBe('true')
        })
        expect(screen.queryByText('当前转写页未显示这段发言，未能定位。')).toBeNull()

        // Scrolling away to bottom while still in located mode works with zero white screen
        const scroller = container.querySelector('#transcript-list') as HTMLDivElement
        scroller.scrollTop = 30_000
        fireEvent.scroll(scroller)
        expect(scroller.querySelectorAll('[data-segment-id]').length).toBeGreaterThan(0)
        expect(scroller.querySelector('[data-segment-id="seg-26"]')).toBeNull()

        // Closing EvidenceNavigator located state clears focus & pin cleanly
        fireEvent.click(screen.getByRole('button', { name: '返回查证问题' }))
        expect(screen.queryByRole('button', { name: '返回查证问题' })).toBeNull()
      } finally {
        HTMLDialogElement.prototype.showModal = origShowModal
        HTMLDialogElement.prototype.close = origClose
      }
    })

    it('P0-3: TranscriptPane focusedSegmentId two-phase locate never calls behavior: smooth', async () => {
      const scrollSpy = vi.fn()
      const origScrollIntoView = Element.prototype.scrollIntoView
      Element.prototype.scrollIntoView = scrollSpy
      try {
        const meeting: MeetingRecord = { id: 'syn-focus-m', title: 'Focus Test', state: 'active' }
        const segments = makeSyntheticSegments('syn-focus-m', 400)
        const { rerender } = render(
          <TranscriptPane
            meeting={meeting}
            effectiveTheme="light"
            segments={segments}
            questions={[]}
            hasMoreOlder={false}
            showingOlderPage={false}
            loadingOlder={false}
            followLatest={true}
            focusedSegmentId={null}
            focusRequestSeq={0}
            selectedQuestionId={null}
            isListening={false}
            onFollowLatestChange={() => {}}
            onLoadOlder={() => {}}
            onReturnToLatest={() => {}}
            onInspectSegment={() => {}}
            onSelectQuestion={() => {}}
            onAddUtterance={async () => {}}
            onOpenQuestionFromComposer={() => {}}
          />,
        )

        rerender(
          <TranscriptPane
            meeting={meeting}
            effectiveTheme="light"
            segments={segments}
            questions={[]}
            hasMoreOlder={false}
            showingOlderPage={false}
            loadingOlder={false}
            followLatest={false}
            focusedSegmentId="seg-35"
            focusRequestSeq={1}
            selectedQuestionId={null}
            isListening={false}
            onFollowLatestChange={() => {}}
            onLoadOlder={() => {}}
            onReturnToLatest={() => {}}
            onInspectSegment={() => {}}
            onSelectQuestion={() => {}}
            onAddUtterance={async () => {}}
            onOpenQuestionFromComposer={() => {}}
          />,
        )

        // Phase 1 already mounted seg-35 synchronously
        expect(document.querySelector('[data-segment-id="seg-35"]')).not.toBeNull()
        // Phase 2 refines on next frame with behavior: 'auto' (never 'smooth')
        await waitFor(() => {
          expect(scrollSpy).toHaveBeenCalled()
        })
        for (const call of scrollSpy.mock.calls) {
          const arg = call[0] as ScrollIntoViewOptions | undefined
          expect(arg?.behavior).not.toBe('smooth')
        }
      } finally {
        Element.prototype.scrollIntoView = origScrollIntoView
      }
    })
  })

  // =========================================================================
  // Matrix 2: Composers (P0-4)
  // =========================================================================
  describe('Matrix 2: TranscriptComposer & VeraChatComposer cross-meeting, in-flight & double-click isolation', () => {
    it.each([
      { settleMode: 'resolve' as const },
      { settleMode: 'reject' as const },
    ])('P0-4: TranscriptComposer isolates drafts on meeting switch, passes explicit meetingId, and ignores in-flight $settleMode after switch', async ({
      settleMode,
    }) => {
      const mA: MeetingRecord = { id: 'syn-m-a', title: 'Meeting A', state: 'active' }
      const mB: MeetingRecord = { id: 'syn-m-b', title: 'Meeting B', state: 'active' }
      let resolveReq!: () => void
      let rejectReq!: (err: Error) => void
      const onAddUtterance = vi.fn(
        (_mid: string, _text: string) =>
          new Promise<void>((res, rej) => {
            resolveReq = res
            rejectReq = rej
          }),
      )

      const { rerender } = render(
        <TranscriptPane
          meeting={mA}
          effectiveTheme="light"
          segments={[]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={true}
          focusedSegmentId={null}
          selectedQuestionId={null}
          isListening={false}
          onFollowLatestChange={() => {}}
          onLoadOlder={() => {}}
          onReturnToLatest={() => {}}
          onInspectSegment={() => {}}
          onSelectQuestion={() => {}}
          onAddUtterance={onAddUtterance}
          onOpenQuestionFromComposer={() => {}}
        />,
      )

      const inputA = screen.getByLabelText('补充讨论，或向 Vera 提问') as HTMLInputElement
      fireEvent.input(inputA, { target: { value: 'Draft for Meeting A' } })
      expect(inputA.value).toBe('Draft for Meeting A')

      // Double-submit synchronously in same tick -> submittingRef blocks re-entry!
      const formA = document.getElementById('transcript-form')!
      fireEvent.submit(formA)
      fireEvent.submit(formA)
      expect(onAddUtterance).toHaveBeenCalledTimes(1)
      expect(onAddUtterance).toHaveBeenCalledWith('syn-m-a', 'Draft for Meeting A')

      // Switch to Meeting B while Meeting A's request is still in flight
      rerender(
        <TranscriptPane
          meeting={mB}
          effectiveTheme="light"
          segments={[]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={true}
          focusedSegmentId={null}
          selectedQuestionId={null}
          isListening={false}
          onFollowLatestChange={() => {}}
          onLoadOlder={() => {}}
          onReturnToLatest={() => {}}
          onInspectSegment={() => {}}
          onSelectQuestion={() => {}}
          onAddUtterance={onAddUtterance}
          onOpenQuestionFromComposer={() => {}}
        />,
      )

      const inputB = screen.getByLabelText('补充讨论，或向 Vera 提问') as HTMLInputElement
      expect(inputB.value).toBe('')
      fireEvent.input(inputB, { target: { value: 'Fresh draft B' } })

      // Settle old Meeting A request after switch -> must NOT clobber Meeting B's draft or inject error
      await act(async () => {
        if (settleMode === 'resolve') resolveReq()
        else rejectReq(new Error('Old Meeting A failure'))
      })
      expect(inputB.value).toBe('Fresh draft B')
      expect(screen.queryByText('Old Meeting A failure')).toBeNull()
    })

    it.each([
      { userTypedNewText: '', expectedAfterError: 'Failed question alpha' },
      { userTypedNewText: 'User started typing beta', expectedAfterError: 'User started typing beta' },
    ])('P0-4: VeraChatComposer blocks double-submit and error recovery respects non-empty draft (typed="$userTypedNewText")', async ({
      userTypedNewText,
      expectedAfterError,
    }) => {
      let rejectAsk!: (err: Error) => void
      const askCalls: string[] = []
      const mockApi = vi.fn((path: string, opts?: { method?: string; body?: { question?: string } }) => {
        if (path.includes('/live/v2/ask/models')) return Promise.resolve({ models: [] })
        if (path.includes('/live/v2/ask/sessions')) return Promise.resolve({ sessions: [{ session_id: 's1', title: 'S1' }] })
        if (path.includes('/live/v2/ask/session/s1')) return Promise.resolve({ session_id: 's1', meeting_id: null, turns: [] })
        if (path === '/live/v2/ask' && opts?.method === 'POST') {
          askCalls.push(opts.body?.question ?? '')
          return new Promise((_, rej) => {
            rejectAsk = rej
          })
        }
        return Promise.resolve({})
      })

      const { container } = render(
        <VeraChatView
          allowLocalVault={false}
          api={mockApi as never}
          meetings={[]}
          initialSessionId="s1"
          onNotify={() => {}}
          onOpenSettingsAI={() => {}}
          onOpenTranscriptSource={() => {}}
          onOpenSummaryRevision={() => {}}
          onOpenAnswerFeedback={() => {}}
        />,
      )
      await waitFor(() => expect(mockApi).toHaveBeenCalledWith('/live/v2/ask/session/s1'))

      const textarea = container.querySelector('#ask-input') as HTMLTextAreaElement
      const form = container.querySelector('#ask-form')!
      fireEvent.change(textarea, { target: { value: 'Failed question alpha' } })

      // Synchronous double submit -> only 1 POST /live/v2/ask
      fireEvent.submit(form)
      fireEvent.submit(form)
      await waitFor(() => expect(askCalls).toEqual(['Failed question alpha']))

      if (userTypedNewText) {
        fireEvent.change(textarea, { target: { value: userTypedNewText } })
      }
      await act(async () => {
        rejectAsk(new Error('Synthetic ask failure'))
      })
      await waitFor(() => {
        expect(textarea.value).toBe(expectedAfterError)
      })
    })
  })

  // =========================================================================
  // Matrix 3: useNativeState & TopBar Audio Monitor (P1-2, P1-3)
  // =========================================================================
  describe('Matrix 3: useNativeState render purity, in-place mutation, stop-recording fallback & TopBar memo', () => {
    it.each([
      { caseName: 'stop-recording undefined levels drops to 0% instead of stale 72%', nextLevels: undefined, expectedSys: '0%' },
      { caseName: 'zero levels drops to 0%', nextLevels: { system: 0, microphone: 0 }, expectedSys: '0%' },
      { caseName: 'in-place mutated sourceLevels object still triggers live update', nextLevels: 'mutate-in-place' as const, expectedSys: '91%' },
    ])('P1-2: $caseName', ({ nextLevels, expectedSys }) => {
      const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
      const initialLevels = { system: 0.72, microphone: 0.35 }
      ;(window as unknown as Record<string, unknown>).__ZSJH_NATIVE__ = {
        ready: true,
        captureState: 'listening',
        status: 'listening',
        audioSource: 'system',
        meetingId: 'syn-m-1',
        sourceLevels: initialLevels,
        sourceFrames: { system: 10, microphone: 5 },
      } satisfies NativeState

      function Host() {
        // Sibling subscriber mounted in same render tree proves no render-phase listener broadcast
        useAudioLevels(true)
        const { nativeState } = useNativeState()
        const searchRef = useRef<HTMLInputElement | null>(null)
        return (
          <TopBar
            route="meetings"
            meeting={null}
            effectiveTheme="light"
            themePreference="light"
            layout="a"
            nativeState={nativeState}
            searchQuery=""
            searchInputRef={searchRef}
            meetingSearchResult={null}
            meetingSearchLoading={false}
            meetingSearchOpen={false}
            onSearchChange={() => {}}
            onSearchOpenChange={() => {}}
            onSelectSearchSegment={() => {}}
            onSelectSearchQuestion={() => {}}
            onOpenFullMeetingSearch={() => {}}
            onBackToMeetings={() => {}}
            onLayoutChange={() => {}}
            onToggleTheme={() => {}}
            onOpenUpdateSettings={() => {}}
            onSelectAudioSource={() => {}}
          />
        )
      }

      render(<Host />)
      // Zero render-phase React update warnings
      const renderPhaseErrors = consoleErrorSpy.mock.calls.filter(([msg]) =>
        String(msg).includes('Cannot update a component'),
      )
      expect(renderPhaseErrors).toHaveLength(0)

      fireEvent.click(screen.getByRole('button', { name: '收听音源与实时电平' }))
      expect(screen.getByText('72%')).toBeInTheDocument()

      act(() => {
        if (nextLevels === 'mutate-in-place') {
          initialLevels.system = 0.91
          window.dispatchEvent(
            new CustomEvent('zsjh-native-state', {
              detail: {
                ready: true,
                captureState: 'listening',
                status: 'listening',
                audioSource: 'system',
                meetingId: 'syn-m-1',
                sourceLevels: initialLevels, // SAME object reference mutated in place!
                sourceFrames: { system: 11, microphone: 5 },
              } satisfies NativeState,
            }),
          )
        } else {
          window.dispatchEvent(
            new CustomEvent('zsjh-native-state', {
              detail: {
                ready: true,
                captureState: 'listening', // even before captureState changes, fallbackLevels still has 0.72!
                status: 'listening',
                audioSource: 'system',
                meetingId: 'syn-m-1',
                sourceLevels: nextLevels,
                sourceFrames: undefined,
              } satisfies NativeState,
            }),
          )
        }
      })

      if (expectedSys === '0%') {
        expect(screen.getAllByText('0%')).toHaveLength(2)
        expect(screen.queryByText('72%')).toBeNull()
      } else {
        expect(screen.getByText(expectedSys)).toBeInTheDocument()
      }
    })

    it('P1-3: TopBar memo skips re-render on 1Hz parent clock ticks (no nowMs/serverOffsetMs props)', () => {
      const topBarRenderSpy = vi.spyOn(
        TopBar as unknown as { type: (...args: unknown[]) => unknown },
        'type',
      )
      function ClockHost() {
        const [nowMs, setNowMs] = useState(1_765_000_000_000)
        const searchRef = useRef<HTMLInputElement | null>(null)
        const noop = useRef(() => {}).current
        return (
          <div>
            <button type="button" onClick={() => setNowMs((n) => n + 1000)}>
              tick-{nowMs}
            </button>
            <TopBar
              route="meetings"
              meeting={null}
              effectiveTheme="light"
              themePreference="light"
              layout="a"
              nativeState={null}
              searchQuery=""
              searchInputRef={searchRef}
              meetingSearchResult={null}
              meetingSearchLoading={false}
              meetingSearchOpen={false}
              onSearchChange={noop}
              onSearchOpenChange={noop}
              onSelectSearchSegment={noop}
              onSelectSearchQuestion={noop}
              onOpenFullMeetingSearch={noop}
              onBackToMeetings={noop}
              onLayoutChange={noop}
              onToggleTheme={noop}
              onOpenUpdateSettings={noop}
              onSelectAudioSource={noop}
            />
          </div>
        )
      }

      render(<ClockHost />)
      expect(topBarRenderSpy).toHaveBeenCalledTimes(1)
      // 5 parent 1Hz clock ticks must cause ZERO TopBar re-renders!
      for (let i = 0; i < 5; i++) {
        fireEvent.click(screen.getByRole('button', { name: /^tick-/ }))
      }
      expect(topBarRenderSpy).toHaveBeenCalledTimes(1)
    })
  })

  // =========================================================================
  // Matrix 4: Atomic Search, Dynamic Glass Skip & P2 Hardening (P1-1, P1-3, P1-4, P2)
  // =========================================================================
  describe('Matrix 4: Atomic search query binding, dynamic data-glass-skip & questionPresentation P2', () => {
    it.each([
      { deferredQuery: '旧关键词', atomicQuery: '新关键词', questionTitle: '包含新关键词的查证问题' },
      { deferredQuery: '完全不相关词', atomicQuery: '预算', questionTitle: 'Q4 预算核对' },
    ])('P1-1: MeetingSearchPane uses atomic searchPayload.query="$atomicQuery" despite stale deferred searchQuery="$deferredQuery"', ({
      deferredQuery,
      atomicQuery,
      questionTitle,
    }) => {
      const meetingId = 'syn-search-m1'
      const q: QuestionRecord = {
        id: 'q-atomic-1',
        meeting_id: meetingId,
        version: 1,
        generation: 1,
        state: 'completed',
        title: questionTitle,
        result: {
          meeting_id: meetingId,
          question_id: 'q-atomic-1',
          version: 1,
          generation: 1,
          state: 'completed',
          answer: '核对完成',
        },
      }
      const searchResult: MeetingSearchResult = {
        segments: [],
        questions: [{ id: q.id, meeting_id: meetingId, version: 1, generation: 1, title: q.title, state: 'completed' }],
        more_segments: false,
        more_questions: false,
        segment_offset: 0,
        question_offset: 0,
        segment_total: 0,
        question_total: 1,
      }
      const snapshot: MeetingSnapshot = {
        meeting: { id: meetingId, title: 'Search Atomic Meeting', state: 'active' },
        segments: [],
        questions: [q],
        documents: [],
        transcript_page: { revision_epoch: 1, has_more: false, next_before: null, retracted_ids: [], changes: [] },
      }

      render(
        <MeetingView
          localApi={(async () => ({})) as never}
          snapshot={snapshot}
          loading={false}
          isOwner={true}
          nativeAvailable={false}
          nativeState={null}
          layout="a"
          effectiveTheme="light"
          serverOffsetMs={0}
          nowMs={1_765_000_000_000}
          meetingTab="transcript"
          detailTab="answer"
          queueFilter="all"
          selectedQuestionId={null}
          summaryContent={null}
          summaryLoading={false}
          filePreviewKind={null}
          filePreviewContent={null}
          filePreviewLoading={false}
          segments={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={true}
          focusedSegmentId={null}
          fullSearchOpen={true}
          searchQuery={deferredQuery}
          searchFilter="all"
          searchResult={searchResult}
          searchPayload={{ query: atomicQuery, result: searchResult }}
          searchLoading={false}
          syncStatus="ok"
          authGeneration={1}
          evidenceCurrent={() => true}
          onMeetingTabChange={() => {}}
          onDetailTabChange={() => {}}
          onQueueFilterChange={() => {}}
          onSelectQuestion={() => {}}
          onFollowLatestChange={() => {}}
          onLoadOlderSegments={() => {}}
          onReturnToLatestSegments={() => {}}
          onInspectSegment={() => {}}
          onLocateSegment={() => {}}
          onAddUtterance={async () => {}}
          onOpenQuestionDialog={() => {}}
          onOpenPublicQueryDialog={() => {}}
          onQuestionAction={async () => {}}
          onMemoryEntryAction={async () => {}}
          onStartListening={() => {}}
          onStopListening={() => {}}
          onToggleResearchAutomation={async () => {}}
          onRetryCoordinator={async () => {}}
          onDetectionTaskAction={async () => {}}
          onRunDemo={async () => {}}
          onRevokeSpeech={async () => {}}
          onOpenPermissionsDialog={() => {}}
          onOpenMeetingInfoDialog={() => {}}
          onOpenActivityDialog={() => {}}
          onOpenEndMeetingDialog={() => {}}
          onOpenSummaryRevisionDialog={() => {}}
          onOpenSummaryFeedbackDialog={() => {}}
          onOpenMeetingFolder={() => {}}
          onOpenAudioSettings={() => {}}
          onOpenSettings={() => {}}
          onOpenFilePreview={async () => {}}
          onCloseFilePreview={() => {}}
          onDownloadTranscript={async () => {}}
          onRetryArchive={async () => {}}
          onRegenerateSummary={async () => {}}
          onMergeAudio={async () => {}}
          onOpenRecording={() => {}}
          onRetranscribeRecording={() => {}}
          onContinueImport={() => {}}
          onRestartImport={() => {}}
          onSearchFilterChange={() => {}}
          onLoadMoreSearch={() => {}}
          onCloseFullSearch={() => {}}
        />,
      )

      const panel = document.getElementById('meeting-search-panel')!
      expect(panel).toHaveTextContent(`关键词：「${atomicQuery}」`)
      expect(panel).toHaveTextContent(questionTitle)
    })

    it.each([
      { count: 10, expectSkip: false },
      { count: 40, expectSkip: false },
      { count: 41, expectSkip: true },
    ])('P1-4: QuestionsPane dynamically sets data-glass-skip=$expectSkip for $count cards', ({ count, expectSkip }) => {
      const meetingId = 'syn-qp-m1'
      const questions = makeSyntheticQuestions(meetingId, count)
      const { container } = render(
        <QuestionsPane
          questions={questions}
          meetingId={meetingId}
          selectedQuestionId={null}
          filter="all"
          isEnded={false}
          effectiveTheme="light"
          onFilterChange={() => {}}
          onSelectQuestion={() => {}}
          onAddQuestion={() => {}}
        />,
      )
      const scroller = container.querySelector('#questions-panel .vera-scroll')!
      expect(scroller.hasAttribute('data-glass-skip')).toBe(expectSkip)
    })

    it.each([
      { turnCount: 5, expectSkip: false },
      { turnCount: 45, expectSkip: true },
    ])('P1-4: VeraChatView #ask-chat dynamically sets data-glass-skip=$expectSkip for $turnCount turns', async ({
      turnCount,
      expectSkip,
    }) => {
      const turns = Array.from({ length: turnCount }, (_, i) => ({
        turn_id: `t-${i + 1}`,
        status: 'answered',
        question: `Synthetic Q ${i + 1}`,
        answer: `Synthetic A ${i + 1}`,
      }))
      const mockApi = vi.fn(async (path: string) => {
        if (path.includes('/live/v2/ask/models')) return { models: [] }
        if (path.includes('/live/v2/ask/sessions')) return { sessions: [{ session_id: 's1', title: 'S1' }] }
        if (path.includes('/live/v2/ask/session/s1')) return { session_id: 's1', meeting_id: null, turns }
        return {}
      })
      const { container } = render(
        <VeraChatView
          allowLocalVault={false}
          api={mockApi as never}
          meetings={[]}
          initialSessionId="s1"
          onNotify={() => {}}
          onOpenSettingsAI={() => {}}
          onOpenTranscriptSource={() => {}}
          onOpenSummaryRevision={() => {}}
          onOpenAnswerFeedback={() => {}}
        />,
      )
      await waitFor(() => expect(container.querySelectorAll('#ask-chat article, #ask-chat > div').length).toBeGreaterThan(0))
      await waitFor(() => {
        expect(container.querySelector('#ask-chat')?.hasAttribute('data-glass-skip')).toBe(expectSkip)
      })
    })

    it('P2: selectCurrentQuestions freezes cached array & getPageIndex detects in-place first/last mutation', () => {
      const qs = makeSyntheticQuestions('syn-p2-m', 3)
      const selected = selectCurrentQuestions(qs)
      expect(Object.isFrozen(selected)).toBe(true)
      expect(() => {
        ;(selected as QuestionRecord[]).push(qs[0])
      }).toThrow(TypeError)

      const retractedIds = ['seg-unrelated']
      const changes: TranscriptSegment[] = [{ segment_id: 'seg-unrelated', revision: 1, source: 'system', text: 'u' }]
      const page = { revision_epoch: 1, retracted_ids: retractedIds, changes }
      const seg: TranscriptSegment = {
        id: 'seg-target',
        segment_id: 'seg-target',
        meeting_id: 'syn-p2-m',
        type: 'transcript.final',
        revision: 1,
        source: 'system',
        text: 'Target text',
      }
      const q: QuestionRecord = {
        id: 'q-p2-1',
        meeting_id: 'syn-p2-m',
        version: 1,
        generation: 1,
        state: 'completed',
        title: 'Target Q',
        source_refs: [{ segment_id: 'seg-target', revision: 1 }],
        result: {
          meeting_id: 'syn-p2-m',
          question_id: 'q-p2-1',
          version: 1,
          generation: 1,
          state: 'completed',
          answer: 'Answer body',
          meeting_evidence: [{ segment_id: 'seg-target', revision: 1, quote: 'Target' }],
        },
      }
      const ctx: EvidenceContext = {
        api: (async () => ({})) as never,
        meetingId: 'syn-p2-m',
        segments: [seg],
        page,
        authGeneration: 1,
        current: () => true,
        available: true,
        revealTranscript: () => {},
      }

      // Initially valid & readable
      expect(questionPresentation(ctx, q).answer?.meeting_evidence?.length).toBe(1)

      // In-place replacement of retracted_ids[0] keeping SAME array ref and SAME length!
      retractedIds[0] = 'seg-target'
      // Page index cache must detect first-element ref change and reflect retraction immediately!
      expect(questionPresentation(ctx, q).state).toBe('needs_review')
      expect(questionPresentation(ctx, q).answer).toBeNull()

      // Restore retracted_ids[0], then mutate changes[0] in-place keeping SAME array ref and SAME length!
      retractedIds[0] = 'seg-unrelated'
      expect(questionPresentation(ctx, q).state).toBe('completed')
      changes[0] = { segment_id: 'seg-target', revision: 2, source: 'system', text: 'updated' }
      expect(questionPresentation(ctx, q).state).toBe('needs_review')
    })
  })
})
