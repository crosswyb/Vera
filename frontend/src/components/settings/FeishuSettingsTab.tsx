import React, { useCallback, useEffect, useRef, useState } from 'react'
import { ExternalLink, RefreshCw, Send } from 'lucide-react'
import type {
  FeishuConfirmationStatus,
  FeishuPending,
  FeishuPreview,
  FeishuSettingsPayload,
  FeishuStatusPayload,
} from '../../lib/types'
import { safeURL } from '../../lib/format'
import { LazyDetails } from '../common/LazyDetails'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'

const receiptLabel = { unknown: '可能已发，结果待核对', received: '已获回执', stopped: '未发或已停止', failed: '发送失败' }
const approvalLabel = { auto: '按已保存规则自动授权', manual: '主持人确认', retry: '主持人确认重试', unrecorded: '原批准记录不可还原' }
const freshStatusPath = '/live/v2/feishu/status?refresh=1'
const unverifiedStatus = { authorized: false, message: '暂时无法核实飞书账号，请刷新状态后重试。' }

const ZH_CN_DATE_TIME_FORMAT = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric',
  month: 'numeric',
  day: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
})

export function localTime(seconds: number) {
  const date = new Date(seconds * 1000)
  if (Number.isNaN(date.getTime())) return 'Invalid Date'
  return ZH_CN_DATE_TIME_FORMAT.format(date)
}

type FeishuDeletedReceipt = NonNullable<FeishuSettingsPayload['deleted_receipts']>[number]
type FeishuJob = FeishuSettingsPayload['jobs'][number]

const EMPTY_JOBS: FeishuJob[] = []
const EMPTY_RECEIPTS: FeishuDeletedReceipt[] = []

const FeishuDeletedReceiptsSection = React.memo(function FeishuDeletedReceiptsSection({
  receipts,
  busy,
  onManageReceipt,
}: {
  receipts: FeishuDeletedReceipt[]
  busy: boolean
  onManageReceipt: (id: string, action: 'close' | 'clear') => void
}) {
  const getItemKey = useCallback((idx: number) => receipts[idx].id, [receipts])
  const virtual = useVirtualWindow({
    count: receipts.length,
    estimateSize: 108,
    itemGap: 8,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })

  if (receipts.length === 0) return null

  const visible = virtual.isVirtualized
    ? receipts.slice(virtual.startIndex, virtual.endIndex)
    : receipts

  const rows = visible.map((r) => (
    <div
      key={r.id}
      ref={virtual.isVirtualized ? virtual.getItemRef(r.id) : undefined}
      className="rounded-xl border border-[var(--line)] p-3 space-y-1"
    >
      <p>删除于 {localTime(r.deleted_at)} · 编号 {r.id.slice(-8)}</p>
      <p>文档：{receiptLabel[r.document]}；群通知：{receiptLabel[r.message]}</p>
      <p>{r.closed_at ? '已人工核对结案；' : ''}{localTime(r.expires_at)} 到期</p>
      <div className="flex gap-3">
        {!r.closed_at && (
          <button
            type="button"
            className="text-[var(--accent-ink)]"
            disabled={busy}
            onClick={() => onManageReceipt(r.id, 'close')}
          >
            已核对，结案不重发
          </button>
        )}
        <LazyDetails summary="清除凭条" summaryClassName="cursor-pointer">
          {() => (
            <button
              type="button"
              disabled={busy}
              className="text-[var(--danger)]"
              onClick={() => onManageReceipt(r.id, 'clear')}
            >
              确认清除，不再记录后续回执
            </button>
          )}
        </LazyDetails>
      </div>
    </div>
  ))

  return (
    <section aria-label="已删除会议的投递凭条" className="space-y-2 text-[12.5px]">
      <h3 className="font-semibold">已删除会议的投递凭条</h3>
      <p>凭条不含正文、链接或接收方。不会据此重新发送。请到飞书核对在途结果；清除凭条不会撤回飞书内容。</p>
      {virtual.isVirtualized ? (
        <div
          ref={virtual.scrollRef}
          className="max-h-[420px] overflow-y-auto vera-scroll pr-1"
        >
          <div
            className="space-y-2"
            style={{ paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }}
          >
            {rows}
          </div>
        </div>
      ) : (
        rows
      )}
    </section>
  )
})

const FeishuRecentJobsBody = React.memo(function FeishuRecentJobsBody({
  jobs,
  disableRetry,
  onRetryJob,
}: {
  jobs: FeishuJob[]
  disableRetry: boolean
  onRetryJob: (jobId: string, confirmUnknown?: boolean) => void
}) {
  const getItemKey = useCallback((idx: number) => jobs[idx].id, [jobs])
  const virtual = useVirtualWindow({
    count: jobs.length,
    estimateSize: 82,
    itemGap: 8,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })

  if (jobs.length === 0) {
    return (
      <div className="mt-2.5 space-y-2">
        <p className="text-[var(--muted)]">暂无同步记录。</p>
      </div>
    )
  }

  const visible = virtual.isVirtualized
    ? jobs.slice(virtual.startIndex, virtual.endIndex)
    : jobs

  const rows = visible.map((job) => {
    const link = safeFeishuUrl(job.url)
    return (
      <div
        key={job.id}
        ref={virtual.isVirtualized ? virtual.getItemRef(job.id) : undefined}
        className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3 space-y-1"
      >
        <div className="flex items-center justify-between gap-2">
          <span className="font-medium text-[var(--text)]">{job.title || '查证结果'}</span>
          <span className="text-[11.5px] text-[var(--muted)]">{job.state_label || job.state}</span>
        </div>
        {!!job.approvals?.length && (
          <LazyDetails summary="授权记录" summaryClassName="cursor-pointer">
            {() => (
              <ul>
                {job.approvals!.map((a, i) => (
                  <li key={i}>
                    {a.stage === 'message' ? '群通知' : '首发文档'}：{approvalLabel[a.kind]}
                    {a.actor ? ' · ' + a.actor : ''}
                    {a.at ? ' · ' + localTime(a.at) : ''}
                  </li>
                ))}
              </ul>
            )}
          </LazyDetails>
        )}
        {job.error && <p className="text-[var(--danger)]">{job.error}</p>}
        <div className="flex flex-wrap items-center gap-3 pt-0.5">
          {link && (
            <a
              href={link}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 text-[var(--accent-ink)] hover:underline"
            >
              打开飞书文档
              <ExternalLink className="w-3 h-3" />
            </a>
          )}
          {job.retryable &&
            (job.state === 'unknown' ? (
              <LazyDetails
                className="inline"
                summary="核对后重试"
                summaryClassName="cursor-pointer text-[var(--warning)]"
              >
                {() => (
                  <div className="mt-1 space-y-1">
                    <p className="text-[12px] text-[var(--muted)]">
                      请先在飞书中确认未收到本次结果，避免重复发送。
                    </p>
                    <button
                      type="button"
                      disabled={disableRetry}
                      onClick={() => onRetryJob(job.id, true)}
                      className="text-[var(--accent-ink)] hover:underline font-medium"
                    >
                      已核对，重新发送
                    </button>
                  </div>
                )}
              </LazyDetails>
            ) : (
              <button
                type="button"
                disabled={disableRetry}
                onClick={() => onRetryJob(job.id, false)}
                className="text-[var(--accent-ink)] hover:underline"
              >
                重试同步
              </button>
            ))}
        </div>
      </div>
    )
  })

  if (virtual.isVirtualized) {
    return (
      <div
        ref={virtual.scrollRef}
        className="mt-2.5 max-h-[460px] overflow-y-auto vera-scroll pr-1"
      >
        <div
          className="space-y-2"
          style={{ paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }}
        >
          {rows}
        </div>
      </div>
    )
  }

  return <div className="mt-2.5 space-y-2">{rows}</div>
})

const FeishuRecentJobsSection = React.memo(function FeishuRecentJobsSection({
  jobs,
  disableRetry,
  onRetryJob,
}: {
  jobs: FeishuJob[]
  disableRetry: boolean
  onRetryJob: (jobId: string, confirmUnknown?: boolean) => void
}) {
  return (
    <LazyDetails
      className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-3.5 text-[12.5px]"
      summaryClassName="cursor-pointer font-medium text-[var(--text)] select-none"
      summary={`最近同步记录 (${jobs.length})`}
    >
      {() => (
        <FeishuRecentJobsBody
          jobs={jobs}
          disableRetry={disableRetry}
          onRetryJob={onRetryJob}
        />
      )}
    </LazyDetails>
  )
})

function safeFeishuUrl(value?: string | null): string | null {
  const url = safeURL(value)
  if (!url || url.protocol !== 'https:') return null
  if (!/(^|\.)(feishu\.cn|larksuite\.com|larkoffice\.com)$/.test(url.hostname)) return null
  return url.href
}

function accountScope(status: FeishuStatusPayload | null) {
  // This is only an observable UI scope, not a substitute for the server's pinned account validation.
  return status ? JSON.stringify([Boolean(status.authorized), status.user_name || '']) : null
}

function resolveFeishuSettingsConfirmation(
  settings?: FeishuSettingsPayload['settings'],
): FeishuConfirmationStatus {
  if (!settings) return 'none'
  const conf = settings.confirmation
  if (conf && typeof conf === 'object') {
    if (conf.status === 'system_cannot_send' || conf.system_cannot_send === true) {
      return 'system_cannot_send'
    }
    if (conf.status === 'self_needs_confirmation' || conf.self_needs_confirmation === true) {
      return 'self_needs_confirmation'
    }
    if (conf.status === 'none') {
      return 'none'
    }
  }
  return settings.needs_confirmation ? 'system_cannot_send' : 'none'
}

export function FeishuSettingsTab({
  api,
  onSettingsSaved,
}: {
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }) => Promise<T>
  onSettingsSaved?: () => void
}) {
  const [payload, setPayload] = useState<FeishuSettingsPayload | null>(null)
  const [status, setStatus] = useState<FeishuStatusPayload | null>(null)
  const [enabled, setEnabled] = useState(false)
  const [folder, setFolder] = useState('')
  const [folderName, setFolderName] = useState('')
  const [delivery, setDelivery] = useState<'folder' | 'chat'>('folder')
  const [chatQuery, setChatQuery] = useState('')
  const [chats, setChats] = useState<Array<{ id: string; name: string }>>([])
  const [chatId, setChatId] = useState('')
  const [authUrl, setAuthUrl] = useState('')
  const [draftBasis, setDraftBasis] = useState<{
    settings: FeishuSettingsPayload['settings']; account: string | null
  } | null>(null)
  const [accountChanged, setAccountChanged] = useState(false)
  const [refreshUnverified, setRefreshUnverified] = useState(false)
  const dirty = draftBasis !== null
  const draftConflict = dirty && (
    accountChanged || refreshUnverified ||
    draftBasis.settings.revision !== payload?.settings.revision ||
    resolveFeishuSettingsConfirmation(draftBasis.settings) !== resolveFeishuSettingsConfirmation(payload?.settings) ||
    draftBasis.account !== accountScope(status)
  )
  const markDirty = () => {
    if (payload) setDraftBasis((basis) => basis ?? { settings: payload.settings, account: accountScope(status) })
  }
  const hydrateForm = (saved: FeishuSettingsPayload['settings']) => {
    setEnabled(Boolean(saved.enabled))
    setFolder('')
    setFolderName(saved.folder_name || '')
    setDelivery(saved.chat_id ? 'chat' : 'folder')
    setChatQuery('')
    setChatId(saved.chat_id || '')
    setChats(saved.chat_id ? [{ id: saved.chat_id, name: saved.chat_name || saved.chat_id }] : [])
    setDraftBasis(null)
    setAccountChanged(false)
  }
  const [busy, setBusy] = useState(false)
  const [feedback, setFeedback] = useState('')

  const [preview, setPreview] = useState<(FeishuPreview & { id: string }) | null>(null)
  const [approved, setApproved] = useState(false)
  const [offset, setOffset] = useState(0)
  const [notice, setNotice] = useState('')
  const apiRef = useRef(api)
  apiRef.current = api
  const busyRef = useRef(busy)
  busyRef.current = busy
  const draftConflictRef = useRef(draftConflict)
  draftConflictRef.current = draftConflict
  const resetReview = useCallback(() => {
    setPreview(null)
    setApproved(false)
    setNotice('')
  }, [])

  const review = async (id: string, action: 'preview' | 'dismiss' | 'confirm') => {
    if (busy || dirty || (action === 'confirm' && (!approved || preview?.id !== id))) return
    setBusy(true)
    resetReview()
    try {
      const path = '/live/v2/feishu/jobs/' + encodeURIComponent(id) + '/' + action
      if (action === 'preview') {
        const result = await api<FeishuPreview>(path, { method: 'POST', body: {} })
        setPreview({ ...result, id })
      } else {
        const body = action === 'confirm' ? { fingerprint: preview!.fingerprint } : {}
        const result = await api<FeishuSettingsPayload>(path, { method: 'POST', body })
        setPayload(result)
        setOffset(0)
        setNotice(action === 'confirm' ? '已加入发送队列，可刷新状态查看回执。' : '已保留在本机，不再发送这一版。')
      }
    } catch (err) {
      setNotice(err instanceof Error ? err.message : '无法确认结果，请刷新状态核对。')
    } finally {
      setBusy(false)
    }
  }

  const manageReceipt = useCallback(async (id: string, action: 'close' | 'clear') => {
    setBusy(true)
    try {
      const path = '/live/v2/feishu/deleted-receipts/' + encodeURIComponent(id) + '/' + action
      setPayload(await apiRef.current<FeishuSettingsPayload>(path, { method: 'POST', body: {} }))
      setOffset(0)
      setNotice(action === 'close' ? '已人工结案，未重新发送。' : '已清除本机凭条。')
    } catch (err) {
      setNotice(err instanceof Error ? err.message : '操作未完成，请刷新状态。')
    } finally {
      setBusy(false)
    }
  }, [])

  const page = async (next: number) => {
    if (!payload) return
    setBusy(true)
    resetReview()
    try {
      const pending = await api<FeishuPending>('/live/v2/feishu/pending?offset=' + next)
      setPayload({ ...payload, pending })
      setOffset(next)
    } catch {
      setNotice('无法读取待确认列表，请刷新状态。')
    } finally {
      setBusy(false)
    }
  }

  const load = async ({ refresh = false, discardDraft = false } = {}) => {
    resetReview()
    setOffset(0)
    setBusy(true)
    if (refresh) setFeedback('')
    try {
      const [cfgRes, stRes] = await Promise.allSettled([
        api<FeishuSettingsPayload>('/live/v2/feishu/settings'),
        api<FeishuStatusPayload>(refresh ? freshStatusPath : '/live/v2/feishu/status'),
      ])
      setRefreshUnverified(cfgRes.status !== 'fulfilled' || stRes.status !== 'fulfilled')
      if (cfgRes.status === 'fulfilled') {
        setPayload(cfgRes.value)
        if (!dirty || discardDraft) hydrateForm(cfgRes.value.settings)
      }
      if (stRes.status === 'fulfilled') {
        if (draftBasis && !discardDraft && draftBasis.account !== accountScope(stRes.value)) setAccountChanged(true)
        setStatus(stRes.value)
        if (stRes.value.authorized) setAuthUrl('')
      } else {
        setStatus(unverifiedStatus)
      }
      if (cfgRes.status === 'rejected') {
        setFeedback(cfgRes.reason instanceof Error ? cfgRes.reason.message : '读取飞书设置失败')
      }
    } finally {
      setBusy(false)
    }
  }

  useEffect(() => {
    void load()
  }, [])

  const folderValue = folder.trim() || (draftBasis ? draftBasis.settings.folder_token : payload?.settings.folder_token) || ''

  const handleConnect = async () => {
    if (dirty) setAccountChanged(true)
    resetReview()
    setBusy(true)
    setFeedback('正在准备飞书授权…')
    try {
      const res = await api<{ verification_url?: string }>('/live/v2/feishu/auth/start', {
        method: 'POST',
        body: {},
      })
      const valid = safeFeishuUrl(res.verification_url)
      if (!valid) throw new Error('未取得有效的飞书授权地址')
      setAuthUrl(valid)
      setFeedback('请打开飞书授权页，确认后点击「我已完成授权」。')
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : '准备授权失败')
    } finally {
      setBusy(false)
    }
  }

  const handlePollAuth = async () => {
    if (dirty) setAccountChanged(true)
    resetReview()
    setBusy(true)
    try {
      const res = await api<{ authorized?: boolean; message?: string }>('/live/v2/feishu/auth/poll', {
        method: 'POST',
        body: {},
      })
      if (!res.authorized) {
        setFeedback(res.message || '等待飞书授权完成…')
      } else {
        const account = await api<FeishuStatusPayload>(freshStatusPath).catch(() => unverifiedStatus)
        setStatus(account)
        if (account.authorized) setAuthUrl('')
        setFeedback(account.authorized ? '飞书账号已连接。' : '')
      }
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : '确认授权失败')
    } finally {
      setBusy(false)
    }
  }

  const handleCheckFolder = async () => {
    if (!folderValue || draftConflict || !status?.authorized) return
    setBusy(true)
    try {
      const res = await api<{ name?: string }>('/live/v2/feishu/folder', {
        method: 'POST',
        body: { folder: folderValue },
      })
      setFolderName(res.name || '已找到文件夹')
      setFeedback('已找到飞书文件夹。')
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : '检查文件夹失败')
    } finally {
      setBusy(false)
    }
  }

  const handleSearchChats = async () => {
    if (!chatQuery.trim() || draftConflict || !status?.authorized) return
    setBusy(true)
    try {
      const res = await api<{ items?: Array<{ id: string; name: string }> }>('/live/v2/feishu/chats', {
        method: 'POST',
        body: { query: chatQuery.trim() },
      })
      // A new explicit search still requires a visible recipient selection.
      // Only a status refresh is non-destructive.
      setChats(res.items ?? [])
      if (chatId && !res.items?.some((chat) => chat.id === chatId)) {
        setChatId('')
        markDirty()
      }
      setFeedback(res.items?.length ? '从下拉框选择接收通知的群聊。' : '未找到匹配的群聊。')
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : '搜索群聊失败')
    } finally {
      setBusy(false)
    }
  }

  const confirmationState = resolveFeishuSettingsConfirmation(payload?.settings)
  const needsConfirmation = confirmationState !== 'none'

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!payload || busy || draftConflict || (!dirty && !needsConfirmation) ||
        (enabled && !status?.authorized)) return
    setBusy(true)
    try {
      const selectedChat = chats.find((c) => c.id === chatId)
      if (enabled && delivery === 'chat' && !selectedChat) {
        setFeedback('请选择接收通知的群聊。')
        return
      }
      const res = await api<FeishuSettingsPayload>('/live/v2/feishu/settings', {
        method: 'PUT',
        body: {
          revision: draftBasis?.settings.revision ?? payload.settings.revision,
          enabled,
          folder: folderValue,
          chat_id: delivery === 'chat' ? chatId : '',
          chat_name: delivery === 'chat' ? selectedChat?.name || '' : '',
        },
      })
      setPayload(res)
      hydrateForm(res.settings)
      resetReview()
      setOffset(0)
      setFeedback('飞书同步设置已保存。')
      onSettingsSaved?.()
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : '保存飞书设置失败')
    } finally {
      setBusy(false)
    }
  }

  const handleTest = async () => {
    setBusy(true)
    try {
      const res = await api<{ message?: string }>('/live/v2/feishu/test', { method: 'POST', body: {} })
      setFeedback(res.message || '已发送测试同步。')
      await load()
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : '测试发送失败')
    } finally {
      setBusy(false)
    }
  }

  const handleRetryJob = useCallback(async (jobId: string, confirmUnknown = false) => {
    if (draftConflictRef.current || busyRef.current) return
    setBusy(true)
    try {
      const res = await apiRef.current<FeishuSettingsPayload>(
        `/live/v2/feishu/jobs/${encodeURIComponent(jobId)}/retry`,
        { method: 'POST', body: confirmUnknown ? { confirm_unknown: true } : {} },
      )
      setPayload(res)
      resetReview()
      setOffset(0)
      setFeedback('已重新提交同步任务。')
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : '重试失败')
    } finally {
      setBusy(false)
    }
  }, [resetReview])

  const pending = payload?.pending
  const [showDisconnectedForm, setShowDisconnectedForm] = useState(false)
  const hasExistingFeishuActivity = Boolean(
    payload?.settings.enabled ||
      status?.authorized ||
      authUrl ||
      dirty ||
      confirmationState !== 'none' ||
      (pending && (pending.items.length > 0 || offset > 0)) ||
      (payload?.deleted_receipts?.length ?? 0) > 0 ||
      (payload?.jobs?.length ?? 0) > 0,
  )
  const showMinimalCard = Boolean(
    payload && status && !hasExistingFeishuActivity && !showDisconnectedForm,
  )
  const badgeTone =
    confirmationState === 'system_cannot_send'
      ? 'bg-[var(--danger-bg)] text-[var(--danger)]'
      : confirmationState === 'self_needs_confirmation'
        ? 'bg-[var(--warning-bg)] text-[var(--warning)]'
        : payload?.settings.enabled
          ? 'bg-[var(--success-bg)] text-[var(--success)]'
          : 'bg-[var(--panel)] text-[var(--muted)]'
  const badgeLabel =
    confirmationState === 'self_needs_confirmation'
      ? '待本人确认'
      : confirmationState === 'system_cannot_send'
        ? '待重新授权'
        : payload?.settings.enabled
          ? dirty
            ? '已开启 · 未保存'
            : '已开启'
          : '未开启'

  if (showMinimalCard) {
    return (
      <section
        id="feishu-section"
        aria-label="飞书同步"
        className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] px-6 py-10"
      >
        <div className="max-w-[440px] mx-auto text-center space-y-3">
          <div className="w-11 h-11 rounded-xl border border-[var(--line)] bg-[var(--panel)] mx-auto flex items-center justify-center text-[var(--body-ink)]">
            <Send className="w-5 h-5" />
          </div>
          <h2 className="text-[16px] font-semibold text-[var(--text)]">连接你的飞书账号</h2>
          <p className="text-[13px] text-[var(--muted)] leading-relaxed">
            连接后，Vera 可将公开查证结果整理为飞书云文档，并按你的规则在指定群聊发送提醒。
          </p>
          {!status?.configured && status?.message && (
            <p className="text-[12.5px] text-[var(--warning)] leading-relaxed">{status.message}</p>
          )}
          {(feedback || notice) && (
            <p role="status" className="text-[12.5px] text-[var(--body-ink)]">
              {feedback || notice}
            </p>
          )}
          <div className="pt-2 flex items-center justify-center gap-2.5 flex-wrap">
            <button
              type="button"
              disabled={busy || !status?.configured}
              onClick={() => void handleConnect()}
              className="mac-btn-primary !h-[36px] !px-4"
            >
              连接飞书
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void load({ refresh: true })}
              className="mac-btn-secondary !h-[36px] !px-3.5"
            >
              <RefreshCw className="w-3.5 h-3.5" />
              刷新状态
            </button>
          </div>
          <div className="pt-1">
            <button
              type="button"
              onClick={() => setShowDisconnectedForm(true)}
              className="text-[12px] text-[var(--muted)] hover:text-[var(--text)] hover:underline cursor-pointer"
            >
              查看完整配置项
            </button>
          </div>
        </div>
      </section>
    )
  }

  return (
    <section
      id="feishu-section"
      className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-5"
    >
      <div className="flex items-center justify-between gap-2">
        <div>
          <h2 className="text-[15px] font-semibold text-[var(--text)]">飞书同步</h2>
          <p className="text-[12.5px] text-[var(--muted)]">推断、来源不明或系统改过范围的查证结果，需逐条核对后才能发送。</p>
        </div>
        <span
          id="feishu-status-badge"
          data-confirmation-status={confirmationState}
          className={`rounded-full px-2.5 py-0.5 text-[11.5px] font-medium ${badgeTone}`}
        >
          {badgeLabel}
        </span>
      </div>

      {/* CLI & OAuth status */}
      <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/65 p-4 space-y-2.5 text-[13px]">
        <div className="flex items-center justify-between gap-2">
          <span className="font-medium text-[var(--text)]">飞书账号</span>
          <button
            type="button"
            disabled={busy}
            onClick={() => void load({ refresh: true })}
            className="inline-flex items-center gap-1 text-[12px] text-[var(--muted)] hover:text-[var(--text)]"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            刷新状态
          </button>
        </div>
        <p className="text-[var(--body-ink)]">
          {status?.authorized
            ? `已连接${status.user_name ? ` · ${status.user_name}` : ''}`
            : status?.message || '正在检查账号…'}
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={busy || !status?.configured}
            onClick={() => void handleConnect()}
            className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px]"
          >
            {status?.authorized ? '重新授权' : '连接飞书'}
          </button>
          {authUrl && (
            <>
              <a
                href={authUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px] !text-[var(--accent-ink)]"
              >
                打开飞书授权页
                <ExternalLink className="w-3.5 h-3.5" />
              </a>
              <button
                type="button"
                disabled={busy}
                onClick={() => void handlePollAuth()}
                className="mac-btn-primary !h-[32px] !px-3.5 text-[12.5px]"
              >
                我已完成授权
              </button>
            </>
          )}
        </div>
      </div>

      {confirmationState === 'self_needs_confirmation' && (
        <p
          id="feishu-confirmation-status"
          data-confirmation-status="self_needs_confirmation"
          role="status"
          className="text-[13px] text-[var(--warning)]"
        >
          当前由工作区另一位有效主持人授权，原有自动同步仍可继续运行；如需以本人账号接管或调整配置，请核对后重新保存，旧任务不会补发。
        </p>
      )}
      {confirmationState === 'system_cannot_send' && (
        <p
          id="feishu-confirmation-status"
          data-confirmation-status="system_cannot_send"
          role="status"
          className="text-[13px] text-[var(--danger)]"
        >
          自动同步已暂停，请核对账号、文件夹和群聊后重新保存，旧任务不会补发。
        </p>
      )}

      {dirty && (
        <div className="flex flex-wrap items-center gap-2">
          <p role="status" className="text-[13px] text-[var(--warning)]">
            {draftConflict ? '飞书设置或账号状态已变化，草稿仍保留。请核对并重新填写后再保存。' : '未保存的飞书设置仍保留在本页。'}
          </p>
          <button type="button" disabled={busy} onClick={() => void load({ refresh: true, discardDraft: true })} className="mac-btn-secondary">
            放弃草稿并重新载入
          </button>
        </div>
      )}

      {/* Sync form */}
      <form onChange={resetReview} id="feishu-form" onSubmit={handleSave} className="space-y-4">
        <label className="flex items-center gap-2.5 text-[13.5px] font-medium text-[var(--text)] cursor-pointer">
          <input
            type="checkbox"
            className="mac-checkbox"
            disabled={busy || !payload}
            checked={enabled}
            onChange={(e) => {
              setEnabled(e.target.checked)
              markDirty()
            }}
          />
          启用飞书同步，自动发送明确提出的公开查证结果
        </label>

        <p className="text-[12px] text-[var(--muted)]">
          包括系统识别为明确提问的结果，判断可能有误。关闭后不创建待确认任务，也不补发。飞书文档含会议名和查证正文；如选群聊，还会发送标题、摘要与链接。
        </p>
        <div className="space-y-1.5">
          <label htmlFor="feishu-folder" className="text-[12.5px] text-[var(--body-ink)]">
            云文档保存位置
          </label>
          <div className="flex gap-2">
            <input
              id="feishu-folder"
              disabled={busy || !enabled}
              value={folder}
              onChange={(e) => {
                setFolder(e.target.value)
                markDirty()
              }}
              placeholder={
                payload?.settings.folder_token ? '粘贴新链接以更换文件夹' : '粘贴飞书云空间文件夹链接'
              }
              className="vera-field flex-1"
            />
            <button
              type="button"
              disabled={busy || draftConflict || !enabled || !status?.authorized || !folderValue}
              onClick={() => void handleCheckFolder()}
              className="mac-btn-secondary !h-[36px] shrink-0"
            >
              检查文件夹
            </button>
          </div>
          {folderName && (
            <p className="text-[12px] text-[var(--muted)]">已保存文件夹：{folderName}</p>
          )}
        </div>

        <div className="space-y-1.5">
          <label htmlFor="feishu-delivery" className="block text-[12.5px] text-[var(--body-ink)]">
            接收方式
          </label>
          <select
            id="feishu-delivery"
            disabled={busy || !enabled}
            value={delivery}
            onChange={(e) => {
              setDelivery(e.target.value as 'folder' | 'chat')
              markDirty()
            }}
            className="vera-select w-full max-w-xs"
          >
            <option value="folder">仅同步云文档</option>
            <option value="chat">同步云文档并通知群聊</option>
          </select>
        </div>

        {delivery === 'chat' && (
          <div className="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-3.5">
            <div className="flex gap-2">
              <input
                disabled={busy || !enabled}
                value={chatQuery}
                onChange={(e) => setChatQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    void handleSearchChats()
                  }
                }}
                placeholder="输入群名称搜索"
                className="vera-field flex-1"
              />
              <button
                type="button"
                disabled={busy || draftConflict || !enabled || !status?.authorized || !chatQuery.trim()}
                onClick={() => void handleSearchChats()}
                className="mac-btn-secondary !h-[36px] shrink-0"
              >
                搜索群聊
              </button>
            </div>
            <select
              disabled={busy || !enabled}
              value={chatId}
              onChange={(e) => {
                setChatId(e.target.value)
                markDirty()
              }}
              className="vera-select w-full"
            >
              <option value="">请选择接收通知的群聊</option>
              {chats.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>
          </div>
        )}

        <div className="flex flex-wrap items-center gap-2.5">
          <button
            type="submit"
            disabled={busy || draftConflict || !payload || (enabled && !status?.authorized) || (!dirty && !needsConfirmation) || (enabled && delivery === 'chat' && !chatId)}
            className="mac-btn-primary"
          >
            保存飞书设置
          </button>
          <button
            type="button"
            disabled={busy || dirty || needsConfirmation || !payload?.settings.enabled || !status?.authorized}
            onClick={() => void handleTest()}
            className="mac-btn-secondary"
          >
            发送测试
          </button>
          {feedback && (
            <span role="status" className="text-[12.5px] text-[var(--body-ink)]">
              {feedback}
            </span>
          )}
        </div>
      </form>

      {notice && <p role="status" className="text-[13px] text-[var(--body-ink)]">{notice}</p>}
      {pending && (pending.items.length > 0 || offset > 0) && (
        <section aria-label="待确认" className="space-y-3 text-[13px]">
          <h3 className="font-semibold text-[var(--text)]">待确认 · 尚未外发</h3>
          <p className="text-[12.5px] text-[var(--muted)]">
            {dirty ? '草稿未保存，不能确认发送。' : '修改、重查或设为优先都不会代替发送确认。'}
          </p>
          {pending.items.map((item) => (
            <div key={item.id} className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/65 p-4 space-y-3">
              <p className="font-medium break-words">{item.title}</p>
              {preview?.id === item.id ? (
                <>
                  <div className="space-y-1 text-[var(--body-ink)] break-all">
                    <p>发送账号：{preview.account}</p>
                    <p>文件夹：{preview.folder}（{preview.folder_token}）</p>
                    <p>通知群：{preview.chat_id ? preview.chat + '（' + preview.chat_id + '）' : '不发群消息'}</p>
                  </div>
                  <p className="font-medium break-all">文档：{preview.title}</p>
                  <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all text-[12px]">{preview.body}</pre>
                  {preview.message && (
                    <>
                      <p className="font-medium">群消息预览</p>
                      <pre className="whitespace-pre-wrap break-all text-[12px]">{preview.message}</pre>
                    </>
                  )}
                  <label className="flex items-start gap-2">
                    <input type="checkbox" className="mac-checkbox" checked={approved} disabled={busy}
                      onChange={(event) => setApproved(event.target.checked)} />
                    我已核对接收范围，同意将本版内容发送到以上飞书目标
                  </label>
                  <div className="flex flex-wrap gap-2">
                    <button type="button" className="mac-btn-primary" disabled={busy || dirty || !approved}
                      onClick={() => void review(item.id, 'confirm')}>确认发送这一版</button>
                    <button type="button" className="mac-btn-secondary" disabled={busy} onClick={resetReview}>收起预览</button>
                  </div>
                </>
              ) : (
                <div className="flex flex-wrap gap-2">
                  <button type="button" className="mac-btn-secondary" disabled={busy || dirty || needsConfirmation}
                    onClick={() => void review(item.id, 'preview')}>核对内容与接收方</button>
                  <button type="button" className="mac-btn-secondary" disabled={busy || dirty}
                    onClick={() => void review(item.id, 'dismiss')}>仅留本机</button>
                </div>
              )}
            </div>
          ))}
          {(offset > 0 || pending.more) && (
            <div className="flex gap-2">
              <button type="button" className="mac-btn-secondary" disabled={busy || offset === 0}
                onClick={() => void page(offset - 20)}>上一页</button>
              <button type="button" className="mac-btn-secondary" disabled={busy || !pending.more}
                onClick={() => void page(offset + 20)}>下一页</button>
            </div>
          )}
        </section>
      )}

      <FeishuDeletedReceiptsSection
        receipts={payload?.deleted_receipts ?? EMPTY_RECEIPTS}
        busy={busy}
        onManageReceipt={manageReceipt}
      />

      {/* Recent jobs */}
      <FeishuRecentJobsSection
        jobs={payload?.jobs ?? EMPTY_JOBS}
        disableRetry={busy || draftConflict}
        onRetryJob={handleRetryJob}
      />
    </section>
  )
}
