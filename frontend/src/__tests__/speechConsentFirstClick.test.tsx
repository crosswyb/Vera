import { useLayoutEffect, type ReactNode } from 'react'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ImportAudioDialog, PermissionsDialog, SpeechConsentDialog, StartMeetingDialog } from '../components/dialogs/MeetingDialogs'
import { computeSpeechUploadScope } from '../lib/speechConsent'
import type { ServiceSettingsResponse } from '../lib/types'

vi.mock('../components/liquid-glass/glass-dialog', () => ({
  GlassDialog: ({ children }: { children: ReactNode }) => <div role="dialog">{children}</div>,
  GlassDialogContent: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  GlassDialogTitle: ({ children }: { children: ReactNode }) => <h2>{children}</h2>,
  GlassDialogDescription: ({ children }: { children: ReactNode }) => <p>{children}</p>,
}))

afterEach(cleanup)

const fileLabel = '同意上传选定文件进行转写'
const liveLabel = '同意上传上述音源进行实时转写'
const settings: ServiceSettingsResponse = {
  revision: 2,
  speech: {
    file_provider: 'deepseek', live_provider: 'dashscope',
    providers: { dashscope: { destinations: { live: 'wss://speech.example/live' } } },
  },
}
const common = { open: true, nativeAvailable: true, onOpenChange: () => {} }

// A parent layout effect runs after the dialog commits and before passive
// effects. Deliver one real checkbox click in that window, without timers.
function FirstClick({ label, children }: { label?: string; children: ReactNode }) {
  useLayoutEffect(() => {
    if (label) screen.getByLabelText<HTMLInputElement>(label).click()
  }, [label])
  return children
}

async function submit(name: string) {
  const button = screen.getByRole('button', { name })
  expect(button).toBeEnabled()
  await act(async () => { fireEvent.click(button) })
}

describe('first click after a consent control appears', () => {
  it('keeps the first approval when file transcription switches from local to cloud', async () => {
    const onImport = vi.fn(async () => {})
    const state = { canImport: true, audioFile: { id: 'file', name: 'sample.wav', durationMS: 500, bytes: 16044, digest: 'a'.repeat(64) } }
    const dialog = (cloud: boolean) => (
      <FirstClick label={cloud ? fileLabel : undefined}>
        <ImportAudioDialog {...common} settings={cloud ? settings : null} nativeState={state} onImport={onImport} />
      </FirstClick>
    )
    const view = render(dialog(false))
    view.rerender(dialog(true))
    expect(screen.getByLabelText(fileLabel)).toBeChecked()
    await submit('导入并转写')
    expect(onImport).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      speechScope: expect.objectContaining({ provider: 'deepseek', revision: 2 }),
    }))
  })

  it('keeps the first approval when live transcription switches from local to cloud', async () => {
    const onCreate = vi.fn(async () => {})
    const dialog = (cloud: boolean) => (
      <FirstClick label={cloud ? liveLabel : undefined}>
        <StartMeetingDialog {...common} settings={cloud ? settings : null} defaultAudioSource="system" onCreate={onCreate} />
      </FirstClick>
    )
    const view = render(dialog(false))
    view.rerender(dialog(true))
    expect(screen.getByLabelText(liveLabel)).toBeChecked()
    await submit('创建并开始收听')
    expect(onCreate).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      speechScope: expect.objectContaining({ provider: 'dashscope', revision: 2 }),
    }))
  })

  it('accepts a first resume approval and clears it on a settings revision change', async () => {
    const onConfirm = vi.fn(async () => {})
    const dialog = (revision: number) => (
      <FirstClick label={fileLabel}>
        <SpeechConsentDialog {...common} scope={computeSpeechUploadScope({ ...settings, revision }, 'file', ['file'])}
          onConfirm={onConfirm} />
      </FirstClick>
    )
    const view = render(dialog(2))
    expect(screen.getByLabelText(fileLabel)).toBeChecked()
    await submit('允许并继续转写')
    expect(onConfirm).toHaveBeenCalledTimes(1)
    view.rerender(dialog(3))
    expect(screen.getByLabelText(fileLabel)).not.toBeChecked()
    expect(screen.getByRole('button', { name: '允许并继续转写' })).toBeDisabled()
  })

  it.each([false, true])('saves the first model permission change from %s', async (prior) => {
    const onSave = vi.fn(async () => {})
    const recipient = { recipient_id: 'model', name: '测试', base_url: 'https://model.example' }
    const label = '允许转写发送到文字模型'
    render(
      <FirstClick label={label}>
        <PermissionsDialog {...common} recipient={recipient} onSave={onSave}
          initial={{ model: prior, model_recipient: 'model', search: false, auto_search: false }} />
      </FirstClick>,
    )
    expect(screen.getByLabelText<HTMLInputElement>(label).checked).toBe(!prior)
    await submit('保存授权')
    expect(onSave).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ model: !prior }))
  })
})
