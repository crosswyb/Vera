import {useLayoutEffect,useRef,useState} from 'react'
import type {LocalApi} from '../meeting/LocalMeetingMaterials'
import {audioTime} from '../../lib/format'

const button='mac-btn-secondary !h-auto min-h-[27px] !px-2.5 text-xs'
const accepted={enroll:'仅登记保管',match:'允许指定会中核对',match_archived:'允许指定会议的会后归档核对'}
type Purpose=keyof typeof accepted
type Entry={sample_id:string;sample_version:number;state:string;expires_at:number|null;purposes:Purpose[];source:null|{meeting_id:string;reference:{segment_id:string;revision:number};start_ms:number;end_ms:number}}
type Ident={version:number;display_name:string;alias:string|null;organization:string|null;is_self:boolean}
type Detail={profile_id:string;state:string;identity_version:number;identity:Ident|null;sources:Entry[];sources_partial?:boolean}
type Props={api:LocalApi;id:string;current:()=>boolean;openSource?:(meeting:string,segment:string)=>void;onActiveChange?:(profileId:string,active:boolean)=>void}
const pos=(v:unknown)=>typeof v==='number'&&Number.isSafeInteger(v)&&v>=0
const text=(v:unknown,n=120)=>typeof v==='string'&&v.length<=n
const opt=(v:unknown)=>v===null||v===undefined||text(v)
const sourceStates:Record<string,string>={waiting_vault:'待本机保管',prepared:'待完成',active:'已保管',cleanup_pending:'待清理',removed:'已删除'}
function valid(d:Detail,id:string){
 if(!d||d.profile_id!==id||!pos(d.identity_version)||!['available','paused','forgotten'].includes(d.state)||!Array.isArray(d.sources))return false
 const i=d.identity
 if(i!==null&&(!i||i.version!==d.identity_version||!text(i.display_name)||!i.display_name.trim()||!opt(i.alias)||!opt(i.organization)||typeof i.is_self!=='boolean'))return false
 return d.sources.every(e=>e&&typeof e.sample_id==='string'&&pos(e.sample_version)&&Object.hasOwn(sourceStates,e.state)&&Array.isArray(e.purposes)&&e.purposes.every(x=>Object.hasOwn(accepted,x))&&
   (e.source===null?(!e.purposes.length&&e.expires_at==null):e.source&&typeof e.source.meeting_id==='string'&&e.source.meeting_id.length>0&&e.source.reference&&typeof e.source.reference.segment_id==='string'&&pos(e.source.reference.revision)&&e.source.reference.revision>0&&
     pos(e.source.start_ms)&&pos(e.source.end_ms)&&e.source.end_ms>e.source.start_ms&&(e.expires_at===null||typeof e.expires_at==='number'&&Number.isFinite(e.expires_at))))
}
export function SpeakerProfileDetails(p:Props){
 const [d,setD]=useState<Detail|null>(null),[edit,setEdit]=useState(false),[preview,setPreview]=useState(false),[clear,clearing]=useState(false)
 const [name,setName]=useState(''),[alias,setAlias]=useState(''),[org,setOrg]=useState(''),[self,setSelf]=useState(false)
 const [removing,remove]=useState<{id:string;version:number}|null>(null)
 const [busy,wait]=useState(false),[message,say]=useState('');const req=useRef<AbortController|null>(null),alive=useRef(true)
 const scope=useRef(p.current);scope.current=p.current
 const activeNotify=useRef(p.onActiveChange);activeNotify.current=p.onActiveChange
 const path='/live/v2/speaker-profiles/'+encodeURIComponent(p.id)
 function wipe(){remove(null);setName('');setAlias('');setOrg('');setSelf(false);setEdit(false);setPreview(false);clearing(false)}
 function close(){req.current?.abort();req.current=null;if(alive.current){setD(null);wipe();wait(false);say('')}}
 const isActive=Boolean(d||busy||edit||preview||clear||removing)
 useLayoutEffect(()=>{activeNotify.current?.(p.id,isActive)},[p.id,isActive])
 useLayoutEffect(()=>{return()=>{activeNotify.current?.(p.id,false)}},[p.id])
 useLayoutEffect(()=>{alive.current=true;const hidden=()=>{if(document.hidden)close()};window.addEventListener('blur',close);document.addEventListener('visibilitychange',hidden)
   return()=>{alive.current=false;close();window.removeEventListener('blur',close);document.removeEventListener('visibilitychange',hidden)}},[])
 async function read(save=false,withdraw=false){
   if(req.current||!scope.current()||document.hidden||withdraw&&(!d||!removing||!d.sources.some(x=>x.sample_id===removing.id&&x.sample_version===removing.version))||save&&(!d||!preview||!clear&&(!name.trim()||d.state==='forgotten')))return
   const c=new AbortController();req.current=c;wait(true);say('')
   const owns=()=>alive.current&&!document.hidden&&!c.signal.aborted&&scope.current()
   const t=window.setTimeout(()=>{if(req.current===c){close();say('无法核对本机档案，已隐藏旧内容。')}},1500)
   try{
     const options={fresh:true,signal:c.signal,isCurrent:owns}
     if(withdraw&&removing){
       const receipt=await p.api<{sample_id:string;sample_version:number;state:string}>('/live/v2/speaker-profiles/samples/'+encodeURIComponent(removing.id)+'/remove',{...options,method:'POST',body:{expected_sample_version:removing.version}})
       if(!owns())return
       if(receipt.sample_id!==removing.id||!pos(receipt.sample_version)||!['cleanup_pending','removed'].includes(receipt.state))throw Error()
     }
     const r=save?await p.api<Detail>(path+'/identity',{...options,method:'POST',body:{expected_identity_version:d!.identity_version,confirmed:true,display_name:clear?null:name.trim(),...(clear?{}:{alias:alias.trim()||null,organization:org.trim()||null,is_self:self})}}):
       await p.api<Detail>(path+'/details',options)
     if(!owns())return
     if(!valid(r,p.id))throw Error()
     wipe();setD(r);say(withdraw?'已收到撤回所选样本的回执；待清理与已删除分别显示。':save?'已按本机所有者的选择更新，不改会议原话。':'')
   }catch{if(owns()){setD(null);wipe();say('无法核对身份或来源，可能已失效；不会显示上次内容。')}}
   finally{window.clearTimeout(t);if(req.current===c){req.current=null;if(alive.current)wait(false)}}
 }
 function begin(reset=false){if(!d)return;setName(d.identity?.display_name||'');setAlias(d.identity?.alias||'');setOrg(d.identity?.organization||'');setSelf(d.identity?.is_self||false);setEdit(true);clearing(reset);setPreview(reset)}
 return <div className="space-y-2 text-sm">
 {!d?<button className={button} disabled={busy} onClick={()=>void read()}>核对身份和样本来源</button>:<section aria-label="档案身份与样本来源" className="space-y-2 border-t border-[var(--line)] pt-2">
 <div className="flex justify-between gap-3"><strong>档案身份与来源 · 仅本机</strong><button className={button} onClick={close}>关闭详情</button></div>
 <p>{d.identity?'所有者手工填写：'+d.identity.display_name+(d.identity.alias?'（'+d.identity.alias+'）':'')+(d.identity.organization?' · '+d.identity.organization:'')+(d.identity.is_self?' · 本人':''):'尚未手工登记档案身份。不会从声纹猜姓名。'}</p>
 {!edit?<div className="flex flex-wrap gap-2">
 {d.state!=='forgotten'&&<button className={button} onClick={()=>begin()}>编辑本机档案身份</button>}
 {d.identity&&<button className={button} onClick={()=>begin(true)}>清除手工身份…</button>}</div>:
 <div className="space-y-1">{!preview?<><label>档案显示称呼 <input autoComplete="off" maxLength={40} value={name} onChange={e=>setName(e.target.value)}/></label>
 <label>别称（可不填） <input autoComplete="off" maxLength={40} value={alias} onChange={e=>setAlias(e.target.value)}/></label>
 <label>单位（可不填） <input autoComplete="off" maxLength={60} value={org} onChange={e=>setOrg(e.target.value)}/></label>
 <label><input type="checkbox" checked={self} onChange={e=>setSelf(e.target.checked)}/>这是我自己的档案</label>
 <button className={button} disabled={!name.trim()||busy} onClick={()=>setPreview(true)}>核对手工身份</button></>:
 <><p>{clear?'清除这个档案的手工身份。不删除源会议或人工署名。':'仅保存到此档案：'+name.trim()+(alias.trim()?' · '+alias.trim():'')+(org.trim()?' · '+org.trim():'')+(self?' · 本人':'')+'；不替任何原话改名。'}</p>
 <button className={button} disabled={busy} onClick={()=>void read(true)}>{clear?'确认清除手工身份':'确认保存此档案身份'}</button></>}
 <button className={button} disabled={busy} onClick={wipe}>取消</button></div>}
 <h4 className="font-medium">登记样本</h4>{d.sources_partial&&<p>这里显示前 20 项，不是全部样本。</p>}{!d.sources.length&&<p>此档案没有登记样本。</p>}
 {d.sources.map((r,n)=><div key={r.sample_id} className="border-l border-[var(--line)] pl-2">样本 {n+1} · {sourceStates[r.state]}{r.source?<><p>{audioTime(r.source.start_ms)} 至 {audioTime(r.source.end_ms)} · {r.purposes.map(x=>accepted[x]).join('、')||'没有可用用途'}{r.expires_at?' · 至 '+new Date(r.expires_at*1000).toLocaleString():''}</p>
 {p.openSource&&<button className={button} onClick={()=>{if(scope.current()&&!document.hidden&&r.source)p.openSource?.(r.source.meeting_id,r.source.reference.segment_id)}}>定位到已授权原话</button>}</>:<p>当前无权查看来源，不显示原话或位置。</p>}
 {r.state!=='removed'&&r.state!=='cleanup_pending'&&(removing?.id===r.sample_id?<div>只撤回第 {n+1} 项样本的保管与比对，不删除会议原话或其他样本。
   <button className={button} disabled={busy} onClick={()=>void read(false,true)}>确认撤回这个样本</button>
   <button className={button} disabled={busy} onClick={()=>remove(null)}>保留样本</button></div>:
   <button className={button} disabled={busy} onClick={()=>remove({id:r.sample_id,version:r.sample_version})}>撤回样本 {n+1}…</button>)}</div>)}
 <p className="text-xs text-[var(--muted)]">暂停只停止使用；忘记声音会撤回保管样本。两者都不改会议文字和另外手工确认的署名。</p></section>}
 {message&&<p role="status">{message}</p>}</div>
}
