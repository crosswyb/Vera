import { describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { App } from '../App'
import { MeetingView } from '../components/meeting/MeetingView'
import { MeetingLearning } from '../components/meeting/MeetingLearning'
import { MeetingFilesPane } from '../components/meeting/MeetingFilesPane'
import { Sidebar } from '../components/layout/Sidebar'
import { DossierPane } from '../components/meeting/DossierPane'
import { TranscriptPane } from '../components/meeting/TranscriptPane'
import { AudioSettingsTab, parseCustomHotwordInput } from '../components/settings/AudioSettingsTab'
import { ApiError } from '../lib/api'
import { BusinessMemoryConfirmDialog } from '../components/dialogs/BusinessMemoryConfirmDialog'
import { MemorySettingsTab } from '../components/settings/MemorySettingsTab'
import { FeishuSettingsTab } from '../components/settings/FeishuSettingsTab'
import { GeneralSettingsTab } from '../components/settings/GeneralSettingsTab'
import { AiSettingsTab } from '../components/settings/AiSettingsTab'
import { SettingsView } from '../components/settings/SettingsView'
import { SummaryRevisionDialog, TranscriptSourceDialog } from '../components/dialogs/ContentDialogs'
import { VeraChatView } from '../components/views/VeraChatView'
import { MaterialsView } from '../components/views/MaterialsView'
import { DeleteMeetingDialog, SpeechConsentDialog, StartMeetingDialog, ImportAudioDialog, PermissionsDialog } from '../components/dialogs/MeetingDialogs'
import { computeSpeechUploadScope } from '../lib/speechConsent'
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

function buildMeetingViewProps(
  snapshot: MeetingSnapshot,
  nativeState: NativeState | null,
  overrides: Partial<React.ComponentProps<typeof MeetingView>> = {},
): React.ComponentProps<typeof MeetingView> {
  return {
    snapshot,
    loading: false,
    isOwner: true,
    nativeAvailable: true,
    nativeState,
    liveSpeechProvider: 'apple_local',
    fileSpeechProvider: 'qwen_local',
    layout: 'a',
    effectiveTheme: 'light',
    serverOffsetMs: 0,
    nowMs: 1_765_000_000_000,
    meetingTab: 'transcript',
    detailTab: 'answer',
    queueFilter: 'all',
    selectedQuestionId: null,
    summaryContent: null,
    summaryLoading: false,
    filePreviewKind: null,
    filePreviewContent: null,
    filePreviewLoading: false,
    segments: snapshot.segments,
    hasMoreOlder: false,
    showingOlderPage: false,
    loadingOlder: false,
    followLatest: true,
    focusedSegmentId: null,
    fullSearchOpen: false,
    searchQuery: '',
    searchFilter: 'all',
    searchResult: null,
    searchLoading: false,
    syncStatus: '已同步',
    onMeetingTabChange: vi.fn(),
    onDetailTabChange: vi.fn(),
    onQueueFilterChange: vi.fn(),
    onSelectQuestion: vi.fn(),
    onFollowLatestChange: vi.fn(),
    onLoadOlderSegments: vi.fn(),
    onReturnToLatestSegments: vi.fn(),
    onInspectSegment: vi.fn(),
    onLocateSegment: vi.fn(),
    onAddUtterance: vi.fn().mockResolvedValue(undefined),
    onOpenQuestionDialog: vi.fn(),
    onOpenPublicQueryDialog: vi.fn(),
    onQuestionAction: vi.fn().mockResolvedValue(undefined),
    onMemoryEntryAction: vi.fn().mockResolvedValue(undefined),
    onStartListening: vi.fn(),
    onStopListening: vi.fn(),
    onToggleResearchAutomation: vi.fn().mockResolvedValue(undefined),
    onRetryCoordinator: vi.fn().mockResolvedValue(undefined),
    onDetectionTaskAction: vi.fn().mockResolvedValue(undefined),
    onRunDemo: vi.fn().mockResolvedValue(undefined),
    onRevokeSpeech: vi.fn().mockResolvedValue(undefined),
    onOpenPermissionsDialog: vi.fn(),
    onOpenMeetingInfoDialog: vi.fn(),
    onOpenActivityDialog: vi.fn(),
    onOpenEndMeetingDialog: vi.fn(),
    onOpenSummaryRevisionDialog: vi.fn(),
    onOpenSummaryFeedbackDialog: vi.fn(),
    onOpenMeetingFolder: vi.fn(),
    onOpenAudioSettings: vi.fn(),
    onOpenSettings: vi.fn(),
    onOpenFilePreview: vi.fn().mockResolvedValue(undefined),
    onCloseFilePreview: vi.fn(),
    onDownloadTranscript: vi.fn().mockResolvedValue(undefined),
    onRetryArchive: vi.fn().mockResolvedValue(undefined),
    onRegenerateSummary: vi.fn().mockResolvedValue(undefined),
    onMergeAudio: vi.fn().mockResolvedValue(undefined),
    onOpenRecording: vi.fn(),
    onRetranscribeRecording: vi.fn(),
    onContinueImport: vi.fn(),
    onRestartImport: vi.fn(),
    onSearchFilterChange: vi.fn(),
    onLoadMoreSearch: vi.fn(),
    onCloseFullSearch: vi.fn(),
    ...overrides,
  }
}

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

  it('guides first-time users to their chosen service and distinguishes extracts from originals', () => {
    const change = vi.fn()
    render(<SettingsView api={vi.fn()} settings={baseSettings} activeTab="start" isOwner
      nativeAvailable={false} nativeState={null} effectiveTheme="light" themePreference="system"
      layoutPreference="a" densityPreference="comfortable" storageRefreshSeq={0}
      onTabChange={change} onSettingsUpdated={vi.fn()} onReloadSettings={vi.fn()}
      onThemePreferenceChange={vi.fn()} onLayoutPreferenceChange={vi.fn()} onDensityPreferenceChange={vi.fn()}
      onOpenTranscriptSource={vi.fn()} onOpenSummaryRevision={vi.fn()} />)
    const guide = screen.getByRole('button', {name: /为查证结果查找网页来源/})
    expect(guide).toHaveTextContent('选择联网搜索服务商')
    expect(guide).toHaveTextContent('原文或摘录')
    expect(guide).not.toHaveTextContent('DeepSeek Search 或 Tavily')
    fireEvent.click(guide)
    expect(change).toHaveBeenCalledWith('ai')
  })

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
      search_addresses: { exa: 'https://gateway.invalid/Team-B', firecrawl: 'http://localhost:3002/v1' },
    })
    expect(key().placeholder).toBe('留空保留密钥')
    fireEvent.change(key(), { target: { value: 'synthetic-keenable-draft' } })
    select('exa')
    expect(url()).toHaveValue('https://gateway.invalid/Team-B')
    expect(key()).toHaveValue('')
    expect(key().placeholder).toBe('填写搜索服务密钥')
    select('jina')
    expect(url()).toHaveValue('https://gateway.invalid/Team-B')
    expect(screen.getByText('检索词接收地址：https://gateway.invalid/Team-B')).toBeVisible()
    select('firecrawl')
    expect(url()).toHaveValue('http://localhost:3002/v1')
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
    fireEvent.click(screen.getByText('创建会议'))
    await waitFor(() => expect(onCreate).toHaveBeenCalledWith(expect.objectContaining({
      modelRecipient: b.recipient_id, allowResearch: true,
    })))
  })

  it('resets upload consent and automatic title when the selected audio changes', async () => {
    const props = { open: true, onOpenChange: vi.fn(), onImport: vi.fn(), nativeAvailable: true,
      settings: { speech: { file_provider: 'deepseek' } } as ServiceSettingsResponse }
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

  it.each(['summary', 'files'] as const)('distinguishes retained content, stale basis and failed save on %s', (meetingTab) => {
    const snapshot: MeetingSnapshot = {
      meeting: { id: 'sample', title: '合成测试', state: 'ended', data_scope: 'synthetic',
        summary: { state: 'failed', has_result: true, basis_stale: true, error: 'save_failed' },
        permissions: { model: true, search: false, auto_search: false } },
      capabilities: { model_enabled: true }, segments: [], questions: [], documents: [],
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
        permissions: { model: true, search: false, auto_search: false } },
      capabilities: { model_enabled: true }, segments: [], questions: [], documents: [],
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
      meeting: { id: 'demo', title: '示例体验会议', state: 'ended', data_scope: 'synthetic',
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

  it('renders Qwen3-ASR lifecycle states without 本机高精度 suffix and saves pure-local provider switches cleanly', async () => {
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

    const { rerender, container } = render(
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
    expect(container.textContent).not.toContain('本机高精度')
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
      fireEvent.click(submitBtn)

      await waitFor(() => {
        expect(postedMessages.some((entry) => entry.msg.action === 'importAudioFile')).toBe(true)
      })
      const importCall = postedMessages.find((entry) => entry.msg.action === 'importAudioFile')!
      expect(importCall.msg.meetingId).toBe('wb-sync-import-1')
      expect(importCall.msg.fileId).toBe('native-file-42')
      expect(importCall.selectValueAtPost).toBe('wb-sync-import-1')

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

describe('AudioSettingsTab local resident custom hotwords (V-27)', () => {
  it('parses multi-delimiter terms, extracts arrow canonical targets, deduplicates, and rejects invalid tokens', () => {
    const parsed = parseCustomHotwordInput(
      '梧桐平台、吴桐平台 -> 梧桐平台，青松专项; Neo4j\nneo4j, 单, 括号(错误)',
      ['已有专名'],
    )
    expect(parsed.next).toEqual(['已有专名', '梧桐平台', '青松专项', 'Neo4j'])
    expect(parsed.addedCount).toBe(3)
    expect(parsed.invalid).toEqual(['单', '括号(错误)'])
    expect(parsed.overLimit).toBe(false)
  })

  it('auto-commits pending input and saves custom_hotwords via PUT /live/v2/settings/speech', async () => {
    const initialSettings: ServiceSettingsResponse = {
      revision: 4,
      editable: true,
      speech: {
        live_provider: 'qwen_local',
        file_provider: 'qwen_local',
        fallback_to_apple: true,
        custom_hotwords: ['梧桐平台'],
      },
    }
    const nativeState: NativeState = {
      ready: true,
      modelState: 'installed',
      fileModelState: 'installed',
      qwenModel: { status: 'installed', supportedArchitecture: true },
    }
    const calls: Array<{ path: string; opts?: { method?: string; body?: Record<string, unknown> } }> = []
    const api = vi.fn(async (path: string, opts?: unknown) => {
      const typedOpts = opts as { method?: string; body?: Record<string, unknown> } | undefined
      calls.push({ path, opts: typedOpts })
      return {
        ...initialSettings,
        revision: 5,
        speech: {
          ...initialSettings.speech,
          custom_hotwords: (typedOpts?.body?.custom_hotwords as string[]) ?? [],
        },
      }
    })
    const onSettingsUpdated = vi.fn()

    render(
      <AudioSettingsTab
        api={api as never}
        settings={initialSettings}
        isOwner={true}
        nativeAvailable={true}
        nativeState={nativeState}
        onSettingsUpdated={onSettingsUpdated}
        onReload={vi.fn().mockResolvedValue(undefined)}
      />,
    )

    expect(screen.getByText('本机常驻专名热词')).toBeInTheDocument()
    expect(screen.getByText('梧桐平台')).toBeInTheDocument()

    // Type multi-term input and click 保存热词 directly without clicking 添加 first
    const input = screen.getByLabelText('添加常驻专名热词')
    fireEvent.change(input, { target: { value: '青松专项、Neo4j' } })
    const saveHotwordsBtn = screen.getByRole('button', { name: '保存热词' })
    expect(saveHotwordsBtn).toBeEnabled()
    fireEvent.click(saveHotwordsBtn)

    await waitFor(() => expect(onSettingsUpdated).toHaveBeenCalledTimes(1))
    expect(calls).toHaveLength(1)
    expect(calls[0].path).toBe('/live/v2/settings/speech')
    expect(calls[0].opts?.method).toBe('PUT')
    expect(calls[0].opts?.body?.custom_hotwords).toEqual(['梧桐平台', '青松专项', 'Neo4j'])
  })

  it('shows lightweight hotword count bridge in Memory tab and jumps directly to Audio hotwords input', async () => {
    const settingsPayload: ServiceSettingsResponse = {
      revision: 2,
      editable: true,
      speech: {
        live_provider: 'qwen_local',
        file_provider: 'qwen_local',
        fallback_to_apple: true,
        custom_hotwords: ['梧桐平台', '青松专项', 'Neo4j'],
      },
    }
    const api = vi.fn(async (path: string) => {
      if (path === '/live/v2/settings/business-memory') {
        return { enabled: false, entries: [], sources: [], meetings: [] }
      }
      if (path === '/live/v2/settings/memory/history') {
        return { meetings: [] }
      }
      return {}
    })
    const onTabChange = vi.fn()
    const baseProps = {
      api: api as never,
      isOwner: true,
      nativeAvailable: true,
      nativeState: {
        ready: true,
        modelState: 'installed',
        fileModelState: 'installed',
        qwenModel: { status: 'installed', supportedArchitecture: true },
      } as NativeState,
      effectiveTheme: 'light' as const,
      themePreference: 'system' as const,
      layoutPreference: 'a' as const,
      densityPreference: 'comfortable' as const,
      storageRefreshSeq: 0,
      settings: settingsPayload,
      onTabChange,
      onSettingsUpdated: vi.fn(),
      onReloadSettings: vi.fn().mockResolvedValue(undefined),
      onThemePreferenceChange: vi.fn(),
      onLayoutPreferenceChange: vi.fn(),
      onDensityPreferenceChange: vi.fn(),
      onOpenTranscriptSource: vi.fn(),
      onOpenSummaryRevision: vi.fn(),
    }

    const { rerender } = render(<SettingsView {...baseProps} activeTab="memory" />)

    expect(await screen.findByText('已配置 3 个')).toBeInTheDocument()
    const jumpBtn = screen.getByRole('button', { name: /去语音转写管理/ })
    fireEvent.click(jumpBtn)
    expect(onTabChange).toHaveBeenCalledWith('audio')

    rerender(<SettingsView {...baseProps} activeTab="audio" />)
    await waitFor(() => {
      expect(document.activeElement?.id).toBe('custom-hotword-input')
    })
  })
})

describe('VeraChatView ask protocol and rendering', () => {
  it('completes two-step display confirmation and renders answer, uncertainty, coverage, and citations', async () => {
    const askPayloads: Array<Record<string, unknown>> = []
    let savedTurns: Array<Record<string, unknown>> = []
    const onOpenTranscriptSource = vi.fn()

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: unknown }) => {
      if (path === '/live/v2/ask/sessions') {
        return {
          sessions: savedTurns.length
            ? [{ session_id: 'a'.repeat(32), title: '什么是三层架构方案', updated_at: 1765000000 }]
            : [],
        }
      }
      if (path === '/live/v2/ask/models') {
        return {
          default_id: 'p'.repeat(64),
          profiles: [{ id: 'p'.repeat(64), name: 'deepseek-v4.1-flash', version: 'v'.repeat(64) }],
        }
      }
      if (path === '/live/v2/ask/session' && opts?.method === 'POST') {
        return { session_id: 'a'.repeat(32) }
      }
      if (path === `/live/v2/ask/session/${'a'.repeat(32)}`) {
        return { session_id: 'a'.repeat(32), meeting_id: null, turns: savedTurns }
      }
      if (path === '/live/v2/ask' && opts?.method === 'POST') {
        const body = (opts.body ?? {}) as Record<string, unknown>
        askPayloads.push(body)
        if (body.display === true) {
          const displayed = {
            turn_id: 'b'.repeat(32),
            status: 'answered',
            question: '什么是三层架构方案',
            answer: '核心层负责调度，平台层提供知识检索，应用层覆盖多端交互。',
            uncertainty: ['具体排期仍待后续确认。'],
            coverage: [{ meeting_id: 'wb-1', title: '季度评审会', date: '2026-12-07' }],
            citations: [
              {
                meeting_id: 'wb-1',
                title: '季度评审会',
                segment_id: 'seg-42',
                source: 'system',
                occurred_at: '2026-12-07T10:15:30+08:00',
                text: '我们总体方案采用三层架构，围绕知识检索和多端交互展开。',
              },
            ],
          }
          savedTurns = [displayed]
          return displayed
        }
        // First step intentionally omits answer and does not persist to GET /session yet
        return { turn_id: 'b'.repeat(32), status: 'answered', source_meeting_id: 'wb-1' }
      }
      return {}
    })

    render(
      <VeraChatView
        api={api as never}
        meetings={[{ id: 'wb-1', title: '季度评审会', state: 'ended' }]}
        onNotify={vi.fn()}
        onOpenSettingsAI={vi.fn()}
        onOpenTranscriptSource={onOpenTranscriptSource}
        onOpenSummaryRevision={vi.fn()}
        onOpenAnswerFeedback={vi.fn()}
      />,
    )

    const input = await screen.findByPlaceholderText(/输入问题/)
    fireEvent.change(input, { target: { value: '什么是三层架构方案' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    expect(
      await screen.findByText(/核心层负责调度，平台层提供知识检索/),
    ).toBeInTheDocument()
    expect(screen.getByText('具体排期仍待后续确认。')).toBeInTheDocument()
    expect(screen.getByText('回答依据 · 季度评审会')).toBeInTheDocument()
    expect(
      screen.getByText('我们总体方案采用三层架构，围绕知识检索和多端交互展开。'),
    ).toBeInTheDocument()

    // Verify two-step protocol and explicit null scope_meeting_id on global ask
    expect(askPayloads).toHaveLength(2)
    expect(askPayloads[0]).toMatchObject({
      session_id: 'a'.repeat(32),
      question: '什么是三层架构方案',
      scope_meeting_id: null,
    })
    expect(askPayloads[1]).toEqual({
      session_id: 'a'.repeat(32),
      turn_id: 'b'.repeat(32),
      display: true,
    })

    // Click citation opens transcript source
    fireEvent.click(screen.getByRole('button', { name: /季度评审会/ }))
    expect(onOpenTranscriptSource).toHaveBeenCalledWith('wb-1', 'seg-42')
  })

  it('handles approve follow-up -> display:true, hides unavailable partial button, and renders citation text', async () => {
    const askPayloads: Array<Record<string, unknown>> = []
    let savedTurns: Array<Record<string, unknown>> = []

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: unknown }) => {
      if (path === '/live/v2/ask/sessions') return { sessions: [] }
      if (path === '/live/v2/ask/models') {
        return {
          default_id: 'p'.repeat(64),
          profiles: [{ id: 'p'.repeat(64), name: 'deepseek-v4.1-flash', version: 'v'.repeat(64) }],
        }
      }
      if (path === '/live/v2/meetings/wb-1/ask/workspace-session' && opts?.method === 'POST') {
        return { session_id: 'c'.repeat(32) }
      }
      if (path === `/live/v2/ask/session/${'c'.repeat(32)}`) {
        return { session_id: 'c'.repeat(32), meeting_id: 'wb-1', turns: savedTurns }
      }
      if (path === '/live/v2/ask' && opts?.method === 'POST') {
        const body = (opts.body ?? {}) as Record<string, unknown>
        askPayloads.push(body)
        if (body.question) {
          return {
            turn_id: 'd'.repeat(32),
            status: 'approve',
            approval_id: 'e'.repeat(32),
            can_use_available: false,
            recipient: { name: 'deepseek-v4.1-flash', base_url: 'https://example.invalid/v1' },
            meetings: [{ meeting_id: 'wb-1', title: '季度评审会' }],
            citations: [
              {
                meeting_id: 'wb-1',
                title: '季度评审会',
                segment_id: 'seg-1',
                text: '这是待授权的会议原话摘录。',
              },
            ],
          }
        }
        if (body.approval_id) {
          return { turn_id: 'd'.repeat(32), status: 'answered', source_meeting_id: 'wb-1' }
        }
        if (body.display === true) {
          const displayed = {
            turn_id: 'd'.repeat(32),
            status: 'answered',
            question: '这个会议主要说了什么',
            answer: '本场会议主要对齐了项目里程碑。',
            source_meeting_id: 'wb-1',
            coverage: [{ meeting_id: 'wb-1', title: '季度评审会' }],
            citations: [
              {
                meeting_id: 'wb-1',
                title: '季度评审会',
                segment_id: 'seg-1',
                text: '这是待授权的会议原话摘录。',
              },
            ],
          }
          savedTurns = [displayed]
          return displayed
        }
      }
      return {}
    })

    render(
      <VeraChatView
        api={api as never}
        meetings={[{ id: 'wb-1', title: '季度评审会', state: 'ended' }]}
        meetingEntryId="wb-1"
        onNotify={vi.fn()}
        onOpenSettingsAI={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
        onOpenAnswerFeedback={vi.fn()}
      />,
    )

    const input = await screen.findByPlaceholderText(/输入问题/)
    fireEvent.change(input, { target: { value: '这个会议主要说了什么' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    expect(await screen.findByText('发送往期会议摘录前请确认授权')).toBeInTheDocument()
    expect(screen.getByText('这是待授权的会议原话摘录。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '仅用已授权会议回答' })).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '仅允许本次发送' }))
    expect(await screen.findByText('本场会议主要对齐了项目里程碑。')).toBeInTheDocument()
    expect(askPayloads.map((p) => Object.keys(p).sort())).toEqual([
      ['model_profile_id', 'model_profile_version', 'question', 'scope_meeting_id', 'session_id'],
      ['approval_id', 'session_id', 'turn_id'],
      ['display', 'session_id', 'turn_id'],
    ])
  })

  it('recovers cleanly after deleting a session, validates default_effort, and clears failed approve cards', async () => {
    const sid1 = '1'.repeat(32)
    const sid2 = '2'.repeat(32)
    const sessionCalls: Array<{ path: string; body?: unknown }> = []
    let remainingSessions = [
      { session_id: sid1, title: '会话一', updated_at: 1765000200 },
      { session_id: sid2, title: '会话二', updated_at: 1765000100 },
    ]
    const askPayloads: Array<Record<string, unknown>> = []

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: unknown }) => {
      if (path === '/live/v2/ask/sessions') return { sessions: remainingSessions }
      if (path === '/live/v2/ask/models') {
        return {
          default_id: 'p'.repeat(64),
          profiles: [
            {
              id: 'p'.repeat(64),
              name: 'deepseek-v4.1-flash',
              version: 'v'.repeat(64),
              efforts: ['high', 'max'],
              default_effort: 'medium', // Not in efforts — must fall back to 'high'
            },
          ],
        }
      }
      if (path === `/live/v2/ask/session/${sid1}` && opts?.method === 'DELETE') {
        remainingSessions = [{ session_id: sid2, title: '会话二', updated_at: 1765000100 }]
        return { cleared: true }
      }
      if (path === `/live/v2/ask/session/${sid1}`) {
        return { session_id: sid1, meeting_id: null, turns: [] }
      }
      if (path === `/live/v2/ask/session/${sid2}`) {
        return {
          session_id: sid2,
          meeting_id: null,
          turns: [{ turn_id: '9'.repeat(32), status: 'answered', question: '旧问题', answer: '旧回答' }],
        }
      }
      if (path === '/live/v2/ask/session' && opts?.method === 'POST') {
        sessionCalls.push({ path, body: opts.body })
        return { session_id: '3'.repeat(32) }
      }
      if (path === '/live/v2/ask' && opts?.method === 'POST') {
        const body = (opts.body ?? {}) as Record<string, unknown>
        askPayloads.push(body)
        if (body.question) {
          return {
            turn_id: 'f'.repeat(32),
            status: 'approve',
            approval_id: 'a'.repeat(32),
            can_use_available: false,
            citations: [{ meeting_id: 'wb-1', title: '季度评审会', text: '摘录' }],
          }
        }
        if (body.approval_id) {
          throw new Error('授权已变更，请重新提问')
        }
      }
      return {}
    })

    render(
      <VeraChatView
        api={api as never}
        meetings={[{ id: 'wb-1', title: '季度评审会', state: 'ended' }]}
        onNotify={vi.fn()}
        onOpenSettingsAI={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
        onOpenAnswerFeedback={vi.fn()}
      />,
    )

    // Delete first session; should open second session AND leave input enabled (no busy deadlock)
    const deleteBtn = await screen.findByRole('button', { name: '删除会话' })
    fireEvent.click(deleteBtn)
    expect(await screen.findByText('旧回答')).toBeInTheDocument()

    const input = screen.getByLabelText('向 Vera 提问') as HTMLTextAreaElement
    await waitFor(() => expect(input.disabled).toBe(false))

    // Ask question -> reasoning_effort falls back to 'high' (not invalid 'medium')
    fireEvent.change(input, { target: { value: '再查一次' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    expect(await screen.findByText('发送往期会议摘录前请确认授权')).toBeInTheDocument()
    expect(askPayloads[0]).toMatchObject({ reasoning_effort: 'high' })

    // Approve fails -> zombie approve card is cleared and error is shown
    fireEvent.click(screen.getByRole('button', { name: '仅允许本次发送' }))
    expect(await screen.findByText('授权已变更，请重新提问')).toBeInTheDocument()
    expect(screen.queryByText('发送往期会议摘录前请确认授权')).not.toBeInTheDocument()
    expect(sessionCalls).toEqual([])
  })
})

describe('MemorySettingsTab in-place entry editing', () => {
  it('prefills entry fields in place, shows live change feedback, and PATCHes with expected_version and null effective_on', async () => {
    const patchCalls: Array<{ path: string; body: Record<string, unknown> }> = []
    let currentEntry = {
      id: 'mem-1',
      kind: 'term',
      subject: '示例平台',
      key: '核心定位与演进',
      scope: '产品定位',
      text: '平台本质是协作引擎，原句里有识别错字。',
      aliases: ['协作引擎'],
      effective_on: null as string | null,
      pinned: false,
      origin: 'learned',
      status: 'ready',
      version: 3,
      source_meeting_id: 'wb-1',
      source_meeting_title: '季度评审会',
    }

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
      if (path === '/live/v2/settings/business-memory' && (!opts?.method || opts.method === 'GET')) {
        return {
          enabled: true,
          recipient: { recipient_id: 'r-1', label: 'test-model' },
          entries: [currentEntry],
          sources: [{ meeting_id: 'wb-1', title: '季度评审会', excluded: false }],
        }
      }
      if (path === '/live/v2/settings/memory/history') {
        return { recipient: { recipient_id: 'r-1', label: 'test-model' }, meetings: [] }
      }
      if (path === '/live/v2/settings/business-memory/entries/mem-1' && opts?.method === 'PATCH') {
        const body = opts.body ?? {}
        patchCalls.push({ path, body })
        currentEntry = {
          ...currentEntry,
          kind: String(body.kind),
          subject: String(body.subject),
          key: String(body.key),
          scope: String(body.scope ?? ''),
          text: String(body.text),
          aliases: (body.aliases as string[]) ?? [],
          effective_on: (body.effective_on as string | null) ?? null,
          pinned: Boolean(body.pinned),
          origin: 'corrected',
          version: currentEntry.version + 1,
        }
        return {
          enabled: true,
          recipient: { recipient_id: 'r-1', label: 'test-model' },
          entries: [currentEntry],
          sources: [{ meeting_id: 'wb-1', title: '季度评审会', excluded: false }],
        }
      }
      return {}
    })

    render(
      <MemorySettingsTab
        api={api as never}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    fireEvent.click(await screen.findByRole('button', { name: /查看全部记忆/ }))
    fireEvent.click(await screen.findByRole('button', { name: '编辑' }))

    const textArea = screen.getByLabelText('记忆内容') as HTMLTextAreaElement
    expect(textArea.value).toBe('平台本质是协作引擎，原句里有识别错字。')
    expect(screen.getByText('尚未修改内容')).toBeInTheDocument()
    const saveBtn = screen.getByRole('button', { name: '保存修改' }) as HTMLButtonElement
    expect(saveBtn.disabled).toBe(true)

    fireEvent.change(textArea, {
      target: { value: '平台本质是协作引擎，已修正识别错字。' },
    })
    expect(screen.getByText('已修改 1 项：内容')).toBeInTheDocument()
    expect(saveBtn.disabled).toBe(false)

    // Restore works in place
    fireEvent.click(screen.getByRole('button', { name: '还原改动' }))
    expect(textArea.value).toBe('平台本质是协作引擎，原句里有识别错字。')
    expect(saveBtn.disabled).toBe(true)

    // Edit again and submit
    fireEvent.change(textArea, {
      target: { value: '平台本质是协作引擎，已修正识别错字。' },
    })
    fireEvent.click(saveBtn)

    await waitFor(() => expect(patchCalls).toHaveLength(1))
    expect(patchCalls[0]).toEqual({
      path: '/live/v2/settings/business-memory/entries/mem-1',
      body: {
        kind: 'term',
        subject: '示例平台',
        key: '核心定位与演进',
        scope: '产品定位',
        aliases: ['协作引擎'],
        effective_on: null,
        text: '平台本质是协作引擎，已修正识别错字。',
        pinned: false,
        expected_version: 3,
      },
    })

    expect(await screen.findByText('已人工修订')).toBeInTheDocument()
    expect(screen.getAllByText('平台本质是协作引擎，已修正识别错字。').length).toBeGreaterThanOrEqual(2)
  })

  it('keeps draft on 409 conflict error, cancels on Escape, and hides edit on forgotten entries', async () => {
    const entries = [
      {
        id: 'mem-1',
        kind: 'rule',
        subject: '项目A',
        key: '发布规则',
        text: '发布前必须通过全部本地门禁校验。',
        aliases: [],
        effective_on: '2026-12-01',
        pinned: true,
        origin: 'learned',
        status: 'ready',
        version: 2,
      },
      {
        id: 'mem-2',
        kind: 'term',
        subject: '项目B',
        key: '已忘条目',
        text: '',
        aliases: [],
        effective_on: null,
        pinned: false,
        origin: 'learned',
        status: 'forgotten',
        version: 1,
      },
    ]

    const api = vi.fn(async (path: string, opts?: { method?: string }) => {
      if (path === '/live/v2/settings/business-memory') {
        return { enabled: true, entries, sources: [] }
      }
      if (path === '/live/v2/settings/memory/history') {
        return { meetings: [] }
      }
      if (opts?.method === 'PATCH') {
        throw new Error('记忆已有新版本，请刷新后再修改')
      }
      return {}
    })

    render(
      <MemorySettingsTab
        api={api as never}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    // Jump straight into edit from home preview card
    fireEvent.click(await screen.findByRole('button', { name: '编辑 项目A · 发布规则' }))
    const textArea = await screen.findByLabelText('记忆内容') as HTMLTextAreaElement
    fireEvent.change(textArea, { target: { value: '发布前必须通过门禁与隐私扫描。' } })
    fireEvent.click(screen.getByRole('button', { name: '保存修改' }))

    // Draft and error stay visible so user edits are not lost
    expect(await screen.findByText('记忆已有新版本，请刷新后再修改')).toBeInTheDocument()
    expect((screen.getByLabelText('记忆内容') as HTMLTextAreaElement).value).toBe('发布前必须通过门禁与隐私扫描。')

    // Escape closes inline editor cleanly
    fireEvent.keyDown(screen.getByLabelText('记忆内容'), { key: 'Escape' })
    expect(screen.queryByLabelText('记忆内容')).not.toBeInTheDocument()

    // Forgotten entry does not expose edit button
    fireEvent.click(screen.getByRole('button', { name: /项目B · 已忘条目/ }))
    expect(screen.queryByRole('button', { name: '编辑' })).not.toBeInTheDocument()
  })

  it('displays backend sources[] meeting titles with transcript/summary jump links and filters by source meeting', async () => {
    const onOpenTranscriptSource = vi.fn()
    const onOpenSummaryRevision = vi.fn()
    const entries = [
      {
        id: 'mem-src-1',
        kind: 'rule',
        subject: '交付口径',
        key: '验收规范',
        text: '项目验收前需先提交结构说明文档。',
        origin: 'learned',
        status: 'ready',
        version: 1,
        meeting_id: null,
        sources: [
          { meeting_id: 'wb-m1', title: '架构评审会', segment_id: 'seg-10' },
          { meeting_id: 'wb-m2', title: '交付复盘会', summary_anchor: 'minutes-abcdef1234567890abcdef12' },
        ],
      },
      {
        id: 'mem-src-2',
        kind: 'term',
        subject: '其他项目',
        key: '独立术语',
        text: '仅在另一场会议出现的术语定义。',
        origin: 'learned',
        status: 'ready',
        version: 1,
        meeting_id: null,
        sources: [{ meeting_id: 'wb-m2', title: '交付复盘会', segment_id: 'seg-22' }],
      },
    ]

    const api = vi.fn(async (path: string) => {
      if (path === '/live/v2/settings/business-memory') {
        return {
          enabled: true,
          entries,
          sources: [
            { meeting_id: 'wb-m1', title: '架构评审会', excluded: false },
            { meeting_id: 'wb-m2', title: '交付复盘会', excluded: false },
          ],
        }
      }
      if (path === '/live/v2/settings/memory/history') {
        return { meetings: [] }
      }
      return {}
    })

    render(
      <MemorySettingsTab
        api={api as never}
        onOpenTranscriptSource={onOpenTranscriptSource}
        onOpenSummaryRevision={onOpenSummaryRevision}
      />,
    )

    fireEvent.click(await screen.findByRole('button', { name: /查看全部记忆/ }))
    expect(screen.getByText('来源：架构评审会')).toBeInTheDocument()
    expect(screen.getByText('来源：交付复盘会')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '查看原话' }))
    expect(onOpenTranscriptSource).toHaveBeenCalledWith('wb-m1', 'seg-10')

    fireEvent.click(screen.getByRole('button', { name: '查看纪要修订' }))
    expect(onOpenSummaryRevision).toHaveBeenCalledWith('wb-m2', 'minutes-abcdef1234567890abcdef12')

    // Filtering by source meeting uses sources[].meeting_id
    const meetingFilter = screen.getByDisplayValue('全部来源会议') as HTMLSelectElement
    fireEvent.change(meetingFilter, { target: { value: 'wb-m1' } })
    expect(screen.getByText('匹配 1 / 2 条')).toBeInTheDocument()
  })
})

describe('本机片段回放', () => {
  it('从纪要到有版本的原话只读；过期引用和缺失音轨都不播放',async()=>{
    const api=vi.fn().mockResolvedValueOnce({text:'第一条',revision:1,recording_id:'r-1',can_correct:true}).mockResolvedValueOnce({text:'已变化',revision:2,recording_id:'r-2'}).mockResolvedValueOnce({text:'第三条',revision:1,recording_id:'r-3',audio_unavailable_reason:'原轨尚未封存。'})
    const props={open:true,onOpenChange:vi.fn(),meetingId:'m',expectedRevision:1,isOwner:true,nativeAvailable:true,api,onLocate:vi.fn(),onCorrected:vi.fn()}
    const screenView=render(<TranscriptSourceDialog {...props} segmentId="s1"/>);expect(await screen.findByRole('button',{name:'听这一段'})).toBeTruthy()
    expect(screen.queryByRole('button',{name:'更正原话'})).toBeNull();expect(api).toHaveBeenCalledWith('/live/v2/meetings/m/transcript/s1',{fresh:true})
    screenView.rerender(<TranscriptSourceDialog {...props} segmentId="s2"/>);await screen.findByText(/原话已更正/);expect(screen.queryByRole('button',{name:'听这一段'})).toBeNull()
    screenView.rerender(<TranscriptSourceDialog {...props} segmentId="s3"/>);await screen.findByText('原轨尚未封存。');expect(screen.queryByRole('button',{name:'听这一段'})).toBeNull()
  })
  it('仅为可定位的合轨显示播放按钮，切换后显示缺失原因', async () => {
    const api = vi.fn().mockResolvedValueOnce({
      text: '甲', revision: 1, recording_id: 'merged', playback_via: 'merged_audio',
    }).mockResolvedValueOnce({ text: '乙', revision: 2, recording_id: null,
      audio_unavailable_reason: '无法定位这段录音。' })
    const props = { open: true, onOpenChange: vi.fn(), meetingId: 'm1', isOwner: true,
      nativeAvailable: true, api, onLocate: vi.fn(), onCorrected: vi.fn() }
    const view = render(<TranscriptSourceDialog {...props} segmentId="a" />)
    expect(await screen.findByRole('button', { name: '听这一段' })).toBeInTheDocument()
    view.rerender(<TranscriptSourceDialog {...props} segmentId="b" />)
    expect(await screen.findByText('无法定位这段录音。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '听这一段' })).not.toBeInTheDocument()
  })
})

describe('TranscriptPane focus scroll-lock and follow-latest behavior', () => {
  it('scrolls to a focused segment only once across live segment updates, clears focus when re-enabling followLatest, and pauses followLatest on wheel-up', () => {
    const prevCss = globalThis.CSS
    if (!globalThis.CSS || typeof globalThis.CSS.escape !== 'function') {
      ;(globalThis as unknown as { CSS: { escape: (v: string) => string } }).CSS = {
        escape: (v: string) => v.replace(/[^\w-]/g, '\\$&'),
      }
    }
    const scrollIntoViewMock = vi.fn()
    const prevScrollIntoView = Element.prototype.scrollIntoView
    Element.prototype.scrollIntoView = scrollIntoViewMock

    try {
      const meeting: MeetingRecord = { id: 'm-1', title: '例会', state: 'active' }
      const seg1 = { segment_id: 'seg-1', source: 'system', text: '第一段历史发言', revision: 1 }
      const seg2 = { segment_id: 'seg-2', source: 'system', text: '第二段实时发言', revision: 1 }
      const seg3 = { segment_id: 'seg-3', source: 'system', text: '第三段新增发言', revision: 1 }
      const onFollowLatestChange = vi.fn()
      const onClearFocusedSegment = vi.fn()

      const { rerender } = render(
        <TranscriptPane
          meeting={meeting}
          effectiveTheme="light"
          segments={[seg1, seg2]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={false}
          focusedSegmentId="seg-1"
          focusRequestSeq={1}
          selectedQuestionId={null}
          isListening={true}
          onFollowLatestChange={onFollowLatestChange}
          onClearFocusedSegment={onClearFocusedSegment}
          onLoadOlder={vi.fn()}
          onReturnToLatest={vi.fn()}
          onInspectSegment={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddUtterance={vi.fn(async () => {})}
          onOpenQuestionFromComposer={vi.fn()}
        />,
      )

      // Initial focus scrolls once
      expect(scrollIntoViewMock).toHaveBeenCalledTimes(1)

      // New live transcript arrives -> must NOT yank user back to seg-1
      rerender(
        <TranscriptPane
          meeting={meeting}
          effectiveTheme="light"
          segments={[seg1, seg2, seg3]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={false}
          focusedSegmentId="seg-1"
          focusRequestSeq={1}
          selectedQuestionId={null}
          isListening={true}
          onFollowLatestChange={onFollowLatestChange}
          onClearFocusedSegment={onClearFocusedSegment}
          onLoadOlder={vi.fn()}
          onReturnToLatest={vi.fn()}
          onInspectSegment={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddUtterance={vi.fn(async () => {})}
          onOpenQuestionFromComposer={vi.fn()}
        />,
      )
      expect(scrollIntoViewMock).toHaveBeenCalledTimes(1)

      // Re-locating the same segment increments focusRequestSeq -> scrolls once more
      rerender(
        <TranscriptPane
          meeting={meeting}
          effectiveTheme="light"
          segments={[seg1, seg2, seg3]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={false}
          focusedSegmentId="seg-1"
          focusRequestSeq={2}
          selectedQuestionId={null}
          isListening={true}
          onFollowLatestChange={onFollowLatestChange}
          onClearFocusedSegment={onClearFocusedSegment}
          onLoadOlder={vi.fn()}
          onReturnToLatest={vi.fn()}
          onInspectSegment={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddUtterance={vi.fn(async () => {})}
          onOpenQuestionFromComposer={vi.fn()}
        />,
      )
      expect(scrollIntoViewMock).toHaveBeenCalledTimes(2)

      // Checking "跟随最新" clears focusedSegmentId and turns followLatest back on
      fireEvent.click(screen.getByRole('checkbox', { name: '跟随最新' }))
      expect(onClearFocusedSegment).toHaveBeenCalledTimes(1)
      expect(onFollowLatestChange).toHaveBeenCalledWith(true)

      // While followLatest is active, wheeling up pauses followLatest
      rerender(
        <TranscriptPane
          meeting={meeting}
          effectiveTheme="light"
          segments={[seg1, seg2, seg3]}
          questions={[]}
          hasMoreOlder={false}
          showingOlderPage={false}
          loadingOlder={false}
          followLatest={true}
          focusedSegmentId={null}
          focusRequestSeq={2}
          selectedQuestionId={null}
          isListening={true}
          onFollowLatestChange={onFollowLatestChange}
          onClearFocusedSegment={onClearFocusedSegment}
          onLoadOlder={vi.fn()}
          onReturnToLatest={vi.fn()}
          onInspectSegment={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddUtterance={vi.fn(async () => {})}
          onOpenQuestionFromComposer={vi.fn()}
        />,
      )
      fireEvent.wheel(screen.getByLabelText('会议发言与查证便签'), { deltaY: -120 })
      expect(onFollowLatestChange).toHaveBeenLastCalledWith(false)
    } finally {
      Element.prototype.scrollIntoView = prevScrollIntoView
      if (prevCss !== undefined) {
        globalThis.CSS = prevCss
      }
    }
  })
})

describe('MeetingView inline audio source switching while paused', () => {
  it('shows audio source switcher beside Start Listening when paused, updates source, disables when another meeting records, and hides while listening', () => {
    const onSelectAudioSource = vi.fn()
    const baseMeeting: MeetingRecord = { id: 'm-live-1', title: '产品周例会', state: 'active' }
    const baseProps = {
      snapshot: { meeting: baseMeeting, segments: [], questions: [], documents: [] },
      loading: false,
      effectiveTheme: 'light' as const,
      isOwner: true,
      nativeAvailable: true,
      layout: 'b' as const,
      serverOffsetMs: 0,
      nowMs: 1_765_000_800_000,
      meetingTab: 'transcript' as const,
      detailTab: 'answer' as const,
      queueFilter: 'all' as const,
      selectedQuestionId: null,
      summaryContent: null,
      summaryLoading: false,
      filePreviewKind: null,
      filePreviewContent: null,
      filePreviewLoading: false,
      segments: [],
      hasMoreOlder: false,
      showingOlderPage: false,
      loadingOlder: false,
      followLatest: true,
      focusedSegmentId: null,
      fullSearchOpen: false,
      searchQuery: '',
      searchFilter: 'all' as const,
      searchResult: null,
      searchLoading: false,
      syncStatus: '已同步',
      onMeetingTabChange: vi.fn(),
      onDetailTabChange: vi.fn(),
      onQueueFilterChange: vi.fn(),
      onSelectQuestion: vi.fn(),
      onFollowLatestChange: vi.fn(),
      onLoadOlderSegments: vi.fn(),
      onReturnToLatestSegments: vi.fn(),
      onInspectSegment: vi.fn(),
      onLocateSegment: vi.fn(),
      onAddUtterance: vi.fn(async () => {}),
      onOpenQuestionDialog: vi.fn(),
      onOpenPublicQueryDialog: vi.fn(),
      onQuestionAction: vi.fn(async () => {}),
      onMemoryEntryAction: vi.fn(async () => {}),
      onSelectAudioSource,
      onStartListening: vi.fn(),
      onStopListening: vi.fn(),
      onToggleResearchAutomation: vi.fn(async () => {}),
      onRetryCoordinator: vi.fn(async () => {}),
      onDetectionTaskAction: vi.fn(async () => {}),
      onRunDemo: vi.fn(async () => {}),
      onRevokeSpeech: vi.fn(async () => {}),
      onOpenPermissionsDialog: vi.fn(),
      onOpenMeetingInfoDialog: vi.fn(),
      onOpenActivityDialog: vi.fn(),
      onOpenEndMeetingDialog: vi.fn(),
      onOpenSummaryRevisionDialog: vi.fn(),
      onOpenSummaryFeedbackDialog: vi.fn(),
      onOpenMeetingFolder: vi.fn(),
      onOpenAudioSettings: vi.fn(),
      onOpenSettings: vi.fn(),
      onOpenFilePreview: vi.fn(async () => {}),
      onCloseFilePreview: vi.fn(),
      onDownloadTranscript: vi.fn(async () => {}),
      onRetryArchive: vi.fn(async () => {}),
      onRegenerateSummary: vi.fn(async () => {}),
      onMergeAudio: vi.fn(async () => {}),
      onOpenRecording: vi.fn(),
      onRetranscribeRecording: vi.fn(),
      onContinueImport: vi.fn(),
      onRestartImport: vi.fn(),
      onSearchFilterChange: vi.fn(),
      onLoadMoreSearch: vi.fn(),
      onCloseFullSearch: vi.fn(),
    }

    const { rerender } = render(
      <MeetingView
        {...baseProps}
        nativeState={{
          ready: true,
          captureState: 'idle',
          audioSource: 'system',
          canSelectSource: true,
          canStart: true,
        }}
      />,
    )

    const select = screen.getByLabelText('收听音源') as HTMLSelectElement
    expect(select.value).toBe('system')
    expect(select.disabled).toBe(false)

    fireEvent.change(select, { target: { value: 'both' } })
    expect(onSelectAudioSource).toHaveBeenCalledWith('both')

    // Disabled when another meeting is recording (canSelectSource: false)
    rerender(
      <MeetingView
        {...baseProps}
        nativeState={{
          ready: true,
          captureState: 'listening',
          meetingId: 'm-other',
          audioSource: 'system',
          canSelectSource: false,
          canStart: false,
        }}
      />,
    )
    expect((screen.getByLabelText('收听音源') as HTMLSelectElement).disabled).toBe(true)

    // Hidden while this meeting is actively listening
    rerender(
      <MeetingView
        {...baseProps}
        nativeState={{
          ready: true,
          captureState: 'listening',
          meetingId: 'm-live-1',
          audioSource: 'both',
          canSelectSource: false,
          canStart: false,
        }}
      />,
    )
    expect(screen.queryByLabelText('收听音源')).not.toBeInTheDocument()
  })

  it('renders detection task issues, attempts, locate link, retrying state, and filters benign sub-second stop-tail speech gaps', () => {
    const onLocateSegment = vi.fn()
    const onOpenRecording = vi.fn()
    const onMeetingTabChange = vi.fn()
    const baseMeeting: MeetingRecord = {
      id: 'm-live-2',
      title: '评审例会',
      state: 'active',
      recordings: [
        { id: 'ep-1:system', epoch: 'ep-1', source: 'system', state: 'partial', duration_ms: 55181 },
      ],
    }

    render(
      <MeetingView
        snapshot={{
          meeting: baseMeeting,
          segments: [],
          questions: [],
          documents: [],
          speech_gaps: [
            {
              capture_epoch: 'ep-1',
              source: 'system',
              start_ms: 49698,
              end_ms: 55181,
              code: 'speech_finalization_interrupted',
            },
            {
              capture_epoch: 'ep-2',
              source: 'system',
              start_ms: 1094144,
              end_ms: 1094507,
              code: 'speech_finalization_interrupted',
            },
          ],
          detection_tasks: [
            {
              id: 'dt-1',
              kind: 'correction',
              state: 'needs_review',
              attempts: 2,
              issues: [{ field: 'actions.0.public_query', code: 'correction_changed_intent' }],
              source_refs: [{ segment_id: 'seg-99', revision: 2 }],
              question_id: 'q-1',
              question_title: '测试框架搭建方式',
            },
            {
              id: 'dt-2',
              kind: 'correction',
              state: 'pending',
              attempts: 2,
              issues: [],
              source_refs: [],
              question_title: '正在重试的任务',
            },
          ],
        }}
        loading={false}
        effectiveTheme="light"
        isOwner={true}
        nativeAvailable={true}
        nativeState={{ ready: true, captureState: 'idle', audioSource: 'system', canSelectSource: true, canStart: true }}
        layout="b"
        serverOffsetMs={0}
        nowMs={1_765_000_800_000}
        meetingTab="transcript"
        detailTab="answer"
        queueFilter="all"
        selectedQuestionId={null}
        summaryContent={null}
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
        onMeetingTabChange={onMeetingTabChange}
        onDetailTabChange={vi.fn()}
        onQueueFilterChange={vi.fn()}
        onSelectQuestion={vi.fn()}
        onFollowLatestChange={vi.fn()}
        onLoadOlderSegments={vi.fn()}
        onReturnToLatestSegments={vi.fn()}
        onInspectSegment={vi.fn()}
        onLocateSegment={onLocateSegment}
        onAddUtterance={vi.fn(async () => {})}
        onOpenQuestionDialog={vi.fn()}
        onOpenPublicQueryDialog={vi.fn()}
        onQuestionAction={vi.fn(async () => {})}
        onMemoryEntryAction={vi.fn(async () => {})}
        onStartListening={vi.fn()}
        onStopListening={vi.fn()}
        onToggleResearchAutomation={vi.fn(async () => {})}
        onRetryCoordinator={vi.fn(async () => {})}
        onDetectionTaskAction={vi.fn(async () => {})}
        onRunDemo={vi.fn(async () => {})}
        onRevokeSpeech={vi.fn(async () => {})}
        onOpenPermissionsDialog={vi.fn()}
        onOpenMeetingInfoDialog={vi.fn()}
        onOpenActivityDialog={vi.fn()}
        onOpenEndMeetingDialog={vi.fn()}
        onOpenSummaryRevisionDialog={vi.fn()}
        onOpenSummaryFeedbackDialog={vi.fn()}
        onOpenMeetingFolder={vi.fn()}
        onOpenAudioSettings={vi.fn()}
        onOpenSettings={vi.fn()}
        onOpenFilePreview={vi.fn(async () => {})}
        onCloseFilePreview={vi.fn()}
        onDownloadTranscript={vi.fn(async () => {})}
        onRetryArchive={vi.fn(async () => {})}
        onRegenerateSummary={vi.fn(async () => {})}
        onMergeAudio={vi.fn(async () => {})}
        onOpenRecording={onOpenRecording}
        onRetranscribeRecording={vi.fn()}
        onContinueImport={vi.fn()}
        onRestartImport={vi.fn()}
        onSearchFilterChange={vi.fn()}
        onLoadMoreSearch={vi.fn()}
        onCloseFullSearch={vi.fn()}
      />,
    )

    // Benign 0.36s stop-tail gap is filtered out, leaving only the 5.5s gap with real range & recording button
    expect(screen.getByText(/有 1 段音频未能完成实时转写/)).toBeInTheDocument()
    expect(screen.getByText(/00:49 - 00:55（约 5\.5 秒）/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '打开原录音' }))
    expect(onOpenRecording).toHaveBeenCalledWith('ep-1:system')
    fireEvent.click(screen.getByRole('button', { name: '前往「会议文件」查看或重新转写录音' }))
    expect(onMeetingTabChange).toHaveBeenCalledWith('files')

    // Detection task shows translated issue, attempt count, locate link, and retrying badge/disabled button
    expect(screen.getByText('已尝试 2 次')).toBeInTheDocument()
    expect(screen.getByText(/模型改动了原有查证方向，已被保护拦截/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '定位转写' }))
    expect(onLocateSegment).toHaveBeenCalledWith('seg-99')
    const retryingButtons = screen.getAllByRole('button', { name: '重试中…' }) as HTMLButtonElement[]
    expect(retryingButtons[0].disabled).toBe(true)
  })
})

describe('MemorySettingsTab curated hotword promotion', () => {
  it('promotes curated proper nouns to speech.custom_hotwords while hiding learned typos and generic topics', async () => {
    let savedHotwords = ['AgentRuntime']
    const onPromote = vi.fn(async (terms: string[]) => {
      const next = Array.from(new Set([...savedHotwords, ...terms]))
      const addedCount = next.length - savedHotwords.length
      savedHotwords = next
      return { addedCount, totalCount: savedHotwords.length }
    })

    const api = vi.fn(async (path: string) => {
      if (path === '/live/v2/settings/business-memory') {
        return {
          enabled: true,
          entries: [
            {
              id: 'm-learned',
              kind: 'term',
              origin: 'learned',
              status: 'ready',
              subject: '木马',
              key: '定位与接入方式',
              text: '生态模型平台接入',
              aliases: ['木马'],
              version: 1,
            },
            {
              id: 'm-corrected-good',
              kind: 'term',
              origin: 'corrected',
              status: 'ready',
              subject: 'MinerU',
              key: '文档解析项目的能力与部署形态',
              text: '文档解析模型项目',
              aliases: ['MinerU'],
              version: 2,
            },
            {
              id: 'm-corrected-generic',
              kind: 'rule',
              origin: 'corrected',
              status: 'ready',
              subject: '结构层下来',
              key: '先立关键用户主线',
              text: '先确立主线再组织数据',
              aliases: ['关键数据'],
              version: 2,
            },
          ],
          sources: [],
        }
      }
      return { meetings: [] }
    })

    const { rerender } = render(
      <MemorySettingsTab
        api={api as never}
        customHotwords={savedHotwords}
        onPromoteCustomHotwords={onPromote}
        onOpenCustomHotwords={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    await waitFor(() => expect(screen.getByText('已精调记忆可加入热词：')).toBeInTheDocument())
    // Curated proper noun "MinerU" is suggested; unedited learned "木马" and generic "结构层下来" are NOT suggested
    const mineruBtn = screen.getByRole('button', { name: 'MinerU' })
    expect(mineruBtn).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '木马' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '结构层下来' })).not.toBeInTheDocument()

    fireEvent.click(mineruBtn)
    await waitFor(() => expect(onPromote).toHaveBeenCalledWith(['MinerU']))

    rerender(
      <MemorySettingsTab
        api={api as never}
        customHotwords={savedHotwords}
        onPromoteCustomHotwords={onPromote}
        onOpenCustomHotwords={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    // Switch to library view and fix "木马" -> "MOMA" inline -> inline promotion chip "+ MOMA" appears immediately
    fireEvent.click(screen.getByRole('button', { name: /查看全部记忆/ }))
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    const subjectInput = screen.getByLabelText('项目或对象')
    fireEvent.change(subjectInput, { target: { value: 'MOMA' } })
    const momaChip = await screen.findByRole('button', { name: 'MOMA' })
    fireEvent.click(momaChip)
    await waitFor(() => expect(onPromote).toHaveBeenCalledWith(['MOMA']))
  })

  it.each([
    { mode: 'legacy', consent: undefined, pausedByUser: undefined },
    { mode: 'manual history', consent: false, pausedByUser: true },
  ])('keeps resume/stop controls after reload for $mode learning', async ({ consent, pausedByUser }) => {
    const actions: Array<{ action: string }> = []
    const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
      if (path === '/live/v2/settings/business-memory/learning' && opts?.method === 'POST') {
        actions.push({ action: String(opts.body?.action || '') })
        return { enabled: true, learning_paused: false, entries: [], sources: [] }
      }
      if (path === '/live/v2/settings/business-memory') {
        return {
          enabled: true,
          learning_paused: true,
          learning_consent: consent,
          entries: [],
          sources: [
            {
              meeting_id: 'm-paused-1',
              paused_by_user: pausedByUser,
              title: 'Q4 架构复盘',
              status: 'paused',
              entry_count: 2,
              updated_at: 1_765_000_200,
            },
            {
              meeting_id: 'm-done-1',
              title: 'Q3 交付评审',
              status: 'completed',
              entry_count: 5,
              updated_at: 1_765_000_100,
            },
            { meeting_id: 'm-stopped', title: '已停止的任务', status: 'failed', error: 'stopped' },
          ],
        }
      }
      return { meetings: [] }
    })

    render(
      <MemorySettingsTab
        api={api as never}
        customHotwords={[]}
        onPromoteCustomHotwords={vi.fn(async () => ({ addedCount: 0, totalCount: 0 }))}
        onOpenCustomHotwords={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    await waitFor(() =>
      expect(screen.getByText('学习已暂停：Q4 架构复盘')).toBeInTheDocument(),
    )
    expect(screen.getByRole('button', { name: '恢复学习队列' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '立即停止' })).toBeInTheDocument()
    expect(screen.getAllByText('已暂停').length).toBeGreaterThan(0)
    expect(screen.queryByText('paused')).not.toBeInTheDocument()
    expect(screen.queryByText('completed')).not.toBeInTheDocument()
    expect(screen.getByText('学习未完成 · 已停止')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '恢复学习队列' }))
    await waitFor(() => expect(actions).toEqual([{ action: 'resume' }]))
    expect(api.mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false)
  })
})

describe('Build 77 stability, hotword consent disclosure, and sleep interruption regressions', () => {
  it('renders localized system_sleep manual resume banner without auto-starting capture and discloses cloud hotword count', () => {
    const onStartListening = vi.fn()
    const snapshot: MeetingSnapshot = {
      meeting: {
        id: 'm-sleep-1',
        title: '石化方案评审',
        state: 'active',
        data_scope: 'real',
        input_kind: 'live',
        created_at: 1_765_000_000,
        capture: {
          state: 'stopped',
          interrupted_code: 'system_sleep',
        },
        speech_authorization: {
          state: 'authorized',
          provider: 'dashscope',
          destination: 'wss://dashscope.example/ws',
          sources: ['microphone'],
          custom_hotwords: ['海若', 'Vera'],
        },
        recordings: [
          {
            id: 'run-1:microphone',
            epoch: 'run-1',
            source: 'microphone',
            state: 'partial',
            path: '02-音频/run-1-microphone.caf',
          },
        ],
      },
      segments: [],
      questions: [],
      documents: [],
      speech_gaps: [
        {
          id: 'gap-sleep-1',
          capture_epoch: 'run-1',
          source: 'microphone',
          code: 'system_sleep',
          start_ms: 12_000,
          end_ms: 12_500,
          recording_id: 'run-1:microphone',
        },
      ],
    }
    const stoppedNative: NativeState = {
      ready: true,
      canStart: true,
      canSelectSource: true,
      captureState: 'stopped',
      audioSource: 'microphone',
      speechLiveProvider: 'dashscope',
    }

    render(
      <MeetingView
        {...buildMeetingViewProps(snapshot, stoppedNative, {
          liveSpeechProvider: 'dashscope',
          onStartListening,
        })}
      />,
    )

    // Never auto-starts listening on mount after sleep interruption
    expect(onStartListening).not.toHaveBeenCalled()

    const banner = document.getElementById('capture-interrupted-banner')
    expect(banner).not.toBeNull()
    expect(banner?.textContent).toContain('系统休眠已暂停本轮收听')
    expect(screen.getByText(/同步 2 个常驻热词/)).toBeInTheDocument()
    expect(screen.getByText(/系统休眠导致本轮收听中断（休眠前录音已保存）/)).toBeInTheDocument()
    expect(document.body.textContent).not.toContain('system_sleep')

    const resumeButtons = screen.getAllByRole('button', { name: '继续收听' })
    expect(resumeButtons.length).toBeGreaterThanOrEqual(2)
    fireEvent.click(resumeButtons[0])
    expect(onStartListening).toHaveBeenCalledTimes(1)
  })

  it('prevents cross-meeting summary/transcript bleed across hashchange Back/Forward and preserves MaterialsView question jump', async () => {
    const originalFetch = globalThis.fetch
    const previousHash = window.location.hash
    const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__

    window.location.hash = '#meeting/m-alpha'
    window.__ZSJH_WORKBENCH_ACCESS__ = 'desktop-test-token'

    const alphaOlder = Array.from({ length: 120 }, (_, i) => ({
      id: `a-old-${i + 1}`,
      segment_id: `a-old-${i + 1}`,
      seq: i + 1,
      source: 'system',
      text: `甲会历史发言-${i + 1}`,
      speaker: '发言人甲',
    }))
    const alphaLatest = Array.from({ length: 120 }, (_, i) => ({
      id: `a-lat-${i + 121}`,
      segment_id: `a-lat-${i + 121}`,
      seq: i + 121,
      source: 'system',
      text: `甲会最新发言-${i + 121}`,
      speaker: '发言人甲',
    }))

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      const json = (payload: unknown) =>
        new Response(JSON.stringify(payload), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      if (url.includes('/live/v2/home')) {
        return json({
          server_time: 1_765_000_000,
          member: { id: 'owner-1', role: 'owner' },
          meetings: [
            { id: 'm-alpha', title: '甲会：架构讨论', state: 'ended', created_at: 1_765_000_000 },
            { id: 'm-beta', title: '乙会：发版复盘', state: 'ended', created_at: 1_765_000_100 },
          ],
          materials: [
            {
              id: 'doc-beta-1',
              kind: 'research',
              meeting_id: 'm-beta',
              meeting_title: '乙会：发版复盘',
              question_id: 'q-beta-1',
              title: '乙会专属查证结论',
              updated_at: 1_765_000_120,
            },
          ],
        })
      }
      if (url.includes('/live/v2/settings')) {
        return json({ revision: 1, editable: true, speech: { live_provider: 'apple_local' } })
      }
      if (url.includes('/live/v2/meetings/m-alpha/snapshot')) {
        return json({
          server_time: 1_765_000_001,
          meeting: { id: 'm-alpha', title: '甲会：架构讨论', state: 'ended' },
          segments: alphaLatest,
          transcript_page: { has_more: true, next_before: 121 },
          questions: [],
          documents: [],
        })
      }
      if (url.includes('/live/v2/meetings/m-alpha/segments?before=121')) {
        return json({ segments: alphaOlder, has_more: false, next_before: null })
      }
      if (url.includes('/live/v2/meetings/m-beta/snapshot')) {
        return json({
          server_time: 1_765_000_002,
          meeting: {
            id: 'm-beta',
            title: '乙会：发版复盘',
            state: 'ended',
            summary: { state: 'completed', generation: 1 },
            base_files: { summary: { hash: 'beta-sum-h1', path: '03-会议纪要.md' } },
          },
          segments: [
            {
              id: 'b-seg-1',
              segment_id: 'b-seg-1',
              seq: 1,
              source: 'system',
              text: '乙会唯一一条发言',
              speaker: '发言人乙',
            },
          ],
          transcript_page: { has_more: false, next_before: null },
          questions: [
            {
              id: 'q-beta-1',
              version: 2,
              title: '乙会专属查证问题',
              state: 'completed',
              generation: 1, meeting_id: 'm-beta',
              result: { answer: '乙会结论正文', brief: { short_answer: '乙会查证短结论已确认' } },
            },
          ],
          documents: [],
        })
      }
      if (url.includes('/live/v2/meetings/m-beta/files/summary')) {
        return json({ content: '乙会独有纪要正文内容' })
      }
      if (url.includes('/live/v2/artifacts/doc-beta-1')) {
        return json({ content: '# 乙会专属查证文档', state: 'ready' })
      }
      return json({})
    }) as typeof fetch

    const origClientHeight = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientHeight')
    Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable: true, get: () => 60_000 })

    try {
      const { unmount } = render(<App />)

      await waitFor(() => expect(screen.getByText('甲会最新发言-121')).toBeInTheDocument())
      fireEvent.click(screen.getByRole('button', { name: /查看更早发言/ }))
      await waitFor(() => expect(screen.getByText('甲会历史发言-1')).toBeInTheDocument())

      // Navigate to Meeting B and switch to Summary tab
      window.location.hash = '#meeting/m-beta'
      fireEvent(window, new HashChangeEvent('hashchange'))
      await waitFor(() => expect(screen.getByText('乙会唯一一条发言')).toBeInTheDocument())
      expect(screen.queryByText('甲会历史发言-1')).not.toBeInTheDocument()

      fireEvent.click(screen.getByRole('tab', { name: /会议纪要/ }))
      await waitFor(() => expect(screen.getByText(/乙会独有纪要正文内容/)).toBeInTheDocument())
      expect(window.location.hash).toContain('view=summary')

      // Simulate Browser Back to #meeting/m-alpha -> must restore transcript tab & zero Meeting B summary bleed
      window.location.hash = '#meeting/m-alpha'
      fireEvent(window, new HashChangeEvent('hashchange'))
      await waitFor(() => expect(screen.getByText('甲会最新发言-121')).toBeInTheDocument())
      expect(screen.queryByText(/乙会独有纪要正文内容/)).not.toBeInTheDocument()

      // Navigate via MaterialsView to Meeting B's specific question -> question selection persists across hash sync
      window.location.hash = '#materials'
      fireEvent(window, new HashChangeEvent('hashchange'))
      await waitFor(() =>
        expect(screen.getAllByText('乙会专属查证结论').length).toBeGreaterThan(0),
      )
      const openInMeetingBtn = await screen.findByRole('button', { name: /在会议中打开/ })
      fireEvent.click(openInMeetingBtn)
      fireEvent(window, new HashChangeEvent('hashchange'))
      await waitFor(() => expect(window.location.hash).toContain('question=q-beta-1'))
      await waitFor(() =>
        expect(screen.getAllByText(/乙会查证短结论已确认/).length).toBeGreaterThanOrEqual(2),
      )

      unmount()
    } finally {
      if (origClientHeight) {
        Object.defineProperty(HTMLElement.prototype, 'clientHeight', origClientHeight)
      } else {
        delete (HTMLElement.prototype as unknown as Record<string, unknown>).clientHeight
      }
      globalThis.fetch = originalFetch
      window.location.hash = previousHash
      window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
    }
  })

  it('auto-refreshes summary markdown when snapshot transitions from pending placeholder to completed and paginates 301 segments cleanly across polls', async () => {
    const originalFetch = globalThis.fetch
    const previousHash = window.location.hash
    const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__

    window.location.hash = '#meeting/m-long?view=summary'
    window.__ZSJH_WORKBENCH_ACCESS__ = 'desktop-test-token-2'

    let summaryReady = false
    let refreshTranscript = false
    const all301 = Array.from({ length: 301 }, (_, idx) => ({
      id: `seg-${idx + 1}`,
      segment_id: `seg-${idx + 1}`,
      seq: idx + 1,
      source: 'system',
      text: `长会议第${idx + 1}条发言`,
      speaker: '主讲人',
    }))

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      const json = (payload: unknown) =>
        new Response(JSON.stringify(payload), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      if (url.includes('/live/v2/home')) {
        return json({
          server_time: 1_765_000_000,
          member: { id: 'owner-1', role: 'owner' },
          meetings: [{ id: 'm-long', title: '301条长会议', state: 'active', created_at: 1_765_000_000 }],
          materials: [],
        })
      }
      if (url.includes('/live/v2/settings')) {
        return json({ revision: 1, editable: true, speech: { live_provider: 'apple_local' } })
      }
      if (url.includes('/live/v2/meetings/m-long/snapshot')) {
        return json({
          server_time: 1_765_000_010,
          meeting: {
            id: 'm-long',
            title: '301条长会议',
            state: 'active',
            summary: summaryReady
              ? { state: 'completed', generation: 1 }
              : { state: 'pending', generation: 0 },
            base_files: {
              summary: summaryReady
                ? { hash: 'final-hash-99', path: '03-会议纪要.md' }
                : { hash: 'placeholder-hash-00', path: '03-会议纪要-状态.md' },
            },
          },
          segments: refreshTranscript
            ? [...all301.slice(181, 300), { ...all301[300], text: '第301条已修订', revision: 2 }]
            : all301.slice(181),
          transcript_page: { has_more: true, next_before: 182 },
          questions: [],
          documents: [],
        })
      }
      if (url.includes('/live/v2/meetings/m-long/files/summary')) {
        return json({
          content: summaryReady ? '正式纪要终稿：核心决议已落盘' : 'AI 总结正在等待生成。',
        })
      }
      if (url.includes('/live/v2/meetings/m-long/segments?before=182')) {
        return json({
          segments: all301.slice(61, 181), // 62..181 (120 items)
          has_more: true,
          next_before: 62,
        })
      }
      if (url.includes('/live/v2/meetings/m-long/segments?before=62')) {
        return json({
          segments: all301.slice(0, 61), // 1..61 (61 items)
          has_more: false,
          next_before: null,
        })
      }
      return json({})
    }) as typeof fetch

    const clickOlderTranscript = () => {
      const button = document.getElementById('older-transcript')
      expect(button).toBeInstanceOf(HTMLButtonElement)
      expect(button).toHaveAccessibleName('查看更早发言')
      fireEvent.click(button!)
    }

    let unmount: ReturnType<typeof render>['unmount'] | undefined
    const origClientHeight = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientHeight')
    Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable: true, get: () => 60_000 })
    // Drive the App's real polling callback without waiting on the CI wall clock.
    // Keep timeouts real for the dirty-event refresh and Testing Library waits.
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    try {
      unmount = render(<App />).unmount

      await waitFor(() => expect(screen.getByText(/AI 总结正在等待生成。/)).toBeInTheDocument())

      // Advance backend summary state -> next 1s active meeting snapshot poll automatically refreshes summary content
      summaryReady = true
      await act(async () => { await vi.advanceTimersByTimeAsync(1000) })
      await waitFor(
        () => expect(screen.getByText(/正式纪要终稿：核心决议已落盘/)).toBeInTheDocument(),
        { timeout: 3500 },
      )

      // Switch to transcript tab -> paginate older page 1, wait across background snapshot poll, then paginate page 2 to seq 1
      fireEvent.click(screen.getByRole('tab', { name: /实时转写/ }))
      await waitFor(() => expect(screen.getByText('长会议第182条发言')).toBeInTheDocument())

      clickOlderTranscript()
      await waitFor(() => expect(screen.getByText('长会议第62条发言')).toBeInTheDocument())

      // Trigger dirty snapshot poll between page 1 and page 2 to verify cursor is NOT overwritten by snapshot tail next_before=182
      refreshTranscript = true
      window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: 'm-long' } }))
      expect(await screen.findByText('第301条已修订')).toBeInTheDocument()

      clickOlderTranscript()
      await waitFor(() => expect(screen.getByText('长会议第1条发言')).toBeInTheDocument())
      expect(document.getElementById('older-transcript')).toBeNull()
      expect(screen.getAllByText('长会议第62条发言')).toHaveLength(1)
      expect(screen.getAllByText('长会议第182条发言')).toHaveLength(1)

    } finally {
      unmount?.()
      if (origClientHeight) {
        Object.defineProperty(HTMLElement.prototype, 'clientHeight', origClientHeight)
      } else {
        delete (HTMLElement.prototype as unknown as Record<string, unknown>).clientHeight
      }
      vi.useRealTimers()
      globalThis.fetch = originalFetch
      window.location.hash = previousHash
      window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
    }
  })
})


describe('Build 77 exception-path regressions', () => {
  it('distinguishes no_audio, failed, saving, and multi-round system_sleep save states', () => {
    const multiSleepSnapshot: MeetingSnapshot = {
      meeting: {
        id: 'm-multi-sleep',
        title: '多轮休眠验证',
        state: 'active',
        data_scope: 'real',
        input_kind: 'live',
        capture: {
          state: 'stopped',
          interrupted_code: 'system_sleep',
          interrupted_epoch: 'sleep-r2',
        },
        capture_epochs: {
          'sleep-r1': { state: 'with_gaps', started_at: 100 },
          'sleep-r2': { state: 'no_audio', started_at: 200 },
        },
        recordings: [
          { id: 'sleep-r1:microphone', epoch: 'sleep-r1', source: 'microphone', state: 'partial' },
          { id: 'sleep-r2:microphone', epoch: 'sleep-r2', source: 'microphone', state: 'missing' },
        ],
      },
      segments: [],
      questions: [],
      documents: [],
      speech_gaps: [
        {
          id: 'g-r1',
          capture_epoch: 'sleep-r1',
          source: 'microphone',
          code: 'system_sleep',
          start_ms: 5000,
          end_ms: 5200,
          recording_id: 'sleep-r1:microphone',
          epoch_state: 'with_gaps',
          recording_state: 'partial',
        },
        {
          id: 'g-r2',
          capture_epoch: 'sleep-r2',
          source: 'microphone',
          code: 'system_sleep',
          start_ms: 0,
          end_ms: 100,
          epoch_state: 'no_audio',
          recording_state: 'missing',
        },
      ],
    }

    const otherFailedNative: NativeState = {
      ready: true,
      canStart: true,
      captureState: 'stopped',
      captureFinish: 'failed',
      captureFinishMeetingId: 'm-other-unrelated',
      audioSource: 'microphone',
    }

    const { rerender } = render(
      <MeetingView {...buildMeetingViewProps(multiSleepSnapshot, otherFailedNative)} />,
    )

    const banner = document.getElementById('capture-interrupted-banner')
    expect(banner?.textContent).toContain('本轮尚未录到有效音频')
    expect(banner?.textContent).not.toContain('休眠前可用录音已保存')
    expect(screen.getByText(/系统休眠导致本轮收听中断（休眠前录音已保存）/)).toBeInTheDocument()
    expect(screen.getByText(/系统休眠导致本轮收听中断（本轮未录到有效音频）/)).toBeInTheDocument()

    rerender(
      <MeetingView
        {...buildMeetingViewProps(multiSleepSnapshot, {
          ready: true,
          meetingId: 'm-multi-sleep',
          captureState: 'stopping',
          audioSource: 'microphone',
        })}
      />,
    )
    expect(document.getElementById('capture-interrupted-banner')?.textContent).toContain(
      '正在确认录音保存状态',
    )

    const failedSnapshot: MeetingSnapshot = {
      ...multiSleepSnapshot,
      meeting: {
        ...multiSleepSnapshot.meeting,
        capture_epochs: {
          ...multiSleepSnapshot.meeting.capture_epochs,
          'sleep-r2': { state: 'failed', started_at: 200 },
        },
        recordings: [
          { id: 'sleep-r1:microphone', epoch: 'sleep-r1', source: 'microphone', state: 'partial' },
          { id: 'sleep-r2:microphone', epoch: 'sleep-r2', source: 'microphone', state: 'failed' },
        ],
      },
      speech_gaps: [
        multiSleepSnapshot.speech_gaps![0],
        {
          ...multiSleepSnapshot.speech_gaps![1],
          epoch_state: 'failed',
          recording_state: 'failed',
        },
      ],
    }
    rerender(
      <MeetingView
        {...buildMeetingViewProps(failedSnapshot, {
          ready: true,
          captureState: 'stopped',
          captureFinish: 'failed',
          captureFinishMeetingId: 'm-multi-sleep',
          audioSource: 'microphone',
        })}
      />,
    )
    const failedBanner = document.getElementById('capture-interrupted-banner')
    expect(failedBanner?.textContent).toContain('录音保存异常')
    expect(failedBanner?.textContent).not.toContain('休眠前可用录音已保存')
    expect(screen.getByText(/系统休眠导致本轮收听中断（录音保存异常）/)).toBeInTheDocument()

    rerender(
      <MeetingView
        {...buildMeetingViewProps(failedSnapshot, {
          ready: true,
          captureState: 'error',
          captureFinish: 'failed',
          captureFinishMeetingId: 'm-multi-sleep',
          captureProblem: '系统休眠已暂停本轮收听，录音保存尚未确认，请检查磁盘与会议目录。',
          audioSource: 'microphone',
        })}
      />,
    )
    expect(screen.getByText(/录音保存尚未确认/)).toBeInTheDocument()
    expect(document.getElementById('capture-interrupted-banner')).toBeNull()
  })

  it.each(['with_gaps', 'failed'])('reports each sleep audio source when the round is %s', (state) => {
    const failed = state === 'failed'
    const recordings = ['system', 'microphone'].map((source) => ({
      id: `round:${source}`,
      epoch: 'round',
      source,
      state: failed ? 'recording' : source === 'system' ? 'saved' : 'missing',
    }))
    const snapshot: MeetingSnapshot = {
      meeting: {
        id: 'm-both', title: '双音源休眠', state: 'active', input_kind: 'live',
        capture: { interrupted_code: 'system_sleep', interrupted_epoch: 'round' },
        capture_epochs: { round: { state } },
        recordings,
      },
      speech_gaps: recordings.map((track) => ({
        code: 'system_sleep', source: track.source, capture_epoch: 'round',
        recording_state: track.state, epoch_state: state,
      })),
      segments: [], questions: [], documents: [],
    }
    render(<MeetingView {...buildMeetingViewProps(snapshot, {
      ready: true, meetingId: 'm-both', captureState: 'stopped', audioSource: 'both',
    })} />)
    if (failed) {
      expect(document.getElementById('capture-interrupted-banner')?.textContent).toContain('录音保存异常')
      expect(screen.getAllByText(/系统休眠导致本轮收听中断（录音保存异常）/)).toHaveLength(2)
    } else {
      expect(screen.getByText(/\[电脑声音\].*休眠前录音已保存/)).toBeInTheDocument()
      expect(screen.getByText(/\[麦克风\].*未录到有效音频/)).toBeInTheDocument()
    }
  })

  it.each([
    'normal', 'revised', 'transient failure', 'manual retry', 'multiple pages', 'first page pending',
  ])('backfills disjoint transcript windows and prunes retractions: %s', async (scenario) => {
    const originalFetch = globalThis.fetch
    const previousHash = window.location.hash
    const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__

    window.location.hash = '#meeting/m-gap-test'
    window.__ZSJH_WORKBENCH_ACCESS__ = 'fixture-gap-code'

    const all431 = Array.from({ length: 431 }, (_, idx) => ({
      id: `seg-${idx + 1}`,
      segment_id: `seg-${idx + 1}`,
      event_seq: idx + 1,
      transcript_order: idx + 1,
      source: 'system',
      text: `断层验证第${idx + 1}句`,
      speaker: '发言人',
    }))
    let jumped = false
    let gapRequests = 0
    let releaseFirstPage: () => void = () => {}
    const requestedUrls: string[] = []

    const mockedFetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      requestedUrls.push(url)
      const json = (payload: unknown) =>
        new Response(JSON.stringify(payload), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      if (url.includes('/live/v2/home')) {
        return json({
          server_time: 1_765_000_000,
          member: { id: 'owner-1', role: 'owner' },
          meetings: [{ id: 'm-gap-test', title: '超长断层会议', state: 'active' }],
          materials: [],
        })
      }
      if (url.includes('/live/v2/settings')) {
        return json({ revision: 1, editable: true, speech: { live_provider: 'apple_local' } })
      }
      if (url.includes('/live/v2/meetings/m-gap-test/snapshot')) {
        if (!jumped) {
          return json({
            server_time: 1_765_000_001,
            meeting: { id: 'm-gap-test', title: '超长断层会议', state: 'active' },
            segments: all431.slice(181, 301),
            transcript_page: { has_more: true, next_before: 182, retracted_ids: [] },
            questions: [],
            documents: [],
          })
        }
        return json({
          server_time: 1_765_000_010,
          meeting: { id: 'm-gap-test', title: '超长断层会议', state: 'active' },
          segments: scenario === 'revised'
            ? [...all431.slice(311, 430), { ...all431[249], revision: 2, event_seq: 432, text: '第250句修订' }]
            : all431.slice(311, 431),
          transcript_page: {
            has_more: true,
            next_before: 312,
            retracted_ids: ['seg-100', 'seg-305'],
          },
          questions: [],
          documents: [],
        })
      }
      if (url.includes('/live/v2/meetings/m-gap-test/segments?before=182')) {
        if (scenario === 'first page pending') {
          await new Promise<void>((resolve) => { releaseFirstPage = resolve })
        }
        return json({
          segments: all431.slice(61, 181),
          has_more: true,
          next_before: 62,
        })
      }
      if (url.endsWith('/segments?before=62')) {
        return json({ segments: all431.slice(0, 61), has_more: false, next_before: null })
      }
      if (url.includes('/live/v2/meetings/m-gap-test/segments?before=312&after=301')) {
        gapRequests++
        if ((scenario === 'transient failure' && gapRequests === 1) ||
            (scenario === 'manual retry' && gapRequests <= 2)) {
          return new Response(JSON.stringify({ error: '暂时不可用' }), { status: 503 })
        }
        if (scenario === 'multiple pages') {
          return json({ segments: all431.slice(306, 311), has_more: true, next_before: 307 })
        }
        return json({ segments: all431.slice(301, 311), has_more: false, next_before: null })
      }
      if (url.includes('/segments?before=307&after=301')) {
        return json({
          segments: all431.slice(301, 306),
          has_more: false,
          next_before: null,
        })
      }
      return json({})
    }) as typeof fetch
    globalThis.fetch = mockedFetch

    let unmount: (() => void) | undefined
    const origClientHeight = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientHeight')
    Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable: true, get: () => 60_000 })
    try {
      ;({ unmount } = render(<App />))

      await waitFor(() => expect(document.querySelector('[data-segment-id="seg-182"]')).toBeInTheDocument())
      expect(screen.getByText('断层验证第182句')).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: /查看更早发言/ }))
      if (scenario !== 'first page pending') {
        await waitFor(() => expect(document.querySelector('[data-segment-id="seg-100"]')).toBeInTheDocument())
        expect(screen.getByText('断层验证第100句')).toBeInTheDocument()
      }

      jumped = true
      window.dispatchEvent(
        new CustomEvent('zsjh-meeting-dirty', { detail: { meetingId: 'm-gap-test' } }),
      )

      await waitFor(() => expect(document.querySelector('[data-segment-id="seg-430"]')).toBeInTheDocument())
      expect(screen.getByText('断层验证第430句')).toBeInTheDocument()
      if (scenario === 'first page pending') {
        releaseFirstPage()
        await waitFor(() => expect(document.querySelector('[data-segment-id="seg-62"]')).toBeInTheDocument())
        expect(screen.getByText('断层验证第62句')).toBeInTheDocument()
        expect(screen.getByText('断层验证第301句')).toBeInTheDocument()
      }
      if (scenario === 'revised') {
        expect(screen.getByText('第250句修订')).toBeInTheDocument()
        expect(screen.queryByText('断层验证第250句')).not.toBeInTheDocument()
      }
      if (scenario === 'manual retry') {
        // Avoid repeatedly scanning hundreds of transcript rows while the retry timer is pending.
        const retry = await waitFor(() => {
          expect(gapRequests).toBe(2)
          return screen.getByRole('button', { name: /重试补齐发言/ })
        }, { timeout: 5000 })
        fireEvent.click(retry)
      }
      if (scenario === 'transient failure') {
        await waitFor(() => expect(gapRequests).toBe(2), { timeout: 5000 })
      }
      // The multi-page case must yield to both fetches before checking the full transcript.
      await waitFor(() => expect(document.querySelector('[data-segment-id="seg-302"]')).toBeInTheDocument())
      expect(screen.getByText('断层验证第302句')).toBeInTheDocument()
      expect(screen.queryByText(/重试补齐发言/)).not.toBeInTheDocument()
      expect(screen.getByText('断层验证第311句')).toBeInTheDocument()
      expect(requestedUrls.some((u) => u.includes('/segments?before=312&after=301'))).toBe(true)
      expect(screen.queryByText('断层验证第100句')).not.toBeInTheDocument()
      expect(screen.queryByText('断层验证第305句')).not.toBeInTheDocument()
      if (scenario === 'multiple pages') {
        fireEvent.click(screen.getByRole('button', { name: /查看更早发言/ }))
        await waitFor(() => expect(document.querySelector('[data-segment-id="seg-1"]')).toBeInTheDocument())
        expect(screen.getByText('断层验证第1句')).toBeInTheDocument()
      }
    } finally {
      releaseFirstPage()
      unmount?.()
      if (origClientHeight) {
        Object.defineProperty(HTMLElement.prototype, 'clientHeight', origClientHeight)
      } else {
        delete (HTMLElement.prototype as unknown as Record<string, unknown>).clientHeight
      }
      if (globalThis.fetch === mockedFetch) {
        globalThis.fetch = originalFetch
        window.location.hash = previousHash
        window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
      }
    }
  }, 15_000)

  it('enforces SpeechConsentDialog checkbox, vocabulary URL, and both-to-single re-consent', async () => {
    const settings: ServiceSettingsResponse = {
      revision: 3,
      editable: true,
      speech: {
        live_provider: 'dashscope',
        file_provider: 'deepseek',
        custom_hotwords: ['海若', 'Vera'],
        providers: {
          dashscope: {
            base_url: 'https://dashscope.example',
            destinations: {
              live: 'wss://dashscope.example/api-ws/v1/inference',
              vocabulary: 'https://dashscope.example/api/v1/services/audio/asr/customization',
            },
          },
          deepseek: {
            destinations: { file: 'https://deepseek.example/v1/tools/asr' },
          },
        },
      },
    }

    const liveScope = computeSpeechUploadScope(settings, 'live', ['system'])
    const { unmount: unmountDialog, rerender: rerenderDialog } = render(
      <SpeechConsentDialog
        open={true}
        onOpenChange={vi.fn()}
        scope={liveScope}
        onConfirm={vi.fn(async () => {})}
      />,
    )

    expect(
      screen.getByText('https://dashscope.example/api/v1/services/audio/asr/customization'),
    ).toBeInTheDocument()
    const liveConfirmBtn = screen.getByRole('button', { name: '允许并开始收听' })
    expect(liveConfirmBtn).toBeDisabled()
    fireEvent.click(screen.getByRole('checkbox'))
    expect(liveConfirmBtn).toBeEnabled()

    const fileScope = computeSpeechUploadScope(settings, 'file', ['file'])
    rerenderDialog(
      <SpeechConsentDialog
        open={true}
        onOpenChange={vi.fn()}
        scope={fileScope}
        onConfirm={vi.fn(async () => {})}
      />,
    )
    const fileConfirmBtn = screen.getByRole('button', { name: '允许并继续转写' })
    expect(fileConfirmBtn).toBeDisabled()
    fireEvent.click(screen.getByRole('checkbox'))
    expect(fileConfirmBtn).toBeEnabled()
    unmountDialog()

    const originalFetch = globalThis.fetch
    const previousHash = window.location.hash
    const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__
    const previousNative = window.__ZSJH_NATIVE__
    const previousWebkit = window.webkit

    window.location.hash = '#meeting/m-narrow'
    window.__ZSJH_WORKBENCH_ACCESS__ = 'fixture-narrow-code'
    window.__ZSJH_NATIVE__ = {
      ready: true,
      canStart: true,
      canSelectSource: true,
      captureState: 'idle',
      audioSource: 'system',
      speechLiveProvider: 'dashscope',
    }
    const nativeCalls: Array<Record<string, unknown>> = []
    window.webkit = {
      messageHandlers: {
        workbench: {
          postMessage: (msg: Record<string, unknown>) => {
            nativeCalls.push(msg)
          },
        },
      },
    }

    const authPutBodies: Array<Record<string, unknown>> = []
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString()
      const json = (payload: unknown) =>
        new Response(JSON.stringify(payload), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      if (url.includes('/live/v2/home')) {
        return json({
          server_time: 1_765_000_000,
          member: { id: 'owner-1', role: 'owner' },
          meetings: [{ id: 'm-narrow', title: '双切单确认测试', state: 'active' }],
          materials: [],
        })
      }
      if (url.includes('/live/v2/settings')) {
        return json(settings)
      }
      if (url.includes('/live/v2/meetings/m-narrow/speech-authorization') && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body || '{}')) as Record<string, unknown>
        authPutBodies.push(body)
        return json({
          state: 'authorized',
          provider: 'dashscope',
          sources: body.sources,
          destination: 'wss://dashscope.example/api-ws/v1/inference',
          vocabulary_destination:
            'https://dashscope.example/api/v1/services/audio/asr/customization',
          custom_hotwords: ['海若', 'Vera'],
        })
      }
      if (url.includes('/live/v2/meetings/m-narrow/snapshot')) {
        return json({
          server_time: 1_765_000_002,
          meeting: {
            id: 'm-narrow',
            title: '双切单确认测试',
            state: 'active',
            data_scope: 'real',
            input_kind: 'live',
            speech_authorization: {
              state: 'authorized',
              provider: 'dashscope',
              destination: 'wss://dashscope.example/api-ws/v1/inference',
              vocabulary_destination:
                'https://dashscope.example/api/v1/services/audio/asr/customization',
              sources: ['microphone', 'system'],
              custom_hotwords: ['海若', 'Vera'],
            },
          },
          segments: [],
          questions: [],
          documents: [],
        })
      }
      return json({})
    }) as typeof fetch

    try {
      const { unmount } = render(<App />)
      const startBtn = await screen.findByRole('button', { name: '开始收听' })
      fireEvent.click(startBtn)

      expect(nativeCalls.some((c) => c.action === 'startCapture')).toBe(false)
      expect(await screen.findByText('允许本场上传音频？')).toBeInTheDocument()

      const dialogConfirm = screen.getByRole('button', { name: '允许并开始收听' })
      expect(dialogConfirm).toBeDisabled()
      fireEvent.click(screen.getByRole('checkbox', { name: '同意上传上述音源进行实时转写' }))
      expect(dialogConfirm).toBeEnabled()
      fireEvent.click(dialogConfirm)

      await waitFor(() => expect(authPutBodies).toHaveLength(1))
      expect(authPutBodies[0].sources).toEqual(['system'])
      await waitFor(() =>
        expect(nativeCalls).toContainEqual({
          action: 'startCapture',
          meetingId: 'm-narrow',
          audioSource: 'system',
        }),
      )
      unmount()
    } finally {
      globalThis.fetch = originalFetch
      window.location.hash = previousHash
      window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
      window.__ZSJH_NATIVE__ = previousNative
      window.webkit = previousWebkit
    }
  })

  it.each([false, true])('recovers summary 503 while background polling is %s', async (polling) => {
    const originalFetch = globalThis.fetch
    const previousHash = window.location.hash
    const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__

    window.location.hash = '#meeting/m-sum-503?view=summary'
    window.__ZSJH_WORKBENCH_ACCESS__ = 'fixture-sum-code'

    let snapshotCount = 0
    let summaryAttempt = 0
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      const json = (payload: unknown, status = 200) =>
        new Response(JSON.stringify(payload), {
          status,
          headers: { 'Content-Type': 'application/json' },
        })
      if (url.includes('/live/v2/home')) {
        return json({
          server_time: 1_765_000_000,
          member: { id: 'owner-1', role: 'owner' },
          meetings: [{ id: 'm-sum-503', title: '纪要 503 恢复测试', state: 'ended' }],
          materials: [],
        })
      }
      if (url.includes('/live/v2/settings')) {
        return json({ revision: 1, editable: true, speech: { live_provider: 'apple_local' } })
      }
      if (url.includes('/live/v2/meetings/m-sum-503/snapshot')) {
        snapshotCount++
        return json({
          server_time: 1_765_000_005,
          meeting: {
            id: 'm-sum-503',
            title: '纪要 503 恢复测试',
            state: 'ended',
            summary: { state: 'completed', generation: 1 },
            base_files: { summary: { hash: 'sum-h1', path: '03-会议纪要.md' } },
          },
          segments: [],
          questions: polling ? [{ id: 'q-busy', title: '后台任务', state: 'running', version: snapshotCount }] : [],
          documents: [],
        })
      }
      if (url.includes('/live/v2/meetings/m-sum-503/files/summary')) {
        summaryAttempt += 1
        if (summaryAttempt <= (polling ? 1 : 2)) {
          return json({ error: '纪要文件暂时被占用 (503)' }, 503)
        }
        return json({ content: '# 恢复成功后的正式会议纪要' })
      }
      return json({})
    }) as typeof fetch

    try {
      const { unmount } = render(<App />)

      await waitFor(() => {
        expect(document.getElementById('summary-load-error')).not.toBeNull()
      })
      expect(screen.getByText('会议纪要读取失败')).toBeInTheDocument()
      expect(screen.queryByText('会议纪要尚未生成')).not.toBeInTheDocument()

      await waitFor(() => expect(summaryAttempt).toBe(2), { timeout: 3000 })
      if (polling) expect(snapshotCount).toBeGreaterThan(1)
      else fireEvent.click(screen.getByRole('button', { name: '重试读取' }))

      await waitFor(() =>
        expect(screen.getByText(/恢复成功后的正式会议纪要/)).toBeInTheDocument(),
      )
      expect(document.getElementById('summary-load-error')).toBeNull()

      unmount()
    } finally {
      globalThis.fetch = originalFetch
      window.location.hash = previousHash
      window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
    }
  })

  it('distinguishes enabling the master switch from submitting historical learning', async () => {
    const before = { enabled: false, recipient: { recipient_id: 'public-fixture' },
      meetings: [{ meeting_id: 'synthetic-1', title: '合成会议' }] }
    const saved = { ...before, enabled: true }
    const api = vi.fn().mockResolvedValueOnce(saved)
    const updated = vi.fn()
    render(<BusinessMemoryConfirmDialog open mode={{ kind: 'enable' }}
      snapshot={before as never} api={api} onClose={vi.fn()} onUpdated={updated} />)
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(updated).toHaveBeenCalledWith(saved, '业务记忆已启用，未提交往期补学。'))
    expect(api).toHaveBeenCalledTimes(1)
    expect(api.mock.calls[0][1].body).toEqual({
      recipient_id: 'public-fixture', enabled: true, artifact_contract: 1,
    })
  })

  it('preserves untouched rights but explicitly sends a withdrawal when the owner unchecks one', async () => {
    const saved = { enabled: true, recipient_match: true, learning_consent: true,
      recipient: { recipient_id: 'public-fixture' }, meetings: [] }
    const api = vi.fn().mockResolvedValue(saved)
    render(<BusinessMemoryConfirmDialog open mode={{ kind: 'enable' }} existingHistory
      snapshot={saved} api={api} onClose={vi.fn()} onUpdated={vi.fn()} />)
    const history = screen.getByRole('checkbox', { name: /往期问答默认/ })
    expect(history).toBeChecked()
    expect(screen.getByRole('checkbox', { name: /今后新完成/ })).toBeChecked()
    fireEvent.click(history)
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(api).toHaveBeenCalledTimes(1))
    expect(api.mock.calls[0][1].body).toEqual({ recipient_id: 'public-fixture', enabled: true,
      artifact_contract: 1, allow_history_questions: false })
  })

  it('does not silently add archive authorization in the standalone backfill dialog', async () => {
    const snapshot = { enabled: true, recipient: { recipient_id: 'public-fixture' },
      meetings: [{ meeting_id: 'synthetic-1', title: '合成会议' }] }
    const api = vi.fn().mockResolvedValueOnce(snapshot)
    render(<BusinessMemoryConfirmDialog open mode={{ kind: 'backfill' }}
      snapshot={snapshot as never} api={api} onClose={vi.fn()} onUpdated={vi.fn()} />)
    expect(screen.getByRole('checkbox', { name: /追加纪要/ })).not.toBeChecked()
    const meeting = screen.getByRole('checkbox', { name: '合成会议' })
    expect(meeting).not.toBeChecked()
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    expect(api).not.toHaveBeenCalled()
    fireEvent.click(meeting)
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(api).toHaveBeenCalledWith('/live/v2/settings/business-memory/backfill', {
      method: 'POST', body: { recipient_id: 'public-fixture', meeting_ids: ['synthetic-1'] },
    }))
  })

  it('does not use historical suggestions or a previous recipient selection as backfill consent', async () => {
    const base = { enabled: true, reauth_candidate_ids: ['synthetic-old'],
      meetings: [{ meeting_id: 'synthetic-old', title: '合成往期会议' }] }
    const first = { ...base, recipient: { recipient_id: 'old-fixture', name: '旧模型' } }
    const next = { ...base, recipient: { recipient_id: 'new-fixture', name: '新模型', base_url: 'https://current.invalid/v1' } }
    const api = vi.fn().mockResolvedValue(next)
    const props = { open: true, mode: { kind: 'enable' } as const, api, onClose: vi.fn(), onUpdated: vi.fn() }
    const view = render(<BusinessMemoryConfirmDialog {...props} snapshot={first as never} />)
    expect(screen.getByRole('checkbox', { name: '合成往期会议' })).not.toBeChecked()
    fireEvent.click(screen.getByRole('checkbox', { name: '合成往期会议' }))
    view.rerender(<BusinessMemoryConfirmDialog {...props} snapshot={next as never} />)
    expect(screen.getByText('https://current.invalid/v1')).toBeVisible()
    expect(screen.getByRole('checkbox', { name: /追加学习纪要/ })).not.toBeChecked()
    expect(screen.getByRole('checkbox', { name: '合成往期会议' })).not.toBeChecked()
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(props.onUpdated).toHaveBeenCalledOnce())
    expect(api).toHaveBeenCalledTimes(1)
    expect(api.mock.calls[0][1].body.recipient_id).toBe('new-fixture')
  })

  it.each([false, true])('shows current-scope restart without replaying anything before confirmation (new grant: %s)', async (newGrant) => {
    const api = vi.fn().mockResolvedValueOnce({
      state: 'outcome_unknown', source_changed: true, restart_required: true, requires_source_authorization: newGrant,
      retry_token: 'b'.repeat(64), recipient_name: '合成当前服务', recipient_interface: 'https://current.invalid',
      uses_archive: !newGrant,
    }).mockResolvedValueOnce({ state: 'done', published: 1 })
    render(<MeetingLearning api={api} meetingId="fixture" />)
    fireEvent.click(await screen.findByRole('button', { name: '核对当前学习范围' }))
    expect(screen.getByText(/从头学习，不使用上次未完成的内容/)).toBeVisible()
    expect(screen.getByText(/current.invalid/)).toBeVisible()
    expect(Boolean(screen.queryByText(/纪要线索、人工修订和查证引文/))).toBe(!newGrant)
    const confirm = screen.getByRole('button', { name: '确认重新学习' })
    expect(confirm).toBeDisabled()
    expect(api).toHaveBeenCalledTimes(1)
    if (newGrant) expect(screen.getByText(/取消排除没有授权发送/)).toBeVisible()
    fireEvent.click(screen.getByRole('checkbox', { name: /我同意/ }))
    fireEvent.click(confirm)
    await screen.findByText(/本轮关联 1 条记忆/)
    expect(api).toHaveBeenLastCalledWith('/live/v2/meetings/fixture/memory-learning/retry',
      expect.objectContaining({ method: 'POST', body: { confirm_resend: true, retry_token: 'b'.repeat(64) } }))
    expect(api).toHaveBeenCalledTimes(2)
  })

  it('does not describe an unrecorded legacy scope as a user exclusion', async () => {
    const api = vi.fn().mockResolvedValue({
      state: 'needs_source_authorization', restart_required: true, requires_source_authorization: true,
      source_authorization_reason: 'legacy_unrecorded', retry_token: 'd'.repeat(64),
      recipient_name: '合成服务', recipient_interface: 'https://current.invalid', uses_archive: false,
    })
    render(<MeetingLearning api={api} meetingId="legacy-fixture" />)
    expect(await screen.findByText(/升级前的学习授权未能核实/)).toBeVisible()
    expect(screen.queryByText(/取消排除/)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '核对当前学习范围' }))
    expect(screen.getByRole('button', { name: '确认重新学习' })).toBeDisabled()
    expect(api).toHaveBeenCalledTimes(1)
  })

  it.each([
    ['definite rejection', new ApiError('不符合补学条件', 409), /未加入补学/],
    ['unknown result', new Error('offline'), /是否加入补学尚未确认/],
  ] as const)('keeps confirmed master permission when backfill has a %s', async (_case, error, copy) => {
    const before = { enabled: false, recipient: { recipient_id: 'public-fixture' },
      meetings: [{ meeting_id: 'synthetic-1', title: '合成会议' }] }
    const saved = { ...before, enabled: true }
    const api = vi.fn().mockResolvedValueOnce(saved).mockRejectedValueOnce(error)
    const updated = vi.fn()
    render(<BusinessMemoryConfirmDialog open mode={{ kind: 'enable' }}
      snapshot={before as never} api={api} onClose={vi.fn()} onUpdated={updated} />)
    fireEvent.click(screen.getByRole('button', { name: '选最近 5 场' }))
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(updated).toHaveBeenCalledTimes(1))
    expect(updated.mock.calls[0][0]).toBe(saved)
    expect(updated.mock.calls[0][1]).toMatch(/^业务记忆已启用/)
    expect(updated.mock.calls[0][1]).toMatch(copy)
    expect(api.mock.calls.map(c => [c[0], c[1].method])).toEqual([
      ['/live/v2/settings/business-memory', 'PUT'], ['/live/v2/settings/business-memory/backfill', 'POST'],
    ])
  })

  it('offers a separate confirmation for a reopened meeting without failed work', async () => {
    const mid = 'reopened-fixture', path = '/live/v2/meetings/' + mid + '/memory-learning'
    const api = vi.fn(async (url: string, opts?: { method?: string; body?: unknown }) => {
      if (url === '/live/v2/settings/business-memory') return { enabled: true, entries: [],
        sources: [{ meeting_id: mid, title: '合成恢复会议', status: 'needs_source_authorization',
          requires_source_authorization: true }] }
      if (url === path) return { state: 'needs_source_authorization', restart_required: true,
        requires_source_authorization: true, previous_completed: true, retry_token: 'c'.repeat(64),
        recipient_name: '当前合成服务', recipient_interface: 'https://gateway.invalid', uses_archive: false }
      if (url === path + '/retry' && opts?.method === 'POST') return { state: 'done', published: 1, previous_completed: true }
      return {}
    })
    render(<MemorySettingsTab api={api as never} customHotwords={[]}
      onPromoteCustomHotwords={vi.fn()} onOpenCustomHotwords={vi.fn()}
      onOpenTranscriptSource={vi.fn()} onOpenSummaryRevision={vi.fn()} />)
    fireEvent.click(await screen.findByText(/学习记录 \(1\)/))
    fireEvent.click(screen.getByRole('button', { name: '核对本场学习授权' }))
    fireEvent.click(await screen.findByRole('button', { name: '核对当前学习范围' }))
    expect(screen.getByText(/仅按本次核对的范围学习/)).toBeVisible()
    expect(screen.getByText(/曾完成旧版学习/)).toBeVisible()
    expect(screen.queryByText(/纪要线索、人工修订和查证引文/)).not.toBeInTheDocument()
    const submit = screen.getByRole('button', { name: '确认重新学习' })
    expect(submit).toBeDisabled()
    expect(api.mock.calls.filter(c => c[1]?.method === 'POST')).toHaveLength(0)
    fireEvent.click(screen.getByRole('checkbox', { name: /我同意授权上述接口/ }))
    fireEvent.click(submit)
    await screen.findByText(/本轮关联 1 条记忆/)
    expect(api.mock.calls.filter(c => c[1]?.method === 'POST').map(c => c[0])).toEqual([path + '/retry'])
  })

  it('offers the settings retry through the same scoped receipt as meeting details', async () => {
    const mid = 'synthetic-1', path = '/live/v2/meetings/' + mid + '/memory-learning'
    const api = vi.fn(async (url: string, opts?: { method?: string; body?: unknown }) => {
      if (url === '/live/v2/settings/business-memory') return { enabled: true, entries: [],
        sources: [{ meeting_id: mid, title: '合成会议', status: 'failed', error: 'outcome_unknown' }] }
      if (url === path) return { state: 'outcome_unknown', retry_token: 'a'.repeat(64),
        recipient_name: '合成服务', recipient_interface: 'https://gateway.invalid', uses_archive: false }
      if (url === path + '/retry' && opts?.method === 'POST') return { state: 'empty' }
      return {}
    })
    render(<MemorySettingsTab api={api as never} customHotwords={[]}
      onPromoteCustomHotwords={vi.fn()} onOpenCustomHotwords={vi.fn()}
      onOpenTranscriptSource={vi.fn()} onOpenSummaryRevision={vi.fn()} />)
    fireEvent.click(await screen.findByText(/学习记录 \(1\)/))
    fireEvent.click(screen.getByRole('button', { name: '查看重试范围' }))
    fireEvent.click(await screen.findByRole('button', { name: '重试本场学习' }))
    const confirm = screen.getByRole('button', { name: '确认重试' })
    expect(confirm).toBeDisabled()
    expect(api.mock.calls.filter(c => c[1]?.method === 'POST')).toHaveLength(0)
    fireEvent.click(screen.getByRole('checkbox', { name: /我同意向上述接口/ }))
    fireEvent.click(confirm)
    await screen.findByText(/本轮未关联记忆/)
    expect(api.mock.calls.filter(c => c[1]?.method === 'POST').map(c => [c[0], c[1]?.body]))
      .toEqual([[path + '/retry', { retry_token: 'a'.repeat(64), confirm_resend: true }]])
  })

  it('hides no-op 继续 button when learning job is auto-paused and guides user to enable auto-learning', async () => {
    const putPayloads: Array<Record<string, unknown>> = []
    let learningPaused = true

    const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
      if (path === '/live/v2/settings/business-memory' && opts?.method === 'PUT') {
        putPayloads.push(opts.body ?? {})
        learningPaused = Boolean(opts.body?.learning_paused)
        return {
          enabled: Boolean(opts.body?.enabled),
          learning_paused: learningPaused,
          entries: [],
          sources: [
            {
              meeting_id: 'm-auto-paused',
              title: '系统自动暂停会议',
              status: learningPaused ? 'paused' : 'queued',
              paused_by_user: false,
            },
          ],
        }
      }
      if (path === '/live/v2/settings/business-memory') {
        return {
          enabled: true,
          learning_paused: learningPaused,
          entries: [],
          sources: [
            {
              meeting_id: 'm-auto-paused',
              title: '系统自动暂停会议',
              status: learningPaused ? 'paused' : 'queued',
              paused_by_user: false,
            },
          ],
        }
      }
      return { meetings: [] }
    })

    render(
      <MemorySettingsTab
        api={api as never}
        customHotwords={[]}
        onPromoteCustomHotwords={vi.fn(async () => ({ addedCount: 0, totalCount: 0 }))}
        onOpenCustomHotwords={vi.fn()}
        onOpenTranscriptSource={vi.fn()}
        onOpenSummaryRevision={vi.fn()}
      />,
    )

    await waitFor(() =>
      expect(
        screen.getByText('自动学习已关闭，任务已暂停：系统自动暂停会议'),
      ).toBeInTheDocument(),
    )
    expect(screen.queryByRole('button', { name: '恢复学习队列' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '立即停止' })).toBeInTheDocument()

    const enableAutoBtn = screen.getByRole('button', { name: '开启自动学习' })
    fireEvent.click(enableAutoBtn)
    expect(await screen.findByText('开启业务记忆授权')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '确认授权' }))
    await waitFor(() => expect(putPayloads).toHaveLength(1))
    expect(putPayloads[0]).toMatchObject({ enabled: true, learn_future: true })
    expect(await screen.findByText('排队中：系统自动暂停会议')).toBeVisible()
  })

  it.each([
    ['empty sources', [], 'https://deepseek.example/v1/tools/asr', true],
    ['changed destination', ['file'], 'https://old.example/v1/tools/asr', true],
    ['exact file scope', ['file'], 'https://deepseek.example/v1/tools/asr', false],
    ['changed digest', ['file'], 'https://deepseek.example/v1/tools/asr', true],
  ] as const)(
    'validates cloud file breakpoint resume consent scope (%s)',
    async (_label, authSources, authDest, requiresReconsent) => {
      const originalFetch = globalThis.fetch
      const previousHash = window.location.hash
      const previousAccess = window.__ZSJH_WORKBENCH_ACCESS__
      const previousNative = window.__ZSJH_NATIVE__
      const previousWebkit = window.webkit

      window.location.hash = '#meeting/m-file-resume'
      window.__ZSJH_WORKBENCH_ACCESS__ = 'fixture-file-resume'
      window.__ZSJH_NATIVE__ = {
        ready: true,
        captureState: 'idle',
        speechFileProvider: 'deepseek',
        audioFile: {
          id: 'file-local-1',
          name: 'recorded.m4a',
          durationMS: 180_000,
          bytes: 4096,
          digest: 'digest-abc',
        },
      }
      const nativeCalls: Array<Record<string, unknown>> = []
      window.webkit = {
        messageHandlers: {
          workbench: {
            postMessage: (msg: Record<string, unknown>) => {
              nativeCalls.push(msg)
            },
          },
        },
      }
      const authPuts: Array<Record<string, unknown>> = []

      globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString()
        const json = (payload: unknown) =>
          new Response(JSON.stringify(payload), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        if (url.includes('/live/v2/home')) {
          return json({
            server_time: 1_765_000_000,
            member: { id: 'owner-1', role: 'owner' },
            meetings: [{ id: 'm-file-resume', title: '断点续传校验', state: 'active', input_kind: 'audio_file' }],
            materials: [],
          })
        }
        if (url.includes('/live/v2/settings')) {
          return json({
            revision: 4,
            editable: true,
            speech: {
              live_provider: 'apple_local',
              file_provider: 'deepseek',
              providers: {
                deepseek: { destinations: { file: 'https://deepseek.example/v1/tools/asr' } },
              },
            },
          })
        }
        if (url.includes('/live/v2/meetings/m-file-resume/speech-authorization') && init?.method === 'PUT') {
          const body = JSON.parse(String(init.body || '{}')) as Record<string, unknown>
          authPuts.push(body)
          return json({
            state: 'authorized',
            provider: 'deepseek',
            kind: 'file',
            destination: 'https://deepseek.example/v1/tools/asr',
            sources: body.sources,
          })
        }
        if (url.includes('/live/v2/meetings/m-file-resume/snapshot')) {
          return json({
            server_time: 1_765_000_005,
            meeting: {
              id: 'm-file-resume',
              title: '断点续传校验',
              state: 'active',
              data_scope: 'real',
              input_kind: 'audio_file',
              speech_authorization: {
                state: 'authorized',
                provider: 'deepseek',
                kind: 'file',
                destination: authDest,
                audio_digest: _label === 'changed digest' ? 'digest-other' : 'digest-abc',
                sources: [...authSources],
              },
              recordings: [
                { id: 'imp-1:file', epoch: 'imp-1', source: 'file', state: 'saved', duration_ms: 180_000 },
              ],
              audio_import: {
                import_id: 'imp-1',
                file_name: 'recorded.m4a',
                state: 'failed',
                provider: 'deepseek',
                processed_ms: 60_000,
                failed_at_ms: 60_000,
                duration_ms: 180_000,
                audio_digest: 'digest-abc',
                error: '网络抖动',
              },
            },
            segments: [],
            questions: [],
            documents: [],
          })
        }
        return json({})
      }) as typeof fetch

      try {
        const { unmount } = render(<App />)
        const resumeBtn = await screen.findByRole('button', { name: '继续导入（从 01:00）' })
        fireEvent.click(resumeBtn)

        if (requiresReconsent) {
          expect(nativeCalls.some((c) => c.action === 'resumeAudioImport')).toBe(false)
          expect(await screen.findByText('允许上传音频继续转写？')).toBeInTheDocument()
          const confirmBtn = screen.getByRole('button', { name: '允许并继续转写' })
          expect(confirmBtn).toBeDisabled()
          fireEvent.click(screen.getByRole('checkbox', { name: '同意上传选定文件进行转写' }))
          expect(confirmBtn).toBeEnabled()
          fireEvent.click(confirmBtn)
          await waitFor(() => expect(authPuts).toHaveLength(1))
          expect(authPuts[0]).toMatchObject({ provider: 'deepseek', kind: 'file', sources: ['file'], audio_digest: 'digest-abc' })
        } else {
          expect(screen.queryByText('允许上传音频继续转写？')).not.toBeInTheDocument()
          expect(authPuts).toHaveLength(0)
        }

        await waitFor(() =>
          expect(nativeCalls).toContainEqual({
            action: 'resumeAudioImport',
            meetingId: 'm-file-resume',
            fileId: 'file-local-1',
          }),
        )
        unmount()
      } finally {
        globalThis.fetch = originalFetch
        window.location.hash = previousHash
        window.__ZSJH_WORKBENCH_ACCESS__ = previousAccess
        window.__ZSJH_NATIVE__ = previousNative
        window.webkit = previousWebkit
      }
    },
  )
})

describe('one current answer across transcript, list, dossier and document', () => {
  const origin = { segment_id: 'ask', revision: 1 }
  const card: QuestionRecord = {
    id: 'q', version: 2, generation: 4, meeting_id: 'm', title: '合成问题', state: 'completed',
    artifact_id: 'doc', anchor_ref: origin, source_refs: [origin],
    result: {
      brief: { short_answer: '青穹短答' }, evidence_status: 'supported', answer: '青穹正文',
      original_evidence: { url: 'https://example.com/old', label: '青穹原链' },
      sources: [{ title: '青穹来源', url: 'https://example.com/old' }],
      meeting_evidence: [{ segment_id: 'proof', revision: 2, quote: '蓝色' }],
    },
    short_answer: '扁平旧答', answer: '扁平旧文', claims: [{ text: '扁平旧引', source_id: 'flat', quote: '扁平旧摘' }],
    original_url: 'https://example.com/flat', evidence_status: 'mixed',
  }
  const snapshot: MeetingSnapshot = {
    meeting: { id: 'm', state: 'ended', title: '合成验收', permissions: { model: false, search: false, auto_search: false } },
    questions: [card], documents: [], transcript_page: { revision_epoch: 1 },
    segments: [{ meeting_id: 'm', type: 'transcript.final', source: 'system', ...origin, text: '请查颜色。' }],
  }
  const view = (q = card, extra: Partial<React.ComponentProps<typeof MeetingView>> = {}) =>
    <MeetingView {...buildMeetingViewProps({ ...snapshot, questions: [q] }, null, {
      layout: 'b', selectedQuestionId: 'q', authGeneration: 3, evidenceCurrent: () => true, localApi: vi.fn(), ...extra,
    })} />

  it('shows the current short answer in all three places, hides it during retry, recovers a new answer only', () => {
    const { rerender } = render(view())
    expect(screen.getAllByText('青穹短答')).toHaveLength(3)
    expect(screen.getByText('青穹原链')).toBeInTheDocument()
    expect(screen.queryByText(/扁平/)).toBeNull()
    for (const state of ['queued', 'running', 'paused', 'cancelled', 'failed', 'outcome_unknown']) {
      rerender(view({ ...card, generation: 5, state }))
      expect(screen.queryByText(/青穹|有来源支持|扁平|依据已变化/)).toBeNull()
      expect(document.querySelector('a[href*="example.com"]')).toBeNull()
    }
    rerender(view({ ...card, state: 'outcome_unknown', error: '连接中断' }))
    expect(screen.getByText('连接中断')).toBeInTheDocument()
    expect(screen.getAllByText('结果待确认')).toHaveLength(3)
    rerender(view({ ...card, generation: 6, result: { answer: '合成新答正文', short_answer: '绿芽新答' } }))
    expect(screen.getAllByText('绿芽新答')).toHaveLength(3)
    expect(screen.queryByText(/青穹|扁平|多方观点并存/)).toBeNull()
  })

  it('distinguishes unloaded evidence from a known revision conflict, withdrawal, snapshot failure and logout', () => {
    const { rerender } = render(view())
    expect(screen.getAllByText('青穹短答')).toHaveLength(3)
    for (const transcript_page of [{ revision_epoch: 2, retracted_ids: ['proof'] },
      { revision_epoch: 2, changes: [{ segment_id: 'proof', revision: 3, source: 'system', text: '' }] }]) {
      rerender(view(card, { snapshot: { ...snapshot, transcript_page } }))
      expect(screen.queryByText(/青穹|有来源支持/)).toBeNull()
      expect(screen.getByText(/原回答依据已变化/)).toBeInTheDocument()
    }
    for (const extra of [{ evidenceCurrent: () => false }, { snapshotFailed: true }, { awaitingRefresh: () => true }]) {
      rerender(view(card, extra))
      expect(screen.queryByText(/青穹|有来源支持|修改与操作|重新查证/)).toBeNull()
    }
  })

  it('shows the finished post-meeting edit even when the previous pause left resume_queued set', () => {
    const paused = { ...card, state: 'paused', generation: 5, resume_queued: true }
    const { rerender } = render(view(paused))
    expect(screen.queryByText('青穹短答')).toBeNull()
    const edit = { ...paused, version: 3, generation: 6, manual_requested: true, state: 'queued', result: null }
    rerender(view(edit))
    expect(screen.queryByText('青穹短答')).toBeNull()
    const progress = { version: 3, generation: 6, started_at: 10 }
    rerender(view({ ...edit, state: 'running', lease_id: 'active', progress }))
    expect(screen.getAllByText('查证中')).toHaveLength(3)
    const finished = { ...edit, state: 'completed', stage: '已保存', progress: { ...progress, finished_at: 14 },
      result: { answer: '手动修订后确认的答案', brief: { short_answer: '青穹新答' }, evidence_status: 'model_explanation' } }
    for (const conflict of [{ lease_id: 'active' }, { progress }, { progress: { ...progress, generation: 4, finished_at: 14 } }]) {
      rerender(view({ ...finished, ...conflict }))
      expect(screen.queryByText(/青穹新答|手动修订后确认/)).toBeNull()
    }
    rerender(view(finished))
    expect(screen.getAllByText('青穹新答')).toHaveLength(3)
    expect(screen.getByText('手动修订后确认的答案')).toBeInTheDocument()
    expect(screen.queryByText(/青穹短答|结果待确认/)).toBeNull()
  })

  it('checks the current snapshot rather than a cached search badge', () => {
    render(view({ ...card, generation: 5, state: 'failed' }, {
      fullSearchOpen: true, searchQuery: '合成', searchResult: {
        questions: [card], segments: [], more_questions: false, more_segments: false,
        segment_offset: 0, question_offset: 0, question_total: 1, segment_total: 0,
      },
    }))
    const pane = document.getElementById('meeting-search-panel')
    expect(pane).toHaveTextContent('查证失败')
    expect(pane).not.toHaveTextContent('已完成')
  })

  it('rejects empty results and weak legacy identities even if they carry an old link or memory', () => {
    const { rerender } = render(view())
    for (const change of [{ state: 'done' }, { state: 'answered', generation: undefined, meeting_id: undefined },
      { result: {} }, { result: null }, { result: { original_evidence: { url: 'https://example.com/old' } } }]) {
      const q = { ...card, memory_used: [{ id: 'x', text: '旧记忆' }], ...change }
      rerender(view(q))
      expect(screen.queryByText(/青穹|有来源支持|扁平|已完成/)).toBeNull()
      rerender(view(q, { detailTab: 'sources' }))
      expect(screen.queryByText(/旧记忆/)).toBeNull()
      expect(document.querySelector('a[href*="example.com"]')).toBeNull()
    }
  })

  it('never repeats an insufficient badge within one card', () => {
    render(view({ ...card, state: 'insufficient', result: { answer: '合成不足正文', short_answer: '信息不足', evidence_status: 'insufficient' } }))
    expect(screen.getAllByText('证据不足')).toHaveLength(3)
    expect(screen.getAllByText('信息不足')).toHaveLength(3)
  })

  const doc = { id: 'doc', meeting_id: 'm', question_id: 'q', question_version: 2, state: 'saved',
    hash: '69daf87e1d784ec8329dad0add6a3a51acd56fbe753a3355d816e6b118050ab0', basis_stale: false }
  const response = (generation: number) => ({ content: '当前正文', document: {
    ...doc, content: '当前正文', question_generation: generation, on_disk: true, externally_modified: false,
  } })
  type LocalApiArgs = Parameters<NonNullable<React.ComponentProps<typeof MeetingView>['localApi']>>
  function reader(api: (...args: LocalApiArgs) => unknown, generation = 4, available = true, question = card) {
    const q = { ...question, generation }
    return view(q, { detailTab: 'document',
      localApi: <T,>(...args: LocalApiArgs) => api(...args) as Promise<T>,
      evidenceCurrent: () => available,
      snapshot: { ...snapshot, questions: [q], documents: [{ ...doc, content: '快照旧文' }] } })
  }

  it('rejects late, aborted reads even when IDs/version/hash are reused; never falls back to inline content', async () => {
    const { webcrypto } = await vi.importActual<{ webcrypto: Crypto }>('node:crypto')
    vi.stubGlobal('crypto', webcrypto)
    const api = vi.fn()
    let resolve!: (value: unknown) => void
    api.mockImplementationOnce(() => new Promise(done => { resolve = done })).mockResolvedValueOnce(response(5))
    try {
      const { rerender } = render(reader(api))
      expect(screen.queryByText(/快照旧文|另存/)).toBeNull()
      rerender(reader(api, 5))
      expect(api.mock.calls[0][1].signal.aborted).toBe(true)
      expect(api.mock.calls[1][1].fresh).toBe(true)
      expect(await screen.findByText('当前正文')).toBeInTheDocument()
      resolve({ ...response(4), content: '过期首轮' })
      await waitFor(() => expect(screen.getByText('另存 .md')).toBeInTheDocument())
      rerender(reader(api, 5, false))
      expect(screen.queryByText(/当前正文|快照旧文|另存/)).toBeNull()
      rerender(reader(api, 6, true, { ...card, state: 'outcome_unknown' }))
      expect(api).toHaveBeenCalledTimes(2)
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('verifies actual body bytes against the registered hash and never exports a mismatch', async () => {
    const { webcrypto } = await vi.importActual<{ webcrypto: Crypto }>('node:crypto')
    vi.stubGlobal('crypto', webcrypto)
    try {
      const data = response(4)
      const api = vi.fn().mockResolvedValue({ content: '旧版正文', document: { ...data.document, content: '旧版正文' } })
      render(reader(api))
      expect(await screen.findByText(/无法核对本轮 Markdown/)).toBeInTheDocument()
      expect(screen.queryByText(/旧版正文|另存/)).toBeNull()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it.each([{ question_generation: 3 }, { question_generation: undefined }, { question_version: 1 }, { meeting_id: 'other' },
    { question_id: 'other' }, { id: 'other' }, { state: 'save_failed' }, { on_disk: false }, { externally_modified: true },
    { basis_stale: true }, { hash: 'different' }, { content: '登记旧文' }])('refuses unsafe artifact %o', async fields => {
    const data = response(4)
    const api = vi.fn().mockResolvedValue({ ...data, document: { ...data.document, ...fields } })
    render(reader(api))
    expect(await screen.findByText(/无法核对本轮 Markdown/)).toBeInTheDocument()
    expect(screen.queryByText(/当前正文|快照旧文|登记旧文|另存/)).toBeNull()
  })
})

it('only exposes speaker review on the isolated native owner snapshot and unmounts stale grants', async () => {
  const snapshot: MeetingSnapshot = {meeting:{id:'sqa',title:'隔离合成会',state:'active',data_scope:'synthetic'},
    capabilities:{speaker_attribution_review:true,speaker_attribution_version:1},segments:[],questions:[],documents:[]}
  const api=vi.fn(async <T,>(path:string)=>(path==='/live/v2/speaker-privacy-status'?{available:true,stamp:'a'.repeat(64)}:{state:'off',authorization_version:1,items:[]}) as T)
  const base=buildMeetingViewProps(snapshot,null,{authGeneration:1,evidenceCurrent:()=>true,localApi:api as NonNullable<React.ComponentProps<typeof MeetingView>['localApi']>,
    readingEvidenceReady:true})
  const el=render(<MeetingView {...base} />)
  expect(await screen.findByRole('button',{name:'校对本场发言人'})).toBeVisible()
  for (const override of [{isOwner:false},{nativeAvailable:false},{readingEvidenceReady:false},{snapshotFailed:true},
    {snapshot:{...snapshot,meeting:{...snapshot.meeting,data_scope:'real'}}},
    {snapshot:{...snapshot,capabilities:{}}},{snapshot:{...snapshot,capabilities:{speaker_attribution_review:true}}}]) {
    el.rerender(<MeetingView {...base} {...override}/>)
    expect(screen.queryByRole('button',{name:'校对本场发言人'})).toBeNull()
  }
  expect(api.mock.calls.every(([path])=>path==='/live/v2/speaker-privacy-status')).toBe(true)
  el.rerender(<MeetingView {...base}/>)
  fireEvent.click(await screen.findByRole('button',{name:'校对本场发言人'}))
  await screen.findByText('本场分人：关闭')
  el.rerender(<MeetingView {...base} snapshot={{...snapshot,capabilities:{speaker_attribution_review:true,speaker_attribution_version:2}}}/>)
  expect(screen.queryByText('本场分人：关闭')).toBeNull()
})
