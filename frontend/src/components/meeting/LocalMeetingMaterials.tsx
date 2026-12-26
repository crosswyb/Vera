import { memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { FileText, Plus, Search } from 'lucide-react'
import { ApiError, type createApiClient } from '../../lib/api'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import { findScrollableAncestor } from '../../lib/scrollAncestor'

export type LocalApi = ReturnType<typeof createApiClient>
type Document = { doc_id: string; file_name: string; chunk_count: number; extraction_note?: string }
type Passage = { chunk_id: string; locator_label: string; text: string }
type Hit = Passage & Pick<Document, 'doc_id' | 'file_name'>
type SearchResults = { hits: Hit[]; more: boolean; references: Document[] }
const extensions = ['.pdf', '.pptx', '.docx', '.md', '.markdown', '.txt', '.html', '.htm']
type Preview = { hit: Hit; chunks: Passage[] }
const LOCAL_DOCS_VIRTUAL_THRESHOLD = 40

const LocalDocumentList = memo(function LocalDocumentList({
  documents,
  removeId,
  writing,
  meetingId,
  scrollContainerRef,
  onStartRemove,
  onCancelRemove,
  onConfirmRemove,
}: {
  documents: Document[]
  removeId: string
  writing: boolean
  meetingId: string
  scrollContainerRef?: React.RefObject<HTMLElement | null>
  onStartRemove: (docId: string) => void
  onCancelRemove: () => void
  onConfirmRemove: (doc: Document) => void
}) {
  const listRef = useRef<HTMLDivElement | null>(null)
  const getDocKey = useCallback((idx: number) => documents[idx]?.doc_id ?? String(idx), [documents])

  const virtual = useVirtualWindow({
    count: documents.length,
    estimateSize: 28,
    itemGap: 12,
    scrollRef: scrollContainerRef,
    listRef,
    overscan: 8,
    threshold: LOCAL_DOCS_VIRTUAL_THRESHOLD,
    resetKey: meetingId,
    resetScroll: false,
    measureVariable: true,
    getItemKey: getDocKey,
  })

  const bindScroll = virtual.scrollRef
  useLayoutEffect(() => {
    if (!virtual.isVirtualized) return
    const target = scrollContainerRef?.current ?? findScrollableAncestor(listRef.current)
    if (target && (!scrollContainerRef || target === scrollContainerRef.current)) {
      bindScroll(target)
    }
  }, [virtual.isVirtualized, scrollContainerRef, bindScroll])

  if (documents.length === 0) return null

  const renderRow = (doc: Document, absIdx: number) => (
    <div
      key={doc.doc_id}
      ref={virtual.isVirtualized ? virtual.getItemRef(doc.doc_id) : undefined}
      className={`${absIdx < documents.length - 1 ? 'mb-3 ' : ''}flex items-center gap-2 text-[13px]`}
    >
      <FileText size={15} className="shrink-0 text-[var(--muted)]" />
      <div className="min-w-0 flex-1">
        <span className="block truncate" title={doc.file_name}>{doc.file_name}</span>
        {doc.extraction_note && <p className="mt-1 text-xs text-[var(--muted)]">{doc.extraction_note}</p>}
      </div>
      {removeId === doc.doc_id ? <>
        <button type="button" disabled={writing} onClick={onCancelRemove}>取消</button>
        <button type="button" disabled={writing} className="mac-btn-danger !h-[26px]"
          onClick={() => onConfirmRemove(doc)}>确认移除</button>
      </> : (
        <button type="button" disabled={writing} className="text-[var(--muted)] hover:underline"
          aria-label={'移除 ' + doc.file_name} onClick={() => onStartRemove(doc.doc_id)}>移除</button>
      )}
    </div>
  )

  return (
    <div ref={listRef} className="flex flex-col">
      {virtual.paddingTop > 0 && (
        <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingTop }} />
      )}
      {(virtual.isVirtualized
        ? documents.slice(virtual.startIndex, virtual.endIndex)
        : documents
      ).map((doc, offset) =>
        renderRow(doc, virtual.isVirtualized ? virtual.startIndex + offset : offset),
      )}
      {virtual.paddingBottom > 0 && (
        <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />
      )}
    </div>
  )
})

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
export function LocalMeetingMaterials({
  api,
  meetingId,
  scrollContainerRef,
}: {
  api: LocalApi
  meetingId: string
  scrollContainerRef?: React.RefObject<HTMLElement | null>
}) {
  const base = '/live/v2/meetings/' + encodeURIComponent(meetingId) + '/references'
  const file = useRef<HTMLInputElement>(null)
  const pending = useRef<AbortController | null>(null)
  const channel = useRef<BroadcastChannel | null>(null)
  const mutating = useRef(false)
  const [documents, setDocuments] = useState<Document[]>([])
  const [scopeKnown, setScopeKnown] = useState(false)
  const [feedback, setFeedback] = useState('')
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
        if (e instanceof ApiError && [401, 403, 404, 409].includes(e.status)) {
          setDocuments([])
          setScopeKnown(false)
          setFeedback('')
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

  function readScope() {
    setScopeKnown(false)
    setDocuments([])
    void run('读取中', signal => api<{ references: Document[] }>(base, { signal }), data => {
      if (!Array.isArray(data.references)) throw new Error('Missing reference list')
      setDocuments(data.references)
      setScopeKnown(true)
    })
  }

  function refresh(keepFeedback = false) {
    // A write always reloads the authoritative list. Never abort it on picker focus.
    if (mutating.current) return
    invalidate()
    setRemoveId('')
    if (!keepFeedback) setFeedback('')
    setQuery('')
    readScope()
  }

  useEffect(() => {
    refresh()
    // A same-origin invalidation only. No file name, excerpt, query or durable browser storage.
    try {
      channel.current = new BroadcastChannel('vera:materials:' + meetingId)
      channel.current.onmessage = () => refresh()
    } catch {
      channel.current = null
    }
    // Native panels may restore focus after change. Refresh private content,
    // but keep the last selection's non-content feedback in this meeting.
    const resume = () => { if (!document.hidden) refresh(true) }
    window.addEventListener('focus', resume)
    window.addEventListener('pageshow', resume)
    document.addEventListener('visibilitychange', resume)
    return () => {
      pending.current?.abort()
      channel.current?.close()
      channel.current = null
      window.removeEventListener('focus', resume)
      window.removeEventListener('pageshow', resume)
      document.removeEventListener('visibilitychange', resume)
    }
  }, [api, base])

  async function write(label: '添加中' | '移除中', task: (signal: AbortSignal) => Promise<unknown>) {
    invalidate()
    setQuery('')
    setRemoveId('')
    setFeedback('')
    setScopeKnown(false)
    setDocuments([])
    const controller = new AbortController()
    pending.current = controller
    mutating.current = true
    setBusy(label)
    try {
      await task(controller.signal)
      if (controller.signal.aborted) return
      if (label === '添加中') setFeedback('本次加入 1 份，未加入 0 份。')
      channel.current?.postMessage('changed')
    } catch (e) {
      if (controller.signal.aborted) return
      if (e instanceof ApiError && e.status >= 400 && e.status < 500) {
        setFeedback((label === '添加中' ? '本次加入 0 份，未加入 1 份：' : '未移除：') + e.message)
      } else {
        setFeedback('操作结果未确认，请核对本场资料列表后再试。')
      }
    } finally {
      mutating.current = false
      if (!controller.signal.aborted) readScope()
    }
  }

  function attach(item: File) {
    const name = item.name.toLowerCase()
    const html = name.endsWith('.html') || name.endsWith('.htm')
    let reason = ''
    if (!extensions.some(ext => name.endsWith(ext))) reason = '不支持此格式。'
    else if (html && item.size > 2 * 1024 * 1024) reason = '静态 HTML 不能超过 2 MB。'
    else if (item.size > 25 * 1024 * 1024) reason = '单份资料不能超过 25 MB。'
    if (reason) {
      refresh()
      setFeedback('本次加入 0 份，未加入 1 份：' + reason)
      return
    }
    const body = new FormData()
    body.append('file', item)
    void write('添加中', signal => api(base, { method: 'POST', body, signal }))
  }

  function remove(doc: Document) {
    void write('移除中', signal => api(base + '/' + doc.doc_id, { method: 'DELETE', signal }))
  }
  const removeRef = useRef(remove)
  removeRef.current = remove
  const handleStartRemove = useCallback((docId: string) => setRemoveId(docId), [])
  const handleCancelRemove = useCallback(() => setRemoveId(''), [])
  const handleConfirmRemove = useCallback((doc: Document) => removeRef.current(doc), [])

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
        <input hidden ref={file} type="file" aria-label="选择本机资料" accept={extensions.join(',')}
          onChange={e => {
            const item = e.target.files?.[0]
            e.target.value = ''
            if (item) attach(item)
          }} />
        <button type="button" className="mac-btn-secondary !h-[30px] shrink-0" disabled={!!busy}
          onClick={() => { setFeedback(''); file.current?.click() }}>
          <Plus size={14} />添加资料
        </button>
      </div>
      <p className="text-xs text-[var(--muted)]">PDF、PPTX、DOCX、Markdown、TXT 每份不超过 25 MB；静态 HTML / HTM 仅支持 UTF-8、每份不超过 2 MB。</p>
      {feedback && <p role="status" className="text-[13px]">{feedback}</p>}
      {scopeKnown ? (
        <p className="text-[13px]">{documents.length ? '本场可检索 ' + documents.length + ' 份资料的已提取文字，不含图片、动态内容和未提取部分。' : '本场尚无可检索的资料。'}</p>
      ) : !busy && (
        <p className="text-[13px]">暂时无法确认检索范围。<button type="button" className="underline" onClick={() => refresh()}>刷新本场资料</button></p>
      )}
      <LocalDocumentList
        documents={documents}
        removeId={removeId}
        writing={writing}
        meetingId={meetingId}
        scrollContainerRef={scrollContainerRef}
        onStartRemove={handleStartRemove}
        onCancelRemove={handleCancelRemove}
        onConfirmRemove={handleConfirmRemove}
      />
      {documents.length > 0 && <form className="flex gap-2" onSubmit={e => {
        e.preventDefault()
        if (!query.trim() || writing) return
        invalidate()
        void run('查找中', signal => api<SearchResults>(base + '/search',
          { method: 'POST', body: { query: query.trim() }, signal }), data => {
            if (!Array.isArray(data.references)) throw new ApiError('检索范围未确认，请刷新后重新查找。', 409)
            setDocuments(data.references)
            setResults(data)
          })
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
        <p role="status" className="text-[13px]">
          本次仅查找已提取的文字，范围为 {results.references.length} 份资料。
          {results.hits.length ? '显示 ' + results.hits.length + ' 个匹配片段。' : '未命中，不代表原件中没有相关内容。'}
        </p>
        {results.hits.map(hit => (
          <button type="button" key={hit.doc_id + hit.chunk_id} onClick={() => locate(hit)}
            className="block w-full text-left rounded-lg p-2 text-[13px] hover:bg-[var(--surface)] break-words">
            <span className="block text-xs text-[var(--muted)]">{hit.file_name} · {hit.locator_label} · 查看原文</span>
            {highlight(excerpt(hit.text, query.trim()), query.trim())}
          </button>
        ))}
        {results.more && <p className="text-xs text-[var(--muted)]">仅展示前 30 个片段，请缩小查找范围。</p>}
      </div>}
    </section>
  )
}
