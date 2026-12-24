import { useEffect, useRef, useState } from 'react'
import type { NativeState } from '../lib/types'
import { isNativeAvailable, postNative, readInitialNativeState } from '../lib/nativeBridge'

export function useNativeState(callbacks?: {
  onShowRecording?: (meetingId: string) => void
  onVaultRoute?: (meetingId: string, segmentId?: string, revision?: number) => void
  onStorageChanged?: () => void
  onMeetingDirty?: (meetingId?: string) => void
  onSpeechSettingsChanged?: () => void
}) {
  const [nativeState, setNativeState] = useState<NativeState | null>(() => readInitialNativeState())
  const nativeAvailable = isNativeAvailable()
  const callbacksRef = useRef(callbacks)
  callbacksRef.current = callbacks

  useEffect(() => {
    const onState = (event: Event) => {
      const detail = (event as CustomEvent<NativeState>).detail
      if (detail && typeof detail === 'object') {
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
