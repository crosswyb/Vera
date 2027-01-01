import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { App } from '../App'
import { MinutesWorkspace } from '../components/meeting/MinutesWorkspace'
import type { NativeState } from '../lib/types'
import type { Vault, VaultApi } from '../lib/vaultTypes'

vi.mock('../components/liquid-glass/glass-dialog', () => ({
  GlassDialog: ({ open, children }: { open: boolean; children: React.ReactNode }) =>
    open ? <div role="dialog">{children}</div> : null,
  GlassDialogContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDialogTitle: ({ children }: { children: React.ReactNode }) => <h2>{children}</h2>,
  GlassDialogDescription: ({ children }: { children: React.ReactNode }) => <p>{children}</p>,
  GlassDialogFooter: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}))

const original = {
  hash: location.hash,
  access: window.__ZSJH_WORKBENCH_ACCESS__,
  native: window.__ZSJH_NATIVE__,
  webkit: window.webkit,
}

const idleNative: NativeState = {
  ready: true,
  captureState: 'idle',
  canImport: true,
  canSelectSource: true,
  audioSource: 'both',
  modelState: 'installed',
  fileModelState: 'installed',
  qwenModel: { status: 'installed' },
  speechLiveProvider: 'qwen_local',
  speechFileProvider: 'qwen_local',
}

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  location.hash = original.hash
  window.__ZSJH_WORKBENCH_ACCESS__ = original.access
  window.__ZSJH_NATIVE__ = original.native
  window.webkit = original.webkit
})

const modelConsent = {
  recipient_id: 'm'.repeat(64),
  name: '合成模型服务',
  base_url: 'https://model.example.invalid/v1',
}
const searchConsent = {
  recipient_id: 's'.repeat(64),
  name: '合成搜索服务',
  base_url: 'https://search.example.invalid/v1',
}

describe('V2.1 用户操作减半与安全门禁对抗矩阵', () => {
  it('常用模式就绪且为本机转写时，点击「开始会议」一步建会开录；点击「开录前调整」仍打开配置弹窗', async () => {
    vi.useFakeTimers()
    try {
      const nativeCalls: Array<Record<string, unknown>> = []
      const createdPosts: Array<Record<string, unknown>> = []
      let meetings: Array<Record<string, unknown>> = []

      location.hash = '#meetings'
      window.__ZSJH_WORKBENCH_ACCESS__ = 'synthetic-token'
      window.__ZSJH_NATIVE__ = { ...idleNative }
      window.webkit = {
        messageHandlers: {
          workbench: { postMessage: (msg: Record<string, unknown>) => nativeCalls.push(msg) },
        },
      }

      const defaults = {
        configured: true,
        updated_at: 100,
        audio_source: 'both',
        model: true,
        model_recipient: modelConsent.recipient_id,
        model_recipient_changed: false,
        search: true,
        search_recipient: searchConsent.recipient_id,
        search_recipient_changed: false,
        auto_search: true,
        auto_summary: true,
      }

      vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          const url = String(input)
          if (url.endsWith('/live/v2/home')) {
            return Response.json({
              member: { id: 'owner-1', role: 'owner', label: 'Owner' },
              meetings,
              materials: [],
              capabilities: {
                settings_revision: 1,
                model_enabled: true,
                search_enabled: true,
                model_consent: modelConsent,
                search_consent: searchConsent,
                meeting_defaults: defaults,
              },
            })
          }
          if (url.endsWith('/live/v2/settings')) {
            return Response.json({
              revision: 1,
              editable: true,
              meeting_defaults: defaults,
              speech: { live_provider: 'qwen_local', file_provider: 'qwen_local', revision: 1 },
            })
          }
          if (url.includes('/live/v2/readiness')) {
            return Response.json({
              wizard_enabled: true,
              checks_enabled: true,
              new_workspace: false,
              storage_status: 'unchecked',
              output_root: '/tmp/synthetic-meetings',
              progress: { version: 1, step: 'done', mode: 'both', deferred: true },
            })
          }
          if (url.endsWith('/live/v2/meetings') && init?.method === 'POST') {
            const body = JSON.parse(String(init.body))
            createdPosts.push(body)
            const created = {
              id: 'm-direct-1',
              title: body.title,
              state: 'active',
              mode: 'live',
              data_scope: 'real',
              input_kind: 'live',
              created_at: 1_700_000_000,
              updated_at: 1_700_000_000,
              permissions: body.permissions,
            }
            meetings = [created]
            return Response.json(created)
          }
          if (url.includes('/meetings/m-direct-1/snapshot')) {
            return Response.json({
              server_time: 1_700_000_010,
              meeting: meetings[0],
              segments: [],
              transcript_page: { has_more: false, next_before: null, revision_epoch: 0, changes: [], retracted_ids: [] },
              segment_count: 0,
              questions: [],
              documents: [],
              detection_tasks: [],
              automation_progress: {
                processed: 0, pending: 0, pending_characters: 0, strategy: 'live',
                recovering: 0, needs_review: 0, dismissed: 0, complete: true, held_questions: 0,
              },
              activity: [],
              speech_gaps: [],
              counts: { documents: 0 },
              capabilities: { model_enabled: true, search_enabled: true },
              output_directory: '/tmp/synthetic-meetings/m-direct-1',
            })
          }
          return Response.json({})
        }),
      )

      render(<App />)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })

      // Secondary customize button opens StartMeetingDialog without creating a meeting
      const customizeBtns = screen.getAllByRole('button', { name: '开录前调整' })
      expect(customizeBtns.length).toBeGreaterThan(0)
      await act(async () => {
        fireEvent.click(customizeBtns[0])
      })
      expect(screen.getByRole('dialog')).toBeInTheDocument()
      expect(createdPosts).toHaveLength(0)

      // Close dialog, then click primary 开始会议 -> 1-click create & startCapture with zero dialog
      await act(async () => {
        fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: '取消' }))
      })
      expect(screen.queryByRole('dialog')).toBeNull()

      const startBtn = screen.getAllByRole('button', { name: '开始会议' })[0]
      await act(async () => {
        fireEvent.click(startBtn)
        await Promise.resolve()
      })

      expect(screen.queryByRole('dialog')).toBeNull()
      expect(createdPosts).toHaveLength(1)
      expect(createdPosts[0]).toMatchObject({
        data_scope: 'real',
        input_kind: 'live',
        permissions: {
          model: true,
          model_recipient: modelConsent.recipient_id,
          search: true,
          search_recipient: searchConsent.recipient_id,
          auto_search: true,
          auto_summary: true,
        },
      })
      expect(nativeCalls.some((c) => c.action === 'startCapture' && c.meetingId === 'm-direct-1')).toBe(true)
    } finally {
      vi.useRealTimers()
    }
  })

  it.each([
    ['unconfigured', { configured: false }, 'qwen_local'],
    ['cloud_speech_requires_consent', { configured: true }, 'dashscope'],
    ['model_recipient_changed', { configured: true, model_recipient_changed: true }, 'qwen_local'],
    ['first_post_minutes_unconfirmed', {
      configured: true,
      post_minutes: {
        configured: false,
        enabled: false,
        suggested: true,
        changed: false,
        version: 'v1',
        recipient: modelConsent.recipient_id,
        name: modelConsent.name,
        base_url: modelConsent.base_url,
      },
    }, 'qwen_local'],
  ] as const)('当存在 %s 风险边界时绝不静默一步开录，自动回退打开确认弹窗', async (_label, overrideDefaults, liveProvider) => {
    vi.useFakeTimers()
    try {
      const createdPosts: unknown[] = []
      location.hash = '#meetings'
      window.__ZSJH_WORKBENCH_ACCESS__ = 'synthetic-token'
      window.__ZSJH_NATIVE__ = { ...idleNative, speechLiveProvider: liveProvider }
      window.webkit = { messageHandlers: { workbench: { postMessage: () => {} } } }

      const defaults = Object.assign(
        {
          configured: true,
          updated_at: 100,
          audio_source: 'system',
          model: true,
          model_recipient: modelConsent.recipient_id,
          model_recipient_changed: false,
          search: false,
          auto_search: false,
          auto_summary: true,
        },
        overrideDefaults,
      )

      vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          const url = String(input)
          if (url.endsWith('/live/v2/home')) {
            return Response.json({
              member: { id: 'owner-1', role: 'owner' },
              meetings: [],
              materials: [],
              capabilities: {
                settings_revision: 1,
                model_enabled: true,
                model_consent: modelConsent,
                meeting_defaults: defaults,
              },
            })
          }
          if (url.endsWith('/live/v2/settings')) {
            return Response.json({
              revision: 1,
              meeting_defaults: defaults,
              speech: {
                live_provider: liveProvider,
                revision: 1,
                lease_revisions: { dashscope: { live: 1 } },
                providers: { dashscope: { destinations: { live: 'wss://asr.example.invalid/ws' } } },
              },
            })
          }
          if (url.includes('/live/v2/readiness')) {
            return Response.json({
              wizard_enabled: true,
              checks_enabled: true,
              new_workspace: false,
              storage_status: 'unchecked',
              output_root: '/tmp/synthetic-meetings',
              progress: { step: 'done', mode: 'system', deferred: true },
            })
          }
          if (url.endsWith('/live/v2/meetings') && init?.method === 'POST') {
            createdPosts.push(init.body)
            return Response.json({})
          }
          return Response.json({})
        }),
      )

      render(<App />)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })
      await act(async () => {
        fireEvent.click(screen.getAllByRole('button', { name: '开始会议' })[0])
      })
      expect(screen.getByRole('dialog')).toBeInTheDocument()
      expect(createdPosts).toHaveLength(0)
    } finally {
      vi.useRealTimers()
    }
  })

  it('结束后在跟随最新且无选区时自动切到纪要视图；存在选区或已完成导入一步结束时按边界处理', async () => {
    vi.useFakeTimers()
    try {
      let state: 'active' | 'ended' = 'active'
      let inputKind: 'live' | 'audio_file' = 'live'
      let selectedText = ''
      vi.spyOn(window, 'getSelection').mockImplementation(
        () => ({ toString: () => selectedText } as unknown as Selection),
      )

      location.hash = '#meeting/m-end-1'
      window.__ZSJH_WORKBENCH_ACCESS__ = 'synthetic-token'
      window.__ZSJH_NATIVE__ = { ...idleNative }
      window.webkit = { messageHandlers: { workbench: { postMessage: () => {} } } }

      const buildMeeting = () => ({
        id: 'm-end-1',
        title: '合成结束跳转演练',
        state,
        mode: 'live',
        data_scope: 'real',
        input_kind: inputKind,
        ...(inputKind === 'audio_file'
          ? { audio_import: { import_id: 'imp-1', state: 'completed', duration_ms: 5000 } }
          : {}),
        created_at: 1_700_000_000,
        updated_at: 1_700_000_010,
        permissions: {
          model: true,
          model_recipient: modelConsent.recipient_id,
          search: false,
          auto_search: false,
          auto_summary: true,
        },
        summary: {
          state: state === 'ended' ? 'completed' : 'idle',
          generation: 1,
          has_result: state === 'ended',
        },
      })

      vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          const url = String(input)
          if (url.endsWith('/live/v2/home')) {
            return Response.json({
              member: { id: 'owner-1', role: 'owner' },
              meetings: [buildMeeting()],
              materials: [],
              capabilities: { model_enabled: true, minutes_v2: true, model_consent: modelConsent },
            })
          }
          if (url.endsWith('/live/v2/settings')) {
            return Response.json({ revision: 1, speech: { live_provider: 'qwen_local', revision: 1 } })
          }
          if (url.includes('/meetings/m-end-1/controls') && init?.method === 'POST') {
            state = 'ended'
            return Response.json(buildMeeting())
          }
          if (url.includes('/meetings/m-end-1/snapshot')) {
            return Response.json({
              server_time: 1_700_000_020,
              meeting: buildMeeting(),
              segments: [
                {
                  id: 'seg-1',
                  event_seq: 1,
                  type: 'transcript.final',
                  source: 'microphone',
                  text: '合成转写第一句。',
                  revision: 1,
                },
              ],
              transcript_page: { has_more: false, next_before: null, revision_epoch: 0, changes: [], retracted_ids: [] },
              segment_count: 1,
              questions: [],
              documents: [],
              detection_tasks: [],
              automation_progress: {
                processed: 1, pending: 0, pending_characters: 0, strategy: 'live',
                recovering: 0, needs_review: 0, dismissed: 0, complete: true, held_questions: 0,
              },
              activity: [],
              speech_gaps: [],
              counts: { documents: 0 },
              capabilities: { model_enabled: true, minutes_v2: true, model_consent: modelConsent },
              output_directory: '/tmp/synthetic-meetings/m-end-1',
            })
          }
          if (url.includes('/meetings/m-end-1/minutes')) {
            return Response.json({
              enabled: true,
              complete: true,
              revision: 1,
              state: 'ready',
              total: 0,
              items: [],
              draft: { revision: 1, markdown: '# 合成纪要\n\n- 第一条结论', manual: false, stale: false },
            })
          }
          if (url.endsWith('/live/v2/vaults')) {
            return Response.json({ vaults: [], templates: [] })
          }
          if (url.endsWith('/exports')) {
            return Response.json({ items: [], documents: [] })
          }
          return Response.json({})
        }),
      )

      const view = render(<App />)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })

      // 1) Active text selection blocks auto-jumping away from transcript
      selectedText = '合成转写'
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '结束会议' }))
      })
      await act(async () => {
        fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: '确认结束会议' }))
        await Promise.resolve()
      })
      expect(location.hash).not.toContain('view=summary')

      // 2) Completed audio import without selection ends in 1 click (zero dialog) and auto-opens summary tab
      view.unmount()
      state = 'active'
      inputKind = 'audio_file'
      selectedText = ''
      location.hash = '#meeting/m-end-1'
      window.__ZSJH_WORKBENCH_ACCESS__ = 'synthetic-token'
      render(<App />)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50)
      })
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '结束会议' }))
        await Promise.resolve()
      })
      expect(screen.queryByRole('dialog')).toBeNull()
      expect(location.hash).toContain('view=summary')
    } finally {
      vi.useRealTimers()
    }
  })

  it('纪要支持单击段落原位进入编辑（不破坏选字与引用跳转）、组合「保存并存入」及写库受阻后「仅补写笔记库」', async () => {
    vi.useFakeTimers()
    try {
      const privateVault: Vault = {
        id: 'v-priv',
        name: '私人库',
        epoch: 1,
        enabled: true,
        shared: false,
        auto: false,
        outputs: ['minutes'],
        folder: '会议纪要',
        template: 'project',
        quotes: false,
        read_folders: [],
        match_folders: [],
        purposes: [],
      }

      let currentRev = 3
      let currentMarkdown = '# 合成例会\n\n- 周宁下周二前提交复核记录'
      let failVaultPublishOnce = true
      let vaultSavedRev = 0
      const draftPuts: unknown[] = []
      const exportPosts: unknown[] = []
      const onLocate = vi.fn()

      const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
        if (path.includes('/minutes?')) {
          return {
            enabled: true,
            complete: true,
            revision: currentRev,
            state: 'ready',
            total: 1,
            items: [
              {
                id: 'fact-1',
                kind: 'action',
                text: '周宁下周二前提交复核记录',
                status: 'stated',
                source_refs: [
                  {
                    segment_id: 'seg-ref-1',
                    revision: 1,
                    relation: 'direct',
                    quote: '周宁下周二前提交复核记录。',
                    start_ms: 12_000,
                  },
                ],
              },
            ],
            draft: {
              revision: currentRev,
              markdown: currentMarkdown,
              manual: currentRev > 3,
              stale: false,
            },
          }
        }
        if (path.endsWith('/minutes/draft') && opts?.method === 'PUT') {
          draftPuts.push(opts.body)
          currentRev += 1
          currentMarkdown = String(opts.body?.markdown ?? currentMarkdown)
          return { revision: currentRev, file_state: 'verified_saved' }
        }
        if (path === '/live/v2/vaults') {
          return { vaults: [privateVault], templates: [] }
        }
        if (path.endsWith('/exports') && !opts?.method) {
          return {
            items: [],
            documents: [
              vaultSavedRev === currentRev
                ? {
                    vault_id: privateVault.id,
                    id: `art-${vaultSavedRev}`,
                    state: 'current',
                    draft: true,
                    source_revision: vaultSavedRev,
                  }
                : { vault_id: privateVault.id, state: 'not_saved' },
            ],
          }
        }
        if (path.endsWith('/exports') && opts?.method === 'POST') {
          exportPosts.push(opts.body)
          if (opts.body?.mode === 'preview') {
            return {
              receipt: `rcpt-${currentRev}`,
              items: [
                {
                  kind: 'minutes',
                  state: 'preview',
                  path: '会议纪要/合成例会.md',
                  source_revision: currentRev,
                  content: currentMarkdown,
                },
              ],
            }
          }
          if (failVaultPublishOnce) {
            failVaultPublishOnce = false
            throw new Error('磁盘卷暂时只读')
          }
          vaultSavedRev = currentRev
          return {
            complete: true,
            items: [{ kind: 'minutes', state: 'written', id: `art-${currentRev}`, path: '会议纪要/合成例会.md' }],
          }
        }
        return {}
      })

      let selectedText = ''
      vi.spyOn(window, 'getSelection').mockImplementation(
        () => ({ toString: () => selectedText } as unknown as Selection),
      )

      await act(async () => {
        render(<MinutesWorkspace meetingId="m-combo" api={api as VaultApi} native onLocate={onLocate} />)
      })

      // 1) Clicking citation timestamp chip opens quote & locates source WITHOUT entering edit mode
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /查看原话/ }))
      })
      expect(screen.queryByLabelText('编辑纪要正文')).toBeNull()
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '定位原话' }))
      })
      expect(onLocate).toHaveBeenCalledWith('seg-ref-1', 1)

      // 2) Drag-selecting text does NOT enter edit mode
      selectedText = '周宁'
      await act(async () => {
        fireEvent.click(screen.getByRole('listitem'))
      })
      expect(screen.queryByLabelText('编辑纪要正文')).toBeNull()

      // 3) Single-clicking paragraph without selection enters edit mode directly (1st click)
      selectedText = ''
      await act(async () => {
        fireEvent.click(screen.getByRole('listitem'))
      })
      const editor = screen.getByLabelText('编辑纪要正文')
      expect(editor).toBeVisible()
      const comboBtn = screen.getByRole('button', { name: '保存并存入 私人库' })
      expect(comboBtn).toBeDisabled() // unchanged

      await act(async () => {
        fireEvent.change(editor, {
          target: { value: '# 合成例会\n\n- 周宁下周二前提交复核记录与压测台账' },
        })
      })
      expect(comboBtn).toBeEnabled()

      // 4) Clicking 保存并存入 私人库 saves locally once (rev 3 -> 4); first vault publish fails -> shows partial-success recovery banner
      await act(async () => {
        fireEvent.click(comboBtn)
      })
      expect(draftPuts).toHaveLength(1)
      expect(screen.queryByLabelText('编辑纪要正文')).toBeNull()
      expect(screen.getByText(/已保存到本机，尚未存入「私人库」：磁盘卷暂时只读/)).toBeVisible()
      expect(
        screen.getAllByRole('alert').filter((el) => el.textContent?.includes('磁盘卷暂时只读')),
      ).toHaveLength(1)

      // 5) Clicking 仅补写笔记库 retries ONLY Obsidian export for rev 4 without re-saving local prose
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '仅补写笔记库' }))
      })
      expect(draftPuts).toHaveLength(1)
      expect(screen.queryByText(/尚未存入「私人库」/)).toBeNull()
      expect(screen.getByRole('button', { name: '在 Obsidian 打开' })).toBeVisible()
      expect(exportPosts.at(-1)).toMatchObject({
        vault_id: 'v-priv',
        draft_revision: 4,
        mode: 'publish',
        receipt: 'rcpt-4',
      })

      // 6) Once rev 4 is already saved in Obsidian (updating=true), re-editing hides 保存并存入 to prevent silent overwrite
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '编辑' }))
      })
      expect(screen.queryByRole('button', { name: '保存并存入 私人库' })).toBeNull()
      expect(screen.getByRole('button', { name: '保存' })).toBeVisible()
    } finally {
      vi.useRealTimers()
    }
  })

  it('原位编辑边界：点击展开原话卡片内部、按下时已有选区（单击取消选区）均不误入编辑框；组合保存遇手改冲突取消后保留「仅补写笔记库」且仅单条告警', async () => {
    vi.useFakeTimers()
    try {
      let currentRev = 1
      let currentMarkdown = '# 合成例会\n\n- 周宁下周二前提交复核记录'
      const privateVault: Vault = {
        id: 'v-priv-2',
        name: '私人库',
        epoch: 1,
        enabled: true,
        paused: false,
        folder: '会议纪要',
        folders: { minutes: '会议纪要', transcript: '全量转录' },
        shared: false,
        sync_location: false,
        auto: false,
        document_auto: false,
        document_transcript: false,
        independent_transcript: false,
        outputs: ['minutes'],
        read_folders: [],
        match_folders: [],
        purposes: [],
        quotes: false,
        template: 'project',
      }

      const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
        if (path.includes('/minutes?') || (path.endsWith('/minutes') && !opts?.method)) {
          return {
            enabled: true,
            complete: true,
            revision: currentRev,
            state: 'ready',
            total: 1,
            items: [
              {
                id: 'item-1',
                kind: 'action',
                text: '周宁下周二前提交复核记录',
                status: 'stated',
                source_refs: [
                  {
                    segment_id: 'seg-1',
                    revision: 1,
                    relation: 'direct',
                    quote: '周宁下周二前把复核记录交上来。',
                    start_ms: 12000,
                  },
                ],
              },
            ],
            draft: {
              revision: currentRev,
              markdown: currentMarkdown,
              manual: true,
              stale: false,
            },
          }
        }
        if (path.endsWith('/minutes/draft') && opts?.method === 'PUT') {
          currentRev += 1
          currentMarkdown = String(opts.body?.markdown || currentMarkdown).trim()
          return { revision: currentRev, file_state: 'saved' }
        }
        if (path === '/live/v2/vaults') {
          return { vaults: [privateVault], templates: [] }
        }
        if (path.endsWith('/exports') && !opts?.method) {
          return {
            items: [],
            documents: [{ vault_id: privateVault.id, state: 'not_saved' }],
          }
        }
        if (path.endsWith('/exports') && opts?.method === 'POST') {
          if (opts.body?.mode === 'preview') {
            return {
              receipt: `rcpt-conflict-${currentRev}`,
              items: [
                {
                  kind: 'minutes',
                  state: 'preview',
                  edited: true,
                  previous_path: '会议纪要/旧版手改.md',
                  path: '会议纪要/合成例会-2.md',
                  source_revision: currentRev,
                  content: currentMarkdown,
                },
              ],
            }
          }
          return {
            complete: true,
            items: [{ kind: 'minutes', state: 'written', id: `art-${currentRev}`, path: '会议纪要/合成例会-2.md' }],
          }
        }
        return { items: [], notes: [], actions: [] }
      })

      let selectedText = ''
      vi.spyOn(window, 'getSelection').mockImplementation(
        () => ({ toString: () => selectedText } as unknown as Selection),
      )

      await act(async () => {
        render(<MinutesWorkspace meetingId="m-edge" api={api as VaultApi} native onLocate={vi.fn()} />)
      })

      // 1) Open quote card and click inside the quote card text -> stays in read mode
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /查看原话/ }))
      })
      const quoteCard = document.querySelector('[data-minutes-quote-card]') as HTMLElement
      expect(quoteCard).toBeTruthy()
      await act(async () => {
        fireEvent.mouseDown(quoteCard)
        fireEvent.click(quoteCard)
      })
      expect(screen.queryByLabelText('编辑纪要正文')).toBeNull()

      // 2) Selection existed on mousedown, cleared by browser before click -> stays in read mode
      const li = screen.getByRole('listitem')
      selectedText = '复核记录'
      fireEvent.mouseDown(li)
      selectedText = ''
      await act(async () => {
        fireEvent.click(li)
      })
      expect(screen.queryByLabelText('编辑纪要正文')).toBeNull()

      // 3) Clean single click enters edit mode; combo save hits edited conflict on disk -> opens conflict sheet
      fireEvent.mouseDown(li)
      await act(async () => {
        fireEvent.click(li)
      })
      const editor = screen.getByLabelText('编辑纪要正文')
      await act(async () => {
        fireEvent.change(editor, { target: { value: '# 合成例会\n\n- 周宁下周二前提交复核记录（终版）' } })
      })
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '保存并存入 私人库' }))
      })
      expect(screen.getByText('笔记库中已有修改')).toBeVisible()

      // Cancel conflict sheet -> preserves partial-success recovery banner with strictly 1 alert on screen
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '取消' }))
      })
      expect(screen.getByText(/已保存到本机，尚未存入「私人库」/)).toBeVisible()
      expect(
        screen.getAllByRole('alert').filter((el) => el.textContent?.includes('尚未确认写入')),
      ).toHaveLength(1)
      expect(screen.getByRole('button', { name: '仅补写笔记库' })).toBeVisible()

      // 4) Entering edit mode and clicking 取消 must NOT replay autoWriteReq or reopen conflict sheet
      const apiCallCountBeforeEditCancel = api.mock.calls.filter(
        (c) => String(c[0]).endsWith('/exports') && c[1]?.method === 'POST',
      ).length
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '编辑' }))
      })
      expect(screen.getByLabelText('编辑纪要正文')).toBeVisible()
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '取消' }))
      })
      const apiCallCountAfterEditCancel = api.mock.calls.filter(
        (c) => String(c[0]).endsWith('/exports') && c[1]?.method === 'POST',
      ).length
      expect(apiCallCountAfterEditCancel).toBe(apiCallCountBeforeEditCancel)
      expect(screen.queryByText('笔记库中已有修改')).toBeNull()
      expect(screen.getByText(/已保存到本机，尚未存入「私人库」/)).toBeVisible()

      // 5) Manually clicking top-bar 存入 Obsidian -> 另存新版 syncs the current revision AND clears the stale recovery banner
      let vaultSyncedRev = 0
      api.mockImplementation(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
        if (path.includes('/minutes?') || (path.endsWith('/minutes') && !opts?.method)) {
          return {
            enabled: true,
            complete: true,
            revision: currentRev,
            state: 'ready',
            total: 1,
            items: [],
            draft: { revision: currentRev, markdown: currentMarkdown, manual: true, stale: false },
          }
        }
        if (path === '/live/v2/vaults') return { vaults: [privateVault], templates: [] }
        if (path.endsWith('/exports') && !opts?.method) {
          return {
            items: [],
            documents: [
              vaultSyncedRev === currentRev
                ? {
                    vault_id: privateVault.id,
                    id: `art-${currentRev}`,
                    state: 'current',
                    draft: true,
                    source_revision: currentRev,
                  }
                : { vault_id: privateVault.id, state: 'not_saved' },
            ],
          }
        }
        if (path.endsWith('/exports') && opts?.method === 'POST') {
          if (opts.body?.mode === 'preview') {
            return {
              receipt: `rcpt-manual-${currentRev}`,
              items: [
                {
                  kind: 'minutes',
                  state: 'preview',
                  edited: true,
                  previous_path: '会议纪要/旧版手改.md',
                  path: '会议纪要/合成例会-2.md',
                  source_revision: currentRev,
                  content: currentMarkdown,
                },
              ],
            }
          }
          vaultSyncedRev = currentRev
          return {
            complete: true,
            items: [{ kind: 'minutes', state: 'written', id: `art-${currentRev}`, path: '会议纪要/合成例会-2.md' }],
          }
        }
        return { items: [], notes: [], actions: [] }
      })

      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '存入 Obsidian' }))
      })
      expect(screen.getByText('笔记库中已有修改')).toBeVisible()
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '另存新版' }))
      })
      expect(screen.getByRole('button', { name: '在 Obsidian 打开' })).toBeVisible()
      expect(screen.queryByText(/尚未存入「私人库」/)).toBeNull()
      expect(screen.queryByRole('button', { name: '仅补写笔记库' })).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it('桌面 readiness 未就绪时回退开会配置弹窗；侧栏收起态仍保留「开录前调整」入口；两步结束弹窗抢焦前若输入框聚焦则不抢切纪要', async () => {
    vi.useFakeTimers()
    try {
      const createdPosts: Array<Record<string, unknown>> = []
      let readinessOk = false
      let meetingState: 'active' | 'ended' = 'active'

      location.hash = '#meetings'
      window.__ZSJH_WORKBENCH_ACCESS__ = 'synthetic-token'
      window.__ZSJH_NATIVE__ = { ...idleNative }
      window.webkit = {
        messageHandlers: {
          workbench: { postMessage: vi.fn() },
        },
      }

      const defaults = {
        configured: true,
        updated_at: 100,
        audio_source: 'both',
        model: true,
        model_recipient: modelConsent.recipient_id,
        model_recipient_changed: false,
        search: false,
        search_recipient_changed: false,
        auto_search: false,
        auto_summary: true,
      }

      vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          const url = String(input)
          if (url.endsWith('/live/v2/home')) {
            return Response.json({
              member: { id: 'owner-1', role: 'owner', label: 'Owner' },
              meetings: [
                {
                  id: 'm-live-focus',
                  title: '合成焦点保护会',
                  state: meetingState,
                  mode: 'live',
                  data_scope: 'real',
                  input_kind: 'live',
                  created_at: 1_700_000_000,
                  updated_at: 1_700_000_100,
                  permissions: {
                    model: true,
                    model_recipient: modelConsent.recipient_id,
                    search: false,
                    auto_search: false,
                    auto_summary: true,
                  },
                },
              ],
              materials: [],
              capabilities: {
                settings_revision: 1,
                model_enabled: true,
                search_enabled: false,
                model_consent: modelConsent,
                meeting_defaults: defaults,
              },
            })
          }
          if (url.endsWith('/live/v2/settings')) {
            return Response.json({
              revision: 1,
              editable: true,
              meeting_defaults: defaults,
              speech: { live_provider: 'qwen_local', file_provider: 'qwen_local', revision: 1 },
            })
          }
          if (url.includes('/live/v2/readiness')) {
            if (!readinessOk) return new Response('unavailable', { status: 503 })
            return Response.json({
              wizard_enabled: true,
              checks_enabled: true,
              new_workspace: false,
              storage_status: 'unchecked',
              output_root: '/tmp/synthetic-meetings',
              progress: { version: 1, step: 'done', mode: 'both', deferred: true },
            })
          }
          if (url.includes('/live/v2/meetings/m-live-focus/snapshot')) {
            return Response.json({
              server_time: 1_700_000_120,
              meeting: {
                id: 'm-live-focus',
                title: '合成焦点保护会',
                state: meetingState,
                mode: 'live',
                data_scope: 'real',
                input_kind: 'live',
                created_at: 1_700_000_000,
                updated_at: 1_700_000_100,
                permissions: {
                  model: true,
                  model_recipient: modelConsent.recipient_id,
                  search: false,
                  auto_search: false,
                  auto_summary: true,
                },
                summary: {
                  state: meetingState === 'ended' ? 'completed' : 'idle',
                  generation: 1,
                  has_result: meetingState === 'ended',
                },
              },
              segments: [
                {
                  id: 's-1',
                  event_seq: 1,
                  type: 'transcript.final',
                  source: 'microphone',
                  text: '测试发言',
                  revision: 1,
                },
              ],
              transcript_page: {
                has_more: false,
                next_before: null,
                revision_epoch: 0,
                changes: [],
                retracted_ids: [],
              },
              segment_count: 1,
              questions: [],
              documents: [],
              detection_tasks: [],
              automation_progress: {
                processed: 1,
                pending: 0,
                pending_characters: 0,
                strategy: 'live',
                recovering: 0,
                needs_review: 0,
                dismissed: 0,
                complete: true,
                held_questions: 0,
              },
              activity: [],
              speech_gaps: [],
              counts: { documents: 0 },
              capabilities: { model_enabled: true, minutes_v2: true, model_consent: modelConsent },
              output_directory: '/tmp/synthetic-meetings/m-live-focus',
            })
          }
          if (url.includes('/live/v2/meetings/m-live-focus/controls') && init?.method === 'POST') {
            meetingState = 'ended'
            return Response.json({ id: 'm-live-focus', state: 'ended' })
          }
          if (url.endsWith('/live/v2/meetings') && init?.method === 'POST') {
            createdPosts.push(JSON.parse(String(init.body)))
            return Response.json({ id: 'm-unexpected', state: 'active' })
          }
          return Response.json({})
        }),
      )

      // 1) When readiness failed (503) AND active meeting exists (or even if idle), directStartPlan is null -> opens dialog
      meetingState = 'ended'
      await act(async () => {
        render(<App />)
      })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(150)
      })
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '开始会议' }))
      })
      expect(createdPosts).toHaveLength(0)
      expect(screen.getByRole('dialog')).toBeVisible()
      cleanup()

      // 2) Once readiness is healthy, collapsed sidebar still renders 开录前调整 button
      readinessOk = true
      localStorage.setItem('vera_sidebar_collapsed', 'true')
      window.__ZSJH_WORKBENCH_ACCESS__ = 'synthetic-token'
      await act(async () => {
        render(<App />)
      })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(150)
      })
      expect(screen.getByRole('button', { name: '开录前调整' })).toBeVisible()
      localStorage.removeItem('vera_sidebar_collapsed')
      cleanup()

      // 3) Two-step live meeting End while an input/selection was active BEFORE EndMeetingDialog steals focus -> stays on transcript
      meetingState = 'active'
      location.hash = '#meeting/m-live-focus?view=transcript'
      window.__ZSJH_WORKBENCH_ACCESS__ = 'synthetic-token'
      await act(async () => {
        render(<App />)
      })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(200)
      })
      let selectedBeforeDialog = '选中的转写原话'
      vi.spyOn(window, 'getSelection').mockImplementation(
        () => ({ toString: () => selectedBeforeDialog } as unknown as Selection),
      )
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '结束会议' }))
      })
      // Simulate dialog focus clearing selection before user clicks 确认结束会议
      selectedBeforeDialog = ''
      const dialog = screen.getByRole('dialog')
      await act(async () => {
        fireEvent.click(within(dialog).getByRole('button', { name: /结束会议/ }))
      })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(200)
      })
      expect(location.hash).not.toContain('view=summary')
    } finally {
      localStorage.removeItem('vera_sidebar_collapsed')
      vi.useRealTimers()
    }
  })
})
