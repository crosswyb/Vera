import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { VaultTemplateDesigner } from '../components/settings/VaultTemplateDesigner'
import { VaultModelConsent } from '../components/meeting/VaultModelConsent'
import { MinutesWorkspace, PersonalNotes } from '../components/meeting/MinutesWorkspace'
import { LocalVaultLookup } from '../components/meeting/LocalVaultLookup'
import { VaultMeetingTools } from '../components/meeting/VaultMeetingTools'
import { VaultSettings } from '../components/settings/VaultSettings'
import { SettingsView } from '../components/settings/SettingsView'
import { VaultKnowledge } from '../components/meeting/VaultKnowledge'
import { ApiError } from '../lib/api'
import type { Vault, VaultApi } from '../lib/vaultTypes'

afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

const v: Vault = {
  id: 'v-fake',
  name: '合成库',
  epoch: 3,
  enabled: true,
  auto: false,
  outputs: ['minutes', 'personal', 'note'],
  template: 'project',
  folder: '会议',
  quotes: false,
  shared: false,
  read_folders: ['试点'],
  match_folders: [],
  purposes: ['ask'],
}
const index = {
  vaults: [v],
  templates: [{ id: 'project', label: '项目例会', sections: ['focus', 'actions'] }],
}
const refs = [
  { segment_id: 'a', revision: 4, relation: 'reported', quote: '听说他来交。' },
  { segment_id: 'b', revision: 2, relation: 'direct', quote: '你牵头准备邮件。', start_ms: 6_000 },
]
const fact = {
  id: 'f-1',
  kind: 'action',
  text: '准备邮件',
  status: 'stated',
  source_refs: refs,
  fields: {},
  roles: {},
}
const page = {
  enabled: true,
  complete: true,
  revision: 7,
  run: 'r-1',
  state: 'ready',
  total: 1,
  items: [fact],
  coverage: { expected: 4, extract: 4, review: 4, segments: 4 },
  next_cursor: null,
}

function workspace(fn: ReturnType<typeof vi.fn>) {
  return render(
    <MinutesWorkspace meetingId="synthetic" api={fn as VaultApi} native={false} onLocate={() => {}} />,
  )
}

function button(name: string | RegExp) {
  return screen.getByRole('button', { name })
}

describe('本机纪要和笔记库：显式操作边界与 WP-4 整合契约', () => {
  it('first page expands past two highlights, fetches next cursor, and guards basis_digest changes', async () => {
    const paging = {
      ...page,
      basis_digest: 'dig-a',
      total: 4,
      items: [fact, { ...fact, id: 'b', text: '第二条' }, { ...fact, id: 'c', text: '第三条' }],
      next_cursor: 'e:3',
    }
    let flipDigest = false
    const api = vi.fn(async (path: string) =>
      path.includes('cursor=')
        ? {
            ...page,
            basis_digest: flipDigest ? 'dig-b' : 'dig-a',
            total: 4,
            items: [{ ...fact, id: 'd', text: '第四条' }],
            next_cursor: flipDigest ? null : 'e:4',
          }
        : paging,
    )
    workspace(api)
    await screen.findByText('准备邮件')
    expect(screen.queryByText('第三条')).toBeNull()
    fireEvent.click(button('展开其余 1 项重点'))
    expect(screen.getByText('第三条')).toBeTruthy()
    fireEvent.click(button('加载更多全场重点'))
    expect(await screen.findByText('第四条')).toBeTruthy()
    expect(api.mock.calls.at(-1)?.[0]).toContain('cursor=e%3A3')

    flipDigest = true
    const callsBeforeFlip = api.mock.calls.length
    fireEvent.click(button('加载更多全场重点'))
    expect(await screen.findByText(/未拼接不同版本/)).toBeVisible()
    // Must have triggered a full-page reload (non-cursor) while keeping the mismatch notice stably visible
    await waitFor(() =>
      expect(
        api.mock.calls.slice(callsBeforeFlip).some(([p]) => typeof p === 'string' && !p.includes('cursor=')),
      ).toBe(true),
    )
    expect(screen.getByText(/未拼接不同版本/)).toBeVisible()
    // Switching section clears the preserved notice
    fireEvent.click(button('全部工作'))
    await waitFor(() => expect(screen.queryByText(/未拼接不同版本/)).toBeNull())
  })

  it('outcome unknown never resends on render; explicit cost acknowledgement sends once', async () => {
    const api = vi.fn(async () => ({ ...page, complete: false, state: 'outcome_unknown', items: [] }))
    workspace(api)
    await screen.findByText(/上次请求是否已计费/)
    expect(api.mock.calls.length).toBe(1)
    fireEvent.click(button('确认可能重复计费，重新生成'))
    await waitFor(() =>
      expect(api).toHaveBeenCalledWith('/live/v2/meetings/synthetic/minutes/runs', {
        method: 'POST',
        body: { confirm_resend: true },
      }),
    )
  })

  it('speaker confirmation carries only the selected direct quote and does not assert a task role', async () => {
    const api = vi.fn(async (path: string) =>
      path.endsWith('events') ? { event_id: 'synthetic-edit' } : page,
    )
    workspace(api)
    fireEvent.click(await screen.findByRole('button', { name: '会后确认或更正' }))
    fireEvent.change(screen.getByLabelText('仅修改此项'), { target: { value: 'speaker' } })
    fireEvent.change(screen.getByLabelText('确认内容'), { target: { value: '本人' } })
    expect(button('确认本项')).toBeDisabled()
    const list = screen.getByLabelText('依据的原话')
    expect(within(list).queryByText('听说他来交。')).toBeNull()
    fireEvent.change(list, { target: { value: '1' } })
    fireEvent.click(button('确认本项'))
    await waitFor(() =>
      expect(api).toHaveBeenCalledWith(
        '/live/v2/meetings/synthetic/minutes/events',
        expect.objectContaining({
          body: expect.objectContaining({
            field: 'speaker',
            value: '本人',
            source_index: 1,
            fact_id: 'f-1',
            expected_revision: 7,
          }),
        }),
      ),
    )
    expect(screen.queryByText('认领：本人')).toBeNull()
  })

  it('preserves private handwritten text and an optional explicit time; conflict does not replace draft', async () => {
    const api = vi.fn(async (path: string) => {
      if (path.endsWith('personal-notes')) return { notes: [] }
      throw new ApiError('修订冲突', 409)
    })
    render(<PersonalNotes api={api as VaultApi} base="/live/v2/meetings/synthetic" />)
    fireEvent.change(screen.getByLabelText('新手记'), { target: { value: '我个人的手记' } })
    fireEvent.change(screen.getByLabelText('时间点（可选）'), { target: { value: '00:01:12' } })
    fireEvent.click(button('保存手记'))
    await screen.findByText(/草稿已保留/)
    expect(screen.getByDisplayValue('我个人的手记')).toBeTruthy()
    expect(api).toHaveBeenCalledWith(
      expect.stringContaining('/personal-notes/'),
      expect.objectContaining({
        body: { text: '我个人的手记', offset_ms: 72000, expected_revision: 0 },
      }),
    )
    expect(api.mock.calls.every(([p]) => !p.includes('vaults') && !p.includes('exports'))).toBe(true)
  })

  it('shows Chinese feedback and keeps the draft intact when saving exceeds payload limit (413)', async () => {
    const api = vi.fn(async (path: string) => {
      if (path.endsWith('personal-notes')) return { notes: [] }
      throw new ApiError('请求内容超过本机允许上限，请精简后重试。', 413)
    })
    render(<PersonalNotes api={api as VaultApi} base="/live/v2/meetings/synthetic" />)
    fireEvent.change(screen.getByLabelText('新手记'), { target: { value: '超长合成草稿内容' } })
    fireEvent.click(button('保存手记'))
    await screen.findByText(/超过本机允许上限/)
    expect(screen.getByDisplayValue('超长合成草稿内容')).toBeTruthy()
  })

  it('does not search notes until explicitly requested, preserves lineage & pages, clears on scope change', async () => {
    const api = vi.fn(async (path: string, opts?: { body?: { cursor?: number } }) =>
      path === '/live/v2/vaults'
        ? index
        : {
            source: '本机全文索引',
            results: [
              {
                text: opts?.body?.cursor ? '第二页' : '手写的阶段界限',
                path: '合成.md',
                line: 2,
                source: '笔记记录',
              },
            ],
            next_cursor: opts?.body?.cursor ? null : 25,
            total: 26,
            ignored: 0,
          },
    )
    render(<LocalVaultLookup api={api as VaultApi} purpose="ask" />)
    expect(api).not.toHaveBeenCalled()
    fireEvent.click(button('查我的笔记 · 问答'))
    const q = await screen.findByLabelText('笔记关键词')
    fireEvent.change(q, { target: { value: '界限' } })
    expect(api).toHaveBeenCalledTimes(1)
    fireEvent.click(button('仅本次检索'))
    await screen.findByText('手写的阶段界限')
    expect(api).toHaveBeenCalledWith('/live/v2/vaults/v-fake/search', {
      method: 'POST',
      body: { query: '界限', purpose: 'ask', explicit: true },
    })
    fireEvent.click(button('继续查看匹配'))
    await screen.findByText('第二页')
    act(() => {
      window.dispatchEvent(new Event('vera-vaults-changed'))
    })
    expect(screen.queryByText('手写的阶段界限')).toBeNull()
  })

  it('a write grant alone cannot search; nothing is sent to model or external APIs', async () => {
    const api = vi.fn(async () => ({ vaults: [{ ...v, read_folders: [], purposes: [] }], templates: [] }))
    render(<LocalVaultLookup api={api as VaultApi} purpose="verify" />)
    fireEvent.click(button('查我的笔记 · 查证线索'))
    await screen.findByText(/没有为这项用途授权/)
    expect(screen.queryByRole('button', { name: '仅本次检索' })).toBeNull()
    expect(api).toHaveBeenCalledTimes(1)
  })

  it('publishes only after receipt-bound preview, excludes private notes by default and surfaces partial failure', async () => {
    const api = vi.fn(async (path: string, o?: { body?: { mode?: string } }) =>
      path === '/live/v2/vaults'
        ? index
        : o?.body?.mode === 'preview'
          ? { items: [{ kind: 'minutes', state: 'preview', content: '# 合成预览', path: '试点.md' }], receipt: 'frozen' }
          : { complete: false, items: [{ kind: 'minutes', state: 'failed', message: '空间不足' }] },
    )
    render(<VaultMeetingTools api={api as VaultApi} meetingId="s" />)
    await screen.findByLabelText('目标笔记库')
    expect(screen.getByLabelText('我写的手记')).not.toBeChecked()
    expect(screen.queryByRole('button', { name: '写入本机库' })).toBeNull()
    fireEvent.click(button('预览内容与目标'))
    await screen.findByText('# 合成预览')
    fireEvent.click(button('写入本机库'))
    await screen.findByText(/部分文件未写入/)
    expect(api).toHaveBeenCalledWith('/live/v2/meetings/s/exports', {
      method: 'POST',
      body: { vault_id: 'v-fake', mode: 'publish', kinds: ['minutes', 'personal'], receipt: 'frozen' },
    })
  })

  it('manually accepting a knowledge item uses its revision, without any implicit writes on expand', async () => {
    const api = vi.fn(async () => ({
      revision: 9,
      items: [
        {
          id: 'k',
          type: 'method',
          title: '先校准',
          body: '校准后复测',
          scope: '仅试点',
          reason: '设备更换',
          state: 'proposed',
          eligible: true,
          evidence_count: 2,
        },
      ],
    }))
    render(<VaultKnowledge v={{ ...v, outputs: ['knowledge'] }} mid="s" api={api as VaultApi} />)
    fireEvent.click(screen.getByText('从会议留下可复用的知识'))
    expect(api).not.toHaveBeenCalled()
    fireEvent.click(button('读取本场知识候选'))
    await screen.findByText('先校准')
    expect(api).toHaveBeenCalledTimes(1)
    fireEvent.click(button('接受并另建知识页'))
    await waitFor(() =>
      expect(api).toHaveBeenCalledWith('/live/v2/meetings/s/vaults/v-fake/knowledge/k', {
        method: 'POST',
        body: { action: 'accept', expected_revision: 9 },
      }),
    )
  })

  it('requires separate audio opt-in, shows track receipt and never offers playback or Markdown for audio', async () => {
    const api = vi.fn(async (path: string) =>
      path === '/live/v2/vaults'
        ? { ...index, vaults: [{ ...v, outputs: ['audio'] }] }
        : {
            items: [
              {
                id: 't1',
                kind: 'audio',
                state: 'preview',
                track: '麦克风音轨',
                path: '轨道.m4a',
                duration_ms: 1250,
                sha256: 'synthetic-hash',
                bytes: 2048,
                content: 'synthetic track receipt',
              },
            ],
            receipt: 'r',
          },
    )
    render(<VaultMeetingTools api={api as VaultApi} meetingId="synthetic" />)
    const choice = await screen.findByRole('checkbox', { name: '录音' })
    expect(choice).not.toBeChecked()
    expect(button('预览内容与目标')).toBeDisabled()
    fireEvent.click(choice)
    fireEvent.click(button('预览内容与目标'))
    expect(await screen.findByText(/麦克风音轨/)).toBeTruthy()
    expect(screen.getByText(/synthetic-hash/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: /打开这份文件/ })).toBeNull()
    expect(screen.queryByText('查看将写入的 Markdown')).toBeNull()
  })

  it('data-only template requires explicit apply and rejects reserved system keys', () => {
    const apply = vi.fn()
    render(<VaultTemplateDesigner onApply={apply} />)
    fireEvent.click(screen.getByText('自定义标题、日期、属性、标签和任务样式'))
    fireEvent.change(screen.getByLabelText('模板名称'), { target: { value: '合成评审' } })
    fireEvent.change(screen.getByLabelText('标签（每行一个）'), { target: { value: '试点/验证' } })
    fireEvent.click(button('增加一项文本属性'))
    fireEvent.change(screen.getByLabelText('属性名 1'), { target: { value: 'veraScope' } })
    fireEvent.change(screen.getByLabelText('属性值 1'), { target: { value: '本地' } })
    fireEvent.click(button('应用到本次设置草稿'))
    expect(apply).not.toHaveBeenCalled()
    fireEvent.change(screen.getByLabelText('属性名 1'), { target: { value: '地区' } })
    fireEvent.click(button('应用到本次设置草稿'))
    expect(apply).toHaveBeenCalledWith(
      expect.objectContaining({ name: '合成评审', tags: ['试点/验证'], properties: { 地区: '本地' } }),
    )
  })

  it('VaultSettings enforces explicit ack_local_visibility consent, shared disables auto, and saves quotes & converged outputs', async () => {
    const freshVault: Vault = {
      ...v,
      enabled: false,
      auto: true,
      outputs: [],
      folder: 'Vera',
      quotes: false,
      shared: false,
      read_folders: ['旧读取目录'],
      match_folders: [],
      purposes: ['ask'],
    }
    const api = vi.fn(async (path: string, opts?: { method?: string }) =>
      path === '/live/v2/vaults' && !opts?.method ? { ...index, vaults: [freshVault] } : { vault: freshVault },
    )
    render(<VaultSettings api={api as VaultApi} />)
    await screen.findByText('待启用写入')
    expect(screen.getByText(/检测到旧版库内读取或额外导出类别授权/)).toBeVisible()

    // Save must be disabled before checking ack_local_visibility
    const saveBtn = button('启用并保存')
    expect(saveBtn).toBeDisabled()

    fireEvent.change(screen.getByLabelText('存入文件夹'), { target: { value: 'Vera/Meetings' } })
    const autoToggle = screen.getByLabelText('会后自动同步') as HTMLInputElement
    expect(autoToggle).toBeChecked()

    // Turning on shared must immediately uncheck and disable auto
    fireEvent.click(screen.getByLabelText('此库使用云盘或多设备同步（仅允许手动同步）'))
    expect(autoToggle).not.toBeChecked()
    expect(autoToggle).toBeDisabled()

    // Turn on quotes and note
    fireEvent.click(screen.getByLabelText('附带原话短引文'))
    fireEvent.click(screen.getByLabelText('附带我的手记'))
    expect(saveBtn).toBeDisabled()

    // Check explicit informed consent; editing folder again must reset consent
    const consentBox = screen.getByLabelText(/我已核对存入文件夹与导出范围/)
    fireEvent.click(consentBox)
    expect(saveBtn).toBeEnabled()
    fireEvent.change(screen.getByLabelText('存入文件夹'), { target: { value: 'Vera/Notes' } })
    expect(consentBox).not.toBeChecked()
    expect(saveBtn).toBeDisabled()

    fireEvent.click(consentBox)
    expect(saveBtn).toBeEnabled()
    fireEvent.click(saveBtn)

    await waitFor(() =>
      expect(api).toHaveBeenCalledWith('/live/v2/vaults/v-fake', {
        method: 'PUT',
        body: expect.objectContaining({
          expected_epoch: 3,
          enabled: true,
          paused: false,
          folder: 'Vera/Notes',
          shared: true,
          auto: false,
          quotes: true,
          outputs: ['minutes', 'note'],
          read_folders: [],
          match_folders: [],
          purposes: [],
          ack_local_visibility: true,
        }),
      }),
    )
  })

  it('SettingsView safely falls back to start when obsidian is disabled and expands writing preferences on #settings/output', async () => {
    const api = vi.fn(async (path: string) => {
      if (path === '/live/v2/vaults') return index
      if (path.includes('memory')) return { rules: [], candidates: [], styles: [] }
      if (path.includes('preferences')) return { preferences: [], candidates: [] }
      return {}
    })
    const common = {
      api: api as VaultApi,
      activeTab: 'obsidian' as const,
      isOwner: true,
      nativeAvailable: true,
      nativeState: null,
      effectiveTheme: 'light' as const,
      themePreference: 'light' as const,
      layoutPreference: 'a' as const,
      densityPreference: 'comfortable' as const,
      storageRefreshSeq: 0,
      settings: {
        revision: 1,
        editable: true,
        capabilities: { minutes_v2: true },
        model: {},
        search: {},
        speech: {},
      } as never,
      onTabChange: vi.fn(),
      onSettingsUpdated: vi.fn(),
      onReloadSettings: vi.fn().mockResolvedValue(undefined),
      onThemePreferenceChange: vi.fn(),
      onLayoutPreferenceChange: vi.fn(),
      onDensityPreferenceChange: vi.fn(),
      onOpenTranscriptSource: vi.fn(),
      onOpenSummaryRevision: vi.fn(),
    }

    // Disabled (even when cached settings.capabilities.minutes_v2 is true) -> fail-closed to 'start'
    const { rerender } = render(<SettingsView {...common} minutesV2Enabled={false} />)
    expect(screen.queryByText(/合成库/)).toBeNull()
    expect(screen.getByText('你想怎样使用真实交互？')).toBeVisible()

    // Enabled -> mounts VaultSettings
    rerender(<SettingsView {...common} minutesV2Enabled={true} />)
    expect(await screen.findByText('合成库')).toBeVisible()

    // Legacy #settings/output -> maps to memory tab with writing preferences expanded & accurate subtitle
    rerender(<SettingsView {...common} activeTab="output" minutesV2Enabled={true} />)
    expect(await screen.findByText('写作偏好与习惯')).toBeVisible()
    expect(screen.getByText('管理传统纪要写法与问答项目别名、固定用词偏好')).toBeVisible()
    expect(screen.getByRole('button', { name: /写作偏好与习惯/ })).toHaveAttribute('aria-expanded', 'true')
  })

  it('hydrates /exports on mount, switches to 同步新版到 Obsidian on revision bump, and clears on meeting switch', async () => {
    let currentRev = 7
    const api = vi.fn(async (path: string) => {
      if (path.includes('/minutes?')) return { ...page, revision: currentRev }
      if (path === '/live/v2/vaults') return { vaults: [{ ...v, outputs: ['minutes'] }], templates: [] }
      if (path === '/live/v2/meetings/m-one/exports') {
        return {
          items: [
            {
              id: 'art-rev7',
              vault_id: 'v-fake',
              kind: 'minutes',
              state: 'written',
              rev: 1,
              source_revision: 7,
              path: '会议/合成纪要.md',
            },
          ],
        }
      }
      if (path === '/live/v2/meetings/m-two/exports') return { items: [] }
      return {}
    })

    const { rerender } = render(
      <MinutesWorkspace meetingId="m-one" api={api as VaultApi} native={true} onLocate={() => {}} />,
    )
    expect(await screen.findByRole('button', { name: /已同步 · 在 Obsidian 打开/ })).toBeVisible()

    // Simulate revision bump on m-one -> must show 同步新版到 Obsidian instead of stale 已同步
    currentRev = 8
    rerender(
      <MinutesWorkspace
        key="rev-8"
        meetingId="m-one"
        api={api as VaultApi}
        native={true}
        onLocate={() => {}}
      />,
    )
    expect(await screen.findByRole('button', { name: '同步新版到 Obsidian' })).toBeVisible()

    // Switch meeting -> m-two has no exports -> shows 同步到 Obsidian
    rerender(
      <MinutesWorkspace meetingId="m-two" api={api as VaultApi} native={true} onLocate={() => {}} />,
    )
    expect(await screen.findByRole('button', { name: '同步到 Obsidian' })).toBeVisible()
  })

  it('VaultSettings preserves legacy reordered outputs on pure template edit and syncs task format into VaultTemplateDesigner', async () => {
    const legacyOrderedVault: Vault = {
      ...v,
      enabled: true,
      paused: false,
      auto: false,
      shared: false,
      quotes: false,
      folder: '会议',
      outputs: ['minutes', 'transcript', 'note'],
      read_folders: [],
      match_folders: [],
      purposes: [],
      folders: {},
    }
    const api = vi.fn(async (path: string, opts?: { method?: string }) =>
      path === '/live/v2/vaults' && !opts?.method
        ? {
            vaults: [legacyOrderedVault],
            templates: [
              { id: 'project', label: '项目例会', sections: ['focus', 'actions'] },
              { id: 'review', label: '评审复盘', sections: ['focus', 'decisions'] },
            ],
          }
        : { vault: legacyOrderedVault },
    )
    render(<VaultSettings api={api as VaultApi} />)
    await screen.findByText('已连接')

    // Open advanced drawer, change template + outer task format, then apply inside VaultTemplateDesigner
    fireEvent.click(button('模板与任务格式'))
    fireEvent.change(screen.getByLabelText('纪要导出模板'), { target: { value: 'review' } })
    fireEvent.change(screen.getByLabelText('待办任务格式'), { target: { value: 'plain' } })
    fireEvent.click(screen.getByText('自定义标题、日期、属性、标签和任务样式'))
    fireEvent.click(button('应用到本次设置草稿'))
    expect(screen.getByText(/已更新本页草稿/)).toBeVisible()

    // Pure template/layout edit with reordered legacy outputs must NOT trigger 400 or require visibility ack
    expect(screen.queryByLabelText(/我已核对存入文件夹与导出范围/)).toBeNull()
    const saveBtn = button('保存设置')
    expect(saveBtn).toBeEnabled()
    fireEvent.click(saveBtn)

    await waitFor(() =>
      expect(api).toHaveBeenCalledWith('/live/v2/vaults/v-fake', {
        method: 'PUT',
        body: expect.objectContaining({
          outputs: ['minutes', 'transcript', 'note'],
          template: 'review',
          template_layout: expect.objectContaining({ tasks: 'plain' }),
          ack_local_visibility: false,
        }),
      }),
    )
  })

  it('VaultSettings requires ack_local_visibility when raw backend folder/auto differs from normalized values', async () => {
    const weirdLegacyVault: Vault = {
      ...v,
      enabled: true,
      paused: false,
      shared: true,
      auto: true,
      folder: '',
      outputs: ['minutes'],
      read_folders: [],
      match_folders: [],
      purposes: [],
      folders: {},
    }
    const api = vi.fn(async (path: string, opts?: { method?: string }) =>
      path === '/live/v2/vaults' && !opts?.method ? { ...index, vaults: [weirdLegacyVault] } : { vault: weirdLegacyVault },
    )
    render(<VaultSettings api={api as VaultApi} />)
    await screen.findByText('已连接')
    // folder '' -> 'Vera' and auto true -> false differ from raw backend values -> consent checkbox MUST appear
    const consentBox = screen.getByLabelText(/我已核对存入文件夹与导出范围/)
    expect(button('保存设置')).toBeDisabled()
    fireEvent.click(consentBox)
    expect(button('保存设置')).toBeEnabled()
    fireEvent.click(button('保存设置'))
    await waitFor(() =>
      expect(api).toHaveBeenCalledWith('/live/v2/vaults/v-fake', {
        method: 'PUT',
        body: expect.objectContaining({
          folder: 'Vera',
          shared: true,
          auto: false,
          ack_local_visibility: true,
        }),
      }),
    )
  })

  it('chains preview -> publish when unedited, short-circuits unchanged with receipt, and pauses on hand-edited preview (edited flag or marker)', async () => {
    type Mode = 'clean' | 'unchanged_edited' | 'edited_flag' | 'edited_marker_only'
    let previewMode: Mode = 'clean'
    const api = vi.fn(async (path: string, opts?: { method?: string; body?: { mode?: string } }) => {
      if (path.includes('/minutes?')) return page
      if (path === '/live/v2/vaults') return { vaults: [{ ...v, outputs: ['minutes', 'note'] }], templates: [] }
      if (path.endsWith('/exports') && !opts?.method) return { items: [] }
      if (path.endsWith('/exports') && opts?.body?.mode === 'preview') {
        if (previewMode === 'unchanged_edited') {
          // Real backend contract: mode='preview' ALWAYS returns receipt even when all items are unchanged
          return {
            receipt: 'rcpt-unchanged-always-present',
            items: [
              {
                id: 'art-same',
                kind: 'minutes',
                state: 'unchanged',
                edited: true,
                source_revision: 7,
                path: '会议/试点-r1.md',
              },
              { kind: 'note', state: 'empty' },
            ],
          }
        }
        if (previewMode === 'edited_marker_only') {
          return {
            receipt: 'rcpt-marker',
            items: [
              {
                kind: 'minutes',
                state: 'preview',
                path: '会议/试点-r2.md',
                content: '---\nvera_rev: 2\n---\n\n# 试点 · 会议纪要\n\n> 上版有库内编辑，保留在原页，未自动合入。\n\n正文',
              },
            ],
          }
        }
        return {
          receipt: previewMode === 'edited_flag' ? 'rcpt-edited' : 'rcpt-clean',
          items: [
            {
              kind: 'minutes',
              state: 'preview',
              edited: previewMode === 'edited_flag',
              previous_path: previewMode === 'edited_flag' ? '会议/试点-r1.md' : null,
              path: '会议/试点-r2.md',
              content:
                previewMode === 'edited_flag'
                  ? '---\nvera_rev: 2\n---\n\n> 上版有库内编辑，保留在原页，未自动合入。\n\n正文'
                  : '---\nvera_rev: 1\n---\n\n正文',
            },
          ],
        }
      }
      if (path.endsWith('/exports') && opts?.body?.mode === 'publish') {
        return {
          complete: true,
          items: [
            {
              id: 'art-out',
              kind: 'minutes',
              state: 'written',
              edited: previewMode === 'edited_flag' || previewMode === 'edited_marker_only',
              source_revision: 7,
              path: '会议/试点-r2.md',
            },
          ],
        }
      }
      return {}
    })

    // 1. Clean preview -> immediately publishes without extra confirmation
    const r1 = render(
      <MinutesWorkspace meetingId="m-clean" api={api as VaultApi} native={true} onLocate={() => {}} />,
    )
    fireEvent.click(await screen.findByRole('button', { name: '同步到 Obsidian' }))
    expect(await screen.findByRole('button', { name: /已同步 · 在 Obsidian 打开/ })).toBeVisible()
    expect(api).toHaveBeenCalledWith('/live/v2/meetings/m-clean/exports', {
      method: 'POST',
      body: { vault_id: 'v-fake', mode: 'publish', kinds: ['minutes', 'note'], receipt: 'rcpt-clean' },
    })
    r1.unmount()

    // 2. All items unchanged/empty WITH non-empty receipt AND edited: true -> MUST short-circuit, zero publish, zero false confirm
    api.mockClear()
    previewMode = 'unchanged_edited'
    const r2 = render(
      <MinutesWorkspace meetingId="m-same" api={api as VaultApi} native={true} onLocate={() => {}} />,
    )
    fireEvent.click(await screen.findByRole('button', { name: '同步到 Obsidian' }))
    expect(await screen.findByText(/本版已是最新.*会议\/试点-r1\.md/)).toBeVisible()
    expect(screen.getByRole('button', { name: /已同步 · 在 Obsidian 打开/ })).toBeVisible()
    expect(screen.queryByRole('button', { name: '确认另存新版' })).toBeNull()
    expect(
      api.mock.calls.filter(
        ([p, o]) => p.endsWith('/exports') && (o as { body?: { mode?: string } })?.body?.mode === 'publish',
      ),
    ).toHaveLength(0)
    r2.unmount()

    // 3. Hand-edited preview (explicit edited: true + previous_path) -> shows both original edited path and new target path
    api.mockClear()
    previewMode = 'edited_flag'
    const r3 = render(
      <MinutesWorkspace meetingId="m-edited" api={api as VaultApi} native={true} onLocate={() => {}} />,
    )
    fireEvent.click(await screen.findByRole('button', { name: '同步到 Obsidian' }))
    expect(
      await screen.findByText(
        '检测到笔记库中原文件已有手改内容（会议/试点-r1.md），继续同步将保留原文件并另存为新版本（会议/试点-r2.md）。',
      ),
    ).toBeVisible()
    expect(
      api.mock.calls.filter(
        ([p, o]) => p.endsWith('/exports') && (o as { body?: { mode?: string } })?.body?.mode === 'publish',
      ),
    ).toHaveLength(0)

    fireEvent.click(button('确认另存新版'))
    expect(await screen.findByRole('button', { name: /已同步 · 在 Obsidian 打开/ })).toBeVisible()
    expect(api).toHaveBeenCalledWith('/live/v2/meetings/m-edited/exports', {
      method: 'POST',
      body: { vault_id: 'v-fake', mode: 'publish', kinds: ['minutes', 'note'], receipt: 'rcpt-edited' },
    })
    r3.unmount()

    // 4. Hand-edited preview (marker-only fallback without previous_path) -> fallback copy names only target path clearly
    api.mockClear()
    previewMode = 'edited_marker_only'
    render(
      <MinutesWorkspace meetingId="m-marker" api={api as VaultApi} native={true} onLocate={() => {}} />,
    )
    fireEvent.click(await screen.findByRole('button', { name: '同步到 Obsidian' }))
    expect(
      await screen.findByText(
        '检测到笔记库中已有手改内容，继续同步将保留原文件并另存为新版本（会议/试点-r2.md）。',
      ),
    ).toBeVisible()
    fireEvent.click(button('确认另存新版'))
    expect(await screen.findByRole('button', { name: /已同步 · 在 Obsidian 打开/ })).toBeVisible()
  })

  it('keeps sync button unblocked across concurrent vera-vaults-changed, meeting switch, and in-flight revision bump', async () => {
    let currentRev = 7
    let resolvePreview: ((val: unknown) => void) | null = null
    const api = vi.fn((path: string, opts?: { method?: string; body?: { mode?: string } }) => {
      if (path.includes('/minutes?')) return Promise.resolve({ ...page, revision: currentRev })
      if (path === '/live/v2/vaults') {
        return Promise.resolve({ vaults: [{ ...v, outputs: ['minutes'] }], templates: [] })
      }
      if (path.endsWith('/exports') && !opts?.method) return Promise.resolve({ items: [] })
      if (path.endsWith('/exports') && opts?.body?.mode === 'preview') {
        return new Promise((resolve) => {
          resolvePreview = resolve
        })
      }
      if (path.endsWith('/exports') && opts?.body?.mode === 'publish') {
        return Promise.resolve({
          complete: true,
          items: [
            {
              id: 'art-concurrent',
              kind: 'minutes',
              state: 'written',
              source_revision: currentRev,
              path: '会议/并发验证.md',
            },
          ],
        })
      }
      return Promise.resolve({})
    })

    // Case A: vera-vaults-changed fires while preview is in-flight -> must NOT lock syncBusy forever
    const rA = render(
      <MinutesWorkspace meetingId="m-race" api={api as VaultApi} native={true} onLocate={() => {}} />,
    )
    fireEvent.click(await screen.findByRole('button', { name: '同步到 Obsidian' }))
    await waitFor(() => expect(resolvePreview).not.toBeNull())
    expect(screen.getByRole('button', { name: '同步中…' })).toBeDisabled()

    act(() => {
      window.dispatchEvent(new Event('vera-vaults-changed'))
    })
    await act(async () => {
      await Promise.resolve()
    })
    act(() => {
      resolvePreview?.({
        receipt: 'rcpt-race',
        items: [{ kind: 'minutes', state: 'preview', path: '会议/并发验证.md' }],
      })
      resolvePreview = null
    })
    expect(await screen.findByRole('button', { name: /已同步 · 在 Obsidian 打开/ })).toBeVisible()
    rA.unmount()

    // Case B: page.revision bumps while preview is in-flight -> MUST abort chained publish and release syncBusy
    api.mockClear()
    currentRev = 7
    const rB = render(
      <MinutesWorkspace meetingId="m-rev-bump" api={api as VaultApi} native={true} onLocate={() => {}} />,
    )
    fireEvent.click(await screen.findByRole('button', { name: '同步到 Obsidian' }))
    await waitFor(() => expect(resolvePreview).not.toBeNull())

    // Simulate page revision advancing to 8 via switching section while preview is still pending
    currentRev = 8
    fireEvent.click(button('全部工作'))
    await screen.findByText(/本版完整 · 第 8 版/)

    act(() => {
      resolvePreview?.({
        receipt: 'rcpt-stale-rev7',
        items: [{ kind: 'minutes', state: 'preview', path: '会议/旧版.md' }],
      })
      resolvePreview = null
    })
    await waitFor(() => expect(screen.getByRole('button', { name: '同步到 Obsidian' })).toBeEnabled())
    expect(
      api.mock.calls.filter(
        ([p, o]) => p.endsWith('/exports') && (o as { body?: { mode?: string } })?.body?.mode === 'publish',
      ),
    ).toHaveLength(0)

    // Case C: switching meetingId while preview is in-flight immediately resets syncBusy
    fireEvent.click(button('同步到 Obsidian'))
    await waitFor(() => expect(resolvePreview).not.toBeNull())
    rB.rerender(
      <MinutesWorkspace meetingId="m-other" api={api as VaultApi} native={true} onLocate={() => {}} />,
    )
    expect(await screen.findByRole('button', { name: '同步到 Obsidian' })).toBeEnabled()
  })

  it('renders Review #11 basis_stale warning capsule on compact focus cards and PersonalBrief, and Review #12 field_revisions + undo', async () => {
    let undone = false
    const revisedFact = {
      ...fact,
      basis_stale: true,
      display_text: '紧凑摘要短标题',
      text: '修订后的完整工作表述',
      status: 'accepted',
      fields: { due: '下周三' },
      field_sources: { due: [refs[1]] },
      revisions: [{ id: 'ev-due', field: 'due' }],
      field_revisions: {
        due: {
          event_id: 'ev-due',
          field: 'due',
          original_value: '本周五',
          revised_value: '下周三',
          source_label: '会后修订',
          original_source_refs: [refs[1]],
        },
        status: {
          event_id: 'ev-st',
          field: 'status',
          original_value: 'assigned',
          revised_value: 'accepted',
          source_label: '会后修订',
          original_source_refs: [],
        },
      },
    }
    const restoredFact = {
      ...fact,
      basis_stale: false,
      status: 'assigned',
      fields: { due: '本周五' },
      field_sources: { due: [refs[1]] },
      revisions: [],
      field_revisions: {},
    }

    const api = vi.fn(async (path: string) => {
      if (path.endsWith('/events')) {
        undone = true
        return { event_id: 'undo-1' }
      }
      if (path.endsWith('/personal-brief')) {
        return {
          complete: false,
          sections: {
            focus: [{ id: 'pb-1', kind: 'action', text: '简报待重核事项', basis_stale: true }],
            personal: [],
          },
        }
      }
      return {
        ...page,
        revision: undone ? 8 : 7,
        items: [undone ? restoredFact : revisedFact],
      }
    })

    workspace(api)
    // Compact focus view must NOT hide basis_stale behind display_text early return
    expect(await screen.findByText('修订后的完整工作表述')).toBeVisible()
    expect(screen.getByText('原话依据已变更 · 待重核')).toBeVisible()
    expect(screen.getByText(/原状态：已指派 · 来源：会后修订/)).toBeVisible()
    expect(screen.getByText(/原值：本周五 · 来源：会后修订/)).toBeVisible()

    // Field sources disclosure shows side-by-side current value, post-meeting revision source, and original extracted value
    fireEvent.click(screen.getByText('逐字段核对依据'))
    expect(screen.getByText(/现行值：下周三 · 来源：会后修订 · 原话提取值：本周五/)).toBeVisible()
    expect(screen.getByText(/原话记录：你牵头准备邮件。/)).toBeVisible()

    // PersonalBrief inside「深度核对」also renders basis_stale capsule on focus items
    fireEvent.click(button(/深度核对/))
    fireEvent.click(button('个人会议笔记'))
    expect(await screen.findByText('简报待重核事项')).toBeVisible()
    expect(screen.getAllByText('原话依据已变更 · 待重核')).toHaveLength(2)

    // Undo removes field_revisions cleanly
    fireEvent.click(button('撤回本次确认'))
    await waitFor(() => expect(screen.queryByText(/来源：会后修订/)).toBeNull())
  })

  it.each([
    { name: 'consecutive_running_never_stalls' as const },
    { name: 'slow_response_4500ms_never_self_aborts' as const },
    { name: 'basis_stale_with_pending_and_running' as const },
    { name: 'transient_503_stops_polling_until_manual_refresh' as const },
    { name: 'switch_or_readonly_or_unmount_cancels_timer' as const },
  ])('Review #14 response-chained 3,000 ms polling matrix: $name', async ({ name }) => {
    vi.useFakeTimers()

    if (name === 'consecutive_running_never_stalls') {
      const sequence = ['running', 'running', 'running', 'complete']
      let calls = 0
      const api = vi.fn(async () => {
        const st = sequence[Math.min(calls, sequence.length - 1)]
        calls += 1
        return { ...page, complete: st === 'complete', state: st, revision: calls }
      })
      workspace(api)
      await act(async () => {
        await Promise.resolve()
      })
      expect(calls).toBe(1)
      for (let expected = 2; expected <= 4; expected++) {
        await act(async () => {
          await vi.advanceTimersByTimeAsync(3000)
        })
        expect(calls).toBe(expected)
      }
      // Terminal complete -> zero further requests
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15000)
      })
      expect(calls).toBe(4)
      return
    }

    if (name === 'slow_response_4500ms_never_self_aborts') {
      let calls = 0
      let abortedCount = 0
      const api = vi.fn((_path: string, opts?: { signal?: AbortSignal }) => {
        calls += 1
        const n = calls
        let settled = false
        return new Promise((resolve, reject) => {
          opts?.signal?.addEventListener('abort', () => {
            if (!settled) {
              abortedCount += 1
              reject(new DOMException('Aborted', 'AbortError'))
            }
          })
          setTimeout(
            () => {
              settled = true
              resolve({ ...page, complete: n >= 2, state: n === 1 ? 'running' : 'complete' })
            },
            n === 1 ? 4500 : 100,
          )
        })
      })
      workspace(api)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3500)
      })
      // Still waiting on slow 4,500 ms first response; must NOT have aborted or fired request #2
      expect(calls).toBe(1)
      expect(abortedCount).toBe(0)

      await act(async () => {
        await vi.advanceTimersByTimeAsync(1100)
      })
      // Request #1 resolved at 4,500 ms -> chained 3,000 ms timer starts now
      expect(calls).toBe(1)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3200)
      })
      expect(calls).toBe(2)
      expect(abortedCount).toBe(0)
      return
    }

    if (name === 'basis_stale_with_pending_and_running') {
      const statesSeq = ['pending', 'running', 'complete']
      let calls = 0
      const api = vi.fn(async () => {
        const st = statesSeq[Math.min(calls, statesSeq.length - 1)]
        calls += 1
        return { ...page, basis_stale: st !== 'complete', state: st, revision: 7 + calls }
      })
      workspace(api)
      await act(async () => {
        await Promise.resolve()
      })
      expect(calls).toBe(1)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000)
      })
      expect(calls).toBe(2)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000)
      })
      expect(calls).toBe(3)
      expect(screen.getByText(/本版完整 · 第 10 版/)).toBeVisible()
      return
    }

    if (name === 'transient_503_stops_polling_until_manual_refresh') {
      let calls = 0
      const api = vi.fn(async () => {
        calls += 1
        if (calls === 2) throw new ApiError('服务暂忙', 503)
        return { ...page, state: calls === 1 ? 'running' : 'complete', complete: calls >= 3 }
      })
      workspace(api)
      await act(async () => {
        await Promise.resolve()
      })
      expect(calls).toBe(1)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000)
      })
      expect(calls).toBe(2)
      expect(screen.getByText('服务暂忙')).toBeVisible()
      // Must NOT auto-poll after 503
      await act(async () => {
        await vi.advanceTimersByTimeAsync(9000)
      })
      expect(calls).toBe(2)
      // Manual recovery via 刷新纪要
      fireEvent.click(button('刷新纪要'))
      await act(async () => {
        await Promise.resolve()
      })
      expect(calls).toBe(3)
      return
    }

    // switch_or_readonly_or_unmount_cancels_timer
    let calls = 0
    const api = vi.fn(async () => {
      calls += 1
      return { ...page, state: 'running', complete: false }
    })
    const { rerender, unmount } = render(
      <MinutesWorkspace meetingId="m-a" api={api as VaultApi} native={false} onLocate={() => {}} />,
    )
    await act(async () => {
      await Promise.resolve()
    })
    expect(calls).toBe(1)

    // Toggle forceReadOnly -> fetches once read-only, then cancels future polling
    rerender(
      <MinutesWorkspace
        meetingId="m-a"
        forceReadOnly={true}
        api={api as VaultApi}
        native={false}
        onLocate={() => {}}
      />,
    )
    await act(async () => {
      await Promise.resolve()
    })
    expect(calls).toBe(2)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(9000)
    })
    expect(calls).toBe(2)

    // Re-enable then unmount -> pending timer cleared on unmount
    rerender(
      <MinutesWorkspace
        meetingId="m-b"
        forceReadOnly={false}
        api={api as VaultApi}
        native={false}
        onLocate={() => {}}
      />,
    )
    await act(async () => {
      await Promise.resolve()
    })
    expect(calls).toBe(3)
    unmount()
    await act(async () => {
      await vi.advanceTimersByTimeAsync(9000)
    })
    expect(calls).toBe(3)
  })

  it('selects or preserves only the discriminated field, carries no invented candidate value', async () => {
    const api = vi.fn(async (path: string) =>
      path.endsWith('events')
        ? { event_id: 'evt' }
        : {
            ...page,
            items: [
              {
                ...fact,
                variants: {
                  quantity: [
                    { value: '两例', source_refs: [refs[1]] },
                    { value: '三例', source_refs: [refs[0]] },
                  ],
                },
              },
            ],
          },
    )
    workspace(api)
    await screen.findByText('数量有不同表述')
    fireEvent.click(screen.getByText('数量有不同表述'))
    expect(api).toHaveBeenCalledTimes(1)
    fireEvent.click(button('采用「三例」'))
    await waitFor(() =>
      expect(api).toHaveBeenCalledWith('/live/v2/meetings/synthetic/minutes/events', {
        method: 'POST',
        body: {
          action: 'choose_variant',
          key: expect.any(String),
          fact_id: 'f-1',
          expected_revision: 7,
          field: 'quantity',
          variant_index: 1,
        },
      }),
    )
    await screen.findByText('数量有不同表述')
    fireEvent.click(screen.getByText('数量有不同表述'))
    fireEvent.click(button('保留数量并列'))
    await waitFor(() =>
      expect(api).toHaveBeenCalledWith('/live/v2/meetings/synthetic/minutes/events', {
        method: 'POST',
        body: {
          action: 'keep_variants',
          key: expect.any(String),
          fact_id: 'f-1',
          expected_revision: 7,
          field: 'quantity',
        },
      }),
    )
  })

  it('deletes the private note only after explicit, version-bound confirmation', async () => {
    let removed = false
    const api = vi.fn(async (_path: string, opts?: { method?: string }) => {
      if (opts?.method === 'DELETE') removed = true
      return { notes: removed ? [] : [{ id: 'n', revision: 3, text: '私有手记' }] }
    })
    render(<PersonalNotes api={api as VaultApi} base="/live/v2/meetings/s" />)
    fireEvent.click((await screen.findAllByText('私有手记'))[0])
    fireEvent.click(button('删除这条手记…'))
    expect(removed).toBe(false)
    fireEvent.click(button('确认删除本机手记'))
    await screen.findByText(/已删除本机手记；不会删除/)
    expect(api).toHaveBeenCalledWith('/live/v2/meetings/s/personal-notes/n', {
      method: 'DELETE',
      body: { expected_revision: 3 },
    })
    expect(api.mock.calls.every(([path]) => !path.includes('/vault'))).toBe(true)
  })

  it('never sends when choosing a block or previewing; confirms resolved endpoint and raw content only once', async () => {
    const row = {
      path: '合成/页.md',
      line: 5,
      text: '原文：只含试点',
      source: '笔记记录',
      vault_lineage: { block_id: 'bsyn' },
    }
    const preview = {
      ticket: 'opaque-demo',
      recipient: { name: '合成接收方', endpoint: 'https://example.invalid/only' },
      question: '试点范围？',
      purpose: 'ask',
      selected: [row],
      expires_in: 300,
    }
    const api = vi.fn(async (path: string) =>
      path.endsWith('preview') ? preview : { text: '仅试点。', kind: 'vault_derived' },
    )
    render(
      <VaultModelConsent
        api={api as VaultApi}
        mid="m"
        vid="v"
        purpose="ask"
        rows={[row]}
        lookup="试点范围？"
      />,
    )
    fireEvent.click(button('另行选择笔记片段交给模型…'))
    fireEvent.click(screen.getByRole('checkbox'))
    expect(api).not.toHaveBeenCalled()
    fireEvent.click(button('先核对将发给谁及具体内容'))
    expect(await screen.findByText(/完整目标：https:\/\/example.invalid\/only/)).toBeTruthy()
    expect(api.mock.calls.every(([p]) => !p.endsWith('send'))).toBe(true)
    fireEvent.click(button('同意仅这一次发送到上述目标'))
    await screen.findByText('仅试点。')
    expect(api).toHaveBeenCalledWith('/live/v2/meetings/m/vaults/v/model-send', {
      method: 'POST',
      body: { ticket: 'opaque-demo', consent: true },
    })
    expect(screen.queryByRole('button', { name: /同意仅这一次/ })).toBeNull()
  })

  it('refuses a model send if the preview omits the resolved endpoint', async () => {
    const api = vi.fn(async () => ({
      ticket: 'opaque',
      recipient: { name: '未核接收方' },
      selected: [],
      expires_in: 300,
    }))
    render(
      <VaultModelConsent
        api={api as VaultApi}
        mid="m"
        vid="v"
        purpose="verify"
        rows={[{ path: '测试.md', line: 1, text: '试点', source: '笔记', vault_lineage: { block_id: 'b' } }]}
        lookup="是否？"
      />,
    )
    fireEvent.click(button('另行选择笔记片段交给模型…'))
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.click(button('先核对将发给谁及具体内容'))
    await screen.findByText(/无法核对实际接收方和内容/)
    expect(screen.queryByRole('button', { name: /同意仅这一次/ })).toBeNull()
    expect(api).toHaveBeenCalledTimes(1)
  })
})
