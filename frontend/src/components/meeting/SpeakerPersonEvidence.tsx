import { useLayoutEffect, useRef, useState } from 'react'
import type { LocalApi } from './LocalMeetingMaterials'
import { audioTime } from '../../lib/format'
import { speakerToolsButton as btn } from '../settings/SpeakerProfileSettings'
import { SpeakerHistoryConsent } from './SpeakerHistoryConsent'
import { isEditable, toRef, type Ref, type ReviewItem } from './speakerReviewModel'

type Choice={person_id:string;display_name:string;meeting_id:string;reference:Ref}
type Quote=Choice & {authorization_version:number;attribution_version:number;link_version:number;quote:string;start_ms:number; end_ms:number;classification:string}
type Filter={exact_name:string}|{person_id:string}
type Lookup={state:string;choices?:Choice[];quotes?:Quote[];next_cursor?:string|null;note?:string}
type Props={api:LocalApi;meetingId:string;grant:number;item:ReviewItem;text:string;ended:boolean;current:()=>boolean;resume?:boolean;resumeHistory?:boolean;persist?:(wanted:boolean)=>void;requestHistory?:()=>void}
const roles={quote_only:'只引原话，不能定性',first_person_commitment:'发言人亲口承诺',delegation:'发言人交办他人',reported_speech:'发言人提及或转述'}
const roleBound={quote_only:'不从这句话推断责任人或交付时间。',first_person_commitment:'只记录说话人自己明确承诺的内容；不补写原话没有的时间或数额。',delegation:'有人发出交办，不等于被交办的人已接受。',reported_speech:'这是转述，不等于被提及者亲口承诺。'}
type Role=keyof typeof roles
const opaque=/^[a-f0-9]{32}$/, integer=(v:unknown)=>Number.isSafeInteger(v)&&Number(v)>0

export function SpeakerPersonEvidence(p:Props) {
  const [open,setOpen]=useState(false),[name,setName]=useState(''),[quotes,setQuotes]=useState<Quote[]>([])
  const [people,setPeople]=useState<Choice[]>([]),[selection,select]=useState('')
  const [role,setRole]=useState<Role>('quote_only')
  const [intent,setIntent]=useState<'link'|'unlink'|'appendix'|null>(null),[notice,report]=useState(''),[busy,setBusy]=useState(false)
  const [page,setPage]=useState<{filter:Filter;cursor:string|null;n:number;ambiguous:boolean}|null>(null)
  const timer=useRef(0),pending=useRef<AbortController|null>(null),alive=useRef(true),scope=useRef(p.current); scope.current=p.current
  const path='/live/v2/meetings/'+encodeURIComponent(p.meetingId)+'/speaker-evidence/'
  function drop(){window.clearTimeout(timer.current);pending.current?.abort();pending.current=null
    if(alive.current){p.persist?.(false);setRole('quote_only');setOpen(false);setPage(null);setPeople([]);setQuotes([]);setName('');select('');setIntent(null);report('');setBusy(false)}}
  useLayoutEffect(()=>{alive.current=true; const hidden=()=>{if(document.hidden)drop()}
    window.addEventListener('blur',drop);document.addEventListener('visibilitychange',hidden)
    return ()=>{alive.current=false;drop();window.removeEventListener('blur',drop);document.removeEventListener('visibilitychange',hidden)}
  },[])
  useLayoutEffect(()=>{if(p.resume&&p.item.display_name){setName(p.item.display_name);void run((s,v)=>lookup({exact_name:p.item.display_name!},s,v))}},[])
  function expiry(){window.clearTimeout(timer.current);timer.current=window.setTimeout(drop,30000)}
  const own=quotes.find(q=>q.reference.segment_id===p.item.segment_id && q.reference.revision===p.item.revision && q.attribution_version===p.item.attribution_version)
  const expectedLink=Number.isSafeInteger(p.item.evidence_link_version)&&p.item.evidence_link_version!>=0 ?
    p.item.evidence_link_version! : undefined
  async function run(fn:(signal:AbortSignal,valid:()=>boolean)=>Promise<void>){
    if(pending.current||!scope.current()||document.hidden)return
    const c=new AbortController();pending.current=c;setBusy(true);report('');expiry()
    const valid=()=>alive.current&&!c.signal.aborted&&scope.current()&&!document.hidden
    const timeout=window.setTimeout(()=>{if(pending.current===c){drop();report('未收到回执，不会自动重试。')}},5000)
    try{await fn(c.signal,valid)}catch{if(valid()){setPage(null);setQuotes([]);setPeople([]);select('');setIntent(null);report('版本、授权或原话已变，无法核对。请关闭后重开。')}}
    finally{window.clearTimeout(timeout);if(pending.current===c){pending.current=null;if(alive.current)setBusy(false)}}
  }
  function validChoice(q:Choice){return q&&opaque.test(q.person_id)&&q.meeting_id===p.meetingId&&
    typeof q.display_name==='string'&&q.display_name.trim()&&q.reference&&typeof q.reference.segment_id==='string'&&integer(q.reference.revision)}
  function validQuote(q:Quote){return validChoice(q)&&q.authorization_version===p.grant&&integer(q.attribution_version)&&integer(q.link_version)&&
    typeof q.quote==='string'&&Number.isFinite(q.start_ms)&&Number.isFinite(q.end_ms)&&q.end_ms>=q.start_ms&&
    ['quote_only','first_person_commitment','delegation','reported_speech'].includes(q.classification)}
  async function lookup(filter:Filter,signal:AbortSignal,valid:()=>boolean,cursor?:string,n=1){
    const r=await p.api<Lookup>(path+'lookup',{method:'POST',body:cursor?{...filter,cursor}:filter,signal,isCurrent:valid,fresh:true})
    if(!valid())return
    setQuotes([]);setPeople([]);select('');setIntent(null);setOpen(true);expiry()
    const next=r.next_cursor??null
    if(next!==null&&(typeof next!=='string'||!/^[1-9][0-9]{0,8}:[a-f0-9]{64}$/.test(next)||next===cursor))throw Error('invalid cursor')
    setPage({filter,cursor:next,n,ambiguous:r.state==='choose_person'})
    if(r.state==='no_evidence'&&(cursor||next))throw Error('invalid page')
    if(r.state==='no_evidence'){report('本场没有已人工关联到这个称呼的原话。');return}
    if(r.state==='choose_person'&&Array.isArray(r.choices)&&r.choices.length>0&&r.choices.length<=120&&r.choices.every(validChoice)){
      setPeople(r.choices);report('同名不代表同一人。请按原话来源选择，不会自动合并。');return}
    if(r.state!=='confirmed_quotes'||!Array.isArray(r.quotes)||!r.quotes.length||r.quotes.length>120||!r.quotes.every(validQuote)||
      'person_id' in filter && !r.quotes.every(q=>q.person_id===filter.person_id))throw Error('invalid')
    setQuotes(r.quotes);setPeople([...new Map(r.quotes.map(q=>[q.person_id,q])).values()])
    report('仅本场人工关联的原话；不据此推断责任人或截止日期。')
  }
  function write(){
    const action=intent
    if(!action||action==='link'&&(expectedLink===undefined||selection!=='new'&&!people.some(q=>q.person_id===selection))||
      action==='unlink'&&!own||action==='appendix'&&(!p.ended||!own))return
    setIntent(null)
    void run(async(signal,valid)=>{
      const opt={method:'POST' as const,signal,isCurrent:valid,fresh:true}
      if(action==='appendix'&&own){
        const r=await p.api<Lookup>(path+'minutes',{...opt,body:{include_confirmed_quotes:true,refs:[{...toRef(p.item),
          expected_authorization_version:p.grant,expected_attribution_version:p.item.attribution_version,expected_link_version:own.link_version}]}})
        if(!valid())return
        if(r.state!=='local_named_quote_appendix'||r.quotes?.length!==1||!validQuote(r.quotes[0])||
          r.quotes[0].person_id!==own.person_id||r.quotes[0].reference.segment_id!==own.reference.segment_id)throw Error('invalid')
        setQuotes(r.quotes);report('已核对本机原话附录（1 段）。默认纪要未改动，没有对外发送。');return
      }
      const r=await p.api<{state:string;link_version:number}>(path+(action==='link'?'link':'unlink'),{...opt,
        body:action==='link'?{reference:toRef(p.item),expected_attribution_version:p.item.attribution_version,expected_authorization_version:p.grant,
          expected_link_version:expectedLink,create_person:selection==='new',...(selection==='new'?{}:{person_id:selection}),confirmed:true,classification:role}:
          {segment_id:p.item.segment_id,expected_link_version:own!.link_version,confirmed:true}})
      if(!valid())return
      if(!integer(r.link_version)||r.state!==(action==='link'?'linked':'withdrawn'))throw Error('invalid')
      p.persist?.(true);await lookup({exact_name:p.item.display_name!},signal,valid)
    })
  }
  if(p.item.state!=='confirmed'||!isEditable(p.item))return null
  return <div className="w-full space-y-1.5">
    {!open?<button className={btn} disabled={busy} onClick={()=>{p.persist?.(true);setName(p.item.display_name||'');void run((s,v)=>lookup({exact_name:p.item.display_name!},s,v))}}>本机人物原话证据</button>:
    <section aria-label="本机人物原话证据" className="space-y-2 rounded border border-[var(--line)] p-2">
      <div className="flex flex-wrap items-center gap-2"><strong>本场人物原话</strong><button className={btn} onClick={drop}>关闭人物证据</button></div>
      <p>只查本场；不读取历史，不按称呼自动认人。本段：{p.text}</p>
      <label>核对已有称呼 <input disabled={busy} value={name} maxLength={40} onChange={e=>{setName(e.target.value);setPage(null);setPeople([]);setQuotes([]);select('');setIntent(null)}}/></label>
      <button className={btn} disabled={busy||!name.trim()} onClick={()=>void run((s,v)=>lookup({exact_name:name.trim()},s,v))}>按称呼查本场证据</button>
      {(page?.ambiguous||people.length>1)&&people.map(q=><button key={q.person_id} className={btn} disabled={busy} onClick={()=>void run((s,v)=>lookup({person_id:q.person_id},s,v))}>
        查看 {q.display_name} · 原话 {q.reference.segment_id}</button>)}
      {quotes.length>0&&<ul>{quotes.map(q=><li key={q.reference.segment_id}>{audioTime(q.start_ms)} · {q.display_name}：{q.quote}<small className="block text-[var(--muted)]">人工注记：{roles[q.classification as Role]}。{roleBound[q.classification as Role]}</small></li>)}</ul>}
      {page&&(page.n>1||page.cursor)&&<div className="flex flex-wrap items-center gap-2"><span>仅显示本页 · 第 {page.n} 页</span>
        {page.n>1&&<button className={btn} disabled={busy} onClick={()=>void run((s,v)=>lookup(page.filter,s,v))}>回到首批证据</button>}
        {page.cursor&&<button className={btn} disabled={busy} onClick={()=>void run((s,v)=>lookup(page.filter,s,v,page.cursor!,page.n+1))}>下一页本机证据</button>}</div>}
      {!intent&&<div className="flex flex-wrap gap-2"><label>将本段关联到 <select disabled={busy} value={selection} onChange={e=>select(e.target.value)}>
        <option value="">请选择人物</option><option value="new">新建单独的人物（不是声音档案）</option>
        {people.map(q=><option key={q.person_id} value={q.person_id}>{q.display_name} · 原话 {q.reference.segment_id}</option>)}</select></label>
        <label>这段原话能证明什么？ <select value={role} disabled={busy} onChange={e=>{setRole(e.target.value as Role);setIntent(null)}}>
          {(Object.keys(roles) as Role[]).map(k=><option key={k} value={k}>{roles[k]}</option>)}</select></label><p>{roleBound[role]}</p>
        <button className={btn} disabled={!selection||busy||expectedLink===undefined} onClick={()=>setIntent('link')}>核对人物关联</button>
        {own&&<><button className={btn} disabled={busy} onClick={()=>setIntent('unlink')}>撤销本段人物关联…</button>
          {p.ended&&<button className={btn} disabled={busy} onClick={()=>setIntent('appendix')}>生成本段的本机纪要附录…</button>}</>}</div>}
      {own&&p.ended&&!intent&&<SpeakerHistoryConsent resume={p.resumeHistory} inspected={p.requestHistory} key={JSON.stringify([own.person_id,own.authorization_version,own.attribution_version,own.link_version])} api={p.api} path={path} person={own.person_id} source={own.reference} authorization={own.authorization_version} attribution={own.attribution_version} link={own.link_version} current={p.current}/>}
      {intent&&<div><p>{intent==='link'?'只关联本段原话，人工注记为「'+roles[role]+'」。'+roleBound[role]+'不建声音档案。':intent==='unlink'?'仅撤销本段人物关联，保留会议原文。':'仅在本机核对这段已署名原话；不改默认纪要。'}</p>
        <button className={btn} disabled={busy} onClick={write}>{intent==='link'?'确认关联本段':intent==='unlink'?'确认撤销关联':'确认生成本机附录'}</button>
        <button className={btn} onClick={()=>setIntent(null)}>取消</button></div>}
    </section>}
    {notice&&<p role="status">{notice}</p>}
  </div>
}
