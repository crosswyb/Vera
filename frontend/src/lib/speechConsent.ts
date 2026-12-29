import type { ServiceSettingsResponse, SpeechAuthorizationInfo } from './types'
import { isLocalSpeechProvider, SPEECH_PROVIDER_LABELS, SPEECH_SOURCE_LABELS } from './format'

export interface SpeechUploadScope {
  provider: string
  kind: 'live' | 'file'
  sources: string[]
  destination: string
  revision: number
  leaseRevision: number
  requiresConsent: boolean
  customHotwords: string[]
  customHotwordCount: number
  hotwordDestination: string
  hotwordDisclosure: string
  signature: string
  summary: string
}

const DASHSCOPE_VOCABULARY_PATH = '/api/v1/services/audio/asr/customization'

function resolveDashScopeVocabularyDestination(
  speech: ServiceSettingsResponse['speech'] | undefined,
  liveDestination: string,
): string {
  const explicit = speech?.providers?.dashscope?.destinations?.vocabulary?.trim()
  if (explicit) return explicit
  const rawBase = speech?.providers?.dashscope?.base_url?.trim()
  if (rawBase) {
    return `${rawBase.replace(/\/+$/, '')}${DASHSCOPE_VOCABULARY_PATH}`
  }
  if (liveDestination) {
    try {
      const parsed = new URL(liveDestination)
      const protocol =
        parsed.protocol === 'ws:'
          ? 'http:'
          : parsed.protocol === 'wss:'
            ? 'https:'
            : parsed.protocol
      if (protocol === 'https:' || protocol === 'http:') {
        return `${protocol}//${parsed.host}${DASHSCOPE_VOCABULARY_PATH}`
      }
    } catch {
      // ignore malformed URL
    }
  }
  return ''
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
  const scopedLease = speech?.lease_revisions?.[provider]?.[kind]
  const leaseRevision =
    typeof scopedLease === 'number'
      ? scopedLease
      : typeof speech?.revision === 'number'
        ? speech.revision
        : revision
  const normalizedSources = [...new Set(sources)].sort()
  const syncsCustomHotwords =
    provider === 'dashscope' &&
    kind === 'live' &&
    !speech?.providers?.dashscope?.vocabulary_id
  const customHotwords = syncsCustomHotwords ? [...(speech?.custom_hotwords ?? [])] : []
  const customHotwordCount = customHotwords.length
  const hotwordDestination =
    customHotwordCount > 0 ? resolveDashScopeVocabularyDestination(speech, destination) : ''
  const hotwordDisclosure =
    customHotwordCount > 0
      ? `同时同步已配置的 ${customHotwordCount} 个常驻热词用于本场云端识别（不含业务记忆），热词定制接口地址：`
      : ''
  const signature = JSON.stringify(
    customHotwordCount > 0
      ? {
          provider,
          kind,
          sources: normalizedSources,
          destination,
          customHotwords,
          hotwordDestination,
        }
      : {
          provider,
          kind,
          sources: normalizedSources,
          destination,
        },
  )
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
    leaseRevision,
    requiresConsent,
    customHotwords,
    customHotwordCount,
    hotwordDestination,
    hotwordDisclosure,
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

export function matchesAuthorizedSpeechScope(
  speechAuth: SpeechAuthorizationInfo | null | undefined,
  scope: SpeechUploadScope,
): boolean {
  if (!scope.requiresConsent) return true
  const isAuthorized =
    speechAuth?.state === 'authorized' || Boolean(speechAuth?.authorized && !speechAuth?.revoked)
  if (!isAuthorized) return false
  if (speechAuth?.provider !== scope.provider) return false
  if (speechAuth?.kind && speechAuth.kind !== scope.kind) return false
  if (scope.destination && speechAuth?.destination !== scope.destination) return false
  const authSources = [...new Set(speechAuth?.sources ?? [])].sort()
  if (
    authSources.length !== scope.sources.length ||
    !scope.sources.every((s, idx) => authSources[idx] === s)
  ) {
    return false
  }
  const authHotwords = speechAuth?.custom_hotwords ?? []
  if (
    authHotwords.length !== scope.customHotwords.length ||
    !scope.customHotwords.every((w, idx) => authHotwords[idx] === w)
  ) {
    return false
  }
  return (speechAuth?.vocabulary_destination ?? '') === scope.hotwordDestination
}

export function isAuthorizedSpeechRevisionValid(
  speechAuth: SpeechAuthorizationInfo | null | undefined,
  scope: SpeechUploadScope,
): boolean {
  if (!scope.requiresConsent) return true
  const grantedRev = speechAuth?.settings_revision
  if (typeof grantedRev !== 'number' || !Number.isFinite(grantedRev)) return false
  return grantedRev >= scope.leaseRevision && grantedRev <= scope.revision
}
