import {SpeakerAuditBinding,type AuditSpeakerScope} from './SpeakerAuditBinding'
import { memo, useCallback, useEffect, useMemo, useRef, useState, type RefObject } from 'react'
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Download,
  ExternalLink,
  EyeOff,
  FileSearch,
  RefreshCw,
  Search,
  ShieldAlert,
} from 'lucide-react'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import type {
  CapabilitiesInfo,
  ClaimAuditDocument,
  ClaimAuditItem,
  MeetingRecord,
} from '../../lib/types'
import { downloadMarkdownFile } from '../../lib/nativeBridge'
import { meetingModelActionAllowed } from '../../lib/format'

const ROUTE_LABELS: Record<ClaimAuditItem['route'], string> = {
  internal: '需核内部记录',
  clarify: '需口头澄清',
  public: '可公网核实',
  mixed: '内外部联合核验',
}

const DISPOSITION_LABELS: Record<ClaimAuditItem['disposition'], string> = {
  open: '待核对',
  ack: '已核对',
  dismissed: '已忽略',
  promoted: '已转查证',
}

function formatAudioMs(ms?: number | null): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return ''
  const totalSec = Math.floor(ms / 1000)
  const mins = Math.floor(totalSec / 60)
  const secs = totalSec % 60
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`
}

export function sanitizeAuditFilename(meetingTitle: string): string {
  const cleaned = (meetingTitle || '未命名会议')
    .replace(/[/\\:*?"<>|]/g, '-')
    .replace(/\s+/g, ' ')
    .trim()
  return `风险审校-${cleaned || '未命名会议'}.md`
}

export function formatClaimAuditMarkdown(
  meetingTitle: string,
  doc: ClaimAuditDocument,
): string {
  const visibleItems = (doc.items || []).filter((item) => item.disposition !== 'dismissed' && !item.local_speaker_evidence)
  const p0 = visibleItems.filter((item) => item.tier === 'P0')
  const p1 = visibleItems.filter((item) => item.tier === 'P1')
  const lines: string[] = [
    `# ${meetingTitle || '会议'} · 会后风险审校`,
    '',
    '> 仅基于本场有效转写整理；风险审校不会自动发起外网检索，也不修改原始转写或全局记忆。',
    '',
  ]
  if (doc.items?.some(item=>item.local_speaker_evidence)) lines.push('> 已省略仅限本机的发言人关联卡。','')
  if (doc.truncated_scope_note) {
    lines.push(`> 覆盖范围提示：${doc.truncated_scope_note}`, '')
  }
  const appendSection = (heading: string, list: ClaimAuditItem[]) => {
    lines.push(`## ${heading}（${list.length} 项）`, '')
    if (list.length === 0) {
      lines.push('无', '')
      return
    }
    list.forEach((item, idx) => {
      lines.push(
        `### ${idx + 1}. ${item.title}`,
        `- 核验路径：${ROUTE_LABELS[item.route] ?? '需核内部记录'} · 当前状态：${DISPOSITION_LABELS[item.disposition] ?? '待核对'}`,
        `- 不核实影响：${item.impact}`,
        `- 建议核对材料：${item.needed_evidence}`,
      )
      if (item.source_refs.length > 0) {
        lines.push('- 关联原话：')
        item.source_refs.forEach((ref) => {
          const ts = formatAudioMs(ref.audio_start_ms)
          const prefix = ts ? `[${ts}] ` : ''
          const staleNote = ref.segment_stale ? '（原话已更正）' : ''
          lines.push(`  - ${prefix}${ref.quote || '（无原话摘录）'}${staleNote}`)
        })
      }
      lines.push('')
    })
  }
  appendSection('高危必核（P0）', p0)
  appendSection('重要审校（P1）', p1)
  return lines.join('\n').trim() + '\n'
}

export interface ClaimAuditPaneProps {
  meeting: MeetingRecord
  speakerScope?: AuditSpeakerScope
  doc: ClaimAuditDocument | null
  loading: boolean
  error: string | null
  hasTranscript: boolean
  capabilities?: CapabilitiesInfo
  scrollContainerRef?: RefObject<HTMLElement | null>
  onRunAudit: (confirmReplace: boolean) => Promise<void>
  onItemAction: (item: ClaimAuditItem, action: 'ack' | 'dismiss') => Promise<void>
  onPromoteItem: (item: ClaimAuditItem) => void
  onInspectSource: (segmentId: string) => void
  onSelectQuestion: (questionId: string) => void
  onRetryLoad: () => void
  onOpenPermissions?: () => void
  onNotify?: (message: string) => void
}

const EMPTY_AUDIT_ITEMS: ClaimAuditItem[] = []
const AUDIT_VIRTUAL_THRESHOLD = 30
const AUDIT_GAP = 10

// CSS gap only separates rendered cards. Padding must include the space
// between the final rendered card and the first hidden one.
function auditPadding({ paddingTop, paddingBottom }: { paddingTop: number; paddingBottom: number }) {
  return { paddingTop, paddingBottom: paddingBottom > 0 ? paddingBottom + AUDIT_GAP : 0 }
}

export const ClaimAuditPane = memo(function ClaimAuditPane({
  meeting,
  speakerScope,
  doc: fetchedDoc,
  loading,
  error,
  hasTranscript,
  capabilities,
  scrollContainerRef,
  onRunAudit,
  onItemAction,
  onPromoteItem,
  onInspectSource,
  onSelectQuestion,
  onRetryLoad,
  onOpenPermissions,
  onNotify,
}: ClaimAuditPaneProps) {
  const [p1Expanded, setP1Expanded] = useState(false)
  const [confirmReplaceOpen, setConfirmReplaceOpen] = useState(false)
  const [runBusy, setRunBusy] = useState(false)
  const [busyItemId, setBusyItemId] = useState<string | null>(null)
  const confirmReplaceRef = useRef<HTMLDivElement | null>(null)
  const p0ListRef = useRef<HTMLDivElement | null>(null)
  const p1ListRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    if (confirmReplaceOpen) {
      confirmReplaceRef.current?.scrollIntoView?.({ behavior: 'smooth', block: 'nearest' })
    }
  }, [confirmReplaceOpen])

  const doc = fetchedDoc?.meeting_id === meeting.id ? fetchedDoc : null
  const state = meeting.claim_audit?.state ?? doc?.state ?? 'idle'
  const interruptedByRevocation = state === 'permission_revoked'
  const modelActionBlocked = !meetingModelActionAllowed(meeting, capabilities)

  useEffect(() => {
    if (modelActionBlocked) setConfirmReplaceOpen(false)
  }, [modelActionBlocked])
  const items = doc?.items ?? EMPTY_AUDIT_ITEMS
  const { p0Items, p1Items, hasDisposedItems } = useMemo(() => {
    const p0: ClaimAuditItem[] = []
    const p1: ClaimAuditItem[] = []
    let disposed = false
    for (let i = 0; i < items.length; i++) {
      const item = items[i]
      if (item.disposition !== 'open') disposed = true
      if (item.tier === 'P0') p0.push(item)
      else if (item.tier === 'P1') p1.push(item)
    }
    return { p0Items: p0, p1Items: p1, hasDisposedItems: disposed }
  }, [items])

  const auditResetKey = `${meeting.id}:${doc?.doc_generation ?? doc?.generation ?? 0}`
  const getP0Key = useCallback((i: number) => p0Items[i]?.id ?? String(i), [p0Items])
  const getP1Key = useCallback((i: number) => p1Items[i]?.id ?? String(i), [p1Items])

  const p0Virtual = useVirtualWindow({
    count: p0Items.length,
    estimateSize: 184,
    itemGap: AUDIT_GAP,
    scrollRef: scrollContainerRef,
    listRef: p0ListRef,
    overscan: 6,
    threshold: AUDIT_VIRTUAL_THRESHOLD,
    resetKey: auditResetKey,
    resetScroll: false,
    measureVariable: true,
    getItemKey: getP0Key,
  })

  const p1Virtual = useVirtualWindow({
    count: p1Expanded ? p1Items.length : 0,
    estimateSize: 184,
    itemGap: AUDIT_GAP,
    scrollRef: scrollContainerRef,
    listRef: p1ListRef,
    overscan: 6,
    threshold: AUDIT_VIRTUAL_THRESHOLD,
    resetKey: `${auditResetKey}:p1:${p1Expanded ? 1 : 0}`,
    resetScroll: false,
    measureVariable: true,
    getItemKey: getP1Key,
  })
  const basisStale = Boolean(doc?.basis_stale || meeting.claim_audit?.basis_stale)
  const snapshotDocGen =
    meeting.claim_audit?.doc_generation ??
    (meeting.claim_audit?.state === 'completed' ? meeting.claim_audit?.generation : undefined)
  const docVersionBehind =
    Boolean(doc) &&
    typeof snapshotDocGen === 'number' &&
    snapshotDocGen > 0 &&
    (doc!.doc_generation ?? doc!.generation) !== snapshotDocGen
  const docStaleUnsynced = Boolean(doc && meeting.claim_audit?.basis_stale && !doc.basis_stale)
  const exportBlocked = Boolean(error) || loading || docVersionBehind || docStaleUnsynced
  const listenSkipped = state === 'idle' && meeting.scene_gate?.mode === 'listen'
  const bodyHasPrimaryRunCta =
    state === 'idle' ||
    state === 'permission_revoked' ||
    ((state === 'failed' || state === 'outcome_unknown' || state === 'cancelled') && items.length === 0)
  const hasInlineFailureRetryBanner =
    (state === 'failed' || state === 'outcome_unknown') && items.length > 0
  const showHeaderRunButton =
    state !== 'pending' &&
    state !== 'running' &&
    !bodyHasPrimaryRunCta &&
    !basisStale &&
    !hasInlineFailureRetryBanner &&
    !confirmReplaceOpen
  const runActionLabel = state === 'completed' || items.length > 0 ? '重新审校' : '运行风险审校'

  const triggerRun = async (forceReplace = false) => {
    if (runBusy || modelActionBlocked) return
    if (hasDisposedItems && !forceReplace) {
      setConfirmReplaceOpen(true)
      return
    }
    setRunBusy(true)
    setConfirmReplaceOpen(false)
    try {
      await onRunAudit(forceReplace)
    } finally {
      setRunBusy(false)
    }
  }

  async function checkedExport(){
    if(!doc)return null
    if(!speakerScope)return formatClaimAuditMarkdown(meeting.title,doc)
    try{
      const current=speakerScope.current
      if(!current()||document.hidden)return null
      const latest=await speakerScope.api<ClaimAuditDocument>('/live/v2/meetings/'+encodeURIComponent(meeting.id)+'/claim-audit',{fresh:true,isCurrent:current})
      if(!current()||document.hidden||latest.meeting_id!==meeting.id||!Array.isArray(latest.items)||(latest.doc_generation??latest.generation)!==(doc.doc_generation??doc.generation))throw Error()
      return formatClaimAuditMarkdown(meeting.title,latest)
    }catch{onNotify?.('无法核对当前可导出范围，请重新读取。');return null}
  }
  const handleCopyMarkdown = async () => {
    if (!doc) return
    if (exportBlocked) {
      onNotify?.('风险审校详情尚未刷新同步，请先重试读取后再复制')
      return
    }
    const md = speakerScope ? await checkedExport() : formatClaimAuditMarkdown(meeting.title, doc)
    if(md===null)return
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(md)
        onNotify?.('已复制风险审校 Markdown')
      }
    } catch {
      onNotify?.('复制失败，请尝试导出 Markdown')
    }
  }

  const handleExportMarkdown = async () => {
    if (!doc) return
    if (exportBlocked) {
      onNotify?.('风险审校详情尚未刷新同步，请先重试读取后再导出')
      return
    }
    const md = speakerScope ? await checkedExport() : formatClaimAuditMarkdown(meeting.title, doc)
    if(md===null)return
    downloadMarkdownFile(sanitizeAuditFilename(meeting.title), md)
    onNotify?.('已导出风险审校 Markdown')
  }

  const handleAction = async (item: ClaimAuditItem, action: 'ack' | 'dismiss') => {
    if (busyItemId) return
    setBusyItemId(item.id)
    try {
      await onItemAction(item, action)
    } finally {
      setBusyItemId(null)
    }
  }

  const inspect = async (item:ClaimAuditItem,id:string) => {
    if(!speakerScope){if(item.local_speaker_evidence?.state!=='needs_review')onInspectSource(id);return}
    const current=speakerScope.current
    if(!current()||!doc||document.hidden)return
    try{
      const fresh=await speakerScope.api<ClaimAuditDocument>('/live/v2/meetings/'+encodeURIComponent(meeting.id)+'/claim-audit',{fresh:true,isCurrent:current})
      const card=fresh.items?.find(v=>v.id===item.id)
      if(!current()||document.hidden||fresh.meeting_id!==meeting.id||(fresh.doc_generation??fresh.generation)!==(doc.doc_generation??doc.generation)||
        !card||card.local_speaker_evidence?.state==='needs_review'||!card.source_refs.some(v=>v.segment_id===id&&!v.segment_stale))throw Error()
      onInspectSource(id)
    }catch{onNotify?.('原话关联状态已变化，请重新读取。')}
  }
  const renderCard = (item: ClaimAuditItem, itemRef?: (el: HTMLElement | null) => void) => {
    const isDismissed = item.disposition === 'dismissed'
    const isAck = item.disposition === 'ack'
    const isPromoted = item.disposition === 'promoted'
    const itemBusy = busyItemId === item.id
    const bound=!!item.local_speaker_evidence
    const unavailable=bound&&item.local_speaker_evidence?.state!=='bound_locally'

    return (
      <article
        key={item.id}
        ref={itemRef}
        data-testid={`claim-audit-card-${item.id}`}
        className={`rounded-2xl border px-4 py-3.5 space-y-2.5 transition-colors ${
          isDismissed
            ? 'border-[var(--line)] bg-[var(--panel)]/55'
            : item.tier === 'P0'
              ? 'border-[var(--danger-line)] bg-[var(--surface)]'
              : 'border-[var(--line)] bg-[var(--surface)]'
        }`}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5 text-[11.5px]">
            <span
              className={`inline-flex items-center rounded-full px-2 py-0.5 font-medium ${
                item.tier === 'P0'
                  ? 'bg-[var(--danger-bg)] text-[var(--danger)] border border-[var(--danger-line)]'
                  : 'bg-[var(--warning-bg)] text-[var(--warning)] border border-[var(--warning-line)]'
              }`}
            >
              {item.tier === 'P0' ? '高危必核' : '重要审校'}
            </span>
            <span className="inline-flex items-center rounded-full px-2 py-0.5 bg-[var(--panel)] text-[var(--body-ink)] border border-[var(--line)]">
              {ROUTE_LABELS[item.route] ?? '需核内部记录'}
            </span>
            <span
              className={`inline-flex items-center rounded-full px-2 py-0.5 border ${
                isPromoted
                  ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)] border-[var(--accent-ring)]'
                  : isAck
                    ? 'bg-[var(--success-bg)] text-[var(--success)] border-[var(--success-line)]'
                    : 'bg-[var(--panel)] text-[var(--body-ink)] border-[var(--line)]'
              }`}
            >
              {DISPOSITION_LABELS[item.disposition] ?? '待核对'}
            </span>
          </div>

          <div className="flex items-center gap-1.5">
            {isPromoted && item.promoted_question_id && !bound ? (
              <button
                type="button"
                onClick={() => onSelectQuestion(item.promoted_question_id!)}
                className="mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px]"
              >
                <ExternalLink className="w-3 h-3" />
                <span>查看查证卡</span>
              </button>
            ) : (
              <>
                <button
                  type="button"
                  disabled={bound || itemBusy || modelActionBlocked}
                  onClick={() => onPromoteItem(item)}
                  className="mac-btn-primary !h-[26px] !px-2.5 text-[11.5px]"
                >
                  <Search className="w-3 h-3" />
                  <span>转为查证</span>
                </button>
                {!isAck && (
                  <button
                    type="button"
                    disabled={unavailable || itemBusy}
                    onClick={() => void handleAction(item, 'ack')}
                    className="mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px]"
                  >
                    <Check className="w-3 h-3" />
                    <span>已核对</span>
                  </button>
                )}
                {!isDismissed && (
                  <button
                    type="button"
                    disabled={itemBusy}
                    onClick={() => void handleAction(item, 'dismiss')}
                    className="mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px]"
                  >
                    <EyeOff className="w-3 h-3" />
                    <span>忽略</span>
                  </button>
                )}
              </>
            )}
          </div>
        </div>

        <h3 className={`text-[13.5px] font-semibold leading-snug text-[var(--text)] ${isDismissed ? 'opacity-70' : ''}`}>
          {item.title}
        </h3>

        <div className={`grid grid-cols-1 gap-1 text-[12px] text-[var(--body-ink)] ${isDismissed ? 'opacity-75' : ''}`}>
          <p>
            <span className="text-[var(--muted)]">不核实影响：</span>
            {item.impact}
          </p>
          <p>
            <span className="text-[var(--muted)]">建议核对：</span>
            {item.needed_evidence}
          </p>
        </div>

        {item.number_warnings && item.number_warnings.length > 0 && (
          <div className="rounded-lg border border-[var(--warning-line)] bg-[var(--warning-bg)] px-2.5 py-1.5 text-[11.5px] text-[var(--warning)] flex items-center gap-1.5">
            <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
            <span>
              数值提示：{item.number_warnings.map((w) => w.value).join('、')} 在关联原话中未直接找到，请核对原文口径。
            </span>
          </div>
        )}

        {bound&&<p className="text-xs text-[var(--muted)]">{unavailable?'本机原话关联待复核，不能据此核定或跳转。':'仅本机：已关联原话，不参与转查证或 Markdown 导出。'}</p>}
        {speakerScope&&doc&&!isPromoted&&<SpeakerAuditBinding scope={speakerScope} id={item.id} generation={doc.doc_generation??doc.generation} onChange={onRetryLoad}/>}
        {!unavailable&&item.source_refs.length > 0 && (
          <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/70 divide-y divide-[var(--line)]">
            {item.source_refs.map((ref, idx) => {
              const ts = formatAudioMs(ref.audio_start_ms)
              return (
                <div
                  key={`${ref.segment_id}-${ref.revision}-${idx}`}
                  className="px-3 py-2 flex items-start justify-between gap-2.5 text-[12px]"
                >
                  <div className={`min-w-0 space-y-0.5 ${isDismissed ? 'opacity-75' : ''}`}>
                    <div className="flex items-center gap-1.5 text-[11px] text-[var(--body-ink)]/80 mono-num">
                      {ts && <span>{ts}</span>}
                      {ref.segment_stale && (
                        <span className="font-medium text-[var(--warning)]">原话已更正</span>
                      )}
                    </div>
                    <p className="text-[var(--body-ink)] leading-relaxed break-words">
                      {ref.quote || '（无原话摘录）'}
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={() => void inspect(item,ref.segment_id)}
                    className="mac-btn-secondary !h-[24px] !px-2 text-[11px] shrink-0"
                  >
                    查看转写
                  </button>
                </div>
              )
            })}
          </div>
        )}
      </article>
    )
  }

  return (
    <div data-glass-skip="" className="space-y-4">
      <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/70 px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2.5 text-[12px] text-[var(--body-ink)]">
        <div className="flex items-center gap-2 min-w-0">
          <ShieldAlert className="w-4 h-4 shrink-0 text-[var(--accent-ink)]" />
          <span>
            仅基于本场有效原话整理，不自动发起外网检索，也不改动转写或全局记忆。
          </span>
        </div>
        {(items.length > 0 || showHeaderRunButton) && (
          <div className="flex flex-wrap items-center gap-1.5 min-w-0">
            {items.length > 0 && (
              <>
                <button
                  type="button"
                  disabled={exportBlocked}
                  title={exportBlocked ? '风险审校详情尚未刷新同步，请先重试读取后再复制' : undefined}
                  onClick={() => void handleCopyMarkdown()}
                  className="mac-btn-secondary !h-[28px] !px-2.5 text-[11.5px]"
                >
                  <Copy className="w-3.5 h-3.5" />
                  <span>复制 Markdown</span>
                </button>
                <button
                  type="button"
                  disabled={exportBlocked}
                  title={exportBlocked ? '风险审校详情尚未刷新同步，请先重试读取后再导出' : undefined}
                  onClick={handleExportMarkdown}
                  className="mac-btn-secondary !h-[28px] !px-2.5 text-[11.5px]"
                >
                  <Download className="w-3.5 h-3.5" />
                  <span>导出 Markdown</span>
                </button>
              </>
            )}
            {showHeaderRunButton && (
              <button
                type="button"
                disabled={modelActionBlocked || runBusy || !hasTranscript}
                onClick={() => void triggerRun(false)}
                className="mac-btn-secondary !h-[28px] !px-2.5 text-[11.5px]"
              >
                <RefreshCw className={`w-3.5 h-3.5 ${runBusy ? 'animate-spin' : ''}`} />
                <span>{runActionLabel}</span>
              </button>
            )}
          </div>
        )}
      </div>

      {confirmReplaceOpen && !modelActionBlocked && (
        <div
          ref={confirmReplaceRef}
          role="alertdialog"
          aria-label="确认替换已有风险审校"
          className="rounded-xl border border-[var(--accent-ring)] bg-[var(--surface)] shadow-sm px-4 py-3 flex flex-wrap items-center justify-between gap-3 text-[12.5px]"
        >
          <div className="flex items-start gap-2 min-w-0 flex-1 text-[var(--text)]">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5 text-[var(--warning)]" />
            <span>
              当前风险审校包含已核对、已忽略或已转查证条目；重新审校将替换旧结果（已生成的查证问题不受影响）。
            </span>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              onClick={() => setConfirmReplaceOpen(false)}
              className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
            >
              取消
            </button>
            <button
              type="button"
              disabled={runBusy}
              onClick={() => void triggerRun(true)}
              className="mac-btn-primary !h-[28px] !px-3 text-[12px]"
            >
              确认替换并重审
            </button>
          </div>
        </div>
      )}

      {error && (
        <div
          role="alert"
          className="rounded-xl border border-[var(--danger-line)] bg-[var(--danger-bg)] px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-[12.5px] text-[var(--danger)]"
        >
          <span>读取风险审校失败：{error}</span>
          <button
            type="button"
            onClick={onRetryLoad}
            className="mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px]"
          >
            重试读取
          </button>
        </div>
      )}

      {hasInlineFailureRetryBanner && (
        <div
          role="alert"
          className="rounded-xl border border-[var(--danger-line)] bg-[var(--danger-bg)] px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2.5 text-[12.5px]"
        >
          <div className="space-y-0.5 min-w-0 flex-1">
            <p className="font-medium text-[var(--danger)]">
              {state === 'outcome_unknown' ? '上次重新审校状态未知' : (doc?.error_details?.label || '上次重新审校未完成')}
            </p>
            <p className="text-[12px] text-[var(--body-ink)]">
              {doc?.error_details?.message || doc?.error_details?.suggestion ||
                '当前仍展示旧版审校结果，确认网络与模型配置后可手动重试。'}
              {state === 'outcome_unknown' && ' 模型可能已处理请求，未自动重试；手动重试可能再次计费。'}
            </p>
          </div>
          {!confirmReplaceOpen && (
            <button
              type="button"
              disabled={modelActionBlocked || runBusy || !hasTranscript}
              onClick={() => void triggerRun(false)}
              className="mac-btn-primary !h-[28px] !px-3 text-[12px] shrink-0"
            >
              重试风险审校
            </button>
          )}
        </div>
      )}

      {basisStale && (
        <div
          role="status"
          className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-[12.5px]"
        >
          <span className="text-[var(--warning)]">
            本场转写原话已更新，当前风险审校结果可能已过时。
          </span>
          {!confirmReplaceOpen &&
            !hasInlineFailureRetryBanner &&
            !interruptedByRevocation &&
            state !== 'pending' &&
            state !== 'running' && (
            <button
              type="button"
              disabled={modelActionBlocked || runBusy || !hasTranscript}
              onClick={() => void triggerRun(false)}
              className="mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px]"
            >
              重新审校
            </button>
          )}
        </div>
      )}

      {doc?.truncated_scope_note && (
        <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)] px-3.5 py-2 text-[12px] text-[var(--muted)]">
          {doc.truncated_scope_note}
        </div>
      )}

      {(!loading || doc) && (interruptedByRevocation || modelActionBlocked) && (
        <div className="rounded-2xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-5 py-5 flex flex-wrap items-center justify-between gap-3">
          <div className="space-y-1">
            <p className="text-[13.5px] font-medium text-[var(--warning)]">
              {modelActionBlocked ? '当前模型授权未生效，无法发起风险审校' : '本场模型授权已恢复，上次风险审校已停止'}
            </p>
            <p className="text-[12px] text-[var(--body-ink)]">
              {items.length > 0 ? '下方是本机保存的上次结果。' : '暂无已保存的审校卡。'}
              {modelActionBlocked ? '确认当前文字模型和本场授权前，不会发起审校。' : '只有手动重试才会再次请求模型。'}
            </p>
          </div>
          {!modelActionBlocked ? (
            !confirmReplaceOpen && <button type="button" disabled={modelActionBlocked || runBusy || !hasTranscript} onClick={() => void triggerRun(false)} className="mac-btn-primary !h-[30px] !px-3 text-[12px]">
              重试风险审校
            </button>
          ) : onOpenPermissions && (
            <button type="button" onClick={onOpenPermissions} className="mac-btn-secondary !h-[30px] !px-3 text-[12px]">
              查看本场授权
            </button>
          )}
        </div>
      )}

      {loading && !doc ? (
        <p className="text-[13px] text-[var(--muted)] py-8">正在加载风险审校…</p>
      ) : state === 'pending' ? (
        <div className="rounded-2xl border border-[var(--line)] bg-[var(--panel)]/60 px-5 py-7 text-center space-y-1.5">
          <p className="text-[13.5px] font-medium text-[var(--text)]">等待纪要完成后自动运行风险审校…</p>
          <p className="text-[12px] text-[var(--muted)]">系统将自动排队处理，无需手动刷新。</p>
        </div>
      ) : state === 'running' ? (
        <div className="rounded-2xl border border-[var(--line)] bg-[var(--panel)]/60 px-5 py-7 text-center space-y-1.5">
          <p className="text-[13.5px] font-medium text-[var(--text)]">正在审校本场主张与隐含前提…</p>
          <p className="text-[12px] text-[var(--muted)]">长会议将按分段窗口审校后综合去重，请稍候。</p>
        </div>
      ) : (state === 'failed' || state === 'outcome_unknown' || state === 'cancelled') && items.length === 0 ? (
        <div className="rounded-2xl border border-[var(--danger-line)] bg-[var(--danger-bg)] px-5 py-5 flex flex-wrap items-center justify-between gap-3">
          <div className="space-y-1">
            <p className="text-[13.5px] font-medium text-[var(--danger)]">
              {state === 'outcome_unknown' ? '上次风险审校状态未知' : (doc?.error_details?.label || '风险审校未完成')}
            </p>
            <p className="text-[12px] text-[var(--body-ink)]">
              {state === 'outcome_unknown' ? '模型可能已处理请求，未自动重试。手动重试可能再次计费。' : doc?.error_details?.suggestion || '请确认网络与模型配置后手动重试风险审校。'}
            </p>
          </div>
          <button
            type="button"
            disabled={modelActionBlocked || runBusy || !hasTranscript}
            onClick={() => void triggerRun(false)}
            className="mac-btn-primary !h-[30px] !px-3 text-[12px]"
          >
            重试风险审校
          </button>
        </div>
      ) : state === 'idle' && items.length === 0 ? (
        <div className="rounded-2xl border border-[var(--line)] bg-[var(--panel)]/50 px-5 py-8 text-center space-y-3">
          <FileSearch className="w-7 h-7 mx-auto text-[var(--muted)]" strokeWidth={1.6} />
          <div className="space-y-1">
            <p className="text-[13.5px] font-medium text-[var(--text)]">
              {!hasTranscript
                ? '暂无有效转写原话'
                : listenSkipped
                  ? '本场已按外部节目/访谈静默，已跳过自动风险审校'
                  : '尚未运行会后风险审校'}
            </p>
            <p className="text-[12px] text-[var(--muted)]">
              {!hasTranscript
                ? '本场会议没有可用于审校的有效转写内容。'
                : listenSkipped
                  ? '如需审校本场内容，仍可手动触发一次风险审校。'
                  : '可一键梳理本场缺少依据的量化承诺、前后矛盾与合规红线。'}
            </p>
          </div>
          <button
            type="button"
            disabled={modelActionBlocked || runBusy || !hasTranscript}
            onClick={() => void triggerRun(false)}
            className="mac-btn-primary !h-[32px] !px-4 text-[12.5px]"
          >
            {runBusy ? '启动中…' : '运行风险审校'}
          </button>
        </div>
      ) : interruptedByRevocation && items.length === 0 ? null : items.length === 0 ? (
        <div className="rounded-2xl border border-[var(--line)] bg-[var(--panel)]/50 px-5 py-8 text-center space-y-1.5">
          <p className="text-[13.5px] font-medium text-[var(--text)]">本场未发现高风险待核验主张</p>
          <p className="text-[12px] text-[var(--body-ink)]/80">如需再次复核，可点击上方「重新审校」。</p>
        </div>
      ) : (
        <div className="space-y-4">
          {p0Items.length > 0 && (
            <section className="space-y-2.5">
              <div className="flex items-center justify-between">
                <h3 className="text-[13px] font-semibold text-[var(--danger)]">
                  高危必核（P0 · {p0Items.length} 项）
                </h3>
              </div>
              <div
                ref={!scrollContainerRef && p0Virtual.isVirtualized ? p0Virtual.scrollRef : undefined}
                data-testid="claim-audit-p0-scroller"
                className={!scrollContainerRef && p0Virtual.isVirtualized ? 'max-h-[70vh] overflow-y-auto vera-scroll' : undefined}
              >
                <div
                  ref={p0ListRef}
                  className="flex flex-col gap-2.5"
                  style={
                    p0Virtual.isVirtualized
                      ? auditPadding(p0Virtual)
                      : undefined
                  }
                >
                  {(p0Virtual.isVirtualized
                    ? p0Items.slice(p0Virtual.startIndex, p0Virtual.endIndex)
                    : p0Items
                  ).map((item) =>
                    renderCard(item, p0Virtual.getItemRef(item.id)),
                  )}
                </div>
              </div>
            </section>
          )}

          {p1Items.length > 0 && (
            <section className="space-y-2.5">
              <button
                type="button"
                aria-expanded={p1Expanded}
                onClick={() => setP1Expanded((v) => !v)}
                className="flex items-center gap-1.5 rounded-md px-1 -mx-1 py-0.5 text-[13px] font-semibold text-[var(--body-ink)] hover:text-[var(--text)] outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
              >
                {p1Expanded ? <ChevronDown className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
                <span>重要审校（P1 · {p1Items.length} 项）</span>
              </button>
              {p1Expanded && (
                <div
                  ref={!scrollContainerRef && p1Virtual.isVirtualized ? p1Virtual.scrollRef : undefined}
                  data-testid="claim-audit-p1-scroller"
                  className={!scrollContainerRef && p1Virtual.isVirtualized ? 'max-h-[70vh] overflow-y-auto vera-scroll' : undefined}
                >
                  <div
                    ref={p1ListRef}
                    className="flex flex-col gap-2.5"
                    style={
                      p1Virtual.isVirtualized
                        ? auditPadding(p1Virtual)
                        : undefined
                    }
                  >
                    {(p1Virtual.isVirtualized
                      ? p1Items.slice(p1Virtual.startIndex, p1Virtual.endIndex)
                      : p1Items
                    ).map((item) =>
                      renderCard(item, p1Virtual.getItemRef(item.id)),
                    )}
                  </div>
                </div>
              )}
            </section>
          )}
        </div>
      )}
    </div>
  )
})
