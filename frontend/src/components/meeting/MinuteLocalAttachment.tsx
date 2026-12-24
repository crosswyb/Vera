import {useEffect,useRef,useState} from 'react'
import type {LocalApi} from './LocalMeetingMaterials'
import {btn} from '../../lib/vaultTypes'
type Fragment={chunk_id:string;locator_label:string;text:string}
export function MinuteLocalAttachment({api,base,locator}:{api:LocalApi;base:string;locator:{doc_id:string;chunk_id:string}}){
  const [open,setOpen]=useState(false),[text,setText]=useState<Fragment|null>(null),[error,setError]=useState('')
  const seq=useRef(0), pending=useRef<AbortController|null>(null)
  function clear(){++seq.current;pending.current?.abort();setOpen(false);setText(null);setError('')}
  useEffect(()=>{
    let ch:BroadcastChannel|undefined
    try{ch=new BroadcastChannel('vera:materials:'+decodeURIComponent(base.split('/').pop()??''));ch.onmessage=clear}catch{/* Private browsing can omit BroadcastChannel. */}
    const hidden=()=>{if(document.hidden)clear()}
    window.addEventListener('blur',clear);document.addEventListener('visibilitychange',hidden)
    return()=>{++seq.current;pending.current?.abort();ch?.close();window.removeEventListener('blur',clear);document.removeEventListener('visibilitychange',hidden)}
  },[base,locator.doc_id,locator.chunk_id])
  useEffect(()=>{
    if(!text)return
    const guard=seq.current,ctrl=new AbortController();let checking=false
    function deny(){if(guard!==seq.current||ctrl.signal.aborted)return;clear();setError('已无法核对资料权限，已清除预览。')}
    const timer=setInterval(async()=>{if(checking||document.hidden)return;checking=true
      try{const list=await api<{references:{doc_id:string}[]}>(base+'/references',{fresh:true,signal:ctrl.signal})
        if(!list.references.some(d=>d.doc_id===locator.doc_id))deny()
      }catch{deny()}finally{checking=false}},1500)
    return()=>{ctrl.abort();clearInterval(timer)}
  },[api,base,locator.doc_id,text])
  async function show(){
    if(open){clear();return}
    setOpen(true);setText(null);setError('')
    const ctrl=new AbortController();pending.current=ctrl;const n=++seq.current
    try{const d=await api<{chunks:Fragment[]}>(base+'/references/'+encodeURIComponent(locator.doc_id)+'/chunks/'+encodeURIComponent(locator.chunk_id),{fresh:true,signal:ctrl.signal})
      if(n!==seq.current||ctrl.signal.aborted)return
      const result=d.chunks.find(x=>x.chunk_id===locator.chunk_id)
      if(!result||!result.text?.trim())throw new Error('仅展示当前获准的精确片段。')
      setText(result)
    }catch{if(n===seq.current){setText(null);setOpen(false);setError('本机资料不可用、已撤权或原位置已变；没有沿用旧文。')}}
  }
  return <div><p className="text-xs text-[var(--muted)]">本机附件，不是会议原话或独立查证依据。仅本人查看，不加入问答、模型或同步。</p>
    <button className={btn} aria-expanded={open} onClick={()=>void show()}>{open?'关闭附件原文':'查看已登记的本机附件位置'}</button>
    {text&&<blockquote className="my-2 whitespace-pre-wrap"><small>{text.locator_label} · 本机附件</small><p>{text.text}</p></blockquote>}
    {error&&<p role="status">{error}</p>}</div>
}
