import {cleanup, fireEvent, render, screen} from '@testing-library/react'
import {afterEach, expect, it, vi} from 'vitest'
import {SpeakerLiveMatch} from '../components/meeting/SpeakerLiveMatch'

afterEach(cleanup)

it('distinguishes an expired review from an anonymous match and hides decision controls', async () => {
  const api = vi.fn(async (path: string) => path.endsWith('/permission')
    ? {state: 'live_match', use_version: 1, expires_at: Math.floor(Date.now()/1000) + 60, may_enable: false}
    : {state: 'expired', use_version: 1})
  render(<SpeakerLiveMatch api={api as never} meetingId="qa" current={() => true}/>)
  expect(api).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', {name: /本场实时核对/}))
  expect(await screen.findByText(/本次核对时限已过/)).toBeVisible()
  expect(screen.queryByText(/这段无法确定是谁/)).toBeNull()
  expect(screen.queryByRole('button', {name: '确认仅本句'})).toBeNull()
  expect(screen.getByRole('button', {name: /撤回本场实时比对/})).toBeEnabled()
})
