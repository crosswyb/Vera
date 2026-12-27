import { memo, useEffect, useMemo, useRef, useState } from 'react'
import { ArrowUpRight, Code2, FileText, RefreshCw } from 'lucide-react'
import { MarkdownView } from '../common/MarkdownView'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import type { MaterialItem, MeetingRecord } from '../../lib/types'
import { formatTime } from '../../lib/format'

const MAX_ARTIFACT_CACHE_ENTRIES = 32

export interface MaterialsViewProps {
  meetings: MeetingRecord[]
  materials: MaterialItem[]
  searchQuery: string
  fetchArtifact: (
    id: string,
    signal?: AbortSignal,
  ) => Promise<{ content?: string; state?: string; path?: string }>
  onOpenInMeeting: (meetingId: string, questionId?: string) => void
}

export const MaterialsView = memo(function MaterialsView({
  meetings,
  materials,
  searchQuery,
  fetchArtifact,
  onOpenInMeeting,
}: MaterialsViewProps) {
  const [meetingFilter, setMeetingFilter] = useState<'all' | 'active' | 'ended' | 'import'>('all')
  const [statusFilter, setStatusFilter] = useState<'all' | 'saved' | 'stale' | 'trouble'>('all')
  const [selectedMeetingId, setSelectedMeetingId] = useState<string>('all')
  const [sortOrder, setSortOrder] = useState<'new' | 'old'>('new')
  const [selectedMaterialId, setSelectedMaterialId] = useState<string | null>(null)
  const [showRawMarkdown, setShowRawMarkdown] = useState(false)
  const [contentCache, setContentCache] = useState<Map<string, string>>(() => new Map())
  const [loadingArtifact, setLoadingArtifact] = useState(false)
  const [artifactError, setArtifactError] = useState('')
  const requestSeqRef = useRef(0)
  const abortRef = useRef<AbortController | null>(null)
  const cacheRef = useRef<Map<string, string>>(contentCache)
  cacheRef.current = contentCache
  const fetchArtifactRef = useRef(fetchArtifact)
  fetchArtifactRef.current = fetchArtifact
  const catalogRef = useRef<HTMLElement | null>(null)
  const catalogListRef = useRef<HTMLDivElement | null>(null)
  const materialListRef = useRef<HTMLElement | null>(null)
  const materialItemsRef = useRef<HTMLDivElement | null>(null)
  const previewScrollRef = useRef<HTMLDivElement | null>(null)

  const q = searchQuery.trim().toLowerCase()

  // Home sends meeting metadata once, separately from each document.
  const { countsByMeeting, catalogMeetings, meetingById } = useMemo(() => {
    const counts = new Map<string, number>()
    for (const item of materials) {
      counts.set(item.meeting_id, (counts.get(item.meeting_id) ?? 0) + 1)
    }
    const catalog: MeetingRecord[] = []
    const byId = new Map<string, MeetingRecord>()
    for (const meeting of meetings) {
      byId.set(meeting.id, meeting)
      if (counts.has(meeting.id)) catalog.push(meeting)
    }
    return { countsByMeeting: counts, catalogMeetings: catalog, meetingById: byId }
  }, [meetings, materials])

  const filteredMaterials = useMemo(() => {
    const out: MaterialItem[] = []
    for (let i = 0; i < materials.length; i++) {
      const mat = materials[i]
      if (selectedMeetingId !== 'all' && mat.meeting_id !== selectedMeetingId) continue
      const meeting = meetingById.get(mat.meeting_id)
      if (meetingFilter === 'active' && (meeting?.state ?? mat.meeting_state) !== 'active') continue
      if (meetingFilter === 'ended' && (meeting?.state ?? mat.meeting_state) !== 'ended') continue
      if (meetingFilter === 'import' && (meeting?.input_kind ?? mat.meeting_input_kind) !== 'audio_file') continue
      if (statusFilter === 'saved' && mat.state !== 'saved') continue
      if (statusFilter === 'stale' && mat.state !== 'stale' && mat.basis_stale !== true) continue
      if (statusFilter === 'trouble' && !['failed', 'error', 'trouble', 'save_failed', 'conflict'].includes(mat.state || '')) {
        continue
      }
      if (q) {
        const hay = `${mat.title} ${meeting?.title || mat.meeting_title || ''}`.toLowerCase()
        if (!hay.includes(q)) continue
      }
      out.push(mat)
    }
    out.sort((a, b) => {
      const ta = a.updated_at ?? a.created_at ?? 0
      const tb = b.updated_at ?? b.created_at ?? 0
      return sortOrder === 'new' ? tb - ta : ta - tb
    })
    return out
  }, [materials, meetingById, selectedMeetingId, meetingFilter, statusFilter, q, sortOrder])

  const selectedMaterial = useMemo(
    () => filteredMaterials.find((m) => m.id === selectedMaterialId) ?? filteredMaterials[0] ?? null,
    [filteredMaterials, selectedMaterialId],
  )

  const loadMaterialContent = async (mat: MaterialItem, force = false) => {
    abortRef.current?.abort()
    abortRef.current = null
    const seq = ++requestSeqRef.current
    if (!force && cacheRef.current.has(mat.id)) {
      // Touch LRU position
      const hit = cacheRef.current.get(mat.id)!
      setContentCache((prev) => {
        if (!prev.has(mat.id)) return prev
        const next = new Map(prev)
        next.delete(mat.id)
        next.set(mat.id, hit)
        return next
      })
      setLoadingArtifact(false)
      setArtifactError('')
      return
    }
    const ctrl = new AbortController()
    abortRef.current = ctrl
    setLoadingArtifact(true)
    setArtifactError('')
    try {
      const fetcher = fetchArtifactRef.current
      const data = await (fetcher.length >= 2 ? fetcher(mat.id, ctrl.signal) : fetcher(mat.id))
      if (seq !== requestSeqRef.current || ctrl.signal.aborted) return
      const body = data.content || ''
      setContentCache((prev) => {
        const next = new Map(prev)
        next.delete(mat.id)
        next.set(mat.id, body)
        while (next.size > MAX_ARTIFACT_CACHE_ENTRIES) {
          const oldest = next.keys().next().value
          if (oldest === undefined) break
          next.delete(oldest)
        }
        return next
      })
    } catch (err) {
      if (seq !== requestSeqRef.current || ctrl.signal.aborted) return
      setArtifactError(err instanceof Error ? err.message : '读取资料失败')
    } finally {
      if (seq === requestSeqRef.current && !ctrl.signal.aborted) {
        setLoadingArtifact(false)
      }
    }
  }

  useEffect(() => {
    if (previewScrollRef.current) previewScrollRef.current.scrollTop = 0
    if (selectedMaterial) {
      void loadMaterialContent(selectedMaterial)
    } else {
      abortRef.current?.abort()
      abortRef.current = null
      requestSeqRef.current += 1
      setLoadingArtifact(false)
      setArtifactError('')
    }
    return () => {
      abortRef.current?.abort()
      abortRef.current = null
      requestSeqRef.current += 1
    }
  }, [selectedMaterial?.id])

  const catalogVirtual = useVirtualWindow({
    count: catalogMeetings.length,
    estimateSize: 36,
    itemGap: 4,
    scrollRef: catalogRef,
    listRef: catalogListRef,
    overscan: 10,
    threshold: 80,
    resetKey: catalogMeetings.length,
  })

  const materialVirtual = useVirtualWindow({
    count: filteredMaterials.length,
    estimateSize: 72,
    itemGap: 6,
    scrollRef: materialListRef,
    listRef: materialItemsRef,
    overscan: 10,
    threshold: 80,
    resetKey: `${selectedMeetingId}:${meetingFilter}:${statusFilter}:${sortOrder}:${q}`,
  })

  const selectedContent = selectedMaterial ? contentCache.get(selectedMaterial.id) || '' : ''

  return (
    <section
      id="materials-view"
      aria-labelledby="materials-title"
      data-glass-skip=""
      className="h-full min-h-0 flex flex-col bg-[var(--surface)]"
    >
      {/* Header */}
      <header className="px-6 py-4 border-b border-[var(--line)] bg-[var(--settings-canvas)] flex flex-wrap items-center justify-between gap-3 shrink-0">
        <div>
          <h1 id="materials-title" className="text-[20px] font-semibold text-[var(--text)]">
            全部资料
          </h1>
          <p className="text-[13px] text-[var(--muted)]">
            共 {materials.length} 份已归档查证资料 · 覆盖 {catalogMeetings.length} 场会议
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label="会议状态或来源"
            value={meetingFilter}
            onChange={(e) => setMeetingFilter(e.target.value as typeof meetingFilter)}
            className="vera-select"
          >
            <option value="all">全部会议状态</option>
            <option value="active">进行中</option>
            <option value="ended">已结束</option>
            <option value="import">音频导入</option>
          </select>
          <select
            aria-label="资料状态"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value as typeof statusFilter)}
            className="vera-select"
          >
            <option value="all">全部资料状态</option>
            <option value="saved">已保存</option>
            <option value="stale">待复核</option>
            <option value="trouble">保存异常</option>
          </select>
          <select
            aria-label="生成时间排序"
            value={sortOrder}
            onChange={(e) => setSortOrder(e.target.value as 'new' | 'old')}
            className="vera-select"
          >
            <option value="new">最新生成</option>
            <option value="old">最早生成</option>
          </select>
        </div>
      </header>

      {/* 3-column browser */}
      <div className="flex-1 min-h-0 grid grid-cols-[220px_300px_minmax(0,1fr)] overflow-hidden">
        {/* Col 1: Meeting Catalog */}
        <nav
          ref={catalogVirtual.scrollRef}
          aria-label="会议目录"
          className="min-h-0 overflow-y-auto vera-scroll border-r border-[var(--line)] bg-[var(--settings-canvas)] p-3"
        >
          <button
            type="button"
            onClick={() => setSelectedMeetingId('all')}
            className={`w-full mb-1 flex items-center justify-between px-3 py-2 rounded-xl text-[13px] transition-colors ${
              selectedMeetingId === 'all'
                ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)] font-medium'
                : 'text-[var(--body-ink)] hover:bg-[var(--hover)]'
            }`}
          >
            <span>全部会议</span>
            <span className="mono-num text-[11.5px] opacity-80">{materials.length}</span>
          </button>
          <div ref={catalogListRef} className="flex flex-col">
            {catalogVirtual.paddingTop > 0 && (
              <div aria-hidden="true" className="shrink-0" style={{ height: catalogVirtual.paddingTop }} />
            )}
            {catalogMeetings
              .slice(catalogVirtual.startIndex, catalogVirtual.endIndex)
              .map((m, offset) => {
                const idx = catalogVirtual.startIndex + offset
                return (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => setSelectedMeetingId(m.id)}
                    className={`${idx < catalogMeetings.length - 1 ? 'mb-1 ' : ''}w-full flex items-center justify-between gap-2 px-3 py-2 rounded-xl text-[12.5px] text-left transition-colors ${
                      selectedMeetingId === m.id
                        ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)] font-medium'
                        : 'text-[var(--body-ink)] hover:bg-[var(--hover)]'
                    }`}
                  >
                    <span className="truncate">{m.title}</span>
                    <span className="mono-num text-[11px] opacity-75 shrink-0">
                      {countsByMeeting.get(m.id) ?? 0}
                    </span>
                  </button>
                )
              })}
            {catalogVirtual.paddingBottom > 0 && (
              <div aria-hidden="true" className="shrink-0" style={{ height: catalogVirtual.paddingBottom }} />
            )}
          </div>
        </nav>

        {/* Col 2: Material Index */}
        <section
          ref={materialVirtual.scrollRef}
          aria-label="资料列表"
          className="min-h-0 overflow-y-auto vera-scroll border-r border-[var(--line)] p-3"
        >
          {filteredMaterials.length === 0 ? (
            <p className="py-12 text-center text-[13px] text-[var(--muted)]">暂无匹配的资料。</p>
          ) : (
            <div ref={materialItemsRef} className="flex flex-col">
              {materialVirtual.paddingTop > 0 && (
                <div aria-hidden="true" className="shrink-0" style={{ height: materialVirtual.paddingTop }} />
              )}
              {filteredMaterials
                .slice(materialVirtual.startIndex, materialVirtual.endIndex)
                .map((mat, offset) => {
                  const idx = materialVirtual.startIndex + offset
                  const active = selectedMaterial?.id === mat.id
                  return (
                    <button
                      key={mat.id}
                      type="button"
                      onClick={() => setSelectedMaterialId(mat.id)}
                      className={`${idx < filteredMaterials.length - 1 ? 'mb-1.5 ' : ''}w-full text-left rounded-xl border p-3 transition-colors ${
                        active
                          ? 'border-[var(--accent)] bg-[var(--accent-soft)]/55'
                          : 'border-[var(--line)] bg-[var(--surface)] hover:bg-[var(--panel)]'
                      }`}
                    >
                      <div className="text-[13px] font-medium text-[var(--text)] line-clamp-2">
                        {mat.title}
                      </div>
                      <div className="mt-1 flex items-center justify-between gap-2 text-[11.5px] text-[var(--muted)]">
                        <span className="truncate">{meetingById.get(mat.meeting_id)?.title || mat.meeting_title || mat.meeting_id}</span>
                        <span className="mono-num shrink-0">
                          {formatTime(mat.updated_at ?? mat.created_at)}
                        </span>
                      </div>
                    </button>
                  )
                })}
              {materialVirtual.paddingBottom > 0 && (
                <div aria-hidden="true" className="shrink-0" style={{ height: materialVirtual.paddingBottom }} />
              )}
            </div>
          )}
        </section>

        {/* Col 3: Preview Reader */}
        <section aria-label="资料预览" className="min-h-0 flex flex-col bg-[var(--surface)]">
          {!selectedMaterial ? (
            <div className="h-full flex items-center justify-center text-[13px] text-[var(--muted)]">
              选择左侧资料查看正文。
            </div>
          ) : (
            <>
              <div className="px-5 py-3 border-b border-[var(--line)] flex items-center justify-between gap-3 shrink-0">
                <div className="min-w-0">
                  <h2 className="text-[15px] font-semibold text-[var(--text)] truncate">
                    {selectedMaterial.title}
                  </h2>
                  <p className="text-[12px] text-[var(--muted)] truncate">
                    {meetingById.get(selectedMaterial.meeting_id)?.title || selectedMaterial.meeting_title || selectedMaterial.meeting_id} ·{' '}
                    {formatTime(selectedMaterial.updated_at ?? selectedMaterial.created_at, true)}
                  </p>
                </div>
                <div className="flex items-center gap-2 shrink-0">
                  <button
                    type="button"
                    onClick={() => setShowRawMarkdown((v) => !v)}
                    className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
                  >
                    {showRawMarkdown ? (
                      <>
                        <FileText className="w-3.5 h-3.5" />
                        阅读模式
                      </>
                    ) : (
                      <>
                        <Code2 className="w-3.5 h-3.5" />
                        查看 Markdown
                      </>
                    )}
                  </button>
                  <button
                    type="button"
                    onClick={() =>
                      onOpenInMeeting(selectedMaterial.meeting_id, selectedMaterial.question_id)
                    }
                    className="mac-btn-primary !h-[30px] !px-3 text-[12px]"
                  >
                    在会议中打开
                    <ArrowUpRight className="w-3.5 h-3.5" />
                  </button>
                </div>
              </div>

              <div ref={previewScrollRef} className="flex-1 min-h-0 overflow-y-auto vera-scroll px-6 py-5">
                {loadingArtifact ? (
                  <p className="text-[13px] text-[var(--muted)]">正在读取资料正文…</p>
                ) : artifactError ? (
                  <div className="space-y-2">
                    <p className="text-[13px] text-[var(--danger)]">{artifactError}</p>
                    <button
                      type="button"
                      onClick={() => void loadMaterialContent(selectedMaterial, true)}
                      className="inline-flex items-center gap-1 text-[12.5px] text-[var(--accent-ink)] hover:underline"
                    >
                      <RefreshCw className="w-3.5 h-3.5" />
                      重新读取
                    </button>
                  </div>
                ) : showRawMarkdown ? (
                  <pre className="rounded-2xl border border-[var(--line)] bg-[var(--panel)] p-4 text-[12.5px] font-mono text-[var(--body-ink)] whitespace-pre-wrap">
                    {selectedContent}
                  </pre>
                ) : (
                  <MarkdownView
                    content={selectedContent}
                    scrollContainerRef={previewScrollRef}
                    generatedHeading={{ titles: [selectedMaterial.title] }}
                    literalText={[
                      selectedMaterial.title,
                      selectedMaterial.meeting_title,
                      meetingById.get(selectedMaterial.meeting_id)?.title,
                    ]}
                  />
                )}
              </div>
            </>
          )}
        </section>
      </div>
    </section>
  )
})
