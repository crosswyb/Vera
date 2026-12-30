import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError } from '../../lib/api'
import type { LocalApi } from './LocalMeetingMaterials'

const labels = {
  unauthorized: '未启用或本场未获当前学习授权', needs_source_authorization: '已取消排除，等待本场授权',
  unknown: '本场没有可核实的学习结果', waiting_live: '等待进行中的会议或导入结束',
  queued: '已排队，尚未开始处理', preparing: '正在准备，尚未发送', running: '正在处理',
  paused: '学习队列已暂停', outcome_unknown: '上次结果未确认，不会自动重发', failed: '上次学习失败',
  empty: '已完成，本轮未关联记忆', historical: '旧版已完成', done: '已完成',
}
type Outcome = 'outcome_unknown' | 'failed'
type Receipt = {
  state: keyof typeof labels; published?: number; paused?: boolean; source_changed?: boolean
  initial_failure?: Outcome; previous_attempt_outcome?: Outcome; previous_recipient_outcome?: Outcome
  previous_completed?: boolean; authorization_changed?: boolean; restart_required?: boolean
  requires_source_authorization?: boolean; source_authorization_reason?: 'legacy_unrecorded'
  retry_token?: string; recipient_name?: string; recipient_interface?: string; uses_archive?: boolean
}

function summarize(r: Receipt | null, err: string, restart: boolean): string {
  if (err || !r) return err
  const legacy = r.source_authorization_reason === 'legacy_unrecorded'
  const out = [r.state === 'historical'
    ? `${r.published ? `旧版曾关联 ${r.published} 条记忆` : '旧版未关联记忆'}，依据已变化，当前版本暂无可核实结果`
    : legacy ? '升级前的学习授权未能核实' : labels[r.state]]
  if (r.state === 'done' && typeof r.published === 'number') out.push(`，本轮关联 ${r.published} 条记忆`)
  if (r.initial_failure) out.push(r.initial_failure === 'outcome_unknown' ? '（首次自动学习结果未确认）' : '（首次自动学习失败）')
  if (r.previous_attempt_outcome) out.push(r.previous_attempt_outcome === 'outcome_unknown' ? '（上一轮学习结果未确认）' : '（上一轮学习失败）')
  if (r.previous_recipient_outcome) out.push(r.previous_recipient_outcome === 'outcome_unknown' ? '（旧接收方结果未确认）' : '（旧接收方学习失败）')
  if (r.paused) out.push('，请先在设置中恢复学习队列')
  if (r.state === 'unknown' && !r.retry_token && !r.paused) out.push('，请在记忆设置中核对本场授权和定稿转写')
  if (r.authorization_changed) out.push('，之前确认的重试已停止，请重新核对授权')
  if (r.source_changed) out.push(restart ? '，学习依据已变化，可核对当前范围后重新学习' : '，学习依据已变化，请在记忆设置中核对')
  if (r.previous_completed) out.push('（曾完成旧版学习，不代表本场当前已授权）')
  if (r.requires_source_authorization) out.push(legacy ? '，需核对本场范围后单独授权' : '，取消排除没有授权发送本场资料')
  return out.join('')
}

// Compact owner-only meeting-learning notice (<=120 lines, M17).
export function MeetingLearning({ api, meetingId, displayShared = false }: {
  api: LocalApi; meetingId: string; displayShared?: boolean
}) {
  const path = '/live/v2/meetings/' + encodeURIComponent(meetingId) + '/memory-learning'
  const pending = useRef<AbortController | null>(null)
  const [receipt, setReceipt] = useState<Receipt | null>(null)
  const [confirm, setConfirm] = useState(false)
  const [agreed, setAgreed] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [refreshNote, setRefreshNote] = useState('')

  const request = useCallback(async (token?: string, previous?: Receipt | null) => {
    if (pending.current) return
    const ctrl = new AbortController()
    pending.current = ctrl
    setRefreshNote(previous !== undefined ? '正在刷新…' : '')
    setBusy(true); setConfirm(false); setAgreed(false)
    try {
      const data = await api<Receipt>(token ? path + '/retry' : path, {
        signal: ctrl.signal, fresh: true,
        ...(token ? { method: 'POST', body: { retry_token: token, confirm_resend: true } } : {}),
      })
      if (ctrl.signal.aborted) return
      if (!data || !Object.hasOwn(labels, data.state)) throw new Error()
      setReceipt(data); setError('')
      if (previous !== undefined) setRefreshNote(JSON.stringify(previous) === JSON.stringify(data) ? '已刷新，状态未变' : '学习状态已更新')
    } catch (reason) {
      if (!ctrl.signal.aborted) {
        setRefreshNote(''); setReceipt(null)
        setError(reason instanceof ApiError && [403, 404, 409].includes(reason.status)
          ? '学习状态、依据或授权已变化，请刷新后确认。'
          : token ? '重试是否提交未确认，请先刷新状态，不要重复发送。' : '暂时无法读取本场学习状态。')
      }
    } finally {
      if (pending.current === ctrl) { pending.current = null; setBusy(false) }
    }
  }, [api, path])

  useEffect(() => { if (!displayShared) void request(); return () => { pending.current?.abort(); pending.current = null } }, [request, displayShared])
  useEffect(() => { if (!busy && refreshNote) { const t = window.setTimeout(() => setRefreshNote(''), 2500); return () => window.clearTimeout(t) } }, [busy, refreshNote])
  useEffect(() => {
    const st = receipt?.state
    if (displayShared || busy || !st || !['waiting_live', 'queued', 'preparing', 'running'].includes(st)) return
    const t = window.setTimeout(() => void request(), 3000)
    return () => window.clearTimeout(t)
  }, [displayShared, busy, request, receipt?.state])

  if (displayShared || (!receipt && !error)) return null
  const retry = receipt?.recipient_interface && typeof receipt.uses_archive === 'boolean' ? receipt.retry_token : undefined
  const restart = Boolean(retry && receipt?.restart_required)
  const warn = Boolean(error || receipt?.state === 'failed' || receipt?.state === 'outcome_unknown')
  return (
    <div className="flex flex-wrap items-center gap-2 text-[12.5px] px-1">
      <span role="status" className={warn ? 'text-[var(--warning)]' : 'text-[var(--muted)]'}>会后记忆 · {summarize(receipt, error, restart)}</span>
      {retry && receipt && confirm ? <>
        <span className="w-full text-[var(--text)] break-all">
          {receipt.state === 'unknown' && '无法核实上次学习结果，重新发送可能重复计费。'}{receipt.state === 'outcome_unknown' && '上次结果未确认。'}
          {restart && (receipt.state === 'needs_source_authorization' ? '仅按本次核对的范围学习，不恢复以前的资料授权。' : '将按当前范围从头学习，不使用上次未完成的内容。')}
          {receipt.requires_source_authorization ? '本次确认才会向' : '将重新向已授权的'}「{receipt.recipient_name}」接口 {receipt.recipient_interface} 发送本场日期、
          {receipt.requires_source_authorization ? '当前范围内的转写' : '已授权的转写'}{receipt.uses_archive && '、纪要线索、人工修订和查证引文'}，不重新生成纪要。
        </span>
        <label className="inline-flex items-center gap-1.5 text-[var(--text)]">
          <input type="checkbox" checked={agreed} onChange={e => setAgreed(e.target.checked)} />
          {receipt.requires_source_authorization ? '我同意授权上述接口接收本场列明的内容' : '我同意向上述接口重新发送本场列明的内容'}
        </label>
        <button type="button" className="mac-btn-secondary shrink-0" onClick={() => { setConfirm(false); setAgreed(false) }}>取消</button>
        <button type="button" className="mac-btn-primary shrink-0" disabled={busy || !agreed} onClick={() => agreed && void request(retry)}>{restart ? '确认重新学习' : '确认重试'}</button>
      </> : <>
        {retry && <button type="button" className="mac-btn-secondary shrink-0" disabled={busy} onClick={() => setConfirm(true)}>{receipt?.state === 'unknown' ? '重新学习' : restart ? '核对当前学习范围' : '重试本场学习'}</button>}
        <button type="button" className="mac-btn-ghost text-[var(--accent-ink)] text-xs shrink-0" disabled={busy} onClick={() => void request(undefined, receipt)}>刷新学习状态</button>
        {refreshNote && <span role="status" className="text-[var(--muted)]">{refreshNote}</span>}
      </>}
    </div>
  )
}
