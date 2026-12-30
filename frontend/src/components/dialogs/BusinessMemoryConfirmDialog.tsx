import React, { useEffect, useMemo, useState } from 'react'
import { X } from 'lucide-react'
import {
  GlassDialog,
  GlassDialogContent,
  GlassDialogDescription,
  GlassDialogTitle,
} from '../liquid-glass/glass-dialog'
import { ApiError } from '../../lib/api'
import type { BusinessMemorySnapshot } from '../../lib/types'
import { DIALOG_GLASS_OPTICS, useQuietDialogFocus } from '../../lib/glassOptics'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'

export type MemoryConfirmMode =
  | { kind: 'enable'; futureRecipient?: string; crossMeetingAssist?: boolean }
  | { kind: 'backfill' }

function eligibleMeetings(snapshot: BusinessMemorySnapshot | null) {
  return (snapshot?.meetings ?? snapshot?.sources ?? []).filter(
    (meeting) => !meeting.excluded && !meeting.requires_source_authorization,
  )
}

function BusinessMemoryConfirmDialogInner({
  open,
  effectiveTheme = 'light',
  mode,
  snapshot,
  existingHistory = false,
  api,
  onClose,
  onUpdated,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  mode: MemoryConfirmMode | null
  snapshot: BusinessMemorySnapshot | null
  existingHistory?: boolean
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }) => Promise<T>
  onClose: () => void
  onUpdated: (next: BusinessMemorySnapshot, message?: string) => void
}) {
  const [touched, setTouched] = useState({ future: false, archive: false, history: false })
  const [learnFuture, setLearnFuture] = useState(false)
  const [allowArchive, setAllowArchive] = useState(false)
  const [allowHistoryAsk, setAllowHistoryAsk] = useState(false)
  const [search, setSearch] = useState('')
  const recipientId = snapshot?.recipient?.recipient_id || snapshot?.recipient?.id || snapshot?.recipient_identity?.recipient_id || ''
  const recipientDisplayName =
    snapshot?.recipient_identity?.name || snapshot?.recipient?.label || snapshot?.recipient?.name || '当前已配置文字模型'
  const recipientDisplayUrl =
    snapshot?.recipient_identity?.interface || snapshot?.recipient_identity?.base_url || snapshot?.recipient?.base_url || ''
  const [selection, setSelection] = useState<{ recipientId: string; ids: string[] }>({ recipientId: '', ids: [] })
  const setSelectedIds = (ids: string[]) => setSelection({ recipientId, ids })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const focusRef = useQuietDialogFocus(open)

  const candidateMeetings = useMemo(
    () => eligibleMeetings(snapshot),
    [snapshot?.meetings, snapshot?.sources],
  )

  const candidateIds = useMemo(() => new Set(candidateMeetings.map((m) => m.meeting_id)), [candidateMeetings])
  const selectedIds = useMemo(
    () => selection.recipientId === recipientId ? selection.ids.filter((id) => candidateIds.has(id)) : [],
    [candidateIds, recipientId, selection],
  )
  // Losing eligibility withdraws this selection, even if a later poll adds
  // the meeting back. Hiding it by typing a search is not a withdrawal.
  useEffect(() => {
    if (selection.recipientId === recipientId && selectedIds.length !== selection.ids.length) {
      setSelection({ recipientId, ids: selectedIds })
    }
  }, [recipientId, selectedIds, selection])

  const requestedFuture = mode?.kind === 'enable' && mode.futureRecipient === recipientId
  const existingFuture = mode?.kind === 'enable' && snapshot?.recipient_match === true && snapshot.learning_consent === true
  const existingArchive = mode?.kind === 'enable' && snapshot?.recipient_match === true && snapshot.archive_sources_allowed === true
  useEffect(() => {
    if (open) {
      setTouched({ future: false, archive: false, history: false })
      setLearnFuture(requestedFuture || existingFuture)
      setAllowArchive(existingArchive)
      setAllowHistoryAsk(existingHistory)
      setSearch('')
      // The main consent switch and choosing historical content are separate.
      // Never send old meetings to a new recipient based on pre-selected rows.
      setSelection({ recipientId, ids: [] })
      setError('')
    }
  }, [open, mode?.kind, recipientId, requestedFuture, existingFuture, existingArchive, existingHistory])

  const trimmedSearch = search.trim().toLowerCase()
  const filtered = useMemo(
    () => (trimmedSearch ? candidateMeetings.filter((m) => m.title.toLowerCase().includes(trimmedSearch)) : candidateMeetings),
    [candidateMeetings, trimmedSearch],
  )

  const selectedSet = useMemo(() => new Set(selectedIds), [selectedIds])

  const selectedWords = useMemo(() => {
    if (selectedSet.size === 0) return 0
    let sum = 0
    for (let i = 0; i < candidateMeetings.length; i++) {
      const m = candidateMeetings[i]
      if (selectedSet.has(m.meeting_id)) {
        sum += m.words ?? m.transcript_chars ?? 0
      }
    }
    return sum
  }, [candidateMeetings, selectedSet])

  const virtual = useVirtualWindow({
    count: filtered.length,
    estimateSize: 30,
    itemGap: 2,
    overscan: 8,
    threshold: 40,
    resetKey: `${recipientId}:${trimmedSearch}`,
    viewportHeightOverride: 176,
  })

  const toggleId = (id: string) => {
    setSelectedIds(selectedSet.has(id) ? selectedIds.filter((x) => x !== id) : [...selectedIds, id])
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!snapshot || !mode || busy) return
    setBusy(true)
    setError('')
    try {
      if (mode.kind === 'enable') {
        let res = await api<BusinessMemorySnapshot>('/live/v2/settings/business-memory', {
          method: 'PUT',
          body: {
            recipient_id: recipientId,
            enabled: true,
            artifact_contract: 1,
            ...(mode.crossMeetingAssist ? { cross_meeting_assist: true, keep_legacy_scope: false } : {}),
            ...(touched.future || requestedFuture ? { learn_future: learnFuture } : {}),
            ...(touched.archive ? { allow_archive_sources: allowArchive } : {}),
            ...(touched.history ? { allow_history_questions: allowHistoryAsk } : {}),
          },
        })
        if (selectedIds.length > 0) {
          const confirmedRecipient = res.recipient?.recipient_id || res.recipient?.id
          const confirmedIds = new Set(eligibleMeetings(res).map((meeting) => meeting.meeting_id))
          if ((confirmedRecipient && confirmedRecipient !== recipientId) ||
              ((res.meetings || res.sources) && selectedIds.some((id) => !confirmedIds.has(id)))) {
            onUpdated(res, '业务记忆已启用。补学范围已变化，未提交往期补学，请重新选择。')
            return
          }
          try {
            res = await api<BusinessMemorySnapshot>('/live/v2/settings/business-memory/backfill', {
              method: 'POST',
              body: {
                recipient_id: recipientId,
                meeting_ids: selectedIds,
                ...(allowArchive ? { allow_archive_sources: true } : {}),
              },
            })
          } catch (reason) {
            // The permission PUT is already committed. Never describe its result
            // as a failure, and don't replay a POST whose outcome is unknown.
            const rejected = reason instanceof ApiError && [400, 403, 404, 409, 422].includes(reason.status)
            const detail = rejected
              ? `所选 ${selectedIds.length} 场未加入补学：${reason.message}`
              : '所选会议是否加入补学尚未确认，请刷新学习记录；不要重复提交。'
            onUpdated(res, '业务记忆已启用。' + detail)
            return
          }
        }
        onUpdated(res, selectedIds.length
          ? '业务记忆已启用。已提交往期补学，请查看学习记录确认结果。'
          : '业务记忆已启用，未提交往期补学。')
      } else {
        if (selectedIds.length === 0) {
          setError('请至少选择一场往期会议。')
          setBusy(false)
          return
        }
        const res = await api<BusinessMemorySnapshot>('/live/v2/settings/business-memory/backfill', {
          method: 'POST',
          body: {
            recipient_id: recipientId,
            meeting_ids: selectedIds,
            ...(allowArchive ? { allow_archive_sources: true } : {}),
          },
        })
        onUpdated(res, '已提交往期补学，请查看学习记录确认结果。')
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '提交授权失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <GlassDialog open={open} onOpenChange={(o: boolean) => !o && onClose()}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[520px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <form onSubmit={handleSubmit} className="flex flex-col gap-4">
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <GlassDialogTitle className="text-[16px] leading-[22px] font-semibold text-[var(--text)]">
                  {mode?.kind === 'enable' ? '开启业务记忆授权' : '选择往期会议加入学习'}
                </GlassDialogTitle>
                <GlassDialogDescription className="!mt-1 text-[13px] leading-[1.55] text-[var(--muted)] !opacity-100">
                  {mode?.kind === 'enable' && <span className="block">确认后，「问 Vera」可按问题向此模型发送本项目已整理的相关业务记忆。短卡也可能含客户名、金额和原话片段。无需重新学习，不会因此发送会议原文或自动学习新会。</span>}
                  接收模型服务：{recipientDisplayName}
                  {recipientDisplayUrl && <span className="block break-all">{recipientDisplayUrl}</span>}
                </GlassDialogDescription>
              </div>
              <button
                type="button"
                onClick={onClose}
                aria-label="关闭"
                className="w-8 h-8 rounded-full flex items-center justify-center text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)] transition-colors cursor-pointer shrink-0 outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="space-y-3.5 text-[13px]">
              {mode?.kind === 'enable' && (
                <div className="space-y-2.5 rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3.5">
                  <label className="flex items-center gap-2.5 cursor-pointer text-[var(--body-ink)] select-none">
                    <input
                      type="checkbox"
                      checked={learnFuture}
                      onChange={(e) => { setTouched(state => ({ ...state, future: true })); setLearnFuture(e.target.checked) }}
                      className="mac-checkbox"
                    />
                    <span>另行允许自动学习今后新完成的正式会议</span>
                  </label>
                  <label className="flex items-center gap-2.5 cursor-pointer text-[var(--body-ink)] select-none">
                    <input
                      type="checkbox"
                      checked={allowArchive}
                      onChange={(e) => { setTouched(state => ({ ...state, archive: true })); setAllowArchive(e.target.checked) }}
                      className="mac-checkbox"
                    />
                    <span>另行允许追加学习纪要（含人工修订）和查证结果；未改动的授权保持不变。</span>
                  </label>
                  <label className="flex items-center gap-2.5 cursor-pointer text-[var(--body-ink)] select-none">
                    <input
                      type="checkbox"
                      checked={allowHistoryAsk}
                      onChange={(e) => { setTouched(state => ({ ...state, history: true })); setAllowHistoryAsk(e.target.checked) }}
                      className="mac-checkbox"
                    />
                    <span>另行允许往期问答默认使用会议原文</span>
                  </label>
                </div>
              )}

              {mode?.kind === 'backfill' && (
                <label className="flex items-start gap-2.5">
                  <input type="checkbox" checked={allowArchive} onChange={(e) => setAllowArchive(e.target.checked)}
                    className="mac-checkbox" />
                  <span>为本次所选会议追加纪要（含人工修订）和查证结果的学习授权。未勾选不会撤销原有授权。</span>
                </label>
              )}

              {candidateMeetings.length > 0 && (
                <div className="space-y-2">
                  <p className="text-[12px] text-[var(--muted)]">只会向当前模型提交您主动选中的往期会议，未选择则不补学。</p>
                  <div className="flex items-center justify-between gap-2 text-[12px]">
                    <span className="font-medium text-[var(--text)]">选择往期会议</span>
                    <div className="flex items-center gap-2.5 text-[var(--accent-ink)]">
                      <button
                        type="button"
                        onClick={() => setSelectedIds(candidateMeetings.slice(0, 5).map((m) => m.meeting_id))}
                        className="hover:underline cursor-pointer"
                      >
                        选最近 5 场
                      </button>
                      <button
                        type="button"
                        onClick={() => setSelectedIds(candidateMeetings.map((m) => m.meeting_id))}
                        className="hover:underline cursor-pointer"
                      >
                        全选
                      </button>
                      <button
                        type="button"
                        onClick={() => setSelectedIds([])}
                        className="text-[var(--muted)] hover:underline cursor-pointer"
                      >
                        清空
                      </button>
                    </div>
                  </div>
                  <input
                    type="search"
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                    placeholder="筛选往期会议名称…"
                    className="mac-field"
                  />
                  <div
                    ref={virtual.scrollRef}
                    data-glass-skip=""
                    className="max-h-44 overflow-y-auto vera-scroll rounded-[12px] border border-[var(--line)] bg-[var(--panel)]/50 p-1.5"
                  >
                    <div className="flex flex-col">
                      {virtual.paddingTop > 0 && (
                        <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingTop }} />
                      )}
                      {filtered.slice(virtual.startIndex, virtual.endIndex).map((m, offset) => {
                        const absIdx = virtual.isVirtualized ? virtual.startIndex + offset : offset
                        return (
                          <label
                            key={m.meeting_id}
                            className={`${absIdx < filtered.length - 1 ? 'mb-0.5 ' : ''}flex items-center gap-2.5 px-2.5 py-1.5 rounded-[8px] hover:bg-[var(--nav-hover)] cursor-pointer text-[12.5px] select-none`}
                          >
                            <input
                              type="checkbox"
                              checked={selectedSet.has(m.meeting_id)}
                              onChange={() => toggleId(m.meeting_id)}
                              className="mac-checkbox"
                            />
                            <span className="truncate flex-1 text-[var(--text)]">{m.title}</span>
                          </label>
                        )
                      })}
                      {virtual.paddingBottom > 0 && (
                        <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />
                      )}
                    </div>
                  </div>
                  <p className="text-[12px] text-[var(--muted)] tabular">
                    已选 {selectedIds.length} 场{selectedWords > 0 ? ` · 约 ${selectedWords} 字` : ''}
                  </p>
                </div>
              )}

              {error && <p className="text-[12.5px] text-[var(--danger)]">{error}</p>}
            </div>

            <div className="flex items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={onClose}
                className="mac-btn-secondary !h-8 !px-4 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)]"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy}
                className="mac-btn-primary !h-8 !px-4 dark:!bg-[#0063cc] dark:hover:!bg-[#0052ad] dark:!text-white focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)]"
              >
                {busy ? '正在提交…' : '确认授权'}
              </button>
            </div>
          </form>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

export function BusinessMemoryConfirmDialog(
  props: React.ComponentProps<typeof BusinessMemoryConfirmDialogInner>,
) {
  return props.open ? <BusinessMemoryConfirmDialogInner {...props} /> : null
}
