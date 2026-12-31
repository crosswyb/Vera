import { act, fireEvent, render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { MinutesWorkspace } from '../components/meeting/MinutesWorkspace'
import { ApiError } from '../lib/api'
import type { LocalApi } from '../components/meeting/LocalMeetingMaterials'

const draft = { markdown: '先做一次合成演练。\n\n## 后续工作\n- 记录结果。\n\n## 讨论\n另有一项待定。', revision: 3, stale: false, manual: true }
const page = { enabled: true, draft, mode: 'draft', state: 'completed', complete: false, revision: 0, items: [] }
const button = (name: string | RegExp) => screen.getByRole('button', { name })

it('refreshes a rejected draft request without resending to a changed recipient', async () => {
  vi.useFakeTimers()
  try {
    const view = (recipient: string) => ({ enabled: true, state: 'failed', mode: 'draft', items: [],
      draft_scope: { restricted: true, total: 8, version: recipient, recipient } })
    const api = vi.fn().mockResolvedValueOnce(view('原模型')).mockRejectedValueOnce(new ApiError('目标已更新', 409))
      .mockResolvedValue(view('新模型'))
    await act(async () => {
      render(<MinutesWorkspace api={api as LocalApi} meetingId="one" native={false} onLocate={vi.fn()}
        hasTranscript modelUnavailable localOnlyActive />)
    })
    expect(screen.getByText(/原模型/)).toBeVisible()
    await act(async () => { fireEvent.click(button('生成纪要正文')) })
    expect(screen.getByRole('alert')).toHaveTextContent('目标已更新')
    expect(screen.getByRole('alert')).not.toHaveTextContent('不要重复提交')
    expect(screen.getByText(/新模型/)).toBeVisible()
    expect(api.mock.calls.filter(([, opt]) => opt?.method === 'POST')).toHaveLength(1)
  } finally {
    vi.useRealTimers()
  }
})

it.each([
  [false, false, 'direct'],
  [true, false, 'all'],
  [true, true, 'all'],
] as const)('one click uses all transcript without a picker (restricted %s, local %s)', async (restricted, local, choice) => {
  vi.useFakeTimers()
  try {
    const snapshot = { enabled: true, state: 'local_only', revision: 0, mode: 'draft', items: [],
      draft_scope: { restricted, total: 120, version: 'bound', recipient: '示例模型 · https://text.invalid' } }
    const api = vi.fn().mockResolvedValueOnce(snapshot).mockResolvedValueOnce({ state: 'pending' })
      .mockResolvedValue({ ...snapshot, state: 'running' })
    await act(async () => {
      render(<MinutesWorkspace api={api as LocalApi} meetingId="one" native={false} onLocate={vi.fn()}
        hasTranscript modelUnavailable={local} localOnlyActive={local} />)
    })
    if (restricted) expect(screen.getByText(/本场全部转写.*示例模型/)).toBeVisible()
    await act(async () => { fireEvent.click(button('生成纪要')) })
    expect(api).toHaveBeenNthCalledWith(2, '/live/v2/meetings/one/minutes/runs',
      { method: 'POST', body: { mode: 'draft', scope: choice, scope_version: 'bound' } })
    expect(screen.queryByRole('dialog')).toBeNull()
  } finally {
    vi.useRealTimers()
  }
})

it('offers one first generation only when there is a transcript and the recipient is authorized', async () => {
  vi.useFakeTimers()
  try {
    const api = vi.fn().mockResolvedValue({ enabled: true, state: 'local_only', revision: 0, mode: 'draft', items: [] })
    const setup = vi.fn()
    const component = (hasTranscript: boolean, authorized: boolean) =>
      <MinutesWorkspace api={api as LocalApi} meetingId="m" native={false} onLocate={vi.fn()}
        hasTranscript={hasTranscript} modelUnavailable={!authorized} setupLabel="确认本场授权"
        modelRecipient={authorized ? '模拟模型 · https://model.invalid' : undefined} onModelSetup={setup} />
    const view = render(component(false, true))
    await act(async () => {})
    expect(screen.getByText('本场没有可整理的转写。')).toBeVisible()
    expect(screen.queryByRole('button', { name: /生成|授权|查看本机资料/ })).toBeNull()
    view.rerender(component(true, false))
    fireEvent.click(button('确认本场授权'))
    expect(setup).toHaveBeenCalledOnce()
    expect(screen.queryByRole('button', { name: /生成/ })).toBeNull()
    view.rerender(component(true, true))
    fireEvent.click(button('生成纪要'))
    expect(screen.getByRole('dialog', { name: '生成纪要' })).toBeVisible()
    expect(button('开始生成')).toBeDisabled()
    expect(api).toHaveBeenCalledOnce()
  } finally {
    vi.useRealTimers()
  }
})


it('keeps one document in source order, edits in place and archives only on explicit save', async () => {
  vi.useFakeTimers()
  try {
    const api = vi.fn().mockResolvedValueOnce(page).mockResolvedValueOnce({ revision: 4, file_state: 'save_failed' })
      .mockResolvedValue({ ...page, draft: { ...draft, markdown: '本机修改。', revision: 4 }, file_state: 'save_failed' })
    await act(async () => {
      render(<MinutesWorkspace api={api as LocalApi} meetingId="m" meetingTitle="合成演练" meetingTime="12 月 29 日"
        native={false} onLocate={vi.fn()} />)
    })
    expect(screen.getByRole('heading', { name: '合成演练' })).toBeVisible()
    expect(screen.getAllByRole('heading').map(node => node.textContent)).toEqual(['合成演练', '后续工作', '讨论'])
    expect(screen.queryByText('会议重点与工作')).toBeNull()
    expect(screen.queryByText('本场生成预算与用量')).toBeNull()
    expect(screen.queryByText('导出回执与跨会关联')).toBeNull()
    fireEvent.click(button('编辑'))
    const field = screen.getByRole('textbox', { name: '编辑纪要正文' })
    expect(field).toHaveValue(draft.markdown)
    expect(button('保存')).toBeDisabled()
    fireEvent.change(field, { target: { value: '本机修改。' } })
    await act(async () => { fireEvent.click(button('保存')) })
    expect(api.mock.calls[1][1].body).toEqual({ revision: 3, markdown: '本机修改。', archive: true })
    expect(screen.getByText('本机修改。')).toBeVisible()
    expect(screen.getByText(/会议文件.*重试/)).toBeVisible()
  } finally {
    vi.useRealTimers()
  }
})

it.each([
  ['external_edit', '会议目录中的副本有外部修改。这里保留 Vera 里的正文。'],
  ['unavailable', '未找到原文件，Vera 中的正文仍在。'],
])('keeps Vera content visible when the local copy is %s', async (file_state, notice) => {
  vi.useFakeTimers()
  try {
    const api = vi.fn().mockResolvedValue({ ...page, file_state })
    await act(async () => {
      render(<MinutesWorkspace api={api as LocalApi} meetingId="one" native={false} onLocate={vi.fn()} />)
    })
    expect(screen.getByText(notice)).toBeVisible()
    expect(screen.getByText('记录结果。')).toBeVisible()
    expect(button('编辑')).toBeEnabled()
    expect(api).toHaveBeenCalledOnce()
  } finally {
    vi.useRealTimers()
  }
})

it('returns to a single preview after the first private connection and never publishes while saving settings', async () => {
  vi.useFakeTimers()
  try {
    let connected = false
    const posts: unknown[] = []
    const vault = {
      id: 'local-demo', enabled: false, name: '合成库', folder: '会议',
      outputs: [], shared: false, auto: false, quotes: false, epoch: 2, template: 'project',
      read_folders: [], match_folders: [], purposes: [],
    }
    const api = vi.fn(async (path: string, options?: { method?: string; body?: unknown }) => {
      if (path.includes('/minutes?')) return page
      if (path.endsWith('/vaults')) return {
        vaults: [connected ? { ...vault, enabled: true, epoch: 3, outputs: ['minutes'] } : vault],
        templates: [{ id: 'project', label: '项目', sections: ['focus'] }],
      }
      if (path.endsWith('/vaults/local-demo') && options?.method === 'PUT') {
        connected = true
        return { vault: { ...vault, enabled: true, epoch: 3, outputs: ['minutes'] } }
      }
      if (path.endsWith('/exports') && options?.method === 'POST') {
        posts.push(options.body)
        return { receipt: 'r', items: [
          { kind: 'minutes', state: 'preview', content: '合成预览正文', source_revision: 3, path: '会议/演练.md' },
        ] }
      }
      return { documents: connected ? [{ vault_id: vault.id, state: 'not_saved', draft: true }] : [] }
    })
    await act(async () => {
      render(<MinutesWorkspace api={api as LocalApi} meetingId="one" native onLocate={vi.fn()} />)
    })
    await act(async () => { fireEvent.click(button('存入 Obsidian')) })
    expect(button('连接并预览')).toBeDisabled()
    fireEvent.click(screen.getByLabelText(/我确认这是本机私人库/))
    expect(posts).toHaveLength(0)
    await act(async () => { fireEvent.click(button('连接并预览')) })
    expect(connected).toBe(true)
    expect(screen.getByText('合成预览正文')).toBeVisible()
    expect(button('确认存入')).toBeEnabled()
    expect(posts).toEqual([{ mode: 'preview', vault_id: vault.id, kinds: ['minutes'], draft_revision: 3 }])
  } finally {
    vi.useRealTimers()
  }
})

it('restores only this meeting’s unsaved text across navigation and rejects stale or unauthorized writes', async () => {
  vi.useFakeTimers()
  try {
    const edits = new Map()
    const api = vi.fn().mockResolvedValue(page)
    const view = (mid: string) => <MinutesWorkspace api={api as LocalApi} meetingId={mid}
      native={false} edits={edits} onLocate={vi.fn()} />
    const first = render(view('a'))
    await act(async () => {})
    fireEvent.click(button('编辑'))
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '未保存的甲稿' } })
    first.unmount()
    const { rerender } = render(view('b'))
    await act(async () => {})
    expect(screen.queryByDisplayValue('未保存的甲稿')).toBeNull()
    await act(async () => { rerender(view('a')) })
    expect(screen.getByRole('textbox')).toHaveValue('未保存的甲稿')
    expect(button('保存')).toBeEnabled()
    await act(async () => { rerender(view('b')) })
    api.mockResolvedValueOnce({ ...page, draft: { ...draft, revision: 4 } })
    await act(async () => { rerender(view('a')) })
    expect(screen.getByDisplayValue('未保存的甲稿')).toBeVisible()
    expect(button('保存')).toBeDisabled()
    expect(button('复制当前修改')).toBeEnabled()
    fireEvent.click(button('取消'))
    expect(edits.size).toBe(0)
    fireEvent.click(button('编辑'))
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '仅在授权期间保留' } })
    await act(async () => { rerender(view('b')) })
    api.mockRejectedValueOnce(new ApiError('无权限', 403))
    await act(async () => { rerender(view('a')) })
    expect(edits.size).toBe(0)
    expect(screen.queryByDisplayValue('仅在授权期间保留')).toBeNull()
    expect(api.mock.calls.every(([, opts]) => !opts.method)).toBe(true)
  } finally {
    vi.useRealTimers()
  }
})

it('retains in-progress text during a temporary read-only snapshot and never shows it in another meeting', async () => {
  vi.useFakeTimers()
  try {
    const api = vi.fn().mockResolvedValue(page)
    const editing = vi.fn()
    const view = (mid: string, forceReadOnly = false) => <MinutesWorkspace api={api as LocalApi}
      meetingId={mid} forceReadOnly={forceReadOnly} native={false} onEditingChange={editing} onLocate={vi.fn()} />
    const { rerender } = render(view('one'))
    await act(async () => {})
    fireEvent.click(button('编辑'))
    expect(editing).toHaveBeenLastCalledWith(true)
    const editor = screen.getByRole('textbox')
    fireEvent.change(editor, { target: { value: '尚未保存的修改。' } })
    await act(async () => { rerender(view('one', true)) })
    expect(editor).toHaveValue('尚未保存的修改。')
    expect(editor).toHaveAttribute('readonly')
    expect(button('保存')).toBeDisabled()
    expect(editing).toHaveBeenLastCalledWith(true)
    await act(async () => { rerender(view('one')) })
    expect(editor).not.toHaveAttribute('readonly')
    expect(button('保存')).toBeEnabled()
    await act(async () => { rerender(view('two')) })
    expect(editing).toHaveBeenLastCalledWith(false)
    expect(screen.queryByDisplayValue('尚未保存的修改。')).toBeNull()
    expect(api.mock.calls.every(([, opts]) => !opts.method)).toBe(true)
  } finally {
    vi.useRealTimers()
  }
})

it('refreshes a same-run document on revision changes without losing unsaved work or polling a stable version', async () => {
  vi.useFakeTimers()
  try {
    const api = vi.fn().mockResolvedValueOnce(page)
      .mockResolvedValueOnce({ ...page, draft: { ...draft, revision: 4, markdown: '其他窗口保存的版本' } })
      .mockResolvedValueOnce({ ...page, draft: { ...draft, revision: 5, markdown: '最新的正文' } })
    const component = (version: string) => <MinutesWorkspace api={api as LocalApi}
      meetingId="m" native={false} generation={1} documentVersion={version} onLocate={vi.fn()} />
    const { rerender } = render(component('v3'))
    await act(async () => {})
    await act(async () => { rerender(component('v4')) })
    expect(screen.getByText('其他窗口保存的版本')).toBeVisible()
    fireEvent.click(button('编辑'))
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '本地尚未保存' } })
    await act(async () => { rerender(component('v5')) })
    expect(screen.getByRole('textbox')).toHaveValue('本地尚未保存')
    expect(button('保存')).toBeDisabled()
    fireEvent.click(button('取消'))
    expect(screen.getByText('最新的正文')).toBeVisible()
    await act(async () => { rerender(component('v5')); await vi.advanceTimersByTimeAsync(10000) })
    expect(api).toHaveBeenCalledTimes(3)
  } finally {
    vi.useRealTimers()
  }
})

it('shows a quote only for an exact unambiguous checked line, and retires it on a stale basis', async () => {
  vi.useFakeTimers()
  try {
    const locate = vi.fn()
    const source = { segment_id: 's1', start_ms: 12000, quote: '合成对应原话', revision: 3 }
    const item = { id: 'x', kind: 'action', text: '记录结果。', source_refs: [source] }
    const checked = { ...page, complete: true, revision: 4, run: 'r', items: [item] }
    const api = vi.fn().mockResolvedValueOnce(checked)
      .mockResolvedValueOnce({ ...checked, basis_stale: true })
      .mockResolvedValueOnce({ ...checked, items: [item, { ...item, id: 'y' }] })
      .mockResolvedValueOnce({ ...checked, items: [{ ...item, text: '记录结果' }] })
      .mockResolvedValueOnce({ ...checked, items: [{ ...item, source_refs: [{ ...source, revision: undefined }] }] })
    const view = (generation: number) => <MinutesWorkspace api={api as LocalApi} meetingId="one"
      native={false} onLocate={locate} generation={generation} />
    const { rerender } = render(view(1))
    await act(async () => {})
    expect(screen.queryByText('合成对应原话')).toBeNull()
    fireEvent.click(button('查看原话 · 00:12'))
    expect(screen.getByText('合成对应原话')).toBeVisible()
    fireEvent.click(button('定位原话'))
    expect(locate).toHaveBeenCalledWith('s1', 3)
    for (const generation of [2, 3, 4, 5]) {
      await act(async () => { rerender(view(generation)) })
      expect(screen.queryByText('合成对应原话')).toBeNull()
      expect(screen.queryByRole('button', { name: /查看原话 ·/ })).toBeNull()
      expect(screen.getByText('记录结果。')).toBeVisible()
    }
  } finally {
    vi.useRealTimers()
  }
})

it('can decline a suggested replacement without rewriting or archiving the manual draft', async () => {
  vi.useFakeTimers()
  try {
    const api = vi.fn().mockResolvedValueOnce({ ...page, draft: { ...draft, suggestion: '候选新稿' } })
      .mockResolvedValueOnce({ revision: 4 }).mockResolvedValue({ ...page, draft: { ...draft, revision: 4 } })
    await act(async () => {
      render(<MinutesWorkspace api={api as LocalApi} meetingId="one" native={false} onLocate={vi.fn()} />)
    })
    fireEvent.click(button('查看新稿'))
    expect(screen.getByText('候选新稿')).toBeVisible()
    await act(async () => { fireEvent.click(button('保留我的修改')) })
    expect(api.mock.calls[1][1].body).toEqual({ revision: 3, dismiss_suggestion: true })
    expect(screen.queryByText('候选新稿')).toBeNull()
    expect(screen.getByText('记录结果。')).toBeVisible()
    expect(screen.queryByRole('button', { name: '查看新稿' })).toBeNull()
  } finally {
    vi.useRealTimers()
  }
})

it('regenerates from the full meeting from the existing menu without another dialog', async () => {
  vi.useFakeTimers()
  try {
    const snapshot = { ...page, draft_scope: { restricted: true, recipient: '示例模型', version: 'bound' } }
    const api = vi.fn().mockResolvedValueOnce(snapshot).mockResolvedValueOnce({ state: 'pending' })
      .mockResolvedValue({ ...snapshot, state: 'running' })
    await act(async () => {
      render(<MinutesWorkspace api={api as LocalApi} meetingId="one" native={false} onLocate={vi.fn()} hasTranscript />)
    })
    fireEvent.click(button('更多'))
    expect(api).toHaveBeenCalledOnce()
    await act(async () => { fireEvent.click(screen.getByText('重新生成')) })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(api).toHaveBeenNthCalledWith(2, '/live/v2/meetings/one/minutes/runs',
      { method: 'POST', body: { mode: 'draft', scope: 'all', scope_version: 'bound' } })
  } finally {
    vi.useRealTimers()
  }
})

it('requires an active recipient and never carries consent across recipient changes', async () => {
  vi.useFakeTimers()
  try {
    const setup = vi.fn()
    const api = vi.fn().mockResolvedValue(page)
    const view = (modelRecipient?: string) => <MinutesWorkspace api={api as LocalApi} meetingId="one"
      native={false} onLocate={vi.fn()} onModelSetup={setup} modelRecipient={modelRecipient} />
    const { rerender } = render(view('模型甲 https://a.example.invalid'))
    await act(async () => {})
    fireEvent.click(button('更多'))
    fireEvent.click(screen.getByText('核对原话…'))
    expect(screen.getByText(/模型甲 https:/)).toBeVisible()
    fireEvent.click(screen.getByLabelText('同意本次提交上述文字并使用模型额度'))
    expect(button('开始核对')).toBeEnabled()
    rerender(view('模型乙 https://b.example.invalid'))
    expect(button('开始核对')).toBeDisabled()
    rerender(view())
    expect(screen.queryByRole('button', { name: '开始核对' })).toBeNull()
    fireEvent.click(button('查看模型与授权'))
    expect(setup).toHaveBeenCalledOnce()
    expect(button('编辑')).toBeEnabled()
    expect(api).toHaveBeenCalledOnce()
  } finally {
    vi.useRealTimers()
  }
})

it('requires an explicit private destination when several eligible vaults have the same name', async () => {
  vi.useFakeTimers()
  try {
    const vault = { name: '合成库', enabled: true, outputs: ['minutes'], folder: '旧目录', folders: { minutes: '选定目录' } }
    const api = vi.fn(async (path: string, options?: { body?: object }) => {
      if (path.endsWith('/vaults')) return { vaults: [
        { ...vault, id: 'shared', shared: true }, { ...vault, id: 'sync', sync_location: true },
        { ...vault, id: 'one' }, { ...vault, id: 'two' },
      ] }
      if (path.endsWith('/exports')) return options?.body
        ? { receipt: 'p', items: [{ kind: 'minutes', state: 'preview', content: '本次内容', path: '选定目录/纪要.md', source_revision: 3 }] }
        : { documents: ['one', 'two'].map(vault_id => ({ vault_id, state: 'not_saved' })) }
      return page
    })
    await act(async () => {
      render(<MinutesWorkspace api={api as LocalApi} meetingId="one" native onLocate={vi.fn()} />)
    })
    await act(async () => { fireEvent.click(button('存入 Obsidian')) })
    expect(button('继续')).toBeDisabled()
    expect(screen.getAllByRole('option').map(o => o.textContent)).toEqual([
      '请选择…', '合成库 / 选定目录 · one', '合成库 / 选定目录 · two',
    ])
    expect(api.mock.calls.some(([, opts]) => opts?.body)).toBe(false)
    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'two' } })
    await act(async () => { fireEvent.click(button('继续')) })
    expect(api.mock.calls.at(-1)?.[1]?.body).toEqual({
      mode: 'preview', vault_id: 'two', draft_revision: 3, kinds: ['minutes'],
    })
    expect(screen.getByText('本次内容')).toBeVisible()
    fireEvent.click(button('取消'))
    expect(api.mock.calls.filter(([, opts]) => opts?.body)).toHaveLength(1)
  } finally {
    vi.useRealTimers()
  }
})
