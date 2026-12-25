import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import {
  AudioLines,
  Check,
  Clock,
  Fingerprint,
  GitMerge,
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

export interface SpeakerLabelPayload {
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

  if (state === 'confirmed' && info?.display_name) {
    return (
      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation()
          onToggleOpen()
        }}
        aria-expanded={isOpen}
        className="inline-flex items-center gap-1 rounded-[6px] border border-[var(--success-line)] bg-[var(--success-bg)] px-2 py-0.5 text-[12px] font-medium text-[var(--success)] hover:brightness-95 transition cursor-pointer"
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
          onClick={(e) => {
            e.stopPropagation()
            onToggleOpen()
          }}
          aria-expanded={isOpen}
          title={`同组自动跟随「${info.tentative_display_name}」；未锁定进实名稿，点此可单独改人`}
          className="inline-flex items-center gap-1 rounded-[6px] border border-[var(--accent)]/30 bg-[var(--accent-soft)] px-2 py-0.5 text-[12px] font-medium text-[var(--accent-ink)] hover:brightness-95 transition cursor-pointer"
        >
          <User className="w-3 h-3 shrink-0" strokeWidth={1.8} />
          <span>{info.tentative_display_name}</span>
        </button>
      )
    }
    return (
      <span className="inline-flex items-center gap-1">
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation()
            onToggleOpen()
          }}
          aria-expanded={isOpen}
          className="inline-flex items-center gap-1 rounded-[6px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-2 py-0.5 text-[12px] font-medium text-[var(--warning)] hover:brightness-95 transition cursor-pointer"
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
            className="inline-flex items-center justify-center w-[22px] h-[22px] rounded-[6px] border border-[var(--success-line)] bg-[var(--success-bg)] text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition cursor-pointer"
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
          onClick={(e) => {
            e.stopPropagation()
            onToggleOpen()
          }}
          aria-expanded={isOpen}
          className="inline-flex items-center gap-1 rounded-[6px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-2 py-0.5 text-[12px] font-medium text-[var(--warning)] hover:brightness-95 transition cursor-pointer"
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
            className="inline-flex items-center justify-center w-[22px] h-[22px] rounded-[6px] border border-[var(--success-line)] bg-[var(--success-bg)] text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition cursor-pointer"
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
            className="inline-flex items-center justify-center w-[22px] h-[22px] rounded-[6px] border border-[var(--line)] bg-[var(--panel)] text-[var(--muted)] hover:text-[var(--danger)] disabled:opacity-50 transition cursor-pointer"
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
          onClick={(e) => {
            e.stopPropagation()
            onToggleOpen()
          }}
          aria-expanded={isOpen}
          className="inline-flex items-center gap-1 rounded-[6px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-2 py-0.5 text-[12px] font-medium text-[var(--warning)] hover:brightness-95 transition cursor-pointer"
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
          className="inline-flex items-center justify-center w-[22px] h-[22px] rounded-[6px] border border-[var(--success-line)] bg-[var(--success-bg)] text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition cursor-pointer"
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
          className="inline-flex items-center justify-center w-[22px] h-[22px] rounded-[6px] border border-[var(--line)] bg-[var(--panel)] text-[var(--muted)] hover:text-[var(--danger)] disabled:opacity-50 transition cursor-pointer"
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
        onClick={(e) => {
          e.stopPropagation()
          onToggleOpen()
        }}
        aria-expanded={isOpen}
        className="inline-flex items-center gap-1 rounded-[6px] border border-[var(--line)] bg-[var(--panel)] px-2 py-0.5 text-[12px] font-medium text-[var(--muted)] hover:text-[var(--text)] transition cursor-pointer"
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
      onClick={(e) => {
        e.stopPropagation()
        onToggleOpen()
      }}
      aria-expanded={isOpen}
      className="inline-flex items-center gap-1 rounded-[6px] border border-[var(--line)] bg-[var(--panel)] px-2 py-0.5 text-[12px] font-medium text-[var(--body-ink)] hover:border-[var(--accent)] hover:text-[var(--accent-ink)] transition cursor-pointer"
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
  onClose,
  onApplyLabel,
  onEnrollVoiceprint,
}: Omit<SpeakerSegmentControlProps, 'isOpen' | 'onToggleOpen'>) {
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
  const currentGroup = groups.find(g => g.group_id === info?.group)
  const [original] = useState(() => ({
    meetingId, segmentId, segment, group: currentGroup, token: info?.segment_state_token, hadInfo: Boolean(info),
  }))
  const target = groups.find(g => g.group_id === mergeTarget?.group_id)
  const expired = original.meetingId !== meetingId || original.segmentId !== segmentId ||
    (original.hadInfo && !info) || (original.group && original.group.group_id !== currentGroup?.group_id)
  const active = useRef(true)
  useLayoutEffect(() => {
    active.current = !expired
    return () => { active.current = false }
  }, [expired])
  useEffect(() => {
    if (expired) onClose()
    if (mergeTarget && !target) {
      setMergeTarget(null)
      setError('合并目标组已不存在，请重新选择。')
    }
  }, [expired, mergeTarget, target, onClose])
  if (expired) return null

  const segmentUpdated = original.token !== info?.segment_state_token
  const groupUpdated = original.group && currentGroup && groupChanged(original.group, currentGroup)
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

  return (
    <div
      role="dialog"
      aria-label="发言人标注与声纹登记"
      onClick={(e) => e.stopPropagation()}
      className="mt-2 mb-2.5 rounded-[12px] border border-[var(--border)] bg-[var(--raised)] shadow-[0_6px_20px_rgba(15,23,42,0.10)] p-3.5 space-y-3 text-[12.5px]"
    >
      {/* Header tabs */}
      <div className="flex items-center justify-between gap-2 border-b border-[var(--line)] pb-2">
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => {
              setPanelTab('label')
              setError('')
            }}
            className={`rounded-[7px] px-2.5 py-1 text-[12px] font-medium transition cursor-pointer ${
              panelTab === 'label'
                ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                : 'text-[var(--muted)] hover:text-[var(--text)]'
            }`}
          >
            标注本场发言人
          </button>
          <button
            type="button"
            onClick={() => {
              setPanelTab('enroll')
              setError('')
            }}
            className={`inline-flex items-center gap-1 rounded-[7px] px-2.5 py-1 text-[12px] font-medium transition cursor-pointer ${
              panelTab === 'enroll'
                ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                : 'text-[var(--muted)] hover:text-[var(--text)]'
            }`}
          >
            <Fingerprint className="w-3.5 h-3.5" strokeWidth={1.7} />
            <span>记住TA的声纹</span>
          </button>
        </div>
        <button
          type="button"
          aria-label="关闭发言人面板"
          onClick={onClose}
          className="text-[var(--muted)] hover:text-[var(--text)] p-1 rounded-[6px] cursor-pointer"
        >
          <X className="w-3.5 h-3.5" />
        </button>
      </div>

      {panelTab === 'label' ? (
        <div className="space-y-3">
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
            </div>
          )}
          <SpeakerExcerpt label={segmentUpdated ? '最新发言' : '原话'} segment={segment} />
          {info?.state === 'tentative_group' && info.tentative_display_name && (
            <p className="rounded-[7px] border border-[var(--line)] bg-[var(--panel)] px-2.5 py-1.5 text-[11.5px] text-[var(--muted)] leading-relaxed">
              本句当前按同组自动跟随为「{info.tentative_display_name}」（尚未锁定进实名阅读稿）。若实为他人发言，可仅改这一句或恢复匿名。
            </p>
          )}
          <div className="space-y-1.5">
            <label className="block text-[12px] font-medium text-[var(--body-ink)]">
              发言人称呼
            </label>
            <div className="flex items-center gap-2">
              <input
                type="text"
                aria-label="发言人称呼"
                value={nameInput}
                maxLength={40}
                autoFocus
                placeholder="例如：张工、产品负责人"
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
                className="mac-field flex-1 !h-[32px] text-[13px]"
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
          </div>

          {activeProfiles.length > 0 && (
            <div className="space-y-1">
              <div className="text-[11.5px] text-[var(--muted)]">快速选用已保存声纹档案</div>
              <div className="flex items-center gap-1.5 flex-wrap">
                {activeProfiles.slice(0, 8).map((p) => (
                  <button
                    key={p.profile_id}
                    type="button"
                    onClick={() => {
                      setNameInput(p.display_name)
                      setSelectedProfileId(p.profile_id)
                    }}
                    className={`rounded-full border px-2.5 py-0.5 text-[11.5px] transition cursor-pointer ${
                      selectedProfileId === p.profile_id
                        ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                        : 'border-[var(--line)] bg-[var(--panel)] text-[var(--body-ink)] hover:border-[var(--accent)]'
                    }`}
                  >
                    {p.display_name}
                  </button>
                ))}
              </div>
            </div>
          )}

          {currentGroup && original.group && (
            <div className="flex flex-wrap items-center gap-4 text-[12px] text-[var(--body-ink)]">
              <label className="inline-flex items-center gap-1.5 cursor-pointer">
                <input
                  type="radio"
                  name={`scope-${segmentId}`}
                  checked={scope === 'group'}
                  onChange={() => setScope('group')}
                />
                <span>
                  应用到本组「{currentGroup.label_display}」（共 {currentGroup.segment_count} 句）
                </span>
              </label>
              <label className="inline-flex items-center gap-1.5 cursor-pointer">
                <input
                  type="radio"
                  name={`scope-${segmentId}`}
                  checked={scope === 'segment'}
                  onChange={() => setScope('segment')}
                />
                <span>仅改这一句</span>
              </label>
            </div>
          )}

          {mergeTarget && target && <GroupChangeNotice original={mergeTarget} current={target} target />}
          {otherGroups.length > 0 && currentGroup && original.group && (
            <div className="pt-2 border-t border-[var(--line)] flex flex-wrap items-center gap-2">
              <GitMerge className="w-3.5 h-3.5 text-[var(--muted)] shrink-0" />
              <select
                aria-label="合并到其他声音组"
                value={mergeTarget?.group_id || ''}
                onChange={e => {
                  setMergeTarget(otherGroups.find(g => g.group_id === e.target.value) ?? null)
                  setError('')
                }}
                className="mac-select !h-[30px] text-[12px] flex-1 min-w-[140px]"
              >
                <option value="">合并到其他声音组…</option>
                {otherGroups.map((g) => (
                  <option key={g.group_id} value={g.group_id}>
                    {g.label_display}（{g.segment_count} 句）
                  </option>
                ))}
              </select>
              <button
                type="button"
                disabled={busy || unavailable || missingGroup || !target?.group_state_token}
                onClick={() => void merge()}
                className="mac-btn-secondary !h-[30px] !px-2.5 text-[12px]"
              >
                {mergeChanged && target ? `按最新范围合并（${currentGroup.segment_count} + ${target.segment_count} 句）` : '合并'}
              </button>
            </div>
          )}

          {(info?.state === 'confirmed' || info?.state === 'tentative_group') && (
            <div className="pt-1 flex justify-end">
              <button
                type="button"
                disabled={!allowEdit}
                onClick={() => void saveName(true)}
                className="mac-btn-ghost !h-[26px] !px-2 text-[11.5px] hover:!text-[var(--danger)]"
              >
                {labelChanged ? `按最新 ${count} 句清除称呼` : '清除称呼（恢复匿名）'}
              </button>
            </div>
          )}
        </div>
      ) : (
        <div className="space-y-3">
          {!modelsInstalled ? (
            <p className="text-[12px] text-[var(--muted)] leading-relaxed">
              请先在「设置 → 发言人识别」下载约 60 MB 的本机 CoreML 模型后再登记声纹。
            </p>
          ) : !info?.can_enroll ? (
            <p className="text-[12px] text-[var(--muted)] leading-relaxed">
              当前发言暂不满足声纹提取条件（需至少 2.5 秒单人清晰原话，且对应录音已保存在本机）。请选择更长的单人原话段落再试。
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
}
