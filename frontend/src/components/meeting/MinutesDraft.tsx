import { useEffect, useRef, useState } from 'react'
import { message, type Vault } from '../../lib/vaultTypes'
import type { LocalApi } from './LocalMeetingMaterials'

export interface Draft {
  markdown: string
  revision: number
  manual: boolean
  stale: boolean
  suggestion?: string
}

const button = 'mac-btn-secondary !h-[30px] !px-3 !text-[12.5px]'

// Render only text, headings and list markers. No HTML, link or image load.
function Body({ value }: { value: string }) {
  const groups: { heading: string; lines: string[] }[] = [{ heading: '', lines: [] }]
  for (const raw of value.split('\n')) {
    const line = raw.trim()
    if (!line) continue
    if (/^#+\s/.test(line)) groups.push({ heading: line.replace(/^#+\s*/, ''), lines: [] })
    else groups[groups.length - 1].lines.push(line.replace(/^[-*]\s+/, '• '))
  }
  const work = groups.filter(g => /^(后续工作|待确认|行动项|未决|待办)/.test(g.heading))
  function section(g: typeof groups[number], i: number) {
    if (!g.heading && !g.lines.length) return null
    return <section key={i} className="mb-5 last:mb-0 space-y-2">
      {g.heading && <h4 className="text-[14px] font-semibold text-[var(--text)]">{g.heading}</h4>}
      {g.lines.map((line, j) => <p key={j}>{line}</p>)}
    </section>
  }
  const split = work.length > 0 && !/^按发言顺序分段/.test(value) && groups.some(g => !work.includes(g) && g.lines.length)
  return <div className="@container text-[14px] leading-[1.85] text-[var(--body-ink)] [overflow-wrap:anywhere]">
    <div className={split ? 'grid @2xl:grid-cols-[minmax(0,1.6fr)_minmax(0,1fr)] gap-6' : ''}>
      <div>{groups.filter(g => !split || !work.includes(g)).map(section)}</div>
      {split && <div className="@2xl:border-l @2xl:pl-6 border-[var(--line)]">{work.map(section)}</div>}
    </div>
  </div>
}

interface Props {
  draft: Draft
  api: LocalApi
  base: string
  native: boolean
  readOnly: boolean
  onChange: () => void
  onSettings: () => void
}

type Preview = { vault: Vault; receipt: string; content: string; revision: number; edited?: boolean }

export function MinutesDraft({ draft, api, base, native, readOnly, onChange, onSettings }: Props) {
  const [edit, setEdit] = useState<{ value: string; revision: number; fromSuggestion?: boolean } | null>(null)
  const [preview, setPreview] = useState<Preview | null>(null)
  const [status, setStatus] = useState('')
  const [busy, setBusy] = useState(false)
  const [setup, setSetup] = useState(false)
  const [vaultId, setVaultId] = useState('')
  const [vaults, setVaults] = useState<Vault[]>([])
  const active = useRef<AbortController | null>(null)
  useEffect(() => {
    const reset = () => {
      active.current?.abort()
      active.current = null
      setBusy(false)
      setPreview(null)
      setVaults([])
      setVaultId('')
    }
    reset()
    window.addEventListener('vera-vaults-changed', reset)
    return () => {
      window.removeEventListener('vera-vaults-changed', reset)
      active.current?.abort()
    }
  }, [base, draft.revision, readOnly, draft.stale])

  async function act(task: (signal: AbortSignal) => Promise<void>) {
    if (active.current || readOnly) return
    const ctrl = new AbortController()
    active.current = ctrl
    setBusy(true)
    setStatus('')
    setSetup(false)
    try {
      await task(ctrl.signal)
    } catch (error) {
      if (!ctrl.signal.aborted) {
        setStatus(message(error))
        setPreview(null)
      }
    } finally {
      if (active.current === ctrl) {
        active.current = null
        setBusy(false)
      }
    }
  }

  function save() {
    if (!edit || edit.revision !== draft.revision) return
    void act(async signal => {
      const result = await api<{ revision: number }>(base + '/minutes/draft', {
        method: 'PUT', body: { revision: edit.revision, markdown: edit.value,
          ...(edit.fromSuggestion ? { from_suggestion: true } : {}) }, signal,
      })
      if (signal.aborted) return
      if (result.revision !== edit.revision + 1) throw Error('未确认保存，请保留修改并刷新。')
      setEdit(null)
      setStatus('修订已保存到本机。')
      onChange()
    })
  }

  function exportDraft(confirm?: Preview) {
    void act(async signal => {
      let vault = confirm?.vault
      if (!vault) {
        const result = await api<{ vaults: Vault[] }>('/live/v2/vaults', { fresh: true, signal })
        if (signal.aborted) return
        const choices = result.vaults.filter(v => v.enabled && !v.paused && !v.shared && v.outputs.includes('minutes'))
        setVaults(choices)
        vault = choices.find(v => v.id === vaultId) ?? (choices.length === 1 ? choices[0] : undefined)
        if (!vault) {
          setSetup(!choices.length)
          setStatus(choices.length ? '请选择目标笔记库。' : '请先为私人笔记库启用会议纪要。')
          return
        }
      }
      const result = await api<{ receipt: string; items: { state: string; content: string; path: string; edited?: boolean; message?: string }[] }>(
        base + '/exports', { method: 'POST', signal, body: {
          vault_id: vault.id, kinds: ['minutes'], draft_revision: draft.revision,
          ...(confirm ? { mode: 'publish', receipt: confirm.receipt } : { mode: 'preview' }),
        } },
      )
      if (signal.aborted) return
      const item = result.items[0]
      setPreview(null)
      if (item?.state === 'unchanged') setStatus('这份正文已在目标库中。')
      else if (confirm && item?.state === 'written') setStatus('已写入 ' + item.path)
      else if (!confirm && item?.state === 'preview' && result.receipt && item.content) {
        setPreview({ vault, receipt: result.receipt, revision: draft.revision, content: item.content, edited: item.edited })
      } else throw Error(item?.message || '未确认写入，请重新预览。')
    })
  }

  const changed = edit && (edit.revision !== draft.revision || (draft.stale && !(edit.fromSuggestion && draft.suggestion)))
  return <div className="px-5 py-5 space-y-4">
    {draft.stale && <p className="text-[13px] text-[var(--warning)]">转写已更新，以下是之前保存的正文。请重新生成后核对。</p>}
    {edit ? <>
      <textarea aria-label="编辑纪要正文" value={edit.value} disabled={busy || readOnly}
        onChange={e => setEdit({ ...edit, value: e.target.value })}
        className="w-full min-h-72 p-3 text-[14px] leading-7 border rounded-lg bg-[var(--panel)] border-[var(--line)]" />
      {changed && <p role="alert">保存版本已变化。请保留输入，再核对新版本。
        <button className={button} onClick={async () => {
          try {
            await navigator.clipboard.writeText(edit.value)
            setStatus('已复制当前修改。')
          } catch {
            setStatus('请选中编辑框中的内容手动复制。')
          }
        }}>复制当前修改</button>
      </p>}
      <div className="flex gap-2">
        <button className={button} disabled={busy} onClick={() => setEdit(null)}>取消</button>
        <button className="mac-btn-primary !h-[30px]" disabled={busy || readOnly || !!changed || !edit.value.trim() || (!draft.stale && edit.value === draft.markdown)}
          onClick={save}>保存修订</button>
      </div>
    </> : <>
      <Body value={draft.markdown} />
      {draft.suggestion && <details className="text-[13px]">
        <summary className="cursor-pointer mb-3 text-[var(--accent-ink)]">查看新稿 · 已保留你的修订</summary>
        <Body value={draft.suggestion} />
        {!readOnly && <button className={button} disabled={busy} onClick={() => {
          setPreview(null)
          setEdit({ value: draft.suggestion!, revision: draft.revision, fromSuggestion: true })
        }}>用新稿编辑</button>}
      </details>}
      {!readOnly && !draft.stale && <div className="flex flex-wrap gap-2">
        <button className={button} disabled={busy} onClick={() => {
          setPreview(null)
          setEdit({ value: draft.markdown, revision: draft.revision })
        }}>编辑正文</button>
        {native && !preview && <>
          {vaults.length > 1 && <select aria-label="目标笔记库" className="vera-select" value={vaultId} onChange={e => setVaultId(e.target.value)}>
            <option value="">选择笔记库</option>
            {vaults.map(v => <option key={v.id} value={v.id}>{v.name}</option>)}
          </select>}
          <button disabled={busy} className={button} onClick={() => exportDraft()}>预览导出到 Obsidian</button>
          {setup && <button className={button} onClick={onSettings}>设置笔记库</button>}
        </>}
      </div>}
    </>}
    {preview && preview.revision === draft.revision && !readOnly && !draft.stale && <div className="space-y-3 text-[13px]">
      <p>仅写入正文到「{preview.vault.name}」。笔记库可能同步到其他设备。</p>
      {preview.edited && <p>库中有手动修改，将保留原页并另存新版。</p>}
      <pre className="max-h-72 overflow-auto whitespace-pre-wrap break-all bg-[var(--panel)] rounded-lg p-3">{preview.content}</pre>
      <button disabled={busy} className={button} onClick={() => setPreview(null)}>取消</button>
      <button disabled={busy} className="mac-btn-primary !h-[30px] ml-2" onClick={() => exportDraft(preview)}>确认写入正文</button>
    </div>}
    {status && <p className="text-[13px] text-[var(--body-ink)]" role="status">{status}</p>}
  </div>
}
