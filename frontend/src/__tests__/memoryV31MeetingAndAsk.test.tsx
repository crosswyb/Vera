import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { App } from '../App'
import { ApiError, clearApiEtagCache } from '../lib/api'
import type {
  AskTurn,
  LocalOnlyStatusResponse,
  LocalOnlySwitchNativeState,
  MeetingContinuityPayload,
  MeetingRecord,
  MeetingSnapshot,
} from '../lib/types'
import { TopBar } from '../components/layout/TopBar'
import { Sidebar } from '../components/layout/Sidebar'
import { MeetingView } from '../components/meeting/MeetingView'
import { MeetingLearning } from '../components/meeting/MeetingLearning'
import { MinutesWorkspace } from '../components/meeting/MinutesWorkspace'
import { QuestionsPane } from '../components/meeting/QuestionsPane'
import { VeraChatView, type VeraChatViewProps } from '../components/views/VeraChatView'
import {
  DataFlowCapsule,
  OriginalDateModal,
  PreMeetingSummaryCard,
  SourceQuoteDrawer,
  resolveEffectiveLocalOnlyState,
} from '../components/meeting/continuity'
import { buildMeetingViewProps } from './componentsFixture'
import type { LocalApi } from '../components/meeting/LocalMeetingMaterials'

function makeMeeting(overrides: Partial<MeetingRecord> = {}): MeetingRecord {
  return {
    id: 'm-star-7',
    title: '星桥生产部署同步',
    state: 'active',
    data_scope: 'real',
    input_kind: 'live',
    created_at: 1_767_000_000,
    permissions: {
      model: true,
      search: false,
      auto_search: false,
    },
    ...overrides,
  }
}

describe('V3.1 Production Frontend: DataFlowCapsule, TopBar & Sidebar', () => {
  it.each([
    [
      'blocks premature local_only flash when native cloudStopped is false',
      {
        targetMeetingId: 'm-star-7',
        nativeSwitch: {
          meetingId: 'm-star-7',
          captureEpoch: 'ep-1',
          state: 'local_only',
          label: '仅本机',
          cloudStopped: false,
          bufferCleared: true,
          fallbackProvider: 'qwen_local',
          reason: null,
        } as LocalOnlySwitchNativeState,
        backendStatus: null,
        pendingSwitchMeetingId: 'm-star-7',
      },
      'stopping_external',
    ],
    [
      'shows local_only only after verified cloudStopped && bufferCleared receipt',
      {
        targetMeetingId: 'm-star-7',
        nativeSwitch: {
          meetingId: 'm-star-7',
          captureEpoch: 'ep-1',
          state: 'local_only',
          label: '仅本机',
          cloudStopped: true,
          bufferCleared: true,
          fallbackProvider: 'qwen_local',
          reason: null,
        } as LocalOnlySwitchNativeState,
        backendStatus: { active: true, state: 'local_only', verified: true } as LocalOnlyStatusResponse,
        pendingSwitchMeetingId: null,
      },
      'local_only',
    ],
    [
      'stays pending_verification if backend reports pending_verification',
      {
        targetMeetingId: 'm-star-7',
        nativeSwitch: {
          meetingId: 'm-star-7',
          captureEpoch: 'ep-1',
          state: 'local_only',
          label: '仅本机',
          cloudStopped: true,
          bufferCleared: true,
          fallbackProvider: 'qwen_local',
          reason: null,
        } as LocalOnlySwitchNativeState,
        backendStatus: { active: true, state: 'pending_verification', verified: false } as LocalOnlyStatusResponse,
        pendingSwitchMeetingId: null,
      },
      'pending_verification',
    ],
    [
      'stays stopping_external while pendingSwitchMeetingId awaits receipt',
      {
        targetMeetingId: 'm-star-7',
        nativeSwitch: null,
        backendStatus: { active: true, state: 'stopping_external', verified: false } as LocalOnlyStatusResponse,
        pendingSwitchMeetingId: 'm-star-7',
      },
      'stopping_external',
    ],
    [
      'stays resuming_cloud while native awaits DashScope task-started even after backend 200 normal',
      {
        targetMeetingId: 'm-star-7',
        nativeSwitch: {
          meetingId: 'm-star-7',
          captureEpoch: 'ep-1',
          state: 'resuming_cloud',
          label: '正在确认云转写恢复…',
          cloudStopped: true,
          bufferCleared: true,
          fallbackProvider: 'qwen_local',
          reason: null,
        } as LocalOnlySwitchNativeState,
        backendStatus: {
          active: false,
          state: 'normal',
          verified: true,
          cloud_audio_resumed: true,
          channels_enabled: { text_model: true, cloud_audio: true },
        } as LocalOnlyStatusResponse,
        pendingSwitchMeetingId: null,
      },
      'resuming_cloud',
    ],
  ] as const)('resolveEffectiveLocalOnlyState: %s', (_label, input, expected) => {
    expect(resolveEffectiveLocalOnlyState(input)).toBe(expected)
  })

  it('binds TopBar emergency stop to active recording meeting while browsing historical meeting, and supports channel-separated restore', async () => {
    const liveStar = makeMeeting({ id: 'm-star-7', title: '星桥生产部署同步', state: 'active' })
    const histQingshan = makeMeeting({ id: 'm-qingshan-1', title: '青杉样机验收评审', state: 'ended' })
    const onSwitch = vi.fn()
    const onReverify = vi.fn()
    const onResume = vi.fn().mockResolvedValue(undefined)

    const view = render(
      <TopBar
        route="meeting"
        meeting={histQingshan}
        effectiveTheme="light"
        themePreference="light"
        layout="a"
        nativeState={{ captureState: 'listening', meetingId: 'm-star-7' }}
        searchQuery=""
        searchInputRef={{ current: null }}
        meetingSearchResult={null}
        meetingSearchLoading={false}
        meetingSearchOpen={false}
        onSearchChange={vi.fn()}
        onSearchOpenChange={vi.fn()}
        onSelectSearchSegment={vi.fn()}
        onSelectSearchQuestion={vi.fn()}
        onOpenFullMeetingSearch={vi.fn()}
        onBackToMeetings={vi.fn()}
        onLayoutChange={vi.fn()}
        onToggleTheme={vi.fn()}
        onOpenUpdateSettings={vi.fn()}
        onSelectAudioSource={vi.fn()}
        flowTargetMeeting={liveStar}
        isControllingBackgroundRecording
        modelRecipientName="DeepSeek"
        modelRecipientUrl="https://api.deepseek.com"
        onSwitchToLocalOnly={onSwitch}
        onReverifyLocalOnly={onReverify}
        onResumeFromLocalOnly={onResume}
      />,
    )

    // Clicking '切到仅本机' while viewing 青杉 stops the active recording 星桥!
    fireEvent.click(screen.getByRole('button', { name: '切到仅本机' }))
    expect(onSwitch).toHaveBeenCalledWith(liveStar)

    // Pending verification exposes ONE single '重新核实' control
    view.rerender(
      <DataFlowCapsule
        targetMeeting={liveStar}
        isControllingBackgroundRecording
        effectiveTheme="dark"
        modelRecipientName="DeepSeek"
        nativeSwitch={{
          meetingId: 'm-star-7',
          captureEpoch: 'ep-1',
          state: 'pending_verification',
          label: '停止状态待核实',
          cloudStopped: false,
          bufferCleared: false,
          fallbackProvider: null,
          reason: 'timeout',
        }}
        backendStatus={{ active: true, state: 'pending_verification', verified: false }}
        pendingSwitchMeetingId={null}
        onSwitchToLocalOnly={onSwitch}
        onReverifyLocalOnly={onReverify}
        onResumeFromLocalOnly={onResume}
      />,
    )
    const reverifyButtons = screen.getAllByRole('button', { name: '重新核实' })
    expect(reverifyButtons).toHaveLength(1)
    fireEvent.click(reverifyButtons[0])
    expect(onReverify).toHaveBeenCalledWith(liveStar)

    // Verified local_only -> open explicit channel-separated restore modal (cloud audio OFF by default)
    view.rerender(
      <DataFlowCapsule
        targetMeeting={liveStar}
        isControllingBackgroundRecording={false}
        effectiveTheme="light"
        modelRecipientName="DeepSeek"
        nativeSwitch={{
          meetingId: 'm-star-7',
          captureEpoch: 'ep-1',
          state: 'local_only',
          label: '仅本机',
          cloudStopped: true,
          bufferCleared: true,
          fallbackProvider: 'qwen_local',
          reason: null,
        }}
        backendStatus={{
          active: true,
          state: 'local_only',
          verified: true,
          restricted_segment_count: 2,
          cloud_speech_target: {
            provider: 'dashscope',
            destination: 'wss://dashscope.aliyuncs.com/api-ws/v1/inference',
            settings_revision: 3,
            capture_epoch: 'ep-1',
            sources: ['system', 'microphone'],
          },
        }}
        pendingSwitchMeetingId={null}
        onSwitchToLocalOnly={onSwitch}
        onReverifyLocalOnly={onReverify}
        onResumeFromLocalOnly={onResume}
      />,
    )

    expect(screen.queryByTestId('local-only-restore-modal')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '恢复对外处理' }))
    expect(screen.getByTestId('local-only-restore-modal')).toBeVisible()

    const checkboxes = screen.getAllByRole('checkbox') as HTMLInputElement[]
    expect(checkboxes[0].checked).toBe(true) // text model checked by default
    expect(checkboxes[1].checked).toBe(false) // cloud audio unchecked by default!
    expect(screen.queryByTestId('restore-cloud-speech-disclosure')).toBeNull()

    // Restore cloud audio ONLY -> discloses localized sources, provider, destination & forwards binding fields
    fireEvent.click(checkboxes[0])
    fireEvent.click(checkboxes[1])
    const disclosure = screen.getByTestId('restore-cloud-speech-disclosure')
    expect(disclosure.textContent).toContain('系统音频、麦克风')
    expect(disclosure.textContent).toContain('阿里云百炼（DashScope）')
    expect(disclosure.textContent).toContain('wss://dashscope.aliyuncs.com/api-ws/v1/inference')
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '确认按所选通道恢复' }))
    })
    expect(onResume).toHaveBeenCalledWith(liveStar, {
      resumeTextModel: false,
      resumeCloudAudio: true,
      captureEpoch: 'ep-1',
      speechProvider: 'dashscope',
      speechDestination: 'wss://dashscope.aliyuncs.com/api-ws/v1/inference',
      speechSettingsRevision: 3,
      speechSources: ['system', 'microphone'],
    })
    expect(screen.queryByTestId('local-only-restore-modal')).toBeNull()
  })

  it('masks Sidebar live and recent meeting titles under displayShared without mutating meeting data', () => {
    const meetings = [
      makeMeeting({ id: 'm-live', title: '星桥机密架构对齐', state: 'active' }),
      makeMeeting({ id: 'm-old', title: '青杉样机验收评审', state: 'ended' }),
    ]
    render(
      <Sidebar
        collapsed={false}
        onToggleCollapsed={vi.fn()}
        route="meetings"
        activeMeetingId=""
        isOwner
        appVersion="0.3.1"
        meetings={meetings}
        recentIds={['m-old']}
        nativeState={{ captureState: 'listening', meetingId: 'm-live' }}
        serverOffsetMs={0}
        onNavigate={vi.fn()}
        onOpenNewMeeting={vi.fn()}
        onOpenImportAudio={vi.fn()}
        displayShared
      />,
    )
    expect(screen.queryByText(/星桥机密架构对齐/)).toBeNull()
    expect(screen.queryByText(/青杉样机验收评审/)).toBeNull()
    expect(screen.getByText('当前进行中的会议')).toBeVisible()
    expect(screen.getByText('最近会议 1')).toBeVisible()
    expect(meetings[0].title).toBe('星桥机密架构对齐')
    expect(meetings[1].title).toBe('青杉样机验收评审')
  })
})

describe('V3.1 Production Frontend: Meeting Continuity, Reminders, Undo, Original Date & R4-M3', () => {
  it('renders <=3-line PreMeetingSummaryCard, stays silent on generic meetings, hides in shared mode, and opens non-blocking SourceQuoteDrawer', () => {
    const onInspect = vi.fn()
    const continuity: MeetingContinuityPayload = {
      meeting_id: 'm-star-7',
      consent_mode: 'enabled',
      initiative_id: 'init-star',
      initiative: '星桥',
      pre_meeting_summary: {
        status: 'active',
        lines: [
          '生产环境定为三台，要求保留扩容位。',
          '进度：已到货待安排部署（尚未确认最终闭环）',
          '第三行额外内容',
          '第四行不应显示',
        ],
        source_refs: [
          {
            meeting_id: 'm-star-prev',
            meeting_title: '星桥生产配置定案会',
            meeting_date: '2026-11-25',
            segment_id: 'seg-e5',
            quote: '因为上次压测没过，生产环境最终改为三台，留扩容位。',
          },
        ],
      },
    }

    const view = render(
      <PreMeetingSummaryCard
        continuity={continuity}
        onInspectQuotes={onInspect}
      />,
    )
    expect(screen.getByTestId('pre-meeting-summary-card')).toBeVisible()
    expect(screen.getByText(/生产环境定为三台/)).toBeVisible()
    expect(screen.queryByText('第四行不应显示')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: '看当时原话' }))
    expect(onInspect).toHaveBeenCalledTimes(1)

    // Generic meeting without pre_meeting_summary stays completely silent
    view.rerender(
      <PreMeetingSummaryCard
        continuity={{ meeting_id: 'm-weekly', consent_mode: 'enabled', pre_meeting_summary: null }}
        onInspectQuotes={onInspect}
      />,
    )
    expect(screen.queryByTestId('pre-meeting-summary-card')).toBeNull()

    // Shared mode hides private summary and offers exit button
    const onExit = vi.fn()
    view.rerender(
      <PreMeetingSummaryCard
        continuity={continuity}
        displayShared
        onExitDisplayShared={onExit}
        onInspectQuotes={onInspect}
      />,
    )
    expect(screen.getByTestId('pre-meeting-shared-hidden')).toBeVisible()
    expect(screen.queryByText(/生产环境定为三台/)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '切回私人视图' }))
    expect(onExit).toHaveBeenCalledOnce()
  })

  it('unmounts SourceQuoteDrawer on close / Esc / displayShared and restores focus', () => {
    const trigger = document.createElement('button')
    document.body.appendChild(trigger)
    try {
      const onClose = vi.fn()
      const view = render(
        <SourceQuoteDrawer
          open
          title="星桥 · 当时原话"
          quotes={[
            {
              meeting_id: 'm-star-prev',
              meeting_title: '星桥生产配置定案会',
              meeting_date: '2026-11-25',
              segment_id: 'seg-e5',
              quote: '生产环境最终改为三台。',
            },
          ]}
          isRecordingLive
          returnFocusTo={trigger}
          onClose={onClose}
        />,
      )
      expect(screen.getByTestId('source-quote-drawer')).toBeVisible()
      expect(screen.getByText(/查看原话不中断录音/)).toBeVisible()
      fireEvent.keyDown(window, { key: 'Escape' })
      expect(onClose).toHaveBeenCalledOnce()

      view.rerender(
        <SourceQuoteDrawer
          open={false}
          title="星桥 · 当时原话"
          quotes={[]}
          returnFocusTo={trigger}
          onClose={onClose}
        />,
      )
      expect(screen.queryByTestId('source-quote-drawer')).toBeNull()
      expect(document.activeElement).toBe(trigger)
    } finally {
      trigger.remove()
    }
  })

  it('caps in-meeting reminders at 1, handles wrong_link -> 5s undo -> 409 conflict & timeout relink with fake timers', async () => {
    vi.useFakeTimers()
    try {
      const api = vi.fn(async (url: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
        if (url === '/live/v2/business-memory/corrections' && opts?.body?.action === 'wrong_link') {
          return { applied: true, undo_token: 'tok-undo-1', undo_window_seconds: 5 }
        }
        if (url === '/live/v2/business-memory/corrections' && opts?.body?.action === 'undo_correction') {
          throw new ApiError('记录已变化，暂时无法恢复', 409)
        }
        return { applied: true }
      }) as unknown as LocalApi

      const continuity: MeetingContinuityPayload = {
        meeting_id: 'm-star-7',
        consent_mode: 'enabled',
        active_reminders: [
          {
            id: 'rem-1',
            issue_id: 'issue-star',
            aspect_key: 'server_count',
            scope: '生产环境',
            active_version: 2,
            headline: '数量和上次定案不同',
            body: '11 月 25 日定为三台，本次提到两台。',
            source_refs: [{ meeting_id: 'm-star-prev', segment_id: 'seg-e5', quote: '改为三台' }],
          },
          {
            id: 'rem-2',
            issue_id: 'issue-second',
            headline: '第二条不应同时展示',
            body: '超限提醒',
          },
        ],
      }

      const onInspect = vi.fn()
      render(
        <QuestionsPane
          questions={[]}
          meetingId="m-star-7"
          selectedQuestionId={null}
          filter="all"
          isEnded={false}
          isOwner
          effectiveTheme="light"
          onFilterChange={vi.fn()}
          onSelectQuestion={vi.fn()}
          localApi={api}
          continuity={continuity}
          onInspectContinuityQuotes={onInspect}
        />,
      )

      // Strict max-1 reminder on screen!
      expect(screen.getAllByTestId('in-meeting-reminder-card')).toHaveLength(1)
      expect(screen.getByText('数量和上次定案不同')).toBeVisible()
      expect(screen.queryByText('第二条不应同时展示')).toBeNull()

      // Trigger '记错了' -> 5s undo countdown bar appears
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '记错了' }))
      })
      expect(screen.getByTestId('reminder-undo-bar')).toBeVisible()
      expect(screen.getByText(/5 秒后生效/)).toBeVisible()

      // Advance 2 seconds -> local countdown updates cleanly to 3s
      act(() => {
        vi.advanceTimersByTime(2000)
      })
      expect(screen.getByText(/3 秒后生效/)).toBeVisible()

      // Click '撤销' -> server returns 409 -> honest refusal error shown!
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '撤销' }))
      })
      expect(screen.getByTestId('reminder-feedback-error')).toHaveTextContent('记录已变化，暂时无法恢复')
      expect(screen.queryByTestId('reminder-undo-bar')).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it('transitions expired 5s wrong_link undo to relink entry in source details', async () => {
    vi.useFakeTimers()
    try {
      const api = vi.fn(async (_url: string, opts?: { body?: Record<string, unknown> }) => {
        if (opts?.body?.action === 'wrong_link') {
          return { applied: true, undo_token: 'tok-expire', undo_window_seconds: 5 }
        }
        return { applied: true }
      }) as unknown as LocalApi

      const onInspect = vi.fn()
      render(
        <QuestionsPane
          questions={[]}
          meetingId="m-star-7"
          selectedQuestionId={null}
          filter="all"
          isEnded={false}
          isOwner
          effectiveTheme="light"
          onFilterChange={vi.fn()}
          onSelectQuestion={vi.fn()}
          localApi={api}
          continuity={{
            meeting_id: 'm-star-7',
            active_reminders: [
              {
                id: 'rem-exp',
                issue_id: 'issue-star',
                headline: '数量和上次定案不同',
                body: '11 月 25 日定为三台。',
                source_refs: [{ meeting_id: 'm-star-prev', segment_id: 'seg-e5', quote: '三台' }],
              },
            ],
          }}
          onInspectContinuityQuotes={onInspect}
        />,
      )

      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '记错了' }))
      })
      act(() => {
        vi.advanceTimersByTime(5000)
      })
      expect(screen.getByTestId('reminder-excluded-bar')).toBeVisible()
      fireEvent.click(screen.getByRole('button', { name: '在来源详情中重新指定关系' }))
      expect(onInspect).toHaveBeenCalledTimes(1)
      const relink = onInspect.mock.calls[0][0].relinkAction
      expect(relink).toBeTruthy()
      await act(async () => {
        relink.onRelink()
      })
      expect(api).toHaveBeenLastCalledWith(
        '/live/v2/business-memory/corrections',
        expect.objectContaining({
          method: 'POST',
          body: expect.objectContaining({ action: 'relink', target_id: 'issue-star', meeting_id: 'm-star-7' }),
        }),
      )
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps 5s undo countdown monotonically expiring under 1s parent poll rerenders with zero React console.error and never resurrects expired token', async () => {
    vi.useFakeTimers()
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      const api = vi.fn(async (_url: string, opts?: { body?: Record<string, unknown> }) => {
        if (opts?.body?.action === 'wrong_link') {
          return { applied: true, undo_token: 'tok-poll-safe', undo_window_seconds: 5 }
        }
        return { applied: true }
      }) as unknown as LocalApi

      const makeProps = (pendingUndoToken?: string) => ({
        questions: [],
        meetingId: 'm-star-7',
        selectedQuestionId: null,
        filter: 'all' as const,
        isEnded: false,
        isOwner: true,
        effectiveTheme: 'light' as const,
        onFilterChange: vi.fn(),
        onSelectQuestion: vi.fn(),
        localApi: api,
        continuity: {
          meeting_id: 'm-star-7',
          active_reminders: [
            {
              id: 'rem-poll',
              issue_id: 'issue-star',
              headline: '数量和上次定案不同',
              body: '11 月 25 日定为三台。',
              source_refs: [{ meeting_id: 'm-star-prev', segment_id: 'seg-e5', quote: '三台' }],
            },
          ],
          pending_undo: pendingUndoToken
            ? { undo_token: pendingUndoToken, remaining_seconds: 4, target_id: 'issue-star', issue_id: 'issue-star' }
            : null,
        },
        onInspectContinuityQuotes: vi.fn(),
      })

      const view = render(<QuestionsPane {...makeProps()} />)
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '记错了' }))
      })
      expect(screen.getByText(/5 秒后生效/)).toBeVisible()

      // Simulate 1-second snapshot polling rerenders (brand new continuity object & callback each tick!)
      for (let sec = 4; sec >= 1; sec--) {
        act(() => {
          vi.advanceTimersByTime(1000)
        })
        view.rerender(<QuestionsPane {...makeProps('tok-poll-safe')} />)
        expect(screen.getByText(new RegExp(`${sec} 秒后生效`))).toBeVisible()
      }

      // Final 5th second expires cleanly!
      act(() => {
        vi.advanceTimersByTime(1000)
      })
      expect(screen.queryByTestId('reminder-undo-bar')).toBeNull()
      expect(screen.getByTestId('reminder-excluded-bar')).toBeVisible()

      // Subsequent poll still carrying stale undo_token MUST NOT resurrect the expired undo bar!
      view.rerender(<QuestionsPane {...makeProps('tok-poll-safe')} />)
      expect(screen.queryByTestId('reminder-undo-bar')).toBeNull()
      expect(screen.getByTestId('reminder-excluded-bar')).toBeVisible()

      // Zero React render-phase setState or console.error warnings!
      expect(errorSpy).not.toHaveBeenCalled()
    } finally {
      errorSpy.mockRestore()
      vi.useRealTimers()
    }
  })

  it('submits OriginalDateModal cleanly without fabricating today when left empty (M44/M55)', async () => {
    const api = vi.fn().mockResolvedValue({ meeting: {}, continuity: {} }) as unknown as LocalApi
    const onUpdated = vi.fn()
    const onClose = vi.fn()

    const view = render(
      <OriginalDateModal
        open
        api={api}
        meetingId="m-import-1"
        meetingTitle="青杉旧沟通录音"
        initialOccurredAt={null}
        onUpdated={onUpdated}
        onClose={onClose}
      />,
    )
    // Saving blank keeps unknown / time_trusted=false
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '保存并重算' }))
    })
    expect(api).toHaveBeenCalledWith('/live/v2/meetings/m-import-1/original-date', {
      method: 'POST',
      body: {
        occurred_at: null,
        time_source: 'unknown',
        time_trusted: false,
        time_precision: 'unknown',
      },
    })

    // Saving explicit date sets user_confirmed / time_trusted=true
    view.rerender(
      <OriginalDateModal
        open
        api={api}
        meetingId="m-import-1"
        meetingTitle="青杉旧沟通录音"
        initialOccurredAt={null}
        onUpdated={onUpdated}
        onClose={onClose}
      />,
    )
    fireEvent.change(screen.getByLabelText(/原始会议日期/), { target: { value: '2026-11-10' } })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '保存并重算' }))
    })
    expect(api).toHaveBeenLastCalledWith('/live/v2/meetings/m-import-1/original-date', {
      method: 'POST',
      body: {
        occurred_at: '2026-11-10',
        time_source: 'user_confirmed',
        time_trusted: true,
        time_precision: 'day',
      },
    })
  })

  it('R4-M3: shows consistent live-recording guide on summary tab while meeting is active instead of ended contradiction', () => {
    const snapshot: MeetingSnapshot = {
      meeting: makeMeeting({ id: 'm-star-7', title: '星桥生产部署同步', state: 'active' }),
      capabilities: { model_enabled: true, minutes_v2: true },
      segments: [],
      questions: [],
      documents: [],
    }
    const props = buildMeetingViewProps(
      snapshot,
      { captureState: 'listening', meetingId: 'm-star-7' },
      { meetingTab: 'summary', localApi: vi.fn() as unknown as LocalApi },
    )
    render(<MeetingView {...props} />)
    expect(screen.getByTestId('minutes-live-in-progress')).toBeVisible()
    expect(screen.getByText(/本场收音中 · 结束会议后生成正式纪要/)).toBeVisible()
    expect(screen.queryByText('已结束')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '结束本场会议并生成纪要' }))
    expect(props.onOpenEndMeetingDialog).toHaveBeenCalledOnce()
  })
})

describe('V3.1 Production Frontend: Minutes Private Continuity Delta & Sync-Memory Correction', () => {
  it('renders owner-only PrivateContinuityDelta outside minutes draft, prioritizes source_invalidated badge, and previews dry_run sync on edit save', async () => {
    const api = vi.fn(async (url: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
      if (url.includes('/minutes?section=focus')) {
        return {
          enabled: true,
          meeting_id: 'm-star-7',
          revision: 1,
          total: 0,
          items: [],
          draft: {
            markdown: '# 核心结论\n- 星桥生产环境本次正式改回两台部署。',
            revision: 1,
            manual: false,
            stale: false,
          },
        }
      }
      if (url.includes('/continuity')) {
        return {
          meeting_id: 'm-star-7',
          consent_mode: 'enabled',
          private_delta: [
            {
              issue_id: 'issue-star',
              subject: '星桥 · 生产环境服务器',
              status: 'source_invalidated',
              source_invalidated: true,
              badge: '现行有效',
              previous: '原定案依据来源已删除',
              current: '讨论过调回两台',
              unconfirmed: '原定案来源已删除',
            },
            {
              issue_id: 'issue-backfill',
              subject: '星桥 · 初始估算',
              status: 'backfill',
              is_backfill: true,
              previous: '11 月 1 日初估两台',
              current: '归档为历史轨迹',
              unconfirmed: '按原发生日期排序',
            },
          ],
        }
      }
      if (url.endsWith('/minutes/draft') && opts?.method === 'PUT') {
        return { revision: 2, file_state: 'saved' }
      }
      if (url.endsWith('/minutes/sync-memory-correction')) {
        if (opts?.body?.dry_run === true) {
          return {
            substantive_change: true,
            synced: false,
            diff: {
              issue_id: 'issue-star',
              subject: '星桥 · 生产环境服务器',
              scope: '生产环境',
              previous_value: '三台，保留扩容位',
              proposed_value: '星桥生产环境改为五台部署',
            },
          }
        }
        return { substantive_change: true, synced: true, fact_id: 'fact-new' }
      }
      return {}
    }) as unknown as LocalApi

    render(
      <MinutesWorkspace
        api={api}
        meetingId="m-star-7"
        native={false}
        onLocate={vi.fn()}
        isEnded
        isOwner
        localOnlyActive
      />,
    )

    // Private delta renders cleanly with strict source_invalidated priority & backfill badge!
    const deltaBox = await screen.findByTestId('minutes-private-continuity-delta')
    expect(deltaBox).toBeVisible()
    expect(deltaBox).toHaveTextContent('依据失效 · 当前无法确认')
    expect(deltaBox).not.toHaveTextContent('现行有效')
    expect(deltaBox).toHaveTextContent('补录')
    expect(screen.getByTestId('minutes-local-only-notice')).toBeVisible()

    // Edit & save minutes -> triggers dry_run: true -> displays banner -> confirm posts dry_run: false
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    fireEvent.change(screen.getByLabelText('编辑纪要正文'), {
      target: { value: '# 核心结论\n- 星桥生产环境改为五台部署。' },
    })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '保存' }))
    })
    const syncBanner = await screen.findByTestId('minutes-sync-memory-banner')
    expect(syncBanner).toHaveTextContent('星桥 · 生产环境服务器')
    expect(syncBanner).toHaveTextContent('五台部署')

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '同时更正这项记忆' }))
    })
    await waitFor(() => expect(screen.queryByTestId('minutes-sync-memory-banner')).toBeNull())
    expect(api).toHaveBeenCalledWith(
      '/live/v2/meetings/m-star-7/minutes/sync-memory-correction',
      expect.objectContaining({
        method: 'POST',
        body: expect.objectContaining({ dry_run: false }),
      }),
    )
  })
})

describe('V3.1 Production Frontend: VeraChatView Dynamic Scope, Structured Evolution, Cross-Project & Turn-Scoped Grants', () => {
  it('renders dynamic authorization_scope_label, source_invalidated evolution badge, and strictly turn-scoped one-time grants', async () => {
    const turnA: AskTurn = {
      turn_id: 'a'.repeat(32),
      question: '蓝鲸延期的原因是什么？',
      status: 'local',
      ask_kind: 'evolution_approval_required',
      purpose: 'evolution_ask',
      answer: '蓝鲸二期架构对齐设为每次询问，需单独授权。',
      pending_grant_meetings: [
        { meeting_id: 'm-bluewhale', title: '蓝鲸二期架构对齐', purpose: 'evolution_ask', turn_id: 'a'.repeat(32) },
      ],
    }
    const turnB: AskTurn = {
      turn_id: 'b'.repeat(32),
      question: '过去几个项目延期，哪些原因反复出现？',
      status: 'local',
      ask_kind: 'cross_project_review',
      purpose: 'cross_project_ask',
      authorization_scope_label: '已筛选范围（2 个已获准项目）',
      authorized_initiatives: ['星桥', '青杉', '蓝鲸'],
      included_initiatives: ['星桥', '青杉'],
      answer: '在已筛选范围（2 个已获准项目）中，可核实到 1 项反复出现的因素。',
      recurring_patterns: [
        {
          pattern_key: 'test_delay',
          label: '压测或样机复测未一次通过',
          independent_case_count: 2,
          cases: [
            { initiative: '星桥', summary: '压测未过改三台顺延两周' },
            { initiative: '青杉', summary: '补测 48 小时温升顺延 5 天' },
          ],
        },
      ],
      counterexamples: [{ initiative: '蓝鲸', summary: '压测一次通过，上游板卡顺延一周' }],
      pending_grant_meetings: [
        { meeting_id: 'm-bluewhale', title: '蓝鲸二期架构对齐', purpose: 'cross_project_ask', turn_id: 'b'.repeat(32) },
      ],
    }

    const askCalls: Array<Record<string, unknown>> = []
    const api = vi.fn(async (url: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
      if (url === '/live/v2/ask/sessions') {
        return { sessions: [{ session_id: 's'.repeat(32), title: '跨项目复盘' }] }
      }
      if (url === '/live/v2/ask/models') {
        return { profiles: [{ id: 'p'.repeat(64), name: 'DeepSeek', version: 'v'.repeat(64) }] }
      }
      if (url.startsWith('/live/v2/ask/session/')) {
        return { session_id: 's'.repeat(32), turns: [turnA, turnB] }
      }
      if (url === '/live/v2/ask' && opts?.method === 'POST') {
        askCalls.push(opts.body ?? {})
        return { ...turnB, pending_grant_meetings: [] }
      }
      return {}
    }) as unknown as VeraChatViewProps['api']

    const view = render(
      <VeraChatView
        api={api}
        meetings={[makeMeeting()]}
        initialSessionId={'s'.repeat(32)}
        onNotify={vi.fn()}
        onOpenSettingsAI={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
        onOpenAnswerFeedback={vi.fn()}
      />,
    )

    // Codex Round-5 Minor: header scope dynamically reflects backend authorization_scope_label!
    expect(await screen.findByTestId('ask-scope-label')).toHaveTextContent(
      '范围：已筛选范围（2 个已获准项目）',
    )
    expect(screen.getByTestId('vera-v31-crossproject')).toBeVisible()
    expect(screen.getByText('反例（分项目单列）')).toBeVisible()

    // Click one-time grant strictly inside Turn B -> sends Turn B's exact turn_id & purpose!
    const grantBoxB = screen.getByTestId(`turn-pending-grants-${turnB.turn_id}`)
    await act(async () => {
      fireEvent.click(grantBoxB.querySelector('button')!)
    })
    expect(askCalls[0]).toEqual(
      expect.objectContaining({
        turn_id: turnB.turn_id,
        grant_meeting_id: 'm-bluewhale',
        grant_purpose: 'cross_project_ask',
      }),
    )

    // Shared display hides entire conversation view cleanly
    const onExit = vi.fn()
    view.rerender(
      <VeraChatView
        api={api}
        meetings={[makeMeeting()]}
        initialSessionId={'s'.repeat(32)}
        onNotify={vi.fn()}
        onOpenSettingsAI={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
        onOpenAnswerFeedback={vi.fn()}
        displayShared
        onExitDisplayShared={onExit}
      />,
    )
    expect(screen.getByTestId('vera-chat-shared-hidden')).toBeVisible()
    expect(screen.queryByTestId('vera-v31-crossproject')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '切回私人视图' }))
    expect(onExit).toHaveBeenCalledOnce()
  })

  it('prioritizes 依据失效 · 当前无法确认 over efficacy badges in Ask evolution view and updates dynamic scope when excluded', async () => {
    const evoTurn: AskTurn = {
      turn_id: 'e'.repeat(32),
      question: '星桥之前是不是定过四台？',
      status: 'local',
      ask_kind: 'evolution',
      source_invalidated: true,
      status_badge: '现行有效',
      answer: '11 月 20 日曾有人提议四台；后续定案依据失效。',
      timeline: [
        {
          fact_id: 'f-e5',
          date: '2026-11-25',
          modality: 'confirmed',
          status_badge: '现行有效',
          source_invalidated: true,
          summary: '三台，保留扩容位',
          quotes: [],
        },
      ],
    }

    const api = vi.fn(async (url: string) => {
      if (url === '/live/v2/ask/sessions') return { sessions: [{ session_id: 's'.repeat(32) }] }
      if (url === '/live/v2/ask/models') return { profiles: [] }
      if (url.startsWith('/live/v2/ask/session/')) return { session_id: 's'.repeat(32), turns: [evoTurn] }
      return {}
    }) as unknown as VeraChatViewProps['api']

    render(
      <VeraChatView
        api={api}
        meetings={[makeMeeting()]}
        initialSessionId={'s'.repeat(32)}
        onNotify={vi.fn()}
        onOpenSettingsAI={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
        onOpenAnswerFeedback={vi.fn()}
      />,
    )

    const evoBox = await screen.findByTestId('vera-v31-evolution')
    expect(evoBox).toHaveTextContent('依据失效 · 当前无法确认')
    expect(evoBox).not.toHaveTextContent('现行有效')
    expect(evoBox).not.toHaveTextContent('三台，保留扩容位')
  })
})

describe('Stage 3 Interrogate Fixes: M1 (trigger_segment_id), B2c (display_shared minutes), M3b & m2 (App displayShared sync + boot prefetch fence)', () => {
  it('M1: sends trigger_segment_id instead of historical source_refs[0].segment_id on wrong_link, falling back only when omitted', async () => {
    const api = vi.fn(async () => ({ applied: true, undo_token: 'tok-m1', undo_window_seconds: 5 })) as unknown as LocalApi
    const view = render(
      <QuestionsPane
        questions={[]}
        meetingId="m-star-7"
        selectedQuestionId={null}
        filter="all"
        isEnded={false}
        isOwner
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        localApi={api}
        continuity={{
          meeting_id: 'm-star-7',
          active_reminders: [
            {
              id: 'rem-m1',
              issue_id: 'issue-star',
              aspect_key: 'server_count',
              scope: '生产环境',
              headline: '数量和上次定案不同',
              body: '11 月 25 日定为三台。',
              trigger_segment_id: 'seg-live-trigger-99',
              source_refs: [{ meeting_id: 'm-star-prev', segment_id: 'seg-hist-e5', quote: '改为三台' }],
            },
          ],
        }}
        onInspectContinuityQuotes={vi.fn()}
      />,
    )

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '记错了' }))
    })
    expect(api).toHaveBeenCalledWith(
      '/live/v2/business-memory/corrections',
      expect.objectContaining({
        method: 'POST',
        body: expect.objectContaining({
          action: 'wrong_link',
          segment_id: 'seg-live-trigger-99',
        }),
      }),
    )

    // Fallback when trigger_segment_id is absent
    view.unmount()
    const apiFallback = vi.fn(async () => ({ applied: true, undo_token: 'tok-m1-fb', undo_window_seconds: 5 })) as unknown as LocalApi
    render(
      <QuestionsPane
        questions={[]}
        meetingId="m-star-8"
        selectedQuestionId={null}
        filter="all"
        isEnded={false}
        isOwner
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        localApi={apiFallback}
        continuity={{
          meeting_id: 'm-star-8',
          active_reminders: [
            {
              id: 'rem-m1-fb',
              issue_id: 'issue-star',
              headline: '数量和上次定案不同',
              source_refs: [{ meeting_id: 'm-star-prev', segment_id: 'seg-fallback-e5', quote: '改为三台' }],
            },
          ],
        }}
        onInspectContinuityQuotes={vi.fn()}
      />,
    )
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '记错了' }))
    })
    expect(apiFallback).toHaveBeenCalledWith(
      '/live/v2/business-memory/corrections',
      expect.objectContaining({
        method: 'POST',
        body: expect.objectContaining({
          action: 'wrong_link',
          segment_id: 'seg-fallback-e5',
        }),
      }),
    )
  })

  it('B2c: hides personal notes & brief and appends display_shared=1 on all /minutes GETs when displayShared is true', async () => {
    const requestedUrls: string[] = []
    const consumeBootPrefetch = vi.fn(() => null)
    const api = vi.fn(async (url: string) => {
      requestedUrls.push(url)
      if (url.includes('/minutes?')) {
        return {
          enabled: true,
          meeting_id: 'm-star-7',
          revision: 1,
          run: 'run-1',
          complete: true,
          total: 0,
          items: [],
        }
      }
      if (url.includes('/personal-notes')) {
        return { notes: [] }
      }
      return {}
    }) as unknown as LocalApi

    const view = render(
      <MinutesWorkspace
        api={api}
        meetingId="m-star-7"
        native={false}
        onLocate={vi.fn()}
        isEnded
        isOwner
        displayShared={false}
        consumeBootPrefetch={consumeBootPrefetch}
      />,
    )

    // Private view shows personal notes & personal brief entries
    expect(await screen.findByRole('button', { name: '个人手记' })).toBeVisible()
    expect(screen.getByRole('button', { name: '个人会议笔记' })).toBeVisible()
    // Open personal notes sheet before switching to shared display
    fireEvent.click(screen.getByRole('button', { name: '个人手记' }))
    expect(screen.getByRole('dialog', { name: '个人手记' })).toBeVisible()

    // Switch to displayShared=true -> sheet closes, triggers hidden, /minutes appends display_shared=1 and skips prefetch!
    consumeBootPrefetch.mockClear()
    view.rerender(
      <MinutesWorkspace
        api={api}
        meetingId="m-star-7"
        native={false}
        onLocate={vi.fn()}
        isEnded
        isOwner
        displayShared
        consumeBootPrefetch={consumeBootPrefetch}
      />,
    )

    await waitFor(() => {
      expect(
        requestedUrls.some((u) => u === '/live/v2/meetings/m-star-7/minutes?section=focus&display_shared=1'),
      ).toBe(true)
    })
    expect(consumeBootPrefetch).not.toHaveBeenCalled()
    expect(screen.queryByRole('dialog', { name: '个人手记' })).toBeNull()
    expect(screen.queryByRole('button', { name: '个人手记' })).toBeNull()
    expect(screen.queryByRole('button', { name: '个人会议笔记' })).toBeNull()

    // Switching section inside FactBrowser under displayShared ALSO appends display_shared=1!
    fireEvent.click(screen.getByRole('button', { name: '决定' }))
    await waitFor(() => {
      expect(
        requestedUrls.some((u) => u === '/live/v2/meetings/m-star-7/minutes?section=decisions&display_shared=1'),
      ).toBe(true)
    })
  })

  it('M3b & m2: App syncs POST /display-shared on toggle/exit and discards non-shared boot prefetch snapshot if shared mode activates mid-flight', async () => {
    vi.useFakeTimers()
    clearApiEtagCache()
    const origFetch = globalThis.fetch
    const origHash = window.location.hash
    const origToken = window.sessionStorage.getItem('wb_access')
    const displaySharedPosts: Array<{ url: string; body: unknown }> = []
    const snapshotGets: string[] = []
    let resolvePrefetchSnapshot!: (res: Response) => void
    let snapshotCallIndex = 0

    const jsonResponse = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      })

    try {
      window.sessionStorage.setItem('wb_access', 'synthetic-test-token')
      window.location.hash = '#/meeting/m-star-7'

      const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        const method = (init?.method ?? 'GET').toUpperCase()

        if (url === '/live/v2/home') {
          return Promise.resolve(
            jsonResponse({
              member: { id: 'owner-1', name: '主持人', role: 'owner' },
              meetings: [makeMeeting({ id: 'm-star-7', title: '星桥机密讨论', state: 'active' })],
              materials: [],
              capabilities: { model_enabled: true, business_memory: true },
            }),
          )
        }
        if (url === '/live/v2/settings') {
          return Promise.resolve(jsonResponse({ revision: 1, model: { enabled: true, name: 'DeepSeek' } }))
        }
        if (url.startsWith('/live/v2/meetings/m-star-7/local-only')) {
          return Promise.resolve(jsonResponse({ active: false, state: 'normal' }))
        }
        if (url === '/live/v2/meetings/m-star-7/display-shared' && method === 'POST') {
          displaySharedPosts.push({ url, body: init?.body ? JSON.parse(String(init.body)) : null })
          return Promise.resolve(jsonResponse({ ok: true }))
        }
        if (url.startsWith('/live/v2/meetings/m-star-7/snapshot')) {
          snapshotGets.push(url)
          snapshotCallIndex += 1
          if (snapshotCallIndex === 1 && !url.includes('display_shared=1')) {
            // Hold the initial non-shared boot prefetch snapshot in flight!
            return new Promise<Response>((resolve) => {
              resolvePrefetchSnapshot = resolve
            })
          }
          return Promise.resolve(
            jsonResponse({
              meeting: makeMeeting({
                id: 'm-star-7',
                title: url.includes('display_shared=1') ? '星桥机密讨论' : '星桥机密讨论',
                state: 'active',
                display_shared: url.includes('display_shared=1'),
              }),
              segments: [],
              questions: [],
              documents: [],
              capabilities: { model_enabled: true, business_memory: true },
              continuity: url.includes('display_shared=1')
                ? { meeting_id: 'm-star-7', display_shared: true, pre_meeting_summary: null, active_reminders: [] }
                : {
                    meeting_id: 'm-star-7',
                    display_shared: false,
                    consent_mode: 'enabled',
                    initiative: '星桥',
                    pre_meeting_summary: { status: 'active', lines: ['秘密历史进展三台'] },
                    active_reminders: [],
                  },
            }),
          )
        }
        return Promise.resolve(jsonResponse({}))
      })
      globalThis.fetch = fetchMock as unknown as typeof fetch

      render(<App />)

      // Flush microtasks so /home completes and TopBar renders while non-shared boot prefetch is STILL in flight!
      await act(async () => {
        await Promise.resolve()
        await Promise.resolve()
        await Promise.resolve()
      })

      const sharedToggle = document.getElementById('btn-display-shared-toggle') as HTMLButtonElement | null
      expect(sharedToggle).not.toBeNull()

      // User enters shared display WHILE non-shared boot prefetch is in flight!
      await act(async () => {
        fireEvent.click(sharedToggle!)
        await Promise.resolve()
        await Promise.resolve()
      })

      // Resolve the stale non-shared boot prefetch AFTER entering shared mode -> must be discarded (m2)!
      await act(async () => {
        resolvePrefetchSnapshot?.(
          jsonResponse({
            meeting: makeMeeting({ id: 'm-star-7', title: '星桥机密讨论', state: 'active' }),
            segments: [],
            questions: [],
            documents: [],
            capabilities: { model_enabled: true, business_memory: true },
            continuity: {
              meeting_id: 'm-star-7',
              display_shared: false,
              consent_mode: 'enabled',
              initiative: '星桥',
              pre_meeting_summary: { status: 'active', lines: ['绝不能出现的非共享预取摘要'] },
              active_reminders: [],
            },
          }),
        )
        await Promise.resolve()
        await Promise.resolve()
        await Promise.resolve()
      })

      // M3b: POST /display-shared { display_shared: true } fired!
      expect(displaySharedPosts).toContainEqual({
        url: '/live/v2/meetings/m-star-7/display-shared',
        body: { display_shared: true },
      })
      // m2: Fresh ?display_shared=1 snapshot fetched and non-shared prefetch summary NEVER appeared!
      expect(snapshotGets.some((u) => u.includes('display_shared=1'))).toBe(true)
      expect(screen.queryByText('绝不能出现的非共享预取摘要')).toBeNull()

      // Exit shared display -> POST /display-shared { display_shared: false } fired!
      await act(async () => {
        fireEvent.click(sharedToggle!)
        await Promise.resolve()
        await Promise.resolve()
      })
      expect(displaySharedPosts).toContainEqual({
        url: '/live/v2/meetings/m-star-7/display-shared',
        body: { display_shared: false },
      })

      // M2 visual QA: GlassToaster mounts at bottom-end elevated above the bottom composer bar (!bottom-[92px])
      // so it never overlaps TopBar, the red end-meeting button, or meeting bottom composer actions.
      const toasterRegion = document.querySelector('[data-glass-skip]') as HTMLElement | null
      expect(toasterRegion).not.toBeNull()
      expect(toasterRegion?.style.bottom).toContain('16px')
      expect(toasterRegion?.className).toContain('!bottom-[92px]')
    } finally {
      globalThis.fetch = origFetch
      window.location.hash = origHash
      if (origToken === null) window.sessionStorage.removeItem('wb_access')
      else window.sessionStorage.setItem('wb_access', origToken)
      clearApiEtagCache()
      vi.useRealTimers()
    }
  })

  it('B1 visual QA: TopBar compact search trigger toggles cleanly while keeping DataFlowCapsule & single #library-search node intact', () => {
    const liveStar = makeMeeting({ id: 'm-star-7', title: '星桥生产部署同步', state: 'active' })
    const onSwitch = vi.fn()
    const onSearchOpenChange = vi.fn()
    const inputRef = { current: null as HTMLInputElement | null }

    const renderBar = (displayShared = false) => (
      <TopBar
        route="meeting"
        meeting={liveStar}
        effectiveTheme="light"
        themePreference="light"
        layout="a"
        nativeState={{ captureState: 'listening', meetingId: 'm-star-7' }}
        searchQuery=""
        searchInputRef={inputRef}
        meetingSearchResult={null}
        meetingSearchLoading={false}
        meetingSearchOpen={false}
        onSearchChange={vi.fn()}
        onSearchOpenChange={onSearchOpenChange}
        onSelectSearchSegment={vi.fn()}
        onSelectSearchQuestion={vi.fn()}
        onOpenFullMeetingSearch={vi.fn()}
        onBackToMeetings={vi.fn()}
        onLayoutChange={vi.fn()}
        onToggleTheme={vi.fn()}
        onOpenUpdateSettings={vi.fn()}
        onSelectAudioSource={vi.fn()}
        displayShared={displayShared}
        onToggleDisplayShared={vi.fn()}
        flowTargetMeeting={liveStar}
        modelRecipientName="DeepSeek"
        onSwitchToLocalOnly={onSwitch}
        onReverifyLocalOnly={vi.fn()}
        onResumeFromLocalOnly={vi.fn().mockResolvedValue(undefined)}
      />
    )

    const view = render(renderBar(false))
    const inputBefore = document.getElementById('library-search') as HTMLInputElement
    const trigger = document.getElementById('topbar-search-trigger') as HTMLButtonElement
    const container = document.getElementById('topbar-search-container') as HTMLElement
    const capsule = document.getElementById('data-flow-capsule') as HTMLElement
    const stopBtn = document.getElementById('flow-action-btn') as HTMLButtonElement
    const infoBtn = document.getElementById('flow-info-btn') as HTMLButtonElement

    expect(inputBefore).not.toBeNull()
    expect(trigger).not.toBeNull()
    expect(capsule).not.toBeNull()
    expect(stopBtn).not.toBeNull()
    expect(infoBtn).not.toBeNull()
    expect(infoBtn.getAttribute('title')).toContain('文字用')
    expect(infoBtn.textContent).toContain('本机音频 · 外部文字')
    expect(trigger.getAttribute('aria-expanded')).toBe('false')
    expect(container.getAttribute('data-compact-open')).toBe('false')

    // Toggle compact search open -> focuses single preserved #library-search node; DataFlowCapsule remains clickable
    fireEvent.click(trigger)
    expect(trigger.getAttribute('aria-expanded')).toBe('true')
    expect(container.getAttribute('data-compact-open')).toBe('true')
    expect(document.getElementById('library-search')).toBe(inputBefore)
    expect(document.activeElement).toBe(inputBefore)

    fireEvent.click(stopBtn)
    expect(onSwitch).toHaveBeenCalledWith(liveStar)

    // Escape closes compact search and returns focus to the trigger button
    fireEvent.keyDown(inputBefore, { key: 'Escape' })
    expect(trigger.getAttribute('aria-expanded')).toBe('false')
    expect(container.getAttribute('data-compact-open')).toBe('false')
    expect(document.activeElement).toBe(trigger)

    // Re-open then click outside -> closes cleanly
    fireEvent.click(trigger)
    expect(container.getAttribute('data-compact-open')).toBe('true')
    fireEvent.mouseDown(document.body)
    expect(container.getAttribute('data-compact-open')).toBe('false')

    // Re-open then enter displayShared -> auto-collapses
    fireEvent.click(trigger)
    expect(container.getAttribute('data-compact-open')).toBe('true')
    view.rerender(renderBar(true))
    expect(container.getAttribute('data-compact-open')).toBe('false')
  })

  it('m4 visual QA: MeetingLearning refresh button renders as a bordered mac-btn-secondary action and triggers status refresh', async () => {
    vi.useFakeTimers()
    try {
      const api = vi.fn().mockResolvedValue({
        state: 'done',
        summary: '已更新星桥事项进展',
      })
      render(<MeetingLearning meetingId="m-star-7" api={api} />)

      await act(async () => {
        await Promise.resolve()
        await Promise.resolve()
      })

      const refreshBtn = screen.getByRole('button', { name: '刷新学习状态' })
      expect(refreshBtn.classList.contains('mac-btn-secondary')).toBe(true)

      await act(async () => {
        fireEvent.click(refreshBtn)
        await Promise.resolve()
        await Promise.resolve()
      })
      expect(api).toHaveBeenCalledTimes(2)
    } finally {
      vi.useRealTimers()
    }
  })

  it('B3/B4 contract: disables cloud audio when cloud_speech_target is missing, surfaces 409 re-confirm guidance, and never shows cloud running during resuming_cloud', async () => {
    const liveStar = makeMeeting({
      id: 'm-star-7',
      title: '星桥生产部署同步',
      state: 'active',
      speech_authorization: {
        authorized: true,
        revoked: false,
        provider: 'dashscope',
      },
    })
    const onSwitch = vi.fn()
    const onReverify = vi.fn()
    const onResume = vi.fn().mockRejectedValueOnce(new ApiError('语音配置或采集轮次已变更', 409))

    // 1. Missing cloud_speech_target -> cloud audio checkbox disabled with reason
    const view = render(
      <DataFlowCapsule
        targetMeeting={liveStar}
        isControllingBackgroundRecording={false}
        effectiveTheme="light"
        modelRecipientName="DeepSeek"
        nativeSwitch={{
          meetingId: 'm-star-7',
          captureEpoch: 'ep-1',
          state: 'local_only',
          label: '仅本机',
          cloudStopped: true,
          bufferCleared: true,
          fallbackProvider: 'qwen_local',
          reason: null,
        }}
        backendStatus={{
          active: true,
          state: 'local_only',
          verified: true,
          cloud_speech_target: null,
        }}
        pendingSwitchMeetingId={null}
        onSwitchToLocalOnly={onSwitch}
        onReverifyLocalOnly={onReverify}
        onResumeFromLocalOnly={onResume}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: '恢复对外处理' }))
    const disabledCheckboxes = screen.getAllByRole('checkbox') as HTMLInputElement[]
    expect(disabledCheckboxes[1].disabled).toBe(true)
    expect(disabledCheckboxes[1].checked).toBe(false)
    expect(screen.getByText(/当前未配置可用的云端语音转写服务/)).toBeVisible()

    // 2. Populated cloud_speech_target + 409 response -> stays open and asks user to re-confirm
    view.rerender(
      <DataFlowCapsule
        targetMeeting={liveStar}
        isControllingBackgroundRecording={false}
        effectiveTheme="light"
        modelRecipientName="DeepSeek"
        nativeSwitch={{
          meetingId: 'm-star-7',
          captureEpoch: 'ep-2',
          state: 'local_only',
          label: '仅本机',
          cloudStopped: true,
          bufferCleared: true,
          fallbackProvider: 'qwen_local',
          reason: null,
        }}
        backendStatus={{
          active: true,
          state: 'local_only',
          verified: true,
          cloud_speech_target: {
            provider: 'dashscope',
            destination: 'wss://dashscope.aliyuncs.com/api-ws/v1/inference',
            settings_revision: 4,
            capture_epoch: 'ep-2',
            sources: ['system', 'microphone'],
          },
        }}
        pendingSwitchMeetingId={null}
        onSwitchToLocalOnly={onSwitch}
        onReverifyLocalOnly={onReverify}
        onResumeFromLocalOnly={onResume}
      />,
    )

    const readyCheckboxes = screen.getAllByRole('checkbox') as HTMLInputElement[]
    expect(readyCheckboxes[1].disabled).toBe(false)
    fireEvent.click(readyCheckboxes[1])
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '确认按所选通道恢复' }))
    })
    const restoreModal = screen.getByTestId('local-only-restore-modal')
    expect(restoreModal).toBeVisible()
    expect(restoreModal.querySelector('[role="alert"]')?.textContent).toContain('语音配置或采集轮次已变化')

    // Close modal cleanly before verifying resuming_cloud capsule & detail popover
    fireEvent.click(screen.getByRole('button', { name: '保持仅本机' }))

    // 3. nativeSwitch.state === 'resuming_cloud' -> never claims cloud audio active or running even if backend returned normal
    view.rerender(
      <DataFlowCapsule
        targetMeeting={liveStar}
        isControllingBackgroundRecording={false}
        effectiveTheme="dark"
        modelRecipientName="DeepSeek"
        liveSpeechProvider="dashscope"
        nativeSwitch={{
          meetingId: 'm-star-7',
          captureEpoch: 'ep-2',
          state: 'resuming_cloud',
          label: '正在确认云转写恢复…',
          cloudStopped: true,
          bufferCleared: true,
          fallbackProvider: 'qwen_local',
          reason: null,
        }}
        backendStatus={{
          active: false,
          state: 'normal',
          verified: true,
          cloud_audio_resumed: true,
          channels_enabled: { text_model: true, cloud_audio: true },
        }}
        pendingSwitchMeetingId={null}
        onSwitchToLocalOnly={onSwitch}
        onReverifyLocalOnly={onReverify}
        onResumeFromLocalOnly={onResume}
      />,
    )

    const capsule = document.getElementById('data-flow-capsule') as HTMLElement
    expect(capsule.getAttribute('data-local-only-state')).toBe('resuming_cloud')
    expect(capsule.textContent).toContain('正在确认云转写恢复…')
    expect(capsule.textContent).not.toContain('音频用云端转写')

    fireEvent.click(document.getElementById('flow-info-btn') as HTMLButtonElement)
    const popover = screen.getByTestId('data-flow-popover')
    expect(popover.textContent).toContain('正在确认云转写恢复…')
    expect(popover.textContent).not.toContain('云端运行中')
    expect(popover.textContent).not.toContain('音频用云端转写')

    // 4. Native confirms normal with cloudStopped: false -> now honestly reflects active cloud audio
    view.rerender(
      <DataFlowCapsule
        targetMeeting={liveStar}
        isControllingBackgroundRecording={false}
        effectiveTheme="dark"
        modelRecipientName="DeepSeek"
        liveSpeechProvider="dashscope"
        nativeSwitch={{
          meetingId: 'm-star-7',
          captureEpoch: 'ep-2',
          state: 'normal',
          label: '正常',
          cloudStopped: false,
          bufferCleared: true,
          fallbackProvider: 'qwen_local',
          reason: null,
        }}
        backendStatus={{
          active: false,
          state: 'normal',
          verified: true,
          cloud_audio_resumed: true,
          channels_enabled: { text_model: true, cloud_audio: true },
        }}
        pendingSwitchMeetingId={null}
        onSwitchToLocalOnly={onSwitch}
        onReverifyLocalOnly={onReverify}
        onResumeFromLocalOnly={onResume}
      />,
    )

    expect(capsule.getAttribute('data-local-only-state')).toBe('normal')
    expect(capsule.textContent).toContain('音频用云端转写')
    expect(screen.getByTestId('data-flow-popover').textContent).toContain('云端运行中')
  })

  it('B3/B4 App integration: forwards cloud_speech_target binding fields to POST /local-only/resume and keeps resuming_cloud until native receipt confirms', async () => {
    vi.useFakeTimers()
    const origFetch = globalThis.fetch
    const origHash = window.location.hash
    const origToken = window.sessionStorage.getItem('wb_access')
    const origDesktopAccess = window.__ZSJH_WORKBENCH_ACCESS__
    const origWebkit = window.webkit
    const origNative = window.__ZSJH_NATIVE__

    try {
      clearApiEtagCache()
      window.sessionStorage.setItem('wb_access', 'test-token')
      window.__ZSJH_WORKBENCH_ACCESS__ = 'test-token'
      window.location.hash = '#/meetings/m-star-7'

      const nativeMessages: Array<Record<string, unknown>> = []
      window.webkit = {
        messageHandlers: {
          workbench: {
            postMessage: (msg: Record<string, unknown>) => {
              nativeMessages.push(msg)
            },
          },
        },
      }
      window.__ZSJH_NATIVE__ = {
        captureState: 'listening',
        meetingId: 'm-star-7',
        localOnlySwitch: {
          meetingId: 'm-star-7',
          captureEpoch: 'ep-live-2',
          state: 'local_only',
          label: '已切到仅本机',
          cloudStopped: true,
          bufferCleared: true,
          fallbackProvider: 'qwen_local',
          reason: null,
        },
      }

      const resumePosts: Array<Record<string, unknown>> = []
      let resumedOnBackend = false
      const jsonResponse = (body: unknown, status = 200) =>
        new Response(JSON.stringify(body), {
          status,
          headers: { 'Content-Type': 'application/json' },
        })

      const localOnlyStatusBefore = {
        active: true,
        state: 'local_only',
        verified: true,
        expected_capture_epoch: 'ep-live-2',
        restricted_segment_count: 1,
        cloud_speech_target: {
          provider: 'dashscope',
          destination: 'wss://dashscope.aliyuncs.com/api-ws/v1/inference',
          settings_revision: 5,
          capture_epoch: 'ep-live-2',
          sources: ['system', 'microphone'],
        },
      }
      const localOnlyStatusAfter = {
        active: false,
        state: 'normal',
        verified: true,
        expected_capture_epoch: 'ep-live-2',
        text_model_resumed: true,
        cloud_audio_resumed: true,
        channels_enabled: { text_model: true, cloud_audio: true },
        cloud_speech_target: localOnlyStatusBefore.cloud_speech_target,
      }

      globalThis.fetch = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        const method = (init?.method ?? 'GET').toUpperCase()
        if (url === '/live/v2/home') {
          return Promise.resolve(
            jsonResponse({
              member: { id: 'owner-1', name: '主持人', role: 'owner' },
              meetings: [makeMeeting({ id: 'm-star-7', title: '星桥生产部署同步', state: 'active' })],
              materials: [],
              capabilities: { model_enabled: true, business_memory: true },
            }),
          )
        }
        if (url === '/live/v2/settings') {
          return Promise.resolve(jsonResponse({ revision: 5, model: { enabled: true, name: 'DeepSeek' } }))
        }
        if (url === '/live/v2/meetings/m-star-7/local-only/resume' && method === 'POST') {
          resumedOnBackend = true
          resumePosts.push(init?.body ? JSON.parse(String(init.body)) : {})
          return Promise.resolve(jsonResponse(localOnlyStatusAfter))
        }
        if (url.startsWith('/live/v2/meetings/m-star-7/local-only')) {
          return Promise.resolve(jsonResponse(resumedOnBackend ? localOnlyStatusAfter : localOnlyStatusBefore))
        }
        if (url.startsWith('/live/v2/meetings/m-star-7/snapshot')) {
          return Promise.resolve(
            jsonResponse({
              meeting: makeMeeting({
                id: 'm-star-7',
                title: '星桥生产部署同步',
                state: 'active',
                local_only: resumedOnBackend ? localOnlyStatusAfter : localOnlyStatusBefore,
              }),
              segments: [],
              questions: [],
              documents: [],
              capabilities: { model_enabled: true, business_memory: true },
            }),
          )
        }
        return Promise.resolve(jsonResponse({}))
      }) as unknown as typeof fetch

      render(<App />)

      await act(async () => {
        await Promise.resolve()
        await Promise.resolve()
        await Promise.resolve()
        await Promise.resolve()
      })

      fireEvent.click(screen.getByRole('button', { name: '恢复对外处理' }))
      const modalCheckboxes = screen.getAllByRole('checkbox') as HTMLInputElement[]
      expect(modalCheckboxes[1].disabled).toBe(false)
      fireEvent.click(modalCheckboxes[1])
      expect(screen.getByTestId('restore-cloud-speech-disclosure').textContent).toContain('系统音频、麦克风')

      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '确认按所选通道恢复' }))
        await Promise.resolve()
        await Promise.resolve()
        await Promise.resolve()
        await Promise.resolve()
      })

      // B3: exact binding fields forwarded to POST /local-only/resume
      expect(resumePosts).toHaveLength(1)
      expect(resumePosts[0]).toEqual({
        resume_text_model: true,
        resume_cloud_audio: true,
        capture_epoch: 'ep-live-2',
        speech_provider: 'dashscope',
        speech_destination: 'wss://dashscope.aliyuncs.com/api-ws/v1/inference',
        speech_settings_revision: 5,
        speech_sources: ['system', 'microphone'],
      })

      // B4: postNative fired AND capsule stays in resuming_cloud until native receipt confirms!
      expect(nativeMessages).toContainEqual({
        action: 'resumeFromLocalOnly',
        meetingId: 'm-star-7',
        resumeCloudAudio: true,
      })
      const capsule = document.getElementById('data-flow-capsule') as HTMLElement
      expect(capsule.getAttribute('data-local-only-state')).toBe('resuming_cloud')
      expect(capsule.textContent).toContain('正在确认云转写恢复…')
      expect(capsule.textContent).not.toContain('音频用云端转写')

      // Native confirms task-started via zsjh-local-only-receipt -> transitions to normal & active cloud audio
      await act(async () => {
        window.dispatchEvent(
          new CustomEvent('zsjh-local-only-receipt', {
            detail: {
              meetingId: 'm-star-7',
              captureEpoch: 'ep-live-2',
              state: 'normal',
              label: '已恢复云转写',
              cloudStopped: false,
              bufferCleared: true,
              fallbackProvider: 'qwen_local',
              reason: null,
            },
          }),
        )
        await Promise.resolve()
        await Promise.resolve()
      })

      expect(capsule.getAttribute('data-local-only-state')).toBe('normal')
      expect(capsule.textContent).toContain('音频用云端转写')
    } finally {
      globalThis.fetch = origFetch
      window.location.hash = origHash
      window.webkit = origWebkit
      window.__ZSJH_NATIVE__ = origNative
      window.__ZSJH_WORKBENCH_ACCESS__ = origDesktopAccess
      if (origToken === null) window.sessionStorage.removeItem('wb_access')
      else window.sessionStorage.setItem('wb_access', origToken)
      clearApiEtagCache()
      vi.useRealTimers()
    }
  })

  it.each([
    [
      'capture_epoch changed',
      {
        provider: 'dashscope',
        destination: 'wss://dashscope.aliyuncs.com/api-ws/v1/inference',
        settings_revision: 5,
        capture_epoch: 'ep-new-2',
        sources: ['system', 'microphone'],
      },
    ],
    [
      'destination changed',
      {
        provider: 'dashscope',
        destination: 'wss://dashscope-alt.example.invalid/api-ws/v1/inference',
        settings_revision: 5,
        capture_epoch: 'ep-1',
        sources: ['system', 'microphone'],
      },
    ],
    [
      'settings_revision changed',
      {
        provider: 'dashscope',
        destination: 'wss://dashscope.aliyuncs.com/api-ws/v1/inference',
        settings_revision: 6,
        capture_epoch: 'ep-1',
        sources: ['system', 'microphone'],
      },
    ],
    [
      'sources changed',
      {
        provider: 'dashscope',
        destination: 'wss://dashscope.aliyuncs.com/api-ws/v1/inference',
        settings_revision: 5,
        capture_epoch: 'ep-1',
        sources: ['system'],
      },
    ],
  ] as const)(
    'B3-FE cross-target guard (%s): auto-unchecks cloud audio on background target mutation and blocks stale submission until re-confirmed',
    async (_label, mutatedTarget) => {
      const liveStar = makeMeeting({ id: 'm-star-7', title: '星桥生产部署同步', state: 'active' })
      const onResume = vi.fn().mockResolvedValue(undefined)
      const initialTarget = {
        provider: 'dashscope',
        destination: 'wss://dashscope.aliyuncs.com/api-ws/v1/inference',
        settings_revision: 5,
        capture_epoch: 'ep-1',
        sources: ['system', 'microphone'],
      }

      const renderCapsule = (cloudTarget: NonNullable<LocalOnlyStatusResponse['cloud_speech_target']>) => (
        <DataFlowCapsule
          targetMeeting={liveStar}
          isControllingBackgroundRecording={false}
          effectiveTheme="light"
          modelRecipientName="DeepSeek"
          nativeSwitch={{
            meetingId: 'm-star-7',
            captureEpoch: cloudTarget.capture_epoch || 'ep-1',
            state: 'local_only',
            label: '仅本机',
            cloudStopped: true,
            bufferCleared: true,
            fallbackProvider: 'qwen_local',
            reason: null,
          }}
          backendStatus={{
            active: true,
            state: 'local_only',
            verified: true,
            cloud_speech_target: cloudTarget,
          }}
          pendingSwitchMeetingId={null}
          onSwitchToLocalOnly={vi.fn()}
          onReverifyLocalOnly={vi.fn()}
          onResumeFromLocalOnly={onResume}
        />
      )

      const view = render(renderCapsule(initialTarget))
      fireEvent.click(screen.getByRole('button', { name: '恢复对外处理' }))

      // User explicitly checks cloud audio for initialTarget
      let checkboxes = screen.getAllByRole('checkbox') as HTMLInputElement[]
      fireEvent.click(checkboxes[1])
      expect(checkboxes[1].checked).toBe(true)

      // Target mutates in the background while modal stays open -> MUST immediately uncheck & warn!
      view.rerender(renderCapsule({ ...mutatedTarget, sources: [...mutatedTarget.sources] }))
      checkboxes = screen.getAllByRole('checkbox') as HTMLInputElement[]
      expect(checkboxes[1].checked).toBe(false)
      expect(screen.getByTestId('restore-cloud-target-changed-notice').textContent).toContain(
        '已取消勾选',
      )

      // Clicking confirm without re-checking MUST NOT submit cloud audio for the new target!
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '确认按所选通道恢复' }))
      })
      expect(onResume).toHaveBeenCalledTimes(1)
      expect(onResume).toHaveBeenLastCalledWith(liveStar, {
        resumeTextModel: true,
        resumeCloudAudio: false,
        captureEpoch: mutatedTarget.capture_epoch,
      })

      // Re-open, review mutatedTarget, explicitly re-check cloud audio -> submits all 5 new binding fields!
      fireEvent.click(screen.getByRole('button', { name: '恢复对外处理' }))
      checkboxes = screen.getAllByRole('checkbox') as HTMLInputElement[]
      expect(checkboxes[1].checked).toBe(false)
      fireEvent.click(checkboxes[1])
      expect(checkboxes[1].checked).toBe(true)
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '确认按所选通道恢复' }))
      })
      expect(onResume).toHaveBeenCalledTimes(2)
      expect(onResume).toHaveBeenLastCalledWith(liveStar, {
        resumeTextModel: true,
        resumeCloudAudio: true,
        captureEpoch: mutatedTarget.capture_epoch,
        speechProvider: mutatedTarget.provider,
        speechDestination: mutatedTarget.destination,
        speechSettingsRevision: mutatedTarget.settings_revision,
        speechSources: [...mutatedTarget.sources],
      })
    },
  )

  it('B3-FE 5-field completeness guard: disables cloud audio when settings_revision or capture_epoch is missing', () => {
    const liveStar = makeMeeting({ id: 'm-star-7', title: '星桥生产部署同步', state: 'active' })
    const makeStatus = (target: LocalOnlyStatusResponse['cloud_speech_target']): LocalOnlyStatusResponse => ({
      active: true,
      state: 'local_only',
      verified: true,
      cloud_speech_target: target,
    })

    const view = render(
      <DataFlowCapsule
        targetMeeting={liveStar}
        isControllingBackgroundRecording={false}
        effectiveTheme="light"
        modelRecipientName="DeepSeek"
        nativeSwitch={{
          meetingId: 'm-star-7',
          captureEpoch: 'ep-1',
          state: 'local_only',
          label: '仅本机',
          cloudStopped: true,
          bufferCleared: true,
          fallbackProvider: 'qwen_local',
          reason: null,
        }}
        backendStatus={makeStatus({
          provider: 'dashscope',
          destination: 'wss://dashscope.aliyuncs.com/api-ws/v1/inference',
          capture_epoch: 'ep-1',
          sources: ['system'],
        })}
        pendingSwitchMeetingId={null}
        onSwitchToLocalOnly={vi.fn()}
        onReverifyLocalOnly={vi.fn()}
        onResumeFromLocalOnly={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: '恢复对外处理' }))
    let checkboxes = screen.getAllByRole('checkbox') as HTMLInputElement[]
    expect(checkboxes[1].disabled).toBe(true)
    expect(screen.getByText(/缺少云端语音配置版本信息/)).toBeVisible()

    view.rerender(
      <DataFlowCapsule
        targetMeeting={liveStar}
        isControllingBackgroundRecording={false}
        effectiveTheme="light"
        modelRecipientName="DeepSeek"
        nativeSwitch={{
          meetingId: 'm-star-7',
          captureEpoch: 'ep-1',
          state: 'local_only',
          label: '仅本机',
          cloudStopped: true,
          bufferCleared: true,
          fallbackProvider: 'qwen_local',
          reason: null,
        }}
        backendStatus={makeStatus({
          provider: 'dashscope',
          destination: 'wss://dashscope.aliyuncs.com/api-ws/v1/inference',
          settings_revision: 5,
          sources: ['system'],
        })}
        pendingSwitchMeetingId={null}
        onSwitchToLocalOnly={vi.fn()}
        onReverifyLocalOnly={vi.fn()}
        onResumeFromLocalOnly={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    checkboxes = screen.getAllByRole('checkbox') as HTMLInputElement[]
    expect(checkboxes[1].disabled).toBe(true)
    expect(screen.getByText(/缺少当前采音轮次标识/)).toBeVisible()
  })
})
