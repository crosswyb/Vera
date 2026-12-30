import type {
  AudioSourceKind,
  DensityPreference,
  LayoutPreference,
  NativeState,
  ThemePreference,
} from './types'

export type NativeAction =
  | 'startReadinessProbe'
  | 'cancelReadinessProbe'
  | 'clearReadinessResult'
  | 'refreshReadiness'
  | 'openSoundSettings'
  | 'requestState'
  | 'workbenchConnected'
  | 'workbenchConnectionFailed'
  | 'reloadWorkbench'
  | 'reconnectBackend'
  | 'copyDiagnostics'
  | 'checkForUpdates'
  | 'openUpdateRelease'
  | 'installUpdate'
  | 'refreshSpeechSettings'
  | 'speechTest'
  | 'cancelSpeechTest'
  | 'revokeSpeech'
  | 'switchToLocalOnly'
  | 'reverifyLocalOnly'
  | 'resumeFromLocalOnly'
  | 'setThemePreference'
  | 'setLayoutPreference'
  | 'setDensityPreference'
  | 'setAudioSource'
  | 'openMicrophoneSettings'
  | 'openSystemAudioSettings'
  | 'chooseAudioFile'
  | 'useMeetingAudio'
  | 'discardAudioSelection'
  | 'saveDeletedOriginal'
  | 'importAudioFile'
  | 'resumeAudioImport'
  | 'retranscribeAudioFile'
  | 'playTranscriptSource'
  | 'stopTranscriptSource'
  | 'startCapture'
  | 'stopCapture'
  | 'endCapture'
  | 'retryRoutes'
  | 'resumeCloudRoute'
  | 'retryRecordingReview'
  | 'checkModel'
  | 'installModel'
  | 'checkQwenModel'
  | 'installQwenModel'
  | 'importCachedQwenModel'
  | 'cancelQwenDownload'
  | 'verifyQwenModel'
  | 'removeQwenModel'
  | 'checkSpeakerModels'
  | 'installSpeakerModels'
  | 'importCachedSpeakerModels'
  | 'cancelSpeakerModelsDownload'
  | 'removeSpeakerModels'
  | 'wakeSpeakerLocal'
  | 'syncLiveSpeakerSession'
  | 'saveMarkdown'
  | 'openConfiguration'
  | 'chooseObsidianVault'
  | 'openObsidianArtifact'
  | 'chooseOutputDirectory'
  | 'openOutput'
  | 'openMeetingAudio'

export interface NativeCommandPayload {
  action: NativeAction
  meetingId?: string
  vaultId?: string
  blockId?: string
  fileId?: string
  audioSource?: AudioSourceKind
  themePreference?: ThemePreference
  layoutPreference?: LayoutPreference
  densityPreference?: DensityPreference
  testId?: string
  segmentId?: string
  revision?: number
  requestId?: string
  expectedSpeechProvider?: string
  speechPurpose?: 'live' | 'file' | 'speaker'
  expectedSpeechRevision?: number
  filename?: string
  content?: string
  enabled?: boolean
  captureEpoch?: string
  notifyBackend?: boolean
  resumeCloudAudio?: boolean
}

const STANDARD_KEYS = new Set([
  'action',
  'meetingId',
  'fileId',
  'audioSource',
  'themePreference',
  'layoutPreference',
  'densityPreference',
  'testId',
])

const PLAY_SOURCE_KEYS = new Set(['action', 'meetingId', 'segmentId', 'revision', 'requestId'])
const DELETED_ORIGINAL_KEYS = new Set(['action', 'meetingId'])
const SAVE_MARKDOWN_KEYS = new Set(['action', 'requestId', 'meetingId', 'filename', 'content'])
const SYNC_SPEAKER_KEYS = new Set(['action', 'meetingId', 'enabled'])
const REQUEST_ID_KEYS = new Set(['action', 'requestId'])
const PROBE_KEYS = new Set(['action', 'requestId', 'audioSource', 'expectedSpeechProvider', 'speechPurpose'])
const MEETING_AUDIO_KEYS = new Set(['action', 'meetingId', 'fileId', 'requestId'])
const SPEECH_KEYS = ['action', 'meetingId', 'expectedSpeechProvider', 'expectedSpeechRevision']
const IMPORT_AUDIO_KEYS = new Set([...SPEECH_KEYS, 'fileId'])
const START_CAPTURE_KEYS = new Set([...SPEECH_KEYS, 'audioSource'])
const LOCAL_ONLY_SWITCH_KEYS = new Set(['action', 'meetingId', 'captureEpoch', 'notifyBackend'])
const RESUME_LOCAL_ONLY_KEYS = new Set(['action', 'meetingId', 'resumeCloudAudio'])

declare global {
  interface Window {
    __ZSJH_WORKBENCH_ACCESS__?: string
    __ZSJH_THEME_PREFERENCE__?: ThemePreference
    __ZSJH_LAYOUT_PREFERENCE__?: LayoutPreference
    __ZSJH_DENSITY_PREFERENCE__?: DensityPreference
    __ZSJH_NATIVE__?: NativeState
    webkit?: {
      messageHandlers?: {
        workbench?: {
          postMessage: (msg: Record<string, unknown>) => void
        }
      }
    }
  }
}

export function isNativeAvailable(): boolean {
  return Boolean(
    typeof window !== 'undefined' &&
      window.webkit?.messageHandlers?.workbench &&
      typeof window.webkit.messageHandlers.workbench.postMessage === 'function',
  )
}

export function sanitizeNativePayload(payload: NativeCommandPayload): Record<string, unknown> {
  const allowed = payload.action === 'chooseObsidianVault' ? new Set(['action'])
    : payload.action === 'openObsidianArtifact' ? new Set(['action', 'vaultId', 'fileId', 'blockId'])
    : payload.action === 'startReadinessProbe' ? PROBE_KEYS
    : ['chooseAudioFile', 'discardAudioSelection', 'cancelReadinessProbe', 'clearReadinessResult'].includes(payload.action) ? REQUEST_ID_KEYS
    : payload.action === 'useMeetingAudio' ? MEETING_AUDIO_KEYS
    : payload.action === 'importAudioFile' ? IMPORT_AUDIO_KEYS
    : payload.action === 'startCapture' ? START_CAPTURE_KEYS
    : payload.action === 'switchToLocalOnly' || payload.action === 'reverifyLocalOnly' ? LOCAL_ONLY_SWITCH_KEYS
    : payload.action === 'resumeFromLocalOnly' ? RESUME_LOCAL_ONLY_KEYS
    : payload.action === 'playTranscriptSource' ? PLAY_SOURCE_KEYS
    : payload.action === 'endCapture' ? new Set(['action', 'meetingId', 'requestId'])
    : payload.action === 'stopTranscriptSource' ? REQUEST_ID_KEYS
    : payload.action === 'saveDeletedOriginal' ? DELETED_ORIGINAL_KEYS
      : payload.action === 'saveMarkdown' ? SAVE_MARKDOWN_KEYS
        : payload.action === 'syncLiveSpeakerSession' ? SYNC_SPEAKER_KEYS : STANDARD_KEYS
  const cleaned: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(payload)) {
    if (v === undefined || v === null) continue
    if (!allowed.has(k)) continue
    cleaned[k] = v
  }
  if (Object.keys(cleaned).length > 5) {
    throw new Error(`DesktopHost message exceeds 5-key contract: ${payload.action}`)
  }
  return cleaned
}

export function postNative(payload: NativeCommandPayload): boolean {
  if (!isNativeAvailable()) return false
  const cleaned = sanitizeNativePayload(payload)
  window.webkit!.messageHandlers!.workbench!.postMessage(cleaned)
  return true
}

export function consumeDesktopBootstrapAccess(): { token: string; isDesktopBootstrap: boolean } {
  if (typeof window === 'undefined') return { token: '', isDesktopBootstrap: false }
  const injected = window.__ZSJH_WORKBENCH_ACCESS__
  if (typeof injected === 'string' && injected.length > 0) {
    try {
      delete window.__ZSJH_WORKBENCH_ACCESS__
    } catch {
      window.__ZSJH_WORKBENCH_ACCESS__ = undefined
    }
    return { token: injected, isDesktopBootstrap: true }
  }
  return { token: '', isDesktopBootstrap: isNativeAvailable() }
}

export function readInitialNativeState(): NativeState | null {
  if (typeof window === 'undefined') return null
  return window.__ZSJH_NATIVE__ ?? null
}

export function downloadMarkdownFile(filename: string, content: string): void {
  const safeName = filename.endsWith('.md') ? filename : `${filename}.md`
  const blob = new Blob([content], { type: 'text/markdown;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = safeName
  link.style.display = 'none'
  document.body.appendChild(link)
  link.click()
  window.setTimeout(() => {
    URL.revokeObjectURL(url)
    link.remove()
  }, 1500)
}

export interface MarkdownExportReceipt {
  status: 'saved' | 'cancelled' | 'failed' | 'browser_download'
  meetingId?: string
  filename?: string
  error?: string
}

let markdownReqSeq = 0

export function saveMarkdownFileWithReceipt(
  meetingId: string,
  filename: string,
  content: string,
  timeoutMs = 120_000,
): Promise<MarkdownExportReceipt> {
  const safeName = filename.endsWith('.md') ? filename : `${filename}.md`
  if (!isNativeAvailable()) {
    downloadMarkdownFile(safeName, content)
    return Promise.resolve({ status: 'browser_download', meetingId })
  }
  markdownReqSeq += 1
  const requestId = `md-${Date.now()}-${markdownReqSeq}`
  return new Promise<MarkdownExportReceipt>((resolve) => {
    let settled = false
    const cleanup = () => {
      window.removeEventListener('zsjh-markdown-export-result', onResult as EventListener)
      window.clearTimeout(timer)
    }
    const finish = (receipt: MarkdownExportReceipt) => {
      if (settled) return
      settled = true
      cleanup()
      resolve(receipt)
    }
    const onResult = (evt: Event) => {
      const detail = (evt as CustomEvent<{
        requestId?: string
        meetingId?: string
        status?: 'saved' | 'cancelled' | 'failed'
        filename?: string
        error?: string
      }>).detail
      if (!detail || detail.requestId !== requestId) return
      finish({
        status: detail.status ?? 'failed',
        meetingId: detail.meetingId ?? meetingId,
        filename: detail.filename,
        error: detail.error,
      })
    }
    const timer = window.setTimeout(() => {
      finish({ status: 'failed', meetingId, error: '保存文件超时，请重试。' })
    }, timeoutMs)
    window.addEventListener('zsjh-markdown-export-result', onResult as EventListener)
    try {
      const sent = postNative({
        action: 'saveMarkdown',
        requestId,
        meetingId,
        filename: safeName,
        content,
      })
      if (!sent) {
        downloadMarkdownFile(safeName, content)
        finish({ status: 'browser_download', meetingId })
      }
    } catch (err) {
      finish({
        status: 'failed',
        meetingId,
        error: err instanceof Error ? err.message : '发起原生保存失败',
      })
    }
  })
}
