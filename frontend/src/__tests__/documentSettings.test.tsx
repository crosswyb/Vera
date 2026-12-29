import { act, fireEvent, render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { VaultSettings } from '../components/settings/VaultSettings'
import { MinutesBudgetSettings } from '../components/meeting/MinutesBudget'
import type { MeetingRecord } from '../lib/types'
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
    expect(ack()).not.toBeChecked()
    fireEvent.click(ack())
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '连接并预览' })) })
    expect(connected).not.toHaveBeenCalled()
    expect(screen.getByRole('alert')).toHaveTextContent('未确认设置已保存')
  } finally { vi.useRealTimers() }
})

it('only reads a budget after expansion, and ignores the previous meeting when its request resolves late', async () => {
  vi.useFakeTimers()
  try {
    let resolveOld!: (value: unknown) => void
    const older = new Promise(resolve => { resolveOld = resolve })
    const response = { revision: 1, currency: 'CNY', model: '示例模型', limit: '6', unpriced_calls: 0 }
    const api = vi.fn(async (path: string) => path.includes('/one/') ? older : response)
    const meetings = [
      { id: 'one', title: '合成一', state: 'ended' }, { id: 'two', title: '合成二', state: 'ended' },
      { id: 'active', title: '进行中', state: 'active' }, { id: 'demo', title: '演示', state: 'ended', mode: 'demo' },
    ] as MeetingRecord[]
    render(<MinutesBudgetSettings api={api as VaultApi} meetings={meetings} meetingId="one" />)
    expect(api).not.toHaveBeenCalled()
    fireEvent.click(screen.getByText('纪要预算与用量'))
    expect(screen.queryByRole('option', { name: /进行中|演示/ })).toBeNull()
    await act(async () => { fireEvent.change(screen.getByRole('combobox'), { target: { value: 'two' } }) })
    await act(async () => { resolveOld({ ...response, limit: '88' }) })
    expect(screen.getByLabelText('本场费用上限')).toHaveValue('6')
    expect(api.mock.calls.map(([path]) => path)).toEqual([
      '/live/v2/meetings/one/minutes/budget', '/live/v2/meetings/two/minutes/budget',
    ])
  } finally { vi.useRealTimers() }
})
