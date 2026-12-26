import { memo, useCallback, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { SpeakerLocalGroup, SpeakerLocalProfile, TranscriptSegment } from '../../lib/types'
import type { SpeakerEnrollPayload, SpeakerEnrollResult, SpeakerLabelPayload } from './SpeakerSegmentControl'
import { audioWindow, excerptSource, GroupChangeNotice, groupChanged, SpeakerExcerpt, speakerError } from './SpeakerEditScope'

const MAX_SELECTABLE_SAMPLES = 60

export interface SpeakerSample {
  id: string
  token?: string
  segment?: TranscriptSegment
  voicedMs: number
}

interface Props {
  meetingId: string
  group?: SpeakerLocalGroup
  samples: SpeakerSample[]
  profiles: SpeakerLocalProfile[]
  initialName: string
  initialProfileId: string
  onEnroll: (payload: SpeakerEnrollPayload) => Promise<SpeakerEnrollResult>
  onApplyLabel?: (payload: SpeakerLabelPayload) => Promise<void>
  onSelectedSampleChange?: (sampleId: string) => void
  onClose: (reason?: string) => void
}

interface EnrollmentScope {
  group?: SpeakerLocalGroup
  sample: SpeakerSample
}

function normalizeSpeakerName(s: string): string {
  return s.normalize('NFKC').trim().replace(/\s+/g, ' ').toLowerCase()
}

function nameAction({ sample, group }: EnrollmentScope, displayName: string, profileId?: string): SpeakerLabelPayload {
  const name = { display_name: displayName, ...(profileId ? { profile_id: profileId } : {}) }
  return group
    ? { ...name, action: 'name_group', group_id: group.group_id, expected_group_token: group.group_state_token }
    : { ...name, action: 'name_segment', segment_id: sample.id, expected_segment_token: sample.token }
}

const SampleSelect = memo(function SampleSelect({
  samples,
  selectedId,
  onSelect,
}: {
  samples: SpeakerSample[]
  selectedId: string
  onSelect: (sampleId: string) => void
}) {
  return (
    <label className="flex items-center gap-2 min-w-0">
      <span className="shrink-0">选择采样原话</span>
      <select
        aria-label="选择采样原话"
        className="mac-select !h-[30px] !pr-8 truncate text-[12px] min-w-0 flex-1"
        value={selectedId}
        onChange={e => onSelect(e.target.value)}
      >
        {samples.map(item => {
          const rawText = item.segment?.text ?? ''
          const snippet = rawText.length > 20 ? `${rawText.slice(0, 20)}…` : rawText
          return (
            <option key={item.id} value={item.id}>
              {item.segment && excerptSource(item.segment)} · {(item.voicedMs / 1000).toFixed(1)} 秒 · {snippet}
            </option>
          )
        })}
      </select>
    </label>
  )
})

const ProfileSelect = memo(function ProfileSelect({
  ariaLabel,
  profiles,
  selectedProfileId,
  hasSelectedProfile,
  onSelect,
}: {
  ariaLabel: string
  profiles: SpeakerLocalProfile[]
  selectedProfileId: string
  hasSelectedProfile: boolean
  onSelect: (profileId: string) => void
}) {
  return (
    <select
      aria-label={ariaLabel}
      value={hasSelectedProfile ? selectedProfileId : ''}
      onChange={e => onSelect(e.target.value)}
      className="mac-select flex-1 min-w-[140px] !h-[30px] text-[12px]"
    >
      {!hasSelectedProfile && <option value="">请重新选择档案</option>}
      {profiles.map(profile => (
        <option key={profile.profile_id} value={profile.profile_id}>
          {profile.display_name}（已存 {profile.active_samples} 条）
        </option>
      ))}
    </select>
  )
})

// Mount once for each selected meeting and entry point. A row only authorizes its own segment.
export function SpeakerVoiceprintForm({
  meetingId, group, samples, profiles, initialName, initialProfileId, onEnroll, onApplyLabel, onSelectedSampleChange, onClose,
}: Props) {
  const [original, setOriginal] = useState<EnrollmentScope>(() => ({ group, sample: samples[0] }))
  const sampleById = useMemo(() => {
    const map = new Map<string, SpeakerSample>()
    for (let i = 0; i < samples.length; i++) {
      const s = samples[i]
      if (!map.has(s.id)) map.set(s.id, s)
    }
    return map
  }, [samples])
  const profileById = useMemo(() => {
    const map = new Map<string, SpeakerLocalProfile>()
    for (let i = 0; i < profiles.length; i++) {
      const p = profiles[i]
      if (!map.has(p.profile_id)) map.set(p.profile_id, p)
    }
    return map
  }, [profiles])
  const duplicateByNormName = useMemo(() => {
    const map = new Map<string, SpeakerLocalProfile>()
    for (let i = 0; i < profiles.length; i++) {
      const p = profiles[i]
      if (p.state === 'paused' || p.active_samples > 0 || p.pending_samples > 0) {
        const key = normalizeSpeakerName(p.display_name)
        if (!map.has(key)) map.set(key, p)
      }
    }
    return map
  }, [profiles])

  const sample = original.sample ? sampleById.get(original.sample.id) : undefined
  const selectedSampleId = sample?.id
  const selectableSamples = useMemo(() => {
    if (samples.length <= MAX_SELECTABLE_SAMPLES) return samples
    const top: SpeakerSample[] = []
    let selectedItem: SpeakerSample | undefined
    for (let i = 0; i < samples.length; i++) {
      const candidate = samples[i]
      if (selectedSampleId && candidate.id === selectedSampleId) {
        selectedItem = candidate
      }
      if (top.length < MAX_SELECTABLE_SAMPLES) {
        let pos = top.length
        while (pos > 0 && candidate.voicedMs > top[pos - 1].voicedMs) pos--
        top.splice(pos, 0, candidate)
      } else if (candidate.voicedMs > top[MAX_SELECTABLE_SAMPLES - 1].voicedMs) {
        let pos = MAX_SELECTABLE_SAMPLES - 1
        while (pos > 0 && candidate.voicedMs > top[pos - 1].voicedMs) pos--
        top.splice(pos, 0, candidate)
        top.length = MAX_SELECTABLE_SAMPLES
      }
    }
    if (selectedItem && !top.some(item => item.id === selectedItem!.id)) {
      top.push(selectedItem)
    }
    return top
  }, [samples, selectedSampleId])

  const matchingProfile = profileById.get(initialProfileId)
  const modeName = useId()
  const [existing, setExisting] = useState(Boolean(matchingProfile))
  const [name, setName] = useState(initialName)
  const [profileId, setProfileId] = useState(matchingProfile?.profile_id || profiles[0]?.profile_id || '')
  const [expiry, setExpiry] = useState<SpeakerEnrollPayload['expiry_days']>(180)
  const [consent, setConsent] = useState(false)
  const [alsoLabel, setAlsoLabel] = useState(false)
  const [retry, setRetry] = useState<{ name: string; profileId?: string } | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const mounted = useRef(false)
  const expired = !sample || group?.group_id !== original.group?.group_id
  useLayoutEffect(() => {
    mounted.current = !expired
    if (expired) onClose('所选原话已不可用，操作已取消。')
    return () => { mounted.current = false }
  }, [expired, onClose])

  useLayoutEffect(() => {
    if (selectedSampleId) onSelectedSampleChange?.(selectedSampleId)
  }, [selectedSampleId, onSelectedSampleChange])

  const windowKey = audioWindow(sample?.segment)
  useLayoutEffect(() => {
    setConsent(false)
    setAlsoLabel(false)
  }, [sample?.id, sample?.token, windowKey, existing, profileId, expiry])

  const handleSelectSample = useCallback((nextId: string) => {
    const chosen = sampleById.get(nextId)
    if (chosen) setOriginal(prev => ({ ...prev, sample: chosen }))
    setError('')
  }, [sampleById])

  const handleSelectProfile = useCallback((nextProfileId: string) => {
    setProfileId(nextProfileId)
  }, [])

  if (!sample || expired) return null
  const groupUpdated = group && original.group && groupChanged(original.group, group)
  const sampleUpdated = sample.token !== original.sample.token
  const audioUpdated = windowKey !== audioWindow(original.sample.segment)
  const unavailable = !sample.token || (group && !group.group_state_token) || (audioUpdated && !sampleUpdated)
  const changed = groupUpdated || sampleUpdated || audioUpdated
  const latest: EnrollmentScope = { group, sample }
  const scope = changed ? latest : original
  const count = group?.segment_count ?? 1
  const selectedProfile = profileById.get(profileId)
  const displayName = existing ? selectedProfile?.display_name ?? '' : name.trim()
  const duplicateProfile = !retry && !existing && name.trim()
    ? duplicateByNormName.get(normalizeSpeakerName(name))
    : undefined

  async function save() {
    if (busy || unavailable || !scope.sample.token) return
    if (!retry && (!consent || !displayName || Boolean(duplicateProfile))) return
    setBusy(true)
    setError('')
    // Freeze the exact selection accepted on this click before waiting for the enrollment request.
    if (!retry) setOriginal(scope)
    try {
      let label = retry
      if (!label) {
        const created = await onEnroll({
          meeting_id: meetingId,
          segment_id: scope.sample.id,
          expected_segment_token: scope.sample.token,
          ...(scope.group ? { group_id: scope.group.group_id, expected_group_token: scope.group.group_state_token } : {}),
          ...(existing ? { profile_id: profileId } : { display_name: displayName }),
          expiry_days: expiry,
          consent_confirmed: true,
        })
        if (!mounted.current) return
        if (alsoLabel) label = { name: displayName, profileId: existing ? profileId : created?.profile_id }
      }
      if (label && onApplyLabel) {
        try {
          await onApplyLabel(nameAction(scope, label.name, label.profileId))
        } catch (err) {
          if (!mounted.current) return
          setRetry(label)
          setError('声纹已提交，标注未保存。' + speakerError(err, '请核对范围后单独重试标注。'))
          return
        }
      }
      if (mounted.current) onClose()
    } catch (err) {
      setConsent(false)
      setError(speakerError(err, '登记本机声纹失败，请核对采样原话后重试。'))
    } finally {
      if (mounted.current) setBusy(false)
    }
  }

  return (
    <div className="space-y-1.5 text-[12px] text-[var(--body-ink)]">
      {original.group && group && <GroupChangeNotice original={original.group} current={group} />}
      {(sampleUpdated || audioUpdated) && (
        <div role="status" className="space-y-1 text-[var(--warning)]">
          <p>{retry ? '原话已更新，请核对标注范围。' : '采样原话或授权已更新，请重新核对并勾选同意。'}</p>
          <SpeakerExcerpt label={retry ? '登记原话' : '原采样'} segment={original.sample.segment} />
        </div>
      )}
      {unavailable && <p role="alert" className="text-[var(--warning)]">原话或分组尚未同步，请刷新后重试。</p>}
      <div data-testid={group ? 'speaker-bar-enroll-preview' : undefined}>
        <SpeakerExcerpt label={retry ? '待标注原话' : '采样原话'} segment={sample.segment} />
      </div>
      {retry ? (
        <p>仅重试将{group ? `本组（${count} 句）` : '这一句'}标注为「{retry.name}」，不会重复登记声纹。</p>
      ) : (
        <fieldset disabled={busy} className="space-y-1.5 min-w-0">
          {group && selectableSamples.length > 1 && (
            <SampleSelect
              samples={selectableSamples}
              selectedId={sample.id}
              onSelect={handleSelectSample}
            />
          )}
          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex gap-3">
              <label className="inline-flex items-center gap-1.5 cursor-pointer">
                <input type="radio" className="mac-radio" name={modeName} checked={!existing} onChange={() => setExisting(false)} />
                <span>{group ? '新建档案' : '新建声纹档案'}</span>
              </label>
              {(profiles.length > 0 || existing) && (
                <label className="inline-flex items-center gap-1.5 cursor-pointer">
                  <input type="radio" className="mac-radio" name={modeName} checked={existing} onChange={() => setExisting(true)} />
                  <span>补充到已有档案</span>
                </label>
              )}
            </div>
            {existing ? (
              <ProfileSelect
                ariaLabel={group ? '选择已有声纹档案' : '目标声纹档案'}
                profiles={profiles}
                selectedProfileId={profileId}
                hasSelectedProfile={Boolean(selectedProfile)}
                onSelect={handleSelectProfile}
              />
            ) : (
              <input
                type="text"
                aria-label="声纹档案称呼"
                placeholder="声纹档案称呼（如：张工）"
                value={name}
                maxLength={40}
                onChange={e => setName(e.target.value)}
                className="mac-field flex-1 min-w-[140px] !h-[30px] text-[12px]"
              />
            )}
            <select
              aria-label={group ? '声纹保管期限' : '本机保管期限'}
              value={expiry}
              onChange={e => setExpiry(Number(e.target.value) as SpeakerEnrollPayload['expiry_days'])}
              className="mac-select !h-[30px] text-[12px]"
            >
              {[30, 90, 180, 365].map(days => <option key={days} value={days}>{days} 天后过期</option>)}
            </select>
          </div>
          {duplicateProfile && (
            <div
              role="status"
              data-testid="speaker-duplicate-profile-warning"
              className="flex flex-wrap items-center justify-between gap-2 rounded-[8px] border border-[var(--warning-line)] bg-[var(--warning-bg)]/60 px-2.5 py-1.5 text-[11.5px] text-[var(--warning)]"
            >
              <span>已存在同名声纹档案「{duplicateProfile.display_name}」，新建重复档案会导致匹配冲突。</span>
              <button
                type="button"
                onClick={() => {
                  setExisting(true)
                  setProfileId(duplicateProfile.profile_id)
                  setError('')
                }}
                className="mac-btn-secondary !h-[24px] !px-2 text-[11.5px]"
              >
                改为补充到该档案
              </button>
            </div>
          )}
          <label className="flex items-start gap-2 cursor-pointer leading-relaxed">
            <input type="checkbox" className="mac-checkbox mt-0.5 shrink-0" checked={consent}
              disabled={Boolean(unavailable)} onChange={e => setConsent(e.target.checked)} />
            我确认已告知发言人，所选原话为单人清晰发言。同意仅在本机加密保存声纹，用于跨场识别建议，可随时在设置中删除。
          </label>
          {onApplyLabel && (
            <label className="flex items-start gap-2 cursor-pointer leading-relaxed">
              <input type="checkbox" className="mac-checkbox mt-0.5 shrink-0" checked={alsoLabel}
                onChange={e => setAlsoLabel(e.target.checked)} />
              同时将本场{group ? `该组（${count} 句）` : '这一句'}标注为此称呼（默认仅建档不改名）
            </label>
          )}
        </fieldset>
      )}
      {error && <p role="alert" className="text-[var(--danger)]">{error}</p>}
      <div className="flex flex-wrap items-center justify-end gap-2">
        <button type="button" disabled={busy} onClick={() => onClose()} className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]">
          {retry ? '稍后处理' : '取消'}
        </button>
        <button type="button" disabled={busy || Boolean(unavailable) || (!retry && (!consent || !displayName || Boolean(duplicateProfile)))}
          onClick={() => void save()} className="mac-btn-primary !h-[28px] !px-3 text-[12px]">
          {busy ? '提交中…' : retry
            ? changed ? `按最新 ${count} 句重试标注` : '重试标注本场'
            : changed ? `按最新 ${count} 句范围保存声纹` : '保存本机声纹'}
        </button>
      </div>
    </div>
  )
}
