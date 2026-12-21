import { useLayoutEffect, useRef, useState } from 'react'
import type { LocalApi } from '../meeting/LocalMeetingMaterials'

export const speakerToolsButton='mac-btn-secondary !h-auto min-h-[28px] !px-2.5 py-1 text-xs'
const roots='/live/v2/speaker-profiles'
const states={available:'可管理',paused:'已暂停',forgotten:'已忘记声音'}
const actions={pause:'暂停档案',resume:'恢复档案',forget_voice:'忘记声音'}
type Action=keyof typeof actions
const stages={waiting_vault:'待原生保管',prepared:'准备中',active:'已保管',cleanup_pending:'待清理',removed:'已删除'}
type Item={profile_id:string;version:number;state:keyof typeof states;samples:Record<keyof typeof stages,number>;matching_available:false}
type List={voice_matching:string;profiles:Item[]}
function validList(r:List) {
  return r&&r.voice_matching==='not_validated'&&Array.isArray(r.profiles)&&r.profiles.every(p=>p&&
    /^[a-f0-9]{32}$/.test(p.profile_id)&&Number.isSafeInteger(p.version)&&p.version>0&&Object.hasOwn(states,p.state)&&
    p.matching_available===false&&p.samples&&Object.keys(stages).every(s=>Number.isSafeInteger(p.samples[s as keyof typeof stages])&&p.samples[s as keyof typeof stages]>=0))
}
// Parent unmounts on home capability loss, role change or API auth generation change.
export function SpeakerProfileSettings({api,current}:{api:LocalApi;current:()=>boolean}) {
  const [items,setItems]=useState<Item[]|null>(null), [status,setStatus]=useState(''),[busy,setBusy]=useState(false)
  const [pending,setPending]=useState<{id:string;version:number;action:Action}|null>(null)
  const inFlight=useRef<AbortController|null>(null),active=useRef(true), can=useRef(current);can.current=current
  const generation=useRef(0)
  function clear() {generation.current++;inFlight.current?.abort();inFlight.current=null
    if(active.current){setItems(null);setPending(null);setBusy(false);setStatus('')}}
  useLayoutEffect(()=>{active.current=true
    const hidden=()=>{if(document.hidden)clear()}
    window.addEventListener('blur',clear);document.addEventListener('visibilitychange',hidden)
    return ()=>{active.current=false;clear();window.removeEventListener('blur',clear);document.removeEventListener('visibilitychange',hidden)}
  },[])
  async function refresh(change=false) {
    if(inFlight.current||!can.current()||document.hidden||change&&!pending)return
    const c=new AbortController(), n=generation.current; inFlight.current=c
    const good=()=>active.current&&can.current()&&n===generation.current&&!c.signal.aborted&&!document.hidden
    const options={fresh:true,signal:c.signal,isCurrent:good}
    const target=pending; setItems(null);setPending(null);setBusy(true);setStatus('')
    const timer=window.setTimeout(()=>{if(inFlight.current===c){clear();setStatus('核对超时，未确认操作结果。')}},5500)
    try {
      if(change&&target)await api(roots+'/'+target.id+'/control',{...options,method:'POST',body:{action:target.action,expected_profile_version:target.version}})
      if(!good())return
      const result=await api<List>(roots,options)
      if(!good())return
      if(!validList(result))throw Error('unknown')
      setItems(result.profiles);setStatus(change?'已按本机回执刷新。':'')
    }catch{if(good())setStatus('未能核对档案或版本已变；请刷新，不会自动重试。')}
    finally{window.clearTimeout(timer);if(inFlight.current===c){inFlight.current=null;if(active.current)setBusy(false)}}
  }
  return <section aria-label="发言人记忆管理" className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--raised)] p-4">
    <h2 className="font-semibold">发言人记忆 · 本机</h2>
    <p className="text-sm">本场填写称呼不会建立声音档案。档案保管与本场使用是两次不同的授权；当前未开放声音比对。</p>
    <button className={speakerToolsButton} disabled={busy} onClick={()=>void refresh()}>查看本机档案状态</button>
    {status&&<p role="status" className="text-xs text-[var(--muted)]">{status}</p>}
    {items&&current()&& <div className="space-y-2">{!items.length&&<p>尚无声音档案。</p>}
      {items.map(p=><section key={p.profile_id} className="space-y-2 rounded border border-[var(--line)] p-3">
        <strong>本机档案 {p.profile_id.slice(0,8)} · {states[p.state]}</strong>
        <p className="text-xs">{Object.entries(stages).map(([s,label])=>label+' '+p.samples[s as keyof typeof stages]).join(' · ')}</p>
        <div className="flex flex-wrap gap-2">{p.state!=='forgotten'&&[p.state==='paused'?'resume':'pause','forget_voice'].map(value=>{
          const action=value as Action
          return <button key={action} className={speakerToolsButton} onClick={()=>setPending({id:p.profile_id,version:p.version,action})}>{actions[action]}</button>
        })}</div>
        {pending?.id===p.profile_id && <div className="space-y-1">
          <p className="text-xs">{pending.action==='forget_voice'?'忘记声音不等于删除会议原话；有残留时仍显示待清理。':'只改变这个档案。不授予其他会议使用权限。'}</p>
          <button className={speakerToolsButton} onClick={()=>void refresh(true)}>确认{actions[pending.action]}</button>
          <button className={speakerToolsButton} onClick={()=>setPending(null)}>取消</button></div>}
      </section>)}</div>}
  </section>
}
