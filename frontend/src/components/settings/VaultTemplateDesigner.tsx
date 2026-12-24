import {useState} from 'react'
import {btn,input,type VaultLayout} from '../../lib/vaultTypes'

export function VaultTemplateDesigner({value,onApply}:{value?:VaultLayout;onApply:(l:VaultLayout)=>void}){
  const [name,setName]=useState(value?.name??'我的模板'),[prefix,setPrefix]=useState(value?.title_prefix??''),[date,setDate]=useState(value?.date_style??'iso')
  const [tags,setTags]=useState((value?.tags??[]).join('\n')),[task,setTask]=useState(value?.tasks??'checkbox')
  const [props,setProps]=useState(Object.entries(value?.properties??{}).map(([k,v])=>({id:crypto.randomUUID(),k,v}))),[error,setError]=useState('')
  function apply(){
    const fields:Record<string,string>=Object.create(null)
    for(const p of props){const k=p.k.trim();if(!k||!p.v.trim()||Object.hasOwn(fields,k)||!(/^[-_\p{L}\p{N} ]{1,48}$/u).test(k)||/^(vera|tags|alias|cssclass|publish)/i.test(k)||/[\p{Cc}\p{Cf}]/u.test(p.v)){setError('属性名称须唯一，只用字母、数字、空格、下划线或连字符，不可使用系统字段；值须为非空纯文本。');return}fields[k]=p.v}
    if(!name.trim()){setError('先给模板起一个名字。');return}
    const names=[...new Set(tags.split('\n').map(x=>x.trim()).filter(Boolean))];if(names.length>12||names.some(t=>!(/^[-_/\p{L}\p{N}]{1,48}$/u).test(t))){setError('最多 12 个标签，每项最多 48 个字，只能包含字母、数字、下划线、斜线或连字符。');return}
    if(/[\p{Cc}\p{Cf}]/u.test(name+prefix)){setError('名称和标题不可包含控制字符。');return}
    onApply({name:name.trim(),title_prefix:prefix,date_style:date,tags:names,properties:fields,tasks:task});setError('已更新本页草稿。核对后按「保存此库设置」才会生效。')
  }
  return <details className="space-y-2"><summary>自定义标题、日期、属性、标签和任务样式</summary><p>下面是纯文本模板字段，不执行脚本或任意模板代码。调整只影响新版本，不改已发布的笔记。</p>
    <label className="block">模板名称 <input className={input} value={name} maxLength={48} onChange={e=>setName(e.target.value)}/></label>
    <label className="block">标题前缀 <input className={input} value={prefix} maxLength={40} onChange={e=>setPrefix(e.target.value)}/></label>
    <label className="block">日期格式 <select className={input} value={date} onChange={e=>setDate(e.target.value as VaultLayout['date_style'])}><option value="iso">年-月-日</option><option value="cn">年月日</option><option value="none">不显示</option></select></label>
    <label className="block">标签（每行一个）<textarea className={input} value={tags} onChange={e=>setTags(e.target.value)}/></label>
    <label className="block">任务显示 <select className={input} value={task} onChange={e=>setTask(e.target.value as VaultLayout['tasks'])}><option value="checkbox">首发任务保留一个勾选框</option><option value="plain">使用文本清单</option></select></label>
    <fieldset><legend>自定义属性</legend>{props.map((p,i)=><div key={p.id} className="flex flex-wrap gap-1"><input className={input} aria-label={'属性名 '+(i+1)} value={p.k} maxLength={48} onChange={e=>setProps(props.map(x=>x.id===p.id?{...x,k:e.target.value}:x))}/><input className={input} aria-label={'属性值 '+(i+1)} value={p.v} maxLength={160} onChange={e=>setProps(props.map(x=>x.id===p.id?{...x,v:e.target.value}:x))}/><button className={btn} onClick={()=>setProps(props.filter(x=>x.id!==p.id))}>移除此属性</button></div>)}
    <button className={btn} disabled={props.length>=12} onClick={()=>setProps([...props,{id:crypto.randomUUID(),k:'',v:''}])}>增加一项文本属性</button></fieldset>
    <button className={btn} onClick={apply}>应用到本次设置草稿</button>{error&&<p role="status">{error}</p>}
  </details>
}
