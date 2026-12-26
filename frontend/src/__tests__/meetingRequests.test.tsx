import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { toast } from '../components/liquid-glass/glass-toast'
import { App } from '../App'
import { detectionStatus } from '../lib/detectionStatus'
import type { MeetingSnapshot, TranscriptReading } from '../lib/types'

vi.mock('../components/liquid-glass', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../components/liquid-glass')>()),
  GlassLayer: () => null,
  GlassStyles: () => null,
}))

vi.mock('../components/liquid-glass/glass-toast', () => ({
  GlassToaster: () => null,
  toast: vi.fn(),
}))

vi.mock('../components/liquid-glass/glass-dialog', () => ({
  GlassDialog: ({ open, children }: { open: boolean; children: React.ReactNode }) =>
    open ? <div role="dialog">{children}</div> : null,
  GlassDialogContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDialogTitle: ({ children }: { children: React.ReactNode }) => <h2>{children}</h2>,
  GlassDialogDescription: ({ children }: { children: React.ReactNode }) => <p>{children}</p>,
  GlassDialogFooter: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}))

const alpha = { id: 'a', title: '示例甲', state: 'ended' }
const beta = { id: 'b', title: '示例乙', state: 'ended' }
const snapshot = (meeting = alpha, generation = 1) => ({
  meeting: { ...meeting, summary: { state: 'completed', generation } },
  segments: [],
  documents: [],
  questions: [],
})

function deferred() {
  let resolve!: (res: Response) => void
  let reject!: (err: Error) => void
  const response = new Promise<Response>((done, fail) => { resolve = done; reject = fail })
  return {
    disconnect: () => act(async () => reject(new TypeError('connection lost'))),
    response,
    send: async (data: unknown, status = 200) => {
      await act(async () => resolve(Response.json(data, { status })))
    },
  }
}

function navigate(hash: string) {
  window.history.replaceState(null, '', hash)
  fireEvent(window, new HashChangeEvent('hashchange'))
}

function mount(firstSnapshot = Promise.resolve(Response.json(snapshot())), action?: ReturnType<typeof deferred>, endpoint = '/questions/test-card/actions') {
  window.history.replaceState(null, '', '#meeting/a?view=files')
  window.sessionStorage.setItem('wb_access', 'synthetic')
  const files: ReturnType<typeof deferred>[] = []
  const refreshes: ReturnType<typeof deferred>[] = []
  let first = true
  vi.stubGlobal('fetch', vi.fn((path: string) => {
    if (action && path.endsWith(endpoint)) return action.response
    if (path.endsWith('/home')) {
      return Promise.resolve(Response.json({ member: { role: 'owner' }, meetings: [alpha, beta], materials: [] }))
    }
    if (path.endsWith('/snapshot') && first) {
      first = false
      return firstSnapshot
    }
    if (path.endsWith('/snapshot') || path.includes('/files/')) {
      const request = deferred()
      if (path.endsWith('/snapshot')) refreshes.push(request)
      else files.push(request)
      return request.response
    }
    return Promise.resolve(Response.json({}))
  }))
  render(<App />)
  return { files, refreshes }
}

const dirty = () => fireEvent(window, new CustomEvent('zsjh-meeting-dirty'))
const preview = () => document.getElementById('meeting-file-preview')

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
  window.sessionStorage.removeItem('wb_access')
  window.history.replaceState(null, '', '#meetings')
})

describe('deletion fence notices', () => {
  it('drops previously loaded meeting content when the same meeting is fenced', async () => {
    const { files, refreshes } = mount()
    fireEvent.click(await screen.findByText('阅读纪要'))
    await files[0].send({ content: '合成会议内容已在画面显示' })
    expect(preview()).toHaveTextContent('合成会议内容已在画面显示')
    dirty()
    await waitFor(() => expect(refreshes.length).toBeGreaterThan(0))
    await refreshes[0].send({ error: '会议删除未完成', code: 'meeting_deletion_fenced' }, 409)
    await waitFor(() => expect(window.location.hash).toBe('#meetings'))
    expect(screen.queryByText('合成会议内容已在画面显示')).not.toBeInTheDocument()
    expect(screen.getByText('全部会议', { selector: 'h1' })).toBeInTheDocument()
  })
})

describe('meeting file reads', () => {
  it.each([200, 500])('ignores a late summary (%s) after a faster transcript', async (status) => {
    const { files } = mount()
    fireEvent.click(await screen.findByText('阅读纪要'))
    fireEvent.click(screen.getByText('在线预览'))
    await files[1].send({ content: '转写正文' })
    await files[0].send({ content: '旧纪要', error: '旧错误' }, status)
    expect(preview()).toHaveTextContent('完整转写')
    expect(preview()).toHaveTextContent('转写正文')
    expect(toast).not.toHaveBeenCalled()
  })

  it('keeps the newer spinner, rejects duplicate reads and distinguishes failure from empty content', async () => {
    const { files } = mount()
    fireEvent.click(await screen.findByText('阅读纪要'))
    fireEvent.click(screen.getByText('在线预览'))
    fireEvent.click(screen.getByText('在线预览'))
    expect(files).toHaveLength(2)
    await files[0].send({ error: '过期' }, 500)
    expect(preview()).toHaveTextContent('正在加载内容')
    await files[1].send({ error: '内部路径不可展示' }, 500)
    expect(preview()).toHaveTextContent('文件读取失败')
    expect(document.body).not.toHaveTextContent('内部路径不可展示')
    expect(preview()).not.toHaveTextContent('暂无可展示')
    fireEvent.click(screen.getByText('重新读取'))
    await files[2].send({ content: '' })
    expect(preview()).toHaveTextContent('暂无可展示')
    fireEvent.click(screen.getByText('在线预览'))
    expect(files).toHaveLength(3)
  })

  it('does not reopen after close or let an earlier read replace a reopened file', async () => {
    const { files } = mount()
    const button = await screen.findByText('阅读纪要')
    fireEvent.click(button)
    fireEvent.click(screen.getByText('收起预览'))
    await files[0].send({ content: '过期' })
    expect(preview()).toBeNull()
    fireEvent.click(button)
    fireEvent.click(screen.getByText('收起预览'))
    fireEvent.click(button)
    await files[2].send({ content: '最新' })
    await files[1].send({ content: '过期' })
    expect(preview()).toHaveTextContent('最新')
  })

  it.each(['#meetings', '#meeting/b?view=files'])('retires reads across %s and a return to the same meeting', async (route) => {
    const { files, refreshes } = mount()
    fireEvent.click(await screen.findByText('阅读纪要'))
    navigate(route)
    navigate('#meeting/a?view=files')
    await waitFor(() => expect(refreshes.length).toBeGreaterThan(0))
    await refreshes[refreshes.length - 1].send(snapshot())
    fireEvent.click(await screen.findByText('在线预览'))
    await files[1].send({ content: '重新进入' })
    await files[0].send({ content: '离开前' })
    expect(preview()).toHaveTextContent('重新进入')
  })

  it('discards file responses from a previous login to the same meeting', async () => {
    const { files, refreshes } = mount()
    fireEvent.click(await screen.findByText('阅读纪要'))
    dirty()
    await waitFor(() => expect(refreshes).toHaveLength(1))
    await refreshes[0].send({}, 401)
    fireEvent.change(await screen.findByLabelText('工作区访问码'), { target: { value: 'second-synthetic' } })
    fireEvent.click(screen.getByText('进入工作区'))
    await waitFor(() => expect(refreshes).toHaveLength(2))
    await refreshes[1].send(snapshot())
    fireEvent.click(await screen.findByText('在线预览'))
    await files[1].send({ content: '新会话' })
    await files[0].send({ content: '上次登录' })
    expect(preview()).toHaveTextContent('新会话')
  })

  it('retires a pending summary when its revision changes', async () => {
    const { files, refreshes } = mount()
    fireEvent.click(await screen.findByText('阅读纪要'))
    dirty()
    await waitFor(() => expect(refreshes).toHaveLength(1))
    await refreshes[0].send(snapshot(alpha, 2))
    await files[0].send({ content: '旧版本' })
    expect(preview()).toBeNull()
  })
})

describe('meeting snapshot reads', () => {
  it('offers a sanitized initial retry and retains a known snapshot when refresh fails', async () => {
    const first = deferred()
    const { refreshes } = mount(first.response)
    await screen.findByText('正在加载会议数据…')
    await first.send({ error: '私有错误详情' }, 500)
    expect(await screen.findByText('未能载入这场会议')).toBeInTheDocument()
    expect(screen.queryByText('请选择一场会议')).toBeNull()
    expect(document.body).not.toHaveTextContent('私有错误详情')
    fireEvent.click(screen.getByText('重试'))
    await refreshes[0].send(snapshot())
    expect(await screen.findByText('阅读纪要')).toBeInTheDocument()
    dirty()
    await waitFor(() => expect(refreshes).toHaveLength(2))
    await refreshes[1].send({ error: '私有错误详情' }, 500)
    expect(screen.getByText('阅读纪要')).toBeInTheDocument()
    expect(screen.getByText(/同步失败/)).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent('私有错误详情')
    dirty()
    await waitFor(() => expect(refreshes).toHaveLength(3))
    await refreshes[2].send(snapshot())
    expect(screen.queryByText(/同步失败/)).toBeNull()
  })

  it('joins a scheduled retry already in flight and ignores a late response after leaving and returning', async () => {
    const first = deferred()
    const { refreshes } = mount(first.response)
    await screen.findByText('正在加载会议数据…')
    navigate('#meetings')
    navigate('#meeting/a?view=files')
    await waitFor(() => expect(refreshes).toHaveLength(1))
    await refreshes[0].send({}, 500)
    dirty()
    await waitFor(() => expect(refreshes).toHaveLength(2))
    fireEvent.click(screen.getByText('重试'))
    expect(refreshes).toHaveLength(2)
    expect(screen.getByText('正在加载会议数据…')).toBeInTheDocument()
    await refreshes[1].send(snapshot())
    await first.send(snapshot({ ...alpha, title: '旧会话' }))
    expect(document.getElementById('session-title')).toHaveTextContent('示例甲')
  })

  it('never lets a previous meeting release the new request or consume its queued refresh', async () => {
    const first = deferred()
    const { refreshes } = mount(first.response)
    await screen.findByText('正在加载会议数据…')
    navigate('#meeting/b?view=files')
    await waitFor(() => expect(refreshes).toHaveLength(1))
    dirty()
    await first.send({ error: '旧会失败' }, 500)
    expect(screen.getByText('正在加载会议数据…')).toBeInTheDocument()
    expect(screen.queryByText('未能载入这场会议')).toBeNull()
    await refreshes[0].send(snapshot(beta))
    await waitFor(() => expect(refreshes).toHaveLength(2))
    await refreshes[1].send(snapshot(beta))
    expect(document.getElementById('session-title')).toHaveTextContent('示例乙')
  })
})

it.each([{ statuses: [200, 409] as const }, { statuses: [503, 0] as const }])('holds retry pending across a pre-action poll, even on action statuses $statuses', async ({ statuses }) => {
  vi.useFakeTimers()
  try {
    const flush = async (ms = 0) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms) }) }
    const makeCard = (id: string) => ({
      id, title: '合成题-' + id, state: 'completed', meeting_id: 'a',
      version: 2, generation: 3, result: { answer: '合成正文', brief: { short_answer: '旧轮结论' }, evidence_status: 'supported' },
    })
    const cardA = makeCard('card-a')
    const cardB = makeCard('card-b')
    const cards = [cardA, cardB]
    const actions = new Map<string, ReturnType<typeof deferred>>([
      ['card-a', deferred()],
      ['card-b', deferred()],
    ])
    const base = snapshot()
    window.history.replaceState(null, '', '#meeting/a?view=files')
    window.sessionStorage.setItem('wb_access', 'synthetic')
    const refreshes: ReturnType<typeof deferred>[] = []
    let first = true
    vi.stubGlobal('fetch', vi.fn((path: string) => {
      for (const [id, d] of actions) {
        if (path.endsWith('/questions/' + id + '/actions')) return d.response
      }
      if (path.endsWith('/home')) {
        return Promise.resolve(Response.json({ member: { role: 'owner' }, meetings: [alpha, beta], materials: [] }))
      }
      if (path.endsWith('/snapshot') && first) {
        first = false
        return Promise.resolve(Response.json({ ...base, questions: [cardA] }))
      }
      if (path.endsWith('/snapshot')) {
        const request = deferred()
        refreshes.push(request)
        return request.response
      }
      return Promise.resolve(Response.json({}))
    }))
    render(<App />)
    await flush()
    expect(screen.getByText('阅读纪要')).toBeInTheDocument()

    for (let idx = 0; idx < statuses.length; idx++) {
      const status = statuses[idx]
      const card = cards[idx]
      const action = actions.get(card.id)!
      const snapForCard = { ...base, questions: [card] }
      if (idx > 0) {
        const swapIdx = refreshes.length
        dirty()
        await flush(60)
        expect(refreshes).toHaveLength(swapIdx + 1)
        await refreshes[swapIdx].send(snapForCard)
        await flush()
      }
      navigate('#meeting/a?view=questions&question=' + card.id)
      await flush()
      expect(screen.getByText('修改与操作')).toBeInTheDocument()
      expect(screen.getAllByText('旧轮结论').length).toBeGreaterThan(0)
      const preIndex = refreshes.length
      dirty()
      await flush(60)
      expect(refreshes).toHaveLength(preIndex + 1)
      fireEvent.click(screen.getByText('修改与操作'))
      fireEvent.click(screen.getByText('重新查证'))
      expect(screen.queryByText(/旧轮结论|有来源支持/)).toBeNull()
      if (status === 0) await action.disconnect()
      else if (status === 409) await action.send({ write_status: 'not_applied', error: '问题已有新版本，请刷新' }, status)
      else await action.send({ ...card, generation: 6, version: 3, state: 'queued' }, status)
      await flush()
      await refreshes[preIndex].send(snapForCard)
      await flush(60)
      expect(refreshes).toHaveLength(preIndex + 2)
      expect(screen.queryByText(/旧轮结论|有来源支持/)).toBeNull()
      await refreshes[preIndex + 1].send(snapForCard)
      await flush()
      if (status === 409) {
        expect(screen.getAllByText('旧轮结论').length).toBeGreaterThan(0)
      } else {
        expect(screen.queryByText(/旧轮结论|有来源支持/)).toBeNull()
        if (status === 503 || status === 0) expect(document.getElementById('results-panel')).toHaveTextContent('操作结果未确认')
        if (status === 200) {
          for (const fields of [{ version: 3, generation: 4 }, { version: 2, generation: 6 }]) {
            const next = refreshes.length
            dirty()
            await flush(60)
            expect(refreshes).toHaveLength(next + 1)
            await refreshes[next].send({ ...base, questions: [{ ...card, ...fields }] })
            await flush()
            expect(screen.queryByText(/旧轮结论|有来源支持/)).toBeNull()
          }
        }
        const next = refreshes.length
        dirty()
        await flush(60)
        expect(refreshes).toHaveLength(next + 1)
        await refreshes[next].send({ ...base, questions: [{
          ...card, version: 3, generation: 6, state: 'outcome_unknown', error: '连接提前结束',
        }] })
        await flush()
        expect(screen.getByText('连接提前结束')).toBeInTheDocument()
        expect(document.getElementById('results-panel')).not.toHaveTextContent('操作结果未确认')
        expect(screen.queryByText(/旧轮结论|有来源支持|依据已变化/)).toBeNull()
      }
    }
  } finally {
    vi.useRealTimers()
  }
})

it.each(['meeting', 'generation', 'permission', 'public-query'])('retires stale edit dialogs on a %s change', async cause => {
  const card = { id: 'test-card', title: '合成编辑问题', public_query: '合成公开词', state: cause === 'public-query' ? 'failed' : 'completed', meeting_id: 'a',
    version: 2, generation: 3, result: { answer: '合成答复' } }
  const { refreshes } = mount(Promise.resolve(Response.json({ ...snapshot(), questions: [card] })))
  await screen.findByText('阅读纪要')
  navigate('#meeting/a?view=questions&question=test-card')
  const draft = cause === 'public-query' ? card.public_query : card.title
  if (cause === 'public-query') fireEvent.click(await screen.findByText('设置检索词'))
  else {
    fireEvent.click(await screen.findByText('修改与操作'))
    fireEvent.click(screen.getByText('修改问题'))
  }
  expect(await screen.findByDisplayValue(draft)).toBeInTheDocument()
  if (cause === 'meeting') navigate('#meeting/b?view=files')
  else dirty()
  await waitFor(() => expect(refreshes).toHaveLength(1))
  if (cause === 'meeting') await refreshes[0].send(snapshot(beta))
  else if (cause === 'permission') await refreshes[0].send({}, 403)
  else await refreshes[0].send({ ...snapshot(), questions: [{ ...card, generation: 4 }] })
  expect(screen.queryByDisplayValue(draft)).toBeNull()
  expect(vi.mocked(fetch).mock.calls.filter(([path]) => String(path).endsWith('/actions'))).toHaveLength(0)
  expect(vi.mocked(fetch).mock.calls.filter(([, options]) => options?.method === 'PATCH')).toHaveLength(0)
})

it.each(['evidence', 'document'])('retires the pre-denial poll on a local %s 403 and waits for a new authorized snapshot', async kind => {
  const card = { id: 'test-card', title: '待核对问题', state: 'completed', meeting_id: 'a',
    version: 2, generation: 3, artifact_id: 'doc', result: {
      answer: '合成答复', brief: { short_answer: '有效短答' }, evidence_status: 'meeting_context',
      meeting_evidence: [{ segment_id: 'unloaded', revision: 3, quote: '合成引文' }],
    } }
  const first = { ...snapshot(), transcript_page: { revision_epoch: 0 }, questions: [card],
    documents: [{ id: 'doc', state: 'saved', hash: 'hash', meeting_id: 'a', question_id: card.id,
      question_version: card.version, basis_stale: false }] }
  const read = deferred()
  const { refreshes } = mount(Promise.resolve(Response.json(first)), read,
    kind === 'evidence' ? '/questions/test-card/evidence' : '/artifacts/doc')
  await screen.findByText('阅读纪要')
  navigate('#meeting/a?view=questions&question=test-card')
  await screen.findByText('修改与操作')
  dirty()
  await waitFor(() => expect(refreshes).toHaveLength(1))
  fireEvent.click(screen.getByText(kind === 'evidence' ? '证据来源' : 'Markdown'))
  if (kind === 'evidence') fireEvent.click(await screen.findByText('只读预览'))
  expect(screen.getByText('有效短答')).toBeInTheDocument()
  await read.send({ error: '成员已失效' }, 403)
  expect(screen.queryByText(/有效短答|修改与操作|只读预览|另存/)).toBeNull()
  await refreshes[0].send(first)
  expect(screen.queryByText(/有效短答|修改与操作|只读预览|另存/)).toBeNull()
  fireEvent.click(screen.getByText('参考回答'))
  dirty()
  await waitFor(() => expect(refreshes).toHaveLength(2))
  await refreshes[1].send(first)
  expect(screen.getByText('修改与操作')).toBeInTheDocument()
  expect(screen.getByText('合成答复')).toBeInTheDocument()
})

it('explains a confirmed edit conflict after the dialog has retired', async () => {
  const card = { id: 'test-card', title: '合成题', state: 'completed', meeting_id: 'a',
    version: 2, generation: 3, result: { answer: '合成答复' } }
  const first = { ...snapshot(), questions: [card] }
  const edit = deferred()
  const { refreshes } = mount(Promise.resolve(Response.json(first)), edit, '/questions/test-card')
  await screen.findByText('阅读纪要')
  navigate('#meeting/a?view=questions&question=test-card')
  fireEvent.click(await screen.findByText('修改与操作'))
  fireEvent.click(screen.getByText('修改问题'))
  fireEvent.click(await screen.findByText('保存修改'))
  expect(screen.queryByText('合成答复')).toBeNull()
  await edit.send({ write_status: 'not_applied', error: '问题已有新版本，请刷新' }, 409)
  await waitFor(() => expect(refreshes).toHaveLength(1))
  await refreshes[0].send(first)
  expect(toast).toHaveBeenCalledWith(expect.stringContaining('未提交修改'))
  expect(screen.getByText('合成答复')).toBeInTheDocument()
})

it.each(['same', 'switch', 'late'])('keeps actionable edit feedback only in the originating dossier (%s)', async scenario => {
  const card = { id: 'test-card', title: '合成题', state: 'completed', meeting_id: 'a',
    version: 2, generation: 3, result: { answer: '原始答复' } }
  const first = { ...snapshot(), questions: [card, { ...card, id: 'second', title: '其他题' }] }
  const edit = deferred()
  const { refreshes } = mount(Promise.resolve(Response.json(first)), edit, '/questions/test-card')
  await screen.findByText('阅读纪要')
  const select = (id: string) => navigate('#meeting/a?view=questions&question=' + id)
  const alert = () => document.querySelector('#results-panel > [role="alert"]')
  select('test-card')
  fireEvent.click(await screen.findByText('修改与操作'))
  fireEvent.click(screen.getByText('修改问题'))
  fireEvent.click(await screen.findByLabelText('本次必须联网查证'))
  fireEvent.click(screen.getByText('保存修改'))
  if (scenario === 'late') {
    select('second')
    select('test-card')
  }
  await edit.send({ write_status: 'not_applied', error: '不展示原始详情' }, 400)
  await waitFor(() => expect(refreshes).toHaveLength(1))
  await refreshes[0].send(first)
  expect(screen.getByText('原始答复')).toBeInTheDocument()
  expect(document.body).not.toHaveTextContent('不展示原始详情')
  if (scenario !== 'late') {
    expect(alert()).toBeVisible()
    expect(alert()).toHaveTextContent(/未提交修改.*公开检索词/)
    if (scenario === 'switch') {
      select('second')
      expect(alert()).toBeNull()
      select('test-card')
    } else {
      fireEvent.click(screen.getByText('修改与操作'))
      fireEvent.click(screen.getByText('修改问题'))
    }
  }
  expect(alert()).toBeNull()
  expect(vi.mocked(fetch).mock.calls.filter(([, options]) => options?.method === 'PATCH')).toHaveLength(1)
})

it('retires the desktop session once on 401 and waits for a fresh document handshake', async () => {
  vi.useFakeTimers()
  try {
    const postMessage = vi.fn()
    vi.stubGlobal('webkit', { messageHandlers: { workbench: { postMessage } } })
    vi.stubGlobal('__ZSJH_WORKBENCH_ACCESS__', 'synthetic-desktop')
    const { files, refreshes } = mount()
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    fireEvent.click(screen.getByText('阅读纪要'))
    dirty()
    await act(async () => { await vi.advanceTimersByTimeAsync(60) })
    expect(refreshes).toHaveLength(1)
    await files[0].send({}, 401)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(screen.queryByText('在线预览')).toBeNull()
    expect(screen.queryByLabelText('工作区访问码')).toBeNull()
    const calls = vi.mocked(fetch).mock.calls.length
    await refreshes[0].send(snapshot({ ...alpha, title: '失效页面' }))
    dirty()
    await act(async () => { await vi.advanceTimersByTimeAsync(130) })
    expect(fetch).toHaveBeenCalledTimes(calls)
    expect(document.body).not.toHaveTextContent('失效页面')
    expect(postMessage.mock.calls.filter(([v]) => v.action === 'workbenchConnectionFailed')).toHaveLength(1)
    cleanup()
    vi.stubGlobal('__ZSJH_WORKBENCH_ACCESS__', 'synthetic-desktop')
    mount()
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(screen.getByText('在线预览')).toBeInTheDocument()
    expect(postMessage.mock.calls.filter(([v]) => v.action === 'workbenchConnected')).toHaveLength(2)
  } finally {
    vi.useRealTimers()
  }
})

it('projects search hits through the current authorized meeting, including pending, changed and missing cards', async () => {
  const card = { id: 'test-card', title: '示例现题', state: 'completed', meeting_id: 'a',
    version: 2, generation: 3, result: { answer: '本轮文本' } }
  const first = { ...snapshot(), questions: [card] }
  const query = deferred()
  const { refreshes } = mount(Promise.resolve(Response.json(first)), query,
    '/search?q=' + encodeURIComponent('示例') + '&segment_offset=0&question_offset=0')
  await screen.findByText('阅读纪要')
  const input = screen.getByLabelText('搜索本场转写或查证问题')
  fireEvent.input(input, { target: { value: '示例' } })
  const hits = { segments: [], segment_total: 0, question_total: 2, questions: [
    { id: 'test-card', state: 'failed', title: '示例过期' }, { id: 'missing', state: 'completed', title: '示例误中' },
  ] }
  await query.send(hits)
  await waitFor(() => expect(document.getElementById('meeting-search-popover')).toHaveTextContent('示例现题'))
  const popover = document.getElementById('meeting-search-popover')!
  expect(popover).toHaveTextContent('已完成')
  expect(popover).not.toHaveTextContent(/过期|误中|completed|failed/)
  dirty()
  await waitFor(() => expect(refreshes).toHaveLength(1))
  await refreshes[0].send({ ...first, questions: [{ ...card, state: 'outcome_unknown', generation: 4 }] })
  expect(popover).toHaveTextContent('结果待确认')
  fireEvent.click(popover.querySelector('[data-search-hit="question"]')!)
  expect(await screen.findByText('修改与操作')).toBeInTheDocument()
  expect(screen.queryByText('本轮文本')).toBeNull()
  fireEvent.focus(input)
  fireEvent.input(input, { target: { value: '其他' } })
  expect(document.getElementById('meeting-search-popover')).not.toHaveTextContent('示例现题')
})


it.each([
  { status: 400, marked: true }, { status: 403, marked: true },
  { status: 413, marked: true }, { status: 415, marked: true },
  { status: 403, marked: false }, { status: 400, marked: false },
  { status: 409, marked: false }, { status: 503, marked: true },
  { status: 404, marked: false },
])('requires proof before restoring a rejected edit ($status, marked: $marked)', async ({ status, marked }) => {
  const card = { id: 'test-card', title: '合成题', state: 'completed', meeting_id: 'a',
    version: 2, generation: 3, result: { answer: '尚未核对的原答' } }
  const first = { ...snapshot(), questions: [card] }
  const edit = deferred()
  const { refreshes } = mount(Promise.resolve(Response.json(first)), edit, '/questions/test-card')
  await screen.findByText('阅读纪要')
  navigate('#meeting/a?view=questions&question=test-card')
  fireEvent.click(await screen.findByText('修改与操作'))
  fireEvent.click(screen.getByText('修改问题'))
  fireEvent.click(await screen.findByText('保存修改'))
  await edit.send({ error: '原始内部细节', write_status: marked ? 'not_applied' : undefined }, status)
  const confirmed = marked && status < 500
  expect(toast).toHaveBeenCalledWith(expect.stringContaining(confirmed ? '未提交' : '未确认'))
  expect(toast).not.toHaveBeenCalledWith(expect.stringContaining('原始内部细节'))
  expect(screen.queryByText('尚未核对的原答')).toBeNull()
  await waitFor(() => expect(refreshes).toHaveLength(1))
  await refreshes[0].send(status === 404 ? snapshot() : first)
  expect(Boolean(screen.queryByText('尚未核对的原答'))).toBe(confirmed)
  expect(Boolean(screen.queryByText('修改与操作'))).toBe(confirmed)
  const panel = document.getElementById('results-panel')
  expect(panel).not.toHaveTextContent('原始内部细节')
  if (status !== 404) expect(panel).toHaveTextContent(confirmed ? '未提交' : '未确认')
  expect(vi.mocked(fetch).mock.calls.filter(([, options]) => options?.method === 'PATCH')).toHaveLength(1)
})

it('retires a denied priority write, without demanding an artificial new generation', async () => {
  const card = { id: 'test-card', title: '合成排队', state: 'queued', meeting_id: 'a', version: 2, generation: 3 }
  const first = { ...snapshot(), questions: [card] }
  const action = deferred()
  const { refreshes } = mount(Promise.resolve(Response.json(first)), action)
  await screen.findByText('阅读纪要')
  navigate('#meeting/a?view=questions&question=test-card')
  fireEvent.click(await screen.findByText('修改与操作'))
  fireEvent.click(screen.getByText('优先处理'))
  await action.send({}, 403)
  expect(screen.queryByText('修改与操作')).toBeNull()
  await waitFor(() => expect(refreshes).toHaveLength(1))
  await refreshes[0].send(first)
  expect(screen.getByText('修改与操作')).toBeInTheDocument()
  expect(vi.mocked(fetch).mock.calls.filter(([path]) => String(path).endsWith('/actions'))).toHaveLength(1)
})


it('keeps the latest search results when an older first page arrives last', async () => {
  const oldPage = deferred()
  const newPage = deferred()
  mount()
  await screen.findByText('阅读纪要')
  const fetcher = vi.mocked(fetch)
  const original = fetcher.getMockImplementation()!
  const searchUrl = (query: string) =>
    '/live/v2/meetings/a/search?q=' + encodeURIComponent(query) + '&segment_offset=0&question_offset=0'
  fetcher.mockImplementation((path, opts) => {
    if (String(path).endsWith(searchUrl('旧请求'))) return oldPage.response
    if (String(path).endsWith(searchUrl('新请求'))) return newPage.response
    return original(path, opts)
  })
  const input = screen.getByLabelText('搜索本场转写或查证问题')
  const hasRequested = (query: string) => fetcher.mock.calls.some(([path]) => String(path).endsWith(searchUrl(query)))
  fireEvent.input(input, { target: { value: '旧请求' } })
  await waitFor(() => expect(hasRequested('旧请求')).toBe(true))
  fireEvent.input(input, { target: { value: '新请求' } })
  await waitFor(() => expect(hasRequested('新请求')).toBe(true))
  const page = (id: string, text: string) => ({
    segments: [{ segment_id: id, source: 'microphone', text }],
    segment_total: 1, questions: [], question_total: 0,
  })
  await newPage.send(page('new', '最新搜索命中'))
  expect(await screen.findByText('最新搜索命中')).toBeInTheDocument()
  await oldPage.send(page('old', '过期搜索命中'))
  expect(screen.getByText('最新搜索命中')).toBeInTheDocument()
  expect(screen.queryByText('过期搜索命中')).toBeNull()
})

it('preserves raw search pagination and ignores append during a new query debounce', async () => {
  const card = { id: 'test-card', title: '合成现题', state: 'paused', meeting_id: 'a', version: 2, generation: 3 }
  const first = { ...snapshot(), questions: [card, { ...card, id: 'second', title: '合成次题' }] }
  const page = { segments: [], segment_total: 0, question_total: 3, more_questions: true,
    questions: [{ id: 'test-card', title: '合成旧题', version: 1 }, { id: 'second', version: 3, title: '合成未同步' }] }
  const append = deferred()
  mount(Promise.resolve(Response.json(first)))
  await screen.findByText('阅读纪要')
  const fetcher = vi.mocked(fetch)
  const original = fetcher.getMockImplementation()!
  fetcher.mockImplementation((path, opts) => {
    if (!String(path).includes('/search?')) return original(path, opts)
    return String(path).endsWith('question_offset=2') ? append.response : Promise.resolve(Response.json(page))
  })
  const input = screen.getByLabelText('搜索本场转写或查证问题')
  fireEvent.input(input, { target: { value: '合成' } })
  await screen.findByText('合成现题')
  fireEvent.click(screen.getByText('查看本场全部结果'))
  const more = await screen.findByText('加载更多')
  expect(document.getElementById('meeting-search-panel')).toHaveTextContent('已暂停')
  expect(document.getElementById('meeting-search-panel')).not.toHaveTextContent(/旧题|次题|未同步/)
  fireEvent.click(more)
  expect(fetcher.mock.calls.some(([path]) => String(path).endsWith('question_offset=2'))).toBe(true)
  fireEvent.input(input, { target: { value: '换词' } })
  await append.send({ ...page, questions: [{ id: 'second', version: 2, title: '合成延迟' }] })
  expect(document.getElementById('meeting-search-panel')).not.toHaveTextContent(/现题|次题|延迟/)
  expect(document.getElementById('meeting-search-popover')).not.toHaveTextContent(/现题|次题|延迟/)
})

it('reports a failed native bootstrap only once and never falls through to a browser login', async () => {
  const postMessage = vi.fn()
  vi.stubGlobal('webkit', { messageHandlers: { workbench: { postMessage } } })
  vi.stubGlobal('__ZSJH_WORKBENCH_ACCESS__', 'rejected-desktop')
  const home = deferred()
  mount(undefined, home, '/home')
  await home.send({}, 401)
  expect(postMessage.mock.calls.filter(([v]) => v.action === 'workbenchConnectionFailed')).toHaveLength(1)
  expect(postMessage.mock.calls.some(([v]) => v.action === 'workbenchConnected')).toBe(false)
  expect(screen.queryByLabelText('工作区访问码')).toBeNull()
  expect(fetch).toHaveBeenCalledTimes(1)
})

describe('new speech detection feedback', () => {
  const live = {
    ...alpha, state: 'active', mode: 'live', data_scope: 'real', research_paused: false,
    permissions: { model: true, search: false }, coordinator_state: 'running',
  }
  const reading = (meeting: object, model_enabled = true) => ({
    ...snapshot(), meeting: { ...live, ...meeting }, capabilities: { model_enabled, search_enabled: false },
    automation_progress: { label: '正常', detail: 'https://example.invalid/secret' },
  })
  const badge = () => document.getElementById('meeting-state')!
  const dialogStatus = () => screen.getByText('识别进度').nextElementSibling
  const retryButton = () => screen.queryByRole('button', { name: '重试问题识别' })
  const scheduled = { state: 'scheduled', attempts: 2, max_attempts: 3 }
  const timedOut = {
    coordinator_error: 'outcome_unknown',
    coordinator_error_message: '伪造提示 https://example.invalid/secret',
    coordinator_error_details: { code: 'read_timeout', suggestion: '私密内容' },
  }
  const failed = { ...timedOut, coordinator_state: 'outcome_unknown' }

  it.each([
    [failed, '问题识别已中断', '未收到完整结果', true, undefined],
    [{ coordinator_state: 'outcome_unknown' }, '问题识别已中断', '上次识别结果未确认', true, undefined],
    [{ coordinator_state: 'failed', coordinator_error: 'model_contract_invalid',
      coordinator_error_details: { issues: [{ code: 'invalid_json' }] } }, '问题识别已中断', '结果未通过校验', true, undefined],
    [{ coordinator_state: 'failed', coordinator_error: 'continuation_limit' }, '问题识别已中断', '请先核对转写', true, undefined],
    [{ coordinator_state: 'failed', coordinator_error_details: { http_status: 429, provider_code: 'insufficient_quota' } },
      '问题识别已中断', '模型服务额度不足', true, undefined],
    [{ coordinator_state: 'pending', detection_service_retry: { state: 'exhausted' },
      detection_service_error: { http_status: 401 } }, '问题识别已中断', '认证失败', true, undefined],
    [{ coordinator_state: 'pending', detection_service_retry: { state: 'exhausted' } },
      '问题识别已中断', '确认模型服务状态', false, undefined],
    [{ ...timedOut, coordinator_state: 'retry_wait', coordinator_retry: scheduled,
      detection_service_retry: { state: 'exhausted' }, detection_service_error: { http_status: 401 } },
      '问题识别已中断', '认证失败', true, undefined],
    [{ ...timedOut, coordinator_retry: { state: 'running' }, detection_service_retry: { state: 'exhausted' },
      detection_service_error: { http_status: 403 } }, '问题识别已中断', '拒绝访问', false, undefined],
    [{ ...timedOut, coordinator_state: 'retry_wait', coordinator_retry: scheduled },
      '问题识别等待重试', '等待自动重试（第 2/3 次）', false, undefined],
    [{ coordinator_state: 'pending', coordinator_retry: scheduled, coordinator_error_details: { http_status: 429 } },
      '问题识别等待重试', '限制了请求', false, undefined],
    [{ ...timedOut, coordinator_retry: { ...scheduled, state: 'running' } },
      '正在重试问题识别', '请等待本次结果', false, undefined],
    [{ ...timedOut, coordinator_retry: { state: 'running' }, detection_service_retry: scheduled },
      '问题识别等待恢复', '正在等待服务恢复', false, undefined],
    [{ ...failed, coordinator_error: 'https://example.invalid/secret', coordinator_error_details: '私密内容' },
      '问题识别已中断', '确认模型服务状态', true, undefined],
    [{ ...failed, research_paused: true }, '自动查证已暂停', '', false, undefined],
    [{ permissions: { model: true, model_recipient_changed: true } }, '问题识别待授权', '', false, 'changed'],
    [{ permissions: { model: false } }, '问题识别待授权', '', false, 'missing'],
    [{ coordinator_state: 'idle' }, '问题识别待命', '', false, undefined],
    [{ coordinator_state: 'pending' }, '等待问题识别', '', false, undefined],
    [{ coordinator_error_message: '私密内容' }, '问题识别状态待确认', '', false, undefined],
    [{ coordinator_state: undefined }, '问题识别状态待确认', '', false, undefined],
    [{ coordinator_state: 'unknown' }, '问题识别状态待确认', '', false, undefined],
    [{ detection_service_retry: { state: 'unknown' } }, '问题识别状态待确认', '', false, undefined],
    [{ coordinator_retry: scheduled }, '问题识别状态待确认', '', false, undefined],
    [{ permissions: undefined }, '问题识别状态待确认', '', false, undefined],
    [{ research_paused: undefined }, '问题识别状态待确认', '', false, undefined],
    [{ mode: 'demo', data_scope: 'synthetic' }, '示例模式', '', false, undefined],
    [{}, '正在识别问题', '', false, undefined],
  ] as const)('projects detectionStatus accurately without leaking raw diagnostics for %o', (meeting, label, notice, canRetry, permission) => {
    const status = detectionStatus(reading(meeting) as unknown as MeetingSnapshot)
    expect(status.label).toBe(label)
    expect(status.tone === 'active').toBe(label === '正在识别问题')
    if (notice) expect(status.notice).toContain(notice)
    expect(Boolean(status.retry)).toBe(canRetry)
    expect(status.permission).toBe(permission)
    expect(JSON.stringify(status)).not.toMatch(/outcome_unknown|example.invalid|私密内容|自动查证运行中/)
  })

  it.each([
    [{}, '正在识别问题', '', false],
    [failed, '问题识别已中断', '未收到完整结果', true],
    [{ coordinator_state: 'unknown' }, '问题识别状态待确认', '', false],
  ] as const)('keeps all App outlets consistent for representative state %o', async (meeting, label, notice, canRetry) => {
    mount(Promise.resolve(Response.json(reading(meeting))))
    fireEvent.click(await screen.findByRole('button', { name: '会议信息' }))
    expect(badge()).toHaveTextContent(label)
    expect(Boolean(badge().querySelector('.live-dot'))).toBe(label === '正在识别问题')
    expect(dialogStatus()).toHaveTextContent(label)
    if (notice) expect(document.body).toHaveTextContent(notice)
    expect(Boolean(retryButton())).toBe(canRetry)
    expect(document.body).not.toHaveTextContent(/outcome_unknown|example.invalid|私密内容|自动查证运行中/)
  })

  it('does not infer activity from stale data, incomplete counters, a disabled model or an ended meeting', async () => {
    const { refreshes } = mount(Promise.resolve(Response.json(reading({}))))
    fireEvent.click(await screen.findByRole('button', { name: '会议信息' }))
    async function poll(data: unknown, status = 200) {
      const i = refreshes.length
      dirty()
      await waitFor(() => expect(refreshes.length).toBeGreaterThan(i))
      await refreshes[i].send(data, status)
      expect(badge().querySelector('.live-dot')).toBeNull()
    }
    await poll({}, 500)
    expect(badge()).toHaveTextContent('状态待确认')
    expect(dialogStatus()).toHaveTextContent('状态待确认')
    await poll(reading({}, false))
    expect(dialogStatus()).toHaveTextContent('问题识别未启用')
    expect(screen.getAllByText(/文字模型尚未启用/)).toHaveLength(1)
    await poll(reading({ ...timedOut, coordinator_state: 'retry_wait', coordinator_retry: { ...scheduled, attempts: 4 } }))
    expect(document.body).not.toHaveTextContent('第 4/3 次')
    await poll(reading({ ...failed, state: 'ended', research_paused: true }))
    expect(badge()).toHaveTextContent('已结束')
    expect(dialogStatus()).toHaveTextContent('已暂停')
    expect(retryButton()).toBeNull()
    await poll(reading({ ...failed, state: 'ended', coordinator_state: 'idle' }))
    expect(badge()).toHaveTextContent('已结束')
    expect(dialogStatus()).toHaveTextContent('已中断')
    expect(retryButton()).not.toBeNull()
  })

  it.each([
    [failed, '重试问题识别', 'retry_coordinator'],
    [{ ...failed, research_paused: true }, '恢复自动查证', 'resume_research'],
    [{}, '暂停自动查证', 'pause_research'],
  ] as const)('sends exactly one control on %s and ignores a pre-control poll', async (before, name, action) => {
    const control = deferred()
    const { refreshes } = mount(Promise.resolve(Response.json(reading(before))), control, '/controls')
    const button = await screen.findByRole('button', { name })
    dirty()
    await waitFor(() => expect(refreshes).toHaveLength(1))
    fireEvent.click(button)
    fireEvent.click(button)
    await control.send({})
    await refreshes[0].send(reading(before))
    expect(badge()).toHaveTextContent('正在确认识别状态')
    expect(retryButton()).toBeNull()
    await waitFor(() => expect(refreshes).toHaveLength(2))
    await refreshes[1].send(reading({ coordinator_state: 'idle' }))
    expect(badge()).toHaveTextContent('问题识别待命')
    const calls = vi.mocked(fetch).mock.calls.filter(([path]) => String(path).endsWith('/controls'))
    expect(calls).toHaveLength(1)
    expect(calls[0][1]?.method).toBe('POST')
    expect(JSON.parse(String(calls[0][1]?.body))).toEqual({ action })
  })

  const sharedWait = { detection_service_retry: scheduled, detection_service_error: { http_status: 429 } }
  const races = [
    { ...sharedWait, coordinator_state: 'failed', coordinator_error: 'request_failed',
      coordinator_error_details: { code: 'http_error', http_status: 401 } },
    { coordinator_state: 'pending', coordinator_error: null, coordinator_retry: { state: 'running' },
      detection_service_retry: { state: 'exhausted' }, detection_service_error: { http_status: 401 } },
  ]
  it.each(races)('allows one explicit recovery when neither lane can advance: %o', async incident => {
    const control = deferred()
    const { refreshes } = mount(Promise.resolve(Response.json(reading(incident))), control, '/controls')
    await screen.findByText('问题识别已中断')
    expect(document.body).toHaveTextContent('认证失败')
    const button = retryButton()
    expect(button).not.toBeNull()
    fireEvent.click(button!)
    fireEvent.click(button!)
    await control.send({})
    expect(badge()).toHaveTextContent('正在确认识别状态')
    await refreshes[0].send(reading({ coordinator_state: 'pending' }))
    expect(badge()).toHaveTextContent('等待问题识别')
    expect(retryButton()).toBeNull()
    const posts = vi.mocked(fetch).mock.calls.filter(([, init]) => init?.method === 'POST')
    expect(posts.map(([path, req]) => [path, JSON.parse(String(req?.body))]))
      .toEqual([['/live/v2/meetings/a/controls', { action: 'retry_coordinator' }]])
  })

  it.each([
    { ...sharedWait, coordinator_state: 'pending' },
    { ...races[0], research_paused: true },
    { ...races[1], permissions: { model: false } },
    { ...races[1], coordinator_state: 'running' },
  ])('does not bypass a live retry, backoff, pause or permission block: %o', async incident => {
    mount(Promise.resolve(Response.json(reading(incident))))
    await screen.findByRole('button', { name: '会议信息' })
    expect(retryButton()).toBeNull()
    expect(badge().querySelector('.live-dot')).toBeNull()
    expect(vi.mocked(fetch).mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it('clears a previous error only on recovery and keeps a single review task separate', async () => {
    const { refreshes } = mount(Promise.resolve(Response.json(reading(failed))))
    fireEvent.click(await screen.findByRole('button', { name: '会议信息' }))
    const recovered = {
      ...reading({}),
      detection_tasks: [{ id: 'one', state: 'needs_review', summary: '待检查的小段' }],
    }
    dirty()
    await waitFor(() => expect(refreshes).toHaveLength(1))
    await refreshes[0].send(recovered)
    expect(screen.getByText('有 1 条问题识别待核查')).toBeInTheDocument()
    expect(badge().querySelector('.live-dot')).not.toBeNull()
    expect(dialogStatus()).toHaveTextContent('正在识别问题')
    expect(document.body).not.toHaveTextContent('未收到完整结果')
    expect(retryButton()).toBeNull()
  })

  it('cannot taint a different meeting with a late failed retry or an old snapshot', async () => {
    const control = deferred()
    const { refreshes } = mount(Promise.resolve(Response.json(reading(failed))), control, '/controls')
    fireEvent.click(await screen.findByRole('button', { name: '重试问题识别' }))
    navigate('#meeting/b?view=files')
    await waitFor(() => expect(refreshes.length).toBeGreaterThan(0))
    await refreshes[0].send(reading({ id: beta.id, title: beta.title }))
    await control.send({ error: '私密内容' }, 500)
    expect(badge()).toHaveTextContent('正在识别问题')
    expect(document.body).not.toHaveTextContent('私密内容')
    expect(toast).not.toHaveBeenCalled()
  })
})

describe('HTML reading file authority', () => {
  const reading: TranscriptReading = { state: 'ready', filename: '02-转写阅读版-v2.html', version: 2, segment_count: 77 }
  const readingSnapshot = (transcript_reading: TranscriptReading) => {
    const meeting = { ...alpha, transcript_reading }
    return snapshot(meeting)
  }
  const previous = readingSnapshot(reading)
  const staleSnapshot = readingSnapshot({ ...reading, filename: '被退休的快照.html' })

  it.each([403, 404, 409])('drops Finder eligibility and retires the prior snapshot after GET %s', async status => {
    const postMessage = vi.fn()
    vi.stubGlobal('webkit', { messageHandlers: { workbench: { postMessage } } })
    vi.stubGlobal('__ZSJH_WORKBENCH_ACCESS__', 'synthetic-desktop')
    const read = deferred()
    const { refreshes, files } = mount(Promise.resolve(Response.json(previous)), read, '/transcript-reading')
    const open = await screen.findByRole('button', { name: '在 Finder 打开本场文件夹' })
    fireEvent.click(screen.getByText('阅读纪要'))
    await files[0].send({ content: '此前读取的内容' })
    dirty()
    await waitFor(() => expect(refreshes).toHaveLength(1))
    fireEvent.click(open)
    await read.send({ error: '新请求不能核验此稿' }, status)
    expect(screen.queryByRole('button', { name: '在 Finder 打开本场文件夹' })).toBeNull()
    expect(screen.queryByText('此前读取的内容')).toBeNull()
    await refreshes[0].send(staleSnapshot)
    expect(screen.queryByText('被退休的快照.html')).toBeNull()
    expect(postMessage.mock.calls.some(([message]) => message.action === 'openOutput')).toBe(false)
  })

  it('retires the desktop document after retry POST 401; a previously pending poll does not restore it', async () => {
    const postMessage = vi.fn()
    vi.stubGlobal('webkit', { messageHandlers: { workbench: { postMessage } } })
    vi.stubGlobal('__ZSJH_WORKBENCH_ACCESS__', 'synthetic-desktop')
    const write = deferred()
    const failed = readingSnapshot({ state: 'save_failed', failure: 'html' })
    const { refreshes } = mount(Promise.resolve(Response.json(failed)), write, '/transcript-reading/retry')
    const retry = await screen.findByRole('button', { name: '重试保存阅读版' })
    dirty()
    await waitFor(() => expect(refreshes).toHaveLength(1))
    fireEvent.click(retry)
    await write.send({}, 401)
    expect(screen.queryByRole('button', { name: '重试保存阅读版' })).toBeNull()
    await refreshes[0].send(staleSnapshot)
    expect(screen.queryByText('被退休的快照.html')).toBeNull()
    expect(postMessage.mock.calls.filter(([message]) => message.action === 'workbenchConnectionFailed')).toHaveLength(1)
  })

  it('opens only the verified current meeting folder for a fresh matching name', async () => {
    const postMessage = vi.fn()
    vi.stubGlobal('webkit', { messageHandlers: { workbench: { postMessage } } })
    vi.stubGlobal('__ZSJH_WORKBENCH_ACCESS__', 'synthetic-desktop')
    const read = deferred()
    mount(Promise.resolve(Response.json(previous)), read, '/transcript-reading')
    fireEvent.click(await screen.findByRole('button', { name: '在 Finder 打开本场文件夹' }))
    expect(postMessage.mock.calls.some(([message]) => message.action === 'openOutput')).toBe(false)
    await read.send(reading)
    expect(postMessage.mock.calls.filter(([message]) => message.action === 'openOutput')).toEqual([
      [{ action: 'openOutput', meetingId: 'a' }],
    ])
  })

  it.each([{ state: 'pending' }, { state: 'ready', filename: '02-转写阅读版-v3.html', version: 3, segment_count: 77 }] as const)(
    'retires an older successful verification when a current poll says $state', async revised => {
      const postMessage = vi.fn()
      vi.stubGlobal('webkit', { messageHandlers: { workbench: { postMessage } } })
      vi.stubGlobal('__ZSJH_WORKBENCH_ACCESS__', 'synthetic-desktop')
      const read = deferred()
      const { refreshes } = mount(Promise.resolve(Response.json(previous)), read, '/transcript-reading')
      fireEvent.click(await screen.findByRole('button', { name: '在 Finder 打开本场文件夹' }))
      dirty()
      await waitFor(() => expect(refreshes).toHaveLength(1))
      await refreshes[0].send(readingSnapshot(revised))
      await read.send(reading)
      expect(postMessage.mock.calls.some(([message]) => message.action === 'openOutput')).toBe(false)
    },
  )

  it('never opens Finder from a successful response started before leaving and returning to the same meeting', async () => {
    const postMessage = vi.fn()
    vi.stubGlobal('webkit', { messageHandlers: { workbench: { postMessage } } })
    vi.stubGlobal('__ZSJH_WORKBENCH_ACCESS__', 'synthetic-desktop')
    const read = deferred()
    const { refreshes } = mount(Promise.resolve(Response.json(previous)), read, '/transcript-reading')
    fireEvent.click(await screen.findByRole('button', { name: '在 Finder 打开本场文件夹' }))
    navigate('#meetings')
    navigate('#meeting/a?view=files')
    await waitFor(() => expect(refreshes.length).toBeGreaterThan(0))
    await refreshes[refreshes.length-1].send(previous)
    await read.send(reading)
    expect(postMessage.mock.calls.some(([message]) => message.action === 'openOutput')).toBe(false)
  })
})
