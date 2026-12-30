import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { App } from '../App'
import { MeetingView } from '../components/meeting/MeetingView'
import { MeetingLearning } from '../components/meeting/MeetingLearning'
import { TranscriptPane } from '../components/meeting/TranscriptPane'
import { AudioSettingsTab, parseCustomHotwordInput } from '../components/settings/AudioSettingsTab'
import { ApiError } from '../lib/api'
import { BusinessMemoryConfirmDialog } from '../components/dialogs/BusinessMemoryConfirmDialog'
import { MemorySettingsTab } from '../components/settings/MemorySettingsTab'
import { SettingsView } from '../components/settings/SettingsView'
import { TranscriptSourceDialog } from '../components/dialogs/ContentDialogs'
import { VeraChatView } from '../components/views/VeraChatView'
import type {
  MeetingRecord,
  NativeState,
  ServiceSettingsResponse,
} from '../lib/types'

// Mock liquid-glass primitives so jsdom tests exercise real React business logic cleanly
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
  GlassDialogClose: ({ children, onClick }: React.ButtonHTMLAttributes<HTMLButtonElement>) =>
    <button type="button" onClick={onClick}>{children}</button>,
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

vi.mock('../components/liquid-glass/controls/Switch', () => ({
  Switch: ({
    checked,
    disabled,
    onChange,
  }: {
    checked?: boolean
    disabled?: boolean
    onChange?: (next: boolean) => void
  }) => (
    <button
      type="button"
      role="switch"
      aria-checked={Boolean(checked)}
      disabled={disabled}
      onClick={() => onChange?.(!checked)}
    />
  ),
}))

describe('AudioSettingsTab local resident custom hotwords (V-27)', () => {
  it('parses multi-delimiter terms, extracts arrow canonical targets, deduplicates, and rejects invalid tokens', () => {
    const parsed = parseCustomHotwordInput(
      '梧桐平台、吴桐平台 -> 梧桐平台，青松专项; Neo4j\nneo4j, 单, 括号(错误)',
      ['已有专名'],
    )
    expect(parsed.next).toEqual(['已有专名', '梧桐平台', '青松专项', 'Neo4j'])
    expect(parsed.addedCount).toBe(3)
    expect(parsed.invalid).toEqual(['单', '括号(错误)'])
    expect(parsed.overLimit).toBe(false)
  })

  it('auto-commits pending input and saves custom_hotwords via PUT /live/v2/settings/speech', async () => {
    const initialSettings: ServiceSettingsResponse = {
      revision: 4,
      editable: true,
      speech: {
        live_provider: 'qwen_local',
        file_provider: 'qwen_local',
        fallback_to_apple: true,
        custom_hotwords: ['梧桐平台'],
      },
    }
    const nativeState: NativeState = {
      ready: true,
      modelState: 'installed',
      fileModelState: 'installed',
      qwenModel: { status: 'installed', supportedArchitecture: true },
    }
    const calls: Array<{ path: string; opts?: { method?: string; body?: Record<string, unknown> } }> = []
    const api = vi.fn(async (path: string, opts?: unknown) => {
      const typedOpts = opts as { method?: string; body?: Record<string, unknown> } | undefined
      calls.push({ path, opts: typedOpts })
      return {
        ...initialSettings,
        revision: 5,
        speech: {
          ...initialSettings.speech,
          custom_hotwords: (typedOpts?.body?.custom_hotwords as string[]) ?? [],
        },
      }
    })
    const onSettingsUpdated = vi.fn()

    render(
      <AudioSettingsTab
        api={api as never}
        settings={initialSettings}
        isOwner={true}
        nativeAvailable={true}
        nativeState={nativeState}
        onSettingsUpdated={onSettingsUpdated}
        onReload={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    expect(screen.getByText('本机常驻专名热词')).toBeInTheDocument()
    expect(screen.getByText('梧桐平台')).toBeInTheDocument()

    // Type multi-term input and click 保存热词 directly without clicking 添加 first
    const input = screen.getByLabelText('添加常驻专名热词')
    fireEvent.change(input, { target: { value: '青松专项、Neo4j' } })
    const saveHotwordsBtn = screen.getByRole('button', { name: '保存热词' })
    expect(saveHotwordsBtn).toBeEnabled()
    fireEvent.click(saveHotwordsBtn)

    await waitFor(() => expect(onSettingsUpdated).toHaveBeenCalledTimes(1))
    expect(calls).toHaveLength(1)
    expect(calls[0].path).toBe('/live/v2/settings/speech')
    expect(calls[0].opts?.method).toBe('PUT')
    expect(calls[0].opts?.body?.custom_hotwords).toEqual(['梧桐平台', '青松专项', 'Neo4j'])
  })

  it('shows lightweight hotword count bridge in Memory tab and jumps directly to Audio hotwords input', async () => {
    const settingsPayload: ServiceSettingsResponse = {
      revision: 2,
      editable: true,
      speech: {
        live_provider: 'qwen_local',
        file_provider: 'qwen_local',
        fallback_to_apple: true,
        custom_hotwords: ['梧桐平台', '青松专项', 'Neo4j'],
      },
    }
    const api = vi.fn(async (path: string) => {
      if (path === '/live/v2/settings/business-memory') {
        return { enabled: false, entries: [], sources: [], meetings: [] }
      }
      if (path === '/live/v2/settings/memory/history') {
        return { meetings: [] }
      }
      return {}
    })
    const onTabChange = vi.fn()
    const baseProps = {
      api: api as never,
      isOwner: true,
      nativeAvailable: true,
      nativeState: {
        ready: true,
        modelState: 'installed',
        fileModelState: 'installed',
        qwenModel: { status: 'installed', supportedArchitecture: true },
      } as NativeState,
      effectiveTheme: 'light' as const,
      themePreference: 'system' as const,
      layoutPreference: 'a' as const,
      densityPreference: 'comfortable' as const,
      storageRefreshSeq: 0,
      settings: settingsPayload,
      onTabChange,
      onSettingsUpdated: vi.fn(),
      onReloadSettings: vi.fn().mockResolvedValue(undefined),
      onThemePreferenceChange: vi.fn(),
      onLayoutPreferenceChange: vi.fn(),
      onDensityPreferenceChange: vi.fn(),
      onOpenTranscriptSource: vi.fn(),
      onOpenSummaryRevision: vi.fn(),
    }

    const { rerender } = render(<SettingsView {...baseProps} activeTab="memory" />)

    fireEvent.click(await screen.findByText('管理学习范围、常驻热词和数据'))
    expect(await screen.findByText('已配置 3 个')).toBeInTheDocument()
    const jumpBtn = screen.getByRole('button', { name: /去语音转写管理/ })
    fireEvent.click(jumpBtn)
    expect(onTabChange).toHaveBeenCalledWith('audio')

    rerender(<SettingsView {...baseProps} activeTab="audio" />)
    await waitFor(() => {
      expect(document.activeElement?.id).toBe('custom-hotword-input')
    })
  })
})

describe('VeraChatView ask protocol and rendering', () => {
  it('completes two-step display confirmation and renders answer, uncertainty, coverage, and citations', async () => {
    const askPayloads: Array<Record<string, unknown>> = []
    let savedTurns: Array<Record<string, unknown>> = []
    const onOpenTranscriptSource = vi.fn()

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: unknown }) => {
      if (path === '/live/v2/ask/sessions') {
        return {
          sessions: savedTurns.length
            ? [{ session_id: 'a'.repeat(32), title: '什么是三层架构方案', updated_at: 1765000000 }]
            : [],
        }
      }
      if (path === '/live/v2/ask/models') {
        return {
          default_id: 'p'.repeat(64),
          profiles: [{ id: 'p'.repeat(64), name: 'deepseek-v4.1-flash', version: 'v'.repeat(64) }],
        }
      }
      if (path === '/live/v2/ask/session' && opts?.method === 'POST') {
        return { session_id: 'a'.repeat(32) }
      }
      if (path === `/live/v2/ask/session/${'a'.repeat(32)}`) {
        return { session_id: 'a'.repeat(32), meeting_id: null, turns: savedTurns }
      }
      if (path === '/live/v2/ask' && opts?.method === 'POST') {
        const body = (opts.body ?? {}) as Record<string, unknown>
        askPayloads.push(body)
        if (body.display === true) {
          const displayed = {
            turn_id: 'b'.repeat(32),
            status: 'answered',
            question: '什么是三层架构方案',
            answer: '核心层负责调度，平台层提供知识检索，应用层覆盖多端交互。',
            uncertainty: ['具体排期仍待后续确认。'],
            coverage: [{ meeting_id: 'wb-1', title: '季度评审会', date: '2026-12-07' }],
            citations: [
              {
                meeting_id: 'wb-1',
                title: '季度评审会',
                segment_id: 'seg-42',
                source: 'system',
                occurred_at: '2026-12-07T10:15:30+08:00',
                text: '我们总体方案采用三层架构，围绕知识检索和多端交互展开。',
              },
            ],
          }
          savedTurns = [displayed]
          return displayed
        }
        // First step intentionally omits answer and does not persist to GET /session yet
        return { turn_id: 'b'.repeat(32), status: 'answered', source_meeting_id: 'wb-1' }
      }
      return {}
    })

    render(
      <VeraChatView
        api={api as never}
        meetings={[{ id: 'wb-1', title: '季度评审会', state: 'ended' }]}
        onNotify={vi.fn()}
        onOpenSettingsAI={vi.fn()}
        onOpenTranscriptSource={onOpenTranscriptSource}
        onOpenSummaryRevision={vi.fn()}
        onOpenAnswerFeedback={vi.fn()}
      />,
    )

    const input = await screen.findByPlaceholderText(/输入问题/)
    fireEvent.change(input, { target: { value: '什么是三层架构方案' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    expect(
      await screen.findByText(/核心层负责调度，平台层提供知识检索/),
    ).toBeInTheDocument()
    expect(screen.getByText('具体排期仍待后续确认。')).toBeInTheDocument()
    expect(screen.getByText('回答依据 · 季度评审会')).toBeInTheDocument()
    expect(
      screen.getByText('我们总体方案采用三层架构，围绕知识检索和多端交互展开。'),
    ).toBeInTheDocument()

    // Verify two-step protocol and explicit null scope_meeting_id on global ask
    expect(askPayloads).toHaveLength(2)
    expect(askPayloads[0]).toMatchObject({
      session_id: 'a'.repeat(32),
      question: '什么是三层架构方案',
      scope_meeting_id: null,
    })
    expect(askPayloads[1]).toEqual({
      session_id: 'a'.repeat(32),
      turn_id: 'b'.repeat(32),
      display: true,
    })

    // Click citation opens transcript source
    fireEvent.click(screen.getByRole('button', { name: /季度评审会/ }))
    expect(onOpenTranscriptSource).toHaveBeenCalledWith('wb-1', 'seg-42')
  })

  it('handles approve follow-up -> display:true, hides unavailable partial button, and renders citation text', async () => {
    const askPayloads: Array<Record<string, unknown>> = []
    let savedTurns: Array<Record<string, unknown>> = []

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: unknown }) => {
      if (path === '/live/v2/ask/sessions') return { sessions: [] }
      if (path === '/live/v2/ask/models') {
        return {
          default_id: 'p'.repeat(64),
          profiles: [{ id: 'p'.repeat(64), name: 'deepseek-v4.1-flash', version: 'v'.repeat(64) }],
        }
      }
      if (path === '/live/v2/meetings/wb-1/ask/workspace-session' && opts?.method === 'POST') {
        return { session_id: 'c'.repeat(32) }
      }
      if (path === `/live/v2/ask/session/${'c'.repeat(32)}`) {
        return { session_id: 'c'.repeat(32), meeting_id: 'wb-1', turns: savedTurns }
      }
      if (path === '/live/v2/ask' && opts?.method === 'POST') {
        const body = (opts.body ?? {}) as Record<string, unknown>
        askPayloads.push(body)
        if (body.question) {
          return {
            turn_id: 'd'.repeat(32),
            status: 'approve',
            approval_id: 'e'.repeat(32),
            can_use_available: false,
            recipient: { name: 'deepseek-v4.1-flash', base_url: 'https://example.invalid/v1' },
            meetings: [{ meeting_id: 'wb-1', title: '季度评审会' }],
            citations: [
              {
                meeting_id: 'wb-1',
                title: '季度评审会',
                segment_id: 'seg-1',
                text: '这是待授权的会议原话摘录。',
              },
            ],
          }
        }
        if (body.approval_id) {
          return { turn_id: 'd'.repeat(32), status: 'answered', source_meeting_id: 'wb-1' }
        }
        if (body.display === true) {
          const displayed = {
            turn_id: 'd'.repeat(32),
            status: 'answered',
            question: '这个会议主要说了什么',
            answer: '本场会议主要对齐了项目里程碑。',
            source_meeting_id: 'wb-1',
            coverage: [{ meeting_id: 'wb-1', title: '季度评审会' }],
            citations: [
              {
                meeting_id: 'wb-1',
                title: '季度评审会',
                segment_id: 'seg-1',
                text: '这是待授权的会议原话摘录。',
              },
            ],
          }
          savedTurns = [displayed]
          return displayed
        }
      }
      return {}
    })

    render(
      <VeraChatView
        api={api as never}
        meetings={[{ id: 'wb-1', title: '季度评审会', state: 'ended' }]}
        meetingEntryId="wb-1"
        onNotify={vi.fn()}
        onOpenSettingsAI={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
        onOpenAnswerFeedback={vi.fn()}
      />,
    )

    const input = await screen.findByPlaceholderText(/输入问题/)
    fireEvent.change(input, { target: { value: '这个会议主要说了什么' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    expect(await screen.findByText('发送往期会议摘录前请确认授权')).toBeInTheDocument()
    expect(screen.getByText('这是待授权的会议原话摘录。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '仅用已授权会议回答' })).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '仅允许本次发送' }))
    expect(await screen.findByText('本场会议主要对齐了项目里程碑。')).toBeInTheDocument()
    expect(askPayloads.map((p) => Object.keys(p).sort())).toEqual([
      ['model_profile_id', 'model_profile_version', 'question', 'scope_meeting_id', 'session_id'],
      ['approval_id', 'session_id', 'turn_id'],
      ['display', 'session_id', 'turn_id'],
    ])
  })

  it('recovers cleanly after deleting a session, validates default_effort, and clears failed approve cards', async () => {
    const sid1 = '1'.repeat(32)
    const sid2 = '2'.repeat(32)
    const sessionCalls: Array<{ path: string; body?: unknown }> = []
    let remainingSessions = [
      { session_id: sid1, title: '会话一', updated_at: 1765000200 },
      { session_id: sid2, title: '会话二', updated_at: 1765000100 },
    ]
    const askPayloads: Array<Record<string, unknown>> = []

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: unknown }) => {
      if (path === '/live/v2/ask/sessions') return { sessions: remainingSessions }
      if (path === '/live/v2/ask/models') {
        return {
          default_id: 'p'.repeat(64),
          profiles: [
            {
              id: 'p'.repeat(64),
              name: 'deepseek-v4.1-flash',
              version: 'v'.repeat(64),
              efforts: ['high', 'max'],
              default_effort: 'medium', // Not in efforts — must fall back to 'high'
            },
          ],
        }
      }
      if (path === `/live/v2/ask/session/${sid1}` && opts?.method === 'DELETE') {
        remainingSessions = [{ session_id: sid2, title: '会话二', updated_at: 1765000100 }]
        return { cleared: true }
      }
      if (path === `/live/v2/ask/session/${sid1}`) {
        return { session_id: sid1, meeting_id: null, turns: [] }
      }
      if (path === `/live/v2/ask/session/${sid2}`) {
        return {
          session_id: sid2,
          meeting_id: null,
          turns: [{ turn_id: '9'.repeat(32), status: 'answered', question: '旧问题', answer: '旧回答' }],
        }
      }
      if (path === '/live/v2/ask/session' && opts?.method === 'POST') {
        sessionCalls.push({ path, body: opts.body })
        return { session_id: '3'.repeat(32) }
      }
      if (path === '/live/v2/ask' && opts?.method === 'POST') {
        const body = (opts.body ?? {}) as Record<string, unknown>
        askPayloads.push(body)
        if (body.question) {
          return {
            turn_id: 'f'.repeat(32),
            status: 'approve',
            approval_id: 'a'.repeat(32),
            can_use_available: false,
            citations: [{ meeting_id: 'wb-1', title: '季度评审会', text: '摘录' }],
          }
        }
        if (body.approval_id) {
          throw new Error('授权已变更，请重新提问')
        }
      }
      return {}
    })

    render(
      <VeraChatView
        api={api as never}
        meetings={[{ id: 'wb-1', title: '季度评审会', state: 'ended' }]}
        onNotify={vi.fn()}
        onOpenSettingsAI={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
        onOpenAnswerFeedback={vi.fn()}
      />,
    )

    // Delete first session; should open second session AND leave input enabled (no busy deadlock)
    const deleteBtn = await screen.findByRole('button', { name: '删除会话' })
    fireEvent.click(deleteBtn)
    expect(await screen.findByText('旧回答')).toBeInTheDocument()

    const input = screen.getByLabelText('向 Vera 提问') as HTMLTextAreaElement
    await waitFor(() => expect(input.disabled).toBe(false))

    // Ask question -> reasoning_effort falls back to 'high' (not invalid 'medium')
    fireEvent.change(input, { target: { value: '再查一次' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    expect(await screen.findByText('发送往期会议摘录前请确认授权')).toBeInTheDocument()
    expect(askPayloads[0]).toMatchObject({ reasoning_effort: 'high' })

    // Approve fails -> zombie approve card is cleared and error is shown
    fireEvent.click(screen.getByRole('button', { name: '仅允许本次发送' }))
    expect(await screen.findByText('授权已变更，请重新提问')).toBeInTheDocument()
    expect(screen.queryByText('发送往期会议摘录前请确认授权')).not.toBeInTheDocument()
    expect(sessionCalls).toEqual([])
  })
})

describe('MemorySettingsTab in-place entry editing', () => {
  it('prefills entry fields in place, shows live change feedback, and PATCHes with expected_version and null effective_on', async () => {
    const patchCalls: Array<{ path: string; body: Record<string, unknown> }> = []
    let currentEntry = {
      id: 'mem-1',
      kind: 'term',
      subject: '示例平台',
      key: '核心定位与演进',
      scope: '产品定位',
      text: '平台本质是协作引擎，原句里有识别错字。',
      aliases: ['协作引擎'],
      effective_on: null as string | null,
      pinned: false,
      origin: 'learned',
      status: 'ready',
      version: 3,
      source_meeting_id: 'wb-1',
      source_meeting_title: '季度评审会',
    }

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
      if (path === '/live/v2/settings/business-memory' && (!opts?.method || opts.method === 'GET')) {
        return {
          enabled: true,
          recipient: { recipient_id: 'r-1', label: 'test-model' },
          entries: [currentEntry],
          sources: [{ meeting_id: 'wb-1', title: '季度评审会', excluded: false }],
        }
      }
      if (path === '/live/v2/settings/memory/history') {
        return { recipient: { recipient_id: 'r-1', label: 'test-model' }, meetings: [] }
      }
      if (path === '/live/v2/settings/business-memory/entries/mem-1' && opts?.method === 'PATCH') {
        const body = opts.body ?? {}
        patchCalls.push({ path, body })
        currentEntry = {
          ...currentEntry,
          kind: String(body.kind),
          subject: String(body.subject),
          key: String(body.key),
          scope: String(body.scope ?? ''),
          text: String(body.text),
          aliases: (body.aliases as string[]) ?? [],
          effective_on: (body.effective_on as string | null) ?? null,
          pinned: Boolean(body.pinned),
          origin: 'corrected',
          version: currentEntry.version + 1,
        }
        return {
          enabled: true,
          recipient: { recipient_id: 'r-1', label: 'test-model' },
          entries: [currentEntry],
          sources: [{ meeting_id: 'wb-1', title: '季度评审会', excluded: false }],
        }
      }
      return {}
    })

    render(
      <MemorySettingsTab
        api={api as never}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    fireEvent.click(await screen.findByRole('button', { name: /查看全部记忆/ }))
    fireEvent.click(await screen.findByRole('button', { name: '编辑' }))

    const textArea = screen.getByLabelText('记忆内容') as HTMLTextAreaElement
    expect(textArea.value).toBe('平台本质是协作引擎，原句里有识别错字。')
    expect(screen.getByText('尚未修改内容')).toBeInTheDocument()
    const saveBtn = screen.getByRole('button', { name: '保存修改' }) as HTMLButtonElement
    expect(saveBtn.disabled).toBe(true)

    fireEvent.change(textArea, {
      target: { value: '平台本质是协作引擎，已修正识别错字。' },
    })
    expect(screen.getByText('已修改 1 项：内容')).toBeInTheDocument()
    expect(saveBtn.disabled).toBe(false)

    // Restore works in place
    fireEvent.click(screen.getByRole('button', { name: '还原改动' }))
    expect(textArea.value).toBe('平台本质是协作引擎，原句里有识别错字。')
    expect(saveBtn.disabled).toBe(true)

    // Edit again and submit
    fireEvent.change(textArea, {
      target: { value: '平台本质是协作引擎，已修正识别错字。' },
    })
    fireEvent.click(saveBtn)

    await waitFor(() => expect(patchCalls).toHaveLength(1))
    expect(patchCalls[0]).toEqual({
      path: '/live/v2/settings/business-memory/entries/mem-1',
      body: {
        kind: 'term',
        subject: '示例平台',
        key: '核心定位与演进',
        scope: '产品定位',
        aliases: ['协作引擎'],
        effective_on: null,
        text: '平台本质是协作引擎，已修正识别错字。',
        pinned: false,
        expected_version: 3,
      },
    })

    expect(await screen.findByText('已人工修订')).toBeInTheDocument()
    expect(screen.getAllByText('平台本质是协作引擎，已修正识别错字。').length).toBeGreaterThanOrEqual(2)
  })

  it('keeps draft on 409 conflict error, cancels on Escape, and hides edit on forgotten entries', async () => {
    const entries = [
      {
        id: 'mem-1',
        kind: 'rule',
        subject: '项目A',
        key: '发布规则',
        text: '发布前必须通过全部本地门禁校验。',
        aliases: [],
        effective_on: '2026-12-01',
        pinned: true,
        origin: 'learned',
        status: 'ready',
        version: 2,
      },
      {
        id: 'mem-2',
        kind: 'term',
        subject: '项目B',
        key: '已忘条目',
        text: '',
        aliases: [],
        effective_on: null,
        pinned: false,
        origin: 'learned',
        status: 'forgotten',
        version: 1,
      },
    ]

    const api = vi.fn(async (path: string, opts?: { method?: string }) => {
      if (path === '/live/v2/settings/business-memory') {
        return { enabled: true, entries, sources: [] }
      }
      if (path === '/live/v2/settings/memory/history') {
        return { meetings: [] }
      }
      if (opts?.method === 'PATCH') {
        throw new Error('记忆已有新版本，请刷新后再修改')
      }
      return {}
    })

    render(
      <MemorySettingsTab
        api={api as never}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    // Jump straight into edit from home preview card
    fireEvent.click(await screen.findByRole('button', { name: '编辑 项目A · 发布规则' }))
    const textArea = await screen.findByLabelText('记忆内容') as HTMLTextAreaElement
    fireEvent.change(textArea, { target: { value: '发布前必须通过门禁与隐私扫描。' } })
    fireEvent.click(screen.getByRole('button', { name: '保存修改' }))

    // Draft and error stay visible so user edits are not lost
    expect(await screen.findByText('记忆已有新版本，请刷新后再修改')).toBeInTheDocument()
    expect((screen.getByLabelText('记忆内容') as HTMLTextAreaElement).value).toBe('发布前必须通过门禁与隐私扫描。')

    // Escape closes inline editor cleanly
    fireEvent.keyDown(screen.getByLabelText('记忆内容'), { key: 'Escape' })
    expect(screen.queryByLabelText('记忆内容')).not.toBeInTheDocument()

    // Forgotten entry does not expose edit button
    fireEvent.click(screen.getByRole('button', { name: /项目B · 已忘条目/ }))
    expect(screen.queryByRole('button', { name: '编辑' })).not.toBeInTheDocument()
  })

  it('displays backend sources[] meeting titles with transcript/summary jump links and filters by source meeting', async () => {
    const onOpenTranscriptSource = vi.fn()
    const onOpenSummaryRevision = vi.fn()
    const entries = [
      {
        id: 'mem-src-1',
        kind: 'rule',
        subject: '交付口径',
        key: '验收规范',
        text: '项目验收前需先提交结构说明文档。',
        origin: 'learned',
        status: 'ready',
        version: 1,
        meeting_id: null,
        sources: [
          { meeting_id: 'wb-m1', title: '架构评审会', segment_id: 'seg-10' },
          { meeting_id: 'wb-m2', title: '交付复盘会', summary_anchor: 'minutes-abcdef1234567890abcdef12' },
        ],
      },
      {
        id: 'mem-src-2',
        kind: 'term',
        subject: '其他项目',
        key: '独立术语',
        text: '仅在另一场会议出现的术语定义。',
        origin: 'learned',
        status: 'ready',
        version: 1,
        meeting_id: null,
        sources: [{ meeting_id: 'wb-m2', title: '交付复盘会', segment_id: 'seg-22' }],
      },
    ]

    const api = vi.fn(async (path: string) => {
      if (path === '/live/v2/settings/business-memory') {
        return {
          enabled: true,
          entries,
          sources: [
            { meeting_id: 'wb-m1', title: '架构评审会', excluded: false },
            { meeting_id: 'wb-m2', title: '交付复盘会', excluded: false },
          ],
        }
      }
      if (path === '/live/v2/settings/memory/history') {
        return { meetings: [] }
      }
      return {}
    })

    render(
      <MemorySettingsTab
        api={api as never}
        onOpenTranscriptSource={onOpenTranscriptSource}
        onOpenSummaryRevision={onOpenSummaryRevision}
      />,
    )

    fireEvent.click(await screen.findByRole('button', { name: /查看全部记忆/ }))
    expect(screen.getByText('来源：架构评审会')).toBeInTheDocument()
    expect(screen.getByText('来源：交付复盘会')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '查看原话' }))
    expect(onOpenTranscriptSource).toHaveBeenCalledWith('wb-m1', 'seg-10')

    fireEvent.click(screen.getByRole('button', { name: '查看纪要修订' }))
    expect(onOpenSummaryRevision).toHaveBeenCalledWith('wb-m2', 'minutes-abcdef1234567890abcdef12')

    // Filtering by source meeting uses sources[].meeting_id
    const meetingFilter = screen.getByDisplayValue('全部来源会议') as HTMLSelectElement
    fireEvent.change(meetingFilter, { target: { value: 'wb-m1' } })
    expect(screen.getByText('匹配 1 / 2 条')).toBeInTheDocument()
  })
})

describe('本机片段回放', () => {
  it('从纪要到有版本的原话只读；过期引用和缺失音轨都不播放',async()=>{
    const api=vi.fn().mockResolvedValueOnce({text:'第一条',revision:1,recording_id:'r-1',can_correct:true}).mockResolvedValueOnce({text:'已变化',revision:2,recording_id:'r-2'}).mockResolvedValueOnce({text:'第三条',revision:1,recording_id:'r-3',audio_unavailable_reason:'原轨尚未封存。'})
    const props={open:true,onOpenChange:vi.fn(),meetingId:'m',expectedRevision:1,isOwner:true,nativeAvailable:true,api,onLocate:vi.fn(),onCorrected:vi.fn()}
    const screenView=render(<TranscriptSourceDialog {...props} segmentId="s1"/>);expect(await screen.findByRole('button',{name:'听这一段'})).toBeTruthy()
    expect(screen.queryByRole('button',{name:'更正原话'})).toBeNull();expect(api).toHaveBeenCalledWith('/live/v2/meetings/m/transcript/s1',{fresh:true})
    screenView.rerender(<TranscriptSourceDialog {...props} segmentId="s2"/>);await screen.findByText(/原话已更正/);expect(screen.queryByRole('button',{name:'听这一段'})).toBeNull()
    screenView.rerender(<TranscriptSourceDialog {...props} segmentId="s3"/>);await screen.findByText('原轨尚未封存。');expect(screen.queryByRole('button',{name:'听这一段'})).toBeNull()
  })
  it('仅为可定位的合轨显示播放按钮，切换后显示缺失原因', async () => {
    const api = vi.fn().mockResolvedValueOnce({
      text: '甲', revision: 1, recording_id: 'merged', playback_via: 'merged_audio',
    }).mockResolvedValueOnce({ text: '乙', revision: 2, recording_id: null,
      audio_unavailable_reason: '无法定位这段录音。' })
    const props = { open: true, onOpenChange: vi.fn(), meetingId: 'm1', isOwner: true,
      nativeAvailable: true, api, onLocate: vi.fn(), onCorrected: vi.fn() }
    const view = render(<TranscriptSourceDialog {...props} segmentId="a" />)
    expect(await screen.findByRole('button', { name: '听这一段' })).toBeInTheDocument()
    view.rerender(<TranscriptSourceDialog {...props} segmentId="b" />)
    expect(await screen.findByText('无法定位这段录音。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '听这一段' })).not.toBeInTheDocument()
  })
})

describe('片段回听请求生命周期', () => {
  const postMessage = vi.fn()
  const bridge = { messageHandlers: { workbench: { postMessage } } }
  const detail = { text: '合成原话', revision: 1, recording_id: 'r1', can_correct: true }

  beforeEach(() => {
    vi.useFakeTimers()
    postMessage.mockClear()
    vi.stubGlobal('webkit', bridge)
  })
  afterEach(() => {
    try {
      cleanup()
    } finally {
      vi.unstubAllGlobals()
      vi.useRealTimers()
    }
  })

  async function openSource() {
    const api = vi.fn().mockResolvedValue(detail)
    const props = {
      open: true, onOpenChange: vi.fn(), meetingId: 'm1', segmentId: 's1',
      isOwner: true, nativeAvailable: true, api, onLocate: vi.fn(), onCorrected: vi.fn(),
    }
    const view = render(<TranscriptSourceDialog {...props} />)
    await act(async () => {})
    return { props, view }
  }

  function play() {
    fireEvent.click(screen.getByRole('button', { name: '听这一段' }))
    return postMessage.mock.lastCall?.[0].requestId
  }

  it('重复点击从头回听，关闭时只停止最近一次请求', async () => {
    const { view, props } = await openSource()
    const first = play()
    const second = play()
    const source = { action: 'playTranscriptSource', meetingId: 'm1', segmentId: 's1', revision: 1 }
    expect(first).toMatch(/^[A-Za-z0-9_.-]{1,128}$/)
    expect(second).toMatch(/^[A-Za-z0-9_.-]{1,128}$/)
    expect(second).not.toBe(first)
    fireEvent.click(screen.getByText('关闭'))
    expect(props.onOpenChange).toHaveBeenCalledWith(false)
    view.rerender(<TranscriptSourceDialog {...props} open={false} />)
    view.unmount()
    expect(postMessage.mock.calls).toEqual([
      [{ ...source, requestId: first }], [{ ...source, requestId: second }],
      [{ action: 'stopTranscriptSource', requestId: second }],
    ])
  })

  it('没有回听或原生桥未收到播放请求时不发送停止', async () => {
    const { view, props } = await openSource()
    await act(async () => view.rerender(<TranscriptSourceDialog {...props} segmentId="s2" />))
    vi.stubGlobal('webkit', undefined)
    play()
    vi.stubGlobal('webkit', bridge)
    view.unmount()
    expect(postMessage).not.toHaveBeenCalled()
  })

  it.each([
    { meetingId: 'm2' }, { segmentId: 's2' }, { expectedRevision: 2 },
  ])('切换原话或引用修订失效时停止旧请求 %j', async (change) => {
    const { view, props } = await openSource()
    const previous = play()
    await act(async () => view.rerender(<TranscriptSourceDialog {...props} {...change} />))
    expect(postMessage).toHaveBeenNthCalledWith(2, { action: 'stopTranscriptSource', requestId: previous })
    if ('expectedRevision' in change) {
      expect(screen.getByText(/原话已更正/)).toBeVisible()
      expect(screen.queryByText('听这一段')).toBeNull()
      view.unmount()
      expect(postMessage).toHaveBeenCalledTimes(2)
    } else {
      const current = play()
      expect(current).not.toBe(previous)
      view.unmount()
      expect(postMessage).toHaveBeenNthCalledWith(4, { action: 'stopTranscriptSource', requestId: current })
    }
  })

  it('保存更正后停止旧版本，定位转写时释放新版本', async () => {
    const { view, props } = await openSource()
    const first = play()
    fireEvent.click(screen.getByText('更正原话'))
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '合成修正' } })
    props.api.mockResolvedValueOnce({ ...detail, text: '合成修正', revision: 2 })
    await act(async () => { fireEvent.click(screen.getByText('保存更正')) })
    expect(props.onCorrected).toHaveBeenCalledOnce()
    expect(postMessage).toHaveBeenNthCalledWith(2, { action: 'stopTranscriptSource', requestId: first })
    const second = play()
    expect(postMessage).toHaveBeenNthCalledWith(3, {
      action: 'playTranscriptSource', meetingId: 'm1', segmentId: 's1', revision: 2, requestId: second,
    })
    fireEvent.click(screen.getByText('定位转写'))
    expect(props.onLocate).toHaveBeenCalledWith('s1')
    expect(props.onOpenChange).toHaveBeenCalledWith(false)
    view.unmount()
    expect(postMessage).toHaveBeenNthCalledWith(4, { action: 'stopTranscriptSource', requestId: second })
  })

  it('旧原话的更正迟到时不覆盖或停止新条目的回听', async () => {
    const { view, props } = await openSource()
    let finish!: (value: typeof detail) => void
    props.api.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    fireEvent.click(screen.getByText('更正原话'))
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '上条更正' } })
    fireEvent.click(screen.getByText('保存更正'))
    await act(async () => view.rerender(<TranscriptSourceDialog {...props} segmentId="s2" />))
    const current = play()
    await act(async () => finish({ ...detail, text: '上条更正', revision: 2 }))
    expect(screen.getByRole('textbox')).toHaveValue('合成原话')
    expect(postMessage).toHaveBeenCalledTimes(1)
    view.unmount()
    expect(postMessage).toHaveBeenNthCalledWith(2, { action: 'stopTranscriptSource', requestId: current })
  })
})

describe('TranscriptPane focus scroll-lock and follow-latest behavior', () => {
  it('scrolls to a focused segment only once across live segment updates, clears focus when re-enabling followLatest, and pauses followLatest on wheel-up', () => {
    const prevCss = globalThis.CSS
    if (!globalThis.CSS || typeof globalThis.CSS.escape !== 'function') {
      ;(globalThis as unknown as { CSS: { escape: (v: string) => string } }).CSS = {
        escape: (v: string) => v.replace(/[^\w-]/g, '\\$&'),
      }
    }
    const scrollIntoViewMock = vi.fn()
    const prevScrollIntoView = Element.prototype.scrollIntoView
    Element.prototype.scrollIntoView = scrollIntoViewMock

    try {
      const meeting: MeetingRecord = { id: 'm-1', title: '例会', state: 'active' }
      const seg1 = { segment_id: 'seg-1', source: 'system', text: '第一段历史发言', revision: 1 }
      const seg2 = { segment_id: 'seg-2', source: 'system', text: '第二段实时发言', revision: 1 }
      const seg3 = { segment_id: 'seg-3', source: 'system', text: '第三段新增发言', revision: 1 }
      const onFollowLatestChange = vi.fn()
      const onClearFocusedSegment = vi.fn()

      const { rerender } = render(
        <TranscriptPane
          meeting={meeting}
          effectiveTheme="light"
          segments={[seg1, seg2]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={false}
          focusedSegmentId="seg-1"
          focusRequestSeq={1}
          selectedQuestionId={null}
          isListening={true}
          onFollowLatestChange={onFollowLatestChange}
          onClearFocusedSegment={onClearFocusedSegment}
          onLoadOlder={vi.fn()}
          onReturnToLatest={vi.fn()}
          onInspectSegment={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddUtterance={vi.fn(async () => {})}
          onOpenQuestionFromComposer={vi.fn()}
        />,
      )

      // Initial focus scrolls once
      expect(scrollIntoViewMock).toHaveBeenCalledTimes(1)

      // New live transcript arrives -> must NOT yank user back to seg-1
      rerender(
        <TranscriptPane
          meeting={meeting}
          effectiveTheme="light"
          segments={[seg1, seg2, seg3]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={false}
          focusedSegmentId="seg-1"
          focusRequestSeq={1}
          selectedQuestionId={null}
          isListening={true}
          onFollowLatestChange={onFollowLatestChange}
          onClearFocusedSegment={onClearFocusedSegment}
          onLoadOlder={vi.fn()}
          onReturnToLatest={vi.fn()}
          onInspectSegment={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddUtterance={vi.fn(async () => {})}
          onOpenQuestionFromComposer={vi.fn()}
        />,
      )
      expect(scrollIntoViewMock).toHaveBeenCalledTimes(1)

      // Re-locating the same segment increments focusRequestSeq -> scrolls once more
      rerender(
        <TranscriptPane
          meeting={meeting}
          effectiveTheme="light"
          segments={[seg1, seg2, seg3]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={false}
          focusedSegmentId="seg-1"
          focusRequestSeq={2}
          selectedQuestionId={null}
          isListening={true}
          onFollowLatestChange={onFollowLatestChange}
          onClearFocusedSegment={onClearFocusedSegment}
          onLoadOlder={vi.fn()}
          onReturnToLatest={vi.fn()}
          onInspectSegment={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddUtterance={vi.fn(async () => {})}
          onOpenQuestionFromComposer={vi.fn()}
        />,
      )
      expect(scrollIntoViewMock).toHaveBeenCalledTimes(2)

      // Checking "跟随最新" clears focusedSegmentId and turns followLatest back on
      fireEvent.click(screen.getByRole('checkbox', { name: '跟随最新' }))
      expect(onClearFocusedSegment).toHaveBeenCalledTimes(1)
      expect(onFollowLatestChange).toHaveBeenCalledWith(true)

      // While followLatest is active, wheeling up pauses followLatest
      rerender(
        <TranscriptPane
          meeting={meeting}
          effectiveTheme="light"
          segments={[seg1, seg2, seg3]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={true}
          focusedSegmentId={null}
          focusRequestSeq={2}
          selectedQuestionId={null}
          isListening={true}
          onFollowLatestChange={onFollowLatestChange}
          onClearFocusedSegment={onClearFocusedSegment}
          onLoadOlder={vi.fn()}
          onReturnToLatest={vi.fn()}
          onInspectSegment={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddUtterance={vi.fn(async () => {})}
          onOpenQuestionFromComposer={vi.fn()}
        />,
      )
      fireEvent.wheel(screen.getByLabelText('会议发言与查证便签'), { deltaY: -120 })
      expect(onFollowLatestChange).toHaveBeenLastCalledWith(false)
    } finally {
      Element.prototype.scrollIntoView = prevScrollIntoView
      if (prevCss !== undefined) {
        globalThis.CSS = prevCss
      }
    }
  })
})

describe('MeetingView inline audio source switching while paused', () => {
  it('shows audio source switcher beside Start Listening when paused, updates source, disables when another meeting records, and hides while listening', () => {
    const onSelectAudioSource = vi.fn()
    const baseMeeting: MeetingRecord = { id: 'm-live-1', title: '产品周例会', state: 'active' }
    const baseProps = {
      snapshot: { meeting: baseMeeting, segments: [], questions: [], documents: [] },
      loading: false,
      effectiveTheme: 'light' as const,
      isOwner: true,
      nativeAvailable: true,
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
      onAddUtterance: vi.fn(async () => {}),
      onOpenQuestionDialog: vi.fn(),
      onOpenPublicQueryDialog: vi.fn(),
      onQuestionAction: vi.fn(async () => {}),
      onMemoryEntryAction: vi.fn(async () => {}),
      onSelectAudioSource,
      onStartListening: vi.fn(),
      onStopListening: vi.fn(),
      onToggleResearchAutomation: vi.fn(async () => {}),
      onRetryCoordinator: vi.fn(async () => {}),
      onDetectionTaskAction: vi.fn(async () => {}),
      onRunDemo: vi.fn(async () => {}),
      onRevokeSpeech: vi.fn(async () => {}),
      onOpenPermissionsDialog: vi.fn(),
      onOpenMeetingInfoDialog: vi.fn(),
      onOpenActivityDialog: vi.fn(),
      onOpenEndMeetingDialog: vi.fn(),
      onOpenSummaryRevisionDialog: vi.fn(),
      onOpenSummaryFeedbackDialog: vi.fn(),
      onOpenMeetingFolder: vi.fn(),
      onOpenAudioSettings: vi.fn(),
      onOpenSettings: vi.fn(),
      onOpenFilePreview: vi.fn(async () => {}),
      onCloseFilePreview: vi.fn(),
      onDownloadTranscript: vi.fn(async () => {}),
      onRetryArchive: vi.fn(async () => {}),
      onRegenerateSummary: vi.fn(async () => {}),
      onMergeAudio: vi.fn(async () => {}),
      onOpenRecording: vi.fn(),
      onRetranscribeRecording: vi.fn(),
      onContinueImport: vi.fn(),
      onRestartImport: vi.fn(),
      onSearchFilterChange: vi.fn(),
      onLoadMoreSearch: vi.fn(),
      onCloseFullSearch: vi.fn(),
    }

    const { rerender } = render(
      <MeetingView
        {...baseProps}
        nativeState={{
          ready: true,
          captureState: 'idle',
          audioSource: 'system',
          canSelectSource: true,
          canStart: true,
        }}
      />,
    )

    const select = screen.getByLabelText('收听音源') as HTMLSelectElement
    expect(select.value).toBe('system')
    expect(select.disabled).toBe(false)

    fireEvent.change(select, { target: { value: 'both' } })
    expect(onSelectAudioSource).toHaveBeenCalledWith('both')

    // Disabled when another meeting is recording (canSelectSource: false)
    rerender(
      <MeetingView
        {...baseProps}
        nativeState={{
          ready: true,
          captureState: 'listening',
          meetingId: 'm-other',
          audioSource: 'system',
          canSelectSource: false,
          canStart: false,
        }}
      />,
    )
    expect((screen.getByLabelText('收听音源') as HTMLSelectElement).disabled).toBe(true)

    // Hidden while this meeting is actively listening
    rerender(
      <MeetingView
        {...baseProps}
        nativeState={{
          ready: true,
          captureState: 'listening',
          meetingId: 'm-live-1',
          audioSource: 'both',
          canSelectSource: false,
          canStart: false,
        }}
      />,
    )
    expect(screen.queryByLabelText('收听音源')).not.toBeInTheDocument()
  })

  it('renders detection task issues, attempts, locate link, retrying state, and filters benign sub-second stop-tail speech gaps', () => {
    const onLocateSegment = vi.fn()
    const onOpenRecording = vi.fn()
    const onMeetingTabChange = vi.fn()
    const baseMeeting: MeetingRecord = {
      id: 'm-live-2',
      title: '评审例会',
      state: 'active',
      recordings: [
        { id: 'ep-1:system', epoch: 'ep-1', source: 'system', state: 'partial', duration_ms: 55181 },
      ],
    }

    render(
      <MeetingView
        snapshot={{
          meeting: baseMeeting,
          segments: [],
          questions: [],
          documents: [],
          speech_gaps: [
            {
              capture_epoch: 'ep-1',
              source: 'system',
              start_ms: 49698,
              end_ms: 55181,
              code: 'speech_finalization_interrupted',
            },
            {
              capture_epoch: 'ep-2',
              source: 'system',
              start_ms: 1094144,
              end_ms: 1094507,
              code: 'speech_finalization_interrupted',
            },
          ],
          detection_tasks: [
            {
              id: 'dt-1',
              kind: 'correction',
              state: 'needs_review',
              attempts: 2,
              issues: [{ field: 'actions.0.public_query', code: 'correction_changed_intent' }],
              source_refs: [{ segment_id: 'seg-99', revision: 2 }],
              question_id: 'q-1',
              question_title: '测试框架搭建方式',
            },
            {
              id: 'dt-2',
              kind: 'correction',
              state: 'pending',
              attempts: 2,
              issues: [],
              source_refs: [],
              question_title: '正在重试的任务',
            },
          ],
        }}
        loading={false}
        effectiveTheme="light"
        isOwner={true}
        nativeAvailable={true}
        nativeState={{ ready: true, captureState: 'idle', audioSource: 'system', canSelectSource: true, canStart: true }}
        layout="b"
        serverOffsetMs={0}
        nowMs={1_765_000_800_000}
        meetingTab="transcript"
        detailTab="answer"
        queueFilter="all"
        selectedQuestionId={null}
        summaryContent={null}
        summaryLoading={false}
        filePreviewKind={null}
        filePreviewContent={null}
        filePreviewLoading={false}
        segments={[]}
        hasMoreOlder={false}
        showingOlderPage={false}
        loadingOlder={false}
        followLatest={true}
        focusedSegmentId={null}
        fullSearchOpen={false}
        searchQuery=""
        searchFilter="all"
        searchResult={null}
        searchLoading={false}
        syncStatus="已同步"
        onMeetingTabChange={onMeetingTabChange}
        onDetailTabChange={vi.fn()}
        onQueueFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onFollowLatestChange={vi.fn()}
        onLoadOlderSegments={vi.fn()}
        onReturnToLatestSegments={vi.fn()}
        onInspectSegment={vi.fn()}
        onLocateSegment={onLocateSegment}
        onAddUtterance={vi.fn(async () => {})}
        onOpenQuestionDialog={vi.fn()}
        onOpenPublicQueryDialog={vi.fn()}
        onQuestionAction={vi.fn(async () => {})}
        onMemoryEntryAction={vi.fn(async () => {})}
        onStartListening={vi.fn()}
        onStopListening={vi.fn()}
        onToggleResearchAutomation={vi.fn(async () => {})}
        onRetryCoordinator={vi.fn(async () => {})}
        onDetectionTaskAction={vi.fn(async () => {})}
        onRunDemo={vi.fn(async () => {})}
        onRevokeSpeech={vi.fn(async () => {})}
        onOpenPermissionsDialog={vi.fn()}
        onOpenMeetingInfoDialog={vi.fn()}
        onOpenActivityDialog={vi.fn()}
        onOpenEndMeetingDialog={vi.fn()}
        onOpenSummaryRevisionDialog={vi.fn()}
        onOpenSummaryFeedbackDialog={vi.fn()}
        onOpenMeetingFolder={vi.fn()}
        onOpenAudioSettings={vi.fn()}
        onOpenSettings={vi.fn()}
        onOpenFilePreview={vi.fn(async () => {})}
        onCloseFilePreview={vi.fn()}
        onDownloadTranscript={vi.fn(async () => {})}
        onRetryArchive={vi.fn(async () => {})}
        onRegenerateSummary={vi.fn(async () => {})}
        onMergeAudio={vi.fn(async () => {})}
        onOpenRecording={onOpenRecording}
        onRetranscribeRecording={vi.fn()}
        onContinueImport={vi.fn()}
        onRestartImport={vi.fn()}
        onSearchFilterChange={vi.fn()}
        onLoadMoreSearch={vi.fn()}
        onCloseFullSearch={vi.fn()}
      />,
    )

    // Benign 0.36s stop-tail gap is filtered out, leaving only the 5.5s gap with real range & recording button
    expect(screen.getByText(/有 1 段音频未能完成实时转写/)).toBeInTheDocument()
    expect(screen.getByText(/00:49 - 00:55（约 5\.5 秒）/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '打开原录音' }))
    expect(onOpenRecording).toHaveBeenCalledWith('ep-1:system')
    fireEvent.click(screen.getByRole('button', { name: '前往「会议文件」查看或重新转写录音' }))
    expect(onMeetingTabChange).toHaveBeenCalledWith('files')

    // Detection task shows translated issue, attempt count, locate link, and retrying badge/disabled button
    expect(screen.getByText('已尝试 2 次')).toBeInTheDocument()
    expect(screen.getByText(/模型改动了原有查证方向，已被保护拦截/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '定位转写' }))
    expect(onLocateSegment).toHaveBeenCalledWith('seg-99')
    const retryingButtons = screen.getAllByRole('button', { name: '重试中…' }) as HTMLButtonElement[]
    expect(retryingButtons[0].disabled).toBe(true)
  })
})

describe('MemorySettingsTab curated hotword promotion', () => {
  it('promotes curated proper nouns to speech.custom_hotwords while hiding learned typos and generic topics', async () => {
    let savedHotwords = ['AgentRuntime']
    const onPromote = vi.fn(async (terms: string[]) => {
      const next = Array.from(new Set([...savedHotwords, ...terms]))
      const addedCount = next.length - savedHotwords.length
      savedHotwords = next
      return { addedCount, totalCount: savedHotwords.length }
    })

    const api = vi.fn(async (path: string) => {
      if (path === '/live/v2/settings/business-memory') {
        return {
          enabled: true,
          entries: [
            {
              id: 'm-learned',
              kind: 'term',
              origin: 'learned',
              status: 'ready',
              subject: '木马',
              key: '定位与接入方式',
              text: '生态模型平台接入',
              aliases: ['木马'],
              version: 1,
            },
            {
              id: 'm-corrected-good',
              kind: 'term',
              origin: 'corrected',
              status: 'ready',
              subject: 'MinerU',
              key: '文档解析项目的能力与部署形态',
              text: '文档解析模型项目',
              aliases: ['MinerU'],
              version: 2,
            },
            {
              id: 'm-corrected-generic',
              kind: 'rule',
              origin: 'corrected',
              status: 'ready',
              subject: '结构层下来',
              key: '先立关键用户主线',
              text: '先确立主线再组织数据',
              aliases: ['关键数据'],
              version: 2,
            },
          ],
          sources: [],
        }
      }
      return { meetings: [] }
    })

    const { rerender } = render(
      <MemorySettingsTab
        api={api as never}
        customHotwords={savedHotwords}
        onPromoteCustomHotwords={onPromote}
        onOpenCustomHotwords={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    fireEvent.click(await screen.findByText('管理学习范围、常驻热词和数据'))
    await waitFor(() => expect(screen.getByText('已精调记忆可加入热词：')).toBeInTheDocument())
    // Curated proper noun "MinerU" is suggested; unedited learned "木马" and generic "结构层下来" are NOT suggested
    const mineruBtn = screen.getByRole('button', { name: 'MinerU' })
    expect(mineruBtn).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '木马' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '结构层下来' })).not.toBeInTheDocument()

    fireEvent.click(mineruBtn)
    await waitFor(() => expect(onPromote).toHaveBeenCalledWith(['MinerU']))

    rerender(
      <MemorySettingsTab
        api={api as never}
        customHotwords={savedHotwords}
        onPromoteCustomHotwords={onPromote}
        onOpenCustomHotwords={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    // Switch to library view and fix "木马" -> "MOMA" inline -> inline promotion chip "+ MOMA" appears immediately
    fireEvent.click(screen.getByRole('button', { name: /查看全部记忆/ }))
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    const subjectInput = screen.getByLabelText('项目或对象')
    fireEvent.change(subjectInput, { target: { value: 'MOMA' } })
    const momaChip = await screen.findByRole('button', { name: 'MOMA' })
    fireEvent.click(momaChip)
    await waitFor(() => expect(onPromote).toHaveBeenCalledWith(['MOMA']))
  })

  it.each([
    { mode: 'legacy', consent: undefined, pausedByUser: undefined },
    { mode: 'manual history', consent: false, pausedByUser: true },
  ])('keeps resume/stop controls after reload for $mode learning', async ({ consent, pausedByUser }) => {
    const actions: Array<{ action: string }> = []
    const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
      if (path === '/live/v2/settings/business-memory/learning' && opts?.method === 'POST') {
        actions.push({ action: String(opts.body?.action || '') })
        return { enabled: true, learning_paused: false, entries: [], sources: [] }
      }
      if (path === '/live/v2/settings/business-memory') {
        return {
          enabled: true,
          learning_paused: true,
          learning_consent: consent,
          entries: [],
          sources: [
            {
              meeting_id: 'm-paused-1',
              paused_by_user: pausedByUser,
              title: 'Q4 架构复盘',
              status: 'paused',
              entry_count: 2,
              updated_at: 1_765_000_200,
            },
            {
              meeting_id: 'm-done-1',
              title: 'Q3 交付评审',
              status: 'completed',
              entry_count: 5,
              updated_at: 1_765_000_100,
            },
            { meeting_id: 'm-stopped', title: '已停止的任务', status: 'failed', error: 'stopped' },
          ],
        }
      }
      return { meetings: [] }
    })

    render(
      <MemorySettingsTab
        api={api as never}
        customHotwords={[]}
        onPromoteCustomHotwords={vi.fn(async () => ({ addedCount: 0, totalCount: 0 }))}
        onOpenCustomHotwords={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    await waitFor(() =>
      expect(screen.getByText('学习已暂停：Q4 架构复盘')).toBeInTheDocument(),
    )
    expect(screen.getByRole('button', { name: '恢复学习队列' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '立即停止' })).toBeInTheDocument()
    expect(screen.getAllByText('已暂停').length).toBeGreaterThan(0)
    expect(screen.queryByText('paused')).not.toBeInTheDocument()
    expect(screen.queryByText('completed')).not.toBeInTheDocument()
    expect(screen.getByText('学习未完成 · 已停止')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '恢复学习队列' }))
    await waitFor(() => expect(actions).toEqual([{ action: 'resume' }]))
    expect(api.mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false)
  })
})


describe('Build 77 exception-path regressions (memory & learning dialogs)', () => {
  it('distinguishes enabling the master switch from submitting historical learning', async () => {
    const before = { enabled: false, recipient: { recipient_id: 'public-fixture' },
      meetings: [{ meeting_id: 'synthetic-1', title: '合成会议' }] }
    const saved = { ...before, enabled: true }
    const api = vi.fn().mockResolvedValueOnce(saved)
    const updated = vi.fn()
    render(<BusinessMemoryConfirmDialog open mode={{ kind: 'enable' }}
      snapshot={before as never} api={api} onClose={vi.fn()} onUpdated={updated} />)
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(updated).toHaveBeenCalledWith(saved, '业务记忆已启用，未提交往期补学。'))
    expect(api).toHaveBeenCalledTimes(1)
    expect(api.mock.calls[0][1].body).toEqual({
      recipient_id: 'public-fixture', enabled: true, artifact_contract: 1,
    })
  })

  it('preserves untouched rights but explicitly sends a withdrawal when the owner unchecks one', async () => {
    const saved = { enabled: true, recipient_match: true, learning_consent: true,
      recipient: { recipient_id: 'public-fixture' }, meetings: [] }
    const api = vi.fn().mockResolvedValue(saved)
    render(<BusinessMemoryConfirmDialog open mode={{ kind: 'enable' }} existingHistory
      snapshot={saved} api={api} onClose={vi.fn()} onUpdated={vi.fn()} />)
    const history = screen.getByRole('checkbox', { name: /往期问答默认/ })
    expect(history).toBeChecked()
    expect(screen.getByRole('checkbox', { name: /今后新完成/ })).toBeChecked()
    fireEvent.click(history)
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(api).toHaveBeenCalledTimes(1))
    expect(api.mock.calls[0][1].body).toEqual({ recipient_id: 'public-fixture', enabled: true,
      artifact_contract: 1, allow_history_questions: false })
  })

  it('does not silently add archive authorization in the standalone backfill dialog', async () => {
    const snapshot = { enabled: true, recipient: { recipient_id: 'public-fixture' },
      meetings: [{ meeting_id: 'synthetic-1', title: '合成会议' }] }
    const api = vi.fn().mockResolvedValueOnce(snapshot)
    render(<BusinessMemoryConfirmDialog open mode={{ kind: 'backfill' }}
      snapshot={snapshot as never} api={api} onClose={vi.fn()} onUpdated={vi.fn()} />)
    expect(screen.getByRole('checkbox', { name: /追加纪要/ })).not.toBeChecked()
    const meeting = screen.getByRole('checkbox', { name: '合成会议' })
    expect(meeting).not.toBeChecked()
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    expect(api).not.toHaveBeenCalled()
    fireEvent.click(meeting)
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(api).toHaveBeenCalledWith('/live/v2/settings/business-memory/backfill', {
      method: 'POST', body: { recipient_id: 'public-fixture', meeting_ids: ['synthetic-1'] },
    }))
  })

  it('drops withdrawn meetings from backfill without dropping a valid choice hidden by the filter', async () => {
    const before = { enabled: true, recipient: { recipient_id: 'public-fixture' },
      meetings: [{ meeting_id: 'kept', title: '保留合成会议' }, { meeting_id: 'removed', title: '已撤销合成会议' }] }
    const after = { ...before, meetings: [before.meetings[0], { ...before.meetings[1], excluded: true }] }
    const api = vi.fn().mockResolvedValue(after)
    const props = { open: true, mode: { kind: 'backfill' } as const, api, onClose: vi.fn(), onUpdated: vi.fn() }
    const view = render(<BusinessMemoryConfirmDialog {...props} snapshot={before as never} />)
    fireEvent.click(screen.getByRole('button', { name: '全选' }))
    fireEvent.change(screen.getByPlaceholderText('筛选往期会议名称…'), { target: { value: '隐藏全部' } })
    view.rerender(<BusinessMemoryConfirmDialog {...props} snapshot={after as never} />)
    view.rerender(<BusinessMemoryConfirmDialog {...props} snapshot={before as never} />)
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(api).toHaveBeenCalledTimes(1))
    expect(api.mock.calls[0][1].body.meeting_ids).toEqual(['kept'])
  })

  it('does not submit stale historical choices when the enable receipt changes eligibility', async () => {
    const before = { enabled: false, recipient: { recipient_id: 'public-fixture' },
      meetings: [{ meeting_id: 'removed', title: '待重核合成会议' }] }
    const changed = { ...before, enabled: true,
      meetings: [{ ...before.meetings[0], requires_source_authorization: true }] }
    const api = vi.fn().mockResolvedValue(changed)
    const updated = vi.fn()
    render(<BusinessMemoryConfirmDialog open mode={{ kind: 'enable' }}
      snapshot={before as never} api={api} onClose={vi.fn()} onUpdated={updated} />)
    fireEvent.click(screen.getByRole('checkbox', { name: '待重核合成会议' }))
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(updated).toHaveBeenCalledOnce())
    expect(api).toHaveBeenCalledTimes(1)
    expect(updated.mock.calls[0][1]).toMatch(/业务记忆已启用.*重新选择/)
  })

  it('does not use historical suggestions or a previous recipient selection as backfill consent', async () => {
    const base = { enabled: true, reauth_candidate_ids: ['synthetic-old'],
      meetings: [{ meeting_id: 'synthetic-old', title: '合成往期会议' }] }
    const first = { ...base, recipient: { recipient_id: 'old-fixture', name: '旧模型' } }
    const next = { ...base, recipient: { recipient_id: 'new-fixture', name: '新模型', base_url: 'https://current.invalid/v1' } }
    const api = vi.fn().mockResolvedValue(next)
    const props = { open: true, mode: { kind: 'enable' } as const, api, onClose: vi.fn(), onUpdated: vi.fn() }
    const view = render(<BusinessMemoryConfirmDialog {...props} snapshot={first as never} />)
    expect(screen.getByRole('checkbox', { name: '合成往期会议' })).not.toBeChecked()
    fireEvent.click(screen.getByRole('checkbox', { name: '合成往期会议' }))
    view.rerender(<BusinessMemoryConfirmDialog {...props} snapshot={next as never} />)
    expect(screen.getByText('https://current.invalid/v1')).toBeVisible()
    expect(screen.getByRole('checkbox', { name: /追加学习纪要/ })).not.toBeChecked()
    expect(screen.getByRole('checkbox', { name: '合成往期会议' })).not.toBeChecked()
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(props.onUpdated).toHaveBeenCalledOnce())
    expect(api).toHaveBeenCalledTimes(1)
    expect(api.mock.calls[0][1].body.recipient_id).toBe('new-fixture')
  })

  it.each([false, true])('shows current-scope restart without replaying anything before confirmation (new grant: %s)', async (newGrant) => {
    const api = vi.fn().mockResolvedValueOnce({
      state: 'outcome_unknown', source_changed: true, restart_required: true, requires_source_authorization: newGrant,
      retry_token: 'b'.repeat(64), recipient_name: '合成当前服务', recipient_interface: 'https://current.invalid',
      uses_archive: !newGrant,
    }).mockResolvedValueOnce({ state: 'done', published: 1 })
    render(<MeetingLearning api={api} meetingId="fixture" />)
    fireEvent.click(await screen.findByRole('button', { name: '核对当前学习范围' }))
    expect(screen.getByText(/从头学习，不使用上次未完成的内容/)).toBeVisible()
    expect(screen.getByText(/current.invalid/)).toBeVisible()
    expect(Boolean(screen.queryByText(/纪要线索、人工修订和查证引文/))).toBe(!newGrant)
    const confirm = screen.getByRole('button', { name: '确认重新学习' })
    expect(confirm).toBeDisabled()
    expect(api).toHaveBeenCalledTimes(1)
    if (newGrant) expect(screen.getByText(/取消排除没有授权发送/)).toBeVisible()
    fireEvent.click(screen.getByRole('checkbox', { name: /我同意/ }))
    fireEvent.click(confirm)
    await screen.findByText(/本轮关联 1 条记忆/)
    expect(api).toHaveBeenLastCalledWith('/live/v2/meetings/fixture/memory-learning/retry',
      expect.objectContaining({ method: 'POST', body: { confirm_resend: true, retry_token: 'b'.repeat(64) } }))
    expect(api).toHaveBeenCalledTimes(2)
  })

  it('does not describe an unrecorded legacy scope as a user exclusion', async () => {
    const api = vi.fn().mockResolvedValue({
      state: 'needs_source_authorization', restart_required: true, requires_source_authorization: true,
      source_authorization_reason: 'legacy_unrecorded', retry_token: 'd'.repeat(64),
      recipient_name: '合成服务', recipient_interface: 'https://current.invalid', uses_archive: false,
    })
    render(<MeetingLearning api={api} meetingId="legacy-fixture" />)
    expect(await screen.findByText(/升级前的学习授权未能核实/)).toBeVisible()
    expect(screen.queryByText(/取消排除/)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '核对当前学习范围' }))
    expect(screen.getByRole('button', { name: '确认重新学习' })).toBeDisabled()
    expect(api).toHaveBeenCalledTimes(1)
  })

  it.each([
    ['definite rejection', new ApiError('不符合补学条件', 409), /未加入补学/],
    ['unknown result', new Error('offline'), /是否加入补学尚未确认/],
  ] as const)('keeps confirmed master permission when backfill has a %s', async (_case, error, copy) => {
    const before = { enabled: false, recipient: { recipient_id: 'public-fixture' },
      meetings: [{ meeting_id: 'synthetic-1', title: '合成会议' }] }
    const saved = { ...before, enabled: true }
    const api = vi.fn().mockResolvedValueOnce(saved).mockRejectedValueOnce(error)
    const updated = vi.fn()
    render(<BusinessMemoryConfirmDialog open mode={{ kind: 'enable' }}
      snapshot={before as never} api={api} onClose={vi.fn()} onUpdated={updated} />)
    fireEvent.click(screen.getByRole('button', { name: '选最近 5 场' }))
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(updated).toHaveBeenCalledTimes(1))
    expect(updated.mock.calls[0][0]).toBe(saved)
    expect(updated.mock.calls[0][1]).toMatch(/^业务记忆已启用/)
    expect(updated.mock.calls[0][1]).toMatch(copy)
    expect(api.mock.calls.map(c => [c[0], c[1].method])).toEqual([
      ['/live/v2/settings/business-memory', 'PUT'], ['/live/v2/settings/business-memory/backfill', 'POST'],
    ])
  })

  it('offers a separate confirmation for a reopened meeting without failed work', async () => {
    const mid = 'reopened-fixture', path = '/live/v2/meetings/' + mid + '/memory-learning'
    const api = vi.fn(async (url: string, opts?: { method?: string; body?: unknown }) => {
      if (url === '/live/v2/settings/business-memory') return { enabled: true, entries: [],
        sources: [{ meeting_id: mid, title: '合成恢复会议', status: 'needs_source_authorization',
          requires_source_authorization: true }] }
      if (url === path) return { state: 'needs_source_authorization', restart_required: true,
        requires_source_authorization: true, previous_completed: true, retry_token: 'c'.repeat(64),
        recipient_name: '当前合成服务', recipient_interface: 'https://gateway.invalid', uses_archive: false }
      if (url === path + '/retry' && opts?.method === 'POST') return { state: 'done', published: 1, previous_completed: true }
      return {}
    })
    render(<MemorySettingsTab api={api as never} customHotwords={[]}
      onPromoteCustomHotwords={vi.fn()} onOpenCustomHotwords={vi.fn()}
      onOpenTranscriptSource={vi.fn()} onOpenSummaryRevision={vi.fn()} />)
    fireEvent.click(await screen.findByText(/学习记录 \(1\)/))
    fireEvent.click(screen.getByRole('button', { name: '核对本场学习授权' }))
    fireEvent.click(await screen.findByRole('button', { name: '核对当前学习范围' }))
    expect(screen.getByText(/仅按本次核对的范围学习/)).toBeVisible()
    expect(screen.getByText(/曾完成旧版学习/)).toBeVisible()
    expect(screen.queryByText(/纪要线索、人工修订和查证引文/)).not.toBeInTheDocument()
    const submit = screen.getByRole('button', { name: '确认重新学习' })
    expect(submit).toBeDisabled()
    expect(api.mock.calls.filter(c => c[1]?.method === 'POST')).toHaveLength(0)
    fireEvent.click(screen.getByRole('checkbox', { name: /我同意授权上述接口/ }))
    fireEvent.click(submit)
    await screen.findByText(/本轮关联 1 条记忆/)
    expect(api.mock.calls.filter(c => c[1]?.method === 'POST').map(c => c[0])).toEqual([path + '/retry'])
  })

  it('offers the settings retry through the same scoped receipt as meeting details', async () => {
    const mid = 'synthetic-1', path = '/live/v2/meetings/' + mid + '/memory-learning'
    const api = vi.fn(async (url: string, opts?: { method?: string; body?: unknown }) => {
      if (url === '/live/v2/settings/business-memory') return { enabled: true, entries: [],
        sources: [{ meeting_id: mid, title: '合成会议', status: 'failed', error: 'outcome_unknown' }] }
      if (url === path) return { state: 'outcome_unknown', retry_token: 'a'.repeat(64),
        recipient_name: '合成服务', recipient_interface: 'https://gateway.invalid', uses_archive: false }
      if (url === path + '/retry' && opts?.method === 'POST') return { state: 'empty' }
      return {}
    })
    render(<MemorySettingsTab api={api as never} customHotwords={[]}
      onPromoteCustomHotwords={vi.fn()} onOpenCustomHotwords={vi.fn()}
      onOpenTranscriptSource={vi.fn()} onOpenSummaryRevision={vi.fn()} />)
    fireEvent.click(await screen.findByText(/学习记录 \(1\)/))
    fireEvent.click(screen.getByRole('button', { name: '查看重试范围' }))
    fireEvent.click(await screen.findByRole('button', { name: '重试本场学习' }))
    const confirm = screen.getByRole('button', { name: '确认重试' })
    expect(confirm).toBeDisabled()
    expect(api.mock.calls.filter(c => c[1]?.method === 'POST')).toHaveLength(0)
    fireEvent.click(screen.getByRole('checkbox', { name: /我同意向上述接口/ }))
    fireEvent.click(confirm)
    await screen.findByText(/本轮未关联记忆/)
    expect(api.mock.calls.filter(c => c[1]?.method === 'POST').map(c => [c[0], c[1]?.body]))
      .toEqual([[path + '/retry', { retry_token: 'a'.repeat(64), confirm_resend: true }]])
  })

  it('hides no-op 继续 button when learning job is auto-paused and guides user to enable auto-learning', async () => {
    const putPayloads: Array<Record<string, unknown>> = []
    let learningPaused = true

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
      if (path === '/live/v2/settings/business-memory' && opts?.method === 'PUT') {
        putPayloads.push(opts.body ?? {})
        learningPaused = Boolean(opts.body?.learning_paused)
        return {
          enabled: Boolean(opts.body?.enabled),
          learning_paused: learningPaused,
          entries: [],
          sources: [
            {
              meeting_id: 'm-auto-paused',
              title: '系统自动暂停会议',
              status: learningPaused ? 'paused' : 'queued',
              paused_by_user: false,
            },
          ],
        }
      }
      if (path === '/live/v2/settings/business-memory') {
        return {
          enabled: true,
          learning_paused: learningPaused,
          entries: [],
          sources: [
            {
              meeting_id: 'm-auto-paused',
              title: '系统自动暂停会议',
              status: learningPaused ? 'paused' : 'queued',
              paused_by_user: false,
            },
          ],
        }
      }
      return { meetings: [] }
    })

    render(
      <MemorySettingsTab
        api={api as never}
        customHotwords={[]}
        onPromoteCustomHotwords={vi.fn(async () => ({ addedCount: 0, totalCount: 0 }))}
        onOpenCustomHotwords={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    await waitFor(() =>
      expect(
        screen.getByText('自动学习已关闭，任务已暂停：系统自动暂停会议'),
      ).toBeInTheDocument(),
    )
    expect(screen.queryByRole('button', { name: '恢复学习队列' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '立即停止' })).toBeInTheDocument()

    const enableAutoBtn = screen.getByRole('button', { name: '开启自动学习' })
    fireEvent.click(enableAutoBtn)
    expect(await screen.findByText('开启业务记忆授权')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(putPayloads).toHaveLength(1))
    expect(putPayloads[0]).toMatchObject({ enabled: true, learn_future: true })
    expect(await screen.findByText('排队中：系统自动暂停会议')).toBeVisible()
  })

  it.each([
    ['empty sources', [], 'https://deepseek.example/v1/tools/asr', true],
    ['changed destination', ['file'], 'https://old.example/v1/tools/asr', true],
    ['exact file scope', ['file'], 'https://deepseek.example/v1/tools/asr', false],
    ['local preference', ['file'], 'https://deepseek.example/v1/tools/asr', true],
    ['other cloud preference', ['file'], 'https://deepseek.example/v1/tools/asr', true],
    ['input switched back', ['file'], 'https://deepseek.example/v1/tools/asr', true],
    ['old settings', ['file'], 'https://deepseek.example/v1/tools/asr', true],
    ['unversioned grant', ['file'], 'https://deepseek.example/v1/tools/asr', true],
    ['switch during authorization', [], 'https://deepseek.example/v1/tools/asr', true],
    ['switch during recording read', ['file'], 'https://deepseek.example/v1/tools/asr', false],
    ['changed digest', ['file'], 'https://deepseek.example/v1/tools/asr', true],
    ['cancel during authorization', [], 'https://deepseek.example/v1/tools/asr', true],
  ] as const)(
    'validates cloud file breakpoint resume consent scope (%s)',
    async (_label, authSources, authDest, requiresReconsent) => {
      const originalFetch = globalThis.fetch
      const previousHash = window.location.hash
      const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__
      const previousNative = window.__ZSJH_NATIVE__
      const previousWebkit = window.webkit

      window.location.hash = '#meeting/m-file-resume'
      window.__ZSJH_WORKBENCH_ACCESS__ = 'fixture-file-resume'
      const fileProvider = _label === 'local preference' ? 'apple_local' : _label === 'other cloud preference' ? 'dashscope' : 'deepseek'
      window.__ZSJH_NATIVE__ = {
        ready: true,
        captureState: 'idle',
        speechFileProvider: fileProvider,
        audioFile: {
          id: 'file-local-1',
          name: 'recorded.m4a',
          durationMS: 180_000,
          bytes: 4096,
          digest: 'digest-abc',
        },
      }
      const nativeCalls: Array<Record<string, unknown>> = []
      window.webkit = {
        messageHandlers: {
          workbench: {
            postMessage: (msg: Record<string, unknown>) => {
              nativeCalls.push(msg)
            },
          },
        },
      }
      const authPuts: Array<Record<string, unknown>> = []

      let releaseAuthorization = () => {}
      const pendingAuthorization = new Promise<void>(resolve => { releaseAuthorization = resolve })
      globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString()
        const json = (payload: unknown) =>
          new Response(JSON.stringify(payload), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        if (url.includes('/live/v2/home')) {
          return json({
            server_time: 1_765_000_000,
            member: { id: 'owner-1', role: 'owner' },
            meetings: [{ id: 'm-file-resume', title: '断点续传校验', state: 'active', input_kind: 'audio_file' }],
            materials: [],
          })
        }
        if (url.includes('/live/v2/settings')) {
          return json({
            revision: 4,
            editable: true,
            speech: {
              live_provider: 'apple_local',
              file_provider: fileProvider,
              providers: {
                deepseek: { destinations: { file: 'https://deepseek.example/v1/tools/asr' } },
              },
            },
          })
        }
        if (url.includes('/live/v2/meetings/m-file-resume/speech-authorization') && init?.method === 'PUT') {
          const body = JSON.parse(String(init.body || '{}')) as Record<string, unknown>
          authPuts.push(body)
          if (_label === 'cancel during authorization' || _label === 'switch during authorization') await pendingAuthorization
          return json({
            state: 'authorized',
            provider: 'deepseek',
            kind: 'file',
            destination: 'https://deepseek.example/v1/tools/asr',
            sources: body.sources,
          })
        }
        if (url.includes('/live/v2/meetings/m-file-resume/snapshot')) {
          return json({
            server_time: 1_765_000_005,
            meeting: {
              id: 'm-file-resume',
              title: '断点续传校验',
              state: 'active',
              data_scope: 'real',
              input_kind: 'audio_file',
              speech_authorization: {
                state: 'authorized',
                provider: 'deepseek',
                kind: 'file',
                destination: authDest,
                settings_revision: _label === 'unversioned grant' ? undefined : _label === 'old settings' ? 3 : 4,
                audio_digest: _label === 'changed digest' ? 'digest-other' : 'digest-abc',
                sources: [...authSources],
              },
              recordings: [
                { id: 'imp-1:file', epoch: 'imp-1', source: 'file', state: 'saved', duration_ms: 180_000 },
              ],
              audio_import: {
                import_id: 'imp-1',
                file_name: 'recorded.m4a',
                state: 'failed',
                provider: 'deepseek',
                processed_ms: 60_000,
                failed_at_ms: 60_000,
                duration_ms: 180_000,
                audio_digest: 'digest-abc',
                error: '网络抖动',
              },
            },
            segments: [],
            questions: [],
            documents: [],
          })
        }
        return json({})
      }) as typeof fetch

      try {
        const { unmount } = render(<App />)
        const resumeBtn = await screen.findByRole('button', { name: '继续导入（从 01:00）' })
        const switchBack = () => act(() => {
          for (const provider of ['apple_local', 'deepseek']) {
            fireEvent(window, new CustomEvent('zsjh-native-state', {
              detail: { ...window.__ZSJH_NATIVE__, speechFileProvider: provider },
            }))
          }
        })
        if (_label === 'input switched back') switchBack()
        fireEvent.click(resumeBtn)

        if (requiresReconsent) {
          expect(nativeCalls.some((c) => c.action === 'resumeAudioImport')).toBe(false)
          expect(await screen.findByText('允许上传音频继续转写？')).toBeInTheDocument()
          expect(screen.getByText(/本次将沿用原任务的云端服务继续转写，不会更改当前偏好/)).toBeInTheDocument()
          expect(screen.getByText('https://deepseek.example/v1/tools/asr')).toBeInTheDocument()
          const confirmBtn = screen.getByRole('button', { name: '允许并继续转写' })
          expect(confirmBtn).toBeDisabled()
          fireEvent.click(screen.getByRole('checkbox', { name: '同意上传选定文件进行转写' }))
          expect(confirmBtn).toBeEnabled()
          fireEvent.click(confirmBtn)
          await waitFor(() => expect(authPuts).toHaveLength(1))
          expect(authPuts[0]).toMatchObject({ provider: 'deepseek', kind: 'file', sources: ['file'], audio_digest: 'digest-abc' })
        } else {
          expect(screen.queryByText('允许上传音频继续转写？')).not.toBeInTheDocument()
          expect(authPuts).toHaveLength(0)
        }

        if (_label === 'switch during authorization') {
          switchBack()
          await act(async () => { releaseAuthorization(); await pendingAuthorization })
          expect(nativeCalls.some(c => c.action === 'useMeetingAudio' || c.action === 'resumeAudioImport')).toBe(false)
          unmount()
          return
        }
        if (_label === 'cancel during authorization') {
          fireEvent.click(screen.getByRole('button', { name: '取消' }))
          fireEvent.click(resumeBtn)
          await act(async () => { releaseAuthorization(); await pendingAuthorization })
          expect(screen.getByText('允许上传音频继续转写？')).toBeInTheDocument()
          expect(nativeCalls.some(c => c.action === 'useMeetingAudio' || c.action === 'resumeAudioImport')).toBe(false)
          unmount()
          return
        }
        await waitFor(() => expect(nativeCalls).toContainEqual(expect.objectContaining({
          action: 'useMeetingAudio', meetingId: 'm-file-resume', fileId: 'imp-1:file', requestId: expect.any(String),
        })))
        const requestId = nativeCalls.find(c => c.action === 'useMeetingAudio')?.requestId
        if (_label === 'switch during recording read') switchBack()
        fireEvent(window, new CustomEvent('zsjh-native-state', {
          detail: { ...window.__ZSJH_NATIVE__, audioSelectionRequestId: 'old-dialog', audioFileError: '旧请求失败' },
        }))
        expect(nativeCalls.some(c => c.action === 'resumeAudioImport')).toBe(false)
        fireEvent(window, new CustomEvent('zsjh-native-state', {
          detail: {
            ...window.__ZSJH_NATIVE__, audioSelectionRequestId: requestId,
            audioFile: { ...window.__ZSJH_NATIVE__?.audioFile, id: 'file-restored' },
          },
        }))
        if (_label === 'switch during recording read') {
          expect(nativeCalls.some(c => c.action === 'resumeAudioImport')).toBe(false)
          unmount()
          return
        }
        await waitFor(() => expect(nativeCalls).toContainEqual({
          action: 'resumeAudioImport', meetingId: 'm-file-resume', fileId: 'file-restored',
        }))
        unmount()
      } finally {
        globalThis.fetch = originalFetch
        window.location.hash = previousHash
        window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
        window.__ZSJH_NATIVE__ = previousNative
        window.webkit = previousWebkit
      }
    },
  )
})
