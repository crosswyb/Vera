import { act, cleanup, render } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import App from '../App'
import { clearApiEtagCache, createApiClient, getApiEtagCacheStats } from '../lib/api'
import { formatDeltaCursorQuery } from '../lib/snapshotMerge'

afterEach(() => {
  cleanup()
  clearApiEtagCache()
  vi.unstubAllGlobals()
  vi.useRealTimers()
  window.sessionStorage.clear()
  window.history.replaceState(null, '', '/')
})

const meeting = {
  id: 'cursor-test',
  title: '合成会议',
  state: 'active',
  coordinator_state: 'pending',
  created_at: 1_766_000_000,
}
const cursor = {
  boot: 'first', basis: 'tag.scope', ext: 0, since_seq: 0, since_ev_seq: 1, db_seg_count: 0,
  q_ver: '2:0', d_ver: '2', m_ver: '2:caps:', interim_seq: 0, rev_epoch: 0,
  retracted_count: 0, seg_reset_ver: 2, role: 'owner',
}

it.each(['unstable', 'offline', 'legacy'])('recovers the matching snapshot baseline after %s', async (scenario) => {
  vi.useFakeTimers()
  vi.setSystemTime(1_766_000_100_000)
  window.sessionStorage.setItem('wb_access', 'synthetic')
  window.history.replaceState(null, '', '#meeting/cursor-test/transcript')
  const requests: Array<{ url: string; etag: string | null }> = []
  const full = { meeting, segments: [], questions: [], documents: [], capabilities: { minutes_v2: false } }
  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path === '/live/v2/home') {
      return Response.json({ member: { role: 'owner' }, meetings: [meeting], capabilities: full.capabilities })
    }
    if (!path.includes('/snapshot')) return Response.json({})
    const etag = new Headers(init?.headers).get('If-None-Match')
    requests.push({ url: path, etag })
    if (requests.length === 1) {
      const headers = new Headers({ ETag: '"old"' })
      if (scenario !== 'legacy') headers.set('X-Vera-Delta-Cursor', formatDeltaCursorQuery(cursor))
      return Response.json(full, { headers })
    }
    if (scenario === 'legacy') return new Response(null, { status: 304, headers: { ETag: '"old"' } })
    if (requests.length === 2) {
      if (scenario === 'offline') throw new Error('模拟掉线')
      return Response.json({ delta: true, delta_cursor: cursor }, {
        headers: { 'X-Vera-Delta-Cursor': formatDeltaCursorQuery(cursor) },
      })
    }
    if (etag) return new Response(null, { status: 304, headers: { ETag: etag } })
    return Response.json(full, {
      headers: { ETag: '"new"', 'X-Vera-Delta-Cursor': formatDeltaCursorQuery({ ...cursor, boot: 'next' }) },
    })
  })
  render(<App />)
  for (const elapsed of [100, 350, 350, 350, 350]) {
    await act(async () => { await vi.advanceTimersByTimeAsync(elapsed) })
  }
  const path = '/live/v2/meetings/cursor-test/snapshot'
  expect(requests.length).toBeGreaterThanOrEqual(4)
  if (scenario === 'legacy') {
    expect(requests.slice(1)).toEqual(requests.slice(1).map(() => ({ url: path, etag: '"old"' })))
    return
  }
  expect(requests[1].url).toContain('delta=1')
  expect(requests[1].url).toContain('basis=tag.scope')
  expect(requests[2]).toEqual({ url: path, etag: null })
  expect(requests[3].url).toContain('boot=next')
  expect(requests[3].etag).toBe('"new"')
})

it.each([[4200, 1], [3200, 1100]])('keeps the %i KiB baseline and %i KiB delta within the snapshot cache budget', async (initial, added) => {
  const path = '/live/v2/meetings/cursor-test/snapshot'
  const api = createApiClient({ getToken: () => 'synthetic', getAuthGeneration: () => 1 })
  vi.stubGlobal('fetch', async (url: string) =>
    Response.json(
      url === path ? { questions: 'a'.repeat(1024 * initial) } : { delta: true, documents: 'b'.repeat(1024 * added) },
      { headers: { ETag: url === path ? '"base"' : '"delta"' } },
    ),
  )
  const baseline = await api<{ questions: string }>(path)
  expect(getApiEtagCacheStats().entries).toBe(initial > 4096 ? 0 : 1)
  const merged = await api<{ questions: string; documents: string }>(path + '?delta=1', {
    etagCacheKey: path,
    transformForCache: (payload) => ({ ...baseline, ...(payload as object) }),
  })
  expect(merged.questions.length + merged.documents.length).toBeGreaterThan(4 * 1024 * 1024)
  expect(getApiEtagCacheStats()).toEqual({ entries: 0, bytes: 0 })
})
