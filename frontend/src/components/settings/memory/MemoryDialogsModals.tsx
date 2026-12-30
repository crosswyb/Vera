import React, { useEffect, useRef, useState } from 'react'
import { X } from 'lucide-react'
import { GlassDialog, GlassDialogContent, GlassDialogDescription, GlassDialogTitle } from '../../liquid-glass/glass-dialog'
import { DIALOG_GLASS_OPTICS, useQuietDialogFocus } from '../../../lib/glassOptics'
import type { BusinessMemoryIssueRecord, MemoryRecoveryItem, RecipientIdentityInfo } from '../../../lib/memoryV31Types'
import {
  BADGE_TONE, BTN_DANGER, BTN_PRIMARY, BTN_SECONDARY, FOCUS_RING,
  formatIssueScopeLabel, formatRecipientLine, normalizeRecoveryCategory, type MemoryApi,
} from './memoryHelpers'

export type MemoryModalState =
  | { kind: 'recipient_example' }
  | { kind: 'revoke'; issue: BusinessMemoryIssueRecord }
  | { kind: 'forget'; issue: BusinessMemoryIssueRecord }
  | { kind: 'clear_all' }
  | { kind: 'recover_job'; item: MemoryRecoveryItem }
  | { kind: 'fix_date'; issue: BusinessMemoryIssueRecord; meetingId: string }

interface OutcomeCheckResult { has_persisted_facts?: boolean; persisted_fact_count?: number; recipient_matches?: boolean; source_available?: boolean }

function ModalShell({ effectiveTheme, title, description, onClose, children, footer }: {
  effectiveTheme: 'light' | 'dark'; title: string; description?: string; onClose: () => void; children: React.ReactNode; footer: React.ReactNode
}) {
  const focusRef = useQuietDialogFocus(true)
  return (
    <GlassDialog open onOpenChange={(o: boolean) => !o && onClose()}>
      <GlassDialogContent dim={effectiveTheme === 'dark' ? 0.58 : 0.34} tint={0.92} blur={24} optics={DIALOG_GLASS_OPTICS} className="max-w-[500px] !rounded-[22px] !p-6">
        <div ref={focusRef} tabIndex={-1} className="outline-none flex flex-col gap-4">
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0">
              <GlassDialogTitle className="text-[16px] leading-[22px] font-semibold text-[var(--text)] tracking-normal">{title}</GlassDialogTitle>
              {description && <GlassDialogDescription className="!mt-1 text-[13px] leading-relaxed text-[var(--muted)] !opacity-100">{description}</GlassDialogDescription>}
            </div>
            <button type="button" onClick={onClose} aria-label="关闭" className={`w-8 h-8 rounded-full flex items-center justify-center text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)] cursor-pointer shrink-0 ${FOCUS_RING}`}><X className="w-4 h-4" /></button>
          </div>
          <div className="space-y-3 text-[13px] text-[var(--body-ink)]">{children}</div>
          <div className="flex items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">{footer}</div>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

export function MemoryDialogsModals({
  modal, effectiveTheme = 'light', api, recipientId, recipientIdentity, fallbackRecipient, busy,
  onClose, onConfirmRevoke, onConfirmForget, onConfirmClearAll, onRecoverAction, onConfirmFixDate,
}: {
  modal: MemoryModalState | null; effectiveTheme?: 'light' | 'dark'; api: MemoryApi; recipientId: string
  recipientIdentity?: RecipientIdentityInfo | null
  fallbackRecipient?: { label?: string; name?: string; base_url?: string; endpoint?: string } | null
  busy: boolean; onClose: () => void
  onConfirmRevoke: (issue: BusinessMemoryIssueRecord) => Promise<void>
  onConfirmForget: (issue: BusinessMemoryIssueRecord) => Promise<void>
  onConfirmClearAll: () => Promise<void>
  onRecoverAction: (item: MemoryRecoveryItem, action: 'mark_completed' | 'confirm_resend' | 'resume_unsent' | 'cancel') => Promise<void>
  onConfirmFixDate: (meetingId: string, dateVal: string) => Promise<void>
}) {
  const [check, setCheck] = useState<{ loading: boolean; result: OutcomeCheckResult | null; err: string }>({ loading: false, result: null, err: '' })
  const [resendAgreed, setResendAgreed] = useState(false)
  const [fixDateVal, setFixDateVal] = useState('')
  const [modalError, setModalError] = useState('')
  const apiRef = useRef(api)
  apiRef.current = api
  const recoverJobId = modal?.kind === 'recover_job' ? modal.item.job_id : ''
  const recoverCat = modal?.kind === 'recover_job' ? normalizeRecoveryCategory(modal.item.category) : ''

  useEffect(() => {
    setModalError(''); setResendAgreed(false); setFixDateVal('')
    if (!recoverJobId || recoverCat !== 'outcome_unknown') { setCheck({ loading: false, result: null, err: '' }); return }
    let active = true
    setCheck({ loading: true, result: null, err: '' })
    void apiRef.current<OutcomeCheckResult>(`/live/v2/settings/business-memory/jobs/${encodeURIComponent(recoverJobId)}/recover`, {
      method: 'POST', body: { action: 'check_outcome', ...(recipientId ? { recipient_id: recipientId } : {}) },
    })
      .then((result) => { if (active) setCheck({ loading: false, result, err: '' }) })
      .catch((e) => { if (active) setCheck({ loading: false, result: null, err: e instanceof Error ? e.message : '核对处理结果失败' }) })
    return () => { active = false }
  }, [recoverJobId, recoverCat, recipientId])

  if (!modal) return null
  const rec = formatRecipientLine(recipientIdentity, fallbackRecipient)
  const run = async (fn: () => Promise<void>, fallbackMsg: string) => { try { await fn() } catch (e) { setModalError(e instanceof Error ? e.message : fallbackMsg) } }

  if (modal.kind === 'recipient_example') {
    return (
      <ModalShell effectiveTheme={effectiveTheme} title="接收方与最小发送载荷示例" onClose={onClose} footer={<button type="button" onClick={onClose} className={BTN_PRIMARY}>知道了</button>}>
        <div className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3 flex items-start justify-between gap-3">
          <div className="min-w-0"><div className="text-[12.5px] font-medium text-[var(--text)]">当前文字服务接收方</div><div className="text-[12px] text-[var(--muted)] break-all mt-0.5">{rec.name}{rec.address ? ` · ${rec.address}` : ''}</div></div>
          <span className={`rounded-full px-2 py-0.5 text-[11.5px] font-medium shrink-0 ${BADGE_TONE.accent}`}>仅发文字</span>
        </div>
        <pre className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] p-3 text-[11.5px] font-mono leading-relaxed overflow-x-auto text-[var(--body-ink)]">{`{\n  "本场必要片段": "生产环境还是按两台排期吧，先控制首期投入。",\n  "同项目相关事项": [\n    { "编号": "备选-1", "对象": "示例项目 · 生产服务器", "当前状态": "三台，保留扩容位" }\n  ]\n}`}</pre>
        <p className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-[12px] text-[var(--muted)]">不会发送历史会议全文、录音文件、整本笔记、无关项目或服务密钥。</p>
      </ModalShell>
    )
  }

  if (modal.kind === 'revoke') {
    const scopeLabel = formatIssueScopeLabel(modal.issue.scope)
    return (
      <ModalShell effectiveTheme={effectiveTheme} title="将当前方案标为作废？" description={`仅停止使用「${modal.issue.subject || '当前事项'}」${scopeLabel ? `（范围：${scopeLabel}）` : ''}的当前定案。`} onClose={onClose}
        footer={<><button type="button" disabled={busy} onClick={onClose} className={BTN_SECONDARY}>取消</button><button type="button" disabled={busy} onClick={() => void run(() => onConfirmRevoke(modal.issue), '操作失败')} className={BTN_DANGER}>{busy ? '处理中…' : '确认标为作废'}</button></>}>
        <p className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] px-3 py-2.5 text-[12.5px] leading-relaxed">作废后立即停止会中差异提醒，对应版本标为「已作废」，且不会自动回退到更早旧方案；历史讨论与原话依据仍保留可查。</p>
        {modalError && <p role="alert" className="text-[12px] text-[var(--danger)]">{modalError}</p>}
      </ModalShell>
    )
  }

  if (modal.kind === 'forget' || modal.kind === 'clear_all') {
    const isAll = modal.kind === 'clear_all'
    return (
      <ModalShell effectiveTheme={effectiveTheme} title={isAll ? '清空全部业务记忆？' : `忘掉「${modal.issue.subject || '该事项'}」？`} onClose={onClose}
        footer={<><button type="button" disabled={busy} onClick={onClose} className={BTN_SECONDARY}>取消</button><button type="button" disabled={busy} onClick={() => void run(() => (isAll ? onConfirmClearAll() : onConfirmForget(modal.issue)), '操作失败')} className={BTN_DANGER}>{busy ? '正在停止并清理…' : isAll ? '确认清空' : '确认忘掉'}</button></>}>
        <div className="space-y-2">
          <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] p-3 flex items-start justify-between gap-3">
            <div><div className="text-[12.5px] font-medium text-[var(--text)]">立即停止使用并进入受控清理</div><p className="text-[12px] text-[var(--muted)] mt-0.5">{isAll ? '全部跨会事项、时间线、会前摘要、差异提醒与派生索引立即停用。' : '该事项的跨会记忆、时间线、会前摘要、差异提醒与依赖旧问答立即停用。'}</p></div>
            <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium shrink-0 ${BADGE_TONE.danger}`}>清除</span>
          </div>
          <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] p-3 flex items-start justify-between gap-3">
            <div><div className="text-[12.5px] font-medium text-[var(--text)]">保留原始资料与常驻热词</div><p className="text-[12px] text-[var(--muted)] mt-0.5">原有会议录音、逐字稿、正式纪要及手工保存的常驻热词完整保留。</p></div>
            <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium shrink-0 ${BADGE_TONE.success}`}>保留</span>
          </div>
        </div>
        <p className="rounded-[10px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3 py-2 text-[12px] text-[var(--warning)]">此操作不可撤销；确认后立即显示「已停止使用，正在清理」直至核实完成。已外发至外部工具的副本不会自动追回。</p>
        {modalError && <p role="alert" className="text-[12px] text-[var(--danger)]">{modalError}</p>}
      </ModalShell>
    )
  }

  if (modal.kind === 'fix_date') {
    return (
      <ModalShell effectiveTheme={effectiveTheme} title="修正原始会议日期" description="仅修改原会议发生日期用于排序，不影响创建时间与会议原稿。" onClose={onClose}
        footer={<><button type="button" disabled={busy} onClick={onClose} className={BTN_SECONDARY}>取消</button><button type="button" disabled={busy} onClick={() => void run(() => onConfirmFixDate(modal.meetingId, fixDateVal), '更新日期失败')} className={BTN_PRIMARY}>{busy ? '保存中…' : '确认并重算'}</button></>}>
        <label className="block space-y-1.5">
          <span className="text-[12.5px] font-medium text-[var(--text)]">原始会议日期（可选，未知请留空）</span>
          <div className="flex items-center gap-2">
            <input type="date" aria-label="原始会议日期" value={fixDateVal} onChange={(e) => setFixDateVal(e.target.value)} className="vera-field flex-1" />
            {fixDateVal && <button type="button" onClick={() => setFixDateVal('')} className={BTN_SECONDARY}>清空为未知</button>}
          </div>
        </label>
        <p className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-[12px] text-[var(--muted)]">{fixDateVal ? `将按 ${fixDateVal}（人工确认）重新参与时间线排序与结算。` : '当前留空：将保持「日期未核实 · 仅历史可核实」，不会自动填入今天或假日期。'}</p>
        {modalError && <p role="alert" className="text-[12px] text-[var(--danger)]">{modalError}</p>}
      </ModalShell>
    )
  }

  const item = modal.item, isUnknown = recoverCat === 'outcome_unknown'
  const canResend = !check.loading && (!isUnknown || check.result?.source_available !== false)
  return (
    <ModalShell effectiveTheme={effectiveTheme} title={`${isUnknown ? '核对处理结果' : '确认恢复任务'} · ${item.meeting_title || '单场整理任务'}`} description={item.state_label} onClose={onClose}
      footer={<>
        <button type="button" disabled={busy} onClick={() => void run(() => onRecoverAction(item, 'cancel'), '处理失败')} className={BTN_SECONDARY}>跳过并取消</button>
        {isUnknown && <button type="button" disabled={busy || check.loading} onClick={() => void run(() => onRecoverAction(item, 'mark_completed'), '处理失败')} className={BTN_SECONDARY}>标记为已完成</button>}
        <button type="button" disabled={busy || !canResend || !resendAgreed} onClick={() => void run(() => onRecoverAction(item, 'confirm_resend'), '处理失败')} className={BTN_PRIMARY}>{busy ? '提交中…' : '确认重新发送'}</button>
      </>}>
      {isUnknown && (
        <div role="status" className="rounded-[10px] border border-[var(--warning-line)] bg-[var(--warning-bg)] p-3 text-[12.5px] space-y-1">
          {check.loading ? <span>正在核对本机是否已有落盘记录…</span> : check.err ? <span className="text-[var(--danger)]">{check.err}</span> : <>
            <div className="font-medium text-[var(--text)]">{check.result?.has_persisted_facts ? `核对发现本机已入库 ${check.result.persisted_fact_count ?? 1} 条该场记录，可直接标记为已完成以避免重复计费。` : '本机尚未查到该场入库记录；上次外部处理结果仍未知，不会自动重发。'}</div>
            {check.result?.recipient_matches === false && <p className="text-[12px] text-[var(--warning)]">当前文字服务接收方与上次不一致，重发将使用下方当前接收方。</p>}
            {check.result?.source_available === false && <p className="text-[12px] text-[var(--danger)]">来源会议当前不可用或已被排除，暂不可重发。</p>}
          </>}
        </div>
      )}
      <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] p-3 space-y-1 text-[12.5px]">
        <div className="font-medium text-[var(--text)]">拟重新发送目标与范围</div>
        <div className="text-[var(--muted)] break-all">接收方：{rec.name}{rec.address ? ` · ${rec.address}` : ''}</div>
        <div className="text-[var(--muted)]">发送内容：仅「{item.meeting_title || '本场会议'}」单场定稿转写，不附带其他项目历史。</div>
      </div>
      <label className="flex items-start gap-2.5 cursor-pointer select-none text-[12.5px] text-[var(--text)]">
        <input type="checkbox" checked={resendAgreed} disabled={!canResend || busy} onChange={(e) => setResendAgreed(e.target.checked)} className="mac-checkbox mt-0.5" />
        <span>我已核对结果与当前接收方，确认按上述单场范围重新发送</span>
      </label>
      {modalError && <p role="alert" className="text-[12px] text-[var(--danger)]">{modalError}</p>}
    </ModalShell>
  )
}
