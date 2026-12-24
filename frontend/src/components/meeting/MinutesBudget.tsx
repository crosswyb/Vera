import {useRef,useState,useEffect} from 'react'
import type {LocalApi} from './LocalMeetingMaterials'
import {btn,input,message} from '../../lib/vaultTypes'
type Currency='CNY'|'USD'
type Snapshot={revision:number;currency:Currency;limit:string|null;input_per_million:string|null;output_per_million:string|null;model:string;usage_cost:string|null;uncertain_hold:string|null;unpriced_calls:number;estimate:string|null;paused_reason?:string|null}
const decimal=/^(?:0|[1-9][0-9]{0,6})(?:\.[0-9]{1,6})?$/
export function MinutesBudget({api,base}:{api:LocalApi;base:string}){
 const [open,setOpen]=useState(false),[snap,setSnap]=useState<Snapshot|null>(null),[currency,setCurrency]=useState<Currency>('CNY')
 const [limit,setLimit]=useState(''),[inPrice,setInPrice]=useState(''),[outPrice,setOutPrice]=useState(''),[status,setStatus]=useState(''),[busy,setBusy]=useState(false)
 const seq=useRef(0),lock=useRef(false);useEffect(()=>()=>{++seq.current},[])
 const url=base+'/minutes/budget'
 const valid=(x:string)=>x.trim()===''||decimal.test(x.trim()),value=(x:string)=>x.trim()===''?null:x.trim()
 const dirty=!!snap&&(snap.currency!==currency||limit!==(snap.limit??'')||inPrice!==(snap.input_per_million??'')||outPrice!==(snap.output_per_million??''))
 function accept(d:Snapshot){if(!Number.isInteger(d.revision)||!['CNY','USD'].includes(d.currency))throw Error('未收到可核对的预算版本。')
  setSnap(d);setCurrency(d.currency);setLimit(d.limit??'');setInPrice(d.input_per_million??'');setOutPrice(d.output_per_million??'')}
 async function load(save=false){
  if(lock.current||save&&(!snap||![limit,inPrice,outPrice].every(valid)))return;lock.current=true;setBusy(true);setStatus('');const n=++seq.current
  try{const d=await api<Snapshot>(url,save?{method:'PUT',body:{expected_revision:snap!.revision,currency,limit:value(limit),input_per_million:value(inPrice),output_per_million:value(outPrice)}}:{fresh:true})
   if(n===seq.current){accept(d);if(save)setStatus('预算已保存。未启动或恢复模型调用。')}
  }catch(e){if(n===seq.current){if(!save)setSnap(null);setStatus(message(e)+'；未启动生成，也未确认保存。')}}
  finally{if(n===seq.current){lock.current=false;setBusy(false)}}
 }
 function toggle(){if(open){++seq.current;setOpen(false);setSnap(null);lock.current=false;setBusy(false);setStatus('')}else{setOpen(true);void load()}}
 const money=(x:string|null|undefined)=>x==null?'未知':snap!.currency+' '+x
 return <div className="text-sm space-y-2"><button className={btn} aria-expanded={open} disabled={busy} onClick={toggle}>{open?'关闭生成预算':'本场生成预算与用量'}</button>
 {open&&<>{busy&&!snap&&<p>正在读取本机预算记录…</p>}{snap&&<>
   <p>模型：{snap.model||'未确定'}。金额按实际返回的 token 用量和填写的费率估算，不是供应商账单。</p>
   <dl className="grid grid-cols-1 gap-1"><div>已收到用量且已定价的部分：{money(snap.usage_cost)}</div><div>已定价、但送达或用量未确认的预留：{money(snap.uncertain_hold)}</div><div>本场初始扫描估价（不含额外复核或重试）：{money(snap.estimate)}</div>{snap.unpriced_calls>0&&<div>另有 {snap.unpriced_calls} 次未定价调用，未知不等于免费。</div>}</dl>{snap.paused_reason&&<p role="status">已暂停：{snap.paused_reason}。核对后可主动继续。</p>}
   <fieldset disabled={busy} className="space-y-1"><legend>本场设置</legend><p>保留空白表示上限未设置或费率未知；只有明确输入 0 才按 0 处理。</p>
   <label>币种 <select className={input} value={currency} onChange={e=>setCurrency(e.target.value as Currency)}><option value="CNY">人民币 CNY</option><option value="USD">美元 USD</option></select></label>{' '}
   {([['本场费用上限',limit,setLimit],['每百万输入 token 费率',inPrice,setInPrice],['每百万输出 token 费率',outPrice,setOutPrice]] as const).map(([label,val,change])=><label key={label} className="block">{label} <input inputMode="decimal" maxLength={14} className={input} value={val} placeholder="未设置" onChange={e=>change(e.target.value)}/></label>)}
   {![limit,inPrice,outPrice].every(valid)&&<p role="alert">请填非负数，最多七位整数、六位小数，不用逗号或指数。</p>}
   {snap.limit!=null&&!limit.trim()&&<p>清空后，本场不再以原费用上限拦截后续生成。保存本身不调用模型。</p>}
   <button className={btn} disabled={!dirty||![limit,inPrice,outPrice].every(valid)} onClick={()=>void load(true)}>只保存预算，不启动生成</button></fieldset>
 </>}{status&&<p role="status">{status}</p>}<button className={btn} disabled={busy} onClick={()=>void load()}>{dirty?'放弃本页草稿，重新读取预算':'刷新预算记录'}</button></>}</div>
}
