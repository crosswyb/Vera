import {it,expect,vi} from 'vitest'
import {act,render,fireEvent,screen,waitFor,cleanup} from '@testing-library/react'
import {execFileSync,spawn} from 'node:child_process'
import {existsSync, mkdtempSync, readFileSync, rmSync, unlinkSync, writeFileSync} from 'node:fs'
import {tmpdir} from 'node:os'
import type {Readable} from 'node:stream'
import {dirname,resolve} from 'node:path'
import {createInterface} from 'node:readline'
import {fileURLToPath} from 'node:url'
import type {VaultApi,Vault} from '../src/lib/vaultTypes'
import { VaultMeetingTools } from '../src/components/meeting/VaultMeetingTools'
import {VaultKnowledge} from '../src/components/meeting/VaultKnowledge'
import {VaultRelations} from '../src/components/meeting/VaultRelations'
import {MinutesWorkspace} from '../src/components/meeting/MinutesWorkspace'
import type {LocalApi} from '../src/components/meeting/LocalMeetingMaterials'
import {ApiError, type ApiRequestOptions} from '../src/lib/api'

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

function fixture(args: string[] = []) {
  // Keep structured messages out of process logs. Pipes only signal completed files.
  const channel = mkdtempSync(resolve(tmpdir(), 'vera-ui-contract-rpc-'))
  const child = spawn(resolveTestPython(), ['-u', resolve(frontendRoot, 'acceptance', 'minutes_fixture.py'), channel, ...args], {
    cwd: frontendRoot, stdio: ['pipe', 'ignore', 'pipe', 'pipe'],
  })
  const ready = createInterface({ input: child.stdio[3] as Readable })[Symbol.asyncIterator]()
  const exited = new Promise<number | null>(resolve => child.once('close', resolve))
  let error = '', sent = 0, received = 0
  child.on('error', e => { error += e.message })
  child.stderr!.on('data', chunk => { error += String(chunk) })
  child.stdin!.on('error', e => { error += e.message })
  async function next() {
    if ((await ready.next()).done) throw Error('Synthetic Flask fixture ended: ' + error)
    const path = resolve(channel, 'response-' + received++ + '.json')
    const reply = JSON.parse(readFileSync(path, 'utf8'))
    unlinkSync(path)
    return reply
  }
  async function rpc(request: object) {
    const path = resolve(channel, 'request-' + sent++ + '.json')
    writeFileSync(path, JSON.stringify(request), { flag: 'wx', mode: 0o600 })
    child.stdin!.write('\n')
    const reply = await next()
    if (reply.status >= 400) throw new ApiError(reply.data?.error || String(reply.status), reply.status)
    return reply.data
  }
  const api: VaultApi = (path, opts) => rpc({ path, method: opts?.method || 'GET', body: opts?.body })
  async function close() {
    child.stdin!.end()
    const code = await exited
    rmSync(channel, { recursive: true, force: true })
    if (code !== 0) throw Error('Synthetic Flask fixture exited abnormally: ' + error)
  }
  return { api, rpc, next, close }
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

it('starts at the full minutes work area, inspects and revokes a registered local fragment, never requests a budget or starts generation',async()=>{
 const {api,rpc,next,close}=fixture(['--core'])
 try{
  const {mid}=await next();const paths:string[]=[]
  const tracked:LocalApi=(path,opt)=>{paths.push(path);return api(path,opt)}
  render(<MinutesWorkspace api={tracked} meetingId={mid} native={false} onLocate={()=>{}}/>)
  fireEvent.click(await screen.findByRole('button',{name:'议题核对'}))
  fireEvent.click(button('全部事实'))
  fireEvent.click(button('资料'))
  const show=await screen.findByRole('button',{name:'查看已登记的本机附件位置'})
  expect(screen.getByText('合成本机材料.txt')).toBeVisible();expect(screen.queryByText('只供阅读器查看的合成附件片段')).toBeNull()
  fireEvent.click(show);expect(await screen.findByText('只供阅读器查看的合成附件片段')).toBeVisible()
  await rpc({fixture:'revoke'})
  await waitFor(()=>expect(screen.queryByText('只供阅读器查看的合成附件片段')).toBeNull(),{timeout:3500})
  fireEvent.click(button('查看已登记的本机附件位置'));await screen.findByText(/没有沿用旧文/)
  expect(paths.some(path => path.endsWith('/budget') || path.endsWith('/runs'))).toBe(false)
 }finally{cleanup();await close()}
})

it('keeps a single document series from private vault connection through a manual date change and a fresh Flask boot', async () => {
  vi.useFakeTimers()
  const { api, rpc, next, close } = fixture(['--document'])
  try {
    const { mid, boot } = await next()
    const base = '/live/v2/meetings/' + mid
    const pending: Promise<unknown>[] = []
    const exports: unknown[] = []
    const tracked: LocalApi = <T,>(path: string, options?: ApiRequestOptions) => {
      if (path === base + '/exports' && options?.method === 'POST') exports.push(options.body)
      const promise = api<T>(path, options)
      pending.push(promise)
      return promise
    }
    // Flush chained React effects via actual Flask responses, never a wall-clock delay.
    async function interact(step: () => void) {
      await act(async () => { step() })
      while (pending.length) {
        await act(async () => { await Promise.all(pending.splice(0)) })
      }
    }
    const mount = () => render(<MinutesWorkspace api={tracked} meetingId={mid} native onLocate={vi.fn()} />)
    const click = (name: string) => interact(() => { fireEvent.click(button(name)) })
    const files = (): Promise<{ vault: Record<string, string>; meeting: Record<string, string> }> =>
      rpc({ fixture: 'markdown' })
    const status = () => rpc({ path: base + '/exports' })
    const document = () => rpc({ path: base + '/minutes?section=focus' })
    const localCopy = () => rpc({ path: base + '/files/summary' })
    function preview(expected: string) {
      const sheet = screen.getByRole('dialog')
      const raw = sheet.querySelector('pre')
      expect(raw).toBeInTheDocument()
      expect(raw).not.toBeVisible()
      expect(sheet.querySelector('article')).toBeVisible()
      expect(sheet.querySelector('article')).toHaveTextContent(expected)
      expect(sheet.querySelector('article')).not.toHaveTextContent(/vera_id:|vera_writer:|vera:\/\//)
      const details = sheet.querySelector('details')!
      expect(details.open).toBe(false)
      fireEvent.click(details.querySelector('summary')!)
      expect(raw).toBeVisible()
      const content = raw!.textContent
      fireEvent.click(details.querySelector('summary')!)
      expect(content).toBeTruthy()
      return content!
    }
    const original = '## 结论\n- 周五提交报告。'
    const revised = '## 结论\n- 下周一提交报告。'

    await interact(mount)
    expect(screen.getByText('周五提交报告。')).toBeVisible()
    expect((await document()).draft).toMatchObject({ markdown: original, manual: false, revision: 1 })
    await click('存入 Obsidian')
    expect(button('选择 Obsidian 笔记库…')).toBeVisible()
    expect(screen.getByRole('dialog').querySelectorAll('h1,h2,h3')).toHaveLength(1)

    // Simulate a native selection of the fixture's sole temporary directory, not write consent.
    const { vault } = await rpc({ fixture: 'select-private-vault' })
    expect(vault).toMatchObject({ enabled: false, shared: false, outputs: [] })
    await interact(() => { window.dispatchEvent(new Event('vera-vaults-changed')) })
    expect(button('连接并预览')).toBeDisabled()
    fireEvent.change(screen.getByLabelText('存入文件夹'), { target: { value: '演练/纪要' } })
    fireEvent.click(screen.getByLabelText(/我确认这是本机私人库/))
    expect(exports).toHaveLength(0)
    await click('连接并预览')
    const firstPreview = preview('周五提交报告。')
    expect(firstPreview).toContain(original)
    expect(firstPreview).toContain('自动整理，未经逐条核对')
    expect(exports).toEqual([{ vault_id: vault.id, mode: 'preview', kinds: ['minutes'], draft_revision: 1 }])
    expect((await files()).vault).toEqual({})
    expect((await status()).items).toEqual([])
    await click('确认存入')
    expect(button('在 Obsidian 打开')).toBeEnabled()
    const initial = await status()
    expect(initial.items).toHaveLength(1)
    const first = initial.items[0]
    expect(first).toMatchObject({ kind: 'minutes', state: 'written', draft: true, rev: 1, source_revision: 1 })
    expect(first.path).toMatch(/^演练\/纪要\/.*\.md$/)
    expect(initial.documents).toMatchObject([{ id: first.id, state: 'current', source_revision: 1 }])
    const firstFiles = await files()
    expect(firstFiles.vault).toEqual({ [first.path]: firstPreview })
    const automatic = await localCopy()
    expect(automatic.state).toBe('saved')
    expect(automatic.content).toContain(original)
    expect(Object.values(firstFiles.meeting)).toEqual([automatic.content])
    expect(firstPreview).toContain('vera_id: ' + JSON.stringify(first.id))
    expect(firstPreview).toContain('vera_rev: 1\n')
    const series = firstPreview.match(/^vera_series: "([^"]+)"$/m)?.[1]
    expect(series).toBeTruthy()

    await click('编辑')
    const editor = screen.getByRole('textbox', { name: '编辑纪要正文' })
    expect(editor).toHaveValue(original)
    fireEvent.change(editor, { target: { value: revised } })
    await click('保存')
    expect(button('更新笔记')).toBeEnabled()
    expect((await document()).draft).toMatchObject({ markdown: revised, manual: true, revision: 2 })
    const manual = await files()
    const local = await localCopy()
    expect(local.state).toBe('saved')
    expect(local.content).toContain(revised)
    expect(local.content).toContain('本机修订稿')
    expect(local.content).not.toContain('周五提交报告。')
    expect(manual.meeting).toMatchObject(firstFiles.meeting)
    expect(Object.values(manual.meeting)).toHaveLength(2)
    expect(Object.values(manual.meeting)).toContain(local.content)
    expect(manual.vault).toEqual(firstFiles.vault)
    expect(exports).toHaveLength(2)
    expect((await status()).documents).toMatchObject([{ id: first.id, state: 'outdated' }])

    await click('更新笔记')
    const secondPreview = preview('下周一提交报告。')
    expect(secondPreview).toContain(revised)
    expect(secondPreview).not.toContain('周五提交报告。')
    expect(secondPreview).toContain('本机修订稿')
    expect(secondPreview).toContain('vera_series: ' + JSON.stringify(series) + '\n')
    expect(secondPreview).toContain('vera_rev: 2\n')
    expect(secondPreview).toContain('上一版：[[' + first.path.replace(/\.md$/, '') + ']]')
    expect((await files()).vault).toEqual(firstFiles.vault)
    await click('确认更新')
    expect(button('在 Obsidian 打开')).toBeEnabled()
    const updated = await status()
    expect(updated.items).toHaveLength(2)
    const second = updated.items.find((item: { rev: number }) => item.rev === 2)
    expect(second).toMatchObject({ kind: 'minutes', draft: true, state: 'written', source_revision: 2 })
    expect(second.id).not.toBe(first.id)
    expect(second.path).not.toBe(first.path)
    expect(secondPreview).toContain('vera_id: ' + JSON.stringify(second.id))
    expect(updated.documents).toMatchObject([{ id: second.id, state: 'current', rev: 2, source_revision: 2 }])
    const finalVault = { [first.path]: firstPreview, [second.path]: secondPreview }
    expect((await files()).vault).toEqual(finalVault)
    expect(exports).toEqual([1, 2].flatMap(draft_revision => {
      const body = { vault_id: vault.id, kinds: ['minutes'], draft_revision }
      return [{ ...body, mode: 'preview' }, { ...body, mode: 'publish', receipt: expect.any(String) }]
    }))

    cleanup()
    const reopened = await rpc({ fixture: 'reopen' })
    expect(reopened.boot).toBeTruthy()
    expect(reopened.boot).not.toBe(boot)
    await interact(mount)
    expect(screen.getByText('下周一提交报告。')).toBeVisible()
    expect(screen.queryByText('周五提交报告。')).toBeNull()
    expect(button('在 Obsidian 打开')).toBeEnabled()
    expect(await document()).toMatchObject({
      file_state: 'saved', draft: { markdown: revised, manual: true, revision: 2 },
    })
    const restored = await status()
    expect(restored.documents).toEqual(updated.documents)
    expect(restored.items).toEqual(updated.items)
    expect((await localCopy()).content).toEqual(local.content)
    expect(await files()).toEqual({ meeting: manual.meeting, vault: finalVault })
    expect(exports).toHaveLength(4)

    cleanup()
    const current = (await rpc({ path: '/live/v2/vaults' })).vaults[0]
    const selection = { path: '/live/v2/vaults/' + current.id, method: 'PUT' }
    await rpc({ ...selection, body: {
      expected_epoch: current.epoch, independent_transcript: true, outputs: ['minutes', 'transcript'],
      ack_local_visibility: true,
    } })
    await rpc({ path: base + '/vaults/' + current.id + '/exclude', method: 'PUT', body: { excluded: true } })
    await interact(() => { render(<VaultMeetingTools api={tracked} meetingId={mid} />) })
    expect(button('存入 Obsidian')).toBeDisabled()
    fireEvent.click(screen.getByText('同步设置'))
    await click('解除本场排除')
    await click('存入 Obsidian')
    expect(screen.getByText(/已写入本机库/)).toBeVisible()
    const one = await files()
    const entries = Object.entries(one.vault).filter(([key]) => !(key in finalVault))
    expect(entries).toHaveLength(1)
    expect(entries[0][1]).toContain('周五提交报告')
    expect(entries[0][1]).not.toContain('下周一提交报告')
    await click('存入 Obsidian')
    expect(screen.getByText(/无需重复写入/)).toBeVisible()
    expect(await files()).toEqual(one)
    expect(exports.slice(4)).toMatchObject([
      { mode: 'preview', kinds: ['transcript'] },
      { mode: 'publish', kinds: ['transcript'], receipt: expect.any(String) },
      { mode: 'preview', kinds: ['transcript'] },
    ])
  } finally {
    cleanup()
    vi.useRealTimers()
    await close()
  }
})
