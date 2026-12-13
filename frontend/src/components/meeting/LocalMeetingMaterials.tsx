import { useEffect, useRef, useState } from 'react'
import { FileText, Plus, Search } from 'lucide-react'
import { ApiError, type createApiClient } from '../../lib/api'

export type LocalApi = ReturnType<typeof createApiClient>
type Document = { doc_id: string; file_name: string; chunk_count: number; extraction_note?: string }
type Passage = { chunk_id: string; locator_label: string; text: string }
type Hit = Passage & Pick<Document, 'doc_id' | 'file_name'>
type SearchResults = { hits: Hit[]; more: boolean }
type Preview = { hit: Hit; chunks: Passage[] }

function highlight(text: string, query: string) {
  const pos = text.toLowerCase().indexOf(query.toLowerCase())
  if (!query || pos < 0) return text
  return <>{text.slice(0, pos)}<mark>{text.slice(pos, pos + query.length)}</mark>{text.slice(pos + query.length)}</>
}

function excerpt(text: string, query: string) {
  const start = Math.max(0, text.toLowerCase().indexOf(query.toLowerCase()) - 45)
  return (start ? '…' : '') + text.slice(start, start + 175) + (start + 175 < text.length ? '…' : '')
}

// Mounted with the meeting ID as its React key. Nothing here enters Ask, chat history or the general snapshot.
export function LocalMeetingMaterials({ api, meetingId }: { api: LocalApi; meetingId: string }) {
  const base = '/live/v2/meetings/' + encodeURIComponent(meetingId) + '/references'
  const file = useRef<HTMLInputElement>(null)
  const pending = useRef<AbortController | null>(null)
  const channel = useRef<BroadcastChannel | null>(null)
  const mutating = useRef(false)
  const recheckAfterWrite = useRef(false)
  const [documents, setDocuments] = useState<Document[]>([])
  const [query, setQuery] = useState('')
  const [results, setResults] = useState<SearchResults | null>(null)
  const [preview, setPreview] = useState<Preview | null>(null)
  const [removeId, setRemoveId] = useState('')
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const writing = busy === '添加中' || busy === '移除中'

  function invalidate() {
    pending.current?.abort()
    pending.current = null
    setResults(null)
    setPreview(null)
    setError('')
    setBusy('')
  }

  async function run<T>(label: string, task: (signal: AbortSignal) => Promise<T>, apply: (value: T) => void) {
    pending.current?.abort()
    const controller = new AbortController()
    pending.current = controller
    setBusy(label)
    setError('')
    try {
      const data = await task(controller.signal)
      if (!controller.signal.aborted) apply(data)
    } catch (e) {
      if (!controller.signal.aborted) {
        if (e instanceof ApiError && e.status === 404) {
          setResults(null)
          setPreview(null)
        }
        setError(e instanceof ApiError ? e.message : '本机资料暂不可用，请重新打开会议文件。')
      }
    } finally {
      if (pending.current === controller) {
        pending.current = null
        setBusy('')
      }
    }
  }

  function refresh() {
    // Clear visible material before the round trip. Never abort a write on file-picker focus.
    setPreview(null)
    setResults(null)
    setRemoveId('')
    setQuery('')
    setDocuments([])
    if (mutating.current) {
      recheckAfterWrite.current = true
      return
    }
    invalidate()
    void run('读取中', signal => api<{ references: Document[] }>(base, { signal }),
      data => setDocuments(data.references ?? []))
  }

  useEffect(() => {
    refresh()
    // A same-origin invalidation only. No file name, excerpt, query or durable browser storage.
    try {
      channel.current = new BroadcastChannel('vera:materials:' + meetingId)
      channel.current.onmessage = refresh
    } catch {
      channel.current = null
    }
    const resume = () => { if (!document.hidden) refresh() }
    window.addEventListener('focus', resume)
    window.addEventListener('pageshow', resume)
    document.addEventListener('visibilitychange', resume)
    return () => {
      pending.current?.abort()
      recheckAfterWrite.current = false
      channel.current?.close()
      channel.current = null
      window.removeEventListener('focus', resume)
      window.removeEventListener('pageshow', resume)
      document.removeEventListener('visibilitychange', resume)
    }
  }, [api, base])

  async function write<T>(label: string, task: (signal: AbortSignal) => Promise<T>, apply: (data: T) => void) {
    mutating.current = true
    try {
      await run(label, task, data => {
        apply(data)
        channel.current?.postMessage('changed')
      })
    } finally {
      mutating.current = false
      if (recheckAfterWrite.current && !pending.current?.signal.aborted) {
        recheckAfterWrite.current = false
        refresh()
      }
    }
  }

  function attach(item: File) {
    invalidate()
    setRemoveId('')
    if (item.size > 25 * 1024 * 1024) {
      setError('单份资料不能超过 25 MB。')
      return
    }
    const body = new FormData()
    body.append('file', item)
    void write('添加中', signal => api<Document>(base, { method: 'POST', body, signal }),
      doc => setDocuments(previous => [...previous, doc]))
  }

  function remove(doc: Document) {
    invalidate()
    setQuery('')
    setRemoveId('')
    void write('移除中', signal => api(base + '/' + doc.doc_id, { method: 'DELETE', signal }),
      () => setDocuments(previous => previous.filter(d => d.doc_id !== doc.doc_id)))
  }

  function locate(hit: Hit) {
    setPreview(null)
    void run('定位中', signal => api<{ chunks: Passage[] }>(
      base + '/' + hit.doc_id + '/chunks/' + hit.chunk_id, { signal }),
      data => setPreview({ hit, chunks: data.chunks }))
  }

  return (
    <section aria-label="本场资料" className="rounded-2xl border border-[var(--border)] p-4 space-y-3">
      <div className="flex items-center gap-3">
        <div className="flex-1">
          <h3 className="font-semibold text-[14px]">本场资料</h3>
          <p className="text-[12px] text-[var(--muted)]">仅在本机提取和查找原文，不参与联网问答或同步。</p>
        </div>
        <input hidden ref={file} type="file" aria-label="选择本机资料" accept=".pdf,.pptx,.docx,.md,.markdown,.txt"
          onChange={e => {
            const item = e.target.files?.[0]
            e.target.value = ''
            if (item) attach(item)
          }} />
        <button type="button" className="mac-btn-secondary !h-[30px] shrink-0" disabled={!!busy}
          onClick={() => file.current?.click()}>
          <Plus size={14} />添加资料
        </button>
      </div>
      {!documents.length && !busy && <p className="text-xs text-[var(--muted)]">支持 PDF、PPTX、DOCX、Markdown 和 TXT，每份不超过 25 MB。</p>}
      {documents.map(doc => (
        <div key={doc.doc_id} className="flex items-center gap-2 text-[13px]">
          <FileText size={15} className="shrink-0 text-[var(--muted)]" />
          <div className="min-w-0 flex-1">
            <span className="block truncate" title={doc.file_name}>{doc.file_name}</span>
            {doc.extraction_note && <p className="mt-1 text-xs text-[var(--muted)]">{doc.extraction_note}</p>}
          </div>
          {removeId === doc.doc_id ? <>
            <button type="button" disabled={writing} onClick={() => setRemoveId('')}>取消</button>
            <button type="button" disabled={writing} className="mac-btn-danger !h-[26px]"
              onClick={() => remove(doc)}>确认移除</button>
          </> : (
            <button type="button" disabled={writing} className="text-[var(--muted)] hover:underline"
              aria-label={'移除 ' + doc.file_name} onClick={() => setRemoveId(doc.doc_id)}>移除</button>
          )}
        </div>
      ))}
      {documents.length > 0 && <form className="flex gap-2" onSubmit={e => {
        e.preventDefault()
        if (!query.trim() || writing) return
        invalidate()
        void run('查找中', signal => api<SearchResults>(base + '/search',
          { method: 'POST', body: { query: query.trim() }, signal }), setResults)
      }}>
        <input type="search" aria-label="在本场资料中查找" autoComplete="off" spellCheck={false}
          className="min-w-0 flex-1 rounded-lg border border-[var(--border)] bg-transparent px-3 text-[13px]"
          maxLength={100} value={query} disabled={writing} placeholder="在本场资料中查找关键词"
          onChange={e => { invalidate(); setQuery(e.target.value) }} />
        <button type="submit" className="mac-btn-secondary !h-[32px]" disabled={!query.trim() || !!busy}>
          <Search size={14} />查找
        </button>
      </form>}
      {busy && <p role="status" className="text-xs text-[var(--muted)]">{busy}…</p>}
      {error && <p role="alert" className="text-[13px]">{error}</p>}
      {preview ? <div className="text-[13px] space-y-2">
        <button type="button" className="mac-btn-secondary !h-[28px]" onClick={() => setPreview(null)}>返回结果</button>
        <p className="font-medium break-all">{preview.hit.file_name}</p>
        <div className="max-h-80 overflow-auto vera-scroll space-y-3">
          {preview.chunks.map(chunk => (
            <div key={chunk.chunk_id} ref={el => {
              if (el && chunk.chunk_id === preview.hit.chunk_id) el.scrollIntoView?.({ block: 'nearest' })
            }} className="break-words whitespace-pre-wrap">
              <p className="text-xs text-[var(--muted)]">{chunk.locator_label}</p>
              {chunk.chunk_id === preview.hit.chunk_id ? highlight(chunk.text, query.trim()) : chunk.text}
            </div>
          ))}
        </div>
      </div> : results && <div className="max-h-80 overflow-auto vera-scroll space-y-2">
        {!results.hits.length && <p role="status" className="text-[13px]">本场资料未命中。仅查找已提取的文字，不含图片或未能提取的内容。</p>}
        {results.hits.map(hit => (
          <button type="button" key={hit.doc_id + hit.chunk_id} onClick={() => locate(hit)}
            className="block w-full text-left rounded-lg p-2 text-[13px] hover:bg-[var(--surface)] break-words">
            <span className="block text-xs text-[var(--muted)]">{hit.file_name} · {hit.locator_label} · 查看原文</span>
            {highlight(excerpt(hit.text, query.trim()), query.trim())}
          </button>
        ))}
        {results.more && <p className="text-xs text-[var(--muted)]">仅展示前 30 处，请缩小查找范围。</p>}
      </div>}
    </section>
  )
}
