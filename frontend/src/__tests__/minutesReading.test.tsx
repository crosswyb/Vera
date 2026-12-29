import { expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { MinutesWorkspace } from '../components/meeting/MinutesWorkspace'
import type { LocalApi } from '../components/meeting/LocalMeetingMaterials'

const original = {
  id: 'old', text: '演示时考虑撤回样机', kind: 'decision', status: 'superseded',
  source_refs: [{ segment_id: 'old', quote: '先收回样机？', start_ms: 3000, revision: 1 }],
}
const chosen = {
  id: 'chosen', text: '保留样机用于演示', kind: 'decision', status: 'stated',
  source_refs: [{ segment_id: 'later', quote: '还是保留，方便演示。', start_ms: 9000, revision: 2 }],
}
const action = { id: 'followup', text: '核对清单', kind: 'action', status: 'assigned', roles: { assigned: '甲' } }
const reading = {
  focus: [], decisions: [chosen], actions: [action],
  questions: [{ id: 'maybe', text: '是否延期？', kind: 'question', status: 'disputed' }],
  topics: [{ title: '展品安排', items: [chosen, original] }],
  metrics: [{ id: 'quantity', text: '样机数减少', kind: 'material', cells: ['数量', '5', '3', '−2'] }],
}
const page = {
  title: '合成展会', reading, complete: true, revision: 5, enabled: true, state: 'ready',
  run: 'run', total: 1, items: [original], transcript_gaps: true,
}
const button = (name: string | RegExp) => screen.getByRole('button', { name })

it('presents the approved reading first, keeping disputed items out of tasks and original claims in review', async () => {
  vi.useFakeTimers()
  const originalShow = HTMLDialogElement.prototype.showModal
  const originalClose = HTMLDialogElement.prototype.close
  HTMLDialogElement.prototype.showModal = function () { this.open = true }
  HTMLDialogElement.prototype.close = function () { this.open = false }
  try {
    const api = vi.fn().mockResolvedValue(page)
    const locate = vi.fn()
    await act(async () => {
      render(<MinutesWorkspace meetingId="demo" api={api as LocalApi} native={false} onLocate={locate} />)
    })
    expect(screen.getByText(/转写有缺失区间/)).toBeVisible()
    expect(screen.queryByText(/本版完整/)).toBeNull()
    expect(screen.getAllByRole('checkbox')).toHaveLength(1)
    expect(screen.getByText('是否延期？')).toBeVisible()
    expect(screen.getByRole('cell', { name: '−2' })).toBeVisible()
    expect(screen.queryByText(original.text)).toBeNull()
    fireEvent.click(button('核对原话 · 00:09'))
    const evidence = within(screen.getByRole('dialog'))
    expect(evidence.getAllByRole('blockquote').map(el => el.textContent)).toEqual(['先收回样机？', '还是保留，方便演示。'])
    fireEvent.click(evidence.getByRole('button', { name: '定位原话 · 00:09' }))
    expect(locate).toHaveBeenCalledWith('later', 2)
    fireEvent.click(button('议题核对'))
    expect(screen.getByText(original.text)).toBeVisible()
    fireEvent.click(button('全部事实'))
    expect(button('全场重点')).toBeVisible()
    fireEvent.click(button('回到纪要'))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.getByText(chosen.text)).toBeVisible()
    expect(api).toHaveBeenCalledTimes(1)
  } finally {
    HTMLDialogElement.prototype.showModal = originalShow
    HTMLDialogElement.prototype.close = originalClose
    vi.useRealTimers()
  }
})

it('allows the already authorized historical projection in a shared library only after explicit selection and consent', async () => {
  vi.useFakeTimers()
  try {
    const vault = {
      id: 'legacy', enabled: true, shared: true, name: '历史库', folder: '原有目录',
      outputs: ['minutes', 'transcript', 'audio', 'note'], document_transcript: true,
    }
    let saved = false
    const calls: unknown[] = []
    const api = vi.fn(async (path: string, options?: { body?: { mode: string } }) => {
      if (path.endsWith('/vaults')) return { vaults: [vault] }
      if (!path.endsWith('/exports')) return page
      if (!options?.body) return { documents: [
        { vault_id: vault.id, draft: false, state: saved ? 'current' : 'not_saved', id: saved ? 'file' : undefined, source_revision: 5 },
      ] }
      calls.push(options.body)
      saved = options.body.mode === 'publish'
      return { receipt: 'r', items: [
        { kind: 'minutes', state: saved ? 'written' : 'preview', content: '历史核对稿内容', source_revision: 5, path: '原有目录/会议.md' },
      ] }
    })
    await act(async () => {
      render(<MinutesWorkspace meetingId="demo" api={api as unknown as LocalApi} native onLocate={vi.fn()} />)
    })
    await act(async () => { fireEvent.click(button('存入 Obsidian')) })
    expect(calls).toHaveLength(0)
    expect(screen.getByRole('option', { name: /共享或同步库/ })).toBeVisible()
    fireEvent.change(screen.getByRole('combobox'), { target: { value: vault.id } })
    await act(async () => { fireEvent.click(button('继续')) })
    expect(calls).toEqual([{ mode: 'preview', vault_id: vault.id, kinds: ['minutes'] }])
    expect(screen.getByText('历史核对稿内容')).toBeVisible()
    expect(button('确认存入')).toBeDisabled()
    fireEvent.click(screen.getByLabelText(/确认将这份历史核对稿/))
    await act(async () => { fireEvent.click(button('确认存入')) })
    expect(calls).toHaveLength(2)
    expect(calls[1]).toEqual({ mode: 'publish', vault_id: vault.id, kinds: ['minutes'], receipt: 'r' })
    expect(button('在 Obsidian 打开')).toBeVisible()
  } finally {
    vi.useRealTimers()
  }
})

it('omits empty columns and work, and never promotes a disputed task by opening its topic', async () => {
  vi.useFakeTimers()
  try {
    const disputed = { ...action, text: '待核工作' }
    const api = vi.fn().mockResolvedValue({ ...page, reading: {
      ...reading, actions: [], questions: [disputed],
      metrics: [{ ...reading.metrics[0], cells: ['数量', '—', '3', '—'] }],
      topics: [{ title: '责任待核', items: [disputed] }],
    } })
    await act(async () => {
      render(<MinutesWorkspace meetingId="demo" api={api as LocalApi} native={false} onLocate={vi.fn()} />)
    })
    expect(screen.getAllByRole('columnheader').map(el => el.textContent)).toEqual(['指标', '记录值', '原话'])
    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(screen.queryByText('后续工作')).toBeNull()
    fireEvent.click(button('议题核对'))
    expect(screen.queryByText(/已指派/)).toBeNull()
    expect(within(screen.getByRole('dialog')).getByText(/待确认/)).toBeVisible()
  } finally {
    vi.useRealTimers()
  }
})

it('checks revisions on inline owner edits and completion and reloads the canonical state', async () => {
  vi.useFakeTimers()
  try {
    const api = vi.fn()
      .mockResolvedValueOnce(page)
      .mockRejectedValueOnce(new Error('修订冲突'))
      .mockResolvedValueOnce({ event_id: 'e1' })
      .mockResolvedValueOnce({ ...page, revision: 6, reading: { ...reading, actions: [{ ...action, roles: { assigned: '乙' } }] } })
      .mockResolvedValueOnce({ event_id: 'e2' })
      .mockResolvedValueOnce({ ...page, revision: 7, reading: { ...reading, actions: [{ ...action, status: 'done' }] } })
    await act(async () => {
      render(<MinutesWorkspace meetingId="demo" api={api as LocalApi} native={false} onLocate={vi.fn()} />)
    })
    fireEvent.click(button('负责人 · 核对清单'))
    expect(screen.getByDisplayValue('甲')).toBeVisible()
    fireEvent.change(screen.getByLabelText('负责人姓名'), { target: { value: '乙' } })
    await act(async () => { fireEvent.click(button('保存负责人')) })
    expect(screen.getByText('修订冲突')).toBeVisible()
    expect(screen.getByDisplayValue('乙')).toBeVisible()
    await act(async () => { fireEvent.click(button('保存负责人')) })
    expect(api.mock.calls[2][1].body).toMatchObject({
      expected_revision: 5, fact_id: 'followup', field: 'assigned', value: '乙',
    })
    expect(screen.getByText('乙')).toBeVisible()
    await act(async () => { fireEvent.click(screen.getByRole('checkbox')) })
    expect(api.mock.calls[4][1].body).toMatchObject({
      expected_revision: 6, fact_id: 'followup', field: 'status', value: 'done',
    })
    expect(screen.getByRole('checkbox')).toBeChecked()
    expect(screen.getByRole('checkbox')).toBeEnabled()
  } finally {
    vi.useRealTimers()
  }
})

it('keeps pending assignments visible, supports clearing a team and unlocks after an unchanged refresh', async () => {
  vi.useFakeTimers()
  try {
    const work = { ...action, status: 'done', roles: { team: '交付组' } }
    const questions = Array.from({ length: 8 }, (_, i) => ({
      ...work, id: 'pending-' + i, text: '条件任务' + i, status: 'conditional', fields: { due: '周五' },
    }))
    const decision = { ...chosen, status: 'disputed', fields: { due: '下周一' } }
    const api = vi.fn(async (path: string, _opts?: unknown) => path.endsWith('/events')
      ? { event_id: 'saved' } : { ...page, reading: { ...reading, actions: [work], decisions: [], questions: [...questions, decision] } })
    await act(async () => {
      render(<MinutesWorkspace meetingId="demo" api={api as LocalApi} native={false} onLocate={vi.fn()} />)
    })
    expect(screen.queryByText('条件任务7')).toBeNull()
    fireEvent.click(button('展开其余 3 项待确认'))
    expect(screen.getByText('待核实 · 下周一')).toBeVisible()
    expect(screen.getByText('条件任务7')).toBeVisible()
    expect(screen.getAllByText('有条件 · 交付组 · 周五')).toHaveLength(8)
    await act(async () => { fireEvent.click(screen.getByRole('checkbox')) })
    expect(api.mock.calls[1][1]).toMatchObject({ body: { field: 'status', value: 'assigned' } })
    fireEvent.click(button('负责人 · 核对清单'))
    fireEvent.change(screen.getByDisplayValue('交付组'), { target: { value: '' } })
    await act(async () => { fireEvent.click(button('清空负责人')) })
    expect(api.mock.calls[3][1]).toMatchObject({ body: { field: 'team', value: '' } })
    expect(screen.queryByLabelText('负责人姓名')).toBeNull()
    expect(screen.getByRole('checkbox')).toBeEnabled()
  } finally {
    vi.useRealTimers()
  }
})

it('allows an old receipt to upgrade but never publishes or previews private categories when reading the note', async () => {
  vi.useFakeTimers()
  try {
    const vault = { id: 'demo', enabled: true, name: '合成库', folder: '会议', shared: false, outputs: ['minutes', 'transcript', 'note', 'audio'] }
    const api = vi.fn(async (path: string, options?: { method?: string }) => {
      if (path.endsWith('/vaults')) return { vaults: [vault] }
      if (path.endsWith('/exports')) return {
        documents: [{ vault_id: 'demo', state: 'outdated' }], receipt: 'preview-1',
        items: [options?.method === 'POST'
        ? { kind: 'minutes', state: 'preview', content: '# 合成展品清单', source_revision: 5, path: '会议/展品清单.md' }
        : { kind: 'minutes', state: 'written', reading_version: 0, id: 'v1', source_revision: 5 }] }
      return page
    })
    await act(async () => {
      render(<MinutesWorkspace meetingId="demo" api={api as LocalApi} native onLocate={vi.fn()} />)
    })
    expect(button('更新笔记')).toBeVisible()
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(api.mock.calls.filter(([, opts]) => opts?.method === 'POST')).toHaveLength(0)
    await act(async () => { fireEvent.click(button('更新笔记')) })
    expect(screen.getByText('# 合成展品清单')).toBeVisible()
    const posts = api.mock.calls.filter(([, opts]) => opts?.method === 'POST')
    expect(posts).toHaveLength(1)
    expect(posts[0][1]).toMatchObject({ body: { mode: 'preview', kinds: ['minutes'] } })
  } finally {
    vi.useRealTimers()
  }
})
