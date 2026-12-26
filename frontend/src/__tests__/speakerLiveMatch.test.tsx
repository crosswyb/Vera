import {act, cleanup, fireEvent, render, screen} from '@testing-library/react'
import {afterEach, expect, it, vi} from 'vitest'
import {SpeakerLiveMatch} from '../components/meeting/SpeakerLiveMatch'

import {SpeakerEpoch, SpeakerViewFence} from '../components/meeting/SpeakerViewFence'
import {SpeakerEnrollment} from '../components/meeting/SpeakerEnrollment'

afterEach(() => { cleanup(); vi.useRealTimers() })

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

it('shows distinct non-identifying copy for stale authority and unconsented new recording rounds', async () => {
  for (const [state, pattern] of [
    ['stale', /授权、档案或原话已变化/],
    ['needs_reconsent', /本轮新录音尚未授权实时比对/],
  ] as const) {
    const api = vi.fn(async (path: string) => path.endsWith('/permission')
      ? {state: 'live_match', use_version: 1, expires_at: Math.floor(Date.now()/1000) + 60, may_enable: false}
      : {state, use_version: 1})
    render(<SpeakerLiveMatch api={api as never} meetingId="qa" current={() => true}/>)
    fireEvent.click(screen.getByRole('button', {name: /本场实时核对/}))
    expect(await screen.findByText(pattern)).toBeVisible()
    expect(screen.queryByText(/这段无法确定是谁/)).toBeNull()
    expect(screen.queryByRole('button', {name: '确认仅本句'})).toBeNull()
    expect(screen.getByRole('button', {name: /撤回本场实时比对/})).toBeEnabled()
    cleanup()
  }
})

it('keeps SpeakerLiveMatch open inside SpeakerViewFence(preserveShell) across privacy-status generation bumps', async () => {
  vi.useFakeTimers()
  try {
    let stamp = 'a'.repeat(64)
    const api = vi.fn(async (path: string) => {
      if (path === '/live/v2/speaker-privacy-status') return {available: true, stamp}
      if (path.endsWith('/permission')) {
        return {state: 'live_match', use_version: 1, expires_at: Math.floor(Date.now()/1000) + 60, may_enable: false}
      }
      return {state: 'suggested', use_version: 1, display_name: stamp.startsWith('a') ? '合成一' : '合成二',
        reference: {segment_id: 'qa', revision: 1}, task_id: 'a'.repeat(32), decision_version: 'b'.repeat(64)}
    })
    render(<SpeakerViewFence preserveShell api={api as never}><SpeakerLiveMatch api={api as never} meetingId="qa" current={() => true}/></SpeakerViewFence>)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    fireEvent.click(screen.getByRole('button', {name: /本场实时核对/}))
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(screen.getByText(/合成一/)).toBeVisible()
    stamp = 'b'.repeat(64)
    await act(async () => { await vi.advanceTimersByTimeAsync(700) })
    expect(screen.getByText(/合成二/)).toBeVisible()
    expect(screen.getByRole('button', {name: '收起实时核对'})).toHaveAttribute('aria-expanded', 'true')
  } finally {
    vi.useRealTimers()
  }
})

it('blocks comparison enrollment unless room environment is explicitly selected', async () => {
  const api = vi.fn(async (path: string) => {
    if (path === '/live/v2/speaker-profiles') return {voice_matching: 'not_validated', profiles: []}
    if (path.endsWith('/speaker-live-match/targets')) return {targets: [{meeting_id: 'live-1', title: '合成 QA · 会中数字输入'}]}
    return {voice_matching: 'not_validated', results: [{state: 'waiting_vault'}]}
  })
  const sources = [{
    item: {segment_id: 's1', revision: 1, state: 'confirmed' as const, display_name: '合成归档样本', attribution_version: 1},
    text: '四秒合成原话',
  }]
  render(<SpeakerEnrollment api={api as never} meetingId="arch" grant={1} current={() => true} sources={sources} liveSelections/>)
  fireEvent.click(screen.getByRole('button', {name: '另行登记声音样本…'}))
  fireEvent.click(await screen.findByRole('checkbox', {name: /四秒合成原话/}))
  fireEvent.change(screen.getByLabelText(/保存到/), {target: {value: 'new'}})
  fireEvent.change(screen.getByLabelText(/本人同意的本地凭据编号/), {target: {value: 'local-qa-room-check-001'}})
  fireEvent.change(screen.getByLabelText(/保管截至/), {target: {value: new Date(Date.now() + 86400000).toISOString().slice(0, 16)}})
  fireEvent.click(screen.getByRole('button', {name: '查看已开启实时授权的合成会议'}))
  fireEvent.change(await screen.findByLabelText(/允许此样本在指定会中实时比对/), {target: {value: 'live-1'}})
  expect(screen.getByText(/合成比对仅支持「会议室」录音环境/)).toBeVisible()
  expect(screen.getByRole('button', {name: '核对所选保管范围'})).toBeDisabled()
  fireEvent.change(screen.getByLabelText(/录音环境/), {target: {value: 'room'}})
  expect(screen.getByRole('button', {name: '核对所选保管范围'})).toBeEnabled()
  fireEvent.click(screen.getByRole('button', {name: '核对所选保管范围'}))
  expect(screen.getByText(/环境：会议室/)).toBeVisible()
})
