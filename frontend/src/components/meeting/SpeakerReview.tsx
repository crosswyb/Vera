import {SpeakerEpoch} from './SpeakerViewFence'
import { memo, useContext, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { SpeakerMeetingScope } from './SpeakerMeetingScope'
import { SpeakerPersonEvidence } from './SpeakerPersonEvidence'
import { SpeakerMatchCheck } from './SpeakerMatchCheck'
import { SpeakerEnrollment } from './SpeakerEnrollment'
import { ApiError } from '../../lib/api'
import { audioTime, SPEECH_SOURCE_LABELS } from '../../lib/format'
import type { TranscriptSegment } from '../../lib/types'
import type { LocalApi } from './LocalMeetingMaterials'
import { actionLabels, identityText, isEditable, matchesRefs, toRef, validRefs,
  type Preview, type Ref, type ReviewAction, type ReviewView } from './speakerReviewModel'

type Props = { api: LocalApi; meetingId: string; segments: TranscriptSegment[]; permissionCurrent: () => boolean
  evidenceAvailable?:boolean; liveSelections?:boolean; matchAvailable?:boolean; ended?:boolean; profilesAvailable?:boolean; canEnable: boolean; onInspect: (segment: TranscriptSegment) => void }
const button = 'mac-btn-secondary !h-auto min-h-[28px] !px-2.5 py-1 text-xs'
const pageSize = 12

// Identity is scoped to this owner-only surface; never attach names to a transcript, search, or native command.
export const SpeakerReview = memo(function SpeakerReview(props: Props) {
  const epoch=useContext(SpeakerEpoch)
  const [open, setOpen] = useState(false)
  const [offset, setOffset] = useState(0)
  const [frozen, setFrozen] = useState<string[]>([])
  const [receipt,note]=useState('')
  const memory=useRef({scopeOpened:false,evidence:'',history:'',undo:null as null|{op:string;grant:number}})
  function close() { setOpen(false); setOffset(0); setFrozen([]);note('');memory.current={scopeOpened:false,evidence:'',history:'',undo:null} }
  useLayoutEffect(() => {
    if (!open) return
    function hidden() { if (document.hidden) close() }
    function escape(e: KeyboardEvent) { if (e.key === 'Escape' && !e.isComposing) close() }
    window.addEventListener('blur', close)
    document.addEventListener('visibilitychange', hidden)
    document.addEventListener('keydown', escape)
    return () => {
      window.removeEventListener('blur', close)
      document.removeEventListener('visibilitychange', hidden)
      document.removeEventListener('keydown', escape)
    }
  }, [open])
  const available = useMemo(
    () => (open ? validRefs(props.segments, props.meetingId) : []),
    [open, props.segments, props.meetingId],
  )
  const frozenIds = useMemo(() => (open ? new Set(frozen) : null), [open, frozen])
  const all = useMemo(
    () => (open && frozenIds ? available.filter(s => frozenIds.has(s.segment_id)) : []),
    [open, available, frozenIds],
  )
  const hasNewAvailable = useMemo(
    () => (open && frozenIds ? available.some(s => !frozenIds.has(s.segment_id)) : false),
    [open, available, frozenIds],
  )
  function useLatest() {
    const latest = open ? available : validRefs(props.segments, props.meetingId)
    setFrozen(latest.map(s => s.segment_id))
    setOffset(0)
    setOpen(true)
  }
  const end = Math.max(0, all.length - offset)
  const rows = open ? all.slice(Math.max(0, end - 120), end) : []
  return <section aria-label="本场发言人校对" className="min-h-0 max-h-[60%] shrink-0 overflow-y-auto border-b border-[var(--line)] px-4 py-2 text-[var(--text)]">
    <button className={button} aria-expanded={open} onClick={() => open ? close() : useLatest()}>
      {open ? '收起发言人校对' : '校对本场发言人'}</button>
    {open && hasNewAvailable &&
      <button className={button} onClick={useLatest}>载入新发言并重新选择</button>}
    {open&&receipt&&<p role="status" className="text-xs text-[var(--muted)]">{receipt}</p>}
    {open && props.permissionCurrent() && <ReviewPage {...props} rows={rows} memory={memory} note={note}
      key={JSON.stringify([props.meetingId,epoch,rows.map(toRef)])}
      older={end > 120 ? () => setOffset(n => n + 120) : undefined}
      newer={offset > 0 ? () => setOffset(n => Math.max(0, n - 120)) : undefined} />}
  </section>
})

type PageProps = Props & { memory: {current:{scopeOpened:boolean;evidence:string;history:string;undo:null|{op:string;grant:number}}}; note:(value:string)=>void; rows: (TranscriptSegment & Ref)[]; older?: () => void; newer?: () => void }
function ReviewPage({ api, meetingId, rows, permissionCurrent, canEnable, onInspect, profilesAvailable, evidenceAvailable, matchAvailable, liveSelections, ended, older, newer, memory, note }: PageProps) {
  const [view, setView] = useState<ReviewView | null>(null)
  const [page, setPage] = useState(0)
  const [selected, setSelected] = useState<string[]>([])
  const [name, setName] = useState('')
  const [action, setAction] = useState<ReviewAction>('label')
  const [preview, setPreview] = useState<Preview | null>(null)
  const [undoId, setUndoId] = useState('')
  const [consent, setConsent] = useState(false)
  const [disabling, setDisabling] = useState(false)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const active = useRef<AbortController | null>(null)
  const seen = useRef('')
  const alive = useRef(false)
  const current = useRef(permissionCurrent)
  current.current = permissionCurrent
  const base = '/live/v2/meetings/' + encodeURIComponent(meetingId) + '/speaker-attribution/'
  const refs = rows.map(toRef)
  function resetEdits() {
    setPreview(null); setName(''); setSelected([]); setUndoId(''); setConsent(false); setDisabling(false)
  }
  function currentRequest(signal: AbortSignal) { return alive.current && !signal.aborted && current.current() }
  function request<T>(path: string, body: unknown, signal: AbortSignal) {
    return api<T>(base + path, { method: 'POST', fresh: true, body, signal, isCurrent: () => currentRequest(signal) })
  }
  async function run(work: (signal: AbortSignal) => Promise<void>, quiet = false) {
    if (active.current || !alive.current || !current.current()) return
    const controller = new AbortController()
    active.current = controller
    const timeout = window.setTimeout(() => {
      if (active.current !== controller) return
      controller.abort(); active.current = null
      if (alive.current) { setView(null); resetEdits(); setBusy(false); setMessage('未能核对当前状态，请刷新。') }
    }, 6000)
    if (!quiet) { setBusy(true); setMessage('') }
    try { await work(controller.signal) } catch (err) {
      if (currentRequest(controller.signal)) {
        setView(null); resetEdits()
        setMessage(err instanceof ApiError && err.status === 409
          ? '原话、授权或标注已变更。请刷新并重新预览。' : '当前无法核对权限或标注，请刷新后再试。')
      }
    } finally {
      window.clearTimeout(timeout)
      if (active.current === controller) { active.current = null; if (alive.current) setBusy(false) }
    }
  }
  async function read(signal: AbortSignal) {
    const result = await request<ReviewView>('view', { refs }, signal)
    if (!currentRequest(signal)) return
    if (!result || !Number.isSafeInteger(result.authorization_version) || result.authorization_version < 0 ||
        !(result.state === 'off' && Array.isArray(result.items) && !result.items.length ||
          result.state === 'meeting_only' && result.authorization_version > 0 && matchesRefs(result.items, refs))) throw new Error('invalid review')
    const stamp = JSON.stringify([result.state, result.authorization_version,
      result.items.map(i => [i.revision, i.attribution_version, i.state, i.group, i.manual_group])])
    if (seen.current && seen.current !== stamp) resetEdits()
    seen.current = stamp; setView(result)
    if(memory.current.undo?.grant===result.authorization_version&&result.state==='meeting_only')setUndoId(memory.current.undo.op)
    else memory.current.undo=null
    return result
  }
  async function refresh(signal: AbortSignal) { await read(signal) }
  useLayoutEffect(() => {
    alive.current = true
    void run(refresh)
    const timer = window.setInterval(() => { void run(refresh, true) }, 5000)
    return () => { alive.current = false; active.current?.abort(); active.current = null; window.clearInterval(timer) }
  }, []) // The parent's React key covers the meeting and all ordered source revisions.
  useLayoutEffect(() => {
    if (!preview) return
    const timer = window.setTimeout(() => { setPreview(null); setMessage('预览已过期，请重新预览。') }, 110_000)
    return () => window.clearTimeout(timer)
  }, [preview])
  function configure(enabled: boolean) {
    if (!view || enabled && (!consent || !canEnable) || !enabled && !disabling) return
    const version = view.authorization_version
    void run(async signal => {
      if (!enabled) { setView(null); resetEdits() }
      await request('permissions', { enabled, expected_version: version }, signal)
      if (currentRequest(signal)) await read(signal)
    })
  }
  const chosen = rows.filter(r => selected.includes(r.segment_id))
  // An acoustic group only has meaning inside the same capture epoch and track.
  const first = selected.length === 1 ? view?.items.find(i => i.segment_id === selected[0] && isEditable(i)) : undefined
  const groupPeers = first && view ? view.items.filter(i => isEditable(i) && i.segment_id !== first.segment_id &&
    (first.manual_group ? i.manual_group === first.manual_group :
      !i.manual_group && i.group && i.group === first.group && i.source === first.source && i.epoch === first.epoch)) : []
  const intervalText = (s: TranscriptSegment) => typeof s.audio_start_ms === 'number' && typeof s.audio_end_ms === 'number'
    ? audioTime(s.audio_start_ms) + '–' + audioTime(s.audio_end_ms) : '时间待核对'

  function makePreview() {
    if (view?.state !== 'meeting_only' || !chosen.length || action === 'label' && !name.trim()) return
    void run(async signal => {
      setPreview(null)
      const selectedRefs = chosen.map(toRef)
      const p = await request<Preview>('preview', {
        action, refs: selectedRefs, ...(action === 'label' ? { display_name: name.trim() } : {}),
      }, signal)
      if (!currentRequest(signal)) return
      if (!p || !/^[0-9a-f]{32}$/.test(p.preview_id) || p.action !== action ||
          p.authorization_version !== view.authorization_version || !matchesRefs(p.items, selectedRefs) ||
          !p.items.every(i => isEditable(i) && view.items.some(r => r.segment_id === i.segment_id &&
            r.attribution_version === i.attribution_version && r.state === i.state)) ||
          (action === 'label' && p.display_name !== name.trim())) throw new Error('stale preview')
      setPreview(p)
    })
  }
  function change(undo: boolean) {
    if (!view || undo && !undoId || !undo && !preview) return
    const op = crypto.randomUUID()
    void run(async signal => {
      const receipt = await request<{operation_id: string; authorization_version: number}>(
        undo ? 'undo' : 'apply', undo ? { previous_operation_id: undoId, operation_id: op } :
          { preview_id: preview!.preview_id, operation_id: op }, signal)
      if (!currentRequest(signal)) return
      if (receipt.operation_id !== op || receipt.authorization_version !== view.authorization_version) throw new Error('stale receipt')
      memory.current.undo=undo?null:{op,grant:receipt.authorization_version};note(undo?'已撤销本次标注。':'已保存所选原话的标注。')
      resetEdits()
      const result = await read(signal)
      if (!currentRequest(signal) || result?.state !== 'meeting_only' || result.authorization_version !== receipt.authorization_version) return
      setUndoId(undo ? '' : op)
    })
  }
  const visible = rows.slice(page * pageSize, (page + 1) * pageSize)
  function toggle(id: string) { setPreview(null); setSelected(old => old.includes(id) ? old.filter(k => k !== id) : [...old, id]) }
  return <div className="mt-2 space-y-2 text-[12px]">
    <p className="text-[var(--muted)]">只校对本场所选原话。不建声音档案，不跨会议识人。</p>
    {message && <p role="status">{message}</p>}
    {!view && <button className={button} disabled={busy} onClick={() => void run(refresh)}>{busy ? '正在核对…' : '刷新本场状态'}</button>}
    {view?.state === 'off' && <fieldset disabled={busy} className="space-y-1.5">
      <p>本场分人：关闭</p>
      {canEnable ? <><label className="flex items-start gap-2"><input type="checkbox" checked={consent} onChange={e=>setConsent(e.target.checked)} />
        已确认本场具备处理依据，只在本机为接下来录入的内容分组。</label>
        <button className={button} disabled={!consent} onClick={() => configure(true)}>仅区分本场</button></> :
        <p className="text-[var(--muted)]">仅能在录音开始前启用，不补算旧录音。</p>}
    </fieldset>}
    {view?.state === 'meeting_only' && <fieldset disabled={busy} className="space-y-2">
      <div className="flex flex-wrap items-center gap-2"><strong>仅区分本场</strong>{disabling ? <>
        <span>停止后将清除本场试验标注。</span><button className={button} onClick={() => configure(false)}>确认停用</button>
        <button className={button} onClick={() => setDisabling(false)}>取消</button></> :
        <button className={button} onClick={() => setDisabling(true)}>停用本场分人</button>}</div>
      {!visible.length && <p>尚无可校对的稳定原话。实时转写不受影响。</p>}
      <ul className="divide-y divide-[var(--line)]">{visible.map((s,n) => {
        const item = view.items[page * pageSize + n]
        if (!item) return null
        return <li key={s.segment_id} className="flex flex-wrap items-start gap-2 py-2">
          <label className="flex min-w-0 flex-1 items-start gap-2">
            <input type="checkbox" className="mt-1" checked={selected.includes(s.segment_id)}
              disabled={!isEditable(item)} onChange={() => toggle(s.segment_id)} aria-label={'选择原话：' + s.text} />
            <span className="min-w-0 break-words"><span className="block text-[var(--muted)]">
              {audioTime(s.audio_start_ms)} · {SPEECH_SOURCE_LABELS[s.source] || '原音源'} · {identityText(item)}
            </span>{s.text}</span>
          </label><button className={button} onClick={() => onInspect(s)}>查看原话</button>
          {matchAvailable&&ended&&item.state==='anonymous'&&isEditable(item)&&<SpeakerMatchCheck key={JSON.stringify([meetingId,item.segment_id,item.revision,view.authorization_version])} api={api} meetingId={meetingId} reference={toRef(item)} startMs={s.audio_start_ms??-1} endMs={s.audio_end_ms??-1} current={permissionCurrent} receipt={note}/>}
          {evidenceAvailable && item.state==='confirmed' && isEditable(item) && <SpeakerPersonEvidence resume={memory.current.evidence===item.segment_id} resumeHistory={memory.current.history===item.segment_id}
            persist={wanted=>{memory.current.evidence=wanted?item.segment_id:'';if(!wanted)memory.current.history=''}} requestHistory={()=>{memory.current.history=item.segment_id}} key={JSON.stringify([view.authorization_version,item.segment_id,item.revision,item.attribution_version,item.evidence_link_version])} api={api} grant={view.authorization_version} ended={ended===true} meetingId={meetingId} item={item} text={s.text} current={permissionCurrent}/>}
        </li>
      })}</ul>
      {rows.length > pageSize && <div className="flex flex-wrap items-center gap-2">
        <button className={button} disabled={!page} onClick={() => setPage(p => p - 1)}>上一页</button>
        <span>{page + 1} / {Math.ceil(rows.length / pageSize)}</span>
        <button className={button} disabled={(page + 1) * pageSize >= rows.length} onClick={() => setPage(p => p + 1)}>下一页</button>
      </div>}
      {(older || newer) && <div className="flex flex-wrap gap-2">{older && <button className={button} onClick={older}>查看更早的一批</button>}
        {newer && <button className={button} onClick={newer}>查看更新的一批</button>}<span>切换批次会清空选择。</span></div>}
      {!!selected.length && <div className="flex flex-wrap items-center gap-2">
        <label>所选 {selected.length} 段<select className="ml-2 bg-[var(--panel)] p-1" aria-label="操作" value={action}
          onChange={e => { setAction(e.target.value as ReviewAction); setPreview(null) }}>
          {Object.entries(actionLabels).map(([k,v]) => <option key={k} value={k}>{v}</option>)}</select></label>
        {groupPeers.length > 0 && <button className={button} onClick={()=>{
          setSelected([...selected,...groupPeers.map(i=>i.segment_id)]);setPreview(null)
        }}>加选本批同组另外 {groupPeers.length} 段</button>}
        {action === 'label' && <input aria-label="本场称呼" placeholder="本场称呼" maxLength={40} value={name}
          className="min-w-0 max-w-full rounded-md border border-[var(--line)] bg-[var(--panel)] px-2 py-1"
          onChange={e => { setName(e.target.value); setPreview(null) }} />}
        <button className={button} disabled={action === 'label' && !name.trim()} onClick={makePreview}>预览改动</button></div>}
      {preview && <div className="rounded-lg border border-[var(--line)] bg-[var(--panel)] p-2">
        <strong>确认范围：{chosen.length} 段 · {actionLabels[preview.action]}{preview.action === 'label' ? '：' + preview.display_name : ''}</strong>
        <ol className="my-1 max-h-32 overflow-y-auto">{chosen.map(s => <li key={s.segment_id} className="break-words">
          {intervalText(s)} · {SPEECH_SOURCE_LABELS[s.source] || '原音源'} · {s.text}</li>)}</ol>
        <button className={button} onClick={() => change(false)}>确认更改这 {chosen.length} 段</button></div>}
      {matchAvailable&&!ended&&<p className="text-xs text-[var(--muted)]">隔离验收仅支持散会后的合成归档片段。不做实时识人，也不会把会中的授权延续到会后。</p>}
      {profilesAvailable && !ended && <SpeakerMeetingScope key={view.authorization_version} resume={memory.current.scopeOpened} consulted={()=>{memory.current.scopeOpened=true}} api={api} meetingId={meetingId} current={permissionCurrent}/>}
      {profilesAvailable && <SpeakerEnrollment liveSelections={liveSelections} matchSelections={matchAvailable===true} receipt={note} key={JSON.stringify([view.authorization_version, view.items.map(i=>[i.segment_id,i.revision,i.state,i.attribution_version])])} api={api} meetingId={meetingId} grant={view.authorization_version} current={permissionCurrent} sources={rows.flatMap((s,i)=>{const item=view.items[i];return item&&item.state==='confirmed'&&isEditable(item)?[{item,text:s.text}]:[]})}/>}
      {undoId && <button className={button} onClick={() => change(true)}>撤销上一次标注</button>}
    </fieldset>}
  </div>
}
