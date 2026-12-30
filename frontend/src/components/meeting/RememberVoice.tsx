import { useEffect, useState } from 'react'

export type VoiceDays = 30 | 90 | 180 | 365

export function useVoiceConsent(scope: string) {
  const [days, setDays] = useState<VoiceDays>(180)
  const [accepted, setAccepted] = useState('')
  useEffect(() => setAccepted(''), [scope, days])
  return {
    days, setDays, checked: Boolean(scope && accepted === scope),
    toggle: (value: boolean) => setAccepted(value ? scope : ''),
  }
}

function time(ms: number) {
  return Math.floor(ms / 60000) + ':' + String(Math.floor(ms / 1000) % 60).padStart(2, '0')
    + (ms % 1000 ? '.' + String(ms % 1000).padStart(3, '0') : '')
}

export function RememberVoice({ consent, count, disabled, confirmed, example, ranges }: {
  ranges?: [number, number][]
  example?: { text: string; start_ms: number; end_ms: number }
  confirmed?: boolean
  consent: ReturnType<typeof useVoiceConsent>
  count: number
  disabled: boolean
}) {
  return (
    <div className="space-y-1 text-[12px] text-[var(--text)]">
      <label className="flex items-center gap-2">
        <input type="checkbox" disabled={disabled} checked={consent.checked}
          onChange={e => consent.toggle(e.target.checked)} />
        记住声纹，已取得本人同意
      </label>
      {example && <p className="ml-5">确认同组原话「{example.text}」也是此人</p>}
      <details className="ml-5 text-[11.5px] text-[var(--muted)]">
        <summary className="cursor-pointer text-[var(--accent)]">
          {example ? `取样 ${time(example.start_ms)}–${time(example.end_ms)}` : count === 1 ? '仅用本句' : `从${confirmed ? '已确认' : '本次标注'}的 ${count} 句中选取`} · 仅本机
        </summary>
        {!example && ranges?.length ? <p className="max-h-20 overflow-y-auto">
          {ranges.map(([start, end]) => time(start) + '–' + time(end)).join('　')}
        </p> : null}
        <p>确认以上原话属于同一人。自动选一段，加密保存声纹，用于本机查重和跨会姓名建议。可随时删除。</p>
        <label>保管期限　
          <select value={consent.days} disabled={disabled} className="mac-select"
            onChange={e => consent.setDays(Number(e.target.value) as VoiceDays)}>
            {[30, 90, 180, 365].map(day => <option key={day} value={day}>{day} 天</option>)}
          </select>
        </label>
      </details>
    </div>
  )
}
