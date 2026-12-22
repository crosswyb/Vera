import { useState } from 'react'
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
} from '../../lib/types'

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
  group_id?: string
  target_group_id?: string
  segment_id?: string
  display_name?: string
  profile_id?: string
  expected_group_token?: string
  expected_target_group_token?: string
  expected_segment_token?: string
}

export interface SpeakerEnrollPayload {
  meeting_id: string
  segment_id: string
  profile_id?: string
  display_name?: string
  expiry_days: 30 | 90 | 180 | 365
  consent_confirmed: true
}

export type SpeakerEnrollResult = { profile_id?: string; display_name?: string } | void

export interface SpeakerSegmentControlProps {
  meetingId: string
  segmentId: string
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
            disabled={busy}
            aria-label={`确认同组新增为${info.tentative_display_name}`}
            title={`确认本组当前全部成员为「${info.tentative_display_name}」`}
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
            disabled={busy}
            aria-label={`确认历史标注${info.legacy_review_name}`}
            title={`确认历史标注为「${info.legacy_review_name}」`}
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
            disabled={busy}
            aria-label={`忽略历史标注${info.legacy_review_name}`}
            title="忽略此历史标注（保持匿名）"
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
          disabled={busy}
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
          disabled={busy}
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
  const [scope, setScope] = useState<'group' | 'segment'>(info?.group ? 'group' : 'segment')
  const [mergeTarget, setMergeTarget] = useState('')
  const [enrollMode, setEnrollMode] = useState<'new' | 'existing'>(
    profiles.length > 0 && selectedProfileId ? 'existing' : 'new',
  )
  const [enrollName, setEnrollName] = useState(initialName)
  const [enrollProfileId, setEnrollProfileId] = useState(
    selectedProfileId || profiles[0]?.profile_id || '',
  )
  const [expiryDays, setExpiryDays] = useState<30 | 90 | 180 | 365>(180)
  const [consentChecked, setConsentChecked] = useState(false)
  const [alsoLabelOnEnroll, setAlsoLabelOnEnroll] = useState(false)
  const [enrolledAwaitingLabelRetry, setEnrolledAwaitingLabelRetry] = useState<{
    displayName: string
    profileId?: string
  } | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const currentGroup = info?.group ? groups.find((g) => g.group_id === info.group) : undefined
  const groupToken = currentGroup?.group_state_token ?? info?.group_state_token
  const segmentToken = info?.segment_state_token
  const otherGroups = info?.group ? groups.filter((g) => g.group_id !== info.group) : []
  const activeProfiles = profiles.filter((p) => p.state !== 'forgotten')

  const handleSaveName = async () => {
    const clean = nameInput.trim()
    if (!clean || busy) return
    setBusy(true)
    setError('')
    try {
      if (scope === 'group' && info?.group) {
        await onApplyLabel({
          action: 'name_group',
          group_id: info.group,
          display_name: clean,
          ...(selectedProfileId ? { profile_id: selectedProfileId } : {}),
          ...(groupToken ? { expected_group_token: groupToken } : {}),
        })
      } else {
        await onApplyLabel({
          action: 'name_segment',
          segment_id: segmentId,
          display_name: clean,
          ...(selectedProfileId ? { profile_id: selectedProfileId } : {}),
          ...(segmentToken ? { expected_segment_token: segmentToken } : {}),
        })
      }
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存称呼失败')
    } finally {
      setBusy(false)
    }
  }

  const handleClear = async () => {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      if (scope === 'group' && info?.group) {
        await onApplyLabel({
          action: 'clear_group',
          group_id: info.group,
          ...(groupToken ? { expected_group_token: groupToken } : {}),
        })
      } else {
        await onApplyLabel({
          action: 'clear_segment',
          segment_id: segmentId,
          ...(segmentToken ? { expected_segment_token: segmentToken } : {}),
        })
      }
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '清除称呼失败')
    } finally {
      setBusy(false)
    }
  }

  const handleMerge = async () => {
    if (!info?.group || !mergeTarget || busy) return
    const targetGroup = groups.find((g) => g.group_id === mergeTarget)
    setBusy(true)
    setError('')
    try {
      await onApplyLabel({
        action: 'merge_groups',
        group_id: info.group,
        target_group_id: mergeTarget,
        ...(groupToken ? { expected_group_token: groupToken } : {}),
        ...(targetGroup?.group_state_token
          ? { expected_target_group_token: targetGroup.group_state_token }
          : {}),
      })
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '合并声音组失败')
    } finally {
      setBusy(false)
    }
  }

  const runEnrollFollowupLabel = async (displayName: string, profileId?: string) => {
    if (info?.group && groupToken) {
      await onApplyLabel({
        action: 'name_group',
        group_id: info.group,
        display_name: displayName,
        ...(profileId ? { profile_id: profileId } : {}),
        expected_group_token: groupToken,
      })
    } else {
      await onApplyLabel({
        action: 'name_segment',
        segment_id: segmentId,
        display_name: displayName,
        ...(profileId ? { profile_id: profileId } : {}),
        ...(segmentToken ? { expected_segment_token: segmentToken } : {}),
      })
    }
  }

  const handleRetryLabelAfterEnroll = async () => {
    if (!enrolledAwaitingLabelRetry || busy) return
    setBusy(true)
    setError('')
    try {
      await runEnrollFollowupLabel(
        enrolledAwaitingLabelRetry.displayName,
        enrolledAwaitingLabelRetry.profileId,
      )
      setEnrolledAwaitingLabelRetry(null)
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '重试标注失败，请确认最新范围后再试')
    } finally {
      setBusy(false)
    }
  }

  const handleEnroll = async () => {
    if (busy || !consentChecked) return
    if (enrollMode === 'new' && !enrollName.trim()) {
      setError('请输入发言人称呼')
      return
    }
    if (enrollMode === 'existing' && !enrollProfileId) {
      setError('请选择要补充声纹的已有档案')
      return
    }
    const targetName =
      enrollMode === 'existing'
        ? activeProfiles.find((p) => p.profile_id === enrollProfileId)?.display_name || enrollName.trim()
        : enrollName.trim()
    let targetProfileId = enrollMode === 'existing' ? enrollProfileId : undefined
    setBusy(true)
    setError('')
    try {
      const created = await onEnrollVoiceprint({
        meeting_id: meetingId,
        segment_id: segmentId,
        ...(enrollMode === 'existing'
          ? { profile_id: enrollProfileId }
          : { display_name: enrollName.trim() }),
        expiry_days: expiryDays,
        consent_confirmed: true,
      })
      if (!targetProfileId && created && typeof created.profile_id === 'string' && created.profile_id) {
        targetProfileId = created.profile_id
      }
      if (alsoLabelOnEnroll && targetName) {
        try {
          await runEnrollFollowupLabel(targetName, targetProfileId)
        } catch (labelErr) {
          setEnrolledAwaitingLabelRetry({ displayName: targetName, profileId: targetProfileId })
          setError(
            `声纹已提交保存，但同步标注本场失败（${
              labelErr instanceof Error ? labelErr.message : '分组已更新'
            }）；可点击下方按钮单独重试标注。`,
          )
          return
        }
      }
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '登记本机声纹失败')
    } finally {
      setBusy(false)
    }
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
              if (!enrollName && nameInput.trim()) setEnrollName(nameInput.trim())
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
                  if (e.key === 'Enter') void handleSaveName()
                  if (e.key === 'Escape') onClose()
                }}
                className="mac-field flex-1 !h-[32px] text-[13px]"
              />
              <button
                type="button"
                disabled={busy || !nameInput.trim()}
                onClick={() => void handleSaveName()}
                className="mac-btn-primary !h-[32px] !px-3 text-[12px] shrink-0"
              >
                保存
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

          {info?.group && (
            <div className="flex items-center gap-4 text-[12px] text-[var(--body-ink)]">
              <label className="inline-flex items-center gap-1.5 cursor-pointer">
                <input
                  type="radio"
                  name={`scope-${segmentId}`}
                  checked={scope === 'group'}
                  onChange={() => setScope('group')}
                />
                <span>
                  应用到本组全部 {currentGroup?.segment_count ?? 1} 句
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

          {otherGroups.length > 0 && info?.group && (
            <div className="pt-2 border-t border-[var(--line)] flex flex-wrap items-center gap-2">
              <GitMerge className="w-3.5 h-3.5 text-[var(--muted)] shrink-0" />
              <select
                aria-label="合并到其他声音组"
                value={mergeTarget}
                onChange={(e) => setMergeTarget(e.target.value)}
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
                disabled={busy || !mergeTarget}
                onClick={() => void handleMerge()}
                className="mac-btn-secondary !h-[30px] !px-2.5 text-[12px]"
              >
                合并
              </button>
            </div>
          )}

          {(info?.state === 'confirmed' || info?.state === 'tentative_group') && (
            <div className="pt-1 flex justify-end">
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleClear()}
                className="mac-btn-ghost !h-[26px] !px-2 text-[11.5px] hover:!text-[var(--danger)]"
              >
                清除称呼（恢复匿名）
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
            <>
              <div className="flex items-center gap-3 text-[12px]">
                <label className="inline-flex items-center gap-1.5 cursor-pointer">
                  <input
                    type="radio"
                    name={`enroll-mode-${segmentId}`}
                    checked={enrollMode === 'new'}
                    onChange={() => setEnrollMode('new')}
                  />
                  <span>新建声纹档案</span>
                </label>
                {activeProfiles.length > 0 && (
                  <label className="inline-flex items-center gap-1.5 cursor-pointer">
                    <input
                      type="radio"
                      name={`enroll-mode-${segmentId}`}
                      checked={enrollMode === 'existing'}
                      onChange={() => setEnrollMode('existing')}
                    />
                    <span>补充到已有档案</span>
                  </label>
                )}
              </div>

              {enrollMode === 'new' ? (
                <div className="space-y-1">
                  <label className="block text-[12px] font-medium text-[var(--body-ink)]">
                    档案称呼
                  </label>
                  <input
                    type="text"
                    aria-label="声纹档案称呼"
                    value={enrollName}
                    maxLength={40}
                    placeholder="例如：张工"
                    onChange={(e) => setEnrollName(e.target.value)}
                    className="mac-field w-full !h-[32px] text-[13px]"
                  />
                </div>
              ) : (
                <div className="space-y-1">
                  <label className="block text-[12px] font-medium text-[var(--body-ink)]">
                    目标声纹档案
                  </label>
                  <select
                    aria-label="目标声纹档案"
                    value={enrollProfileId}
                    onChange={(e) => setEnrollProfileId(e.target.value)}
                    className="mac-select w-full !h-[32px] text-[12.5px]"
                  >
                    {activeProfiles.map((p) => (
                      <option key={p.profile_id} value={p.profile_id}>
                        {p.display_name}（已存 {p.active_samples} 条）
                      </option>
                    ))}
                  </select>
                </div>
              )}

              <div className="flex items-center justify-between gap-3">
                <label className="text-[12px] font-medium text-[var(--body-ink)] shrink-0">
                  本机保管期限
                </label>
                <select
                  aria-label="本机保管期限"
                  value={expiryDays}
                  onChange={(e) =>
                    setExpiryDays(Number(e.target.value) as 30 | 90 | 180 | 365)
                  }
                  className="mac-select !h-[30px] text-[12px] w-[140px]"
                >
                  <option value={30}>30 天后过期</option>
                  <option value={90}>90 天后过期</option>
                  <option value={180}>180 天后过期</option>
                  <option value={365}>365 天后过期</option>
                </select>
              </div>

              <label className="flex items-start gap-2 text-[12px] text-[var(--body-ink)] cursor-pointer select-none leading-relaxed">
                <input
                  type="checkbox"
                  className="mac-checkbox mt-0.5 shrink-0"
                  checked={consentChecked}
                  onChange={(e) => setConsentChecked(e.target.checked)}
                />
                <span>
                  确认本句为单人清晰原话；仅在本机加密保存声纹向量用于后续建议识别，随时可在设置中一键忘记。
                </span>
              </label>

              <label className="flex items-start gap-2 text-[12px] text-[var(--muted)] dark:text-slate-300/85 cursor-pointer select-none leading-relaxed">
                <input
                  type="checkbox"
                  className="mac-checkbox mt-0.5 shrink-0"
                  checked={alsoLabelOnEnroll}
                  onChange={(e) => setAlsoLabelOnEnroll(e.target.checked)}
                />
                <span>
                  同时将本场{info?.group ? `该组（${currentGroup?.segment_count ?? 1} 句）` : '该句'}标注为此称呼（默认仅建档不改名）
                </span>
              </label>

              <div className="flex items-center justify-end gap-2">
                <button
                  type="button"
                  onClick={onClose}
                  className="mac-btn-secondary !h-[30px] !px-2.5 text-[12px]"
                >
                  取消
                </button>
                {enrolledAwaitingLabelRetry ? (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void handleRetryLabelAfterEnroll()}
                    className="mac-btn-primary !h-[30px] !px-3 text-[12px]"
                  >
                    <span>{busy ? '重试中…' : '重试标注本场'}</span>
                  </button>
                ) : (
                  <button
                    type="button"
                    disabled={
                      busy ||
                      !consentChecked ||
                      (enrollMode === 'new' && !enrollName.trim()) ||
                      (enrollMode === 'existing' && !enrollProfileId)
                    }
                    onClick={() => void handleEnroll()}
                    className="mac-btn-primary !h-[30px] !px-3 text-[12px]"
                  >
                    <Fingerprint className="w-3.5 h-3.5" />
                    <span>{busy ? '提交中…' : '保存本机声纹'}</span>
                  </button>
                )}
              </div>
            </>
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
