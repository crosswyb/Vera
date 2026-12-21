import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeAll, afterAll, expect, it, vi } from 'vitest'
import { SpeakerReview } from '../components/meeting/SpeakerReview'
import { ApiError } from '../lib/api'
import type { LocalApi } from '../components/meeting/LocalMeetingMaterials'
import type { ReviewItem, ReviewView, Ref } from '../components/meeting/speakerReviewModel'
import type { TranscriptSegment } from '../lib/types'

// jsdom does not implement native modal presentation; the real top layer is exercised in Chromium.
const modalPrototype=HTMLDialogElement.prototype
const originalShow=Object.getOwnPropertyDescriptor(modalPrototype,'showModal'), originalClose=Object.getOwnPropertyDescriptor(modalPrototype,'close')
beforeAll(()=>{
  Object.defineProperty(modalPrototype,'showModal',{configurable:true,value:function(this:HTMLDialogElement){this.open=true}})
  Object.defineProperty(modalPrototype,'close',{configurable:true,value:function(this:HTMLDialogElement){this.open=false}})
})
afterAll(()=>{
  if(originalShow)Object.defineProperty(modalPrototype,'showModal',originalShow);else Reflect.deleteProperty(modalPrototype,'showModal')
  if(originalClose)Object.defineProperty(modalPrototype,'close',originalClose);else Reflect.deleteProperty(modalPrototype,'close')
})
afterEach(cleanup)
const a = { segment_id: 'a', revision: 1 }
const b = { segment_id: 'b', revision: 1 }
const row = (ref: Ref): TranscriptSegment => ({ ...ref, meeting_id: 'm', type: 'transcript.final', source: 'microphone',
  text: '合成原话 ' + ref.segment_id, audio_start_ms: 1000, audio_end_ms: 2000 })
const item = (ref: Ref): ReviewItem => ({ ...ref, state: 'anonymous', group: 'g2', attribution_version: 0, source: 'microphone' })
const view = (items: ReviewItem[], version = 1): ReviewView => ({state:'meeting_only',authorization_version:version,items})
function props(api: ReturnType<typeof vi.fn>, refs = [a,b]) {
  return { api: api as LocalApi, meetingId:'m', segments: refs.map(row), permissionCurrent: () => true, canEnable: true, onInspect: vi.fn() }
}
function click(name: string) { fireEvent.click(screen.getByRole('button',{ name })) }
function open() { click('校对本场发言人') }
function select(id: string) { fireEvent.click(screen.getByRole('checkbox',{name:'选择原话：合成原话 ' + id})) }
function nameLocal() { fireEvent.change(screen.getByLabelText('本场称呼'), {target:{value:'合成称呼'}}) }
function choose() { select('a'); nameLocal(); click('预览改动') }
const previewId = 'a'.repeat(32)

it('requires specific meeting-only consent before enabling; never probes while collapsed', async () => {
  const api = vi.fn().mockResolvedValueOnce({state:'off', authorization_version:0, items:[]})
    .mockResolvedValueOnce({state:'meeting_only',authorization_version:1}).mockResolvedValueOnce(view([]))
  render(<SpeakerReview {...props(api, [])} />)
  expect(api).not.toHaveBeenCalled(); open()
  expect(await screen.findByRole('button',{name:'仅区分本场'})).toBeDisabled()
  fireEvent.click(screen.getByRole('checkbox')); click('仅区分本场')
  await screen.findByText('尚无可校对的稳定原话。实时转写不受影响。')
  expect(api.mock.calls[1][1].body).toEqual({enabled:true,expected_version:0})
})
it('only labels the exact previewed refs; undo uses the operation receipt and rereads', async () => {
  let named = false
  const api = vi.fn(async(path, {body}) => {
    if (path.endsWith('/view')) return view([{...item(a), ...(named ? {state:'confirmed',display_name:'合成称呼',attribution_version:1} : {})},item(b)])
    if (path.endsWith('/preview')) return {preview_id:previewId,action:'label',display_name:'合成称呼',authorization_version:1,items:[item(a)]}
    if (path.endsWith('/apply') || path.endsWith('/undo')) { named=path.endsWith('/apply'); return {operation_id:body.operation_id,authorization_version:1} }
  })
  render(<SpeakerReview {...props(api)} />);open(); await screen.findByText('合成原话 a')
  choose(); const yes=await screen.findByRole('button',{name:'确认更改这 1 段'})
  expect(api.mock.calls[1][1].body.refs).toEqual([a]); expect(api.mock.calls.length).toBe(2)
  fireEvent.click(yes)
  await screen.findByText(/合成称呼 · 已确认/)
  click('撤销上一次标注')
  await screen.findByText('已撤销本次标注。')
  expect(screen.queryByText(/合成称呼 · 已确认/)).toBeNull()
  expect(api.mock.calls.find(([p])=>p.endsWith('/undo'))![1].body.previous_operation_id).toBe(
    api.mock.calls.find(([p])=>p.endsWith('/apply'))![1].body.operation_id)
  expect(api.mock.calls.every(([, options])=>options.fresh===true)).toBe(true)
})
it('does not assign names to overlaps, unknown items or unexpected projections', async () => {
  const api=vi.fn().mockResolvedValue(view([{...item(a),state:'multiple',display_name:'不展示'}, {...item(b),state:'unresolved',display_name:'也不展示'}]))
  render(<SpeakerReview {...props(api)}/>); open()
  expect(await screen.findByText(/多人发言 · 待核对/)).toBeInTheDocument()
  expect(screen.getAllByRole('checkbox').every(e=> (e as HTMLInputElement).disabled)).toBe(true)
  expect(screen.queryByText(/不展示/)).toBeNull()
})
it('fails closed on a conflict or refusal and clears pending names instead of auto-retrying', async () => {
  const api=vi.fn().mockResolvedValueOnce(view([item(a),item(b)])).mockRejectedValueOnce(new ApiError('changed',409))
  render(<SpeakerReview {...props(api)}/>);open();await screen.findByText('合成原话 a');choose()
  await screen.findByText('原话、授权或标注已变更。请刷新并重新预览。')
  expect(screen.queryByLabelText('本场称呼')).toBeNull()
  expect(api.mock.calls.filter(([p])=>p.endsWith('/apply'))).toHaveLength(0)
})
it('discards late replies on revision change and clears the panel when backgrounded', async () => {
  let finish!: (v:ReviewView)=>void
  const api=vi.fn().mockImplementationOnce(()=>new Promise(resolve=>{finish=resolve})).mockResolvedValue(view([item({...a,revision:2})]))
  const p=props(api,[a]); const ui=render(<SpeakerReview {...p}/>);open()
  ui.rerender(<SpeakerReview {...p} segments={[row({...a,revision:2})]}/>)
  await screen.findByText('合成原话 a')
  await act(async()=>finish(view([{...item(a),state:'confirmed',display_name:'过期称呼'}])))
  expect(screen.queryByText(/过期称呼/)).toBeNull()
  fireEvent(window,new Event('blur')); expect(screen.queryByText('合成原话 a')).toBeNull()
})
it('collects an explicit cross-page preview without extending it to later utterances', async () => {
  const refs=Array.from({length:14},(_,i)=>({segment_id:'seg'+i, revision:1}))
  const api=vi.fn().mockResolvedValueOnce(view(refs.map(item))).mockImplementationOnce(async(_p,{body})=>({
    preview_id:previewId,action:'label',display_name:'合成称呼',authorization_version:1,items:body.refs.map(item),
  }))
  const p=props(api,refs); const ui=render(<SpeakerReview {...p}/>);open()
  await screen.findByText('合成原话 seg0');select('seg0');click('下一页');select('seg13');nameLocal();click('预览改动')
  const confirm=await screen.findByRole('button',{name:'确认更改这 2 段'})
  ui.rerender(<SpeakerReview {...p} segments={[...p.segments,row({segment_id:'later',revision:1})]}/>)
  expect(confirm).toBeInTheDocument()
  expect(screen.getByRole('button',{name:'载入新发言并重新选择'})).toBeInTheDocument()
  expect(api.mock.calls[1][1].body.refs.map((r:Ref)=>r.segment_id)).toEqual(['seg0','seg13'])
})
it('stops showing old labels immediately on local revocation, even if the request fails', async () => {
  let reject!: (e:Error)=>void
  const api=vi.fn().mockResolvedValueOnce(view([{...item(a),state:'confirmed',display_name:'本场旧称呼'}]))
    .mockImplementationOnce(()=>new Promise((_resolve,r)=>{reject=r}))
  render(<SpeakerReview {...props(api,[a])}/>);open();await screen.findByText(/本场旧称呼 · 已确认/)
  click('停用本场分人');click('确认停用')
  expect(screen.queryByText(/本场旧称呼/)).toBeNull()
  await act(async()=>reject(new ApiError('denied',404)))
  await waitFor(()=>expect(screen.getByRole('status')).toHaveTextContent('当前无法核对权限'))
  expect(screen.queryByText(/本场旧称呼/)).toBeNull()
})

import { SpeakerNamedReading, SpeakerEvidenceName } from '../components/meeting/SpeakerOutputs'

it('renders a confirmed local evidence name only on a deliberate fresh, revision-bound read', async()=>{
  const api=vi.fn().mockResolvedValueOnce(view([{...item(a),state:'confirmed',display_name:'合成校对名'}]))
    .mockResolvedValueOnce(view([{...item(a),state:'multiple',display_name:'不许用'}]))
  render(<SpeakerEvidenceName api={api as LocalApi} meetingId="m" grantVersion={1} current={()=>true} source={a} />)
  expect(api).not.toHaveBeenCalled();click('核对本场署名')
  await screen.findByText('本场人工确认：合成校对名')
  click('核对本场署名');await screen.findByText('没有可用的本场人工署名。')
  expect(screen.queryByText(/合成校对名|不许用/)).toBeNull()
  expect(api.mock.calls[0][1].body).toEqual({refs:[a]})
})
it('never writes a named reading on mount or using a revoked grant with a non-zero version',async()=>{
  const api=vi.fn().mockResolvedValueOnce({state:'off',authorization_version:2,items:[]})
  render(<SpeakerNamedReading api={api as LocalApi} meetingId="m" grantVersion={2} current={()=>true} canGenerate/>)
  expect(api).not.toHaveBeenCalled()
  click('另生成已确认署名稿…');await screen.findByText('本场未授权生成实名稿。')
  expect(screen.queryByRole('button',{name:'确认生成本机实名稿'})).toBeNull()
  expect(api.mock.calls.every(([url])=>url.endsWith('/view'))).toBe(true)
})
it('requires a second explicit choice to generate a separate local reading, never creates a file link',async()=>{
  const filename='7'.repeat(32)+'.html'
  const api=vi.fn().mockResolvedValueOnce(view([])).mockResolvedValueOnce({
    state:'ready',ready:true,cleanup_pending:true,filename,
  })
  render(<SpeakerNamedReading api={api as LocalApi} meetingId="m" grantVersion={1} current={()=>true} canGenerate/>)
  click('另生成已确认署名稿…');fireEvent.click(await screen.findByRole('button',{name:'确认生成本机实名稿'}))
  await screen.findByText(/受管实名稿已生成：.*磁盘上可能仍有旧姓名/)
  expect(api.mock.calls[1][1].body).toEqual({expected_authorization_version:1})
  expect(screen.queryByRole('link')).toBeNull()
})

it('does not allow an incomplete or invalidated speaker basis to be selected',async()=>{
  const api=vi.fn().mockResolvedValue(view([{...item(a),state:'unresolved',basis_state:'awaiting_coverage'},{...item(b),state:'unresolved',review_required:true}]))
  render(<SpeakerReview {...props(api)}/>);open()
  await screen.findByText(/等待分人覆盖/); expect(screen.getByText(/原依据已变化/)).toBeInTheDocument()
  expect(screen.getAllByRole('checkbox').every(e=>(e as HTMLInputElement).disabled)).toBe(true)
})

import { SpeakerReadingPreview } from '../components/meeting/SpeakerReadingPreview'
const namedFile='3'.repeat(32)+'.html'
const namedDoc={filename:namedFile,authorization_version:1,sha256:'4'.repeat(64),title:'本机复核',notice:'仅限本次复核',
  blocks:[{kind:'speech',name:'合成甲',time:'00:03',paragraphs:[{ordinal:1,text:'<b>这里是原话</b>'}]}]}
const readingStatus={state:'ready',ready:true,cleanup_pending:false,filename:namedFile}
it('reads a registered physical artifact as text only; blur immediately clears it',async()=>{
  const api=vi.fn().mockResolvedValueOnce(readingStatus).mockResolvedValueOnce(namedDoc)
  render(<SpeakerReadingPreview api={api as LocalApi} route="/owned/named-reading" version={1} current={()=>true}/>)
  expect(api).not.toHaveBeenCalled();click('在本机阅读实名稿')
  const para=await screen.findByText('<b>这里是原话</b>')
  expect(para.querySelector('b')).toBeNull();expect(screen.queryByRole('link')).toBeNull()
  expect(api.mock.calls[1][0]).toBe('/owned/named-reading/read');expect(api.mock.calls[1][1].body).toEqual({filename:namedFile,expected_authorization_version:1})
  fireEvent(window,new Event('blur'));expect(screen.queryByText('合成甲')).toBeNull()
})
it('does not load an unknown path, stale response or withdrawn reading',async()=>{
  let finish!:(v:typeof namedDoc)=>void
  const api=vi.fn().mockResolvedValueOnce({...readingStatus,filename:'other-file'}).mockResolvedValueOnce(readingStatus)
    .mockImplementationOnce(()=>new Promise(r=>{finish=r}))
  render(<SpeakerReadingPreview api={api as LocalApi} route="/owned/named-reading" version={1} current={()=>true}/>)
  click('在本机阅读实名稿');await screen.findByText(/没有可阅读的有效实名稿/)
  expect(api).toHaveBeenCalledTimes(1);click('在本机阅读实名稿')
  await waitFor(()=>expect(finish).toBeTypeOf('function'));fireEvent(window,new Event('blur'));await act(async()=>finish(namedDoc))
  expect(screen.queryByText('合成甲')).toBeNull();expect(screen.queryByRole('article')).toBeNull()
})

import { SpeakerProfileSettings } from '../components/settings/SpeakerProfileSettings'
const profile={profile_id:'a'.repeat(32),version:7,state:'available',matching_available:false,samples:{waiting_vault:1,prepared:0,active:0,cleanup_pending:0,removed:0}}
it('separates waiting for native storage from usable matching and explicitly confirms forgetting',async()=>{
  const api=vi.fn().mockResolvedValueOnce({voice_matching:'not_validated',profiles:[profile]})
    .mockResolvedValueOnce({}).mockResolvedValueOnce({voice_matching:'not_validated',profiles:[{...profile,state:'forgotten',version:8,samples:{...profile.samples,waiting_vault:0,cleanup_pending:1}}]})
  render(<SpeakerProfileSettings api={api as LocalApi} current={()=>true}/>)
  expect(api).not.toHaveBeenCalled();click('查看本机档案状态');await screen.findByText(/待原生保管 1/)
  click('忘记声音');expect(api).toHaveBeenCalledTimes(1);click('确认忘记声音')
  await screen.findByText(/待清理 1/);expect(api.mock.calls[1][1].body).toEqual({action:'forget_voice',expected_profile_version:7})
  expect(screen.queryByRole('button',{name:'恢复档案'})).toBeNull()
})
it('does not use an inconsistent profile list or restore settings after loss of scope',async()=>{
  let finish!:(r:unknown)=>void
  const api=vi.fn().mockResolvedValueOnce({voice_matching:'not_validated',profiles:[{...profile,matching_available:true}]})
    .mockImplementationOnce(()=>new Promise(r=>{finish=r}))
  render(<SpeakerProfileSettings api={api as LocalApi} current={()=>true}/>)
  click('查看本机档案状态');await screen.findByText(/未能核对档案/)
  click('查看本机档案状态');await waitFor(()=>expect(finish).toBeTypeOf('function'))
  fireEvent(window,new Event('blur')); await act(async()=>finish({voice_matching:'not_validated',profiles:[profile]}))
  expect(screen.queryByText(/本机档案 aaaaaaaa/)).toBeNull()
})

import { SpeakerEnrollment } from '../components/meeting/SpeakerEnrollment'
const enSources=[{item:{...item(a),state:'confirmed' as const,display_name:'合成甲',attribution_version:3},text:'甲的原话'},
  {item:{...item(b),state:'confirmed' as const,display_name:'合成乙',attribution_version:2},text:'乙的原话'}]
it('does not enroll by naming; requires per-source separate local consent, explicit target and exact versions',async()=>{
  const api=vi.fn().mockResolvedValueOnce({voice_matching:'not_validated',profiles:[]})
    .mockResolvedValueOnce({voice_matching:'not_validated',results:[{state:'waiting_vault'}]})
  render(<SpeakerEnrollment api={api as LocalApi} meetingId="m" grant={4} current={()=>true} sources={enSources}/>)
  expect(api).not.toHaveBeenCalled();click('另行登记声音样本…')
  await screen.findByRole('checkbox',{name:'保留来源：甲的原话'})
  expect(screen.getAllByRole('checkbox').every(x=>!(x as HTMLInputElement).checked)).toBe(true)
  fireEvent.click(screen.getByRole('checkbox',{name:'保留来源：甲的原话'}))
  expect(screen.getByRole('button',{name:'核对所选保管范围'})).toBeDisabled()
  fireEvent.change(screen.getByLabelText(/保存到/),{target:{value:'new'}})
  fireEvent.change(screen.getByLabelText(/本人同意的本地凭据编号/),{target:{value:'local-qaConsent123456'}})
  const expiry=new Date(Date.now()+86400000).toISOString().slice(0,16)
  fireEvent.change(screen.getByLabelText(/保管截至/),{target:{value:expiry}})
  click('核对所选保管范围');expect(api).toHaveBeenCalledTimes(1);click('确认仅保管所选样本')
  await screen.findByText('合成甲：已登记，待本机保管')
  const input=api.mock.calls[1][1].body.entries
  expect(input).toHaveLength(1);expect(input[0]).toMatchObject({reference:a,expected_attribution_version:3,expected_authorization_version:4,
    expected_profile_version:0,consent:{purposes:['enroll'],match_meetings:[]}})
})

import { SpeakerPersonEvidence } from '../components/meeting/SpeakerPersonEvidence'
const evidenceProps={meetingId:'m',grant:4,ended:true,current:()=>true,
  item:{...item(a),state:'confirmed' as const,display_name:'合成乙',attribution_version:3,evidence_link_version:2},text:'本段合成原话'}
const personChoice={person_id:'a'.repeat(32),meeting_id:'m',display_name:'合成乙',reference:a}
const q={...personChoice,authorization_version:4,attribution_version:3,link_version:3,start_ms:0,end_ms:500,quote:'本段合成原话',classification:'quote_only'}
it('never automatically resolves a name to a person, and explicitly binds only one local quote',async()=>{
  const api=vi.fn().mockResolvedValueOnce({state:'choose_person',choices:[personChoice,{...personChoice,person_id:'b'.repeat(32),reference:b}]})
    .mockResolvedValueOnce({state:'linked',link_version:3}).mockResolvedValueOnce({state:'confirmed_quotes',quotes:[q]})
  render(<SpeakerPersonEvidence {...evidenceProps} api={api as LocalApi}/>)
  expect(api).not.toHaveBeenCalled();click('本机人物原话证据')
  await screen.findByText(/同名不代表同一人/);expect(screen.getByRole('button',{name:'核对人物关联'})).toBeDisabled()
  fireEvent.change(screen.getByLabelText('将本段关联到'),{target:{value:personChoice.person_id}})
  click('核对人物关联');expect(api).toHaveBeenCalledTimes(1);click('确认关联本段')
  await screen.findByText(/仅本场人工关联的原话/)
  expect(api.mock.calls[0][1].body).toEqual({exact_name:'合成乙'})
  expect(api.mock.calls[1][1].body).toEqual({reference:a,expected_attribution_version:3,expected_authorization_version:4,expected_link_version:2,
    create_person:false,person_id:personChoice.person_id,confirmed:true,classification:'quote_only'})
})
it('rejects an unexpected cross-meeting result and never requests historical or external evidence',async()=>{
  const api=vi.fn().mockResolvedValueOnce({state:'confirmed_quotes',quotes:[{...q,meeting_id:'another',quote:'不显示别场原话'}]})
  render(<SpeakerPersonEvidence {...evidenceProps} api={api as LocalApi}/>);click('本机人物原话证据')
  await screen.findByText(/版本、授权或原话已变/);expect(screen.queryByText(/不显示别场原话/)).toBeNull()
  expect(api).toHaveBeenCalledTimes(1);expect(api.mock.calls[0][1].body).toEqual({exact_name:'合成乙'})
})

import { SpeakerMeetingScope } from '../components/meeting/SpeakerMeetingScope'
it('requires independently scoped meeting authorization and never presents matching as active',async()=>{
  const api=vi.fn().mockResolvedValueOnce({version:4,scope:'recorded',available:false,may_enable:false})
    .mockResolvedValueOnce({scope:'off',version:5,available:false})
    .mockResolvedValueOnce({version:5,scope:'off',available:false,may_enable:true})
  render(<SpeakerMeetingScope api={api as LocalApi} meetingId="m" current={()=>true}/>)
  expect(api).not.toHaveBeenCalled();click('核对本场使用档案的授权');await screen.findByText(/已登记。当前不执行声音比对/)
  click('撤回本场授权…');expect(api).toHaveBeenCalledTimes(1);click('确认撤回本场范围');await screen.findByText(/未登记。当前不执行声音比对/)
  expect(api.mock.calls[1][1].body).toEqual({enabled:false,expected_version:4})
})

import {SpeakerHistoryConsent} from '../components/meeting/SpeakerHistoryConsent'
it('requires source-side consent for exactly one historical quote and does not search any other meeting',async()=>{
  const person='a'.repeat(32),path='/live/v2/meetings/m/speaker-evidence/'
  const expiry=Math.floor(Date.now()/1000)+86400
  const api=vi.fn().mockResolvedValueOnce({person_id:person,version:2,scope:'off',expires_at:0})
    .mockResolvedValueOnce({state:'allowed',version:3}).mockResolvedValueOnce({person_id:person,version:3,scope:'allowed',expires_at:expiry})
  render(<SpeakerHistoryConsent api={api as LocalApi} path={path} person={person} source={a} authorization={3} attribution={2} link={7} current={()=>true}/>)
  expect(api).not.toHaveBeenCalled();click('核对本场人物的历史使用授权');await screen.findByText(/本机历史查证：未登记/)
  click('仅将本段用于本机历史查证…');expect(screen.getByRole('button',{name:'确认只授权这一段'})).toBeDisabled()
  fireEvent.change(screen.getByLabelText('本机历史查证有效至'),{target:{value:new Date(Date.now()+86400000).toISOString().slice(0,16)}})
  click('确认只授权这一段');await screen.findByText(/本机历史查证：已授权/)
  expect(api.mock.calls.every(([url])=>url.startsWith(path+'history-permission'))).toBe(true)
  expect(api.mock.calls[1][1].body).toMatchObject({person_id:person,expected_version:2,enabled:true,confirmed:true,refs:[
    {...a,expected_authorization_version:3,expected_attribution_version:2,expected_link_version:7}]})
})

it('withdraws a local generation confirmation when the app loses focus',async()=>{
  const api=vi.fn().mockResolvedValueOnce(view([]))
  render(<SpeakerNamedReading api={api as LocalApi} meetingId="m" grantVersion={1} current={()=>true} canGenerate/>)
  click('另生成已确认署名稿…');await screen.findByRole('button',{name:'确认生成本机实名稿'})
  fireEvent(window,new Event('blur'))
  expect(screen.queryByRole('button',{name:'确认生成本机实名稿'})).toBeNull()
  expect(api).toHaveBeenCalledTimes(1)
})

it('searches only mounted plain text, restores the local reading position, and hides immediately on a scope change',async()=>{
  const two={...namedDoc,blocks:[namedDoc.blocks[0],{kind:'speech',name:'合成乙',time:'00:21',paragraphs:[{ordinal:2,text:'另一条原话'}]}]}
  const api=vi.fn(async(path:string)=>path.endsWith('/read')?two:readingStatus)
  const page=render(<SpeakerReadingPreview api={api as LocalApi} route="/meeting/a/named-reading" version={1} current={()=>true}/>)
  click('在本机阅读实名稿')
  const dialog=await screen.findByRole('dialog',{name:'本场实名稿阅读窗口'})
  const body=screen.getByRole('region',{name:'实名稿正文'})
  body.scrollTop=37
  const input=screen.getByRole('searchbox',{name:'在实名稿内查找'})
  fireEvent.change(input,{target:{value:'原话'}})
  expect(screen.getByText('第 1 / 2 段')).toBeInTheDocument()
  fireEvent.keyDown(input,{key:'Enter'});expect(screen.getByText('第 2 / 2 段')).toBeInTheDocument()
  fireEvent.change(input,{target:{value:'没有的词'}});expect(screen.getByText('未找到匹配段落')).toBeInTheDocument()
  fireEvent.change(input,{target:{value:''}});expect(body.scrollTop).toBe(37)
  fireEvent.keyDown(dialog,{key:'Escape'});expect(screen.queryByRole('dialog')).toBeNull()
  click('在本机阅读实名稿');expect((await screen.findByRole('region',{name:'实名稿正文'})).scrollTop).toBe(37)
  expect(screen.getByRole('searchbox')).toHaveValue('')
  page.rerender(<SpeakerReadingPreview api={api as LocalApi} route="/meeting/b/named-reading" version={1} current={()=>true}/>)
  expect(screen.queryByRole('dialog')).toBeNull();expect(screen.queryByText('合成乙')).toBeNull()
  expect(api.mock.calls.every(([path])=>!path.includes('合成')&&!path.includes('原话'))).toBe(true)
})

it('preserves the exact person filter across opaque pages; the last single same-name choice stays ambiguous',async()=>{
  const cursor='120:'+('c'.repeat(64));const second={...personChoice,person_id:'c'.repeat(32),reference:b}
  const api=vi.fn().mockResolvedValueOnce({state:'choose_person',choices:[personChoice],next_cursor:cursor})
    .mockResolvedValueOnce({state:'choose_person',choices:[second],next_cursor:null})
    .mockResolvedValueOnce({state:'confirmed_quotes',quotes:[{...q,person_id:second.person_id,reference:b}]})
  render(<SpeakerPersonEvidence {...evidenceProps} api={api as LocalApi}/>);click('本机人物原话证据')
  await screen.findByText(/第 1 页/);click('下一页本机证据');await screen.findByText(/第 2 页/)
  expect(api.mock.calls[1][1].body).toEqual({exact_name:'合成乙',cursor})
  expect(screen.queryByRole('button',{name:'下一页本机证据'})).toBeNull()
  expect(screen.getByRole('button',{name:'核对人物关联'})).toBeDisabled()
  click('查看 合成乙 · 原话 '+b.segment_id);await screen.findByText(/仅本场人工关联的原话/)
  expect(api.mock.calls[2][1].body).toEqual({person_id:second.person_id})
})
it.each([
 ['quote_only','只引原话，不能定性','不从这句话推断责任人'],
 ['first_person_commitment','发言人亲口承诺','只记录说话人自己明确承诺'],
 ['delegation','发言人交办他人','不等于被交办的人已接受'],
 ['reported_speech','发言人提及或转述','不等于被提及者亲口承诺'],
])('a quote receives role %s only through explicit human review',async(role,title,caveat)=>{
 const api=vi.fn().mockResolvedValueOnce({state:'no_evidence'}).mockResolvedValueOnce({state:'linked',link_version:3})
  .mockResolvedValueOnce({state:'confirmed_quotes',quotes:[{...q,classification:role}]})
 render(<SpeakerPersonEvidence {...evidenceProps} api={api as LocalApi}/>);click('本机人物原话证据');await screen.findByLabelText('这段原话能证明什么？')
 expect((screen.getByLabelText('这段原话能证明什么？') as HTMLSelectElement).value).toBe('quote_only')
 fireEvent.change(screen.getByLabelText('将本段关联到'),{target:{value:'new'}})
 fireEvent.change(screen.getByLabelText('这段原话能证明什么？'),{target:{value:role}})
 click('核对人物关联');expect(screen.getByText(new RegExp('人工注记为「'+title+'」'))).toBeVisible()
 expect(api).toHaveBeenCalledTimes(1);click('确认关联本段')
 await screen.findByText(new RegExp('人工注记：'+title));expect(screen.getAllByText(new RegExp(caveat)).length).toBeGreaterThan(0)
 expect(api.mock.calls[1][1].body.classification).toBe(role)
})
