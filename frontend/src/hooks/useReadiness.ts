import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { postNative } from '../lib/nativeBridge'
import { ApiError } from '../lib/api'
import type { NativeState } from '../lib/types'
import {
  deviceScope,
  isOccupied,
  tracks,
  type Api,
  type Evidence,
  type Mode,
  type ProbeTarget,
  type Progress,
  type Readiness,
} from '../lib/readiness'

export function useWorkspaceReadiness(api: Api, scope: number | null, storageRevision: number) {
  const [loaded, setLoaded] = useState<{ scope: number; data: Readiness }>()
  const [failed, setFailed] = useState(false)
  const [saveFailed, setSaveFailed] = useState(false)
  const sequence = useRef(0)
  const progressQueue = useRef(Promise.resolve())
  const latestProgress = useRef<Progress | undefined>(undefined)
  const active = useRef(scope)
  const refresh = useCallback(async () => {
    if (scope === null) return
    const id = ++sequence.current
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        const data = await api<Readiness>('/live/v2/readiness', { fresh: true, timeoutMs: 5000 })
        if (id !== sequence.current) return
        if (data?.progress?.version !== 1) {
          setLoaded(undefined)
          break
        }
        setLoaded((previous) => ({
          scope,
          data:
            previous?.scope === scope && latestProgress.current ? { ...data, progress: previous.data.progress } : data,
        }))
        setFailed(false)
        return data
      } catch (err) {
        if (id !== sequence.current) return
        if (err instanceof ApiError && err.status >= 400 && err.status < 500 && err.status !== 408) {
          setLoaded(undefined)
          break
        }
      }
    }
    setFailed(true)
  }, [api, scope])

  useLayoutEffect(() => {
    active.current = scope
    latestProgress.current = undefined
    setFailed(false)
    setSaveFailed(false)
    setLoaded(undefined)
    return () => {
      active.current = null
      sequence.current++
    }
  }, [scope])
  useEffect(() => {
    void refresh()
  }, [refresh, storageRevision])

  const save = useCallback(
    (progress: Progress) => {
      if (active.current !== scope || scope === null) return
      latestProgress.current = progress
      setLoaded((prev) => (prev?.scope === scope ? { scope, data: { ...prev.data, progress } } : prev))
      progressQueue.current = progressQueue.current.then(async () => {
        if (active.current !== scope) return
        try {
          await api('/live/v2/readiness/progress', { method: 'PUT', body: progress, timeoutMs: 5000 })
          if (active.current === scope && latestProgress.current === progress) {
            latestProgress.current = undefined
            setSaveFailed(false)
          }
        } catch {
          if (active.current === scope && latestProgress.current === progress) {
            latestProgress.current = undefined
            setSaveFailed(true)
            void refresh()
          }
        }
      })
    },
    [api, scope, refresh],
  )
  return { data: loaded?.scope === scope ? loaded.data : undefined, refresh, save, failed, saveFailed }
}

type Pending = { id: string; target: ProbeTarget; scope: string; attempts: number; recognize: boolean }
export function useInputProbe(
  native: NativeState,
  mode: Mode,
  engine: string,
  installed: boolean,
  speakerReady: boolean,
  initial?: Partial<Record<ProbeTarget, Evidence>>,
) {
  const [pending, setPending] = useState<Pending>()
  const [evidence, setEvidence] = useState<Partial<Record<ProbeTarget, Evidence>>>(initial ?? {})
  const active = useRef<Pending | undefined>(undefined)
  const kind = mode === 'file' ? 'file' : 'live'
  const sampleScope = JSON.stringify([kind, engine, installed])
  const micScope = JSON.stringify(deviceScope('microphone', native).slice(0, 2))
  const permission = native.microphonePermission
  const outputScope = JSON.stringify(deviceScope('system', native))
  const scopeFor = (target: ProbeTarget, recognize: boolean) =>
    JSON.stringify([
      target === 'speaker'
        ? speakerReady
        : target === 'sample'
          ? kind
          : target === 'microphone'
            ? micScope
            : outputScope,
      recognize ? sampleScope : null,
    ])
  const busy = isOccupied(native)
  const result = native.readinessProbe
  const current = pending && pending.id === result?.requestId ? result : null

  const stop = useCallback(() => {
    const job = active.current
    if (!job) return
    active.current = undefined
    setPending(undefined)
    postNative({ action: 'cancelReadinessProbe', requestId: job.id })
  }, [])
  useLayoutEffect(() => () => stop(), [stop])
  useLayoutEffect(() => {
    if (
      busy ||
      (pending &&
        (pending.scope !== scopeFor(pending.target, pending.recognize) ||
          (pending.target === 'microphone' && (permission === 'denied' || permission === 'restricted'))))
    )
      stop()
    setEvidence((previous) => {
      const next = { ...previous }
      for (const target of ['sample', 'microphone', 'system', 'speaker'] as const) {
        const item = previous[target]
        if (
          busy ||
          !item ||
          item.scope !== scopeFor(target, !!item.recognize) ||
          (target === 'microphone' && item.permission !== permission) ||
          (target !== 'sample' && target !== 'speaker' && !tracks(mode).includes(target))
        ) {
          delete next[target]
        }
      }
      return next
    })
  }, [micScope, outputScope, permission, sampleScope, mode, busy, speakerReady, stop])

  const finish = useCallback(
    (job: Pending, response: NonNullable<NativeState['readinessProbe']>) => {
      if (active.current !== job) return
      active.current = undefined
      setPending(undefined)
      if (response.text) postNative({ action: 'clearReadinessResult', requestId: job.id })
      if (response.status === 'cancelled') return
      const success = response.status === 'signal' || response.status === 'passed'
      const item = {
        ...response,
        scope: job.scope,
        recognize: job.recognize,
        permission,
        at: Date.now(),
        attempts: success ? 0 : job.attempts + (response.reason === 'busy' ? 0 : 1),
      }
      setEvidence((prev) => ({ ...prev, [job.target]: item }))
    },
    [permission],
  )

  useEffect(() => {
    if (!pending) return
    const timer = window.setTimeout(() => {
      if (active.current !== pending) return
      postNative({ action: 'cancelReadinessProbe', requestId: pending.id })
      finish(pending, {
        requestId: pending.id,
        status: 'failed',
        reason: 'timeout',
      })
    }, 60000)
    return () => window.clearTimeout(timer)
  }, [pending, finish])
  useEffect(() => {
    if (pending && current && !['running', 'recognizing'].includes(current.status)) finish(pending, current)
  }, [pending, current, finish])

  function start(target: ProbeTarget, recognize: boolean) {
    if (busy || active.current || native.readinessBusy || !native.ready) return
    if (target === 'speaker' && (!speakerReady || recognize)) return
    if (target !== 'sample' && target !== 'speaker' && !tracks(mode).includes(target)) return
    if (recognize && (!installed || !['apple_local', 'qwen_local'].includes(engine))) return
    const attempts = evidence[target]?.attempts ?? 0
    if (attempts >= 2) return
    const job = { id: crypto.randomUUID(), target, scope: scopeFor(target, recognize), attempts, recognize }
    active.current = job
    setPending(job)
    setEvidence((prev) => ({ ...prev, [target]: undefined }))
    if (
      !postNative({
        action: 'startReadinessProbe',
        requestId: job.id,
        audioSource: target === 'sample' || target === 'speaker' ? undefined : target,
        expectedSpeechProvider: recognize ? engine : undefined,
        speechPurpose: target === 'speaker' ? 'speaker' : kind,
      })
    )
      finish(job, { requestId: job.id, status: 'failed', reason: 'unavailable' })
  }
  function acceptQuiet(target: ProbeTarget, accepted: boolean) {
    setEvidence((prev) =>
      prev[target]?.status === 'silent' ? { ...prev, [target]: { ...prev[target], accepted } } : prev,
    )
  }
  return { start, stop, pending, current, evidence, acceptQuiet }
}
