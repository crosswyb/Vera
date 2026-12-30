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
import { SpeechConsentDialog } from '../components/dialogs/MeetingDialogs'
import { computeSpeechUploadScope } from '../lib/speechConsent'
import type {
  MeetingSnapshot,
  NativeState,
  ServiceSettingsResponse,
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

describe('Meeting device changes', () => {
  it('keeps end and pause available, shows one recovery action and clears it on recovery', () => {
    vi.useFakeTimers()
    try {
      const snapshot: MeetingSnapshot = {
        meeting: {id: 'm-route', title: '音源切换测试', state: 'active', data_scope: 'real', input_kind: 'live'},
        segments: [], questions: [], documents: [],
      }
      const confirm = vi.fn()
      const view = (native: Partial<NativeState>) => <MeetingView {...buildMeetingViewProps(snapshot, {
        ready: true, meetingId: 'm-route', captureState: 'listening', audioSource: 'both', ...native,
      }, {onStartListening: confirm})} />
      const {rerender} = render(view({routeStates: {microphone: 'reconnecting'}}))
      expect(screen.queryByText('重新连接')).toBeNull()
      expect(screen.getByText('暂停收听').closest('button')).toBeEnabled()
      expect(screen.getByText('结束会议').closest('button')).toBeEnabled()
      rerender(view({routeStates: {microphone: 'waiting'}, routeRequiresConsent: true}))
      expect(screen.getByText(/电脑声音仍在记录/)).toBeInTheDocument()
      expect(screen.getByText('重新连接')).toBeInTheDocument()
      expect(screen.queryByText('确认云端转写')).toBeNull()
      rerender(view({routeRequiresConsent: true}))
      expect(screen.queryByText('重新连接')).toBeNull()
      fireEvent.click(screen.getByText('确认云端转写'))
      expect(confirm).toHaveBeenCalledTimes(1)
      rerender(view({}))
      expect(screen.queryByText(/云端转写已暂停/)).toBeNull()
      expect(screen.getByText('结束会议').closest('button')).toBeEnabled()
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('Build 77 exception-path regressions', () => {
  it('distinguishes no_audio, failed, saving, and multi-round system_sleep save states', () => {
    const multiSleepSnapshot: MeetingSnapshot = {
      meeting: {
        id: 'm-multi-sleep',
        title: '多轮休眠验证',
        state: 'active',
        data_scope: 'real',
        input_kind: 'live',
        capture: {
          state: 'stopped',
          interrupted_code: 'system_sleep',
          interrupted_epoch: 'sleep-r2',
        },
        capture_epochs: {
          'sleep-r1': { state: 'with_gaps', started_at: 100 },
          'sleep-r2': { state: 'no_audio', started_at: 200 },
        },
        recordings: [
          { id: 'sleep-r1:microphone', epoch: 'sleep-r1', source: 'microphone', state: 'partial' },
          { id: 'sleep-r2:microphone', epoch: 'sleep-r2', source: 'microphone', state: 'missing' },
        ],
      },
      segments: [],
      questions: [],
      documents: [],
      speech_gaps: [
        {
          id: 'g-r1',
          capture_epoch: 'sleep-r1',
          source: 'microphone',
          code: 'system_sleep',
          start_ms: 5000,
          end_ms: 5200,
          recording_id: 'sleep-r1:microphone',
          epoch_state: 'with_gaps',
          recording_state: 'partial',
        },
        {
          id: 'g-r2',
          capture_epoch: 'sleep-r2',
          source: 'microphone',
          code: 'system_sleep',
          start_ms: 0,
          end_ms: 100,
          epoch_state: 'no_audio',
          recording_state: 'missing',
        },
      ],
    }

    const otherFailedNative: NativeState = {
      ready: true,
      canStart: true,
      captureState: 'stopped',
      captureFinish: 'failed',
      captureFinishMeetingId: 'm-other-unrelated',
      audioSource: 'microphone',
    }

    const { rerender } = render(
      <MeetingView {...buildMeetingViewProps(multiSleepSnapshot, otherFailedNative)} />,
    )

    const banner = document.getElementById('capture-interrupted-banner')
    expect(banner?.textContent).toContain('本轮尚未录到有效音频')
    expect(banner?.textContent).not.toContain('休眠前可用录音已保存')
    expect(screen.getByText(/系统休眠导致本轮收听中断（休眠前录音已保存）/)).toBeInTheDocument()
    expect(screen.getByText(/系统休眠导致本轮收听中断（本轮未录到有效音频）/)).toBeInTheDocument()

    rerender(
      <MeetingView
        {...buildMeetingViewProps(multiSleepSnapshot, {
          ready: true,
          meetingId: 'm-multi-sleep',
          captureState: 'stopping',
          audioSource: 'microphone',
        })}
      />,
    )
    expect(document.getElementById('capture-interrupted-banner')?.textContent).toContain(
      '正在确认录音保存状态',
    )

    const failedSnapshot: MeetingSnapshot = {
      ...multiSleepSnapshot,
      meeting: {
        ...multiSleepSnapshot.meeting,
        capture_epochs: {
          ...multiSleepSnapshot.meeting.capture_epochs,
          'sleep-r2': { state: 'failed', started_at: 200 },
        },
        recordings: [
          { id: 'sleep-r1:microphone', epoch: 'sleep-r1', source: 'microphone', state: 'partial' },
          { id: 'sleep-r2:microphone', epoch: 'sleep-r2', source: 'microphone', state: 'failed' },
        ],
      },
      speech_gaps: [
        multiSleepSnapshot.speech_gaps![0],
        {
          ...multiSleepSnapshot.speech_gaps![1],
          epoch_state: 'failed',
          recording_state: 'failed',
        },
      ],
    }
    rerender(
      <MeetingView
        {...buildMeetingViewProps(failedSnapshot, {
          ready: true,
          captureState: 'stopped',
          captureFinish: 'failed',
          captureFinishMeetingId: 'm-multi-sleep',
          audioSource: 'microphone',
        })}
      />,
    )
    const failedBanner = document.getElementById('capture-interrupted-banner')
    expect(failedBanner?.textContent).toContain('录音保存异常')
    expect(failedBanner?.textContent).not.toContain('休眠前可用录音已保存')
    expect(screen.getByText(/系统休眠导致本轮收听中断（录音保存异常）/)).toBeInTheDocument()

    rerender(
      <MeetingView
        {...buildMeetingViewProps(failedSnapshot, {
          ready: true,
          captureState: 'error',
          captureFinish: 'failed',
          captureFinishMeetingId: 'm-multi-sleep',
          captureProblem: '系统休眠已暂停本轮收听，录音保存尚未确认，请检查磁盘与会议目录。',
          audioSource: 'microphone',
        })}
      />,
    )
    expect(screen.getByText(/录音保存尚未确认/)).toBeInTheDocument()
    expect(document.getElementById('capture-interrupted-banner')).toBeNull()
  })

  it.each(['with_gaps', 'failed'])('reports each sleep audio source when the round is %s', (state) => {
    const failed = state === 'failed'
    const recordings = ['system', 'microphone'].map((source) => ({
      id: `round:${source}`,
      epoch: 'round',
      source,
      state: failed ? 'recording' : source === 'system' ? 'saved' : 'missing',
    }))
    const snapshot: MeetingSnapshot = {
      meeting: {
        id: 'm-both', title: '双音源休眠', state: 'active', input_kind: 'live',
        capture: { interrupted_code: 'system_sleep', interrupted_epoch: 'round' },
        capture_epochs: { round: { state } },
        recordings,
      },
      speech_gaps: recordings.map((track) => ({
        code: 'system_sleep', source: track.source, capture_epoch: 'round',
        recording_state: track.state, epoch_state: state,
      })),
      segments: [], questions: [], documents: [],
    }
    render(<MeetingView {...buildMeetingViewProps(snapshot, {
      ready: true, meetingId: 'm-both', captureState: 'stopped', audioSource: 'both',
    })} />)
    if (failed) {
      expect(document.getElementById('capture-interrupted-banner')?.textContent).toContain('录音保存异常')
      expect(screen.getAllByText(/系统休眠导致本轮收听中断（录音保存异常）/)).toHaveLength(2)
    } else {
      expect(screen.getByText(/\[电脑声音\].*休眠前录音已保存/)).toBeInTheDocument()
      expect(screen.getByText(/\[麦克风\].*未录到有效音频/)).toBeInTheDocument()
    }
  })

  it.each([
    'normal', 'revised', 'transient failure', 'manual retry', 'multiple pages', 'first page pending',
  ])('backfills disjoint transcript windows and prunes retractions: %s', async (scenario) => {
    const originalFetch = globalThis.fetch
    const previousHash = window.location.hash
    const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__

    window.location.hash = '#meeting/m-gap-test'
    window.__ZSJH_WORKBENCH_ACCESS__ = 'fixture-gap-code'

    const all12 = Array.from({ length: 12 }, (_, idx) => ({
      id: `seg-${idx + 1}`,
      segment_id: `seg-${idx + 1}`,
      event_seq: idx + 1,
      transcript_order: idx + 1,
      source: 'system',
      text: `断层验证第${idx + 1}句`,
      speaker: '发言人',
    }))
    let jumped = false
    let gapRequests = 0
    let releaseFirstPage: () => void = () => {}
    const requestedUrls: string[] = []

    const mockedFetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      requestedUrls.push(url)
      const json = (payload: unknown) =>
        new Response(JSON.stringify(payload), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      if (url.includes('/live/v2/home')) {
        return json({
          server_time: 1_765_000_000,
          member: { id: 'owner-1', role: 'owner' },
          meetings: [{ id: 'm-gap-test', title: '超长断层会议', state: 'active' }],
          materials: [],
        })
      }
      if (url.includes('/live/v2/settings')) {
        return json({ revision: 1, editable: true, speech: { live_provider: 'apple_local' } })
      }
      if (url.includes('/live/v2/meetings/m-gap-test/snapshot')) {
        if (!jumped) {
          return json({
            server_time: 1_765_000_001,
            meeting: { id: 'm-gap-test', title: '超长断层会议', state: 'active' },
            segments: all12.slice(4, 6),
            transcript_page: { has_more: true, next_before: 5, retracted_ids: [] },
            questions: [],
            documents: [],
          })
        }
        return json({
          server_time: 1_765_000_010,
          meeting: { id: 'm-gap-test', title: '超长断层会议', state: 'active' },
          segments: scenario === 'revised'
            ? [all12[10], { ...all12[4], revision: 2, event_seq: 13, text: '第5句修订' }]
            : all12.slice(10, 12),
          transcript_page: {
            has_more: true,
            next_before: 11,
            retracted_ids: ['seg-4', 'seg-8'],
          },
          questions: [],
          documents: [],
        })
      }
      if (url.includes('/live/v2/meetings/m-gap-test/segments?before=5')) {
        if (scenario === 'first page pending') {
          await new Promise<void>((resolve) => { releaseFirstPage = resolve })
        }
        return json({
          segments: all12.slice(2, 4),
          has_more: true,
          next_before: 3,
        })
      }
      if (url.endsWith('/segments?before=3')) {
        return json({ segments: all12.slice(0, 2), has_more: false, next_before: null })
      }
      if (url.includes('/live/v2/meetings/m-gap-test/segments?before=11&after=6')) {
        gapRequests++
        if ((scenario === 'transient failure' && gapRequests === 1) ||
            (scenario === 'manual retry' && gapRequests <= 2)) {
          return new Response(JSON.stringify({ error: '暂时不可用' }), { status: 503 })
        }
        if (scenario === 'multiple pages') {
          return json({ segments: all12.slice(8, 10), has_more: true, next_before: 9 })
        }
        return json({ segments: all12.slice(6, 10), has_more: false, next_before: null })
      }
      if (url.includes('/segments?before=9&after=6')) {
        return json({
          segments: all12.slice(6, 8),
          has_more: false,
          next_before: null,
        })
      }
      return json({})
    }) as typeof fetch
    globalThis.fetch = mockedFetch

    let unmount: (() => void) | undefined
    const viewport = vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(60_000)
    vi.useFakeTimers()
    try {
      const flush = async (ms = 0) => {
        await act(async () => { await vi.advanceTimersByTimeAsync(ms) })
      }
      ;({ unmount } = render(<App />))
      await flush()

      expect(document.querySelector('[data-segment-id="seg-5"]')).toBeInTheDocument()
      expect(screen.getByText('断层验证第5句')).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: /查看更早发言/ }))
      await flush()
      if (scenario !== 'first page pending') {
        expect(document.querySelector('[data-segment-id="seg-4"]')).toBeInTheDocument()
        expect(screen.getByText('断层验证第4句')).toBeInTheDocument()
      }

      jumped = true
      window.dispatchEvent(
        new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: 'm-gap-test' } }),
      )
      await flush(60)
      await flush()

      expect(document.querySelector('[data-segment-id="seg-11"]')).toBeInTheDocument()
      expect(screen.getByText('断层验证第11句')).toBeInTheDocument()
      if (scenario === 'first page pending') {
        releaseFirstPage()
        await flush()
        await flush()
        expect(document.querySelector('[data-segment-id="seg-3"]')).toBeInTheDocument()
        expect(screen.getByText('断层验证第3句')).toBeInTheDocument()
        expect(screen.getByText('断层验证第6句')).toBeInTheDocument()
      }
      if (scenario === 'revised') {
        expect(screen.getByText('第5句修订')).toBeInTheDocument()
        expect(screen.queryByText('断层验证第5句')).not.toBeInTheDocument()
      }
      if (scenario === 'manual retry') {
        await flush(1050)
        expect(gapRequests).toBe(2)
        fireEvent.click(screen.getByRole('button', { name: /重试补齐发言/ }))
        await flush()
      }
      if (scenario === 'transient failure') {
        await flush(1050)
        expect(gapRequests).toBe(2)
      }
      if (scenario === 'multiple pages') {
        await flush()
      }
      expect(document.querySelector('[data-segment-id="seg-7"]')).toBeInTheDocument()
      expect(screen.getByText('断层验证第7句')).toBeInTheDocument()
      expect(screen.queryByText(/重试补齐发言/)).not.toBeInTheDocument()
      expect(screen.getByText('断层验证第10句')).toBeInTheDocument()
      expect(requestedUrls.some((u) => u.includes('/segments?before=11&after=6'))).toBe(true)
      expect(screen.queryByText('断层验证第4句')).not.toBeInTheDocument()
      expect(screen.queryByText('断层验证第8句')).not.toBeInTheDocument()
      if (scenario === 'multiple pages') {
        fireEvent.click(screen.getByRole('button', { name: /查看更早发言/ }))
        await flush()
        expect(document.querySelector('[data-segment-id="seg-1"]')).toBeInTheDocument()
        expect(screen.getByText('断层验证第1句')).toBeInTheDocument()
      }
    } finally {
      releaseFirstPage()
      unmount?.()
      viewport.mockRestore()
      vi.useRealTimers()
      if (globalThis.fetch === mockedFetch) {
        globalThis.fetch = originalFetch
        window.location.hash = previousHash
        window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
      }
    }
  })

  it('refreshes only pending refinements sliding out between polls, without replaying stale text or retractions', async () => {
    const originalFetch = globalThis.fetch
    const previousHash = window.location.hash
    const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__
    window.location.hash = '#meeting/m-refine'
    window.__ZSJH_WORKBENCH_ACCESS__ = 'fixture-refine-code'
    const meeting = { id: 'm-refine', title: '精修分页', state: 'active' }
    const lines = Array.from({ length: 10 }, (_, i) => ({
      meeting_id: meeting.id, segment_id: `s${i + 1}`, event_seq: i + 1, transcript_order: i + 1,
      source: 'system', type: 'transcript.final', text: `原句${i + 1}`, revision: 2,
      ...(i >= 1 && i <= 4 ? { [i === 1 ? 'code' : 'asr_state']: 'pending_refinement' } : {}),
    }))
    let phase = 0
    let unchanged = 0
    const ranges: string[] = []
    let release = () => {}
    const delayed = new Promise<void>((resolve) => { release = resolve })
    const json = (data: unknown) => Response.json(data)
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url.endsWith('/home')) return json({ member: { id: 'owner', role: 'owner' }, meetings: [meeting], materials: [] })
      if (url.endsWith('/settings')) return json({ revision: 1, speech: { live_provider: 'apple_local' } })
      if (url.endsWith('/snapshot')) {
        const tag = `"refine-${phase}"`
        if (new Headers(init?.headers).get('If-None-Match') === tag) {
          unchanged++
          return new Response(null, { status: 304, headers: { ETag: tag } })
        }
        const corrected = { ...lines[3], asr_state: undefined, event_seq: 11, revision: 3, text: '用户更正' }
        return Response.json({
          meeting, questions: [], documents: [],
          segments: phase === 0 ? lines.slice(1, 6) : phase === 1 ? lines.slice(5) : [...lines.slice(6), corrected],
          transcript_page: {
            has_more: true, next_before: phase === 0 ? 2 : phase === 1 ? 6 : 7,
            revision_epoch: phase >= 2 ? 1 : 0, retracted_ids: phase >= 2 ? ['s5'] : [],
          },
        }, { headers: { ETag: tag } })
      }
      if (url.endsWith('/segments?before=2')) return json({ segments: [lines[0]], has_more: false })
      if (url.includes('/segments?')) {
        ranges.push(url.split('?')[1])
        if (url.endsWith('before=4&after=2')) {
          const s = phase >= 3 ? { ...lines[2], asr_state: 'fallback_unrefined' } : lines[2]
          return json({ segments: [s], has_more: false })
        }
        await delayed
        return json({
          segments: lines.slice(1, 5).map((s) => s.segment_id === 's3' ? s : {
            ...s, asr_state: 'fallback_unrefined', code: 'fallback_unrefined', text: '过时副本',
          }),
          has_more: false,
        })
      }
      return json({})
    }) as typeof fetch
    const viewport = vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(60_000)
    let unmount: (() => void) | undefined
    vi.useFakeTimers()
    const flush = async (ms = 0) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms) }) }
    const poll = async () => {
      window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: meeting.id } }))
      await flush(60)
      await flush()
    }
    try {
      ;({ unmount } = render(<App />))
      await flush()
      fireEvent.click(screen.getByRole('button', { name: /查看更早发言/ }))
      await flush()
      expect(screen.getAllByText('精修中')).toHaveLength(4)
      phase = 1
      await poll()
      expect(ranges).toEqual(['before=6&after=1'])
      phase = 2
      await poll()
      release()
      await flush()
      await flush()
      await poll()
      await flush(1100)
      expect(unchanged).toBeGreaterThan(0)
      expect(ranges).toEqual(['before=6&after=1', 'before=4&after=2'])
      expect(screen.getByText('原句2')).toBeInTheDocument()
      expect(screen.getByText('用户更正')).toBeInTheDocument()
      expect(screen.queryByText('过时副本')).not.toBeInTheDocument()
      expect(screen.queryByText('原句5')).not.toBeInTheDocument()
      expect(screen.getByText('精修中').closest('[data-segment-id]')).toHaveAttribute('data-segment-id', 's3')
      phase = 3
      await poll()
      expect(screen.queryByText('精修中')).not.toBeInTheDocument()
      phase = 4
      await poll()
      expect(ranges).toEqual(['before=6&after=1', 'before=4&after=2', 'before=4&after=2'])
    } finally {
      release()
      unmount?.()
      viewport.mockRestore()
      vi.useRealTimers()
      globalThis.fetch = originalFetch
      window.location.hash = previousHash
      window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
    }
  })

  it('enforces SpeechConsentDialog checkbox, vocabulary URL, and both-to-single re-consent', async () => {
    const settings: ServiceSettingsResponse = {
      revision: 3,
      editable: true,
      speech: {
        live_provider: 'dashscope',
        file_provider: 'deepseek',
        custom_hotwords: ['海若', 'Vera'],
        providers: {
          dashscope: {
            base_url: 'https://dashscope.example',
            destinations: {
              live: 'wss://dashscope.example/api-ws/v1/inference',
              vocabulary: 'https://dashscope.example/api/v1/services/audio/asr/customization',
            },
          },
          deepseek: {
            destinations: { file: 'https://deepseek.example/v1/tools/asr' },
          },
        },
      },
    }

    const liveScope = computeSpeechUploadScope(settings, 'live', ['system'])
    const { unmount: unmountDialog, rerender: rerenderDialog } = render(
      <SpeechConsentDialog
        open={true}
        onOpenChange={vi.fn()}
        scope={liveScope}
        onConfirm={vi.fn(async () => {})}
      />,
    )

    expect(
      screen.getByText('https://dashscope.example/api/v1/services/audio/asr/customization'),
    ).toBeInTheDocument()
    const liveConfirmBtn = screen.getByRole('button', { name: '允许并开始收听' })
    expect(liveConfirmBtn).toBeDisabled()
    fireEvent.click(screen.getByRole('checkbox'))
    expect(liveConfirmBtn).toBeEnabled()

    const fileScope = computeSpeechUploadScope(settings, 'file', ['file'])
    rerenderDialog(
      <SpeechConsentDialog
        open={true}
        onOpenChange={vi.fn()}
        scope={fileScope}
        onConfirm={vi.fn(async () => {})}
      />,
    )
    const fileConfirmBtn = screen.getByRole('button', { name: '允许并继续转写' })
    expect(fileConfirmBtn).toBeDisabled()
    fireEvent.click(screen.getByRole('checkbox'))
    expect(fileConfirmBtn).toBeEnabled()
    unmountDialog()

    const originalFetch = globalThis.fetch
    const previousHash = window.location.hash
    const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__
    const previousNative = window.__ZSJH_NATIVE__
    const previousWebkit = window.webkit

    window.location.hash = '#meeting/m-narrow'
    window.__ZSJH_WORKBENCH_ACCESS__ = 'fixture-narrow-code'
    window.__ZSJH_NATIVE__ = {
      ready: true,
      canStart: true,
      canSelectSource: true,
      captureState: 'idle',
      audioSource: 'system',
      speechLiveProvider: 'dashscope',
    }
    const nativeCalls: Array<Record<string, unknown>> = []
    window.webkit = {
      messageHandlers: {
        workbench: {
          postMessage: (msg: Record<string, unknown>) => {
            nativeCalls.push(msg)
          },
        },
      },
    }

    const authPutBodies: Array<Record<string, unknown>> = []
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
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
          meetings: [{ id: 'm-narrow', title: '双切单确认测试', state: 'active' }],
          materials: [],
        })
      }
      if (url.includes('/live/v2/settings')) {
        return json(settings)
      }
      if (url.includes('/live/v2/meetings/m-narrow/speech-authorization') && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body || '{}')) as Record<string, unknown>
        authPutBodies.push(body)
        return json({
          state: 'authorized',
          provider: 'dashscope',
          sources: body.sources,
          destination: 'wss://dashscope.example/api-ws/v1/inference',
          vocabulary_destination:
            'https://dashscope.example/api/v1/services/audio/asr/customization',
          custom_hotwords: ['海若', 'Vera'],
        })
      }
      if (url.includes('/live/v2/meetings/m-narrow/snapshot')) {
        return json({
          server_time: 1_765_000_002,
          meeting: {
            id: 'm-narrow',
            title: '双切单确认测试',
            state: 'active',
            data_scope: 'real',
            input_kind: 'live',
            speech_authorization: {
              state: 'authorized',
              provider: 'dashscope',
              destination: 'wss://dashscope.example/api-ws/v1/inference',
              vocabulary_destination:
                'https://dashscope.example/api/v1/services/audio/asr/customization',
              sources: ['microphone', 'system'],
              custom_hotwords: ['海若', 'Vera'],
            },
          },
          segments: [],
          questions: [],
          documents: [],
        })
      }
      return json({})
    }) as typeof fetch

    try {
      const { unmount } = render(<App />)
      const startBtn = await screen.findByRole('button', { name: '开始收听' })
      fireEvent.click(startBtn)

      expect(nativeCalls.some((c) => c.action === 'startCapture')).toBe(false)
      expect(await screen.findByText('允许本场上传音频？')).toBeInTheDocument()

      const dialogConfirm = screen.getByRole('button', { name: '允许并开始收听' })
      expect(dialogConfirm).toBeDisabled()
      fireEvent.click(screen.getByRole('checkbox', { name: '同意上传上述音源进行实时转写' }))
      expect(dialogConfirm).toBeEnabled()
      fireEvent.click(dialogConfirm)

      await waitFor(() => expect(authPutBodies).toHaveLength(1))
      expect(authPutBodies[0].sources).toEqual(['system'])
      await waitFor(() =>
        expect(nativeCalls).toContainEqual({
          action: 'startCapture',
          meetingId: 'm-narrow',
          audioSource: 'system',
          expectedSpeechProvider: 'dashscope',
          expectedSpeechRevision: settings.revision,
        }),
      )
      unmount()
    } finally {
      globalThis.fetch = originalFetch
      window.location.hash = previousHash
      window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
      window.__ZSJH_NATIVE__ = previousNative
      window.webkit = previousWebkit
    }
  })

  it.each([false, true])('recovers summary 503 while background polling is %s', async (polling) => {
    const originalFetch = globalThis.fetch
    const previousHash = window.location.hash
    const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__

    window.location.hash = '#meeting/m-sum-503?view=summary'
    window.__ZSJH_WORKBENCH_ACCESS__ = 'fixture-sum-code'

    let snapshotCount = 0
    let summaryAttempt = 0
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      const json = (payload: unknown, status = 200) =>
        new Response(JSON.stringify(payload), {
          status,
          headers: { 'Content-Type': 'application/json' },
        })
      if (url.includes('/live/v2/home')) {
        return json({
          server_time: 1_765_000_000,
          member: { id: 'owner-1', role: 'owner' },
          meetings: [{ id: 'm-sum-503', title: '纪要 503 恢复测试', state: 'ended' }],
          materials: [],
        })
      }
      if (url.includes('/live/v2/settings')) {
        return json({ revision: 1, editable: true, speech: { live_provider: 'apple_local' } })
      }
      if (url.includes('/live/v2/meetings/m-sum-503/snapshot')) {
        snapshotCount++
        return json({
          server_time: 1_765_000_005,
          meeting: {
            id: 'm-sum-503',
            title: '纪要 503 恢复测试',
            state: 'ended',
            summary: { state: 'completed', generation: 1 },
            base_files: { summary: { hash: 'sum-h1', path: '03-会议纪要.md' } },
          },
          segments: [],
          questions: polling ? [{ id: 'q-busy', title: '后台任务', state: 'running', version: snapshotCount }] : [],
          documents: [],
        })
      }
      if (url.includes('/live/v2/meetings/m-sum-503/files/summary')) {
        summaryAttempt += 1
        if (summaryAttempt <= (polling ? 1 : 2)) {
          return json({ error: '纪要文件暂时被占用 (503)' }, 503)
        }
        return json({ content: '# 恢复成功后的正式会议纪要' })
      }
      return json({})
    }) as typeof fetch

    let unmount: (() => void) | undefined
    vi.useFakeTimers()
    try {
      const flush = async (ms = 0) => {
        await act(async () => { await vi.advanceTimersByTimeAsync(ms) })
      }
      ;({ unmount } = render(<App />))
      await flush()

      expect(document.getElementById('summary-load-error')).not.toBeNull()
      expect(screen.getByText('会议纪要读取失败')).toBeInTheDocument()
      expect(screen.queryByText('会议纪要尚未生成')).not.toBeInTheDocument()

      await flush(1550)
      expect(summaryAttempt).toBe(2)
      if (polling) expect(snapshotCount).toBeGreaterThan(1)
      else {
        fireEvent.click(screen.getByRole('button', { name: '重试读取' }))
        await flush()
      }

      expect(screen.getByText(/恢复成功后的正式会议纪要/)).toBeInTheDocument()
      expect(document.getElementById('summary-load-error')).toBeNull()
    } finally {
      unmount?.()
      vi.useRealTimers()
      globalThis.fetch = originalFetch
      window.location.hash = previousHash
      window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
    }
  })
})
