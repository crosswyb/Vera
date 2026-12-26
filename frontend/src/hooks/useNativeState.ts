import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import type { NativeState } from '../lib/types'
import { isNativeAvailable, postNative, readInitialNativeState } from '../lib/nativeBridge'

export interface AudioLevelsSnapshot {
  sourceLevels?: Record<string, number>
  sourceFrames?: Record<string, number>
}

let latestAudioLevels: AudioLevelsSnapshot | null = null
let activeBridgeCount = 0
let directAudioWindowBound = false
const audioListeners = new Set<() => void>()

function shallowRecordEqual(
  a: Record<string, number> | undefined,
  b: Record<string, number> | undefined,
): boolean {
  if (a === b) return true
  if (!a || !b) return false
  const keysA = Object.keys(a)
  const keysB = Object.keys(b)
  if (keysA.length !== keysB.length) return false
  for (let i = 0; i < keysA.length; i++) {
    const k = keysA[i]
    if (!Object.hasOwn(b, k) || a[k] !== b[k]) return false
  }
  return true
}

function deepEqualValues(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true
  if (typeof a !== typeof b || a === null || b === null || typeof a !== 'object') return false
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false
    for (let i = 0; i < a.length; i++) {
      if (!deepEqualValues(a[i], b[i])) return false
    }
    return true
  }
  const objA = a as Record<string, unknown>
  const objB = b as Record<string, unknown>
  const keysA = Object.keys(objA)
  const keysB = Object.keys(objB)
  if (keysA.length !== keysB.length) return false
  for (let i = 0; i < keysA.length; i++) {
    const k = keysA[i]
    if (!Object.hasOwn(objB, k) || !deepEqualValues(objA[k], objB[k])) return false
  }
  return true
}

function nativeStatesEqualIgnoringAudioLevels(
  prev: NativeState | null,
  next: NativeState | null,
): boolean {
  if (prev === next) return true
  if (!prev || !next) return false
  const prevRec = prev as Record<string, unknown>
  const nextRec = next as Record<string, unknown>
  const keysA = Object.keys(prevRec)
  const keysB = Object.keys(nextRec)
  for (let i = 0; i < keysA.length; i++) {
    const k = keysA[i]
    if (k === 'sourceLevels' || k === 'sourceFrames') continue
    if (!deepEqualValues(prevRec[k], nextRec[k])) return false
  }
  for (let i = 0; i < keysB.length; i++) {
    const k = keysB[i]
    if (k === 'sourceLevels' || k === 'sourceFrames') continue
    if (!Object.hasOwn(prevRec, k) && nextRec[k] !== undefined) return false
  }
  return true
}

function cloneRecord(rec: Record<string, number> | undefined): Record<string, number> | undefined {
  return rec ? { ...rec } : undefined
}

function publishAudioLevels(detail: NativeState | null) {
  if (!detail) return
  const nextLevels = cloneRecord(detail.sourceLevels)
  const nextFrames = cloneRecord(detail.sourceFrames)
  if (
    latestAudioLevels &&
    shallowRecordEqual(latestAudioLevels.sourceLevels, nextLevels) &&
    shallowRecordEqual(latestAudioLevels.sourceFrames, nextFrames)
  ) {
    return
  }
  latestAudioLevels = { sourceLevels: nextLevels, sourceFrames: nextFrames }
  audioListeners.forEach((listener) => listener())
}

function onDirectNativeAudioEvent(event: Event) {
  const detail = (event as CustomEvent<NativeState>).detail
  if (detail && typeof detail === 'object') {
    publishAudioLevels(detail)
  }
}

function subscribeAudioLevels(listener: () => void): () => void {
  audioListeners.add(listener)
  if (activeBridgeCount === 0 && !directAudioWindowBound && typeof window !== 'undefined') {
    directAudioWindowBound = true
    window.addEventListener('zsjh-native-state', onDirectNativeAudioEvent)
  }
  return () => {
    audioListeners.delete(listener)
    if (audioListeners.size === 0 && directAudioWindowBound && typeof window !== 'undefined') {
      directAudioWindowBound = false
      window.removeEventListener('zsjh-native-state', onDirectNativeAudioEvent)
    }
    if (audioListeners.size === 0 && activeBridgeCount === 0) {
      latestAudioLevels = null
    }
  }
}

function subscribeNoop(): () => void {
  return () => {}
}

function getAudioLevelsSnapshot(): AudioLevelsSnapshot | null {
  return latestAudioLevels
}

function getNullAudioLevels(): AudioLevelsSnapshot | null {
  return null
}

/**
 * Subscribe to high-frequency (1-2Hz) native audio level/frame updates only when
 * the Audio Monitor popover is visible, preventing root App re-renders.
 */
export function useAudioLevels(enabled: boolean): AudioLevelsSnapshot | null {
  return useSyncExternalStore(
    enabled ? subscribeAudioLevels : subscribeNoop,
    enabled ? getAudioLevelsSnapshot : getNullAudioLevels,
    getNullAudioLevels,
  )
}

export function useNativeState(callbacks?: {
  onShowRecording?: (meetingId: string) => void
  onVaultRoute?: (meetingId: string, segmentId?: string, revision?: number) => void
  onStorageChanged?: () => void
  onMeetingDirty?: (meetingId?: string) => void
  onSpeechSettingsChanged?: () => void
  onSpeechInputChange?: (kind: 'live' | 'file', source?: NativeState['audioSource']) => void
}) {
  const [nativeState, setNativeState] = useState<NativeState | null>(() => readInitialNativeState())
  const nativeStateRef = useRef<NativeState | null>(nativeState)
  nativeStateRef.current = nativeState
  const nativeAvailable = isNativeAvailable()
  const callbacksRef = useRef(callbacks)
  callbacksRef.current = callbacks

  useEffect(() => {
    activeBridgeCount += 1
    if (directAudioWindowBound && typeof window !== 'undefined') {
      directAudioWindowBound = false
      window.removeEventListener('zsjh-native-state', onDirectNativeAudioEvent)
    }
    if (nativeStateRef.current) {
      publishAudioLevels(nativeStateRef.current)
    }
    const onState = (event: Event) => {
      const detail = (event as CustomEvent<NativeState>).detail
      if (detail && typeof detail === 'object') {
        publishAudioLevels(detail)
        if (nativeStatesEqualIgnoringAudioLevels(nativeStateRef.current, detail)) {
          return
        }
        // Two native events may be batched into a single render. Observe
        // A → B → A at the event boundary before React drops the middle state.
        const previous = nativeStateRef.current
        if (previous) {
          if (detail.speechLiveProvider && previous.speechLiveProvider &&
              detail.speechLiveProvider !== previous.speechLiveProvider) {
            callbacksRef.current?.onSpeechInputChange?.('live')
          } else if (detail.audioSourceRevision !== previous.audioSourceRevision ||
                     (detail.audioSource && detail.audioSource !== (previous.audioSource || 'system'))) {
            callbacksRef.current?.onSpeechInputChange?.('live', detail.audioSource)
          }
          if (detail.speechFileProvider && previous.speechFileProvider &&
              detail.speechFileProvider !== previous.speechFileProvider) {
            callbacksRef.current?.onSpeechInputChange?.('file')
          }
        }
        nativeStateRef.current = detail
        setNativeState(detail)
      }
    }
    const onShowRecording = (event: Event) => {
      const meetingId = (event as CustomEvent<string>).detail
      if (typeof meetingId === 'string' && meetingId) {
        callbacksRef.current?.onShowRecording?.(meetingId)
      }
    }
    const onStorageChanged = () => {
      callbacksRef.current?.onStorageChanged?.()
    }
    const onMeetingDirty = (event: Event) => {
      const detail = (event as CustomEvent<{ meetingId?: string } | undefined>).detail
      callbacksRef.current?.onMeetingDirty?.(detail?.meetingId)
    }
    const onSpeechSettingsChanged = () => {
      callbacksRef.current?.onSpeechSettingsChanged?.()
    }

    const onVaultRoute = (event: Event) => {
      const d = (event as CustomEvent<{meetingId?: string; segmentId?: string; revision?: number}>).detail
      if (!d || typeof d.meetingId !== 'string' || !/^[a-zA-Z0-9_-]{1,120}$/.test(d.meetingId)) return
      if (d.segmentId !== undefined && (typeof d.segmentId !== 'string' || !/^[a-zA-Z0-9_-]{1,120}$/.test(d.segmentId))) return
      if (d.segmentId && (!Number.isSafeInteger(d.revision) || (d.revision??0)<1)) return
      callbacksRef.current?.onVaultRoute?.(d.meetingId, d.segmentId,d.revision)
    }
    window.addEventListener('vera-vault-route', onVaultRoute)
    window.addEventListener('zsjh-native-state' , onState)
    window.addEventListener('zsjh-show-recording', onShowRecording)
    window.addEventListener('zsjh-storage-changed', onStorageChanged)
    window.addEventListener('zsjh-meeting-dirty', onMeetingDirty)
    window.addEventListener('zsjh-speech-settings-changed', onSpeechSettingsChanged)
    if (nativeAvailable) {
      postNative({ action: 'requestState' })
    }
    return () => {
      activeBridgeCount = Math.max(0, activeBridgeCount - 1)
      if (activeBridgeCount === 0 && audioListeners.size === 0) {
        latestAudioLevels = null
      } else if (activeBridgeCount === 0 && audioListeners.size > 0 && !directAudioWindowBound) {
        directAudioWindowBound = true
        window.addEventListener('zsjh-native-state', onDirectNativeAudioEvent)
      }
      window.removeEventListener('vera-vault-route', onVaultRoute)
      window.removeEventListener('zsjh-native-state', onState)
      window.removeEventListener('zsjh-show-recording', onShowRecording)
      window.removeEventListener('zsjh-storage-changed', onStorageChanged)
      window.removeEventListener('zsjh-meeting-dirty', onMeetingDirty)
      window.removeEventListener('zsjh-speech-settings-changed', onSpeechSettingsChanged)
    }
  }, [nativeAvailable])

  return { nativeState, nativeAvailable }
}
