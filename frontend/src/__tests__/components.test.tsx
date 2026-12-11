import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { App } from '../App'
import { MeetingView } from '../components/meeting/MeetingView'
import { MeetingFilesPane } from '../components/meeting/MeetingFilesPane'
import { Sidebar } from '../components/layout/Sidebar'
import { DossierPane } from '../components/meeting/DossierPane'
import { TranscriptPane } from '../components/meeting/TranscriptPane'
import { AudioSettingsTab, parseCustomHotwordInput } from '../components/settings/AudioSettingsTab'
import { MemorySettingsTab } from '../components/settings/MemorySettingsTab'
import { SettingsView } from '../components/settings/SettingsView'
import { SummaryRevisionDialog } from '../components/dialogs/ContentDialogs'
import { VeraChatView } from '../components/views/VeraChatView'
import { DeleteMeetingDialog } from '../components/dialogs/MeetingDialogs'
import {
  resolveBackgroundLiveMeeting,
  shouldPromptSwitchMeeting,
} from '../lib/navigation'
import type {
  MeetingRecord,
  MeetingSnapshot,
  NativeState,
  QuestionRecord,
  ServiceSettingsResponse,
  SummaryRevisionsResponse,
} from '../lib/types'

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

function buildMeetingViewProps(
  snapshot: MeetingSnapshot,
  nativeState: NativeState | null,
  overrides: Partial<React.ComponentProps<typeof MeetingView>> = {},
): React.ComponentProps<typeof MeetingView> {
  return {
    snapshot,
    loading: false,
    isOwner: true,
    nativeAvailable: true,
    nativeState,
    liveSpeechProvider: 'apple_local',
    fileSpeechProvider: 'qwen_local',
    layout: 'a',
    effectiveTheme: 'light',
    serverOffsetMs: 0,
    nowMs: 1_765_000_000_000,
    meetingTab: 'transcript',
    detailTab: 'answer',
    queueFilter: 'all',
    selectedQuestionId: null,
    selectedDocContent: null,
    selectedDocLoading: false,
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
    searchFilter: 'all',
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
    onInspectSegmentById: vi.fn(),
    onLocateSegment: vi.fn(),
    onAddUtterance: vi.fn().mockResolvedValue(undefined),
    onOpenQuestionDialog: vi.fn(),
    onOpenPublicQueryDialog: vi.fn(),
    onQuestionAction: vi.fn().mockResolvedValue(undefined),
    onMemoryEntryAction: vi.fn().mockResolvedValue(undefined),
    onStartListening: vi.fn(),
    onStopListening: vi.fn(),
    onToggleResearchAutomation: vi.fn().mockResolvedValue(undefined),
    onRetryCoordinator: vi.fn().mockResolvedValue(undefined),
    onDetectionTaskAction: vi.fn().mockResolvedValue(undefined),
    onRunDemo: vi.fn().mockResolvedValue(undefined),
    onRevokeSpeech: vi.fn().mockResolvedValue(undefined),
    onOpenPermissionsDialog: vi.fn(),
    onOpenMeetingInfoDialog: vi.fn(),
    onOpenActivityDialog: vi.fn(),
    onOpenEndMeetingDialog: vi.fn(),
    onOpenSummaryRevisionDialog: vi.fn(),
    onOpenSummaryFeedbackDialog: vi.fn(),
    onOpenMeetingFolder: vi.fn(),
    onOpenAudioSettings: vi.fn(),
    onOpenSettings: vi.fn(),
    onOpenFilePreview: vi.fn().mockResolvedValue(undefined),
    onCloseFilePreview: vi.fn(),
    onDownloadTranscript: vi.fn().mockResolvedValue(undefined),
    onRetryArchive: vi.fn().mockResolvedValue(undefined),
    onRegenerateSummary: vi.fn().mockResolvedValue(undefined),
    onMergeAudio: vi.fn().mockResolvedValue(undefined),
    onOpenRecording: vi.fn(),
    onRetranscribeRecording: vi.fn(),
    onContinueImport: vi.fn(),
    onRestartImport: vi.fn(),
    onSearchFilterChange: vi.fn(),
    onLoadMoreSearch: vi.fn(),
    onCloseFullSearch: vi.fn(),
    ...overrides,
  }
}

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

describe('MeetingFilesPane business invariants', () => {
  it('shows manual 合成完整音频 button for legacy dual-track meeting and triggers POST callback', async () => {
    const onMergeAudio = vi.fn().mockResolvedValue(undefined)
    const onOpenFolder = vi.fn()
    const meeting: MeetingRecord = {
      id: 'm-legacy',
      title: '双轨历史会议',
      state: 'ended',
      recordings: [
        { id: 'r1', source: 'system', state: 'saved', duration_ms: 120000 },
        { id: 'r2', source: 'microphone', state: 'saved', duration_ms: 118000 },
      ],
    }

    render(
      <MeetingFilesPane
        meeting={meeting}
        isOwner={true}
        nativeAvailable={true}
        previewKind={null}
        previewTitle=""
        previewContent={null}
        previewLoading={false}
        onOpenFolder={onOpenFolder}
        onOpenPreview={vi.fn().mockResolvedValue(undefined)}
        onClosePreview={vi.fn()}
        onDownloadTranscript={vi.fn().mockResolvedValue(undefined)}
        onRetryArchive={vi.fn().mockResolvedValue(undefined)}
        onRegenerateSummary={vi.fn().mockResolvedValue(undefined)}
        onMergeAudio={onMergeAudio}
        onOpenRecording={vi.fn()}
        onRetranscribeRecording={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
        onOpenSummaryFeedback={vi.fn()}
      />,
    )

    const mergeBtn = screen.getByRole('button', { name: '合成完整音频' })
    fireEvent.click(mergeBtn)
    await waitFor(() => expect(onMergeAudio).toHaveBeenCalledTimes(1))

    // Open folder works even before files exist
    fireEvent.click(screen.getByRole('button', { name: /打开文件夹/ }))
    expect(onOpenFolder).toHaveBeenCalledTimes(1)
  })
})

describe('SummaryRevisionDialog prefill, live diff, restore, save, and withdraw', () => {
  it('prefills original text, renders live diff, restores original, and saves PUT revision', async () => {
    const originalText = '要求补充千问4 Max、GPT-5.4测试。'
    const listing: SummaryRevisionsResponse = {
      summary_version: 'a'.repeat(64),
      points: [{ anchor: 'minutes-1', section: 'topics', text: originalText, revision: 0 }],
      revisions: [],
    }
    const calls: Array<{ path: string; opts?: unknown }> = []
    const api = vi.fn(async (path: string, opts?: unknown) => {
      calls.push({ path, opts })
      if (!opts) return listing
      return { anchor: 'minutes-1', revision: 1 }
    })
    const onSaved = vi.fn()
    const onOpenChange = vi.fn()

    render(
      <SummaryRevisionDialog
        open={true}
        onOpenChange={onOpenChange}
        meetingId="m-1207"
        api={api as never}
        onSaved={onSaved}
      />,
    )

    const textarea = await screen.findByLabelText('修订内容')
    expect(textarea).toHaveValue(originalText)
    expect(screen.getByText('未改动')).toBeInTheDocument()
    const saveBtn = screen.getByRole('button', { name: '保存修订' })
    expect(saveBtn).toBeDisabled()

    // Edit text -> live diff updates & save enables
    const edited = '要求补充千问4 Max、Claude 4.5测试。'
    fireEvent.change(textarea, { target: { value: edited } })
    expect(screen.getByText('已修改')).toBeInTheDocument()
    expect(saveBtn).toBeEnabled()

    // Restore original works
    const restoreBtn = screen.getByRole('button', { name: /恢复原文/ })
    fireEvent.click(restoreBtn)
    expect(textarea).toHaveValue(originalText)
    expect(saveBtn).toBeDisabled()

    // Edit again and save
    fireEvent.change(textarea, { target: { value: edited } })
    fireEvent.click(saveBtn)
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1))
    expect(calls.some((c) => c.path.includes('/summary-revisions/minutes-1'))).toBe(true)
  })
})

describe('P0 backend contract regressions (nested result, delete confirmation, revised summary withdraw)', () => {
  it('renders nested question.result brief, answer, claims, sources, and error_details in DossierPane', () => {
    const q: QuestionRecord = {
      id: 'q-nested',
      version: 2,
      title: '验收口径按工单还是请求数？',
      state: 'completed',
      artifact_id: 'doc-1',
      result: {
        evidence_status: 'supported',
        brief: {
          short_answer: '按唯一工单编号统计，同一工单多次重试计为一单。',
          key_points: [{ text: '见《试点验收方案》§3.2' }],
        },
        answer: '正式口径以唯一工单编号作为分母。',
        claims: [{ text: '唯一工单口径', source_id: 's1', quote: '以唯一工单编号作为统计单位' }],
        sources: [{ id: 's1', title: '试点验收方案 v2.4', url: 'https://example.com/spec' }],
      },
      memory_used: [{ id: 'mem-1', subject: '试点验收', key: '分母口径', text: '按唯一工单计' }],
    }

    render(
      <DossierPane
        question={q}
        document={null}
        documentContent={null}
        documentLoading={false}
        detailTab="answer"
        showBackButton={false}
        effectiveTheme="light"
        serverOffsetMs={0}
        nowMs={Date.now()}
        onBack={vi.fn()}
        onDetailTabChange={vi.fn()}
        onLocateSegment={vi.fn()}
        onInspectTranscriptSource={vi.fn()}
        onQuestionAction={vi.fn().mockResolvedValue(undefined)}
        onEditQuestion={vi.fn()}
        onSetPublicQuery={vi.fn()}
        onMemoryEntryAction={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    expect(screen.getByText(/按唯一工单编号统计/)).toBeInTheDocument()
    expect(screen.getByText(/正式口径以唯一工单编号作为分母/)).toBeInTheDocument()
    expect(screen.getByText(/以唯一工单编号作为统计单位/)).toBeInTheDocument()
    expect(screen.getByText('有来源支持')).toBeInTheDocument()
  })

  it('DeleteMeetingDialog sends meeting id as confirmation and displays real deletion counts', async () => {
    const meeting: MeetingRecord = { id: 'wb-del-123', title: '待删除会议', state: 'ended' }
    const fetchDeletionPreview = vi.fn().mockResolvedValue({
      id: 'wb-del-123',
      file_count: 5,
      question_count: 2,
      segment_count: 14,
      audio_busy: false,
    })
    const onDelete = vi.fn().mockResolvedValue(undefined)

    render(
      <DeleteMeetingDialog
        open={true}
        onOpenChange={vi.fn()}
        meeting={meeting}
        fetchDeletionPreview={fetchDeletionPreview}
        onDelete={onDelete}
      />,
    )

    expect(await screen.findByText(/14 条转写.*2 个查证问题.*5 份/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '删除会议及全部文件' }))
    await waitFor(() => expect(onDelete).toHaveBeenCalledWith('wb-del-123', 'wb-del-123'))
  })

  it('SummaryRevisionDialog lists already-revised anchors so user can edit or withdraw them', async () => {
    const listing: SummaryRevisionsResponse = {
      summary_version: 'b'.repeat(64),
      points: [],
      revisions: [
        {
          anchor: 'minutes-abcdef1234567890abcdef12',
          revision: 1,
          section: 'topics',
          text: '已修订后的讨论要点',
          current_basis: true,
        },
      ],
    }
    const api = vi.fn(async (_path: string, opts?: { method?: string }) => {
      if (!opts) return listing
      return { withdrawn: true }
    })
    const onSaved = vi.fn()

    render(
      <SummaryRevisionDialog
        open={true}
        onOpenChange={vi.fn()}
        meetingId="m-rev"
        api={api as never}
        onSaved={onSaved}
      />,
    )

    const textarea = await screen.findByLabelText('修订内容')
    expect(textarea).toHaveValue('已修订后的讨论要点')
    fireEvent.click(screen.getByRole('button', { name: '撤回修订' }))
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1))
  })

  it('renders Qwen3-ASR lifecycle states without 本机高精度 suffix and saves pure-local provider switches cleanly', async () => {
    const baseSettings: ServiceSettingsResponse = {
      revision: 1,
      editable: true,
      speech: {
        live_provider: 'apple_local',
        file_provider: 'apple_local',
        fallback_to_apple: true,
        providers: { dashscope: {}, deepseek: {} },
        verification: { dashscope: {}, deepseek: {} },
      },
    }
    const downloadingNative: NativeState = {
      ready: true,
      modelState: 'installed',
      fileModelState: 'installed',
      qwenModel: {
        status: 'downloading',
        supportedArchitecture: true,
        downloadedBytes: 1233928251,
        totalBytes: 2467856503,
        speedBytesPerSec: 41943040,
        activeSourceLabel: '国内加速镜像',
      },
    }

    const savedBodies: Array<Record<string, unknown>> = []
    const api = vi.fn(async (_path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
      if (opts?.method === 'PUT' && opts.body) {
        savedBodies.push(opts.body)
        return {
          ...baseSettings,
          revision: 2,
          speech: {
            ...baseSettings.speech,
            live_provider: String(opts.body.live_provider),
            file_provider: String(opts.body.file_provider),
          },
        }
      }
      return baseSettings
    })

    const { rerender, container } = render(
      <AudioSettingsTab
        api={api as never}
        settings={baseSettings}
        isOwner={true}
        nativeAvailable={true}
        nativeState={downloadingNative}
        onSettingsUpdated={vi.fn()}
        onReload={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    expect(screen.getByText('Qwen3-ASR')).toBeInTheDocument()
    expect(container.textContent).not.toContain('本机高精度')
    expect(screen.getByText(/1\.23 GB \/ 2\.47 GB \(50%\).*40\.0 MB\/s.*国内加速镜像/)).toBeInTheDocument()

    const installedNative: NativeState = {
      ...downloadingNative,
      qwenModel: {
        status: 'installed',
        supportedArchitecture: true,
        downloadedBytes: 2467856503,
        totalBytes: 2467856503,
        probe: {
          status: 'passed',
          elapsedMS: 474,
          peakMemoryMB: 3490,
          text: '真实交互语音转写完整识别',
        },
      },
    }

    rerender(
      <AudioSettingsTab
        api={api as never}
        settings={baseSettings}
        isOwner={true}
        nativeAvailable={true}
        nativeState={installedNative}
        onSettingsUpdated={vi.fn()}
        onReload={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    expect(screen.getByText(/自检通过 · 474 ms · 峰值 3490 MB/)).toBeInTheDocument()
    const liveSelect = screen.getByLabelText('实时会议') as HTMLSelectElement
    fireEvent.change(liveSelect, { target: { value: 'qwen_local' } })
    fireEvent.click(screen.getByRole('button', { name: '保存并使用' }))

    await waitFor(() => expect(savedBodies.length).toBe(1))
    expect(savedBodies[0].live_provider).toBe('qwen_local')
    expect('provider' in savedBodies[0]).toBe(false)
  })

  it('renders dual-pass pending_refinement, disputed segments, and PR #43 local failure diagnostics', () => {
    render(
      <TranscriptPane
        meeting={{ id: 'm1', title: '评审会', state: 'active' }}
        effectiveTheme="light"
        segments={[
          {
            id: 's1',
            segment_id: 's1',
            revision: 1,
            source: 'microphone',
            text: '我们先看海若大模型推理吞吐指标。',
            asr_state: 'pending_refinement',
          },
          {
            id: 's2',
            segment_id: 's2',
            revision: 2,
            source: 'system',
            text: '吞吐按每秒 token 计。',
            transcript_disputed: true,
          },
        ]}
        questions={[]}
        hasMoreOlder={false}
        showingOlderPage={false}
        loadingOlder={false}
        followLatest={true}
        focusedSegmentId={null}
        selectedQuestionId={null}
        isListening={true}
        onFollowLatestChange={vi.fn()}
        onLoadOlder={vi.fn()}
        onReturnToLatest={vi.fn()}
        onInspectSegment={vi.fn()}
        onSelectQuestion={vi.fn()}
        onAddUtterance={vi.fn().mockResolvedValue(undefined)}
        onOpenQuestionFromComposer={vi.fn()}
      />,
    )

    expect(screen.getByText('精修中')).toBeInTheDocument()
    expect(screen.getByText('转写有分歧 · 查看依据')).toBeInTheDocument()

    render(
      <DossierPane
        question={{
          id: 'q-stale',
          version: 3,
          title: '推理延迟上限是多少？',
          state: 'failed',
          stage: 'context_invalid',
          error_details: {
            label: '发言依据已更正',
            message: '查证期间相关原话连续更新，已停止自动重查。',
            suggestion: '确认最新转写稳定后，可手动重试此问题。',
          },
        }}
        document={null}
        documentContent={null}
        documentLoading={false}
        detailTab="answer"
        showBackButton={false}
        effectiveTheme="light"
        serverOffsetMs={0}
        nowMs={Date.now()}
        onBack={vi.fn()}
        onDetailTabChange={vi.fn()}
        onLocateSegment={vi.fn()}
        onInspectTranscriptSource={vi.fn()}
        onQuestionAction={vi.fn().mockResolvedValue(undefined)}
        onEditQuestion={vi.fn()}
        onSetPublicQuery={vi.fn()}
        onMemoryEntryAction={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    expect(screen.getByText('发言依据已更正')).toBeInTheDocument()
    expect(screen.getByText('查证期间相关原话连续更新，已停止自动重查。')).toBeInTheDocument()
  })
})

describe('Audio-file import startup race fence and MeetingView lifecycle parity', () => {
  it('renders localized processing progress, 停止导入 controls, and zero raw English states or 开始收听', () => {
    const onStopListening = vi.fn()
    const snapshot: MeetingSnapshot = {
      meeting: {
        id: 'wb-import-active',
        title: '季度技术复盘录音',
        state: 'active',
        data_scope: 'real',
        input_kind: 'audio_file',
        created_at: 1_765_000_000,
        audio_import: {
          import_id: 'imp-1',
          file_name: 'review-session.m4a',
          state: 'processing',
          provider: 'qwen_local',
          processed_ms: 90_000,
          duration_ms: 180_000,
        },
      },
      segments: [],
      questions: [],
      documents: [],
      capabilities: { model_enabled: true },
    }
    const nativeState: NativeState = {
      ready: true,
      captureState: 'importing',
      meetingId: 'wb-import-active',
      inputKind: 'audio_file',
    }

    const { container } = render(
      <MeetingView {...buildMeetingViewProps(snapshot, nativeState, { onStopListening })} />,
    )

    expect(screen.getByText(/音频导入：review-session\.m4a · 正在转写/)).toBeInTheDocument()
    expect(screen.getByText('01:30 / 03:00（50%）')).toBeInTheDocument()
    expect(screen.getByText('选定的音频文件')).toBeInTheDocument()
    expect(screen.getByText('Qwen3-ASR')).toBeInTheDocument()
    expect(screen.getByText('正在识别音频，转写结果会逐段出现在这里。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /开始收听/ })).not.toBeInTheDocument()
    expect(container.textContent).not.toContain('processing')

    const stopButtons = screen.getAllByRole('button', { name: '停止导入' })
    expect(stopButtons.length).toBeGreaterThanOrEqual(1)
    fireEvent.click(stopButtons[0])
    expect(onStopListening).toHaveBeenCalledTimes(1)
  })

  it('surfaces pre-registration native import failure on an unbound audio_file meeting', () => {
    const onRestartImport = vi.fn()
    const snapshot: MeetingSnapshot = {
      meeting: {
        id: 'wb-import-unregistered',
        title: '未启动导入会议',
        state: 'active',
        data_scope: 'real',
        input_kind: 'audio_file',
        created_at: 1_765_000_000,
      },
      segments: [],
      questions: [],
      documents: [],
      capabilities: { model_enabled: true },
    }
    const nativeState: NativeState = {
      ready: true,
      captureState: 'error',
      captureFinish: 'failed',
      captureFinishMeetingId: 'wb-import-unregistered',
      audioFileError: '会议已切换，请重新导入。',
      status: '导入失败：会议已切换，请重新导入。',
    }

    render(
      <MeetingView {...buildMeetingViewProps(snapshot, nativeState, { onRestartImport })} />,
    )

    expect(screen.getByText('会议已切换，请重新导入。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /开始收听/ })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '重新选择音频' }))
    expect(onRestartImport).toHaveBeenCalledTimes(1)
  })

  it('computes cloud breakpoint resume eligibility for dashscope while keeping qwen_local non-resumable', () => {
    const onContinueImport = vi.fn()
    const cloudFailedSnapshot: MeetingSnapshot = {
      meeting: {
        id: 'wb-cloud-failed',
        title: '云端断点续传测试',
        state: 'active',
        data_scope: 'real',
        input_kind: 'audio_file',
        created_at: 1_765_000_000,
        recordings: [
          {
            id: 'imp-cloud:file',
            epoch: 'imp-cloud',
            source: 'file',
            state: 'saved',
            duration_ms: 300_000,
          },
        ],
        audio_import: {
          import_id: 'imp-cloud',
          file_name: 'cloud-meeting.m4a',
          state: 'failed',
          provider: 'dashscope',
          processed_ms: 75_000,
          failed_at_ms: 75_000,
          duration_ms: 300_000,
          error: '语音服务响应超时',
        },
      },
      segments: [],
      questions: [],
      documents: [],
      capabilities: { model_enabled: true },
    }

    const { rerender, container } = render(
      <MeetingView {...buildMeetingViewProps(cloudFailedSnapshot, null, { onContinueImport })} />,
    )

    expect(screen.getByText(/音频导入：cloud-meeting\.m4a · 导入失败/)).toBeInTheDocument()
    expect(container.textContent).not.toContain('failed')
    const resumeBtn = screen.getByRole('button', { name: '继续导入（从 01:15）' })
    fireEvent.click(resumeBtn)
    expect(onContinueImport).toHaveBeenCalledTimes(1)

    const localFailedSnapshot: MeetingSnapshot = {
      ...cloudFailedSnapshot,
      meeting: {
        ...cloudFailedSnapshot.meeting,
        audio_import: {
          ...cloudFailedSnapshot.meeting.audio_import,
          provider: 'qwen_local',
        },
      },
    }
    rerender(
      <MeetingView {...buildMeetingViewProps(localFailedSnapshot, null, { onContinueImport })} />,
    )
    expect(screen.queryByRole('button', { name: /继续导入/ })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '重新选择音频' })).toBeInTheDocument()
  })

  it('commits #meeting-select.value synchronously before postNative(importAudioFile) fires', async () => {
    const previousHash = window.location.hash
    const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__
    const previousNative = window.__ZSJH_NATIVE__
    const previousWebkit = window.webkit
    const originalFetch = globalThis.fetch

    window.location.hash = '#meetings'
    window.__ZSJH_WORKBENCH_ACCESS__ = 'test-owner-token'
    window.__ZSJH_NATIVE__ = {
      ready: true,
      captureState: 'idle',
      modelState: 'installed',
      fileModelState: 'installed',
      canImport: true,
      speechLiveProvider: 'apple_local',
      speechFileProvider: 'apple_local',
      audioFile: {
        id: 'native-file-42',
        name: 'architecture-review.m4a',
        durationMS: 240_000,
        bytes: 4_194_304,
        digest: 'c'.repeat(64),
      },
    }

    const postedMessages: Array<{ msg: Record<string, unknown>; selectValueAtPost: string }> = []
    window.webkit = {
      messageHandlers: {
        workbench: {
          postMessage: (msg: Record<string, unknown>) => {
            const selectEl = document.getElementById('meeting-select') as HTMLSelectElement | null
            postedMessages.push({
              msg,
              selectValueAtPost: selectEl?.value ?? '<missing>',
            })
          },
        },
      },
    }

    let createdMeeting: MeetingRecord | null = null
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString()
      const jsonResponse = (payload: unknown) =>
        new Response(JSON.stringify(payload), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      if (url.endsWith('/live/v2/meetings') && init?.method === 'POST') {
        createdMeeting = {
          id: 'wb-sync-import-1',
          title: 'architecture-review',
          state: 'active',
          data_scope: 'real',
          input_kind: 'audio_file',
          created_at: 1_765_000_000,
        }
        return jsonResponse(createdMeeting)
      }
      if (url.includes('/live/v2/home')) {
        return jsonResponse({
          server_time: 1_765_000_000,
          member: { id: 'owner-1', role: 'owner' },
          meetings: createdMeeting ? [createdMeeting] : [],
          materials: [],
        })
      }
      if (url.includes('/live/v2/settings')) {
        return jsonResponse({
          revision: 1,
          editable: true,
          speech: {
            live_provider: 'apple_local',
            file_provider: 'apple_local',
            fallback_to_apple: true,
          },
        })
      }
      if (url.includes('/live/v2/meetings/wb-sync-import-1/snapshot')) {
        return jsonResponse({
          server_time: 1_765_000_001,
          meeting: createdMeeting ?? {
            id: 'wb-sync-import-1',
            title: 'architecture-review',
            state: 'active',
            input_kind: 'audio_file',
          },
          segments: [],
          questions: [],
          documents: [],
          capabilities: { model_enabled: true },
        })
      }
      return jsonResponse({})
    }) as typeof fetch

    try {
      const { unmount } = render(<App />)

      await waitFor(() => {
        expect(document.getElementById('meeting-select')).not.toBeNull()
      })
      expect((document.getElementById('meeting-select') as HTMLSelectElement).value).toBe('')

      const importTriggers = await screen.findAllByRole('button', { name: /导入音频/ })
      fireEvent.click(importTriggers[0])

      const submitBtn = await screen.findByRole('button', { name: '导入并转写' })
      fireEvent.click(submitBtn)

      await waitFor(() => {
        expect(postedMessages.some((entry) => entry.msg.action === 'importAudioFile')).toBe(true)
      })
      const importCall = postedMessages.find((entry) => entry.msg.action === 'importAudioFile')!
      expect(importCall.msg.meetingId).toBe('wb-sync-import-1')
      expect(importCall.msg.fileId).toBe('native-file-42')
      expect(importCall.selectValueAtPost).toBe('wb-sync-import-1')

      unmount()
    } finally {
      globalThis.fetch = originalFetch
      window.location.hash = previousHash
      window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
      window.__ZSJH_NATIVE__ = previousNative
      window.webkit = previousWebkit
    }
  })
})

describe('Read-only browsing of ended meetings during active capture', () => {
  const meetings: MeetingRecord[] = [
    { id: 'm-live-1', title: '产品周例会', state: 'active', created_at: 1_765_000_000 },
    { id: 'm-live-2', title: '临时并行会议', state: 'active', created_at: 1_765_000_100 },
    { id: 'm-ended-1', title: '上周架构评审', state: 'ended', created_at: 1_764_900_000 },
  ]
  const liveNativeState: NativeState = {
    ready: true,
    captureState: 'listening',
    meetingId: 'm-live-1',
    status: '正在录音',
    backgroundRecording: {
      meetingId: 'm-live-1',
      captureState: 'listening',
      status: '正在录音',
      elapsed: '12:34',
    },
  }

  it('allows zero-pause navigation to ended meetings while still guarding switches to another active meeting', () => {
    expect(
      shouldPromptSwitchMeeting({
        nextRoute: 'meeting',
        targetMeetingId: 'm-ended-1',
        nativeState: liveNativeState,
        meetings,
      }),
    ).toBe(false)

    expect(
      shouldPromptSwitchMeeting({
        nextRoute: 'meeting',
        targetMeetingId: 'm-live-2',
        nativeState: liveNativeState,
        meetings,
      }),
    ).toBe(true)

    expect(
      shouldPromptSwitchMeeting({
        nextRoute: 'meeting',
        targetMeetingId: 'm-live-1',
        nativeState: liveNativeState,
        meetings,
      }),
    ).toBe(false)
  })

  it('shows background live status banner on viewed ended meeting without leaking live stop/end controls or duplicating sidebar cards', () => {
    const bgInfo = resolveBackgroundLiveMeeting({
      meetings,
      nativeState: liveNativeState,
      viewedMeetingId: 'm-ended-1',
    })
    expect(bgInfo).toEqual({
      id: 'm-live-1',
      title: '产品周例会',
      elapsed: '12:34',
      captureState: 'listening',
    })

    const onReturn = vi.fn()
    render(
      <MeetingView
        snapshot={{
          meeting: meetings[2],
          segments: [],
          questions: [],
          documents: [],
        }}
        loading={false}
        isOwner={true}
        nativeAvailable={true}
        nativeState={liveNativeState}
        backgroundLiveMeeting={bgInfo}
        onReturnToLiveMeeting={onReturn}
        layout="b"
        effectiveTheme="light"
        serverOffsetMs={0}
        nowMs={1_765_000_800_000}
        meetingTab="summary"
        detailTab="answer"
        queueFilter="all"
        selectedQuestionId={null}
        selectedDocContent={null}
        selectedDocLoading={false}
        summaryContent="# 历史纪要正文"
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
        fullSearchOpen={false}
        searchQuery=""
        searchFilter="all"
        searchResult={null}
        searchLoading={false}
        syncStatus="已同步"
        onMeetingTabChange={vi.fn()}
        onDetailTabChange={vi.fn()}
        onQueueFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onFollowLatestChange={vi.fn()}
        onLoadOlderSegments={vi.fn()}
        onReturnToLatestSegments={vi.fn()}
        onInspectSegment={vi.fn()}
        onInspectSegmentById={vi.fn()}
        onLocateSegment={vi.fn()}
        onAddUtterance={vi.fn().mockResolvedValue(undefined)}
        onOpenQuestionDialog={vi.fn()}
        onOpenPublicQueryDialog={vi.fn()}
        onQuestionAction={vi.fn().mockResolvedValue(undefined)}
        onMemoryEntryAction={vi.fn().mockResolvedValue(undefined)}
        onStartListening={vi.fn()}
        onStopListening={vi.fn()}
        onToggleResearchAutomation={vi.fn().mockResolvedValue(undefined)}
        onRetryCoordinator={vi.fn().mockResolvedValue(undefined)}
        onDetectionTaskAction={vi.fn().mockResolvedValue(undefined)}
        onRunDemo={vi.fn().mockResolvedValue(undefined)}
        onRevokeSpeech={vi.fn().mockResolvedValue(undefined)}
        onOpenPermissionsDialog={vi.fn()}
        onOpenMeetingInfoDialog={vi.fn()}
        onOpenActivityDialog={vi.fn()}
        onOpenEndMeetingDialog={vi.fn()}
        onOpenSummaryRevisionDialog={vi.fn()}
        onOpenSummaryFeedbackDialog={vi.fn()}
        onOpenMeetingFolder={vi.fn()}
        onOpenAudioSettings={vi.fn()}
        onOpenSettings={vi.fn()}
        onOpenFilePreview={vi.fn().mockResolvedValue(undefined)}
        onCloseFilePreview={vi.fn()}
        onDownloadTranscript={vi.fn().mockResolvedValue(undefined)}
        onRetryArchive={vi.fn().mockResolvedValue(undefined)}
        onRegenerateSummary={vi.fn().mockResolvedValue(undefined)}
        onMergeAudio={vi.fn().mockResolvedValue(undefined)}
        onOpenRecording={vi.fn()}
        onRetranscribeRecording={vi.fn()}
        onContinueImport={vi.fn()}
        onRestartImport={vi.fn()}
        onSearchFilterChange={vi.fn()}
        onLoadMoreSearch={vi.fn()}
        onCloseFullSearch={vi.fn()}
      />,
    )

    expect(screen.getByText(/「产品周例会」正在后台持续收听/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /暂停收听/ })).toBeNull()
    expect(screen.queryByRole('button', { name: '结束会议' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '返回进行中会议' }))
    expect(onReturn).toHaveBeenCalledWith('m-live-1')

    const onNav = vi.fn()
    render(
      <Sidebar
        collapsed={false}
        onToggleCollapsed={vi.fn()}
        route="meeting"
        activeMeetingId="m-ended-1"
        isOwner={true}
        appVersion="0.2.3 build 72"
        meetings={meetings}
        recentIds={['m-ended-1']}
        nativeState={liveNativeState}
        serverOffsetMs={0}
        nowMs={1_765_000_800_000}
        onNavigate={onNav}
        onOpenNewMeeting={vi.fn()}
        onOpenImportAudio={vi.fn()}
      />,
    )

    expect(screen.getByText('当前会议')).toBeInTheDocument()
    expect(screen.queryByText('后台录音')).toBeNull()
  })
})

describe('AudioSettingsTab local resident custom hotwords (V-27)', () => {
  it('parses multi-delimiter terms, extracts arrow canonical targets, deduplicates, and rejects invalid tokens', () => {
    const parsed = parseCustomHotwordInput(
      '梧桐平台、吴桐平台 -> 梧桐平台，青松专项; Neo4j\nneo4j, 单, 括号(错误)',
      ['已有专名'],
    )
    expect(parsed.next).toEqual(['已有专名', '梧桐平台', '青松专项', 'Neo4j'])
    expect(parsed.addedCount).toBe(3)
    expect(parsed.invalid).toEqual(['单', '括号(错误)'])
    expect(parsed.overLimit).toBe(false)
  })

  it('auto-commits pending input and saves custom_hotwords via PUT /live/v2/settings/speech', async () => {
    const initialSettings: ServiceSettingsResponse = {
      revision: 4,
      editable: true,
      speech: {
        live_provider: 'qwen_local',
        file_provider: 'qwen_local',
        fallback_to_apple: true,
        custom_hotwords: ['梧桐平台'],
      },
    }
    const nativeState: NativeState = {
      ready: true,
      modelState: 'installed',
      fileModelState: 'installed',
      qwenModel: { status: 'installed', supportedArchitecture: true },
    }
    const calls: Array<{ path: string; opts?: { method?: string; body?: Record<string, unknown> } }> = []
    const api = vi.fn(async (path: string, opts?: unknown) => {
      const typedOpts = opts as { method?: string; body?: Record<string, unknown> } | undefined
      calls.push({ path, opts: typedOpts })
      return {
        ...initialSettings,
        revision: 5,
        speech: {
          ...initialSettings.speech,
          custom_hotwords: (typedOpts?.body?.custom_hotwords as string[]) ?? [],
        },
      }
    })
    const onSettingsUpdated = vi.fn()

    render(
      <AudioSettingsTab
        api={api as never}
        settings={initialSettings}
        isOwner={true}
        nativeAvailable={true}
        nativeState={nativeState}
        onSettingsUpdated={onSettingsUpdated}
        onReload={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    expect(screen.getByText('本机常驻专名热词')).toBeInTheDocument()
    expect(screen.getByText('梧桐平台')).toBeInTheDocument()

    // Type multi-term input and click 保存热词 directly without clicking 添加 first
    const input = screen.getByLabelText('添加常驻专名热词')
    fireEvent.change(input, { target: { value: '青松专项、Neo4j' } })
    const saveHotwordsBtn = screen.getByRole('button', { name: '保存热词' })
    expect(saveHotwordsBtn).toBeEnabled()
    fireEvent.click(saveHotwordsBtn)

    await waitFor(() => expect(onSettingsUpdated).toHaveBeenCalledTimes(1))
    expect(calls).toHaveLength(1)
    expect(calls[0].path).toBe('/live/v2/settings/speech')
    expect(calls[0].opts?.method).toBe('PUT')
    expect(calls[0].opts?.body?.custom_hotwords).toEqual(['梧桐平台', '青松专项', 'Neo4j'])
  })

  it('shows lightweight hotword count bridge in Memory tab and jumps directly to Audio hotwords input', async () => {
    const settingsPayload: ServiceSettingsResponse = {
      revision: 2,
      editable: true,
      speech: {
        live_provider: 'qwen_local',
        file_provider: 'qwen_local',
        fallback_to_apple: true,
        custom_hotwords: ['梧桐平台', '青松专项', 'Neo4j'],
      },
    }
    const api = vi.fn(async (path: string) => {
      if (path === '/live/v2/settings/business-memory') {
        return { enabled: false, entries: [], sources: [], meetings: [] }
      }
      if (path === '/live/v2/settings/memory/history') {
        return { meetings: [] }
      }
      return {}
    })
    const onTabChange = vi.fn()
    const baseProps = {
      api: api as never,
      isOwner: true,
      nativeAvailable: true,
      nativeState: {
        ready: true,
        modelState: 'installed',
        fileModelState: 'installed',
        qwenModel: { status: 'installed', supportedArchitecture: true },
      } as NativeState,
      effectiveTheme: 'light' as const,
      themePreference: 'system' as const,
      layoutPreference: 'a' as const,
      densityPreference: 'comfortable' as const,
      storageRefreshSeq: 0,
      settings: settingsPayload,
      onTabChange,
      onSettingsUpdated: vi.fn(),
      onReloadSettings: vi.fn().mockResolvedValue(undefined),
      onThemePreferenceChange: vi.fn(),
      onLayoutPreferenceChange: vi.fn(),
      onDensityPreferenceChange: vi.fn(),
      onOpenTranscriptSource: vi.fn(),
      onOpenSummaryRevision: vi.fn(),
    }

    const { rerender } = render(<SettingsView {...baseProps} activeTab="memory" />)

    expect(await screen.findByText('已配置 3 个')).toBeInTheDocument()
    const jumpBtn = screen.getByRole('button', { name: /去语音转写管理/ })
    fireEvent.click(jumpBtn)
    expect(onTabChange).toHaveBeenCalledWith('audio')

    rerender(<SettingsView {...baseProps} activeTab="audio" />)
    await waitFor(() => {
      expect(document.activeElement?.id).toBe('custom-hotword-input')
    })
  })
})

describe('VeraChatView ask protocol and rendering', () => {
  it('completes two-step display confirmation and renders answer, uncertainty, coverage, and citations', async () => {
    const askPayloads: Array<Record<string, unknown>> = []
    let savedTurns: Array<Record<string, unknown>> = []
    const onOpenTranscriptSource = vi.fn()

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: unknown }) => {
      if (path === '/live/v2/ask/sessions') {
        return {
          sessions: savedTurns.length
            ? [{ session_id: 'a'.repeat(32), title: '什么是三层架构方案', updated_at: 1765000000 }]
            : [],
        }
      }
      if (path === '/live/v2/ask/models') {
        return {
          default_id: 'p'.repeat(64),
          profiles: [{ id: 'p'.repeat(64), name: 'deepseek-v4.1-flash', version: 'v'.repeat(64) }],
        }
      }
      if (path === '/live/v2/ask/session' && opts?.method === 'POST') {
        return { session_id: 'a'.repeat(32) }
      }
      if (path === `/live/v2/ask/session/${'a'.repeat(32)}`) {
        return { session_id: 'a'.repeat(32), meeting_id: null, turns: savedTurns }
      }
      if (path === '/live/v2/ask' && opts?.method === 'POST') {
        const body = (opts.body ?? {}) as Record<string, unknown>
        askPayloads.push(body)
        if (body.display === true) {
          const displayed = {
            turn_id: 'b'.repeat(32),
            status: 'answered',
            question: '什么是三层架构方案',
            answer: '核心层负责调度，平台层提供知识检索，应用层覆盖多端交互。',
            uncertainty: ['具体排期仍待后续确认。'],
            coverage: [{ meeting_id: 'wb-1', title: '季度评审会', date: '2026-12-07' }],
            citations: [
              {
                meeting_id: 'wb-1',
                title: '季度评审会',
                segment_id: 'seg-42',
                source: 'system',
                occurred_at: '2026-12-07T10:15:30+08:00',
                text: '我们总体方案采用三层架构，围绕知识检索和多端交互展开。',
              },
            ],
          }
          savedTurns = [displayed]
          return displayed
        }
        // First step intentionally omits answer and does not persist to GET /session yet
        return { turn_id: 'b'.repeat(32), status: 'answered', source_meeting_id: 'wb-1' }
      }
      return {}
    })

    render(
      <VeraChatView
        api={api as never}
        meetings={[{ id: 'wb-1', title: '季度评审会', state: 'ended' }]}
        onNotify={vi.fn()}
        onOpenSettingsAI={vi.fn()}
        onOpenTranscriptSource={onOpenTranscriptSource}
        onOpenSummaryRevision={vi.fn()}
        onOpenAnswerFeedback={vi.fn()}
      />,
    )

    const input = await screen.findByPlaceholderText(/输入问题/)
    fireEvent.change(input, { target: { value: '什么是三层架构方案' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    expect(
      await screen.findByText(/核心层负责调度，平台层提供知识检索/),
    ).toBeInTheDocument()
    expect(screen.getByText('具体排期仍待后续确认。')).toBeInTheDocument()
    expect(screen.getByText('回答依据 · 季度评审会')).toBeInTheDocument()
    expect(
      screen.getByText('我们总体方案采用三层架构，围绕知识检索和多端交互展开。'),
    ).toBeInTheDocument()

    // Verify two-step protocol and explicit null scope_meeting_id on global ask
    expect(askPayloads).toHaveLength(2)
    expect(askPayloads[0]).toMatchObject({
      session_id: 'a'.repeat(32),
      question: '什么是三层架构方案',
      scope_meeting_id: null,
    })
    expect(askPayloads[1]).toEqual({
      session_id: 'a'.repeat(32),
      turn_id: 'b'.repeat(32),
      display: true,
    })

    // Click citation opens transcript source
    fireEvent.click(screen.getByRole('button', { name: /季度评审会/ }))
    expect(onOpenTranscriptSource).toHaveBeenCalledWith('wb-1', 'seg-42')
  })

  it('handles approve follow-up -> display:true, hides unavailable partial button, and renders citation text', async () => {
    const askPayloads: Array<Record<string, unknown>> = []
    let savedTurns: Array<Record<string, unknown>> = []

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: unknown }) => {
      if (path === '/live/v2/ask/sessions') return { sessions: [] }
      if (path === '/live/v2/ask/models') {
        return {
          default_id: 'p'.repeat(64),
          profiles: [{ id: 'p'.repeat(64), name: 'deepseek-v4.1-flash', version: 'v'.repeat(64) }],
        }
      }
      if (path === '/live/v2/meetings/wb-1/ask/workspace-session' && opts?.method === 'POST') {
        return { session_id: 'c'.repeat(32) }
      }
      if (path === `/live/v2/ask/session/${'c'.repeat(32)}`) {
        return { session_id: 'c'.repeat(32), meeting_id: 'wb-1', turns: savedTurns }
      }
      if (path === '/live/v2/ask' && opts?.method === 'POST') {
        const body = (opts.body ?? {}) as Record<string, unknown>
        askPayloads.push(body)
        if (body.question) {
          return {
            turn_id: 'd'.repeat(32),
            status: 'approve',
            approval_id: 'e'.repeat(32),
            can_use_available: false,
            recipient: { name: 'deepseek-v4.1-flash', base_url: 'https://example.invalid/v1' },
            meetings: [{ meeting_id: 'wb-1', title: '季度评审会' }],
            citations: [
              {
                meeting_id: 'wb-1',
                title: '季度评审会',
                segment_id: 'seg-1',
                text: '这是待授权的会议原话摘录。',
              },
            ],
          }
        }
        if (body.approval_id) {
          return { turn_id: 'd'.repeat(32), status: 'answered', source_meeting_id: 'wb-1' }
        }
        if (body.display === true) {
          const displayed = {
            turn_id: 'd'.repeat(32),
            status: 'answered',
            question: '这个会议主要说了什么',
            answer: '本场会议主要对齐了项目里程碑。',
            source_meeting_id: 'wb-1',
            coverage: [{ meeting_id: 'wb-1', title: '季度评审会' }],
            citations: [
              {
                meeting_id: 'wb-1',
                title: '季度评审会',
                segment_id: 'seg-1',
                text: '这是待授权的会议原话摘录。',
              },
            ],
          }
          savedTurns = [displayed]
          return displayed
        }
      }
      return {}
    })

    render(
      <VeraChatView
        api={api as never}
        meetings={[{ id: 'wb-1', title: '季度评审会', state: 'ended' }]}
        meetingEntryId="wb-1"
        onNotify={vi.fn()}
        onOpenSettingsAI={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
        onOpenAnswerFeedback={vi.fn()}
      />,
    )

    const input = await screen.findByPlaceholderText(/输入问题/)
    fireEvent.change(input, { target: { value: '这个会议主要说了什么' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    expect(await screen.findByText('发送往期会议摘录前请确认授权')).toBeInTheDocument()
    expect(screen.getByText('这是待授权的会议原话摘录。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '仅用已授权会议回答' })).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '仅允许本次发送' }))
    expect(await screen.findByText('本场会议主要对齐了项目里程碑。')).toBeInTheDocument()
    expect(askPayloads.map((p) => Object.keys(p).sort())).toEqual([
      ['model_profile_id', 'model_profile_version', 'question', 'scope_meeting_id', 'session_id'],
      ['approval_id', 'session_id', 'turn_id'],
      ['display', 'session_id', 'turn_id'],
    ])
  })

  it('recovers cleanly after deleting a session, validates default_effort, and clears failed approve cards', async () => {
    const sid1 = '1'.repeat(32)
    const sid2 = '2'.repeat(32)
    const sessionCalls: Array<{ path: string; body?: unknown }> = []
    let remainingSessions = [
      { session_id: sid1, title: '会话一', updated_at: 1765000200 },
      { session_id: sid2, title: '会话二', updated_at: 1765000100 },
    ]
    const askPayloads: Array<Record<string, unknown>> = []

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: unknown }) => {
      if (path === '/live/v2/ask/sessions') return { sessions: remainingSessions }
      if (path === '/live/v2/ask/models') {
        return {
          default_id: 'p'.repeat(64),
          profiles: [
            {
              id: 'p'.repeat(64),
              name: 'deepseek-v4.1-flash',
              version: 'v'.repeat(64),
              efforts: ['high', 'max'],
              default_effort: 'medium', // Not in efforts — must fall back to 'high'
            },
          ],
        }
      }
      if (path === `/live/v2/ask/session/${sid1}` && opts?.method === 'DELETE') {
        remainingSessions = [{ session_id: sid2, title: '会话二', updated_at: 1765000100 }]
        return { cleared: true }
      }
      if (path === `/live/v2/ask/session/${sid1}`) {
        return { session_id: sid1, meeting_id: null, turns: [] }
      }
      if (path === `/live/v2/ask/session/${sid2}`) {
        return {
          session_id: sid2,
          meeting_id: null,
          turns: [{ turn_id: '9'.repeat(32), status: 'answered', question: '旧问题', answer: '旧回答' }],
        }
      }
      if (path === '/live/v2/ask/session' && opts?.method === 'POST') {
        sessionCalls.push({ path, body: opts.body })
        return { session_id: '3'.repeat(32) }
      }
      if (path === '/live/v2/ask' && opts?.method === 'POST') {
        const body = (opts.body ?? {}) as Record<string, unknown>
        askPayloads.push(body)
        if (body.question) {
          return {
            turn_id: 'f'.repeat(32),
            status: 'approve',
            approval_id: 'a'.repeat(32),
            can_use_available: false,
            citations: [{ meeting_id: 'wb-1', title: '季度评审会', text: '摘录' }],
          }
        }
        if (body.approval_id) {
          throw new Error('授权已变更，请重新提问')
        }
      }
      return {}
    })

    render(
      <VeraChatView
        api={api as never}
        meetings={[{ id: 'wb-1', title: '季度评审会', state: 'ended' }]}
        onNotify={vi.fn()}
        onOpenSettingsAI={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
        onOpenAnswerFeedback={vi.fn()}
      />,
    )

    // Delete first session; should open second session AND leave input enabled (no busy deadlock)
    const deleteBtn = await screen.findByRole('button', { name: '删除会话' })
    fireEvent.click(deleteBtn)
    expect(await screen.findByText('旧回答')).toBeInTheDocument()

    const input = screen.getByLabelText('向 Vera 提问') as HTMLTextAreaElement
    await waitFor(() => expect(input.disabled).toBe(false))

    // Ask question -> reasoning_effort falls back to 'high' (not invalid 'medium')
    fireEvent.change(input, { target: { value: '再查一次' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    expect(await screen.findByText('发送往期会议摘录前请确认授权')).toBeInTheDocument()
    expect(askPayloads[0]).toMatchObject({ reasoning_effort: 'high' })

    // Approve fails -> zombie approve card is cleared and error is shown
    fireEvent.click(screen.getByRole('button', { name: '仅允许本次发送' }))
    expect(await screen.findByText('授权已变更，请重新提问')).toBeInTheDocument()
    expect(screen.queryByText('发送往期会议摘录前请确认授权')).not.toBeInTheDocument()
    expect(sessionCalls).toEqual([])
  })
})

describe('MemorySettingsTab in-place entry editing', () => {
  it('prefills entry fields in place, shows live change feedback, and PATCHes with expected_version and null effective_on', async () => {
    const patchCalls: Array<{ path: string; body: Record<string, unknown> }> = []
    let currentEntry = {
      id: 'mem-1',
      kind: 'term',
      subject: '示例平台',
      key: '核心定位与演进',
      scope: '产品定位',
      text: '平台本质是协作引擎，原句里有识别错字。',
      aliases: ['协作引擎'],
      effective_on: null as string | null,
      pinned: false,
      origin: 'learned',
      status: 'ready',
      version: 3,
      source_meeting_id: 'wb-1',
      source_meeting_title: '季度评审会',
    }

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
      if (path === '/live/v2/settings/business-memory' && (!opts?.method || opts.method === 'GET')) {
        return {
          enabled: true,
          recipient: { recipient_id: 'r-1', label: 'test-model' },
          entries: [currentEntry],
          sources: [{ meeting_id: 'wb-1', title: '季度评审会', excluded: false }],
        }
      }
      if (path === '/live/v2/settings/memory/history') {
        return { recipient: { recipient_id: 'r-1', label: 'test-model' }, meetings: [] }
      }
      if (path === '/live/v2/settings/business-memory/entries/mem-1' && opts?.method === 'PATCH') {
        const body = opts.body ?? {}
        patchCalls.push({ path, body })
        currentEntry = {
          ...currentEntry,
          kind: String(body.kind),
          subject: String(body.subject),
          key: String(body.key),
          scope: String(body.scope ?? ''),
          text: String(body.text),
          aliases: (body.aliases as string[]) ?? [],
          effective_on: (body.effective_on as string | null) ?? null,
          pinned: Boolean(body.pinned),
          origin: 'corrected',
          version: currentEntry.version + 1,
        }
        return {
          enabled: true,
          recipient: { recipient_id: 'r-1', label: 'test-model' },
          entries: [currentEntry],
          sources: [{ meeting_id: 'wb-1', title: '季度评审会', excluded: false }],
        }
      }
      return {}
    })

    render(
      <MemorySettingsTab
        api={api as never}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    fireEvent.click(await screen.findByRole('button', { name: /查看全部记忆/ }))
    fireEvent.click(await screen.findByRole('button', { name: '编辑' }))

    const textArea = screen.getByLabelText('记忆内容') as HTMLTextAreaElement
    expect(textArea.value).toBe('平台本质是协作引擎，原句里有识别错字。')
    expect(screen.getByText('尚未修改内容')).toBeInTheDocument()
    const saveBtn = screen.getByRole('button', { name: '保存修改' }) as HTMLButtonElement
    expect(saveBtn.disabled).toBe(true)

    fireEvent.change(textArea, {
      target: { value: '平台本质是协作引擎，已修正识别错字。' },
    })
    expect(screen.getByText('已修改 1 项：内容')).toBeInTheDocument()
    expect(saveBtn.disabled).toBe(false)

    // Restore works in place
    fireEvent.click(screen.getByRole('button', { name: '还原改动' }))
    expect(textArea.value).toBe('平台本质是协作引擎，原句里有识别错字。')
    expect(saveBtn.disabled).toBe(true)

    // Edit again and submit
    fireEvent.change(textArea, {
      target: { value: '平台本质是协作引擎，已修正识别错字。' },
    })
    fireEvent.click(saveBtn)

    await waitFor(() => expect(patchCalls).toHaveLength(1))
    expect(patchCalls[0]).toEqual({
      path: '/live/v2/settings/business-memory/entries/mem-1',
      body: {
        kind: 'term',
        subject: '示例平台',
        key: '核心定位与演进',
        scope: '产品定位',
        aliases: ['协作引擎'],
        effective_on: null,
        text: '平台本质是协作引擎，已修正识别错字。',
        pinned: false,
        expected_version: 3,
      },
    })

    expect(await screen.findByText('已人工修订')).toBeInTheDocument()
    expect(screen.getAllByText('平台本质是协作引擎，已修正识别错字。').length).toBeGreaterThanOrEqual(2)
  })

  it('keeps draft on 409 conflict error, cancels on Escape, and hides edit on forgotten entries', async () => {
    const entries = [
      {
        id: 'mem-1',
        kind: 'rule',
        subject: '项目A',
        key: '发布规则',
        text: '发布前必须通过全部本地门禁校验。',
        aliases: [],
        effective_on: '2026-12-01',
        pinned: true,
        origin: 'learned',
        status: 'ready',
        version: 2,
      },
      {
        id: 'mem-2',
        kind: 'term',
        subject: '项目B',
        key: '已忘条目',
        text: '',
        aliases: [],
        effective_on: null,
        pinned: false,
        origin: 'learned',
        status: 'forgotten',
        version: 1,
      },
    ]

    const api = vi.fn(async (path: string, opts?: { method?: string }) => {
      if (path === '/live/v2/settings/business-memory') {
        return { enabled: true, entries, sources: [] }
      }
      if (path === '/live/v2/settings/memory/history') {
        return { meetings: [] }
      }
      if (opts?.method === 'PATCH') {
        throw new Error('记忆已有新版本，请刷新后再修改')
      }
      return {}
    })

    render(
      <MemorySettingsTab
        api={api as never}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    // Jump straight into edit from home preview card
    fireEvent.click(await screen.findByRole('button', { name: '编辑 项目A · 发布规则' }))
    const textArea = await screen.findByLabelText('记忆内容') as HTMLTextAreaElement
    fireEvent.change(textArea, { target: { value: '发布前必须通过门禁与隐私扫描。' } })
    fireEvent.click(screen.getByRole('button', { name: '保存修改' }))

    // Draft and error stay visible so user edits are not lost
    expect(await screen.findByText('记忆已有新版本，请刷新后再修改')).toBeInTheDocument()
    expect((screen.getByLabelText('记忆内容') as HTMLTextAreaElement).value).toBe('发布前必须通过门禁与隐私扫描。')

    // Escape closes inline editor cleanly
    fireEvent.keyDown(screen.getByLabelText('记忆内容'), { key: 'Escape' })
    expect(screen.queryByLabelText('记忆内容')).not.toBeInTheDocument()

    // Forgotten entry does not expose edit button
    fireEvent.click(screen.getByRole('button', { name: /项目B · 已忘条目/ }))
    expect(screen.queryByRole('button', { name: '编辑' })).not.toBeInTheDocument()
  })

  it('displays backend sources[] meeting titles with transcript/summary jump links and filters by source meeting', async () => {
    const onOpenTranscriptSource = vi.fn()
    const onOpenSummaryRevision = vi.fn()
    const entries = [
      {
        id: 'mem-src-1',
        kind: 'rule',
        subject: '交付口径',
        key: '验收规范',
        text: '项目验收前需先提交结构说明文档。',
        origin: 'learned',
        status: 'ready',
        version: 1,
        meeting_id: null,
        sources: [
          { meeting_id: 'wb-m1', title: '架构评审会', segment_id: 'seg-10' },
          { meeting_id: 'wb-m2', title: '交付复盘会', summary_anchor: 'minutes-abcdef1234567890abcdef12' },
        ],
      },
      {
        id: 'mem-src-2',
        kind: 'term',
        subject: '其他项目',
        key: '独立术语',
        text: '仅在另一场会议出现的术语定义。',
        origin: 'learned',
        status: 'ready',
        version: 1,
        meeting_id: null,
        sources: [{ meeting_id: 'wb-m2', title: '交付复盘会', segment_id: 'seg-22' }],
      },
    ]

    const api = vi.fn(async (path: string) => {
      if (path === '/live/v2/settings/business-memory') {
        return {
          enabled: true,
          entries,
          sources: [
            { meeting_id: 'wb-m1', title: '架构评审会', excluded: false },
            { meeting_id: 'wb-m2', title: '交付复盘会', excluded: false },
          ],
        }
      }
      if (path === '/live/v2/settings/memory/history') {
        return { meetings: [] }
      }
      return {}
    })

    render(
      <MemorySettingsTab
        api={api as never}
        onOpenTranscriptSource={onOpenTranscriptSource}
        onOpenSummaryRevision={onOpenSummaryRevision}
      />,
    )

    fireEvent.click(await screen.findByRole('button', { name: /查看全部记忆/ }))
    expect(screen.getByText('来源：架构评审会')).toBeInTheDocument()
    expect(screen.getByText('来源：交付复盘会')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '查看原话' }))
    expect(onOpenTranscriptSource).toHaveBeenCalledWith('wb-m1', 'seg-10')

    fireEvent.click(screen.getByRole('button', { name: '查看纪要修订' }))
    expect(onOpenSummaryRevision).toHaveBeenCalledWith('wb-m2', 'minutes-abcdef1234567890abcdef12')

    // Filtering by source meeting uses sources[].meeting_id
    const meetingFilter = screen.getByDisplayValue('全部来源会议') as HTMLSelectElement
    fireEvent.change(meetingFilter, { target: { value: 'wb-m1' } })
    expect(screen.getByText('匹配 1 / 2 条')).toBeInTheDocument()
  })
})

describe('TranscriptPane focus scroll-lock and follow-latest behavior', () => {
  it('scrolls to a focused segment only once across live segment updates, clears focus when re-enabling followLatest, and pauses followLatest on wheel-up', () => {
    const prevCss = globalThis.CSS
    if (!globalThis.CSS || typeof globalThis.CSS.escape !== 'function') {
      ;(globalThis as unknown as { CSS: { escape: (v: string) => string } }).CSS = {
        escape: (v: string) => v.replace(/[^\w-]/g, '\\$&'),
      }
    }
    const scrollIntoViewMock = vi.fn()
    const prevScrollIntoView = Element.prototype.scrollIntoView
    Element.prototype.scrollIntoView = scrollIntoViewMock

    try {
      const meeting: MeetingRecord = { id: 'm-1', title: '例会', state: 'active' }
      const seg1 = { segment_id: 'seg-1', source: 'system', text: '第一段历史发言', revision: 1 }
      const seg2 = { segment_id: 'seg-2', source: 'system', text: '第二段实时发言', revision: 1 }
      const seg3 = { segment_id: 'seg-3', source: 'system', text: '第三段新增发言', revision: 1 }
      const onFollowLatestChange = vi.fn()
      const onClearFocusedSegment = vi.fn()

      const { rerender } = render(
        <TranscriptPane
          meeting={meeting}
          effectiveTheme="light"
          segments={[seg1, seg2]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={false}
          focusedSegmentId="seg-1"
          focusRequestSeq={1}
          selectedQuestionId={null}
          isListening={true}
          onFollowLatestChange={onFollowLatestChange}
          onClearFocusedSegment={onClearFocusedSegment}
          onLoadOlder={vi.fn()}
          onReturnToLatest={vi.fn()}
          onInspectSegment={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddUtterance={vi.fn(async () => {})}
          onOpenQuestionFromComposer={vi.fn()}
        />,
      )

      // Initial focus scrolls once
      expect(scrollIntoViewMock).toHaveBeenCalledTimes(1)

      // New live transcript arrives -> must NOT yank user back to seg-1
      rerender(
        <TranscriptPane
          meeting={meeting}
          effectiveTheme="light"
          segments={[seg1, seg2, seg3]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={false}
          focusedSegmentId="seg-1"
          focusRequestSeq={1}
          selectedQuestionId={null}
          isListening={true}
          onFollowLatestChange={onFollowLatestChange}
          onClearFocusedSegment={onClearFocusedSegment}
          onLoadOlder={vi.fn()}
          onReturnToLatest={vi.fn()}
          onInspectSegment={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddUtterance={vi.fn(async () => {})}
          onOpenQuestionFromComposer={vi.fn()}
        />,
      )
      expect(scrollIntoViewMock).toHaveBeenCalledTimes(1)

      // Re-locating the same segment increments focusRequestSeq -> scrolls once more
      rerender(
        <TranscriptPane
          meeting={meeting}
          effectiveTheme="light"
          segments={[seg1, seg2, seg3]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={false}
          focusedSegmentId="seg-1"
          focusRequestSeq={2}
          selectedQuestionId={null}
          isListening={true}
          onFollowLatestChange={onFollowLatestChange}
          onClearFocusedSegment={onClearFocusedSegment}
          onLoadOlder={vi.fn()}
          onReturnToLatest={vi.fn()}
          onInspectSegment={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddUtterance={vi.fn(async () => {})}
          onOpenQuestionFromComposer={vi.fn()}
        />,
      )
      expect(scrollIntoViewMock).toHaveBeenCalledTimes(2)

      // Checking "跟随最新" clears focusedSegmentId and turns followLatest back on
      fireEvent.click(screen.getByRole('checkbox', { name: '跟随最新' }))
      expect(onClearFocusedSegment).toHaveBeenCalledTimes(1)
      expect(onFollowLatestChange).toHaveBeenCalledWith(true)

      // While followLatest is active, wheeling up pauses followLatest
      rerender(
        <TranscriptPane
          meeting={meeting}
          effectiveTheme="light"
          segments={[seg1, seg2, seg3]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={true}
          focusedSegmentId={null}
          focusRequestSeq={2}
          selectedQuestionId={null}
          isListening={true}
          onFollowLatestChange={onFollowLatestChange}
          onClearFocusedSegment={onClearFocusedSegment}
          onLoadOlder={vi.fn()}
          onReturnToLatest={vi.fn()}
          onInspectSegment={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddUtterance={vi.fn(async () => {})}
          onOpenQuestionFromComposer={vi.fn()}
        />,
      )
      fireEvent.wheel(screen.getByLabelText('会议发言与查证便签'), { deltaY: -120 })
      expect(onFollowLatestChange).toHaveBeenLastCalledWith(false)
    } finally {
      Element.prototype.scrollIntoView = prevScrollIntoView
      if (prevCss !== undefined) {
        globalThis.CSS = prevCss
      }
    }
  })
})

describe('MeetingView inline audio source switching while paused', () => {
  it('shows audio source switcher beside Start Listening when paused, updates source, disables when another meeting records, and hides while listening', () => {
    const onSelectAudioSource = vi.fn()
    const baseMeeting: MeetingRecord = { id: 'm-live-1', title: '产品周例会', state: 'active' }
    const baseProps = {
      snapshot: { meeting: baseMeeting, segments: [], questions: [], documents: [] },
      loading: false,
      effectiveTheme: 'light' as const,
      isOwner: true,
      nativeAvailable: true,
      layout: 'b' as const,
      serverOffsetMs: 0,
      nowMs: 1_765_000_800_000,
      meetingTab: 'transcript' as const,
      detailTab: 'answer' as const,
      queueFilter: 'all' as const,
      selectedQuestionId: null,
      selectedDocContent: null,
      selectedDocLoading: false,
      summaryContent: null,
      summaryLoading: false,
      filePreviewKind: null,
      filePreviewContent: null,
      filePreviewLoading: false,
      segments: [],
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
      onInspectSegmentById: vi.fn(),
      onLocateSegment: vi.fn(),
      onAddUtterance: vi.fn(async () => {}),
      onOpenQuestionDialog: vi.fn(),
      onOpenPublicQueryDialog: vi.fn(),
      onQuestionAction: vi.fn(async () => {}),
      onMemoryEntryAction: vi.fn(async () => {}),
      onSelectAudioSource,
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

    const { rerender } = render(
      <MeetingView
        {...baseProps}
        nativeState={{
          ready: true,
          captureState: 'idle',
          audioSource: 'system',
          canSelectSource: true,
          canStart: true,
        }}
      />,
    )

    const select = screen.getByLabelText('收听音源') as HTMLSelectElement
    expect(select.value).toBe('system')
    expect(select.disabled).toBe(false)

    fireEvent.change(select, { target: { value: 'both' } })
    expect(onSelectAudioSource).toHaveBeenCalledWith('both')

    // Disabled when another meeting is recording (canSelectSource: false)
    rerender(
      <MeetingView
        {...baseProps}
        nativeState={{
          ready: true,
          captureState: 'listening',
          meetingId: 'm-other',
          audioSource: 'system',
          canSelectSource: false,
          canStart: false,
        }}
      />,
    )
    expect((screen.getByLabelText('收听音源') as HTMLSelectElement).disabled).toBe(true)

    // Hidden while this meeting is actively listening
    rerender(
      <MeetingView
        {...baseProps}
        nativeState={{
          ready: true,
          captureState: 'listening',
          meetingId: 'm-live-1',
          audioSource: 'both',
          canSelectSource: false,
          canStart: false,
        }}
      />,
    )
    expect(screen.queryByLabelText('收听音源')).not.toBeInTheDocument()
  })

  it('renders detection task issues, attempts, locate link, retrying state, and filters benign sub-second stop-tail speech gaps', () => {
    const onLocateSegment = vi.fn()
    const onOpenRecording = vi.fn()
    const onMeetingTabChange = vi.fn()
    const baseMeeting: MeetingRecord = {
      id: 'm-live-2',
      title: '评审例会',
      state: 'active',
      recordings: [
        { id: 'ep-1:system', epoch: 'ep-1', source: 'system', state: 'partial', duration_ms: 55181 },
      ],
    }

    render(
      <MeetingView
        snapshot={{
          meeting: baseMeeting,
          segments: [],
          questions: [],
          documents: [],
          speech_gaps: [
            {
              capture_epoch: 'ep-1',
              source: 'system',
              start_ms: 49698,
              end_ms: 55181,
              code: 'speech_finalization_interrupted',
            },
            {
              capture_epoch: 'ep-2',
              source: 'system',
              start_ms: 1094144,
              end_ms: 1094507,
              code: 'speech_finalization_interrupted',
            },
          ],
          detection_tasks: [
            {
              id: 'dt-1',
              kind: 'correction',
              state: 'needs_review',
              attempts: 2,
              issues: [{ field: 'actions.0.public_query', code: 'correction_changed_intent' }],
              source_refs: [{ segment_id: 'seg-99', revision: 2 }],
              question_id: 'q-1',
              question_title: '测试框架搭建方式',
            },
            {
              id: 'dt-2',
              kind: 'correction',
              state: 'pending',
              attempts: 2,
              issues: [],
              source_refs: [],
              question_title: '正在重试的任务',
            },
          ],
        }}
        loading={false}
        effectiveTheme="light"
        isOwner={true}
        nativeAvailable={true}
        nativeState={{ ready: true, captureState: 'idle', audioSource: 'system', canSelectSource: true, canStart: true }}
        layout="b"
        serverOffsetMs={0}
        nowMs={1_765_000_800_000}
        meetingTab="transcript"
        detailTab="answer"
        queueFilter="all"
        selectedQuestionId={null}
        selectedDocContent={null}
        selectedDocLoading={false}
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
        fullSearchOpen={false}
        searchQuery=""
        searchFilter="all"
        searchResult={null}
        searchLoading={false}
        syncStatus="已同步"
        onMeetingTabChange={onMeetingTabChange}
        onDetailTabChange={vi.fn()}
        onQueueFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onFollowLatestChange={vi.fn()}
        onLoadOlderSegments={vi.fn()}
        onReturnToLatestSegments={vi.fn()}
        onInspectSegment={vi.fn()}
        onInspectSegmentById={vi.fn()}
        onLocateSegment={onLocateSegment}
        onAddUtterance={vi.fn(async () => {})}
        onOpenQuestionDialog={vi.fn()}
        onOpenPublicQueryDialog={vi.fn()}
        onQuestionAction={vi.fn(async () => {})}
        onMemoryEntryAction={vi.fn(async () => {})}
        onStartListening={vi.fn()}
        onStopListening={vi.fn()}
        onToggleResearchAutomation={vi.fn(async () => {})}
        onRetryCoordinator={vi.fn(async () => {})}
        onDetectionTaskAction={vi.fn(async () => {})}
        onRunDemo={vi.fn(async () => {})}
        onRevokeSpeech={vi.fn(async () => {})}
        onOpenPermissionsDialog={vi.fn()}
        onOpenMeetingInfoDialog={vi.fn()}
        onOpenActivityDialog={vi.fn()}
        onOpenEndMeetingDialog={vi.fn()}
        onOpenSummaryRevisionDialog={vi.fn()}
        onOpenSummaryFeedbackDialog={vi.fn()}
        onOpenMeetingFolder={vi.fn()}
        onOpenAudioSettings={vi.fn()}
        onOpenSettings={vi.fn()}
        onOpenFilePreview={vi.fn(async () => {})}
        onCloseFilePreview={vi.fn()}
        onDownloadTranscript={vi.fn(async () => {})}
        onRetryArchive={vi.fn(async () => {})}
        onRegenerateSummary={vi.fn(async () => {})}
        onMergeAudio={vi.fn(async () => {})}
        onOpenRecording={onOpenRecording}
        onRetranscribeRecording={vi.fn()}
        onContinueImport={vi.fn()}
        onRestartImport={vi.fn()}
        onSearchFilterChange={vi.fn()}
        onLoadMoreSearch={vi.fn()}
        onCloseFullSearch={vi.fn()}
      />,
    )

    // Benign 0.36s stop-tail gap is filtered out, leaving only the 5.5s gap with real range & recording button
    expect(screen.getByText(/有 1 段音频未能完成实时转写/)).toBeInTheDocument()
    expect(screen.getByText(/00:49 - 00:55（约 5\.5 秒）/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '打开原录音' }))
    expect(onOpenRecording).toHaveBeenCalledWith('ep-1:system')
    fireEvent.click(screen.getByRole('button', { name: '前往「会议文件」查看或重新转写录音' }))
    expect(onMeetingTabChange).toHaveBeenCalledWith('files')

    // Detection task shows translated issue, attempt count, locate link, and retrying badge/disabled button
    expect(screen.getByText('已尝试 2 次')).toBeInTheDocument()
    expect(screen.getByText(/模型改动了原有查证方向，已被保护拦截/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '定位转写' }))
    expect(onLocateSegment).toHaveBeenCalledWith('seg-99')
    const retryingButtons = screen.getAllByRole('button', { name: '重试中…' }) as HTMLButtonElement[]
    expect(retryingButtons[0].disabled).toBe(true)
  })
})

describe('MemorySettingsTab curated hotword promotion', () => {
  it('promotes curated proper nouns to speech.custom_hotwords while hiding learned typos and generic topics', async () => {
    let savedHotwords = ['AgentRuntime']
    const onPromote = vi.fn(async (terms: string[]) => {
      const next = Array.from(new Set([...savedHotwords, ...terms]))
      const addedCount = next.length - savedHotwords.length
      savedHotwords = next
      return { addedCount, totalCount: savedHotwords.length }
    })

    const api = vi.fn(async (path: string) => {
      if (path === '/live/v2/settings/business-memory') {
        return {
          enabled: true,
          entries: [
            {
              id: 'm-learned',
              kind: 'term',
              origin: 'learned',
              status: 'ready',
              subject: '木马',
              key: '定位与接入方式',
              text: '生态模型平台接入',
              aliases: ['木马'],
              version: 1,
            },
            {
              id: 'm-corrected-good',
              kind: 'term',
              origin: 'corrected',
              status: 'ready',
              subject: 'MinerU',
              key: '文档解析项目的能力与部署形态',
              text: '文档解析模型项目',
              aliases: ['MinerU'],
              version: 2,
            },
            {
              id: 'm-corrected-generic',
              kind: 'rule',
              origin: 'corrected',
              status: 'ready',
              subject: '结构层下来',
              key: '先立关键用户主线',
              text: '先确立主线再组织数据',
              aliases: ['关键数据'],
              version: 2,
            },
          ],
          sources: [],
        }
      }
      return { meetings: [] }
    })

    const { rerender } = render(
      <MemorySettingsTab
        api={api as never}
        customHotwords={savedHotwords}
        onPromoteCustomHotwords={onPromote}
        onOpenCustomHotwords={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    await waitFor(() => expect(screen.getByText('已精调记忆可加入热词：')).toBeInTheDocument())
    // Curated proper noun "MinerU" is suggested; unedited learned "木马" and generic "结构层下来" are NOT suggested
    const mineruBtn = screen.getByRole('button', { name: 'MinerU' })
    expect(mineruBtn).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '木马' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '结构层下来' })).not.toBeInTheDocument()

    fireEvent.click(mineruBtn)
    await waitFor(() => expect(onPromote).toHaveBeenCalledWith(['MinerU']))

    rerender(
      <MemorySettingsTab
        api={api as never}
        customHotwords={savedHotwords}
        onPromoteCustomHotwords={onPromote}
        onOpenCustomHotwords={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    // Switch to library view and fix "木马" -> "MOMA" inline -> inline promotion chip "+ MOMA" appears immediately
    fireEvent.click(screen.getByRole('button', { name: /查看全部记忆/ }))
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    const subjectInput = screen.getByLabelText('项目或对象')
    fireEvent.change(subjectInput, { target: { value: 'MOMA' } })
    const momaChip = await screen.findByRole('button', { name: 'MOMA' })
    fireEvent.click(momaChip)
    await waitFor(() => expect(onPromote).toHaveBeenCalledWith(['MOMA']))
  })
})
