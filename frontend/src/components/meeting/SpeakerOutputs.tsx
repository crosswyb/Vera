import { useContext,useLayoutEffect, useRef, useState } from 'react'
import {SpeakerEpoch} from './SpeakerViewFence'
import { SpeakerReadingPreview } from './SpeakerReadingPreview'
import { ApiError } from '../../lib/api'
import type { LocalApi } from './LocalMeetingMaterials'
import { matchesRefs, type Ref, type ReviewView } from './speakerReviewModel'

type Scope = { api: LocalApi; meetingId: string; grantVersion: number; current: () => boolean }
const button = 'mac-btn-secondary !h-auto min-h-[26px] !px-2.5 py-1 text-xs'

// Mounted with the meeting / actor generation / grant version as a React key.
// Even slow or abandoned calls cannot restore a result once the reference or scope changes.
function useScopedOutput(scope: Scope) {
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const [clock, setClock] = useState(0)
  const pending = useRef<AbortController | null>(null)
  const alive = useRef(false)
  const current = useRef(scope.current)
  current.current = scope.current
  useLayoutEffect(() => {
    alive.current = true
    function clear() { pending.current?.abort(); pending.current = null; setNotice(''); setBusy(false); setClock(i=>i+1) }
    function hidden() { if (document.hidden) clear() }
    window.addEventListener('blur', clear)
    document.addEventListener('visibilitychange', hidden)
    return () => { alive.current = false; pending.current?.abort()
      window.removeEventListener('blur',clear); document.removeEventListener('visibilitychange',hidden) }
  }, [])
  useLayoutEffect(() => {
    if (!notice) return
    const t=window.setTimeout(()=>setNotice(''),5000)
    return ()=>window.clearTimeout(t)
  },[notice,clock])
  async function run(work: (signal:AbortSignal)=>Promise<string>) {
    if (!alive.current || !current.current() || pending.current) return
    const c=new AbortController(); pending.current=c; setNotice(''); setBusy(true)
    const timer=window.setTimeout(()=>{ if(pending.current===c){c.abort(); pending.current=null;setBusy(false);setNotice('未能核对当前状态。')} },6500)
    try {
      const result=await work(c.signal)
      if (alive.current && !c.signal.aborted && current.current()) { setNotice(result);setClock(i=>i+1) }
    } catch(e) {
      if(alive.current && !c.signal.aborted && current.current()) setNotice(e instanceof ApiError && e.status===409 ?
        '条件未满足或记录已变化，请先核对原话、称呼和归档。' : '当前无法核对，无结果可用。')
    } finally {
      clearTimeout(timer)
      if (pending.current===c) {pending.current=null;if(alive.current)setBusy(false)}
    }
  }
  return {notice,busy,run}
}

export function SpeakerEvidenceName(props: Scope & {source:Ref}) {
  const {notice,busy,run}=useScopedOutput(props)
  return <div className="space-y-1">
    <button className={button} disabled={busy} onClick={()=>void run(async signal=>{
      const response=await props.api<ReviewView>('/live/v2/meetings/'+encodeURIComponent(props.meetingId)+'/speaker-attribution/view',
        {method:'POST',body:{refs:[props.source]},signal,fresh:true,isCurrent:props.current})
      if(response.state!=='meeting_only' || response.authorization_version!==props.grantVersion || !matchesRefs(response.items,[props.source])) throw new Error('stale')
      const item=response.items[0]
      return item.state==='confirmed' && !item.review_required && item.basis_state!=='awaiting_coverage' ? '本场人工确认：'+item.display_name : '没有可用的本场人工署名。'
    })}>核对本场署名</button>
    {notice && <p role="status" className="text-xs text-[var(--muted)]">{notice}</p>}
  </div>
}
type NamedStatus = {state:string;ready:boolean;cleanup_pending:boolean;filename?: string}
function describeReading(row:NamedStatus) {
  const residual='磁盘上可能仍有旧姓名，请核对残留。'
  if(typeof row.ready!=='boolean' || typeof row.cleanup_pending!=='boolean')throw new Error('unknown state')
  if(row.state==='ready' && row.ready===true && /^[a-f0-9]{32}\.html$/.test(row.filename||''))
    return '受管实名稿已生成：'+row.filename+(row.cleanup_pending?'。'+residual:'')
  if(row.ready)throw new Error('inconsistent state')
  if(row.state==='cleanup_pending')return '受管旧稿待清理。'+residual
  if(row.state==='file_waiting_update')return '受管文件待更新。'+residual
  if(row.state==='not_generated')return '尚未生成受管实名稿。'
  throw new Error('unknown state')
}
export function SpeakerNamedReading(props:Scope & {canGenerate:boolean}) {
  const epoch=useContext(SpeakerEpoch),requested=useRef(false)
  return <NamedPanel key={epoch} {...props} requested={requested}/>
}
function NamedPanel(props:Scope & {canGenerate:boolean;requested:{current:boolean}}) {
  const [confirm,setConfirm]=useState(false)
  useLayoutEffect(()=>{const close=()=>setConfirm(false);const hidden=()=>{if(document.hidden)close()}
    window.addEventListener('blur',close);document.addEventListener('visibilitychange',hidden)
    return ()=>{window.removeEventListener('blur',close);document.removeEventListener('visibilitychange',hidden)}
  },[])
  const {notice,busy,run}=useScopedOutput(props)
  const route='/live/v2/meetings/'+encodeURIComponent(props.meetingId)+'/speaker-attribution/named-reading'
  function send(write:boolean) {
    if(write && (!confirm || !props.canGenerate))return
    props.requested.current=true;setConfirm(false)
    void run(async signal=>describeReading(await props.api<NamedStatus>(route,{method:write?'POST':'GET',fresh:true,signal,
      isCurrent:props.current,...(write?{body:{expected_authorization_version:props.grantVersion}}:{})})))
  }
  // After our write only the neutral intention to inspect survives. The filename and reader
  // reset on every visibility epoch; a completely new authenticated GET supplies any new status.
  useLayoutEffect(()=>{if(props.requested.current && props.current())send(false)},[])
  return <div className="mt-2 space-y-1.5 rounded-lg border border-[var(--line)] p-2.5 text-xs">
    <strong>实名阅读稿 · 仅本机</strong>
    <p>默认阅读稿不加署名。只有人工确认的称呼才写入另一份受管文件；另存和已复制的副本不能由 Vera 撤回。</p>
    <div className="flex flex-wrap items-center gap-2">
      <button className={button} disabled={busy} onClick={()=>send(false)}>核对实名稿状态</button>
      {props.canGenerate && (confirm ? <>
        <button className={button} disabled={busy} onClick={()=>send(true)}>确认生成本机实名稿</button>
        <button className={button} onClick={()=>setConfirm(false)}>取消</button></> :
        <button className={button} disabled={busy} onClick={()=>void run(async signal=>{
          const view=await props.api<ReviewView>(route.replace(/named-reading$/, 'view'), {
            method:'POST',body:{refs:[]},signal,fresh:true,isCurrent:props.current})
          if(signal.aborted || !props.current() || view.state!=='meeting_only' ||
              view.authorization_version!==props.grantVersion) return '本场未授权生成实名稿。'
          setConfirm(true); return '请确认是否另行保存本机实名稿。'
        })}>另生成已确认署名稿…</button>)}
    </div>
    {props.canGenerate && <SpeakerReadingPreview key={route+props.grantVersion} api={props.api} route={route} version={props.grantVersion} current={props.current}/>}
    {notice && <p role="status" className="break-all text-[var(--muted)]">{notice}</p>}
  </div>
}
