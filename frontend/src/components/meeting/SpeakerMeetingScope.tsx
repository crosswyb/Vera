import { useEffect, useRef, useState } from 'react'
import type {LocalApi} from './LocalMeetingMaterials'
import {speakerToolsButton as btn} from '../settings/SpeakerProfileSettings'
type Row={version:number;scope:'off'|'recorded'|'expired';available:false;may_enable:boolean}
// The parent unmounts on owner, meeting, grant or visibility changes. No model is called by this form.
export function SpeakerMeetingScope({api,meetingId,current,resume,consulted}:{api:LocalApi;meetingId:string;current:()=>boolean;resume?:boolean;consulted?:()=>void}) {
  const [row,setRow]=useState<Row|null>(null),[mode,setMode]=useState<'on'|'off'|null>(null),[busy,setBusy]=useState(false)
  const [proof,setProof]=useState(''),[expires,setExpires]=useState(''),[message,say]=useState('')
  const pending=useRef<AbortController|null>(null),alive=useRef(true),scope=useRef(current);scope.current=current
  useEffect(()=>{alive.current=true;return()=>{alive.current=false;pending.current?.abort()}},[])
  useEffect(()=>{if(resume)void act(false)},[])
  const until=Math.floor(Date.parse(expires)/1000), now=Date.now()/1000
  const can=mode==='off'||mode==='on'&&row?.may_enable===true&&/^local-[A-Za-z0-9_-]{12,64}$/.test(proof)&&until>now&&until<=now+6*3600
  async function act(change:boolean) {
    if(pending.current||!scope.current()||document.hidden||change&&(!row||!can))return
    const c=new AbortController();pending.current=c;setBusy(true);say('');setRow(null);setMode(null)
    const owns=()=>alive.current&&!c.signal.aborted&&scope.current()&&!document.hidden
    const opts={signal:c.signal,isCurrent:owns,fresh:true}, route='/live/v2/meetings/'+encodeURIComponent(meetingId)+'/speaker-attribution/profile-use'
    const t=window.setTimeout(()=>{if(pending.current===c){c.abort();pending.current=null;setBusy(false);say('核对超时，不会自行再次提交。')}},5000)
    try {
      if(change&&row){await api(route,{...opts,method:'POST',body:{enabled:mode==='on',expected_version:row.version,
        ...(mode==='on'?{participant_basis_ref:proof,expires_at:until}:{})}})}
      if(!owns())return
      const v=await api<Row>(route,opts);if(!owns())return
      if(!Number.isSafeInteger(v.version)||v.version<0||!['off','recorded','expired'].includes(v.scope)||v.available!==false||typeof v.may_enable!=='boolean')throw Error('unknown')
      setRow(v)
    }catch{if(owns())say('无法确认本场使用范围，请刷新。')}
    finally {window.clearTimeout(t);if(pending.current===c){pending.current=null;if(alive.current){setBusy(false);setProof('');setExpires('')}}}
  }
  return <section aria-label="本场使用声音档案" className="space-y-2 border-t border-[var(--line)] pt-2">
    <button className={btn} disabled={busy} onClick={()=>{consulted?.();void act(false)}}>核对本场使用档案的授权</button>
    {row&&current()&&<><p>本场比对授权：{{off:'未登记',expired:'已过期',recorded:'已登记'}[row.scope]}。当前不执行声音比对。</p>
      {!mode ? (row.scope==='recorded'?<button className={btn} onClick={()=>setMode('off')}>撤回本场授权…</button>:row.may_enable&&<button className={btn} onClick={()=>setMode('on')}>另行登记本场授权…</button>):<>
        {mode==='on'&&<><p>仅本场，至多六小时；需要覆盖所有可能参加比对者的同意依据。保留样本不等于准许这次使用。</p>
          <label>本场参与者同意依据编号 <input value={proof} autoComplete="off" maxLength={70} onChange={e=>setProof(e.target.value)}/></label>
          <label>本场有效至 <input type="datetime-local" value={expires} onChange={e=>setExpires(e.target.value)}/></label></>}
        <button className={btn} disabled={!can} onClick={()=>void act(true)}>{mode==='on'?'确认登记本场范围':'确认撤回本场范围'}</button>
        <button className={btn} onClick={()=>{setMode(null);setProof('');setExpires('')}}>取消</button></>}
    </>}{message&&<p role="status">{message}</p>}
  </section>
}
