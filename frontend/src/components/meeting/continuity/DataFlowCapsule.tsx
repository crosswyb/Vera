import { memo, useEffect, useRef, useState } from 'react'
import { ChevronDown, Lock, ShieldAlert, X } from 'lucide-react'
import { ApiError } from '../../../lib/api'
import type {
  LocalOnlyStatusResponse,
  LocalOnlySwitchNativeState,
  MeetingRecord,
  ResumeLocalOnlyOptions,
} from '../../../lib/types'
import { GlassCard, GlassLayer } from '../../liquid-glass'
import { POPOVER_GLASS_OPTICS, TOPBAR_GLASS_OPTICS } from '../../../lib/glassOptics'

export type EffectiveLocalOnlyState =
  | 'normal'
  | 'stopping_external'
  | 'local_only'
  | 'pending_verification'
  | 'resuming_cloud'

export function resolveEffectiveLocalOnlyState(opts: {
  targetMeetingId: string | null
  nativeSwitch: LocalOnlySwitchNativeState | null | undefined
  backendStatus: LocalOnlyStatusResponse | null | undefined
  pendingSwitchMeetingId: string | null
}): EffectiveLocalOnlyState {
  const { targetMeetingId, nativeSwitch, backendStatus, pendingSwitchMeetingId } = opts
  if (!targetMeetingId) return 'normal'

  const hasMatchingNative = Boolean(nativeSwitch && nativeSwitch.meetingId === targetMeetingId)
  const bState = backendStatus?.state

  if (hasMatchingNative && nativeSwitch) {
    if (nativeSwitch.state === 'stopping_external') return 'stopping_external'
    if (nativeSwitch.state === 'pending_verification') return 'pending_verification'
    if (nativeSwitch.state === 'resuming_cloud') return 'resuming_cloud'
    if (nativeSwitch.state === 'local_only') {
      // Never flash local_only unless native receipt verified cloudStopped && bufferCleared
      // and backend is not reporting pending_verification.
      if (bState === 'pending_verification') return 'pending_verification'
      if (nativeSwitch.cloudStopped && nativeSwitch.bufferCleared) {
        if (bState === 'stopping_external') return 'stopping_external'
        return 'local_only'
      }
      return 'stopping_external'
    }
  }

  if (pendingSwitchMeetingId === targetMeetingId) {
    if (bState === 'pending_verification') return 'pending_verification'
    if (bState === 'local_only' && backendStatus?.verified === true) return 'local_only'
    return 'stopping_external'
  }

  if (bState === 'stopping_external') return 'stopping_external'
  if (bState === 'pending_verification') return 'pending_verification'
  if (bState === 'resuming_cloud') return 'resuming_cloud'
  if (bState === 'local_only') {
    return backendStatus?.verified === false ? 'pending_verification' : 'local_only'
  }
  return 'normal'
}

function providerAudioLabel(provider?: string | null): string {
  if (!provider) return '本机转写'
  if (provider === 'qwen_local') return '本机 Qwen3-ASR'
  if (provider === 'apple_local') return 'Apple 中文识别'
  if (provider === 'local_asr_unavailable') return '本机转写暂不可用'
  if (provider === 'dashscope') return '云端转写'
  return provider
}

function formatCloudSpeechProvider(provider?: string | null): string {
  const key = (provider ?? '').trim()
  if (!key) return ''
  if (key === 'dashscope') return '阿里云百炼（DashScope）'
  if (key === 'deepseek') return 'DeepSeek 官方 ASR'
  return key
}

function formatCloudSpeechSource(source: string): string {
  const key = source.trim().toLowerCase()
  if (key === 'system') return '系统音频'
  if (key === 'microphone') return '麦克风'
  if (key === 'both') return '系统音频、麦克风'
  return source.trim()
}

export interface DataFlowCapsuleProps {
  targetMeeting: MeetingRecord | null
  isControllingBackgroundRecording: boolean
  liveSpeechProvider?: string
  modelRecipientName?: string
  modelRecipientUrl?: string
  searchEnabled?: boolean
  effectiveTheme: 'light' | 'dark'
  displayShared?: boolean
  nativeSwitch: LocalOnlySwitchNativeState | null | undefined
  backendStatus: LocalOnlyStatusResponse | null | undefined
  pendingSwitchMeetingId: string | null
  busyAction?: boolean
  onSwitchToLocalOnly: (meeting: MeetingRecord) => void
  onReverifyLocalOnly: (meeting: MeetingRecord) => void
  onResumeFromLocalOnly: (
    meeting: MeetingRecord,
    opts: ResumeLocalOnlyOptions,
  ) => Promise<void>
}

export const DataFlowCapsule = memo(function DataFlowCapsule({
  targetMeeting,
  isControllingBackgroundRecording,
  liveSpeechProvider,
  modelRecipientName,
  modelRecipientUrl,
  searchEnabled = false,
  effectiveTheme,
  displayShared = false,
  nativeSwitch,
  backendStatus,
  pendingSwitchMeetingId,
  busyAction = false,
  onSwitchToLocalOnly,
  onReverifyLocalOnly,
  onResumeFromLocalOnly,
}: DataFlowCapsuleProps) {
  const [popoverOpen, setPopoverOpen] = useState(false)
  const [restoreOpen, setRestoreOpen] = useState(false)
  const [restoreText, setRestoreText] = useState(true)
  const [restoreCloudAudio, setRestoreCloudAudio] = useState(false)
  const [restoreBusy, setRestoreBusy] = useState(false)
  const [restoreError, setRestoreError] = useState('')
  const [cloudTargetChangedNotice, setCloudTargetChangedNotice] = useState('')
  const wrapRef = useRef<HTMLDivElement | null>(null)
  const actionBtnRef = useRef<HTMLButtonElement | null>(null)
  const restoreCloseBtnRef = useRef<HTMLButtonElement | null>(null)
  const restoreWasOpenRef = useRef(false)
  const prevCloudTargetFingerprintRef = useRef<string | null>(null)
  const checkedCloudTargetFingerprintRef = useRef<string | null>(null)

  const targetId = targetMeeting?.id ?? null
  const ended = targetMeeting?.state === 'ended'
  const effectiveState = resolveEffectiveLocalOnlyState({
    targetMeetingId: targetId,
    nativeSwitch: ended && backendStatus?.state === 'restored_external' ? null : nativeSwitch,
    backendStatus,
    pendingSwitchMeetingId,
  })

  // Close popovers/modals cleanly when entering shared display mode
  useEffect(() => {
    if (displayShared) {
      setPopoverOpen(false)
      setRestoreOpen(false)
    }
  }, [displayShared])

  useEffect(() => {
    if (!popoverOpen) return
    const handleMouseDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        setPopoverOpen(false)
      }
    }
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        setPopoverOpen(false)
      }
    }
    document.addEventListener('mousedown', handleMouseDown)
    window.addEventListener('keydown', handleKeyDown)
    return () => {
      document.removeEventListener('mousedown', handleMouseDown)
      window.removeEventListener('keydown', handleKeyDown)
    }
  }, [popoverOpen])

  useEffect(() => {
    if (restoreOpen) {
      restoreWasOpenRef.current = true
      restoreCloseBtnRef.current?.focus()
    } else if (restoreWasOpenRef.current) {
      restoreWasOpenRef.current = false
      if (actionBtnRef.current && document.contains(actionBtnRef.current)) {
        actionBtnRef.current.focus()
      }
    }
  }, [restoreOpen])

  useEffect(() => {
    if (!restoreOpen) return
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !restoreBusy) {
        e.preventDefault()
        setRestoreOpen(false)
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [restoreOpen, restoreBusy])

  const cloudSpeechTarget = backendStatus?.cloud_speech_target ?? null
  const cloudProvider = (cloudSpeechTarget?.provider ?? '').trim()
  const cloudDestination = (cloudSpeechTarget?.destination ?? '').trim()
  const cloudSources = Array.isArray(cloudSpeechTarget?.sources)
    ? cloudSpeechTarget.sources.map((s) => String(s).trim()).filter(Boolean)
    : []
  const cloudSettingsRevision =
    typeof cloudSpeechTarget?.settings_revision === 'number' &&
    Number.isFinite(cloudSpeechTarget.settings_revision)
      ? cloudSpeechTarget.settings_revision
      : undefined
  const cloudCaptureEpoch = (cloudSpeechTarget?.capture_epoch ?? '').trim() || undefined
  const isLocalCloudProvider =
    !cloudProvider || ['apple_local', 'qwen_local', 'local_asr_unavailable'].includes(cloudProvider)
  const hasAllCloudBindingFields = Boolean(
    cloudSpeechTarget &&
      !isLocalCloudProvider &&
      cloudDestination &&
      cloudSettingsRevision !== undefined &&
      cloudCaptureEpoch &&
      cloudSources.length > 0,
  )
  const cloudSpeechTargetReady = hasAllCloudBindingFields
  const cloudSpeechUnavailableReason = !cloudSpeechTarget || isLocalCloudProvider
    ? '当前未配置可用的云端语音转写服务，音频将继续留在本机'
    : !cloudDestination
      ? '缺少云端语音目标地址，请先刷新或保持音频在本机'
      : cloudSettingsRevision === undefined
        ? '缺少云端语音配置版本信息，请先刷新核对后再授权云端音频'
        : !cloudCaptureEpoch
          ? '缺少当前采音轮次标识，请先刷新核对后再授权云端音频'
          : '当前未检测到可授权的活跃采集音源，音频将继续留在本机'
  const cloudProviderLabel = formatCloudSpeechProvider(cloudProvider)
  const cloudSourcesLabel = Array.from(new Set(cloudSources.map(formatCloudSpeechSource))).join('、')
  const normalizedCloudSources = Array.from(new Set(cloudSources)).sort()
  const cloudTargetFingerprint = cloudSpeechTarget
    ? JSON.stringify({
        provider: cloudProvider,
        destination: cloudDestination,
        settings_revision: cloudSettingsRevision ?? null,
        capture_epoch: cloudCaptureEpoch ?? null,
        sources: normalizedCloudSources,
      })
    : ''

  useEffect(() => {
    if (!restoreOpen) {
      prevCloudTargetFingerprintRef.current = null
      checkedCloudTargetFingerprintRef.current = null
      setCloudTargetChangedNotice('')
      return
    }
    const prevFp = prevCloudTargetFingerprintRef.current
    if (prevFp !== null && prevFp !== cloudTargetFingerprint) {
      setRestoreCloudAudio(false)
      checkedCloudTargetFingerprintRef.current = null
      setCloudTargetChangedNotice(
        '云转写目标、音源或采音轮次已变更，已取消勾选，请核对最新信息后重新确认。',
      )
    }
    prevCloudTargetFingerprintRef.current = cloudTargetFingerprint
  }, [restoreOpen, cloudTargetFingerprint])

  useEffect(() => {
    if (restoreOpen && !cloudSpeechTargetReady && restoreCloudAudio) {
      setRestoreCloudAudio(false)
      checkedCloudTargetFingerprintRef.current = null
    }
  }, [restoreOpen, cloudSpeechTargetReady, restoreCloudAudio])

  if (!targetMeeting) return null

  const speechAuth = targetMeeting.speech_authorization
  const backendChannels = backendStatus?.channels_enabled
  const nativeCloudBlocked = Boolean(
    nativeSwitch &&
      nativeSwitch.meetingId === targetId &&
      nativeSwitch.cloudStopped === true,
  )
  const isCloudAudioActive =
    effectiveState === 'normal' &&
    !nativeCloudBlocked &&
    (backendChannels?.cloud_audio === true ||
      (backendChannels === undefined &&
        Boolean(speechAuth?.authorized && !speechAuth?.revoked && speechAuth?.provider && !['apple_local', 'qwen_local'].includes(speechAuth.provider))) ||
      (backendChannels === undefined &&
        Boolean(liveSpeechProvider && !['apple_local', 'qwen_local'].includes(liveSpeechProvider) && speechAuth?.authorized)))

  const isTextModelActive =
    (effectiveState === 'normal' || effectiveState === 'resuming_cloud') &&
    (backendChannels?.text_model !== undefined
      ? Boolean(backendChannels.text_model)
      : Boolean(targetMeeting.permissions?.model))

  const isSearchActive =
    effectiveState === 'normal' &&
    Boolean(targetMeeting.permissions?.search && searchEnabled)

  const fallbackEngineLabel = nativeSwitch?.fallbackProvider
    ? providerAudioLabel(nativeSwitch.fallbackProvider)
    : providerAudioLabel(liveSpeechProvider || 'qwen_local')

  const textLabel = isTextModelActive
    ? `文字用 ${modelRecipientName || '已选服务'}`
    : '文字关闭'
  const audioLabel = isCloudAudioActive ? '音频用云端转写' : '音频在本机'
  const searchLabel = isSearchActive ? '搜索开启' : '搜索关闭'

  let fullSummary = `${audioLabel} · ${textLabel} · ${searchLabel}`
  let mediumSummary =
    isCloudAudioActive && isTextModelActive
      ? '云端音频 · 外部文字'
      : isCloudAudioActive
        ? '云端音频 · 仅转写'
        : isTextModelActive
          ? '本机音频 · 外部文字'
          : '仅本机处理'
  let compactSummary = isCloudAudioActive
    ? '含云音频'
    : isTextModelActive
      ? '含外部文字'
      : '仅本机'
  let actionLabel = '切到仅本机'
  let actionDisabled = busyAction
  let dotColor = isCloudAudioActive || isTextModelActive ? 'bg-[var(--accent)]' : 'bg-[var(--success)]'
  let capsuleBorder = 'border-[var(--border)]'

  if (effectiveState === 'stopping_external') {
    fullSummary = '正在停止外部处理 · 已阻断新发送'
    mediumSummary = '正在停止外部处理'
    compactSummary = '停止外发中'
    actionLabel = '停止中…'
    actionDisabled = true
    dotColor = 'bg-[var(--accent)]'
    capsuleBorder = 'border-[var(--accent-ring)]'
  } else if (effectiveState === 'resuming_cloud') {
    fullSummary = '正在确认云转写恢复…'
    mediumSummary = '正在确认云转写恢复…'
    compactSummary = '确认云转写中'
    actionLabel = '切到仅本机'
    actionDisabled = busyAction
    dotColor = 'bg-[var(--accent)]'
    capsuleBorder = 'border-[var(--accent-ring)]'
  } else if (effectiveState === 'local_only') {
    fullSummary =
      nativeSwitch?.fallbackProvider === 'local_asr_unavailable'
        ? '已切到仅本机 · 云转写已停，本机转写暂不可用'
        : `已切到仅本机 · ${fallbackEngineLabel}`
    mediumSummary = '已切到仅本机'
    compactSummary = '已切仅本机'
    actionLabel = '恢复对外处理'
    dotColor = 'bg-[var(--success)]'
    capsuleBorder = 'border-[var(--success-line)]'
  } else if (effectiveState === 'pending_verification') {
    fullSummary = '停止状态待核实 · 新发送已关闭'
    mediumSummary = '停止状态待核实'
    compactSummary = '状态待核实'
    actionLabel = '重新核实'
    dotColor = 'bg-[var(--warning)]'
    capsuleBorder = 'border-[var(--warning-line)]'
  }

  const controlTint = effectiveTheme === 'dark' ? 0.56 : 0.76
  const postMinutes = targetMeeting?.post_minutes_enabled
  if (postMinutes) {
    if (actionLabel === '切到仅本机') actionLabel = '切到会中仅本机'
    if (effectiveState === 'local_only' || mediumSummary === '仅本机处理') {
      fullSummary += ' · 会后自动整理全部转写'
      mediumSummary = '会中仅本机 · 会后自动纪要'
      compactSummary = '会中仅本机'
    }
  }
  const restrictedCount =
    backendStatus?.restricted_segment_count ??
    backendStatus?.restricted_segment_ids?.length ??
    0
  const textSendableCount = backendStatus?.text_model_sendable_segment_ids?.length ?? 0
  const cloudSendableCount = backendStatus?.cloud_audio_sendable_segment_ids?.length ?? 0

  const handlePrimaryAction = () => {
    if (actionDisabled) return
    if (effectiveState === 'normal' || effectiveState === 'resuming_cloud') {
      onSwitchToLocalOnly(targetMeeting)
    } else if (effectiveState === 'pending_verification') {
      onReverifyLocalOnly(targetMeeting)
    } else if (!ended && effectiveState === 'local_only') {
      setRestoreText(true)
      setRestoreCloudAudio(false)
      setRestoreError('')
      setCloudTargetChangedNotice('')
      prevCloudTargetFingerprintRef.current = cloudTargetFingerprint
      checkedCloudTargetFingerprintRef.current = null
      setRestoreOpen(true)
    }
  }

  const handleConfirmRestore = async () => {
    if (restoreBusy) return
    if (restoreCloudAudio) {
      if (!hasAllCloudBindingFields) {
        setRestoreCloudAudio(false)
        checkedCloudTargetFingerprintRef.current = null
        setRestoreError('云转写目标、配置版本、采音轮次或音源信息不完整，请刷新核对最新信息后再提交。')
        return
      }
      if (checkedCloudTargetFingerprintRef.current !== cloudTargetFingerprint) {
        setRestoreCloudAudio(false)
        checkedCloudTargetFingerprintRef.current = null
        setCloudTargetChangedNotice(
          '云转写目标、音源或采音轮次已变更，已取消勾选，请核对最新信息后重新确认。',
        )
        return
      }
    }
    const wantCloudAudio = restoreCloudAudio && hasAllCloudBindingFields
    if (!restoreText && !wantCloudAudio) {
      setRestoreError('请至少勾选一个需要恢复的外部通道，或点击保持仅本机。')
      return
    }
    setRestoreBusy(true)
    setRestoreError('')
    try {
      const payload: ResumeLocalOnlyOptions = {
        resumeTextModel: restoreText,
        resumeCloudAudio: wantCloudAudio,
        ...(cloudCaptureEpoch ? { captureEpoch: cloudCaptureEpoch } : {}),
        ...(wantCloudAudio
          ? {
              speechProvider: cloudProvider,
              speechDestination: cloudDestination,
              speechSettingsRevision: cloudSettingsRevision,
              speechSources: cloudSources,
            }
          : {}),
      }
      await onResumeFromLocalOnly(targetMeeting, payload)
      setRestoreOpen(false)
    } catch (err) {
      const isConflict =
        (err instanceof ApiError && err.status === 409) ||
        (typeof err === 'object' &&
          err !== null &&
          'status' in err &&
          (err as { status?: unknown }).status === 409)
      const msg = err instanceof Error ? err.message : '恢复对外处理失败，请重试'
      setRestoreError(
        isConflict
          ? `${msg}（语音配置或采集轮次已变化，请刷新确认最新目标与音源后再重新提交）`
          : msg,
      )
    } finally {
      setRestoreBusy(false)
    }
  }

  return (
    <>
      <div
        ref={wrapRef}
        id="data-flow-capsule"
        data-local-only-state={effectiveState}
        data-target-meeting-id={targetMeeting.id}
        className={`relative inline-flex items-center h-10 rounded-full border ${capsuleBorder} pl-2.5 xl:pl-3 pr-1 gap-1 xl:gap-1.5 shrink-0`}
        data-glass-host=""
      >
        <GlassLayer
          material="clear"
          tint={controlTint}
          blur={6}
          backdrop="header"
          optics={TOPBAR_GLASS_OPTICS}
        />

        <button
          id="flow-info-btn"
          type="button"
          aria-expanded={popoverOpen}
          aria-label="查看本场数据流向与分通道状态"
          title={fullSummary}
          onClick={() => setPopoverOpen((v) => !v)}
          className="relative z-10 inline-flex items-center gap-1.5 xl:gap-2 h-8 px-1 rounded-full text-[12.5px] font-medium text-[var(--text)] cursor-pointer outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)] min-w-0 shrink-0"
        >
          <span className={`w-2 h-2 rounded-full ${dotColor} shrink-0`} aria-hidden="true" />
          <span className="hidden 2xl:inline truncate max-w-[260px]">
            {fullSummary}
          </span>
          <span className="hidden xl:inline 2xl:hidden whitespace-nowrap">
            {mediumSummary}
          </span>
          <span className="xl:hidden whitespace-nowrap">{compactSummary}</span>
          <ChevronDown className="w-3.5 h-3.5 text-[var(--muted)] shrink-0" />
        </button>

        {!(ended && effectiveState === 'local_only') && <button
          ref={actionBtnRef}
          id="flow-action-btn"
          type="button"
          disabled={actionDisabled}
          onClick={handlePrimaryAction}
          className={`relative z-10 inline-flex items-center justify-center h-8 px-2.5 xl:px-3 rounded-full text-[12px] font-medium whitespace-nowrap cursor-pointer transition-colors outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)] disabled:opacity-55 disabled:cursor-not-allowed shrink-0 ${
            effectiveState === 'pending_verification'
              ? 'bg-[var(--warning-bg)] text-[var(--warning)] border border-[var(--warning-line)]'
              : effectiveState === 'local_only'
                ? 'bg-[var(--panel)] text-[var(--text)] border border-[var(--border)] hover:bg-[var(--nav-hover)]'
                : 'bg-[var(--control-bg)] text-[var(--text)] border border-[var(--border)] hover:bg-[var(--panel)]'
          }`}
        >
          {actionLabel}
        </button>}

        {popoverOpen && (
          <div
            role="region"
            aria-label="本场数据去向详情"
            data-testid="data-flow-popover"
            className="absolute left-0 top-[calc(100%+10px)] z-50"
          >
            <GlassCard
              tint={0.95}
              blur={20}
              optics={POPOVER_GLASS_OPTICS}
              className="w-[372px] max-w-[calc(100vw-2rem)] rounded-[16px] p-4 space-y-3 shadow-[0_18px_46px_rgba(15,23,42,0.18)]"
            >
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="text-[13.5px] font-semibold text-[var(--text)]">
                    本场实际数据去向与分通道状态
                  </div>
                  <div className="text-[12px] text-[var(--muted)] mt-0.5">
                    {isControllingBackgroundRecording
                      ? `当前绑定正在录音的会议：${displayShared ? '进行中会议' : targetMeeting.title}`
                      : '仅作用于当前会议，不改动其他会议与默认模式'}
                  </div>
                </div>
                <button
                  type="button"
                  aria-label="收起数据去向详情"
                  onClick={() => setPopoverOpen(false)}
                  className="mac-btn-ghost !h-8 !w-8 !px-0 shrink-0"
                >
                  <X className="w-4 h-4" />
                </button>
              </div>

              <div className="space-y-2 text-[12.5px]">
                <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] px-3 py-2 flex items-center justify-between gap-2">
                  <div className="min-w-0">
                    <div className="font-medium text-[var(--text)]">音频转写通道</div>
                    <div className="text-[11.5px] text-[var(--muted)] truncate">
                      {effectiveState === 'resuming_cloud'
                        ? '正在等待云端转写会话确认，确认前不启用云端音频'
                        : isCloudAudioActive
                          ? '已独立授权云端转写（仅本场生效）'
                          : fallbackEngineLabel}
                    </div>
                  </div>
                  <span className="text-[11.5px] font-medium text-[var(--body-ink)] shrink-0">
                    {effectiveState === 'resuming_cloud'
                      ? '正在确认云转写恢复…'
                      : effectiveState === 'local_only'
                        ? '已停流并清缓冲'
                        : isCloudAudioActive
                          ? '云端运行中'
                          : '本机处理'}
                  </span>
                </div>

                <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] px-3 py-2 flex items-center justify-between gap-2">
                  <div className="min-w-0">
                    <div className="font-medium text-[var(--text)]">
                      文字模型（{modelRecipientName || '未配置'}）
                    </div>
                    <div className="text-[11.5px] text-[var(--muted)] truncate">
                      {isTextModelActive
                        ? modelRecipientUrl || '已获本场文字处理授权'
                        : '当前未启用外发'}
                    </div>
                  </div>
                  <span className="text-[11.5px] font-medium text-[var(--body-ink)] shrink-0">
                    {effectiveState === 'stopping_external'
                      ? '停发中'
                      : effectiveState === 'pending_verification'
                        ? '回执待核实'
                        : effectiveState === 'local_only' || !isTextModelActive
                          ? '已关闭'
                          : '运行中'}
                  </span>
                </div>

                <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] px-3 py-2 flex items-center justify-between gap-2">
                  <div className="min-w-0">
                    <div className="font-medium text-[var(--text)]">联网搜索</div>
                    <div className="text-[11.5px] text-[var(--muted)]">
                      {isSearchActive ? '按需检索公开信息' : '当前已关闭'}
                    </div>
                  </div>
                  <span className="text-[11.5px] font-medium text-[var(--muted)] shrink-0">
                    {isSearchActive ? '已开启' : '已关闭'}
                  </span>
                </div>
              </div>

              {effectiveState === 'pending_verification' && (
                <div className="rounded-[10px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3 py-2.5 text-[12px] text-[var(--warning)] space-y-2">
                  <div className="flex items-start gap-2">
                    <ShieldAlert className="w-4 h-4 shrink-0 mt-0.5" />
                    <span>
                      新发送已在本机强制关闭；部分外部通道停流回执尚未返回。此前已发出的内容无法收回。
                    </span>
                  </div>
                </div>
              )}

              {effectiveState === 'resuming_cloud' && (
                <div className="rounded-[10px] border border-[var(--accent-ring)] bg-[var(--panel)] px-3 py-2 text-[12px] text-[var(--body-ink)]">
                  正在确认云转写恢复… 收到本机云端就绪回执前不会上传音频；若连接失败将自动保持仅本机保护。
                </div>
              )}

              {effectiveState === 'local_only' && (
                <div className="rounded-[10px] border border-[var(--success-line)] bg-[var(--success-bg)] px-3 py-2 text-[12px] text-[var(--body-ink)]">
                  <div className="flex items-start gap-2">
                    <Lock className="w-3.5 h-3.5 text-[var(--success)] shrink-0 mt-0.5" />
                    <span>
                      已确认停发并清理未发送缓冲（此前已发出的内容无法收回）。
                      {postMinutes ? '会中仅本机的发言不会补发给实时服务。会后仍会用全部转写生成纪要，可在文字模型设置中关闭。' : restrictedCount > 0
                        ? `本场已隔离 ${restrictedCount} 段仅本机受限发言，恢复外发后绝不补发。`
                        : '仅本机期间产生的新发言将自动隔离，恢复外发后绝不补发。'}
                    </span>
                  </div>
                </div>
              )}

              {effectiveState === 'normal' && backendStatus?.has_resumed_from_local_only && (
                <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-[12px] text-[var(--body-ink)] space-y-1">
                  <div>
                    {backendStatus.last_restored_outbound_summary ||
                      '已按确认通道恢复外部处理，仅本机受限片段保持隔离。'}
                  </div>
                  <div className="text-[11.5px] text-[var(--muted)] tabular">
                    本次恢复后可发送新发言：文字通道 {textSendableCount} 段 · 云音频 {cloudSendableCount} 段
                  </div>
                </div>
              )}
            </GlassCard>
          </div>
        )}
      </div>

      {/* Explicit channel-separated restore modal (unmounted completely when closed) */}
      {restoreOpen && effectiveState === 'local_only' && !ended && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="恢复本场对外处理"
          data-testid="local-only-restore-modal"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/35 backdrop-blur-xs p-4"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget && !restoreBusy) {
              setRestoreOpen(false)
            }
          }}
        >
          <div className="w-full max-w-[460px] rounded-[16px] border border-[var(--border)] bg-[var(--raised)] shadow-[0_24px_64px_rgba(15,23,42,0.28)] overflow-hidden">
            <div className="px-5 py-3.5 border-b border-[var(--line)] flex items-center justify-between gap-2">
              <h2 className="text-[15px] font-semibold text-[var(--text)]">
                恢复本场对外处理（分通道确认）
              </h2>
              <button
                ref={restoreCloseBtnRef}
                type="button"
                aria-label="关闭恢复确认"
                disabled={restoreBusy}
                onClick={() => setRestoreOpen(false)}
                className="mac-btn-ghost !h-8 !w-8 !px-0"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="p-5 space-y-3.5 text-[13px] text-[var(--body-ink)]">
              <p className="leading-relaxed">
                请逐通道确认要恢复的外部处理。默认仅勾选文字模型，音频默认保持在本机，绝不静默恢复云端音频上传。
              </p>

              <div className="space-y-2.5">
                <label className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3 flex items-start gap-2.5 cursor-pointer">
                  <input
                    type="checkbox"
                    className="mac-checkbox mt-0.5"
                    checked={restoreText}
                    disabled={restoreBusy}
                    onChange={(e) => {
                      setRestoreText(e.target.checked)
                      setRestoreError('')
                    }}
                  />
                  <span className="min-w-0 flex-1 space-y-0.5">
                    <span className="block font-medium text-[var(--text)]">
                      恢复文字模型辅助（{modelRecipientName || '已选文字服务'}）
                    </span>
                    <span className="block text-[12px] text-[var(--muted)]">
                      {modelRecipientUrl ? `${modelRecipientUrl} · ` : ''}
                      仅作用于本次恢复之后的新发言
                    </span>
                  </span>
                </label>

                <label
                  className={`rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3 flex items-start gap-2.5 ${
                    cloudSpeechTargetReady ? 'cursor-pointer' : 'opacity-70 cursor-not-allowed'
                  }`}
                >
                  <input
                    type="checkbox"
                    className="mac-checkbox mt-0.5"
                    checked={restoreCloudAudio && cloudSpeechTargetReady}
                    disabled={restoreBusy || !cloudSpeechTargetReady}
                    onChange={(e) => {
                      if (!cloudSpeechTargetReady) return
                      const nextChecked = e.target.checked
                      setRestoreCloudAudio(nextChecked)
                      checkedCloudTargetFingerprintRef.current = nextChecked
                        ? cloudTargetFingerprint
                        : null
                      if (nextChecked) setCloudTargetChangedNotice('')
                      setRestoreError('')
                    }}
                  />
                  <span className="min-w-0 flex-1 space-y-1">
                    <span className="block font-medium text-[var(--text)]">
                      恢复云端音频转写（独立音频授权）
                    </span>
                    <span className="block text-[12px] text-[var(--muted)]">
                      {cloudSpeechTargetReady
                        ? '默认关闭：勾选后本场新采集音频将发送至以下已核对的云端转写服务；不勾选则音频继续留在本机'
                        : cloudSpeechUnavailableReason}
                    </span>
                    {cloudTargetChangedNotice && (
                      <span
                        role="status"
                        data-testid="restore-cloud-target-changed-notice"
                        className="mt-1 block rounded-[8px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-2.5 py-1.5 text-[12px] text-[var(--warning)]"
                      >
                        {cloudTargetChangedNotice}
                      </span>
                    )}
                    {cloudSpeechTargetReady && restoreCloudAudio && (
                      <span
                        data-testid="restore-cloud-speech-disclosure"
                        className="mt-1.5 block rounded-[10px] border border-[var(--border)] bg-[var(--surface)] px-2.5 py-2 text-[12px] text-[var(--body-ink)] space-y-1"
                      >
                        <span className="flex items-start justify-between gap-2">
                          <span className="text-[var(--muted)] shrink-0">采集音源</span>
                          <span className="font-medium text-[var(--text)] text-right">
                            {cloudSourcesLabel}
                          </span>
                        </span>
                        <span className="flex items-start justify-between gap-2">
                          <span className="text-[var(--muted)] shrink-0">云语音服务商</span>
                          <span className="font-medium text-[var(--text)] text-right">
                            {cloudProviderLabel}
                          </span>
                        </span>
                        <span className="flex items-start justify-between gap-2">
                          <span className="text-[var(--muted)] shrink-0">目标地址</span>
                          <span className="font-medium text-[var(--text)] text-right break-all">
                            {cloudDestination}
                          </span>
                        </span>
                      </span>
                    )}
                  </span>
                </label>
              </div>

              <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] px-3 py-2.5 text-[12px] text-[var(--muted)] leading-relaxed">
                {postMinutes ? '恢复仅影响会中新发言。会后纪要仍使用全部转写。' : restrictedCount > 0
                  ? `仅本机期间已隔离 ${restrictedCount} 段受限发言，恢复对外处理后绝不补发历史受限片段。`
                  : '仅本机期间记录的受限片段及切换前历史缓冲已隔离，恢复对外处理后绝不补发。'}
              </div>

              {restoreError && (
                <p role="alert" className="text-[12.5px] text-[var(--danger)]">
                  {restoreError}
                </p>
              )}
            </div>

            <div className="px-5 py-3.5 border-t border-[var(--line)] flex items-center justify-end gap-2">
              <button
                type="button"
                disabled={restoreBusy}
                onClick={() => setRestoreOpen(false)}
                className="mac-btn-secondary"
              >
                保持仅本机
              </button>
              <button
                type="button"
                disabled={restoreBusy}
                onClick={() => void handleConfirmRestore()}
                className="mac-btn-primary"
              >
                {restoreBusy ? '正在恢复…' : '确认按所选通道恢复'}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  )
})
