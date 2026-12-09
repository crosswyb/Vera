import { AlertTriangle, RefreshCw, PlugZap, Copy } from 'lucide-react'
import type { NativeState } from '../../lib/types'
import { postNative } from '../../lib/nativeBridge'

export function NativeRecoveryBanner({ nativeState }: { nativeState: NativeState | null }) {
  if (!nativeState) return null
  const show = nativeState.recoveryState === 'failed' || nativeState.recoveryState === 'retrying'
  if (!show) return null

  return (
    <section
      id="native-recovery"
      aria-labelledby="native-recovery-title"
      className="mx-5 mt-3 rounded-[14px] border border-[var(--danger-line)] bg-[var(--danger-bg)] px-4 py-3 flex flex-wrap items-center justify-between gap-3"
    >
      <div className="min-w-0 space-y-0.5">
        <div className="flex items-center gap-2 text-[13.5px] font-semibold text-[var(--danger)]">
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <h2 id="native-recovery-title">工作台连接出现问题</h2>
        </div>
        <p id="native-recovery-message" role="status" className="text-[12.5px] text-[var(--text)]">
          {nativeState.recoveryMessage ||
            (nativeState.recoveryState === 'retrying' ? '正在尝试重新连接本地服务…' : '本地服务暂未响应。')}
        </p>
        <p id="native-recovery-draft-warning" className="text-[12px] text-[var(--muted)]">
          重新加载或重连会清空页面上尚未提交的输入。
        </p>
      </div>
      <div className="flex items-center gap-2 shrink-0">
        <button
          id="native-recovery-reload"
          type="button"
          disabled={!nativeState.canReloadWorkbench}
          onClick={() => postNative({ action: 'reloadWorkbench' })}
          className="mac-btn-primary !h-[32px] !px-3.5 text-[12.5px]"
        >
          <RefreshCw className="w-3.5 h-3.5" />
          重新加载页面
        </button>
        <button
          id="native-recovery-reconnect"
          type="button"
          disabled={!nativeState.canReconnectBackend}
          onClick={() => postNative({ action: 'reconnectBackend' })}
          className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px]"
        >
          <PlugZap className="w-3.5 h-3.5" />
          重连本地服务
        </button>
        <button
          id="native-recovery-copy"
          type="button"
          onClick={() => postNative({ action: 'copyDiagnostics' })}
          className="mac-btn-ghost !h-[32px] !px-2.5 text-[12.5px]"
        >
          <Copy className="w-3.5 h-3.5" />
          {nativeState.diagnosticsCopied ? '已复制诊断' : '复制诊断信息'}
        </button>
      </div>
    </section>
  )
}
