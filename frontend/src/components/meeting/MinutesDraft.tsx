import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { audioTime } from '../../lib/format'
import { message } from '../../lib/vaultTypes'
import type { LocalApi } from './LocalMeetingMaterials'
import { MinutesExport } from './MinutesExport'
import { MinutesSheet } from './MinutesSheet'
import type { MinuteItem, MinuteSource } from './MinutesWorkspace'

export interface Draft {
  private_draft?: boolean
  markdown: string
  revision: number
  manual: boolean
  stale: boolean
  suggestion?: string
}

const button = 'mac-btn-secondary !h-8 !px-3 !text-[13px]'
const link = 'text-[13px] text-[var(--accent-ink)] hover:underline'

type Edit = { value: string; revision: number; fromSuggestion?: boolean }
export type MinutesEdits = Map<string, Edit>
type Locate = (id: string, revision?: number) => void

// A time link is evidence only for an unambiguous, unchanged line. Never
// derive a source from a similar phrase, paragraph number or position.
function exactSources(facts: MinuteItem[]) {
  const matches = new Map<string, MinuteSource | null>()
  for (const fact of facts) {
    const text = fact.text.trim()
    const ref = fact.source_refs?.[0]
    if (!text || matches.has(text) || fact.basis_stale || fact.field_revisions?.text ||
        ['superseded', 'disputed', 'cancelled'].includes(fact.status ?? '') ||
        fact.source_refs?.length !== 1 || !ref?.segment_id || ref.disputed ||
        !Number.isSafeInteger(ref.revision) || !ref.quote?.trim() || typeof ref.start_ms !== 'number' ||
        !Number.isFinite(ref.start_ms) || ref.start_ms < 0) {
      matches.set(text, null)
    } else matches.set(text, ref)
  }
  return matches
}

function Body({ value, facts, onLocate }: { value: string; facts?: MinuteItem[]; onLocate?: Locate }) {
  const [open, setOpen] = useState<number | null>(null)
  const sources = useMemo(() => exactSources(facts ?? []), [facts])
  const blocks: ReactNode[] = []
  let list: ReactNode[] = []
  function finishList() {
    if (list.length) blocks.push(<ul key={'list-' + blocks.length} className="list-disc pl-[1.32em] space-y-1 marker:text-[var(--muted)]">{list}</ul>)
    list = []
  }
  for (const [index, raw] of value.split('\n').entries()) {
    const line = raw.trim()
    if (!line) continue
    const point = /^[-*]\s+/.test(line)
    if (!point) finishList()
    if (/^#+\s+/.test(line)) {
      blocks.push(<h3 key={index} className="mt-[23px] mb-1.5 text-[17px] font-semibold leading-[1.55] text-[var(--text)]">{line.replace(/^#+\s+/, '')}</h3>)
      continue
    }
    const text = line.replace(/^[-*]\s+/, '')
    const ref = sources.get(text)
    const content = <>{text}{ref && onLocate && <>
      <button className="ml-1.5 text-[12px] tabular-nums text-[var(--accent-ink)] hover:underline"
        aria-expanded={open === index} aria-label={'查看原话 · ' + audioTime(ref.start_ms!)}
        onClick={() => setOpen(open === index ? null : index)}>{audioTime(ref.start_ms!)}</button>
      {open === index && <span className="block my-2 rounded-lg border border-[var(--line)] bg-[var(--panel)] px-4 py-2.5 text-[13px]">
        {ref.quote} <button type="button" className={link} onClick={() => onLocate(ref.segment_id, ref.revision)}>定位原话</button>
      </span>}
    </>}</>
    if (point) list.push(<li key={index}>{content}</li>)
    else blocks.push(<p key={index} className="mb-2">{content}</p>)
  }
  finishList()
  return <div className="text-[15px] leading-[1.9] text-[var(--body-ink)] [overflow-wrap:anywhere]">{blocks}</div>
}

interface Props {
  edits?: MinutesEdits
  draft?: Draft
  api: LocalApi
  base: string
  native: boolean
  revision: number
  readOnly: boolean
  exportDisabled: boolean
  title?: string
  time?: string
  status: string
  facts?: MinuteItem[]
  onLocate: Locate
  onChange: (draft: Draft, fileState?: string) => void
  onEditingChange?: (editing: boolean) => void
  menu: ReactNode
  notice: ReactNode
  footer: ReactNode
  children?: ReactNode
}

export function MinutesDraft({
  draft, api, base, edits, native, revision, readOnly, exportDisabled, title, time, status, facts,
  onLocate, onChange, onEditingChange, menu, notice, footer, children,
}: Props) {
  const [edit, updateEdit] = useState<Edit | null>(() => draft ? edits?.get(base) ?? null : null)
  function setEdit(next: Edit | null) {
    // Navigation can unmount this pane. Retain only unsaved changes in
    // this owner's current session. Version conflicts still require review.
    if (next && (next.fromSuggestion || next.value !== draft?.markdown)) edits?.set(base, next)
    else edits?.delete(base)
    updateEdit(next)
  }
  const [suggestion, setSuggestion] = useState<number | null>(null)
  const [error, setError] = useState('')
  const [hint, setHint] = useState('')
  const [busy, setBusy] = useState(false)
  const active = useRef<AbortController | null>(null)
  const editing = !!edit
  const editor = useRef<HTMLTextAreaElement>(null)
  useLayoutEffect(() => {
    const field = editor.current
    if (!field) return
    // Use the document's scroll area, including while the window changes width.
    let width = field.clientWidth
    function fit(el: HTMLTextAreaElement) {
      el.style.height = 'auto'
      el.style.height = el.scrollHeight + (el.offsetHeight - el.clientHeight) + 'px'
    }
    fit(field)
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(() => {
      if (field.clientWidth === width) return
      width = field.clientWidth
      fit(field)
    })
    observer.observe(field)
    return () => observer.disconnect()
  }, [edit?.value])
  useLayoutEffect(() => {
    if (!editing || !onEditingChange) return
    onEditingChange(true)
    return () => onEditingChange(false)
  }, [editing, onEditingChange])
  useEffect(() => {
    setSuggestion(null)
    setBusy(false)
    return () => {
      active.current?.abort()
      active.current = null
    }
  }, [base, draft?.revision, readOnly])

  function start(value: string, fromSuggestion = false) {
    if (!draft || readOnly || busy) return
    setSuggestion(null)
    setError('')
    setEdit({ value, revision: draft.revision, fromSuggestion })
  }

  async function save(update: Edit | 'dismiss') {
    if (!draft || readOnly || active.current) return
    if (update !== 'dismiss' && (update.revision !== draft.revision ||
        (update.fromSuggestion && !draft.suggestion))) return
    const ctrl = new AbortController()
    active.current = ctrl
    setBusy(true)
    setError('')
    try {
      const result = await api<{ revision: number; file_state?: string; private_draft?: boolean }>(base + '/minutes/draft', {
        method: 'PUT', signal: ctrl.signal,
        body: update === 'dismiss'
          ? { revision: draft.revision, dismiss_suggestion: true }
          : { revision: update.revision, markdown: update.value, archive: true,
            ...(update.fromSuggestion ? { from_suggestion: true } : {}) },
      })
      if (ctrl.signal.aborted) return
      if (result.revision !== draft.revision + 1) throw Error('未确认保存，请保留修改并刷新。')
      setEdit(null)
      setSuggestion(null)
      const clearSuggestion = update === 'dismiss' || update.fromSuggestion
        || (!!draft.suggestion && (draft.suggestion === update.value || draft.suggestion === update.value.trim()))
      onChange({
        ...draft, revision: result.revision, private_draft: result.private_draft,
        suggestion: clearSuggestion ? undefined : draft.suggestion,
        ...(update === 'dismiss' ? {} : { markdown: update.value.trim(), manual: true, stale: false }),
      }, result.file_state)
    } catch (e) {
      if (!ctrl.signal.aborted) setError(message(e))
    } finally {
      if (active.current === ctrl) {
        active.current = null
        setBusy(false)
      }
    }
  }

  const changeBlocked = edit && (edit.revision !== draft?.revision ||
    (edit.fromSuggestion && !draft?.suggestion))
  const showSuggestion = !!draft?.suggestion && suggestion === draft.revision && !readOnly
  return <>
    <div className="sticky top-0 z-10 flex flex-wrap items-center justify-between gap-2 border-b border-[var(--line)] bg-[var(--surface-translucent)] backdrop-blur-xl py-3 px-1">
      <div className="flex flex-wrap gap-x-2.5 items-baseline">
        <strong className="text-[15px] font-semibold text-[var(--text)]">会议纪要</strong>
        <span role="status" className="text-[12.5px] text-[var(--muted)]">{edit ? (edit.fromSuggestion || edit.value !== draft?.markdown ? '修改未保存' : '正在编辑') : status}</span>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {edit ? <>
          <button className={button} disabled={busy} onClick={() => { setEdit(null); setError('') }}>取消</button>
          <button className="mac-btn-primary !h-8 !px-3 !text-[13px]"
            disabled={busy || readOnly || !!changeBlocked || !edit.value.trim() || (!edit.fromSuggestion && edit.value.trim() === draft?.markdown.trim())}
            onClick={() => void save(edit)}>{busy ? '保存中…' : '保存'}</button>
        </> : <>
          {draft && !readOnly && <button className={button} disabled={busy} onClick={() => start(draft.markdown)}>编辑</button>}
          {native && !readOnly && <MinutesExport key={JSON.stringify([base, !!draft, revision])} api={api} base={base}
            revision={revision} draft={!!draft} disabled={busy || exportDisabled || !!draft?.stale}
            renderBody={value => <Body value={value} />} onHint={setHint} />}
          {menu}
        </>}
      </div>
    </div>
    <article className="mx-auto max-w-[818px] px-1 md:px-8 pb-10 [overflow-wrap:anywhere]">
      {title && <h2 className="pt-6 mb-1 text-[23px] md:text-[26px] font-semibold leading-[1.42] text-[var(--text)]">{title}</h2>}
      {time && <p className="text-[13px] leading-[1.45] text-[var(--muted)]">{time}</p>}
      {notice}
      {error && !showSuggestion && <p role="alert" className="mt-3 text-[13px] text-[var(--warning)]">{error}</p>}
      {edit ? <>
        <p id="minutes-save-scope" className="mt-4 text-[13px] text-[var(--muted)]">保存到 Vera 和本机会议文件夹。更新笔记需单独操作。</p>
        <textarea ref={editor} autoFocus aria-describedby="minutes-save-scope" aria-label="编辑纪要正文" value={edit.value} readOnly={busy || readOnly}
          onChange={e => setEdit({ ...edit, value: e.target.value })}
          className="mt-2 w-full min-h-[45vh] p-4 resize-none overflow-y-hidden text-[15px] leading-[1.85] border rounded-xl bg-[var(--surface)] text-[var(--text)] border-[var(--line)]" />

        {(changeBlocked || readOnly) && <p role="alert" className="mt-2 text-[13px] text-[var(--warning)]">
          {readOnly ? '暂时无法保存，已保留当前输入。' : '保存版本已变化。请保留输入，再核对新版本。'}{' '}
          <button className={link} onClick={async () => {
            try {
              await navigator.clipboard.writeText(edit.value)
              setError('已复制当前修改。')
            } catch {
              setError('请选中编辑框中的内容手动复制。')
            }
          }}>复制当前修改</button>
        </p>}
      </> : <>
        {draft?.suggestion && !readOnly && <div className="mt-4 rounded-lg bg-[var(--panel)] px-4 py-3 text-[13px] text-[var(--body-ink)]">
          {draft.manual ? '保留了你的更改，已生成一份参考稿。' : '已保留原稿，新稿仅覆盖所选发言。'}{' '}
          <button className={link} disabled={busy} onClick={() => { setError(''); setSuggestion(draft.revision) }}>查看新稿</button>
        </div>}
        <div className="mt-5">
          {draft ? <Body key={draft.revision} value={draft.markdown} facts={draft.stale ? undefined : facts} onLocate={onLocate} /> : children}
        </div>
        <div className="mt-8 pt-3.5 border-t border-[var(--line)] flex flex-wrap items-center justify-between gap-3 text-[12.5px] text-[var(--muted)]">
          {(hint || draft?.stale) && <span>{hint || '已保留上次保存的内容'}</span>}
          {footer}
        </div>
      </>}
    </article>
    {showSuggestion && draft?.suggestion && <MinutesSheet wide title="重新生成的参考稿" busy={busy}
      onClose={() => { setSuggestion(null); setError('') }} actions={<>
        <button className={button} disabled={busy} onClick={() => void save('dismiss')}>{draft?.manual ? '保留我的修改' : '保留原稿'}</button>
        <button className={button} disabled={busy} onClick={() => start(draft.suggestion!, true)}>用新稿编辑</button>
        <button className="mac-btn-primary" disabled={busy} onClick={() => void save({ revision: draft.revision, value: draft.suggestion!, fromSuggestion: true })}>采用此稿</button>
      </>}>
      <p>采用后将替换当前正文，保存在本机会议目录。笔记库不会自动更新。</p>
      {error && <p role="alert" className="text-[var(--warning)]">{error}</p>}
      <Body value={draft.suggestion} />
    </MinutesSheet>}
  </>
}
