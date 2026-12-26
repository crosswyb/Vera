import { useEffect, useState } from 'react'
import { AlertTriangle, BookOpen, ChevronDown, FolderOpen, RefreshCw } from 'lucide-react'
import { postNative } from '../../lib/nativeBridge'
import {
  message,
  type Vault,
  type VaultApi,
  type VaultIndex,
  type VaultLayout,
  type VaultTemplate,
} from '../../lib/vaultTypes'
import { VaultRelocation } from '../meeting/VaultRelocation'
import { VaultTemplateDesigner } from './VaultTemplateDesigner'

type ExtendedVault = Vault & {
  label?: string
  short_id?: string
  status?: string
  relocation_meeting_id?: string
  relocation_artifact_id?: string
}

type VaultListResponse = Partial<VaultIndex> & {
  items?: ExtendedVault[]
  vaults?: ExtendedVault[]
}

function buildSelectedOutputs(includeNote: boolean, includeTranscript: boolean): string[] {
  const out = ['minutes']
  if (includeNote) out.push('note')
  if (includeTranscript) out.push('transcript')
  return out
}

function sameStringSet(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false
  const setB = new Set(b)
  return a.every((x) => setB.has(x))
}

function SettingToggleRow({
  id,
  title,
  description,
  checked,
  disabled = false,
  onChange,
}: {
  id: string
  title: string
  description: string
  checked: boolean
  disabled?: boolean
  onChange: (next: boolean) => void
}) {
  return (
    <div className="px-5 py-4 flex items-center justify-between gap-4">
      <div className="min-w-0">
        <label
          htmlFor={id}
          className={`block text-[13.5px] font-medium text-[var(--text)] ${
            disabled ? 'opacity-60 cursor-not-allowed' : 'cursor-pointer'
          }`}
        >
          {title}
        </label>
        <p className="text-[12px] text-[var(--muted)] mt-0.5 leading-relaxed">{description}</p>
      </div>
      <span className="relative inline-flex items-center shrink-0">
        <input
          id={id}
          type="checkbox"
          checked={checked}
          disabled={disabled}
          onChange={(e) => onChange(e.target.checked)}
          className="peer sr-only"
        />
        <label
          htmlFor={id}
          aria-hidden="true"
          className={`w-10 h-6 rounded-full border transition-colors ${
            disabled ? 'opacity-40 cursor-not-allowed' : 'cursor-pointer'
          } ${
            checked
              ? 'bg-[var(--accent)] border-transparent'
              : 'bg-[var(--border-strong)] border-transparent'
          } peer-focus-visible:ring-2 peer-focus-visible:ring-[var(--focus-ring)] relative`}
        >
          <span
            className={`absolute top-0.5 left-0.5 w-4.5 h-4.5 rounded-full bg-white shadow-xs transition-transform ${
              checked ? 'translate-x-4' : 'translate-x-0'
            }`}
          />
        </label>
      </span>
    </div>
  )
}

export function VaultSettings({
  api,
}: {
  api: VaultApi
  effectiveTheme?: 'light' | 'dark'
}) {
  const [vaults, setVaults] = useState<ExtendedVault[]>([])
  const [templates, setTemplates] = useState<VaultTemplate[]>([])
  const [selectedId, setSelectedId] = useState<string>('')
  const [version, setVersion] = useState(0)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [loaded, setLoaded] = useState(false)

  const refresh = () => setVersion((n) => n + 1)

  useEffect(() => {
    let live = true
    setError('')
    setLoading(true)
    api<VaultListResponse>('/live/v2/vaults', { fresh: true })
      .then((res) => {
        if (!live) return
        const list = res.vaults ?? res.items ?? []
        setVaults(list)
        setTemplates(res.templates ?? [])
        setLoaded(true)
        setSelectedId((prev) => {
          if (prev && list.some((v) => v.id === prev)) return prev
          return list.find((v) => v.enabled)?.id ?? list[0]?.id ?? ''
        })
      })
      .catch((e) => {
        if (live) {
          setVaults([])
          setError(message(e))
        }
      })
      .finally(() => {
        if (live) setLoading(false)
      })
    window.addEventListener('vera-vaults-changed', refresh)
    return () => {
      live = false
      window.removeEventListener('vera-vaults-changed', refresh)
    }
  }, [api, version])

  const activeVault = vaults.find((v) => v.id === selectedId) ?? vaults[0] ?? null

  if (loading && !loaded) {
    return (
      <section
        aria-label="Obsidian 笔记库"
        className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] p-6 text-[13px] text-[var(--muted)]"
      >
        正在读取 Obsidian 笔记库配置…
      </section>
    )
  }

  if (error) {
    return (
      <section
        aria-label="Obsidian 笔记库"
        className="rounded-[14px] border border-[var(--danger-line)] bg-[var(--danger-bg)] p-5 flex items-center justify-between gap-3 text-[13px] text-[var(--danger)]"
        role="alert"
      >
        <span>{error}</span>
        <button type="button" className="mac-btn-secondary !h-[30px] shrink-0" onClick={refresh}>
          <RefreshCw className="w-3.5 h-3.5" />
          重试
        </button>
      </section>
    )
  }

  if (!activeVault) {
    return (
      <section
        aria-label="Obsidian 笔记库"
        className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] px-6 py-10"
      >
        <div className="max-w-[440px] mx-auto text-center space-y-3">
          <div className="w-11 h-11 rounded-xl border border-[var(--line)] bg-[var(--panel)] mx-auto flex items-center justify-center text-[var(--body-ink)]">
            <BookOpen className="w-5 h-5" />
          </div>
          <h2 className="text-[16px] font-semibold text-[var(--text)]">连接你的 Obsidian 笔记库</h2>
          <p className="text-[13px] text-[var(--muted)] leading-relaxed">
            开完会后，Vera 可把结构化会议纪要写入你指定的文件夹，支持一键跳回原话，并保留你在 Obsidian 中的手写修改。
          </p>
          <div className="pt-2">
            <button
              type="button"
              className="mac-btn-primary !h-[36px] !px-4"
              onClick={() => postNative({ action: 'chooseObsidianVault' })}
            >
              <FolderOpen className="w-4 h-4" />
              选择 Obsidian 笔记库…
            </button>
          </div>
        </div>
      </section>
    )
  }

  return (
    <div className="space-y-4" aria-label="Obsidian 笔记库">
      {vaults.length > 1 && (
        <div className="flex flex-wrap items-center gap-2">
          {vaults.map((v) => (
            <button
              key={v.id}
              type="button"
              onClick={() => setSelectedId(v.id)}
              className={`h-[32px] px-3 rounded-lg border text-[12.5px] font-medium transition-colors cursor-pointer ${
                v.id === activeVault.id
                  ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                  : 'border-[var(--border)] bg-[var(--raised)] text-[var(--body-ink)] hover:border-[var(--border-strong)]'
              }`}
            >
              {v.name || v.label || '笔记库'}
            </button>
          ))}
        </div>
      )}

      <VaultTwoCardEditor
        key={`${activeVault.id}:${activeVault.epoch}`}
        api={api}
        vault={activeVault}
        templates={templates}
        onChanged={() => window.dispatchEvent(new Event('vera-vaults-changed'))}
      />

      <p className="text-[12px] text-[var(--muted)] px-1">
        写入前核对文件指纹，保留外部手改不覆盖；断开连接仅移除本机授权记录，不删除库内已导出文件。
      </p>
    </div>
  )
}

function VaultTwoCardEditor({
  api,
  vault: v,
  templates,
  onChanged,
}: {
  api: VaultApi
  vault: ExtendedVault
  templates: VaultTemplate[]
  onChanged: () => void
}) {
  const [folder, setFolder] = useState(v.folder || 'Vera')
  const [shared, setShared] = useState(Boolean(v.shared))
  const [auto, setAuto] = useState(v.shared ? false : Boolean(v.auto))
  const [quotes, setQuotes] = useState(Boolean(v.quotes))
  const [includeNote, setIncludeNote] = useState((v.outputs ?? []).includes('note'))
  const [includeTranscript, setIncludeTranscript] = useState((v.outputs ?? []).includes('transcript'))
  const [template, setTemplate] = useState(v.template || 'project')
  const [templateLayout, setTemplateLayout] = useState<VaultLayout | undefined>(
    v.template_layout && Object.keys(v.template_layout).length > 0 ? v.template_layout : undefined,
  )
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const [ack, setAck] = useState(false)
  const [busy, setBusy] = useState(false)
  const [confirmDisconnect, setConfirmDisconnect] = useState(false)
  const [feedback, setFeedback] = useState<{ tone: 'ok' | 'err'; text: string } | null>(null)

  const displayName = v.name || v.label || 'Obsidian 笔记库'
  const shortId = v.short_id || v.id.slice(-6)
  const vaultNotReady = Boolean(v.status && v.status !== 'ready')
  const folderTrimmed = folder.trim() || 'Vera'
  const effectiveAuto = shared ? false : auto
  const nextOutputs = buildSelectedOutputs(includeNote, includeTranscript)

  const hasLegacyExtraGrants =
    (v.read_folders?.length ?? 0) > 0 ||
    (v.match_folders?.length ?? 0) > 0 ||
    (v.purposes?.length ?? 0) > 0 ||
    Object.keys(v.folders ?? {}).length > 0 ||
    (v.outputs ?? []).some((k) => !['minutes', 'note', 'transcript'].includes(k))

  const writeScopeChanged =
    !v.enabled ||
    Boolean(v.paused) ||
    folderTrimmed !== (v.folder || 'Vera') ||
    shared !== Boolean(v.shared) ||
    effectiveAuto !== (v.shared ? false : Boolean(v.auto)) ||
    quotes !== Boolean(v.quotes) ||
    !sameStringSet(nextOutputs, v.outputs ?? [])

  const savedLayoutJson = JSON.stringify(
    v.template_layout && Object.keys(v.template_layout).length > 0 ? v.template_layout : null,
  )
  const draftLayoutJson = JSON.stringify(templateLayout ?? null)
  const templateChanged =
    template !== (v.template || 'project') || draftLayoutJson !== savedLayoutJson

  const needsVisibilityAck = writeScopeChanged || hasLegacyExtraGrants
  const isDirty = needsVisibilityAck || templateChanged
  const taskMode: 'checkbox' | 'plain' = templateLayout?.tasks ?? v.template_layout?.tasks ?? 'checkbox'
  const url = '/live/v2/vaults/' + encodeURIComponent(v.id)

  function markEdited() {
    setAck(false)
    setFeedback(null)
  }

  function handleTaskModeChange(nextTasks: 'checkbox' | 'plain') {
    const base: VaultLayout = templateLayout ?? {
      name: v.template_layout?.name || '默认模板',
      title_prefix: v.template_layout?.title_prefix || '',
      date_style: v.template_layout?.date_style || 'iso',
      tags: v.template_layout?.tags || [],
      properties: v.template_layout?.properties || {},
      tasks: nextTasks,
    }
    setTemplateLayout({ ...base, tasks: nextTasks })
    setFeedback(null)
  }

  async function handleSave() {
    if (busy || !isDirty || (needsVisibilityAck && !ack)) return
    setBusy(true)
    setFeedback(null)
    try {
      const body = {
        expected_epoch: v.epoch,
        enabled: true,
        paused: false,
        folder: folderTrimmed,
        folders: {},
        knowledge_modes: {},
        shared,
        auto: effectiveAuto,
        outputs: nextOutputs,
        quotes,
        template,
        ...(templateLayout ? { template_layout: templateLayout } : {}),
        template_sections:
          template !== (v.template || 'project') ? [] : (v.template_sections ?? []),
        read_folders: [],
        match_folders: [],
        purposes: [],
        ack_local_visibility: needsVisibilityAck ? ack : false,
      }
      await api(url, { method: 'PUT', body })
      setAck(false)
      setFeedback({ tone: 'ok', text: 'Obsidian 导出设置已保存。' })
      onChanged()
    } catch (e) {
      setFeedback({ tone: 'err', text: message(e) })
    } finally {
      setBusy(false)
    }
  }

  async function handleDisconnect() {
    if (busy) return
    setBusy(true)
    setFeedback(null)
    try {
      await api(url, { method: 'DELETE', body: { expected_epoch: v.epoch } })
      setConfirmDisconnect(false)
      onChanged()
    } catch (e) {
      setFeedback({ tone: 'err', text: message(e) })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="space-y-4">
      {/* Card 1: Connection Status & Relocation Recovery */}
      <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] overflow-hidden">
        <div className="px-5 py-4 flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <h2 className="text-[15px] font-semibold text-[var(--text)]">{displayName}</h2>
              {vaultNotReady ? (
                <span className="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-[11.5px] font-medium bg-[var(--warning-bg)] text-[var(--warning)] border border-[var(--warning-line)]">
                  位置需重连
                </span>
              ) : v.enabled && !v.paused ? (
                <span className="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-[11.5px] font-medium bg-[var(--success-bg)] text-[var(--success)] border border-[var(--success-line)]">
                  <span className="w-1.5 h-1.5 rounded-full bg-current" />
                  已连接
                </span>
              ) : (
                <span className="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-[11.5px] font-medium bg-[var(--panel)] text-[var(--muted)] border border-[var(--line)]">
                  {v.paused ? '已暂停' : '待启用写入'}
                </span>
              )}
            </div>
            <p className="text-[12px] text-[var(--muted)] mt-0.5 tabular">
              标识 · {shortId} · 存入路径 {v.folder || 'Vera'}
            </p>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              disabled={busy}
              className="mac-btn-secondary !h-[30px] !px-3 text-[12.5px]"
              onClick={() => postNative({ action: 'chooseObsidianVault' })}
            >
              更换库…
            </button>
            <button
              type="button"
              disabled={busy}
              className="mac-btn-ghost !h-[30px] !px-2.5 text-[12.5px]"
              onClick={() => setConfirmDisconnect((x) => !x)}
            >
              断开
            </button>
          </div>
        </div>

        {vaultNotReady && (
          <div className="px-5 py-3.5 border-t border-[var(--line)] bg-[var(--warning-bg)] space-y-2 text-[12.5px]">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <span className="inline-flex items-center gap-1.5 text-[var(--warning)] font-medium">
                <AlertTriangle className="w-4 h-4 shrink-0" />
                库文件夹已被移动或重命名，请重新选择原目录恢复连接。
              </span>
              <button
                type="button"
                disabled={busy}
                className="mac-btn-secondary !h-[28px] !px-3 text-[12px] shrink-0"
                onClick={() => postNative({ action: 'chooseObsidianVault' })}
              >
                重新定位库目录…
              </button>
            </div>
            {v.relocation_meeting_id && v.relocation_artifact_id && (
              <VaultRelocation
                api={api}
                v={v}
                mid={v.relocation_meeting_id}
                aid={v.relocation_artifact_id}
                onChanged={onChanged}
              />
            )}
          </div>
        )}

        {confirmDisconnect && (
          <div className="px-5 py-3.5 border-t border-[var(--line)] bg-[var(--panel)]/65 flex flex-wrap items-center justify-between gap-3 text-[12.5px]">
            <span className="text-[var(--body-ink)]">
              断开后不再向此库写入新纪要，也不会删除库内已经导出的任何笔记文件。
            </span>
            <div className="flex items-center gap-2 shrink-0">
              <button
                type="button"
                disabled={busy}
                className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
                onClick={() => setConfirmDisconnect(false)}
              >
                保留连接
              </button>
              <button
                type="button"
                disabled={busy}
                className="mac-btn-danger !h-[28px] !px-3 text-[12px]"
                onClick={() => void handleDisconnect()}
              >
                确认断开
              </button>
            </div>
          </div>
        )}
      </section>

      {/* Card 2: Export Rules, Shared Lock, Consent Gate & Advanced Template Drawer */}
      <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] overflow-hidden mac-settings-list">
        {/* Row 1: Target Folder */}
        <div className="px-5 py-4 flex flex-wrap items-center justify-between gap-4">
          <div className="min-w-0 flex-1">
            <label
              htmlFor="obsidian-folder-input"
              className="block text-[13.5px] font-medium text-[var(--text)]"
            >
              存入文件夹
            </label>
            <p className="text-[12px] text-[var(--muted)] mt-0.5 leading-relaxed">
              填写库内相对目录；每场会议写入结构化 Markdown 纪要，不改动库内其他既有知识页。
            </p>
          </div>
          <div className="shrink-0 w-full sm:w-auto">
            <input
              id="obsidian-folder-input"
              type="text"
              disabled={busy}
              value={folder}
              placeholder="Vera"
              onChange={(e) => {
                setFolder(e.target.value)
                markEdited()
              }}
              className="vera-field !h-[34px] sm:!w-[216px]"
            />
          </div>
        </div>

        {/* Row 2: Shared / Cloud-Sync Manual Lock */}
        <SettingToggleRow
          id="obsidian-shared-toggle"
          title="此库使用云盘或多设备同步（仅允许手动同步）"
          description="适用于 iCloud、Dropbox、Obsidian Sync 等同步目录；开启后禁用后台自动写入，避免多端并发冲突。"
          checked={shared}
          disabled={busy}
          onChange={(next) => {
            setShared(next)
            if (next) setAuto(false)
            markEdited()
          }}
        />

        {/* Row 3: Auto Sync */}
        <SettingToggleRow
          id="obsidian-auto-toggle"
          title="会后自动同步"
          description={
            shared
              ? '已开启云盘/多设备同步保护，仅允许在会议纪要页手动点击同步。'
              : '仅对新结束且已核对完整的会议生效；检测到外部手改时不会自动覆盖。'
          }
          checked={effectiveAuto}
          disabled={busy || shared}
          onChange={(next) => {
            setAuto(next)
            markEdited()
          }}
        />

        {/* Row 4: Short Quotes */}
        <SettingToggleRow
          id="obsidian-quotes-toggle"
          title="附带原话短引文"
          description="在导出的纪要事项下附带核验过的原话短摘录；关闭时仅保留回链定位锚点。"
          checked={quotes}
          disabled={busy}
          onChange={(next) => {
            setQuotes(next)
            markEdited()
          }}
        />

        {/* Row 5: Personal Notes */}
        <SettingToggleRow
          id="obsidian-note-toggle"
          title="附带我的手记"
          description="默认关闭；开启后将你本人的会中手记单独导出为独立笔记，不混入他人发言。"
          checked={includeNote}
          disabled={busy}
          onChange={(next) => {
            setIncludeNote(next)
            markEdited()
          }}
        />

        {/* Row 6: Full Transcript */}
        <SettingToggleRow
          id="obsidian-transcript-toggle"
          title="附带完整逐字稿"
          description="默认关闭；长会议逐字稿体积较大，通常从纪要回链跳回 Vera 查看原话即可。"
          checked={includeTranscript}
          disabled={busy}
          onChange={(next) => {
            setIncludeTranscript(next)
            markEdited()
          }}
        />

        {/* Advanced Drawer: Template & Task Format */}
        <div className="px-5 py-3.5">
          <button
            type="button"
            aria-expanded={advancedOpen}
            onClick={() => setAdvancedOpen((x) => !x)}
            className="w-full flex items-center justify-between gap-3 text-left text-[13px] font-medium text-[var(--body-ink)] hover:text-[var(--text)] transition-colors cursor-pointer"
          >
            <span>模板与任务格式</span>
            <ChevronDown
              className={`w-4 h-4 text-[var(--muted)] shrink-0 transition-transform duration-150 ${
                advancedOpen ? 'rotate-180' : ''
              }`}
            />
          </button>

          {advancedOpen && (
            <div className="mt-3.5 pt-3.5 border-t border-[var(--line)] space-y-3.5 text-[13px]">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                {templates.length > 0 && (
                  <div className="space-y-1.5">
                    <label
                      htmlFor="obsidian-template-select"
                      className="block text-[12.5px] font-medium text-[var(--body-ink)]"
                    >
                      纪要导出模板
                    </label>
                    <select
                      id="obsidian-template-select"
                      value={template}
                      disabled={busy}
                      onChange={(e) => {
                        setTemplate(e.target.value)
                        setFeedback(null)
                      }}
                      className="vera-select w-full"
                    >
                      {templates.map((t) => (
                        <option key={t.id} value={t.id}>
                          {t.label}
                        </option>
                      ))}
                    </select>
                  </div>
                )}
                <div className="space-y-1.5">
                  <label
                    htmlFor="obsidian-task-format-select"
                    className="block text-[12.5px] font-medium text-[var(--body-ink)]"
                  >
                    待办任务格式
                  </label>
                  <select
                    id="obsidian-task-format-select"
                    value={taskMode}
                    disabled={busy}
                    onChange={(e) =>
                      handleTaskModeChange(e.target.value as 'checkbox' | 'plain')
                    }
                    className="vera-select w-full"
                  >
                    <option value="checkbox">首发任务保留复选框（- [ ]）</option>
                    <option value="plain">使用普通文本清单（- ）</option>
                  </select>
                </div>
              </div>

              <VaultTemplateDesigner
                value={templateLayout}
                onApply={(layout) => {
                  setTemplateLayout(layout)
                  setFeedback(null)
                }}
              />
            </div>
          )}
        </div>

        {/* Informed Consent Gate & Save Footer */}
        <div className="px-5 py-4 bg-[var(--panel)]/55 space-y-3">
          {needsVisibilityAck && (
            <div className="space-y-1.5">
              {hasLegacyExtraGrants && (
                <p className="text-[12px] text-[var(--warning)]">
                  检测到旧版库内读取或额外导出类别授权；本次保存将收敛为仅向所选文件夹导出当前勾选的纪要内容。
                </p>
              )}
              <label className="flex items-start gap-2.5 text-[12.5px] text-[var(--body-ink)] cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={ack}
                  disabled={busy}
                  onChange={(e) => setAck(e.target.checked)}
                  className="mac-checkbox mt-0.5 shrink-0"
                />
                <span className="leading-relaxed">
                  我已核对存入文件夹与导出范围；若该库开启云盘或多设备同步，写入的笔记可能同步至第三方服务
                </span>
              </label>
            </div>
          )}

          <div className="flex items-center justify-end gap-2.5">
            <button
              type="button"
              disabled={busy || !isDirty || (needsVisibilityAck && !ack)}
              onClick={() => void handleSave()}
              className="mac-btn-primary !h-[32px] !px-4 text-[12.5px]"
            >
              {busy ? '保存中…' : !v.enabled ? '启用并保存' : '保存设置'}
            </button>
          </div>
        </div>
      </section>

      {feedback && (
        <p
          role={feedback.tone === 'err' ? 'alert' : 'status'}
          className={`text-[12.5px] px-1 ${
            feedback.tone === 'err' ? 'text-[var(--danger)]' : 'text-[var(--success)]'
          }`}
        >
          {feedback.text}
        </p>
      )}
    </div>
  )
}
