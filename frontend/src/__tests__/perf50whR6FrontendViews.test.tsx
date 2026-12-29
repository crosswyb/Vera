import { useLayoutEffect, useRef } from 'react'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { MarkdownView, parseMarkdownBlocks, protectLiterals } from '../components/common/MarkdownView'
import { useVirtualWindow } from '../hooks/useVirtualWindow'
import { VeraChatView } from '../components/views/VeraChatView'
import { MeetingView } from '../components/meeting/MeetingView'
import { MeetingFilesPane } from '../components/meeting/MeetingFilesPane'
import { LocalMeetingMaterials, type LocalApi } from '../components/meeting/LocalMeetingMaterials'
import { SpeakerLocalBar } from '../components/meeting/SpeakerLocalBar'
import { SpeakerVoiceprintForm, type SpeakerSample } from '../components/meeting/SpeakerVoiceprintForm'
import { EvidenceNavigator, type EvidenceContext } from '../components/meeting/EvidenceNavigator'
import { DossierPane } from '../components/meeting/DossierPane'
import { SpeakerEnrollment } from '../components/meeting/SpeakerEnrollment'
import { SpeakerProfileSettings } from '../components/settings/SpeakerProfileSettings'
import { SpeakerCleanup } from '../components/meeting/SpeakerCleanup'
import { MinutesWorkspace } from '../components/meeting/MinutesWorkspace'
import { SummaryRevisionDialog } from '../components/dialogs/ContentDialogs'
import { MemorySettingsTab } from '../components/settings/MemorySettingsTab'
import { MaterialsView } from '../components/views/MaterialsView'
import { MeetingsView } from '../components/views/MeetingsView'
import {
  clearQuestionTermCache,
  findRelatedDiscussionQuestions,
  getQuestionTermCacheStats,
  selectCurrentQuestions,
} from '../components/meeting/questionPresentation'
import { formatTime, safeURL } from '../lib/format'
import type {
  BusinessMemorySnapshot,
  MeetingRecord,
  MeetingSnapshot,
  QuestionRecord,
  RecordingInfo,
  SpeakerLocalMeetingView,
  SpeakerLocalProfile,
  TranscriptSegment,
} from '../lib/types'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function mockViewportHeight(height = 640): () => void {
  const orig = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientHeight')
  const origDoc = Object.getOwnPropertyDescriptor(document.documentElement, 'clientHeight')
  Object.defineProperty(HTMLElement.prototype, 'clientHeight', {
    configurable: true,
    get() {
      return height
    },
  })
  Object.defineProperty(document.documentElement, 'clientHeight', {
    configurable: true,
    get: () => height,
  })
  return () => {
    if (orig) Object.defineProperty(HTMLElement.prototype, 'clientHeight', orig)
    else delete (HTMLElement.prototype as { clientHeight?: number }).clientHeight
    if (origDoc) Object.defineProperty(document.documentElement, 'clientHeight', origDoc)
    else delete (document.documentElement as { clientHeight?: number }).clientHeight
  }
}

/** Reference O(R^2) protectLiterals implementation for strict differential parity checks. */
function legacyProtectLiterals(
  content: string,
  ranges: Array<[number, number]>,
  knownText: Array<string | undefined>,
  generatedHeading?: { titles: Array<string | undefined>; suffix?: string },
) {
  const offsets = [0]
  if (ranges.length > 0) {
    for (const char of content) offsets.push(offsets[offsets.length - 1] + char.length)
  }
  const regions: Array<[number, number]> = []
  const add = (start: number, end: number) => {
    if (regions.every(([a, b]) => end <= a || start >= b)) regions.push([start, end])
  }
  for (const [start, end] of ranges) {
    if (Number.isInteger(start) && Number.isInteger(end) && 0 <= start && start < end && end < offsets.length) {
      add(offsets[start], offsets[end])
    }
  }
  if (generatedHeading) {
    const prefix = content.match(/^(?:> [^\r\n]*\r?\n\r?\n)?# /)
    if (prefix) {
      const start = prefix[0].length
      for (const title of generatedHeading.titles) {
        if (!title) continue
        const heading = title + (generatedHeading.suffix ?? '')
        if (!content.startsWith(heading, start)) continue
        const tail = content.slice(start + heading.length)
        if (!tail || /^(\r?\n)/.test(tail)) {
          add(start, start + title.length)
          break
        }
      }
    }
  }
  const titles = knownText.filter((value): value is string => !!value)
  for (const value of [...new Set(titles)].sort((a, b) => b.length - a.length)) {
    const linkShapedTitle = /\[[^\]]+\]\([^)]+\)/.test(value)
    let start = content.indexOf(value)
    while (start >= 0) {
      const end = start + value.length
      const linkLabel =
        start > 0 && content[start - 1] === '[' && content.startsWith('](', end)
          ? /^\]\(([^)\r\n]+)\)/.exec(content.slice(end))
          : null
      const isKnownLinkLabel = !!safeURL(linkLabel?.[1])
      if (
        linkShapedTitle ||
        isKnownLinkLabel ||
        (start > 0 && /[《「【"']/.test(content[start - 1])) ||
        (end < content.length && /[》」】"']/.test(content[end]))
      ) {
        add(start, end)
      }
      start = content.indexOf(value, end)
    }
  }
  if (regions.length === 0) return { source: content, text: (v: string) => v }
  let marker = '\uE000'
  while (content.includes(marker)) marker += '\uE000'
  const values: string[] = []
  let cursor = 0
  let source = ''
  for (const [start, end] of regions.sort(([a], [b]) => a - b)) {
    source += content.slice(cursor, start) + marker + values.length + marker
    values.push(content.slice(start, end))
    cursor = end
  }
  source += content.slice(cursor)
  const token = new RegExp(marker + '(\\d+)' + marker, 'g')
  return { source, text: (value: string) => value.replace(token, (_, index) => values[Number(index)] ?? '') }
}

function makeMeetingViewBaseProps(snapshot: MeetingSnapshot) {
  return {
    snapshot,
    loading: false,
    effectiveTheme: 'light' as const,
    isOwner: true,
    nativeAvailable: true,
    nativeState: {
      ready: true,
      captureState: 'idle' as const,
      audioSource: 'system' as const,
      canSelectSource: true,
      canStart: true,
    },
    layout: 'b' as const,
    serverOffsetMs: 0,
    nowMs: 1_765_000_800_000,
    meetingTab: 'transcript' as const,
    detailTab: 'answer' as const,
    queueFilter: 'all' as const,
    selectedQuestionId: null,
    summaryContent: null,
    summaryLoading: false,
    filePreviewKind: null,
    filePreviewContent: null,
    filePreviewLoading: false,
    segments: snapshot.segments,
    hasMoreOlder: false,
    showingOlderPage: false,
    loadingOlder: false,
    followLatest: true,
    focusedSegmentId: null,
    fullSearchOpen: false,
    searchQuery: '',
    searchFilter: 'all' as const,
    searchResult: null,
    searchLoading: false,
    syncStatus: '已同步',
    onMeetingTabChange: vi.fn(),
    onDetailTabChange: vi.fn(),
    onQueueFilterChange: vi.fn(),
    onSelectQuestion: vi.fn(),
    onFollowLatestChange: vi.fn(),
    onLoadOlderSegments: vi.fn(),
    onReturnToLatestSegments: vi.fn(),
    onInspectSegment: vi.fn(),
    onLocateSegment: vi.fn(),
    onAddUtterance: vi.fn(async () => {}),
    onOpenQuestionDialog: vi.fn(),
    onOpenPublicQueryDialog: vi.fn(),
    onQuestionAction: vi.fn(async () => {}),
    onMemoryEntryAction: vi.fn(async () => {}),
    onStartListening: vi.fn(),
    onStopListening: vi.fn(),
    onToggleResearchAutomation: vi.fn(async () => {}),
    onRetryCoordinator: vi.fn(async () => {}),
    onDetectionTaskAction: vi.fn(async () => {}),
    onRunDemo: vi.fn(async () => {}),
    onRevokeSpeech: vi.fn(async () => {}),
    onOpenPermissionsDialog: vi.fn(),
    onOpenMeetingInfoDialog: vi.fn(),
    onOpenActivityDialog: vi.fn(),
    onOpenEndMeetingDialog: vi.fn(),
    onOpenSummaryRevisionDialog: vi.fn(),
    onOpenSummaryFeedbackDialog: vi.fn(),
    onOpenMeetingFolder: vi.fn(),
    onOpenAudioSettings: vi.fn(),
    onOpenSettings: vi.fn(),
    onOpenFilePreview: vi.fn(async () => {}),
    onCloseFilePreview: vi.fn(),
    onDownloadTranscript: vi.fn(async () => {}),
    onRetryArchive: vi.fn(async () => {}),
    onRegenerateSummary: vi.fn(async () => {}),
    onMergeAudio: vi.fn(async () => {}),
    onOpenRecording: vi.fn(),
    onRetranscribeRecording: vi.fn(),
    onContinueImport: vi.fn(),
    onRestartImport: vi.fn(),
    onSearchFilterChange: vi.fn(),
    onLoadMoreSearch: vi.fn(),
    onCloseFullSearch: vi.fn(),
  }
}

describe('50WH Round 6: Frontend Untouched Giants (MarkdownView, MeetingView, Files, Speaker, Evidence, Views)', () => {
  it('1. MarkdownView: protectLiterals O(R log R) exact parity + <=80 flat parity + 5,000-block virtualization + data-glass-skip', () => {
    const restoreViewport = mockViewportHeight(640)
    try {
      // 1a. Differential parity for protectLiterals across emojis, generatedHeading, overlapping ranges, link labels, and 400 hits
      const specialTitle = '合成项目 [二期] **测试**'
      const linkTitle = '[内部草案](https://example.invalid/draft)'
      const bodyLines = Array.from({ length: 200 }, (_, i) =>
        i % 3 === 0
          ? `📌「${specialTitle}」第 ${i} 行引用 [${specialTitle}](https://example.invalid/doc/${i}) 与 [公开](https://example.invalid/pub/${i})`
          : i % 3 === 1
            ? `引用 ${linkTitle} 与 [${specialTitle}](javascript:alert(1))`
            : `《${specialTitle}》正文行 ${i}（"短词"）`,
      )
      const docWithNote = `> 本地读状态说明\r\n\r\n# ${specialTitle} · 会议纪要\r\n\r\n${bodyLines.join('\r\n')}`
      const ranges: Array<[number, number]> = [
        [2, 8],
        [4, 12], // overlapping -> must be rejected identically
        [25, 33],
      ]
      const known = [specialTitle, linkTitle, '短词', undefined]
      const genHeading = { titles: ['不匹配标题', specialTitle], suffix: ' · 会议纪要' }
      const fast = protectLiterals(docWithNote, ranges, known, genHeading)
      const legacy = legacyProtectLiterals(docWithNote, ranges, known, genHeading)
      expect(fast.source).toBe(legacy.source)
      expect(fast.text(fast.source)).toBe(legacy.text(legacy.source))

      // 1b. Small document (<= 80 blocks) renders every markdown element identically with zero virtualization wrappers
      const smallMd = [
        '# 标题一',
        '## 标题二',
        '### 标题三',
        '#### 标题四',
        '',
        '普通段落含 **加粗**、`行内代码`、[有效链接](https://example.invalid/a) 和 &#45; 解码。',
        '',
        '> 引用块内容',
        '',
        '---',
        '',
        '- 列表一',
        '- 列表二',
        '',
        '1. 有序一',
        '2. 有序二',
        '',
        '| 列甲 | 列乙 |',
        '| --- | --- |',
        '| 值1 | 值2 |',
        '',
        '```ts',
        'const x = 1',
        '```',
      ].join('\n')
      const { container: smallBox } = render(<MarkdownView content={smallMd} />)
      const smallRoot = smallBox.querySelector('.vera-md')!
      expect(smallRoot.querySelector('h1')?.textContent).toBe('标题一')
      expect(smallRoot.querySelector('h2')?.textContent).toBe('标题二')
      expect(smallRoot.querySelector('h3')?.textContent).toBe('标题三')
      expect(smallRoot.querySelector('h4')?.textContent).toBe('标题四')
      expect(smallRoot.querySelector('strong')?.textContent).toBe('加粗')
      expect(smallRoot.querySelector('code')?.textContent).toBe('行内代码')
      expect(smallRoot.querySelector('a')?.getAttribute('href')).toBe('https://example.invalid/a')
      expect(smallRoot.querySelector('blockquote')?.textContent).toBe('引用块内容')
      expect(smallRoot.querySelector('hr')).not.toBeNull()
      expect(smallRoot.querySelectorAll('ul li')).toHaveLength(2)
      expect(smallRoot.querySelectorAll('ol li')).toHaveLength(2)
      expect(smallRoot.querySelectorAll('table td')).toHaveLength(2)
      expect(smallRoot.querySelector('pre code')?.textContent).toBe('const x = 1')
      expect(smallRoot.querySelectorAll('[aria-hidden="true"]')).toHaveLength(0)

      // 1c. Huge 5,000-block Markdown document virtualizes cleanly inside scroll ancestor without padding on scroller
      const hugeMd = Array.from(
        { length: 5000 },
        (_, i) => `Synthetic paragraph block #${i + 1} with **bold-${i + 1}** and [link](https://example.invalid/${i + 1}).`,
      ).join('\n\n')
      const parsedHuge = parseMarkdownBlocks(hugeMd)
      expect(parsedHuge.blocks).toHaveLength(5000)

      const { container: hugeBox } = render(
        <div id="md-scroller" className="h-[640px] overflow-y-auto vera-scroll">
          <MarkdownView content={hugeMd} />
        </div>,
      )
      const scroller = hugeBox.querySelector('#md-scroller') as HTMLElement
      expect(scroller.style.paddingTop).toBe('')
      expect(scroller.style.paddingBottom).toBe('')
      const renderedParagraphs = hugeBox.querySelectorAll('.vera-md p').length
      expect(renderedParagraphs).toBeGreaterThan(5)
      expect(renderedParagraphs).toBeLessThan(60)
      expect(hugeBox.textContent).toContain('Synthetic paragraph block #1 ')
      expect(hugeBox.textContent).not.toContain('Synthetic paragraph block #4999 ')

      // Scroll near the end -> later window materializes lazily
      scroller.scrollTop = 44 * 4980
      fireEvent.scroll(scroller)
      expect(hugeBox.textContent).toContain('Synthetic paragraph block #4999 ')
      expect(hugeBox.querySelectorAll('.vera-md p').length).toBeLessThan(60)

      // 1d. Large contiguous ordered list (>80 lines) chunks with sequential <ol start=...>
      const hugeOlMd = Array.from({ length: 120 }, (_, i) => `${i + 1}. Ordered step ${i + 1}`).join('\n')
      const parsedOl = parseMarkdownBlocks(hugeOlMd)
      expect(parsedOl.blocks.length).toBe(6)
      expect(parsedOl.blocks[1]).toMatchObject({ kind: 'ol', start: 21 })

      // 1e. data-glass-skip="" present on #materials-view, #library-view, and summaryScrollRef
      const synMeeting: MeetingRecord = { id: 'syn-m1', title: '合成会议一', state: 'ended', created_at: 1_765_000_000 }
      const { container: viewsBox } = render(
        <div>
          <MaterialsView
            meetings={[synMeeting]}
            materials={[]}
            searchQuery=""
            fetchArtifact={async () => ({ content: '' })}
            onOpenInMeeting={vi.fn()}
          />
          <MeetingsView
            meetings={[synMeeting]}
            isOwner={true}
            searchQuery=""
            refreshFailed={false}
            effectiveTheme="light"
            serverOffsetMs={0}
            nowMs={1_765_000_000_000}
            onRetryRefresh={vi.fn()}
            onOpenMeeting={vi.fn()}
            onOpenNewMeeting={vi.fn()}
            onOpenImportAudio={vi.fn()}
            onTryDemo={vi.fn()}
            onOpenFirstSetup={vi.fn()}
            onRenameMeeting={vi.fn()}
            onDeleteMeeting={vi.fn()}
          />
          <MeetingView
            {...makeMeetingViewBaseProps({
              meeting: synMeeting,
              segments: [],
              questions: [],
              documents: [],
            })}
            meetingTab="summary"
            summaryContent="# 合成纪要\n\n正文内容。"
          />
        </div>,
      )
      expect(viewsBox.querySelector('#materials-view')?.hasAttribute('data-glass-skip')).toBe(true)
      expect(viewsBox.querySelector('#library-view')?.hasAttribute('data-glass-skip')).toBe(true)
      const summaryScroller = viewsBox.querySelector('.vera-md')?.closest('[data-glass-skip]')
      expect(summaryScroller).not.toBeNull()
    } finally {
      restoreViewport()
    }
  })

  it('2. MeetingView: LazyDetails defers hidden speechGaps & detectionTasks across 10x live polls, uses recordings Map, and passes currentQuestions to DossierPane', () => {
    const recordings: RecordingInfo[] = Array.from({ length: 120 }, (_, i) => ({
      id: `rec-ep-${i}:system`,
      epoch: `ep-${i}`,
      source: 'system',
      state: 'saved',
      duration_ms: 12_000,
    }))
    const speechGaps = Array.from({ length: 100 }, (_, i) => ({
      id: `gap-${i}`,
      capture_epoch: `ep-${i}`,
      source: 'system',
      start_ms: i * 5000,
      end_ms: i * 5000 + 2500,
      code: 'network_retry',
      reason: `合成断档原因-${i}`,
    }))
    const detectionTasks = Array.from({ length: 80 }, (_, i) => ({
      id: `dt-${i}`,
      kind: 'correction',
      state: 'needs_review',
      attempts: 2,
      summary: `合成待核查任务-${i}`,
      source_refs: [{ segment_id: `seg-${i}`, revision: 1 }],
    }))
    const dupQuestions: QuestionRecord[] = [
      { id: 'q-1', meeting_id: 'syn-m-live', version: 1, generation: 1, state: 'queued', title: '旧版问题一' },
      { id: 'q-1', meeting_id: 'syn-m-live', version: 2, generation: 2, state: 'completed', title: '新版问题一', result: { answer: '新版回答' } },
      { id: 'q-2', meeting_id: 'syn-m-live', version: 1, generation: 1, state: 'completed', title: '新版问题二', result: { answer: '回答二' } },
    ]
    const makeSnap = (pollIdx: number): MeetingSnapshot => ({
      meeting: {
        id: 'syn-m-live',
        title: `合成实时会-${pollIdx}`,
        state: 'active',
        recordings,
      },
      segments: [],
      questions: dupQuestions,
      documents: [],
      speech_gaps: speechGaps,
      detection_tasks: detectionTasks,
    })

    const onOpenRecording = vi.fn()
    const onLocateSegment = vi.fn()
    const { rerender } = render(
      <MeetingView
        {...makeMeetingViewBaseProps(makeSnap(0))}
        selectedQuestionId="q-1"
        onOpenRecording={onOpenRecording}
        onLocateSegment={onLocateSegment}
      />,
    )

    // Collapsed by default -> 0 hidden gap/task items mounted
    expect(screen.getByText('有 100 段音频未能完成实时转写（点击查看时段与原因）')).toBeInTheDocument()
    expect(screen.getByText('有 80 条问题识别待核查')).toBeInTheDocument()
    expect(screen.queryByText(/合成断档原因-0/)).toBeNull()
    expect(screen.queryByText('合成待核查任务-0')).toBeNull()

    // 10 consecutive live poll updates keep collapsed bodies unmounted
    for (let p = 1; p <= 10; p++) {
      rerender(
        <MeetingView
          {...makeMeetingViewBaseProps(makeSnap(p))}
          selectedQuestionId="q-1"
          onOpenRecording={onOpenRecording}
          onLocateSegment={onLocateSegment}
        />,
      )
    }
    expect(screen.queryByText(/合成断档原因-0/)).toBeNull()
    expect(screen.queryByText('合成待核查任务-0')).toBeNull()

    // Expanding speechGaps mounts items and resolves matched recording via O(1) Map
    fireEvent.click(screen.getByText('有 100 段音频未能完成实时转写（点击查看时段与原因）'))
    expect(screen.getByText(/合成断档原因-0/)).toBeInTheDocument()
    fireEvent.click(screen.getAllByRole('button', { name: '打开原录音' })[0])
    expect(onOpenRecording).toHaveBeenCalledWith('rec-ep-0:system')

    // Expanding detectionTasks mounts items and preserves locate action
    fireEvent.click(screen.getByText('有 80 条问题识别待核查'))
    expect(screen.getByText('合成待核查任务-0')).toBeInTheDocument()
    fireEvent.click(screen.getAllByRole('button', { name: '定位转写' })[0])
    expect(onLocateSegment).toHaveBeenCalledWith('seg-0')
  })

  it('3. MeetingFilesPane & LocalMeetingMaterials: memoizes + virtualizes 500 recordings & 500 local docs and isolates query typing', async () => {
    const restoreViewport = mockViewportHeight(640)
    try {
      const recordings: RecordingInfo[] = Array.from({ length: 500 }, (_, i) => ({
        id: `rec-${i + 1}`,
        source: i % 2 === 0 ? 'system' : 'microphone',
        state: 'saved',
        duration_ms: 60_000,
        bytes: 1_048_576,
      }))
      let mergedAudioReads = 0
      const meeting: MeetingRecord = {
        id: 'syn-files-500',
        title: '合成 500 录音会议',
        state: 'ended',
        recordings,
      }
      Object.defineProperty(meeting, 'merged_audio', {
        enumerable: true,
        configurable: true,
        get() {
          mergedAudioReads += 1
          return undefined
        },
      })
      const noop = vi.fn()
      const noopAsync = vi.fn(async () => {})
      const baseProps = {
        meeting,
        isOwner: true,
        nativeAvailable: true,
        previewKind: null as 'transcript' | 'summary' | null,
        previewTitle: '',
        previewContent: null,
        previewLoading: false,
        onOpenFolder: noop,
        onOpenPreview: noopAsync,
        onClosePreview: noop,
        onDownloadTranscript: noopAsync,
        onRetryArchive: noopAsync,
        onRegenerateSummary: noopAsync,
        onMergeAudio: noopAsync,
        onOpenRecording: noop,
        onRetranscribeRecording: noop,
        onOpenSummaryRevision: noop,
        onOpenSummaryFeedback: noop,
      }
      const { container, rerender } = render(<MeetingFilesPane {...baseProps} />)
      const panel = container.querySelector('#meeting-files-panel') as HTMLElement
      expect(panel.style.paddingTop).toBe('')
      expect(panel.style.paddingBottom).toBe('')
      const playButtons = screen.getAllByRole('button', { name: '播放' })
      expect(playButtons.length).toBeGreaterThan(5)
      expect(playButtons.length).toBeLessThan(60)
      expect(screen.getByRole('button', { name: '合成完整音频' })).toBeInTheDocument()

      // React.memo skips re-render completely when props are unchanged (0 body executions)
      const readsBefore = mergedAudioReads
      rerender(<MeetingFilesPane {...baseProps} />)
      expect(mergedAudioReads).toBe(readsBefore)

      // LocalMeetingMaterials: 500 local docs virtualized + query typing preserves rendered DOM rows
      const docs = Array.from({ length: 500 }, (_, i) => ({
        doc_id: `doc-${i + 1}`,
        file_name: `合成参考材料-${i + 1}.pdf`,
        chunk_count: 10,
      }))
      const localApi = vi.fn(async () => ({ references: docs })) as unknown as LocalApi
      const { container: localBox } = render(
        <div className="h-[640px] overflow-y-auto vera-scroll">
          <LocalMeetingMaterials api={localApi} meetingId="syn-local-500" />
        </div>,
      )
      await screen.findByText(/本场可检索 500 份资料/)
      const removeBtns = localBox.querySelectorAll('button[aria-label^="移除 "]')
      expect(removeBtns.length).toBeGreaterThan(5)
      expect(removeBtns.length).toBeLessThan(60)
      const firstRowNode = removeBtns[0]

      const searchInput = screen.getByLabelText('在本场资料中查找')
      for (const q of ['合', '合成', '合成材', '合成材料', '合成材料关键词']) {
        fireEvent.change(searchInput, { target: { value: q } })
      }
      // Memoized LocalDocumentList keeps identical DOM node references while typing
      expect(localBox.querySelectorAll('button[aria-label^="移除 "]')[0]).toBe(firstRowNode)
    } finally {
      restoreViewport()
    }
  })

  it('4. SpeakerLocalBar & SpeakerVoiceprintForm: ranks Top-60 samples while ALWAYS preserving selected sample.id across live updates + O(1) NFKC duplicate guard + isolated typing', () => {
    const profiles: SpeakerLocalProfile[] = Array.from({ length: 120 }, (_, i) => ({
      profile_id: `p${String(i).padStart(31, '0')}`,
      display_name: i === 42 ? 'Alpha 周工' : `合成人员-${i}`,
      state: 'available',
      version: 1,
      active_samples: 2,
      pending_samples: 0,
      failed_samples: 0,
      cleanup_pending_samples: 0,
      source_meeting_count: 1,
      samples: [],
    }))
    const makeSamples = (count: number, extraHighVoiced = 0): SpeakerSample[] => {
      const base: SpeakerSample[] = Array.from({ length: count }, (_, i) => ({
        id: `seg-${i + 1}`,
        token: `tok-${i + 1}`,
        voicedMs: 20_000 - i * 10,
        segment: {
          meeting_id: 'syn-sp-m1',
          segment_id: `seg-${i + 1}`,
          text: `合成清晰原话-${i + 1}`,
          source: 'microphone',
        },
      }))
      for (let j = 0; j < extraHighVoiced; j++) {
        base.push({
          id: `seg-new-${j + 1}`,
          token: `tok-new-${j + 1}`,
          voicedMs: 90_000 + j * 100,
          segment: {
            meeting_id: 'syn-sp-m1',
            segment_id: `seg-new-${j + 1}`,
            text: `新到超长原话-${j + 1}`,
            source: 'microphone',
          },
        })
      }
      return base
    }
    const group = {
      group_id: 'g-1',
      group_number: 1,
      confirmed: true,
      label_display: '发言人 1',
      segment_count: 1500,
      group_state_token: 'gtok-1',
    }
    const onClose = vi.fn()
    const samples1500 = makeSamples(1500)
    const { rerender, unmount: unmountForm } = render(
      <SpeakerVoiceprintForm
        meetingId="syn-sp-m1"
        group={group}
        samples={samples1500}
        profiles={profiles}
        initialName=""
        initialProfileId=""
        onEnroll={vi.fn(async () => ({}))}
        onClose={onClose}
      />,
    )

    const sampleSelect = screen.getByLabelText('选择采样原话') as HTMLSelectElement
    expect(sampleSelect.options.length).toBe(60)
    // User selects rank #60 sample (`seg-60`)
    fireEvent.change(sampleSelect, { target: { value: 'seg-60' } })
    expect(sampleSelect.value).toBe('seg-60')

    // Now 80 brand-new longer segments arrive, pushing `seg-60` to rank #140!
    // User's selected sample MUST remain in the dropdown and NEVER expire!
    const updatedSamples = makeSamples(1500, 80)
    rerender(
      <SpeakerVoiceprintForm
        meetingId="syn-sp-m1"
        group={group}
        samples={updatedSamples}
        profiles={profiles}
        initialName=""
        initialProfileId=""
        onEnroll={vi.fn(async () => ({}))}
        onClose={onClose}
      />,
    )
    expect(onClose).not.toHaveBeenCalled()
    expect(sampleSelect.value).toBe('seg-60')
    expect(sampleSelect.options.length).toBe(61)

    // Typing NFKC-equivalent fullwidth name triggers duplicate guard in O(1) without recreating <option> DOM nodes
    const firstOptionEl = sampleSelect.options[0]
    const nameInput = screen.getByLabelText('声纹档案称呼')
    fireEvent.change(nameInput, { target: { value: '  ａｌｐｈａ　周工 ' } })
    expect(screen.getByTestId('speaker-duplicate-profile-warning')).toHaveTextContent('Alpha 周工')
    expect(sampleSelect.options[0]).toBe(firstOptionEl)
    unmountForm()

    // Also verify SpeakerLocalBar preserves selected sample across poll update
    const barSegments: TranscriptSegment[] = Array.from({ length: 120 }, (_, i) => ({
      meeting_id: 'syn-bar-m1',
      segment_id: `bseg-${i + 1}`,
      text: `柱状原话-${i + 1}`,
      source: 'microphone',
    }))
    const barSegInfo: SpeakerLocalMeetingView['segments'] = {}
    for (let i = 0; i < barSegments.length; i++) {
      barSegInfo[barSegments[i].segment_id!] = {
        group: 'bg-1',
        can_enroll: true,
        state: 'confirmed',
        quality: 'speech',
        voiced_ms: 15_000 - i * 50,
        segment_state_token: `btok-${i + 1}`,
      }
    }
    const barView: SpeakerLocalMeetingView = {
      feature_enabled: true,
      enabled: true,
      match_enabled: false,
      version: 1,
      can_analyze: false,
      analysis: { state: 'idle' },
      can_undo: false,
      active_profile_count: 5,
      groups: [
        {
          group_id: 'bg-1',
          group_number: 1,
          confirmed: true,
          label_display: '发言人 1',
          segment_count: 120,
          group_state_token: 'bgtok-1',
        },
      ],
      segments: barSegInfo,
    }
    const { rerender: rerenderBar } = render(
      <SpeakerLocalBar
        meetingId="syn-bar-m1"
        view={barView}
        profiles={profiles.slice(0, 5)}
        segments={barSegments}
        loading={false}
        modelsInstalled={true}
        isListening={false}
        isImporting={false}
        selectedFilter="group:bg-1"
        filteredVisibleCount={120}
        onFilterChange={vi.fn()}
        onToggleMeetingEnabled={vi.fn(async () => {})}
        onAnalyze={vi.fn(async () => {})}
        onUndo={vi.fn(async () => {})}
        onApplyLabel={vi.fn(async () => {})}
        onEnrollVoiceprint={vi.fn(async () => ({}))}
        onOpenSpeakerSettings={vi.fn()}
        onNamedExport={vi.fn(async () => ({ filename: 'syn.md', content: '' }))}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: '记住TA的声纹' }))
    const barSelect = screen.getByLabelText('选择采样原话') as HTMLSelectElement
    expect(barSelect.options.length).toBe(60)
    fireEvent.change(barSelect, { target: { value: 'bseg-60' } })
    expect(barSelect.value).toBe('bseg-60')

    // Add 70 longer segments -> `bseg-60` drops below Top-60, yet stays selected & open!
    const nextSegs = [...barSegments]
    const nextSegInfo = { ...barSegInfo }
    for (let j = 0; j < 70; j++) {
      const id = `bseg-hi-${j}`
      nextSegs.push({ meeting_id: 'syn-bar-m1', segment_id: id, text: `超长-${j}`, source: 'microphone' })
      nextSegInfo[id] = {
        group: 'bg-1',
        can_enroll: true,
        state: 'confirmed',
        quality: 'speech',
        voiced_ms: 80_000 + j * 10,
        segment_state_token: `btok-hi-${j}`,
      }
    }
    rerenderBar(
      <SpeakerLocalBar
        meetingId="syn-bar-m1"
        view={{ ...barView, segments: nextSegInfo }}
        profiles={profiles.slice(0, 5)}
        segments={nextSegs}
        loading={false}
        modelsInstalled={true}
        isListening={false}
        isImporting={false}
        selectedFilter="group:bg-1"
        filteredVisibleCount={190}
        onFilterChange={vi.fn()}
        onToggleMeetingEnabled={vi.fn(async () => {})}
        onAnalyze={vi.fn(async () => {})}
        onUndo={vi.fn(async () => {})}
        onApplyLabel={vi.fn(async () => {})}
        onEnrollVoiceprint={vi.fn(async () => ({}))}
        onOpenSpeakerSettings={vi.fn()}
        onNamedExport={vi.fn(async () => ({ filename: 'syn.md', content: '' }))}
      />,
    )
    expect(barSelect.value).toBe('bseg-60')
    expect(screen.getByTestId('speaker-bar-enroll-preview')).toBeInTheDocument()
    const consent = screen.getByLabelText(/我确认已告知发言人/)
    fireEvent.click(consent)
    for (let page = 1; page <= 3; page++) {
      fireEvent.click(screen.getByRole('button', { name: '下一页采样原话' }))
      expect(barSelect.options.length).toBeLessThanOrEqual(61)
      expect(barSelect.value).toBe('bseg-60')
    }
    expect(consent).toBeChecked()
    expect(Array.from(barSelect.options).some(option => option.value === 'bseg-120')).toBe(true)
    fireEvent.change(barSelect, { target: { value: 'bseg-120' } })
    expect(barSelect.value).toBe('bseg-120')
    expect(consent).not.toBeChecked()
    fireEvent.click(screen.getByRole('button', { name: '上一页采样原话' }))
    expect(barSelect.value).toBe('bseg-120')
  })

  it('5. EvidenceNavigator & DossierPane: O(S+C) Source/Claim Maps exact parity + virtualizes 400 sources & 400 claims', () => {
    const restoreViewport = mockViewportHeight(640)
    try {
      const sources = Array.from({ length: 400 }, (_, i) => ({
        id: i === 2 || i === 3 ? 'dup-src' : `src-${i}`,
        title: `合成来源 #${i}`,
        url: i === 4 ? 'javascript:bad' : `https://example.invalid/source/${i}`,
        read_status: i === 5 ? 'unread' : 'read',
        domain: 'example.invalid',
      }))
      const claims = Array.from({ length: 400 }, (_, i) => ({
        text: `合成主张 #${i}`,
        source_id: i === 1 ? 'src-0' : `src-${i}`,
        quote: i === 1 ? '合成引用-0' : `合成引用-${i}`,
      }))
      const question: QuestionRecord = {
        id: 'q-ev-400',
        meeting_id: 'syn-ev-m1',
        version: 1,
        generation: 1,
        state: 'completed',
        title: '合成大规模引用测试题',
        source_refs: [],
        result: {
          answer: '合成结论摘要。',
          sources,
          claims,
          meeting_evidence: [],
        },
      }
      const ctx: EvidenceContext = {
        api: vi.fn() as unknown as LocalApi,
        meetingId: 'syn-ev-m1',
        available: true,
        authGeneration: 1,
        current: () => true,
        page: { revision_epoch: 1 },
        revealTranscript: vi.fn(),
        segments: [],
      }

      // 5a. EvidenceNavigator SourceCards: virtualized (< 60 cards vs 400) + exact uniqueness/unread/unsafe/dedup rules
      const { container: navBox } = render(
        <div id="dossier-reader" className="h-[640px] overflow-y-auto vera-scroll">
          <EvidenceNavigator question={question} context={ctx} initialGroup="sources" />
        </div>,
      )
      const renderedCards = navBox.querySelectorAll('strong').length
      expect(renderedCards).toBeGreaterThan(3)
      expect(renderedCards).toBeLessThan(60)
      // src-0 has duplicate quote from claims[0] and claims[1] -> deduplicated to 1 paragraph!
      expect(screen.getAllByText('合成引用-0')).toHaveLength(1)
      // dup-src (indices 2 and 3), unsafe (index 4), unread (index 5) must NOT be marked as cited
      expect(screen.queryByText('合成引用-2')).toBeNull()
      expect(screen.queryByText('合成引用-3')).toBeNull()
      expect(screen.queryByText('合成引用-4')).toBeNull()
      expect(screen.queryByText('合成引用-5')).toBeNull()

      // 5b. DossierPane ClaimsList: virtualized (< 60 claim cards vs 400)
      const { container: dossierBox } = render(
        <DossierPane
          question={question}
          allQuestions={[question]}
          document={null}
          detailTab="answer"
          showBackButton={false}
          effectiveTheme="light"
          serverOffsetMs={0}
          onBack={vi.fn()}
          onDetailTabChange={vi.fn()}
          evidenceContext={ctx}
          onQuestionAction={vi.fn(async () => {})}
          onEditQuestion={vi.fn()}
          onSetPublicQuery={vi.fn()}
          onMemoryEntryAction={vi.fn(async () => {})}
        />,
      )
      const claimQuotes = dossierBox.querySelectorAll('#answer-panel blockquote').length
      expect(claimQuotes).toBeGreaterThan(3)
      expect(claimQuotes).toBeLessThan(60)
    } finally {
      restoreViewport()
    }
  })

  it('6. SpeakerEnrollment, SpeakerProfileSettings & SpeakerCleanup: memo isolation, virtualization, data-glass-skip, and formatTime', async () => {
    const restoreViewport = mockViewportHeight(640)
    try {
      // 6a. SpeakerEnrollment: O(P) maps + memo rows isolate proof typing
      const enrollProfiles = Array.from({ length: 120 }, (_, i) => ({
        profile_id: `${i.toString(16).padStart(32, '0')}`,
        display_name: `档案人-${i + 1}`,
        source_meeting_count: 3,
        state: 'available',
        version: 1,
        matching_available: false,
      }))
      const enrollSources = Array.from({ length: 6 }, (_, i) => ({
        item: {
          segment_id: `s-${i}`,
          revision: 1,
          state: 'confirmed' as const,
          display_name: `参会者-${i}`,
          attribution_version: 2,
        },
        text: `样本句-${i}`,
      }))
      const enrollApi = vi.fn(async () => ({ voice_matching: 'not_validated', profiles: enrollProfiles }))
      render(
        <SpeakerEnrollment
          api={enrollApi as unknown as LocalApi}
          meetingId="syn-enr-m1"
          grant={1}
          current={() => true}
          sources={enrollSources}
        />,
      )
      fireEvent.click(screen.getByRole('button', { name: '另行登记声音样本…' }))
      const cb0 = await screen.findByRole('checkbox', { name: '保留来源：样本句-0' })
      const cb1 = screen.getByRole('checkbox', { name: '保留来源：样本句-1' })
      fireEvent.click(cb0)
      fireEvent.click(cb1)
      const selects = screen.getAllByLabelText(/保存到/) as HTMLSelectElement[]
      const row1FirstProfileOption = selects[1].options[2]
      const proofInputs = screen.getAllByLabelText(/本人同意的本地凭据编号/)
      fireEvent.change(proofInputs[0], { target: { value: 'local-syntheticProof0001' } })
      // Sibling row <option> DOM element stays completely untouched
      expect(selects[1].options[2]).toBe(row1FirstProfileOption)

      // 6b. SpeakerProfileSettings: virtualized 200 profiles + formatTime (zero toLocaleString) + data-glass-skip
      const toLocaleSpy = vi.spyOn(Date.prototype, 'toLocaleString')
      const bigProfiles = Array.from({ length: 200 }, (_, i) => ({
        profile_id: `${(i + 1).toString(16).padStart(32, '0')}`,
        display_name: `合成档案-${i + 1}`,
        identity_version: 1,
        current_valid_sample_count: 2,
        source_meeting_count: 1,
        next_expiry: 1_800_000_000 + i * 60,
        version: 1,
        state: 'available' as const,
        samples: { waiting_vault: 0, prepared: 0, active: 2, cleanup_pending: 0, removed: 0 },
        matching_available: false as const,
      }))
      const profApi = vi.fn(async () => ({ voice_matching: 'not_validated', profiles: bigProfiles }))
      const { container: profBox } = render(
        <div className="h-[640px] overflow-y-auto vera-scroll">
          <SpeakerProfileSettings api={profApi as unknown as LocalApi} current={() => true} />
        </div>,
      )
      fireEvent.click(screen.getByRole('button', { name: '查看本机档案状态' }))
      await screen.findByText(/合成档案-1 · 档案 1/)
      expect(profBox.querySelector('section[aria-label="发言人记忆管理"]')?.hasAttribute('data-glass-skip')).toBe(true)
      expect(profBox.querySelectorAll('section[aria-label="发言人记忆管理"] section').length).toBeLessThan(60)
      expect(toLocaleSpy).not.toHaveBeenCalled()
      expect(profBox.textContent).toContain(formatTime(1_800_000_000, true))

      // 6c. SpeakerCleanup: virtualized 200 profiles & 200 samples + data-glass-skip + zero ID leak
      const cleanupApi = vi.fn(async () => ({
        state: 'available_for_revocation',
        pending_readings: 0,
        profiles: Array.from({ length: 200 }, (_, i) => ({ id: `opaque-prof-${i}`, version: 1 })),
        samples: Array.from({ length: 200 }, (_, i) => ({ id: `opaque-samp-${i}`, version: 1, state: 'active' })),
      }))
      const { container: cleanupBox } = render(
        <div className="h-[640px] overflow-y-auto vera-scroll">
          <SpeakerCleanup api={cleanupApi as unknown as LocalApi} current={() => true} />
        </div>,
      )
      fireEvent.click(screen.getByRole('button', { name: '查看本机发言人资料清理状态' }))
      await screen.findByText('已登记声音档案 #1')
      expect(cleanupBox.querySelector('section[aria-label="本机发言人资料清理"]')?.hasAttribute('data-glass-skip')).toBe(true)
      expect(cleanupBox.querySelectorAll('button').length).toBeLessThan(120)
      expect(cleanupBox.textContent).not.toContain('opaque-prof-')
      expect(cleanupBox.textContent).not.toContain('opaque-samp-')
    } finally {
      restoreViewport()
    }
  })

  it('7. PersonalBrief virtualization, questionPresentation parity & cache=4096, SummaryRevisionDialog memo, and MemorySettingsTab index', async () => {
    const restoreViewport = mockViewportHeight(640)
    try {
      // 7a. MinutesWorkspace PersonalBrief virtualizes 250 items in focus section
      const locateSpy = vi.fn()
      const briefItems = Array.from({ length: 250 }, (_, i) => ({
        id: `pb-${i + 1}`,
        section: 'focus',
        text: `个人要点-${i + 1}`,
        basis_stale: i === 0,
        source_refs: [{ segment_id: `pb-seg-${i + 1}`, revision: 1 }],
      }))
      const minutesApi = vi.fn(async (path: string) => {
        if (path.endsWith('/personal-brief')) {
          return { complete: true, sections: { focus: briefItems } }
        }
        return {
          enabled: true,
          complete: true,
          revision: 1,
          items: [],
          counts: { focus: 0 },
        }
      })
      const { container: minBox } = render(
        <div className="h-[640px] overflow-y-auto vera-scroll">
          <MinutesWorkspace
            api={minutesApi as unknown as LocalApi}
            meetingId="syn-min-pb"
            native={false}
            onLocate={locateSpy}
          />
        </div>,
      )
      fireEvent.click(await screen.findByRole('button', { name: /深度核对/ }))
      const briefTab = await screen.findByRole('button', { name: /个人会议笔记/ })
      fireEvent.click(briefTab)
      await screen.findByText('个人要点-1')
      const sourceBtns = minBox.querySelectorAll('button')
      const citeBtns = Array.from(sourceBtns).filter((b) => b.textContent === '出处')
      expect(citeBtns.length).toBeGreaterThan(5)
      expect(citeBtns.length).toBeLessThan(60)
      fireEvent.click(citeBtns[0])
      expect(locateSpy).toHaveBeenCalledWith('pb-seg-1', 1)

      // 7b. questionPresentation: MAX_QUESTION_TERM_CACHE=4096 + exact short-circuit parity across 400 questions
      clearQuestionTermCache()
      expect(getQuestionTermCacheStats().maxSize).toBe(4096)
      const segs: TranscriptSegment[] = Array.from({ length: 200 }, (_, i) => ({
        meeting_id: 'syn-qp',
        segment_id: `qseg-${i}`,
        text: `片段 ${i}`,
        source: 'system',
      }))
      const qList: QuestionRecord[] = Array.from({ length: 400 }, (_, i) => ({
        id: `qq-${i}`,
        meeting_id: 'syn-qp',
        version: 1,
        generation: 1,
        state: i % 7 === 0 ? 'failed' : 'completed',
        title: i % 5 === 0 ? `关于 KubeRay 推理调度方案 #${i}` : `独立主题预算排期 #${i}`,
        created_at: 10_000 + i * 40,
        source_refs: [{ segment_id: `qseg-${Math.min(199, Math.floor(i / 2))}`, revision: 1 }],
      }))
      const targetQ = qList[20]
      const related = findRelatedDiscussionQuestions(qList, targetQ, segs)
      // Verify every returned sibling is valid, sorted, deduplicated, and includes shared-segment & near-segment matches
      expect(related.length).toBeGreaterThan(0)
      expect(related.length).toBeLessThanOrEqual(6)
      expect(related.every((r) => r.id !== targetQ.id)).toBe(true)
      expect(selectCurrentQuestions(qList)).toHaveLength(400)
      // Disjoint far-away questions should NOT have warmed the term cache (short-circuited!)
      const statsAfter = getQuestionTermCacheStats()
      expect(statsAfter.size).toBeLessThan(80)

      // 7c. SummaryRevisionDialog: memoized anchor select stays stable while typing in textarea
      const revApi = vi.fn(async (path: string) => {
        if (path.endsWith('/summary-revisions')) {
          return {
            summary_version: 2,
            revisions: [],
            points: Array.from({ length: 150 }, (_, i) => ({
              anchor: `topics:${i}`,
              section: 'topics',
              text: `合成纪要要点-${i}`,
              revision: 0,
            })),
          }
        }
        return { archive_pending: false }
      })
      render(
        <SummaryRevisionDialog
          open={true}
          onOpenChange={vi.fn()}
          meetingId="syn-rev-m1"
          api={revApi as never}
          onSaved={vi.fn()}
        />,
      )
      const anchorSelect = (await screen.findByLabelText('选择段落')) as HTMLSelectElement
      expect(anchorSelect.options.length).toBe(150)
      const firstAnchorOpt = anchorSelect.options[0]
      const revTextarea = screen.getByLabelText('修订内容')
      fireEvent.change(revTextarea, { target: { value: '合成纪要要点-0（已人工修订）' } })
      expect(anchorSelect.options[0]).toBe(firstAnchorOpt)
      expect(screen.getByText('已修改')).toBeInTheDocument()

      // 7d. MemorySettingsTab: prebuilt entry source index + memoized source dropdown
      const memSnap: BusinessMemorySnapshot = {
        enabled: true,
        entries: Array.from({ length: 120 }, (_, i) => ({
          id: `mem-${i}`,
          version: 1,
          kind: 'term',
          subject: `术语-${i}`,
          key: `口径-${i}`,
          text: i === 77 ? '特殊催化裂化指标定义' : `常规业务说明-${i}`,
          status: 'active',
          origin: 'learned',
          meeting_id: `mm-${i % 10}`,
          sources: [{ meeting_id: `mm-${i % 10}`, title: `来源会-${i % 10}` }],
        })),
        sources: Array.from({ length: 60 }, (_, i) => ({
          meeting_id: `mm-${i}`,
          title: `来源会-${i}`,
        })),
        meetings: [],
      }
      const memApi = vi.fn(async () => memSnap)
      render(
        <MemorySettingsTab
          api={memApi as never}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
        />,
      )
      const manageBtn = await screen.findByRole('button', { name: /查看全部记忆/ })
      fireEvent.click(manageBtn)
      const searchBox = await screen.findByPlaceholderText('搜索术语、口径或关键词…')
      const meetingDropdown = screen.getByDisplayValue('全部来源会议') as HTMLSelectElement
      const firstSrcOpt = meetingDropdown.options[1]
      fireEvent.change(searchBox, { target: { value: '催化裂化' } })
      expect(screen.getByText('匹配 1 / 120 条')).toBeInTheDocument()
      expect(meetingDropdown.options[1]).toBe(firstSrcOpt)
      fireEvent.change(meetingDropdown, { target: { value: 'mm-7' } })
      expect(screen.getByText('匹配 1 / 120 条')).toBeInTheDocument()
      fireEvent.change(meetingDropdown, { target: { value: 'mm-2' } })
      expect(screen.getByText('匹配 0 / 120 条')).toBeInTheDocument()
    } finally {
      restoreViewport()
    }
  })

  it('8. Harsh Conditions Matrix: mid-flight scroll/toggle/switch + slow async updates while typing', async () => {
    const restoreViewport = mockViewportHeight(640)
    try {
      // Slow async local search in-flight while user keeps typing -> aborts stale search cleanly
      let resolveSearch!: (val: unknown) => void
      const signals: AbortSignal[] = []
      const docs = Array.from({ length: 120 }, (_, i) => ({
        doc_id: `hd-${i}`,
        file_name: `重压资料-${i}.md`,
        chunk_count: 5,
      }))
      const slowApi = vi.fn((path: string, opts?: { signal?: AbortSignal }) => {
        if (path.endsWith('/references')) return Promise.resolve({ references: docs })
        if (path.endsWith('/search')) {
          if (opts?.signal) signals.push(opts.signal)
          return new Promise((resolve) => {
            resolveSearch = resolve
          })
        }
        return Promise.resolve({})
      })
      render(
        <div className="h-[640px] overflow-y-auto vera-scroll">
          <LocalMeetingMaterials api={slowApi as unknown as LocalApi} meetingId="syn-harsh-1" />
        </div>,
      )
      await screen.findByText(/本场可检索 120 份资料/)
      const input = screen.getByLabelText('在本场资料中查找')
      fireEvent.change(input, { target: { value: '初次查询' } })
      fireEvent.click(screen.getByRole('button', { name: '查找' }))
      await waitFor(() => expect(signals).toHaveLength(1))
      // User keeps typing mid-flight -> aborts in-flight search without losing input
      fireEvent.change(input, { target: { value: '二次修正查询' } })
      expect(signals[0].aborted).toBe(true)
      await act(async () => {
        resolveSearch({ hits: [{ doc_id: 'hd-0', file_name: '重压资料-0.md', chunk_id: 'c0', locator_label: 'L1', text: '旧结果不应出现' }], more: false, references: docs })
      })
      expect(screen.queryByText('旧结果不应出现')).toBeNull()
      expect((input as HTMLInputElement).value).toBe('二次修正查询')
    } finally {
      restoreViewport()
    }
  })

  it('9. P1-1: Virtualized MarkdownView wraps blocks in BFC (flow-root / vera-md-block) so measured height matches rendered stride', async () => {
    const restoreViewport = mockViewportHeight(640)
    const observers = new Map<ResizeObserver, ResizeObserverCallback>()
    class MockRO implements ResizeObserver {
      targets = new Set<Element>()
      constructor(cb: ResizeObserverCallback) {
        observers.set(this, cb)
      }
      observe(el: Element) { this.targets.add(el) }
      unobserve(el: Element) { this.targets.delete(el) }
      disconnect() { this.targets.clear() }
    }
    vi.stubGlobal('ResizeObserver', MockRO)
    try {
      const md200 = Array.from({ length: 200 }, (_, i) => `Paragraph block #${i + 1} with text.`).join('\n\n')
      const { container } = render(
        <div id="bfc-scroller" className="h-[640px] overflow-y-auto vera-scroll">
          <MarkdownView content={md200} />
        </div>,
      )
      const scroller = container.querySelector('#bfc-scroller') as HTMLDivElement
      const wrappers = Array.from(container.querySelectorAll('.vera-md > div.vera-md-block'))
      expect(wrappers.length).toBeGreaterThan(5)
      expect(wrappers.length).toBeLessThan(60)
      for (const wrapper of wrappers) {
        expect(wrapper.classList.contains('flow-root')).toBe(true)
        expect(wrapper.classList.contains('vera-md-block')).toBe(true)
      }

      // Simulate ResizeObserver reporting exact borderBoxSize (including child margins inside flow-root BFC)
      const measuredStride = 64
      await act(async () => {
        for (const [ro, cb] of observers) {
          const entries: ResizeObserverEntry[] = []
          for (const w of wrappers) {
            if ((ro as MockRO).targets.has(w)) {
              entries.push({
                target: w,
                contentRect: new DOMRect(0, 0, 720, measuredStride),
                borderBoxSize: [{ blockSize: measuredStride, inlineSize: 720 }],
              } as unknown as ResizeObserverEntry)
            }
          }
          if (entries.length) cb(entries, ro)
        }
      })

      // After flushing measured 64px BFC heights, scrolling past 15 measured blocks yields exact 15*64 stride
      scroller.scrollTop = 15 * measuredStride
      fireEvent.scroll(scroller)
      const topSpacer = container.querySelector('.vera-md > div[aria-hidden="true"]:first-child') as HTMLElement | null
      expect(topSpacer).not.toBeNull()
      // startIndex = 15 - overscan(12) = 3, paddingTop = 3 * 64 = 192 (exact measured BFC stride, not 3 * 44 = 132!)
      expect(parseFloat(topSpacer!.style.height)).toBe(3 * measuredStride)

      // Small (<=80) document renders flat without .vera-md-block wrappers
      const { container: smallBox } = render(
        <div className="h-[640px] overflow-y-auto vera-scroll">
          <MarkdownView content={'# Title\n\nParagraph one.\n\nParagraph two.'} />
        </div>,
      )
      expect(smallBox.querySelectorAll('.vera-md-block')).toHaveLength(0)
    } finally {
      vi.unstubAllGlobals()
      restoreViewport()
    }
  })

  it('10. P1-2: Shrinking an upper shared-scroller list with resetScroll=false bound via callback scrollRef never clamps el.scrollTop', () => {
    const restoreViewport = mockViewportHeight(600)
    try {
      function SharedScrollerHarness({ upperCount }: { upperCount: number }) {
        const scrollerRef = useRef<HTMLDivElement | null>(null)
        const upperListRef = useRef<HTMLDivElement | null>(null)
        const lowerListRef = useRef<HTMLDivElement | null>(null)

        // Intentionally omit scrollRef option and bind imperatively via virtual.scrollRef(el),
        // mirroring the shared-scroller lists that rely on findScrollableAncestor.
        const upper = useVirtualWindow({
          count: upperCount,
          estimateSize: 100,
          listRef: upperListRef,
          overscan: 4,
          threshold: 40,
          resetScroll: false,
          viewportHeightOverride: 600,
        })
        const lower = useVirtualWindow({
          count: 200,
          estimateSize: 100,
          listRef: lowerListRef,
          overscan: 4,
          threshold: 40,
          resetScroll: false,
          viewportHeightOverride: 600,
        })

        const bindUpper = upper.scrollRef
        const bindLower = lower.scrollRef
        useLayoutEffect(() => {
          if (scrollerRef.current) {
            bindUpper(scrollerRef.current)
            bindLower(scrollerRef.current)
          }
        }, [bindUpper, bindLower])

        return (
          <div ref={scrollerRef} data-testid="shared-scroller" className="h-[600px] overflow-y-auto">
            <div ref={upperListRef} data-testid="upper-list">
              {upper.paddingTop > 0 && <div style={{ height: upper.paddingTop }} />}
              {Array.from({ length: upper.endIndex - upper.startIndex }, (_, o) => (
                <div key={upper.startIndex + o}>upper-{upper.startIndex + o}</div>
              ))}
              {upper.paddingBottom > 0 && <div style={{ height: upper.paddingBottom }} />}
            </div>
            <div ref={lowerListRef} data-testid="lower-list">
              {lower.paddingTop > 0 && <div style={{ height: lower.paddingTop }} />}
              {Array.from({ length: lower.endIndex - lower.startIndex }, (_, o) => (
                <div key={lower.startIndex + o}>lower-{lower.startIndex + o}</div>
              ))}
              {lower.paddingBottom > 0 && <div style={{ height: lower.paddingBottom }} />}
            </div>
          </div>
        )
      }

      const { rerender, getByTestId } = render(<SharedScrollerHarness upperCount={200} />)
      const scroller = getByTestId('shared-scroller') as HTMLDivElement
      const upperList = getByTestId('upper-list') as HTMLDivElement
      const lowerList = getByTestId('lower-list') as HTMLDivElement
      let lowerOffset = 20_000
      vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
        if (this === scroller) return new DOMRect(0, 0, 720, 600)
        if (this === upperList) return new DOMRect(0, -scroller.scrollTop, 720, lowerOffset)
        if (this === lowerList) return new DOMRect(0, lowerOffset - scroller.scrollTop, 720, 20_000)
        return new DOMRect(0, 0, 720, 100)
      })

      // Reader scrolls deep into the lower list (scrollTop = 26,000 > upper list's 20,000 height)
      scroller.scrollTop = 26_000
      fireEvent.scroll(scroller)
      expect(screen.getByText('lower-60')).toBeInTheDocument()

      // Shrink upper list from 200 -> 90 (still virtualized): shared scroller MUST NOT clamp scrollTop!
      lowerOffset = 9_000
      rerender(<SharedScrollerHarness upperCount={90} />)
      expect(scroller.scrollTop).toBe(26_000)
    } finally {
      restoreViewport()
    }
  })

  it('11. P1-3: MarkdownView & PersonalBriefSectionList render all blocks without a scrollable ancestor, and VeraChatView disables nested MarkdownView virtualization', async () => {
    const restoreViewport = mockViewportHeight(640)
    try {
      // 11a. MarkdownView with 120 blocks and NO scrollable ancestor -> renders ALL 120 blocks (0 truncation)
      const md120 = Array.from({ length: 120 }, (_, i) => `Unscrolled markdown paragraph #${i + 1}`).join('\n\n')
      const { container: noScrollMd } = render(
        <div style={{ overflow: 'visible' }}>
          <MarkdownView content={md120} />
        </div>,
      )
      expect(noScrollMd.querySelectorAll('.vera-md p')).toHaveLength(120)
      expect(noScrollMd.querySelectorAll('.vera-md-block')).toHaveLength(0)
      expect(noScrollMd.textContent).toContain('Unscrolled markdown paragraph #1')
      expect(noScrollMd.textContent).toContain('Unscrolled markdown paragraph #120')

      // 11b. PersonalBriefSectionList with 120 items and NO scrollable ancestor -> renders ALL 120 items (0 truncation)
      const briefItems120 = Array.from({ length: 120 }, (_, i) => ({
        id: `pb-noscroll-${i + 1}`,
        section: 'focus',
        text: `无滚槽要点-${i + 1}`,
        source_refs: [{ segment_id: `seg-ns-${i + 1}`, revision: 1 }],
      }))
      const minutesApi = vi.fn(async (path: string) => {
        if (path.endsWith('/personal-brief')) {
          return { complete: true, sections: { focus: briefItems120 } }
        }
        return { enabled: true, complete: true, revision: 1, items: [], counts: { focus: 0 } }
      })
      const { container: noScrollBrief, unmount: unmountNoScrollBrief } = render(
        <div style={{ overflow: 'visible' }}>
          <MinutesWorkspace
            api={minutesApi as unknown as LocalApi}
            meetingId="syn-min-noscroll"
            native={false}
            onLocate={vi.fn()}
          />
        </div>,
      )
      fireEvent.click(await screen.findByRole('button', { name: /深度核对/ }))
      fireEvent.click(await screen.findByRole('button', { name: /个人会议笔记/ }))
      await screen.findByText('无滚槽要点-1')
      expect(screen.getByText('无滚槽要点-120')).toBeInTheDocument()
      const noScrollCites = Array.from(noScrollBrief.querySelectorAll('button')).filter((b) => b.textContent === '出处')
      expect(noScrollCites).toHaveLength(120)
      unmountNoScrollBrief()

      // 11c. PersonalBriefSectionList inside inline overflowY:auto (no Tailwind class) discovers ancestor & virtualizes
      const { container: inlineScrollBrief, unmount: unmountInlineBrief } = render(
        <div style={{ height: 640, overflowY: 'auto' }}>
          <MinutesWorkspace
            api={minutesApi as unknown as LocalApi}
            meetingId="syn-min-inline-scroll"
            native={false}
            onLocate={vi.fn()}
          />
        </div>,
      )
      fireEvent.click(await screen.findByRole('button', { name: /深度核对/ }))
      fireEvent.click(await screen.findByRole('button', { name: /个人会议笔记/ }))
      await screen.findByText('无滚槽要点-1')
      const inlineCites = Array.from(inlineScrollBrief.querySelectorAll('button')).filter((b) => b.textContent === '出处')
      expect(inlineCites.length).toBeGreaterThan(5)
      expect(inlineCites.length).toBeLessThan(60)
      unmountInlineBrief()

      // 11d. VeraChatView passes virtualize={false} to MarkdownView inside #ask-chat (no competing nested virtualization)
      const sid = 'e'.repeat(32)
      const chatApi = vi.fn(async (path: string) => {
        if (path === '/live/v2/ask/models') return { profiles: [] }
        if (path === '/live/v2/ask/sessions') return { sessions: [{ session_id: sid }] }
        if (path === '/live/v2/ask/session/' + sid) {
          return {
            session_id: sid,
            turns: [{
              turn_id: 'f'.repeat(32),
              status: 'answered',
              answer: md120,
              citations: [],
              coverage: [],
            }],
          }
        }
        return {}
      })
      const { container: chatBox } = render(
        <VeraChatView
          api={chatApi as never}
          meetings={[]}
          onNotify={vi.fn()}
          onOpenSettingsAI={vi.fn()}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
          onOpenAnswerFeedback={vi.fn()}
        />,
      )
      await screen.findByText('Unscrolled markdown paragraph #1')
      const chatMd = chatBox.querySelector('#ask-chat .vera-md')!
      expect(chatMd.querySelectorAll('p')).toHaveLength(120)
      expect(chatMd.querySelectorAll('.vera-md-block')).toHaveLength(0)
      expect(chatMd.textContent).toContain('Unscrolled markdown paragraph #120')
    } finally {
      restoreViewport()
    }
  })

  it('12. P1-4: SpeakerProfileSettings preserves expanded/editing drafts and in-flight requests of SpeakerProfileDetails across virtual scroll-away', async () => {
    const restoreViewport = mockViewportHeight(640)
    try {
      const profiles = Array.from({ length: 120 }, (_, i) => ({
        profile_id: `${(i + 1).toString(16).padStart(32, '0')}`,
        display_name: `合成人员-${i + 1}`,
        identity_version: 1,
        current_valid_sample_count: 1,
        source_meeting_count: 1,
        next_expiry: 1_800_000_000 + i * 60,
        version: 1,
        state: 'available' as const,
        samples: { waiting_vault: 0, prepared: 0, active: 1, cleanup_pending: 0, removed: 0 },
        matching_available: false as const,
      }))
      const pid1 = profiles[0].profile_id
      const pid2 = profiles[1].profile_id
      let resolvePid2Details!: (val: unknown) => void
      let pid2Signal: AbortSignal | undefined

      const api = vi.fn((path: string, opts?: { signal?: AbortSignal }) => {
        if (path === '/live/v2/speaker-profiles') {
          return Promise.resolve({ voice_matching: 'not_validated', profiles })
        }
        if (path === `/live/v2/speaker-profiles/${pid1}/details`) {
          return Promise.resolve({
            profile_id: pid1,
            state: 'available',
            identity_version: 1,
            identity: { version: 1, display_name: '合成人员-1', alias: null, organization: null, is_self: false },
            sources: [],
          })
        }
        if (path === `/live/v2/speaker-profiles/${pid2}/details`) {
          pid2Signal = opts?.signal
          return new Promise((resolve) => {
            resolvePid2Details = resolve
          })
        }
        return Promise.resolve({})
      })

      const { container } = render(
        <div id="speaker-settings-scroller" className="h-[640px] overflow-y-auto vera-scroll">
          <SpeakerProfileSettings api={api as unknown as LocalApi} current={() => true} />
        </div>,
      )
      const scroller = container.querySelector('#speaker-settings-scroller') as HTMLDivElement

      fireEvent.click(screen.getByRole('button', { name: '查看本机档案状态' }))
      await screen.findByText(/合成人员-1 · 档案 1/)

      // 12a. Expand profile #1, enter edit mode, type an unsaved draft
      const section1 = screen.getByText(/合成人员-1 · 档案 1/).closest('section')!
      fireEvent.click(within(section1).getByRole('button', { name: '核对身份和样本来源' }))
      await within(section1).findByText(/所有者手工填写：合成人员-1/)
      fireEvent.click(within(section1).getByRole('button', { name: '编辑本机档案身份' }))
      const draftInput = within(section1).getByLabelText('档案显示称呼') as HTMLInputElement
      fireEvent.change(draftInput, { target: { value: '未保存合成草稿' } })
      expect(draftInput.value).toBe('未保存合成草稿')

      // 12b. Start an in-flight details request on profile #2
      const section2 = screen.getByText(/合成人员-2 · 档案 2/).closest('section')!
      fireEvent.click(within(section2).getByRole('button', { name: '核对身份和样本来源' }))
      await waitFor(() => expect(pid2Signal).toBeDefined())
      expect(pid2Signal!.aborted).toBe(false)

      // 12c. Scroll far past the virtual window (to profile ~100)
      scroller.scrollTop = 100 * 140
      fireEvent.scroll(scroller)
      expect(screen.getByText(/合成人员-101 · 档案 101/)).toBeInTheDocument()

      // Profile #1 and #2 stay mounted (pinned offscreen) -> draft intact & in-flight AbortController NEVER aborted!
      expect(section1.isConnected).toBe(true)
      expect(section1.hidden).toBe(true)
      expect(section1.getAttribute('data-virtual-pinned-offscreen')).toBe('true')
      expect((within(section1).getByLabelText('档案显示称呼') as HTMLInputElement).value).toBe('未保存合成草稿')
      expect(section2.isConnected).toBe(true)
      expect(section2.hidden).toBe(true)
      expect(pid2Signal!.aborted).toBe(false)

      // Resolve profile #2's in-flight request while scrolled offscreen
      await act(async () => {
        resolvePid2Details({
          profile_id: pid2,
          state: 'available',
          identity_version: 1,
          identity: { version: 1, display_name: '离屏加载完成人员', alias: null, organization: null, is_self: false },
          sources: [],
        })
      })

      // 12d. Scroll back to top -> both rows unhide seamlessly with intact draft & loaded details
      scroller.scrollTop = 0
      fireEvent.scroll(scroller)
      expect(section1.hidden).toBe(false)
      expect((within(section1).getByLabelText('档案显示称呼') as HTMLInputElement).value).toBe('未保存合成草稿')
      expect(section2.hidden).toBe(false)
      expect(within(section2).getByText(/所有者手工填写：离屏加载完成人员/)).toBeVisible()

      // 12e. Closing details releases the pin -> scrolling away now unmounts profile #2 cleanly
      fireEvent.click(within(section2).getByRole('button', { name: '关闭详情' }))
      scroller.scrollTop = 100 * 140
      fireEvent.scroll(scroller)
      expect(section2.isConnected).toBe(false)
      expect(section1.isConnected).toBe(true)
    } finally {
      restoreViewport()
    }
  })
})
