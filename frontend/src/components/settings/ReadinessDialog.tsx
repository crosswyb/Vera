import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import {
  AlertCircle,
  ArrowLeft,
  ArrowRight,
  CheckCircle2,
  ChevronRight,
  Circle,
  FileAudio2,
  Headphones,
  Mic,
  Monitor,
  X,
} from 'lucide-react'
import { GlassDialog, GlassDialogContent, GlassDialogTitle } from '../liquid-glass/glass-dialog'
import { DIALOG_GLASS_OPTICS } from '../../lib/glassOptics'
import { postNative } from '../../lib/nativeBridge'
import { computeSpeechUploadScope } from '../../lib/speechConsent'
import { formatBytes, meetingDurationText, SPEECH_PROVIDER_LABELS } from '../../lib/format'
import {
  checksFor,
  isOccupied,
  modes,
  preparationKey,
  safeReport,
  speechState,
  trackName,
  tracks,
  type Api,
  type Check,
  type CheckId,
  type Entry,
  type Mode,
  type PreparedChecks,
  type Progress,
  type Readiness,
  type ServiceChecks,
  type ServiceStatus,
  type Step,
  type Storage,
} from '../../lib/readiness'
import type { NativeState, ServiceSettingsResponse, SettingsTabKey } from '../../lib/types'
import { useInputProbe } from '../../hooks/useReadiness'
import { AiSettingsTab } from './AiSettingsTab'

interface Props {
  entry: Entry
  api: Api
  data: Readiness
  native: NativeState
  dark: boolean
  settings: ServiceSettingsResponse | null
  speakerAvailable: boolean
  speakerEnabled: boolean
  saveFailed: boolean
  unavailable: boolean
  save: (progress: Progress) => void
  refresh: () => Promise<Readiness | undefined>
  reloadSettings: () => Promise<void>
  updated: (settings: ServiceSettingsResponse) => void
  close: () => void
  openSettings: (tab: SettingsTabKey) => void
  ready: (mode: Mode, key: string, selection: string | undefined, checks: PreparedChecks) => void
}

const steps: Step[] = ['welcome', 'example', 'source', 'speech', 'smart', 'confirm']
const titles = {
  welcome: '会议结束了，记忆还在。',
  example: '预算到底定了多少？',
  source: '这场会议要听谁？',
  speech: '准备语音转写',
  smart: '需要自动整理纪要吗？',
  confirm: '确认会议准备情况',
  checks: '运行检查',
}
const hints = {
  microphone: '用麦克风记录现场',
  system: '只录播放内容，不含本人',
  both: '电脑声音和麦克风，建议戴耳机',
  file: '选择本地文件，无需试音',
}
const icons = { microphone: Mic, system: Monitor, both: Headphones, file: FileAudio2 }

function Status({ row }: { row: Check }) {
  const Icon = row.grade === 'pass' ? CheckCircle2 : row.grade === 'off' ? Circle : AlertCircle
  return (
    <span className="prep-status" data-grade={row.grade}>
      <Icon size={15} aria-hidden />
      {row.label}
    </span>
  )
}

function Example() {
  const [open, setOpen] = useState(false)
  return (
    <>
      <p>合成示例 · 只在本机展示，不写入会议或记忆。</p>
      <article className="prep-panel">
        <small>今天 09:30　项目评审会</small>
        <blockquote>“下周三前交新版，预算维持上次定的 20 万。”</blockquote>
        <div className="prep-note">
          <strong>与上次记录相差 2 万元</strong>
          <p>上次记录为 18 万元。预算是否调整，仍需确认。</p>
          <button className="prep-link" aria-expanded={open} onClick={() => setOpen(!open)}>
            {open ? '回到今天' : '查看上次原话'} <ChevronRight size={14} />
          </button>
          {open && (
            <section className="prep-quote">
              <small>上周预算会　12:36</small>
              <p>“这期先按 18 万执行，增加预算需要另行确认。”</p>
            </section>
          )}
        </div>
      </article>
      <div>
        <strong>待办</strong>
        <p>下周三前提交新版方案，确认最终预算及批准人。</p>
      </div>
    </>
  )
}

export default function ReadinessDialog(props: Props) {
  const { data, api, settings, native, entry, save, refresh, updated, close } = props
  const [mode, setMode] = useState(entry.mode)
  const [page, setPage] = useState(entry.page)
  const [returnStep, setReturnStep] = useState<Step | null>(null)
  const [detail, setDetail] = useState<CheckId | 'report' | null>(entry.detail ?? null)
  const [connecting, setConnecting] = useState(false)
  const [services, setServices] = useState<ServiceChecks>({})
  const serviceRevision = useRef(settings?.revision)
  const [previous, setPrevious] = useState<Step>('welcome')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [saving, setSaving] = useState(false)
  const [tested, setTested] = useState<PreparedChecks['storage'] | null>(entry.previous?.storage ?? null)
  const [checking, setChecking] = useState(false)
  const [checkedAt, setCheckedAt] = useState(Date.now)
  const [selection] = useState(() => entry.selection ?? crypto.randomUUID())
  const transfer = useRef(false)
  const write = useRef<AbortController | null>(null)
  const alive = useRef(true)
  const title = useRef<HTMLDivElement>(null)
  const busy = isOccupied(native)
  const engine = speechState(mode, native, settings)
  const speakerReady = props.speakerAvailable && props.speakerEnabled && !!native.speakerMemory?.diarizationAvailable
  const probe = useInputProbe(native, mode, engine.provider, engine.installed, speakerReady, entry.previous?.evidence)
  const qwen = native.qwenModel
  const downloading = qwen?.status === 'downloading' || qwen?.status === 'verifying'
  const locked =
    busy ||
    !!probe.pending ||
    !!native.readinessBusy ||
    saving ||
    !!qwen?.verifyingProbe ||
    downloading ||
    checking ||
    !native.ready ||
    props.unavailable
  const file = native.audioSelectionRequestId === selection ? native.audioFile : null
  const rows = checksFor(
    mode,
    native,
    settings,
    data,
    probe.evidence,
    tested,
    services,
    !!file,
    props.speakerEnabled,
    props.unavailable,
  )
  const row = (id: CheckId) => rows.find((item) => item.id === id)!
  const blockers = rows.filter((item) => item.grade === 'block')
  const trackRows = rows.filter((item) => item.id === 'microphone' || item.id === 'system')
  const missing = trackRows.filter((item) => item.grade === 'block')
  const partial = mode === 'both' && missing.length === 1 && trackRows.some((item) => item.grade === 'pass')
  const guide = entry.page !== 'checks'
  const isLinked = !!entry.source
  const selected = rows.find((item) => item.id === detail)
  const enginePassed = row('speech').grade !== 'block'
  const scope = computeSpeechUploadScope(
    settings,
    engine.kind,
    mode === 'file' ? ['file'] : tracks(mode),
    engine.provider,
  )
  const [draft, setDraft] = useState<string>()
  const provider =
    draft ??
    (data.new_workspace && !isLinked && qwen?.status === 'installed' && engine.local ? 'qwen_local' : engine.provider)
  const active = provider === engine.provider
  const quietAccepted = trackRows.some((item) => item.code === 'A03' && item.grade === 'limited')
  const committing = saving || services.model?.status === 'testing' || services.search?.status === 'testing'
  const actionBusy = !!probe.pending || committing || checking
  const context = preparationKey(mode, native, settings, data.output_root)

  const recheck = useCallback(async () => {
    const snapshot = await refresh()
    if (alive.current && snapshot) setCheckedAt(Date.now())
  }, [refresh])

  useEffect(() => {
    alive.current = true
    void recheck()
    return () => {
      alive.current = false
      write.current?.abort()
    }
  }, [recheck])
  const selectedHere = useRef(false)
  useEffect(
    () => () => {
      if (selectedHere.current && !entry.selection && !transfer.current)
        postNative({ action: 'discardAudioSelection', requestId: selection })
    },
    [entry.selection, selection],
  )
  useEffect(() => {
    if (busy || mode === 'file' || page === 'example' || page === 'welcome') return
    const update = () => postNative({ action: 'refreshReadiness' })
    update()
    window.addEventListener('focus', update)
    return () => window.removeEventListener('focus', update)
  }, [busy, mode, page])
  useLayoutEffect(() => {
    write.current?.abort()
    write.current = null
    setChecking(false)
    setTested((previous) =>
      previous?.output_root === data.output_root && data.storage_status === 'unchecked' ? previous : null,
    )
  }, [data.output_root, data.storage_status])
  useLayoutEffect(() => {
    if (title.current) {
      title.current.scrollTop = 0
      title.current.focus({ preventScroll: true })
    }
    setNotice('')
    setError('')
  }, [page, detail])
  useEffect(() => {
    if (page !== 'smart') setConnecting(false)
  }, [page])

  function remember(step: Step, value = mode, deferred = false) {
    if (guide && data.wizard_enabled)
      save({
        version: 1,
        mode: value,
        step,
        deferred,
        seen_example: data.progress.seen_example || step === 'example' || page === 'example',
      })
  }
  function move(next: Step) {
    probe.stop()
    setPage(next)
    setDetail(null)
    remember(next)
  }
  function inspect(id?: CheckId | 'report') {
    if (page !== 'checks') setReturnStep(page)
    probe.stop()
    setPage('checks')
    setDetail(id ?? null)
  }
  function dismiss() {
    if (committing) return
    if (guide) remember(page === 'checks' ? (returnStep ?? 'welcome') : page, mode, true)
    close()
  }
  function changeMode(next: Mode) {
    if (next === mode) return
    probe.stop()
    setMode(next)
    setDraft(undefined)
    setDetail(null)
    setError('')
    if (page === 'source') remember('source', next)
  }
  function selectFile() {
    selectedHere.current = true
    postNative({ action: 'chooseAudioFile', requestId: selection })
  }
  async function checkDisk() {
    if (locked || write.current) return
    const controller = new AbortController()
    write.current = controller
    setChecking(true)
    setError('')
    try {
      const result = await api<Storage>('/live/v2/readiness/storage', {
        method: 'POST',
        body: { output_root: data.output_root },
        signal: controller.signal,
        timeoutMs: 10000,
      })
      if (controller.signal.aborted || result.output_root !== data.output_root) return
      setTested({
        ...result,
        at: Date.now(),
        attempts: result.storage_status === 'verified' ? 0 : (tested?.attempts ?? 0) + 1,
      })
      if (result.storage_status === 'verified') setNotice('保存位置已通过读写检查。')
    } catch {
      if (!controller.signal.aborted) {
        setTested({ ...data, storage_status: 'unavailable', at: Date.now(), attempts: (tested?.attempts ?? 0) + 1 })
        setError('无法确认写入结果。请核对目录和本机服务。')
        void recheck()
      }
    } finally {
      if (write.current === controller) {
        write.current = null
        setChecking(false)
      }
    }
  }
  async function saveEngine() {
    if (!settings?.speech || locked || active || !['qwen_local', 'apple_local'].includes(provider)) return
    setSaving(true)
    setError('')
    try {
      const speech = settings.speech
      const value = await api<ServiceSettingsResponse>('/live/v2/settings/speech', {
        timeoutMs: 15000,
        method: 'PUT',
        body: {
          revision: settings.revision,
          live_provider: engine.kind === 'live' ? provider : speech.live_provider,
          file_provider: engine.kind === 'file' ? provider : speech.file_provider,
          fallback_to_apple: speech.fallback_to_apple ?? true,
        },
      })
      if (!alive.current) return
      updated(value)
      postNative({ action: 'refreshSpeechSettings' })
      setDraft(provider)
      setNotice('已更新所选用途的默认引擎，请验证内置样本。')
    } catch {
      if (alive.current) setError('未能确认引擎切换。请重新读取设置，确认当前引擎。')
    } finally {
      if (alive.current) setSaving(false)
    }
  }
  useLayoutEffect(() => {
    // A reload may replace credentials without changing their public address.
    if (serviceRevision.current !== settings?.revision) {
      serviceRevision.current = settings?.revision
      setServices({})
    }
  }, [settings?.revision])
  const onService = useCallback((id: 'model' | 'search', status: ServiceStatus) => {
    setServices((prev) => ({
      ...prev,
      [id]: {
        status,
        at: Date.now(),
        attempts:
          status === 'saved' || status === 'idle' ? 0 : (prev[id]?.attempts ?? 0) + (status === 'testing' ? 0 : 1),
      },
    }))
  }, [])
  const [saveAsDefault, setSaveAsDefault] = useState(true)
  async function finish() {
    if (blockers.length || locked || props.unavailable || !settings) return
    const caps = settings.capabilities
    if (saveAsDefault && mode !== 'file' && caps?.model_enabled && caps.model_consent?.recipient_id) {
      try {
        await api('/live/v2/settings/meeting-defaults', {
          method: 'PUT',
          body: {
            audio_source: mode,
            model: true,
            model_recipient: caps.model_consent.recipient_id,
            search: Boolean(caps.search_enabled && caps.search_consent?.recipient_id),
            search_recipient:
              caps.search_enabled && caps.search_consent?.recipient_id
                ? caps.search_consent.recipient_id
                : null,
            auto_search: Boolean(caps.search_enabled && caps.search_consent?.recipient_id),
            auto_summary: true,
          },
        })
        await props.reloadSettings().catch(() => {})
      } catch {
        // Non-blocking: user can still adjust in StartMeetingDialog
      }
    }
    transfer.current = mode === 'file'
    remember('confirm', mode, true)
    const evidence: PreparedChecks['evidence'] = {}
    for (const target of ['sample', ...tracks(mode)] as const) {
      const item = probe.evidence[target]
      if (item) evidence[target] = { ...item, text: undefined }
    }
    const storageResult = tested ?? {
      output_root: data.output_root,
      free_bytes: data.free_bytes,
      storage_status: data.storage_status,
      at: Date.now(),
      attempts: 0,
    }
    props.ready(mode, context, mode === 'file' ? selection : undefined, { evidence, storage: storageResult })
  }
  function limitMessage() {
    return (
      <div className="prep-note">
        两次尝试都未成功。可更换输入、引擎或目录，也可稍后重试。
        {data.checks_enabled && (
          <button className="prep-link" onClick={() => inspect('report')}>
            预览脱敏报告
          </button>
        )}
      </div>
    )
  }
  function modesView() {
    return (
      <div className="prep-options">
        {(Object.keys(modes) as Mode[]).map((key) => {
          const Icon = icons[key]
          return (
            <button key={key} aria-pressed={mode === key} disabled={actionBusy} onClick={() => changeMode(key)}>
              <Icon size={19} aria-hidden />
              <span>
                <strong>{modes[key]}</strong>
                <small>{hints[key]}</small>
              </span>
            </button>
          )
        })}
      </div>
    )
  }

  function sources() {
    if (mode === 'file')
      return (
        <div className="prep-panel">
          <strong>{file?.name ?? '选择一份本地录音'}</strong>
          <p>
            {file
              ? formatBytes(file.bytes) + ' · ' + meetingDurationText(Math.round(file.durationMS / 1000))
              : '仅检查文件格式和可读性。支持 WAV、M4A、MP3、AIFF、CAF、FLAC。'}
          </p>
          {native.audioSelectionRequestId === selection && native.audioFileError && (
            <p role="alert">{native.audioFileError}</p>
          )}
          <button className="mac-btn-secondary" disabled={locked} onClick={selectFile}>
            {file ? '更换录音' : '选择录音'}
          </button>
        </div>
      )
    return (
      <>
        <p>点击后试音 5 秒，按需请求系统权限。声音仅在本机内存中处理，不写入会议。</p>
        {partial && (
          <div role="alert" className="prep-note">
            目前只确认了{missing[0].id === 'system' ? '麦克风，可能漏掉远端发言' : '电脑声音，可能漏掉你的发言'}。
            {isLinked ? (
              '如只需要这一路，请返回会议准备更改音源。'
            ) : (
              <button
                className="prep-link"
                disabled={actionBusy}
                onClick={() => changeMode(missing[0].id === 'system' ? 'microphone' : 'system')}
              >
                明确改用单路
              </button>
            )}
          </div>
        )}
        {tracks(mode).map((track) => {
          const check = row(track)
          const mic = track === 'microphone'
          const result = probe.evidence[track]
          const restricted = (mic && native.microphonePermission === 'restricted') || result?.status === 'restricted'
          const running = probe.pending?.target === track
          const device = mic ? native.inputDevice : native.outputDevice
          return (
            <section className="prep-panel" key={track}>
              <div className="prep-between">
                <strong>
                  {trackName[track]} · {device || '系统默认设备'}
                </strong>
                {!running && <Status row={check} />}
              </div>
              {running ? (
                <div role="status">
                  {probe.current?.status === 'recognizing' ? (
                    '正在本机试转写…'
                  ) : (
                    <>
                      <p>{mic ? '请对着麦克风说一句话。' : '请播放一段有声音的视频。'}</p>
                      <meter min={0} max={1} value={probe.current?.level ?? 0} aria-label={trackName[track] + '电平'} />
                    </>
                  )}
                </div>
              ) : (
                <p role="status">
                  {result?.text ||
                    (check.code === 'UNTESTED'
                      ? mic
                        ? '点击后请说一句话。'
                        : '先播放一段有声音的视频。'
                      : check.detail)}
                </p>
              )}
              {check.code === 'A03' && (
                <label>
                  <input
                    type="checkbox"
                    className="mac-checkbox"
                    checked={!!result?.accepted}
                    onChange={(event) => probe.acceptQuiet(track, event.target.checked)}
                  />{' '}
                  确认这一路暂时安静，仍要继续
                </label>
              )}
              <div className="prep-actions">
                {running ? (
                  <button className="mac-btn-secondary" onClick={probe.stop}>
                    停止试音
                  </button>
                ) : (check.attempts ?? 0) >= 2 ? (
                  limitMessage()
                ) : (
                  <>
                    <button
                      disabled={locked || restricted}
                      className="mac-btn-secondary"
                      onClick={() => probe.start(track, false)}
                    >
                      {result ? '重新试音' : '试音'} · {trackName[track]}
                    </button>
                    {engine.local && engine.installed && (
                      <button
                        className="mac-btn-secondary"
                        disabled={locked || restricted}
                        onClick={() => probe.start(track, true)}
                      >
                        本机试转写
                      </button>
                    )}
                  </>
                )}
                <button
                  className="prep-link"
                  disabled={locked}
                  onClick={() => postNative({ action: 'openSoundSettings' })}
                >
                  更换设备
                </button>
                <button
                  className="prep-link"
                  disabled={locked}
                  onClick={() => postNative({ action: mic ? 'openMicrophoneSettings' : 'openSystemAudioSettings' })}
                >
                  系统权限
                </button>
              </div>
            </section>
          )
        })}
      </>
    )
  }

  function speech() {
    const q = provider === 'qwen_local'
    const status = q ? qwen?.status : engine.kind === 'file' ? native.fileModelState : native.modelState
    const sample = probe.evidence.sample
    const testing = probe.pending?.target === 'sample'
    const installed = status === 'installed'
    const local = q || provider === 'apple_local'
    return (
      <section className="prep-panel">
        <div className="prep-between">
          <strong>{engine.kind === 'live' ? '实时' : '文件'}转写</strong>
          <select
            className="mac-select"
            aria-label="转写引擎"
            disabled={locked}
            value={provider}
            onChange={(e) => setDraft(e.target.value)}
          >
            {['qwen_local', 'apple_local', ...(!engine.local ? [engine.provider] : [])].map((value) => (
              <option key={value} value={value}>
                {SPEECH_PROVIDER_LABELS[value]}
              </option>
            ))}
          </select>
        </div>
        {!local ? (
          <p>已选云端转写。音频将按本场授权发送至 {scope.destination || '未配置的接口'}。也可以选择本机引擎。</p>
        ) : (
          <>
            <p>
              音频留在本机。
              {installed
                ? '已安装，无需重复下载。'
                : q
                  ? '通过国内加速镜像、ModelScope 或 Hugging Face 下载。'
                  : '由 macOS 管理和下载中文识别模型。'}
            </p>
            {q && !installed && (
              <small>
                模型 {formatBytes(qwen?.totalBytes)} · 磁盘可用{' '}
                {qwen?.freeDiskBytes ? formatBytes(qwen.freeDiskBytes) : '待确认'}
              </small>
            )}
            {q && qwen?.lowMemoryWarning && <p>本机内存较小，可改用 Apple 中文识别。</p>}
            {q && qwen?.errorMessage && <p role="alert">{qwen.errorMessage}</p>}
            {status === 'unsupported' || (q && qwen?.supportedArchitecture === false) ? (
              <p>本机不支持此引擎，请选择其他本机方案。</p>
            ) : (q && downloading) || status === 'downloading' ? (
              <div role="status">
                <p>
                  {status === 'verifying' ? '正在校验完整性…' : '正在下载…'} {q && qwen?.activeSourceLabel}
                </p>
                {q && qwen?.totalBytes && status === 'downloading' ? (
                  <progress max={qwen.totalBytes} value={qwen.downloadedBytes ?? 0} />
                ) : (
                  <progress />
                )}
                {q && (
                  <button className="prep-link" onClick={() => postNative({ action: 'cancelQwenDownload' })}>
                    取消下载
                  </button>
                )}
              </div>
            ) : !installed ? (
              <div className="prep-actions">
                <button
                  className="mac-btn-secondary"
                  disabled={locked || !status || status === 'unknown'}
                  onClick={() => postNative({ action: q ? 'installQwenModel' : 'installModel' })}
                >
                  {q && qwen?.downloadedBytes ? '继续下载' : '下载并安装'}
                </button>
                {q && qwen?.hasLocalCache && (
                  <button
                    className="mac-btn-secondary"
                    disabled={locked}
                    onClick={() => postNative({ action: 'importCachedQwenModel' })}
                  >
                    从本机缓存导入
                  </button>
                )}
              </div>
            ) : !active ? (
              <div>
                <p>当前仍为 {engine.name}，只更改所选用途。</p>
                <button className="mac-btn-secondary" disabled={locked || !settings?.editable} onClick={saveEngine}>
                  将 {SPEECH_PROVIDER_LABELS[provider]} 设为{engine.kind === 'file' ? '文件' : '实时'}默认
                </button>
              </div>
            ) : testing ? (
              <div role="status">
                正在载入模型并识别内置样本…{' '}
                <button className="prep-link" onClick={probe.stop}>
                  取消测试
                </button>
              </div>
            ) : (
              <>
                <div className="prep-between">
                  <Status row={row('speech')} />
                  {(sample?.attempts ?? 0) < 2 && (
                    <button className="mac-btn-secondary" disabled={locked} onClick={() => probe.start('sample', true)}>
                      {sample ? '重新验证' : '验证内置样本'}
                    </button>
                  )}
                </div>
                {sample && <p role="status">{sample.status === 'passed' ? sample.text : row('speech').detail}</p>}
                {(sample?.attempts ?? 0) >= 2 && limitMessage()}
              </>
            )}
          </>
        )}
        <div className="prep-actions">
          <button
            className="prep-link"
            disabled={locked}
            onClick={() => {
              postNative({ action: 'checkModel' })
              postNative({ action: 'checkQwenModel' })
              void props.reloadSettings().catch(() => setError('无法读取当前设置。'))
            }}
          >
            重新读取模型
          </button>
          {!isLinked && (
            <button className="prep-link" disabled={locked} onClick={() => props.openSettings('audio')}>
              完整语音设置
            </button>
          )}
        </div>
      </section>
    )
  }

  function disk() {
    const item = row('storage')
    const free = tested?.free_bytes ?? data.free_bytes
    return (
      <section className="prep-panel">
        <div className="prep-between">
          <strong>保存位置</strong>
          <Status row={item} />
        </div>
        <p>{data.output_root}</p>
        <small>
          {free == null ? '无法读取磁盘余量' : '可用空间 ' + formatBytes(free)} · {item.detail}
        </small>
        <div className="prep-actions">
          {checking ? (
            <button
              className="mac-btn-secondary"
              onClick={() => {
                write.current?.abort()
                setChecking(false)
              }}
            >
              取消检查
            </button>
          ) : (tested?.attempts ?? 0) >= 2 ? (
            limitMessage()
          ) : (
            <button className="mac-btn-secondary" disabled={locked} onClick={checkDisk}>
              测试写入并清理
            </button>
          )}
          <button
            className="prep-link"
            disabled={locked}
            onClick={() => postNative({ action: 'chooseOutputDirectory' })}
          >
            更改保存位置
          </button>
        </div>
      </section>
    )
  }

  function smart() {
    return (
      <>
        <p>
          语音转写把声音变成文字。文字模型能生成纪要、识别问题，网页查证另需搜索服务。订阅聊天应用不一定包含 API 额度。
        </p>
        {connecting ? (
          <AiSettingsTab
            onboarding
            isOwner={!busy}
            api={api}
            settings={settings}
            onSettingsUpdated={(saved) => {
              serviceRevision.current = saved.revision
              updated(saved)
            }}
            onReload={props.reloadSettings}
            onCheck={onService}
            onShowReport={data.checks_enabled ? () => inspect('report') : undefined}
          />
        ) : (
          <button className="mac-btn-secondary" disabled={busy} onClick={() => setConnecting(true)}>
            连接我的文字模型
          </button>
        )}
        <p>发言人区分、声纹建档和跨会记忆可稍后在设置中单独开启。</p>
      </>
    )
  }

  function summary() {
    const caps = settings?.capabilities
    return (
      <>
        <p>
          {modes[mode]} · {engine.name} ·{' '}
          {scope.requiresConsent ? '音频需单独授权发送至 ' + scope.destination : '音频留在本机'}
        </p>
        <div className="prep-panel">
          {rows
            .filter((item) => ['microphone', 'system', 'file', 'speech'].includes(item.id))
            .map((item) => (
              <div key={item.id} className="prep-between">
                <strong>{item.title}</strong>
                <Status row={item} />
                <button className="prep-link" onClick={() => move(item.id === 'speech' ? 'speech' : 'source')}>
                  {item.grade === 'block' ? '处理' : '更改'}
                </button>
              </div>
            ))}
        </div>
        {disk()}
        <div>
          <strong>智能辅助与数据去向</strong>
          {caps?.model_enabled ? (
            <>
              <p>文字模型 → {caps.model_consent?.base_url || settings?.model?.base_url}</p>
              {caps?.search_enabled && <p>网页查证 → {caps.search_consent?.base_url || settings?.search?.base_url}</p>}
              {mode !== 'file' && (
                <label className="mt-2 flex items-center gap-2 text-[13px] text-[var(--text)] cursor-pointer">
                  <input
                    type="checkbox"
                    className="mac-checkbox"
                    checked={saveAsDefault}
                    onChange={(e) => setSaveAsDefault(e.target.checked)}
                  />
                  <span>将当前声音与智能辅助设为常用会议模式（会中可随时切换为仅本机，自动纪要在首次开会时单独设置）</span>
                </label>
              )}
            </>
          ) : (
            <p>当前未启用文字模型，将使用本机纯转写；可随时在设置中配置智能辅助。</p>
          )}
        </div>
        {quietAccepted && <p className="prep-note">仍有一路暂时安静，开始后请留意电平。</p>}
        {blockers.length > 0 && (
          <p role="status">
            请先处理{blockers[0].title}：{blockers[0].label}。
          </p>
        )}
      </>
    )
  }

  function report() {
    const text = safeReport(rows, native.updates?.currentBuild)
    return (
      <>
        <p>仅包含构建号、检查项、状态、错误码和重试次数。请确认后手动复制，不会上传。</p>
        <pre className="prep-panel">{text}</pre>
        <button
          className="mac-btn-secondary"
          onClick={async () => {
            try {
              await navigator.clipboard.writeText(text)
              setNotice('已复制脱敏报告。')
            } catch {
              setError('无法访问剪贴板，请选中上方文字手动复制。')
            }
          }}
        >
          复制脱敏报告
        </button>
      </>
    )
  }
  function diagnostics() {
    if (detail === 'report') return report()
    if (selected)
      return (
        <>
          <div className="prep-between">
            <strong>{selected.title}</strong>
            <Status row={selected} />
          </div>
          <p>{selected.detail}</p>
          {selected.id === 'storage' && disk()}
          {['microphone', 'system', 'file'].includes(selected.id) && sources()}
          {selected.id === 'speech' && !busy && speech()}
          {selected.id === 'recording' && (
            <p>请先在原会议查看未转写的时间段。若保存失败，请保留原文件，检查磁盘空间与权限后再尝试保存。</p>
          )}
          {selected.id === 'speaker' && speakerReady && (
            <div className="prep-panel">
              <p>用内置语音的两个合成音色，在本机检查能否分成两组。不会收音、建档或比对已有声纹。</p>
              {probe.pending?.target === 'speaker' ? (
                <div role="status">
                  正在区分合成音色…
                  <button className="prep-link" onClick={probe.stop}>
                    取消测试
                  </button>
                </div>
              ) : (selected.attempts ?? 0) >= 2 ? (
                limitMessage()
              ) : (
                <button className="mac-btn-secondary" disabled={locked} onClick={() => probe.start('speaker', false)}>
                  验证分人样本
                </button>
              )}
            </div>
          )}
          {['model', 'search'].includes(selected.id) && !busy && smart()}
          {selected.id === 'host' && (
            <button
              className="mac-btn-secondary"
              disabled={busy || !native.canReconnectBackend}
              onClick={() => postNative({ action: 'reconnectBackend' })}
            >
              重连本机服务
            </button>
          )}
          {['speaker', 'memory'].includes(selected.id) &&
            (!isLinked && (selected.id !== 'speaker' || props.speakerAvailable) ? (
              <button
                className="mac-btn-secondary"
                disabled={busy || actionBusy}
                onClick={() => props.openSettings(selected.id === 'speaker' ? 'speaker' : 'memory')}
              >
                {selected.action}
              </button>
            ) : (
              <p>可稍后从设置中查看，此项不影响本地转写。</p>
            ))}
          {selected.grade === 'pass' && <p role="status">已通过，可以返回会议准备。</p>}
        </>
      )
    return (
      <>
        {!isLinked && !returnStep && !busy && modesView()}
        <p role="status">
          {busy
            ? '当前任务进行中。只查看已有状态，不会重新采音、重载或重启。'
            : blockers.length
              ? '还有 ' + blockers.length + ' 项待处理。' + blockers[0].title + '：' + blockers[0].label + '。'
              : '基础检查已通过，可选能力不会阻止本地转写。'}
        </p>
        {partial && (
          <p className="prep-note">
            只有一路通过。{missing[0].id === 'system' ? '可能听不到远端发言。' : '可能听不到你。'}
          </p>
        )}
        <div className="prep-list">
          {rows.map((item) => (
            <button
              key={item.id}
              onClick={() => {
                setDetail(item.id)
                setConnecting(false)
              }}
            >
              <span>
                <strong>{item.title}</strong>
                <small>
                  {new Date(item.at ?? (item.id === 'storage' ? tested?.at : null) ?? checkedAt).toLocaleTimeString(
                    'zh-CN',
                  )}{' '}
                  · {item.detail}
                </small>
              </span>
              <Status row={item} />
              <ChevronRight size={15} aria-hidden />
            </button>
          ))}
        </div>
        <button className="prep-link" onClick={() => inspect('report')}>
          预览脱敏报告
        </button>
      </>
    )
  }
  const goBack = () => {
    probe.stop()
    if (detail) {
      setDetail(null)
      setConnecting(false)
      return
    }
    if (page === 'checks') {
      if (returnStep) move(returnStep)
      else close()
      return
    }
    if (page === 'source') move(previous)
    else if (page === 'welcome') dismiss()
    else move(steps[steps.indexOf(page) - 1])
  }
  return (
    <GlassDialog
      open
      onOpenChange={(open) => {
        if (!open) dismiss()
      }}
    >
      <GlassDialogContent
        dim={props.dark ? 0.56 : 0.34}
        tint={0.96}
        optics={DIALOG_GLASS_OPTICS}
        className="prep-dialog"
      >
        <div className="prep-shell">
        <div className="prep-between prep-header">
          <div className="prep-actions">
            <img src="/static/vera-icon.png" width="28" height="28" alt="Vera" />
            <strong>{page === 'checks' ? modes[mode] : '首次使用'}</strong>
          </div>
          <div className="prep-actions">
            {page !== 'checks' && data.checks_enabled && (
              <button className="prep-link" disabled={actionBusy} onClick={() => inspect()}>
                运行检查
              </button>
            )}
            <button
              className="prep-link"
              disabled={committing}
              aria-label={guide ? '稍后继续' : '关闭运行检查'}
              onClick={dismiss}
            >
              {guide ? '稍后' : <X size={18} />}
            </button>
          </div>
        </div>
        <div ref={title} tabIndex={-1} className="prep-body vera-scroll">
          <GlassDialogTitle className="prep-title">
            {detail === 'report' ? '脱敏诊断报告' : titles[page]}
          </GlassDialogTitle>
          {props.saveFailed && <p role="alert">进度未能保存，当前步骤仍可继续。</p>}
          {props.unavailable && (
            <p role="alert">
              未能更新本机状态。
              <button className="prep-link" onClick={recheck}>
                重新检查
              </button>
            </p>
          )}
          {busy && page !== 'checks' && <p role="status">请在收听或导入结束后再准备下一场会议。</p>}
          {page === 'welcome' && (
            <>
              <p>看一次预算讨论，了解 Vera 如何找到上次的决定，提醒你确认差异。</p>
              <div className="prep-note">
                <strong>只需选对声音，准备好本机转写。</strong>
                <p>示例无需权限、模型或密钥。</p>
              </div>
            </>
          )}
          {page === 'example' && <Example />}
          {page === 'source' && (
            <>
              {!isLinked && modesView()}
              {sources()}
            </>
          )}
          {page === 'speech' && speech()}
          {page === 'smart' && smart()}
          {page === 'confirm' && summary()}
          {page === 'checks' && diagnostics()}
          {notice && <p role="status">{notice}</p>}
          {error && <p role="alert">{error}</p>}
        </div>
        <footer className="prep-between prep-footer">
          <button className="prep-link" disabled={committing} onClick={goBack}>
            <ArrowLeft size={15} />
            {page === 'welcome' ? '稍后再说' : page === 'checks' && !detail ? '返回' : '上一步'}
          </button>
          <div className="prep-actions">
            {(page === 'welcome' || page === 'example') && (
              <button
                className={page === 'welcome' ? 'mac-btn-secondary' : 'mac-btn-primary'}
                onClick={() => {
                  setPrevious(page)
                  move('source')
                }}
              >
                {page === 'welcome' ? '直接准备会议' : '准备我的会议'}
              </button>
            )}
            {page === 'welcome' && (
              <button className="mac-btn-primary" onClick={() => move('example')}>
                体验示例会议
              </button>
            )}
            {page === 'source' && (
              <button className="mac-btn-primary" disabled={actionBusy} onClick={() => move('speech')}>
                {missing.length || (mode === 'file' && !file) ? '先准备转写' : '准备转写'}
                <ArrowRight size={15} />
              </button>
            )}
            {page === 'speech' && (
              <button
                className="mac-btn-primary"
                disabled={!active || !enginePassed || actionBusy}
                onClick={() => move('smart')}
              >
                选择智能功能
                <ArrowRight size={15} />
              </button>
            )}
            {page === 'smart' && (
              <button className="mac-btn-primary" disabled={committing} onClick={() => move('confirm')}>
                {services.model?.status === 'saved' ? '确认本场设置' : engine.local ? '先用本地转写' : '仅用语音转写'}
              </button>
            )}
            {page === 'confirm' && (
              <button
                className="mac-btn-primary"
                disabled={locked || !!blockers.length || props.unavailable}
                onClick={() => void finish()}
              >
                {mode === 'file' ? '前往导入确认' : '前往开始会议'}
              </button>
            )}
            {page === 'checks' && (
              <button
                className="mac-btn-primary"
                disabled={actionBusy}
                onClick={() => {
                  if (isLinked && !blockers.length && !locked && !props.unavailable) void finish()
                  else if (returnStep) move(returnStep)
                  else close()
                }}
              >
                {returnStep || isLinked ? '返回会议准备' : '完成'}
              </button>
            )}
          </div>
        </footer>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}
