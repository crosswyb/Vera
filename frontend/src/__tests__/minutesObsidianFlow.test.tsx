import {VaultTemplateDesigner} from '../components/settings/VaultTemplateDesigner'
import {VaultModelConsent} from '../components/meeting/VaultModelConsent'
import {describe,expect,it,vi} from 'vitest'
import {act,fireEvent,render,screen,waitFor,within} from '@testing-library/react'
import {MinutesWorkspace,PersonalNotes} from '../components/meeting/MinutesWorkspace'
import {LocalVaultLookup} from '../components/meeting/LocalVaultLookup'
import {VaultMeetingTools} from '../components/meeting/VaultMeetingTools'
import {VaultSettings} from '../components/settings/VaultSettings'
import {SettingsView} from '../components/settings/SettingsView'
import {VaultKnowledge} from '../components/meeting/VaultKnowledge'
import {ApiError} from '../lib/api'
import type {Vault,VaultApi} from '../lib/vaultTypes'

const v:Vault={id:'v-fake',name:'合成库',epoch:3,enabled:true,auto:false,outputs:['minutes','personal','note'],template:'project',folder:'会议',quotes:false,shared:false,read_folders:['试点'],match_folders:[],purposes:['ask']}
const index={vaults:[v],templates:[{id:'project',label:'项目例会',sections:['focus','actions']}]}
const refs=[{segment_id:'a',revision:4,relation:'reported',quote:'听说他来交。'},{segment_id:'b',revision:2,relation:'direct',quote:'你牵头准备邮件。',start_ms:6_000}]
const fact={id:'f-1',kind:'action',text:'准备邮件',status:'stated',source_refs:refs,fields:{},roles:{}}
const page={enabled:true,complete:true,revision:7,run:'r-1',state:'ready',total:1,items:[fact],coverage:{expected:4,extract:4,review:4,segments:4},next_cursor:null}
function workspace(fn:ReturnType<typeof vi.fn>){render(<MinutesWorkspace meetingId="synthetic" api={fn as VaultApi} native={false} onLocate={()=>{}}/>)}
function button(name:string|RegExp){return screen.getByRole('button',{name})}
describe('本机纪要和笔记库：显式操作边界',()=>{
  it('first page expands past two highlights and fetches the next cursor without changing order',async()=>{
    const paging={...page,total:4,items:[fact,{...fact,id:'b',text:'第二条'},{...fact,id:'c',text:'第三条'}],next_cursor:'e:3'}
    const api=vi.fn(async(path:string)=>path.includes('cursor=')?{...page,total:4,items:[{...fact,id:'d',text:'第四条'}]}:paging)
    workspace(api);await screen.findByText('准备邮件');expect(screen.queryByText('第三条')).toBeNull()
    fireEvent.click(button('展开其余 1 项重点'));expect(screen.getByText('第三条')).toBeTruthy()
    fireEvent.click(button('加载更多全场重点'));expect(await screen.findByText('第四条')).toBeTruthy()
    expect(api.mock.calls.at(-1)?.[0]).toContain('cursor=e%3A3')
  })
  it('outcome unknown never resends on render; explicit cost acknowledgement sends once',async()=>{
    const api=vi.fn(async()=>({...page,complete:false,state:'outcome_unknown',items:[]}));workspace(api)
    await screen.findByText(/上次请求是否已计费/)
    expect(api.mock.calls.length).toBe(1)
    fireEvent.click(button('确认可能重复计费，重新生成'))
    await waitFor(()=>expect(api).toHaveBeenCalledWith('/live/v2/meetings/synthetic/minutes/runs',{method:'POST',body:{confirm_resend:true}}))
  })
  it('speaker confirmation carries only the selected direct quote and does not assert a task role',async()=>{
    const api=vi.fn(async(path:string)=>path.endsWith('events')?{event_id:'synthetic-edit'}:page);workspace(api)
    fireEvent.click(await screen.findByRole('button',{name:'会后确认或更正'}))
    fireEvent.change(screen.getByLabelText('仅修改此项'),{target:{value:'speaker'}})
    fireEvent.change(screen.getByLabelText('确认内容'),{target:{value:'本人'}})
    expect(button('确认本项')).toBeDisabled()
    const list=screen.getByLabelText('依据的原话')
    expect(within(list).queryByText('听说他来交。')).toBeNull()
    fireEvent.change(list,{target:{value:'1'}});fireEvent.click(button('确认本项'))
    await waitFor(()=>expect(api).toHaveBeenCalledWith('/live/v2/meetings/synthetic/minutes/events',expect.objectContaining({body:expect.objectContaining({field:'speaker',value:'本人',source_index:1,fact_id:'f-1',expected_revision:7})})))
    expect(screen.queryByText('认领：本人')).toBeNull()
  })
  it('preserves private handwritten text and an optional explicit time; conflict does not replace draft',async()=>{
    const api=vi.fn(async(path:string)=>{if(path.endsWith('personal-notes'))return {notes:[]};throw new ApiError('修订冲突',409)})
    render(<PersonalNotes api={api as VaultApi} base="/live/v2/meetings/synthetic"/>)
    fireEvent.change(screen.getByLabelText('新手记'),{target:{value:'我个人的手记'}})
    fireEvent.change(screen.getByLabelText('时间点（可选）'),{target:{value:'00:01:12'}})
    fireEvent.click(button('保存手记'));await screen.findByText(/草稿已保留/)
    expect(screen.getByDisplayValue('我个人的手记')).toBeTruthy()
    expect(api).toHaveBeenCalledWith(expect.stringContaining('/personal-notes/'),expect.objectContaining({body:{text:'我个人的手记',offset_ms:72000,expected_revision:0}}))
    expect(api.mock.calls.every(([p])=>!p.includes('vaults')&&!p.includes('exports'))).toBe(true)
  })
  it('shows Chinese feedback and keeps the draft intact when saving exceeds payload limit (413)',async()=>{
    const api=vi.fn(async(path:string)=>{if(path.endsWith('personal-notes'))return {notes:[]};throw new ApiError('请求内容超过本机允许上限，请精简后重试。',413)})
    render(<PersonalNotes api={api as VaultApi} base="/live/v2/meetings/synthetic"/>)
    fireEvent.change(screen.getByLabelText('新手记'),{target:{value:'超长合成草稿内容'}})
    fireEvent.click(button('保存手记'))
    await screen.findByText(/超过本机允许上限/)
    expect(screen.getByDisplayValue('超长合成草稿内容')).toBeTruthy()
  })
  it('does not search notes until explicitly requested, preserves lineage & pages, clears on scope change',async()=>{
    const api=vi.fn(async(path:string,opts?:{body?:{cursor?:number}})=>path==='/live/v2/vaults'?index:
      {source:'本机全文索引',results:[{text:opts?.body?.cursor?'第二页':'手写的阶段界限',path:'合成.md',line:2,source:'笔记记录'}],next_cursor:opts?.body?.cursor?null:25,total:26,ignored:0})
    render(<LocalVaultLookup api={api as VaultApi} purpose="ask"/>)
    expect(api).not.toHaveBeenCalled()
    fireEvent.click(button('查我的笔记 · 问答'));const q=await screen.findByLabelText('笔记关键词')
    fireEvent.change(q,{target:{value:'界限'}});expect(api).toHaveBeenCalledTimes(1)
    fireEvent.click(button('仅本次检索'));await screen.findByText('手写的阶段界限')
    expect(api).toHaveBeenCalledWith('/live/v2/vaults/v-fake/search',{method:'POST',body:{query:'界限',purpose:'ask',explicit:true}})
    fireEvent.click(button('继续查看匹配'));await screen.findByText('第二页')
    act(()=>window.dispatchEvent(new Event('vera-vaults-changed')));expect(screen.queryByText('手写的阶段界限')).toBeNull()
  })
  it('a write grant alone cannot search; nothing is sent to model or external APIs',async()=>{
    const api=vi.fn(async()=>({vaults:[{...v,read_folders:[],purposes:[]}],templates:[]}))
    render(<LocalVaultLookup api={api as VaultApi} purpose="verify"/>);fireEvent.click(button('查我的笔记 · 查证线索'))
    await screen.findByText(/没有为这项用途授权/);expect(screen.queryByRole('button',{name:'仅本次检索'})).toBeNull();expect(api).toHaveBeenCalledTimes(1)
  })
  it('publishes only after receipt-bound preview, excludes private notes by default and surfaces partial failure',async()=>{
    const api=vi.fn(async(path:string,o?:{body?:{mode?:string}})=>path==='/live/v2/vaults'?index:o?.body?.mode==='preview'?{items:[{kind:'minutes',state:'preview',content:'# 合成预览',path:'试点.md'}],receipt:'frozen'}:{complete:false,items:[{kind:'minutes',state:'failed',message:'空间不足'}]})
    render(<VaultMeetingTools api={api as VaultApi} meetingId="s"/>)
    await screen.findByLabelText('目标笔记库');expect(screen.getByLabelText('我写的手记')).not.toBeChecked()
    expect(screen.queryByRole('button',{name:'写入本机库'})).toBeNull()
    fireEvent.click(button('预览内容与目标'));await screen.findByText('# 合成预览')
    fireEvent.click(button('写入本机库'));await screen.findByText(/部分文件未写入/)
    expect(api).toHaveBeenCalledWith('/live/v2/meetings/s/exports',{method:'POST',body:{vault_id:'v-fake',mode:'publish',kinds:['minutes','personal'],receipt:'frozen'}})
  })
  it('manually accepting a knowledge item uses its revision, without any implicit writes on expand',async()=>{
    const api=vi.fn(async()=>({revision:9,items:[{id:'k',type:'method',title:'先校准',body:'校准后复测',scope:'仅试点',reason:'设备更换',state:'proposed',eligible:true,evidence_count:2}]}))
    render(<VaultKnowledge v={{...v,outputs:['knowledge']}} mid="s" api={api as VaultApi}/>);fireEvent.click(screen.getByText('从会议留下可复用的知识'))
    expect(api).not.toHaveBeenCalled();fireEvent.click(button('读取本场知识候选'));await screen.findByText('先校准')
    expect(api).toHaveBeenCalledTimes(1);fireEvent.click(button('接受并另建知识页'))
    await waitFor(()=>expect(api).toHaveBeenCalledWith('/live/v2/meetings/s/vaults/v-fake/knowledge/k',{method:'POST',body:{action:'accept',expected_revision:9}}))
  })
  it('requires separate audio opt-in, shows track receipt and never offers playback or Markdown for audio',async()=>{
    const api=vi.fn(async(path:string)=>path==='/live/v2/vaults'?{...index,vaults:[{...v,outputs:['audio']}]}:{items:[{id:'t1',kind:'audio',state:'preview',track:'麦克风音轨',path:'轨道.m4a',duration_ms:1250,sha256:'synthetic-hash',bytes:2048,content:'synthetic track receipt'}],receipt:'r'})
    render(<VaultMeetingTools api={api as VaultApi} meetingId="synthetic"/>)
    const choice=await screen.findByRole('checkbox',{name:'录音'});expect(choice).not.toBeChecked();expect(button('预览内容与目标')).toBeDisabled()
    fireEvent.click(choice);fireEvent.click(button('预览内容与目标'));expect(await screen.findByText(/麦克风音轨/)).toBeTruthy()
    expect(screen.getByText(/synthetic-hash/)).toBeTruthy();expect(screen.queryByRole('button',{name:/打开这份文件/})).toBeNull()
    expect(screen.queryByText('查看将写入的 Markdown')).toBeNull()
  })
  it('data-only template requires explicit apply and rejects reserved system keys',()=>{
    const apply=vi.fn();render(<VaultTemplateDesigner onApply={apply}/>)
    fireEvent.click(screen.getByText('自定义标题、日期、属性、标签和任务样式'));fireEvent.change(screen.getByLabelText('模板名称'),{target:{value:'合成评审'}})
    fireEvent.change(screen.getByLabelText('标签（每行一个）'),{target:{value:'试点/验证'}});fireEvent.click(button('增加一项文本属性'))
    fireEvent.change(screen.getByLabelText('属性名 1'),{target:{value:'veraScope'}});fireEvent.change(screen.getByLabelText('属性值 1'),{target:{value:'本地'}})
    fireEvent.click(button('应用到本次设置草稿'));expect(apply).not.toHaveBeenCalled()
    fireEvent.change(screen.getByLabelText('属性名 1'),{target:{value:'地区'}});fireEvent.click(button('应用到本次设置草稿'))
    expect(apply).toHaveBeenCalledWith(expect.objectContaining({name:'合成评审',tags:['试点/验证'],properties:{'地区':'本地'}}))
  })
  it('requires explicit acknowledgement before saving any read grant independently of write consent',async()=>{
    const api=vi.fn(async()=>({...index,vaults:[{...v,enabled:false,outputs:[],read_folders:[],match_folders:[],purposes:[]}]}))
    render(<VaultSettings api={api as VaultApi}/>);await screen.findByText(/仅登记了库/)
    fireEvent.click(screen.getByText('独立设置：匹配目录与读取正文'))
    fireEvent.change(screen.getByLabelText('允许查正文的目录'),{target:{value:'试点'}});fireEvent.click(screen.getByLabelText('问答'))
    expect(button('保存此库设置')).toBeDisabled();fireEvent.click(screen.getByLabelText(/我已核对库/));fireEvent.click(button('保存此库设置'))
    await waitFor(()=>expect(api).toHaveBeenCalledWith('/live/v2/vaults/v-fake',expect.objectContaining({method:'PUT',body:expect.objectContaining({expected_epoch:3,enabled:false,auto:false,read_folders:['试点'],match_folders:[],purposes:['ask'],ack_local_visibility:true})})))
  })
  it('selects or preserves only the discriminated field, carries no invented candidate value',async()=>{
    const api=vi.fn(async(path:string)=>path.endsWith('events')?{event_id:'evt'}:{...page,items:[{...fact,variants:{quantity:[{value:'两例',source_refs:[refs[1]]},{value:'三例',source_refs:[refs[0]]}]}}]})
    workspace(api);await screen.findByText('数量有不同表述');fireEvent.click(screen.getByText('数量有不同表述'))
    expect(api).toHaveBeenCalledTimes(1);fireEvent.click(button('采用「三例」'))
    await waitFor(()=>expect(api).toHaveBeenCalledWith('/live/v2/meetings/synthetic/minutes/events',{method:'POST',body:{action:'choose_variant',key:expect.any(String),fact_id:'f-1',expected_revision:7,field:'quantity',variant_index:1}}))
    await screen.findByText('数量有不同表述');fireEvent.click(screen.getByText('数量有不同表述'));fireEvent.click(button('保留数量并列'))
    await waitFor(()=>expect(api).toHaveBeenCalledWith('/live/v2/meetings/synthetic/minutes/events',{method:'POST',body:{action:'keep_variants',key:expect.any(String),fact_id:'f-1',expected_revision:7,field:'quantity'}}))
  })
  it('deletes the private note only after explicit, version-bound confirmation',async()=>{
    let removed=false
    const api=vi.fn(async(path:string,opts?:{method?:string})=>{if(opts?.method==='DELETE')removed=true;return {notes:removed?[]:[{id:'n',revision:3,text:'私有手记'}]}})
    render(<PersonalNotes api={api as VaultApi} base="/live/v2/meetings/s"/>)
    fireEvent.click((await screen.findAllByText('私有手记'))[0]);fireEvent.click(button('删除这条手记…'))
    expect(removed).toBe(false);fireEvent.click(button('确认删除本机手记'));await screen.findByText(/已删除本机手记；不会删除/)
    expect(api).toHaveBeenCalledWith('/live/v2/meetings/s/personal-notes/n',{method:'DELETE',body:{expected_revision:3}})
    expect(api.mock.calls.every(([path])=>!path.includes('/vault'))).toBe(true)
  })
  it('never sends when choosing a block or previewing; confirms resolved endpoint and raw content only once',async()=>{
    const row={path:'合成/页.md',line:5,text:'原文：只含试点',source:'笔记记录',vault_lineage:{block_id:'bsyn'}}
    const preview={ticket:'opaque-demo',recipient:{name:'合成接收方',endpoint:'https://example.invalid/only'},question:'试点范围？',purpose:'ask',selected:[row],expires_in:300}
    const api=vi.fn(async(path:string)=>path.endsWith('preview')?preview:{text:'仅试点。',kind:'vault_derived'})
    render(<VaultModelConsent api={api as VaultApi} mid="m" vid="v" purpose="ask" rows={[row]} lookup="试点范围？"/>)
    fireEvent.click(button('另行选择笔记片段交给模型…'));fireEvent.click(screen.getByRole('checkbox'));expect(api).not.toHaveBeenCalled()
    fireEvent.click(button('先核对将发给谁及具体内容'));expect(await screen.findByText(/完整目标：https:\/\/example.invalid\/only/)).toBeTruthy()
    expect(api.mock.calls.every(([p])=>!p.endsWith('send'))).toBe(true)
    fireEvent.click(button('同意仅这一次发送到上述目标'));await screen.findByText('仅试点。')
    expect(api).toHaveBeenCalledWith('/live/v2/meetings/m/vaults/v/model-send',{method:'POST',body:{ticket:'opaque-demo',consent:true}})
    expect(screen.queryByRole('button',{name:/同意仅这一次/})).toBeNull()
  })
  it('refuses a model send if the preview omits the resolved endpoint',async()=>{
    const api=vi.fn(async()=>({ticket:'opaque',recipient:{name:'未核接收方'},selected:[],expires_in:300}))
    render(<VaultModelConsent api={api as VaultApi} mid="m" vid="v" purpose="verify" rows={[{path:'测试.md',line:1,text:'试点',source:'笔记',vault_lineage:{block_id:'b'}}]} lookup="是否？"/>)
    fireEvent.click(button('另行选择笔记片段交给模型…'));fireEvent.click(screen.getByRole('checkbox'));fireEvent.click(button('先核对将发给谁及具体内容'))
    await screen.findByText(/无法核对实际接收方和内容/)
    expect(screen.queryByRole('button',{name:/同意仅这一次/})).toBeNull();expect(api).toHaveBeenCalledTimes(1)
  })
  it('mounts VaultSettings in SettingsView output tab when minutesV2Enabled is true even though /settings omits capabilities',async()=>{
    const api=vi.fn(async(path:string)=>path==='/live/v2/vaults'?index:path.includes('preferences')?{preferences:[],candidates:[]}:{})
    const common={
      api:api as VaultApi,activeTab:'output' as const,isOwner:true,nativeAvailable:true,nativeState:null,
      effectiveTheme:'light' as const,themePreference:'light' as const,layoutPreference:'a' as const,densityPreference:'comfortable' as const,
      storageRefreshSeq:0,settings:{revision:1,editable:true,model:{},search:{},speech:{}} as never,
      onTabChange:vi.fn(),onSettingsUpdated:vi.fn(),onReloadSettings:vi.fn(),onThemePreferenceChange:vi.fn(),
      onLayoutPreferenceChange:vi.fn(),onDensityPreferenceChange:vi.fn(),onNotify:vi.fn(),onBack:vi.fn(),
      onOpenTranscriptSource:vi.fn(),onOpenSummaryRevision:vi.fn(),
    }
    const {rerender}=render(<SettingsView {...common} minutesV2Enabled={false}/>)
    expect(screen.queryByText(/个人笔记库|Obsidian/)).toBeNull()
    rerender(<SettingsView {...common} minutesV2Enabled={true}/>)
    expect(await screen.findByText(/合成库/)).toBeTruthy()
  })
})
