import { describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { MinutesWorkspace } from '../components/meeting/MinutesWorkspace'
import { sanitizeNativePayload } from '../lib/nativeBridge'
import type { LocalApi } from '../components/meeting/LocalMeetingMaterials'

const ready = {enabled:true,complete:true,revision:2,run:'r2',section:'focus',total:1,
  state:'complete',coverage:{},next_cursor:null,items:[{id:'f1',kind:'decision',text:'仅限甲区，三例均须现场通过。',fields:{},roles:{},status:'decided',source_refs:[{segment_id:'s12',revision:2,quote:'只限甲区',start_ms:6000}]}]}
function confirmRun(label = '开始生成') {
  const start = screen.getByRole('button', { name: label })
  expect(start).toBeDisabled()
  fireEvent.click(screen.getByLabelText('同意本次提交上述文字并使用模型额度'))
  fireEvent.click(start)
  return start
}

describe('会议事实阅读', () => {
  it.each(['draft', 'verify'])('保留正文时也能看到进度并停止当前任务 %s', async mode => {
    vi.useFakeTimers()
    try {
      const draft = { markdown: '人工修订仍可阅读', manual: true, revision: 2 }
      let stopped = false
      const api = vi.fn(async (path: string) => {
        if (path.endsWith('/cancel')) {
          stopped = true
          return { state: 'cancelled' }
        }
        return {
          enabled: true, complete: false, revision: 0, items: [], draft, mode,
          state: stopped ? 'cancelled' : 'running',
          progress: stopped ? undefined : { generation: 8, requests: 2, phase: mode === 'draft' ? 'overview' : 'extract' },
        }
      })
      await act(async () => {
        render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m" native={false} onLocate={vi.fn()} />)
      })
      expect(screen.getByText(mode === 'verify' ? '正在核对原话' : '正在生成新稿')).toBeVisible()
      expect(screen.getByText(/2 次请求/)).toBeVisible()
      expect(screen.getByText('人工修订仍可阅读')).toBeVisible()
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: '停止整理' })) })
      expect(api).toHaveBeenCalledWith('/live/v2/meetings/m/minutes/runs/cancel', { method: 'POST', body: { generation: 8 } })
      expect(screen.queryByRole('button', { name: '停止整理' })).toBeNull()
      expect(screen.getByText('人工修订仍可阅读')).toBeVisible()
      expect(screen.getByText(/正文已保留/)).toBeVisible()
    } finally {
      vi.useRealTimers()
    }
  })
  it('旧会议首次核对出错时直接定位原话，允许生成正文', async () => {
    vi.useFakeTimers()
    try {
      const api = vi.fn().mockResolvedValue({
        enabled: true, complete: false, state: 'failed', mode: 'draft', items: [], revision: 0,
        generation_issue: { code: 'minutes_incomplete_slice', segment_id: 's8', revision: 3 },
      })
      const locate = vi.fn()
      render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m" modelRecipient="合成模型 https://model.example.invalid" native={false} onLocate={locate} />)
      await act(async () => {})
      fireEvent.click(screen.getByText('查看待核原话'))
      expect(locate).toHaveBeenCalledWith('s8', 3)
      expect(screen.queryByText(/尚无可展示/)).toBeNull()
      api.mockResolvedValueOnce({ state: 'pending' })
      fireEvent.click(screen.getByText('生成纪要正文'))
      await act(async () => { confirmRun() })
      expect(api).toHaveBeenCalledWith('/live/v2/meetings/m/minutes/runs', { method: 'POST', body: { mode: 'draft' } })
    } finally {
      vi.useRealTimers()
    }
  })
  it('转写更新后可以在新稿上继续修改，保存后刷新文件', async () => {
    vi.useFakeTimers()
    try {
      const api = vi.fn().mockResolvedValue({
        enabled: true, complete: false, state: 'completed', mode: 'draft', items: [], revision: 0,
        draft: { markdown: '旧稿', manual: true, revision: 3, stale: true, suggestion: '新稿' },
      })
      const saved = vi.fn()
      render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m" native={false} onLocate={vi.fn()} onDraftSaved={saved} />)
      await act(async () => {})
      fireEvent.click(screen.getByText(/查看新稿/))
      fireEvent.click(screen.getByText('用新稿编辑'))
      fireEvent.change(screen.getByRole('textbox', { name: '编辑纪要正文' }), { target: { value: '新稿修改' } })
      api.mockResolvedValueOnce({ revision: 4 })
      await act(async () => { fireEvent.click(screen.getByText('保存')) })
      expect(api).toHaveBeenCalledWith('/live/v2/meetings/m/minutes/draft', expect.objectContaining({
        method: 'PUT', body: { revision: 3, markdown: '新稿修改', from_suggestion: true, archive: true },
      }))
      expect(saved).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })
  it('核对失败保留可编辑正文，定位原话并只续核对', async () => {
    vi.useFakeTimers()
    try {
      const api = vi.fn().mockResolvedValue({
        enabled: true, complete: false, state: 'failed', mode: 'verify', items: [], revision: 0,
        draft: { markdown: '## 后续工作\n- 复核合成方案。\n![外部](https://example.invalid)', revision: 1 },
        generation_issue: { code: 'minutes_incomplete_slice', segment_id: 's1', revision: 2, start_ms: 12000 },
      })
      const locate = vi.fn()
      const view = render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m" modelRecipient="合成模型 https://model.example.invalid" native={false} onLocate={locate} />)
      await act(async () => {})
      expect(screen.getByText(/复核合成方案/)).toBeVisible()
      expect(view.container.querySelector('img')).toBeNull()
      expect(screen.queryByText(/尚无可展示/)).toBeNull()
      fireEvent.click(screen.getByText(/查看待核原话/))
      expect(locate).toHaveBeenCalledWith('s1', 2)
      fireEvent.click(screen.getByText('编辑'))
      const editor = screen.getByRole('textbox', { name: '编辑纪要正文' })
      expect((editor as HTMLTextAreaElement).value).toContain('复核合成方案')
      fireEvent.change(editor, { target: { value: '保留我的修改' } })
      api.mockRejectedValueOnce(new Error('版本冲突'))
      await act(async () => { fireEvent.click(screen.getByText('保存')) })
      expect(editor).toHaveValue('保留我的修改')
      fireEvent.click(screen.getByText('取消'))
      api.mockResolvedValueOnce({ state: 'pending' })
      fireEvent.click(screen.getByText('继续核对未完成部分'))
      await act(async () => { confirmRun('开始核对') })
      expect(api).toHaveBeenCalledWith('/live/v2/meetings/m/minutes/runs', { method: 'POST', body: { mode: 'verify' } })
    } finally {
      vi.useRealTimers()
    }
  })
  it('页头启动新一轮后重新读取进度，保留上一版正文', async () => {
    vi.useFakeTimers()
    try {
      const api = vi.fn().mockResolvedValueOnce(ready).mockResolvedValueOnce({
        ...ready, state: 'running', progress: { generation: 2, requests: 3, phase: 'extract' },
      })
      const workspace = (generation: number) => <MinutesWorkspace api={api as unknown as LocalApi}
        meetingId="m" generation={generation} native={false} onLocate={vi.fn()} />
      const view = render(workspace(1))
      await act(async () => {})
      expect(screen.getByText(ready.items[0].text)).toBeVisible()
      await act(async () => { view.rerender(workspace(2)) })
      expect(screen.getByText(/1\/4 提取发言.*3 次请求/)).toBeVisible()
      expect(screen.getByRole('button', { name: '停止整理' })).toBeEnabled()
      expect(screen.getByText(ready.items[0].text)).toBeVisible()
    } finally {
      vi.useRealTimers()
    }
  })

  it.each(['completed', 'failed'])('纪要轮询到达 %s 时主动同步页头且不再轮询', async (state) => {
    vi.useFakeTimers()
    try {
      const refresh = vi.fn()
      const api = vi.fn()
        .mockResolvedValueOnce({ ...ready, state: 'running', progress: { generation: 3, requests: 1 } })
        .mockResolvedValueOnce({ ...ready, state: 'running', progress: { generation: 3, requests: 2 } })
        .mockResolvedValueOnce({ ...ready, state })
      await act(async () => {
        render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m" native={false} onLocate={vi.fn()} onGenerationChanged={refresh} />)
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
      expect(refresh).not.toHaveBeenCalled()
      expect(screen.getByText(/2 次请求/)).toBeVisible()
      await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
      expect(refresh).toHaveBeenCalledOnce()
      expect(screen.queryByRole('button', { name: '停止整理' })).toBeNull()
      await act(async () => { await vi.advanceTimersByTimeAsync(6000) })
      expect(api).toHaveBeenCalledTimes(3)
    } finally {
      vi.useRealTimers()
    }
  })

  it('显示本轮进度，停止只针对当前轮次，保留旧版并停止轮询', async () => {
    vi.useFakeTimers()
    try {
      let stopped = false
      const progress = { generation: 5, requests: 17, phase: 'audit', started_at: Date.now() / 1000 - 90 }
      const refresh = vi.fn()
      const api = vi.fn(async (path: string) => {
        if (path.endsWith('/cancel')) {
          stopped = true
          return { state: 'cancelled' }
        }
        return stopped ? { ...ready, state: 'cancelled', stopped } : { ...ready, state: 'running', progress }
      })
      await act(async () => {
        render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m" native={false} onLocate={vi.fn()} onGenerationChanged={refresh} />)
      })
      expect(screen.getByText(/3\/4.*逐项核对.*17 次请求.*1 分 30 秒/)).toBeVisible()
      const stop = screen.getByRole('button', { name: '停止整理' })
      await act(async () => { fireEvent.click(stop); fireEvent.click(stop) })
      expect(api).toHaveBeenCalledWith('/live/v2/meetings/m/minutes/runs/cancel', { method: 'POST', body: { generation: 5 } })
      expect(screen.getByText(/已停止整理/)).toBeVisible()
      expect(refresh).toHaveBeenCalledOnce()
      expect(screen.getByText(ready.items[0].text)).toBeVisible()
      expect(screen.queryByRole('button', { name: '停止整理' })).toBeNull()
      await act(async () => { await vi.advanceTimersByTimeAsync(6000) })
      expect(api).toHaveBeenCalledTimes(3)
    } finally {
      vi.useRealTimers()
    }
  })

  it('shows an evidenced highlight independently of a vault; opens the original, not autoplay',async () => {
    const api=vi.fn(async()=>ready) as unknown as LocalApi
    const locate=vi.fn()
    render(<MinutesWorkspace api={api} meetingId="m1" onLocate={locate} native={false} />)
    expect(await screen.findByText('仅限甲区，三例均须现场通过。')).toBeTruthy()
    fireEvent.click(screen.getByText(/出处 ·/))
    fireEvent.click(screen.getByRole('button',{name:/定位原话/}))
    expect(locate).toHaveBeenCalledWith('s12',2)
  })
  it('keeps the prior published facts visible, shows this attempt’s uncovered spans and dispatches only once',async()=>{
    let release:(d:unknown)=>void=()=>{},queued=false
    const issue={code:'minutes_incomplete_slice',phase:'extract',first_span:31,last_span:33,message:'提取步骤仍未覆盖。'}
    const api=vi.fn(async(path:string)=>path.endsWith('/runs')?new Promise(r=>{release=r}):{...ready,state:queued?'pending':'failed',generation_issue:queued?{}:issue})
    render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m" modelRecipient="合成模型 https://model.example.invalid" native={false} onLocate={()=>{}}/>)
    expect(await screen.findByText(/这一轮没有生成新纪要，下面保留上次完整版本/)).toBeVisible()
    expect(screen.getByText(/未完成的核对单元：31–33/)).toBeVisible();expect(screen.getByText(ready.items[0].text)).toBeVisible()
    expect(screen.queryByText(/本版完整/)).toBeNull();const retry=screen.getByRole('button',{name:'核对后继续生成'});fireEvent.click(retry)
    expect(api.mock.calls.filter(([p])=>p.endsWith('/runs'))).toHaveLength(0)
    const start = confirmRun()
    fireEvent.click(start)
    expect(api.mock.calls.filter(([p])=>p.endsWith('/runs'))).toHaveLength(1)
    queued=true;await act(async()=>release({state:'pending'}));await screen.findByText(/本轮正在整理，展示上一版/);expect(screen.queryByRole('button',{name:'核对后继续生成'})).toBeNull()
  })
  it('shows a legacy pause without obsolete pricing instructions or read-only actions',async()=>{
    const issue={code:'minutes_cost_paused',message:'价目未知，未发送。'}
    const api=vi.fn(async()=>({...ready,read_only:true,state:'failed',generation_issue:issue}))
    render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m" native={false} onLocate={()=>{}}/>)
    expect(await screen.findByText(/上次整理已暂停/)).toBeVisible();expect(screen.queryByText(/价目未知，未发送/)).toBeNull()
    expect(screen.getByText(/旧版费用上限暂停，未自动继续/)).toBeVisible()
    expect(screen.queryByRole('button',{name:/继续生成|本场生成预算/})).toBeNull();expect(api).toHaveBeenCalledTimes(1)
  })
  it('does not label an older edition as success when the newest send was not acknowledged',async()=>{
    const api=vi.fn(async()=>({...ready,state:'outcome_unknown'}))
    render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m" native={false} onLocate={()=>{}}/>)
    expect(await screen.findByText(/本次送达未确认/)).toBeVisible();expect(screen.getByText(/下面仍是上次完整版本/)).toBeVisible()
    expect(screen.getByRole('button',{name:'确认可能重复计费，重新生成'})).toBeEnabled();expect(screen.queryByText(/本版完整/)).toBeNull();expect(api).toHaveBeenCalledTimes(1)
  })
  it('a lost response must be rechecked before a user can start another generation',async()=>{
    const api=vi.fn(async(path:string)=>{if(path.endsWith('/runs'))throw Error('连接断开');return {...ready,state:'failed',generation_issue:{code:'minutes_cost_paused',message:'前次费用暂停'}}})
    render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m" modelRecipient="合成模型 https://model.example.invalid" native={false} onLocate={()=>{}}/>)
    fireEvent.click(await screen.findByRole('button',{name:'核对后继续生成'}))
    confirmRun()
    await screen.findByText(/请先刷新纪要核对状态/)
    expect(screen.getByRole('button',{name:'核对后继续生成'})).toBeDisabled();expect(api.mock.calls.filter(([p])=>p.endsWith('/runs'))).toHaveLength(1)
    fireEvent.click(screen.getByRole('button',{name:'刷新纪要'}));await vi.waitFor(()=>expect(screen.getByRole('button',{name:'核对后继续生成'})).toBeEnabled());expect(api.mock.calls.filter(([p])=>p.endsWith('/runs'))).toHaveLength(1)
  })
  it('does not surface a disabled capability or send a vault request',async () => {
    const api=vi.fn(async()=>({enabled:false}))
    const {container}=render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m2" onLocate={()=>{}} native={false} />)
    await vi.waitFor(()=>expect(api).toHaveBeenCalled())
    expect(container.textContent).not.toContain('个人手记')
    expect(api.mock.calls.flat().join('')).not.toContain('/vaults')
  })
  it('keeps a saved meeting read-only after rollback and allows original evidence and pagination',async()=>{
    const frozen={...ready,complete:false,read_only:true,items:[{...ready.items[0],variants:{quantity:[{value:'一',source_refs:[]},{value:'二',source_refs:[]}]},revisions:[{id:'e1',field:'quantity'}]}],next_cursor:'p2'}
    const api=vi.fn(async(path:string)=>path.includes('cursor=')?{...frozen,items:[{...ready.items[0],id:'next',text:'第二条事实。'}],next_cursor:null}:frozen)
    const locate=vi.fn()
    render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m1" native onLocate={locate}/>)
    expect(await screen.findByText(/仍可查看本机保存的事实/)).toBeTruthy()
    for(const name of [/生成新版纪要/,/本场生成预算与用量/,/会后确认/,/撤回本次确认/,/个人手记/,/同步到 Obsidian/,/采用「/,/保留数量并列/])expect(screen.queryByRole('button',{name,hidden:true})).toBeNull()
    fireEvent.click(screen.getByText(/出处 ·/));fireEvent.click(screen.getByRole('button',{name:/定位原话/}))
    expect(locate).toHaveBeenCalledWith('s12',2)
    fireEvent.click(screen.getByRole('button',{name:/加载更多/}));expect(await screen.findByText('第二条事实。')).toBeTruthy()
    expect(api.mock.calls.every(([path])=>path.includes('/minutes?'))).toBe(true)
  })
  it('searches across fact sections locally only when asked; clears stale results on editing',async()=>{
    const api=vi.fn(async(path:string)=>path.includes('/minutes/search?')?{...ready,section:'search',items:[{...ready.items[0],id:'other',kind:'method',text:'方法分区：校准须由两人核对。'}]}:ready)
    render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m1" native={false} onLocate={()=>{}}/>)
    fireEvent.click(await screen.findByRole('button',{name:'查找全场事实'}));const input=screen.getByLabelText('事实关键词')
    fireEvent.change(input,{target:{value:'校准'}});expect(api).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('button',{name:'跨所有分区查找'}));await screen.findByText('方法分区：校准须由两人核对。')
    expect(decodeURIComponent(api.mock.calls[1][0])).toBe('/live/v2/meetings/m1/minutes/search?q=校准')
    expect(api.mock.calls.every(([path])=>path.includes('/minutes?')||path.includes('/minutes/search?'))).toBe(true)
    fireEvent.change(input,{target:{value:'另一问'}});expect(screen.queryByText('方法分区：校准须由两人核对。')).toBeNull()
  })
  it('shows a verified qualified headline, preserves the entire fact and does not crop long exceptions',async()=>{
    const full='只有在验证完成以后，才允许在甲区试行，不得在乙区推广。'
    const long='非'.repeat(92)+'必须逐项核实范围。'
    const api=vi.fn(async()=>({...ready,items:[{...ready.items[0],display_text:'仅甲区，未验证不得试行。',text:full},{...ready.items[0],id:'second',text:long}],total:2}))
    render(<MinutesWorkspace api={api as unknown as LocalApi} meetingId="m1" native={false} onLocate={()=>{}}/>)
    await screen.findByText('仅甲区，未验证不得试行。');fireEvent.click(screen.getByText('完整事实、限定与原话'))
    expect(screen.getByText(full)).toBeTruthy();expect(screen.getByText(long)).toBeTruthy();expect(screen.getByText(/为保留条件和否定/)).toBeTruthy()
  })
  it.each([['older','延续：上一场说法 · 甲区 · 交付：验收单'],['new','确认为独立新任务，不沿用旧任务']])('does not create or reassign a task until user reviews and confirms its lineage: %s',async(wanted,label)=>{
    const fn=vi.fn(async(path:string)=>path.endsWith('/events')?{event_id:'e'}:{...ready,items:[{...ready.items[0],kind:'action',requires_rebind:true,ancestor_options:[{id:'older',text:'上一场说法',scope:'甲区',deliverable:'验收单'}]}]})
    render(<MinutesWorkspace api={fn as unknown as LocalApi} meetingId="m" native={false} onLocate={()=>{}}/>)
    fireEvent.click(await screen.findByText('任务来源有变动，尚未确认是否延续'));expect(screen.getByRole('button',{name:'确认这项任务的沿革'})).toBeDisabled()
    expect(screen.getByRole('option',{name:label})).toBeTruthy();fireEvent.change(screen.getByLabelText('任务沿革'),{target:{value:wanted}})
    expect(fn.mock.calls.some(([p])=>p.endsWith('/events'))).toBe(false)
    fireEvent.click(screen.getByRole('button',{name:'确认这项任务的沿革'}));await vi.waitFor(()=>expect(fn).toHaveBeenCalledWith('/live/v2/meetings/m/minutes/events',{method:'POST',body:{key:expect.any(String),expected_revision:2,fact_id:'f1',action:'rebind_task',field:'task_lineage',value:wanted}}))
  })
  it('removes a supplied destination from native commands',() => {
    expect(sanitizeNativePayload({action:'chooseObsidianVault',content:'/sensitive',fileId:'bad'})).toEqual({action:'chooseObsidianVault'})
  })
})
