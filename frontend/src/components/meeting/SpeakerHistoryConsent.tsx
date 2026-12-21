import { useEffect, useRef, useState } from 'react'
import type {LocalApi} from './LocalMeetingMaterials'
import type {Ref} from './speakerReviewModel'
import {speakerToolsButton as btn} from '../settings/SpeakerProfileSettings'

type Row={person_id:string;version:number;scope:'off'|'allowed'|'expired'|'stale';expires_at:number}
type Props={api:LocalApi;path:string;person:string;source:Ref;authorization:number;attribution:number;link:number;current:()=>boolean;resume?:boolean;inspected?:()=>void}
export function SpeakerHistoryConsent(p:Props) {
  const [state,setState]=useState<Row|null>(null),[confirm,setConfirm]=useState<'on'|'off'|null>(null)
  const [expires,setExpires]=useState(''),[text,say]=useState(''),[busy,setBusy]=useState(false)
  const pending=useRef<AbortController|null>(null),alive=useRef(true),scope=useRef(p.current);scope.current=p.current
  useEffect(()=>{alive.current=true;return()=>{alive.current=false;pending.current?.abort()}},[])
  useEffect(()=>{if(p.resume)void read(false)},[])
  const until=Math.floor(Date.parse(expires)/1000), now=Date.now()/1000
  async function read(write=false){
    if(!scope.current()||pending.current||document.hidden||write&&(!state||!confirm||confirm==='on'&&!(until>now&&until<=now+90*86400)))return
    const c=new AbortController();pending.current=c
    const valid=()=>alive.current&&!c.signal.aborted&&!document.hidden&&scope.current()
    const opt={signal:c.signal,isCurrent:valid,fresh:true}
    const url=p.path+'history-permission'
    setState(null);setConfirm(null);setBusy(true);setExpires('');say('')
    const t=window.setTimeout(()=>{if(pending.current===c){c.abort();pending.current=null;setBusy(false);say('未能核对历史授权。')}},5000)
    try{
      if(write&&state) await p.api(url,{...opt,method:'POST',body:{person_id:p.person,expected_version:state.version,
        enabled:confirm==='on',confirmed:true,expires_at:confirm==='on'?until:0,refs:confirm==='on'?
          [{...p.source,expected_authorization_version:p.authorization,expected_attribution_version:p.attribution,expected_link_version:p.link}]:[]}})
      if(!valid())return
      const r=await p.api<Row>(url+'?person_id='+encodeURIComponent(p.person),opt)
      if(!valid())return
      if(r.person_id!==p.person||!Number.isSafeInteger(r.version)||r.version<0||!['off','allowed','expired','stale'].includes(r.scope)||
        typeof r.expires_at!=='number'||r.scope==='allowed'&&r.expires_at<=Date.now()/1000)throw Error('unknown')
      setState(r)
    }catch{if(valid())say('当前无法核对历史授权，不会自动重试。')}
    finally{window.clearTimeout(t);if(pending.current===c){pending.current=null;if(alive.current)setBusy(false)}}
  }
  return <div className="space-y-1 border-t border-[var(--line)] pt-1.5">
    <button className={btn} disabled={busy} onClick={()=>{p.inspected?.();void read()}}>核对本场人物的历史使用授权</button>
    {state&&p.current()&&<><p>本机历史查证：{{off:'未登记',allowed:'已授权',expired:'已过期',stale:'原话或授权已变'}[state.scope]}。
      {state.scope==='allowed'&&' 有效至 '+new Date(state.expires_at*1000).toLocaleString()+'。'}</p>
      {!confirm?<button className={btn} onClick={()=>setConfirm(state.scope==='allowed'?'off':'on')}>{state.scope==='allowed'?'撤回此人本场全部历史授权…':'仅将本段用于本机历史查证…'}</button>:
      <><p>{confirm==='on'?'仅选择本段已确认的原话及当前人物，不授权全场、不发给模型。':'撤销此人来自本场的全部历史查证许可，不删除原话。'}</p>
        {confirm==='on'&&<label>本机历史查证有效至 <input type="datetime-local" value={expires} onChange={e=>setExpires(e.target.value)}/></label>}
        <button className={btn} disabled={confirm==='on'&&!(until>now&&until<=now+90*86400)} onClick={()=>void read(true)}>
          {confirm==='on'?'确认只授权这一段':'确认撤回此人本场历史授权'}</button>
        <button className={btn} onClick={()=>{setConfirm(null);setExpires('')}}>取消</button></>}</>}
    {text&&<p role="status">{text}</p>}
  </div>
}
