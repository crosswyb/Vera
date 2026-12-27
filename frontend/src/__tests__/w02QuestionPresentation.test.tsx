import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { App } from '../App'
import { MeetingView } from '../components/meeting/MeetingView'
import { QuestionsPane, type QueueFilterKind } from '../components/meeting/QuestionsPane'
import { TranscriptPane } from '../components/meeting/TranscriptPane'
import { DossierPane } from '../components/meeting/DossierPane'
import { QuestionDialog } from '../components/dialogs/ContentDialogs'
import { FeishuSettingsTab } from '../components/settings/FeishuSettingsTab'
import {
  buildQuestionQueueView,
  countOtherActiveSummaryTermCorrections,
  feishuConfirmationNotice,
  findRelatedDiscussionQuestions,
  hasActiveSummaryTermCorrection,
  hasTopicCapability,
  matchesQuestionTab,
  projectMeetingSearch,
  questionPresentation,
  selectCurrentQuestions,
  type EvidenceContext,
} from '../components/meeting/questionPresentation'
import {
  isActionableQuestion,
  isDoneQuestion,
  isWorkingQuestion,
  questionStateLabel,
} from '../lib/format'
import type {
  FeishuNeedsConfirmation,
  FeishuPendingJob,
  FeishuPendingStatus,
  FeishuSettingsPayload,
  HomeResponse,
  MeetingSearchResult,
  MeetingSnapshot,
  NativeState,
  QuestionRecord,
  TranscriptSegment,
} from '../lib/types'

vi.mock('../components/liquid-glass', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../components/liquid-glass')>()),
  GlassStyles: () => null,
  GlassLayer: () => null,
  GlassButton: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
    <button {...props}>{children}</button>
  ),
  GlassSlideToConfirm: ({
    children,
    onConfirm,
  }: {
    children: React.ReactNode
    onConfirm?: () => void
  }) => (
    <button type="button" onClick={onConfirm}>
      {children}
    </button>
  ),
  GlassTabs: ({
    options,
    value,
    onValueChange,
    'aria-label': ariaLabel,
  }: {
    options: Array<{ value: string; label: string }>
    value: string
    onValueChange: (v: string) => void
    'aria-label'?: string
  }) => (
    <div role="tablist" aria-label={ariaLabel}>
      {options.map((o) => (
        <button
          key={o.value}
          role="tab"
          aria-selected={o.value === value}
          onClick={() => onValueChange(o.value)}
        >
          {o.label}
        </button>
      ))}
    </div>
  ),
}))

vi.mock('../components/liquid-glass/glass-dialog', () => ({
  GlassDialog: ({ open, children }: { open: boolean; children: React.ReactNode }) =>
    open ? <div role="dialog">{children}</div> : null,
  GlassDialogContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDialogTitle: ({ children }: { children: React.ReactNode }) => <h2>{children}</h2>,
  GlassDialogDescription: ({ children }: { children: React.ReactNode }) => <p>{children}</p>,
  GlassDialogFooter: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDialogClose: ({ children, onClick }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
    <button type="button" onClick={onClick}>{children}</button>
  ),
}))

vi.mock('../components/liquid-glass/glass-dropdown-menu', () => ({
  GlassDropdownMenu: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDropdownMenuTrigger: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  GlassDropdownMenuContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDropdownMenuItem: ({
    children,
    onSelect,
  }: {
    children: React.ReactNode
    onSelect?: () => void
  }) => (
    <button type="button" onClick={onSelect}>
      {children}
    </button>
  ),
  GlassDropdownMenuSeparator: () => <hr />,
}))

vi.mock('../components/liquid-glass/glass-toast', () => ({
  GlassToaster: () => null,
  toast: vi.fn(),
}))

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  window.sessionStorage.clear()
  window.localStorage.clear()
  window.history.replaceState(null, '', '#meetings')
})

const SYNTH_SEGMENTS: TranscriptSegment[] = [
  {
    meeting_id: 'm-synth',
    type: 'transcript.final',
    segment_id: 'seg-1',
    revision: 1,
    source: 'system',
    text: '青岚试点计划确认在 18 日进行。',
  },
  {
    meeting_id: 'm-synth',
    type: 'transcript.final',
    segment_id: 'seg-2',
    revision: 1,
    source: 'microphone',
    text: '白榆演练需要确认标准版本和接口范围。',
  },
]

function makeEvidenceContext(overrides: Partial<EvidenceContext> = {}): EvidenceContext {
  return {
    api: vi.fn() as unknown as EvidenceContext['api'],
    meetingId: 'm-synth',
    page: { revision_epoch: 1 },
    segments: SYNTH_SEGMENTS,
    authGeneration: 1,
    current: () => true,
    available: true,
    revealTranscript: vi.fn(),
    feishuPendingStatus: 'ok',
    feishuPendingByQuestion: {},
    ...overrides,
  }
}

function makeInferredQuestion(overrides: Partial<QuestionRecord> = {}): QuestionRecord {
  const id = overrides.id ?? 'q-inf-1'
  return {
    id,
    meeting_id: 'm-synth',
    version: 1,
    generation: 1,
    title: `合成推断问题 ${id}`,
    state: 'completed',
    origin: 'coordinator',
    request_kind: 'inferred',
    initial_request_kind: 'inferred',
    manual_requested: false,
    priority: 0,
    basis_stale: false,
    feishu_review_required: false,
    anchor_ref: { segment_id: 'seg-1', revision: 1 },
    source_refs: [{ segment_id: 'seg-1', revision: 1 }],
    result: {
      answer: '合成核验结论正文',
      brief: { short_answer: '合成简答' },
      evidence_status: 'supported',
    },
    created_at: 1765000000,
    ...overrides,
  }
}

function makeExplicitQuestion(overrides: Partial<QuestionRecord> = {}): QuestionRecord {
  return makeInferredQuestion({
    id: 'q-exp-1',
    title: '合成明确问题',
    origin: 'coordinator',
    request_kind: 'explicit',
    initial_request_kind: 'explicit',
    manual_requested: false,
    ...overrides,
  })
}

function buildMeetingViewProps(
  snapshot: MeetingSnapshot,
  nativeState: NativeState | null = null,
  overrides: Partial<React.ComponentProps<typeof MeetingView>> = {},
): React.ComponentProps<typeof MeetingView> {
  return {
    snapshot,
    loading: false,
    isOwner: true,
    nativeAvailable: true,
    nativeState,
    liveSpeechProvider: 'apple_local',
    fileSpeechProvider: 'qwen_local',
    layout: 'b',
    effectiveTheme: 'light',
    serverOffsetMs: 0,
    nowMs: 1_765_000_000_000,
    meetingTab: 'transcript',
    detailTab: 'answer',
    queueFilter: 'all',
    selectedQuestionId: null,
    summaryContent: null,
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
    fullSearchOpen: false,
    searchQuery: '',
    searchFilter: 'all',
    searchResult: null,
    searchLoading: false,
    syncStatus: '已同步',
    authGeneration: 1,
    evidenceCurrent: () => true,
    localApi: vi.fn() as unknown as React.ComponentProps<typeof MeetingView>['localApi'],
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
    onOpenFeishuSettings: vi.fn(),
    onOpenFilePreview: vi.fn().mockResolvedValue(undefined),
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
    ...overrides,
  }
}

describe('T02.1: pure format.ts classification vs normalized questionPresentation 4-tab pagination', () => {
  it('preserves pure format.ts classification where raw answered/done are done while paused/waiting_dependency/unknown match none', () => {
    expect(isDoneQuestion('answered')).toBe(true)
    expect(isDoneQuestion('done')).toBe(true)
    expect(isDoneQuestion('completed')).toBe(true)
    expect(isDoneQuestion('insufficient')).toBe(true)
    expect(isDoneQuestion('superseded')).toBe(true)
    expect(isDoneQuestion('cancelled')).toBe(true)

    expect(isActionableQuestion('answered')).toBe(false)
    expect(isActionableQuestion('done')).toBe(false)
    expect(isActionableQuestion('outcome_unknown')).toBe(true)
    expect(isActionableQuestion('needs_review')).toBe(true)

    for (const working of ['backlog', 'queued', 'running', 'searching', 'synthesizing']) {
      expect(isWorkingQuestion(working)).toBe(true)
      expect(isActionableQuestion(working)).toBe(false)
      expect(isDoneQuestion(working)).toBe(false)
    }

    for (const allOnly of ['paused', 'waiting_dependency', 'legacy_unknown_v0']) {
      expect(isActionableQuestion(allOnly)).toBe(false)
      expect(isWorkingQuestion(allOnly)).toBe(false)
      expect(isDoneQuestion(allOnly)).toBe(false)
    }
    expect(questionStateLabel('legacy_unknown_v0')).toBe('未知状态')
  })

  it.each<{
    label: string
    question: QuestionRecord
    ctxOverrides?: Partial<EvidenceContext>
    expectedState: string
    tabs: Record<QueueFilterKind, boolean>
  }>([
    {
      label: 'raw answered normalizes to outcome_unknown -> action',
      question: makeExplicitQuestion({ id: 'q-ans', state: 'answered' }),
      expectedState: 'outcome_unknown',
      tabs: { all: true, action: true, working: false, done: false },
    },
    {
      label: 'raw done normalizes to outcome_unknown -> action',
      question: makeExplicitQuestion({ id: 'q-done', state: 'done' }),
      expectedState: 'outcome_unknown',
      tabs: { all: true, action: true, working: false, done: false },
    },
    {
      label: 'completed without valid answer -> outcome_unknown -> action',
      question: makeExplicitQuestion({ id: 'q-noans', state: 'completed', result: null }),
      expectedState: 'outcome_unknown',
      tabs: { all: true, action: true, working: false, done: false },
    },
    {
      label: 'insufficient without valid answer -> outcome_unknown -> action',
      question: makeExplicitQuestion({ id: 'q-ins-empty', state: 'insufficient', result: {} }),
      expectedState: 'outcome_unknown',
      tabs: { all: true, action: true, working: false, done: false },
    },
    {
      label: 'completed with basis_stale -> needs_review -> action',
      question: makeExplicitQuestion({ id: 'q-stale', state: 'completed', basis_stale: true }),
      expectedState: 'needs_review',
      tabs: { all: true, action: true, working: false, done: false },
    },
    {
      label: 'insufficient with retracted source -> needs_review -> action',
      question: makeExplicitQuestion({
        id: 'q-ret',
        state: 'insufficient',
        result: { answer: '证据不足正文', evidence_status: 'insufficient' },
      }),
      ctxOverrides: { page: { revision_epoch: 2, retracted_ids: ['seg-1'] } },
      expectedState: 'needs_review',
      tabs: { all: true, action: true, working: false, done: false },
    },
    {
      label: 'valid completed -> completed -> done',
      question: makeExplicitQuestion({ id: 'q-ok', state: 'completed' }),
      expectedState: 'completed',
      tabs: { all: true, action: false, working: false, done: true },
    },
    {
      label: 'valid insufficient -> insufficient -> done',
      question: makeExplicitQuestion({
        id: 'q-ins',
        state: 'insufficient',
        result: { answer: '未查到权威原文', evidence_status: 'insufficient' },
      }),
      expectedState: 'insufficient',
      tabs: { all: true, action: false, working: false, done: true },
    },
    {
      label: 'superseded -> done',
      question: makeExplicitQuestion({ id: 'q-sup', state: 'superseded', result: null }),
      expectedState: 'superseded',
      tabs: { all: true, action: false, working: false, done: true },
    },
    {
      label: 'cancelled -> done',
      question: makeExplicitQuestion({ id: 'q-can', state: 'cancelled', result: null }),
      expectedState: 'cancelled',
      tabs: { all: true, action: false, working: false, done: true },
    },
    {
      label: 'candidate -> action',
      question: makeInferredQuestion({ id: 'q-cand', state: 'candidate', result: null }),
      expectedState: 'candidate',
      tabs: { all: true, action: true, working: false, done: false },
    },
    {
      label: 'needs_approval -> action',
      question: makeInferredQuestion({ id: 'q-app', state: 'needs_approval', result: null }),
      expectedState: 'needs_approval',
      tabs: { all: true, action: true, working: false, done: false },
    },
    {
      label: 'needs_query -> action',
      question: makeExplicitQuestion({ id: 'q-nq', state: 'needs_query', result: null }),
      expectedState: 'needs_query',
      tabs: { all: true, action: true, working: false, done: false },
    },
    {
      label: 'failed -> action',
      question: makeExplicitQuestion({ id: 'q-fail', state: 'failed', error: '超时', result: null }),
      expectedState: 'failed',
      tabs: { all: true, action: true, working: false, done: false },
    },
    {
      label: 'backlog -> working',
      question: makeExplicitQuestion({ id: 'q-bl', state: 'backlog', result: null }),
      expectedState: 'backlog',
      tabs: { all: true, action: false, working: true, done: false },
    },
    {
      label: 'synthesizing -> working',
      question: makeExplicitQuestion({ id: 'q-syn', state: 'synthesizing', result: null }),
      expectedState: 'synthesizing',
      tabs: { all: true, action: false, working: true, done: false },
    },
    {
      label: 'paused -> only all',
      question: makeExplicitQuestion({ id: 'q-pause', state: 'paused', result: null }),
      expectedState: 'paused',
      tabs: { all: true, action: false, working: false, done: false },
    },
    {
      label: 'waiting_dependency -> only all',
      question: makeExplicitQuestion({ id: 'q-wait', state: 'waiting_dependency', result: null }),
      expectedState: 'waiting_dependency',
      tabs: { all: true, action: false, working: false, done: false },
    },
    {
      label: 'unknown legacy state -> only all without leaking raw enum',
      question: makeExplicitQuestion({ id: 'q-leg', state: 'legacy_weird_state', result: null }),
      expectedState: 'legacy_weird_state',
      tabs: { all: true, action: false, working: false, done: false },
    },
  ])('normalized 4-tab membership: $label', ({ question, ctxOverrides, expectedState, tabs }) => {
    const ctx = makeEvidenceContext(ctxOverrides)
    const presented = questionPresentation(ctx, question)
    expect(presented.state).toBe(expectedState)
    for (const tab of ['all', 'action', 'working', 'done'] as const) {
      expect(matchesQuestionTab(presented.state, tab)).toBe(tabs[tab])
    }
  })

  it('QuestionsPane reflects normalized 4-tab counts, filters, and hides raw English state enums', () => {
    const ctx = makeEvidenceContext()
    const qAction = makeExplicitQuestion({ id: 'q-act', title: '动作组问题', state: 'answered' })
    const qWorking = makeExplicitQuestion({ id: 'q-wrk', title: '查证组问题', state: 'synthesizing', result: null })
    const qDone = makeExplicitQuestion({ id: 'q-dn', title: '完成组问题', state: 'completed' })
    const qLegacy = makeExplicitQuestion({ id: 'q-leg', title: '未知旧态问题', state: 'legacy_weird_state', result: null })
    const allQuestions = [qAction, qWorking, qDone, qLegacy]

    const renderTab = (filter: QueueFilterKind) => (
      <QuestionsPane
        questions={allQuestions}
        meetingId="m-synth"
        evidenceContext={ctx}
        selectedQuestionId={null}
        filter={filter}
        isEnded={false}
        isOwner={true}
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onAddQuestion={vi.fn()}
      />
    )

    const { rerender } = render(renderTab('all'))
    expect(screen.getByRole('tab', { name: '全部 4' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '待办 1' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '查证 1' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '完成 1' })).toBeInTheDocument()
    expect(document.getElementById('questions-panel')).not.toHaveTextContent(
      /legacy_weird_state|outcome_unknown|needs_review|waiting_dependency/,
    )

    rerender(renderTab('action'))
    expect(screen.getByText('动作组问题')).toBeInTheDocument()
    expect(screen.queryByText('完成组问题')).toBeNull()
    expect(screen.queryByText('未知旧态问题')).toBeNull()

    rerender(renderTab('done'))
    expect(screen.getByText('完成组问题')).toBeInTheDocument()
    expect(screen.queryByText('动作组问题')).toBeNull()
  })
})

describe('T02.1: exact 14-term canCollapse negation matrix and 1-click expansion', () => {
  it.each([
    'backlog',
    'queued',
    'running',
    'searching',
    'synthesizing',
    'completed',
    'insufficient',
    'failed',
    'needs_query',
  ])('allows collapse for ordinary inferred card in collapsible state %s', (state) => {
    const ctx = makeEvidenceContext()
    const q = makeInferredQuestion({
      id: `q-col-${state}`,
      state,
      result:
        state === 'completed'
          ? { answer: '合成正文', brief: { short_answer: '简答' } }
          : state === 'insufficient'
            ? { answer: '信息不足正文', evidence_status: 'insufficient' }
            : null,
      error: state === 'failed' ? '搜索超时' : undefined,
    })
    const res = questionPresentation(ctx, q)
    expect(res.state).toBe(state)
    expect(res.canCollapse).toBe(true)
  })

  it.each<{
    reason: string
    qOverrides?: Partial<QuestionRecord>
    ctxOverrides?: Partial<EvidenceContext>
  }>([
    { reason: 'unreadable (available=false)', ctxOverrides: { available: false } },
    { reason: 'unreadable (wrong meeting_id)', qOverrides: { meeting_id: 'm-other' } },
    { reason: 'unreadable (missing generation)', qOverrides: { generation: undefined } },
    { reason: 'pending refresh', ctxOverrides: { awaitingRefresh: () => true } },
    {
      reason: 'invalid evidence ref',
      ctxOverrides: { page: { revision_epoch: 2, retracted_ids: ['seg-1'] } },
    },
    { reason: 'basis_stale=true', qOverrides: { basis_stale: true } },
    { reason: 'origin=manual', qOverrides: { origin: 'manual' } },
    { reason: 'origin missing', qOverrides: { origin: undefined } },
    { reason: 'request_kind=explicit', qOverrides: { request_kind: 'explicit' } },
    { reason: 'request_kind missing', qOverrides: { request_kind: undefined } },
    { reason: 'initial_request_kind=explicit', qOverrides: { initial_request_kind: 'explicit' } },
    { reason: 'initial_request_kind missing', qOverrides: { initial_request_kind: undefined } },
    { reason: 'manual_requested=true', qOverrides: { manual_requested: true } },
    { reason: 'manual_requested missing', qOverrides: { manual_requested: undefined } },
    { reason: 'priority=1', qOverrides: { priority: 1 } },
    { reason: 'priority missing', qOverrides: { priority: undefined } },
    { reason: 'state=candidate stays visible', qOverrides: { state: 'candidate', result: null } },
    { reason: 'state=needs_approval stays visible', qOverrides: { state: 'needs_approval', result: null } },
    { reason: 'state=needs_review stays visible', qOverrides: { state: 'needs_review', result: null } },
    { reason: 'state=outcome_unknown stays visible', qOverrides: { state: 'outcome_unknown', result: null } },
    { reason: 'state=superseded stays visible', qOverrides: { state: 'superseded', result: null } },
    { reason: 'state=cancelled stays visible', qOverrides: { state: 'cancelled', result: null } },
    { reason: 'state=paused stays visible', qOverrides: { state: 'paused', result: null } },
    { reason: 'state=waiting_dependency stays visible', qOverrides: { state: 'waiting_dependency', result: null } },
    { reason: 'completed without valid answer normalizes to outcome_unknown', qOverrides: { state: 'completed', result: null } },
    { reason: 'feishu_review_required=true', qOverrides: { feishu_review_required: true } },
    { reason: 'feishu_pending_status=unknown', ctxOverrides: { feishuPendingStatus: 'unknown' } },
    { reason: 'non-owner (feishu_pending_status omitted)', ctxOverrides: { feishuPendingStatus: undefined, feishuPendingByQuestion: undefined } },
    {
      reason: 'hasPendingJob awaiting',
      ctxOverrides: {
        feishuPendingByQuestion: {
          'q-inf-1': [{ job_id: 'job-1', state: 'awaiting', version: 1, generation: 1 }],
        },
      },
    },
    {
      reason: 'hasPendingJob unknown',
      ctxOverrides: {
        feishuPendingByQuestion: {
          'q-inf-1': [{ job_id: 'job-2', state: 'unknown', version: 1, generation: 1 }],
        },
      },
    },
  ])('negating term "$reason" forces canCollapse=false (conservatively expanded)', ({ qOverrides, ctxOverrides }) => {
    const ctx = makeEvidenceContext(ctxOverrides)
    const q = makeInferredQuestion(qOverrides)
    const presented = questionPresentation(ctx, q)
    expect(presented.canCollapse).toBe(false)
  })

  it('QuestionsPane keeps a canCollapse=false card conservatively expanded without a collapsed group', () => {
    const ctx = makeEvidenceContext()
    const q = makeInferredQuestion({ basis_stale: true })
    render(
      <QuestionsPane
        questions={[q]}
        meetingId="m-synth"
        evidenceContext={ctx}
        selectedQuestionId={null}
        filter="all"
        isEnded={false}
        isOwner={true}
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onAddQuestion={vi.fn()}
      />,
    )
    expect(screen.getByText(q.title)).toBeInTheDocument()
    expect(document.getElementById('collapsed-inferred-group')).toBeNull()
  })

  it('collapses 5 ordinary inferred cards with failed/needs_query badges and expands all 5 in 1 click without mutating state', () => {
    const ctx = makeEvidenceContext()
    const inferred5: QuestionRecord[] = [
      makeInferredQuestion({ id: 'q-1', title: '推断卡 1（完成）', state: 'completed' }),
      makeInferredQuestion({ id: 'q-2', title: '推断卡 2（排队）', state: 'queued', result: null }),
      makeInferredQuestion({ id: 'q-3', title: '推断卡 3（失败）', state: 'failed', error: '超时', result: null }),
      makeInferredQuestion({ id: 'q-4', title: '推断卡 4（缺词）', state: 'needs_query', result: null }),
      makeInferredQuestion({ id: 'q-5', title: '推断卡 5（查证中）', state: 'searching', result: null }),
    ]
    const onSelectQuestion = vi.fn()
    render(
      <QuestionsPane
        questions={inferred5}
        meetingId="m-synth"
        evidenceContext={ctx}
        selectedQuestionId={null}
        filter="all"
        isEnded={false}
        isOwner={true}
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={onSelectQuestion}
        onAddQuestion={vi.fn()}
      />,
    )

    // Tab totals always include collapsed items
    expect(screen.getByRole('tab', { name: '全部 5' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '待办 2' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '查证 2' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '完成 1' })).toBeInTheDocument()

    // Collapsed by default with failed & needs_query micro-badges
    const group = document.getElementById('collapsed-inferred-group')!
    expect(group).toHaveAttribute('data-collapsed-count', '5')
    expect(group).toHaveAttribute('data-expanded', 'false')
    expect(group.querySelector('[data-collapsed-badge="failed"]')).toHaveTextContent('失败 1')
    expect(group.querySelector('[data-collapsed-badge="needs_query"]')).toHaveTextContent('待填词 1')
    expect(screen.queryByText('推断卡 1（完成）')).toBeNull()

    // One click expands all 5 without modifying any card state
    fireEvent.click(document.getElementById('toggle-collapsed-inferred')!)
    expect(group).toHaveAttribute('data-expanded', 'true')
    for (const card of inferred5) {
      expect(screen.getByText(card.title)).toBeInTheDocument()
    }
    expect(onSelectQuestion).not.toHaveBeenCalled()
    expect(inferred5.every((c) => c.priority === 0 && c.manual_requested === false)).toBe(true)
  })
})

describe('T02.2: 15 explicit + 27 inferred, prioritize -> 16/26, switch meeting & return, no old answer resurrection', () => {
  it('maintains 15/27 -> 16/26 on prioritize, deduplicates older versions/generations, and resets expansion across meeting switches', () => {
    const ctx = makeEvidenceContext()
    const explicit15 = Array.from({ length: 15 }, (_, idx) =>
      makeExplicitQuestion({
        id: `q-exp-${idx + 1}`,
        title: `明确问题 ${idx + 1}`,
        state: 'completed',
      }),
    )
    const inferred27 = Array.from({ length: 27 }, (_, idx) =>
      makeInferredQuestion({
        id: `q-inf-${idx + 1}`,
        title: `普通推断 ${idx + 1}`,
        state: idx < 10 ? 'backlog' : idx < 20 ? 'queued' : 'completed',
        result: idx < 20 ? null : { answer: `推断结论 ${idx + 1}`, brief: { short_answer: `推断简答 ${idx + 1}` } },
      }),
    )
    // Inject stale duplicate records with lower version/generation that must never win or duplicate
    const staleDuplicates: QuestionRecord[] = [
      makeExplicitQuestion({
        id: 'q-exp-1',
        version: 1,
        generation: 1,
        title: '明确问题 1（过期旧代次）',
        result: { answer: '旧代次幽灵答案', brief: { short_answer: '旧代次幽灵简答' } },
      }),
      makeInferredQuestion({
        id: 'q-inf-25',
        version: 1,
        generation: 1,
        title: '普通推断 25（过期旧代次）',
        result: { answer: '过期推断旧答案', brief: { short_answer: '过期推断旧简答' } },
      }),
    ]
    // Bump actual current records to generation 2
    explicit15[0] = {
      ...explicit15[0],
      generation: 2,
      result: { answer: '当前新答案', brief: { short_answer: '当前新简答' } },
    }
    inferred27[24] = {
      ...inferred27[24],
      generation: 2,
      state: 'queued',
      result: null,
    }

    const mixedWithDupes = [...staleDuplicates, ...explicit15, ...inferred27]
    expect(selectCurrentQuestions(mixedWithDupes)).toHaveLength(42)

    const initialView = buildQuestionQueueView(ctx, mixedWithDupes, 'all')
    expect(initialView.counts.all).toBe(42)
    expect(initialView.visible).toHaveLength(15)
    expect(initialView.collapsed).toHaveLength(27)
    // Re-researched q-inf-25 (gen 2, queued) must NOT resurrect gen 1 answer
    const qInf25 = initialView.allRows.find((r) => r.q.id === 'q-inf-25')!
    expect(qInf25.state).toBe('queued')
    expect(qInf25.answer).toBeNull()
    expect(qInf25.shortAnswer).toBeUndefined()

    const { rerender } = render(
      <QuestionsPane
        questions={mixedWithDupes}
        meetingId="m-synth"
        evidenceContext={ctx}
        selectedQuestionId={null}
        filter="all"
        isEnded={false}
        isOwner={true}
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onAddQuestion={vi.fn()}
      />,
    )
    expect(screen.getByRole('tab', { name: '全部 42' })).toBeInTheDocument()
    expect(document.getElementById('collapsed-inferred-group')).toHaveAttribute('data-collapsed-count', '27')
    expect(screen.queryByText(/旧代次幽灵|过期推断旧简答/)).toBeNull()

    // Expand all 27, then switch meeting -> switch back: must reset to collapsed
    fireEvent.click(document.getElementById('toggle-collapsed-inferred')!)
    expect(document.getElementById('collapsed-inferred-group')).toHaveAttribute('data-expanded', 'true')
    expect(screen.getByText('普通推断 1')).toBeInTheDocument()

    const otherCtx = makeEvidenceContext({ meetingId: 'm-other', segments: [] })
    rerender(
      <QuestionsPane
        questions={[]}
        meetingId="m-other"
        evidenceContext={otherCtx}
        selectedQuestionId={null}
        filter="all"
        isEnded={false}
        isOwner={true}
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onAddQuestion={vi.fn()}
      />,
    )
    rerender(
      <QuestionsPane
        questions={mixedWithDupes}
        meetingId="m-synth"
        evidenceContext={ctx}
        selectedQuestionId={null}
        filter="all"
        isEnded={false}
        isOwner={true}
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onAddQuestion={vi.fn()}
      />,
    )
    expect(document.getElementById('collapsed-inferred-group')).toHaveAttribute('data-expanded', 'false')

    // Prioritize 1 backlog inferred card -> 16 visible / 26 collapsed, total still 42
    const prioritized = mixedWithDupes.map((q) =>
      q.id === 'q-inf-1' ? { ...q, priority: 1 } : q,
    )
    const afterPrioritize = buildQuestionQueueView(ctx, prioritized, 'all')
    expect(afterPrioritize.counts.all).toBe(42)
    expect(afterPrioritize.visible).toHaveLength(16)
    expect(afterPrioritize.collapsed).toHaveLength(26)

    rerender(
      <QuestionsPane
        questions={prioritized}
        meetingId="m-synth"
        evidenceContext={ctx}
        selectedQuestionId={null}
        filter="all"
        isEnded={false}
        isOwner={true}
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onAddQuestion={vi.fn()}
      />,
    )
    expect(screen.getByText('普通推断 1')).toBeInTheDocument()
    expect(document.getElementById('collapsed-inferred-group')).toHaveAttribute('data-collapsed-count', '26')
  })

  it('enables prioritize in DossierPane for unstarted valid backlog/needs_query cards and disables for terminal/stale cards', () => {
    const ctx = makeEvidenceContext()
    const backlogCard = makeInferredQuestion({ id: 'q-bl-1', state: 'backlog', result: null })
    const { rerender } = render(
      <DossierPane
        question={backlogCard}
        document={null}
        detailTab="answer"
        showBackButton={false}
        effectiveTheme="light"
        serverOffsetMs={0}
        nowMs={1765000000000}
        onBack={vi.fn()}
        onDetailTabChange={vi.fn()}
        evidenceContext={ctx}
        isOwner={true}
        onQuestionAction={vi.fn().mockResolvedValue(undefined)}
        onEditQuestion={vi.fn()}
        onSetPublicQuery={vi.fn()}
        onMemoryEntryAction={vi.fn().mockResolvedValue(undefined)}
      />,
    )
    fireEvent.click(screen.getByText('修改与操作'))
    expect(screen.getByText('优先处理')).toBeInTheDocument()

    // Terminal completed card must NOT offer prioritize
    rerender(
      <DossierPane
        question={makeInferredQuestion({ id: 'q-term-1', state: 'completed' })}
        document={null}
        detailTab="answer"
        showBackButton={false}
        effectiveTheme="light"
        serverOffsetMs={0}
        nowMs={1765000000000}
        onBack={vi.fn()}
        onDetailTabChange={vi.fn()}
        evidenceContext={ctx}
        isOwner={true}
        onQuestionAction={vi.fn().mockResolvedValue(undefined)}
        onEditQuestion={vi.fn()}
        onSetPublicQuery={vi.fn()}
        onMemoryEntryAction={vi.fn().mockResolvedValue(undefined)}
      />,
    )
    fireEvent.click(screen.getByText('修改与操作'))
    expect(screen.queryByText('优先处理')).toBeNull()

    // Stale backlog card must NOT offer prioritize
    rerender(
      <DossierPane
        question={{ ...backlogCard, basis_stale: true }}
        document={null}
        detailTab="answer"
        showBackButton={false}
        effectiveTheme="light"
        serverOffsetMs={0}
        nowMs={1765000000000}
        onBack={vi.fn()}
        onDetailTabChange={vi.fn()}
        evidenceContext={ctx}
        isOwner={true}
        onQuestionAction={vi.fn().mockResolvedValue(undefined)}
        onEditQuestion={vi.fn()}
        onSetPublicQuery={vi.fn()}
        onMemoryEntryAction={vi.fn().mockResolvedValue(undefined)}
      />,
    )
    fireEvent.click(screen.getByText('修改与操作'))
    expect(screen.queryByText('优先处理')).toBeNull()
  })
})

describe('F09: TranscriptPane, MeetingSearchPane, deep-link anchor_ref, offline, pause, and empty capture status', () => {
  it('shares collapse logic across TranscriptPane & QuestionsPane, temporarily expands on search/selection, and locates anchor_ref', () => {
    const manualQ = makeExplicitQuestion({
      id: 'q-man',
      origin: 'manual',
      manual_requested: true,
      title: '手动确认试点日期',
      anchor_ref: { segment_id: 'seg-1', revision: 1 },
      source_refs: [{ segment_id: 'seg-1', revision: 1 }],
    })
    const inferredQ = makeInferredQuestion({
      id: 'q-inf-anchor',
      title: '自动推断接口标准',
      anchor_ref: { segment_id: 'seg-2', revision: 1 },
      source_refs: [{ segment_id: 'seg-2', revision: 1 }],
    })
    const snapshot: MeetingSnapshot = {
      meeting: {
        id: 'm-synth',
        title: '合成综合评审',
        state: 'active',
        research_paused: false,
        permissions: { model: true, search: true, auto_search: true },
      },
      segments: SYNTH_SEGMENTS,
      transcript_page: { revision_epoch: 1 },
      questions: [manualQ, inferredQ],
      documents: [],
      feishu_pending_status: 'ok',
      feishu_pending_by_question: {},
    }
    const onSelectQuestion = vi.fn()
    const onFocusSegmentOnly = vi.fn()
    const onQueueFilterChange = vi.fn()
    const onCloseFullSearch = vi.fn()

    const { rerender } = render(
      <MeetingView
        {...buildMeetingViewProps(snapshot, null, {
          onSelectQuestion,
          onFocusSegmentOnly,
          onQueueFilterChange,
          onCloseFullSearch,
        })}
      />,
    )

    // Manual card visible in both TranscriptPane and QuestionsPane; inferred card collapsed in both
    expect(screen.getAllByText('手动确认试点日期')).toHaveLength(2)
    expect(screen.queryByText('自动推断接口标准')).toBeNull()
    expect(document.querySelector('[data-segment-collapsed-group="seg-2"]')).not.toBeNull()

    // Full search hits the collapsed inferred question -> selecting it closes search, reveals tab, and locates anchor_ref seg-2
    const searchResult: MeetingSearchResult = {
      segments: [],
      questions: [{ id: 'q-inf-anchor', version: 1, title: '自动推断接口标准', state: 'completed' }],
      more_segments: false,
      more_questions: false,
      segment_total: 0,
      question_total: 1,
      segment_offset: 0,
      question_offset: 0,
    }
    rerender(
      <MeetingView
        {...buildMeetingViewProps(snapshot, null, {
          fullSearchOpen: true,
          searchQuery: '接口标准',
          queueFilter: 'working',
          searchResult,
          onSelectQuestion,
          onFocusSegmentOnly,
          onQueueFilterChange,
          onCloseFullSearch,
        })}
      />,
    )
    // Typing searchQuery temporarily expands collapsed group in QuestionsPane
    expect(document.getElementById('collapsed-inferred-group')).toBeNull() // queueFilter=working has 0 completed cards
    fireEvent.click(screen.getByText('打开案卷 →'))
    expect(onQueueFilterChange).toHaveBeenCalledWith('all')
    expect(onFocusSegmentOnly).toHaveBeenCalledWith('seg-2')
    expect(onCloseFullSearch).toHaveBeenCalled()
    expect(onSelectQuestion).toHaveBeenCalledWith('q-inf-anchor')

    // Once selectedQuestionId=q-inf-anchor on filter=all, both QuestionsPane and TranscriptPane temporarily expand it
    rerender(
      <MeetingView
        {...buildMeetingViewProps(snapshot, null, {
          selectedQuestionId: 'q-inf-anchor',
          queueFilter: 'all',
          focusedSegmentId: 'seg-2',
          focusRequestSeq: 1,
        })}
      />,
    )
    expect(document.getElementById('collapsed-inferred-group')).toHaveAttribute('data-expanded', 'true')
    expect(screen.getAllByText('自动推断接口标准')).toHaveLength(3)
    expect(document.querySelector('[data-segment-id="seg-2"]')?.className).toContain('ring-1')

    // Offline (snapshotFailed=true) conservatively expands all cards and suppresses unverified answers
    rerender(
      <MeetingView
        {...buildMeetingViewProps(snapshot, null, {
          snapshotFailed: true,
          selectedQuestionId: null,
        })}
      />,
    )
    expect(document.getElementById('collapsed-inferred-group')).toBeNull()
    expect(screen.getAllByText('自动推断接口标准').length).toBeGreaterThanOrEqual(2)
    expect(screen.queryByText('合成简答')).toBeNull()
  })

  it('displays truthful empty-queue status across all capture states when zero questions exist', () => {
    const cases: Array<{ props: Partial<React.ComponentProps<typeof QuestionsPane>>; expectedText: string }> = [
      { props: { isListening: true }, expectedText: '正在实时收听' },
      { props: { researchPaused: true }, expectedText: '自动查证已暂停' },
      { props: { snapshotFailed: true }, expectedText: '同步失败' },
      { props: { isAudioFile: true, isImporting: true }, expectedText: '正在转写音频' },
      { props: { isEnded: true }, expectedText: '会议已结束' },
      { props: {}, expectedText: '当前未在收听' },
    ]
    const ctx = makeEvidenceContext({ meetingId: 'm-empty', segments: [] })
    const makePane = (props: Partial<React.ComponentProps<typeof QuestionsPane>>) => (
      <QuestionsPane
        questions={[]}
        meetingId="m-empty"
        evidenceContext={ctx}
        selectedQuestionId={null}
        filter="all"
        isEnded={false}
        isOwner={true}
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onAddQuestion={vi.fn()}
        {...props}
      />
    )
    const { rerender } = render(makePane(cases[0].props))
    expect(screen.getByText(new RegExp(cases[0].expectedText))).toBeInTheDocument()
    for (const c of cases.slice(1)) {
      rerender(makePane(c.props))
      expect(screen.getByText(new RegExp(c.expectedText))).toBeInTheDocument()
    }
  })

  it('projectMeetingSearch deduplicates to winning (version, generation) and keeps capabilities default-off', () => {
    const ctx = makeEvidenceContext()
    const oldCard = makeInferredQuestion({
      id: 'q-dup',
      version: 1,
      generation: 1,
      title: '合成旧题',
      state: 'completed',
    })
    const newCard = makeInferredQuestion({
      id: 'q-dup',
      version: 1,
      generation: 2,
      title: '合成新题',
      state: 'failed',
      result: null,
      error: '超时',
    })
    const rawPage: MeetingSearchResult = {
      segments: [],
      questions: [{ id: 'q-dup', version: 1, title: '合成', state: 'completed' }],
      more_segments: false,
      more_questions: false,
      segment_total: 0,
      question_total: 1,
      segment_offset: 0,
      question_offset: 0,
    }
    const projected = projectMeetingSearch(ctx, rawPage, '合成', [newCard, oldCard])
    expect(projected.questions).toHaveLength(1)
    expect(projected.questions[0].title).toBe('合成新题')
    expect(projected.questions[0].state).toBe('failed')

    expect(hasTopicCapability(undefined, 'topics_enabled')).toBe(false)
    expect(hasTopicCapability({}, 'topic_ask_enabled')).toBe(false)
    expect(hasTopicCapability({ topics_enabled: false, topic_ask_enabled: false }, 'topics_enabled')).toBe(false)
    expect(hasTopicCapability({ topics_enabled: true }, 'topics_enabled')).toBe(true)
  })
})

describe('T02.5: Feishu pending projection (owner ok/unknown/pending vs non-owner) & home feishu_needs_confirmation', () => {
  it.each<{
    label: string
    isOwner: boolean
    status: FeishuPendingStatus | undefined
    byQuestion: Record<string, FeishuPendingJob[]> | undefined
    expectCollapsed: boolean
    expectUnknownNotice: boolean
    expectPendingBadge: string | null
  }>([
    {
      label: 'owner ok + empty jobs -> collapses cleanly with no notice',
      isOwner: true,
      status: 'ok',
      byQuestion: {},
      expectCollapsed: true,
      expectUnknownNotice: false,
      expectPendingBadge: null,
    },
    {
      label: 'owner ok + awaiting job -> stays visible with 飞书待确认 badge',
      isOwner: true,
      status: 'ok',
      byQuestion: { 'q-inf-1': [{ job_id: 'j1', state: 'awaiting', version: 1, generation: 1 }] },
      expectCollapsed: false,
      expectUnknownNotice: false,
      expectPendingBadge: '飞书待确认',
    },
    {
      label: 'owner ok + unknown job -> stays visible with 飞书待核对 badge',
      isOwner: true,
      status: 'ok',
      byQuestion: { 'q-inf-1': [{ job_id: 'j2', state: 'unknown', version: 1, generation: 1 }] },
      expectCollapsed: false,
      expectUnknownNotice: false,
      expectPendingBadge: '飞书待核对',
    },
    {
      label: 'owner status=unknown -> conservatively expanded + unknown review notice',
      isOwner: true,
      status: 'unknown',
      byQuestion: {},
      expectCollapsed: false,
      expectUnknownNotice: true,
      expectPendingBadge: null,
    },
    {
      label: 'non-owner (fields omitted) -> conservatively expanded + ZERO Feishu hints',
      isOwner: false,
      status: undefined,
      byQuestion: undefined,
      expectCollapsed: false,
      expectUnknownNotice: false,
      expectPendingBadge: null,
    },
  ])('$label', ({ isOwner, status, byQuestion, expectCollapsed, expectUnknownNotice, expectPendingBadge }) => {
    const ctx = makeEvidenceContext({
      feishuPendingStatus: status,
      feishuPendingByQuestion: byQuestion,
    })
    const card = makeInferredQuestion({ id: 'q-inf-1', title: '合成公开核验题' })
    const onOpenFeishuSettings = vi.fn()

    render(
      <QuestionsPane
        questions={[card]}
        meetingId="m-synth"
        evidenceContext={ctx}
        selectedQuestionId={null}
        filter="all"
        isEnded={false}
        isOwner={isOwner}
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onAddQuestion={vi.fn()}
        onOpenFeishuSettings={onOpenFeishuSettings}
      />,
    )

    expect(Boolean(document.getElementById('collapsed-inferred-group'))).toBe(expectCollapsed)
    expect(Boolean(document.getElementById('feishu-pending-unknown-notice'))).toBe(expectUnknownNotice)
    if (expectPendingBadge) {
      expect(screen.getByText(expectPendingBadge)).toBeInTheDocument()
    } else {
      expect(screen.queryByText(/飞书待确认|飞书待核对/)).toBeNull()
    }
    if (!isOwner) {
      expect(document.getElementById('questions-panel')).not.toHaveTextContent(/飞书/)
    }

    // Also verify DossierPane shares owner-only Feishu boundary
    cleanup()
    render(
      <DossierPane
        question={card}
        document={null}
        detailTab="answer"
        showBackButton={false}
        effectiveTheme="light"
        serverOffsetMs={0}
        nowMs={1765000000000}
        onBack={vi.fn()}
        onDetailTabChange={vi.fn()}
        evidenceContext={ctx}
        isOwner={isOwner}
        onOpenFeishuSettings={onOpenFeishuSettings}
        onQuestionAction={vi.fn().mockResolvedValue(undefined)}
        onEditQuestion={vi.fn()}
        onSetPublicQuery={vi.fn()}
        onMemoryEntryAction={vi.fn().mockResolvedValue(undefined)}
      />,
    )
    if (!isOwner) {
      expect(document.getElementById('results-panel')).not.toHaveTextContent(/飞书/)
    } else if (expectUnknownNotice) {
      expect(document.getElementById('results-panel')).toHaveTextContent(/飞书待确认状态暂时无法读取/)
    } else if (expectPendingBadge) {
      expect(document.getElementById('results-panel')).toHaveTextContent(/前往飞书设置/)
    }
  })

  it('pure feishuConfirmationNotice distinguishes none, self_needs_confirmation, system_cannot_send, and non-owner', () => {
    expect(
      feishuConfirmationNotice(true, {
        status: 'none',
        self_needs_confirmation: false,
        system_cannot_send: false,
      }),
    ).toBeNull()
    const selfNotice = feishuConfirmationNotice(true, {
      status: 'self_needs_confirmation',
      self_needs_confirmation: true,
      system_cannot_send: false,
    })
    expect(selfNotice?.kind).toBe('self_needs_confirmation')
    expect(selfNotice?.title).toMatch(/飞书同步待本人确认/)
    expect(selfNotice?.actionLabel).toMatch(/飞书设置/)

    const blockedNotice = feishuConfirmationNotice(true, {
      status: 'system_cannot_send',
      self_needs_confirmation: false,
      system_cannot_send: true,
    })
    expect(blockedNotice?.kind).toBe('system_cannot_send')
    expect(blockedNotice?.title).toMatch(/飞书自动同步不可发送/)
    expect(blockedNotice?.actionLabel).toMatch(/飞书设置/)

    expect(
      feishuConfirmationNotice(false, {
        status: 'system_cannot_send',
        self_needs_confirmation: false,
        system_cannot_send: true,
      }),
    ).toBeNull()
  })

  it.each<{
    label: string
    role: 'owner' | 'member'
    confirmation?: FeishuNeedsConfirmation
    expectedKind: 'self_needs_confirmation' | 'system_cannot_send' | null
    expectedCopy?: RegExp
  }>([
    {
      label: 'owner self_needs_confirmation distinguishes active other-owner sync',
      role: 'owner',
      confirmation: {
        status: 'self_needs_confirmation',
        self_needs_confirmation: true,
        system_cannot_send: false,
      },
      expectedKind: 'self_needs_confirmation',
      expectedCopy: /飞书同步待本人确认/,
    },
    {
      label: 'non-owner never sees confirmation banner',
      role: 'member',
      confirmation: undefined,
      expectedKind: null,
    },
  ])('App renders home.feishu_needs_confirmation correctly ($label) and deep-links collapsed question to anchor_ref', async ({
    role,
    confirmation,
    expectedKind,
    expectedCopy,
  }) => {
    window.sessionStorage.setItem('wb_access', 'synthetic-token')
    window.localStorage.setItem('wb_layout_preference', 'b')
    window.history.replaceState(null, '', '#meeting/m-synth?question=q-inf-deep')

    const homePayload: HomeResponse = {
      member: { id: role === 'owner' ? 'u-owner' : 'u-member', name: '合成成员', role },
      meetings: [{ id: 'm-synth', title: '合成深链会议', state: 'active' }],
      materials: [],
      capabilities: role === 'owner' ? { topics_enabled: false, topic_ask_enabled: false } : {},
      ...(confirmation ? { feishu_needs_confirmation: confirmation } : {}),
    }
    const deepQuestion = makeInferredQuestion({
      id: 'q-inf-deep',
      title: '深链定位系统推断题',
      anchor_ref: { segment_id: 'seg-2', revision: 1 },
      source_refs: [{ segment_id: 'seg-2', revision: 1 }],
    })
    const snapPayload: MeetingSnapshot = {
      meeting: {
        id: 'm-synth',
        title: '合成深链会议',
        state: 'active',
        research_paused: false,
        permissions: { model: true, search: true, auto_search: true },
      },
      segments: SYNTH_SEGMENTS,
      transcript_page: { revision_epoch: 1 },
      questions: [deepQuestion],
      documents: [],
      capabilities: homePayload.capabilities,
      ...(role === 'owner'
        ? { feishu_pending_status: 'ok' as const, feishu_pending_by_question: {} }
        : {}),
    }

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/live/v2/home')) return Response.json(homePayload)
        if (url.endsWith('/live/v2/settings')) return Response.json({ revision: 1 })
        if (url.endsWith('/live/v2/meetings/m-synth/snapshot')) return Response.json(snapPayload)
        return Response.json({})
      }),
    )

    render(<App />)

    // Deep-linked collapsed inferred card is visible in QuestionsPane (temporarily expanded for owner; conservatively expanded for member)
    expect((await screen.findAllByText('深链定位系统推断题')).length).toBeGreaterThanOrEqual(1)
    if (role === 'owner') {
      expect(document.getElementById('collapsed-inferred-group')).toHaveAttribute('data-expanded', 'true')
    }

    const banner = document.getElementById('feishu-confirmation-banner')
    if (!expectedKind) {
      expect(banner).toBeNull()
    } else {
      expect(banner).not.toBeNull()
      expect(banner).toHaveAttribute('data-feishu-confirmation', expectedKind)
      expect(banner).toHaveTextContent(expectedCopy!)
      // Only offers navigation to Feishu settings, NEVER direct resend/retry action
      const buttons = banner!.querySelectorAll('button')
      expect(buttons).toHaveLength(1)
      expect(buttons[0].textContent).toMatch(/飞书设置/)
    }
    await waitFor(() => {
      // Deep-link navigated into meeting AND focused anchor_ref seg-2 in TranscriptPane
      expect(document.getElementById('meeting-view')).not.toBeNull()
      expect(document.querySelector('[data-segment-id="seg-2"]')?.className).toContain('ring-1')
    })
  })
})

describe('P2 regression: manual collapse of auto-expanded inferred groups in TranscriptPane and QuestionsPane', () => {
  const seg2Meeting = {
    id: 'm-synth',
    title: '合成转写收起测试',
    state: 'active' as const,
  }
  const qInfA = makeInferredQuestion({
    id: 'q-seg2-a',
    title: '推断甲：接口版本核验',
    anchor_ref: { segment_id: 'seg-2', revision: 1 },
    source_refs: [{ segment_id: 'seg-2', revision: 1 }],
  })
  const qInfB = makeInferredQuestion({
    id: 'q-seg2-b',
    title: '推断乙：安全基线核验',
    anchor_ref: { segment_id: 'seg-2', revision: 1 },
    source_refs: [{ segment_id: 'seg-2', revision: 1 }],
  })

  function renderTranscript(overrides: Partial<React.ComponentProps<typeof TranscriptPane>> = {}) {
    return (
      <TranscriptPane
        meeting={seg2Meeting}
        effectiveTheme="light"
        segments={SYNTH_SEGMENTS}
        questions={[qInfA, qInfB]}
        evidenceContext={makeEvidenceContext()}
        hasMoreOlder={false}
        showingOlderPage={false}
        loadingOlder={false}
        followLatest={true}
        focusedSegmentId={null}
        selectedQuestionId={null}
        isOwner={true}
        searchQuery=""
        isListening={false}
        onFollowLatestChange={vi.fn()}
        onLoadOlder={vi.fn()}
        onReturnToLatest={vi.fn()}
        onInspectSegment={vi.fn()}
        onSelectQuestion={vi.fn()}
        onAddUtterance={vi.fn().mockResolvedValue(undefined)}
        onOpenQuestionFromComposer={vi.fn()}
        {...overrides}
      />
    )
  }

  it('allows collapsing selection/search auto-expanded TranscriptPane group, re-expanding, re-triggering on new selection or search, and resetting across meeting switches', () => {
    const { rerender } = render(renderTranscript({ selectedQuestionId: 'q-seg2-a' }))

    const getGroup = () => document.querySelector<HTMLElement>('[data-segment-collapsed-group="seg-2"]')!
    const getToggle = () => getGroup().querySelector<HTMLButtonElement>('button[aria-expanded]')!

    // 1. Auto-expanded by selectedQuestionId='q-seg2-a'
    expect(getGroup()).toHaveAttribute('data-expanded', 'true')
    expect(getToggle()).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText('推断甲：接口版本核验')).toBeInTheDocument()

    // 2. Clicking collapse actually hides the cards despite selectedQuestionId still pointing to q-seg2-a
    fireEvent.click(getToggle())
    expect(getGroup()).toHaveAttribute('data-expanded', 'false')
    expect(getToggle()).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByText('推断甲：接口版本核验')).toBeNull()

    // 3. Clicking expand re-opens the group
    fireEvent.click(getToggle())
    expect(getGroup()).toHaveAttribute('data-expanded', 'true')
    expect(screen.getByText('推断甲：接口版本核验')).toBeInTheDocument()

    // Collapse again before testing new auto-expand triggers
    fireEvent.click(getToggle())
    expect(getGroup()).toHaveAttribute('data-expanded', 'false')

    // 4. Switching selection to another inferred question auto-expands again
    rerender(renderTranscript({ selectedQuestionId: 'q-seg2-b' }))
    expect(getGroup()).toHaveAttribute('data-expanded', 'true')
    expect(screen.getByText('推断乙：安全基线核验')).toBeInTheDocument()

    // Collapse q-seg2-b, then trigger a NEW search hit while q-seg2-b stays selected
    fireEvent.click(getToggle())
    expect(getGroup()).toHaveAttribute('data-expanded', 'false')

    rerender(renderTranscript({ selectedQuestionId: 'q-seg2-b', searchQuery: '接口版本' }))
    expect(getGroup()).toHaveAttribute('data-expanded', 'true')
    expect(screen.getByText('推断甲：接口版本核验')).toBeInTheDocument()

    // Collapse while both selection and search are active -> clearing search keeps it collapsed
    fireEvent.click(getToggle())
    expect(getGroup()).toHaveAttribute('data-expanded', 'false')
    rerender(renderTranscript({ selectedQuestionId: 'q-seg2-b', searchQuery: '' }))
    expect(getGroup()).toHaveAttribute('data-expanded', 'false')

    // Searching again after clearing re-expands
    rerender(renderTranscript({ selectedQuestionId: 'q-seg2-b', searchQuery: '安全基线' }))
    expect(getGroup()).toHaveAttribute('data-expanded', 'true')

    // 5. Deselecting & re-selecting the same question re-expands cleanly
    fireEvent.click(getToggle())
    expect(getGroup()).toHaveAttribute('data-expanded', 'false')
    rerender(renderTranscript({ selectedQuestionId: null, searchQuery: '' }))
    expect(getGroup()).toHaveAttribute('data-expanded', 'false')
    rerender(renderTranscript({ selectedQuestionId: 'q-seg2-b', searchQuery: '' }))
    expect(getGroup()).toHaveAttribute('data-expanded', 'true')

    // 6. Switching to another meeting and returning resets both manual and dismissed state
    fireEvent.click(getToggle())
    expect(getGroup()).toHaveAttribute('data-expanded', 'false')
    rerender(
      renderTranscript({
        meeting: { id: 'm-other', title: '另一场合成会', state: 'active' },
        segments: [],
        questions: [],
        evidenceContext: makeEvidenceContext({ meetingId: 'm-other', segments: [] }),
        selectedQuestionId: null,
      }),
    )
    rerender(renderTranscript({ selectedQuestionId: 'q-seg2-b', searchQuery: '' }))
    expect(getGroup()).toHaveAttribute('data-expanded', 'true')
  })

  it('keeps QuestionsPane auto-expand dismissal symmetric with TranscriptPane across search + selection transitions', () => {
    const ctx = makeEvidenceContext()
    const renderPane = (selectedQuestionId: string | null, searchQuery = '') => (
      <QuestionsPane
        questions={[qInfA, qInfB]}
        meetingId="m-synth"
        evidenceContext={ctx}
        selectedQuestionId={selectedQuestionId}
        searchQuery={searchQuery}
        filter="all"
        isEnded={false}
        isOwner={true}
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onAddQuestion={vi.fn()}
      />
    )
    const { rerender } = render(renderPane('q-seg2-a', ''))
    expect(document.getElementById('collapsed-inferred-group')).toHaveAttribute('data-expanded', 'true')

    // Dismiss selection-triggered auto-expand
    fireEvent.click(document.getElementById('toggle-collapsed-inferred')!)
    expect(document.getElementById('collapsed-inferred-group')).toHaveAttribute('data-expanded', 'false')

    // New search hit MUST auto-expand even while dismissed selection q-seg2-a remains selected
    rerender(renderPane('q-seg2-a', '安全基线'))
    expect(document.getElementById('collapsed-inferred-group')).toHaveAttribute('data-expanded', 'true')

    // Dismiss while both active, then clear search -> stays collapsed
    fireEvent.click(document.getElementById('toggle-collapsed-inferred')!)
    expect(document.getElementById('collapsed-inferred-group')).toHaveAttribute('data-expanded', 'false')
    rerender(renderPane('q-seg2-a', ''))
    expect(document.getElementById('collapsed-inferred-group')).toHaveAttribute('data-expanded', 'false')

    // Deselect then re-select q-seg2-a -> auto-expands again
    rerender(renderPane(null, ''))
    rerender(renderPane('q-seg2-a', ''))
    expect(document.getElementById('collapsed-inferred-group')).toHaveAttribute('data-expanded', 'true')
  })
})

describe('P1-2 regression: one-shot questionLocateSeq never overrides later tab switches or older-page scroll', () => {
  it('does not yank queueFilter back to 全部 when background polling updates the jumped question state', async () => {
    vi.useFakeTimers()
    try {
      window.sessionStorage.setItem('wb_access', 'synthetic-token')
      window.localStorage.setItem('wb_layout_preference', 'b')
      window.history.replaceState(null, '', '#meeting/m-synth?question=q-poll')

      let snapCalls = 0
      const homePayload: HomeResponse = {
        member: { id: 'u-owner', name: '合成主持人', role: 'owner' },
        meetings: [{ id: 'm-synth', title: '合成轮询不抢页签', state: 'active' }],
        materials: [],
        capabilities: { topics_enabled: false, topic_ask_enabled: false },
      }
      const baseQuestion = makeExplicitQuestion({
        id: 'q-poll',
        title: '合成状态流转问题',
        state: 'queued',
        result: null,
        anchor_ref: { segment_id: 'seg-1', revision: 1 },
        source_refs: [{ segment_id: 'seg-1', revision: 1 }],
      })
      const makeSnap = (q: QuestionRecord): MeetingSnapshot => ({
        meeting: {
          id: 'm-synth',
          title: '合成轮询不抢页签',
          state: 'active',
          research_paused: false,
          permissions: { model: true, search: true, auto_search: true },
        },
        segments: SYNTH_SEGMENTS,
        transcript_page: { revision_epoch: 1 },
        questions: [q],
        documents: [],
        capabilities: homePayload.capabilities,
        feishu_pending_status: 'ok',
        feishu_pending_by_question: {},
      })

      let pollCompleted = false
      vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL) => {
          const url = String(input)
          if (url.endsWith('/live/v2/home')) return Response.json(homePayload)
          if (url.endsWith('/live/v2/settings')) return Response.json({ revision: 1 })
          if (url.endsWith('/live/v2/meetings/m-synth/snapshot')) {
            snapCalls += 1
            if (pollCompleted) {
              return Response.json(
                makeSnap({
                  ...baseQuestion,
                  generation: 2,
                  state: 'completed',
                  result: { answer: '合成完成结论', brief: { short_answer: '已完成简答' } },
                }),
              )
            }
            return Response.json(makeSnap(baseQuestion))
          }
          return Response.json({})
        }),
      )

      render(<App />)

      // Flush initial deep-link snapshot & locate consumption
      await act(async () => { await vi.advanceTimersByTimeAsync(0) })
      expect(screen.getAllByText('合成状态流转问题').length).toBeGreaterThanOrEqual(1)
      expect(document.querySelector('[data-segment-id="seg-1"]')?.className).toContain('ring-1')

      // User manually switches filter tab to 待办
      const actionTab = screen.getByRole('tab', { name: '待办 0' })
      fireEvent.click(actionTab)
      expect(actionTab).toHaveAttribute('aria-selected', 'true')

      // Subsequent 320ms hot-pipeline poll transitions q-poll from queued -> completed
      pollCompleted = true
      await act(async () => { await vi.advanceTimersByTimeAsync(350) })
      expect(screen.getByRole('tab', { name: '完成 1' })).toBeInTheDocument()
      expect(snapCalls).toBeGreaterThanOrEqual(2)

      // User's manual 待办 tab MUST remain selected (never yanked back to 全部!)
      expect(screen.getByRole('tab', { name: '待办 0' })).toHaveAttribute('aria-selected', 'true')
      expect(screen.getByRole('tab', { name: '全部 1' })).toHaveAttribute('aria-selected', 'false')
    } finally {
      vi.useRealTimers()
    }
  })

  it('consumes questionLocateSeq immediately when anchor_ref is off-page so manually loading older segments later never hijacks focus or scroll', async () => {
    window.sessionStorage.setItem('wb_access', 'synthetic-token')
    window.localStorage.setItem('wb_layout_preference', 'b')
    window.history.replaceState(null, '', '#meeting/m-synth?question=q-old-anchor')

    const scrollSpy = vi.fn()
    HTMLElement.prototype.scrollIntoView = scrollSpy

    const latestSeg: TranscriptSegment = {
      meeting_id: 'm-synth',
      type: 'transcript.final',
      segment_id: 'seg-latest',
      revision: 1,
      event_seq: 20,
      source: 'system',
      text: '最新一条会议讨论。',
    }
    const olderSeg: TranscriptSegment = {
      meeting_id: 'm-synth',
      type: 'transcript.final',
      segment_id: 'seg-old-1',
      revision: 1,
      event_seq: 5,
      source: 'system',
      text: '更早分页中的原话片段。',
    }
    const homePayload: HomeResponse = {
      member: { id: 'u-owner', name: '合成主持人', role: 'owner' },
      meetings: [{ id: 'm-synth', title: '合成旧分页不劫持', state: 'ended' }],
      materials: [],
      capabilities: { topics_enabled: false, topic_ask_enabled: false },
    }
    const offPageQuestion = makeInferredQuestion({
      id: 'q-old-anchor',
      title: '指向更早分页的系统推断题',
      anchor_ref: { segment_id: 'seg-old-1', revision: 1 },
      source_refs: [{ segment_id: 'seg-old-1', revision: 1 }],
    })
    const snapPayload: MeetingSnapshot = {
      meeting: {
        id: 'm-synth',
        title: '合成旧分页不劫持',
        state: 'ended',
        research_paused: false,
        permissions: { model: true, search: true, auto_search: true },
      },
      segments: [latestSeg],
      transcript_page: { revision_epoch: 1, has_more: true, next_before: 10 },
      questions: [offPageQuestion],
      documents: [],
      capabilities: homePayload.capabilities,
      feishu_pending_status: 'ok',
      feishu_pending_by_question: {},
    }

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/live/v2/home')) return Response.json(homePayload)
        if (url.endsWith('/live/v2/settings')) return Response.json({ revision: 1 })
        if (url.endsWith('/live/v2/meetings/m-synth/snapshot')) return Response.json(snapPayload)
        if (url.includes('/live/v2/meetings/m-synth/segments?before=10')) {
          return Response.json({ segments: [olderSeg], has_more: false, next_before: null })
        }
        return Response.json({})
      }),
    )

    render(<App />)

    expect((await screen.findAllByText('指向更早分页的系统推断题')).length).toBeGreaterThanOrEqual(1)
    expect(document.getElementById('collapsed-inferred-group')).toHaveAttribute('data-expanded', 'true')
    scrollSpy.mockClear()

    // User manually loads older transcript segments later
    fireEvent.click(screen.getByRole('button', { name: '查看更早发言' }))
    expect(await screen.findByText('更早分页中的原话片段。')).toBeInTheDocument()

    // Old locate request was already consumed -> must NOT focus seg-old-1 or hijack scrollIntoView
    const oldEl = document.querySelector<HTMLElement>('[data-segment-id="seg-old-1"]')!
    expect(oldEl.className).not.toContain('ring-1')
    expect(scrollSpy).not.toHaveBeenCalled()
  })
})

describe('P2-2 regression: FeishuSettingsTab distinguishes confirmation states and refreshes home on save', () => {
  it.each<{
    label: string
    settings: FeishuSettingsPayload['settings']
    expectedStatus: 'self_needs_confirmation' | 'system_cannot_send'
    expectedBadge: string
    expectedCopy: RegExp
  }>([
    {
      label: 'self_needs_confirmation shows active other-owner sync copy',
      settings: {
        revision: 2,
        enabled: true,
        needs_confirmation: true,
        confirmation: {
          status: 'self_needs_confirmation',
          self_needs_confirmation: true,
          system_cannot_send: false,
        },
        folder_token: 'fld-synth',
        folder_name: '合成资料夹',
      },
      expectedStatus: 'self_needs_confirmation',
      expectedBadge: '待本人确认',
      expectedCopy: /另一位有效主持人授权.*原有自动同步仍可继续运行/,
    },
    {
      label: 'system_cannot_send shows blocked sync warning copy',
      settings: {
        revision: 2,
        enabled: true,
        needs_confirmation: true,
        confirmation: {
          status: 'system_cannot_send',
          self_needs_confirmation: false,
          system_cannot_send: true,
        },
        folder_token: 'fld-synth',
        folder_name: '合成资料夹',
      },
      expectedStatus: 'system_cannot_send',
      expectedBadge: '待重新授权',
      expectedCopy: /自动同步已暂停.*核对账号、文件夹和群聊后重新保存/,
    },
    {
      label: 'legacy needs_confirmation without structured confirmation falls back to system_cannot_send copy',
      settings: {
        revision: 2,
        enabled: true,
        needs_confirmation: true,
        folder_token: 'fld-synth',
        folder_name: '合成资料夹',
      },
      expectedStatus: 'system_cannot_send',
      expectedBadge: '待重新授权',
      expectedCopy: /自动同步已暂停/,
    },
  ])('$label and triggers onSettingsSaved immediately after save', async ({
    settings,
    expectedStatus,
    expectedBadge,
    expectedCopy,
  }) => {
    const onSettingsSaved = vi.fn()
    const savedPayload: FeishuSettingsPayload = {
      settings: {
        ...settings,
        revision: settings.revision + 1,
        needs_confirmation: false,
        confirmation: {
          status: 'none',
          self_needs_confirmation: false,
          system_cannot_send: false,
        },
      },
      pending: { items: [], more: false },
      jobs: [],
    }
    const api = vi.fn(async (path: string, opts?: { method?: string }) => {
      if (path.endsWith('/status')) return { authorized: true, user_name: '合成主持人', configured: true }
      if (path.endsWith('/settings') && opts?.method === 'PUT') return savedPayload
      if (path.endsWith('/settings')) return { settings, pending: { items: [], more: false }, jobs: [] }
      return {}
    })

    render(<FeishuSettingsTab api={api as never} onSettingsSaved={onSettingsSaved} />)

    const notice = await screen.findByText(expectedCopy)
    expect(notice).toHaveAttribute('data-confirmation-status', expectedStatus)
    expect(document.getElementById('feishu-status-badge')).toHaveTextContent(expectedBadge)
    expect(document.getElementById('feishu-section')).not.toHaveTextContent(
      /self_needs_confirmation|system_cannot_send/,
    )

    fireEvent.click(screen.getByRole('button', { name: '保存飞书设置' }))
    await screen.findByText('飞书同步设置已保存。')
    expect(onSettingsSaved).toHaveBeenCalledTimes(1)
    expect(document.getElementById('feishu-confirmation-status')).toBeNull()
    expect(document.getElementById('feishu-status-badge')).toHaveTextContent('已开启')
  })

  it('App immediately reloads home after saving Feishu settings so the top confirmation banner clears without waiting 5s', async () => {
    window.sessionStorage.setItem('wb_access', 'synthetic-token')
    window.history.replaceState(null, '', '#meetings')

    let healed = false
    let homeFetches = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input)
        if (url.endsWith('/live/v2/home')) {
          homeFetches += 1
          return Response.json({
            member: { id: 'u-owner', name: '合成主持人', role: 'owner' },
            meetings: [],
            materials: [],
            capabilities: { topics_enabled: false, topic_ask_enabled: false },
            feishu_needs_confirmation: healed
              ? { status: 'none', self_needs_confirmation: false, system_cannot_send: false }
              : { status: 'system_cannot_send', self_needs_confirmation: false, system_cannot_send: true },
          } satisfies HomeResponse)
        }
        if (url.endsWith('/live/v2/settings')) return Response.json({ revision: 1 })
        if (url.endsWith('/live/v2/feishu/status')) {
          return Response.json({ authorized: true, user_name: '合成主持人', configured: true })
        }
        if (url.endsWith('/live/v2/feishu/settings') && init?.method === 'PUT') {
          healed = true
          return Response.json({
            settings: {
              revision: 2,
              enabled: false,
              needs_confirmation: false,
              confirmation: {
                status: 'none',
                self_needs_confirmation: false,
                system_cannot_send: false,
              },
            },
            pending: { items: [], more: false },
            jobs: [],
          } satisfies FeishuSettingsPayload)
        }
        if (url.endsWith('/live/v2/feishu/settings')) {
          return Response.json({
            settings: {
              revision: 1,
              enabled: false,
              needs_confirmation: true,
              confirmation: {
                status: 'system_cannot_send',
                self_needs_confirmation: false,
                system_cannot_send: true,
              },
            },
            pending: { items: [], more: false },
            jobs: [],
          } satisfies FeishuSettingsPayload)
        }
        return Response.json({})
      }),
    )

    render(<App />)

    // Top confirmation banner appears on home
    const banner = await waitFor(() => {
      const el = document.getElementById('feishu-confirmation-banner')
      expect(el).not.toBeNull()
      return el!
    })
    expect(banner).toHaveAttribute('data-feishu-confirmation', 'system_cannot_send')
    const homeCallsBeforeSave = homeFetches

    // Navigate to Feishu settings via banner action and save to heal corrupted/unconfirmed settings
    fireEvent.click(screen.getByRole('button', { name: '前往飞书设置' }))
    await screen.findByText(/自动同步已暂停/)
    fireEvent.click(screen.getByRole('button', { name: '保存飞书设置' }))
    await screen.findByText('飞书同步设置已保存。')

    // loadHome() was triggered immediately on save
    await waitFor(() => {
      expect(homeFetches).toBeGreaterThan(homeCallsBeforeSave)
    })

    // Return to #meetings -> banner is already gone immediately!
    fireEvent.click(screen.getByRole('button', { name: '全部会议' }))
    await screen.findByRole('heading', { name: '全部会议' })
    expect(document.getElementById('feishu-confirmation-banner')).toBeNull()
  })
})

describe('V4 replay audit UI fixes: opt-in term correction & related discussion questions', () => {
  it('labels consent for an edited model suggestion and allows clearing it', () => {
    vi.useFakeTimers()
    try {
      const onSubmit = vi.fn().mockResolvedValue(undefined)
      const editing: QuestionRecord = {
        id: 'q-draft', meeting_id: 'm-synth', version: 1, title: '合成问题', state: 'needs_query',
        public_query: '合成检索建议', public_query_origin: 'model',
      }
      render(<QuestionDialog open onOpenChange={vi.fn()} prefill="" editingQuestion={editing} onSubmit={onSubmit} />)
      const field = screen.getByDisplayValue('合成检索建议')
      expect(screen.getByRole('button', { name: '保存并允许发送检索词' })).toBeEnabled()
      fireEvent.change(field, { target: { value: '' } })
      fireEvent.click(screen.getByRole('button', { name: '保存修改' }))
      expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ publicQuery: '', forceWeb: false }))
    } finally {
      vi.useRealTimers()
    }
  })

  it('shows opt-in summary term checkbox only after title changes from original_title and submits explicit choice', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    const editing: QuestionRecord = {
      id: 'q-term-1',
      meeting_id: 'm-synth',
      version: 1,
      generation: 1,
      title: '向量库选型：清蓝向量库与自建方案对比',
      original_title: '向量库选型：清蓝向量库与自建方案对比',
      state: 'completed',
      source_refs: [{ segment_id: 'seg-1', revision: 1 }],
      public_query: '向量库 托管 自建',
      web_search_requested: false,
    }

    render(
      <QuestionDialog
        open={true}
        onOpenChange={vi.fn()}
        prefill=""
        editingQuestion={editing}
        onSubmit={onSubmit}
      />,
    )

    // Unedited title: checkbox is hidden
    expect(document.getElementById('apply-terms-to-summary')).toBeNull()

    // Edit title -> opt-in checkbox appears, unchecked by default
    const textarea = document.getElementById('question-input') as HTMLTextAreaElement
    fireEvent.change(textarea, { target: { value: '向量库选型：青岚向量库与自建方案对比' } })
    const checkbox = document.getElementById('apply-terms-to-summary') as HTMLInputElement | null
    expect(checkbox).not.toBeNull()
    expect(checkbox!.checked).toBe(false)

    // Explicitly opt in and submit
    fireEvent.click(checkbox!)
    expect(checkbox!.checked).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: '保存修改' }))

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith({
        title: '向量库选型：青岚向量库与自建方案对比',
        publicQuery: '向量库 托管 自建',
        forceWeb: false,
        applyTermsToSummary: true,
      })
    })
  })

  it('surfaces related sibling insufficient question from adjacent segments in DossierPane without auto-deleting', () => {
    const segs: TranscriptSegment[] = [
      { segment_id: 'seg-10', meeting_id: 'm-synth', source: 'system', type: 'transcript.final', revision: 1, text: '讨论白榆三点五模型上架' },
      { segment_id: 'seg-11', meeting_id: 'm-synth', source: 'system', type: 'transcript.final', revision: 1, text: '对比三点二版本差异' },
      { segment_id: 'seg-12', meeting_id: 'm-synth', source: 'system', type: 'transcript.final', revision: 1, text: '白榆三点五的加速缓存机制' },
    ]
    const ctx = makeEvidenceContext({ segments: segs })
    const qEdited: QuestionRecord = {
      id: 'q-model-edited',
      meeting_id: 'm-synth',
      version: 2,
      generation: 2,
      title: '白榆 3.5 24B 与 3.2 24B 差异对比',
      original_title: '白榆三点五二四C 与 三点二二四B 差异对比',
      state: 'completed',
      created_at: 1000,
      source_refs: [{ segment_id: 'seg-10', revision: 1 }],
      summary_term_correction: {
        enabled: true,
        from_title: '白榆三点五二四C 与 三点二二四B 差异对比',
        confirmed_title: '白榆 3.5 24B 与 3.2 24B 差异对比',
        version: 2,
      },
      result: { answer: '完整合成分析。', brief: { short_answer: '简答。' } },
    }
    const qSibling: QuestionRecord = {
      id: 'q-model-sibling',
      meeting_id: 'm-synth',
      version: 1,
      generation: 1,
      title: '白榆三点五二四C 是否同一模型及加速机制',
      original_title: '白榆三点五二四C 是否同一模型及加速机制',
      state: 'insufficient',
      created_at: 1005,
      source_refs: [{ segment_id: 'seg-12', revision: 1 }],
      result: { answer: '证据不足正文。', evidence_status: 'insufficient' },
    }
    const qUnrelated: QuestionRecord = {
      id: 'q-other',
      meeting_id: 'm-synth',
      version: 1,
      generation: 1,
      title: '无关会议主题问题',
      state: 'completed',
      created_at: 2000,
      source_refs: [{ segment_id: 'seg-99', revision: 1 }],
      result: { answer: '其他答案。' },
    }

    const related = findRelatedDiscussionQuestions([qEdited, qSibling, qUnrelated], qEdited, segs)
    expect(related.map((q) => q.id)).toEqual(['q-model-sibling'])

    const onSelectQuestion = vi.fn()
    render(
      <DossierPane
        question={qEdited}
        allQuestions={[qEdited, qSibling, qUnrelated]}
        meetingTitle="合成会"
        document={null}
        detailTab="answer"
        showBackButton={false}
        effectiveTheme="light"
        serverOffsetMs={0}
        nowMs={Date.now()}
        onBack={vi.fn()}
        onDetailTabChange={vi.fn()}
        evidenceContext={ctx}
        isOwner={true}
        onSelectQuestion={onSelectQuestion}
        onQuestionAction={vi.fn()}
        onEditQuestion={vi.fn()}
        onSetPublicQuery={vi.fn()}
        onMemoryEntryAction={vi.fn()}
      />,
    )

    expect(document.getElementById('summary-term-correction-notice')).not.toBeNull()
    const box = document.getElementById('related-discussion-questions')
    expect(box).not.toBeNull()
    const siblingBtn = screen.getByRole('button', { name: /白榆三点五二四C 是否同一模型及加速机制/ })
    fireEvent.click(siblingBtn)
    expect(onSelectQuestion).toHaveBeenCalledWith('q-model-sibling')
  })

  it('disables summary term opt-in for manual questions without source_refs and when 12-item cap is reached', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    const manualQuestion: QuestionRecord = {
      id: 'q-manual-noref',
      meeting_id: 'm-synth',
      version: 1,
      generation: 1,
      title: '手动问题：清蓝向量库对比',
      original_title: '手动问题：清蓝向量库对比',
      state: 'completed',
      source_refs: [],
      public_query: '向量库',
      web_search_requested: false,
    }

    const { rerender } = render(
      <QuestionDialog
        open={true}
        onOpenChange={vi.fn()}
        prefill=""
        editingQuestion={manualQuestion}
        isOwner={true}
        onSubmit={onSubmit}
      />,
    )

    fireEvent.change(document.getElementById('question-input') as HTMLTextAreaElement, {
      target: { value: '手动问题：青岚向量库对比' },
    })
    const disabledBox = document.getElementById('apply-terms-to-summary') as HTMLInputElement
    expect(disabledBox).not.toBeNull()
    expect(disabledBox.disabled).toBe(true)
    expect(screen.getByText(/无原话来源的手动问题不会进入纪要/)).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '保存修改' }))
    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith({
        title: '手动问题：青岚向量库对比',
        publicQuery: '向量库',
        forceWeb: false,
        applyTermsToSummary: false,
      })
    })

    // Anchored question when 12 other term corrections are already active -> disabled with limit copy
    const anchoredAtCap: QuestionRecord = {
      ...manualQuestion,
      id: 'q-anchored-cap',
      source_refs: [{ segment_id: 'seg-1', revision: 1 }],
    }
    rerender(
      <QuestionDialog
        open={true}
        onOpenChange={vi.fn()}
        prefill=""
        editingQuestion={anchoredAtCap}
        isOwner={true}
        otherConfirmedTermCount={12}
        onSubmit={onSubmit}
      />,
    )
    fireEvent.change(document.getElementById('question-input') as HTMLTextAreaElement, {
      target: { value: '手动问题：青岚向量库对比' },
    })
    const capBox = document.getElementById('apply-terms-to-summary') as HTMLInputElement
    expect(capBox.disabled).toBe(true)
    expect(screen.getByText(/已达上限/)).toBeInTheDocument()

    // Non-owner does not see the summary term checkbox at all
    rerender(
      <QuestionDialog
        open={true}
        onOpenChange={vi.fn()}
        prefill=""
        editingQuestion={anchoredAtCap}
        isOwner={false}
        otherConfirmedTermCount={0}
        onSubmit={onSubmit}
      />,
    )
    expect(document.getElementById('apply-terms-to-summary')).toBeNull()
  })

  it('distinguishes saved-for-next-summary, saved-for-regeneration, and applied-to-current-summary notices in DossierPane', () => {
    const segs: TranscriptSegment[] = [
      { segment_id: 'seg-1', meeting_id: 'm-synth', source: 'system', type: 'transcript.final', revision: 1, text: '清蓝引擎方案' },
    ]
    const ctx = makeEvidenceContext({ segments: segs })
    const q: QuestionRecord = {
      id: 'q-status',
      meeting_id: 'm-synth',
      version: 2,
      generation: 2,
      title: '青岚引擎方案对比',
      original_title: '清蓝引擎方案对比',
      state: 'completed',
      source_refs: [{ segment_id: 'seg-1', revision: 1 }],
      summary_term_correction: {
        enabled: true,
        from_title: '清蓝引擎方案对比',
        confirmed_title: '青岚引擎方案对比',
        version: 2,
      },
      result: { answer: '合成回答。', brief: { short_answer: '简答。' } },
    }
    const baseProps = {
      question: q,
      allQuestions: [q],
      meetingTitle: '合成会',
      document: null,
      detailTab: 'answer' as const,
      showBackButton: false,
      effectiveTheme: 'light' as const,
      serverOffsetMs: 0,
      nowMs: Date.now(),
      onBack: vi.fn(),
      onDetailTabChange: vi.fn(),
      evidenceContext: ctx,
      isOwner: true,
      onQuestionAction: vi.fn(),
      onEditQuestion: vi.fn(),
      onSetPublicQuery: vi.fn(),
      onMemoryEntryAction: vi.fn(),
    }

    const { rerender } = render(<DossierPane {...baseProps} meetingSummary={{ state: 'local_only' }} />)
    expect(document.getElementById('summary-term-correction-notice')?.textContent).toContain('将在下次生成本场纪要时提供给模型')

    rerender(<DossierPane {...baseProps} meetingSummary={{ state: 'completed', visible_hash: 'h1', term_corrections: [] }} />)
    expect(document.getElementById('summary-term-correction-notice')?.textContent).toContain('将在重新生成本场纪要时提供给模型')

    rerender(
      <DossierPane
        {...baseProps}
        meetingSummary={{
          state: 'completed',
          visible_hash: 'h2',
          term_corrections: [{ question_id: 'q-status', version: 2, original_title: '清蓝引擎方案对比', confirmed_title: '青岚引擎方案对比' }],
        }}
      />,
    )
    const providedText = document.getElementById('summary-term-correction-notice')?.textContent ?? ''
    expect(providedText).toContain('本次生成已向模型提供该术语更正，请核对正文')
    expect(providedText).not.toContain('已用于当前本场纪要')

    // Cancelled question must never show a summary-term notice even if a legacy record still carries the field
    rerender(
      <DossierPane
        {...baseProps}
        question={{ ...q, state: 'cancelled' }}
        meetingSummary={{ state: 'local_only' }}
      />,
    )
    expect(document.getElementById('summary-term-correction-notice')).toBeNull()

    // Version-mismatched stale term correction must never show as active in DossierPane
    rerender(
      <DossierPane
        {...baseProps}
        question={{
          ...q,
          version: 4,
          summary_term_correction: {
            enabled: true,
            from_title: '清蓝引擎方案对比',
            confirmed_title: '青岚引擎方案对比',
            version: 3,
          },
        }}
        meetingSummary={{ state: 'local_only' }}
      />,
    )
    expect(document.getElementById('summary-term-correction-notice')).toBeNull()
  })

  it('keeps DossierPane, QuestionDialog checkbox, and slot counter consistent across synced, stale-version, and scope-changed questions', () => {
    const syncedQuestion: QuestionRecord = {
      id: 'q-synced',
      meeting_id: 'm-synth',
      version: 4,
      generation: 4,
      title: '青岚向量库方案对比',
      original_title: '清蓝向量库方案对比',
      state: 'queued',
      source_refs: [{ segment_id: 'seg-1', revision: 1 }, { segment_id: 'seg-2', revision: 1 }],
      summary_term_correction: {
        enabled: true,
        from_title: '清蓝向量库方案对比',
        confirmed_title: '青岚向量库方案对比',
        version: 4,
      },
    }
    const staleVersionQuestion: QuestionRecord = {
      ...syncedQuestion,
      id: 'q-stale-ver',
      version: 4,
      summary_term_correction: {
        enabled: true,
        from_title: '清蓝向量库方案对比',
        confirmed_title: '青岚向量库方案对比',
        version: 3,
      },
    }
    const scopeChangedQuestion: QuestionRecord = {
      id: 'q-scope-changed',
      meeting_id: 'm-synth',
      version: 4,
      generation: 4,
      title: '两地部署成本',
      original_title: '清蓝向量库方案对比',
      state: 'queued',
      source_refs: [{ segment_id: 'seg-2', revision: 1 }],
      summary_term_correction: null,
    }

    // Shared predicate & slot counter agree across all 3 states
    expect(hasActiveSummaryTermCorrection(syncedQuestion)).toBe(true)
    expect(hasActiveSummaryTermCorrection(staleVersionQuestion)).toBe(false)
    expect(hasActiveSummaryTermCorrection(scopeChangedQuestion)).toBe(false)
    const all = [syncedQuestion, staleVersionQuestion, scopeChangedQuestion]
    expect(countOtherActiveSummaryTermCorrections(all, 'q-other')).toBe(1)
    expect(countOtherActiveSummaryTermCorrections(all, 'q-synced')).toBe(0)

    // 1. Synced auto-updated card (v4/v4): checkbox pre-checked and retains its slot even when 12 others exist
    const { rerender } = render(
      <QuestionDialog
        open
        prefill=""
        onOpenChange={vi.fn()}
        editingQuestion={syncedQuestion}
        isOwner
        otherConfirmedTermCount={12}
        hasExistingSummary={false}
        onSubmit={vi.fn()}
      />,
    )
    const syncedCheckbox = document.getElementById('apply-terms-to-summary') as HTMLInputElement
    expect(syncedCheckbox).not.toBeNull()
    expect(syncedCheckbox.checked).toBe(true)
    expect(syncedCheckbox.disabled).toBe(false)

    // 2. Legacy stale-version card (v4 with tc.version=3): checkbox NOT pre-checked and respects 12-item cap
    rerender(
      <QuestionDialog
        open
        prefill=""
        onOpenChange={vi.fn()}
        editingQuestion={staleVersionQuestion}
        isOwner
        otherConfirmedTermCount={12}
        hasExistingSummary={false}
        onSubmit={vi.fn()}
      />,
    )
    const staleCheckbox = document.getElementById('apply-terms-to-summary') as HTMLInputElement
    expect(staleCheckbox).not.toBeNull()
    expect(staleCheckbox.checked).toBe(false)
    expect(staleCheckbox.disabled).toBe(true)

    // 3. Scope-changed cleared card: checkbox NOT pre-checked
    rerender(
      <QuestionDialog
        open
        prefill=""
        onOpenChange={vi.fn()}
        editingQuestion={scopeChangedQuestion}
        isOwner
        otherConfirmedTermCount={0}
        hasExistingSummary={false}
        onSubmit={vi.fn()}
      />,
    )
    const scopeCheckbox = document.getElementById('apply-terms-to-summary') as HTMLInputElement
    expect(scopeCheckbox).not.toBeNull()
    expect(scopeCheckbox.checked).toBe(false)
    expect(scopeCheckbox.disabled).toBe(false)
  })

  it('groups burst same-topic v1 completed cards in QuestionsPane and previews siblings in DossierPane', () => {
    const segs: TranscriptSegment[] = [
      { segment_id: 'seg-10', meeting_id: 'm-burst', source: 'microphone', type: 'transcript.final', revision: 1, text: '讨论星桥操控代理选型', audio_start_ms: 10000 },
      { segment_id: 'seg-11', meeting_id: 'm-burst', source: 'microphone', type: 'transcript.final', revision: 1, text: '看星桥操控代理是否支持Windows', audio_start_ms: 20000 },
      { segment_id: 'seg-12', meeting_id: 'm-burst', source: 'microphone', type: 'transcript.final', revision: 1, text: '比较星桥操控代理不同底层模型表现', audio_start_ms: 40000 },
      { segment_id: 'seg-13', meeting_id: 'm-burst', source: 'microphone', type: 'transcript.final', revision: 1, text: '星桥操控代理榜单排名情况', audio_start_ms: 60000 },
      { segment_id: 'seg-40', meeting_id: 'm-burst', source: 'microphone', type: 'transcript.final', revision: 1, text: '核对另一起交付验收边界', audio_start_ms: 400000 },
    ]
    const burstQuestions: QuestionRecord[] = [
      {
        id: 'q-c1',
        meeting_id: 'm-burst',
        version: 1,
        generation: 1,
        title: '星桥操控代理近期是否有开源可试用版本',
        state: 'completed',
        created_at: 1000,
        source_refs: [{ segment_id: 'seg-10', revision: 1 }],
        result: {
          evidence_status: 'supported',
          brief: { short_answer: '已确认星桥操控代理提供 Apache 2.0 开源仓库，可直接本地拉起试用。' },
          answer: '已确认开源仓库。',
        },
      },
      {
        id: 'q-c2',
        meeting_id: 'm-burst',
        version: 1,
        generation: 1,
        title: '星桥操控代理哪些产品已支持 Windows 桌面端',
        state: 'completed',
        created_at: 1030,
        source_refs: [{ segment_id: 'seg-11', revision: 1 }],
        result: {
          evidence_status: 'mixed',
          brief: { short_answer: '三款主流星桥操控代理中已有两款提供 Windows 预览版。' },
          answer: '三款中有两款提供预览版。',
        },
      },
      {
        id: 'q-c3',
        meeting_id: 'm-burst',
        version: 1,
        generation: 1,
        title: '星桥操控代理在不同底层模型下的任务成功率差异',
        state: 'completed',
        created_at: 1085,
        source_refs: [{ segment_id: 'seg-12', revision: 1 }],
        result: {
          evidence_status: 'mixed',
          brief: { short_answer: '底层推理模型切换对复杂跨窗口任务成功率影响超过 20%。' },
          answer: '跨窗口任务差异显著。',
        },
      },
      {
        id: 'q-c4',
        meeting_id: 'm-burst',
        version: 1,
        generation: 1,
        title: '星桥操控代理开源评测基准当前排名情况',
        state: 'completed',
        created_at: 1127,
        source_refs: [{ segment_id: 'seg-13', revision: 1 }],
        result: {
          evidence_status: 'supported',
          brief: { short_answer: '公开桌面基准中当前前两名差距在 3 个百分点以内。' },
          answer: '前两名差距较小。',
        },
      },
      {
        id: 'q-separate',
        meeting_id: 'm-burst',
        version: 1,
        generation: 1,
        title: '北辰项目验收环境是否允许厂商本地验收',
        state: 'completed',
        created_at: 2000,
        source_refs: [{ segment_id: 'seg-40', revision: 1 }],
        result: {
          evidence_status: 'mixed',
          brief: { short_answer: '本项目是否允许需以合同约定及客户书面确认为准。' },
          answer: '以合同及书面确认为准。',
        },
      },
    ]

    const ctx: EvidenceContext = {
      api: {} as EvidenceContext['api'],
      meetingId: 'm-burst',
      page: {
        revision_epoch: 1,
        retracted_ids: [],
        changes: [],
      },
      segments: segs,
      authGeneration: 1,
      current: () => true,
      available: true,
      revealTranscript: vi.fn(),
    }

    const onSelectQuestion = vi.fn()
    const { unmount } = render(
      <QuestionsPane
        questions={burstQuestions}
        meetingId="m-burst"
        evidenceContext={ctx}
        selectedQuestionId="q-c1"
        filter="all"
        isEnded={true}
        isOwner={true}
        effectiveTheme="light"
        onFilterChange={vi.fn()}
        onSelectQuestion={onSelectQuestion}
        onAddQuestion={vi.fn()}
      />,
    )

    const cluster = document.querySelector('[data-question-cluster="q-c1"]') as HTMLElement
    expect(cluster).not.toBeNull()
    expect(cluster.getAttribute('data-cluster-size')).toBe('4')
    expect(cluster.getAttribute('data-cluster-expanded')).toBe('true')
    expect(cluster.textContent).toContain('同议题 · 星桥操控代理')
    expect(cluster.querySelectorAll('[data-question-id]').length).toBe(4)
    // Unrelated question stays outside the cluster
    expect(cluster.querySelector('[data-question-id="q-separate"]')).toBeNull()
    expect(document.querySelector('[data-question-id="q-separate"]')).not.toBeNull()

    // Collapse and re-expand the cluster cleanly
    const toggleBtn = within(cluster).getByRole('button', { name: /同议题 · 星桥操控代理/ })
    fireEvent.click(toggleBtn)
    expect(cluster.getAttribute('data-cluster-expanded')).toBe('false')
    expect(cluster.querySelectorAll('[data-question-id]').length).toBe(1)
    fireEvent.click(toggleBtn)
    expect(cluster.getAttribute('data-cluster-expanded')).toBe('true')
    expect(cluster.querySelectorAll('[data-question-id]').length).toBe(4)
    unmount()

    // Even when all cards are v1 completed, DossierPane renders #related-discussion-questions with sibling summaries
    render(
      <DossierPane
        question={burstQuestions[0]}
        allQuestions={burstQuestions}
        meetingTitle="合成选型会"
        document={null}
        detailTab="answer"
        showBackButton={false}
        effectiveTheme="light"
        serverOffsetMs={0}
        nowMs={Date.now()}
        onBack={vi.fn()}
        onDetailTabChange={vi.fn()}
        evidenceContext={ctx}
        isOwner={true}
        onSelectQuestion={onSelectQuestion}
        onQuestionAction={vi.fn()}
        onEditQuestion={vi.fn()}
        onSetPublicQuery={vi.fn()}
        onMemoryEntryAction={vi.fn()}
      />,
    )

    const relatedBox = document.getElementById('related-discussion-questions')
    expect(relatedBox).not.toBeNull()
    expect(relatedBox?.textContent).toContain('共 4 项')
    expect(relatedBox?.textContent).toContain('三款主流星桥操控代理中已有两款提供 Windows 预览版。')
    fireEvent.click(within(relatedBox!).getByRole('button', { name: /星桥操控代理哪些产品已支持 Windows 桌面端/ }))
    expect(onSelectQuestion).toHaveBeenCalledWith('q-c2')
  })
})
