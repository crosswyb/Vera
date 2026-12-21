import {useEffect,useRef,useState} from 'react'
import type {LocalApi} from './LocalMeetingMaterials'
type Props={api:LocalApi;meetingId?:string;current:()=>boolean}
type Status={state:string;version?:number|null;authorization?:string;reason?:string;pending_readings?:number;pending_samples?:number;samples?:{state:string}[];profiles?:unknown[]}
const count=(v:unknown)=>typeof v==='number'&&Number.isSafeInteger(v)&&v>=0
const btn='mac-btn-secondary !h-auto min-h-[26px] !px-2.5 text-xs'
export function SpeakerCleanup({api,meetingId,current}:Props){
  const [row,show]=useState<Status|null>(null),[msg,say]=useState(''),[open,setOpen]=useState(false),[confirm,ask]=useState(false),[busy,working]=useState(false)
  const gate=useRef(current);gate.current=current;const alive=useRef(false),request=useRef<AbortController|null>(null)
  const path=meetingId?'/live/v2/meetings/'+encodeURIComponent(meetingId)+'/speaker-cleanup':'/live/v2/speaker-cleanup'
  function close(){request.current?.abort();request.current=null;show(null);say('');setOpen(false);ask(false);working(false)}
  useEffect(()=>{alive.current=true;const hidden=()=>{if(document.hidden)close()}
    window.addEventListener('blur',close);document.addEventListener('visibilitychange',hidden)
    return()=>{alive.current=false;request.current?.abort();window.removeEventListener('blur',close);document.removeEventListener('visibilitychange',hidden)}},[path])
  async function inspect(write=false){
    if(request.current||!gate.current()||document.hidden||write&&(!confirm||!row))return
    const c=new AbortController();request.current=c;const valid=()=>alive.current&&gate.current()&&!document.hidden&&!c.signal.aborted
    setOpen(true);working(true);ask(false);say('');const prior=row;show(null)
    const timer=setTimeout(()=>{if(request.current===c){c.abort();request.current=null;working(false);say('未能核对清理结果。')}},4500)
    try{
      let receipt=''
      if(write){
        if(meetingId&&(prior?.state!=='can_revoke'||!count(prior.version)))throw Error()
        if(!meetingId&&prior?.state!=='cleanup_pending')throw Error()
        const out=await api<Status>(path+(meetingId?'/revoke':'/retry'),{method:'POST',fresh:true,signal:c.signal,isCurrent:valid,body:meetingId?{expected_version:prior!.version}:{}})
        if(!valid())return
        if(meetingId){if(out.authorization!=='off'||!['settled','cleanup_pending'].includes(out.state))throw Error()
          receipt=out.state==='settled'?'本场授权已撤回，目前没有受管清理待办。':'本场授权已撤回；仍有受管文件或样本待清理。'}
        else{if(!['available_for_revocation','cleanup_pending','settled'].includes(out.state))throw Error()
          receipt=out.state==='cleanup_pending'?'已尝试清理，仍有待办。':'本机重试已结束。'}
        say(receipt)
      }
      const r=await api<Status>(path,{fresh:true,signal:c.signal,isCurrent:valid})
      if(!valid())return
      if(!r||(r.reason==='checkpoint_unavailable'?r.state!=='cleanup_pending':meetingId?
        !['can_revoke','off'].includes(r.state)||!(count(r.version)||r.state==='off'&&r.version===null):
        !['available_for_revocation','cleanup_pending'].includes(r.state)||!Array.isArray(r.samples)||!Array.isArray(r.profiles)||!count(r.pending_readings)))throw Error()
      // Never retain opaque sample or profile identifiers in display state.
      show({state:r.state,version:r.version,reason:r.reason,pending_readings:r.pending_readings,
        pending_samples:r.samples?.filter(x=>x.state==='cleanup_pending').length})
    }catch{if(valid())say(prev=>prev?prev+' 暂不能重新读取状态。':'当前状态不可核对。不代表文件已删除。')}
    finally{clearTimeout(timer);if(request.current===c){request.current=null;if(alive.current)working(false)}}
  }
  return <section aria-label={meetingId?'撤回本场受管发言人资料':'本机发言人资料清理'} className="space-y-2 rounded-lg border border-[var(--line)] p-2.5 text-xs">
    <button className={btn} onClick={()=>open?close():void inspect()} aria-expanded={open}>{open?'收起清理状态':meetingId?'查看本场发言人授权与撤回':'查看本机发言人资料清理状态'}</button>
    {open&&<><p>这里仅能撤回或清理已有资料，不会开启声音识别，也不会抹去你另存的副本。</p>{msg&&<p role="status">{msg}</p>}
      {row?.reason==='checkpoint_unavailable'?<p>本机清理记录尚不能核实；不要据此认定资料已经移除。</p>:row&&<p>{meetingId?(row.state==='off'?'本场既有授权已关闭。':'本场有可以撤回的既有授权。'):
        row.state==='cleanup_pending'?'仍有待清理的受管资料：'+(row.pending_readings??0)+' 份阅读稿、'+(row.pending_samples??0)+' 份样本。':'目前没有已确认的物理清理待办。'}</p>}
      {!busy&&((meetingId&&row?.state==='can_revoke')||(!meetingId&&row?.state==='cleanup_pending'&&!row?.reason))&&(confirm?<div><p>{meetingId?'仅撤回本场发言人授权；文件清理可能稍后完成。':'在这台设备重试所有已有清理待办，不会撤回其他有效授权。'}</p>
        <button className={btn} onClick={()=>void inspect(true)}>{meetingId?'确认撤回本场既有授权':'确认重试本机待办'}</button> <button className={btn} onClick={()=>ask(false)}>取消</button></div>:
        <button className={btn} onClick={()=>ask(true)}>{meetingId?'撤回本场授权…':'重试本机待办…'}</button>)}
      <button className={btn} disabled={busy} onClick={()=>void inspect()}>重新核对清理状态</button></>}</section>
}
