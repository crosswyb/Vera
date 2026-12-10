import { useState } from 'react'
import {
  Activity,
  AlertTriangle,
  Download,
  FileEdit,
  FolderOpen,
  Info,
  MoreHorizontal,
  Pause,
  Play,
  RefreshCw,
  ShieldCheck,
  Square,
} from 'lucide-react'
import { GlassTabs } from '../liquid-glass'
import {
  GlassDropdownMenu,
  GlassDropdownMenuContent,
  GlassDropdownMenuItem,
  GlassDropdownMenuSeparator,
  GlassDropdownMenuTrigger,
} from '../liquid-glass/glass-dropdown-menu'
import { TranscriptPane } from './TranscriptPane'
import { MeetingSearchPane, type SearchFilterKind } from './MeetingSearchPane'
import { QuestionsPane, type QueueFilterKind } from './QuestionsPane'
import { DossierPane } from './DossierPane'
import { MeetingFilesPane } from './MeetingFilesPane'
import { MarkdownView } from '../common/MarkdownView'
import type { BackgroundLiveMeetingInfo } from '../../lib/navigation'
import type {
  DetailTabKey,
  DocumentRecord,
  LayoutPreference,
  MeetingSearchResult,
  MeetingSnapshot,
  MeetingTabKey,
  NativeState,
  QuestionRecord,
  TranscriptSegment,
} from '../../lib/types'
import {
  audioTime,
  formatTime,
  meetingDurationInfo,
  SPEECH_GAP_REASONS,
  SPEECH_PROVIDER_LABELS,
  SPEECH_SOURCE_LABELS,
  summaryFailureReason,
  summaryStateLabel,
} from '../../lib/format'

const AUDIO_IMPORT_STATE_LABELS: Record<string, string> = {
  processing: '正在转写',
  importing: '正在转写',
  running: '正在转写',
  paused: '导入已暂停',
  completed: '转写完成',
  cancelled: '导入已停止',
  failed: '导入失败',
  interrupted: '导入已中断',
}

const ACTIVE_IMPORT_STATES = new Set(['processing', 'importing', 'running'])
const VISIBLE_IMPORT_BANNER_STATES = new Set([
  'processing',
  'importing',
  'running',
  'paused',
  'failed',
  'cancelled',
  'interrupted',
])
const RESUMABLE_IMPORT_STATES = new Set(['failed', 'cancelled', 'interrupted'])
const CLOUD_RESUMABLE_PROVIDERS = new Set(['dashscope', 'deepseek'])

export interface MeetingViewProps {
  snapshot: MeetingSnapshot | null
  loading: boolean
  isOwner: boolean
  nativeAvailable: boolean
  nativeState: NativeState | null
  backgroundLiveMeeting?: BackgroundLiveMeetingInfo | null
  onReturnToLiveMeeting?: (meetingId: string) => void
  liveSpeechProvider?: string
  fileSpeechProvider?: string
  layout: LayoutPreference
  effectiveTheme: 'light' | 'dark'
  serverOffsetMs: number
  nowMs: number
  meetingTab: MeetingTabKey
  detailTab: DetailTabKey
  queueFilter: QueueFilterKind
  selectedQuestionId: string | null
  selectedDocContent: string | null
  selectedDocLoading: boolean
  summaryContent: string | null
  summaryLoading: boolean
  filePreviewKind: 'transcript' | 'summary' | null
  filePreviewContent: string | null
  filePreviewLoading: boolean
  segments: TranscriptSegment[]
  hasMoreOlder: boolean
  showingOlderPage: boolean
  loadingOlder: boolean
  followLatest: boolean
  focusedSegmentId: string | null
  fullSearchOpen: boolean
  searchQuery: string
  searchFilter: SearchFilterKind
  searchResult: MeetingSearchResult | null
  searchLoading: boolean
  syncStatus: string
  onMeetingTabChange: (tab: MeetingTabKey) => void
  onDetailTabChange: (tab: DetailTabKey) => void
  onQueueFilterChange: (filter: QueueFilterKind) => void
  onSelectQuestion: (id: string | null) => void
  onFollowLatestChange: (follow: boolean) => void
  onLoadOlderSegments: () => void
  onReturnToLatestSegments: () => void
  onInspectSegment: (seg: TranscriptSegment) => void
  onInspectSegmentById: (segmentId: string) => void
  onLocateSegment: (segmentId: string) => void
  onAddUtterance: (text: string) => Promise<void>
  onOpenQuestionDialog: (prefill?: string, editQuestion?: QuestionRecord) => void
  onOpenPublicQueryDialog: (q: QuestionRecord) => void
  onQuestionAction: (
    q: QuestionRecord,
    action: 'approve' | 'retry' | 'prioritize' | 'cancel',
  ) => Promise<void>
  onMemoryEntryAction: (
    entryId: string,
    action: 'only_meeting' | 'forget' | 'irrelevant',
    questionId: string,
  ) => Promise<void>
  onStartListening: () => void
  onStopListening: () => void
  onToggleResearchAutomation: () => Promise<void>
  onRetryCoordinator: () => Promise<void>
  onDetectionTaskAction: (taskId: string, action: 'retry' | 'dismiss') => Promise<void>
  onRunDemo: () => Promise<void>
  onRevokeSpeech: () => Promise<void>
  onOpenPermissionsDialog: () => void
  onOpenMeetingInfoDialog: () => void
  onOpenActivityDialog: () => void
  onOpenEndMeetingDialog: () => void
  onOpenSummaryRevisionDialog: () => void
  onOpenSummaryFeedbackDialog: () => void
  onOpenMeetingFolder: () => void
  onOpenAudioSettings: () => void
  onOpenMicrophoneSettings?: () => void
  onOpenSystemAudioSettings?: () => void
  onOpenSettings: () => void
  onOpenFilePreview: (kind: 'transcript' | 'summary') => Promise<void>
  onCloseFilePreview: () => void
  onDownloadTranscript: () => Promise<void>
  onRetryArchive: () => Promise<void>
  onRegenerateSummary: (regenerate: boolean) => Promise<void>
  onMergeAudio: () => Promise<void>
  onOpenRecording: (fileId: string) => void
  onRetranscribeRecording: (fileId: string) => void
  onContinueImport: () => void
  onRestartImport: () => void
  onSearchFilterChange: (filter: SearchFilterKind) => void
  onLoadMoreSearch: () => void
  onCloseFullSearch: () => void
}

export function MeetingView(props: MeetingViewProps) {
  const {
    snapshot,
    loading,
    isOwner,
    nativeAvailable,
    nativeState,
    liveSpeechProvider = 'apple_local',
    fileSpeechProvider = 'apple_local',
    layout,
    effectiveTheme,
    serverOffsetMs,
    nowMs,
    meetingTab,
    detailTab,
    queueFilter,
    selectedQuestionId,
    selectedDocContent,
    selectedDocLoading,
    summaryContent,
    summaryLoading,
    filePreviewKind,
    filePreviewContent,
    filePreviewLoading,
    segments,
    hasMoreOlder,
    showingOlderPage,
    loadingOlder,
    followLatest,
    focusedSegmentId,
    fullSearchOpen,
    searchQuery,
    searchFilter,
    searchResult,
    searchLoading,
    syncStatus,
  } = props

  const [detectionBusy, setDetectionBusy] = useState<string | null>(null)
  const [automationBusy, setAutomationBusy] = useState(false)

  if (!snapshot) {
    return (
      <div className="h-full flex items-center justify-center text-[13.5px] text-[var(--muted)]">
        {loading ? '正在加载会议数据…' : '请选择一场会议'}
      </div>
    )
  }

  const { meeting, questions, documents } = snapshot
  const isEnded = meeting.state === 'ended'
  const isSynthetic = meeting.data_scope === 'synthetic'
  const isAudioFileMeeting = meeting.input_kind === 'audio_file'
  const isBoundToNative = nativeState?.meetingId === meeting.id
  const isListeningThis = !isAudioFileMeeting && isBoundToNative && nativeState?.captureState === 'listening'
  const isStartingThis = !isAudioFileMeeting && isBoundToNative && nativeState?.captureState === 'starting'
  const isStoppingImportThis =
    isBoundToNative &&
    nativeState?.captureState === 'stopping' &&
    (isAudioFileMeeting || nativeState?.inputKind === 'audio_file')
  const isImportingThis =
    isBoundToNative && (nativeState?.captureState === 'importing' || isStoppingImportThis)

  const qwenStatus = nativeState?.qwenModel?.status || 'unknown'
  const qwenUnsupported =
    qwenStatus === 'unsupported' || nativeState?.qwenModel?.supportedArchitecture === false
  const needsAppleSetup =
    nativeAvailable && liveSpeechProvider === 'apple_local' && nativeState?.modelState === 'downloadable'
  const needsQwenSetup =
    nativeAvailable &&
    liveSpeechProvider === 'qwen_local' &&
    !qwenUnsupported &&
    qwenStatus !== 'installed'
  const canClickStart =
    !isStartingThis &&
    (!nativeAvailable ||
      nativeState?.canStart !== false ||
      ((needsAppleSetup || needsQwenSetup) && Boolean(nativeState?.ready) && !nativeState?.meetingId))
  const startButtonLabel = isStartingThis
    ? '正在连接音频…'
    : needsAppleSetup
      ? '安装中文模型'
      : needsQwenSetup
        ? '配置 Qwen3-ASR'
        : '开始收听'
  const durationInfo = meetingDurationInfo(meeting, serverOffsetMs, nowMs)
  const selectedQuestion = questions.find((q) => q.id === selectedQuestionId) ?? null
  const selectedDoc: DocumentRecord | null = selectedQuestion
    ? documents.find(
        (d) =>
          d.id === selectedQuestion.artifact_id ||
          d.id === selectedQuestion.document_id ||
          d.question_id === selectedQuestion.id,
      ) ?? null
    : null

  const speechAuth = meeting.speech_authorization
  const speechGaps = snapshot.speech_gaps ?? []
  const detectionTasks = (snapshot.detection_tasks ?? []).filter(
    (t) => t.state !== 'dismissed' && t.state !== 'resolved' && t.state !== 'completed',
  )

  const activeRetranscription =
    meeting.audio_retranscription &&
    VISIBLE_IMPORT_BANNER_STATES.has(meeting.audio_retranscription.state || '')
      ? meeting.audio_retranscription
      : null
  const audioImport = activeRetranscription || meeting.audio_import || meeting.audio_retranscription
  const isRetranscriptionJob = Boolean(activeRetranscription && audioImport === activeRetranscription)
  const importState = audioImport?.state || ''
  const importStateLabel = AUDIO_IMPORT_STATE_LABELS[importState] || '等待导入'
  const showImportProgress = Boolean(audioImport && VISIBLE_IMPORT_BANNER_STATES.has(importState))

  const importDurationMs =
    typeof audioImport?.duration_ms === 'number' && audioImport.duration_ms > 0
      ? audioImport.duration_ms
      : 0
  const importProcessedMs =
    typeof audioImport?.processed_ms === 'number' && audioImport.processed_ms >= 0
      ? Math.min(importDurationMs || audioImport.processed_ms, audioImport.processed_ms)
      : 0
  const computedImportRatio =
    typeof audioImport?.progress === 'number' && Number.isFinite(audioImport.progress)
      ? Math.min(1, Math.max(0, audioImport.progress))
      : importDurationMs > 0
        ? Math.min(1, Math.max(0, importProcessedMs / importDurationMs))
        : null
  const importPercent =
    computedImportRatio !== null ? Math.round(computedImportRatio * 100) : null
  const hasSavedFileRecording = Boolean(
    audioImport?.original_state === 'saved' ||
      (meeting.recordings ?? []).some(
        (rec) =>
          rec.source === 'file' &&
          (rec.state === 'saved' || rec.state === 'partial') &&
          (!audioImport?.import_id || !rec.epoch || rec.epoch === audioImport.import_id),
      ),
  )
  const canResumeImport =
    typeof audioImport?.can_resume === 'boolean'
      ? audioImport.can_resume
      : Boolean(
          isAudioFileMeeting &&
            !isEnded &&
            !isRetranscriptionJob &&
            !isBoundToNative &&
            audioImport &&
            RESUMABLE_IMPORT_STATES.has(importState) &&
            CLOUD_RESUMABLE_PROVIDERS.has(audioImport.provider || '') &&
            hasSavedFileRecording,
        )
  const resumeBreakpointMs = audioImport?.failed_at_ms ?? audioImport?.processed_ms ?? 0
  const importErrorMessage = audioImport?.error || audioImport?.last_error || ''
  const effectiveFileProvider = audioImport?.provider || fileSpeechProvider

  const errorBelongsToOtherMeeting = Boolean(
    (nativeState?.captureFinishMeetingId && nativeState.captureFinishMeetingId !== meeting.id) ||
      (nativeState?.meetingId && nativeState.meetingId !== meeting.id),
  )
  const nativeErrorTargetsThisMeeting = Boolean(
    nativeState?.captureState === 'error' &&
      !errorBelongsToOtherMeeting &&
      (nativeState.captureFinishMeetingId === meeting.id ||
        nativeState.meetingId === meeting.id ||
        (isAudioFileMeeting && !audioImport)),
  )
  const preRegistrationImportError =
    isAudioFileMeeting && !isEnded && !audioImport && !isImportingThis && !errorBelongsToOtherMeeting
      ? (nativeErrorTargetsThisMeeting && (nativeState?.audioFileError || nativeState?.status)) ||
        nativeState?.audioFileError ||
        ''
      : ''
  const showUnstartedImportNotice =
    isAudioFileMeeting && !isEnded && !isSynthetic && !audioImport && !isImportingThis
  const showLiveNativeError =
    !isAudioFileMeeting &&
    !isEnded &&
    !isSynthetic &&
    Boolean(
      nativeState?.captureState === 'error' &&
        (nativeState.captureFinishMeetingId === meeting.id || nativeState.meetingId === meeting.id),
    )
  const liveNativeErrorText =
    nativeState?.captureProblem ||
    nativeState?.status ||
    '音频收听未能正常启动或已中断，请检查音源与系统权限后重试。'

  const showResearchWarning = Boolean(
    !isEnded &&
      !isSynthetic &&
      (meeting.permissions?.model === false || snapshot.capabilities?.model_enabled === false),
  )
  const summaryFailure = summaryFailureReason(meeting.summary)
  const effectiveTab: MeetingTabKey =
    layout === 'b' && meetingTab === 'questions' ? 'transcript' : meetingTab

  const handleToggleAutomation = async () => {
    setAutomationBusy(true)
    try {
      await props.onToggleResearchAutomation()
    } catch {
      // Parent handles error toast
    } finally {
      setAutomationBusy(false)
    }
  }

  const handleDetectionAction = async (taskId: string, action: 'retry' | 'dismiss') => {
    setDetectionBusy(`${taskId}:${action}`)
    try {
      await props.onDetectionTaskAction(taskId, action)
    } catch {
      // Parent handles error toast
    } finally {
      setDetectionBusy(null)
    }
  }

  return (
    <section
      id="meeting-view"
      aria-labelledby="session-title"
      className="h-full min-h-0 flex flex-col bg-[var(--surface)]"
    >
      {/* 40px md Command Bar */}
      <header className="px-5 py-3 border-b border-[var(--line)] bg-[var(--surface)] flex flex-wrap items-center justify-between gap-3 shrink-0">
        <div className="min-w-0 space-y-1">
          <div className="flex items-center gap-2 flex-wrap">
            <h1
              id="session-title"
              className="text-[17px] font-semibold tracking-tight text-[var(--text)] truncate max-w-[440px]"
            >
              {meeting.title}
            </h1>
            <span
              id="meeting-state"
              className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-[12px] font-medium ${
                isEnded
                  ? 'bg-[var(--panel)] text-[var(--muted)] border border-[var(--line)]'
                  : 'bg-[var(--success-bg)] text-[var(--success)] border border-[var(--success-line)]'
              }`}
            >
              {!isEnded && <span className="w-1.5 h-1.5 rounded-full bg-[var(--success)] live-dot" />}
              {isEnded ? '已结束' : meeting.research_paused ? '自动查证已暂停' : '自动查证运行中'}
            </span>
            {isSynthetic && (
              <span className="rounded-full bg-[var(--warning-bg)] text-[var(--warning)] border border-[var(--warning-line)] px-2.5 py-0.5 text-[12px] font-medium">
                示例会议
              </span>
            )}
          </div>
          <div className="flex items-center gap-2 text-[12px] text-[var(--muted)] flex-wrap">
            <span>创建于 {formatTime(meeting.created_at)}</span>
            {durationInfo && (
              <>
                <span>·</span>
                <span
                  id="meeting-duration"
                  data-live={durationInfo.live ? 'true' : 'false'}
                  className={`mono-num ${
                    durationInfo.live ? 'text-[var(--success)] font-medium' : 'text-[var(--body-ink)]'
                  }`}
                >
                  {durationInfo.label}
                </span>
              </>
            )}
            {isAudioFileMeeting ? (
              <>
                <span>·</span>
                <span>{SPEECH_SOURCE_LABELS.file}</span>
                {!isSynthetic && effectiveFileProvider && (
                  <>
                    <span>·</span>
                    <span>{SPEECH_PROVIDER_LABELS[effectiveFileProvider] || effectiveFileProvider}</span>
                  </>
                )}
              </>
            ) : (
              <>
                {nativeState?.audioSource && !isEnded && (
                  <>
                    <span>·</span>
                    <span>{SPEECH_SOURCE_LABELS[nativeState.audioSource] || nativeState.audioSource}</span>
                  </>
                )}
                {!isEnded && !isSynthetic && (
                  <>
                    <span>·</span>
                    <span>{SPEECH_PROVIDER_LABELS[liveSpeechProvider] || liveSpeechProvider}</span>
                  </>
                )}
              </>
            )}
          </div>
        </div>

        {/* Right Tahoe toolbar controls (32px uniform height tier) */}
        <div className="flex items-center gap-2 shrink-0">
          {!isEnded && !isSynthetic && (
            isAudioFileMeeting ? (
              isImportingThis ? (
                <button
                  type="button"
                  disabled={isStoppingImportThis}
                  onClick={props.onStopListening}
                  className="mac-btn-primary"
                >
                  <Pause className="w-3.5 h-3.5" />
                  <span>{isStoppingImportThis ? '正在停止导入…' : '停止导入'}</span>
                </button>
              ) : !audioImport ? (
                <button
                  type="button"
                  onClick={props.onRestartImport}
                  className="mac-btn-primary"
                >
                  <FolderOpen className="w-3.5 h-3.5" />
                  <span>选择音频导入</span>
                </button>
              ) : null
            ) : isListeningThis ? (
              <button
                type="button"
                onClick={props.onStopListening}
                className="mac-btn-primary"
              >
                <Pause className="w-3.5 h-3.5" />
                <span>暂停收听</span>
              </button>
            ) : (
              <button
                type="button"
                disabled={!canClickStart}
                onClick={props.onStartListening}
                className="mac-btn-primary"
              >
                <Play className="w-3.5 h-3.5" />
                <span>{startButtonLabel}</span>
              </button>
            )
          )}

          <GlassDropdownMenu>
            <div
              role="group"
              aria-label="会议工具"
              className="inline-flex items-center h-8 rounded-[8px] border border-[var(--border)] bg-[var(--control-bg)] divide-x divide-[var(--line)] overflow-hidden"
            >
              {isOwner && (
                <button
                  type="button"
                  aria-label="修订纪要"
                  title="修订纪要"
                  onClick={props.onOpenSummaryRevisionDialog}
                  className="h-full px-2.5 flex items-center justify-center text-[var(--body-ink)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)] transition cursor-pointer"
                >
                  <FileEdit className="w-4 h-4" />
                </button>
              )}
              <button
                type="button"
                aria-label="会议信息"
                title="会议信息"
                onClick={props.onOpenMeetingInfoDialog}
                className="h-full px-2.5 flex items-center justify-center text-[var(--body-ink)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)] transition cursor-pointer"
              >
                <Info className="w-4 h-4" />
              </button>
              <GlassDropdownMenuTrigger asChild>
                <button
                  type="button"
                  aria-label="更多会议操作"
                  title="更多会议操作"
                  className="h-full px-2.5 flex items-center justify-center text-[var(--body-ink)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)] transition cursor-pointer"
                >
                  <MoreHorizontal className="w-4 h-4" />
                </button>
              </GlassDropdownMenuTrigger>
            </div>
            <GlassDropdownMenuContent align="end" sideOffset={8}>
              <GlassDropdownMenuItem onSelect={props.onOpenMeetingInfoDialog}>
                <Info className="w-4 h-4 mr-2" />
                会议信息
              </GlassDropdownMenuItem>
              <GlassDropdownMenuItem onSelect={props.onOpenActivityDialog}>
                <Activity className="w-4 h-4 mr-2" />
                运行记录
              </GlassDropdownMenuItem>
              {nativeAvailable && (
                <GlassDropdownMenuItem onSelect={props.onOpenMeetingFolder}>
                  <FolderOpen className="w-4 h-4 mr-2" />
                  打开会议文件夹
                </GlassDropdownMenuItem>
              )}
              {isOwner && !isEnded && (
                <GlassDropdownMenuItem onSelect={props.onOpenPermissionsDialog}>
                  <ShieldCheck className="w-4 h-4 mr-2" />
                  本场联网查证授权
                </GlassDropdownMenuItem>
              )}
              {!isEnded && (
                <>
                  <GlassDropdownMenuSeparator />
                  <GlassDropdownMenuItem
                    onSelect={props.onOpenEndMeetingDialog}
                    className="text-[var(--danger)]"
                  >
                    <Square className="w-3.5 h-3.5 mr-2" />
                    结束本场会议…
                  </GlassDropdownMenuItem>
                </>
              )}
            </GlassDropdownMenuContent>
          </GlassDropdownMenu>

          {!isEnded && (
            <button
              type="button"
              onClick={props.onOpenEndMeetingDialog}
              className="mac-btn-danger"
            >
              结束会议
            </button>
          )}
        </div>
      </header>

      {/* Conditional status notices */}
      <div className="px-5 space-y-2 empty:hidden pt-2.5 shrink-0">
        {isEnded && props.backgroundLiveMeeting && (
          <div
            id="background-live-banner"
            role="status"
            className="rounded-xl border border-[var(--success-line)] bg-[var(--success-bg)] px-3.5 py-2 flex flex-wrap items-center justify-between gap-3 text-[12.5px]"
          >
            <span className="inline-flex items-center gap-2 text-[var(--text)] min-w-0">
              <span className="w-2 h-2 rounded-full bg-[var(--success)] live-dot shrink-0" />
              <span className="truncate">
                「{props.backgroundLiveMeeting.title}」正在后台持续收听
                {props.backgroundLiveMeeting.elapsed
                  ? `（${props.backgroundLiveMeeting.elapsed}）`
                  : ''}
                ，当前为已结束会议只读浏览
              </span>
            </span>
            {props.onReturnToLiveMeeting && (
              <button
                type="button"
                onClick={() => props.onReturnToLiveMeeting?.(props.backgroundLiveMeeting!.id)}
                className="mac-btn-secondary !h-[28px] !px-3 text-[12px] shrink-0"
              >
                返回进行中会议
              </button>
            )}
          </div>
        )}

        {showImportProgress && audioImport && (
          <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)] px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-3 text-[12.5px]">
            <div className="space-y-1 min-w-0 flex-1">
              <div className="flex items-center justify-between gap-2 flex-wrap">
                <span className="font-medium text-[var(--text)] truncate">
                  {isRetranscriptionJob ? '重新转写' : '音频导入'}：{audioImport.file_name || '录音文件'}
                  {' · '}
                  {importStateLabel}
                </span>
                <span className="text-[var(--muted)] mono-num">
                  {importDurationMs > 0
                    ? `${audioTime(importProcessedMs)} / ${audioTime(importDurationMs)}${
                        importPercent !== null ? `（${importPercent}%）` : ''
                      }`
                    : importPercent !== null
                      ? `${importPercent}%`
                      : importStateLabel}
                </span>
              </div>
              <div className="h-1.5 rounded-full bg-[var(--line)] overflow-hidden">
                <div
                  className={`h-full rounded-full transition-[width] duration-200 ${
                    RESUMABLE_IMPORT_STATES.has(importState)
                      ? 'bg-[var(--danger)]'
                      : 'bg-[var(--accent)]'
                  }`}
                  style={{
                    width: `${Math.min(100, Math.max(ACTIVE_IMPORT_STATES.has(importState) ? 4 : 0, importPercent ?? 0))}%`,
                  }}
                />
              </div>
              {importErrorMessage && (
                <p className="text-[var(--danger)]">
                  {importErrorMessage}
                  {typeof audioImport.failed_at_ms === 'number' && audioImport.failed_at_ms > 0
                    ? `（中断位置 ${audioTime(audioImport.failed_at_ms)}）`
                    : ''}
                </p>
              )}
            </div>
            <div className="flex items-center gap-2 shrink-0">
              {ACTIVE_IMPORT_STATES.has(importState) && isImportingThis ? (
                <button
                  type="button"
                  disabled={isStoppingImportThis}
                  onClick={props.onStopListening}
                  className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
                >
                  {isStoppingImportThis ? '正在停止…' : '停止导入'}
                </button>
              ) : (
                <>
                  {canResumeImport && (
                    <button
                      type="button"
                      onClick={props.onContinueImport}
                      className="mac-btn-primary !h-[28px] !px-3 text-[12px]"
                    >
                      {resumeBreakpointMs > 0
                        ? `继续导入（从 ${audioTime(resumeBreakpointMs)}）`
                        : '继续导入'}
                    </button>
                  )}
                  {!ACTIVE_IMPORT_STATES.has(importState) && (
                    <button
                      type="button"
                      onClick={props.onRestartImport}
                      className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
                    >
                      重新选择音频
                    </button>
                  )}
                </>
              )}
              <button
                type="button"
                onClick={() => void props.onDownloadTranscript()}
                className="inline-flex items-center gap-1 text-[var(--accent-ink)] hover:underline"
              >
                <Download className="w-3.5 h-3.5" />
                导出转写
              </button>
            </div>
          </div>
        )}

        {showUnstartedImportNotice && (
          <div
            className={`rounded-xl px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-3 text-[12.5px] ${
              preRegistrationImportError
                ? 'border border-[var(--danger-line)] bg-[var(--danger-bg)]'
                : 'border border-[var(--line)] bg-[var(--panel)]'
            }`}
          >
            <span
              className={`inline-flex items-center gap-1.5 ${
                preRegistrationImportError ? 'text-[var(--danger)]' : 'text-[var(--body-ink)]'
              }`}
            >
              {preRegistrationImportError && <AlertTriangle className="w-3.5 h-3.5 shrink-0" />}
              {preRegistrationImportError || '尚未启动音频转写，请选择录音文件开始导入。'}
            </span>
            <div className="flex items-center gap-2 shrink-0">
              <button
                type="button"
                onClick={props.onRestartImport}
                className="mac-btn-primary !h-[28px] !px-3 text-[12px]"
              >
                {preRegistrationImportError ? '重新选择音频' : '选择音频导入'}
              </button>
              {preRegistrationImportError && (
                <button
                  type="button"
                  onClick={props.onOpenAudioSettings}
                  className="text-[var(--body-ink)] hover:underline text-[12px]"
                >
                  检查语音设置
                </button>
              )}
            </div>
          </div>
        )}

        {showLiveNativeError && (
          <div className="rounded-xl border border-[var(--danger-line)] bg-[var(--danger-bg)] px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-3 text-[12.5px]">
            <span className="text-[var(--danger)] inline-flex items-center gap-1.5">
              <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
              {liveNativeErrorText}
            </span>
            <div className="flex items-center gap-2 shrink-0 text-[12px]">
              {nativeState?.captureProblemCode === 'microphone_denied' && props.onOpenMicrophoneSettings && (
                <button
                  type="button"
                  onClick={props.onOpenMicrophoneSettings}
                  className="font-medium text-[var(--danger)] hover:underline"
                >
                  打开麦克风权限设置
                </button>
              )}
              {nativeState?.captureProblemCode === 'system_audio_denied' && props.onOpenSystemAudioSettings && (
                <button
                  type="button"
                  onClick={props.onOpenSystemAudioSettings}
                  className="font-medium text-[var(--danger)] hover:underline"
                >
                  打开系统音频权限设置
                </button>
              )}
              <button
                type="button"
                onClick={props.onOpenAudioSettings}
                className="text-[var(--body-ink)] hover:underline"
              >
                语音设置
              </button>
            </div>
          </div>
        )}

        {speechAuth?.authorized && !speechAuth.revoked && speechAuth.provider && speechAuth.provider !== 'apple_local' && (
          <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)] px-3.5 py-2 flex items-center justify-between gap-2 text-[12.5px]">
            <span className="text-[var(--body-ink)]">
              已授权上传音频至 {SPEECH_PROVIDER_LABELS[speechAuth.provider] || speechAuth.provider}
              {speechAuth.destination ? `（${speechAuth.destination}）` : ''}
            </span>
            {isOwner && !isEnded && (
              <button
                type="button"
                onClick={() => void props.onRevokeSpeech()}
                className="text-[var(--danger)] hover:underline font-medium shrink-0"
              >
                撤回音频上传授权
              </button>
            )}
          </div>
        )}

        {speechGaps.length > 0 && (
          <details className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2 text-[12.5px]">
            <summary className="cursor-pointer font-medium text-[var(--warning)] select-none">
              有 {speechGaps.length} 段音频未能完成实时转写（点击查看时段与原因）
            </summary>
            <ul className="mt-2 space-y-1.5 text-[var(--body-ink)]">
              {speechGaps.map((gap, idx) => {
                const reasonText =
                  (gap.code && SPEECH_GAP_REASONS[gap.code]) ||
                  gap.reason ||
                  gap.detail ||
                  '语音识别短暂中断'
                const range =
                  typeof gap.audio_start_ms === 'number' && typeof gap.audio_end_ms === 'number'
                    ? `${audioTime(gap.audio_start_ms)} - ${audioTime(gap.audio_end_ms)}`
                    : ''
                return (
                  <li key={gap.id || idx} className="flex flex-wrap items-center justify-between gap-2">
                    <span>
                      {gap.source ? `[${SPEECH_SOURCE_LABELS[gap.source] || gap.source}] ` : ''}
                      {range ? `${range} · ` : ''}
                      {reasonText}
                      {gap.causes?.length ? `（${gap.causes.join(' → ')}）` : ''}
                    </span>
                    {gap.recording_id && nativeAvailable && (
                      <button
                        type="button"
                        onClick={() => props.onOpenRecording(gap.recording_id!)}
                        className="text-[var(--accent-ink)] hover:underline font-medium"
                      >
                        打开原录音
                      </button>
                    )}
                  </li>
                )
              })}
            </ul>
            <div className="mt-2 flex items-center gap-3 text-[12px]">
              <button type="button" onClick={props.onOpenAudioSettings} className="text-[var(--accent-ink)] hover:underline">
                检查语音设置
              </button>
            </div>
          </details>
        )}

        {showResearchWarning && (
          <div className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2 flex items-center justify-between gap-3 text-[12.5px]">
            <span className="text-[var(--warning)] inline-flex items-center gap-1.5">
              <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
              {snapshot.capabilities?.model_enabled === false
                ? '文字模型尚未启用，当前仅进行语音转写。'
                : '本场会议未启用联网查证授权。'}
            </span>
            <div className="flex items-center gap-2 shrink-0">
              {isOwner && snapshot.capabilities?.model_enabled !== false && (
                <button
                  type="button"
                  onClick={props.onOpenPermissionsDialog}
                  className="font-medium text-[var(--accent-ink)] hover:underline"
                >
                  启用本场查证
                </button>
              )}
              <button
                type="button"
                onClick={props.onOpenSettings}
                className="text-[var(--body-ink)] hover:underline"
              >
                前往设置 →
              </button>
            </div>
          </div>
        )}

        {meeting.coordinator_error && (
          <div className="rounded-xl border border-[var(--danger-line)] bg-[var(--danger-bg)] px-3.5 py-2 flex items-center justify-between gap-3 text-[12.5px]">
            <span className="text-[var(--danger)]">{meeting.coordinator_error}</span>
            <button
              type="button"
              onClick={() => void props.onRetryCoordinator()}
              className="inline-flex items-center gap-1 font-medium text-[var(--danger)] hover:underline shrink-0"
            >
              <RefreshCw className="w-3.5 h-3.5" />
              重试问题识别
            </button>
          </div>
        )}

        {detectionTasks.length > 0 && (
          <details className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2 text-[12.5px]">
            <summary className="cursor-pointer font-medium text-[var(--warning)] select-none">
              有 {detectionTasks.length} 条问题识别待核查
            </summary>
            <div className="mt-2 space-y-2">
              {detectionTasks.map((task) => (
                <div
                  key={task.id}
                  className="rounded-lg bg-[var(--surface)]/80 border border-[var(--line)] px-3 py-2 flex flex-wrap items-center justify-between gap-2"
                >
                  <div className="min-w-0">
                    <div className="text-[var(--text)] font-medium">
                      {task.summary || task.question_title || '待核查识别片段'}
                    </div>
                    {task.reason && <div className="text-[12px] text-[var(--muted)]">{task.reason}</div>}
                  </div>
                  <div className="flex items-center gap-2 shrink-0 text-[12px]">
                    {task.question_id && (
                      <button
                        type="button"
                        onClick={() => props.onSelectQuestion(task.question_id!)}
                        className="text-[var(--accent-ink)] hover:underline"
                      >
                        查看相关问题
                      </button>
                    )}
                    {task.segment_id && (
                      <button
                        type="button"
                        onClick={() => props.onLocateSegment(task.segment_id!)}
                        className="text-[var(--body-ink)] hover:underline"
                      >
                        定位转写
                      </button>
                    )}
                    <button
                      type="button"
                      disabled={detectionBusy !== null}
                      onClick={() => void handleDetectionAction(task.id, 'retry')}
                      className="text-[var(--accent-ink)] hover:underline disabled:opacity-50"
                    >
                      重试
                    </button>
                    <button
                      type="button"
                      disabled={detectionBusy !== null}
                      onClick={() => void handleDetectionAction(task.id, 'dismiss')}
                      className="text-[var(--muted)] hover:text-[var(--danger)] disabled:opacity-50"
                    >
                      忽略
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </details>
        )}

        {isSynthetic && (
          <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)] px-3.5 py-2 flex items-center justify-between gap-3 text-[12.5px]">
            <span className="text-[var(--body-ink)]">
              示例资料 · 不使用麦克风，不调用联网服务
            </span>
            <button
              type="button"
              onClick={() => void props.onRunDemo()}
              className="mac-btn-primary !h-[28px] !px-3 text-[12px]"
            >
              播放示例流程
            </button>
          </div>
        )}
      </div>

      {/* Dedicated translucent tab bar row */}
      <div className="px-5 py-2.5 border-b border-[var(--line)] bg-[var(--surface-translucent)] backdrop-blur-xl flex flex-wrap items-center justify-between gap-3 shrink-0">
        <GlassTabs
          key={`meeting-tabs-${effectiveTheme}-${layout}`}
          aria-label="会议内容"
          size="sm"
          value={effectiveTab}
          onValueChange={(v) => props.onMeetingTabChange(v)}
          className="vera-glass-tabs"
          highlightClassName="bg-white dark:bg-[#364156] shadow-[0_1px_2px_rgba(15,23,42,0.08)]"
          options={[
            { value: 'transcript' as MeetingTabKey, label: `实时转写 ${snapshot.segment_count ?? segments.length}` },
            { value: 'summary' as MeetingTabKey, label: '会议纪要' },
            ...(layout === 'a'
              ? [{ value: 'questions' as MeetingTabKey, label: `查证问题 ${questions.length}` }]
              : []),
            { value: 'files' as MeetingTabKey, label: '会议文件' },
          ]}
        />

        <div className="flex items-center gap-2 shrink-0">
          {!isEnded && (
            <button
              id="research-control"
              type="button"
              disabled={automationBusy}
              onClick={() => void handleToggleAutomation()}
              className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
            >
              {meeting.research_paused ? (
                <>
                  <Play className="w-3 h-3 text-[var(--success)]" />
                  恢复自动查证
                </>
              ) : (
                <>
                  <Pause className="w-3 h-3 text-[var(--muted)]" />
                  暂停自动查证
                </>
              )}
            </button>
          )}
          <span className="text-[11.5px] text-[var(--muted)] hidden md:inline">{syncStatus}</span>
        </div>
      </div>

      {/* Main Content Split: Focus (2-col) vs Panorama (3-col) */}
      <div className="flex-1 min-h-0 flex overflow-hidden">
        {/* Left pane: Transcript / Summary / Questions(Focus) / Files / In-Meeting Search */}
        <div
          className={`min-w-0 min-h-0 flex flex-col border-r border-[var(--line)] ${
            layout === 'b' ? 'w-[42%]' : 'flex-1'
          }`}
        >
          {fullSearchOpen ? (
            <MeetingSearchPane
              query={searchQuery}
              filter={searchFilter}
              result={searchResult}
              loading={searchLoading}
              effectiveTheme={effectiveTheme}
              onFilterChange={props.onSearchFilterChange}
              onLoadMore={props.onLoadMoreSearch}
              onSelectSegment={props.onLocateSegment}
              onSelectQuestion={(qid) => {
                props.onCloseFullSearch()
                props.onSelectQuestion(qid)
              }}
              onClose={props.onCloseFullSearch}
            />
          ) : effectiveTab === 'transcript' ? (
            <TranscriptPane
              meeting={meeting}
              effectiveTheme={effectiveTheme}
              segments={segments}
              questions={questions}
              hasMoreOlder={hasMoreOlder}
              showingOlderPage={showingOlderPage}
              loadingOlder={loadingOlder}
              followLatest={followLatest}
              focusedSegmentId={focusedSegmentId}
              selectedQuestionId={selectedQuestionId}
              isListening={isListeningThis}
              isImporting={isImportingThis || ACTIVE_IMPORT_STATES.has(importState)}
              onFollowLatestChange={props.onFollowLatestChange}
              onLoadOlder={props.onLoadOlderSegments}
              onReturnToLatest={props.onReturnToLatestSegments}
              onInspectSegment={props.onInspectSegment}
              onSelectQuestion={(qid) => props.onSelectQuestion(qid)}
              onAddUtterance={props.onAddUtterance}
              onOpenQuestionFromComposer={(prefill) => props.onOpenQuestionDialog(prefill)}
            />
          ) : effectiveTab === 'summary' ? (
            <div className="h-full min-h-0 overflow-y-auto vera-scroll px-6 py-5 space-y-4">
              <div className="flex items-center justify-between gap-3 border-b border-[var(--line)] pb-3">
                <div>
                  <h2 className="text-[15.5px] font-semibold text-[var(--text)]">会议纪要</h2>
                  <p className="text-[12px] text-[var(--muted)] mt-0.5">
                    {summaryStateLabel(meeting.summary?.state || meeting.summary_state)}
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  {isOwner && (
                    <>
                      <button
                        type="button"
                        onClick={props.onOpenSummaryRevisionDialog}
                        className="mac-btn-primary !h-[30px] !px-3 text-[12px]"
                      >
                        修订纪要
                      </button>
                      <button
                        type="button"
                        onClick={props.onOpenSummaryFeedbackDialog}
                        className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
                      >
                        反馈写法
                      </button>
                    </>
                  )}
                  <button
                    type="button"
                    onClick={() => void props.onRegenerateSummary(true)}
                    className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
                  >
                    重新生成
                  </button>
                </div>
              </div>
              {summaryFailure && (
                <div className="rounded-xl border border-[var(--danger-line)] bg-[var(--danger-bg)] px-3.5 py-2.5 text-[12.5px] text-[var(--danger)]">
                  {summaryFailure}
                </div>
              )}
              {summaryLoading ? (
                <p className="text-[13px] text-[var(--muted)] py-8">正在加载会议纪要…</p>
              ) : summaryContent ? (
                <MarkdownView content={summaryContent} />
              ) : (
                <div className="py-12 text-center space-y-2">
                  <p className="text-[14px] font-medium text-[var(--text)]">会议纪要尚未生成</p>
                  <p className="text-[12.5px] text-[var(--muted)]">
                    会议结束后会自动整理纪要，也可点击右上角手动生成。
                  </p>
                </div>
              )}
            </div>
          ) : effectiveTab === 'questions' ? (
            <QuestionsPane
              questions={questions}
              selectedQuestionId={selectedQuestionId}
              filter={queueFilter}
              isEnded={isEnded}
              effectiveTheme={effectiveTheme}
              onFilterChange={props.onQueueFilterChange}
              onSelectQuestion={(qid) => props.onSelectQuestion(qid)}
              onAddQuestion={() => props.onOpenQuestionDialog()}
            />
          ) : (
            <MeetingFilesPane
              meeting={meeting}
              isOwner={isOwner}
              nativeAvailable={nativeAvailable}
              previewKind={filePreviewKind}
              previewTitle={filePreviewKind === 'summary' ? '会议纪要' : '完整转写'}
              previewContent={filePreviewContent}
              previewLoading={filePreviewLoading}
              onOpenFolder={props.onOpenMeetingFolder}
              onOpenPreview={props.onOpenFilePreview}
              onClosePreview={props.onCloseFilePreview}
              onDownloadTranscript={props.onDownloadTranscript}
              onRetryArchive={props.onRetryArchive}
              onRegenerateSummary={props.onRegenerateSummary}
              onMergeAudio={props.onMergeAudio}
              onOpenRecording={props.onOpenRecording}
              onRetranscribeRecording={props.onRetranscribeRecording}
              onOpenSummaryRevision={props.onOpenSummaryRevisionDialog}
              onOpenSummaryFeedback={props.onOpenSummaryFeedbackDialog}
            />
          )}
        </div>

        {/* Middle pane in Panorama mode: Questions Queue */}
        {layout === 'b' && (
          <div className="w-[26%] min-w-[296px] min-h-0 border-r border-[var(--line)]">
            <QuestionsPane
              questions={questions}
              selectedQuestionId={selectedQuestionId}
              filter={queueFilter}
              isEnded={isEnded}
              effectiveTheme={effectiveTheme}
              onFilterChange={props.onQueueFilterChange}
              onSelectQuestion={(qid) => props.onSelectQuestion(qid)}
              onAddQuestion={() => props.onOpenQuestionDialog()}
            />
          </div>
        )}

        {/* Right pane: Evidence Dossier */}
        <div
          className={`min-w-0 min-h-0 ${
            layout === 'b' ? 'flex-1' : 'w-[42%] max-w-[520px] min-w-[340px]'
          }`}
        >
          <DossierPane
            question={selectedQuestion}
            document={selectedDoc}
            documentContent={selectedDocContent}
            documentLoading={selectedDocLoading}
            detailTab={detailTab}
            showBackButton={layout === 'a' && Boolean(selectedQuestion)}
            effectiveTheme={effectiveTheme}
            serverOffsetMs={serverOffsetMs}
            nowMs={nowMs}
            onBack={() => {
              props.onSelectQuestion(null)
              props.onMeetingTabChange('questions')
            }}
            onDetailTabChange={props.onDetailTabChange}
            onLocateSegment={props.onLocateSegment}
            onInspectTranscriptSource={props.onInspectSegmentById}
            onQuestionAction={props.onQuestionAction}
            onEditQuestion={(q) => props.onOpenQuestionDialog(undefined, q)}
            onSetPublicQuery={props.onOpenPublicQueryDialog}
            onMemoryEntryAction={props.onMemoryEntryAction}
          />
        </div>
      </div>
    </section>
  )
}
