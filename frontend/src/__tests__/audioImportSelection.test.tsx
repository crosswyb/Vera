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

const original = { hash: location.hash, access: window.__ZSJH_WORKBENCH_ACCESS__, native: window.__ZSJH_NATIVE__, webkit: window.webkit }
const file = { id: 'picked', name: '合成.wav', durationMS: 2000, bytes: 1024, digest: 'a'.repeat(64) }
const idle: NativeState = { ready: true, captureState: 'idle', canImport: true, modelState: 'installed', fileModelState: 'installed' }

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  location.hash = original.hash
  window.__ZSJH_WORKBENCH_ACCESS__ = original.access
  window.__ZSJH_NATIVE__ = original.native
  window.webkit = original.webkit
})

const publish = (detail: NativeState) => fireEvent(window, new CustomEvent('zsjh-native-state', { detail: { ...idle, ...detail } }))

async function boot(options: {
  create?: Promise<void>
  failHomeOnce?: boolean
  archived?: boolean
  bound?: boolean
  duplicate?: boolean
  missingSpeechSettings?: boolean
  permissionsGate?: Promise<void>
  failedCloudImport?: boolean
  live?: boolean
  speech?: { revision: number; provider: string }
} = {}) {
  const calls: Record<string, unknown>[] = []
  const posts: Record<string, unknown>[] = []
  const edits: Array<{ method: string; path: string; body: Record<string, unknown> }> = []
  const meeting = {
    id: 'target', title: '待导入会议', state: 'active', data_scope: 'real', input_kind: options.live ? 'live' : 'audio_file',
    speech_authorization: options.bound ? {
      state: 'authorized', provider: 'deepseek', kind: 'file', sources: ['file'],
      audio_digest: file.digest, destination: 'https://api.deepseek.com/v1/tools/asr',
    } : undefined,
    permissions: { model: true, model_recipient: 'm'.repeat(64), search: true, search_recipient: 's'.repeat(64), auto_search: false },
  }
  let created = false
  let fail = options.failHomeOnce
  location.hash = options.archived ? '#meeting/target?view=files' : options.bound || options.live ? '#meeting/target' : '#meetings'
  window.__ZSJH_WORKBENCH_ACCESS__ = 'synthetic-import'
  window.__ZSJH_NATIVE__ = {
    ...idle, audioSelectionRequestId: 'previous', audioFile: file,
    speechFileProvider: options.missingSpeechSettings ? 'deepseek' : 'apple_local',
    speechLiveProvider: options.missingSpeechSettings ? 'dashscope' : 'apple_local',
  }
  window.webkit = { messageHandlers: { workbench: { postMessage: msg => { calls.push(msg) } } } }
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    if (url.endsWith('/permissions') || url.endsWith('/speech-authorization') || init.method === 'PATCH') {
      edits.push({ method: init.method!, path: url, body: JSON.parse(String(init.body)) })
      if (url.endsWith('/permissions')) await options.permissionsGate
      if (options.duplicate && url.endsWith('/permissions')) {
        return Response.json({ error: '同一份录音已有会议' }, { status: 409 })
      }
      return Response.json({})
    }
    if (url.endsWith('/meetings') && init.method === 'POST') {
      posts.push(JSON.parse(String(init.body)))
      await options.create
      created = true
      return Response.json(meeting)
    }
    if (url.endsWith('/home')) {
      if (created && fail) {
        fail = false
        return Response.json({ error: '首页刷新失败' }, { status: 503 })
      }
      return Response.json({
        member: { id: 'owner', role: 'owner' }, meetings: [meeting], materials: [],
        capabilities: {
          model_enabled: true, model_consent: { recipient_id: 'm'.repeat(64) },
          search_enabled: true, search_consent: { recipient_id: 's'.repeat(64) },
        },
      })
    }
    if (url.endsWith('/settings')) return options.missingSpeechSettings
      ? Response.json({ error: '设置暂不可用' }, { status: 503 })
      : Response.json({
        revision: options.speech?.revision ?? 1,
        speech: {
          live_provider: 'apple_local', file_provider: options.speech?.provider ?? 'apple_local',
          providers: { deepseek: { destinations: { file: 'https://api.deepseek.com/v1/tools/asr' } } },
        },
      })
    if (url.endsWith('/snapshot')) return Response.json({
      meeting: options.archived ? {
        ...meeting, state: 'ended', audio_import: { import_id: 'imp', state: 'completed', audio_digest: file.digest },
        recordings: [{ id: 'imp:file', source: 'file', epoch: 'imp', state: 'saved', duration_ms: 2000 }],
      } : created && options.failedCloudImport ? {
        ...meeting,
        speech_authorization: {
          state: 'authorized', provider: 'deepseek', kind: 'file', sources: ['file'],
          destination: 'https://api.deepseek.com/v1/tools/asr', audio_digest: file.digest,
          settings_revision: options.speech?.revision,
        },
        audio_import: { import_id: 'imp', state: 'failed', provider: 'deepseek', audio_digest: file.digest },
        recordings: [{ id: 'imp:file', source: 'file', epoch: 'imp', state: 'saved', duration_ms: 2000 }],
      } : meeting,
      questions: [], documents: [], segments: [],
    })
    return Response.json({})
  }))
  render(<App />)
  const messages = (action: string) => calls.filter(c => c.action === action)
  const open = async () => {
    fireEvent.click((await screen.findAllByRole('button', { name: '导入音频' }))[0])
    return within(await screen.findByRole('dialog'))
  }
  const pick = (dialog: ReturnType<typeof within>) => {
    fireEvent.click(dialog.getByRole('button', { name: '选择音频' }))
    const requestId = messages('chooseAudioFile').at(-1)?.requestId as string
    expect(requestId).toEqual(expect.any(String))
    publish({ audioSelectionRequestId: requestId, audioFile: file,
      speechFileProvider: options.missingSpeechSettings ? 'deepseek' : 'apple_local' })
    return requestId
  }
  return { messages, posts, open, pick, edits }
}

describe('audio selection lifetime', () => {
  it('shows an explicit handoff refusal immediately and never treats it as a successful end', async () => {
    const { messages } = await boot({ live: true })
    const end = await screen.findByRole('button', {name: '结束会议'})
    const live = {meetingId: 'target', inputKind: 'live' as const, captureEpoch: 'round', canStop: true}
    publish({...live, captureState: 'listening'})
    fireEvent.click(end)
    const dialog = within(await screen.findByRole('dialog'))
    vi.useFakeTimers()
    try {
      fireEvent.click(dialog.getByRole('button', {name: '确认结束会议'}))
      expect(messages('endCapture')).toEqual([{action: 'endCapture', meetingId: 'target', requestId: 'round'}])
      await act(async () => { publish({...live, captureState: 'error', status: '本机服务未接受录音交接'}) })
      expect(dialog.getByText('本机服务未接受录音交接')).toBeInTheDocument()
      expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).endsWith('/controls'))).toBe(false)
    } finally { vi.useRealTimers() }
  })

  it('explains a changed local provider instead of silently ignoring route confirmation', async () => {
    const { messages } = await boot({ live: true })
    await screen.findByRole('button', {name: '结束会议'})
    publish({meetingId: 'target', inputKind: 'live', captureEpoch: 'round', captureState: 'listening',
      canStop: true, routeRequiresConsent: true, captureProvider: 'dashscope', audioSource: 'both'})
    fireEvent.click(screen.getByRole('button', {name: '确认云端转写'}))
    expect(await screen.findByText(/转写方式已更改/)).toBeInTheDocument()
    expect(messages('resumeCloudRoute')).toHaveLength(0)
  })

  it.each(['取消', '关闭'])('drops the draft and ignores late native selection after %s', async close => {
    const { messages, posts, open, pick } = await boot()
    const dialog = await open()
    const requestId = pick(dialog)
    fireEvent.change(dialog.getByLabelText('会议名称'), { target: { value: '编辑后的标题' } })
    fireEvent.click(dialog.getByLabelText(/允许本场转写发送到文字模型/))
    fireEvent.click(dialog.getByLabelText(/允许自动检索公开资料/))
    fireEvent.click(dialog.getByRole('button', { name: '更换音频' }))
    expect(messages('chooseAudioFile').at(-1)?.requestId).toBe(requestId)
    // Dismissing the OS picker produces no replacement. The current draft remains valid.
    expect(dialog.getByText('合成.wav')).toBeInTheDocument()
    fireEvent.click(dialog.getByRole('button', { name: close }))
    expect(messages('discardAudioSelection')).toContainEqual({ action: 'discardAudioSelection', requestId })
    const next = await open()
    publish({ audioSelectionRequestId: requestId, audioFile: file, audioFileError: '旧选择失败' })
    expect(next.queryByText('合成.wav')).toBeNull()
    expect(next.queryByText('旧选择失败')).toBeNull()
    expect(next.getByRole('button', { name: '导入并转写' })).toBeDisabled()
    expect(next.getByLabelText('会议名称')).toHaveValue('')
    expect(next.getByLabelText(/允许本场转写发送到文字模型/)).not.toBeChecked()
    expect(next.getByLabelText(/允许自动检索公开资料/)).not.toBeChecked()
    expect(pick(next)).not.toBe(requestId)
    expect(posts).toHaveLength(0)
    expect(messages('importAudioFile')).toHaveLength(0)
  })

  it('leaves a cancelled, already created meeting unbound and does not close the next draft', async () => {
    let release = () => {}
    const create = new Promise<void>(resolve => { release = resolve })
    const { messages, posts, open, pick } = await boot({ create })
    const dialog = await open()
    pick(dialog)
    fireEvent.click(dialog.getByRole('button', { name: '导入并转写' }))
    await waitFor(() => expect(posts).toHaveLength(1))
    expect(dialog.getByRole('button', { name: '更换音频' })).toBeDisabled()
    expect(dialog.getByLabelText('会议名称')).toBeDisabled()
    expect(dialog.getByLabelText(/允许本场转写发送到文字模型/)).toBeDisabled()
    fireEvent.click(dialog.getByRole('button', { name: '取消' }))
    const next = await open()
    await act(async () => { release(); await create })
    expect(next.getByRole('button', { name: '导入并转写' })).toBeDisabled()
    expect(messages('importAudioFile')).toHaveLength(0)
    expect(location.hash).toBe('#meetings')
  })

  it('reuses a created meeting after a refresh error, then reuses a failed selection only for its own meeting', async () => {
    const { messages, posts, open, pick } = await boot({ failHomeOnce: true })
    const dialog = await open()
    const requestId = pick(dialog)
    fireEvent.click(dialog.getByRole('button', { name: '导入并转写' }))
    await dialog.findByRole('alert')
    fireEvent.click(dialog.getByRole('button', { name: '导入并转写' }))
    await waitFor(() => expect(messages('importAudioFile')).toHaveLength(1))
    expect(posts).toHaveLength(1)
    expect(posts[0].audio_digest).toBe(file.digest)
    expect(messages('discardAudioSelection')).toHaveLength(0)
    publish({ captureState: 'error', captureFinish: 'failed', captureFinishMeetingId: 'target',
      audioFile: file, audioSelectionRequestId: requestId, audioFileError: '登记失败' })
    fireEvent.click(await screen.findByRole('button', { name: '重新选择音频' }))
    const retry = within(await screen.findByRole('dialog'))
    expect(retry.getByText('合成.wav')).toBeInTheDocument()
    fireEvent.click(retry.getByRole('button', { name: '更换音频' }))
    expect(messages('chooseAudioFile').at(-1)?.requestId).not.toBe(requestId)
    expect(retry.getByRole('button', { name: '导入并转写' })).toBeEnabled()
    fireEvent.click(retry.getByRole('button', { name: '取消' }))
    expect(messages('discardAudioSelection')).toContainEqual({ action: 'discardAudioSelection', requestId })
    const fresh = await open()
    expect(fresh.queryByText('合成.wav')).toBeNull()
  })

  it('waits for the requested meeting recording before enabling retranscription', async () => {
    const { messages } = await boot({ archived: true })
    fireEvent.click(await screen.findByRole('button', { name: '重新转写' }))
    const request = messages('useMeetingAudio').at(-1)
    expect(request).toMatchObject({ meetingId: 'target', fileId: 'imp:file', requestId: expect.any(String) })
    const dialog = within(await screen.findByRole('dialog'))
    const submit = dialog.getByRole('button', { name: '开始重新转写' })
    expect(submit).toBeDisabled()
    expect(dialog.getByLabelText('会议名称')).toHaveAttribute('readonly')
    publish({ audioSelectionRequestId: 'previous', audioFile: file })
    expect(submit).toBeDisabled()
    publish({ audioSelectionRequestId: request?.requestId as string, audioFile: { ...file, digest: 'b'.repeat(64) } })
    expect(submit).toBeDisabled()
    publish({ audioSelectionRequestId: request?.requestId as string, audioFile: file })
    expect(submit).toBeEnabled()
    fireEvent.click(submit)
    await waitFor(() => expect(messages('retranscribeAudioFile')).toHaveLength(1))
    expect(messages('discardAudioSelection')).toHaveLength(0)
  })

  it('never describes a native cloud engine as on-device when speech settings failed to load', async () => {
    const { messages, pick, edits } = await boot({ bound: true, missingSpeechSettings: true })
    fireEvent.click((await screen.findAllByRole('button', { name: '选择音频导入' }))[0])
    const dialog = within(await screen.findByRole('dialog'))
    pick(dialog)
    expect(dialog.queryByText(/在本机(?:离线)?处理音频/)).toBeNull()
    expect(dialog.getByText(/无法确认云端转写设置/)).toBeInTheDocument()
    const submit = dialog.getByRole('button', { name: '导入并转写' })
    expect(submit).toBeDisabled()
    fireEvent.click(submit)
    expect(edits).toHaveLength(0)
    expect(messages('importAudioFile')).toHaveLength(0)
  })

  it('rejects a provider switch in flight and pins a local retry despite a matching previous cloud grant', async () => {
    let release = () => {}
    const permissionsGate = new Promise<void>(resolve => { release = resolve })
    const speech = { provider: 'apple_local', revision: 1 }
    const { messages, pick, edits } = await boot({ bound: true, permissionsGate, speech })
    fireEvent.click((await screen.findAllByRole('button', { name: '选择音频导入' }))[0])
    const dialog = within(await screen.findByRole('dialog'))
    pick(dialog)
    const submit = dialog.getByRole('button', { name: '导入并转写' })
    fireEvent.click(submit)
    await waitFor(() => expect(edits).toHaveLength(1))
    speech.provider = 'deepseek'
    speech.revision++
    fireEvent(window, new CustomEvent('zsjh-speech-settings-changed'))
    expect(await dialog.findByLabelText('同意上传选定文件进行转写')).not.toBeChecked()
    await act(async () => { release(); await permissionsGate })
    expect(await dialog.findByRole('alert')).toHaveTextContent(/设置已变化/)
    expect(messages('importAudioFile')).toHaveLength(0)
    speech.provider = 'apple_local'
    speech.revision++
    fireEvent(window, new CustomEvent('zsjh-speech-settings-changed'))
    await waitFor(() => expect(submit).toBeEnabled())
    fireEvent.click(submit)
    await waitFor(() => expect(messages('importAudioFile')).toEqual([{
      action: 'importAudioFile', meetingId: 'target', fileId: 'picked',
      expectedSpeechProvider: 'apple_local', expectedSpeechRevision: 3,
    }]))
    expect(edits.some(edit => edit.path.endsWith('/speech-authorization'))).toBe(false)
  })

  it('does not restore model and search permission after opting out and replacing the chosen file', async () => {
    const { pick, edits } = await boot({ bound: true })
    fireEvent.click((await screen.findAllByRole('button', { name: '选择音频导入' }))[0])
    const dialog = within(await screen.findByRole('dialog'))
    const requestId = pick(dialog)
    const model = dialog.getByLabelText(/允许本场转写发送到文字模型/)
    expect(model).toBeChecked()
    fireEvent.click(model)
    fireEvent.click(dialog.getByRole('button', { name: '更换音频' }))
    publish({ audioSelectionRequestId: requestId, audioFile: { ...file, id: 'other', digest: 'b'.repeat(64) } })
    expect(model).not.toBeChecked()
    expect(dialog.getByLabelText(/允许自动检索/)).not.toBeChecked()
    fireEvent.click(dialog.getByRole('button', { name: '导入并转写' }))
    await waitFor(() => expect(edits[0]?.body).toMatchObject({ model: false, search: false, auto_search: false }))
  })

  it('reuses the newly confirmed file grant on a failed import when nothing changed after approval', async () => {
    const speech = { provider: 'apple_local', revision: 1 }
    const { open, pick, edits, messages } = await boot({ failedCloudImport: true, speech })
    const dialog = await open()
    const requestId = pick(dialog)
    speech.provider = 'deepseek'
    speech.revision++
    publish({ audioSelectionRequestId: requestId, audioFile: file, speechFileProvider: 'deepseek' })
    fireEvent(window, new CustomEvent('zsjh-speech-settings-changed'))
    fireEvent.click(await dialog.findByLabelText('同意上传选定文件进行转写'))
    fireEvent.click(dialog.getByRole('button', { name: '导入并转写' }))
    await waitFor(() => expect(messages('importAudioFile')).toHaveLength(1))
    fireEvent.click(await screen.findByRole('button', { name: '继续导入' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(messages('useMeetingAudio')).toHaveLength(1)
    expect(edits.filter(edit => edit.path.endsWith('/speech-authorization'))).toHaveLength(1)
  })

  it('pins both speech settings and the source for a new live meeting', async () => {
    let release = () => {}
    const create = new Promise<void>(resolve => { release = resolve })
    const { messages, posts } = await boot({ create })
    fireEvent.click((await screen.findAllByRole('button', { name: '开始会议' }))[0])
    const dialog = within(await screen.findByRole('dialog'))
    fireEvent.click(dialog.getByRole('button', { name: '开始会议' }))
    await waitFor(() => expect(posts).toHaveLength(1))
    expect(dialog.getByLabelText(/允许本场转写发送到文字模型/)).toBeDisabled()
    expect(dialog.getByRole('button', { name: '取消' })).toBeEnabled()
    await act(async () => { release(); await create })
    await waitFor(() => expect(messages('startCapture')).toEqual([{
      action: 'startCapture', meetingId: 'target', audioSource: 'system',
      expectedSpeechProvider: 'apple_local', expectedSpeechRevision: 1,
    }]))
    expect(posts[0]).not.toHaveProperty('audio_digest')
  })

  it('blocks a live cloud service whose settings failed to load', async () => {
    const { messages, posts } = await boot({ missingSpeechSettings: true })
    fireEvent.click((await screen.findAllByRole('button', { name: '开始会议' }))[0])
    const dialog = within(await screen.findByRole('dialog'))
    expect(dialog.getByText(/无法确认云端转写设置/)).toBeInTheDocument()
    expect(dialog.getByRole('button', { name: '开始会议' })).toBeDisabled()
    expect(posts).toHaveLength(0)
    expect(messages('startCapture')).toHaveLength(0)
  })

  it.each(['bound', 'created'])('checks the selected digest before renaming a %s import target', async path => {
    const { messages, posts, open, pick, edits } = await boot({
      bound: path === 'bound', failHomeOnce: path === 'created', duplicate: true,
    })
    if (path === 'bound') fireEvent.click((await screen.findAllByRole('button', { name: '选择音频导入' }))[0])
    const dialog = path === 'bound' ? within(await screen.findByRole('dialog')) : await open()
    expect(dialog.queryByText('合成.wav')).toBeNull()
    const requestId = pick(dialog)
    const submit = dialog.getByRole('button', { name: '导入并转写' })
    if (path === 'created') {
      fireEvent.click(submit)
      await dialog.findByRole('alert')
    }
    fireEvent.click(dialog.getByRole('button', { name: '更换音频' }))
    publish({ audioSelectionRequestId: requestId, audioFile: { ...file, id: 'other', digest: 'b'.repeat(64) } })
    fireEvent.change(dialog.getByLabelText('会议名称'), { target: { value: '坏\u0007名称' } })
    fireEvent.click(submit)
    expect(edits).toHaveLength(0)
    fireEvent.change(dialog.getByLabelText('会议名称'), { target: { value: '更正名称' } })
    fireEvent.click(submit)
    await waitFor(() => expect(edits).toHaveLength(1))
    expect(edits[0]).toMatchObject({
      method: 'POST', path: '/live/v2/meetings/target/permissions', body: { audio_digest: 'b'.repeat(64), auto_search: false },
    })
    expect(posts).toHaveLength(path === 'bound' ? 0 : 1)
    expect(messages('importAudioFile')).toHaveLength(0)
    expect(dialog.getByRole('alert')).toHaveTextContent(/同一份录音/)
  })
})
