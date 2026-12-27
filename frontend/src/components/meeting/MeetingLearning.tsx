import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError } from '../../lib/api'
import type { LocalApi } from './LocalMeetingMaterials'

const labels = {
  unauthorized: '未启用或本场未获当前学习授权',
  needs_source_authorization: '已取消排除，等待本场授权',
  unknown: '本场没有可核实的学习结果',
  waiting_live: '等待进行中的会议或导入结束',
  queued: '已排队，尚未开始处理',
  preparing: '正在准备，尚未发送',
  running: '正在处理',
  paused: '学习队列已暂停',
  outcome_unknown: '上次结果未确认，不会自动重发',
  failed: '上次学习失败',
  empty: '已完成，本轮未关联记忆',
  historical: '旧版已完成',
  done: '已完成',
}

type Receipt = {
  state: keyof typeof labels
  published?: number
  initial_failure?: 'outcome_unknown' | 'failed'
  previous_attempt_outcome?: 'outcome_unknown' | 'failed'
  previous_recipient_outcome?: 'outcome_unknown' | 'failed'
  previous_completed?: boolean
  paused?: boolean
  source_changed?: boolean
  authorization_changed?: boolean
  restart_required?: boolean
  requires_source_authorization?: boolean
  source_authorization_reason?: 'legacy_unrecorded'
  retry_token?: string
  recipient_name?: string
  recipient_interface?: string
  uses_archive?: boolean
}

// Remount for each meeting and authorization context. A stale response cannot
// populate the next meeting or turn a refresh into a repeat submission.
export function MeetingLearning({ api, meetingId }: { api: LocalApi; meetingId: string }) {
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
    const controller = new AbortController()
    pending.current = controller
    setRefreshNote(previous !== undefined ? '正在刷新…' : '')
    setBusy(true)
    setConfirm(false)
    setAgreed(false)
    try {
      const data = await api<Receipt>(token ? path + '/retry' : path, {
        signal: controller.signal,
        fresh: true,
        ...(token ? { method: 'POST', body: { retry_token: token, confirm_resend: true } } : {}),
      })
      if (controller.signal.aborted) return
      if (!data || !Object.hasOwn(labels, data.state)) throw new Error()
      setReceipt(data)
      if (previous !== undefined) {
        setRefreshNote(JSON.stringify(previous) === JSON.stringify(data)
          ? '已刷新，状态未变' : '学习状态已更新')
      }
      setError('')
    } catch (reason) {
      if (!controller.signal.aborted) {
        setRefreshNote('')
        setReceipt(null)
        if (reason instanceof ApiError && [403, 404, 409].includes(reason.status)) {
          setError('学习状态、依据或授权已变化，请刷新后确认。')
        } else {
          setError(token ? '重试是否提交未确认，请先刷新状态，不要重复发送。' : '暂时无法读取本场学习状态。')
        }
      }
    } finally {
      if (pending.current === controller) {
        pending.current = null
        setBusy(false)
      }
    }
  }, [api, path])

  useEffect(() => {
    void request()
    return () => {
      pending.current?.abort()
      pending.current = null
    }
  }, [request])

  useEffect(() => {
    if (busy || !refreshNote) return
    const timer = window.setTimeout(() => setRefreshNote(''), 2500)
    return () => window.clearTimeout(timer)
  }, [busy, refreshNote])

  useEffect(() => {
    if (busy || !receipt || !['waiting_live', 'queued', 'preparing', 'running'].includes(receipt.state)) return
    const timer = window.setTimeout(() => void request(), 3000)
    return () => window.clearTimeout(timer)
  }, [busy, request, receipt])

  if (!receipt && !error) return null
  const retry = receipt?.recipient_interface && typeof receipt.uses_archive === 'boolean'
    ? receipt.retry_token : undefined
  const restart = Boolean(retry && receipt?.restart_required)
  const legacyScope = receipt?.source_authorization_reason === 'legacy_unrecorded'
  const warning = error || receipt?.state === 'failed' || receipt?.state === 'outcome_unknown'
  const button = 'mac-btn-secondary !h-7 !px-3 text-[12px] shrink-0'
  return (
    <div className="flex flex-wrap items-center gap-2 text-[12.5px] px-1">
      <span role="status" className={warning ? 'text-[var(--warning)]' : 'text-[var(--muted)]'}>
        会后记忆 · {receipt?.state === 'historical'
          ? `${receipt.published ? `旧版曾关联 ${receipt.published} 条记忆` : '旧版未关联记忆'}，依据已变化，当前版本暂无可核实结果`
          : error || (legacyScope ? '升级前的学习授权未能核实' : (receipt && labels[receipt.state]))}
        {receipt?.state === 'done' && typeof receipt.published === 'number' && `，本轮关联 ${receipt.published} 条记忆`}
        {receipt?.initial_failure && (receipt.initial_failure === 'outcome_unknown' ? '（首次自动学习结果未确认）' : '（首次自动学习失败）')}
        {receipt?.previous_attempt_outcome && (receipt.previous_attempt_outcome === 'outcome_unknown'
          ? '（上一轮学习结果未确认）' : '（上一轮学习失败）')}
        {receipt?.previous_recipient_outcome && (receipt.previous_recipient_outcome === 'outcome_unknown'
          ? '（旧接收方结果未确认）' : '（旧接收方学习失败）')}
        {receipt?.paused && '，请先在设置中恢复学习队列'}
        {receipt?.state === 'unknown' && !retry && !receipt.paused && '，请在记忆设置中核对本场授权和定稿转写'}
        {receipt?.authorization_changed && '，之前确认的重试已停止，请重新核对授权'}
        {receipt?.source_changed && (restart
          ? '，学习依据已变化，可核对当前范围后重新学习'
          : '，学习依据已变化，请在记忆设置中核对')}
        {receipt?.previous_completed && '（曾完成旧版学习，不代表本场当前已授权）'}
        {receipt?.requires_source_authorization && (legacyScope ? '，需核对本场范围后单独授权' : '，取消排除没有授权发送本场资料')}
      </span>
      {retry && receipt && confirm ? (
        <>
          <span className="w-full text-[var(--text)] break-all">
            {receipt.state === 'unknown' && '无法核实上次学习结果，重新发送可能重复计费。'}
            {receipt.state === 'outcome_unknown' && '上次结果未确认。'}
            {restart && (receipt.state === 'needs_source_authorization'
              ? '仅按本次核对的范围学习，不恢复以前的资料授权。'
              : '将按当前范围从头学习，不使用上次未完成的内容。')}
            {receipt.requires_source_authorization
              ? '本次确认才会向'
              : '将重新向已授权的'}「{receipt.recipient_name}」接口 {receipt.recipient_interface} 发送本场日期、
            {receipt.requires_source_authorization ? '当前范围内的转写' : '已授权的转写'}
            {receipt.uses_archive && '、纪要线索、人工修订和查证引文'}，不重新生成纪要。
          </span>
          <label className="inline-flex items-center gap-1.5 text-[var(--text)]">
            <input type="checkbox" checked={agreed} onChange={e => setAgreed(e.target.checked)} />
            {receipt.requires_source_authorization ? '我同意授权上述接口接收本场列明的内容' : '我同意向上述接口重新发送本场列明的内容'}
          </label>
          <button type="button" className={button} onClick={() => { setConfirm(false); setAgreed(false) }}>取消</button>
          <button type="button" className={button} disabled={busy || !agreed} onClick={() => agreed && void request(retry)}>{restart ? '确认重新学习' : '确认重试'}</button>
        </>
      ) : (
        <>
          {retry && <button type="button" className={button} disabled={busy} onClick={() => setConfirm(true)}>
            {receipt?.state === 'unknown' ? '重新学习' : restart ? '核对当前学习范围' : '重试本场学习'}
          </button>}
          <button type="button" className="h-7 px-1 text-[var(--accent-ink)] text-xs cursor-pointer hover:underline disabled:opacity-50" disabled={busy} onClick={() => void request(undefined, receipt)}>刷新学习状态</button>
          {refreshNote && <span role="status" className="text-[var(--muted)]">{refreshNote}</span>}
        </>
      )}
    </div>
  )
}
