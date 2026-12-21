import { useLayoutEffect, useRef, useState } from 'react'
import type { LocalApi } from './LocalMeetingMaterials'

type Props = { api: LocalApi; route: string; version: number; current: () => boolean }
type Block = { kind:'speech'|'note'|'review'; name?:string; label?:string; time?:string; paragraphs:{ordinal:number;text:string}[] }
type Doc = {title:string; sha256:string; filename:string; authorization_version:number; blocks:Block[]; notice:string}
const filenameFormat = /^[a-f0-9]{32}\.html$/
const button = 'mac-btn-secondary !h-auto min-h-[26px] !px-2.5 py-1 text-xs'

function usable(doc:Doc, filename:string, version:number) {
  if (!doc || typeof doc.title!=='string' || !doc.title || typeof doc.notice!=='string' ||
      !/^[a-f0-9]{64}$/.test(doc.sha256) || doc.authorization_version!==version || doc.filename!==filename ||
      !Array.isArray(doc.blocks) || !doc.blocks.length) return false
  let n=0
  return doc.blocks.every(b => b && (b.kind==='speech'||b.kind==='note'||b.kind==='review') &&
    (b.name===undefined||b.kind==='speech'&&typeof b.name==='string') &&
    (b.label===undefined||typeof b.label==='string') && (b.time===undefined||typeof b.time==='string') &&
    Array.isArray(b.paragraphs) && b.paragraphs.length && b.paragraphs.every(p=>p && p.ordinal===++n && typeof p.text==='string'))
}

// Only go through the fixed JSON route. Never navigate to, execute, transform or embed the saved HTML.
export function SpeakerReadingPreview({api,route,version,current}:Props) {
  const [doc,setDoc]=useState<Doc|null>(null)
  const [loading,setLoading]=useState(false)
  const [notice,setNotice]=useState('')
  const pending=useRef<AbortController|null>(null)
  const last=useRef<Doc|null>(null)
  const active=useRef(true)
  const generation=useRef(0)
  const scope=useRef(current); scope.current=current
  function clear(message='') {
    generation.current++; pending.current?.abort(); pending.current=null; last.current=null
    if(active.current){setLoading(false);setDoc(null);setNotice(message)}
  }
  useLayoutEffect(()=>{
    active.current=true
    const blurred=()=>clear()
    const hidden=()=>{if(document.hidden)clear()}
    const escape=(e:KeyboardEvent)=>{if(e.key==='Escape'&&!e.isComposing)clear()}
    window.addEventListener('blur',blurred);document.addEventListener('visibilitychange',hidden);document.addEventListener('keydown',escape)
    return ()=>{active.current=false;clear();window.removeEventListener('blur',blurred);document.removeEventListener('visibilitychange',hidden);document.removeEventListener('keydown',escape)}
  },[route,version])
  async function read(checkOnly=false) {
    if(!scope.current() || version<=0 || document.hidden){clear();return}
    if(pending.current)return
    const c=new AbortController(), id=generation.current
    pending.current=c
    const valid=()=>active.current&&!c.signal.aborted&&id===generation.current&&scope.current()&&!document.hidden
    const opts={fresh:true,signal:c.signal,isCurrent:valid}
    if(!checkOnly){setNotice('');setLoading(true)}
    const timeout=window.setTimeout(()=>{if(pending.current===c)clear('核对超时，已关闭实名稿。')},4000)
    try {
      const r=await api<{state:string; ready:boolean; filename?:string; cleanup_pending:boolean}>(route,opts)
      if(!valid())return
      if(r.state!=='ready'||r.ready!==true||!r.filename||!filenameFormat.test(r.filename)) {
        clear('当前没有可阅读的有效实名稿。');return
      }
      if(checkOnly) {
        if(last.current?.filename!==r.filename)clear('稿件已更新，请重新打开。')
        return
      }
      const document=await api<Doc>(route+'/read',{...opts,method:'POST',body:{filename:r.filename,expected_authorization_version:version}})
      if(!valid())return
      if(!usable(document,r.filename,version))throw Error('invalid reading')
      last.current=document;setDoc(document)
    } catch {if(valid())clear('当前无法核对授权或文件，已关闭实名稿。')}
    finally {window.clearTimeout(timeout);if(pending.current===c){pending.current=null;if(active.current)setLoading(false)}}
  }
  useLayoutEffect(()=>{
    if(!doc)return
    const timer=window.setInterval(()=>{void read(true)},2500)
    return ()=>window.clearInterval(timer)
  },[doc,route,version])
  return <div className="space-y-2">
    {doc && scope.current() ? <article aria-label="本场受管实名阅读稿" className="max-h-80 space-y-2 overflow-y-auto rounded border border-[var(--line)] p-3">
      <div className="flex flex-wrap items-center justify-between gap-2"><h4 className="font-semibold break-words">{doc.title}</h4>
        <button className={button} onClick={()=>clear()}>关闭实名稿</button></div>
      <p className="text-[var(--muted)]">{doc.notice}</p>
      {doc.blocks.map((b,i)=><section key={i} className="space-y-1">
        <p className="font-medium">{b.kind==='speech'?(b.name || '未署名'):(b.label || (b.kind==='note'?'文字补充':'待核对'))}
          {b.time && <span className="ml-2 text-[var(--muted)]">{b.time}</span>}</p>
        {b.paragraphs.map(p=><p key={p.ordinal} className="whitespace-pre-wrap break-words">{p.text}</p>)}
      </section>)}
    </article> : <button className={button} disabled={loading||version<=0} onClick={()=>void read()}>{loading?'正在核对…':'在本机阅读实名稿'}</button>}
    {notice&& <p role="status" className="text-[var(--muted)]">{notice}</p>}
  </div>
}
