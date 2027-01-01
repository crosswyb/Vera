import {VaultModelConsent,type VaultSnippet} from './VaultModelConsent'
import {memo,useCallback,useEffect,useRef,useState,type RefObject} from 'react'
import {useVirtualWindow} from '../../hooks/useVirtualWindow'
import {btn,input,message,purposeNames,select,type Vault,type VaultApi,type VaultIndex} from '../../lib/vaultTypes'

type Purpose='ask'|'verify'|'understand'|'organize'
type Hit=VaultSnippet
interface Result {source:string;results:Hit[];next_cursor:number|null;ignored?:number;total?:number}

const LookupResultsList = memo(function LookupResultsList({
  results,
  scrollRef,
  resetKey,
}: {
  results: Hit[]
  scrollRef: RefObject<HTMLDivElement | null>
  resetKey: string
}) {
  const listRef = useRef<HTMLDivElement | null>(null)
  const getItemKey = useCallback(
    (idx: number) => `${results[idx].path}:${results[idx].line}:${idx}`,
    [results],
  )
  const virtual = useVirtualWindow({
    count: results.length,
    estimateSize: 64,
    itemGap: 8,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
    scrollRef,
    listRef,
    resetKey,
    viewportHeightOverride: 224,
  })
  const visible = virtual.isVirtualized
    ? results.slice(virtual.startIndex, virtual.endIndex)
    : results
  const rows = visible.map((r, offset) => {
    const idx = virtual.isVirtualized ? virtual.startIndex + offset : offset
    const key = `${r.path}:${r.line}:${idx}`
    return (
      <blockquote
        key={key}
        ref={virtual.isVirtualized ? virtual.getItemRef(key) : undefined}
        className="my-2 rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3 py-2 space-y-1 text-[12.5px]"
      >
        <div className="text-[11.5px] text-[var(--muted)] tabular">{r.source} · {r.path} · 第 {r.line} 行</div>
        <p className="whitespace-pre-wrap text-[var(--body-ink)] leading-relaxed">{r.text}</p>
      </blockquote>
    )
  })
  return (
    <div
      ref={listRef}
      style={
        virtual.isVirtualized
          ? { paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }
          : undefined
      }
    >
      {rows}
    </div>
  )
})
/** A user-initiated, purpose-bound read. No result is fed to a model or persisted by the UI. */
export function LocalVaultLookup({api,purpose,meetingId,initialQuery,getInitialQuery,fixedVault}:{api:VaultApi;purpose:Purpose;meetingId?:string;initialQuery?:string;getInitialQuery?:()=>string;fixedVault?:string}){
  const [open,setOpen]=useState(false),[vaults,setVaults]=useState<Vault[]>([]),[vid,setVid]=useState('')
  const [q,setQ]=useState(''),[result,setResult]=useState<Result|null>(null),[busy,setBusy]=useState(false),[msg,setMsg]=useState('')
  const seq=useRef(0)
  const scrollRef=useRef<HTMLDivElement|null>(null)
  useEffect(()=>{
    function clear(){++seq.current;setOpen(false);setResult(null);setVaults([]);setVid('');setQ('');setBusy(false);setMsg('')}
    const hidden=()=>{if(document.hidden)clear()}
    window.addEventListener('vera-vaults-changed',clear);window.addEventListener('blur',clear);document.addEventListener('visibilitychange',hidden)
    return()=>{++seq.current;window.removeEventListener('vera-vaults-changed',clear);window.removeEventListener('blur',clear);document.removeEventListener('visibilitychange',hidden)}
  },[purpose])
  // Local scope can also be revoked from another client. Recheck metadata only while results
  // are visible. Removing the result unmounts any derived answer or unsent ticket.
  const viewedEpoch=vaults.find(x=>x.id===vid)?.epoch
  useEffect(()=>{
    if(!result||!vid||viewedEpoch===undefined)return
    const ctrl=new AbortController(), guard=seq.current;let working=false
    const invalidateView=()=>{if(ctrl.signal.aborted||seq.current!==guard)return;++seq.current;setResult(null);setVaults([]);setVid('');setBusy(false);setMsg('当前正文授权已变更或无法核对。请重新选择库，不会沿用旧结果。')}
    const timer=setInterval(async()=>{
      if(working||document.hidden)return;working=true
      try{const r=await api<VaultIndex>('/live/v2/vaults',{fresh:true,signal:ctrl.signal})
        const found=r.vaults.find(x=>x.id===vid)
        if(!found||found.epoch!==viewedEpoch||found.paused||!found.purposes.includes(purpose)||!found.read_folders.length)invalidateView()
      }catch{invalidateView()}finally{working=false}
    },1500)
    return()=>{ctrl.abort();clearInterval(timer)}
  },[api,purpose,result,vid,viewedEpoch])
  async function show(){
    const n=++seq.current;setMsg('');setResult(null);setQ(((getInitialQuery?.()??initialQuery)??'').slice(0,128))
    if(open){setOpen(false);setBusy(false);return}
    setBusy(true);setOpen(true)
    try{const r=await api<VaultIndex>('/live/v2/vaults',{fresh:true})
      if(n!==seq.current)return
      const allowed=r.vaults.filter(v=>(!fixedVault||fixedVault===v.id)&&!v.paused&&v.read_folders.length&&v.purposes.includes(purpose))
      setVaults(allowed);setVid(allowed[0]?.id??'')
      if(!allowed.length)setMsg('没有为这项用途授权正文读取的库。仅有写入权限不会读取。')
    }catch(e){if(n===seq.current)setMsg(message(e))}finally{if(n===seq.current)setBusy(false)}
  }
  async function search(more=false){
    if(!vid||!q.trim()||busy||more&&!result?.next_cursor)return
    const n=++seq.current;setBusy(true);setMsg('')
    if(!more){
      setResult(null)
      if(scrollRef.current)scrollRef.current.scrollTop=0
    }
    try{const d=await api<Result>('/live/v2/vaults/'+encodeURIComponent(vid)+'/search',{method:'POST',body:{query:q.trim(),purpose,explicit:true,...(more?{cursor:result?.next_cursor}:{})}})
      if(n===seq.current)setResult(prev=>more&&prev?{...d,results:[...prev.results,...d.results]}:d)
    }catch(e){if(n===seq.current){setResult(null);setMsg(message(e))}}finally{if(n===seq.current)setBusy(false)}
  }
  function invalidate(){++seq.current;setResult(null);setBusy(false);setMsg('');if(scrollRef.current)scrollRef.current.scrollTop=0}
  return <section className="text-[13px] py-1 space-y-2"><button className="text-[12.5px] font-medium text-[var(--accent-ink)] hover:underline" type="button" aria-expanded={open} onClick={()=>void show()}>{open?'收起本机笔记':'查我的笔记'} · {purposeNames[purpose]}</button>
    {open&&<div ref={scrollRef} className="space-y-2.5 max-h-56 overflow-y-auto vera-scroll pr-1 rounded-xl border border-[var(--line)] bg-[var(--panel)]/55 p-3"><p className="text-[12px] text-[var(--muted)] leading-relaxed">只查你为此用途授权的本机目录。本次检索不会发送给模型。笔记不等于本场原话或独立查证。</p>
      {!!vaults.length&&<div className="flex flex-wrap items-center gap-2"><label className="inline-flex items-center gap-1.5 text-[12.5px] text-[var(--body-ink)]">笔记库 <select className={select} value={vid} onChange={e=>{invalidate();setVid(e.target.value)}}>{vaults.map(v=><option key={v.id} value={v.id}>{v.name} · {v.id.slice(-6)}</option>)}</select></label>
      <label className="inline-flex items-center gap-1.5 text-[12.5px] text-[var(--body-ink)]">笔记关键词 <input className={input} maxLength={128} value={q} onChange={e=>{invalidate();setQ(e.target.value)}}/></label>
      <button className={btn} disabled={busy||!q.trim()} onClick={()=>void search()}>仅本次检索</button></div>}
      {result&&<div className="space-y-2"><p className="text-[12px] text-[var(--muted)]">{result.source} · {typeof result.total==='number'?'去重后匹配 '+result.total+' 项':'已取得 '+result.results.length+' 个匹配片段'}{result.ignored?' · 跳过 '+result.ignored+' 份无法读取的资料':''}</p><LookupResultsList results={result.results} scrollRef={scrollRef} resetKey={`${vid}:${q}`}/>
      {result.next_cursor!=null&&<button className={btn} disabled={busy} onClick={()=>void search(true)}>继续查看匹配</button>}{meetingId&&<VaultModelConsent key={vid+':'+q+':'+result.results.length} api={api} mid={meetingId} vid={vid} purpose={purpose} rows={result.results} lookup={q}/>}</div>}{msg&&<p role="status" className="text-[12px] text-[var(--muted)]">{msg}</p>}
    </div>}</section>
}
