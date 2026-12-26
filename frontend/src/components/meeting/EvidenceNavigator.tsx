import {SpeakerViewFence} from '../meeting/SpeakerViewFence'
import { useLayoutEffect, useRef, useState } from 'react'
import { ExternalLink, X } from 'lucide-react'
import { SpeakerEvidenceName } from './SpeakerOutputs'
import { ApiError } from '../../lib/api'
import { formatShortClock, safeURL, segmentTime, SPEECH_SOURCE_LABELS } from '../../lib/format'
import type { QuestionResultPayload, QuestionRecord, TranscriptReference } from '../../lib/types'

import { issue, loaded, questionPresentation, type Kind, type EvidenceContext } from './questionPresentation'
export { evidenceScope, type EvidenceContext } from './questionPresentation'

type Group = Kind | 'sources'
type Selection = { kind: Kind; index: number; ref: TranscriptReference }
type Preview = Selection & { text?: string; error?: string; located?: boolean }
const groups = [
  ['meeting_evidence', '本场证据', '回答没有引用本场发言。'],
  ['sources', '外部来源', '回答未列出外部来源，不代表没有本场证据。'],
  ['source_refs', '提问出处', '未关联提问片段。'],
] as const

function SourceCards({ answer }: { answer: QuestionResultPayload | null }) {
  const { sources: records, claims, original_evidence: original } = answer ?? {}
  if (!Array.isArray(records)) return null
  return records.map((source, index) => {
    const href = safeURL(source?.url)
    const id = source?.id || source?.source_id
    const link = href && !href.username && !href.password ? href : null
    const readable = link && typeof id === 'string' && id.trim() && source.read_status === 'read' &&
      records.filter(item => (item?.id || item?.source_id) === id).length === 1
    const verified = readable && original?.source_id === id && original.state === 'verified' &&
      original.url === source.url

    // Ordinary citations are validated against the read text. Only a separate
    // official-document lookup can confirm a particular original or clause.
    const quotes = readable && !original && Array.isArray(claims)
      ? claims
          .filter(claim => claim?.source_id === id && typeof claim.quote === 'string' && claim.quote.trim())
          .map(claim => claim.quote)
      : []
    let status = '已列入回答，原文未核实'
    if (verified) status = '已找到对应原文'
    else if (quotes.length) status = '已引用正文片段'
    return (
      <div key={index} className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/55 p-3 space-y-1.5 break-words">
        <div className="flex items-center justify-between gap-2">
          <strong className="text-[13px]">{source?.title || source?.domain || '来源 ' + (index + 1)}</strong>
          {link && (
            <a href={link.href} target="_blank" rel="noopener noreferrer"
              className="inline-flex items-center gap-1 text-xs text-[var(--accent-ink)] hover:underline shrink-0">
              打开<ExternalLink className="w-3 h-3" />
            </a>
          )}
        </div>
        <p className="text-xs text-[var(--muted)]">{status}</p>
        <p className="text-xs text-[var(--muted)]">{[source?.domain, source?.published_at].filter(Boolean).join(' · ')}</p>
        <div className="text-[12.5px] text-[var(--body-ink)]">
          {quotes.length ? [...new Set(quotes)].map(quote => <p key={quote}>{quote}</p>)
            : source?.quote || source?.snippet || source?.excerpt}
        </div>
      </div>
    )
  })
}

export function EvidenceNavigator({ question: q, context: ctx, initialGroup }: {
  question: QuestionRecord; context?: EvidenceContext; initialGroup: Group
}) {
  const { answer } = questionPresentation(ctx, q)
  const lists = { meeting_evidence: answer?.meeting_evidence, sources: answer?.sources, source_refs: q.source_refs }
  const [group, setGroup] = useState<Group>(initialGroup)
  const [preview, setPreview] = useState<Preview | null>(null)
  const request = useRef<AbortController | null>(null)
  const dialog = useRef<HTMLDialogElement>(null)
  const origin = useRef<{ button: HTMLElement; dossierTop: number; transcriptTop?: number } | null>(null)
  const ctxRef = useRef(ctx)
  ctxRef.current = ctx
  const list = lists[group]

  function restore() {
    const saved = origin.current
    origin.current = null
    if (!saved) return
    const dossier = document.getElementById('dossier-reader')
    if (saved.button.isConnected && dossier?.contains(saved.button)) {
      dossier.scrollTop = saved.dossierTop
      saved.button.focus({ preventScroll: true })
    } else {
      document.getElementById('dossier-heading')?.focus()
    }
  }

  function close() {
    request.current?.abort()
    request.current = null
    dialog.current?.close?.()
    const stream = document.getElementById('transcript-list')
    if (stream && origin.current?.transcriptTop !== undefined) stream.scrollTop = origin.current.transcriptTop
    ctxRef.current?.clearPinnedSegment?.()
    setPreview(null)
    restore()
  }

  useLayoutEffect(() => () => {
    request.current?.abort()
    ctxRef.current?.clearPinnedSegment?.()
    if (origin.current) queueMicrotask(restore)
  }, [])

  useLayoutEffect(() => {
    if (!preview) return
    const escape = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault()
        close()
      }
    }
    window.addEventListener('keydown', escape)
    if (!preview.located) {
      if (dialog.current && !dialog.current.open) dialog.current.showModal?.()
      dialog.current?.querySelector('button')?.focus()
      return () => window.removeEventListener('keydown', escape)
    }
    const stream = document.getElementById('transcript-list')
    const target = Array.from(stream?.querySelectorAll<HTMLElement>('[data-segment-id]') ?? []).find(
      el => el.dataset.segmentId === preview.ref.segment_id && el.dataset.revision === String(preview.ref.revision))
    if (!target || !stream) {
      setPreview({ ...preview, located: false, text: undefined, error: '当前转写页未显示这段发言，未能定位。' })
    } else {
      target.dataset.evidenceFocus = 'true'
      target.focus({ preventScroll: true })
      target.scrollIntoView?.({ block: 'center', behavior: 'instant' })
    }
    return () => {
      window.removeEventListener('keydown', escape)
      if (target) delete target.dataset.evidenceFocus
    }
  }, [preview])

  async function check(selection: Selection, locate = false) {
    const { kind, index, ref } = selection
    request.current?.abort()
    const controller = new AbortController()
    request.current = controller
    const invalid = issue(ctx, q, kind, ref)
    if (!ctx || invalid || !ctx.current(ctx.meetingId, ctx.authGeneration)) {
      setPreview({ kind, index, ref, error: invalid || '当前会议已变化。' })
      return
    }
    const body = { version: q.version, generation: q.generation, state: q.state, kind, index,
      segment_id: ref.segment_id, revision: ref.revision, transcript_epoch: ctx.page?.revision_epoch }
    const isCurrent = () => request.current === controller && !controller.signal.aborted &&
      ctx.current(ctx.meetingId, ctx.authGeneration)
    setPreview({ kind, index, ref })
    try {
      const path = '/live/v2/meetings/' + encodeURIComponent(ctx.meetingId) + '/questions/' + encodeURIComponent(q.id)
      const data = await ctx.api<Record<string, unknown>>(path + '/evidence', {
        method: 'POST', body, signal: controller.signal, isCurrent, onAccessDenied: ctx.accessDenied,
      })
      if (!isCurrent()) return
      const expected = { ...body, meeting_id: ctx.meetingId, question_id: q.id, quote: ref.quote ?? null }
      const segment = loaded(ctx, ref)
      if (!data || !Object.entries(expected).every(([key, value]) => data[key] === value) ||
          typeof data.text !== 'string' || !data.text.trim() || (ref.quote && !data.text.includes(ref.quote)) ||
          (segment && data.text !== segment.text) || (locate && !segment)) {
        setPreview({ kind, index, ref, error: '无法确认当前版本的原话，不能定位。' })
        return
      }
      if (locate) {
        if (origin.current) origin.current.transcriptTop = document.getElementById('transcript-list')?.scrollTop
        dialog.current?.close?.()
        ctx.revealTranscript(ref.segment_id)
        ctx.scrollToSegment?.(ref.segment_id)
        const stream = document.getElementById('transcript-list')
        stream?.dispatchEvent(
          new CustomEvent('vera-scroll-to-segment', { detail: { segmentId: ref.segment_id } }),
        )
      }
      setPreview({ kind, index, ref, text: data.text, located: locate })
    } catch (error) {
      if (!isCurrent()) return
      const changed = error instanceof ApiError && [404, 409].includes(error.status)
      setPreview({ kind, index, ref, error: changed ? '依据已失效或无法核对，请刷新后重试。' : '读取原话失败，请稍后重试。' })
    }
  }

  const quote = preview?.ref?.quote
  const text = preview?.text
  const start = quote && text ? text.indexOf(quote) : -1
  return (
    <div className="space-y-3 text-[13px]">
      {preview?.located && <button className="mac-btn-secondary sticky top-0 z-10" type="button" onClick={close}>返回查证问题</button>}
      <div role="group" aria-label="按用途查看引用" className="grid grid-cols-3 rounded-xl bg-[var(--panel)] p-1 gap-1">
        {groups.map(([key, label]) => (
          <button type="button" key={key} aria-pressed={group === key}
            className="rounded-lg p-1 text-[12px] text-[var(--muted)] aria-pressed:bg-[var(--raised)] aria-pressed:text-[var(--text)] aria-pressed:shadow-sm"
            onClick={() => { close(); setGroup(key) }}>
            {label} <span className="mono-num">{Array.isArray(lists[key]) ? lists[key].length : '未知'}</span>
          </button>
        ))}
      </div>
      {!Array.isArray(list) ? (
        <p className="text-[var(--muted)]">{!answer && group !== 'source_refs' ? '本轮暂无可用的最终记录。' : '未保留这类记录，数量未知。'}</p>
      ) : list.length === 0 ? (
        <p className="text-[var(--muted)]">{groups.find(([key]) => key === group)?.[2]}</p>
      ) : group === 'sources' ? (
        <SourceCards answer={answer} />
      ) : (
        <>
          <p className="text-xs text-[var(--muted)]">{group === 'source_refs' ? '提问关联的发言，不计入回答证据。' : '回答采用的本场引文，点开核对当前原话。'}</p>
          {lists[group]?.map((ref, index) => {
            const problem = issue(ctx, q, group, ref)
            const anchor = !problem && group === 'source_refs' && q.anchor_ref?.segment_id === ref.segment_id &&
              q.anchor_ref.revision === ref.revision && (q.anchor_ref.meeting_id ?? ctx?.meetingId) === ctx?.meetingId
            const segment = !problem && ctx && loaded(ctx, ref)
            return (
              <button type="button" key={index} disabled={!!problem}
                className="w-full rounded-xl border border-[var(--line)] p-3 text-left space-y-1.5 enabled:hover:bg-[var(--panel)] disabled:text-[var(--muted)]"
                onClick={event => {
                  origin.current = { button: event.currentTarget, dossierTop: document.getElementById('dossier-reader')?.scrollTop ?? 0 }
                  void check({ kind: group, index, ref })
                }}>
                <span className="block text-xs text-[var(--muted)]">{index + 1} · {anchor ? '提问锚点' : group === 'source_refs' ? '提问出处' : '本场证据'}</span>
                {segment && <span className="block text-[13px] font-medium">
                  {formatShortClock(segmentTime(segment))} · {segment.speaker || SPEECH_SOURCE_LABELS[segment.source] || '本场发言'}
                </span>}
                <span className="block text-[12px]">{problem || (segment ? '查看原话' : '只读预览')}</span>
              </button>
            )
          })}
        </>
      )}
      {preview && !preview.located && (
        <dialog ref={dialog} aria-labelledby="citation-dialog-title" onCancel={event => { event.preventDefault(); close() }}
          className="fixed inset-0 m-auto w-[min(90vw,500px)] rounded-2xl bg-[var(--surface)] p-5 shadow-xl text-[var(--text)] backdrop:bg-black/25 space-y-3">
          <div className="flex justify-between items-center">
            <h3 id="citation-dialog-title" className="font-semibold">核对原话</h3>
            <button type="button" className="mac-btn-ghost" onClick={close} aria-label="关闭预览"><X size={16} /></button>
          </div>
          <div role="status" className="max-h-[50vh] overflow-auto whitespace-pre-wrap break-words leading-relaxed">
            {preview.error || (!text ? '正在核对原话…' : start >= 0 && quote
              ? <>{text.slice(0, start)}<mark>{quote}</mark>{text.slice(start + quote.length)}</> : text)}
          </div>
          {text && !preview.error && ctx?.available && ctx.speakerReviewVersion !== undefined &&
            ctx.speakerReviewVersion > 0 && typeof preview.ref.revision === 'number' && !issue(ctx, q, preview.kind, preview.ref) &&
            ctx.current(ctx.meetingId,ctx.authGeneration) && (
              <SpeakerViewFence api={ctx.api}><SpeakerEvidenceName key={JSON.stringify([ctx.meetingId,ctx.authGeneration,ctx.speakerReviewVersion,
                preview.ref.segment_id,preview.ref.revision])} api={ctx.api} meetingId={ctx.meetingId}
                grantVersion={ctx.speakerReviewVersion} source={{segment_id:preview.ref.segment_id, revision:preview.ref.revision}}
                current={() => ctx.current(ctx.meetingId,ctx.authGeneration)} /></SpeakerViewFence>
            )}
          {text && !preview.error && (ctx && loaded(ctx, preview.ref)
            ? <button className="mac-btn-secondary" type="button" onClick={() => void check(preview, true)}>定位到转写</button>
            : <p className="text-xs text-[var(--muted)]">原话已核对，但当前转写页未加载该段，仅供预览。</p>)}
        </dialog>
      )}
    </div>
  )
}
