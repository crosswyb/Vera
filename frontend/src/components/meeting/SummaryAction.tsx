import { useRef, useState } from 'react'
import { RotateCcw } from 'lucide-react'
import type { summaryPresentation } from '../../lib/format'
import { DIALOG_GLASS_OPTICS } from '../../lib/glassOptics'
import {
  GlassDialog, GlassDialogClose, GlassDialogContent, GlassDialogDescription, GlassDialogFooter, GlassDialogTitle,
} from '../liquid-glass/glass-dialog'

interface SummaryActionProps {
  action: ReturnType<typeof summaryPresentation>['action']
  confirmUncertain: boolean
  onOpenSettings?: () => void
  onOpenPermissions?: () => void
  onGenerate: (regenerate: boolean) => Promise<void>
}

export function SummaryAction({ action, confirmUncertain, onOpenSettings, onOpenPermissions, onGenerate }: SummaryActionProps) {
  const submitting = useRef(false)
  const [busy, setBusy] = useState(false)
  const [confirm, setConfirm] = useState(false)
  if (!action) return null
  const style = 'mac-btn-secondary !h-[30px] !px-3 text-[12px]'
  if (action === 'settings' || action === 'authorize') {
    const open = action === 'settings' ? onOpenSettings : onOpenPermissions
    if (!open) return null
    return (
      <button type="button" onClick={open} className={style}>
        {action === 'settings' ? '设置文字模型' : '确认本场授权'}
      </button>
    )
  }
  const retry = action === 'retry'
  const generate = async () => {
    if (submitting.current) return
    submitting.current = true
    setConfirm(false)
    setBusy(true)
    try {
      await onGenerate(!retry)
    } finally {
      submitting.current = false
      setBusy(false)
    }
  }
  return (
    <>
      <button type="button" disabled={busy} onClick={() => {
        if (submitting.current) return
        if (confirmUncertain) setConfirm(true)
        else void generate()
      }} className={style}>
        <RotateCcw className="w-3 h-3" />
        {busy ? '提交中…' : retry ? '重试生成纪要' : action === 'regenerate' ? '按最新转写重新生成' : '重新生成'}
      </button>
      {confirmUncertain && (
        <GlassDialog alert open={confirm} onOpenChange={(open) => { if (!open) setConfirm(false) }}>
          <GlassDialogContent optics={DIALOG_GLASS_OPTICS}>
            <GlassDialogTitle>上次结果未知，仍要重新生成？</GlassDialogTitle>
            <GlassDialogDescription>
              上次请求可能已被处理。重新生成会再次请求文字模型，可能重复计费。已有纪要会保留，直到新稿核验并保存。
            </GlassDialogDescription>
            <GlassDialogFooter>
              <GlassDialogClose onClick={() => setConfirm(false)}>取消</GlassDialogClose>
              <GlassDialogClose variant="solid" disabled={busy} onClick={() => { if (confirm) void generate() }}>
                仍要重新生成
              </GlassDialogClose>
            </GlassDialogFooter>
          </GlassDialogContent>
        </GlassDialog>
      )}
    </>
  )
}
