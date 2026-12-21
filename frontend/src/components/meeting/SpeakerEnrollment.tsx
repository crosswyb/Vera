import { useEffect, useRef, useState } from 'react'
import type { LocalApi } from './LocalMeetingMaterials'
import type { ReviewItem } from './speakerReviewModel'
import { speakerToolsButton as btn } from '../settings/SpeakerProfileSettings'

type Source={item:ReviewItem;text:string}
type Props={api:LocalApi;meetingId:string;grant:number;current:()=>boolean;sources:Source[];matchSelections?:boolean;liveSelections?:boolean;receipt?:(notice:string)=>void}
type Draft={target:string;targetMeeting?:string;liveTarget?:string;proof:string;expires:string;environment:'desk'|'room'|'remote'}
type Profile={display_name?:string|null;source_meeting_count?:number;profile_id:string;state:string;version:number;matching_available:boolean}
const results:Record<string,string>={waiting_vault:'已登记，待本机保管',not_selected:'未选，不保留',unavailable:'无可用授权',needs_review:'依据已变或未满足条件，请重新核对',not_completed:'未完成，请检查原话及同意依据'}
const envLabels:Record<Draft['environment'],string>={desk:'桌前',room:'会议室',remote:'远程'}
const empty=():Draft=>({target:'',proof:'',expires:'',environment:'desk'})
export function SpeakerEnrollment({api,meetingId,grant,current,sources,receipt,matchSelections,liveSelections}:Props) {
  const [open,start]=useState(false),[profiles,setProfiles]=useState<Profile[]>([])
  const [targets,setTargets]=useState<{meeting_id:string;title:string}[]|null>(null)
  const [liveTargets,setLiveTargets]=useState<{meeting_id:string;title:string}[]|null>(null)
  const [rows,setRows]=useState<Record<string,Draft>>({}),[preview,setPreview]=useState(false)
  const [status,setStatus]=useState(''),[busy,setBusy]=useState(false)
  const pending=useRef<AbortController|null>(null),live=useRef(true), scope=useRef(current);scope.current=current
  useEffect(()=>{live.current=true;return()=>{live.current=false;pending.current?.abort()}},[])
  function update(fn:(old:Record<string,Draft>)=>Record<string,Draft>) {setRows(fn);setPreview(false);setStatus('')}
  function change(id:string,patch:Partial<Draft>){update(prev=>({...prev,[id]:{...prev[id],...patch}}))}
  function profileLabel(id:string){
    const n=profiles.findIndex(p=>p.profile_id===id),v=profiles[n];if(!v)return '无可用档案'
    return (typeof v.display_name==='string'&&v.display_name.trim()?v.display_name:'未命名档案')+' · 档案 '+(n+1)+(Number.isSafeInteger(v.source_meeting_count)?' · '+v.source_meeting_count+' 场来源':'')
  }
  const chosen=sources.filter(s=>rows[s.item.segment_id])
  const expiry=(d:Draft)=>Math.floor(Date.parse(d.expires)/1000)
  const can=chosen.length>0&&chosen.length<=12&&chosen.every(s=>{const d=rows[s.item.segment_id],t=expiry(d),now=Date.now()/1000
    const comparing=Boolean(d.liveTarget||d.targetMeeting)
    return (!comparing||d.environment==='room')&&(d.target==='new'||profiles.some(p=>p.profile_id===d.target))&&/^local-[A-Za-z0-9_-]{12,64}$/.test(d.proof)&&t>now&&t<=now+365*86400})
  async function loadTargets(realTime=false){
    const assign=realTime?setLiveTargets:setTargets
    if(!(realTime?liveSelections:matchSelections)||pending.current||!scope.current()||document.hidden)return
    const c=new AbortController();pending.current=c;setBusy(true)
    const valid=()=>live.current&&!c.signal.aborted&&scope.current()&&!document.hidden
    const t=window.setTimeout(()=>{if(pending.current===c){c.abort();pending.current=null;assign([]);setBusy(false);setStatus('无法核对可选会议，仍可只保管。')}},2500)
    try{const r=await api<{targets:{meeting_id:string;title:string}[]}>('/live/v2/meetings/'+encodeURIComponent(meetingId)+(realTime?'/speaker-live-match/targets':'/speaker-match/targets'),{fresh:true,signal:c.signal,isCurrent:valid})
      if(!valid())return
      if(!Array.isArray(r.targets)||!r.targets.every(v=>v&&typeof v.meeting_id==='string'&&/^[A-Za-z0-9._:-]{1,160}$/.test(v.meeting_id)&&v.meeting_id!==meetingId&&typeof v.title==='string'&&v.title.trim()&&v.title.length<=240))throw Error()
      assign(r.targets)
    }catch{if(valid()){assign([]);setStatus('无法核对可选会议，仍可只保管。')}}
    finally{window.clearTimeout(t);if(pending.current===c){pending.current=null;if(live.current)setBusy(false)}}
  }
  async function perform(enroll:boolean) {
    if(pending.current||!scope.current()||document.hidden||enroll&&(!preview||!can))return
    const c=new AbortController();pending.current=c;setBusy(true);setStatus('')
    const owns=()=>live.current&&!c.signal.aborted&&scope.current()&&!document.hidden
    const opt={fresh:true,signal:c.signal,isCurrent:owns}
    const timeout=window.setTimeout(()=>{if(pending.current===c){c.abort();pending.current=null;setBusy(false);setRows({});setPreview(false);setStatus('核对超时，未确认结果；不会自动重试。')}},5500)
    try {
      if(!enroll){
        const r=await api<{voice_matching:string;profiles:Profile[]}>('/live/v2/speaker-profiles',opt)
        if(!owns())return
        if(r.voice_matching!=='not_validated'||!Array.isArray(r.profiles)||!r.profiles.every(p=>/^[a-f0-9]{32}$/.test(p.profile_id)&&p.matching_available===false&&Number.isSafeInteger(p.version)&&p.version>0))throw Error('invalid')
        setProfiles(r.profiles.filter(p=>p.state==='available')); start(true);return
      }
      const entries=chosen.map(({item})=>{const d=rows[item.segment_id];const p=profiles.find(x=>x.profile_id===d.target)
        const use=!!(matchSelections&&d.targetMeeting&&targets?.some(t=>t.meeting_id===d.targetMeeting));const realtime=!!(liveSelections&&d.liveTarget&&liveTargets?.some(t=>t.meeting_id===d.liveTarget));if(d.targetMeeting&&!use||d.liveTarget&&!realtime||use&&realtime)throw Error('scope changed')
        return {selected:true, meeting_id:meetingId,reference:{segment_id:item.segment_id,revision:item.revision},
          expected_authorization_version:grant,expected_attribution_version:item.attribution_version,
          ...(p?{profile_id:p.profile_id}:{}),expected_profile_version:p?.version??0,environment:d.environment,
          consent:{proof_ref:d.proof,purposes:realtime?['enroll','match']:use?['enroll','match_archived']:['enroll'],expires_at:expiry(d),match_meetings:realtime?[d.liveTarget]:use?[d.targetMeeting]:[]}}
      })
      const r=await api<{results:{state:string}[];voice_matching:string}>('/live/v2/speaker-profiles/enroll',{...opt,method:'POST',body:{entries}})
      if(!owns())return
      if(r.voice_matching!=='not_validated'||!Array.isArray(r.results)||r.results.length!==chosen.length||!r.results.every(v=>Object.hasOwn(results,v.state)))throw Error('invalid')
      if(receipt){
        const count=new Map<string,number>()
        for(const item of r.results)count.set(item.state,(count.get(item.state)||0)+1)
        receipt('样本操作回执：'+[...count].map(([k,n])=>n+' 项'+results[k]).join('；')+'。这不是识别结果。')
      }
      setStatus(r.results.map((r,i)=>chosen[i].item.display_name+'：'+results[r.state]).join('；'))
      setRows({});setTargets(null);setPreview(false);start(false)
    }catch{if(owns()){start(false);setRows({});setPreview(false);setStatus('未确认保管结果，请查看本机档案状态。')}}
    finally{window.clearTimeout(timeout);if(pending.current===c){pending.current=null;if(live.current)setBusy(false)}}
  }
  if(!sources.length)return null
  return <section aria-label="逐人保留声音样本" className="space-y-2 border-t border-[var(--line)] pt-2">
    {!open?<button className={btn} disabled={busy} onClick={()=>void perform(false)}>另行登记声音样本…</button>:<>
      <strong>逐人选择来源</strong><p>默认不保留。每批最多 12 项；只申请本机保管，不准许跨会比对。相同称呼不代表同一个人，请逐项核对。</p>
      {sources.map(({item,text})=>{const id=item.segment_id,d=rows[id],label=item.display_name||''
        return <fieldset key={id} disabled={busy} className="space-y-1 rounded border border-[var(--line)] p-2"><label><input type="checkbox"
          aria-label={'保留来源：'+text} checked={!!d} onChange={()=>update(old=>{const copy={...old};if(copy[id])delete copy[id];else copy[id]=empty();return copy})}/> {label} · {text}</label>
          {d&&<div className="flex flex-wrap items-center gap-2">
            <label>保存到 <select value={d.target} onChange={e=>change(id,{target:e.target.value})}><option value="">请选择</option><option value="new">新建独立档案</option>
              {profiles.map(p=><option key={p.profile_id} value={p.profile_id}>{profileLabel(p.profile_id)}</option>)}</select></label>
            <label>本人同意的本地凭据编号 <input value={d.proof} maxLength={70} placeholder="local-…" autoComplete="off" onChange={e=>change(id,{proof:e.target.value})}/></label>
            <label>保管截至 <input type="datetime-local" value={d.expires} onChange={e=>change(id,{expires:e.target.value})}/></label>
            {matchSelections&&<div>{!targets?<button type="button" className={btn} disabled={busy} onClick={()=>void loadTargets()}>查看可另行授权的会议</button>:targets.length>0?
              <label>允许这个样本用于哪场的会后归档核对 <select value={d.targetMeeting||''} onChange={e=>change(id,{targetMeeting:e.target.value||undefined,liveTarget:undefined})}>
                <option value="">不允许比对，只保管</option>{targets.map(t=><option key={t.meeting_id} value={t.meeting_id}>{t.title}</option>)}</select></label>:<p>没有可单独授权的会议。仍可只保管。</p>}
              <p className="text-xs text-[var(--muted)]">仅选中的样本、仅选中的目标会议；目标会议须另行确认具体归档区间；不准许实时比对。</p></div>}
            {liveSelections&&<div>{!liveTargets?<button className={btn} type="button" disabled={busy} onClick={()=>void loadTargets(true)}>查看已开启实时授权的合成会议</button>:liveTargets.length?<label>允许此样本在指定会中实时比对 <select value={d.liveTarget||''} onChange={e=>change(id,{liveTarget:e.target.value||undefined,targetMeeting:undefined})}><option value="">不授权实时比对</option>{liveTargets.map(t=><option value={t.meeting_id} key={t.meeting_id}>{t.title}</option>)}</select></label>:<p>没有已开启实时授权的目标会。先在目标会授权，再回到这里明确选择。</p>}<p>仅所选样本、仅指定会议；不用于会后归档。每次登记只选一种比对用途。</p></div>}
            <label>录音环境 <select value={d.environment} onChange={e=>change(id,{environment:e.target.value as Draft['environment']})}><option value="desk">桌前</option><option value="room">会议室</option><option value="remote">远程</option></select></label>
            {(d.liveTarget||d.targetMeeting)&&d.environment!=='room'&&<p role="status" className="w-full text-[var(--accent)]">合成比对仅支持「会议室」录音环境；请改选「会议室」，或取消比对只保管。</p>}</div>}
        </fieldset>})}
      {preview ? <div className="space-y-1"><strong>请核对以下 {chosen.length} 项的保管与比对范围；不自动识人</strong>
        {chosen.map(({item})=><p key={item.segment_id}>{item.display_name} · {rows[item.segment_id].target==='new'?'新档案':profileLabel(rows[item.segment_id].target)} · {rows[item.segment_id].liveTarget?'另准会中实时：'+(liveTargets?.find(t=>t.meeting_id===rows[item.segment_id].liveTarget)?.title||'需重核'):rows[item.segment_id].targetMeeting?'另准会后归档：'+(targets?.find(x=>x.meeting_id===rows[item.segment_id].targetMeeting)?.title||'需重新核对'):'只保管，不比对'} · 环境：{envLabels[rows[item.segment_id].environment]} · 至 {rows[item.segment_id].expires.replace('T',' ')}</p>)}
        <button className={btn} disabled={!can||busy} onClick={()=>void perform(true)}>{chosen.some(x=>(rows[x.item.segment_id]?.targetMeeting||rows[x.item.segment_id]?.liveTarget))?'确认所选样本及指定会议权限':'确认仅保管所选样本'}</button></div>:
        <button className={btn} disabled={!can||busy} onClick={()=>setPreview(true)}>核对所选保管范围</button>}
      <button className={btn} disabled={busy} onClick={()=>{start(false);setRows({});setPreview(false)}}>取消保管登记</button></>}
    {status&&<p role="status">{status}</p>}
  </section>
}
