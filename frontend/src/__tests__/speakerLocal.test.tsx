import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../lib/api'
import { saveMarkdownFileWithReceipt } from '../lib/nativeBridge'
import { SpeakerLocalSettingsTab } from '../components/settings/SpeakerLocalSettingsTab'
import { SpeakerLocalBar } from '../components/meeting/SpeakerLocalBar'
import { deriveSpeakerLiveFollowMode } from '../components/meeting/SpeakerEditScope'
import { SpeakerSegmentBadge, SpeakerSegmentPopover } from '../components/meeting/SpeakerSegmentControl'
import { TranscriptPane } from '../components/meeting/TranscriptPane'
import { useSpeakerLocalMeeting } from '../components/meeting/useSpeakerLocalMeeting'
import type {
  NativeState,
  SpeakerLocalMeetingView,
  SpeakerLocalProfile,
  TranscriptSegment,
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
    fireEvent.click(screen.getByRole('button', { name: '发言人操作菜单' }))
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

  it.each([
    {
      label: 'live active listening',
      params: { isAudioFileMeeting: false, isEnded: false, isBoundToNative: true, captureState: 'listening', isImportingActive: false },
      expected: true,
    },
    {
      label: 'live active paused mid-meeting',
      params: { isAudioFileMeeting: false, isEnded: false, isBoundToNative: false, captureState: 'idle', isImportingActive: false },
      expected: true,
    },
    {
      label: 'live ended while native stopping drain still active',
      params: { isAudioFileMeeting: false, isEnded: true, isBoundToNative: true, captureState: 'stopping', isImportingActive: false },
      expected: true,
    },
    {
      label: 'live ended and capture stopped',
      params: { isAudioFileMeeting: false, isEnded: true, isBoundToNative: true, captureState: 'stopped', isImportingActive: false },
      expected: false,
    },
    {
      label: 'live ended while another meeting records in background (unbound)',
      params: { isAudioFileMeeting: false, isEnded: true, isBoundToNative: false, captureState: 'listening', isImportingActive: false },
      expected: false,
    },
    {
      label: 'audio_file while importing',
      params: { isAudioFileMeeting: true, isEnded: false, isBoundToNative: true, captureState: 'importing', isImportingActive: true },
      expected: true,
    },
    {
      label: 'audio_file after import finished',
      params: { isAudioFileMeeting: true, isEnded: false, isBoundToNative: false, captureState: 'idle', isImportingActive: false },
      expected: false,
    },
  ])('deriveSpeakerLiveFollowMode: $label -> $expected', ({ params, expected }) => {
    expect(deriveSpeakerLiveFollowMode(params)).toBe(expected)
  })

  it.each([true, false])('liveFollowMode=%s toggles live quiet follow vs post-meeting consolidated sign-off', async (liveFollowMode) => {
    const view: SpeakerLocalMeetingView = {
      schema_version: 3,
      feature_enabled: true,
      enabled: true,
      match_enabled: true,
      version: 9,
      can_analyze: true,
      tentative_state_token: 'tok-tentative-batch-001',
      analysis: { state: 'completed' },
      groups: [
        {
          group_id: 'L1_s_g1',
          group_number: 1,
          label_display: '合成张工',
          has_group_label: true,
          confirmed: false,
          segment_count: 10,
          confirmed_count: 4,
          tentative_count: 6,
          legacy_review_count: 0,
          group_state_token: 'tok-grp-z-01',
        },
        {
          group_id: 'L1_s_g2',
          group_number: 2,
          label_display: '合成李工',
          has_group_label: true,
          confirmed: false,
          segment_count: 7,
          confirmed_count: 2,
          tentative_count: 5,
          legacy_review_count: 0,
          group_state_token: 'tok-grp-l-02',
        },
        {
          group_id: 'L1_s_g3',
          group_number: 3,
          label_display: '声音 3',
          has_group_label: false,
          confirmed: false,
          suggested_profile_id: 'a'.repeat(32),
          suggested_name: '合成周工',
          segment_count: 3,
          confirmed_count: 0,
          tentative_count: 0,
          legacy_review_count: 0,
          group_state_token: 'tok-grp-s-03',
        },
      ],
      segments: {
        'seg-t1': {
          quality: 'speech',
          group: 'L1_s_g1',
          group_number: 1,
          state: 'tentative_group',
          tentative_display_name: '合成张工',
          voiced_ms: 3100,
          can_enroll: true,
          segment_state_token: 'tok-seg-t1',
          group_state_token: 'tok-grp-z-01',
        },
        'seg-c1': {
          quality: 'speech',
          group: 'L1_s_g1',
          group_number: 1,
          state: 'confirmed',
          display_name: '合成张工',
          voiced_ms: 3400,
          can_enroll: true,
          segment_state_token: 'tok-seg-c1',
          group_state_token: 'tok-grp-z-01',
        },
      },
      can_undo: true,
      active_profile_count: 1,
    }

    const onApplyLabel = vi.fn().mockResolvedValue(undefined)
    render(
      <>
        <SpeakerLocalBar
          meetingId="m-follow"
          view={view}
          loading={false}
          modelsInstalled
          isListening={liveFollowMode}
          liveFollowMode={liveFollowMode}
          isImporting={false}
          selectedFilter="all"
          onFilterChange={() => {}}
          onToggleMeetingEnabled={vi.fn().mockResolvedValue(undefined)}
          onAnalyze={vi.fn().mockResolvedValue(undefined)}
          onUndo={vi.fn().mockResolvedValue(undefined)}
          onApplyLabel={onApplyLabel}
          onOpenSpeakerSettings={() => {}}
          onNamedExport={vi.fn().mockResolvedValue({ filename: 'out.md', content: '# out' })}
        />
        <SpeakerSegmentBadge
          info={view.segments['seg-t1']}
          isOpen={false}
          liveFollowMode={liveFollowMode}
          onToggleOpen={() => {}}
          onConfirmSuggestion={() => {}}
          onRejectSuggestion={() => {}}
          onConfirmTentative={() => {}}
        />
      </>,
    )

    // First-time unnamed suggestion always stays visible in both modes.
    expect(screen.getByText('声音 3 · 建议：合成周工')).toBeVisible()

    if (liveFollowMode) {
      expect(screen.queryByTestId('speaker-post-meeting-confirm-bar')).toBeNull()
      expect(screen.queryByText(/待核对/)).toBeNull()
      expect(screen.queryByRole('button', { name: /确认新增/ })).toBeNull()
      expect(screen.queryByLabelText('确认同组新增为合成张工')).toBeNull()
      expect(screen.getAllByText('合成张工').length).toBeGreaterThanOrEqual(2)
      expect(screen.getByText('合成李工')).toBeVisible()
    } else {
      const bar = screen.getByTestId('speaker-post-meeting-confirm-bar')
      expect(bar).toHaveTextContent('本场有 2 组共 11 句同组跟随发言待锁定实名')
      expect(bar).toHaveTextContent('合成张工 6 句、合成李工 5 句')
      expect(screen.getByText('同组待核对：合成张工')).toBeVisible()
      expect(screen.getByLabelText('确认同组新增为合成张工')).toBeVisible()
      const batchBtn = screen.getByRole('button', { name: '一键确认全部 11 句' })
      expect(batchBtn.className).toContain('mac-btn-primary')
      fireEvent.click(batchBtn)
      await waitFor(() =>
        expect(onApplyLabel).toHaveBeenCalledWith({
          action: 'confirm_all_tentative',
          expected_tentative_token: 'tok-tentative-batch-001',
        }),
      )
    }
  })

  it('post-meeting sign-off coordinates with offline AHC state and reveals collapsed pending groups past 8', () => {
    const groups = Array.from({ length: 10 }, (_, idx) => ({
      group_id: `L1_s_g${idx + 1}`,
      group_number: idx + 1,
      label_display: idx === 9 ? '合成第十人' : `声音 ${idx + 1}`,
      has_group_label: idx === 9,
      confirmed: false,
      segment_count: 20 - idx,
      confirmed_count: idx === 9 ? 1 : 0,
      tentative_count: idx === 9 ? 3 : 0,
      group_state_token: `tok-g-${idx + 1}`,
    }))
    const baseView: SpeakerLocalMeetingView = {
      schema_version: 3,
      feature_enabled: true,
      enabled: true,
      match_enabled: true,
      version: 2,
      can_analyze: true,
      tentative_state_token: 'tok-batch-10',
      analysis: { state: 'idle' },
      groups,
      segments: {},
      can_undo: false,
      active_profile_count: 0,
    }
    const commonProps = {
      meetingId: 'm-10',
      loading: false,
      modelsInstalled: true,
      isListening: false,
      liveFollowMode: false,
      isImporting: false,
      selectedFilter: 'all' as const,
      onFilterChange: () => {},
      onToggleMeetingEnabled: vi.fn().mockResolvedValue(undefined),
      onAnalyze: vi.fn().mockResolvedValue(undefined),
      onUndo: vi.fn().mockResolvedValue(undefined),
      onApplyLabel: vi.fn().mockResolvedValue(undefined),
      onOpenSpeakerSettings: () => {},
      onNamedExport: vi.fn().mockResolvedValue({ filename: 'x.md', content: '# x' }),
    }
    const { rerender } = render(<SpeakerLocalBar {...commonProps} view={baseView} />)
    const bar = screen.getByTestId('speaker-post-meeting-confirm-bar')
    expect(bar).toHaveTextContent('合成第十人 3 句')
    expect(bar).toHaveTextContent('建议先点「重新分析发言人」校准分组')
    const batchBtn = screen.getByRole('button', { name: '一键确认全部 3 句' })
    expect(batchBtn.className).toContain('mac-btn-secondary')
    fireEvent.click(screen.getByRole('button', { name: '展开全部声音组' }))
    expect(screen.getByText('合成第十人 · 待核对 3')).toBeVisible()

    // While offline analysis is running, batch confirmation is disabled and status updates.
    rerender(<SpeakerLocalBar {...commonProps} view={{ ...baseView, analysis: { state: 'running' } }} />)
    expect(screen.getByTestId('speaker-post-meeting-confirm-bar')).toHaveTextContent('正在重新分析校准发言人分组')
    expect(screen.getByRole('button', { name: '一键确认全部 3 句' })).toBeDisabled()
  })

  it('preserves 修改名称 prefill, 恢复匿名, and locked chip color on tentative or partially-cleared named groups', () => {
    const view: SpeakerLocalMeetingView = {
      schema_version: 3,
      feature_enabled: true,
      enabled: true,
      match_enabled: true,
      version: 3,
      can_analyze: false,
      tentative_state_token: 'tok-named-01',
      analysis: { state: 'completed' },
      groups: [
        {
          group_id: 'L1_s_g1',
          group_number: 1,
          label_display: '合成张工',
          has_group_label: true,
          confirmed: false,
          segment_count: 6,
          confirmed_count: 2,
          tentative_count: 4,
          group_state_token: 'tok-g1',
        },
        {
          group_id: 'L1_s_g2',
          group_number: 2,
          label_display: '合成李工',
          has_group_label: true,
          confirmed: false,
          segment_count: 3,
          confirmed_count: 2,
          tentative_count: 0,
          group_state_token: 'tok-g2',
        },
      ],
      segments: {},
      can_undo: false,
      active_profile_count: 0,
    }
    render(
      <SpeakerLocalBar
        meetingId="m-named"
        view={view}
        loading={false}
        modelsInstalled
        isListening
        liveFollowMode
        isImporting={false}
        selectedFilter="group:L1_s_g1"
        onFilterChange={() => {}}
        onToggleMeetingEnabled={vi.fn().mockResolvedValue(undefined)}
        onAnalyze={vi.fn().mockResolvedValue(undefined)}
        onUndo={vi.fn().mockResolvedValue(undefined)}
        onApplyLabel={vi.fn().mockResolvedValue(undefined)}
        onOpenSpeakerSettings={() => {}}
        onNamedExport={vi.fn().mockResolvedValue({ filename: 'x.md', content: '# x' })}
      />,
    )
    // Partially cleared named group (tentative_count=0, confirmed_count=2) gets locked green styling.
    const liChip = screen.getByRole('button', { name: /合成李工/ })
    expect(liChip.className).toContain('var(--success-line)')
    // Selected tentative named group shows passive breakdown, 修改名称 with prefill, and 恢复匿名 (no extra lock button).
    expect(screen.getByText(/已锁定 2 句 · 同组跟随 4 句/)).toBeVisible()
    expect(screen.queryByRole('button', { name: /锁定本组跟随/ })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '修改名称' }))
    expect(screen.getByPlaceholderText(/输入发言人称呼/)).toHaveValue('合成张工')
    expect(screen.getByRole('button', { name: '恢复匿名' })).toBeVisible()
  })

  it('read-only export scope guard explains locked vs followed counts, counts ungrouped confirmed rows, and auto-closes cleanly', async () => {
    const onNamedExport = vi.fn().mockResolvedValue({ filename: 'real.md', content: '# real' })
    const onApplyLabel = vi.fn().mockResolvedValue(undefined)
    const view: SpeakerLocalMeetingView = {
      schema_version: 3,
      feature_enabled: true,
      enabled: true,
      match_enabled: true,
      version: 4,
      can_analyze: false,
      tentative_state_token: 'tok-exp-01',
      analysis: { state: 'idle' },
      groups: [
        {
          group_id: 'L1_s_g1',
          group_number: 1,
          label_display: '合成张工',
          has_group_label: true,
          confirmed: false,
          segment_count: 5,
          confirmed_count: 2,
          tentative_count: 3,
          group_state_token: 'tok-g1',
        },
      ],
      segments: {
        s1: { quality: 'speech', group: 'L1_s_g1', group_number: 1, state: 'confirmed', display_name: '合成张工', voiced_ms: 3000, can_enroll: true },
        s2: { quality: 'speech', group: 'L1_s_g1', group_number: 1, state: 'confirmed', display_name: '合成张工', voiced_ms: 3000, can_enroll: true },
        s3: { quality: 'speech', group: null, group_number: null, state: 'confirmed', display_name: '合成单句人', voiced_ms: 3000, can_enroll: false },
        s4: { quality: 'speech', group: 'L1_s_g1', group_number: 1, state: 'tentative_group', tentative_display_name: '合成张工', voiced_ms: 3000, can_enroll: true },
      },
      can_undo: false,
      active_profile_count: 0,
    }
    const baseProps = {
      meetingId: 'm-exp',
      loading: false,
      modelsInstalled: true,
      isListening: true,
      liveFollowMode: true,
      isImporting: false,
      selectedFilter: 'all' as const,
      onFilterChange: () => {},
      onToggleMeetingEnabled: vi.fn().mockResolvedValue(undefined),
      onAnalyze: vi.fn().mockResolvedValue(undefined),
      onUndo: vi.fn().mockResolvedValue(undefined),
      onApplyLabel,
      onOpenSpeakerSettings: () => {},
      onNamedExport,
    }
    const { rerender } = render(<SpeakerLocalBar {...baseProps} view={view} />)
    fireEvent.click(screen.getByRole('button', { name: '发言人操作菜单' }))
    fireEvent.click(screen.getByRole('button', { name: '导出实名阅读稿' }))
    const guard = screen.getByRole('group', { name: '实名阅读稿导出范围确认' })
    expect(guard).toHaveTextContent('1 组共 3 句同组跟随发言尚未锁定实名')
    // Includes 2 grouped confirmed + 1 ungrouped confirmed = 3 confirmed segments!
    const proceedBtn = screen.getByRole('button', { name: '仅导出已确认的 3 句（其余匿名）' })
    expect(onNamedExport).not.toHaveBeenCalled()
    expect(onApplyLabel).not.toHaveBeenCalled()

    // Disabling meeting speaker recognition auto-closes the export guard.
    rerender(<SpeakerLocalBar {...baseProps} view={{ ...view, enabled: false }} />)
    expect(screen.queryByRole('group', { name: '实名阅读稿导出范围确认' })).toBeNull()

    // Re-open and proceed with read-only export (never calls onApplyLabel).
    rerender(<SpeakerLocalBar {...baseProps} view={view} />)
    fireEvent.click(screen.getByRole('button', { name: '发言人操作菜单' }))
    fireEvent.click(screen.getByRole('button', { name: '导出实名阅读稿' }))
    fireEvent.click(screen.getByRole('button', { name: '仅导出已确认的 3 句（其余匿名）' }))
    await waitFor(() => expect(onNamedExport).toHaveBeenCalledTimes(1))
    expect(onApplyLabel).not.toHaveBeenCalled()
    expect(screen.queryByRole('group', { name: '实名阅读稿导出范围确认' })).toBeNull()
  })

  it('distills live bar into a single quiet row with neutral unselected follow chips and floating segment popover', () => {
    const view: SpeakerLocalMeetingView = {
      schema_version: 3,
      feature_enabled: true,
      enabled: true,
      match_enabled: true,
      version: 5,
      can_analyze: true,
      tentative_state_token: 'tok-distill-01',
      analysis: { state: 'idle' },
      groups: [
        {
          group_id: 'L1_s_g1',
          group_number: 1,
          label_display: '合成张工',
          has_group_label: true,
          confirmed: false,
          segment_count: 6,
          confirmed_count: 2,
          tentative_count: 4,
          group_state_token: 'tok-g1',
        },
      ],
      segments: {
        s1: {
          quality: 'speech',
          group: 'L1_s_g1',
          group_number: 1,
          state: 'tentative_group',
          tentative_display_name: '合成张工',
          voiced_ms: 3500,
          can_enroll: true,
          segment_state_token: 'tok-s1',
          group_state_token: 'tok-g1',
        },
      },
      can_undo: false,
      active_profile_count: 0,
    }
    const segs = [
      {
        segment_id: 's1',
        revision: 1,
        meeting_id: 'm-distill',
        type: 'transcript.final',
        source: 'system',
        text: '合成张工：单行顶栏与锚定浮层不推挤转写流。',
      },
    ]

    render(
      <>
        <SpeakerLocalBar
          meetingId="m-distill"
          view={view}
          segments={segs}
          loading={false}
          modelsInstalled
          isListening={false}
          liveFollowMode
          isImporting={false}
          selectedFilter="all"
          onFilterChange={() => {}}
          onToggleMeetingEnabled={vi.fn().mockResolvedValue(undefined)}
          onAnalyze={vi.fn().mockResolvedValue(undefined)}
          onUndo={vi.fn().mockResolvedValue(undefined)}
          onApplyLabel={vi.fn().mockResolvedValue(undefined)}
          onOpenSpeakerSettings={() => {}}
          onNamedExport={vi.fn().mockResolvedValue({ filename: 'x.md', content: '# x' })}
        />
        <TranscriptPane
          meeting={{ id: 'm-distill', title: '合成会议', state: 'active' }}
          effectiveTheme="light"
          segments={segs}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={false}
          focusedSegmentId={null}
          selectedQuestionId={null}
          isListening={false}
          onFollowLatestChange={() => {}}
          onLoadOlder={() => {}}
          onReturnToLatest={() => {}}
          onInspectSegment={() => {}}
          onSelectQuestion={() => {}}
          onAddUtterance={vi.fn().mockResolvedValue(undefined)}
          onOpenQuestionFromComposer={() => {}}
          speakerLocalView={view}
          speakerModelsInstalled
          speakerLiveFollowMode
          onApplySpeakerLabel={vi.fn().mockResolvedValue(undefined)}
          onEnrollVoiceprint={vi.fn().mockResolvedValue(undefined)}
        />
      </>,
    )

    // No loud primary analyze button directly on the live bar; tucked inside 操作 menu.
    expect(screen.queryByRole('button', { name: '重新分析发言人' })).toBeNull()
    const chipsContainer = screen.getByTestId('speaker-filter-chips')
    expect(chipsContainer.className).toContain('flex-nowrap')
    expect(chipsContainer.className).toContain('overflow-x-auto')
    expect(chipsContainer.className).toContain('overflow-y-hidden')
    expect(chipsContainer.parentElement?.className).toContain('flex-nowrap')
    expect(chipsContainer.parentElement?.className).not.toContain('flex-wrap')

    const zhangChip = screen.getByRole('button', { name: /合成张工\s*6/ })
    expect(zhangChip.className).toContain('bg-[var(--raised)]')
    expect(zhangChip.className).not.toContain('bg-[var(--accent-soft)]')

    // Export scope guard anchors directly below the primary bar row (top-full, never hardcoded top-[40px]).
    fireEvent.click(screen.getByRole('button', { name: '发言人操作菜单' }))
    fireEvent.click(screen.getByRole('button', { name: '导出实名阅读稿' }))
    const exportGuard = screen.getByRole('group', { name: '实名阅读稿导出范围确认' })
    expect(exportGuard.className).toContain('top-full')
    expect(exportGuard.className).not.toContain('top-[40px]')
    fireEvent.click(screen.getByRole('button', { name: '取消' }))

    // Clicking the transcript badge opens a portal-anchored floating dialog without injecting into the row.
    const row = document.querySelector('[data-segment-id="s1"]')!
    const badge = row.querySelector('[data-speaker-badge-seg="s1"]')!
    fireEvent.click(badge)
    const dialog = screen.getByRole('dialog', { name: '发言人标注与声纹登记' })
    expect(dialog).toHaveAttribute('data-anchored', 'true')
    expect(row.contains(dialog)).toBe(false)
    expect(screen.queryByText(/原话 ·/)).toBeNull()
    expect(screen.getByRole('radio', { name: '仅此句' })).toBeChecked()

    // Pressing Escape dismisses the floating popover cleanly.
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('dialog', { name: '发言人标注与声纹登记' })).toBeNull()
  })

  it('scrolls off-screen badge into view and clamps floating popover top within viewport bounds', () => {
    const view: SpeakerLocalMeetingView = {
      schema_version: 3,
      feature_enabled: true,
      enabled: true,
      match_enabled: true,
      version: 8,
      can_analyze: false,
      analysis: { state: 'idle' },
      groups: [
        {
          group_id: 'L1_s_g1',
          group_number: 1,
          label_display: '合成张工',
          has_group_label: true,
          confirmed: false,
          segment_count: 6,
          confirmed_count: 1,
          tentative_count: 5,
          group_state_token: 'tok-g1',
        },
      ],
      segments: {
        s1: {
          quality: 'speech',
          group: 'L1_s_g1',
          group_number: 1,
          state: 'tentative_group',
          tentative_display_name: '合成张工',
          voiced_ms: 3000,
          can_enroll: true,
          segment_state_token: 'tok-s1',
        },
      },
      can_undo: false,
      active_profile_count: 0,
    }
    const segs: TranscriptSegment[] = [
      {
        id: 's1',
        segment_id: 's1',
        meeting_id: 'm-clamp',
        type: 'transcript.final',
        source: 'system',
        text: '合成张工：这条消息位于当前可视区域上方。',
        ts_ms: 1700000000000,
        revision: 1,
      },
    ]
    const scrollSpy = vi.fn()
    const origScrollIntoView = HTMLElement.prototype.scrollIntoView
    const origGetRect = HTMLElement.prototype.getBoundingClientRect
    HTMLElement.prototype.scrollIntoView = scrollSpy
    HTMLElement.prototype.getBoundingClientRect = function (this: HTMLElement) {
      if (this.getAttribute('data-speaker-badge-seg') === 's1') {
        return { x: 180, y: -400, top: -400, bottom: -376, left: 180, right: 260, width: 80, height: 24, toJSON: () => ({}) } as DOMRect
      }
      if (this.getAttribute('data-transcript-scroller') === 'true') {
        return { x: 0, y: 200, top: 200, bottom: 700, left: 0, right: 800, width: 800, height: 500, toJSON: () => ({}) } as DOMRect
      }
      return origGetRect.call(this)
    }
    try {
      render(
        <TranscriptPane
          meeting={{ id: 'm-clamp', title: '合成会议', state: 'active' }}
          effectiveTheme="light"
          segments={segs}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest
          focusedSegmentId={null}
          selectedQuestionId={null}
          isListening={false}
          onFollowLatestChange={() => {}}
          onLoadOlder={() => {}}
          onReturnToLatest={() => {}}
          onInspectSegment={() => {}}
          onSelectQuestion={() => {}}
          onAddUtterance={vi.fn().mockResolvedValue(undefined)}
          onOpenQuestionFromComposer={() => {}}
          speakerLocalView={view}
          speakerModelsInstalled
          speakerLiveFollowMode
          onApplySpeakerLabel={vi.fn().mockResolvedValue(undefined)}
          onEnrollVoiceprint={vi.fn().mockResolvedValue(undefined)}
        />,
      )
      fireEvent.click(document.querySelector('[data-speaker-badge-seg="s1"]')!)
      expect(scrollSpy).toHaveBeenCalledWith({ block: 'center' })
      const dialog = screen.getByRole('dialog', { name: '发言人标注与声纹登记' })
      expect(parseFloat(dialog.style.top)).toBeGreaterThanOrEqual(16)
    } finally {
      HTMLElement.prototype.scrollIntoView = origScrollIntoView
      HTMLElement.prototype.getBoundingClientRect = origGetRect
    }
  })

  it('inline group rename strip omits duplicate 组内原话 box when group has not changed', () => {
    const view: SpeakerLocalMeetingView = {
      schema_version: 3,
      feature_enabled: true,
      enabled: true,
      match_enabled: true,
      version: 6,
      can_analyze: false,
      analysis: { state: 'idle' },
      groups: [
        {
          group_id: 'L1_s_g1',
          group_number: 1,
          label_display: '合成张工',
          has_group_label: true,
          confirmed: true,
          segment_count: 3,
          confirmed_count: 3,
          tentative_count: 0,
          group_state_token: 'tok-g1',
        },
      ],
      segments: {
        s1: { quality: 'speech', group: 'L1_s_g1', group_number: 1, state: 'confirmed', display_name: '合成张工', voiced_ms: 3000, can_enroll: true },
      },
      can_undo: false,
      active_profile_count: 0,
    }
    render(
      <SpeakerLocalBar
        meetingId="m-inline-rename"
        view={view}
        segments={[{ segment_id: 's1', source: 'system', text: '合成原话不应重复出现' }]}
        loading={false}
        modelsInstalled
        isListening={false}
        liveFollowMode
        isImporting={false}
        selectedFilter="group:L1_s_g1"
        onFilterChange={() => {}}
        onToggleMeetingEnabled={vi.fn().mockResolvedValue(undefined)}
        onAnalyze={vi.fn().mockResolvedValue(undefined)}
        onUndo={vi.fn().mockResolvedValue(undefined)}
        onApplyLabel={vi.fn().mockResolvedValue(undefined)}
        onOpenSpeakerSettings={() => {}}
        onNamedExport={vi.fn().mockResolvedValue({ filename: 'x.md', content: '# x' })}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: '修改名称' }))
    expect(screen.queryByText(/组内原话/)).toBeNull()
    expect(screen.getByLabelText('输入发言人称呼')).toHaveValue('合成张工')
  })

  it('enforces mutual exclusion, outside mousedown dismissal, and Escape dismissal across history, enroll, export, and ops floating popovers', () => {
    const view: SpeakerLocalMeetingView = {
      schema_version: 3,
      feature_enabled: true,
      enabled: true,
      match_enabled: true,
      version: 7,
      can_analyze: true,
      history_consent_required: true,
      consent_token: 'tok-history-1',
      tentative_state_token: 'tok-tent-1',
      analysis: { state: 'idle' },
      groups: [
        {
          group_id: 'L1_m_g1',
          group_number: 1,
          label_display: '合成张工',
          has_group_label: true,
          confirmed: false,
          segment_count: 2,
          confirmed_count: 1,
          tentative_count: 1,
          group_state_token: 'tok-g1',
        },
      ],
      segments: {
        s1: {
          quality: 'speech',
          group: 'L1_m_g1',
          group_number: 1,
          state: 'confirmed',
          display_name: '合成张工',
          voiced_ms: 3600,
          can_enroll: true,
          segment_state_token: 'tok-s1',
        },
        s2: {
          quality: 'speech',
          group: 'L1_m_g1',
          group_number: 1,
          state: 'tentative_group',
          tentative_display_name: '合成张工',
          voiced_ms: 3200,
          can_enroll: true,
          segment_state_token: 'tok-s2',
        },
      },
      can_undo: false,
      active_profile_count: 0,
    }
    const { container } = render(
      <div>
        <div data-testid="outside-transcript-area">合成转写区</div>
        <SpeakerLocalBar
          meetingId="m-floating-mutex"
          view={view}
          segments={[
            { segment_id: 's1', source: 'microphone', text: '合成单人清晰样本句一' },
            { segment_id: 's2', source: 'microphone', text: '合成同组跟随样本句二' },
          ]}
          loading={false}
          modelsInstalled
          isListening={false}
          liveFollowMode
          isImporting={false}
          selectedFilter="group:L1_m_g1"
          onFilterChange={() => {}}
          onToggleMeetingEnabled={vi.fn().mockResolvedValue(undefined)}
          onAnalyze={vi.fn().mockResolvedValue(undefined)}
          onUndo={vi.fn().mockResolvedValue(undefined)}
          onApplyLabel={vi.fn().mockResolvedValue(undefined)}
          onEnrollVoiceprint={vi.fn().mockResolvedValue({ profile_id: 'a'.repeat(32), display_name: '合成张工' })}
          onOpenSpeakerSettings={() => {}}
          onNamedExport={vi.fn().mockResolvedValue({ filename: 'x.md', content: '# x' })}
        />
      </div>,
    )

    // 1. Open history consent popover -> Escape dismisses it
    fireEvent.click(screen.getByRole('button', { name: '发言人操作菜单' }))
    fireEvent.click(screen.getByRole('button', { name: '重新分析发言人' }))
    expect(screen.getByRole('group', { name: '整场录音分析授权' })).toBeVisible()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('group', { name: '整场录音分析授权' })).toBeNull()

    // 2. Re-open history consent popover -> opening enroll popover closes history consent (no stacked z-40 cards)
    fireEvent.click(screen.getByRole('button', { name: '发言人操作菜单' }))
    fireEvent.click(screen.getByRole('button', { name: '重新分析发言人' }))
    expect(screen.getByRole('group', { name: '整场录音分析授权' })).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '记住TA的声纹' }))
    expect(screen.queryByRole('group', { name: '整场录音分析授权' })).toBeNull()
    expect(screen.getByTestId('speaker-bar-enroll-preview')).toBeVisible()

    // 3. Clicking [操作 ▾] closes enroll popover so the two right-5 popovers never overlap
    fireEvent.click(screen.getByRole('button', { name: '发言人操作菜单' }))
    expect(screen.queryByTestId('speaker-bar-enroll-preview')).toBeNull()
    expect(screen.getByRole('menu', { name: '发言人操作' })).toBeVisible()

    // 4. Open history consent popover -> outside mousedown dismisses it
    fireEvent.click(screen.getByRole('button', { name: '重新分析发言人' }))
    expect(screen.getByRole('group', { name: '整场录音分析授权' })).toBeVisible()
    fireEvent.mouseDown(container.querySelector('[data-testid="outside-transcript-area"]')!)
    expect(screen.queryByRole('group', { name: '整场录音分析授权' })).toBeNull()

    // 5. Open enroll popover -> outside mousedown and Escape both dismiss it
    fireEvent.click(screen.getByRole('button', { name: '记住TA的声纹' }))
    expect(screen.getByTestId('speaker-bar-enroll-preview')).toBeVisible()
    fireEvent.mouseDown(container.querySelector('[data-testid="outside-transcript-area"]')!)
    expect(screen.queryByTestId('speaker-bar-enroll-preview')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: '记住TA的声纹' }))
    expect(screen.getByTestId('speaker-bar-enroll-preview')).toBeVisible()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByTestId('speaker-bar-enroll-preview')).toBeNull()
  })

  it('surfaces vault_warning, wakes coordinator on applyLabel, debounces wildcard dirty refresh, and guards NFKC duplicate enrollment names', async () => {
    const postMessage = mockNativePost()
    const existingProfile: SpeakerLocalProfile = {
      profile_id: 'c'.repeat(32),
      display_name: '合成周工 A',
      state: 'active',
      version: 1,
      active_samples: 1,
      pending_samples: 0,
      failed_samples: 0,
      cleanup_pending_samples: 0,
      source_meeting_count: 1,
      samples: [],
    }

    // 1. useSpeakerLocalMeeting.applyLabel wakes native SpeakerLocalCoordinator immediately
    const labelApi = vi.fn(async (path: string, opts?: { method?: string }) => {
      if (path.endsWith('/speaker-local') && !opts?.method) {
        return {
          feature_enabled: true,
          enabled: true,
          match_enabled: true,
          version: 1,
          can_analyze: false,
          analysis: { state: 'idle' },
          groups: [
            {
              group_id: 'L1_m_g1',
              group_number: 1,
              label_display: '声音 1',
              confirmed: false,
              segment_count: 1,
              group_state_token: 'tok-g1',
            },
          ],
          segments: {},
          can_undo: false,
          active_profile_count: 1,
          vault_warning: '检测到声纹档案「合成甲」与「合成乙」的已存样本高度重合，可能导致实时识别因歧义自动隐去；建议在「设置 → 发言人识别」移除混入他人声音的样本。',
        } satisfies SpeakerLocalMeetingView
      }
      if (path.endsWith('/speaker-local/profiles')) {
        return { profiles: [existingProfile] }
      }
      if (path.endsWith('/speaker-local/label') && opts?.method === 'POST') {
        return {
          feature_enabled: true,
          enabled: true,
          match_enabled: true,
          version: 2,
          can_analyze: false,
          analysis: { state: 'idle' },
          groups: [
            {
              group_id: 'L1_m_g1',
              group_number: 1,
              label_display: '合成周工',
              confirmed: true,
              segment_count: 1,
              group_state_token: 'tok-g1-2',
            },
          ],
          segments: {},
          can_undo: true,
          active_profile_count: 1,
        } satisfies SpeakerLocalMeetingView
      }
      throw new Error(`unexpected ${path}`)
    })

    const { result, unmount: unmountHook } = renderHook(() =>
      useSpeakerLocalMeeting({
        meetingId: 'm-wake',
        api: labelApi as never,
        enabledByContext: true,
        featureEnabledHint: true,
        meetingState: 'active',
        isListening: true,
        isImporting: false,
        lastFinalSegmentKey: 'seg-1:1',
      }),
    )
    await waitFor(() => expect(result.current.view?.enabled).toBe(true))
    postMessage.mockClear()
    await result.current.applyLabel({
      action: 'name_group',
      group_id: 'L1_m_g1',
      display_name: '合成周工',
      expected_group_token: 'tok-g1',
    })
    expect(postMessage).toHaveBeenCalledWith({ action: 'wakeSpeakerLocal' })
    unmountHook()

    // 2. SpeakerLocalBar renders vault_warning & SpeakerVoiceprintForm guards NFKC duplicate names with 1-click append switch
    const onEnroll = vi.fn().mockResolvedValue({ profile_id: 'c'.repeat(32), display_name: '合成周工' })
    const onApplyLabel = vi.fn().mockRejectedValueOnce(new ApiError('令牌已更新', 409)).mockResolvedValue(undefined)
    const barView: SpeakerLocalMeetingView = {
      feature_enabled: true,
      enabled: true,
      match_enabled: true,
      version: 1,
      can_analyze: false,
      analysis: { state: 'idle' },
      groups: [
        {
          group_id: 'L1_m_g1',
          group_number: 1,
          label_display: '声音 1',
          confirmed: false,
          segment_count: 1,
          group_state_token: 'tok-g1',
        },
      ],
      segments: {
        'seg-1': {
          quality: 'speech',
          group: 'L1_m_g1',
          group_number: 1,
          state: 'anonymous',
          voiced_ms: 4200,
          can_enroll: true,
          segment_state_token: 'tok-seg-1',
        },
      },
      can_undo: false,
      active_profile_count: 1,
      vault_warning: '本机钥匙串声纹密钥暂不可读（可能处于锁定或未授权状态），声纹建议已暂停；解锁钥匙串后将自动恢复。',
    }
    const { unmount: unmountBar } = render(
      <SpeakerLocalBar
        meetingId="m-dup"
        view={barView}
        profiles={[existingProfile]}
        segments={[
          {
            segment_id: 'seg-1',
            source: 'microphone',
            text: '这是单人清晰采样原话',
            occurred_at: '10:05:00',
          },
        ]}
        loading={false}
        modelsInstalled
        isListening
        isImporting={false}
        selectedFilter="group:L1_m_g1"
        onFilterChange={vi.fn()}
        onToggleMeetingEnabled={vi.fn().mockResolvedValue(undefined)}
        onAnalyze={vi.fn().mockResolvedValue(undefined)}
        onUndo={vi.fn().mockResolvedValue(undefined)}
        onApplyLabel={onApplyLabel}
        onEnrollVoiceprint={onEnroll}
        onOpenSpeakerSettings={vi.fn()}
        onNamedExport={vi.fn().mockResolvedValue({ filename: 'x.md', content: '# x' })}
      />,
    )
    expect(screen.getByTestId('speaker-vault-warning')).toHaveTextContent('本机钥匙串声纹密钥暂不可读')
    fireEvent.click(screen.getByRole('button', { name: '记住TA的声纹' }))
    fireEvent.change(screen.getByPlaceholderText(/声纹档案称呼/), { target: { value: ' 合成周工　ａ ' } })
    const boxes = screen.getAllByRole('checkbox') as HTMLInputElement[]
    fireEvent.click(boxes[0])
    fireEvent.click(boxes[1])
    expect(screen.getByTestId('speaker-duplicate-profile-warning')).toHaveTextContent('已存在同名声纹档案「合成周工 A」')
    const saveBtn = screen.getByRole('button', { name: '保存本机声纹' })
    expect(saveBtn).toBeDisabled()

    // One-click switch to append mode re-selects existing profile; consent resets per safety rule, re-check and submit!
    fireEvent.click(screen.getByRole('button', { name: '改为补充到该档案' }))
    expect(screen.queryByTestId('speaker-duplicate-profile-warning')).toBeNull()
    const boxesAfter = screen.getAllByRole('checkbox') as HTMLInputElement[]
    fireEvent.click(boxesAfter[0])
    fireEvent.click(boxesAfter[1])
    fireEvent.click(screen.getByRole('button', { name: '保存本机声纹' }))

    // Enters retry mode when onApplyLabel returns 409; retry button MUST remain enabled despite profile existing!
    const retryBtn = await screen.findByRole('button', { name: '重试标注本场' })
    expect(retryBtn).toBeEnabled()
    expect(onEnroll).toHaveBeenCalledWith(expect.objectContaining({ profile_id: 'c'.repeat(32) }))
    unmountBar()

    // 3. SpeakerLocalSettingsTab renders vault_warning, ignores per-meeting dirty events, and refreshes on wildcard ""
    let profilesCalls = 0
    const settingsApi = vi.fn(async (path: string) => {
      if (path === '/live/v2/speaker-local/settings') {
        return { enabled: true, auto_enable_new_meetings: true, live_suggestions_enabled: true, version: 1 }
      }
      if (path === '/live/v2/speaker-local/profiles') {
        profilesCalls += 1
        return {
          profiles: [existingProfile],
          vault_warning:
            profilesCalls === 1
              ? '部分已存声纹加密样本缺失或校验未通过，为防止误匹配已暂停声纹建议；请在「设置 → 发言人识别」移除异常样本后重录。'
              : null,
        }
      }
      throw new Error(`unexpected ${path}`)
    })
    render(
      <SpeakerLocalSettingsTab
        api={settingsApi as never}
        effectiveTheme="dark"
        nativeAvailable
        nativeState={{ ready: true, speakerModels: { status: 'installed', supportedArchitecture: true, downloadedBytes: 59_872_965, totalBytes: 59_872_965 } }}
        onOpenTranscriptSource={vi.fn()}
      />,
    )
    expect(await screen.findByTestId('settings-speaker-vault-warning')).toHaveTextContent('部分已存声纹加密样本缺失或校验未通过')
    expect(profilesCalls).toBe(1)

    // Non-wildcard live ASR dirty notification MUST be ignored!
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: 'm-live-asr' } }))
      await act(async () => { await vi.advanceTimersByTimeAsync(380) })
      expect(profilesCalls).toBe(1)

      // Global wildcard "" notification triggers debounced reload and clears warning!
      window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: '' } }))
      await act(async () => { await vi.advanceTimersByTimeAsync(350) })
      await waitFor(() => expect(profilesCalls).toBe(2), { timeout: 1500 })
      await waitFor(() => expect(screen.queryByTestId('settings-speaker-vault-warning')).toBeNull())
    } finally {
      vi.useRealTimers()
    }
  })

  it('useSpeakerLocalMeeting refreshes profiles only on global wildcard dirty events, not per-meeting ASR events', async () => {
    let hookProfileCalls = 0
    const hookApi = vi.fn(async (path: string) => {
      if (path.endsWith('/speaker-local')) {
        return {
          schema_version: 2,
          feature_enabled: true,
          enabled: true,
          match_enabled: true,
          version: 1 + hookProfileCalls,
          can_analyze: true,
          suggestions_stale: false,
          analysis: { state: 'idle' as const },
          groups: [],
          segments: {},
          can_undo: false,
          active_profile_count: hookProfileCalls,
          vault_warning: null,
        }
      }
      if (path === '/live/v2/speaker-local/profiles') {
        hookProfileCalls += 1
        return {
          profiles: [
            {
              profile_id: 'a'.repeat(32),
              display_name: '合成林工',
              state: 'active' as const,
              active_samples: hookProfileCalls >= 2 ? 1 : 0,
              pending_samples: hookProfileCalls >= 2 ? 0 : 1,
              cleanup_pending_samples: 0,
              failed_samples: 0,
              source_meeting_count: 1,
              next_expiry: null,
              samples: [],
            },
          ],
          vault_warning: null,
        }
      }
      throw new Error(`unexpected ${path}`)
    })

    function HookProbe() {
      const state = useSpeakerLocalMeeting({
        api: hookApi as never,
        meetingId: 'm-dirty-probe',
        enabledByContext: true,
        featureEnabledHint: true,
        meetingState: 'ended',
        isListening: false,
        isImporting: false,
        lastFinalSegmentKey: '',
      })
      const p = state.profiles[0]
      return <div data-testid="probe-samples">{p ? `${p.active_samples}/${p.pending_samples}` : 'none'}</div>
    }

    render(<HookProbe />)
    await waitFor(() => expect(screen.getByTestId('probe-samples')).toHaveTextContent('0/1'))
    expect(hookProfileCalls).toBe(1)

    // Per-meeting live ASR dirty notification refreshes meeting view ONLY (zero extra /profiles requests).
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: 'm-dirty-probe' } }))
      await act(async () => { await vi.advanceTimersByTimeAsync(280) })
      expect(hookProfileCalls).toBe(1)

      // Global wildcard "" dirty notification (enrollment activation / sample failure) refreshes profiles live!
      window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: '' } }))
      await act(async () => { await vi.advanceTimersByTimeAsync(350) })
      await waitFor(() => expect(hookProfileCalls).toBe(2), { timeout: 1200 })
      await waitFor(() => expect(screen.getByTestId('probe-samples')).toHaveTextContent('1/0'))
    } finally {
      vi.useRealTimers()
    }
  })
})
