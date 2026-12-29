import { useEffect, useRef, useState } from 'react'
import { BookOpen, ChevronDown, FolderOpen, RefreshCw } from 'lucide-react'
import { postNative } from '../../lib/nativeBridge'
import {
  allowsStandaloneTranscript,
  message,
  type Vault,
  type VaultApi,
  type VaultIndex,
  type VaultLayout,
  type VaultTemplate,
} from '../../lib/vaultTypes'
import { VaultTemplateDesigner } from './VaultTemplateDesigner'

type ExtendedVault = Vault & {
  label?: string
  short_id?: string
}

type VaultListResponse = Partial<VaultIndex> & {
  items?: ExtendedVault[]
  vaults?: ExtendedVault[]
}

function validFolder(folder: string) {
  const parts = folder.split('/')
  return folder.length <= 1024 && parts.length <= 14 &&
    parts.every(part => part.length > 0 && part.trim() === part && !part.startsWith('.') && !part.endsWith('.') &&
      !/[\x00-\x1f\x7f\\:*?"<>|#^\[\]]/.test(part) && new TextEncoder().encode(part).length <= 240)
}

function sameStringList(a: string[], b: string[]): boolean {
  return a.length === b.length && a.every((x, idx) => x === b[idx])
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
  onConnected,
}: {
  api: VaultApi
  effectiveTheme?: 'light' | 'dark'
  onConnected?: (vaultId: string) => void
}) {
  const [vaults, setVaults] = useState<ExtendedVault[]>([])
  const [templates, setTemplates] = useState<VaultTemplate[]>([])
  const [selectedId, setSelectedId] = useState<string>('')
  const [version, setVersion] = useState(0)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [loaded, setLoaded] = useState(false)

  const known = useRef<Set<string> | null>(null)
  const [notice, setNotice] = useState('')
  const [pickerError, setPickerError] = useState('')
  const refresh = () => setVersion((n) => n + 1)

  function chooseVault() {
    setPickerError('')
    setNotice('')
    try {
      if (postNative({ action: 'chooseObsidianVault' })) return
    } catch { /* The native window may have closed. */ }
    setPickerError('未能打开笔记库选择窗口，请在桌面应用中重试。')
  }

  useEffect(() => {
    let live = true
    setError('')
    setLoading(true)
    api<VaultListResponse>('/live/v2/vaults', { fresh: true })
      .then((res) => {
        if (!live) return
        const list = res.vaults ?? res.items ?? []
        const added = known.current && list.filter(v => !known.current!.has(v.id))
        known.current = new Set(list.map(v => v.id))
        setVaults(list)
        setTemplates(res.templates ?? [])
        setLoaded(true)
        setSelectedId((prev) => {
          if (added?.length === 1) return added[0].id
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
    const picker = <div className="pt-2">
      <button type="button" className="mac-btn-primary !h-[36px] !px-4" onClick={chooseVault}>
        <FolderOpen className="w-4 h-4" />
        选择 Obsidian 笔记库…
      </button>
      {pickerError && <p role="alert" className="mt-3 text-[13px] text-[var(--danger)]">{pickerError}</p>}
    </div>
    if (onConnected) return <section aria-label="Obsidian 笔记库">
      <p>选择本机私人笔记库。连接后先预览，确认后才会写入。</p>
      {picker}
    </section>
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
            选择已有的私人笔记库。连接后可把当前纪要存为 Markdown，库内已有内容会保留。
          </p>
          {picker}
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
              aria-pressed={activeVault.id === v.id}
              onClick={() => { setNotice(''); setSelectedId(v.id) }}
              className={`h-[32px] px-3 rounded-lg border text-[12.5px] font-medium transition-colors cursor-pointer ${
                v.id === activeVault.id
                  ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                  : 'border-[var(--border)] bg-[var(--raised)] text-[var(--body-ink)] hover:border-[var(--border-strong)]'
              }`}
            >
              {v.name || v.label || '笔记库'} · {v.short_id || v.id.slice(-6)}
            </button>
          ))}
        </div>
      )}

      {notice && <p role="status" className="text-[13px] text-[var(--success)]">{notice}</p>}
      {pickerError && <p role="alert" className="text-[13px] text-[var(--danger)]">{pickerError}</p>}
      <VaultEditor
        key={`${activeVault.id}:${activeVault.epoch}`}
        api={api}
        vault={activeVault}
        templates={templates}
        onChoose={chooseVault}
        inline={Boolean(onConnected)}
        onChanged={id => {
          setNotice(id ? '笔记库设置已保存。' : '已断开连接，笔记库中的文件保留。')
          window.dispatchEvent(new Event('vera-vaults-changed'))
          if (id) onConnected?.(id)
        }}
      />
    </div>
  )
}

function VaultEditor({
  api,
  vault: v,
  templates,
  inline,
  onChoose,
  onChanged,
}: {
  api: VaultApi
  vault: ExtendedVault
  templates: VaultTemplate[]
  inline: boolean
  onChoose: () => void
  onChanged: (id?: string) => void
}) {
  const originalFolder = v.folders?.minutes ?? v.folder
  const [transcriptPath, setTranscriptPath] = useState<string | null>(null)
  const [folder, setFolder] = useState(originalFolder || 'Vera')
  const [shared, setShared] = useState(Boolean(v.shared || v.sync_location))
  const [auto, setAuto] = useState(Boolean(v.document_auto))
  const [standalone, setStandalone] = useState(allowsStandaloneTranscript(v))
  const [includeTranscript, setIncludeTranscript] = useState(Boolean(v.document_transcript))
  const [legacyAuto, setLegacyAuto] = useState(Boolean(v.auto && v.enabled))
  const [quotes, setQuotes] = useState(Boolean(v.quotes))
  const [includeNote, setIncludeNote] = useState((v.outputs ?? []).includes('note'))
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const [template, setTemplate] = useState(v.template || 'project')
  const [templateLayout, setTemplateLayout] = useState<VaultLayout | undefined>(
    v.template_layout && Object.keys(v.template_layout).length > 0 ? v.template_layout : undefined,
  )
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const [designerSyncVersion, setDesignerSyncVersion] = useState(0)
  const [ack, setAck] = useState(false)
  const [busy, setBusy] = useState(false)
  const [confirmDisconnect, setConfirmDisconnect] = useState(false)
  const [feedback, setFeedback] = useState<{ tone: 'ok' | 'err'; text: string } | null>(null)

  const displayName = v.name || v.label || 'Obsidian 笔记库'
  const shortId = v.short_id || v.id.slice(-6)
  const folderTrimmed = folder.trim()
  const folderOK = validFolder(folderTrimmed)
  const effectiveAuto = !shared && auto
  const withTranscript = !shared && includeTranscript
  const transcriptEnabled = withTranscript || standalone
  const standaloneChanged = standalone !== allowsStandaloneTranscript(v)
  const effectiveLegacyAuto = !shared && legacyAuto
  // Keep independent output, read and relation grants untouched. Only an
  // explicit change to a category can add or remove that category.
  const savedOutputs = v.outputs ?? []
  // Preserve the destination of every independently granted file. The folder
  // field is shared by all categories that have no per-category override.
  const separateFolder = !!v.folders?.minutes || savedOutputs.some(k => k !== 'minutes')
  const defaultTranscriptFolder = v.folders?.transcript ?? (
    separateFolder && savedOutputs.includes('transcript') ? v.folder : folderTrimmed
  )
  const transcriptInput = transcriptPath ?? defaultTranscriptFolder
  const transcriptFolder = transcriptInput.trim()
  const transcriptOK = !transcriptEnabled || validFolder(transcriptFolder)
  const transcriptMoved = transcriptEnabled && transcriptFolder !== defaultTranscriptFolder
  const submitted = new Set(savedOutputs)
  submitted.add('minutes')
  if (includeNote) submitted.add('note')
  else submitted.delete('note')
  if (transcriptEnabled) submitted.add('transcript')
  else submitted.delete('transcript')
  const submittedOutputs = [...submitted]
  const restricted = inline && shared
  const hasLegacyExtraGrants = Boolean(v.read_folders?.length || v.match_folders?.length ||
    v.purposes?.length || savedOutputs.some(k => !['minutes', 'note', 'transcript'].includes(k)))
  const writeScopeChanged =
    transcriptMoved || standaloneChanged || !v.enabled || Boolean(v.paused) || folderTrimmed !== originalFolder ||
    shared !== Boolean(v.shared) || effectiveLegacyAuto !== Boolean(v.auto) ||
    effectiveAuto !== Boolean(v.document_auto) || withTranscript !== Boolean(v.document_transcript) ||
    quotes !== Boolean(v.quotes) || !sameStringList(submittedOutputs, savedOutputs)

  const savedLayoutJson = JSON.stringify(
    v.template_layout && Object.keys(v.template_layout).length > 0 ? v.template_layout : null,
  )
  const draftLayoutJson = JSON.stringify(templateLayout ?? null)
  const templateChanged =
    template !== (v.template || 'project') || draftLayoutJson !== savedLayoutJson

  const needsVisibilityAck = writeScopeChanged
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
    setDesignerSyncVersion((n) => n + 1)
    setFeedback(null)
  }

  async function handleSave() {
    if (busy || restricted || !folderOK || !transcriptOK || !isDirty || (needsVisibilityAck && !ack)) return
    setBusy(true)
    setFeedback(null)
    try {
      const body = {
        expected_epoch: v.epoch,
        enabled: true,
        paused: false,
        ...(!separateFolder ? { folder: folderTrimmed } : {}),
        ...(transcriptMoved || (separateFolder && (folderTrimmed !== originalFolder ||
          (transcriptEnabled && !savedOutputs.includes('transcript')))) ? {
          folders: { ...v.folders, ...(separateFolder ? { minutes: folderTrimmed } : {}),
            ...(transcriptEnabled ? { transcript: transcriptFolder } : {}) },
        } : {}),
        shared,
        auto: effectiveLegacyAuto,
        document_auto: effectiveAuto,
        document_transcript: withTranscript,
        ...(standaloneChanged ? { independent_transcript: standalone } : {}),
        outputs: submittedOutputs,
        quotes,
        template,
        ...(templateLayout ? { template_layout: templateLayout } : {}),
        template_sections:
          template !== (v.template || 'project') ? [] : (v.template_sections ?? []),
        ack_local_visibility: needsVisibilityAck ? ack : false,
      }
      const saved = await api<{ vault: Vault }>(url, { method: 'PUT', body })
      if (!mounted.current) return
      const updated = saved.vault
      if (!updated || updated.id !== v.id || !updated.enabled || updated.paused ||
          !Number.isInteger(updated.epoch) || updated.epoch <= v.epoch ||
          !sameStringList(updated.outputs ?? [], submittedOutputs) ||
          (updated.folders?.minutes ?? updated.folder) !== folderTrimmed ||
          allowsStandaloneTranscript(updated) !== standalone ||
          (transcriptEnabled && (updated.folders?.transcript ?? updated.folder) !== transcriptFolder) ||
          (!shared && updated.sync_location) || Boolean(updated.auto) !== effectiveLegacyAuto ||
          Boolean(updated.shared) !== shared || Boolean(updated.document_auto) !== effectiveAuto ||
          Boolean(updated.document_transcript) !== withTranscript) {
        throw Error('未确认设置已保存，请刷新后核对目标。')
      }
      setAck(false)
      onChanged(updated.id)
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
      if (!mounted.current) return
      setConfirmDisconnect(false)
      onChanged()
    } catch (e) {
      setFeedback({ tone: 'err', text: message(e) })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className={inline ? 'space-y-2 leading-5 [&>section>div]:py-2.5' : 'space-y-4'}>
      {/* Card 1: Connection Status */}
      <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] overflow-hidden">
        <div className="px-5 py-4 flex flex-wrap items-center justify-between gap-3">
          <div className={inline ? 'min-w-0 flex items-center gap-2 flex-wrap' : 'min-w-0'}>
            <div className="flex items-center gap-2 flex-wrap">
              <h2 className="text-[15px] font-semibold text-[var(--text)]">{displayName}</h2>
              {v.enabled && !v.paused ? (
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
              {shortId}{!inline && ` · ${originalFolder || 'Vera'}`}
            </p>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              disabled={busy}
              className="mac-btn-secondary !h-[30px] !px-3 text-[12.5px]"
              onClick={onChoose}
            >
              选择其他库…
            </button>
            {!inline && <button
              type="button"
              disabled={busy}
              className="mac-btn-ghost !h-[30px] !px-2.5 text-[12.5px]"
              onClick={() => setConfirmDisconnect((x) => !x)}
            >
              断开
            </button>}
          </div>
        </div>

        {v.paused && (
          <div className="px-5 py-3 border-t border-[var(--line)] bg-[var(--warning-bg)] text-[var(--warning)] text-[12.5px]">
            此库已暂停。若目录已移动，请重新选择原库。恢复前请核对笔记库和存放目录。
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
              {folderOK ? '纪要保存为 Markdown，更新时保留旧版。' : '请填写有效的库内子目录，例如 Vera/会议。'}
            </p>
          </div>
          <div className="shrink-0 w-full sm:w-auto">
            <input
              id="obsidian-folder-input"
              type="text"
              disabled={busy}
              value={folder}
              placeholder="Vera"
              aria-invalid={!folderOK}
              onChange={(e) => {
                setFolder(e.target.value)
                markEdited()
              }}
              className="vera-field !h-[34px] sm:!w-[216px]"
            />
          </div>
        </div>

        <SettingToggleRow
          id="obsidian-auto-toggle"
          title="会后自动存入纪要"
          description={shared ? '共享或同步目录无法存放私人正文。' :
            '仅对启用后新建的会议生效。只写自动生成的正文，手动修订后由你更新笔记。'}
          checked={effectiveAuto}
          disabled={busy || shared}
          onChange={next => { setAuto(next); markEdited() }}
        />

        <SettingToggleRow
          id="obsidian-transcript-toggle"
          title="同时存入完整转写"
          description={withTranscript && transcriptFolder !== folderTrimmed
            ? '定稿转写单独存入 ' + transcriptFolder + '。'
            : '完整转写单独存放，不含录音和个人手记。'}
          checked={withTranscript}
          disabled={busy || shared}
          onChange={next => { setIncludeTranscript(next); markEdited() }}
        />

        {!inline && <SettingToggleRow
          id="obsidian-standalone-transcript"
          title="允许单独存入完整转写"
          description={'在「会议文件」中手动存入 ' + transcriptFolder + '，不附带纪要、手记或录音。'}
          checked={standalone}
          disabled={busy}
          onChange={next => { setStandalone(next); markEdited() }}
        />}

        {!inline && transcriptEnabled && <div className="px-5 py-4 flex flex-wrap items-center justify-between gap-4">
          <div className="min-w-0 flex-1">
            <label htmlFor="obsidian-transcript-folder" className="block text-[13.5px] font-medium text-[var(--text)]">
              完整转写文件夹
            </label>
            <p className="text-[12px] text-[var(--muted)] mt-0.5 leading-relaxed">
              {transcriptOK ? '更改后，新写入的转写存到此处，已有文件保留在原处。' : '请填写有效的库内子目录，例如 Vera/转写。'}
            </p>
          </div>
          <input id="obsidian-transcript-folder" type="text" className="vera-field !h-[34px] sm:!w-[216px]"
            disabled={busy} value={transcriptInput} aria-invalid={!transcriptOK}
            onChange={e => { setTranscriptPath(e.target.value); markEdited() }} />
        </div>}

        <SettingToggleRow
          id="obsidian-shared-toggle"
          title="共享或多设备同步库"
          description={v.sync_location ? '检测到同步目录。请另选本机私人库。' :
            '使用 Obsidian Sync、云盘或多人共用时请打开。私人正文仅能写入本机私人库。'}
          checked={shared}
          disabled={busy || v.sync_location === true}
          onChange={next => {
            setShared(next)
            if (next) { setAuto(false); setIncludeTranscript(false); setLegacyAuto(false) }
            markEdited()
          }}
        />

        {!inline && <div className="px-5 py-3.5">
          <button
            type="button"
            aria-expanded={advancedOpen}
            onClick={() => setAdvancedOpen((x) => !x)}
            className="w-full flex items-center justify-between gap-3 text-left text-[13px] font-medium text-[var(--body-ink)] hover:text-[var(--text)] transition-colors cursor-pointer"
          >
            <span>其他归档选项</span>
            <ChevronDown
              className={`w-4 h-4 text-[var(--muted)] shrink-0 transition-transform duration-150 ${
                advancedOpen ? 'rotate-180' : ''
              }`}
            />
          </button>

          {advancedOpen && (
            <div className="mt-3.5 pt-3.5 border-t border-[var(--line)] space-y-3.5 text-[13px]">
              <p className="text-[12px] text-[var(--muted)]">
                以下选项用于单独归档和历史核对稿。当前纪要按阅读时的内容保存，使用普通列表。
              </p>
              {v.auto && <SettingToggleRow
                id="obsidian-legacy-auto"
                title="沿用旧版自动归档"
                description="只保留此前获准的类别，不会自动存入新正文。"
                checked={effectiveLegacyAuto}
                disabled={busy || shared}
                onChange={next => { setLegacyAuto(next); markEdited() }}
              />}
              <SettingToggleRow
                id="obsidian-quotes-toggle"
                title="附带原话短引文"
                description="在历史核对稿中附加核验过的原话摘录。"
                checked={quotes} disabled={busy}
                onChange={next => { setQuotes(next); markEdited() }}
              />
              <SettingToggleRow
                id="obsidian-note-toggle"
                title="允许单独存入个人手记"
                description="可在会议文件中单独选择手记，正文中不会附带。"
                checked={includeNote} disabled={busy}
                onChange={next => { setIncludeNote(next); markEdited() }}
              />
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
                key={designerSyncVersion}
                value={templateLayout}
                onApply={(layout) => {
                  setTemplateLayout(layout)
                  setFeedback(null)
                }}
              />
            </div>
          )}
        </div>}

        {/* Confirm the actual destination and scope before enabling writes. */}
        <div className="px-5 py-4 bg-[var(--panel)]/55 space-y-3">
          {restricted ? (
            <p role="status" className="text-[13px] text-[var(--warning)]">请选择本机私人笔记库以存入正文。</p>
          ) : needsVisibilityAck && (
            <div className="space-y-1.5">
              {hasLegacyExtraGrants && (
                <p className="text-[12px] text-[var(--warning)]">
                  已有的库内读取和其他归档权限会保留。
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
                  {shared ? '我已核对存入文件夹与导出范围。共享库不能存入私人正文。' :
                    '我确认这是本机私人库，已核对目录和写入范围。笔记以明文保存，插件或同步服务可能读取。'}
                </span>
              </label>
            </div>
          )}

          <div className="flex items-center justify-end gap-2.5">
            <button
              type="button"
              disabled={busy || restricted || !folderOK || !transcriptOK || !isDirty || (needsVisibilityAck && !ack)}
              onClick={() => void handleSave()}
              className="mac-btn-primary !h-[32px] !px-4 text-[12.5px]"
            >
              {busy ? '保存中…' : inline ? '连接并预览' : !v.enabled ? '启用并保存' : '保存设置'}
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
