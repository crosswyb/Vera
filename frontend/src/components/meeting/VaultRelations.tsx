import { memo, useCallback, useEffect, useRef, useState } from 'react'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import { btn, input, message, select, type Vault, type VaultApi } from '../../lib/vaultTypes'

interface Choice {candidate:string;name:string;path:string;match:string;organization?:string;type?:string}
interface Binding {id:string;path:string;entity:string;scope:'meeting'|'reusable';can_rebind?:boolean;active?:boolean;relation?:string}
interface Bound {items:Binding[];reusable?:Binding[]}
type Hist = {candidate:string;title:string;path:string}
const relations = {same_topic:'同主题',continues:'延续',corrects:'修正',conflicts:'冲突'} as const

const VaultBindingList = memo(function VaultBindingList({
  items,
  reusable = false,
  canRebindFolders,
  busy,
  removeId,
  onApply,
  onChooseRepair,
  onRequestRemove,
  onConfirmRemove,
  onCancelRemove,
}: {
  items: Binding[]
  reusable?: boolean
  canRebindFolders: boolean
  busy: boolean
  removeId: string | null
  onApply: (x: Binding) => void
  onChooseRepair: (x: Binding) => void
  onRequestRemove: (x: Binding) => void
  onConfirmRemove: (x: Binding) => void
  onCancelRemove: () => void
}) {
  const getItemKey = useCallback((idx: number) => items[idx].id, [items])
  const virtual = useVirtualWindow({
    count: items.length,
    estimateSize: 64,
    itemGap: 8,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })

  if (items.length === 0) return null

  const visible = virtual.isVirtualized
    ? items.slice(virtual.startIndex, virtual.endIndex)
    : items

  const rows = visible.map((x) => {
    const isHistory = x.relation && Object.hasOwn(relations, x.relation)
    return (
      <div
        key={x.id}
        ref={virtual.isVirtualized ? virtual.getItemRef(x.id) : undefined}
        className="mt-2 space-y-1.5 rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3 py-2.5 text-[12.5px]"
      >
        <p>
          {x.entity || '已确认关系'} ·{' '}
          {isHistory
            ? relations[x.relation as keyof typeof relations]
            : x.scope === 'reusable'
              ? '可复用关系'
              : '仅本场'}
          {x.active === false ? ' · 尚未核到原文件，已暂停' : ''}
        </p>
        <p className="break-all text-xs">{x.path}</p>
        {reusable && x.active !== false && (
          <button className={btn} disabled={busy} onClick={() => onApply(x)}>
            在本场使用此关系
          </button>
        )}{' '}
        {x.can_rebind === true && !reusable && !isHistory && canRebindFolders && (
          <button className={btn} disabled={busy} onClick={() => onChooseRepair(x)}>
            重新选择原文件…
          </button>
        )}{' '}
        {!reusable && (
          <button className={btn} disabled={busy} onClick={() => onRequestRemove(x)}>
            解除此关联…
          </button>
        )}
        {removeId === x.id && (
          <div>
            <p>
              {x.scope === 'reusable'
                ? '解除可复用源后，其他会议引用此源的关系也会失效。'
                : '只解除本场选定的关联。'}
              不会删除笔记或改写历史页。
            </p>
            <button className={btn} disabled={busy} onClick={() => onConfirmRemove(x)}>
              确认解除关联
            </button>{' '}
            <button className={btn} onClick={onCancelRemove}>
              保留关联
            </button>
          </div>
        )}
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

const VaultChoiceList = memo(function VaultChoiceList({
  found,
  selectedCandidate,
  busy,
  onSelect,
}: {
  found: Choice[]
  selectedCandidate: string | null
  busy: boolean
  onSelect: (x: Choice) => void
}) {
  const getItemKey = useCallback((idx: number) => found[idx].candidate, [found])
  const virtual = useVirtualWindow({
    count: found.length,
    estimateSize: 28,
    itemGap: 4,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })
  const visible = virtual.isVirtualized
    ? found.slice(virtual.startIndex, virtual.endIndex)
    : found
  const rows = visible.map((x) => (
    <label
      key={x.candidate}
      ref={virtual.isVirtualized ? virtual.getItemRef(x.candidate) : undefined}
      className="block my-1"
    >
      <input
        type="radio"
        disabled={busy}
        checked={selectedCandidate === x.candidate}
        onChange={() => onSelect(x)}
      />{' '}
      {x.name} · {x.organization || '组织未注明'} · {x.type || '类别待核'} · {x.match}{' '}
      <span className="break-all"> {x.path}</span>
    </label>
  ))
  return (
    <fieldset>
      <legend>{found.length ? '核对名称、组织和文件位置后选择：' : '没有匹配。没有自动创建或绑定。'}</legend>
      {virtual.isVirtualized ? (
        <div ref={virtual.scrollRef} className="max-h-[320px] overflow-y-auto vera-scroll pr-1">
          <div style={{ paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }}>
            {rows}
          </div>
        </div>
      ) : (
        rows
      )}
    </fieldset>
  )
})

const VaultHistoryChoiceList = memo(function VaultHistoryChoiceList({
  history,
  selectedCandidate,
  busy,
  onSelect,
}: {
  history: Hist[]
  selectedCandidate: string | null
  busy: boolean
  onSelect: (x: Hist) => void
}) {
  const getItemKey = useCallback((idx: number) => history[idx].candidate, [history])
  const virtual = useVirtualWindow({
    count: history.length,
    estimateSize: 24,
    itemGap: 2,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })
  const visible = virtual.isVirtualized
    ? history.slice(virtual.startIndex, virtual.endIndex)
    : history
  const rows = visible.map((x) => (
    <label
      className="block"
      key={x.candidate}
      ref={virtual.isVirtualized ? virtual.getItemRef(x.candidate) : undefined}
    >
      <input
        type="radio"
        disabled={busy}
        checked={x.candidate === selectedCandidate}
        onChange={() => onSelect(x)}
      />{' '}
      {x.title} · {x.path}
    </label>
  ))
  return (
    <fieldset>
      <legend>{history.length ? '请明确选择要关联的一场' : '没有可见的匹配会议。'}</legend>
      {virtual.isVirtualized ? (
        <div ref={virtual.scrollRef} className="max-h-[320px] overflow-y-auto vera-scroll pr-1">
          <div style={{ paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }}>
            {rows}
          </div>
        </div>
      ) : (
        rows
      )}
    </fieldset>
  )
})

export function VaultRelations({api,v,mid}:{api:VaultApi;v:Vault;mid:string}){
  const [name,setName]=useState(''),[found,setFound]=useState<Choice[]|null>(null),[epoch,setEpoch]=useState(v.epoch)
  const [bound,setBound]=useState<Bound|null>(null),[busy,setBusy]=useState(false),[msg,setMsg]=useState('')
  const [scope,setScope]=useState<'meeting'|'reusable'>('meeting'),[repair,setRepair]=useState<Binding|null>(null)
  const [selected,setSelected]=useState<Choice|null>(null),[remove,setRemove]=useState<Binding|null>(null)
  const [term,setTerm]=useState(''),[history,setHistory]=useState<Hist[]|null>(null),[hist,setHist]=useState<Hist|null>(null)
  const [histEpoch,setHistEpoch]=useState(v.epoch),[relation,setRelation]=useState<''|keyof typeof relations>('')
  const seq=useRef(0),lock=useRef(false)
  const root='/live/v2/meetings/'+encodeURIComponent(mid)+'/vaults/'+encodeURIComponent(v.id)
  const b=root+'/bindings'
  const apiRef=useRef(api);apiRef.current=api
  const vaultEpochRef=useRef(v.epoch);vaultEpochRef.current=v.epoch
  const bRef=useRef(b);bRef.current=b
  useEffect(()=>()=>{++seq.current},[])
  const invalidate=useCallback(()=>{++seq.current;lock.current=false;setBusy(false);setMsg('')},[])
  const run=useCallback(async <T,>(request:()=>Promise<T>,done:(value:T)=>void)=>{
    if(lock.current)return
    const n=++seq.current;lock.current=true;setBusy(true);setMsg('')
    try{const result=await request();if(n===seq.current)done(result)}
    catch(e){if(n===seq.current){setMsg(message(e));setSelected(null);setFound(null);setHist(null);setHistory(null);setBound(null)}}
    finally{if(n===seq.current){lock.current=false;setBusy(false)}}
  },[])
  const reread=useCallback(()=>apiRef.current<Bound>(bRef.current,{fresh:true}),[])
  const chooseRepair=useCallback((x:Binding)=>{invalidate();setRepair(x);setName(x.entity);setSelected(null);setFound(null);setRemove(null)},[invalidate])
  function find(){
    if(!name.trim()||!v.match_folders.length)return
    void run(()=>api<{candidates:Choice[];epoch:number}>('/live/v2/vaults/'+encodeURIComponent(v.id)+'/entities',{method:'POST',body:{query:name.trim()}}),
        d=>{setFound(d.candidates);setSelected(null);setEpoch(d.epoch)})
  }
  function bind(){
    if(!selected||!v.match_folders.length)return
    const body={query:name.trim(),candidate:selected.candidate,expected_epoch:epoch}
    const url=repair?b+'/'+encodeURIComponent(repair.id)+'/rebind':b
    void run(async()=>{await api(url,{method:'POST',body:repair?{...body,confirmed:true}:{...body,scope}});return reread()},d=>{
      setBound(d);setMsg(repair?'已核对并重新绑定。原笔记没有被修改。':scope==='reusable'?'已登记可复用关系。打开别的会议时可明确选择使用。':'已为本场建立关联。不会修改目标页。')
      setFound(null);setRepair(null);setSelected(null);setScope('meeting')
    })
  }
  const drop=useCallback((x:Binding)=>{
    void run(async()=>{await apiRef.current(bRef.current+'/'+encodeURIComponent(x.id),{method:'DELETE',body:{}});return reread()},d=>{
      setBound(d);setRemove(null);setMsg('已解除所选关联，没有删除或修改笔记文件。')
    })
  },[run,reread])
  const apply=useCallback((x:Binding)=>{void run(async()=>{await apiRef.current(bRef.current+'/'+encodeURIComponent(x.id)+'/apply',{method:'POST',body:{expected_epoch:vaultEpochRef.current}});return reread()},d=>{setBound(d);setMsg('已将选择的既有关系用于本场，不代表其他会议也使用。')})},[run,reread])
  const requestRemove=useCallback((x:Binding)=>{setRemove(x);setRepair(null)},[])
  const cancelRemove=useCallback(()=>{setRemove(null)},[])
  const selectChoice=useCallback((x:Choice)=>{setSelected(x)},[])
  const selectHist=useCallback((x:Hist)=>{setHist(x);setRelation('')},[])
  function findHistory(){if(term.trim())void run(()=>api<{candidates:Hist[];epoch:number}>(root+'/history?'+new URLSearchParams({query:term.trim()}),{fresh:true}),d=>{setHistory(d.candidates);setHistEpoch(d.epoch);setHist(null);setRelation('')})}
  function bindHistory(){if(!hist||!relation)return;void run(async()=>{await api(root+'/history',{method:'POST',body:{candidate:hist.candidate,relation,expected_epoch:histEpoch}});return reread()},d=>{setBound(d);setHistory(null);setHist(null);setRelation('');setMsg('已关联所选历史会议与关系类型；未修改历史页。')})}
  const canRebindFolders = !!v.match_folders.length
  return <details className="space-y-2.5 text-[13px] text-[var(--body-ink)]"><summary className="cursor-pointer font-medium text-[var(--body-ink)] hover:text-[var(--text)]">关联客户、人物、项目或主题</summary>
    {!v.match_folders.length?<p className="text-[12px] text-[var(--muted)]">未授权目录匹配。写入许可不等于读取许可。</p>:<>
      {repair&&<p className="text-[12.5px]">正在核对原文件：{repair.path}。可以用原文件的别名或新名称查找；即使同名也不会自动改绑。 <button className={btn} disabled={busy} onClick={()=>{invalidate();setRepair(null);setSelected(null);setFound(null)}}>取消改绑</button></p>}
      <div className="flex flex-wrap items-center gap-2">
        <label className="inline-flex items-center gap-1.5 text-[12.5px]">要关联的名称 <input className={input} value={name} disabled={busy} maxLength={160} onChange={e=>{invalidate();setName(e.target.value);setFound(null);setSelected(null)}}/></label>
        <button className={btn} disabled={!name.trim()||busy} onClick={find}>查找获准目录</button>
      </div>
      {found&&<VaultChoiceList found={found} selectedCandidate={selected?.candidate??null} busy={busy} onSelect={selectChoice}/>}
      {selected&&<div className="space-y-1.5">{!repair&&<label className="inline-flex items-center gap-1.5 text-[12.5px]">应用范围 <select className={select} value={scope} disabled={busy} onChange={e=>setScope(e.target.value as typeof scope)}><option value="meeting">仅本场（默认）</option><option value="reusable">保存为可在其他会议复用的关系</option></select></label>}
        <p className="text-[12px] text-[var(--muted)]">已选：{selected.path}。{repair?'请确认这就是之前绑定的文件。':'不会修改这个页面。'}</p><button className={btn} disabled={busy} onClick={bind}>{repair?'确认是原文件并重新绑定':scope==='meeting'?'仅本场关联此页':'确认保存可复用关系'}</button></div>}
    </>}
    <button className={btn} disabled={busy} onClick={()=>void run(reread,d=>{setBound(d);setRemove(null)})}>查看本场及可复用关联</button>
    {bound&&<><h5 className="text-[12.5px] font-semibold text-[var(--text)] pt-1">本场正在使用或已暂停的关联</h5><VaultBindingList items={bound.items} canRebindFolders={canRebindFolders} busy={busy} removeId={remove?.id??null} onApply={apply} onChooseRepair={chooseRepair} onRequestRemove={requestRemove} onConfirmRemove={drop} onCancelRemove={cancelRemove}/>{!bound.items.length&&<p className="text-[12px] text-[var(--muted)]">目前没有本场关联。</p>}{!!bound.reusable?.length&&<><h5 className="text-[12.5px] font-semibold text-[var(--text)] pt-1">可在本场选用的既有关系</h5><VaultBindingList items={bound.reusable} reusable canRebindFolders={canRebindFolders} busy={busy} removeId={remove?.id??null} onApply={apply} onChooseRepair={chooseRepair} onRequestRemove={requestRemove} onConfirmRemove={drop} onCancelRemove={cancelRemove}/></>}</>}
    <details className="space-y-2 pt-1"><summary className="cursor-pointer text-[12.5px] font-medium text-[var(--body-ink)] hover:text-[var(--text)]">关联一场可见的历史会议</summary><p className="text-[12px] text-[var(--muted)]">只在已获写出与目录匹配授权的库中，查有权查看的历史会议；不打开会议正文或按相似标题自动绑定。</p>
      <div className="flex flex-wrap items-center gap-2">
        <label className="inline-flex items-center gap-1.5 text-[12.5px]">历史会议关键词 <input className={input} value={term} disabled={busy} maxLength={100} onChange={e=>{invalidate();setTerm(e.target.value);setHistory(null);setHist(null);setRelation('')}}/></label>
        <button className={btn} disabled={!v.enabled||!v.match_folders.length||!term.trim()||busy} onClick={findHistory}>查找历史会议</button>
      </div>
      {history&&<VaultHistoryChoiceList history={history} selectedCandidate={hist?.candidate??null} busy={busy} onSelect={selectHist}/>}
      {hist&&<div className="flex flex-wrap items-center gap-2"><label className="inline-flex items-center gap-1.5 text-[12.5px]">与本场的关系 <select className={select} value={relation} disabled={busy} onChange={e=>setRelation(e.target.value as typeof relation)}><option value="">选择关系</option>{Object.entries(relations).map(([k,n])=><option value={k} key={k}>{n}</option>)}</select></label> <button className={btn} disabled={busy||!relation} onClick={bindHistory}>确认关联历史会议</button></div>}
    </details>
    {msg&&<p role="status" className="text-[12px] text-[var(--muted)]">{msg}</p>}
  </details>
}
