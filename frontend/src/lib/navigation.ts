import type { MeetingRecord, NativeState, RouteKind } from './types'

export interface BackgroundLiveMeetingInfo {
  id: string
  title: string
  elapsed?: string
  captureState: string
}

export function isActiveCaptureState(captureState?: string | null): boolean {
  return (
    captureState === 'listening' ||
    captureState === 'starting' ||
    captureState === 'importing'
  )
}

/**
 * Single-active-meeting navigation guard:
 * - Browsing any completed ('ended') historical meeting is strictly read-only
 *   and must NEVER force pausing an ongoing live capture or audio import.
 * - Switching from the capturing meeting to another 'active' meeting still prompts
 *   confirmation before pausing capture.
 */
export function shouldPromptSwitchMeeting(params: {
  nextRoute: RouteKind
  targetMeetingId?: string
  skipSwitchCheck?: boolean
  nativeState: NativeState | null
  meetings: MeetingRecord[]
}): boolean {
  const { nextRoute, targetMeetingId, skipSwitchCheck, nativeState, meetings } = params
  if (skipSwitchCheck || nextRoute !== 'meeting' || !targetMeetingId) return false

  const capturingMid = nativeState?.meetingId
  if (!capturingMid || capturingMid === targetMeetingId) return false
  if (!isActiveCaptureState(nativeState?.captureState)) return false

  const targetMeeting = meetings.find((m) => m.id === targetMeetingId)
  if (targetMeeting?.state === 'ended') return false

  return true
}

export function resolveBackgroundLiveMeeting(params: {
  meetings: MeetingRecord[]
  nativeState: NativeState | null
  viewedMeetingId: string
}): BackgroundLiveMeetingInfo | null {
  const { meetings, nativeState, viewedMeetingId } = params
  const capturingMid = nativeState?.meetingId
  const captureState = nativeState?.captureState

  if (
    capturingMid &&
    capturingMid !== viewedMeetingId &&
    (captureState === 'listening' || captureState === 'starting')
  ) {
    const matched = meetings.find((m) => m.id === capturingMid)
    const elapsed =
      nativeState?.backgroundRecording?.meetingId === capturingMid
        ? nativeState.backgroundRecording.elapsed
        : undefined
    return {
      id: capturingMid,
      title: matched?.title || '正在进行的会议',
      elapsed,
      captureState,
    }
  }

  return null
}
