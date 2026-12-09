import React, { useEffect, useState } from 'react'
import { ExternalLink, RefreshCw } from 'lucide-react'
import type { FeishuSettingsPayload, FeishuStatusPayload } from '../../lib/types'
import { safeURL } from '../../lib/format'

function safeFeishuUrl(value?: string | null): string | null {
  const url = safeURL(value)
  if (!url || url.protocol !== 'https:') return null
  if (!/(^|\.)(feishu\.cn|larksuite\.com|larkoffice\.com)$/.test(url.hostname)) return null
  return url.href
}

export function FeishuSettingsTab({
  api,
}: {
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }) => Promise<T>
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
  const [dirty, setDirty] = useState(false)
  const [busy, setBusy] = useState(false)
  const [feedback, setFeedback] = useState('')

  const load = async () => {
    setBusy(true)
    try {
      const [cfgRes, stRes] = await Promise.allSettled([
        api<FeishuSettingsPayload>('/live/v2/feishu/settings'),
        api<FeishuStatusPayload>('/live/v2/feishu/status'),
      ])
      if (cfgRes.status === 'fulfilled') {
        setPayload(cfgRes.value)
        const s = cfgRes.value.settings
        setEnabled(Boolean(s.enabled))
        setFolder('')
        setFolderName(s.folder_name || '')
        setDelivery(s.chat_id ? 'chat' : 'folder')
        setChatId(s.chat_id || '')
        if (s.chat_id) {
          setChats([{ id: s.chat_id, name: s.chat_name || s.chat_id }])
        }
        setDirty(false)
      }
      if (stRes.status === 'fulfilled') {
        setStatus(stRes.value)
        if (stRes.value.authorized) setAuthUrl('')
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

  const folderValue = folder.trim() || payload?.settings.folder_token || ''

  const handleConnect = async () => {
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
    setBusy(true)
    try {
      const res = await api<{ authorized?: boolean; message?: string }>('/live/v2/feishu/auth/poll', {
        method: 'POST',
        body: {},
      })
      if (!res.authorized) {
        setFeedback(res.message || '等待飞书授权完成…')
      } else {
        const account = await api<FeishuStatusPayload>('/live/v2/feishu/status')
        setStatus(account)
        setAuthUrl('')
        setFeedback('飞书账号已连接。')
      }
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : '确认授权失败')
    } finally {
      setBusy(false)
    }
  }

  const handleCheckFolder = async () => {
    if (!folderValue) return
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
    if (!chatQuery.trim()) return
    setBusy(true)
    try {
      const res = await api<{ items?: Array<{ id: string; name: string }> }>('/live/v2/feishu/chats', {
        method: 'POST',
        body: { query: chatQuery.trim() },
      })
      setChats(res.items ?? [])
      setFeedback(res.items?.length ? '从下拉框选择接收通知的群聊。' : '未找到匹配的群聊。')
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : '搜索群聊失败')
    } finally {
      setBusy(false)
    }
  }

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!payload) return
    setBusy(true)
    try {
      const selectedChat = chats.find((c) => c.id === chatId)
      const res = await api<FeishuSettingsPayload>('/live/v2/feishu/settings', {
        method: 'PUT',
        body: {
          revision: payload.settings.revision,
          enabled,
          folder: folderValue,
          chat_id: delivery === 'chat' ? chatId : '',
          chat_name: delivery === 'chat' ? selectedChat?.name || '' : '',
        },
      })
      setPayload(res)
      setDirty(false)
      setFeedback('飞书同步设置已保存。')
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

  const handleRetryJob = async (jobId: string, confirmUnknown = false) => {
    setBusy(true)
    try {
      const res = await api<FeishuSettingsPayload>(
        `/live/v2/feishu/jobs/${encodeURIComponent(jobId)}/retry`,
        { method: 'POST', body: confirmUnknown ? { confirm_unknown: true } : {} },
      )
      setPayload(res)
      setFeedback('已重新提交同步任务。')
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : '重试失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section
      id="feishu-section"
      className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-5"
    >
      <div className="flex items-center justify-between gap-2">
        <div>
          <h2 className="text-[15px] font-semibold text-[var(--text)]">飞书同步</h2>
          <p className="text-[12.5px] text-[var(--muted)]">将会议中保存的查证结果同步为飞书云文档。</p>
        </div>
        <span
          className={`rounded-full px-2.5 py-0.5 text-[11.5px] font-medium ${
            payload?.settings.enabled
              ? 'bg-[var(--success-bg)] text-[var(--success)]'
              : 'bg-[var(--panel)] text-[var(--muted)]'
          }`}
        >
          {payload?.settings.enabled ? (dirty ? '已开启 · 未保存' : '已开启') : '未开启'}
        </span>
      </div>

      {/* CLI & OAuth status */}
      <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/65 p-4 space-y-2.5 text-[13px]">
        <div className="flex items-center justify-between gap-2">
          <span className="font-medium text-[var(--text)]">飞书账号</span>
          <button
            type="button"
            disabled={busy}
            onClick={() => void load()}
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

      {/* Sync form */}
      <form id="feishu-form" onSubmit={handleSave} className="space-y-4">
        <label className="flex items-center gap-2.5 text-[13.5px] font-medium text-[var(--text)] cursor-pointer">
          <input
            type="checkbox"
            className="mac-checkbox"
            disabled={busy || !payload}
            checked={enabled}
            onChange={(e) => {
              setEnabled(e.target.checked)
              setDirty(true)
            }}
          />
          自动同步新保存的查证结果
        </label>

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
                setDirty(true)
              }}
              placeholder={
                payload?.settings.folder_token ? '粘贴新链接以更换文件夹' : '粘贴飞书云空间文件夹链接'
              }
              className="vera-field flex-1"
            />
            <button
              type="button"
              disabled={busy || !enabled || !status?.authorized || !folderValue}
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
          <label htmlFor="feishu-delivery" className="text-[12.5px] text-[var(--body-ink)]">
            接收方式
          </label>
          <select
            id="feishu-delivery"
            disabled={busy || !enabled}
            value={delivery}
            onChange={(e) => {
              setDelivery(e.target.value as 'folder' | 'chat')
              setDirty(true)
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
                disabled={busy || !enabled || !status?.authorized || !chatQuery.trim()}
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
                setDirty(true)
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
            disabled={busy || !dirty}
            className="mac-btn-primary"
          >
            保存飞书设置
          </button>
          <button
            type="button"
            disabled={busy || dirty || !payload?.settings.enabled || !status?.authorized}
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

      {/* Recent jobs */}
      <details className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-3.5 text-[12.5px]">
        <summary className="cursor-pointer font-medium text-[var(--text)] select-none">
          最近同步记录 ({payload?.jobs.length ?? 0})
        </summary>
        <div className="mt-2.5 space-y-2">
          {(payload?.jobs ?? []).length === 0 ? (
            <p className="text-[var(--muted)]">暂无同步记录。</p>
          ) : (
            payload!.jobs.map((job) => {
              const link = safeFeishuUrl(job.url)
              return (
                <div
                  key={job.id}
                  className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3 space-y-1"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-medium text-[var(--text)]">{job.title || '查证结果'}</span>
                    <span className="text-[11.5px] text-[var(--muted)]">{job.state_label || job.state}</span>
                  </div>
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
                        <details className="inline">
                          <summary className="cursor-pointer text-[var(--warning)]">核对后重试</summary>
                          <div className="mt-1 space-y-1">
                            <p className="text-[12px] text-[var(--muted)]">
                              请先在飞书中确认未收到本次结果，避免重复发送。
                            </p>
                            <button
                              type="button"
                              onClick={() => void handleRetryJob(job.id, true)}
                              className="text-[var(--accent-ink)] hover:underline font-medium"
                            >
                              已核对，重新发送
                            </button>
                          </div>
                        </details>
                      ) : (
                        <button
                          type="button"
                          onClick={() => void handleRetryJob(job.id, false)}
                          className="text-[var(--accent-ink)] hover:underline"
                        >
                          重试同步
                        </button>
                      ))}
                  </div>
                </div>
              )
            })
          )}
        </div>
      </details>
    </section>
  )
}
