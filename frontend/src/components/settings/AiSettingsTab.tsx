import React, { useEffect, useRef, useState } from 'react'
import type { ModelProfileOption, ServiceSettingsResponse } from '../../lib/types'
import { DraftKey, useServiceCheck, type ServiceCheckHandler } from './ServiceCheck'

// Keep the display choices in sync with live/provider_settings.py.
// The backend remains authoritative for scope, defaults, and dispatch.
const SEARCH_PROVIDER_OPTIONS = [
  { value: 'deepseek', label: 'DeepSeek Search', defaultUrl: 'https://api.deepseek.com', hint: '返回网页内容；同一 DeepSeek 接口可复用文字模型密钥。' },
  { value: 'tavily', label: 'Tavily', defaultUrl: 'https://api.tavily.com', hint: '返回网页正文，使用独立搜索密钥。' },
  { value: 'keenable', label: 'Keenable', defaultUrl: 'https://api.keenable.ai', hint: '先搜索，再将选中的网页 URL 发送给同一服务读取正文；仅在适用的缓存未命中时尝试实时读取。搜索和读取分别计费，读取可能按页计费。' },
  { value: 'exa', label: 'Exa', defaultUrl: 'https://api.exa.ai', hint: '检索并获取网页文本，缓存未命中可能暂时没有可引用正文。' },
  { value: 'firecrawl', label: 'Firecrawl', defaultUrl: 'https://api.firecrawl.dev', hint: '支持云服务、自托管接口；查询和正文读取可能产生费用。' },
  { value: 'jina', label: 'Jina Search', defaultUrl: 'https://s.jina.ai', hint: '读取网页文本，使用独立密钥；额度和费用以服务商为准。' },
  { value: 'perplexity', label: 'Perplexity Search', defaultUrl: 'https://api.perplexity.ai', hint: '返回网页摘录，不保证整页或连续全文；摘录不足以核实标准、公文时不作已核验依据。' },
] as const

function searchOption(provider: string) {
  return SEARCH_PROVIDER_OPTIONS.find((option) => option.value === provider)
}

function compatibleAddress(value?: string, searchProvider?: string): string {
  const address = value?.trim() || ''
  if (/[^\x21-\x7e]/.test(address)) return ''
  const parts = /^(https?:\/\/[^/?#@\s]+)(\/[^?#\s]*)?$/i.exec(address)
  if (!parts) return ''
  // Mirror normalize_base_url without resolving path segments, removing
  // explicit ports, or folding tenant path case as a browser URL might do.
  let path = parts[2] || ''
  if (searchProvider !== 'jina' || path === '/') path = path.replace(/\/+$/, '')
  if (!searchProvider || searchProvider === 'deepseek' || searchProvider === 'tavily') {
    path = path.replace(/\/chat\/completions$/, '')
  }
  return parts[1].toLowerCase() + path
}

// Mirror the backend's account boundary without folding case-sensitive gateway paths.
function credentialAddress(provider: string, value?: string) {
  const address = compatibleAddress(value, provider)
    .replace(/^(https:\/\/[^/]+):443(\/|$)/, '$1$2')
    .replace(/^(http:\/\/[^/]+):80(\/|$)/, '$1$2')
  if (provider === 'deepseek' && address === 'https://api.deepseek.com/v1') return 'https://api.deepseek.com'
  if (provider === 'keenable' && ['https://api.keenable.ai/v1', 'https://api.keenable.ai/v1/search'].includes(address)) return 'https://api.keenable.ai'
  if (provider === 'exa' && address === 'https://api.exa.ai/search') return 'https://api.exa.ai'
  if (provider === 'perplexity' && address === 'https://api.perplexity.ai/search') return 'https://api.perplexity.ai'
  if (provider === 'firecrawl' && ['https://api.firecrawl.dev/v2', 'https://api.firecrawl.dev/v2/search'].includes(address)) return 'https://api.firecrawl.dev'
  if (provider === 'firecrawl' && address === 'https://api.firecrawl.dev/v1/search') return 'https://api.firecrawl.dev/v1'
  return address
}

function isLoopback(address: string) {
  if (!address) return false
  const authority = address.split('://')[1].split('/')[0]
  const host = authority.replace(/:\d+$/, '')
  const ipv4 = /^127(?:\.(?:0|[1-9]\d{0,2})){3}$/.test(host) && host.split('.').every(n => Number(n) <= 255)
  const ipv6 = host.startsWith('[') && new URL(address).hostname === '[::1]'
  return host === 'localhost' || ipv4 || ipv6
}

function checkedAddress(value: string, provider?: string) {
  const address = compatibleAddress(value, provider)
  if (!address) return ''
  // Validate without using a browser-rewritten path or host as the recipient.
  const raw = value.trim()
  if (raw.length > 1000 || /[\\\u0000-\u001f\u007f]/.test(raw)) return ''
  try {
    const parsed = new URL(address)
    if (!parsed.hostname || parsed.port === '0') return ''
    if (parsed.protocol === 'http:' && !isLoopback(address)) return ''
  } catch { return '' }
  return address
}

function searchRequestAddress(provider: string, value: string) {
  const address = checkedAddress(value, provider)
  if (!address || !searchOption(provider)) return ''
  const path = address.replace(/^https?:\/\/[^/]+/, '')
  if (provider === 'jina') return path ? address : address + '/'
  if (provider === 'deepseek') {
    if (path.endsWith('/v1/tools/search')) return address
    return address + (path.endsWith('/v1') ? '/tools/search' : '/v1/tools/search')
  }
  if (provider === 'firecrawl') {
    if (/\/v[12]\/search$/.test(path)) return address
    return address + (/\/v[12]$/.test(path) ? '/search' : '/v2/search')
  }
  if (path.endsWith('/search')) return address
  if (provider === 'keenable') {
    return address + (path.endsWith('/v1') ? '/search' : '/v1/search')
  }
  return address + '/search'
}

function isDefaultSearchAddress(value: string) {
  if (!value.trim()) return true
  const address = compatibleAddress(value)
  if (!address) return false
  return SEARCH_PROVIDER_OPTIONS.some((option) => {
    const normalized = credentialAddress(option.value, value)
    return normalized === option.defaultUrl ||
      normalized === searchRequestAddress(option.value, option.defaultUrl).replace(/\/$/, '') ||
      (option.value === 'firecrawl' && ['https://api.firecrawl.dev/v1', 'https://api.firecrawl.dev/v1/search', 'https://api.firecrawl.dev/v2'].includes(normalized))
  })
}

// Match ModelService.profile_key for compatible endpoints. The service moves
// the active profile to the first row after each save. Never use a row index,
// credential or recipient grant as the identity of a settings option.
function profileKey(profile: ModelProfileOption): string {
  const name = (profile.name || profile.model || '').trim()
  const address = compatibleAddress(profile.base_url)
  if (!address || !name || (profile.provider && profile.provider !== 'openai_compatible')) return ''
  return JSON.stringify(['openai_compatible', address, name])
}

export interface AiSettingsTabProps {
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown; signal?: AbortSignal; timeoutMs?: number }) => Promise<T>
  settings: ServiceSettingsResponse | null
  isOwner: boolean
  onSettingsUpdated: (s: ServiceSettingsResponse) => void
  onReload: () => Promise<void>
  onboarding?: boolean
  onCheck?: ServiceCheckHandler
  onShowReport?: () => void
}

export function AiSettingsTab(props: AiSettingsTabProps) {
  const { api, settings, isOwner, onSettingsUpdated, onReload, onboarding } = props
  const check = useServiceCheck(props)
  const [allowPause, setAllowPause] = useState(false)
  const [customAddress, setCustomAddress] = useState(false)
  const [customSearchAddress, setCustomSearchAddress] = useState(false)
  const [showSearch, setShowSearch] = useState(false)
  const editable = Boolean(isOwner && settings?.editable)
  const model = settings?.model
  const search = settings?.search
  const modelEnabledNow = Boolean(
    settings?.capabilities?.model_enabled ??
      (model?.enabled && (model.api_key_configured || isLoopback(checkedAddress(model.base_url || '')))),
  )
  const searchEnabledNow = Boolean(
    settings?.capabilities?.search_enabled ??
      (search?.enabled && (search.effective_key_configured ?? search.api_key_configured)),
  )
  const profiles = new Map<string, ModelProfileOption>()
  const saved = settings?.model_profiles ?? []
  const compatible = model?.provider === 'openai_compatible' ? [model, ...saved] : saved
  for (const profile of compatible) {
    const id = profileKey(profile)
    if (id && !profiles.has(id)) profiles.set(id, profile)
  }

  // Model state
  const [modelEnabled, setModelEnabled] = useState(Boolean(model?.enabled))
  const [modelProvider, setModelProvider] = useState(model?.provider || 'deepseek')
  const [deepseekModel, setDeepseekModel] = useState(model?.name || model?.model || 'deepseek-flash')
  const [customModelName, setCustomModelName] = useState(model?.name || model?.model || '')
  const [modelUrl, setModelUrl] = useState(model?.base_url || 'https://api.deepseek.com')
  const [modelKey, setModelKey] = useState('')
  const [clearModelKey, setClearModelKey] = useState(false)
  const [detectionMode, setDetectionMode] = useState(model?.detection_mode || 'fast')
  const [effort, setEffort] = useState(model?.reasoning_effort || 'default')
  const [tokenMode, setTokenMode] = useState<'auto' | 'custom'>(
    typeof model?.max_tokens === 'number' ? 'custom' : 'auto',
  )
  const [maxTokens, setMaxTokens] = useState(typeof model?.max_tokens === 'number' ? model.max_tokens : 32768)
  const [tokenParameter, setTokenParameter] = useState(model?.token_parameter || 'auto')
  const [timeoutSec, setTimeoutSec] = useState(model?.timeout_seconds || 180)
  const [jsonMode, setJsonMode] = useState(model?.json_mode ?? true)
  const [thinking, setThinking] = useState(model?.thinking === 'enabled')

  const profileId = profileKey({ provider: modelProvider, name: customModelName, base_url: modelUrl })
  const selectedProfile = profiles.get(profileId)
  // The backend only falls back to the active account for a new model
  // on the exact same compatible service. An existing profile wins, even
  // when it deliberately has no key.
  const reuseCurrentKey = !selectedProfile && modelProvider === 'openai_compatible' &&
    model?.provider === modelProvider && model.api_key_configured && compatibleAddress(modelUrl) !== '' &&
    compatibleAddress(modelUrl) === compatibleAddress(model.base_url)
  const modelKeySaved = modelProvider === 'openai_compatible'
    ? selectedProfile?.api_key_configured || reuseCurrentKey
    : Boolean(model?.api_key_configured && model.provider === modelProvider &&
      credentialAddress(modelProvider, modelUrl) && credentialAddress(modelProvider, modelUrl) === credentialAddress(modelProvider, model.base_url))
  const keyStatus = clearModelKey ? '将清除' : modelKey.trim() ? '已填入，待保存'
    : reuseCurrentKey ? '留空沿用当前接口密钥' : modelKeySaved ? '已保存' : '未配置'

  // Search state
  const [searchEnabled, setSearchEnabled] = useState(Boolean(search?.enabled))
  const [searchProvider, setSearchProvider] = useState(search?.provider || 'deepseek')
  const [searchUrl, setSearchUrl] = useState(search?.base_url ?? searchOption(search?.provider || 'deepseek')?.defaultUrl ?? '')
  // Keep per-provider draft addresses for this form session, never draft keys.
  const [draftSearchAddresses, setDraftSearchAddresses] = useState<Record<string, string>>({})
  const selectedSearchOption = searchOption(searchProvider)
  const searchPreset = onboarding && selectedSearchOption && searchUrl === selectedSearchOption.defaultUrl && !customSearchAddress
  const searchDestination = searchRequestAddress(searchProvider, searchUrl)
  const searchFetchDestination = searchProvider === 'keenable' && searchDestination
    ? searchDestination.replace(/\/search$/, '/fetch') : ''
  const [searchSharedKey, setSearchSharedKey] = useState(
    search?.use_model_key ?? search?.shared_key ?? true,
  )
  const searchAddress = searchDestination ? credentialAddress(searchProvider, searchUrl) : ''
  const searchKeySaved = Boolean(search?.api_key_configured && searchProvider === search.provider &&
    searchAddress && searchAddress === credentialAddress(searchProvider, search.base_url))
  const canShareKey = modelProvider === 'deepseek' && searchProvider === 'deepseek' &&
    Boolean(searchAddress) && searchAddress === credentialAddress(modelProvider, modelUrl)
  const useSharedKey = canShareKey && searchSharedKey
  const [searchKey, setSearchKey] = useState('')
  const [clearSearchKey, setClearSearchKey] = useState(false)
  const searchCredentialReady = useSharedKey
    ? Boolean(!clearModelKey && (modelKey.trim() || modelKeySaved))
    : Boolean(!clearSearchKey && (searchKey.trim() || searchKeySaved))
  const canTestSearch = Boolean(selectedSearchOption && searchDestination && searchCredentialReady)

  const [saving, setSaving] = useState(false)
  const post = settings?.meeting_defaults?.post_minutes
  const [postError, setPostError] = useState('')
  const changePost = async (enabled: boolean) => {
    if (!post || !settings || saving || !isOwner) return
    setSaving(true)
    setPostError('')
    try {
      const { meeting_defaults } = await api<Pick<ServiceSettingsResponse, 'meeting_defaults'>>(
        '/live/v2/settings/post-minutes', {
          method: 'PUT',
          body: { version: post.version, enabled, recipient: enabled ? post.recipient : null },
        })
      onSettingsUpdated({ ...settings, meeting_defaults, capabilities: { ...settings.capabilities, meeting_defaults } })
    } catch (err) {
      setPostError(err instanceof Error ? err.message : '会后纪要设置未保存，请重新载入。')
    } finally {
      setSaving(false)
    }
  }
  const [testingModel, setTestingModel] = useState(false)
  const [testingSearch, setTestingSearch] = useState(false)
  const [modelTestMsg, setModelTestMsg] = useState('')
  const [searchTestMsg, setSearchTestMsg] = useState('')
  const [searchTestWarning, setSearchTestWarning] = useState(false)
  const searchTestGeneration = useRef(0)
  const resetSearchTest = () => {
    searchTestGeneration.current += 1
    setSearchTestWarning(false)
    setSearchTestMsg('')
  }
  const [saveMsg, setSaveMsg] = useState('')

  useEffect(() => {
    if (onboarding && !editable) {
      setModelKey('')
      setSearchKey('')
      setAllowPause(false)
      setShowSearch(false)
    }
  }, [onboarding, editable])

  useEffect(() => {
    setAllowPause(false)
    setCustomAddress(false)
    setCustomSearchAddress(false)
    if (!settings) return
    const m = settings.model
    const s = settings.search
    setModelEnabled(Boolean(m?.enabled))
    setModelProvider(m?.provider || 'deepseek')
    setDeepseekModel(m?.name || m?.model || 'deepseek-flash')
    setCustomModelName(m?.name || m?.model || '')
    setModelUrl(m?.base_url || '')
    setModelKey('')
    setClearModelKey(false)
    setDetectionMode(m?.detection_mode || 'fast')
    setEffort(m?.reasoning_effort || 'default')
    setTokenMode(typeof m?.max_tokens === 'number' ? 'custom' : 'auto')
    setMaxTokens(typeof m?.max_tokens === 'number' ? m.max_tokens : 32768)
    setTokenParameter(m?.token_parameter || 'auto')
    setTimeoutSec(m?.timeout_seconds || 180)
    setJsonMode(m?.json_mode ?? true)
    setThinking(m?.thinking === 'enabled')

    setSearchEnabled(Boolean(s?.enabled))
    setSearchProvider(s?.provider || 'deepseek')
    setSearchUrl(s?.base_url ?? searchOption(s?.provider || 'deepseek')?.defaultUrl ?? '')
    setDraftSearchAddresses({})
    resetSearchTest()
    setSearchSharedKey(s?.use_model_key ?? s?.shared_key ?? true)
    setSearchKey('')
    setClearSearchKey(false)
  }, [check.identity])

  // A shared search credential can change when editing the model form.
  // Do not display a previous connection result for that new configuration.
  useEffect(() => {
    resetSearchTest()
  }, [modelProvider, modelUrl, modelKey, clearModelKey])

  const resetKeyDraft = () => {
    setModelKey('')
    setClearModelKey(false)
    setModelTestMsg('')
  }

  const handleProfileChange = (id: string) => {
    const profile = profiles.get(id)
    if (id && !profile) return
    setCustomModelName(profile?.name || profile?.model || '')
    setModelUrl(profile?.base_url || '')
    resetKeyDraft()
  }

  const changeSearchAddress = (next: string) => {
    const nextDestination = searchRequestAddress(searchProvider, next)
    if (!nextDestination || credentialAddress(searchProvider, next) !== searchAddress ||
        nextDestination !== searchDestination) {
      setSearchKey('')
      setClearSearchKey(false)
      setSearchSharedKey(false)
      resetSearchTest()
    }
    setSearchUrl(next)
  }

  const changeSearchProvider = (provider: string) => {
    if (!searchOption(provider)) return
    setCustomSearchAddress(false)
    const previousAddress = provider === search?.provider ? search.base_url : settings?.search_addresses?.[provider]
    const restoredAddress = draftSearchAddresses[provider] ?? previousAddress
    const nextUrl = restoredAddress ?? (onboarding || isDefaultSearchAddress(searchUrl) ? searchOption(provider)?.defaultUrl : searchUrl)
    setDraftSearchAddresses((addresses) => ({ ...addresses, [searchProvider]: searchUrl }))
    setSearchProvider(provider)
    setSearchUrl(nextUrl || '')
    setSearchSharedKey(false)
    setSearchKey('')
    setClearSearchKey(false)
    resetSearchTest()
  }

  const buildPayload = () => ({
    revision: settings?.revision ?? 0,
    keep_original_caf: Boolean(settings?.keep_original_caf),
    model: {
      enabled: modelEnabled,
      provider: modelProvider,
      name: modelProvider === 'deepseek' ? deepseekModel : customModelName.trim(),
      base_url: modelUrl.trim(),
      api_key: modelKey.trim() || null,
      clear_api_key: clearModelKey,
      detection_mode: detectionMode,
      reasoning_effort: effort,
      max_tokens: tokenMode === 'custom' ? Number(maxTokens) || 32768 : null,
      token_parameter: tokenParameter,
      timeout_seconds: Number(timeoutSec) || 180,
      json_mode: jsonMode,
      thinking: thinking ? 'enabled' : 'disabled',
    },
    search: {
      enabled: searchEnabled && Boolean(selectedSearchOption),
      provider: searchProvider,
      base_url: searchUrl.trim(),
      use_model_key: useSharedKey,
      api_key: searchKey.trim() || null,
      clear_api_key: clearSearchKey,
    },
  })

  const modelAddress = checkedAddress(modelUrl)
  const modelPreset = modelProvider === 'deepseek' && modelAddress === 'https://api.deepseek.com' && !customAddress
  const hasModelName = modelProvider === 'deepseek' ? deepseekModel : customModelName.trim()
  const modelReady = Boolean(modelAddress && hasModelName && (isLoopback(modelAddress) || modelKey.trim() || modelKeySaved))
  const savedShared = Boolean(search?.use_model_key ?? search?.shared_key)
  const stillShareable = modelProvider === 'deepseek' && search?.provider === 'deepseek' &&
    credentialAddress(modelProvider, modelUrl) === credentialAddress('deepseek', search.base_url)
  const pauseShared = savedShared && Boolean(search?.enabled) && (!stillShareable || Boolean(modelKey.trim()))
  const needsPauseConsent = pauseShared && Boolean(search?.effective_key_configured ?? model?.api_key_configured)
  const resetModelCheck = () => {
    setAllowPause(false)
    setShowSearch(false)
    check.reset('model')
  }

  const retryLimit = <div className="space-y-2">
    <p>已连续失败两次，暂停测试。可调整配置后再试，或跳过智能功能，先用本地转写。</p>
    {props.onShowReport && <button type="button" className="mac-btn-secondary" onClick={props.onShowReport}>预览脱敏报告</button>}
  </div>

  function testAndSave(kind: 'model' | 'search') {
    if (!editable || !settings || check.busy || !onboarding) return
    const snapshot = buildPayload()
    if (kind === 'model') {
      if (!modelReady || (needsPauseConsent && !allowPause)) return
      snapshot.model.enabled = true
      // SettingsUpdate writes both services. Never include an untested search draft.
      snapshot.search = {
        provider: search?.provider || 'deepseek',
        base_url: search?.base_url ?? searchOption(search?.provider || 'deepseek')?.defaultUrl ?? '',
        enabled: Boolean(search?.enabled) && !pauseShared,
        use_model_key: savedShared && stillShareable,
        api_key: null,
        clear_api_key: false,
      }
    } else {
      if (!check.verified || !canTestSearch || !model?.enabled) return
      snapshot.search.enabled = true
      if (useSharedKey) snapshot.search.api_key = null
    }
    void check.run(kind, snapshot)
  }

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault()
    if (onboarding || !editable || !settings || saving || !selectedSearchOption || !searchDestination) return
    setSaving(true)
    setSaveMsg('')
    try {
      const res = await api<ServiceSettingsResponse>('/live/v2/settings', {
        method: 'PUT',
        body: buildPayload(),
      })
      onSettingsUpdated(res)
      setSaveMsg('模型与搜索设置已保存，对新任务生效。')
    } catch (err) {
      setSaveMsg(err instanceof Error ? err.message : '保存失败')
    } finally {
      setSaving(false)
    }
  }

  const runTest = async (kind: 'model' | 'search') => {
    if (kind === 'search' && (!editable || !canTestSearch || testingSearch)) return
    const generation = searchTestGeneration.current
    if (kind === 'model') {
      setTestingModel(true)
      setModelTestMsg('正在测试文字模型连接…')
    } else {
      setTestingSearch(true)
      setSearchTestWarning(false)
      setSearchTestMsg('正在测试搜索服务连接…')
    }
    try {
      const res = await api<{ ok: boolean; message?: string; elapsed_ms?: number; warning?: string | boolean; source_count?: number }>(
        `/live/v2/settings/test/${kind}`,
        { method: 'POST', body: buildPayload() },
      )
      const msg = `${res.ok ? '连接正常' : '测试失败'}${res.message ? ` · ${res.message}` : ''}${res.elapsed_ms ? ` (${res.elapsed_ms} ms)` : ''}`
      if (kind === 'model') setModelTestMsg(msg)
      else if (generation === searchTestGeneration.current) {
        const warning = res.ok && (Boolean(res.warning) || res.source_count === 0)
        setSearchTestWarning(warning)
        const warningDetails = typeof res.warning === 'string' ? res.warning : res.message
        setSearchTestMsg(warning
          ? `已连通，但没有可引用正文。${warningDetails ? ` · ${warningDetails}` : ''}`
          : msg)
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : '连接测试失败'
      if (kind === 'model') setModelTestMsg(msg)
      else if (generation === searchTestGeneration.current) setSearchTestMsg(msg)
    } finally {
      if (kind === 'model') setTestingModel(false)
      else setTestingSearch(false)
    }
  }

  return (
    <form id="service-settings-form" onSubmit={handleSave} className="space-y-5">
      {/* Text Model Card */}
      <fieldset disabled={onboarding && (!editable || !!check.busy)} onChangeCapture={onboarding ? resetModelCheck : undefined}
        className="min-w-0 rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-4">
        <div className="flex items-center justify-between gap-2">
          <div>
            <h2 className="text-[15px] font-semibold text-[var(--text)]">文字模型</h2>
            <p className="text-[12.5px] text-[var(--muted)]">识别问题、整理参考回答、生成会议纪要。</p>
          </div>
          <span
            className={`rounded-full px-2.5 py-0.5 text-[11.5px] font-medium ${
              modelEnabledNow
                ? 'bg-[var(--success-bg)] text-[var(--success)]'
                : 'bg-[var(--panel)] text-[var(--muted)]'
            }`}
          >
            {modelEnabledNow ? '已启用' : model?.enabled ? '待填密钥' : '未启用'}
          </span>
        </div>

        {!onboarding && <label className="flex items-center gap-2.5 text-[13.5px] font-medium text-[var(--text)] cursor-pointer">
          <input
            id="service-model-enabled"
            type="checkbox"
            className="mac-checkbox"
            disabled={!editable}
            checked={modelEnabled}
            onChange={(e) => setModelEnabled(e.target.checked)}
          />
          启用文字模型
        </label>}

        {!onboarding && isOwner && post && (post.recipient || post.configured) && <div>
          <label className="flex items-center gap-2.5 text-[13.5px] font-medium text-[var(--text)] cursor-pointer">
            <input type="checkbox" className="mac-checkbox" checked={Boolean(post.recipient && (post.enabled || post.suggested))}
              disabled={saving || !post.recipient} onChange={e => void changePost(e.target.checked)} />
            会后自动生成纪要
          </label>
          <p className="mt-1 pl-6 text-[12px] leading-relaxed text-[var(--muted)] break-words">
            {post.changed && '文字模型已变更，自动生成已暂停。'}
            {!post.configured && post.suggested && '首次开会时保存此选择。'}
            {post.recipient ? <>开启后，新会议结束时将全部转写（含会中仅本机的发言）发送给 {post.name} · {post.base_url}。
              生成纪要不发送录音和个人手记。关闭立即生效，已发内容无法撤回。</> : '请先启用文字模型。'}
          </p>
          {postError && <p role="alert" className="pl-6 text-xs text-[var(--danger)]">{postError}</p>}
        </div>}

        <div className="grid grid-cols-1 md:grid-cols-2 gap-3.5">
          <div className="space-y-1">
            <label htmlFor="service-model-provider" className="text-[12.5px] text-[var(--body-ink)]">
              接口类型
            </label>
            <select
              id="service-model-provider"
              disabled={!editable}
              value={modelProvider}
              onChange={(e) => {
                setModelProvider(e.target.value)
                if (onboarding) {
                  setCustomAddress(false)
                  const restore = model?.provider === e.target.value
                  setModelUrl(restore ? model?.base_url || '' : e.target.value === 'deepseek' ? 'https://api.deepseek.com' : '')
                  setCustomModelName(restore ? model?.name || model?.model || '' : '')
                  setDeepseekModel(restore ? model?.name || model?.model || 'deepseek-flash' : 'deepseek-flash')
                }
                resetKeyDraft()
                setSearchSharedKey(false)
              }}
              className="vera-select w-full"
            >
              <option value="deepseek">DeepSeek（推荐）</option>
              <option value="openai_compatible">OpenAI / 兼容接口</option>
            </select>
          </div>

          {modelProvider === 'deepseek' ? (
            <div className="space-y-1">
              <label htmlFor="service-deepseek-model" className="text-[12.5px] text-[var(--body-ink)]">
                模型名称
              </label>
              <select
                id="service-deepseek-model"
                disabled={!editable}
                value={deepseekModel}
                onChange={(e) => setDeepseekModel(e.target.value)}
                className="vera-select w-full"
              >
                <option value="deepseek-flash">Flash</option>
                <option value="deepseek-v4-pro">Pro</option>
                {onboarding && !['deepseek-flash', 'deepseek-v4-pro'].includes(deepseekModel) &&
                  <option value={deepseekModel}>{deepseekModel}</option>}
              </select>
            </div>
          ) : (
            <>
              {profiles.size > 0 && (
                <div className="space-y-1">
                  <label htmlFor="service-model-profile" className="text-[12.5px] text-[var(--body-ink)]">
                    已保存的兼容接口
                  </label>
                  <select
                    id="service-model-profile"
                    disabled={!editable}
                    value={selectedProfile ? profileId : ''}
                    onChange={(e) => handleProfileChange(e.target.value)}
                    className="vera-select w-full"
                  >
                    <option value="">新建配置</option>
                    {Array.from(profiles, ([id, profile]) => (
                      <option key={id} value={id}>
                        {profile.name || profile.model} · {profile.base_url}
                      </option>
                    ))}
                  </select>
                </div>
              )}
              <div className="space-y-1">
                <label htmlFor="service-model-name" className="text-[12.5px] text-[var(--body-ink)]">
                  模型名称
                </label>
                <input
                  id="service-model-name"
                  disabled={!editable}
                  value={customModelName}
                  onChange={(e) => setCustomModelName(e.target.value)}
                  placeholder="填写服务商提供的模型 ID"
                  className="vera-field"
                />
              </div>
            </>
          )}

          <div className="space-y-1 md:col-span-2">
            <label htmlFor="service-model-url" className="text-[12.5px] text-[var(--body-ink)]">
              接口地址（Base URL）
            </label>
            <input
              id="service-model-url"
              readOnly={onboarding && modelPreset}
              type="url"
              required
              disabled={!editable}
              value={modelUrl}
              onChange={(e) => {
                setModelUrl(e.target.value)
                resetKeyDraft()
              }}
              placeholder="https://api.deepseek.com/v1"
              className="vera-field"
            />
            {onboarding && modelProvider === 'deepseek' && <button type="button"
              className="text-[12px] text-[var(--accent)] hover:underline"
              onClick={() => {
                if (modelPreset) setCustomAddress(true)
                else {
                  setCustomAddress(false)
                  setModelUrl('https://api.deepseek.com')
                  resetKeyDraft()
                  resetModelCheck()
                }
              }}>{modelPreset ? '自定义接口地址' : '使用 DeepSeek 默认地址'}</button>}
          </div>
        </div>

        {onboarding ? <DraftKey kind="model" key={JSON.stringify([settings?.revision, modelProvider, modelUrl, hasModelName, editable, check.busy])}
          saved={Boolean(modelKeySaved)} value={modelKey}
          change={next => { resetModelCheck(); setModelKey(next) }} /> : <div className="space-y-1">
          <div className="flex items-center justify-between text-[12.5px]">
            <label htmlFor="service-model-key" className="text-[var(--body-ink)]">
              API Key{' '}
              <span className="text-[var(--muted)]">
                ({keyStatus})
              </span>
            </label>
            {modelKeySaved && (
              <button
                type="button"
                disabled={!editable || clearModelKey}
                onClick={() => {
                  setClearModelKey(true)
                  setModelKey('')
                }}
                className="text-[12px] text-[var(--danger)] hover:underline disabled:opacity-40"
              >
                清除已存密钥
              </button>
            )}
          </div>
          <input
            id="service-model-key"
            type="password"
            disabled={!editable}
            value={modelKey}
            onChange={(e) => {
              setModelKey(e.target.value)
              setClearModelKey(false)
            }}
            placeholder={modelKeySaved && !clearModelKey ? '留空保留密钥' : '填写密钥'}
            className="vera-field"
          />
        </div>}

        <div className="space-y-1">
          <label htmlFor="service-model-detection" className="block text-[12.5px] text-[var(--body-ink)]">
            问题识别模式
          </label>
          <select
            id="service-model-detection"
            disabled={!editable}
            value={detectionMode}
            onChange={(e) => setDetectionMode(e.target.value)}
            className="vera-select w-full max-w-xs"
          >
            <option value="fast">快速识别（推荐）</option>
            <option value="inherit">沿用回答配置</option>
          </select>
        </div>

        <details className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/55 p-3.5 text-[12.5px]">
          <summary className="cursor-pointer font-medium text-[var(--body-ink)] select-none">
            高级设置（推理强度 / 生成额度 / 超时）
          </summary>
          <div className="mt-3 grid grid-cols-1 md:grid-cols-2 gap-3">
            <div className="space-y-1">
              <label htmlFor="service-model-effort" className="text-[var(--muted)]">推理强度</label>
              <select
                id="service-model-effort"
                disabled={!editable}
                value={effort}
                onChange={(e) => setEffort(e.target.value)}
                className="vera-select w-full"
              >
                {['default', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'].map((opt) => (
                  <option key={opt} value={opt}>
                    {opt === 'default' ? '服务商默认' : opt}
                  </option>
                ))}
              </select>
            </div>
            <div className="space-y-1">
              <label htmlFor="service-model-token-mode" className="text-[var(--muted)]">生成额度</label>
              <select
                id="service-model-token-mode"
                disabled={!editable}
                value={tokenMode}
                onChange={(e) => setTokenMode(e.target.value === 'custom' ? 'custom' : 'auto')}
                className="vera-select w-full"
              >
                <option value="auto">自动（推荐）</option>
                <option value="custom">自定义</option>
              </select>
            </div>
            {tokenMode === 'custom' && (
              <div className="space-y-1">
                <label htmlFor="service-model-tokens" className="text-[var(--muted)]">单次上限 (token)</label>
                <input
                  id="service-model-tokens"
                  type="number"
                  min={256}
                  max={65536}
                  disabled={!editable}
                  value={maxTokens}
                  onChange={(e) => setMaxTokens(Number(e.target.value))}
                  className="vera-field"
                />
              </div>
            )}
            <div className="space-y-1">
              <label htmlFor="service-model-token-param" className="text-[var(--muted)]">输出上限参数</label>
              <select
                id="service-model-token-param"
                disabled={!editable}
                value={tokenParameter}
                onChange={(e) => setTokenParameter(e.target.value)}
                className="vera-select w-full"
              >
                <option value="auto">自动（推荐）</option>
                <option value="max_tokens">max_tokens</option>
                <option value="max_completion_tokens">max_completion_tokens</option>
              </select>
            </div>
            <div className="space-y-1">
              <label htmlFor="service-model-timeout" className="text-[var(--muted)]">等待时限（秒）</label>
              <input
                id="service-model-timeout"
                type="number"
                min={15}
                max={600}
                disabled={!editable}
                value={timeoutSec}
                onChange={(e) => setTimeoutSec(Number(e.target.value))}
                className="vera-field"
              />
            </div>
          </div>
          <div className="mt-3 flex flex-wrap gap-4">
            <label className="flex items-center gap-2.5 cursor-pointer">
              <input type="checkbox" className="mac-checkbox" disabled={!editable} checked={jsonMode} onChange={(e) => setJsonMode(e.target.checked)} />
              使用 JSON 输出格式
            </label>
            {modelProvider === 'deepseek' && (
              <label className="flex items-center gap-2.5 cursor-pointer">
                <input type="checkbox" className="mac-checkbox" disabled={!editable} checked={thinking} onChange={(e) => setThinking(e.target.checked)} />
                启用 DeepSeek 思考模式
              </label>
            )}
          </div>
        </details>

        {onboarding ? <div className="space-y-2 break-words text-[12.5px] text-[var(--body-ink)]">
          {modelAddress ? <p>文字测试接收地址：{modelAddress}/chat/completions</p>
            : <p>请填写有效的 HTTPS 地址。本机服务也可以使用 HTTP。</p>}
          {modelAddress && !modelReady && <p>请先填写模型名称和此地址的密钥。本机免密服务可留空密钥。</p>}
          <p>只发送固定短句，要求返回 {'{"ok":true}'}，可能计费。测试通过后启用并保存，不会发送会议内容或授权会议使用。</p>
          {needsPauseConsent ? <label className="flex items-center gap-2">
            <input type="checkbox" className="mac-checkbox" checked={allowPause} onChange={e => setAllowPause(e.target.checked)} />
            同意在模型保存成功后暂停共用密钥的搜索，单独测试并保存后再启用。
          </label> : pauseShared && <p>搜索暂不开启，单独测试并保存后才启用。</p>}
          {check.failures.model >= 2 ? retryLimit : <button type="button" disabled={!editable || !modelReady || !!check.busy || check.needsReload || (needsPauseConsent && !allowPause)}
            className="mac-btn-primary" onClick={() => testAndSave('model')}>
            {check.busy === 'model' ? check.saving ? '正在保存…' : '正在测试…' : '测试并保存文字模型'}
          </button>}
          <p role="status">{check.messages.model}</p>
        </div> : <div className="flex flex-wrap items-center gap-3">
          <button
            type="button"
            disabled={!editable || testingModel}
            onClick={() => void runTest('model')}
            className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px]"
          >
            {testingModel ? '测试中…' : '测试模型连接'}
          </button>
          <span role="status" className="text-[12.5px] text-[var(--body-ink)]">
            {modelTestMsg}
          </span>
        </div>}
      </fieldset>

      {check.busy === 'model' && !check.saving && <button type="button" className="mac-btn-secondary" onClick={check.cancel}>停止等待</button>}
      {/* Search Service Card */}
      {onboarding && check.verified && <button type="button" className="mac-btn-secondary"
        aria-expanded={showSearch} disabled={!!check.busy}
        onClick={() => setShowSearch(!showSearch)}>{showSearch ? '收起网页查证' : '配置网页查证（可选）'}</button>}
      {(!onboarding || (check.verified && showSearch)) &&
      <fieldset disabled={onboarding && (!editable || !!check.busy)} onChangeCapture={onboarding ? () => check.reset('search') : undefined}
        className="min-w-0 rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-4">
        <div className="flex items-center justify-between gap-2">
          <div>
            <h2 className="text-[15px] font-semibold text-[var(--text)]">搜索服务</h2>
            <p className="text-[12.5px] text-[var(--muted)]">查找网页来源和可引用的正文。</p>
          </div>
          <span
            className={`rounded-full px-2.5 py-0.5 text-[11.5px] font-medium ${
              searchEnabledNow
                ? 'bg-[var(--success-bg)] text-[var(--success)]'
                : 'bg-[var(--panel)] text-[var(--muted)]'
            }`}
          >
            {searchEnabledNow ? '已启用' : search?.enabled ? '待填密钥' : '未启用'}
          </span>
        </div>

        {!onboarding && settings?.warning && <p role="alert" className="text-[12.5px] text-[var(--warning)]">{settings.warning}</p>}
        {!onboarding && <label className="flex items-center gap-2.5 text-[13.5px] font-medium text-[var(--text)] cursor-pointer">
          <input
            id="service-search-enabled"
            type="checkbox"
            className="mac-checkbox"
            disabled={!editable || !selectedSearchOption}
            checked={searchEnabled && Boolean(selectedSearchOption)}
            onChange={(e) => { setSearchEnabled(e.target.checked); resetSearchTest() }}
          />
          启用网页搜索
        </label>}

        <div className="grid grid-cols-1 md:grid-cols-2 gap-3.5">
          <div className="space-y-1">
            <label htmlFor="service-search-provider" className="text-[12.5px] text-[var(--body-ink)]">
              服务商
            </label>
            <select
              id="service-search-provider"
              disabled={!editable}
              value={searchProvider}
              onChange={(e) => changeSearchProvider(e.target.value)}
              className="vera-select w-full"
            >
              {!selectedSearchOption && <option value={searchProvider} disabled>不支持的搜索服务（请选择）</option>}
              {SEARCH_PROVIDER_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>{option.label}</option>
              ))}
            </select>
          </div>
          <div className="space-y-1">
            <label htmlFor="service-search-url" className="text-[12.5px] text-[var(--body-ink)]">
              搜索服务地址
            </label>
            <input
              aria-describedby="service-search-destination" aria-invalid={!searchDestination}
              id="service-search-url"
              readOnly={searchPreset}
              type="url"
              required
              disabled={!editable}
              value={searchUrl}
              onChange={(e) => changeSearchAddress(e.target.value)}
              placeholder="填写服务商提供的地址"
              className="vera-field"
            />
          </div>
        </div>

        <p className="text-[12px] text-[var(--muted)]">{selectedSearchOption?.hint || '此版本不支持当前搜索服务，请选择受支持的服务。'}</p>
        <div id="service-search-destination" className="space-y-1 break-words text-[12px] text-[var(--muted)]">
          {searchDestination ? <>
            {selectedSearchOption && credentialAddress(searchProvider, searchDestination) !== credentialAddress(searchProvider, searchRequestAddress(searchProvider, selectedSearchOption.defaultUrl)) &&
              <p>此草稿正在使用自定义地址。请在测试或保存前核对接收地址。</p>}
            <p>检索词接收地址：{searchDestination}</p>
            {searchFetchDestination && <p>网页 URL 接收地址：{searchFetchDestination}</p>}
          </> : <p>{searchUrl.trim() ? '地址无效。请使用 HTTPS 地址；本机服务也可以使用 HTTP。' : '尚未设置搜索服务地址。'}不会按此草稿发送搜索请求，已保存的设置不变。</p>}
          {selectedSearchOption && searchUrl !== selectedSearchOption.defaultUrl && <p>默认地址：{selectedSearchOption.defaultUrl}。使用默认地址只会填写草稿，不会测试或保存。</p>}
          {selectedSearchOption && <button type="button"
            disabled={!editable || (!onboarding && searchUrl === selectedSearchOption.defaultUrl)}
            onClick={() => {
              if (searchPreset) {
                setCustomSearchAddress(true)
                return
              }
              setCustomSearchAddress(false)
              if (onboarding) check.reset('search')
              changeSearchAddress(selectedSearchOption.defaultUrl)
            }}
            className="text-[var(--accent)] hover:underline disabled:opacity-50">{searchPreset ? '自定义搜索地址' : '使用该服务商默认地址'}</button>}
        </div>

        {searchProvider === 'deepseek' && (
          <label className="flex items-center gap-2.5 text-[13px] text-[var(--body-ink)] cursor-pointer">
            <input
              type="checkbox"
              className="mac-checkbox"
              disabled={!editable || !canShareKey}
              checked={useSharedKey}
              onChange={(e) => {
                if (onboarding) setSearchKey('')
                setSearchSharedKey(e.target.checked)
                resetSearchTest()
              }}
            />
            复用文字模型的 DeepSeek 密钥
          </label>
        )}

        {!useSharedKey && (onboarding ? <DraftKey kind="search" key={JSON.stringify([settings?.revision, searchProvider, searchUrl, check.busy])}
          saved={searchKeySaved} value={searchKey}
          change={next => { check.reset('search'); setSearchKey(next) }} /> :
          <div className="space-y-1">
            <div className="flex items-center justify-between text-[12.5px]">
              <label htmlFor="service-search-key" className="text-[var(--body-ink)]">
                API Key{' '}
                <span className="text-[var(--muted)]">
                  ({clearSearchKey ? '将清除' : searchKey.trim() ? '已填入，待保存' : searchKeySaved ? '已保存' : '未配置'})
                </span>
              </label>
              {searchKeySaved && (
                <button
                  type="button"
                  disabled={!editable || clearSearchKey}
                  onClick={() => {
                    setClearSearchKey(true)
                    setSearchKey('')
                    resetSearchTest()
                  }}
                  className="text-[12px] text-[var(--danger)] hover:underline disabled:opacity-40"
                >
                  清除已存密钥
                </button>
              )}
            </div>
            <input
              id="service-search-key"
              type="password"
              disabled={!editable}
              value={searchKey}
              onChange={(e) => {
                setSearchKey(e.target.value)
                setClearSearchKey(false)
                resetSearchTest()
              }}
              placeholder={searchKeySaved && !clearSearchKey ? '留空保留密钥' : '填写搜索服务密钥'}
              className="vera-field"
            />
            {searchProvider !== search?.provider && <p className="text-[12px] text-[var(--muted)]">切换服务商后需重新填写独立密钥，旧密钥不会转移。</p>}
          </div>
        )}

        {onboarding ? <div className="space-y-2 text-[12.5px] text-[var(--body-ink)]">
          <p>只检索固定公开词「Python official documentation」，不含会议内容，可能计费。取得可引用原文后启用并保存，会议检索另行授权。</p>
          {check.failures.search >= 2 ? retryLimit : <button type="button" className="mac-btn-primary"
            disabled={!editable || !canTestSearch || !!check.busy || check.needsReload}
            onClick={() => testAndSave('search')}>
            {check.busy === 'search' ? check.saving ? '正在保存…' : '正在测试…' : '测试并保存搜索服务'}
          </button>}
          <p role="status">{check.messages.search}</p>
        </div> : <div className="flex flex-wrap items-center gap-3">
          <button
            type="button"
            disabled={!editable || !canTestSearch || testingSearch}
            onClick={() => void runTest('search')}
            className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px]"
          >
            {testingSearch ? '测试中…' : '测试搜索连接'}
          </button>
          <span role="status" className={`text-[12.5px] ${searchTestWarning ? 'text-[var(--warning)]' : 'text-[var(--body-ink)]'}`}>
            {searchTestMsg}
          </span>
        </div>}
        {searchDestination && !searchCredentialReady && <p className="text-[12px] text-[var(--muted)]">请先为此地址配置密钥，再测试连接。</p>}
        {!onboarding && <p className="text-[12px] text-[var(--muted)]">测试会发送固定公开检索词，不包含会议内容，可能产生服务费用。</p>}
      </fieldset>}
      {check.busy === 'search' && !check.saving && <button type="button" className="mac-btn-secondary" onClick={check.cancel}>停止等待</button>}

      {onboarding ? <div className="flex flex-wrap items-center gap-2 text-[12.5px] text-[var(--muted)]">
        {settings?.warning && <p role="alert">{settings.warning}</p>}
        {!editable && <p>{settings ? '仅工作区所有者可修改服务设置。' : '未载入设置，可重新载入或跳过。'}</p>}
        {check.needsReload && <p>请重新载入并核对已保存的服务，再进行下一次测试。</p>}
        {editable && settings && !check.needsReload && <p className="break-all">
          当前网页查证{searchEnabledNow && search ? `已启用（${search.provider}，${search.base_url || '默认地址'}）` : '未启用'}。
        </p>}
        <button type="button" disabled={!!check.busy} className="mac-btn-secondary"
          onClick={() => void check.reload(onReload)}>重新载入</button>
      </div> : <div className="flex items-center justify-between gap-3">
        <p role="status" className="text-[12.5px] text-[var(--body-ink)]">
          {saveMsg}
        </p>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void onReload()}
            className="mac-btn-secondary"
          >
            重新载入
          </button>
          <button
            type="submit"
            disabled={!editable || saving || !selectedSearchOption || !searchDestination}
            className="mac-btn-primary"
          >
            {saving ? '保存中…' : '保存模型与搜索设置'}
          </button>
        </div>
      </div>}
    </form>
  )
}
