import { describe, expect, it, vi, afterEach } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { App } from '../App'
import { StartMeetingDialog, EndMeetingDialog } from '../components/dialogs/MeetingDialogs'
import { MeetingInfoDialog } from '../components/dialogs/ContentDialogs'
import { questionPresentation } from '../components/meeting/questionPresentation'
import { TranscriptPane } from '../components/meeting/TranscriptPane'
import { QuestionsPane } from '../components/meeting/QuestionsPane'
import { MeetingView } from '../components/meeting/MeetingView'
import { MinutesReading } from '../components/meeting/MinutesReading'
import { MinutesWorkspace } from '../components/meeting/MinutesWorkspace'
import { Sidebar } from '../components/layout/Sidebar'
import { AiSettingsTab } from '../components/settings/AiSettingsTab'
import { FeishuSettingsTab } from '../components/settings/FeishuSettingsTab'
import { SpeakerLocalSettingsTab } from '../components/settings/SpeakerLocalSettingsTab'
import { GeneralSettingsTab } from '../components/settings/GeneralSettingsTab'
import { SettingsSwitch } from '../components/settings/SettingsSwitch'
import { VeraChatView } from '../components/views/VeraChatView'
import { computeSpeechUploadScope, isAuthorizedSpeechRevisionValid } from '../lib/speechConsent'
import type {
  MeetingDefaultsInfo,
  MeetingSnapshot,
  QuestionRecord,
  ServiceSettingsResponse,
} from '../lib/types'
import type { LocalApi } from '../components/meeting/LocalMeetingMaterials'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  try {
    window.localStorage.removeItem('vera:dismissed-speech-gaps:v1')
  } catch {
    // ignore
  }
})

const synthModel = {
  recipient_id: 'a'.repeat(64),
  name: '合成文字模型',
  base_url: 'https://model.example.invalid/v1',
}
const synthSearch = {
  recipient_id: 'b'.repeat(64),
  name: '合成公开检索',
  base_url: 'https://search.example.invalid/v1',
}

describe('Vera Lighten UX: StartMeeting minimal card, defaults & speech lease isolation', () => {
  it.each([
    { configured: false, enabled: false, suggested: true, version: 'initial' },
    { configured: true, enabled: true, suggested: false, version: 'saved' },
  ])('turns off $version automatic minutes without saving unrelated model changes', async (state) => {
    const post = { ...state, changed: false,
      recipient: synthModel.recipient_id, name: synthModel.name, base_url: synthModel.base_url }
    const defaults = { configured: true, model: true, search: false, auto_search: false, post_minutes: post }
    const updated = { ...defaults, post_minutes: { ...post, configured: true, enabled: false, suggested: false, version: 'off' } }
    const api = vi.fn().mockResolvedValue({ meeting_defaults: updated })
    const onSettingsUpdated = vi.fn()
    render(<AiSettingsTab api={api} settings={{ editable: true, revision: 1, meeting_defaults: defaults }}
      isOwner onSettingsUpdated={onSettingsUpdated} onReload={vi.fn()} />)
    const toggle = screen.getByLabelText('会后自动生成纪要')
    expect(toggle).toBeChecked()
    fireEvent.click(toggle)
    expect(api).toHaveBeenCalledWith('/live/v2/settings/post-minutes', {
      method: 'PUT', body: { enabled: false, version: post.version, recipient: null } })
    await waitFor(() => expect(onSettingsUpdated).toHaveBeenCalledWith(expect.objectContaining({ meeting_defaults: updated })))
    expect(api).toHaveBeenCalledTimes(1)
    const onCreate = vi.fn().mockResolvedValue(undefined)
    render(<StartMeetingDialog open onOpenChange={vi.fn()} settings={null} recipient={synthModel}
      nativeAvailable={false} defaultAudioSource="system" onCreate={onCreate} meetingDefaults={updated} />)
    fireEvent.click(screen.getByRole('button', { name: '开始会议' }))
    expect(onCreate).toHaveBeenCalledWith(expect.objectContaining({
      postMinutes: { enabled: false, version: 'off', recipient: null },
    }))
  })

  it('shows the full transcript once and keeps the post-meeting choice independent of live text', () => {
    const onCreate = vi.fn().mockResolvedValue(undefined)
    const pref = { configured: false, enabled: false, suggested: true, changed: false, version: 'initial',
      recipient: synthModel.recipient_id, name: synthModel.name, base_url: synthModel.base_url }
    const defaults = { configured: true, model: true, model_recipient: synthModel.recipient_id,
      search: false, auto_search: false, post_minutes: pref }
    const props = { open: true, onOpenChange: vi.fn(), settings: null, recipient: synthModel,
      nativeAvailable: false, defaultAudioSource: 'system' as const, onCreate }
    const { rerender } = render(<StartMeetingDialog {...props} meetingDefaults={defaults} />)
    expect(screen.getByLabelText('会后自动生成纪要')).toBeChecked()
    expect(screen.getByText(/全部转写.*会中仅本机/)).toHaveTextContent(synthModel.base_url)
    fireEvent.click(screen.getByRole('button', { name: '会中仅本机' }))
    expect(onCreate).toHaveBeenCalledWith(expect.objectContaining({ allowResearch: false, autoSummary: false,
      postMinutes: { version: 'initial', enabled: true, recipient: synthModel.recipient_id } }))
    rerender(<StartMeetingDialog {...props} meetingDefaults={{ ...defaults,
      post_minutes: { ...pref, configured: true, enabled: true, version: 'saved' } }} />)
    expect(screen.queryByLabelText('会后自动生成纪要')).toBeNull()
    expect(screen.getByText(/会后自动整理全部转写/)).toBeVisible()
  })

  it('does not silently reuse a post-meeting grant after a model change', () => {
    const onCreate = vi.fn().mockResolvedValue(undefined)
    const defaults = { configured: true, model: false, search: false, auto_search: false,
      post_minutes: { configured: true, enabled: false, suggested: false, changed: true, version: 'changed',
        recipient: synthModel.recipient_id, name: synthModel.name, base_url: synthModel.base_url } }
    render(<StartMeetingDialog open onOpenChange={vi.fn()} settings={null} recipient={synthModel}
      meetingDefaults={defaults} nativeAvailable={false} defaultAudioSource="system" onCreate={onCreate} />)
    expect(screen.getByLabelText('会后自动生成纪要')).not.toBeChecked()
    fireEvent.click(screen.getByRole('button', { name: '开始会议' }))
    expect(onCreate).toHaveBeenCalledWith(expect.objectContaining({
      postMinutes: { version: 'changed', enabled: false, recipient: null } }))
  })

  it('renders 2-line minimal card from meeting_defaults, supports 仅本机 without overwriting defaults, and keeps cloud audio consent independent', async () => {
    const onCreate = vi.fn().mockResolvedValue(undefined)
    const defaults: MeetingDefaultsInfo = {
      configured: true,
      audio_source: 'both',
      model: true,
      search: true,
      auto_search: true,
      auto_summary: true,
      model_recipient: synthModel.recipient_id,
      search_recipient: synthSearch.recipient_id,
      model_recipient_changed: false,
      search_recipient_changed: false,
    }
    const cloudSettings: ServiceSettingsResponse = {
      revision: 5,
      speech: {
        live_provider: 'dashscope',
        revision: 2,
        lease_revisions: { dashscope: { live: 2 } },
        providers: {
          dashscope: { destinations: { live: 'wss://speech.example.invalid/live' } },
        },
      },
    }

    const { rerender } = render(
      <StartMeetingDialog
        open
        onOpenChange={vi.fn()}
        settings={cloudSettings}
        meetingDefaults={defaults}
        recipient={synthModel}
        searchRecipient={synthSearch}
        nativeAvailable
        defaultAudioSource="system"
        onCreate={onCreate}
      />,
    )

    // Minimal summary card visible with collapsed 调整 panel
    expect(screen.getByText(/智能辅助已选择 · 自动查证 · 会后纪要/)).toBeVisible()
    expect(screen.getByRole('button', { name: '调整' })).toHaveAttribute('aria-expanded', 'false')

    // Cloud audio consent is top-level & mandatory even with minimal card
    const consentBox = screen.getByLabelText('同意上传上述音源进行实时转写')
    expect(consentBox).not.toBeChecked()
    expect(screen.getByRole('button', { name: '开始会议' })).toBeDisabled()

    fireEvent.click(consentBox)
    expect(consentBox).toBeChecked()

    // Bumping unrelated top-level settings.revision (e.g. CAF/defaults change) with same lease_revisions must NOT wipe consent
    rerender(
      <StartMeetingDialog
        open
        onOpenChange={vi.fn()}
        settings={{ ...cloudSettings, revision: 6 }}
        meetingDefaults={defaults}
        recipient={synthModel}
        searchRecipient={synthSearch}
        nativeAvailable
        defaultAudioSource="system"
        onCreate={onCreate}
      />,
    )
    expect(screen.getByLabelText('同意上传上述音源进行实时转写')).toBeChecked()

    // Clicking 仅本机 disables cloud text/search/summary AND passes saveAsDefault: false
    fireEvent.click(screen.getByRole('button', { name: '仅本机' }))
    await waitFor(() =>
      expect(onCreate).toHaveBeenCalledWith(
        expect.objectContaining({
          allowResearch: false,
          allowSearch: false,
          autoSummary: false,
          saveAsDefault: false,
          audioSource: 'both',
        }),
      ),
    )
  })

  it('auto-expands 调整 and clears pre-approval when saved recipient changed', () => {
    const defaults: MeetingDefaultsInfo = {
      configured: true,
      audio_source: 'microphone',
      model: false,
      search: false,
      auto_search: false,
      auto_summary: false,
      model_recipient_changed: true,
      search_recipient_changed: false,
    }
    render(
      <StartMeetingDialog
        open
        onOpenChange={vi.fn()}
        settings={null}
        meetingDefaults={defaults}
        recipient={synthModel}
        nativeAvailable
        defaultAudioSource="system"
        onCreate={vi.fn()}
      />,
    )
    expect(screen.getByRole('button', { name: '收起' })).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText(/常用模式的模型或搜索服务商已变更/)).toBeVisible()
    expect(screen.getByLabelText(/允许本场转写发送到文字模型/)).not.toBeChecked()
  })

  it('validates speech revision strictly within [leaseRevision, revision] range', () => {
    const settings: ServiceSettingsResponse = {
      revision: 8,
      speech: {
        live_provider: 'dashscope',
        revision: 3,
        lease_revisions: { dashscope: { live: 5 } },
        providers: { dashscope: { destinations: { live: 'wss://speech.example.invalid/live' } } },
      },
    }
    const scope = computeSpeechUploadScope(settings, 'live', ['system'])
    expect(scope.revision).toBe(8)
    expect(scope.leaseRevision).toBe(5)
    expect(isAuthorizedSpeechRevisionValid({ settings_revision: 5 }, scope)).toBe(true)
    expect(isAuthorizedSpeechRevisionValid({ settings_revision: 7 }, scope)).toBe(true)
    expect(isAuthorizedSpeechRevisionValid({ settings_revision: 4 }, scope)).toBe(false)
    expect(isAuthorizedSpeechRevisionValid({ settings_revision: 9 }, scope)).toBe(false)
    expect(isAuthorizedSpeechRevisionValid({ settings_revision: undefined }, scope)).toBe(false)
  })

  it('honors wizard handoff defaultAudioSource over saved meetingDefaults when preferDefaultAudioSource is true (P0-3)', async () => {
    const onCreate = vi.fn().mockResolvedValue(undefined)
    const defaults: MeetingDefaultsInfo = {
      configured: true,
      audio_source: 'both',
      model: true,
      search: false,
      auto_search: false,
      auto_summary: true,
      model_recipient: synthModel.recipient_id,
      model_recipient_changed: false,
      search_recipient_changed: false,
    }
    render(
      <StartMeetingDialog
        open
        onOpenChange={vi.fn()}
        settings={null}
        meetingDefaults={defaults}
        recipient={synthModel}
        nativeAvailable
        defaultAudioSource="microphone"
        preferDefaultAudioSource
        onCreate={onCreate}
      />,
    )
    expect(screen.getByText(/麦克风 · /)).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '开始会议' }))
    await waitFor(() =>
      expect(onCreate).toHaveBeenCalledWith(expect.objectContaining({ audioSource: 'microphone' })),
    )
  })

  it('EndMeetingDialog uses direct confirmation button instead of slide-to-confirm', async () => {
    const onConfirmEnd = vi.fn().mockResolvedValue(undefined)
    render(
      <EndMeetingDialog
        open
        onOpenChange={vi.fn()}
        meetingTitle="合成评审会"
        onConfirmEnd={onConfirmEnd}
      />,
    )
    expect(screen.queryByText(/滑动结束/)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '确认结束会议' }))
    await waitFor(() => expect(onConfirmEnd).toHaveBeenCalledOnce())
  })

  it('syncs home and immediately forces StartMeetingDialog re-confirmation when PUT /live/v2/settings changes recipient at same updated_at (Carbon P0-2 Path C)', async () => {
    const prevHash = location.hash
    const prevAccess = window.__ZSJH_WORKBENCH_ACCESS__
    const prevNative = window.__ZSJH_NATIVE__
    const prevWebkit = window.webkit
    const oldModelConsent = {
      recipient_id: 'c'.repeat(64),
      name: '合成旧文字模型',
      base_url: 'https://old-model.example.invalid/v1',
    }
    const newModelConsent = {
      recipient_id: 'd'.repeat(64),
      name: '合成新文字模型',
      base_url: 'https://new-model.example.invalid/v1',
    }
    const fixedUpdatedAt = 1700000000
    const initialDefaults: MeetingDefaultsInfo = {
      configured: true,
      audio_source: 'both',
      model: true,
      search: false,
      auto_search: false,
      auto_summary: true,
      model_recipient: oldModelConsent.recipient_id,
      post_minutes: { configured: false, enabled: false, suggested: true, changed: false, version: 'initial',
        recipient: oldModelConsent.recipient_id, name: oldModelConsent.name, base_url: oldModelConsent.base_url },
      search_recipient: null,
      model_recipient_changed: false,
      search_recipient_changed: false,
      updated_at: fixedUpdatedAt,
    }
    const changedDefaults: MeetingDefaultsInfo = {
      ...initialDefaults,
      post_minutes: { configured: false, enabled: false, suggested: false, changed: false, version: 'initial',
        recipient: newModelConsent.recipient_id, name: newModelConsent.name, base_url: newModelConsent.base_url },
      model: false,
      auto_summary: false,
      model_recipient: null,
      model_recipient_changed: true,
      updated_at: fixedUpdatedAt,
    }
    let homeCalls = 0
    let putSettingsCalls = 0
    let releaseSecondHome!: () => void
    const secondHomeGate = new Promise<void>((resolve) => {
      releaseSecondHome = resolve
    })
    try {
      location.hash = '#settings/ai'
      window.__ZSJH_WORKBENCH_ACCESS__ = 'synthetic-path-c'
      window.__ZSJH_NATIVE__ = {
        ready: true,
        captureState: 'idle',
        canStart: true,
        canSelectSource: true,
        modelState: 'installed',
        audioSource: 'both',
        speechLiveProvider: 'apple_local',
      }
      window.webkit = { messageHandlers: { workbench: { postMessage: vi.fn() } } }
      vi.stubGlobal(
        'fetch',
        vi.fn(async (input: string | URL | Request, init: RequestInit = {}) => {
          const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
          if (url.endsWith('/home')) {
            homeCalls += 1
            if (homeCalls >= 2) {
              await secondHomeGate
              return Response.json({
                member: { id: 'owner', role: 'owner' },
                meetings: [],
                materials: [],
                capabilities: {
                  settings_revision: 2,
                  model_enabled: true,
                  search_enabled: false,
                  model_consent: newModelConsent,
                  meeting_defaults: changedDefaults,
                },
              })
            }
            return Response.json({
              member: { id: 'owner', role: 'owner' },
              meetings: [],
              materials: [],
              capabilities: {
                settings_revision: 1,
                model_enabled: true,
                search_enabled: false,
                model_consent: oldModelConsent,
                meeting_defaults: initialDefaults,
              },
            })
          }
          if (url.endsWith('/settings') && init.method === 'PUT') {
            putSettingsCalls += 1
            return Response.json({
              revision: 2,
              editable: true,
              search_addresses: { tavily: 'https://search.example.invalid' },
              model: {
                enabled: true,
                provider: 'deepseek',
                api_key_configured: true,
                base_url: newModelConsent.base_url,
                name: 'm-new',
              },
              search: {
                enabled: false,
                provider: 'tavily',
                api_key_configured: false,
                base_url: 'https://search.example.invalid',
              },
              meeting_defaults: changedDefaults,
              capabilities: {
                settings_revision: 2,
                model_enabled: true,
                search_enabled: false,
                model_consent: newModelConsent,
                meeting_defaults: changedDefaults,
              },
            })
          }
          if (url.endsWith('/settings')) {
            return Response.json({
              revision: 1,
              editable: true,
              search_addresses: { tavily: 'https://search.example.invalid' },
              model: {
                enabled: true,
                provider: 'deepseek',
                api_key_configured: true,
                base_url: oldModelConsent.base_url,
                name: 'm-old',
              },
              search: {
                enabled: false,
                provider: 'tavily',
                api_key_configured: false,
                base_url: 'https://search.example.invalid',
              },
              meeting_defaults: initialDefaults,
              capabilities: {
                settings_revision: 1,
                model_enabled: true,
                search_enabled: false,
                meeting_defaults: initialDefaults,
              },
            })
          }
          if (url.includes('/readiness')) return Response.json({ checks: {} })
          return Response.json({})
        }),
      )

      render(<App />)
      const saveBtn = await screen.findByRole('button', { name: '保存模型与搜索设置' })
      fireEvent.click(saveBtn)
      await waitFor(() => expect(putSettingsCalls).toBe(1))
      await waitFor(() => expect(homeCalls).toBeGreaterThanOrEqual(2))

      // Even before the triggered /home refresh settles, opening StartMeetingDialog must immediately
      // show recipient-changed re-confirmation with the NEW recipient instead of stale model=true
      fireEvent.click(screen.getByRole('button', { name: '开始会议' }))
      const dialog = await screen.findByRole('dialog')
      expect(within(dialog).getByText(/常用模式的模型或搜索服务商已变更，请核对接收方后重新勾选/)).toBeVisible()
      expect(within(dialog).getByText(/全部转写.*会中仅本机/)).toHaveTextContent(newModelConsent.base_url)
      expect(within(dialog).getByLabelText('会后自动生成纪要')).not.toBeChecked()
      expect(within(dialog).queryByText(/合成旧文字模型/)).toBeNull()
      expect(within(dialog).getByLabelText('允许本场转写发送到文字模型，识别问题并查证')).not.toBeChecked()
    } finally {
      releaseSecondHome()
      cleanup()
      vi.unstubAllGlobals()
      location.hash = prevHash
      window.__ZSJH_WORKBENCH_ACCESS__ = prevAccess
      window.__ZSJH_NATIVE__ = prevNative
      window.webkit = prevWebkit
    }
  })
})

describe('Vera Lighten UX: In-meeting verification hide-struggle / show-smart & inline card a11y', () => {
  const seg = {
    meeting_id: 'm1',
    type: 'transcript.final',
    segment_id: 'seg-1',
    revision: 1,
    source: 'microphone',
    text: '合成测试原话，确认接口上限。',
  }
  const ctx = {
    api: vi.fn() as never,
    meetingId: 'm1',
    page: { revision_epoch: 1 },
    segments: [seg],
    authGeneration: 1,
    current: () => true,
    available: true,
    revealTranscript: vi.fn(),
    feishuPendingStatus: 'ok' as const,
    feishuPendingByQuestion: {},
  }

  const baseInferred = (overrides: Partial<QuestionRecord>): QuestionRecord => ({
    id: 'q-inf',
    meeting_id: 'm1',
    title: '合成推断题',
    state: 'completed',
    version: 1,
    generation: 1,
    origin: 'coordinator',
    request_kind: 'inferred',
    initial_request_kind: 'inferred',
    manual_requested: false,
    priority: 0,
    anchor_ref: { segment_id: 'seg-1', revision: 1 },
    source_refs: [{ segment_id: 'seg-1', revision: 1 }],
    ...overrides,
  })

  it('surfaces high-value supported/mixed and uncertainty-bearing insufficient inferred cards while collapsing noise without red/yellow badges', () => {
    const supported = baseInferred({
      id: 'q-sup',
      title: '支持性短答',
      result: {
        answer: '完整回答',
        brief: { short_answer: '官方上限为 100 次/分钟。' },
        evidence_status: 'supported',
        original_evidence: { url: 'https://docs.example.invalid/limit', label: '官方文档' },
        sources: [{ title: '备用页', url: 'https://backup.example.invalid' }],
      },
    })
    const insufficientWithCaveat = baseInferred({
      id: 'q-ins',
      title: '明确疑点卡',
      state: 'insufficient',
      result: {
        answer: '暂无公开数值',
        evidence_status: 'insufficient',
        uncertainty: ['2026 年新版细则尚未公开，需以合同附件为准。'],
      },
    })
    const unverified = baseInferred({
      id: 'q-unv',
      title: '无来源推断卡',
      result: { answer: '泛泛说明', brief: { short_answer: '无引用结论' }, evidence_status: 'unverified' },
    })
    const failed = baseInferred({ id: 'q-fail', title: '失败推断卡', state: 'failed', error: '超时', result: null })
    const working = baseInferred({ id: 'q-work', title: '查证中推断卡', state: 'searching', result: null })

    expect(questionPresentation(ctx, supported).canCollapse).toBe(false)
    expect(questionPresentation(ctx, insufficientWithCaveat).canCollapse).toBe(false)
    expect(questionPresentation(ctx, unverified).canCollapse).toBe(true)
    expect(questionPresentation(ctx, failed).canCollapse).toBe(true)
    expect(questionPresentation(ctx, working).canCollapse).toBe(true)

    const onSelectQuestion = vi.fn()
    render(
      <TranscriptPane
        meeting={{ id: 'm1', title: '合成会', state: 'active' }}
        effectiveTheme="light"
        segments={[seg]}
        questions={[supported, insufficientWithCaveat, unverified, failed, working]}
        evidenceContext={ctx}
        hasMoreOlder={false}
        showingOlderPage={false}
        loadingOlder={false}
        followLatest={true}
        focusedSegmentId={null}
        selectedQuestionId={null}
        isOwner={true}
        isListening={true}
        onFollowLatestChange={vi.fn()}
        onLoadOlder={vi.fn()}
        onReturnToLatest={vi.fn()}
        onInspectSegment={vi.fn()}
        onSelectQuestion={onSelectQuestion}
        onAddUtterance={vi.fn().mockResolvedValue(undefined)}
        onOpenQuestionFromComposer={vi.fn()}
      />,
    )

    // High-value cards visible directly; collapsed bar has quiet gray copy and ZERO red/yellow badges
    const cardEl = document.querySelector('[data-transcript-question-id="q-sup"]')!
    expect(cardEl.tagName).toBe('DIV')
    expect(cardEl.getAttribute('role')).toBe('group')
    expect(cardEl.closest('button')).toBeNull()
    const extLink = within(cardEl as HTMLElement).getByRole('link', { name: '官方文档' })
    expect(extLink).toHaveAttribute('href', 'https://docs.example.invalid/limit')
    fireEvent.click(extLink)
    expect(onSelectQuestion).not.toHaveBeenCalled()

    expect(screen.getByText('明确疑点卡')).toBeVisible()
    expect(screen.getByText('2026 年新版细则尚未公开，需以合同附件为准。')).toBeVisible()

    const collapsedGroup = document.querySelector('[data-segment-collapsed-group="seg-1"]')!
    expect(collapsedGroup).toHaveTextContent('后台处理记录 3')
    expect(collapsedGroup).not.toHaveTextContent(/失败|待填词/)
  })

  it('QuestionsPane shows quiet collapsed label without red/yellow badges', () => {
    const failed = baseInferred({ id: 'q-f', title: '失败项', state: 'failed', error: 'err', result: null })
    const needsQ = baseInferred({ id: 'q-n', title: '缺词项', state: 'needs_query', result: null })
    render(
      <QuestionsPane
        questions={[failed, needsQ]}
        meetingId="m1"
        evidenceContext={ctx}
        selectedQuestionId={null}
        filter="all"
        isEnded={false}
        isOwner={true}
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
      />,
    )
    const group = document.getElementById('collapsed-inferred-group')!
    expect(group).toHaveTextContent('后台处理记录 2')
    expect(group.querySelector('[data-collapsed-badge]')).toBeNull()
  })
})

describe('Vera Lighten UX: MeetingView shell, Bug ③c & auto-collapse DossierPane', () => {
  it('hides #research-control when model is disabled, collapses empty DossierPane in Focus mode, and stays on current tab on back', () => {
    const onSelectQuestion = vi.fn()
    const onMeetingTabChange = vi.fn()
    const snap: MeetingSnapshot = {
      meeting: {
        id: 'm1',
        title: '纯本机合成会',
        state: 'active',
        research_paused: false,
        permissions: { model: false, search: false, auto_search: false },
      },
      capabilities: { model_enabled: false },
      segments: [],
      questions: [
        {
          id: 'q1',
          meeting_id: 'm1',
          title: '合成题一',
          state: 'completed',
          version: 1,
          generation: 1,
          result: { answer: '合成答复', brief: { short_answer: '短答' } },
        },
      ],
      documents: [],
    }
    const baseProps = {
      snapshot: snap,
      loading: false,
      isOwner: true,
      nativeAvailable: true,
      nativeState: null,
      liveSpeechProvider: 'apple_local',
      fileSpeechProvider: 'apple_local',
      layout: 'a' as const,
      effectiveTheme: 'light' as const,
      serverOffsetMs: 0,
      meetingTab: 'transcript' as const,
      detailTab: 'answer' as const,
      queueFilter: 'all' as const,
      selectedQuestionId: null as string | null,
      summaryContent: null,
      summaryLoading: false,
      filePreviewKind: null,
      filePreviewContent: null,
      filePreviewLoading: false,
      segments: [],
      hasMoreOlder: false,
      showingOlderPage: false,
      loadingOlder: false,
      followLatest: true,
      focusedSegmentId: null,
      fullSearchOpen: false,
      searchQuery: '',
      searchFilter: 'all' as const,
      searchResult: null,
      searchLoading: false,
      syncStatus: '已同步',
      onMeetingTabChange,
      onDetailTabChange: vi.fn(),
      onQueueFilterChange: vi.fn(),
      onSelectQuestion,
      onFollowLatestChange: vi.fn(),
      onLoadOlderSegments: vi.fn(),
      onReturnToLatestSegments: vi.fn(),
      onInspectSegment: vi.fn(),
      onLocateSegment: vi.fn(),
      onAddUtterance: vi.fn().mockResolvedValue(undefined),
      onOpenQuestionDialog: vi.fn(),
      onOpenPublicQueryDialog: vi.fn(),
      onQuestionAction: vi.fn().mockResolvedValue(undefined),
      onMemoryEntryAction: vi.fn().mockResolvedValue(undefined),
      onStartListening: vi.fn(),
      onStopListening: vi.fn(),
      onToggleResearchAutomation: vi.fn().mockResolvedValue(undefined),
      onRetryCoordinator: vi.fn().mockResolvedValue(undefined),
      onDetectionTaskAction: vi.fn().mockResolvedValue(undefined),
      onRunDemo: vi.fn().mockResolvedValue(undefined),
      onRevokeSpeech: vi.fn().mockResolvedValue(undefined),
      onOpenPermissionsDialog: vi.fn(),
      onOpenMeetingInfoDialog: vi.fn(),
      onOpenActivityDialog: vi.fn(),
      onOpenEndMeetingDialog: vi.fn(),
      onOpenSummaryRevisionDialog: vi.fn(),
      onOpenSummaryFeedbackDialog: vi.fn(),
      onOpenMeetingFolder: vi.fn(),
      onOpenAudioSettings: vi.fn(),
      onOpenSettings: vi.fn(),
      onOpenFilePreview: vi.fn(),
      onCloseFilePreview: vi.fn(),
      onDownloadTranscript: vi.fn().mockResolvedValue(undefined),
      onRetryArchive: vi.fn().mockResolvedValue(undefined),
      onRegenerateSummary: vi.fn().mockResolvedValue(undefined),
      onMergeAudio: vi.fn().mockResolvedValue(undefined),
      onOpenRecording: vi.fn(),
      onRetranscribeRecording: vi.fn(),
      onContinueImport: vi.fn(),
      onRestartImport: vi.fn(),
      onSearchFilterChange: vi.fn(),
      onLoadMoreSearch: vi.fn(),
      onCloseFullSearch: vi.fn(),
    }

    const { rerender } = render(<MeetingView {...baseProps} />)
    // Bug ③c: no #research-control when model disabled
    expect(document.getElementById('research-control')).toBeNull()
    // Focus mode with no selected question collapses right DossierPane
    expect(document.getElementById('results-panel')).toBeNull()

    // Selecting a question reveals DossierPane with「收起案卷」; clicking back only clears selection and never jumps tabs
    rerender(<MeetingView {...baseProps} selectedQuestionId="q1" />)
    expect(document.getElementById('results-panel')).not.toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '收起案卷' }))
    expect(onSelectQuestion).toHaveBeenCalledWith(null)
    expect(onMeetingTabChange).not.toHaveBeenCalled()
  })

  it('converges multiple notices to 1 by default and expands secondary interactive banners in-place with auto-reset (Carbon P1-2)', () => {
    const onOpenActivityDialog = vi.fn()
    const onOpenPermissionsDialog = vi.fn()
    const onOverrideSceneGate = vi.fn().mockResolvedValue(undefined)
    const makeSnapshot = (id: string, withExtra: boolean): MeetingSnapshot => ({
      meeting: {
        id,
        title: `合成多提示会议-${id}`,
        state: 'active',
        mode: 'live',
        created_at: 1700000000,
        capture: { interrupted_code: 'system_sleep' },
        permissions: {
          model: !withExtra,
          search: false,
          auto_search: false,
          model_recipient_changed: withExtra,
        },
        scene_gate: withExtra ? { mode: 'listen' } : { mode: 'work' },
        coordinator_state: 'idle',
      } as MeetingSnapshot['meeting'],
      questions: [],
      segments: [],
      documents: [],
      capabilities: { model_enabled: true, search_enabled: false },
    })
    const propsFor = (id: string, withExtra: boolean) => ({
      snapshot: makeSnapshot(id, withExtra),
      loading: false,
      isOwner: true,
      nativeAvailable: true,
      nativeState: { ready: true, captureState: 'idle', canStart: true } as never,
      layout: 'a' as const,
      effectiveTheme: 'light' as const,
      serverOffsetMs: 0,
      nowMs: 1700000000000,
      meetingTab: 'transcript' as const,
      detailTab: 'answer' as const,
      queueFilter: 'all' as const,
      selectedQuestionId: null,
      summaryContent: '',
      summaryLoading: false,
      filePreviewKind: null,
      filePreviewContent: '',
      filePreviewLoading: false,
      segments: [],
      hasMoreOlder: false,
      showingOlderPage: false,
      loadingOlder: false,
      followLatest: true,
      focusedSegmentId: null,
      fullSearchOpen: false,
      searchQuery: '',
      searchFilter: 'all' as const,
      searchResult: null,
      searchLoading: false,
      syncStatus: '已同步',
      onMeetingTabChange: vi.fn(),
      onDetailTabChange: vi.fn(),
      onQueueFilterChange: vi.fn(),
      onSelectQuestion: vi.fn(),
      onFollowLatestChange: vi.fn(),
      onLoadOlderSegments: vi.fn(),
      onReturnToLatestSegments: vi.fn(),
      onInspectSegment: vi.fn(),
      onLocateSegment: vi.fn(),
      onAddUtterance: vi.fn().mockResolvedValue(undefined),
      onOpenQuestionDialog: vi.fn(),
      onOpenPublicQueryDialog: vi.fn(),
      onQuestionAction: vi.fn().mockResolvedValue(undefined),
      onMemoryEntryAction: vi.fn().mockResolvedValue(undefined),
      onStartListening: vi.fn(),
      onStopListening: vi.fn(),
      onToggleResearchAutomation: vi.fn().mockResolvedValue(undefined),
      onRetryCoordinator: vi.fn().mockResolvedValue(undefined),
      onDetectionTaskAction: vi.fn().mockResolvedValue(undefined),
      onRunDemo: vi.fn().mockResolvedValue(undefined),
      onRevokeSpeech: vi.fn().mockResolvedValue(undefined),
      onOpenPermissionsDialog,
      onOpenMeetingInfoDialog: vi.fn(),
      onOpenActivityDialog,
      onOpenEndMeetingDialog: vi.fn(),
      onOpenSummaryRevisionDialog: vi.fn(),
      onOpenSummaryFeedbackDialog: vi.fn(),
      onOpenMeetingFolder: vi.fn(),
      onOpenAudioSettings: vi.fn(),
      onOpenSettings: vi.fn(),
      onOpenFilePreview: vi.fn(),
      onCloseFilePreview: vi.fn(),
      onDownloadTranscript: vi.fn().mockResolvedValue(undefined),
      onRetryArchive: vi.fn().mockResolvedValue(undefined),
      onRegenerateSummary: vi.fn().mockResolvedValue(undefined),
      onMergeAudio: vi.fn().mockResolvedValue(undefined),
      onOpenRecording: vi.fn(),
      onRetranscribeRecording: vi.fn(),
      onContinueImport: vi.fn(),
      onRestartImport: vi.fn(),
      onSearchFilterChange: vi.fn(),
      onLoadMoreSearch: vi.fn(),
      onCloseFullSearch: vi.fn(),
      onOverrideSceneGate,
    })

    const { rerender } = render(<MeetingView {...propsFor('m-n1', true)} />)
    // Default: strictly 1 primary notice visible; secondary interactive notices collapsed
    expect(document.getElementById('capture-interrupted-banner')).not.toBeNull()
    expect(screen.queryByRole('button', { name: '重新确认本场授权' })).toBeNull()
    expect(screen.queryByTestId('scene-gate-listen-banner')).toBeNull()
    const expandBtn = screen.getByRole('button', { name: '另有 2 条状态提示' })
    expect(expandBtn).toHaveAttribute('aria-expanded', 'false')

    // Clicking expands secondary interactive banners in-place (never jumps to ActivityDialog)
    fireEvent.click(expandBtn)
    expect(onOpenActivityDialog).not.toHaveBeenCalled()
    const collapseBtn = screen.getByRole('button', { name: '收起其他 2 条提示' })
    expect(collapseBtn).toHaveAttribute('aria-expanded', 'true')

    fireEvent.click(screen.getByRole('button', { name: '重新确认本场授权' }))
    expect(onOpenPermissionsDialog).toHaveBeenCalledOnce()
    fireEvent.click(screen.getByRole('button', { name: '按工作会议处理' }))
    expect(onOverrideSceneGate).toHaveBeenCalledOnce()

    // Collapse back to 1 banner
    fireEvent.click(collapseBtn)
    expect(screen.queryByTestId('scene-gate-listen-banner')).toBeNull()
    expect(screen.getByRole('button', { name: '另有 2 条状态提示' })).toHaveAttribute('aria-expanded', 'false')

    // Expand again, then switch meeting.id -> auto-resets to collapsed
    fireEvent.click(screen.getByRole('button', { name: '另有 2 条状态提示' }))
    expect(screen.getByTestId('scene-gate-listen-banner')).toBeVisible()
    rerender(<MeetingView {...propsFor('m-n2', true)} />)
    expect(screen.queryByTestId('scene-gate-listen-banner')).toBeNull()
    expect(screen.getByRole('button', { name: '另有 2 条状态提示' })).toHaveAttribute('aria-expanded', 'false')

    // Expand again, drop extraNoticeCount to 0, then return to >0 -> stays collapsed
    fireEvent.click(screen.getByRole('button', { name: '另有 2 条状态提示' }))
    expect(screen.getByTestId('scene-gate-listen-banner')).toBeVisible()
    rerender(<MeetingView {...propsFor('m-n2', false)} />)
    expect(screen.queryByRole('button', { name: /状态提示|收起其他/ })).toBeNull()
    rerender(<MeetingView {...propsFor('m-n2', true)} />)
    expect(screen.queryByTestId('scene-gate-listen-banner')).toBeNull()
    expect(screen.getByRole('button', { name: '另有 2 条状态提示' })).toHaveAttribute('aria-expanded', 'false')
  })
})

describe('Vera Lighten UX: Unified Minutes single-document view & basis_stale task editing', () => {
  it('allows editing basis_stale tasks in MinutesReading while still locking requires_rebind', async () => {
    const api = vi.fn().mockResolvedValue({ event_id: 'ev-1' })
    render(
      <MinutesReading
        reading={{
          focus: [],
          decisions: [],
          questions: [],
          metrics: [],
          topics: [],
          actions: [
            { id: 'f-stale', kind: 'action', text: '旧依据可勾待办', status: 'assigned', basis_stale: true, roles: { assigned: '甲' } },
            { id: 'f-rebind', kind: 'action', text: '需沿革锁定待办', status: 'assigned', requires_rebind: true, roles: { assigned: '乙' } },
          ],
        }}
        api={api as unknown as LocalApi}
        base="/live/v2/meetings/m1"
        revision={3}
        readOnly={false}
        onChange={vi.fn()}
        onLocate={vi.fn()}
      />,
    )
    const staleCheckbox = screen.getByRole('checkbox', { name: '旧依据可勾待办' })
    const rebindCheckbox = screen.getByRole('checkbox', { name: '需沿革锁定待办' })
    expect(staleCheckbox).toBeEnabled()
    expect(rebindCheckbox).toBeDisabled()
    fireEvent.click(staleCheckbox)
    await waitFor(() =>
      expect(api).toHaveBeenCalledWith(
        '/live/v2/meetings/m1/minutes/events',
        expect.objectContaining({ method: 'POST' }),
      ),
    )
  })

  it('surfaces PR #201 single-document MinutesWorkspace with inline 风险审校 trigger and quiet empty state without unsolicited vault calls', async () => {
    const onRiskAudit = vi.fn()
    const docPage = {
      enabled: true,
      complete: true,
      editable: true,
      revision: 3,
      total: 0,
      draft: {
        markdown: '## 结论概述\n合成结论一行。\n\n## 后续工作\n- 甲负责周三复核。',
        revision: 3,
        manual: false,
        stale: false,
      },
      items: [],
    }
    const api = vi.fn(async (path: string) => {
      if (path === '/live/v2/vaults') return { vaults: [] }
      if (path.endsWith('/exports')) return { items: [] }
      return docPage
    })
    render(
      <MinutesWorkspace
        api={api as unknown as LocalApi}
        meetingId="m-doc"
        native={true}
        onLocate={vi.fn()}
        onRiskAudit={onRiskAudit}
        riskCount={2}
      />,
    )
    expect(await screen.findByText('合成结论一行。')).toBeVisible()
    expect(screen.getByRole('button', { name: '编辑' })).toBeEnabled()
    const riskBtn = screen.getByRole('button', { name: '风险审校 · 2 项待处理' })
    fireEvent.click(riskBtn)
    expect(onRiskAudit).toHaveBeenCalledTimes(1)
    cleanup()

    // Empty ended meeting has editable=true but no draft/run -> no unsolicited /vaults or /exports fetch
    const emptyApi = vi.fn(async (_path: string) => ({
      enabled: true,
      editable: true,
      complete: false,
      state: 'idle',
      revision: 0,
      total: 0,
      items: [],
    }))
    render(
      <MinutesWorkspace
        api={emptyApi as unknown as LocalApi}
        meetingId="m-empty"
        native={true}
        onLocate={vi.fn()}
      />,
    )
    expect(await screen.findByText('尚无可展示的已核对条目。')).toBeVisible()
    expect(emptyApi.mock.calls.some(([p]) => String(p).includes('/vaults') || String(p).includes('/exports'))).toBe(false)
  })

  it('keeps basis_stale reading tasks editable and manual Obsidian export enabled through MinutesWorkspace', async () => {
    const api = vi.fn(async (path: string, opts?: { method?: string }) => {
      if (path === '/live/v2/vaults') return { vaults: [] }
      if (path.endsWith('/exports')) return { documents: [] }
      if (path.endsWith('/minutes/events') && opts?.method === 'POST') return { event_id: 'ev-stale-1' }
      return {
        enabled: true,
        complete: false,
        basis_stale: true,
        run: 'run-stale-1',
        state: 'completed',
        revision: 4,
        items: [],
        reading: {
          focus: [],
          decisions: [],
          questions: [],
          metrics: [],
          topics: [],
          actions: [
            { id: 'a-stale', kind: 'action', text: '旧核对稿可勾任务', status: 'assigned', basis_stale: true, roles: { assigned: '甲' } },
            { id: 'a-rebind', kind: 'action', text: '沿革锁定不可勾任务', status: 'assigned', requires_rebind: true, roles: { assigned: '乙' } },
          ],
        },
      }
    })
    render(
      <MinutesWorkspace
        api={api as unknown as LocalApi}
        meetingId="m-stale-reading"
        native={true}
        onLocate={vi.fn()}
      />,
    )
    const staleBox = await screen.findByRole('checkbox', { name: '旧核对稿可勾任务' })
    const rebindBox = screen.getByRole('checkbox', { name: '沿革锁定不可勾任务' })
    expect(staleBox).toBeEnabled()
    expect(rebindBox).toBeDisabled()
    await waitFor(() => expect(screen.getByRole('button', { name: '存入 Obsidian' })).toBeEnabled())
    fireEvent.click(staleBox)
    await waitFor(() =>
      expect(api).toHaveBeenCalledWith(
        '/live/v2/meetings/m-stale-reading/minutes/events',
        expect.objectContaining({ method: 'POST' }),
      ),
    )
  })

  it('allows direct editing of a stale draft while keeping Obsidian export gated and preserving an unchosen suggestion', async () => {
    let savedRevision = 3
    let savedMarkdown = '旧稿正文'
    const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
      if (path === '/live/v2/vaults') return { vaults: [] }
      if (path.endsWith('/exports')) return { documents: [] }
      if (path.endsWith('/minutes/draft') && opts?.method === 'PUT') {
        savedRevision = 4
        savedMarkdown = String(opts.body?.markdown ?? '')
        return { revision: 4, file_state: 'saved' }
      }
      return {
        enabled: true,
        complete: false,
        state: 'completed',
        mode: 'draft',
        revision: 0,
        items: [],
        draft: {
          markdown: savedMarkdown,
          manual: true,
          revision: savedRevision,
          stale: savedRevision === 3,
          suggestion: '当前转写参考新稿',
        },
      }
    })
    render(
      <MinutesWorkspace
        api={api as unknown as LocalApi}
        meetingId="m-stale-draft"
        native={true}
        onLocate={vi.fn()}
      />,
    )
    expect(await screen.findByText('旧稿正文')).toBeVisible()
    expect(screen.getByRole('button', { name: '编辑' })).toBeEnabled()
    expect(screen.getByRole('button', { name: '存入 Obsidian' })).toBeDisabled()
    expect(screen.getByRole('button', { name: '查看新稿' })).toBeVisible()

    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    const editor = screen.getByRole('textbox', { name: '编辑纪要正文' })
    fireEvent.change(editor, { target: { value: '直接手改后的最新正文' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))

    await waitFor(() =>
      expect(api).toHaveBeenCalledWith(
        '/live/v2/meetings/m-stale-draft/minutes/draft',
        expect.objectContaining({
          method: 'PUT',
          body: { revision: 3, markdown: '直接手改后的最新正文', archive: true },
        }),
      ),
    )
    expect(await screen.findByText('直接手改后的最新正文')).toBeVisible()
    // Unchosen suggestion remains visible without optimistic flicker
    expect(screen.getByRole('button', { name: '查看新稿' })).toBeVisible()
    // Once saved against current transcript (stale=false), Obsidian export unlocks
    await waitFor(() => expect(screen.getByRole('button', { name: '存入 Obsidian' })).toBeEnabled())
  })
})

describe('Vera Lighten UX: Build 91 3 bugs, Obsidian-style settings cards & VeraChat forgotten re-ask', () => {
  it('Bug ①: SettingsSwitch uses native button[role=switch] with aria-checked', () => {
    const onChange = vi.fn()
    const { container } = render(
      <SettingsSwitch checked={false} onChange={onChange} ariaLabel="合成开关" />,
    )
    const sw = screen.getByRole('switch', { name: '合成开关' })
    expect(sw).toHaveAttribute('aria-checked', 'false')
    expect(container.querySelector('canvas')).toBeNull()
    fireEvent.click(sw)
    expect(onChange).toHaveBeenCalledWith(true)
  })

  it('Bug ②: Sidebar highlights only the active route via aria-current and data-active', () => {
    const props = {
      collapsed: false,
      onToggleCollapsed: vi.fn(),
      activeMeetingId: '',
      isOwner: true,
      appVersion: '0.1.0 build 91',
      meetings: [],
      recentIds: [],
      nativeState: null,
      serverOffsetMs: 0,
      onNavigate: vi.fn(),
      onOpenNewMeeting: vi.fn(),
      onOpenImportAudio: vi.fn(),
    }
    const { rerender } = render(<Sidebar {...props} route="settings" />)
    expect(screen.getByRole('button', { name: '设置' })).toHaveAttribute('aria-current', 'page')
    expect(screen.getByRole('button', { name: '全部会议' })).not.toHaveAttribute('aria-current')

    rerender(<Sidebar {...props} route="vera" />)
    expect(screen.getByRole('button', { name: 'Vera' })).toHaveAttribute('aria-current', 'page')
    expect(screen.getByRole('button', { name: '全部会议' })).not.toHaveAttribute('aria-current')
  })

  it('Bug ③a & ③b: AiSettingsTab does not show green 已启用 or red 清除已存密钥 when key is missing', () => {
    render(
      <AiSettingsTab
        api={vi.fn() as never}
        isOwner={true}
        settings={{
          revision: 1,
          editable: true,
          capabilities: { model_enabled: false, search_enabled: false },
          model: { enabled: true, provider: 'deepseek', api_key_configured: false, base_url: 'https://m.invalid/v1', name: 'm' },
          search: { enabled: true, provider: 'tavily', api_key_configured: false, base_url: 'https://s.invalid' },
        }}
        onSettingsUpdated={vi.fn()}
        onReload={vi.fn().mockResolvedValue(undefined)}
      />,
    )
    expect(screen.getAllByText('待填密钥')).toHaveLength(2)
    expect(screen.queryByText('已启用')).toBeNull()
    expect(screen.queryByRole('button', { name: '清除已存密钥' })).toBeNull()
  })

  it('renders Obsidian-style minimal cards for disconnected Feishu & disabled SpeakerLocal, and GeneralSettingsTab hosts checks & OSS licenses', async () => {
    const feishuApi = vi
      .fn()
      .mockResolvedValueOnce({ settings: { enabled: false, revision: 1 }, jobs: [] })
      .mockResolvedValueOnce({ configured: true, authorized: false })
    render(<FeishuSettingsTab api={feishuApi} />)
    expect(await screen.findByText('连接你的飞书账号')).toBeVisible()
    expect(screen.getByRole('button', { name: '连接飞书' })).toBeVisible()
    cleanup()

    const speakerApi = vi.fn(async (path: string) => {
      if (path.includes('/profiles')) return { profiles: [] }
      return {
        feature_enabled: true,
        enabled: false,
        default_enabled_for_new_meetings: false,
        auto_analyze_after_meeting: false,
        max_profiles: 20,
        match_threshold: 0.7,
      }
    })
    render(
      <SpeakerLocalSettingsTab
        api={speakerApi as never}
        effectiveTheme="light"
        nativeAvailable={true}
        nativeState={null}
        onOpenTranscriptSource={vi.fn()}
      />,
    )
    expect(await screen.findByText('启用本机发言人识别')).toBeVisible()
    cleanup()

    const onOpenChecks = vi.fn()
    render(
      <GeneralSettingsTab
        api={vi.fn().mockResolvedValue({}) as never}
        isOwner={true}
        settings={null}
        storageRefreshSeq={0}
        onSettingsUpdated={vi.fn()}
        effectiveTheme="light"
        themePreference="system"
        layoutPreference="a"
        densityPreference="comfortable"
        nativeAvailable={true}
        nativeState={{ updates: { currentVersion: '0.1.0', currentBuild: '91', channel: 'stable' } } as never}
        onThemePreferenceChange={vi.fn()}
        onLayoutPreferenceChange={vi.fn()}
        onDensityPreferenceChange={vi.fn()}
        onOpenChecks={onOpenChecks}
      />,
    )
    expect(await screen.findAllByText(/0\.1\.0 \(build 91\)/)).toHaveLength(2)
    fireEvent.click(screen.getByRole('button', { name: '运行检查' }))
    expect(onOpenChecks).toHaveBeenCalledOnce()
    expect(screen.getByText('第三方模型与开源许可')).toBeVisible()
    cleanup()

    // P1-3: missing currentBuild must never render malformed "(build )"
    render(
      <GeneralSettingsTab
        api={vi.fn().mockResolvedValue({}) as never}
        isOwner={true}
        settings={null}
        storageRefreshSeq={0}
        onSettingsUpdated={vi.fn()}
        effectiveTheme="light"
        themePreference="system"
        layoutPreference="a"
        densityPreference="comfortable"
        nativeAvailable={true}
        nativeState={{ updates: { currentVersion: '0.2.0', channel: 'stable' } } as never}
        onThemePreferenceChange={vi.fn()}
        onLayoutPreferenceChange={vi.fn()}
        onDensityPreferenceChange={vi.fn()}
      />,
    )
    expect(await screen.findAllByText(/0\.2\.0/)).toHaveLength(2)
    expect(document.body.textContent).not.toContain('(build )')
  })

  it('VeraChatView renders 按新版原话重问 on forgotten turns, resubmits once, and ignores double-clicks while in flight (P1-1)', async () => {
    const posted: Array<{ path: string; body: unknown }> = []
    let asked = false
    let releaseAsk!: () => void
    const askGate = new Promise<void>((resolve) => {
      releaseAsk = resolve
    })
    const api = vi.fn(async (path: string, opts?: { method?: string; body?: unknown }) => {
      if (opts?.method === 'POST') posted.push({ path, body: opts.body })
      if (path === '/live/v2/ask/models') return { models: [] }
      if (path === '/live/v2/ask/sessions') {
        return { sessions: [{ session_id: 's1', title: '合成追问', updated_at: 1700000000 }] }
      }
      if (path === '/live/v2/ask/session/s1') {
        const baseTurns = [
          {
            turn_id: 't1',
            status: 'forgotten',
            meeting_id: 'm1',
            question: '上次合成项目的交付口径是什么？',
            answer: '原回答引用的原话已更正，旧回答已失效。',
          },
        ]
        if (asked) {
          baseTurns.push({
            turn_id: 't2',
            status: 'answered',
            meeting_id: 'm1',
            question: '上次合成项目的交付口径是什么？',
            answer: '按新版原话：下周三交付。',
          })
        }
        return { session_id: 's1', meeting_id: 'm1', turns: baseTurns }
      }
      if (path === '/live/v2/ask') {
        await askGate
        asked = true
        return {
          turn_id: 't2',
          status: 'answered',
          meeting_id: 'm1',
          question: '上次合成项目的交付口径是什么？',
          answer: '按新版原话：下周三交付。',
        }
      }
      return {}
    })

    render(
      <VeraChatView
        api={api as never}
        meetings={[{ id: 'm1', title: '合成复盘会', state: 'ended' }]}
        initialSessionId="s1"
        onNotify={vi.fn()}
        onOpenSettingsAI={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
        onOpenAnswerFeedback={vi.fn()}
      />,
    )

    const reaskBtn = await screen.findByRole('button', { name: '按新版原话重问' })
    // Rapid double-click must only dispatch a single POST /live/v2/ask
    fireEvent.click(reaskBtn)
    fireEvent.click(reaskBtn)
    releaseAsk()
    await waitFor(() =>
      expect(
        posted.filter(
          (p) => p.path === '/live/v2/ask' && (p.body as { question?: string })?.question === '上次合成项目的交付口径是什么？',
        ),
      ).toHaveLength(1),
    )
    expect(await screen.findByText('按新版原话：下周三交付。')).toBeVisible()
  })
})

describe('Vera Lighten UX: ended benign stop-tail gap suppression & persistent 知道了 dismissal', () => {
  const buildGapMeetingProps = (snapshot: MeetingSnapshot) => ({
    snapshot,
    loading: false,
    effectiveTheme: 'light' as const,
    isOwner: true,
    nativeAvailable: true,
    nativeState: { ready: true, captureState: 'idle' as const, audioSource: 'system' as const, canSelectSource: true, canStart: true },
    layout: 'b' as const,
    serverOffsetMs: 0,
    nowMs: 1_765_000_800_000,
    meetingTab: 'transcript' as const,
    detailTab: 'answer' as const,
    queueFilter: 'all' as const,
    selectedQuestionId: null,
    summaryContent: null,
    summaryLoading: false,
    filePreviewKind: null,
    filePreviewContent: null,
    filePreviewLoading: false,
    segments: [],
    hasMoreOlder: false,
    showingOlderPage: false,
    loadingOlder: false,
    followLatest: true,
    focusedSegmentId: null,
    fullSearchOpen: false,
    searchQuery: '',
    searchFilter: 'all' as const,
    searchResult: null,
    searchLoading: false,
    syncStatus: '已同步',
    onMeetingTabChange: vi.fn(),
    onDetailTabChange: vi.fn(),
    onQueueFilterChange: vi.fn(),
    onSelectQuestion: vi.fn(),
    onFollowLatestChange: vi.fn(),
    onLoadOlderSegments: vi.fn(),
    onReturnToLatestSegments: vi.fn(),
    onInspectSegment: vi.fn(),
    onLocateSegment: vi.fn(),
    onAddUtterance: vi.fn().mockResolvedValue(undefined),
    onOpenQuestionDialog: vi.fn(),
    onOpenPublicQueryDialog: vi.fn(),
    onQuestionAction: vi.fn().mockResolvedValue(undefined),
    onMemoryEntryAction: vi.fn().mockResolvedValue(undefined),
    onStartListening: vi.fn(),
    onStopListening: vi.fn(),
    onToggleResearchAutomation: vi.fn().mockResolvedValue(undefined),
    onRetryCoordinator: vi.fn().mockResolvedValue(undefined),
    onDetectionTaskAction: vi.fn().mockResolvedValue(undefined),
    onRunDemo: vi.fn().mockResolvedValue(undefined),
    onRevokeSpeech: vi.fn().mockResolvedValue(undefined),
    onOpenPermissionsDialog: vi.fn(),
    onOpenMeetingInfoDialog: vi.fn(),
    onOpenActivityDialog: vi.fn(),
    onOpenEndMeetingDialog: vi.fn(),
    onOpenSummaryRevisionDialog: vi.fn(),
    onOpenSummaryFeedbackDialog: vi.fn(),
    onOpenMeetingFolder: vi.fn(),
    onOpenAudioSettings: vi.fn(),
    onOpenSettings: vi.fn(),
    onOpenFilePreview: vi.fn(),
    onCloseFilePreview: vi.fn(),
    onDownloadTranscript: vi.fn().mockResolvedValue(undefined),
    onRetryArchive: vi.fn().mockResolvedValue(undefined),
    onRegenerateSummary: vi.fn().mockResolvedValue(undefined),
    onMergeAudio: vi.fn().mockResolvedValue(undefined),
    onOpenRecording: vi.fn(),
    onRetranscribeRecording: vi.fn(),
    onContinueImport: vi.fn(),
    onRestartImport: vi.fn(),
    onSearchFilterChange: vi.fn(),
    onLoadMoreSearch: vi.fn(),
    onCloseFullSearch: vi.fn(),
  })

  it('suppresses benign <=15s stop-tail gap on ended meetings while preserving audit details in MeetingInfoDialog', () => {
    const snap: MeetingSnapshot = {
      meeting: {
        id: 'm-ended-tail',
        title: '合成结束会',
        state: 'ended',
        created_at: 1_765_000_000,
        ended_at: 1_765_003_600,
        permissions: { model: true, search: true, auto_search: true, auto_summary: true },
        recordings: [{ id: 'ep-1:system', epoch: 'ep-1', source: 'system', state: 'saved', duration_ms: 3_735_834 }],
      },
      segments: [],
      questions: [],
      documents: [],
      speech_gaps: [
        {
          capture_epoch: 'ep-1',
          source: 'system',
          start_ms: 3_727_407,
          end_ms: 3_735_834,
          code: 'speech_finalization_incomplete',
        },
      ],
    }

    render(<MeetingView {...buildGapMeetingProps(snap)} />)
    expect(screen.queryByText(/未能完成实时转写/)).toBeNull()

    render(
      <MeetingInfoDialog
        open={true}
        onOpenChange={vi.fn()}
        snapshot={snap}
        serverOffsetMs={0}
        lastSyncLabel="已同步"
      />,
    )
    expect(screen.getByText('转写记录')).toBeInTheDocument()
    expect(screen.getByText(/共 1 段未实时完成转写/)).toBeInTheDocument()
    expect(screen.getByText(/末尾转写未完整保存/)).toBeInTheDocument()
  })

  it('keeps real outages visible with 知道了 dismissal persisted per meeting, and re-surfaces on new gaps', () => {
    const baseSnap = (id: string, gaps: NonNullable<MeetingSnapshot['speech_gaps']>, hasRec = true): MeetingSnapshot => ({
      meeting: {
        id,
        title: `合成会-${id}`,
        state: 'ended',
        created_at: 1_765_000_000,
        ended_at: 1_765_003_600,
        permissions: { model: true, search: true, auto_search: true, auto_summary: true },
        recordings: hasRec
          ? [{ id: 'ep-1:system', epoch: 'ep-1', source: 'system', state: 'partial', duration_ms: 600_000 }]
          : [],
      },
      segments: [],
      questions: [],
      documents: [],
      speech_gaps: gaps,
    })

    const sleepGap = {
      id: 'g-sleep-1',
      capture_epoch: 'ep-1',
      source: 'system',
      start_ms: 120_000,
      end_ms: 185_000,
      code: 'system_sleep',
    }
    const snapA = baseSnap('m-a', [sleepGap], false)
    const { rerender, unmount } = render(<MeetingView {...buildGapMeetingProps(snapA)} />)

    expect(screen.getByText(/有 1 段音频未能完成实时转写/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '前往「会议文件」查看录音状态' })).toBeInTheDocument()

    // Dismiss via 知道了
    fireEvent.click(screen.getByRole('button', { name: '隐藏本场转写提醒' }))
    expect(screen.queryByText(/有 1 段音频未能完成实时转写/)).toBeNull()

    // Another meeting's gaps remain visible
    rerender(<MeetingView {...buildGapMeetingProps(baseSnap('m-b', [sleepGap], true))} />)
    expect(screen.getByText(/有 1 段音频未能完成实时转写/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '前往「会议文件」查看或重新转写录音' })).toBeInTheDocument()

    // Returning to m-a keeps it dismissed, even across full remount
    unmount()
    const remounted = render(<MeetingView {...buildGapMeetingProps(snapA)} />)
    expect(screen.queryByText(/有 1 段音频未能完成实时转写/)).toBeNull()

    // If a brand-new gap arrives on m-a, signature changes and banner re-surfaces
    const snapAWithNewGap = baseSnap('m-a', [
      sleepGap,
      { id: 'g-2', capture_epoch: 'ep-2', source: 'system', start_ms: 300_000, end_ms: 340_000, code: 'speech_input_failed' },
    ])
    remounted.rerender(<MeetingView {...buildGapMeetingProps(snapAWithNewGap)} />)
    expect(screen.getByText(/有 2 段音频未能完成实时转写/)).toBeInTheDocument()
  })
})
