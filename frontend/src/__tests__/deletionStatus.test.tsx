import { fireEvent, render, screen, within } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { MeetingsView } from '../components/views/MeetingsView'

it('offers only an owner retry for a failed deletion without opening a meeting', () => {
  const onDeleteMeeting = vi.fn()
  const onOpenMeeting = vi.fn()
  const retry = { id: 'synthetic-deletion', title: '会议删除未完成', state: 'delete_failed', created_at: 5 }
  const props = {
    meetings: [{ id: 'synthetic-normal', title: '仍可打开的会', state: 'ended' }],
    deletionStatus: [retry], isOwner: true, searchQuery: '', refreshFailed: false,
    effectiveTheme: 'light' as const, serverOffsetMs: 0, nowMs: 0,
    onRetryRefresh: vi.fn(), onOpenMeeting, onOpenNewMeeting: vi.fn(), onOpenImportAudio: vi.fn(),
    onTryDemo: vi.fn(), onOpenFirstSetup: vi.fn(), onRenameMeeting: vi.fn(), onDeleteMeeting,
  }
  const view = render(<MeetingsView {...props} />)
  const notice = screen.getByRole('region', { name: '未完成的会议删除' })
  expect(within(notice).getByText(/会议内容已停止访问/)).toBeInTheDocument()
  fireEvent.click(within(notice).getByRole('button', { name: '重试删除' }))
  expect(onDeleteMeeting).toHaveBeenCalledWith(retry)
  expect(onOpenMeeting).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: '仍可打开的会' }))
  expect(onOpenMeeting).toHaveBeenCalledWith('synthetic-normal')
  view.rerender(<MeetingsView {...props} isOwner={false} />)
  expect(screen.queryByRole('button', { name: '重试删除' })).not.toBeInTheDocument()
})
