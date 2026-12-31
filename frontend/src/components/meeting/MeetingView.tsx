import {postNative} from '../../lib/nativeBridge'
import {SpeakerLiveMatch} from './SpeakerLiveMatch'
import {SpeakerCleanup} from './SpeakerCleanup'
import {SpeakerViewFence} from '../meeting/SpeakerViewFence'
import { TranscriptReadingActions, type ReadingAction } from './TranscriptReadingActions'
import { detectionStatus } from '../../lib/detectionStatus'
import type { LocalApi } from './LocalMeetingMaterials'
import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useLiveClock } from '../../hooks/useLiveClock'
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
import { SpeakerNamedReading } from './SpeakerOutputs'
import { SpeakerReview } from './SpeakerReview'
import { SpeakerLocalBar, type SpeakerFilterValue } from './SpeakerLocalBar'
import { getSegmentTailTransition, segmentKey } from '../../lib/snapshotMerge'
import { deriveSpeakerLiveFollowMode } from './SpeakerEditScope'
import { useSpeakerLocalMeeting } from './useSpeakerLocalMeeting'
import { TranscriptPane } from './TranscriptPane'
import {
  loaded,
  matchesQuestionTab,
  projectMeetingSearch,
  questionPresentation,
  selectCurrentQuestionById,
  selectCurrentQuestions,
  validAnchorRef,
} from './questionPresentation'
import { MeetingSearchPane, type SearchFilterKind } from './MeetingSearchPane'
import { QuestionsPane, type QueueFilterKind } from './QuestionsPane'
import { DossierPane } from './DossierPane'
import { MeetingLearning } from './MeetingLearning'
import { SummaryAction } from './SummaryAction'
import { MinutesWorkspace, LivePersonalNotes } from './MinutesWorkspace'
import {
  OriginalDateModal,
  PreMeetingSummaryCard,
  SourceQuoteDrawer,
} from './continuity'
import type { ContinuitySourceRef } from '../../lib/memoryV31Types'
import type { MinutesEdits } from './MinutesDraft'
import { ClaimAuditPane } from './ClaimAuditPane'
import { MeetingFilesPane } from './MeetingFilesPane'
import { MarkdownView } from '../common/MarkdownView'
import { LazyDetails } from '../common/LazyDetails'
import type { BackgroundLiveMeetingInfo } from '../../lib/navigation'
import type {
  AuditPromoteContext,
  AudioSourceKind,
  ClaimAuditDocument,
  ClaimAuditItem,
  DetailTabKey,
  DocumentRecord,
  LayoutPreference,
  MeetingRecord,
  MeetingSearchResult,
  MeetingSnapshot,
  MeetingTabKey,
  NativeState,
  QuestionRecord,
  RecordingInfo,
  SpeechGapRecord,
  TranscriptSegment,
} from '../../lib/types'
import {
  audioTime,
  formatDetectionIssues,
  formatSpeechGapCause,
  formatTime,
  meetingDurationInfo,
  usesMinutesDocument,
  SPEECH_GAP_REASONS,
  SPEECH_PROVIDER_LABELS,
  SPEECH_SOURCE_LABELS,
  summaryPresentation,
} from '../../lib/format'

const DISMISSED_SPEECH_GAPS_STORAGE_KEY = 'vera:dismissed-speech-gaps:v1'
const DISMISSED_SPEECH_GAPS_MAX_KEYS = 200
const ENDED_BENIGN_STOP_TAIL_MS = 15_000
const ACTIVE_BENIGN_STOP_TAIL_MS = 1_000

function readDismissedSpeechGapsMap(): Record<string, string> {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return {}
    const raw = window.localStorage.getItem(DISMISSED_SPEECH_GAPS_STORAGE_KEY)
    if (!raw) return {}
    const parsed = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
    const out: Record<string, string> = {}
    for (const [key, val] of Object.entries(parsed)) {
      if (typeof val === 'string') out[key] = val
    }
    return out
  } catch {
    return {}
  }
}

function writeDismissedSpeechGapsMap(map: Record<string, string>): void {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return
    const entries = Object.entries(map)
    const bounded =
      entries.length > DISMISSED_SPEECH_GAPS_MAX_KEYS
        ? Object.fromEntries(entries.slice(entries.length - DISMISSED_SPEECH_GAPS_MAX_KEYS))
        : map
    window.localStorage.setItem(DISMISSED_SPEECH_GAPS_STORAGE_KEY, JSON.stringify(bounded))
  } catch {
    // Ignore storage quota or restricted WebView errors; in-memory dismissal remains active.
  }
}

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

type CaptureInterruptionSaveState = 'saved' | 'saving' | 'no_audio' | 'failed'

const CAPTURE_INTERRUPTED_BANNERS: Record<
  string,
  Record<CaptureInterruptionSaveState, string>
> = {
  system_sleep: {
    saved:
      '系统休眠已暂停本轮收听，休眠前可用录音已自动保存；如需继续记录请手动开启新一轮收听。',
    saving: '系统休眠已暂停本轮收听，正在确认录音保存状态…',
    no_audio:
      '系统休眠已暂停本轮收听，本轮尚未录到有效音频；如需继续记录请手动开启新一轮收听。',
    failed:
      '系统休眠已暂停本轮收听，录音保存异常，请检查磁盘空间与会议文件后再继续。',
  },
  device_changed: {
    saved:
      '音频输入或输出设备发生变化，本轮收听已自动暂停并保存前段录音；确认音源后可点击「继续收听」。',
    saving: '音频输入或输出设备发生变化，正在确认前段录音保存状态…',
    no_audio:
      '音频输入或输出设备发生变化，本轮收听已自动暂停（本轮尚未录到有效音频）；确认音源后可点击「继续收听」。',
    failed:
      '音频输入或输出设备发生变化，前段录音保存异常，请检查磁盘空间与会议文件后再继续。',
  },
  capture_overflow: {
    saved:
      '音频采集缓冲积压导致本轮收听中断，前段可用录音已保存；请点击「继续收听」开启新一轮记录。',
    saving: '音频采集缓冲积压导致本轮收听中断，正在确认录音保存状态…',
    no_audio:
      '音频采集缓冲积压导致本轮收听中断，本轮尚未录到有效音频；请点击「继续收听」开启新一轮记录。',
    failed:
      '音频采集缓冲积压导致本轮收听中断，录音保存异常，请检查磁盘空间与会议文件后再继续。',
  },
}

function sleepRecordingMessage(track?: string, epoch?: string, recordingId?: string): string {
  if (track === 'missing' || track === 'no_audio') return '本轮未录到有效音频'
  if (track === 'failed') return '录音保存异常'
  if (track === 'saved' || track === 'partial' || recordingId) return '休眠前录音已保存'
  if (epoch === 'failed') return '录音保存异常'
  if (epoch === 'no_audio') return '本轮未录到有效音频'
  if (track === 'recording' || track === 'copying' || epoch === 'recording') {
    return '正在确认录音保存状态'
  }
  return '该音源录音保存状态未确认'
}

function resolveInterruptedCaptureSaveState(
  meeting: MeetingRecord,
  allGaps: SpeechGapRecord[],
  interruptedCode: string,
  nativeState: NativeState | null,
  isBoundToNative: boolean,
): CaptureInterruptionSaveState {
  const epochs = meeting.capture_epochs ?? {}
  let targetEpochId = meeting.capture?.interrupted_epoch || ''
  if (!targetEpochId) {
    for (let i = allGaps.length - 1; i >= 0; i--) {
      const g = allGaps[i]
      if (g.code === interruptedCode && g.capture_epoch) {
        targetEpochId = g.capture_epoch
        break
      }
    }
  }
  if (!targetEpochId) {
    let latestStarted = -Infinity
    for (const [epId, ep] of Object.entries(epochs)) {
      const started = typeof ep?.started_at === 'number' ? ep.started_at : 0
      if (started >= latestStarted) {
        latestStarted = started
        targetEpochId = epId
      }
    }
  }

  const targetEpoch = targetEpochId ? epochs[targetEpochId] : undefined
  const relevantRecordings = (meeting.recordings ?? []).filter((r) =>
    targetEpochId ? (r.epoch || r.capture_epoch) === targetEpochId : r.source !== 'file',
  )

  // A failed finish can leave the individual tracks marked as recording.
  if (targetEpoch?.state === 'failed') return 'failed'

  if (
    (isBoundToNative && nativeState?.captureState === 'stopping') ||
    targetEpoch?.state === 'recording' ||
    relevantRecordings.some((r) => r.state === 'recording' || r.state === 'copying')
  ) {
    return 'saving'
  }

  const epochSettled =
    targetEpoch?.state === 'complete' ||
    targetEpoch?.state === 'with_gaps' ||
    targetEpoch?.state === 'no_audio'
  const nativeFailedThisMeeting = Boolean(
    nativeState?.captureFinish === 'failed' &&
      nativeState.captureFinishMeetingId === meeting.id &&
      !epochSettled,
  )
  if (
    nativeFailedThisMeeting ||
    relevantRecordings.some((r) => r.state === 'failed')
  ) {
    return 'failed'
  }

  if (
    relevantRecordings.some((r) => r.state === 'saved' || r.state === 'partial') ||
    targetEpoch?.state === 'complete' ||
    targetEpoch?.state === 'with_gaps'
  ) {
    return 'saved'
  }

  return 'no_audio'
}

export interface MinutesRunRequest {
  meetingId: string
  confirmResend: boolean
}

export interface MeetingViewProps {
  speakerProfilesAvailable?: boolean
  speakerLocalAvailable?: boolean
  localApi?: LocalApi
  consumeBootPrefetchedMinutes?: (path: string) => Promise<unknown> | null
  snapshot: MeetingSnapshot | null
  loading: boolean
  snapshotFailed?: boolean
  detectionPending?: boolean
  onRetrySnapshot?: () => void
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
  nowMs?: number
  meetingTab: MeetingTabKey
  detailTab: DetailTabKey
  queueFilter: QueueFilterKind
  selectedQuestionId: string | null
  questionLocateSeq?: number
  summaryContent: string | null
  summaryLoading: boolean
  summaryLoadError?: string | null
  onRetrySummaryLoad?: () => void
  filePreviewKind: 'transcript' | 'summary' | null
  filePreviewContent: string | null
  filePreviewLoading: boolean
  filePreviewFailed?: boolean
  segments: TranscriptSegment[]
  hasMoreOlder: boolean
  showingOlderPage: boolean
  loadingOlder: boolean
  followLatest: boolean
  focusedSegmentId: string | null
  focusRequestSeq?: number
  fullSearchOpen: boolean
  searchQuery: string
  searchFilter: SearchFilterKind
  searchResult: MeetingSearchResult | null
  searchPayload?: { query: string; result: MeetingSearchResult } | null
  searchLoading: boolean
  syncStatus: string
  onRetryTranscriptGap?: () => void
  onMeetingTabChange: (tab: MeetingTabKey) => void
  onDetailTabChange: (tab: DetailTabKey) => void
  onQueueFilterChange: (filter: QueueFilterKind) => void
  onSelectQuestion: (id: string | null) => void
  onFollowLatestChange: (follow: boolean) => void
  onClearFocusedSegment?: () => void
  onLoadOlderSegments: () => void
  onReturnToLatestSegments: () => void
  onInspectSegment: (seg: TranscriptSegment) => void
  authGeneration?: number
  onEvidenceDenied?: () => void
  awaitingRefresh?: (id: string) => boolean
  questionFeedback?: string
  evidenceCurrent?: (meetingId: string, generation: number) => boolean
  onLocateSegment: (segmentId: string) => void
  onAddUtterance: (meetingId: string, text: string) => Promise<void>
  onOpenQuestionDialog: (
    prefill?: string,
    editQuestion?: QuestionRecord,
    auditPromoteContext?: AuditPromoteContext,
  ) => void
  summarySubTab?: 'summary' | 'claim_audit'
  onSummarySubTabChange?: (tab: 'summary' | 'claim_audit') => void
  claimAuditDoc?: ClaimAuditDocument | null
  claimAuditLoading?: boolean
  claimAuditError?: string | null
  returnToClaimAuditVisible?: boolean
  onReturnToClaimAudit?: () => void
  onOverrideSceneGate?: () => Promise<void>
  onRunClaimAudit?: (confirmReplace: boolean) => Promise<void>
  onClaimAuditItemAction?: (item: ClaimAuditItem, action: 'ack' | 'dismiss') => Promise<void>
  onInspectMinuteSource?: (segmentId: string, revision?: number) => void
  onInspectAuditSource?: (segmentId: string) => void
  onRetryClaimAuditLoad?: () => void
  onNotify?: (message: string) => void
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
  onSelectAudioSource?: (source: AudioSourceKind) => void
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
  onOpenSpeakerSettings?: () => void
  onOpenMicrophoneSettings?: () => void
  onOpenSystemAudioSettings?: () => void
  onOpenSettings: () => void
  onOpenObsidianSettings?: () => void
  minutesEdits?: MinutesEdits
  onOpenFeishuSettings?: () => void
  onFocusSegmentOnly?: (segmentId: string) => void
  onOpenFilePreview: (kind: 'transcript' | 'summary') => Promise<void>
  onCloseFilePreview: () => void
  onDownloadTranscript: () => Promise<void>
  onTranscriptReading?: ReadingAction
  readingEvidenceReady?: boolean
  onRetryArchive: () => Promise<void>
  onRegenerateSummary: (regenerate: boolean, minutes?: MinutesRunRequest) => Promise<void>
  onMergeAudio: () => Promise<void>
  onOpenRecording: (fileId: string) => void
  onRetranscribeRecording: (fileId: string) => void
  onContinueImport: () => void
  onRestartImport: () => void
  onSearchFilterChange: (filter: SearchFilterKind) => void
  onLoadMoreSearch: () => void
  onCloseFullSearch: () => void
  displayShared?: boolean
  onExitDisplayShared?: () => void
  onOpenTranscriptSource?: (meetingId: string, segmentId: string) => void
  localOnlyActive?: boolean
}

export const MeetingView = memo(function MeetingView(props: MeetingViewProps) {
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
    focusRequestSeq = 0,
    fullSearchOpen,
    searchQuery,
    searchFilter,
    searchResult,
    searchLoading,
    syncStatus,
    displayShared = false,
    onExitDisplayShared,
    onOpenTranscriptSource,
    localOnlyActive = false,
  } = props

  const [detectionBusy, setDetectionBusy] = useState<string | null>(null)
  const [evidencePinnedSegmentId, setEvidencePinnedSegmentId] = useState<string | null>(null)
  const [pendingLocate, setPendingLocate] = useState<{ segmentId: string; seq: number } | null>(null)
  const pendingLocateSeqRef = useRef(0)
  const summaryScrollRef = useRef<HTMLDivElement | null>(null)
  const [showAllNotices, setShowAllNotices] = useState(false)
  const [editingDocument, setEditingDocument] = useState(false)
  const [dateModalOpen, setDateModalOpen] = useState(false)
  const dateTriggerRef = useRef<HTMLButtonElement | null>(null)
  const [quoteDrawer, setQuoteDrawer] = useState<{
    open: boolean
    title: string
    subtitle?: string
    quotes: ContinuitySourceRef[]
    returnFocusTo?: HTMLElement | null
    relinkAction?: {
      label: string
      busy?: boolean
      onRelink: () => void
    } | null
  }>({
    open: false,
    title: '',
    quotes: [],
  })

  const openQuoteDrawer = useCallback(
    (opts: {
      title: string
      subtitle?: string
      quotes: ContinuitySourceRef[]
      triggerEl?: HTMLElement | null
      relinkAction?: {
        label: string
        busy?: boolean
        onRelink: () => void
      } | null
    }) => {
      if (displayShared) return
      setQuoteDrawer({
        open: true,
        title: opts.title,
        subtitle: opts.subtitle,
        quotes: opts.quotes,
        returnFocusTo: opts.triggerEl ?? (document.activeElement as HTMLElement | null),
        relinkAction: opts.relinkAction ?? null,
      })
    },
    [displayShared],
  )

  const closeQuoteDrawer = useCallback(() => {
    setQuoteDrawer((prev) => (prev.open ? { ...prev, open: false, relinkAction: null } : prev))
  }, [])

  const snapMeetingId = snapshot?.meeting.id ?? null
  const snapMeetingState = snapshot?.meeting.state ?? ''
  const snapIsDemo = snapshot?.meeting.mode === 'demo'
  const snapIsSynthetic = snapshot?.meeting.data_scope === 'synthetic'
  const snapIsAudioFile = snapshot?.meeting.input_kind === 'audio_file'
  const snapBoundToNative = Boolean(snapMeetingId && nativeState?.meetingId === snapMeetingId)
  const snapIsListening = !snapIsAudioFile && snapBoundToNative && nativeState?.captureState === 'listening'
  const snapImportState =
    (snapshot?.meeting.audio_retranscription &&
    VISIBLE_IMPORT_BANNER_STATES.has(snapshot.meeting.audio_retranscription.state || '')
      ? snapshot.meeting.audio_retranscription.state
      : snapshot?.meeting.audio_import?.state || snapshot?.meeting.audio_retranscription?.state) || ''
  const snapIsImporting =
    (snapBoundToNative && (nativeState?.captureState === 'importing' || nativeState?.captureState === 'stopping')) ||
    ACTIVE_IMPORT_STATES.has(snapImportState)

  useEffect(() => {
    setEvidencePinnedSegmentId(null)
    setPendingLocate(null)
    setShowAllNotices(false)
    setDateModalOpen(false)
    setQuoteDrawer((prev) => (prev.open ? { ...prev, open: false, relinkAction: null } : prev))
  }, [snapMeetingId])

  useEffect(() => {
    if (displayShared) {
      setDateModalOpen(false)
      setQuoteDrawer((prev) => (prev.open ? { ...prev, open: false, relinkAction: null } : prev))
    }
  }, [displayShared])

  useEffect(() => {
    if (followLatest) {
      setEvidencePinnedSegmentId(null)
      setPendingLocate(null)
    }
  }, [followLatest])

  const lastFinalSeg = useMemo(() => {
    for (let i = segments.length - 1; i >= 0; i--) {
      const s = segments[i]
      if (s.type === 'transcript.final' && !s.interim) return s
    }
    return undefined
  }, [segments])
  const lastFinalSegmentKey = lastFinalSeg
    ? `${lastFinalSeg.segment_id || lastFinalSeg.id || ''}:${lastFinalSeg.revision ?? 1}`
    : ''
  const speakerLocalContextOk = Boolean(
    isOwner &&
      nativeAvailable &&
      !props.snapshotFailed &&
      props.localApi &&
      snapMeetingId &&
      !snapIsDemo &&
      (props.speakerLocalAvailable === true || snapshot?.capabilities?.speaker_local_available === true),
  )
  const speakerLocal = useSpeakerLocalMeeting({
    api: props.localApi,
    meetingId: snapMeetingId,
    enabledByContext: speakerLocalContextOk,
    featureEnabledHint: snapshot?.capabilities?.speaker_local_enabled === true,
    meetingState: snapMeetingState,
    isListening: snapIsListening,
    isImporting: snapIsImporting,
    lastFinalSegmentKey,
    onNotify: props.onNotify,
  })
  const speakerModelsInstalled = nativeState?.speakerModels?.status === 'installed'

  const currentQuestions = useMemo(
    () => (snapshot ? selectCurrentQuestions(snapshot.questions) : []),
    [snapshot?.questions],
  )

  const speakerFilterActive =
    speakerLocal.filter !== 'all' && Boolean(speakerLocal.view?.enabled)
  const filteredTranscriptSegments = useMemo(() => {
    if (!speakerFilterActive) return segments
    const segMap = speakerLocal.view?.segments
    if (!segMap) return []
    const filterKey = speakerLocal.filter
    const targetGroup = filterKey.startsWith('group:') ? filterKey.slice(6) : null
    return segments.filter((seg) => {
      const sid = seg.segment_id
      if (!sid) return false
      const info = segMap[sid]
      if (!info) return false
      if (filterKey === 'overlap') return info.state === 'overlap'
      if (targetGroup !== null) return info.group === targetGroup
      return true
    })
  }, [segments, speakerFilterActive, speakerLocal.filter, speakerLocal.view?.segments])

  // A QA-only capability issued by the owner-authenticated loopback backend. Never infer access from native model availability.
  const speakerReviewVersion =
    snapshot &&
    props.localApi &&
    props.authGeneration !== undefined &&
    props.evidenceCurrent &&
    props.readingEvidenceReady &&
    !props.snapshotFailed &&
    props.nativeAvailable &&
    isOwner &&
    snapIsSynthetic &&
    !snapIsAudioFile &&
    ['active', 'ended'].includes(snapMeetingState) &&
    snapshot.capabilities?.speaker_attribution_review === true &&
    Number.isSafeInteger(snapshot.capabilities.speaker_attribution_version) &&
    (snapshot.capabilities.speaker_attribution_version ?? -1) >= 0
      ? snapshot.capabilities.speaker_attribution_version
      : undefined

  const handleFollowLatestChange = useCallback(
    (follow: boolean) => {
      if (follow) {
        setEvidencePinnedSegmentId(null)
        setPendingLocate(null)
      }
      props.onFollowLatestChange(follow)
    },
    [props.onFollowLatestChange],
  )

  const handleConsumePendingLocate = useCallback((seq: number) => {
    setPendingLocate((prev) => (prev && prev.seq === seq ? null : prev))
  }, [])

  // Auto-clear speaker filter if a focused segment locate targets a segment outside the active speaker filter
  useEffect(() => {
    if (!focusedSegmentId || !speakerFilterActive) return
    const inFiltered = filteredTranscriptSegments.some(
      (seg) => (seg.segment_id || seg.id) === focusedSegmentId,
    )
    if (!inFiltered && segments.some((seg) => (seg.segment_id || seg.id) === focusedSegmentId)) {
      speakerLocal.setFilter('all')
    }
  }, [
    focusedSegmentId,
    focusRequestSeq,
    speakerFilterActive,
    filteredTranscriptSegments,
    segments,
    speakerLocal.setFilter,
  ])

  const revealCallbacksRef = useRef({
    onFollowLatestChange: handleFollowLatestChange,
    onClearFocusedSegment: props.onClearFocusedSegment,
    onMeetingTabChange: props.onMeetingTabChange,
    setSpeakerFilter: speakerLocal.setFilter,
  })
  revealCallbacksRef.current = {
    onFollowLatestChange: handleFollowLatestChange,
    onClearFocusedSegment: props.onClearFocusedSegment,
    onMeetingTabChange: props.onMeetingTabChange,
    setSpeakerFilter: speakerLocal.setFilter,
  }

  const handleAddQuestion = useCallback(() => {
    props.onOpenQuestionDialog()
  }, [props.onOpenQuestionDialog])

  const handleBackFromDossier = useCallback(() => {
    props.onSelectQuestion(null)
  }, [props.onSelectQuestion])

  const handleEditDossierQuestion = useCallback(
    (q: QuestionRecord) => {
      props.onOpenQuestionDialog(undefined, q)
    },
    [props.onOpenQuestionDialog],
  )

  const handleOpenQuestionFromComposer = useCallback(
    (prefill: string) => {
      props.onOpenQuestionDialog(prefill)
    },
    [props.onOpenQuestionDialog],
  )

  const latestSegmentsRef = useRef(segments)
  latestSegmentsRef.current = segments

  const questionReferencedSegIds = useMemo(() => {
    const ids = new Set<string>()
    for (let i = 0; i < currentQuestions.length; i++) {
      const q = currentQuestions[i]
      if (q.anchor_ref?.segment_id) ids.add(q.anchor_ref.segment_id)
      if (Array.isArray(q.source_refs)) {
        for (let j = 0; j < q.source_refs.length; j++) {
          const sid = q.source_refs[j]?.segment_id
          if (sid) ids.add(sid)
        }
      }
      if (Array.isArray(q.transcript_dependencies)) {
        for (let j = 0; j < q.transcript_dependencies.length; j++) {
          const sid = q.transcript_dependencies[j]?.segment_id
          if (sid) ids.add(sid)
        }
      }
      const ev = q.result?.meeting_evidence ?? q.meeting_evidence
      if (Array.isArray(ev)) {
        for (let j = 0; j < ev.length; j++) {
          const sid = ev[j]?.segment_id
          if (sid) ids.add(sid)
        }
      }
    }
    return ids
  }, [currentQuestions])

  const prevEvidenceSegmentsRef = useRef<TranscriptSegment[]>(segments)
  const evidenceSegmentsVersionRef = useRef(0)
  if (prevEvidenceSegmentsRef.current !== segments) {
    const prevSegs = prevEvidenceSegmentsRef.current
    prevEvidenceSegmentsRef.current = segments
    const transition = getSegmentTailTransition(prevSegs, segments)
    let affectsEvidence = !transition
    if (transition) {
      for (let i = transition.stablePrefix; i < segments.length; i++) {
        const sid = segmentKey(segments[i])
        if (sid && questionReferencedSegIds.has(sid)) {
          affectsEvidence = true
          break
        }
      }
    }
    if (affectsEvidence) {
      evidenceSegmentsVersionRef.current += 1
    }
  }
  const evidenceSegmentsVersion = evidenceSegmentsVersionRef.current

  const evidenceContext = useMemo(() => {
    if (!snapshot || !props.localApi || !props.evidenceCurrent || props.authGeneration === undefined) {
      return undefined
    }
    const mid = snapshot.meeting.id
    return {
      api: props.localApi,
      meetingId: mid,
      get segments() {
        return latestSegmentsRef.current
      },
      page: snapshot.transcript_page,
      authGeneration: props.authGeneration,
      current: props.evidenceCurrent,
      speakerReviewVersion,
      accessDenied: props.onEvidenceDenied,
      awaitingRefresh: props.awaitingRefresh,
      available: !props.snapshotFailed && ['active', 'ended'].includes(snapshot.meeting.state),
      feishuPendingStatus: snapshot.feishu_pending_status,
      feishuPendingByQuestion: snapshot.feishu_pending_by_question,
      revealTranscript: (segmentId?: string) => {
        revealCallbacksRef.current.setSpeakerFilter('all')
        if (segmentId) {
          setEvidencePinnedSegmentId(segmentId)
          pendingLocateSeqRef.current += 1
          setPendingLocate({ segmentId, seq: pendingLocateSeqRef.current })
        }
        revealCallbacksRef.current.onFollowLatestChange(false)
        revealCallbacksRef.current.onClearFocusedSegment?.()
        revealCallbacksRef.current.onMeetingTabChange('transcript')
      },
      scrollToSegment: (segmentId: string) => {
        setEvidencePinnedSegmentId(segmentId)
        const stream = document.getElementById('transcript-list')
        stream?.dispatchEvent(
          new CustomEvent('vera-scroll-to-segment', { detail: { segmentId } }),
        )
      },
      clearPinnedSegment: () => {
        setEvidencePinnedSegmentId(null)
        setPendingLocate(null)
      },
    }
  }, [
    snapshot?.meeting.id,
    snapshot?.meeting.state,
    snapshot?.transcript_page,
    snapshot?.feishu_pending_status,
    snapshot?.feishu_pending_by_question,
    props.localApi,
    props.evidenceCurrent,
    props.authGeneration,
    props.onEvidenceDenied,
    props.awaitingRefresh,
    props.snapshotFailed,
    evidenceSegmentsVersion,
    speakerReviewVersion,
  ])

  const atomicSearch = useMemo(
    () =>
      props.searchPayload !== undefined
        ? props.searchPayload
        : searchResult
          ? { query: searchQuery, result: searchResult }
          : null,
    [props.searchPayload, searchResult, searchQuery],
  )
  const projectedSearchResult = useMemo(
    () =>
      fullSearchOpen && atomicSearch && evidenceContext
        ? projectMeetingSearch(evidenceContext, atomicSearch.result, atomicSearch.query, currentQuestions)
        : null,
    [fullSearchOpen, atomicSearch, evidenceContext, currentQuestions],
  )

  const searchSelectContextRef = useRef({
    currentQuestions,
    meetingId: snapMeetingId,
    evidenceContext,
    queueFilter,
    onQueueFilterChange: props.onQueueFilterChange,
    onFocusSegmentOnly: props.onFocusSegmentOnly,
    onLocateSegment: props.onLocateSegment,
    onCloseFullSearch: props.onCloseFullSearch,
    onSelectQuestion: props.onSelectQuestion,
  })
  searchSelectContextRef.current = {
    currentQuestions,
    meetingId: snapMeetingId,
    evidenceContext,
    queueFilter,
    onQueueFilterChange: props.onQueueFilterChange,
    onFocusSegmentOnly: props.onFocusSegmentOnly,
    onLocateSegment: props.onLocateSegment,
    onCloseFullSearch: props.onCloseFullSearch,
    onSelectQuestion: props.onSelectQuestion,
  }
  const handleSelectSearchQuestion = useCallback((qid: string) => {
    const cur = searchSelectContextRef.current
    if (cur.meetingId) {
      const target = selectCurrentQuestionById(cur.currentQuestions, qid, cur.meetingId)
      if (target && cur.evidenceContext) {
        const presented = questionPresentation(cur.evidenceContext, target)
        if (!matchesQuestionTab(presented.state, cur.queueFilter)) {
          cur.onQueueFilterChange('all')
        }
        const anchor = validAnchorRef(cur.evidenceContext, target)
        if (anchor && loaded(cur.evidenceContext, anchor)) {
          ;(cur.onFocusSegmentOnly ?? cur.onLocateSegment)(anchor.segment_id)
        }
      }
    }
    cur.onCloseFullSearch()
    cur.onSelectQuestion(qid)
  }, [])

  const speakerReviewPermissionCurrent = useCallback(
    () =>
      Boolean(
        snapMeetingId &&
          props.authGeneration !== undefined &&
          props.evidenceCurrent?.(snapMeetingId, props.authGeneration),
      ),
    [props.evidenceCurrent, snapMeetingId, props.authGeneration],
  )

  const followLatestRef = useRef(followLatest)
  followLatestRef.current = followLatest
  const handleSpeakerLocalFilterChange = useCallback(
    (nextFilter: SpeakerFilterValue) => {
      // The manual filter supersedes earlier search and citation jumps.
      if (nextFilter !== 'all') {
        props.onClearFocusedSegment?.()
        setEvidencePinnedSegmentId(null)
        setPendingLocate(null)
        if (followLatestRef.current) handleFollowLatestChange(false)
      }
      speakerLocal.setFilter(nextFilter)
    },
    [props.onClearFocusedSegment, handleFollowLatestChange, speakerLocal.setFilter],
  )

  const handleClearSpeakerFilter = useCallback(
    () => speakerLocal.setFilter('all'),
    [speakerLocal.setFilter],
  )

  const auditSpeakerScope = useMemo(
    () =>
      props.localApi &&
      snapMeetingId &&
      speakerReviewVersion !== undefined &&
      snapshot?.capabilities?.speaker_audit_binding_review === true
        ? {
            api: props.localApi,
            meetingId: snapMeetingId,
            current: speakerReviewPermissionCurrent,
          }
        : undefined,
    [
      props.localApi,
      snapMeetingId,
      speakerReviewVersion,
      snapshot?.capabilities?.speaker_audit_binding_review,
      speakerReviewPermissionCurrent,
    ],
  )

  const claimAuditGen =
    props.claimAuditDoc?.doc_generation ??
    props.claimAuditDoc?.generation ??
    snapshot?.meeting.claim_audit?.doc_generation ??
    snapshot?.meeting.claim_audit?.generation ??
    1
  const claimAuditCallbacksRef = useRef({
    onRunClaimAudit: props.onRunClaimAudit,
    onClaimAuditItemAction: props.onClaimAuditItemAction,
    onOpenQuestionDialog: props.onOpenQuestionDialog,
    onInspectAuditSource: props.onInspectAuditSource,
    onLocateSegment: props.onLocateSegment,
    onRetryClaimAuditLoad: props.onRetryClaimAuditLoad,
    auditGen: claimAuditGen,
  })
  claimAuditCallbacksRef.current = {
    onRunClaimAudit: props.onRunClaimAudit,
    onClaimAuditItemAction: props.onClaimAuditItemAction,
    onOpenQuestionDialog: props.onOpenQuestionDialog,
    onInspectAuditSource: props.onInspectAuditSource,
    onLocateSegment: props.onLocateSegment,
    onRetryClaimAuditLoad: props.onRetryClaimAuditLoad,
    auditGen: claimAuditGen,
  }
  const handleRunClaimAudit = useCallback(async (confirmReplace: boolean) => {
    await claimAuditCallbacksRef.current.onRunClaimAudit?.(confirmReplace)
  }, [])
  const handleClaimAuditItemAction = useCallback(
    async (item: ClaimAuditItem, action: 'ack' | 'dismiss') => {
      await claimAuditCallbacksRef.current.onClaimAuditItemAction?.(item, action)
    },
    [],
  )
  const handlePromoteClaimAuditItem = useCallback((item: ClaimAuditItem) => {
    const cur = claimAuditCallbacksRef.current
    cur.onOpenQuestionDialog(item.title, undefined, {
      itemId: item.id,
      generation: cur.auditGen,
      route: item.route,
      sourceRefs: item.source_refs,
      initialTitle: item.title,
    })
  }, [])
  const handleInspectClaimAuditSource = useCallback((sid: string) => {
    const cur = claimAuditCallbacksRef.current
    if (cur.onInspectAuditSource) {
      cur.onInspectAuditSource(sid)
    } else {
      cur.onLocateSegment(sid)
    }
  }, [])
  const handleRetryClaimAuditLoad = useCallback(() => {
    claimAuditCallbacksRef.current.onRetryClaimAuditLoad?.()
  }, [])
  const [dismissedSpeechGapsByMeeting, setDismissedSpeechGapsByMeeting] = useState<Record<string, string>>(
    () => readDismissedSpeechGapsMap(),
  )
  const dismissSpeechGapsFor = useCallback((meetingId: string, signature: string) => {
    if (!meetingId || !signature) return
    setDismissedSpeechGapsByMeeting((prev) => {
      if (prev[meetingId] === signature) return prev
      const next = { ...prev, [meetingId]: signature }
      writeDismissedSpeechGapsMap(next)
      return next
    })
  }, [])
  const snapshotRecordings = snapshot?.meeting.recordings
  const recordingsByEpochSource = useMemo(() => {
    const map = new Map<string, RecordingInfo>()
    const recs = snapshotRecordings ?? []
    for (let i = 0; i < recs.length; i++) {
      const r = recs[i]
      const ep = r.epoch || r.capture_epoch
      if (ep && r.source) {
        const key = `${ep}\0${r.source}`
        if (!map.has(key)) map.set(key, r)
      }
    }
    return map
  }, [snapshotRecordings])

  if (!snapshot) {
    if (props.snapshotFailed) {
      return (
        <div role="alert" className="h-full flex flex-col items-center justify-center gap-3 text-[var(--text)]">
          <h2 className="text-[15px] font-semibold">未能载入这场会议</h2>
          <button type="button" className="mac-btn-secondary" onClick={props.onRetrySnapshot}>
            <RefreshCw className="w-3.5 h-3.5" />
            重试
          </button>
        </div>
      )
    }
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
  const routeStates = isListeningThis ? nativeState?.routeStates : undefined
  const waitingForDevice = routeStates?.microphone === 'waiting' || routeStates?.system === 'waiting'
  const cloudOnHold = isListeningThis && nativeState?.routeRequiresConsent
  const confirmNewRoute = cloudOnHold && !routeStates?.microphone && !routeStates?.system
  const deviceNotice = routeStates?.microphone && routeStates.system
    ? '正在等待音频设备，收听已中断。'
    : routeStates?.microphone
      ? '麦克风暂时不可用。' + (nativeState?.audioSource === 'both' ? '电脑声音仍在记录。' : '')
      : '正在等待电脑声音。' + (nativeState?.audioSource === 'both' ? '麦克风仍在记录。' : '')
  const speakerLiveWarning = isListeningThis ? nativeState?.speakerMemory?.liveWarning : null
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
  const interruptedCode = meeting.capture?.interrupted_code || ''
  const interruptedBannerMap = CAPTURE_INTERRUPTED_BANNERS[interruptedCode]
  const interruptedSaveState = interruptedBannerMap
    ? resolveInterruptedCaptureSaveState(
        meeting,
        snapshot.speech_gaps ?? [],
        interruptedCode,
        nativeState,
        isBoundToNative,
      )
    : null
  const interruptedBannerText =
    !isAudioFileMeeting && !isEnded && !isSynthetic && interruptedBannerMap && interruptedSaveState
      ? interruptedBannerMap[interruptedSaveState]
      : ''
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
        : interruptedBannerText
          ? '继续收听'
          : '开始收听'
  const selectedQuestion = selectCurrentQuestionById(currentQuestions, selectedQuestionId, meeting.id)
  const selectedDoc: DocumentRecord | null = selectedQuestion?.artifact_id
    ? documents.find(d => d.id === selectedQuestion.artifact_id && d.meeting_id === meeting.id &&
        d.question_id === selectedQuestion.id && d.question_version === selectedQuestion.version) ?? null
    : null

  const speechAuth = meeting.speech_authorization
  const isCloudSpeechAuthorized = Boolean(
    (speechAuth?.state === 'authorized' || (speechAuth?.authorized && !speechAuth.revoked)) &&
      speechAuth?.provider &&
      speechAuth.provider !== 'apple_local' &&
      speechAuth.provider !== 'qwen_local',
  )
  const authorizedHotwordCount = speechAuth?.custom_hotwords?.length ?? 0
  const speechGaps = (snapshot.speech_gaps ?? []).filter((gap) => {
    const startMs = gap.start_ms ?? gap.audio_start_ms
    const endMs = gap.end_ms ?? gap.audio_end_ms
    const durationMs =
      typeof startMs === 'number' && typeof endMs === 'number' ? Math.max(0, endMs - startMs) : null
    const isStopTailCode =
      gap.code === 'speech_finalization_interrupted' || gap.code === 'speech_finalization_incomplete'
    const benignThresholdMs =
      meeting.state === 'ended' ? ENDED_BENIGN_STOP_TAIL_MS : ACTIVE_BENIGN_STOP_TAIL_MS
    const isBenignStopTail =
      isStopTailCode &&
      (!gap.causes || gap.causes.length === 0) &&
      durationMs !== null &&
      durationMs <= benignThresholdMs
    return !isBenignStopTail
  })
  const speechGapsSignature = speechGaps
    .map((gap) =>
      [
        gap.id || '',
        gap.capture_epoch || '',
        gap.source || '',
        gap.code || '',
        gap.start_ms ?? gap.audio_start_ms ?? '',
        gap.end_ms ?? gap.audio_end_ms ?? '',
      ].join('|'),
    )
    .join(';')
  const isSpeechGapsDismissed =
    speechGaps.length > 0 && dismissedSpeechGapsByMeeting[meeting.id] === speechGapsSignature
  const showSpeechGapsBanner = speechGaps.length > 0 && !isSpeechGapsDismissed
  const handleDismissSpeechGaps = () => {
    dismissSpeechGapsFor(meeting.id, speechGapsSignature)
  }
  const hasPlayableRecording = (meeting.recordings ?? []).some(
    (rec) => rec.state === 'saved' || rec.state === 'partial',
  )
  const hasSpeechServiceError = speechGaps.some(
    (gap) =>
      Boolean(gap.causes?.length) ||
      (gap.code &&
        gap.code !== 'speech_finalization_interrupted' &&
        gap.code !== 'speech_finalization_incomplete'),
  )
  const detectionTasks = (snapshot.detection_tasks ?? []).filter(
    (t) => t.state !== 'dismissed' && t.state !== 'resolved' && t.state !== 'completed' && t.state !== 'superseded',
  )

  const activeRetranscription =
    meeting.audio_retranscription &&
    VISIBLE_IMPORT_BANNER_STATES.has(meeting.audio_retranscription.state || '')
      ? meeting.audio_retranscription
      : null
  const audioImport = activeRetranscription || meeting.audio_import || meeting.audio_retranscription
  const isRetranscriptionJob = Boolean(activeRetranscription && audioImport === activeRetranscription)
  const importState = audioImport?.state || ''
  const isImportingActive = isImportingThis || ACTIVE_IMPORT_STATES.has(importState)
  const speakerLiveFollowMode = deriveSpeakerLiveFollowMode({
    isAudioFileMeeting,
    isEnded,
    isBoundToNative,
    captureState: nativeState?.captureState,
    isImportingActive,
  })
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

  const detection = detectionStatus(snapshot, props.snapshotFailed, props.detectionPending)
  const grant = meeting.permissions
  const canPlayExample = isSynthetic && !snapIsDemo && meeting.state === 'active' &&
    meeting.mode === 'live' && meeting.input_kind === 'live' && !props.snapshotFailed &&
    !grant?.model && !grant?.search && !grant?.auto_search &&
    !grant?.model_recipient_changed && !grant?.search_recipient_changed &&
    (snapshot.segment_count ?? segments.length) === 0 && questions.length === 0
  const showResearchWarning = !snapIsDemo && detection.permission &&
    (!isEnded || detection.permission === 'changed' || meeting.research_paused === false)
  const badgeTone = isEnded ? 'neutral' : detection.tone
  const badgeStyles = {
    neutral: 'bg-[var(--panel)] text-[var(--muted)] border-[var(--line)]',
    active: 'bg-[var(--success-bg)] text-[var(--success)] border-[var(--success-line)]',
    warning: 'bg-[var(--warning-bg)] text-[var(--warning)] border-[var(--warning-line)]',
    danger: 'bg-[var(--danger-bg)] text-[var(--danger)] border-[var(--danger-line)]',
  }
  const summary = summaryPresentation(meeting, snapshot.capabilities)
  // Both the file card and the header use the same confirmation dialog.
  // Keep an existing legacy draft on its own path until a V2 run is requested.
  const hasMinutes = Boolean(meeting.summary?.document_revision ||
    meeting.summary?.minutes_v2_revision || meeting.summary?.minutes_v2_requested)
  const documentMeeting = usesMinutesDocument(meeting, snapshot.capabilities)
  const useMinutes = documentMeeting && !!snapshot.capabilities?.minutes_v2
  const workspace = documentMeeting && isEnded && isOwner && !snapIsDemo &&
    Boolean(props.localApi) && (!props.snapshotFailed || editingDocument)
  const needsModel = summary.action === 'settings' || summary.action === 'authorize'
  const model = snapshot.capabilities?.model_consent
  const regenerateSummary = useMinutes
    ? (regenerate: boolean) => props.onRegenerateSummary(regenerate, {
        meetingId: meeting.id, confirmResend: summary.confirmationKey !== null,
      })
    : props.onRegenerateSummary
  const effectiveTab: MeetingTabKey =
    layout === 'b' && meetingTab === 'questions' ? 'transcript' : meetingTab
  const expandReading = effectiveTab === 'summary' && !fullSearchOpen && workspace &&
    (props.summarySubTab !== 'claim_audit' || !selectedQuestion)
  const showDossierPane = !expandReading && (layout === 'b' || Boolean(selectedQuestion))
  const canControlResearchAutomation =
    !isEnded &&
    !snapIsDemo &&
    meeting.scene_gate?.mode !== 'listen' &&
    !detection.permission &&
    snapshot.capabilities?.model_enabled === true &&
    meeting.permissions?.model === true &&
    !meeting.permissions?.model_recipient_changed &&
    (!snapshot.capabilities?.model_consent?.recipient_id ||
      !meeting.permissions?.model_recipient ||
      meeting.permissions.model_recipient === snapshot.capabilities.model_consent.recipient_id)

  type MeetingNoticeKey =
    | 'route_change'
    | 'live_native_error'
    | 'import_progress'
    | 'unstarted_import'
    | 'interrupted'
    | 'detection_notice'
    | 'background_live'
    | 'speaker_live_warning'
    | 'research_warning'
    | 'scene_gate'
    | 'synthetic'

  const activeNoticeKeys: MeetingNoticeKey[] = []
  if (showLiveNativeError) activeNoticeKeys.push('live_native_error')
  if (waitingForDevice || confirmNewRoute) activeNoticeKeys.push('route_change')
  if (showImportProgress && audioImport) activeNoticeKeys.push('import_progress')
  if (showUnstartedImportNotice) activeNoticeKeys.push('unstarted_import')
  if (!isListeningThis && !isStartingThis && !showLiveNativeError && interruptedBannerText) {
    activeNoticeKeys.push('interrupted')
  }
  if (detection.notice) activeNoticeKeys.push('detection_notice')
  if (isEnded && props.backgroundLiveMeeting) activeNoticeKeys.push('background_live')
  if (speakerLiveWarning) activeNoticeKeys.push('speaker_live_warning')
  const showChangedResearchWarning = showResearchWarning && detection.permission === 'changed'
  const showPassiveResearchWarning =
    showResearchWarning &&
    detection.permission !== 'changed' &&
    effectiveTab !== 'summary' &&
    !isSynthetic
  if (showChangedResearchWarning) activeNoticeKeys.push('research_warning')
  if (isSynthetic) activeNoticeKeys.push('synthetic')
  if (showPassiveResearchWarning) activeNoticeKeys.push('research_warning')
  if (meeting.scene_gate?.mode === 'listen') activeNoticeKeys.push('scene_gate')
  const primaryNoticeKey: MeetingNoticeKey | null = activeNoticeKeys[0] ?? null
  const extraNoticeCount = Math.max(0, activeNoticeKeys.length - 1)
  if (showAllNotices && extraNoticeCount === 0) {
    setShowAllNotices(false)
  }
  const noticesExpanded = showAllNotices && extraNoticeCount > 0
  const isNoticeVisible = (key: MeetingNoticeKey) =>
    primaryNoticeKey === key || (noticesExpanded && activeNoticeKeys.includes(key))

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
              className={expandReading
                ? 'text-[20px] leading-snug font-semibold text-[var(--text)] [overflow-wrap:anywhere]'
                : 'text-[17px] font-semibold text-[var(--text)] truncate max-w-[440px]'}
            >
              {displayShared ? '当前会议（共享展示）' : meeting.title}
            </h1>
            <span
              id="meeting-state"
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[12px] font-medium ${badgeStyles[badgeTone]}`}
            >
              {badgeTone === 'active' && <span className="w-1.5 h-1.5 rounded-full bg-[var(--success)] live-dot" />}
              {isEnded ? '已结束' : detection.label}
            </span>
            {isSynthetic && (
              <span className="rounded-full bg-[var(--warning-bg)] text-[var(--warning)] border border-[var(--warning-line)] px-2.5 py-0.5 text-[12px] font-medium">
                示例会议
              </span>
            )}
            {isCloudSpeechAuthorized && speechAuth?.provider && (
              <span className="inline-flex items-center gap-1.5 rounded-full bg-[var(--panel)] border border-[var(--line)] px-2.5 py-0.5 text-[11.5px] text-[var(--body-ink)]">
                <span>
                  云端转写：{SPEECH_PROVIDER_LABELS[speechAuth.provider] || speechAuth.provider}
                  {authorizedHotwordCount > 0 ? ` · 同步 ${authorizedHotwordCount} 个常驻热词` : ''}
                </span>
                {isOwner && !isEnded && (
                  <button
                    type="button"
                    onClick={() => void props.onRevokeSpeech()}
                    className="text-[var(--danger)] hover:underline font-medium cursor-pointer"
                  >
                    撤回音频上传授权
                  </button>
                )}
              </span>
            )}
          </div>
          <div className="flex items-center gap-2 text-[12px] text-[var(--muted)] flex-wrap">
            <span>创建于 {formatTime(meeting.created_at)}</span>
            <MeetingHeaderDuration
              meeting={meeting}
              serverOffsetMs={serverOffsetMs}
              nowMs={nowMs}
            />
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
                    <span title={isListeningThis ? '暂停收听后可切换音源' : undefined}>
                      {SPEECH_SOURCE_LABELS[nativeState.audioSource] || nativeState.audioSource}
                    </span>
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
            {isOwner && !snapIsDemo && !displayShared && meeting.time_trusted === false && props.localApi && (
              <>
                <span>·</span>
                <button
                  ref={dateTriggerRef}
                  type="button"
                  data-testid="btn-fix-original-date"
                  onClick={() => setDateModalOpen(true)}
                  className="text-[var(--warning)] hover:underline font-medium cursor-pointer"
                >
                  日期未核实 · 修正会议日期
                </button>
              </>
            )}
          </div>
        </div>

        {/* Right Tahoe toolbar controls (32px uniform height tier) */}
        <div className="flex items-center gap-2 shrink-0">
          {!isEnded && !isSynthetic && (
            isAudioFileMeeting ? (
              isImportingThis && !showImportProgress ? (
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
              <>
                {nativeAvailable && props.onSelectAudioSource && !isStartingThis && (
                  <select
                    id="meeting-audio-source"
                    aria-label="收听音源"
                    value={nativeState?.audioSource || 'system'}
                    disabled={nativeState ? !nativeState.canSelectSource : false}
                    title={
                      nativeState && !nativeState.canSelectSource
                        ? '其他会议正在收音，暂停后可切换音源'
                        : '切换收听音源'
                    }
                    onChange={(e) => props.onSelectAudioSource?.(e.target.value as AudioSourceKind)}
                    className="mac-select !h-8 !rounded-[8px] !pl-2.5 !pr-7 !text-[12.5px] !bg-[position:right_7px_center]"
                  >
                    <option value="system">电脑声音</option>
                    <option value="microphone">麦克风</option>
                    <option value="both">电脑声音＋麦克风</option>
                  </select>
                )}
                <button
                  type="button"
                  disabled={!canClickStart}
                  onClick={props.onStartListening}
                  className="mac-btn-primary"
                >
                  <Play className="w-3.5 h-3.5" />
                  <span>{startButtonLabel}</span>
                </button>
              </>
            )
          )}

          <GlassDropdownMenu>
            <div
              role="group"
              aria-label="会议工具"
              className="inline-flex items-center h-8 rounded-[8px] border border-[var(--border)] bg-[var(--control-bg)] divide-x divide-[var(--line)] overflow-hidden"
            >
              {isOwner && !documentMeeting && (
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
              {isOwner && !snapIsDemo && (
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

      {/* Single converged status notice slot (defaults to at most 1 active notice; expandable in-place) */}
      <div className="px-5 space-y-2 empty:hidden pt-2 shrink-0">
        {isEnded && isOwner && props.localApi && snapshot.capabilities?.memory_learning_quality_trial && !displayShared && (
          <MeetingLearning
            key={JSON.stringify([
              meeting.id, props.authGeneration, snapshot.capabilities.model_consent?.recipient_id,
              snapshot.capabilities.model_enabled, meeting.permissions?.model, meeting.permissions?.model_recipient_changed,
              meeting.summary?.state, meeting.summary?.generation, meeting.base_files?.summary?.hash,
              snapshot.transcript_page?.revision_epoch,
            ])}
            api={props.localApi}
            meetingId={meeting.id}
            displayShared={displayShared}
          />
        )}
        {isNoticeVisible('background_live') && props.backgroundLiveMeeting && (
          <div
            id="background-live-banner"
            role="status"
            className="rounded-xl border border-[var(--success-line)] bg-[var(--success-bg)] px-3.5 py-2 flex flex-wrap items-center justify-between gap-3 text-[12.5px]"
          >
            <span className="inline-flex items-center gap-2 text-[var(--text)] min-w-0">
              <span className="w-2 h-2 rounded-full bg-[var(--success)] live-dot shrink-0" />
              <span className="truncate">
                「{displayShared ? '正在后台录音的会议' : props.backgroundLiveMeeting.title}」正在后台持续收听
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

        {isNoticeVisible('import_progress') && audioImport && (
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
              {isOwner && meeting.transcript_reading && props.onTranscriptReading && (
                <TranscriptReadingActions key={meeting.id} reading={meeting.transcript_reading}
                  nativeAvailable={nativeAvailable} onAction={props.onTranscriptReading}
                  evidenceReady={props.readingEvidenceReady} compact />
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

        {isNoticeVisible('unstarted_import') && (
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

        {isNoticeVisible('speaker_live_warning') && speakerLiveWarning && (
          <p role="status" className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2 text-[12.5px] text-[var(--warning)]">
            {speakerLiveWarning}
          </p>
        )}

        {isNoticeVisible('route_change') && (
          <div role="status" className="flex flex-wrap items-center gap-2 rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3.5 py-2.5 text-[12.5px] text-[var(--body-ink)]">
            <span className="flex-1">
              {waitingForDevice ? deviceNotice : '音源已变化，录音保留在本机。'}
              {cloudOnHold && '云端转写已暂停。'}
            </span>
            {waitingForDevice && (
              <button type="button" className="mac-btn-secondary" onClick={() => postNative({action: 'retryRoutes', meetingId: meeting.id})}>
                重新连接
              </button>
            )}
            {confirmNewRoute && (
              <button type="button" className="mac-btn-secondary" onClick={props.onStartListening}>确认云端转写</button>
            )}
          </div>
        )}
        {isNoticeVisible('live_native_error') && (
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

        {isNoticeVisible('interrupted') && interruptedBannerText && (
          <div
            id="capture-interrupted-banner"
            className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2 flex items-center justify-between gap-3 text-[12.5px]"
          >
            <span className="text-[var(--warning)] font-medium flex items-center gap-1.5">
              <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
              {interruptedBannerText}
            </span>
            <button
              type="button"
              disabled={!canClickStart}
              onClick={props.onStartListening}
              className="mac-btn-primary !h-7 !px-2.5 !text-[12px] shrink-0"
            >
              <Play className="w-3 h-3" />
              <span>继续收听</span>
            </button>
          </div>
        )}

        {showSpeechGapsBanner && (
          <div className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2 text-[12.5px] flex items-start justify-between gap-3">
            <LazyDetails
              eager={speechGaps.length <= 3}
              className="flex-1 min-w-0"
              summaryClassName="cursor-pointer font-medium text-[var(--warning)] select-none"
              summary={`有 ${speechGaps.length} 段音频未能完成实时转写（点击查看时段与原因）`}
            >
              {() => (
                <>
                  <ul className="mt-2 space-y-1.5 text-[var(--body-ink)]">
                    {speechGaps.map((gap, idx) => {
                      const startMs = gap.start_ms ?? gap.audio_start_ms
                      const endMs = gap.end_ms ?? gap.audio_end_ms
                      const hasRange = typeof startMs === 'number' && typeof endMs === 'number' && endMs >= startMs
                      const durationSec = hasRange ? Math.max(0.1, (endMs - startMs) / 1000) : null
                      const range = hasRange
                        ? `${audioTime(startMs)} - ${audioTime(endMs)}${durationSec !== null ? `（约 ${durationSec < 10 ? durationSec.toFixed(1) : Math.round(durationSec)} 秒）` : ''}`
                        : ''
                      const matchedRec =
                        gap.capture_epoch && gap.source
                          ? recordingsByEpochSource.get(`${gap.capture_epoch}\0${gap.source}`)
                          : undefined
                      const recordingId =
                        gap.recording_id ||
                        (matchedRec && (matchedRec.state === 'saved' || matchedRec.state === 'partial')
                          ? matchedRec.id
                          : undefined)
                      const gapRecState = gap.recording_state || matchedRec?.state
                      const gapEpochState =
                        gap.epoch_state ||
                        (gap.capture_epoch ? meeting.capture_epochs?.[gap.capture_epoch]?.state : undefined)
                      const baseReasonText =
                        gap.code === 'speech_finalization_interrupted' && !gap.causes?.length
                          ? '暂停或停止收听时，末尾音频尚未完成实时转写'
                          : (gap.code && SPEECH_GAP_REASONS[gap.code]) ||
                            gap.reason ||
                            gap.detail ||
                            '语音识别短暂中断'
                      const sleepSaveSuffix = gap.code === 'system_sleep'
                        ? `（${sleepRecordingMessage(gapRecState, gapEpochState, recordingId)}）`
                        : ''
                      const reasonText = `${baseReasonText}${sleepSaveSuffix}`
                      const formattedCauses = (gap.causes ?? [])
                        .map(formatSpeechGapCause)
                        .filter(Boolean)
                      return (
                        <li key={gap.id || `${gap.capture_epoch || 'gap'}-${startMs ?? idx}-${idx}`} className="flex flex-wrap items-center justify-between gap-2">
                          <span>
                            {gap.source ? `[${SPEECH_SOURCE_LABELS[gap.source] || gap.source}] ` : ''}
                            {range ? `${range} · ` : ''}
                            {reasonText}
                            {formattedCauses.length > 0 ? `（${formattedCauses.join(' → ')}）` : ''}
                          </span>
                          {recordingId && nativeAvailable && (
                            <button
                              type="button"
                              onClick={() => props.onOpenRecording(recordingId)}
                              className="text-[var(--accent-ink)] hover:underline font-medium shrink-0 cursor-pointer"
                            >
                              打开原录音
                            </button>
                          )}
                        </li>
                      )
                    })}
                  </ul>
                  <div className="mt-2 flex flex-wrap items-center gap-3 text-[12px]">
                    <button
                      type="button"
                      onClick={() => props.onMeetingTabChange('files')}
                      className="text-[var(--accent-ink)] hover:underline cursor-pointer"
                    >
                      {hasPlayableRecording || isAudioFileMeeting
                        ? '前往「会议文件」查看或重新转写录音'
                        : '前往「会议文件」查看录音状态'}
                    </button>
                    {hasSpeechServiceError && (
                      <button
                        type="button"
                        onClick={props.onOpenAudioSettings}
                        className="text-[var(--body-ink)] hover:underline cursor-pointer"
                      >
                        检查语音设置
                      </button>
                    )}
                  </div>
                </>
              )}
            </LazyDetails>
            <button
              type="button"
              onClick={handleDismissSpeechGaps}
              aria-label="隐藏本场转写提醒"
              className="shrink-0 self-start rounded-md px-2 py-0.5 text-[12px] font-medium text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--surface)]/70 transition-colors cursor-pointer"
            >
              知道了
            </button>
          </div>
        )}

        {isNoticeVisible('research_warning') && (
          <div className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2 flex items-center justify-between gap-3 text-[12.5px]">
            <span className="text-[var(--warning)] inline-flex items-center gap-1.5">
              <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
              {detection.permission === 'disabled'
                ? '文字模型尚未启用，无法自动识别问题。'
                : detection.permission === 'changed'
                  ? '当前文字模型接收方尚未获得本场授权，查证和纪要已暂停。'
                  : '本场会议尚未授权文字模型识别问题。'}
            </span>
            <div className="flex items-center gap-2 shrink-0">
              {isOwner && snapshot.capabilities?.model_enabled !== false && (
                <button
                  type="button"
                  onClick={props.onOpenPermissionsDialog}
                  className="font-medium text-[var(--accent-ink)] hover:underline"
                >
                  {detection.permission === 'changed' ? '重新确认本场授权' : '启用本场查证'}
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

        {isNoticeVisible('detection_notice') && detection.notice && (
          <div
            role="status"
            className={`rounded-xl border px-3.5 py-2 flex items-center justify-between gap-3 text-[12.5px] ${badgeStyles[detection.tone]}`}
          >
            <span>{detection.notice}</span>
            {detection.retry && (
              <button
                type="button"
                onClick={() => void props.onRetryCoordinator()}
                className="inline-flex items-center gap-1 font-medium hover:underline shrink-0"
              >
                <RefreshCw className="w-3.5 h-3.5" />
                重试问题识别
              </button>
            )}
          </div>
        )}

        {detectionTasks.length > 0 && (
          <LazyDetails
            eager={detectionTasks.length <= 3}
            className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2 text-[12.5px]"
            summaryClassName="cursor-pointer font-medium text-[var(--warning)] select-none"
            summary={`有 ${detectionTasks.length} 条问题识别待核查`}
          >
            {() => (
              <div className="mt-2 space-y-2">
                {detectionTasks.map((task) => {
                  const isTaskRunning = task.state === 'pending' || task.state === 'running'
                  const isThisRetrying = detectionBusy === `${task.id}:retry` || isTaskRunning
                  const isThisDismissing = detectionBusy === `${task.id}:dismiss`
                  const issueSummary = formatDetectionIssues(task.issues) || task.reason || ''
                  const locateSegmentId = task.segment_id || task.source_refs?.[0]?.segment_id || ''
                  const title =
                    task.summary ||
                    task.question_title ||
                    task.proposal_title ||
                    task.proposal_titles?.[0] ||
                    '待核查识别片段'
                  return (
                    <div
                      key={task.id}
                      className="rounded-lg bg-[var(--surface)]/80 border border-[var(--line)] px-3 py-2 flex flex-wrap items-center justify-between gap-2"
                    >
                      <div className="min-w-0 flex-1 space-y-0.5">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="text-[var(--text)] font-medium">{title}</span>
                          {isTaskRunning ? (
                            <span className="inline-flex items-center rounded-full bg-[var(--accent-soft)] px-2 py-0.5 text-[11px] font-medium text-[var(--accent-ink)]">
                              重试中…
                            </span>
                          ) : (
                            typeof task.attempts === 'number' &&
                            task.attempts > 1 && (
                              <span className="inline-flex items-center rounded-full bg-[var(--panel)] border border-[var(--line)] px-2 py-0.5 text-[11px] text-[var(--muted)] mono-num">
                                已尝试 {task.attempts} 次
                              </span>
                            )
                          )}
                        </div>
                        {issueSummary && (
                          <div className="text-[12px] text-[var(--muted)]">{issueSummary}</div>
                        )}
                      </div>
                      <div className="flex items-center gap-2.5 shrink-0 text-[12px]">
                        {task.question_id && (
                          <button
                            type="button"
                            onClick={() => props.onSelectQuestion(task.question_id!)}
                            className="text-[var(--accent-ink)] hover:underline cursor-pointer"
                          >
                            查看相关问题
                          </button>
                        )}
                        {locateSegmentId && (
                          <button
                            type="button"
                            onClick={() => props.onLocateSegment(locateSegmentId)}
                            className="text-[var(--body-ink)] hover:underline cursor-pointer"
                          >
                            定位转写
                          </button>
                        )}
                        <button
                          type="button"
                          disabled={detectionBusy !== null || isTaskRunning}
                          onClick={() => void handleDetectionAction(task.id, 'retry')}
                          className="text-[var(--accent-ink)] hover:underline disabled:opacity-50 disabled:no-underline cursor-pointer disabled:cursor-default"
                        >
                          {isThisRetrying ? '重试中…' : '重试'}
                        </button>
                        <button
                          type="button"
                          disabled={detectionBusy !== null || isTaskRunning}
                          onClick={() => void handleDetectionAction(task.id, 'dismiss')}
                          className="text-[var(--muted)] hover:text-[var(--danger)] disabled:opacity-50 cursor-pointer disabled:cursor-default"
                        >
                          {isThisDismissing ? '处理中…' : '忽略'}
                        </button>
                      </div>
                    </div>
                  )
                })}
              </div>
            )}
          </LazyDetails>
        )}

        {isNoticeVisible('scene_gate') && meeting.scene_gate?.mode === 'listen' && (
          <div
            role="status"
            data-testid="scene-gate-listen-banner"
            className="rounded-xl border border-[var(--line)] bg-[var(--panel)] px-3.5 py-2 flex flex-wrap items-center justify-between gap-2 text-[12px]"
          >
            <span className="text-[var(--body-ink)]">
              已识别为外部节目/访谈，实时自动查证与会后自动风险审校已静默（仅响应直接委托）。
            </span>
            {isOwner && props.onOverrideSceneGate && (
              <button
                type="button"
                onClick={() => void props.onOverrideSceneGate?.()}
                className="mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px] shrink-0"
              >
                按工作会议处理
              </button>
            )}
          </div>
        )}

        {isNoticeVisible('synthetic') && isSynthetic && (
          <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)] px-3.5 py-2 flex items-center justify-between gap-3 text-[12.5px]">
            <span className="text-[var(--body-ink)]">
              {snapIsDemo ? '内置演示 · 仅回看预置内容，不调用文字模型或搜索服务'
                : grant?.search_recipient_changed ? '无录音示例 · 搜索接收方已更改，请在本场授权中重新确认。'
                : grant?.model && !detection.permission
                  ? grant.search ? '无录音示例 · 讨论内容可发送到文字模型，公开检索词可发送到搜索服务。'
                    : '无录音示例 · 讨论内容可发送到文字模型，未开启搜索。'
                  : '无录音示例 · 未启用本场文字模型或搜索服务。'}
            </span>
            {canPlayExample && <button
              type="button"
              onClick={() => void props.onRunDemo()}
              className="mac-btn-primary !h-[28px] !px-3 text-[12px]"
            >
              播放示例流程
            </button>}
          </div>
        )}
      </div>

      {/* Dedicated translucent tab bar row */}
      <div className="px-5 py-2 border-b border-[var(--line)] bg-[var(--surface-translucent)] backdrop-blur-xl flex flex-wrap items-center justify-between gap-3 shrink-0">
        <GlassTabs
          key={`meeting-tabs-${layout}`}
          aria-label="会议内容"
          size="sm"
          value={effectiveTab}
          onValueChange={(v) => {
            if (editingDocument && v !== 'summary') {
              props.onNotify?.('请先保存或取消正在编辑的纪要。')
              return
            }
            props.onMeetingTabChange(v)
          }}
          className="vera-glass-tabs"
          highlightClassName="bg-white dark:bg-[#364156] shadow-[0_1px_2px_rgba(15,23,42,0.08)]"
          options={[
            { value: 'transcript' as MeetingTabKey, label: `实时转写 ${snapshot.segment_count ?? segments.length}` },
            { value: 'summary' as MeetingTabKey, label: '会议纪要' },
            ...(layout === 'a'
              ? [{ value: 'questions' as MeetingTabKey, label: `查证问题 ${currentQuestions.length}` }]
              : []),
            { value: 'files' as MeetingTabKey, label: '会议文件' },
          ]}
        />

        <div className="flex items-center gap-2 shrink-0">
          {extraNoticeCount > 0 && (
            <button
              type="button"
              aria-expanded={noticesExpanded}
              onClick={() => setShowAllNotices((v) => !v)}
              className="text-[11.5px] text-[var(--muted)] hover:text-[var(--text)] hover:underline cursor-pointer"
            >
              {noticesExpanded ? `收起其他 ${extraNoticeCount} 条提示` : `另有 ${extraNoticeCount} 条状态提示`}
            </button>
          )}
          {canControlResearchAutomation && (
            <button
              id="research-control"
              type="button"
              disabled={props.snapshotFailed || props.detectionPending || meeting.state !== 'active' || typeof meeting.research_paused !== 'boolean'}
              onClick={() => void props.onToggleResearchAutomation()}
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
          {props.snapshotFailed && (
            <span role="status" className="text-[12px] text-[var(--warning)]">
              同步失败，正在显示上次内容
            </span>
          )}
          {props.onRetryTranscriptGap ? (
            <button type="button" className="text-xs text-[var(--accent-ink)] hover:underline" onClick={props.onRetryTranscriptGap}>
              {syncStatus}，重试补齐发言
            </button>
          ) : (
            !props.snapshotFailed && !(effectiveTab === 'summary' && syncStatus.startsWith('已同步')) && (
              <span className="text-[11.5px] text-[var(--muted)] hidden md:inline">{syncStatus}</span>
            )
          )}
        </div>
      </div>

      {/* Main Content Split: Focus (1-col or 2-col on demand) vs Panorama (3-col) */}
      <div className="flex-1 min-h-0 flex overflow-hidden">
        {/* Left pane: Transcript / Summary / Questions(Focus) / Files / In-Meeting Search */}
        <div
          className={`min-w-0 min-h-0 flex flex-col ${
            showDossierPane ? 'border-r border-[var(--line)] ' : ''
          }${layout === 'b' && !expandReading ? 'w-[42%]' : 'flex-1'}`}
        >
          {fullSearchOpen ? (
            <MeetingSearchPane
              query={atomicSearch ? atomicSearch.query : searchQuery}
              filter={searchFilter}
              result={projectedSearchResult}
              questions={currentQuestions}
              evidenceContext={evidenceContext}
              isOwner={isOwner}
              loading={searchLoading}
              effectiveTheme={effectiveTheme}
              onFilterChange={props.onSearchFilterChange}
              onLoadMore={props.onLoadMoreSearch}
              onSelectSegment={props.onLocateSegment}
              onSelectQuestion={handleSelectSearchQuestion}
              onClose={props.onCloseFullSearch}
            />
          ) : effectiveTab === 'transcript' ? (
            <div className="h-full min-h-0 flex flex-col">
              {isOwner && !snapIsDemo && (
                <PreMeetingSummaryCard
                  continuity={snapshot.continuity ?? meeting.continuity}
                  displayShared={displayShared}
                  onExitDisplayShared={onExitDisplayShared}
                  onInspectQuotes={openQuoteDrawer}
                />
              )}
              {props.returnToClaimAuditVisible && props.onReturnToClaimAudit && (
                <div
                  data-testid="return-to-claim-audit-bar"
                  className="px-4 py-2 border-b border-[var(--accent-line,var(--line))] bg-[var(--accent-soft)] flex items-center justify-between gap-2 text-[12px] shrink-0"
                >
                  <span className="font-medium text-[var(--text)]">已定位至风险审校关联原话</span>
                  <button
                    type="button"
                    onClick={props.onReturnToClaimAudit}
                    className="mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px]"
                  >
                    返回风险审校
                  </button>
                </div>
              )}
              {isOwner && isSynthetic && !isEnded && nativeAvailable && !props.snapshotFailed &&
                snapshot.capabilities?.speaker_live_match_review === true && nativeState?.speakerLiveQA?.enabled &&
                nativeState.speakerLiveQA.availableMeetingId === meeting.id && (
                  <button type="button" className="mac-btn-secondary"
                    disabled={!isListeningThis && !nativeState.canStart}
                    onClick={() => postNative({action: isListeningThis ? 'stopCapture' : 'startCapture', meetingId: meeting.id})}>
                    {isListeningThis ? '停止合成输入' : '开始合成输入（不使用麦克风）'}
                  </button>
                )}
              {props.localApi&&props.authGeneration!==undefined&&props.evidenceCurrent&&!props.snapshotFailed&&nativeAvailable&&isOwner&&isSynthetic&&!isEnded&&snapshot.capabilities?.speaker_live_match_review===true&&
                <SpeakerViewFence preserveShell api={props.localApi}><SpeakerLiveMatch key={JSON.stringify([meeting.id,props.authGeneration])} api={props.localApi} meetingId={meeting.id} current={()=>props.evidenceCurrent!(meeting.id,props.authGeneration!)}/></SpeakerViewFence>}
              {props.localApi&&props.authGeneration!==undefined&&props.evidenceCurrent&&!props.snapshotFailed&&isOwner&&nativeAvailable&&snapshot.capabilities?.speaker_cleanup_available===true&&
                <SpeakerCleanup key={JSON.stringify([meeting.id,props.authGeneration,'cleanup'])} api={props.localApi} meetingId={meeting.id} current={()=>props.evidenceCurrent!(meeting.id,props.authGeneration!)}/>}
              {props.localApi && speakerReviewVersion !== undefined && (
                  <SpeakerViewFence preserveShell api={props.localApi}><SpeakerReview key={JSON.stringify([meeting.id, props.authGeneration, speakerReviewVersion])}
                    api={props.localApi} meetingId={meeting.id} segments={segments} profilesAvailable={props.speakerProfilesAvailable===true} liveSelections={snapshot.capabilities?.speaker_live_match_enrollment===true} matchAvailable={snapshot.capabilities?.speaker_match_review===true} evidenceAvailable={snapshot.capabilities?.speaker_confirmed_evidence_review===true} ended={isEnded}
                    permissionCurrent={speakerReviewPermissionCurrent}
                    canEnable={!isEnded && !isListeningThis && !isStartingThis}
                    onInspect={props.onInspectSegment} /></SpeakerViewFence>
                )}
              {(() => {
                const speakerFilterLabel = !speakerFilterActive
                  ? undefined
                  : speakerLocal.filter === 'overlap'
                    ? '多人同时发言'
                    : speakerLocal.view?.groups.find(
                        (g) => `group:${g.group_id}` === speakerLocal.filter,
                      )?.label_display || '所选发言人'
                return (
                  <>
                    {speakerLocalContextOk && speakerLocal.view?.feature_enabled && (
                      <SpeakerLocalBar
                        meetingId={meeting.id}
                        view={speakerLocal.view}
                        profiles={speakerLocal.profiles}
                        segments={segments}
                        loading={speakerLocal.loading}
                        modelsInstalled={speakerModelsInstalled}
                        isListening={isListeningThis}
                        liveUnavailable={Boolean(speakerLiveWarning)}
                        liveFollowMode={speakerLiveFollowMode}
                        isImporting={isImportingActive}
                        selectedFilter={speakerLocal.filter}
                        filteredVisibleCount={filteredTranscriptSegments.length}
                        hasMoreOlder={hasMoreOlder}
                        loadingOlder={loadingOlder}
                        onLoadOlder={props.onLoadOlderSegments}
                        onFilterChange={handleSpeakerLocalFilterChange}
                        onToggleMeetingEnabled={speakerLocal.toggleMeetingEnabled}
                        onAnalyze={speakerLocal.triggerAnalyze}
                        onUndo={speakerLocal.undoLabel}
                        onApplyLabel={speakerLocal.applyLabel}
                        onCancelVoice={speakerLocal.cancelVoice}
                        onEnrollVoiceprint={speakerLocal.enrollVoiceprint}
                        onOpenSpeakerSettings={props.onOpenSpeakerSettings ?? props.onOpenSettings}
                        onNamedExport={speakerLocal.namedExport}
                        onNotify={props.onNotify}
                      />
                    )}
                    <div className="flex-1 min-h-0">
                      <TranscriptPane
                        meeting={meeting}
                        effectiveTheme={effectiveTheme}
                        segments={filteredTranscriptSegments}
                        questions={currentQuestions}
                        evidenceContext={evidenceContext}
                        isOwner={isOwner}
                        searchQuery={searchQuery}
                        hasMoreOlder={hasMoreOlder}
                        showingOlderPage={showingOlderPage}
                        loadingOlder={loadingOlder}
                        followLatest={followLatest}
                        focusedSegmentId={focusedSegmentId}
                        pinnedSegmentId={evidencePinnedSegmentId}
                        pendingLocateSegmentId={pendingLocate?.segmentId ?? null}
                        pendingLocateSeq={pendingLocate?.seq ?? 0}
                        focusRequestSeq={focusRequestSeq}
                        selectedQuestionId={selectedQuestionId}
                        isListening={isListeningThis}
                        isImporting={isImportingActive}
                        onFollowLatestChange={handleFollowLatestChange}
                        onClearFocusedSegment={props.onClearFocusedSegment}
                        onConsumePendingLocate={handleConsumePendingLocate}
                        onLoadOlder={props.onLoadOlderSegments}
                        onReturnToLatest={props.onReturnToLatestSegments}
                        onInspectSegment={props.onInspectSegment}
                        onSelectQuestion={props.onSelectQuestion}
                        onAddUtterance={props.onAddUtterance}
                        onOpenQuestionFromComposer={handleOpenQuestionFromComposer}
                        speakerLocalView={speakerLocalContextOk ? speakerLocal.view : null}
                        speakerProfiles={speakerLocal.profiles}
                        speakerModelsInstalled={speakerModelsInstalled}
                        speakerLiveFollowMode={speakerLiveFollowMode}
                        speakerFilterKey={speakerLocal.filter}
                        speakerFilterLabel={speakerFilterLabel}
                        onClearSpeakerFilter={handleClearSpeakerFilter}
                        onApplySpeakerLabel={speakerLocalContextOk ? speakerLocal.applyLabel : undefined}
                        onEnrollVoiceprint={speakerLocalContextOk ? speakerLocal.enrollVoiceprint : undefined}
                      />
                    </div>
                  </>
                )
              })()}
            </div>
          ) : effectiveTab === 'summary' ? (
            (() => {
              const showClaimAuditSwitch = isOwner && isEnded && !snapIsDemo
              const showMinutesFile = () => (
                <MarkdownView
                  content={summaryContent ?? ''}
                  scrollContainerRef={summaryScrollRef}
                  generatedHeading={{
                    titles: [meeting.title, meeting.summary?.visible_title], suffix: ' · 会议纪要',
                  }}
                />
              )
              const legacySummary = () => summaryLoading && !summaryContent ? (
                  <p className="text-[13px] text-[var(--muted)] py-8">正在加载会议纪要…</p>
                ) : summaryContent ? (
                  showMinutesFile()
                ) : props.summaryLoadError ? (
                  <div
                    id="summary-load-error"
                    role="alert"
                    className="rounded-xl border border-[var(--danger-line)] bg-[var(--danger-bg)] px-4 py-5 flex flex-wrap items-center justify-between gap-3 text-[13px]"
                  >
                    <div className="space-y-1 min-w-0">
                      <p className="font-medium text-[var(--danger)] flex items-center gap-1.5">
                        <AlertTriangle className="w-4 h-4 shrink-0" />
                        <span>会议纪要读取失败</span>
                      </p>
                      <p className="text-[12.5px] text-[var(--body-ink)]">{props.summaryLoadError}</p>
                    </div>
                    {props.onRetrySummaryLoad && (
                      <button
                        type="button"
                        disabled={summaryLoading}
                        onClick={props.onRetrySummaryLoad}
                        className="mac-btn-secondary !h-[30px] !px-3.5 text-[12px] shrink-0"
                      >
                        <RefreshCw className="w-3.5 h-3.5" />
                        <span>重试读取</span>
                      </button>
                    )}
                  </div>
                ) : (
                  <div className="py-12 text-center space-y-2">
                    <p className="text-[14px] font-medium text-[var(--text)]">会议纪要尚未生成</p>
                    {!isEnded && !summary.message && (!isSynthetic || (meeting.permissions?.model && snapshot.capabilities?.model_enabled)) && (
                      <p className="text-[12.5px] text-[var(--muted)]">会议结束后会自动整理纪要。</p>
                    )}
                  </div>
                )
              const activeSummarySubTab =
                showClaimAuditSwitch && props.summarySubTab === 'claim_audit' ? 'claim_audit' : 'summary'
              const articleOpen = workspace && activeSummarySubTab === 'summary'
              const unresolvedP0 =
                props.claimAuditDoc?.unresolved_p0_count ??
                meeting.claim_audit?.unresolved_p0_count ??
                0
              const auditState = meeting.claim_audit?.state ?? props.claimAuditDoc?.state ?? 'idle'
              const auditSubtitle =
                auditState === 'completed'
                  ? '已审校 · 可逐条核对或转查证'
                  : auditState === 'running' || auditState === 'pending'
                    ? '审校进行中 · 完成后自动展示'
                    : auditState === 'permission_revoked'
                      ? '上次审校因授权变更而停止'
                      : meeting.scene_gate?.mode === 'listen'
                        ? '已按外部节目静默 · 可手动触发'
                        : '可按需梳理本场高风险主张'

              return (
                <div ref={summaryScrollRef} data-glass-skip="" className={`h-full min-h-0 overflow-y-auto vera-scroll px-6 space-y-4 ${articleOpen ? 'pb-5' : 'py-5'}`}>
                  {!articleOpen && <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--line)] pb-3">
                    <div className="flex flex-wrap items-center gap-3 min-w-0">
                      <div className="min-w-[168px]">
                        <h2 className="text-[15.5px] font-semibold text-[var(--text)]">
                          {activeSummarySubTab === 'claim_audit' ? '风险审校' : '会议纪要'}
                        </h2>
                        <p className="text-[12px] text-[var(--muted)] mt-0.5 truncate">
                          {activeSummarySubTab === 'claim_audit' ? auditSubtitle : summary.label}
                        </p>
                      </div>
                      {showClaimAuditSwitch && props.onSummarySubTabChange && (
                        <div
                          role="tablist"
                          aria-label="纪要与风险审校切换"
                          className="inline-flex items-center rounded-lg border border-[var(--line)] bg-[var(--panel)] p-0.5 text-[12px]"
                        >
                          <button
                            type="button"
                            role="tab"
                            aria-selected={activeSummarySubTab === 'summary'}
                            onClick={() => props.onSummarySubTabChange?.('summary')}
                            className={`px-2.5 py-1 rounded-md transition-colors ${
                              activeSummarySubTab === 'summary'
                                ? 'bg-[var(--surface)] text-[var(--text)] font-medium shadow-xs'
                                : 'text-[var(--muted)] hover:text-[var(--text)]'
                            }`}
                          >
                            纪要正文
                          </button>
                          <button
                            type="button"
                            role="tab"
                            aria-selected={activeSummarySubTab === 'claim_audit'}
                            onClick={() => props.onSummarySubTabChange?.('claim_audit')}
                            className={`px-2.5 py-1 rounded-md transition-colors inline-flex items-center gap-1.5 ${
                              activeSummarySubTab === 'claim_audit'
                                ? 'bg-[var(--surface)] text-[var(--text)] font-medium shadow-xs'
                                : 'text-[var(--muted)] hover:text-[var(--text)]'
                            }`}
                          >
                            <span>风险审校</span>
                            {unresolvedP0 > 0 && (
                              <span className="inline-flex items-center justify-center min-w-[18px] h-[16px] px-1 rounded-full text-[10.5px] font-semibold bg-[var(--danger-bg)] text-[var(--danger)] border border-[var(--danger-line)] mono-num">
                                {unresolvedP0}
                              </span>
                            )}
                          </button>
                        </div>
                      )}
                    </div>
                    {!snapIsDemo && activeSummarySubTab === 'summary' && !(hasMinutes && !snapshot.capabilities?.minutes_v2) && (
                      <div className="flex items-center gap-2">
                        {isOwner && !documentMeeting && (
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
                        {isOwner && !props.snapshotFailed && (needsModel || !meeting.summary?.document_revision) && (
                          <SummaryAction
                            key={summary.confirmationKey ?? meeting.id}
                            action={summary.action}
                            confirmUncertain={summary.confirmationKey !== null}
                            onOpenSettings={props.onOpenSettings}
                            onOpenPermissions={props.onOpenPermissionsDialog}
                            onGenerate={regenerateSummary}
                          />
                        )}
                      </div>
                    )}
                  </div>}
                  {activeSummarySubTab === 'claim_audit' ? (
                    <ClaimAuditPane
                      speakerScope={auditSpeakerScope}
                      meeting={meeting}
                      doc={props.claimAuditDoc ?? null}
                      loading={Boolean(props.claimAuditLoading)}
                      error={props.claimAuditError ?? null}
                      capabilities={snapshot.capabilities}
                      hasTranscript={(snapshot.segment_count ?? segments.length) > 0}
                      scrollContainerRef={summaryScrollRef}
                      onRunAudit={handleRunClaimAudit}
                      onItemAction={handleClaimAuditItemAction}
                      onPromoteItem={handlePromoteClaimAuditItem}
                      onInspectSource={handleInspectClaimAuditSource}
                      onSelectQuestion={props.onSelectQuestion}
                      onRetryLoad={handleRetryClaimAuditLoad}
                      onOpenPermissions={props.onOpenPermissionsDialog}
                      onNotify={props.onNotify}
                    />
                  ) : (
                    <>
                      {snapshot.capabilities?.minutes_v2 && !isEnded && isOwner && props.localApi && !props.snapshotFailed && <LivePersonalNotes key={meeting.id} api={props.localApi} meetingId={meeting.id}/>}
                      {!isEnded && !snapIsDemo && !summaryContent && !meeting.summary?.has_result && !meeting.summary?.document_revision && !meeting.summary?.minutes_v2_revision ? (
                        <section
                          data-testid="minutes-live-in-progress"
                          aria-label="本场收音中"
                          className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] p-6 text-center space-y-3"
                        >
                          <h3 className="text-[15px] font-semibold text-[var(--text)]">
                            {isListeningThis ? '本场收音中 · 结束会议后生成正式纪要' : '会议进行中 · 结束会议后生成正式纪要'}
                          </h3>
                          <p className="text-[13px] text-[var(--muted)] max-w-[460px] mx-auto leading-relaxed">
                            当前会议尚未结束。点击结束会议后，将停止本场录音并整理可编辑的正式纪要，以及仅本人可见的「与上次相比」。
                          </p>
                          <div className="flex items-center justify-center gap-2 pt-1">
                            <button
                              type="button"
                              onClick={props.onOpenEndMeetingDialog}
                              className="mac-btn-primary"
                            >
                              结束本场会议并生成纪要
                            </button>
                            <button
                              type="button"
                              onClick={() => props.onMeetingTabChange('transcript')}
                              className="mac-btn-secondary"
                            >
                              返回实时转写
                            </button>
                          </div>
                        </section>
                      ) : workspace && props.localApi && (
                        <MinutesWorkspace
                          forceReadOnly={!snapshot.capabilities?.minutes_v2 || props.snapshotFailed}
                          onEditingChange={setEditingDocument}
                          edits={props.minutesEdits}
                          onGenerationChanged={props.onRetrySnapshot}
                          onDraftSaved={props.onRetrySnapshot}
                          hasTranscript={(snapshot.segment_count ?? segments.length) > 0}
                          legacySummary={meeting.summary?.has_result || meeting.summary?.minutes_v2_revision
                            ? legacySummary : undefined}
                          setupLabel={summary.action === 'settings' ? '设置文字模型' : '确认本场授权'}
                          modelUnavailable={needsModel}
                          modelRecipient={!needsModel && model ? [model.name, model.base_url].filter(Boolean).join(' · ') : undefined}
                          onModelSetup={summary.action === 'settings' ? props.onOpenSettings : props.onOpenPermissionsDialog}
                          onFeedback={useMinutes ? props.onOpenSummaryFeedbackDialog : undefined}
                          onRiskAudit={showClaimAuditSwitch && props.onSummarySubTabChange
                            ? () => props.onSummarySubTabChange?.('claim_audit') : undefined}
                          riskCount={unresolvedP0}
                          onTranscript={() => props.onMeetingTabChange('transcript')}
                          generation={meeting.summary?.generation}
                          documentVersion={JSON.stringify([
                            meeting.summary?.document_revision, meeting.summary?.minutes_v2_revision,
                            snapshot.transcript_page?.revision_epoch ?? meeting.transcript_revision_epoch,
                            meeting.summary?.basis_stale, meeting.base_files?.minutes_document?.state,
                            meeting.title,
                          ])}
                          key={JSON.stringify([meeting.id, props.authGeneration, displayShared])}
                          api={props.localApi}
                          meetingId={meeting.id}
                          onLocate={props.onInspectMinuteSource ?? props.onLocateSegment}
                          native={nativeAvailable}
                          consumeBootPrefetch={props.consumeBootPrefetchedMinutes}
                          isEnded={isEnded}
                          isOwner={isOwner}
                          displayShared={displayShared}
                          localOnlyActive={localOnlyActive || meeting.local_only?.active === true}
                          onExitDisplayShared={onExitDisplayShared}
                          onInspectContinuityQuotes={openQuoteDrawer}
                          onContinuityChanged={props.onRetrySnapshot}
                          onNotify={props.onNotify}
                        />
                      )}
                      {summary.message && !articleOpen && (
                        <div className="rounded-xl border border-[var(--danger-line)] bg-[var(--danger-bg)] px-3.5 py-2.5 text-[12.5px] text-[var(--danger)]">
                          {summary.message}
                        </div>
                      )}
                      {!articleOpen && props.summaryLoadError && summaryContent && (
                        <div
                          role="alert"
                          className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-3 text-[12.5px]"
                        >
                          <span className="text-[var(--warning)]">
                            刷新最新会议纪要失败：{props.summaryLoadError}（当前展示上一版纪要）
                          </span>
                          {props.onRetrySummaryLoad && (
                            <button
                              type="button"
                              disabled={summaryLoading}
                              onClick={props.onRetrySummaryLoad}
                              className="mac-btn-secondary !h-[28px] !px-3 text-[12px] shrink-0"
                            >
                              <RefreshCw className="w-3.5 h-3.5" />
                              <span>{summaryLoading ? '重试中…' : '重试读取'}</span>
                            </button>
                          )}
                        </div>
                      )}
                      {!articleOpen && legacySummary()}
                    </>
                  )}
                </div>
              )
            })()
          ) : effectiveTab === 'questions' ? (
            <QuestionsPane
              questions={currentQuestions}
              meetingId={meeting.id}
              evidenceContext={evidenceContext}
              selectedQuestionId={selectedQuestionId}
              questionLocateSeq={props.questionLocateSeq}
              filter={queueFilter}
              isEnded={isEnded}
              isOwner={isOwner}
              isListening={isListeningThis}
              isStarting={isStartingThis}
              isImporting={isImportingActive}
              isAudioFile={isAudioFileMeeting}
              researchPaused={Boolean(meeting.research_paused)}
              snapshotFailed={Boolean(props.snapshotFailed)}
              searchQuery={searchQuery}
              effectiveTheme={effectiveTheme}
              onFilterChange={props.onQueueFilterChange}
              onSelectQuestion={props.onSelectQuestion}
              onAddQuestion={snapIsDemo ? undefined : handleAddQuestion}
              onOpenFeishuSettings={props.onOpenFeishuSettings}
              localApi={props.localApi}
              continuity={snapshot.continuity ?? meeting.continuity}
              displayShared={displayShared}
              onInspectContinuityQuotes={openQuoteDrawer}
              onRefreshContinuity={props.onRetrySnapshot}
              onNotify={props.onNotify}
            />
          ) : (
            <MeetingFilesPane
              hasTranscript={(snapshot.segment_count ?? segments.length) > 0}
              onOpenObsidianSettings={props.onOpenObsidianSettings}
              localApi={props.localApi}
              meeting={meeting}
              capabilities={snapshot.capabilities}
              onOpenSettings={props.onOpenSettings}
              onOpenPermissions={props.onOpenPermissionsDialog}
              isOwner={isOwner}
              nativeAvailable={nativeAvailable}
              previewKind={filePreviewKind}
              namedReading={props.localApi && speakerReviewVersion !== undefined && isEnded ? (
                <SpeakerViewFence preserveShell api={props.localApi}><SpeakerNamedReading key={JSON.stringify([meeting.id, props.authGeneration, speakerReviewVersion])}
                  api={props.localApi} meetingId={meeting.id} grantVersion={speakerReviewVersion}
                  canGenerate={meeting.transcript_reading?.state === 'ready' && speakerReviewVersion > 0}
                  current={() => props.evidenceCurrent!(meeting.id, props.authGeneration!)} /></SpeakerViewFence>
              ) : undefined}
              previewTitle={filePreviewKind === 'summary' ? '会议纪要' : '完整转写'}
              previewContent={filePreviewContent}
              previewLoading={filePreviewLoading}
              previewFailed={props.filePreviewFailed}
              onOpenFolder={props.onOpenMeetingFolder}
              onOpenPreview={props.onOpenFilePreview}
              onClosePreview={props.onCloseFilePreview}
              onDownloadTranscript={props.onDownloadTranscript}
              onTranscriptReading={props.onTranscriptReading}
              readingEvidenceReady={props.readingEvidenceReady}
              onRetryArchive={props.onRetryArchive}
              onRegenerateSummary={regenerateSummary}
              onMergeAudio={props.onMergeAudio}
              onOpenRecording={props.onOpenRecording}
              onRetranscribeRecording={props.onRetranscribeRecording}
              onOpenSummaryRevision={props.onOpenSummaryRevisionDialog}
              onOpenSummaryFeedback={props.onOpenSummaryFeedbackDialog}
              onReadDocument={documentMeeting && isOwner ? () => {
                props.onSummarySubTabChange?.('summary')
                props.onMeetingTabChange('summary')
              } : undefined}
            />
          )}
        </div>

        {/* Middle pane in Panorama mode: Questions Queue */}
        {layout === 'b' && !expandReading && (
          <div className="w-[26%] min-w-[296px] min-h-0 border-r border-[var(--line)]">
            <QuestionsPane
              questions={currentQuestions}
              meetingId={meeting.id}
              evidenceContext={evidenceContext}
              selectedQuestionId={selectedQuestionId}
              questionLocateSeq={props.questionLocateSeq}
              filter={queueFilter}
              isEnded={isEnded}
              isOwner={isOwner}
              isListening={isListeningThis}
              isStarting={isStartingThis}
              isImporting={isImportingActive}
              isAudioFile={isAudioFileMeeting}
              researchPaused={Boolean(meeting.research_paused)}
              snapshotFailed={Boolean(props.snapshotFailed)}
              searchQuery={searchQuery}
              effectiveTheme={effectiveTheme}
              onFilterChange={props.onQueueFilterChange}
              onSelectQuestion={props.onSelectQuestion}
              onAddQuestion={snapIsDemo ? undefined : handleAddQuestion}
              onOpenFeishuSettings={props.onOpenFeishuSettings}
              localApi={props.localApi}
              continuity={snapshot.continuity ?? meeting.continuity}
              displayShared={displayShared}
              onInspectContinuityQuotes={openQuoteDrawer}
              onRefreshContinuity={props.onRetrySnapshot}
              onNotify={props.onNotify}
            />
          </div>
        )}

        {/* Right pane: Evidence Dossier (auto-collapsed in Focus mode when no question selected) */}
        {showDossierPane && <div
          className={`min-w-0 min-h-0 ${
            layout === 'b' ? 'flex-1' : 'w-[42%] max-w-[520px] min-w-[340px]'
          }`}
        >
          <DossierPane
            readOnly={snapIsDemo}
            key={JSON.stringify([meeting.id, selectedQuestion?.id, selectedQuestion?.version])}
            question={selectedQuestion}
            allQuestions={currentQuestions}
            meetingTitle={meeting.title}
            meetingSummary={meeting.summary}
            document={selectedDoc}
            detailTab={detailTab}
            showBackButton={layout === 'a' && Boolean(selectedQuestion)}
            backLabel={effectiveTab === 'questions' ? '全部问题' : '收起案卷'}
            effectiveTheme={effectiveTheme}
            serverOffsetMs={serverOffsetMs}
            nowMs={nowMs}
            onBack={handleBackFromDossier}
            onDetailTabChange={props.onDetailTabChange}
            evidenceContext={evidenceContext}
            isOwner={isOwner}
            questionFeedback={props.questionFeedback}
            onOpenFeishuSettings={props.onOpenFeishuSettings}
            onSelectQuestion={props.onSelectQuestion}
            onLocateSegment={props.onLocateSegment}
            onQuestionAction={props.onQuestionAction}
            onEditQuestion={handleEditDossierQuestion}
            onSetPublicQuery={props.onOpenPublicQueryDialog}
            onMemoryEntryAction={props.onMemoryEntryAction}
          />
        </div>}
      </div>

      <SourceQuoteDrawer
        open={quoteDrawer.open}
        title={quoteDrawer.title}
        subtitle={quoteDrawer.subtitle}
        quotes={quoteDrawer.quotes}
        isRecordingLive={isListeningThis || Boolean(props.backgroundLiveMeeting)}
        recordingLabel={
          displayShared
            ? undefined
            : isListeningThis
              ? meeting.title
              : props.backgroundLiveMeeting?.title
        }
        displayShared={displayShared}
        returnFocusTo={quoteDrawer.returnFocusTo}
        relinkAction={quoteDrawer.relinkAction}
        onLocateSegment={(mid, sid) => {
          closeQuoteDrawer()
          if (mid === meeting.id) {
            props.onLocateSegment(sid)
          } else if (onOpenTranscriptSource) {
            onOpenTranscriptSource(mid, sid)
          }
        }}
        onClose={closeQuoteDrawer}
      />

      {props.localApi && (
        <OriginalDateModal
          open={dateModalOpen && !displayShared}
          api={props.localApi}
          meetingId={meeting.id}
          meetingTitle={meeting.title}
          initialOccurredAt={meeting.occurred_at}
          returnFocusTo={dateTriggerRef.current}
          onUpdated={() => {
            props.onRetrySnapshot?.()
            props.onNotify?.('已更新原始会议日期并重算顺序')
          }}
          onClose={() => setDateModalOpen(false)}
        />
      )}
    </section>
  )
})

const MeetingHeaderDuration = memo(function MeetingHeaderDuration({
  meeting,
  serverOffsetMs,
  nowMs,
}: {
  meeting: MeetingSnapshot['meeting']
  serverOffsetMs: number
  nowMs?: number
}) {
  const liveNowMs = useLiveClock(
    meeting.state === 'active' && meeting.input_kind !== 'audio_file',
    nowMs,
  )
  const durationInfo = meetingDurationInfo(meeting, serverOffsetMs, liveNowMs)
  if (!durationInfo) return null
  return (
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
  )
})
