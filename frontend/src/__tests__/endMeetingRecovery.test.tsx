import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { App } from '../App'
import type { NativeState } from '../lib/types'

vi.mock('../components/liquid-glass/glass-dialog', () => ({
  GlassDialog: ({ open, children }: { open: boolean; children: React.ReactNode }) =>
    open ? <div role="dialog">{children}</div> : null,
  GlassDialogContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDialogTitle: ({ children }: { children: React.ReactNode }) => <h2>{children}</h2>,
  GlassDialogDescription: ({ children }: { children: React.ReactNode }) => <p>{children}</p>,
  GlassDialogFooter: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}))

const original = {
  hash: location.hash,
  access: window.__ZSJH_WORKBENCH_ACCESS__,
  native: window.__ZSJH_NATIVE__,
  webkit: window.webkit,
}
const idle: NativeState = {
  ready: true,
  captureState: 'idle',
  canImport: true,
  modelState: 'installed',
  fileModelState: 'installed',
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  location.hash = original.hash
  window.__ZSJH_WORKBENCH_ACCESS__ = original.access
  window.__ZSJH_NATIVE__ = original.native
  window.webkit = original.webkit
})

const publish = (detail: NativeState) =>
  fireEvent(window, new CustomEvent('zsjh-native-state', { detail: { ...idle, ...detail } }))

async function mountMeeting(options: {
  controlsHandler: () => Promise<Response>
  snapshotStateAfterControls?: 'active' | 'ended'
  failHomeAfterEnd?: boolean
  failSnapshotAfterEnd?: boolean
}) {
  let state: 'active' | 'ended' = 'active'
  let controlsCalls = 0
  let snapshotCallsAfterControls = 0
  const baseMeeting = {
    id: 'target',
    title: '合成结束恢复测试会',
    data_scope: 'real',
    input_kind: 'live',
    permissions: {
      model: true,
      model_recipient: 'm'.repeat(64),
      search: false,
      auto_search: false,
      auto_summary: true,
    },
  }
  location.hash = '#meeting/target'
  window.__ZSJH_WORKBENCH_ACCESS__ = 'synthetic-end-recovery'
  window.__ZSJH_NATIVE__ = { ...idle }
  window.webkit = { messageHandlers: { workbench: { postMessage: () => {} } } }

  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
      if (url.endsWith('/controls')) {
        controlsCalls += 1
        if (options.snapshotStateAfterControls) state = options.snapshotStateAfterControls
        return options.controlsHandler()
      }
      if (url.endsWith('/home')) {
        if (controlsCalls > 0 && options.failHomeAfterEnd) {
          return Response.json({ error: '首页刷新暂时失败' }, { status: 503 })
        }
        return Response.json({
          member: { id: 'owner', role: 'owner' },
          meetings: [{ ...baseMeeting, state }],
          materials: [],
          capabilities: {
            model_enabled: true,
            model_consent: { recipient_id: 'm'.repeat(64) },
            search_enabled: false,
          },
        })
      }
      if (url.endsWith('/snapshot')) {
        if (controlsCalls > 0) {
          snapshotCallsAfterControls += 1
          if (options.failSnapshotAfterEnd) {
            return Response.json({ error: '详情刷新暂时失败' }, { status: 503 })
          }
        }
        return Response.json({
          meeting: { ...baseMeeting, state },
          questions: [],
          documents: [],
          segments: [],
        })
      }
      if (url.endsWith('/settings')) {
        return Response.json({ revision: 1, speech: { live_provider: 'apple_local', file_provider: 'apple_local' } })
      }
      return Response.json({})
    }),
  )

  render(<App />)
  const endBtn = await screen.findByRole('button', { name: '结束会议' })
  publish({ meetingId: 'target', inputKind: 'live', captureEpoch: 'round', captureState: 'listening', canStop: true })
  fireEvent.click(endBtn)
  const dialog = within(await screen.findByRole('dialog'))
  return {
    dialog,
    getControlsCalls: () => controlsCalls,
    getSnapshotCallsAfterControls: () => snapshotCallsAfterControls,
  }
}

async function flushMicrotasks(rounds = 8) {
  for (let i = 0; i < rounds; i += 1) {
    await act(async () => {
      await Promise.resolve()
    })
  }
}

describe('EndMeetingDialog unknown outcome and refresh failure recovery', () => {
  it('treats unknown network error as ended when read-only snapshot confirms ended', async () => {
    const ctx = await mountMeeting({
      controlsHandler: async () => {
        throw new TypeError('Failed to fetch')
      },
      snapshotStateAfterControls: 'ended',
    })
    vi.useFakeTimers()
    try {
      fireEvent.click(ctx.dialog.getByRole('button', { name: '确认结束会议' }))
      await act(async () => {
        publish({
          meetingId: null,
          inputKind: 'live',
          captureEpoch: null,
          captureState: 'idle',
          captureFinish: 'complete',
          captureFinishMeetingId: 'target',
        })
      })
      await flushMicrotasks()
      expect(ctx.getControlsCalls()).toBe(1)
      expect(ctx.getSnapshotCallsAfterControls()).toBeGreaterThanOrEqual(1)
      expect(screen.queryByRole('dialog')).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps dialog open on definite 409 rejection without re-checking snapshot', async () => {
    const ctx = await mountMeeting({
      controlsHandler: async () => Response.json({ error: '录音仍在收尾，暂不能结束' }, { status: 409 }),
    })
    vi.useFakeTimers()
    try {
      fireEvent.click(ctx.dialog.getByRole('button', { name: '确认结束会议' }))
      await act(async () => {
        publish({
          meetingId: null,
          inputKind: 'live',
          captureEpoch: null,
          captureState: 'idle',
          captureFinish: 'complete',
          captureFinishMeetingId: 'target',
        })
      })
      await flushMicrotasks()
      expect(ctx.getControlsCalls()).toBe(1)
      expect(ctx.getSnapshotCallsAfterControls()).toBe(0)
      expect(screen.getByRole('dialog')).toBeInTheDocument()
      expect(ctx.dialog.getByRole('alert')).toHaveTextContent('录音仍在收尾，暂不能结束')
    } finally {
      vi.useRealTimers()
    }
  })

  it('closes EndMeetingDialog even when post-end home/snapshot refresh fails', async () => {
    const ctx = await mountMeeting({
      controlsHandler: async () =>
        Response.json({
          id: 'target',
          state: 'ended',
          base_files: { transcript: { state: 'save_failed' } },
        }),
      snapshotStateAfterControls: 'ended',
      failHomeAfterEnd: true,
      failSnapshotAfterEnd: true,
    })
    vi.useFakeTimers()
    try {
      fireEvent.click(ctx.dialog.getByRole('button', { name: '确认结束会议' }))
      await act(async () => {
        publish({
          meetingId: null,
          inputKind: 'live',
          captureEpoch: null,
          captureState: 'idle',
          captureFinish: 'complete',
          captureFinishMeetingId: 'target',
        })
      })
      await flushMicrotasks()
      expect(ctx.getControlsCalls()).toBe(1)
      expect(screen.queryByRole('dialog')).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })
})
