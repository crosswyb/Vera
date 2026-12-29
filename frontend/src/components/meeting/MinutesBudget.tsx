import { useEffect, useId, useRef, useState } from 'react'
import type { LocalApi } from './LocalMeetingMaterials'
import { message } from '../../lib/vaultTypes'
import { formatTime } from '../../lib/format'
import type { MeetingRecord } from '../../lib/types'
import { LazyDetails } from '../common/LazyDetails'

type Currency = 'CNY' | 'USD'
type Snapshot = {
  revision: number
  model: string
  currency: Currency
  limit: string | null
  input_per_million: string | null
  output_per_million: string | null
  usage_cost: string | null
  uncertain_hold: string | null
  unpriced_calls: number
  estimate: string | null
  paused_reason?: string | null
}
const decimal = /^(?:0|[1-9][0-9]{0,6})(?:\.[0-9]{1,6})?$/
const valid = (amount: string) => !amount.trim() || decimal.test(amount.trim())
const value = (amount: string) => amount.trim() || null

export function MinutesBudgetSettings({ api, meetings, meetingId, focus = false }: {
  api: LocalApi
  meetings: MeetingRecord[]
  meetingId?: string
  focus?: boolean
}) {
  const [chosen, setChosen] = useState(meetingId ?? '')
  const eligible = meetings.filter(m => m.state === 'ended' && m.mode !== 'demo')
  const current = eligible.find(m => m.id === chosen)
  if (!eligible.length) return null
  return (
    <LazyDetails defaultOpen={focus} className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] p-5"
      summary="纪要预算与用量" summaryClassName="cursor-pointer text-[14px] font-medium text-[var(--text)]">
      {() => (
        <div className="mt-4 space-y-4 text-[13px] text-[var(--body-ink)]">
          <label className="flex items-center justify-between gap-4">
            <span className="shrink-0">会议</span>
            <select className="vera-select min-w-0 max-w-[75%]" value={current?.id ?? ''}
              onChange={e => setChosen(e.target.value)}>
              <option value="">选择一场已结束的会议</option>
              {eligible.map(m => (
                <option value={m.id} key={m.id}>{m.title} · {formatTime(m.created_at)}</option>
              ))}
            </select>
          </label>
          {current && <BudgetEditor key={current.id} api={api} base={'/live/v2/meetings/' + encodeURIComponent(current.id)} />}
        </div>
      )}
    </LazyDetails>
  )
}

type BudgetProps = { api: LocalApi; base: string }

function BudgetEditor({ api, base }: BudgetProps) {
  const [snap, setSnap] = useState<Snapshot | null>(null)
  const [currency, setCurrency] = useState<Currency>('CNY')
  const [limit, setLimit] = useState('')
  const [inPrice, setInPrice] = useState('')
  const [outPrice, setOutPrice] = useState('')
  const [status, setStatus] = useState('')
  const [busy, setBusy] = useState(false)
  const fieldPrefix = useId()
  const active = useRef<AbortController | null>(null)
  const dirty = snap && (snap.currency !== currency || limit !== (snap.limit ?? '') ||
    inPrice !== (snap.input_per_million ?? '') || outPrice !== (snap.output_per_million ?? ''))
  const validAmounts = [limit, inPrice, outPrice].every(valid)
  const money = (x: string | null) => x == null ? '未知' : snap!.currency + ' ' + x

  async function load(save = false) {
    if (active.current || (save && (!snap || !validAmounts))) return
    const ctrl = new AbortController()
    active.current = ctrl
    setBusy(true)
    setStatus('')
    try {
      const d = await api<Snapshot>(base + '/minutes/budget', {
        ...(save ? {
          method: 'PUT' as const,
          body: { expected_revision: snap!.revision, currency, limit: value(limit),
            input_per_million: value(inPrice), output_per_million: value(outPrice) },
        } : { fresh: true, signal: ctrl.signal }),
      })
      if (ctrl.signal.aborted) return
      if (!Number.isInteger(d.revision) || !['CNY', 'USD'].includes(d.currency)) {
        throw Error('未收到可核对的预算版本。')
      }
      setSnap(d)
      setCurrency(d.currency)
      setLimit(d.limit ?? '')
      setInPrice(d.input_per_million ?? '')
      setOutPrice(d.output_per_million ?? '')
      if (save) setStatus('预算已保存。未启动或恢复模型调用。')
    } catch (error) {
      if (ctrl.signal.aborted) return
      if (!save) setSnap(null)
      setStatus(message(error) + '。未启动生成，也未确认保存。')
    } finally {
      if (active.current === ctrl) {
        active.current = null
        setBusy(false)
      }
    }
  }

  useEffect(() => {
    void load()
    return () => {
      active.current?.abort()
      active.current = null
    }
  }, [api, base])

  return <div className="space-y-3">
    {busy && !snap && <p>正在读取本机预算记录…</p>}
    {snap && <>
      <p>{snap.model || '模型未确定'} · 费用按返回的用量和费率估算，实际以供应商账单为准。</p>
      <div className="space-y-1 text-[var(--muted)]">
        <p>已计费用 {money(snap.usage_cost)}　待确认预留 {money(snap.uncertain_hold)}</p>
        <p>本次预计费用（不含额外复核或重试） {money(snap.estimate)}</p>
        {snap.unpriced_calls > 0 && <p>另有 {snap.unpriced_calls} 次未定价调用，未知不等于免费。</p>}
      </div>
      {snap.paused_reason && <p role="status">已暂停。{snap.paused_reason} 核对后可主动继续。</p>}
      <fieldset disabled={busy} className="space-y-2">
        <legend className="sr-only">本场设置</legend>
        <label className="flex justify-between items-center gap-3">币种
          <select className="vera-select !w-40" value={currency} onChange={e => setCurrency(e.target.value as Currency)}>
            <option value="CNY">人民币 CNY</option><option value="USD">美元 USD</option>
          </select>
        </label>
        {([['本场费用上限', limit, setLimit], ['每百万输入 token 费率', inPrice, setInPrice],
          ['每百万输出 token 费率', outPrice, setOutPrice]] as const).map(([label, val, change], index) => {
          const id = `${fieldPrefix}-${index}`
          const invalid = !valid(val)
          return (
            <div key={label} className="flex justify-between items-center gap-3">
              <div>
                <label htmlFor={id}>{label}</label>
                {invalid && <p id={id + '-error'} role="alert" className="text-[12px] text-[var(--danger)]">
                  请填非负数，最多七位整数、六位小数，不用逗号或指数。
                </p>}
              </div>
              <input id={id} inputMode="decimal" maxLength={14} className="vera-field !w-40 shrink-0"
                value={val} placeholder="未设置" aria-invalid={invalid}
                aria-describedby={invalid ? id + '-error' : undefined}
                onChange={e => change(e.target.value)} />
            </div>
          )
        })}
        <p className="text-[12px] text-[var(--muted)]">留空表示未设上限或费率未知。填 0 按零计算。</p>
        {snap.limit != null && !limit.trim() && <p>清空后，本场不再以原费用上限拦截后续生成。</p>}
        <button className="mac-btn-primary" disabled={!dirty || !validAmounts} onClick={() => void load(true)}>
          只保存预算，不启动生成
        </button>
      </fieldset>
    </>}
    {status && <p role="status">{status}</p>}
    <button className="mac-btn-secondary" disabled={busy} onClick={() => void load()}>
      {dirty ? '放弃本页草稿，重新读取预算' : '刷新预算记录'}
    </button>
  </div>
}
