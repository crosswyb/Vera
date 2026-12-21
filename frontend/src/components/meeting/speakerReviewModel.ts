import type { TranscriptSegment } from '../../lib/types'

export type Ref = { segment_id: string; revision: number }
export type ReviewAction = 'label' | 'clear' | 'merge' | 'split'
export const actionLabels: Record<ReviewAction, string> = {
  label: '填写本场称呼', clear: '清除称呼', merge: '合并所选声音组', split: '将所选段拆为一组',
}
export type ReviewItem = Ref & {
  state: 'anonymous' | 'confirmed' | 'multiple' | 'stale' | 'unavailable' | 'unresolved'
  attribution_version: number; display_name?: string; group?: string; manual_group?: string
  source?: string; epoch?: string; basis_state?: string; review_required?: boolean; evidence_link_version?:number
}
export type ReviewView = { state: 'off' | 'meeting_only'; authorization_version: number; items: ReviewItem[] }
export type Preview = Omit<ReviewView, 'state'> & { preview_id: string; action: ReviewAction; display_name?: string | null }
export function validRefs(segments: TranscriptSegment[], mid: string): (TranscriptSegment & Ref)[] {
  return segments.filter((s): s is TranscriptSegment & Ref => s.meeting_id === mid &&
    s.type === 'transcript.final' && !s.retracted && !s.interim && !s.transcript_disputed &&
    typeof s.segment_id === 'string' && !!s.segment_id && Number.isSafeInteger(s.revision) && s.revision! >= 1)
}
export const toRef = ({ segment_id, revision }: Ref): Ref => ({ segment_id, revision })
const states = new Set(['anonymous', 'confirmed', 'multiple', 'stale', 'unavailable', 'unresolved'])
export function matchesRefs(items: ReviewItem[], refs: Ref[]) {
  return Array.isArray(items) && items.length === refs.length && refs.every((ref, i) => {
    const row = items[i]
    return row && row.segment_id === ref.segment_id && row.revision === ref.revision &&
      Number.isSafeInteger(row.attribution_version) && row.attribution_version >= 0 && states.has(row.state) &&
      (row.state !== 'confirmed' || (typeof row.display_name === 'string' && !!row.display_name.trim()))
  })
}
export const isEditable = (item: ReviewItem) => !item.review_required && item.basis_state !== 'awaiting_coverage' && (item.state === 'anonymous' || item.state === 'confirmed')
export function identityText(item: ReviewItem): string {
  if (item.review_required) return '原依据已变化 · 需重新核对'
  if (item.basis_state === 'awaiting_coverage') return '等待分人覆盖 · 暂不可署名'
  if (item.state === 'confirmed') return item.display_name + ' · 已确认'
  if (item.state === 'anonymous') return item.manual_group ? '本场手动分组' :
    (/^g[1-9]\d{0,3}$/.test(item.group || '') ? '声音组 ' + item.group!.slice(1) : '本场匿名')
  return { multiple: '多人发言 · 待核对', stale: '原话已变更',
    unavailable: '不适用', unresolved: '声音不清 · 待核对' }[item.state]
}
