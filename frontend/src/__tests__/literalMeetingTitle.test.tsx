import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { MarkdownView } from '../components/common/MarkdownView'
import { VeraChatView } from '../components/views/VeraChatView'

afterEach(cleanup)

it('retains ordinary Markdown but renders a stored local title range literally', () => {
  const title = '[计划书](https://example.invalid/local-title) **周会**'
  const prefix = '📌「'
  const start = Array.from(prefix).length
  const end = start + Array.from(title).length
  const content = prefix + title + '」；参见 [公开规范](https://example.invalid/standard)。'
  render(<MarkdownView content={content} literalRanges={[[start, end]]} />)
  expect(screen.getByText(/计划书.*\*\*周会\*\*/)).toBeVisible()
  expect(screen.queryByRole('link', { name: '计划书' })).toBeNull()
  expect(screen.getByRole('link', { name: '公开规范' })).toHaveAttribute('href', 'https://example.invalid/standard')
})

it('also keeps a legacy title literal without disabling its verified transcript jump', async () => {
  const title = '[资料](https://example.invalid/old-title)'
  const sid = 'a'.repeat(32)
  const locate = vi.fn()
  const api = vi.fn(async (path: string) => {
    if (path === '/live/v2/ask/models') return { profiles: [] }
    if (path === '/live/v2/ask/sessions') return { sessions: [{ session_id: sid }] }
    if (path === '/live/v2/ask/session/' + sid) {
      return { session_id: sid, turns: [{
        turn_id: 'b'.repeat(32), status: 'answered', answer: '历史回答提及「' + title + '」。',
        citations: [{ meeting_id: 'mid', segment_id: 'seg', title, text: '实际的合成原话。' }],
        coverage: [{ meeting_id: 'mid', title }],
      }] }
    }
    throw new Error('Unexpected request from fixture')
  })
  render(<VeraChatView api={api as never} meetings={[]} onNotify={vi.fn()} onOpenSettingsAI={vi.fn()}
    onOpenTranscriptSource={locate} onOpenSummaryRevision={vi.fn()} onOpenAnswerFeedback={vi.fn()} />)
  expect(await screen.findByText('历史回答提及「' + title + '」。')).toBeVisible()
  expect(screen.queryByRole('link', { name: '资料' })).toBeNull()
  screen.getByRole('button', { name: title }).click()
  expect(locate).toHaveBeenCalledExactlyOnceWith('mid', 'seg')
})


it('renders the exact known legacy title as a nested-bracket link label without altering its explicit target', async () => {
  const sid = 'c'.repeat(32)
  const title = '阶段 **会审** [一期]（材料）'
  const href = 'https://example.invalid/record'
  const locate = vi.fn()
  const api = vi.fn(async (path: string) => {
    if (path === '/live/v2/ask/models') return { profiles: [] }
    if (path === '/live/v2/ask/sessions') return { sessions: [{ session_id: sid }] }
    if (path === '/live/v2/ask/session/' + sid) return {
      session_id: sid, turns: [{
        turn_id: 'd'.repeat(32), status: 'answered',
        answer: '记录：[' + title + '](' + href + ')；引用《' + title +
          '》；并列资料 [公开说明](https://example.invalid/handbook)。',
        citations: [{ meeting_id: 'mid', segment_id: 'seg', title, text: '合成引文。' }],
      }],
    }
    throw new Error('Unexpected request from fixture')
  })
  render(<VeraChatView api={api as never} meetings={[]} onNotify={vi.fn()} onOpenSettingsAI={vi.fn()}
    onOpenTranscriptSource={locate} onOpenSummaryRevision={vi.fn()} onOpenAnswerFeedback={vi.fn()} />)
  expect(await screen.findByRole('link', { name: title })).toHaveAttribute('href', href)
  expect(screen.getByRole('link', { name: '公开说明' })).toHaveAttribute('href', 'https://example.invalid/handbook')
  expect(screen.getByText('；引用《' + title + '》；并列资料 ', { exact: false })).toBeVisible()
  screen.getByRole('button', { name: title }).click()
  expect(locate).toHaveBeenCalledExactlyOnceWith('mid', 'seg')
})

it('opens the local finished-card basis, never treating it as a quote or rich text', async () => {
  const sid = 'a'.repeat(32)
  const text = '样机验收须附[复核单](https://example.invalid/form)。'
  const api = vi.fn(async (path: string) => {
    if (path === '/live/v2/ask/models') return { profiles: [] }
    if (path === '/live/v2/ask/sessions') return { sessions: [{ session_id: sid }] }
    if (path === '/live/v2/ask/session/' + sid) return { session_id: sid, turns: [{
      turn_id: 'b'.repeat(32), status: 'answered', question: '样机验收要带什么？',
      answer: text, citations: [], memory_basis: [{ id: 'card', version: 3, text, scope: '合成试点', effective_on: '2026-08-01' }],
    }] }
    throw new Error('Unexpected route')
  })
  render(<VeraChatView api={api as never} meetings={[]} onNotify={vi.fn()} onOpenSettingsAI={vi.fn()}
    onOpenTranscriptSource={vi.fn()} onOpenSummaryRevision={vi.fn()} onOpenAnswerFeedback={vi.fn()} />)
  const summary = await screen.findByText('依据：业务记忆（不是会议原话）')
  summary.click()
  expect(summary.closest('details')).toHaveAttribute('open')
  expect(screen.getByText(/合成试点.*2026-08-01.*版本 3/)).toBeVisible()
  expect(screen.queryByRole('link', { name: '复核单' })).toBeNull()
})

it('decodes numeric ASCII punctuation entities from minutes_v2 Markdown literally without enabling links', () => {
  const md = [
    '# Suite03&#45;07&#45;08 验收测试 · 会议纪要',
    '',
    '- 核对 &#91;链接文本&#93;&#40;https&#58;//example.invalid&#41; 与 `&#45;` 原文',
  ].join('\n')
  render(<MarkdownView content={md} />)
  expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('Suite03-07-08 验收测试 · 会议纪要')
  expect(screen.getByText(/核对 \[链接文本\]\(https:\/\/example\.invalid\)/)).toBeVisible()
  expect(screen.queryByRole('link')).toBeNull()
  expect(screen.getByText('&#45;').tagName).toBe('CODE')
})
