import { afterEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { LocalMeetingMaterials } from '../components/meeting/LocalMeetingMaterials'
import { createApiClient } from '../lib/api'

const doc = { doc_id: 'm1', file_name: 'FILE442.md', chunk_count: 1 }
const hit = { ...doc, chunk_id: 'c1', text: '项目 BODY418', locator_label: '第 1 行' }
const api = createApiClient({ getToken: () => 'fixture', getAuthGeneration: () => 1 })
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it('uses the separate no-redirect local form, search and locator, never Ask', async () => {
  let attached = false
  const fetch = vi.fn(async (path: string, options: RequestInit) => {
    expect(path).toMatch(/^\/live\/v2\/meetings\/a\/references/)
    expect(options.redirect).toBe('error')
    expect(options.cache).toBe('no-store')
    if (path.endsWith('/search')) {
      expect(options.body).toBe('{"query":"项目"}')
      return Response.json({ hits: [hit], more: false, references: [doc] })
    }
    if (path.endsWith('/chunks/c1')) return Response.json({ chunks: [hit] })
    if (options.method === 'POST') {
      expect(options.body).toBeInstanceOf(FormData)
      expect(options.headers).not.toHaveProperty('Content-Type')
      attached = true
      return Response.json(doc)
    }
    return Response.json({ references: attached ? [doc] : [] })
  })
  vi.stubGlobal('fetch', fetch)
  render(<LocalMeetingMaterials api={api} meetingId="a" />)
  await waitFor(() => expect(screen.getByText('添加资料')).toBeEnabled())
  fireEvent.change(screen.getByLabelText('选择本机资料'), {
    target: { files: [new File([hit.text], doc.file_name)] },
  })
  fireEvent.change(await screen.findByRole('searchbox'), { target: { value: '项目' } })
  fireEvent.click(screen.getByText('查找'))
  fireEvent.click(await screen.findByText(/查看原文/))
  expect(await screen.findByText('返回结果')).toBeInTheDocument()
  expect(screen.getByText('项目').tagName).toBe('MARK')
  expect(fetch).toHaveBeenCalledTimes(5)
})

it('ignores a late reply even if transport ignores abort after removal', async () => {
  let late!: (value: Response) => void
  let deleted = false
  vi.stubGlobal('fetch', vi.fn((path: string, options: RequestInit) => {
    if (path.endsWith('/search')) return new Promise<Response>(resolve => { late = resolve })
    if (options.method === 'DELETE') {
      deleted = true
      return Promise.resolve(Response.json({ deleted: true }))
    }
    return Promise.resolve(Response.json({ references: deleted ? [] : [doc] }))
  }))
  render(<LocalMeetingMaterials api={api} meetingId="a" />)
  fireEvent.change(await screen.findByRole('searchbox'), { target: { value: '项目' } })
  fireEvent.click(screen.getByText('查找'))
  fireEvent.click(screen.getByText('移除'))
  fireEvent.click(screen.getByText('确认移除'))
  await screen.findByText('本场尚无可检索的资料。')
  await act(async () => late(Response.json({ hits: [hit], more: false, references: [doc] })))
  expect(screen.queryByText(/BODY418|FILE442/)).toBeNull()
})

it('invalidates a displayed excerpt immediately on a same-origin meeting notice, without broadcasting content', async () => {
  let receive!: () => void
  const post = vi.fn()
  let removed = false
  vi.stubGlobal('BroadcastChannel', class {
    set onmessage(callback: () => void) { receive = callback }
    postMessage = post
    close() {}
  })
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path.endsWith('/search')) return Response.json({ hits: [hit], more: false, references: [doc] })
    if (path.endsWith('/chunks/c1')) return Response.json({ chunks: [hit] })
    return Response.json({ references: removed ? [] : [doc] })
  }))
  render(<LocalMeetingMaterials api={api} meetingId="a" />)
  fireEvent.change(await screen.findByRole('searchbox'), { target: { value: '项目' } })
  fireEvent.click(screen.getByText('查找'))
  fireEvent.click(await screen.findByText(/查看原文/))
  expect(await screen.findByText('返回结果')).toBeInTheDocument()
  removed = true
  await act(async () => receive())
  expect(screen.queryByText('返回结果')).toBeNull()
  expect(screen.queryByText(/BODY418|FILE442/)).toBeNull()
  expect(post).not.toHaveBeenCalled()
})

it('refreshes metadata on focus without BroadcastChannel and explains limited text coverage', async () => {
  vi.stubGlobal('BroadcastChannel', undefined)
  const pdf = { ...doc, file_name: 'plan.pdf', extraction_note: '第 2 页未提取到文字' }
  let removed = false
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path.endsWith('/search')) return Response.json({ hits: [], more: false, references: [pdf] })
    return Response.json({ references: removed ? [] : [pdf] })
  }))
  render(<LocalMeetingMaterials api={api} meetingId="a" />)
  expect(await screen.findByText('第 2 页未提取到文字')).toBeInTheDocument()
  fireEvent.change(screen.getByRole('searchbox'), { target: { value: '查找不到' } })
  fireEvent.click(screen.getByText('查找'))
  expect(await screen.findByText(/仅查找已提取的文字/)).toBeInTheDocument()
  removed = true
  await act(async () => { window.dispatchEvent(new Event('focus')) })
  expect(screen.queryByText(/第 2 页|plan.pdf|仅查找已提取/)).toBeNull()
})

it('reloads all references after picker focus races, reports refusal separately and keeps markup inert', async () => {
  const html = { doc_id: 'h1', file_name: 'plan.htm', chunk_count: 2, extraction_note: '提取 2 段静态正文' }
  const htmlHit = { ...html, chunk_id: 'c2', locator_label: '正文 · 第 2 段', text: '项目<img src="fake">内容' }
  let reads = 0
  let stale!: (value: Response) => void
  const docs = [doc]
  const fetch = vi.fn(async (path: string, options: RequestInit) => {
    if (path.endsWith('/search')) return Response.json({ hits: [htmlHit], more: false, references: docs })
    if (path.endsWith('/chunks/c2')) return Response.json({ chunks: [htmlHit] })
    if (options.method === 'POST') {
      if (docs.length > 1) return Response.json({ error: '未提取到静态 HTML 正文' }, { status: 422 })
      docs.push(html)
      return Response.json(html)
    }
    if (++reads === 2) return new Promise<Response>(resolve => { stale = resolve })
    return Response.json({ references: docs })
  })
  vi.stubGlobal('fetch', fetch)
  const { container, rerender } = render(<LocalMeetingMaterials key="a" api={api} meetingId="a" />)
  const picker = screen.getByLabelText('选择本机资料')
  expect(picker.getAttribute('accept')).toContain('.html,.htm')
  await screen.findByText(doc.file_name)
  fireEvent.focus(window)
  fireEvent.change(picker, { target: { files: [new File(['<p>正文</p>'], html.file_name)] } })
  await screen.findByText(/本场可检索 2 份/)
  expect(screen.getByText(/本次加入 1 份/)).toBeInTheDocument()
  await act(async () => stale(Response.json({ references: [doc] })))
  expect(screen.getByText(html.file_name)).toBeInTheDocument()
  fireEvent.change(picker, { target: { files: [new File(['<script></script>'], 'empty.html')] } })
  await screen.findByText(/本次加入 0 份，未加入 1 份：未提取到静态/)
  await screen.findByText(/本场可检索 2 份/)
  fireEvent.change(screen.getByRole('searchbox'), { target: { value: '项目' } })
  fireEvent.click(screen.getByText('查找'))
  fireEvent.click(await screen.findByText(/查看原文/))
  await screen.findByText('返回结果')
  expect(container.textContent).toContain(htmlHit.text)
  expect(container.querySelector('img, script, iframe, a')).toBeNull()
  fireEvent.change(picker, { target: { files: [new File(['other'], 'other.csv')] } })
  fireEvent.focus(window)
  await screen.findByText(/未加入 1 份：不支持/)
  await screen.findByText(/本场可检索 2 份/)
  fireEvent.change(picker, { target: { files: [new File([new Uint8Array(2 * 1024 * 1024 + 1)], 'huge.html')] } })
  fireEvent.focus(window)
  await screen.findByText(/未加入 1 份：静态 HTML 不能超过 2 MB/)
  await screen.findByText(/本场可检索 2 份/)
  expect(fetch.mock.calls.filter(([, options]) => options.body instanceof FormData)).toHaveLength(2)
  docs.length = 0
  rerender(<LocalMeetingMaterials key="b" api={api} meetingId="b" />)
  await screen.findByText('本场尚无可检索的资料。')
  expect(screen.queryByText(/未加入|提取 2 段|plan.htm/)).toBeNull()
})

it('marks failed reads and changed search scope as unknown, never as zero results', async () => {
  let reads = 0
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path.endsWith('/search')) return Response.json({ error: '资料范围已变' }, { status: 409 })
    if (++reads === 1) throw new Error('offline')
    return Response.json({ references: [doc] })
  }))
  render(<LocalMeetingMaterials api={api} meetingId="a" />)
  fireEvent.click(await screen.findByText('刷新本场资料'))
  fireEvent.change(await screen.findByRole('searchbox'), { target: { value: '项目' } })
  fireEvent.click(screen.getByText('查找'))
  await screen.findByText(/资料范围已变/)
  expect(screen.queryByText(/未命中|本场可检索|FILE442/)).toBeNull()
  fireEvent.click(screen.getByText('刷新本场资料'))
  await screen.findByText(doc.file_name)
})
