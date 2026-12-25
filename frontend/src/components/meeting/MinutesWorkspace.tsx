import {MinutesBudget} from './MinutesBudget'
import {MinuteLocalAttachment} from './MinuteLocalAttachment'
import {LocalVaultLookup} from './LocalVaultLookup'
import { useEffect, useRef, useState } from 'react'
import { ApiError } from '../../lib/api'
import type { LocalApi } from './LocalMeetingMaterials'
import { VaultMeetingTools } from './VaultMeetingTools'

const sections = {focus:'全场重点',overview:'概述',discussion:'讨论',positions:'各方观点',needs:'需求',decisions:'决定',actions:'全部工作',questions:'未决',verification:'查证',materials:'资料',sources:'原话',definition:'定义',principle:'原则与限制',method:'方法与步骤'} as const
type Section = keyof typeof sections
const filters = {all:'全部',mine:'与我相关',initiated:'我发起',team:'团队',pending_review:'待确认',history:'历史'}
const roleNames: Record<string,string> = {assigned:'被指派',accepted:'认领',lead:'牵头',assist:'协助',speaker:'发言人',assigner:'指派人',recipient:'接收方',team:'团队'}
const labels: Record<string,string> = {...roleNames,question:'问题',limitation:'适用限制',evidence:'核验依据',quantity:'数量',polarity:'肯定或否定',condition:'前提',scope:'范围',reason:'理由',rationale:'理由',exclusion:'排除',due:'期限',dueRaw:'原始期限',deliverable:'交付物',sequence:'执行顺序',subject:'主体',prior:'原要求',response:'回应',initiated:'发起人',correction:'纠正',order:'顺序',evidence_date:'证据日期',limits:'局限',discussion:'讨论',definition:'定义',principle:'原则',method:'方法',decision:'决定',action:'工作',need:'需求',position:'观点',verification:'查证',material:'资料',count:'独立出现次数',status:'状态',support:'支持',counter:'反证',revision:'修正',qualified:'限定',changes:'修正',repeat:'再次强调',reported:'转述',direct:'直接陈述',contradicts:'反证',qualification:'限定',quote:'原话',previous:'原条件',current:'现行要求'}
const states: Record<string,string> = {ready:'已就绪',complete:'已完成',completed:'已完成',visible:'可查看',budget_paused:'预算已暂停',cost_paused:'预算已暂停',paused_budget:'预算已暂停',local_only:'仅有本机资料',stated:'已陈述',conditional:'附条件',superseded:'已被修订',disputed:'有分歧',outcome_unknown:'送达未确认',processing:'处理中',done:'已完成',pending:'待处理',idle:'待生成',none:'未生成',missing:'未生成',disabled:'未启用',queued:'已排队',running:'整理中',building:'整理中',failed:'整理未完成',partial:'部分完成',unknown:'结果待核',waiting_response:'送达未确认',decided:'已决定',assigned:'已指派',accepted:'已认领',cancelled:'已撤销',canceled:'已撤销',proposed:'提议待定',needs_review:'待核',open:'未决',active:'当前有效',confirmed:'已确认',historical:'历史状态',draft:'草稿',stale:'原文已变更'}
export interface MinuteSource {segment_id:string;revision?:number;quote?:string;start_ms?:number;relation?:string;confirmed_speaker?:string;disputed?:boolean}
export interface MinuteItem {requires_rebind?:boolean;ancestor_options?:{id:string;text:string;scope?:string;deliverable?:string}[];local_material_only?:boolean;document_locator?:{doc_id:string;chunk_id:string};display_text?:string;id:string;kind:string;text:string;status?:string;mentions?:number;mention_sources?:MinuteSource[];related?:string;replaces?:string;possible_predecessors?:string[];verified_sources?:{title?:string;url:string;retrieved_at:string}[];field_sources?:Record<string,MinuteSource[]>;variants?:Record<string,{value:string;source_refs:MinuteSource[]}[]>;variant_decisions?:Record<string,unknown>;revisions?:{id:string;field:string}[];source_refs?:MinuteSource[];fields?:Record<string, unknown>;roles?:Record<string,unknown>}
interface Page {basis_stale?:boolean;generation_issue?:{code?:'minutes_incomplete_slice'|'minutes_cost_paused';message?:string;phase?:string;first_span?:number;last_span?:number};read_only?:boolean;transcript_gaps?:boolean;file_state?:string;enabled:boolean;complete?:boolean;revision:number;run?:string;total:number;items:MinuteItem[];next_cursor?:string|null;state?:string;coverage?:Record<string,unknown>}
interface Note {id:string;text:string;revision:number;offset_ms?:number|null}
const cn = 'rounded-md border border-[var(--line)] px-2.5 py-1.5 text-[13px] disabled:opacity-50 hover:border-[var(--accent)]'
const inp = 'min-w-0 rounded-md border border-[var(--line)] bg-[var(--surface)] px-2 py-1.5 text-[13px]'
function errorMessage(e: unknown){return e instanceof Error ? e.message : '此操作未完成，请刷新后重试。'}
function time(ms:number){const sec=Math.floor(ms/1000);return [Math.floor(sec/3600),Math.floor(sec/60)%60,sec%60].map(n=>String(n).padStart(2,'0')).join(':')}
function readable(value:unknown):string {
  if(typeof value==='number'||typeof value==='boolean') return String(value)
  if(typeof value==='string') return states[value] ?? value
  if(Array.isArray(value)) return value.map(readable).filter(Boolean).join('、')
  return ''
}

export function MinutesWorkspace({api,meetingId,onLocate,native,forceReadOnly=false}:{forceReadOnly?:boolean;api:LocalApi;meetingId:string;onLocate:(id:string,revision?:number)=>void;native:boolean}){
  const base='/live/v2/meetings/'+encodeURIComponent(meetingId)
  const [section,setSection]=useState<Section>('focus')
  const [filter,setFilter]=useState('all'), [role,setRole]=useState('')
  const [reload,setReload]=useState(0), [page,setPage]=useState<Page|null>(null)
  const [error,setError]=useState(''), [busy,setBusy]=useState(false), [expanded,setExpanded]=useState(false)
  const [extra,setExtra]=useState<'brief'|'notes'|'vault'|null>(null)
  const seq=useRef(0), active=useRef(false), lastPath=useRef(''), dispatch=useRef(false)
  const [checking,setChecking]=useState(false)
  useEffect(()=>{active.current=true;return()=>{active.current=false;++seq.current}},[])
  const query=new URLSearchParams({section})
  if(section==='actions'){query.set('filter',filter); if(role)query.set('role',role)}
  const path=base+'/minutes?'+query.toString()
  useEffect(()=>{
    const id=++seq.current
    const ctrl=new AbortController()
    setError('');if(lastPath.current!==path){setPage(null);setExpanded(false)}lastPath.current=path;setBusy(false)
    api<Page>(path,{fresh:true,signal:ctrl.signal}).then(data=>{
      if(id===seq.current && !ctrl.signal.aborted){setPage(data);setChecking(false)}
    }).catch(e=>{if(!ctrl.signal.aborted && id===seq.current){setPage(null);setError(errorMessage(e))}})
    return()=>{ctrl.abort();++seq.current}
  },[api,path,reload])
  const pageEnabled=page?.enabled
  const pageReadOnly=page?.read_only
  const pageState=page?.state??''
  // A pending run is visible progress, not an empty or successful summary.
  useEffect(()=>{
    if(forceReadOnly || pageReadOnly || !pageEnabled || !['queued','running','building','pending'].includes(pageState))return
    const timer=setTimeout(()=>setReload(x=>x+1),3000)
    return()=>clearTimeout(timer)
  },[pageEnabled,pageReadOnly,pageState,forceReadOnly])
  if(page?.enabled===false)return null
  if(!page&&!error)return <p role="status" className="text-xs text-[var(--muted)]">正在读取本机纪要…</p>
  async function run(work:()=>Promise<unknown>, refresh=true){
    if(busy)return
    const id=seq.current;setBusy(true);setError('')
    try{await work();if(active.current && id===seq.current && refresh)setReload(x=>x+1)}
    catch(e){if(active.current && id===seq.current)setError(errorMessage(e))}
    finally{if(active.current && id===seq.current)setBusy(false)}
  }
  function loadMore(){
    if(!page?.next_cursor)return
    const cursor=page.next_cursor, revision=page.revision, id=seq.current
    void run(async()=>{
      const next=await api<Page>(path+'&cursor='+encodeURIComponent(cursor),{fresh:true})
      if(!active.current || id!==seq.current)return
      if(next.revision!==revision || next.next_cursor===cursor)throw new Error('纪要已变化，请刷新后查看，未拼接不同版本。')
      setPage(prev=>prev && prev.revision===next.revision?{...next,items:[...(prev.items??[]),...(next.items??[])]}:prev)
    },false)
  }
  const readOnly=forceReadOnly||page?.read_only===true
  const items=page?.items??[], clipped=section==='focus'&&!expanded
  const basisStale=Boolean(page?.basis_stale||pageState==='stale')
  const submitting=['running','building','queued','pending'].includes(pageState)
  const issue=page?.generation_issue?.code?page.generation_issue:undefined
  const priorFailed=(page?.complete===true||items.length>0) && ['failed','partial'].includes(pageState)
  const paused=issue?.code==='minutes_cost_paused'
  const span=issue&&Number.isSafeInteger(issue.first_span)&&Number.isSafeInteger(issue.last_span)?'未完成的核对单元：'+issue.first_span+'–'+issue.last_span+'。':''
  const hasUnknown=pageState==='waiting_response'||pageState==='unknown'||pageState==='outcome_unknown'
  async function generate(){
    if(dispatch.current||busy||checking||readOnly||submitting)return
    dispatch.current=true;setBusy(true);setError('')
    const thisView=seq.current
    try{
      const r=await api<{state?:string}>(base+'/minutes/runs',{method:'POST',body:hasUnknown?{confirm_resend:true}:{}})
      if(!r||!['pending','queued','running'].includes(r.state??''))throw Error('未取得可核对的排队回执。')
      if(active.current&&thisView===seq.current){setPage(prev=>prev?{...prev,state:r.state,generation_issue:undefined}:prev);setReload(n=>n+1)}
    }catch(e){if(active.current&&thisView===seq.current){setChecking(true);setError(errorMessage(e)+'；请先刷新纪要核对状态，不要重复提交。')}}
    finally{dispatch.current=false;if(active.current&&thisView===seq.current)setBusy(false)}
  }
  return <section aria-label="纪要工作区" className="space-y-3 rounded-xl border border-[var(--line)] p-4">
    <div className="flex flex-wrap items-baseline justify-between gap-2"><h3 className="text-base font-semibold">会议重点与工作</h3>
      <span role="status" className="text-xs text-[var(--muted)]">{hasUnknown?'本次送达未确认':(issue||priorFailed)?(paused?'本次整理因预算暂停':'本次整理未完成'):submitting&&(page?.complete||items.length>0)?'本轮正在整理，展示上一版':submitting?states[pageState]??'整理中':basisStale?'原文已变更':page?.complete?'本版完整':states[pageState]??'覆盖待核'}{page&&page.revision>0?' · 第 '+page.revision+' 版':''}</span></div>
    {error&&<div role="alert" className="text-sm">{error} <button className={cn} onClick={()=>{setReload(n=>n+1)}}>刷新纪要</button></div>}
    {page && <>
      {readOnly&&<p role="status" className="text-sm">整理功能已关闭。仍可查看本机保存的事实和原话，不会发起新的生成或修改。</p>}
      {page.transcript_gaps&&<p role="status" className="text-sm text-[var(--warning)]">转写有缺失区间。以下结论仅覆盖已取得的定稿原话。</p>}
      {page.complete&&page.file_state&&!['saved','written','ready'].includes(page.file_state)&&<p role="status" className="text-sm">纪要可在本机查看，但 03 纪要文件尚未确认保存。</p>}
      {(issue||priorFailed||!page.complete||hasUnknown||basisStale) && <div className="space-y-2 text-sm">
        {issue&&<p role="status"><strong>{page.complete?'这一轮没有生成新纪要，下面保留上次完整版本。':'这一轮没有生成完整纪要。'}</strong>{' '}{span}{issue.message|| (paused?'本场费用门槛暂未满足。':'部分原话尚未核对完。')}{paused&&!readOnly?' 可在「本场生成预算与用量」核对上限、费率及预留；保存不会自行重跑。':''}</p>}
        {hasUnknown?<p>上次请求是否已计费无法确认，再次生成可能重复计费。{(page.complete||items.length>0)?' 下面仍是上次完整版本。':''}</p>:!issue&&<p>{priorFailed?'这一轮没有生成新纪要，下面保留上次完整版本。':submitting?'正在整理本场发言，完成前不作为完整纪要。':basisStale?'转写或查证依据已更新；原有纪要仍可在下方查看。':'本场尚无已核对的完整新纪要；原有纪要仍可在下方查看。'}</p>}
        {!readOnly&&<button className={cn} disabled={busy||submitting||checking} onClick={()=>void generate()}>{hasUnknown?'确认可能重复计费，重新生成':(issue||priorFailed)?'核对后继续生成':'生成新版纪要'}</button>}</div>}
      {typeof page.coverage?.expected==='number'&&<details className="text-xs text-[var(--muted)]"><summary>原文覆盖情况</summary><p>共 {readable(page.coverage.segments)} 个定稿段，拆为 {readable(page.coverage.expected)} 个核对单元。已提取 {readable(page.coverage.extract)}，独立查漏已覆盖 {readable(page.coverage.review)}。覆盖统计不等同于事实准确率。</p></details>}
      {section==='actions'&&<div className="flex flex-wrap gap-2">
        <label>显示 <select className={inp} value={filter} onChange={e=>setFilter(e.target.value)}>{Object.entries(filters).map(([k,v])=><option key={k} value={k}>{v}</option>)}</select></label>
        <label>角色 <select className={inp} value={role} onChange={e=>setRole(e.target.value)}><option value="">全部角色</option>{['assigned','accepted','lead','assist'].map(k=><option key={k} value={k}>{roleNames[k]}</option>)}</select></label></div>}
      <h4 className="font-semibold text-sm">{sections[section]} <span className="text-xs font-normal text-[var(--muted)]">共 {page.total??items.length} 项</span></h4>
      {!items.length&&<p className="text-sm text-[var(--muted)]">{page.complete?'本版没有符合条件的条目。':'尚无可展示的已核对条目。'}</p>}
      {(clipped?items.slice(0,2):items).map(f=><MinuteCard compact={clipped} readOnly={readOnly} key={f.id} fact={f} revision={page.revision} api={api} base={base} onLocate={onLocate} onChange={()=>setReload(n=>n+1)}/>)}
      {clipped&&items.length>2?<button className={cn} onClick={()=>setExpanded(true)}>展开其余 {items.length-2} 项重点</button>:page.next_cursor&&<button className={cn} disabled={busy} onClick={loadMore}>加载更多{sections[section]}</button>}
      <div className="flex flex-wrap gap-2" aria-label="纪要分区">{Object.entries(sections).map(([key,name])=><button key={key} type="button" className={cn} aria-pressed={section===key} onClick={()=>{setSection(key as Section);setExtra(null)}}>{name}</button>)}</div>
      {!readOnly&&<MinutesBudget api={api} base={base}/>}
      <FactSearch key={base+':'+page.revision} api={api} base={base} onLocate={onLocate}/>
      {!readOnly&&<div className="flex flex-wrap gap-2 border-t border-[var(--line)] pt-3">{([['brief','个人会议笔记'],['notes','个人手记'],...(native?[['vault','同步到 Obsidian']]:[])] as string[][]).map(([k,name])=><button key={k} className={cn} aria-expanded={extra===k} onClick={()=>setExtra(extra===k?null:k as typeof extra)}>{name}</button>)}</div>}
      {!readOnly&&native&&<LocalVaultLookup api={api} purpose="understand" meetingId={meetingId}/>}
      {!readOnly&&extra==='brief'&&<PersonalBrief api={api} base={base} onLocate={onLocate}/>}
      {!readOnly&&extra==='notes'&&<PersonalNotes api={api} base={base}/>}
      {!readOnly&&extra==='vault'&&<VaultMeetingTools api={api} meetingId={meetingId}/>}
    </>}
  </section>
}

function FactSearch({api,base,onLocate}:{api:LocalApi;base:string;onLocate:(sid:string,revision?:number)=>void}){
  const [open,setOpen]=useState(false),[query,setQuery]=useState(''),[match,setMatch]=useState<Page|null>(null),[err,setErr]=useState(''),[busy,setBusy]=useState(false)
  const seq=useRef(0),pending=useRef<AbortController|null>(null)
  function clear(){++seq.current;pending.current?.abort();pending.current=null;setBusy(false);setMatch(null);setErr('')}
  useEffect(()=>()=>{++seq.current;pending.current?.abort()},[])
  async function find(more=false){
    const q=query.trim(),cursor=more?match?.next_cursor:null
    if(!q||busy||more&&!cursor)return
    pending.current?.abort();const abort=new AbortController();pending.current=abort
    const key=++seq.current;setBusy(true);setErr('');if(!more)setMatch(null)
    const params=new URLSearchParams({q});if(cursor)params.set('cursor',cursor)
    try{
      const r=await api<Page>(base+'/minutes/search?'+params.toString(),{fresh:true,signal:abort.signal})
      if(key!==seq.current||abort.signal.aborted)return
      if(!r.enabled||!Array.isArray(r.items)||more&&(r.revision!==match?.revision||r.next_cursor===cursor))throw new Error('事实或访问权限已变化。请重新查找。')
      const merged=more&&match?[...match.items,...r.items]:r.items
      if(new Set(merged.map(f=>f.id)).size!==merged.length)throw new Error('结果分页不一致。请重新查找。')
      setMatch({...r,items:merged})
    }catch(e){if(key===seq.current&&!abort.signal.aborted){setMatch(null);setErr(errorMessage(e))}}finally{if(key===seq.current)setBusy(false)}
  }
  return <div className="space-y-2 text-sm"><button className={cn} type="button" aria-expanded={open} onClick={()=>{clear();setQuery('');setOpen(!open)}}>{open?'关闭事实查找':'查找全场事实'}</button>
    {open&&<><form className="flex flex-wrap gap-2" onSubmit={e=>{e.preventDefault();void find()}}><label>事实关键词 <input className={inp} maxLength={200} value={query} onChange={e=>{clear();setQuery(e.target.value)}}/></label><button className={cn} disabled={!query.trim()||busy}>跨所有分区查找</button></form>
      {busy&&<p role="status">正在本机查找…</p>}{err&&<p role="alert">{err}</p>}
      {match&&<div className="space-y-2"><p role="status">本场事实匹配 {match.total} 项；已显示 {match.items.length} 项。未查询个人手记或笔记库。</p>{match.items.map(f=><MinuteCard key={f.id} readOnly fact={f} revision={match.revision} api={api} base={base} onLocate={onLocate} onChange={()=>{}}/>)}{match.next_cursor&&<button className={cn} disabled={busy} onClick={()=>void find(true)}>查看更多匹配事实</button>}</div>}
    </>}</div>
}

const editableRoleFields = new Set(['assigned','accepted','lead','assist','team','initiated','recipient'])
function getFactFieldValue(f:MinuteItem, targetField:string, targetSourceIndex=''):string {
  if(targetField==='text') return typeof f.text==='string' ? f.text : ''
  if(targetField==='status') return typeof f.status==='string' ? f.status : ''
  if(targetField==='speaker') {
    if(targetSourceIndex==='') return ''
    const ref=f.source_refs?.[Number(targetSourceIndex)]
    return typeof ref?.confirmed_speaker==='string' ? ref.confirmed_speaker : ''
  }
  const raw = editableRoleFields.has(targetField) ? f.roles?.[targetField] : f.fields?.[targetField]
  if(typeof raw==='string') return raw
  if(typeof raw==='number' || typeof raw==='boolean') return String(raw)
  if(Array.isArray(raw)) return raw.map(v=>typeof v==='string'?v.trim():typeof v==='number'?String(v):'').filter(Boolean).join('、')
  return ''
}

function MinuteCard({fact:f,readOnly,compact=false,revision,api,base,onLocate,onChange}:{fact:MinuteItem;compact?:boolean;readOnly:boolean;revision:number;api:LocalApi;base:string;onLocate:(id:string,revision?:number)=>void;onChange:()=>void}){
  const [edit,setEdit]=useState(false), [field,setField]=useState('condition'), [sourceIndex,setSourceIndex]=useState(''), [value,setValue]=useState(''), [message,setMessage]=useState(''),[busy,setBusy]=useState(false)
  const [lineage,setLineage]=useState('')
  const refs=f.source_refs??[]
  const event=f.revisions?.at(-1)?.id??''
  const baseline=getFactFieldValue(f,field,sourceIndex).trim()
  const trimmedValue=value.trim()
  const hasFieldChange=trimmedValue.length>0 && trimmedValue!==baseline
  async function apply(undo=false){
    if(readOnly||busy||(!undo&&(!trimmedValue||!hasFieldChange||field==='speaker'&&sourceIndex==='')))return
    setBusy(true);setMessage('')
    try{const result=await api<{event_id?:string}>(base+'/minutes/events',{method:'POST',body:{key:crypto.randomUUID(),expected_revision:revision,fact_id:f.id,action:undo?'undo':'confirm',field,value:trimmedValue,...(!undo&&field==='speaker'?{source_index:Number(sourceIndex)}:{}),...(undo?{target_event:event}:{})}})
      if(result.event_id){setEdit(false);onChange()}else{setMessage('修改尚未取得回执，请刷新核对。')}
    }catch(e){setMessage(errorMessage(e))}finally{setBusy(false)}
  }
  async function decide(key:string,index?:number){
    if(readOnly||busy)return;setBusy(true);setMessage('')
    try {const out=await api<{event_id?:string}>(base+'/minutes/events',{method:'POST',body:{key:crypto.randomUUID(),expected_revision:revision,fact_id:f.id,field:key,action:index===undefined?'keep_variants':'choose_variant',...(index===undefined?{}:{variant_index:index})}})
      if(out.event_id)onChange()
    }catch(e){setMessage(errorMessage(e))}finally{setBusy(false)}
  }
  async function rebind(){
    if(readOnly||busy||!f.requires_rebind||!lineage||lineage!=='new'&&!f.ancestor_options?.some(o=>o.id===lineage))return
    setBusy(true);setMessage('')
    try{const r=await api<{event_id:string}>(base+'/minutes/events',{method:'POST',body:{key:crypto.randomUUID(),expected_revision:revision,fact_id:f.id,action:'rebind_task',field:'task_lineage',value:lineage}})
      if(r.event_id){setLineage('');onChange()}else setMessage('没有收到确认回执，请重新核对后再继续。')
    }catch(e){setLineage('');setMessage(errorMessage(e))}finally{setBusy(false)}
  }
  const details=[...Object.entries(f.fields??{}),...Object.entries(f.roles??{})].filter(([k,v])=>labels[k] && readable(v))
  if(f.local_material_only)return <article className="space-y-1 border-l-2 pl-3"><p className="text-sm font-medium">{f.text}</p>{f.document_locator?.doc_id&&f.document_locator.chunk_id?<MinuteLocalAttachment api={api} base={base} locator={f.document_locator}/>:<p>此附件已没有可核对的位置。</p>}</article>
  const headline=compact?f.display_text?.trim():''
  const wide=(value:string)=>Array.from(value).reduce((n,c)=>n+(c.codePointAt(0)!<=0x7f?0.5:1),0)
  if(headline&&headline!==f.text&&wide(headline)<=90)return <article className="border-l-2 border-[var(--line)] pl-3 py-1"><p className="text-sm font-medium whitespace-pre-wrap">{headline}</p><details><summary className="text-xs text-[var(--accent)]">完整事实、限定与原话</summary><MinuteCard fact={f} readOnly={readOnly} revision={revision} api={api} base={base} onChange={onChange} onLocate={onLocate}/></details></article>
  return <article className="border-l-2 border-[var(--line)] pl-3 py-1 space-y-1.5">
    <p className="whitespace-pre-wrap text-sm font-medium">{f.text}</p>{compact&&wide(f.text)>90&&<p className="text-xs text-[var(--muted)]">这条判断较长。为保留条件和否定，已显示完整表述。</p>}
    {f.status&&states[f.status]&&<span className="text-xs text-[var(--muted)]">{states[f.status]}</span>}
    {details.length>0&&<dl className="text-sm">{details.map(([k,v],i)=><div key={k+i}><dt className="inline text-[var(--muted)]">{labels[k]}：</dt><dd className="inline">{readable(v)}</dd></div>)}</dl>}
    {f.requires_rebind&&<details><summary className="text-sm">任务来源有变动，尚未确认是否延续</summary><p>未确认时不新增待办勾选框。只确认工作沿革，不导入旧勾选或负责人。</p>
      {!readOnly&&<><label>任务沿革 <select className={inp} value={lineage} disabled={busy} onChange={e=>setLineage(e.target.value)}><option value="">先核对具体工作，再选择</option>{(f.ancestor_options??[]).filter(o=>o.id&&o.text).map(o=><option key={o.id} value={o.id}>延续：{o.text}{o.scope?' · '+o.scope:''}{o.deliverable?' · 交付：'+o.deliverable:''}</option>)}<option value="new">确认为独立新任务，不沿用旧任务</option></select></label>{' '}
      <button className={cn} disabled={busy||!lineage} onClick={()=>void rebind()}>确认这项任务的沿革</button></>}</details>}
    {f.replaces&&<p className="text-xs">这是对原有事项的修订；旧结论保留在历史分区。</p>}
    {f.related&&<p className="text-xs">本场另有相关表述，不代表增加了一个人或一项工作。</p>}
    {!!f.verified_sources?.length&&<details><summary>外部核验来源与日期</summary>{f.verified_sources.map((src,i)=><div key={i} className="text-sm break-all"><p>{src.title||'已核对来源'} · {src.retrieved_at}</p><p>{src.url}</p></div>)}</details>}
    {Object.entries(f.field_sources??{}).some(([k,v])=>labels[k]&&Array.isArray(v)&&v.length>0)&&<details><summary className="text-xs cursor-pointer">逐字段核对依据</summary>{Object.entries(f.field_sources??{}).map(([k,rows])=>labels[k]&&Array.isArray(rows)&&rows.length>0?<div key={k} className="text-sm"><strong>{labels[k]}</strong>{rows.map((r,i)=><p key={i}>{r.quote} <button className="underline text-xs" onClick={()=>onLocate(r.segment_id,r.revision)}>查看原话</button></p>)}</div>:null)}</details>}
    {Object.entries(f.variants??{}).filter(([k,vals])=>['quantity','due','polarity'].includes(k)&&vals.length>1).map(([k,vals])=><details key={k}><summary>{labels[k]}有不同表述</summary>{!!f.variant_decisions?.[k]&&<p>{f.variant_decisions[k]==='choose_variant'?'已人工选择此字段的值。':'已人工决定保留并列。'}</p>}<p>可以回到每一条原话选择，也可以保留并列。不会改写原录音、转写或其他事实。</p>{vals.map((v,i)=><div key={i}><strong>{v.value}</strong>{v.source_refs.map((r,j)=><button key={j} className="ml-2 text-xs underline" onClick={()=>onLocate(r.segment_id,r.revision)}>{r.quote}</button>)} {!readOnly&&<button className={cn} disabled={busy} onClick={()=>void decide(k,i)}>采用「{v.value}」</button>}</div>)}{!readOnly&&<button className={cn} disabled={busy} onClick={()=>void decide(k)}>保留{labels[k]}并列</button>}</details>)}
    {f.possible_predecessors?.length ? <p className="text-xs text-[var(--warning)]">有多个可能被更正的既有事项，不能确定是哪一项。</p> : null}
    {typeof f.mentions==='number'&&f.mentions>0&&<span className="text-xs text-[var(--muted)]"> · 全场可核实 {f.mentions} 次（不代表个人次数）</span>}
    {!!f.mention_sources?.length&&<details><summary className="text-xs cursor-pointer">查看计数依据</summary>{f.mention_sources.map((r,i)=><p key={i} className="text-sm">{r.quote} <button className="text-xs underline" onClick={()=>onLocate(r.segment_id,r.revision)}>定位</button></p>)}</details>}
    {!!refs.length&&<details><summary className="cursor-pointer text-xs text-[var(--accent)]">出处 · {refs.length} 条</summary>
      <ul className="space-y-2 pl-3">{refs.map((r,i)=><li key={r.segment_id+'-'+i}><blockquote className="text-sm whitespace-pre-wrap">{r.quote}</blockquote>{r.confirmed_speaker&&<small>本条已确认的发言人：{r.confirmed_speaker} · </small>}{r.disputed&&<small>有转录分歧 · </small>}{r.relation&&labels[r.relation]&&<small>{labels[r.relation]} · </small>}<button className="text-xs text-[var(--accent)]" onClick={()=>onLocate(r.segment_id,r.revision)}>定位原话{typeof r.start_ms==='number'?' · '+time(r.start_ms):''}</button></li>)}</ul></details>}
    {!readOnly&&f.kind!=='source'&&<button className="text-xs underline" onClick={()=>{const next=!edit;setEdit(next);setMessage('');if(next)setValue(getFactFieldValue(f,field,sourceIndex))}}>{edit?'跳过确认':'会后确认或更正'}</button>}
    {!readOnly&&edit&&<div className="space-y-2 text-sm"><p>只更正这项事实，不改录音或全场身份。发言人不等于被指派人；没有把握可跳过。</p>
      <label>仅修改此项 <select className={inp} value={field} onChange={e=>{const nextField=e.target.value;setField(nextField);setSourceIndex('');setValue(getFactFieldValue(f,nextField,''))}}>{Object.entries({condition:'条件',scope:'范围',text:'事实表述',status:'状态',quantity:'数量',polarity:'肯定或否定',due:'期限',speaker:'某条原话的发言人',assigned:'被指派人',accepted:'认领人',lead:'牵头人',assist:'协助人',team:'团队',initiated:'发起人',recipient:'接收方'}).map(([k,v])=><option key={k} value={k}>{v}</option>)}</select></label>{' '}
      {field==='speaker'&&<label>依据的原话 <select value={sourceIndex} className={inp} onChange={e=>{const nextIdx=e.target.value;const prevDefault=getFactFieldValue(f,'speaker',sourceIndex);setSourceIndex(nextIdx);if(!value.trim()||value===prevDefault)setValue(getFactFieldValue(f,'speaker',nextIdx))}}><option value="">请明确选择一条原话</option>{f.source_refs?.map((r,i)=>!r.disputed&&['direct','qualified','changes','repeat'].includes(r.relation??'direct')&&r.quote?<option key={i} value={String(i)}>{r.quote}</option>:null)}</select></label>}{' '}
      {field==='status'?<select aria-label="确认内容" className={inp} value={value} onChange={e=>setValue(e.target.value)}><option value="">选择状态</option>{['stated','proposed','assigned','accepted','conditional','done','cancelled','superseded','disputed'].map(x=><option key={x} value={x}>{states[x]}</option>)}</select>:<input className={inp} aria-label="确认内容" value={value} onChange={e=>setValue(e.target.value)} placeholder={field==='speaker'?'本人或有依据的发言人':'填写有依据的值'}/>}
      <span role="status" className="text-xs text-[var(--muted)]">{hasFieldChange?'已修改':'未修改'}</span>{' '}
      <button className={cn} disabled={busy||!trimmedValue||!hasFieldChange||(field==='speaker'&&sourceIndex==='')} onClick={()=>void apply()}>确认本项</button></div>}
    {!readOnly&&event&&<button className={cn} disabled={busy} onClick={()=>void apply(true)}>撤回本次确认</button>}
    {message&&<p role="alert">{message}</p>}
  </article>
}
export function LivePersonalNotes({api,meetingId}:{api:LocalApi;meetingId:string}){
  const [open,setOpen]=useState(false);return <div><button className={cn} aria-expanded={open} onClick={()=>setOpen(!open)}>写我的手记</button>{open&&<PersonalNotes api={api} base={'/live/v2/meetings/'+encodeURIComponent(meetingId)}/>}</div>
}
function PersonalBrief({api,base,onLocate}:{api:LocalApi;base:string;onLocate:(sid:string,revision?:number)=>void}){
  const [data,setData]=useState<{complete?:boolean;sections?:Record<string,MinuteItem[]>}|null>(null), [err,setErr]=useState('')
  useEffect(()=>{let live=true;api<typeof data>(base+'/personal-brief',{fresh:true}).then(v=>{if(live)setData(v)}).catch(e=>{if(live)setErr(errorMessage(e))});return()=>{live=false}},[api,base])
  if(err)return <p role="alert">{err}</p>
  if(!data)return <p role="status">正在读取个人会议笔记…</p>
  return <div className="space-y-3"><p className="text-xs">自动整理的本人工作页，与手工输入的手记分开保存。若本人身份未核实，「与我相关」可能为空；请查「全部工作」。</p>{!data.complete&&<p className="text-sm">个人会议笔记尚未完整生成。</p>}{Object.entries(data.sections??{}).map(([k,items])=><details key={k} open={k==='focus'||k==='personal'}><summary className="text-sm font-semibold cursor-pointer">{sections[k as Section]??(k==='personal'?'与我相关':'其他')} · {Array.isArray(items)?items.length:0} 项</summary>
    {Array.isArray(items)&&items.map(row=><div key={row.id} className="text-sm py-1 whitespace-pre-wrap">{row.text}{row.status&&states[row.status]?' · '+states[row.status]:''}{row.source_refs?.[0]&&<button className="ml-2 underline" onClick={()=>onLocate(row.source_refs![0].segment_id,row.source_refs![0].revision)}>出处</button>}</div>)}</details>)}</div>

}
export function PersonalNotes({api,base}:{api:LocalApi;base:string}){
  const [removeId,setRemoveId]=useState('');const [offset,setOffset]=useState('');const [notes,setNotes]=useState<Note[]>([]),[draft,setDraft]=useState(''),[selected,setSelected]=useState<Note|null>(null),[message,setMessage]=useState(''),[busy,setBusy]=useState(false)
  const [refresh,setRefresh]=useState(0)
  useEffect(()=>{let live=true;api<{notes:Note[]}>(base+'/personal-notes',{fresh:true}).then(v=>{if(live)setNotes(v.notes)}).catch(e=>{if(live)setMessage(errorMessage(e))});return()=>{live=false}},[api,base,refresh])
  async function save(){
    if(!draft.trim()||busy)return
    const stamp=offset.trim()
    if(stamp&&!/^\d{1,4}:[0-5]\d:[0-5]\d$/.test(stamp)){setMessage('时间点请写为 时:分:秒，例如 00:12:30。');return}
    const offset_ms=stamp?stamp.split(':').map(Number).reduce((n,x)=>n*60+x,0)*1000:null
    setBusy(true);setMessage('')
    try{await api(base+'/personal-notes/'+encodeURIComponent(selected?.id??crypto.randomUUID()),{method:'PUT',body:{text:draft,expected_revision:selected?.revision??0,offset_ms}})
      setDraft('');setOffset('');setSelected(null);setRefresh(n=>n+1);setMessage('手记已保存在本机。')
    }catch(e){setMessage(e instanceof ApiError && e.status===409?'此条手记已更新；草稿已保留，请核对后再编辑。':errorMessage(e))}finally{setBusy(false)}
  }
  async function remove(n:Note){
    if(busy||removeId!==n.id)return;setBusy(true);setMessage('')
    try{await api(base+'/personal-notes/'+encodeURIComponent(n.id),{method:'DELETE',body:{expected_revision:n.revision}})
      setRemoveId('');setRefresh(r=>r+1);setMessage('已删除本机手记；不会删除之前已导出的文件或第三方副本。')
    }catch(e){setMessage(e instanceof ApiError&&e.status===409?'手记已更改，没有删除。请重新核对。':errorMessage(e))}finally{setBusy(false)}
  }
  return <div className="space-y-2 text-sm"><p>这是你写的手记，默认不导出，也不计入会议原话。</p>{notes.map(n=><details key={n.id}><summary>{n.offset_ms!=null?time(n.offset_ms)+' · ':''}{n.text.split('\n')[0]}</summary><p className="whitespace-pre-wrap">{n.text}</p><button className={cn} disabled={!!draft} onClick={()=>{setSelected(n);setDraft(n.text);setOffset(n.offset_ms!=null?time(n.offset_ms):'');setMessage('')}}>编辑这条手记</button> <button className={cn} disabled={!!draft||busy} onClick={()=>setRemoveId(n.id)}>删除这条手记…</button>{removeId===n.id&&<div><p>只删除本机这条手记。库中已写出的副本不会被删除。</p><button className={cn} disabled={busy} onClick={()=>void remove(n)}>确认删除本机手记</button> <button className={cn} onClick={()=>setRemoveId('')}>保留</button></div>}</details>)}
    <label className="block">{selected?'编辑手记':'新手记'}<textarea className={inp+' block w-full'} rows={3} value={draft} onChange={e=>setDraft(e.target.value)}/></label>
    <label className="block">时间点（可选） <input className={inp} value={offset} onChange={e=>setOffset(e.target.value)} placeholder="00:12:30"/></label>
    <button className={cn} disabled={busy||!draft.trim()} onClick={()=>void save()}>保存手记</button> {selected&&<button className={cn} onClick={()=>{setDraft('');setOffset('');setSelected(null)}}>取消编辑</button>}
    {message&&<p role="status">{message}</p>}</div>
}
