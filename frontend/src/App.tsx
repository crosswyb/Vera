import {registerNewSpeakerConsent,type NewSpeakerMode} from './components/meeting/speakerLiveConsent'
import { lazy, memo, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { GlassStyles } from './components/liquid-glass'
import { GlassToaster, toast } from './components/liquid-glass/glass-toast'
import { Sidebar } from './components/layout/Sidebar'
import { TopBar } from './components/layout/TopBar'
import { NativeRecoveryBanner } from './components/common/NativeRecoveryBanner'
import { LoginView } from './components/views/LoginView'
import { MeetingsView } from './components/views/MeetingsView'
import { useWorkspaceReadiness } from './hooks/useReadiness'
import { isOccupied, preparationKey, speechState, transcriptionInterrupted, type Entry, type Mode, type PreparedChecks } from './lib/readiness'
import './components/settings/readiness.css'
import { AlertTriangle } from 'lucide-react'
import {
  countOtherActiveSummaryTermCorrections,
  feishuConfirmationNotice,
  hasActiveSummaryTermCorrection,
  loaded,
  matchesQuestionTab,
  projectMeetingSearch,
  questionPresentation,
  selectCurrentQuestionById,
  selectCurrentQuestions,
  validAnchorRef,
} from './components/meeting/questionPresentation'
import { MeetingView, type MinutesRunRequest } from './components/meeting/MeetingView'
import type { MinutesEdits } from './components/meeting/MinutesDraft'

const MaterialsView = lazy(() =>
  import('./components/views/MaterialsView').then((m) => ({ default: m.MaterialsView })),
)
const VeraChatView = lazy(() =>
  import('./components/views/VeraChatView').then((m) => ({ default: m.VeraChatView })),
)
const GuideView = lazy(() =>
  import('./components/views/GuideView').then((m) => ({ default: m.GuideView })),
)
const ReadinessDialog = lazy(() => import('./components/settings/ReadinessDialog'))
const SettingsView = lazy(() =>
  import('./components/settings/SettingsView').then((m) => ({ default: m.SettingsView })),
)
import {
  cloudSettingsMissing,
  DeleteMeetingDialog,
  EndMeetingDialog,
  ImportAudioDialog,
  PermissionsDialog,
  RenameMeetingDialog,
  SpeechConsentDialog,
  StartMeetingDialog,
  SwitchMeetingDialog,
} from './components/dialogs/MeetingDialogs'
import {
  ActivityDialog,
  MeetingInfoDialog,
  MemoryFeedbackDialog,
  QuestionDialog,
  SearchQueryDialog,
  SummaryRevisionDialog,
  TranscriptSourceDialog,
} from './components/dialogs/ContentDialogs'
import { ApiError, clearApiEtagCache, createApiClient } from './lib/api'
import {
  formatDeltaCursorQuery,
  isRefining,
  mergeDeduplicatedSegments,
  mergeLiveVisibleSegments,
  mergeSnapshotDelta,
  parseDeltaCursorHeader,
  pendingRefinements,
  reconcileSnapshotForPoll,
  segmentEventSeq,
  segmentKey,
  type LiveVisibleSegmentsCache,
} from './lib/snapshotMerge'
import {
  consumeDesktopBootstrapAccess,
  downloadMarkdownFile,
  isNativeAvailable,
  postNative,
} from './lib/nativeBridge'
import {
  applyDensityToDom,
  applyThemeToDom,
  persistDensityPreference,
  persistLayoutPreference,
  persistThemePreference,
  readInitialPreferences,
} from './lib/preferences'
import {
  computeSpeechUploadScope,
  isAuthorizedSpeechRevisionValid,
  matchesAuthorizedSpeechScope,
  type SpeechUploadScope,
} from './lib/speechConsent'
import {
  formatTime,
  isWorkingQuestion,
  meetingModelActionAllowed,
  hasStandaloneMinutes,
  SPEECH_PROVIDER_LABELS,
  SPEECH_SOURCE_LABELS,
} from './lib/format'
import {
  isActiveCaptureState,
  resolveBackgroundLiveMeeting,
  shouldPromptSwitchMeeting,
  type BackgroundLiveMeetingInfo,
} from './lib/navigation'
import { useNativeState } from './hooks/useNativeState'
import { useScopedSearch } from './hooks/useScopedSearch'
import type {
  AuditPromoteContext,
  AudioSourceKind,
  ClaimAuditDocument,
  ClaimAuditItem,
  ClaimAuditSummary,
  DensityPreference,
  DetailTabKey,
  HomeResponse,
  LayoutPreference,
  LocalOnlyStatusResponse,
  LocalOnlySwitchNativeState,
  ResumeLocalOnlyOptions,
  MaterialItem,
  MeetingPermissions,
  MeetingRecord,
  PostMinutesChoice,
  TranscriptReading,
  MeetingSearchResult,
  MeetingSnapshot,
  MeetingTabKey,
  NativeState,
  QuestionRecord,
  RouteKind,
  SceneGateState,
  ServiceSettingsResponse,
  SettingsTabKey,
  SnapshotDeltaCursor,
  SnapshotDeltaPayload,
  ThemePreference,
  TranscriptSegment,
} from './lib/types'
import type { SearchFilterKind } from './components/meeting/MeetingSearchPane'
import type { QueueFilterKind } from './components/meeting/QuestionsPane'

interface DispatchedImport {
  meetingId: string
  requestId: string
  fileId: string
  digest: string
}

interface ImportSession {
  requestId: string
  authGeneration: number
  route: RouteKind
  originMeetingId: string
  target?: {
    kind: 'bind' | 'retranscribe'
    meetingId: string
    title: string
    permissions?: MeetingPermissions
    digest?: string
  }
  retry?: DispatchedImport
}

let audioRequestSequence = 0
function newAudioRequestId() {
  return `audio-${Date.now()}-${++audioRequestSequence}`
}

function expectedSpeech(settings: ServiceSettingsResponse | null, scope: SpeechUploadScope) {
  return { expectedSpeechProvider: scope.provider, expectedSpeechRevision: settings?.revision }
}

// New meetings select their source only after the grant is saved. Mirror
// the native counter, including its wrap at the last safe JS integer.
function expectedSourceRevision(state: NativeState | null, source: AudioSourceKind) {
  const revision = state?.audioSourceRevision
  if (revision === undefined || (state?.audioSource || 'system') === source) return revision
  return revision === Number.MAX_SAFE_INTEGER ? 1 : revision + 1
}

function matchesSelection(session: ImportSession, state: NativeState | null) {
  if (state?.audioSelectionRequestId === session.requestId) return true
  const retry = session.retry
  return Boolean(retry && state?.audioSelectionRequestId === retry.requestId &&
    state.audioFile?.id === retry.fileId && state.audioFile.digest === retry.digest)
}

function discardSelection(session: ImportSession) {
  postNative({ action: 'discardAudioSelection', requestId: session.requestId })
  if (session.retry) postNative({ action: 'discardAudioSelection', requestId: session.retry.requestId })
}

interface ParsedHash {
  route: RouteKind
  meetingId: string
  veraSessionId: string
  settingsTab: SettingsTabKey
  questionId: string | null
  detailTab: DetailTabKey
  meetingTab: MeetingTabKey
}

function parseHash(raw: string): ParsedHash {
  const cleaned = (raw || '').replace(/^#/, '')
  const [pathPart, queryPart] = cleaned.split('?')
  const parts = pathPart.split('/').filter(Boolean)
  const params = new URLSearchParams(queryPart || '')
  const head = parts[0] || 'meetings'

  if (head === 'meeting' && parts[1]) {
    const viewParam = params.get('view')
    const meetingTab: MeetingTabKey =
      viewParam === 'files'
        ? 'files'
        : viewParam === 'summary'
          ? 'summary'
          : viewParam === 'questions'
            ? 'questions'
            : 'transcript'
    const tabParam = params.get('tab')
    const detailTab: DetailTabKey =
      tabParam === 'sources' ? 'sources' : tabParam === 'document' ? 'document' : 'answer'
    return {
      route: 'meeting',
      meetingId: decodeURIComponent(parts[1]),
      veraSessionId: '',
      settingsTab: 'start',
      questionId: params.get('question'),
      detailTab,
      meetingTab,
    }
  }
  if (head === 'materials') {
    return {
      route: 'materials',
      meetingId: '',
      veraSessionId: '',
      settingsTab: 'start',
      questionId: null,
      detailTab: 'answer',
      meetingTab: 'transcript',
    }
  }
  if (head === 'vera') {
    return {
      route: 'vera',
      meetingId: '',
      veraSessionId: parts[1] ? decodeURIComponent(parts[1]) : '',
      settingsTab: 'start',
      questionId: null,
      detailTab: 'answer',
      meetingTab: 'transcript',
    }
  }
  if (head === 'guide') {
    return {
      route: 'guide',
      meetingId: '',
      veraSessionId: '',
      settingsTab: 'start',
      questionId: null,
      detailTab: 'answer',
      meetingTab: 'transcript',
    }
  }
  if (head === 'memory') {
    return {
      route: 'settings',
      meetingId: '',
      veraSessionId: '',
      settingsTab: 'memory',
      questionId: null,
      detailTab: 'answer',
      meetingTab: 'transcript',
    }
  }
  if (head === 'settings') {
    const sub = parts[1] as SettingsTabKey | undefined
    const valid: SettingsTabKey[] = [
      'start',
      'audio',
      'ai',
      'memory',
      'speaker',
      'obsidian',
      'feishu',
      'general',
      'output',
    ]
    return {
      route: 'settings',
      meetingId: '',
      veraSessionId: '',
      settingsTab: sub && valid.includes(sub) ? sub : 'start',
      questionId: null,
      detailTab: 'answer',
      meetingTab: 'transcript',
    }
  }
  return {
    route: 'meetings',
    meetingId: '',
    veraSessionId: '',
    settingsTab: 'start',
    questionId: null,
    detailTab: 'answer',
    meetingTab: 'transcript',
  }
}

function buildMeetingHash(
  meetingId: string,
  opts?: {
    meetingTab?: MeetingTabKey
    detailTab?: DetailTabKey
    questionId?: string | null
  },
): string {
  const params = new URLSearchParams()
  if (opts?.meetingTab && opts.meetingTab !== 'transcript') {
    params.set('view', opts.meetingTab)
  }
  if (opts?.questionId) {
    params.set('question', opts.questionId)
  }
  if (opts?.detailTab && opts.detailTab !== 'answer') {
    params.set('tab', opts.detailTab)
  }
  const qs = params.toString()
  return `#meeting/${encodeURIComponent(meetingId)}${qs ? `?${qs}` : ''}`
}

function computeSummaryRevisionKey(meeting: MeetingRecord | null | undefined): string {
  if (!meeting) return 'pending-snapshot'
  const state = meeting.summary?.state || meeting.summary_state || ''
  const generation = meeting.summary?.generation ?? ''
  const hash = meeting.base_files?.summary?.hash || ''
  const path = meeting.base_files?.summary?.path || ''
  return JSON.stringify([
    state, generation, hash, path, meeting.summary?.basis_stale, meeting.summary?.incomplete,
    meeting.summary?.document_revision, meeting.summary?.minutes_v2_revision,
    meeting.base_files?.minutes_document?.hash, meeting.transcript_revision_epoch, meeting.title,
  ])
}

type SnapshotValidator = { meetingId: string; etag: string; cursor: SnapshotDeltaCursor | null }

function readSnapshotResponse(mid: string, baseline: MeetingSnapshot | null, raw: unknown, headers: Headers) {
  const { snapshot, cursor } = mergeSnapshotDelta(baseline, raw as MeetingSnapshot | SnapshotDeltaPayload)
  if (snapshot.meeting?.id !== mid) throw new Error('会议不匹配')
  const etag = headers.get('ETag')
  const validator = etag
    ? { meetingId: mid, etag, cursor: cursor ?? parseDeltaCursorHeader(headers.get('X-Vera-Delta-Cursor')) }
    : null
  return { snapshot, validator }
}

type FilePreview = {
  meetingId: string
  authGeneration: number
  kind: 'summary' | 'transcript'
  revisionKey: string
  status: 'loading' | 'ready' | 'failed'
  content: string | null
}

function previewRevisionKey(meeting: MeetingRecord, kind: FilePreview['kind']): string {
  if (kind === 'summary') return computeSummaryRevisionKey(meeting)
  const transcript = meeting.base_files?.transcript
  return JSON.stringify([transcript?.state, transcript?.hash, transcript?.path])
}

interface TranscriptPageResponse {
  segments: TranscriptSegment[]
  has_more?: boolean
  next_before?: number | null
}

interface TranscriptGap {
  after: number
  before: number
  failures: number
  refinementOnly?: boolean
}

interface TranscriptHistory {
  meetingId: string
  segments: TranscriptSegment[]
  nextBefore: number | null
  hasMore: boolean
  gaps: TranscriptGap[]
  recheckRefinements?: boolean
}

function isInterimSegment(segment: TranscriptSegment): boolean {
  return segment.type === 'transcript.interim' || segment.interim === true
}

// A fallback can settle in place without a new event or revision. Only a
// fresh snapshot (not a cached 304) warrants revisiting pending history.
function queueRefinementChecks(history: TranscriptHistory, latestIds: Set<string>): TranscriptHistory {
  const pending = pendingRefinements(history.segments)
  if (!pending.length) return history
  if (history.gaps.some(gap => gap.refinementOnly)) {
    // Coalesce polls that arrived while the previous check was in flight.
    return history.recheckRefinements ? history : { ...history, recheckRefinements: true }
  }
  const positions = pending
    .filter(s => !isInterimSegment(s) && segmentKey(s) && !latestIds.has(segmentKey(s)))
    .map(segmentEventSeq)
    .filter((seq): seq is number => seq !== null && Number.isSafeInteger(seq) && seq > 0)
    .sort((a, b) => a - b)
  if (!positions.length) return history
  const gaps = history.gaps.slice()
  // Bound even sparse ranges to a single history page per request.
  for (let i = 0; i < positions.length; i++) {
    const after = positions[i] - 1
    while (i + 1 < positions.length && positions[i + 1] - after <= 120) i++
    gaps.push({ after, before: positions[i] + 1, failures: 0, refinementOnly: true })
  }
  return { ...history, gaps }
}

function applyRefinementCheck(history: TranscriptHistory, page: TranscriptPageResponse, current: MeetingSnapshot) {
  const byId = new Map(page.segments.map(s => [segmentKey(s), s]))
  const latestIds = new Set(current.segments.map(segmentKey))
  const retracted = new Set(current.transcript_page?.retracted_ids ?? [])
  const updates: TranscriptSegment[] = []
  for (const row of pendingRefinements(history.segments)) {
    const key = segmentKey(row)
    const fresh = byId.get(key)
    if (!key || !fresh || latestIds.has(key) || retracted.has(key) || isRefining(fresh) ||
        fresh.retracted || fresh.type !== 'transcript.final' || fresh.revision !== row.revision ||
        segmentEventSeq(fresh) !== segmentEventSeq(row) ||
        (fresh.meeting_id && fresh.meeting_id !== history.meetingId)) continue
    // The history response may predate a manual edit. Never replace text,
    // speaker annotations or any other fields from this status-only read.
    updates.push({ ...row, asr_state: fresh.asr_state, code: fresh.code })
  }
  const segments = updates.length ? mergeDeduplicatedSegments(history.segments, updates, retracted) : history.segments
  const next = { ...history, segments, gaps: history.gaps.slice(1) }
  if (!next.recheckRefinements || next.gaps.some(gap => gap.refinementOnly)) return next
  return queueRefinementChecks({ ...next, recheckRefinements: false }, latestIds)
}

function advanceTranscriptWindow(
  history: TranscriptHistory,
  previous: MeetingSnapshot,
  current: MeetingSnapshot,
): TranscriptHistory {
  if (previous === current) return history
  const retracted = new Set(current.transcript_page?.retracted_ids ?? [])
  const latestIds = new Set(current.segments.map(segmentKey))
  const first = current.segments[0]
  const before = current.transcript_page?.next_before ?? (first ? segmentEventSeq(first) : null)
  const slidOut = previous.segments.filter((segment) => {
    const key = segmentKey(segment)
    if (!key || isInterimSegment(segment) || latestIds.has(key) || retracted.has(key)) return false
    const seq = segmentEventSeq(segment)
    if (seq !== null && before !== null) {
      // Older servers use the first visible sequence even if a durable
      // final sorts just before a provisional row at the same position.
      return seq < before || (seq === before && first && isInterimSegment(first) && key < segmentKey(first))
    }
    return current.segments.length >= 120
  })

  // A revision keeps its segment ID but moves to a new event. Only event
  // positions establish continuity, even when all previous IDs were retracted.
  // An interim borrows the next event number. It cannot certify that the
  // corresponding durable final has been fetched.
  const after = previous.segments.reduce((max, segment) =>
    isInterimSegment(segment) ? max : Math.max(max, segmentEventSeq(segment) ?? 0), 0)
  let gaps = history.gaps
  if (current.transcript_page?.has_more && before !== null && after > 0 && before > after + 1) {
    const gap = { after, before, failures: 0 }
    // A failed status refresh must never prevent fetching missing text.
    gaps = gaps[0]?.refinementOnly && gaps[0].failures >= 2 ? [gap, ...gaps] : [...gaps, gap]
  }
  if (!slidOut.length && !retracted.size && gaps === history.gaps) return queueRefinementChecks(history, latestIds)
  const prevEpoch = previous.transcript_page?.revision_epoch
  const curEpoch = current.transcript_page?.revision_epoch
  const revisionEpochUnchanged =
    Number.isSafeInteger(prevEpoch) &&
    Number.isSafeInteger(curEpoch) &&
    prevEpoch === curEpoch &&
    retracted.size === 0
  return queueRefinementChecks({
    ...history,
    gaps,
    segments: mergeDeduplicatedSegments(history.segments, slidOut, retracted, {
      revisionEpochUnchanged,
    }),
  }, latestIds)
}

type QuestionAttempt = {
  meetingId: string; id: string; minVersion: number; minGeneration: number; settled: boolean
}

type QuestionWrite = {
  action: 'approve' | 'retry' | 'prioritize' | 'cancel'
  public_query?: string
  web_search_requested?: boolean
} | {
  title: string
  public_query: string
  web_search_requested: boolean
  apply_terms_to_summary?: boolean
}

function confirmedQuestionRejection(error: unknown): error is ApiError {
  // A generic 400 may be raised while publishing the index *after* a commit.
  if (!(error instanceof ApiError) || ![400, 403, 409, 413, 415].includes(error.status)) return false
  return error.details.write_status === 'not_applied' && typeof error.details.error === 'string' && !!error.details.error.trim() &&
    Object.keys(error.details).every(key => key === 'error' || key === 'write_status')
}

const MeetingSelectOptions = memo(function MeetingSelectOptions({
  meetings,
  activeMeetingId,
}: {
  meetings: MeetingRecord[]
  activeMeetingId: string
}) {
  const needsFallbackSelectedOption =
    Boolean(activeMeetingId) && !meetings.some((m) => m.id === activeMeetingId)
  return (
    <select
      id="meeting-select"
      hidden
      aria-hidden="true"
      value={activeMeetingId}
      onChange={() => {}}
    >
      <option value="">选择会议</option>
      {needsFallbackSelectedOption && (
        <option value={activeMeetingId}>{activeMeetingId}</option>
      )}
      {meetings.map((m) => (
        <option key={m.id} value={m.id}>
          {m.title}
        </option>
      ))}
    </select>
  )
})

const EMPTY_MEETINGS: MeetingRecord[] = []
const EMPTY_MATERIALS: MaterialItem[] = []

export function App() {
  const nativeAvailable = isNativeAvailable()

  // Preferences
  const initialPrefs = useMemo(() => readInitialPreferences(), [])
  const [themePref, setThemePref] = useState<ThemePreference>(initialPrefs.theme)
  const [effectiveTheme, setEffectiveTheme] = useState<'light' | 'dark'>(() =>
    applyThemeToDom(initialPrefs.theme),
  )
  const [layoutPref, setLayoutPref] = useState<LayoutPreference>(initialPrefs.layout)
  const [densityPref, setDensityPref] = useState<DensityPreference>(initialPrefs.density)
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false)
  const [displayShared, setDisplayShared] = useState(false)
  const displaySharedRef = useRef(displayShared)
  displaySharedRef.current = displayShared
  const [localOnlyReceipt, setLocalOnlyReceipt] = useState<LocalOnlySwitchNativeState | null>(null)
  const [localOnlyStatusByMeeting, setLocalOnlyStatusByMeeting] = useState<
    Record<string, LocalOnlyStatusResponse>
  >({})
  const [pendingLocalOnlySwitchMeetingId, setPendingLocalOnlySwitchMeetingId] = useState<string | null>(null)
  const [localOnlyActionBusy, setLocalOnlyActionBusy] = useState(false)

  // Auth & bootstrap
  const bootstrapRef = useRef<{ token: string; isDesktopBootstrap: boolean } | null>(null)
  if (!bootstrapRef.current) {
    bootstrapRef.current = consumeDesktopBootstrapAccess()
  }
  const [token, setToken] = useState<string>(() => {
    if (bootstrapRef.current?.token) return bootstrapRef.current.token
    if (bootstrapRef.current?.isDesktopBootstrap) return ''
    try {
      return window.sessionStorage.getItem('wb_access') || ''
    } catch {
      return ''
    }
  })
  const authGenRef = useRef(1)
  const desktopRetired = useRef(false)
  const tokenRef = useRef(token)
  tokenRef.current = token

  const [authed, setAuthed] = useState(false)
  const [authLoading, setAuthLoading] = useState(Boolean(token || bootstrapRef.current?.isDesktopBootstrap))
  const [loginError, setLoginError] = useState('')

  // Routing
  const initialHash = useMemo(() => parseHash(window.location.hash), [])
  const [route, setRoute] = useState<RouteKind>(initialHash.route)
  const [activeMeetingId, setActiveMeetingId] = useState<string>(initialHash.meetingId)
  const [veraSessionId, setVeraSessionId] = useState<string>(initialHash.veraSessionId)
  const [settingsTab, setSettingsTab] = useState<SettingsTabKey>(initialHash.settingsTab)
  const settingsTabRef = useRef(settingsTab)
  settingsTabRef.current = settingsTab
  const [meetingTab, setMeetingTab] = useState<MeetingTabKey>(initialHash.meetingTab)
  const meetingTabRef = useRef(meetingTab)
  meetingTabRef.current = meetingTab
  const [detailTab, setDetailTab] = useState<DetailTabKey>(initialHash.detailTab)
  const [queueFilter, setQueueFilter] = useState<QueueFilterKind>('all')
  const [selectedQuestionId, setSelectedQuestionId] = useState<string | null>(initialHash.questionId)
  const [questionLocateSeq, setQuestionLocateSeq] = useState<number>(() => (initialHash.questionId ? 1 : 0))
  const handledLocateSeqRef = useRef(0)
  const selectedQuestionIdRef = useRef(selectedQuestionId)
  selectedQuestionIdRef.current = selectedQuestionId
  const [recentIds, setRecentIds] = useState<string[]>([])

  // Server data
  const [home, setHome] = useState<HomeResponse | null>(null)
  const homeRef = useRef<HomeResponse | null>(null)
  homeRef.current = home
  const [homeRefreshFailed, setHomeRefreshFailed] = useState(false)
  const homeRefreshFailedRef = useRef(false)
  homeRefreshFailedRef.current = homeRefreshFailed
  const [serviceSettings, setServiceSettings] = useState<ServiceSettingsResponse | null>(null)
  const settingsRef = useRef(serviceSettings)
  settingsRef.current = serviceSettings
  const [snapshot, setSnapshot] = useState<MeetingSnapshot | null>(null)
  const snapshotRef = useRef<MeetingSnapshot | null>(null)
  const lastRawSnapshotRef = useRef<MeetingSnapshot | null>(null)
  const snapshotDeltaCursorRef = useRef<SnapshotValidator | null>(null)
  snapshotRef.current = snapshot
  const activeSnapshot = snapshot?.meeting.id === activeMeetingId ? snapshot : null
  const [snapshotFailed, setSnapshotFailed] = useState(false)
  const snapshotFailedRef = useRef(false)
  snapshotFailedRef.current = snapshotFailed
  const [serverOffsetMs, setServerOffsetMs] = useState(0)
  const serverOffsetInitRef = useRef(false)
  const serverOffsetMsRef = useRef(0)
  const [lastSyncLabel, setLastSyncLabel] = useState('已连接')
  const lastSyncLabelRef = useRef('已连接')
  lastSyncLabelRef.current = lastSyncLabel
  const [storageRefreshSeq, setStorageRefreshSeq] = useState(0)
  const activeMeetingIdRef = useRef(activeMeetingId)
  activeMeetingIdRef.current = activeMeetingId
  const routeRef = useRef(route)
  routeRef.current = route
  // Keep the pending refresh on its owning request, never on a shared boolean.
  const snapshotInFlightRef = useRef<{ queued: boolean; sharedFlag: boolean } | null>(null)
  const lastSnapshotPollAtRef = useRef(0)
  const fastRefreshTimerRef = useRef<number | null>(null)
  const bootPrefetchRef = useRef<{
    generation: number
    meetingId: string
    homeAuthorized: boolean
    releaseHome: () => void
    snapshotController: AbortController
    snapshotPromise: Promise<{
      snapshot: MeetingSnapshot
      validator: SnapshotValidator | null
      clockOffset: number | null
    }> | null
    minutesController: AbortController | null
    minutesPath: string | null
    minutesPromise: Promise<unknown> | null
    minutesConsumed: boolean
    summaryController: AbortController | null
    summaryPromise: Promise<{ content?: string; saved_content?: string; state?: string }> | null
    summaryConsumed: boolean
  } | null>(null)
  const abortBootPrefetch = useCallback(() => {
    const prev = bootPrefetchRef.current
    if (!prev) return
    bootPrefetchRef.current = null
    prev.snapshotController.abort()
    prev.minutesController?.abort()
    prev.summaryController?.abort()
    prev.releaseHome()
  }, [])
  const consumeBootPrefetchedMinutes = useCallback((path: string): Promise<unknown> | null => {
    if (displaySharedRef.current) return null
    const entry = bootPrefetchRef.current
    if (
      !entry ||
      !entry.homeAuthorized ||
      entry.minutesConsumed ||
      !entry.minutesPromise ||
      entry.minutesPath !== path ||
      entry.generation !== authGenRef.current ||
      entry.minutesController?.signal.aborted
    ) {
      return null
    }
    entry.minutesConsumed = true
    const promise = entry.minutesPromise
    entry.minutesPromise = null
    return promise
  }, [])

  // Transcript paging & follow (scoped by meetingId)
  const [olderPage, setOlderPage] = useState<TranscriptHistory | null>(null)
  const olderRequestRef = useRef(0)
  const activeOlderPage = olderPage?.meetingId === activeMeetingId ? olderPage : null
  const pendingGap = activeOlderPage?.gaps[0]
  const gapNeedsRetry = pendingGap && pendingGap.failures >= 2
  const syncStatus = gapNeedsRetry ? '历史发言未补齐'
    : pendingGap && !pendingGap.refinementOnly ? '正在补齐历史发言…' : lastSyncLabel
  const showingOlderPage = Boolean(activeOlderPage && activeOlderPage.segments.length > 0)
  const hasMoreOlder = activeOlderPage
    ? activeOlderPage.hasMore
    : Boolean(activeSnapshot?.transcript_page?.has_more)
  const [loadingOlder, setLoadingOlder] = useState(false)
  const [followLatest, setFollowLatest] = useState(true)
  const [focusedSegmentId, setFocusedSegmentId] = useState<string | null>(null)
  const [focusRequestSeq, setFocusRequestSeq] = useState(0)

  // A poll started before an action finished cannot confirm its outcome.
  // Keep pending IDs across card/meeting switches until a later snapshot wins.
  const [evidenceReady, setEvidenceReady] = useState(false)
  const detectionControls = useRef(new Map<string, { settled: boolean }>())
  const [pendingControls, setPendingControls] = useState(new Set<string>())
  const questionRefresh = useRef(new Map<string, QuestionAttempt>())
  const [pendingQuestions, setPendingQuestions] = useState(new Set<string>())
  const readingActionRef = useRef<object | null>(null)
  const evidenceReadyRef = useRef(false)
  evidenceReadyRef.current = evidenceReady
  const authGeneration = authGenRef.current
  // Never persist unsaved private edits to browser storage or another login.
  const minutesEdits = useMemo<MinutesEdits>(() => new Map(),
    [authed, authGeneration, home?.member?.id, home?.member?.role])
  useLayoutEffect(() => () => minutesEdits.clear(), [minutesEdits])
  useLayoutEffect(() => {
    if (!minutesEdits.size || !home) return
    const visible = new Set(home.meetings.map(m => '/live/v2/meetings/' + encodeURIComponent(m.id)))
    for (const key of minutesEdits.keys()) if (!visible.has(key)) minutesEdits.delete(key)
  }, [home, minutesEdits])
  // A toast may disappear behind the closing editor. Keep sanitized feedback
  // in the dossier, but never carry it across a navigation (even A → B → A).
  const feedbackSeq = useRef(0)
  const [questionFeedback, setQuestionFeedback] = useState<{
    message: string; awaiting?: QuestionAttempt
  } | null>(null)
  const clearQuestionFeedback = useCallback(() => {
    feedbackSeq.current += 1
    setQuestionFeedback(null)
  }, [])
  const cardPresent = !!activeSnapshot?.questions.some(q => q.id === selectedQuestionId && q.meeting_id === activeMeetingId)
  useLayoutEffect(clearQuestionFeedback, [clearQuestionFeedback, route, authed, authGeneration, activeMeetingId, selectedQuestionId, cardPresent])

  const denyEvidenceAccess = useCallback(() => {
    // A snapshot that began before this local read was denied cannot restore
    // access. The next authorized poll may reopen it; do not retry the action.
    snapshotInFlightRef.current = null
    readingActionRef.current = null
    evidenceReadyRef.current = false
    setEvidenceReady(false)
    searchSeqRef.current += 1
    setMeetingSearch(null)
    setMeetingSearchLoading(false)
    setSnapshotFailed(true)
  }, [])
  function canActOnQuestion(mid: string, q: QuestionRecord) {
    const snap = snapshotRef.current
    const current = selectCurrentQuestionById(snap?.questions ?? [], q.id, mid)
    return evidenceReadyRef.current && routeRef.current === 'meeting' &&
      authGenRef.current === authGeneration && activeMeetingIdRef.current === mid &&
      snap?.meeting.id === mid && ['active', 'ended'].includes(snap.meeting.state) &&
      selectedQuestionIdRef.current === q.id && q.meeting_id === mid && current?.meeting_id === mid && current.version === q.version &&
      current.generation === q.generation && current.state === q.state &&
      Number.isSafeInteger(q.version) && q.version > 0 &&
      Number.isSafeInteger(q.generation) && q.generation! > 0 &&
      !questionRefresh.current.has(JSON.stringify([mid, q.id]))
  }
  async function updateAttempt(mid: string, q: QuestionRecord, change: QuestionWrite) {
    const inMeeting = () => routeRef.current === 'meeting' && activeMeetingIdRef.current === mid &&
      authGenRef.current === authGeneration
    const inCard = () => inMeeting() && selectedQuestionIdRef.current === q.id
    if (!canActOnQuestion(mid, q)) {
      const message = '问题状态已变化，请重新打开后操作。'
      if (inCard()) notify(message)
      throw new Error(message)
    }
    clearQuestionFeedback()
    const seq = feedbackSeq.current
    const key = JSON.stringify([mid, q.id])
    const action = 'action' in change
    const priorityOnly = action && change.action === 'prioritize'
    const token = { meetingId: mid, id: q.id, settled: false,
      minVersion: q.version, minGeneration: q.generation! + 1 }
    if (!priorityOnly) {
      questionRefresh.current.set(key, token)
      setPendingQuestions(new Set(questionRefresh.current.keys()))
    }
    try {
      const receipt = await api<QuestionRecord>('/live/v2/questions/' + encodeURIComponent(q.id) + (action ? '/actions' : ''), {
        method: action ? 'POST' : 'PATCH',
        body: { expected_version: q.version, ...change },
        onAccessDenied: () => { if (inMeeting()) denyEvidenceAccess() },
      })
      if (receipt?.meeting_id === mid && receipt.id === q.id && Number.isSafeInteger(receipt.generation) &&
          Number.isSafeInteger(receipt.version)) {
        token.minVersion = Math.max(token.minVersion, receipt.version)
        token.minGeneration = Math.max(token.minGeneration, receipt.generation!)
      }
    } catch (error) {
      const rejected = confirmedQuestionRejection(error)
      if (rejected) token.minGeneration = q.generation!
      if (inCard() && seq === feedbackSeq.current) {
        const status = error instanceof ApiError ? error.status : 0
        let message = '操作结果未确认，正在核对状态，未自动重试。'
        if (rejected) {
          if (status === 409) {
            message =
              !action && change.apply_terms_to_summary && String(error.details.error || '').includes('术语更正')
                ? String(error.details.error)
                : '问题状态已变化，未提交修改，请重新打开后确认。'
          } else if (status === 403) message = '请求来源校验失败，未提交修改。'
          else if (status === 413) message = '提交内容过长，未提交修改。'
          else if (status === 400 && change.web_search_requested && !change.public_query?.trim()) {
            message = '未提交修改。必须联网查证时，请填写公开检索词。'
          } else if (status === 400 && !action && change.apply_terms_to_summary && String(error.details.error || '').trim()) {
            message = String(error.details.error)
          } else message = '请求内容或格式不符合要求，未提交修改。'
        } else if (status === 403) message = '当前权限不可用，操作结果未确认。'
        else if (status === 404) message = '问题或会议已不可用，操作结果未确认。'
        setQuestionFeedback({ message, awaiting: rejected || priorityOnly ? undefined : token })
        notify(message)
        throw new Error(message)
      }
      throw new Error('操作结果未确认。')
    } finally {
      token.settled = true
      if (inMeeting() && (priorityOnly || questionRefresh.current.get(key) === token)) {
        await loadSnapshot(mid, false)
      }
    }
    return inCard()
  }

  // Summary preview cache (scoped by meetingId + revisionKey)
  const [summaryCache, setSummaryCache] = useState<{
    meetingId: string
    revisionKey: string
    content: string
  } | null>(null)
  const [summaryError, setSummaryError] = useState<{
    meetingId: string
    revisionKey: string
    message: string
    retried: boolean
  } | null>(null)
  const summaryReqSeqRef = useRef(0)
  const summaryInFlightRef = useRef<string | null>(null)
  const [summaryLoading, setSummaryLoading] = useState(false)
  const cancelBootSummary = useCallback(() => {
    const entry = bootPrefetchRef.current
    if (!entry) return
    entry.minutesController?.abort()
    entry.minutesController = null
    entry.minutesPromise = null
    entry.minutesPath = null
    entry.summaryController?.abort()
    entry.summaryController = null
    entry.summaryPromise = null
  }, [])
  // Clicks and citation jumps may bypass hashchange. Retire the old read even
  // if the transport ignores abort and the user comes straight back.
  useLayoutEffect(() => {
    if (route === 'meeting' && meetingTab === 'summary') return
    if (summaryInFlightRef.current) {
      summaryReqSeqRef.current += 1
      summaryInFlightRef.current = null
      setSummaryLoading(false)
    }
    cancelBootSummary()
  }, [route, meetingTab, cancelBootSummary])
  const activeSummaryContent = summaryCache?.meetingId === activeMeetingId ? summaryCache.content : null
  const [filePreview, setFilePreview] = useState<FilePreview | null>(null)
  const filePreviewRef = useRef<FilePreview | null>(null)
  const activeFilePreview = filePreview?.meetingId === activeMeetingId ? filePreview : null
  const updatePreview = useCallback((next: FilePreview | null) => {
    filePreviewRef.current = next
    setFilePreview(next)
  }, [])

  // Search state (scoped by meetingId)
  const searchInputRef = useRef<HTMLInputElement | null>(null)
  const searchSeqRef = useRef(0)
  const { searchQuery, deferredSearchQuery, setSearchQuery, clearMeetingQuery } =
    useScopedSearch(route, activeMeetingId, authGeneration)
  const [meetingSearchOpen, setMeetingSearchOpen] = useState(false)
  const [fullSearchOpen, setFullSearchOpen] = useState(false)
  const [searchFilter, setSearchFilter] = useState<SearchFilterKind>('all')
  const [meetingSearch, setMeetingSearch] = useState<{
    meetingId: string
    query: string
    authGeneration: number
    result: MeetingSearchResult
  } | null>(null)
  const [meetingSearchLoading, setMeetingSearchLoading] = useState(false)

  // A new meeting or login must open its own content, even if the previous
  // session expired with the full results pane covering the transcript.
  useLayoutEffect(() => {
    setFullSearchOpen(false)
    setMeetingSearchOpen(false)
    setSearchFilter('all')
  }, [activeMeetingId, route, authGeneration])

  // Dialog states
  const [newMeetingOpen, setNewMeetingOpen] = useState(false)
  const [preparation, setPreparation] = useState<Entry | null>(null)
  const [handoff, setHandoff] = useState<{mode:Mode; key:string; checks?:PreparedChecks} | null>(null)
  const firstTranscript = useRef<string | null>(null)
  const [meetingCreated, setMeetingCreated] = useState(false)
  const newMeetingAttempt = useRef<{
    creating?: boolean
    meeting?: MeetingRecord
    title?: string
    speakerReceipt?: string
    grant?: { signature: string; revision: number; input: number }
  }>({})
  const liveStartGeneration = useRef(0)
  const newMeetingGeneration = liveStartGeneration.current
  const [speechInputs, setSpeechInputs] = useState({ live: 0, file: 0 })
  const speechInputsRef = useRef(speechInputs)
  const renewedGrants = useRef({ live: new Set<string>(), file: new Set<string>() })
  const confirmedNewSource = useRef<{ meetingId: string; source: AudioSourceKind } | null>(null)
  const lastLiveStart = useRef<NativeState | null>(null)
  const [importSession, setImportSession] = useState<ImportSession | null>(null)
  const importAttemptRef = useRef<{
    session: ImportSession
    creating?: boolean
    created?: MeetingRecord
    confirmedTitle?: string
  } | null>(null)
  const dispatchedImportRef = useRef<DispatchedImport | null>(null)
  const bindImportTarget = importSession?.target?.kind === 'bind' ? importSession.target : null
  const retranscribeTarget = importSession?.target?.kind === 'retranscribe' ? importSession.target : null
  const [speechConsentState, setSpeechConsentState] = useState<{
    open: boolean
    scope: SpeechUploadScope | null
    pendingAction: (() => Promise<void>) | null
    resumeRequestId?: string
  }>({ open: false, scope: null, pendingAction: null })
  const [permissionTarget, setPermissionTarget] = useState<string | null>(null)
  const [endDialogOpen, setEndDialogOpen] = useState(false)
  const [directStartBusy, setDirectStartBusy] = useState(false)
  const directStartBusyRef = useRef(false)
  const directEndBusyRef = useRef(false)
  const endPreemptAutoJumpRef = useRef(false)
  const sampleEndPreemptFocusOrSelection = () => {
    const hasSel =
      typeof window !== 'undefined' && Boolean(window.getSelection?.()?.toString().trim())
    const activeEl =
      typeof document !== 'undefined' ? (document.activeElement as HTMLElement | null) : null
    const isEditing = Boolean(
      activeEl &&
        (activeEl.tagName === 'TEXTAREA' ||
          activeEl.tagName === 'INPUT' ||
          activeEl.isContentEditable),
    )
    return hasSel || isEditing
  }
  const [switchPendingId, setSwitchPendingId] = useState<string | null>(null)
  const [switchPendingVaultSource, setSwitchPendingVaultSource] = useState<{
    meetingId: string
    meetingTab: MeetingTabKey
    segmentId?: string
    expectedRevision?: number
  } | null>(null)
  const [renameTarget, setRenameTarget] = useState<MeetingRecord | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<MeetingRecord | null>(null)
  const [meetingInfoOpen, setMeetingInfoOpen] = useState(false)
  const [activityOpen, setActivityOpen] = useState(false)
  const [summaryRevState, setSummaryRevState] = useState<{
    open: boolean
    meetingId: string
    anchor?: string
  }>({ open: false, meetingId: '' })
  const [sourceDialogState, setSourceDialogState] = useState<{
    open: boolean
    meetingId: string
    segmentId: string
    expectedRevision?: number
  }>({ open: false, meetingId: '', segmentId: '' })
  const [questionDialogState, setQuestionDialogState] = useState<{
    open: boolean
    meetingId: string
    prefill: string
    editing: QuestionRecord | null
    auditPromoteContext?: AuditPromoteContext | null
  }>({ open: false, meetingId: '', prefill: '', editing: null, auditPromoteContext: null })
  const [summarySubTab, setSummarySubTab] = useState<'summary' | 'claim_audit'>('summary')
  const [returnToClaimAudit, setReturnToClaimAudit] = useState(false)
  const [claimAuditDoc, setClaimAuditDoc] = useState<ClaimAuditDocument | null>(null)
  const [claimAuditLoading, setClaimAuditLoading] = useState(false)
  const [claimAuditError, setClaimAuditError] = useState<string | null>(null)
  const [claimAuditRetryNonce, setClaimAuditRetryNonce] = useState(0)
  const claimAuditReqSeqRef = useRef(0)
  const forceFreshClaimAuditRef = useRef(false)
  const [publicQueryTarget, setPublicQueryTarget] = useState<QuestionRecord | null>(null)
  const [memoryFeedbackTarget, setMemoryFeedbackTarget] = useState<{
    meetingId: string
    surface: 'summary' | 'answer'
    sessionId?: string
    turnId?: string
    sourceMeetingId?: string
  } | null>(null)

  const notify = useCallback((message: string, neutralSharedMessage?: string) => {
    if (displaySharedRef.current) {
      toast(neutralSharedMessage || '操作已完成（共享展示中已隐藏详情）')
      return
    }
    toast(message)
  }, [])

  const handleSelectAudioSource = useCallback((src: AudioSourceKind) => {
    postNative({ action: 'setAudioSource', audioSource: src })
  }, [])

  const api = useMemo(
    () =>
      createApiClient({
        getToken: () => tokenRef.current,
        isSessionRetired: () => desktopRetired.current,
        getAuthGeneration: () => authGenRef.current,
        onUnauthorized: (gen) => {
          if (gen !== authGenRef.current) return
          // A desktop credential can only be bootstrapped by a new document.
          // Retire this generation before notifying the host or awaiting React.
          authGenRef.current += 1
          tokenRef.current = ''
          abortBootPrefetch()
          clearApiEtagCache()
          denyEvidenceAccess()
          setAuthed(false)
          setToken('')
          setHome(null)
          setServiceSettings(null)
          serverOffsetInitRef.current = false
          serverOffsetMsRef.current = 0
          setServerOffsetMs(0)
          if (bootstrapRef.current?.isDesktopBootstrap) {
            desktopRetired.current = true
            bootstrapRef.current.token = ''
            postNative({ action: 'workbenchConnectionFailed' })
            return
          }
          try {
            window.sessionStorage.removeItem('wb_access')
          } catch {
            // ignore
          }
          setLoginError('访问码无效或已过期，请重新输入。')
        },
      }),
    [],
  )

  const fetchArtifact = useCallback(
    (id: string, signal?: AbortSignal) =>
      api<{ content?: string; state?: string; path?: string }>(
        `/live/v2/artifacts/${encodeURIComponent(id)}`,
        signal ? { signal } : undefined,
      ),
    [api],
  )

  // Native state hook (including PR #43 zsjh-meeting-dirty & zsjh-speech-settings-changed)
  const scheduleFastRefreshRef = useRef<(delayMs?: number) => void>(() => {})
  const reloadAllSettingsRef = useRef<() => void>(() => {})
  const lastNativeErrorSigRef = useRef('')
  const lastCaptureFinishSigRef = useRef('')
  const pendingResumeRef = useRef<{
    requestId: string; meetingId: string; importId?: string; digest: string
    authGeneration: number; timer?: number
  } | null>(null)
  const cancelPendingResume = useCallback(() => {
    const pending = pendingResumeRef.current
    if (!pending) return
    pendingResumeRef.current = null
    window.clearTimeout(pending.timer)
    postNative({ action: 'discardAudioSelection', requestId: pending.requestId })
  }, [])

  const invalidateSpeechInput = useCallback((kind: 'live' | 'file', source?: AudioSourceKind) => {
    const previous = speechInputsRef.current
    speechInputsRef.current = { ...previous, [kind]: previous[kind] + 1 }
    setSpeechInputs(speechInputsRef.current)
    renewedGrants.current[kind].clear()
    if (kind === 'live') {
      // Selecting a different source while creating a meeting was part of
      // the grant just confirmed. Its native echo is valid for that meeting.
      const confirmed = confirmedNewSource.current
      if (confirmed && source === confirmed.source) renewedGrants.current.live.add(confirmed.meetingId)
      confirmedNewSource.current = null
    } else {
      cancelPendingResume()
    }
    setSpeechConsentState(state => state.open && state.scope?.kind === kind
      ? { ...state, open: false, pendingAction: null } : state)
  }, [cancelPendingResume])

  const { nativeState } = useNativeState({
    onVaultRoute: (mid, sid, rev) => {
      if (!nativeAvailable || !isOwner) return
      const targetTab: MeetingTabKey = sid ? 'transcript' : 'summary'
      setSwitchPendingVaultSource(null)
      navigateTo('meeting', mid, { meetingTab: targetTab })
      if (routeRef.current === 'meeting' && activeMeetingIdRef.current === mid) {
        if (sid) {
          setSourceDialogState({ open: true, meetingId: mid, segmentId: sid, expectedRevision: rev })
        }
      } else if (
        shouldPromptSwitchMeeting({
          nextRoute: 'meeting',
          targetMeetingId: mid,
          nativeState: nativeStateRef.current,
          meetings: homeMeetingsRef.current,
        })
      ) {
        setSwitchPendingVaultSource({
          meetingId: mid,
          meetingTab: targetTab,
          segmentId: sid,
          expectedRevision: rev,
        })
      }
    },
    onShowRecording: (mid) => {
      navigateTo('meeting', mid)
    },
    onStorageChanged: () => {
      setStorageRefreshSeq((n) => n + 1)
    },
    onMeetingDirty: (targetMid) => {
      if (
        !document.hidden &&
        routeRef.current === 'meeting' &&
        activeMeetingIdRef.current &&
        (!targetMid || targetMid === activeMeetingIdRef.current)
      ) {
        scheduleFastRefreshRef.current(55)
      }
    },
    onSpeechSettingsChanged: () => {
      invalidateSpeechInput('live')
      invalidateSpeechInput('file')
      reloadAllSettingsRef.current()
    },
    onSpeechInputChange: invalidateSpeechInput,
  })

  const nativeStateRef = useRef<NativeState | null>(nativeState)
  nativeStateRef.current = nativeState

  // Apply theme & density synchronously before GlassLens measures colors
  useLayoutEffect(() => {
    setEffectiveTheme(applyThemeToDom(themePref))
  }, [themePref])

  useLayoutEffect(() => {
    applyDensityToDom(densityPref)
  }, [densityPref])

  // Follow OS color scheme when themePref === 'system'
  useEffect(() => {
    if (themePref !== 'system' || typeof window.matchMedia !== 'function') return
    const mq = window.matchMedia('(prefers-color-scheme: dark)')
    const listener = () => setEffectiveTheme(applyThemeToDom('system'))
    mq.addEventListener?.('change', listener)
    return () => mq.removeEventListener?.('change', listener)
  }, [themePref])

  // Sync preferences when native pushes updates
  useEffect(() => {
    if (!nativeState) return
    if (nativeState.themePreference && nativeState.themePreference !== themePref) {
      setThemePref(nativeState.themePreference)
      setEffectiveTheme(applyThemeToDom(nativeState.themePreference))
    }
    if (nativeState.layoutPreference && nativeState.layoutPreference !== layoutPref) {
      setLayoutPref(nativeState.layoutPreference)
    }
    if (nativeState.densityPreference && nativeState.densityPreference !== densityPref) {
      setDensityPref(nativeState.densityPreference)
      applyDensityToDom(nativeState.densityPreference)
    }
  }, [nativeState?.themePreference, nativeState?.layoutPreference, nativeState?.densityPreference])

  // Hash navigation helper
  const homeMeetingsRef = useRef<MeetingRecord[]>([])
  homeMeetingsRef.current = home?.meetings ?? []

  // Two history events may leave and re-enter the same meeting before React
  // renders. Retire the old request on the first departure, including late 401s.
  const leaveMeetingSearch = useCallback((nextRoute: RouteKind, nextId?: string) => {
    if (routeRef.current !== 'meeting' ||
        (nextRoute === 'meeting' && nextId === activeMeetingIdRef.current)) return
    searchSeqRef.current += 1
    clearMeetingQuery()
    setSearchFilter('all')
    setMeetingSearch(null)
    setMeetingSearchLoading(false)
  }, [clearMeetingQuery])

  const navigateTo = useCallback(
    (
      nextRoute: RouteKind,
      idOrSub?: string,
      opts?: {
        skipSwitchCheck?: boolean
        questionId?: string | null
        meetingTab?: MeetingTabKey
        detailTab?: DetailTabKey
        preserveScrollFocus?: boolean
      },
    ) => {
      if (
        idOrSub &&
        shouldPromptSwitchMeeting({
          nextRoute,
          targetMeetingId: idOrSub,
          skipSwitchCheck: opts?.skipSwitchCheck,
          nativeState: nativeStateRef.current,
          meetings: homeMeetingsRef.current,
        })
      ) {
        setSwitchPendingVaultSource(null)
        setSwitchPendingId(idOrSub)
        return
      }
      leaveMeetingSearch(nextRoute, idOrSub)
      setFullSearchOpen(false)
      setMeetingSearchOpen(false)
      if (
        bootPrefetchRef.current &&
        (nextRoute !== 'meeting' || !idOrSub || idOrSub !== bootPrefetchRef.current.meetingId)
      ) {
        abortBootPrefetch()
      }
      routeRef.current = nextRoute
      setRoute(nextRoute)
      if (nextRoute === 'meeting' && idOrSub) {
        const isSwitchingMeeting = idOrSub !== activeMeetingIdRef.current
        activeMeetingIdRef.current = idOrSub
        setActiveMeetingId(idOrSub)
        const nextTab = opts?.meetingTab ?? 'transcript'
        const nextDetailTab = opts?.detailTab ?? 'answer'
        const nextQuestionId = opts?.questionId ?? null
        meetingTabRef.current = nextTab
        if (nextTab !== 'summary') cancelBootSummary()
        setMeetingTab(nextTab)
        setDetailTab(nextDetailTab)
        setSelectedQuestionId(nextQuestionId)
        if (nextQuestionId) {
          setQuestionLocateSeq((n) => n + 1)
        }
        if (isSwitchingMeeting) {
          summaryReqSeqRef.current += 1
          summaryInFlightRef.current = null
          olderRequestRef.current += 1
          setSummaryLoading(false)
          setSummaryError(null)
          setOlderPage(null)
          setLoadingOlder(false)
          setMeetingSearch(null)
          setMeetingSearchLoading(false)
          setSummaryCache((prev) => (prev?.meetingId === idOrSub ? prev : null))
        }
        if (!opts?.preserveScrollFocus) {
          setFollowLatest(true)
          setFocusedSegmentId(null)
        }
        setRecentIds((prev) => [idOrSub, ...prev.filter((x) => x !== idOrSub)].slice(0, 8))
        const targetHash = buildMeetingHash(idOrSub, {
          meetingTab: nextTab,
          detailTab: nextDetailTab,
          questionId: nextQuestionId,
        })
        if (window.location.hash !== targetHash) {
          window.location.hash = targetHash
        }
      } else if (nextRoute === 'settings') {
        const sub = (idOrSub as SettingsTabKey) || settingsTabRef.current || 'start'
        setSettingsTab(sub)
        const targetHash = `#settings/${sub}`
        if (window.location.hash !== targetHash) {
          window.location.hash = targetHash
        }
      } else if (nextRoute === 'vera') {
        if (idOrSub) setVeraSessionId(idOrSub)
        const targetHash = idOrSub ? `#vera/${encodeURIComponent(idOrSub)}` : '#vera'
        if (window.location.hash !== targetHash) {
          window.location.hash = targetHash
        }
      } else {
        const targetHash = `#${nextRoute}`
        if (window.location.hash !== targetHash) {
          window.location.hash = targetHash
        }
      }
    },
    [leaveMeetingSearch],
  )

  /**
   * Synchronously commits React meeting selection to `#meeting-select` before calling
   * `postNative`, eliminating the WKWebView `evaluateJavaScript` vs. React async render race.
   */
  const commitMeetingSelection = useCallback(
    (targetMeetingId: string) => {
      if (!targetMeetingId) return
      flushSync(() => {
        navigateTo('meeting', targetMeetingId, { skipSwitchCheck: true })
      })
      activeMeetingIdRef.current = targetMeetingId
      routeRef.current = 'meeting'
      const selectEl = document.getElementById('meeting-select') as HTMLSelectElement | null
      if (selectEl && selectEl.value !== targetMeetingId) {
        selectEl.value = targetMeetingId
      }
    },
    [navigateTo],
  )

  /**
   * Stops active native live capture or file import bound to `targetMeetingId` and waits
   * for DesktopHost to release `meetingId` before mutating meeting lifecycle (`end` / `DELETE`).
   */
  const stopNativeCaptureAndWait = useCallback(
    async (targetMeetingId: string, endEpoch?: string) => {
      if (!nativeAvailable || !targetMeetingId) return
      const current = nativeStateRef.current
      if (
        !current ||
        current.meetingId !== targetMeetingId ||
        (current.captureState === 'error' && !endEpoch) ||
        !['listening', 'starting', 'importing', 'stopping', 'error'].includes(current.captureState || '')
      ) {
        return
      }
      await new Promise<void>((resolve, reject) => {
        let settled = false
        const finish = (error?: Error) => {
          if (settled) return
          settled = true
          window.removeEventListener('zsjh-native-state', onNativeUpdate)
          window.clearTimeout(timer)
          if (error) reject(error)
          else resolve()
        }
        const onNativeUpdate = (ev: Event) => {
          const detail = (ev as CustomEvent<NativeState | undefined>).detail
          if (!detail) return
          if (endEpoch && detail.meetingId === targetMeetingId && detail.captureEpoch === endEpoch &&
              detail.captureState === 'error') {
            finish(new Error(detail.status || '录音交接失败，请重试保存。'))
            return
          }
          if (
            detail.meetingId !== targetMeetingId ||
            detail.captureState === 'stopped' ||
            detail.captureState === 'idle' ||
            (detail.captureState === 'error' && detail.inputKind === 'audio_file')
          ) {
            finish()
          }
        }
        const timer = window.setTimeout(() => finish(endEpoch
          ? new Error('正在确认收听已停止，会议状态会自动更新。') : undefined), 12000)
        window.addEventListener('zsjh-native-state', onNativeUpdate)
        if (endEpoch) {
          postNative({ action: 'endCapture', meetingId: targetMeetingId, requestId: endEpoch })
        } else if (current.captureState !== 'stopping') {
          if (activeMeetingIdRef.current === targetMeetingId) {
            commitMeetingSelection(targetMeetingId)
          }
          postNative({ action: 'stopCapture', meetingId: targetMeetingId })
        }
      })
    },
    [nativeAvailable, commitMeetingSelection],
  )

  useEffect(() => {
    const applyParsedRoute = () => {
      const parsed = parseHash(window.location.hash)
      leaveMeetingSearch(parsed.route, parsed.meetingId)
      if (
        bootPrefetchRef.current &&
        (parsed.route !== 'meeting' || parsed.meetingId !== bootPrefetchRef.current.meetingId)
      ) {
        abortBootPrefetch()
      }
      routeRef.current = parsed.route
      setRoute(parsed.route)
      if (parsed.veraSessionId) setVeraSessionId(parsed.veraSessionId)
      if (parsed.route === 'settings') setSettingsTab(parsed.settingsTab)
      if (parsed.route === 'meeting') {
        meetingTabRef.current = parsed.meetingTab
        // Two hash changes can be batched into one render. Abort on the first departure.
        if (parsed.meetingTab !== 'summary') cancelBootSummary()
        setMeetingTab(parsed.meetingTab)
        setDetailTab(parsed.detailTab)
        setSelectedQuestionId(parsed.questionId)
        if (parsed.questionId) {
          setQuestionLocateSeq((n) => n + 1)
        }
        if (parsed.meetingId && parsed.meetingId !== activeMeetingIdRef.current) {
          activeMeetingIdRef.current = parsed.meetingId
          setActiveMeetingId(parsed.meetingId)
          summaryReqSeqRef.current += 1
          summaryInFlightRef.current = null
          olderRequestRef.current += 1
          setSummaryLoading(false)
          setSummaryError(null)
          setFollowLatest(true)
          setFocusedSegmentId(null)
          setOlderPage(null)
          setLoadingOlder(false)
          setMeetingSearch(null)
          setMeetingSearchLoading(false)
          setSummaryCache((prev) => (prev?.meetingId === parsed.meetingId ? prev : null))
          setFullSearchOpen(false)
          setMeetingSearchOpen(false)
          setRecentIds((prev) => [parsed.meetingId, ...prev.filter((x) => x !== parsed.meetingId)].slice(0, 8))
        }
      } else {
        setFullSearchOpen(false)
        setMeetingSearchOpen(false)
      }
    }
    window.addEventListener('hashchange', applyParsedRoute)
    window.addEventListener('popstate', applyParsedRoute)
    return () => {
      window.removeEventListener('hashchange', applyParsedRoute)
      window.removeEventListener('popstate', applyParsedRoute)
    }
  }, [leaveMeetingSearch])

  // Keyboard shortcut: ⌘K / Ctrl+K -> focus search
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        searchInputRef.current?.focus()
        searchInputRef.current?.select()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [])

  const syncServerClock = useCallback((seconds: number) => {
    if (!Number.isFinite(seconds)) return
    const nextOffset = Date.now() - seconds * 1000
    if (!serverOffsetInitRef.current || Math.abs(nextOffset - serverOffsetMsRef.current) > 500) {
      serverOffsetInitRef.current = true
      serverOffsetMsRef.current = nextOffset
      setServerOffsetMs(nextOffset)
    }
  }, [])

  const homeLoadSequence = useRef(0)
  const dropDeletedMeetingView = useCallback((mid: string, state?: 'deleting' | 'delete_failed') => {
    // Retire data fetched before the deletion fence, even when cleanup failed.
    homeLoadSequence.current += 1
    if (bootPrefetchRef.current?.meetingId === mid) abortBootPrefetch()
    clearApiEtagCache()
    setHome((current) => {
      if (!current) return current
      const deletionStatus = (current.deletion_status ?? []).filter((m) => m.id !== mid)
      if (state && current.member.role === 'owner') {
        const prior = current.meetings.find((m) => m.id === mid)
          ?? current.deletion_status?.find((m) => m.id === mid)
        deletionStatus.push({ id: mid, state, created_at: prior?.created_at,
          title: state === 'deleting' ? '会议正在删除' : '会议删除未完成' })
      }
      return {
        ...current,
        meetings: current.meetings.filter((m) => m.id !== mid),
        materials: current.materials.filter((material) => material.meeting_id !== mid),
        deletion_status: deletionStatus,
      }
    })
    setRecentIds((ids) => ids.filter((id) => id !== mid))
    setSummaryCache((cached) => cached?.meetingId === mid ? null : cached)
    setSummaryRevState((view) => view.meetingId === mid ? { open: false, meetingId: '' } : view)
    setSourceDialogState((view) => view.meetingId === mid ? { open: false, meetingId: '', segmentId: '' } : view)
    setQuestionDialogState((view) => view.meetingId === mid
      ? { open: false, meetingId: '', prefill: '', editing: null, auditPromoteContext: null } : view)
    setClaimAuditDoc((doc) => doc?.meeting_id === mid ? null : doc)
    setClaimAuditError(null)
    setClaimAuditLoading(false)
    setSummarySubTab('summary')
    setReturnToClaimAudit(false)
    claimAuditReqSeqRef.current += 1
    setMemoryFeedbackTarget((view) => view?.meetingId === mid || view?.sourceMeetingId === mid ? null : view)
    setPublicQueryTarget((view) => view?.meeting_id === mid ? null : view)
    setRenameTarget((view) => view?.id === mid ? null : view)
    setPermissionTarget((target) => target === mid ? null : target)
    setSwitchPendingId((target) => target === mid ? null : target)
    if (activeMeetingIdRef.current !== mid) return
    setMeetingInfoOpen(false)
    setActivityOpen(false)
    setEndDialogOpen(false)
    snapshotInFlightRef.current = null
    snapshotRef.current = null
    lastRawSnapshotRef.current = null
    snapshotDeltaCursorRef.current = null
    evidenceReadyRef.current = false
    summaryReqSeqRef.current += 1
    summaryInFlightRef.current = null
    olderRequestRef.current += 1
    setSnapshot(null)
    setEvidenceReady(false)
    setOlderPage(null)
    setSummaryError(null)
    setSummaryLoading(false)
    setLoadingOlder(false)
    setMeetingSearch(null)
    setMeetingSearchLoading(false)
    updatePreview(null)
    activeMeetingIdRef.current = ''
    setActiveMeetingId('')
    if (routeRef.current === 'meeting') navigateTo('meetings')
  }, [navigateTo, updatePreview])

  // Data loaders
  const loadHome = useCallback(async () => {
    const seq = ++homeLoadSequence.current
    const data = await api<HomeResponse>('/live/v2/home', { onServerTime: syncServerClock })
    if (seq === homeLoadSequence.current) {
      if (homeRef.current !== data) {
        homeRef.current = data
        setHome(data)
      }
      const deleting = data.deletion_status?.find((m) => m.id === activeMeetingIdRef.current)
      if (deleting && (deleting.state === 'deleting' || deleting.state === 'delete_failed')) {
        dropDeletedMeetingView(deleting.id, deleting.state)
      }
      if (homeRefreshFailedRef.current) {
        homeRefreshFailedRef.current = false
        setHomeRefreshFailed(false)
      }
    }
    return data
  }, [api, syncServerClock, dropDeletedMeetingView])

  const loadSettings = useCallback(async () => {
    const generation = authGenRef.current
    const data = await api<ServiceSettingsResponse>('/live/v2/settings')
    if (generation === authGenRef.current) setServiceSettings(old => old && old.revision > data.revision ? old : data)
    return data
  }, [api])

  // Keep the head stable across snapshot polls. Later gaps and manual history
  // pages must not cancel an in-flight request or overwrite its cursor.
  useEffect(() => {
    if (!pendingGap || gapNeedsRetry || !authed || route !== 'meeting') return
    const controller = new AbortController()
    const { after, before } = pendingGap
    const fillGap = async () => {
      const requestedAt = snapshotRef.current
      try {
        const page = await api<TranscriptPageResponse>(
          `/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/segments?before=${before}&after=${after}`,
          { signal: controller.signal },
        )
        if (controller.signal.aborted) return
        const next = page.has_more ? page.next_before : null
        if (page.has_more && (!next || next <= after || next >= before)) {
          throw new Error('补取发言的分页位置无效')
        }
        const current = snapshotRef.current
        if (!current || current.meeting.id !== activeMeetingId) return
        const retracted = new Set(current.transcript_page?.retracted_ids ?? [])
        setOlderPage((history) => {
          if (!history || history.gaps[0] !== pendingGap) return history
          if (pendingGap.refinementOnly) return applyRefinementCheck(history, page, current)
          const gaps = history.gaps.slice(1)
          if (next) gaps.unshift({ after, before: next, failures: 0 })
          const filled = { ...history, gaps, segments: mergeDeduplicatedSegments(history.segments, page.segments, retracted) }
          return requestedAt !== current && page.segments.some(isRefining)
            ? queueRefinementChecks(filled, new Set(current.segments.map(segmentKey)))
            : filled
        })
      } catch {
        if (controller.signal.aborted) return
        setOlderPage((history) => {
          if (!history || history.gaps[0] !== pendingGap) return history
          const retry = { ...pendingGap, failures: pendingGap.failures + 1 }
          if (retry.refinementOnly && retry.failures >= 2) {
            return { ...history, gaps: [...history.gaps.slice(1), retry] }
          }
          return { ...history, gaps: [retry, ...history.gaps.slice(1)] }
        })
      }
    }
    const timer = window.setTimeout(fillGap, pendingGap.failures ? 1000 : 0)
    return () => {
      window.clearTimeout(timer)
      controller.abort()
    }
  }, [api, activeMeetingId, authed, route, pendingGap, gapNeedsRetry])

  const retryTranscriptGap = () => {
    setOlderPage((history) => {
      if (!history || !pendingGap || history.gaps[0] !== pendingGap) return history
      return { ...history, gaps: [{ ...pendingGap, failures: 0 }, ...history.gaps.slice(1)] }
    })
  }

  const isOwnerForAudit = home?.member?.role === 'owner'
  const canRequestAuditModel = Boolean(activeSnapshot &&
    meetingModelActionAllowed(activeSnapshot.meeting, activeSnapshot.capabilities))

  // A stale dialog may never submit against a different card/session.
  useLayoutEffect(() => {
    if (questionDialogState.editing && !canActOnQuestion(questionDialogState.meetingId || '', questionDialogState.editing)) {
      setQuestionDialogState({ open: false, meetingId: '', prefill: '', editing: null, auditPromoteContext: null })
    }
    if (questionDialogState.auditPromoteContext) {
      const snapAudit = activeSnapshot?.meeting.claim_audit
      const activeDocGen = snapAudit ? (snapAudit.doc_generation ?? snapAudit.generation) : null
      const auditRunning = snapAudit?.state === 'pending' || snapAudit?.state === 'running'
      if (
        !authed ||
        !isOwnerForAudit ||
        !canRequestAuditModel ||
        !snapAudit ||
        auditRunning ||
        questionDialogState.meetingId !== activeMeetingId ||
        route !== 'meeting' ||
        activeDocGen !== questionDialogState.auditPromoteContext.generation
      ) {
        setQuestionDialogState({ open: false, meetingId: '', prefill: '', editing: null, auditPromoteContext: null })
      }
    }
    if (publicQueryTarget && !canActOnQuestion(activeMeetingId || '', publicQueryTarget)) setPublicQueryTarget(null)
  }, [
    authed,
    isOwnerForAudit,
    canRequestAuditModel,
    activeMeetingId,
    selectedQuestionId,
    route,
    evidenceReady,
    pendingQuestions,
    snapshot,
    authGeneration,
    questionDialogState.editing,
    questionDialogState.auditPromoteContext,
    questionDialogState.meetingId,
    publicQueryTarget,
  ])

  // Navigation invalidates reads even when returning to the same meeting ID.
  useLayoutEffect(() => {
    setSnapshotFailed(false)
    setEvidenceReady(false)
    if (!authed) {
      searchSeqRef.current += 1
      summaryReqSeqRef.current += 1
      summaryInFlightRef.current = null
      olderRequestRef.current += 1
      setMeetingSearch(null)
      setMeetingSearchLoading(false)
      setSummaryCache(null)
      setSummaryError(null)
      setOlderPage(null)
      setLoadingOlder(false)
      detectionControls.current.clear()
      setPendingControls(new Set())
      questionRefresh.current.clear()
      setPendingQuestions(new Set())
      snapshotRef.current = null
      lastRawSnapshotRef.current = null
      snapshotDeltaCursorRef.current = null
      setSnapshot(null)
    }
    return () => {
      snapshotInFlightRef.current = null
      if (fastRefreshTimerRef.current !== null) {
        window.clearTimeout(fastRefreshTimerRef.current)
        fastRefreshTimerRef.current = null
      }
    }
  }, [activeMeetingId, authed, route])

  useLayoutEffect(() => {
    updatePreview(null)
    return () => {
      filePreviewRef.current = null
      readingActionRef.current = null
    }
  }, [activeMeetingId, authed, route, meetingTab, fullSearchOpen, updatePreview])

  const openFilePreview = async (kind: FilePreview['kind']) => {
    if (!activeSnapshot || routeRef.current !== 'meeting' || activeMeetingIdRef.current !== activeMeetingId) return
    const existing = filePreviewRef.current
    if (existing?.kind === kind && existing.status !== 'failed') return

    // Object identity is a unique request token even on close → reopen of the same file.
    const request: FilePreview = {
      meetingId: activeMeetingId,
      authGeneration: authGenRef.current,
      kind,
      revisionKey: previewRevisionKey(activeSnapshot.meeting, kind),
      status: 'loading',
      content: null,
    }
    updatePreview(request)
    const isCurrent = () =>
      filePreviewRef.current === request &&
      activeMeetingIdRef.current === request.meetingId &&
      routeRef.current === 'meeting' &&
      authGenRef.current === request.authGeneration
    try {
      const res = await api<{ content?: string; state?: string }>(
        `/live/v2/meetings/${encodeURIComponent(request.meetingId)}/files/${kind}`,
      )
      const note = res.state === 'external_edit' ? '> 此文件已在应用外修改，并非应用内保存稿。\n\n'
        : res.state === 'unavailable' ? '> 原文件不可用，以下为应用内保存稿。\n\n' : ''
      if (isCurrent()) updatePreview({ ...request, status: 'ready', content: note + (res.content ?? '') })
    } catch {
      if (isCurrent()) updatePreview({ ...request, status: 'failed' })
    }
  }

  const loadSnapshot = useCallback(
    async (mid: string, showSpinner = false) => {
      if (!mid || routeRef.current !== 'meeting' || activeMeetingIdRef.current !== mid || !authed) return
      if (snapshotInFlightRef.current) {
        // An explicit retry may join a poll that has already started; if displayShared flipped mid-flight,
        // ALWAYS queue a fresh reload so the new shared/private mode never gets dropped.
        if (snapshotInFlightRef.current.sharedFlag !== displaySharedRef.current) {
          snapshotInFlightRef.current.queued = true
        }
        if (showSpinner) setSnapshotFailed(false)
        else snapshotInFlightRef.current.queued = true
        return
      }
      const request = { queued: false, sharedFlag: displaySharedRef.current }
      const authGeneration = authGenRef.current
      const isCurrent = () =>
        snapshotInFlightRef.current === request &&
        authGeneration === authGenRef.current &&
        routeRef.current === 'meeting' &&
        activeMeetingIdRef.current === mid
      const control = detectionControls.current.get(mid)
      const settledControl = control?.settled ? control : null
      const settled = [...questionRefresh.current].filter(([, token]) => token.meetingId === mid && token.settled)
      snapshotInFlightRef.current = request
      lastSnapshotPollAtRef.current = Date.now()
      if (showSpinner) setSnapshotFailed(false)
      try {
        const baseSnapshotPath = `/live/v2/meetings/${encodeURIComponent(mid)}/snapshot`
        const readSnapshot = () => {
          // Evaluate displayShared dynamically so a fallback after discarding a non-shared boot prefetch
          // ALWAYS fetches the current ?display_shared=1 mode with isolated ETag cache key.
          const sharedFlag = displaySharedRef.current
          request.sharedFlag = sharedFlag
          const snapshotCacheKey = sharedFlag ? `${baseSnapshotPath}?display_shared=1` : baseSnapshotPath
          const prevSnapBeforeReq = snapshotRef.current
          const held = snapshotDeltaCursorRef.current
          const validator = prevSnapBeforeReq?.meeting.id === mid && held?.meetingId === mid ? held : null
          const sharedQuery = sharedFlag ? 'display_shared=1' : ''
          const requestPath = !showSpinner && validator?.cursor
            ? `${baseSnapshotPath}?delta=1&${formatDeltaCursorQuery(validator.cursor)}${sharedQuery ? `&${sharedQuery}` : ''}`
            : sharedQuery
              ? `${baseSnapshotPath}?${sharedQuery}`
              : baseSnapshotPath
          return api<MeetingSnapshot>(requestPath, {
            isCurrent,
            onServerTime: syncServerClock,
            snapshotPoll: !showSpinner && prevSnapBeforeReq?.meeting.id === mid,
            etagCacheKey: snapshotCacheKey,
            // A 304 cannot restore a lost cursor. Ask for a fresh baseline once
            // after a failed poll, while retaining 304s on older full-only servers.
            etag: validator?.etag ?? null,
            transformForCache: (raw, prevCached, headers) => {
              const baseline =
                (snapshotRef.current?.meeting.id === mid ? snapshotRef.current : null) ??
                ((prevCached as MeetingSnapshot | null)?.meeting?.id === mid
                  ? (prevCached as MeetingSnapshot)
                  : null)
              const response = readSnapshotResponse(mid, baseline, raw, headers)
              snapshotDeltaCursorRef.current = response.validator
              return response.snapshot
            },
          })
        }
        const prefetch = bootPrefetchRef.current
        let data: MeetingSnapshot
        if (
          showSpinner && !displaySharedRef.current && prefetch?.homeAuthorized && prefetch.snapshotPromise &&
          prefetch.generation === authGeneration && prefetch.meetingId === mid &&
          !prefetch.snapshotController.signal.aborted
        ) {
          const pending = prefetch.snapshotPromise
          prefetch.snapshotPromise = null
          try {
            const result = await pending
            if (!isCurrent()) return
            if (displaySharedRef.current || prefetch.snapshotController.signal.aborted) {
              throw new DOMException('预取已取消', 'AbortError')
            }
            data = result.snapshot
            snapshotDeltaCursorRef.current = result.validator
            if (result.clockOffset !== null) syncServerClock((Date.now() - result.clockOffset) / 1000)
          } catch (error) {
            const cancelled = (error instanceof Error || error instanceof DOMException) && error.name === 'AbortError'
            if (!isCurrent() || (!cancelled && !(error instanceof ApiError && error.status === 401))) throw error
            data = await readSnapshot()
          }
        } else {
          data = await readSnapshot()
        }
        if (!isCurrent()) return
        if (request.sharedFlag !== displaySharedRef.current) {
          // Display privacy flipped while this response was in flight; discard stale view & reload!
          request.queued = true
          return
        }
        if (data.meeting.id !== mid) throw new Error('会议不匹配')
        const preview = filePreviewRef.current
        if (preview && preview.revisionKey !== previewRevisionKey(data.meeting, preview.kind)) {
          updatePreview(null)
        }
        if (snapshotFailedRef.current) {
          snapshotFailedRef.current = false
          setSnapshotFailed(false)
        }
        const prevSnap = snapshotRef.current
        const snapshotChanged = lastRawSnapshotRef.current !== data && prevSnap !== data
        if (snapshotChanged) {
          lastRawSnapshotRef.current = data
          const reconciled = reconcileSnapshotForPoll(prevSnap, data)
          snapshotRef.current = reconciled
          setSnapshot(reconciled)
        }
        if (!evidenceReadyRef.current) {
          evidenceReadyRef.current = true
          setEvidenceReady(true)
        }
        if (settledControl && detectionControls.current.get(mid) === settledControl) {
          detectionControls.current.delete(mid)
          setPendingControls(new Set(detectionControls.current.keys()))
        }
        if (settled.length) {
          for (const [key, token] of settled) {
            const question = selectCurrentQuestionById(data.questions, token.id, mid)
            if (questionRefresh.current.get(key) === token && question && question.meeting_id === mid &&
                Number.isSafeInteger(question.version) && question.version >= token.minVersion &&
                Number.isSafeInteger(question.generation) && question.generation! >= token.minGeneration) {
              questionRefresh.current.delete(key)
              setQuestionFeedback(feedback => feedback?.awaiting === token ? null : feedback)
            }
          }
          setPendingQuestions(new Set(questionRefresh.current.keys()))
        }
        if (prevSnap && snapshotChanged && prevSnap.meeting.id === mid) {
          const currentSnap = snapshotRef.current ?? data
          setOlderPage((history) => history?.meetingId === mid
            ? advanceTranscriptWindow(history, prevSnap, currentSnap)
            : history,
          )
        }
        const nextSyncLabel = `已同步 · ${formatTime(Date.now(), false)}`
        if (lastSyncLabelRef.current !== nextSyncLabel) {
          lastSyncLabelRef.current = nextSyncLabel
          setLastSyncLabel(nextSyncLabel)
        }
      } catch (error) {
        if (isCurrent()) {
          snapshotDeltaCursorRef.current = null
          if (error instanceof ApiError && error.details.code === 'meeting_deletion_fenced') {
            dropDeletedMeetingView(mid, error.details.deletion_state === 'deleting' ? 'deleting' : 'delete_failed')
            void loadHome().catch(() => setHomeRefreshFailed(true))
            return
          }
          setEvidenceReady(false)
          setSnapshotFailed(true)
          setLastSyncLabel('同步失败，正在重试…')
        }
      } finally {
        if (isCurrent()) {
          snapshotInFlightRef.current = null
          if (request.queued) scheduleFastRefreshRef.current(35)
        }
      }
    },
    [api, authed, updatePreview, syncServerClock, dropDeletedMeetingView, loadHome],
  )

  const scheduleFastSnapshotRefresh = useCallback(
    (delayMs = 55) => {
      if (document.hidden || routeRef.current !== 'meeting' || !activeMeetingIdRef.current) return
      if (snapshotInFlightRef.current) {
        snapshotInFlightRef.current.queued = true
        return
      }
      if (fastRefreshTimerRef.current !== null) return
      fastRefreshTimerRef.current = window.setTimeout(() => {
        fastRefreshTimerRef.current = null
        const target = activeMeetingIdRef.current
        if (target && routeRef.current === 'meeting') {
          void loadSnapshot(target, false)
        }
      }, delayMs)
    },
    [loadSnapshot],
  )

  scheduleFastRefreshRef.current = scheduleFastSnapshotRefresh
  reloadAllSettingsRef.current = () => {
    void loadSettings().catch(() => {
      setHomeRefreshFailed(true)
    })
    void loadHome().catch(() => {
      setHomeRefreshFailed(true)
    })
  }

  // Surface native capture/import errors once per transition, fast-refresh on finish, and complete pending cloud resumes
  useEffect(() => {
    if (!nativeState) return

    if (
      nativeState.captureState === 'listening' ||
      nativeState.captureState === 'importing' ||
      nativeState.captureState === 'starting'
    ) {
      lastNativeErrorSigRef.current = ''
    } else if (nativeState.captureState === 'error') {
      const errorMessage =
        nativeState.captureProblem || nativeState.audioFileError || nativeState.status || ''
      const errorSig = `${nativeState.captureFinishMeetingId || nativeState.meetingId || ''}:${errorMessage}`
      if (errorMessage && errorSig !== lastNativeErrorSigRef.current) {
        lastNativeErrorSigRef.current = errorSig
        notify(errorMessage)
      }
    }

    if (nativeState.captureFinish) {
      const finishSig = `${nativeState.captureFinishMeetingId || ''}:${nativeState.captureFinish}`
      if (finishSig !== lastCaptureFinishSigRef.current) {
        lastCaptureFinishSigRef.current = finishSig
        if (authed) {
          void loadHome().catch(() => {
            setHomeRefreshFailed(true)
          })
          if (
            routeRef.current === 'meeting' &&
            activeMeetingIdRef.current &&
            (!nativeState.captureFinishMeetingId ||
              nativeState.captureFinishMeetingId === activeMeetingIdRef.current)
          ) {
            scheduleFastSnapshotRefresh(25)
          }
        }
      }
    } else {
      lastCaptureFinishSigRef.current = ''
    }

    const pending = pendingResumeRef.current
    if (pending?.timer === undefined || nativeState.audioSelectionRequestId !== pending.requestId) return
    const current = snapshotRef.current?.meeting
    const job = current?.audio_import
    if (pending.authGeneration !== authGenRef.current || activeMeetingIdRef.current !== pending.meetingId ||
        current?.id !== pending.meetingId || job?.import_id !== pending.importId ||
        job?.audio_digest !== pending.digest || !['failed', 'cancelled', 'interrupted'].includes(job.state || '')) {
      cancelPendingResume()
      return
    }
    if (nativeState.audioFileError) {
      cancelPendingResume()
      notify(nativeState.audioFileError)
      return
    }
    if (!nativeState.audioFile?.id) return
    if (nativeState.audioFile.digest !== pending.digest) {
      cancelPendingResume()
      notify('归档录音与原导入文件不一致，请检查原始录音。')
      return
    }
    window.clearTimeout(pending.timer)
    pendingResumeRef.current = null
    postNative({ action: 'resumeAudioImport', meetingId: pending.meetingId, fileId: nativeState.audioFile.id })
  }, [nativeState, authed, notify, loadHome, scheduleFastSnapshotRefresh, cancelPendingResume])

  // Initial auth bootstrap (with safe auth-gated parallel deep-link boot prefetch)
  useEffect(() => {
    let cancelled = false
    const generation = authGenRef.current
    const runAuth = async () => {
      abortBootPrefetch()
      if (desktopRetired.current) return
      if (!token) {
        setAuthLoading(false)
        if (bootstrapRef.current?.isDesktopBootstrap) {
          postNative({ action: 'workbenchConnectionFailed' })
        }
        return
      }
      setAuthLoading(true)
      setLoginError('')

      let prefetchEntry: typeof bootPrefetchRef.current = null
      const prefetchMid = routeRef.current === 'meeting' ? activeMeetingIdRef.current : ''
      if (prefetchMid) {
        const prefetchTab = meetingTabRef.current
        let releaseHome!: () => void
        const waitForHome = new Promise<void>((resolve) => { releaseHome = resolve })
        const snapshotController = new AbortController()
        const isSnapshotAlive = () =>
          !cancelled &&
          !snapshotController.signal.aborted &&
          generation === authGenRef.current &&
          routeRef.current === 'meeting' &&
          activeMeetingIdRef.current === prefetchMid
        // A speculative baseline must not publish its cursor or clock until this meeting
        // is authorized and adopts it. Never pair an old 304 with a missing cursor.
        let validator: SnapshotValidator | null = null
        let clockOffset: number | null = null
        const snapshotPromise = api<MeetingSnapshot>(
          `/live/v2/meetings/${encodeURIComponent(prefetchMid)}/snapshot`,
          {
            signal: snapshotController.signal,
            isCurrent: isSnapshotAlive,
            suppressUnauthorized: true,
            waitForHome,
            etag: null,
            transformForCache: (raw, _previous, headers) => {
              const response = readSnapshotResponse(prefetchMid, null, raw, headers)
              validator = response.validator
              return response.snapshot
            },
            onServerTime: (seconds) => { clockOffset = Date.now() - seconds * 1000 },
          },
        ).then((snapshot) => ({ snapshot, validator, clockOffset }))
        void snapshotPromise.catch(() => {})

        let minutesController: AbortController | null = null
        let minutesPath: string | null = null
        let minutesPromise: Promise<unknown> | null = null
        let summaryController: AbortController | null = null
        let summaryPromise: Promise<{ content?: string; saved_content?: string; state?: string }> | null = null

        if (prefetchTab === 'summary') {
          const isLocalHost = ['127.0.0.1', 'localhost', '[::1]'].includes(window.location.hostname)
          if (isLocalHost) {
            minutesController = new AbortController()
            minutesPath = `/live/v2/meetings/${encodeURIComponent(prefetchMid)}/minutes?section=focus`
            const minCtrl = minutesController
            minutesPromise = api(minutesPath, {
              waitForHome,
              signal: minCtrl.signal,
              isCurrent: () =>
                !cancelled &&
                !minCtrl.signal.aborted &&
                generation === authGenRef.current &&
                routeRef.current === 'meeting' &&
                activeMeetingIdRef.current === prefetchMid &&
                meetingTabRef.current === 'summary',
              suppressUnauthorized: true,
            })
            void minutesPromise.catch(() => {})
          }
          summaryController = new AbortController()
          const sumCtrl = summaryController
          summaryPromise = api<{ content?: string; saved_content?: string; state?: string }>(
            `/live/v2/meetings/${encodeURIComponent(prefetchMid)}/files/summary`,
            {
              signal: sumCtrl.signal,
              waitForHome,
              isCurrent: () =>
                !cancelled &&
                !sumCtrl.signal.aborted &&
                generation === authGenRef.current &&
                routeRef.current === 'meeting' &&
                activeMeetingIdRef.current === prefetchMid &&
                meetingTabRef.current === 'summary',
              suppressUnauthorized: true,
            },
          )
          void summaryPromise.catch(() => {})
        }

        prefetchEntry = {
          generation,
          meetingId: prefetchMid,
          homeAuthorized: false,
          releaseHome,
          snapshotController,
          snapshotPromise,
          minutesController,
          minutesPath,
          minutesPromise,
          minutesConsumed: false,
          summaryController,
          summaryPromise,
          summaryConsumed: false,
        }
        bootPrefetchRef.current = prefetchEntry
      }

      try {
        const homeData = await loadHome()
        if (cancelled || generation !== authGenRef.current) {
          if (bootPrefetchRef.current === prefetchEntry) abortBootPrefetch()
          return
        }
        if (prefetchEntry && bootPrefetchRef.current === prefetchEntry) {
          const stillOnTarget =
            routeRef.current === 'meeting' && activeMeetingIdRef.current === prefetchEntry.meetingId
          if (!stillOnTarget) {
            abortBootPrefetch()
          } else {
            prefetchEntry.homeAuthorized = true
            const isHomeOwner = homeData.member?.role === 'owner'
            const homeMeeting = homeData.meetings?.find((m) => m.id === prefetchEntry!.meetingId)
            const canUseMinutes =
              isHomeOwner &&
              meetingTabRef.current === 'summary' &&
              (homeMeeting === undefined || homeMeeting.state === 'ended') &&
              (homeData.capabilities?.minutes_v2 === true ||
                (homeMeeting?.summary?.minutes_v2_revision ?? 0) > 0 ||
                (homeMeeting?.summary?.document_revision ?? 0) > 0 ||
                homeMeeting?.summary?.minutes_v2_requested === true)
            if (!canUseMinutes && prefetchEntry.minutesController) {
              prefetchEntry.minutesController.abort()
              prefetchEntry.minutesController = null
              prefetchEntry.minutesPromise = null
              prefetchEntry.minutesPath = null
            }
            if ((meetingTabRef.current !== 'summary' || (canUseMinutes && homeMeeting &&
              homeMeeting.mode !== 'demo' && hasStandaloneMinutes(homeMeeting, homeData.capabilities))) &&
              prefetchEntry.summaryController) {
              prefetchEntry.summaryController.abort()
              prefetchEntry.summaryController = null
              prefetchEntry.summaryPromise = null
            }
            prefetchEntry.releaseHome()
          }
        }
        setAuthed(true)
        if (homeData.member?.role === 'owner') {
          void loadSettings().catch(() => {
            setHomeRefreshFailed(true)
          })
        }
        if (nativeAvailable) {
          postNative({ action: 'workbenchConnected' })
        }
      } catch (err) {
        if (bootPrefetchRef.current === prefetchEntry) abortBootPrefetch()
        if (cancelled || generation !== authGenRef.current) return
        if (bootstrapRef.current?.isDesktopBootstrap) {
          postNative({ action: 'workbenchConnectionFailed' })
        } else {
          setAuthed(false)
          setLoginError(err instanceof Error ? err.message : '无法进入工作区')
        }
      } finally {
        if (!cancelled) setAuthLoading(false)
      }
    }
    void runAuth()
    return () => {
      cancelled = true
      abortBootPrefetch()
    }
  }, [token, loadHome, loadSettings, nativeAvailable, api, syncServerClock, abortBootPrefetch])

  // Home 5s polling
  useEffect(() => {
    if (!authed) return
    const timer = window.setInterval(() => {
      if (document.hidden) return
      void loadHome().catch(() => setHomeRefreshFailed(true))
    }, 5000)
    return () => window.clearInterval(timer)
  }, [authed, loadHome])

  // Snapshot initial load + adaptive 1s / 5s polling
  useEffect(() => {
    if (!authed || route !== 'meeting' || !activeMeetingId) return
    void loadSnapshot(activeMeetingId, true)
  }, [authed, route, activeMeetingId, loadSnapshot])

  const isCapturingViewedMeeting = Boolean(
    activeSnapshot &&
      nativeState?.meetingId === activeSnapshot.meeting.id &&
      isActiveCaptureState(nativeState?.captureState),
  )

  const isMeetingBusy = Boolean(
    activeSnapshot &&
      (activeSnapshot.meeting.state === 'active' ||
        activeSnapshot.meeting.merged_audio?.state === 'merging' ||
        ['pending', 'running'].includes(activeSnapshot.meeting.claim_audit?.state || '') ||
        selectCurrentQuestions(activeSnapshot.questions).some((q) => isWorkingQuestion(q.state)) ||
        isCapturingViewedMeeting),
  )

  const prevBgLiveRef = useRef<BackgroundLiveMeetingInfo | null>(null)
  const backgroundLiveMeeting = useMemo(() => {
    const next = resolveBackgroundLiveMeeting({
      meetings: home?.meetings ?? EMPTY_MEETINGS,
      nativeState,
      viewedMeetingId: activeMeetingId,
    })
    const prev = prevBgLiveRef.current
    if (
      prev &&
      next &&
      prev.id === next.id &&
      prev.title === next.title &&
      prev.captureState === next.captureState &&
      prev.elapsed === next.elapsed
    ) {
      return prev
    }
    prevBgLiveRef.current = next
    return next
  }, [home?.meetings, nativeState, activeMeetingId])

  const isRealtimeHotPipeline = Boolean(
    activeSnapshot &&
      activeSnapshot.meeting.state !== 'ended' &&
      (['pending', 'running'].includes(activeSnapshot.meeting.coordinator_state || '') ||
        activeSnapshot.segments.some(
          (s) => s.asr_state === 'pending_refinement' || s.code === 'pending_refinement',
        ) ||
        selectCurrentQuestions(activeSnapshot.questions).some((q) => ['queued', 'running'].includes(q.state)) ||
        activeSnapshot.documents.some((d) => d.state === 'pending')),
  )

  useEffect(() => {
    if (!authed || route !== 'meeting' || !activeMeetingId) return
    const ms = isRealtimeHotPipeline ? 320 : isMeetingBusy ? 1000 : 5000
    const timer = window.setInterval(() => {
      if (document.hidden) return
      if (isRealtimeHotPipeline && Date.now() - lastSnapshotPollAtRef.current < 280) return
      void loadSnapshot(activeMeetingId, false)
    }, ms)
    return () => window.clearInterval(timer)
  }, [authed, route, activeMeetingId, isMeetingBusy, isRealtimeHotPipeline, loadSnapshot])

  // Auto-load summary content when switching to summary tab or when summary revision advances
  const hasActiveSnapshot = Boolean(activeSnapshot)
  const opensDocument = !!activeSnapshot && isOwnerForAudit && !snapshotFailed &&
    activeSnapshot.meeting.state === 'ended' && activeSnapshot.meeting.mode !== 'demo' &&
    hasStandaloneMinutes(activeSnapshot.meeting, activeSnapshot.capabilities)
  const currentSummaryRevisionKey = computeSummaryRevisionKey(activeSnapshot?.meeting)
  const activeSummaryError =
    summaryError?.meetingId === activeMeetingId &&
    summaryError?.revisionKey === currentSummaryRevisionKey
      ? summaryError
      : null
  const loadSummaryMarkdown = useCallback(
    async (targetMid: string, revisionKey: string, isRetry = false) => {
      if (!targetMid) return
      const flightKey = `${targetMid}|${revisionKey}`
      if (!isRetry && summaryInFlightRef.current === flightKey) return
      summaryInFlightRef.current = flightKey
      const seq = ++summaryReqSeqRef.current
      const reqAuthGen = authGenRef.current
      setSummaryLoading(true)
      try {
        const prefetch = !isRetry ? bootPrefetchRef.current : null
        const canAdoptSummary = Boolean(
          prefetch &&
            prefetch.homeAuthorized &&
            !prefetch.summaryConsumed &&
            prefetch.summaryPromise &&
            prefetch.generation === reqAuthGen &&
            prefetch.meetingId === targetMid &&
            !prefetch.summaryController?.signal.aborted,
        )
        if (canAdoptSummary && prefetch) {
          prefetch.summaryConsumed = true
        }
        const summaryPrefetchPromise = canAdoptSummary && prefetch ? prefetch.summaryPromise : null
        if (canAdoptSummary && prefetch) {
          prefetch.summaryPromise = null
        }
        const summaryPath = `/live/v2/meetings/${encodeURIComponent(targetMid)}/files/summary`
        let res: { content?: string; saved_content?: string; state?: string }
        if (summaryPrefetchPromise) {
          try {
            res = await summaryPrefetchPromise
          } catch (prefetchErr) {
            if (
              summaryReqSeqRef.current !== seq ||
              activeMeetingIdRef.current !== targetMid ||
              authGenRef.current !== reqAuthGen
            ) {
              return
            }
            const isAbort =
              (prefetchErr instanceof DOMException || prefetchErr instanceof Error) &&
              prefetchErr.name === 'AbortError'
            if (isAbort) {
              if (meetingTabRef.current !== 'summary') return
              res = await api<{ content?: string; saved_content?: string; state?: string }>(summaryPath)
            } else if (prefetchErr instanceof ApiError && prefetchErr.status === 401) {
              res = await api<{ content?: string; saved_content?: string; state?: string }>(summaryPath)
            } else {
              throw prefetchErr
            }
          }
        } else {
          res = await api<{ content?: string; saved_content?: string; state?: string }>(summaryPath)
        }
        if (
          summaryReqSeqRef.current !== seq ||
          activeMeetingIdRef.current !== targetMid ||
          authGenRef.current !== reqAuthGen
        ) {
          return
        }
        const note = res.state === 'external_edit' ? '> 磁盘文件已另行修改，以下显示应用内保存稿。可在「会议文件」中对照。\n\n'
          : res.state === 'unavailable' ? '> 原文件不可用，以下为应用内保存稿。\n\n' : ''
        setSummaryCache({
          meetingId: targetMid,
          revisionKey,
          content: note + (res.saved_content ?? res.content ?? ''),
        })
        setSummaryError((prev) => (prev?.meetingId === targetMid ? null : prev))
      } catch (err) {
        if (
          summaryReqSeqRef.current !== seq ||
          activeMeetingIdRef.current !== targetMid ||
          authGenRef.current !== reqAuthGen
        ) {
          return
        }
        if ((err instanceof DOMException || err instanceof Error) && err.name === 'AbortError') {
          return
        }
        const curMeeting =
          snapshotRef.current?.meeting.id === targetMid ? snapshotRef.current.meeting : null
        const summaryExpected = Boolean(
          curMeeting?.base_files?.summary ||
            ['completed', 'ready', 'done'].includes(
              curMeeting?.summary?.state || curMeeting?.summary_state || '',
            ),
        )
        if (err instanceof ApiError && err.status === 404 && !summaryExpected) {
          setSummaryCache({
            meetingId: targetMid,
            revisionKey,
            content: '',
          })
          setSummaryError((prev) => (prev?.meetingId === targetMid ? null : prev))
        } else {
          setSummaryError({
            meetingId: targetMid,
            revisionKey,
            message: err instanceof Error ? err.message : '读取会议纪要失败',
            retried: isRetry,
          })
        }
      } finally {
        if (summaryReqSeqRef.current === seq) {
          summaryInFlightRef.current = null
          setSummaryLoading(false)
        }
      }
    },
    [api],
  )

  const handleRetrySummaryLoad = useCallback(() => {
    if (!activeMeetingId) return
    summaryInFlightRef.current = null
    setSummaryError(null)
    void loadSummaryMarkdown(activeMeetingId, currentSummaryRevisionKey, true)
  }, [activeMeetingId, currentSummaryRevisionKey, loadSummaryMarkdown])

  // Reset claim audit sub-view when switching meetings or leaving meeting route.
  useEffect(() => {
    setSummarySubTab('summary')
    setReturnToClaimAudit(false)
    setClaimAuditDoc(null)
    setClaimAuditError(null)
    setClaimAuditLoading(false)
    claimAuditReqSeqRef.current += 1
  }, [activeMeetingId, authGeneration, route])

  const claimAuditState = activeSnapshot?.meeting.claim_audit?.state ?? ''
  const claimAuditGeneration = activeSnapshot?.meeting.claim_audit?.generation ?? 0
  const claimAuditBasisStale = Boolean(activeSnapshot?.meeting.claim_audit?.basis_stale)
  const claimAuditUpdatedAt = activeSnapshot?.meeting.claim_audit?.updated_at ?? 0
  const transcriptRevisionEpoch = activeSnapshot?.transcript_page?.revision_epoch ?? 0

  useEffect(() => {
    if (
      !authed ||
      !isOwnerForAudit ||
      route !== 'meeting' ||
      meetingTab !== 'summary' ||
      summarySubTab !== 'claim_audit' ||
      !activeMeetingId
    ) {
      return
    }
    const controller = new AbortController()
    const seq = ++claimAuditReqSeqRef.current
    setClaimAuditLoading(true)
    setClaimAuditError(null)
    const forceFresh = forceFreshClaimAuditRef.current
    forceFreshClaimAuditRef.current = false
    void api<ClaimAuditDocument>(
      `/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/claim-audit`,
      {
        ...(forceFresh ? { fresh: true } : {}),
        signal: controller.signal,
        isCurrent: () =>
          claimAuditReqSeqRef.current === seq && activeMeetingIdRef.current === activeMeetingId,
      },
    )
      .then((doc) => {
        if (
          controller.signal.aborted ||
          claimAuditReqSeqRef.current !== seq ||
          activeMeetingIdRef.current !== activeMeetingId
        ) {
          return
        }
        setClaimAuditDoc(doc)
        setClaimAuditError(null)
      })
      .catch((err) => {
        if (
          controller.signal.aborted ||
          (err instanceof DOMException && err.name === 'AbortError') ||
          claimAuditReqSeqRef.current !== seq ||
          activeMeetingIdRef.current !== activeMeetingId
        ) {
          return
        }
        setClaimAuditError(err instanceof Error ? err.message : '读取风险审校失败')
      })
      .finally(() => {
        if (claimAuditReqSeqRef.current === seq) {
          setClaimAuditLoading(false)
        }
      })
    return () => controller.abort()
  }, [
    api,
    authed,
    isOwnerForAudit,
    authGeneration,
    route,
    meetingTab,
    summarySubTab,
    activeMeetingId,
    claimAuditState,
    claimAuditGeneration,
    claimAuditBasisStale,
    claimAuditUpdatedAt,
    transcriptRevisionEpoch,
    claimAuditRetryNonce,
  ])

  useEffect(() => {
    if (
      route !== 'meeting' ||
      meetingTab !== 'summary' ||
      !activeMeetingId ||
      opensDocument ||
      !hasActiveSnapshot
    ) {
      return
    }
    const cacheMatches =
      summaryCache?.meetingId === activeMeetingId &&
      summaryCache?.revisionKey === currentSummaryRevisionKey
    if (cacheMatches) return
    if (!activeSummaryError) {
      void loadSummaryMarkdown(activeMeetingId, currentSummaryRevisionKey, false)
      return
    }
    if (!activeSummaryError.retried) {
      const targetMid = activeMeetingId
      const targetRev = currentSummaryRevisionKey
      const timer = window.setTimeout(() => {
        void loadSummaryMarkdown(targetMid, targetRev, true)
      }, 1500)
      return () => window.clearTimeout(timer)
    }
  }, [
    route,
    meetingTab,
    activeMeetingId,
    hasActiveSnapshot,
    opensDocument,
    summaryCache,
    activeSummaryError,
    currentSummaryRevisionKey,
    loadSummaryMarkdown,
  ])

  // In-meeting search query execution with race-condition fence
  const runMeetingSearch = useCallback(
    async (q: string, segOffset = 0, qOffset = 0, append = false) => {
      const targetMid = activeMeetingId
      const query = q.trim()
      if (!authed || !targetMid || !query) {
        setMeetingSearch(null)
        return
      }
      const seq = ++searchSeqRef.current
      const generation = authGenRef.current
      const isCurrent = () => searchSeqRef.current === seq && authGenRef.current === generation &&
        routeRef.current === 'meeting' && activeMeetingIdRef.current === targetMid
      setMeetingSearchLoading(true)
      try {
        const res = await api<MeetingSearchResult>(
          `/live/v2/meetings/${encodeURIComponent(targetMid)}/search?q=${encodeURIComponent(q.trim())}&segment_offset=${segOffset}&question_offset=${qOffset}`,
          { isCurrent, onAccessDenied: denyEvidenceAccess },
        )
        if (!isCurrent()) return
        setMeetingSearch((prev) => ({
          meetingId: targetMid,
          query,
          authGeneration: generation,
          result:
            append && prev?.meetingId === targetMid && prev.query === query && prev.authGeneration === generation
              ? {
                  ...res,
                  segments: [...prev.result.segments, ...res.segments],
                  questions: [...prev.result.questions, ...res.questions],
                }
              : res,
        }))
      } catch (err) {
        if (isCurrent()) {
          notify(err instanceof Error ? err.message : '搜索本场会议失败')
        }
      } finally {
        if (searchSeqRef.current === seq) setMeetingSearchLoading(false)
      }
    },
    [api, activeMeetingId, notify, authed, denyEvidenceAccess],
  )

  // Retire in-flight requests, including append, before the debounce starts.
  useLayoutEffect(() => {
    searchSeqRef.current += 1
    setMeetingSearch(null)
    setMeetingSearchLoading(false)
  }, [route, activeMeetingId, searchQuery, authGeneration])

  useEffect(() => {
    if (!authed || route !== 'meeting' || !searchQuery.trim()) return
    // Enter can run the first page before the timer fires. Preserve any later append.
    const scheduled = searchSeqRef.current
    const t = window.setTimeout(() => {
      if (scheduled === searchSeqRef.current) void runMeetingSearch(searchQuery)
    }, 180)
    return () => window.clearTimeout(t)
  }, [authed, route, searchQuery, runMeetingSearch])

  // Handlers
  const handleManualLogin = async (code: string) => {
    authGenRef.current += 1
    abortBootPrefetch()
    clearApiEtagCache()
    try {
      window.sessionStorage.setItem('wb_access', code)
    } catch {
      // ignore
    }
    setToken(code)
  }

  const handleThemeChange = useCallback((pref: ThemePreference) => {
    setThemePref(pref)
    setEffectiveTheme(persistThemePreference(pref, nativeAvailable))
  }, [nativeAvailable])

  const effectiveThemeRef = useRef(effectiveTheme)
  effectiveThemeRef.current = effectiveTheme
  const handleToggleTheme = useCallback(() => {
    const next: ThemePreference = effectiveThemeRef.current === 'dark' ? 'light' : 'dark'
    handleThemeChange(next)
  }, [handleThemeChange])

  const handleLayoutChange = useCallback((next: LayoutPreference) => {
    setLayoutPref(next)
    persistLayoutPreference(next, nativeAvailable)
  }, [nativeAvailable])

  const handleDensityChange = useCallback((next: DensityPreference) => {
    setDensityPref(next)
    persistDensityPreference(next, nativeAvailable)
  }, [nativeAvailable])

  const handleToggleSidebarCollapsed = useCallback(() => {
    setSidebarCollapsed((v) => !v)
  }, [])

  const handleOpenNewMeeting = useCallback(() => {
    setHandoff(null)
    liveStartGeneration.current++
    newMeetingAttempt.current = {}
    setMeetingCreated(false)
    setNewMeetingOpen(true)
  }, [])

  const handleBackToMeetings = useCallback(() => {
    navigateTo('meetings')
  }, [navigateTo])

  const handleOpenUpdateSettings = useCallback(() => {
    navigateTo('settings', 'general')
  }, [navigateTo])

  const handleRetryHomeRefresh = useCallback(() => {
    void loadHome()
  }, [loadHome])

  const handleOpenMeeting = useCallback((mid: string) => {
    navigateTo('meeting', mid)
  }, [navigateTo])

  const handleOpenFirstSetup = useCallback(() => {
    navigateTo('settings', 'start')
  }, [navigateTo])

  const handleSaveDeletedOriginal = useMemo(
    () =>
      nativeAvailable
        ? (mid: string) => postNative({ action: 'saveDeletedOriginal', meetingId: mid })
        : undefined,
    [nativeAvailable],
  )

  const handleOpenMaterialInMeeting = useCallback(
    (mid: string, qid?: string) => {
      navigateTo('meeting', mid, {
        meetingTab: qid ? 'questions' : 'transcript',
        questionId: qid || null,
      })
    },
    [navigateTo],
  )

  const cancelImport = useCallback((session: ImportSession) => {
    const attempt = importAttemptRef.current
    if (attempt?.session !== session) return
    importAttemptRef.current = null
    setImportSession(null)
    discardSelection(session)
    if (attempt.created || attempt.creating) {
      notify(attempt.created
        ? '已取消导入，已创建的会议保留为待导入。'
        : '已取消导入。若会议已创建，将保留为待导入。')
    }
  }, [notify])

  const openImportDialog = useCallback((target?: ImportSession['target'], preparedSelection?: string) => {
    setHandoff(null)
    cancelPendingResume()
    const prior = importAttemptRef.current
    if (prior) cancelImport(prior.session)
    const state = nativeStateRef.current
    const previous = dispatchedImportRef.current
    const retry = target?.kind === 'bind' && previous?.meetingId === target.meetingId &&
      state?.captureFinish === 'failed' && state.captureFinishMeetingId === target.meetingId &&
      state.audioSelectionRequestId === previous.requestId &&
      state.audioFile?.id === previous.fileId && state.audioFile.digest === previous.digest
      ? previous : undefined
    if (retry) dispatchedImportRef.current = null
    const session = {
      requestId: preparedSelection ?? newAudioRequestId(), authGeneration: authGenRef.current, target, retry,
      route: routeRef.current, originMeetingId: activeMeetingIdRef.current,
    }
    importAttemptRef.current = { session }
    setImportSession(session)
    return session
  }, [cancelImport, cancelPendingResume])

  const openFreshImportDialog = useCallback(() => { openImportDialog() }, [openImportDialog])

  useLayoutEffect(() => {
    if (!authed) dispatchedImportRef.current = null
    const session = importAttemptRef.current?.session
    if (session && (!authed || session.authGeneration !== authGeneration ||
        route !== session.route || activeMeetingId !== session.originMeetingId)) {
      cancelImport(session)
    }
    const resume = pendingResumeRef.current
    if (resume && (!authed || resume.authGeneration !== authGeneration ||
        route !== 'meeting' || activeMeetingId !== resume.meetingId)) {
      cancelPendingResume()
      setSpeechConsentState(s => s.resumeRequestId === resume.requestId ? { ...s, open: false } : s)
    }
  }, [activeMeetingId, route, authed, authGeneration, cancelImport, cancelPendingResume])

  useEffect(() => () => {
    cancelPendingResume()
    const pending = importAttemptRef.current
    importAttemptRef.current = null
    if (pending) discardSelection(pending.session)
  }, [cancelPendingResume])

  const liveSpeechProvider =
    serviceSettings?.speech?.live_provider || nativeState?.speechLiveProvider || 'apple_local'
  const fileSpeechProvider =
    serviceSettings?.speech?.file_provider || nativeState?.speechFileProvider || 'apple_local'

  // The user approves the displayed service. Settings can change while a
  // meeting, permissions or an upload authorization is being persisted.
  const checkSpeechSettings = (scope: SpeechUploadScope, fixedProvider?: string) => {
    const settings = settingsRef.current
    const current = nativeStateRef.current
    const provider = fixedProvider || (scope.kind === 'live'
      ? settings?.speech?.live_provider || current?.speechLiveProvider
      : settings?.speech?.file_provider || current?.speechFileProvider)
    const latest = computeSpeechUploadScope(settings, scope.kind, scope.sources, provider)
    if (speechInputsRef.current[scope.kind] !== speechInputs[scope.kind] ||
        cloudSettingsMissing(settings, latest) || latest.signature !== scope.signature || latest.revision !== scope.revision) {
      throw new Error('语音转写设置已变化，请重新确认后再试。')
    }
  }

  async function verifyPrepared(mode: Mode) {
    if (!handoff) return
    const [current, config] = await Promise.all([
      readiness.refresh(),
      api<ServiceSettingsResponse>('/live/v2/settings', {fresh:true}),
    ])
    const state = nativeStateRef.current
    if (!current || !state?.ready || isOccupied(state) || current.storage_status !== 'unchecked' ||
        preparationKey(mode, state, config, current.output_root) !== handoff.key) {
      throw new Error('准备条件已变化，请重新检查声音、转写引擎和保存位置。')
    }
  }

  const handleStartMeeting = async (opts: {
    speakerMode?:NewSpeakerMode
    title: string
    dataScope: 'real' | 'synthetic'
    audioSource: AudioSourceKind
    modelRecipient?: string
    searchRecipient?: string
    allowSearch?: boolean
    allowResearch: boolean
    autoSummary?: boolean
    postMinutes?: PostMinutesChoice
    saveAsDefault?: boolean
    speechScope: SpeechUploadScope | null
    occurred_at?: string | null
    time_source?: 'user_confirmed' | 'import_clock' | 'session_clock' | 'unknown'
    time_trusted?: boolean
  }) => {
    const attempt: typeof newMeetingAttempt.current = newMeetingOpen ? newMeetingAttempt.current : {}
    const directStartGeneration = liveStartGeneration.current
    const expectedGeneration = newMeetingOpen ? newMeetingGeneration : directStartGeneration
    const sources = opts.audioSource === 'both' ? ['system', 'microphone'] : [opts.audioSource]
    const scope = computeSpeechUploadScope(serviceSettings, 'live', sources, liveSpeechProvider)
    const active = () => liveStartGeneration.current === expectedGeneration && authGenRef.current === authGeneration
    const isCurrent = () => {
      if (!active()) return false
      if (opts.dataScope === 'real' && nativeAvailable) checkSpeechSettings(scope)
      return true
    }
    if (opts.dataScope === 'real' && handoff) await verifyPrepared(opts.audioSource)
    if (!isCurrent()) return
    if (!attempt.meeting) {
      attempt.creating = true
      try {
        const shouldSaveDefault = opts.dataScope === 'real' && Boolean(opts.saveAsDefault)
        attempt.meeting = await api<MeetingRecord>('/live/v2/meetings', {
          method: 'POST',
          body: {
            title: opts.title,
            data_scope: opts.dataScope,
            input_kind: 'live',
            ...(opts.postMinutes ? { post_minutes: opts.postMinutes } : {}),
            ...(opts.occurred_at !== undefined ? { occurred_at: opts.occurred_at } : {}),
            ...(opts.time_source !== undefined ? { time_source: opts.time_source } : {}),
            ...(opts.time_trusted !== undefined ? { time_trusted: opts.time_trusted } : {}),
            ...(shouldSaveDefault
              ? { save_as_default: true, audio_source: opts.audioSource }
              : {}),
            permissions: {
              model_recipient: opts.modelRecipient,
              search_recipient: opts.searchRecipient,
              model: opts.allowResearch,
              search: Boolean(opts.allowSearch),
              auto_search: Boolean(opts.allowSearch),
              ...(opts.autoSummary !== undefined ? { auto_summary: opts.allowResearch && opts.autoSummary } : {}),
            },
          },
        })
      } finally {
        attempt.creating = false
      }
      if (!active()) return
      attempt.title = opts.title
      if (newMeetingOpen) setMeetingCreated(true)
      if (!isCurrent()) return
      if (opts.dataScope === 'synthetic' && nativeAvailable && isOwner &&
          home?.capabilities?.speaker_live_match_create === true && !homeRefreshFailed && opts.speakerMode) {
        attempt.speakerReceipt = await registerNewSpeakerConsent(api, attempt.meeting.id, opts.speakerMode, active)
        if (!active()) return
      }
    } else if (attempt.title !== opts.title) {
      await api(`/live/v2/meetings/${encodeURIComponent(attempt.meeting.id)}`, {
        method: 'PATCH', body: { title: opts.title },
      })
      attempt.title = opts.title
      if (!isCurrent()) return
    }
    const created = attempt.meeting
    if (opts.speechScope && (attempt.grant?.signature !== scope.signature ||
        attempt.grant.revision !== scope.revision || attempt.grant.input !== speechInputs.live)) {
      await api(`/live/v2/meetings/${encodeURIComponent(created.id)}/speech-authorization`, {
        method: 'PUT',
        body: {
          provider: opts.speechScope.provider,
          kind: 'live',
          sources: opts.speechScope.sources,
          source_revision: expectedSourceRevision(nativeState, opts.audioSource),
          revision: opts.speechScope.revision,
        },
      })
      if (!isCurrent()) return
      attempt.grant = { signature: scope.signature, revision: scope.revision, input: speechInputs.live }
    }
    await loadHome()
    if (opts.dataScope === 'real' && opts.saveAsDefault) {
      void loadSettings()
    }
    if (!isCurrent()) return
    if (newMeetingOpen) newMeetingAttempt.current = {}
    commitMeetingSelection(created.id)
    if (opts.dataScope === 'real' && nativeAvailable) {
      if (handoff) firstTranscript.current = created.id
      if (opts.speechScope) {
        renewedGrants.current.live.add(created.id)
        confirmedNewSource.current = opts.audioSource === (nativeStateRef.current?.audioSource || 'system')
          ? null : { meetingId: created.id, source: opts.audioSource }
      }
      postNative({ action: 'setAudioSource', audioSource: opts.audioSource })
      postNative({ action: 'startCapture', meetingId: created.id, audioSource: opts.audioSource, ...expectedSpeech(serviceSettings, scope) })
    }
    notify(`已创建会议「${opts.title}」${attempt.speakerReceipt ? '。' + attempt.speakerReceipt : ''}`)
  }

  const handleImportAudio = async (opts: {
    title: string
    fileId: string
    audioDigest: string
    modelRecipient?: string
    searchRecipient?: string
    allowModel: boolean
    allowSearch: boolean
    autoSummary?: boolean
    saveAsDefault?: boolean
    speechScope: SpeechUploadScope | null
    retranscribeMeetingId?: string | null
    occurred_at?: string | null
    time_source?: 'user_confirmed' | 'import_clock' | 'session_clock' | 'unknown'
    time_trusted?: boolean
  }) => {
    const attempt = importAttemptRef.current
    if (!attempt || attempt.session !== importSession) return
    const { session } = attempt
    const scope = computeSpeechUploadScope(serviceSettings, 'file', ['file'], fileSpeechProvider)
    const isCurrent = () => {
      if (attempt !== importAttemptRef.current || authGenRef.current !== session.authGeneration) return false
      if (!opts.retranscribeMeetingId) checkSpeechSettings(scope)
      const state = nativeStateRef.current
      if (!matchesSelection(session, state) || state?.audioFile?.id !== opts.fileId ||
          state.audioFile.digest !== opts.audioDigest) {
        throw new Error('音频选择已变化，请重新确认。')
      }
      if (isActiveCaptureState(state.captureState) || state.captureState === 'stopping' ||
          (!opts.retranscribeMeetingId && state.canImport === false)) {
        throw new Error('请先停止当前收听或导入，确认转写服务就绪后重试。')
      }
      return true
    }
    if (handoff) await verifyPrepared('file')
    if (!isCurrent()) return
    let targetId = opts.retranscribeMeetingId || bindImportTarget?.meetingId || attempt.created?.id
    const permissions = {
      model_recipient: opts.modelRecipient,
      search_recipient: opts.searchRecipient,
      model: opts.allowModel,
      search: opts.allowSearch,
      auto_search: opts.allowSearch,
      ...(opts.autoSummary !== undefined ? { auto_summary: opts.allowModel && opts.autoSummary } : {}),
    }
    if (!targetId) {
      attempt.creating = true
      try {
        const defaultAudioSource =
          home?.capabilities?.meeting_defaults?.audio_source ??
          serviceSettings?.meeting_defaults?.audio_source ??
          nativeState?.audioSource ??
          'both'
        attempt.created = await api<MeetingRecord>('/live/v2/meetings', {
          method: 'POST',
          body: {
            title: opts.title,
            data_scope: 'real',
            input_kind: 'audio_file',
            audio_digest: opts.audioDigest,
            ...(opts.occurred_at !== undefined ? { occurred_at: opts.occurred_at } : {}),
            ...(opts.time_source !== undefined ? { time_source: opts.time_source } : {}),
            ...(opts.time_trusted !== undefined ? { time_trusted: opts.time_trusted } : {}),
            ...(opts.saveAsDefault ? { save_as_default: true, audio_source: defaultAudioSource } : {}),
            permissions,
          },
        })
      } finally {
        attempt.creating = false
      }
      if (!isCurrent()) return
      targetId = attempt.created.id
    } else if (!opts.retranscribeMeetingId) {
      // Retry the same draft after an authorization or home refresh failure.
      const existingPerms = activeSnapshot?.meeting.id === targetId
        ? activeSnapshot.meeting.permissions
        : bindImportTarget?.permissions ?? attempt.created?.permissions
      if (existingPerms?.search && existingPerms.auto_search === false) permissions.auto_search = false
      const trimmedTitle = opts.title.trim()
      // The server validates the audio identity before changing grants. Avoid
      // renaming this meeting if the chosen file belongs to another one.
      await api(`/live/v2/meetings/${encodeURIComponent(targetId)}/permissions`, {
        method: 'POST', body: { ...permissions, audio_digest: opts.audioDigest },
      })
      if (!isCurrent()) return
      if (trimmedTitle !== (attempt.confirmedTitle ?? bindImportTarget?.title ?? attempt.created?.title)) {
        await api(`/live/v2/meetings/${encodeURIComponent(targetId)}`, {
          method: 'PATCH', body: { title: trimmedTitle },
        })
        if (!isCurrent()) return
        attempt.confirmedTitle = trimmedTitle
      }
    }
    if (opts.speechScope) {
      await api(`/live/v2/meetings/${encodeURIComponent(targetId)}/speech-authorization`, {
        method: 'PUT',
        body: {
          audio_digest: opts.audioDigest,
          provider: opts.speechScope.provider,
          kind: 'file',
          sources: ['file'],
          revision: opts.speechScope.revision,
        },
      })
      if (!isCurrent()) return
      renewedGrants.current.file.add(targetId)
    }
    if (!opts.retranscribeMeetingId) {
      await loadHome()
      if (opts.saveAsDefault) void loadSettings()
      if (!isCurrent()) return
    }
    const selectionId = nativeStateRef.current!.audioSelectionRequestId!
    // Commit the DOM before dispatch. Closing a successfully submitted dialog
    // must not discard the native file while registration is still pending.
    importAttemptRef.current = null
    setImportSession(null)
    commitMeetingSelection(targetId)
    const dispatched = postNative({
      action: opts.retranscribeMeetingId ? 'retranscribeAudioFile' : 'importAudioFile',
      meetingId: targetId,
      fileId: opts.fileId,
      ...(!opts.retranscribeMeetingId && expectedSpeech(serviceSettings, scope)),
    })
    if (dispatched && !opts.retranscribeMeetingId) {
      if (handoff) firstTranscript.current = targetId
      dispatchedImportRef.current = { meetingId: targetId, requestId: selectionId, fileId: opts.fileId, digest: opts.audioDigest }
    }
    if (opts.retranscribeMeetingId) {
      notify(dispatched ? '正在准备重新转写本场录音…' : '请在桌面端运行重新转写。')
    } else {
      notify(dispatched ? '正在准备导入音频…' : '已保存导入设置，请在桌面端选择音频开始转写。')
    }
  }

  const handleStartListening = () => {
    if (!activeMeetingId) return
    const resumeRoute = nativeState?.meetingId === activeMeetingId && nativeState.routeRequiresConsent
    const audioSource = nativeState?.audioSource || 'system'
    const sources = audioSource === 'both' ? ['system', 'microphone'] : [audioSource]
    const scope = computeSpeechUploadScope(serviceSettings, 'live', sources, liveSpeechProvider)
    if (resumeRoute && (!scope.requiresConsent ||
        (nativeState.captureProvider && nativeState.captureProvider !== scope.provider))) {
      notify('转写方式已更改。请暂停后继续收听，新设置会在下一轮生效。')
      return
    }
    if (nativeAvailable) {
      if (liveSpeechProvider === 'apple_local' && nativeState?.modelState === 'downloadable') {
        navigateTo('settings', 'audio')
        notify('请先安装 Apple 中文识别模型，完成后返回当前会议。')
        return
      }
      const qwenStatus = nativeState?.qwenModel?.status || 'unknown'
      const qwenUnsupported =
        qwenStatus === 'unsupported' || nativeState?.qwenModel?.supportedArchitecture === false
      if (liveSpeechProvider === 'qwen_local' && qwenStatus !== 'installed') {
        if (qwenStatus === 'unknown') {
          postNative({ action: 'checkQwenModel' })
          notify('正在检查 Qwen3-ASR 模型状态，请稍候再试。')
          return
        }
        navigateTo('settings', 'audio')
        notify(
          qwenUnsupported
            ? '当前设备不支持 Qwen3-ASR 本机推理，请在语音转写设置中改选其他方式。'
            : qwenStatus === 'downloading' || qwenStatus === 'verifying'
              ? 'Qwen3-ASR 模型正在安装中，可在语音转写设置查看进度。'
              : '请先在语音转写设置中下载或导入 Qwen3-ASR 模型。',
        )
        return
      }
    }
    if (cloudSettingsMissing(serviceSettings, scope)) {
      notify('无法确认云端转写设置，请检查语音转写设置后重试。')
      return
    }
    const generation = ++liveStartGeneration.current
    const stillCurrent = () => {
      if (generation !== liveStartGeneration.current || authGenRef.current !== authGeneration ||
          activeMeetingIdRef.current !== activeMeetingId || routeRef.current !== 'meeting' ||
          speechInputsRef.current.live !== speechInputs.live) return false
      checkSpeechSettings(scope)
      if ((nativeStateRef.current?.audioSource || 'system') !== audioSource ||
          (resumeRoute && (nativeStateRef.current?.captureEpoch !== nativeState?.captureEpoch ||
            !nativeStateRef.current?.routeRequiresConsent || nativeStateRef.current?.captureState !== 'listening')) ||
          (scope.requiresConsent && nativeStateRef.current?.audioSourceRevision !== nativeState?.audioSourceRevision)) {
        throw new Error('收听音源已变化，请重新确认。')
      }
      return true
    }
    const start = () => {
      if (!stillCurrent()) return
      commitMeetingSelection(activeMeetingId)
      lastLiveStart.current = nativeStateRef.current
      if (resumeRoute) {
        if (scope.requiresConsent) postNative({ action: 'resumeCloudRoute', meetingId: activeMeetingId })
        return
      }
      postNative({ action: 'startCapture', meetingId: activeMeetingId, audioSource, ...expectedSpeech(serviceSettings, scope) })
    }
    const speechAuth = activeSnapshot?.meeting.speech_authorization
    if (scope.requiresConsent && (resumeRoute || !matchesAuthorizedSpeechScope(speechAuth, scope) ||
        !isAuthorizedSpeechRevisionValid(speechAuth, scope) ||
        speechAuth?.source_revision !== nativeState?.audioSourceRevision ||
        (speechInputs.live > 0 && !renewedGrants.current.live.has(activeMeetingId)))) {
      setSpeechConsentState({
        open: true,
        scope,
        pendingAction: async () => {
          if (!stillCurrent()) return
          await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/speech-authorization`, {
            method: 'PUT',
            body: {
              provider: scope.provider,
              kind: 'live',
              sources: scope.sources,
              source_revision: nativeState?.audioSourceRevision,
              revision: scope.revision,
            },
          })
          if (!stillCurrent()) return
          renewedGrants.current.live.add(activeMeetingId)
          start()
        },
      })
      return
    }
    start()
  }

  const handleContinueImport = useCallback(() => {
    if (!activeMeetingId || !activeSnapshot) return
    const job = activeSnapshot.meeting.audio_import
    if (!job?.audio_digest) {
      notify('旧录音缺少校验信息，请重新导入原始文件。')
      return
    }
    const recording = activeSnapshot.meeting.recordings?.find(rec =>
      rec.source === 'file' && (rec.state === 'saved' || rec.state === 'partial') &&
      (!job.import_id || !rec.epoch || rec.epoch === job.import_id))
    if (!recording?.id) {
      notify('找不到已保存的原始音频，请重新选择音频导入。')
      return
    }
    cancelPendingResume()
    const pending: NonNullable<typeof pendingResumeRef.current> = {
      requestId: newAudioRequestId(), meetingId: activeMeetingId, authGeneration: authGenRef.current,
      importId: job.import_id, digest: job.audio_digest,
    }
    pendingResumeRef.current = pending
    const dispatchResume = () => {
      if (pendingResumeRef.current !== pending || activeMeetingIdRef.current !== pending.meetingId ||
          authGenRef.current !== pending.authGeneration) return
      pending.timer = window.setTimeout(() => {
        if (pendingResumeRef.current !== pending) return
        cancelPendingResume()
        notify('读取原始音频超时，请重试。')
      }, 125_000)
      const sent = postNative({
        action: 'useMeetingAudio', meetingId: activeMeetingId, fileId: recording.id, requestId: pending.requestId,
      })
      if (!sent) {
        cancelPendingResume()
        notify('请在桌面端继续导入。')
      }
    }
    const scope = computeSpeechUploadScope(serviceSettings, 'file', ['file'], job.provider || fileSpeechProvider)
    if (cloudSettingsMissing(serviceSettings, scope)) {
      cancelPendingResume()
      notify('无法确认云端转写设置，请检查语音转写设置后重试。')
      return
    }
    const speechAuth = activeSnapshot.meeting.speech_authorization
    if (scope.requiresConsent && (!matchesAuthorizedSpeechScope(speechAuth, scope) ||
        speechAuth?.audio_digest !== pending.digest || !isAuthorizedSpeechRevisionValid(speechAuth, scope) ||
        scope.provider !== fileSpeechProvider ||
        (speechInputs.file > 0 && !renewedGrants.current.file.has(activeMeetingId)))) {
      setSpeechConsentState({
        open: true, scope, resumeRequestId: pending.requestId,
        pendingAction: async () => {
          if (pendingResumeRef.current !== pending) return
          checkSpeechSettings(scope, job.provider)
          await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/speech-authorization`, {
            method: 'PUT',
            body: {
              provider: scope.provider,
              kind: 'file',
              audio_digest: pending.digest,
              sources: ['file'],
              revision: scope.revision,
            },
          })
          if (pendingResumeRef.current !== pending) return
          checkSpeechSettings(scope, job.provider)
          renewedGrants.current.file.add(activeMeetingId)
          dispatchResume()
        },
      })
      return
    }
    dispatchResume()
  }, [activeMeetingId, activeSnapshot, fileSpeechProvider, serviceSettings, speechInputs, api, cancelPendingResume, notify])

  const handleRestartImportFromMeeting = useCallback(() => {
    const meeting = activeSnapshot?.meeting
    if (meeting?.state === 'active' && meeting.input_kind === 'audio_file' && !meeting.audio_import) {
      openImportDialog({ kind: 'bind', meetingId: meeting.id, title: meeting.title, permissions: meeting.permissions })
    } else {
      openFreshImportDialog()
    }
  }, [activeSnapshot, openFreshImportDialog, openImportDialog])

  const handleTryDemo = async () => {
    try {
      await handleStartMeeting({
        title: '示例体验会议',
        dataScope: 'synthetic',
        audioSource: 'system',
        allowResearch: false,
        speechScope: null,
      })
    } catch (err) {
      notify(err instanceof Error ? err.message : '创建示例会议失败')
    }
  }

  const isOwner = home?.member?.role === 'owner'

  // Listen for native zsjh-local-only-receipt events so UI never flashes local_only before real receipt + ACK.
  useEffect(() => {
    const onReceipt = (event: Event) => {
      const detail = (event as CustomEvent<LocalOnlySwitchNativeState>).detail
      if (!detail || typeof detail !== 'object' || !detail.meetingId) return
      setLocalOnlyReceipt(detail)
      if (detail.state === 'local_only' || detail.state === 'pending_verification' || detail.state === 'normal') {
        setPendingLocalOnlySwitchMeetingId((prev) => (prev === detail.meetingId ? null : prev))
      }
      if (detail.meetingId === activeMeetingIdRef.current && routeRef.current === 'meeting') {
        scheduleFastSnapshotRefresh(30)
      }
    }
    window.addEventListener('zsjh-local-only-receipt', onReceipt)
    return () => window.removeEventListener('zsjh-local-only-receipt', onReceipt)
  }, [scheduleFastSnapshotRefresh])

  // Sync nativeState.localOnlySwitch transitions into receipt state (primitive deps only)
  const nativeLocalOnlyRef = useRef<LocalOnlySwitchNativeState | null>(null)
  nativeLocalOnlyRef.current = nativeState?.localOnlySwitch ?? null
  const nativeLocalOnlySig = nativeState?.localOnlySwitch
    ? `${nativeState.localOnlySwitch.meetingId}|${nativeState.localOnlySwitch.captureEpoch}|${nativeState.localOnlySwitch.state}|${nativeState.localOnlySwitch.cloudStopped ? 1 : 0}|${nativeState.localOnlySwitch.bufferCleared ? 1 : 0}|${nativeState.localOnlySwitch.fallbackProvider ?? ''}|${nativeState.localOnlySwitch.reason ?? ''}`
    : ''
  useEffect(() => {
    const sw = nativeLocalOnlyRef.current
    if (!nativeLocalOnlySig || !sw?.meetingId) return
    setLocalOnlyReceipt(sw)
    if (sw.state === 'local_only' || sw.state === 'pending_verification' || sw.state === 'normal') {
      setPendingLocalOnlySwitchMeetingId((prev) => (prev === sw.meetingId ? null : prev))
    }
  }, [nativeLocalOnlySig])

  // Sync snapshot-embedded local_only status for active viewed meeting (primitive deps + shallow equality guard)
  const snapLocalOnlyRef = useRef<LocalOnlyStatusResponse | null>(null)
  snapLocalOnlyRef.current = activeSnapshot?.meeting.local_only ?? null
  const snapLocalOnlyMeetingId = activeSnapshot?.meeting.id ?? ''
  const snapCloudTarget = activeSnapshot?.meeting.local_only?.cloud_speech_target
  const snapCloudTargetSig = snapCloudTarget
    ? `${snapCloudTarget.provider ?? ''}|${snapCloudTarget.destination ?? ''}|${snapCloudTarget.settings_revision ?? ''}|${snapCloudTarget.capture_epoch ?? ''}|${(snapCloudTarget.sources ?? []).join(',')}`
    : ''
  const snapLocalOnlySig = activeSnapshot?.meeting.local_only
    ? `${snapLocalOnlyMeetingId}|${activeSnapshot.meeting.local_only.active ? 1 : 0}|${activeSnapshot.meeting.local_only.state}|${activeSnapshot.meeting.local_only.verified ? 1 : 0}|${activeSnapshot.meeting.local_only.resume_gen ?? 0}|${activeSnapshot.meeting.local_only.restricted_segment_count ?? 0}|${activeSnapshot.meeting.local_only.text_model_sendable_segment_ids?.length ?? 0}|${activeSnapshot.meeting.local_only.cloud_audio_sendable_segment_ids?.length ?? 0}|${snapCloudTargetSig}`
    : ''
  useEffect(() => {
    const status = snapLocalOnlyRef.current
    if (!snapLocalOnlySig || !snapLocalOnlyMeetingId || !status) return
    setLocalOnlyStatusByMeeting((prev) => {
      const existing = prev[snapLocalOnlyMeetingId]
      const existingTarget = existing?.cloud_speech_target
      const existingTargetSig = existingTarget
        ? `${existingTarget.provider ?? ''}|${existingTarget.destination ?? ''}|${existingTarget.settings_revision ?? ''}|${existingTarget.capture_epoch ?? ''}|${(existingTarget.sources ?? []).join(',')}`
        : ''
      if (
        existing &&
        existing.active === status.active &&
        existing.state === status.state &&
        existing.verified === status.verified &&
        existing.resume_gen === status.resume_gen &&
        existing.restricted_segment_count === status.restricted_segment_count &&
        (existing.text_model_sendable_segment_ids?.length ?? 0) ===
          (status.text_model_sendable_segment_ids?.length ?? 0) &&
        (existing.cloud_audio_sendable_segment_ids?.length ?? 0) ===
          (status.cloud_audio_sendable_segment_ids?.length ?? 0) &&
        existingTargetSig === snapCloudTargetSig
      ) {
        return prev
      }
      return {
        ...prev,
        [snapLocalOnlyMeetingId]: status,
      }
    })
    if (status.state === 'local_only' && status.verified === true) {
      setPendingLocalOnlySwitchMeetingId((prev) => (prev === snapLocalOnlyMeetingId ? null : prev))
    }
  }, [snapLocalOnlyMeetingId, snapLocalOnlySig, snapCloudTargetSig])

  // Resolve flow target: ALWAYS prioritize active recording meeting (R3-B2) over historical browsing!
  const allKnownMeetings = home?.meetings ?? EMPTY_MEETINGS
  const activeRecordingMeeting = useMemo(() => {
    const recMid =
      (nativeState?.captureState === 'listening' || nativeState?.captureState === 'starting') &&
      nativeState.meetingId
        ? nativeState.meetingId
        : nativeState?.backgroundRecording?.meetingId || null
    if (recMid) {
      if (activeSnapshot?.meeting.id === recMid) return activeSnapshot.meeting
      const found = allKnownMeetings.find((m) => m.id === recMid)
      if (found) return found
    }
    if (activeSnapshot?.meeting.state === 'active' && activeSnapshot.meeting.input_kind !== 'audio_file') {
      return activeSnapshot.meeting
    }
    return allKnownMeetings.find((m) => m.state === 'active' && m.input_kind !== 'audio_file') ?? null
  }, [
    nativeState?.captureState,
    nativeState?.meetingId,
    nativeState?.backgroundRecording?.meetingId,
    activeSnapshot?.meeting,
    allKnownMeetings,
  ])

  const flowTargetMeeting = useMemo(() => {
    if (activeRecordingMeeting) return activeRecordingMeeting
    if (route === 'meeting' && activeSnapshot?.meeting) return activeSnapshot.meeting
    return null
  }, [activeRecordingMeeting, route, activeSnapshot?.meeting])

  const flowTargetMeetingId = flowTargetMeeting?.id ?? ''
  const flowTargetMeetingIdRef = useRef(flowTargetMeetingId)
  flowTargetMeetingIdRef.current = flowTargetMeetingId
  const activeRecordingMeetingIdRef = useRef(activeRecordingMeeting?.id ?? '')
  activeRecordingMeetingIdRef.current = activeRecordingMeeting?.id ?? ''
  const isOwnerRef = useRef(isOwner)
  isOwnerRef.current = isOwner
  const isControllingBackgroundRecording = Boolean(
    activeRecordingMeeting && (route !== 'meeting' || activeRecordingMeeting.id !== activeMeetingId),
  )

  useEffect(() => {
    if (!authed || !isOwner || !flowTargetMeetingId) return
    const ctrl = new AbortController()
    void api<LocalOnlyStatusResponse>(
      `/live/v2/meetings/${encodeURIComponent(flowTargetMeetingId)}/local-only`,
      { fresh: true, signal: ctrl.signal },
    )
      .then((res) => {
        if (ctrl.signal.aborted || !res) return
        setLocalOnlyStatusByMeeting((prev) => ({ ...prev, [flowTargetMeetingId]: res }))
      })
      .catch(() => {
        // Non-blocking: snapshot or subsequent user action will reconcile local-only state.
      })
    return () => ctrl.abort()
  }, [api, authed, isOwner, flowTargetMeetingId])

  const resolveCaptureEpochForMeeting = useCallback((m: MeetingRecord): string | undefined => {
    const recs = m.recordings ?? []
    for (let i = recs.length - 1; i >= 0; i--) {
      const ep = recs[i]?.capture_epoch || recs[i]?.epoch
      if (ep) return ep
    }
    const epochKeys = Object.keys(m.capture_epochs ?? {})
    return epochKeys.length > 0 ? epochKeys[epochKeys.length - 1] : undefined
  }, [])

  const syncDisplaySharedToBackend = useCallback(
    (next: boolean) => {
      if (!authed || !isOwnerRef.current) return
      const targetIds = Array.from(
        new Set(
          [
            activeRecordingMeetingIdRef.current,
            routeRef.current === 'meeting' ? activeMeetingIdRef.current : '',
            flowTargetMeetingIdRef.current,
          ].filter(Boolean),
        ),
      )
      for (const mid of targetIds) {
        void api(`/live/v2/meetings/${encodeURIComponent(mid)}/display-shared`, {
          method: 'POST',
          body: { display_shared: next },
        }).catch((err) => {
          const isAbort =
            (err instanceof Error || err instanceof DOMException) && err.name === 'AbortError'
          if (isAbort) return
          toast(
            next
              ? '已在本机隐藏私人视图，但同步共享展示状态到后台失败，请稍后重试'
              : '已切回私人视图，但同步共享展示状态到后台失败',
          )
        })
      }
    },
    [api, authed],
  )

  const handleToggleDisplayShared = useCallback(() => {
    const next = !displaySharedRef.current
    displaySharedRef.current = next
    setDisplayShared(next)
    setMeetingSearchOpen(false)
    if (next) {
      abortBootPrefetch()
      if (typeof toast.dismiss === 'function') toast.dismiss()
      toast('已切至共享展示，私人历史已隐藏')
    } else {
      toast('已切回私人视图')
    }
    syncDisplaySharedToBackend(next)
    snapshotDeltaCursorRef.current = null
    if (routeRef.current === 'meeting' && activeMeetingIdRef.current) {
      void loadSnapshot(activeMeetingIdRef.current, true)
    }
  }, [abortBootPrefetch, loadSnapshot, syncDisplaySharedToBackend])

  const handleExitDisplayShared = useCallback(() => {
    if (!displaySharedRef.current) return
    displaySharedRef.current = false
    setDisplayShared(false)
    toast('已切回私人视图')
    syncDisplaySharedToBackend(false)
    snapshotDeltaCursorRef.current = null
    if (routeRef.current === 'meeting' && activeMeetingIdRef.current) {
      void loadSnapshot(activeMeetingIdRef.current, true)
    }
  }, [loadSnapshot, syncDisplaySharedToBackend])

  const handleSwitchToLocalOnly = useCallback(
    (target: MeetingRecord) => {
      const captureEpoch = resolveCaptureEpochForMeeting(target)
      setPendingLocalOnlySwitchMeetingId(target.id)
      if (nativeAvailable) {
        // Desktop: synchronously cut cloud audio & buffers BEFORE any HTTP round-trip!
        postNative({
          action: 'switchToLocalOnly',
          meetingId: target.id,
          captureEpoch,
          notifyBackend: true,
        })
        notify('正在停止外部处理，已阻断新发送并等待通道回执…', '正在停止外部处理')
        return
      }
      // Browser fallback: call backend and strictly reflect returned state without faking local_only.
      setLocalOnlyActionBusy(true)
      void api<LocalOnlyStatusResponse>(
        `/live/v2/meetings/${encodeURIComponent(target.id)}/local-only`,
        { method: 'POST', body: captureEpoch ? { capture_epoch: captureEpoch } : {} },
      )
        .then((res) => {
          setLocalOnlyStatusByMeeting((prev) => ({ ...prev, [target.id]: res }))
          if (res.state === 'pending_verification' || (res.state === 'local_only' && res.verified === true)) {
            setPendingLocalOnlySwitchMeetingId((prev) => (prev === target.id ? null : prev))
          }
          notify(
            res.state === 'local_only' && res.verified
              ? '已切到仅本机'
              : res.state === 'pending_verification'
                ? '新发送已关闭，停止状态待核实'
                : '正在停止外部处理，等待通道回执',
            '已更新本场数据流向',
          )
          if (target.id === activeMeetingIdRef.current) void loadSnapshot(target.id, true)
        })
        .catch((err) => {
          setPendingLocalOnlySwitchMeetingId((prev) => (prev === target.id ? null : prev))
          notify(err instanceof Error ? err.message : '切到仅本机失败，请重试', '切换失败')
        })
        .finally(() => setLocalOnlyActionBusy(false))
    },
    [api, nativeAvailable, resolveCaptureEpochForMeeting, notify, loadSnapshot],
  )

  const handleReverifyLocalOnly = useCallback(
    (target: MeetingRecord) => {
      const captureEpoch = resolveCaptureEpochForMeeting(target)
      setPendingLocalOnlySwitchMeetingId(target.id)
      if (nativeAvailable) {
        postNative({
          action: 'reverifyLocalOnly',
          meetingId: target.id,
          captureEpoch,
          notifyBackend: true,
        })
        notify('正在重新核实通道停流回执…', '正在重新核实')
        return
      }
      setLocalOnlyActionBusy(true)
      void api<LocalOnlyStatusResponse>(
        `/live/v2/meetings/${encodeURIComponent(target.id)}/local-only`,
        { fresh: true },
      )
        .then((res) => {
          setLocalOnlyStatusByMeeting((prev) => ({ ...prev, [target.id]: res }))
          setPendingLocalOnlySwitchMeetingId((prev) => (prev === target.id ? null : prev))
          notify(
            res.state === 'local_only' && res.verified ? '已核实全部通道停发，当前为仅本机' : '仍待核实通道回执',
            '已更新核实状态',
          )
        })
        .catch((err) => {
          setPendingLocalOnlySwitchMeetingId((prev) => (prev === target.id ? null : prev))
          notify(err instanceof Error ? err.message : '重新核实失败', '重新核实失败')
        })
        .finally(() => setLocalOnlyActionBusy(false))
    },
    [api, nativeAvailable, resolveCaptureEpochForMeeting, notify],
  )

  const handleResumeFromLocalOnly = useCallback(
    async (
      target: MeetingRecord,
      opts: ResumeLocalOnlyOptions,
    ) => {
      const captureEpoch = opts.captureEpoch || resolveCaptureEpochForMeeting(target)
      setLocalOnlyActionBusy(true)
      try {
        const res = await api<LocalOnlyStatusResponse>(
          `/live/v2/meetings/${encodeURIComponent(target.id)}/local-only/resume`,
          {
            method: 'POST',
            body: {
              resume_text_model: opts.resumeTextModel,
              resume_cloud_audio: opts.resumeCloudAudio,
              ...(captureEpoch ? { capture_epoch: captureEpoch } : {}),
              ...(opts.speechProvider ? { speech_provider: opts.speechProvider } : {}),
              ...(opts.speechDestination ? { speech_destination: opts.speechDestination } : {}),
              ...(typeof opts.speechSettingsRevision === 'number'
                ? { speech_settings_revision: opts.speechSettingsRevision }
                : {}),
              ...(Array.isArray(opts.speechSources) && opts.speechSources.length > 0
                ? { speech_sources: opts.speechSources }
                : {}),
            },
          },
        )
        const awaitingNativeCloudConfirm = Boolean(
          nativeAvailable && opts.resumeCloudAudio && res.cloud_audio_resumed,
        )
        setLocalOnlyStatusByMeeting((prev) => ({ ...prev, [target.id]: res }))
        setPendingLocalOnlySwitchMeetingId((prev) => (prev === target.id ? null : prev))
        if (awaitingNativeCloudConfirm) {
          // Keep explicit pending confirmation state until native AudioHelper verifies DashScope task-started.
          setLocalOnlyReceipt((prev) => ({
            meetingId: target.id,
            captureEpoch: captureEpoch || res.expected_capture_epoch || prev?.captureEpoch || '',
            state: 'resuming_cloud',
            label: '正在确认云转写恢复…',
            cloudStopped: true,
            bufferCleared: true,
            fallbackProvider: prev?.fallbackProvider ?? null,
            reason: null,
          }))
        } else {
          setLocalOnlyReceipt((prev) => (prev?.meetingId === target.id ? null : prev))
        }
        // Only unlock native cloud audio fence AFTER backend 200 ACK!
        if (nativeAvailable) {
          postNative({
            action: 'resumeFromLocalOnly',
            meetingId: target.id,
            resumeCloudAudio: Boolean(opts.resumeCloudAudio && res.cloud_audio_resumed),
          })
        }
        const summary = awaitingNativeCloudConfirm
          ? opts.resumeTextModel
            ? '已恢复文字模型辅助；正在等待本机确认云端音频转写恢复…'
            : '已提交云端音频转写恢复，正在等待本机确认连接就绪…'
          : res.last_restored_outbound_summary ||
            (opts.resumeTextModel && opts.resumeCloudAudio
              ? '已恢复文字模型与云端音频转写，仅本机受限片段保持隔离'
              : opts.resumeCloudAudio
                ? '已仅恢复云端音频转写，文字模型保持关闭'
                : '已仅恢复文字模型辅助，音频保持在本机')
        notify(summary, awaitingNativeCloudConfirm ? '正在确认云转写恢复' : '已按确认通道恢复处理')
        if (target.id === activeMeetingIdRef.current) void loadSnapshot(target.id, true)
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          // Refresh latest cloud_speech_target & capture_epoch so the user can inspect and re-confirm.
          void api<LocalOnlyStatusResponse>(
            `/live/v2/meetings/${encodeURIComponent(target.id)}/local-only`,
            { fresh: true },
          )
            .then((fresh) => {
              if (fresh) {
                setLocalOnlyStatusByMeeting((prev) => ({ ...prev, [target.id]: fresh }))
              }
            })
            .catch(() => {})
        }
        throw err
      } finally {
        setLocalOnlyActionBusy(false)
      }
    },
    [api, nativeAvailable, resolveCaptureEpochForMeeting, notify, loadSnapshot],
  )

  const effectiveFlowNativeSwitch =
    localOnlyReceipt && localOnlyReceipt.meetingId === flowTargetMeetingId
      ? localOnlyReceipt
      : nativeState?.localOnlySwitch ?? null
  const effectiveFlowBackendStatus = flowTargetMeetingId
    ? localOnlyStatusByMeeting[flowTargetMeetingId] ?? flowTargetMeeting?.local_only ?? null
    : null
  const viewedMeetingLocalOnlyActive = Boolean(
    activeMeetingId &&
      ((localOnlyStatusByMeeting[activeMeetingId]?.active ??
        activeSnapshot?.meeting.local_only?.active) === true ||
        (localOnlyReceipt?.meetingId === activeMeetingId &&
          localOnlyReceipt.state !== 'normal')),
  )
  const readiness = useWorkspaceReadiness(api, authed && isOwner && nativeAvailable ? authGeneration : null, storageRefreshSeq)
  const setup = readiness.data
  useLayoutEffect(() => {
    setPreparation(null)
    setHandoff(null)
  }, [authGeneration, route, activeMeetingId, isOwner])
  useEffect(() => {
    firstTranscript.current = null
  }, [authGeneration])
  const appVersion = nativeState?.updates?.currentVersion
    ? nativeState.updates.currentBuild
      ? `${nativeState.updates.currentVersion} build ${nativeState.updates.currentBuild}`
      : `${nativeState.updates.currentVersion}`
    : ''
  const visibleSegmentsCacheRef = useRef<LiveVisibleSegmentsCache | null>(null)
  const visibleSegments = useMemo(() => {
    // Snapshot rows identify provisional text by type. The transcript and
    // speaker controls consume the older boolean presentation flag.
    const rows = activeSnapshot?.segments ?? []
    const latest = rows.some(s => s.type === 'transcript.interim' && !s.interim)
      ? rows.map(s => s.type === 'transcript.interim' && !s.interim ? { ...s, interim: true } : s)
      : rows
    const older = activeOlderPage?.segments ?? []
    const nextCache = mergeLiveVisibleSegments(visibleSegmentsCacheRef.current, {
      meetingId: activeSnapshot?.meeting.id ?? '',
      older,
      latest,
      retractedIds: activeSnapshot?.transcript_page?.retracted_ids,
      changes: activeSnapshot?.transcript_page?.changes,
      revisionEpoch: activeSnapshot?.transcript_page?.revision_epoch,
    })
    visibleSegmentsCacheRef.current = nextCache
    return nextCache.result
  }, [
    activeSnapshot?.meeting.id,
    activeSnapshot?.segments,
    activeSnapshot?.transcript_page?.retracted_ids,
    activeSnapshot?.transcript_page?.changes,
    activeSnapshot?.transcript_page?.revision_epoch,
    activeOlderPage,
  ])

  useEffect(() => {
    if (firstTranscript.current === activeMeetingId && activeSnapshot?.meeting.id === activeMeetingId &&
      visibleSegments.some(item => !isInterimSegment(item) && !item.retracted &&
        ['system','microphone','file'].includes(item.source) && item.text?.trim())) {
      firstTranscript.current = null
      notify('收到了第一段转写。结束后可从全部会议重新打开，核对原文。')
    }
  }, [activeMeetingId, activeSnapshot?.meeting.id, visibleSegments, notify])

  const evidenceCurrent = useCallback(
    (mid: string, generation: number) =>
      evidenceReadyRef.current &&
      routeRef.current === 'meeting' &&
      activeMeetingIdRef.current === mid &&
      authGenRef.current === generation,
    [],
  )
  const awaitingRefresh = useCallback(
    (id: string) => pendingQuestions.has(JSON.stringify([activeMeetingId, id])),
    [pendingQuestions, activeMeetingId],
  )
  const handleAddUtterance = useCallback(
    async (meetingId: string, text: string) => {
      if (!meetingId) return
      await api(`/live/v2/meetings/${encodeURIComponent(meetingId)}/utterances`, {
        method: 'POST',
        body: { text },
      })
      if (routeRef.current === 'meeting' && activeMeetingIdRef.current === meetingId) {
        await loadSnapshot(meetingId, false)
      }
    },
    [api, loadSnapshot],
  )
  const searchMatch = useMemo(
    () =>
      authed &&
      route === 'meeting' &&
      meetingSearch?.meetingId === activeMeetingId &&
      meetingSearch.authGeneration === authGeneration &&
      meetingSearch.query === searchQuery.trim() &&
      activeSnapshot &&
      ['active', 'ended'].includes(activeSnapshot.meeting.state) &&
      evidenceReady &&
      !snapshotFailed
        ? { query: meetingSearch.query, result: meetingSearch.result }
        : null,
    [
      authed,
      route,
      meetingSearch,
      activeMeetingId,
      authGeneration,
      searchQuery,
      activeSnapshot,
      evidenceReady,
      snapshotFailed,
    ],
  )
  const currentSnapshotQuestions = useMemo(
    () => selectCurrentQuestions(activeSnapshot?.questions ?? []),
    [activeSnapshot?.questions],
  )
  const selectedCurrentQuestion = useMemo(
    () => selectCurrentQuestionById(currentSnapshotQuestions, selectedQuestionId, activeMeetingId),
    [currentSnapshotQuestions, selectedQuestionId, activeMeetingId],
  )
  const searchPage = searchMatch?.result ?? null
  const activeMeetingSearchResult = useMemo(
    () =>
      searchMatch && activeSnapshot
        ? projectMeetingSearch(
            {
              meetingId: activeMeetingId,
              page: activeSnapshot.transcript_page,
              segments: visibleSegments,
              available: true,
              authGeneration,
              current: evidenceCurrent,
              awaitingRefresh,
              feishuPendingStatus: activeSnapshot.feishu_pending_status,
              feishuPendingByQuestion: activeSnapshot.feishu_pending_by_question,
            },
            searchMatch.result,
            searchMatch.query,
            currentSnapshotQuestions,
          )
        : null,
    [
      searchMatch,
      activeSnapshot,
      activeMeetingId,
      visibleSegments,
      authGeneration,
      evidenceCurrent,
      awaitingRefresh,
      currentSnapshotQuestions,
    ],
  )
  const canSelectHit = (id: string) =>
    evidenceCurrent(activeMeetingId, authGeneration) &&
    snapshotRef.current === activeSnapshot &&
    activeMeetingSearchResult?.questions.some((hit) => hit.id === id)

  async function controlDetection(action: 'pause_research' | 'resume_research' | 'retry_coordinator') {
    const mid = activeMeetingId
    if (!activeSnapshot || !evidenceCurrent(mid, authGeneration) || detectionControls.current.has(mid)) return
    const token = { settled: false }
    detectionControls.current.set(mid, token)
    setPendingControls(new Set(detectionControls.current.keys()))
    try {
      await api(`/live/v2/meetings/${encodeURIComponent(mid)}/controls`, {
        method: 'POST',
        body: { action },
      })
    } catch {
      if (evidenceCurrent(mid, authGeneration)) notify('操作结果未确认，请核对最新识别状态。')
    } finally {
      if (detectionControls.current.get(mid) === token) {
        token.settled = true
        await loadSnapshot(mid, false)
      }
    }
  }

  // Keep latest handler closures in a ref so memoized child trees (TopBar, MeetingsView,
  // MeetingView, QuestionsPane, DossierPane, MinutesWorkspace) receive referentially stable
  // callbacks across unrelated root renders without stale-closure drift.
  const latestActions = {
    tryDemo: () => void handleTryDemo(),
    retryTranscriptGap: () => retryTranscriptGap(),
    selectSearchSegment: (segId: string) => {
      setFullSearchOpen(false)
      setMeetingTab('transcript')
      setFollowLatest(false)
      setFocusedSegmentId(segId)
      setFocusRequestSeq((n) => n + 1)
    },
    selectSearchQuestion: (qid: string) => {
      if (!canSelectHit(qid)) return
      setFullSearchOpen(false)
      setSelectedQuestionId(qid)
      setDetailTab('answer')
      setQuestionLocateSeq((n) => n + 1)
    },
    openFullMeetingSearch: () => {
      setFullSearchOpen(true)
      setMeetingSearchOpen(false)
      void runMeetingSearch(searchQuery)
    },
    retrySnapshot: () => void loadSnapshot(activeMeetingId, true),
    returnToLiveMeeting: (mid: string) => navigateTo('meeting', mid, { skipSwitchCheck: true }),
    meetingTabChange: (tab: MeetingTabKey) => {
      setFullSearchOpen(false)
      setReturnToClaimAudit(false)
      setMeetingTab(tab)
      const clearSelection = layoutPref === 'a' && (tab === 'summary' || tab === 'files')
      if (clearSelection) setSelectedQuestionId(null)
      if (activeMeetingIdRef.current) {
        const nextHash = buildMeetingHash(activeMeetingIdRef.current, {
          meetingTab: tab,
          detailTab,
          questionId: clearSelection ? null : selectedQuestionId,
        })
        if (window.location.hash !== nextHash) {
          window.history.replaceState(null, '', nextHash)
        }
      }
    },
    selectQuestion: (qid: string | null) => {
      if (fullSearchOpen && qid && !canSelectHit(qid)) return
      if (fullSearchOpen && qid) setQuestionLocateSeq((n) => n + 1)
      setSelectedQuestionId(qid)
      if (qid) setDetailTab('answer')
    },
    followLatestChange: (next: boolean) => {
      setFollowLatest(next)
      if (next) {
        setFocusedSegmentId(null)
        olderRequestRef.current += 1
        setLoadingOlder(false)
        setOlderPage(null)
      }
    },
    clearFocusedSegment: () => setFocusedSegmentId(null),
    loadOlderSegments: async () => {
      const targetMid = activeMeetingId
      const effectiveNextBefore = activeOlderPage
        ? activeOlderPage.nextBefore
        : (activeSnapshot?.transcript_page?.next_before ?? null)
      if (!targetMid || !activeSnapshot || !effectiveNextBefore || loadingOlder) return
      const requestId = ++olderRequestRef.current
      setLoadingOlder(true)
      try {
        const res = await api<TranscriptPageResponse>(
          `/live/v2/meetings/${encodeURIComponent(targetMid)}/segments?before=${effectiveNextBefore}`,
        )
        if (olderRequestRef.current !== requestId || activeMeetingIdRef.current !== targetMid) return
        const current = snapshotRef.current
        if (current?.meeting.id !== targetMid) return
        const retracted = new Set(current.transcript_page?.retracted_ids ?? [])
        setOlderPage((prev) => {
          const existing = prev?.meetingId === targetMid ? prev : null
          const history = {
            ...existing,
            meetingId: targetMid,
            segments: mergeDeduplicatedSegments(res.segments, existing?.segments ?? [], retracted),
            gaps: existing?.gaps ?? [],
            nextBefore: res.next_before ?? null,
            hasMore: Boolean(res.has_more),
          }
          if (!existing) return advanceTranscriptWindow(history, activeSnapshot, current)
          return activeSnapshot !== current && res.segments.some(isRefining)
            ? queueRefinementChecks(history, new Set(current.segments.map(segmentKey)))
            : history
        })
        setFollowLatest(false)
      } catch (err) {
        if (olderRequestRef.current === requestId && activeMeetingIdRef.current === targetMid) {
          notify(err instanceof Error ? err.message : '加载更早发言失败')
        }
      } finally {
        if (olderRequestRef.current === requestId) setLoadingOlder(false)
      }
    },
    returnToLatestSegments: () => {
      olderRequestRef.current += 1
      setLoadingOlder(false)
      setOlderPage(null)
      setFocusedSegmentId(null)
      setReturnToClaimAudit(false)
      setFollowLatest(true)
    },
    inspectSegment: (seg: TranscriptSegment) => {
      const sid = seg.segment_id || seg.id
      if (sid && activeMeetingId) {
        setSourceDialogState({ open: true, meetingId: activeMeetingId, segmentId: sid })
      }
    },
    locateSegment: (sid: string) => {
      setFullSearchOpen(false)
      setReturnToClaimAudit(false)
      setMeetingTab('transcript')
      setFollowLatest(false)
      setFocusedSegmentId(sid)
      setFocusRequestSeq((n) => n + 1)
    },
    openQuestionDialog: (
      prefill = '',
      editQuestion?: QuestionRecord,
      auditPromoteContext?: AuditPromoteContext,
    ) => {
      if (!activeMeetingId || activeSnapshot?.meeting.mode === 'demo' || (auditPromoteContext && !canRequestAuditModel)) return
      if (editQuestion) clearQuestionFeedback()
      setQuestionDialogState({
        open: true,
        meetingId: activeMeetingId,
        prefill,
        editing: editQuestion ?? null,
        auditPromoteContext: auditPromoteContext ?? null,
      })
    },
    summarySubTabChange: (sub: 'summary' | 'claim_audit') => {
      setSummarySubTab(sub)
      if (sub === 'claim_audit') setReturnToClaimAudit(false)
    },
    returnToClaimAudit: () => {
      setReturnToClaimAudit(false)
      setMeetingTab('summary')
      setSummarySubTab('claim_audit')
    },
    overrideSceneGate: async () => {
      if (!activeMeetingId) return
      try {
        await api<SceneGateState>(
          `/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/scene-gate/override`,
          { method: 'POST', body: {} },
        )
        notify('已切换为工作会议模式')
        await loadSnapshot(activeMeetingId, false)
      } catch (err) {
        notify(err instanceof Error ? err.message : '切换工作会议模式失败')
      }
    },
    runClaimAudit: async (confirmReplace: boolean) => {
      if (!activeMeetingId || !canRequestAuditModel) return
      try {
        const meta = await api<ClaimAuditSummary>(
          `/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/claim-audit/run`,
          { method: 'POST', body: { confirm_replace: confirmReplace } },
        )
        setClaimAuditDoc((prev) =>
          prev && prev.meeting_id === activeMeetingId
            ? {
                ...prev,
                ...meta,
                generation: meta.doc_generation ?? prev.doc_generation ?? prev.generation,
                doc_generation: meta.doc_generation ?? prev.doc_generation ?? prev.generation,
                run_generation: meta.generation,
              }
            : prev,
        )
        notify('已提交会后风险审校')
        forceFreshClaimAuditRef.current = true
        await loadSnapshot(activeMeetingId, false)
      } catch (err) {
        notify(err instanceof Error ? err.message : '启动风险审校失败')
      }
    },
    claimAuditItemAction: async (item: ClaimAuditItem, action: 'ack' | 'dismiss') => {
      if (!activeMeetingId) return
      const gen =
        claimAuditDoc?.doc_generation ??
        claimAuditDoc?.generation ??
        activeSnapshot?.meeting.claim_audit?.doc_generation ??
        activeSnapshot?.meeting.claim_audit?.generation ??
        1
      try {
        const res = await api<{ item: ClaimAuditItem; claim_audit: ClaimAuditSummary }>(
          `/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/claim-audit/items/${encodeURIComponent(item.id)}/action`,
          {
            method: 'POST',
            body: {
              action,
              expected_generation: gen,
              ...(item.local_speaker_evidence
                ? { expected_speaker_binding_version: item.local_speaker_evidence.binding_version }
                : {}),
            },
          },
        )
        setClaimAuditDoc((prev) =>
          prev && prev.meeting_id === activeMeetingId
            ? {
                ...prev,
                ...res.claim_audit,
                generation: res.claim_audit.doc_generation ?? prev.doc_generation ?? prev.generation,
                doc_generation: res.claim_audit.doc_generation ?? prev.doc_generation ?? prev.generation,
                run_generation: res.claim_audit.generation,
                items: prev.items.map((it) => (it.id === res.item.id ? res.item : it)),
              }
            : prev,
        )
        forceFreshClaimAuditRef.current = true
        await loadSnapshot(activeMeetingId, false)
      } catch (err) {
        notify(err instanceof Error ? err.message : '更新审校状态失败')
      }
    },
    inspectMinuteSource: (sid: string, rev?: number) => {
      if (sid && activeMeetingId) {
        setSourceDialogState({ open: true, meetingId: activeMeetingId, segmentId: sid, expectedRevision: rev })
      }
    },
    inspectAuditSource: (sid: string) => {
      if (!activeMeetingId) return
      const inLoadedSegments = visibleSegments.some((s) => (s.segment_id || s.id) === sid)
      if (inLoadedSegments) {
        setReturnToClaimAudit(true)
        setFullSearchOpen(false)
        setMeetingTab('transcript')
        setFollowLatest(false)
        setFocusedSegmentId(sid)
        setFocusRequestSeq((n) => n + 1)
      } else {
        setSourceDialogState({ open: true, meetingId: activeMeetingId, segmentId: sid })
      }
    },
    retryClaimAuditLoad: () => {
      forceFreshClaimAuditRef.current = true
      setClaimAuditRetryNonce((n) => n + 1)
    },
    openPublicQueryDialog: (q: QuestionRecord) => {
      clearQuestionFeedback()
      setPublicQueryTarget(q)
    },
    questionAction: async (q: QuestionRecord, action: 'approve' | 'retry' | 'prioritize' | 'cancel') => {
      const hadSummaryTerm = hasActiveSummaryTermCorrection(q)
      const settled = await updateAttempt(activeMeetingId, q, { action })
      if (settled && action === 'cancel' && hadSummaryTerm) {
        notify('已取消查证，并移除该题的本场纪要术语确认；如需使用请重新编辑确认')
      }
    },
    memoryEntryAction: async (
      entryId: string,
      action: 'only_meeting' | 'forget' | 'irrelevant',
      questionId: string,
    ) => {
      try {
        await api(
          `/live/v2/settings/business-memory/entries/${encodeURIComponent(entryId)}/action`,
          {
            method: 'POST',
            body: { action, meeting_id: activeMeetingId, question_id: questionId },
          },
        )
        notify('已更新记忆状态')
        await loadSnapshot(activeMeetingId, false)
      } catch (err) {
        notify(err instanceof Error ? err.message : '更新记忆状态失败')
        throw err
      }
    },
    startListening: () => handleStartListening(),
    stopListening: () => {
      if (!activeMeetingId) return
      commitMeetingSelection(activeMeetingId)
      postNative({ action: 'stopCapture', meetingId: activeMeetingId })
    },
    toggleResearchAutomation: () =>
      controlDetection(
        activeSnapshot?.meeting.research_paused ? 'resume_research' : 'pause_research',
      ),
    retryCoordinator: () => controlDetection('retry_coordinator'),
    detectionTaskAction: async (taskId: string, action: 'retry' | 'dismiss') => {
      if (!activeMeetingId) return
      try {
        await api(
          `/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/detection-tasks/${encodeURIComponent(taskId)}/${action}`,
          { method: 'POST', body: {} },
        )
        notify(action === 'retry' ? '已发起补充识别重试，稍后自动更新' : '已忽略该识别核查项')
        await loadSnapshot(activeMeetingId, false)
        if (action === 'retry') {
          scheduleFastRefreshRef.current(1200)
        }
      } catch (err) {
        notify(err instanceof Error ? err.message : '处理识别恢复项失败')
        throw err
      }
    },
    runDemo: async () => {
      if (!activeMeetingId) return
      try {
        await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/demo`, {
          method: 'POST',
          body: {},
        })
        notify('示例流程已开始播放')
        await loadSnapshot(activeMeetingId, false)
      } catch (err) {
        notify(err instanceof Error ? err.message : '启动示例流程失败')
      }
    },
    revokeSpeech: async () => {
      if (!activeMeetingId) return
      try {
        await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/speech-authorization`, {
          method: 'PUT',
          body: { revoke: true },
        })
        postNative({ action: 'revokeSpeech', meetingId: activeMeetingId })
        notify('已撤回音频上传授权')
        await loadSnapshot(activeMeetingId, false)
      } catch (err) {
        notify(err instanceof Error ? err.message : '撤回音频授权失败')
      }
    },
    openPermissionsDialog: () => setPermissionTarget(activeMeetingId),
    openMeetingInfoDialog: () => setMeetingInfoOpen(true),
    openActivityDialog: () => setActivityOpen(true),
    openEndMeetingDialog: () => {
      endPreemptAutoJumpRef.current = sampleEndPreemptFocusOrSelection()
      const snapMeeting = activeSnapshot?.meeting
      const localOnlyHasRestricted = Boolean(
        viewedMeetingLocalOnlyActive ||
          snapMeeting?.local_only?.has_resumed_from_local_only ||
          snapMeeting?.local_only?.post_meeting_restricted_locked ||
          (snapMeeting?.local_only?.restricted_segment_count ?? 0) > 0 ||
          (snapMeeting?.local_only?.restricted_segment_ids?.length ?? 0) > 0,
      )
      const isCompletedAudioImport =
        snapMeeting?.state === 'active' &&
        snapMeeting.input_kind === 'audio_file' &&
        snapMeeting.audio_import?.state === 'completed'
      const captureBusyForThis = Boolean(
        nativeStateRef.current?.meetingId === activeMeetingId &&
          isActiveCaptureState(nativeStateRef.current?.captureState),
      )
      if (
        isCompletedAudioImport &&
        !captureBusyForThis &&
        !(snapMeeting?.post_minutes_enabled && localOnlyHasRestricted)
      ) {
        if (directEndBusyRef.current) return
        directEndBusyRef.current = true
        void executeConfirmEndMeeting()
          .catch((err) => {
            notify(err instanceof Error ? err.message : '结束会议失败')
          })
          .finally(() => {
            directEndBusyRef.current = false
          })
        return
      }
      setEndDialogOpen(true)
    },
    openSummaryRevisionDialog: () =>
      setSummaryRevState({ open: true, meetingId: activeMeetingId }),
    openSummaryFeedbackDialog: () =>
      setMemoryFeedbackTarget({ meetingId: activeMeetingId, surface: 'summary' }),
    openMeetingFolder: () =>
      activeMeetingId && postNative({ action: 'openOutput', meetingId: activeMeetingId }),
    openAudioSettings: () => navigateTo('settings', 'audio'),
    openSpeakerSettings: () => navigateTo('settings', 'speaker'),
    openMicrophoneSettings: () => postNative({ action: 'openMicrophoneSettings' }),
    openSystemAudioSettings: () => postNative({ action: 'openSystemAudioSettings' }),
    openSettings: () => navigateTo('settings', 'ai'),
    openObsidianSettings: () => navigateTo('settings', 'obsidian'),
    openFeishuSettings: () => navigateTo('settings', 'feishu'),
    focusSegmentOnly: (sid: string) => {
      setFollowLatest(false)
      setFocusedSegmentId(sid)
      setFocusRequestSeq((n) => n + 1)
    },
    openFilePreview: (kind: FilePreview['kind']) => openFilePreview(kind),
    closeFilePreview: () => updatePreview(null),
    downloadTranscript: async () => {
      if (!activeMeetingId) return
      try {
        const res = await api<{ content?: string; filename?: string }>(
          `/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/transcript`,
        )
        downloadMarkdownFile(
          res.filename || `${activeSnapshot?.meeting.title || 'transcript'}.md`,
          res.content || '',
        )
      } catch (err) {
        notify(err instanceof Error ? err.message : '导出转写失败')
      }
    },
    transcriptReading: async (action: 'open' | 'retry' | 'retry_original', expectedName?: string) => {
      const mid = activeMeetingId
      const currentAuthGen = authGenRef.current
      const request = {}
      readingActionRef.current = request
      const isCurrent = () =>
        readingActionRef.current === request &&
        activeMeetingIdRef.current === mid &&
        routeRef.current === 'meeting' &&
        authGenRef.current === currentAuthGen
      if (!mid || !isCurrent() || !evidenceReadyRef.current) return
      const path = `/live/v2/meetings/${encodeURIComponent(mid)}/transcript-reading`
      const retire = () => {
        denyEvidenceAccess()
        updatePreview(null)
      }
      const onAccessDenied = () => {
        if (isCurrent()) retire()
      }
      try {
        if (action === 'retry' || action === 'retry_original') {
          const location =
            action === 'retry_original'
              ? `/live/v2/meetings/${encodeURIComponent(mid)}/files/retry-transcript`
              : `${path}/retry`
          const result = await api<TranscriptReading>(location, {
            method: 'POST',
            body: {},
            isCurrent,
            onAccessDenied,
          })
          if (!isCurrent()) return
          if (result.state === 'save_failed') {
            notify(
              result.failure === 'original'
                ? '请先完成原始转写归档，再保存阅读版。'
                : '阅读版仍未保存，请检查本机会议文件夹。',
            )
          } else if (result.state === 'ready') {
            notify('已保存转写阅读版。')
          }
          await loadSnapshot(mid, false)
          return
        }
        const result = await api<TranscriptReading>(path, { fresh: true, isCurrent, onAccessDenied })
        if (!isCurrent() || !evidenceReadyRef.current) return
        const latestMeeting = snapshotRef.current?.meeting
        const latestReading = latestMeeting?.transcript_reading
        if (
          result.state !== 'ready' ||
          result.filename !== expectedName ||
          latestMeeting?.id !== mid ||
          latestReading?.state !== 'ready' ||
          latestReading.version !== result.version ||
          latestReading.filename !== result.filename
        ) {
          await loadSnapshot(mid, false)
          if (isCurrent()) notify('阅读版已更新，请再打开一次。')
          return
        }
        postNative({ action: 'openOutput', meetingId: mid })
      } catch (error) {
        if (!isCurrent()) return
        notify(error instanceof Error ? error.message : '无法读取阅读版。')
        if (error instanceof ApiError && [401, 403, 404, 409].includes(error.status)) {
          retire()
          void loadSnapshot(mid, true)
          if (error.details.code === 'reading_file_changed') return 'file_changed'
          return
        }
        await loadSnapshot(mid, false)
      }
    },
    retryArchive: async () => {
      if (!activeMeetingId) return
      try {
        await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/files/retry`, {
          method: 'POST',
          body: {},
        })
        await loadSnapshot(activeMeetingId, false)
      } catch (err) {
        notify(err instanceof Error ? err.message : '重试归档保存失败')
      }
    },
    regenerateSummary: async (regenerate: boolean, minutes?: MinutesRunRequest) => {
      if (!activeMeetingId || activeMeetingIdRef.current !== activeMeetingId || routeRef.current !== 'meeting') return
      if (minutes && (minutes.meetingId !== activeMeetingId || !activeSnapshot?.capabilities?.minutes_v2)) return
      const stillHere = () => activeMeetingIdRef.current === activeMeetingId && routeRef.current === 'meeting'
      try {
        const base = `/live/v2/meetings/${encodeURIComponent(activeMeetingId)}`
        await api(base + (minutes ? '/minutes/runs' : '/summary'), {
          method: 'POST',
          body: minutes ? { confirm_resend: minutes.confirmResend, mode: 'draft' } : { regenerate },
        })
        if (!stillHere()) return
        // V2 shows live progress. A separate toast would outlive a quick stop.
        if (!minutes) notify('已触发纪要生成')
        summaryReqSeqRef.current += 1
        summaryInFlightRef.current = null
        setSummaryError(null)
        await loadSnapshot(activeMeetingId, false)
      } catch (err) {
        if (stillHere()) notify(err instanceof Error ? err.message : '触发纪要生成失败')
      }
    },
    mergeAudio: async () => {
      if (!activeMeetingId) return
      try {
        await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/files/merge-audio`, {
          method: 'POST',
          body: {},
        })
        notify('已触发合成完整音频')
        await loadSnapshot(activeMeetingId, false)
      } catch (err) {
        notify(err instanceof Error ? err.message : '触发音频合成失败')
      }
    },
    openRecording: (fileId: string) =>
      activeMeetingId &&
      postNative({ action: 'openMeetingAudio', meetingId: activeMeetingId, fileId }),
    retranscribeRecording: (fileId: string) => {
      if (!activeMeetingId) return
      if (isActiveCaptureState(nativeState?.captureState) && nativeState?.meetingId) {
        notify('当前有会议正在收听或转写，请先暂停或结束后再重新转写历史录音。')
        return
      }
      const session = openImportDialog({
        kind: 'retranscribe',
        meetingId: activeMeetingId,
        title: activeSnapshot?.meeting.title || '本场会议',
        digest: activeSnapshot?.meeting.audio_import?.audio_digest,
      })
      postNative({ action: 'useMeetingAudio', meetingId: activeMeetingId, fileId, requestId: session.requestId })
    },
    loadMoreSearch: () => {
      if (!searchMatch) return
      void runMeetingSearch(
        searchMatch.query,
        searchMatch.result.segments.length,
        searchMatch.result.questions.length,
        true,
      )
    },
    closeFullSearch: () => setFullSearchOpen(false),
  }
  const latestActionsRef = useRef(latestActions)
  latestActionsRef.current = latestActions

  const stableActions = useMemo(
    () => ({
      tryDemo: () => latestActionsRef.current.tryDemo(),
      retryTranscriptGap: () => latestActionsRef.current.retryTranscriptGap(),
      selectSearchSegment: (segId: string) => latestActionsRef.current.selectSearchSegment(segId),
      selectSearchQuestion: (qid: string) => latestActionsRef.current.selectSearchQuestion(qid),
      openFullMeetingSearch: () => latestActionsRef.current.openFullMeetingSearch(),
      retrySnapshot: () => latestActionsRef.current.retrySnapshot(),
      returnToLiveMeeting: (mid: string) => latestActionsRef.current.returnToLiveMeeting(mid),
      meetingTabChange: (tab: MeetingTabKey) => latestActionsRef.current.meetingTabChange(tab),
      selectQuestion: (qid: string | null) => latestActionsRef.current.selectQuestion(qid),
      followLatestChange: (next: boolean) => latestActionsRef.current.followLatestChange(next),
      clearFocusedSegment: () => latestActionsRef.current.clearFocusedSegment(),
      loadOlderSegments: () => latestActionsRef.current.loadOlderSegments(),
      returnToLatestSegments: () => latestActionsRef.current.returnToLatestSegments(),
      inspectSegment: (seg: TranscriptSegment) => latestActionsRef.current.inspectSegment(seg),
      locateSegment: (sid: string) => latestActionsRef.current.locateSegment(sid),
      openQuestionDialog: (
        prefill?: string,
        editQuestion?: QuestionRecord,
        auditPromoteContext?: AuditPromoteContext,
      ) => latestActionsRef.current.openQuestionDialog(prefill, editQuestion, auditPromoteContext),
      summarySubTabChange: (sub: 'summary' | 'claim_audit') =>
        latestActionsRef.current.summarySubTabChange(sub),
      returnToClaimAudit: () => latestActionsRef.current.returnToClaimAudit(),
      overrideSceneGate: () => latestActionsRef.current.overrideSceneGate(),
      runClaimAudit: (confirmReplace: boolean) => latestActionsRef.current.runClaimAudit(confirmReplace),
      claimAuditItemAction: (item: ClaimAuditItem, action: 'ack' | 'dismiss') =>
        latestActionsRef.current.claimAuditItemAction(item, action),
      inspectMinuteSource: (sid: string, rev?: number) =>
        latestActionsRef.current.inspectMinuteSource(sid, rev),
      inspectAuditSource: (sid: string) => latestActionsRef.current.inspectAuditSource(sid),
      retryClaimAuditLoad: () => latestActionsRef.current.retryClaimAuditLoad(),
      openPublicQueryDialog: (q: QuestionRecord) => latestActionsRef.current.openPublicQueryDialog(q),
      questionAction: (q: QuestionRecord, action: 'approve' | 'retry' | 'prioritize' | 'cancel') =>
        latestActionsRef.current.questionAction(q, action),
      memoryEntryAction: (
        entryId: string,
        action: 'only_meeting' | 'forget' | 'irrelevant',
        questionId: string,
      ) => latestActionsRef.current.memoryEntryAction(entryId, action, questionId),
      startListening: () => latestActionsRef.current.startListening(),
      stopListening: () => latestActionsRef.current.stopListening(),
      toggleResearchAutomation: () => latestActionsRef.current.toggleResearchAutomation(),
      retryCoordinator: () => latestActionsRef.current.retryCoordinator(),
      detectionTaskAction: (taskId: string, action: 'retry' | 'dismiss') =>
        latestActionsRef.current.detectionTaskAction(taskId, action),
      runDemo: () => latestActionsRef.current.runDemo(),
      revokeSpeech: () => latestActionsRef.current.revokeSpeech(),
      openPermissionsDialog: () => latestActionsRef.current.openPermissionsDialog(),
      openMeetingInfoDialog: () => latestActionsRef.current.openMeetingInfoDialog(),
      openActivityDialog: () => latestActionsRef.current.openActivityDialog(),
      openEndMeetingDialog: () => latestActionsRef.current.openEndMeetingDialog(),
      openSummaryRevisionDialog: () => latestActionsRef.current.openSummaryRevisionDialog(),
      openSummaryFeedbackDialog: () => latestActionsRef.current.openSummaryFeedbackDialog(),
      openMeetingFolder: () => latestActionsRef.current.openMeetingFolder(),
      openAudioSettings: () => latestActionsRef.current.openAudioSettings(),
      openSpeakerSettings: () => latestActionsRef.current.openSpeakerSettings(),
      openMicrophoneSettings: () => latestActionsRef.current.openMicrophoneSettings(),
      openSystemAudioSettings: () => latestActionsRef.current.openSystemAudioSettings(),
      openSettings: () => latestActionsRef.current.openSettings(),
      openObsidianSettings: () => latestActionsRef.current.openObsidianSettings(),
      openFeishuSettings: () => latestActionsRef.current.openFeishuSettings(),
      focusSegmentOnly: (sid: string) => latestActionsRef.current.focusSegmentOnly(sid),
      openFilePreview: (kind: FilePreview['kind']) => latestActionsRef.current.openFilePreview(kind),
      closeFilePreview: () => latestActionsRef.current.closeFilePreview(),
      downloadTranscript: () => latestActionsRef.current.downloadTranscript(),
      transcriptReading: (action: 'open' | 'retry' | 'retry_original', expectedName?: string) =>
        latestActionsRef.current.transcriptReading(action, expectedName),
      retryArchive: () => latestActionsRef.current.retryArchive(),
      regenerateSummary: (regenerate: boolean, minutes?: MinutesRunRequest) =>
        latestActionsRef.current.regenerateSummary(regenerate, minutes),
      mergeAudio: () => latestActionsRef.current.mergeAudio(),
      openRecording: (fileId: string) => latestActionsRef.current.openRecording(fileId),
      retranscribeRecording: (fileId: string) => latestActionsRef.current.retranscribeRecording(fileId),
      loadMoreSearch: () => latestActionsRef.current.loadMoreSearch(),
      closeFullSearch: () => latestActionsRef.current.closeFullSearch(),
    }),
    [],
  )
  useEffect(() => {
    if (!nativeAvailable || !authed || route !== 'meeting' || !activeMeetingId ||
        activeSnapshot?.meeting.state !== 'active' || (activeSnapshot.meeting.input_kind ?? 'live') !== 'live' ||
        activeSnapshot.meeting.data_scope !== 'real' || snapshotFailed) return
    const requestStart = (event: Event) => {
      const detail = (event as CustomEvent<{ meetingId?: string }>).detail
      const state = nativeStateRef.current
      if (detail?.meetingId !== activeMeetingId || activeMeetingIdRef.current !== activeMeetingId ||
          routeRef.current !== 'meeting') return
      // Synchronously acknowledge even a duplicate while a dialog or
      // native start is pending. The host only reports unhandled commands.
      event.preventDefault()
      if (speechConsentState.open || newMeetingOpen || importSession || !state?.ready || !state.canStart ||
          isActiveCaptureState(state.captureState) || state.captureState === 'stopping' ||
          state === lastLiveStart.current || document.querySelector('[role="dialog"]')) return
      stableActions.startListening()
    }
    window.addEventListener('zsjh-request-start-capture', requestStart)
    return () => window.removeEventListener('zsjh-request-start-capture', requestStart)
  }, [nativeAvailable, authed, route, activeMeetingId, activeSnapshot?.meeting.state, activeSnapshot?.meeting.input_kind,
    activeSnapshot?.meeting.data_scope, snapshotFailed, speechConsentState.open, newMeetingOpen, importSession, stableActions])

  const deepLinkReadScope = activeSnapshot && route === 'meeting' ? {
    meetingId: activeMeetingId,
    page: activeSnapshot.transcript_page,
    segments: visibleSegments,
    available: evidenceReady && !snapshotFailed && ['active', 'ended'].includes(activeSnapshot.meeting.state),
    authGeneration,
    current: evidenceCurrent,
    awaitingRefresh,
    feishuPendingStatus: activeSnapshot.feishu_pending_status,
    feishuPendingByQuestion: activeSnapshot.feishu_pending_by_question,
  } : undefined
  const snapshotReadyForLocate = Boolean(
    route === 'meeting' &&
      activeMeetingId &&
      activeSnapshot?.meeting.id === activeMeetingId &&
      evidenceReady &&
      !snapshotFailed,
  )
  const selectedAnchorSegmentId = (() => {
    if (!selectedCurrentQuestion || !deepLinkReadScope || !deepLinkReadScope.available) return null
    const anchor = validAnchorRef(deepLinkReadScope, selectedCurrentQuestion)
    return anchor && loaded(deepLinkReadScope, anchor) ? anchor.segment_id : null
  })()
  const selectedNormalizedState = selectedCurrentQuestion && deepLinkReadScope
    ? questionPresentation(deepLinkReadScope, selectedCurrentQuestion).state
    : ''
  // Read latest normalized state and loaded anchor from a ref so polling or later
  // manual older-page loads never re-trigger an already-consumed locate request.
  const latestLocatePayloadRef = useRef<{ state: string; anchorSegmentId: string | null }>({
    state: '',
    anchorSegmentId: null,
  })
  latestLocatePayloadRef.current = {
    state: selectedNormalizedState,
    anchorSegmentId: selectedAnchorSegmentId,
  }

  // Deep link or search jump consumes questionLocateSeq strictly once when the target snapshot is ready.
  useEffect(() => {
    if (
      !snapshotReadyForLocate ||
      !selectedQuestionId ||
      questionLocateSeq === 0 ||
      handledLocateSeqRef.current === questionLocateSeq
    ) {
      return
    }
    handledLocateSeqRef.current = questionLocateSeq
    const { state, anchorSegmentId } = latestLocatePayloadRef.current
    if (state) {
      setQueueFilter((prev) => (matchesQuestionTab(state, prev) ? prev : 'all'))
    }
    if (anchorSegmentId) {
      setFollowLatest(false)
      setFocusedSegmentId(anchorSegmentId)
      setFocusRequestSeq((n) => n + 1)
    }
  }, [
    snapshotReadyForLocate,
    activeMeetingId,
    selectedQuestionId,
    questionLocateSeq,
  ])

  const feishuConfirmation = feishuConfirmationNotice(isOwner, home?.feishu_needs_confirmation)

  if (!authed) {
    if (authLoading || bootstrapRef.current?.isDesktopBootstrap) {
      return (
        <div className="h-full flex items-center justify-center bg-[var(--surface)] text-[13.5px] text-[var(--muted)]">
          {desktopRetired.current ? '本机工作区连接已失效，请重新连接。' : '正在连接本机工作区…'}
        </div>
      )
    }
    return <LoginView error={loginError} loading={authLoading} onSubmit={handleManualLogin} />
  }

  const detectionPending = !!activeSnapshot && (!evidenceReady || pendingControls.has(activeMeetingId))

  const knownMeetings = home?.meetings ?? EMPTY_MEETINGS
  const wizard = setup?.wizard_enabled && nativeState
  const checks = setup?.checks_enabled && nativeState
  const captureIssue = checks && (checks.captureProblem || checks.captureFinish === 'failed')
  const interrupted = checks && !checks.routeRequiresConsent && transcriptionInterrupted(checks)
  const openGuide = (page: Entry['page']) => {
    if (!setup) return
    setPreparation({page, mode:page === 'checks' ? nativeState?.audioSource ?? setup.progress.mode : setup.progress.mode})
  }
  const demo = wizard ? () => openGuide('example') : isOwner && nativeAvailable && !setup
    ? () => { void readiness.refresh().then(result => {
      if (result?.wizard_enabled) setPreparation({page:'example',mode:result.progress.mode})
      else notify('首次使用状态暂不可用，请稍后重试。')
    }) } : stableActions.tryDemo
  const showWelcome = wizard && setup.new_workspace && !setup.progress.deferred && !homeRefreshFailed
  const prepareAction = (mode: Mode) => {
    if ((!checks && !(wizard && handoff)) || !setup || !nativeState) return null
    const engine = speechState(mode, nativeState, serviceSettings)
    const changed = handoff && preparationKey(mode, nativeState, serviceSettings, setup.output_root) !== handoff.key
    const issue = readiness.failed ? '无法确认当前准备状态' : isOccupied(nativeState) ? '请先停止收听或导入' : !engine.installed ? engine.name + ' 未就绪'
      : setup.storage_status !== 'unchecked' ? '请核对保存位置' : changed ? '选择已变化，请重新检查' : ''
    if (!issue) return null
    return <div className="prep-between text-[12.5px]">
      <span>{issue}</span>
      <button type="button" className="prep-link" onClick={() => {
        setPreparation({
          page: checks ? 'checks' : 'source', mode, source: mode === 'file' ? 'import' : 'start',
          selection: mode === 'file' ? importSession?.requestId : undefined,
          previous: undefined,
        })
        // A new inspection supersedes the previous result, even if cancelled.
        if (handoff) setHandoff({mode:handoff.mode, key:''})
      }}>
        处理</button>
    </div>
  }
  const knownMaterials = home?.materials ?? EMPTY_MATERIALS

  const permissionsDialogOpen = Boolean(activeSnapshot && permissionTarget === activeMeetingId)
  const questionTarget = questionDialogState.meetingId || activeMeetingId
  const questionMeeting = activeSnapshot && questionTarget === activeSnapshot.meeting.id
    ? activeSnapshot.meeting
    : knownMeetings.find(meeting => meeting.id === questionTarget)
  const questionDialogOpen =
    questionDialogState.open && questionMeeting?.mode !== 'demo' &&
    (!questionDialogState.editing ||
      canActOnQuestion(questionDialogState.meetingId || '', questionDialogState.editing)) &&
    (!questionDialogState.auditPromoteContext ||
      (authed &&
        isOwner &&
        canRequestAuditModel &&
        Boolean(activeSnapshot?.meeting.claim_audit) &&
        questionDialogState.meetingId === activeMeetingId &&
        route === 'meeting'))
  const searchQueryDialogOpen = Boolean(
    publicQueryTarget && canActOnQuestion(activeMeetingId || '', publicQueryTarget),
  )

  const homeCaps = home?.capabilities
  const settingsCaps = serviceSettings?.capabilities
  const settingsRev =
    typeof serviceSettings?.revision === 'number'
      ? serviceSettings.revision
      : typeof settingsCaps?.settings_revision === 'number'
        ? settingsCaps.settings_revision
        : -1
  const homeRev = typeof homeCaps?.settings_revision === 'number' ? homeCaps.settings_revision : null
  const useSettingsCaps = Boolean(settingsCaps && homeRev !== null && settingsRev > homeRev)
  const effectiveModelEnabled = useSettingsCaps ? settingsCaps?.model_enabled : homeCaps?.model_enabled
  const effectiveSearchEnabled = useSettingsCaps ? settingsCaps?.search_enabled : homeCaps?.search_enabled
  const effectiveRecipient = effectiveModelEnabled
    ? useSettingsCaps && settingsCaps?.model_consent !== undefined
      ? settingsCaps.model_consent
      : homeCaps?.model_consent
    : undefined
  const effectiveSearchRecipient = effectiveSearchEnabled
    ? useSettingsCaps && settingsCaps?.search_consent !== undefined
      ? settingsCaps.search_consent
      : homeCaps?.search_consent
    : undefined
  const homeDefaults = homeCaps?.meeting_defaults
  const settingsDefaults = serviceSettings?.meeting_defaults
  const settingsUpdatedAt = settingsDefaults?.updated_at ?? 0
  const homeUpdatedAt = homeDefaults?.updated_at ?? 0
  const homeNewerByRev = homeRev !== null && settingsRev >= 0 && homeRev > settingsRev
  const sameTimestampSettingsChanged =
    Boolean(homeDefaults && settingsDefaults) &&
    !homeNewerByRev &&
    settingsUpdatedAt === homeUpdatedAt &&
    (Boolean(settingsDefaults?.model_recipient_changed) !== Boolean(homeDefaults?.model_recipient_changed) ||
      Boolean(settingsDefaults?.search_recipient_changed) !== Boolean(homeDefaults?.search_recipient_changed) ||
      Boolean(settingsDefaults?.model) !== Boolean(homeDefaults?.model) ||
      Boolean(settingsDefaults?.search) !== Boolean(homeDefaults?.search))
  const latestMode =
    homeDefaults && settingsDefaults
      ? settingsUpdatedAt > homeUpdatedAt ||
        (settingsDefaults.configured && !homeDefaults.configured) ||
        sameTimestampSettingsChanged
        ? settingsDefaults
        : homeDefaults
      : settingsDefaults ?? homeDefaults ?? null
  const homePost = homeDefaults?.post_minutes
  const settingsPost = settingsDefaults?.post_minutes
  // Before the first save the suggestion belongs to the effective meeting mode.
  const latestPost =
    homePost && settingsPost && !homePost.configured && !settingsPost.configured
      ? latestMode?.post_minutes
      : homeNewerByRev || !settingsPost || (homePost?.updated_at ?? 0) > (settingsPost.updated_at ?? 0)
        ? homePost
        : settingsPost
  const latestMeetingDefaults =
    latestMode && latestPost ? { ...latestMode, post_minutes: latestPost } : latestMode

  const directStartPlan = (() => {
    if (
      !authed ||
      !isOwner ||
      displayShared ||
      homeRefreshFailed ||
      !home ||
      !serviceSettings ||
      handoff ||
      showWelcome ||
      Boolean(preparation) ||
      newMeetingOpen
    ) {
      return null
    }
    if (nativeAvailable && (!nativeState?.ready || !setup || readiness.failed)) {
      return null
    }
    if (knownMeetings.some((m) => m.state === 'active' && m.input_kind !== 'audio_file')) {
      return null
    }
    if (
      nativeState &&
      (isActiveCaptureState(nativeState.captureState) ||
        nativeState.captureState === 'stopping' ||
        isOccupied(nativeState))
    ) {
      return null
    }
    if (
      !latestMeetingDefaults?.configured ||
      latestMeetingDefaults.model_recipient_changed ||
      latestMeetingDefaults.search_recipient_changed
    ) {
      return null
    }
    const modelOk = Boolean(
      latestMeetingDefaults.model &&
        effectiveRecipient?.recipient_id &&
        latestMeetingDefaults.model_recipient === effectiveRecipient.recipient_id,
    )
    if (latestMeetingDefaults.model && !modelOk) return null
    const searchOk = Boolean(
      modelOk &&
        latestMeetingDefaults.search &&
        effectiveSearchRecipient?.recipient_id &&
        latestMeetingDefaults.search_recipient === effectiveSearchRecipient.recipient_id,
    )
    if (latestMeetingDefaults.search && !searchOk) return null
    const post = latestMeetingDefaults.post_minutes
    const firstPost = Boolean(post?.recipient && (!post.configured || post.changed))
    if (firstPost) return null
    const postEnabled = Boolean(post?.recipient && (post.enabled || post.suggested))
    const audioSource: AudioSourceKind =
      latestMeetingDefaults.audio_source || nativeState?.audioSource || 'system'
    const sources = audioSource === 'both' ? ['system', 'microphone'] : [audioSource]
    const speechScope = computeSpeechUploadScope(serviceSettings, 'live', sources, liveSpeechProvider)
    if (speechScope.requiresConsent || cloudSettingsMissing(serviceSettings, speechScope)) {
      return null
    }
    if (
      nativeAvailable &&
      ((speechScope.provider === 'qwen_local' &&
        nativeState?.qwenModel?.status &&
        nativeState.qwenModel.status !== 'installed') ||
        (speechScope.provider !== 'qwen_local' && nativeState?.modelState === 'downloadable'))
    ) {
      return null
    }
    if (prepareAction(audioSource) !== null) return null
    const useAutoSummary = !post && modelOk && (latestMeetingDefaults.auto_summary ?? true)
    const summaryLabel = SPEECH_SOURCE_LABELS[audioSource] || audioSource
    const providerLabel = SPEECH_PROVIDER_LABELS[speechScope.provider] || '本机识别'
    const modeSuffix = modelOk
      ? useAutoSummary || postEnabled
        ? ' · 会后纪要'
        : ' · 智能辅助'
      : postEnabled
        ? ' · 会中仅本机'
        : ' · 仅本机'
    return {
      audioSource,
      allowResearch: modelOk,
      modelRecipient: modelOk ? effectiveRecipient?.recipient_id : undefined,
      allowSearch: searchOk,
      searchRecipient: searchOk ? effectiveSearchRecipient?.recipient_id : undefined,
      autoSummary: useAutoSummary,
      postMinutes: post?.recipient
        ? {
            version: post.version,
            enabled: postEnabled,
            recipient: postEnabled ? post.recipient : null,
          }
        : undefined,
      summary: `${summaryLabel} · ${providerLabel}${modeSuffix}`,
    }
  })()

  const handlePrimaryStartMeeting = async () => {
    if (!directStartPlan) {
      handleOpenNewMeeting()
      return
    }
    if (directStartBusyRef.current) return
    directStartBusyRef.current = true
    setDirectStartBusy(true)
    liveStartGeneration.current += 1
    newMeetingAttempt.current = {}
    setMeetingCreated(false)
    const now = new Date()
    const pad = (n: number) => String(n).padStart(2, '0')
    const defaultTitle = `会议 ${pad(now.getMonth() + 1)}/${pad(now.getDate())} ${pad(now.getHours())}:${pad(now.getMinutes())}`
    try {
      await handleStartMeeting({
        title: defaultTitle,
        dataScope: 'real',
        audioSource: directStartPlan.audioSource,
        allowResearch: directStartPlan.allowResearch,
        modelRecipient: directStartPlan.modelRecipient,
        allowSearch: directStartPlan.allowSearch,
        searchRecipient: directStartPlan.searchRecipient,
        autoSummary: directStartPlan.autoSummary,
        ...(directStartPlan.postMinutes ? { postMinutes: directStartPlan.postMinutes } : {}),
        saveAsDefault: false,
        speechScope: null,
      })
    } catch (err) {
      notify(err instanceof Error ? err.message : '一键开始会议失败，请核对本场设置')
      handleOpenNewMeeting()
    } finally {
      directStartBusyRef.current = false
      setDirectStartBusy(false)
    }
  }

  async function executeConfirmEndMeeting() {
    if (!activeMeetingId) return
    const targetMid = activeMeetingId
    const preemptedByFocusOrSelection =
      endPreemptAutoJumpRef.current || sampleEndPreemptFocusOrSelection()
    endPreemptAutoJumpRef.current = false
    const snapMeeting = activeSnapshot?.meeting
    const summaryCapable = Boolean(
      snapMeeting?.post_minutes_enabled ||
        (snapMeeting?.permissions?.model && snapMeeting?.permissions?.auto_summary !== false) ||
        (snapMeeting && hasStandaloneMinutes(snapMeeting)),
    )
    const shouldAutoShowMinutes = Boolean(
      routeRef.current === 'meeting' &&
        activeMeetingIdRef.current === targetMid &&
        meetingTab === 'transcript' &&
        followLatest &&
        !showingOlderPage &&
        !focusedSegmentId &&
        !fullSearchOpen &&
        !searchQuery.trim() &&
        !preemptedByFocusOrSelection &&
        summaryCapable,
    )

    const current = nativeStateRef.current
    const endEpoch =
      current?.meetingId === targetMid && current.inputKind === 'live'
        ? current.captureEpoch ?? undefined
        : undefined
    await stopNativeCaptureAndWait(targetMid, endEpoch)
    let endedMeeting: Partial<MeetingRecord> | null = null
    try {
      endedMeeting = await api<MeetingRecord>(
        `/live/v2/meetings/${encodeURIComponent(targetMid)}/controls`,
        {
          method: 'POST',
          body: { action: 'end', capture_epoch: endEpoch },
        },
      )
    } catch (err) {
      const unknownOutcome =
        !(err instanceof ApiError) || err.status === 0 || err.status === 408
      if (!unknownOutcome) throw err
      let verifiedEnded: Partial<MeetingRecord> | null = null
      try {
        const snap = await api<{ meeting?: Partial<MeetingRecord> }>(
          `/live/v2/meetings/${encodeURIComponent(targetMid)}/snapshot`,
          { fresh: true },
        )
        if (snap?.meeting?.state === 'ended') verifiedEnded = snap.meeting
      } catch {
        throw err
      }
      if (!verifiedEnded) throw err
      endedMeeting = verifiedEnded
    }
    const archiveFailed =
      endedMeeting?.base_files?.transcript?.state === 'save_failed' ||
      endedMeeting?.base_files?.summary?.state === 'save_failed'
    if (
      shouldAutoShowMinutes &&
      routeRef.current === 'meeting' &&
      activeMeetingIdRef.current === targetMid
    ) {
      navigateTo('meeting', targetMid, { meetingTab: 'summary' })
    }
    notify(
      archiveFailed
        ? '会议已结束，本地归档文件待补写'
        : nativeStateRef.current?.captureFinish === 'pending_review' &&
            nativeStateRef.current.captureFinishMeetingId === targetMid
          ? '会议已结束，部分录音待核验'
          : '会议已结束并开始整理归档',
    )
    try {
      await Promise.all([loadHome(), loadSnapshot(targetMid, false)])
    } catch {
      notify('会议已结束；列表刷新稍后自动恢复')
    }
  }

  return (
    <div
      id="workspace"
      className="h-full w-full flex gap-2.5 p-2.5 overflow-hidden bg-[var(--canvas)] text-[var(--text)]"
    >
      <GlassStyles />
      {/* Mandatory DesktopHost.swift DOM contract */}
      <MeetingSelectOptions meetings={knownMeetings} activeMeetingId={activeMeetingId} />

      <Sidebar
        collapsed={sidebarCollapsed}
        onToggleCollapsed={handleToggleSidebarCollapsed}
        route={route}
        activeMeetingId={activeMeetingId}
        isOwner={isOwner}
        appVersion={appVersion}
        meetings={knownMeetings}
        recentIds={recentIds}
        nativeState={nativeState}
        serverOffsetMs={serverOffsetMs}
        onNavigate={navigateTo}
        onOpenNewMeeting={() => void handlePrimaryStartMeeting()}
        onCustomizeNewMeeting={handleOpenNewMeeting}
        directStartSummary={directStartPlan?.summary ?? null}
        directStartBusy={directStartBusy}
        onOpenImportAudio={openFreshImportDialog}
        displayShared={displayShared}
      />

      <div className="flex-1 min-w-0 min-h-0 flex flex-col rounded-[16px] border border-[var(--line)] bg-[var(--surface)] shadow-[0_1px_3px_rgba(15,23,42,0.04),0_8px_24px_rgba(15,23,42,0.03)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.05)] overflow-hidden">
        <TopBar
          route={route}
          meeting={activeSnapshot?.meeting ?? null}
          effectiveTheme={effectiveTheme}
          themePreference={themePref}
          layout={layoutPref}
          nativeState={nativeState}
          searchQuery={searchQuery}
          searchInputRef={searchInputRef}
          meetingSearchResult={activeMeetingSearchResult}
          meetingSearchLoading={meetingSearchLoading}
          meetingSearchOpen={meetingSearchOpen}
          onSearchChange={setSearchQuery}
          onSearchOpenChange={setMeetingSearchOpen}
          onSelectSearchSegment={stableActions.selectSearchSegment}
          onSelectSearchQuestion={stableActions.selectSearchQuestion}
          onOpenFullMeetingSearch={stableActions.openFullMeetingSearch}
          onBackToMeetings={handleBackToMeetings}
          onLayoutChange={handleLayoutChange}
          onToggleTheme={handleToggleTheme}
          onOpenUpdateSettings={handleOpenUpdateSettings}
          onSelectAudioSource={handleSelectAudioSource}
          displayShared={displayShared}
          onToggleDisplayShared={isOwner ? handleToggleDisplayShared : undefined}
          flowTargetMeeting={isOwner ? flowTargetMeeting : null}
          isControllingBackgroundRecording={isControllingBackgroundRecording}
          liveSpeechProvider={liveSpeechProvider}
          modelRecipientName={
            home?.capabilities?.model_consent?.name ||
            serviceSettings?.model?.name ||
            undefined
          }
          modelRecipientUrl={
            home?.capabilities?.model_consent?.base_url ||
            serviceSettings?.model?.base_url ||
            undefined
          }
          searchEnabled={Boolean(
            home?.capabilities?.search_enabled ?? serviceSettings?.search?.enabled,
          )}
          localOnlyNativeSwitch={effectiveFlowNativeSwitch}
          localOnlyBackendStatus={effectiveFlowBackendStatus}
          pendingLocalOnlySwitchMeetingId={pendingLocalOnlySwitchMeetingId}
          localOnlyActionBusy={localOnlyActionBusy}
          onSwitchToLocalOnly={handleSwitchToLocalOnly}
          onReverifyLocalOnly={handleReverifyLocalOnly}
          onResumeFromLocalOnly={handleResumeFromLocalOnly}
        />

        <NativeRecoveryBanner nativeState={nativeState} />
        {checks && route === 'meeting' && (captureIssue || interrupted) &&
          (checks.meetingId || checks.captureFinishMeetingId || checks.lastMeetingId) === activeMeetingId &&
          !(activeSnapshot?.meeting.id === activeMeetingId &&
            activeSnapshot.meeting.state === 'active' &&
            (nativeState?.captureState === 'error' || Boolean(activeSnapshot.meeting.capture?.interrupted_code))) && (
          <section role="alert" className="prep-between mx-5 mt-2 px-4 py-2 rounded-xl bg-[var(--danger-bg)] text-[var(--danger)] text-[13px]">
            <span>{captureIssue ? '收听或保存异常，请核对最后一段转写和录音状态。' : '实时文字暂停。请先确认录音保存状态，结束后可用已保存的音频补转。'}</span>
            <button type="button" className="prep-link" onClick={() => setPreparation({
              page:'checks', mode:checks.inputKind === 'audio_file' ? 'file' : checks.audioSource ?? 'microphone',
              detail:captureIssue ? 'recording' : 'speech',
            })}>运行检查</button>
          </section>
        )}

        {feishuConfirmation && !(route === 'settings' && settingsTab === 'feishu') && (
          <div
            id="feishu-confirmation-banner"
            data-feishu-confirmation={feishuConfirmation.kind}
            role="status"
            className={`mx-5 mt-2.5 rounded-[12px] border px-4 py-2.5 flex flex-wrap items-center justify-between gap-3 text-[12.5px] shrink-0 ${
              feishuConfirmation.kind === 'system_cannot_send'
                ? 'border-[var(--danger-line)] bg-[var(--danger-bg)]'
                : 'border-[var(--warning-line)] bg-[var(--warning-bg)]'
            }`}
          >
            <div className="min-w-0 flex-1 space-y-0.5">
              <div
                className={`flex items-center gap-1.5 font-semibold ${
                  feishuConfirmation.kind === 'system_cannot_send'
                    ? 'text-[var(--danger)]'
                    : 'text-[var(--warning)]'
                }`}
              >
                <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                <span>{feishuConfirmation.title}</span>
              </div>
              <p className="text-[12px] text-[var(--body-ink)] leading-snug">
                {feishuConfirmation.detail}
              </p>
            </div>
            <button
              type="button"
              onClick={() => navigateTo('settings', 'feishu')}
              className="mac-btn-secondary !h-[28px] !px-3 text-[12px] shrink-0"
            >
              {feishuConfirmation.actionLabel}
            </button>
          </div>
        )}

        <main id="main" className="flex-1 min-h-0 overflow-hidden">
          {route === 'meetings' && (
            <MeetingsView
              welcome={showWelcome && <section className="prep-welcome">
                <img src="/static/vera-icon.png" width="54" height="54" alt="Vera"/>
                <h2>会议结束了，记忆还在。</h2>
                <p>用两段示例原话核对预算变化。无需权限、模型或密钥。</p>
                <div className="prep-actions">
                  <button className="mac-btn-primary" onClick={demo}>体验示例会议</button>
                  <button className="mac-btn-secondary" onClick={() => openGuide('source')}>直接准备会议</button>
                  <button className="prep-link" onClick={() => readiness.save({...setup.progress,deferred:true})}>稍后</button>
                </div>
              </section>}
              meetings={knownMeetings}
              deletionStatus={home?.deletion_status}
              isOwner={isOwner}
              searchQuery={deferredSearchQuery}
              refreshFailed={homeRefreshFailed}
              effectiveTheme={effectiveTheme}
              serverOffsetMs={serverOffsetMs}
              onRetryRefresh={handleRetryHomeRefresh}
              onOpenMeeting={handleOpenMeeting}
              onOpenNewMeeting={() => void handlePrimaryStartMeeting()}
              onCustomizeNewMeeting={handleOpenNewMeeting}
              directStartSummary={directStartPlan?.summary ?? null}
              onOpenImportAudio={openFreshImportDialog}
              onTryDemo={demo}
              onOpenFirstSetup={wizard ? () => openGuide(setup.progress.step) : handleOpenFirstSetup}
              onRenameMeeting={setRenameTarget}
              onDeleteMeeting={setDeleteTarget}
              onSaveDeletedOriginal={handleSaveDeletedOriginal}
            />
          )}

          {route === 'materials' && (
            <Suspense fallback={<div className="h-full flex items-center justify-center text-[13px] text-[var(--muted)]">正在加载…</div>}>
              <MaterialsView
                meetings={knownMeetings}
                materials={knownMaterials}
                searchQuery={deferredSearchQuery}
                fetchArtifact={fetchArtifact}
                onOpenInMeeting={handleOpenMaterialInMeeting}
              />
            </Suspense>
          )}

          {route === 'meeting' && (
            <MeetingView
              speakerProfilesAvailable={home?.capabilities?.speaker_profiles_review===true && !homeRefreshFailed}
              speakerLocalAvailable={home?.capabilities?.speaker_local_available===true && !homeRefreshFailed}
              localApi={api}
              consumeBootPrefetchedMinutes={consumeBootPrefetchedMinutes}
              snapshot={activeSnapshot}
              loading={Boolean(activeMeetingId) && !activeSnapshot && !snapshotFailed}
              snapshotFailed={snapshotFailed}
              detectionPending={detectionPending}
              onRetrySnapshot={stableActions.retrySnapshot}
              isOwner={isOwner}
              nativeAvailable={nativeAvailable}
              nativeState={nativeState}
              backgroundLiveMeeting={backgroundLiveMeeting}
              onReturnToLiveMeeting={stableActions.returnToLiveMeeting}
              liveSpeechProvider={liveSpeechProvider}
              fileSpeechProvider={fileSpeechProvider}
              layout={layoutPref}
              effectiveTheme={effectiveTheme}
              serverOffsetMs={serverOffsetMs}
              meetingTab={meetingTab}
              detailTab={detailTab}
              queueFilter={queueFilter}
              selectedQuestionId={selectedQuestionId}
              questionLocateSeq={questionLocateSeq}
              summaryContent={activeSummaryContent}
              summaryLoading={summaryLoading}
              summaryLoadError={activeSummaryError?.message ?? null}
              onRetrySummaryLoad={handleRetrySummaryLoad}
              filePreviewKind={activeFilePreview?.kind ?? null}
              filePreviewContent={activeFilePreview?.content ?? null}
              filePreviewLoading={activeFilePreview?.status === 'loading'}
              filePreviewFailed={activeFilePreview?.status === 'failed'}
              segments={visibleSegments}
              hasMoreOlder={hasMoreOlder}
              showingOlderPage={showingOlderPage}
              loadingOlder={loadingOlder}
              followLatest={followLatest}
              focusedSegmentId={focusedSegmentId}
              focusRequestSeq={focusRequestSeq}
              fullSearchOpen={fullSearchOpen}
              searchQuery={deferredSearchQuery}
              searchFilter={searchFilter}
              searchResult={searchPage}
              searchPayload={searchMatch}
              searchLoading={meetingSearchLoading}
              syncStatus={syncStatus}
              onRetryTranscriptGap={gapNeedsRetry ? stableActions.retryTranscriptGap : undefined}
              onMeetingTabChange={stableActions.meetingTabChange}
              onDetailTabChange={setDetailTab}
              onQueueFilterChange={setQueueFilter}
              onSelectQuestion={stableActions.selectQuestion}
              onFollowLatestChange={stableActions.followLatestChange}
              onClearFocusedSegment={stableActions.clearFocusedSegment}
              onLoadOlderSegments={stableActions.loadOlderSegments}
              onReturnToLatestSegments={stableActions.returnToLatestSegments}
              onInspectSegment={stableActions.inspectSegment}
              authGeneration={authGenRef.current}
              awaitingRefresh={awaitingRefresh}
              questionFeedback={questionFeedback?.message}
              onEvidenceDenied={denyEvidenceAccess}
              evidenceCurrent={evidenceCurrent}
              onLocateSegment={stableActions.locateSegment}
              onAddUtterance={handleAddUtterance}
              onOpenQuestionDialog={stableActions.openQuestionDialog}
              summarySubTab={summarySubTab}
              onSummarySubTabChange={stableActions.summarySubTabChange}
              claimAuditDoc={claimAuditDoc?.meeting_id === activeMeetingId ? claimAuditDoc : null}
              claimAuditLoading={claimAuditLoading}
              claimAuditError={claimAuditError}
              returnToClaimAuditVisible={returnToClaimAudit && meetingTab === 'transcript'}
              onReturnToClaimAudit={stableActions.returnToClaimAudit}
              onOverrideSceneGate={stableActions.overrideSceneGate}
              onRunClaimAudit={stableActions.runClaimAudit}
              onClaimAuditItemAction={stableActions.claimAuditItemAction}
              onInspectMinuteSource={stableActions.inspectMinuteSource}
              onInspectAuditSource={stableActions.inspectAuditSource}
              onRetryClaimAuditLoad={stableActions.retryClaimAuditLoad}
              onNotify={notify}
              onOpenPublicQueryDialog={stableActions.openPublicQueryDialog}
              onQuestionAction={stableActions.questionAction}
              onMemoryEntryAction={stableActions.memoryEntryAction}
              onSelectAudioSource={handleSelectAudioSource}
              onStartListening={stableActions.startListening}
              onStopListening={stableActions.stopListening}
              onToggleResearchAutomation={stableActions.toggleResearchAutomation}
              onRetryCoordinator={stableActions.retryCoordinator}
              onDetectionTaskAction={stableActions.detectionTaskAction}
              onRunDemo={stableActions.runDemo}
              onRevokeSpeech={stableActions.revokeSpeech}
              onOpenPermissionsDialog={stableActions.openPermissionsDialog}
              onOpenMeetingInfoDialog={stableActions.openMeetingInfoDialog}
              onOpenActivityDialog={stableActions.openActivityDialog}
              onOpenEndMeetingDialog={stableActions.openEndMeetingDialog}
              onOpenSummaryRevisionDialog={stableActions.openSummaryRevisionDialog}
              onOpenSummaryFeedbackDialog={stableActions.openSummaryFeedbackDialog}
              onOpenMeetingFolder={stableActions.openMeetingFolder}
              onOpenAudioSettings={stableActions.openAudioSettings}
              onOpenSpeakerSettings={stableActions.openSpeakerSettings}
              onOpenMicrophoneSettings={stableActions.openMicrophoneSettings}
              onOpenSystemAudioSettings={stableActions.openSystemAudioSettings}
              onOpenSettings={stableActions.openSettings}
              minutesEdits={minutesEdits}
              onOpenObsidianSettings={stableActions.openObsidianSettings}
              onOpenFeishuSettings={stableActions.openFeishuSettings}
              onFocusSegmentOnly={stableActions.focusSegmentOnly}
              onOpenFilePreview={stableActions.openFilePreview}
              onCloseFilePreview={stableActions.closeFilePreview}
              onDownloadTranscript={stableActions.downloadTranscript}
              readingEvidenceReady={evidenceReady && !snapshotFailed}
              onTranscriptReading={stableActions.transcriptReading}
              onRetryArchive={stableActions.retryArchive}
              onRegenerateSummary={stableActions.regenerateSummary}
              onMergeAudio={stableActions.mergeAudio}
              onOpenRecording={stableActions.openRecording}
              onRetranscribeRecording={stableActions.retranscribeRecording}
              onContinueImport={handleContinueImport}
              onRestartImport={handleRestartImportFromMeeting}
              onSearchFilterChange={setSearchFilter}
              onLoadMoreSearch={stableActions.loadMoreSearch}
              onCloseFullSearch={stableActions.closeFullSearch}
              displayShared={displayShared}
              onExitDisplayShared={handleExitDisplayShared}
              onOpenTranscriptSource={(mid, sid) =>
                setSourceDialogState({ open: true, meetingId: mid, segmentId: sid })
              }
              localOnlyActive={viewedMeetingLocalOnlyActive}
            />
          )}

          {route === 'vera' && isOwner && (
            <Suspense fallback={<div className="h-full flex items-center justify-center text-[13px] text-[var(--muted)]">正在加载…</div>}>
              <VeraChatView
                allowLocalVault={false}
                api={api}
                meetings={knownMeetings}
                initialSessionId={veraSessionId || null}
                onNotify={notify}
                onOpenSettingsAI={() => navigateTo('settings', 'ai')}
                onOpenTranscriptSource={(mid, sid) =>
                  setSourceDialogState({ open: true, meetingId: mid, segmentId: sid })
                }
                onOpenSummaryRevision={(mid, anchor) =>
                  setSummaryRevState({ open: true, meetingId: mid, anchor })
                }
                onOpenAnswerFeedback={({ meetingId, sessionId, turnId, sourceMeetingId }) =>
                  setMemoryFeedbackTarget({
                    meetingId,
                    surface: 'answer',
                    sessionId,
                    turnId,
                    sourceMeetingId,
                  })
                }
                onOpenManualQuestion={(mid, prefill) =>
                  setQuestionDialogState({ open: true, meetingId: mid, prefill, editing: null })
                }
                displayShared={displayShared}
                onExitDisplayShared={handleExitDisplayShared}
              />
            </Suspense>
          )}

          {route === 'guide' && (
            <Suspense fallback={<div className="h-full flex items-center justify-center text-[13px] text-[var(--muted)]">正在加载…</div>}>
              <GuideView
                onOpenFirstSetup={() => navigateTo('settings', 'start')}
                onStartMeeting={handleOpenNewMeeting}
                onImportAudio={openFreshImportDialog}
                onTryDemo={demo}
              />
            </Suspense>
          )}

          {route === 'settings' && (
            <Suspense fallback={<div className="h-full flex items-center justify-center text-[13px] text-[var(--muted)]">正在加载…</div>}>
              <SettingsView
                readinessActions={((wizard && settingsTab === 'start') || readiness.failed || readiness.saveFailed) ? (
                  <div className="prep-actions">
                    {wizard && settingsTab === 'start' && (
                      <>
                        <button className="mac-btn-primary" onClick={() => openGuide(setup.progress.step)}>
                          {setup.progress.step === 'welcome' ? '开始首次引导' : '继续准备会议'}
                        </button>
                        <button className="prep-link" onClick={demo}>体验示例会议</button>
                      </>
                    )}
                    {readiness.failed && <button className="prep-link" onClick={() => void readiness.refresh()}>重新读取准备状态</button>}
                    {readiness.saveFailed && <span role="alert">引导进度未保存</span>}
                  </div>
                ) : undefined}
                onOpenChecks={checks ? () => openGuide('checks') : undefined}
                api={api}
                speakerCleanup={home?.capabilities?.speaker_cleanup_available===true && nativeAvailable && isOwner && !homeRefreshFailed ? {scope:authGeneration,current:()=>authGenRef.current===authGeneration&&routeRef.current==='settings'}:undefined}
                speakerProfiles={home?.capabilities?.speaker_profiles_review === true && nativeAvailable && isOwner && !homeRefreshFailed ? {scope:authGeneration, current:()=>authGenRef.current===authGeneration && routeRef.current==='settings'} : undefined}
                speakerLocalAvailable={home?.capabilities?.speaker_local_available === true && nativeAvailable && isOwner && !homeRefreshFailed}
                speakerLocalEnabled={home?.capabilities?.speaker_local_enabled === true}
                minutesV2Enabled={home?.capabilities?.minutes_v2 === true && !homeRefreshFailed}
                minutesAuthGeneration={authGeneration}
                onSpeakerLocalSettingsChanged={() => {
                  void loadHome().catch(() => setHomeRefreshFailed(true))
                }}
                activeTab={settingsTab}
                isOwner={isOwner}
                nativeAvailable={nativeAvailable}
                nativeState={nativeState}
                effectiveTheme={effectiveTheme}
                themePreference={themePref}
                layoutPreference={layoutPref}
                densityPreference={densityPref}
                storageRefreshSeq={storageRefreshSeq}
                settings={serviceSettings}
                onTabChange={(tab) => navigateTo('settings', tab)}
                onSettingsUpdated={(next) => {
                  setServiceSettings(next)
                  void loadHome().catch(() => setHomeRefreshFailed(true))
                }}
                onReloadSettings={async () => {
                  await Promise.all([loadSettings(), loadHome().catch(() => setHomeRefreshFailed(true))])
                }}
                onFeishuSettingsSaved={() => {
                  void loadHome().catch(() => setHomeRefreshFailed(true))
                }}
                onThemePreferenceChange={handleThemeChange}
                onLayoutPreferenceChange={handleLayoutChange}
                onDensityPreferenceChange={handleDensityChange}
                onOpenTranscriptSource={(mid, sid) =>
                  setSourceDialogState({ open: true, meetingId: mid, segmentId: sid })
                }
                onOpenSummaryRevision={(mid, anchor) =>
                  setSummaryRevState({ open: true, meetingId: mid, anchor })
                }
                displayShared={displayShared}
                onExitDisplayShared={handleExitDisplayShared}
                onStartNewMeeting={handleOpenNewMeeting}
              />
            </Suspense>
          )}
        </main>
      </div>

      {/* All 15 Dialogs — mounted only when open to avoid idle root-render overhead */}
      {newMeetingOpen && (
        <StartMeetingDialog
          readinessAction={prepareAction}
          syntheticSpeaker={nativeAvailable&&isOwner&&!homeRefreshFailed&&home?.capabilities?.speaker_live_match_create===true}
          open={newMeetingOpen}
          created={meetingCreated}
          inputVersion={speechInputs.live}
          meetingDefaults={latestMeetingDefaults}
          recipient={effectiveRecipient}
          searchRecipient={effectiveSearchRecipient}
          effectiveTheme={effectiveTheme}
          onOpenChange={open => {
            if (liveStartGeneration.current !== newMeetingGeneration) return
            if (!open) {
              liveStartGeneration.current++
              const attempt = newMeetingAttempt.current
              if (attempt.meeting || attempt.creating) {
                notify(attempt.creating ? '若会议已经创建，将保留在会议列表。'
                  : attempt.meeting?.data_scope === 'synthetic' ? '示例会议已保留。' : '会议已创建，稍后可从会议列表开始收听。')
              }
              newMeetingAttempt.current = {}
            }
            setNewMeetingOpen(open)
          }}
          settings={serviceSettings}
          nativeAvailable={nativeAvailable}
          nativeState={nativeState}
          defaultAudioSource={handoff && handoff.mode !== 'file' ? handoff.mode : nativeState?.audioSource || 'system'}
          preferDefaultAudioSource={Boolean(handoff && handoff.mode !== 'file')}
          onCreate={handleStartMeeting}
        />
      )}

      {importSession && (
        <ImportAudioDialog
          readinessAction={prepareAction('file')}
          key={importSession.requestId}
          open
          selectionRequestId={importSession.requestId}
          inputVersion={speechInputs.file}
          expectedAudioDigest={retranscribeTarget?.digest}
          meetingDefaults={latestMeetingDefaults}
          recipient={effectiveRecipient}
          searchRecipient={effectiveSearchRecipient}
          initialPermissions={
            bindImportTarget
              ? activeSnapshot?.meeting.id === bindImportTarget.meetingId
                ? activeSnapshot.meeting.permissions
                : bindImportTarget.permissions
              : null
          }
          effectiveTheme={effectiveTheme}
          onOpenChange={open => { if (!open) cancelImport(importSession) }}
          settings={serviceSettings}
          nativeAvailable={nativeAvailable}
          nativeState={nativeState && !matchesSelection(importSession, nativeState)
            ? { ...nativeState, audioFile: null, audioFileError: '' }
            : nativeState}
          retranscribeMeetingId={retranscribeTarget?.meetingId ?? null}
          retranscribeMeetingTitle={retranscribeTarget?.title || bindImportTarget?.title}
          onImport={handleImportAudio}
        />
      )}

      {preparation && setup && nativeState && <Suspense fallback={<div role="status">正在读取准备状态…</div>}>
        <ReadinessDialog key={authGeneration} entry={preparation} api={api} data={setup}
          native={nativeState} settings={serviceSettings} dark={effectiveTheme === 'dark'}
          save={readiness.save} saveFailed={readiness.saveFailed} unavailable={readiness.failed}
          refresh={readiness.refresh}
          speakerAvailable={home?.capabilities?.speaker_local_available === true && !homeRefreshFailed}
          speakerEnabled={home?.capabilities?.speaker_local_enabled === true}
          reloadSettings={async () => {
            await Promise.all([loadSettings(), loadHome().catch(() => setHomeRefreshFailed(true))])
          }}
          updated={value => {
            if (authGeneration !== authGenRef.current) return
            setServiceSettings(value)
            void loadHome().catch(() => setHomeRefreshFailed(true))
          }}
          close={() => setPreparation(null)}
          openSettings={tab => { setPreparation(null); navigateTo('settings',tab) }}
          ready={(mode,key,selection,checks) => {
            setPreparation(null)
            if (!preparation.source) {
              if (mode === 'file') openImportDialog(undefined,selection)
              else handleOpenNewMeeting()
            }
            setHandoff({mode,key,checks})
          }}
        />
      </Suspense>}

      {speechConsentState.open && (
        <SpeechConsentDialog
          open={speechConsentState.open}
          effectiveTheme={effectiveTheme}
          onOpenChange={(open) => {
            const pending = pendingResumeRef.current
            if (!open && speechConsentState.scope?.kind === 'live' &&
                liveStartGeneration.current === newMeetingGeneration) liveStartGeneration.current++
            if (!open && pending && pending.requestId === speechConsentState.resumeRequestId &&
                pending.timer === undefined) cancelPendingResume()
            setSpeechConsentState(s => s === speechConsentState ? { ...s, open } : s)
          }}
          scope={speechConsentState.scope}
          onConfirm={async () => {
            if (speechConsentState.pendingAction) await speechConsentState.pendingAction()
          }}
        />
      )}

      {permissionsDialogOpen && activeSnapshot?.meeting.mode !== 'demo' && (
        <PermissionsDialog
          postMinutes={activeSnapshot?.meeting.post_minutes_enabled}
          key={activeMeetingId}
          open={permissionsDialogOpen}
          recipient={activeSnapshot?.capabilities?.model_enabled ? activeSnapshot.capabilities.model_consent : undefined}
          searchRecipient={activeSnapshot?.capabilities?.search_enabled ? activeSnapshot.capabilities.search_consent : undefined}
          effectiveTheme={effectiveTheme}
          onOpenChange={(open) => setPermissionTarget(open ? activeMeetingId : null)}
          initial={
            activeSnapshot?.meeting.permissions ?? { model: false, search: false, auto_search: false }
          }
          onSave={async (perms) => {
            if (!activeMeetingId || permissionTarget !== activeMeetingIdRef.current) return
            await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/permissions`, {
              method: 'POST',
              body: perms,
            })
            notify('本场授权已保存')
            await loadSnapshot(activeMeetingId, false)
          }}
        />
      )}

      {endDialogOpen && (
        <EndMeetingDialog
          postMinutes={activeSnapshot?.meeting.post_minutes_enabled}
          open={endDialogOpen}
          effectiveTheme={effectiveTheme}
          onOpenChange={(o) => {
            if (!o) endPreemptAutoJumpRef.current = false
            setEndDialogOpen(o)
          }}
          meetingTitle={activeSnapshot?.meeting.title || '本场会议'}
          onConfirmEnd={executeConfirmEndMeeting}
        />
      )}

      {switchPendingId !== null && (
        <SwitchMeetingDialog
          open={switchPendingId !== null}
          effectiveTheme={effectiveTheme}
          onOpenChange={(o) => {
            if (!o) {
              setSwitchPendingId(null)
              setSwitchPendingVaultSource(null)
            }
          }}
          onConfirmSwitch={async () => {
            const targetId = switchPendingId
            const pendingVault = switchPendingVaultSource
            setSwitchPendingId(null)
            setSwitchPendingVaultSource(null)
            if (nativeState?.meetingId) {
              await stopNativeCaptureAndWait(nativeState.meetingId)
            }
            if (targetId) {
              const matchedVault = pendingVault?.meetingId === targetId ? pendingVault : null
              navigateTo('meeting', targetId, {
                skipSwitchCheck: true,
                meetingTab: matchedVault?.meetingTab,
              })
              if (matchedVault?.segmentId) {
                setSourceDialogState({
                  open: true,
                  meetingId: targetId,
                  segmentId: matchedVault.segmentId,
                  expectedRevision: matchedVault.expectedRevision,
                })
              }
            }
          }}
        />
      )}

      {renameTarget !== null && (
        <RenameMeetingDialog
          open={renameTarget !== null}
          effectiveTheme={effectiveTheme}
          onOpenChange={(o) => !o && setRenameTarget(null)}
          meeting={renameTarget}
          onRename={async (mid, title) => {
            await api(`/live/v2/meetings/${encodeURIComponent(mid)}`, {
              method: 'PATCH',
              body: { title },
            })
            notify('会议名称已更新')
            await loadHome()
            if (activeMeetingId === mid) await loadSnapshot(mid, false)
          }}
        />
      )}

      {deleteTarget !== null && (
        <DeleteMeetingDialog
          open={deleteTarget !== null}
          effectiveTheme={effectiveTheme}
          onOpenChange={(o) => !o && setDeleteTarget(null)}
          meeting={deleteTarget}
          fetchDeletionPreview={(mid) =>
            api(`/live/v2/meetings/${encodeURIComponent(mid)}/deletion`)
          }
          onDelete={async (mid, confirmation) => {
            await stopNativeCaptureAndWait(mid)
            try {
              await api(`/live/v2/meetings/${encodeURIComponent(mid)}`, {
                method: 'DELETE',
                body: { confirmation },
              })
            } catch (error) {
              if (error instanceof ApiError && error.details.code === 'meeting_deletion_fenced') {
                const stillDeleting = error.details.deletion_state === 'deleting'
                dropDeletedMeetingView(mid, stillDeleting ? 'deleting' : 'delete_failed')
                setDeleteTarget((target) => target?.id === mid ? {
                  id: mid,
                  title: stillDeleting ? '会议正在删除' : '会议删除未完成',
                  state: stillDeleting ? 'deleting' : 'delete_failed',
                  created_at: target.created_at,
                } : target)
                void loadHome().catch(() => setHomeRefreshFailed(true))
              }
              throw error
            } finally {
              if (nativeAvailable) {
                postNative({ action: 'wakeSpeakerLocal' })
              }
            }
            dropDeletedMeetingView(mid)
            notify('会议及本机文件已删除')
            void loadHome().catch(() => setHomeRefreshFailed(true))
          }}
        />
      )}

      {meetingInfoOpen && (
        <MeetingInfoDialog
          open={meetingInfoOpen}
          effectiveTheme={effectiveTheme}
          onOpenChange={setMeetingInfoOpen}
          snapshot={activeSnapshot}
          snapshotFailed={snapshotFailed}
          detectionPending={detectionPending}
          serverOffsetMs={serverOffsetMs}
          lastSyncLabel={syncStatus}
        />
      )}

      {activityOpen && (
        <ActivityDialog
          open={activityOpen}
          effectiveTheme={effectiveTheme}
          onOpenChange={setActivityOpen}
          snapshot={activeSnapshot}
        />
      )}

      {summaryRevState.open && (
        <SummaryRevisionDialog
          open={summaryRevState.open}
          effectiveTheme={effectiveTheme}
          onOpenChange={(open) => setSummaryRevState((s) => ({ ...s, open }))}
          meetingId={summaryRevState.meetingId}
          initialAnchor={summaryRevState.anchor}
          api={api}
          onSaved={(archivePending) => {
            notify(archivePending ? '修订已保存，但纪要文件或索引未写入。请在会议文件中重试保存。' : '纪要修订已保存')
            summaryReqSeqRef.current += 1
            summaryInFlightRef.current = null
            setSummaryError(null)
            setSummaryCache(null)
            if (activeMeetingId === summaryRevState.meetingId) {
              void loadSnapshot(activeMeetingId, false)
            }
          }}
        />
      )}

      {sourceDialogState.open && (
        <TranscriptSourceDialog
          open={sourceDialogState.open}
          effectiveTheme={effectiveTheme}
          onOpenChange={(open) => setSourceDialogState((s) => ({ ...s, open }))}
          meetingId={sourceDialogState.meetingId}
          segmentId={sourceDialogState.segmentId}
          expectedRevision={sourceDialogState.expectedRevision}
          isOwner={isOwner}
          nativeAvailable={nativeAvailable}
          api={api}
          onLocate={(sid) => {
            if (sourceDialogState.meetingId !== activeMeetingIdRef.current) {
              navigateTo('meeting', sourceDialogState.meetingId, {
                meetingTab: 'transcript',
                preserveScrollFocus: true,
              })
            } else {
              setMeetingTab('transcript')
            }
            setFollowLatest(false)
            setFocusedSegmentId(sid)
            setFocusRequestSeq((n) => n + 1)
          }}
          onCorrected={() => {
            notify('已保存原话更正')
            if (activeMeetingId) void loadSnapshot(activeMeetingId, false)
          }}
        />
      )}

      {questionDialogOpen && (
        <QuestionDialog
          open={questionDialogOpen}
          effectiveTheme={effectiveTheme}
          onOpenChange={(open) =>
            setQuestionDialogState((s) =>
              open ? { ...s, open } : { ...s, open: false, auditPromoteContext: null },
            )
          }
          prefill={questionDialogState.prefill}
          editingQuestion={questionDialogState.editing}
          auditPromoteContext={questionDialogState.auditPromoteContext ?? null}
          isOwner={isOwner}
          otherConfirmedTermCount={countOtherActiveSummaryTermCorrections(
            snapshot?.questions ?? [],
            questionDialogState.editing?.id,
          )}
          hasExistingSummary={Boolean(
            snapshot?.meeting.summary?.state === 'completed' ||
              snapshot?.meeting.summary?.visible_hash,
          )}
          onSubmit={async ({ title, publicQuery, forceWeb, applyTermsToSummary }) => {
            const mid = questionDialogState.meetingId || activeMeetingId
            if (!mid) return
            if (questionDialogState.auditPromoteContext) {
              if (!canRequestAuditModel) return
              const ctx = questionDialogState.auditPromoteContext
              const res = await api<{
                question: QuestionRecord
                item: ClaimAuditItem
                claim_audit: ClaimAuditSummary
              }>(
                `/live/v2/meetings/${encodeURIComponent(mid)}/claim-audit/items/${encodeURIComponent(ctx.itemId)}/promote`,
                {
                  method: 'POST',
                  body: {
                    expected_generation: ctx.generation,
                    title,
                    public_query: publicQuery,
                    web_search_requested: forceWeb,
                  },
                },
              )
              setClaimAuditDoc((prev) =>
                prev && prev.meeting_id === mid
                  ? {
                      ...prev,
                      ...res.claim_audit,
                      generation: res.claim_audit.doc_generation ?? prev.doc_generation ?? prev.generation,
                      doc_generation: res.claim_audit.doc_generation ?? prev.doc_generation ?? prev.generation,
                      run_generation: res.claim_audit.generation,
                      items: prev.items.map((it) => (it.id === res.item.id ? res.item : it)),
                    }
                  : prev,
              )
              notify('已转为查证问题并加入队列')
              forceFreshClaimAuditRef.current = true
              if (mid === activeMeetingId) await loadSnapshot(mid, false)
              return
            }
            if (questionDialogState.editing) {
              const q = questionDialogState.editing
              const hasSummary = Boolean(
                snapshotRef.current?.meeting.id === mid &&
                  (snapshotRef.current.meeting.summary?.state === 'completed' ||
                    snapshotRef.current.meeting.summary?.visible_hash),
              )
              const current = await updateAttempt(mid, q, {
                title,
                public_query: publicQuery,
                web_search_requested: forceWeb,
                apply_terms_to_summary: applyTermsToSummary,
              })
              if (current) {
                notify(
                  applyTermsToSummary
                    ? hasSummary
                      ? '查证问题已更新，术语更正已保存，重新生成本场纪要时将提供给模型'
                      : '查证问题已更新，术语更正已保存，下次生成本场纪要时将提供给模型'
                    : '查证问题已更新',
                )
              }
              return
            } else {
              const created = await api<QuestionRecord>(
                `/live/v2/meetings/${encodeURIComponent(mid)}/questions`,
                {
                  method: 'POST',
                  body: {
                    title,
                    public_query: publicQuery,
                    web_search_requested: forceWeb,
                  },
                },
              )
              setSelectedQuestionId(created.id)
              notify('已提交查证问题')
            }
            if (mid === activeMeetingId) await loadSnapshot(mid, false)
          }}
        />
      )}

      {searchQueryDialogOpen && (
        <SearchQueryDialog
          open={searchQueryDialogOpen}
          effectiveTheme={effectiveTheme}
          onOpenChange={(o) => !o && setPublicQueryTarget(null)}
          question={publicQueryTarget}
          onSubmit={async (q, publicQuery) => {
            if (!activeMeetingId) return
            const current = await updateAttempt(activeMeetingId, q, {
              action: 'approve', public_query: publicQuery, web_search_requested: true,
            })
            if (current) notify('已提交公开检索词并开始查证')
          }}
        />
      )}

      {memoryFeedbackTarget !== null && (
        <MemoryFeedbackDialog
          open={memoryFeedbackTarget !== null}
          effectiveTheme={effectiveTheme}
          onOpenChange={(o) => !o && setMemoryFeedbackTarget(null)}
          target={memoryFeedbackTarget}
          api={api}
          onSubmitted={() => notify('写法反馈已记录')}
        />
      )}

      {/* Positioned bottom-right above the 76px meeting/chat composer bar (!bottom-[92px]) with higher frosted tint so toasts never overlap TopBar, the red end-meeting button, or bottom composer actions */}
      <GlassToaster
        side="bottom"
        align="end"
        offset={16}
        tint={effectiveTheme === 'dark' ? 0.78 : 0.84}
        gather={false}
        optics={TOASTER_GLASS_OPTICS}
        className="!bottom-[92px]"
      />
    </div>
  )
}

const TOASTER_GLASS_OPTICS = { frostMix: 1 } as const

export default App
