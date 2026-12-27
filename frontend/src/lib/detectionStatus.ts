import type { DetectionFailure, DetectionRetry, MeetingSnapshot } from './types'

export interface DetectionStatus {
  label: string
  tone: 'neutral' | 'active' | 'warning' | 'danger'
  notice?: string
  retry?: boolean
  permission?: 'disabled' | 'changed' | 'missing'
}

// Diagnostic strings can contain provider text. Only render locally defined copy.
function cause(detail?: DetectionFailure | null, fallback?: string | null): string {
  if (detail?.provider_code === 'insufficient_quota') return '模型服务额度不足，请检查账户额度。'
  switch (detail?.http_status) {
    case 401: return '模型服务认证失败，请检查凭据。'
    case 403: return '模型服务拒绝访问，请检查访问权限。'
    case 404: return '未找到模型或接口，请检查模型设置。'
    case 429: return '模型服务限制了请求，请检查请求频率和账户额度。'
    case 408: case 504: return '模型服务响应超时，未收到完整结果。'
    case 500: case 502: case 503: return '模型服务暂时不可用。'
  }
  switch (detail?.code || fallback) {
    case 'budget_exhausted': return '已达到本机调用上限，请检查调用设置。'
    case 'continuation_no_progress': case 'continuation_limit': return '这批发言未能处理完，请先核对转写。'
    case 'model_contract_invalid': case 'invalid_output': return '模型结果未通过校验，请检查模型设置。'
    case 'read_timeout': case 'response_deadline': case 'request_timeout': return '等待响应超时，未收到完整结果。'
    case 'output_incomplete': case 'connection_interrupted': return '未收到完整结果。'
    case 'tls_handshake_interrupted': return '建立安全连接时中断，请检查网络和模型服务。'
    case 'tls_error': case 'tls_handshake_timeout': return '安全连接异常，请检查网络和证书。'
    case 'dns_error': case 'connection_refused': case 'network_unreachable': case 'proxy_error':
    case 'connection_error': case 'connect_timeout': return '无法连接模型服务，请检查网络和服务地址。'
    case 'local_save_failed': return '本机保存失败，请检查可用空间和目录权限。'
    case 'permission_revoked': return '本场授权已变更，请检查授权。'
    case 'context_invalid': return '发言或任务状态已更新。'
    case 'unknown_outcome': case 'outcome_unknown': return '上次识别结果未确认。'
    default: return '请确认模型服务状态。'
  }
}

function attempt(retry: DetectionRetry) {
  const { attempts: n, max_attempts: max } = retry
  return n && max && Number.isSafeInteger(n) && Number.isSafeInteger(max) && n >= 1 && n <= max
    ? `（第 ${n}/${max} 次）` : ''
}

const unknown: DetectionStatus = { label: '问题识别状态待确认', tone: 'neutral' }

// This concerns new speech only, not recording, transcription or an existing answer.
export function detectionStatus(snapshot: MeetingSnapshot | null, stale = false, confirming = false): DetectionStatus {
  if (!snapshot || stale) return unknown
  if (confirming) return { label: '正在确认识别状态', tone: 'neutral' }
  const { meeting: m, capabilities } = snapshot
  const ended = m.state === 'ended'
  if (!ended && m.state !== 'active') return unknown
  const demo = m.data_scope === 'synthetic' && m.mode === 'demo'
  let permission: DetectionStatus['permission']
  if (!demo) {
    if (capabilities?.model_enabled === false) permission = 'disabled'
    else if (m.permissions?.model_recipient_changed === true) permission = 'changed'
    else if (m.permissions?.model === false) permission = 'missing'
  }
  if (m.research_paused === true) {
    return { label: '自动查证已暂停', tone: 'neutral', permission }
  }
  if (permission) {
    const label = permission === 'disabled' ? '问题识别未启用' : '问题识别待授权'
    return { label, tone: 'warning', permission }
  }

  const state = m.coordinator_state
  const primary = m.coordinator_retry
  const service = m.detection_service_retry
  const authorized = demo || (m.mode === 'live' && capabilities?.model_enabled === true &&
    (m.data_scope === 'real' || m.data_scope === 'synthetic') && m.permissions?.model === true &&
    (m.permissions.model_recipient_changed === undefined || m.permissions.model_recipient_changed === false))
  const ready = authorized && m.research_paused === false
  const known = !!state && ['idle', 'pending', 'running', 'retry_wait', 'failed', 'outcome_unknown'].includes(state)
  const validRetries = (primary == null || ['running', 'scheduled', 'exhausted'].includes(primary.state ?? '')) &&
    (service == null || service.state === 'scheduled' || service.state === 'exhausted')
  const terminal = state === 'failed' || state === 'outcome_unknown'
  // Ending or recovering a meeting resets the primary state to idle, but
  // preserves the failure. Explicitly resuming does not clear that failure.
  const primaryError = typeof m.coordinator_error === 'string' && !!m.coordinator_error
  const unresolved = state === 'idle' && primaryError
  // A service incident blocks new batches even when the primary lane is pending.
  if (service?.state === 'exhausted' || terminal || unresolved) {
    const reason = service?.state === 'exhausted'
      ? cause(m.detection_service_error)
      : cause(m.coordinator_error_details, m.coordinator_error || state)
    // Only coordinator_state owns the active claim. A permission change can
    // reset it to pending and leave obsolete retry metadata marked running.
    // A primary error also blocks the service lane even past its scheduled time.
    const canReset = terminal || primaryError ||
      (!!m.detection_service_error && typeof m.detection_service_error === 'object' &&
        !Array.isArray(m.detection_service_error) && Object.keys(m.detection_service_error).length > 0)
    const serviceWaiting = service?.state === 'scheduled' && !primaryError
    const retry = ready && known && validRetries && canReset && state !== 'running' && !serviceWaiting
    return {
      label: '问题识别已中断', tone: 'danger', retry,
      notice: `新发言的问题识别已中断。${reason}${retry ? '确认后可手动重试。' : ''}`,
    }
  }

  if (!ready || !known || !validRetries) return unknown
  if (service?.state === 'scheduled') {
    return {
      label: '问题识别等待恢复', tone: 'warning',
      notice: `${cause(m.detection_service_error)}新发言的问题识别正在等待服务恢复。`,
    }
  }
  if (m.detection_service_error != null || primary?.state === 'exhausted') return unknown
  if (state === 'running' && primary?.state === 'running') {
    return {
      label: '正在重试问题识别', tone: 'warning',
      notice: `正在重试问题识别${attempt(primary)}，请等待本次结果。`,
    }
  }
  if ((state === 'retry_wait' || state === 'pending') && primary?.state === 'scheduled') {
    return {
      label: '问题识别等待重试', tone: 'warning',
      notice: `${cause(m.coordinator_error_details, m.coordinator_error)}正在等待自动重试${attempt(primary)}。`,
    }
  }
  if (primary != null || m.coordinator_error != null || m.coordinator_error_details != null ||
      m.coordinator_error_message != null) return unknown
  if (demo) return { label: '示例模式', tone: 'neutral' }
  if (state === 'idle') return { label: '问题识别待命', tone: 'neutral' }
  if (state === 'pending') return { label: '等待问题识别', tone: 'neutral' }
  if (state === 'running') return { label: '正在识别问题', tone: ended ? 'neutral' : 'active' }
  return unknown
}
