import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { GlassStyles } from './components/liquid-glass'
import { GlassToaster, toast } from './components/liquid-glass/glass-toast'
import { Sidebar } from './components/layout/Sidebar'
import { TopBar } from './components/layout/TopBar'
import { NativeRecoveryBanner } from './components/common/NativeRecoveryBanner'
import { LoginView } from './components/views/LoginView'
import { MeetingsView } from './components/views/MeetingsView'
import { MaterialsView } from './components/views/MaterialsView'
import { MeetingView } from './components/meeting/MeetingView'
import { VeraChatView } from './components/views/VeraChatView'
import { GuideView } from './components/views/GuideView'
import { SettingsView } from './components/settings/SettingsView'
import {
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
import { clearApiEtagCache, createApiClient } from './lib/api'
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
import { computeSpeechUploadScope, type SpeechUploadScope } from './lib/speechConsent'
import { formatTime, isWorkingQuestion } from './lib/format'
import {
  isActiveCaptureState,
  resolveBackgroundLiveMeeting,
  shouldPromptSwitchMeeting,
} from './lib/navigation'
import { useNativeState } from './hooks/useNativeState'
import type {
  AudioSourceKind,
  DensityPreference,
  DetailTabKey,
  HomeResponse,
  LayoutPreference,
  MeetingRecord,
  MeetingSearchResult,
  MeetingSnapshot,
  MeetingTabKey,
  NativeState,
  QuestionRecord,
  RouteKind,
  ServiceSettingsResponse,
  SettingsTabKey,
  ThemePreference,
  TranscriptSegment,
} from './lib/types'
import type { SearchFilterKind } from './components/meeting/MeetingSearchPane'
import type { QueueFilterKind } from './components/meeting/QuestionsPane'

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
    const valid: SettingsTabKey[] = ['start', 'audio', 'ai', 'memory', 'output', 'feishu', 'general']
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
  const [meetingTab, setMeetingTab] = useState<MeetingTabKey>(initialHash.meetingTab)
  const [detailTab, setDetailTab] = useState<DetailTabKey>(initialHash.detailTab)
  const [queueFilter, setQueueFilter] = useState<QueueFilterKind>('all')
  const [selectedQuestionId, setSelectedQuestionId] = useState<string | null>(initialHash.questionId)
  const [recentIds, setRecentIds] = useState<string[]>([])

  // Server data
  const [home, setHome] = useState<HomeResponse | null>(null)
  const [homeRefreshFailed, setHomeRefreshFailed] = useState(false)
  const [serviceSettings, setServiceSettings] = useState<ServiceSettingsResponse | null>(null)
  const [snapshot, setSnapshot] = useState<MeetingSnapshot | null>(null)
  const [snapshotLoading, setSnapshotLoading] = useState(false)
  const [serverOffsetMs, setServerOffsetMs] = useState(0)
  const [lastSyncLabel, setLastSyncLabel] = useState('已连接')
  const [nowMs, setNowMs] = useState(() => Date.now())
  const [storageRefreshSeq, setStorageRefreshSeq] = useState(0)
  const activeMeetingIdRef = useRef(activeMeetingId)
  activeMeetingIdRef.current = activeMeetingId
  const routeRef = useRef(route)
  routeRef.current = route
  const snapshotInFlightRef = useRef(false)
  const snapshotQueuedRef = useRef(false)
  const lastSnapshotPollAtRef = useRef(0)
  const fastRefreshTimerRef = useRef<number | null>(null)

  // Transcript paging & follow
  const [olderSegments, setOlderSegments] = useState<TranscriptSegment[]>([])
  const [showingOlderPage, setShowingOlderPage] = useState(false)
  const [nextBefore, setNextBefore] = useState<number | null>(null)
  const [hasMoreOlder, setHasMoreOlder] = useState(false)
  const [loadingOlder, setLoadingOlder] = useState(false)
  const [followLatest, setFollowLatest] = useState(true)
  const [focusedSegmentId, setFocusedSegmentId] = useState<string | null>(null)
  const [focusRequestSeq, setFocusRequestSeq] = useState(0)

  // Documents & summary preview cache
  const [docContentCache, setDocContentCache] = useState<Record<string, string>>({})
  const [docLoading, setDocLoading] = useState(false)
  const [summaryContent, setSummaryContent] = useState<string | null>(null)
  const [summaryLoading, setSummaryLoading] = useState(false)
  const [filePreviewKind, setFilePreviewKind] = useState<'transcript' | 'summary' | null>(null)
  const [filePreviewContent, setFilePreviewContent] = useState<string | null>(null)
  const [filePreviewLoading, setFilePreviewLoading] = useState(false)

  // Search state
  const searchInputRef = useRef<HTMLInputElement | null>(null)
  const searchSeqRef = useRef(0)
  const [searchQuery, setSearchQuery] = useState('')
  const [meetingSearchOpen, setMeetingSearchOpen] = useState(false)
  const [fullSearchOpen, setFullSearchOpen] = useState(false)
  const [searchFilter, setSearchFilter] = useState<SearchFilterKind>('all')
  const [meetingSearchResult, setMeetingSearchResult] = useState<MeetingSearchResult | null>(null)
  const [meetingSearchLoading, setMeetingSearchLoading] = useState(false)

  // Dialog states
  const [newMeetingOpen, setNewMeetingOpen] = useState(false)
  const [importOpen, setImportOpen] = useState(false)
  const [retranscribeTarget, setRetranscribeTarget] = useState<{ meetingId: string; title: string } | null>(null)
  const [bindImportTarget, setBindImportTarget] = useState<{ meetingId: string; title: string } | null>(null)
  const [speechConsentState, setSpeechConsentState] = useState<{
    open: boolean
    scope: SpeechUploadScope | null
    pendingAction: (() => Promise<void>) | null
  }>({ open: false, scope: null, pendingAction: null })
  const [permissionsOpen, setPermissionsOpen] = useState(false)
  const [endDialogOpen, setEndDialogOpen] = useState(false)
  const [switchPendingId, setSwitchPendingId] = useState<string | null>(null)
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
  }>({ open: false, meetingId: '', segmentId: '' })
  const [questionDialogState, setQuestionDialogState] = useState<{
    open: boolean
    meetingId: string
    prefill: string
    editing: QuestionRecord | null
  }>({ open: false, meetingId: '', prefill: '', editing: null })
  const [publicQueryTarget, setPublicQueryTarget] = useState<QuestionRecord | null>(null)
  const [memoryFeedbackTarget, setMemoryFeedbackTarget] = useState<{
    meetingId: string
    surface: 'summary' | 'answer'
    sessionId?: string
    turnId?: string
    sourceMeetingId?: string
  } | null>(null)

  const notify = useCallback((message: string) => {
    toast(message)
  }, [])

  const api = useMemo(
    () =>
      createApiClient({
        getToken: () => tokenRef.current,
        getAuthGeneration: () => authGenRef.current,
        onUnauthorized: (gen) => {
          if (gen !== authGenRef.current) return
          if (bootstrapRef.current?.isDesktopBootstrap) {
            postNative({ action: 'workbenchConnectionFailed' })
            return
          }
          authGenRef.current += 1
          clearApiEtagCache()
          setAuthed(false)
          setToken('')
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

  // Native state hook (including PR #43 zsjh-meeting-dirty & zsjh-speech-settings-changed)
  const scheduleFastRefreshRef = useRef<(delayMs?: number) => void>(() => {})
  const reloadAllSettingsRef = useRef<() => void>(() => {})
  const lastNativeErrorSigRef = useRef('')
  const lastCaptureFinishSigRef = useRef('')
  const pendingResumeRef = useRef<{ meetingId: string; requestedAt: number } | null>(null)

  const { nativeState } = useNativeState({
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
      reloadAllSettingsRef.current()
    },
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

  const navigateTo = useCallback(
    (nextRoute: RouteKind, idOrSub?: string, opts?: { skipSwitchCheck?: boolean }) => {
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
        setSwitchPendingId(idOrSub)
        return
      }
      setFullSearchOpen(false)
      setMeetingSearchOpen(false)
      setRoute(nextRoute)
      if (nextRoute === 'meeting' && idOrSub) {
        setActiveMeetingId(idOrSub)
        setMeetingTab('transcript')
        setSelectedQuestionId(null)
        setOlderSegments([])
        setShowingOlderPage(false)
        setFollowLatest(true)
        setFocusedSegmentId(null)
        setFilePreviewKind(null)
        setSummaryContent(null)
        setRecentIds((prev) => [idOrSub, ...prev.filter((x) => x !== idOrSub)].slice(0, 8))
        window.location.hash = `#meeting/${encodeURIComponent(idOrSub)}`
      } else if (nextRoute === 'settings') {
        const sub = (idOrSub as SettingsTabKey) || settingsTab || 'start'
        setSettingsTab(sub)
        window.location.hash = `#settings/${sub}`
      } else if (nextRoute === 'vera') {
        if (idOrSub) setVeraSessionId(idOrSub)
        window.location.hash = idOrSub ? `#vera/${encodeURIComponent(idOrSub)}` : '#vera'
      } else {
        window.location.hash = `#${nextRoute}`
      }
    },
    [nativeState?.captureState, nativeState?.meetingId, settingsTab],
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
    async (targetMeetingId: string) => {
      if (!nativeAvailable || !targetMeetingId) return
      const current = nativeStateRef.current
      if (
        !current ||
        current.meetingId !== targetMeetingId ||
        !['listening', 'starting', 'importing', 'stopping'].includes(current.captureState || '')
      ) {
        return
      }
      await new Promise<void>((resolve) => {
        let settled = false
        const finish = () => {
          if (settled) return
          settled = true
          window.removeEventListener('zsjh-native-state', onNativeUpdate)
          window.clearTimeout(timer)
          resolve()
        }
        const onNativeUpdate = (ev: Event) => {
          const detail = (ev as CustomEvent<NativeState | undefined>).detail
          if (!detail) return
          if (
            detail.meetingId !== targetMeetingId ||
            detail.captureState === 'error' ||
            detail.captureState === 'stopped' ||
            detail.captureState === 'idle'
          ) {
            finish()
          }
        }
        const timer = window.setTimeout(finish, 12000)
        window.addEventListener('zsjh-native-state', onNativeUpdate)
        if (current.captureState !== 'stopping') {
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
    const onHash = () => {
      const parsed = parseHash(window.location.hash)
      setRoute(parsed.route)
      if (parsed.meetingId) setActiveMeetingId(parsed.meetingId)
      if (parsed.veraSessionId) setVeraSessionId(parsed.veraSessionId)
      if (parsed.route === 'settings') setSettingsTab(parsed.settingsTab)
      if (parsed.questionId) setSelectedQuestionId(parsed.questionId)
      if (parsed.route === 'meeting') {
        setDetailTab(parsed.detailTab)
        if (parsed.meetingTab !== 'transcript') setMeetingTab(parsed.meetingTab)
      }
    }
    window.addEventListener('hashchange', onHash)
    return () => window.removeEventListener('hashchange', onHash)
  }, [])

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

  // Data loaders
  const loadHome = useCallback(async () => {
    const data = await api<HomeResponse>('/live/v2/home')
    setHome(data)
    setHomeRefreshFailed(false)
    if (typeof data.server_time === 'number') {
      setServerOffsetMs(Date.now() - data.server_time * 1000)
    }
    return data
  }, [api])

  const loadSettings = useCallback(async () => {
    const data = await api<ServiceSettingsResponse>('/live/v2/settings')
    setServiceSettings(data)
    return data
  }, [api])

  const loadSnapshot = useCallback(
    async (mid: string, showSpinner = false) => {
      if (!mid) return
      if (snapshotInFlightRef.current && !showSpinner) {
        snapshotQueuedRef.current = true
        return
      }
      snapshotInFlightRef.current = true
      lastSnapshotPollAtRef.current = Date.now()
      if (showSpinner) setSnapshotLoading(true)
      try {
        const data = await api<MeetingSnapshot>(`/live/v2/meetings/${encodeURIComponent(mid)}/snapshot`)
        if (activeMeetingIdRef.current && mid !== activeMeetingIdRef.current) return
        setSnapshot(data)
        if (typeof data.server_time === 'number') {
          setServerOffsetMs(Date.now() - data.server_time * 1000)
        }
        setHasMoreOlder(Boolean(data.transcript_page?.has_more))
        setNextBefore(data.transcript_page?.next_before ?? null)
        setLastSyncLabel(`已同步 · ${formatTime(Date.now(), false)}`)
      } finally {
        snapshotInFlightRef.current = false
        if (showSpinner) setSnapshotLoading(false)
        if (snapshotQueuedRef.current && activeMeetingIdRef.current === mid) {
          snapshotQueuedRef.current = false
          scheduleFastRefreshRef.current(35)
        }
      }
    },
    [api],
  )

  const scheduleFastSnapshotRefresh = useCallback(
    (delayMs = 55) => {
      if (document.hidden || routeRef.current !== 'meeting' || !activeMeetingIdRef.current) return
      if (snapshotInFlightRef.current) {
        snapshotQueuedRef.current = true
        return
      }
      if (fastRefreshTimerRef.current !== null) return
      fastRefreshTimerRef.current = window.setTimeout(() => {
        fastRefreshTimerRef.current = null
        const target = activeMeetingIdRef.current
        if (target && routeRef.current === 'meeting') {
          void loadSnapshot(target, false).catch(() => setLastSyncLabel('同步重试中…'))
        }
      }, delayMs)
    },
    [loadSnapshot],
  )

  scheduleFastRefreshRef.current = scheduleFastSnapshotRefresh
  reloadAllSettingsRef.current = () => {
    void loadSettings().catch(() => {})
    void loadHome().catch(() => {})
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
          void loadHome().catch(() => {})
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

    const pendingResume = pendingResumeRef.current
    if (pendingResume) {
      if (Date.now() - pendingResume.requestedAt > 15000) {
        pendingResumeRef.current = null
      } else if (nativeState.audioFileError) {
        const message = nativeState.audioFileError
        pendingResumeRef.current = null
        notify(message)
      } else if (nativeState.audioFile?.id) {
        const targetMid = pendingResume.meetingId
        pendingResumeRef.current = null
        if (activeMeetingIdRef.current === targetMid) {
          commitMeetingSelection(targetMid)
          postNative({
            action: 'resumeAudioImport',
            meetingId: targetMid,
            fileId: nativeState.audioFile.id,
          })
        }
      }
    }
  }, [nativeState, authed, notify, loadHome, scheduleFastSnapshotRefresh, commitMeetingSelection])

  // Initial auth bootstrap
  useEffect(() => {
    let cancelled = false
    const runAuth = async () => {
      if (!token) {
        setAuthLoading(false)
        if (bootstrapRef.current?.isDesktopBootstrap) {
          postNative({ action: 'workbenchConnectionFailed' })
        }
        return
      }
      setAuthLoading(true)
      setLoginError('')
      try {
        const homeData = await loadHome()
        if (cancelled) return
        setAuthed(true)
        if (homeData.member?.role === 'owner') {
          void loadSettings().catch(() => {})
        }
        if (nativeAvailable) {
          postNative({ action: 'workbenchConnected' })
        }
      } catch (err) {
        if (cancelled) return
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
    }
  }, [token, loadHome, loadSettings, nativeAvailable])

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
    snapshot &&
      nativeState?.meetingId === snapshot.meeting.id &&
      isActiveCaptureState(nativeState?.captureState),
  )

  const isMeetingBusy = Boolean(
    snapshot &&
      (snapshot.meeting.state === 'active' ||
        snapshot.meeting.merged_audio?.state === 'merging' ||
        snapshot.questions.some((q) => isWorkingQuestion(q.state)) ||
        isCapturingViewedMeeting),
  )

  const backgroundLiveMeeting = useMemo(
    () =>
      resolveBackgroundLiveMeeting({
        meetings: home?.meetings ?? [],
        nativeState,
        viewedMeetingId: activeMeetingId,
      }),
    [home?.meetings, nativeState, activeMeetingId],
  )

  const isRealtimeHotPipeline = Boolean(
    snapshot &&
      snapshot.meeting.state !== 'ended' &&
      (['pending', 'running'].includes(snapshot.meeting.coordinator_state || '') ||
        snapshot.segments.some(
          (s) => s.asr_state === 'pending_refinement' || s.code === 'pending_refinement',
        ) ||
        snapshot.questions.some((q) => ['queued', 'running'].includes(q.state)) ||
        snapshot.documents.some((d) => d.state === 'pending')),
  )

  useEffect(() => {
    if (!authed || route !== 'meeting' || !activeMeetingId) return
    const ms = isRealtimeHotPipeline ? 320 : isMeetingBusy ? 1000 : 5000
    const timer = window.setInterval(() => {
      if (document.hidden) return
      if (isRealtimeHotPipeline && Date.now() - lastSnapshotPollAtRef.current < 280) return
      void loadSnapshot(activeMeetingId, false).catch(() => setLastSyncLabel('同步重试中…'))
    }, ms)
    return () => window.clearInterval(timer)
  }, [authed, route, activeMeetingId, isMeetingBusy, isRealtimeHotPipeline, loadSnapshot])

  // 1s live clock ticker ONLY when live duration or working research is present
  const needsClockTick = Boolean(
    home?.meetings.some((m) => m.state === 'active') ||
      snapshot?.meeting.state === 'active' ||
      snapshot?.questions.some((q) => isWorkingQuestion(q.state)),
  )
  useEffect(() => {
    if (!needsClockTick) return
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [needsClockTick])

  // Auto-load summary content when switching to summary tab
  const loadSummaryMarkdown = useCallback(async () => {
    if (!activeMeetingId) return
    setSummaryLoading(true)
    try {
      const res = await api<{ content?: string }>(
        `/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/files/summary`,
      )
      setSummaryContent(res.content || '')
    } catch {
      setSummaryContent('')
    } finally {
      setSummaryLoading(false)
    }
  }, [api, activeMeetingId])

  useEffect(() => {
    if (route === 'meeting' && meetingTab === 'summary' && activeMeetingId && summaryContent === null) {
      void loadSummaryMarkdown()
    }
  }, [route, meetingTab, activeMeetingId, summaryContent, loadSummaryMarkdown])

  // Auto-load selected question markdown document
  const selectedQuestion = useMemo(
    () => snapshot?.questions.find((q) => q.id === selectedQuestionId) ?? null,
    [snapshot?.questions, selectedQuestionId],
  )
  const selectedDocId = useMemo(() => {
    if (!selectedQuestion || !snapshot) return null
    return (
      selectedQuestion.artifact_id ||
      selectedQuestion.document_id ||
      snapshot.documents.find((d) => d.question_id === selectedQuestion.id)?.id ||
      null
    )
  }, [selectedQuestion, snapshot])

  useEffect(() => {
    if (detailTab !== 'document' || !selectedDocId || docContentCache[selectedDocId] !== undefined) return
    setDocLoading(true)
    void (async () => {
      try {
        const res = await api<{ content?: string }>(`/live/v2/artifacts/${encodeURIComponent(selectedDocId)}`)
        setDocContentCache((prev) => ({ ...prev, [selectedDocId]: res.content || '' }))
      } catch (err) {
        notify(err instanceof Error ? err.message : '读取 Markdown 文档失败')
      } finally {
        setDocLoading(false)
      }
    })()
  }, [detailTab, selectedDocId, docContentCache, api, notify])

  // In-meeting search query execution with race-condition fence
  const runMeetingSearch = useCallback(
    async (q: string, segOffset = 0, qOffset = 0, append = false) => {
      if (!activeMeetingId || !q.trim()) {
        setMeetingSearchResult(null)
        return
      }
      const seq = ++searchSeqRef.current
      setMeetingSearchLoading(true)
      try {
        const res = await api<MeetingSearchResult>(
          `/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/search?q=${encodeURIComponent(q.trim())}&segment_offset=${segOffset}&question_offset=${qOffset}`,
        )
        if (searchSeqRef.current !== seq) return
        setMeetingSearchResult((prev) =>
          append && prev
            ? {
                ...res,
                segments: [...prev.segments, ...res.segments],
                questions: [...prev.questions, ...res.questions],
              }
            : res,
        )
      } catch (err) {
        if (searchSeqRef.current === seq) {
          notify(err instanceof Error ? err.message : '搜索本场会议失败')
        }
      } finally {
        if (searchSeqRef.current === seq) setMeetingSearchLoading(false)
      }
    },
    [api, activeMeetingId],
  )

  useEffect(() => {
    if (route !== 'meeting' || !searchQuery.trim()) {
      setMeetingSearchResult(null)
      return
    }
    const t = window.setTimeout(() => void runMeetingSearch(searchQuery), 180)
    return () => window.clearTimeout(t)
  }, [route, searchQuery, runMeetingSearch])

  // Handlers
  const handleManualLogin = async (code: string) => {
    authGenRef.current += 1
    clearApiEtagCache()
    try {
      window.sessionStorage.setItem('wb_access', code)
    } catch {
      // ignore
    }
    setToken(code)
  }

  const handleThemeChange = (pref: ThemePreference) => {
    setThemePref(pref)
    setEffectiveTheme(persistThemePreference(pref, nativeAvailable))
  }

  const handleToggleTheme = () => {
    const next: ThemePreference = effectiveTheme === 'dark' ? 'light' : 'dark'
    handleThemeChange(next)
  }

  const handleLayoutChange = (next: LayoutPreference) => {
    setLayoutPref(next)
    persistLayoutPreference(next, nativeAvailable)
  }

  const handleDensityChange = (next: DensityPreference) => {
    setDensityPref(next)
    persistDensityPreference(next, nativeAvailable)
  }

  const openFreshImportDialog = useCallback(() => {
    setRetranscribeTarget(null)
    setBindImportTarget(null)
    setImportOpen(true)
  }, [])

  const handleStartMeeting = async (opts: {
    title: string
    dataScope: 'real' | 'synthetic'
    audioSource: AudioSourceKind
    allowResearch: boolean
    speechScope: SpeechUploadScope | null
  }) => {
    const created = await api<MeetingRecord>('/live/v2/meetings', {
      method: 'POST',
      body: {
        title: opts.title,
        data_scope: opts.dataScope,
        input_kind: 'live',
        permissions: {
          model: opts.allowResearch,
          search: opts.allowResearch,
          auto_search: opts.allowResearch,
        },
      },
    })
    if (opts.speechScope) {
      await api(`/live/v2/meetings/${encodeURIComponent(created.id)}/speech-authorization`, {
        method: 'PUT',
        body: {
          provider: opts.speechScope.provider,
          kind: 'live',
          sources: opts.speechScope.sources,
          revision: opts.speechScope.revision,
        },
      })
    }
    await loadHome()
    commitMeetingSelection(created.id)
    if (opts.dataScope === 'real' && nativeAvailable) {
      postNative({ action: 'setAudioSource', audioSource: opts.audioSource })
      postNative({ action: 'startCapture', meetingId: created.id, audioSource: opts.audioSource })
    }
    notify(`已创建会议「${created.title}」`)
  }

  const handleImportAudio = async (opts: {
    title: string
    fileId: string
    allowModel: boolean
    allowSearch: boolean
    speechScope: SpeechUploadScope | null
    retranscribeMeetingId?: string | null
  }) => {
    if (opts.retranscribeMeetingId) {
      const targetId = opts.retranscribeMeetingId
      if (opts.speechScope) {
        await api(`/live/v2/meetings/${encodeURIComponent(targetId)}/speech-authorization`, {
          method: 'PUT',
          body: {
            provider: opts.speechScope.provider,
            kind: 'file',
            sources: ['file'],
            revision: opts.speechScope.revision,
          },
        })
      }
      setRetranscribeTarget(null)
      commitMeetingSelection(targetId)
      const dispatched = postNative({
        action: 'retranscribeAudioFile',
        meetingId: targetId,
        fileId: opts.fileId,
      })
      notify(dispatched ? '正在准备重新转写本场录音…' : '请在桌面端运行重新转写。')
      return
    }

    if (bindImportTarget && bindImportTarget.meetingId) {
      const targetId = bindImportTarget.meetingId
      const trimmedTitle = opts.title.trim()
      if (trimmedTitle && trimmedTitle !== bindImportTarget.title) {
        await api(`/live/v2/meetings/${encodeURIComponent(targetId)}`, {
          method: 'PATCH',
          body: { title: trimmedTitle },
        })
      }
      await api(`/live/v2/meetings/${encodeURIComponent(targetId)}/permissions`, {
        method: 'POST',
        body: {
          model: opts.allowModel,
          search: opts.allowSearch,
          auto_search: opts.allowSearch,
        },
      })
      if (opts.speechScope) {
        await api(`/live/v2/meetings/${encodeURIComponent(targetId)}/speech-authorization`, {
          method: 'PUT',
          body: {
            provider: opts.speechScope.provider,
            kind: 'file',
            sources: ['file'],
            revision: opts.speechScope.revision,
          },
        })
      }
      setBindImportTarget(null)
      await loadHome()
      commitMeetingSelection(targetId)
      const dispatched = postNative({
        action: 'importAudioFile',
        meetingId: targetId,
        fileId: opts.fileId,
      })
      notify(dispatched ? '正在准备导入音频…' : '已保存导入设置，请在桌面端选择音频开始转写。')
      return
    }

    const created = await api<MeetingRecord>('/live/v2/meetings', {
      method: 'POST',
      body: {
        title: opts.title,
        data_scope: 'real',
        input_kind: 'audio_file',
        permissions: {
          model: opts.allowModel,
          search: opts.allowSearch,
          auto_search: opts.allowSearch,
        },
      },
    })
    if (opts.speechScope) {
      await api(`/live/v2/meetings/${encodeURIComponent(created.id)}/speech-authorization`, {
        method: 'PUT',
        body: {
          provider: opts.speechScope.provider,
          kind: 'file',
          sources: ['file'],
          revision: opts.speechScope.revision,
        },
      })
    }
    await loadHome()
    commitMeetingSelection(created.id)
    const dispatched = postNative({
      action: 'importAudioFile',
      meetingId: created.id,
      fileId: opts.fileId,
    })
    notify(dispatched ? '正在准备导入音频…' : '已创建导入会议，请在桌面端选择音频开始转写。')
  }

  const liveSpeechProvider =
    serviceSettings?.speech?.live_provider || nativeState?.speechLiveProvider || 'apple_local'
  const fileSpeechProvider =
    serviceSettings?.speech?.file_provider || nativeState?.speechFileProvider || 'apple_local'

  const handleStartListening = () => {
    if (!activeMeetingId) return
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
    const audioSource = nativeState?.audioSource || 'system'
    const sources = audioSource === 'both' ? ['system', 'microphone'] : [audioSource]
    const scope = computeSpeechUploadScope(serviceSettings, 'live', sources, liveSpeechProvider)
    const authorizedSources = snapshot?.meeting.speech_authorization?.sources ?? []
    const alreadyAuthorized = Boolean(
      snapshot?.meeting.speech_authorization?.authorized &&
        !snapshot.meeting.speech_authorization.revoked &&
        (!authorizedSources.length || sources.every((s) => authorizedSources.includes(s))),
    )
    if (scope.requiresConsent && !alreadyAuthorized) {
      setSpeechConsentState({
        open: true,
        scope,
        pendingAction: async () => {
          await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/speech-authorization`, {
            method: 'PUT',
            body: {
              provider: scope.provider,
              kind: 'live',
              sources: scope.sources,
              revision: scope.revision,
            },
          })
          commitMeetingSelection(activeMeetingId)
          postNative({ action: 'startCapture', meetingId: activeMeetingId, audioSource })
        },
      })
      return
    }
    commitMeetingSelection(activeMeetingId)
    postNative({ action: 'startCapture', meetingId: activeMeetingId, audioSource })
  }

  const handleContinueImport = useCallback(() => {
    if (!activeMeetingId || !snapshot) return
    const existingJob = snapshot.meeting.audio_import
    const provider = existingJob?.provider || fileSpeechProvider
    const dispatchResume = () => {
      const currentAudio = nativeStateRef.current?.audioFile
      const digestMatches =
        !existingJob?.audio_digest ||
        !currentAudio?.digest ||
        currentAudio.digest === existingJob.audio_digest
      if (currentAudio?.id && digestMatches) {
        commitMeetingSelection(activeMeetingId)
        postNative({
          action: 'resumeAudioImport',
          meetingId: activeMeetingId,
          fileId: currentAudio.id,
        })
        return
      }
      const savedRecording = (snapshot.meeting.recordings ?? []).find(
        (rec) =>
          rec.source === 'file' &&
          (rec.state === 'saved' || rec.state === 'partial') &&
          (!existingJob?.import_id || !rec.epoch || rec.epoch === existingJob.import_id),
      )
      if (!savedRecording?.id) {
        notify('找不到已保存的原始音频，请重新选择音频导入。')
        return
      }
      pendingResumeRef.current = { meetingId: activeMeetingId, requestedAt: Date.now() }
      postNative({
        action: 'useMeetingAudio',
        meetingId: activeMeetingId,
        fileId: savedRecording.id,
      })
    }

    const scope = computeSpeechUploadScope(serviceSettings, 'file', ['file'], provider)
    const speechAuth = snapshot.meeting.speech_authorization
    const authorizedCurrentRevision = Boolean(
      speechAuth?.authorized &&
        !speechAuth.revoked &&
        (!scope.revision || !speechAuth.revision || speechAuth.revision === scope.revision),
    )
    if (scope.requiresConsent && !authorizedCurrentRevision) {
      setSpeechConsentState({
        open: true,
        scope,
        pendingAction: async () => {
          await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/speech-authorization`, {
            method: 'PUT',
            body: {
              provider: scope.provider,
              kind: 'file',
              sources: ['file'],
              revision: scope.revision,
            },
          })
          dispatchResume()
        },
      })
      return
    }
    dispatchResume()
  }, [activeMeetingId, snapshot, fileSpeechProvider, serviceSettings, api, commitMeetingSelection, notify])

  const handleRestartImportFromMeeting = useCallback(() => {
    setRetranscribeTarget(null)
    if (
      snapshot &&
      snapshot.meeting.id === activeMeetingId &&
      snapshot.meeting.state === 'active' &&
      snapshot.meeting.input_kind === 'audio_file' &&
      !snapshot.meeting.audio_import
    ) {
      setBindImportTarget({ meetingId: snapshot.meeting.id, title: snapshot.meeting.title })
    } else {
      setBindImportTarget(null)
    }
    setImportOpen(true)
  }, [snapshot, activeMeetingId])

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
  const appVersion = nativeState?.updates?.currentVersion
    ? nativeState.updates.currentBuild
      ? `${nativeState.updates.currentVersion} build ${nativeState.updates.currentBuild}`
      : `${nativeState.updates.currentVersion}`
    : ''
  const visibleSegments = useMemo(() => {
    const latest = snapshot?.segments ?? []
    if (!showingOlderPage || olderSegments.length === 0) return latest
    const seen = new Set(olderSegments.map((s) => s.segment_id || s.id))
    return [...olderSegments, ...latest.filter((s) => !seen.has(s.segment_id || s.id))]
  }, [snapshot?.segments, olderSegments, showingOlderPage])

  if (!authed) {
    if (authLoading || bootstrapRef.current?.isDesktopBootstrap) {
      return (
        <div className="h-full flex items-center justify-center bg-[var(--surface)] text-[13.5px] text-[var(--muted)]">
          正在连接本机工作区…
        </div>
      )
    }
    return <LoginView error={loginError} loading={authLoading} onSubmit={handleManualLogin} />
  }

  const knownMeetings = home?.meetings ?? []
  const needsFallbackSelectedOption =
    Boolean(activeMeetingId) && !knownMeetings.some((m) => m.id === activeMeetingId)

  const handleSelectAudioSource = (src: AudioSourceKind) => {
    postNative({ action: 'setAudioSource', audioSource: src })
  }

  return (
    <div
      id="workspace"
      className="h-full w-full flex gap-2.5 p-2.5 overflow-hidden bg-[var(--canvas)] text-[var(--text)]"
    >
      <GlassStyles />
      {/* Mandatory DesktopHost.swift DOM contract */}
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
        {knownMeetings.map((m) => (
          <option key={m.id} value={m.id}>
            {m.title}
          </option>
        ))}
      </select>

      <Sidebar
        collapsed={sidebarCollapsed}
        onToggleCollapsed={() => setSidebarCollapsed((v) => !v)}
        route={route}
        activeMeetingId={activeMeetingId}
        isOwner={isOwner}
        appVersion={appVersion}
        meetings={knownMeetings}
        recentIds={recentIds}
        nativeState={nativeState}
        serverOffsetMs={serverOffsetMs}
        nowMs={nowMs}
        onNavigate={(nextRoute, mid) => navigateTo(nextRoute, mid)}
        onOpenNewMeeting={() => setNewMeetingOpen(true)}
        onOpenImportAudio={openFreshImportDialog}
      />

      <div className="flex-1 min-w-0 min-h-0 flex flex-col rounded-[16px] border border-[var(--line)] bg-[var(--surface)] shadow-[0_1px_3px_rgba(15,23,42,0.04),0_8px_24px_rgba(15,23,42,0.03)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.05)] overflow-hidden">
        <TopBar
          route={route}
          meeting={snapshot?.meeting ?? null}
          effectiveTheme={effectiveTheme}
          themePreference={themePref}
          layout={layoutPref}
          nativeState={nativeState}
          serverOffsetMs={serverOffsetMs}
          nowMs={nowMs}
          searchQuery={searchQuery}
          searchInputRef={searchInputRef}
          meetingSearchResult={meetingSearchResult}
          meetingSearchLoading={meetingSearchLoading}
          meetingSearchOpen={meetingSearchOpen}
          onSearchChange={setSearchQuery}
          onSearchOpenChange={setMeetingSearchOpen}
          onSelectSearchSegment={(segId) => {
            setFullSearchOpen(false)
            setMeetingTab('transcript')
            setFollowLatest(false)
            setFocusedSegmentId(segId)
            setFocusRequestSeq((n) => n + 1)
          }}
          onSelectSearchQuestion={(qid) => {
            setFullSearchOpen(false)
            setSelectedQuestionId(qid)
            setDetailTab('answer')
          }}
          onOpenFullMeetingSearch={() => {
            setFullSearchOpen(true)
            setMeetingSearchOpen(false)
            void runMeetingSearch(searchQuery)
          }}
          onBackToMeetings={() => navigateTo('meetings')}
          onLayoutChange={handleLayoutChange}
          onToggleTheme={handleToggleTheme}
          onOpenUpdateSettings={() => navigateTo('settings', 'general')}
          onSelectAudioSource={handleSelectAudioSource}
        />

        <NativeRecoveryBanner nativeState={nativeState} />

        <main id="main" className="flex-1 min-h-0 overflow-hidden">
          {route === 'meetings' && (
            <MeetingsView
              meetings={knownMeetings}
              isOwner={isOwner}
              searchQuery={searchQuery}
              refreshFailed={homeRefreshFailed}
              effectiveTheme={effectiveTheme}
              serverOffsetMs={serverOffsetMs}
              nowMs={nowMs}
              onRetryRefresh={() => void loadHome()}
              onOpenMeeting={(mid) => navigateTo('meeting', mid)}
              onOpenNewMeeting={() => setNewMeetingOpen(true)}
              onOpenImportAudio={openFreshImportDialog}
              onTryDemo={() => void handleTryDemo()}
              onOpenFirstSetup={() => navigateTo('settings', 'start')}
              onRenameMeeting={(m) => setRenameTarget(m)}
              onDeleteMeeting={(m) => setDeleteTarget(m)}
            />
          )}

          {route === 'materials' && (
            <MaterialsView
              meetings={knownMeetings}
              materials={home?.materials ?? []}
              searchQuery={searchQuery}
              fetchArtifact={(id) =>
                api<{ content?: string; state?: string; path?: string }>(
                  `/live/v2/artifacts/${encodeURIComponent(id)}`,
                )
              }
              onOpenInMeeting={(mid, qid) => {
                navigateTo('meeting', mid)
                if (qid) setSelectedQuestionId(qid)
              }}
            />
          )}

          {route === 'meeting' && (
            <MeetingView
              snapshot={snapshot}
              loading={snapshotLoading}
              isOwner={isOwner}
              nativeAvailable={nativeAvailable}
              nativeState={nativeState}
              backgroundLiveMeeting={backgroundLiveMeeting}
              onReturnToLiveMeeting={(mid) =>
                navigateTo('meeting', mid, { skipSwitchCheck: true })
              }
              liveSpeechProvider={liveSpeechProvider}
              fileSpeechProvider={fileSpeechProvider}
              layout={layoutPref}
              effectiveTheme={effectiveTheme}
              serverOffsetMs={serverOffsetMs}
              nowMs={nowMs}
              meetingTab={meetingTab}
              detailTab={detailTab}
              queueFilter={queueFilter}
              selectedQuestionId={selectedQuestionId}
              selectedDocContent={selectedDocId ? docContentCache[selectedDocId] ?? null : null}
              selectedDocLoading={docLoading}
              summaryContent={summaryContent}
              summaryLoading={summaryLoading}
              filePreviewKind={filePreviewKind}
              filePreviewContent={filePreviewContent}
              filePreviewLoading={filePreviewLoading}
              segments={visibleSegments}
              hasMoreOlder={hasMoreOlder}
              showingOlderPage={showingOlderPage}
              loadingOlder={loadingOlder}
              followLatest={followLatest}
              focusedSegmentId={focusedSegmentId}
              focusRequestSeq={focusRequestSeq}
              fullSearchOpen={fullSearchOpen}
              searchQuery={searchQuery}
              searchFilter={searchFilter}
              searchResult={meetingSearchResult}
              searchLoading={meetingSearchLoading}
              syncStatus={lastSyncLabel}
              onMeetingTabChange={(tab) => {
                searchSeqRef.current += 1
                setFullSearchOpen(false)
                setMeetingTab(tab)
              }}
              onDetailTabChange={setDetailTab}
              onQueueFilterChange={setQueueFilter}
              onSelectQuestion={(qid) => {
                setSelectedQuestionId(qid)
                if (qid) setDetailTab('answer')
              }}
              onFollowLatestChange={(next) => {
                setFollowLatest(next)
                if (next) {
                  setFocusedSegmentId(null)
                  if (showingOlderPage) {
                    setShowingOlderPage(false)
                    setOlderSegments([])
                  }
                }
              }}
              onClearFocusedSegment={() => setFocusedSegmentId(null)}
              onLoadOlderSegments={async () => {
                if (!activeMeetingId || !nextBefore || loadingOlder) return
                setLoadingOlder(true)
                try {
                  const res = await api<{
                    segments: TranscriptSegment[]
                    has_more?: boolean
                    next_before?: number | null
                  }>(
                    `/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/segments?before=${nextBefore}`,
                  )
                  setOlderSegments((prev) => [...res.segments, ...prev])
                  setShowingOlderPage(true)
                  setFollowLatest(false)
                  setHasMoreOlder(Boolean(res.has_more))
                  setNextBefore(res.next_before ?? null)
                } catch (err) {
                  notify(err instanceof Error ? err.message : '加载更早发言失败')
                } finally {
                  setLoadingOlder(false)
                }
              }}
              onReturnToLatestSegments={() => {
                setShowingOlderPage(false)
                setOlderSegments([])
                setFocusedSegmentId(null)
                setFollowLatest(true)
              }}
              onInspectSegment={(seg) => {
                const sid = seg.segment_id || seg.id
                if (sid && activeMeetingId) {
                  setSourceDialogState({ open: true, meetingId: activeMeetingId, segmentId: sid })
                }
              }}
              onInspectSegmentById={(sid) => {
                if (activeMeetingId) {
                  setSourceDialogState({ open: true, meetingId: activeMeetingId, segmentId: sid })
                }
              }}
              onLocateSegment={(sid) => {
                setFullSearchOpen(false)
                setMeetingTab('transcript')
                setFollowLatest(false)
                setFocusedSegmentId(sid)
                setFocusRequestSeq((n) => n + 1)
              }}
              onAddUtterance={async (text) => {
                if (!activeMeetingId) return
                await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/utterances`, {
                  method: 'POST',
                  body: { text },
                })
                await loadSnapshot(activeMeetingId, false)
              }}
              onOpenQuestionDialog={(prefill = '', editQuestion) => {
                if (!activeMeetingId) return
                setQuestionDialogState({
                  open: true,
                  meetingId: activeMeetingId,
                  prefill,
                  editing: editQuestion ?? null,
                })
              }}
              onOpenPublicQueryDialog={(q) => setPublicQueryTarget(q)}
              onQuestionAction={async (q, action) => {
                try {
                  await api(`/live/v2/questions/${encodeURIComponent(q.id)}/actions`, {
                    method: 'POST',
                    body: { expected_version: q.version, action },
                  })
                  await loadSnapshot(activeMeetingId, false)
                } catch (err) {
                  notify(err instanceof Error ? err.message : '问题操作失败')
                  throw err
                }
              }}
              onMemoryEntryAction={async (entryId, action, questionId) => {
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
              }}
              onSelectAudioSource={handleSelectAudioSource}
              onStartListening={handleStartListening}
              onStopListening={() => {
                if (!activeMeetingId) return
                commitMeetingSelection(activeMeetingId)
                postNative({ action: 'stopCapture', meetingId: activeMeetingId })
              }}
              onToggleResearchAutomation={async () => {
                if (!activeMeetingId || !snapshot) return
                try {
                  const action = snapshot.meeting.research_paused ? 'resume_research' : 'pause_research'
                  await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/controls`, {
                    method: 'POST',
                    body: { action },
                  })
                  await loadSnapshot(activeMeetingId, false)
                } catch (err) {
                  notify(err instanceof Error ? err.message : '切换自动查证状态失败')
                  throw err
                }
              }}
              onRetryCoordinator={async () => {
                if (!activeMeetingId) return
                try {
                  await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/controls`, {
                    method: 'POST',
                    body: { action: 'retry_coordinator' },
                  })
                  await loadSnapshot(activeMeetingId, false)
                } catch (err) {
                  notify(err instanceof Error ? err.message : '重试问题识别失败')
                }
              }}
              onDetectionTaskAction={async (taskId, action) => {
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
              }}
              onRunDemo={async () => {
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
              }}
              onRevokeSpeech={async () => {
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
              }}
              onOpenPermissionsDialog={() => setPermissionsOpen(true)}
              onOpenMeetingInfoDialog={() => setMeetingInfoOpen(true)}
              onOpenActivityDialog={() => setActivityOpen(true)}
              onOpenEndMeetingDialog={() => setEndDialogOpen(true)}
              onOpenSummaryRevisionDialog={() =>
                setSummaryRevState({ open: true, meetingId: activeMeetingId })
              }
              onOpenSummaryFeedbackDialog={() =>
                setMemoryFeedbackTarget({ meetingId: activeMeetingId, surface: 'summary' })
              }
              onOpenMeetingFolder={() =>
                activeMeetingId && postNative({ action: 'openOutput', meetingId: activeMeetingId })
              }
              onOpenAudioSettings={() => navigateTo('settings', 'audio')}
              onOpenMicrophoneSettings={() => postNative({ action: 'openMicrophoneSettings' })}
              onOpenSystemAudioSettings={() => postNative({ action: 'openSystemAudioSettings' })}
              onOpenSettings={() => navigateTo('settings', 'ai')}
              onOpenFilePreview={async (kind) => {
                if (!activeMeetingId) return
                setFilePreviewKind(kind)
                setFilePreviewLoading(true)
                try {
                  const res = await api<{ content?: string }>(
                    `/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/files/${kind}`,
                  )
                  setFilePreviewContent(res.content || '')
                } catch (err) {
                  notify(err instanceof Error ? err.message : '读取会议文件失败')
                  setFilePreviewContent('')
                } finally {
                  setFilePreviewLoading(false)
                }
              }}
              onCloseFilePreview={() => setFilePreviewKind(null)}
              onDownloadTranscript={async () => {
                if (!activeMeetingId) return
                try {
                  const res = await api<{ content?: string; filename?: string }>(
                    `/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/transcript`,
                  )
                  downloadMarkdownFile(
                    res.filename || `${snapshot?.meeting.title || 'transcript'}.md`,
                    res.content || '',
                  )
                } catch (err) {
                  notify(err instanceof Error ? err.message : '导出转写失败')
                }
              }}
              onRetryArchive={async () => {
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
              }}
              onRegenerateSummary={async (regenerate) => {
                if (!activeMeetingId) return
                try {
                  await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/summary`, {
                    method: 'POST',
                    body: { regenerate },
                  })
                  notify('已触发纪要生成')
                  setSummaryContent(null)
                  await loadSnapshot(activeMeetingId, false)
                } catch (err) {
                  notify(err instanceof Error ? err.message : '触发纪要生成失败')
                }
              }}
              onMergeAudio={async () => {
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
              }}
              onOpenRecording={(fileId) =>
                activeMeetingId &&
                postNative({ action: 'openMeetingAudio', meetingId: activeMeetingId, fileId })
              }
              onRetranscribeRecording={(fileId) => {
                if (!activeMeetingId) return
                if (isActiveCaptureState(nativeState?.captureState) && nativeState?.meetingId) {
                  notify('当前有会议正在收听或转写，请先暂停或结束后再重新转写历史录音。')
                  return
                }
                setBindImportTarget(null)
                postNative({ action: 'useMeetingAudio', meetingId: activeMeetingId, fileId })
                setRetranscribeTarget({
                  meetingId: activeMeetingId,
                  title: snapshot?.meeting.title || '本场会议',
                })
                setImportOpen(true)
              }}
              onContinueImport={handleContinueImport}
              onRestartImport={handleRestartImportFromMeeting}
              onSearchFilterChange={setSearchFilter}
              onLoadMoreSearch={() => {
                if (!meetingSearchResult) return
                void runMeetingSearch(
                  searchQuery,
                  meetingSearchResult.segments.length,
                  meetingSearchResult.questions.length,
                  true,
                )
              }}
              onCloseFullSearch={() => setFullSearchOpen(false)}
            />
          )}

          {route === 'vera' && isOwner && (
            <VeraChatView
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
            />
          )}

          {route === 'guide' && (
            <GuideView
              onOpenFirstSetup={() => navigateTo('settings', 'start')}
              onStartMeeting={() => setNewMeetingOpen(true)}
              onImportAudio={openFreshImportDialog}
              onTryDemo={() => void handleTryDemo()}
            />
          )}

          {route === 'settings' && (
            <SettingsView
              api={api}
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
              onSettingsUpdated={setServiceSettings}
              onReloadSettings={async () => {
                await loadSettings()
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
            />
          )}
        </main>
      </div>

      {/* All 16 Dialogs */}
      <StartMeetingDialog
        open={newMeetingOpen}
        effectiveTheme={effectiveTheme}
        onOpenChange={setNewMeetingOpen}
        settings={serviceSettings}
        nativeAvailable={nativeAvailable}
        nativeState={nativeState}
        defaultAudioSource={nativeState?.audioSource || 'system'}
        onCreate={handleStartMeeting}
      />

      <ImportAudioDialog
        open={importOpen}
        effectiveTheme={effectiveTheme}
        onOpenChange={(open) => {
          setImportOpen(open)
          if (!open) {
            setRetranscribeTarget(null)
            setBindImportTarget(null)
          }
        }}
        settings={serviceSettings}
        nativeAvailable={nativeAvailable}
        nativeState={nativeState}
        retranscribeMeetingId={retranscribeTarget?.meetingId ?? null}
        retranscribeMeetingTitle={retranscribeTarget?.title || bindImportTarget?.title}
        onImport={handleImportAudio}
      />

      <SpeechConsentDialog
        open={speechConsentState.open}
        effectiveTheme={effectiveTheme}
        onOpenChange={(open) => setSpeechConsentState((s) => ({ ...s, open }))}
        scope={speechConsentState.scope}
        onConfirm={async () => {
          if (speechConsentState.pendingAction) await speechConsentState.pendingAction()
        }}
      />

      <PermissionsDialog
        open={permissionsOpen}
        effectiveTheme={effectiveTheme}
        onOpenChange={setPermissionsOpen}
        initial={snapshot?.meeting.permissions ?? { model: false, search: false, auto_search: false }}
        onSave={async (perms) => {
          if (!activeMeetingId) return
          await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/permissions`, {
            method: 'POST',
            body: perms,
          })
          notify('本场授权已保存')
          await loadSnapshot(activeMeetingId, false)
        }}
      />

      <EndMeetingDialog
        open={endDialogOpen}
        effectiveTheme={effectiveTheme}
        onOpenChange={setEndDialogOpen}
        meetingTitle={snapshot?.meeting.title || '本场会议'}
        onConfirmEnd={async () => {
          if (!activeMeetingId) return
          await stopNativeCaptureAndWait(activeMeetingId)
          await api(`/live/v2/meetings/${encodeURIComponent(activeMeetingId)}/controls`, {
            method: 'POST',
            body: { action: 'end' },
          })
          notify('会议已结束并开始整理归档')
          await Promise.all([loadHome(), loadSnapshot(activeMeetingId, false)])
        }}
      />

      <SwitchMeetingDialog
        open={switchPendingId !== null}
        effectiveTheme={effectiveTheme}
        onOpenChange={(o) => !o && setSwitchPendingId(null)}
        onConfirmSwitch={async () => {
          const targetId = switchPendingId
          setSwitchPendingId(null)
          if (nativeState?.meetingId) {
            await stopNativeCaptureAndWait(nativeState.meetingId)
          }
          if (targetId) navigateTo('meeting', targetId, { skipSwitchCheck: true })
        }}
      />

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
          await api(`/live/v2/meetings/${encodeURIComponent(mid)}`, {
            method: 'DELETE',
            body: { confirmation },
          })
          notify('会议及本机文件已删除')
          await loadHome()
          if (activeMeetingId === mid) {
            setActiveMeetingId('')
            setSnapshot(null)
            navigateTo('meetings')
          }
        }}
      />

      <MeetingInfoDialog
        open={meetingInfoOpen}
        effectiveTheme={effectiveTheme}
        onOpenChange={setMeetingInfoOpen}
        snapshot={snapshot}
        serverOffsetMs={serverOffsetMs}
        nowMs={nowMs}
        lastSyncLabel={lastSyncLabel}
      />

      <ActivityDialog
        open={activityOpen}
        effectiveTheme={effectiveTheme}
        onOpenChange={setActivityOpen}
        snapshot={snapshot}
      />

      <SummaryRevisionDialog
        open={summaryRevState.open}
        effectiveTheme={effectiveTheme}
        onOpenChange={(open) => setSummaryRevState((s) => ({ ...s, open }))}
        meetingId={summaryRevState.meetingId}
        initialAnchor={summaryRevState.anchor}
        api={api}
        onSaved={() => {
          notify('纪要修订已保存')
          setSummaryContent(null)
          if (activeMeetingId === summaryRevState.meetingId) {
            void loadSummaryMarkdown()
            void loadSnapshot(activeMeetingId, false)
          }
        }}
      />

      <TranscriptSourceDialog
        open={sourceDialogState.open}
        effectiveTheme={effectiveTheme}
        onOpenChange={(open) => setSourceDialogState((s) => ({ ...s, open }))}
        meetingId={sourceDialogState.meetingId}
        segmentId={sourceDialogState.segmentId}
        isOwner={isOwner}
        nativeAvailable={nativeAvailable}
        api={api}
        onLocate={(sid) => {
          if (sourceDialogState.meetingId !== activeMeetingId) {
            navigateTo('meeting', sourceDialogState.meetingId)
          }
          setMeetingTab('transcript')
          setFollowLatest(false)
          setFocusedSegmentId(sid)
          setFocusRequestSeq((n) => n + 1)
        }}
        onCorrected={() => {
          notify('已保存原话更正')
          if (activeMeetingId) void loadSnapshot(activeMeetingId, false)
        }}
      />

      <QuestionDialog
        open={questionDialogState.open}
        effectiveTheme={effectiveTheme}
        onOpenChange={(open) => setQuestionDialogState((s) => ({ ...s, open }))}
        prefill={questionDialogState.prefill}
        editingQuestion={questionDialogState.editing}
        onSubmit={async ({ title, publicQuery, forceWeb }) => {
          const mid = questionDialogState.meetingId || activeMeetingId
          if (!mid) return
          if (questionDialogState.editing) {
            await api(
              `/live/v2/questions/${encodeURIComponent(questionDialogState.editing.id)}`,
              {
                method: 'PATCH',
                body: {
                  expected_version: questionDialogState.editing.version,
                  title,
                  public_query: publicQuery,
                  web_search_requested: forceWeb,
                },
              },
            )
            notify('查证问题已更新')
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

      <SearchQueryDialog
        open={publicQueryTarget !== null}
        effectiveTheme={effectiveTheme}
        onOpenChange={(o) => !o && setPublicQueryTarget(null)}
        question={publicQueryTarget}
        onSubmit={async (q, publicQuery) => {
          await api(`/live/v2/questions/${encodeURIComponent(q.id)}/actions`, {
            method: 'POST',
            body: {
              expected_version: q.version,
              action: 'approve',
              public_query: publicQuery,
              web_search_requested: true,
            },
          })
          notify('已提交公开检索词并开始查证')
          if (activeMeetingId) await loadSnapshot(activeMeetingId, false)
        }}
      />

      <MemoryFeedbackDialog
        open={memoryFeedbackTarget !== null}
        effectiveTheme={effectiveTheme}
        onOpenChange={(o) => !o && setMemoryFeedbackTarget(null)}
        target={memoryFeedbackTarget}
        api={api}
        onSubmitted={() => notify('写法反馈已记录')}
      />

      {/* Positioned bottom-right with gather={false} so it never covers GlassSearch or ripples the calm workspace */}
      <GlassToaster side="bottom" align="end" gather={false} />
    </div>
  )
}

export default App
