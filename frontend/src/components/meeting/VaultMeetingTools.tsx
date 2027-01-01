import {createRelocationDraft,VaultRelocation} from './VaultRelocation'
import {LazyDetails} from '../common/LazyDetails'
import {LocalVaultLookup} from './LocalVaultLookup'
import {memo,useCallback,useLayoutEffect,useRef,useState} from 'react'
import {ArtifactNavigation,createArtifactNavDraft,VaultKnowledge} from './VaultKnowledge'
import {VaultRelations} from './VaultRelations'
import {useVirtualWindow} from '../../hooks/useVirtualWindow'
import {postNative} from '../../lib/nativeBridge'
import { BookOpen } from 'lucide-react'
import { formatBytes } from '../../lib/format'
import {allowsStandaloneTranscript,message,outputNames,toggle,type Vault,type VaultApi,type VaultDocument,type VaultIndex} from '../../lib/vaultTypes'

interface Artifact {track?:string;duration_ms?:number;sha256?:string;blocks?:string[];vault_id?:string;id?:string;kind:string;path?:string;previous_path?:string;state:string;rev?:number;bytes?:number;content?:string;message?:string;edited?:boolean}
const states:Record<string,string>={blocked:'已阻止，没有写入',empty:'本场无内容',preview:'预览 · 尚未写入',written:'已写入本机库',unchanged:'本版已有，无需重复写入',partial:'部分完成',failed:'未完成',paused:'已暂停'}

type HistoryItem = Artifact & { versionLabel?: string }

// Older series can share revision numbers. Only the backend's current file ID
// establishes which saved minutes still match the active document.
function historyItems(items: Artifact[], vaultId: string, documents?: VaultDocument[]): HistoryItem[] {
  const visible = items.filter(item => item.vault_id === vaultId)
  const doc = documents?.find(d => d.vault_id === vaultId)
  if (!doc?.id || !visible.some(item => item.kind === 'minutes' && item.state === 'written' && item.id === doc.id)) {
    return visible
  }
  return visible.map(item => {
    if (item.kind !== 'minutes' || item.state !== 'written' || !item.id) return item
    if (doc.state === 'current') return { ...item, versionLabel: item.id === doc.id ? '当前纪要' : '历史纪要' }
    if (doc.state === 'edited' && item.id === doc.id) return { ...item, versionLabel: '库内有修改' }
    if (doc.state === 'outdated') return { ...item, versionLabel: '历史纪要' }
    return item
  })
}

interface ExportDrafts {
  navigation: ReturnType<typeof createArtifactNavDraft>
  relocation: ReturnType<typeof createRelocationDraft>
}

function exportKey(item: Artifact, index: number) {
  return JSON.stringify([item.id ?? index, item.path, item.rev, item.kind, item.state])
}

const ExportActions = memo(function ExportActions({ api, vault, meetingId, artifact, fileKey, saved, onChanged }: {
  api: VaultApi
  vault: Vault
  meetingId: string
  artifact: Artifact
  fileKey: string
  saved: Map<string, ExportDrafts>
  onChanged: () => void
}) {
  const [drafts] = useState(() => saved.get(fileKey) ?? {
    navigation: createArtifactNavDraft(),
    relocation: createRelocationDraft(),
  })
  // Only keep rows the user interacted with. A write can finish while its
  // row is outside the window, but must never refresh a different file or vault.
  useLayoutEffect(() => {
    const remember = () => { saved.set(fileKey, drafts) }
    const stopNavigation = drafts.navigation.subscribe(remember)
    const stopRelocation = drafts.relocation.subscribe(remember)
    return () => { stopNavigation(); stopRelocation() }
  }, [drafts, saved, fileKey])
  return (
    <>
      <ArtifactNavigation api={api} v={vault} artifact={artifact} draftStore={drafts.navigation} />
      <VaultRelocation
        api={api}
        v={vault}
        mid={meetingId}
        aid={artifact.id!}
        draftStore={drafts.relocation}
        onChanged={() => { if (saved.get(fileKey) === drafts) onChanged() }}
      />
    </>
  )
})

const VaultExportHistoryList = memo(function VaultExportHistoryList({
  history,
  api,
  vault,
  meetingId,
  onChanged,
}: {
  history: HistoryItem[]
  api: VaultApi
  vault: Vault
  meetingId: string
  onChanged: () => void
}) {
  const [saved] = useState(() => new Map<string, ExportDrafts>())
  useLayoutEffect(() => () => saved.clear(), [saved])
  useLayoutEffect(() => {
    if (!saved.size) return
    const current = new Set(history.map(exportKey))
    for (const key of saved.keys()) if (!current.has(key)) saved.delete(key)
  }, [history, saved])
  const getItemKey = useCallback((idx: number) => exportKey(history[idx], idx), [history])
  const virtual = useVirtualWindow({
    count: history.length,
    estimateSize: 56,
    itemGap: 0,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })

  if (!history.length) {
    return <div className="text-[12px] text-[var(--muted)]">此库还没有本场的写入记录。</div>
  }

  const visible = virtual.isVirtualized
    ? history.slice(virtual.startIndex, virtual.endIndex)
    : history

  const rows = visible.map((x, offset) => {
    const idx = virtual.isVirtualized ? virtual.startIndex + offset : offset
    const key = getItemKey(idx)
    return (
      <div
        key={key}
        ref={virtual.isVirtualized ? virtual.getItemRef(key) : undefined}
        className="py-2 px-3 mb-1.5 rounded-xl border border-[var(--line)] bg-[var(--surface)] text-[12.5px] text-[var(--text)] break-all space-y-1"
      >
        {x.path} · 第 {x.rev} 版 · {x.versionLabel ?? states[x.state] ?? '待核对'}
        {x.kind !== 'audio' && x.id && x.state === 'written' && (
          <ExportActions
            api={api}
            vault={vault}
            meetingId={meetingId}
            artifact={x}
            fileKey={key}
            saved={saved}
            onChanged={onChanged}
          />
        )}
      </div>
    )
  })

  if (virtual.isVirtualized) {
    return (
      <div ref={virtual.scrollRef} className="max-h-[320px] overflow-y-auto vera-scroll pr-1">
        <div style={{ paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }}>
          {rows}
        </div>
      </div>
    )
  }

  return <div>{rows}</div>
})
interface ToolsProps {
  api: VaultApi
  meetingId: string
  onSettings?: () => void
  hasTranscript?: boolean
  hasNamedReading?: boolean
}

type ExportResult = { items: Artifact[]; receipt?: string; complete?: boolean }
type PendingWrite = { receipt: string; kinds: string[] }
const button = 'mac-btn-secondary !h-[28px] !px-3 !text-[12px]'
const primary = 'mac-btn-primary !h-[28px] !px-3 !text-[12px]'
const summary = 'cursor-pointer text-[13px] font-medium text-[var(--body-ink)]'
const hint = 'text-[12px] text-[var(--muted)] break-words'

export function VaultMeetingTools(props: ToolsProps) {
  return <MeetingVaultScope key={props.meetingId} {...props} />
}

function MeetingVaultScope({ api, meetingId, onSettings, hasTranscript = true, hasNamedReading }: ToolsProps) {
  const [vaults, setVaults] = useState<Vault[] | null>(null)
  const [vid, setVid] = useState('')
  const [items, setItems] = useState<Artifact[]>([])
  const [pending, setPending] = useState<PendingWrite | null>(null)
  const [kinds, setKinds] = useState<string[]>([])
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState(false)
  const [refresh, setRefresh] = useState(0)
  const [history, setHistory] = useState<HistoryItem[] | null>(null)
  const active = useRef<AbortController | null>(null)
  const seq = useRef(0)
  const root = '/live/v2/meetings/' + encodeURIComponent(meetingId)
  const vault = vaults?.find(x => x.id === vid)
  const excluded = vault?.excluded
  const available = vaults?.filter(v => !v.paused) ?? []
  const standalone = vault && allowsStandaloneTranscript(vault)
  const shared = vault && (vault.shared || vault.sync_location)
  const eligible = vault?.outputs.filter(k =>
    ['personal', 'verification', 'note', 'audio'].includes(k) || (k === 'transcript' && standalone && hasTranscript)
  ) ?? []

  function clearResult() {
    setItems([])
    setPending(null)
    setMsg('')
  }

  function choose(id: string) {
    ++seq.current
    setVid(id)
    setKinds([])
    clearResult()
    setHistory(null)
    active.current?.abort()
    active.current = null
    setBusy(false)
  }

  useLayoutEffect(() => {
    const key = ++seq.current
    api<VaultIndex>('/live/v2/vaults?meeting_id=' + encodeURIComponent(meetingId), { fresh: true }).then(({ vaults }) => {
      if (key !== seq.current) return
      setVaults(vaults)
      const first = vaults.find(v => !v.paused && v.enabled && allowsStandaloneTranscript(v) && !v.shared && !v.sync_location)
        ?? vaults.find(v => !v.paused && v.enabled) ?? vaults.find(v => !v.paused)
      choose(first?.id ?? '')
    }).catch(e => { if (key === seq.current) setMsg(message(e)) })
    function changed() {
      choose('')
      setVaults(null)
      setRefresh(n => n + 1)
    }
    window.addEventListener('vera-vaults-changed', changed)
    return () => {
      ++seq.current
      active.current?.abort()
      active.current = null
      window.removeEventListener('vera-vaults-changed', changed)
    }
  }, [api, refresh, meetingId])

  async function exportFiles(action: 'transcript' | 'preview' | 'publish') {
    if (!vault?.enabled || active.current || busy || excluded || (action === 'transcript' && (!standalone || !hasTranscript))) return
    const selected = action === 'transcript' ? ['transcript'] : action === 'publish' ? pending?.kinds : kinds
    if (!selected?.length || (!hasTranscript && selected.includes('transcript'))) return
    const key = ++seq.current
    const controller = new AbortController()
    active.current = controller
    const target = { vault_id: vid, kinds: selected, expected_epoch: vault.epoch }
    let receipt = action === 'publish' ? pending?.receipt : undefined
    let publishing = false
    setBusy(true)
    if (action === 'transcript') setKinds([])
    clearResult()
    try {
      if (action !== 'publish') {
        const result = await api<ExportResult>(root + '/exports', {
          method: 'POST', signal: controller.signal, body: { ...target, mode: 'preview' },
        })
        if (seq.current !== key) return
        const [file] = result.items
        receipt = result.receipt
        if (!result.items.some(item => item.state === 'preview')) {
          setItems(result.items)
          if (!file) setMsg('本场没有可写入的内容。')
          return
        }
        if (!receipt) throw Error('未能确认写入内容，请重试。')
        if (action === 'transcript' && (result.complete !== true || result.items.length !== 1 ||
          file.kind !== 'transcript' || file.state !== 'preview' || !file.path)) {
          throw Error('未能核对完整转写和目标，请刷新后重试。')
        }
        if (action === 'preview' || shared || file.edited) {
          setItems(result.items)
          setPending({ receipt, kinds: selected })
          return
        }
      }
      if (!receipt) return
      publishing = true
      const result = await api<ExportResult>(root + '/exports', {
        method: 'POST', signal: controller.signal, body: { ...target, mode: 'publish', receipt },
      })
      if (seq.current !== key) return
      setHistory(null)
      setItems(result.items)
      if (!result.items.length || (action === 'transcript' && result.complete !== true)) {
        setMsg('未确认完整写入，请查看本场同步记录。')
      } else if (result.complete === false) {
        setMsg('部分文件未写入，请查看每项状态。已存入的版本不会重复写入。')
      }
    } catch (e) {
      if (key === seq.current) setMsg(message(e) + (publishing ? ' 请先查看本场同步记录。' : ''))
    } finally {
      if (active.current === controller) active.current = null
      if (key === seq.current) setBusy(false)
    }
  }

  async function additional(op: 'history' | 'exclude' | 'include') {
    if (active.current || busy || !vault) return
    const key = ++seq.current
    setBusy(true)
    setMsg('')
    try {
      if (op === 'history') {
        const r = await api<{ items: Artifact[]; documents?: VaultDocument[] }>(root + '/exports', { fresh: true })
        if (key === seq.current) setHistory(historyItems(r.items, vid, r.documents))
      } else {
        const r = await api<{ excluded: boolean; vault: Vault }>(root + '/vaults/' + encodeURIComponent(vid) + '/exclude', {
          method: 'PUT', body: { excluded: op === 'exclude' },
        })
        if (key !== seq.current) return
        choose(vid)
        setVaults(rows => rows?.map(v => v.id === vid ? { ...r.vault, excluded: r.excluded } : v) ?? null)
      }
    } catch (e) {
      if (key === seq.current) {
        if (op === 'history') setHistory(null)
        setMsg(message(e))
      }
    } finally {
      if (key === seq.current) setBusy(false)
    }
  }
  const additionalRef = useRef(additional)
  additionalRef.current = additional
  const refreshHistory = useCallback(() => { void additionalRef.current('history') }, [])
  const onlyTranscript = kinds.length === 1 && kinds[0] === 'transcript' && !shared
  const settings = onSettings && <button className={button} onClick={onSettings}>前往设置</button>
  return <section aria-label="同步本场会议"
    className="min-w-0 rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-4 space-y-3 text-[13px] text-[var(--text)]">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="flex items-center gap-2 text-[13.5px] font-semibold">
        <BookOpen className="w-4 h-4 text-[var(--accent)]" />Obsidian
      </h3>
      {available.length > 0 && <select aria-label="目标笔记库" className="mac-select !h-[28px] !text-[12px] max-w-full min-w-0"
        value={vid} onChange={e => choose(e.target.value)}>
        {available.map(v => <option key={v.id} value={v.id}>
          {v.name}{available.some(other => other !== v && other.name === v.name) ? ' · ' + v.id.slice(-6) : ''}
          {v.shared || v.sync_location ? '（共享或同步）' : ''}
        </option>)}
      </select>}
    </div>
    {!vaults && !msg && <p className={hint}>正在读取笔记库…</p>}
    {vaults && !vault && <div className="flex flex-wrap items-center justify-between gap-2">
      <p className={hint}>暂无可用的笔记库。请到「设置 → Obsidian」连接或恢复使用。</p>{settings}
    </div>}
    {vault && <>
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3.5 py-2.5">
        <div className="min-w-0 flex-1">
          <p className="font-medium">完整转写</p>
          <p className={hint}>{!vault.enabled ? '本库未授权写入。' : excluded ? '本场已排除。可在下方同步设置中解除。'
            : !hasTranscript ? '本场暂无定稿转写。' : !standalone ? '请在设置中开启「允许单独存入完整转写」。'
            : vault.name + ' / ' + (vault.folders?.transcript ?? vault.folder) + (hasNamedReading ? ' · 不含本机声纹实名' : '')}</p>
        </div>
        {vault.enabled && standalone ? <button className={primary} disabled={busy || !!excluded || !hasTranscript}
          onClick={() => void exportFiles('transcript')}>{shared ? '预览后写入' : '存入 Obsidian'}</button> : settings}
      </div>
      {busy && <p className={hint} role="status">正在处理…</p>}
      {items.map((i, n) => <div key={i.id ?? n} className="rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3.5 py-2.5 space-y-1.5 min-w-0 break-words">
        <p role="status" className="text-[12.5px]"><strong className="font-medium text-[var(--text)]">{i.kind === 'transcript' ? '完整转写' : outputNames[i.kind] ?? '文件'}</strong>
          {' · '}<span className="text-[var(--body-ink)]">{states[i.state] ?? '待核对'}{i.rev && ' · 第 ' + i.rev + ' 版'}</span></p>
        {i.path && <p className={hint}>{i.path}{i.bytes !== undefined && ' · ' + formatBytes(i.bytes)}</p>}
        {i.message && <p className="text-[12.5px] text-[var(--warning)]">{i.message}</p>}
        {i.kind === 'audio' && <p className={hint}>仅复制已封存原轨，不启动播放器。{i.track}{typeof i.duration_ms === 'number' && ' · ' + (i.duration_ms / 1000).toFixed(1) + ' 秒'}
          {i.sha256 && <span className="block break-all">文件校验值：{i.sha256}</span>}</p>}
        {i.edited && <p className="text-[12px] text-[var(--warning)]">{i.state === 'preview' ? '原文件有修改，继续将另存新版。' + (i.previous_path ? ' 原文件：' + i.previous_path : '') : '已保留库内编辑。'}</p>}
        {i.kind !== 'audio' && i.content && <details className="space-y-1.5"><summary className={summary}>查看将写入的 Markdown</summary>
          <pre className="whitespace-pre-wrap break-words max-h-64 overflow-auto vera-scroll rounded-xl border border-[var(--line)] bg-[var(--panel)] p-3 font-sans text-[12.5px] leading-relaxed text-[var(--body-ink)]">{i.content}</pre></details>}
        {i.kind !== 'audio' && i.id && ['written', 'unchanged'].includes(i.state) &&
          <button className={button} onClick={() => postNative({ action: 'openObsidianArtifact', vaultId: vid, fileId: i.id })}>用 Obsidian 打开这份文件</button>}
      </div>)}
      {pending && <div className="flex flex-wrap gap-2">
        <button className={primary} disabled={busy} onClick={() => void exportFiles('publish')}>{items.some(item => item.edited && item.state === 'preview') ? '保留原文件并另存新版' : '写入本机库'}</button>
        <button className={button} onClick={clearResult}>取消</button>
      </div>}
      {vault.enabled && eligible.some(k => k !== 'transcript') && <details key={vid + ':outputs'} className="space-y-2.5">
        <summary className={summary}>选择其他内容</summary>
        <fieldset disabled={busy || !!excluded} className="flex flex-wrap items-center gap-x-4 gap-y-2 pt-1 text-[12.5px] text-[var(--body-ink)]">
          {eligible.map(k => <label key={k} className="inline-flex items-center gap-1.5 cursor-pointer select-none">
            <input type="checkbox" className="mac-checkbox" checked={kinds.includes(k)} onChange={() => {
              clearResult()
              setKinds(toggle(kinds, k))
            }} />{k === 'transcript' ? '完整转写' : outputNames[k]}
          </label>)}
          <button className={button} disabled={!kinds.length}
            onClick={() => void exportFiles(onlyTranscript ? 'transcript' : 'preview')}>
            {onlyTranscript ? '存入完整转写' : '预览内容与目标'}
          </button>
        </fieldset>
      </details>}
      <div className="flex flex-wrap items-center gap-x-5 gap-y-2 border-t border-[var(--line)] pt-3">
        <button className="text-[12.5px] text-[var(--accent-ink)] hover:underline" disabled={busy}
          onClick={refreshHistory}>查看本场同步记录</button>
        <LazyDetails summary="同步设置" summaryClassName={summary}>
          {() => <div className="flex flex-wrap gap-2 pt-2">
            <button className={button} disabled={busy || excluded === true} onClick={() => void additional('exclude')}>排除本场同步</button>
            <button className={button} disabled={busy || !excluded} onClick={() => void additional('include')}>解除本场排除</button>
          </div>}
        </LazyDetails>
      </div>
      {history && <VaultExportHistoryList key={JSON.stringify([vault.id, vault.epoch])}
        history={history} api={api} vault={vault} meetingId={meetingId} onChanged={refreshHistory} />}
      <LazyDetails key={vault.id + ':' + vault.epoch} summary="笔记关联、检索与知识页" summaryClassName={summary}>
        {() => <div className="space-y-3 pt-2 text-[13px]">
          <VaultRelations api={api} v={vault} mid={meetingId} />
          <LocalVaultLookup api={api} purpose="organize" fixedVault={vault.id} meetingId={meetingId} />
          <VaultKnowledge api={api} v={vault} mid={meetingId} />
        </div>}
      </LazyDetails>
    </>}
    {msg && <div className="flex flex-wrap items-center gap-2">
      <p role="alert" className={hint}>{msg}</p>
      <button className={button} disabled={busy} onClick={() => window.dispatchEvent(new Event('vera-vaults-changed'))}>刷新笔记库</button>
    </div>}
  </section>
}
