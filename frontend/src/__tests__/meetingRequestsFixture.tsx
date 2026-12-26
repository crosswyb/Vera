import { vi } from 'vitest'
import { act, cleanup, fireEvent, render } from '@testing-library/react'
import { App } from '../App'

export const alpha = { id: 'a', title: '示例甲', state: 'ended' }
export const beta = { id: 'b', title: '示例乙', state: 'ended' }
export const snapshot = (meeting = alpha, generation = 1) => ({
  meeting: { ...meeting, summary: { state: 'completed', generation } },
  segments: [],
  documents: [],
  questions: [],
})

export function deferred() {
  let resolve!: (res: Response) => void
  let reject!: (err: Error) => void
  const response = new Promise<Response>((done, fail) => { resolve = done; reject = fail })
  return {
    disconnect: () => act(async () => reject(new TypeError('connection lost'))),
    response,
    send: async (data: unknown, status = 200) => {
      await act(async () => resolve(Response.json(data, { status })))
    },
  }
}

export function navigate(hash: string) {
  window.history.replaceState(null, '', hash)
  fireEvent(window, new HashChangeEvent('hashchange'))
}

export function mount(
  firstSnapshot = Promise.resolve(Response.json(snapshot())),
  action?: ReturnType<typeof deferred>,
  endpoint = '/questions/test-card/actions',
) {
  window.history.replaceState(null, '', '#meeting/a?view=files')
  window.sessionStorage.setItem('wb_access', 'synthetic')
  const files: ReturnType<typeof deferred>[] = []
  const refreshes: ReturnType<typeof deferred>[] = []
  let first = true
  vi.stubGlobal('fetch', vi.fn((path: string) => {
    if (action && path.endsWith(endpoint)) return action.response
    if (path.endsWith('/home')) {
      return Promise.resolve(Response.json({ member: { role: 'owner' }, meetings: [alpha, beta], materials: [] }))
    }
    if (path.endsWith('/snapshot') && first) {
      first = false
      return firstSnapshot
    }
    if (path.endsWith('/snapshot') || path.includes('/files/')) {
      const request = deferred()
      if (path.endsWith('/snapshot')) refreshes.push(request)
      else files.push(request)
      return request.response
    }
    return Promise.resolve(Response.json({}))
  }))
  render(<App />)
  return { files, refreshes }
}

export const dirty = () => {
  if (vi.isFakeTimers()) {
    act(() => {
      fireEvent(window, new CustomEvent('zsjh-meeting-dirty'))
      vi.advanceTimersByTime(60)
    })
  } else {
    fireEvent(window, new CustomEvent('zsjh-meeting-dirty'))
  }
}

export const preview = () => document.getElementById('meeting-file-preview')

export function setupMeetingRequestTimers() {
  vi.useFakeTimers({ shouldAdvanceTime: true, toFake: ['setTimeout', 'clearTimeout'] })
}

export function teardownMeetingRequestEnv() {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
  window.sessionStorage.removeItem('wb_access')
  window.history.replaceState(null, '', '#meetings')
}
