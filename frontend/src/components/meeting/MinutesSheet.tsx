import type { ReactNode } from 'react'
import { X } from 'lucide-react'
import { DIALOG_GLASS_OPTICS } from '../../lib/glassOptics'
import { GlassDialog, GlassDialogContent, GlassDialogTitle } from '../liquid-glass/glass-dialog'

export function MinutesSheet({ title, onClose, children, actions, busy, wide }: {
  title: string
  onClose: () => void
  children: ReactNode
  actions?: ReactNode
  busy?: boolean
  wide?: boolean
}) {
  return (
    <GlassDialog open onOpenChange={open => { if (!open && !busy) onClose() }}>
      <GlassDialogContent optics={DIALOG_GLASS_OPTICS}
        className={wide ? '!w-[min(760px,92vw)] !rounded-[20px]' : '!w-[min(510px,92vw)] !rounded-[20px]'}>
        <div className="flex items-center justify-between gap-3">
          <GlassDialogTitle className="!text-[18px] !text-left">{title}</GlassDialogTitle>
          <button type="button" aria-label="关闭" disabled={busy} onClick={onClose}
            className="rounded-lg p-1 text-[var(--muted)] hover:bg-[var(--nav-hover)]">
            <X size={17} />
          </button>
        </div>
        <div className="min-h-0 max-h-[68vh] overflow-y-auto vera-scroll space-y-3 text-[14px] leading-6 text-[var(--body-ink)] [overflow-wrap:anywhere]">
          {children}
        </div>
        {actions && <div className="flex flex-wrap items-center justify-end gap-2 border-t border-[var(--line)] pt-3">
          {actions}
        </div>}
      </GlassDialogContent>
    </GlassDialog>
  )
}
