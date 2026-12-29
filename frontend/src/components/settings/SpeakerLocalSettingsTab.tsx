import React, { useCallback, useEffect, useRef, useState } from 'react'
import {
  Check,
  ChevronDown,
  ChevronRight,
  Download,
  ExternalLink,
  FolderInput,
  Info,
  Pause,
  Pencil,
  Play,
  RefreshCw,
  ShieldCheck,
  Trash2,
  UserRoundCheck,
  X,
} from 'lucide-react'
import { SettingsSwitch } from './SettingsSwitch'
import { postNative } from '../../lib/nativeBridge'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import type {
  NativeState,
  SpeakerLocalProfile,
  SpeakerLocalProfilesResponse,
  SpeakerLocalSettings,
} from '../../lib/types'

export interface SpeakerLocalSettingsTabProps {
  api: <T = unknown>(
    path: string,
    opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown },
  ) => Promise<T>
  effectiveTheme: 'light' | 'dark'
  nativeAvailable: boolean
  nativeState: NativeState | null
  onSettingsChanged?: () => void
  onOpenTranscriptSource: (meetingId: string, segmentId: string) => void
}

function formatMegabytes(bytes: number): string {
  return `${(bytes / 1_000_000).toFixed(1)} MB`
}

function formatExpiryDate(unixSec?: number | null): string {
  if (!unixSec || unixSec <= 0) return '—'
  const d = new Date(unixSec * 1000)
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

function formatClipRange(startMS: number, endMS: number): string {
  const fmt = (ms: number) => {
    const total = Math.max(0, Math.floor(ms / 1000))
    const mm = String(Math.floor(total / 60)).padStart(2, '0')
    const ss = String(total % 60).padStart(2, '0')
    return `${mm}:${ss}`
  }
  return `${fmt(startMS)}–${fmt(endMS)}`
}

function SpeakerRenameInlineForm({
  profileId,
  fallbackName,
  isBusy,
  getInitialDraft,
  onDraftChange,
  consumeAutoFocus,
  onSubmit,
  onCancel,
}: {
  profileId: string
  fallbackName: string
  isBusy: boolean
  getInitialDraft: (profileId: string, fallback: string) => string
  onDraftChange: (profileId: string, draft: string) => void
  consumeAutoFocus: (profileId: string) => boolean
  onSubmit: (draft: string) => void
  onCancel: () => void
}) {
  const [draft, setDraft] = useState(() => getInitialDraft(profileId, fallbackName))
  const inputRef = useRef<HTMLInputElement | null>(null)
  useEffect(() => {
    if (consumeAutoFocus(profileId)) {
      inputRef.current?.focus()
    }
  }, [profileId, consumeAutoFocus])
  return (
    <div className="flex items-center gap-2 flex-wrap">
      <input
        ref={inputRef}
        type="text"
        aria-label="修改发言人称呼"
        value={draft}
        maxLength={40}
        onChange={(e) => {
          const next = e.target.value
          setDraft(next)
          onDraftChange(profileId, next)
        }}
        onKeyDown={(e) => {
          if (e.key === 'Enter') onSubmit(draft)
          if (e.key === 'Escape') onCancel()
        }}
        className="mac-field !h-[30px] max-w-[220px] text-[13px]"
      />
      <button
        type="button"
        disabled={isBusy || !draft.trim()}
        onClick={() => onSubmit(draft)}
        className="mac-btn-primary !h-[30px] !px-2.5 text-[12px]"
      >
        <Check className="w-3.5 h-3.5" />
        <span>保存</span>
      </button>
      <button
        type="button"
        onClick={onCancel}
        className="mac-btn-secondary !h-[30px] !px-2.5 text-[12px]"
      >
        取消
      </button>
    </div>
  )
}

const SpeakerProfileRow = React.memo(function SpeakerProfileRow({
  profile,
  isExpanded,
  isRenaming,
  isForgetting,
  isBusy,
  itemRef,
  getRenameDraft,
  onRenameDraftChange,
  consumeRenameAutoFocus,
  onToggleExpand,
  onStartRename,
  onCancelRename,
  onSubmitRename,
  onTogglePause,
  onToggleForgetting,
  onCancelForgetting,
  onForgetProfile,
  onOpenTranscriptSource,
  onRemoveSample,
}: {
  profile: SpeakerLocalProfile
  isExpanded: boolean
  isRenaming: boolean
  isForgetting: boolean
  isBusy: boolean
  itemRef?: (el: HTMLElement | null) => void
  getRenameDraft: (profileId: string, fallback: string) => string
  onRenameDraftChange: (profileId: string, draft: string) => void
  consumeRenameAutoFocus: (profileId: string) => boolean
  onToggleExpand: (profileId: string) => void
  onStartRename: (profileId: string) => void
  onCancelRename: () => void
  onSubmitRename: (profile: SpeakerLocalProfile, draft: string) => void
  onTogglePause: (profile: SpeakerLocalProfile) => void
  onToggleForgetting: (profileId: string) => void
  onCancelForgetting: () => void
  onForgetProfile: (profile: SpeakerLocalProfile) => void
  onOpenTranscriptSource: (meetingId: string, segmentId: string) => void
  onRemoveSample: (profileId: string, sampleId: string) => void
}) {
  const isPaused = profile.state === 'paused'

  return (
    <div ref={itemRef} className="px-5 py-3.5 space-y-2.5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0 flex-1 space-y-1">
          {isRenaming ? (
            <SpeakerRenameInlineForm
              profileId={profile.profile_id}
              fallbackName={profile.display_name}
              isBusy={isBusy}
              getInitialDraft={getRenameDraft}
              onDraftChange={onRenameDraftChange}
              consumeAutoFocus={consumeRenameAutoFocus}
              onSubmit={(draft) => onSubmitRename(profile, draft)}
              onCancel={onCancelRename}
            />
          ) : (
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-[14px] font-semibold text-[var(--text)]">
                {profile.display_name}
              </span>
              <span
                className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium ${
                  isPaused
                    ? 'border-[var(--line)] bg-[var(--panel)] text-[var(--muted)]'
                    : profile.active_samples > 0
                      ? 'border-[var(--success-line)] bg-[var(--success-bg)] text-[var(--success)]'
                      : profile.pending_samples > 0
                        ? 'border-[var(--accent)]/35 bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                        : 'border-[var(--warning-line)] bg-[var(--warning-bg)] text-[var(--warning)]'
                }`}
              >
                {isPaused
                  ? '已暂停匹配'
                  : profile.active_samples > 0
                    ? '已保管 · 可匹配'
                    : profile.pending_samples > 0
                      ? '本机提取中…'
                      : '暂无有效样本'}
              </span>
            </div>
          )}

          <div className="text-[12px] text-[var(--muted)] mono-num tabular-nums flex items-center gap-2 flex-wrap">
            <span>有效样本 {profile.active_samples} 条</span>
            {profile.pending_samples > 0 && (
              <span className="text-[var(--accent-ink)]">
                提取中 {profile.pending_samples} 条
              </span>
            )}
            {profile.failed_samples > 0 && (
              <span className="text-[var(--danger)]">
                失败 {profile.failed_samples} 条
              </span>
            )}
            <span>·</span>
            <span>来源 {profile.source_meeting_count} 场会议</span>
            {profile.next_expiry ? (
              <>
                <span>·</span>
                <span>到期 {formatExpiryDate(profile.next_expiry)}</span>
              </>
            ) : null}
          </div>
        </div>

        <div className="flex items-center gap-1.5 flex-wrap shrink-0">
          <button
            type="button"
            onClick={() => onToggleExpand(profile.profile_id)}
            className="mac-btn-secondary !h-[30px] !px-2.5 text-[12px]"
          >
            {isExpanded ? (
              <ChevronDown className="w-3.5 h-3.5" />
            ) : (
              <ChevronRight className="w-3.5 h-3.5" />
            )}
            <span>来源样本 ({profile.samples.length})</span>
          </button>

          {!isRenaming && (
            <button
              type="button"
              disabled={isBusy}
              onClick={() => onStartRename(profile.profile_id)}
              className="mac-btn-secondary !h-[30px] !px-2.5 text-[12px]"
            >
              <Pencil className="w-3.5 h-3.5" />
              <span>改名</span>
            </button>
          )}

          <button
            type="button"
            disabled={isBusy}
            onClick={() => onTogglePause(profile)}
            className="mac-btn-secondary !h-[30px] !px-2.5 text-[12px]"
          >
            {isPaused ? (
              <>
                <Play className="w-3.5 h-3.5" />
                <span>恢复</span>
              </>
            ) : (
              <>
                <Pause className="w-3.5 h-3.5" />
                <span>暂停</span>
              </>
            )}
          </button>

          <button
            type="button"
            disabled={isBusy}
            onClick={() => onToggleForgetting(profile.profile_id)}
            className="mac-btn-ghost !h-[30px] !px-2.5 text-[12px] hover:!text-[var(--danger)]"
          >
            <Trash2 className="w-3.5 h-3.5" />
            <span>忘记声纹</span>
          </button>
        </div>
      </div>

      {isForgetting && (
        <div className="rounded-[10px] border border-[var(--danger-line)] bg-[var(--danger-bg)] px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-[12px]">
          <span className="text-[var(--danger)] font-medium">
            确认忘记「{profile.display_name}」？此操作会立即停止后续声纹建议并清除本机加密样本（不修改已确认的历史原话）。
          </span>
          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              disabled={isBusy}
              onClick={() => onForgetProfile(profile)}
              className="mac-btn-danger !h-[28px] !px-2.5 text-[12px]"
            >
              确认忘记
            </button>
            <button
              type="button"
              onClick={onCancelForgetting}
              className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
            >
              取消
            </button>
          </div>
        </div>
      )}

      {isExpanded && (
        <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)]/65 divide-y divide-[var(--line)]">
          {profile.samples.length === 0 ? (
            <div className="px-3.5 py-2.5 text-[12px] text-[var(--muted)]">
              当前没有保留中的声纹来源片段。
            </div>
          ) : (
            profile.samples.map((s) => (
              <div
                key={s.sample_id}
                className="px-3.5 py-2.5 flex flex-wrap items-start justify-between gap-3 text-[12px]"
              >
                <div className="min-w-0 flex-1 space-y-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="font-medium text-[var(--text)]">
                      {s.meeting_title}
                    </span>
                    <span className="mono-num tabular-nums text-[var(--muted)]">
                      {formatClipRange(s.start_ms, s.end_ms)}
                    </span>
                    <span
                      className={`inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-medium ${
                        s.state === 'active'
                          ? 'bg-[var(--success-bg)] text-[var(--success)]'
                          : s.state === 'waiting_vault'
                            ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                            : s.state === 'failed'
                              ? 'bg-[var(--danger-bg)] text-[var(--danger)]'
                              : 'bg-[var(--panel)] text-[var(--muted)]'
                      }`}
                    >
                      {s.state === 'active'
                        ? '已保管'
                        : s.state === 'waiting_vault'
                          ? '提取中'
                          : s.state === 'failed'
                            ? '提取失败'
                            : '清理中'}
                    </span>
                  </div>
                  {s.segment_text_preview && (
                    <p className="text-[var(--body-ink)] line-clamp-2">
                      “{s.segment_text_preview}”
                    </p>
                  )}
                  {s.error && (
                    <p className="text-[var(--danger)]">原因：{s.error}</p>
                  )}
                </div>

                <div className="flex items-center gap-1.5 shrink-0">
                  {s.meeting_id && s.segment_id && s.state !== 'cleanup_pending' && (
                    <button
                      type="button"
                      onClick={() => onOpenTranscriptSource(s.meeting_id, s.segment_id)}
                      className="mac-btn-secondary !h-[26px] !px-2 text-[11.5px]"
                    >
                      <ExternalLink className="w-3 h-3" />
                      <span>原话</span>
                    </button>
                  )}
                  {s.state !== 'cleanup_pending' && (
                    <button
                      type="button"
                      disabled={isBusy}
                      onClick={() => onRemoveSample(profile.profile_id, s.sample_id)}
                      className="mac-btn-ghost !h-[26px] !px-2 text-[11.5px] hover:!text-[var(--danger)]"
                    >
                      移除样本
                    </button>
                  )}
                </div>
              </div>
            ))
          )}
        </div>
      )}
    </div>
  )
})

const SpeakerProfilesList = React.memo(function SpeakerProfilesList({
  profiles,
  expandedProfileIds,
  renamingId,
  forgettingId,
  busyProfileId,
  getRenameDraft,
  onRenameDraftChange,
  consumeRenameAutoFocus,
  onToggleExpand,
  onStartRename,
  onCancelRename,
  onSubmitRename,
  onTogglePause,
  onToggleForgetting,
  onCancelForgetting,
  onForgetProfile,
  onOpenTranscriptSource,
  onRemoveSample,
}: {
  profiles: SpeakerLocalProfile[]
  expandedProfileIds: Set<string>
  renamingId: string | null
  forgettingId: string | null
  busyProfileId: string | null
  getRenameDraft: (profileId: string, fallback: string) => string
  onRenameDraftChange: (profileId: string, draft: string) => void
  consumeRenameAutoFocus: (profileId: string) => boolean
  onToggleExpand: (profileId: string) => void
  onStartRename: (profileId: string) => void
  onCancelRename: () => void
  onSubmitRename: (profile: SpeakerLocalProfile, draft: string) => void
  onTogglePause: (profile: SpeakerLocalProfile) => void
  onToggleForgetting: (profileId: string) => void
  onCancelForgetting: () => void
  onForgetProfile: (profile: SpeakerLocalProfile) => void
  onOpenTranscriptSource: (meetingId: string, segmentId: string) => void
  onRemoveSample: (profileId: string, sampleId: string) => void
}) {
  const getItemKey = useCallback((idx: number) => profiles[idx].profile_id, [profiles])
  const virtual = useVirtualWindow({
    count: profiles.length,
    estimateSize: 78,
    itemGap: 0,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })

  const visible = virtual.isVirtualized
    ? profiles.slice(virtual.startIndex, virtual.endIndex)
    : profiles

  const rows = visible.map((profile) => (
    <SpeakerProfileRow
      key={profile.profile_id}
      profile={profile}
      isExpanded={expandedProfileIds.has(profile.profile_id)}
      isRenaming={renamingId === profile.profile_id}
      isForgetting={forgettingId === profile.profile_id}
      isBusy={busyProfileId === profile.profile_id}
      itemRef={virtual.isVirtualized ? virtual.getItemRef(profile.profile_id) : undefined}
      getRenameDraft={getRenameDraft}
      onRenameDraftChange={onRenameDraftChange}
      consumeRenameAutoFocus={consumeRenameAutoFocus}
      onToggleExpand={onToggleExpand}
      onStartRename={onStartRename}
      onCancelRename={onCancelRename}
      onSubmitRename={onSubmitRename}
      onTogglePause={onTogglePause}
      onToggleForgetting={onToggleForgetting}
      onCancelForgetting={onCancelForgetting}
      onForgetProfile={onForgetProfile}
      onOpenTranscriptSource={onOpenTranscriptSource}
      onRemoveSample={onRemoveSample}
    />
  ))

  if (virtual.isVirtualized) {
    return (
      <div ref={virtual.scrollRef} className="max-h-[60vh] overflow-y-auto vera-scroll">
        <div
          className="divide-y divide-[var(--line)]"
          style={{ paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }}
        >
          {rows}
        </div>
      </div>
    )
  }

  return <div className="divide-y divide-[var(--line)]">{rows}</div>
})

export function SpeakerLocalSettingsTab({
  api,
  effectiveTheme,
  nativeAvailable,
  nativeState,
  onSettingsChanged,
  onOpenTranscriptSource,
}: SpeakerLocalSettingsTabProps) {
  const [cfg, setCfg] = useState<SpeakerLocalSettings | null>(null)
  const [profiles, setProfiles] = useState<SpeakerLocalProfile[]>([])
  const [vaultWarning, setVaultWarning] = useState('')
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [feedback, setFeedback] = useState('')
  const [expandedProfileIds, setExpandedProfileIds] = useState<Set<string>>(() => new Set())
  const [renamingId, setRenamingId] = useState<string | null>(null)
  const [forgettingId, setForgettingId] = useState<string | null>(null)
  const [busyProfileId, setBusyProfileId] = useState<string | null>(null)
  const busyProfileIdRef = useRef<string | null>(null)
  busyProfileIdRef.current = busyProfileId
  const renameDraftsRef = useRef<Map<string, string>>(new Map())
  const pendingRenameFocusIdRef = useRef<string | null>(null)

  const aliveRef = useRef(true)
  useEffect(() => {
    aliveRef.current = true
    return () => {
      aliveRef.current = false
    }
  }, [])

  const loadAll = useCallback(async (quiet = false) => {
    if (!quiet) {
      setLoading(true)
      setError('')
    }
    try {
      const [settingsRes, profilesRes] = await Promise.all([
        api<SpeakerLocalSettings>('/live/v2/speaker-local/settings'),
        api<SpeakerLocalProfilesResponse>('/live/v2/speaker-local/profiles'),
      ])
      if (!aliveRef.current) return
      setCfg(settingsRes)
      setProfiles(profilesRes.profiles ?? [])
      setVaultWarning(profilesRes.vault_warning ?? '')
    } catch (err) {
      if (!aliveRef.current) return
      if (!quiet) {
        setError(err instanceof Error ? err.message : '读取本机发言人识别配置失败')
      }
    } finally {
      if (!quiet && aliveRef.current) setLoading(false)
    }
  }, [api])

  useEffect(() => {
    void loadAll(false)
    if (nativeAvailable) {
      postNative({ action: 'checkSpeakerModels' })
    }
  }, [loadAll, nativeAvailable])

  // Poll cleanly using a primitive boolean dependency only while samples are waiting for native vault sync.
  const hasPendingVaultWork = profiles.some(
    (p) => p.pending_samples > 0 || p.cleanup_pending_samples > 0,
  )

  useEffect(() => {
    if (!hasPendingVaultWork) return
    const timer = window.setInterval(() => {
      void loadAll(true)
    }, 1500)
    return () => window.clearInterval(timer)
  }, [hasPendingVaultWork, loadAll])

  // Subscribe strictly to global wildcard (`meetingId === ''` / undefined) dirty notifications
  // with a 300ms debounce so live ASR per-meeting events never trigger `/profiles` write transactions.
  useEffect(() => {
    let debounceTimer: number | null = null
    const onDirty = (evt: Event) => {
      const detail = (evt as CustomEvent<{ meetingId?: string } | undefined>).detail
      if (detail?.meetingId) return
      if (debounceTimer !== null) {
        window.clearTimeout(debounceTimer)
      }
      debounceTimer = window.setTimeout(() => {
        debounceTimer = null
        void loadAll(true)
      }, 300)
    }
    window.addEventListener('zsjh-meeting-dirty', onDirty as EventListener)
    return () => {
      window.removeEventListener('zsjh-meeting-dirty', onDirty as EventListener)
      if (debounceTimer !== null) {
        window.clearTimeout(debounceTimer)
      }
    }
  }, [loadAll])

  const updateSettings = async (patch: Partial<SpeakerLocalSettings>) => {
    if (!cfg || saving) return
    setSaving(true)
    setError('')
    setFeedback('')
    const next: SpeakerLocalSettings = {
      enabled: patch.enabled ?? cfg.enabled,
      auto_enable_new_meetings:
        patch.enabled === false
          ? false
          : (patch.auto_enable_new_meetings ?? cfg.auto_enable_new_meetings),
      live_suggestions_enabled: patch.live_suggestions_enabled ?? cfg.live_suggestions_enabled,
      version: cfg.version,
    }
    try {
      const updated = await api<SpeakerLocalSettings>('/live/v2/speaker-local/settings', {
        method: 'PUT',
        body: {
          enabled: next.enabled,
          auto_enable_new_meetings: next.auto_enable_new_meetings,
          live_suggestions_enabled: next.live_suggestions_enabled,
        },
      })
      if (!aliveRef.current) return
      setCfg(updated)
      onSettingsChanged?.()
      if (nativeAvailable) {
        postNative({ action: 'wakeSpeakerLocal' })
      }
      await loadAll(true)
    } catch (err) {
      if (!aliveRef.current) return
      setError(err instanceof Error ? err.message : '保存设置失败')
    } finally {
      if (aliveRef.current) setSaving(false)
    }
  }

  const toggleExpand = useCallback((pid: string) => {
    setExpandedProfileIds((prev) => {
      const next = new Set(prev)
      if (next.has(pid)) next.delete(pid)
      else next.add(pid)
      return next
    })
  }, [])

  const getRenameDraft = useCallback((profileId: string, fallback: string) => {
    const saved = renameDraftsRef.current.get(profileId)
    return saved !== undefined ? saved : fallback
  }, [])

  const handleRenameDraftChange = useCallback((profileId: string, draft: string) => {
    renameDraftsRef.current.set(profileId, draft)
  }, [])

  const consumeRenameAutoFocus = useCallback((profileId: string) => {
    if (pendingRenameFocusIdRef.current === profileId) {
      pendingRenameFocusIdRef.current = null
      return true
    }
    return false
  }, [])

  const startRename = useCallback((profileId: string) => {
    renameDraftsRef.current.clear()
    pendingRenameFocusIdRef.current = profileId
    setRenamingId(profileId)
    setForgettingId(null)
  }, [])

  const cancelRename = useCallback(() => {
    renameDraftsRef.current.clear()
    pendingRenameFocusIdRef.current = null
    setRenamingId(null)
  }, [])

  const toggleForgetting = useCallback((profileId: string) => {
    setForgettingId((prev) => (prev === profileId ? null : profileId))
  }, [])

  const cancelForgetting = useCallback(() => {
    setForgettingId(null)
  }, [])

  const handleRenameSubmit = useCallback(async (profile: SpeakerLocalProfile, draft: string) => {
    const clean = draft.trim()
    if (!clean || busyProfileIdRef.current) return
    setBusyProfileId(profile.profile_id)
    setError('')
    setFeedback('')
    try {
      await api(`/live/v2/speaker-local/profiles/${profile.profile_id}`, {
        method: 'PATCH',
        body: { action: 'rename', display_name: clean },
      })
      if (!aliveRef.current) return
      renameDraftsRef.current.delete(profile.profile_id)
      pendingRenameFocusIdRef.current = null
      setRenamingId(null)
      if (nativeAvailable) postNative({ action: 'wakeSpeakerLocal' })
      setFeedback(`已将声纹称呼更新为「${clean}」`)
      await loadAll(true)
    } catch (err) {
      if (aliveRef.current) setError(err instanceof Error ? err.message : '改名失败')
    } finally {
      if (aliveRef.current) setBusyProfileId(null)
    }
  }, [api, loadAll, nativeAvailable])

  const handleTogglePause = useCallback(async (profile: SpeakerLocalProfile) => {
    if (busyProfileIdRef.current) return
    setBusyProfileId(profile.profile_id)
    setError('')
    setFeedback('')
    const action = profile.state === 'paused' ? 'resume' : 'pause'
    try {
      await api(`/live/v2/speaker-local/profiles/${profile.profile_id}`, {
        method: 'PATCH',
        body: { action },
      })
      if (!aliveRef.current) return
      if (nativeAvailable) postNative({ action: 'wakeSpeakerLocal' })
      setFeedback(
        action === 'pause'
          ? `已暂停「${profile.display_name}」的声纹匹配建议`
          : `已恢复「${profile.display_name}」的声纹匹配建议`,
      )
      await loadAll(true)
    } catch (err) {
      if (aliveRef.current) setError(err instanceof Error ? err.message : '更新声纹状态失败')
    } finally {
      if (aliveRef.current) setBusyProfileId(null)
    }
  }, [api, loadAll, nativeAvailable])

  const handleForgetProfile = useCallback(async (profile: SpeakerLocalProfile) => {
    if (busyProfileIdRef.current) return
    setBusyProfileId(profile.profile_id)
    setError('')
    setFeedback('')
    try {
      await api(`/live/v2/speaker-local/profiles/${profile.profile_id}`, {
        method: 'PATCH',
        body: { action: 'forget' },
      })
      if (!aliveRef.current) return
      renameDraftsRef.current.delete(profile.profile_id)
      if (pendingRenameFocusIdRef.current === profile.profile_id) {
        pendingRenameFocusIdRef.current = null
      }
      setRenamingId((prev) => (prev === profile.profile_id ? null : prev))
      setForgettingId(null)
      if (nativeAvailable) postNative({ action: 'wakeSpeakerLocal' })
      setFeedback(`已移除「${profile.display_name}」的本机声纹档案并安排清除加密样本`)
      await loadAll(true)
    } catch (err) {
      if (aliveRef.current) setError(err instanceof Error ? err.message : '忘记声纹失败')
    } finally {
      if (aliveRef.current) setBusyProfileId(null)
    }
  }, [api, loadAll, nativeAvailable])

  const handleRemoveSample = useCallback(async (profileId: string, sampleId: string) => {
    if (busyProfileIdRef.current) return
    setBusyProfileId(profileId)
    setError('')
    setFeedback('')
    try {
      await api(`/live/v2/speaker-local/profiles/${profileId}/samples/${sampleId}`, {
        method: 'DELETE',
        body: {},
      })
      if (!aliveRef.current) return
      if (nativeAvailable) postNative({ action: 'wakeSpeakerLocal' })
      setFeedback('已移除该条声纹样本并通知本机清理')
      await loadAll(true)
    } catch (err) {
      if (aliveRef.current) setError(err instanceof Error ? err.message : '移除样本失败')
    } finally {
      if (aliveRef.current) setBusyProfileId(null)
    }
  }, [api, loadAll, nativeAvailable])

  // Model status snapshot from DesktopHost
  const models = nativeState?.speakerModels ?? null
  const modelStatus = models?.status || 'unknown'
  const nativeReady = Boolean(nativeAvailable && nativeState?.ready)
  const modelInstalled = modelStatus === 'installed'
  const modelBusy = modelStatus === 'downloading' || modelStatus === 'verifying'
  const modelUnsupported = modelStatus === 'unsupported' || models?.supportedArchitecture === false
  const totalBytes = models?.totalBytes && models.totalBytes > 0 ? models.totalBytes : 59_872_965
  const doneBytes = Math.min(totalBytes, Math.max(0, models?.downloadedBytes ?? 0))
  const progressPct = totalBytes > 0 ? Math.round((doneBytes / totalBytes) * 100) : 0
  const speedMB = models?.speedBytesPerSec ? (models.speedBytesPerSec / 1_000_000).toFixed(1) : ''

  const modelBadgeLabel = modelInstalled
    ? '已就绪'
    : modelStatus === 'downloading'
      ? '下载中'
      : modelStatus === 'verifying'
        ? '校验中'
        : modelStatus === 'error'
          ? '安装失败'
          : modelUnsupported
            ? '暂不支持'
            : '未安装'

  const modelBadgeTone = modelInstalled
    ? 'border-[var(--success-line)] bg-[var(--success-bg)] text-[var(--success)]'
    : modelBusy
      ? 'border-[var(--accent)]/35 bg-[var(--accent-soft)] text-[var(--accent-ink)]'
      : modelStatus === 'error'
        ? 'border-[var(--danger-line)] bg-[var(--danger-bg)] text-[var(--danger)]'
        : 'border-[var(--line)] bg-[var(--panel)] text-[var(--muted)]'

  const modelDescription = modelInstalled
    ? '本机 CoreML 说话人分人与声纹模型已校验通过，可离线分析录音并生成建议称呼。'
    : modelStatus === 'downloading'
      ? `正在从${models?.activeSourceLabel ? ` ${models.activeSourceLabel} ` : '远端镜像'}下载并校验本机模型…`
      : modelStatus === 'verifying'
        ? '正在逐文件核对 SHA-256 校验值，确保模型完整可信…'
        : modelStatus === 'error'
          ? models?.errorMessage || '本机模型下载或校验失败，请重试或从本机缓存导入。'
          : modelUnsupported
            ? '当前设备架构暂不支持 Apple Silicon CoreML 说话人推理。'
            : '首次使用需下载约 60 MB 本机离线模型，支持断点续传与本机缓存导入。'

  const showMinimalCard =
    !loading && !error && Boolean(cfg) && !cfg?.enabled && profiles.length === 0 && !modelBusy

  if (showMinimalCard) {
    return (
      <section
        id="speaker-local-settings"
        aria-label="发言人识别"
        className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] px-6 py-10"
      >
        <div className="max-w-[440px] mx-auto text-center space-y-3">
          <div className="w-11 h-11 rounded-xl border border-[var(--line)] bg-[var(--panel)] mx-auto flex items-center justify-center text-[var(--body-ink)]">
            <UserRoundCheck className="w-5 h-5" />
          </div>
          <h2 className="text-[16px] font-semibold text-[var(--text)]">启用本机发言人识别</h2>
          <p className="text-[13px] text-[var(--muted)] leading-relaxed">
            完全在 Mac 本机离线区分同场不同声音，并可按需记住熟悉同事的声纹给出建议称呼，音频与声纹特征永不上传云端。
          </p>
          <div className="pt-2">
            <button
              type="button"
              disabled={saving}
              onClick={() => void updateSettings({ enabled: true })}
              className="mac-btn-primary !h-[36px] !px-4"
            >
              {saving ? '正在开启…' : '开启发言人识别'}
            </button>
          </div>
        </div>
      </section>
    )
  }

  return (
    <div id="speaker-local-settings" className="space-y-5">
      {/* Card 1: Master Opt-In & Behavior */}
      <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] overflow-hidden">
        <div className="px-5 py-4 flex flex-wrap items-start justify-between gap-4 border-b border-[var(--line)]">
          <div className="space-y-1 min-w-0 flex-1">
            <div className="flex items-center gap-2 flex-wrap">
              <h2 className="text-[15.5px] font-semibold text-[var(--text)]">
                本机发言人分人与声纹识别
              </h2>
              <span className="inline-flex items-center rounded-full border border-[var(--line)] bg-[var(--panel)] px-2 py-0.5 text-[11px] font-medium text-[var(--muted)]">
                Beta · 仅建议
              </span>
            </div>
            <p className="text-[12.5px] text-[var(--muted)] leading-relaxed">
              区分同场会议中的不同声音，并在跨场会议中对照你已保存的本机声纹给出建议称呼。
            </p>
          </div>
          <div className="flex items-center gap-3 shrink-0 pt-0.5">
            <span className="text-[12.5px] font-medium text-[var(--body-ink)]">
              {cfg?.enabled ? '已开启' : '默认关闭'}
            </span>
            <SettingsSwitch
              checked={Boolean(cfg?.enabled)}
              disabled={loading || saving || !cfg}
              ariaLabel="本机发言人分人与声纹识别"
              onChange={(v) => void updateSettings({ enabled: v })}
            />
          </div>
        </div>

        {/* Privacy & Honesty Boundary Strip */}
        <div className="px-5 py-3 bg-[var(--panel)]/60 border-b border-[var(--line)] flex items-start gap-2.5 text-[12px] text-[var(--body-ink)]">
          <ShieldCheck className="w-4 h-4 text-[var(--accent-ink)] shrink-0 mt-0.5" strokeWidth={1.7} />
          <p className="leading-relaxed">
            所有分人与声纹推理均在本机运行，声纹特征使用本机密钥加密存放；自动匹配结果始终仅作为建议展示，未经你手动确认不会写入纪要、默认导出或发送给任何云端模型。
          </p>
        </div>

        {/* Sub-options */}
        <div className="divide-y divide-[var(--line)]">
          <div className="px-5 py-3.5 flex items-center justify-between gap-4">
            <div className={`min-w-0 transition-opacity ${!cfg?.enabled ? 'opacity-60' : ''}`}>
              <div className="text-[13.5px] font-medium text-[var(--text)]">
                新建会议默认开启本场分人
              </div>
              <p className="text-[12px] text-[var(--muted)] dark:text-slate-300/80 mt-0.5">
                开启后，新的实时收听或录音导入会议会自动启用本机发言人分人，也可在单场会议中随时关闭。
              </p>
            </div>
            <SettingsSwitch
              checked={Boolean(cfg?.enabled && cfg?.auto_enable_new_meetings)}
              disabled={loading || saving || !cfg?.enabled}
              ariaLabel="新建会议默认开启本场分人"
              onChange={(v) => void updateSettings({ auto_enable_new_meetings: v })}
            />
          </div>

          <div className="px-5 py-3.5 flex items-center justify-between gap-4">
            <div className={`min-w-0 transition-opacity ${!cfg?.enabled ? 'opacity-60' : ''}`}>
              <div className="text-[13.5px] font-medium text-[var(--text)]">
                自动对照本机声纹给出建议名称
              </div>
              <p className="text-[12px] text-[var(--muted)] dark:text-slate-300/80 mt-0.5">
                分析或实时收听时对照下方已记住的声纹档案，高把握时显示「建议：姓名」供一键确认或排除。
              </p>
            </div>
            <SettingsSwitch
              checked={Boolean(cfg?.live_suggestions_enabled ?? true)}
              disabled={loading || saving || !cfg?.enabled}
              ariaLabel="自动对照本机声纹给出建议名称"
              onChange={(v) => void updateSettings({ live_suggestions_enabled: v })}
            />
          </div>
        </div>
      </section>

      {/* Card 2: On-Device CoreML Models */}
      <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] overflow-hidden">
        <div id="speaker-model-row" className="px-5 py-4 space-y-3">
          <div className="flex flex-wrap items-start justify-between gap-4">
            <div className="space-y-1 min-w-0 flex-1">
              <div className="flex items-center gap-2 flex-wrap">
                <h3 className="text-[14px] font-semibold text-[var(--text)]">
                  本机分人与声纹模型
                </h3>
                <span
                  id="speaker-model-badge"
                  data-state={
                    modelInstalled
                      ? 'ready'
                      : modelBusy
                        ? 'running'
                        : modelStatus === 'error'
                          ? 'failed'
                          : ''
                  }
                  className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-[12px] font-medium leading-4 ${modelBadgeTone}`}
                >
                  {modelBadgeLabel}
                </span>
              </div>
              <p className="text-[12px] text-[var(--muted)] mono-num tabular-nums">
                LS-EEND + Community-1 CoreML · 约 {formatMegabytes(totalBytes)} · 本机离线推理
              </p>
              <p
                id="speaker-model-state"
                role="status"
                aria-live="polite"
                className="text-[13px] text-[var(--body-ink)] text-pretty"
              >
                {modelDescription}
              </p>
            </div>

            {nativeAvailable && (
              <div className="flex flex-wrap items-center gap-2 shrink-0">
                {!modelUnsupported && !modelInstalled && !modelBusy && (
                  <button
                    id="install-speaker-models"
                    type="button"
                    disabled={!nativeReady || modelUnsupported || modelBusy}
                    onClick={() => postNative({ action: 'installSpeakerModels' })}
                    className="mac-btn-primary"
                  >
                    <Download className="w-3.5 h-3.5" strokeWidth={1.7} />
                    <span>{doneBytes > 0 ? '继续下载' : '下载本机模型 (60 MB)'}</span>
                  </button>
                )}

                {!modelInstalled && !modelBusy && Boolean(models?.hasLocalCache) && (
                  <button
                    id="import-speaker-models"
                    type="button"
                    disabled={!nativeReady || modelUnsupported || modelBusy}
                    onClick={() => postNative({ action: 'importCachedSpeakerModels' })}
                    className="mac-btn-secondary"
                  >
                    <FolderInput className="w-3.5 h-3.5" strokeWidth={1.7} />
                    <span>从本机缓存导入</span>
                  </button>
                )}

                {modelBusy && (
                  <button
                    id="cancel-speaker-models"
                    type="button"
                    disabled={!nativeReady}
                    onClick={() => postNative({ action: 'cancelSpeakerModelsDownload' })}
                    className="mac-btn-secondary"
                  >
                    <X className="w-3.5 h-3.5" strokeWidth={1.7} />
                    <span>取消</span>
                  </button>
                )}

                {!modelBusy && (
                  <button
                    id="check-speaker-models"
                    type="button"
                    disabled={!nativeReady}
                    onClick={() => postNative({ action: 'checkSpeakerModels' })}
                    className="mac-btn-secondary"
                  >
                    <RefreshCw className="w-3.5 h-3.5" strokeWidth={1.7} />
                    <span>检查状态</span>
                  </button>
                )}

                {(modelInstalled || doneBytes > 0) && !modelBusy && (
                  <button
                    id="remove-speaker-models"
                    type="button"
                    disabled={!nativeReady}
                    onClick={() => postNative({ action: 'removeSpeakerModels' })}
                    className="mac-btn-ghost hover:!text-[var(--danger)]"
                  >
                    <Trash2 className="w-3.5 h-3.5" strokeWidth={1.7} />
                    <span>{modelInstalled ? '移除释放空间' : '清理缓存'}</span>
                  </button>
                )}
              </div>
            )}
          </div>

          {nativeAvailable && modelBusy && (
            <div id="speaker-model-download" className="space-y-1.5 pt-0.5">
              <div className="h-1.5 rounded-full bg-[var(--panel)] overflow-hidden">
                <div
                  role="progressbar"
                  aria-label="本机声纹模型安装进度"
                  aria-valuemin={0}
                  aria-valuemax={100}
                  aria-valuenow={progressPct}
                  className="h-full rounded-full bg-[var(--accent)] transition-[width] duration-150"
                  style={{ width: `${Math.max(3, progressPct)}%` }}
                />
              </div>
              <div className="text-[12px] text-[var(--muted)] mono-num tabular-nums">
                {`${formatMegabytes(doneBytes)} / ${formatMegabytes(totalBytes)} (${progressPct}%)`}
                {speedMB ? ` · ${speedMB} MB/s` : ''}
                {models?.activeSourceLabel ? ` · ${models.activeSourceLabel}` : ''}
              </div>
            </div>
          )}

        </div>
      </section>

      {/* Feedback / Error banners */}
      {error && (
        <div
          role="alert"
          className="rounded-[12px] border border-[var(--danger-line)] bg-[var(--danger-bg)] px-4 py-2.5 text-[12.5px] text-[var(--danger)]"
        >
          {error}
        </div>
      )}
      {feedback && (
        <div
          role="status"
          className="rounded-[12px] border border-[var(--success-line)] bg-[var(--success-bg)] px-4 py-2.5 text-[12.5px] text-[var(--success)]"
        >
          {feedback}
        </div>
      )}

      {/* Card 3: Enrolled Local Voiceprints */}
      <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] overflow-hidden">
        <div className="px-5 py-4 border-b border-[var(--line)] flex items-center justify-between gap-3">
          <div>
            <h3 className="text-[14.5px] font-semibold text-[var(--text)] flex items-center gap-2">
              <UserRoundCheck className="w-4 h-4 text-[var(--accent-ink)]" strokeWidth={1.7} />
              <span>已记住的发言人声纹</span>
              <span className="text-[12px] font-normal text-[var(--muted)] mono-num tabular-nums">
                {profiles.length} / 30
              </span>
            </h3>
            <p className="text-[12px] text-[var(--muted)] mt-0.5">
              可在任意已保存录音的会议原话旁点击发言人标签并选择「记住TA的声纹」。
            </p>
          </div>
          <button
            type="button"
            disabled={loading}
            onClick={() => void loadAll(false)}
            className="mac-btn-secondary"
          >
            <RefreshCw className="w-3.5 h-3.5" strokeWidth={1.7} />
            <span>刷新</span>
          </button>
        </div>

        {cfg?.enabled && Boolean(vaultWarning) && (
          <div
            role="status"
            data-testid="settings-speaker-vault-warning"
            className="px-5 py-2.5 border-b border-[var(--warning-line)] bg-[var(--warning-bg)]/60 flex items-start gap-2 text-[12px] text-[var(--warning)]"
          >
            <Info className="w-4 h-4 shrink-0 mt-0.5" strokeWidth={1.7} />
            <span className="leading-relaxed">{vaultWarning}</span>
          </div>
        )}

        {loading ? (
          <div className="px-5 py-8 text-center text-[13px] text-[var(--muted)]">
            正在读取本机声纹档案…
          </div>
        ) : profiles.length === 0 ? (
          <div className="px-5 py-10 text-center space-y-1.5">
            <p className="text-[13.5px] font-medium text-[var(--text)]">还没有保存任何发言人声纹</p>
            <p className="text-[12.5px] text-[var(--muted)]">
              开启上方开关并安装模型后，在会议转写中点击任意一条单人清晰原话的发言人标签，即可选择「记住TA的声纹」。
            </p>
          </div>
        ) : (
          <SpeakerProfilesList
            profiles={profiles}
            expandedProfileIds={expandedProfileIds}
            renamingId={renamingId}
            forgettingId={forgettingId}
            busyProfileId={busyProfileId}
            getRenameDraft={getRenameDraft}
            onRenameDraftChange={handleRenameDraftChange}
            consumeRenameAutoFocus={consumeRenameAutoFocus}
            onToggleExpand={toggleExpand}
            onStartRename={startRename}
            onCancelRename={cancelRename}
            onSubmitRename={handleRenameSubmit}
            onTogglePause={handleTogglePause}
            onToggleForgetting={toggleForgetting}
            onCancelForgetting={cancelForgetting}
            onForgetProfile={handleForgetProfile}
            onOpenTranscriptSource={onOpenTranscriptSource}
            onRemoveSample={handleRemoveSample}
          />
        )}
      </section>
    </div>
  )
}
