import { act, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { describe, expect, it, vi } from 'vitest'
import { AiSettingsTab } from '../components/settings/AiSettingsTab'
import { ApiError } from '../lib/api'
import type { ServiceSettingsResponse } from '../lib/types'

const initial = {
  revision: 8,
  editable: true,
  keep_original_caf: true,
  model: {
    provider: 'openai_compatible',
    name: 'fixture',
    base_url: 'https://gateway.invalid/a',
    enabled: false,
    api_key_configured: true,
  },
  search: {
    provider: 'tavily',
    base_url: 'https://search.invalid',
    enabled: true,
    api_key_configured: true,
    use_model_key: false,
  },
}
const tested = { ...initial, revision: 9, model: { ...initial.model, enabled: true } }
function mount(settings: ServiceSettingsResponse = initial) {
  const api = vi.fn()
  const onCheck = vi.fn()
  const onShowReport = vi.fn()
  const reload = vi.fn()
  let refresh!: () => void
  function Host({ owner }: { owner: boolean }) {
    const [current, setCurrent] = useState(settings)
    refresh = () => setCurrent({ ...current })
    return (
      <AiSettingsTab
        onboarding
        settings={current}
        isOwner={owner}
        api={api}
        onCheck={onCheck}
        onSettingsUpdated={setCurrent}
        onReload={reload}
        onShowReport={onShowReport}
      />
    )
  }
  const view = render(<Host owner />)
  return {
    api,
    onCheck,
    onShowReport,
    view,
    reload,
    refresh: () => act(refresh),
    revoke: () => view.rerender(<Host owner={false} />),
  }
}
const button = (name: string) => screen.getByRole('button', { name })
const model = () => button('测试并保存文字模型')
const search = () => button('测试并保存搜索服务')
const input = (id: string) => document.getElementById('service-' + id) as HTMLInputElement
const change = (id: string, value: string) => fireEvent.change(input(id), { target: { value } })
const click = async (node: HTMLElement) =>
  act(async () => {
    fireEvent.click(node)
  })

describe('first-run service checks', () => {
  it('does not report an enabled search preference as usable without an effective key', async () => {
    const { api } = mount({
      ...initial,
      search: { ...initial.search, effective_key_configured: false },
      capabilities: { search_enabled: false },
    })
    await click(button('重新载入'))
    expect(screen.getByText('当前网页查证未启用。')).toBeVisible()
    expect(api).not.toHaveBeenCalled()
  })

  it('saves the exact tested snapshot and separately requires citable search evidence', async () => {
    const { api, onCheck } = mount()
    expect(screen.queryByText('保存模型与搜索设置')).toBeNull()
    expect(screen.queryByText('配置网页查证（可选）')).toBeNull()
    expect(screen.getByText(/gateway.invalid\/a\/chat\/completions/)).toBeVisible()
    const draft = 'your-test-value'
    change('model-key', draft)
    fireEvent.submit(input('model-key').form!)
    expect(api).not.toHaveBeenCalled()
    api.mockResolvedValueOnce({ ok: true }).mockResolvedValueOnce(tested)
    await click(model())
    const body = api.mock.calls[0][1].body
    expect(body).toMatchObject({
      revision: 8,
      keep_original_caf: true,
      model: { enabled: true, api_key: draft },
      search: { enabled: true, base_url: initial.search.base_url, api_key: null },
    })
    expect(api.mock.calls[1]).toEqual(['/live/v2/settings', { method: 'PUT', body, timeoutMs: 15000 }])
    expect(onCheck).toHaveBeenLastCalledWith('model', 'saved')
    expect(input('model-key')).toHaveValue('')
    await click(button('配置网页查证（可选）'))
    expect(screen.getByText(/Python official documentation/)).toBeVisible()
    for (const evidence of [{ result_count: 2, source_count: 0 }, { result_count: 0 }]) {
      api.mockResolvedValueOnce({ ok: true, ...evidence })
      await click(search())
      expect(onCheck).toHaveBeenLastCalledWith('search', 'S01')
      expect(screen.getByText(/没有可引用原文/)).toBeVisible()
    }
    expect(screen.queryByText('测试并保存搜索服务')).toBeNull()
    change('search-key', 'updated-fixture')
    api.mockResolvedValueOnce({ ok: true, warning: true, source_count: 1 })
    await click(search())
    expect(onCheck).toHaveBeenLastCalledWith('search', 'S01')
    expect(api.mock.calls.filter(([, opts]) => opts.method === 'PUT')).toHaveLength(1)
    api.mockResolvedValueOnce({ ok: true, source_count: 2 }).mockResolvedValueOnce({ ...tested, revision: 10 })
    await click(search())
    expect(api.mock.calls.at(-1)?.[1].body).toBe(api.mock.calls.at(-2)?.[1].body)
    expect(api.mock.calls.at(-1)?.[1].body.model.api_key).toBeNull()
    expect(onCheck).toHaveBeenLastCalledWith('search', 'saved')
    expect(screen.getByText(/2 份可引用原文/)).toBeVisible()
  })

  it.each(['model-url', 'model-name', 'revoke', 'exit'])('drops a late model result after %s', async (action) => {
    const { api, onCheck, view, revoke } = mount()
    let finish!: (value: unknown) => void
    api.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    change('model-key', 'draft-fixture')
    await click(model())
    if (action === 'exit') view.unmount()
    else if (action === 'revoke') revoke()
    else change(action, action === 'model-url' ? 'https://gateway.invalid/b' : 'changed')
    await act(async () => {
      finish({ ok: true })
    })
    expect(api).toHaveBeenCalledOnce()
    expect(onCheck).not.toHaveBeenCalledWith('model', 'saved')
    if (action === 'model-url') {
      expect(input('model-key')).toHaveValue('')
      expect(model()).toBeDisabled()
    }
  })

  it('requires consent to pause shared search and never forwards the old key to a new model address', async () => {
    const { api } = mount({
      ...initial,
      model: { ...initial.model, name: 'deepseek-flash', provider: 'deepseek' },
      search: { ...initial.search, provider: 'deepseek', base_url: initial.model.base_url, use_model_key: true },
    })
    change('model-url', 'https://gateway.invalid/other')
    expect(model()).toBeDisabled()
    change('model-key', 'draft-fixture')
    expect(model()).toBeDisabled()
    await click(screen.getByLabelText(/同意在模型保存成功后暂停/))
    expect(model()).toBeEnabled()
    api.mockResolvedValueOnce({ ok: false })
    await click(model())
    expect(api).toHaveBeenCalledOnce()
    expect(api.mock.calls[0][1].body.search).toMatchObject({ enabled: false, use_model_key: false, api_key: null })
  })

  it('cancels search save when changing provider and does not carry the draft to another recipient', async () => {
    const { api } = mount()
    api.mockResolvedValueOnce({ ok: true }).mockResolvedValueOnce(tested)
    await click(model())
    await click(button('配置网页查证（可选）'))
    change('search-key', 'draft-fixture')
    let finish!: (value: unknown) => void
    api.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    await click(search())
    expect(input('search-provider')).toBeDisabled()
    expect(button('收起网页查证')).toBeDisabled()
    expect(input('model-key')).toBeDisabled()
    expect(button('停止等待')).toBeEnabled()
    change('search-provider', 'exa')
    await act(async () => {
      finish({ ok: true, source_count: 1 })
    })
    expect(api).toHaveBeenCalledTimes(3)
    expect(input('search-key')).toHaveValue('')
    expect(search()).toBeDisabled()
  })

  it.each([
    [401, 'M01', '身份验证'],
    [403, 'M01', '调用权限'],
    [429, 'M02', '限流'],
    [402, 'M02', '余额'],
    [408, 'M02', '超时'],
    [503, 'M02', '网络'],
  ])('classifies %i without leaking raw service messages or retrying', async (status, code, hint) => {
    const { api, onCheck } = mount()
    api.mockResolvedValueOnce({ ok: false, message: 'private-fixture', error_details: { http_status: status } })
    await click(model())
    expect(onCheck).toHaveBeenLastCalledWith('model', code)
    expect(screen.getByRole('status')).toHaveTextContent(hint as string)
    expect(screen.getByRole('status')).not.toHaveTextContent('private-fixture')
    expect(api).toHaveBeenCalledOnce()
    expect(model()).toBeEnabled()
  })

  it('ignores a late success after stopping a potentially billed request', async () => {
    const { api } = mount()
    let complete!: (result: { ok: boolean }) => void
    api.mockReturnValueOnce(
      new Promise((resolve) => {
        complete = resolve
      }),
    )
    await click(model())
    expect(input('model-key')).toBeDisabled()
    expect(button('重新载入')).toBeDisabled()
    await click(button('停止等待'))
    expect(api.mock.calls[0][1].signal.aborted).toBe(true)
    await act(async () => complete({ ok: true }))
    expect(api).toHaveBeenCalledOnce()
    expect(screen.getByText(/已停止等待/)).toBeVisible()
    expect(model()).toBeEnabled()
  })

  it('automatically masks and can clear a newly typed key without clearing a saved key', () => {
    vi.useFakeTimers()
    try {
      const { api } = mount()
      change('model-key', 'draft-fixture')
      fireEvent.click(button('显示 10 秒'))
      expect(input('model-key')).toHaveAttribute('type', 'text')
      act(() => vi.advanceTimersByTime(10000))
      expect(input('model-key')).toHaveAttribute('type', 'password')
      fireEvent.click(button('清空输入'))
      expect(input('model-key')).toHaveValue('')
      expect(api).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not apply a delayed paste after changing address', async () => {
    const previous = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
    let finish!: (text: string) => void
    const readText = vi.fn().mockReturnValue(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { readText } })
    try {
      mount()
      expect(readText).not.toHaveBeenCalled()
      await click(button('粘贴'))
      expect(readText).toHaveBeenCalledOnce()
      change('model-url', 'https://new.invalid/v1')
      await act(async () => {
        finish('stale-fixture')
      })
      expect(input('model-key')).toHaveValue('')
      expect(model()).toBeDisabled()
    } finally {
      if (previous) Object.defineProperty(navigator, 'clipboard', previous)
      else Reflect.deleteProperty(navigator, 'clipboard')
    }
  })

  it('keeps the tested model and unfinished search draft after an equivalent read', async () => {
    const { api, refresh } = mount()
    api.mockResolvedValueOnce({ ok: true }).mockResolvedValueOnce(tested)
    await click(model())
    await click(button('配置网页查证（可选）'))
    change('search-key', 'synthetic')
    refresh()
    expect(input('search-key')).toHaveValue('synthetic')
    expect(api).toHaveBeenCalledTimes(2)
  })

  it('keeps search accessible after an unconfirmed save when the same model revision is reloaded', async () => {
    const { api, reload, refresh } = mount()
    api.mockResolvedValueOnce({ ok: true }).mockResolvedValueOnce(tested)
    await click(model())
    await click(button('配置网页查证（可选）'))
    api.mockResolvedValueOnce({ ok: true, source_count: 1 }).mockRejectedValueOnce(new TypeError('interrupted'))
    await click(search())
    expect(search()).toBeDisabled()
    reload.mockImplementationOnce(refresh)
    await click(button('重新载入'))
    expect(search()).toBeEnabled()
    expect(screen.getByText(/当前网页查证已启用/)).toHaveTextContent('https://search.invalid')
    expect(api).toHaveBeenCalledTimes(4)
  })

  it('requires manual reconciliation when saving was not acknowledged', async () => {
    const { api, onCheck, reload } = mount()
    api.mockResolvedValueOnce({ ok: true }).mockRejectedValueOnce(new TypeError('interrupted'))
    await click(model())
    expect(api).toHaveBeenCalledTimes(2)
    expect(onCheck).toHaveBeenLastCalledWith('model', 'M02')
    expect(screen.getByRole('status')).toHaveTextContent('保存结果未确认')
    expect(model()).toBeDisabled()
    reload.mockRejectedValueOnce(new TypeError('offline')).mockResolvedValueOnce(undefined)
    await click(button('重新载入'))
    expect(model()).toBeDisabled()
    await click(button('重新载入'))
    expect(model()).toBeEnabled()
    expect(api).toHaveBeenCalledTimes(2)
    expect(screen.queryByText('配置网页查证（可选）')).toBeNull()
  })

  it('uses structured timeout evidence even if the explanation mentions rate limiting', async () => {
    const { api } = mount()
    api.mockRejectedValueOnce(new ApiError('不等同于上游限流。', 400, { error_details: { code: 'read_timeout' } }))
    await click(model())
    expect(screen.getByRole('status')).toHaveTextContent('请求超时')
    expect(screen.getByRole('status')).not.toHaveTextContent('服务限流')
  })

  it('uses upstream HTTP details and stops after two failures until the draft changes', async () => {
    const { api, onCheck, onShowReport } = mount()
    api.mockRejectedValue(new ApiError('未通过', 400, { error_details: { http_status: 402 } }))
    await click(model())
    expect(screen.getByRole('status')).toHaveTextContent('余额')
    expect(onCheck).toHaveBeenLastCalledWith('model', 'M02')
    await click(model())
    expect(screen.queryByText('测试并保存文字模型')).toBeNull()
    await click(button('预览脱敏报告'))
    expect(onShowReport).toHaveBeenCalledOnce()
    expect(api).toHaveBeenCalledTimes(2)
    change('model-name', 'another-fixture')
    expect(model()).toBeEnabled()
  })
})
