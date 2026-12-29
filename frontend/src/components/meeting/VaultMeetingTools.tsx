import {createRelocationDraft,VaultRelocation} from './VaultRelocation'
import {LazyDetails} from '../common/LazyDetails'
import {LocalVaultLookup} from './LocalVaultLookup'
import {memo,useCallback,useEffect,useLayoutEffect,useRef,useState} from 'react'
import {ArtifactNavigation,createArtifactNavDraft,VaultKnowledge} from './VaultKnowledge'
import {VaultRelations} from './VaultRelations'
import {useVirtualWindow} from '../../hooks/useVirtualWindow'
import {postNative} from '../../lib/nativeBridge'
import {btn,input,message,outputNames,toggle,type Vault,type VaultApi,type VaultDocument,type VaultIndex} from '../../lib/vaultTypes'

interface Artifact {track?:string;duration_ms?:number;sha256?:string;blocks?:string[];vault_id?:string;id?:string;kind:string;path?:string;state:string;rev?:number;bytes?:number;content?:string;message?:string;edited?:boolean}
const states:Record<string,string>={blocked:'已阻止，没有写入',empty:'本场无内容',preview:'预览 · 尚未写入',written:'已写入本机库',unchanged:'本版已有，无需重复写入',partial:'部分完成',failed:'未完成',paused:'已暂停'}

type HistoryItem = Artifact & { versionLabel?: string }

// Older series can share revision numbers. Only the backend's current file ID
// establishes which saved minutes still match the active document.
function historyItems(items: Artifact[], vaultId: string, documents?: VaultDocument[]): HistoryItem[] {
  const visible = items.filter(item => item.vault_id === vaultId)
  const doc = documents?.find(d => d.vault_id === vaultId)
  if (!doc?.id || !visible.some(item => item.kind === 'minutes' && item.state === 'written' && item.id === doc.id)) {
    return visible
  }
  return visible.map(item => {
    if (item.kind !== 'minutes' || item.state !== 'written' || !item.id) return item
    if (doc.state === 'current') return { ...item, versionLabel: item.id === doc.id ? '当前纪要' : '历史纪要' }
    if (doc.state === 'edited' && item.id === doc.id) return { ...item, versionLabel: '库内有修改' }
    if (doc.state === 'outdated') return { ...item, versionLabel: '历史纪要' }
    return item
  })
}

interface ExportDrafts {
  navigation: ReturnType<typeof createArtifactNavDraft>
  relocation: ReturnType<typeof createRelocationDraft>
}

function exportKey(item: Artifact, index: number) {
  return JSON.stringify([item.id ?? index, item.path, item.rev, item.kind, item.state])
}

const ExportActions = memo(function ExportActions({ api, vault, meetingId, artifact, fileKey, saved, onChanged }: {
  api: VaultApi
  vault: Vault
  meetingId: string
  artifact: Artifact
  fileKey: string
  saved: Map<string, ExportDrafts>
  onChanged: () => void
}) {
  const [drafts] = useState(() => saved.get(fileKey) ?? {
    navigation: createArtifactNavDraft(),
    relocation: createRelocationDraft(),
  })
  // Only keep rows the user interacted with. A write can finish while its
  // row is outside the window, but must never refresh a different file or vault.
  useLayoutEffect(() => {
    const remember = () => { saved.set(fileKey, drafts) }
    const stopNavigation = drafts.navigation.subscribe(remember)
    const stopRelocation = drafts.relocation.subscribe(remember)
    return () => { stopNavigation(); stopRelocation() }
  }, [drafts, saved, fileKey])
  return (
    <>
      <ArtifactNavigation api={api} v={vault} artifact={artifact} draftStore={drafts.navigation} />
      <VaultRelocation
        api={api}
        v={vault}
        mid={meetingId}
        aid={artifact.id!}
        draftStore={drafts.relocation}
        onChanged={() => { if (saved.get(fileKey) === drafts) onChanged() }}
      />
    </>
  )
})

const VaultExportHistoryList = memo(function VaultExportHistoryList({
  history,
  api,
  vault,
  meetingId,
  onChanged,
}: {
  history: HistoryItem[]
  api: VaultApi
  vault: Vault
  meetingId: string
  onChanged: () => void
}) {
  const [saved] = useState(() => new Map<string, ExportDrafts>())
  useLayoutEffect(() => () => saved.clear(), [saved])
  useLayoutEffect(() => {
    if (!saved.size) return
    const current = new Set(history.map(exportKey))
    for (const key of saved.keys()) if (!current.has(key)) saved.delete(key)
  }, [history, saved])
  const getItemKey = useCallback((idx: number) => exportKey(history[idx], idx), [history])
  const virtual = useVirtualWindow({
    count: history.length,
    estimateSize: 56,
    itemGap: 0,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })

  if (!history.length) {
    return <div>此库还没有本场的写入记录。</div>
  }

  const visible = virtual.isVirtualized
    ? history.slice(virtual.startIndex, virtual.endIndex)
    : history

  const rows = visible.map((x, offset) => {
    const idx = virtual.isVirtualized ? virtual.startIndex + offset : offset
    const key = getItemKey(idx)
    return (
      <div
        key={key}
        ref={virtual.isVirtualized ? virtual.getItemRef(key) : undefined}
        className="py-1 break-all"
      >
        {x.path} · 第 {x.rev} 版 · {x.versionLabel ?? states[x.state] ?? '待核对'}
        {x.kind !== 'audio' && x.id && x.state === 'written' && (
          <ExportActions
            api={api}
            vault={vault}
            meetingId={meetingId}
            artifact={x}
            fileKey={key}
            saved={saved}
            onChanged={onChanged}
          />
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

  return <div>{rows}</div>
})
export function VaultMeetingTools({api,meetingId}:{api:VaultApi;meetingId:string}){
  return <MeetingVaultScope key={meetingId} api={api} meetingId={meetingId} />
}

function MeetingVaultScope({api,meetingId}:{api:VaultApi;meetingId:string}){
  const [vaults,setVaults]=useState<Vault[]>([]),[vid,setVid]=useState(''),[receipt,setReceipt]=useState(''),[items,setItems]=useState<Artifact[]|null>(null),[kinds,setKinds]=useState<string[]>([])
  const [msg,setMsg]=useState(''),[busy,setBusy]=useState(false),[refresh,setRefresh]=useState(0)
  const [history,setHistory]=useState<HistoryItem[]|null>(null),[excluded,setExcluded]=useState<boolean|null>(null)
  const seq=useRef(0)
  const vault=vaults.find(x=>x.id===vid)
  const eligible=(v:Vault)=>(v.outputs??[]).filter(x=>['personal','verification','note','transcript','audio'].includes(x))
  const choose=(v?:Vault)=>{++seq.current;setVid(v?.id??'');setKinds([]);setItems(null);setReceipt('');setHistory(null);setExcluded(null);setBusy(false);setMsg('')}
  useEffect(()=>{
    let live=true
    api<VaultIndex>('/live/v2/vaults',{fresh:true}).then(d=>{if(live){setVaults(d.vaults);choose(d.vaults.find(x=>x.enabled&&!x.paused)??d.vaults.find(x=>!x.paused))}}).catch(e=>{if(live)setMsg(message(e))})
    const changed=()=>{choose();setVaults([]);setRefresh(n=>n+1)};window.addEventListener('vera-vaults-changed',changed)
    return()=>{live=false;++seq.current;window.removeEventListener('vera-vaults-changed',changed)}
  },[api,refresh])
  async function exportFiles(mode:'preview'|'publish'){
    if(!vault||!kinds.length||busy||mode==='publish'&&!receipt)return
    const key=++seq.current;setBusy(true);setMsg('')
    try{
      const r=await api<{items:Artifact[];receipt?:string;complete?:boolean}>('/live/v2/meetings/'+encodeURIComponent(meetingId)+'/exports',{method:'POST',body:{vault_id:vid,mode,kinds,...(mode==='publish'?{receipt}:{})}})
      if(key===seq.current){setItems(r.items);setReceipt(mode==='preview'?r.receipt??'':'');if(mode==='publish'&&r.complete===false)setMsg('部分文件未写入；已写入的文件不会重复，请查看每项状态并重新预览。')}
    }catch(e){if(key===seq.current){setItems(null);setMsg(message(e))}}
    finally{if(key===seq.current)setBusy(false)}
  }
  async function additional(op:'history'|'exclude'|'include'){
    if(busy||!vault)return
    const key=++seq.current;setBusy(true);setMsg('')
    const root='/live/v2/meetings/'+encodeURIComponent(meetingId)
    try{
      if(op==='history'){
        const r = await api<{ items: Artifact[]; documents?: VaultDocument[] }>(root + '/exports', { fresh: true })
        if (key === seq.current) setHistory(historyItems(r.items, vid, r.documents))
      }else{
        const r=await api<{excluded:boolean}>(root+'/vaults/'+encodeURIComponent(vid)+'/exclude',{method:'PUT',body:{excluded:op==='exclude'}})
        if(key===seq.current){setExcluded(r.excluded);setItems(null);setReceipt('');setMsg(r.excluded?'本场已排除，不再自动写入。':'已解除本场排除。')}
      }
    } catch (e) {
      if (key === seq.current) {
        if (op === 'history') setHistory(null)
        setMsg(message(e))
      }
    } finally {
      if (key === seq.current) setBusy(false)
    }
  }
  const additionalRef = useRef(additional)
  additionalRef.current = additional
  const refreshHistory = useCallback(() => {
    void additionalRef.current('history')
  }, [])
  const prepared=!!receipt&&items?.some(i=>i.state==='preview')
  return <section aria-label="同步本场会议" className="space-y-3 text-sm"><p>纪要请从正文页存入。此处可单独写入其他内容，写入本机不代表第三方已同步。</p>
    {!vaults.some(v=>!v.paused)?<p>暂无可用的笔记库。请到「设置 → Obsidian」连接或恢复使用。</p>:<>
      <label>目标笔记库 <select className={input} value={vid} onChange={e=>choose(vaults.find(x=>x.id===e.target.value))}>{vaults.filter(v=>!v.paused).map(v=><option key={v.id} value={v.id}>{v.name} · {v.id.slice(-6)}</option>)}</select></label>
      {vault&&!vault.enabled&&<p>本库未授权写入；如已单独授权，可匹配页面或检索。</p>}{vault?.enabled&&eligible(vault).length>0&&<><fieldset className="flex flex-wrap gap-3"><legend>本场输出内容</legend>{eligible(vault).map(k=><label key={k}><input type="checkbox" checked={kinds.includes(k)} onChange={()=>{++seq.current;setBusy(false);setItems(null);setReceipt('');setKinds(toggle(kinds,k))}}/> {outputNames[k]}</label>)}</fieldset>
      <button className={btn} disabled={!kinds.length||busy} onClick={()=>void exportFiles('preview')}>预览内容与目标</button> {prepared&&<button className={btn} disabled={busy} onClick={()=>void exportFiles('publish')}>写入本机库</button>}</>}
    </>}
    {vault&&<><LazyDetails key={vault.id+':'+vault.epoch} summary="笔记关联、检索与知识页" summaryClassName="cursor-pointer">
        {() => <><VaultRelations key={vault.id+':'+vault.epoch} api={api} v={vault} mid={meetingId}/><LocalVaultLookup key={vault.id+":organize"} api={api} purpose="organize" fixedVault={vault.id} meetingId={meetingId}/><VaultKnowledge key={vault.id+":knowledge:"+vault.epoch} api={api} v={vault} mid={meetingId}/></>}
      </LazyDetails>
      <div className="flex flex-wrap gap-2"><button className={btn} disabled={busy} onClick={()=>void additional('history')}>查看本场同步记录</button>
        <button className={btn} disabled={busy||excluded===true} onClick={()=>void additional('exclude')}>排除本场同步</button>
        <button className={btn} disabled={busy||excluded===false} onClick={()=>void additional('include')}>解除本场排除</button></div>
      {history&&<VaultExportHistoryList key={JSON.stringify([vault.id,vault.epoch])} history={history} api={api} vault={vault} meetingId={meetingId} onChanged={refreshHistory}/>}</>}
    {msg&&<p role="alert">{msg}</p>}{items?.map((i,n)=><div key={i.id??n} className="space-y-1 border-l-2 border-[var(--line)] pl-3">
      <strong>{outputNames[i.kind]??'文件'}</strong> · {states[i.state]??'待核对'} {i.rev&&'· 第 '+i.rev+' 版'}
      {i.path&&<p className="break-all">{i.path}</p>}{i.message&&<p>{i.message}</p>}{i.bytes!==undefined&&<small>{i.bytes.toLocaleString()} 字节</small>}
      {i.kind==='audio'&&<p>仅复制已封存原轨，不启动播放器。{i.track?'音轨：'+i.track+'。':''}{typeof i.duration_ms==='number'?'时长 '+(i.duration_ms/1000).toFixed(1)+' 秒。':''}{i.sha256&&<small className="break-all"> 文件校验值：{i.sha256}</small>}</p>}{i.edited&&<p>这一版已有库内编辑，Vera 没有覆盖。</p>}{i.kind!=='audio'&&i.content&&<details><summary>查看将写入的 Markdown</summary><pre className="whitespace-pre-wrap max-h-64 overflow-auto text-xs">{i.content}</pre></details>}
      {i.kind!=='audio'&&i.id&&<button className={btn} onClick={()=>postNative({action:'openObsidianArtifact',vaultId:vid,fileId:i.id})}>用 Obsidian 打开这份文件</button>}
    </div>)}</section>
}
