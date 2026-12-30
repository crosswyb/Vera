import type {
  CapabilitiesInfo,
  DetectionTaskIssue,
  MeetingRecord,
  RecordingInfo,
  SpeechGapCause,
  TranscriptSegment,
} from './types'

export const LOCAL_SPEECH_PROVIDERS = new Set(['apple_local', 'qwen_local'])

export function isLocalSpeechProvider(provider?: string | null): boolean {
  return LOCAL_SPEECH_PROVIDERS.has(provider || 'apple_local')
}

export const SPEECH_PROVIDER_LABELS: Record<string, string> = {
  apple_local: 'Apple 中文识别',
  qwen_local: 'Qwen3-ASR',
  dashscope: '阿里云百炼',
  deepseek: 'DeepSeek 官方 ASR',
}

export const SPEECH_SOURCE_LABELS: Record<string, string> = {
  system: '电脑声音',
  microphone: '麦克风',
  both: '电脑声音＋麦克风',
  file: '选定的音频文件',
  manual: '手动补充',
}

export const SPEECH_GAP_REASONS: Record<string, string> = {
  system_sleep: '系统休眠导致本轮收听中断',
  device_changed: '音频设备切换导致本轮收听停止',
  route_interrupted: '音频设备切换期间有录音缺口',
  source_changed: '音源已变化，请重新确认云端转写',
  capture_overflow: '音频采集缓冲溢出导致收听中断',
  capture_failed: '音频设备采集异常停止',
  recording_failed: '本机录音写入异常停止',
  speech_input_overflow: '待转写的音频积压，识别已中断',
  speech_output_overflow: '转写结果积压，识别已中断',
  speech_model_unavailable: '语音识别模型不可用或启动失败',
  speech_recognition_failed: '语音识别返回错误',
  speech_start_failed: '本机语音识别启动失败',
  speech_finalization_failed: '语音识别无法保存最终文字',
  speech_finalization_incomplete: '末尾转写未完整保存',
  speech_finalization_interrupted: '停止时仍有音频未完成转写',
  speech_inactive: '语音识别意外停止',
  speech_input_failed: '无法向识别服务传入录音',
  speech_replay_window: '重连或切换服务时，部分音频超出可重放范围',
  speech_timeout: '语音服务响应超时',
  speech_authentication_failed: '语音服务鉴权失败',
  speech_quota_exhausted: '语音服务额度不足',
  speech_rate_limited: '语音服务请求受限',
  speech_service_unavailable: '语音服务暂不可用',
  speech_authorization_ended: '音频上传授权已撤回或到期',
  delivery_backlog: '转写记录积压，部分内容未能保存',
  delivery_incomplete: '部分转写未确认保存',
  connection: '语音服务连接中断',
}

export const DETECTION_ISSUE_LABELS: Record<string, string> = {
  missing_intent: '模型未补全问题标题或查证意图，可直接打开原问题核对或忽略',
  correction_changed_intent: '模型改动了原有查证方向，已被保护拦截；建议查看原问题或忽略',
  context_stale: '关联问题或会议上下文已更新，建议查看最新问题或忽略',
  question_version_stale: '关联问题版本已更新，请直接查看最新问题',
  question_not_found: '关联问题已不存在，可直接忽略',
  source_not_in_new_segment: '模型未定位到有效原话片段',
  quote_id_not_found: '模型引用的原话编号不匹配',
  quote_not_in_new_segment: '模型引用的原话与当前转写不一致',
  missing_external_fact: '缺少外部查证要点，未能自动补充',
  conflicting_target: '查证范围与目标冲突，建议手动核对',
  overlapping_proposal: '与已有查证问题高度重叠，避免重复创建',
  correction_count_mismatch: '模型返回数量不符合纠偏格式',
  invalid_envelope: '模型返回结构不完整',
  scan_incomplete: '单次识别条数达到上限，可重试补扫',
  interrupted: '上次识别被中断，可点击重试恢复',
  request_failed: '文字模型请求失败，请检查模型状态后重试',
  timeout: '文字模型响应超时，可点击重试',
}

export function formatDetectionIssues(issues?: DetectionTaskIssue[]): string {
  if (!issues || issues.length === 0) return ''
  const parts: string[] = []
  for (const issue of issues) {
    const label =
      (issue.code && DETECTION_ISSUE_LABELS[issue.code]) ||
      issue.message ||
      (issue.code ? `识别校验未通过（${issue.code}）` : '')
    if (label && !parts.includes(label)) {
      parts.push(label)
    }
  }
  return parts.join('；')
}

export function formatSpeechGapCause(cause: string | SpeechGapCause): string {
  if (typeof cause === 'string') return SPEECH_GAP_REASONS[cause] || cause
  const codeText = cause.code ? SPEECH_GAP_REASONS[cause.code] || cause.code : ''
  const detailText = cause.detail?.trim() || ''
  if (codeText && detailText && !detailText.includes(codeText)) {
    return `${codeText}：${detailText}`
  }
  return detailText || codeText || (cause.provider ? `${SPEECH_PROVIDER_LABELS[cause.provider] || cause.provider} 异常` : '')
}

export function safeURL(value?: string | null): URL | null {
  if (!value || typeof value !== 'string') return null
  try {
    const parsed = new URL(value)
    if (parsed.protocol === 'https:' || parsed.protocol === 'http:') return parsed
    return null
  } catch {
    return null
  }
}

export function formatTime(value?: string | number | null, full = false): string {
  if (value === undefined || value === null || value === '') return '时间未知'
  const date =
    typeof value === 'number'
      ? new Date(value > 1e12 ? value : value * 1000)
      : new Date(value)
  if (Number.isNaN(date.getTime())) return '时间未知'
  const pad = (n: number) => String(n).padStart(2, '0')
  const hm = `${pad(date.getHours())}:${pad(date.getMinutes())}`
  const hms = `${hm}:${pad(date.getSeconds())}`
  if (!full) {
    return `${pad(date.getMonth() + 1)}/${pad(date.getDate())} ${hm}`
  }
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${hms}`
}

export function formatShortClock(value?: string | number | null): string {
  if (value === undefined || value === null || value === '') return '--:--:--'
  const date =
    typeof value === 'number'
      ? new Date(value > 1e12 ? value : value * 1000)
      : new Date(value)
  if (Number.isNaN(date.getTime())) return '--:--:--'
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

/**
 * Delayed live ASR delivery preserves original speech timestamp (`occurred_at`).
 * Manual notes always use `received_at`.
 */
export function segmentTime(seg: Pick<TranscriptSegment, 'source' | 'occurred_at' | 'received_at'>): string | number | undefined {
  if (seg.source === 'system' || seg.source === 'microphone') {
    return seg.occurred_at ?? seg.received_at
  }
  return seg.received_at ?? seg.occurred_at
}

export function audioTime(ms?: number | null): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return '00:00'
  return meetingClock(Math.floor(ms / 1000))
}

export function meetingClock(seconds: number): string {
  const s = Math.max(0, Math.floor(Number.isFinite(seconds) ? seconds : 0))
  const hours = Math.floor(s / 3600)
  const mins = Math.floor((s % 3600) / 60)
  const secs = s % 60
  const pad = (n: number) => String(n).padStart(2, '0')
  if (hours > 0) return `${hours}:${pad(mins)}:${pad(secs)}`
  return `${pad(mins)}:${pad(secs)}`
}

export function meetingDurationText(seconds: number, detailed = false): string {
  const s = Math.max(0, Math.floor(Number.isFinite(seconds) ? seconds : 0))
  const hours = Math.floor(s / 3600)
  const mins = Math.floor((s % 3600) / 60)
  const secs = s % 60
  if (hours > 0) {
    if (detailed && secs > 0) return `${hours} 小时 ${mins} 分 ${secs} 秒`
    if (mins > 0) return `${hours} 小时 ${mins} 分`
    if (detailed && secs === 0) return `${hours} 小时`
    return `${hours} 小时`
  }
  if (mins > 0) {
    if (secs > 0) return `${mins} 分 ${secs} 秒`
    return `${mins} 分钟`
  }
  return `${secs} 秒`
}

export function formatDurationCompactZh(seconds?: number | null): string {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return ''
  const s = Math.max(0, Math.floor(seconds))
  if (s < 60) return `${s}秒`
  const hours = Math.floor(s / 3600)
  const mins = Math.floor((s % 3600) / 60)
  if (hours > 0) return `${hours}时${String(mins).padStart(2, '0')}分`
  return `${mins}分`
}

export function meetingRecordingDurationSeconds(meeting?: MeetingRecord | null): number | null {
  if (!meeting) return null
  if (typeof meeting.merged_audio?.duration_ms === 'number' && meeting.merged_audio.duration_ms > 0) {
    return Math.round(meeting.merged_audio.duration_ms / 1000)
  }
  if (typeof meeting.audio_import?.duration_ms === 'number' && meeting.audio_import.duration_ms > 0) {
    return Math.round(meeting.audio_import.duration_ms / 1000)
  }
  if (typeof meeting.duration_ms === 'number' && meeting.duration_ms > 0) {
    return Math.round(meeting.duration_ms / 1000)
  }
  const recs: RecordingInfo[] = Array.isArray(meeting.recordings) ? meeting.recordings : []
  if (!recs.length) return null
  // Deduplicate simultaneous dual-track captures sharing the same capture_epoch
  const byEpoch = new Map<string, number>()
  let orphanTotal = 0
  for (const r of recs) {
    const ms = typeof r.duration_ms === 'number' && r.duration_ms > 0 ? r.duration_ms : 0
    if (!ms) continue
    const epoch = r.capture_epoch || r.epoch
    if (epoch) {
      byEpoch.set(epoch, Math.max(byEpoch.get(epoch) ?? 0, ms))
    } else {
      orphanTotal += ms
    }
  }
  let totalMs = orphanTotal
  for (const ms of byEpoch.values()) totalMs += ms
  return totalMs > 0 ? Math.round(totalMs / 1000) : null
}

export interface MeetingDurationDisplay {
  live: boolean
  label: string
  detail: string
  seconds: number | null
}

export function meetingDurationInfo(
  meeting?: MeetingRecord | null,
  serverOffsetMs = 0,
  nowMs = Date.now(),
): MeetingDurationDisplay | null {
  if (!meeting) return null
  const isImport = meeting.input_kind === 'audio_file'
  if (isImport) {
    const audioSec = meetingRecordingDurationSeconds(meeting)
    if (audioSec !== null) {
      return {
        live: false,
        label: `音频时长 ${meetingDurationText(audioSec)}`,
        detail: `导入音频 · 时长 ${meetingDurationText(audioSec, true)}`,
        seconds: audioSec,
      }
    }
    return null
  }

  const createdAt = typeof meeting.created_at === 'number' ? meeting.created_at : null
  if (meeting.state === 'active' && createdAt !== null) {
    const serverNowSec = (nowMs - serverOffsetMs) / 1000
    const elapsed = Math.max(0, Math.floor(serverNowSec - createdAt))
    const clock = meetingClock(elapsed)
    return {
      live: true,
      label: `已进行 ${clock}`,
      detail: `开始于 ${formatTime(createdAt, true)} · 已进行 ${clock}`,
      seconds: elapsed,
    }
  }

  if (meeting.state === 'ended') {
    const endedAt = typeof meeting.ended_at === 'number' ? meeting.ended_at : null
    if (createdAt !== null && endedAt !== null && endedAt >= createdAt) {
      const secs = Math.max(0, Math.floor(endedAt - createdAt))
      return {
        live: false,
        label: `历时 ${meetingDurationText(secs)}`,
        detail: `开始于 ${formatTime(createdAt, true)} · 结束于 ${formatTime(endedAt, true)} · 历时 ${meetingDurationText(secs, true)}`,
        seconds: secs,
      }
    }
    const recSec = meetingRecordingDurationSeconds(meeting)
    if (recSec !== null) {
      return {
        live: false,
        label: `录音时长 ${meetingDurationText(recSec)}`,
        detail: `录音时长 ${meetingDurationText(recSec, true)}`,
        seconds: recSec,
      }
    }
  }
  return null
}

export function libraryCurrentMetaText(meeting: MeetingRecord, serverOffsetMs = 0, nowMs = Date.now()): string {
  const parts: string[] = []
  const info = meetingDurationInfo(meeting, serverOffsetMs, nowMs)
  if (info) parts.push(info.label)
  if (typeof meeting.question_count === 'number') parts.push(`${meeting.question_count} 个查证问题`)
  if (typeof meeting.updated_at === 'number') parts.push(`更新于 ${formatTime(meeting.updated_at)}`)
  return parts.join(' · ')
}

export type DiffToken = { type: 'equal' | 'add' | 'del'; text: string }

const MAX_MYERS_EDIT_DISTANCE = 1500

function isDiffWordCode(code: number): boolean {
  return (
    (code >= 48 && code <= 57) ||
    (code >= 65 && code <= 90) ||
    (code >= 97 && code <= 122) ||
    code === 46 ||
    code === 95 ||
    code === 45
  )
}

function isDiffSpaceCode(code: number): boolean {
  if (code === 32 || (code >= 9 && code <= 13)) return true
  if (code < 0x00a0) return false
  return (
    code === 0x00a0 ||
    code === 0x1680 ||
    (code >= 0x2000 && code <= 0x200a) ||
    code === 0x2028 ||
    code === 0x2029 ||
    code === 0x202f ||
    code === 0x205f ||
    code === 0x3000 ||
    code === 0xfeff
  )
}

function tokenizeDiffSlice(text: string): string[] {
  const out: string[] = []
  const len = text.length
  let i = 0
  while (i < len) {
    const code = text.charCodeAt(i)
    if (isDiffWordCode(code)) {
      let j = i + 1
      while (j < len && isDiffWordCode(text.charCodeAt(j))) j++
      out.push(text.slice(i, j))
      i = j
    } else if (isDiffSpaceCode(code)) {
      let j = i + 1
      while (j < len && isDiffSpaceCode(text.charCodeAt(j))) j++
      out.push(text.slice(i, j))
      i = j
    } else if (
      code >= 0xd800 &&
      code <= 0xdbff &&
      i + 1 < len &&
      text.charCodeAt(i + 1) >= 0xdc00 &&
      text.charCodeAt(i + 1) <= 0xdfff
    ) {
      out.push(text.slice(i, i + 2))
      i += 2
    } else {
      out.push(text[i])
      i++
    }
  }
  return out
}

function appendDiffToken(target: DiffToken[], type: DiffToken['type'], text: string): void {
  if (!text) return
  const prev = target[target.length - 1]
  if (prev && prev.type === type) prev.text += text
  else target.push({ type, text })
}

export function computeTextDiff(original: string, revised: string): DiffToken[] {
  if (original === revised) {
    return original.length > 0 ? [{ type: 'equal', text: original }] : []
  }
  if (original.length === 0) return [{ type: 'add', text: revised }]
  if (revised.length === 0) return [{ type: 'del', text: original }]

  const origLen = original.length
  const revLen = revised.length
  const minLen = Math.min(origLen, revLen)

  // Strip common prefix without splitting surrogate pairs or multi-char tokens (ASCII words / whitespace runs).
  let prefixLen = 0
  while (prefixLen < minLen && original.charCodeAt(prefixLen) === revised.charCodeAt(prefixLen)) {
    prefixLen++
  }
  if (prefixLen > 0) {
    const lastCode = original.charCodeAt(prefixLen - 1)
    if (lastCode >= 0xd800 && lastCode <= 0xdbff) {
      prefixLen--
    } else if (
      isDiffWordCode(lastCode) &&
      ((prefixLen < origLen && isDiffWordCode(original.charCodeAt(prefixLen))) ||
        (prefixLen < revLen && isDiffWordCode(revised.charCodeAt(prefixLen))))
    ) {
      while (prefixLen > 0 && isDiffWordCode(original.charCodeAt(prefixLen - 1))) {
        prefixLen--
      }
    } else if (
      isDiffSpaceCode(lastCode) &&
      ((prefixLen < origLen && isDiffSpaceCode(original.charCodeAt(prefixLen))) ||
        (prefixLen < revLen && isDiffSpaceCode(revised.charCodeAt(prefixLen))))
    ) {
      while (prefixLen > 0 && isDiffSpaceCode(original.charCodeAt(prefixLen - 1))) {
        prefixLen--
      }
    }
  }

  // Strip common suffix on the remaining tail with the same token/surrogate boundary guarantees.
  const maxSuffix = minLen - prefixLen
  let suffixLen = 0
  while (
    suffixLen < maxSuffix &&
    original.charCodeAt(origLen - 1 - suffixLen) === revised.charCodeAt(revLen - 1 - suffixLen)
  ) {
    suffixLen++
  }
  if (suffixLen > 0) {
    const origTailStart = origLen - suffixLen
    const revTailStart = revLen - suffixLen
    const firstCode = original.charCodeAt(origTailStart)
    if (firstCode >= 0xdc00 && firstCode <= 0xdfff) {
      suffixLen--
    } else if (
      isDiffWordCode(firstCode) &&
      ((origTailStart > prefixLen && isDiffWordCode(original.charCodeAt(origTailStart - 1))) ||
        (revTailStart > prefixLen && isDiffWordCode(revised.charCodeAt(revTailStart - 1))))
    ) {
      while (suffixLen > 0 && isDiffWordCode(original.charCodeAt(origLen - suffixLen))) {
        suffixLen--
      }
    } else if (
      isDiffSpaceCode(firstCode) &&
      ((origTailStart > prefixLen && isDiffSpaceCode(original.charCodeAt(origTailStart - 1))) ||
        (revTailStart > prefixLen && isDiffSpaceCode(revised.charCodeAt(revTailStart - 1))))
    ) {
      while (suffixLen > 0 && isDiffSpaceCode(original.charCodeAt(origLen - suffixLen))) {
        suffixLen--
      }
    }
  }

  const merged: DiffToken[] = []
  if (prefixLen > 0) {
    appendDiffToken(merged, 'equal', original.slice(0, prefixLen))
  }

  const origMid = original.slice(prefixLen, origLen - suffixLen)
  const revMid = revised.slice(prefixLen, revLen - suffixLen)

  if (origMid.length === 0) {
    appendDiffToken(merged, 'add', revMid)
  } else if (revMid.length === 0) {
    appendDiffToken(merged, 'del', origMid)
  } else {
    const a = tokenizeDiffSlice(origMid)
    const b = tokenizeDiffSlice(revMid)
    const n = a.length
    const m = b.length
    const maxD = Math.min(n + m, MAX_MYERS_EDIT_DISTANCE)
    const offset = maxD
    const v = new Int32Array(2 * maxD + 1)
    v.fill(-1)
    const trace: Int32Array[] = []
    let foundD = -1

    // Step d = 0: initial diagonal snake from (0, 0)
    let x0 = 0
    while (x0 < n && x0 < m && a[x0] === b[x0]) x0++
    v[offset] = x0
    trace.push(Int32Array.of(x0))
    if (x0 === n && x0 === m) {
      foundD = 0
    }

    // Bounded Myers O((N+M)D) search on the grid [0..n] x [0..m]
    for (let d = 1; d <= maxD && foundD < 0; d++) {
      const snap = new Int32Array(d + 1)
      snap.fill(-1)
      let kStart = -d
      if (kStart < -m) {
        kStart = -m
        if (((kStart + d) & 1) !== 0) kStart++
      }
      let kEnd = d
      if (kEnd > n) {
        kEnd = n
        if (((kEnd + d) & 1) !== 0) kEnd--
      }

      for (let k = kStart; k <= kEnd; k += 2) {
        const fromDownX = k < d && k + 1 <= n ? v[k + 1 + offset] : -1
        const fromRightX = k > -d && k - 1 >= -m ? v[k - 1 + offset] : -1
        const downValid = fromDownX >= 0 && fromDownX - (k + 1) < m
        const rightValid = fromRightX >= 0 && fromRightX < n

        if (!downValid && !rightValid) {
          v[k + offset] = -1
          continue
        }

        let x = !rightValid || (downValid && fromRightX < fromDownX) ? fromDownX : fromRightX + 1
        let y = x - k
        while (x < n && y < m && a[x] === b[y]) {
          x++
          y++
        }
        v[k + offset] = x
        snap[(k + d) >> 1] = x
        if (x === n && y === m) {
          foundD = d
          break
        }
      }
      trace.push(snap)
    }

    if (foundD < 0) {
      // Edit distance exceeds cap (two largely unrelated long texts): emit clean block replacement
      appendDiffToken(merged, 'del', origMid)
      appendDiffToken(merged, 'add', revMid)
    } else {
      const revOps: DiffToken[] = []
      let x = n
      let y = m
      for (let d = foundD; d >= 1; d--) {
        const k = x - y
        const prevSnap = trace[d - 1]
        const fromDownX = k < d && k + 1 <= n ? prevSnap[(k + d) >> 1] : -1
        const fromRightX = k > -d && k - 1 >= -m ? prevSnap[(k + d - 2) >> 1] : -1
        const downValid = fromDownX >= 0 && fromDownX - (k + 1) < m
        const rightValid = fromRightX >= 0 && fromRightX < n
        const chooseDown = !rightValid || (downValid && fromRightX < fromDownX)
        const prevK = chooseDown ? k + 1 : k - 1
        const prevX = chooseDown ? fromDownX : fromRightX
        const prevY = prevX - prevK

        while (x > prevX && y > prevY) {
          revOps.push({ type: 'equal', text: a[x - 1] })
          x--
          y--
        }
        if (chooseDown) {
          revOps.push({ type: 'add', text: b[prevY] })
        } else {
          revOps.push({ type: 'del', text: a[prevX] })
        }
        x = prevX
        y = prevY
      }
      while (x > 0 && y > 0) {
        revOps.push({ type: 'equal', text: a[x - 1] })
        x--
        y--
      }
      for (let i = revOps.length - 1; i >= 0; i--) {
        appendDiffToken(merged, revOps[i].type, revOps[i].text)
      }
    }
  }

  if (suffixLen > 0) {
    appendDiffToken(merged, 'equal', original.slice(origLen - suffixLen))
  }
  return merged
}

function hasStoppedSummary(summary?: MeetingRecord['summary']): boolean {
  return [summary?.state, summary?.error, summary?.error_code, summary?.failure_reason].includes('permission_revoked')
}

function hasUnknownSummary(summary?: MeetingRecord['summary'], state = summary?.state): boolean {
  return state === 'outcome_unknown' || (summary?.error_code || summary?.error) === 'outcome_unknown'
}

export function summaryFailureReason(summary?: MeetingRecord['summary']): string {
  if (!summary) return ''
  if (hasStoppedSummary(summary)) {
    return summary.state === 'completed' || summary.has_result
      ? '上次更新因授权变更而停止，已保留原纪要。'
      : '上次生成因授权变更而停止。'
  }
  const code = summary.error_code || summary.error
  if (hasUnknownSummary(summary)) {
    const status = summary.state === 'completed' ? '本次纪要更新结果未确认，已保留原纪要。'
      : `${summary.has_result ? '本次更新' : '本次生成'}结果未确认，已停止继续尝试。`
    return status + '重新生成会再次请求模型，可能重复计费。'
  }
  if (summary.failure_reason) return summary.failure_reason
  if (summary.state === 'completed' && code) return '本次纪要更新失败，已保留原纪要。'
  const map: Record<string, string> = {
    context_changed: '生成期间会议材料有变，未采用本次结果。',
    draft_changed: '生成期间纪要已修订，未采用本次结果。',
    save_failed: '新稿未通过本地保存核验，未切换版本。',
    model_contract_invalid: '新稿格式或依据未通过核验。',
    model_disabled: '文字模型未启用，无法生成纪要。',
    permission_denied: '本场会议未授权发送转写到文字模型。',
    empty_transcript: '尚无足够转写内容用于生成纪要。',
    timeout: '生成纪要等待模型超时，可重试。',
    invalid_output: '模型返回的纪要格式不符合契约，可重试生成。',
  }
  return (code && map[code]) || (summary.error && !/^[a-z_]+$/i.test(summary.error) ? summary.error : '')
}

export function summaryStateLabel(state?: string): string {
  const map: Record<string, string> = {
    ready: '已就绪 · 可逐段修订',
    completed: '已就绪 · 可逐段修订',
    done: '已就绪 · 可逐段修订',
    generating: '正在整理会议纪要…',
    updating: '正在更新会议纪要…',
    running: '正在整理会议纪要…',
    queued: '等待生成会议纪要…',
    failed: '纪要整理异常，可重试生成',
    error: '纪要整理异常，可重试生成',
    empty: '随会议进展整理，支持逐段修订',
    idle: '随会议进展整理，支持逐段修订',
    pending: '等待生成会议纪要…',
    permission_revoked: '纪要生成已停止',
    cancelled: '已停止整理纪要',
    outcome_unknown: '生成结果未知',
    local_only: '仅保留本地记录',
  }
  return (state && map[state]) || '随会议进展整理，支持逐段修订'
}

// The archived error describes the previous attempt, not the current grant.
// The currently configured recipient, not the historical state of a model job.
export function meetingModelActionAllowed(meeting: MeetingRecord, capabilities?: CapabilitiesInfo) {
  const grant = meeting.permissions
  const recipient = capabilities?.model_consent?.recipient_id
  return Boolean(meeting.mode !== 'demo' && capabilities?.model_enabled && grant?.model &&
    recipient && !grant.model_recipient_changed && grant.model_recipient === recipient)
}

// A legacy result stays on its existing reader until this meeting actually uses minutes.
export function usesMinutesDocument(meeting: MeetingRecord, capabilities?: CapabilitiesInfo) {
  const summary = meeting.summary
  if (summary?.document_revision || summary?.minutes_v2_revision) return true
  return !!capabilities?.minutes_v2 && (!!summary?.minutes_v2_requested || !summary?.has_result)
}

// A first upgrade can fail while a legacy file remains readable. Older
// reviewed meetings may also expose facts without an inline reading.
export function hasStandaloneMinutes(meeting: MeetingRecord, capabilities?: CapabilitiesInfo) {
  return usesMinutesDocument(meeting, capabilities) &&
    (!!meeting.summary?.document_revision || (!meeting.summary?.minutes_v2_revision && !meeting.summary?.has_result))
}

// Both the summary tab and the file card must use the live, scoped receipt.
export function summaryPresentation(meeting: MeetingRecord, capabilities?: CapabilitiesInfo) {
  const state = meeting.summary?.state || meeting.summary_state
  const stale = meeting.summary?.basis_stale === true
  const incomplete = meeting.summary?.incomplete === true
  const failure = [
    incomplete ? '无法确认原稿完整，请核对已保存文件。' : '',
    stale ? '转写已更正，原纪要依据待复核，不代表当前结论。' : '',
    summaryFailureReason(meeting.summary),
  ].join('')
  const existing = state === 'completed' || state === 'ready' || state === 'done' || meeting.summary?.has_result
  const stopped = state === 'permission_revoked' || state === 'cancelled' || hasStoppedSummary(meeting.summary)
  const pending = ['queued', 'pending', 'running', 'generating', 'updating'].includes(state ?? '')
  const grant = meeting.permissions
  const recipient = capabilities?.model_consent?.recipient_id
  const needsSettings = !capabilities?.model_enabled || !recipient
  if (meeting.mode === 'demo') {
    return {
      label: existing ? '已保留原纪要' : '示例会议未启用自动纪要',
      message: failure,
      action: null,
      confirmationKey: null,
    } as const
  }
  const allowed = meetingModelActionAllowed(meeting, capabilities)

  if (!allowed) {
    const instruction = needsSettings
      ? '请先在设置中确认文字模型。'
      : '请先确认本场文字模型授权。'
    return {
      label: existing ? '已保留原纪要' : stopped || pending ? '纪要生成已停止' : '尚未启用自动纪要',
      message: failure + instruction,
      action: needsSettings ? 'settings' : 'authorize',
      confirmationKey: null,
    } as const
  }
  if (incomplete) return { label: '原稿待核对', message: failure, action: null, confirmationKey: null } as const
  const canGenerate = !pending && meeting.state === 'ended'
  const summary = meeting.summary
  if (summary?.error === 'minutes_cancelled') {
    return {
      label: existing ? '已停止，保留原纪要' : '已停止整理纪要',
      message: '',
      action: null,
      confirmationKey: null,
    } as const
  }
  // Remount the shared action if the specific attempt, visible draft, or
  // authorized target changes. A confirmation belongs only to this snapshot.
  const confirmationKey = canGenerate && !stopped && hasUnknownSummary(summary, state)
    ? JSON.stringify([meeting.id, state, summary?.generation, summary?.version, summary?.visible_hash,
      summary?.latest_fingerprint, summary?.has_result, stale, grant?.model, grant?.model_recipient,
      grant?.updated_at, recipient])
    : null
  if (existing && summary?.has_result) {
    const label = pending ? '正在更新，显示上一版'
      : stopped ? '已停止，保留原纪要'
      : state === 'outcome_unknown' ? '更新结果未知，保留原纪要'
      : state === 'failed' ? '更新失败，保留原纪要'
      : stale ? '已保留原纪要 · 依据待复核' : summaryStateLabel(state)
    return { label, message: failure, action: canGenerate ? 'regenerate' : null, confirmationKey } as const
  }
  return {
    label: (stopped || failure) && existing ? '已保留原纪要' : summaryStateLabel(state),
    message: stopped ? (failure || '上次生成已停止。') + '请手动重试，系统不会自动重新发送。' : failure,
    action: !canGenerate ? null : stopped ? 'retry' : 'generate',
    confirmationKey,
  } as const
}

export function questionStateLabel(state?: string): string {
  const map: Record<string, string> = {
    candidate: '待确认',
    needs_approval: '待确认查证',
    needs_query: '待填检索词',
    waiting_dependency: '等待前置任务',
    needs_review: '待核查',
    backlog: '排队中',
    queued: '排队中',
    running: '查证中',
    searching: '检索中',
    synthesizing: '整理中',
    answered: '已完成',
    completed: '已完成',
    done: '已完成',
    insufficient: '证据不足',
    outcome_unknown: '结果待确认',
    superseded: '原话已更新',
    failed: '查证失败',
    cancelled: '已取消',
    paused: '已暂停',
  }
  return (state && Object.hasOwn(map, state) && map[state]) || '未知状态'
}

export function evidenceStateLabel(status?: string): string {
  const map: Record<string, string> = {
    supported: '有来源支持',
    mixed: '多方观点并存',
    insufficient: '证据不足',
    model_explanation: '模型解释 · 无外部来源',
    meeting_context: '基于本场发言',
  }
  return (status && map[status]) || ''
}

export function isActionableQuestion(state?: string): boolean {
  return [
    'candidate',
    'needs_approval',
    'needs_query',
    'needs_review',
    'failed',
    'outcome_unknown',
  ].includes(state || '')
}

export function isWorkingQuestion(state?: string): boolean {
  return ['backlog', 'queued', 'running', 'searching', 'synthesizing'].includes(state || '')
}

export function isDoneQuestion(state?: string): boolean {
  return ['answered', 'completed', 'done', 'insufficient', 'superseded', 'cancelled'].includes(
    state || '',
  )
}

export function formatBytes(bytes?: number): string {
  if (!bytes || !Number.isFinite(bytes)) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`
}
