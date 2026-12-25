import { SPEECH_SOURCE_LABELS } from '../../lib/format'
import type { SpeakerLocalGroup, TranscriptSegment } from '../../lib/types'

export function isGroupNamed(
  group: Pick<SpeakerLocalGroup, 'has_group_label' | 'confirmed' | 'tentative_count'>,
): boolean {
  return Boolean(group.has_group_label ?? (group.confirmed || (group.tentative_count ?? 0) > 0))
}

export function deriveSpeakerLiveFollowMode(params: {
  isAudioFileMeeting: boolean
  isEnded: boolean
  isBoundToNative: boolean
  captureState?: string | null
  isImportingActive: boolean
}): boolean {
  if (params.isAudioFileMeeting) return params.isImportingActive
  const nativeCaptureActive =
    params.isBoundToNative &&
    (params.captureState === 'starting' ||
      params.captureState === 'listening' ||
      params.captureState === 'stopping')
  return !params.isEnded || nativeCaptureActive
}

export function speakerError(error: unknown, fallback: string) {
  const message = error instanceof Error ? error.message : error
  return typeof message === 'string' && /[\u4e00-\u9fff]/.test(message) ? message : fallback
}

export function groupChanged(original: SpeakerLocalGroup, current: SpeakerLocalGroup) {
  return original.group_id !== current.group_id ||
    original.group_state_token !== current.group_state_token ||
    original.segment_count !== current.segment_count
}

export function GroupChangeNotice({ original, current, target = false }: {
  original: SpeakerLocalGroup
  current: SpeakerLocalGroup
  target?: boolean
}) {
  if (!groupChanged(original, current)) return null
  return (
    <p role="status" className="rounded-[7px] bg-[var(--warning-bg)] px-2.5 py-1.5 text-[12px] text-[var(--warning)]">
      {target ? '目标组' : '本组'}「{original.label_display}」已更新
      {current.label_display !== original.label_display && `为「${current.label_display}」`}
      （原 {original.segment_count} 句 → 现 {current.segment_count} 句）。
      {original.segment_count === current.segment_count ? '成员或标注状态已改变。' : ''}
      请核对后再操作。
    </p>
  )
}

export function audioWindow(segment?: TranscriptSegment) {
  if (!segment) return ''
  return JSON.stringify([segment.recording_id, segment.capture_epoch, segment.source, segment.audio_start_ms, segment.audio_end_ms])
}

function previewTime(segment: TranscriptSegment) {
  if (typeof segment.occurred_at === 'string') {
    const time = segment.occurred_at.match(/\d{2}:\d{2}:\d{2}/)
    if (time) return time[0]
  } else if (typeof segment.occurred_at === 'number') {
    const date = new Date(segment.occurred_at > 1e11 ? segment.occurred_at : segment.occurred_at * 1000)
    if (Number.isFinite(date.getTime())) return date.toTimeString().slice(0, 8)
  }
  return ''
}

export function excerptSource(segment: TranscriptSegment) {
  const source = SPEECH_SOURCE_LABELS[segment.source] || (segment.source === 'merged' ? '合轨录音' : '本机录音')
  const time = previewTime(segment)
  const start = segment.audio_start_ms
  const end = segment.audio_end_ms
  const window = typeof start === 'number' && typeof end === 'number'
    ? ` · ${start / 1000}–${end / 1000} 秒` : ''
  return `${source}${time ? ' [' + time + ']' : ''}${window}`
}

export function SpeakerExcerpt({ segment, label = '原话' }: { segment?: TranscriptSegment; label?: string }) {
  if (!segment) return null
  return (
    <p className="rounded-[7px] border border-[var(--line)] bg-[var(--panel)] px-2.5 py-1.5 text-[11.5px] text-[var(--muted)] leading-relaxed break-words">
      {label} · {excerptSource(segment)}
      <span className="ml-1.5 text-[var(--body-ink)]">{segment.text.trim().slice(0, 100)}{segment.text.trim().length > 100 && '…'}</span>
    </p>
  )
}
