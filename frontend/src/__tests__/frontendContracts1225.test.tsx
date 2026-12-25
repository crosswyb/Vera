import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createApiClient, ApiError, clearApiEtagCache } from '../lib/api'
import { MeetingFilesPane } from '../components/meeting/MeetingFilesPane'
import { MinutesWorkspace } from '../components/meeting/MinutesWorkspace'
import { MaterialsView } from '../components/views/MaterialsView'
import { AudioSettingsTab } from '../components/settings/AudioSettingsTab'
import { MemoryFeedbackDialog } from '../components/dialogs/ContentDialogs'
import { ImportAudioDialog, StartMeetingDialog } from '../components/dialogs/MeetingDialogs'
import { ClaimAuditPane } from '../components/meeting/ClaimAuditPane'
import type { LocalApi } from '../components/meeting/LocalMeetingMaterials'
import type {
  ClaimAuditDocument,
  MaterialItem,
  MeetingRecord,
  NativeState,
  ServiceSettingsResponse,
} from '../lib/types'

afterEach(() => {
  cleanup()
  clearApiEtagCache()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

function buildFilesPaneProps(meeting: MeetingRecord, isOwner = true) {
  return {
    meeting,
    isOwner,
    nativeAvailable: true,
    previewKind: null as 'transcript' | 'summary' | null,
    previewTitle: '',
    previewContent: null,
    previewLoading: false,
    onOpenFolder: vi.fn(),
    onOpenPreview: vi.fn().mockResolvedValue(undefined),
    onClosePreview: vi.fn(),
    onDownloadTranscript: vi.fn().mockResolvedValue(undefined),
    onRetryArchive: vi.fn().mockResolvedValue(undefined),
    onRegenerateSummary: vi.fn().mockResolvedValue(undefined),
    onMergeAudio: vi.fn().mockResolvedValue(undefined),
    onOpenRecording: vi.fn(),
    onRetranscribeRecording: vi.fn(),
    onOpenSummaryRevision: vi.fn(),
    onOpenSummaryFeedback: vi.fn(),
  }
}

describe('P1-M5 & P1-M6: MeetingFilesPane localization, merge gate, and archive retry matrix', () => {
  it.each([
    {
      label: 'active live recording track',
      meetingState: 'active' as const,
      rec: { id: 'r1', source: 'system', state: 'recording', archive_state: 'pending' },
      expectedText: '正在录音…',
      expectRetry: false,
    },
    {
      label: 'active file import track',
      meetingState: 'active' as const,
      rec: { id: 'r1', source: 'file', state: 'copying', archive_state: 'pending' },
      expectedText: '正在导入…',
      expectRetry: false,
    },
    {
      label: 'ended missing track with error popped',
      meetingState: 'ended' as const,
      rec: { id: 'r1', source: 'microphone', state: 'missing', archive_state: 'pending' },
      expectedText: '未录到有效音频',
      expectRetry: false,
    },
    {
      label: 'ended failed capture track without error string',
      meetingState: 'ended' as const,
      rec: { id: 'r1', source: 'microphone', state: 'failed' },
      expectedText: '录音保存未完成',
      expectRetry: false,
    },
    {
      label: 'ended saved CAF awaiting M4A conversion',
      meetingState: 'ended' as const,
      rec: { id: 'r1', source: 'system', state: 'saved', archive_state: 'pending' },
      expectedText: '等待归档转码…',
      expectRetry: false,
    },
    {
      label: 'ended saved CAF converting to M4A',
      meetingState: 'ended' as const,
      rec: { id: 'r1', source: 'system', state: 'saved', archive_state: 'converting' },
      expectedText: '正在转码 M4A…',
      expectRetry: false,
    },
    {
      label: 'ended saved M4A cleaning up raw CAF',
      meetingState: 'ended' as const,
      rec: { id: 'r1', source: 'system', state: 'saved', archive_state: 'cleanup' },
      expectedText: '正在整理归档…',
      expectRetry: false,
    },
    {
      label: 'ended track M4A conversion failed with archive_error',
      meetingState: 'ended' as const,
      rec: {
        id: 'r1',
        source: 'system',
        state: 'saved',
        archive_state: 'failed',
        archive_error: '合成目录空间不足，M4A 转码失败。',
      },
      expectedText: '合成目录空间不足，M4A 转码失败。',
      expectRetry: true,
    },
    {
      label: 'ended track cleanup_failed without archive_error text',
      meetingState: 'ended' as const,
      rec: { id: 'r1', source: 'microphone', state: 'saved', archive_state: 'cleanup_failed' },
      expectedText: '原始音频清理未完成',
      expectRetry: true,
    },
    {
      label: 'ended partial track archived',
      meetingState: 'ended' as const,
      rec: { id: 'r1', source: 'microphone', state: 'partial', archive_state: 'saved' },
      expectedText: '部分保存',
      expectRetry: false,
    },
  ])('localizes track status and unlocks archive retry when needed: $label', async ({
    meetingState,
    rec,
    expectedText,
    expectRetry,
  }) => {
    const props = buildFilesPaneProps({
      id: 'm-track',
      title: '合成双轨例会',
      state: meetingState,
      archive_state: 'pending',
      recordings: [rec],
    })
    const { container } = render(<MeetingFilesPane {...props} />)
    expect(screen.getAllByText(new RegExp(expectedText)).length).toBeGreaterThan(0)
    expect(container.textContent).not.toMatch(/\b(recording|copying|missing|pending|converting|cleanup|cleanup_failed|failed)\b/)
    const retryBtn = screen.queryByRole('button', { name: '重试保存' })
    if (expectRetry) {
      expect(retryBtn).toBeEnabled()
      fireEvent.click(retryBtn!)
      await waitFor(() => expect(props.onRetryArchive).toHaveBeenCalledOnce())
    } else {
      expect(retryBtn).toBeNull()
    }
  })

  it.each([
    {
      label: 'active meeting with 2 saved tracks cannot merge before end',
      meetingState: 'active' as const,
      inputKind: 'live' as const,
      merged: undefined,
      trackStates: ['saved', 'saved'],
      expectCanMerge: false,
      expectedMergedText: null,
    },
    {
      label: 'ended audio_file import meeting with 2 saved tracks cannot merge',
      meetingState: 'ended' as const,
      inputKind: 'audio_file' as const,
      merged: undefined,
      trackStates: ['saved', 'saved'],
      expectCanMerge: false,
      expectedMergedText: null,
    },
    {
      label: 'ended live meeting while one track is still recording cannot merge',
      meetingState: 'ended' as const,
      inputKind: 'live' as const,
      merged: undefined,
      trackStates: ['saved', 'recording'],
      expectCanMerge: false,
      expectedMergedText: null,
    },
    {
      label: 'ended live meeting with merged_audio pending localizes state and hides duplicate merge button',
      meetingState: 'ended' as const,
      inputKind: 'live' as const,
      merged: { state: 'pending' },
      trackStates: ['saved', 'saved'],
      expectCanMerge: false,
      expectedMergedText: '等待合成…',
    },
    {
      label: 'ended live meeting with merged_audio merging hides merge button',
      meetingState: 'ended' as const,
      inputKind: 'live' as const,
      merged: { state: 'merging' },
      trackStates: ['saved', 'saved'],
      expectCanMerge: false,
      expectedMergedText: '正在合成…',
    },
    {
      label: 'ended live meeting with merged_audio failed without error string localizes and enables retry + merge',
      meetingState: 'ended' as const,
      inputKind: 'live' as const,
      merged: { state: 'failed' },
      trackStates: ['saved', 'partial'],
      expectCanMerge: true,
      expectedMergedText: '合成未完成',
    },
    {
      label: 'ended live meeting without merged_audio and 2 playable tracks allows manual merge',
      meetingState: 'ended' as const,
      inputKind: 'live' as const,
      merged: undefined,
      trackStates: ['saved', 'partial'],
      expectCanMerge: true,
      expectedMergedText: null,
    },
  ])('aligns canTriggerMerge and merged_audio localization with backend contract: $label', ({
    meetingState,
    inputKind,
    merged,
    trackStates,
    expectCanMerge,
    expectedMergedText,
  }) => {
    const props = buildFilesPaneProps({
      id: 'm-merge',
      title: '合成合轨核查会',
      state: meetingState,
      input_kind: inputKind,
      merged_audio: merged,
      recordings: trackStates.map((st, idx) => ({
        id: `rec-${idx}`,
        source: inputKind === 'audio_file' ? 'file' : idx % 2 === 0 ? 'system' : 'microphone',
        state: st,
      })),
    })
    const { container } = render(<MeetingFilesPane {...props} />)
    if (expectedMergedText) {
      expect(screen.getAllByText(new RegExp(expectedMergedText)).length).toBeGreaterThan(0)
    }
    expect(container.textContent).not.toMatch(/\b(pending|merging|failed|recording)\b/)
    const mergeBtn = screen.queryByRole('button', { name: '合成完整音频' })
    if (expectCanMerge) {
      expect(mergeBtn).toBeEnabled()
    } else {
      expect(mergeBtn).toBeNull()
    }
  })

  it.each([
    ['summary', '纪要文件未写入'],
    ['minutes_v2', '新版纪要文件未写入'],
    ['transcript', '转写文件未写入'],
  ] as const)('surfaces %s base_files save_failed and unlocks archive retry', (kind, expectedBanner) => {
    const props = buildFilesPaneProps({
      id: 'm-base',
      title: '合成文件失败会',
      state: 'ended',
      base_files: { [kind]: { state: 'save_failed' } },
    })
    render(<MeetingFilesPane {...props} />)
    expect(screen.getByText(new RegExp(expectedBanner))).toBeVisible()
    expect(screen.getByRole('button', { name: '重试保存' })).toBeEnabled()
  })
})

describe('P1-V1 & P2-03: MinutesWorkspace basis_stale decoupling and MinuteCard in-place prefill', () => {
  const basePage = {
    enabled: true,
    complete: true,
    revision: 3,
    run: 'run-3',
    section: 'focus',
    total: 1,
    state: 'complete',
    coverage: {},
    next_cursor: null,
    items: [
      {
        id: 'fact-1',
        kind: 'action',
        text: '周五前完成甲区合成联调验收。',
        status: 'assigned',
        fields: { condition: '样机自检通过后', scope: '甲区三号线' },
        roles: { assigned: '合成负责人甲' },
        source_refs: [
          {
            segment_id: 'seg-1',
            revision: 1,
            quote: '周五前把甲区联调验收做完。',
            relation: 'direct',
            confirmed_speaker: '合成发言人乙',
          },
        ],
      },
    ],
  }

  it('keeps prior facts readable and shows regenerate CTA when basis_stale is true on a completed projection', async () => {
    const api = vi.fn(async (path: string) =>
      path.endsWith('/runs') ? { state: 'pending' } : { ...basePage, basis_stale: true },
    )
    render(
      <MinutesWorkspace
        api={api as unknown as LocalApi}
        meetingId="m-stale"
        native={false}
        onLocate={vi.fn()}
      />,
    )
    expect(await screen.findByText('周五前完成甲区合成联调验收。')).toBeVisible()
    expect(screen.getByText(/原文已变更/)).toBeVisible()
    expect(screen.getByText(/转写或查证依据已更新；原有纪要仍可在下方查看/)).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '生成新版纪要' }))
    await waitFor(() =>
      expect(api).toHaveBeenCalledWith('/live/v2/meetings/m-stale/minutes/runs', {
        method: 'POST',
        body: {},
      }),
    )
  })

  it('continues 3s polling during pending/running regeneration even while basis_stale is true', async () => {
    vi.useFakeTimers()
    let calls = 0
    const api = vi.fn(async () => {
      calls += 1
      return calls >= 2
        ? { ...basePage, basis_stale: false, state: 'complete', revision: 4 }
        : { ...basePage, basis_stale: true, state: 'running' }
    })
    render(
      <MinutesWorkspace
        api={api as unknown as LocalApi}
        meetingId="m-poll"
        native={false}
        onLocate={vi.fn()}
      />,
    )
    await act(async () => {
      await Promise.resolve()
    })
    expect(screen.getByText(/本轮正在整理，展示上一版/)).toBeVisible()
    expect(calls).toBe(1)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3100)
    })
    expect(calls).toBe(2)
    expect(screen.getByText(/本版完整 · 第 4 版/)).toBeVisible()
  })

  it('sends confirm_resend: true when state is outcome_unknown alongside basis_stale: true', async () => {
    const api = vi.fn(async (path: string) =>
      path.endsWith('/runs')
        ? { state: 'pending' }
        : { ...basePage, basis_stale: true, state: 'outcome_unknown' },
    )
    render(
      <MinutesWorkspace
        api={api as unknown as LocalApi}
        meetingId="m-unknown"
        native={false}
        onLocate={vi.fn()}
      />,
    )
    expect(await screen.findByText('周五前完成甲区合成联调验收。')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '确认可能重复计费，重新生成' }))
    await waitFor(() =>
      expect(api).toHaveBeenCalledWith('/live/v2/meetings/m-unknown/minutes/runs', {
        method: 'POST',
        body: { confirm_resend: true },
      }),
    )
  })

  it.each([
    { field: 'condition', initial: '样机自检通过后', updated: '样机与网关双检通过后' },
    { field: 'text', initial: '周五前完成甲区合成联调验收。', updated: '周四前完成甲区合成联调验收。' },
    { field: 'scope', initial: '甲区三号线', updated: '甲区三号与四号线' },
    { field: 'assigned', initial: '合成负责人甲', updated: '合成负责人丙' },
    { field: 'status', initial: 'assigned', updated: 'accepted' },
  ])('prefills existing value in-place, shows 未修改/已修改 live feedback, and blocks unchanged submit for $field', async ({
    field,
    initial,
    updated,
  }) => {
    const api = vi.fn(async (path: string) =>
      path.endsWith('/events') ? { event_id: 'ev-1' } : basePage,
    )
    render(
      <MinutesWorkspace
        api={api as unknown as LocalApi}
        meetingId="m-edit"
        native={false}
        onLocate={vi.fn()}
      />,
    )
    fireEvent.click(await screen.findByRole('button', { name: '会后确认或更正' }))
    if (field !== 'condition') {
      fireEvent.change(screen.getByLabelText('仅修改此项'), { target: { value: field } })
    }
    const input = screen.getByLabelText('确认内容') as HTMLInputElement | HTMLSelectElement
    expect(input.value).toBe(initial)
    expect(screen.getByText('未修改')).toBeVisible()
    expect(screen.getByRole('button', { name: '确认本项' })).toBeDisabled()

    fireEvent.change(input, { target: { value: updated } })
    expect(screen.getByText('已修改')).toBeVisible()
    const submitBtn = screen.getByRole('button', { name: '确认本项' })
    expect(submitBtn).toBeEnabled()
    fireEvent.click(submitBtn)
    await waitFor(() =>
      expect(api).toHaveBeenCalledWith(
        '/live/v2/meetings/m-edit/minutes/events',
        expect.objectContaining({
          method: 'POST',
          body: expect.objectContaining({
            action: 'confirm',
            fact_id: 'fact-1',
            field,
            value: updated,
            expected_revision: 3,
          }),
        }),
      ),
    )
  })

  it('prefills confirmed_speaker when selecting a quote in speaker confirmation mode', async () => {
    const api = vi.fn(async (path: string) =>
      path.endsWith('/events') ? { event_id: 'ev-2' } : basePage,
    )
    render(
      <MinutesWorkspace
        api={api as unknown as LocalApi}
        meetingId="m-spk"
        native={false}
        onLocate={vi.fn()}
      />,
    )
    fireEvent.click(await screen.findByRole('button', { name: '会后确认或更正' }))
    fireEvent.change(screen.getByLabelText('仅修改此项'), { target: { value: 'speaker' } })
    fireEvent.change(screen.getByLabelText('依据的原话'), { target: { value: '0' } })
    const input = screen.getByLabelText('确认内容') as HTMLInputElement
    expect(input.value).toBe('合成发言人乙')
    expect(screen.getByText('未修改')).toBeVisible()
    expect(screen.getByRole('button', { name: '确认本项' })).toBeDisabled()
    fireEvent.change(input, { target: { value: '本人' } })
    expect(screen.getByText('已修改')).toBeVisible()
    expect(screen.getByRole('button', { name: '确认本项' })).toBeEnabled()
  })
})

describe('P2-02 / Seam-3: api.ts speaker-local loopback fence and no-store guard', () => {
  it.each([
    '/live/v2/speaker-local/settings',
    '/live/v2/speaker-local/profiles',
    '/live/v2/meetings/m-synthetic/speaker-local',
    '/live/v2/meetings/m-synthetic/speaker-local/label',
  ])('blocks non-loopback requests before fetch and enforces no-store on loopback: %s', async (route) => {
    const fetchSpy = vi.fn(async () => Response.json({ ok: true }))
    vi.stubGlobal('fetch', fetchSpy)
    const originalLocation = window.location

    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, hostname: 'remote.example.invalid' },
    })
    try {
      const client = createApiClient({ getToken: () => 'synthetic-token', getAuthGeneration: () => 1 })
      await expect(client(route)).rejects.toMatchObject({
        name: 'ApiError',
        status: 403,
      } satisfies Partial<ApiError>)
      expect(fetchSpy).not.toHaveBeenCalled()
    } finally {
      Object.defineProperty(window, 'location', {
        configurable: true,
        value: originalLocation,
      })
    }

    const localClient = createApiClient({ getToken: () => 'synthetic-token', getAuthGeneration: () => 1 })
    await localClient(route)
    expect(fetchSpy).toHaveBeenCalledTimes(1)
    const [, init] = fetchSpy.mock.calls[0] as unknown as [string, RequestInit]
    expect(init.cache).toBe('no-store')
    expect(init.redirect).toBe('error')
    expect((init.headers as Record<string, string>)['Cache-Control']).toBe('no-store')
  })
})

describe('P2-04: Async stale-response & zombie polling guards', () => {
  it('ignores late failure from previous material after switching to another material in MaterialsView', async () => {
    let rejectFirst: (err: Error) => void = () => {}
    const fetchArtifact = vi.fn((id: string) => {
      if (id === 'mat-a') {
        return new Promise<{ content?: string }>((_, reject) => {
          rejectFirst = reject
        })
      }
      return Promise.resolve({ content: '资料乙的合成正文内容。' })
    })
    const materials: MaterialItem[] = [
      { id: 'mat-a', meeting_id: 'm1', title: '合成资料甲', state: 'saved', updated_at: 20 },
      { id: 'mat-b', meeting_id: 'm1', title: '合成资料乙', state: 'saved', updated_at: 10 },
    ]
    render(
      <MaterialsView
        meetings={[{ id: 'm1', title: '合成会议一', state: 'ended' }]}
        materials={materials}
        searchQuery=""
        fetchArtifact={fetchArtifact}
        onOpenInMeeting={vi.fn()}
      />,
    )
    expect(fetchArtifact).toHaveBeenCalledWith('mat-a')
    fireEvent.click(screen.getByText('合成资料乙'))
    expect(await screen.findByText('资料乙的合成正文内容。')).toBeVisible()

    await act(async () => {
      rejectFirst(new Error('旧资料读取超时'))
      await Promise.resolve()
    })
    expect(screen.getByText('资料乙的合成正文内容。')).toBeVisible()
    expect(screen.queryByText('旧资料读取超时')).toBeNull()
  })

  it('does not resurrect 450ms speech probe polling when cancelled while a status poll is in-flight', async () => {
    vi.useFakeTimers()
    let resolveInFlightPoll: (val: { status: string }) => void = () => {}
    let getPollCount = 0
    const api = vi.fn(async (path: string, opts?: { method?: string }) => {
      if (path === '/live/v2/settings/speech/tests' && opts?.method === 'POST') {
        return { test_id: 'probe-1' }
      }
      if (path === '/live/v2/settings/speech/tests/probe-1' && opts?.method === 'DELETE') {
        return { cancelled: true }
      }
      if (path === '/live/v2/settings/speech/tests/probe-1') {
        getPollCount += 1
        return new Promise<{ status: string }>((resolve) => {
          resolveInFlightPoll = resolve
        })
      }
      throw new Error(`unexpected path: ${path}`)
    })
    const settings: ServiceSettingsResponse = {
      editable: true,
      revision: 1,
      speech: {
        live_provider: 'apple_local',
        file_provider: 'apple_local',
        fallback_to_apple: true,
        custom_hotwords: [],
        providers: {
          dashscope: {
            base_url: 'https://dashscope.example.invalid/api-ws/v1/inference',
            live_model: 'paraformer-realtime-v2',
            file_model: 'paraformer-v2',
            api_key_configured: true,
          },
        },
      },
    } as unknown as ServiceSettingsResponse

    render(
      <AudioSettingsTab
        api={api as never}
        settings={settings}
        isOwner={true}
        nativeAvailable={true}
        nativeState={{ ready: true } as NativeState}
        onSettingsUpdated={vi.fn()}
        onReload={vi.fn()}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: /测试实时转写/ }))
    await act(async () => {
      await Promise.resolve()
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(460)
    })
    expect(getPollCount).toBe(1)

    fireEvent.click(screen.getByRole('button', { name: '取消本次测试' }))
    await act(async () => {
      resolveInFlightPoll({ status: 'running' })
      await Promise.resolve()
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000)
    })
    expect(getPollCount).toBe(1)
  })

  it('guards MemoryFeedbackDialog against late resolution after dialog closes', async () => {
    let rejectLoad: (err: Error) => void = () => {}
    const api = vi.fn(
      () =>
        new Promise((_, reject) => {
          rejectLoad = reject
        }),
    )
    const view = render(
      <MemoryFeedbackDialog
        open={true}
        onOpenChange={vi.fn()}
        target={{ meetingId: 'm1', surface: 'summary' }}
        api={api as never}
        onSubmitted={vi.fn()}
      />,
    )
    view.rerender(
      <MemoryFeedbackDialog
        open={false}
        onOpenChange={vi.fn()}
        target={{ meetingId: 'm1', surface: 'summary' }}
        api={api as never}
        onSubmitted={vi.fn()}
      />,
    )
    await act(async () => {
      rejectLoad(new Error('迟到的设置读取异常'))
      await Promise.resolve()
    })
    expect(screen.queryByText('迟到的设置读取异常')).toBeNull()
  })
})

describe('P2-05 & P3-1: ImportAudioDialog permission prefill, searchRecipient bounce reset, and ClaimAuditPane tokens', () => {
  const modelA = { recipient_id: 'a'.repeat(64), name: '合成模型甲', base_url: 'https://model.invalid/v1' }
  const search1 = { recipient_id: 'c'.repeat(64), name: '合成搜索一', base_url: 'https://search.invalid/a' }
  const search2 = { recipient_id: 'd'.repeat(64), name: '合成搜索二', base_url: 'https://search.invalid/b' }

  it('prefills existing meeting permissions for unbound active audio_file import and preserves them across file pick', async () => {
    const onImport = vi.fn().mockResolvedValue(undefined)
    const initialPermissions = {
      model: true,
      model_recipient: modelA.recipient_id,
      search: true,
      search_recipient: search1.recipient_id,
      auto_search: true,
    }
    const baseProps = {
      open: true,
      onOpenChange: vi.fn(),
      settings: null,
      recipient: modelA,
      searchRecipient: search1,
      initialPermissions,
      nativeAvailable: true,
      retranscribeMeetingTitle: '待导入合成会议',
      onImport,
    }
    const view = render(<ImportAudioDialog {...baseProps} nativeState={{ fileModelState: 'installed' } as NativeState} />)
    expect(screen.getByLabelText(/允许本场转写发送到文字模型/)).toBeChecked()
    expect(screen.getByLabelText(/允许自动检索公开资料/)).toBeChecked()

    view.rerender(
      <ImportAudioDialog
        {...baseProps}
        nativeState={{
          fileModelState: 'installed',
          audioFile: { id: 'f-1', digest: 'e'.repeat(64), name: 'synthetic.wav', durationMS: 2000, bytes: 512 },
        } as NativeState}
      />,
    )
    expect(screen.getByLabelText(/允许本场转写发送到文字模型/)).toBeChecked()
    expect(screen.getByLabelText(/允许自动检索公开资料/)).toBeChecked()
    fireEvent.click(screen.getByText('导入并转写'))
    await waitFor(() =>
      expect(onImport).toHaveBeenCalledWith(
        expect.objectContaining({
          allowModel: true,
          modelRecipient: modelA.recipient_id,
          allowSearch: true,
          searchRecipient: search1.recipient_id,
        }),
      ),
    )
  })

  it('clears approvedSearch when searchRecipient bounces A -> B -> A in StartMeetingDialog and fresh ImportAudioDialog', () => {
    const startProps = {
      open: true,
      onOpenChange: vi.fn(),
      onCreate: vi.fn(),
      settings: null,
      nativeAvailable: false,
      defaultAudioSource: 'system' as const,
      recipient: modelA,
    }
    const startView = render(<StartMeetingDialog {...startProps} searchRecipient={search1} />)
    fireEvent.click(screen.getByLabelText(/允许本场转写发送到文字模型/))
    const startSearch = screen.getByLabelText(/允许向搜索服务发送公开检索词/)
    fireEvent.click(startSearch)
    expect(startSearch).toBeChecked()
    startView.rerender(<StartMeetingDialog {...startProps} searchRecipient={search2} />)
    expect(startSearch).not.toBeChecked()
    startView.rerender(<StartMeetingDialog {...startProps} searchRecipient={search1} />)
    expect(startSearch).not.toBeChecked()
    cleanup()

    const importProps = {
      open: true,
      onOpenChange: vi.fn(),
      onImport: vi.fn(),
      settings: null,
      nativeAvailable: true,
      nativeState: {
        fileModelState: 'installed',
        audioFile: { id: 'f-2', digest: 'f'.repeat(64), name: 'demo.wav', durationMS: 1000, bytes: 128 },
      } as NativeState,
      recipient: modelA,
    }
    const importView = render(<ImportAudioDialog {...importProps} searchRecipient={search1} />)
    fireEvent.click(screen.getByLabelText(/允许本场转写发送到文字模型/))
    const importSearch = screen.getByLabelText(/允许自动检索公开资料/)
    fireEvent.click(importSearch)
    expect(importSearch).toBeChecked()
    importView.rerender(<ImportAudioDialog {...importProps} searchRecipient={search2} />)
    expect(importSearch).not.toBeChecked()
    importView.rerender(<ImportAudioDialog {...importProps} searchRecipient={search1} />)
    expect(importSearch).not.toBeChecked()
  })

  it('uses defined accent-soft / accent-ring CSS variables on promoted ClaimAuditPane badge', () => {
    const doc: ClaimAuditDocument = {
      meeting_id: 'm-audit',
      state: 'completed',
      generation: 1,
      p0_count: 1,
      p1_count: 0,
      items: [
        {
          id: 'item-1',
          tier: 'P0',
          route: 'public',
          disposition: 'promoted',
          promoted_question_id: 'q-1',
          title: '合成技术参数待核实',
          why_risky: '口述口径不一致',
          verify_prompt: '核对公开标准文本',
          source_refs: [{ segment_id: 's1', revision: 1, quote: '合成引文' }],
        },
      ],
    } as unknown as ClaimAuditDocument

    render(
      <ClaimAuditPane
        meeting={{
          id: 'm-audit',
          title: '合成审校会',
          state: 'ended',
          permissions: { model: true, search: false, auto_search: false },
        }}
        capabilities={{ model_enabled: true }}
        doc={doc}
        loading={false}
        error={null}
        hasTranscript={true}
        onRunAudit={vi.fn().mockResolvedValue(undefined)}
        onRetryLoad={vi.fn()}
        onItemAction={vi.fn().mockResolvedValue(undefined)}
        onPromoteItem={vi.fn()}
        onInspectSource={vi.fn()}
        onSelectQuestion={vi.fn()}
        onOpenPermissions={vi.fn()}
        onNotify={vi.fn()}
      />,
    )
    const promotedBadge = screen.getByText('已转查证')
    expect(promotedBadge.className).toContain('bg-[var(--accent-soft)]')
    expect(promotedBadge.className).toContain('border-[var(--accent-ring)]')
    expect(promotedBadge.className).not.toContain('--accent-bg')
    expect(promotedBadge.className).not.toContain('--accent-line')
  })
})
