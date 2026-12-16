import { useState } from 'react'
import { RotateCcw } from 'lucide-react'
import type { summaryPresentation } from '../../lib/format'

interface SummaryActionProps {
  action: ReturnType<typeof summaryPresentation>['action']
  onOpenSettings?: () => void
  onOpenPermissions?: () => void
  onGenerate: (regenerate: boolean) => Promise<void>
}

export function SummaryAction({ action, onOpenSettings, onOpenPermissions, onGenerate }: SummaryActionProps) {
  const [busy, setBusy] = useState(false)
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
    if (busy) return
    setBusy(true)
    try {
      await onGenerate(!retry)
    } finally {
      setBusy(false)
    }
  }
  return (
    <button type="button" disabled={busy} onClick={() => void generate()} className={style}>
      <RotateCcw className="w-3 h-3" />
      {busy ? '提交中…' : retry ? '重试生成纪要' : action === 'regenerate' ? '按最新转写重新生成' : '重新生成'}
    </button>
  )
}
