import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { App } from '../App'
import type { MeetingRecord } from '../lib/types'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  window.sessionStorage.clear()
  window.history.replaceState(null, '', '#meetings')
  delete (window as unknown as Record<string, unknown>).webkit
  delete (window as unknown as Record<string, unknown>).__ZSJH_NATIVE__
  delete (window as unknown as Record<string, unknown>).__ZSJH_WORKBENCH_ACCESS__
})

function makeMeeting(id: string, title: string, state: 'active' | 'ended'): MeetingRecord {
  return {
    id,
    title,
    state,
    created_at: 1797750000,
    seq: 10,
  }
}

describe('D-11: cross-meeting vera://open deep link while recording', () => {
  it('cancels without switching or opening source dialog, and restores exact source dialog after confirm without starting capture or playback', async () => {
    window.__ZSJH_WORKBENCH_ACCESS__ = 'synthetic-owner'
    window.history.replaceState(null, '', '#meeting/m-rec?view=transcript')

    const nativeCalls: Array<Record<string, unknown>> = []
    ;(window as unknown as Record<string, unknown>).webkit = {
      messageHandlers: {
        workbench: {
          postMessage: (msg: Record<string, unknown>) => {
            nativeCalls.push(msg)
            if (msg.action === 'stopCapture') {
              queueMicrotask(() => {
                window.dispatchEvent(
                  new CustomEvent('zsjh-native-state', {
                    detail: {
                      captureState: 'idle',
                      meetingId: null,
                    },
                  }),
                )
              })
            }
          },
        },
      },
    }
    ;(window as unknown as Record<string, unknown>).__ZSJH_NATIVE__ = {
      captureState: 'listening',
      meetingId: 'm-rec',
    }

    const mRec = makeMeeting('m-rec', '正在录制的合成会议', 'active')
    const mTarget = makeMeeting('m-target', '另一场进行中的合成会议', 'active')
    const fetchMock = vi.fn((input: string | URL) => {
      const url = String(input)
      if (url.endsWith('/home')) {
        return Promise.resolve(
          Response.json({
            member: { role: 'owner' },
            meetings: [mRec, mTarget],
            materials: [],
          }),
        )
      }
      if (url.includes('/meetings/m-rec/snapshot')) {
        return Promise.resolve(
          Response.json({
            meeting: mRec,
            segments: [{ id: 's-live', segment_id: 's-live', revision: 1, event_seq: 1, text: '当前录音会议句段' }],
            documents: [],
            questions: [],
            activity: [],
          }),
        )
      }
      if (url.includes('/meetings/m-target/snapshot')) {
        return Promise.resolve(
          Response.json({
            meeting: mTarget,
            segments: [{ id: 's-7', segment_id: 's-7', revision: 2, event_seq: 2, text: '目标历史会议原话验证句' }],
            documents: [],
            questions: [],
            activity: [],
          }),
        )
      }
      if (url.includes('/meetings/m-target/transcript/s-7')) {
        return Promise.resolve(
          Response.json({
            segment_id: 's-7',
            revision: 2,
            text: '目标历史会议原话验证句',
            source: 'microphone',
            audio_start_ms: 1000,
            audio_end_ms: 4000,
          }),
        )
      }
      return Promise.resolve(Response.json({}))
    })
    vi.stubGlobal('fetch', fetchMock)

    render(<App />)
    await screen.findByText('当前录音会议句段')

    // 1. Deep-link while recording prompts switch confirmation without switching yet
    act(() => {
      window.dispatchEvent(
        new CustomEvent('vera-vault-route', {
          detail: { meetingId: 'm-target', segmentId: 's-7', revision: 2 },
        }),
      )
    })
    await screen.findByText('切换到另一场会议？')
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/meetings/m-target/transcript/s-7'))).toBe(false)

    // 2. Cancelling stays on current recording meeting and never stops capture or opens source dialog
    fireEvent.click(screen.getByRole('button', { name: '留在当前会议' }))
    await waitFor(() => expect(screen.queryByText('切换到另一场会议？')).toBeNull())
    expect(nativeCalls.some((c) => c.action === 'stopCapture')).toBe(false)
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/meetings/m-target/transcript/s-7'))).toBe(false)

    // 3. Re-trigger deep link and confirm switch -> stops capture, switches to m-target, opens exact source dialog!
    act(() => {
      window.dispatchEvent(
        new CustomEvent('vera-vault-route', {
          detail: { meetingId: 'm-target', segmentId: 's-7', revision: 2 },
        }),
      )
    })
    await screen.findByText('切换到另一场会议？')
    fireEvent.click(screen.getByRole('button', { name: '暂停并切换' }))

    await waitFor(() => {
      expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/meetings/m-target/transcript/s-7'))).toBe(true)
    })
    const dialog = await screen.findByRole('dialog')
    await within(dialog).findByDisplayValue('目标历史会议原话验证句')
    expect(nativeCalls.some((c) => c.action === 'stopCapture')).toBe(true)
    expect(nativeCalls.some((c) => c.action === 'startCapture' || c.action === 'playAudio' || c.action === 'playSegmentAudio')).toBe(false)
  })
})
