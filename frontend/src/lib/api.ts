import {notifyLocalSpeakerChange,statusPath} from './speakerViewLease'
export class ApiError extends Error {
  status: number
  details: Record<string, unknown>

  constructor(message: string, status: number, details: Record<string, unknown> = {}) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.details = details
  }
}

export interface ApiRequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
  body?: unknown
  /** null requests a new baseline but still retains the next validated response. */
  etag?: string | null
  etagCacheKey?: string
  transformForCache?: (payload: unknown, prevCached: unknown, headers: Headers) => unknown
  fresh?: boolean
  snapshotPoll?: boolean
  suppressUnauthorized?: boolean
  /** A parallel boot read must not populate the shared ETag cache before /home authorizes it. */
  waitForHome?: Promise<void>
  isCurrent?: () => boolean
  onAccessDenied?: () => void
  onServerTime?: (seconds: number) => void
  signal?: AbortSignal
  timeoutMs?: number
  token?: string
}

export interface ApiClientConfig {
  getToken: () => string
  isSessionRetired?: () => boolean
  getAuthGeneration: () => number
  onUnauthorized?: (generation: number) => void
}

const DEFAULT_GET_TIMEOUT_MS = 15_000
const SLOW_READ_GET_TIMEOUT_MS = 45_000
const MAX_ETAG_ENTRIES = 48
const MAX_ETAG_TOTAL_BYTES = 8 * 1024 * 1024
const MAX_STATIC_BLOB_BYTES = 512 * 1024
const MAX_POLLED_ENTRY_BYTES = 4 * 1024 * 1024

interface EtagCacheEntry {
  etag: string
  data: unknown
  bytes: number
}

const latestRead = new Map<string, symbol>()
const etagCache = new Map<string, EtagCacheEntry>()
let etagCacheBytes = 0

function isPolledEtagPath(path: string): boolean {
  return (
    path === '/live/v2/home' ||
    path === '/live/v2/settings/business-memory' ||
    /^\/live\/v2\/meetings\/[^/]+\/(?:snapshot|speaker-local|minutes|claim-audit)(?:[?]|$)/.test(path)
  )
}

function isSlowReadPath(path: string): boolean {
  return /^\/live\/v2\/meetings\/[^/]+\/(?:deletion|minutes\/search|search|transcript|transcript-reading|files\/[^/?]+)(?:[?]|$)/.test(
    path,
  )
}

function stripWeakEtag(tag: string | null): string | null {
  if (tag === null) return null
  const trimmed = tag.trim()
  return trimmed.startsWith('W/') ? trimmed.slice(2).trim() : trimmed
}

function deleteEtagEntry(key: string) {
  const existing = etagCache.get(key)
  if (!existing) return
  etagCacheBytes = Math.max(0, etagCacheBytes - existing.bytes)
  etagCache.delete(key)
}

function touchEtagEntry(key: string): EtagCacheEntry | undefined {
  const existing = etagCache.get(key)
  if (!existing) return undefined
  etagCache.delete(key)
  etagCache.set(key, existing)
  return existing
}

function setEtagEntry(key: string, path: string, etag: string, data: unknown, payloadBytes: number) {
  const maxPayloadBytes = isPolledEtagPath(path) ? MAX_POLLED_ENTRY_BYTES : MAX_STATIC_BLOB_BYTES
  if (payloadBytes > maxPayloadBytes) {
    deleteEtagEntry(key)
    return
  }
  const bytes = Math.max(64, payloadBytes * 2)
  if (bytes > MAX_ETAG_TOTAL_BYTES) {
    deleteEtagEntry(key)
    return
  }
  deleteEtagEntry(key)
  while (
    etagCache.size >= MAX_ETAG_ENTRIES ||
    (etagCache.size > 0 && etagCacheBytes + bytes > MAX_ETAG_TOTAL_BYTES)
  ) {
    const oldest = etagCache.keys().next().value
    if (oldest === undefined) break
    deleteEtagEntry(oldest)
  }
  etagCache.set(key, { etag, data, bytes })
  etagCacheBytes += bytes
}

export function clearApiEtagCache() {
  etagCache.clear()
  etagCacheBytes = 0
  latestRead.clear()
}

export function getApiEtagCacheStats() {
  return { entries: etagCache.size, bytes: etagCacheBytes }
}

export function createApiClient(config: ApiClientConfig) {
  return async function api<T = unknown>(path: string, opts: ApiRequestOptions = {}): Promise<T> {
    if (config.isSessionRetired?.()) throw new DOMException('工作区连接已失效', 'AbortError')
    const localMaterial = /^\/live\/v2\/meetings\/[^/]+\/references(?:\/|$)/.test(path)
    const speakerLocal = /^\/live\/v2\/(?:speaker-local(?:[/?]|$)|meetings\/[^/]+\/speaker-local(?:[/?]|$))/.test(path)
    const speakerReview =
      speakerLocal ||
      path===statusPath ||
      /^\/live\/v2\/meetings\/[^/]+\/claim-audit\/items\/[^/]+\/speaker-binding$/.test(path) ||
      /^\/live\/v2\/(?:speaker-cleanup|speaker-profiles|meetings\/[^/]+\/(?:speaker-cleanup|speaker-attribution|speaker-evidence|speaker-match|speaker-live-match))(?:\/|$)/.test(path)
    if ((localMaterial || speakerReview) && !['127.0.0.1', 'localhost', '[::1]'].includes(window.location.hostname)) {
      throw new ApiError('资料只能在本机应用中使用', 403)
    }
    const privateMinutes = /^\/live\/v2\/(?:vaults(?:\/|$)|meetings\/[^/]+\/(?:minutes|personal-brief|personal-notes|exports|vaults)(?:[/?]|$))/.test(path)
    if (privateMinutes && !['127.0.0.1', 'localhost', '[::1]'].includes(window.location.hostname)) {
      throw new ApiError('纪要工作区与笔记库只能在本机使用', 403)
    }
    const evidenceRead = /^\/live\/v2\/meetings\/[^/]+\/questions\/[^/]+\/evidence$/.test(path)
    const meetingLearning = /^\/live\/v2\/meetings\/[^/]+\/memory-learning(?:\/retry)?$/.test(path)
    const speakerLocalMeetingRead = /^\/live\/v2\/meetings\/[^/]+\/speaker-local(?:[?]|$)/.test(path)
    const minutesSectionRead = /^\/live\/v2\/meetings\/[^/]+\/minutes(?:[?]|$)/.test(path)
    const claimAuditRead = /^\/live\/v2\/meetings\/[^/]+\/claim-audit$/.test(path)
    const noDiskCache = localMaterial || speakerReview || privateMinutes || claimAuditRead || opts.fresh === true
    const skipMemoryEtag =
      opts.fresh === true ||
      localMaterial ||
      (speakerReview && !speakerLocalMeetingRead) ||
      (privateMinutes && !minutesSectionRead)
    const fileForm = localMaterial && opts.body instanceof FormData ? opts.body : null
    const token = opts.token ?? config.getToken()
    const generation = config.getAuthGeneration()
    const method = opts.method ?? (opts.body !== undefined ? 'POST' : 'GET')
    const cachePath = opts.etagCacheKey ?? path
    const key = !skipMemoryEtag && method === 'GET' && token ? `${token}:${cachePath}` : null
    // A 304 validates the payload paired with the outgoing If-None-Match,
    // not whatever a concurrent response has since placed under this path.
    const cached = key ? touchEtagEntry(key) : undefined
    const headers: Record<string, string> = {}
    if (token) {
      headers.Authorization = `Bearer ${token}`
    }
    if (method !== 'GET') {
      if (!fileForm) headers['Content-Type'] = 'application/json'
    } else {
      if (opts.snapshotPoll && /^\/live\/v2\/meetings\/[^/]+\/snapshot(?:[?]|$)/.test(path)) {
        headers['X-Vera-Snapshot-Poll'] = '1'
      }
      if (noDiskCache) {
        headers['Cache-Control'] = 'no-store'
      }
      if (cached && opts.etag !== null && (!opts.etag || opts.etag === cached.etag)) {
        headers['If-None-Match'] = cached.etag
      }
    }

    const timeoutMs =
      opts.timeoutMs ??
      (method === 'GET' ? (isSlowReadPath(path) ? SLOW_READ_GET_TIMEOUT_MS : DEFAULT_GET_TIMEOUT_MS) : 0)
    let controller: AbortController | null = null
    let timeoutTimer: ReturnType<typeof setTimeout> | null = null
    let timedOut = false
    let onExternalAbort: (() => void) | null = null
    let signal = opts.signal
    if (timeoutMs > 0 && Number.isFinite(timeoutMs)) {
      controller = new AbortController()
      signal = controller.signal
      if (opts.signal) {
        if (opts.signal.aborted) {
          controller.abort(opts.signal.reason)
        } else {
          onExternalAbort = () => controller?.abort(opts.signal?.reason)
          opts.signal.addEventListener('abort', onExternalAbort, { once: true })
        }
      }
      timeoutTimer = setTimeout(() => {
        timedOut = true
        controller?.abort(new DOMException('请求超时', 'TimeoutError'))
      }, timeoutMs)
    }

    const init: RequestInit = {
      method,
      headers,
      signal,
      credentials: 'same-origin',
      ...(noDiskCache || evidenceRead || meetingLearning ? { redirect: 'error', cache: 'no-store' } : {}),
    }
    if (method !== 'GET') {
      init.body = fileForm ?? JSON.stringify(opts.body === undefined ? {} : opts.body)
    }

    const request = Symbol()
    if (key) latestRead.set(key, request)
    try {
      const res = await fetch(path, init)
      const receivedAt = opts.waitForHome ? Date.now() : null
      if (opts.waitForHome) {
        await opts.waitForHome
        if (signal?.aborted || (opts.isCurrent && !opts.isCurrent())) {
          throw new DOMException('预取已取消', 'AbortError')
        }
      }
      if (res.status === 304) {
        if (config.getAuthGeneration() !== generation) throw new DOMException('登录已变化', 'AbortError')
        const tag = res.headers.get('ETag')
        if (
          cached &&
          cached.etag === headers['If-None-Match'] &&
          (tag === null || tag === cached.etag || stripWeakEtag(tag) === stripWeakEtag(cached.etag))
        ) {
          if (key) touchEtagEntry(key)
          return cached.data as T
        }
        throw new ApiError('缺少匹配的本机缓存，请刷新后再试。', 304)
      }
      if ((res.status === 401 || res.status === 403) && !opts.signal?.aborted &&
          config.getAuthGeneration() === generation && (!opts.isCurrent || opts.isCurrent())) {
        opts.onAccessDenied?.()
        if (res.status === 401 && !opts.suppressUnauthorized) config.onUnauthorized?.(generation)
      }
      if (res.status === 401) {
        let message = '访问凭证无效或已过期'
        try {
          const err = (await res.json()) as { error?: string }
          if (err?.error) message = err.error
        } catch {
          // ignore JSON parse failure
        }
        throw new ApiError(message, 401)
      }

      let payload: unknown = null
      const text = await res.text()
      if (text) {
        try {
          payload = JSON.parse(text)
        } catch {
          payload = { error: text }
        }
      }

      if (config.getAuthGeneration() !== generation) throw new DOMException('登录已变化', 'AbortError')
      if (!res.ok) {
        const obj = (payload && typeof payload === 'object' ? payload : {}) as Record<string, unknown>
        const message =
          typeof obj.error === 'string' && obj.error.trim()
            ? obj.error
            : `请求失败（${res.status}）`
        throw new ApiError(message, res.status, obj)
      }

      let resultPayload: unknown = payload
      if (!opts.signal?.aborted && (!opts.isCurrent || opts.isCurrent()) && (!key || latestRead.get(key) === request)) {
        const isDeltaPayload = Boolean(payload && typeof payload === 'object' && (payload as { delta?: unknown }).delta === true)
        if (opts.transformForCache && payload != null) {
          resultPayload = opts.transformForCache(payload, cached?.data, res.headers)
        }
        const resEtag = res.headers.get('ETag')
        const mergedDelta = isDeltaPayload && resultPayload !== payload
        if (key && resEtag && resultPayload != null && (!mergedDelta || cached)) {
          // An evicted or oversized baseline must not re-enter the cache at
          // the cost of a tiny delta. Account for growth conservatively and
          // only measure the full snapshot when the upper bound reaches the cap.
          let units = text.length
          if (mergedDelta && cached) {
            units += cached.bytes / 2
            if (units > MAX_POLLED_ENTRY_BYTES) units = JSON.stringify(resultPayload).length
          }
          setEtagEntry(key, cachePath, resEtag, resultPayload, units)
        } else if (key) deleteEtagEntry(key)
        // A 304 reuses the original body, not a fresh sample of server time.
        const seconds = (payload as { server_time?: unknown } | null)?.server_time
        if (res.status === 200 && typeof seconds === 'number' && Number.isFinite(seconds)) {
          opts.onServerTime?.(receivedAt === null ? seconds : seconds + (Date.now() - receivedAt) / 1000)
        }
      }
      if(method!=='GET'&&speakerReview&&/(?:permissions|apply|undo|enroll|control|permission|profile-use|identity|remove|decide|withdraw|speaker-binding|revoke|retry|link|unlink|forget|history-permission|named-reading)$/.test(path))notifyLocalSpeakerChange()
      return resultPayload as T
    } catch (error) {
      if (timedOut && !opts.signal?.aborted) {
        throw new ApiError('请求超时，请重试', 408, { code: 'request_timeout' })
      }
      throw error
    } finally {
      if (timeoutTimer !== null) clearTimeout(timeoutTimer)
      if (opts.signal && onExternalAbort) {
        opts.signal.removeEventListener('abort', onExternalAbort)
      }
      if (key && latestRead.get(key) === request) latestRead.delete(key)
    }
  }
}
