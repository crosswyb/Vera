import { describe, expect, it, vi } from 'vitest'
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from '@testing-library/react'
import { App } from '../App'
import { MeetingView } from '../components/meeting/MeetingView'
import { MeetingFilesPane } from '../components/meeting/MeetingFilesPane'
import { Sidebar } from '../components/layout/Sidebar'
import { DossierPane } from '../components/meeting/DossierPane'
import { TranscriptPane } from '../components/meeting/TranscriptPane'
import { AudioSettingsTab } from '../components/settings/AudioSettingsTab'
import { FeishuSettingsTab } from '../components/settings/FeishuSettingsTab'
import { GeneralSettingsTab } from '../components/settings/GeneralSettingsTab'
import { AiSettingsTab } from '../components/settings/AiSettingsTab'
import { SettingsView } from '../components/settings/SettingsView'
import { SummaryRevisionDialog } from '../components/dialogs/ContentDialogs'
import { MaterialsView } from '../components/views/MaterialsView'
import { DeleteMeetingDialog, StartMeetingDialog, ImportAudioDialog, PermissionsDialog } from '../components/dialogs/MeetingDialogs'
import {
  resolveBackgroundLiveMeeting,
  shouldPromptSwitchMeeting,
} from '../lib/navigation'
import type {
  MeetingRecord,
  MeetingSnapshot,
  NativeState,
  QuestionRecord,
  ServiceSettingsResponse,
  SummaryRevisionsResponse,
} from '../lib/types'
import { buildMeetingViewProps } from './componentsFixture'

// Mock liquid-glass primitives so jsdom tests exercise real React business logic cleanly
vi.mock('../components/liquid-glass', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../components/liquid-glass')>()),
  GlassStyles: () => null,
  GlassLayer: () => null,
  GlassButton: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
    <button {...props}>{children}</button>
  ),
  GlassSlideToConfirm: ({
    children,
    onConfirm,
  }: {
    children: React.ReactNode
    onConfirm?: () => void
  }) => (
    <button type="button" onClick={onConfirm}>
      {children}
    </button>
  ),
  GlassTabs: ({
    options,
    value,
    onValueChange,
    'aria-label': ariaLabel,
  }: {
    options: Array<{ value: string; label: string }>
    value: string
    onValueChange: (v: string) => void
    'aria-label'?: string
  }) => (
    <div role="tablist" aria-label={ariaLabel}>
      {options.map((o) => (
        <button
          key={o.value}
          role="tab"
          aria-selected={o.value === value}
          onClick={() => onValueChange(o.value)}
        >
          {o.label}
        </button>
      ))}
    </div>
  ),
}))

vi.mock('../components/liquid-glass/glass-dialog', () => ({
  GlassDialog: ({ open, children }: { open: boolean; children: React.ReactNode }) =>
    open ? <div role="dialog">{children}</div> : null,
  GlassDialogContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDialogTitle: ({ children }: { children: React.ReactNode }) => <h2>{children}</h2>,
  GlassDialogDescription: ({ children }: { children: React.ReactNode }) => <p>{children}</p>,
  GlassDialogFooter: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDialogClose: ({ children, onClick }: React.ButtonHTMLAttributes<HTMLButtonElement>) =>
    <button type="button" onClick={onClick}>{children}</button>,
}))

vi.mock('../components/liquid-glass/glass-dropdown-menu', () => ({
  GlassDropdownMenu: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDropdownMenuTrigger: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  GlassDropdownMenuContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  GlassDropdownMenuItem: ({
    children,
    onSelect,
  }: {
    children: React.ReactNode
    onSelect?: () => void
  }) => (
    <button type="button" onClick={onSelect}>
      {children}
    </button>
  ),
  GlassDropdownMenuSeparator: () => <hr />,
}))

vi.mock('../components/liquid-glass/glass-toast', () => ({
  GlassToaster: () => null,
  toast: vi.fn(),
}))

vi.mock('../components/liquid-glass/controls/Switch', () => ({
  Switch: ({
    checked,
    disabled,
    onChange,
  }: {
    checked?: boolean
    disabled?: boolean
    onChange?: (next: boolean) => void
  }) => (
    <button
      type="button"
      role="switch"
      aria-checked={Boolean(checked)}
      disabled={disabled}
      onClick={() => onChange?.(!checked)}
    />
  ),
}))

it('shows an owner-only offline maintenance notice only while storage reports pending', async () => {
  const api = vi.fn()
    .mockResolvedValueOnce({ attachment_index_maintenance_pending: true })
    .mockResolvedValueOnce({ attachment_index_maintenance_pending: false, output_root: '示例会议目录' })
  const props = {
    api, isOwner: true, nativeAvailable: false, nativeState: null, settings: null,
    themePreference: 'system' as const, layoutPreference: 'a' as const, densityPreference: 'comfortable' as const,
    storageRefreshSeq: 1, onThemePreferenceChange: vi.fn(), onLayoutPreferenceChange: vi.fn(),
    onDensityPreferenceChange: vi.fn(), onSettingsUpdated: vi.fn(),
  }
  const view = render(<GeneralSettingsTab {...props} />)
  expect(await screen.findByText('本机资料全文索引待维护')).toBeVisible()
  expect(screen.getByText(/默认工作区会在下次空闲启动时尝试整理小型索引/)).toBeVisible()
  expect(screen.getByText(/原始文件、系统快照和备份不会自动删除/)).toBeVisible()
  expect(screen.queryByRole('button', { name: /维护索引/ })).toBeNull()
  view.rerender(<GeneralSettingsTab {...props} isOwner={false} />)
  expect(screen.queryByText('本机资料全文索引待维护')).toBeNull()
  view.rerender(<GeneralSettingsTab {...props} storageRefreshSeq={2} />)
  expect(await screen.findByText('示例会议目录')).toBeVisible()
  expect(screen.queryByText('本机资料全文索引待维护')).toBeNull()
  expect(api.mock.calls).toEqual([['/live/v2/storage'], ['/live/v2/storage']])
})

it('does not reauthorize a hidden Feishu group after searching', async () => {
  const settings = { enabled: true, revision: 2, needs_confirmation: true, chat_id: 'A', chat_name: '原群', folder_token: 'folder' }
  const api = vi.fn().mockResolvedValueOnce({ settings, jobs: [] }).mockResolvedValueOnce({ authorized: true })
    .mockResolvedValueOnce({ items: [{ id: 'B', name: '新群' }] })
  render(<FeishuSettingsTab api={api} />)
  fireEvent.change(await screen.findByPlaceholderText('输入群名称搜索'), { target: { value: '新群' } })
  fireEvent.click(screen.getByText('搜索群聊'))
  await screen.findByText('新群')
  expect(screen.getByText('保存飞书设置')).toBeDisabled()
  fireEvent.change(screen.getByText('新群').parentElement!, { target: { value: 'B' } })
  expect(screen.getByText('保存飞书设置')).toBeEnabled()
})

it('closes a deleted delivery without pretending success, and clears only after confirmation', async () => {
  const item = { id: 'delivery-demo', document: 'received', message: 'unknown', deleted_at: 100, expires_at: 200 }
  const snapshot = { settings: { enabled: false, revision: 1 }, jobs: [], deleted_receipts: [item] }
  const api = vi.fn().mockResolvedValueOnce(snapshot).mockResolvedValueOnce({ authorized: false })
    .mockResolvedValueOnce({ ...snapshot, deleted_receipts: [{ ...item, closed_at: 150 }] })
    .mockResolvedValueOnce({ ...snapshot, deleted_receipts: [] })
  render(<FeishuSettingsTab api={api} />)
  expect(await screen.findByText('文档：已获回执；群通知：可能已发，结果待核对')).toBeVisible()
  fireEvent.click(screen.getByText('已核对，结案不重发'))
  expect(await screen.findByText(/已人工核对结案；/)).toBeVisible()
  expect(screen.getByText(/群通知：可能已发/)).toBeVisible()
  expect(api).toHaveBeenLastCalledWith('/live/v2/feishu/deleted-receipts/delivery-demo/close', { method: 'POST', body: {} })
  fireEvent.click(screen.getByText('清除凭条'))
  expect(api).toHaveBeenCalledTimes(3)
  fireEvent.click(screen.getByText('确认清除，不再记录后续回执'))
  expect(await screen.findByText('已清除本机凭条。')).toBeVisible()
  expect(api).toHaveBeenLastCalledWith('/live/v2/feishu/deleted-receipts/delivery-demo/clear', { method: 'POST', body: {} })
  expect(screen.queryByText(/群通知：可能已发/)).toBeNull()
})

it('requires fresh Feishu preview and explicit consent for exactly one pending card', async () => {
  const snapshot = {
    settings: { enabled: true, revision: 2 }, jobs: [],
    pending: { items: [{ id: 'item', title: '合成推断卡' }], more: false },
  }
  const preview = {
    title: '合成会议 · 合成推断卡', body: '本版正文', message: '本版通知与链接',
    account: '合成账号', folder: '合成资料', folder_token: 'folder111',
    chat: '合成群聊', chat_id: 'oc_test', fingerprint: 'first',
  }
  const api = vi.fn().mockResolvedValueOnce(snapshot).mockResolvedValueOnce({ authorized: true })
    .mockResolvedValueOnce(preview).mockResolvedValueOnce({ ...preview, fingerprint: 'latest' })
    .mockResolvedValueOnce({ ...snapshot, pending: { items: [], more: false } })
  render(<FeishuSettingsTab api={api} />)
  fireEvent.click(await screen.findByText('核对内容与接收方'))
  const send = await screen.findByText('确认发送这一版')
  expect(send).toBeDisabled()
  expect(screen.getByText(/合成群聊/)).toHaveTextContent('oc_test')
  expect(screen.getByText('本版正文')).toBeVisible()
  expect(screen.getByText('本版通知与链接')).toBeVisible()
  fireEvent.click(screen.getByLabelText(/我已核对接收范围/))
  expect(send).toBeEnabled()
  fireEvent.click(screen.getByText('收起预览'))
  fireEvent.click(screen.getByText('核对内容与接收方'))
  expect(await screen.findByText('确认发送这一版')).toBeDisabled()
  fireEvent.click(screen.getByLabelText(/我已核对接收范围/))
  fireEvent.click(screen.getByText('确认发送这一版'))
  expect(await screen.findByText(/已加入发送队列/)).toBeVisible()
  expect(api).toHaveBeenLastCalledWith('/live/v2/feishu/jobs/item/confirm',
    { method: 'POST', body: { fingerprint: 'latest' } })
  expect(screen.queryByText('合成推断卡')).toBeNull()
})

describe('saved compatible profiles', () => {
  const a = { provider: 'openai_compatible', name: '同名', base_url: 'https://gateway.invalid/a', api_key_configured: true }
  const b = { provider: 'openai_compatible', model: '同名', base_url: 'https://gateway.invalid/b', api_key_configured: false }
  const first = {
    model: a, model_profiles: [a, { ...a, provider: 'deepseek' }, b],
    search: { provider: 'deepseek', base_url: 'https://search.invalid', use_model_key: false },
    editable: true, revision: 1,
  }
  const second = { ...first, model: b, model_profiles: [b, a], revision: 2 }
  const pick = () => screen.getByLabelText('已保存的兼容接口') as HTMLSelectElement
  const url = () => document.getElementById('service-model-url') as HTMLInputElement
  const key = () => document.getElementById('service-model-key') as HTMLInputElement

  it('follows the selected tenant through save, reordered rows, reopen, and switch back', async () => {
    const api = vi.fn().mockResolvedValueOnce(second).mockResolvedValueOnce({ ...first, revision: 3 })
    const props = { api, isOwner: true, onSettingsUpdated: vi.fn(), onReload: vi.fn() }
    const view = render(<AiSettingsTab {...props} settings={first} />)
    expect(pick().options).toHaveLength(3)
    const idA = pick().value
    const idB = pick().options[2].value
    expect(pick().selectedOptions[0]).toHaveTextContent(a.base_url)
    expect(idA).not.toBe(idB)
    fireEvent.change(key(), { target: { value: 'unsaved-fixture' } })
    fireEvent.change(pick(), { target: { value: idB } })
    expect(key()).toHaveValue('')
    expect(url()).toHaveValue(b.base_url)
    expect(pick().outerHTML).not.toContain('unsaved-fixture')
    fireEvent.click(screen.getByText('保存模型与搜索设置'))
    await waitFor(() => expect(props.onSettingsUpdated).toHaveBeenCalledWith(second))
    expect(api.mock.calls[0][1].body.model).toMatchObject({ api_key: null, name: b.model, base_url: b.base_url })
    expect(api.mock.calls[0][1].body.search.use_model_key).toBe(false)
    view.rerender(<AiSettingsTab {...props} settings={second} />)
    expect(pick()).toHaveValue(idB)
    expect(pick().selectedOptions[0]).toHaveTextContent(b.base_url)
    view.unmount()
    const reopened = render(<AiSettingsTab {...props} settings={second} />)
    expect(pick()).toHaveValue(idB)
    fireEvent.change(pick(), { target: { value: idA } })
    fireEvent.click(screen.getByText('保存模型与搜索设置'))
    await waitFor(() => expect(props.onSettingsUpdated).toHaveBeenCalledTimes(2))
    reopened.rerender(<AiSettingsTab {...props} settings={{ ...first, revision: 3 }} />)
    expect(pick()).toHaveValue(idA)
    expect(url()).toHaveValue(a.base_url)
    fireEvent.change(pick(), { target: { value: '' } })
    reopened.rerender(<AiSettingsTab {...props} settings={{ ...first, revision: 3 }} />)
    expect(pick()).toHaveValue(idA)
    expect(url()).toHaveValue(a.base_url)
  })

  it('displays search key approval only at the matching tenant endpoint', () => {
    const settings = { ...first,
      model: { provider: 'deepseek', base_url: 'https://gateway.invalid/team-a', api_key_configured: true },
      search: { provider: 'deepseek', base_url: 'https://gateway.invalid/team-a', use_model_key: false, api_key_configured: true } }
    render(<AiSettingsTab api={vi.fn()} isOwner settings={settings} onSettingsUpdated={vi.fn()} onReload={vi.fn()} />)
    const searchUrl = document.getElementById('service-search-url') as HTMLInputElement
    const field = document.getElementById('service-search-key') as HTMLInputElement
    const share = screen.getByLabelText('复用文字模型的 DeepSeek 密钥')
    expect(share).toBeEnabled()
    expect(field.placeholder).toBe('留空保留密钥')
    fireEvent.change(field, { target: { value: 'synthetic-draft' } })
    fireEvent.change(searchUrl, { target: { value: 'https://gateway.invalid/team-b' } })
    expect(share).toBeDisabled()
    expect(field).toHaveValue('')
    expect(field.placeholder).toBe('填写搜索服务密钥')
    fireEvent.change(searchUrl, { target: { value: 'https://api.deepseek.com/v1' } })
    fireEvent.change(url(), { target: { value: 'https://api.deepseek.com/' } })
    expect(share).toBeEnabled()
    expect(share).not.toBeChecked()
    fireEvent.click(share)
    expect(share).toBeChecked()
    fireEvent.change(searchUrl, {target:{value:''}})
    fireEvent.click(screen.getByRole('button', {name:'使用该服务商默认地址'}))
    expect(share).not.toBeChecked()
    expect(screen.getByRole('button',{name:'测试搜索连接'})).toBeDisabled()
    expect(key().placeholder).toBe('填写密钥')
  })

  it('shows inherited key only for a new compatible name at the same active endpoint', async () => {
    const savedWithoutKey = { ...a, name: '已存空密钥', api_key_configured: false }
    const api = vi.fn().mockResolvedValue(second)
    const settings = { ...first, model_profiles: [...first.model_profiles, savedWithoutKey] }
    render(<AiSettingsTab api={api} isOwner settings={settings} onSettingsUpdated={vi.fn()} onReload={vi.fn()} />)
    const name = screen.getByLabelText('模型名称')
    const keyLabel = () => document.querySelector('label[for="service-model-key"]')
    fireEvent.change(name, { target: { value: '新名字' } })
    expect(keyLabel()).toHaveTextContent('留空沿用当前接口密钥')
    expect(key()).toHaveValue('')
    fireEvent.change(url(), { target: { value: 'https://GATEWAY.invalid/a/chat/completions/' } })
    expect(keyLabel()).toHaveTextContent('留空沿用当前接口密钥')
    fireEvent.change(url(), { target: { value: 'https://gateway.invalid/A' } })
    expect(keyLabel()).toHaveTextContent('未配置')
    fireEvent.change(url(), { target: { value: b.base_url } })
    expect(keyLabel()).toHaveTextContent('未配置')
    fireEvent.change(url(), { target: { value: a.base_url } })
    fireEvent.change(name, { target: { value: savedWithoutKey.name } })
    expect(keyLabel()).toHaveTextContent('未配置')
    fireEvent.change(name, { target: { value: '新名字' } })
    fireEvent.click(screen.getAllByText('清除已存密钥')[0])
    expect(keyLabel()).toHaveTextContent('将清除')
    fireEvent.click(screen.getByText('保存模型与搜索设置'))
    await waitFor(() => expect(api).toHaveBeenCalledOnce())
    expect(api.mock.calls[0][1].body.model).toMatchObject({ clear_api_key: true, api_key: null })
  })

  it('starts a distinct empty draft, matches edits by endpoint, and preserves explicit key removal on rename', async () => {
    const api = vi.fn().mockResolvedValue(second)
    render(<AiSettingsTab api={api} isOwner settings={first} onSettingsUpdated={vi.fn()} onReload={vi.fn()} />)
    const id = pick().value
    fireEvent.change(pick(), { target: { value: '' } })
    expect(pick()).toHaveValue('')
    expect(screen.getByLabelText('模型名称')).toHaveValue('')
    expect(url()).toHaveValue('')
    fireEvent.change(screen.getByLabelText('模型名称'), { target: { value: a.name } })
    fireEvent.change(url(), { target: { value: 'https://GATEWAY.invalid/A/chat/completions/' } })
    expect(pick()).toHaveValue('')
    fireEvent.change(url(), { target: { value: 'https://GATEWAY.invalid/a/chat/completions/' } })
    expect(pick()).toHaveValue(id)
    fireEvent.click(screen.getAllByText('清除已存密钥')[0])
    fireEvent.change(screen.getByLabelText('模型名称'), { target: { value: '新名字' } })
    expect(pick()).toHaveValue('')
    fireEvent.click(screen.getByText('保存模型与搜索设置'))
    await waitFor(() => expect(api).toHaveBeenCalledOnce())
    expect(api.mock.calls[0][1].body.model.clear_api_key).toBe(true)
  })
})

describe('seven search provider settings', () => {
  const baseSettings: ServiceSettingsResponse = {
    revision: 1,
    editable: true,
    model: { provider: 'deepseek', name: 'deepseek-flash', base_url: 'https://api.deepseek.com', api_key_configured: true },
    search: { provider: 'deepseek', base_url: 'https://api.deepseek.com/v1', enabled: true, use_model_key: true },
  }
  const mount = (settings: ServiceSettingsResponse = baseSettings, api = vi.fn()) =>
    render(<AiSettingsTab settings={settings} api={api} isOwner onSettingsUpdated={vi.fn()} onReload={vi.fn()} />)
  const provider = () => screen.getByLabelText('服务商', { selector: '#service-search-provider' }) as HTMLSelectElement
  const url = () => document.getElementById('service-search-url') as HTMLInputElement
  const key = () => document.getElementById('service-search-key') as HTMLInputElement
  const select = (value: string) => fireEvent.change(provider(), { target: { value } })

  it('blocks blank and invalid search drafts until explicit default restoration and does not transmit or save on restore', () => {
    const api = vi.fn()
    mount({...baseSettings, search: {provider:'keenable',base_url:'',enabled:true,use_model_key:false}}, api)
    const probe = screen.getByRole('button',{name:'测试搜索连接'})
    const save = screen.getByRole('button',{name:'保存模型与搜索设置'})
    expect(screen.getByLabelText('搜索服务地址')).toHaveValue('')
    expect(screen.getByText('默认地址：https://api.keenable.ai。使用默认地址只会填写草稿，不会测试或保存。')).toBeVisible()
    for (const bad of ['', 'not a URL', 'http://gateway.invalid/private', 'https://gateway.invalid:70000', 'https://gateway.invalid?q=unused']) {
      fireEvent.change(url(),{target:{value:bad}})
      expect(screen.getByText(/不会按此草稿发送搜索请求/)).toBeVisible()
      expect(screen.queryByText(/检索词接收地址：/)).toBeNull()
      expect(probe).toBeDisabled()
      expect(save).toBeDisabled()
      fireEvent.click(probe)
      fireEvent.submit(save.closest('form')!)
    }
    fireEvent.change(key(),{target:{value:'<fixture>'}})
    fireEvent.click(screen.getByRole('button',{name:'使用该服务商默认地址'}))
    expect(url()).toHaveValue('https://api.keenable.ai')
    expect(key()).toHaveValue('')
    expect(screen.getByText('检索词接收地址：https://api.keenable.ai/v1/search')).toBeVisible()
    expect(screen.getByText('网页 URL 接收地址：https://api.keenable.ai/v1/fetch')).toBeVisible()
    expect(probe).toBeDisabled()
    expect(api).not.toHaveBeenCalled()
    fireEvent.change(key(),{target:{value:'<explicit-fixture>'}})
    expect(probe).toBeEnabled()
  })

  it('identifies a custom gateway, keeps it across provider switches without credentials, and preserves a deliberately blank draft on return', async () => {
    const api = vi.fn().mockResolvedValue({ok:true,message:'仅旧自定义地址',source_count:1})
    mount({...baseSettings, search:{provider:'exa',base_url:'https://gateway.invalid/Team',api_key_configured:true}},api)
    const probe = screen.getByRole('button',{name:'测试搜索连接'})
    fireEvent.change(key(),{target:{value:'<fixture>'}})
    fireEvent.click(probe)
    expect(await screen.findByText(/连接正常.*仅旧自定义地址/)).toBeVisible()
    expect(api).toHaveBeenCalledOnce()
    api.mockClear()
    fireEvent.click(screen.getByRole('button',{name:'使用该服务商默认地址'}))
    expect(key()).toHaveValue('')
    expect(key().placeholder).toBe('填写搜索服务密钥')
    expect(screen.queryByText(/仅旧自定义地址/)).toBeNull()
    expect(screen.getByText('检索词接收地址：https://api.exa.ai/search')).toBeVisible()
    expect(probe).toBeDisabled()
    expect(api).not.toHaveBeenCalled()
    fireEvent.change(url(),{target:{value:'https://gateway.invalid/Team'}})
    fireEvent.change(key(),{target:{value:'<fixture>'}})
    select('jina')
    expect(url()).toHaveValue('https://gateway.invalid/Team')
    expect(screen.getByText('检索词接收地址：https://gateway.invalid/Team')).toBeVisible()
    expect(screen.getByText(/正在使用自定义地址/)).toBeVisible()
    expect(key()).toHaveValue('')
    expect(key().placeholder).toBe('填写搜索服务密钥')
    fireEvent.change(url(),{target:{value:''}})
    select('exa')
    expect(url()).toHaveValue('https://gateway.invalid/Team')
    select('jina')
    expect(url()).toHaveValue('')
    expect(api).not.toHaveBeenCalled()
  })

  it('shows seven choices and their exact POST targets, resets drafts between providers, and submits only the selected key', async () => {
    const api = vi.fn().mockResolvedValue(baseSettings)
    mount(baseSettings, api)
    expect(Array.from(provider().options).map((o) => o.textContent)).toEqual([
      'DeepSeek Search', 'Tavily', 'Keenable', 'Exa', 'Firecrawl', 'Jina Search', 'Perplexity Search',
    ])
    expect(screen.getByLabelText('复用文字模型的 DeepSeek 密钥')).toBeChecked()
    const choices = [
      ['tavily', 'https://api.tavily.com', '/search'],
      ['keenable', 'https://api.keenable.ai', '/v1/search'],
      ['exa', 'https://api.exa.ai', '/search'],
      ['firecrawl', 'https://api.firecrawl.dev', '/v2/search'],
      ['jina', 'https://s.jina.ai', '/'],
      ['perplexity', 'https://api.perplexity.ai', '/search'],
    ]
    for (const [name, address, path] of choices) {
      select(name)
      expect(url()).toHaveValue(address)
      expect(url().placeholder).not.toBe(address)
      expect(key()).toHaveValue('')
      expect(screen.queryByLabelText('复用文字模型的 DeepSeek 密钥')).toBeNull()
      expect(screen.getByText(`检索词接收地址：${address}${path}`)).toBeVisible()
      if (name === 'keenable') {
        expect(screen.getByText('网页 URL 接收地址：https://api.keenable.ai/v1/fetch')).toBeVisible()
        expect(screen.getByText(/搜索和读取分别计费，读取可能按页计费/)).toBeVisible()
      }
      fireEvent.change(key(), { target: { value: '<synthetic-current-key>' } })
    }
    expect(screen.getByText(/不保证整页或连续全文/)).toBeVisible()
    fireEvent.click(screen.getByText('保存模型与搜索设置'))
    await waitFor(() => expect(api).toHaveBeenCalledOnce())
    expect(api.mock.calls[0][1].body.search).toMatchObject({
      provider: 'perplexity', base_url: 'https://api.perplexity.ai', use_model_key: false, api_key: '<synthetic-current-key>',
    })
  })

  it('restores saved per-provider addresses and preserves custom tenant case without borrowing a credential', () => {
    mount({
      ...baseSettings,
      search: { provider: 'keenable', base_url: 'https://gateway.invalid/Team-A/v1', api_key_configured: true },
      search_addresses: { firecrawl: 'http://localhost:3002/v1' },
    })
    expect(key().placeholder).toBe('留空保留密钥')
    fireEvent.change(key(), { target: { value: 'synthetic-keenable-draft' } })
    select('firecrawl')
    expect(url()).toHaveValue('http://localhost:3002/v1')
    expect(key()).toHaveValue('')
    expect(key().placeholder).toBe('填写搜索服务密钥')
    expect(screen.getByText('检索词接收地址：http://localhost:3002/v1/search')).toBeVisible()
    select('keenable')
    expect(url()).toHaveValue('https://gateway.invalid/Team-A/v1')
    expect(key().placeholder).toBe('留空保留密钥')
    expect(key()).toHaveValue('')
    fireEvent.change(url(), { target: { value: 'https://gateway.invalid/team-a/v1' } })
    expect(key().placeholder).toBe('填写搜索服务密钥')
  })

  it.each([
    ['keenable', 'https://api.keenable.ai', 'https://API.KEENABLE.AI:443/v1/search/'],
    ['exa', 'https://api.exa.ai', 'https://api.exa.ai/search'],
    ['firecrawl', 'https://api.firecrawl.dev', 'https://api.firecrawl.dev/v2/search'],
    ['jina', 'https://s.jina.ai', 'https://s.jina.ai/'],
    ['perplexity', 'https://api.perplexity.ai', 'https://api.perplexity.ai/search'],
  ])('recognizes the %s official endpoint alias and clears it when switching providers', (name, address, alias) => {
    mount({ ...baseSettings, search: { provider: name, base_url: address, api_key_configured: true } })
    fireEvent.change(url(), { target: { value: alias } })
    expect(key().placeholder).toBe('留空保留密钥')
    select('tavily')
    expect(url()).toHaveValue('https://api.tavily.com')
    expect(key().placeholder).toBe('填写搜索服务密钥')
  })

  it('does not alter explicit Jina self-hosted routes or mistake a hostname for a path', () => {
    mount({ ...baseSettings, search: { provider: 'jina', base_url: 'https://fixture.invalid/Team-A/chat/completions/', api_key_configured: true } })
    expect(screen.getByText('检索词接收地址：https://fixture.invalid/Team-A/chat/completions/')).toBeVisible()
    expect(key().placeholder).toBe('留空保留密钥')
    fireEvent.change(url(), { target: { value: 'https://fixture.invalid/Team-A/chat/completions' } })
    expect(key().placeholder).toBe('填写搜索服务密钥')
    expect(screen.getByText('检索词接收地址：https://fixture.invalid/Team-A/chat/completions')).toBeVisible()
    fireEvent.change(url(), { target: { value: 'https://search' } })
    select('keenable')
    expect(screen.getByText('检索词接收地址：https://search/v1/search')).toBeVisible()
  })

  it('does not conflate Firecrawl v1 and v2 credential scopes', () => {
    mount({ ...baseSettings, search: { provider: 'firecrawl', base_url: 'https://api.firecrawl.dev/v1', api_key_configured: true } })
    fireEvent.change(url(), { target: { value: 'https://api.firecrawl.dev/v1/search' } })
    expect(key().placeholder).toBe('留空保留密钥')
    fireEvent.change(url(), { target: { value: 'https://api.firecrawl.dev/v2' } })
    expect(key().placeholder).toBe('填写搜索服务密钥')
    expect(screen.getByText('检索词接收地址：https://api.firecrawl.dev/v2/search')).toBeVisible()
  })

  it('distinguishes zero-body connectivity from a usable result and ignores a response after switching', async () => {
    let resolveLate!: (value: object) => void
    const api = vi.fn()
      .mockResolvedValueOnce({ ok: true, source_count: 0, warning: '请检查额度' })
      .mockResolvedValueOnce({ ok: true, source_count: 2, message: '返回 2 份可引用正文' })
      .mockImplementationOnce(() => new Promise((resolve) => { resolveLate = resolve }))
    mount({ ...baseSettings, search: { provider: 'exa', base_url: 'https://api.exa.ai', api_key_configured: true } }, api)
    const test = screen.getByRole('button', { name: '测试搜索连接' })
    fireEvent.click(test)
    expect(await screen.findByText(/已连通，但没有可引用正文/)).toHaveClass('text-[var(--warning)]')
    expect(screen.queryByText(/连接正常/)).toBeNull()
    fireEvent.click(test)
    expect(await screen.findByText(/连接正常.*2 份可引用正文/)).toBeVisible()
    fireEvent.click(test)
    select('jina')
    await act(async () => resolveLate({ ok: true, source_count: 3, message: '过时结果' }))
    expect(screen.queryByText(/过时结果|连接正常|没有可引用正文/)).toBeNull()
    expect(test).toBeDisabled()
    fireEvent.change(key(),{target:{value:'<new-destination-fixture>'}})
    expect(test).toBeEnabled()
  })

  it('surfaces an explicit disabled-search load warning without disabling model settings', () => {
    mount({
      ...baseSettings,
      search: { provider: 'deepseek', base_url: 'https://api.deepseek.com', enabled: false, use_model_key: false },
      warning: '旧搜索服务无法识别，请重新配置。其他服务保持不变。',
    })
    expect(screen.getByRole('alert')).toHaveTextContent('旧搜索服务无法识别')
    expect(screen.getByLabelText('启用网页搜索')).not.toBeChecked()
    expect(screen.getByLabelText('启用文字模型')).toBeEnabled()
    select('perplexity')
    expect(url()).toHaveValue('https://api.perplexity.ai')
    expect(screen.getByText(/网页摘录/)).toBeVisible()
  })
})

describe('meeting model consent', () => {
  const a = { recipient_id: 'a'.repeat(64), name: '示例模型', base_url: 'https://model.invalid/v1' }
  const b = { ...a, recipient_id: 'b'.repeat(64) }

  it('requires a new opt-in on account changes even when name and address stay the same', async () => {
    const initial = { model: true, model_recipient: a.recipient_id, search: true, auto_search: true }
    const onSave = vi.fn().mockResolvedValue(undefined)
    const props = { open: true, initial, onSave, onOpenChange: vi.fn() }
    const view = render(<PermissionsDialog {...props} recipient={a} />)
    const model = screen.getByLabelText('允许转写发送到文字模型')
    expect(model).toBeChecked()
    expect(screen.getByText(/会后自动生成纪要/)).toBeVisible()
    view.rerender(<PermissionsDialog {...props} recipient={b} />)
    expect(model).not.toBeChecked()
    expect(screen.getByLabelText('允许使用搜索服务')).toBeDisabled()
    expect(screen.getByText(/示例模型 · https:/)).toBeVisible()
    fireEvent.click(model)
    fireEvent.click(screen.getByText('保存授权'))
    await waitFor(() => expect(onSave).toHaveBeenCalledWith({
      model: true, search: false, auto_search: false, model_recipient: b.recipient_id, search_recipient: undefined,
    }))
  })

  it('keeps the approved text model while requiring a new search recipient check', async () => {
    const search1 = { recipient_id: 'c'.repeat(64), name: '合成搜索', base_url: 'https://search.invalid/a' }
    const search2 = { ...search1, recipient_id: 'd'.repeat(64), base_url: 'https://search.invalid/b' }
    const initial = { model: true, model_recipient: a.recipient_id, search: true,
      search_recipient: search1.recipient_id, auto_search: true }
    const onSave = vi.fn().mockResolvedValue(undefined)
    const props = { open: true, onOpenChange: vi.fn(), onSave, initial, recipient: a }
    const view = render(<PermissionsDialog {...props} searchRecipient={search1} />)
    const search = screen.getByLabelText('允许使用搜索服务')
    expect(search).toBeChecked()
    view.rerender(<PermissionsDialog {...props} searchRecipient={search2} />)
    expect(screen.getByLabelText('允许转写发送到文字模型')).toBeChecked()
    expect(search).not.toBeChecked()
    expect(screen.getByText(/公开检索词接收方：合成搜索.*search.invalid\/b/)).toBeVisible()
    fireEvent.click(search)
    fireEvent.click(screen.getByText('保存授权'))
    await waitFor(() => expect(onSave).toHaveBeenCalledWith({
      model: true, model_recipient: a.recipient_id, search: true,
      search_recipient: search2.recipient_id, auto_search: false,
    }))
  })

  it('discloses both Keenable recipients before allowing a new search grant', async () => {
    const searchRecipient = { recipient_id: 'k'.repeat(64), name: 'Keenable',
      base_url: 'https://fixture.invalid/v1/search', fetch_url: 'https://fixture.invalid/v1/fetch' }
    const onSave = vi.fn().mockResolvedValue(undefined)
    render(<PermissionsDialog open onOpenChange={vi.fn()} onSave={onSave}
      initial={{ model: true, model_recipient: a.recipient_id, search: false, auto_search: false }}
      recipient={a} searchRecipient={searchRecipient} />)
    expect(screen.getByText(/公开检索词接收方：Keenable.*fixture.invalid\/v1\/search/)).toBeVisible()
    expect(screen.getByText(/发送选中的网页 URL：https:\/\/fixture.invalid\/v1\/fetch/)).toBeVisible()
    expect(screen.getByText('搜索和读取分别计费，读取可能按页计费。')).toBeVisible()
    const search = screen.getByLabelText('允许使用搜索服务')
    expect(search).not.toBeChecked()
    fireEvent.click(search)
    fireEvent.click(screen.getByText('保存授权'))
    await waitFor(() => expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
      search: true, search_recipient: searchRecipient.recipient_id,
    })))
  })

  it.each(['off', 'model', 'both'])('keeps example recipients independent and defaults off (%s)', async mode => {
    const onCreate = vi.fn().mockResolvedValue(undefined)
    const search = { ...b, name: '本地检索', base_url: 'https://search.invalid', fetch_url: 'https://fetch.invalid' }
    render(<StartMeetingDialog open onOpenChange={vi.fn()} onCreate={onCreate}
      settings={null} nativeAvailable defaultAudioSource="system" recipient={a} searchRecipient={search} />)
    fireEvent.click(screen.getByLabelText(/允许本场转写发送到文字模型/))
    fireEvent.change(screen.getByLabelText('会议类型'), { target: { value: 'synthetic' } })
    const modelBox = screen.getByLabelText(/允许将手工输入的讨论/)
    const searchBox = screen.getByLabelText(/允许向搜索服务发送公开检索词/)
    expect(modelBox).not.toBeChecked()
    expect(searchBox).not.toBeChecked()
    expect(searchBox).toBeDisabled()
    expect(screen.getByText(/文字接收方：示例模型.*model.invalid/)).toBeVisible()
    expect(screen.getByText(/检索词接收方：本地检索.*search.invalid/)).toBeVisible()
    expect(screen.getByText(/读取正文时.*fetch.invalid/)).toBeVisible()
    if (mode !== 'off') fireEvent.click(modelBox)
    if (mode === 'both') {
      fireEvent.click(searchBox)
      fireEvent.click(modelBox)
      expect(searchBox).not.toBeChecked()
      fireEvent.click(modelBox)
      expect(searchBox).not.toBeChecked()
      fireEvent.click(searchBox)
    }
    fireEvent.click(screen.getByRole('button', { name: '开始会议' }))
    await waitFor(() => expect(onCreate).toHaveBeenCalledWith(expect.objectContaining({
      dataScope: 'synthetic', allowResearch: mode !== 'off', allowSearch: mode === 'both',
      modelRecipient: mode === 'off' ? undefined : a.recipient_id,
      searchRecipient: mode === 'both' ? b.recipient_id : undefined,
    })))
  })

  it('restricts built-in playback to an empty ungranted example and keeps playback read-only', () => {
    const snapshot: MeetingSnapshot = {
      meeting: { id: 'sample', title: '离线示例', state: 'active', mode: 'live', input_kind: 'live',
        data_scope: 'synthetic', permissions: { model: false, search: false, auto_search: false } },
      capabilities: { model_enabled: true, model_consent: a }, segments: [], questions: [], documents: [],
    }
    const props = buildMeetingViewProps(snapshot, null)
    const view = render(<MeetingView {...props} />)
    const rerender = (next: MeetingSnapshot) => view.rerender(<MeetingView {...props} snapshot={next} />)
    fireEvent.click(screen.getByText('播放示例流程'))
    expect(props.onRunDemo).toHaveBeenCalledOnce()
    expect(screen.getByLabelText('补充讨论，或向 Vera 提问')).toBeVisible()
    rerender({ ...snapshot, segment_count: 1 })
    expect(screen.queryByText('播放示例流程')).toBeNull()
    rerender({ ...snapshot, meeting: { ...snapshot.meeting, state: 'ended' } })
    expect(screen.queryByText('播放示例流程')).toBeNull()
    rerender({ ...snapshot, meeting: { ...snapshot.meeting, permissions: {
      model: true, model_recipient: a.recipient_id, search: false, auto_search: false,
    } } })
    expect(screen.queryByText('播放示例流程')).toBeNull()
    expect(screen.getByText(/讨论内容可发送到文字模型，未开启搜索/)).toBeVisible()
    rerender({ ...snapshot, meeting: { ...snapshot.meeting, mode: 'demo' } })
    expect(screen.getByText(/仅回看预置内容/)).toBeVisible()
    expect(screen.queryByText('播放示例流程')).toBeNull()
    expect(screen.queryByLabelText('补充讨论，或向 Vera 提问')).toBeNull()
    expect(screen.queryByText('问 Vera')).toBeNull()
    expect(screen.queryByText('启用本场查证')).toBeNull()
  })

  it('offers a new receipt for a live example after it ends, preserving the existing summary', () => {
    const props = buildMeetingViewProps({
      meeting: { id: 'previous', title: '历史示例', state: 'ended', mode: 'live', data_scope: 'synthetic',
        permissions: { model: false, model_recipient_changed: true, search: false, auto_search: false },
        summary: { state: 'completed', has_result: true } },
      capabilities: { model_enabled: true, model_consent: a }, segments: [], questions: [], documents: [],
    }, null, { meetingTab: 'summary', summaryContent: '保留的示例纪要' })
    render(<MeetingView {...props} />)
    expect(screen.getByText('保留的示例纪要')).toBeVisible()
    expect(screen.getByText('重新确认本场授权')).toBeVisible()
    fireEvent.click(screen.getByText('重新确认本场授权'))
    expect(props.onOpenPermissionsDialog).toHaveBeenCalledOnce()
  })

  it('does not transfer opt-in across targets in a new meeting', async () => {
    const onCreate = vi.fn().mockResolvedValue(undefined)
    const props = { open: true, onOpenChange: vi.fn(), onCreate, settings: null, nativeAvailable: false,
      defaultAudioSource: 'system' as const }
    const view = render(<StartMeetingDialog {...props} recipient={a} />)
    const checkbox = screen.getByLabelText(/允许本场转写发送到文字模型/)
    expect(checkbox).not.toBeChecked()
    expect(screen.getByText(/会后自动生成纪要/)).toBeVisible()
    fireEvent.click(checkbox)
    view.rerender(<StartMeetingDialog {...props} recipient={b} />)
    expect(checkbox).not.toBeChecked()
    view.rerender(<StartMeetingDialog {...props} recipient={a} />)
    expect(checkbox).not.toBeChecked()
    view.rerender(<StartMeetingDialog {...props} recipient={b} />)
    fireEvent.click(checkbox)
    fireEvent.click(screen.getByRole('button', { name: '开始会议' }))
    await waitFor(() => expect(onCreate).toHaveBeenCalledWith(expect.objectContaining({
      modelRecipient: b.recipient_id, allowResearch: true,
    })))
  })

  it('resets upload consent and automatic title when the selected audio changes', async () => {
    const props = { open: true, onOpenChange: vi.fn(), onImport: vi.fn(), nativeAvailable: true,
      settings: { revision: 1, speech: { file_provider: 'deepseek' } } as ServiceSettingsResponse }
    const dialog = (id: string) => <ImportAudioDialog {...props} nativeState={{
      audioFile: { id, digest: id.repeat(64), name: id + '.wav', durationMS: 1000, bytes: 256 },
    } as NativeState} />
    const view = render(dialog('a'))
    fireEvent.click(screen.getByLabelText('同意上传选定文件进行转写'))
    expect(screen.getByText('导入并转写')).toBeEnabled()
    view.rerender(dialog('b'))
    expect(screen.getByLabelText('同意上传选定文件进行转写')).not.toBeChecked()
    expect(screen.getByText('导入并转写')).toBeDisabled()
    expect(screen.getByLabelText('会议名称')).toHaveValue('b')
  })

  it('binds audio import to the observed recipient; search cannot grant the model', async () => {
    const onImport = vi.fn().mockResolvedValue(undefined)
    const props = { open: true, onOpenChange: vi.fn(), onImport, settings: null, nativeAvailable: true,
      nativeState: { audioFile: { id: 'file-A', name: 'fixture.wav' }, fileModelState: 'installed' } as NativeState }
    const view = render(<ImportAudioDialog {...props} recipient={a} />)
    const checkbox = screen.getByLabelText(/允许本场转写发送到文字模型/)
    const search = screen.getByLabelText(/允许自动检索公开资料/)
    expect(screen.getByText(/并自动生成纪要/)).toBeVisible()
    expect(search).toBeDisabled()
    fireEvent.click(checkbox)
    fireEvent.click(search)
    view.rerender(<ImportAudioDialog {...props} recipient={b} />)
    expect(checkbox).not.toBeChecked()
    expect(search).not.toBeChecked()
    fireEvent.click(checkbox)
    fireEvent.click(screen.getByText('导入并转写'))
    await waitFor(() => expect(onImport).toHaveBeenCalledWith(expect.objectContaining({
      modelRecipient: b.recipient_id, allowModel: true, allowSearch: false,
    })))
  })

  it.each(['summary', 'files'] as const)('requires a current grant and a separate retry on the %s tab', (meetingTab) => {
    const snapshot: MeetingSnapshot = {
      meeting: { id: 'ended', title: '示例', state: 'ended', data_scope: 'real',
        summary: { state: 'permission_revoked', error: 'permission_revoked' },
        permissions: { model: true, model_recipient: a.recipient_id, search: false, auto_search: false } },
      capabilities: { model_consent: b, model_enabled: true }, segments: [], questions: [], documents: [],
    }
    const props = buildMeetingViewProps(snapshot, null, { meetingTab })
    const view = render(<MeetingView {...props} />)
    expect(screen.queryByText(/permission_revoked|等待生成|会自动整理纪要/)).toBeNull()
    expect(screen.queryByText('重新生成')).toBeNull()
    fireEvent.click(screen.getByText('确认本场授权'))
    expect(props.onOpenPermissionsDialog).toHaveBeenCalledOnce()
    const fresh = { ...snapshot, capabilities: { model_consent: a, model_enabled: true } }
    view.rerender(<MeetingView {...props} snapshot={fresh} />)
    expect(props.onRegenerateSummary).not.toHaveBeenCalled()
    expect(screen.getByText(/请手动重试/)).toBeVisible()
    fireEvent.click(screen.getByText('重试生成纪要'))
    expect(props.onRegenerateSummary).toHaveBeenCalledWith(false)
    view.rerender(<MeetingView {...props} snapshot={fresh} isOwner={false} />)
    expect(screen.queryByText('重试生成纪要')).toBeNull()
  })

  it.each(['summary', 'files'] as const)('新版纪要从 %s 进入同一篇正文后才能重新生成，未知结果需另确认', async (meetingTab) => {
    vi.useFakeTimers()
    try {
      const snapshot: MeetingSnapshot = {
        meeting: { id: 'example', title: '合成会议', state: 'ended', data_scope: 'synthetic',
          summary: { state: 'completed', generation: 1, minutes_v2_revision: 1 },
          permissions: { model: true, model_recipient: a.recipient_id, search: false, auto_search: false } },
        capabilities: { model_consent: a, model_enabled: true, minutes_v2: true },
        segments: [], questions: [], documents: [],
      }
      const props = buildMeetingViewProps(snapshot, null, { meetingTab })
      const view = render(<MeetingView {...props} />)
      if (meetingTab === 'files') {
        expect(screen.queryByRole('button', { name: '重新生成' })).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: '阅读纪要' }))
        expect(props.onMeetingTabChange).toHaveBeenCalledWith('summary')
        expect(props.onRegenerateSummary).not.toHaveBeenCalled()
        view.rerender(<MeetingView {...props} meetingTab="summary" />)
      }
      // Refreshing the meeting must not imply that local edits have been saved.
      expect(screen.queryByText('已同步')).toBeNull()
      view.rerender(<MeetingView {...props} meetingTab="summary" syncStatus="正在补齐历史发言…" />)
      expect(screen.getByText('正在补齐历史发言…')).toBeVisible()
      view.rerender(<MeetingView {...props} meetingTab="summary" snapshotFailed />)
      expect(screen.getByText('同步失败，正在显示上次内容')).toBeVisible()
      view.rerender(<MeetingView {...props} meetingTab="summary" />)
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: '重新生成' })) })
      expect(props.onRegenerateSummary).toHaveBeenCalledWith(true, { meetingId: 'example', confirmResend: false })
      const uncertain = { ...snapshot, meeting: { ...snapshot.meeting,
        summary: { state: 'outcome_unknown', generation: 2, minutes_v2_revision: 1 } } }
      view.rerender(<MeetingView {...props} meetingTab="summary" snapshot={uncertain} />)
      fireEvent.click(screen.getByRole('button', { name: '重新生成' }))
      expect(props.onRegenerateSummary).toHaveBeenCalledOnce()
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: '仍要重新生成' })) })
      expect(props.onRegenerateSummary).toHaveBeenLastCalledWith(true, { meetingId: 'example', confirmResend: true })
    } finally {
      vi.useRealTimers()
    }
  })

  it.each(['summary', 'files'] as const)('distinguishes retained content, stale basis and failed save on %s', (meetingTab) => {
    const snapshot: MeetingSnapshot = {
      meeting: { id: 'sample', title: '合成测试', state: 'ended', data_scope: 'synthetic',
        summary: { state: 'failed', has_result: true, basis_stale: true, error: 'save_failed' },
        permissions: { model: true, model_recipient: a.recipient_id, search: false, auto_search: false } },
      capabilities: { model_enabled: true, model_consent: a }, segments: [], questions: [], documents: [],
    }
    const props = buildMeetingViewProps(snapshot, null, { meetingTab, summaryContent: '保留人工修订' })
    const view = render(<MeetingView {...props} />)
    expect(screen.getByText('更新失败，保留原纪要')).toBeVisible()
    expect(screen.getByText(/依据待复核.*未通过本地保存核验/)).toBeVisible()
    if (meetingTab === 'summary') expect(screen.getByText('保留人工修订')).toBeVisible()
    fireEvent.click(screen.getByText('按最新转写重新生成'))
    expect(props.onRegenerateSummary).toHaveBeenCalledWith(true)
    const pending = { ...snapshot, meeting: { ...snapshot.meeting, summary: {
      state: 'running', has_result: true, basis_stale: true,
    } } }
    view.rerender(<MeetingView {...props} snapshot={pending} />)
    expect(screen.queryByText('按最新转写重新生成')).toBeNull()
    expect(screen.getByText('正在更新，显示上一版')).toBeVisible()
    if (meetingTab === 'summary') expect(screen.getByText('保留人工修订')).toBeVisible()
    view.rerender(<MeetingView {...props} isOwner={false} />)
    expect(screen.queryByText('按最新转写重新生成')).toBeNull()
  })

  it.each(['summary', 'files'] as const)('reports an unknown update without ruling out earlier attempts on %s', (meetingTab) => {
    const snapshot: MeetingSnapshot = {
      meeting: { id: 'sample', title: '合成测试', state: 'ended', data_scope: 'synthetic',
        summary: { state: 'outcome_unknown', has_result: true, error: 'outcome_unknown' },
        permissions: { model: true, model_recipient: a.recipient_id, search: false, auto_search: false } },
      capabilities: { model_enabled: true, model_consent: a }, segments: [], questions: [], documents: [],
    }
    const props = buildMeetingViewProps(snapshot, null, { meetingTab, summaryContent: '保留人工修订' })
    const view = render(<MeetingView {...props} />)
    expect(screen.getByText('更新结果未知，保留原纪要')).toBeVisible()
    expect(screen.getByText('本次更新结果未确认，已停止继续尝试。重新生成会再次请求模型，可能重复计费。')).toBeVisible()
    expect(screen.queryByText(/未自动重试/)).not.toBeInTheDocument()
    if (meetingTab === 'summary') expect(screen.getByText('保留人工修订')).toBeVisible()
    expect(props.onRegenerateSummary).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: '按最新转写重新生成' }))
    expect(screen.getByRole('dialog')).toBeVisible()
    expect(screen.getByText(/上次请求可能已被处理/)).toBeVisible()
    expect(props.onRegenerateSummary).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: '取消' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(props.onRegenerateSummary).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: '按最新转写重新生成' }))
    const agree = screen.getByRole('button', { name: '仍要重新生成' })
    fireEvent.click(agree)
    fireEvent.click(agree)
    expect(props.onRegenerateSummary).toHaveBeenCalledExactlyOnceWith(true)
    expect(screen.queryByRole('dialog')).toBeNull()
    const first = { ...snapshot, meeting: { ...snapshot.meeting, summary: {
      state: 'outcome_unknown', error: 'outcome_unknown', generation: 2,
    } } }
    view.rerender(<MeetingView {...props} snapshot={first} summaryContent="" />)
    expect(screen.getAllByText('生成结果未知').length).toBeGreaterThan(0)
    expect(screen.getByText('本次生成结果未确认，已停止继续尝试。重新生成会再次请求模型，可能重复计费。')).toBeVisible()
    expect(screen.queryByText(/未自动重试/)).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '重新生成' }))
    expect(screen.getByRole('dialog')).toBeVisible()
    expect(props.onRegenerateSummary).toHaveBeenCalledTimes(1)
  })

  it.each(['meeting', 'attempt', 'authorization', 'draft'] as const)(
    'discard an unsubmitted uncertain-summary confirmation on %s change', (change) => {
      const initial: MeetingSnapshot = {
        meeting: { id: 'first', title: '合成测试甲', state: 'ended', data_scope: 'real',
          summary: { state: 'completed', has_result: true, error_code: 'outcome_unknown',
            generation: 3, visible_hash: 'first-draft' },
          permissions: { model: true, model_recipient: a.recipient_id, search: false, auto_search: false, updated_at: 1 },
        },
        capabilities: { model_enabled: true, model_consent: a },
        segments: [], questions: [], documents: [],
      }
      const props = buildMeetingViewProps(initial, null, { meetingTab: 'summary', summaryContent: '现有稿' })
      const view = render(<MeetingView {...props} />)
      expect(screen.getByText(/本次纪要更新结果未确认/)).toBeVisible()
      fireEvent.click(screen.getByRole('button', { name: '按最新转写重新生成' }))
      expect(screen.getByRole('dialog')).toBeVisible()
      const update: MeetingSnapshot = { ...initial, meeting: { ...initial.meeting } }
      if (change === 'meeting') update.meeting.id = 'second'
      if (change === 'attempt') update.meeting.summary = { ...initial.meeting.summary, generation: 4 }
      if (change === 'draft') update.meeting.summary = { ...initial.meeting.summary, visible_hash: 'second-draft' }
      if (change === 'authorization') update.capabilities = { ...initial.capabilities, model_consent: b }
      view.rerender(<MeetingView {...props} snapshot={update} />)
      expect(screen.queryByRole('dialog')).toBeNull()
      view.rerender(<MeetingView {...props} snapshot={initial} />)
      expect(screen.queryByRole('dialog')).toBeNull()
      expect(props.onRegenerateSummary).not.toHaveBeenCalled()
    },
  )

  it.each(['failed', 'cancelled', 'outcome_unknown'])('keeps the original document during a first upgrade that is %s', async state => {
    vi.useFakeTimers()
    try {
      const api = vi.fn().mockResolvedValue({ enabled: true, state, mode: 'draft', revision: 0, items: [] })
      const props = buildMeetingViewProps({
        meeting: { id: 'prior', title: '旧会', state: 'ended', data_scope: 'synthetic',
          summary: { state, has_result: true, minutes_v2_requested: true },
          permissions: { model: true, model_recipient: a.recipient_id, search: false, auto_search: false } },
        capabilities: { model_consent: a, model_enabled: true, minutes_v2: true },
        segments: [], segment_count: 4, questions: [], documents: [],
      }, null, { localApi: api, meetingTab: 'summary', summaryContent: '之前的人工纪要。' })
      await act(async () => { render(<MeetingView {...props} />) })
      expect(screen.getAllByText('之前的人工纪要。')).toHaveLength(1)
      if (state === 'outcome_unknown') expect(screen.getByText(/再次提交可能重复计费/)).toBeVisible()
      expect(screen.queryByRole('button', { name: '编辑' })).toBeNull()
      expect(api.mock.calls.every(([, opts]) => !opts?.method)).toBe(true)
    } finally {
      vi.useRealTimers()
    }
  })

  it('requires separate confirmation before retrying only this meeting and retains its prior summary', async () => {
    const path = '/live/v2/meetings/ended/memory-learning'
    const api = vi.fn()
      .mockResolvedValueOnce({ state: 'outcome_unknown', retry_token: 'a'.repeat(64), recipient_name: '合成服务', recipient_interface: 'https://gateway.invalid:8443（自定义路径已隐藏）', uses_archive: true })
      .mockResolvedValueOnce({ state: 'done', published: 1, initial_failure: 'outcome_unknown' })
    const props = buildMeetingViewProps({
      meeting: { id: 'ended', title: '示例', state: 'ended', data_scope: 'real',
        summary: { state: 'completed', error: 'outcome_unknown' },
        permissions: { model: true, model_recipient: a.recipient_id, search: false, auto_search: false } },
      capabilities: { model_consent: a, model_enabled: true, memory_learning_quality_trial: true },
      segments: [], questions: [], documents: [],
    }, null, { localApi: api, meetingTab: 'summary', summaryContent: '合成纪要正文' })
    const view = render(<MeetingView {...props} />)
    fireEvent.click(await screen.findByRole('button', { name: '重试本场学习' }))
    expect(screen.getByText(/本次纪要更新结果未确认/)).toBeVisible()
    expect(screen.getByText('合成纪要正文')).toBeVisible()
    expect(screen.getByText(/将重新向.*合成服务.*发送本场日期、已授权的转写、纪要线索、人工修订和查证引文/)).toBeVisible()
    expect(screen.getByText(/gateway.invalid:8443（自定义路径已隐藏）/)).toBeVisible()
    const agree = screen.getByRole('checkbox', { name: /我同意向上述接口/ })
    const firstConfirm = screen.getByRole('button', { name: '确认重试' })
    expect(firstConfirm).toBeDisabled()
    fireEvent.click(firstConfirm)
    fireEvent.click(agree)
    expect(firstConfirm).toBeEnabled()
    fireEvent.click(agree)
    expect(firstConfirm).toBeDisabled()
    fireEvent.click(agree)
    expect(api).toHaveBeenCalledTimes(1)
    expect(api.mock.calls[0][0]).toBe(path)
    fireEvent.click(screen.getByRole('button', { name: '取消' }))
    expect(api).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('button', { name: '重试本场学习' }))
    const confirm = screen.getByRole('button', { name: '确认重试' })
    expect(confirm).toBeDisabled()
    fireEvent.click(screen.getByRole('checkbox', { name: /我同意向上述接口/ }))
    fireEvent.click(confirm)
    fireEvent.click(confirm)
    expect(await screen.findByText(/本轮关联 1 条记忆/)).toBeVisible()
    expect(screen.getByText(/首次自动学习结果未确认/)).toBeVisible()
    expect(api).toHaveBeenCalledTimes(2)
    expect(api.mock.calls[1][0]).toBe(path + '/retry')
    expect(api.mock.calls[1][1].body).toEqual({ retry_token: 'a'.repeat(64), confirm_resend: true })
    expect(props.onRegenerateSummary).not.toHaveBeenCalled()
    view.rerender(<MeetingView {...props} isOwner={false} />)
    expect(screen.queryByText(/本轮关联 1 条记忆/)).toBeNull()
  })

  it('refreshes terminal learning on revision changes, not heartbeats, and resets agreement on recipient change', async () => {
    const failure = { state: 'failed', retry_token: 'e'.repeat(64), recipient_name: '合成服务',
      recipient_interface: 'https://first.invalid', uses_archive: false }
    const api = vi.fn().mockResolvedValueOnce({ state: 'done', published: 2 })
      .mockResolvedValueOnce({ state: 'historical', published: 2 })
      .mockResolvedValueOnce(failure)
      .mockResolvedValueOnce({ ...failure, retry_token: 'f'.repeat(64), recipient_interface: 'https://second.invalid' })
    const make = (hash: string, recipient = a) => buildMeetingViewProps({
      meeting: { id: 'first', title: '示例', state: 'ended', data_scope: 'real', base_files: { summary: { hash } } },
      capabilities: { model_consent: recipient, model_enabled: true, memory_learning_quality_trial: true },
      segments: [], questions: [], documents: [],
    }, null, { localApi: api })
    const view = render(<MeetingView {...make('old')} />)
    expect(await screen.findByText(/本轮关联 2 条记忆/)).toBeVisible()
    view.rerender(<MeetingView {...make('changed')} />)
    expect(await screen.findByText(/旧版曾关联 2 条记忆.*依据已变化/)).toBeVisible()
    expect(screen.queryByText('重试本场学习')).toBeNull()
    view.rerender(<MeetingView {...make('new')} />)
    fireEvent.click(await screen.findByText('重试本场学习'))
    fireEvent.click(screen.getByRole('checkbox', { name: /我同意向上述接口/ }))
    view.rerender(<MeetingView {...make('new')} nowMs={12345} />)
    expect(screen.getByText('确认重试')).toBeEnabled()
    expect(api).toHaveBeenCalledTimes(3)
    view.rerender(<MeetingView {...make('new', b)} />)
    fireEvent.click(await screen.findByText('重试本场学习'))
    expect(screen.getByText('确认重试')).toBeDisabled()
    expect(screen.getByText(/second.invalid.*发送本场日期、已授权的转写/)).toBeVisible()
    expect(screen.queryByText(/纪要线索、人工修订和查证引文/)).toBeNull()
    expect(api.mock.calls.every(([url]) => !url.endsWith('/retry'))).toBe(true)
  })

  it('drops a late meeting learning receipt and never posts after switching meetings', async () => {
    let resolve!: (value: unknown) => void
    const api = vi.fn().mockImplementationOnce(() => new Promise(r => { resolve = r }))
      .mockResolvedValueOnce({ state: 'empty' })
    const make = (id: string) => buildMeetingViewProps({
      meeting: { id, title: '示例', state: 'ended', data_scope: 'real' },
      capabilities: { memory_learning_quality_trial: true }, segments: [], questions: [], documents: [],
    }, null, { localApi: api })
    const view = render(<MeetingView {...make('first')} />)
    view.rerender(<MeetingView {...make('second')} />)
    resolve({ state: 'failed', retry_token: 'b'.repeat(64), recipient_name: '旧服务' })
    expect(await screen.findByText(/已完成，本轮未关联记忆/)).toBeVisible()
    expect(screen.queryByText('重试本场学习')).toBeNull()
    expect(api).toHaveBeenCalledTimes(2)
  })

  it('刷新无结果时有反馈，重新学习须核对当前接口并勾选同意', async () => {
    vi.useFakeTimers()
    try {
      const preview = { state: 'unknown', restart_required: true, retry_token: 'a'.repeat(64),
        recipient_name: '合成服务', recipient_interface: 'https://example.invalid', uses_archive: false }
      const api = vi.fn().mockResolvedValueOnce(preview).mockResolvedValueOnce(preview)
        .mockResolvedValueOnce({ state: 'queued' })
      const props = buildMeetingViewProps({
        meeting: { id: 'example', title: '示例', state: 'ended', data_scope: 'real' },
        capabilities: { memory_learning_quality_trial: true }, segments: [], questions: [], documents: [],
      }, null, { localApi: api })
      await act(async () => { render(<MeetingView {...props} />) })
      await act(async () => { fireEvent.click(screen.getByText('刷新学习状态')) })
      expect(screen.getByText(/已刷新，状态未变/)).toBeVisible()
      expect(api.mock.calls[1][1]).toMatchObject({ fresh: true })
      fireEvent.click(screen.getByRole('button', { name: '重新学习' }))
      expect(screen.getByText(/example.invalid.*已授权的转写/)).toBeVisible()
      const submit = screen.getByRole('button', { name: '确认重新学习' })
      expect(submit).toBeDisabled()
      expect(api).toHaveBeenCalledTimes(2)
      fireEvent.click(screen.getByRole('checkbox', { name: /我同意向上述接口/ }))
      await act(async () => { fireEvent.click(submit) })
      expect(api.mock.calls[2]).toEqual(['/live/v2/meetings/example/memory-learning/retry',
        expect.objectContaining({ method: 'POST', body: { retry_token: preview.retry_token, confirm_resend: true } })])
      expect(screen.getByText(/已排队/)).toBeVisible()
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not repeat an unconfirmed learning submission and refreshes the current grant first', async () => {
    const api = vi.fn()
      .mockResolvedValueOnce({ state: 'failed', retry_token: 'c'.repeat(64), recipient_name: '合成服务', recipient_interface: 'https://second.invalid', uses_archive: false })
      .mockRejectedValueOnce(new Error('reply lost'))
      .mockResolvedValueOnce({ state: 'unauthorized' })
    const props = buildMeetingViewProps({
      meeting: { id: 'first', title: '示例', state: 'ended', data_scope: 'real' },
      capabilities: { memory_learning_quality_trial: true }, segments: [], questions: [], documents: [],
    }, null, { localApi: api })
    render(<MeetingView {...props} />)
    fireEvent.click(await screen.findByText('重试本场学习'))
    fireEvent.click(screen.getByRole('checkbox', { name: /我同意向上述接口/ }))
    fireEvent.click(screen.getByText('确认重试'))
    expect(await screen.findByText(/重试是否提交未确认/)).toBeVisible()
    expect(screen.queryByText('确认重试')).toBeNull()
    fireEvent.click(screen.getByText('刷新学习状态'))
    expect(await screen.findByText(/未获当前学习授权/)).toBeVisible()
    expect(screen.queryByText('重试本场学习')).toBeNull()
    expect(api.mock.calls.filter(([url]) => url.endsWith('/retry'))).toHaveLength(1)
  })

  it('keeps an existing summary readable after an interrupted update and never assumes a missing receipt', () => {
    const props = buildMeetingViewProps({
      meeting: { id: 'ended', title: '示例', state: 'ended', data_scope: 'real',
        summary: { state: 'completed', error: 'permission_revoked' },
        permissions: { model: true, search: false, auto_search: false } },
      capabilities: { model_enabled: false }, segments: [], questions: [], documents: [],
    }, null, { meetingTab: 'summary', summaryContent: '合成纪要正文' })
    render(<MeetingView {...props} />)
    expect(screen.getByText(/上次更新因授权变更而停止/)).toBeVisible()
    expect(screen.getByText('合成纪要正文')).toBeVisible()
    expect(screen.queryByText('重试生成纪要')).toBeNull()
    fireEvent.click(screen.getByText('设置文字模型'))
    expect(props.onOpenSettings).toHaveBeenCalledOnce()
    expect(props.onRegenerateSummary).not.toHaveBeenCalled()
  })

  it.each(['summary', 'files'] as const)('does not offer generation for a disabled or unconsented example on %s', (meetingTab) => {
    const example = (model: boolean, enabled: boolean): MeetingSnapshot => ({
      meeting: { id: 'demo', title: '示例体验会议', state: 'ended', data_scope: 'synthetic', mode: 'demo',
        summary: { state: 'local_only' }, permissions: { model, search: false, auto_search: false } },
      capabilities: { model_enabled: enabled }, segments: [], questions: [], documents: [],
    })
    const props = buildMeetingViewProps(example(false, true), null, { meetingTab })
    const view = render(<MeetingView {...props} />)
    expect(screen.getByText('示例会议未启用自动纪要')).toBeVisible()
    expect(screen.queryByText('重新生成')).toBeNull()
    view.rerender(<MeetingView {...props} snapshot={example(true, false)} />)
    expect(screen.queryByText('重新生成')).toBeNull()
    expect(props.onRegenerateSummary).not.toHaveBeenCalled()
    view.rerender(<MeetingView {...props} snapshot={example(true, true)} />)
    expect(screen.queryByText('重新生成')).toBeNull()
    const live = example(true, true)
    live.meeting = { ...live.meeting, mode: 'live',
      permissions: { model: true, model_recipient: a.recipient_id, search: false, auto_search: false } }
    live.capabilities = { model_enabled: true, model_consent: a }
    view.rerender(<MeetingView {...props} snapshot={live} />)
    fireEvent.click(screen.getByText('重新生成'))
    expect(props.onRegenerateSummary).toHaveBeenCalledWith(true)
  })

  it('offers renewed approval from an ended meeting while preserving its files', () => {
    const props = buildMeetingViewProps({
      meeting: { id: 'ended', title: '示例', state: 'ended', data_scope: 'real', created_at: 1,
        permissions: { model: false, model_recipient_changed: true, search: true, auto_search: true } },
      capabilities: { model_consent: b, model_enabled: true }, segments: [], questions: [], documents: [],
    }, null)
    render(<MeetingView {...props} />)
    fireEvent.click(screen.getByText('重新确认本场授权'))
    expect(props.onOpenPermissionsDialog).toHaveBeenCalledOnce()
  })
})

it('keeps the empty state distinct from a failed or pending meeting load', () => {
  const props = buildMeetingViewProps({
    meeting: { id: 'unused', title: '示例', state: 'ended', created_at: 1 },
    segments: [], questions: [], documents: [],
  }, null)
  render(<MeetingView {...props} snapshot={null} />)
  expect(screen.getByText('请选择一场会议')).toBeInTheDocument()
  expect(screen.queryByText('未能载入这场会议')).toBeNull()
})

describe('MeetingFilesPane business invariants', () => {
  it('shows manual 合成完整音频 button for legacy dual-track meeting and triggers POST callback', async () => {
    const onMergeAudio = vi.fn().mockResolvedValue(undefined)
    const onOpenFolder = vi.fn()
    const retry = vi.fn().mockResolvedValue(undefined)
    const meeting: MeetingRecord = {
      id: 'm-legacy',
      index_state: 'save_failed',
      title: '双轨历史会议',
      state: 'ended',
      recordings: [
        { id: 'r1', source: 'system', state: 'saved', duration_ms: 120000 },
        { id: 'r2', source: 'microphone', state: 'saved', duration_ms: 118000 },
      ],
    }

    render(
      <MeetingFilesPane
        meeting={meeting}
        isOwner={true}
        nativeAvailable={true}
        previewKind={null}
        previewTitle=""
        previewContent={null}
        previewLoading={false}
        onOpenFolder={onOpenFolder}
        onOpenPreview={vi.fn().mockResolvedValue(undefined)}
        onClosePreview={vi.fn()}
        onDownloadTranscript={vi.fn().mockResolvedValue(undefined)}
        onRetryArchive={retry}
        onRegenerateSummary={vi.fn().mockResolvedValue(undefined)}
        onMergeAudio={onMergeAudio}
        onOpenRecording={vi.fn()}
        onRetranscribeRecording={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
        onOpenSummaryFeedback={vi.fn()}
      />,
    )

    expect(screen.getByText(/会议索引未写入/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '重试保存' }))
    await waitFor(() => expect(retry).toHaveBeenCalledOnce())
    const mergeBtn = screen.getByRole('button', { name: '合成完整音频' })
    fireEvent.click(mergeBtn)
    await waitFor(() => expect(onMergeAudio).toHaveBeenCalledTimes(1))

    // Open folder works even before files exist
    fireEvent.click(screen.getByRole('button', { name: /打开文件夹/ }))
    expect(onOpenFolder).toHaveBeenCalledTimes(1)
  })
})

describe('SummaryRevisionDialog prefill, live diff, restore, save, and withdraw', () => {
  it('only offers withdrawal for existing legacy corrections alongside a current document', async () => {
    vi.useFakeTimers()
    try {
      const api = vi.fn().mockResolvedValueOnce({
        history_only: true, points: [],
        revisions: [{ section: 'topics', anchor: 'earlier', text: '早期修订。', revision: 3 }],
      }).mockResolvedValueOnce({ revision: 4, withdrawn: true })
      await act(async () => {
        render(<SummaryRevisionDialog open meetingId="m" api={api as never} onOpenChange={vi.fn()} onSaved={vi.fn()} />)
      })
      expect(screen.getByLabelText('修订内容')).toHaveAttribute('readonly')
      expect(screen.queryByRole('button', { name: '保存修订' })).toBeNull()
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: '撤回修订' })) })
      expect(api.mock.calls[1]?.[1]).toMatchObject({ method: 'DELETE', body: { expected_revision: 3 } })
    } finally {
      vi.useRealTimers()
    }
  })

  it.each(['only', 'selected', 'conflict'])('reviews only checked changes and preserves a draft: %s', async (mode) => {
    const version = 'c'.repeat(64)
    const listing = {
      points: [{ anchor: 'topic', section: 'topics', text: '讨论 LumiraX。', revision: 0 }],
      revisions: [],
      summary_version: version,
    }
    const preview = [
      { anchor: 'decision', section: 'decisions', preview_id: 'a', expected_revision: 0, before: '采用 LumiraX。', after: '采用 LuminaX。' },
      { anchor: 'action', section: 'actions', preview_id: 'b', expected_revision: 2, before: '核对 LumiraX。', after: '核对 LuminaX。' },
    ]
    const api = vi.fn(async (_path: string, opts?: { body: { preview_if_related?: boolean } }) => {
      if (!opts) return listing
      if (opts.body.preview_if_related) return { preview }
      if (mode === 'conflict') throw new Error('关联段落已变化，本次未保存。')
      return { revision: 1, archive_pending: true }
    })
    const onSaved = vi.fn()
    const onOpenChange = vi.fn()
    render(<SummaryRevisionDialog open meetingId="m" api={api as never} onOpenChange={onOpenChange} onSaved={onSaved} />)
    const corrected = '讨论 LuminaX。'
    fireEvent.change(await screen.findByLabelText('修订内容'), { target: { value: corrected } })
    fireEvent.click(screen.getByRole('button', { name: '保存修订' }))
    const boxes = await screen.findAllByRole('checkbox')
    expect(boxes).toHaveLength(2)
    expect(boxes[0]).not.toBeChecked()
    expect(boxes[1]).not.toBeChecked()
    expect(screen.getByRole('button', { name: /保存并同步/ })).toBeDisabled()
    expect(onSaved).not.toHaveBeenCalled()
    fireEvent.click(boxes[1])
    fireEvent.click(screen.getByRole('button', { name: mode === 'only' ? '只保存讨论要点' : '保存并同步 1 项' }))
    expect(api.mock.calls[2][1]?.body).toEqual({
      text: corrected, expected_revision: 0, summary_version: version,
      ...(mode === 'only' ? {} : { related: [{ anchor: 'action', expected_revision: 2, preview_id: 'b' }] }),
    })
    if (mode === 'conflict') {
      expect(await screen.findByRole('alert')).toHaveTextContent('未保存')
      expect(onSaved).not.toHaveBeenCalled()
      fireEvent.click(screen.getByRole('button', { name: '返回修改' }))
      expect(screen.getByLabelText('修订内容')).toHaveValue(corrected)
    } else {
      await waitFor(() => expect(onSaved).toHaveBeenCalledWith(true))
      expect(onOpenChange).toHaveBeenCalledWith(false)
    }
  })

  it('prefills original text, renders live diff, restores original, and saves PUT revision', async () => {
    const originalText = '要求补充千问4 Max、GPT-5.4测试。'
    const listing: SummaryRevisionsResponse = {
      summary_version: 'a'.repeat(64),
      points: [{ anchor: 'minutes-1', section: 'topics', text: originalText, revision: 0 }],
      revisions: [],
    }
    const calls: Array<{ path: string; opts?: unknown }> = []
    const api = vi.fn(async (path: string, opts?: unknown) => {
      calls.push({ path, opts })
      if (!opts) return listing
      return { anchor: 'minutes-1', revision: 1 }
    })
    const onSaved = vi.fn()
    const onOpenChange = vi.fn()

    render(
      <SummaryRevisionDialog
        open={true}
        onOpenChange={onOpenChange}
        meetingId="m-1207"
        api={api as never}
        onSaved={onSaved}
      />,
    )

    const textarea = await screen.findByLabelText('修订内容')
    expect(textarea).toHaveValue(originalText)
    expect(screen.getByText('未改动')).toBeInTheDocument()
    const saveBtn = screen.getByRole('button', { name: '保存修订' })
    expect(saveBtn).toBeDisabled()

    // Edit text -> live diff updates & save enables
    const edited = '要求补充千问4 Max、Claude 4.5测试。'
    fireEvent.change(textarea, { target: { value: edited } })
    expect(screen.getByText('已修改')).toBeInTheDocument()
    expect(saveBtn).toBeEnabled()

    // Restore original works
    const restoreBtn = screen.getByRole('button', { name: /恢复原文/ })
    fireEvent.click(restoreBtn)
    expect(textarea).toHaveValue(originalText)
    expect(saveBtn).toBeDisabled()

    // Edit again and save
    fireEvent.change(textarea, { target: { value: edited } })
    fireEvent.click(saveBtn)
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1))
    expect(calls.some((c) => c.path.includes('/summary-revisions/minutes-1'))).toBe(true)
  })
})

describe('generated titles stay literal across the rendered archive and reference views', () => {
  const title = '交付 **月度** 汇报（[一期]）'
  const previousTitle = '📌旧稿 **月度** 汇报（[一期]）'
  const supportingLink = '[公开说明](https://example.invalid/handbook)'
  const meeting: MeetingRecord = { id: 'local', title, state: 'ended',
    summary: { state: 'completed', has_result: true, visible_title: previousTitle } }
  const snapshot: MeetingSnapshot = {
    meeting, capabilities: {}, segments: [], questions: [], documents: [],
  }

  it.each([
    ['summary', null, previousTitle, '会议纪要'],
    ['files', 'summary', previousTitle, '会议纪要'],
    ['files', 'transcript', title, '全量转录'],
  ] as const)('preserves the generated heading and body Markdown on %s %s', (tab, kind, label, suffix) => {
    const content = '> 以下为本机合成稿。\r\n\r\n# ' + label + ' · ' + suffix + '\r\n\r\n' + supportingLink
    render(<MeetingView {...buildMeetingViewProps(snapshot, null, {
      meetingTab: tab, summaryContent: tab === 'summary' ? content : null,
      filePreviewKind: kind, filePreviewContent: kind ? content : null,
    })} />)
    expect(screen.getByRole('heading', { name: label + ' · ' + suffix })).toBeVisible()
    expect(screen.getByRole('link', { name: '公开说明' })).toHaveAttribute('href', 'https://example.invalid/handbook')
  })

  it('keeps the known title literal and the meeting jump intact in 全部资料', async () => {
    const questionTitle = '是否采用 **原有** 编号（[组别 A]）？'
    const content = '# ' + questionTitle + '\n\n引用《' + title + '》。' + supportingLink
    const jump = vi.fn()
    render(<MaterialsView meetings={[meeting]} materials={[{ id: 'doc-1',
      meeting_id: 'local', question_id: 'q-1', title: questionTitle, state: 'saved',
    }]} searchQuery="" fetchArtifact={vi.fn().mockResolvedValue({ content })} onOpenInMeeting={jump} />)
    expect(await screen.findByRole('heading', { name: questionTitle, level: 1 })).toBeVisible()
    expect(screen.getByText('引用《' + title + '》。', { exact: false })).toBeVisible()
    expect(screen.getByRole('link', { name: '公开说明' })).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '在会议中打开' }))
    expect(jump).toHaveBeenCalledWith('local', 'q-1')
    fireEvent.click(screen.getByRole('button', { name: '查看 Markdown' }))
    expect(screen.queryByRole('link', { name: '公开说明' })).toBeNull()
    expect(screen.getByText(supportingLink, { exact: false, selector: 'pre' })).toBeVisible()
  })

  it('keeps a matched source title and normal link in the rendered dossier answer', () => {
    const sourceTitle = '标准 **条文**（第 [A] 篇）'
    const q: QuestionRecord = { id: 'q-literal', meeting_id: 'local', generation: 1,
      version: 1, title: '以何为准？', state: 'completed',
      result: { evidence_status: 'supported', answer: '详见《' + sourceTitle + '》。' + supportingLink,
        sources: [{ id: 's1', title: sourceTitle, url: 'https://example.invalid/spec' }] },
    }
    const actual = { ...snapshot, questions: [q] }
    render(<MeetingView {...buildMeetingViewProps(actual, null, {
      selectedQuestionId: q.id, evidenceCurrent: () => true, authGeneration: 1, localApi: vi.fn(),
    })} />)
    expect(screen.getByText('详见《' + sourceTitle + '》。', { exact: false })).toBeVisible()
    expect(screen.getByRole('link', { name: '公开说明' })).toBeVisible()
  })
})

describe('P0 backend contract regressions (nested result, delete confirmation, revised summary withdraw)', () => {
  it('renders nested question.result brief, answer, claims, sources, and error_details in DossierPane', () => {
    const q: QuestionRecord = {
      id: 'q-nested', meeting_id: 'm-nested', generation: 2,
      version: 2,
      title: '验收口径按工单还是请求数？',
      state: 'completed',
      artifact_id: 'doc-1',
      result: {
        evidence_status: 'supported',
        brief: {
          short_answer: '按唯一工单编号统计，同一工单多次重试计为一单。',
          key_points: [{ text: '见《试点验收方案》§3.2' }],
        },
        answer: '正式口径以唯一工单编号作为分母。',
        claims: [{ text: '唯一工单口径', source_id: 's1', quote: '以唯一工单编号作为统计单位' }],
        sources: [{ id: 's1', title: '试点验收方案 v2.4', url: 'https://example.com/spec' }],
      },
      memory_used: [{ id: 'mem-1', subject: '试点验收', key: '分母口径', text: '按唯一工单计' }],
    }

    render(
      <DossierPane
        question={q}
        evidenceContext={{ meetingId: 'm-nested', segments: [], api: vi.fn(), page: { revision_epoch: 0 },
          authGeneration: 1, available: true, current: () => true, revealTranscript: vi.fn() }}
        document={null}
        detailTab="answer"
        showBackButton={false}
        effectiveTheme="light"
        serverOffsetMs={0}
        nowMs={Date.now()}
        onBack={vi.fn()}
        onDetailTabChange={vi.fn()}
        onQuestionAction={vi.fn().mockResolvedValue(undefined)}
        onEditQuestion={vi.fn()}
        onSetPublicQuery={vi.fn()}
        onMemoryEntryAction={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    expect(screen.getByText(/按唯一工单编号统计/)).toBeInTheDocument()
    expect(screen.getByText(/正式口径以唯一工单编号作为分母/)).toBeInTheDocument()
    expect(screen.getByText(/以唯一工单编号作为统计单位/)).toBeInTheDocument()
    expect(screen.getByText('有来源支持')).toBeInTheDocument()
  })

  it('DeleteMeetingDialog sends meeting id as confirmation and displays real deletion counts', async () => {
    const meeting: MeetingRecord = { id: 'wb-del-123', title: '待删除会议', state: 'ended' }
    const fetchDeletionPreview = vi.fn().mockResolvedValue({
      id: 'wb-del-123',
      file_count: 5,
      question_count: 2,
      segment_count: 14,
      audio_busy: false,
    })
    const onDelete = vi.fn().mockResolvedValue(undefined)

    render(
      <DeleteMeetingDialog
        open={true}
        onOpenChange={vi.fn()}
        meeting={meeting}
        fetchDeletionPreview={fetchDeletionPreview}
        onDelete={onDelete}
      />,
    )

    expect(await screen.findByText(/14 条转写.*2 个查证问题.*5 份/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '删除会议及全部文件' }))
    await waitFor(() => expect(onDelete).toHaveBeenCalledWith('wb-del-123', 'wb-del-123'))
  })

  it('SummaryRevisionDialog lists already-revised anchors so user can edit or withdraw them', async () => {
    const listing: SummaryRevisionsResponse = {
      summary_version: 'b'.repeat(64),
      points: [],
      revisions: [
        {
          anchor: 'minutes-abcdef1234567890abcdef12',
          revision: 1,
          section: 'topics',
          text: '已修订后的讨论要点',
          current_basis: true,
        },
      ],
    }
    const api = vi.fn(async (_path: string, opts?: { method?: string }) => {
      if (!opts) return listing
      return { withdrawn: true }
    })
    const onSaved = vi.fn()

    render(
      <SummaryRevisionDialog
        open={true}
        onOpenChange={vi.fn()}
        meetingId="m-rev"
        api={api as never}
        onSaved={onSaved}
      />,
    )

    const textarea = await screen.findByLabelText('修订内容')
    expect(textarea).toHaveValue('已修订后的讨论要点')
    fireEvent.click(screen.getByRole('button', { name: '撤回修订' }))
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1))
  })

  it('renders Qwen3-ASR lifecycle states and saves pure-local provider switches cleanly', async () => {
    const baseSettings: ServiceSettingsResponse = {
      revision: 1,
      editable: true,
      speech: {
        live_provider: 'apple_local',
        file_provider: 'apple_local',
        fallback_to_apple: true,
        providers: { dashscope: {}, deepseek: {} },
        verification: { dashscope: {}, deepseek: {} },
      },
    }
    const downloadingNative: NativeState = {
      ready: true,
      modelState: 'installed',
      fileModelState: 'installed',
      qwenModel: {
        status: 'downloading',
        supportedArchitecture: true,
        downloadedBytes: 1233928251,
        totalBytes: 2467856503,
        speedBytesPerSec: 41943040,
        activeSourceLabel: '国内加速镜像',
      },
    }

    const savedBodies: Array<Record<string, unknown>> = []
    const api = vi.fn(async (_path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
      if (opts?.method === 'PUT' && opts.body) {
        savedBodies.push(opts.body)
        return {
          ...baseSettings,
          revision: 2,
          speech: {
            ...baseSettings.speech,
            live_provider: String(opts.body.live_provider),
            file_provider: String(opts.body.file_provider),
          },
        }
      }
      return baseSettings
    })

    const { rerender } = render(
      <AudioSettingsTab
        api={api as never}
        settings={baseSettings}
        isOwner={true}
        nativeAvailable={true}
        nativeState={downloadingNative}
        onSettingsUpdated={vi.fn()}
        onReload={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    expect(screen.getByText('Qwen3-ASR')).toBeInTheDocument()
    expect(screen.getByText(/1\.23 GB \/ 2\.47 GB \(50%\).*40\.0 MB\/s.*国内加速镜像/)).toBeInTheDocument()

    const installedNative: NativeState = {
      ...downloadingNative,
      qwenModel: {
        status: 'installed',
        supportedArchitecture: true,
        downloadedBytes: 2467856503,
        totalBytes: 2467856503,
        probe: {
          status: 'passed',
          elapsedMS: 474,
          peakMemoryMB: 3490,
          text: '真实交互语音转写完整识别',
        },
      },
    }

    rerender(
      <AudioSettingsTab
        api={api as never}
        settings={baseSettings}
        isOwner={true}
        nativeAvailable={true}
        nativeState={installedNative}
        onSettingsUpdated={vi.fn()}
        onReload={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    expect(screen.getByText(/自检通过 · 474 ms · 峰值 3490 MB/)).toBeInTheDocument()
    const liveSelect = screen.getByLabelText('实时会议') as HTMLSelectElement
    fireEvent.change(liveSelect, { target: { value: 'qwen_local' } })
    fireEvent.click(screen.getByRole('button', { name: '保存并使用' }))

    await waitFor(() => expect(savedBodies.length).toBe(1))
    expect(savedBodies[0].live_provider).toBe('qwen_local')
    expect('provider' in savedBodies[0]).toBe(false)
  })

  it('renders dual-pass pending_refinement, disputed segments, and PR #43 local failure diagnostics', () => {
    render(
      <TranscriptPane
        meeting={{ id: 'm1', title: '评审会', state: 'active' }}
        effectiveTheme="light"
        segments={[
          {
            id: 's1',
            segment_id: 's1',
            revision: 1,
            source: 'microphone',
            text: '我们先看海若大模型推理吞吐指标。',
            asr_state: 'pending_refinement',
          },
          {
            id: 's2',
            segment_id: 's2',
            revision: 2,
            source: 'system',
            text: '吞吐按每秒 token 计。',
            transcript_disputed: true,
          },
        ]}
        questions={[]}
        hasMoreOlder={false}
        showingOlderPage={false}
        loadingOlder={false}
        followLatest={true}
        focusedSegmentId={null}
        selectedQuestionId={null}
        isListening={true}
        onFollowLatestChange={vi.fn()}
        onLoadOlder={vi.fn()}
        onReturnToLatest={vi.fn()}
        onInspectSegment={vi.fn()}
        onSelectQuestion={vi.fn()}
        onAddUtterance={vi.fn().mockResolvedValue(undefined)}
        onOpenQuestionFromComposer={vi.fn()}
      />,
    )

    expect(screen.getByText('精修中')).toBeInTheDocument()
    expect(screen.getByText('转写有分歧 · 查看依据')).toBeInTheDocument()

    render(
      <DossierPane
        question={{
          id: 'q-stale',
          version: 3,
          title: '推理延迟上限是多少？',
          state: 'failed',
          stage: 'context_invalid',
          error_details: {
            label: '发言依据已更正',
            message: '查证期间相关原话连续更新，已停止自动重查。',
            suggestion: '确认最新转写稳定后，可手动重试此问题。',
          },
        }}
        document={null}
        detailTab="answer"
        showBackButton={false}
        effectiveTheme="light"
        serverOffsetMs={0}
        nowMs={Date.now()}
        onBack={vi.fn()}
        onDetailTabChange={vi.fn()}
        onQuestionAction={vi.fn().mockResolvedValue(undefined)}
        onEditQuestion={vi.fn()}
        onSetPublicQuery={vi.fn()}
        onMemoryEntryAction={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    expect(screen.getByText('发言依据已更正')).toBeInTheDocument()
    expect(screen.getByText('查证期间相关原话连续更新，已停止自动重查。')).toBeInTheDocument()
  })
})

describe('Audio-file import startup race fence and MeetingView lifecycle parity', () => {
  it('只在当前会议收听时提示实时分人降级，并保持录音可用', () => {
    const snapshot: MeetingSnapshot = {
      meeting: { id: 'live-speaker', title: '合成收听', state: 'active', input_kind: 'live' },
      segments: [], questions: [], documents: [], capabilities: { model_enabled: true },
    }
    const liveWarning = '实时分人暂不可用，录音和转写继续。'
    const native = { ready: true, meetingId: 'live-speaker', captureState: 'listening', speakerMemory: { liveWarning } }
    const props = buildMeetingViewProps(snapshot, native)
    const { rerender } = render(<MeetingView {...props} />)
    expect(screen.getByText(liveWarning)).toHaveAttribute('role', 'status')
    expect(screen.queryByText(/录音失败/)).toBeNull()
    rerender(<MeetingView {...props} nativeState={{ ...native, meetingId: 'another' }} />)
    expect(screen.queryByText(liveWarning)).toBeNull()
    rerender(<MeetingView {...props} nativeState={{ ...native, captureState: 'stopped' }} />)
    expect(screen.queryByText(liveWarning)).toBeNull()
  })

  it('renders localized processing progress, 停止导入 controls, and zero raw English states or 开始收听', () => {
    const onStopListening = vi.fn()
    const snapshot: MeetingSnapshot = {
      meeting: {
        id: 'wb-import-active',
        title: '季度技术复盘录音',
        state: 'active',
        data_scope: 'real',
        input_kind: 'audio_file',
        created_at: 1_765_000_000,
        audio_import: {
          import_id: 'imp-1',
          file_name: 'review-session.m4a',
          state: 'processing',
          provider: 'qwen_local',
          processed_ms: 90_000,
          duration_ms: 180_000,
        },
      },
      segments: [],
      questions: [],
      documents: [],
      capabilities: { model_enabled: true },
    }
    const nativeState: NativeState = {
      ready: true,
      captureState: 'importing',
      meetingId: 'wb-import-active',
      inputKind: 'audio_file',
    }

    const { container } = render(
      <MeetingView {...buildMeetingViewProps(snapshot, nativeState, { onStopListening })} />,
    )

    expect(screen.getByText(/音频导入：review-session\.m4a · 正在转写/)).toBeInTheDocument()
    expect(screen.getByText('01:30 / 03:00（50%）')).toBeInTheDocument()
    expect(screen.getByText('选定的音频文件')).toBeInTheDocument()
    expect(screen.getByText('Qwen3-ASR')).toBeInTheDocument()
    expect(screen.getByText('正在识别音频，转写结果会逐段出现在这里。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /开始收听/ })).not.toBeInTheDocument()
    expect(container.textContent).not.toContain('processing')

    const stopButtons = screen.getAllByRole('button', { name: '停止导入' })
    expect(stopButtons).toHaveLength(1)
    fireEvent.click(stopButtons[0])
    expect(onStopListening).toHaveBeenCalledTimes(1)
  })

  it('surfaces pre-registration native import failure on an unbound audio_file meeting', () => {
    const onRestartImport = vi.fn()
    const snapshot: MeetingSnapshot = {
      meeting: {
        id: 'wb-import-unregistered',
        title: '未启动导入会议',
        state: 'active',
        data_scope: 'real',
        input_kind: 'audio_file',
        created_at: 1_765_000_000,
      },
      segments: [],
      questions: [],
      documents: [],
      capabilities: { model_enabled: true },
    }
    const nativeState: NativeState = {
      ready: true,
      captureState: 'error',
      captureFinish: 'failed',
      captureFinishMeetingId: 'wb-import-unregistered',
      audioFileError: '会议已切换，请重新导入。',
      status: '导入失败：会议已切换，请重新导入。',
    }

    render(
      <MeetingView {...buildMeetingViewProps(snapshot, nativeState, { onRestartImport })} />,
    )

    expect(screen.getByText('会议已切换，请重新导入。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /开始收听/ })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '重新选择音频' }))
    expect(onRestartImport).toHaveBeenCalledTimes(1)
  })

  it('computes cloud breakpoint resume eligibility for dashscope while keeping qwen_local non-resumable', () => {
    const onContinueImport = vi.fn()
    const cloudFailedSnapshot: MeetingSnapshot = {
      meeting: {
        id: 'wb-cloud-failed',
        title: '云端断点续传测试',
        state: 'active',
        data_scope: 'real',
        input_kind: 'audio_file',
        created_at: 1_765_000_000,
        recordings: [
          {
            id: 'imp-cloud:file',
            epoch: 'imp-cloud',
            source: 'file',
            state: 'saved',
            duration_ms: 300_000,
          },
        ],
        audio_import: {
          import_id: 'imp-cloud',
          file_name: 'cloud-meeting.m4a',
          state: 'failed',
          provider: 'dashscope',
          processed_ms: 75_000,
          failed_at_ms: 75_000,
          duration_ms: 300_000,
          error: '语音服务响应超时',
        },
      },
      segments: [],
      questions: [],
      documents: [],
      capabilities: { model_enabled: true },
    }

    const { rerender, container } = render(
      <MeetingView {...buildMeetingViewProps(cloudFailedSnapshot, null, { onContinueImport })} />,
    )

    expect(screen.getByText(/音频导入：cloud-meeting\.m4a · 导入失败/)).toBeInTheDocument()
    expect(container.textContent).not.toContain('failed')
    const resumeBtn = screen.getByRole('button', { name: '继续导入（从 01:15）' })
    fireEvent.click(resumeBtn)
    expect(onContinueImport).toHaveBeenCalledTimes(1)

    const localFailedSnapshot: MeetingSnapshot = {
      ...cloudFailedSnapshot,
      meeting: {
        ...cloudFailedSnapshot.meeting,
        audio_import: {
          ...cloudFailedSnapshot.meeting.audio_import,
          provider: 'qwen_local',
        },
      },
    }
    rerender(
      <MeetingView {...buildMeetingViewProps(localFailedSnapshot, null, { onContinueImport })} />,
    )
    expect(screen.queryByRole('button', { name: /继续导入/ })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '重新选择音频' })).toBeInTheDocument()
  })

  it('commits #meeting-select.value synchronously before postNative(importAudioFile) fires', async () => {
    const previousHash = window.location.hash
    const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__
    const previousNative = window.__ZSJH_NATIVE__
    const previousWebkit = window.webkit
    const originalFetch = globalThis.fetch

    window.location.hash = '#meetings'
    window.__ZSJH_WORKBENCH_ACCESS__ = 'test-owner-token'
    window.__ZSJH_NATIVE__ = {
      ready: true,
      captureState: 'idle',
      modelState: 'installed',
      fileModelState: 'installed',
      canImport: true,
      speechLiveProvider: 'apple_local',
      speechFileProvider: 'apple_local',
      audioFile: {
        id: 'native-file-42',
        name: 'architecture-review.m4a',
        durationMS: 240_000,
        bytes: 4_194_304,
        digest: 'c'.repeat(64),
      },
    }

    const postedMessages: Array<{ msg: Record<string, unknown>; selectValueAtPost: string }> = []
    window.webkit = {
      messageHandlers: {
        workbench: {
          postMessage: (msg: Record<string, unknown>) => {
            const selectEl = document.getElementById('meeting-select') as HTMLSelectElement | null
            postedMessages.push({
              msg,
              selectValueAtPost: selectEl?.value ?? '<missing>',
            })
          },
        },
      },
    }

    let createdMeeting: MeetingRecord | null = null
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString()
      const jsonResponse = (payload: unknown) =>
        new Response(JSON.stringify(payload), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      if (url.endsWith('/live/v2/meetings') && init?.method === 'POST') {
        expect(JSON.parse(String(init.body)).audio_digest).toBe('c'.repeat(64))
        createdMeeting = {
          id: 'wb-sync-import-1',
          title: 'architecture-review',
          state: 'active',
          data_scope: 'real',
          input_kind: 'audio_file',
          created_at: 1_765_000_000,
        }
        return jsonResponse(createdMeeting)
      }
      if (url.includes('/live/v2/home')) {
        return jsonResponse({
          server_time: 1_765_000_000,
          member: { id: 'owner-1', role: 'owner' },
          meetings: createdMeeting ? [createdMeeting] : [],
          materials: [],
        })
      }
      if (url.includes('/live/v2/settings')) {
        return jsonResponse({
          revision: 1,
          editable: true,
          speech: {
            live_provider: 'apple_local',
            file_provider: 'apple_local',
            fallback_to_apple: true,
          },
        })
      }
      if (url.includes('/live/v2/meetings/wb-sync-import-1/snapshot')) {
        return jsonResponse({
          server_time: 1_765_000_001,
          meeting: createdMeeting ?? {
            id: 'wb-sync-import-1',
            title: 'architecture-review',
            state: 'active',
            input_kind: 'audio_file',
          },
          segments: [],
          questions: [],
          documents: [],
          capabilities: { model_enabled: true },
        })
      }
      return jsonResponse({})
    }) as typeof fetch

    try {
      const { unmount } = render(<App />)

      await waitFor(() => {
        expect(document.getElementById('meeting-select')).not.toBeNull()
      })
      expect((document.getElementById('meeting-select') as HTMLSelectElement).value).toBe('')

      const importTriggers = await screen.findAllByRole('button', { name: /导入音频/ })
      fireEvent.click(importTriggers[0])

      const submitBtn = await screen.findByRole('button', { name: '导入并转写' })
      expect(submitBtn).toBeDisabled()
      expect(screen.queryByText('architecture-review.m4a')).not.toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: '选择音频' }))
      const requestId = postedMessages.find(({ msg }) => msg.action === 'chooseAudioFile')?.msg.requestId
      expect(requestId).toEqual(expect.any(String))
      fireEvent(window, new CustomEvent('zsjh-native-state', {
        detail: { ...window.__ZSJH_NATIVE__, audioSelectionRequestId: requestId },
      }))
      expect(submitBtn).toBeEnabled()
      fireEvent.click(submitBtn)

      await waitFor(() => {
        expect(postedMessages.some((entry) => entry.msg.action === 'importAudioFile')).toBe(true)
      })
      const importCall = postedMessages.find((entry) => entry.msg.action === 'importAudioFile')!
      expect(importCall.msg.meetingId).toBe('wb-sync-import-1')
      expect(importCall.msg.fileId).toBe('native-file-42')
      expect(importCall.msg.expectedSpeechProvider).toBe('apple_local')
      expect(importCall.msg.expectedSpeechRevision).toBe(1)
      expect(importCall.selectValueAtPost).toBe('wb-sync-import-1')
      expect(postedMessages.some(({ msg }) => msg.action === 'discardAudioSelection')).toBe(false)

      unmount()
    } finally {
      globalThis.fetch = originalFetch
      window.location.hash = previousHash
      window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
      window.__ZSJH_NATIVE__ = previousNative
      window.webkit = previousWebkit
    }
  })
})

describe('Read-only browsing of ended meetings during active capture', () => {
  const meetings: MeetingRecord[] = [
    { id: 'm-live-1', title: '产品周例会', state: 'active', created_at: 1_765_000_000 },
    { id: 'm-live-2', title: '临时并行会议', state: 'active', created_at: 1_765_000_100 },
    { id: 'm-ended-1', title: '上周架构评审', state: 'ended', created_at: 1_764_900_000 },
  ]
  const liveNativeState: NativeState = {
    ready: true,
    captureState: 'listening',
    meetingId: 'm-live-1',
    status: '正在录音',
    backgroundRecording: {
      meetingId: 'm-live-1',
      captureState: 'listening',
      status: '正在录音',
      elapsed: '12:34',
    },
  }

  it('allows zero-pause navigation to ended meetings while still guarding switches to another active meeting', () => {
    expect(
      shouldPromptSwitchMeeting({
        nextRoute: 'meeting',
        targetMeetingId: 'm-ended-1',
        nativeState: liveNativeState,
        meetings,
      }),
    ).toBe(false)

    expect(
      shouldPromptSwitchMeeting({
        nextRoute: 'meeting',
        targetMeetingId: 'm-live-2',
        nativeState: liveNativeState,
        meetings,
      }),
    ).toBe(true)

    expect(
      shouldPromptSwitchMeeting({
        nextRoute: 'meeting',
        targetMeetingId: 'm-live-1',
        nativeState: liveNativeState,
        meetings,
      }),
    ).toBe(false)
  })

  it('shows background live status banner on viewed ended meeting without leaking live stop/end controls or duplicating sidebar cards', () => {
    const bgInfo = resolveBackgroundLiveMeeting({
      meetings,
      nativeState: liveNativeState,
      viewedMeetingId: 'm-ended-1',
    })
    expect(bgInfo).toEqual({
      id: 'm-live-1',
      title: '产品周例会',
      elapsed: '12:34',
      captureState: 'listening',
    })

    const onReturn = vi.fn()
    render(
      <MeetingView
        snapshot={{
          meeting: meetings[2],
          segments: [],
          questions: [],
          documents: [],
        }}
        loading={false}
        isOwner={true}
        nativeAvailable={true}
        nativeState={liveNativeState}
        backgroundLiveMeeting={bgInfo}
        onReturnToLiveMeeting={onReturn}
        layout="b"
        effectiveTheme="light"
        serverOffsetMs={0}
        nowMs={1_765_000_800_000}
        meetingTab="summary"
        detailTab="answer"
        queueFilter="all"
        selectedQuestionId={null}
        summaryContent="# 历史纪要正文"
        summaryLoading={false}
        filePreviewKind={null}
        filePreviewContent={null}
        filePreviewLoading={false}
        segments={[]}
        hasMoreOlder={false}
        showingOlderPage={false}
        loadingOlder={false}
        followLatest={true}
        focusedSegmentId={null}
        fullSearchOpen={false}
        searchQuery=""
        searchFilter="all"
        searchResult={null}
        searchLoading={false}
        syncStatus="已同步"
        onMeetingTabChange={vi.fn()}
        onDetailTabChange={vi.fn()}
        onQueueFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onFollowLatestChange={vi.fn()}
        onLoadOlderSegments={vi.fn()}
        onReturnToLatestSegments={vi.fn()}
        onInspectSegment={vi.fn()}
        onLocateSegment={vi.fn()}
        onAddUtterance={vi.fn().mockResolvedValue(undefined)}
        onOpenQuestionDialog={vi.fn()}
        onOpenPublicQueryDialog={vi.fn()}
        onQuestionAction={vi.fn().mockResolvedValue(undefined)}
        onMemoryEntryAction={vi.fn().mockResolvedValue(undefined)}
        onStartListening={vi.fn()}
        onStopListening={vi.fn()}
        onToggleResearchAutomation={vi.fn().mockResolvedValue(undefined)}
        onRetryCoordinator={vi.fn().mockResolvedValue(undefined)}
        onDetectionTaskAction={vi.fn().mockResolvedValue(undefined)}
        onRunDemo={vi.fn().mockResolvedValue(undefined)}
        onRevokeSpeech={vi.fn().mockResolvedValue(undefined)}
        onOpenPermissionsDialog={vi.fn()}
        onOpenMeetingInfoDialog={vi.fn()}
        onOpenActivityDialog={vi.fn()}
        onOpenEndMeetingDialog={vi.fn()}
        onOpenSummaryRevisionDialog={vi.fn()}
        onOpenSummaryFeedbackDialog={vi.fn()}
        onOpenMeetingFolder={vi.fn()}
        onOpenAudioSettings={vi.fn()}
        onOpenSettings={vi.fn()}
        onOpenFilePreview={vi.fn().mockResolvedValue(undefined)}
        onCloseFilePreview={vi.fn()}
        onDownloadTranscript={vi.fn().mockResolvedValue(undefined)}
        onRetryArchive={vi.fn().mockResolvedValue(undefined)}
        onRegenerateSummary={vi.fn().mockResolvedValue(undefined)}
        onMergeAudio={vi.fn().mockResolvedValue(undefined)}
        onOpenRecording={vi.fn()}
        onRetranscribeRecording={vi.fn()}
        onContinueImport={vi.fn()}
        onRestartImport={vi.fn()}
        onSearchFilterChange={vi.fn()}
        onLoadMoreSearch={vi.fn()}
        onCloseFullSearch={vi.fn()}
      />,
    )

    expect(screen.getByText(/「产品周例会」正在后台持续收听/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /暂停收听/ })).toBeNull()
    expect(screen.queryByRole('button', { name: '结束会议' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '返回进行中会议' }))
    expect(onReturn).toHaveBeenCalledWith('m-live-1')

    const onNav = vi.fn()
    render(
      <Sidebar
        collapsed={false}
        onToggleCollapsed={vi.fn()}
        route="meeting"
        activeMeetingId="m-ended-1"
        isOwner={true}
        appVersion="0.2.3 build 72"
        meetings={meetings}
        recentIds={['m-ended-1']}
        nativeState={liveNativeState}
        serverOffsetMs={0}
        nowMs={1_765_000_800_000}
        onNavigate={onNav}
        onOpenNewMeeting={vi.fn()}
        onOpenImportAudio={vi.fn()}
      />,
    )

    expect(screen.getByText('当前会议')).toBeInTheDocument()
    expect(screen.queryByText('后台录音')).toBeNull()
  })
})
