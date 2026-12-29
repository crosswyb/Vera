import { describe, expect, it, vi } from 'vitest'
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from '@testing-library/react'
import { App } from '../App'
import { MeetingView } from '../components/meeting/MeetingView'
import { MaterialsView } from '../components/views/MaterialsView'
import type {
  MeetingSnapshot,
  NativeState,
  QuestionRecord,
} from '../lib/types'
import { buildMeetingViewProps } from './componentsFixture'

// Mock liquid-glass primitives so jsdom tests exercise real React business logic cleanly
vi.mock('../components/liquid-glass', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../components/liquid-glass')>()),
  GlassStyles: () => null,
  GlassLayer: () => null,
  GlassButton: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
    <button {...props}>{children}</button>
  ),
  GlassSlideToConfirm: ({
    children,
    onConfirm,
  }: {
    children: React.ReactNode
    onConfirm?: () => void
  }) => (
    <button type="button" onClick={onConfirm}>
      {children}
    </button>
  ),
  GlassTabs: ({
    options,
    value,
    onValueChange,
    'aria-label': ariaLabel,
  }: {
    options: Array<{ value: string; label: string }>
    value: string
    onValueChange: (v: string) => void
    'aria-label'?: string
  }) => (
    <div role="tablist" aria-label={ariaLabel}>
      {options.map((o) => (
        <button
          key={o.value}
          role="tab"
          aria-selected={o.value === value}
          onClick={() => onValueChange(o.value)}
        >
          {o.label}
        </button>
      ))}
    </div>
  ),
}))

vi.mock('../components/liquid-glass/glass-dialog', () => ({
  GlassDialog: ({ open, children }: { open: boolean; children: React.ReactNode }) =>
    open ? <div role="dialog">{children}</div> : null,
  GlassDialogContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDialogTitle: ({ children }: { children: React.ReactNode }) => <h2>{children}</h2>,
  GlassDialogDescription: ({ children }: { children: React.ReactNode }) => <p>{children}</p>,
  GlassDialogFooter: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDialogClose: ({ children, onClick }: React.ButtonHTMLAttributes<HTMLButtonElement>) =>
    <button type="button" onClick={onClick}>{children}</button>,
}))

vi.mock('../components/liquid-glass/glass-dropdown-menu', () => ({
  GlassDropdownMenu: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDropdownMenuTrigger: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  GlassDropdownMenuContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDropdownMenuItem: ({
    children,
    onSelect,
  }: {
    children: React.ReactNode
    onSelect?: () => void
  }) => (
    <button type="button" onClick={onSelect}>
      {children}
    </button>
  ),
  GlassDropdownMenuSeparator: () => <hr />,
}))

vi.mock('../components/liquid-glass/glass-toast', () => ({
  GlassToaster: () => null,
  toast: vi.fn(),
}))

vi.mock('../components/liquid-glass/controls/Switch', () => ({
  Switch: ({
    checked,
    disabled,
    onChange,
  }: {
    checked?: boolean
    disabled?: boolean
    onChange?: (next: boolean) => void
  }) => (
    <button
      type="button"
      role="switch"
      aria-checked={Boolean(checked)}
      disabled={disabled}
      onClick={() => onChange?.(!checked)}
    />
  ),
}))

describe('Build 77 stability, hotword consent disclosure, and sleep interruption regressions', () => {
  it('renders localized system_sleep manual resume banner without auto-starting capture and discloses cloud hotword count', () => {
    const onStartListening = vi.fn()
    const snapshot: MeetingSnapshot = {
      meeting: {
        id: 'm-sleep-1',
        title: '石化方案评审',
        state: 'active',
        data_scope: 'real',
        input_kind: 'live',
        created_at: 1_765_000_000,
        capture: {
          state: 'stopped',
          interrupted_code: 'system_sleep',
        },
        speech_authorization: {
          state: 'authorized',
          provider: 'dashscope',
          destination: 'wss://dashscope.example/ws',
          sources: ['microphone'],
          custom_hotwords: ['海若', 'Vera'],
        },
        recordings: [
          {
            id: 'run-1:microphone',
            epoch: 'run-1',
            source: 'microphone',
            state: 'partial',
            path: '02-音频/run-1-microphone.caf',
          },
        ],
      },
      segments: [],
      questions: [],
      documents: [],
      speech_gaps: [
        {
          id: 'gap-sleep-1',
          capture_epoch: 'run-1',
          source: 'microphone',
          code: 'system_sleep',
          start_ms: 12_000,
          end_ms: 12_500,
          recording_id: 'run-1:microphone',
        },
      ],
    }
    const stoppedNative: NativeState = {
      ready: true,
      canStart: true,
      canSelectSource: true,
      captureState: 'stopped',
      audioSource: 'microphone',
      speechLiveProvider: 'dashscope',
    }

    render(
      <MeetingView
        {...buildMeetingViewProps(snapshot, stoppedNative, {
          liveSpeechProvider: 'dashscope',
          onStartListening,
        })}
      />,
    )

    // Never auto-starts listening on mount after sleep interruption
    expect(onStartListening).not.toHaveBeenCalled()

    const banner = document.getElementById('capture-interrupted-banner')
    expect(banner).not.toBeNull()
    expect(banner?.textContent).toContain('系统休眠已暂停本轮收听')
    expect(screen.getByText(/同步 2 个常驻热词/)).toBeInTheDocument()
    expect(screen.getByText(/系统休眠导致本轮收听中断（休眠前录音已保存）/)).toBeInTheDocument()
    expect(document.body.textContent).not.toContain('system_sleep')

    const resumeButtons = screen.getAllByRole('button', { name: '继续收听' })
    expect(resumeButtons.length).toBeGreaterThanOrEqual(2)
    fireEvent.click(resumeButtons[0])
    expect(onStartListening).toHaveBeenCalledTimes(1)
  })

  it('prevents cross-meeting summary/transcript bleed across hashchange Back/Forward and preserves MaterialsView question jump', async () => {
    const originalFetch = globalThis.fetch
    const previousHash = window.location.hash
    const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__

    window.location.hash = '#meeting/m-alpha'
    window.__ZSJH_WORKBENCH_ACCESS__ = 'desktop-test-token'

    const alphaOlder = Array.from({ length: 120 }, (_, i) => ({
      id: `a-old-${i + 1}`,
      segment_id: `a-old-${i + 1}`,
      seq: i + 1,
      source: 'system',
      text: `甲会历史发言-${i + 1}`,
      speaker: '发言人甲',
    }))
    const alphaLatest = Array.from({ length: 120 }, (_, i) => ({
      id: `a-lat-${i + 121}`,
      segment_id: `a-lat-${i + 121}`,
      seq: i + 121,
      source: 'system',
      text: `甲会最新发言-${i + 121}`,
      speaker: '发言人甲',
    }))

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      const json = (payload: unknown) =>
        new Response(JSON.stringify(payload), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      if (url.includes('/live/v2/home')) {
        return json({
          server_time: 1_765_000_000,
          member: { id: 'owner-1', role: 'owner' },
          meetings: [
            { id: 'm-alpha', title: '甲会：架构讨论', state: 'ended', created_at: 1_765_000_000 },
            { id: 'm-beta', title: '乙会：发版复盘', state: 'ended', created_at: 1_765_000_100 },
          ],
          materials: [
            {
              id: 'doc-beta-1',
              kind: 'research',
              meeting_id: 'm-beta',
              meeting_title: '乙会：发版复盘',
              question_id: 'q-beta-1',
              title: '乙会专属查证结论',
              updated_at: 1_765_000_120,
            },
          ],
        })
      }
      if (url.includes('/live/v2/settings')) {
        return json({ revision: 1, editable: true, speech: { live_provider: 'apple_local' } })
      }
      if (url.includes('/live/v2/meetings/m-alpha/snapshot')) {
        return json({
          server_time: 1_765_000_001,
          meeting: { id: 'm-alpha', title: '甲会：架构讨论', state: 'ended' },
          segments: alphaLatest,
          transcript_page: { has_more: true, next_before: 121 },
          questions: [],
          documents: [],
        })
      }
      if (url.includes('/live/v2/meetings/m-alpha/segments?before=121')) {
        return json({ segments: alphaOlder, has_more: false, next_before: null })
      }
      if (url.includes('/live/v2/meetings/m-beta/snapshot')) {
        return json({
          server_time: 1_765_000_002,
          meeting: {
            id: 'm-beta',
            title: '乙会：发版复盘',
            state: 'ended',
            summary: { state: 'completed', generation: 1 },
            base_files: { summary: { hash: 'beta-sum-h1', path: '03-会议纪要.md' } },
          },
          segments: [
            {
              id: 'b-seg-1',
              segment_id: 'b-seg-1',
              seq: 1,
              source: 'system',
              text: '乙会唯一一条发言',
              speaker: '发言人乙',
            },
          ],
          transcript_page: { has_more: false, next_before: null },
          questions: [
            {
              id: 'q-beta-1',
              version: 2,
              title: '乙会专属查证问题',
              state: 'completed',
              generation: 1, meeting_id: 'm-beta',
              result: { answer: '乙会结论正文', brief: { short_answer: '乙会查证短结论已确认' } },
            },
          ],
          documents: [],
        })
      }
      if (url.includes('/live/v2/meetings/m-beta/files/summary')) {
        return json({ content: '乙会独有纪要正文内容' })
      }
      if (url.includes('/live/v2/artifacts/doc-beta-1')) {
        return json({ content: '# 乙会专属查证文档', state: 'ready' })
      }
      return json({})
    }) as typeof fetch

    // This test checks page contents. Measure a viewport large enough for every row.
    const viewport = vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(60_000)
    try {
      const { unmount } = render(<App />)

      await waitFor(() => expect(screen.getByText('甲会最新发言-121')).toBeInTheDocument())
      fireEvent.click(screen.getByRole('button', { name: /查看更早发言/ }))
      await waitFor(() => expect(screen.getByText('甲会历史发言-1')).toBeInTheDocument())

      // Navigate to Meeting B and switch to Summary tab
      window.location.hash = '#meeting/m-beta'
      fireEvent(window, new HashChangeEvent('hashchange'))
      await waitFor(() => expect(screen.getByText('乙会唯一一条发言')).toBeInTheDocument())
      expect(screen.queryByText('甲会历史发言-1')).not.toBeInTheDocument()

      fireEvent.click(screen.getByRole('tab', { name: /会议纪要/ }))
      await waitFor(() => expect(screen.getByText(/乙会独有纪要正文内容/)).toBeInTheDocument())
      expect(window.location.hash).toContain('view=summary')

      // Simulate Browser Back to #meeting/m-alpha -> must restore transcript tab & zero Meeting B summary bleed
      window.location.hash = '#meeting/m-alpha'
      fireEvent(window, new HashChangeEvent('hashchange'))
      await waitFor(() => expect(screen.getByText('甲会最新发言-121')).toBeInTheDocument())
      expect(screen.queryByText(/乙会独有纪要正文内容/)).not.toBeInTheDocument()

      // Navigate via MaterialsView to Meeting B's specific question -> question selection persists across hash sync
      window.location.hash = '#materials'
      fireEvent(window, new HashChangeEvent('hashchange'))
      await waitFor(() =>
        expect(screen.getAllByText('乙会专属查证结论').length).toBeGreaterThan(0),
      )
      const openInMeetingBtn = await screen.findByRole('button', { name: /在会议中打开/ })
      fireEvent.click(openInMeetingBtn)
      fireEvent(window, new HashChangeEvent('hashchange'))
      await waitFor(() => expect(window.location.hash).toContain('question=q-beta-1'))
      await waitFor(() =>
        expect(screen.getAllByText(/乙会查证短结论已确认/).length).toBeGreaterThanOrEqual(2),
      )

      unmount()
    } finally {
      viewport.mockRestore()
      globalThis.fetch = originalFetch
      window.location.hash = previousHash
      window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
    }
  })

  it('auto-refreshes summary markdown when snapshot transitions from pending placeholder to completed and paginates 3 pages cleanly across polls', async () => {
    const originalFetch = globalThis.fetch
    const previousHash = window.location.hash
    const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__

    window.location.hash = '#meeting/m-long?view=summary'
    window.__ZSJH_WORKBENCH_ACCESS__ = 'desktop-test-token-2'

    let summaryReady = false
    let refreshTranscript = false
    const all9 = Array.from({ length: 9 }, (_, idx) => ({
      id: `seg-${idx + 1}`,
      segment_id: `seg-${idx + 1}`,
      seq: idx + 1,
      source: 'system',
      text: `长会议第${idx + 1}条发言`,
      speaker: '主讲人',
    }))

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      const json = (payload: unknown) =>
        new Response(JSON.stringify(payload), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      if (url.includes('/live/v2/home')) {
        return json({
          server_time: 1_765_000_000,
          member: { id: 'owner-1', role: 'owner' },
          meetings: [{ id: 'm-long', title: '多页长会议', state: 'active', created_at: 1_765_000_000 }],
          materials: [],
        })
      }
      if (url.includes('/live/v2/settings')) {
        return json({ revision: 1, editable: true, speech: { live_provider: 'apple_local' } })
      }
      if (url.includes('/live/v2/meetings/m-long/snapshot')) {
        return json({
          server_time: 1_765_000_010,
          meeting: {
            id: 'm-long',
            title: '多页长会议',
            state: 'active',
            summary: summaryReady
              ? { state: 'completed', generation: 1 }
              : { state: 'pending', generation: 0 },
            base_files: {
              summary: summaryReady
                ? { hash: 'final-hash-99', path: '03-会议纪要.md' }
                : { hash: 'placeholder-hash-00', path: '03-会议纪要-状态.md' },
            },
          },
          segments: refreshTranscript
            ? [...all9.slice(6, 8), { ...all9[8], text: '第9条已修订', revision: 2 }]
            : all9.slice(6),
          transcript_page: { has_more: true, next_before: 7 },
          questions: [],
          documents: [],
        })
      }
      if (url.includes('/live/v2/meetings/m-long/files/summary')) {
        return json({
          content: summaryReady ? '正式纪要终稿：核心决议已落盘' : 'AI 总结正在等待生成。',
        })
      }
      if (url.includes('/live/v2/meetings/m-long/segments?before=7')) {
        return json({
          segments: all9.slice(3, 6), // 4..6
          has_more: true,
          next_before: 4,
        })
      }
      if (url.includes('/live/v2/meetings/m-long/segments?before=4')) {
        return json({
          segments: all9.slice(0, 3), // 1..3
          has_more: false,
          next_before: null,
        })
      }
      return json({})
    }) as typeof fetch

    const clickOlderTranscript = () => {
      const button = document.getElementById('older-transcript')
      expect(button).toBeInstanceOf(HTMLButtonElement)
      expect(button).toHaveAccessibleName('查看更早发言')
      fireEvent.click(button!)
    }

    let unmount: ReturnType<typeof render>['unmount'] | undefined
    const viewport = vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(60_000)
    vi.useFakeTimers()
    try {
      unmount = render(<App />).unmount
      await act(async () => { await vi.advanceTimersByTimeAsync(0) })
      expect(screen.getByText(/AI 总结正在等待生成。/)).toBeInTheDocument()

      // Advance backend summary state -> next 1s active meeting snapshot poll automatically refreshes summary content
      summaryReady = true
      await act(async () => { await vi.advanceTimersByTimeAsync(1050) })
      expect(screen.getByText(/正式纪要终稿：核心决议已落盘/)).toBeInTheDocument()

      // Switch to transcript tab -> paginate older page 1, wait across background snapshot poll, then paginate page 2 to seq 1
      fireEvent.click(screen.getByRole('tab', { name: /实时转写/ }))
      expect(screen.getByText('长会议第7条发言')).toBeInTheDocument()

      clickOlderTranscript()
      await act(async () => { await vi.advanceTimersByTimeAsync(0) })
      expect(screen.getByText('长会议第4条发言')).toBeInTheDocument()

      // Trigger dirty snapshot poll between page 1 and page 2 to verify cursor is NOT overwritten by snapshot tail next_before=7
      refreshTranscript = true
      window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: 'm-long' } }))
      await act(async () => { await vi.advanceTimersByTimeAsync(60) })
      expect(screen.getByText('第9条已修订')).toBeInTheDocument()

      clickOlderTranscript()
      await act(async () => { await vi.advanceTimersByTimeAsync(0) })
      expect(screen.getByText('长会议第1条发言')).toBeInTheDocument()
      expect(document.getElementById('older-transcript')).toBeNull()
      expect(screen.getAllByText('长会议第4条发言')).toHaveLength(1)
      expect(screen.getAllByText('长会议第7条发言')).toHaveLength(1)
    } finally {
      unmount?.()
      viewport.mockRestore()
      vi.useRealTimers()
      globalThis.fetch = originalFetch
      window.location.hash = previousHash
      window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
    }
  })
})

describe('one current answer across transcript, list, dossier and document', () => {
  const origin = { segment_id: 'ask', revision: 1 }
  const card: QuestionRecord = {
    id: 'q', version: 2, generation: 4, meeting_id: 'm', title: '合成问题', state: 'completed',
    artifact_id: 'doc', anchor_ref: origin, source_refs: [origin],
    result: {
      brief: { short_answer: '青穹短答' }, evidence_status: 'supported', answer: '青穹正文',
      original_evidence: { url: 'https://example.com/old', label: '青穹原链' },
      sources: [{ title: '青穹来源', url: 'https://example.com/old' }],
      meeting_evidence: [{ segment_id: 'proof', revision: 2, quote: '蓝色' }],
    },
    short_answer: '扁平旧答', answer: '扁平旧文', claims: [{ text: '扁平旧引', source_id: 'flat', quote: '扁平旧摘' }],
    original_url: 'https://example.com/flat', evidence_status: 'mixed',
  }
  const snapshot: MeetingSnapshot = {
    meeting: { id: 'm', state: 'ended', title: '合成验收', permissions: { model: false, search: false, auto_search: false } },
    questions: [card], documents: [], transcript_page: { revision_epoch: 1 },
    segments: [{ meeting_id: 'm', type: 'transcript.final', source: 'system', ...origin, text: '请查颜色。' }],
  }
  const view = (q = card, extra: Partial<React.ComponentProps<typeof MeetingView>> = {}) =>
    <MeetingView {...buildMeetingViewProps({ ...snapshot, questions: [q] }, null, {
      layout: 'b', selectedQuestionId: 'q', authGeneration: 3, evidenceCurrent: () => true, localApi: vi.fn(), ...extra,
    })} />

  it('shows the current short answer in all three places, hides it during retry, recovers a new answer only', () => {
    const { rerender } = render(view())
    expect(screen.getAllByText('青穹短答')).toHaveLength(3)
    expect(screen.getAllByText('青穹原链').length).toBeGreaterThanOrEqual(1)
    expect(screen.queryByText(/扁平/)).toBeNull()
    for (const state of ['queued', 'running', 'paused', 'cancelled', 'failed', 'outcome_unknown']) {
      rerender(view({ ...card, generation: 5, state }))
      expect(screen.queryByText(/青穹|有来源支持|扁平|依据已变化/)).toBeNull()
      expect(document.querySelector('a[href*="example.com"]')).toBeNull()
    }
    rerender(view({ ...card, state: 'outcome_unknown', error: '连接中断' }))
    expect(screen.getByText('连接中断')).toBeInTheDocument()
    expect(screen.getAllByText('结果待确认')).toHaveLength(3)
    rerender(view({ ...card, generation: 6, result: { answer: '合成新答正文', short_answer: '绿芽新答' } }))
    expect(screen.getAllByText('绿芽新答')).toHaveLength(3)
    expect(screen.queryByText(/青穹|扁平|多方观点并存/)).toBeNull()
  })

  it('distinguishes unloaded evidence from a known revision conflict, withdrawal, snapshot failure and logout', () => {
    const { rerender } = render(view())
    expect(screen.getAllByText('青穹短答')).toHaveLength(3)
    for (const transcript_page of [{ revision_epoch: 2, retracted_ids: ['proof'] },
      { revision_epoch: 2, changes: [{ segment_id: 'proof', revision: 3, source: 'system', text: '' }] }]) {
      rerender(view(card, { snapshot: { ...snapshot, transcript_page } }))
      expect(screen.queryByText(/青穹|有来源支持/)).toBeNull()
      expect(screen.getByText(/原回答依据已变化/)).toBeInTheDocument()
    }
    for (const extra of [{ evidenceCurrent: () => false }, { snapshotFailed: true }, { awaitingRefresh: () => true }]) {
      rerender(view(card, extra))
      expect(screen.queryByText(/青穹|有来源支持|修改与操作|重新查证/)).toBeNull()
    }
  })

  it('shows the finished post-meeting edit even when the previous pause left resume_queued set', () => {
    const paused = { ...card, state: 'paused', generation: 5, resume_queued: true }
    const { rerender } = render(view(paused))
    expect(screen.queryByText('青穹短答')).toBeNull()
    const edit = { ...paused, version: 3, generation: 6, manual_requested: true, state: 'queued', result: null }
    rerender(view(edit))
    expect(screen.queryByText('青穹短答')).toBeNull()
    const progress = { version: 3, generation: 6, started_at: 10 }
    rerender(view({ ...edit, state: 'running', lease_id: 'active', progress }))
    expect(screen.getAllByText('查证中')).toHaveLength(3)
    const finished = { ...edit, state: 'completed', stage: '已保存', progress: { ...progress, finished_at: 14 },
      result: { answer: '手动修订后确认的答案', brief: { short_answer: '青穹新答' }, evidence_status: 'model_explanation' } }
    for (const conflict of [{ lease_id: 'active' }, { progress }, { progress: { ...progress, generation: 4, finished_at: 14 } }]) {
      rerender(view({ ...finished, ...conflict }))
      expect(screen.queryByText(/青穹新答|手动修订后确认/)).toBeNull()
    }
    rerender(view(finished))
    expect(screen.getAllByText('青穹新答')).toHaveLength(3)
    expect(screen.getByText('手动修订后确认的答案')).toBeInTheDocument()
    expect(screen.queryByText(/青穹短答|结果待确认/)).toBeNull()
  })

  it('checks the current snapshot rather than a cached search badge', () => {
    render(view({ ...card, generation: 5, state: 'failed' }, {
      fullSearchOpen: true, searchQuery: '合成', searchResult: {
        questions: [card], segments: [], more_questions: false, more_segments: false,
        segment_offset: 0, question_offset: 0, question_total: 1, segment_total: 0,
      },
    }))
    const pane = document.getElementById('meeting-search-panel')
    expect(pane).toHaveTextContent('查证失败')
    expect(pane).not.toHaveTextContent('已完成')
  })

  it('rejects empty results and weak legacy identities even if they carry an old link or memory', () => {
    const { rerender } = render(view())
    for (const change of [{ state: 'done' }, { state: 'answered', generation: undefined, meeting_id: undefined },
      { result: {} }, { result: null }, { result: { original_evidence: { url: 'https://example.com/old' } } }]) {
      const q = { ...card, memory_used: [{ id: 'x', text: '旧记忆' }], ...change }
      rerender(view(q))
      expect(screen.queryByText(/青穹|有来源支持|扁平|已完成/)).toBeNull()
      rerender(view(q, { detailTab: 'sources' }))
      expect(screen.queryByText(/旧记忆/)).toBeNull()
      expect(document.querySelector('a[href*="example.com"]')).toBeNull()
    }
  })

  it('never repeats an insufficient badge within one card', () => {
    render(view({ ...card, state: 'insufficient', result: { answer: '合成不足正文', short_answer: '信息不足', evidence_status: 'insufficient' } }))
    expect(screen.getAllByText('证据不足')).toHaveLength(3)
    expect(screen.getAllByText('信息不足')).toHaveLength(3)
  })

  const doc = { id: 'doc', meeting_id: 'm', question_id: 'q', question_version: 2, state: 'saved',
    hash: '69daf87e1d784ec8329dad0add6a3a51acd56fbe753a3355d816e6b118050ab0', basis_stale: false }
  const response = (generation: number) => ({ content: '当前正文', document: {
    ...doc, content: '当前正文', question_generation: generation, on_disk: true, externally_modified: false,
  } })
  type LocalApiArgs = Parameters<NonNullable<React.ComponentProps<typeof MeetingView>['localApi']>>
  function reader(api: (...args: LocalApiArgs) => unknown, generation = 4, available = true, question = card) {
    const q = { ...question, generation }
    return view(q, { detailTab: 'document',
      localApi: <T,>(...args: LocalApiArgs) => api(...args) as Promise<T>,
      evidenceCurrent: () => available,
      snapshot: { ...snapshot, questions: [q], documents: [{ ...doc, content: '快照旧文' }] } })
  }

  it('rejects late, aborted reads even when IDs/version/hash are reused; never falls back to inline content', async () => {
    const { webcrypto } = await vi.importActual<{ webcrypto: Crypto }>('node:crypto')
    vi.stubGlobal('crypto', webcrypto)
    const api = vi.fn()
    let resolve!: (value: unknown) => void
    api.mockImplementationOnce(() => new Promise(done => { resolve = done })).mockResolvedValueOnce(response(5))
    try {
      const { rerender } = render(reader(api))
      expect(screen.queryByText(/快照旧文|另存/)).toBeNull()
      rerender(reader(api, 5))
      expect(api.mock.calls[0][1].signal.aborted).toBe(true)
      expect(api.mock.calls[1][1].fresh).toBe(true)
      expect(await screen.findByText('当前正文')).toBeInTheDocument()
      resolve({ ...response(4), content: '过期首轮' })
      await waitFor(() => expect(screen.getByText('另存 .md')).toBeInTheDocument())
      rerender(reader(api, 5, false))
      expect(screen.queryByText(/当前正文|快照旧文|另存/)).toBeNull()
      rerender(reader(api, 6, true, { ...card, state: 'outcome_unknown' }))
      expect(api).toHaveBeenCalledTimes(2)
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('verifies actual body bytes against the registered hash and never exports a mismatch', async () => {
    const { webcrypto } = await vi.importActual<{ webcrypto: Crypto }>('node:crypto')
    vi.stubGlobal('crypto', webcrypto)
    try {
      const data = response(4)
      const api = vi.fn().mockResolvedValue({ content: '旧版正文', document: { ...data.document, content: '旧版正文' } })
      render(reader(api))
      expect(await screen.findByText(/无法核对本轮 Markdown/)).toBeInTheDocument()
      expect(screen.queryByText(/旧版正文|另存/)).toBeNull()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it.each([{ question_generation: 3 }, { question_generation: undefined }, { question_version: 1 }, { meeting_id: 'other' },
    { question_id: 'other' }, { id: 'other' }, { state: 'save_failed' }, { on_disk: false }, { externally_modified: true },
    { basis_stale: true }, { hash: 'different' }, { content: '登记旧文' }])('refuses unsafe artifact %o', async fields => {
    const data = response(4)
    const api = vi.fn().mockResolvedValue({ ...data, document: { ...data.document, ...fields } })
    render(reader(api))
    expect(await screen.findByText(/无法核对本轮 Markdown/)).toBeInTheDocument()
    expect(screen.queryByText(/当前正文|快照旧文|登记旧文|另存/)).toBeNull()
  })
})

it('only exposes speaker review on the isolated native owner snapshot and unmounts stale grants', async () => {
  const snapshot: MeetingSnapshot = {meeting:{id:'sqa',title:'隔离合成会',state:'active',data_scope:'synthetic'},
    capabilities:{speaker_attribution_review:true,speaker_attribution_version:1},segments:[],questions:[],documents:[]}
  const api=vi.fn(async <T,>(path:string)=>(path==='/live/v2/speaker-privacy-status'?{available:true,stamp:'a'.repeat(64)}:{state:'off',authorization_version:1,items:[]}) as T)
  const base=buildMeetingViewProps(snapshot,null,{authGeneration:1,evidenceCurrent:()=>true,localApi:api as NonNullable<React.ComponentProps<typeof MeetingView>['localApi']>,
    readingEvidenceReady:true})
  const el=render(<MeetingView {...base} />)
  expect(await screen.findByRole('button',{name:'校对本场发言人'})).toBeVisible()
  for (const override of [{isOwner:false},{nativeAvailable:false},{readingEvidenceReady:false},{snapshotFailed:true},
    {snapshot:{...snapshot,meeting:{...snapshot.meeting,data_scope:'real'}}},
    {snapshot:{...snapshot,capabilities:{}}},{snapshot:{...snapshot,capabilities:{speaker_attribution_review:true}}}]) {
    el.rerender(<MeetingView {...base} {...override}/>)
    expect(screen.queryByRole('button',{name:'校对本场发言人'})).toBeNull()
  }
  expect(api.mock.calls.every(([path])=>path==='/live/v2/speaker-privacy-status')).toBe(true)
  el.rerender(<MeetingView {...base}/>)
  fireEvent.click(await screen.findByRole('button',{name:'校对本场发言人'}))
  await screen.findByText('本场分人：关闭')
  el.rerender(<MeetingView {...base} snapshot={{...snapshot,capabilities:{speaker_attribution_review:true,speaker_attribution_version:2}}}/>)
  expect(screen.queryByText('本场分人：关闭')).toBeNull()
})
