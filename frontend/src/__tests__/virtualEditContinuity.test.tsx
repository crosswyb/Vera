import { afterEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { SpeakerLocalSettingsTab } from '../components/settings/SpeakerLocalSettingsTab'
import { FeishuSettingsTab } from '../components/settings/FeishuSettingsTab'
import { VaultKnowledge } from '../components/meeting/VaultKnowledge'
import { VaultMeetingTools } from '../components/meeting/VaultMeetingTools'
import type { Vault } from '../lib/vaultTypes'

afterEach(cleanup)

const vault: Vault = {
  id: 'vault', name: '合成笔记库', enabled: true, paused: false, auto: false, template: 'default',
  folder: 'Meetings', quotes: false, shared: false, epoch: 1, outputs: ['minutes', 'knowledge'],
  match_folders: ['客户'], read_folders: [], purposes: [],
}

function scrollAway(node: HTMLElement) {
  const viewport = node.closest('.vera-scroll')!
  fireEvent.scroll(viewport, { target: { scrollTop: 3700 } })
  expect(node).not.toBeInTheDocument()
  return () => fireEvent.scroll(viewport, { target: { scrollTop: 0 } })
}

it('keeps an unfinished rename without stealing focus when scrolling back', async () => {
  const profiles = Array.from({ length: 90 }, (_, i) => ({
    profile_id: 'p' + i, display_name: '发言人' + i, state: 'active', version: 1,
    active_samples: 2, pending_samples: 0, failed_samples: 0, cleanup_pending_samples: 0,
    source_meeting_count: 1, samples: [],
  }))
  const api = vi.fn(async (path: string) => path.endsWith('/settings')
    ? { enabled: true, retention_days: 90 } : { profiles, vault_warning: '' })
  render(<>
    <button>其他操作</button>
    <SpeakerLocalSettingsTab api={api as never} effectiveTheme="light" nativeAvailable={false}
      nativeState={null} onOpenTranscriptSource={() => {}} />
  </>)
  fireEvent.click((await screen.findAllByText('改名'))[0])
  const field = screen.getByLabelText('修改发言人称呼')
  fireEvent.change(field, { target: { value: '尚未提交的称呼' } })
  const back = scrollAway(field)
  const other = screen.getByText('其他操作')
  other.focus()
  back()
  const current = screen.getByLabelText('修改发言人称呼')
  expect(current).toHaveValue('尚未提交的称呼')
  expect(other).toHaveFocus()
  fireEvent.keyDown(current, { key: 'Escape' })
  expect(screen.queryByLabelText('修改发言人称呼')).toBeNull()
})

it('preserves each knowledge decision draft across scrolls and clears it for a new decision token', async () => {
  const items = Array.from({ length: 90 }, (_, i) => ({
    id: 'k' + i, title: '知识' + i, type: 'method', body: '合成材料', scope: '本期', state: 'pending',
    evidence_count: 1, eligible: true, decision_token: 'decision' + i,
    previous: [{ id: 'old' + i, title: '旧知识', body: '旧结论', scope: '上期', relation: 'conflict' }],
  }))
  const api = vi.fn(async () => ({ items: [...items], revision: 1 }))
  render(<VaultKnowledge api={api as never} v={vault} mid="m" />)
  fireEvent.click(screen.getByText('从会议留下可复用的知识'))
  const load = screen.getByText('读取本场知识候选')
  fireEvent.click(load)
  fireEvent.click((await screen.findAllByLabelText(/选定对照/))[0])
  fireEvent.change(screen.getAllByLabelText(/处理分歧/)[0], { target: { value: 'restrict' } })
  const field = screen.getByLabelText(/限定后的具体范围/)
  fireEvent.change(field, { target: { value: '仅限甲项目' } })
  const back = scrollAway(field)
  back()
  expect(screen.getAllByLabelText(/选定对照/)[0]).toBeChecked()
  expect(screen.getByLabelText(/限定后的具体范围/)).toHaveValue('仅限甲项目')
  items[0] = { ...items[0], decision_token: 'updated', title: '新知识' }
  fireEvent.click(load)
  await screen.findByText('新知识')
  expect(screen.queryByLabelText(/限定后的具体范围/)).toBeNull()
  expect(screen.getAllByLabelText(/选定对照/)[0]).not.toBeChecked()
})

function exportsFixture() {
  return Array.from({ length: 90 }, (_, i) => ({
    id: 'export' + i, vault_id: vault.id, kind: 'minutes', path: '会议/测试' + i + '.md', state: 'written', rev: 1,
  }))
}

// A reloaded virtual row may mount before its external-store subscription
// flushes. Click once, then observe the editor belonging to that exact row.
async function openUriEditor(path: RegExp = /会议\/测试0\.md · 第 1 版/) {
  const row = within(await screen.findByText(path))
  fireEvent.click(row.getByText('核对此页的 Obsidian 库标识'))
  const field = await row.findByLabelText('此文件的 URI')
  expect(field).toBeVisible()
  return field
}

it('keeps URI confirmation only for the same file path and revision', async () => {
  const items = exportsFixture()
  const api = vi.fn(async (path: string) => path.startsWith('/live/v2/vaults?meeting_id=') ? { vaults: [vault] } : { items: [...items] })
  render(<VaultMeetingTools api={api as never} meetingId="m" />)
  const load = await screen.findByText('查看本场同步记录')
  fireEvent.click(load)
  const field = await openUriEditor()
  fireEvent.change(field, { target: { value: 'obsidian://open?vault=test' } })
  fireEvent.click(screen.getByLabelText(/已核对是同一库/))
  const back = scrollAway(field)
  back()
  expect(screen.queryAllByLabelText(/此文件的 URI/)[0]).toHaveValue('obsidian://open?vault=test')
  expect(screen.getByLabelText(/已核对是同一库/)).toBeChecked()
  items[0] = { ...items[0], path: '会议/新位置.md' }
  fireEvent.click(load)
  const moved = /会议\/新位置\.md · 第 1 版/
  await screen.findByText(moved)
  expect(screen.queryByText('核对并绑定库 ID')).toBeNull()
  const newField = await openUriEditor(moved)
  expect(newField).toHaveValue('')
  expect(screen.getByLabelText(/已核对是同一库/)).not.toBeChecked()
  expect(screen.getByText('核对并绑定库 ID')).toBeDisabled()
  fireEvent.change(newField, { target: { value: 'obsidian://open?vault=new' } })
  items[0] = { ...items[0], rev: 2 }
  fireEvent.click(load)
  await screen.findByText(/新位置.md · 第 2 版/)
  expect(screen.queryByLabelText('此文件的 URI')).toBeNull()
})

it('keeps relocation evidence and consent while a virtualized write is pending', async () => {
  const items = exportsFixture()
  let finish!: () => void
  const writing = new Promise<void>((resolve) => { finish = resolve })
  const api = vi.fn(async (path: string, opts?: { method?: string }) => {
    if (path.startsWith('/live/v2/vaults?meeting_id=')) return { vaults: [vault] }
    if (path.endsWith('/exports')) return { items: [...items] }
    if (opts?.method === 'POST') return writing
    return {
      original_path: items[0].path, epoch: 1,
      candidates: [{ candidate: 'original', path: items[0].path, same_object: false, same_path: true }],
    }
  })
  render(<VaultMeetingTools api={api as never} meetingId="m" />)
  fireEvent.click(await screen.findByText('查看本场同步记录'))
  const first = (await screen.findAllByText('已发布的页移动了？'))[0]
  fireEvent.click(first)
  fireEvent.click(within(first.closest('details')!).getByText('查找此版本的新位置'))
  const checked = await screen.findByLabelText(/原位置编辑保存后的同页/)
  fireEvent.click(checked)
  fireEvent.click(screen.getByLabelText(/有我保留的编辑/))
  scrollAway(checked)()
  expect(screen.getByLabelText(/原位置编辑保存后的同页/)).toBeChecked()
  expect(screen.getByLabelText(/有我保留的编辑/)).toBeChecked()
  const write = screen.getByRole('button', { name: '更新此版本的位置' })
  fireEvent.click(write)
  const back = scrollAway(write)
  back()
  const pending = screen.getByRole('button', { name: '更新此版本的位置' })
  expect(pending).toBeDisabled()
  fireEvent.click(pending)
  const returnToTop = scrollAway(pending)
  await act(async () => { finish(); await writing })
  returnToTop()
  expect(screen.getByText(/已重连该版本/)).toBeVisible()
  expect(api.mock.calls.filter(([, opts]) => opts?.method === 'POST')).toHaveLength(1)
  expect(api.mock.calls.filter(([path]) => path.endsWith('/exports'))).toHaveLength(2)
})

it('prevents a second URI binding during a pending request and preserves failure feedback', async () => {
  const items = exportsFixture()
  let fail!: (reason: Error) => void
  const writing = new Promise<void>((_, reject) => { fail = reject })
  const api = vi.fn(async (path: string) => {
    if (path.startsWith('/live/v2/vaults?meeting_id=')) return { vaults: [vault] }
    if (path.endsWith('/verified-id')) return writing
    return { items }
  })
  render(<VaultMeetingTools api={api as never} meetingId="m" />)
  fireEvent.click(await screen.findByText('查看本场同步记录'))
  fireEvent.change(await openUriEditor(), { target: { value: 'obsidian://open?vault=test' } })
  fireEvent.click(screen.getByLabelText(/已核对是同一库/))
  const bind = screen.getByText('核对并绑定库 ID')
  fireEvent.click(bind)
  scrollAway(bind)()
  expect(screen.getByText('核对并绑定库 ID')).toBeDisabled()
  await act(async () => { fail(new Error('合成定位失败')) })
  expect(screen.getByText('合成定位失败')).toBeVisible()
  expect(screen.getByText('核对并绑定库 ID')).toBeEnabled()
  expect(api.mock.calls.filter(([path]) => path.endsWith('/verified-id'))).toHaveLength(1)
})

it('discards a previous meeting and its late history response even when both reuse an export ID', async () => {
  const items = exportsFixture()
  let finish!: () => void
  const delayed = new Promise<void>((resolve) => { finish = resolve })
  let refresh = false
  const api = vi.fn(async (path: string) => {
    if (path.startsWith('/live/v2/vaults?meeting_id=')) return { vaults: [vault] }
    if (path.endsWith('/first/exports') && refresh) {
      await delayed
      return { items: [] }
    }
    return { items }
  })
  const view = render(<VaultMeetingTools api={api as never} meetingId="first" />)
  const load = await screen.findByText('查看本场同步记录')
  fireEvent.click(load)
  fireEvent.change(await openUriEditor(), { target: { value: 'first' } })
  fireEvent.click(screen.getByLabelText(/已核对是同一库/))
  refresh = true
  fireEvent.click(load)
  view.rerender(<VaultMeetingTools api={api as never} meetingId="second" />)
  expect(screen.queryByLabelText('此文件的 URI')).toBeNull()
  fireEvent.click(await screen.findByText('查看本场同步记录'))
  const field = await openUriEditor()
  expect(field).toHaveValue('')
  expect(screen.getByLabelText(/已核对是同一库/)).not.toBeChecked()
  fireEvent.change(field, { target: { value: 'second' } })
  await act(async () => { finish(); await delayed })
  expect(screen.getByLabelText('此文件的 URI')).toHaveValue('second')
})

it('keeps Feishu retry confirmation tied to the visible job and blocks it after an account switch', async () => {
  const jobs = Array.from({ length: 100 }, (_, i) => ({
    id: 'task/' + i, title: '记录' + i, retryable: true, state: 'unknown', state_label: '待核对',
  }))
  const data = {
    settings: { revision: 5, enabled: true, folder_name: '资料', folder_token: 'folder' },
    pending: { items: [], more: false }, jobs,
  }
  const api = vi.fn(async (path: string, _opts?: { method?: string }) => {
    if (path.includes('/status')) return { authorized: true, user_name: path.endsWith('?refresh=1') ? '乙' : '甲' }
    return data
  })
  render(<FeishuSettingsTab api={api as never} />)
  fireEvent.click(await screen.findByText('最近同步记录 (100)'))
  const source = screen.getByText('记录0')
  const viewport = source.closest('.vera-scroll')!
  fireEvent.click(screen.getAllByText('核对后重试')[0])
  fireEvent.scroll(viewport, { target: { scrollTop: 3700 } })
  expect(source).not.toBeInTheDocument()
  expect(screen.queryByText('已核对，重新发送')).toBeNull()
  const visibleTitle = screen.getAllByText(/^记录\d+$/)[0].textContent!
  fireEvent.click(screen.getAllByText('核对后重试')[0])
  fireEvent.click(screen.getByText('已核对，重新发送'))
  await screen.findByText('已重新提交同步任务。')
  expect(api).toHaveBeenCalledWith('/live/v2/feishu/jobs/task%2F' + visibleTitle.slice(2) + '/retry',
    { method: 'POST', body: { confirm_unknown: true } })
  fireEvent.change(screen.getByLabelText('云文档保存位置'), { target: { value: 'draft' } })
  fireEvent.click(screen.getByText('刷新状态'))
  await screen.findByText(/草稿仍保留/)
  expect(screen.getByText('已核对，重新发送')).toBeDisabled()
  expect(api.mock.calls.filter(([, opts]) => opts?.method === 'POST')).toHaveLength(1)
})
