import {
  afterEach,
  describe,
  expect,
  it,
  vi,
} from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'
import { detectionStatus } from '../lib/detectionStatus'
import type { MeetingSnapshot } from '../lib/types'
import { toast } from '../components/liquid-glass/glass-toast'
import {
  alpha,
  beta,
  deferred,
  dirty,
  mount,
  navigate,
  setupMeetingRequestTimers,
  snapshot,
  teardownMeetingRequestEnv,
} from './meetingRequestsFixture'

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

afterEach(teardownMeetingRequestEnv)

describe('new speech detection feedback', () => {
  const live = {
    ...alpha, state: 'active', mode: 'live', data_scope: 'real', research_paused: false,
    permissions: { model: true, search: false }, coordinator_state: 'running',
  }
  const reading = (meeting: object, model_enabled = true) => ({
    ...snapshot(), meeting: { ...live, ...meeting }, capabilities: { model_enabled, search_enabled: false },
    automation_progress: { label: '正常', detail: 'https://example.invalid/secret' },
  })
  const badge = () => document.getElementById('meeting-state')!
  const dialogStatus = () => screen.getByText('识别进度').nextElementSibling
  const retryButton = () => screen.queryByRole('button', { name: '重试问题识别' })
  const scheduled = { state: 'scheduled', attempts: 2, max_attempts: 3 }
  const timedOut = {
    coordinator_error: 'outcome_unknown',
    coordinator_error_message: '伪造提示 https://example.invalid/secret',
    coordinator_error_details: { code: 'read_timeout', suggestion: '私密内容' },
  }
  const failed = { ...timedOut, coordinator_state: 'outcome_unknown' }

  it.each([
    [failed, '问题识别已中断', '未收到完整结果', true, undefined],
    [{ ...failed, coordinator_error_details: { code: 'tls_handshake_interrupted', message: '私密内容' } },
      '问题识别已中断', '建立安全连接时中断', true, undefined],
    [{ coordinator_state: 'outcome_unknown' }, '问题识别已中断', '上次识别结果未确认', true, undefined],
    [{ coordinator_state: 'failed', coordinator_error: 'model_contract_invalid',
      coordinator_error_details: { issues: [{ code: 'invalid_json' }] } }, '问题识别已中断', '结果未通过校验', true, undefined],
    [{ coordinator_state: 'failed', coordinator_error: 'continuation_limit' }, '问题识别已中断', '请先核对转写', true, undefined],
    [{ coordinator_state: 'failed', coordinator_error_details: { http_status: 429, provider_code: 'insufficient_quota' } },
      '问题识别已中断', '模型服务额度不足', true, undefined],
    [{ coordinator_state: 'pending', detection_service_retry: { state: 'exhausted' },
      detection_service_error: { http_status: 401 } }, '问题识别已中断', '认证失败', true, undefined],
    [{ coordinator_state: 'pending', detection_service_retry: { state: 'exhausted' } },
      '问题识别已中断', '确认模型服务状态', false, undefined],
    [{ ...timedOut, coordinator_state: 'retry_wait', coordinator_retry: scheduled,
      detection_service_retry: { state: 'exhausted' }, detection_service_error: { http_status: 401 } },
      '问题识别已中断', '认证失败', true, undefined],
    [{ ...timedOut, coordinator_retry: { state: 'running' }, detection_service_retry: { state: 'exhausted' },
      detection_service_error: { http_status: 403 } }, '问题识别已中断', '拒绝访问', false, undefined],
    [{ ...timedOut, coordinator_state: 'retry_wait', coordinator_retry: scheduled },
      '问题识别等待重试', '等待自动重试（第 2/3 次）', false, undefined],
    [{ coordinator_state: 'pending', coordinator_retry: scheduled, coordinator_error_details: { http_status: 429 } },
      '问题识别等待重试', '限制了请求', false, undefined],
    [{ ...timedOut, coordinator_retry: { ...scheduled, state: 'running' } },
      '正在重试问题识别', '请等待本次结果', false, undefined],
    [{ ...timedOut, coordinator_retry: { state: 'running' }, detection_service_retry: scheduled },
      '问题识别等待恢复', '正在等待服务恢复', false, undefined],
    [{ ...failed, coordinator_error: 'https://example.invalid/secret', coordinator_error_details: '私密内容' },
      '问题识别已中断', '确认模型服务状态', true, undefined],
    [{ ...failed, research_paused: true }, '自动查证已暂停', '', false, undefined],
    [{ permissions: { model: true, model_recipient_changed: true } }, '问题识别待授权', '', false, 'changed'],
    [{ permissions: { model: false } }, '问题识别待授权', '', false, 'missing'],
    [{ coordinator_state: 'idle' }, '问题识别待命', '', false, undefined],
    [{ coordinator_state: 'pending' }, '等待问题识别', '', false, undefined],
    [{ coordinator_error_message: '私密内容' }, '问题识别状态待确认', '', false, undefined],
    [{ coordinator_state: undefined }, '问题识别状态待确认', '', false, undefined],
    [{ coordinator_state: 'unknown' }, '问题识别状态待确认', '', false, undefined],
    [{ detection_service_retry: { state: 'unknown' } }, '问题识别状态待确认', '', false, undefined],
    [{ coordinator_retry: scheduled }, '问题识别状态待确认', '', false, undefined],
    [{ permissions: undefined }, '问题识别状态待确认', '', false, undefined],
    [{ research_paused: undefined }, '问题识别状态待确认', '', false, undefined],
    [{ mode: 'demo', data_scope: 'synthetic' }, '示例模式', '', false, undefined],
    [{}, '正在识别问题', '', false, undefined],
  ] as const)('projects detectionStatus accurately without leaking raw diagnostics for %o', (meeting, label, notice, canRetry, permission) => {
    const status = detectionStatus(reading(meeting) as unknown as MeetingSnapshot)
    expect(status.label).toBe(label)
    expect(status.tone === 'active').toBe(label === '正在识别问题')
    if (notice) expect(status.notice).toContain(notice)
    expect(Boolean(status.retry)).toBe(canRetry)
    expect(status.permission).toBe(permission)
    expect(JSON.stringify(status)).not.toMatch(/outcome_unknown|example.invalid|私密内容|自动查证运行中/)
  })

  it.each([
    [{}, '正在识别问题', '', false],
    [failed, '问题识别已中断', '未收到完整结果', true],
    [{ coordinator_state: 'unknown' }, '问题识别状态待确认', '', false],
  ] as const)('keeps all App outlets consistent for representative state %o', async (meeting, label, notice, canRetry) => {
    mount(Promise.resolve(Response.json(reading(meeting))))
    fireEvent.click(await screen.findByRole('button', { name: '会议信息' }))
    expect(badge()).toHaveTextContent(label)
    expect(Boolean(badge().querySelector('.live-dot'))).toBe(label === '正在识别问题')
    expect(dialogStatus()).toHaveTextContent(label)
    if (notice) expect(document.body).toHaveTextContent(notice)
    expect(Boolean(retryButton())).toBe(canRetry)
    expect(document.body).not.toHaveTextContent(/outcome_unknown|example.invalid|私密内容|自动查证运行中/)
  })

  it('does not infer activity from stale data, incomplete counters, a disabled model or an ended meeting', async () => {
    setupMeetingRequestTimers()
    const { refreshes } = mount(Promise.resolve(Response.json(reading({}))))
    fireEvent.click(await screen.findByRole('button', { name: '会议信息' }))
    async function poll(data: unknown, status = 200) {
      const i = refreshes.length
      dirty()
      await waitFor(() => expect(refreshes.length).toBeGreaterThan(i))
      await refreshes[i].send(data, status)
      expect(badge().querySelector('.live-dot')).toBeNull()
    }
    await poll({}, 500)
    expect(badge()).toHaveTextContent('状态待确认')
    expect(dialogStatus()).toHaveTextContent('状态待确认')
    await poll(reading({}, false))
    expect(dialogStatus()).toHaveTextContent('问题识别未启用')
    expect(screen.getAllByText(/文字模型尚未启用/)).toHaveLength(1)
    await poll(reading({ ...timedOut, coordinator_state: 'retry_wait', coordinator_retry: { ...scheduled, attempts: 4 } }))
    expect(document.body).not.toHaveTextContent('第 4/3 次')
    await poll(reading({ ...failed, state: 'ended', research_paused: true }))
    expect(badge()).toHaveTextContent('已结束')
    expect(dialogStatus()).toHaveTextContent('已暂停')
    expect(retryButton()).toBeNull()
    await poll(reading({ ...failed, state: 'ended', coordinator_state: 'idle' }))
    expect(badge()).toHaveTextContent('已结束')
    expect(dialogStatus()).toHaveTextContent('已中断')
    expect(retryButton()).not.toBeNull()
  })

  it.each([
    [failed, '重试问题识别', 'retry_coordinator'],
    [{ ...failed, research_paused: true }, '恢复自动查证', 'resume_research'],
    [{}, '暂停自动查证', 'pause_research'],
  ] as const)('sends exactly one control on %s and ignores a pre-control poll', async (before, name, action) => {
    setupMeetingRequestTimers()
    const control = deferred()
    const { refreshes } = mount(Promise.resolve(Response.json(reading(before))), control, '/controls')
    const button = await screen.findByRole('button', { name })
    dirty()
    await waitFor(() => expect(refreshes).toHaveLength(1))
    fireEvent.click(button)
    fireEvent.click(button)
    await control.send({})
    await refreshes[0].send(reading(before))
    expect(badge()).toHaveTextContent('正在确认识别状态')
    expect(retryButton()).toBeNull()
    await waitFor(() => expect(refreshes).toHaveLength(2))
    await refreshes[1].send(reading({ coordinator_state: 'idle' }))
    expect(badge()).toHaveTextContent('问题识别待命')
    const calls = vi.mocked(fetch).mock.calls.filter(([path]) => String(path).endsWith('/controls'))
    expect(calls).toHaveLength(1)
    expect(calls[0][1]?.method).toBe('POST')
    expect(JSON.parse(String(calls[0][1]?.body))).toEqual({ action })
  })

  const sharedWait = { detection_service_retry: scheduled, detection_service_error: { http_status: 429 } }
  const races = [
    { ...sharedWait, coordinator_state: 'failed', coordinator_error: 'request_failed',
      coordinator_error_details: { code: 'http_error', http_status: 401 } },
    { coordinator_state: 'pending', coordinator_error: null, coordinator_retry: { state: 'running' },
      detection_service_retry: { state: 'exhausted' }, detection_service_error: { http_status: 401 } },
  ]
  it.each(races)('allows one explicit recovery when neither lane can advance: %o', async incident => {
    const control = deferred()
    const { refreshes } = mount(Promise.resolve(Response.json(reading(incident))), control, '/controls')
    await screen.findByText('问题识别已中断')
    expect(document.body).toHaveTextContent('认证失败')
    const button = retryButton()
    expect(button).not.toBeNull()
    fireEvent.click(button!)
    fireEvent.click(button!)
    await control.send({})
    expect(badge()).toHaveTextContent('正在确认识别状态')
    await refreshes[0].send(reading({ coordinator_state: 'pending' }))
    expect(badge()).toHaveTextContent('等待问题识别')
    expect(retryButton()).toBeNull()
    const posts = vi.mocked(fetch).mock.calls.filter(([, init]) => init?.method === 'POST')
    expect(posts.map(([path, req]) => [path, JSON.parse(String(req?.body))]))
      .toEqual([['/live/v2/meetings/a/controls', { action: 'retry_coordinator' }]])
  })

  it.each([
    { ...sharedWait, coordinator_state: 'pending' },
    { ...races[0], research_paused: true },
    { ...races[1], permissions: { model: false } },
    { ...races[1], coordinator_state: 'running' },
  ])('does not bypass a live retry, backoff, pause or permission block: %o', async incident => {
    mount(Promise.resolve(Response.json(reading(incident))))
    await screen.findByRole('button', { name: '会议信息' })
    expect(retryButton()).toBeNull()
    expect(badge().querySelector('.live-dot')).toBeNull()
    expect(vi.mocked(fetch).mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it('clears a previous error only on recovery and keeps a single review task separate', async () => {
    setupMeetingRequestTimers()
    const { refreshes } = mount(Promise.resolve(Response.json(reading(failed))))
    fireEvent.click(await screen.findByRole('button', { name: '会议信息' }))
    const recovered = {
      ...reading({}),
      detection_tasks: [{ id: 'one', state: 'needs_review', summary: '待检查的小段' }],
    }
    dirty()
    await waitFor(() => expect(refreshes).toHaveLength(1))
    await refreshes[0].send(recovered)
    expect(screen.getByText('有 1 条问题识别待核查')).toBeInTheDocument()
    expect(badge().querySelector('.live-dot')).not.toBeNull()
    expect(dialogStatus()).toHaveTextContent('正在识别问题')
    expect(document.body).not.toHaveTextContent('未收到完整结果')
    expect(retryButton()).toBeNull()
  })

  it('cannot taint a different meeting with a late failed retry or an old snapshot', async () => {
    const control = deferred()
    const { refreshes } = mount(Promise.resolve(Response.json(reading(failed))), control, '/controls')
    fireEvent.click(await screen.findByRole('button', { name: '重试问题识别' }))
    navigate('#meeting/b?view=files')
    await waitFor(() => expect(refreshes.length).toBeGreaterThan(0))
    await refreshes[0].send(reading({ id: beta.id, title: beta.title }))
    await control.send({ error: '私密内容' }, 500)
    expect(badge()).toHaveTextContent('正在识别问题')
    expect(document.body).not.toHaveTextContent('私密内容')
    expect(toast).not.toHaveBeenCalled()
  })
})
