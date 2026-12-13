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
  const fetch = vi.fn(async (path: string, options: RequestInit) => {
    expect(path).toMatch(/^\/live\/v2\/meetings\/a\/references/)
    expect(options.redirect).toBe('error')
    expect(options.cache).toBe('no-store')
    if (path.endsWith('/search')) {
      expect(options.body).toBe('{"query":"项目"}')
      return Response.json({ hits: [hit], more: false })
    }
    if (path.endsWith('/chunks/c1')) return Response.json({ chunks: [hit] })
    if (options.method === 'POST') {
      expect(options.body).toBeInstanceOf(FormData)
      expect(options.headers).not.toHaveProperty('Content-Type')
      return Response.json(doc)
    }
    return Response.json({ references: [] })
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
  expect(fetch).toHaveBeenCalledTimes(4)
})

it('ignores a late reply even if transport ignores abort after removal', async () => {
  let late!: (value: Response) => void
  vi.stubGlobal('fetch', vi.fn((path: string, options: RequestInit) => {
    if (path.endsWith('/search')) return new Promise<Response>(resolve => { late = resolve })
    if (options.method === 'DELETE') return Promise.resolve(Response.json({ deleted: true }))
    return Promise.resolve(Response.json({ references: [doc] }))
  }))
  render(<LocalMeetingMaterials api={api} meetingId="a" />)
  fireEvent.change(await screen.findByRole('searchbox'), { target: { value: '项目' } })
  fireEvent.click(screen.getByText('查找'))
  fireEvent.click(screen.getByText('移除'))
  fireEvent.click(screen.getByText('确认移除'))
  await waitFor(() => expect(screen.queryByRole('searchbox')).toBeNull())
  await act(async () => late(Response.json({ hits: [hit], more: false })))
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
    if (path.endsWith('/search')) return Response.json({ hits: [hit], more: false })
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
    if (path.endsWith('/search')) return Response.json({ hits: [], more: false })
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
