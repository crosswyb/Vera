import React, { useEffect, useRef, useState } from 'react'
import { CheckCircle2, Download, FolderInput, Play, RefreshCw, Trash2, X } from 'lucide-react'
import type { NativeState, ServiceSettingsResponse } from '../../lib/types'
import { formatTime, SPEECH_PROVIDER_LABELS } from '../../lib/format'
import { postNative } from '../../lib/nativeBridge'

export interface AudioSettingsTabProps {
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }) => Promise<T>
  settings: ServiceSettingsResponse | null
  isOwner: boolean
  nativeAvailable: boolean
  nativeState: NativeState | null
  onSettingsUpdated: (s: ServiceSettingsResponse) => void
  onReload: () => Promise<void>
}

interface CloudDraft {
  base_url: string
  live_model: string
  file_model: string
  api_key: string
  clear_api_key: boolean
}

const DEFAULT_QWEN_TOTAL_BYTES = 2_467_856_503

const QWEN_STATUS_LABELS: Record<string, string> = {
  installed: '已就绪',
  downloading: '下载中',
  verifying: '校验中',
  not_installed: '待下载',
  error: '需重试',
  unsupported: '不支持',
  unknown: '待检查',
}

function formatGigabytes(bytes: number): string {
  return `${(Math.max(0, bytes) / 1e9).toFixed(2)} GB`
}

export function AudioSettingsTab({
  api,
  settings,
  isOwner,
  nativeAvailable,
  nativeState,
  onSettingsUpdated,
  onReload,
}: AudioSettingsTabProps) {
  const speech = settings?.speech
  const editable = Boolean(isOwner && settings?.editable && speech)

  const [liveProvider, setLiveProvider] = useState(speech?.live_provider || 'apple_local')
  const [fileProvider, setFileProvider] = useState(speech?.file_provider || 'apple_local')
  const [fallbackToApple, setFallbackToApple] = useState(speech?.fallback_to_apple ?? true)
  const [cloudProvider, setCloudProvider] = useState<'dashscope' | 'deepseek'>('dashscope')
  const [drafts, setDrafts] = useState<Record<string, CloudDraft>>({})
  const [testResults, setTestResults] = useState<
    Record<
      string,
      {
        status?: string
        text?: string
        error?: string
        duration_ms?: number
        tested_at?: number
        test_id?: string
      }
    >
  >({})
  const [activeTestId, setActiveTestId] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [resultMsg, setResultMsg] = useState('')
  const pollRef = useRef<number | null>(null)

  useEffect(() => {
    if (nativeAvailable) {
      postNative({ action: 'checkQwenModel' })
    }
  }, [nativeAvailable])

  useEffect(() => {
    if (!speech) return
    setLiveProvider(speech.live_provider || 'apple_local')
    setFileProvider(speech.file_provider || 'apple_local')
    setFallbackToApple(speech.fallback_to_apple ?? true)
    const nextDrafts: Record<string, CloudDraft> = {}
    for (const p of ['dashscope', 'deepseek']) {
      const saved = speech.providers?.[p]
      nextDrafts[p] = {
        base_url: saved?.base_url || '',
        live_model: saved?.live_model || '',
        file_model: saved?.file_model || '',
        api_key: '',
        clear_api_key: false,
      }
    }
    setDrafts(nextDrafts)
  }, [settings?.revision, speech?.live_provider, speech?.file_provider, speech?.fallback_to_apple])

  useEffect(() => {
    return () => {
      if (pollRef.current) window.clearTimeout(pollRef.current)
    }
  }, [])

  const currentDraft: CloudDraft = drafts[cloudProvider] || {
    base_url: '',
    live_model: '',
    file_model: '',
    api_key: '',
    clear_api_key: false,
  }

  const updateDraft = (patch: Partial<CloudDraft>) => {
    setDrafts((prev) => ({
      ...prev,
      [cloudProvider]: { ...currentDraft, ...patch },
    }))
  }

  const meetingBusy = Boolean(nativeState?.meetingId)
  const nativeReady = Boolean(nativeAvailable && (nativeState?.ready ?? true))

  // Apple model state
  const liveAppleModel = nativeState?.modelState || 'unknown'
  const fileAppleModel = nativeState?.fileModelState || liveAppleModel
  const appleInstalled = liveAppleModel === 'installed' && fileAppleModel === 'installed'
  const appleDownloading = liveAppleModel === 'downloading' || fileAppleModel === 'downloading'
  const appleInstallable =
    liveAppleModel === 'downloadable' ||
    fileAppleModel === 'downloadable' ||
    (!appleInstalled && !appleDownloading && liveAppleModel !== 'unsupported')

  const appleModelSummary =
    liveAppleModel === 'installed'
      ? '已安装本机中文模型，音频仅在本机处理。'
      : appleDownloading
        ? '正在下载中文识别模型…'
        : liveAppleModel === 'downloadable'
          ? '尚未安装本机中文模型，可点击右侧安装。'
          : liveAppleModel === 'unsupported'
            ? '当前系统版本不支持 Apple 中文识别。'
            : nativeAvailable
              ? '点击「检查模型」确认本机中文识别状态。'
              : '请在 Mac 桌面应用中检查与安装本机模型。'

  // Qwen3-ASR model state (PR #43 contract)
  const qwen = nativeState?.qwenModel ?? null
  const qwenStatus = qwen?.status || 'unknown'
  const qwenInstalled = qwenStatus === 'installed'
  const qwenBusy = qwenStatus === 'downloading' || qwenStatus === 'verifying'
  const qwenVerifyBusy = Boolean(qwen?.verifyingProbe)
  const qwenUnsupported = qwenStatus === 'unsupported' || qwen?.supportedArchitecture === false
  const totalBytes = Number(qwen?.totalBytes) || DEFAULT_QWEN_TOTAL_BYTES
  const doneBytes = Math.max(0, Number(qwen?.downloadedBytes) || 0)
  const progressPct = totalBytes > 0 ? Math.min(100, Math.round((doneBytes / totalBytes) * 100)) : 0
  const speedMB =
    Number(qwen?.speedBytesPerSec) > 0
      ? `${(Number(qwen?.speedBytesPerSec) / 1_048_576).toFixed(1)} MB/s`
      : ''
  const progressDetail = [
    `${formatGigabytes(doneBytes)} / ${formatGigabytes(totalBytes)} (${progressPct}%)`,
    speedMB,
    qwen?.activeSourceLabel || '',
  ]
    .filter(Boolean)
    .join(' · ')

  const qwenBadgeLabel = !nativeAvailable
    ? '需桌面端'
    : qwenVerifyBusy
      ? '自检中'
      : QWEN_STATUS_LABELS[qwenStatus] || '待检查'

  const qwenBadgeTone = qwenInstalled
    ? 'bg-[var(--success-bg)] text-[var(--success)] border-[var(--success-line)]'
    : qwenBusy || qwenVerifyBusy
      ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)] border-transparent'
      : qwenStatus === 'error'
        ? 'bg-[var(--danger-bg)] text-[var(--danger)] border-[var(--danger-line)]'
        : 'bg-[var(--panel)] text-[var(--muted)] border-[var(--line)]'

  let qwenDescription = '按需下载至本机，实时收听支持流式预览与句末声学精修。'
  if (!nativeAvailable) {
    qwenDescription = '请在 Mac 桌面应用中管理与使用 Qwen3-ASR 模型。'
  } else if (qwenUnsupported) {
    qwenDescription = '当前设备非 Apple Silicon (arm64)，暂不支持 MLX 本机推理。'
  } else if (qwenStatus === 'downloading') {
    qwenDescription = '正在下载模型权重，支持断点续传，可随时取消。'
  } else if (qwenStatus === 'verifying') {
    qwenDescription = '正在进行 SHA-256 完整性校验，核对权重文件…'
  } else if (qwenStatus === 'error') {
    qwenDescription = qwen?.errorMessage || '模型下载或校验未完成，可继续重试。'
  } else if (qwenInstalled) {
    qwenDescription = '模型已就绪。可在下方「默认转写方式」中选择用于实时会议或音频文件。'
  } else if (doneBytes > 0) {
    qwenDescription = `已缓存 ${formatGigabytes(doneBytes)} / ${formatGigabytes(totalBytes)}，点击继续下载即可断点续传。`
  } else if (qwen?.hasLocalCache) {
    qwenDescription = '检测到本机已有缓存快照，可直接一键导入或重新下载。'
  }

  const savedProv = speech?.providers?.[cloudProvider]
  const hasSavedKey = Boolean(savedProv?.api_key_configured)
  const hasEffectiveKey = Boolean(
    currentDraft.api_key.trim() || (hasSavedKey && !currentDraft.clear_api_key),
  )

  const getVerification = (provider: string, kind: 'live' | 'file') => {
    const key = `${provider}:${kind}`
    return testResults[key] || speech?.verification?.[provider]?.[kind]
  }

  const isOptionEnabled = (provider: string, kind: 'live' | 'file') => {
    if (provider === 'apple_local') return true
    if (provider === 'qwen_local') return qwenInstalled
    return getVerification(provider, kind)?.status === 'passed'
  }

  const choicesReady =
    isOptionEnabled(liveProvider, 'live') && isOptionEnabled(fileProvider, 'file')

  const hasCloudDraftEdits = (prov: 'dashscope' | 'deepseek', draft: CloudDraft) => {
    const saved = speech?.providers?.[prov]
    if (draft.api_key.trim() || draft.clear_api_key) return true
    if (prov === 'dashscope') {
      if (draft.base_url.trim() !== String(saved?.base_url || '').trim()) return true
      if (draft.live_model.trim() !== String(saved?.live_model || '').trim()) return true
      if (draft.file_model.trim() !== String(saved?.file_model || '').trim()) return true
    }
    return false
  }

  const runProbeTest = async (kind: 'live' | 'file') => {
    if (!settings || activeTestId) return
    setResultMsg('')
    try {
      const config =
        cloudProvider === 'dashscope'
          ? {
              base_url: currentDraft.base_url.trim(),
              live_model: currentDraft.live_model.trim(),
              file_model: currentDraft.file_model.trim(),
              api_key: currentDraft.api_key.trim(),
              clear_api_key: currentDraft.clear_api_key,
            }
          : {
              api_key: currentDraft.api_key.trim(),
              clear_api_key: currentDraft.clear_api_key,
            }
      const created = await api<{ test_id: string }>('/live/v2/settings/speech/tests', {
        method: 'POST',
        body: {
          provider: cloudProvider,
          kind,
          revision: settings.revision,
          config,
        },
      })
      setActiveTestId(created.test_id)
      const key = `${cloudProvider}:${kind}`
      setTestResults((prev) => ({
        ...prev,
        [key]: { status: 'running', test_id: created.test_id },
      }))
      postNative({ action: 'speechTest', testId: created.test_id })

      const poll = async () => {
        try {
          const status = await api<{
            status?: string
            text?: string
            error?: string
            duration_ms?: number
            tested_at?: number
          }>(`/live/v2/settings/speech/tests/${encodeURIComponent(created.test_id)}`)
          setTestResults((prev) => ({
            ...prev,
            [key]: { ...status, test_id: created.test_id },
          }))
          if (status.status === 'pending' || status.status === 'running') {
            pollRef.current = window.setTimeout(() => void poll(), 450)
          } else {
            setActiveTestId(null)
          }
        } catch (err) {
          setActiveTestId(null)
          setTestResults((prev) => ({
            ...prev,
            [key]: {
              status: 'failed',
              error: err instanceof Error ? err.message : '测试失败',
            },
          }))
        }
      }
      pollRef.current = window.setTimeout(() => void poll(), 450)
    } catch (err) {
      setResultMsg(err instanceof Error ? err.message : '启动语音测试失败')
    }
  }

  const cancelProbe = async () => {
    if (!activeTestId) return
    const id = activeTestId
    setActiveTestId(null)
    if (pollRef.current) window.clearTimeout(pollRef.current)
    postNative({ action: 'cancelSpeechTest', testId: id })
    try {
      await api(`/live/v2/settings/speech/tests/${encodeURIComponent(id)}`, {
        method: 'DELETE',
        body: {},
      })
    } catch {
      // ignore
    }
  }

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!settings || saving) return
    setSaving(true)
    setResultMsg('')
    try {
      const testIds: Record<string, string> = {}
      for (const kind of ['live', 'file'] as const) {
        const res = testResults[`${cloudProvider}:${kind}`]
        if (res?.test_id && res.status === 'passed') {
          testIds[kind] = res.test_id
        }
      }
      const hasCloudChanges =
        hasCloudDraftEdits(cloudProvider, currentDraft) || Object.keys(testIds).length > 0

      const config =
        cloudProvider === 'dashscope'
          ? {
              base_url: currentDraft.base_url.trim(),
              live_model: currentDraft.live_model.trim(),
              file_model: currentDraft.file_model.trim(),
              api_key: currentDraft.api_key.trim(),
              clear_api_key: currentDraft.clear_api_key,
            }
          : {
              api_key: currentDraft.api_key.trim(),
              clear_api_key: currentDraft.clear_api_key,
            }

      const body: Record<string, unknown> = {
        revision: settings.revision,
        live_provider: liveProvider,
        file_provider: fileProvider,
        fallback_to_apple: fallbackToApple,
        ...(hasCloudChanges
          ? {
              provider: cloudProvider,
              config,
              test_ids: testIds,
            }
          : {}),
      }

      const updated = await api<ServiceSettingsResponse>('/live/v2/settings/speech', {
        method: 'PUT',
        body,
      })
      onSettingsUpdated(updated)
      postNative({ action: 'refreshSpeechSettings' })
      setResultMsg('语音转写设置已保存并生效。')
    } catch (err) {
      setResultMsg(err instanceof Error ? err.message : '保存语音设置失败')
    } finally {
      setSaving(false)
    }
  }

  const probe = qwen?.probe ?? null

  return (
    <div className="space-y-5">
      {/* On-Device Speech Models (Apple + Qwen3-ASR) */}
      <section
        aria-labelledby="local-models-heading"
        className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] overflow-hidden"
      >
        <header className="px-5 pt-5 pb-3">
          <h2 id="local-models-heading" className="text-[15px] font-semibold text-[var(--text)]">
            本机语音模型
          </h2>
          <p className="text-[13px] text-[var(--muted)] mt-0.5">
            音频全程在本机离线处理，不上传云端，无需 API Key。
          </p>
        </header>

        <div className="mac-settings-list">
          {/* Row 1: Apple SpeechTranscriber */}
          <div className="px-5 py-4 flex flex-wrap items-start justify-between gap-4">
            <div className="space-y-1 min-w-0 flex-1">
              <div className="flex items-center gap-2 flex-wrap">
                <h3 className="text-[14px] font-medium text-[var(--text)]">Apple 中文识别</h3>
                <span className="text-[12px] text-[var(--muted)]">
                  系统内置流式识别 · 低延迟实时上屏
                </span>
              </div>
              <p id="settings-model-state" className="text-[13px] text-[var(--body-ink)]">
                {appleModelSummary}
              </p>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <button
                id="check-model"
                type="button"
                disabled={!nativeReady || meetingBusy}
                onClick={() => postNative({ action: 'checkModel' })}
                className="mac-btn-secondary"
              >
                <RefreshCw className="w-3.5 h-3.5" strokeWidth={1.7} />
                <span>检查模型</span>
              </button>
              <button
                id="install-model"
                type="button"
                disabled={!nativeReady || !appleInstallable || appleDownloading || appleInstalled || meetingBusy}
                onClick={() => postNative({ action: 'installModel' })}
                className="mac-btn-primary"
              >
                <Download className="w-3.5 h-3.5" strokeWidth={1.7} />
                <span>
                  {appleInstalled ? '已安装' : appleDownloading ? '安装中…' : '安装模型'}
                </span>
              </button>
            </div>
          </div>

          {/* Row 2: Qwen3-ASR (Strictly named Qwen3-ASR, no hype suffix) */}
          <div id="qwen-model-row" className="px-5 py-4 space-y-3">
            <div className="flex flex-wrap items-start justify-between gap-4">
              <div className="space-y-1 min-w-0 flex-1">
                <div className="flex items-center gap-2 flex-wrap">
                  <h3 className="text-[14px] font-medium text-[var(--text)]">Qwen3-ASR</h3>
                  <span
                    id="qwen-model-badge"
                    data-state={
                      qwenInstalled
                        ? 'ready'
                        : qwenBusy || qwenVerifyBusy
                          ? 'running'
                          : qwenStatus === 'error'
                            ? 'failed'
                            : ''
                    }
                    className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-[12px] font-medium leading-4 ${qwenBadgeTone}`}
                  >
                    {qwenBadgeLabel}
                  </span>
                </div>
                <p className="text-[12px] text-[var(--muted)] tabular">
                  1.7B 8-bit MLX · 2.47 GB · 中英混说与术语修正 · 闲置自动释放内存
                </p>
                <p
                  id="qwen-model-state"
                  role="status"
                  aria-live="polite"
                  className="text-[13px] text-[var(--body-ink)]"
                >
                  {qwenDescription}
                </p>
              </div>

              {nativeAvailable && (
                <div className="flex flex-wrap items-center gap-2 shrink-0">
                  {!qwenUnsupported && !qwenInstalled && !qwenBusy && (
                    <button
                      id="install-qwen-model"
                      type="button"
                      disabled={!nativeReady || qwenUnsupported || qwenBusy || meetingBusy}
                      onClick={() => postNative({ action: 'installQwenModel' })}
                      className="mac-btn-primary"
                    >
                      <Download className="w-3.5 h-3.5" strokeWidth={1.7} />
                      <span>{doneBytes > 0 ? '继续下载' : '下载模型 (2.47 GB)'}</span>
                    </button>
                  )}

                  {!qwenInstalled && !qwenBusy && Boolean(qwen?.hasLocalCache) && (
                    <button
                      id="import-qwen-model"
                      type="button"
                      disabled={!nativeReady || qwenUnsupported || qwenBusy || meetingBusy}
                      onClick={() => postNative({ action: 'importCachedQwenModel' })}
                      className="mac-btn-secondary"
                    >
                      <FolderInput className="w-3.5 h-3.5" strokeWidth={1.7} />
                      <span>从本机缓存导入</span>
                    </button>
                  )}

                  {qwenBusy && (
                    <button
                      id="cancel-qwen-download"
                      type="button"
                      disabled={!nativeReady}
                      onClick={() => postNative({ action: 'cancelQwenDownload' })}
                      className="mac-btn-secondary"
                    >
                      <X className="w-3.5 h-3.5" strokeWidth={1.7} />
                      <span>取消</span>
                    </button>
                  )}

                  {qwenInstalled && (
                    <button
                      id="verify-qwen-model"
                      type="button"
                      disabled={!nativeReady || qwenVerifyBusy || meetingBusy}
                      onClick={() => postNative({ action: 'verifyQwenModel' })}
                      className="mac-btn-secondary"
                    >
                      <Play className="w-3.5 h-3.5" strokeWidth={1.7} />
                      <span>{qwenVerifyBusy ? '自检中…' : '试跑自检'}</span>
                    </button>
                  )}

                  {(qwenInstalled || doneBytes > 0) && !qwenBusy && (
                    <button
                      id="remove-qwen-model"
                      type="button"
                      disabled={!nativeReady || qwenVerifyBusy || meetingBusy}
                      onClick={() => postNative({ action: 'removeQwenModel' })}
                      className="mac-btn-ghost hover:!text-[var(--danger)]"
                    >
                      <Trash2 className="w-3.5 h-3.5" strokeWidth={1.7} />
                      <span>{qwenInstalled ? '移除释放空间' : '清理缓存'}</span>
                    </button>
                  )}
                </div>
              )}
            </div>

            {/* Download / Verification Progress Bar */}
            {nativeAvailable && qwenBusy && (
              <div id="qwen-model-download" className="space-y-1.5 pt-0.5">
                <div className="h-1.5 rounded-full bg-[var(--panel)] overflow-hidden">
                  <div
                    role="progressbar"
                    aria-label="Qwen3-ASR 模型安装进度"
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={progressPct}
                    className="h-full rounded-full bg-[var(--accent)] transition-[width] duration-150"
                    style={{ width: `${Math.max(3, progressPct)}%` }}
                  />
                </div>
                <div
                  id="qwen-model-progress-detail"
                  className="text-[12px] text-[var(--muted)] mono-num"
                >
                  {progressDetail}
                </div>
              </div>
            )}

            {/* Low unified memory warning (< 16 GB) */}
            {nativeAvailable && Boolean(qwen?.lowMemoryWarning) && (
              <p
                id="qwen-model-memory-note"
                className="rounded-[10px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3 py-2 text-[12px] text-[var(--warning)]"
              >
                当前设备物理内存低于 16 GB；推理期间峰值约占 3.5 GB 统一内存，内存紧张时自动回退轻量识别。
              </p>
            )}

            {/* Self-check Probe Result */}
            {nativeAvailable && (qwenVerifyBusy || probe) && (
              <div
                id="qwen-model-probe-result"
                role="status"
                data-state={
                  qwenVerifyBusy ? 'running' : probe?.status === 'passed' ? 'success' : 'error'
                }
                className={`rounded-[10px] border px-3.5 py-2.5 text-[12px] space-y-1 ${
                  qwenVerifyBusy
                    ? 'border-[var(--line)] bg-[var(--panel)] text-[var(--body-ink)]'
                    : probe?.status === 'passed'
                      ? 'border-[var(--success-line)] bg-[var(--success-bg)] text-[var(--success)]'
                      : 'border-[var(--danger-line)] bg-[var(--danger-bg)] text-[var(--danger)]'
                }`}
              >
                {qwenVerifyBusy ? (
                  <span>正在启动推理引擎并试跑内置中文样本…</span>
                ) : probe?.status === 'passed' ? (
                  <>
                    <div className="flex items-center gap-1.5 font-medium mono-num">
                      <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
                      <span>
                        {[
                          '自检通过',
                          typeof probe.elapsedMS === 'number' ? `${probe.elapsedMS} ms` : '',
                          typeof probe.peakMemoryMB === 'number' && probe.peakMemoryMB > 0
                            ? `峰值 ${probe.peakMemoryMB} MB · 已释放`
                            : '已释放常驻内存',
                        ]
                          .filter(Boolean)
                          .join(' · ')}
                      </span>
                    </div>
                    {probe.text && <p className="text-[var(--body-ink)]">{probe.text}</p>}
                  </>
                ) : (
                  <span className="font-medium">
                    自检失败 · {probe?.error || '未能完成样本识别'}
                  </span>
                )}
              </div>
            )}
          </div>
        </div>
      </section>

      <form id="speech-settings-form" onSubmit={handleSave} className="space-y-5">
        {/* Default providers */}
        <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] p-5 space-y-4">
          <div>
            <h2 className="text-[15px] font-semibold text-[var(--text)]">默认转写方式</h2>
            <p className="text-[13px] text-[var(--muted)] mt-0.5">
              已启用：实时会议{' '}
              {SPEECH_PROVIDER_LABELS[speech?.live_provider || 'apple_local'] ||
                speech?.live_provider ||
                'Apple 中文识别'}{' '}
              · 音频文件{' '}
              {SPEECH_PROVIDER_LABELS[speech?.file_provider || 'apple_local'] ||
                speech?.file_provider ||
                'Apple 中文识别'}
            </p>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div className="space-y-1.5">
              <label
                htmlFor="speech-live-provider"
                className="block text-[13px] font-medium text-[var(--body-ink)]"
              >
                实时会议
              </label>
              <select
                id="speech-live-provider"
                disabled={!editable || saving}
                value={liveProvider}
                onChange={(e) => setLiveProvider(e.target.value)}
                className="vera-select w-full"
              >
                <option value="apple_local">Apple 中文识别</option>
                <option value="qwen_local" disabled={!isOptionEnabled('qwen_local', 'live')}>
                  Qwen3-ASR{!isOptionEnabled('qwen_local', 'live') ? '（需先下载或导入）' : ''}
                </option>
                <option value="dashscope" disabled={!isOptionEnabled('dashscope', 'live')}>
                  阿里云百炼{!isOptionEnabled('dashscope', 'live') ? '（需先测试通过）' : ''}
                </option>
              </select>
            </div>

            <div className="space-y-1.5">
              <label
                htmlFor="speech-file-provider"
                className="block text-[13px] font-medium text-[var(--body-ink)]"
              >
                音频文件
              </label>
              <select
                id="speech-file-provider"
                disabled={!editable || saving}
                value={fileProvider}
                onChange={(e) => setFileProvider(e.target.value)}
                className="vera-select w-full"
              >
                <option value="apple_local">Apple 中文识别</option>
                <option value="qwen_local" disabled={!isOptionEnabled('qwen_local', 'file')}>
                  Qwen3-ASR{!isOptionEnabled('qwen_local', 'file') ? '（需先下载或导入）' : ''}
                </option>
                <option value="dashscope" disabled={!isOptionEnabled('dashscope', 'file')}>
                  阿里云百炼{!isOptionEnabled('dashscope', 'file') ? '（需先测试通过）' : ''}
                </option>
                <option value="deepseek" disabled={!isOptionEnabled('deepseek', 'file')}>
                  DeepSeek 官方 ASR{!isOptionEnabled('deepseek', 'file') ? '（需先测试通过）' : ''}
                </option>
              </select>
            </div>
          </div>

          <label className="flex items-center gap-2.5 text-[13px] text-[var(--body-ink)] cursor-pointer select-none">
            <input
              type="checkbox"
              className="mac-checkbox"
              disabled={!editable || saving}
              checked={fallbackToApple}
              onChange={(e) => setFallbackToApple(e.target.checked)}
            />
            <span>云端或 Qwen3-ASR 异常时，自动回退到已安装的 Apple 中文识别</span>
          </label>

          {!choicesReady && (
            <p className="rounded-[10px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3 py-2 text-[12px] text-[var(--warning)]">
              当前所选转写方式尚未就绪，请先下载模型、完成连接测试或改选已就绪的服务。
            </p>
          )}
        </section>

        {/* Cloud ASR Config */}
        <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] p-5 space-y-4">
          <div>
            <h2 className="text-[15px] font-semibold text-[var(--text)]">云端语音转写</h2>
            <p className="text-[13px] text-[var(--muted)] mt-0.5">
              测试会发送内置中文样本，可能产生少量服务商调用费用。
            </p>
          </div>

          <div className="space-y-1.5">
            <label
              htmlFor="speech-cloud-provider"
              className="block text-[13px] font-medium text-[var(--body-ink)]"
            >
              配置服务
            </label>
            <select
              id="speech-cloud-provider"
              disabled={!editable || saving}
              value={cloudProvider}
              onChange={(e) => setCloudProvider(e.target.value as 'dashscope' | 'deepseek')}
              className="vera-select w-full max-w-sm"
            >
              <option value="dashscope">阿里云百炼（Fun-ASR）</option>
              <option value="deepseek">DeepSeek 官方 ASR</option>
            </select>
          </div>

          {cloudProvider === 'dashscope' ? (
            <div className="space-y-3">
              <div className="space-y-1.5">
                <label
                  htmlFor="speech-base-url"
                  className="block text-[13px] font-medium text-[var(--body-ink)]"
                >
                  百炼服务地址
                </label>
                <input
                  id="speech-base-url"
                  type="url"
                  disabled={!editable || saving}
                  value={currentDraft.base_url}
                  onChange={(e) => updateDraft({ base_url: e.target.value })}
                  placeholder="https://dashscope.aliyuncs.com/compatible-mode/v1"
                  className="vera-field"
                />
              </div>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                <div className="space-y-1.5">
                  <label
                    htmlFor="speech-live-model"
                    className="block text-[13px] font-medium text-[var(--body-ink)]"
                  >
                    实时模型
                  </label>
                  <input
                    id="speech-live-model"
                    disabled={!editable || saving}
                    value={currentDraft.live_model}
                    onChange={(e) => updateDraft({ live_model: e.target.value })}
                    className="vera-field"
                  />
                </div>
                <div className="space-y-1.5">
                  <label
                    htmlFor="speech-file-model"
                    className="block text-[13px] font-medium text-[var(--body-ink)]"
                  >
                    文件模型
                  </label>
                  <input
                    id="speech-file-model"
                    disabled={!editable || saving}
                    value={currentDraft.file_model}
                    onChange={(e) => updateDraft({ file_model: e.target.value })}
                    className="vera-field"
                  />
                </div>
              </div>
            </div>
          ) : (
            <p className="text-[13px] text-[var(--muted)]">
              支持音频文件转写，接收地址为 https://api.deepseek.com/v1/tools/asr。
            </p>
          )}

          <div className="space-y-1.5">
            <div className="flex items-center justify-between text-[13px]">
              <label htmlFor="speech-key" className="font-medium text-[var(--body-ink)]">
                API Key{' '}
                <span className="text-[var(--muted)] font-normal">
                  （{currentDraft.clear_api_key ? '将清除' : hasSavedKey ? '已保存' : '未配置'}）
                </span>
              </label>
              <button
                type="button"
                disabled={!editable || !hasSavedKey || currentDraft.clear_api_key}
                onClick={() => updateDraft({ clear_api_key: true, api_key: '' })}
                className="text-[12px] text-[var(--danger)] hover:underline disabled:opacity-40 cursor-pointer"
              >
                清除密钥
              </button>
            </div>
            <input
              id="speech-key"
              type="password"
              disabled={!editable || saving}
              value={currentDraft.api_key}
              onChange={(e) => updateDraft({ api_key: e.target.value, clear_api_key: false })}
              placeholder={hasSavedKey ? '留空保留已保存密钥' : '输入语音服务密钥'}
              className="vera-field"
            />
          </div>

          <div className="flex flex-wrap items-center gap-2 pt-1">
            {cloudProvider === 'dashscope' && (
              <button
                type="button"
                disabled={!editable || !nativeAvailable || !hasEffectiveKey || Boolean(activeTestId)}
                onClick={() => void runProbeTest('live')}
                className="mac-btn-secondary"
              >
                测试实时转写
              </button>
            )}
            <button
              type="button"
              disabled={!editable || !nativeAvailable || !hasEffectiveKey || Boolean(activeTestId)}
              onClick={() => void runProbeTest('file')}
              className="mac-btn-secondary"
            >
              测试文件转写
            </button>
            {activeTestId && (
              <button
                type="button"
                onClick={() => void cancelProbe()}
                className="text-[12px] text-[var(--danger)] hover:underline cursor-pointer"
              >
                取消本次测试
              </button>
            )}
          </div>

          {/* Probe status output */}
          <div className="space-y-2 text-[12px]">
            {(['live', 'file'] as const)
              .filter((k) => !(cloudProvider === 'deepseek' && k === 'live'))
              .map((kind) => {
                const res = getVerification(cloudProvider, kind)
                if (!res || res.status === 'not_tested') return null
                return (
                  <div
                    key={kind}
                    className={`rounded-[10px] px-3 py-2 border ${
                      res.status === 'passed'
                        ? 'border-[var(--success-line)] bg-[var(--success-bg)] text-[var(--success)]'
                        : res.status === 'failed'
                          ? 'border-[var(--danger-line)] bg-[var(--danger-bg)] text-[var(--danger)]'
                          : 'border-[var(--line)] bg-[var(--panel)] text-[var(--muted)]'
                    }`}
                  >
                    <div className="flex items-center gap-1.5 font-medium">
                      {res.status === 'passed' && <CheckCircle2 className="w-3.5 h-3.5" />}
                      <span>
                        {kind === 'live' ? '实时转写' : '文件转写'}：
                        {res.status === 'passed'
                          ? '测试通过'
                          : res.status === 'failed'
                            ? `失败 · ${res.error || '未取得完整结果'}`
                            : '正在测试…'}
                      </span>
                      {res.tested_at && (
                        <span className="ml-auto opacity-75 mono-num">
                          {formatTime(res.tested_at)}
                        </span>
                      )}
                    </div>
                    {res.text && <p className="mt-1 text-[var(--body-ink)]">{res.text}</p>}
                  </div>
                )
              })}
          </div>
        </section>

        <div className="flex items-center justify-between gap-3">
          <p role="status" className="text-[13px] text-[var(--body-ink)]">
            {resultMsg}
          </p>
          <div className="flex items-center gap-2">
            <button type="button" onClick={() => void onReload()} className="mac-btn-secondary">
              重新载入
            </button>
            <button
              id="speech-save"
              type="submit"
              disabled={!editable || saving || !choicesReady}
              className="mac-btn-primary"
            >
              {saving ? '保存中…' : '保存并使用'}
            </button>
          </div>
        </div>
      </form>
    </div>
  )
}
