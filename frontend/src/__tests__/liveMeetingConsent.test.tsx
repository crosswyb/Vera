import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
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

const initial = { hash: location.hash, access: window.__ZSJH_WORKBENCH_ACCESS__, native: window.__ZSJH_NATIVE__, webkit: window.webkit }
const uploadLabel = '同意上传上述音源进行实时转写'
const endpoint = 'wss://dashscope.example/ws'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  location.hash = initial.hash
  window.__ZSJH_WORKBENCH_ACCESS__ = initial.access
  window.__ZSJH_NATIVE__ = initial.native
  window.webkit = initial.webkit
})

function deferred() {
  let resolve = () => {}
  const gate = new Promise<void>(done => { resolve = done })
  return { gate, release: async () => act(async () => { resolve(); await gate }) }
}

function boot(options: {
  existing?: boolean
  guide?: boolean
  grant?: boolean
  stale?: boolean
  unversioned?: boolean
  legacy?: boolean
  sourceRevision?: number
  grantRevision?: number
  gate?: Promise<void>
  fail?: 'home' | 'authorization'
} = {}) {
  const actions: Record<string, unknown>[] = []
  const writes: Array<{ url: string; body: Record<string, unknown> }> = []
  const meeting = {
    id: 'live', title: '本场', state: 'active', input_kind: options.legacy ? undefined : 'live', data_scope: 'real',
    speech_authorization: options.grant ? {
      state: 'authorized', kind: 'live', provider: 'dashscope', sources: ['system'],
      destination: endpoint, settings_revision: options.unversioned ? undefined : options.stale ? 4 : 5,
      source_revision: options.grantRevision,
    } : undefined,
  }
  let created = false
  let fail = options.fail
  const settings = {
    revision: 5,
    speech: {
      live_provider: 'dashscope',
      providers: { dashscope: { destinations: { live: endpoint } } },
    },
  }
  location.hash = options.guide ? '#guide' : options.existing ? '#meeting/live' : '#meetings'
  window.__ZSJH_WORKBENCH_ACCESS__ = 'synthetic-live'
  const native: NativeState = {
    ready: true, captureState: 'idle', canStart: true, canSelectSource: true, modelState: 'installed',
    audioSource: 'system', speechLiveProvider: 'dashscope',
    audioSourceRevision: options.sourceRevision,
  }
  window.__ZSJH_NATIVE__ = native
  window.webkit = { messageHandlers: { workbench: { postMessage: msg => { actions.push(msg) } } } }
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    if (init.body) writes.push({ url, body: JSON.parse(String(init.body)) })
    if (url.endsWith('/home')) {
      if (created && fail === 'home') {
        fail = undefined
        return Response.json({ error: '首页刷新失败' }, { status: 503 })
      }
      return Response.json({
        member: { id: 'owner', role: 'owner' }, meetings: [meeting], materials: [],
        capabilities: { speaker_live_match_create: true },
      })
    }
    if (url.endsWith('/settings')) return Response.json(settings)
    if (url.endsWith('/snapshot')) return Response.json({ meeting, questions: [], segments: [], documents: [] })
    if (url.endsWith('/meetings') && init.method === 'POST') {
      created = true
      return Response.json({ ...meeting, ...JSON.parse(String(init.body)) })
    }
    if (url.endsWith('/speaker-attribution/permissions')) return Response.json({ state: 'meeting_only', authorization_version: 1 })
    if (url.endsWith('/speaker-live-match/permission')) return Response.json({ state: 'live_match', use_version: 1 })
    if (url.endsWith('/speech-authorization')) {
      if (fail === 'authorization') {
        fail = undefined
        return Response.json({ error: '授权保存失败' }, { status: 503 })
      }
      await options.gate
      return Response.json({ state: 'authorized', settings_revision: settings.revision })
    }
    return Response.json({})
  }))
  render(<App />)
  const emit = (patch: Partial<NativeState>) => fireEvent(window, new CustomEvent('zsjh-native-state', { detail: { ...native, ...patch } }))
  const menu = (meetingId: string) => {
    const event = new CustomEvent('zsjh-request-start-capture', { detail: { meetingId }, cancelable: true })
    fireEvent(window, event)
    return event.defaultPrevented
  }
  const mutateSettings = async (provider: string) => {
    settings.speech.live_provider = provider
    settings.revision++
    await act(async () => { fireEvent(window, new CustomEvent('zsjh-speech-settings-changed')) })
  }
  const creations = () => writes.filter(w => w.url.endsWith('/meetings'))
  const grants = () => writes.filter(w => w.url.endsWith('/speech-authorization'))
  const starts = () => actions.filter(a => a.action === 'startCapture')
  const open = async () => {
    const surface = options.guide
      ? within(await screen.findByRole('region', { name: '让会议中的问题，有据可查' }))
      : screen
    fireEvent.click((await surface.findAllByRole('button', { name: '开始会议' }))[0])
    return within(await screen.findByRole('dialog'))
  }
  const start = async () => fireEvent.click(await screen.findByRole('button', { name: '开始收听' }))
  return { emit, menu, mutateSettings, creations, grants, starts, writes, open, start }
}

describe('live meeting retry and consent', () => {
  it.each(['authorization', 'home'] as const)('retries on the same meeting and saves an explicit rename after %s failure', async fail => {
    const { open, creations, starts, grants, writes } = boot({ fail })
    const dialog = await open()
    fireEvent.change(dialog.getByLabelText('会议名称'), { target: { value: '先前标题' } })
    fireEvent.click(dialog.getByLabelText(uploadLabel))
    fireEvent.click(dialog.getByRole('button', { name: '开始会议' }))
    await dialog.findByRole('alert')
    fireEvent.change(dialog.getByLabelText('会议名称'), { target: { value: '改名重试' } })
    fireEvent.click(dialog.getByRole('button', { name: /开始收听/ }))
    await waitFor(() => expect(starts()).toHaveLength(1))
    expect(creations()).toHaveLength(1)
    expect(writes.find(w => w.url.endsWith('/meetings/live'))?.body).toEqual({ title: '改名重试' })
    expect(grants()).toHaveLength(fail === 'home' ? 1 : 2)
  })

  it('does not recreate or reauthorize a synthetic meeting after the home refresh failed', async () => {
    const { open, creations, starts, writes, emit } = boot({ fail: 'home' })
    const dialog = await open()
    fireEvent.change(dialog.getByLabelText('会议名称'), { target: { value: '合成示例' } })
    fireEvent.click(dialog.getByRole('button', { name: '调整' }))
    fireEvent.change(dialog.getByLabelText('会议类型'), { target: { value: 'synthetic' } })
    fireEvent.change(dialog.getByLabelText(/声音用途/), { target: { value: 'live' } })
    fireEvent.click(dialog.getByRole('button', { name: '开始会议' }))
    await dialog.findByRole('alert')
    emit({ audioSource: 'microphone' })
    expect(dialog.getByLabelText('会议名称')).toHaveValue('合成示例')
    expect(dialog.getByLabelText('会议类型')).toBeDisabled()
    fireEvent.click(dialog.getByRole('button', { name: /进入会议|开始会议/ }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(creations()).toHaveLength(1)
    expect(writes.filter(w => w.url.endsWith('/speaker-attribution/permissions'))).toHaveLength(1)
    expect(writes.filter(w => w.url.endsWith('/speaker-live-match/permission'))).toHaveLength(1)
    expect(starts()).toHaveLength(0)
  })

  it.each(['meetings', 'guide'])('keeps a created meeting pending after cancellation and never starts it from a late response on %s', async entry => {
    const { gate, release } = deferred()
    const { open, creations, starts, grants } = boot({ gate, guide: entry === 'guide' })
    const dialog = await open()
    fireEvent.click(dialog.getByLabelText(uploadLabel))
    fireEvent.click(dialog.getByRole('button', { name: '开始会议' }))
    await waitFor(() => expect(grants()).toHaveLength(1))
    expect(dialog.getByText(/会议已创建/)).toBeInTheDocument()
    fireEvent.click(dialog.getByRole('button', { name: '取消' }))
    const next = await open()
    await release()
    expect(starts()).toHaveLength(0)
    expect(creations()).toHaveLength(1)
    fireEvent.click(next.getByRole('button', { name: '调整' }))
    expect(next.getByLabelText('会议类型')).toBeEnabled()
    expect(next.getByRole('button', { name: '开始会议' })).toBeDisabled()
  })

  it('reuses the chosen title and meeting after the new live service changes during a PUT', async () => {
    const { gate, release } = deferred()
    const { open, creations, starts, grants, mutateSettings } = boot({ gate })
    const dialog = await open()
    fireEvent.change(dialog.getByLabelText('会议名称'), { target: { value: '保留本次' } })
    fireEvent.click(dialog.getByLabelText(uploadLabel))
    fireEvent.click(dialog.getByRole('button', { name: '开始会议' }))
    await waitFor(() => expect(grants()).toHaveLength(1))
    await mutateSettings('apple_local')
    await mutateSettings('dashscope')
    await release()
    expect(starts()).toHaveLength(0)
    expect(dialog.getByLabelText('会议名称')).toHaveValue('保留本次')
    expect(dialog.getByLabelText(uploadLabel)).not.toBeChecked()
    fireEvent.click(dialog.getByLabelText(uploadLabel))
    fireEvent.click(dialog.getByRole('button', { name: /开始收听/ }))
    await waitFor(() => expect(starts()).toHaveLength(1))
    expect(creations()).toHaveLength(1)
    expect(grants().at(-1)?.body.revision).toBe(7)
  })

  it.each(['source', 'engine', 'settings', 'stale', 'unversioned'] as const)('requires a fresh click after %s changed despite an old matching cloud grant', async change => {
    const { emit, mutateSettings, starts, start, grants } = boot({
      existing: true, grant: true, stale: change === 'stale', unversioned: change === 'unversioned',
    })
    await screen.findByRole('button', { name: '开始收听' })
    if (change === 'source') act(() => { emit({ audioSource: 'microphone' }); emit({ audioSource: 'system' }) })
    if (change === 'engine') act(() => { emit({ speechLiveProvider: 'apple_local' }); emit({ speechLiveProvider: 'dashscope' }) })
    if (change === 'settings') {
      await mutateSettings('apple_local')
      await mutateSettings('dashscope')
    }
    await start()
    expect(starts()).toHaveLength(0)
    expect(grants()).toHaveLength(0)
    expect(screen.getByLabelText(uploadLabel)).not.toBeChecked()
  })

  it('keeps the matching cloud grant across ordinary stop and start with the same source', async () => {
    const { emit, starts, start, grants } = boot({ existing: true, grant: true })
    await start()
    expect(starts()).toHaveLength(1)
    emit({ captureState: 'listening', meetingId: 'live' })
    emit({ captureState: 'stopped' })
    await start()
    expect(starts()).toHaveLength(2)
    expect(grants()).toHaveLength(0)
  })

  it.each([
    [6, 5, true], [6, undefined, true], [undefined, 5, true], [6, 6, false],
  ] as const)('checks source revision %s against a persisted grant at %s on initial load', async (sourceRevision, grantRevision, confirm) => {
    const { starts, start, grants } = boot({ existing: true, grant: true, sourceRevision, grantRevision })
    await start()
    expect(starts()).toHaveLength(confirm ? 0 : 1)
    if (!confirm) return
    fireEvent.click(screen.getByLabelText(uploadLabel))
    fireEvent.click(screen.getByRole('button', { name: '允许并开始收听' }))
    await waitFor(() => expect(starts()).toHaveLength(1))
    if (sourceRevision === undefined) expect(grants()[0].body).not.toHaveProperty('source_revision')
    else expect(grants()[0].body.source_revision).toBe(sourceRevision)
  })

  it.each([
    ['system', 0, 0], ['microphone', 0, 1], ['both', Number.MAX_SAFE_INTEGER, 1],
  ] as const)('confirms the expected source revision for a new %s meeting', async (source, sourceRevision, expected) => {
    const { open, grants, starts } = boot({ sourceRevision })
    const dialog = await open()
    fireEvent.click(dialog.getByRole('button', { name: '调整' }))
    fireEvent.change(dialog.getByLabelText('收听音源'), { target: { value: source } })
    fireEvent.click(dialog.getByLabelText(uploadLabel))
    fireEvent.click(dialog.getByRole('button', { name: '开始会议' }))
    await waitFor(() => expect(starts()).toHaveLength(1))
    expect(grants()[0].body.source_revision).toBe(expected)
  })

  it('blocks a pending confirmation if native only reports the returned source with a later revision', async () => {
    const { gate, release } = deferred()
    const { emit, start, grants, starts } = boot({ existing: true, sourceRevision: 4, gate })
    await start()
    fireEvent.click(screen.getByLabelText(uploadLabel))
    fireEvent.click(screen.getByRole('button', { name: '允许并开始收听' }))
    await waitFor(() => expect(grants()).toHaveLength(1))
    emit({ audioSource: 'system', audioSourceRevision: 6 })
    await release()
    expect(starts()).toHaveLength(0)
  })

  it.each(['open', 'inflight', 'settings'] as const)('invalidates the %s confirmation when the source or service switches back', async mode => {
    const { gate, release } = deferred()
    const { emit, starts, start, grants, mutateSettings } = boot({ existing: true, gate })
    await start()
    fireEvent.click(screen.getByLabelText(uploadLabel))
    if (mode !== 'open') {
      fireEvent.click(screen.getByRole('button', { name: '允许并开始收听' }))
      await waitFor(() => expect(grants()).toHaveLength(1))
    }
    if (mode === 'settings') {
      await mutateSettings('apple_local')
      await mutateSettings('dashscope')
    } else {
      act(() => { emit({ audioSource: 'microphone' }); emit({ audioSource: 'system' }) })
    }
    if (!screen.queryByRole('dialog')) await start()
    expect(screen.getByLabelText(uploadLabel)).not.toBeChecked()
    await release()
    expect(starts()).toHaveLength(0)
    expect(screen.getByLabelText(uploadLabel)).not.toBeChecked()
    expect(grants()).toHaveLength(mode === 'open' ? 0 : 1)
  })

  it('only accepts a matching desktop menu request in the active live meeting', async () => {
    const { gate, release } = deferred()
    const { menu, starts, grants } = boot({ existing: true, gate })
    await screen.findByRole('button', { name: '开始收听' })
    expect(menu('other')).toBe(false)
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(menu('live')).toBe(true)
    expect(screen.getByLabelText(uploadLabel)).not.toBeChecked()
    expect(menu('live')).toBe(true)
    fireEvent.click(screen.getByLabelText(uploadLabel))
    fireEvent.click(screen.getByRole('button', { name: '允许并开始收听' }))
    await waitFor(() => expect(grants()).toHaveLength(1))
    expect(menu('live')).toBe(true)
    await release()
    await waitFor(() => expect(starts()).toHaveLength(1))
    expect(menu('live')).toBe(true)
    expect(starts()).toHaveLength(1)
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('acknowledges a desktop menu request for a legacy live meeting without input_kind', async () => {
    const { menu, starts } = boot({ existing: true, legacy: true, grant: true })
    await screen.findByRole('button', { name: '开始收听' })
    expect(menu('live')).toBe(true)
    expect(menu('live')).toBe(true)
    expect(starts()).toHaveLength(1)
  })

  it('acknowledges but does not start the previous live meeting while creating another one', async () => {
    const { menu, starts, open } = boot({ existing: true, grant: true })
    await screen.findByRole('button', { name: '开始收听' })
    const draft = await open()
    expect(menu('live')).toBe(true)
    expect(draft.getByRole('button', { name: '开始会议' })).toBeDisabled()
    expect(starts()).toHaveLength(0)
  })

  it('ignores menu commands from the list view and while creating a new meeting', async () => {
    const { menu, starts, open } = boot({ grant: true })
    await screen.findAllByRole('button', { name: '开始会议' })
    expect(menu('live')).toBe(false)
    expect(screen.queryByRole('dialog')).toBeNull()
    const create = await open()
    expect(menu('live')).toBe(false)
    expect(create.getByRole('button', { name: '开始会议' })).toBeDisabled()
    expect(starts()).toHaveLength(0)
  })
})
