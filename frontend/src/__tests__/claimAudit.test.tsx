import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { App } from '../App'
import {
  ClaimAuditPane,
  formatClaimAuditMarkdown,
  sanitizeAuditFilename,
} from '../components/meeting/ClaimAuditPane'
import { QuestionDialog } from '../components/dialogs/ContentDialogs'
import { MeetingView } from '../components/meeting/MeetingView'
import type {
  AuditPromoteContext,
  ClaimAuditDocument,
  ClaimAuditItem,
  MeetingRecord,
  MeetingSnapshot,
} from '../lib/types'

vi.mock('../components/liquid-glass', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../components/liquid-glass')>()),
  GlassLayer: () => null,
  GlassStyles: () => null,
}))

vi.mock('../components/liquid-glass/glass-toast', () => ({
  GlassToaster: () => null,
  toast: vi.fn(),
}))

vi.mock('../components/liquid-glass/glass-dialog', () => ({
  GlassDialog: ({ open, children }: { open: boolean; children: React.ReactNode }) =>
    open ? <div role="dialog">{children}</div> : null,
  GlassDialogContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDialogTitle: ({ children }: { children: React.ReactNode }) => <h2>{children}</h2>,
  GlassDialogDescription: ({ children }: { children: React.ReactNode }) => <p>{children}</p>,
  GlassDialogFooter: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}))

if (!Element.prototype.getAnimations) {
  Object.defineProperty(Element.prototype, 'getAnimations', { configurable: true, value: () => [] })
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
  window.sessionStorage.removeItem('wb_access')
  window.history.replaceState(null, '', '#meetings')
})

function makeItem(overrides: Partial<ClaimAuditItem> = {}): ClaimAuditItem {
  return {
    id: 'ca-01',
    tier: 'P0',
    title: '星桥网关延迟低于10毫秒缺少压测依据',
    impact: '可能误导客户验收承诺',
    route: 'public',
    needed_evidence: '独立压测报告',
    origins: ['open_claims', 'adversarial_gaps'],
    source_refs: [
      {
        segment_id: 'seg-1',
        revision: 1,
        audio_start_ms: 65000,
        quote: '星桥网关在百并发下延迟低于十毫秒。',
        segment_stale: false,
      },
    ],
    number_warnings: [],
    disposition: 'open',
    promoted_question_id: null,
    ...overrides,
  }
}

function makeDoc(overrides: Partial<ClaimAuditDocument> = {}): ClaimAuditDocument {
  return {
    meeting_id: 'wb-synth-1',
    state: 'completed',
    generation: 1,
    basis_stale: false,
    p0_count: 1,
    p1_count: 1,
    unresolved_p0_count: 1,
    truncated_scope_note: null,
    items: [
      makeItem({ id: 'ca-01', tier: 'P0' }),
      makeItem({ id: 'ca-02', tier: 'P1', title: '云海存储扩容周期未确认', route: 'internal' }),
    ],
    ...overrides,
  }
}

const auditCapabilities = {
  model_enabled: true,
  model_consent: { recipient_id: 'model-test-a', name: 'Synthetic model A', base_url: 'http://localhost:9000/v1' },
}

function makeMeeting(overrides: Partial<MeetingRecord> = {}): MeetingRecord {
  return {
    id: 'wb-synth-1',
    title: '合成技术评审/方案:测试',
    state: 'ended',
    data_scope: 'real',
    input_kind: 'live',
    permissions: { model: true, model_recipient: 'model-test-a', search: true, auto_search: true },
    summary: { state: 'completed' },
    claim_audit: {
      state: 'completed',
      generation: 1,
      basis_stale: false,
      p0_count: 1,
      p1_count: 1,
      unresolved_p0_count: 1,
    },
    ...overrides,
  }
}

describe('ClaimAuditPane & Markdown export', () => {
  it('sanitizes filename illegal characters and excludes dismissed items from Markdown', () => {
    expect(sanitizeAuditFilename('季度评审/方案:V1*?<>|')).toBe('风险审校-季度评审-方案-V1-----.md')
    const doc = makeDoc({
      items: [
        makeItem({ id: 'ca-01', tier: 'P0', disposition: 'open' }),
        makeItem({ id: 'ca-02', tier: 'P1', title: '已忽略条目不应导出', disposition: 'dismissed' }),
      ],
    })
    const md = formatClaimAuditMarkdown('星桥评审', doc)
    expect(md).toContain('星桥网关延迟低于10毫秒缺少压测依据')
    expect(md).toContain('[01:05]')
    expect(md).not.toContain('已忽略条目不应导出')
  })

  it.each([
    ['idle_no_transcript', 'idle', false, '暂无有效转写原话', true],
    ['idle_listen_skipped', 'idle', true, '已跳过自动风险审校', false],
    ['pending', 'pending', true, '等待纪要完成后自动运行风险审校', false],
    ['running', 'running', true, '正在审校本场主张与隐含前提', false],
    ['permission_revoked', 'permission_revoked', true, '当前模型授权未生效', false],
    ['failed', 'failed', true, '风险审校未完成', false],
    ['outcome_unknown', 'outcome_unknown', true, '上次风险审校状态未知', false],
  ])('renders %s state cleanly', (_name, state, hasTranscript, expectedText, expectDisabled) => {
    const meeting = makeMeeting({
      scene_gate: _name === 'idle_listen_skipped' ? { mode: 'listen' } : { mode: 'work' },
      claim_audit: { state, generation: 1 },
      ...(state === 'permission_revoked' ? { permissions: { model: false, search: false, auto_search: false } } : {}),
    })
    render(
      <ClaimAuditPane
        capabilities={auditCapabilities}
        meeting={meeting}
        doc={makeDoc({ state, items: [] })}
        loading={false}
        error={null}
        hasTranscript={hasTranscript}
        onRunAudit={vi.fn()}
        onItemAction={vi.fn()}
        onPromoteItem={vi.fn()}
        onInspectSource={vi.fn()}
        onSelectQuestion={vi.fn()}
        onRetryLoad={vi.fn()}
      />,
    )
    expect(screen.getByText(new RegExp(expectedText))).toBeTruthy()
    if (state === 'permission_revoked') {
      expect(screen.queryByRole('button', { name: /运行风险审校|重新审校/ })).toBeNull()
    } else if (state === 'idle') {
      const runButtons = screen.getAllByRole('button', { name: /运行风险审校/ })
      expect(runButtons).toHaveLength(1)
      if (expectDisabled) {
        expect(runButtons[0]).toBeDisabled()
      }
    }
  })

  it.each([true, false])('shows saved cards independently of the model grant; only manual retry dispatches (hasCards=%s)', (hasCards) => {
    const run = vi.fn().mockResolvedValue(undefined)
    const props = {
      doc: makeDoc({ state: 'permission_revoked', items: hasCards ? [makeItem({ disposition: 'ack' })] : [] }),
      loading: false, error: null, hasTranscript: true, capabilities: auditCapabilities,
      onRunAudit: run, onItemAction: vi.fn(), onPromoteItem: vi.fn(), onInspectSource: vi.fn(),
      onSelectQuestion: vi.fn(), onRetryLoad: vi.fn(), onOpenPermissions: vi.fn(),
    }
    const meeting = makeMeeting({ claim_audit: { state: 'permission_revoked', generation: 2, doc_generation: 1 } })
    const view = (allowed: boolean, changed = false) => <ClaimAuditPane {...props} meeting={{ ...meeting,
      permissions: { model: allowed, model_recipient: auditCapabilities.model_consent.recipient_id, search: false, auto_search: false, model_recipient_changed: changed },
    }} />
    const { rerender } = render(view(false))
    expect(Boolean(screen.queryByText('星桥网关延迟低于10毫秒缺少压测依据'))).toBe(hasCards)
    if (hasCards) expect(screen.getByRole('button', { name: '转为查证' })).toBeDisabled()
    else expect(screen.getByText(/暂无已保存的审校卡/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: '重试风险审校' })).toBeNull()
    expect(screen.getByRole('button', { name: '查看本场授权' })).toBeTruthy()
    rerender(view(true, true))
    expect(screen.queryByRole('button', { name: '重试风险审校' })).toBeNull()
    rerender(view(true))
    expect(screen.getByText(/本场模型授权已恢复/)).toBeTruthy()
    expect(run).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: '重试风险审校' }))
    if (hasCards) {
      expect(run).not.toHaveBeenCalled()
      fireEvent.click(screen.getByRole('button', { name: '确认替换并重审' }))
    }
    expect(run).toHaveBeenCalledTimes(1)
    expect(run).toHaveBeenCalledWith(hasCards)
  })

  it.each(['revoked', 'recipient-changed', 'disabled'] as const)(
    'closes stale rerun confirmation for a completed audit (%s) but keeps the saved card',
    (reason) => {
      const onRunAudit = vi.fn()
      const meeting = makeMeeting()
      const props = {
        meeting, capabilities: auditCapabilities,
        doc: makeDoc({ items: [makeItem({ disposition: 'ack' })] }),
        loading: false, error: null, hasTranscript: true, onRunAudit,
        onItemAction: vi.fn(), onPromoteItem: vi.fn(), onInspectSource: vi.fn(),
        onSelectQuestion: vi.fn(), onRetryLoad: vi.fn(),
      }
      const { rerender } = render(<ClaimAuditPane {...props} />)
      fireEvent.click(screen.getByRole('button', { name: '重新审校' }))
      expect(screen.getByRole('alertdialog')).toBeTruthy()
      rerender(<ClaimAuditPane {...props}
        meeting={reason === 'revoked' ? { ...meeting, permissions: { ...meeting.permissions!, model: false } } : meeting}
        capabilities={{
          ...auditCapabilities,
          model_enabled: reason !== 'disabled',
          model_consent: {
            ...auditCapabilities.model_consent,
            recipient_id: reason === 'recipient-changed' ? 'model-test-b' : 'model-test-a',
          },
        }}
      />)
      expect(screen.queryByRole('alertdialog')).toBeNull()
      expect(screen.getByRole('button', { name: '重新审校' })).toBeDisabled()
      expect(screen.getByRole('button', { name: '转为查证' })).toBeDisabled()
      expect(screen.getByRole('button', { name: '导出 Markdown' })).toBeEnabled()
      expect(screen.getByTestId('claim-audit-card-ca-01')).toBeTruthy()
      rerender(<ClaimAuditPane {...props} />)
      expect(screen.queryByRole('alertdialog')).toBeNull()
      expect(screen.getByRole('button', { name: '重新审校' })).toBeEnabled()
      expect(onRunAudit).not.toHaveBeenCalled()
    },
  )

  it('uses 重新审校 with single top action in completed empty state', () => {
    render(
      <ClaimAuditPane
        capabilities={auditCapabilities}
        meeting={makeMeeting({ claim_audit: { state: 'completed', generation: 1, p0_count: 0, p1_count: 0 } })}
        doc={makeDoc({ state: 'completed', items: [], p0_count: 0, p1_count: 0, unresolved_p0_count: 0 })}
        loading={false}
        error={null}
        hasTranscript
        onRunAudit={vi.fn()}
        onItemAction={vi.fn()}
        onPromoteItem={vi.fn()}
        onInspectSource={vi.fn()}
        onSelectQuestion={vi.fn()}
        onRetryLoad={vi.fn()}
      />,
    )
    expect(screen.getByText(/可点击上方「重新审校」/)).toBeTruthy()
    expect(screen.getAllByRole('button', { name: '重新审校' })).toHaveLength(1)
    expect(screen.queryByRole('button', { name: '运行风险审校' })).toBeNull()
  })

  it('expands P0 by default, uses distinct P1 tier badge, avoids duplicate re-run CTA, and requires confirm-replace', async () => {
    const onRunAudit = vi.fn().mockResolvedValue(undefined)
    const doc = makeDoc({
      basis_stale: true,
      items: [
        makeItem({ id: 'ca-01', tier: 'P0', disposition: 'ack' }),
        makeItem({ id: 'ca-02', tier: 'P1', title: '折叠的P1条目', disposition: 'open' }),
      ],
    })
    render(
      <ClaimAuditPane
        capabilities={auditCapabilities}
        meeting={makeMeeting()}
        doc={doc}
        loading={false}
        error={null}
        hasTranscript
        onRunAudit={onRunAudit}
        onItemAction={vi.fn()}
        onPromoteItem={vi.fn()}
        onInspectSource={vi.fn()}
        onSelectQuestion={vi.fn()}
        onRetryLoad={vi.fn()}
      />,
    )
    expect(screen.getByText('星桥网关延迟低于10毫秒缺少压测依据')).toBeTruthy()
    expect(screen.queryByText('折叠的P1条目')).toBeNull()
    expect(screen.getAllByRole('button', { name: /重新审校/ })).toHaveLength(1)

    fireEvent.click(screen.getByRole('button', { name: /重要审校（P1/ }))
    expect(screen.getByText('折叠的P1条目')).toBeTruthy()
    expect(screen.getByText('重要审校')).toBeTruthy()
    expect(screen.getAllByText('待核对')).toHaveLength(1)

    // Triggering re-run with disposed items opens confirmation and hides duplicate re-run triggers
    fireEvent.click(screen.getByRole('button', { name: /重新审校/ }))
    expect(onRunAudit).not.toHaveBeenCalled()
    expect(screen.getByRole('alertdialog', { name: '确认替换已有风险审校' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: '重新审校' })).toBeNull()
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '确认替换并重审' }))
    })
    await waitFor(() => expect(onRunAudit).toHaveBeenCalledWith(true))
  })

  it.each(['failed', 'outcome_unknown'] as const)(
    'shows top retry banner when re-run %s while preserving existing items',
    (state) => {
      render(
        <ClaimAuditPane
        capabilities={auditCapabilities}
          meeting={makeMeeting({ claim_audit: { state, generation: 1, p0_count: 1, p1_count: 1 } })}
          doc={makeDoc({
            state,
            error_details: {
              label: state === 'failed' ? '重新审校失败' : '重新审校结果未知',
              message: '模型连接超时，当前保留上次审校结果。',
            },
          })}
          loading={false}
          error={null}
          hasTranscript
          onRunAudit={vi.fn()}
          onItemAction={vi.fn()}
          onPromoteItem={vi.fn()}
          onInspectSource={vi.fn()}
          onSelectQuestion={vi.fn()}
          onRetryLoad={vi.fn()}
        />,
      )
      expect(screen.getByRole('alert')).toHaveTextContent('模型连接超时，当前保留上次审校结果。')
      expect(screen.getByRole('button', { name: '重试风险审校' })).toBeTruthy()
      expect(screen.queryByRole('button', { name: '重新审校' })).toBeNull()
      expect(screen.getByText('星桥网关延迟低于10毫秒缺少压测依据')).toBeTruthy()
    },
  )

  it('keeps a single retry CTA when basis_stale coincides with inline failure retry banner', () => {
    render(
      <ClaimAuditPane
        capabilities={auditCapabilities}
        meeting={makeMeeting({
          claim_audit: { state: 'failed', generation: 1, basis_stale: true, p0_count: 1, p1_count: 1 },
        })}
        doc={makeDoc({
          state: 'failed',
          basis_stale: true,
          error_details: {
            label: '重新审校失败',
            message: '模型连接超时，当前保留上次审校结果。',
          },
        })}
        loading={false}
        error={null}
        hasTranscript
        onRunAudit={vi.fn()}
        onItemAction={vi.fn()}
        onPromoteItem={vi.fn()}
        onInspectSource={vi.fn()}
        onSelectQuestion={vi.fn()}
        onRetryLoad={vi.fn()}
      />,
    )
    expect(screen.getByRole('alert')).toHaveTextContent('模型连接超时，当前保留上次审校结果。')
    expect(screen.getByRole('status')).toHaveTextContent('本场转写原话已更新，当前风险审校结果可能已过时。')
    expect(screen.getByRole('button', { name: '重试风险审校' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: '重新审校' })).toBeNull()
  })
})

describe('QuestionDialog auditPromoteContext dynamic required validation', () => {
  it.each([
    ['public', false, true],
    ['mixed', false, true],
    ['internal', false, false],
    ['clarify', false, false],
    ['internal', true, true],
    ['clarify', true, true],
  ] as const)(
    'route=%s forceWeb=%s -> publicQueryRequired=%s',
    (route, forceWeb, expectedRequired) => {
      const ctx: AuditPromoteContext = {
        itemId: 'ca-01',
        generation: 1,
        route,
        initialTitle: '合成审校标题',
        sourceRefs: [
          { segment_id: 'seg-1', revision: 1, quote: '只读原话摘录内容' },
        ],
      }
      render(
        <QuestionDialog
          open
          onOpenChange={vi.fn()}
          prefill=""
          editingQuestion={null}
          auditPromoteContext={ctx}
          onSubmit={vi.fn().mockResolvedValue(undefined)}
        />,
      )
      expect(screen.getByText('只读原话摘录内容')).toBeTruthy()
      const queryInput = screen.getByLabelText(/可公开的搜索词/) as HTMLInputElement
      expect(queryInput.value).toBe('')
      if (forceWeb) {
        fireEvent.click(screen.getByRole('checkbox'))
      }
      const submitBtn = screen.getByRole('button', { name: '确认转为查证' })
      if (expectedRequired) {
        expect(queryInput.placeholder).toContain('脱敏公开检索词')
        expect(submitBtn).toBeDisabled()
        fireEvent.change(queryInput, { target: { value: '公开 压测 标准' } })
        expect(submitBtn).not.toBeDisabled()
      } else {
        expect(queryInput.placeholder).toBe('勾选下方「本次必须联网查证」后填写，留空则按内部记录核验')
        expect(submitBtn).not.toBeDisabled()
      }
    },
  )
})

describe('MeetingView listen banner & owner-only summary sub-switch', () => {
  function baseSnapshot(overrides: Partial<MeetingRecord> = {}): MeetingSnapshot {
    return {
      meeting: makeMeeting(overrides),
      segments: [{ id: 'seg-1', segment_id: 'seg-1', revision: 1, source: 'microphone', text: '合成原话', event_seq: 1 }],
      segment_count: 1,
      questions: [],
      documents: [],
      activity: [],
      capabilities: { model_enabled: true, search_enabled: true },
    }
  }

  function viewProps(snapshot: MeetingSnapshot, extra: Record<string, unknown> = {}) {
    return {
      snapshot,
      loading: false,
      isOwner: true,
      nativeAvailable: false,
      nativeState: null,
      layout: 'a' as const,
      effectiveTheme: 'light' as const,
      serverOffsetMs: 0,
      nowMs: Date.now(),
      meetingTab: 'summary' as const,
      detailTab: 'answer' as const,
      queueFilter: 'all' as const,
      selectedQuestionId: null,
      summaryContent: '## 纪要正文',
      summaryLoading: false,
      filePreviewKind: null,
      filePreviewContent: null,
      filePreviewLoading: false,
      segments: snapshot.segments,
      hasMoreOlder: false,
      showingOlderPage: false,
      loadingOlder: false,
      followLatest: true,
      focusedSegmentId: null,
      focusRequestSeq: 0,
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
      onAddUtterance: vi.fn(),
      onOpenQuestionDialog: vi.fn(),
      onOpenPublicQueryDialog: vi.fn(),
      onQuestionAction: vi.fn(),
      onMemoryEntryAction: vi.fn(),
      onStartListening: vi.fn(),
      onStopListening: vi.fn(),
      onToggleResearchAutomation: vi.fn(),
      onRetryCoordinator: vi.fn(),
      onDetectionTaskAction: vi.fn(),
      onRunDemo: vi.fn(),
      onRevokeSpeech: vi.fn(),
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
      onDownloadTranscript: vi.fn(),
      onRetryArchive: vi.fn(),
      onRegenerateSummary: vi.fn(),
      onMergeAudio: vi.fn(),
      onOpenRecording: vi.fn(),
      onRetranscribeRecording: vi.fn(),
      onContinueImport: vi.fn(),
      onRestartImport: vi.fn(),
      onSearchFilterChange: vi.fn(),
      onLoadMoreSearch: vi.fn(),
      onCloseFullSearch: vi.fn(),
      onSummarySubTabChange: vi.fn(),
      onOverrideSceneGate: vi.fn().mockResolvedValue(undefined),
      ...extra,
    }
  }

  it.each([
    ['a', 'active', true],
    ['b', 'active', true],
    ['a', 'ended', true],
    ['b', 'ended', false],
  ] as const)('shows listen banner in layout=%s state=%s isOwner=%s', (layout, state, isOwner) => {
    const snap = baseSnapshot({ state, scene_gate: { mode: 'listen' } })
    render(<MeetingView {...viewProps(snap, { layout, isOwner })} />)
    expect(screen.getByTestId('scene-gate-listen-banner')).toBeTruthy()
    const overrideBtn = screen.queryByRole('button', { name: '按工作会议处理' })
    if (isOwner) expect(overrideBtn).toBeTruthy()
    else expect(overrideBtn).toBeNull()
    expect(screen.queryByRole('button', { name: /暂停自动查证|恢复自动查证/ })).toBeNull()
  })

  it('hides summary sub-switch for non-owner and hides summary actions when claim_audit sub-tab is active', () => {
    const snap = baseSnapshot({ state: 'ended' })
    const { rerender } = render(<MeetingView {...viewProps(snap, { isOwner: false })} />)
    expect(screen.queryByRole('tab', { name: /风险审校/ })).toBeNull()

    rerender(
      <MeetingView
        {...viewProps(snap, {
          isOwner: true,
          summarySubTab: 'claim_audit',
          claimAuditDoc: makeDoc(),
        })}
      />,
    )
    expect(screen.getByRole('tab', { name: /风险审校/ })).toBeTruthy()
    expect(screen.queryByRole('button', { name: '反馈写法' })).toBeNull()
    expect(screen.getByText('星桥网关延迟低于10毫秒缺少压测依据')).toBeTruthy()
  })
})

describe('App claim-audit integration', () => {
  function makeDeferredResponse() {
    let resolve!: (res: Response) => void
    let reject!: (err: Error) => void
    const promise = new Promise<Response>((res, rej) => {
      resolve = res
      reject = rej
    })
    return {
      promise,
      resolveJson: async (data: unknown, status = 200) => {
        await act(async () => resolve(Response.json(data, { status })))
      },
      reject: async (err: Error) => {
        await act(async () => reject(err))
      },
    }
  }

  function appMeeting(id: string, title: string, includeAudit = true) {
    return {
      id,
      title,
      state: 'ended',
      data_scope: 'real',
      input_kind: 'live',
      permissions: { model: true, model_recipient: 'model-test-a', search: true, auto_search: true },
      summary: { state: 'completed', generation: 1 },
      ...(includeAudit
        ? {
            claim_audit: {
              state: 'completed',
              generation: 1,
              basis_stale: false,
              p0_count: 1,
              p1_count: 0,
              unresolved_p0_count: 1,
              updated_at: 1700000001,
            },
          }
        : {}),
    }
  }

  it('aborts stale GET /claim-audit on meeting switch and ignores late response', async () => {
    window.sessionStorage.setItem('wb_access', 'synthetic')
    window.history.replaceState(null, '', '#meeting/m-a?view=summary')

    const auditA = makeDeferredResponse()
    const auditBCalls: Array<ReturnType<typeof makeDeferredResponse>> = []
    const signals: Record<string, AbortSignal | undefined> = {}

    vi.stubGlobal(
      'fetch',
      vi.fn((input: string | URL, init?: RequestInit) => {
        const url = String(input)
        if (url.endsWith('/home')) {
          return Promise.resolve(
            Response.json({
              member: { role: 'owner' },
              meetings: [appMeeting('m-a', '合成会议甲'), appMeeting('m-b', '合成会议乙')],
              materials: [],
            }),
          )
        }
        if (url.includes('/meetings/m-a/snapshot')) {
          return Promise.resolve(
            Response.json({
              meeting: appMeeting('m-a', '合成会议甲'),
              segments: [{ id: 'seg-a1', segment_id: 'seg-a1', revision: 1, source: 'microphone', text: '甲原话', event_seq: 1 }],
              documents: [],
              questions: [],
              activity: [],
            }),
          )
        }
        if (url.includes('/meetings/m-b/snapshot')) {
          return Promise.resolve(
            Response.json({
              meeting: appMeeting('m-b', '合成会议乙'),
              segments: [{ id: 'seg-b1', segment_id: 'seg-b1', revision: 1, source: 'microphone', text: '乙原话', event_seq: 1 }],
              documents: [],
              questions: [],
              activity: [],
            }),
          )
        }
        if (url.includes('/meetings/m-a/claim-audit')) {
          signals['m-a'] = init?.signal ?? undefined
          return auditA.promise
        }
        if (url.includes('/meetings/m-b/claim-audit')) {
          signals['m-b'] = init?.signal ?? undefined
          const d = makeDeferredResponse()
          auditBCalls.push(d)
          return d.promise
        }
        if (url.includes('/files/summary')) {
          return Promise.resolve(Response.json({ content: '## 纪要' }))
        }
        return Promise.resolve(Response.json({}))
      }),
    )

    render(<App />)
    fireEvent.click(await screen.findByRole('tab', { name: /风险审校/ }))
    await waitFor(() => expect(signals['m-a']).toBeDefined())

    // Switch to meeting B while meeting A's GET /claim-audit is still in flight
    await act(async () => {
      window.history.replaceState(null, '', '#meeting/m-b?view=summary')
      fireEvent(window, new HashChangeEvent('hashchange'))
    })
    await screen.findByRole('heading', { name: '合成会议乙' })
    fireEvent.click(await screen.findByRole('tab', { name: /风险审校/ }))
    await waitFor(() => expect(auditBCalls.length).toBeGreaterThan(0))
    expect(signals['m-a']?.aborted).toBe(true)

    await auditBCalls[auditBCalls.length - 1].resolveJson(
      makeDoc({
        meeting_id: 'm-b',
        items: [makeItem({ id: 'ca-b', title: '乙会议专属风险项' })],
      }),
    )
    expect(await screen.findByText('乙会议专属风险项')).toBeTruthy()

    // Late stale response from A must be ignored
    await auditA.resolveJson(
      makeDoc({
        meeting_id: 'm-a',
        items: [makeItem({ id: 'ca-a', title: '甲会议过期串显项' })],
      }),
    )
    expect(screen.queryByText('甲会议过期串显项')).toBeNull()
    expect(screen.getByText('乙会议专属风险项')).toBeTruthy()
  })

  it('handles jump/return loop, clears ghost return bar on tab switch or route leave, and falls back to TranscriptSourceDialog for unloaded segments', async () => {
    window.sessionStorage.setItem('wb_access', 'synthetic')
    window.history.replaceState(null, '', '#meeting/m-a?view=summary')

    const auditDoc = makeDoc({
      meeting_id: 'm-a',
      items: [
        makeItem({
          id: 'ca-loaded',
          tier: 'P0',
          title: '已加载原话审校项',
          source_refs: [
            { segment_id: 'seg-loaded', revision: 1, audio_start_ms: 1000, quote: '已加载发言原话', segment_stale: false },
            { segment_id: 'seg-unloaded-early', revision: 1, audio_start_ms: 500, quote: '超120段早期原话', segment_stale: false },
          ],
        }),
      ],
    })

    vi.stubGlobal(
      'fetch',
      vi.fn((input: string | URL) => {
        const url = String(input)
        if (url.endsWith('/home')) {
          return Promise.resolve(
            Response.json({
              member: { role: 'owner' },
              meetings: [appMeeting('m-a', '合成溯源会议')],
              materials: [],
            }),
          )
        }
        if (url.includes('/meetings/m-a/snapshot')) {
          return Promise.resolve(
            Response.json({
              meeting: appMeeting('m-a', '合成溯源会议'),
              segments: [
                { id: 'seg-loaded', segment_id: 'seg-loaded', revision: 1, source: 'microphone', text: '已加载发言原话', event_seq: 130 },
              ],
              segment_count: 130,
              documents: [],
              questions: [],
              activity: [],
            }),
          )
        }
        if (url.includes('/meetings/m-a/claim-audit')) {
          return Promise.resolve(Response.json(auditDoc))
        }
        if (url.includes('/meetings/m-a/transcript/seg-unloaded-early')) {
          return Promise.resolve(
            Response.json({
              id: 'seg-unloaded-early',
              revision: 1,
              text: '超120段早期原话正文内容',
              source: 'microphone',
              occurred_at: 1700000000,
            }),
          )
        }
        if (url.includes('/files/summary')) {
          return Promise.resolve(Response.json({ content: '## 纪要' }))
        }
        return Promise.resolve(Response.json({}))
      }),
    )

    render(<App />)
    fireEvent.click(await screen.findByRole('tab', { name: /风险审校/ }))
    await screen.findByText('已加载原话审校项')

    // 1. Loaded segment -> jump to transcript with return bar, then return back
    const inspectBtns = screen.getAllByRole('button', { name: '查看转写' })
    fireEvent.click(inspectBtns[0])
    expect(await screen.findByTestId('return-to-claim-audit-bar')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '返回风险审校' }))
    expect(await screen.findByText('已加载原话审校项')).toBeTruthy()

    // 2. Jump again, then switch to '会议文件' tab -> ghost return bar must be cleared when going back to transcript
    fireEvent.click(screen.getAllByRole('button', { name: '查看转写' })[0])
    expect(await screen.findByTestId('return-to-claim-audit-bar')).toBeTruthy()
    fireEvent.click(screen.getByRole('radio', { name: '会议文件' }))
    fireEvent.click(screen.getByRole('radio', { name: /实时转写/ }))
    expect(screen.queryByTestId('return-to-claim-audit-bar')).toBeNull()

    // 3. Jump again, leave meeting route to #meetings, return to same meeting -> ghost return bar cleared
    fireEvent.click(screen.getByRole('radio', { name: '会议纪要' }))
    fireEvent.click(await screen.findByRole('tab', { name: /风险审校/ }))
    await screen.findByText('已加载原话审校项')
    fireEvent.click(screen.getAllByRole('button', { name: '查看转写' })[0])
    expect(await screen.findByTestId('return-to-claim-audit-bar')).toBeTruthy()
    await act(async () => {
      window.history.replaceState(null, '', '#meetings')
      fireEvent(window, new HashChangeEvent('hashchange'))
    })
    await act(async () => {
      window.history.replaceState(null, '', '#meeting/m-a?view=transcript')
      fireEvent(window, new HashChangeEvent('hashchange'))
    })
    await screen.findByText('已加载发言原话')
    expect(screen.queryByTestId('return-to-claim-audit-bar')).toBeNull()

    // 4. Unloaded (>120) segment -> falls back to TranscriptSourceDialog
    fireEvent.click(screen.getByRole('radio', { name: '会议纪要' }))
    fireEvent.click(await screen.findByRole('tab', { name: /风险审校/ }))
    await screen.findByText('已加载原话审校项')
    fireEvent.click(screen.getAllByRole('button', { name: '查看转写' })[1])
    expect(await screen.findByDisplayValue('超120段早期原话正文内容')).toBeTruthy()
  })

  it.each(['member', 'recipient'] as const)('closes an open promote dialog on %s change', async (changed) => {
    window.sessionStorage.setItem('wb_access', 'synthetic')
    window.history.replaceState(null, '', '#meeting/m-a?view=summary')

    let role: 'owner' | 'member' = 'owner'
    let recipient = 'model-test-a'
    vi.stubGlobal(
      'fetch',
      vi.fn((input: string | URL) => {
        const url = String(input)
        if (url.endsWith('/home')) {
          return Promise.resolve(
            Response.json({
              member: { role },
              meetings: [appMeeting('m-a', '权限降级关窗测试', role === 'owner')],
              materials: [],
            }),
          )
        }
        if (url.includes('/meetings/m-a/snapshot')) {
          return Promise.resolve(
            Response.json({
              meeting: appMeeting('m-a', '权限降级关窗测试', role === 'owner'),
              capabilities: { ...auditCapabilities, model_consent: { ...auditCapabilities.model_consent, recipient_id: recipient } },
              segments: [{ id: 'seg-1', segment_id: 'seg-1', revision: 1, source: 'microphone', text: '原话', event_seq: 1 }],
              documents: [],
              questions: [],
              activity: [],
            }),
          )
        }
        if (url.includes('/meetings/m-a/claim-audit')) {
          return Promise.resolve(Response.json(makeDoc({ meeting_id: 'm-a' })))
        }
        if (url.includes('/files/summary')) {
          return Promise.resolve(Response.json({ content: '## 纪要' }))
        }
        return Promise.resolve(Response.json({}))
      }),
    )

    render(<App />)
    fireEvent.click(await screen.findByRole('tab', { name: /风险审校/ }))
    fireEvent.click(await screen.findByRole('button', { name: '转为查证' }))
    expect(await screen.findByText('转为查证问题')).toBeTruthy()

    if (changed === 'member') role = 'member'
    else recipient = 'model-test-b'
    await act(async () => {
      fireEvent(window, new CustomEvent('zsjh-meeting-dirty'))
    })
    await waitFor(() => expect(screen.queryByText('转为查证问题')).toBeNull())
    if (changed === 'recipient') {
      expect(screen.getByRole('button', { name: '转为查证' })).toBeDisabled()
      expect(screen.getByTestId('claim-audit-card-ca-01')).toBeTruthy()
    }
  })
})

it('excludes whole locally bound cards from Markdown, blocks stale source jumps and promotion',()=>{
  const local=makeItem({title:'合成私下核定卡',local_speaker_evidence:{state:'needs_review',binding_version:2}})
  const doc=makeDoc({items:[local,makeItem({id:'unrelated',title:'普通卡无关',source_refs:[]})]})
  const md=formatClaimAuditMarkdown('合成会议',doc)
  expect(md).not.toContain(local.title);expect(md).not.toContain(local.source_refs[0].quote);expect(md).toContain('普通卡无关');expect(md).toContain('已省略')
  render(<ClaimAuditPane meeting={makeMeeting()} doc={makeDoc({items:[local]})} loading={false} error={null} hasTranscript capabilities={auditCapabilities}
    onRunAudit={vi.fn()} onItemAction={vi.fn()} onPromoteItem={vi.fn()} onInspectSource={vi.fn()} onSelectQuestion={vi.fn()} onRetryLoad={vi.fn()}/>)
  expect(screen.getByRole('button',{name:'转为查证'})).toBeDisabled()
  expect(screen.getByRole('button',{name:'已核对'})).toBeDisabled()
  expect(screen.queryByRole('button',{name:'查看转写'})).toBeNull()
  expect(screen.queryByRole('button',{name:'核对本机原话关联'})).toBeNull()
})
it('only shows person on opt-in, performs an exact versioned binding, hides it when access ends',async()=>{
  vi.useFakeTimers({shouldAdvanceTime:true})
  try{
    const {statusPath}=await import('../lib/speakerViewLease')
    const c={display_name:'合成人甲',reference:{segment_id:'seg-1',revision:1},authorization_version:3,attribution_version:4,link_version:2}
    let off=false
    const callback=vi.fn()
    const api=vi.fn(async (p:string,o?:{method?:string;body?:unknown})=>{
      if(p===statusPath)return {available:!off,stamp:'a'.repeat(64)}
      if(o?.method==='POST')return {state:'bound_locally',binding_version:1}
      return {binding:null,candidates:[c],generation:1}
    })
    render(<ClaimAuditPane meeting={makeMeeting()} doc={makeDoc({items:[makeItem()]})} loading={false} error={null} hasTranscript capabilities={auditCapabilities}
      speakerScope={{api:api as never,current:()=>true,meetingId:'wb-synth-1'}}
      onRunAudit={vi.fn()} onItemAction={vi.fn()} onPromoteItem={vi.fn()} onInspectSource={vi.fn()} onSelectQuestion={vi.fn()} onRetryLoad={callback}/>)
    expect(api).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button',{name:'核对本机原话关联'}))
    const candidate=await screen.findByRole('radio',{name:/合成人甲/})
    expect(screen.getByRole('button',{name:'确认仅关联本卡'})).toBeDisabled()
    fireEvent.click(candidate);fireEvent.click(screen.getByRole('button',{name:'确认仅关联本卡'}))
    await waitFor(()=>expect(callback).toHaveBeenCalled())
    expect(api.mock.calls.find(([,o])=>o?.method==='POST')?.[1]?.body).toEqual({reference:c.reference,expected_authorization_version:3,expected_attribution_version:4,expected_link_version:2,expected_generation:1,expected_binding_version:0,confirmed:true})
    off=true
    await act(async()=>{await vi.advanceTimersByTimeAsync(700)})
    await waitFor(()=>expect(screen.queryByRole('radio',{name:/合成人甲/})).toBeNull(),{timeout:1900})
  }finally{vi.useRealTimers()}
})
