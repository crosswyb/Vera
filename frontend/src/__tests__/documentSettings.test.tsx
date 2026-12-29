import { act, fireEvent, render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { VaultSettings } from '../components/settings/VaultSettings'
import { VaultMeetingTools } from '../components/meeting/VaultMeetingTools'
import type { Vault, VaultApi } from '../lib/vaultTypes'

const v: Vault = {
  id: 'demo-private', name: '合成笔记库', epoch: 1, enabled: true, shared: false, auto: true,
  outputs: ['note', 'minutes', 'audio'], folder: '原目录', template: 'project', quotes: false,
  read_folders: ['标准'], match_folders: ['公司'], purposes: ['ask'],
}
const toggle = (label: string) => fireEvent.click(screen.getByLabelText(label))
const save = () => screen.getByRole('button', { name: '保存设置' })
const ack = () => screen.getByLabelText(/我确认这是本机私人库/)

it('only changes the document folder, retains other automatic destinations and requests both new grants explicitly', async () => {
  vi.useFakeTimers()
  try {
    let saved = v
    const api = vi.fn(async (path: string, opts?: { method?: string; body?: Partial<Vault> }) => {
      if (!opts?.method) return { vaults: [saved] }
      saved = { ...saved, ...opts.body, epoch: saved.epoch + 1 }
      return { vault: saved }
    })
    await act(async () => { render(<VaultSettings api={api as VaultApi} />) })
    expect(screen.getByLabelText('会后自动存入纪要')).not.toBeChecked()
    expect(screen.getByLabelText('同时存入完整转写')).not.toBeChecked()
    expect(screen.queryByLabelText('纪要导出模板')).toBeNull()
    toggle('会后自动存入纪要')
    fireEvent.click(ack())
    toggle('同时存入完整转写')
    expect(ack()).not.toBeChecked()
    const folder = screen.getByLabelText('存入文件夹')
    fireEvent.change(folder, { target: { value: '../笔记' } })
    expect(folder).toHaveAttribute('aria-invalid', 'true')
    fireEvent.click(ack())
    expect(save()).toBeDisabled()
    fireEvent.change(folder, { target: { value: '新目录' } })
    expect(ack()).not.toBeChecked()
    fireEvent.click(ack())
    await act(async () => { fireEvent.click(save()) })
    const body = api.mock.calls.find(([, opts]) => opts?.method === 'PUT')?.[1]?.body
    expect(body).toMatchObject({
      outputs: ['note', 'minutes', 'audio', 'transcript'], document_auto: true, document_transcript: true,
      folders: { minutes: '新目录', transcript: '新目录' }, auto: true, ack_local_visibility: true,
    })
    for (const key of ['read_folders', 'purposes', 'match_folders', 'folder']) expect(body).not.toHaveProperty(key)
    expect(screen.getByText('笔记库设置已保存。')).toBeVisible()
    expect(api.mock.calls.every(([path]) => path.startsWith('/live/v2/vaults'))).toBe(true)
  } finally { vi.useRealTimers() }
})

it.each([true, false])('disabling paired transcript preserves only an independent grant (%s)', async independent => {
  vi.useFakeTimers()
  try {
    const row = { ...v, outputs: ['minutes', 'transcript'], independent_transcript: independent, document_transcript: true }
    const api = vi.fn(async (_: string, options?: { method?: string; body?: Partial<Vault> }) =>
      options?.method ? { vault: { ...row, ...options.body, epoch: 2 } } : { vaults: [row] })
    await act(async () => { render(<VaultSettings api={api as VaultApi} />) })
    toggle('同时存入完整转写')
    fireEvent.click(ack())
    await act(async () => { fireEvent.click(save()) })
    expect(api.mock.calls[1][1]?.body?.outputs).toEqual(independent ? ['minutes', 'transcript'] : ['minutes'])
  } finally { vi.useRealTimers() }
})

it('requires a fresh private choice after native selection, rejects cloud and unconfirmed saves', async () => {
  vi.useFakeTimers()
  try {
    let rows = [{ ...v, sync_location: true }]
    const connected = vi.fn()
    const api = vi.fn(async (_: string, opts?: { method?: string }) =>
      opts?.method ? { vault: rows[1] } : { vaults: rows })
    await act(async () => { render(<VaultSettings api={api as VaultApi} onConnected={connected} />) })
    expect(screen.getByLabelText('共享或多设备同步库')).toBeDisabled()
    expect(screen.getByLabelText('会后自动存入纪要')).toBeDisabled()
    expect(screen.getByRole('button', { name: '连接并预览' })).toBeDisabled()
    rows = [...rows, { ...v, id: 'second', enabled: false, sync_location: false, folder: '新库' }]
    await act(async () => { window.dispatchEvent(new Event('vera-vaults-changed')) })
    expect(screen.getByLabelText('存入文件夹')).toHaveValue('新库')
    expect(ack()).toHaveAccessibleName(/已核对目录和写入范围/)
    expect(ack()).not.toBeChecked()
    fireEvent.click(ack())
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '连接并预览' })) })
    expect(connected).not.toHaveBeenCalled()
    expect(screen.getByRole('alert')).toHaveTextContent('未确认设置已保存')
  } finally { vi.useRealTimers() }
})

it('distinguishes saved minutes by the verified current ID, never by order, a different vault or the largest revision', async () => {
  vi.useFakeTimers()
  try {
    const item = { kind: 'minutes', vault_id: v.id, state: 'written' }
    const items = [
      { ...item, id: 'legacy', rev: 8, path: '会议/旧稿.md' },
      { ...item, id: 'current', rev: 2, path: '会议/新稿.md' },
      { ...item, id: 'transcript', kind: 'transcript', rev: 3, path: '转写.md' },
    ]
    let documents = [
      { vault_id: 'other', state: 'current', id: 'legacy' },
      { vault_id: v.id, state: 'current', id: 'current' },
    ]
    const api = vi.fn(async (path: string) => path.startsWith('/live/v2/vaults?meeting_id=') ? { vaults: [v] } : { items, documents })
    await act(async () => { render(<VaultMeetingTools api={api as VaultApi} meetingId="one" />) })
    const read = () => fireEvent.click(screen.getByRole('button', { name: '查看本场同步记录' }))
    await act(async () => { read() })
    expect(screen.getByText(/会议\/新稿.md/)).toHaveTextContent('当前纪要')
    expect(screen.getByText(/会议\/旧稿.md/)).toHaveTextContent('历史纪要')
    expect(screen.getByText(/转写.md/)).toHaveTextContent('已写入本机库')

    documents = [{ vault_id: v.id, state: 'edited', id: 'current' }]
    await act(async () => { read() })
    expect(screen.queryByText(/当前纪要/)).toBeNull()
    expect(screen.getByText(/会议\/新稿.md/)).toHaveTextContent('库内有修改')
  } finally {
    vi.useRealTimers()
  }
})

const transcript = { ...v, outputs: ['transcript', 'note', 'audio'], independent_transcript: true }
const preview = { complete: true, receipt: 'sealed', items: [{ kind: 'transcript', path: '示例.md', state: 'preview' }] }
const storeTranscript = () => fireEvent.click(screen.getByRole('button', { name: '存入 Obsidian' }))

it('writes only the transcript to the displayed folder once, even with another choice checked', async () => {
  vi.useFakeTimers()
  try {
    const api = vi.fn().mockResolvedValueOnce({ vaults: [{ ...transcript, folders: { transcript: '原话' } }] })
      .mockResolvedValueOnce(preview)
      .mockResolvedValueOnce({ complete: true, items: [{ ...preview.items[0], state: 'written', id: 'one' }] })
    await act(async () => { render(<VaultMeetingTools api={api} meetingId="one" />) })
    expect(screen.getByText('合成笔记库 / 原话')).toBeVisible()
    fireEvent.click(screen.getByText('选择其他内容'))
    toggle('我写的手记')
    await act(async () => { storeTranscript(); storeTranscript() })
    expect(screen.getByLabelText('我写的手记')).not.toBeChecked()
    const target = { vault_id: v.id, expected_epoch: v.epoch, kinds: ['transcript'] }
    expect(api.mock.calls.slice(1)).toEqual([
      ['/live/v2/meetings/one/exports', { method: 'POST', signal: expect.any(AbortSignal), body: { ...target, mode: 'preview' } }],
      ['/live/v2/meetings/one/exports', { method: 'POST', signal: expect.any(AbortSignal), body: { ...target, mode: 'publish', receipt: 'sealed' } }],
    ])
    expect(screen.getByText(/已写入本机库/)).toBeVisible()
    expect(screen.getByRole('button', { name: '用 Obsidian 打开这份文件' })).toBeVisible()
  } finally { vi.useRealTimers() }
})

it.each(['meeting', 'vault', 'revoked'])('does not publish after a late preview across %s changes', async change => {
  vi.useFakeTimers()
  try {
    let finish!: (result: unknown) => void
    const pending = new Promise(resolve => { finish = resolve })
    const api = vi.fn(async (path: string) => path.endsWith('/exports') ? pending :
      { vaults: [transcript, { ...transcript, id: 'second' }] })
    const ui = (id: string) => <VaultMeetingTools api={api as VaultApi} meetingId={id} />
    const view = render(ui('one'))
    await act(async () => {})
    storeTranscript()
    await act(async () => {
      if (change === 'meeting') view.rerender(ui('two'))
      if (change === 'vault') fireEvent.change(screen.getByLabelText('目标笔记库'), { target: { value: 'second' } })
      if (change === 'revoked') window.dispatchEvent(new Event('vera-vaults-changed'))
    })
    await act(async () => { finish(preview) })
    expect(api.mock.calls.filter(([path]) => path.endsWith('/exports'))).toHaveLength(1)
    expect(screen.queryByText(/示例.md/)).toBeNull()
  } finally { vi.useRealTimers() }
})

it.each(['shared', 'sync_location', 'edited', 'unchanged', 'missing_receipt', 'blocked'])(
  'never silently publishes a %s preview', async scenario => {
    vi.useFakeTimers()
    try {
      const api = vi.fn().mockResolvedValueOnce({ vaults: [{ ...transcript, [scenario]: true }] })
        .mockResolvedValueOnce({ ...preview, receipt: scenario === 'missing_receipt' ? undefined : preview.receipt,
          items: [{ ...preview.items[0], edited: scenario === 'edited',
            state: ['unchanged', 'blocked'].includes(scenario) ? scenario : 'preview' }] })
      await act(async () => { render(<VaultMeetingTools api={api} meetingId="one" />) })
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: /存入 Obsidian|预览后写入/ })) })
      expect(api).toHaveBeenCalledTimes(2)
      expect(!!screen.queryByRole('button', { name: /写入本机库|保留原文件并另存新版/ })).toBe(
        ['shared', 'sync_location', 'edited'].includes(scenario))
    } finally { vi.useRealTimers() }
  },
)

it('lets an owner change the transcript folder without moving other outputs', async () => {
  vi.useFakeTimers()
  try {
    const row = { ...transcript, folders: { minutes: '纪要', transcript: '原话', note: '手记' } }
    const api = vi.fn(async (_: string, opts?: { method?: string; body?: Partial<Vault> }) =>
      opts?.method ? { vault: { ...row, ...opts.body, epoch: 2 } } : { vaults: [row] })
    await act(async () => { render(<VaultSettings api={api as VaultApi} />) })
    const folder = screen.getByLabelText('完整转写文件夹')
    expect(folder).toHaveValue('原话')
    fireEvent.change(folder, { target: { value: '../无效' } })
    fireEvent.click(ack())
    expect(save()).toBeDisabled()
    fireEvent.change(folder, { target: { value: '新目录/原话' } })
    expect(ack()).not.toBeChecked()
    fireEvent.click(ack())
    await act(async () => { fireEvent.click(save()) })
    expect(api.mock.calls[1][1]?.body?.folders).toEqual({ minutes: '纪要', transcript: '新目录/原话', note: '手记' })
    expect(screen.getByText('笔记库设置已保存。')).toBeVisible()
  } finally { vi.useRealTimers() }
})

it('keeps paired-only transcription separate until manual access is explicitly saved', async () => {
  vi.useFakeTimers()
  try {
    const paired = { ...transcript, document_transcript: true, independent_transcript: false, outputs: ['minutes', 'transcript'] }
    const api = vi.fn().mockResolvedValue({ vaults: [paired] })
    const ui = render(<VaultMeetingTools api={api} meetingId="one" />)
    await act(async () => {})
    expect(screen.queryByRole('button', { name: '存入 Obsidian' })).toBeNull()
    ui.unmount()
    await act(async () => { render(<VaultSettings api={api} />) })
    toggle('允许单独存入完整转写')
    expect(save()).toBeDisabled()
    fireEvent.click(ack())
    api.mockResolvedValueOnce({ vault: { ...paired, epoch: 2, independent_transcript: true } })
    await act(async () => { fireEvent.click(save()) })
    expect(api.mock.calls.find(([, opts]) => opts?.method === 'PUT')?.[1].body).toMatchObject({
      document_transcript: true, independent_transcript: true, ack_local_visibility: true,
    })
  } finally { vi.useRealTimers() }
})
