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
  const response = new Promise<Response>((done) => { resolve = done })
  return {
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

function mount(firstSnapshot = Promise.resolve(Response.json(snapshot()))) {
  window.history.replaceState(null, '', '#meeting/a?view=files')
  window.sessionStorage.setItem('wb_access', 'synthetic')
  const files: ReturnType<typeof deferred>[] = []
  const refreshes: ReturnType<typeof deferred>[] = []
  let first = true
  vi.stubGlobal('fetch', vi.fn((path: string) => {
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
