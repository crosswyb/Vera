import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { VeraChatView } from '../components/views/VeraChatView'
import type { AskPendingAnswer, AskTurn } from '../lib/types'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

it('checks unfinished status, then displays only on the visible original session without resending', async () => {
  const sid = 'a'.repeat(32)
  const other = 'c'.repeat(32)
  const turnId = 'b'.repeat(32)
  let pending: AskPendingAnswer | undefined = { turn_id: turnId, status: 'working' }
  let saved: AskTurn[] = []
  const answer = '这条已经算好的答复，只在原会话显示。'
  const api = vi.fn(async (path: string, request?: { body?: unknown }) => {
    if (path === '/live/v2/ask/models') return { profiles: [] }
    if (path === '/live/v2/ask/sessions') {
      return {
        sessions: [
          { session_id: sid, title: '原会话', pending_answer: pending?.status },
          { session_id: other, title: '另一个会话' },
        ],
      }
    }
    if (path === `/live/v2/ask/session/${sid}`) {
      return { session_id: sid, meeting_id: null, turns: saved, pending_answer: pending }
    }
    if (path === `/live/v2/ask/session/${other}`) {
      return { session_id: other, meeting_id: null, turns: [] }
    }
    if (path === '/live/v2/ask') {
      expect(request?.body).toEqual({ session_id: sid, turn_id: turnId, display: true })
      pending = undefined
      saved = [{ turn_id: turnId, status: 'answered', question: '原问题', answer }]
      return saved[0]
    }
    throw new Error(`unexpected local fixture request ${path}`)
  })
  const post = () => api.mock.calls.filter(([path]) => path === '/live/v2/ask')
  render(
    <VeraChatView
      api={api as never}
      meetings={[]}
      onNotify={vi.fn()}
      onOpenSettingsAI={vi.fn()}
      onOpenTranscriptSource={vi.fn()}
      onOpenSummaryRevision={vi.fn()}
      onOpenAnswerFeedback={vi.fn()}
    />,
  )

  const check = await screen.findByRole('button', { name: '检查回答进度' })
  expect(post()).toHaveLength(0)
  pending = { turn_id: turnId, status: 'ready' }
  fireEvent.click(check)
  await screen.findByRole('button', { name: '查看已生成的回答' })
  expect(post()).toHaveLength(0)
  expect(screen.queryByText(answer)).toBeNull()

  fireEvent.click(screen.getByRole('button', { name: '另一个会话' }))
  await screen.findByText('向 Vera 追问会议结论、历史口径与依据')
  expect(screen.queryByRole('button', { name: '查看已生成的回答' })).toBeNull()
  expect(post()).toHaveLength(0)

  fireEvent.click(screen.getByRole('button', { name: /原会话/ }))
  const recover = await screen.findByRole('button', { name: '查看已生成的回答' })
  const visibility = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
  fireEvent.click(recover)
  expect(post()).toHaveLength(0)

  visibility.mockReturnValue(false)
  fireEvent.click(recover)
  expect(await screen.findByText(answer)).toBeVisible()
  expect(post()).toHaveLength(1)
  expect(screen.queryByRole('button', { name: '查看已生成的回答' })).toBeNull()
})
