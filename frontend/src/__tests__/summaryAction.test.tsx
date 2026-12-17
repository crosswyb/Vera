import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { SummaryAction } from '../components/meeting/SummaryAction'

// JSDOM has no Web Animations timeline; the UI SDK still owns dialog behavior.
if (!Element.prototype.getAnimations) {
  Object.defineProperty(Element.prototype, 'getAnimations', { configurable: true, value: () => [] })
}

afterEach(cleanup)

it('waits for a conscious decision in the real alert dialog before asking to regenerate', async () => {
  const generate = vi.fn().mockResolvedValue(undefined)
  render(<SummaryAction action="regenerate" confirmUncertain onGenerate={generate} />)
  const open = screen.getByRole('button', { name: '按最新转写重新生成' })
  fireEvent.click(open)
  expect(await screen.findByRole('alertdialog', { name: '上次结果未知，仍要重新生成？' })).toBeVisible()
  expect(generate).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: '取消' }))
  await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
  expect(generate).not.toHaveBeenCalled()

  fireEvent.click(open)
  await screen.findByRole('alertdialog')
  fireEvent.click(screen.getByRole('button', { name: '仍要重新生成' }))
  expect(generate).toHaveBeenCalledExactlyOnceWith(true)
})
