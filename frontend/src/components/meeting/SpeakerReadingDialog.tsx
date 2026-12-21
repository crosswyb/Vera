import {useLayoutEffect,useMemo,useRef,useState} from 'react'

export type ReadingBlock={kind:'speech'|'note'|'review';name?:string;label?:string;time?:string;paragraphs:{ordinal:number;text:string}[]}
export type NamedDoc={title:string;sha256:string;filename:string;authorization_version:number;blocks:ReadingBlock[];notice:string}
const secondary='mac-btn-secondary !h-8 !px-3 text-xs'
const fold=(text:string)=>text.normalize('NFKC').toLowerCase()
function label(b:ReadingBlock){return b.kind==='speech'?(b.name||'未署名'):(b.label||(b.kind==='note'?'文字补充':'待核对'))}

// All names, search text and matches live only in this mounted, authorized native dialog.
// Only an in-memory scroll offset goes back to the caller. No navigation, HTML reader or external search.
export function SpeakerReadingDialog({doc,startAt,close,unavailable}:{doc:NamedDoc;startAt:number;close:(position:number)=>void;unavailable:()=>void}) {
  const dialog=useRef<HTMLDialogElement>(null), area=useRef<HTMLDivElement>(null), search=useRef<HTMLInputElement>(null)
  const [input,setInput]=useState(''),[index,setIndex]=useState(0)
  const origin=useRef(0)
  const words=fold(input.trim()), lines=useMemo(()=>doc.blocks.flatMap(b=>b.paragraphs.map(p=>({n:p.ordinal,t:fold(label(b)+' '+(b.time||'')+' '+p.text)}))),[doc])
  const hits=useMemo(()=>words?lines.filter(p=>p.t.includes(words)).map(p=>p.n):[],[lines,words])
  const matches=useMemo(()=>new Set(hits),[hits]),active=hits[index]
  const fail=useRef(unavailable);fail.current=unavailable
  useLayoutEffect(()=>{
    const d=dialog.current
    if(!d?.showModal){fail.current();return}
    try{d.showModal()}catch{fail.current();return}
    if(area.current)area.current.scrollTop=startAt
    return ()=>{if(d.open)d.close()}
  },[])
  useLayoutEffect(()=>{
    if(!active||!area.current)return
    const el=area.current.querySelector<HTMLElement>('[data-reading-line="'+active+'"]')
    if(el){const a=area.current.getBoundingClientRect(),b=el.getBoundingClientRect()
      if(b.top<a.top+12||b.bottom>a.bottom-12)area.current.scrollTop+=b.top-a.top-20}
  },[active])
  function change(v:string){
    if(!words&&v.trim())origin.current=area.current?.scrollTop||0
    if(words&&!v.trim()&&area.current)area.current.scrollTop=origin.current
    setInput(v);setIndex(0)
  }
  function jump(delta:number){if(hits.length)setIndex(i=>(i+delta+hits.length)%hits.length)}
  const leave=()=>close(area.current?.scrollTop||0)
  return <dialog ref={dialog} className="vera-named-reader" aria-label="本场实名稿阅读窗口"
    onCancel={e=>{e.preventDefault();leave()}} onKeyDown={e=>{
      if(e.nativeEvent.isComposing)return
      if(e.key==='Escape'){e.preventDefault();e.stopPropagation();leave()}
      if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='f'){e.preventDefault();e.stopPropagation();search.current?.focus();search.current?.select()}
    }}>
    <article aria-label="本场受管实名阅读稿" className="flex h-full flex-col">
      <header className="border-b border-[var(--line)] px-5 py-3 sm:px-8">
        <div className="flex items-start justify-between gap-4">
          <div className="min-w-0"><p className="text-xs font-medium text-[var(--accent-ink)]">会议文件 · 仅限本机</p>
            <h2 className="mt-1 break-words text-xl font-semibold leading-snug">{doc.title}</h2></div>
          <button type="button" className={secondary} onClick={leave}>关闭实名稿</button>
        </div>
        <div className="mt-3 flex flex-wrap items-center gap-2 text-xs">
          <input ref={search} type="search" aria-label="在实名稿内查找" placeholder="查找称呼或原话" autoComplete="off" spellCheck={false} maxLength={120}
            className="min-w-24 max-w-72 flex-1 rounded-md border border-[var(--border)] bg-[var(--field)] px-3 py-1.5 text-sm"
            value={input} onChange={e=>change(e.target.value)} onKeyDown={e=>{
              if(e.key==='Enter'&&!e.nativeEvent.isComposing){e.preventDefault();jump(e.shiftKey?-1:1)}
            }}/>
          {words&&<><span role="status" className="text-[var(--muted)]">{hits.length?'第 '+(index+1)+' / '+hits.length+' 段':'未找到匹配段落'}</span>
            <button type="button" className={secondary} disabled={hits.length<2} onClick={()=>jump(-1)}>上一段</button>
            <button type="button" className={secondary} disabled={hits.length<2} onClick={()=>jump(1)}>下一段</button></>}
        </div>
      </header>
      <div ref={area} role="region" aria-label="实名稿正文" tabIndex={0} className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
        <div className="mx-auto max-w-[45rem] px-5 py-5 sm:px-8">
          <p className="mb-6 border-l-2 border-[var(--accent)] pl-3 text-sm leading-6 text-[var(--muted)]">{doc.notice}</p>
          {doc.blocks.map((b,i)=><section key={i} className="mb-5">
            <div className="flex flex-wrap items-baseline gap-3"><h3 className="font-semibold text-[var(--accent-ink)]">{label(b)}</h3>
              {b.time&&<span className="tabular-nums text-xs text-[var(--muted)]">{b.time}</span>}</div>
            {b.paragraphs.map(p=><p key={p.ordinal} data-reading-line={p.ordinal} data-match={matches.has(p.ordinal)||undefined}
              data-active={active===p.ordinal||undefined} className="mt-1 whitespace-pre-wrap break-words text-base leading-7 text-[var(--body-ink)]">{p.text}</p>)}
          </section>)}
        </div>
      </div>
    </article>
  </dialog>
}
