import { useState } from 'react'
import { FolderOpen, RefreshCw } from 'lucide-react'
import type { TranscriptReading } from '../../lib/types'

export type ReadingAction = (action: 'open' | 'retry' | 'retry_original', filename?: string) => Promise<'file_changed' | void>

export function TranscriptReadingActions({ reading, nativeAvailable, onAction, compact = false, evidenceReady = true }: {
  reading: TranscriptReading
  nativeAvailable: boolean
  onAction: ReadingAction
  compact?: boolean
  evidenceReady?: boolean
}) {
  const [busy, setBusy] = useState(false)
  const [changedFile, setChangedFile] = useState('')
  const fileChanged = reading.state === 'ready' && reading.filename === changedFile
  const retryOriginal = reading.state === 'save_failed' && reading.failure === 'original'
  const retry = (reading.state === 'save_failed' && reading.failure !== 'content') || fileChanged
  const ready = reading.state === 'ready' && !fileChanged
  const message = reading.state === 'pending' ? '正在核对收尾并保存。'
    : reading.state === 'empty' ? '暂无可阅读的转写。'
    : reading.state === 'save_failed' ? (reading.failure === 'original'
      ? '原始转写尚未核实保存，完成原始归档后才能生成阅读版。'
      : reading.failure === 'content' ? '原话中有网页无法保留的字符，请先查看或更正原始转写。'
      : '阅读版尚未保存，请检查本机文件夹。')
    : fileChanged ? '文件已移动或在应用外修改。'
    : reading.state === 'ready' ? reading.filename : ''
  const handleAction = async () => {
    if (!evidenceReady) return
    setBusy(true)
    try {
      const result = await onAction(retryOriginal ? 'retry_original' : retry ? 'retry' : 'open', ready ? reading.filename : undefined)
      if (result === 'file_changed' && ready) setChangedFile(reading.filename)
    } finally {
      setBusy(false)
    }
  }
  if (!evidenceReady) return <p role="status" className="text-[11.5px] text-[var(--muted)]">阅读版权限待核对。</p>
  return (
    <div className={compact ? 'space-y-0.5' : 'space-y-1.5 rounded-lg border border-[var(--line)] px-2.5 py-2'}>
      {!compact && <p className="text-[12px] font-semibold">转写阅读版 · HTML</p>}
      <p role="status" className="break-all text-[11.5px] text-[var(--muted)]">{message}</p>
      {ready && <p className="text-[11.5px] text-[var(--muted)]">
        {compact ? 'HTML 未脱敏，转发前请核对。' : '打开本场文件夹，双击此文件。支持离线搜索，未脱敏，转发前请核对。'}
      </p>}
      {(retry || ready) && (
        <button type="button" disabled={busy || (!retry && !nativeAvailable)} onClick={() => void handleAction()}
          className={compact ? 'inline-flex items-center gap-1 text-[var(--accent-ink)] hover:underline'
            : `mac-btn-${ready ? 'primary' : 'secondary'} !h-[28px] !px-3 text-[12px]`}>
          {retry ? <RefreshCw className="w-3.5 h-3.5" /> : <FolderOpen className="w-3.5 h-3.5" />}
          {busy ? '正在核对…' : retryOriginal ? '重试保存原始转写' : retry ? '重试保存阅读版' : '在 Finder 打开本场文件夹'}
        </button>
      )}
    </div>
  )
}
