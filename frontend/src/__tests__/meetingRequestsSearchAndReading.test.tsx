import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from 'vitest'
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { toast } from '../components/liquid-glass/glass-toast'
import type { TranscriptReading } from '../lib/types'
import {
  alpha,
  beta,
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

describe('top bar search boundaries', () => {
  const hitPage = {
    segments: [{ segment_id: 's', text: '合成补记终稿', source: 'manual' }],
    segment_total: 1, questions: [], question_total: 0,
  }
  const libraryInput = () => screen.getByLabelText('搜索会议或资料')
  const meetingInput = () => screen.getByLabelText('搜索本场转写或查证问题')
  const main = () => within(screen.getByRole('main'))
  const searchRequests = () => vi.mocked(fetch).mock.calls
    .map(([path]) => String(path))
    .filter(path => path.includes('/search?'))

  async function openFiles() {
    const pending = deferred()
    const { refreshes } = mount(Promise.resolve(Response.json(snapshot())), pending,
      '&segment_offset=0&question_offset=0')
    await screen.findByText('阅读纪要')
    return { pending, refreshes }
  }

  async function typeSearch(input: HTMLElement, value: string) {
    await act(async () => { fireEvent.input(input, { target: { value } }) })
  }

  async function searchInMeeting() {
    await typeSearch(meetingInput(), '合成补记终稿')
    act(() => vi.advanceTimersByTime(200))
    expect(searchRequests()).toEqual([
      expect.stringContaining('/meetings/a/search?q=' + encodeURIComponent('合成补记终稿')),
    ])
  }

  it('restores independent meeting-title and materials filters', async () => {
    await openFiles()
    fireEvent.click(screen.getByLabelText('返回全部会议'))
    await typeSearch(libraryInput(), '甲')
    expect(main().queryByText(beta.title)).toBeNull()
    fireEvent.click(screen.getByTitle('全部资料'))
    await screen.findByRole('heading', { name: '全部资料' })
    expect(libraryInput()).toHaveValue('')
    await typeSearch(libraryInput(), '合成资料')
    fireEvent.click(screen.getByTitle('全部会议'))
    expect(libraryInput()).toHaveValue('甲')
    expect(main().getByText(alpha.title)).toBeVisible()
    expect(main().queryByText(beta.title)).toBeNull()
    fireEvent.click(screen.getByTitle('全部资料'))
    expect(libraryInput()).toHaveValue('合成资料')
  })

  it('does not search a transcript for the title filter and restores that filter on top bar return', async () => {
    const { refreshes } = await openFiles()
    fireEvent.click(screen.getByLabelText('返回全部会议'))
    await typeSearch(libraryInput(), '甲')
    fireEvent.click(main().getByText(alpha.title))
    await waitFor(() => expect(refreshes).toHaveLength(1))
    await refreshes[0].send(snapshot())
    act(() => vi.advanceTimersByTime(200))
    expect(searchRequests()).toHaveLength(0)
    expect(meetingInput()).toHaveValue('')
    await searchInMeeting()
    fireEvent.click(screen.getByLabelText('返回全部会议'))
    expect(libraryInput()).toHaveValue('甲')
    expect(main().getByText(alpha.title)).toBeVisible()
    expect(main().queryByText(beta.title)).toBeNull()
  })

  it('returns from a transcript via the sidebar without hiding meetings or reviving a late result', async () => {
    const { pending } = await openFiles()
    await searchInMeeting()
    fireEvent.click(screen.getByTitle('全部会议'))
    await pending.send(hitPage)
    expect(libraryInput()).toHaveValue('')
    expect(main().getByText(alpha.title)).toBeVisible()
    expect(main().getByText(beta.title)).toBeVisible()
    expect(screen.queryByText('合成补记终稿')).toBeNull()
  })

  it('keeps a query within a meeting but never replays it in another meeting or on history back', async () => {
    const { refreshes } = await openFiles()
    await searchInMeeting()
    navigate('#meeting/a?view=transcript')
    expect(meetingInput()).toHaveValue('合成补记终稿')
    navigate('#meeting/b?view=files')
    await waitFor(() => expect(refreshes).toHaveLength(1))
    await refreshes[0].send(snapshot(beta))
    act(() => vi.advanceTimersByTime(200))
    expect(searchRequests()).toHaveLength(1)
    expect(meetingInput()).toHaveValue('')
    window.history.replaceState(null, '', '#meeting/a?view=files')
    fireEvent(window, new PopStateEvent('popstate'))
    await waitFor(() => expect(refreshes).toHaveLength(2))
    await refreshes[1].send(snapshot())
    act(() => vi.advanceTimersByTime(200))
    expect(meetingInput()).toHaveValue('')
    expect(searchRequests()).toHaveLength(1)
  })

  it('finishes an in-flight search after switching tabs in the same meeting', async () => {
    const { pending } = await openFiles()
    await searchInMeeting()
    expect(screen.getByText('正在检索本场会议…')).toBeVisible()
    const transcript = within(screen.getByLabelText('会议内容')).getByRole('radio', { name: '实时转写 0' })
    fireEvent.mouseDown(transcript)
    fireEvent.click(transcript)
    expect(transcript).toHaveAttribute('aria-checked', 'true')
    await pending.send(hitPage)
    fireEvent.focus(meetingInput())
    expect(screen.queryByText('正在检索本场会议…')).toBeNull()
    expect(screen.getByText('合成补记终稿')).toBeVisible()
    expect(searchRequests()).toHaveLength(1)
  })

  it('does not replay the first page over an append when Enter beats the debounce', async () => {
    mount()
    await screen.findByText('阅读纪要')
    const append = deferred()
    const fetcher = vi.mocked(fetch)
    const original = fetcher.getMockImplementation()!
    fetcher.mockImplementation((path, opts) => {
      if (!String(path).includes('/search?')) return original(path, opts)
      if (String(path).includes('&segment_offset=1&')) return append.response
      return Promise.resolve(Response.json({ ...hitPage, segment_total: 2, more_segments: true }))
    })
    await typeSearch(meetingInput(), '合成补记')
    await act(async () => { fireEvent.keyDown(meetingInput(), { key: 'Enter' }) })
    fireEvent.click(screen.getByText('加载更多'))
    act(() => vi.advanceTimersByTime(200))
    await append.send({
      segments: [{ segment_id: 's2', text: '合成补记续页', source: 'manual' }],
      segment_total: 2, questions: [], question_total: 0,
    })
    expect(searchRequests().map(path => new URL(path, window.location.href).searchParams.get('segment_offset')))
      .toEqual(['0', '1'])
    expect(screen.getByText('合成补记终稿')).toBeVisible()
    expect(screen.getByText('合成补记续页')).toBeVisible()
  })

  it('cancels a pending search when two hash changes leave and return before the next render', async () => {
    await openFiles()
    await typeSearch(meetingInput(), '合成补记终稿')
    act(() => {
      navigate('#meeting/b?view=files')
      navigate('#meeting/a?view=files')
    })
    act(() => vi.advanceTimersByTime(200))
    expect(searchRequests()).toHaveLength(0)
    expect(meetingInput()).toHaveValue('')
  })

  it('ignores an old search denial after a batched round-trip through the library', async () => {
    const { pending } = await openFiles()
    await searchInMeeting()
    act(() => {
      navigate('#meetings')
      navigate('#meeting/a?view=files')
    })
    await pending.send({}, 401)
    expect(screen.queryByLabelText('工作区访问码')).toBeNull()
    expect(meetingInput()).toHaveValue('')
    expect(screen.getByText('阅读纪要')).toBeVisible()
  })

  it('does not replay a query from a previous login in the same meeting', async () => {
    const { refreshes } = await openFiles()
    await searchInMeeting()
    fireEvent.keyDown(meetingInput(), { key: 'Enter' })
    const questions = within(screen.getByLabelText('结果类型')).getByRole('radio', { name: '查证问题 0' })
    fireEvent.click(questions)
    expect(questions).toHaveAttribute('aria-checked', 'true')
    const beforeLogout = searchRequests()
    dirty()
    await waitFor(() => expect(refreshes).toHaveLength(1))
    await refreshes[0].send({}, 401)
    fireEvent.change(await screen.findByLabelText('工作区访问码'), { target: { value: 'second-synthetic' } })
    fireEvent.click(screen.getByText('进入工作区'))
    await waitFor(() => expect(refreshes).toHaveLength(2))
    await refreshes[1].send(snapshot())
    act(() => vi.advanceTimersByTime(200))
    expect(searchRequests()).toEqual(beforeLogout)
    expect(meetingInput()).toHaveValue('')
    expect(screen.queryByText('本场搜索')).toBeNull()
    expect(screen.getByText('阅读纪要')).toBeVisible()
    await typeSearch(meetingInput(), '新检索词')
    fireEvent.keyDown(meetingInput(), { key: 'Enter' })
    expect(within(screen.getByLabelText('结果类型')).getByRole('radio', { name: '全部 0' }))
      .toHaveAttribute('aria-checked', 'true')
  })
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
  expect(document.body).not.toHaveTextContent('原始内部细节')
  if (status === 404) {
    expect(panel).toBeNull()
  } else {
    expect(panel).not.toHaveTextContent('原始内部细节')
    expect(panel).toHaveTextContent(confirmed ? '未提交' : '未确认')
  }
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
