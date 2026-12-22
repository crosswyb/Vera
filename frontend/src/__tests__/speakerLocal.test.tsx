import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SpeakerLocalSettingsTab } from '../components/settings/SpeakerLocalSettingsTab'
import { SpeakerLocalBar } from '../components/meeting/SpeakerLocalBar'
import { SpeakerSegmentBadge, SpeakerSegmentPopover } from '../components/meeting/SpeakerSegmentControl'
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
    fireEvent.click(screen.getByRole('checkbox'))
    expect(submitBtn).toBeEnabled()
    fireEvent.click(submitBtn)
    await waitFor(() => {
      expect(onEnroll).toHaveBeenCalledWith({
        meeting_id: 'm-1',
        segment_id: 'seg-1',
        display_name: '合成张工',
        expiry_days: 180,
        consent_confirmed: true,
      })
    })
  })
})
