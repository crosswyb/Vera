import type { ServiceSettingsResponse } from './types'
import { isLocalSpeechProvider, SPEECH_PROVIDER_LABELS, SPEECH_SOURCE_LABELS } from './format'

export interface SpeechUploadScope {
  provider: string
  kind: 'live' | 'file'
  sources: string[]
  destination: string
  revision: number
  requiresConsent: boolean
  signature: string
  summary: string
}

export function computeSpeechUploadScope(
  settings: ServiceSettingsResponse | null | undefined,
  kind: 'live' | 'file',
  sources: string[],
  overrideProvider?: string | null,
): SpeechUploadScope {
  const speech = settings?.speech
  const provider =
    overrideProvider ||
    (kind === 'live' ? speech?.live_provider : speech?.file_provider) ||
    'apple_local'
  const isLocal = isLocalSpeechProvider(provider)
  const requiresConsent = !isLocal
  const destination = isLocal
    ? ''
    : speech?.providers?.[provider]?.destinations?.[kind] ||
      (provider === 'deepseek'
        ? 'https://api.deepseek.com/v1/tools/asr'
        : speech?.providers?.[provider]?.base_url || '')
  const revision = typeof settings?.revision === 'number' ? settings.revision : 0
  const normalizedSources = [...new Set(sources)].sort()
  const signature = JSON.stringify({
    provider,
    kind,
    sources: normalizedSources,
    destination,
  })
  const SOURCE_ORDER: Record<string, number> = { system: 0, microphone: 1, both: 2, file: 3 }
  const displaySources = [...normalizedSources].sort(
    (a, b) => (SOURCE_ORDER[a] ?? 99) - (SOURCE_ORDER[b] ?? 99) || a.localeCompare(b),
  )
  const providerLabel = SPEECH_PROVIDER_LABELS[provider] || provider
  const sourceText = displaySources.map((s) => SPEECH_SOURCE_LABELS[s] || s).join('＋')
  const summary = requiresConsent
    ? `将把「${sourceText}」上传至 ${providerLabel}${destination ? `（${destination}）` : ''} 进行${kind === 'live' ? '实时转写' : '音频转写'}。`
    : provider === 'qwen_local'
      ? '当前使用 Qwen3-ASR，音频全程在本机离线处理，不上传外部服务。'
      : '当前使用 Apple 中文识别，音频全程在本机处理，不上传外部服务。'

  return {
    provider,
    kind,
    sources: normalizedSources,
    destination,
    revision,
    requiresConsent,
    signature,
    summary,
  }
}

export function hasSpeechScopeChanged(
  previous: SpeechUploadScope | null,
  current: SpeechUploadScope,
): boolean {
  if (!previous) return false
  return previous.signature !== current.signature
}
