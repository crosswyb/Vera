import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from 'vitest'
import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { toast } from '../components/liquid-glass/glass-toast'
import type { TranscriptReading } from '../lib/types'
import {
  alpha,
  deferred,
  dirty,
  mount,
  navigate,
  setupMeetingRequestTimers,
  snapshot,
  teardownMeetingRequestEnv,
} from './meetingRequestsFixture'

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

beforeEach(setupMeetingRequestTimers)
afterEach(teardownMeetingRequestEnv)

it('projects search hits through the current authorized meeting, including pending, changed and missing cards', async () => {
  const card = { id: 'test-card', title: '示例现题', state: 'completed', meeting_id: 'a',
    version: 2, generation: 3, result: { answer: '本轮文本' } }
  const first = { ...snapshot(), questions: [card] }
  const query = deferred()
  const { refreshes } = mount(Promise.resolve(Response.json(first)), query,
    '/search?q=' + encodeURIComponent('示例') + '&segment_offset=0&question_offset=0')
  await screen.findByText('阅读纪要')
  const input = screen.getByLabelText('搜索本场转写或查证问题')
  act(() => { fireEvent.input(input, { target: { value: '示例' } }); vi.advanceTimersByTime(200) })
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
  act(() => { fireEvent.input(input, { target: { value: '旧请求' } }); vi.advanceTimersByTime(200) })
  await waitFor(() => expect(hasRequested('旧请求')).toBe(true))
  act(() => { fireEvent.input(input, { target: { value: '新请求' } }); vi.advanceTimersByTime(200) })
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
  act(() => { fireEvent.input(input, { target: { value: '合成' } }); vi.advanceTimersByTime(200) })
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
  const calls = vi.mocked(fetch).mock.calls
  expect(calls.filter(([url]) => String(url).endsWith('/home'))).toHaveLength(1)
  expect(
    calls.every(([, init]) => (init?.headers as Record<string, string>)?.Authorization === 'Bearer rejected-desktop'),
  ).toBe(true)
  expect(screen.queryByText('示例甲')).toBeNull()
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
