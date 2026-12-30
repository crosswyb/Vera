import { questionPresentation } from '../components/meeting/questionPresentation'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { createApiClient } from '../lib/api'
import { DossierPane } from '../components/meeting/DossierPane'
import { EvidenceNavigator, type EvidenceContext } from '../components/meeting/EvidenceNavigator'
import type { QuestionRecord } from '../lib/types'

const q: QuestionRecord = {
  id: 'q1', meeting_id: 'm1', version: 3, generation: 5, state: 'completed', title: '开放多少？',
  source_refs: [{ segment_id: 'b', revision: 1 }], anchor_ref: { segment_id: 'b', revision: 1 },
  result: { answer: '见合成记录', sources: [], meeting_evidence: [
    { segment_id: 'a', revision: 2, quote: '64 个' },
    { segment_id: 'b', revision: 1, quote: '两场' },
  ] },
  progress: { sources: [{ title: '不应显示的候选' }] },
}
function context(): EvidenceContext {
  return {
    api: createApiClient({ getToken: () => 'fixture', getAuthGeneration: () => 1 }),
    meetingId: 'm1', available: true, authGeneration: 1, current: () => true,
    page: { revision_epoch: 4 }, revealTranscript: vi.fn(),
    segments: [
      { meeting_id: 'm1', type: 'transcript.final', segment_id: 'a', revision: 2, text: '开放 64 个名额。', source: 'system' },
      { meeting_id: 'm1', type: 'transcript.final', segment_id: 'b', revision: 1, text: '一共两场。', source: 'system' },
    ],
  }
}
function tree(ctx: EvidenceContext, question = q) {
  return <>
    <div id="transcript-list"><div data-segment-id="a" data-revision="2" tabIndex={-1}>可见段</div></div>
    <div id="dossier-reader">
      <h2 id="dossier-heading" tabIndex={-1}>{question.title}</h2>
      <EvidenceNavigator context={ctx} question={question} initialGroup="meeting_evidence" />
    </div>
  </>
}
function response(options: RequestInit, override = {}) {
  const body = JSON.parse(String(options.body))
  return Response.json({
    ...body, question_id: 'q1', meeting_id: 'm1',
    quote: body.kind === 'source_refs' ? null : '64 个',
    text: body.segment_id === 'a' ? '开放 64 个名额。' : '一共两场。', ...override,
  })
}
beforeEach(() => {
  HTMLDialogElement.prototype.showModal = function () { this.open = true }
  HTMLDialogElement.prototype.close = function () { this.open = false }
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it('distinguishes 2/0/1, rechecks on navigation, then restores both scroll positions and the triggering control', async () => {
  const ctx = context()
  const fetch = vi.fn(async (url, options) => {
    expect(url).toBe('/live/v2/meetings/m1/questions/q1/evidence')
    expect(options).toMatchObject({ method: 'POST', cache: 'no-store', redirect: 'error' })
    return response(options)
  })
  vi.stubGlobal('fetch', fetch)
  render(tree(ctx))
  expect(screen.getByText('本场证据')).toHaveTextContent('本场证据 2')
  expect(screen.getByText('外部来源')).toHaveTextContent('外部来源 0')
  expect(screen.getByText('提问出处')).toHaveTextContent('提问出处 1')
  const trigger = screen.getAllByRole('button', { name: /查看原话/ })[0]
  const stream = document.getElementById('transcript-list')!
  const reader = document.getElementById('dossier-reader')!
  stream.scrollTop = 123
  reader.scrollTop = 35
  fireEvent.click(trigger)
  expect((await screen.findByText('64 个')).tagName).toBe('MARK')
  fireEvent.keyDown(window, { key: 'Escape', isComposing: true })
  expect(screen.getByText('64 个')).toBeInTheDocument()
  fireEvent.click(screen.getByText('定位到转写'))
  await screen.findByText('返回查证问题')
  expect(ctx.revealTranscript).toHaveBeenCalledOnce()
  expect(fetch).toHaveBeenCalledTimes(2)
  expect(screen.getByText('可见段')).toHaveFocus()
  stream.scrollTop = 0
  reader.scrollTop = 55
  fireEvent.keyDown(window, { key: 'Escape' })
  expect(trigger).toHaveFocus()
  expect(stream.scrollTop).toBe(123)
  expect(reader.scrollTop).toBe(35)
  expect(screen.getByText('可见段')).not.toHaveAttribute('data-evidence-focus')
})

it('restores an offscreen virtual citation after returning from its transcript', async () => {
  const ctx = context()
  const refs = Array.from({ length: 180 }, () => q.result!.meeting_evidence![0])
  const question = { ...q, result: { ...q.result, meeting_evidence: refs } }
  const fetch = vi.fn(async (_url, options) => response(options))
  vi.stubGlobal('fetch', fetch)
  render(tree(ctx, question))
  const reader = document.getElementById('dossier-reader')!
  fireEvent.scroll(reader, { target: { scrollTop: 92 * 110 } })
  const trigger = screen.getByText('111 · 本场证据').closest('button')!
  fireEvent.click(trigger)
  fireEvent.click(await screen.findByText('定位到转写'))
  await screen.findByText('返回查证问题')
  expect(fetch.mock.calls.map(([, opts]) => JSON.parse(opts.body).index)).toEqual([110, 110])
  fireEvent.scroll(reader, { target: { scrollTop: 0 } })
  expect(trigger).not.toBeInTheDocument()
  fireEvent.click(screen.getByText('返回查证问题'))
  await waitFor(() => expect(reader.scrollTop).toBe(92 * 110))
  expect(screen.getByText('111 · 本场证据').closest('button')).toHaveFocus()
})

function dossier(ctx: EvidenceContext, question: QuestionRecord) {
  return <DossierPane question={question} document={null} detailTab="sources" evidenceContext={ctx}
    showBackButton effectiveTheme="light" serverOffsetMs={0} onBack={vi.fn()} onDetailTabChange={vi.fn()}
    onQuestionAction={vi.fn()} onEditQuestion={vi.fn()} onSetPublicQuery={vi.fn()} onMemoryEntryAction={vi.fn()} />
}

it('keeps the chosen source tab across live transcript changes but resets it for a new question or attempt', () => {
  const ctx = context()
  const question: QuestionRecord = { ...q, state: 'insufficient', result: {
    answer: '尚未核实', sources: [{ title: '合成来源', url: 'https://example.com' }],
  } }
  const { rerender } = render(dossier(ctx, question))
  fireEvent.click(screen.getByText('外部来源'))
  expect(screen.getByText('合成来源')).toBeInTheDocument()
  rerender(dossier({ ...ctx, page: { revision_epoch: 5, retracted_ids: ['other'] } }, { ...question }))
  expect(screen.getByText('外部来源')).toHaveAttribute('aria-pressed', 'true')
  expect(screen.getByText('合成来源')).toBeInTheDocument()
  rerender(dossier({ ...ctx, available: false }, question))
  expect(screen.queryByText('合成来源')).toBeNull()
  rerender(dossier(ctx, question))
  expect(screen.getByText('合成来源')).toBeInTheDocument()
  fireEvent.click(screen.getByText('提问出处'))
  rerender(dossier({ ...ctx, page: { revision_epoch: 6 } }, question))
  expect(screen.getByText('提问出处')).toHaveAttribute('aria-pressed', 'true')
  rerender(dossier(ctx, { ...question, generation: 6 }))
  expect(screen.getByText('本场证据')).toHaveAttribute('aria-pressed', 'true')
  fireEvent.click(screen.getByText('外部来源'))
  rerender(dossier(ctx, { ...question, generation: 6, id: 'q2' }))
  expect(screen.getByText('本场证据')).toHaveAttribute('aria-pressed', 'true')
})

it('aborts an old preview without leaving question provenance on a live revision', async () => {
  const ctx = context()
  let deliver!: () => void
  let signal!: AbortSignal
  vi.stubGlobal('fetch', vi.fn((_, options) => new Promise(resolve => {
    signal = options.signal
    deliver = () => resolve(response(options))
  })))
  const { rerender } = render(dossier(ctx, q))
  fireEvent.click(screen.getByText('提问出处'))
  fireEvent.click(screen.getByText('查看原话'))
  rerender(dossier({ ...ctx, page: { revision_epoch: 5 } }, q))
  expect(signal.aborted).toBe(true)
  await act(async () => deliver())
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(screen.getByText('提问出处')).toHaveAttribute('aria-pressed', 'true')
})

it('shows the cited text only for its own read source, without declaring an official original', () => {
  render(tree(context(), { ...q, result: {
    answer: '见引用片段', evidence_status: 'supported',
    sources: [
      { id: 'used', read_status: 'read', title: '正文', url: 'https://example.com/used' },
      { id: 'other', read_status: 'read', title: '另一来源', url: 'https://example.com/other' },
      { id: 'unread', read_status: 'unread', title: '仅有标题', url: 'https://example.com/unread' },
      { id: 'unsafe', read_status: 'read', title: '无效链接', url: 'javascript:bad' },
    ],
    claims: [
      { text: '分步执行', source_id: 'used', quote: '通过步骤和条件组织任务。' },
      { text: '空白', source_id: 'other', quote: '  ' },
      { text: '未读取', source_id: 'unread', quote: '不可显示的引文' },
      { text: '无效地址', source_id: 'unsafe', quote: '不可信引文' },
    ],
  } }))
  fireEvent.click(screen.getByText('外部来源'))
  expect(screen.getByText('已引用正文片段')).toBeInTheDocument()
  expect(screen.getByText('通过步骤和条件组织任务。')).toBeInTheDocument()
  expect(screen.queryByText('不可显示的引文')).toBeNull()
  expect(screen.queryByText('不可信引文')).toBeNull()
  expect(screen.getAllByText(/原文未核实/)).toHaveLength(3)
  expect(screen.queryByText('已找到对应原文')).toBeNull()
})

it('keeps official-original verification bound to the exact source, address and read status', () => {
  const url = 'https://example.com/standard'
  const source = { id: 'official', read_status: 'read', title: '公开条文', url }
  const result = {
    answer: '见原文', sources: [source],
    claims: [{ text: '规范', source_id: source.id, quote: '标准正文。' }],
    original_evidence: { state: 'verified', source_id: source.id, url },
  }
  const ctx = context()
  const view = render(tree(ctx, { ...q, result }))
  fireEvent.click(screen.getByText('外部来源'))
  expect(screen.getByText('已找到对应原文')).toBeInTheDocument()
  view.rerender(tree(ctx, { ...q, result: { ...result, original_evidence: undefined,
    sources: [source, { ...source, url: url + '/ambiguous' }] } }))
  expect(screen.queryByText('已引用正文片段')).toBeNull()
  expect(screen.queryByText('标准正文。')).toBeNull()
  for (const change of [{ url: url + '/other' }, { id: 'other' }, { read_status: 'unread' }]) {
    view.rerender(tree(ctx, { ...q, result: { ...result, sources: [{ ...source, ...change }] } }))
    expect(screen.queryByText('已找到对应原文')).toBeNull()
    expect(screen.queryByText('已引用正文片段')).toBeNull()
    expect(screen.getByText(/原文未核实/)).toBeInTheDocument()
  }
})

it('separates unverified final sources, explicit second anchor and quote-free provenance', async () => {
  const ctx = context()
  vi.stubGlobal('fetch', vi.fn(async (_, options) => response(options)))
  render(tree(ctx, { ...q, result: { answer: '合成外部记录', meeting_evidence: [], sources: [{ title: '说明', url: 'javascript:bad' }] },
    source_refs: [{ segment_id: 'a', revision: 2 }, ...q.source_refs!] }))
  fireEvent.click(screen.getByText('外部来源'))
  expect(screen.getByText(/原文未核实/)).toBeInTheDocument()
  expect(screen.queryByRole('link')).toBeNull()
  expect(screen.queryByText(/不应显示的候选/)).toBeNull()
  fireEvent.click(screen.getByText('提问出处'))
  expect(screen.getByText('2 · 提问锚点')).toBeInTheDocument()
  fireEvent.click(screen.getByText('2 · 提问锚点'))
  await screen.findByText('一共两场。')
  expect(document.querySelector('mark')).toBeNull()
})

it('does not treat pending candidates, retained previous results or missing fields as current or zero', () => {
  const ctx = context()
  const { rerender } = render(tree(ctx, { ...q, state: 'queued', source_refs: undefined }))
  expect(screen.getAllByText('未知')).toHaveLength(3)
  expect(screen.queryByText('查看原话')).toBeNull()
  rerender(tree(ctx, { ...q, result: {}, source_refs: [] }))
  expect(screen.getAllByText('未知')).toHaveLength(2)
  expect(screen.getByText('提问出处')).toHaveTextContent('提问出处 0')
})

it('allows verified off-page preview only; it never pretends to jump', async () => {
  const ctx = { ...context(), segments: [] }
  vi.stubGlobal('fetch', vi.fn(async (_, options) => response(options)))
  render(tree(ctx))
  fireEvent.click(screen.getAllByText('只读预览')[0])
  await screen.findByText(/当前转写页未加载/)
  expect(screen.queryByText('定位到转写')).toBeNull()
  expect(ctx.revealTranscript).not.toHaveBeenCalled()
})

it('closes A before failed B and suppresses A even if fetch ignores abort', async () => {
  let deliver!: () => void
  vi.stubGlobal('fetch', vi.fn()
    .mockImplementationOnce((_, options) => new Promise(resolve => { deliver = () => resolve(response(options)) }))
    .mockResolvedValueOnce(Response.json({ error: 'sensitive' }, { status: 500 })))
  render(tree(context()))
  fireEvent.click(screen.getAllByText('查看原话')[0])
  fireEvent.click(screen.getByLabelText('关闭预览'))
  fireEvent.click(screen.getAllByText('查看原话')[1])
  await screen.findByText(/读取原话失败/)
  await act(async () => deliver())
  expect(screen.queryByText(/64 个|sensitive|定位到转写/)).toBeNull()
  expect(screen.getByText(/读取原话失败/)).toBeInTheDocument()
})

it.each([{ meeting_id: 'other' }, { question_id: 'other' }, { generation: 6 }, { version: 4 }, { revision: 1 },
  { text: '开放64个名额。' }, { quote: '  ' }, { transcript_epoch: 5 }, { kind: 'source_refs' }])(
  'rejects a mismatched read %j without exposing its quotation', async override => {
    vi.stubGlobal('fetch', vi.fn(async (_, options) => response(options, override)))
    render(tree(context()))
    fireEvent.click(screen.getAllByText('查看原话')[0])
    await screen.findByText(/无法确认当前版本/)
    expect(screen.queryByText(/64 个|定位到转写/)).toBeNull()
  })

it.each(['meeting', 'question', 'epoch', 'dispute', 'correction', 'withdrawal', 'session', 'anchor', 'generation'])(
  'retires visible text on %s and focuses a safe heading', async reason => {
    const ctx = context()
    const question = { ...q }
    vi.stubGlobal('fetch', vi.fn(async (_, options) => response(options)))
    const { rerender } = render(tree(ctx, question))
    fireEvent.click(screen.getAllByText('查看原话')[0])
    await screen.findByText('定位到转写')
    if (reason === 'meeting') ctx.meetingId = 'other'
    if (reason === 'question') question.id = 'other'
    if (reason === 'epoch') ctx.page = { revision_epoch: 5 }
    if (reason === 'dispute') ctx.segments[0].transcript_disputed = true
    if (reason === 'correction') ctx.segments[0].revision = 3
    if (reason === 'withdrawal') ctx.page = { revision_epoch: 4, retracted_ids: ['a'] }
    if (reason === 'session') ctx.authGeneration++
    if (reason === 'anchor') question.anchor_ref = null
    if (reason === 'generation') question.generation = 7
    rerender(tree(ctx, question))
    expect(screen.queryByText(/64 个|定位到转写/)).toBeNull()
    await waitFor(() => expect(screen.getByText(question.title)).toHaveFocus())
  })


it('accepts truly absent fields only on finished, unambiguous legacy records', () => {
  const ctx = context()
  const { result, progress, ...legacy } = q
  const flat = { ...legacy, answer: '旧式正文', short_answer: '旧式简答', meeting_evidence: result!.meeting_evidence }
  expect(questionPresentation(ctx, flat).shortAnswer).toBe('旧式简答')
  for (const record of [
    { ...flat, result: null }, { ...flat, result: undefined }, { ...flat, result: {} },
    { ...flat, generation: undefined }, { ...flat, progress: { generation: 6, version: 3 } },
    { ...flat, state: 'queued' }, { ...flat, meeting_id: 'm2' }, { ...flat, error: '连接中断' },
    { ...flat, basis_stale: true }, { ...flat, lease_id: 'new' }, { ...flat, stage: 'running' },
  ]) expect(questionPresentation(ctx, record).shortAnswer).toBeUndefined()
  expect(questionPresentation(ctx, { ...flat, result: { answer: '结构化答复' } }).answer?.answer).toBe('结构化答复')
})

it('only shows progress bound to the current running attempt; stale progress never authorizes an answer', () => {
  const current = { ...q, progress: { generation: 5, version: 3, started_at: 1, draft_text: '新草稿' } }
  const ctx = context()
  expect(questionPresentation(ctx, current).answer).toBeNull()
  expect(questionPresentation(ctx, { ...current, state: 'running' }).progress?.draft_text).toBe('新草稿')
  expect(questionPresentation(ctx, { ...current, generation: 6, state: 'running' }).progress).toBeUndefined()
  expect(questionPresentation(ctx, { ...current, state: 'cancelled' }).progress).toBeUndefined()
  expect(questionPresentation(ctx, { ...current, state: 'outcome_unknown' }).invalid).toBe(false)
})

it('rejects explicit provenance mismatches even if the question is marked completed', () => {
  for (const fields of [{ question_id: 'other' }, { question_version: 1 }, { meeting_id: 'other' },
    { generation: 4 }, { question_generation: 4 }, { state: 'failed' }, { basis_stale: true }]) {
    expect(questionPresentation(context(), { ...q, result: { ...q.result, ...fields } }).answer).toBeNull()
  }
})

it('keeps legitimate question provenance available without presenting failed answers as evidence', async () => {
  const ctx = context()
  vi.stubGlobal('fetch', vi.fn(async (_, options) => response(options)))
  render(tree(ctx, { ...q, state: 'outcome_unknown', error: '断开', result: {
    ...q.result, sources: [{ title: '旧来源', url: 'https://example.com/old' }],
  } }))
  expect(screen.queryByText('查看原话')).toBeNull()
  fireEvent.click(screen.getByText('外部来源'))
  expect(screen.queryByText('旧来源')).toBeNull()
  fireEvent.click(screen.getByText('提问出处'))
  fireEvent.click(screen.getByText('1 · 提问锚点'))
  expect(await screen.findByText('一共两场。')).toBeInTheDocument()
})

it('a fresh dossier read neither reuses nor populates the history view ETag cache', async () => {
  const api = context().api
  const route = '/live/v2/artifacts/synthetic-doc'
  const fetcher = vi.fn()
    .mockResolvedValueOnce(Response.json({ content: '历史' }, { headers: { ETag: '"old"' } }))
    .mockResolvedValueOnce(Response.json({ content: '新代' }, { headers: { ETag: '"new"' } }))
    .mockResolvedValueOnce(new Response(null, { status: 304 }))
    .mockResolvedValueOnce(new Response(null, { status: 304 }))
  vi.stubGlobal('fetch', fetcher)
  await api(route)
  expect(await api(route, { fresh: true })).toEqual({ content: '新代' })
  expect(fetcher.mock.calls[1][1].headers['If-None-Match']).toBeUndefined()
  expect(fetcher.mock.calls[1][1].cache).toBe('no-store')
  await expect(api(route, { fresh: true })).rejects.toMatchObject({ status: 304 })
  expect(await api(route)).toEqual({ content: '历史' })
})

it.each(['older-304', 'older-200', 'retired'])('binds each snapshot ETag to the payload it validated (%s)', async scenario => {
  const api = context().api
  const path = '/live/v2/meetings/' + scenario + '/snapshot'
  const result = (generation: number) => Response.json({ generation }, { headers: { ETag: '"' + generation + '"' } })
  let finish!: (response: Response) => void
  const fetcher = vi.fn()
    .mockResolvedValueOnce(result(1))
    .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce(scenario === 'retired' ? new Response(null, { status: 304 }) : result(3))
    .mockResolvedValueOnce(new Response(null, { status: 304 }))
  vi.stubGlobal('fetch', fetcher)
  await api(path)
  let active = true
  const older = api(path, { isCurrent: () => active })
  expect(fetcher.mock.calls[1][1].headers['If-None-Match']).toBe('"1"')
  if (scenario === 'retired') {
    active = false
    finish(result(2))
    await older
    expect(await api(path)).toEqual({ generation: 1 })
    return
  }
  expect(await api(path)).toEqual({ generation: 3 })
  finish(scenario === 'older-304' ? new Response(null, { status: 304 }) : result(2))
  expect(await older).toEqual({ generation: scenario === 'older-304' ? 1 : 2 })
  expect(await api(path)).toEqual({ generation: 3 })
  expect(fetcher.mock.calls[3][1].headers['If-None-Match']).toBe('"3"')
})

it.each([401, 403, 404, 500])('only retires the current local read on explicit access denial (%i)', async status => {
  const { api } = context()
  const denied = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({}, { status })))
  for (const active of [false, true]) {
    await expect(api('/live/v2/artifacts/synthetic', {
      fresh: true, isCurrent: () => active, onAccessDenied: denied,
    })).rejects.toMatchObject({ status })
    expect(denied).toHaveBeenCalledTimes(active && (status === 401 || status === 403) ? 1 : 0)
  }
})

it('only samples a fresh server clock and never sends an unpaired explicit ETag', async () => {
  const { api } = context()
  const path = '/live/v2/meetings/clock/snapshot'
  const fetcher = vi.fn()
    .mockResolvedValueOnce(Response.json({ server_time: 101 }, { headers: { ETag: '"a"' } }))
    .mockResolvedValueOnce(new Response(null, { status: 304 }))
    .mockResolvedValueOnce(Response.json({ server_time: 108 }, { headers: { ETag: '"b"' } }))
    .mockResolvedValueOnce(new Response(null, { status: 304 }))
    .mockResolvedValueOnce(new Response(null, { status: 304, headers: { ETag: '"not-b"' } }))
  vi.stubGlobal('fetch', fetcher)
  const onServerTime = vi.fn()
  await api(path, { etag: '"a"', onServerTime })
  expect(fetcher.mock.calls[0][1].headers['If-None-Match']).toBeUndefined()
  expect(await api(path, { etag: '"a"', onServerTime })).toEqual({ server_time: 101 })
  expect(fetcher.mock.calls[1][1].headers['If-None-Match']).toBe('"a"')
  expect(onServerTime.mock.calls).toEqual([[101]])
  await api(path, { etag: '"b"', onServerTime })
  expect(fetcher.mock.calls[2][1].headers['If-None-Match']).toBeUndefined()
  await expect(api(path, { etag: '"orphan"', onServerTime })).rejects.toMatchObject({ status: 304 })
  await expect(api(path, { onServerTime })).rejects.toMatchObject({ status: 304 })
  expect(onServerTime.mock.calls).toEqual([[101], [108]])
  expect(fetcher).toHaveBeenCalledTimes(5)
})

it('rejects late 200 and 304 reads after the authenticated generation retires', async () => {
  let generation = 1
  const api = createApiClient({ getToken: () => 'synthetic', getAuthGeneration: () => generation })
  const path = '/live/v2/meetings/auth-change/snapshot'
  const onServerTime = vi.fn()
  const fetcher = vi.fn()
    .mockResolvedValueOnce(Response.json({ server_time: 100 }, { headers: { ETag: '"a"' } }))
    .mockResolvedValueOnce(new Response(null, { status: 304 }))
    .mockResolvedValueOnce(Response.json({ server_time: 200 }))
  vi.stubGlobal('fetch', fetcher)
  await api(path, { onServerTime })
  const cached = api(path, { onServerTime })
  const fresh = api(path, { onServerTime })
  generation++
  await Promise.all([cached, fresh].map(p => expect(p).rejects.toMatchObject({ name: 'AbortError' })))
  expect(onServerTime.mock.calls).toEqual([[100]])
})
