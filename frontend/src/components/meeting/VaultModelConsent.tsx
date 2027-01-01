import {useEffect,useRef,useState} from 'react'
import {btn,input,message,purposeNames,type VaultApi} from '../../lib/vaultTypes'
export interface VaultSnippet {path:string;line:number;text:string;source:string;vault_lineage?:{block_id?:string}}
interface Preview {ticket:string;recipient:{name:string;endpoint:string;provider?:string};purpose:string;question:string;selected:{path:string;line:number;text:string}[];expires_in:number}
/** No model traffic occurs unless the owner sees the resolved destination and explicitly confirms this payload. */
export function VaultModelConsent({api,mid,vid,purpose,rows,lookup}:{api:VaultApi;mid:string;vid:string;purpose:string;rows:VaultSnippet[];lookup:string}){
  const [open,setOpen]=useState(false),[question,setQuestion]=useState(lookup),[ids,setIds]=useState<string[]>([]),[preview,setPreview]=useState<Preview|null>(null),[busy,setBusy]=useState(false),[err,setErr]=useState(''),[answer,setAnswer]=useState('')
  const sequence=useRef(0),busyRef=useRef(false)
  const url='/live/v2/meetings/'+encodeURIComponent(mid)+'/vaults/'+encodeURIComponent(vid)+'/model-'
  function reset(){++sequence.current;busyRef.current=false;setBusy(false);setPreview(null);setAnswer('');setErr('')}
  useEffect(()=>()=>{++sequence.current},[])
  useEffect(()=>{if(!preview)return;const timer=setTimeout(()=>{setPreview(null);setErr('确认已过期；请重新预览。')},Math.max(1,Math.min(300,preview.expires_in))*1000);return()=>clearTimeout(timer)},[preview])
  async function submit(send:boolean){
    if(busyRef.current||!ids.length||!question.trim()||send&&!preview)return
    busyRef.current=true;setBusy(true);setErr('');const n=++sequence.current
    try{
      if(send){const ticket=preview!.ticket;setPreview(null)
        const out=await api<{text:string;kind:string}>(url+'send',{method:'POST',body:{ticket,consent:true}})
        if(n===sequence.current){if(out.kind!=='vault_derived'||!out.text)throw new Error('没有可核验的笔记派生回答。');setAnswer(out.text);setIds([])}
      }else{const selection=rows.filter(r=>!!r.vault_lineage?.block_id&&ids.includes(r.vault_lineage.block_id)).map(r=>({path:r.path,line:r.line,block_id:r.vault_lineage!.block_id!}))
        const r=await api<Preview>(url+'preview',{method:'POST',body:{purpose,selection,question:question.trim()}})
        if(n===sequence.current){if(!r.ticket||!r.recipient?.endpoint||!r.selected?.length||r.purpose!==purpose||r.question.trim()!==question.trim())throw new Error('无法核对实际接收方和内容；没有发送。');setPreview(r)}}
    }catch(e){if(n===sequence.current){setPreview(null);setErr(message(e))}}finally{if(n===sequence.current){busyRef.current=false;setBusy(false)}}
  }
  if(!rows.some(r=>r.vault_lineage?.block_id))return null
  return <div className="space-y-2"><button type="button" className={btn} aria-expanded={open} onClick={()=>{reset();setOpen(!open);setIds([])}}>{open?'退出模型处理':'另行选择笔记片段交给模型…'}</button>{open&&<div className="space-y-2">
    <p>本机结果不必外发。若确实需要模型，只发送本次选中的问题和片段，下一问不继承。已发出的数据无法撤回。</p>
    {rows.filter(r=>r.vault_lineage?.block_id).map((r,i)=>{const id=r.vault_lineage!.block_id!;return <label key={id+i} className="block"><input type="checkbox" checked={ids.includes(id)} disabled={busy||(!ids.includes(id)&&ids.length>=5)} onChange={e=>{reset();setIds(e.target.checked?[...ids,id]:ids.filter(x=>x!==id))}}/> {r.path} · 第 {r.line} 行：{r.text}</label>})}
    <label className="block">发给模型的问题 <input className={input} maxLength={1000} value={question} disabled={busy} onChange={e=>{reset();setQuestion(e.target.value)}}/></label>
    <button className={btn} disabled={!ids.length||!question.trim()||busy} onClick={()=>void submit(false)}>先核对将发给谁及具体内容</button>
    {preview&&<div className="space-y-1.5 rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3 text-[12.5px]"><strong>{preview.recipient.name} · {purposeNames[preview.purpose]??'本次处理'}</strong><p className="break-all text-[12px] text-[var(--muted)]">完整目标：{preview.recipient.endpoint}{preview.recipient.provider?' · 供应商：'+preview.recipient.provider:''}</p><p>问题：{preview.question}</p><p className="text-[12px] text-[var(--muted)]">片段来自以下文件；文件名、路径和整场会议不会发送。用途和所列正文将发送。</p>{preview.selected.map((r,i)=><blockquote key={i} className="rounded-lg bg-[var(--panel)] px-2.5 py-1.5"><div className="text-[11.5px] text-[var(--muted)]">{r.path} · 第 {r.line} 行</div><p className="whitespace-pre-wrap">{r.text}</p></blockquote>)}
      <div className="flex flex-wrap gap-2 pt-1"><button className={btn} disabled={busy} onClick={()=>void submit(true)}>同意仅这一次发送到上述目标</button> <button className={btn} onClick={()=>{reset();setIds([])}}>取消，不发送</button></div></div>}
    {answer&&<div><strong>本次笔记派生回答 · 非独立证据</strong><p className="whitespace-pre-wrap">{answer}</p></div>}{err&&<p role="alert">{err}</p>}
  </div>}</div>
}
