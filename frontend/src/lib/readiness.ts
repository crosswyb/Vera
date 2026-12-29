import { isLocalSpeechProvider, SPEECH_PROVIDER_LABELS } from './format'
import type { AudioSourceKind, NativeState, ReadinessProbe, ServiceSettingsResponse } from './types'
import type { ApiRequestOptions } from './api'

export type Api = <T>(path: string, opts?: ApiRequestOptions) => Promise<T>
export type Mode = AudioSourceKind | 'file'
export type Track = 'microphone' | 'system'
export type Step = 'welcome' | 'example' | 'source' | 'speech' | 'smart' | 'confirm'
export type CheckId =
  | Track
  | 'file'
  | 'speech'
  | 'storage'
  | 'model'
  | 'search'
  | 'speaker'
  | 'host'
  | 'memory'
  | 'recording'
export type Progress = { version: 1; step: Step; mode: Mode; deferred: boolean; seen_example: boolean }
export type Storage = {
  output_root: string
  free_bytes: number | null
  storage_status: 'unchecked' | 'missing' | 'low' | 'unavailable' | 'verified'
}
export type Readiness = Storage & {
  new_workspace: boolean
  wizard_enabled: boolean
  checks_enabled: boolean
  progress: Progress
  memory_status: 'disabled' | 'available' | 'unavailable'
}
export type Entry = {
  page: Step | 'checks'
  mode: Mode
  source?: 'start' | 'import'
  selection?: string
  detail?: CheckId
  previous?: PreparedChecks
}
export type PreparedChecks = {
  evidence: Partial<Record<ProbeTarget, Evidence>>
  storage: Storage & { at: number; attempts: number }
}
export type ProbeTarget = Track | 'sample' | 'speaker'
export type Evidence = ReadinessProbe & {
  scope: string
  at: number
  accepted?: boolean
  attempts: number
  recognize?: boolean
  permission?: string
}
export type ServiceStatus = 'idle' | 'testing' | 'saved' | 'M01' | 'M02' | 'S01'
export type ServiceChecks = Partial<Record<'model' | 'search', { status: ServiceStatus; at: number; attempts: number }>>
export const modes = { microphone: '线下会议', system: '只听电脑', both: '线上会议', file: '导入录音' }
export const tracks = (mode: Mode): Track[] =>
  mode === 'file' ? [] : mode === 'both' ? ['microphone', 'system'] : [mode]
export const trackName = { microphone: '麦克风', system: '电脑声音' }

export function isOccupied(native: NativeState) {
  return (
    !!native.meetingId ||
    !!native.backgroundRecording ||
    ['starting', 'listening', 'importing', 'stopping'].includes(native.captureState ?? '')
  )
}

export function transcriptionInterrupted(native: NativeState) {
  return (
    isOccupied(native) &&
    Object.values(native.transcription ?? {}).some((track) =>
      ['error', 'failed', 'paused', 'interrupted'].includes(track.state),
    )
  )
}

export function speechState(mode: Mode, native: NativeState, settings: ServiceSettingsResponse | null) {
  const kind = mode === 'file' ? 'file' : 'live'
  const provider =
    settings?.speech?.[kind === 'file' ? 'file_provider' : 'live_provider'] ??
    (kind === 'file' ? native.speechFileProvider : native.speechLiveProvider) ??
    'apple_local'
  const apple = kind === 'file' ? native.fileModelState : native.modelState
  const local = isLocalSpeechProvider(provider)
  const state =
    provider === 'qwen_local'
      ? native.qwenModel?.status
      : provider === 'apple_local'
        ? apple
        : settings?.speech?.verification?.[provider]?.[kind]?.status
  const installed = !!settings?.speech && state === (local ? 'installed' : 'passed')
  return { kind, provider, name: SPEECH_PROVIDER_LABELS[provider] || '语音服务', local, state, installed } as const
}

export function deviceScope(track: Track, native: NativeState) {
  return track === 'microphone'
    ? [native.inputDeviceID, native.inputDevice, native.microphonePermission]
    : [native.outputDeviceID, native.outputDevice, native.systemAudioGeneration]
}

export function preparationKey(
  mode: Mode,
  native: NativeState,
  settings: ServiceSettingsResponse | null,
  root: string,
) {
  const { provider, state } = speechState(mode, native, settings)
  return JSON.stringify([
    mode,
    provider,
    state,
    settings?.revision,
    root,
    mode === 'file' ? native.audioFile?.id : tracks(mode).map((track) => deviceScope(track, native)),
  ])
}

type Grade = 'block' | 'limited' | 'pass' | 'off'
export type Check = {
  id: CheckId
  title: string
  grade: Grade
  code: string
  label: string
  detail: string
  action?: string
  at?: number
  attempts?: number
}
const order = { block: 0, limited: 1, pass: 2, off: 3 }

export function trackCheck(track: Track, native: NativeState, result?: Evidence): Check {
  const mic = track === 'microphone'
  const base = { id: track, title: trackName[track], at: result?.at, attempts: result?.attempts }
  const impact = mic ? '可能听不到你和现场发言。' : '可能漏掉远端发言。'
  const restricted = (mic && native.microphonePermission === 'restricted') || result?.status === 'restricted'
  if (restricted || (mic && native.microphonePermission === 'denied') || result?.status === 'denied') {
    return {
      ...base,
      grade: 'block',
      code: 'A01',
      label: restricted ? '受系统管理' : '没有权限',
      detail:
        impact +
        (restricted
          ? '请联系设备管理员。'
          : '请在系统设置的「隐私与安全性」中允许真实交互使用' +
            (mic ? '麦克风' : '屏幕与系统音频录制') +
            '，返回后再试音。'),
      action: '处理权限',
    }
  }
  if (result?.status === 'passed' || result?.status === 'signal') {
    return {
      ...base,
      grade: 'pass',
      code: 'OK',
      label: result.status === 'passed' ? '已转写' : '有声音',
      detail: result.status === 'passed' ? '本次试音已在本机识别出文字。' : '收到了有效音频，尚未验证这一路能否出字。',
      action: '重新试音',
    }
  }
  if (result?.status === 'silent') {
    return {
      ...base,
      grade: result.accepted ? 'limited' : 'block',
      code: 'A03',
      label: '暂未听到',
      detail: impact + (mic ? '有音频帧，请说一句话再试。' : '有音频帧，请播放一段有声音的视频并检查输出设备。'),
      action: '检查声音',
    }
  }
  if (result?.status === 'noText' || result?.reason === 'engine') {
    return {
      ...base,
      grade: 'block',
      code: 'T03',
      label: '有声无字',
      detail: '有声音但未能转写。请先验证内置样本，再确认输入中有清楚的普通话。',
      action: '检查转写',
    }
  }
  if (result || (mic ? native.inputDevice : native.outputDevice) === '') {
    return {
      ...base,
      grade: 'block',
      code: 'A02',
      label: result?.reason === 'timeout' ? '试音超时' : '未取得有效输入',
      detail: impact + '检查设备连接、占用和系统权限，再重试。',
      action: '检查设备',
    }
  }
  return {
    ...base,
    grade: 'off',
    code: 'UNTESTED',
    label: '未试音（可选）',
    detail: mic ? '可按需试音，或直接开始会议。' : '可按需试音，或直接开始会议。',
    action: '试音',
  }
}

export function checksFor(
  mode: Mode,
  native: NativeState,
  settings: ServiceSettingsResponse | null,
  data: Readiness,
  evidence: Partial<Record<ProbeTarget, Evidence>>,
  storage: Storage | null,
  services: ServiceChecks,
  fileReady: boolean,
  speakerEnabled: boolean,
  unavailable = false,
): Check[] {
  const checks: Check[] = []
  const busy = isOccupied(native)
  if (unavailable || !native.ready || native.recoveryState === 'failed' || native.recoveryState === 'retrying') {
    checks.push({
      id: 'host',
      title: '本机服务',
      grade: 'block',
      code: 'H01',
      label: '连接未确认',
      detail: '请先保存草稿。空闲时可重连本机服务，重连会清空未提交的输入。',
      action: '查看恢复方式',
    })
  } else
    checks.push({
      id: 'host',
      title: '本机服务',
      grade: 'pass',
      code: 'OK',
      label: '已连接',
      detail: '已收到桌面状态和工作区响应。',
    })
  if (native.captureProblem || native.captureFinish === 'failed') {
    const write =
      ['recording_failed', 'outbox_seal_failed', 'capture_interrupted'].includes(native.captureProblemCode ?? '') ||
      native.captureFinish === 'failed'
    checks.push({
      id: 'recording',
      title: write ? '上次保存' : '上次收听',
      grade: 'limited',
      code: write ? 'F02' : 'A02',
      label: write ? '保存未确认' : '收听中断',
      detail: write
        ? '请保留原文件，回到该会议核对最后一段和保存状态，不要删除或覆盖录音。'
        : '请确认设备和权限，回到原会议检查缺口。',
    })
  }
  for (const track of tracks(mode)) {
    if (!busy) checks.push(trackCheck(track, native, evidence[track]))
    else
      checks.push({
        id: track,
        title: trackName[track],
        grade: 'limited',
        code: 'BUSY',
        label: '任务进行中',
        detail: '为保护当前任务，停止收听或导入后才可试音。',
      })
  }
  if (mode === 'file')
    checks.push({
      id: 'file',
      title: '录音文件',
      grade: fileReady ? 'pass' : 'block',
      code: fileReady ? 'OK' : 'FILE',
      label: fileReady ? '已读取' : '待选择',
      detail: fileReady ? '已检查所选录音的格式和时长。' : '请选择可读的本地录音，无需麦克风和电脑声音权限。',
      action: '选择录音',
    })
  const engine = speechState(mode, native, settings)
  const sample = evidence.sample
  const sampleFailed = Boolean(engine.local && sample && sample.status !== 'passed')
  const sampleVerified = Boolean(sample?.status === 'passed')
  const ready = engine.installed && !sampleFailed
  const speechConfirmed = ready && (!engine.local || sampleVerified)
  const interrupted = transcriptionInterrupted(native)
  checks.push({
    id: 'speech',
    title: engine.name,
    grade: interrupted ? 'limited' : !ready ? 'block' : speechConfirmed ? 'pass' : 'off',
    code: interrupted
      ? 'T04'
      : !ready
        ? engine.state === 'unsupported' || sampleFailed
          ? 'T02'
          : 'T01'
        : speechConfirmed
          ? 'OK'
          : 'UNTESTED',
    label: interrupted
      ? '识别中断'
      : !ready
        ? !engine.installed
          ? '未就绪'
          : '样本未通过'
        : speechConfirmed
          ? sampleVerified
            ? '样本通过'
            : '已配置'
          : '已安装 · 未验证',
    detail: interrupted
      ? '请先核对音频保存状态，结束后可用已保存的录音重新转写。'
      : !ready
        ? !engine.installed
          ? '请检查模型、剩余空间及当前用途是否受支持。'
          : '请检查内存和本机模型，空闲时用固定样本重新载入并验证。'
        : speechConfirmed
          ? sampleVerified
            ? '内置样本已通过，可直接开始转写。'
            : '云端转写服务已配置，可直接开始会议。'
          : '本机引擎已安装，可直接开始会议；如需确认出字效果可按需验证内置样本。',
    action: '准备转写',
    at: sample?.at,
    attempts: sample?.attempts,
  })
  const disk = storage ?? data
  const MIN_FREE_BYTES = 256 * 1024 * 1024
  const verified = disk.storage_status === 'verified'
  const uncheckedLowSpace =
    disk.storage_status === 'unchecked' &&
    disk.free_bytes != null &&
    disk.free_bytes < MIN_FREE_BYTES
  const uncheckedUnknownSpace = disk.storage_status === 'unchecked' && disk.free_bytes == null
  const uncheckedOkSpace =
    disk.storage_status === 'unchecked' &&
    disk.free_bytes != null &&
    disk.free_bytes >= MIN_FREE_BYTES
  const diskGrade: Grade = verified
    ? 'pass'
    : uncheckedOkSpace || uncheckedUnknownSpace
      ? 'off'
      : 'block'
  const diskCode = verified
    ? 'OK'
    : uncheckedOkSpace || uncheckedUnknownSpace
      ? 'UNTESTED'
      : 'F01'
  const diskLabel = verified
    ? '读写通过'
    : uncheckedOkSpace
      ? '未测写入 · 空间充足'
      : uncheckedUnknownSpace
        ? '未测写入'
        : disk.storage_status === 'low' || uncheckedLowSpace
          ? '空间不足'
          : '目录不可用'
  const diskDetail = verified
    ? '已写入、读回并清理测试文件。请为整场录音预留空间。'
    : uncheckedOkSpace
      ? '可直接保存会议；如需验证目录写权限可按需测试写入。'
      : uncheckedUnknownSpace
        ? '可直接开始会议；如需确认目录权限可按需测试写入。'
        : disk.storage_status === 'low' || uncheckedLowSpace
          ? '可用磁盘空间不足 256 MB，请清理空间或另选目录。不会移动原有会议。'
          : '请检查磁盘连接和剩余空间，或另选目录。不会移动原有会议。'
  checks.push({
    id: 'storage',
    title: '会议保存',
    grade: diskGrade,
    code: diskCode,
    label: diskLabel,
    detail: diskDetail,
    action: '检查保存位置',
  })
  for (const id of ['model', 'search'] as const) {
    const result = services[id]
    const enabled =
      settings?.capabilities?.[id === 'model' ? 'model_enabled' : 'search_enabled'] ??
      (settings?.[id]?.enabled &&
        (id === 'model' ? settings.model?.api_key_configured : settings.search?.effective_key_configured))
    const issue = result?.status
    const ok = issue === 'saved'
    const failed = issue === 'M01' || issue === 'M02' || issue === 'S01'
    checks.push({
      id,
      title: id === 'model' ? '文字模型' : '网页查证',
      grade: ok ? 'pass' : failed || enabled || issue === 'testing' ? 'limited' : 'off',
      code: failed ? issue : ok ? 'OK' : enabled ? 'UNTESTED' : 'OFF',
      label: ok
        ? '测试通过'
        : issue === 'S01'
          ? '证据不足'
          : issue === 'M02'
            ? '服务暂不可用'
            : issue === 'M01'
              ? '检查配置'
              : issue === 'testing'
                ? '正在测试'
                : enabled
                  ? '已启用，未验证'
                  : '未启用',
      detail:
        issue === 'S01'
          ? '搜索未取得可引用原文，请检查来源和服务额度。'
          : issue === 'M02'
            ? '核对网络、限流或账户余额。不会自动重试计费请求，可先用本机转写。'
            : '可单独测试服务地址、模型和凭据。测试不会授权发送本场会议。',
      action: '配置和测试',
      at: result?.at,
      attempts: result?.attempts,
    })
  }
  const voices = evidence.speaker
  const available = native.speakerMemory?.diarizationAvailable
  const voicesPassed = speakerEnabled && available && !native.speakerMemory?.liveWarning && voices?.status === 'passed'
  checks.push({
    id: 'speaker',
    title: '发言人区分',
    grade: voicesPassed ? 'pass' : speakerEnabled ? 'limited' : 'off',
    code: !speakerEnabled
      ? 'OFF'
      : voicesPassed
        ? 'OK'
        : voices || !available || native.speakerMemory?.liveWarning
          ? 'P01'
          : 'UNTESTED',
    label: !speakerEnabled
      ? '未启用'
      : native.speakerMemory?.liveWarning
        ? '运行受限'
        : !available
          ? '缺少组件'
          : voicesPassed
            ? '样本已分为两组'
            : voices
              ? '未确认分人效果'
              : '已安装，未试分人',
    detail: '分人不影响普通转写。建档和跨会识别另行授权。',
    action: '发言人设置',
    at: voices?.at,
    attempts: voices?.attempts,
  })
  const memory = data.memory_status
  checks.push({
    id: 'memory',
    title: '会议记忆',
    grade: memory === 'available' ? 'pass' : memory === 'disabled' ? 'off' : 'limited',
    code: memory === 'available' ? 'OK' : memory === 'disabled' ? 'OFF' : 'R01',
    label: memory === 'available' ? '索引可读' : memory === 'disabled' ? '未启用' : '索引不可用',
    detail: '只读检查索引，不验证召回效果。保留原会议和记忆，可继续当前转写。',
    action: '记忆设置',
  })
  return checks.sort((a, b) => order[a.grade] - order[b.grade])
}

// Render only fixed diagnostics vocabulary. Never copy native details or service response strings.
export function safeReport(rows: Check[], build?: number) {
  const names: Record<CheckId, string> = {
    ...trackName,
    file: '录音文件',
    speech: '语音转写',
    storage: '会议保存',
    model: '文字模型',
    search: '网页查证',
    speaker: '发言人区分',
    host: '本机服务',
    memory: '会议记忆',
    recording: '上次收听',
  }
  const grades = { block: '待处理', limited: '受限', pass: '通过', off: '未启用' }
  return [
    'Vera 运行检查' + (Number.isSafeInteger(build) ? ' · build ' + build : ''),
    ...rows.map((row) =>
      [
        names[row.id],
        grades[row.grade],
        /^[ATMSFPHR]0[1-4]$/.test(row.code) ? row.code : '',
        row.attempts ? '重试 ' + (row.attempts - 1) : '',
      ]
        .filter(Boolean)
        .join(' · '),
    ),
  ].join('\n')
}
