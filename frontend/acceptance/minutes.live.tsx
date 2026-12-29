import {it,expect} from 'vitest'
import {render,fireEvent,screen,waitFor,cleanup} from '@testing-library/react'
import {execFileSync,spawn} from 'node:child_process'
import {existsSync} from 'node:fs'
import {dirname,resolve} from 'node:path'
import {createInterface} from 'node:readline'
import {fileURLToPath} from 'node:url'
import type {VaultApi,Vault} from '../src/lib/vaultTypes'
import {VaultKnowledge} from '../src/components/meeting/VaultKnowledge'
import {VaultRelations} from '../src/components/meeting/VaultRelations'
import {MinutesWorkspace} from '../src/components/meeting/MinutesWorkspace'
import type {LocalApi} from '../src/components/meeting/LocalMeetingMaterials'
import {ApiError} from '../src/lib/api'

const frontendRoot=resolve(dirname(fileURLToPath(import.meta.url)),'..')
const repoRoot=resolve(frontendRoot,'..')
function resolveTestPython():string{
  if(process.env.VERA_TEST_PYTHON)return process.env.VERA_TEST_PYTHON
  const localVenv=resolve(repoRoot,'.venv-live','bin','python')
  if(existsSync(localVenv))return localVenv
  try{
    const commonGit=execFileSync('git',['rev-parse','--path-format=absolute','--git-common-dir'],{cwd:repoRoot,encoding:'utf8'}).trim()
    if(commonGit){
      const sharedVenv=resolve(dirname(commonGit),'.venv-live','bin','python')
      if(existsSync(sharedVenv))return sharedVenv
    }
  }catch{/* fall back to python3 when git metadata is unavailable */}
  return 'python3'
}

function fixture(args:string[]=[]){
  const child=spawn(resolveTestPython(),['-u',resolve(frontendRoot,'acceptance','minutes_fixture.py'),...args],{cwd:frontendRoot,stdio:['pipe','pipe','pipe']})
  const iter=createInterface({input:child.stdout})[Symbol.asyncIterator]()
  let err='',ended=false;child.stderr.on('data',b=>{err+=String(b)})
  child.stdin.on('error',e=>{err+='; input: '+e.message})
  async function next(){const r=await iter.next();if(r.done){ended=true;throw Error('Synthetic Flask fixture ended: '+err)};return JSON.parse(r.value)}
  async function rpc(q:object){child.stdin.write(JSON.stringify(q)+'\n');const a=await next();if(a.status>=400)throw new ApiError(a.data?.error||String(a.status),a.status);return a.data}
  const api:VaultApi=(path,opt)=>rpc({path,method:opt?.method||'GET',...(opt?.body?{body:opt.body}:{})})
  return {api,rpc,next,close:async()=>{if(!ended&&child.exitCode===null&&!child.stdin.destroyed)child.stdin.end(JSON.stringify({fixture:'close'})+'\n');await iter.return?.()}}
}
const button=(name:string)=>screen.getByRole('button',{name})

it('real React controls → real Flask routes → synthetic SQLite/vault, no external network or native App',async()=>{
 const {api,rpc,next,close}=fixture()
  try{
    const {vault:v}:{vault:Vault}=await next()
    function openRelations(mid:string){cleanup();render(<VaultRelations v={v} mid={mid} api={api}/>);fireEvent.click(screen.getByText('关联客户、人物、项目或主题'))}
    openRelations('a');fireEvent.change(screen.getByLabelText('要关联的名称'),{target:{value:'DemoLead'}});fireEvent.click(button('查找获准目录'));fireEvent.click(await screen.findByRole('radio',{name:/Alpha/}))
    fireEvent.change(screen.getByLabelText('应用范围'),{target:{value:'reusable'}});fireEvent.click(button('确认保存可复用关系'));await screen.findByText(/已登记可复用关系/)
    openRelations('b');fireEvent.click(button('查看本场及可复用关联'));fireEvent.click(await screen.findByRole('button',{name:'在本场使用此关系'}));await screen.findByText(/已将选择的既有关系用于本场/)
    await rpc({fixture:'move'})
    openRelations('a');fireEvent.click(button('查看本场及可复用关联'));fireEvent.click(await screen.findByRole('button',{name:'重新选择原文件…'}));fireEvent.change(screen.getByLabelText('要关联的名称'),{target:{value:'DemoLead'}});fireEvent.click(button('查找获准目录'));await screen.findByRole('radio',{name:/Beta/})
    expect(screen.getAllByRole('radio')).toHaveLength(2);fireEvent.click(screen.getByRole('radio',{name:/Alpha/}));fireEvent.click(button('确认是原文件并重新绑定'));await screen.findByText(/已核对并重新绑定/)
    expect(await rpc({fixture:'assert-retained'})).toEqual({old_same:true,duplicate_same:true})
    openRelations('b');fireEvent.click(button('查看本场及可复用关联'));await screen.findByText(/尚未核到原文件，已暂停/)
    const fileRoute='/live/v2/meetings/a/exports', request={kinds:['minutes'],vault_id:v.id}
    const preview=await rpc({path:fileRoute,method:'POST',body:{...request,mode:'preview'}});expect(preview.receipt).toBeTruthy()
    const release=await rpc({path:fileRoute,method:'POST',body:{...request,mode:'publish',receipt:preview.receipt}});expect(release.items[0].path).toBeTruthy()
    fireEvent.click(screen.getByText('关联一场可见的历史会议'));fireEvent.change(screen.getByLabelText('历史会议关键词'),{target:{value:'试点'}});fireEvent.click(button('查找历史会议'));fireEvent.click(await screen.findByRole('radio',{name:/试点 a/}))
    expect(button('确认关联历史会议')).toBeDisabled();fireEvent.change(screen.getByLabelText('与本场的关系'),{target:{value:'corrects'}});fireEvent.click(button('确认关联历史会议'));await screen.findByText(/已关联所选历史会议/)
    expect((await rpc({path:'/live/v2/meetings/b/vaults/'+v.id+'/bindings'})).items.some((x:{relation?:string})=>x.relation==='corrects')).toBe(true)
    async function knowledge(mid:string){cleanup();render(<VaultKnowledge v={v} mid={mid} api={api}/>);fireEvent.click(screen.getByText('从会议留下可复用的知识'));fireEvent.click(button('读取本场知识候选'));await waitFor(()=>expect(screen.queryAllByText(/试点放行/).length).toBeGreaterThan(0))}
    await knowledge('a');fireEvent.click(button('接受并另建知识页'));await screen.findByText(/选择已保存/)
    await knowledge('b');fireEvent.click(button('接受并另建知识页'));await screen.findByText(/选择已保存/);fireEvent.click(screen.getByText(/已留存知识与多场出处/));expect(screen.getAllByRole('link',{name:/来源会议/})).toHaveLength(2)
    await knowledge('c');const list=screen.getAllByRole('checkbox');expect(list.length).toBeGreaterThan(0);list.forEach(x=>fireEvent.click(x))
    fireEvent.change(screen.getByLabelText('处理分歧'),{target:{value:'restrict'}});fireEvent.change(screen.getByLabelText('限定后的具体范围'),{target:{value:'仅甲区第三条合成试点线'}});fireEvent.click(button('确认所选处理'));await screen.findByText(/选择已保存/)
    expect(screen.getByText('没有需要处理的新知识建议。')).toBeTruthy()
  } finally {cleanup();await close()}
})

it('starts at the full minutes work area, inspects and revokes a registered local fragment, saves budget without a model request',async()=>{
 const {api,rpc,next,close}=fixture(['--core'])
 try{
  const {mid}=await next();const paths:string[]=[]
  const tracked:LocalApi=(path,opt)=>{paths.push(path);return api(path,opt)}
  render(<MinutesWorkspace api={tracked} meetingId={mid} native={false} onLocate={()=>{}}/>)
  fireEvent.click(await screen.findByRole('button',{name:'资料'}))
  const show=await screen.findByRole('button',{name:'查看已登记的本机附件位置'})
  expect(screen.getByText('合成本机材料.txt')).toBeVisible();expect(screen.queryByText('只供阅读器查看的合成附件片段')).toBeNull()
  fireEvent.click(show);expect(await screen.findByText('只供阅读器查看的合成附件片段')).toBeVisible()
  await rpc({fixture:'revoke'})
  await waitFor(()=>expect(screen.queryByText('只供阅读器查看的合成附件片段')).toBeNull(),{timeout:3500})
  fireEvent.click(button('查看已登记的本机附件位置'));await screen.findByText(/没有沿用旧文/)
  fireEvent.click(button('笔记、预算与导出回执'))
  fireEvent.click(button('本场生成预算与用量'));const cap=await screen.findByLabelText('本场费用上限')
  fireEvent.change(cap,{target:{value:'4.5'}});fireEvent.change(screen.getByLabelText('每百万输入 token 费率'),{target:{value:'0'}})
  fireEvent.click(button('只保存预算，不启动生成'));await screen.findByText(/预算已保存/)
  const receipt=await rpc({path:'/live/v2/meetings/'+mid+'/minutes/budget'})
  expect(Number(receipt.limit)).toBe(4.5);expect(Number(receipt.input_per_million)).toBe(0);expect(receipt.output_per_million).toBeNull();expect(receipt.paused_reason).toMatch(/价目不完整/);expect(paths.some(p=>p.includes('/runs'))).toBe(false)
 }finally{cleanup();await close()}
})
