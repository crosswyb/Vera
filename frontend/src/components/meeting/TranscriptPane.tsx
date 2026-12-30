import {
  computeAutoExpandTriggers,
  isAutoExpandActive,
  questionPresentation,
  selectCurrentQuestions,
  type AutoExpandTriggers,
  type EvidenceContext,
  type PresentedQuestionRow,
} from './questionPresentation'
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  ArrowDown,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  ExternalLink,
  FileAudio2,
  MessageSquarePlus,
  Mic,
  Monitor,
  PenLine,
  Send,
} from 'lucide-react'
import { GlassInput } from '../liquid-glass/glass-input'
import { QuestionStateBadge } from '../common/EvidenceBadge'
import {
  SpeakerSegmentBadge,
  SpeakerSegmentPopover,
  type SpeakerEnrollPayload,
  type SpeakerEnrollResult,
  type SpeakerLabelPayload,
} from './SpeakerSegmentControl'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import { getSegmentTailTransition, isRefining } from '../../lib/snapshotMerge'
import type {
  MeetingRecord,
  QuestionRecord,
  SpeakerLocalMeetingView,
  SpeakerLocalProfile,
  TranscriptSegment,
} from '../../lib/types'
import { formatShortClock, safeURL, segmentTime, SPEECH_SOURCE_LABELS } from '../../lib/format'
import { TOPBAR_GLASS_OPTICS } from '../../lib/glassOptics'

export interface TranscriptPaneProps {
  meeting: MeetingRecord
  effectiveTheme: 'light' | 'dark'
  segments: TranscriptSegment[]
  questions: QuestionRecord[]
  evidenceContext?: EvidenceContext
  hasMoreOlder: boolean
  showingOlderPage: boolean
  loadingOlder: boolean
  followLatest: boolean
  focusedSegmentId: string | null
  pinnedSegmentId?: string | null
  pendingLocateSegmentId?: string | null
  pendingLocateSeq?: number
  focusRequestSeq?: number
  selectedQuestionId: string | null
  isOwner?: boolean
  searchQuery?: string
  isListening: boolean
  isImporting?: boolean
  onFollowLatestChange: (follow: boolean) => void
  onClearFocusedSegment?: () => void
  onConsumePendingLocate?: (seq: number) => void
  onLoadOlder: () => void
  onReturnToLatest: () => void
  onInspectSegment: (seg: TranscriptSegment) => void
  onSelectQuestion: (questionId: string) => void
  onAddUtterance: (meetingId: string, text: string) => Promise<void>
  onOpenQuestionFromComposer: (prefill: string) => void
  speakerLocalView?: SpeakerLocalMeetingView | null
  speakerProfiles?: SpeakerLocalProfile[]
  speakerModelsInstalled?: boolean
  speakerLiveFollowMode?: boolean
  speakerFilterKey?: string
  speakerFilterLabel?: string
  onClearSpeakerFilter?: () => void
  onApplySpeakerLabel?: (payload: SpeakerLabelPayload) => Promise<void>
  onEnrollVoiceprint?: (payload: SpeakerEnrollPayload) => Promise<SpeakerEnrollResult>
}

interface TranscriptComposerProps {
  meetingId: string
  effectiveTheme: 'light' | 'dark'
  isEnded: boolean
  onAddUtterance: (meetingId: string, text: string) => Promise<void>
  onOpenQuestionFromComposer: (prefill: string) => void
}

const TranscriptComposer = React.memo(function TranscriptComposer({
  meetingId,
  effectiveTheme,
  isEnded,
  onAddUtterance,
  onOpenQuestionFromComposer,
}: TranscriptComposerProps) {
  const [draft, setDraft] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [submitError, setSubmitError] = useState('')
  const draftRef = useRef(draft)
  draftRef.current = draft
  const submittingRef = useRef(false)
  const mountedRef = useRef(true)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const handleSubmitUtterance = async (e?: React.FormEvent) => {
    e?.preventDefault()
    const clean = draftRef.current.trim()
    if (!clean || submittingRef.current || isEnded) return
    submittingRef.current = true
    setSubmitting(true)
    setSubmitError('')
    const targetMeetingId = meetingId
    try {
      await onAddUtterance(targetMeetingId, clean)
      if (mountedRef.current) {
        setDraft('')
      }
    } catch (err) {
      if (mountedRef.current) {
        setSubmitError(err instanceof Error ? err.message : '提交讨论失败，请重试')
      }
    } finally {
      submittingRef.current = false
      if (mountedRef.current) {
        setSubmitting(false)
      }
    }
  }

  return (
    <div className="vera-bottom-veil pointer-events-none absolute inset-x-0 bottom-0 px-5 pt-8 pb-4 space-y-1.5">
      {submitError && (
        <p role="alert" className="pointer-events-auto text-[12px] text-[var(--danger)] px-1">
          {submitError}
        </p>
      )}
      <form
        id="transcript-form"
        onSubmit={handleSubmitUtterance}
        className="pointer-events-auto flex items-center gap-2"
      >
        <div className="flex-1 min-w-0">
          <GlassInput
            size="md"
            tint={effectiveTheme === 'dark' ? 0.56 : 0.76}
            blur={6}
            optics={TOPBAR_GLASS_OPTICS}
            value={draft}
            disabled={isEnded || submitting}
            className={isEnded ? 'w-full !opacity-75' : 'w-full'}
            inputClassName="!text-[13px]"
            aria-label="补充讨论，或向 Vera 提问"
            placeholder={isEnded ? '本场会议已结束' : '补充讨论，或向 Vera 提问'}
            onValueChange={setDraft}
            onKeyDown={(e: React.KeyboardEvent<HTMLInputElement>) => {
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault()
                void handleSubmitUtterance()
              }
            }}
          />
        </div>
        <button
          type="submit"
          disabled={isEnded || submitting || !draft.trim()}
          className="mac-btn-secondary mac-btn-lg shrink-0"
        >
          <Send className="w-4 h-4" strokeWidth={1.7} />
          <span>加入讨论</span>
        </button>
        <button
          type="button"
          disabled={isEnded}
          onClick={() => {
            onOpenQuestionFromComposer(draft.trim())
            setDraft('')
          }}
          className="mac-btn-primary mac-btn-lg shrink-0"
        >
          <MessageSquarePlus className="w-4 h-4" strokeWidth={1.7} />
          <span>问 Vera</span>
        </button>
      </form>
    </div>
  )
})

export const TranscriptPane = React.memo(function TranscriptPane({
  meeting,
  effectiveTheme,
  segments,
  questions,
  evidenceContext,
  hasMoreOlder,
  showingOlderPage,
  loadingOlder,
  followLatest,
  focusedSegmentId,
  pinnedSegmentId = null,
  pendingLocateSegmentId = null,
  pendingLocateSeq = 0,
  focusRequestSeq = 0,
  selectedQuestionId,
  isOwner = false,
  searchQuery = '',
  isListening,
  isImporting = false,
  onFollowLatestChange,
  onClearFocusedSegment,
  onConsumePendingLocate,
  onLoadOlder,
  onReturnToLatest,
  onInspectSegment,
  onSelectQuestion,
  onAddUtterance,
  onOpenQuestionFromComposer,
  speakerLocalView = null,
  speakerProfiles = [],
  speakerModelsInstalled = false,
  speakerLiveFollowMode = false,
  speakerFilterKey = 'all',
  speakerFilterLabel,
  onClearSpeakerFilter,
  onApplySpeakerLabel,
  onEnrollVoiceprint,
}: TranscriptPaneProps) {
  const [openSpeakerSegId, setOpenSpeakerSegId] = useState<string | null>(null)
  const [busySpeakerSegId, setBusySpeakerSegId] = useState<string | null>(null)
  const [expandedSegments, setExpandedSegments] = useState<Set<string>>(() => new Set())
  const [dismissedAutoBySegment, setDismissedAutoBySegment] = useState<
    Record<string, AutoExpandTriggers>
  >({})
  const scrollerRef = useRef<HTMLDivElement | null>(null)
  const listRef = useRef<HTMLDivElement | null>(null)
  const lastScrolledFocusRef = useRef<string | null>(null)
  const openSpeakerSegIdRef = useRef<string | null>(null)
  openSpeakerSegIdRef.current = openSpeakerSegId
  const segmentsRef = useRef(segments)
  segmentsRef.current = segments
  const isEnded = meeting.state === 'ended'
  const trimmedSearch = searchQuery.trim()

  useEffect(() => {
    setExpandedSegments(new Set())
    setDismissedAutoBySegment({})
    setOpenSpeakerSegId(null)
  }, [meeting.id])

  useEffect(() => {
    setDismissedAutoBySegment((prev) => {
      let changed = false
      const next: Record<string, AutoExpandTriggers> = {}
      for (const [segKey, entry] of Object.entries(prev)) {
        if (entry.sel) {
          changed = true
          if (entry.search) next[segKey] = { sel: '', search: entry.search }
        } else {
          next[segKey] = entry
        }
      }
      return changed ? next : prev
    })
  }, [selectedQuestionId])

  useEffect(() => {
    setDismissedAutoBySegment((prev) => {
      let changed = false
      const next: Record<string, AutoExpandTriggers> = {}
      for (const [segKey, entry] of Object.entries(prev)) {
        if (entry.search) {
          changed = true
          if (entry.sel) next[segKey] = { sel: entry.sel, search: '' }
        } else {
          next[segKey] = entry
        }
      }
      return changed ? next : prev
    })
  }, [trimmedSearch])
  useEffect(() => {
    if (!openSpeakerSegId) return
    if (!speakerLocalView?.enabled || !speakerLocalView.feature_enabled ||
        !segments.some(seg => seg.segment_id === openSpeakerSegId && !seg.interim && !seg.retracted)) {
      setOpenSpeakerSegId(null)
    }
  }, [openSpeakerSegId, segments, speakerLocalView])

  // Map segment_id -> attached current questions (deduplicated by (meeting_id, question_id))
  const questionsBySegment = useMemo(() => {
    const currentQuestions = selectCurrentQuestions(questions)
    const map = new Map<string, QuestionRecord[]>()
    for (const q of currentQuestions) {
      const anchor = q.anchor_ref
      if (
        !anchor ||
        q.meeting_id !== meeting.id ||
        q.basis_stale ||
        (anchor.meeting_id !== undefined && anchor.meeting_id !== meeting.id) ||
        !Number.isSafeInteger(anchor.revision) ||
        !anchor.revision ||
        anchor.revision < 1 ||
        !q.source_refs?.some(
          (r) =>
            r.segment_id === anchor.segment_id &&
            r.revision === anchor.revision &&
            (r.meeting_id === undefined || r.meeting_id === meeting.id),
        )
      ) {
        continue
      }
      const list = map.get(anchor.segment_id) ?? []
      list.push(q)
      map.set(anchor.segment_id, list)
    }
    return map
  }, [questions, meeting.id])

  const lastSegment = segments.length > 0 ? segments[segments.length - 1] : null
  const lastSegmentSig = lastSegment
    ? `${lastSegment.segment_id || lastSegment.id || ''}:${lastSegment.revision ?? 0}:${lastSegment.text.length}`
    : ''
  const lastSegmentCardsSig = useMemo(() => {
    if (
      !lastSegment ||
      lastSegment.meeting_id !== meeting.id ||
      lastSegment.type !== 'transcript.final' ||
      lastSegment.transcript_disputed
    ) {
      return ''
    }
    const segId = lastSegment.segment_id || lastSegment.id || ''
    const attachedTail = (questionsBySegment.get(segId) ?? []).filter(
      (q) => q.anchor_ref?.revision === lastSegment.revision,
    )
    if (attachedTail.length === 0) return ''
    return attachedTail
      .map((q) => {
        const p = questionPresentation(evidenceContext, q)
        return `${q.id}:${p.state}:${p.canCollapse ? 1 : 0}:${p.shortAnswer?.length ?? 0}`
      })
      .join('|')
  }, [lastSegment, meeting.id, questionsBySegment, evidenceContext])
  const focusKey = focusedSegmentId ? `${focusedSegmentId}:${focusRequestSeq}` : null

  const activeLocateId = pendingLocateSegmentId || focusedSegmentId
  const activeLocateKey = pendingLocateSegmentId
    ? `pending:${pendingLocateSegmentId}:${pendingLocateSeq}`
    : focusKey
      ? `focus:${focusKey}`
      : null

  const activeLocateIndex = useMemo(() => {
    if (!activeLocateId) return null
    for (let i = 0; i < segments.length; i++) {
      const s = segments[i]
      if ((s.segment_id || s.id) === activeLocateId) return i
    }
    return null
  }, [activeLocateId, segments])

  const prevSegmentsForKeyRef = useRef(segments)
  const segmentStructureVersionRef = useRef(0)
  if (prevSegmentsForKeyRef.current !== segments) {
    const prevSegs = prevSegmentsForKeyRef.current
    prevSegmentsForKeyRef.current = segments
    const transition = getSegmentTailTransition(prevSegs, segments)
    if (!transition || transition.stablePrefix < prevSegs.length - 1) {
      segmentStructureVersionRef.current += 1
    }
  }
  const segmentStructureVersion = segmentStructureVersionRef.current

  const getSegmentKey = useCallback(
    (index: number) => {
      const seg = segmentsRef.current[index]
      if (!seg) return String(index)
      return seg.segment_id || seg.id || `seg-${index}`
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [segmentStructureVersion],
  )

  const virtual = useVirtualWindow({
    count: segments.length,
    estimateSize: 108,
    itemGap: 12,
    scrollRef: scrollerRef,
    listRef,
    overscan: 10,
    threshold: 80,
    resetKey: `${meeting.id}:${speakerFilterKey}`,
    measureVariable: true,
    getItemKey: getSegmentKey,
    locateIndex: activeLocateIndex,
    locateKey: activeLocateKey,
    locateAlign: 'center',
    initialAlign:
      followLatest && !showingOlderPage && !focusedSegmentId && !pinnedSegmentId && !pendingLocateSegmentId && speakerFilterKey === 'all'
        ? 'bottom'
        : 'top',
  })

  const scrollToIndexRef = useRef(virtual.scrollToIndex)
  scrollToIndexRef.current = virtual.scrollToIndex

  // Consume one-shot cross-tab / post-filter locate request once target is located in current segment list
  useEffect(() => {
    if (!pendingLocateSegmentId || !pendingLocateSeq || activeLocateIndex === null) return
    onConsumePendingLocate?.(pendingLocateSeq)
  }, [pendingLocateSegmentId, pendingLocateSeq, activeLocateIndex, onConsumePendingLocate])

  // Synchronously reveal a segment for EvidenceNavigator `[data-segment-id]` focus jump
  useEffect(() => {
    const el = scrollerRef.current
    if (!el) return
    const onScrollToSegment = (event: Event) => {
      const segId = (event as CustomEvent<{ segmentId?: string }>).detail?.segmentId
      if (!segId) return
      const cur = segmentsRef.current
      let idx = -1
      for (let i = 0; i < cur.length; i++) {
        if ((cur[i].segment_id || cur[i].id) === segId) {
          idx = i
          break
        }
      }
      if (idx >= 0) {
        scrollToIndexRef.current(idx, { align: 'center', sync: true })
      }
    }
    el.addEventListener('vera-scroll-to-segment', onScrollToSegment)
    return () => el.removeEventListener('vera-scroll-to-segment', onScrollToSegment)
  }, [])

  // Auto-scroll when following latest (including when a high-value card surfaces on the last turn)
  useEffect(() => {
    if (!followLatest || showingOlderPage || focusedSegmentId || pendingLocateSegmentId || openSpeakerSegIdRef.current || speakerFilterKey !== 'all') return
    virtual.scrollToEnd()
  }, [segments.length, lastSegmentSig, lastSegmentCardsSig, followLatest, showingOlderPage, focusedSegmentId, pendingLocateSegmentId, speakerFilterKey, virtual.scrollToEnd])

  // Two-phase convergent locate for focusedSegmentId:
  // Phase 1 runs synchronously via one-shot locateIndex/locateKey in useVirtualWindow.
  // Phase 2 refines alignment on the next animation frame with behavior: 'auto' (never 'smooth').
  useEffect(() => {
    if (!focusKey || !focusedSegmentId) {
      lastScrolledFocusRef.current = null
      return
    }
    if (lastScrolledFocusRef.current === focusKey || !scrollerRef.current) return
    if (!virtual.isVirtualized) {
      const target = scrollerRef.current.querySelector<HTMLElement>(
        `[data-segment-id="${CSS.escape(focusedSegmentId)}"]`,
      )
      if (target) {
        target.scrollIntoView?.({ behavior: 'auto', block: 'center' })
        lastScrolledFocusRef.current = focusKey
      }
      return
    }
    let cancelled = false
    const refine = () => {
      if (cancelled || lastScrolledFocusRef.current === focusKey) return
      const container = scrollerRef.current
      if (!container) return
      const cur = segmentsRef.current
      let refinedIdx = -1
      for (let i = 0; i < cur.length; i++) {
        if ((cur[i].segment_id || cur[i].id) === focusedSegmentId) {
          refinedIdx = i
          break
        }
      }
      if (refinedIdx >= 0) {
        scrollToIndexRef.current(refinedIdx, { align: 'center', sync: false })
      }
      const target = container.querySelector<HTMLElement>(
        `[data-segment-id="${CSS.escape(focusedSegmentId)}"]`,
      )
      if (target) {
        target.scrollIntoView?.({ behavior: 'auto', block: 'center' })
        lastScrolledFocusRef.current = focusKey
      }
    }
    const rafId =
      typeof requestAnimationFrame === 'function'
        ? requestAnimationFrame(refine)
        : window.setTimeout(refine, 0)
    return () => {
      cancelled = true
      if (typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(rafId)
      } else {
        clearTimeout(rafId)
      }
    }
  }, [focusKey, focusedSegmentId, segments, virtual.isVirtualized])

  const toggleSegmentCollapsed = (
    segId: string,
    currentlyExpanded: boolean,
    triggers: AutoExpandTriggers,
  ) => {
    if (currentlyExpanded) {
      setExpandedSegments((prev) => {
        if (!prev.has(segId)) return prev
        const next = new Set(prev)
        next.delete(segId)
        return next
      })
      if (triggers.sel || triggers.search) {
        setDismissedAutoBySegment((prev) => ({ ...prev, [segId]: triggers }))
      }
    } else {
      setExpandedSegments((prev) => {
        if (prev.has(segId)) return prev
        const next = new Set(prev)
        next.add(segId)
        return next
      })
      setDismissedAutoBySegment((prev) => {
        if (!Object.hasOwn(prev, segId)) return prev
        const next = { ...prev }
        delete next[segId]
        return next
      })
    }
  }

  const renderSourceIcon = (source: string) => {
    if (source === 'microphone') return <Mic className="w-3.5 h-3.5" strokeWidth={1.6} />
    if (source === 'system') return <Monitor className="w-3.5 h-3.5" strokeWidth={1.6} />
    if (source === 'file') return <FileAudio2 className="w-3.5 h-3.5" strokeWidth={1.6} />
    return <PenLine className="w-3.5 h-3.5" strokeWidth={1.6} />
  }

  return (
    <section
      id="transcript-panel"
      aria-label="实时转写"
      className="h-full min-h-0 flex flex-col relative bg-[var(--surface)]"
    >
      {/* Sub-header controls (48px row, 32px controls) */}
      <div className="h-12 px-5 border-b border-[var(--line)] flex items-center justify-between gap-3 shrink-0 bg-[var(--surface)]">
        <div className="flex items-center gap-2.5 min-w-0">
          <span className="text-[13px] font-medium text-[var(--muted)] shrink-0">
            {isListening
              ? '正在实时转写'
              : isImporting
                ? '转写逐段更新'
                : isEnded
                  ? '会议已结束'
                  : meeting.input_kind === 'audio_file'
                    ? meeting.audio_import?.state === 'completed'
                      ? '音频转写已完成'
                      : meeting.audio_import?.state === 'paused'
                        ? '音频导入已暂停'
                        : meeting.audio_import?.state === 'failed'
                          ? '音频转写失败'
                          : meeting.audio_import?.state === 'interrupted'
                            ? '音频转写已中断'
                            : meeting.audio_import?.state === 'cancelled'
                              ? '音频转写已停止'
                              : '等待音频转写'
                    : '等待收听'}
          </span>
          {(hasMoreOlder || showingOlderPage) && (
            <div className="flex items-center gap-2">
              {hasMoreOlder && (
                <button
                  id="older-transcript"
                  type="button"
                  disabled={loadingOlder}
                  onClick={onLoadOlder}
                  className="mac-btn-secondary"
                >
                  <ChevronUp className="w-3.5 h-3.5" />
                  <span>{loadingOlder ? '正在加载…' : '查看更早发言'}</span>
                </button>
              )}
              {showingOlderPage && (
                <button
                  id="latest-transcript"
                  type="button"
                  onClick={onReturnToLatest}
                  className="mac-btn-primary"
                >
                  <ArrowDown className="w-3.5 h-3.5" />
                  <span>回到最新发言</span>
                </button>
              )}
            </div>
          )}
        </div>

        <div className="shrink-0 flex items-center gap-3">
          {focusedSegmentId && onClearFocusedSegment && (
            <button
              type="button"
              onClick={() => {
                onClearFocusedSegment()
                onFollowLatestChange(true)
              }}
              className="text-[12px] font-medium text-[var(--accent-ink)] hover:underline whitespace-nowrap cursor-pointer"
            >
              回到最新
            </button>
          )}
          <label className="shrink-0 inline-flex items-center gap-2 whitespace-nowrap text-[13px] text-[var(--body-ink)] cursor-pointer select-none">
            <input
              type="checkbox"
              className="mac-checkbox"
              checked={followLatest}
              onChange={(e) => {
                const next = e.target.checked
                if (next && focusedSegmentId) {
                  onClearFocusedSegment?.()
                }
                onFollowLatestChange(next)
              }}
            />
            <span>跟随最新</span>
          </label>
        </div>
      </div>

      {/* Transcript stream */}
      <div
        ref={virtual.scrollRef}
        id="transcript-list"
        data-transcript-scroller="true"
        tabIndex={0}
        aria-label="会议发言与查证便签"
        onWheel={(e) => {
          if (e.deltaY === 0) return
          if (focusKey) {
            lastScrolledFocusRef.current = focusKey
          }
          if (e.deltaY < 0 && followLatest) {
            onFollowLatestChange(false)
          }
        }}
        className="flex-1 min-h-0 overflow-y-auto vera-scroll px-5 pt-4 pb-28"
      >
        {segments.length === 0 ? (
          speakerFilterLabel ? (
            <div className="py-14 text-center space-y-3">
              <p className="text-[14px] font-medium text-[var(--text)]">
                {hasMoreOlder
                  ? `当前已加载的发言中暂未包含「${speakerFilterLabel}」的片段`
                  : `本场暂未匹配到「${speakerFilterLabel}」的发言`}
              </p>
              <p className="text-[12.5px] text-[var(--muted)]">
                {hasMoreOlder
                  ? '该发言人的原话可能出现在会议更早时段，可继续加载更早发言查看。'
                  : '可切回全部发言查看完整会议转写。'}
              </p>
              <div className="flex items-center justify-center gap-2 pt-1">
                {hasMoreOlder && (
                  <button
                    type="button"
                    disabled={loadingOlder}
                    onClick={onLoadOlder}
                    className="mac-btn-primary !h-[30px] !px-3.5 text-[12px]"
                  >
                    {loadingOlder ? '正在加载更早发言…' : '加载更早发言'}
                  </button>
                )}
                {onClearSpeakerFilter && (
                  <button
                    type="button"
                    onClick={onClearSpeakerFilter}
                    className="mac-btn-secondary !h-[30px] !px-3.5 text-[12px]"
                  >
                    显示全部发言
                  </button>
                )}
              </div>
            </div>
          ) : (
            <div className="py-16 text-center space-y-2">
              <p className="text-[14px] font-medium text-[var(--text)]">还没有发言记录</p>
              <p className="text-[13px] text-[var(--muted)]">
                {isEnded
                  ? '本场会议未记录到转写发言。'
                  : meeting.input_kind === 'audio_file'
                    ? isImporting
                      ? '正在识别音频，转写结果会逐段出现在这里。'
                      : '暂未识别到转写发言，可在上方选择音频导入或在下方手动补充。'
                    : '点击上方「开始收听」采集会议声音，或在下方直接补充讨论内容。'}
              </p>
            </div>
          )
        ) : (
          <div ref={listRef} className="flex flex-col">
            {virtual.paddingTop > 0 && (
              <div
                aria-hidden="true"
                className="shrink-0"
                style={{ height: virtual.paddingTop }}
              />
            )}
            {segments.slice(virtual.startIndex, virtual.endIndex).map((seg, offset) => {
            const idx = virtual.startIndex + offset
            const segId = seg.segment_id || seg.id || `seg-${idx}`
            const rowKey = `${meeting.id}\0${segId}\0${seg.interim ? 1 : 0}`
            const isFocused = focusedSegmentId === segId
            const attached = seg.meeting_id === meeting.id && seg.type === 'transcript.final' && !seg.transcript_disputed
              ? (questionsBySegment.get(segId) ?? []).filter(q => q.anchor_ref?.revision === seg.revision) : []
            const ts = formatShortClock(segmentTime(seg))
            const sourceLabel = seg.speaker || SPEECH_SOURCE_LABELS[seg.source] || seg.source
            const isDisputed = Boolean(seg.transcript_disputed)
            const speaker = speakerLocalView?.segments[segId]
            const applySpeakerAction = async (action:
              | 'confirm_suggestion' | 'reject_suggestion'
              | 'confirm_tentative_segment' | 'confirm_legacy_segment' | 'clear_legacy_segment'
            ) => {
              if (!onApplySpeakerLabel || !speaker || busySpeakerSegId) return
              let payload: SpeakerLabelPayload
              if (action === 'confirm_suggestion' || action === 'reject_suggestion') {
                if (!speaker.group || !speaker.group_state_token || !speaker.suggested_profile_id) return
                payload = {
                  action,
                  group_id: speaker.group,
                  expected_group_token: speaker.group_state_token,
                  profile_id: speaker.suggested_profile_id,
                }
              } else {
                if (!speaker.segment_state_token) return
                payload = { action, segment_id: segId, expected_segment_token: speaker.segment_state_token }
              }
              setBusySpeakerSegId(segId)
              try {
                await onApplySpeakerLabel(payload)
              } catch {
                // The meeting hook reports the conflict and refreshes the speaker view.
              } finally {
                setBusySpeakerSegId(null)
              }
            }

            return (
              <div
                key={rowKey}
                ref={virtual.getItemRef(segId)}
                data-segment-id={segId}
                data-revision={seg.revision}
                tabIndex={-1}
                className={`${idx < segments.length - 1 ? 'mb-3 ' : ''}group data-[evidence-focus=true]:ring-2 data-[evidence-focus=true]:ring-[var(--accent)] rounded-[14px] px-4 py-3 transition-colors duration-150 ${
                  isFocused
                    ? 'bg-[var(--accent-soft)] ring-1 ring-[var(--accent)]'
                    : openSpeakerSegId === seg.segment_id
                      ? 'bg-[var(--accent-soft)]/45 ring-1 ring-[var(--accent)]/30'
                      : 'hover:bg-[var(--panel)]'
                }`}
              >
                <div className="flex items-center justify-between gap-2 mb-1.5">
                  <div className="flex items-center gap-2 flex-wrap text-[12px]">
                    <span className="mono-num text-[var(--muted)]">{ts}</span>
                    <span className="inline-flex items-center gap-1.5 rounded-[6px] bg-[var(--panel)] border border-[var(--line)] px-2 py-0.5 text-[12px] font-medium text-[var(--body-ink)]">
                      {renderSourceIcon(seg.source)}
                      {sourceLabel}
                    </span>
                    {!seg.interim &&
                      seg.type === 'transcript.final' &&
                      seg.segment_id &&
                      speakerLocalView?.feature_enabled &&
                      speakerLocalView?.enabled &&
                      onApplySpeakerLabel &&
                      onEnrollVoiceprint && (
                        <SpeakerSegmentBadge
                          segmentId={seg.segment_id}
                          info={speaker}
                          isOpen={openSpeakerSegId === seg.segment_id}
                          busy={busySpeakerSegId !== null}
                          liveFollowMode={speakerLiveFollowMode}
                          onToggleOpen={() =>
                            setOpenSpeakerSegId((cur) =>
                              cur === seg.segment_id ? null : seg.segment_id!,
                            )
                          }
                          onConfirmSuggestion={() => void applySpeakerAction('confirm_suggestion')}
                          onRejectSuggestion={() => void applySpeakerAction('reject_suggestion')}
                          onConfirmTentative={() => void applySpeakerAction('confirm_tentative_segment')}
                          onConfirmLegacy={() => void applySpeakerAction('confirm_legacy_segment')}
                          onClearLegacy={() => void applySpeakerAction('clear_legacy_segment')}
                        />
                      )}
                    {seg.interim && (
                      <span className="text-[12px] text-[var(--accent-ink)]">识别中…</span>
                    )}
                    {!seg.interim && isRefining(seg) && (
                      <span className="inline-flex items-center rounded-[6px] bg-[var(--accent-soft)] px-2 py-0.5 text-[12px] font-medium text-[var(--accent-ink)]">
                        精修中
                      </span>
                    )}
                    {seg.corrected && (
                      <span className="text-[12px] text-[var(--success)]">已更正</span>
                    )}
                  </div>
                  {!seg.interim && seg.segment_id && (
                    <button
                      type="button"
                      onClick={() => onInspectSegment(seg)}
                      className={`text-[12px] font-medium hover:underline transition-opacity cursor-pointer ${
                        isDisputed
                          ? 'opacity-100 text-[var(--warning)]'
                          : 'opacity-0 group-hover:opacity-100 focus:opacity-100 text-[var(--accent-ink)]'
                      }`}
                    >
                      {isDisputed ? '转写有分歧 · 查看依据' : '原话 / 回听'}
                    </button>
                  )}
                </div>

                <p
                  onClick={() => !seg.interim && seg.segment_id && onInspectSegment(seg)}
                  className={`text-[14px] leading-[1.7] whitespace-pre-wrap ${
                    seg.interim ? 'text-[var(--muted)]' : 'text-[var(--text)] cursor-pointer'
                  }`}
                >
                  {seg.text}
                </p>

                {/* Inline verification cards attached to this turn */}
                {attached.length > 0 && (() => {
                  const presented: PresentedQuestionRow[] = attached.map((q) => ({
                    q,
                    ...questionPresentation(evidenceContext, q),
                  }))
                  const visibleAttached = presented.filter((row) => !row.canCollapse)
                  const collapsedAttached = presented.filter((row) => row.canCollapse)
                  const autoTriggers = computeAutoExpandTriggers(
                    `${meeting.id}:${segId}`,
                    collapsedAttached,
                    selectedQuestionId,
                    trimmedSearch,
                  )
                  const manualExpanded = expandedSegments.has(segId)
                  const tempExpanded = isAutoExpandActive(
                    autoTriggers,
                    dismissedAutoBySegment[segId],
                  )
                  const segExpanded = manualExpanded || tempExpanded

                  const renderInlineCard = (row: PresentedQuestionRow) => {
                    const { q, state, shortAnswer, feishuPendingJobs, answer } = row
                    const active = selectedQuestionId === q.id
                    const hasFeishuUnknown = feishuPendingJobs.some((job) => job.state === 'unknown')
                    const summaryLine =
                      shortAnswer?.trim() ||
                      answer?.uncertainty?.find((item) => typeof item === 'string' && item.trim())?.trim() ||
                      ''
                    const primaryHref =
                      safeURL(answer?.original_evidence?.url)?.href ||
                      answer?.sources?.map((s) => safeURL(s.url)?.href).find(Boolean)
                    const primaryLabel = answer?.original_evidence?.label?.trim() || '原文'
                    const showCompactState =
                      state !== 'completed' || (isOwner && feishuPendingJobs.length > 0)

                    return (
                      <div
                        key={`${q.meeting_id ?? ''}:${q.id}`}
                        role="group"
                        aria-label={q.title}
                        data-transcript-question-id={q.id}
                        data-question-state={state}
                        onClick={() => onSelectQuestion(q.id)}
                        className={`w-full text-left rounded-[10px] border px-3 py-2.5 transition-colors duration-150 cursor-pointer ${
                          active
                            ? 'border-[var(--accent)] bg-[var(--accent-soft)]'
                            : 'border-[var(--line)] bg-[var(--panel)]/85 hover:border-[var(--border)]'
                        }`}
                      >
                        <div className="flex items-start justify-between gap-2">
                          <div className="min-w-0 flex-1 space-y-1">
                            {showCompactState && (
                              <div className="flex items-center gap-1.5 flex-wrap">
                                <QuestionStateBadge state={state} />
                                {isOwner && feishuPendingJobs.length > 0 && (
                                  <span className="inline-flex items-center rounded-full border border-[var(--warning-line)] bg-[var(--warning-bg)] px-2 py-0.5 text-[11px] font-medium text-[var(--warning)] whitespace-nowrap">
                                    {hasFeishuUnknown ? '飞书待核对' : '飞书待确认'}
                                  </span>
                                )}
                              </div>
                            )}
                            <div className="text-[13px] font-medium text-[var(--text)] leading-snug">
                              {q.title}
                            </div>
                            {summaryLine && (
                              <p className="text-[12.5px] text-[var(--body-ink)] line-clamp-2 leading-relaxed">
                                {summaryLine}
                              </p>
                            )}
                          </div>
                          <div className="shrink-0 flex items-center gap-2 pt-0.5">
                            {primaryHref && (
                              <a
                                href={primaryHref}
                                target="_blank"
                                rel="noopener noreferrer"
                                onClick={(e) => e.stopPropagation()}
                                className="inline-flex items-center gap-1 text-[12px] text-[var(--accent-ink)] hover:underline whitespace-nowrap"
                              >
                                <span>{primaryLabel}</span>
                                <ExternalLink className="w-3 h-3 shrink-0" />
                              </a>
                            )}
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation()
                                onSelectQuestion(q.id)
                              }}
                              className="text-[12px] font-medium text-[var(--accent-ink)] hover:underline whitespace-nowrap cursor-pointer"
                            >
                              {active ? '已展开' : '看详情'}
                            </button>
                          </div>
                        </div>
                      </div>
                    )
                  }

                  return (
                    <div className="mt-2.5 space-y-2">
                      {visibleAttached.map(renderInlineCard)}
                      {collapsedAttached.length > 0 && (
                        <div
                          className="space-y-2"
                          data-segment-collapsed-group={segId}
                          data-expanded={segExpanded ? 'true' : 'false'}
                        >
                          <button
                            type="button"
                            aria-expanded={segExpanded}
                            onClick={() => toggleSegmentCollapsed(segId, segExpanded, autoTriggers)}
                            className="w-full rounded-[9px] border border-[var(--line)] bg-[var(--panel)] hover:bg-[var(--nav-hover)] px-3 py-1.5 flex items-center justify-between gap-2 text-[12px] transition-colors duration-150 cursor-pointer"
                          >
                            <span className="inline-flex items-center gap-1.5 text-[var(--muted)] font-medium">
                              {segExpanded ? (
                                <ChevronDown className="w-3.5 h-3.5 shrink-0" />
                              ) : (
                                <ChevronRight className="w-3.5 h-3.5 shrink-0" />
                              )}
                              <span>
                                后台处理记录{' '}
                                <span className="mono-num tabular-nums">{collapsedAttached.length}</span>
                              </span>
                            </span>
                            <span className="text-[11.5px] text-[var(--muted)] shrink-0">
                              {segExpanded
                                ? tempExpanded && !manualExpanded
                                  ? '已临时展开 · 收起'
                                  : '收起'
                                : '展开'}
                            </span>
                          </button>
                          {segExpanded && collapsedAttached.map(renderInlineCard)}
                        </div>
                      )}
                    </div>
                  )
                })()}
              </div>
            )
          })}
            {virtual.paddingBottom > 0 && (
              <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />
            )}
          </div>
        )}
      </div>

      {/* Floating bottom composer (keyed by meeting.id to isolate drafts across meeting switches) */}
      {meeting.mode !== 'demo' && <TranscriptComposer
        key={meeting.id}
        meetingId={meeting.id}
        effectiveTheme={effectiveTheme}
        isEnded={isEnded}
        onAddUtterance={onAddUtterance}
        onOpenQuestionFromComposer={onOpenQuestionFromComposer}
      />}

      {openSpeakerSegId &&
        speakerLocalView?.feature_enabled &&
        speakerLocalView?.enabled &&
        onApplySpeakerLabel &&
        onEnrollVoiceprint && (() => {
          const activeSeg = segments.find(
            (s) => s.segment_id === openSpeakerSegId && !s.interim && !s.retracted,
          )
          if (!activeSeg?.segment_id) return null
          return (
            <SpeakerSegmentPopover
              key={`${meeting.id}:${activeSeg.segment_id}`}
              anchored
              meetingId={meeting.id}
              segmentId={activeSeg.segment_id}
              segment={activeSeg}
              info={speakerLocalView.segments[activeSeg.segment_id]}
              voiceRows={speakerLocalView.segments}
              groups={speakerLocalView.groups}
              profiles={speakerProfiles}
              modelsInstalled={speakerModelsInstalled}
              onClose={() => setOpenSpeakerSegId(null)}
              onApplyLabel={onApplySpeakerLabel}
              onEnrollVoiceprint={onEnrollVoiceprint}
            />
          )
        })()}
    </section>
  )
})
