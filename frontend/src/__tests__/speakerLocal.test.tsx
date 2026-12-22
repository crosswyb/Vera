import { cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../lib/api'
import { saveMarkdownFileWithReceipt } from '../lib/nativeBridge'
import { SpeakerLocalSettingsTab } from '../components/settings/SpeakerLocalSettingsTab'
import { SpeakerLocalBar } from '../components/meeting/SpeakerLocalBar'
import { SpeakerSegmentBadge, SpeakerSegmentPopover } from '../components/meeting/SpeakerSegmentControl'
import { useSpeakerLocalMeeting } from '../components/meeting/useSpeakerLocalMeeting'
import type {
  NativeState,
  SpeakerLocalMeetingView,
  SpeakerLocalProfile,
} from '../lib/types'

afterEach(() => {
  cleanup()
  delete window.webkit
})

function mockNativePost() {
  const postMessage = vi.fn()
  window.webkit = { messageHandlers: { workbench: { postMessage } } }
  return postMessage
}

describe('SpeakerLocalSettingsTab', () => {
  it('renders default-off toggle, model install controls, and manages enrolled profiles', async () => {
    const postMessage = mockNativePost()
    let settings = {
      enabled: false,
      auto_enable_new_meetings: false,
      live_suggestions_enabled: true,
      version: 1,
    }
    let profiles: SpeakerLocalProfile[] = [
      {
        profile_id: 'a'.repeat(32),
        display_name: '合成张工',
        state: 'active',
        version: 1,
        active_samples: 1,
        pending_samples: 0,
        failed_samples: 0,
        cleanup_pending_samples: 0,
        source_meeting_count: 1,
        next_expiry: Math.floor(Date.now() / 1000) + 86400 * 90,
        samples: [
          {
            sample_id: 'b'.repeat(32),
            meeting_id: 'm-1',
            meeting_title: '合成周会',
            segment_id: 'seg-1',
            segment_text_preview: '我们把发版清单核对一遍。',
            start_ms: 1000,
            end_ms: 5000,
            voiced_ms: 3600,
            state: 'active',
            expires_at: Math.floor(Date.now() / 1000) + 86400 * 90,
          },
        ],
      },
    ]

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: unknown }) => {
      if (path === '/live/v2/speaker-local/settings' && (!opts?.method || opts.method === 'GET')) {
        return settings
      }
      if (path === '/live/v2/speaker-local/settings' && opts?.method === 'PUT') {
        settings = { ...(opts.body as typeof settings), version: settings.version + 1 }
        return settings
      }
      if (path === '/live/v2/speaker-local/profiles') {
        return { profiles }
      }
      if (path.startsWith('/live/v2/speaker-local/profiles/') && opts?.method === 'PATCH') {
        const body = opts.body as { action: string; display_name?: string }
        if (body.action === 'rename' && body.display_name) {
          profiles = profiles.map((p) => ({ ...p, display_name: body.display_name! }))
        }
        if (body.action === 'forget') {
          profiles = []
        }
        return { ok: true }
      }
      throw new Error(`unexpected ${path}`)
    })

    const nativeState: NativeState = {
      ready: true,
      speakerModels: {
        status: 'not_installed',
        supportedArchitecture: true,
        downloadedBytes: 0,
        totalBytes: 59_872_965,
        hasLocalCache: true,
      },
    }

    const openSource = vi.fn()
    render(
      <SpeakerLocalSettingsTab
        api={api as never}
        effectiveTheme="light"
        nativeAvailable
        nativeState={nativeState}
        onOpenTranscriptSource={openSource}
      />,
    )

    expect(await screen.findByText('合成张工')).toBeVisible()
    expect(screen.getByText('默认关闭')).toBeVisible()
    expect(screen.getByRole('button', { name: /下载本机模型/ })).toBeEnabled()
    expect(screen.getByRole('button', { name: '从本机缓存导入' })).toBeEnabled()

    fireEvent.click(screen.getByRole('button', { name: '从本机缓存导入' }))
    expect(postMessage).toHaveBeenCalledWith({ action: 'importCachedSpeakerModels' })

    // Inline prefilled rename
    fireEvent.click(screen.getByRole('button', { name: '改名' }))
    const input = screen.getByLabelText('修改发言人称呼') as HTMLInputElement
    expect(input.value).toBe('合成张工')
    fireEvent.change(input, { target: { value: '合成王工' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(await screen.findByText('合成王工')).toBeVisible()

    // Expand source clip & jump to original transcript
    fireEvent.click(screen.getByRole('button', { name: /来源样本/ }))
    fireEvent.click(screen.getByRole('button', { name: '原话' }))
    expect(openSource).toHaveBeenCalledWith('m-1', 'seg-1')

    // Two-step forget voiceprint
    fireEvent.click(screen.getByRole('button', { name: '忘记声纹' }))
    fireEvent.click(screen.getByRole('button', { name: '确认忘记' }))
    await waitFor(() => {
      expect(screen.queryByText('合成王工')).toBeNull()
    })
    expect(postMessage).toHaveBeenCalledWith({ action: 'wakeSpeakerLocal' })
  })
})

describe('SpeakerLocalBar & SpeakerSegmentControl', () => {
  it('shows suggestion badge with one-click confirm/reject and enrolls with explicit consent', async () => {
    const view: SpeakerLocalMeetingView = {
      feature_enabled: true,
      enabled: true,
      match_enabled: true,
      version: 2,
      can_analyze: true,
      analysis: { state: 'completed' },
      groups: [
        {
          group_id: 'f_g1',
          group_number: 1,
          label_display: '声音 1',
          confirmed: false,
          suggested_profile_id: 'a'.repeat(32),
          suggested_name: '合成张工',
          confidence_band: 'high',
          segment_count: 2,
        },
        {
          group_id: 'f_g2',
          group_number: 2,
          label_display: '声音 2',
          confirmed: false,
          segment_count: 1,
        },
      ],
      segments: {
        'seg-1': {
          quality: 'speech',
          group: 'f_g1',
          group_number: 1,
          state: 'suggested',
          suggested_profile_id: 'a'.repeat(32),
          suggested_name: '合成张工',
          confidence_band: 'high',
          voiced_ms: 4200,
          can_enroll: true,
          segment_state_token: 'tok-seg-1',
          group_state_token: 'tok-grp-1',
        },
      },
      can_undo: true,
      active_profile_count: 1,
    }

    const onAnalyze = vi.fn(async () => {})
    const onUndo = vi.fn(async () => {})
    const onFilterChange = vi.fn()
    render(
      <SpeakerLocalBar
        meetingId="m-1"
        view={view}
        loading={false}
        modelsInstalled
        isListening={false}
        isImporting={false}
        selectedFilter="all"
        onFilterChange={onFilterChange}
        onToggleMeetingEnabled={async () => {}}
        onAnalyze={onAnalyze}
        onUndo={onUndo}
        onOpenSpeakerSettings={() => {}}
        onNamedExport={async () => ({ filename: 'out.md', content: '# test' })}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: '重新分析发言人' }))
    await waitFor(() => expect(onAnalyze).toHaveBeenCalledTimes(1))
    const undoBtn = screen.getByRole('button', { name: '撤销' })
    await waitFor(() => expect(undoBtn).toBeEnabled())
    fireEvent.click(undoBtn)
    await waitFor(() => expect(onUndo).toHaveBeenCalledTimes(1))

    // Suggestion pill one-click confirm & reject
    const onConfirm = vi.fn()
    const onReject = vi.fn()
    render(
      <SpeakerSegmentBadge
        info={view.segments['seg-1']}
        isOpen={false}
        onToggleOpen={() => {}}
        onConfirmSuggestion={onConfirm}
        onRejectSuggestion={onReject}
      />,
    )
    expect(screen.getByText('建议：合成张工')).toBeVisible()
    fireEvent.click(screen.getByLabelText('确认本组为合成张工'))
    expect(onConfirm).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByLabelText('排除建议合成张工'))
    expect(onReject).toHaveBeenCalledTimes(1)

    // Popover enroll requires explicit consent checkbox
    const onApplyLabel = vi.fn(async () => {})
    const onEnroll = vi.fn(async () => {})
    const onClose = vi.fn()
    render(
      <SpeakerSegmentPopover
        meetingId="m-1"
        segmentId="seg-1"
        info={view.segments['seg-1']}
        groups={view.groups}
        profiles={[]}
        modelsInstalled
        onClose={onClose}
        onApplyLabel={onApplyLabel}
        onEnrollVoiceprint={onEnroll}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: '记住TA的声纹' }))
    const submitBtn = screen.getByRole('button', { name: '保存本机声纹' })
    expect(submitBtn).toBeDisabled()
    const checkboxes = screen.getAllByRole('checkbox') as HTMLInputElement[]
    expect(checkboxes).toHaveLength(2)
    // Sync-label checkbox MUST default to unchecked (R03).
    expect(checkboxes[1].checked).toBe(false)
    fireEvent.click(checkboxes[0])
    expect(submitBtn).toBeEnabled()
    fireEvent.click(submitBtn)
    await waitFor(() => {
      expect(onEnroll).toHaveBeenCalledWith({
        meeting_id: 'm-1',
        segment_id: 'seg-1',
        expected_segment_token: 'tok-seg-1',
        display_name: '合成张工',
        expiry_days: 180,
        consent_confirmed: true,
      })
    })
    // Default enroll must NOT mutate meeting speaker labels.
    expect(onApplyLabel).not.toHaveBeenCalled()
  })

  it('renders tentative_group & legacy_review badges, threads state tokens, and supports 409 label retry after enroll', async () => {
    const view: SpeakerLocalMeetingView = {
      schema_version: 2,
      feature_enabled: true,
      enabled: true,
      match_enabled: true,
      version: 5,
      can_analyze: true,
      suggestions_stale: true,
      analysis: { state: 'completed' },
      groups: [
        {
          group_id: 'L1_m_g1',
          group_number: 1,
          label_display: '合成王工',
          confirmed: false,
          profile_id: 'c'.repeat(32),
          segment_count: 5,
          confirmed_count: 3,
          tentative_count: 2,
          legacy_review_count: 0,
          group_state_token: 'tok-grp-tentative-01',
        },
        {
          group_id: 'A_1_g2',
          group_number: 2,
          label_display: '声音 2',
          confirmed: false,
          legacy_review_name: '合成李工',
          segment_count: 2,
          confirmed_count: 0,
          tentative_count: 0,
          legacy_review_count: 2,
          group_state_token: 'tok-grp-legacy-02',
        },
      ],
      segments: {
        'seg-t': {
          quality: 'speech',
          group: 'L1_m_g1',
          group_number: 1,
          state: 'tentative_group',
          tentative_display_name: '合成王工',
          tentative_profile_id: 'c'.repeat(32),
          voiced_ms: 3200,
          can_enroll: true,
          segment_state_token: 'tok-seg-t-01',
          group_state_token: 'tok-grp-tentative-01',
        },
        'seg-l': {
          quality: 'speech',
          group: 'A_1_g2',
          group_number: 2,
          state: 'legacy_review',
          legacy_review_name: '合成李工',
          voiced_ms: 3500,
          can_enroll: true,
          segment_state_token: 'tok-seg-l-02',
          group_state_token: 'tok-grp-legacy-02',
        },
      },
      can_undo: false,
      active_profile_count: 1,
    }

    const onApplyLabel = vi.fn(async () => {})
    render(
      <SpeakerLocalBar
        meetingId="m-2"
        view={view}
        loading={false}
        modelsInstalled
        isListening={false}
        isImporting={false}
        selectedFilter="all"
        onFilterChange={() => {}}
        onToggleMeetingEnabled={async () => {}}
        onAnalyze={async () => {}}
        onUndo={async () => {}}
        onApplyLabel={onApplyLabel}
        onOpenSpeakerSettings={() => {}}
        onNamedExport={async () => ({ filename: 'real.md', content: '# 实名稿' })}
      />,
    )
    expect(screen.getByText('声纹库已更新，重新分析可刷新建议')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '确认新增 2 句' }))
    await waitFor(() => {
      expect(onApplyLabel).toHaveBeenCalledWith({
        action: 'confirm_tentative_group',
        group_id: 'L1_m_g1',
        expected_group_token: 'tok-grp-tentative-01',
      })
    })
    fireEvent.click(screen.getByRole('button', { name: '确认复核' }))
    await waitFor(() => {
      expect(onApplyLabel).toHaveBeenCalledWith({
        action: 'confirm_legacy_group',
        group_id: 'A_1_g2',
        expected_group_token: 'tok-grp-legacy-02',
      })
    })

    // Badge renderings for tentative_group & legacy_review
    const onConfirmTentative = vi.fn()
    const onConfirmLegacy = vi.fn()
    const onClearLegacy = vi.fn()
    render(
      <>
        <SpeakerSegmentBadge
          info={view.segments['seg-t']}
          isOpen={false}
          onToggleOpen={() => {}}
          onConfirmSuggestion={() => {}}
          onRejectSuggestion={() => {}}
          onConfirmTentative={onConfirmTentative}
        />
        <SpeakerSegmentBadge
          info={view.segments['seg-l']}
          isOpen={false}
          onToggleOpen={() => {}}
          onConfirmSuggestion={() => {}}
          onRejectSuggestion={() => {}}
          onConfirmLegacy={onConfirmLegacy}
          onClearLegacy={onClearLegacy}
        />
      </>,
    )
    expect(screen.getByText('同组待核对：合成王工')).toBeVisible()
    expect(screen.getByText('历史待复核：合成李工')).toBeVisible()
    fireEvent.click(screen.getByLabelText('确认同组新增为合成王工'))
    expect(onConfirmTentative).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByLabelText('确认历史标注合成李工'))
    expect(onConfirmLegacy).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByLabelText('忽略历史标注合成李工'))
    expect(onClearLegacy).toHaveBeenCalledTimes(1)

    // Checked enroll with 409 label failure offers independent label retry without re-enrolling!
    const enrollMock = vi.fn(async () => {})
    const labelRetryMock = vi
      .fn()
      .mockRejectedValueOnce(new ApiError('分组刚更新，请刷新确认', 409))
      .mockResolvedValueOnce(undefined)
    const onClose = vi.fn()
    cleanup()
    render(
      <SpeakerSegmentPopover
        meetingId="m-2"
        segmentId="seg-t"
        info={view.segments['seg-t']}
        groups={view.groups}
        profiles={[]}
        modelsInstalled
        onClose={onClose}
        onApplyLabel={labelRetryMock}
        onEnrollVoiceprint={enrollMock}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: '记住TA的声纹' }))
    const cbs = screen.getAllByRole('checkbox') as HTMLInputElement[]
    fireEvent.click(cbs[0])
    fireEvent.click(cbs[1])
    fireEvent.click(screen.getByRole('button', { name: '保存本机声纹' }))
    expect(await screen.findByRole('button', { name: '重试标注本场' })).toBeVisible()
    expect(enrollMock).toHaveBeenCalledTimes(1)
    expect(labelRetryMock).toHaveBeenCalledTimes(1)
    expect(labelRetryMock).toHaveBeenCalledWith({
      action: 'name_segment',
      segment_id: 'seg-t',
      expected_segment_token: 'tok-seg-t-01',
      display_name: '合成王工',
    })
    fireEvent.click(screen.getByRole('button', { name: '重试标注本场' }))
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1))
    expect(enrollMock).toHaveBeenCalledTimes(1)
    expect(labelRetryMock).toHaveBeenCalledTimes(2)
  })

  it('handles native saveMarkdownFileWithReceipt saved/cancelled/failed and zsjh-meeting-dirty + 409 refresh', async () => {
    const postMessage = mockNativePost()
    postMessage.mockImplementation((msg: Record<string, unknown>) => {
      if (msg.action === 'saveMarkdown') {
        const status = msg.filename === 'cancel.md' ? 'cancelled' : msg.filename === 'fail.md' ? 'failed' : 'saved'
        window.setTimeout(() => {
          window.dispatchEvent(
            new CustomEvent('zsjh-markdown-export-result', {
              detail: {
                requestId: msg.requestId,
                meetingId: msg.meetingId,
                status,
                ...(status === 'failed' ? { error: '目录不可写' } : {}),
              },
            }),
          )
        }, 5)
      }
    })
    const saved = await saveMarkdownFileWithReceipt('m-1', 'ok.md', '# ok')
    expect(saved.status).toBe('saved')
    const cancelled = await saveMarkdownFileWithReceipt('m-1', 'cancel.md', '# cancel')
    expect(cancelled.status).toBe('cancelled')
    const failed = await saveMarkdownFileWithReceipt('m-1', 'fail.md', '# fail')
    expect(failed.status).toBe('failed')
    expect(failed.error).toBe('目录不可写')

    // Hook subscribes to zsjh-meeting-dirty & refreshes on 409 conflict
    let viewFetches = 0
    const api = vi.fn(async (path: string, opts?: { method?: string }) => {
      if (path.endsWith('/speaker-local') && (!opts?.method || opts.method === 'GET')) {
        viewFetches += 1
        return {
          schema_version: 2,
          feature_enabled: true,
          enabled: true,
          match_enabled: true,
          version: viewFetches,
          can_analyze: true,
          analysis: { state: 'completed' },
          groups: [],
          segments: {},
          can_undo: false,
          active_profile_count: 0,
        }
      }
      if (path.endsWith('/profiles')) return { profiles: [] }
      if (path.endsWith('/label')) throw new ApiError('已过期', 409)
      return {}
    })
    const onNotify = vi.fn()
    const { result } = renderHook(() =>
      useSpeakerLocalMeeting({
        api: api as never,
        meetingId: 'm-dirty',
        enabledByContext: true,
        featureEnabledHint: true,
        meetingState: 'active',
        isListening: true,
        isImporting: false,
        lastFinalSegmentKey: '',
        onNotify,
      }),
    )
    await waitFor(() => expect(viewFetches).toBeGreaterThanOrEqual(1))
    const beforeDirty = viewFetches
    window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: 'm-dirty' } }))
    await waitFor(() => expect(viewFetches).toBeGreaterThan(beforeDirty), { timeout: 1500 })

    const beforeConflict = viewFetches
    await expect(
      result.current.applyLabel({
        action: 'name_group',
        group_id: 'g1',
        display_name: '合成甲',
        expected_group_token: 'stale-token',
      }),
    ).rejects.toThrow()
    await waitFor(() => expect(viewFetches).toBeGreaterThan(beforeConflict))
    expect(onNotify).toHaveBeenCalledWith('已过期')
  })

  it('bounds SpeakerLocalBar to 8 default chips for 30 groups and supports direct top-bar rename & consent-gated enroll', async () => {
    const groups = Array.from({ length: 30 }, (_, idx) => ({
      group_id: `A_1_g${idx + 1}`,
      group_number: idx + 1,
      segment_count: 50 - idx,
      label_display: `声音 ${idx + 1}`,
      confirmed: false,
      group_state_token: `tok-${idx + 1}`,
    }))
    const view: SpeakerLocalMeetingView = {
      schema_version: 2,
      feature_enabled: true,
      enabled: true,
      match_enabled: true,
      version: 1,
      can_analyze: true,
      analysis: { state: 'completed' },
      groups,
      segments: {
        'seg-short': {
          quality: 'speech',
          group: 'A_1_g1',
          group_number: 1,
          state: 'anonymous',
          voiced_ms: 2600,
          can_enroll: true,
          segment_state_token: 'tok-seg-short',
        },
        'seg-longest': {
          quality: 'speech',
          group: 'A_1_g1',
          group_number: 1,
          state: 'anonymous',
          voiced_ms: 8200,
          can_enroll: true,
          segment_state_token: 'tok-seg-longest',
        },
      },
      can_undo: false,
      active_profile_count: 0,
    }
    const onFilterChange = vi.fn()
    const onApplyLabel = vi.fn().mockResolvedValue(undefined)
    const onEnrollVoiceprint = vi.fn().mockResolvedValue({ profile_id: 'prof-new-1', display_name: '合成周工' })
    const onLoadOlder = vi.fn()

    const { rerender } = render(
      <SpeakerLocalBar
        meetingId="m-30"
        view={view}
        profiles={[]}
        loading={false}
        modelsInstalled
        isListening={false}
        isImporting={false}
        selectedFilter="all"
        filteredVisibleCount={0}
        hasMoreOlder
        onLoadOlder={onLoadOlder}
        onFilterChange={onFilterChange}
        onToggleMeetingEnabled={vi.fn().mockResolvedValue(undefined)}
        onAnalyze={vi.fn().mockResolvedValue(undefined)}
        onUndo={vi.fn().mockResolvedValue(undefined)}
        onApplyLabel={onApplyLabel}
        onEnrollVoiceprint={onEnrollVoiceprint}
        onOpenSpeakerSettings={vi.fn()}
        onNamedExport={vi.fn().mockResolvedValue({ filename: 'x.md', content: '# x' })}
      />,
    )

    // Default collapsed: 声音 1..8 shown, 声音 9 hidden behind "更多 +22 个声音"
    expect(screen.getByText('声音 1')).toBeVisible()
    expect(screen.getByText('声音 8')).toBeVisible()
    expect(screen.queryByText('声音 9')).toBeNull()
    const moreBtn = screen.getByRole('button', { name: /更多 \+22 个声音/ })
    expect(moreBtn).toBeVisible()

    // Expand into bounded scrollable container
    fireEvent.click(moreBtn)
    expect(screen.getByText('声音 30')).toBeVisible()
    expect(screen.getByTestId('speaker-filter-chips').className).toContain('max-h-[112px]')
    expect(screen.getByTestId('speaker-filter-chips').className).toContain('overflow-y-auto')

    // Selecting group 1 displays contextual action strip for direct rename & enroll + paginated older hint
    rerender(
      <SpeakerLocalBar
        meetingId="m-30"
        view={view}
        profiles={[]}
        segments={[
          {
            segment_id: 'seg-longest',
            source: 'microphone',
            text: '这是用于采样核验的合成主讲原话全文',
            occurred_at: '10:02:15',
          },
        ]}
        loading={false}
        modelsInstalled
        isListening={false}
        isImporting={false}
        selectedFilter="group:A_1_g1"
        filteredVisibleCount={0}
        hasMoreOlder
        onLoadOlder={onLoadOlder}
        onFilterChange={onFilterChange}
        onToggleMeetingEnabled={vi.fn().mockResolvedValue(undefined)}
        onAnalyze={vi.fn().mockResolvedValue(undefined)}
        onUndo={vi.fn().mockResolvedValue(undefined)}
        onApplyLabel={onApplyLabel}
        onEnrollVoiceprint={onEnrollVoiceprint}
        onOpenSpeakerSettings={vi.fn()}
        onNamedExport={vi.fn().mockResolvedValue({ filename: 'x.md', content: '# x' })}
      />,
    )
    expect(screen.getByText(/已筛选「声音 1」/)).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: /加载更早发言/ }))
    expect(onLoadOlder).toHaveBeenCalledTimes(1)

    // Direct rename from top bar sends expected_group_token
    fireEvent.click(screen.getByRole('button', { name: '命名此声音' }))
    fireEvent.change(screen.getByPlaceholderText(/输入发言人称呼/), { target: { value: '合成周工' } })
    fireEvent.click(screen.getByRole('button', { name: '保存本组命名' }))
    await waitFor(() =>
      expect(onApplyLabel).toHaveBeenCalledWith(
        expect.objectContaining({
          action: 'name_group',
          group_id: 'A_1_g1',
          display_name: '合成周工',
          expected_group_token: 'tok-1',
        }),
      ),
    )

    // Direct enroll picks longest clean segment ('seg-longest'), previews sampled utterance,
    // keeps alsoLabelOnEnroll default UNCHECKED, and offers independent label retry on 409!
    onApplyLabel.mockRejectedValueOnce(new ApiError('分组刚更新，请刷新确认', 409))
    fireEvent.click(screen.getByRole('button', { name: '记住TA的声纹' }))
    expect(screen.getByTestId('speaker-bar-enroll-preview')).toHaveTextContent('[10:02:15]')
    expect(screen.getByTestId('speaker-bar-enroll-preview')).toHaveTextContent('这是用于采样核验的合成主讲原话全文')
    const enrollCheckboxes = screen.getAllByRole('checkbox') as HTMLInputElement[]
    expect(enrollCheckboxes[0].checked).toBe(false)
    expect(enrollCheckboxes[1].checked).toBe(false)
    const saveVpBtn = screen.getByRole('button', { name: '保存本机声纹' })
    expect(saveVpBtn).toBeDisabled()
    fireEvent.change(screen.getByPlaceholderText(/声纹档案称呼/), { target: { value: '合成周工' } })
    fireEvent.click(enrollCheckboxes[0])
    fireEvent.click(enrollCheckboxes[1])
    expect(saveVpBtn).not.toBeDisabled()
    fireEvent.click(saveVpBtn)
    expect(await screen.findByRole('button', { name: '重试标注本场' })).toBeVisible()
    expect(onEnrollVoiceprint).toHaveBeenCalledTimes(1)
    expect(onEnrollVoiceprint).toHaveBeenCalledWith(
      expect.objectContaining({
        meeting_id: 'm-30',
        segment_id: 'seg-longest',
        group_id: 'A_1_g1',
        expected_group_token: 'tok-1',
        expected_segment_token: 'tok-seg-longest',
        display_name: '合成周工',
        consent_confirmed: true,
      }),
    )
    fireEvent.click(screen.getByRole('button', { name: '重试标注本场' }))
    await waitFor(() => expect(screen.queryByRole('button', { name: '重试标注本场' })).toBeNull())
    expect(onEnrollVoiceprint).toHaveBeenCalledTimes(1)
  })
})
