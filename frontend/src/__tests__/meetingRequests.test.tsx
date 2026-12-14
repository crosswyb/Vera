import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { toast } from '../components/liquid-glass/glass-toast'
import { App } from '../App'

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
  vi.unstubAllGlobals()
  vi.clearAllMocks()
  window.sessionStorage.removeItem('wb_access')
  window.history.replaceState(null, '', '#meetings')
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

it.each([200, 409, 503, 0])('holds retry pending across a pre-action poll, even on action status %s', async status => {
  const previous = { id: 'test-card', title: '合成题', state: 'completed', meeting_id: 'a',
    version: 2, generation: 3, result: { answer: '合成正文', brief: { short_answer: '旧轮结论' }, evidence_status: 'supported' } }
  const original = { ...snapshot(), questions: [previous] }
  const action = deferred()
  const { refreshes } = mount(Promise.resolve(Response.json(original)), action)
  await screen.findByText('阅读纪要')
  navigate('#meeting/a?view=questions&question=test-card')
  await screen.findByText('修改与操作')
  expect(screen.getAllByText('旧轮结论').length).toBeGreaterThan(0)
  dirty()
  await waitFor(() => expect(refreshes).toHaveLength(1))
  fireEvent.click(screen.getByText('修改与操作'))
  fireEvent.click(screen.getByText('重新查证'))
  expect(screen.queryByText(/旧轮结论|有来源支持/)).toBeNull()
  if (status === 0) await action.disconnect()
  else await action.send({ ...previous, generation: 6, version: 3, state: 'queued' }, status)
  await refreshes[0].send(original)
  await waitFor(() => expect(refreshes).toHaveLength(2))
  expect(screen.queryByText(/旧轮结论|有来源支持/)).toBeNull()
  await refreshes[1].send(original)
  if (status === 409) expect(screen.getAllByText('旧轮结论').length).toBeGreaterThan(0)
  else {
    expect(screen.queryByText(/旧轮结论|有来源支持/)).toBeNull()
    if (status === 200) {
      for (const fields of [{ version: 3, generation: 4 }, { version: 2, generation: 6 }]) {
        const next = refreshes.length
        dirty()
        await waitFor(() => expect(refreshes).toHaveLength(next + 1))
        await refreshes[next].send({ ...original, questions: [{ ...previous, ...fields }] })
        expect(screen.queryByText(/旧轮结论|有来源支持/)).toBeNull()
      }
    }
    const next = refreshes.length
    dirty()
    await waitFor(() => expect(refreshes).toHaveLength(next + 1))
    await refreshes[next].send({ ...original, questions: [{
      ...previous, version: 3, generation: 6, state: 'outcome_unknown', error: '连接提前结束',
    }] })
    expect(screen.getByText('连接提前结束')).toBeInTheDocument()
    expect(screen.queryByText(/旧轮结论|有来源支持|依据已变化/)).toBeNull()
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
  await edit.send({}, 409)
  await waitFor(() => expect(refreshes).toHaveLength(1))
  await refreshes[0].send(first)
  expect(toast).toHaveBeenCalledWith(expect.stringContaining('未提交修改'))
  expect(screen.getByText('合成答复')).toBeInTheDocument()
})
