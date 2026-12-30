import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { ApiError } from '../../lib/api'
import { postNative } from '../../lib/nativeBridge'
import type { LocalApi } from './LocalMeetingMaterials'
import { speakerError } from './SpeakerEditScope'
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
  const currentView = useRef(view)
  currentView.current = view
  const notifyRef = useRef(onNotify)
  notifyRef.current = onNotify
  const refreshSeqRef = useRef(0)
  const mutationSeqRef = useRef(0)
  const inFlightRef = useRef<{ mid: string; controller: AbortController } | null>(null)
  const queuedRefreshRef = useRef<{ quiet: boolean; includeProfiles: boolean } | null>(null)

  const applyViewUpdate = useCallback((nextView: SpeakerLocalMeetingView) => {
    setView((prev) => {
      if (prev && nextView.version < prev.version) return prev
      return nextView
    })
  }, [])

  // Reset when switching meetings or leaving context; abort any in-flight poll cleanly.
  useLayoutEffect(() => {
    refreshSeqRef.current += 1
    mutationSeqRef.current += 1
    inFlightRef.current?.controller.abort()
    inFlightRef.current = null
    queuedRefreshRef.current = null
    setView(null)
    setFilter('all')
    setProfiles([])
    setLoading(false)
    return () => {
      inFlightRef.current?.controller.abort()
      inFlightRef.current = null
      queuedRefreshRef.current = null
    }
  }, [meetingId, enabledByContext])

  const refresh = useCallback(async (quiet = false, includeProfiles = false, force = false): Promise<boolean | undefined> => {
    const fn = apiRef.current
    const mid = meetingIdRef.current
    if (!fn || !mid || !enabledByContext) return
    if (inFlightRef.current && inFlightRef.current.mid === mid) {
      if (!force) {
        const prev = queuedRefreshRef.current
        queuedRefreshRef.current = {
          quiet: prev ? prev.quiet && quiet : quiet,
          includeProfiles: Boolean(prev?.includeProfiles || includeProfiles),
        }
        return
      }
      inFlightRef.current.controller.abort()
      inFlightRef.current = null
    }
    const controller = new AbortController()
    inFlightRef.current = { mid, controller }
    const rSeq = ++refreshSeqRef.current
    const startMutSeq = mutationSeqRef.current
    if (!quiet) setLoading(true)
    try {
      const viewPromise = fn<SpeakerLocalMeetingView>(
        `/live/v2/meetings/${encodeURIComponent(mid)}/speaker-local`,
        { signal: controller.signal },
      )
      const profPromise = includeProfiles
        ? fn<SpeakerLocalProfilesResponse>('/live/v2/speaker-local/profiles', { signal: controller.signal })
        : Promise.resolve(null)
      const [nextView, nextProfiles] = await Promise.all([viewPromise, profPromise])
      if (
        controller.signal.aborted ||
        meetingIdRef.current !== mid ||
        rSeq !== refreshSeqRef.current ||
        mutationSeqRef.current !== startMutSeq
      ) {
        return
      }
      if (nextView.version >= (currentView.current?.version ?? 0)) {
        for (const pending of currentView.current?.voice_pending ?? []) {
          if (nextView.voice_pending?.some(item => item.sample_id === pending.sample_id)) continue
          notifyRef.current?.(nextView.voice_registered?.includes(pending.sample_id)
            ? `已在本机记住${pending.name}的声纹`
            : '本次未保存声纹，已保留本场称呼。')
        }
      }
      applyViewUpdate(nextView)
      if (nextProfiles) setProfiles(nextProfiles.profiles ?? [])
      return true
    } catch {
      // Keep the last known view on transient poll errors or intentional aborts.
      if (!controller.signal.aborted && !quiet && meetingIdRef.current === mid && rSeq === refreshSeqRef.current) {
        notifyRef.current?.('发言人信息刷新失败，请稍后重试。')
      }
      return false
    } finally {
      if (inFlightRef.current?.controller === controller) {
        inFlightRef.current = null
      }
      if (!quiet && meetingIdRef.current === mid) setLoading(false)
      if (!controller.signal.aborted && meetingIdRef.current === mid && enabledByContext && !inFlightRef.current) {
        const queued = queuedRefreshRef.current
        if (queued) {
          queuedRefreshRef.current = null
          void refresh(queued.quiet, queued.includeProfiles, false)
        }
      }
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
    (view?.analysis?.state === 'queued' || view?.analysis?.state === 'running' || Boolean(view?.voice_pending?.length))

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
  // segment results, background offline analysis, or global profile/vault activations (`meetingId === ''`) complete (G7).
  const dirtySubActive = Boolean(enabledByContext && meetingId)
  useEffect(() => {
    if (!dirtySubActive) return
    let pendingTimer: number | null = null
    let pendingNeedProfiles = false
    const onDirty = (evt: Event) => {
      const detail = (evt as CustomEvent<{ meetingId?: string; type?: string; kind?: string } | undefined>).detail
      if (detail?.meetingId && detail.meetingId !== meetingIdRef.current) return
      const eventType = detail?.type ?? detail?.kind
      if (eventType === 'transcript.interim' || eventType === 'audio.level') return
      if (!detail?.meetingId) pendingNeedProfiles = true
      if (pendingTimer !== null) return
      pendingTimer = window.setTimeout(() => {
        const needProfiles = pendingNeedProfiles
        pendingNeedProfiles = false
        pendingTimer = null
        void refresh(true, needProfiles)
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

  const handleFailure = useCallback(async (err: unknown, fallback: string) => {
    if (meetingIdRef.current !== meetingId) return
    if (err instanceof ApiError && err.status === 409) {
      const refreshed = await refresh(true, true, true)
      if (meetingIdRef.current !== meetingId) return
      if (refreshed === false) {
        onNotify?.('发言人信息已变化，刷新失败，请稍后重试。')
        return
      }
    }
    onNotify?.(speakerError(err, fallback))
  }, [meetingId, refresh, onNotify])

  const triggerAnalyze = useCallback(async (historyConsentToken?: string) => {
    const fn = apiRef.current
    const current = currentView.current
    if (!fn || !meetingId || meetingIdRef.current !== meetingId || !current?.feature_enabled || !current.enabled) {
      throw new Error('请先开启本场发言人识别。')
    }
    if (current.history_consent_required
      ? !historyConsentToken || historyConsentToken !== current.consent_token
      : historyConsentToken !== undefined) {
      throw new Error('录音授权范围已更新，请重新确认。')
    }
    const body = historyConsentToken
      ? { include_history: true, expected_consent_token: historyConsentToken }
      : {}
    const mSeq = ++mutationSeqRef.current
    try {
      const updated = await fn<SpeakerLocalMeetingView>(
        `/live/v2/meetings/${encodeURIComponent(meetingId)}/speaker-local/analyze`,
        { method: 'POST', body },
      )
      if (meetingIdRef.current === meetingId && mSeq === mutationSeqRef.current) applyViewUpdate(updated)
      postNative({ action: 'wakeSpeakerLocal' })
    } catch (err) {
      await handleFailure(err, '提交发言人分析失败，请稍后重试。')
      throw err
    }
  }, [meetingId, handleFailure, applyViewUpdate])

  // Reset stale group:* filter if the group disappeared after merge/undo/re-analysis.
  useEffect(() => {
    if (!view || !filter.startsWith('group:')) return
    const gid = filter.slice(6)
    if (!view.groups.some((g) => g.group_id === gid)) {
      setFilter('all')
    }
  }, [view, filter])

  const applyLabel = useCallback(async (payload: SpeakerLabelPayload | { action: 'undo' }) => {
    const fn = apiRef.current
    if (!fn || !meetingId || meetingIdRef.current !== meetingId || !currentView.current?.enabled ||
        !currentView.current.feature_enabled) throw new Error('本场发言人识别已关闭，请刷新后重试。')
    const mSeq = ++mutationSeqRef.current
    try {
      const updated = await fn<SpeakerLocalMeetingView>(
        `/live/v2/meetings/${encodeURIComponent(meetingId)}/speaker-local/label`,
        { method: 'POST', body: payload },
      )
      postNative({ action: 'wakeSpeakerLocal' })
      if (meetingIdRef.current === meetingId && mSeq === mutationSeqRef.current) {
        applyViewUpdate(updated)
        onNotify?.(updated.voice_notice ?? (payload.action === 'undo' ? '已撤销上一次标注。' : '发言人标注已更新。'))
        if (updated.voice_notice) await refresh(true, true, true)
      }
    } catch (err) {
      await handleFailure(err, '更新发言人标注失败，请刷新后重试。')
      throw err
    }
  }, [meetingId, onNotify, handleFailure, applyViewUpdate, refresh])

  const cancelVoice = useCallback(async (profileId: string, sampleId: string) => {
    const fn = apiRef.current
    if (!fn || !meetingId || meetingIdRef.current !== meetingId) return
    try {
      await fn(`/live/v2/speaker-local/profiles/${profileId}/samples/${sampleId}`, {
        method: 'DELETE', body: {},
      })
      postNative({ action: 'wakeSpeakerLocal' })
      if (meetingIdRef.current === meetingId) await refresh(true, true, true)
    } catch (err) {
      await handleFailure(err, '取消登记失败，请重试。')
    }
  }, [meetingId, refresh, handleFailure])

  const undoLabel = useCallback(() => applyLabel({ action: 'undo' }), [applyLabel])

  const enrollVoiceprint = useCallback(async (payload: SpeakerEnrollPayload) => {
    const fn = apiRef.current
    if (!fn || !meetingId || payload.meeting_id !== meetingId || meetingIdRef.current !== meetingId ||
        !currentView.current?.enabled || !currentView.current.feature_enabled) {
      throw new Error('当前会议或授权已变化，请刷新后再登记。')
    }
    try {
      const res = await fn<{ profile_id?: string; display_name?: string }>(
        '/live/v2/speaker-local/profiles/enroll',
        { method: 'POST', body: payload },
      )
      postNative({ action: 'wakeSpeakerLocal' })
      if (meetingIdRef.current === meetingId) {
        onNotify?.('已提交本机声纹提取，可在「设置 → 发言人识别」查看进度与管理')
        await refresh(true, true, true)
      }
      return res
    } catch (err) {
      await handleFailure(err, '声纹登记失败，请核对原话后重试。')
      throw err
    }
  }, [meetingId, onNotify, refresh, handleFailure])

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
    cancelVoice,
    enrollVoiceprint,
    namedExport,
  }
}
