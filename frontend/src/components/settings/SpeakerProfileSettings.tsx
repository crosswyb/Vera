import {SpeakerEpoch} from '../meeting/SpeakerViewFence'
import {SpeakerProfileDetails} from './SpeakerProfileDetails'
import { useCallback, useContext, useLayoutEffect, useRef, useState } from 'react'
import type { LocalApi } from '../meeting/LocalMeetingMaterials'
import { formatTime } from '../../lib/format'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import { findScrollableAncestor } from '../../lib/scrollAncestor'

export const speakerToolsButton='mac-btn-secondary !h-auto min-h-[28px] !px-2.5 py-1 text-xs'
const PROFILE_VIRTUAL_THRESHOLD = 40
const STAGE_ENTRIES = [
  ['waiting_vault', '待原生保管'],
  ['prepared', '准备中'],
  ['active', '已保管'],
  ['cleanup_pending', '待清理'],
  ['removed', '已删除'],
] as const
const roots='/live/v2/speaker-profiles'
const states={available:'可管理',paused:'已暂停',forgotten:'已忘记声音'}
const actions={pause:'暂停档案',resume:'恢复档案',forget_voice:'忘记声音'}
type Action=keyof typeof actions
const stages={waiting_vault:'待原生保管',prepared:'准备中',active:'已保管',cleanup_pending:'待清理',removed:'已删除'}
type Item={display_name?:string|null;identity_version?:number;current_valid_sample_count?:number;source_meeting_count?:number;next_expiry?:number|null;profile_id:string;version:number;state:keyof typeof states;samples:Record<keyof typeof stages,number>;matching_available:false}
type List={voice_matching:string;profiles:Item[]}
function validList(r:List) {
  return r&&r.voice_matching==='not_validated'&&Array.isArray(r.profiles)&&r.profiles.every(p=>p&&
    /^[a-f0-9]{32}$/.test(p.profile_id)&&Number.isSafeInteger(p.version)&&p.version>0&&Object.hasOwn(states,p.state)&&
    p.matching_available===false&&p.samples&&Object.keys(stages).every(s=>Number.isSafeInteger(p.samples[s as keyof typeof stages])&&p.samples[s as keyof typeof stages]>=0))
}
// Parent unmounts on home capability loss, role change or API auth generation change.
type SettingsProps={api:LocalApi;current:()=>boolean;openSource?:(mid:string,sid:string)=>void}
export function SpeakerSettingsSession(p:SettingsProps){
  const epoch=useContext(SpeakerEpoch),inspected=useRef(false)
  return <SpeakerProfileSettings {...p} resume={inspected.current} onInspect={()=>{inspected.current=true}} key={epoch}/>
}
export function SpeakerProfileSettings({api,current,openSource,resume,onInspect}:SettingsProps&{resume?:boolean;onInspect?:()=>void}) {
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
  useLayoutEffect(()=>{if(resume)void refresh()},[])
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
  const listRef = useRef<HTMLDivElement | null>(null)
  const itemList = items ?? []
  const getProfileKey = useCallback((idx: number) => itemList[idx]?.profile_id ?? String(idx), [itemList])
  const virtual = useVirtualWindow({
    count: items && current() ? items.length : 0,
    estimateSize: 132,
    itemGap: 8,
    listRef,
    overscan: 8,
    threshold: PROFILE_VIRTUAL_THRESHOLD,
    resetScroll: false,
    measureVariable: true,
    getItemKey: getProfileKey,
  })
  const bindScroll = virtual.scrollRef
  useLayoutEffect(() => {
    if (!virtual.isVirtualized) return
    const target = findScrollableAncestor(listRef.current)
    if (target) bindScroll(target)
  }, [virtual.isVirtualized, bindScroll])

  return <section aria-label="发言人记忆管理" data-glass-skip="" className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--raised)] p-4">
    <h2 className="font-semibold">发言人记忆 · 本机</h2>
    <p className="text-sm">本场填写称呼不会建立声音档案。档案保管与本场使用是两次不同的授权；普通应用未开放声音比对。</p>
    <button className={speakerToolsButton} disabled={busy} onClick={()=>{onInspect?.();void refresh()}}>查看本机档案状态</button>
    {status&&<p role="status" className="text-xs text-[var(--muted)]">{status}</p>}
    {items&&current()&& <div ref={listRef} className="flex flex-col">{!items.length&&<p>尚无声音档案。</p>}
      {virtual.paddingTop > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingTop }} />}
      {(virtual.isVirtualized ? items.slice(virtual.startIndex, virtual.endIndex) : items).map((p,offset)=>{
        const i = virtual.isVirtualized ? virtual.startIndex + offset : offset
        return <section
          key={p.profile_id}
          ref={virtual.isVirtualized ? virtual.getItemRef(p.profile_id) : undefined}
          className={`${i < items.length - 1 ? 'mb-2 ' : ''}space-y-2 rounded border border-[var(--line)] p-3`}
        >
        <strong>{typeof p.display_name==='string'&&p.display_name.trim()?p.display_name:'未命名档案'} · 档案 {i+1} · {states[p.state]}</strong>
        <p className="text-xs">{STAGE_ENTRIES.map(([s,label])=>label+' '+p.samples[s]).join(' · ')}</p>
        {Number.isSafeInteger(p.identity_version)&&p.identity_version!>=0&&<>
          <p className="text-xs">{Number.isSafeInteger(p.current_valid_sample_count)?'当前有效样本 '+p.current_valid_sample_count+' · ':''}{Number.isSafeInteger(p.source_meeting_count)?'可核对来源会议 '+p.source_meeting_count+' 场':''}{p.next_expiry&&Number.isFinite(p.next_expiry)?' · 最近到期 '+formatTime(p.next_expiry, true):''}</p>
          <SpeakerProfileDetails key={JSON.stringify([p.profile_id,p.identity_version,p.version])} api={api} id={p.profile_id} current={current} openSource={openSource}/></>}
        <div className="flex flex-wrap gap-2">{p.state!=='forgotten'&&[p.state==='paused'?'resume':'pause','forget_voice'].map(value=>{
          const action=value as Action
          return <button key={action} className={speakerToolsButton} onClick={()=>setPending({id:p.profile_id,version:p.version,action})}>{actions[action]}</button>
        })}</div>
        {pending?.id===p.profile_id && <div className="space-y-1">
          <p className="text-xs">{pending.action==='forget_voice'?'忘记声音不等于删除会议原话；有残留时仍显示待清理。':'只改变这个档案。不授予其他会议使用权限。'}</p>
          <button className={speakerToolsButton} onClick={()=>void refresh(true)}>确认{actions[pending.action]}</button>
          <button className={speakerToolsButton} onClick={()=>setPending(null)}>取消</button></div>}
      </section>})}
      {virtual.paddingBottom > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />}
    </div>}
  </section>
}
