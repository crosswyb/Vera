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
              wizard_enabled: false,
              new_workspace: false,
              storage_status: 'unchecked',
              output_root: '/tmp/synthetic-meetings',
              progress: { step: 'done', mode: 'both', deferred: true },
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
              wizard_enabled: false,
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
    } finally {
      vi.useRealTimers()
    }
  })
})
