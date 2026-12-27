import { describe, expect, it, vi, beforeEach } from 'vitest'
import {
  computeTextDiff,
  libraryCurrentMetaText,
  meetingClock,
  meetingDurationInfo,
  meetingDurationText,
  meetingRecordingDurationSeconds,
  segmentTime,
  summaryFailureReason,
} from '../lib/format'
import {
  consumeDesktopBootstrapAccess,
  sanitizeNativePayload,
} from '../lib/nativeBridge'
import {
  normalizeDensity,
  normalizeLayout,
  normalizeTheme,
  readInitialPreferences,
} from '../lib/preferences'
import {
  computeSpeechUploadScope,
  hasSpeechScopeChanged,
  matchesAuthorizedSpeechScope,
} from '../lib/speechConsent'
import { computeResearchElapsedLabel } from '../components/meeting/DossierPane'
import { describeUpdateStatus } from '../components/settings/GeneralSettingsTab'
import { createApiClient, clearApiEtagCache } from '../lib/api'
import type {
  MeetingRecord,
  QuestionRecord,
  ServiceSettingsResponse,
  SpeechAuthorizationInfo,
} from '../lib/types'

describe('Meeting duration helpers and live clock invariants', () => {
  it('formats clocks and human durations accurately', () => {
    expect(meetingClock(-5)).toBe('00:00')
    expect(meetingClock(45)).toBe('00:45')
    expect(meetingClock(12 * 60 + 34)).toBe('12:34')
    expect(meetingClock(3600 + 5 * 60 + 12)).toBe('1:05:12')

    expect(meetingDurationText(42)).toBe('42 秒')
    expect(meetingDurationText(18 * 60)).toBe('18 分钟')
    expect(meetingDurationText(48 * 60 + 35)).toBe('48 分 35 秒')
    expect(meetingDurationText(3600 + 12 * 60 + 33)).toBe('1 小时 12 分')
    expect(meetingDurationText(3600 + 12 * 60 + 33, true)).toBe('1 小时 12 分 33 秒')
    expect(meetingDurationText(7200)).toBe('2 小时')
  })

  it('computes live elapsed time with serverOffset and clamps negative drift', () => {
    const nowSec = 1765160000
    const liveMeeting: MeetingRecord = {
      id: 'm-live',
      title: 'Live',
      state: 'active',
      input_kind: 'live',
      created_at: nowSec - 45,
    }
    const info = meetingDurationInfo(liveMeeting, 0, nowSec * 1000)
    expect(info?.live).toBe(true)
    expect(info?.label).toBe('已进行 00:45')

    // Local clock 10s ahead of server
    const offsetMeeting: MeetingRecord = {
      ...liveMeeting,
      created_at: nowSec - 10 - (3600 + 5 * 60 + 12),
    }
    expect(meetingDurationInfo(offsetMeeting, 10_000, nowSec * 1000)?.label).toBe('已进行 1:05:12')

    // Negative elapsed clamps to 00:00
    const futureMeeting: MeetingRecord = { ...liveMeeting, created_at: nowSec + 30 }
    expect(meetingDurationInfo(futureMeeting, 0, nowSec * 1000)?.label).toBe('已进行 00:00')
  })

  it('keeps ended live meeting static and deduplicates dual-track recordings by epoch', () => {
    const ended: MeetingRecord = {
      id: 'm-ended',
      title: 'Ended',
      state: 'ended',
      input_kind: 'live',
      created_at: 1765150000,
      ended_at: 1765152915,
    }
    const a = meetingDurationInfo(ended, 0, 1765160000 * 1000)
    const b = meetingDurationInfo(ended, 0, 1765199999 * 1000)
    expect(a?.live).toBe(false)
    expect(a?.label).toBe('历时 48 分 35 秒')
    expect(b?.label).toBe(a?.label)

    const dualTrack: MeetingRecord = {
      id: 'm-rec',
      title: 'Dual',
      state: 'ended',
      recordings: [
        { id: 'r1', source: 'system', capture_epoch: 'ep1', duration_ms: 600_000 },
        { id: 'r2', source: 'microphone', capture_epoch: 'ep1', duration_ms: 598_000 },
        { id: 'r3', source: 'system', capture_epoch: 'ep2', duration_ms: 300_000 },
      ],
    }
    expect(meetingRecordingDurationSeconds(dualTrack)).toBe(900)
    expect(libraryCurrentMetaText(ended)).toContain('历时 48 分 35 秒')
  })

  it('handles audio import duration properly', () => {
    const imported: MeetingRecord = {
      id: 'm-imp',
      title: 'Import',
      state: 'ended',
      input_kind: 'audio_file',
      audio_import: { duration_ms: 185_000 },
    }
    const info = meetingDurationInfo(imported)
    expect(info?.live).toBe(false)
    expect(info?.label).toBe('音频时长 3 分 5 秒')
  })
})

describe('Transcript timestamps, summary diff, and failure diagnostics', () => {
  it('preserves occurred_at on delayed system/mic delivery and received_at on manual', () => {
    const occurred_at = '2026-12-01T10:40:32Z'
    const received_at = '2026-12-01T10:40:57Z'
    expect(segmentTime({ source: 'system', occurred_at, received_at })).toBe(occurred_at)
    expect(segmentTime({ source: 'microphone', occurred_at, received_at })).toBe(occurred_at)
    expect(segmentTime({ source: 'system', received_at })).toBe(received_at)
    expect(segmentTime({ source: 'manual', occurred_at, received_at })).toBe(received_at)
  })

  it('computes accurate word/CJK diffs for summary revision', () => {
    const orig = '要求补充千问4 Max、GPT-5.4测试'
    const rev = '要求补充千问4 Max、Claude 4.5测试'
    const diff = computeTextDiff(orig, rev)
    expect(diff.some((t) => t.type === 'del' && t.text.includes('GPT-5.4'))).toBe(true)
    expect(diff.some((t) => t.type === 'add' && t.text.includes('Claude'))).toBe(true)
    expect(computeTextDiff(orig, orig)).toEqual([{ type: 'equal', text: orig }])
  })

  it('exposes structured summary failure reasons', () => {
    expect(summaryFailureReason({ error_code: 'model_disabled' })).toContain('文字模型未启用')
    expect(summaryFailureReason({ failure_reason: '自定义原因' })).toBe('自定义原因')
  })

  it('keeps final elapsed time visible on completed research', () => {
    const completedQ: QuestionRecord = {
      id: 'q1',
      version: 2,
      title: 'Test',
      state: 'answered',
      started_at: 1000,
      finished_at: 1042,
    }
    expect(computeResearchElapsedLabel(completedQ, 0, 9999999)).toBe('00:42')
  })
})

describe('Speech upload consent scope invalidation', () => {
  const mkSettings = (revision: number, destination: string): ServiceSettingsResponse => ({
    revision,
    speech: {
      live_provider: 'dashscope',
      providers: { dashscope: { destinations: { live: destination } } },
    },
  })

  it('detects changes in destination or sources and clears consent', () => {
    const s1 = computeSpeechUploadScope(mkSettings(1, 'wss://initial.example'), 'live', ['system'])
    const s2 = computeSpeechUploadScope(mkSettings(2, 'wss://initial.example'), 'live', ['system'])
    const s3 = computeSpeechUploadScope(mkSettings(3, 'wss://changed.example'), 'live', ['system'])
    const s4 = computeSpeechUploadScope(mkSettings(3, 'wss://changed.example'), 'live', ['system', 'microphone'])

    expect(s1.requiresConsent).toBe(true)
    expect(hasSpeechScopeChanged(s1, s2)).toBe(false)
    expect(hasSpeechScopeChanged(s2, s3)).toBe(true)
    expect(hasSpeechScopeChanged(s3, s4)).toBe(true)
  })

  it('treats both apple_local and qwen_local as zero-upload on-device providers and respects overrideProvider', () => {
    const qwenSettings: ServiceSettingsResponse = {
      revision: 4,
      speech: {
        live_provider: 'qwen_local',
        file_provider: 'qwen_local',
        providers: { dashscope: { destinations: { file: 'https://dashscope.aliyuncs.com/api/v1' } } },
      },
    }
    const liveScope = computeSpeechUploadScope(qwenSettings, 'live', ['system', 'microphone'])
    const fileScope = computeSpeechUploadScope(qwenSettings, 'file', ['file'])
    expect(liveScope.requiresConsent).toBe(false)
    expect(fileScope.requiresConsent).toBe(false)
    expect(liveScope.summary).toContain('Qwen3-ASR')

    // Resuming an already-approved cloud import while default is qwen_local
    const cloudResume = computeSpeechUploadScope(qwenSettings, 'file', ['file'], 'dashscope')
    expect(cloudResume.provider).toBe('dashscope')
    expect(cloudResume.requiresConsent).toBe(true)
  })

  it('discloses custom_hotwords count and invalidates signature only for live dashscope without preset vocabulary_id', () => {
    const base: ServiceSettingsResponse = {
      revision: 5,
      speech: {
        live_provider: 'dashscope',
        custom_hotwords: [],
        providers: { dashscope: { destinations: { live: 'wss://dashscope.example/ws' } } },
      },
    }
    const zeroHotwords = computeSpeechUploadScope(base, 'live', ['microphone'])
    expect(zeroHotwords.customHotwordCount).toBe(0)
    expect(zeroHotwords.hotwordDisclosure).toBe('')

    const twoHotwords = computeSpeechUploadScope(
      {
        ...base,
        speech: {
          ...base.speech,
          custom_hotwords: ['海若', 'Vera'],
        },
      },
      'live',
      ['microphone'],
    )
    expect(twoHotwords.customHotwords).toEqual(['海若', 'Vera'])
    expect(twoHotwords.customHotwordCount).toBe(2)
    expect(twoHotwords.hotwordDestination).toBe(
      'https://dashscope.example/api/v1/services/audio/asr/customization',
    )
    expect(twoHotwords.hotwordDisclosure).toContain('同时同步已配置的 2 个常驻热词用于本场云端识别（不含业务记忆）')
    expect(hasSpeechScopeChanged(zeroHotwords, twoHotwords)).toBe(true)

    const changedVocabHost = computeSpeechUploadScope(
      {
        ...base,
        speech: {
          ...base.speech,
          custom_hotwords: ['海若', 'Vera'],
          providers: {
            dashscope: {
              destinations: {
                live: 'wss://dashscope.example/ws',
                vocabulary: 'https://dashscope-intl.aliyuncs.com/api/v1/services/audio/asr/customization',
              },
            },
          },
        },
      },
      'live',
      ['microphone'],
    )
    expect(changedVocabHost.hotwordDestination).toBe(
      'https://dashscope-intl.aliyuncs.com/api/v1/services/audio/asr/customization',
    )
    expect(hasSpeechScopeChanged(twoHotwords, changedVocabHost)).toBe(true)

    const threeHotwords = computeSpeechUploadScope(
      {
        ...base,
        speech: {
          ...base.speech,
          custom_hotwords: ['海若', 'Vera', 'MinerU'],
        },
      },
      'live',
      ['microphone'],
    )
    expect(threeHotwords.customHotwordCount).toBe(3)
    expect(hasSpeechScopeChanged(twoHotwords, threeHotwords)).toBe(true)

    const withPresetVocab = computeSpeechUploadScope(
      {
        ...base,
        speech: {
          ...base.speech,
          custom_hotwords: ['海若', 'Vera'],
          providers: {
            dashscope: {
              vocabulary_id: 'vocab-fixed-01',
              destinations: { live: 'wss://dashscope.example/ws' },
            },
          },
        },
      },
      'live',
      ['microphone'],
    )
    expect(withPresetVocab.customHotwordCount).toBe(0)
    expect(withPresetVocab.hotwordDisclosure).toBe('')
  })

  it.each<
    [string, 'live' | 'file', string[], SpeechAuthorizationInfo, boolean]
  >([
    ['exact live match', 'live', ['system'], { state: 'authorized', provider: 'dashscope', kind: 'live', destination: 'wss://dashscope.example/ws', sources: ['system'], custom_hotwords: ['海若'], vocabulary_destination: 'https://dashscope.example/api/v1/services/audio/asr/customization' }, true],
    ['dual-to-single narrowing', 'live', ['system'], { state: 'authorized', provider: 'dashscope', kind: 'live', destination: 'wss://dashscope.example/ws', sources: ['microphone', 'system'], custom_hotwords: ['海若'], vocabulary_destination: 'https://dashscope.example/api/v1/services/audio/asr/customization' }, false],
    ['vocabulary endpoint changed', 'live', ['system'], { state: 'authorized', provider: 'dashscope', kind: 'live', destination: 'wss://dashscope.example/ws', sources: ['system'], custom_hotwords: ['海若'], vocabulary_destination: 'https://old.example/api/v1/services/audio/asr/customization' }, false],
    ['exact file resume match', 'file', ['file'], { state: 'authorized', provider: 'deepseek', kind: 'file', destination: 'https://deepseek.example/v1/tools/asr', sources: ['file'] }, true],
    ['empty sources on file resume', 'file', ['file'], { state: 'authorized', provider: 'deepseek', kind: 'file', destination: 'https://deepseek.example/v1/tools/asr', sources: [] }, false],
    ['kind mismatch live vs file', 'file', ['file'], { state: 'authorized', provider: 'deepseek', kind: 'live', destination: 'https://deepseek.example/v1/tools/asr', sources: ['file'] }, false],
    ['revoked authorization', 'file', ['file'], { state: 'revoked', provider: 'deepseek', kind: 'file', destination: 'https://deepseek.example/v1/tools/asr', sources: ['file'] }, false],
  ])('matchesAuthorizedSpeechScope enforces backend parity: %s', (_case, kind, sources, auth, expected) => {
    const settings: ServiceSettingsResponse = {
      revision: 7,
      speech: {
        live_provider: 'dashscope',
        file_provider: 'deepseek',
        custom_hotwords: ['海若'],
        providers: {
          dashscope: { destinations: { live: 'wss://dashscope.example/ws' } },
          deepseek: { destinations: { file: 'https://deepseek.example/v1/tools/asr' } },
        },
      },
    }
    const scope = computeSpeechUploadScope(settings, kind, sources)
    expect(matchesAuthorizedSpeechScope(auth, scope)).toBe(expected)
  })
})

describe('DesktopHost native bridge, preferences, updates, and auth fencing', () => {
  beforeEach(() => {
    delete window.__ZSJH_WORKBENCH_ACCESS__
    delete window.__ZSJH_THEME_PREFERENCE__
    delete window.__ZSJH_LAYOUT_PREFERENCE__
    delete window.__ZSJH_DENSITY_PREFERENCE__
    clearApiEtagCache()
  })

  it('enforces 5-key DesktopHost whitelist on postNative payloads', () => {
    const std = sanitizeNativePayload({
      action: 'startCapture',
      meetingId: 'm1',
      audioSource: 'both',
      // @ts-expect-error verify runtime stripping of unknown keys
      extraDisallowed: 'nope',
    })
    expect(std).toEqual({ action: 'startCapture', meetingId: 'm1', audioSource: 'both' })

    const play = sanitizeNativePayload({
      action: 'playTranscriptSource',
      meetingId: 'm1',
      segmentId: 's1',
      revision: 2,
    })
    expect(play).toEqual({
      action: 'playTranscriptSource',
      meetingId: 'm1',
      segmentId: 's1',
      revision: 2,
    })
  })

  it('only forwards the playback identity on stop and keeps a scoped play within five keys', () => {
    const source = { meetingId: 'm1', segmentId: 's1', revision: 2, requestId: 'source_1.2-3' }
    const extra = { fileId: 'unrelated', content: '合成文字', testId: 'another-operation' }
    expect(sanitizeNativePayload({ action: 'playTranscriptSource', ...source, ...extra }))
      .toEqual({ action: 'playTranscriptSource', ...source })
    expect(sanitizeNativePayload({ action: 'stopTranscriptSource', ...source, ...extra }))
      .toEqual({ action: 'stopTranscriptSource', requestId: source.requestId })
  })

  it('consumes and deletes desktop bootstrap token once', () => {
    window.__ZSJH_WORKBENCH_ACCESS__ = 'desktop-secret-token'
    const first = consumeDesktopBootstrapAccess()
    expect(first).toEqual({ token: 'desktop-secret-token', isDesktopBootstrap: true })
    expect(window.__ZSJH_WORKBENCH_ACCESS__).toBeUndefined()
  })

  it('respects native preference defaults and survives localStorage failure', () => {
    window.__ZSJH_THEME_PREFERENCE__ = 'dark'
    window.__ZSJH_LAYOUT_PREFERENCE__ = 'b'
    window.__ZSJH_DENSITY_PREFERENCE__ = 'compact'

    const spy = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('storage disabled')
    })
    try {
      const prefs = readInitialPreferences()
      expect(prefs).toEqual({ theme: 'dark', layout: 'b', density: 'compact' })
      expect(normalizeTheme('invalid')).toBe('system')
      expect(normalizeLayout('invalid')).toBe('a')
      expect(normalizeDensity('invalid')).toBe('comfortable')
    } finally {
      spy.mockRestore()
    }
  })

  it('describes all native update states accurately', () => {
    expect(describeUpdateStatus({ state: 'checking' })).toContain('正在检查更新')
    expect(describeUpdateStatus({ state: 'downloading' })).toContain('正在下载')
    expect(describeUpdateStatus({ state: 'verifying' })).toContain('校验')
    expect(describeUpdateStatus({ state: 'ready', latestVersion: '0.3.0' })).toContain('0.3.0')
    expect(describeUpdateStatus({ state: 'installing' })).toContain('正在安装')
    expect(describeUpdateStatus({ error: '网络中断' })).toBe('网络中断')
  })

  it('fences late 401 responses by authGeneration', async () => {
    let gen = 1
    const onUnauth = vi.fn()
    const api = createApiClient({
      getToken: () => 'tok',
      getAuthGeneration: () => gen,
      onUnauthorized: (g) => {
        if (g === gen) onUnauth(g)
      },
    })

    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => {
      // Simulate logout/re-login incrementing generation before response returns
      gen = 2
      return new Response(JSON.stringify({ error: 'expired' }), { status: 401 })
    })
    try {
      await expect(api('/live/v2/home')).rejects.toThrow('expired')
      expect(onUnauth).not.toHaveBeenCalled()
    } finally {
      fetchSpy.mockRestore()
    }
  })
})
