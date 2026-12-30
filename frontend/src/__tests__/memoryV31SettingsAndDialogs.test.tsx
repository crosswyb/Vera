import type { ReactNode } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemorySettingsTab } from '../components/settings/MemorySettingsTab'
import { formatIssueScopeLabel } from '../components/settings/memory/memoryHelpers'
import { SettingsView } from '../components/settings/SettingsView'
import { ImportAudioDialog, StartMeetingDialog } from '../components/dialogs/MeetingDialogs'
import type { NativeState, ServiceSettingsResponse } from '../lib/types'
import type { BusinessMemoryIssuesResponse } from '../lib/memoryV31Types'

vi.mock('../components/liquid-glass', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../components/liquid-glass')>()),
  GlassStyles: () => null,
  GlassLayer: () => null,
  GlassButton: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => <button {...props}>{children}</button>,
  GlassTabs: ({ options, value, onValueChange, 'aria-label': ariaLabel }: {
    options: Array<{ value: string; label: string }>; value: string; onValueChange: (v: string) => void; 'aria-label'?: string
  }) => (
    <div role="tablist" aria-label={ariaLabel}>
      {options.map((o) => (
        <button key={o.value} role="tab" aria-selected={o.value === value} onClick={() => onValueChange(o.value)}>{o.label}</button>
      ))}
    </div>
  ),
}))

vi.mock('../components/liquid-glass/glass-dialog', () => ({
  GlassDialog: ({ open, children }: { open: boolean; children: ReactNode }) => (open ? <div role="dialog">{children}</div> : null),
  GlassDialogContent: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  GlassDialogTitle: ({ children }: { children: ReactNode }) => <h2>{children}</h2>,
  GlassDialogDescription: ({ children }: { children: ReactNode }) => <p>{children}</p>,
}))

afterEach(cleanup)

const REC_ID = 'a'.repeat(64)

function buildIssuesFixture(overrides: Partial<BusinessMemoryIssuesResponse> = {}): BusinessMemoryIssuesResponse {
  return {
    consent_mode: 'enabled',
    cross_meeting_assist: true,
    capabilities: {
      in_meeting_local: true,
      in_meeting_model: true,
      live_reminder: true,
      post_meeting_extract: true,
      post_meeting_delta: true,
      history_catalog: true,
      local_timeline: true,
      ask_evolution: true,
      pause_new_learning: false,
    },
    recipient_identity: {
      recipient_id: REC_ID,
      name: '合成推理服务',
      interface: 'https://model.example.invalid/v1',
    },
    groups: [
      {
        initiative_id: 'init-star',
        initiative: '星桥项目',
        issue_count: 1,
        issues: [
          {
            issue_id: 'iss-star-srv',
            subject: '生产环境服务器',
            aspect_key: 'equipment_quantity',
            scope: '生产环境',
            status: 'active',
            status_label: '现行有效',
            source_invalidated: false,
            pinned: false,
            current_summary: '当前定为三台，保留扩容位。',
            owner_note: '初版已与负责人核对',
            auto_expand_history: false,
            matched_version_ids: [],
            timeline: [
              {
                id: 'fact-v4',
                version_id: 'fact-v4',
                version: 4,
                date: '2026-12-05',
                status: 'progress',
                status_label: '进度同步',
                text: '三台已到货，部署完成情况待确认。',
                time_trusted: true,
                quotes: [{ meeting_id: 'm-6', segment_id: 's-61', quote: '三台机器已经到货。' }],
              },
              {
                id: 'fact-v3',
                version_id: 'fact-v3',
                version: 3,
                date: '2026-11-25',
                status: 'active',
                status_label: '现行',
                text: '两台改三台，保留扩容位。',
                time_trusted: true,
                quotes: [{ meeting_id: 'm-5', segment_id: 's-51', quote: '最终改三台并留扩容位。' }],
              },
              {
                id: 'fact-v2',
                version_id: 'fact-v2',
                version: 2,
                date: '2026-11-20',
                status: 'proposed',
                status_label: '仅提议',
                text: '曾提议四台，未见批准。',
                time_trusted: true,
                quotes: [{ meeting_id: 'm-4', segment_id: 's-41', quote: '有人提议上四台。' }],
              },
              {
                id: 'fact-v1',
                version_id: 'fact-v1',
                version: 1,
                date: '2026-11-08',
                status: 'superseded',
                status_label: '已替代',
                text: '首期先按两台排期。',
                time_trusted: false,
                quotes: [{ meeting_id: 'm-2', segment_id: 's-21', quote: '一开始打算先按两台做。' }],
              },
            ],
          },
        ],
      },
    ],
    recovery_items: [],
    cleanups: [],
    ...overrides,
  }
}

async function flushMicrotasks() {
  await act(async () => {
    await Promise.resolve()
    await Promise.resolve()
  })
}

describe('V3.1 MemorySettingsTab: F7 opt-in, M31 capabilities, timeline, search, edit, revoke, forget & recovery', () => {
  it('renders F7 unified opt-in card without secrets, inspects recipient example modal, supports keep-old & enable, and toggles M31 capabilities', async () => {
    vi.useFakeTimers()
    try {
      const puts: Array<Record<string, unknown>> = []
      let consentMode: 'legacy' | 'enabled' = 'legacy'
      let keepOld = false
      let caps = {
        in_meeting_local: true,
        in_meeting_model: true,
        live_reminder: true,
        post_meeting_extract: true,
        post_meeting_delta: true,
        history_catalog: true,
        local_timeline: true,
        ask_evolution: true,
        pause_new_learning: false,
      }

      const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
        if (path === '/live/v2/settings/business-memory' && opts?.method === 'PUT') {
          const body = opts.body ?? {}
          puts.push(body)
          if (body.cross_meeting_assist === true) {
            consentMode = 'enabled'
            keepOld = false
          }
          if (body.keep_legacy_scope === true) {
            keepOld = true
          }
          if (body.capabilities && typeof body.capabilities === 'object') {
            caps = { ...caps, ...(body.capabilities as typeof caps) }
          }
          return {
            enabled: Boolean(body.enabled),
            cross_meeting_assist: consentMode === 'enabled',
            consent_mode: consentMode,
            optin_dismissed_keep_old: keepOld,
            capabilities: caps,
            recipient_identity: { recipient_id: REC_ID, name: '合成文字模型', interface: 'https://api.example.invalid/v1', api_key: 'YOUR_SYNTHETIC_SECRET_VALUE' },
            entries: [],
            sources: [],
          }
        }
        if (path === '/live/v2/settings/business-memory') {
          return {
            enabled: consentMode === 'enabled',
            cross_meeting_assist: consentMode === 'enabled',
            consent_mode: consentMode,
            optin_dismissed_keep_old: keepOld,
            capabilities: caps,
            recipient_identity: { recipient_id: REC_ID, name: '合成文字模型', interface: 'https://api.example.invalid/v1', api_key: 'YOUR_SYNTHETIC_SECRET_VALUE' },
            entries: [],
            sources: [],
          }
        }
        if (path.startsWith('/live/v2/settings/business-memory/issues')) {
          return buildIssuesFixture({
            consent_mode: consentMode,
            cross_meeting_assist: consentMode === 'enabled',
            optin_dismissed_keep_old: keepOld,
            capabilities: caps,
            recipient_identity: { recipient_id: REC_ID, name: '合成文字模型', interface: 'https://api.example.invalid/v1' },
          })
        }
        if (path === '/live/v2/business-memory/cleanups') return { cleanups: [] }
        if (path === '/live/v2/settings/memory/history') return { meetings: [] }
        return {}
      })

      render(
        <MemorySettingsTab
          api={api as never}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
        />,
      )
      await flushMicrotasks()

      expect(screen.getByText('让 Vera 帮你接上以前的讨论')).toBeInTheDocument()
      expect(screen.getAllByText(/合成文字模型/).length).toBeGreaterThanOrEqual(1)
      expect(screen.getAllByText(/https:\/\/api\.example\.invalid\/v1/).length).toBeGreaterThanOrEqual(1)
      expect(screen.queryByText(/YOUR_SYNTHETIC_SECRET_VALUE/)).not.toBeInTheDocument()
      // No internal enum IDs exposed in visible text
      expect(screen.queryByText('equipment_quantity')).not.toBeInTheDocument()
      expect(screen.queryByText('iss-star-srv')).not.toBeInTheDocument()

      // Inspect recipient & minimized example modal; closing completely unmounts it
      const inspectBtn = screen.getByRole('button', { name: '查看接收方与示例' })
      fireEvent.click(inspectBtn)
      expect(screen.getByRole('dialog')).toBeInTheDocument()
      expect(screen.getByText('接收方与最小发送载荷示例')).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: '知道了' }))
      await flushMicrotasks()
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()

      // Keep legacy scope first -> collapses card -> reopen -> enable unified cross-meeting assist
      fireEvent.click(screen.getByRole('button', { name: '沿用原有范围' }))
      await flushMicrotasks()
      expect(puts[0]).toMatchObject({ recipient_id: REC_ID, keep_legacy_scope: true })
      expect(screen.getByRole('button', { name: '查看并启用跨会辅助' })).toBeInTheDocument()

      fireEvent.click(screen.getByRole('button', { name: '查看并启用跨会辅助' }))
      fireEvent.click(screen.getByRole('button', { name: '启用跨会辅助' }))
      await flushMicrotasks()
      expect(puts[1]).toEqual({
        recipient_id: REC_ID,
        enabled: true,
        artifact_contract: 1,
        cross_meeting_assist: true,
        keep_legacy_scope: false,
      })

      // Expand advanced management and toggle M31 sub-capability switches
      fireEvent.click(screen.getByText('管理学习范围、常驻热词和数据'))
      const liveSwitch = screen.getByRole('switch', { name: '会中差异提醒' })
      expect(liveSwitch).toHaveAttribute('aria-checked', 'true')
      fireEvent.click(liveSwitch)
      await flushMicrotasks()
      expect(puts[2]).toMatchObject({
        recipient_id: REC_ID,
        enabled: true,
        cross_meeting_assist: true,
        capabilities: { live_reminder: false },
      })
    } finally {
      vi.useRealTimers()
    }
  })

  it('auto-expands matched older timeline rows on search, distinguishes pending vs empty hints, and strictly prioritizes source_invalidated', async () => {
    vi.useFakeTimers()
    try {
      const queries: string[] = []
      const onOpenTranscriptSource = vi.fn()
      const api = vi.fn(async (path: string) => {
        if (path === '/live/v2/settings/business-memory') return { enabled: true, cross_meeting_assist: true, consent_mode: 'enabled', entries: [], sources: [] }
        if (path === '/live/v2/business-memory/cleanups') return { cleanups: [] }
        if (path === '/live/v2/settings/memory/history') return { meetings: [] }
        if (path.startsWith('/live/v2/settings/business-memory/issues')) {
          const url = new URL(path, 'http://localhost')
          const q = url.searchParams.get('q') || ''
          queries.push(q)
          if (q === '两台') {
            const base = buildIssuesFixture()
            base.groups[0].issues[0].auto_expand_history = true
            base.groups[0].issues[0].matched_version_ids = ['fact-v1']
            return base
          }
          if (q === '待整理词') {
            return { ...buildIssuesFixture({ groups: [] }), has_pending_background_jobs: true, empty_hint: '暂未找到，有些记录还在后台整理' }
          }
          if (q === '失效事项') {
            return buildIssuesFixture({
              groups: [{
                initiative_id: 'init-inv',
                initiative: '青杉项目',
                issue_count: 1,
                issues: [{
                  issue_id: 'iss-inv',
                  subject: '交验口径',
                  status: 'active',
                  status_label: '现行有效',
                  source_invalidated: true,
                  current_summary: '绝不能展示的失效正文',
                  timeline: [{
                    id: 'fact-inv-1',
                    version_id: 'fact-inv-1',
                    version: 1,
                    date: '2026-11-10',
                    status: 'active',
                    status_label: '现行',
                    source_invalidated: true,
                    text: '绝不能展示的旧版本正文',
                    quotes: [{ meeting_id: 'm-del', segment_id: 's-del', source_deleted: true }],
                  }],
                }],
              }],
            })
          }
          return buildIssuesFixture()
        }
        return {}
      })

      render(
        <MemorySettingsTab
          api={api as never}
          onOpenTranscriptSource={onOpenTranscriptSource}
          onOpenSummaryRevision={vi.fn()}
        />,
      )
      await flushMicrotasks()

      // Default shows 3 rows and collapse button for 4th row
      expect(screen.getByRole('button', { name: '展开更早的 1 条记录' })).toBeInTheDocument()
      expect(screen.queryByText('首期先按两台排期。')).not.toBeInTheDocument()

      // Search hitting 4th (older) row auto-expands & highlights it
      const searchBox = screen.getByLabelText('搜索项目、事项、历史版本或原话')
      fireEvent.change(searchBox, { target: { value: '两台' } })
      await flushMicrotasks()
      expect(queries).toContain('两台')
      expect(document.querySelector('[data-timeline-row="fact-v1"]')).toHaveAttribute('data-search-hit', 'true')

      // Pending background job empty hint
      fireEvent.change(searchBox, { target: { value: '待整理词' } })
      await flushMicrotasks()
      expect(screen.getByText('暂未找到，有些记录还在后台整理')).toBeInTheDocument()

      // source_invalidated strictly overrides active/superseded/revoked & hides stale prose + dead jumps
      fireEvent.change(searchBox, { target: { value: '失效事项' } })
      await flushMicrotasks()
      expect(screen.getAllByText('依据失效 · 当前无法确认').length).toBeGreaterThanOrEqual(2)
      expect(screen.queryByText('现行有效')).not.toBeInTheDocument()
      expect(screen.queryByText('绝不能展示的失效正文')).not.toBeInTheDocument()
      expect(screen.queryByText('绝不能展示的旧版本正文')).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: '看原话' })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: '看依据' })).not.toBeInTheDocument()
      expect(screen.getByText('来源已失效')).toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

  it('supports prefilled in-place edit (separate owner_note), revoke, forget with unverified cleaning -> verified cleaned polling, and categorized recovery', async () => {
    vi.useFakeTimers()
    try {
      const corrections: Array<Record<string, unknown>> = []
      const recoverCalls: Array<{ jobId: string; body: Record<string, unknown> }> = []
      let cleanupState: 'none' | 'cleaning' | 'cleaned' = 'none'
      let forgotten = false

      const recoveryFixtures = [
        { job_id: 'job-unk', meeting_id: 'm-1', meeting_title: '未知结果例会', category: 'outcome_unknown', state_label: '结果未知 · 禁止自动重发', allowed_actions: ['check_outcome', 'mark_completed', 'confirm_resend', 'cancel'] },
        { job_id: 'job-unsent', meeting_id: 'm-2', meeting_title: '离线中断例会', category: 'offline', state_label: '网络离线中断', allowed_actions: ['resume_unsent', 'cancel'] },
        { job_id: 'job-ep', meeting_id: 'm-3', meeting_title: '换址重认例会', category: 'recipient_changed', state_label: '接收方已变更 · 需确认新接收方', allowed_actions: ['confirm_resend', 'cancel'] },
        { job_id: 'job-miss', meeting_id: 'm-4', meeting_title: '删源例会', category: 'source_missing', state_label: '来源已排除或待重授权', allowed_actions: ['cancel'] },
        { job_id: 'job-done', meeting_id: 'm-5', meeting_title: '已完成例会', category: 'completed', state_label: '已完成', allowed_actions: [] },
      ]

      const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
        if (path === '/live/v2/settings/business-memory') {
          return { enabled: true, cross_meeting_assist: true, consent_mode: 'enabled', recipient_identity: { recipient_id: REC_ID, name: '合成服务', interface: 'https://api.example.invalid' }, entries: [], sources: [] }
        }
        if (path === '/live/v2/settings/memory/history') return { meetings: [] }
        if (path.startsWith('/live/v2/settings/business-memory/issues')) {
          const base = buildIssuesFixture({ recovery_items: recoveryFixtures })
          if (forgotten) base.groups = []
          base.cleanups = cleanupState === 'none' ? [] : [{ id: 'cln-1', target_id: 'iss-star-srv', label: '已忘掉事项记录', status: cleanupState, status_label: cleanupState === 'cleaning' ? '已停止使用，正在清理' : '已完成受控清理核验', updated_at: 100 }]
          return base
        }
        if (path.startsWith('/live/v2/business-memory/cleanups') && !path.endsWith('/verify')) {
          return { cleanups: cleanupState === 'none' ? [] : [{ id: 'cln-1', target_id: 'iss-star-srv', label: '已忘掉事项记录', status: cleanupState, updated_at: 100 }] }
        }
        if (path === '/live/v2/business-memory/cleanups/verify' && opts?.method === 'POST') {
          cleanupState = 'cleaned'
          return { cleanups: [{ id: 'cln-1', target_id: 'iss-star-srv', label: '已忘掉事项记录', status: 'cleaned', updated_at: 200 }], has_cleaning: false }
        }
        if (path === '/live/v2/business-memory/corrections' && opts?.method === 'POST') {
          const body = opts.body ?? {}
          corrections.push(body)
          if (body.action === 'forget') {
            forgotten = true
            cleanupState = 'cleaning'
            return { applied: true, action: 'forget', undo_token: null, cleanup: { id: 'cln-1', target_id: 'iss-star-srv', label: '已忘掉事项记录', status: 'cleaning', updated_at: 100 } }
          }
          return { applied: true, action: body.action }
        }
        if (path.includes('/jobs/') && path.endsWith('/recover') && opts?.method === 'POST') {
          const jobId = decodeURIComponent(path.split('/jobs/')[1].replace('/recover', ''))
          const body = opts.body ?? {}
          recoverCalls.push({ jobId, body })
          if (body.action === 'check_outcome') {
            return { job_id: jobId, has_persisted_facts: true, persisted_fact_count: 2, recipient_matches: true, source_available: true }
          }
          return { job_id: jobId, status: 'done' }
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
      await flushMicrotasks()

      // 1. Prefilled edit changing ONLY owner_note (does not rewrite value / quote!)
      fireEvent.click(screen.getByRole('button', { name: '编辑' }))
      expect((screen.getByLabelText('当前结论') as HTMLTextAreaElement).value).toBe('当前定为三台，保留扩容位。')
      const noteInput = screen.getByLabelText('个人补充说明') as HTMLInputElement
      expect(noteInput.value).toBe('初版已与负责人核对')
      fireEvent.change(noteInput, { target: { value: '二次确认：扩容槽位预留两台空间' } })
      fireEvent.click(screen.getByRole('button', { name: '保存修改' }))
      await flushMicrotasks()
      expect(corrections[0]).toMatchObject({
        action: 'edit',
        issue_id: 'iss-star-srv',
        owner_note: '二次确认：扩容槽位预留两台空间',
      })
      expect(corrections[0].value).toBeUndefined()

      // 2. Categorized recovery: outcome_unknown MUST call check_outcome first before resend/mark_completed
      fireEvent.click(screen.getByText('管理学习范围、常驻热词和数据'))
      fireEvent.click(screen.getByRole('button', { name: '核对处理结果' }))
      await flushMicrotasks()
      expect(recoverCalls[0]).toEqual({ jobId: 'job-unk', body: { action: 'check_outcome', recipient_id: REC_ID } })
      expect(screen.getByText(/核对发现本机已入库 2 条该场记录/)).toBeInTheDocument()
      const resendBtn = screen.getByRole('button', { name: '确认重新发送' })
      expect(resendBtn).toBeDisabled()
      fireEvent.click(screen.getByRole('button', { name: '标记为已完成' }))
      await flushMicrotasks()
      expect(recoverCalls[1]).toEqual({ jobId: 'job-unk', body: { action: 'mark_completed', recipient_id: REC_ID } })

      // Offline job -> safe resume_unsent
      fireEvent.click(screen.getByRole('button', { name: '安全续做' }))
      await flushMicrotasks()
      expect(recoverCalls[2]).toEqual({ jobId: 'job-unsent', body: { action: 'resume_unsent', recipient_id: REC_ID } })

      // Endpoint changed -> gated confirm_resend
      fireEvent.click(screen.getByRole('button', { name: '确认新接收方' }))
      await flushMicrotasks()
      const confirmEpResend = screen.getByRole('button', { name: '确认重新发送' })
      expect(confirmEpResend).toBeDisabled()
      fireEvent.click(screen.getByRole('checkbox', { name: /确认按上述单场范围重新发送/ }))
      expect(confirmEpResend).toBeEnabled()
      fireEvent.click(confirmEpResend)
      await flushMicrotasks()
      expect(recoverCalls[3]).toEqual({ jobId: 'job-ep', body: { action: 'confirm_resend', recipient_id: REC_ID, confirm_resend: true } })

      // Missing source -> cancel
      fireEvent.click(screen.getByRole('button', { name: '关闭此任务' }))
      await flushMicrotasks()
      expect(recoverCalls[4]).toEqual({ jobId: 'job-miss', body: { action: 'cancel', recipient_id: REC_ID } })

      // Menu Escape closes and completely unmounts menu items (zero hidden clickable buttons)
      const menuBtn = screen.getByRole('button', { name: '更多操作 生产环境服务器' })
      fireEvent.click(menuBtn)
      expect(screen.getByRole('menu')).toBeInTheDocument()
      fireEvent.keyDown(document, { key: 'Escape' })
      expect(screen.queryByRole('menu')).not.toBeInTheDocument()
      expect(screen.queryByRole('menuitem')).not.toBeInTheDocument()

      // 3. Revoke modal (keeps history)
      fireEvent.click(menuBtn)
      fireEvent.click(screen.getByRole('menuitem', { name: '标为作废…' }))
      expect(screen.getByText('将当前方案标为作废？')).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: '确认标为作废' }))
      await flushMicrotasks()
      expect(corrections[1]).toMatchObject({ action: 'revoke', issue_id: 'iss-star-srv' })

      // 4. Forget modal -> immediate block + "已停止使用，正在清理" (NO fake undo) -> verify -> cleaned
      fireEvent.click(screen.getByRole('button', { name: '更多操作 生产环境服务器' }))
      fireEvent.click(screen.getByRole('menuitem', { name: '忘掉这项记忆…' }))
      expect(screen.getByText('保留原始资料与常驻热词')).toBeInTheDocument()
      expect(screen.getByText(/此操作不可撤销/)).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: '确认忘掉' }))
      await flushMicrotasks()
      expect(corrections[2]).toMatchObject({ action: 'forget', issue_id: 'iss-star-srv' })
      expect(screen.queryByText('生产环境服务器')).not.toBeInTheDocument()
      expect(screen.getByText(/已停止使用，正在清理/)).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /撤销/ })).not.toBeInTheDocument()

      // Advance cleanup polling timer safely with fake timers and verify zero React console.error
      const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
      try {
        await act(async () => { await vi.advanceTimersByTimeAsync(2600) })
        expect(api).toHaveBeenCalledWith('/live/v2/business-memory/cleanups?verify=1', { signal: expect.any(AbortSignal) })

        // Manual verify transitions cleaning -> cleaned
        fireEvent.click(screen.getByRole('button', { name: '核实清理结果' }))
        await flushMicrotasks()
        expect(screen.queryByText(/已停止使用，正在清理/)).not.toBeInTheDocument()
        expect(screen.getByText(/已完成受控清理核验/)).toBeInTheDocument()
        expect(errSpy).not.toHaveBeenCalled()
      } finally {
        errSpy.mockRestore()
      }
    } finally {
      vi.useRealTimers()
    }
  })

  it('masks all private memory, recipient identity, and writing preferences in displayShared mode', async () => {
    vi.useFakeTimers()
    try {
      const api = vi.fn(async () => ({}))
      const onExitDisplayShared = vi.fn()
      render(
        <SettingsView
          api={api as never}
          activeTab="memory"
          isOwner={true}
          nativeAvailable={true}
          nativeState={null}
          effectiveTheme="dark"
          themePreference="dark"
          layoutPreference="a"
          densityPreference="comfortable"
          storageRefreshSeq={0}
          settings={{ revision: 1, editable: true } as ServiceSettingsResponse}
          displayShared={true}
          onExitDisplayShared={onExitDisplayShared}
          onTabChange={vi.fn()}
          onSettingsUpdated={vi.fn()}
          onReloadSettings={vi.fn().mockResolvedValue(undefined)}
          onThemePreferenceChange={vi.fn()}
          onLayoutPreferenceChange={vi.fn()}
          onDensityPreferenceChange={vi.fn()}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
        />,
      )
      await flushMicrotasks()

      expect(screen.getByText('共享展示中，业务记忆已隐藏')).toBeInTheDocument()
      expect(screen.queryByText('写作偏好与习惯')).not.toBeInTheDocument()
      expect(api).not.toHaveBeenCalled()
      fireEvent.click(screen.getByRole('button', { name: '切回私人视图' }))
      expect(onExitDisplayShared).toHaveBeenCalledOnce()
    } finally {
      vi.useRealTimers()
    }
  })

  it('preserves non-empty searchQuery when exiting displayShared without unfiltered overwrite and drops stale out-of-order responses', async () => {
    vi.useFakeTimers()
    try {
      const issuesCalls: string[] = []
      const unfilteredFixture = buildIssuesFixture({
        groups: [
          ...buildIssuesFixture().groups,
          {
            initiative_id: 'init-backup',
            initiative: '归档方案',
            issue_count: 1,
            issues: [{
              issue_id: 'iss-backup',
              subject: '冷备留存周期',
              aspect_key: 'retention_window',
              status: 'active' as const,
              status_label: '现行',
              current_summary: '保留 90 天快照',
              timeline: [],
            }],
          },
        ],
      })
      const filteredFixture = buildIssuesFixture({
        query: '两台',
        groups: [{
          ...buildIssuesFixture().groups[0],
          issues: [{ ...buildIssuesFixture().groups[0].issues[0], matched_historical: true, auto_expand_history: true }],
        }],
      })
      let holdNextUnfiltered = true
      let releaseUnfiltered: (() => void) | null = null

      const api = vi.fn(async (path: string) => {
        if (path === '/live/v2/settings/business-memory') return { enabled: true, cross_meeting_assist: true, consent_mode: 'enabled', entries: [], sources: [] }
        if (path === '/live/v2/settings/memory/history') return { meetings: [] }
        if (path.startsWith('/live/v2/business-memory/cleanups')) return { cleanups: [] }
        if (path.startsWith('/live/v2/settings/business-memory/issues')) {
          issuesCalls.push(path)
          if (path.includes('q=')) return filteredFixture
          if (holdNextUnfiltered) {
            holdNextUnfiltered = false
            return await new Promise<BusinessMemoryIssuesResponse>((resolve) => {
              releaseUnfiltered = () => resolve(unfilteredFixture)
            })
          }
          return unfilteredFixture
        }
        return {}
      })

      const { rerender } = render(
        <MemorySettingsTab
          api={api as never}
          displayShared={false}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
        />,
      )
      await flushMicrotasks()

      // Type search query BEFORE initial loadAll /issues resolves -> search wins, late loadAll must NOT overwrite
      const searchInput = screen.getByLabelText('搜索项目、事项、历史版本或原话') as HTMLInputElement
      fireEvent.change(searchInput, { target: { value: '两台' } })
      await flushMicrotasks()
      expect(screen.getByText('生产环境服务器')).toBeInTheDocument()
      expect(screen.queryByText('冷备留存周期')).not.toBeInTheDocument()

      await act(async () => { releaseUnfiltered?.(); await Promise.resolve() })
      expect(screen.getByText('生产环境服务器')).toBeInTheDocument()
      expect(screen.queryByText('冷备留存周期')).not.toBeInTheDocument()

      // Enter displayShared -> then exit displayShared while searchQuery is still '两台'
      issuesCalls.length = 0
      rerender(
        <MemorySettingsTab
          api={api as never}
          displayShared={true}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
        />,
      )
      await flushMicrotasks()
      expect(issuesCalls).toEqual([])

      rerender(
        <MemorySettingsTab
          api={api as never}
          displayShared={false}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
        />,
      )
      await flushMicrotasks()

      // Must issue ONLY the filtered query — zero competing unfiltered /issues request!
      expect(issuesCalls).toEqual(['/live/v2/settings/business-memory/issues?q=%E4%B8%A4%E5%8F%B0'])
      expect(screen.getByText('生产环境服务器')).toBeInTheDocument()
      expect(screen.queryByText('冷备留存周期')).not.toBeInTheDocument()

      // Clearing search returns full list cleanly
      fireEvent.change(screen.getByLabelText('搜索项目、事项、历史版本或原话'), { target: { value: '' } })
      await flushMicrotasks()
      expect(screen.getByText('冷备留存周期')).toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

  it('polls /live/v2/business-memory/cleanups?verify=1 with AbortController and aborts/ignores in-flight poll on unmount', async () => {
    vi.useFakeTimers()
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      const capturedSignals: AbortSignal[] = []
      let resolvePendingPoll: ((val: { cleanups: Array<Record<string, unknown>> }) => void) | null = null
      let pollCount = 0

      const api = vi.fn(async (path: string, opts?: { signal?: AbortSignal }) => {
        if (path === '/live/v2/settings/business-memory') return { enabled: true, cross_meeting_assist: true, consent_mode: 'enabled', entries: [], sources: [] }
        if (path === '/live/v2/settings/memory/history') return { meetings: [] }
        if (path.startsWith('/live/v2/settings/business-memory/issues')) return buildIssuesFixture({ groups: [] })
        if (path === '/live/v2/business-memory/cleanups') {
          return { cleanups: [{ id: 'cln-poll', target_id: 'iss-1', label: '待核验记录', status: 'cleaning', updated_at: 100 }] }
        }
        if (path === '/live/v2/business-memory/cleanups?verify=1') {
          pollCount += 1
          if (opts?.signal) capturedSignals.push(opts.signal)
          if (pollCount === 1) {
            return await new Promise((resolve) => {
              resolvePendingPoll = resolve
            })
          }
          return { cleanups: [{ id: 'cln-poll', target_id: 'iss-1', label: '待核验记录', status: 'cleaned', updated_at: 200 }], has_cleaning: false }
        }
        return {}
      })

      // Part 1: Unmount while ?verify=1 poll is in-flight -> aborts signal, ignores late response, stops timer
      const view1 = render(
        <MemorySettingsTab
          api={api as never}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
        />,
      )
      await flushMicrotasks()
      expect(screen.getByText(/待核验记录.*已停止使用，正在清理/)).toBeInTheDocument()

      await act(async () => { await vi.advanceTimersByTimeAsync(2500) })
      expect(pollCount).toBe(1)
      expect(capturedSignals).toHaveLength(1)
      expect(capturedSignals[0]?.aborted).toBe(false)

      view1.unmount()
      expect(capturedSignals[0]?.aborted).toBe(true)

      await act(async () => {
        resolvePendingPoll?.({ cleanups: [{ id: 'cln-poll', target_id: 'iss-1', label: '待核验记录', status: 'cleaning', updated_at: 150 }] })
        await vi.advanceTimersByTimeAsync(5000)
      })
      expect(pollCount).toBe(1)
      expect(errSpy).not.toHaveBeenCalled()

      // Part 2: When ?verify=1 returns cleaned, amber banner clears and polling stops
      render(
        <MemorySettingsTab
          api={api as never}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
        />,
      )
      await flushMicrotasks()
      expect(screen.getByText(/待核验记录.*已停止使用，正在清理/)).toBeInTheDocument()

      await act(async () => { await vi.advanceTimersByTimeAsync(2500) })
      await flushMicrotasks()
      expect(pollCount).toBe(2)
      expect(screen.queryByText(/待核验记录.*已停止使用，正在清理/)).not.toBeInTheDocument()

      await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
      expect(pollCount).toBe(2)
      expect(errSpy).not.toHaveBeenCalled()
    } finally {
      errSpy.mockRestore()
      vi.useRealTimers()
    }
  })

  it('hides default general scope enum, localizes known environment scopes (M1), and keeps header badge/switch consistent on recipientMismatch (M3)', async () => {
    expect(formatIssueScopeLabel('general')).toBe('')
    expect(formatIssueScopeLabel('default')).toBe('')
    expect(formatIssueScopeLabel('')).toBe('')
    expect(formatIssueScopeLabel('internal_scope_v2')).toBe('')
    expect(formatIssueScopeLabel('production')).toBe('生产环境')
    expect(formatIssueScopeLabel('testing')).toBe('测试环境')
    expect(formatIssueScopeLabel('test')).toBe('测试环境')
    expect(formatIssueScopeLabel('staging')).toBe('预发环境')
    expect(formatIssueScopeLabel('dev')).toBe('开发环境')
    expect(formatIssueScopeLabel('development')).toBe('开发环境')
    expect(formatIssueScopeLabel('pilot')).toBe('试点范围')
    expect(formatIssueScopeLabel('dr_site')).toBe('灾备站')
    expect(formatIssueScopeLabel('core_network')).toBe('核心网')
    expect(formatIssueScopeLabel('华东机房')).toBe('华东机房')

    vi.useFakeTimers()
    try {
      const puts: Array<Record<string, unknown>> = []
      const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
        if (path === '/live/v2/settings/business-memory' && opts?.method === 'PUT') {
          puts.push(opts.body ?? {})
          return {
            enabled: false,
            recipient_match: true,
            cross_meeting_assist: false,
            consent_mode: 'legacy',
            recipient_identity: { recipient_id: REC_ID, name: '合成推理服务', interface: 'https://model.example.invalid/v1' },
            entries: [],
            sources: [],
          }
        }
        if (path === '/live/v2/settings/business-memory') {
          return {
            enabled: true,
            recipient_match: false,
            cross_meeting_assist: true,
            consent_mode: 'enabled',
            recipient_identity: { recipient_id: REC_ID, name: '合成推理服务', interface: 'https://model.example.invalid/v1' },
            entries: [],
            sources: [],
          }
        }
        if (path === '/live/v2/settings/memory/history') return { meetings: [] }
        if (path.startsWith('/live/v2/business-memory/cleanups')) return { cleanups: [] }
        if (path.startsWith('/live/v2/settings/business-memory/issues')) {
          return buildIssuesFixture({
            groups: [
              {
                initiative_id: 'init-qingshan',
                initiative: '青杉',
                issue_count: 2,
                issues: [
                  {
                    issue_id: 'iss-general',
                    subject: '样机验收要求',
                    aspect_key: 'acceptance_rule',
                    scope: 'general',
                    status: 'superseded',
                    status_label: '仅历史可核实',
                    current_summary: '首轮验收按实验室标准执行。',
                    timeline: [],
                  },
                  {
                    issue_id: 'iss-prod',
                    subject: '主干部署节点',
                    aspect_key: 'deploy_nodes',
                    scope: 'production',
                    status: 'active',
                    status_label: '现行有效',
                    current_summary: '保持双机热备。',
                    timeline: [],
                  },
                ],
              },
            ],
          })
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
      await flushMicrotasks()

      // M1: 'general' must never appear in UI; 'production' maps to '生产环境'
      expect(screen.getByText('样机验收要求')).toBeInTheDocument()
      expect(screen.queryByText('general')).not.toBeInTheDocument()
      expect(screen.getByText('主干部署节点')).toBeInTheDocument()
      expect(screen.getByText('生产环境')).toBeInTheDocument()

      // M3: recipientMismatch shows amber '待重新授权模型' (never green '已启用跨会辅助')
      // and top-right switch stays semantically consistent with enabled=true + '停用记忆'
      expect(screen.getByText('待重新授权模型')).toBeInTheDocument()
      expect(screen.queryByText('已启用跨会辅助')).not.toBeInTheDocument()
      expect(screen.getByText('使用记忆（已暂停待授权）')).toBeInTheDocument()
      const masterSwitch = screen.getByRole('switch', { name: '使用记忆' })
      expect(masterSwitch).toHaveAttribute('aria-checked', 'true')
      expect(screen.getByText('当前文字模型尚未授权使用业务记忆')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: '停用记忆' })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: '授权当前模型' })).toBeInTheDocument()

      // Toggling the ON switch turns off business memory consistently with '停用记忆'
      fireEvent.click(masterSwitch)
      await flushMicrotasks()
      expect(puts[0]).toMatchObject({ enabled: false })
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('V3.1 MeetingDialogs: non-blocking optional original meeting date backfill (M44/M55)', () => {
  it('ImportAudioDialog leaves original date empty/untrusted by default and sends user_confirmed when explicitly filled', async () => {
    const onImport = vi.fn(async () => {})
    const nativeState: NativeState = {
      ready: true,
      canImport: true,
      fileModelState: 'installed',
      audioFile: { id: 'f-1', name: 'history-recording.m4a', durationMS: 60_000, bytes: 2048, digest: 'b'.repeat(64) },
    }
    const { rerender } = render(
      <ImportAudioDialog
        open
        onOpenChange={vi.fn()}
        settings={null}
        nativeAvailable={true}
        nativeState={nativeState}
        onImport={onImport}
      />,
    )

    // Default submit without filling date: never auto-fills today, sends null + import_clock + time_trusted: false
    fireEvent.click(screen.getByRole('button', { name: '导入并转写' }))
    await flushMicrotasks()
    expect(onImport).toHaveBeenLastCalledWith(
      expect.objectContaining({
        occurred_at: null,
        time_source: 'import_clock',
        time_trusted: false,
      }),
    )

    // Reopen and fill explicit original date
    rerender(
      <ImportAudioDialog
        open={false}
        onOpenChange={vi.fn()}
        settings={null}
        nativeAvailable={true}
        nativeState={nativeState}
        onImport={onImport}
      />,
    )
    rerender(
      <ImportAudioDialog
        open={true}
        onOpenChange={vi.fn()}
        settings={null}
        nativeAvailable={true}
        nativeState={nativeState}
        onImport={onImport}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: '补录原日期' }))
    const dateInput = screen.getByLabelText('原始会议日期（可选）') as HTMLInputElement
    expect(dateInput.value).toBe('')
    expect(screen.getByText(/日期未核实的录音仅留历史查阅/)).toBeInTheDocument()

    fireEvent.change(dateInput, { target: { value: '2026-10-15' } })
    fireEvent.click(screen.getByRole('button', { name: '导入并转写' }))
    await flushMicrotasks()
    expect(onImport).toHaveBeenLastCalledWith(
      expect.objectContaining({
        occurred_at: '2026-10-15',
        time_source: 'user_confirmed',
        time_trusted: true,
      }),
    )
  })

  it('StartMeetingDialog omits original date by default and sends user_confirmed when optionally filled in advanced area', async () => {
    const onCreate = vi.fn<(opts: Record<string, unknown>) => Promise<void>>(async () => {})
    const { rerender } = render(
      <StartMeetingDialog
        open
        onOpenChange={vi.fn()}
        settings={null}
        nativeAvailable={true}
        defaultAudioSource="system"
        onCreate={onCreate as never}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: '开始会议' }))
    await flushMicrotasks()
    expect(onCreate).toHaveBeenCalledTimes(1)
    expect(onCreate.mock.calls[0]?.[0]?.occurred_at).toBeUndefined()

    rerender(
      <StartMeetingDialog
        open={false}
        onOpenChange={vi.fn()}
        settings={null}
        nativeAvailable={true}
        defaultAudioSource="system"
        onCreate={onCreate as never}
      />,
    )
    rerender(
      <StartMeetingDialog
        open={true}
        onOpenChange={vi.fn()}
        settings={null}
        nativeAvailable={true}
        defaultAudioSource="system"
        onCreate={onCreate as never}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: /调整/ }))
    const dateInput = screen.getByLabelText('原始会议日期（可选）') as HTMLInputElement
    expect(dateInput.value).toBe('')
    fireEvent.change(dateInput, { target: { value: '2026-10-20' } })
    fireEvent.click(screen.getByRole('button', { name: '开始会议' }))
    await flushMicrotasks()
    expect(onCreate).toHaveBeenLastCalledWith(
      expect.objectContaining({
        occurred_at: '2026-10-20',
        time_source: 'user_confirmed',
        time_trusted: true,
      }),
    )
  })

  it('fixes untrusted timeline meeting date via POST /live/v2/meetings/<mid>/original-date without fabricating today', async () => {
    vi.useFakeTimers()
    try {
      const datePosts: Array<{ path: string; body: Record<string, unknown> }> = []
      const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
        if (path === '/live/v2/settings/business-memory') return { enabled: true, cross_meeting_assist: true, consent_mode: 'enabled', entries: [], sources: [] }
        if (path === '/live/v2/business-memory/cleanups') return { cleanups: [] }
        if (path === '/live/v2/settings/memory/history') return { meetings: [] }
        if (path.startsWith('/live/v2/settings/business-memory/issues')) return buildIssuesFixture()
        if (path.endsWith('/original-date') && opts?.method === 'POST') {
          datePosts.push({ path, body: opts.body ?? {} })
          return { meeting: { id: 'm-2' }, continuity: {} }
        }
        return {}
      })
      render(<MemorySettingsTab api={api as never} onOpenTranscriptSource={vi.fn()} onOpenSummaryRevision={vi.fn()} />)
      await flushMicrotasks()

      fireEvent.click(screen.getByRole('button', { name: '展开更早的 1 条记录' }))
      fireEvent.click(screen.getByRole('button', { name: '修正会议日期' }))
      const input = screen.getByLabelText('原始会议日期') as HTMLInputElement
      expect(input.value).toBe('')
      fireEvent.change(input, { target: { value: '2026-11-08' } })
      fireEvent.click(screen.getByRole('button', { name: '确认并重算' }))
      await flushMicrotasks()
      expect(datePosts).toEqual([
        { path: '/live/v2/meetings/m-2/original-date', body: { occurred_at: '2026-11-08', time_source: 'user_confirmed', time_trusted: true } },
      ])
    } finally {
      vi.useRealTimers()
    }
  })
})
