import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { LocalApi } from './LocalMeetingMaterials'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import { findScrollableAncestor } from '../../lib/scrollAncestor'

const CLEANUP_VIRTUAL_THRESHOLD = 40

type Props = { api: LocalApi; meetingId?: string; current: () => boolean }
type RawSample = { id?: unknown; version?: unknown; state?: unknown }
type RawProfile = { id?: unknown; version?: unknown }
type RawStatus = {
  state: string
  version?: number | null
  authorization?: string
  reason?: string
  pending_readings?: number
  pending_samples?: number
  samples?: RawSample[]
  profiles?: RawProfile[]
}
type ActionableProfile = { id: string; version: number }
type ActionableSample = { id: string; version: number; state: 'waiting_vault' | 'prepared' | 'active' }
type StatusView = {
  state: string
  version?: number | null
  reason?: string
  pending_readings?: number
  pending_samples?: number
  actionableProfiles: ActionableProfile[]
  revocableSamples: ActionableSample[]
}
type PendingAction =
  | { kind: 'meeting_revoke' }
  | { kind: 'global_retry' }
  | { kind: 'forget_profile'; index: number; id: string; version: number }
  | { kind: 'revoke_sample'; index: number; id: string; version: number }

const count = (v: unknown): v is number => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0
const versionOk = (v: unknown): v is number => typeof v === 'number' && Number.isSafeInteger(v) && v >= 1
const idOk = (v: unknown): v is string => typeof v === 'string' && v.length > 0 && v.length <= 128
const btn = 'mac-btn-secondary !h-auto min-h-[26px] !px-2.5 text-xs'
const sampleLabels: Record<ActionableSample['state'], string> = {
  waiting_vault: '待本机保管',
  prepared: '准备中',
  active: '已保管',
}

function CleanupVirtualList<T>({
  items,
  resetKey,
  renderRow,
}: {
  items: T[]
  resetKey: string
  renderRow: (item: T, absIdx: number) => React.ReactNode
}) {
  const listRef = useRef<HTMLDivElement | null>(null)
  const virtual = useVirtualWindow({
    count: items.length,
    estimateSize: 30,
    itemGap: 6,
    listRef,
    overscan: 8,
    threshold: CLEANUP_VIRTUAL_THRESHOLD,
    resetKey,
    resetScroll: false,
  })
  const bindScroll = virtual.scrollRef
  useLayoutEffect(() => {
    if (!virtual.isVirtualized) return
    const target = findScrollableAncestor(listRef.current)
    if (target) bindScroll(target)
  }, [virtual.isVirtualized, bindScroll])

  return (
    <div ref={listRef} className="flex flex-col">
      {virtual.paddingTop > 0 && (
        <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingTop }} />
      )}
      {(virtual.isVirtualized ? items.slice(virtual.startIndex, virtual.endIndex) : items).map(
        (item, offset) => renderRow(item, virtual.isVirtualized ? virtual.startIndex + offset : offset),
      )}
      {virtual.paddingBottom > 0 && (
        <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />
      )}
    </div>
  )
}

export function SpeakerCleanup({ api, meetingId, current }: Props) {
  const [row, show] = useState<StatusView | null>(null)
  const [msg, say] = useState('')
  const [open, setOpen] = useState(false)
  const [confirm, ask] = useState<PendingAction | null>(null)
  const [busy, working] = useState(false)
  const gate = useRef(current)
  gate.current = current
  const alive = useRef(false)
  const request = useRef<AbortController | null>(null)
  const path = meetingId ? '/live/v2/meetings/' + encodeURIComponent(meetingId) + '/speaker-cleanup' : '/live/v2/speaker-cleanup'

  function close() {
    request.current?.abort()
    request.current = null
    show(null)
    say('')
    setOpen(false)
    ask(null)
    working(false)
  }

  useEffect(() => {
    alive.current = true
    const hidden = () => { if (document.hidden) close() }
    window.addEventListener('blur', close)
    document.addEventListener('visibilitychange', hidden)
    return () => {
      alive.current = false
      request.current?.abort()
      window.removeEventListener('blur', close)
      document.removeEventListener('visibilitychange', hidden)
    }
  }, [path])

  async function inspect(action?: PendingAction) {
    if (request.current || !gate.current() || document.hidden) return
    if (action && (!confirm || confirm.kind !== action.kind || !row)) return
    const c = new AbortController()
    request.current = c
    const valid = () => alive.current && gate.current() && !document.hidden && !c.signal.aborted
    setOpen(true)
    working(true)
    ask(null)
    say('')
    const prior = row
    show(null)
    const timer = setTimeout(() => {
      if (request.current === c) {
        c.abort()
        request.current = null
        working(false)
        say('未能核对清理结果。')
      }
    }, 4500)
    try {
      if (action) {
        let receipt = ''
        if (action.kind === 'meeting_revoke') {
          if (!meetingId || prior?.state !== 'can_revoke' || !versionOk(prior.version)) throw Error()
          const out = await api<RawStatus>(path + '/revoke', {
            method: 'POST', fresh: true, signal: c.signal, isCurrent: valid,
            body: { expected_version: prior.version },
          })
          if (!valid()) return
          if (out.authorization !== 'off' || !['settled', 'cleanup_pending'].includes(out.state)) throw Error()
          receipt = out.state === 'settled'
            ? '本场授权已撤回，目前没有受管清理待办。'
            : '本场授权已撤回；仍有受管文件或样本待清理。'
        } else if (action.kind === 'global_retry') {
          if (meetingId || prior?.state !== 'cleanup_pending') throw Error()
          const out = await api<RawStatus>(path + '/retry', {
            method: 'POST', fresh: true, signal: c.signal, isCurrent: valid, body: {},
          })
          if (!valid()) return
          if (!['available_for_revocation', 'cleanup_pending', 'settled'].includes(out.state)) throw Error()
          receipt = out.state === 'cleanup_pending' ? '已尝试清理，仍有待办。' : '本机重试已结束。'
        } else if (action.kind === 'forget_profile') {
          if (meetingId || prior?.reason) throw Error()
          const out = await api<RawStatus>(
            '/live/v2/speaker-cleanup/profiles/' + encodeURIComponent(action.id) + '/forget',
            { method: 'POST', fresh: true, signal: c.signal, isCurrent: valid, body: { expected_version: action.version } },
          )
          if (!valid()) return
          if (!['cleanup_pending', 'voice_authorization_off'].includes(out.state)) throw Error()
          receipt = out.state === 'cleanup_pending'
            ? `已停止档案 #${action.index} 授权；仍有样本待本机清理。`
            : `已停止档案 #${action.index} 授权，目前无待清理样本。`
        } else if (action.kind === 'revoke_sample') {
          if (meetingId || prior?.reason) throw Error()
          const out = await api<RawStatus>(
            '/live/v2/speaker-cleanup/samples/' + encodeURIComponent(action.id) + '/revoke',
            { method: 'POST', fresh: true, signal: c.signal, isCurrent: valid, body: { expected_version: action.version } },
          )
          if (!valid()) return
          if (!['cleanup_pending', 'removed'].includes(out.state)) throw Error()
          receipt = out.state === 'cleanup_pending'
            ? `已撤回样本 #${action.index}；等待本机物理清理。`
            : `已撤回样本 #${action.index}，目前无残留待办。`
        }
        say(receipt)
      }
      const r = await api<RawStatus>(path, { fresh: true, signal: c.signal, isCurrent: valid })
      if (!valid()) return
      if (
        !r ||
        (r.reason === 'checkpoint_unavailable'
          ? r.state !== 'cleanup_pending'
          : meetingId
            ? !['can_revoke', 'off'].includes(r.state) || !(count(r.version) || (r.state === 'off' && r.version === null))
            : !['available_for_revocation', 'cleanup_pending'].includes(r.state) ||
              !Array.isArray(r.samples) ||
              !Array.isArray(r.profiles) ||
              !count(r.pending_readings))
      ) {
        throw Error()
      }
      // Keep opaque handles only for double-confirmed cleanup requests; never render IDs in the DOM.
      const actionableProfiles: ActionableProfile[] = !meetingId && !r.reason && Array.isArray(r.profiles)
        ? r.profiles
            .filter((p): p is { id: string; version: number } => Boolean(p && idOk(p.id) && versionOk(p.version)))
            .map((p) => ({ id: p.id, version: p.version }))
        : []
      const revocableSamples: ActionableSample[] = !meetingId && !r.reason && Array.isArray(r.samples)
        ? r.samples
            .filter(
              (s): s is { id: string; version: number; state: ActionableSample['state'] } =>
                Boolean(
                  s &&
                  idOk(s.id) &&
                  versionOk(s.version) &&
                  typeof s.state === 'string' &&
                  Object.hasOwn(sampleLabels, s.state),
                ),
            )
            .map((s) => ({ id: s.id, version: s.version, state: s.state }))
        : []
      show({
        state: r.state,
        version: r.version,
        reason: r.reason,
        pending_readings: r.pending_readings,
        pending_samples: r.samples?.filter((x) => x.state === 'cleanup_pending').length,
        actionableProfiles,
        revocableSamples,
      })
    } catch {
      if (valid()) say((prev) => (prev ? prev + ' 暂不能重新读取状态。' : '当前状态不可核对。不代表文件已删除。'))
    } finally {
      clearTimeout(timer)
      if (request.current === c) {
        request.current = null
        if (alive.current) working(false)
      }
    }
  }

  return (
    <section
      aria-label={meetingId ? '撤回本场受管发言人资料' : '本机发言人资料清理'}
      data-glass-skip=""
      className="space-y-2 rounded-lg border border-[var(--line)] p-2.5 text-xs"
    >
      <button className={btn} onClick={() => (open ? close() : void inspect())} aria-expanded={open}>
        {open ? '收起清理状态' : meetingId ? '查看本场发言人授权与撤回' : '查看本机发言人资料清理状态'}
      </button>
      {open && (
        <>
          <p>这里仅能撤回或清理已有资料，不会开启声音识别，也不会抹去你另存的副本。</p>
          {msg && <p role="status">{msg}</p>}
          {row?.reason === 'checkpoint_unavailable' ? (
            <p>本机清理记录尚不能核实；不要据此认定资料已经移除。</p>
          ) : (
            row && (
              <p>
                {meetingId
                  ? row.state === 'off'
                    ? '本场既有授权已关闭。'
                    : '本场有可以撤回的既有授权。'
                  : row.state === 'cleanup_pending'
                    ? `仍有待清理的受管资料：${row.pending_readings ?? 0} 份阅读稿、${row.pending_samples ?? 0} 份样本。`
                    : '目前没有已确认的物理清理待办。'}
              </p>
            )
          )}
          {!busy && meetingId && row?.state === 'can_revoke' && (
            confirm?.kind === 'meeting_revoke' ? (
              <div>
                <p>仅撤回本场发言人授权；文件清理可能稍后完成。</p>
                <button className={btn} onClick={() => void inspect(confirm)}>确认撤回本场既有授权</button>{' '}
                <button className={btn} onClick={() => ask(null)}>取消</button>
              </div>
            ) : (
              <button className={btn} onClick={() => ask({ kind: 'meeting_revoke' })}>撤回本场授权…</button>
            )
          )}
          {!busy && !meetingId && row?.state === 'cleanup_pending' && !row?.reason && (
            confirm?.kind === 'global_retry' ? (
              <div>
                <p>在这台设备重试所有已有清理待办，不会撤回其他有效授权。</p>
                <button className={btn} onClick={() => void inspect(confirm)}>确认重试本机待办</button>{' '}
                <button className={btn} onClick={() => ask(null)}>取消</button>
              </div>
            ) : (
              <button className={btn} onClick={() => ask({ kind: 'global_retry' })}>重试本机待办…</button>
            )
          )}
          {!busy && !meetingId && row && !row.reason && row.actionableProfiles.length > 0 && (
            <div className="space-y-1.5 border-t border-[var(--line)] pt-2">
              <p>可停用的本机声音档案（关闭态不显示人名）：</p>
              <CleanupVirtualList
                items={row.actionableProfiles}
                resetKey={`profiles:${row.actionableProfiles.length}`}
                renderRow={(profile, idx) => {
                  const index = idx + 1
                  const confirming = confirm?.kind === 'forget_profile' && confirm.id === profile.id
                  return (
                    <div
                      key={index}
                      className={`${idx < row.actionableProfiles.length - 1 ? 'mb-1.5 ' : ''}flex flex-wrap items-center gap-2`}
                    >
                      <span>已登记声音档案 #{index}</span>
                      {confirming ? (
                        <>
                          <button className={btn} onClick={() => void inspect(confirm)}>确认忘记档案 #{index}</button>
                          <button className={btn} onClick={() => ask(null)}>取消</button>
                        </>
                      ) : (
                        <button
                          className={btn}
                          onClick={() => ask({ kind: 'forget_profile', index, id: profile.id, version: profile.version })}
                        >
                          忘记档案 #{index}…
                        </button>
                      )}
                    </div>
                  )
                }}
              />
            </div>
          )}
          {!busy && !meetingId && row && !row.reason && row.revocableSamples.length > 0 && (
            <div className="space-y-1.5 border-t border-[var(--line)] pt-2">
              <p>可单独撤回的本机声音样本（关闭态不读取原音）：</p>
              <CleanupVirtualList
                items={row.revocableSamples}
                resetKey={`samples:${row.revocableSamples.length}`}
                renderRow={(sample, idx) => {
                  const index = idx + 1
                  const confirming = confirm?.kind === 'revoke_sample' && confirm.id === sample.id
                  return (
                    <div
                      key={index}
                      className={`${idx < row.revocableSamples.length - 1 ? 'mb-1.5 ' : ''}flex flex-wrap items-center gap-2`}
                    >
                      <span>声音样本 #{index} · {sampleLabels[sample.state]}</span>
                      {confirming ? (
                        <>
                          <button className={btn} onClick={() => void inspect(confirm)}>确认撤回样本 #{index}</button>
                          <button className={btn} onClick={() => ask(null)}>取消</button>
                        </>
                      ) : (
                        <button
                          className={btn}
                          onClick={() => ask({ kind: 'revoke_sample', index, id: sample.id, version: sample.version })}
                        >
                          撤回样本 #{index}…
                        </button>
                      )}
                    </div>
                  )
                }}
              />
            </div>
          )}
          <button className={btn} disabled={busy} onClick={() => void inspect()}>重新核对清理状态</button>
        </>
      )}
    </section>
  )
}
