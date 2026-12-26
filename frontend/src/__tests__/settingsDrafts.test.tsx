import React, { useState } from 'react'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { AudioSettingsTab } from '../components/settings/AudioSettingsTab'
import { FeishuSettingsTab } from '../components/settings/FeishuSettingsTab'
import type { FeishuSettingsPayload, ServiceSettingsResponse } from '../lib/types'

type RequestOptions = { method?: string; body?: Record<string, unknown> }

function feishuPayload(revision: number): FeishuSettingsPayload {
  return {
    settings: {
      revision, enabled: true, folder_token: 'fixture-folder', folder_name: '合成原文件夹',
      chat_id: 'fixture-chat', chat_name: '合成原通知群',
    },
    pending: { items: [{ id: 'pending-fixture', title: '合成待确认' }], more: false },
    jobs: [],
  }
}

describe('Feishu scoped settings draft', () => {
  it('refreshes an unsent receipt list without replacing a changed folder or selected chat', async () => {
    const saved = feishuPayload(2)
    const updated = { ...saved, jobs: [{ id: 'job', title: '合成任务回执', state: 'sent' }] }
    let snapshot = saved
    const api = vi.fn(async (path: string, opts?: RequestOptions) => {
      if (path.split('?')[0].endsWith('/status')) return { authorized: true, user_name: '合成账号', configured: true }
      if (path.endsWith('/chats')) return { items: [{ id: 'fresh-chat', name: '合成新通知群' }] }
      if (path.endsWith('/settings') && opts?.method === 'PUT') return {
        ...updated, settings: { ...updated.settings, revision: 3, chat_id: 'fresh-chat', chat_name: '合成新通知群' },
      }
      if (path.endsWith('/settings')) return snapshot
      throw new Error('Unexpected fixture request: ' + path)
    })
    render(<FeishuSettingsTab api={api as never} />)
    await screen.findByText('已连接 · 合成账号')
    fireEvent.change(screen.getByLabelText('云文档保存位置'), { target: { value: 'fixture-new-folder' } })
    fireEvent.change(screen.getByPlaceholderText('输入群名称搜索'), { target: { value: '合成' } })
    fireEvent.click(screen.getByRole('button', { name: '搜索群聊' }))
    await screen.findByRole('option', { name: '合成新通知群' })
    fireEvent.change(screen.getByRole('option', { name: '合成新通知群' }).closest('select')!, { target: { value: 'fresh-chat' } })

    snapshot = updated
    fireEvent.click(screen.getByRole('button', { name: '刷新状态' }))
    await screen.findByText('最近同步记录 (1)')
    expect(api).toHaveBeenCalledWith('/live/v2/feishu/status?refresh=1')
    expect(screen.getByLabelText('云文档保存位置')).toHaveValue('fixture-new-folder')
    expect(screen.getByRole('option', { name: '合成新通知群', selected: true })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '核对内容与接收方' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '保存飞书设置' }))
    await screen.findByText('飞书同步设置已保存。')
    expect(api).toHaveBeenCalledWith('/live/v2/feishu/settings', {
      method: 'PUT',
      body: { revision: 2, enabled: true, folder: 'fixture-new-folder', chat_id: 'fresh-chat', chat_name: '合成新通知群' },
    })
  })

  it.each(['configuration', 'account'])('cannot save the stale draft after %s changes', async (changed) => {
    let snapshot = feishuPayload(3)
    let userName = '合成账号'
    const api = vi.fn(async (path: string) => {
      if (path.endsWith('/status')) return { authorized: true, user_name: '合成账号', configured: true }
      if (path.endsWith('/status?refresh=1')) return { authorized: true, user_name: userName, configured: true }
      if (path.endsWith('/settings')) return snapshot
      throw new Error('Unexpected fixture request: ' + path)
    })
    render(<FeishuSettingsTab api={api as never} />)
    await screen.findByText('已连接 · 合成账号')
    const folder = screen.getByLabelText('云文档保存位置')
    fireEvent.change(folder, { target: { value: 'fixture-uncommitted' } })
    if (changed === 'configuration') snapshot = feishuPayload(4)
    else userName = '合成新账号'
    fireEvent.click(screen.getByRole('button', { name: '刷新状态' }))
    await screen.findByText(/草稿仍保留/)
    expect(folder).toHaveValue('fixture-uncommitted')
    expect(screen.getByRole('button', { name: '保存飞书设置' })).toBeDisabled()
    expect(screen.getByRole('button', { name: '检查文件夹' })).toBeDisabled()
    fireEvent.submit(folder.closest('form')!)
    expect(api.mock.calls.every(([, opts]: [string, RequestOptions?]) => !opts?.method)).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: '放弃草稿并重新载入' }))
    await waitFor(() => expect(folder).toHaveValue(''))
    expect(screen.queryByText(/草稿仍保留/)).not.toBeInTheDocument()
    expect(api.mock.calls.filter(([path]) => path.endsWith('/status?refresh=1'))).toHaveLength(2)
  })

  it('shows an unverified account after a refresh error and recovers without losing edits', async () => {
    let failed = true
    const api = vi.fn(async (path: string) => {
      if (path.endsWith('/settings')) return feishuPayload(3)
      if (failed && path.endsWith('/status?refresh=1')) throw new Error('合成服务不可用')
      return { authorized: true, user_name: '合成账号', configured: true }
    })
    render(<FeishuSettingsTab api={api as never} />)
    await screen.findByText('已连接 · 合成账号')
    const folder = screen.getByLabelText('云文档保存位置')
    fireEvent.change(folder, { target: { value: 'fixture-folder-new' } })
    fireEvent.click(screen.getByRole('button', { name: '刷新状态' }))
    await screen.findByText(/暂时无法核实飞书账号/)
    expect(screen.queryByText('已连接 · 合成账号')).toBeNull()
    expect(screen.getByRole('button', { name: '保存飞书设置' })).toBeDisabled()
    failed = false
    fireEvent.click(screen.getByRole('button', { name: '刷新状态' }))
    await screen.findByText('已连接 · 合成账号')
    expect(folder).toHaveValue('fixture-folder-new')
    expect(screen.getByRole('button', { name: '保存飞书设置' })).toBeEnabled()
  })

  it('rechecks the current account before announcing a successful device login', async () => {
    const api = vi.fn(async (path: string) => {
      if (path.endsWith('/settings')) return feishuPayload(3)
      if (path.endsWith('/auth/start')) return { verification_url: 'https://accounts.feishu.cn/device' }
      if (path.endsWith('/auth/poll')) return { authorized: true }
      if (path.endsWith('/status?refresh=1')) return { authorized: false, configured: true, message: '合成账号未能核实' }
      return { authorized: true, user_name: '合成旧账号', configured: true }
    })
    render(<FeishuSettingsTab api={api as never} />)
    await screen.findByText('已连接 · 合成旧账号')
    fireEvent.click(screen.getByRole('button', { name: '重新授权' }))
    fireEvent.click(await screen.findByRole('button', { name: '我已完成授权' }))
    await screen.findByText('合成账号未能核实')
    expect(screen.queryByText('飞书账号已连接。')).toBeNull()
    expect(screen.queryByText('已连接 · 合成旧账号')).toBeNull()
  })
})

const audioSettings: ServiceSettingsResponse = {
  revision: 7,
  editable: true,
  speech: {
    live_provider: 'apple_local', file_provider: 'apple_local', fallback_to_apple: true,
    custom_hotwords: ['合成原热词'],
    providers: { dashscope: { base_url: 'https://example.com', live_model: 'fixture-live', file_model: 'fixture-file' } },
  },
}

const fallbackOption = () => screen.getByLabelText(/自动回退/)
const cloudSelector = () => screen.getByLabelText('配置服务')
const cloudKey = () => screen.getByLabelText(/API Key/)
const cloudModel = () => screen.getByLabelText('实时模型')
const termInput = () => screen.getByLabelText('添加常驻专名热词')
const saveHotwords = () => screen.getByRole('button', { name: '保存热词' })
const saveAll = () => screen.getByRole('button', { name: '保存并使用' })

function AudioFixture({
  api, external, onReload = vi.fn().mockResolvedValue(undefined),
}: { api: unknown; external?: ServiceSettingsResponse; onReload?: () => Promise<void> }) {
  const [current, setCurrent] = useState(audioSettings)
  return <AudioSettingsTab api={api as never} settings={external ?? current} isOwner nativeAvailable
    nativeState={null} onSettingsUpdated={setCurrent} onReload={onReload} />
}

describe('independent audio settings drafts', () => {
  it('preserves routing and both provider drafts after a hotword-only save', async () => {
    const api = vi.fn(async (_path: string, opts?: RequestOptions) => ({
      ...audioSettings, revision: 8, speech: { ...audioSettings.speech, custom_hotwords: opts?.body?.custom_hotwords },
    }))
    render(<AudioFixture api={api} />)

    fireEvent.click(fallbackOption())
    fireEvent.change(cloudModel(), { target: { value: 'fixture-next-live' } })
    fireEvent.change(cloudSelector(), { target: { value: 'deepseek' } })
    fireEvent.change(cloudKey(), { target: { value: 'fixture-unsaved-deepseek' } })
    fireEvent.change(termInput(), { target: { value: '合成新热词' } })
    fireEvent.click(saveHotwords())
    await screen.findByText(/已保存 2 个本机常驻热词/)
    expect(api).toHaveBeenCalledTimes(1)
    expect(api).toHaveBeenCalledWith('/live/v2/settings/speech', {
      method: 'PUT',
      body: {
        revision: 7, live_provider: 'apple_local', file_provider: 'apple_local', fallback_to_apple: true,
        custom_hotwords: ['合成原热词', '合成新热词'],
      },
    })
    expect(screen.getByText('合成新热词')).toBeInTheDocument()
    expect(fallbackOption()).not.toBeChecked()
    expect(cloudKey()).toHaveValue('fixture-unsaved-deepseek')
    fireEvent.change(cloudSelector(), { target: { value: 'dashscope' } })
    expect(cloudModel()).toHaveValue('fixture-next-live')
    expect(saveAll()).toBeEnabled()
  })

  it('keeps the other provider draft when the selected provider and routing save', async () => {
    const api = vi.fn(async (_path: string, opts?: RequestOptions) => ({
      ...audioSettings,
      revision: 8,
      speech: {
        ...audioSettings.speech,
        fallback_to_apple: opts?.body?.fallback_to_apple,
        providers: { dashscope: { ...audioSettings.speech?.providers?.dashscope, live_model: 'fixture-saved-live' } },
      },
    }))
    render(<AudioFixture api={api} />)
    fireEvent.change(cloudSelector(), { target: { value: 'deepseek' } })
    fireEvent.change(cloudKey(), { target: { value: 'fixture-unsaved-deepseek' } })
    fireEvent.change(cloudSelector(), { target: { value: 'dashscope' } })
    fireEvent.change(cloudModel(), { target: { value: 'fixture-saved-live' } })
    fireEvent.click(fallbackOption())
    fireEvent.click(saveAll())
    await screen.findByText('语音转写设置已保存并生效。')
    expect(api).toHaveBeenCalledWith('/live/v2/settings/speech', expect.objectContaining({
      body: expect.objectContaining({ revision: 7, provider: 'dashscope', fallback_to_apple: false }),
    }))
    expect(cloudModel()).toHaveValue('fixture-saved-live')
    expect(fallbackOption()).not.toBeChecked()
    fireEvent.change(cloudSelector(), { target: { value: 'deepseek' } })
    expect(cloudKey()).toHaveValue('fixture-unsaved-deepseek')
  })

  it('does not attach an earlier speech test receipt to changed provider settings', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      const api = vi.fn(async (path: string, opts?: RequestOptions) => {
        if (path.endsWith('/speech/tests') && opts?.method === 'POST') return { test_id: 'fixture-probe' }
        if (path.endsWith('/speech/tests/fixture-probe')) return { status: 'passed', text: '合成验证结果' }
        if (path.endsWith('/speech') && opts?.method === 'PUT') throw new Error('请先用当前配置完成新测试')
        throw new Error('Unexpected fixture request: ' + path)
      })
      render(<AudioFixture api={api} />)
      fireEvent.change(cloudKey(), { target: { value: 'fixture-probe-key' } })
      fireEvent.click(screen.getByRole('button', { name: '测试实时转写' }))
      await waitFor(() => expect(api).toHaveBeenCalledWith('/live/v2/settings/speech/tests', expect.anything()))
      await act(async () => { await vi.advanceTimersByTimeAsync(500) })
      await screen.findByText('合成验证结果')
      fireEvent.change(cloudModel(), { target: { value: 'fixture-other-model' } })
      expect(screen.queryByText('合成验证结果')).not.toBeInTheDocument()

      fireEvent.click(saveAll())
      await screen.findByText('请先用当前配置完成新测试')
      expect(api).toHaveBeenCalledWith('/live/v2/settings/speech', {
        method: 'PUT', body: expect.objectContaining({ revision: 7, provider: 'dashscope', test_ids: {} }),
      })
      expect(cloudModel()).toHaveValue('fixture-other-model')
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not submit drafts against a newly observed revision', async () => {
    const api = vi.fn()
    const onReload = vi.fn().mockResolvedValue(undefined)
    const ui = render(<AudioFixture api={api} onReload={onReload} />)
    fireEvent.change(cloudModel(), { target: { value: 'fixture-drafted-model' } })
    fireEvent.change(termInput(), { target: { value: '合成未提交热词' } })
    ui.rerender(<AudioFixture api={api} external={{ ...audioSettings, revision: 9 }} onReload={onReload} />)
    expect(cloudModel()).toHaveValue('fixture-drafted-model')
    expect(termInput()).toHaveValue('合成未提交热词')
    expect(saveAll()).toBeDisabled()
    expect(saveHotwords()).toBeDisabled()
    expect(screen.getByRole('button', { name: '测试实时转写' })).toBeDisabled()
    fireEvent.submit(saveAll().closest('form')!)
    expect(api).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: '放弃草稿并重新载入' }))
    expect(onReload).toHaveBeenCalledTimes(1)
    expect(cloudModel()).toHaveValue('fixture-live')
    expect(termInput()).toHaveValue('')
  })
})
