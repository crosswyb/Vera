import {useEffect,useRef,useState} from 'react'
import type {LocalApi} from './LocalMeetingMaterials'
import {audioTime} from '../../lib/format'
import type {Ref} from './speakerReviewModel'

type Status={state:'unavailable'|'idle'|'waiting'|'unknown'|'suggested'|'accepted'|'rejected'|'withdrawn';match_version:number;reference?:Ref;task_id?:string;display_name?:string;decision_version?:string}
type Props={api:LocalApi;meetingId:string;reference:Ref;startMs:number;endMs:number;current:()=>boolean;receipt?:(message:string)=>void}
const btn='mac-btn-secondary !h-auto min-h-[28px] !px-2.5 text-xs'
const opaque=/^[a-f0-9]{32}$/,digest=/^[a-f0-9]{64}$/
const labels:Record<Status['state'],string>={withdrawn:'已撤回这句的会后比对授权。',unavailable:'当前没有可用的本机比对授权或样本。',idle:'还没有核对这句。',waiting:'等待本机核对。',unknown:'不能确定此人，保留匿名。',suggested:'待人工确认，仅是本机建议。',accepted:'已人工确认本句，不自动署名其他原话。',rejected:'已标记不是此人，不会把这次建议当作人工确认。'}
function matches(s:Status,r:Ref){
  if(!s||!Object.hasOwn(labels,s.state)||!Number.isSafeInteger(s.match_version)||s.match_version<0)return false
  if(s.reference&&(r.segment_id!==s.reference.segment_id||r.revision!==s.reference.revision))return false
  if(s.state==='unavailable'||s.state==='idle')return s.display_name===undefined
  if(!s.reference)return false
  // Terminal projections intentionally drop the job identity and never carry a name.
  if(['unknown','accepted','rejected','withdrawn'].includes(s.state))
    return s.display_name===undefined&&(s.task_id===undefined||opaque.test(s.task_id))
  if(typeof s.task_id!=='string'||!opaque.test(s.task_id))return false
  return s.state==='suggested'?typeof s.display_name==='string'&&s.display_name.trim().length>0&&s.display_name.length<=80&&digest.test(s.decision_version||''):s.display_name===undefined
}
export function SpeakerMatchCheck({api,meetingId,reference,startMs,endMs,current,receipt}:Props){
  const [open,setOpen]=useState(false),[row,setRow]=useState<Status|null>(null),[busy,working]=useState(false),[msg,say]=useState('')
  const [consent,authorize]=useState(false)
  const request=useRef<AbortController|null>(null),alive=useRef(true),scope=useRef(current);scope.current=current
  const path='/live/v2/meetings/'+encodeURIComponent(meetingId)+'/speaker-match/'
  function close(){request.current?.abort();request.current=null;if(alive.current){setOpen(false);authorize(false);setRow(null);working(false);say('')}}
  useEffect(()=>{alive.current=true;const hide=()=>{if(document.hidden)close()};window.addEventListener('blur',close);document.addEventListener('visibilitychange',hide)
    return()=>{alive.current=false;close();window.removeEventListener('blur',close);document.removeEventListener('visibilitychange',hide)}},[])
  async function check(action?:'request'|'confirm'|'reject'|'withdraw'){
    if(request.current||!scope.current()||document.hidden)return
    if(action==='request'&&(!consent||!Number.isFinite(startMs)||!Number.isFinite(endMs)||startMs<0||endMs<=startMs||row?.state!=='idle')||action==='withdraw'&&(!row?.task_id||!['suggested','waiting'].includes(row.state))||(action==='confirm'||action==='reject')&&row?.state!=='suggested')return
    const c=new AbortController();request.current=c;setOpen(true);if(action)working(true);say('')
    const valid=()=>alive.current&&!c.signal.aborted&&scope.current()&&!document.hidden
    // A displayed candidate cannot remain while public status is unreachable.
    const timer=window.setTimeout(()=>{if(request.current===c){c.abort();request.current=null;setRow(null);working(false);say('无法核对当前授权，已隐藏建议。')}},action?3000:650)
    const opts={fresh:true,signal:c.signal,isCurrent:valid}
    try{
      if(action){setRow(null);authorize(false)
        const out=await api<{state:string;task_id?:string}>(path+(action==='request'?'request':action==='withdraw'?'withdraw':'decide'),{...opts,method:'POST',body:action==='request'?
          {reference,expected_match_version:row!.match_version,confirm_archived_compare:true}:action==='withdraw'?{task_id:row!.task_id}:{task_id:row!.task_id,decision_version:row!.decision_version,action}})
        if(!valid())return
        if(out.state!==(action==='request'?'waiting':action==='withdraw'?'withdrawn':action==='confirm'?'accepted':'rejected')||action==='request'&&!opaque.test(out.task_id||''))throw Error()
        if(action!=='request')receipt?.(labels[action==='confirm'?'accepted':action==='reject'?'rejected':'withdrawn'])
      }
      const result=await api<Status>(path+'status?'+new URLSearchParams({segment_id:reference.segment_id,revision:String(reference.revision)}),opts)
      if(valid()){if(!matches(result,reference))throw Error();setRow(result)}
    }catch{if(valid()){setRow(null);say('无法核对当前授权或原话版本，已隐藏建议。不会自动提交。')}}
    finally{window.clearTimeout(timer);if(request.current===c){request.current=null;if(alive.current)working(false)}}
  }
  useEffect(()=>{if(!open||!row||!['suggested','waiting'].includes(row.state))return
    const t=window.setInterval(()=>{void check()},650);return()=>window.clearInterval(t)
  },[open,row?.state,reference.segment_id,reference.revision])
  return <div className="w-full rounded border border-[var(--line)] p-2">
    {!open?<button className={btn} onClick={()=>void check()}>试比对归档选段（合成验收）</button>:<section aria-label="单句声音核对" className="space-y-2">
      <strong>会后归档试比对 · 仅本机选段</strong>
      {row&&<p role="status">{labels[row.state]}{row.state==='suggested'&&<strong> 建议：{row.display_name}</strong>}</p>}
      {msg&&<p role="status">{msg}</p>}
      <div className="flex flex-wrap gap-2">
        {row?.state==='idle'&&(consent?<div><p>仅授权在本机，将归档中 {audioTime(startMs)} 至 {audioTime(endMs)} 这段与已为本场另行授权的样本核对一次。会中的授权不能代替本次同意。</p>
          <button className={btn} disabled={busy} onClick={()=>void check('request')}>同意，仅比对这个归档区间</button>
          <button className={btn} onClick={()=>authorize(false)}>取消</button></div>:
          <button className={btn} disabled={busy||!Number.isFinite(startMs)||!Number.isFinite(endMs)||startMs<0||endMs<=startMs} onClick={()=>authorize(true)}>使用已授权样本核对这句</button>)}
        {row?.task_id&&(row.state==='waiting'||row.state==='suggested')&&<button className={btn} disabled={busy} onClick={()=>void check('withdraw')}>撤回这句的会后比对授权</button>}
        {row?.state==='suggested'&&<><button className={btn} disabled={busy} onClick={()=>void check('confirm')}>确认本句是此人</button>
          <button className={btn} disabled={busy} onClick={()=>void check('reject')}>不是此人</button></>}
        {!row&&<button className={btn} disabled={busy} onClick={()=>void check()}>重新核对状态</button>}
        <button className={btn} onClick={close}>{row?.state==='suggested'?'暂不处理':'收起声音核对'}</button></div>
      <p className="text-xs text-[var(--muted)]">不会把建议写进匿名转写或默认导出。“暂不处理”只收起，不代表拒绝。</p>
    </section>}
  </div>
}
