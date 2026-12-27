import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { VeraChatView } from '../components/views/VeraChatView'

afterEach(cleanup)

function deferred() {
  let resolve!: (value: unknown) => void
  let reject!: (reason: Error) => void
  const promise = new Promise<unknown>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

function fixture() {
  const history = ['A', 'B']
  const ask = vi.fn(async (_body: unknown): Promise<unknown> => ({ status: 'cancelled', turn_id: 't1' }))
  const create = vi.fn(async () => ({ session_id: 'C' }))
  const load = vi.fn(async (id: string): Promise<unknown> => ({ session_id: id, meeting_id: id, turns: [] }))
  const api = vi.fn(async (path: string, options?: { method?: string; body?: unknown }) => {
    if (path === '/live/v2/ask/models') return { profiles: [] }
    if (path === '/live/v2/ask/sessions') {
      return { sessions: history.map(id => ({ session_id: id, title: '会话' + id })) }
    }
    if (path === '/live/v2/ask/session') return create()
    if (path === '/live/v2/ask') return ask(options?.body)
    if (path.startsWith('/live/v2/ask/session/')) {
      const id = path.split('/').pop()!
      if (options?.method === 'DELETE') {
        history.splice(history.indexOf(id), 1)
        return {}
      }
      return load(id)
    }
    throw new Error('意外的测试请求')
  })
  const chat = (initialSessionId: string | null = 'A', meetingIds = ['A', 'B', 'C']) => (
    <VeraChatView
      api={api as never}
      meetings={meetingIds.map(id => ({ id, title: '会议' + id, state: 'active' as const,
        mode: id === 'demo' ? 'demo' : 'live' }))}
      initialSessionId={initialSessionId}
      onNotify={vi.fn()}
      onOpenSettingsAI={vi.fn()}
      onOpenTranscriptSource={vi.fn()}
      onOpenSummaryRevision={vi.fn()}
      onOpenAnswerFeedback={vi.fn()}
    />
  )
  return { ask, create, load, chat, history }
}

it('excludes built-in playback from scope selection and refuses to broaden a stale scope', async () => {
  const { chat, load, ask } = fixture()
  load.mockResolvedValueOnce({ session_id: 'A', meeting_id: 'demo', turns: [] })
  render(chat('A', ['A', 'demo']))
  const selector = await screen.findByRole('button', { name: '请选择范围' })
  fireEvent.click(selector)
  expect(screen.queryByRole('button', { name: '会议demo' })).toBeNull()
  expect(screen.getByRole('button', { name: '会议A' })).toBeVisible()
  fireEvent.click(selector)
  edit('范围不能扩大')
  expect(screen.getByRole('button', { name: '发送' })).toBeDisabled()
  expect(ask).not.toHaveBeenCalled()
})

const input = () => screen.getByLabelText('向 Vera 提问')
const edit = (value: string) => fireEvent.change(input(), { target: { value } })
const send = () => fireEvent.click(screen.getByRole('button', { name: '发送' }))
const chooseScope = (name: string) => {
  fireEvent.click(document.getElementById('ask-scope-button')!)
  fireEvent.click(screen.getByRole('button', { name }))
}
const startNew = () => act(async () => { fireEvent.click(screen.getByRole('button', { name: '新建' })) })
const open = async (id: string) => {
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: '会话' + id })) })
  expect(input()).toBeEnabled()
}

it('keeps drafts separate across history sessions and sends only the visible draft', async () => {
  const { chat, ask } = fixture()
  render(chat())
  await screen.findByText('范围：会议A')
  edit('未发送 A')
  await open('B')
  expect(input()).toHaveValue('')
  expect(screen.getByRole('button', { name: '发送' })).toBeDisabled()
  edit('未发送 B')
  await open('A')
  expect(input()).toHaveValue('未发送 A')
  await open('B')
  expect(input()).toHaveValue('未发送 B')
  await act(async () => { send() })
  expect(ask).toHaveBeenCalledExactlyOnceWith({ session_id: 'B', scope_meeting_id: 'B', question: '未发送 B' })
  await open('A')
  expect(input()).toHaveValue('未发送 A')
  await open('B')
  expect(input()).toHaveValue('')
})

it('preserves drafts on same-session reload and failed open, then isolates a new session', async () => {
  const { chat, load } = fixture()
  render(chat())
  await screen.findByText('范围：会议A')
  edit('原始草稿')
  await open('A')
  expect(input()).toHaveValue('原始草稿')
  load.mockRejectedValueOnce(new Error('载入失败'))
  await open('B')
  expect(screen.getByText('范围：会议A')).toBeVisible()
  expect(input()).toHaveValue('原始草稿')
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: '新建' })) })
  expect(input()).toHaveValue('')
  await open('A')
  expect(input()).toHaveValue('原始草稿')
})

it('restores failed first questions before and after a session ID is assigned', async () => {
  const { chat, history, create, ask } = fixture()
  history.length = 0
  create.mockRejectedValueOnce(new Error('创建失败'))
  ask.mockRejectedValueOnce(new Error('提问失败'))
  render(chat(null))
  await act(async () => {})
  edit('初次提问')
  await act(async () => { send() })
  expect(input()).toHaveValue('初次提问')
  expect(ask).not.toHaveBeenCalled()
  await act(async () => { send() })
  expect(ask).toHaveBeenCalledWith(expect.objectContaining({ session_id: 'C', question: '初次提问' }))
  expect(input()).toHaveValue('初次提问')
})

it.each(['', '更新后的输入'])('restores a failure only into its own empty draft, newer input "%s"', async newer => {
  const { chat, ask } = fixture()
  const delayed = deferred()
  ask.mockReturnValueOnce(delayed.promise)
  render(chat())
  await screen.findByText('范围：会议A')
  edit('未送达的提问')
  send()
  await waitFor(() => expect(ask).toHaveBeenCalledTimes(1))
  if (newer) edit(newer)
  await act(async () => { delayed.reject(new Error('请求失败')) })
  expect(input()).toHaveValue(newer || '未送达的提问')
  await open('B')
  expect(input()).toHaveValue('')
  await open('A')
  expect(input()).toHaveValue(newer || '未送达的提问')
})

it('does not attach text entered during cold loading to the first history session', async () => {
  const { chat, load, ask } = fixture()
  const delayed = deferred()
  load.mockReturnValueOnce(delayed.promise)
  render(chat(null))
  await waitFor(() => expect(load).toHaveBeenCalledWith('A'))
  edit('冷启动的新问题')
  await act(async () => { delayed.resolve({ session_id: 'A', meeting_id: 'A', turns: [] }) })
  expect(input()).toHaveValue('冷启动的新问题')
  await act(async () => { send() })
  expect(ask).toHaveBeenCalledWith({ session_id: 'C', scope_meeting_id: null, question: '冷启动的新问题' })
})

it('lets the new session submit before the previous request settles, ignoring its late failure', async () => {
  const { chat, ask } = fixture()
  const delayed = deferred()
  ask.mockReturnValueOnce(delayed.promise)
  const view = render(chat())
  await screen.findByText('范围：会议A')
  edit('A 请求')
  send()
  await waitFor(() => expect(ask).toHaveBeenCalledTimes(1))
  view.rerender(chat('B'))
  await screen.findByText('范围：会议B')
  expect(input()).toHaveValue('')
  edit('B 请求')
  await act(async () => { send() })
  expect(ask).toHaveBeenLastCalledWith(expect.objectContaining({ session_id: 'B', question: 'B 请求' }))
  edit('新的 B 草稿')
  await act(async () => { delayed.reject(new Error('过期的 A 错误')) })
  expect(input()).toHaveValue('新的 B 草稿')
  expect(screen.queryByText('过期的 A 错误')).toBeNull()
  expect(ask).toHaveBeenCalledTimes(2)
})

it('does not resurrect drafts after deletion or unmount, even on cold re-entry', async () => {
  const { chat, history } = fixture()
  const view = render(chat())
  await screen.findByText('范围：会议A')
  edit('删除前的草稿')
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: '删除会话' })) })
  expect(screen.getByText('范围：会议B')).toBeVisible()
  expect(input()).toHaveValue('')
  history.push('A')
  view.rerender(chat('B'))
  view.rerender(chat('A'))
  await screen.findByText('范围：会议A')
  expect(input()).toHaveValue('')
  edit('卸载前未提交')
  view.unmount()
  render(chat())
  await screen.findByText('范围：会议A')
  expect(input()).toHaveValue('')
})

it('follows the latest explicit scope across reloads, including an explicit all with a single citation', async () => {
  const { chat, load, ask } = fixture()
  load.mockResolvedValueOnce({
    session_id: 'A', meeting_id: null, turns: [
      { turn_id: 't1', status: 'answered', meeting_id: 'C', scope_explicit: true },
      { turn_id: 't2', status: 'answered', meeting_id: 'B', scope_explicit: true },
    ],
  }).mockResolvedValueOnce({
    session_id: 'B', meeting_id: 'B', turns: [
      { turn_id: 't3', status: 'answered', meeting_id: null, scope_explicit: true,
        source_meeting_id: 'C', citations: [{ meeting_id: 'C', title: '会议C' }] },
    ],
  })
  render(chat())
  await waitFor(() => expect(load).toHaveBeenCalledWith('A'))
  expect(screen.getByText('范围：会议B')).toBeVisible()
  edit('追问同一场')
  await act(async () => { send() })
  expect(ask).toHaveBeenLastCalledWith({ session_id: 'A', scope_meeting_id: 'B', question: '追问同一场' })
  await open('B')
  expect(screen.getByText('范围：全部会议与已授权记忆')).toBeVisible()
  edit('跨场比较')
  await act(async () => { send() })
  expect(ask).toHaveBeenLastCalledWith({ session_id: 'B', scope_meeting_id: null, question: '跨场比较' })
})

it('restores a draft together with its local scope, even when the history origin is different', async () => {
  const { chat, ask } = fixture()
  render(chat())
  await screen.findByText('范围：会议A')
  chooseScope('会议C')
  edit('单场预算')
  await open('B')
  chooseScope('全部会议')
  edit('全部会议的预算')
  await open('A')
  expect(input()).toHaveValue('单场预算')
  expect(screen.getByText('范围：会议C')).toBeVisible()
  await act(async () => { send() })
  expect(ask).toHaveBeenLastCalledWith({ session_id: 'A', scope_meeting_id: 'C', question: '单场预算' })
  await open('B')
  expect(input()).toHaveValue('全部会议的预算')
  expect(screen.getByText('范围：全部会议与已授权记忆')).toBeVisible()
})

it('keeps unsent empty-session drafts reachable without moving them to another new session or sending text', async () => {
  const { chat, create, load, ask } = fixture()
  create.mockResolvedValueOnce({ session_id: 'fresh1' }).mockResolvedValueOnce({ session_id: 'fresh2' })
  render(chat())
  await screen.findByText('范围：会议A')
  await startNew()
  expect(screen.getByText('范围：会议A')).toBeVisible()
  chooseScope('会议C')
  edit('预算草稿')
  await open('B')
  expect(input()).toHaveValue('')
  await startNew()
  expect(input()).toHaveValue('')
  expect(ask).not.toHaveBeenCalled()
  expect(screen.queryByText('预算草稿')).toBeNull()
  load.mockResolvedValueOnce({ session_id: 'fresh1', meeting_id: 'A', turns: [] })
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: /未发送草稿/ })) })
  expect(input()).toHaveValue('预算草稿')
  expect(screen.getByText('范围：会议C')).toBeVisible()
  await act(async () => { send() })
  expect(ask).toHaveBeenCalledExactlyOnceWith({ session_id: 'fresh1', scope_meeting_id: 'C', question: '预算草稿' })
  expect(screen.queryByRole('button', { name: /未发送草稿/ })).toBeNull()
})

it('keeps the pre-session draft reachable while a cold history load is superseded', async () => {
  const { chat, load, ask } = fixture()
  const delayed = deferred()
  load.mockReturnValueOnce(delayed.promise)
  render(chat(null))
  await waitFor(() => expect(load).toHaveBeenCalledWith('A'))
  chooseScope('会议C')
  edit('新会话的第一问')
  await open('B')
  await act(async () => { delayed.resolve({ session_id: 'A', meeting_id: 'A', turns: [] }) })
  expect(input()).toHaveValue('')
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: /未发送草稿/ })) })
  expect(input()).toHaveValue('新会话的第一问')
  expect(screen.getByText('范围：会议C')).toBeVisible()
  await act(async () => { send() })
  expect(ask).toHaveBeenCalledExactlyOnceWith({ session_id: 'C', scope_meeting_id: 'C', question: '新会话的第一问' })
})

it.each([
  { status: 'forgotten', scope_explicit: true, meeting_id: null },
  { status: 'answered', scope_explicit: true, meeting_id: 'deleted' },
  { status: 'answered', scope_explicit: true },
])('requires an explicit replacement for a missing scope without falling back to any earlier meeting (%j)', async last => {
  const { chat, load, ask } = fixture()
  load.mockResolvedValueOnce({ session_id: 'A', meeting_id: null, turns: [
    { turn_id: 'earlier', status: 'answered', scope_explicit: true, meeting_id: 'B' },
    { turn_id: 'last', ...last },
  ] })
  render(chat())
  await waitFor(() => expect(load).toHaveBeenCalledWith('A'))
  edit('保留但不发送')
  expect(screen.getByRole('button', { name: '发送' })).toBeDisabled()
  fireEvent.keyDown(input(), { key: 'Enter' })
  fireEvent.submit(document.getElementById('ask-form')!)
  expect(input()).toHaveValue('保留但不发送')
  expect(ask).not.toHaveBeenCalled()
  chooseScope('会议C')
  await act(async () => { send() })
  expect(ask).toHaveBeenCalledExactlyOnceWith({ session_id: 'A', scope_meeting_id: 'C', question: '保留但不发送' })
})

it('keeps a still-present scope after an evidence revision, and blocks if that meeting disappears', async () => {
  const { chat, load, ask } = fixture()
  load.mockResolvedValueOnce({ session_id: 'A', meeting_id: null, turns: [
    { turn_id: 'last', status: 'forgotten', scope_explicit: true, meeting_id: 'B' },
  ] })
  const view = render(chat())
  await waitFor(() => expect(load).toHaveBeenCalledWith('A'))
  expect(screen.getByText('范围：会议B')).toBeVisible()
  edit('待核对')
  view.rerender(chat('A', ['A', 'C']))
  expect(screen.queryByText('范围：全部会议与已授权记忆')).toBeNull()
  expect(screen.getByRole('button', { name: '发送' })).toBeDisabled()
  expect(ask).not.toHaveBeenCalled()
  chooseScope('全部会议')
  await act(async () => { send() })
  expect(ask).toHaveBeenCalledExactlyOnceWith({ session_id: 'A', scope_meeting_id: null, question: '待核对' })
})

it('waits for the authorized display before inferring the scope of a pending answer', async () => {
  const { chat, load, ask } = fixture()
  load.mockResolvedValueOnce({ session_id: 'A', meeting_id: null, turns: [],
    pending_answer: { turn_id: 'pending', status: 'ready' } })
  ask.mockResolvedValueOnce({ turn_id: 'pending', status: 'answered', answer: '已核对',
    meeting_id: 'B', scope_explicit: true })
  render(chat())
  const display = await screen.findByRole('button', { name: '查看已生成的回答' })
  edit('确认后再问')
  expect(screen.getByRole('button', { name: '发送' })).toBeDisabled()
  await act(async () => { fireEvent.click(display) })
  expect(ask).toHaveBeenCalledExactlyOnceWith({ session_id: 'A', turn_id: 'pending', display: true })
  expect(screen.getByText('范围：会议B')).toBeVisible()
  expect(input()).toHaveValue('确认后再问')
  expect(screen.getByRole('button', { name: '发送' })).toBeEnabled()
})

it('allows a fresh chat after deletion but never converts an unresolved draft to all meetings', async () => {
  const { chat, load, create, ask } = fixture()
  load.mockResolvedValueOnce({ session_id: 'A', meeting_id: null, turns: [
    { turn_id: 'last', status: 'forgotten', scope_explicit: true, meeting_id: null },
  ] })
  render(chat())
  await waitFor(() => expect(load).toHaveBeenCalledWith('A'))
  await startNew()
  expect(create).toHaveBeenCalledOnce()
  edit('新建后暂未选择')
  expect(screen.getByRole('button', { name: '发送' })).toBeDisabled()
  await open('B')
  load.mockResolvedValueOnce({ session_id: 'C', meeting_id: null, turns: [] })
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: /未发送草稿/ })) })
  expect(input()).toHaveValue('新建后暂未选择')
  expect(screen.getByRole('button', { name: '发送' })).toBeDisabled()
  chooseScope('会议B')
  await act(async () => { send() })
  expect(ask).toHaveBeenCalledExactlyOnceWith({ session_id: 'C', scope_meeting_id: 'B', question: '新建后暂未选择' })
})

it('does not reuse a previously sent all-meeting choice after the latest turn is redacted', async () => {
  const { chat, load, ask } = fixture()
  render(chat())
  await screen.findByText('范围：会议A')
  chooseScope('全部会议')
  edit('第一轮')
  ask.mockResolvedValueOnce({ status: 'local', turn_id: 't1', meeting_id: null, scope_explicit: true })
  await act(async () => { send() })
  await open('B')
  load.mockResolvedValueOnce({ session_id: 'A', meeting_id: null, turns: [
    { turn_id: 't1', status: 'forgotten', scope_explicit: true, meeting_id: null },
  ] })
  await open('A')
  edit('不要自动扩大')
  expect(screen.getByRole('button', { name: '发送' })).toBeDisabled()
  expect(ask).toHaveBeenCalledOnce()
})

it('keeps legacy implicit meeting scope and ignores citations when choosing the next scope', async () => {
  const { chat, load, ask } = fixture()
  load.mockResolvedValueOnce({ session_id: 'A', meeting_id: 'B', turns: [
    { turn_id: 'legacy', status: 'answered', source_meeting_id: 'C', citations: [{ meeting_id: 'C' }] },
  ] })
  render(chat())
  await screen.findByText('范围：会议B')
  edit('沿用旧版范围')
  await act(async () => { send() })
  expect(ask).toHaveBeenCalledExactlyOnceWith({ session_id: 'A', scope_meeting_id: 'B', question: '沿用旧版范围' })
})

it('does not resurrect an older explicit all when a later implicit turn followed the origin', async () => {
  const { chat, load, ask } = fixture()
  load.mockResolvedValueOnce({ session_id: 'A', meeting_id: 'B', turns: [
    { turn_id: 'all', status: 'answered', scope_explicit: true, meeting_id: null },
    { turn_id: 'legacy', status: 'answered', scope_explicit: false, meeting_id: 'B' },
  ] })
  render(chat())
  await waitFor(() => expect(load).toHaveBeenCalledWith('A'))
  edit('旧客户端沿用单场')
  await act(async () => { send() })
  expect(ask).toHaveBeenCalledExactlyOnceWith({ session_id: 'A', scope_meeting_id: 'B', question: '旧客户端沿用单场' })
})

it('requires a fresh choice if the session origin is missing and no turn supplies one', async () => {
  const { chat, load, ask } = fixture()
  load.mockResolvedValueOnce({ session_id: 'A', turns: [] })
  render(chat())
  await waitFor(() => expect(load).toHaveBeenCalledWith('A'))
  edit('不确定原范围')
  expect(screen.getByRole('button', { name: '发送' })).toBeDisabled()
  expect(ask).not.toHaveBeenCalled()
})

it('does not let a cached all-meeting draft override a newly missing meeting', async () => {
  const { chat, load, ask } = fixture()
  render(chat())
  await screen.findByText('范围：会议A')
  chooseScope('全部会议')
  edit('等我确认新范围')
  await open('B')
  load.mockResolvedValueOnce({ session_id: 'A', meeting_id: 'A', turns: [
    { turn_id: 'deleted', status: 'answered', scope_explicit: true, meeting_id: 'deleted' },
  ] })
  await open('A')
  expect(input()).toHaveValue('等我确认新范围')
  expect(screen.getByRole('button', { name: '发送' })).toBeDisabled()
  chooseScope('全部会议')
  await act(async () => { send() })
  expect(ask).toHaveBeenCalledExactlyOnceWith({ session_id: 'A', scope_meeting_id: null, question: '等我确认新范围' })
})
