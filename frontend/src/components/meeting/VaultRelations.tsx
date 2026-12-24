import {useEffect,useRef,useState} from 'react'
import {btn,input,message,type Vault,type VaultApi} from '../../lib/vaultTypes'

interface Choice {candidate:string;name:string;path:string;match:string;organization?:string;type?:string}
interface Binding {id:string;path:string;entity:string;scope:'meeting'|'reusable';can_rebind?:boolean;active?:boolean;relation?:string}
interface Bound {items:Binding[];reusable?:Binding[]}
type Hist = {candidate:string;title:string;path:string}
const relations = {same_topic:'同主题',continues:'延续',corrects:'修正',conflicts:'冲突'} as const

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
  useEffect(()=>()=>{++seq.current},[])
  function invalidate(){++seq.current;lock.current=false;setBusy(false);setMsg('')}
  async function run<T>(request:()=>Promise<T>,done:(value:T)=>void){
    if(lock.current)return
    const n=++seq.current;lock.current=true;setBusy(true);setMsg('')
    try{const result=await request();if(n===seq.current)done(result)}
    catch(e){if(n===seq.current){setMsg(message(e));setSelected(null);setFound(null);setHist(null);setHistory(null);setBound(null)}}
    finally{if(n===seq.current){lock.current=false;setBusy(false)}}
  }
  function reread(){return api<Bound>(b,{fresh:true})}
  function chooseRepair(x:Binding){invalidate();setRepair(x);setName(x.entity);setSelected(null);setFound(null);setRemove(null)}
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
  function drop(x:Binding){
    void run(async()=>{await api(b+'/'+encodeURIComponent(x.id),{method:'DELETE',body:{}});return reread()},d=>{
      setBound(d);setRemove(null);setMsg('已解除所选关联，没有删除或修改笔记文件。')
    })
  }
  function apply(x:Binding){void run(async()=>{await api(b+'/'+encodeURIComponent(x.id)+'/apply',{method:'POST',body:{expected_epoch:v.epoch}});return reread()},d=>{setBound(d);setMsg('已将选择的既有关系用于本场，不代表其他会议也使用。')})}
  function findHistory(){if(term.trim())void run(()=>api<{candidates:Hist[];epoch:number}>(root+'/history?'+new URLSearchParams({query:term.trim()}),{fresh:true}),d=>{setHistory(d.candidates);setHistEpoch(d.epoch);setHist(null);setRelation('')})}
  function bindHistory(){if(!hist||!relation)return;void run(async()=>{await api(root+'/history',{method:'POST',body:{candidate:hist.candidate,relation,expected_epoch:histEpoch}});return reread()},d=>{setBound(d);setHistory(null);setHist(null);setRelation('');setMsg('已关联所选历史会议与关系类型；未修改历史页。')})}
  function row(x:Binding,reusable=false){
    const isHistory=x.relation&&Object.hasOwn(relations,x.relation)
    return <div key={x.id} className="mt-2 space-y-1 border-l-2 border-[var(--line)] pl-2">
      <p>{x.entity||'已确认关系'} · {isHistory?relations[x.relation as keyof typeof relations]:x.scope==='reusable'?'可复用关系':'仅本场'}{x.active===false?' · 尚未核到原文件，已暂停':''}</p><p className="break-all text-xs">{x.path}</p>
      {reusable&&x.active!==false&&<button className={btn} disabled={busy} onClick={()=>apply(x)}>在本场使用此关系</button>}{' '}
      {x.can_rebind===true&&!reusable&&!isHistory&&!!v.match_folders.length&&<button className={btn} disabled={busy} onClick={()=>chooseRepair(x)}>重新选择原文件…</button>}{' '}
      {!reusable&&<button className={btn} disabled={busy} onClick={()=>{setRemove(x);setRepair(null)}}>解除此关联…</button>}
      {remove?.id===x.id&&<div><p>{x.scope==='reusable'?'解除可复用源后，其他会议引用此源的关系也会失效。':'只解除本场选定的关联。'}不会删除笔记或改写历史页。</p><button className={btn} disabled={busy} onClick={()=>drop(x)}>确认解除关联</button> <button className={btn} onClick={()=>setRemove(null)}>保留关联</button></div>}
    </div>
  }
  return <details className="space-y-2"><summary>关联客户、人物、项目或主题</summary>
    {!v.match_folders.length?<p>未授权目录匹配。写入许可不等于读取许可。</p>:<>
      {repair&&<p>正在核对原文件：{repair.path}。可以用原文件的别名或新名称查找；即使同名也不会自动改绑。 <button className={btn} disabled={busy} onClick={()=>{invalidate();setRepair(null);setSelected(null);setFound(null)}}>取消改绑</button></p>}
      <label>要关联的名称 <input className={input} value={name} disabled={busy} maxLength={160} onChange={e=>{invalidate();setName(e.target.value);setFound(null);setSelected(null)}}/></label>{' '}
      <button className={btn} disabled={!name.trim()||busy} onClick={find}>查找获准目录</button>
      {found&&<fieldset><legend>{found.length?'核对名称、组织和文件位置后选择：':'没有匹配。没有自动创建或绑定。'}</legend>{found.map(x=><label key={x.candidate} className="block my-1"><input type="radio" disabled={busy} checked={selected?.candidate===x.candidate} onChange={()=>setSelected(x)}/> {x.name} · {x.organization||'组织未注明'} · {x.type||'类别待核'} · {x.match} <span className="break-all"> {x.path}</span></label>)}</fieldset>}
      {selected&&<div className="space-y-1">{!repair&&<label>应用范围 <select className={input} value={scope} disabled={busy} onChange={e=>setScope(e.target.value as typeof scope)}><option value="meeting">仅本场（默认）</option><option value="reusable">保存为可在其他会议复用的关系</option></select></label>}
        <p>已选：{selected.path}。{repair?'请确认这就是之前绑定的文件。':'不会修改这个页面。'}</p><button className={btn} disabled={busy} onClick={bind}>{repair?'确认是原文件并重新绑定':scope==='meeting'?'仅本场关联此页':'确认保存可复用关系'}</button></div>}
    </>}
    <button className={btn} disabled={busy} onClick={()=>void run(reread,d=>{setBound(d);setRemove(null)})}>查看本场及可复用关联</button>
    {bound&&<><h5>本场正在使用或已暂停的关联</h5>{bound.items.map(x=>row(x))}{!bound.items.length&&<p>目前没有本场关联。</p>}{!!bound.reusable?.length&&<><h5>可在本场选用的既有关系</h5>{bound.reusable.map(x=>row(x,true))}</>}</>}
    <details><summary>关联一场可见的历史会议</summary><p>只在已获写出与目录匹配授权的库中，查有权查看的历史会议；不打开会议正文或按相似标题自动绑定。</p>
      <label>历史会议关键词 <input className={input} value={term} disabled={busy} maxLength={100} onChange={e=>{invalidate();setTerm(e.target.value);setHistory(null);setHist(null);setRelation('')}}/></label>{' '}
      <button className={btn} disabled={!v.enabled||!v.match_folders.length||!term.trim()||busy} onClick={findHistory}>查找历史会议</button>
      {history&&<fieldset><legend>{history.length?'请明确选择要关联的一场':'没有可见的匹配会议。'}</legend>{history.map(x=><label className="block" key={x.candidate}><input type="radio" disabled={busy} checked={x.candidate===hist?.candidate} onChange={()=>{setHist(x);setRelation('')}}/> {x.title} · {x.path}</label>)}</fieldset>}
      {hist&&<div><label>与本场的关系 <select className={input} value={relation} disabled={busy} onChange={e=>setRelation(e.target.value as typeof relation)}><option value="">选择关系</option>{Object.entries(relations).map(([k,n])=><option value={k} key={k}>{n}</option>)}</select></label> <button className={btn} disabled={busy||!relation} onClick={bindHistory}>确认关联历史会议</button></div>}
    </details>
    {msg&&<p role="status">{msg}</p>}
  </details>
}
