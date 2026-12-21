import {useEffect,useRef,useState} from 'react'
import type {LocalApi} from './LocalMeetingMaterials'
import {SpeakerViewFence} from './SpeakerViewFence'
type Ref={segment_id:string;revision:number}
type Candidate={display_name:string;reference:Ref;authorization_version:number;attribution_version:number;link_version:number}
type Binding={state:'confirmed_source'|'needs_review';binding_version:number;display_name?:string;reference?:Ref}
type Detail={generation:number;binding:null|Binding;candidates:Candidate[]}
export type AuditSpeakerScope={api:LocalApi;current:()=>boolean;meetingId:string}
const pos=(n:unknown)=>typeof n==='number'&&Number.isSafeInteger(n)&&n>0
const ref=(r:Ref|undefined)=>r&&typeof r.segment_id==='string'&&r.segment_id.length>0&&pos(r.revision)
const text=(n:unknown)=>typeof n==='string'&&n.trim().length>0&&n.length<=100
const btn='mac-btn-secondary !h-auto min-h-[26px] !px-2.5 text-xs'
export function SpeakerAuditBinding({scope,id,generation,onChange}:{scope:AuditSpeakerScope;id:string;generation:number;onChange:()=>void}){
  const [open,setOpen]=useState(false)
  return <section className="text-xs space-y-2" aria-label="核对本卡的本机原话关联"><button type="button" className={btn} aria-expanded={open} onClick={()=>setOpen(!open)}>{open?'收起本机关联':'核对本机原话关联'}</button>
    {open&&scope.current()&&<SpeakerViewFence api={scope.api}><BindingEditor key={JSON.stringify([scope.meetingId,id,generation])} scope={scope} id={id} generation={generation} onChange={onChange}/></SpeakerViewFence>}</section>
}
function BindingEditor({scope,id,generation,onChange}:{scope:AuditSpeakerScope;id:string;generation:number;onChange:()=>void}){
  const [row,show]=useState<Detail|null>(null),[selected,choose]=useState<number|null>(null),[notice,say]=useState(''),[busy,working]=useState(false),[refresh,recheck]=useState(0)
  const now=useRef(scope.current);now.current=scope.current;const alive=useRef(false),active=useRef<AbortController|null>(null)
  const route='/live/v2/meetings/'+encodeURIComponent(scope.meetingId)+'/claim-audit/items/'+encodeURIComponent(id)+'/speaker-binding'
  useEffect(()=>{alive.current=true;show(null);choose(null);say('');const c=new AbortController();active.current=c
    const current=()=>alive.current&&now.current()&&!c.signal.aborted&&!document.hidden
    const timer=setTimeout(()=>{if(current()){c.abort();say('无法核对当前授权，旧关联不可用。')}},1800)
    void scope.api<Detail>(route,{fresh:true,signal:c.signal,isCurrent:current}).then(r=>{
      if(!current())return
      if(!r||r.generation!==generation||r.binding!==null&&(!r.binding||!pos(r.binding.binding_version)||!['confirmed_source','needs_review'].includes(r.binding.state)||r.binding.state==='confirmed_source'&&(!text(r.binding.display_name)||!ref(r.binding.reference)))||
        !Array.isArray(r.candidates)||!r.candidates.every(v=>v&&text(v.display_name)&&ref(v.reference)&&pos(v.authorization_version)&&pos(v.attribution_version)&&pos(v.link_version)))throw Error()
      show(r)
    }).catch(()=>{if(current())say('当前关联不可用。')}).finally(()=>{clearTimeout(timer);if(active.current===c)active.current=null})
    return()=>{alive.current=false;c.abort();active.current?.abort()}
  },[route,generation,scope.api,refresh])
  async function bind(){
    if(!row||selected===null||!row.candidates[selected]||active.current||!now.current()||document.hidden)return
    const x=row.candidates[selected],c=new AbortController();active.current=c;working(true);const current=()=>alive.current&&now.current()&&!document.hidden&&!c.signal.aborted
    const timer=setTimeout(()=>{if(current()){c.abort();show(null);working(false);say('未能核对结果，请重新读取。')}},2500)
    try{const r=await scope.api<{state:string;binding_version:number}>(route,{method:'POST',fresh:true,isCurrent:current,signal:c.signal,
      body:{reference:x.reference,expected_authorization_version:x.authorization_version,expected_attribution_version:x.attribution_version,expected_link_version:x.link_version,expected_generation:generation,expected_binding_version:row.binding?.binding_version??0,confirmed:true}})
      if(!current())return;if(r.state!=='bound_locally'||!pos(r.binding_version))throw Error();show(null);choose(null);onChange();recheck(n=>n+1)
    }catch{if(current()){show(null);choose(null);say('原话、署名或审校版本已变化。请重新核对。')}}finally{clearTimeout(timer);if(active.current===c)active.current=null;if(alive.current)working(false)}
  }
  return <div className="border-l-2 border-[var(--line)] pl-3 space-y-2"><p>仅为这张本机审校卡关联人工确认的原话，不等于本人承诺。有关联的卡不参与导出或外发查证。</p>
    {notice&&<p role="status">{notice} <button className={btn} onClick={()=>recheck(n=>n+1)}>重新读取关联</button></p>}
    {row&&<><p>{row.binding?.state==='confirmed_source'?'当前已核来源：'+row.binding.display_name:row.binding?.state==='needs_review'?'旧关联需要重新核对。':'这张卡尚未关联。'}</p>
      {row.candidates.length>0?<fieldset><legend>选择本卡中已确认的原话</legend>{row.candidates.map((v,i)=><label className="flex gap-2" key={JSON.stringify(v.reference)}><input type="radio" checked={selected===i} onChange={()=>choose(i)}/>{v.display_name} · {v.reference.segment_id} · 第 {v.reference.revision} 版</label>)}</fieldset>:<p>没有符合本卡范围且已确认的原话。</p>}
      <button className={btn} disabled={selected===null||busy} onClick={()=>void bind()}>确认仅关联本卡</button></>}</div>
}
