import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { TranscriptReadingActions } from '../components/meeting/TranscriptReadingActions'

afterEach(cleanup)

it('does not expose stale/unfinished originals as a current reading copy', () => {
  const action = vi.fn()
  const { rerender } = render(<TranscriptReadingActions nativeAvailable onAction={action} reading={{ state: 'pending' }} />)
  expect(screen.getByRole('status')).toHaveTextContent('正在核对收尾')
  expect(screen.queryByRole('button')).not.toBeInTheDocument()
  rerender(<TranscriptReadingActions nativeAvailable onAction={action} reading={{ state: 'save_failed' }} />)
  fireEvent.click(screen.getByRole('button', { name: '重试保存阅读版' }))
  expect(action).toHaveBeenCalledWith('retry', undefined)
})

it('requests Finder verification for the exact current name and permits only a new copy after external changes', async () => {
  const action = vi.fn().mockResolvedValueOnce('file_changed').mockResolvedValueOnce(undefined)
  render(<TranscriptReadingActions nativeAvailable onAction={action}
    reading={{ state: 'ready', filename: '02-转写阅读版-v2.html', version: 2, segment_count: 87 }} />)
  expect(screen.getByRole('status')).toHaveTextContent('02-转写阅读版-v2.html')
  fireEvent.click(screen.getByRole('button', { name: '在 Finder 打开本场文件夹' }))
  const retry = await screen.findByRole('button', { name: '重试保存阅读版' })
  expect(action).toHaveBeenNthCalledWith(1, 'open', '02-转写阅读版-v2.html')
  expect(screen.getByRole('status')).toHaveTextContent('在应用外修改')
  fireEvent.click(retry)
  expect(action).toHaveBeenNthCalledWith(2, 'retry', undefined)
  await screen.findByRole('button', { name: '重试保存阅读版' })
})

it.each([false, true])('failed original offers only explicit original archive recovery (compact=%s)', async (compact) => {
  const action = vi.fn().mockResolvedValue(undefined)
  render(<TranscriptReadingActions nativeAvailable compact={compact} onAction={action}
    reading={{ state: 'save_failed', failure: 'original' }} />)
  fireEvent.click(screen.getByRole('button', { name: '重试保存原始转写' }))
  expect(action).toHaveBeenCalledWith('retry_original', undefined)
  expect(screen.queryByRole('button', { name: '重试保存阅读版' })).toBeNull()
  await screen.findByRole('button', { name: '重试保存原始转写' })
})

it('compact import shows non-anonymization guidance only when current authority is available', () => {
  const reading = { state: 'ready', filename: '02-转写阅读版.html', version: 1, segment_count: 3 } as const
  const action = vi.fn()
  const { rerender } = render(<TranscriptReadingActions nativeAvailable compact reading={reading} onAction={action} />)
  expect(screen.getByText('HTML 未脱敏，转发前请核对。')).toBeInTheDocument()
  rerender(<TranscriptReadingActions nativeAvailable compact reading={reading} onAction={action} evidenceReady={false} />)
  expect(screen.queryByText(reading.filename)).toBeNull()
  expect(screen.queryByRole('button')).toBeNull()
})
