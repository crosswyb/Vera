import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  AudioLines,
  Check,
  Clock,
  Fingerprint,
  User,
  UserCheck,
  Users,
  X,
} from 'lucide-react'
import type {
  SpeakerLocalGroup,
  SpeakerLocalProfile,
  SpeakerLocalSegmentInfo,
  TranscriptSegment,
} from '../../lib/types'
import { audioWindow, GroupChangeNotice, groupChanged, SpeakerExcerpt, speakerError } from './SpeakerEditScope'
import { SpeakerVoiceprintForm } from './SpeakerVoiceprintForm'
import { RememberVoice, useVoiceConsent, type VoiceDays } from './RememberVoice'

const COMPACT_SELECT_CHEVRON =
  "url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='11' height='11' viewBox='0 0 24 24' fill='none' stroke='%236e7582' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E\")"

export interface SpeakerLabelPayload {
  remember_days?: VoiceDays
  voice_scope_token?: string
  action:
    | 'name_group'
    | 'name_segment'
    | 'clear_group'
    | 'clear_segment'
    | 'merge_groups'
    | 'confirm_suggestion'
    | 'reject_suggestion'
    | 'confirm_legacy_group'
    | 'clear_legacy_group'
    | 'confirm_legacy_segment'
    | 'clear_legacy_segment'
    | 'confirm_tentative_group'
    | 'confirm_tentative_segment'
    | 'confirm_all_tentative'
  group_id?: string
  target_group_id?: string
  segment_id?: string
  display_name?: string
  profile_id?: string
  expected_group_token?: string
  expected_target_group_token?: string
  expected_segment_token?: string
  expected_tentative_token?: string
}

export interface SpeakerEnrollPayload {
  meeting_id: string
  segment_id: string
  expected_segment_token: string
  group_id?: string
  expected_group_token?: string
  profile_id?: string
  display_name?: string
  expiry_days: 30 | 90 | 180 | 365
  consent_confirmed: true
}

export type SpeakerEnrollResult = { profile_id?: string; display_name?: string } | void

export interface SpeakerSegmentControlProps {
  meetingId: string
  segmentId: string
  segment?: TranscriptSegment
  info: SpeakerLocalSegmentInfo | undefined
  voiceRows?: Record<string, SpeakerLocalSegmentInfo>
  groups: SpeakerLocalGroup[]
  profiles: SpeakerLocalProfile[]
  modelsInstalled: boolean
  isOpen: boolean
  onToggleOpen: () => void
  onClose: () => void
  onApplyLabel: (payload: SpeakerLabelPayload) => Promise<void>
  onEnrollVoiceprint: (payload: SpeakerEnrollPayload) => Promise<SpeakerEnrollResult>
}

export function SpeakerSegmentBadge({
  segmentId,
  info,
  isOpen,
  busy = false,
  liveFollowMode = false,
  onToggleOpen,
  onConfirmSuggestion,
  onRejectSuggestion,
  onConfirmTentative,
  onConfirmLegacy,
  onClearLegacy,
}: {
  segmentId?: string
  info: SpeakerLocalSegmentInfo | undefined
  isOpen: boolean
  busy?: boolean
  liveFollowMode?: boolean
  onToggleOpen: () => void
  onConfirmSuggestion: () => void
  onRejectSuggestion: () => void
  onConfirmTentative?: () => void
  onConfirmLegacy?: () => void
  onClearLegacy?: () => void
}) {
  const state = info?.state ?? 'unresolved'
  const groupNum = info?.group_number
  const badgeAttr = segmentId ? { 'data-speaker-badge-seg': segmentId } : {}

  if (state === 'confirmed' && info?.display_name) {
    return (
      <button
        type="button"
        {...badgeAttr}
        onClick={(e) => {
          e.stopPropagation()
          onToggleOpen()
        }}
        aria-expanded={isOpen}
        className={`inline-flex items-center gap-1 rounded-[6px] border border-[var(--success-line)] bg-[var(--success-bg)] px-2 py-0.5 text-[12px] font-medium text-[var(--success)] hover:brightness-95 transition-colors cursor-pointer ${
          isOpen ? 'ring-2 ring-[var(--accent)]/45' : ''
        }`}
      >
        <UserCheck className="w-3 h-3 shrink-0" strokeWidth={1.8} />
        <span>{info.display_name}</span>
      </button>
    )
  }

  if (state === 'tentative_group' && info?.tentative_display_name && info.group) {
    if (liveFollowMode) {
      return (
        <button
          type="button"
          {...badgeAttr}
          onClick={(e) => {
            e.stopPropagation()
            onToggleOpen()
          }}
          aria-expanded={isOpen}
          title={`同组自动跟随「${info.tentative_display_name}」；未锁定进实名稿，点此可单独改人`}
          className={`inline-flex items-center gap-1 rounded-[6px] border px-2 py-0.5 text-[12px] font-medium transition-colors cursor-pointer ${
            isOpen
              ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
              : 'border-[var(--border)] bg-[var(--panel)] text-[var(--text)] hover:border-[var(--accent)]/50'
          }`}
        >
          <User className={`w-3 h-3 shrink-0 ${isOpen ? '' : 'text-[var(--muted)]'}`} strokeWidth={1.8} />
          <span>{info.tentative_display_name}</span>
        </button>
      )
    }
    return (
      <span className="inline-flex items-center gap-1">
        <button
          type="button"
          {...badgeAttr}
          onClick={(e) => {
            e.stopPropagation()
            onToggleOpen()
          }}
          aria-expanded={isOpen}
          className="inline-flex items-center gap-1 rounded-[6px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-2 py-0.5 text-[12px] font-medium text-[var(--warning)] hover:brightness-95 transition-colors cursor-pointer"
          title="同组新增发言，未确认前不写入实名阅读稿"
        >
          <Clock className="w-3 h-3 shrink-0" strokeWidth={1.8} />
          <span>同组待核对：{info.tentative_display_name}</span>
        </button>
        {onConfirmTentative && (
          <button
            type="button"
            disabled={busy || !info.segment_state_token}
            aria-label={`确认同组新增为${info.tentative_display_name}`}
            title={`仅确认这句发言为「${info.tentative_display_name}」`}
            onClick={(e) => {
              e.stopPropagation()
              onConfirmTentative()
            }}
            className="inline-flex items-center justify-center w-[22px] h-[22px] rounded-[6px] border border-[var(--success-line)] bg-[var(--success-bg)] text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition-colors cursor-pointer"
          >
            <Check className="w-3 h-3" strokeWidth={2.1} />
          </button>
        )}
      </span>
    )
  }

  if (state === 'legacy_review' && info?.legacy_review_name) {
    return (
      <span className="inline-flex items-center gap-1">
        <button
          type="button"
          {...badgeAttr}
          onClick={(e) => {
            e.stopPropagation()
            onToggleOpen()
          }}
          aria-expanded={isOpen}
          className="inline-flex items-center gap-1 rounded-[6px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-2 py-0.5 text-[12px] font-medium text-[var(--warning)] hover:brightness-95 transition-colors cursor-pointer"
          title="旧版本迁移的历史标注，需人工复核确认后才会进入实名阅读稿"
        >
          <Clock className="w-3 h-3 shrink-0" strokeWidth={1.8} />
          <span>历史待复核：{info.legacy_review_name}</span>
        </button>
        {onConfirmLegacy && (
          <button
            type="button"
            disabled={busy || !info.segment_state_token}
            aria-label={`确认历史标注${info.legacy_review_name}`}
            title={`仅确认本句的历史标注为「${info.legacy_review_name}」`}
            onClick={(e) => {
              e.stopPropagation()
              onConfirmLegacy()
            }}
            className="inline-flex items-center justify-center w-[22px] h-[22px] rounded-[6px] border border-[var(--success-line)] bg-[var(--success-bg)] text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition-colors cursor-pointer"
          >
            <Check className="w-3 h-3" strokeWidth={2.1} />
          </button>
        )}
        {onClearLegacy && (
          <button
            type="button"
            disabled={busy || !info.segment_state_token}
            aria-label={`忽略历史标注${info.legacy_review_name}`}
            title="仅忽略本句的历史标注，保持匿名"
            onClick={(e) => {
              e.stopPropagation()
              onClearLegacy()
            }}
            className="inline-flex items-center justify-center w-[22px] h-[22px] rounded-[6px] border border-[var(--line)] bg-[var(--panel)] text-[var(--muted)] hover:text-[var(--danger)] disabled:opacity-50 transition-colors cursor-pointer"
          >
            <X className="w-3 h-3" strokeWidth={2.1} />
          </button>
        )}
      </span>
    )
  }

  if (state === 'suggested' && info?.suggested_name && info.group) {
    return (
      <span className="inline-flex items-center gap-1">
        <button
          type="button"
          {...badgeAttr}
          onClick={(e) => {
            e.stopPropagation()
            onToggleOpen()
          }}
          aria-expanded={isOpen}
          className="inline-flex items-center gap-1 rounded-[6px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-2 py-0.5 text-[12px] font-medium text-[var(--warning)] hover:brightness-95 transition-colors cursor-pointer"
          title="本机声纹建议，需人工确认后才会成为正式称呼"
        >
          <AudioLines className="w-3 h-3 shrink-0" strokeWidth={1.8} />
          <span>建议：{info.suggested_name}</span>
        </button>
        <button
          type="button"
          disabled={busy || !info.group_state_token}
          aria-label={`确认本组为${info.suggested_name}`}
          title={`确认本组为「${info.suggested_name}」`}
          onClick={(e) => {
            e.stopPropagation()
            onConfirmSuggestion()
          }}
          className="inline-flex items-center justify-center w-[22px] h-[22px] rounded-[6px] border border-[var(--success-line)] bg-[var(--success-bg)] text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition-colors cursor-pointer"
        >
          <Check className="w-3 h-3" strokeWidth={2.1} />
        </button>
        <button
          type="button"
          disabled={busy || !info.group_state_token}
          aria-label={`排除建议${info.suggested_name}`}
          title="不是此人，隐藏此建议"
          onClick={(e) => {
            e.stopPropagation()
            onRejectSuggestion()
          }}
          className="inline-flex items-center justify-center w-[22px] h-[22px] rounded-[6px] border border-[var(--line)] bg-[var(--panel)] text-[var(--muted)] hover:text-[var(--danger)] disabled:opacity-50 transition-colors cursor-pointer"
        >
          <X className="w-3 h-3" strokeWidth={2.1} />
        </button>
      </span>
    )
  }

  if (state === 'overlap') {
    return (
      <button
        type="button"
        {...badgeAttr}
        onClick={(e) => {
          e.stopPropagation()
          onToggleOpen()
        }}
        aria-expanded={isOpen}
        className="inline-flex items-center gap-1 rounded-[6px] border border-[var(--line)] bg-[var(--panel)] px-2 py-0.5 text-[12px] font-medium text-[var(--muted)] hover:text-[var(--text)] transition-colors cursor-pointer"
        title="检测到多人同时发言，未自动归入单一发言人"
      >
        <Users className="w-3 h-3 shrink-0" strokeWidth={1.7} />
        <span>多人同时发言</span>
      </button>
    )
  }

  return (
    <button
      type="button"
      {...badgeAttr}
      onClick={(e) => {
        e.stopPropagation()
        onToggleOpen()
      }}
      aria-expanded={isOpen}
      className={`inline-flex items-center gap-1 rounded-[6px] border px-2 py-0.5 text-[12px] font-medium transition-colors cursor-pointer ${
        isOpen
          ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
          : 'border-[var(--line)] bg-[var(--panel)] text-[var(--body-ink)] hover:border-[var(--accent)] hover:text-[var(--accent-ink)]'
      }`}
      title="点击标注发言人或登记本机声纹"
    >
      <User className="w-3 h-3 shrink-0" strokeWidth={1.7} />
      <span>{groupNum ? `声音 ${groupNum}` : '标注发言人'}</span>
    </button>
  )
}

export function SpeakerSegmentPopover({
  meetingId,
  segmentId,
  segment,
  info,
  groups,
  profiles,
  modelsInstalled,
  anchored = false,
  voiceRows,
  onClose,
  onApplyLabel,
  onEnrollVoiceprint,
}: Omit<SpeakerSegmentControlProps, 'isOpen' | 'onToggleOpen'> & { anchored?: boolean }) {
  const initialName =
    info?.display_name ||
    info?.tentative_display_name ||
    info?.legacy_review_name ||
    info?.suggested_name ||
    ''
  const [panelTab, setPanelTab] = useState<'label' | 'enroll'>('label')
  const [nameInput, setNameInput] = useState(initialName)
  const [selectedProfileId, setSelectedProfileId] = useState<string>(
    info?.profile_id ||
      info?.tentative_profile_id ||
      info?.legacy_review_profile_id ||
      info?.suggested_profile_id ||
      '',
  )
  const [scope, setScope] = useState<'group' | 'segment'>('segment')
  const [mergeTarget, setMergeTarget] = useState<SpeakerLocalGroup | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [coords, setCoords] = useState<{ top: number; left: number } | null>(null)
  const popoverRef = useRef<HTMLDivElement | null>(null)
  const currentGroup = groups.find(g => g.group_id === info?.group)
  const [original] = useState(() => ({
    meetingId, segmentId, segment, group: currentGroup, token: info?.segment_state_token, hadInfo: Boolean(info),
  }))
  const target = groups.find(g => g.group_id === mergeTarget?.group_id)
  const expired = original.meetingId !== meetingId || original.segmentId !== segmentId ||
    (original.hadInfo && !info) || (original.group && original.group.group_id !== currentGroup?.group_id)
  const active = useRef(true)

  const segmentUpdated = original.token !== info?.segment_state_token
  const groupUpdated = Boolean(original.group && currentGroup && groupChanged(original.group, currentGroup))

  const recomputePosition = useCallback((checkScrollerBounds = false) => {
    if (!anchored || typeof document === 'undefined' || typeof window === 'undefined') return
    const escId = typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(segmentId) : segmentId
    const anchor = document.querySelector<HTMLElement>(`[data-speaker-badge-seg="${escId}"]`)
    if (!anchor) return
    const rect = anchor.getBoundingClientRect()
    if (checkScrollerBounds) {
      const scroller = anchor.closest<HTMLElement>('[data-transcript-scroller]')
      if (scroller) {
        const sRect = scroller.getBoundingClientRect()
        if (sRect.height > 0 && rect.height > 0 && (rect.bottom < sRect.top || rect.top > sRect.bottom)) {
          onClose()
          return
        }
      }
    }
    const popW = popoverRef.current?.offsetWidth || (panelTab === 'enroll' ? 356 : 312)
    const popH = popoverRef.current?.offsetHeight || (panelTab === 'enroll' ? 320 : 168)
    const margin = 16
    const belowTop = rect.bottom + 6
    const aboveTop = rect.top - popH - 6
    const belowFits = belowTop >= margin && belowTop + popH <= window.innerHeight - margin
    const aboveFits = aboveTop >= margin && aboveTop + popH <= window.innerHeight - margin
    const top = belowFits
      ? belowTop
      : aboveFits
        ? aboveTop
        : Math.max(margin, Math.min(belowTop, window.innerHeight - popH - margin))
    const left = Math.max(margin, Math.min(rect.left, window.innerWidth - popW - margin))
    setCoords({ top: Math.round(top), left: Math.round(left) })
  }, [anchored, segmentId, panelTab, onClose])

  useLayoutEffect(() => {
    active.current = !expired
    return () => { active.current = false }
  }, [expired])

  useLayoutEffect(() => {
    if (!anchored || expired || typeof document === 'undefined') return
    const escId = typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(segmentId) : segmentId
    const anchor = document.querySelector<HTMLElement>(`[data-speaker-badge-seg="${escId}"]`)
    if (anchor) {
      const scroller = anchor.closest<HTMLElement>('[data-transcript-scroller]')
      if (scroller) {
        const sRect = scroller.getBoundingClientRect()
        const rect = anchor.getBoundingClientRect()
        if (sRect.height > 0 && rect.height > 0 && (rect.top < sRect.top + 8 || rect.bottom > sRect.bottom - 8)) {
          anchor.scrollIntoView?.({ block: 'center' })
        }
      }
    }
    recomputePosition(false)
    const rafId = typeof requestAnimationFrame === 'function'
      ? requestAnimationFrame(() => recomputePosition(false))
      : 0
    return () => {
      if (rafId && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(rafId)
    }
  }, [anchored, expired, segmentId, recomputePosition])

  useLayoutEffect(() => {
    if (!anchored || expired) return
    recomputePosition(false)
  }, [anchored, expired, recomputePosition, mergeTarget, segmentUpdated, groupUpdated, error])

  useEffect(() => {
    if (expired) onClose()
    if (mergeTarget && !target) {
      setMergeTarget(null)
      setError('合并目标组已不存在，请重新选择。')
    }
  }, [expired, mergeTarget, target, onClose])

  useEffect(() => {
    if (!anchored || expired) return
    const handleScroll = () => recomputePosition(true)
    const handleResize = () => recomputePosition(false)
    const handleMouseDown = (e: MouseEvent) => {
      const node = e.target as Node | null
      if (!node) return
      if (popoverRef.current?.contains(node)) return
      const el = node instanceof Element ? node : node.parentElement
      if (el?.closest('[data-speaker-badge-seg]')) return
      onClose()
    }
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('scroll', handleScroll, true)
    window.addEventListener('resize', handleResize)
    document.addEventListener('mousedown', handleMouseDown)
    document.addEventListener('keydown', handleKeyDown)
    return () => {
      window.removeEventListener('scroll', handleScroll, true)
      window.removeEventListener('resize', handleResize)
      document.removeEventListener('mousedown', handleMouseDown)
      document.removeEventListener('keydown', handleKeyDown)
    }
  }, [anchored, expired, recomputePosition, onClose])

  const suggested = info?.voice_example
  const example = scope === 'segment' && (!suggested?.name || (suggested.name === nameInput.trim()
    && (suggested.profile_id ?? '') === selectedProfileId)) ? suggested : undefined
  const shared = scope === 'segment' && info?.voice_scope?.name === nameInput.trim()
    && (info.voice_scope.profile_id ?? '') === selectedProfileId ? info.voice_scope : undefined
  const ranges = scope === 'segment' && !shared ? (info?.voice_range ? [info.voice_range] : [])
    : Object.values(voiceRows ?? {}).flatMap(row => row.voice_range &&
      (shared ? row.voice_scope?.token === shared.token : row.group === info?.group) ? [row.voice_range] : [])
  const supported = modelsInstalled && info?.voice_supported !== false
  const tooShort = !example && ranges.length > 0 && ranges.every(([a, b]) => b - a < 2500)
  const consent = useVoiceConsent(supported && !tooShort && panelTab === 'label'
    ? JSON.stringify([meetingId, segmentId, nameInput, selectedProfileId, scope, shared?.token, example?.token,
        scope === 'group' ? currentGroup?.group_state_token : info?.segment_state_token])
    : '')
  if (expired) return null

  const changed = segmentUpdated || groupUpdated
  const labelChanged = scope === 'group' ? Boolean(changed) : segmentUpdated
  const mergeChanged = changed || (mergeTarget && target && groupChanged(mergeTarget, target))
  const unavailable = !info?.segment_state_token ||
    (audioWindow(original.segment) !== audioWindow(segment) && !segmentUpdated)
  const missingGroup = !currentGroup?.group_state_token
  const allowEdit = !busy && !unavailable && (scope === 'segment' || !missingGroup)
  const count = scope === 'group' ? currentGroup?.segment_count : 1
  const otherGroups = currentGroup ? groups.filter(g => g.group_id !== currentGroup.group_id) : []
  const activeProfiles = profiles.filter(p => p.state !== 'forgotten')

  async function apply(payload: SpeakerLabelPayload) {
    setBusy(true)
    setError('')
    try {
      await onApplyLabel(payload)
      if (active.current) onClose()
    } catch (err) {
      setError(speakerError(err, '发言人标注未保存，请刷新后重试。'))
    } finally {
      setBusy(false)
    }
  }

  function saveName(clear = false) {
    if (!allowEdit || (!clear && !nameInput.trim())) return
    const name = clear ? {} : {
      ...(consent.checked ? { remember_days: consent.days, voice_scope_token: shared?.token ?? example?.token } : {}),
      display_name: nameInput.trim(), ...(selectedProfileId ? { profile_id: selectedProfileId } : {}),
    }
    if (scope === 'group') {
      const group = labelChanged ? currentGroup : original.group
      if (!group?.group_state_token) return
      return apply({
        action: clear ? 'clear_group' : 'name_group',
        group_id: group.group_id, expected_group_token: group.group_state_token, ...name,
      })
    }
    return apply({
      action: clear ? 'clear_segment' : 'name_segment',
      segment_id: original.segmentId, expected_segment_token: labelChanged ? info?.segment_state_token : original.token, ...name,
    })
  }

  function merge() {
    const sourceGroup = changed ? currentGroup : original.group
    const targetGroup = mergeChanged ? target : mergeTarget
    if (busy || unavailable || !sourceGroup?.group_state_token || !targetGroup?.group_state_token) return
    return apply({
      action: 'merge_groups', group_id: sourceGroup.group_id, target_group_id: targetGroup.group_id,
      expected_group_token: sourceGroup.group_state_token, expected_target_group_token: targetGroup.group_state_token,
    })
  }

  const widthClass = panelTab === 'enroll' ? 'w-[356px]' : 'w-[312px]'
  const dialogNode = (
    <div
      ref={popoverRef}
      role="dialog"
      aria-label="发言人标注与声纹登记"
      data-anchored={anchored ? 'true' : undefined}
      onClick={(e) => e.stopPropagation()}
      style={
        anchored
          ? {
              position: 'fixed',
              top: coords ? `${coords.top}px` : '96px',
              left: coords ? `${coords.left}px` : '240px',
              zIndex: 60,
            }
          : undefined
      }
      className={`${anchored ? `${widthClass} max-w-[calc(100vw-32px)] max-h-[min(440px,calc(100vh-32px))] overflow-y-auto vera-scroll shadow-[0_12px_32px_rgba(15,23,42,0.16)] dark:shadow-[0_16px_36px_rgba(0,0,0,0.48)]` : 'mt-2 mb-2.5 shadow-[0_6px_20px_rgba(15,23,42,0.10)]'} rounded-[12px] border border-[var(--border)] bg-[var(--raised)] p-3 space-y-2.5 text-[12px]`}
    >
      {panelTab === 'label' ? (
        <>
          {/* Row 1: Compact Segmented Scope Toggle + Close */}
          <div className="flex items-center justify-between gap-2">
            {currentGroup && original.group ? (
              <div
                className="vera-glass-tabs inline-flex items-center rounded-[7px] p-0.5 text-[11.5px]"
                role="radiogroup"
                aria-label="标注应用范围"
              >
                <label
                  className={`px-2.5 py-0.5 rounded-[5px] font-medium transition-colors cursor-pointer select-none ${
                    scope === 'segment'
                      ? 'bg-[var(--raised)] text-[var(--text)] shadow-sm'
                      : 'text-[var(--muted)] hover:text-[var(--text)]'
                  }`}
                >
                  <input
                    type="radio"
                    className="sr-only"
                    name={`scope-${segmentId}`}
                    checked={scope === 'segment'}
                    onChange={() => setScope('segment')}
                  />
                  <span>仅此句</span>
                </label>
                <label
                  className={`px-2.5 py-0.5 rounded-[5px] font-medium tabular-nums transition-colors cursor-pointer select-none ${
                    scope === 'group'
                      ? 'bg-[var(--raised)] text-[var(--text)] shadow-sm'
                      : 'text-[var(--muted)] hover:text-[var(--text)]'
                  }`}
                >
                  <input
                    type="radio"
                    className="sr-only"
                    name={`scope-${segmentId}`}
                    checked={scope === 'group'}
                    onChange={() => setScope('group')}
                  />
                  <span>整组 · {currentGroup.segment_count}句</span>
                </label>
              </div>
            ) : (
              <span className="text-[12px] font-medium text-[var(--body-ink)]">标注本句发言人</span>
            )}
            <button
              type="button"
              aria-label="关闭发言人面板"
              onClick={onClose}
              className="text-[var(--muted)] hover:text-[var(--text)] p-1 rounded-[6px] cursor-pointer"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>

          {/* Conditional Conflict / Stale Notices ONLY when actually needed */}
          {(unavailable || (currentGroup && missingGroup) || (target && !target.group_state_token)) && (
            <p role="alert" className="text-[var(--warning)]">原话或分组尚未同步，请刷新后再操作。</p>
          )}
          {(scope === 'group' || Boolean(mergeTarget)) && original.group && currentGroup && (
            <GroupChangeNotice original={original.group} current={currentGroup} />
          )}
          {segmentUpdated && (
            <div role="status" className="space-y-1 text-[var(--warning)]">
              <p>本句的录音或标注已更新，请核对后再操作。</p>
              <SpeakerExcerpt label="原发言" segment={original.segment} />
              <SpeakerExcerpt label="最新发言" segment={segment} />
            </div>
          )}

          {/* Row 2: Input + Save */}
          <div className="flex items-center gap-1.5">
            <input
              type="text"
              aria-label="发言人称呼"
              value={nameInput}
              maxLength={40}
              autoFocus
              placeholder="输入发言人称呼…"
              onChange={(e) => {
                setNameInput(e.target.value)
                setSelectedProfileId('')
              }}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                  e.preventDefault()
                  if (!labelChanged) void saveName()
                }
                if (e.key === 'Escape') onClose()
              }}
              className="mac-field flex-1 !h-[32px] text-[12.5px]"
            />
            <button
              type="button"
              disabled={!allowEdit || !nameInput.trim()}
              onClick={() => void saveName()}
              className="mac-btn-primary !h-[32px] !px-3 text-[12px] shrink-0"
            >
              {busy ? '保存中…' : labelChanged ? `按最新 ${count} 句保存` : '保存'}
            </button>
          </div>

          {supported && (tooShort ? <p className="text-[var(--muted)]">暂时只有短句，可先保存称呼。</p>
            : <RememberVoice consent={consent} ranges={ranges} count={shared?.count ?? count ?? 1} confirmed={Boolean(shared)} example={example} disabled={!allowEdit} />)}

          {/* Row 3: Compact Saved Voiceprint Pills */}
          {activeProfiles.length > 0 && (
            <div className="flex items-center gap-1.5 flex-wrap">
              <span className="inline-flex items-center text-[var(--muted)]" title="快速选用已保存声纹档案">
                <Fingerprint className="w-3 h-3 shrink-0" strokeWidth={1.7} />
              </span>
              {activeProfiles.slice(0, 8).map((p) => (
                <button
                  key={p.profile_id}
                  type="button"
                  onClick={() => {
                    setNameInput(p.display_name)
                    setSelectedProfileId(p.profile_id)
                  }}
                  className={`h-[22px] rounded-full border px-2 text-[11.5px] transition-colors cursor-pointer ${
                    selectedProfileId === p.profile_id
                      ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                      : 'border-[var(--line)] bg-[var(--panel)] text-[var(--body-ink)] hover:border-[var(--accent)]'
                  }`}
                >
                  {p.display_name}
                </button>
              ))}
            </div>
          )}

          {/* Conditional Staged Merge Confirmation (only after user selects a target group) */}
          {mergeTarget && target && <GroupChangeNotice original={mergeTarget} current={target} target />}
          {mergeTarget && currentGroup && original.group && (
            <div className="rounded-[8px] border border-[var(--line)] bg-[var(--panel)] px-2.5 py-1.5 flex flex-wrap items-center justify-between gap-2">
              <span className="text-[11.5px] text-[var(--body-ink)] truncate">
                合并至「{target?.label_display ?? mergeTarget.label_display}」
              </span>
              <div className="flex items-center gap-1.5 shrink-0">
                <button
                  type="button"
                  onClick={() => {
                    setMergeTarget(null)
                    setError('')
                  }}
                  className="text-[11.5px] text-[var(--muted)] hover:text-[var(--text)] px-1 cursor-pointer"
                >
                  取消
                </button>
                <button
                  type="button"
                  disabled={busy || unavailable || missingGroup || !target?.group_state_token}
                  onClick={() => void merge()}
                  className="mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px]"
                >
                  {mergeChanged && target
                    ? `按最新范围合并（${currentGroup.segment_count} + ${target.segment_count} 句）`
                    : '合并'}
                </button>
              </div>
            </div>
          )}

          {/* Row 4: Quiet Footer Bar for Low-Frequency Actions */}
          <div className="pt-2 border-t border-[var(--line)] flex items-center justify-between gap-2 text-[11.5px]">
            <div className="flex items-center gap-2 min-w-0">
              <button
                type="button"
                aria-label="记住TA的声纹"
                onClick={() => {
                  setPanelTab('enroll')
                  setError('')
                }}
                className="inline-flex items-center gap-1 text-[var(--muted)] hover:text-[var(--text)] transition-colors cursor-pointer shrink-0"
              >
                <Fingerprint className="w-3 h-3" strokeWidth={1.7} />
                <span>单独选样</span>
              </button>
              {otherGroups.length > 0 && currentGroup && original.group && (
                <select
                  aria-label="合并到其他声音组"
                  value={mergeTarget?.group_id || ''}
                  onChange={e => {
                    setMergeTarget(otherGroups.find(g => g.group_id === e.target.value) ?? null)
                    setError('')
                  }}
                  style={{
                    backgroundImage: COMPACT_SELECT_CHEVRON,
                    backgroundRepeat: 'no-repeat',
                    backgroundPosition: 'right 4px center',
                    backgroundSize: '11px 11px',
                  }}
                  className="appearance-none h-[22px] pl-1.5 pr-5 rounded-[5px] border border-transparent hover:border-[var(--line)] hover:bg-[var(--panel)] bg-transparent text-[11.5px] text-[var(--muted)] hover:text-[var(--text)] max-w-[116px] truncate outline-none focus:border-[var(--accent)] cursor-pointer"
                >
                  <option value="">合并组…</option>
                  {otherGroups.map((g) => (
                    <option key={g.group_id} value={g.group_id}>
                      {g.label_display}（{g.segment_count} 句）
                    </option>
                  ))}
                </select>
              )}
            </div>
            {(info?.state === 'confirmed' || info?.state === 'tentative_group') && (
              <button
                type="button"
                disabled={!allowEdit}
                onClick={() => void saveName(true)}
                className="text-[11.5px] text-[var(--muted)] hover:text-[var(--danger)] disabled:opacity-50 transition-colors cursor-pointer shrink-0"
              >
                {labelChanged ? `按最新 ${count} 句清除称呼` : '恢复匿名'}
              </button>
            )}
          </div>
        </>
      ) : (
        <div className="space-y-2.5">
          <div className="flex items-center justify-between gap-2 pb-1.5 border-b border-[var(--line)]">
            <button
              type="button"
              onClick={() => {
                setPanelTab('label')
                setError('')
              }}
              className="text-[12px] font-medium text-[var(--accent-ink)] hover:underline cursor-pointer"
            >
              ← 返回命名
            </button>
            <button
              type="button"
              aria-label="关闭发言人面板"
              onClick={onClose}
              className="text-[var(--muted)] hover:text-[var(--text)] p-1 rounded-[6px] cursor-pointer"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
          {!modelsInstalled ? (
            <p className="text-[12px] text-[var(--muted)] leading-relaxed">
              请先在「设置 → 发言人识别」下载约 60 MB 的本机 CoreML 模型后再登记声纹。
            </p>
          ) : !info?.can_enroll ? (
            <p className="text-[12px] text-[var(--muted)] leading-relaxed">
              单独选样需要已保存的清晰原话。{supported && !tooShort && '返回命名，勾选「记住声纹」即可自动处理。'}
            </p>
          ) : (
            <SpeakerVoiceprintForm
              meetingId={meetingId}
              samples={[{ id: segmentId, token: info.segment_state_token, segment, voicedMs: info.voiced_ms }]}
              profiles={activeProfiles}
              initialName={nameInput.trim() || initialName}
              initialProfileId={selectedProfileId}
              onEnroll={onEnrollVoiceprint}
              onApplyLabel={onApplyLabel}
              onClose={onClose}
            />
          )}
        </div>
      )}

      {error && (
        <p role="alert" className="text-[12px] text-[var(--danger)]">
          {error}
        </p>
      )}
    </div>
  )

  if (anchored && typeof document !== 'undefined') {
    return createPortal(dialogNode, document.body)
  }
  return dialogNode
}
