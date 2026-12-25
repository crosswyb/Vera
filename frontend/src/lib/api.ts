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
  etag?: string
  fresh?: boolean
  isCurrent?: () => boolean
  onAccessDenied?: () => void
  onServerTime?: (seconds: number) => void
  signal?: AbortSignal
  token?: string
}

export interface ApiClientConfig {
  getToken: () => string
  isSessionRetired?: () => boolean
  getAuthGeneration: () => number
  onUnauthorized?: (generation: number) => void
}

const MAX_ETAG_ENTRIES = 160
const latestRead = new Map<string, symbol>()
const etagCache = new Map<string, { etag: string; data: unknown }>()

function setEtagEntry(key: string, value: { etag: string; data: unknown }) {
  if (etagCache.has(key)) etagCache.delete(key)
  etagCache.set(key, value)
  if (etagCache.size > MAX_ETAG_ENTRIES) {
    const oldest = etagCache.keys().next().value
    if (oldest !== undefined) etagCache.delete(oldest)
  }
}

export function clearApiEtagCache() {
  etagCache.clear()
  latestRead.clear()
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
    const skipCache = localMaterial || speakerReview || privateMinutes || opts.fresh === true
    const fileForm = localMaterial && opts.body instanceof FormData ? opts.body : null
    const token = opts.token ?? config.getToken()
    const generation = config.getAuthGeneration()
    const method = opts.method ?? (opts.body !== undefined ? 'POST' : 'GET')
    const key = !skipCache && method === 'GET' && token ? `${token}:${path}` : null
    // A 304 validates the payload paired with the outgoing If-None-Match,
    // not whatever a concurrent response has since placed under this path.
    const cached = key ? etagCache.get(key) : undefined
    const headers: Record<string, string> = {}
    if (token) {
      headers.Authorization = `Bearer ${token}`
    }
    if (method !== 'GET') {
      if (!fileForm) headers['Content-Type'] = 'application/json'
    } else if (skipCache) {
      headers['Cache-Control'] = 'no-store'
    } else if (cached && (!opts.etag || opts.etag === cached.etag)) {
      headers['If-None-Match'] = cached.etag
    }

    const init: RequestInit = {
      method,
      headers,
      signal: opts.signal,
      credentials: 'same-origin',
      ...(skipCache || evidenceRead || meetingLearning ? { redirect: 'error', cache: 'no-store' } : {}),
    }
    if (method !== 'GET') {
      init.body = fileForm ?? JSON.stringify(opts.body === undefined ? {} : opts.body)
    }

    const request = Symbol()
    if (key) latestRead.set(key, request)
    try {
      const res = await fetch(path, init)
      if (res.status === 304) {
        if (config.getAuthGeneration() !== generation) throw new DOMException('登录已变化', 'AbortError')
        const tag = res.headers.get('ETag')
        if (cached && cached.etag === headers['If-None-Match'] && (tag === null || tag === cached.etag)) {
          return cached.data as T
        }
        throw new ApiError('缺少匹配的本机缓存，请刷新后再试。', 304)
      }
      if ((res.status === 401 || res.status === 403) && !opts.signal?.aborted &&
          config.getAuthGeneration() === generation && (!opts.isCurrent || opts.isCurrent())) {
        opts.onAccessDenied?.()
        if (res.status === 401) config.onUnauthorized?.(generation)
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

      if (!opts.signal?.aborted && (!opts.isCurrent || opts.isCurrent()) && (!key || latestRead.get(key) === request)) {
        const resEtag = res.headers.get('ETag')
        if (key && resEtag && payload != null) setEtagEntry(key, { etag: resEtag, data: payload })
        else if (key) etagCache.delete(key)
        // A 304 reuses the original body, not a fresh sample of server time.
        const seconds = (payload as { server_time?: unknown } | null)?.server_time
        if (res.status === 200 && typeof seconds === 'number' && Number.isFinite(seconds)) {
          opts.onServerTime?.(seconds)
        }
      }
      if(method!=='GET'&&speakerReview&&/(?:permissions|apply|undo|enroll|control|permission|profile-use|identity|remove|decide|withdraw|speaker-binding|revoke|retry|link|unlink|forget|history-permission|named-reading)$/.test(path))notifyLocalSpeakerChange()
      return payload as T
    } finally {
      if (key && latestRead.get(key) === request) latestRead.delete(key)
    }
  }
}
