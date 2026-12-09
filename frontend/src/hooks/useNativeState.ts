import { useEffect, useRef, useState } from 'react'
import type { NativeState } from '../lib/types'
import { isNativeAvailable, postNative, readInitialNativeState } from '../lib/nativeBridge'

export function useNativeState(callbacks?: {
  onShowRecording?: (meetingId: string) => void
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

    window.addEventListener('zsjh-native-state', onState)
    window.addEventListener('zsjh-show-recording', onShowRecording)
    window.addEventListener('zsjh-storage-changed', onStorageChanged)
    window.addEventListener('zsjh-meeting-dirty', onMeetingDirty)
    window.addEventListener('zsjh-speech-settings-changed', onSpeechSettingsChanged)
    if (nativeAvailable) {
      postNative({ action: 'requestState' })
    }
    return () => {
      window.removeEventListener('zsjh-native-state', onState)
      window.removeEventListener('zsjh-show-recording', onShowRecording)
      window.removeEventListener('zsjh-storage-changed', onStorageChanged)
      window.removeEventListener('zsjh-meeting-dirty', onMeetingDirty)
      window.removeEventListener('zsjh-speech-settings-changed', onSpeechSettingsChanged)
    }
  }, [nativeAvailable])

  return { nativeState, nativeAvailable }
}
