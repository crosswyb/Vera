import {useContext,useEffect,useRef,useState} from 'react'
import {SpeakerEpoch} from './SpeakerViewFence'
import {liveMinutes} from './speakerLiveConsent'
import type {LocalApi} from './LocalMeetingMaterials'
type Props={api:LocalApi;meetingId:string;current:()=>boolean}
type Reference={segment_id:string;revision:number}
type Permission={state:'off'|'live_match';use_version:number;expires_at:number;may_enable:boolean}
type Outcome={state:'off'|'armed'|'running'|'expired'|'stale'|'needs_reconsent'|'unknown'|'suggested'|'rejected'|'accepted';use_version:number;reference?:Reference;task_id?:string;decision_version?:string;display_name?:string}
const labels:Record<Outcome['state'],string>={off:'未启用本场实时比对。',armed:'已获本场实时授权，正在等待合成输入及本场可用样本。',running:'本机正在核对当前合成片段。',expired:'本次核对时限已过，结果已隐藏。请在下次开始输入前展开实时核对。',stale:'授权、档案或原话已变化，旧建议已失效。',needs_reconsent:'本轮新录音尚未授权实时比对；请先撤回并在停录后重新授权。',unknown:'这段无法确定是谁，仍然匿名。',suggested:'待人工复核；不是已确认的人名。',accepted:'已经人工确认本句，其他段落不变。',rejected:'已排除此项建议。'}
const btn='mac-btn-secondary !h-auto min-h-[28px] !px-2.5 text-xs'
const number=(n:unknown)=>typeof n==='number'&&Number.isSafeInteger(n)&&n>=0
function allowed(r:Outcome,v:number){return r&&Object.hasOwn(labels,r.state)&&r.use_version===v&&(r.state==='suggested'?
  !!r.reference&&typeof r.reference.segment_id==='string'&&r.reference.segment_id.length>0&&number(r.reference.revision)&&r.reference.revision>0&&
  typeof r.display_name==='string'&&r.display_name.trim().length>0&&r.display_name.length<=100&&/^[a-f0-9]{32}$/.test(r.task_id||'')&&/^[a-f0-9]{64}$/.test(r.decision_version||''):
  r.display_name===undefined&&r.task_id===undefined&&r.reference===undefined)}
export function SpeakerLiveMatch(props: Props) {
  // Only panel visibility survives a new transcript or capture generation.
  const [open, start] = useState(false)
  const generation = useContext(SpeakerEpoch)
  return <LiveReview key={generation} {...props} open={open} start={start}/>
}

function LiveReview({api,meetingId,current,open,start}:Props & {open:boolean;start:(value:boolean)=>void}){
 const [perm,grant]=useState<Permission|null>(null),[item,show]=useState<Outcome|null>(null),
  [choice,ask]=useState<'enable'|'off'|null>(null),[msg,say]=useState(''),[busy,working]=useState(false)
 const alive=useRef(true),checkScope=useRef(current),work=useRef<AbortController|null>(null),yielded=useRef(false);checkScope.current=current
 const base='/live/v2/meetings/'+encodeURIComponent(meetingId)+'/speaker-live-match/'
 function close(){yielded.current=true;work.current?.abort();work.current=null;start(false);grant(null);show(null);ask(null);say('');working(false)}
 useEffect(()=>{alive.current=true;const hidden=()=>{if(document.hidden)close()};window.addEventListener('blur',close);document.addEventListener('visibilitychange',hidden);return()=>{alive.current=false;work.current?.abort();window.removeEventListener('blur',close);document.removeEventListener('visibilitychange',hidden)}},[])
 async function load(action?:'enable'|'off'|'confirm'|'reject'){
   if(!alive.current||!checkScope.current()||document.hidden||work.current)return
   if((action==='enable'||action==='off')&&(choice!==action||!perm||action==='enable'&&(!perm.may_enable||perm.state!=='off')||action==='off'&&perm.state!=='live_match'))return
   if((action==='confirm'||action==='reject')&&(!item||item.state!=='suggested'))return
   const c=new AbortController();work.current=c;const valid=()=>alive.current&&!c.signal.aborted&&!document.hidden&&!yielded.current&&checkScope.current()
   const opts={fresh:true,signal:c.signal,isCurrent:valid};if(action){working(true);show(null);ask(null)}say('')
   const timer=setTimeout(()=>{if(work.current===c){c.abort();work.current=null;grant(null);show(null);ask(null);working(false);say('当前状态不可核实；旧建议已隐藏。')}},action?2000:670)
   try{
    if(action==='enable'||action==='off'){
      await api(base+'permission',{...opts,method:'POST',body:action==='off'?{expected_version:perm!.use_version,mode:'off'}:
       {expected_version:perm!.use_version,mode:'live_match',source:'microphone',confirmed_live:true,expires_at:Math.floor(Date.now()/1000)+liveMinutes*60}})
    }else if(action==='confirm'||action==='reject'){
      const res=await api<{state:string}>(base+'decide',{...opts,method:'POST',body:{task_id:item!.task_id,decision_version:item!.decision_version,action}})
      if(res.state!==(action==='confirm'?'accepted':'rejected'))throw Error()
    }
    if(!valid())return
    const p=await api<Permission>(base+'permission',opts)
    if(!valid())return
    if(!p||!['off','live_match'].includes(p.state)||!number(p.use_version)||typeof p.may_enable!=='boolean'||p.state==='live_match'&&(!number(p.expires_at)||p.expires_at<=Date.now()/1000))throw Error()
    const r=await api<Outcome>(base+'status',opts);if(!valid())return
    if(!allowed(r,p.use_version)||p.state==='off'&&r.state!=='off')throw Error()
    grant(p);show(r)
   }catch{if(valid()){grant(null);show(null);ask(null);say('当前授权或原话已变化，未保留旧建议。')}}
   finally{clearTimeout(timer);if(work.current===c){work.current=null;if(alive.current)working(false)}}
 }
 const refresh=useRef(load);refresh.current=load
 useEffect(() => {
   if (!open) return
   void refresh.current()
   const tick = setInterval(() => {
     if (!yielded.current && !document.hidden) void refresh.current()
   }, 650)
   return () => clearInterval(tick)
 }, [open])
 return <section aria-label="会中实时核对 · 隔离合成" className="text-xs space-y-2 px-4 py-1 border-b border-[var(--line)]">
  <button className={btn} aria-expanded={open} onClick={()=>{if(open)close();else{yielded.current=false;start(true)}}}>{open?'收起实时核对':'本场实时核对 · 内置数字输入'}</button>
  {!open&&<span className="ml-2">请在开始合成输入前展开，核对结果仅短时显示。</span>}
  {open&&<><p>只处理获准的当前输入，不读正式会议、不启动真实麦克风，也不授权会后补算。</p>
    {msg&&<p role="status">{msg}</p>}{item&&<p role="status">{labels[item.state]}</p>}
    {item?.state==='suggested'&&<div><strong>本机建议：{item.display_name}</strong><span> · 原话 {item.reference!.segment_id} 第 {item.reference!.revision} 版</span>
      <button className={btn} disabled={busy} onClick={()=>void load('confirm')}>确认仅本句</button> <button className={btn} disabled={busy} onClick={()=>void load('reject')}>本句不是此人</button> <button className={btn} onClick={close}>暂不处理</button></div>}
    {perm?.state==='off'&&perm.may_enable&&<button className={btn} disabled={busy} onClick={()=>ask('enable')}>本场另行授权实时比对…</button>}
    {perm?.state==='live_match'&&<button className={btn} disabled={busy} onClick={()=>ask('off')}>撤回本场实时比对…</button>}
    {choice&&<div><p>{choice==='enable'?'仅未来 '+liveMinutes+' 分钟、仅本场合成输入；样本还须逐人授权。':'停止本场实时比对，保留原始转写。'}</p>
      <button className={btn} disabled={busy} onClick={()=>void load(choice)}>{choice==='enable'?'确认本场实时用途':'确认撤回实时用途'}</button><button className={btn} onClick={()=>ask(null)}>取消</button></div>}</>}
 </section>
}
