import { useCallback, useEffect, useRef, useState } from 'react'
import { postNative } from '../../lib/nativeBridge'
import type { LocalApi } from './LocalMeetingMaterials'
import type { SpeakerFilterValue } from './SpeakerLocalBar'
import type { SpeakerEnrollPayload, SpeakerLabelPayload } from './SpeakerSegmentControl'
import type {
  SpeakerLocalMeetingView,
  SpeakerLocalNamedExportResponse,
  SpeakerLocalProfile,
  SpeakerLocalProfilesResponse,
} from '../../lib/types'

export interface UseSpeakerLocalOptions {
  api?: LocalApi
  meetingId: string | null
  enabledByContext: boolean
  featureEnabledHint: boolean
  meetingState: string
  isListening: boolean
  isImporting: boolean
  lastFinalSegmentKey: string
  onNotify?: (message: string) => void
}

export function useSpeakerLocalMeeting({
  api,
  meetingId,
  enabledByContext,
  featureEnabledHint,
  meetingState,
  isListening,
  isImporting,
  lastFinalSegmentKey,
  onNotify,
}: UseSpeakerLocalOptions) {
  const [view, setView] = useState<SpeakerLocalMeetingView | null>(null)
  const [profiles, setProfiles] = useState<SpeakerLocalProfile[]>([])
  const [loading, setLoading] = useState(false)
  const [filter, setFilter] = useState<SpeakerFilterValue>('all')

  const apiRef = useRef(api)
  apiRef.current = api
  const meetingIdRef = useRef(meetingId)
  meetingIdRef.current = meetingId

  // Reset when switching meetings or leaving context.
  useEffect(() => {
    setView(null)
    setFilter('all')
    if (!enabledByContext || !meetingId) {
      setProfiles([])
    }
  }, [meetingId, enabledByContext])

  const refresh = useCallback(async (quiet = false, includeProfiles = false) => {
    const fn = apiRef.current
    const mid = meetingIdRef.current
    if (!fn || !mid || !enabledByContext) return
    if (!quiet) setLoading(true)
    try {
      const viewPromise = fn<SpeakerLocalMeetingView>(
        `/live/v2/meetings/${encodeURIComponent(mid)}/speaker-local`,
        { fresh: true },
      )
      const profPromise = includeProfiles
        ? fn<SpeakerLocalProfilesResponse>('/live/v2/speaker-local/profiles', { fresh: true })
        : Promise.resolve(null)
      const [nextView, nextProfiles] = await Promise.all([viewPromise, profPromise])
      if (meetingIdRef.current !== mid) return
      setView(nextView)
      if (nextProfiles) setProfiles(nextProfiles.profiles ?? [])
    } catch {
      // Do not clobber existing view on transient poll error.
    } finally {
      if (!quiet && meetingIdRef.current === mid) setLoading(false)
    }
  }, [enabledByContext])

  // Initial load + reload on primitive meeting state / feature flag transitions.
  useEffect(() => {
    if (!enabledByContext || !meetingId) return
    void refresh(false, true)
  }, [enabledByContext, meetingId, featureEnabledHint, meetingState, isImporting, refresh])

  // Poll cleanly while background offline analysis is queued/running (primitive boolean dep).
  const analysisRunning =
    Boolean(enabledByContext && meetingId) &&
    (view?.analysis?.state === 'queued' || view?.analysis?.state === 'running')

  useEffect(() => {
    if (!analysisRunning) return
    const timer = window.setInterval(() => {
      void refresh(true, false)
    }, 1200)
    return () => window.clearInterval(timer)
  }, [analysisRunning, refresh])

  // Refresh smoothly when a new final segment lands during active live capture (primitive string dep).
  const liveActive = Boolean(enabledByContext && meetingId && isListening && view?.feature_enabled && view?.enabled)
  useEffect(() => {
    if (!liveActive || !lastFinalSegmentKey) return
    const timer = window.setTimeout(() => {
      void refresh(true, false)
    }, 650)
    return () => window.clearTimeout(timer)
  }, [liveActive, lastFinalSegmentKey, refresh])

  const toggleMeetingEnabled = useCallback(async (next: boolean) => {
    const fn = apiRef.current
    const mid = meetingIdRef.current
    if (!fn || !mid) return
    const updated = await fn<SpeakerLocalMeetingView>(
      `/live/v2/meetings/${encodeURIComponent(mid)}/speaker-local/consent`,
      { method: 'POST', body: { enabled: next } },
    )
    if (meetingIdRef.current === mid) {
      setView(updated)
      if (!next) setFilter('all')
    }
  }, [])

  const triggerAnalyze = useCallback(async () => {
    const fn = apiRef.current
    const mid = meetingIdRef.current
    if (!fn || !mid) return
    const updated = await fn<SpeakerLocalMeetingView>(
      `/live/v2/meetings/${encodeURIComponent(mid)}/speaker-local/analyze`,
      { method: 'POST', body: {} },
    )
    if (meetingIdRef.current === mid) setView(updated)
    postNative({ action: 'wakeSpeakerLocal' })
  }, [])

  // Reset stale group:* filter if the group disappeared after merge/undo/re-analysis.
  useEffect(() => {
    if (!view || !filter.startsWith('group:')) return
    const gid = filter.slice(6)
    if (!view.groups.some((g) => g.group_id === gid)) {
      setFilter('all')
    }
  }, [view, filter])

  const applyLabel = useCallback(async (payload: SpeakerLabelPayload) => {
    const fn = apiRef.current
    const mid = meetingIdRef.current
    if (!fn || !mid) return
    try {
      const updated = await fn<SpeakerLocalMeetingView>(
        `/live/v2/meetings/${encodeURIComponent(mid)}/speaker-local/label`,
        { method: 'POST', body: payload },
      )
      if (meetingIdRef.current === mid) setView(updated)
    } catch (err) {
      const msg = err instanceof Error ? err.message : '更新发言人标注失败，请重试'
      onNotify?.(msg)
      throw err
    }
  }, [onNotify])

  const undoLabel = useCallback(async () => {
    const fn = apiRef.current
    const mid = meetingIdRef.current
    if (!fn || !mid) return
    const updated = await fn<SpeakerLocalMeetingView>(
      `/live/v2/meetings/${encodeURIComponent(mid)}/speaker-local/label`,
      { method: 'POST', body: { action: 'undo' } },
    )
    if (meetingIdRef.current === mid) setView(updated)
  }, [])

  const enrollVoiceprint = useCallback(async (payload: SpeakerEnrollPayload) => {
    const fn = apiRef.current
    const mid = meetingIdRef.current
    if (!fn || !mid) return
    await fn('/live/v2/speaker-local/profiles/enroll', {
      method: 'POST',
      body: payload,
    })
    postNative({ action: 'wakeSpeakerLocal' })
    onNotify?.('已提交本机声纹提取，可在「设置 → 发言人识别」查看进度与管理')
    await refresh(true, true)
  }, [onNotify, refresh])

  const namedExport = useCallback(async () => {
    const fn = apiRef.current
    const mid = meetingIdRef.current
    if (!fn || !mid) throw new Error('会议不可用')
    return fn<SpeakerLocalNamedExportResponse>(
      `/live/v2/meetings/${encodeURIComponent(mid)}/speaker-local/named-export`,
      { method: 'POST', body: {} },
    )
  }, [])

  return {
    view,
    profiles,
    loading,
    filter,
    setFilter,
    toggleMeetingEnabled,
    triggerAnalyze,
    applyLabel,
    undoLabel,
    enrollVoiceprint,
    namedExport,
  }
}
