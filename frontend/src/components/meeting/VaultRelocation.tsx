import { useLayoutEffect, useMemo, useRef, useSyncExternalStore } from 'react'
import { btn, message, type Vault, type VaultApi } from '../../lib/vaultTypes'
import { ApiError } from '../../lib/api'
import { createDraft } from '../../lib/viewDraft'

interface Match {
  candidate: string
  path: string
  same_object: boolean
  same_path?: boolean
  atomic_saved?: boolean
}
interface Found {
  candidates: Match[]
  epoch: number
  original_path: string
}

const emptyChoice = { res: null as Found | null, chosen: '', edited: false, agree: false }

export function createRelocationDraft() {
  return createDraft({ ...emptyChoice, open: false, msg: '', busy: false })
}

export function VaultRelocation({ api, v, mid, aid, onChanged, draftStore }: {
  api: VaultApi
  v: Vault
  mid: string
  aid: string
  onChanged: () => void
  draftStore?: ReturnType<typeof createRelocationDraft>
}) {
  const draft = useMemo(() => draftStore ?? createRelocationDraft(), [draftStore, mid, aid, v.id, v.epoch])
  const active = useRef<typeof draft | null>(draft)
  useLayoutEffect(() => {
    active.current = draft
    return () => { active.current = null }
  }, [draft])
  const { res, chosen, edited, agree, msg, busy, open } = useSyncExternalStore(draft.subscribe, draft.read)
  if (!v.enabled || v.paused || !v.match_folders.length) return null

  const url = '/live/v2/meetings/' + encodeURIComponent(mid) + '/vaults/' + encodeURIComponent(v.id)
    + '/exports/' + encodeURIComponent(aid) + '/relocation'
  const single = res?.candidates.length === 1 ? res.candidates[0] : null
  const only = single && (single.same_object
    ? single.path !== res?.original_path
    : single.same_path || single.path === res?.original_path) ? single : null
  const canWrite = only && chosen === only.candidate && (!(edited || !only.same_object) || agree)

  async function go(write: boolean) {
    if (draft.read().busy || (write && !canWrite)) return
    draft.update({ busy: true, msg: '' })
    try {
      if (!write) {
        const found = await api<Found>(url, { fresh: true })
        const match = found.candidates.length === 1 ? found.candidates[0] : null
        draft.update({
          ...emptyChoice,
          res: found,
          edited: Boolean(match && !match.same_object && (match.same_path || match.path === found.original_path)),
        })
      } else if (res && only) {
        await api(url, {
          method: 'POST',
          body: {
            expected_epoch: res.epoch,
            candidate: only.candidate,
            confirmed: true,
            ...((edited || !only.same_object) && agree ? { confirm_edits: true } : {}),
          },
        })
        draft.update({ ...emptyChoice, msg: '已重连该版本；没有改写原文件。' })
        if (draftStore || active.current === draft) onChanged()
      }
    } catch (e) {
      if (write && e instanceof ApiError && e.status === 409 && e.message.includes('库内编辑')) {
        draft.update({ edited: true, agree: false, msg: message(e) })
      } else {
        draft.update({ ...emptyChoice, msg: message(e) })
      }
    } finally {
      draft.update({ busy: false })
    }
  }

  return (
    <details
      className="mt-1 space-y-1.5 text-[12.5px]"
      open={open}
      onToggle={(e) => {
        if (e.currentTarget.open !== draft.read().open) draft.update({ open: e.currentTarget.open })
      }}
    >
      <summary className="cursor-pointer text-[var(--accent-ink)] hover:underline" onClick={(e) => { e.preventDefault(); draft.update({ open: !open }) }}>已发布的页移动了？</summary>
      <p className="text-[12px] text-[var(--muted)]">只在允许匹配的目录查找。若出现副本或无法核对原件，不会按同名重连。</p>
      <button className={btn} disabled={busy} onClick={() => void go(false)}>查找此版本的新位置</button>
      {res && <>
        <p className="text-[12px] text-[var(--muted)]">原位置：{res.original_path}</p>
        {res.candidates.map(c => (
          <p key={c.candidate}>
            {only ? <label className="inline-flex items-center gap-1.5">
              <input
                type="checkbox"
                className="mac-checkbox"
                disabled={busy}
                checked={chosen === c.candidate}
                onChange={e => draft.update({ chosen: e.target.checked ? c.candidate : '', agree: false })}
              /> {c.same_object ? '已核对是同一原件：' : '已核对是原位置编辑保存后的同页：'}{c.path}
            </label> : c.path}
          </p>
        ))}
        {!only && <p className="text-[12px] text-[var(--muted)]">未能唯一确认原件；保持原记录，不写入。</p>}
      </>}
      {edited && <label className="flex items-center gap-1.5">
        <input
          type="checkbox"
          className="mac-checkbox"
          disabled={busy}
          checked={agree}
          onChange={e => draft.update({ agree: e.target.checked })}
        /> 已核对文件中有我保留的编辑，仅更新定位，不覆盖正文。
      </label>}
      {only && <button className={btn} disabled={busy || !canWrite} onClick={() => void go(true)}>更新此版本的位置</button>}
      {msg && <p role="status" className="text-[12px] text-[var(--muted)]">{msg}</p>}
    </details>
  )
}
