import { useLayoutEffect, useMemo, useRef, useState } from 'react'
import {
  AudioLines, ChartNoAxesColumn, CircleHelp, ClipboardList,
  ListChecks, PencilLine, UserRound, X,
} from 'lucide-react'
import { audioTime } from '../../lib/format'
import { input, message } from '../../lib/vaultTypes'
import type { LocalApi } from './LocalMeetingMaterials'
import type { MinuteItem, MinuteSource } from './MinutesWorkspace'

type Topic = { title: string; items: MinuteItem[] }
export interface Reading {
  focus: MinuteItem[]
  decisions: MinuteItem[]
  actions: MinuteItem[]
  questions: MinuteItem[]
  metrics: (MinuteItem & { cells: [string, string, string, string] })[]
  topics: Topic[]
}

interface Props {
  reading: Reading
  api: LocalApi
  base: string
  revision: number
  readOnly: boolean
  onChange: () => void
  onLocate: (id: string, revision?: number) => void
}

const heading = 'flex items-center gap-2 text-[15px] font-semibold text-[var(--text)] [&>svg]:size-[17px] [&>svg]:text-[var(--accent-ink)]'
const tag = 'inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 bg-[var(--accent-soft)] text-[var(--accent-ink)] text-[12px] font-medium tabular-nums whitespace-nowrap cursor-pointer hover:underline'
const secondary = 'text-[12px] text-[var(--muted)]'
const nav = 'inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-[12.5px] font-medium cursor-pointer hover:bg-[var(--nav-hover)] aria-pressed:bg-[var(--accent-soft)] aria-pressed:text-[var(--accent-ink)] [&>svg]:size-4'
const states: Record<string, string> = {
  proposed: '提议待定', conditional: '有条件', disputed: '待核实', done: '已完成',
  cancelled: '已撤销', superseded: '已替代', accepted: '已认领', assigned: '已指派', pending: '待确认',
}

function text(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

function factNotes(fact: MinuteItem) {
  return [
    text(fact.fields?.scope), text(fact.fields?.condition), text(fact.fields?.exclusion),
  ].filter(value => value && !fact.text.includes(value)).join(' · ')
}

function sources(items: MinuteItem[]) {
  const refs = new Map<string, MinuteSource>()
  for (const item of items) {
    for (const ref of item.source_refs ?? []) {
      refs.set(JSON.stringify([ref.segment_id, ref.revision, ref.quote]), ref)
    }
  }
  return [...refs.values()].sort((a, b) => (a.start_ms ?? Infinity) - (b.start_ms ?? Infinity))
}

function TopicEvidence({ topic, onLocate, selected }: { topic: Topic; onLocate: Props['onLocate']; selected?: string }) {
  const refs = sources(topic.items)
  const active = topic.items.find(item => item.id === selected)
  return (
    <div className="space-y-4">
      {topic.items.map((item, idx) => (
        <div key={item.id + idx} aria-current={item === active || undefined}>
          {item === active && <span className={tag}>当前条目</span>}{' '}
          {item.status && states[item.status] && <span className={secondary}>{states[item.status]} · </span>}
          {item.text}
          {!!item.field_revisions && <span className={secondary}> · 会后修订</span>}
          {factNotes(item) && <p className={secondary}>{factNotes(item)}</p>}
        </div>
      ))}
      <h5 className={heading}>原话摘录 <span className={secondary}>{refs.length} 段</span></h5>
      {refs.map((ref, index) => (
        <div key={index} className="border-l-2 border-[var(--accent-ring)] pl-3">
          <div className="flex items-center flex-wrap gap-2">
            <button type="button" className={tag} onClick={() => onLocate(ref.segment_id, ref.revision)}>
              定位原话{typeof ref.start_ms === 'number' && ' · ' + audioTime(ref.start_ms)}
            </button>
            {ref.disputed && <span className="text-[12px] text-[var(--warning)]">转录有分歧</span>}
            {ref.confirmed_speaker && <span className={secondary}>{ref.confirmed_speaker}</span>}
          </div>
          <blockquote className="mt-1 whitespace-pre-wrap">
            {active?.source_refs?.some(r => r.segment_id === ref.segment_id && r.revision === ref.revision && r.quote === ref.quote)
              ? <mark className="bg-[var(--accent-soft)] text-[var(--accent-ink)]">{ref.quote}</mark> : ref.quote}
          </blockquote>
        </div>
      ))}
    </div>
  )
}

function EvidenceDialog({ topic, onLocate, onDismiss, selected }: {
  selected: string
  topic: Topic; onLocate: Props['onLocate']; onDismiss: () => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  useLayoutEffect(() => {
    const el = dialog.current!
    el.showModal()
    return () => { if (el.open) el.close() }
  }, [])
  return (
    <dialog ref={dialog} aria-label={topic.title} onCancel={onDismiss}
      className="m-auto w-[540px] max-w-[93vw] max-h-[78vh] rounded-2xl border border-[var(--line)] bg-[var(--raised)] text-[var(--body-ink)] shadow-xl backdrop:bg-black/30 vera-scroll [overflow-wrap:anywhere]">
      <div className="sticky top-0 flex items-center justify-between gap-2 px-5 py-3 bg-[var(--raised)] border-b border-[var(--line)]">
        <h4 className={heading}>{topic.title}</h4>
        <button type="button" className={nav} aria-label="关闭原话" onClick={onDismiss}><X /></button>
      </div>
      <div className="p-5 text-[14px] leading-6">
        <TopicEvidence topic={topic} selected={selected} onLocate={(id, rev) => { onDismiss(); onLocate(id, rev) }} />
      </div>
    </dialog>
  )
}

function TopicReview({ topics, onLocate }: { topics: Topic[]; onLocate: Props['onLocate'] }) {
  const [index, setIndex] = useState(0)
  const topic = topics[index] ?? topics[0]
  if (!topic) return <p>暂无可核对的议题，可在全部事实中查找原话。</p>
  return (
    <div className="grid gap-5 @[620px]:grid-cols-[minmax(160px,30%)_1fr]">
      <div className="vera-scroll overflow-auto max-h-48 @[620px]:max-h-[55vh] space-y-1">
        {topics.map((item, i) => (
          <button type="button" key={i} className={nav + ' w-full text-left'} aria-pressed={topic === item}
            onClick={() => setIndex(i)}>{item.title}</button>
        ))}
      </div>
      <article className="min-w-0">
        <h4 className={heading + ' mb-3'}>{topic.title}</h4>
        <TopicEvidence topic={topic} onLocate={onLocate} />
      </article>
    </div>
  )
}

function ownerField(item: MinuteItem) {
  return ['lead', 'assigned', 'accepted', 'team'].find(field => text(item.roles?.[field])) ?? 'assigned'
}

function WorkItem({ item, citation, busy, disabled, onEdit }: {
  item: MinuteItem; citation: React.ReactNode; busy: boolean; disabled: boolean
  onEdit: (field: string, value: string) => Promise<boolean>
}) {
  const [editing, setEditing] = useState(false)
  const field = ownerField(item)
  const owner = text(item.roles?.[field])
  const [draft, setDraft] = useState(owner)
  const done = item.status === 'done'
  const previous = item.field_revisions?.status?.original_value
  const restore = previous === 'accepted' || (!previous && field === 'accepted') ? 'accepted' : 'assigned'
  const locked = disabled || !!item.basis_stale || !!item.requires_rebind
  return (
    <div className="py-3 first:pt-0 last:pb-0">
      <div className="flex gap-2.5 items-start">
        <input type="checkbox" className="size-4 shrink-0 mt-1 accent-[var(--accent)]" aria-label={item.text}
          checked={done} disabled={locked} title={done ? '重新设为待办' : '标记为已完成'}
          onChange={() => void onEdit('status', done ? restore : 'done')} />
        <div className="min-w-0 grow">
          <p className={done ? 'line-through text-[var(--muted)]' : 'font-medium text-[var(--text)]'}>{item.text}</p>
          {factNotes(item) && <p className={secondary}>{factNotes(item)}</p>}
          <div className="mt-1.5 flex items-center flex-wrap gap-x-3 gap-y-1 text-[12px] text-[var(--muted)]">
            <button type="button" disabled={locked} aria-label={'负责人 · ' + item.text}
              aria-expanded={editing} onClick={() => { setDraft(owner); setEditing(!editing) }}
              className={'inline-flex items-center gap-1 enabled:hover:underline enabled:cursor-pointer ' + (owner ? '' : 'text-[var(--warning)]')}>
              <UserRound size={13} />{owner || '负责人待确认'}{!locked && <PencilLine size={12} />}
            </button>
            {text(item.fields?.due)} {citation}
          </div>
          {(item.field_revisions || item.requires_rebind || done) && (
            <p className={secondary}>{[done && '已完成', item.field_revisions && '含会后修订', item.requires_rebind && '请在全部事实中核对工作沿革'].filter(Boolean).join(' · ')}</p>
          )}
          {editing && (
            <form className="mt-2 space-y-2" onSubmit={e => {
              e.preventDefault()
              if (!locked && draft.trim() !== owner) {
                void onEdit(field, draft.trim()).then(saved => { if (saved) setEditing(false) })
              }
            }}>
              <input aria-label="负责人姓名" maxLength={800} autoFocus disabled={locked} value={draft}
                onChange={e => setDraft(e.target.value)} className={input + ' w-full'} />
              <div className="flex gap-2">
                <button className="mac-btn-primary !text-[12px] !h-7" disabled={locked || draft.trim() === owner}>{draft.trim() || !owner ? '保存负责人' : '清空负责人'}</button>
                <button type="button" className="mac-btn-secondary !text-[12px] !h-7" disabled={busy}
                  onClick={() => setEditing(false)}>取消</button>
              </div>
            </form>
          )}
        </div>
      </div>
    </div>
  )
}

function useTopics(reading: Reading) {
  const questions = reading.questions
  // A disputed assignment in the source ledger is not an active task.
  return useMemo(() => {
    const pending = new Set(questions.map(item => item.id))
    return reading.topics.map(topic => ({
      title: topic.title,
      items: topic.items.map(item => pending.has(item.id) ? { ...item, status: 'pending' } : item),
    }))
  }, [reading.topics, questions])
}

export function ReviewTopics({ reading, onLocate }: Pick<Props, 'reading' | 'onLocate'>) {
  const topics = useTopics(reading)
  return <TopicReview topics={topics} onLocate={onLocate} />
}

export function MinutesReading({
  reading, api, base, revision, onChange, readOnly, onLocate,
}: Props) {
  const [expanded, setExpanded] = useState(false)
  const [selected, setSelected] = useState<string | null>(null)
  const [status, setStatus] = useState('')
  const [busy, setBusy] = useState(false)
  const live = useRef(false)
  useLayoutEffect(() => {
    live.current = true
    return () => { live.current = false }
  }, [])
  const { focus, metrics, decisions, actions, questions } = reading
  const topics = useTopics(reading)
  const topic = selected === null ? null : topics.find(t => t.items.some(f => f.id === selected))
  const columns = metrics.some(row => row.cells[1] !== '—') ? [0, 1, 2, 3] : [0, 2]
  const columnNames = ['指标', '原值', '记录值', '变化']
  const workCount = actions.filter(item => item.status === 'done').length
  async function edit(item: MinuteItem, field: string, value: string) {
    if (readOnly || busy || item.basis_stale || item.requires_rebind) return false
    setBusy(true)
    setStatus('正在保存本项修订…')
    try {
      const result = await api<{ event_id?: string }>(base + '/minutes/events', {
        method: 'POST', body: {
          key: crypto.randomUUID(), expected_revision: revision, fact_id: item.id,
          action: 'confirm', field, value,
        },
      })
      if (!live.current) return false
      if (!result.event_id) throw Error('未收到保存回执，请刷新纪要后核对。')
      setStatus('修订已保存，如内容未更新请刷新纪要。')
      onChange()
      return true
    } catch (error) {
      if (live.current) setStatus(message(error))
      return false
    } finally {
      if (live.current) setBusy(false)
    }
  }
  function cite(item: MinuteItem) {
    const first = item.source_refs?.[0]
    if (!first) return null
    const time = typeof first.start_ms === 'number' ? audioTime(first.start_ms) : '原话'
    return (
      <button type="button" className={tag} aria-label={'核对原话 · ' + time}
        onClick={() => {
          if (topics.some(t => t.items.some(f => f.id === item.id))) setSelected(item.id)
          else onLocate(first.segment_id, first.revision)
        }}>
        <AudioLines size={13} />{time}
      </button>
    )
  }
  function statement(item: MinuteItem) {
    const pending = questions.includes(item)
    const owner = text(item.roles?.[ownerField(item)])
    const detail = [
      pending && ['conditional', 'proposed', 'disputed'].includes(item.status ?? '') && states[item.status!],
      pending && (owner || (item.kind === 'action' && '负责人待确认')),
      pending && text(item.fields?.due),
      factNotes(item),
    ].filter(Boolean).join(' · ')
    return (
      <div key={item.id}>
        {item.text} {cite(item)}
        {detail && <p className={secondary}>{detail}</p>}
        {item.field_revisions && <span className={secondary}>含会后修订</span>}
      </div>
    )
  }
  return (
    <div className="@container text-[14px] text-[var(--body-ink)] leading-6 [overflow-wrap:anywhere]">
      <div className="space-y-5">
        {!!focus.length && <div className="border-l-[3px] border-[var(--accent)] pl-3.5 space-y-2 text-[15px] leading-7">{focus.map(statement)}</div>}
        {!!metrics.length && (
          <div>
            <h4 className={heading}><ChartNoAxesColumn />关键数据</h4>
            <div className="mt-2 overflow-x-auto vera-scroll">
              <table className="w-full text-left text-[13px] tabular-nums [&_th]:px-2 [&_td]:px-2 [&_td]:py-2 [&_th]:font-medium">
                <thead className="text-[12px] text-[var(--muted)] bg-[var(--panel)]">
                  <tr>{[...columns.map(i => columnNames[i]), '原话'].map(h => <th key={h} scope="col" className="whitespace-nowrap py-1">{h}</th>)}</tr>
                </thead>
                <tbody>
                  {metrics.map(item => (
                    <tr key={item.id} className="border-b border-[var(--line)]">
                      {columns.map(i => <td key={i} className={i === 2 ? 'font-medium text-[var(--text)]' : ''}>{item.cells[i]}</td>)}
                      <td>{cite(item)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
        {!!decisions.length && <div className="space-y-3"><h4 className={heading}><ClipboardList />会议结论</h4>{decisions.map(statement)}</div>}
        {!focus.length && !decisions.length && !metrics.length && (
          <p className={secondary}>暂未提取到明确结论，可在全部事实中核对讨论内容。</p>
        )}
        <div className="min-w-0 space-y-5">
          {!!actions.length && (
            <section>
              <div className="flex flex-wrap items-center justify-between gap-1 mb-3">
                <h4 className={heading}><ListChecks />后续工作</h4>
                <span className={secondary}>已完成 {workCount} / {actions.length}</span>
              </div>
              {status && <div role="status" className="text-[12px] text-[var(--warning)]">{status}</div>}
              <div className="divide-y divide-[var(--line)]">
                {actions.map(item => <WorkItem key={item.id} item={item} citation={cite(item)}
                  disabled={readOnly || busy} busy={busy} onEdit={(field, value) => edit(item, field, value)} />)}
              </div>
            </section>
          )}
          {!!questions.length && (
            <section className="space-y-3">
              <h4 className={heading}><CircleHelp className="!text-[var(--warning)]" />待确认</h4>
              {(expanded ? questions : questions.slice(0, 6)).map(statement)}
              {questions.length > 6 && (
                <button type="button" className={nav} aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
                  {expanded ? '收起待确认事项' : '展开其余 ' + (questions.length - 6) + ' 项待确认'}
                </button>
              )}
            </section>
          )}
        </div>
      </div>
      {topic && selected && <EvidenceDialog topic={topic} selected={selected} onDismiss={() => setSelected(null)} onLocate={onLocate} />}
    </div>
  )
}
