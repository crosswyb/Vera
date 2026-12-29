import { act, fireEvent, render, screen } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ReadinessDialog from '../components/settings/ReadinessDialog'
import { checksFor, preparationKey, safeReport, trackCheck, type Entry, type Readiness } from '../lib/readiness'
import type { NativeState, ReadinessProbe, ServiceSettingsResponse } from '../lib/types'

vi.mock('../components/liquid-glass/glass-dialog', () => ({
  GlassDialog: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  GlassDialogContent: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  GlassDialogTitle: ({ children }: { children: ReactNode }) => <h2>{children}</h2>,
}))

const data: Readiness = {
  output_root: '/fixture/output',
  storage_status: 'unchecked',
  free_bytes: 1e9,
  new_workspace: true,
  wizard_enabled: true,
  checks_enabled: true,
  memory_status: 'disabled',
  progress: { version: 1, step: 'welcome', mode: 'microphone', deferred: false, seen_example: false },
}
const settings = {
  revision: 1,
  editable: true,
  speech: { live_provider: 'apple_local', file_provider: 'apple_local' },
} as ServiceSettingsResponse
const native = {
  ready: true,
  modelState: 'installed',
  fileModelState: 'installed',
  microphonePermission: 'authorized',
  inputDeviceID: 'one',
  inputDevice: 'fixture device',
  outputDevice: 'other device',
} as NativeState
const button = (name: string | RegExp) => screen.getByRole('button', { name })
const click = async (name: string | RegExp) =>
  act(async () => {
    fireEvent.click(button(name))
  })

function mount(entry: Entry, initial: Partial<NativeState> = {}) {
  const send = vi.fn()
  vi.stubGlobal('webkit', { messageHandlers: { workbench: { postMessage: send } } })
  const api = vi.fn().mockResolvedValue({ ...data, storage_status: 'verified' })
  const props = {
    api,
    data,
    settings,
    entry,
    dark: false,
    speakerAvailable: !!initial.speakerMemory,
    speakerEnabled: !!initial.speakerMemory,
    unavailable: false,
    saveFailed: false,
    save: vi.fn(),
    refresh: vi.fn().mockResolvedValue(data),
    updated: vi.fn(),
    reloadSettings: vi.fn(),
    ready: vi.fn(),
    close: vi.fn(),
    openSettings: vi.fn(),
  }
  let state = { ...native, ...initial }
  const dialog = () => <ReadinessDialog {...props} native={state} />
  const view = render(dialog())
  const reload = (value: ServiceSettingsResponse) => {
    props.settings = value
    view.rerender(dialog())
  }
  const update = (patch: Partial<NativeState>) => {
    state = { ...state, ...patch }
    view.rerender(dialog())
  }
  const request = () =>
    send.mock.calls
      .map(([msg]) => msg)
      .filter((msg) => msg.action === 'startReadinessProbe')
      .at(-1)
  const answer = (status: ReadinessProbe['status'], text?: string) =>
    update({ readinessProbe: { requestId: request().requestId, status, text } })
  return { ...props, update, reload, send, request, answer, view }
}
afterEach(() => vi.unstubAllGlobals())

describe('meeting preparation', () => {
  it('keeps examples offline, separates sound from speech, and hands off only after storage verification', async () => {
    const app = mount({ page: 'welcome', mode: 'microphone' })
    await click('体验示例会议')
    await click('查看上次原话')
    expect(screen.getByText(/这期先按 18 万/)).toBeVisible()
    expect(app.send).not.toHaveBeenCalled()
    expect(app.api).not.toHaveBeenCalled()
    await click('准备我的会议')
    expect(app.request()).toBeUndefined()
    await click('试音 · 麦克风')
    expect(app.request()).not.toHaveProperty('expectedSpeechProvider')
    app.answer('signal')
    await click('准备转写')
    // Installed local engine no longer hard-blocks Step 2; sample probe remains optional on-demand
    expect(button('选择智能功能')).toBeEnabled()
    await click('验证内置样本')
    expect(app.request()).toMatchObject({ speechPurpose: 'live', expectedSpeechProvider: 'apple_local' })
    app.answer('passed', '合成样本')
    await click('选择智能功能')
    await click('先用本地转写')
    // Sufficient free disk space no longer hard-blocks Step 4; write check remains optional on-demand
    expect(button('前往开始会议')).toBeEnabled()
    await click('测试写入并清理')
    await click('运行检查')
    expect(screen.queryByRole('button', { name: /导入录音/ })).toBeNull()
    await click('返回会议准备')
    expect(app.ready).not.toHaveBeenCalled()
    await click('前往开始会议')
    expect(app.ready).toHaveBeenCalledWith(
      'microphone',
      preparationKey('microphone', native, settings, data.output_root),
      undefined,
      expect.any(Object),
    )
    const previous = app.ready.mock.calls[0][3]
    expect(JSON.stringify(previous)).not.toContain('合成样本')
    app.view.unmount()
    const review = mount({ page: 'checks', source: 'start', mode: 'microphone', previous })
    await click('返回会议准备')
    expect(review.ready).toHaveBeenCalledOnce()
    expect(review.request()).toBeUndefined()
    expect(app.api.mock.calls.map((c) => c[0])).toEqual(['/live/v2/readiness/storage'])
    expect(app.send.mock.calls.some(([m]) => m.action === 'startCapture')).toBe(false)
  })

  it('keeps sound check non-blocking by default, requires explicit acknowledgment for detected silence, and forgets proof after device changes', async () => {
    const app = mount({ page: 'source', mode: 'both' })
    // Untested tracks do not hard-block proceeding to transcription
    expect(button('准备转写')).toBeEnabled()
    await click('试音 · 麦克风')
    app.answer('signal')
    await click('试音 · 电脑声音')
    app.answer('silent')
    expect(button('先准备转写')).toBeVisible()
    await act(async () => {
      fireEvent.click(screen.getByRole('checkbox'))
    })
    expect(button('准备转写')).toBeVisible()
    app.update({ inputDeviceID: 'two' })
    // Device change clears old mic proof (reverts to untested/off) while silent system track still stays acknowledged
    expect(screen.queryByText('有声音')).toBeNull()
    app.update({ microphonePermission: 'denied' })
    expect(screen.getByText('没有权限')).toBeVisible()
    expect(screen.getAllByRole('checkbox')).toHaveLength(1)
  })

  it('retains the selected file across checks, uses only the file engine, and does not open audio inputs', async () => {
    const app = mount({ page: 'source', mode: 'file' })
    await click('选择录音')
    const selection = app.send.mock.calls.at(-1)?.[0].requestId
    app.update({
      audioSelectionRequestId: selection,
      audioFile: { id: 'fixture', name: '合成录音.wav', durationMS: 5000, bytes: 32000 } as NativeState['audioFile'],
    })
    await click('运行检查')
    await click('返回会议准备')
    expect(screen.getByText('合成录音.wav')).toBeVisible()
    await click('准备转写')
    await click('验证内置样本')
    expect(app.request().speechPurpose).toBe('file')
    expect(app.request()).not.toHaveProperty('audioSource')
    app.answer('passed')
    await click('选择智能功能')
    await click('先用本地转写')
    await click('测试写入并清理')
    await click('前往导入确认')
    app.view.unmount()
    expect(app.ready).toHaveBeenCalledWith('file', expect.any(String), selection, expect.any(Object))
    expect(app.send.mock.calls.map(([m]) => m.action)).toEqual(['chooseAudioFile', 'startReadinessProbe'])
  })

  it('cancels, ignores late completions, and stops after a timeout and a failed retry', async () => {
    vi.useFakeTimers()
    try {
      const app = mount({ page: 'source', mode: 'microphone' })
      await click('试音 · 麦克风')
      await click('停止试音')
      app.answer('passed', '迟到结果')
      expect(screen.queryByText('迟到结果')).toBeNull()
      await click('试音 · 麦克风')
      act(() => vi.advanceTimersByTime(60000))
      expect(screen.getByText('试音超时')).toBeVisible()
      await click('重新试音 · 麦克风')
      app.answer('noFrames')
      expect(screen.queryByRole('checkbox')).toBeNull()
      expect(screen.queryByRole('button', { name: /重新试音/ })).toBeNull()
      expect(screen.getByText(/两次尝试/)).toBeVisible()
      await click('运行检查')
      await click('预览脱敏报告')
      const report = document.querySelector('pre')!.textContent
      expect(report).toContain('A02')
      expect(report).not.toMatch(/fixture|device|迟到结果/)
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not exhaust retries on busy responses or reuse system sound after returning from Settings', async () => {
    const app = mount({ page: 'source', mode: 'system' })
    for (let i = 0; i < 2; i++) {
      await click(i === 0 ? '试音 · 电脑声音' : '重新试音 · 电脑声音')
      app.update({ readinessProbe: { requestId: app.request().requestId, status: 'failed', reason: 'busy' } })
    }
    await click('重新试音 · 电脑声音')
    app.answer('signal')
    expect(button('准备转写')).toBeEnabled()
    expect(screen.getByText('有声音')).toBeVisible()
    app.update({ systemAudioGeneration: 1 })
    expect(screen.queryByText('有声音')).toBeNull()
    expect(app.send.mock.calls.some(([m]) => m.action === 'cancelReadinessProbe')).toBe(false)
  })

  it('expires a service result if another settings revision replaces the tested credentials', async () => {
    const app = mount({ page: 'checks', mode: 'file', detail: 'model' })
    const current = {
      ...settings,
      revision: 2,
      model: {
        enabled: true,
        name: 'fixture',
        provider: 'openai_compatible',
        base_url: 'https://model.invalid',
        api_key_configured: true,
      },
    }
    app.reload(current)
    await click('连接我的文字模型')
    const saved = { ...current, revision: 3 }
    app.api.mockResolvedValueOnce({ ok: true }).mockResolvedValueOnce(saved)
    await click('测试并保存文字模型')
    expect(app.updated).toHaveBeenCalledWith(saved)
    app.reload(saved)
    expect(screen.getByText('测试通过')).toBeVisible()
    app.reload({ ...saved, revision: 4 })
    expect(screen.queryByText('测试通过')).toBeNull()
    expect(screen.getByText('已启用，未验证')).toBeVisible()
  })

  it('stops active probes and disables writes during recording', async () => {
    const app = mount({ page: 'source', mode: 'microphone' })
    await click('试音 · 麦克风')
    app.update({ captureState: 'listening' })
    expect(app.send).toHaveBeenLastCalledWith({ action: 'cancelReadinessProbe', requestId: app.request().requestId })
    expect(button('试音 · 麦克风')).toBeDisabled()
    await click('运行检查')
    await click(/会议保存/)
    expect(button('测试写入并清理')).toBeDisabled()
    expect(button('更改保存位置')).toBeDisabled()
  })

  it('reports interrupted transcription and uncertain storage without claiming successful recovery', () => {
    const current = {
      ...native,
      captureState: 'listening',
      captureProblem: 'fixture',
      captureProblemCode: 'recording_failed',
      transcription: { system: { state: 'paused' } },
    }
    const rows = checksFor('system', current, settings, data, {}, null, {}, false, false)
    expect(rows.find((row) => row.id === 'speech')?.code).toBe('T04')
    expect(rows.find((row) => row.id === 'recording')?.code).toBe('F02')
    expect(rows.find((row) => row.id === 'system')?.code).toBe('BUSY')
  })

  it('only probes synthetic voices and invalidates the result when components disappear', async () => {
    const app = mount(
      { page: 'checks', mode: 'file', detail: 'speaker' },
      {
        speakerMemory: { diarizationAvailable: true } as NativeState['speakerMemory'],
      },
    )
    await click('验证分人样本')
    expect(app.request()).toEqual({
      action: 'startReadinessProbe',
      requestId: expect.any(String),
      speechPurpose: 'speaker',
    })
    app.answer('passed')
    expect(screen.getByText('样本已分为两组')).toBeVisible()
    app.update({ speakerMemory: null })
    expect(screen.getByText('缺少组件')).toBeVisible()
    expect(app.api).not.toHaveBeenCalled()
  })

  it('treats installed local model and unchecked storage as non-blocking neutral (off/UNTESTED) without faking green pass, aligns 256 MiB threshold, and avoids null-space contradiction', () => {
    const rows = checksFor('both', native, settings, data, {}, null, {}, false, false)
    const speech = rows.find((row) => row.id === 'speech')
    const storage = rows.find((row) => row.id === 'storage')
    expect(speech?.grade).toBe('off')
    expect(speech?.code).toBe('UNTESTED')
    expect(storage?.grade).toBe('off')
    expect(storage?.code).toBe('UNTESTED')
    expect(rows.find((row) => row.id === 'microphone')?.grade).toBe('off')
    expect(rows.find((row) => row.id === 'model')?.grade).toBe('off')

    // 300 MiB (>= 256 MiB) is non-blocking; 100 MiB (< 256 MiB) blocks as 空间不足 (never 目录不可用); null avoids 空间充足 contradiction
    const midRows = checksFor('microphone', native, settings, { ...data, free_bytes: 300 * 1024 * 1024 }, {}, null, {}, false, false)
    expect(midRows.find((r) => r.id === 'storage')?.grade).toBe('off')
    const lowRows = checksFor('microphone', native, settings, { ...data, free_bytes: 100 * 1024 * 1024 }, {}, null, {}, false, false)
    expect(lowRows.find((r) => r.id === 'storage')).toMatchObject({ grade: 'block', label: '空间不足' })
    const nullRows = checksFor('microphone', native, settings, { ...data, free_bytes: null }, {}, null, {}, false, false)
    expect(nullRows.find((r) => r.id === 'storage')).toMatchObject({ grade: 'off', label: '未测写入' })
    expect(nullRows.find((r) => r.id === 'storage')?.label).not.toContain('空间充足')
    expect(nullRows.find((r) => r.id === 'storage')?.detail).not.toContain('空间充足')

    expect(trackCheck('microphone', { ...native, microphonePermission: 'restricted' }).code).toBe('A01')
    expect(
      safeReport(
        rows.map((row) => ({ ...row, title: 'private', detail: 'private', code: 'private' })),
        90,
      ),
    ).not.toContain('private')
  })
})
