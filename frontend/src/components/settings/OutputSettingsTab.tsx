import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Check, Trash2, X } from 'lucide-react'
import type { MemoryPreferenceRule, MemoryPreferencesResponse } from '../../lib/types'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'

type MemoryPreferenceCandidate = MemoryPreferencesResponse['candidates'][number]

const EMPTY_RULES: MemoryPreferenceRule[] = []
const EMPTY_CANDIDATES: MemoryPreferenceCandidate[] = []

const OutputRulesList = React.memo(function OutputRulesList({
  rules,
  isOwner,
  busy,
  onEdit,
  onDelete,
}: {
  rules: MemoryPreferenceRule[]
  isOwner: boolean
  busy: boolean
  onEdit: (rule: MemoryPreferenceRule) => void
  onDelete: (ruleId: string) => void
}) {
  const getItemKey = useCallback((idx: number) => rules[idx].id, [rules])
  const virtual = useVirtualWindow({
    count: rules.length,
    estimateSize: 48,
    itemGap: 8,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })

  if (rules.length === 0) {
    return (
      <div className="space-y-2">
        <p className="text-[13px] text-[var(--muted)]">暂无已保存偏好。</p>
      </div>
    )
  }

  const visible = virtual.isVirtualized
    ? rules.slice(virtual.startIndex, virtual.endIndex)
    : rules

  const rows = visible.map((rule) => (
    <div
      key={rule.id}
      ref={virtual.isVirtualized ? virtual.getItemRef(rule.id) : undefined}
      className="flex items-center justify-between gap-3 rounded-xl border border-[var(--line)] bg-[var(--panel)]/55 px-3.5 py-2.5 text-[13px]"
    >
      <div className="min-w-0">
        <span className="text-[11.5px] text-[var(--muted)] mr-2">
          {rule.kind === 'style' ? '写法' : rule.kind === 'alias' ? '项目别名' : '固定用词'}
        </span>
        <span className="font-medium text-[var(--text)]">
          {rule.label || [rule.key, rule.value].filter(Boolean).join(' → ')}
        </span>
      </div>
      {isOwner && (
        <div className="flex items-center gap-2 shrink-0">
          <button
            type="button"
            onClick={() => onEdit(rule)}
            className="text-[12px] text-[var(--accent-ink)] hover:underline"
          >
            编辑
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => onDelete(rule.id)}
            className="text-[var(--muted)] hover:text-[var(--danger)]"
            aria-label="删除偏好"
          >
            <Trash2 className="w-3.5 h-3.5" />
          </button>
        </div>
      )}
    </div>
  ))

  if (virtual.isVirtualized) {
    return (
      <div
        ref={virtual.scrollRef}
        className="max-h-[360px] overflow-y-auto vera-scroll pr-1"
      >
        <div
          className="space-y-2"
          style={{ paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }}
        >
          {rows}
        </div>
      </div>
    )
  }

  return <div className="space-y-2">{rows}</div>
})

const OutputCandidatesList = React.memo(function OutputCandidatesList({
  candidates,
  isOwner,
  busy,
  onAction,
}: {
  candidates: MemoryPreferenceCandidate[]
  isOwner: boolean
  busy: boolean
  onAction: (candidateId: string, action: 'confirm' | 'ignore') => void
}) {
  const getItemKey = useCallback((idx: number) => candidates[idx].id, [candidates])
  const virtual = useVirtualWindow({
    count: candidates.length,
    estimateSize: 60,
    itemGap: 8,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })

  if (candidates.length === 0) {
    return <p className="text-[13px] text-[var(--muted)]">暂无待确认偏好。</p>
  }

  const visible = virtual.isVirtualized
    ? candidates.slice(virtual.startIndex, virtual.endIndex)
    : candidates

  const rows = visible.map((cand) => (
    <div
      key={cand.id}
      ref={virtual.isVirtualized ? virtual.getItemRef(cand.id) : undefined}
      className="flex items-center justify-between gap-3 rounded-xl border border-[var(--line)] bg-[var(--panel)]/55 px-3.5 py-2.5 text-[13px]"
    >
      <div>
        <div className="font-medium text-[var(--text)]">
          {cand.label || [cand.key, cand.value].filter(Boolean).join(' → ')}
        </div>
        {cand.reason && <div className="text-[12px] text-[var(--muted)]">{cand.reason}</div>}
      </div>
      {isOwner && (
        <div className="flex items-center gap-1.5 shrink-0">
          <button
            type="button"
            disabled={busy}
            onClick={() => onAction(cand.id, 'confirm')}
            className="mac-btn-primary !h-[30px] !px-3 text-[12px]"
          >
            <Check className="w-3.5 h-3.5" />
            确认
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => onAction(cand.id, 'ignore')}
            className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
          >
            <X className="w-3.5 h-3.5" />
            忽略
          </button>
        </div>
      )}
    </div>
  ))

  if (virtual.isVirtualized) {
    return (
      <div
        ref={virtual.scrollRef}
        className="max-h-[360px] overflow-y-auto vera-scroll pr-1"
      >
        <div
          className="space-y-2"
          style={{ paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }}
        >
          {rows}
        </div>
      </div>
    )
  }

  return <div className="space-y-2">{rows}</div>
})

export function OutputSettingsTab({
  api,
  isOwner,
}: {
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }) => Promise<T>
  isOwner: boolean
}) {
  const [data, setData] = useState<MemoryPreferencesResponse | null>(null)
  const [kind, setKind] = useState<'style' | 'alias' | 'term'>('style')
  const [styleVal, setStyleVal] = useState('')
  const [keyVal, setKeyVal] = useState('')
  const [valueVal, setValueVal] = useState('')
  const [editingRuleId, setEditingRuleId] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const apiRef = useRef(api)
  apiRef.current = api

  const flattenedStyles = useMemo(
    () =>
      (data?.styles ?? []).flatMap((group) =>
        group.options && group.options.length > 0
          ? group.options.map((opt) => ({
              key: group.key,
              value: opt.value,
              label: `${group.label} · ${opt.label}`,
            }))
          : [
              {
                key: group.key || group.id || 'style',
                value: group.value || group.key,
                label: group.label,
              },
            ],
      ),
    [data?.styles],
  )

  const load = async () => {
    try {
      const res = await api<MemoryPreferencesResponse>('/live/v2/settings/memory')
      setData(res)
      const firstGroup = res.styles?.[0]
      const firstOpt = firstGroup?.options?.[0]
      if (!styleVal && firstGroup) {
        setStyleVal(
          firstOpt
            ? `${firstGroup.key}::${firstOpt.value}`
            : `${firstGroup.key}::${firstGroup.value || firstGroup.key}`,
        )
      }
    } catch (err) {
      setStatus(err instanceof Error ? err.message : '读取输出样式偏好失败')
    }
  }

  useEffect(() => {
    void load()
  }, [])

  const resetForm = () => {
    setEditingRuleId(null)
    setKeyVal('')
    setValueVal('')
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!isOwner || busy) return
    setBusy(true)
    setStatus('')
    try {
      const [parsedStyleKey, parsedStyleValue] = styleVal.split('::')
      const body =
        kind === 'style'
          ? { kind: 'style', key: parsedStyleKey || styleVal, value: parsedStyleValue || styleVal }
          : { kind, key: keyVal.trim(), value: valueVal.trim() }
      const res = editingRuleId
        ? await api<MemoryPreferencesResponse>(`/live/v2/settings/memory/${encodeURIComponent(editingRuleId)}`, {
            method: 'PATCH',
            body,
          })
        : await api<MemoryPreferencesResponse>('/live/v2/settings/memory', {
            method: 'POST',
            body,
          })
      setData(res)
      resetForm()
      setStatus('偏好已保存。')
    } catch (err) {
      setStatus(err instanceof Error ? err.message : '保存偏好失败')
    } finally {
      setBusy(false)
    }
  }

  const handleDeleteRule = useCallback(async (ruleId: string) => {
    setBusy(true)
    try {
      const res = await apiRef.current<MemoryPreferencesResponse>(
        `/live/v2/settings/memory/${encodeURIComponent(ruleId)}`,
        { method: 'DELETE', body: {} },
      )
      setData(res)
    } catch (err) {
      setStatus(err instanceof Error ? err.message : '删除失败')
    } finally {
      setBusy(false)
    }
  }, [])

  const handleCandidate = useCallback(async (candidateId: string, action: 'confirm' | 'ignore') => {
    setBusy(true)
    try {
      const res = await apiRef.current<MemoryPreferencesResponse>(
        `/live/v2/settings/memory/candidates/${encodeURIComponent(candidateId)}`,
        { method: 'POST', body: { action } },
      )
      setData(res)
    } catch (err) {
      setStatus(err instanceof Error ? err.message : '处理候选失败')
    } finally {
      setBusy(false)
    }
  }, [])

  const startEdit = useCallback((rule: MemoryPreferenceRule) => {
    setEditingRuleId(rule.id)
    setKind((rule.kind as 'style' | 'alias' | 'term') || 'style')
    if (rule.kind === 'style') {
      setStyleVal(`${rule.key || ''}::${rule.value || rule.style || ''}`)
    } else {
      setKeyVal(rule.key || '')
      setValueVal(rule.value || '')
    }
  }, [])

  return (
    <div className="space-y-5">
      {status && (
        <p role="status" className="text-[12.5px] text-[var(--body-ink)]">
          {status}
        </p>
      )}

      <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-4">
        <h2 className="text-[15px] font-semibold text-[var(--text)]">已保存的输出偏好</h2>

        <OutputRulesList
          rules={data?.rules ?? EMPTY_RULES}
          isOwner={isOwner}
          busy={busy}
          onEdit={startEdit}
          onDelete={handleDeleteRule}
        />

        {isOwner && (
          <form id="memory-rule-form" onSubmit={handleSubmit} className="pt-3.5 border-t border-[var(--line)] space-y-3">
            <div
              className={`grid grid-cols-1 gap-3 items-end ${
                kind === 'style'
                  ? 'md:grid-cols-[160px_minmax(0,1fr)_auto]'
                  : 'md:grid-cols-[148px_minmax(0,1fr)_minmax(0,1fr)_auto]'
              }`}
            >
              <div className="space-y-1">
                <label htmlFor="memory-rule-kind" className="text-[12px] font-medium text-[var(--muted)]">偏好类型</label>
                <select
                  id="memory-rule-kind"
                  value={kind}
                  onChange={(e) => setKind(e.target.value as 'style' | 'alias' | 'term')}
                  className="vera-select w-full"
                >
                  <option value="style">写法</option>
                  <option value="alias">项目别名</option>
                  <option value="term">固定用词</option>
                </select>
              </div>

              {kind === 'style' ? (
                <div className="space-y-1">
                  <label htmlFor="memory-rule-style" className="text-[12px] font-medium text-[var(--muted)]">写法</label>
                  <select
                    id="memory-rule-style"
                    value={styleVal}
                    disabled={flattenedStyles.length === 0}
                    onChange={(e) => setStyleVal(e.target.value)}
                    className="vera-select w-full"
                  >
                    {flattenedStyles.length === 0 ? (
                      <option value="">暂无可选写法</option>
                    ) : (
                      flattenedStyles.map((st) => {
                        const val = `${st.key}::${st.value}`
                        return (
                          <option key={val} value={val}>
                            {st.label}
                          </option>
                        )
                      })
                    )}
                  </select>
                </div>
              ) : (
                <>
                  <div className="space-y-1">
                    <label htmlFor="memory-rule-key" className="text-[12px] font-medium text-[var(--muted)]">
                      {kind === 'alias' ? '别名' : '原词'}
                    </label>
                    <input
                      id="memory-rule-key"
                      maxLength={80}
                      required
                      value={keyVal}
                      onChange={(e) => setKeyVal(e.target.value)}
                      className="vera-field"
                    />
                  </div>
                  <div className="space-y-1">
                    <label htmlFor="memory-rule-value" className="text-[12px] font-medium text-[var(--muted)]">
                      {kind === 'alias' ? '标准项目名' : '规范写法'}
                    </label>
                    <input
                      id="memory-rule-value"
                      maxLength={80}
                      required
                      value={valueVal}
                      onChange={(e) => setValueVal(e.target.value)}
                      className="vera-field"
                    />
                  </div>
                </>
              )}

              <div className="flex items-center gap-2">
                <button
                  type="submit"
                  disabled={busy || (kind === 'style' && !styleVal)}
                  className="mac-btn-primary !h-[36px]"
                >
                  {editingRuleId ? '保存修改' : '添加偏好'}
                </button>
                {editingRuleId && (
                  <button
                    type="button"
                    onClick={resetForm}
                    className="mac-btn-ghost !h-[36px]"
                  >
                    取消编辑
                  </button>
                )}
              </div>
            </div>
          </form>
        )}
      </section>

      <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-3">
        <div>
          <h2 className="text-[15px] font-semibold text-[var(--text)]">待确认的偏好</h2>
          <p className="text-[12.5px] text-[var(--muted)] mt-0.5">
            同一种写法在多场会议收到反馈后会出现在这里，确认后才会生效。
          </p>
        </div>
        <OutputCandidatesList
          candidates={data?.candidates ?? EMPTY_CANDIDATES}
          isOwner={isOwner}
          busy={busy}
          onAction={handleCandidate}
        />
      </section>
    </div>
  )
}
