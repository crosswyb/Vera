import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { ApiError } from '../../lib/api'
import type { ServiceStatus } from '../../lib/readiness'
import type { ServiceSettingsResponse } from '../../lib/types'
import type { AiSettingsTabProps } from './AiSettingsTab'

type Kind = 'model' | 'search'
export type ServiceCheckHandler = (kind: Kind, status: ServiceStatus) => void

interface Probe {
  ok: boolean
  message?: string
  error_details?: { code?: string; http_status?: number; provider_code?: string }
  warning?: string | boolean
  source_count?: number
  result_count?: number
}

// Only present known descriptions. A provider error may contain private request data.
function failure(error: unknown): ['M01' | 'M02', string] {
  const { message = '', status } = (error ?? {}) as Partial<Probe> & { status?: number }
  const details = (error instanceof ApiError ? error.details : (error as Partial<Probe> | null))
    ?.error_details as Probe['error_details']
  const http = details?.http_status ?? status ?? Number(/HTTP\s*(\d{3})/i.exec(message)?.[1])
  const reason = [details?.code, details?.provider_code, message].join(' ')
  if (http === 409) return ['M01', '设置已变更或正在测试。请重新载入后再试。']
  if (http === 402 || /insufficient|budget_exhausted|余额不足|额度耗尽|调用次数已达/i.test(reason))
    return ['M02', '余额或额度不足，请核对服务账单和调用上限。']
  if (http === 401) return ['M01', '身份验证失败，请核对服务地址和密钥。']
  if (http === 403) return ['M01', '访问被拒，请核对账户与服务或模型的调用权限。']
  if (http === 404) return ['M01', '找不到接口或模型，请核对地址与模型名称。']
  if (http === 408 || /timeout|deadline|超时/i.test(reason))
    return ['M02', '请求超时，结果不明。请先核对调用记录，重试可能再次计费。']
  if (http === 429 || /rate_limit|限流/.test(reason)) return ['M02', '服务限流或额度不足，请核对额度后稍候再试。']
  if (
    http >= 500 ||
    error instanceof TypeError ||
    /network|dns|connection|interrupted|unknown_outcome|proxy_error|tls_error|网络|断开|未知/i.test(reason)
  ) {
    return ['M02', '无法确认结果。请检查网络、服务状态和调用记录，重试可能再次计费。']
  }
  if (/JSON|格式/.test(reason)) return ['M01', '请检查接口类型、模型名称和输出格式。']
  return ['M01', '测试未通过，请核对接口地址、密钥与账户权限。']
}

export function useServiceCheck({
  api,
  settings,
  isOwner,
  onSettingsUpdated,
  onCheck,
  onboarding,
}: AiSettingsTabProps) {
  const generation = useRef(0)
  const testing = useRef<AbortController | null>(null)
  const [busy, setBusy] = useState<Kind | null>(null)
  const [saving, setSaving] = useState(false)
  const [needsReload, setNeedsReload] = useState(false)
  const [messages, setMessages] = useState({ model: '', search: '' })
  const [failures, setFailures] = useState({ model: 0, search: 0 })
  const [approved, setApproved] = useState<string>()
  // The parent is keyed by the workspace login generation. A refresh of
  // equivalent public settings must not erase a partially filled search form.
  const scope = (value: ServiceSettingsResponse | null) =>
    JSON.stringify([
      value?.editable,
      value?.revision,
      value?.model,
      value?.search,
      value?.search_addresses,
      value?.warning,
    ])
  const identity = onboarding ? scope(settings) : settings
  const verified = Boolean(isOwner && settings?.editable && identity === approved)

  useLayoutEffect(() => {
    if (!onboarding) return
    if (!verified) {
      if (busy) onCheck?.(busy, 'idle')
      setApproved(undefined)
      setFailures({ model: 0, search: 0 })
      setMessages({ model: '', search: '' })
    }
    return () => {
      generation.current++
      testing.current?.abort()
    }
  }, [identity, isOwner, onboarding])

  const reset = (kind: Kind) => {
    generation.current++
    testing.current?.abort()
    if (kind === 'model') {
      setApproved(undefined)
      setFailures({ model: 0, search: 0 })
      setMessages({ model: '', search: '' })
      onCheck?.('model', 'idle')
    } else {
      setFailures((previous) => ({ ...previous, search: 0 }))
      setMessages((previous) => ({ ...previous, search: '' }))
    }
    onCheck?.('search', 'idle')
  }

  function cancel() {
    if (!busy || saving || !testing.current) return
    generation.current++
    testing.current.abort()
    testing.current = null
    setMessages((previous) => ({ ...previous, [busy]: '已停止等待，未保存。服务可能已计费，请先核对调用记录。' }))
    onCheck?.(busy, 'idle')
    setBusy(null)
  }

  async function run(kind: Kind, snapshot: { revision: number }) {
    if (
      busy ||
      needsReload ||
      failures[kind] >= 2 ||
      !settings?.editable ||
      !isOwner ||
      (kind === 'search' && !verified)
    )
      return
    if (kind === 'model' && verified) reset('model')
    const ticket = ++generation.current
    const report = (message: string, status: ServiceStatus) => {
      setMessages((previous) => ({ ...previous, [kind]: message }))
      if (status !== 'testing') {
        setFailures((previous) => ({ ...previous, [kind]: status === 'saved' ? 0 : previous[kind] + 1 }))
      }
      onCheck?.(kind, status)
    }
    setBusy(kind)
    report('正在测试连接…', 'testing')
    const controller = new AbortController()
    testing.current = controller
    let committing = false
    try {
      const result = await api<Probe>(`/live/v2/settings/test/${kind}`, {
        method: 'POST',
        body: snapshot,
        signal: controller.signal,
        timeoutMs: 120000,
      })
      if (ticket !== generation.current) return
      if (result?.ok !== true) throw result
      const sources = result.source_count ?? 0
      if (kind === 'search' && (result.warning || !Number.isInteger(sources) || sources < 1)) {
        const found = result.result_count === 0 ? '没有检索结果' : result.result_count ? '已取得检索结果' : '检索已结束'
        report(`搜索已连通，${found}，没有可引用原文。未保存，请稍后重试或跳过网页查证。`, 'S01')
        return
      }
      committing = true
      setSaving(true)
      const saved = await api<ServiceSettingsResponse>('/live/v2/settings', {
        method: 'PUT',
        body: snapshot,
        timeoutMs: 15000,
      })
      if (ticket !== generation.current) return
      if (saved?.revision !== snapshot.revision + 1) throw new Error()
      setApproved(scope(saved))
      onSettingsUpdated(saved)
      report(
        kind === 'model'
          ? '文字模型已通过测试并保存。'
          : `搜索已连通并保存，取得 ${result.source_count} 份可引用原文。`,
        'saved',
      )
    } catch (error) {
      if (ticket !== generation.current) return
      if (committing) {
        setNeedsReload(true)
        report('测试通过，保存结果未确认。请先重新载入核对设置，避免重复计费。', 'M02')
      } else {
        const [code, guidance] = failure(error)
        report(`${guidance} 未保存，原设置保留。`, code)
      }
    } finally {
      if (testing.current === controller) {
        testing.current = null
        setSaving(false)
        setBusy(null)
      }
    }
  }
  async function reload(read: () => Promise<void>) {
    if (busy) return
    // Keep approval only if the owner's entire settings snapshot still matches.
    // A changed revision may represent a different key even at the same URL.
    reset(verified ? 'search' : 'model')
    try {
      await read()
      setNeedsReload(false)
    } catch {
      setMessages({ model: '重新载入失败，请检查本机服务后再试。', search: '' })
    }
  }
  return { busy, saving, verified, messages, failures, reset, run, cancel, needsReload, reload, identity }
}

export function DraftKey({
  kind,
  value,
  saved,
  change,
}: {
  kind: Kind
  value: string
  saved: boolean
  change: (next: string) => void
}) {
  const [visible, setVisible] = useState(false)
  const [pasteError, setPasteError] = useState(false)
  const pasteTicket = useRef(0)
  useLayoutEffect(
    () => () => {
      pasteTicket.current++
    },
    [value],
  )
  useEffect(() => {
    if (!visible) return
    const timer = window.setTimeout(() => setVisible(false), 10000)
    return () => window.clearTimeout(timer)
  }, [visible])
  async function paste() {
    const ticket = ++pasteTicket.current
    setVisible(false)
    try {
      const key = (await navigator.clipboard.readText()).trim()
      if (ticket !== pasteTicket.current) return
      if (!key) throw new Error()
      setPasteError(false)
      change(key)
    } catch {
      if (ticket === pasteTicket.current) setPasteError(true)
    }
  }
  const id = `service-${kind}-key`
  return (
    <div className="space-y-1.5 text-[12.5px] text-[var(--body-ink)]">
      <label htmlFor={id}>{kind === 'model' ? '文字模型' : '搜索服务'}密钥（API Key）</label>
      <div className="flex flex-wrap items-center gap-2">
        <input
          id={id}
          className="vera-field min-w-0 flex-1"
          autoComplete="off"
          spellCheck={false}
          type={visible ? 'text' : 'password'}
          value={value}
          placeholder={saved ? '留空使用此接口已保存的密钥' : '填写服务商提供的密钥'}
          onChange={(event) => {
            setPasteError(false)
            change(event.target.value)
          }}
        />
        <button type="button" className="mac-btn-secondary" onClick={() => void paste()}>
          粘贴
        </button>
        <button
          type="button"
          className="mac-btn-secondary"
          disabled={!value}
          onBlur={() => setVisible(false)}
          onClick={() => setVisible(!visible)}
        >
          {visible ? '隐藏' : '显示 10 秒'}
        </button>
        <button
          type="button"
          className="mac-btn-secondary"
          disabled={!value}
          onClick={() => {
            setVisible(false)
            change('')
          }}
        >
          清空输入
        </button>
      </div>
      {pasteError && <p role="alert">无法读取剪贴板，请在密钥框内按 ⌘V 粘贴。</p>}
      <p className="text-[var(--muted)]">
        从服务商开发者控制台的 API 密钥页面创建。密钥随设置保存在当前用户的本机配置文件中。
      </p>
    </div>
  )
}
