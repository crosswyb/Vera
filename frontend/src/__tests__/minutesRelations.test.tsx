import {describe,it,vi,expect} from 'vitest'
import {render,fireEvent,screen,waitFor,act} from '@testing-library/react'
import {VaultKnowledge} from '../components/meeting/VaultKnowledge'
import {VaultRelations} from '../components/meeting/VaultRelations'
import {VaultRelocation} from '../components/meeting/VaultRelocation'
import {ApiError} from '../lib/api'
import type {MeetingRecord} from '../lib/types'
import {MinutesBudgetSettings} from '../components/meeting/MinutesBudget'
import {MinuteLocalAttachment} from '../components/meeting/MinuteLocalAttachment'
import type {Vault,VaultApi} from '../lib/vaultTypes'
import type {LocalApi} from '../components/meeting/LocalMeetingMaterials'
const v:Vault={id:'v',epoch:5,name:'合成库',enabled:true,auto:false,outputs:['knowledge'],folder:'写出',template:'project',quotes:false,shared:false,match_folders:['合成实体'],read_folders:[],purposes:[]}
const btn=(name:string|RegExp)=>screen.getByRole('button',{name})
const bindingRows={items:[{id:'own',scope:'meeting',entity:'甲',path:'原/甲.md',active:false,can_rebind:true}],reusable:[{id:'stable',scope:'reusable',entity:'甲',path:'已确认乙组织/甲.md',active:true}]}
const choices={epoch:5,candidates:[{candidate:'c1',path:'甲组织/甲.md',name:'甲',organization:'一部',match:'别名'},{candidate:'c2',path:'乙组织/甲.md',name:'甲',organization:'二部',match:'全名'}]}
const item={id:'new',decision_token:'frozen',type:'principle',title:'放行范围',body:'本次新说法',scope:'仅甲区',evidence_count:2,state:'conflict',mode:'confirm',eligible:true,previous:[{id:'p1',meeting_id:'m-old',title:'原来表述',body:'旧版门槛',scope:'甲乙两区',relation:'different_scope'},{id:'p2',meeting_id:'m-old2',title:'同范围版本',body:'旧版限额',scope:'仅甲区',relation:'conflict'}]}
describe('关系修订与本机资料',()=>{
 it('does not guess same-name selections or apply a reusable relation to a second meeting automatically',async()=>{
  const api=vi.fn(async(path:string,opt?:{method?:string})=>path.endsWith('/entities')?choices:opt?.method==='POST'?{id:'ok'}:bindingRows)
  const ui=render(<VaultRelations api={api as VaultApi} mid="s1" v={v}/>);fireEvent.click(screen.getByText('关联客户、人物、项目或主题'))
  fireEvent.change(screen.getByLabelText('要关联的名称'),{target:{value:'甲'}});fireEvent.click(btn('查找获准目录'));await screen.findByText(/核对名称、组织/)
  expect(screen.queryByRole('button',{name:'仅本场关联此页'})).toBeNull()
  fireEvent.click(screen.getByRole('radio',{name:/二部/}));fireEvent.change(screen.getByLabelText('应用范围'),{target:{value:'reusable'}});fireEvent.click(btn('确认保存可复用关系'))
  await waitFor(()=>expect(api).toHaveBeenCalledWith('/live/v2/meetings/s1/vaults/v/bindings',{method:'POST',body:{query:'甲',candidate:'c2',expected_epoch:5,scope:'reusable'}}))
  ui.rerender(<VaultRelations key="s2" api={api as VaultApi} mid="s2" v={v}/>);expect(api.mock.calls.filter(([p])=>p.endsWith('/apply'))).toHaveLength(0)
  fireEvent.click(screen.getByText('关联客户、人物、项目或主题'));fireEvent.click(btn('查看本场及可复用关联'));fireEvent.click(await screen.findByRole('button',{name:'在本场使用此关系'}))
  await waitFor(()=>expect(api).toHaveBeenCalledWith('/live/v2/meetings/s2/vaults/v/bindings/stable/apply',{method:'POST',body:{expected_epoch:5}}))
 })
 it('requires explicit confirmation to rebind a moved entity, or to disconnect only the relation',async()=>{
  const api=vi.fn(async(path:string)=>path.endsWith('/entities')?choices:bindingRows)
  render(<VaultRelations api={api as VaultApi} mid="s" v={v}/>);fireEvent.click(screen.getByText('关联客户、人物、项目或主题'))
  fireEvent.click(btn('查看本场及可复用关联'));fireEvent.click(await screen.findByRole('button',{name:'重新选择原文件…'}));fireEvent.click(btn('查找获准目录'));fireEvent.click(await screen.findByRole('radio',{name:/二部/}))
  expect(api.mock.calls.some(([p])=>p.endsWith('/rebind'))).toBe(false)
  fireEvent.click(btn('确认是原文件并重新绑定'));await waitFor(()=>expect(api).toHaveBeenCalledWith('/live/v2/meetings/s/vaults/v/bindings/own/rebind',{method:'POST',body:{query:'甲',candidate:'c2',expected_epoch:5,confirmed:true}}))
  await screen.findByText(/已核对并重新绑定/);fireEvent.click(btn('解除此关联…'));expect(screen.getByText(/不会删除笔记或改写历史页/)).toBeTruthy();fireEvent.click(btn('确认解除关联'))
  await waitFor(()=>expect(api).toHaveBeenCalledWith('/live/v2/meetings/s/vaults/v/bindings/own',{method:'DELETE',body:{}}))
 })
 it('searches only when asked and records explicit historic relationship',async()=>{
  const api=vi.fn(async(path:string)=>path.includes('/history?')?{epoch:5,candidates:[{candidate:'prior',title:'早期约定',path:'会/早期约定.md'}]}:bindingRows)
  render(<VaultRelations api={api as VaultApi} mid="after" v={v}/>);fireEvent.click(screen.getByText('关联客户、人物、项目或主题'));fireEvent.click(screen.getByText('关联一场可见的历史会议'))
  fireEvent.change(screen.getByLabelText('历史会议关键词'),{target:{value:'早期'}});expect(api).not.toHaveBeenCalled();fireEvent.click(btn('查找历史会议'));fireEvent.click(await screen.findByRole('radio',{name:/早期约定/}))
  expect(btn('确认关联历史会议')).toBeDisabled();fireEvent.change(screen.getByLabelText('与本场的关系'),{target:{value:'corrects'}});fireEvent.click(btn('确认关联历史会议'))
  await waitFor(()=>expect(api).toHaveBeenCalledWith('/live/v2/meetings/after/vaults/v/history',{method:'POST',body:{candidate:'prior',expected_epoch:5,relation:'corrects'}}))
 })
 it('shows old and new scope; requires exact prior target and scoped human decision',async()=>{
  const api=vi.fn(async()=>({revision:3,items:[item],groups:[{id:'g',title:'保留的原则',scope:'地方适用',body:'旧版正文',sources:[{meeting_id:'s1',title:'旧会一'},{meeting_id:'s2',title:'旧会二'}]}]}))
  render(<VaultKnowledge api={api as VaultApi} mid="s3" v={v}/>);fireEvent.click(screen.getByText('从会议留下可复用的知识'));fireEvent.click(btn('读取本场知识候选'))
  await screen.findByText(/原范围：甲乙两区/);expect(screen.queryByRole('button',{name:'接受并另建知识页'})).toBeNull();fireEvent.click(screen.getByLabelText('选定对照 1'))
  expect(screen.getByLabelText('处理分歧')).toBeDisabled();fireEvent.click(screen.getByLabelText('选定对照 2'));expect(screen.queryByRole('option',{name:'以新版取代选定旧结论'})).toBeNull();fireEvent.change(screen.getByLabelText('处理分歧'),{target:{value:'restrict'}});expect(btn('确认所选处理')).toBeDisabled()
  fireEvent.change(screen.getByLabelText('限定后的具体范围'),{target:{value:'本次仅甲区试点'}});fireEvent.click(btn('确认所选处理'))
  await waitFor(()=>expect(api).toHaveBeenCalledWith('/live/v2/meetings/s3/vaults/v/knowledge/new',{method:'POST',body:{action:'restrict',expected_revision:3,decision_token:'frozen',target_ids:['p1','p2'],scope:'本次仅甲区试点'}}))
  fireEvent.click(screen.getByText(/已留存知识与多场出处/));expect(screen.getByRole('link',{name:'来源会议：旧会二'})).toHaveAttribute('href','#meeting/s2?view=summary')
 })
 it('makes a condition-only change visible even when scope and conclusion are identical',async()=>{
  const same={...item,body:'共识结论',scope:'甲区',previous:[{id:'old',title:'早先建议',body:'共识结论',scope:'甲区',relation:'conflict',differences:[{field:'condition',old:'提交双份',new:'提交三份'}]}]}
  const api=vi.fn(async()=>({revision:5,items:[same]}))
  render(<VaultKnowledge api={api as VaultApi} mid="s" v={v}/>);fireEvent.click(screen.getByText('从会议留下可复用的知识'));fireEvent.click(btn('读取本场知识候选'))
  expect(await screen.findByText('使用前提有变化')).toBeVisible();expect(screen.getByText('之前：提交双份')).toBeVisible();expect(screen.getByText('本次：提交三份')).toBeVisible();expect(screen.getByLabelText('选定对照 1')).not.toBeChecked()
 })
 it('does not promote a meeting claim to external fact; rejection hides the same evidence',async()=>{
  let state='proposed';const api=vi.fn(async(path:string)=>{if(path.endsWith('/new'))state='rejected';return {revision:4,items:[{...item,type:'verification',state,eligible:true,external_sources:[],previous:[]}],groups:[]}})
  render(<VaultKnowledge api={api as VaultApi} mid="s" v={v}/>);fireEvent.click(screen.getByText('从会议留下可复用的知识'));fireEvent.click(btn('读取本场知识候选'))
  expect(await screen.findByRole('button',{name:'接受并另建知识页'})).toBeDisabled();fireEvent.click(btn('不采纳此建议'));await screen.findByText('没有需要处理的新知识建议。')
  expect(screen.queryByRole('button',{name:'不采纳此建议'})).toBeNull();expect(api).toHaveBeenCalledWith('/live/v2/meetings/s/vaults/v/knowledge/new',{method:'POST',body:{action:'reject',expected_revision:4,decision_token:'frozen'}})
 })
 it('never reconnects duplicate page ids and requires another explicit choice to retain user edits',async()=>{
  let multiple=true;const changed=vi.fn()
  const api=vi.fn(async(path:string,opt?:{method?:string;body?:{confirm_edits?:boolean}})=>{
    if(opt?.method==='POST'){if(!opt.body?.confirm_edits)throw new ApiError('检测到库内编辑，须再次明确保留编辑后重连',409);return {edited:true}}
    const c={path:'归档/移后.md',candidate:'safe',same_object:true}
    return {epoch:5,original_path:'原/页.md',candidates:multiple?[c,{...c,candidate:'duplicate',path:'副本/页.md'}]:[c]}
  })
  render(<VaultRelocation api={api as VaultApi} mid="m" aid="aid" v={v} onChanged={changed}/>);fireEvent.click(screen.getByText('已发布的页移动了？'));fireEvent.click(btn('查找此版本的新位置'))
  await screen.findByText(/未能唯一确认/);expect(screen.queryByRole('button',{name:'更新此版本的位置'})).toBeNull()
  multiple=false;fireEvent.click(btn('查找此版本的新位置'));fireEvent.click(await screen.findByLabelText(/已核对是同一原件/));fireEvent.click(btn('更新此版本的位置'))
  const retain=await screen.findByLabelText(/有我保留的编辑/);expect(btn('更新此版本的位置')).toBeDisabled();fireEvent.click(retain);fireEvent.click(btn('更新此版本的位置'))
  await waitFor(()=>expect(changed).toHaveBeenCalledTimes(1));expect(api).toHaveBeenCalledWith('/live/v2/meetings/m/vaults/v/exports/aid/relocation',{method:'POST',body:{candidate:'safe',confirmed:true,expected_epoch:5,confirm_edits:true}})
 })
 it('allows explicit rebinding after an in-place atomic save with confirm_edits required',async()=>{
  const changed=vi.fn()
  const api=vi.fn(async(_path:string,opt?:{method?:string})=>opt?.method==='POST'?{edited:true}:{epoch:6,original_path:'原/页.md',candidates:[{path:'原/页.md',candidate:'atomic-tok',same_object:false,same_path:true,atomic_saved:true}]})
  render(<VaultRelocation api={api as VaultApi} mid="m" aid="aid" v={v} onChanged={changed}/>)
  fireEvent.click(screen.getByText('已发布的页移动了？'));fireEvent.click(btn('查找此版本的新位置'))
  fireEvent.click(await screen.findByLabelText(/原位置编辑保存后的同页/))
  expect(btn('更新此版本的位置')).toBeDisabled()
  fireEvent.click(screen.getByLabelText(/有我保留的编辑/))
  fireEvent.click(btn('更新此版本的位置'))
  await waitFor(()=>expect(changed).toHaveBeenCalledTimes(1))
  expect(api).toHaveBeenCalledWith('/live/v2/meetings/m/vaults/v/exports/aid/relocation',{method:'POST',body:{candidate:'atomic-tok',confirmed:true,expected_epoch:6,confirm_edits:true}})
 })
 it('tracks known cost separately from the unpriced/uncertain budget; a blank rate is null, not zero',async()=>{
  const origin={revision:2,currency:'CNY',limit:'30',input_per_million:null,output_per_million:null,model:'合成模型',usage_cost:'0.015',uncertain_hold:'0.2',estimate:null,unpriced_calls:1,paused_reason:'当前模型没有完整价目'}
  const api=vi.fn(async(_path:string,opt?:{method?:string})=>opt?.method==='PUT'?{...origin,revision:3,limit:'31',input_per_million:'0'}:origin)
  render(<MinutesBudgetSettings api={api as unknown as LocalApi} meetings={[{id:'s',state:'ended',title:'合成会议'} as MeetingRecord]} meetingId="s"/>);expect(api).not.toHaveBeenCalled()
  fireEvent.click(screen.getByText('纪要预算与用量'));await screen.findByText(/未知不等于免费/);expect(screen.getByText(/不含额外复核或重试.*未知/)).toBeTruthy()
  fireEvent.change(screen.getByLabelText('本场费用上限'),{target:{value:'31'}});fireEvent.change(screen.getByLabelText('每百万输入 token 费率'),{target:{value:'0'}});fireEvent.click(btn('只保存预算，不启动生成'))
  await screen.findByText(/预算已保存/);expect(api).toHaveBeenCalledWith('/live/v2/meetings/s/minutes/budget',{method:'PUT',body:{expected_revision:2,currency:'CNY',limit:'31',input_per_million:'0',output_per_million:null}})
  expect(api.mock.calls.every(([p])=>p.endsWith('/budget'))).toBe(true)
 })
 it('does not report a save after a stale/denied budget response; retains typed cap for manual review',async()=>{
  const api=vi.fn(async(_path:string,opt?:{method?:string})=>{if(opt?.method==='PUT')throw new ApiError('预算已变更',409);return {revision:1,currency:'USD',model:'示例',limit:null,input_per_million:null,output_per_million:null,usage_cost:null,uncertain_hold:null,estimate:null,unpriced_calls:0}})
  render(<MinutesBudgetSettings api={api as unknown as LocalApi} meetings={[{id:'s',state:'ended',title:'合成会议'} as MeetingRecord]} meetingId="s"/>);fireEvent.click(screen.getByText('纪要预算与用量'))
  const cap=await screen.findByLabelText('本场费用上限');fireEvent.change(cap,{target:{value:'1e6'}});expect(btn('只保存预算，不启动生成')).toBeDisabled()
  fireEvent.change(cap,{target:{value:'2.125'}});fireEvent.click(btn('只保存预算，不启动生成'));await screen.findByText(/未确认保存/);expect(cap).toHaveValue('2.125');expect(screen.queryByText(/预算已保存/)).toBeNull()
 })
 it('only opens the registered attachment chunk, purges it on blur, and refuses unavailable text on reopen',async()=>{
  let allowed=true
  const api=vi.fn(async()=>{if(!allowed)throw Error('404');return {chunks:[{chunk_id:'before',text:'无关相邻段',locator_label:'第一页'},{chunk_id:'x',text:'仅授权查看的合成附件',locator_label:'第三页'}]}})
  render(<MinuteLocalAttachment api={api as unknown as LocalApi} base="/live/v2/meetings/s" locator={{doc_id:'d',chunk_id:'x'}}/>)
  expect(api).not.toHaveBeenCalled();fireEvent.click(btn('查看已登记的本机附件位置'));await screen.findByText('仅授权查看的合成附件');expect(screen.queryByText('无关相邻段')).toBeNull()
  act(()=>window.dispatchEvent(new Event('blur')));expect(screen.queryByText('仅授权查看的合成附件')).toBeNull();allowed=false;fireEvent.click(btn('查看已登记的本机附件位置'));await screen.findByText(/已撤权或原位置已变/)
  expect(api.mock.calls).toHaveLength(2);expect(screen.queryByText('仅授权查看的合成附件')).toBeNull()
 })
})
