import React, { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import {
  ArrowRightLeft,
  FileAudio2,
  Mic,
  Pencil,
  ShieldAlert,
  ShieldCheck,
  SlidersHorizontal,
  Trash2,
  UploadCloud,
  X,
} from 'lucide-react'
import { GlassSlideToConfirm } from '../liquid-glass'
import {
  GlassDialog,
  GlassDialogContent,
  GlassDialogDescription,
  GlassDialogTitle,
} from '../liquid-glass/glass-dialog'
import type {
  AudioSourceKind,
  MeetingPermissions,
  ModelConsent,
  MeetingRecord,
  NativeState,
  ServiceSettingsResponse,
} from '../../lib/types'
import { computeSpeechUploadScope, type SpeechUploadScope } from '../../lib/speechConsent'
import {
  formatBytes,
  meetingDurationText,
  SPEECH_PROVIDER_LABELS,
  SPEECH_SOURCE_LABELS,
} from '../../lib/format'
import { postNative } from '../../lib/nativeBridge'
import { DIALOG_GLASS_OPTICS, useQuietDialogFocus } from '../../lib/glassOptics'

function SheetHeader({
  title,
  description,
  onClose,
}: {
  icon?: ReactNode
  tone?: 'accent' | 'danger' | 'warning'
  title: ReactNode
  description?: ReactNode
  onClose: () => void
}) {
  return (
    <div className="flex items-start justify-between gap-3">
      <div className="min-w-0">
        <GlassDialogTitle className="text-[16px] leading-[22px] font-semibold text-[var(--text)]">
          {title}
        </GlassDialogTitle>
        {description && (
          <GlassDialogDescription className="!mt-1 text-[13px] leading-[1.55] text-[var(--muted)] !opacity-100">
            {description}
          </GlassDialogDescription>
        )}
      </div>
      <button
        type="button"
        onClick={onClose}
        aria-label="关闭"
        className="w-8 h-8 rounded-full flex items-center justify-center text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)] transition-colors cursor-pointer shrink-0 outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
      >
        <X className="w-4 h-4" />
      </button>
    </div>
  )
}

function CloudUploadConsentBox({
  speechScope,
  checkboxId,
  checked,
  disabled,
  onChange,
  checkboxLabel,
}: {
  speechScope: SpeechUploadScope
  checkboxId?: string
  checked: boolean
  disabled?: boolean
  onChange: (checked: boolean) => void
  checkboxLabel: string
}) {
  const SOURCE_ORDER: Record<string, number> = { system: 0, microphone: 1, both: 2, file: 3 }
  const providerLabel = SPEECH_PROVIDER_LABELS[speechScope.provider] || speechScope.provider
  const sourceText = [...speechScope.sources]
    .sort((a, b) => (SOURCE_ORDER[a] ?? 99) - (SOURCE_ORDER[b] ?? 99) || a.localeCompare(b))
    .map((s) => SPEECH_SOURCE_LABELS[s] || s)
    .join('＋')

  return (
    <div className="rounded-[12px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-3 space-y-2.5">
      <div className="text-[12.5px] leading-[1.6] text-[var(--body-ink)]">
        {speechScope.destination ? (
          <>
            将把「<span className="font-medium text-[var(--text)]">{sourceText}</span>」上传至{' '}
            <span className="font-medium text-[var(--text)]">{providerLabel}</span> 进行
            {speechScope.kind === 'live' ? '实时转写' : '音频转写'}：
            <div className="mt-1.5 px-2.5 py-1.5 rounded-[8px] bg-black/[0.045] dark:bg-white/[0.06] font-mono text-[11px] leading-[1.5] text-[var(--muted)] [overflow-wrap:anywhere]">
              {speechScope.destination}
            </div>
          </>
        ) : (
          speechScope.summary
        )}
        {speechScope.hotwordDisclosure && (
          <div className="mt-1.5 space-y-1">
            <p className="text-[12px] text-[var(--body-ink)]">
              {speechScope.hotwordDisclosure}
            </p>
            {speechScope.hotwordDestination && (
              <div className="px-2.5 py-1.5 rounded-[8px] bg-black/[0.045] dark:bg-white/[0.06] font-mono text-[11px] leading-[1.5] text-[var(--muted)] [overflow-wrap:anywhere]">
                {speechScope.hotwordDestination}
              </div>
            )}
          </div>
        )}
      </div>
      <label className="flex items-center gap-2.5 text-[12.5px] font-medium text-[var(--text)] cursor-pointer select-none">
        <input
          id={checkboxId}
          type="checkbox"
          checked={checked}
          disabled={disabled}
          onChange={(e) => onChange(e.target.checked)}
          className="mac-checkbox"
        />
        <span>{checkboxLabel}</span>
      </label>
    </div>
  )
}

function ModelDestination({ recipient }: { recipient?: ModelConsent }) {
  return <p className="break-words text-xs text-[var(--muted)]">
    {recipient ? `文字接收方：${recipient.name} · ${recipient.base_url}` : '文字模型未启用或接收方尚未确认。'}
  </p>
}

function SearchDestination({ recipient }: { recipient?: ModelConsent }) {
  return <div className="space-y-1 text-xs text-[var(--muted)]">
    <p className="break-words">{recipient ? `公开检索词接收方：${recipient.name} · ${recipient.base_url}` : '搜索服务未启用或接收方尚未确认。'}</p>
    {recipient?.fetch_url && <>
      <p className="break-words">读取正文时，还将向 {recipient.name} 发送选中的网页 URL：{recipient.fetch_url}</p>
      <p>搜索和读取分别计费，读取可能按页计费。</p>
    </>}
  </div>
}

import {liveMinutes,type NewSpeakerMode} from '../meeting/speakerLiveConsent'

export function cloudSettingsMissing(settings: ServiceSettingsResponse | null, scope: SpeechUploadScope) {
  return scope.requiresConsent && (!settings?.speech || !Number.isSafeInteger(settings.revision) || !scope.destination)
}

function SpeechSettingsUnavailable() {
  return <p role="alert" className="text-[12.5px] text-[var(--danger)]">无法确认云端转写设置，请检查语音转写设置后重试。</p>
}

/* 1. Start Meeting Dialog */
function StartMeetingDialogInner({
  open,
  created = false,
  inputVersion = 0,
  effectiveTheme = 'light',
  onOpenChange,
  settings,
  recipient,
  searchRecipient,
  nativeAvailable,
  nativeState,
  defaultAudioSource,
  syntheticSpeaker=false,
  onCreate,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  settings: ServiceSettingsResponse | null
  recipient?: ModelConsent
  searchRecipient?: ModelConsent
  nativeAvailable: boolean
  nativeState?: NativeState | null
  defaultAudioSource: AudioSourceKind
  created?: boolean
  inputVersion?: number
  syntheticSpeaker?:boolean
  onCreate: (opts: {
    title: string
    dataScope: 'real' | 'synthetic'
    speakerMode?:NewSpeakerMode
    audioSource: AudioSourceKind
    modelRecipient?: string
    searchRecipient?: string
    allowSearch: boolean
    allowResearch: boolean
    speechScope: SpeechUploadScope | null
  }) => Promise<void>
}) {
  const [title, setTitle] = useState('')
  const [scope, setScope] = useState<'real' | 'synthetic'>('real')
  const [speakerMode,setSpeakerMode]=useState<NewSpeakerMode>('off')
  const [audioSource, setAudioSource] = useState<AudioSourceKind>(defaultAudioSource)
  const [approved, setApproved] = useState<string>()
  const [exampleResearch, setExampleResearch] = useState(true)
  const [approvedSearch, setApprovedSearch] = useState<string>()
  const allowSearch = scope === 'synthetic' ? exampleResearch :
    Boolean(approvedSearch && approvedSearch === searchRecipient?.recipient_id)
  const allowResearch = scope === 'synthetic' ? exampleResearch : Boolean(approved && approved === recipient?.recipient_id)
  const [uploadAgreed, setUploadAgreed] = useState(false)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const focusRef = useQuietDialogFocus(open)

  const sources = audioSource === 'both' ? ['system', 'microphone'] : [audioSource]
  const speechScope = computeSpeechUploadScope(settings, 'live', sources,
    settings?.speech?.live_provider || nativeState?.speechLiveProvider)
  const needsConsent = scope === 'real' && speechScope.requiresConsent
  const unavailable = scope === 'real' && cloudSettingsMissing(settings, speechScope)

  // Reset each consent draft before its controls become interactive. A passive
  // reset can run after the first click and undo a grant or a revocation.
  useLayoutEffect(() => {
    if (open) {
      const now = new Date()
      const pad = (n: number) => String(n).padStart(2, '0')
      setTitle(
        `会议 ${pad(now.getMonth() + 1)}/${pad(now.getDate())} ${pad(now.getHours())}:${pad(now.getMinutes())}`,
      )
      setScope('real');setSpeakerMode('off')
      setApproved(undefined)
      setApprovedSearch(undefined)
      setExampleResearch(true)
      setUploadAgreed(false)
      setError('')
    }
  }, [open])

  useLayoutEffect(() => {
    setAudioSource(defaultAudioSource)
  }, [defaultAudioSource])

  useLayoutEffect(() => {
    setApproved(undefined)
    setApprovedSearch(undefined)
  }, [recipient?.recipient_id])

  useLayoutEffect(() => {
    setApprovedSearch(undefined)
  }, [searchRecipient?.recipient_id])

  // Clear consent whenever speech destination or source changes
  useLayoutEffect(() => {
    setUploadAgreed(false)
  }, [speechScope.signature, speechScope.revision, inputVersion, scope])

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!title.trim() || busy || unavailable) return
    if (Array.from(title.trim()).length > 120 || /[\u0000-\u001f\u007f]/.test(title.trim())) {
      setError('会议名称需为 1～120 个字符，不能包含换行或控制字符。')
      return
    }
    if (needsConsent && !uploadAgreed) {
      setError('请先勾选同意上传选定音源进行云端实时转写。')
      return
    }
    setBusy(true)
    setError('')
    try {
      await onCreate({
        title: title.trim(),
        dataScope: scope,
        ...(syntheticSpeaker && scope==='synthetic' && speakerMode!=='off'?{speakerMode}:{}),
        audioSource,
        allowResearch,
        modelRecipient: scope === 'real' && allowResearch ? approved : undefined,
        searchRecipient: scope === 'real' && allowResearch && allowSearch ? approvedSearch : undefined,
        allowSearch: allowResearch && allowSearch,
        speechScope: needsConsent ? speechScope : null,
      })
      onOpenChange(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建会议失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[472px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <form id="meeting-form" onSubmit={handleSubmit} className="flex flex-col gap-4">
            <SheetHeader
              icon={<Mic className="w-5 h-5" strokeWidth={1.75} />}
              title={created ? '会议已创建' : '开始一场会议'}
              description={created
                ? scope === 'synthetic' ? '可重试进入示例会议，无需再次授权。' : '可继续收听，取消后仍可从会议列表进入。'
                : '自动收音转写，同步识别待查证问题'}
              onClose={() => onOpenChange(false)}
            />

            <fieldset disabled={busy} className="min-w-0 space-y-3.5 text-[13px]">
              <div className="space-y-1.5">
                <label htmlFor="meeting-title" className="block text-[12.5px] font-medium text-[var(--body-ink)]">
                  会议名称
                </label>
                <input
                  id="meeting-title"
                  required
                  maxLength={120}
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  className="mac-field"
                />
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1.5">
                  <label htmlFor="meeting-scope" className="block text-[12.5px] font-medium text-[var(--body-ink)]">
                    会议类型
                  </label>
                  <select
                    id="meeting-scope"
                    disabled={created}
                    value={scope}
                    onChange={(e) => { setApproved(undefined); setApprovedSearch(undefined); setSpeakerMode('off');setScope(e.target.value as 'real' | 'synthetic') }}
                    className="mac-select w-full"
                  >
                    <option value="real">正式会议</option>
                    <option value="synthetic">示例体验 · 无需录音</option>
                  </select>
                </div>
                {scope === 'real' && (
                  <div className="space-y-1.5">
                    <label
                      htmlFor="meeting-audio-source"
                      className="block text-[12.5px] font-medium text-[var(--body-ink)]"
                    >
                      收听音源
                    </label>
                    <select
                      id="meeting-audio-source"
                      value={audioSource}
                      onChange={(e) => setAudioSource(e.target.value as AudioSourceKind)}
                      className="mac-select w-full"
                    >
                      <option value="system">电脑声音</option>
                      <option value="microphone">麦克风</option>
                      <option value="both">电脑声音＋麦克风</option>
                    </select>
                  </div>
                )}
              </div>

              {syntheticSpeaker&&nativeAvailable&&scope==='synthetic'&&<fieldset disabled={created} className="rounded-lg border border-[var(--line)] p-3 space-y-2"><legend>本场发言人 · 隔离合成体验</legend>
                <label>声音用途 <select className="mac-select" value={speakerMode} onChange={e=>setSpeakerMode(e.target.value as NewSpeakerMode)}>
                  <option value="off">关闭，不读声音库</option><option value="groups">仅本场匿名分组</option><option value="live">本场分组，并允许实时比对</option>
                </select></label>
                <p className="text-xs text-[var(--muted)]">{speakerMode==='live'?'仅同意未来 '+liveMinutes+' 分钟内，在本场对内置数字输入比对另行授权给本场的样本。建议须人工确认，不授权会后归档比对。':speakerMode==='groups'?'只分组，不查声音库，不自动认人。':'不会创建本场发言人授权。'} 不使用真实麦克风。</p>
              </fieldset>}
              {scope === 'real' &&
                (unavailable ? <SpeechSettingsUnavailable /> : speechScope.requiresConsent ? (
                  <CloudUploadConsentBox
                    speechScope={speechScope}
                    checkboxId="meeting-upload-agree"
                    checked={uploadAgreed}
                    disabled={busy}
                    onChange={setUploadAgreed}
                    checkboxLabel="同意上传上述音源进行实时转写"
                  />
                ) : (
                  <div className="rounded-[12px] border border-[var(--border)] bg-[var(--panel)] px-3.5 py-2.5 flex items-center gap-2.5 text-[13px] text-[var(--body-ink)]">
                    <ShieldCheck className="w-4 h-4 text-[var(--success)] shrink-0" strokeWidth={1.75} />
                    <span>
                      {speechScope.provider === 'qwen_local'
                        ? nativeAvailable &&
                          nativeState?.qwenModel?.status &&
                          nativeState.qwenModel.status !== 'installed'
                          ? '实时转写已选 Qwen3-ASR，创建会议后可前往设置下载或导入模型。'
                          : '当前使用 Qwen3-ASR，音频全程在本机离线处理，不上传外部服务。'
                        : nativeAvailable && nativeState?.modelState === 'downloadable'
                          ? '实时转写需要 Apple 中文识别模型，创建会议后可前往设置安装。'
                          : '当前使用 Apple 中文识别，音频仅在本机处理，不上传外部服务。'}
                    </span>
                  </div>
                ))}

              <label className="flex items-center gap-2.5 text-[12.5px] text-[var(--body-ink)] cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={allowResearch}
                  disabled={created || (scope === 'real' && !recipient)}
                  onChange={(e) => {
                    if (scope === 'synthetic') setExampleResearch(e.target.checked)
                    else {
                      setApproved(e.target.checked ? recipient?.recipient_id : undefined)
                      if (!e.target.checked) setApprovedSearch(undefined)
                    }
                  }}
                  className="mac-checkbox"
                />
                <span>允许本场转写发送到文字模型，查证并会后自动生成纪要</span>
              </label>
              {scope === 'real' && <>
                <ModelDestination recipient={recipient} />
                <label className="flex items-center gap-2.5 text-[12.5px] text-[var(--body-ink)] cursor-pointer">
                  <input type="checkbox" className="mac-checkbox" checked={allowResearch && allowSearch}
                    disabled={created || !allowResearch || !searchRecipient}
                    onChange={(e) => setApprovedSearch(e.target.checked ? searchRecipient?.recipient_id : undefined)} />
                  <span>允许向搜索服务发送公开检索词并自动查证</span>
                </label>
                <SearchDestination recipient={searchRecipient} />
              </>}

              {error && (
                <p role="alert" className="text-[12.5px] text-[var(--danger)]">
                  {error}
                </p>
              )}
            </fieldset>

            <div className="flex items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy || !title.trim() || unavailable || (needsConsent && !uploadAgreed)}
                className="mac-btn-primary !px-4"
              >
                {busy ? (created ? '准备中…' : '创建中…') : scope === 'real' && nativeAvailable
                  ? (created ? '开始收听' : '创建并开始收听') : (created ? '进入会议' : '创建会议')}
              </button>
            </div>
          </form>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

/* 2. Import Audio Dialog (supports both fresh import & in-place retranscription) */
export function StartMeetingDialog(props: React.ComponentProps<typeof StartMeetingDialogInner>) {
  return props.open ? <StartMeetingDialogInner {...props} /> : null
}

function ImportAudioDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  settings,
  recipient,
  searchRecipient,
  initialPermissions,
  nativeAvailable,
  nativeState,
  selectionRequestId,
  inputVersion = 0,
  expectedAudioDigest,
  retranscribeMeetingId,
  retranscribeMeetingTitle,
  onImport,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  settings: ServiceSettingsResponse | null
  recipient?: ModelConsent
  searchRecipient?: ModelConsent
  initialPermissions?: MeetingPermissions | null
  nativeAvailable: boolean
  nativeState: NativeState | null
  selectionRequestId?: string
  inputVersion?: number
  expectedAudioDigest?: string
  retranscribeMeetingId?: string | null
  retranscribeMeetingTitle?: string
  onImport: (opts: {
    title: string
    fileId: string
    audioDigest: string
    modelRecipient?: string
    searchRecipient?: string
    allowModel: boolean
    allowSearch: boolean
    speechScope: SpeechUploadScope | null
    retranscribeMeetingId?: string | null
  }) => Promise<void>
}) {
  const isRetranscribe = Boolean(retranscribeMeetingId)
  const priorApproved =
    !isRetranscribe &&
    initialPermissions?.model &&
    !initialPermissions.model_recipient_changed &&
    recipient?.recipient_id &&
    initialPermissions.model_recipient === recipient.recipient_id
      ? recipient.recipient_id
      : undefined
  const priorApprovedSearch =
    priorApproved &&
    initialPermissions?.search &&
    searchRecipient?.recipient_id &&
    initialPermissions.search_recipient === searchRecipient.recipient_id
      ? searchRecipient.recipient_id
      : undefined
  const [title, setTitle] = useState('')
  const [approved, setApproved] = useState<string | undefined>(priorApproved)
  const allowModel = Boolean(approved && approved === recipient?.recipient_id)
  const [approvedSearch, setApprovedSearch] = useState<string | undefined>(priorApprovedSearch)
  const allowSearch = Boolean(approvedSearch && approvedSearch === searchRecipient?.recipient_id)
  const [approvedUpload, setApprovedUpload] = useState<string>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const audioFile = nativeState?.audioFile ?? null
  const titleEdited = useRef(false)
  const activeFileProvider = settings?.speech?.file_provider || nativeState?.speechFileProvider || 'apple_local'
  const appleFileInstalled =
    (nativeState?.fileModelState || nativeState?.modelState) === 'installed' || !nativeState
  const qwenStatus = nativeState?.qwenModel?.status || 'unknown'
  const qwenInstalled = qwenStatus === 'installed'
  const qwenUnsupported =
    qwenStatus === 'unsupported' || nativeState?.qwenModel?.supportedArchitecture === false
  const qwenMutating =
    qwenStatus === 'downloading' ||
    qwenStatus === 'verifying' ||
    Boolean(nativeState?.qwenModel?.verifyingProbe)
  const replacementProvider =
    activeFileProvider === 'apple_local' && appleFileInstalled
      ? 'apple_local'
      : activeFileProvider === 'qwen_local' && qwenInstalled
        ? 'qwen_local'
        : qwenInstalled
          ? 'qwen_local'
          : 'apple_local'
  const chosenProvider = isRetranscribe ? replacementProvider : activeFileProvider
  const speechScope = computeSpeechUploadScope(
    settings,
    'file',
    ['file'],
    chosenProvider,
  )
  const unavailable = cloudSettingsMissing(settings, speechScope)
  const chosenReady =
    !unavailable &&
    (isRetranscribe || nativeState?.canImport !== false) &&
    !['starting', 'listening', 'importing', 'stopping'].includes(nativeState?.captureState ?? '') &&
    !qwenMutating &&
    (isRetranscribe
      ? appleFileInstalled || qwenInstalled
      : chosenProvider === 'apple_local'
        ? appleFileInstalled
        : chosenProvider === 'qwen_local'
          ? qwenInstalled
          : nativeState?.canImport !== false)
  const differentRecording = Boolean(expectedAudioDigest && audioFile && expectedAudioDigest !== audioFile.digest)
  const focusRef = useQuietDialogFocus(open)

  useLayoutEffect(() => {
    if (!open) {
      titleEdited.current = false
      setTitle('')
    } else if (retranscribeMeetingTitle && !titleEdited.current) {
      setTitle(retranscribeMeetingTitle)
    } else if (audioFile?.name && !titleEdited.current) {
      setTitle(audioFile.name.replace(/\.[^.]+$/, ''))
    }
  }, [open, audioFile?.id, retranscribeMeetingTitle])

  const uploadKey = JSON.stringify([audioFile?.id, audioFile?.digest, speechScope.signature, speechScope.revision, inputVersion])
  const uploadAgreed = approvedUpload === uploadKey
  useLayoutEffect(() => {
    setApprovedUpload(undefined)
  }, [uploadKey])

  useLayoutEffect(() => {
    setApproved(priorApproved)
    setApprovedSearch(priorApprovedSearch)
  }, [open, priorApproved, recipient?.recipient_id, retranscribeMeetingId])

  // Replacing the file clears new grants, but never restores a meeting
  // permission that the user explicitly unchecked in this draft.
  useLayoutEffect(() => {
    if (!priorApproved) setApproved(undefined)
    if (!priorApprovedSearch) setApprovedSearch(undefined)
  }, [audioFile?.id, audioFile?.digest, priorApproved, priorApprovedSearch])

  useLayoutEffect(() => {
    setApprovedSearch(priorApprovedSearch)
  }, [priorApprovedSearch, searchRecipient?.recipient_id])

  useLayoutEffect(() => {
    if (!open) {
      setError('')
      setApprovedUpload(undefined)
    }
  }, [open])

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!audioFile || busy || !chosenReady || !nativeAvailable || differentRecording) return
    if (!isRetranscribe && (!title.trim() || Array.from(title.trim()).length > 120 || /[\u0000-\u001f\u007f]/.test(title.trim()))) {
      setError('会议名称需为 1～120 个字符，不能包含换行或控制字符。')
      return
    }
    if (speechScope.requiresConsent && !uploadAgreed) {
      setError('请先勾选同意上传选定音频文件进行云端转写。')
      return
    }
    setBusy(true)
    setError('')
    try {
      await onImport({
        title: title.trim() || retranscribeMeetingTitle || audioFile.name,
        fileId: audioFile.id,
        audioDigest: audioFile.digest,
        modelRecipient: allowModel ? approved : undefined,
        searchRecipient: allowModel && allowSearch ? approvedSearch : undefined,
        allowModel,
        allowSearch: allowModel && allowSearch,
        speechScope: speechScope.requiresConsent ? speechScope : null,
        retranscribeMeetingId: retranscribeMeetingId ?? null,
      })
      onOpenChange(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : '导入失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[472px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <form id="import-form" onSubmit={handleSubmit} className="flex flex-col gap-4">
            <SheetHeader
              icon={<FileAudio2 className="w-5 h-5" strokeWidth={1.75} />}
              title={isRetranscribe ? '重新转写本场录音' : '导入会议音频'}
              description={
                isRetranscribe
                  ? '使用选定原录音重新生成本场转写，原录音文件保持不变'
                  : '将本地录音转写为文字并保存到会议'
              }
              onClose={() => onOpenChange(false)}
            />

            <div className="space-y-3.5 text-[13px]">
              <div className="rounded-[12px] border border-[var(--border)] bg-[var(--panel)] px-3.5 py-3 flex items-center justify-between gap-3">
                <div className="min-w-0">
                  <div className="text-[13.5px] font-medium text-[var(--text)] truncate">
                    {audioFile ? audioFile.name : '尚未选择音频'}
                  </div>
                  <div className="text-[12px] text-[var(--muted)] tabular mt-0.5 truncate">
                    {audioFile
                      ? `${meetingDurationText(Math.round(audioFile.durationMS / 1000))} · ${formatBytes(audioFile.bytes)}`
                      : '支持 WAV、M4A、MP3、AIFF、CAF、FLAC'}
                  </div>
                </div>
                <button
                  type="button"
                  disabled={!nativeAvailable || busy}
                  onClick={() => postNative({ action: 'chooseAudioFile', requestId: selectionRequestId })}
                  className="mac-btn-secondary shrink-0 !h-8 !px-3 !text-[12.5px]"
                >
                  {audioFile ? '更换音频' : '选择音频'}
                </button>
              </div>

              {differentRecording && (
                <p role="alert" className="text-[12.5px] text-[var(--danger)]">所选录音与本场原音频不同，请重新选择。</p>
              )}
              {nativeState?.audioFileError && (
                <p className="text-[12.5px] text-[var(--danger)]">{nativeState.audioFileError}</p>
              )}

              <div className="space-y-1.5">
                <label htmlFor="import-title" className="block text-[12.5px] font-medium text-[var(--body-ink)]">
                  会议名称
                </label>
                <input
                  id="import-title"
                  disabled={busy}
                  readOnly={isRetranscribe}
                  required
                  maxLength={120}
                  value={title}
                  onChange={(e) => {
                    titleEdited.current = true
                    setTitle(e.target.value)
                  }}
                  placeholder="默认使用音频文件名"
                  className="mac-field"
                />
              </div>

              {unavailable ? <SpeechSettingsUnavailable /> : speechScope.requiresConsent ? (
                <CloudUploadConsentBox
                  speechScope={speechScope}
                  checked={uploadAgreed}
                  disabled={busy}
                  onChange={(checked) => setApprovedUpload(checked ? uploadKey : undefined)}
                  checkboxLabel="同意上传选定文件进行转写"
                />
              ) : (
                <div className="rounded-[12px] border border-[var(--border)] bg-[var(--panel)] px-3.5 py-2.5 flex items-center gap-2.5 text-[13px] text-[var(--body-ink)]">
                  <ShieldCheck className="w-4 h-4 text-[var(--success)] shrink-0" strokeWidth={1.75} />
                  <span>
                    {chosenProvider === 'qwen_local'
                      ? qwenUnsupported
                        ? '当前设备非 Apple Silicon，暂不支持 Qwen3-ASR 本机推理，请在设置中改选其他服务。'
                        : qwenMutating
                          ? 'Qwen3-ASR 模型正在下载或校验，完成后即可导入。'
                          : !qwenInstalled
                            ? '请先在语音转写设置中下载或导入 Qwen3-ASR 模型。'
                            : '使用 Qwen3-ASR 在本机离线处理音频，支持不超过 2 GB、6 小时的录音。'
                      : '使用 Apple 中文识别在本机处理音频，支持不超过 2 GB、6 小时的录音。'}
                  </span>
                </div>
              )}

              {!isRetranscribe && <div className="space-y-2.5 pt-0.5 text-[12.5px] text-[var(--body-ink)]">
                <label className="flex items-center gap-2.5 cursor-pointer select-none">
                  <input
                    type="checkbox"
                    checked={allowModel}
                    disabled={busy || !recipient}
                    onChange={(e) => {
                      setApproved(e.target.checked ? recipient?.recipient_id : undefined)
                      if (!e.target.checked) setApprovedSearch(undefined)
                    }}
                    className="mac-checkbox"
                  />
                  <span>允许本场转写发送到文字模型，识别待查证问题并自动生成纪要</span>
                </label>
                <label className="flex items-center gap-2.5 cursor-pointer select-none">
                  <input
                    type="checkbox"
                    disabled={busy || !allowModel || !searchRecipient}
                    checked={allowModel && allowSearch}
                    onChange={(e) => setApprovedSearch(e.target.checked ? searchRecipient?.recipient_id : undefined)}
                    className="mac-checkbox"
                  />
                  <span>允许自动检索公开资料并生成参考回答</span>
                </label>
                <ModelDestination recipient={recipient} />
                <SearchDestination recipient={searchRecipient} />
              </div>}

              {busy && !isRetranscribe && (
                <p role="status" className="text-[12.5px] text-[var(--muted)]">
                  正在保存导入设置。现在取消不会启动转写，已创建的会议会保留。
                </p>
              )}
              {error && (
                <p role="alert" className="text-[12.5px] text-[var(--danger)]">
                  {error}
                </p>
              )}
            </div>

            <div className="flex items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={
                  busy ||
                  !audioFile ||
                  (!isRetranscribe && !title.trim()) ||
                  !nativeAvailable ||
                  !chosenReady ||
                  differentRecording ||
                  (speechScope.requiresConsent && !uploadAgreed)
                }
                className="mac-btn-primary !px-4"
              >
                {busy ? '正在启动…' : isRetranscribe ? '开始重新转写' : '导入并转写'}
              </button>
            </div>
          </form>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

/* 3. Speech Consent Dialog */
export function ImportAudioDialog(props: React.ComponentProps<typeof ImportAudioDialogInner>) {
  return props.open ? <ImportAudioDialogInner {...props} /> : null
}

function SpeechConsentDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  scope,
  onConfirm,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  scope: SpeechUploadScope | null
  onConfirm: () => Promise<void>
}) {
  const [agreed, setAgreed] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const focusRef = useQuietDialogFocus(open)
  const isFileScope = scope?.kind === 'file'

  useLayoutEffect(() => {
    if (open) {
      setAgreed(false)
      setError('')
    }
  }, [open, scope?.signature, scope?.revision])

  const handleConfirm = async () => {
    if (!agreed || busy) return
    setBusy(true)
    setError('')
    try {
      await onConfirm()
      onOpenChange(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : '授权失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[440px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <div className="flex flex-col gap-4">
            <SheetHeader
              icon={<UploadCloud className="w-5 h-5" strokeWidth={1.75} />}
              tone="warning"
              title={isFileScope ? '允许上传音频继续转写？' : '允许本场上传音频？'}
              description={
                isFileScope
                  ? '本次将沿用原任务的云端服务继续转写，不会更改当前偏好。'
                  : '当前已启用云端实时语音转写，勾选确认后开始上传收听音频'
              }
              onClose={() => onOpenChange(false)}
            />

            {scope && (
              <CloudUploadConsentBox
                speechScope={scope}
                checkboxId="speech-consent-dialog-agree"
                checked={agreed}
                disabled={busy}
                onChange={setAgreed}
                checkboxLabel={
                  isFileScope ? '同意上传选定文件进行转写' : '同意上传上述音源进行实时转写'
                }
              />
            )}

            {error && <p className="text-[12.5px] text-[var(--danger)]">{error}</p>}

            <div className="flex items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                取消
              </button>
              <button
                type="button"
                disabled={busy || !agreed}
                onClick={() => void handleConfirm()}
                className="mac-btn-primary !px-4"
              >
                {busy ? '提交中…' : isFileScope ? '允许并继续转写' : '允许并开始收听'}
              </button>
            </div>
          </div>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

/* 4. Permissions Dialog */
export function SpeechConsentDialog(props: React.ComponentProps<typeof SpeechConsentDialogInner>) {
  return props.open ? <SpeechConsentDialogInner {...props} /> : null
}

function PermissionsDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  initial,
  recipient,
  searchRecipient,
  synthetic = false,
  onSave,
}: {
  recipient?: ModelConsent
  searchRecipient?: ModelConsent
  synthetic?: boolean
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  initial: MeetingPermissions
  onSave: (perms: MeetingPermissions) => Promise<void>
}) {
  const token = synthetic ? 'synthetic' : recipient?.recipient_id
  const prior = initial.model && !initial.model_recipient_changed && (synthetic || (token && initial.model_recipient === token)) ? token : undefined
  const [approved, setApproved] = useState(prior)
  const model = Boolean(approved && approved === token)
  const searchToken = synthetic ? 'synthetic' : searchRecipient?.recipient_id
  const priorSearch = prior && initial.search && (synthetic || (searchToken && initial.search_recipient === searchToken)) ? searchToken : undefined
  const [approvedSearch, setApprovedSearch] = useState(priorSearch)
  const search = Boolean(approvedSearch && approvedSearch === searchToken)
  const [autoSearch, setAutoSearch] = useState(Boolean(priorSearch && initial.auto_search))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const focusRef = useQuietDialogFocus(open)

  useLayoutEffect(() => {
    if (open) {
      setApproved(prior)
      setApprovedSearch(priorSearch)
      setAutoSearch(Boolean(priorSearch && initial.auto_search))
      setError('')
    }
  }, [open, token, prior, searchToken, priorSearch, initial.auto_search])

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setError('')
    try {
      await onSave({ model, model_recipient: model && !synthetic ? approved : undefined,
        search: model && search, search_recipient: model && search && !synthetic ? approvedSearch : undefined,
        auto_search: model && search && autoSearch })
      onOpenChange(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存授权失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[448px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <form id="permissions-form" onSubmit={handleSubmit} className="flex flex-col gap-4">
            <SheetHeader
              icon={<SlidersHorizontal className="w-5 h-5" strokeWidth={1.75} />}
              title="本场联网查证授权"
              description="文字模型用于识别问题、查证和会后自动生成纪要。已停止的纪要需手动重试。"
              onClose={() => onOpenChange(false)}
            />

            <div className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3.5 space-y-3 text-[13px] text-[var(--body-ink)]">
              <label className="flex items-center gap-2.5 cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={model}
                  disabled={!token}
                  onChange={(e) => {
                    setApproved(e.target.checked ? token : undefined)
                    if (!e.target.checked) { setApprovedSearch(undefined); setAutoSearch(false) }
                  }}
                  className="mac-checkbox"
                />
                <span>允许转写发送到文字模型</span>
              </label>
              {!synthetic && <ModelDestination recipient={recipient} />}
              {initial.model_recipient_changed && <p className="text-xs text-[var(--warning)]">原授权不适用于当前接收方，请核对后重新勾选。</p>}
              <label className="flex items-center gap-2.5 cursor-pointer select-none">
                <input
                  type="checkbox"
                  disabled={!model || !searchToken}
                  checked={model && search}
                  onChange={(e) => { setApprovedSearch(e.target.checked ? searchToken : undefined); if (!e.target.checked) setAutoSearch(false) }}
                  className="mac-checkbox"
                />
                <span>允许使用搜索服务</span>
              </label>
              {!synthetic && <SearchDestination recipient={searchRecipient} />}
              {initial.search_recipient_changed && <p className="text-xs text-[var(--warning)]">旧搜索授权不适用于当前接收方；可保留文字模型授权，搜索需重新勾选。</p>}
              <label className="flex items-center gap-2.5 cursor-pointer select-none">
                <input
                  type="checkbox"
                  disabled={!model || !search}
                  checked={model && search && autoSearch}
                  onChange={(e) => setAutoSearch(e.target.checked)}
                  className="mac-checkbox"
                />
                <span>允许自动生成公开检索词并开始查证</span>
              </label>
            </div>

            {error && <p className="text-[12.5px] text-[var(--danger)]">{error}</p>}

            <div className="flex items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                取消
              </button>
              <button type="submit" disabled={busy} className="mac-btn-primary !px-4">
                {busy ? '保存中…' : '保存授权'}
              </button>
            </div>
          </form>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

/* 5. End Meeting Dialog (with Liquid Glass Slide-to-Confirm) */
export function PermissionsDialog(props: React.ComponentProps<typeof PermissionsDialogInner>) {
  return props.open ? <PermissionsDialogInner {...props} /> : null
}

function EndMeetingDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  meetingTitle,
  onConfirmEnd,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  meetingTitle: string
  onConfirmEnd: () => Promise<void>
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const focusRef = useQuietDialogFocus(open)

  useEffect(() => {
    if (open) setError('')
  }, [open])

  const handleConfirm = async () => {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      await onConfirmEnd()
      onOpenChange(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : '结束会议失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.62 : 0.36}
        tint={0.93}
        blur={26}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[440px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <div className="flex flex-col gap-4">
            <SheetHeader
              icon={<ShieldAlert className="w-5 h-5" strokeWidth={1.75} />}
              tone="danger"
              title={`结束「${meetingTitle}」？`}
              description="将停止收听并封存会议文件；未完成的查证任务会暂停，会后仍可逐条重试或回看全部资料。"
              onClose={() => onOpenChange(false)}
            />

            <div className="vera-slide-end pt-1 space-y-2.5">
              <GlassSlideToConfirm
                size="sm"
                shimmer={false}
                fillClassName="bg-[#d93829] text-white"
                pendingLabel="正在封存会议…"
                successLabel="会议已结束"
                onConfirm={handleConfirm}
                className="w-full"
              >
                滑动结束本场会议
              </GlassSlideToConfirm>
              {error && <p className="text-[12.5px] text-[var(--danger)]">{error}</p>}
            </div>

            <div className="flex items-center justify-end pt-2.5 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                继续会议
              </button>
            </div>
          </div>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

/* 6. Switch Meeting Dialog */
export function EndMeetingDialog(props: React.ComponentProps<typeof EndMeetingDialogInner>) {
  return props.open ? <EndMeetingDialogInner {...props} /> : null
}

function SwitchMeetingDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  onConfirmSwitch,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  onConfirmSwitch: () => Promise<void>
}) {
  const [busy, setBusy] = useState(false)
  const focusRef = useQuietDialogFocus(open)

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[432px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <div className="flex flex-col gap-4">
            <SheetHeader
              icon={<ArrowRightLeft className="w-5 h-5" strokeWidth={1.75} />}
              title="切换到另一场会议？"
              description="这会暂停当前会议的收听，已有转写和查证任务会保留；返回当前会议后可以继续收听。"
              onClose={() => onOpenChange(false)}
            />
            <div className="flex items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                留在当前会议
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={async () => {
                  setBusy(true)
                  try {
                    await onConfirmSwitch()
                    onOpenChange(false)
                  } finally {
                    setBusy(false)
                  }
                }}
                className="mac-btn-primary !px-4"
              >
                {busy ? '切换中…' : '暂停并切换'}
              </button>
            </div>
          </div>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

/* 7. Rename Meeting Dialog */
export function SwitchMeetingDialog(props: React.ComponentProps<typeof SwitchMeetingDialogInner>) {
  return props.open ? <SwitchMeetingDialogInner {...props} /> : null
}

function RenameMeetingDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  meeting,
  onRename,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  meeting: MeetingRecord | null
  onRename: (meetingId: string, title: string) => Promise<void>
}) {
  const [title, setTitle] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const focusRef = useQuietDialogFocus(open)

  useEffect(() => {
    if (open && meeting) {
      setTitle(meeting.title)
      setError('')
    }
  }, [open, meeting?.id])

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!meeting || !title.trim() || busy) return
    setBusy(true)
    setError('')
    try {
      await onRename(meeting.id, title.trim())
      onOpenChange(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : '重命名失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[432px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <form id="rename-meeting-form" onSubmit={handleSubmit} className="flex flex-col gap-4">
            <SheetHeader
              icon={<Pencil className="w-5 h-5" strokeWidth={1.75} />}
              title="重命名会议"
              onClose={() => onOpenChange(false)}
            />
            <div className="space-y-1.5">
              <label htmlFor="rename-meeting-title" className="block text-[12.5px] font-medium text-[var(--body-ink)]">
                会议名称
              </label>
              <input
                id="rename-meeting-title"
                required
                maxLength={120}
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                className="mac-field"
              />
              {error && <p className="text-[12.5px] text-[var(--danger)]">{error}</p>}
            </div>
            <div className="flex items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                取消
              </button>
              <button type="submit" disabled={busy || !title.trim()} className="mac-btn-primary !px-4">
                保存名称
              </button>
            </div>
          </form>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

/* 8. Delete Meeting Dialog */
export function RenameMeetingDialog(props: React.ComponentProps<typeof RenameMeetingDialogInner>) {
  return props.open ? <RenameMeetingDialogInner {...props} /> : null
}

function DeleteMeetingDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  meeting,
  fetchDeletionPreview,
  onDelete,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  meeting: MeetingRecord | null
  fetchDeletionPreview: (meetingId: string) => Promise<{
    id?: string
    title?: string
    state?: string
    file_count?: number
    question_count?: number
    segment_count?: number
    audio_busy?: boolean
    directory?: string
  }>
  onDelete: (meetingId: string, confirmation: string) => Promise<void>
}) {
  const retry = meeting?.state === 'delete_failed'
  const deleting = meeting?.state === 'deleting'
  const retryDescription = '仅重试清理剩余本机文件，不会恢复会议内容、授权或查证任务；也不会撤回已投递的飞书请求。'
  const [confirmation, setConfirmation] = useState('')
  const [audioBusy, setAudioBusy] = useState(false)
  const [previewText, setPreviewText] = useState('正在确认删除范围…')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const focusRef = useQuietDialogFocus(open)

  useEffect(() => {
    if (!open || !meeting) return
    setConfirmation('')
    setAudioBusy(false)
    setPreviewText('正在确认删除范围…')
    setError('')
    let active = true
    void (async () => {
      try {
        const res = await fetchDeletionPreview(meeting.id)
        if (!active) return
        setConfirmation(res.state === 'deleting' ? '' : res.id || meeting.id)
        setAudioBusy(Boolean(res.audio_busy))
        if (res.state === 'delete_failed') {
          setPreviewText(retryDescription)
        } else if (res.state === 'deleting') {
          setPreviewText('会议正在删除，请稍后返回列表查看。')
        } else if (res.audio_busy) {
          setPreviewText('当前仍在录音或导入音频中，请先停止收听并等待音频保存完成后再删除。')
        } else {
          setPreviewText(
            `将删除 ${res.segment_count ?? 0} 条转写、${res.question_count ?? 0} 个查证问题与 ${res.file_count ?? 0} 份会议文件夹内文件。删除不会撤回已交付或在途的飞书请求。飞书设置中会保留不含正文和接收方的投递凭条，7 天后到期，也可提前清除。`,
          )
        }
      } catch (err) {
        if (active) setError(err instanceof Error ? err.message : '读取删除范围失败')
      }
    })()
    return () => { active = false }
  }, [open, meeting?.id])

  const handleConfirm = async () => {
    if (!meeting || !confirmation || audioBusy || busy || deleting) return
    setBusy(true)
    setError('')
    try {
      await onDelete(meeting.id, confirmation)
      onOpenChange(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除会议失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.6 : 0.36}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[456px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <div className="flex flex-col gap-4">
            <SheetHeader
              icon={<Trash2 className="w-5 h-5" strokeWidth={1.75} />}
              tone="danger"
              title={deleting ? '会议正在删除' : retry ? '重试删除会议？' : `删除「${meeting?.title}」？`}
              description={retry
                ? '上一次删除未完成，部分文件可能已删除，不可恢复。'
                : '会议专属文件夹内的全部本机录音、转写、纪要和查证资料会一起删除且不可恢复。'}
              onClose={() => onOpenChange(false)}
            />
            <div className="space-y-2 text-[12.5px] text-[var(--body-ink)]">
              <p
                role="status"
                className="rounded-[12px] bg-[var(--panel)] border border-[var(--line)] px-3.5 py-2.5 leading-relaxed"
              >
                {deleting ? '会议内容已停止访问。请稍后返回列表查看清理状态。' : retry ? retryDescription : previewText}
              </p>
              {error && <p className="text-[var(--danger)]">{error}</p>}
            </div>
            <div className="flex items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                取消
              </button>
              <button
                type="button"
                disabled={busy || !confirmation || audioBusy || deleting}
                onClick={() => void handleConfirm()}
                className="mac-btn-danger !px-4"
              >
                {busy ? '删除中…' : retry ? '删除剩余本机文件' : '删除会议及全部文件'}
              </button>
            </div>
          </div>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

export function DeleteMeetingDialog(props: React.ComponentProps<typeof DeleteMeetingDialogInner>) {
  return props.open ? <DeleteMeetingDialogInner {...props} /> : null
}
