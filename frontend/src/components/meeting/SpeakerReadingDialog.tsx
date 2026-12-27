import {useCallback,useDeferredValue,useEffect,useLayoutEffect,useMemo,useRef,useState} from 'react'
import {useVirtualWindow} from '../../hooks/useVirtualWindow'
import { useVirtualTextRows } from '../../hooks/useVirtualTextRows'

export type ReadingBlock={kind:'speech'|'note'|'review';name?:string;label?:string;time?:string;paragraphs:{ordinal:number;text:string}[]}
export type NamedDoc={title:string;sha256:string;filename:string;authorization_version:number;blocks:ReadingBlock[];notice:string}
type FlatRow={ordinal:number;text:string;blockLabel:string;blockTime?:string;isBlockStart:boolean;isBlockEnd:boolean}
const secondary='mac-btn-secondary !h-8 !px-3 text-xs'
const fold=(text:string)=>text.normalize('NFKC').toLowerCase()
function label(b:ReadingBlock){return b.kind==='speech'?(b.name||'未署名'):(b.label||(b.kind==='note'?'文字补充':'待核对'))}

export type ReadingAnchor = { ordinal: number; top: number }

// Keep only numeric coordinates outside the authorized dialog. Pixel offsets
// alone drift when the virtual window measures rows above the current page.
function visibleAnchor(area: HTMLDivElement | null): ReadingAnchor | undefined {
  if (!area?.scrollTop) return
  const view = area.getBoundingClientRect()
  for (const line of area.querySelectorAll<HTMLElement>('[data-reading-line]')) {
    const rect = line.getBoundingClientRect()
    if (rect.height > 0 && rect.bottom > view.top && rect.top < view.bottom) {
      return { ordinal: Number(line.dataset.readingLine), top: rect.top - view.top }
    }
  }
}

function alignAnchor(area: HTMLDivElement, anchor: ReadingAnchor) {
  const line = area.querySelector<HTMLElement>(`[data-reading-line="${anchor.ordinal}"]`)
  if (!line) return
  const rect = line.getBoundingClientRect()
  if (rect.height > 0) {
    // After a width change, a previously long paragraph can be shorter.
    const top = Math.max(1 - rect.height, anchor.top)
    area.scrollTop += rect.top - area.getBoundingClientRect().top - top
  }
}

export function SpeakerReadingDialog({ doc, startAt, startAnchor, close, unavailable }: {
  doc: NamedDoc
  startAt: number
  startAnchor?: ReadingAnchor
  close: (position: number, anchor?: ReadingAnchor) => void
  unavailable: () => void
}) {
  const dialog=useRef<HTMLDialogElement>(null), area=useRef<HTMLDivElement>(null), listRef=useRef<HTMLDivElement>(null), search=useRef<HTMLInputElement>(null)
  const [input,setInput]=useState(''),[index,setIndex]=useState(0)
  const [canScroll,setCanScroll]=useState(true)
  const deferredInput=useDeferredValue(input)
  const origin = useRef<{ offset: number; anchor?: ReadingAnchor }>({ offset: 0 })
  const [restore, setRestore] = useState(startAnchor)

  const {rows,ordinalToIndex}=useMemo(()=>{
    const flat:FlatRow[]=[]
    const map=new Map<number,number>()
    for(let bi=0;bi<doc.blocks.length;bi++){
      const b=doc.blocks[bi], blkLabel=label(b), paras=b.paragraphs
      for(let pi=0;pi<paras.length;pi++){
        const p=paras[pi]
        map.set(p.ordinal,flat.length)
        flat.push({ordinal:p.ordinal,text:p.text,blockLabel:blkLabel,blockTime:b.time,isBlockStart:pi===0,isBlockEnd:pi===paras.length-1})
      }
    }
    return {rows:flat,ordinalToIndex:map}
  },[doc])

  // Lazily build NFKC-folded search index only when the user actually enters a query.
  const foldedCacheRef=useRef<{doc:NamedDoc;lines:{n:number;t:string}[]}|null>(null)
  const words=fold(input.trim())
  const deferredWords=fold(deferredInput.trim())
  const hasWords=Boolean(words)
  const searchPending=hasWords&&deferredWords!==words
  const searchReady=hasWords&&deferredWords===words
  const hits=useMemo(()=>{
    if(!hasWords||!deferredWords)return []
    if(foldedCacheRef.current?.doc!==doc){
      const lines=new Array<{n:number;t:string}>(rows.length)
      for(let i=0;i<rows.length;i++){
        const r=rows[i]
        lines[i]={n:r.ordinal,t:fold(r.blockLabel+' '+(r.blockTime||'')+' '+r.text)}
      }
      foldedCacheRef.current={doc,lines}
    }
    const lines=foldedCacheRef.current.lines
    const out:number[]=[]
    for(let i=0;i<lines.length;i++){
      if(lines[i].t.includes(deferredWords))out.push(lines[i].n)
    }
    return out
  },[doc,rows,hasWords,deferredWords])

  const matches=useMemo(()=>searchReady?new Set(hits):new Set<number>(),[searchReady,hits])
  const safeIndex=hits.length?Math.min(index,hits.length-1):0
  const active=searchReady?hits[safeIndex]:undefined
  const targetLine = active ?? restore?.ordinal
  const locateIndex = targetLine === undefined ? null : ordinalToIndex.get(targetLine) ?? null
  const locateKey=active!==undefined?`${deferredWords}:${safeIndex}:${active}`:restore ? `restore:${restore.ordinal}` : null

  const getItemKey=useCallback((i:number)=>String(rows[i]?.ordinal??i),[rows])
  const virtual=useVirtualWindow({
    count:canScroll?rows.length:0,
    estimateSize:88,
    scrollRef:area,
    listRef,
    overscan:8,
    threshold:80,
    resetKey:doc.sha256,
    resetScroll:false,
    measureVariable:true,
    getItemKey,
    locateIndex,
    locateKey,
    locateAlign: restore ? 'start' : 'center',
  })
  const isVirtualized=canScroll&&virtual.isVirtualized
  const rowClass = (index: number) => rows[index].isBlockEnd ? 'flow-root pb-5' : 'flow-root'
  const renderParagraph = (index: number) => {
    const row = rows[index]
    return <>
      {row.isBlockStart && <div className="flex flex-wrap items-baseline gap-3">
        <h3 className="font-semibold text-[var(--accent-ink)]">{row.blockLabel}</h3>
        {row.blockTime && <span className="tabular-nums text-xs text-[var(--muted)]">{row.blockTime}</span>}
      </div>}
      <p data-reading-line={row.ordinal} data-match={matches.has(row.ordinal) || undefined}
        data-active={active === row.ordinal || undefined} className="mt-1 whitespace-pre-wrap break-words text-base leading-7 text-[var(--body-ink)]">{row.text}</p>
    </>
  }
  const virtualRows = useVirtualTextRows({
    rootRef: listRef,
    version: doc.sha256,
    count: rows.length,
    virtual,
    keyAt: getItemKey,
    classAt: rowClass,
    renderAt: renderParagraph,
  })
  const scrollToIndexRef=useRef(virtual.scrollToIndex)
  scrollToIndexRef.current=virtual.scrollToIndex
  const lastRefinedLocateKeyRef=useRef<string|null>(null)

  const fail=useRef(unavailable);fail.current=unavailable
  useLayoutEffect(()=>{
    const d=dialog.current
    if(!d?.showModal){fail.current();return}
    try{d.showModal()}catch{fail.current();return}
    const el=area.current
    if(el){
      if(typeof window!=='undefined'&&typeof window.getComputedStyle==='function'){
        const oy=window.getComputedStyle(el).overflowY
        if(oy==='visible'||oy==='clip')setCanScroll(false)
      }
      if(!startAnchor && startAt>0){
        el.scrollTop=startAt
        el.dispatchEvent(new Event('scroll'))
      }
    }
    return ()=>{if(d.open)d.close()}
  },[])
  useLayoutEffect(()=>{
    if (restore && area.current) alignAnchor(area.current, restore)
  }, [restore, virtual.totalHeight])
  function releaseAnchor() {
    if (!restore) return
    // A browser can adjust scrollTop as spacers change while keeping the
    // text stationary. Only release when the reader moves away from that text.
    const current = visibleAnchor(area.current)
    if (current?.ordinal !== restore.ordinal || Math.abs(current.top - restore.top) > 1) {
      setRestore(undefined)
    }
  }
  useLayoutEffect(()=>{
    if(isVirtualized||!active||!area.current)return
    const el=area.current.querySelector<HTMLElement>('[data-reading-line="'+active+'"]')
    if(el){
      const a=area.current.getBoundingClientRect(),b=el.getBoundingClientRect()
      if(b.top<a.top+12||b.bottom>a.bottom-12){
        area.current.scrollTop+=b.top-a.top-20
      }
    }
  },[active,locateKey,isVirtualized])
  // Two-phase convergent locate for virtualized variable-height paragraphs:
  // Phase 1 mounts the window around locateIndex; Phase 2 refines after ResizeObserver
  // updates the Fenwick tree without dispatching a synchronous scroll against estimates.
  useEffect(()=>{
    if(!locateKey||locateIndex===null||active===undefined){
      lastRefinedLocateKeyRef.current=null
      return
    }
    if(!isVirtualized||lastRefinedLocateKeyRef.current===locateKey||!area.current)return
    let cancelled=false
    let innerRafId:number|null=null
    const scheduleRaf=(fn:()=>void)=>
      typeof requestAnimationFrame==='function'
        ?requestAnimationFrame(fn)
        :window.setTimeout(fn,0)
    const cancelRaf=(id:number)=>{
      if(typeof cancelAnimationFrame==='function')cancelAnimationFrame(id)
      else clearTimeout(id)
    }
    const refine=()=>{
      if(cancelled||lastRefinedLocateKeyRef.current===locateKey)return
      const container=area.current
      if(!container)return
      scrollToIndexRef.current(locateIndex,{align:'center',sync:false})
      const target=container.querySelector<HTMLElement>('[data-reading-line="'+active+'"]')
      if(target){
        target.scrollIntoView?.({behavior:'auto',block:'center'})
        lastRefinedLocateKeyRef.current=locateKey
      }
    }
    const outerRafId=scheduleRaf(()=>{
      if(cancelled)return
      innerRafId=scheduleRaf(refine)
    })
    return ()=>{
      cancelled=true
      cancelRaf(outerRafId)
      if(innerRafId!==null)cancelRaf(innerRafId)
    }
  },[locateKey,locateIndex,active,isVirtualized])
  function change(v:string){
    if (!words && v.trim()) {
      origin.current = { offset: area.current?.scrollTop ?? 0, anchor: visibleAnchor(area.current) }
      setRestore(undefined)
    }
    if (words && !v.trim() && area.current) {
      const { offset, anchor } = origin.current
      setRestore(anchor)
      if (!anchor) {
        area.current.scrollTop = offset
        area.current.dispatchEvent(new Event('scroll'))
      }
    }
    setInput(v);setIndex(0)
  }
  function jump(delta:number){if(searchPending||!hits.length)return;setIndex(i=>(i+delta+hits.length)%hits.length)}
  const leave = () => {
    const offset = area.current?.scrollTop ?? 0
    const anchor = visibleAnchor(area.current)
    if (anchor) close(offset, anchor)
    else close(offset)
  }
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
          {words&&<><span role="status" className="text-[var(--muted)]">{searchPending?'正在查找…':hits.length?'第 '+(safeIndex+1)+' / '+hits.length+' 段':'未找到匹配段落'}</span>
            <button type="button" className={secondary} disabled={searchPending||hits.length<2} onClick={()=>jump(-1)}>上一段</button>
            <button type="button" className={secondary} disabled={searchPending||hits.length<2} onClick={()=>jump(1)}>下一段</button></>}
        </div>
      </header>
      <div ref={virtual.scrollRef} onScroll={restore ? releaseAnchor : undefined} role="region" aria-label="实名稿正文" tabIndex={0} className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
        <div className="mx-auto max-w-[45rem] px-5 py-5 sm:px-8">
          <p className="mb-6 border-l-2 border-[var(--accent)] pl-3 text-sm leading-6 text-[var(--muted)]">{doc.notice}</p>
          <div ref={listRef}>
            {virtualRows ?? rows.map((row, index) => (
              <div key={row.ordinal} className={rowClass(index)}>{renderParagraph(index)}</div>
            ))}
          </div>
        </div>
      </div>
    </article>
  </dialog>
}
