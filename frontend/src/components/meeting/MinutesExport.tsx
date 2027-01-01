import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { message, type Vault, type VaultDocument, type VaultIndex } from '../../lib/vaultTypes'
import { postNative } from '../../lib/nativeBridge'
import { VaultSettings } from '../settings/VaultSettings'
import type { LocalApi } from './LocalMeetingMaterials'
import { MinutesSheet } from './MinutesSheet'

type Kind = 'minutes' | 'transcript'
type ExportItem = {
  kind: Kind
  state: string
  path?: string
  previous_path?: string
  content?: string
  edited?: boolean
  message?: string
  source_revision?: number
  vault_id?: string
  draft?: boolean
}

type Result = { items: ExportItem[]; complete?: boolean; receipt?: string; message?: string }
type Target = { vault: Vault; document?: VaultDocument }
type Preview = { target: Target; items: ExportItem[]; receipt: string; kinds: Kind[] }

interface Props {
  api: LocalApi
  base: string
  revision: number
  draft: boolean
  disabled: boolean
  renderBody: (markdown: string) => ReactNode
  onHint: (text: string) => void
  onSolePrivateVaultChange?: (vault: Vault | null) => void
  onBusyChange?: (busy: boolean) => void
  autoWriteRequest?: { seq: number; revision: number; vaultId: string } | null
  isAutoWriteConsumed?: (seq: number) => boolean
  onConsumeAutoWrite?: (seq: number) => void
  onAutoWriteResult?: (outcome: {
    ok: boolean
    revision: number
    vaultName: string
    vaultId: string
    error?: string
  }) => void
  onVaultSynced?: (info: { revision: number; vaultId: string }) => void
}

function canOpen(doc: VaultDocument | undefined, revision: number, draft: boolean) {
  return doc?.state === 'current' && !!doc.id && doc.source_revision === revision &&
    doc.draft === draft &&
    (!doc.transcript_state || doc.transcript_state === 'current')
}

function shared(vault: Vault) {
  return vault.shared || vault.sync_location === true
}

function destination(vault: Vault) {
  return vault.name + ' / ' + (vault.folders?.minutes ?? vault.folder) + (shared(vault) ? ' · 共享或同步库' : '')
}

function isDocBlocked(doc: VaultDocument | undefined) {
  if (!doc) return true
  const blocked = ['stale', 'blocked', 'excluded', 'missing', 'pending']
  return blocked.includes(doc.state) || Boolean(doc.transcript_state && blocked.includes(doc.transcript_state))
}

function hasEditedConflict(items: ExportItem[]) {
  return items.some(item => item.state === 'preview' &&
    (item.edited || item.content?.includes('\n> 上版有库内编辑，保留在原页，未自动合入。\n')))
}

function targetHint(target: Target | undefined, revision: number, draft: boolean) {
  const doc = target?.document
  if (!doc || !target) return ''
  if (canOpen(doc, revision, draft)) return destination(target.vault) + ' · 已写入当前版'
  if (doc.message) return doc.message
  if (doc.state === 'excluded') return '已排除本场写入，可在会议文件中管理。'
  if (doc.state === 'current' && doc.transcript_state && doc.transcript_state !== 'current') return '定稿转写尚未确认存入。'
  if (doc.state === 'outdated' || doc.state === 'current') return '正文已修改，尚未更新笔记'
  if (!shared(target.vault) && doc.state === 'not_saved') {
    return destination(target.vault) + (draft && target.vault.document_transcript ? ' · 含完整转写' : ' · 仅含当前纪要')
  }
  return ''
}

// Read the sealed file, including its warnings. Unknown or older layouts
// fall back to the original preview and never borrow text from the editor.
function filePreview(item: ExportItem, renderBody?: Props['renderBody']) {
  const source = item.content
  const raw = source && <pre className="max-h-[35vh] overflow-auto vera-scroll whitespace-pre-wrap break-words rounded-xl bg-[var(--panel)] p-4 font-sans text-[14px] leading-6">{source}</pre>
  const file = <p className="text-[13px] font-medium">{item.kind === 'minutes' ? '会议纪要' : '定稿转写'} · {item.path}
    {item.state === 'unchanged' && ' · 已存入，无需重复写入'}</p>
  if (!renderBody || !source || item.kind !== 'minutes') return <>{file}{raw}</>

  const [properties, heading, notices, ...paragraphs] = source.split('\n\n')
  if (!properties.startsWith('---\nvera_id: ') || !properties.endsWith('\n---') ||
      !heading?.startsWith('# ') || !notices?.startsWith('> 本页记录发布时') || !paragraphs.join('').trim()) {
    return <>{file}{raw}</>
  }
  // The file writer escapes Markdown punctuation. Decode only printable
  // numbers for React text nodes, never as HTML or executable links.
  const readable = (value: string) => value.replace(/&#(\d{2,3});/g, (raw, digits) =>
    +digits >= 32 && +digits <= 126 ? String.fromCharCode(+digits) : raw)
  const warnings = notices.split('\n').slice(1).filter(line => !line.startsWith('> 上一版：') &&
    !line.startsWith('> 上版有库内编辑，')).map(line => line.replace(/^> /, ''))
  return <>
    <p className="font-medium">{readable(heading.slice(2))}</p>
    {warnings.length > 0 && <p className="text-[13px] text-[var(--muted)]">{warnings.join('')}</p>}
    <article aria-label="将存入的纪要正文" className="max-h-[35vh] overflow-auto vera-scroll rounded-xl bg-[var(--panel)] p-4">
      {renderBody(readable(paragraphs.join('\n\n')))}
    </article>
    <details className="pt-1">
      <summary className="cursor-pointer text-[13px] text-[var(--accent-ink)]">查看文件名和完整 Markdown</summary>
      {file}{raw}
    </details>
  </>
}

// Only the authenticated document status can establish that a note is current.
// The history may include older or separately authorized files from this meeting.
export function MinutesExport({
  api,
  base,
  revision,
  draft,
  disabled,
  renderBody,
  onHint,
  onSolePrivateVaultChange,
  onBusyChange,
  autoWriteRequest,
  isAutoWriteConsumed,
  onConsumeAutoWrite,
  onAutoWriteResult,
  onVaultSynced,
}: Props) {
  const [targets, setTargets] = useState<Target[]>([])
  const [selected, setSelected] = useState('')
  const [sheet, setSheet] = useState<'connect' | 'choose' | 'preview' | null>(null)
  const [preview, setPreview] = useState<Preview | null>(null)
  const [busy, setBusy] = useState(false)
  const [shareConfirmed, setShareConfirmed] = useState(false)
  const [error, setError] = useState('')
  const active = useRef<AbortController | null>(null)
  const pendingAutoComboRef = useRef<{ revision: number; vaultId: string; vaultName: string } | null>(null)
  const inFlightAutoComboRef = useRef<{ revision: number; vaultId: string; vaultName: string } | null>(null)
  const url = base + '/exports'
  const sole = targets.length === 1 ? targets[0] : undefined
  const current = canOpen(sole?.document, revision, draft)
  const updating = !!sole?.document?.id || sole?.document?.state === 'outdated'
  const canOneClickPrivate = Boolean(
    sole && !shared(sole.vault) && !current && !updating && !isDocBlocked(sole.document),
  )

  function close() {
    setSheet(null)
    setPreview(null)
    setSelected('')
    setError('')
  }

  function cancelSheet() {
    const pending = pendingAutoComboRef.current
    pendingAutoComboRef.current = null
    close()
    if (pending) {
      onAutoWriteResult?.({
        ok: false,
        revision: pending.revision,
        vaultName: pending.vaultName,
        vaultId: pending.vaultId,
        error: '尚未确认写入，本机修改已保存',
      })
    }
  }

  function reportSolePrivate(list: Target[]) {
    if (!onSolePrivateVaultChange) return
    const only = list.length === 1 ? list[0] : undefined
    const isUpdating = Boolean(only?.document?.id) || only?.document?.state === 'outdated'
    if (only && !shared(only.vault) && !isUpdating && !isDocBlocked(only.document)) {
      onSolePrivateVaultChange(only.vault)
    } else {
      onSolePrivateVaultChange(null)
    }
  }

  async function readTargets(signal: AbortSignal) {
    const [index, history] = await Promise.all([
      api<VaultIndex>('/live/v2/vaults', { fresh: true, signal }),
      api<{ documents?: VaultDocument[] }>(url, { fresh: true, signal }),
    ])
    if (signal.aborted) return []
    const list = index.vaults
      .filter(v => v.enabled && !v.paused && (!draft || !shared(v)) && v.outputs.includes('minutes'))
      .map(vault => ({ vault, document: history.documents?.find(row => row.vault_id === vault.id) }))
    setTargets(list)
    reportSolePrivate(list)
    for (const row of list) {
      if (canOpen(row.document, revision, draft)) {
        onVaultSynced?.({ revision, vaultId: row.vault.id })
      }
    }
    onHint(list.length > 1 ? '可选择目标笔记库' : targetHint(list[0], revision, draft))
    return list
  }

  async function act(
    work: (signal: AbortSignal) => Promise<void>,
    opts?: { onFailed?: (errMessage: string) => void; suppressInlineError?: boolean },
  ) {
    if (active.current || disabled) return
    const ctrl = new AbortController()
    active.current = ctrl
    setBusy(true)
    setError('')
    try {
      await work(ctrl.signal)
    } catch (e) {
      if (!ctrl.signal.aborted) {
        const errText = message(e)
        setTargets([])
        reportSolePrivate([])
        setPreview(null)
        setSheet(null)
        if (!opts?.suppressInlineError) setError(errText)
        onHint('')
        opts?.onFailed?.(errText)
      }
    } finally {
      if (active.current === ctrl) {
        active.current = null
        setBusy(false)
      }
    }
  }

  function request(vault: Vault, kinds: Kind[], signal: AbortSignal, receipt?: string) {
    return api<Result>(url, {
      method: 'POST', signal,
      body: {
        vault_id: vault.id, kinds,
        ...(draft ? { draft_revision: revision } : {}),
        ...(receipt ? { mode: 'publish', receipt } : { mode: 'preview' }),
      },
    })
  }

  function check(result: Result, vault: Vault, kinds: Kind[], publishing: boolean) {
    const bad = result.items.find(item => !kinds.includes(item.kind) ||
      (item.vault_id !== undefined && item.vault_id !== vault.id) ||
      (item.draft !== undefined && item.draft !== draft) ||
      (item.state !== 'unchanged' && item.state !== (publishing ? 'written' : 'preview')))
    if (bad || result.complete === false || result.items.length !== kinds.length ||
        kinds.some(kind => !result.items.some(item => item.kind === kind))) {
      throw Error(bad?.message || result.message || '部分文件尚未确认写入，请检查记录后重新预览。')
    }
    const note = result.items.find(item => item.kind === 'minutes')!
    if (note.state === 'preview' && note.source_revision !== revision) {
      throw Error('正文已变化，请刷新纪要后重新预览。')
    }
  }

  async function publishInAct(value: Preview, signal: AbortSignal) {
    const { vault } = value.target
    if (shared(vault) && (draft || !shareConfirmed)) return
    // Never reuse a publish receipt after an ambiguous response.
    const result = await request(vault, value.kinds, signal, value.receipt)
    if (signal.aborted) return
    check(result, vault, value.kinds, true)
    close()
    const list = await readTargets(signal)
    if (signal.aborted) return
    const written = list.find(t => t.vault.id === vault.id)
    if (canOpen(written?.document, revision, draft)) onHint(targetHint(written, revision, draft))
    else throw Error('已提交写入，尚未确认当前版本。请先查看会议文件中的记录。')
  }

  function begin(vaultId?: string, forcePreview = false, fromAutoCombo = false, reqRevision = revision) {
    let resolvedVaultName = targets.find(t => t.vault.id === vaultId)?.vault.name || ''
    if (fromAutoCombo && vaultId) {
      inFlightAutoComboRef.current = {
        revision: reqRevision,
        vaultId,
        vaultName: resolvedVaultName || 'Obsidian',
      }
    }
    void act(
      async signal => {
        const list = await readTargets(signal)
        if (signal.aborted) return
        if (vaultId) {
          resolvedVaultName = list.find(t => t.vault.id === vaultId)?.vault.name || resolvedVaultName
          if (fromAutoCombo && inFlightAutoComboRef.current?.vaultId === vaultId) {
            inFlightAutoComboRef.current.vaultName = resolvedVaultName || 'Obsidian'
          }
        }
        if (list.length === 0 && !vaultId) {
          setSheet('connect')
          return
        }
        if (!vaultId && (list.length > 1 || (shared(list[0].vault) && !canOpen(list[0].document, revision, draft)))) {
          setSheet('choose')
          return
        }
        const target = vaultId ? list.find(t => t.vault.id === vaultId) : list[0]
        if (!target) throw Error('所选笔记库已不可用，请重新选择。')
        const { vault, document: doc } = target
        resolvedVaultName = vault.name
        if (fromAutoCombo && inFlightAutoComboRef.current?.vaultId === vault.id) {
          inFlightAutoComboRef.current.vaultName = vault.name
        }
        if (!doc || (doc.draft !== undefined && doc.draft !== draft) || (shared(vault) && doc.draft !== false)) {
          throw Error('未能确认当前稿件和目标笔记库，请刷新后重试。')
        }
        if (canOpen(doc, revision, draft)) {
          inFlightAutoComboRef.current = null
          pendingAutoComboRef.current = null
          close()
          if (fromAutoCombo) {
            onAutoWriteResult?.({ ok: true, revision: reqRevision, vaultName: vault.name, vaultId: vault.id })
            return
          }
          if (!postNative({ action: 'openObsidianArtifact', vaultId: vault.id, fileId: doc!.id! })) {
            setError('未能打开 Obsidian，请检查应用后再试。')
          }
          return
        }
        if (isDocBlocked(doc)) {
          throw Error(doc.message || '无法确认当前笔记，请先在会议文件中核对写入记录和授权。')
        }
        const kinds: Kind[] = draft && vault.document_transcript ? ['minutes', 'transcript'] : ['minutes']
        const result = await request(vault, kinds, signal)
        if (signal.aborted) return
        check(result, vault, kinds, false)
        if (result.items.every(item => item.state === 'unchanged')) {
          inFlightAutoComboRef.current = null
          pendingAutoComboRef.current = null
          close()
          await readTargets(signal)
          if (fromAutoCombo) {
            onAutoWriteResult?.({ ok: true, revision: reqRevision, vaultName: vault.name, vaultId: vault.id })
          }
          return
        }
        if (!result.receipt || result.items.some(item => item.state === 'preview' && (!item.content || !item.path))) {
          throw Error('预览不完整，未写入。请重新预览。')
        }
        const nextPreview: Preview = { target, items: result.items, receipt: result.receipt, kinds }
        const editedConflict = hasEditedConflict(result.items)
        const existingPathUpdate = Boolean(doc.id) || doc.state === 'outdated' ||
          result.items.some(item => Boolean(item.previous_path))
        const requiresSeparateConfirm =
          forcePreview || list.length > 1 || shared(vault) || editedConflict || existingPathUpdate
        if (!requiresSeparateConfirm) {
          await publishInAct(nextPreview, signal)
          if (!signal.aborted && fromAutoCombo) {
            inFlightAutoComboRef.current = null
            pendingAutoComboRef.current = null
            onAutoWriteResult?.({ ok: true, revision: reqRevision, vaultName: vault.name, vaultId: vault.id })
          }
          return
        }
        if (fromAutoCombo) {
          inFlightAutoComboRef.current = null
          pendingAutoComboRef.current = { revision: reqRevision, vaultId: vault.id, vaultName: vault.name }
        }
        setShareConfirmed(false)
        setPreview(nextPreview)
        setSheet('preview')
      },
      fromAutoCombo && vaultId
        ? {
            suppressInlineError: true,
            onFailed: errText => {
              inFlightAutoComboRef.current = null
              pendingAutoComboRef.current = null
              onAutoWriteResult?.({
                ok: false,
                revision: reqRevision,
                vaultName: resolvedVaultName || 'Obsidian',
                vaultId,
                error: errText,
              })
            },
          }
        : undefined,
    )
  }

  function publish(value: Preview) {
    const pending = pendingAutoComboRef.current
    void act(
      async signal => {
        await publishInAct(value, signal)
        if (!signal.aborted && pending) {
          pendingAutoComboRef.current = null
          onAutoWriteResult?.({
            ok: true,
            revision: pending.revision,
            vaultName: pending.vaultName,
            vaultId: pending.vaultId,
          })
        }
      },
      pending
        ? {
            suppressInlineError: true,
            onFailed: errText => {
              pendingAutoComboRef.current = null
              onAutoWriteResult?.({
                ok: false,
                revision: pending.revision,
                vaultName: pending.vaultName,
                vaultId: pending.vaultId,
                error: errText,
              })
            },
          }
        : undefined,
    )
  }

  useLayoutEffect(() => {
    onBusyChange?.(busy)
    return () => onBusyChange?.(false)
  }, [busy, onBusyChange])

  function abortUnfinishedAutoCombo() {
    const unfinished = inFlightAutoComboRef.current || pendingAutoComboRef.current
    inFlightAutoComboRef.current = null
    pendingAutoComboRef.current = null
    if (unfinished) {
      onAutoWriteResult?.({
        ok: false,
        revision: unfinished.revision,
        vaultName: unfinished.vaultName || 'Obsidian',
        vaultId: unfinished.vaultId,
        error: '写入已中断，尚未确认存入',
      })
    }
  }

  useLayoutEffect(() => {
    const reset = () => {
      active.current?.abort()
      active.current = null
      abortUnfinishedAutoCombo()
      setBusy(false)
      setPreview(null)
      setShareConfirmed(false)
      setSelected('')
      setSheet(previous => previous === 'connect' && !disabled ? previous : null)
      setTargets([])
      reportSolePrivate([])
      setError('')
      onHint('')
      if (!disabled) {
        const shouldAutoRun = Boolean(
          autoWriteRequest &&
            autoWriteRequest.revision === revision &&
            !(isAutoWriteConsumed?.(autoWriteRequest.seq)),
        )
        if (shouldAutoRun && autoWriteRequest) {
          onConsumeAutoWrite?.(autoWriteRequest.seq)
          begin(autoWriteRequest.vaultId, false, true, autoWriteRequest.revision)
        } else {
          void act(async signal => { await readTargets(signal) })
        }
      }
    }
    reset()
    window.addEventListener('vera-vaults-changed', reset)
    return () => {
      window.removeEventListener('vera-vaults-changed', reset)
      active.current?.abort()
      active.current = null
      abortUnfinishedAutoCombo()
      onHint('')
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, base, revision, draft, disabled, onHint])

  useLayoutEffect(() => {
    if (
      !disabled &&
      autoWriteRequest &&
      autoWriteRequest.revision === revision &&
      !(isAutoWriteConsumed?.(autoWriteRequest.seq))
    ) {
      active.current?.abort()
      active.current = null
      onConsumeAutoWrite?.(autoWriteRequest.seq)
      begin(autoWriteRequest.vaultId, false, true, autoWriteRequest.revision)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoWriteRequest, disabled, revision])

  const edited = preview ? hasEditedConflict(preview.items) : false
  const update = preview?.items.some(item => item.previous_path)
  const confirmShare = preview && shared(preview.target.vault)
  return <>
    {canOneClickPrivate && (
      <button
        type="button"
        disabled={disabled || busy}
        aria-label="预览内容与目标"
        title="先预览将写入的目录和正文"
        className="mac-btn-secondary !h-8 !px-2.5 !text-[12.5px]"
        onClick={() => begin(undefined, true)}
      >
        预览
      </button>
    )}
    <button type="button" disabled={disabled || busy} className="mac-btn-primary !h-8 !px-3 !text-[13px]"
      onClick={() => begin()}>
      {current ? '在 Obsidian 打开' : updating ? '更新笔记' : '存入 Obsidian'}
    </button>
    {error && <span role="alert" className="max-w-xs text-[12.5px] text-[var(--warning)] [overflow-wrap:anywhere]">{error}</span>}
    {sheet === 'connect' && <MinutesSheet title="连接 Obsidian" wide onClose={close}>
      <VaultSettings api={api} onConnected={id => {
        active.current?.abort()
        active.current = null
        close()
        begin(id, true)
      }} />
    </MinutesSheet>}
    {sheet === 'choose' && <MinutesSheet title={draft ? '选择私人笔记库' : '选择笔记库'} onClose={close} busy={busy} actions={<>
      <button className="mac-btn-secondary" onClick={close} disabled={busy}>取消</button>
      <button className="mac-btn-primary" disabled={!selected || busy} onClick={() => begin(selected)}>继续</button>
    </>}>
      <label className="flex flex-wrap gap-2 items-center">目标笔记库
        <select className="vera-select grow min-w-0 max-w-full" value={selected} disabled={busy}
          onChange={event => setSelected(event.target.value)}>
          <option value="">请选择…</option>
          {targets.map(({ vault }) => <option key={vault.id} value={vault.id}>
            {destination(vault)} · {vault.id.slice(-6)}
          </option>)}
        </select>
      </label>
    </MinutesSheet>}
    {sheet === 'preview' && preview && <MinutesSheet wide busy={busy}
      title={edited ? '笔记库中已有修改' : update ? '更新笔记' : '存入 Obsidian'} onClose={cancelSheet} actions={<>
        <p className="mr-auto text-[12.5px] leading-5 text-[var(--muted)]">
          {preview.kinds.includes('transcript') ? '包含完整定稿转写' : '仅含当前纪要'}，不含录音和个人手记。笔记以明文保存，插件也可能读取。
        </p>
        <button className="mac-btn-secondary" disabled={busy} onClick={cancelSheet}>取消</button>
        <button className="mac-btn-primary" disabled={busy || (!!confirmShare && !shareConfirmed)} onClick={() => publish(preview)}>
          {busy ? '正在写入…' : edited ? '另存新版' : update ? '确认更新' : '确认存入'}
        </button>
      </>}>
      <p>{destination(preview.target.vault)}{targets.length > 1 && ' · ' + preview.target.vault.id.slice(-6)}</p>
      {confirmShare && <label className="flex gap-2 items-start text-[13px] text-[var(--warning)]">
        <input type="checkbox" className="mt-1 shrink-0" checked={shareConfirmed} disabled={busy}
          onChange={event => setShareConfirmed(event.target.checked)} />
        确认将这份历史核对稿写入共享或同步库。其他人可能看到当前内容。
      </label>}
      {edited ? <p className="text-[var(--warning)]">保留库内手改的原笔记。新版不会自动合并这些改动。</p>
        : update && <p>保留历史版本，写入当前内容。</p>}
      {preview.items.map(item => <section key={item.kind} className="space-y-1">
        {item.edited && item.previous_path && <p className="text-[12px] text-[var(--muted)]">原笔记 · {item.previous_path}</p>}
        {filePreview(item, draft ? renderBody : undefined)}
      </section>)}
    </MinutesSheet>}
  </>
}
