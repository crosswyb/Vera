import {useEffect,useRef,useState} from 'react'
import {btn,message,type Vault,type VaultApi} from '../../lib/vaultTypes'
import {ApiError} from '../../lib/api'
interface Match {candidate:string;path:string;same_object:boolean;same_path?:boolean;atomic_saved?:boolean}
interface Found {candidates:Match[];epoch:number;original_path:string}
export function VaultRelocation({api,v,mid,aid,onChanged}:{api:VaultApi;v:Vault;mid:string;aid:string;onChanged:()=>void}){
 const [res,setRes]=useState<Found|null>(null),[chosen,setChosen]=useState(''),[edited,setEdited]=useState(false),[agree,setAgree]=useState(false),[msg,setMsg]=useState(''),[busy,setBusy]=useState(false)
 const seq=useRef(0),lock=useRef(false);useEffect(()=>()=>{++seq.current},[])
 const url='/live/v2/meetings/'+encodeURIComponent(mid)+'/vaults/'+encodeURIComponent(v.id)+'/exports/'+encodeURIComponent(aid)+'/relocation'
 const only=res?.candidates.length===1&&((res.candidates[0].same_object&&res.candidates[0].path!==res.original_path)||(!res.candidates[0].same_object&&(res.candidates[0].same_path||res.candidates[0].path===res.original_path)))?res.candidates[0]:null
 async function go(write:boolean){
  if(lock.current||write&&(!only||chosen!==only.candidate||(edited||!only.same_object)&&!agree))return
  lock.current=true;setBusy(true);setMsg('');const id=++seq.current
  try{
    if(!write){const r=await api<Found>(url,{fresh:true});if(id===seq.current){const single=r.candidates.length===1?r.candidates[0]:null;setRes(r);setChosen('');setEdited(Boolean(single&&!single.same_object&&(single.same_path||single.path===r.original_path)));setAgree(false)}}
    else if(res&&only){await api(url,{method:'POST',body:{expected_epoch:res.epoch,candidate:only.candidate,confirmed:true,...((edited||!only.same_object)&&agree?{confirm_edits:true}:{})}})
      if(id===seq.current){setRes(null);setChosen('');setEdited(false);setAgree(false);setMsg('已重连该版本；没有改写原文件。');onChanged()}}
  }catch(e){if(id!==seq.current)return;if(write&&e instanceof ApiError&&e.status===409&&e.message.includes('库内编辑')){setEdited(true);setAgree(false)}else {setRes(null);setChosen('');setEdited(false);setAgree(false)}setMsg(message(e))}
  finally{if(id===seq.current){lock.current=false;setBusy(false)}}
 }
 if(!v.enabled||v.paused||!v.match_folders.length)return null
 return <details className="mt-1"><summary>已发布的页移动了？</summary><p>只在允许匹配的目录查找。若出现副本或无法核对原件，不会按同名重连。</p><button className={btn} disabled={busy} onClick={()=>void go(false)}>查找此版本的新位置</button>
 {res&&<><p>原位置：{res.original_path}</p>{res.candidates.map(c=><p key={c.candidate}>{only?<label><input type="checkbox" checked={chosen===c.candidate} onChange={e=>{setChosen(e.target.checked?c.candidate:'');setAgree(false)}}/> {c.same_object?'已核对是同一原件：':'已核对是原位置编辑保存后的同页：'}{c.path}</label>:c.path}</p>)}{!only&&<p>未能唯一确认原件；保持原记录，不写入。</p>}</>}
 {edited&&<label className="block"><input type="checkbox" checked={agree} onChange={e=>setAgree(e.target.checked)}/> 已核对文件中有我保留的编辑，仅更新定位，不覆盖正文。</label>}
 {only&&<button className={btn} disabled={busy||!chosen||edited&&!agree} onClick={()=>void go(true)}>更新此版本的位置</button>}
 {msg&&<p role="status">{msg}</p>}</details>
}
