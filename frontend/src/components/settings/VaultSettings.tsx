import {VaultTemplateDesigner} from './VaultTemplateDesigner'
import {LocalVaultLookup} from '../meeting/LocalVaultLookup'
import {useEffect,useState} from 'react'
import {postNative} from '../../lib/nativeBridge'
import {btn,input,lineList,message,outputNames,purposeNames,sectionNames,toggle,type Vault,type VaultApi,type VaultIndex,type VaultTemplate} from '../../lib/vaultTypes'

export function VaultSettings({api}:{api:VaultApi}){
  const [data,setData]=useState<VaultIndex|null>(null),[version,setVersion]=useState(0),[error,setError]=useState('')
  const refresh=()=>setVersion(n=>n+1)
  useEffect(()=>{let live=true;setError('')
    api<VaultIndex>('/live/v2/vaults',{fresh:true}).then(r=>{if(live)setData(r)}).catch(e=>{if(live){setData(null);setError(message(e))}})
    window.addEventListener('vera-vaults-changed',refresh);return()=>{live=false;window.removeEventListener('vera-vaults-changed',refresh)}
  },[api,version])
  return <section className="mt-5 rounded-xl p-4 space-y-3 border border-[var(--line)] bg-[var(--raised)]" aria-label="Obsidian 笔记库">
    <h2 className="font-semibold">Obsidian 笔记库</h2><p className="text-sm text-[var(--muted)]">生成纪要不需要连接笔记库。连接后，你可以分别决定写出哪些文档，以及哪些目录可用于匹配或搜索。</p>
    <button className={btn} onClick={()=>postNative({action:'chooseObsidianVault'})}>选择已有笔记库…</button>
    {error&&<p role="alert">{error} <button className={btn} onClick={refresh}>重试</button></p>}
    {data&&!data.vaults.length&&<p className="text-sm">未连接。当前不会读取或写入任何笔记库。</p>}
    {data?.vaults.map(v=><VaultEditor key={v.id+':'+v.epoch} api={api} vault={v} templates={data.templates} refresh={()=>{window.dispatchEvent(new Event('vera-vaults-changed'))}}/>)}
  </section>
}
function VaultEditor({api,vault:v,templates,refresh}:{api:VaultApi;vault:Vault;templates:VaultTemplate[];refresh:()=>void}){
  const [draft,setDraft]=useState({...v}),[matches,setMatches]=useState(v.match_folders.join('\n')),[read,setRead]=useState(v.read_folders.join('\n'))
  const [copyName,setCopyName]=useState('')
  const [ack,setAck]=useState(false),[disconnect,setDisconnect]=useState(false),[busy,setBusy]=useState(false),[msg,setMsg]=useState('')
  function change<K extends keyof Vault>(key:K,value:Vault[K]){setDraft(prev=>({...prev,[key]:value}));setAck(false);setMsg('')}
  const url='/live/v2/vaults/'+encodeURIComponent(v.id)
  const grantChange=draft.enabled||lineList(matches).length>0||lineList(read).length>0
  async function save(remove=false){
    if(busy)return;setBusy(true);setMsg('')
    try{
      const value=remove?{expected_epoch:v.epoch}:{expected_epoch:v.epoch,enabled:draft.enabled,auto:draft.enabled&&!draft.shared&&draft.auto,paused:draft.paused??false,outputs:draft.outputs,folder:draft.folder,folders:draft.folders??{},knowledge_modes:draft.knowledge_modes??{},template:draft.template,...(draft.template_layout?{template_layout:draft.template_layout}:{}),template_sections:draft.template_sections??[],quotes:draft.quotes,shared:draft.shared,match_folders:lineList(matches),read_folders:lineList(read),purposes:draft.purposes,ack_local_visibility:ack}
      await api(url,{method:remove?'DELETE':'PUT',body:value})
      refresh()
    }catch(e){setMsg(message(e))}finally{setBusy(false)}
  }
  async function named(id?:string){
    if(busy||(!id&&!copyName.trim()))return;setBusy(true);setMsg('')
    try {
      await api(url+'/templates'+(id?'/'+encodeURIComponent(id):''),{method:id?'PUT':'POST',body:{expected_epoch:v.epoch,...(id?{}:{name:copyName.trim()})}})
      refresh()
    }catch(e){setMsg(message(e))}finally{setBusy(false)}
  }
  const dirty=JSON.stringify(v)!==JSON.stringify(draft)||matches!==v.match_folders.join('\n')||read!==v.read_folders.join('\n')
  const template=templates.find(t=>t.id===draft.template)
  const order=draft.template_sections?.length?draft.template_sections:template?.sections??[]
  return <div className="space-y-3 border-t border-[var(--line)] py-3 text-sm">
    <h3 className="font-semibold">{v.name} · {v.id.slice(-6)}</h3>
    <span>{v.paused?'同步已暂停':v.enabled?'已授权写入所选类别':'仅登记了库，未启用写入'}</span>
    <fieldset className="space-y-2"><legend className="font-medium">写入权限</legend>
      <label className="block"><input type="checkbox" checked={draft.enabled} onChange={e=>change('enabled',e.target.checked)}/> 允许写入本机库</label>
      <label className="block">输出子目录 <input className={input} value={draft.folder} onChange={e=>change('folder',e.target.value)}/></label>
      <div className="flex flex-wrap gap-3">{['minutes','personal','verification','note','knowledge','transcript','audio'].map(k=><label key={k}><input type="checkbox" checked={draft.outputs.includes(k)} onChange={()=>change('outputs',toggle(draft.outputs,k))}/> {outputNames[k]}</label>)}</div>
      <details><summary>为不同种类设置输出目录</summary><p>留空沿用默认。仅填写笔记库里的相对目录。</p>{draft.outputs.map(k=><label key={k} className="block">{outputNames[k]} <input className={input} value={draft.folders?.[k]??''} placeholder={draft.folder} onChange={e=>{const next={...(draft.folders??{})};if(e.target.value)next[k]=e.target.value;else delete next[k];change('folders',next)}}/></label>)}</details>
      {draft.outputs.includes('knowledge')&&<fieldset><legend>四类知识如何留存</legend>{Object.entries({definition:'概念定义',method:'工作方法',principle:'原则',verification:'查证知识'}).map(([k,v])=><label key={k} className="mr-2">{v} <select className={input} value={draft.knowledge_modes?.[k]??'confirm'} onChange={e=>change('knowledge_modes',{...(draft.knowledge_modes??{}),[k]:e.target.value})}><option value="off">关闭</option><option value="confirm">先确认</option><option value="auto" disabled={draft.shared}>符合条件时自动</option></select></label>)}</fieldset>}
      <label className="block"><input type="checkbox" checked={draft.quotes} onChange={e=>change('quotes',e.target.checked)}/> 包含短引文（否则只保留定位）</label>
      <label className="block"><input type="checkbox" checked={draft.shared} onChange={e=>{change('shared',e.target.checked);if(e.target.checked){change('auto',false);change('knowledge_modes',Object.fromEntries(Object.entries(draft.knowledge_modes??{}).map(([k,v])=>[k,v==='auto'?'confirm':v])))}}}/> 此库共享或使用第三方同步（仅手动写）</label>
      <label className="block"><input type="checkbox" checked={draft.auto} disabled={draft.shared||!draft.enabled} onChange={e=>change('auto',e.target.checked)}/> 自动同步新会议；既有会议只在手动操作时同步</label>
      <label className="block"><input type="checkbox" checked={!!draft.paused} onChange={e=>change('paused',e.target.checked)}/> 暂停同步</label>
    </fieldset>
    <label>模板 <select className={input} value={draft.template} onChange={e=>{change('template',e.target.value);change('template_sections',[])}}>{templates.map(t=><option key={t.id} value={t.id}>{t.label}</option>)}</select></label>
    <VaultTemplateDesigner value={draft.template_layout} onApply={l=>change('template_layout',l)}/>
    <details><summary>保存与切换命名模板副本</summary><p>副本基于此库已经保存的模板；如有未保存修改，请先保存本页设置。</p>
      <label>副本名称 <input className={input} value={copyName} disabled={busy} onChange={e=>setCopyName(e.target.value)} maxLength={48}/></label> <button className={btn} disabled={busy||dirty||!copyName.trim()} onClick={()=>void named()}>保存当前模板副本</button>
      {v.saved_templates?.map(t=><div key={t.id} className="py-1">{t.name} <button className={btn} disabled={busy||dirty} onClick={()=>void named(t.id)}>使用此副本</button></div>)}
    </details>
    <details><summary>预览和调整章节顺序</summary><ol className="space-y-1">{order.map((s,i)=><li key={s}>{i+1}. {sectionNames[s]??'其他'} <button className={btn} disabled={!i} onClick={()=>{const next=[...order];[next[i-1],next[i]]=[next[i],next[i-1]];change('template_sections',next)}}>上移</button></li>)}</ol><button className={btn} onClick={()=>change('template_sections',[])}>恢复模板顺序</button></details>
    <details><summary>独立设置：匹配目录与读取正文</summary><p className="text-xs my-1">每行一个已有的库内子目录。留空表示不授权；写入本身不授予检索或云端处理。</p>
      <label className="block">允许匹配标题、别名的目录<textarea rows={2} className={input+' block w-full'} value={matches} onChange={e=>{setMatches(e.target.value);setAck(false)}}/></label>
      <label className="block">允许查正文的目录<textarea rows={2} className={input+' block w-full'} value={read} onChange={e=>{setRead(e.target.value);setAck(false)}}/></label>
      <fieldset className="flex flex-wrap gap-2"><legend>允许的本机用途</legend>{Object.entries(purposeNames).map(([k,name])=><label key={k}><input type="checkbox" checked={draft.purposes.includes(k)} onChange={()=>change('purposes',toggle(draft.purposes,k))}/> {name}</label>)}</fieldset>
    </details>
    {grantChange&&<label className="block"><input type="checkbox" checked={ack} onChange={e=>setAck(e.target.checked)}/> 我已核对库、范围与用途。共享或同步服务可能将写入内容提供给他人。</label>}
    <div className="flex flex-wrap gap-2"><button className={btn} disabled={busy||(grantChange&&!ack)} onClick={()=>void save()}>保存此库设置</button><button className={btn} disabled={busy} onClick={()=>setDisconnect(!disconnect)}>断开此库…</button></div>
    {disconnect&&<div><p>将撤销此连接及其本地授权；不会删除库内已有文件或第三方副本。</p><button className={btn} disabled={busy} onClick={()=>void save(true)}>确认断开</button> <button className={btn} onClick={()=>setDisconnect(false)}>保留连接</button></div>}
    {!!v.read_folders.length&&!!v.purposes.length&&<details><summary>在已授权范围内查找笔记</summary>{v.purposes.filter(k=>Object.hasOwn(purposeNames,k)).map(k=><LocalVaultLookup key={k} api={api} purpose={k as 'ask'|'verify'|'understand'|'organize'} fixedVault={v.id}/>)}</details>}
    {msg&&<p role="alert">{msg}</p>}
  </div>
}
