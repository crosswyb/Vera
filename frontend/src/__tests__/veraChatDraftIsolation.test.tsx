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
  const chat = (initialSessionId: string | null = 'A') => (
    <VeraChatView
      api={api as never}
      meetings={['A', 'B', 'C'].map(id => ({ id, title: '会议' + id, state: 'active' as const }))}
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

const input = () => screen.getByLabelText('向 Vera 提问')
const edit = (value: string) => fireEvent.change(input(), { target: { value } })
const send = () => fireEvent.click(screen.getByRole('button', { name: '发送' }))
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
