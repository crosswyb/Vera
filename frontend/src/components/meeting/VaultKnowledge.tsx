import {postNative} from '../../lib/nativeBridge'
import {memo,useCallback,useEffect,useMemo,useRef,useState,useSyncExternalStore} from 'react'
import {createDraft} from '../../lib/viewDraft'
import {LazyDetails} from '../common/LazyDetails'
import {useVirtualWindow} from '../../hooks/useVirtualWindow'
import {btn,input,message,select,type Vault,type VaultApi} from '../../lib/vaultTypes'

type Decision='accept'|'reject'|'parallel'|'keep'|'restrict'|'replace'
interface Prior {id?:string;meeting_id?:string;title:string;scope:string;body:string;relation?:string;source_title?:string;differences?:{field:string;old:string;new:string}[]}
interface Candidate {id:string;type:string;title:string;body:string;scope:string;reason?:string;state:string;evidence_count:number;eligible:boolean;reason_label?:string;previous?:Prior[];decision_token?:string;mode?:string;steps?:string;condition?:string;exclusion?:string;limitation?:string;source_refs?:{quote?:string;revision?:number;segment_id?:string}[];external_sources?:{url:string;accessed_at:string}[]}
interface Group {id:string;title:string;scope:string;body:string;sources:{meeting_id:string;title:string;count?:number}[]}
interface Batch {items:Candidate[];groups?:Group[];revision:number}
const kinds:Record<string,string>={method:'工作方法',definition:'概念',concept:'概念',principle:'原则',verification:'查证知识'}
const relations:Record<string,string>={same:'相同口径',different_scope:'适用范围不同',conflict:'结论存在冲突'}
const values:Record<Decision,string>={accept:'接受并另建知识页',reject:'不采纳此建议',parallel:'保留双方并列',restrict:'限定适用范围',keep:'保留原结论',replace:'以新版取代选定旧结论'}
const changeLabels:Record<string,string>={scope:'适用范围',body:'结论',reason:'理由',steps:'步骤',condition:'使用前提',exclusion:'不适用情形',limitation:'局限'}
const resolved=new Set(['accepted','rejected','kept','superseded','replaced','restricted','parallel','kept_old','published'])
interface KnowledgeReviewDraft {
  targets: string[]
  action: Decision | ''
  scope: string
}
export function createArtifactNavDraft() {
  return createDraft({ uri: '', agree: false, open: false, busy: false, msg: '' })
}
const EMPTY_REVIEW_DRAFT: KnowledgeReviewDraft = { targets: [], action: '', scope: '' }
function meetingLink(mid:string){return '#meeting/'+encodeURIComponent(mid)+'?view=summary'}

const KnowledgeReview=memo(function KnowledgeReview({draftKey,c,v,busy,decide,getDraft,onDraftChange}:{draftKey:string;c:Candidate;v:Vault;busy:boolean;decide:(c:Candidate,action:Decision,targets:string[],scope?:string)=>void;getDraft:(key:string)=>KnowledgeReviewDraft;onDraftChange:(key:string,next:KnowledgeReviewDraft)=>void}){
  const [draft,setDraft]=useState<KnowledgeReviewDraft>(()=>getDraft(draftKey))
  const draftRef=useRef(draft);draftRef.current=draft
  const commitDraft=(updater:(prev:KnowledgeReviewDraft)=>KnowledgeReviewDraft)=>{
    const next=updater(draftRef.current)
    draftRef.current=next
    setDraft(next)
    onDraftChange(draftKey,next)
  }
  const {targets,action,scope}=draft
  const previous=c.previous??[],conflicts=previous.filter(x=>x.relation!=='same')
  const eligible=c.eligible&&c.evidence_count>0&&(c.type!=='verification'||c.external_sources?.some(s=>!!s.url&&!!s.accessed_at))
  const mayWrite=v.enabled&&!v.paused&&v.outputs.includes('knowledge')&&!busy&&!!eligible
  const affected=previous.filter(p=>p.id&&targets.includes(p.id)),hasSelection=!!affected.length
  const allReviewed=hasSelection&&targets.length===conflicts.length&&conflicts.every(p=>p.id&&targets.includes(p.id))
  const replacePossible=allReviewed&&affected.every(p=>p.relation==='conflict')
  let choices:Decision[]=conflicts.length?['keep','restrict','parallel',...(replacePossible?['replace' as const]:[])]:[]
  choices=choices.filter(a=>a==='keep'||mayWrite)
  return <article className="space-y-2 my-2 rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3 text-[12.5px]"><h5 className="font-semibold text-[13px] text-[var(--text)]"><span>{c.title}</span> · {kinds[c.type]??'知识'}</h5><p className="whitespace-pre-wrap text-[var(--body-ink)]">{c.body}</p>
    <p className="text-[12px] text-[var(--muted)]">本次适用范围：{c.scope||'待确认'}。理由：{c.reason||'会上未说明'} · 原话依据 {c.evidence_count??0} 条。</p>
    {c.reason_label&&<p>{c.reason_label}</p>}{(c.condition||c.exclusion||c.steps||c.limitation)&&<p>{[c.condition&&'前提：'+c.condition,c.steps&&'步骤：'+c.steps,c.exclusion&&'不适用：'+c.exclusion,c.limitation&&'局限：'+c.limitation].filter(Boolean).join('；')}</p>}
    {!!c.source_refs?.length&&<details><summary className="cursor-pointer text-[var(--accent-ink)]">查看本场依据</summary>{c.source_refs.map((r,i)=><blockquote key={i} className="whitespace-pre-wrap mt-1 rounded-lg bg-[var(--panel)] px-2.5 py-1.5">{r.quote}</blockquote>)}</details>}
    {!!c.external_sources?.length&&<details><summary className="cursor-pointer text-[var(--accent-ink)]">查看独立来源和日期</summary>{c.external_sources.map((r,i)=><p key={i} className="break-all mt-1">{r.url} · {r.accessed_at}</p>)}</details>}
    {previous.length>0&&<div className="space-y-1.5"><h6 className="font-medium text-[var(--text)]">逐项对照现有说法</h6>{previous.map((p,i)=><div key={p.id??i} className="rounded-lg border border-[var(--line)] bg-[var(--panel)]/60 p-2.5 space-y-1">
      {p.id&&p.relation!=='same'&&<label className="inline-flex items-center gap-1.5 mr-2"><input type="checkbox" className="mac-checkbox" checked={targets.includes(p.id)} disabled={busy} onChange={e=>commitDraft(prev=>({...prev,targets:e.target.checked?(prev.targets.includes(p.id!)?prev.targets:[...prev.targets,p.id!]):prev.targets.filter(t=>t!==p.id),action:''}))}/> 选定对照 {i+1} </label>}
      <strong>{p.title}</strong> · {relations[p.relation??'']??'差异待核'}<p>原范围：{p.scope||'未记录'}；本次：{c.scope||'待核'}。</p>
      <p className="whitespace-pre-wrap">原结论：{p.body}</p>
      {!!p.differences?.length&&<dl className="my-2 space-y-1">{p.differences.map((d,j)=><div key={d.field+':'+j}><dt className="font-medium">{changeLabels[d.field]??'字段'}有变化</dt><dd className="whitespace-pre-wrap">之前：{d.old||'未记录'}</dd><dd className="whitespace-pre-wrap">本次：{d.new||'未记录'}</dd></div>)}</dl>}{p.meeting_id&&<a className="text-[var(--accent-ink)] hover:underline" href={meetingLink(p.meeting_id)}>查看来源会议{p.source_title?'：'+p.source_title:''}</a>}</div>)}</div>}
    {!resolved.has(c.state)&&c.mode!=='off'&&<>{!eligible&&<p className="text-[12px] text-[var(--muted)]">依据不齐，仅可核对或不采纳，不能发布为独立知识。</p>}
      {conflicts.length>0?<div className="space-y-2"><p className="text-[12px] text-[var(--muted)]">不同口径不自动覆盖。请逐项勾选已经核对过的每个不同口径，再明确如何处理。</p>
        <label className="inline-flex items-center gap-1.5">处理分歧 <select className={select} disabled={!allReviewed||busy||!c.decision_token} value={action} onChange={e=>commitDraft(prev=>({...prev,action:e.target.value as Decision|''}))}><option value="">请选择</option>{choices.map(a=><option key={a} value={a}>{values[a]}</option>)}</select></label>
        {action==='restrict'&&<label className="block">限定后的具体范围 <input className={input} maxLength={160} value={scope} onChange={e=>commitDraft(prev=>({...prev,scope:e.target.value}))}/></label>}
        <button className={btn} disabled={busy||!v.enabled||!v.outputs.includes('knowledge')||!c.decision_token||!allReviewed||!action||(action==='restrict'&&!scope.trim())||(action!=='keep'&&!mayWrite)} onClick={()=>action&&decide(c,action,targets,action==='restrict'?scope.trim():undefined)}>确认所选处理</button>
      </div>:<button className={btn} disabled={!mayWrite} onClick={()=>decide(c,'accept',[])}>{values.accept}</button>}
      {' '}<button className={btn} disabled={busy||!v.enabled||!v.outputs.includes('knowledge')} onClick={()=>decide(c,'reject',[])}>{values.reject}</button></>}
  </article>
})

const VaultKnowledgePendingList = memo(function VaultKnowledgePendingList({
  pending,
  revision,
  v,
  busy,
  decide,
  getDraft,
  onDraftChange,
}: {
  pending: Candidate[]
  revision?: number
  v: Vault
  busy: boolean
  decide: (c: Candidate, action: Decision, targets: string[], scope?: string) => void
  getDraft: (key: string) => KnowledgeReviewDraft
  onDraftChange: (key: string, next: KnowledgeReviewDraft) => void
}) {
  const getItemKey = useCallback(
    (idx: number) => pending[idx].id + ':' + (pending[idx].decision_token ?? revision),
    [pending, revision],
  )
  const virtual = useVirtualWindow({
    count: pending.length,
    estimateSize: 160,
    itemGap: 8,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })
  if (pending.length === 0) return null
  const visible = virtual.isVirtualized
    ? pending.slice(virtual.startIndex, virtual.endIndex)
    : pending
  const rows = visible.map((c) => {
    const key = c.id + ':' + (c.decision_token ?? revision)
    return (
      <div key={key} ref={virtual.isVirtualized ? virtual.getItemRef(key) : undefined}>
        <KnowledgeReview draftKey={key} v={v} c={c} busy={busy} decide={decide} getDraft={getDraft} onDraftChange={onDraftChange} />
      </div>
    )
  })
  if (virtual.isVirtualized) {
    return (
      <div ref={virtual.scrollRef} className="max-h-[320px] overflow-y-auto vera-scroll pr-1">
        <div style={{ paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }}>
          {rows}
        </div>
      </div>
    )
  }
  return <>{rows}</>
})

const VaultKnowledgeGroupsList = memo(function VaultKnowledgeGroupsList({ groups }: { groups: Group[] }) {
  const getItemKey = useCallback((idx: number) => groups[idx].id, [groups])
  const virtual = useVirtualWindow({
    count: groups.length,
    estimateSize: 96,
    itemGap: 8,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })
  const visible = virtual.isVirtualized
    ? groups.slice(virtual.startIndex, virtual.endIndex)
    : groups
  const rows = visible.map((g) => (
    <article key={g.id} ref={virtual.isVirtualized ? virtual.getItemRef(g.id) : undefined} className="my-2">
      <strong>{g.title}</strong> · {g.scope || '范围待核'}
      <p className="whitespace-pre-wrap">{g.body}</p>
      {g.sources?.map((src, i) => (
        <a key={src.meeting_id + ':' + i} className="block underline" href={meetingLink(src.meeting_id)}>
          来源会议：{src.title || '查看此场'}
          {typeof src.count === 'number' ? ' · ' + src.count + ' 条依据' : ''}
        </a>
      ))}
    </article>
  ))
  if (virtual.isVirtualized) {
    return (
      <div ref={virtual.scrollRef} className="max-h-[320px] overflow-y-auto vera-scroll pr-1">
        <div style={{ paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }}>
          {rows}
        </div>
      </div>
    )
  }
  return <>{rows}</>
})

export function VaultKnowledge({api,v,mid}:{api:VaultApi;v:Vault;mid:string}){
  const [data,setData]=useState<Batch|null>(null),[msg,setMsg]=useState(''),[busy,setBusy]=useState(false)
  const seq=useRef(0),lock=useRef(false);useEffect(()=>()=>{++seq.current},[])
  const reviewDraftsRef=useRef<Map<string,KnowledgeReviewDraft>>(new Map())
  const getReviewDraft=useCallback((key:string):KnowledgeReviewDraft=>reviewDraftsRef.current.get(key)??EMPTY_REVIEW_DRAFT,[])
  const setReviewDraft=useCallback((key:string,next:KnowledgeReviewDraft)=>{
    if(!next.targets.length&&!next.action&&!next.scope)reviewDraftsRef.current.delete(key)
    else reviewDraftsRef.current.set(key,next)
  },[])
  const url='/live/v2/meetings/'+encodeURIComponent(mid)+'/vaults/'+encodeURIComponent(v.id)+'/knowledge'
  async function load(c?:Candidate,action?:Decision,target_ids:string[]=[],scope?:string){
    if(lock.current)return;lock.current=true;setBusy(true);setMsg('');const n=++seq.current
    try{
      if(c&&action&&data)await api(url+'/'+encodeURIComponent(c.id),{method:'POST',body:{action,expected_revision:data.revision,...(c.decision_token?{decision_token:c.decision_token}:{}),...(target_ids.length?{target_ids}:{}),...(scope?{scope}:{})}})
      const next=await api<Batch>(url,{fresh:true});if(n===seq.current){
        if(c&&action)reviewDraftsRef.current.delete(c.id+':'+(c.decision_token??data?.revision))
        const validKeys=new Set(next.items.map(item=>item.id+':'+(item.decision_token??next.revision)))
        for(const k of reviewDraftsRef.current.keys()){if(!validKeys.has(k))reviewDraftsRef.current.delete(k)}
        setData(next);if(action)setMsg(action==='reject'?'已记录不采纳；相同证据不重复提示。':'选择已保存，请核对本场同步记录；未改写手写页。')
      }
    }catch(e){if(n===seq.current){setData(null);setMsg(message(e))}}finally{if(n===seq.current){setBusy(false);lock.current=false}}
  }
  const loadRef=useRef(load);loadRef.current=load
  const decide=useCallback((item:Candidate,a:Decision,t:string[],s?:string)=>{void loadRef.current(item,a,t,s)},[])
  const pending=useMemo(()=>data?.items.filter(c=>!resolved.has(c.state)&&c.mode!=='off')??[],[data?.items])
  return <details className="space-y-2 text-[13px] text-[var(--body-ink)]"><summary className="cursor-pointer font-medium text-[var(--body-ink)] hover:text-[var(--text)]">从会议留下可复用的知识</summary><p className="text-[12px] text-[var(--muted)]">原说法与新说法分开。接受建议另建 Vera 页，不覆盖历史或手写页。</p>
    <button className={btn} disabled={busy} onClick={()=>void load()}>读取本场知识候选</button>
    {data&&!pending.length&&<p className="text-[12px] text-[var(--muted)]">没有需要处理的新知识建议。</p>}
    <VaultKnowledgePendingList pending={pending} revision={data?.revision} v={v} busy={busy} decide={decide} getDraft={getReviewDraft} onDraftChange={setReviewDraft}/>
    {!!data?.groups?.length&&<LazyDetails summary={`已留存知识与多场出处 · ${data.groups.length} 组`} summaryClassName="cursor-pointer text-[12.5px] font-medium text-[var(--body-ink)]">{()=><VaultKnowledgeGroupsList groups={data.groups!}/>}</LazyDetails>}
    {msg&&<p role="status" className="text-[12px] text-[var(--muted)]">{msg}</p>}</details>
}

export const ArtifactNavigation = memo(function ArtifactNavigation({api,v,artifact,draftStore}:{
  api: VaultApi
  v: Vault
  artifact: { id?: string; path?: string; blocks?: string[]; rev?: number }
  draftStore?: ReturnType<typeof createArtifactNavDraft>
}) {
  const draft = useMemo(
    () => draftStore ?? createArtifactNavDraft(),
    [draftStore, v.id, v.epoch, artifact.id, artifact.path, artifact.rev],
  )
  const {uri,agree,open,busy,msg}=useSyncExternalStore(draft.subscribe,draft.read)
  if(!artifact.id||!artifact.path)return null
  const call=(block?:string)=>postNative({action:'openObsidianArtifact',vaultId:v.id,fileId:artifact.id,...(block?{blockId:block}:{})})
  async function bind(){
    if(!agree||!uri.trim()||draft.read().busy)return
    draft.update({busy:true,msg:''})
    try{await api('/live/v2/vaults/'+encodeURIComponent(v.id)+'/verified-id',{method:'PUT',body:{expected_epoch:v.epoch,artifact_id:artifact.id,uri:uri.trim(),confirmed_exact_page:true}})
      draft.update({uri:'',agree:false,msg:'此库标识已经核对。'})
      window.dispatchEvent(new Event('vera-vaults-changed'))
    }catch(e){draft.update({msg:message(e)})}finally{draft.update({busy:false})}
  }
  return <div className="space-y-1.5 pt-1"><div className="flex flex-wrap gap-1.5"><button className={btn} onClick={()=>call()}>打开此版本</button>{artifact.blocks?.map(b=><button className={btn} key={b} onClick={()=>call(b)}>定位块 {b}</button>)}</div>
    <details className="space-y-1.5 text-[12.5px]" open={open} onToggle={e=>{if(e.currentTarget.open!==draft.read().open)draft.update({open:e.currentTarget.open})}}>
      <summary className="cursor-pointer text-[var(--accent-ink)] hover:underline" onClick={e=>{e.preventDefault();draft.update({open:!open})}}>核对此页的 Obsidian 库标识</summary>
      {open?<div className="space-y-2 rounded-lg border border-[var(--line)] bg-[var(--panel)]/55 p-2.5">
        <p className="text-[12px] text-[var(--muted)]">在 Obsidian 打开上方列出的文件，复制它的 Obsidian URI。仅库名不能区分同名库，不会据此定位块。</p>
        <label className="inline-flex items-center gap-1.5">此文件的 URI <input className={inputStyle} value={uri} disabled={busy} onChange={e=>draft.update({uri:e.target.value,agree:false})}/></label>
        <label className="flex items-center gap-1.5"><input type="checkbox" className="mac-checkbox" checked={agree} disabled={busy} onChange={e=>draft.update({agree:e.target.checked})}/> 已核对是同一库中的「{artifact.path}」</label>
        <button className={btn} disabled={busy||!agree||!uri.trim()} onClick={()=>void bind()}>核对并绑定库 ID</button>
      </div>:null}
    </details>{msg&&<p role="status" className="text-[12px] text-[var(--muted)]">{msg}</p>}</div>
})
const inputStyle=input
