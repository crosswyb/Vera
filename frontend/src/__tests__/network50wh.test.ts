import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  ApiError,
  clearApiEtagCache,
  createApiClient,
  getApiEtagCacheStats,
} from '../lib/api'
import { useSpeakerLocalMeeting } from '../components/meeting/useSpeakerLocalMeeting'
import type { SpeakerLocalMeetingView } from '../lib/types'

function makeSpeakerView(version = 1, analysisState: 'idle' | 'queued' | 'running' | 'completed' = 'idle'): SpeakerLocalMeetingView {
  return {
    schema_version: 2,
    feature_enabled: true,
    enabled: true,
    match_enabled: true,
    version,
    can_analyze: true,
    analysis: { state: analysisState },
    groups: [],
    segments: {},
    can_undo: false,
    active_profile_count: 0,
  }
}

describe('50WH Network, ETag LRU, Timeout & Single-Flight Hardening', () => {
  beforeEach(() => {
    clearApiEtagCache()
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.useRealTimers()
    clearApiEtagCache()
  })

  // ------------------------------------------------------------------
  // 1. Mid-flight disconnect: hung GET socket aborts cleanly via timeout
  // ------------------------------------------------------------------
  it('aborts a hung GET socket via timeout so polling recovers instead of deadlocking', async () => {
    let hungAborted = false
    const fetcher = vi.fn((_url: string, init?: RequestInit) => {
      if (fetcher.mock.calls.length === 1) {
        return new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => {
            hungAborted = true
            reject(init.signal?.reason ?? new DOMException('Aborted', 'AbortError'))
          })
        })
      }
      return Promise.resolve(Response.json({ recovered: true }, { headers: { ETag: '"r1"' } }))
    })
    vi.stubGlobal('fetch', fetcher)

    const api = createApiClient({ getToken: () => 'synth-token', getAuthGeneration: () => 1 })

    // Hung socket must reject with ApiError(408, request_timeout) instead of hanging forever
    await expect(api('/live/v2/meetings/m1/snapshot', { timeoutMs: 40 })).rejects.toMatchObject({
      name: 'ApiError',
      status: 408,
      details: { code: 'request_timeout' },
    } satisfies Partial<ApiError>)
    expect(hungAborted).toBe(true)

    // Subsequent poll after reconnect succeeds cleanly
    const recovered = await api<{ recovered: boolean }>('/live/v2/meetings/m1/snapshot', { timeoutMs: 500 })
    expect(recovered).toEqual({ recovered: true })
  })

  it('preserves external AbortSignal as AbortError and does not apply 15s GET timeout to POST mutations', async () => {
    const ext = new AbortController()
    let seenSignal: AbortSignal | undefined
    const fetcher = vi.fn((_url: string, init?: RequestInit) => {
      seenSignal = init?.signal ?? undefined
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => {
          reject(new DOMException('External abort', 'AbortError'))
        })
      })
    })
    vi.stubGlobal('fetch', fetcher)

    const api = createApiClient({ getToken: () => 'synth-token', getAuthGeneration: () => 1 })
    const p = api('/live/v2/meetings/m1/snapshot', { signal: ext.signal, timeoutMs: 5000 })
    ext.abort()
    await expect(p).rejects.toMatchObject({ name: 'AbortError' })
    expect(seenSignal?.aborted).toBe(true)

    // POST mutation without explicit timeoutMs must not wrap with default GET timeout
    const postFetch = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ ok: true }))
    vi.stubGlobal('fetch', postFetch)
    await api('/live/v2/ask', { method: 'POST', body: { question: '合成问题' } })
    expect(postFetch.mock.calls[0][1]?.signal).toBeUndefined()
  })

  // ------------------------------------------------------------------
  // 2. Old/constrained device: byte-budgeted LRU etagCache <= 8 MB / 48 entries
  // ------------------------------------------------------------------
  it('enforces 8 MB byte budget, 48-entry cap, and skips >512 KB static blobs while caching polled endpoints', async () => {
    const api = createApiClient({ getToken: () => 'synth-token', getAuthGeneration: () => 1 })

    // 200 distinct 200 KB responses (40 MB raw / 80 MB UTF-16 if unbounded!)
    const chunk200k = 'x'.repeat(200 * 1024)
    const fetcher = vi.fn(async (url: string) => {
      if (url === '/live/v2/artifacts/huge-static-blob') {
        return Response.json({ blob: 'z'.repeat(600 * 1024) }, { headers: { ETag: '"blob-600k"' } })
      }
      if (url === '/live/v2/home') {
        return Response.json({ meetings: 'm'.repeat(850 * 1024) }, { headers: { ETag: '"home-850k"' } })
      }
      return Response.json({ data: chunk200k }, { headers: { ETag: `"e-${url}"` } })
    })
    vi.stubGlobal('fetch', fetcher)

    for (let i = 0; i < 200; i++) {
      await api(`/live/v2/artifacts/item-${i}`)
      const stats = getApiEtagCacheStats()
      expect(stats.entries).toBeLessThanOrEqual(48)
      expect(stats.bytes).toBeLessThanOrEqual(8 * 1024 * 1024)
    }

    // >512 KB static blob must be skipped completely
    clearApiEtagCache()
    await api('/live/v2/artifacts/huge-static-blob')
    expect(getApiEtagCacheStats()).toEqual({ entries: 0, bytes: 0 })

    // 850 KB polled /home IS cached inside the 8 MB budget and revalidates via 304
    await api('/live/v2/home')
    expect(getApiEtagCacheStats().entries).toBe(1)
    expect(getApiEtagCacheStats().bytes).toBeLessThanOrEqual(8 * 1024 * 1024)

    const revalidateFetch = vi.fn(
      async (_url: string, _init?: RequestInit) =>
        new Response(null, { status: 304, headers: { ETag: '"home-850k"' } }),
    )
    vi.stubGlobal('fetch', revalidateFetch)
    const cachedHome = await api<{ meetings: string }>('/live/v2/home')
    expect(cachedHome.meetings.length).toBe(850 * 1024)
    expect((revalidateFetch.mock.calls[0][1]?.headers as Record<string, string>)['If-None-Match']).toBe('"home-850k"')
  })

  it('revalidates speaker-local and minutes via in-memory ETag while preserving no-store disk privacy', async () => {
    const api = createApiClient({ getToken: () => 'synth-token', getAuthGeneration: () => 1 })

    for (const route of ['/live/v2/meetings/m-priv/speaker-local', '/live/v2/meetings/m-priv/minutes?section=focus']) {
      const fetcher = vi.fn()
        .mockResolvedValueOnce(Response.json({ version: 1, ok: true }, { headers: { ETag: '"v1"' } }))
        .mockResolvedValueOnce(new Response(null, { status: 304, headers: { ETag: '"v1"' } }))
      vi.stubGlobal('fetch', fetcher)

      const first = await api<{ version: number; ok: boolean }>(route)
      expect(first).toEqual({ version: 1, ok: true })
      const second = await api<{ version: number; ok: boolean }>(route)
      expect(second).toEqual({ version: 1, ok: true })

      for (const call of fetcher.mock.calls) {
        const init = call[1] as RequestInit
        expect(init.cache).toBe('no-store')
        expect(init.redirect).toBe('error')
        expect((init.headers as Record<string, string>)['Cache-Control']).toBe('no-store')
      }
      expect((fetcher.mock.calls[1][1]?.headers as Record<string, string>)['If-None-Match']).toBe('"v1"')
    }
  })

  it('does not allow /minutes/search or /speaker-local subpaths to bypass skipMemoryEtag, applies 45s timeout to slow reads, and accepts weak gzip ETags', async () => {
    const api = createApiClient({ getToken: () => 'synth-token', getAuthGeneration: () => 1 })

    // Subpaths like /minutes/search must NOT enter in-memory etagCache
    const searchFetch = vi.fn(async () =>
      Response.json({ items: [{ id: 'f1', text: '合成结果' }] }, { headers: { ETag: '"should-not-cache"' } }),
    )
    vi.stubGlobal('fetch', searchFetch)
    await api('/live/v2/meetings/m-priv/minutes/search?q=test')
    expect(getApiEtagCacheStats()).toEqual({ entries: 0, bytes: 0 })

    // Weak ETag (RFC 9110 gzip transform W/"...") revalidates cleanly on 304
    const weakFetch = vi.fn()
      .mockResolvedValueOnce(Response.json({ version: 2 }, { headers: { ETag: 'W/"snap-2"' } }))
      .mockResolvedValueOnce(new Response(null, { status: 304, headers: { ETag: 'W/"snap-2"' } }))
      .mockResolvedValueOnce(new Response(null, { status: 304, headers: { ETag: '"snap-2"' } }))
    vi.stubGlobal('fetch', weakFetch)
    expect(await api('/live/v2/meetings/m-priv/snapshot')).toEqual({ version: 2 })
    expect(await api('/live/v2/meetings/m-priv/snapshot')).toEqual({ version: 2 })
    expect(await api('/live/v2/meetings/m-priv/snapshot')).toEqual({ version: 2 })
    expect((weakFetch.mock.calls[1][1]?.headers as Record<string, string>)['If-None-Match']).toBe('W/"snap-2"')

    // Slow read paths (/deletion, /minutes/search) get 45_000ms timeout while normal /snapshot keeps 15_000ms
    const setTimeoutSpy = vi.spyOn(globalThis, 'setTimeout')
    const okFetch = vi.fn(async () => Response.json({ ok: true }))
    vi.stubGlobal('fetch', okFetch)

    setTimeoutSpy.mockClear()
    await api('/live/v2/meetings/m-priv/deletion')
    expect(setTimeoutSpy.mock.calls.some((call) => call[1] === 45_000)).toBe(true)

    setTimeoutSpy.mockClear()
    await api('/live/v2/meetings/m-priv/minutes/search?q=gateway')
    expect(setTimeoutSpy.mock.calls.some((call) => call[1] === 45_000)).toBe(true)

    setTimeoutSpy.mockClear()
    await api('/live/v2/meetings/m-priv/snapshot')
    expect(setTimeoutSpy.mock.calls.some((call) => call[1] === 15_000)).toBe(true)
  })

  // ------------------------------------------------------------------
  // 3. Slow network: useSpeakerLocalMeeting single-flight, AbortController & interim ignore
  // ------------------------------------------------------------------
  it('enforces <=1 concurrent in-flight request under slow backend, ignores interim bursts, and aborts on switch', async () => {
    let inFlight = 0
    let maxInFlight = 0
    let speakerLocalCalls = 0
    const resolvers: Array<() => void> = []
    const seenSignals: AbortSignal[] = []
    const seenFreshFlags: Array<boolean | undefined> = []

    const slowApi = vi.fn((path: string, opts?: { fresh?: boolean; signal?: AbortSignal }) => {
      if (path.endsWith('/speaker-local')) {
        speakerLocalCalls += 1
        seenFreshFlags.push(opts?.fresh)
        if (opts?.signal) seenSignals.push(opts.signal)
        inFlight += 1
        maxInFlight = Math.max(maxInFlight, inFlight)
        return new Promise<SpeakerLocalMeetingView>((resolve, reject) => {
          const finish = () => {
            inFlight -= 1
            resolve(makeSpeakerView(speakerLocalCalls, 'running'))
          }
          opts?.signal?.addEventListener('abort', () => {
            inFlight -= 1
            reject(new DOMException('Aborted', 'AbortError'))
          })
          resolvers.push(finish)
        })
      }
      if (path === '/live/v2/speaker-local/profiles') {
        return Promise.resolve({ profiles: [] })
      }
      return Promise.resolve({})
    })

    const { rerender, unmount } = renderHook(
      ({ mid, lastFinal }: { mid: string; lastFinal: string }) =>
        useSpeakerLocalMeeting({
          api: slowApi as never,
          meetingId: mid,
          enabledByContext: true,
          featureEnabledHint: true,
          meetingState: 'active',
          isListening: true,
          isImporting: false,
          lastFinalSegmentKey: lastFinal,
        }),
      { initialProps: { mid: 'm-slow', lastFinal: '' } },
    )

    // Initial load is now in-flight (1 request)
    await waitFor(() => expect(speakerLocalCalls).toBe(1))
    expect(maxInFlight).toBe(1)
    expect(seenFreshFlags[0]).toBeUndefined()

    // Flood 10 interim/audio.level bursts + 5 normal dirty events while slow request is STILL in flight
    act(() => {
      for (let i = 0; i < 10; i++) {
        window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: 'm-slow', type: 'transcript.interim' } }))
        window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: 'm-slow', type: 'audio.level' } }))
      }
      for (let i = 0; i < 5; i++) {
        window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: 'm-slow' } }))
      }
    })
    await new Promise((r) => setTimeout(r, 320))

    // Strict single-flight: NEVER more than 1 in-flight request!
    expect(maxInFlight).toBe(1)
    expect(speakerLocalCalls).toBe(1)

    // Finish first slow request -> coalesced queued refresh runs ONCE (still <= 1 concurrent!)
    act(() => {
      resolvers.shift()?.()
    })
    await waitFor(() => expect(speakerLocalCalls).toBe(2))
    expect(maxInFlight).toBe(1)

    // Finish second request and verify pure interim/audio.level bursts trigger ZERO extra calls
    act(() => {
      resolvers.shift()?.()
    })
    await waitFor(() => expect(inFlight).toBe(0))
    act(() => {
      for (let i = 0; i < 5; i++) {
        window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: 'm-slow', type: 'transcript.interim' } }))
        window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: 'm-slow', kind: 'audio.level' } }))
      }
    })
    await new Promise((r) => setTimeout(r, 300))
    expect(speakerLocalCalls).toBe(2)

    // Trigger a new in-flight request, then switch meetingId -> previous AbortController aborts immediately!
    act(() => {
      window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: 'm-slow' } }))
    })
    await waitFor(() => expect(speakerLocalCalls).toBe(3))
    const prevSignal = seenSignals[seenSignals.length - 1]
    expect(prevSignal.aborted).toBe(false)

    rerender({ mid: 'm-other', lastFinal: '' })
    expect(prevSignal.aborted).toBe(true)

    unmount()
    expect(seenSignals[seenSignals.length - 1].aborted).toBe(true)
  })
})
