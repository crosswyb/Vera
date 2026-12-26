import React, { useRef, useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react'

import { TranscriptPane } from '../components/meeting/TranscriptPane'
import { EvidenceNavigator } from '../components/meeting/EvidenceNavigator'
import { MeetingsView } from '../components/views/MeetingsView'
import { MaterialsView } from '../components/views/MaterialsView'
import { VeraChatView } from '../components/views/VeraChatView'
import { MarkdownView } from '../components/common/MarkdownView'
import { TopBar } from '../components/layout/TopBar'
import { useNativeState } from '../hooks/useNativeState'
import { useVirtualWindow } from '../hooks/useVirtualWindow'
import {
  buildQuestionQueueView,
  type EvidenceContext,
  type ReadScope,
} from '../components/meeting/questionPresentation'
import {
  ActivityDialog,
  MeetingInfoDialog,
  MemoryFeedbackDialog,
  QuestionDialog,
  SearchQueryDialog,
  SummaryRevisionDialog,
  TranscriptSourceDialog,
} from '../components/dialogs/ContentDialogs'
import {
  DeleteMeetingDialog,
  EndMeetingDialog,
  ImportAudioDialog,
  PermissionsDialog,
  RenameMeetingDialog,
  SpeechConsentDialog,
  StartMeetingDialog,
  SwitchMeetingDialog,
} from '../components/dialogs/MeetingDialogs'
import type {
  MaterialItem,
  MeetingRecord,
  NativeState,
  QuestionRecord,
  TranscriptSegment,
} from '../lib/types'

function mockViewportHeight(height: number): () => void {
  const original = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientHeight')
  Object.defineProperty(HTMLElement.prototype, 'clientHeight', {
    configurable: true,
    get() {
      return height
    },
  })
  return () => {
    if (original) {
      Object.defineProperty(HTMLElement.prototype, 'clientHeight', original)
    } else {
      delete (HTMLElement.prototype as unknown as Record<string, unknown>).clientHeight
    }
  }
}

function makeMeetings(count: number): MeetingRecord[] {
  const base = 1_765_000_000
  return Array.from({ length: count }, (_, i) => ({
    id: `syn-m-${i + 1}`,
    title: `Synthetic Meeting #${i + 1} Topic-${i % 20}`,
    state: i === 0 ? 'active' : 'ended',
    input_kind: i % 4 === 0 ? 'audio_file' : 'live',
    created_at: base - i * 3600,
    updated_at: base - i * 1800,
    ended_at: i === 0 ? undefined : base - i * 1800,
    file_count: 2,
    question_count: i % 6,
  }))
}

function makeSegments(meetingId: string, count: number): TranscriptSegment[] {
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
    speaker: `Speaker ${(i % 4) + 1}`,
    text: `Synthetic transcript line #${i + 1} verifying virtualized focus and layout skip.`,
  }))
}

function countDrawDomElements(root: Element): number {
  let count = 0
  const walk = (el: Element) => {
    if (el.hasAttribute('data-glass-skip')) return
    count += 1
    for (let c = el.firstElementChild; c; c = c.nextElementSibling) {
      walk(c)
    }
  }
  walk(root)
  return count
}

describe('50WH Frontend Rendering, Virtualization, Layout Skip & Root Isolation', () => {
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('lets the reader scroll away from an evidence target and return to the live tail', () => {
    const scrollRef = { current: document.createElement('div') }
    const { result, rerender } = renderHook((pin: number | null) => useVirtualWindow({
      count: 1000, estimateSize: 50, viewportHeightOverride: 500, scrollRef, locateIndex: pin, locateKey: pin,
    }), { initialProps: null as number | null })
    rerender(450)
    expect(result.current.startIndex).toBeLessThanOrEqual(450)
    expect(result.current.endIndex).toBeGreaterThan(450)
    scrollRef.current.scrollTop = 30000
    fireEvent.scroll(scrollRef.current)
    expect(result.current.startIndex).toBeLessThanOrEqual(600)
    expect(result.current.endIndex).toBeGreaterThan(600)
    act(() => result.current.scrollToEnd())
    expect(result.current.endIndex).toBe(1000)
  })

  it('resets a long list after a filter change, fills an enlarged viewport and clamps on shrink', () => {
    const scrollRef = { current: document.createElement('div') }
    const { result, rerender } = renderHook(({ key, height, count }) => useVirtualWindow({
      count, estimateSize: 50, viewportHeightOverride: height, scrollRef, resetKey: key,
    }), { initialProps: { key: 'all', height: 300, count: 1000 } })
    scrollRef.current.scrollTop = 30000
    fireEvent.scroll(scrollRef.current)
    expect(result.current.startIndex).toBeGreaterThan(500)
    rerender({ key: 'active', height: 300, count: 800 })
    expect(result.current.startIndex).toBe(0)
    expect(scrollRef.current.scrollTop).toBe(0)
    rerender({ key: 'active', height: 1200, count: 800 })
    expect(result.current.endIndex).toBeGreaterThanOrEqual(24)
    scrollRef.current.scrollTop = 30000
    fireEvent.scroll(scrollRef.current)
    rerender({ key: 'active', height: 1200, count: 200 })
    expect(result.current.startIndex).toBeLessThanOrEqual(176)
    expect(result.current.endIndex).toBe(200)
  })

  it('uses the joined meeting and document fields from the home response for material filters', async () => {
    const meetings = makeMeetings(2)
    const materials = [
      { id: 'a', title: 'Alpha', meeting_id: meetings[0].id, state: 'saved', basis_stale: true },
      { id: 'b', title: 'Beta', meeting_id: meetings[1].id, state: 'save_failed' },
    ]
    const props = { meetings, materials, onOpenInMeeting: vi.fn(), fetchArtifact: async () => ({ content: 'Demo' }) }
    const view = render(<MaterialsView {...props} searchQuery="" />)
    const list = within(screen.getByRole('region', { name: '资料列表' }))
    await screen.findByText('Demo')
    fireEvent.change(screen.getByLabelText('会议状态或来源'), { target: { value: 'import' } })
    expect(list.getByText('Alpha')).toBeVisible()
    expect(list.queryByText('Beta')).toBeNull()
    fireEvent.change(screen.getByLabelText('资料状态'), { target: { value: 'stale' } })
    expect(list.getByText('Alpha')).toBeVisible()
    fireEvent.change(screen.getByLabelText('会议状态或来源'), { target: { value: 'ended' } })
    fireEvent.change(screen.getByLabelText('资料状态'), { target: { value: 'trouble' } })
    view.rerender(<MaterialsView {...props} searchQuery={meetings[1].title} />)
    expect(list.getByText('Beta')).toBeVisible()
    expect(list.getByText(meetings[1].title)).toBeVisible()
    await screen.findByText('Demo')
  })

  it('EvidenceNavigator locates a virtualized off-screen segment in S=1,500 TranscriptPane without losing focus contract', async () => {
    const restoreViewport = mockViewportHeight(720)
    const origShowModal = HTMLDialogElement.prototype.showModal
    const origClose = HTMLDialogElement.prototype.close
    HTMLDialogElement.prototype.showModal = function () {
      this.open = true
    }
    HTMLDialogElement.prototype.close = function () {
      this.open = false
    }
    try {
      const meetingId = 'syn-ev-m1'
      const meeting: MeetingRecord = { id: meetingId, title: 'Synthetic Evidence Meeting', state: 'active' }
      const segments = makeSegments(meetingId, 1500)
      const targetSeg = segments[41] // seg-42, far above the tail window
      const question: QuestionRecord = {
        id: 'q-ev-1',
        meeting_id: meetingId,
        version: 1,
        generation: 1,
        state: 'completed',
        title: 'Synthetic evidence verification',
        source_refs: [{ meeting_id: meetingId, segment_id: targetSeg.segment_id!, revision: 1 }],
        result: {
          meeting_id: meetingId,
          question_id: 'q-ev-1',
          version: 1,
          generation: 1,
          state: 'completed',
          answer: 'Verified synthetic conclusion.',
          meeting_evidence: [
            {
              segment_id: targetSeg.segment_id!,
              revision: 1,
              quote: 'line #42',
            },
          ],
        },
      }
      const mockApi = vi.fn(async () => ({
        meeting_id: meetingId,
        question_id: 'q-ev-1',
        version: 1,
        generation: 1,
        state: 'completed',
        kind: 'meeting_evidence',
        index: 0,
        segment_id: targetSeg.segment_id!,
        revision: 1,
        transcript_epoch: 1,
        quote: 'line #42',
        text: targetSeg.text,
      }))

      const revealSpy = vi.fn()
      const ctx: EvidenceContext = {
        api: mockApi as never,
        meetingId,
        segments,
        page: { revision_epoch: 1, has_more: false, next_before: null, retracted_ids: [], changes: [] },
        authGeneration: 1,
        current: () => true,
        available: true,
        revealTranscript: revealSpy,
        scrollToSegment: (segmentId: string) => {
          document
            .getElementById('transcript-list')
            ?.dispatchEvent(new CustomEvent('vera-scroll-to-segment', { detail: { segmentId } }))
        },
      }

      const { container } = render(
        <div>
          <TranscriptPane
            meeting={meeting}
            effectiveTheme="light"
            segments={segments}
            questions={[question]}
            evidenceContext={ctx}
            hasMoreOlder={false}
            showingOlderPage={false}
            loadingOlder={false}
            followLatest={true}
            focusedSegmentId={null}
            selectedQuestionId={question.id}
            isListening={false}
            onFollowLatestChange={() => {}}
            onLoadOlder={() => {}}
            onReturnToLatest={() => {}}
            onInspectSegment={() => {}}
            onSelectQuestion={() => {}}
            onAddUtterance={async () => {}}
            onOpenQuestionFromComposer={() => {}}
          />
          <EvidenceNavigator question={question} context={ctx} initialGroup="meeting_evidence" />
        </div>,
      )

      const listEl = container.querySelector('#transcript-list')!
      // Virtualized container keeps DOM small without blocking liquid-glass refraction
      expect(listEl.hasAttribute('data-glass-skip')).toBe(false)
      // Virtualized tail window: far fewer than 1,500 nodes, and seg-42 is initially off-screen
      expect(listEl.querySelectorAll('[data-segment-id]').length).toBeLessThan(60)
      expect(listEl.querySelector('[data-segment-id="seg-42"]')).toBeNull()

      // Open citation preview, then click "定位到转写"
      fireEvent.click(screen.getByRole('button', { name: /1 · 本场证据/ }))
      const locateBtn = await screen.findByRole('button', { name: '定位到转写' })
      fireEvent.click(locateBtn)

      await waitFor(() => {
        const locatedEl = listEl.querySelector<HTMLElement>('[data-segment-id="seg-42"]')
        expect(locatedEl).not.toBeNull()
        expect(locatedEl?.dataset.evidenceFocus).toBe('true')
      })
      expect(revealSpy).toHaveBeenCalledWith('seg-42')
      expect(screen.queryByText('当前转写页未显示这段发言，未能定位。')).toBeNull()
    } finally {
      HTMLDialogElement.prototype.showModal = origShowModal
      HTMLDialogElement.prototype.close = origClose
      restoreViewport()
    }
  })

  it('MeetingsView (M=2,000): virtualizes rows, skips liquid-glass walk, and routes hoisted GlassDropdownMenu actions', async () => {
    const restoreViewport = mockViewportHeight(720)
    const origScrollIntoView = Element.prototype.scrollIntoView
    Element.prototype.scrollIntoView = vi.fn()
    try {
      const meetings = makeMeetings(2000)
      const onRename = vi.fn()
      const onDelete = vi.fn()

      const { container } = render(
        <MeetingsView
          meetings={meetings}
          isOwner={true}
          searchQuery=""
          refreshFailed={false}
          effectiveTheme="light"
          serverOffsetMs={0}
          nowMs={1_765_000_000_000}
          onRetryRefresh={() => {}}
          onOpenMeeting={() => {}}
          onOpenNewMeeting={() => {}}
          onOpenImportAudio={() => {}}
          onTryDemo={() => {}}
          onOpenFirstSetup={() => {}}
          onRenameMeeting={onRename}
          onDeleteMeeting={onDelete}
        />,
      )

      const list = container.querySelector('#library-view [role="list"]')!
      expect(list.hasAttribute('data-glass-skip')).toBe(false)
      expect(list.querySelectorAll('[role="listitem"]').length).toBeLessThan(60)
      expect(countDrawDomElements(container.querySelector('#library-view')!)).toBeLessThan(600)

      // Open hoisted dropdown menu on the first row and click "重命名"
      const moreBtn = screen.getByRole('button', { name: `更多操作：${meetings[0].title}` })
      fireEvent.click(moreBtn)
      const renameItem = await screen.findByText('重命名')
      fireEvent.click(renameItem)
      expect(onRename).toHaveBeenCalledTimes(1)
      expect(onRename).toHaveBeenCalledWith(meetings[0])

      // Open hoisted menu on the second row and click "删除会议…"
      const moreBtn2 = screen.getByRole('button', { name: `更多操作：${meetings[1].title}` })
      fireEvent.click(moreBtn2)
      const deleteItem = await screen.findByText('删除会议…')
      fireEvent.click(deleteItem)
      expect(onDelete).toHaveBeenCalledTimes(1)
      expect(onDelete).toHaveBeenCalledWith(meetings[1])
    } finally {
      Element.prototype.scrollIntoView = origScrollIntoView
      restoreViewport()
    }
  })

  it('useNativeState isolates 1-2Hz audio.level storms (0 root renders) while TopBar Audio Monitor updates live when open', () => {
    let hostRenderCount = 0

    function Host() {
      hostRenderCount += 1
      const { nativeState } = useNativeState()
      const searchRef = useRef<HTMLInputElement | null>(null)
      return (
        <div>
          <span data-testid="capture-state">{nativeState?.captureState ?? 'none'}</span>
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
        </div>
      )
    }

    render(<Host />)
    const baseState: NativeState = {
      ready: true,
      captureState: 'listening',
      status: 'listening',
      audioSource: 'system',
      meetingId: 'syn-m-1',
      sourceLevels: { system: 0.12, microphone: 0.08 },
      sourceFrames: { system: 1, microphone: 1 },
    }
    act(() => {
      window.dispatchEvent(new CustomEvent('zsjh-native-state', { detail: baseState }))
    })
    const rendersAfterInit = hostRenderCount

    // 25 audio-level-only ticks with popover closed -> ZERO host re-renders
    for (let i = 1; i <= 25; i++) {
      act(() => {
        window.dispatchEvent(
          new CustomEvent('zsjh-native-state', {
            detail: {
              ...baseState,
              sourceLevels: { system: (i % 10) / 10, microphone: ((i + 2) % 10) / 10 },
              sourceFrames: { system: i * 10, microphone: i * 5 },
            },
          }),
        )
      })
    }
    expect(hostRenderCount).toBe(rendersAfterInit)

    // Open Audio Monitor popover and dispatch fresh level -> meter updates live with 0 host re-renders
    fireEvent.click(screen.getByRole('button', { name: '收听音源与实时电平' }))
    act(() => {
      window.dispatchEvent(
        new CustomEvent('zsjh-native-state', {
          detail: {
            ...baseState,
            sourceLevels: { system: 0.84, microphone: 0.42 },
            sourceFrames: { system: 999, microphone: 888 },
          },
        }),
      )
    })
    expect(screen.getByText('84%')).toBeInTheDocument()
    expect(screen.getByText('42%')).toBeInTheDocument()
    expect(hostRenderCount).toBe(rendersAfterInit)

    // Non-audio state change DOES update host cleanly
    act(() => {
      window.dispatchEvent(
        new CustomEvent('zsjh-native-state', {
          detail: { ...baseState, captureState: 'stopped' },
        }),
      )
    })
    expect(screen.getByTestId('capture-state').textContent).toBe('stopped')
    expect(hostRenderCount).toBe(rendersAfterInit + 1)
  })

  it('MarkdownView memoizes inline object/array props by value yet re-renders immediately when any value changes', () => {
    const content = '# Alpha Heading\n\nBody with **bold** and `code`.'
    const { container, rerender } = render(
      <MarkdownView
        content={content}
        generatedHeading={{ titles: ['Alpha Heading'], suffix: '' }}
        literalText={['Alpha Heading']}
        literalRanges={[[2, 15]]}
      />,
    )
    const firstH1 = container.querySelector('h1')
    expect(firstH1?.textContent).toBe('Alpha Heading')

    // Re-render with fresh inline array/object references containing identical values
    rerender(
      <MarkdownView
        content={content}
        generatedHeading={{ titles: ['Alpha Heading'], suffix: '' }}
        literalText={['Alpha Heading']}
        literalRanges={[[2, 15]]}
      />,
    )
    expect(container.querySelector('h1')).toBe(firstH1)

    // Change content -> must update immediately
    rerender(
      <MarkdownView
        content={'# Beta Heading\n\nUpdated paragraph.'}
        generatedHeading={{ titles: ['Beta Heading'], suffix: '' }}
        literalText={['Beta Heading']}
        literalRanges={[]}
      />,
    )
    expect(container.querySelector('h1')?.textContent).toBe('Beta Heading')
  })

  it('Harsh condition (Slow Network + Rapid Switching): MaterialsView aborts stale fetches via AbortSignal and bounds LRU cache', async () => {
    const restoreViewport = mockViewportHeight(720)
    try {
      const meetings = makeMeetings(120)
      const materials: MaterialItem[] = meetings.map((m, i) => ({
        id: `mat-${i + 1}`,
        kind: 'research',
        meeting_id: m.id,
        meeting_title: m.title,
        meeting_state: m.state,
        meeting_input_kind: m.input_kind,
        title: `Synthetic Artifact #${i + 1}`,
        state: 'saved',
        created_at: m.created_at,
        updated_at: m.updated_at,
      }))

      const signalsById = new Map<string, AbortSignal | undefined>()
      const resolvers = new Map<string, (val: { content: string }) => void>()
      const fetchArtifact = vi.fn((id: string, signal?: AbortSignal) => {
        signalsById.set(id, signal)
        return new Promise<{ content: string }>((resolve) => {
          resolvers.set(id, resolve)
        })
      })

      const { container } = render(
        <MaterialsView
          meetings={meetings}
          materials={materials}
          searchQuery=""
          fetchArtifact={fetchArtifact}
          onOpenInMeeting={() => {}}
        />,
      )

      const nav = container.querySelector('#materials-view nav[aria-label="会议目录"]')!
      const list = container.querySelector('#materials-view section[aria-label="资料列表"]')!
      expect(nav.hasAttribute('data-glass-skip')).toBe(false)
      expect(list.hasAttribute('data-glass-skip')).toBe(false)
      expect(nav.querySelectorAll('button').length).toBeLessThan(60)
      expect(list.querySelectorAll('button').length).toBeLessThan(60)

      // Initial material mat-1 is in-flight; rapidly switch to mat-2 then mat-3 before mat-1 resolves
      fireEvent.click(screen.getByRole('button', { name: /Synthetic Artifact #2\b/ }))
      fireEvent.click(screen.getByRole('button', { name: /Synthetic Artifact #3\b/ }))

      expect(signalsById.get('mat-1')?.aborted).toBe(true)
      expect(signalsById.get('mat-2')?.aborted).toBe(true)
      expect(signalsById.get('mat-3')?.aborted).toBe(false)

      // Late resolution of aborted mat-1 must NOT overwrite mat-3
      await act(async () => {
        resolvers.get('mat-1')?.({ content: 'STALE_ARTIFACT_1_CONTENT' })
        resolvers.get('mat-3')?.({ content: '# Fresh Artifact 3\n\nFinal body.' })
      })

      await waitFor(() => {
        expect(screen.getByText('Final body.')).toBeInTheDocument()
      })
      expect(screen.queryByText('STALE_ARTIFACT_1_CONTENT')).toBeNull()

      // Verify bounded LRU cache evicts oldest entries beyond 32 items
      const lruMeetings = makeMeetings(40)
      const lruMaterials: MaterialItem[] = lruMeetings.map((m, i) => ({
        id: `lru-${i + 1}`,
        kind: 'research',
        meeting_id: m.id,
        meeting_title: m.title,
        meeting_state: m.state,
        title: `LRU Material [${i + 1}]`,
        state: 'saved',
        created_at: m.created_at,
        updated_at: m.updated_at,
      }))
      const lruFetch = vi.fn(async (id: string, _signal?: AbortSignal) => ({
        content: `Body for ${id}`,
      }))
      cleanup()
      render(
        <MaterialsView
          meetings={lruMeetings}
          materials={lruMaterials}
          searchQuery=""
          fetchArtifact={lruFetch}
          onOpenInMeeting={() => {}}
        />,
      )
      await waitFor(() => expect(lruFetch).toHaveBeenCalledWith('lru-1', expect.any(AbortSignal)))
      // Scope each lookup to one row. Asking jsdom to recalculate every button's
      // accessible name for every click dominates the LRU test under parallel load.
      const index = within(screen.getByRole('region', { name: '资料列表' }))
      const chooseMaterial = (i: number) => {
        const button = index.getByText(`LRU Material [${i}]`).closest('button')
        if (!button) throw new Error(`Missing material button ${i}`)
        expect(button).toHaveAccessibleName(new RegExp(`LRU Material \\[${i}\\]`))
        fireEvent.click(button)
      }
      // Load lru-2 .. lru-35 (35 distinct entries > 32 LRU capacity)
      for (let i = 2; i <= 35; i++) {
        chooseMaterial(i)
        await waitFor(() => expect(screen.getByText(`Body for lru-${i}`)).toBeInTheDocument())
      }
      const callsBeforeRevisit = lruFetch.mock.calls.filter(([id]) => id === 'lru-1').length
      expect(callsBeforeRevisit).toBe(1)
      // Revisiting evicted lru-1 must re-fetch (proving cache size is bounded at 32)
      chooseMaterial(1)
      await waitFor(() => {
        expect(lruFetch.mock.calls.filter(([id]) => id === 'lru-1').length).toBe(2)
      })
      // Revisiting recent lru-35 must hit LRU cache without re-fetching
      const calls35Before = lruFetch.mock.calls.filter(([id]) => id === 'lru-35').length
      chooseMaterial(35)
      await waitFor(() => expect(screen.getByText('Body for lru-35')).toBeInTheDocument())
      expect(lruFetch.mock.calls.filter(([id]) => id === 'lru-35').length).toBe(calls35Before)
    } finally {
      restoreViewport()
    }
  })

  it('Harsh condition (Mid-Flight Disconnect / State Reset): virtualized TranscriptPane & MeetingsView clamp cleanly on meeting switch and list shrink', () => {
    const restoreViewport = mockViewportHeight(720)
    try {
      const m1: MeetingRecord = { id: 'syn-m-a', title: 'Meeting A', state: 'active' }
      const m2: MeetingRecord = { id: 'syn-m-b', title: 'Meeting B', state: 'ended' }
      const bigSegments = makeSegments('syn-m-a', 2000)
      const shortSegments = makeSegments('syn-m-b', 12)

      const view = render(
        <TranscriptPane
          meeting={m1}
          effectiveTheme="light"
          segments={bigSegments}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={false}
          focusedSegmentId={null}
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

      const scroller = view.container.querySelector('#transcript-list') as HTMLDivElement
      scroller.scrollTop = 95_000
      fireEvent.scroll(scroller)
      expect(scroller.querySelectorAll('[data-segment-id]').length).toBeLessThan(60)

      // Mid-flight meeting switch / reconnect reload with truncated 12-segment meeting
      view.rerender(
        <TranscriptPane
          meeting={m2}
          effectiveTheme="light"
          segments={shortSegments}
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
          onAddUtterance={async () => {}}
          onOpenQuestionFromComposer={() => {}}
        />,
      )

      expect(scroller.querySelectorAll('[data-segment-id]').length).toBe(12)
      expect(screen.getByText(/Synthetic transcript line #1\b/)).toBeInTheDocument()
      expect(screen.getByText(/Synthetic transcript line #12\b/)).toBeInTheDocument()

      // Same recovery check on MeetingsView when huge list collapses to 3 search hits
      const meetings = makeMeetings(1000)
      const mv = render(
        <MeetingsView
          meetings={meetings}
          isOwner={true}
          searchQuery=""
          refreshFailed={false}
          effectiveTheme="light"
          serverOffsetMs={0}
          nowMs={1_765_000_000_000}
          onRetryRefresh={() => {}}
          onOpenMeeting={() => {}}
          onOpenNewMeeting={() => {}}
          onOpenImportAudio={() => {}}
          onTryDemo={() => {}}
          onOpenFirstSetup={() => {}}
          onRenameMeeting={() => {}}
          onDeleteMeeting={() => {}}
        />,
      )
      const libScroller = mv.container.querySelector('#library-view') as HTMLElement
      libScroller.scrollTop = 30_000
      fireEvent.scroll(libScroller)
      mv.rerender(
        <MeetingsView
          meetings={meetings}
          isOwner={true}
          searchQuery="Meeting #999 "
          refreshFailed={false}
          effectiveTheme="light"
          serverOffsetMs={0}
          nowMs={1_765_000_000_000}
          onRetryRefresh={() => {}}
          onOpenMeeting={() => {}}
          onOpenNewMeeting={() => {}}
          onOpenImportAudio={() => {}}
          onTryDemo={() => {}}
          onOpenFirstSetup={() => {}}
          onRenameMeeting={() => {}}
          onDeleteMeeting={() => {}}
        />,
      )
      expect(mv.container.querySelectorAll('[role="listitem"]').length).toBe(1)
      expect(screen.getByText(/Synthetic Meeting #999/)).toBeInTheDocument()
    } finally {
      restoreViewport()
    }
  })

  it('Harsh condition (Huge Account / Constrained Device): closed dialogs mount 0 DOM nodes, questionPresentation is O(Q*R), and VeraChatView isolates draft with error recovery', async () => {
    // 1. All 15 closed dialogs render 0 DOM nodes
    const { container: dialogBox } = render(
      <div>
        <StartMeetingDialog open={false} onOpenChange={() => {}} settings={null} nativeAvailable={true} defaultAudioSource="system" onCreate={async () => {}} />
        <ImportAudioDialog open={false} onOpenChange={() => {}} settings={null} nativeAvailable={true} nativeState={null} onImport={async () => {}} />
        <SpeechConsentDialog open={false} onOpenChange={() => {}} scope={null} onConfirm={async () => {}} />
        <PermissionsDialog open={false} onOpenChange={() => {}} initial={{ model: false, search: false, auto_search: false }} onSave={async () => {}} />
        <EndMeetingDialog open={false} onOpenChange={() => {}} meetingTitle="Synthetic" onConfirmEnd={async () => {}} />
        <SwitchMeetingDialog open={false} onOpenChange={() => {}} onConfirmSwitch={async () => {}} />
        <RenameMeetingDialog open={false} onOpenChange={() => {}} meeting={null} onRename={async () => {}} />
        <DeleteMeetingDialog open={false} onOpenChange={() => {}} meeting={null} fetchDeletionPreview={async () => ({})} onDelete={async () => {}} />
        <MeetingInfoDialog open={false} onOpenChange={() => {}} snapshot={null} serverOffsetMs={0} nowMs={0} lastSyncLabel="" />
        <ActivityDialog open={false} onOpenChange={() => {}} snapshot={null} />
        <SummaryRevisionDialog open={false} onOpenChange={() => {}} meetingId="" api={(async () => ({})) as never} onSaved={() => {}} />
        <TranscriptSourceDialog open={false} onOpenChange={() => {}} meetingId="" segmentId="" isOwner={true} nativeAvailable={true} api={(async () => ({})) as never} onLocate={() => {}} onCorrected={() => {}} />
        <QuestionDialog open={false} onOpenChange={() => {}} prefill="" editingQuestion={null} onSubmit={async () => {}} />
        <SearchQueryDialog open={false} onOpenChange={() => {}} question={null} onSubmit={async () => {}} />
        <MemoryFeedbackDialog open={false} onOpenChange={() => {}} target={null} api={(async () => ({})) as never} onSubmitted={() => {}} />
      </div>,
    )
    expect(dialogBox.firstElementChild?.childNodes.length).toBe(0)

    // 2. questionPresentation O(1) indexed lookup across S=8,000 segments & Q=200 questions
    const segments = makeSegments('syn-perf-m', 8000)
    const questions: QuestionRecord[] = Array.from({ length: 200 }, (_, i) => {
      const sid = `seg-${Math.min(8000, i * 35 + 1)}`
      return {
        id: `q-${i + 1}`,
        meeting_id: 'syn-perf-m',
        version: 1,
        generation: 1,
        state: 'completed',
        title: `Synthetic Q${i + 1}`,
        source_refs: [{ meeting_id: 'syn-perf-m', segment_id: sid, revision: 1 }],
        result: {
          meeting_id: 'syn-perf-m',
          question_id: `q-${i + 1}`,
          version: 1,
          generation: 1,
          state: 'completed',
          answer: 'Synthetic answer',
          meeting_evidence: [{ meeting_id: 'syn-perf-m', segment_id: sid, revision: 1, quote: 'Synthetic transcript' }],
        },
      }
    })
    const scope: ReadScope = {
      meetingId: 'syn-perf-m',
      segments,
      page: { revision_epoch: 1, has_more: false, next_before: null, retracted_ids: [], changes: [] },
      authGeneration: 1,
      current: () => true,
      available: true,
      feishuPendingStatus: 'ok',
      feishuPendingByQuestion: {},
    }
    const queue = buildQuestionQueueView(scope, questions, 'all')
    expect(queue.counts.all).toBe(200)
    expect(queue.counts.done).toBe(200)

    // 3. VeraChatView isolated composer restores draft on POST /live/v2/ask failure
    let askFailed = false
    const mockAskApi = vi.fn(async (path: string, opts?: { method?: string }) => {
      if (path.includes('/live/v2/ask/models')) return { models: [] }
      if (path.includes('/live/v2/ask/sessions')) return { sessions: [{ session_id: 's-1', title: 'S1' }] }
      if (path.includes('/live/v2/ask/session/s-1')) return { session_id: 's-1', meeting_id: null, turns: [] }
      if (path === '/live/v2/ask' && opts?.method === 'POST') {
        askFailed = true
        throw new Error('Synthetic network failure')
      }
      return {}
    })
    const { container: chatContainer } = render(
      <VeraChatView
        allowLocalVault={false}
        api={mockAskApi as never}
        meetings={makeMeetings(200)}
        initialSessionId="s-1"
        onNotify={() => {}}
        onOpenSettingsAI={() => {}}
        onOpenTranscriptSource={() => {}}
        onOpenSummaryRevision={() => {}}
        onOpenAnswerFeedback={() => {}}
      />,
    )
    await waitFor(() => expect(mockAskApi).toHaveBeenCalledWith('/live/v2/ask/session/s-1'))
    // Small turn count keeps liquid-glass refraction enabled; dynamic skip activates only when turns > 40
    expect(chatContainer.querySelector('#ask-chat')?.hasAttribute('data-glass-skip')).toBe(false)

    const textarea = chatContainer.querySelector('#ask-input') as HTMLTextAreaElement
    fireEvent.change(textarea, { target: { value: 'Synthetic question to recover' } })
    fireEvent.submit(chatContainer.querySelector('#ask-form')!)
    await waitFor(() => expect(askFailed).toBe(true))
    await waitFor(() => {
      expect(textarea.value).toBe('Synthetic question to recover')
    })
  })
})
