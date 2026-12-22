import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError } from '../../lib/api'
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
  const refreshSeqRef = useRef(0)
  const mutationSeqRef = useRef(0)

  const applyViewUpdate = useCallback((nextView: SpeakerLocalMeetingView) => {
    setView((prev) => {
      if (prev && nextView.version < prev.version) return prev
      return nextView
    })
  }, [])

  // Reset when switching meetings or leaving context.
  useEffect(() => {
    refreshSeqRef.current += 1
    mutationSeqRef.current += 1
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
    const rSeq = ++refreshSeqRef.current
    const startMutSeq = mutationSeqRef.current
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
      if (
        meetingIdRef.current !== mid ||
        rSeq !== refreshSeqRef.current ||
        mutationSeqRef.current !== startMutSeq
      ) {
        return
      }
      applyViewUpdate(nextView)
      if (nextProfiles) setProfiles(nextProfiles.profiles ?? [])
    } catch {
      // Do not clobber existing view on transient poll error.
    } finally {
      if (!quiet && meetingIdRef.current === mid) setLoading(false)
    }
  }, [enabledByContext, applyViewUpdate])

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

  // Subscribe to native DesktopHost `zsjh-meeting-dirty` events for zero-polling refresh when late live
  // segment results or background offline analysis complete (G7).
  const dirtySubActive = Boolean(enabledByContext && meetingId)
  useEffect(() => {
    if (!dirtySubActive) return
    let pendingTimer: number | null = null
    const onDirty = (evt: Event) => {
      const detail = (evt as CustomEvent<{ meetingId?: string }>).detail
      if (detail?.meetingId && detail.meetingId !== meetingIdRef.current) return
      if (pendingTimer !== null) return
      pendingTimer = window.setTimeout(() => {
        pendingTimer = null
        void refresh(true, false)
      }, 220)
    }
    window.addEventListener('zsjh-meeting-dirty', onDirty as EventListener)
    return () => {
      window.removeEventListener('zsjh-meeting-dirty', onDirty as EventListener)
      if (pendingTimer !== null) window.clearTimeout(pendingTimer)
    }
  }, [dirtySubActive, refresh])

  const toggleMeetingEnabled = useCallback(async (next: boolean) => {
    const fn = apiRef.current
    const mid = meetingIdRef.current
    if (!fn || !mid) return
    const mSeq = ++mutationSeqRef.current
    const updated = await fn<SpeakerLocalMeetingView>(
      `/live/v2/meetings/${encodeURIComponent(mid)}/speaker-local/consent`,
      { method: 'POST', body: { enabled: next } },
    )
    if (meetingIdRef.current === mid && mSeq === mutationSeqRef.current) {
      applyViewUpdate(updated)
      if (!next) setFilter('all')
    }
    postNative({ action: 'syncLiveSpeakerSession', meetingId: mid, enabled: next })
    postNative({ action: 'wakeSpeakerLocal' })
  }, [applyViewUpdate])

  const triggerAnalyze = useCallback(async () => {
    const fn = apiRef.current
    const mid = meetingIdRef.current
    if (!fn || !mid) return
    const mSeq = ++mutationSeqRef.current
    const updated = await fn<SpeakerLocalMeetingView>(
      `/live/v2/meetings/${encodeURIComponent(mid)}/speaker-local/analyze`,
      { method: 'POST', body: {} },
    )
    if (meetingIdRef.current === mid && mSeq === mutationSeqRef.current) applyViewUpdate(updated)
    postNative({ action: 'wakeSpeakerLocal' })
  }, [applyViewUpdate])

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
    const mSeq = ++mutationSeqRef.current
    try {
      const updated = await fn<SpeakerLocalMeetingView>(
        `/live/v2/meetings/${encodeURIComponent(mid)}/speaker-local/label`,
        { method: 'POST', body: payload },
      )
      if (meetingIdRef.current === mid && mSeq === mutationSeqRef.current) applyViewUpdate(updated)
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        await refresh(true, true)
      }
      const msg = err instanceof Error ? err.message : '更新发言人标注失败，请重试'
      onNotify?.(msg)
      throw err
    }
  }, [onNotify, refresh, applyViewUpdate])

  const undoLabel = useCallback(async () => {
    const fn = apiRef.current
    const mid = meetingIdRef.current
    if (!fn || !mid) return
    const mSeq = ++mutationSeqRef.current
    const updated = await fn<SpeakerLocalMeetingView>(
      `/live/v2/meetings/${encodeURIComponent(mid)}/speaker-local/label`,
      { method: 'POST', body: { action: 'undo' } },
    )
    if (meetingIdRef.current === mid && mSeq === mutationSeqRef.current) applyViewUpdate(updated)
  }, [applyViewUpdate])

  const enrollVoiceprint = useCallback(async (payload: SpeakerEnrollPayload) => {
    const fn = apiRef.current
    const mid = meetingIdRef.current
    if (!fn || !mid) return undefined
    const res = await fn<{ profile_id?: string; display_name?: string }>(
      '/live/v2/speaker-local/profiles/enroll',
      {
        method: 'POST',
        body: payload,
      },
    )
    postNative({ action: 'wakeSpeakerLocal' })
    onNotify?.('已提交本机声纹提取，可在「设置 → 发言人识别」查看进度与管理')
    await refresh(true, true)
    return res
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
