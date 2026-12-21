import {cleanup, fireEvent, render, screen} from '@testing-library/react'
import {afterEach, expect, it, vi} from 'vitest'
import {SpeakerLiveMatch} from '../components/meeting/SpeakerLiveMatch'

import {SpeakerEpoch} from '../components/meeting/SpeakerViewFence'

afterEach(cleanup)

it('keeps the panel open across a new recording but drops the old identity and actions', async () => {
  let version = 1
  const api = vi.fn(async (path: string) => {
    if (path.endsWith('/permission')) {
      return {state: 'live_match', use_version: version, expires_at: Math.floor(Date.now()/1000)+60, may_enable: false}
    }
    return {state: 'suggested', use_version: version, display_name: version === 1 ? '合成甲' : '合成乙',
      reference: {segment_id: 'qa', revision: version}, task_id: 'a'.repeat(32), decision_version: 'b'.repeat(64)}
  })
  const panel = () => <SpeakerEpoch.Provider value={version}>
    <SpeakerLiveMatch api={api as never} meetingId="qa" current={() => true}/>
  </SpeakerEpoch.Provider>
  const view = render(panel())
  fireEvent.click(screen.getByRole('button', {name: /本场实时核对/}))
  expect(await screen.findByText(/合成甲/)).toBeVisible()
  version++
  view.rerender(panel())
  expect(screen.queryByText(/合成甲/)).toBeNull()
  expect(screen.queryByRole('button', {name: '确认仅本句'})).toBeNull()
  expect(await screen.findByText(/合成乙/)).toBeVisible()
  fireEvent.blur(window)
  expect(screen.queryByText(/合成乙/)).toBeNull()
  expect(screen.getByRole('button', {name: /本场实时核对/})).toHaveAttribute('aria-expanded','false')
})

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
