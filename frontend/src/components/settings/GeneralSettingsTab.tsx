import { useEffect, useRef, useState } from 'react'
import { Download, FolderOpen, RefreshCw } from 'lucide-react'
import { SettingsSwitch } from './SettingsSwitch'
import type {
  DensityPreference,
  LayoutPreference,
  NativeState,
  ServiceSettingsResponse,
  ThemePreference,
} from '../../lib/types'
import { formatBytes, formatTime } from '../../lib/format'
import { postNative } from '../../lib/nativeBridge'

export interface GeneralSettingsTabProps {
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }) => Promise<T>
  isOwner: boolean
  nativeAvailable: boolean
  nativeState: NativeState | null
  effectiveTheme?: 'light' | 'dark'
  settings: ServiceSettingsResponse | null
  themePreference: ThemePreference
  layoutPreference: LayoutPreference
  densityPreference: DensityPreference
  storageRefreshSeq: number
  onThemePreferenceChange: (pref: ThemePreference) => void
  onLayoutPreferenceChange: (pref: LayoutPreference) => void
  onDensityPreferenceChange: (pref: DensityPreference) => void
  onSettingsUpdated: (s: ServiceSettingsResponse) => void
  onOpenChecks?: () => void
}

export function describeUpdateStatus(updates?: NativeState['updates']): string {
  if (!updates) return '当前处于浏览器预览模式，仅 macOS 桌面应用支持自动更新。'
  if (updates.state === 'checking') return '正在检查更新…'
  if (updates.state === 'downloading') return '正在下载新版本…'
  if (updates.state === 'verifying') return '正在校验更新包签名…'
  if (updates.state === 'installing') return '正在安装更新并准备重新打开…'
  if (updates.state === 'ready') {
    return `新版 ${updates.latestVersion || ''} 已下载就绪，可立即安装并重新打开。`
  }
  if (updates.error) return updates.error
  if (updates.available) return `发现新版本 ${updates.latestVersion || ''}。`
  return `当前已是最新版本（build ${updates.currentBuild ?? '—'}）`
}

export function GeneralSettingsTab({
  api,
  isOwner,
  nativeAvailable,
  nativeState,
  effectiveTheme = 'light',
  settings,
  themePreference,
  layoutPreference,
  densityPreference,
  storageRefreshSeq,
  onThemePreferenceChange,
  onLayoutPreferenceChange,
  onDensityPreferenceChange,
  onSettingsUpdated,
  onOpenChecks,
}: GeneralSettingsTabProps) {
  const [outputRoot, setOutputRoot] = useState('正在读取保存位置…')
  const [retentionNote, setRetentionNote] = useState('')
  const [indexPending, setIndexPending] = useState(false)
  const [archiveBusy, setArchiveBusy] = useState(false)
  const [archiveResult, setArchiveResult] = useState('')
  const loadGenRef = useRef(0)

  useEffect(() => {
    const gen = ++loadGenRef.current
    setIndexPending(false)
    void (async () => {
      try {
        const res = await api<{
          output_root?: string
          retention_days?: number
          attachment_index_maintenance_pending?: boolean
        }>('/live/v2/storage')
        if (loadGenRef.current !== gen) return
        setOutputRoot(res.output_root || '默认会议目录')
        setIndexPending(res.attachment_index_maintenance_pending === true)
        if (res.retention_days) {
          setRetentionNote(`本地会议记录默认长期保留（归档周期参考：${res.retention_days} 天）。`)
        }
      } catch (err) {
        if (loadGenRef.current === gen) {
          setOutputRoot(err instanceof Error ? err.message : '读取保存位置失败')
        }
      }
    })()
  }, [storageRefreshSeq])

  const updates = nativeState?.updates
  const updateBusy = ['checking', 'downloading', 'verifying', 'installing'].includes(
    updates?.state || '',
  )
  const canInstallUpdate = Boolean(
    updates?.state === 'ready' && !updates.installBlockedReason && !updateBusy,
  )

  const handleToggleKeepCaf = async (checked: boolean) => {
    if (!settings || !isOwner || archiveBusy) return
    setArchiveBusy(true)
    setArchiveResult('')
    try {
      const res = await api<{ revision: number; keep_original_caf: boolean }>(
        '/live/v2/settings/archive',
        {
          method: 'PUT',
          body: { revision: settings.revision, keep_original_caf: checked },
        },
      )
      onSettingsUpdated({
        ...settings,
        revision: res.revision,
        keep_original_caf: res.keep_original_caf,
      })
      setArchiveResult(checked ? '已开启：下次开始收听后将额外保留原始 CAF 录音。' : '已关闭：会后仅保留 M4A 录音。')
    } catch (err) {
      setArchiveResult(err instanceof Error ? err.message : '保存归档设置失败')
    } finally {
      setArchiveBusy(false)
    }
  }

  return (
    <div className="space-y-5">
      {/* Software Updates */}
      <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-3.5">
        <h2 className="text-[15px] font-semibold text-[var(--text)]">软件更新</h2>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="text-[14px] font-medium text-[var(--text)]">
              真实交互 · Vera{' '}
              {updates?.currentVersion
                ? updates.currentBuild
                  ? `${updates.currentVersion} (build ${updates.currentBuild})`
                  : updates.currentVersion
                : ''}
            </div>
            <p role="status" className="text-[12.5px] text-[var(--body-ink)] mt-0.5">
              {describeUpdateStatus(updates)}
            </p>
          </div>
          <div className="flex items-center gap-2">
            <button
              id="check-updates"
              type="button"
              disabled={!nativeAvailable || updateBusy}
              onClick={() => postNative({ action: 'checkForUpdates' })}
              className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px]"
            >
              <RefreshCw className="w-3.5 h-3.5" />
              检查更新
            </button>
            {updates?.state === 'ready' && (
              <button
                id="install-update"
                type="button"
                disabled={!canInstallUpdate}
                onClick={() => postNative({ action: 'installUpdate' })}
                className="mac-btn-primary !h-[32px] !px-3.5 text-[12.5px]"
              >
                <Download className="w-3.5 h-3.5" />
                安装并重新打开
              </button>
            )}
          </div>
        </div>

        {updates?.state === 'downloading' && (
          <div className="space-y-1">
            <div className="h-1.5 rounded-full bg-[var(--panel)] overflow-hidden">
              <div
                className="h-full rounded-full bg-[var(--accent)] transition-[width] duration-200"
                style={{ width: `${Math.round((updates.downloadProgress ?? 0) * 100)}%` }}
              />
            </div>
            <div className="text-[11.5px] text-[var(--muted)] mono-num">
              {updates.downloadedBytes ? formatBytes(updates.downloadedBytes) : ''}
              {updates.totalBytes ? ` / ${formatBytes(updates.totalBytes)}` : ''}
            </div>
          </div>
        )}

        {updates?.installBlockedReason && updates.state === 'ready' && (
          <p className="text-[12.5px] text-[var(--warning)]">{updates.installBlockedReason}</p>
        )}

        {updates?.error && (
          <button
            id="open-update-release"
            type="button"
            onClick={() => postNative({ action: 'openUpdateRelease' })}
            className="text-[12.5px] text-[var(--accent-ink)] hover:underline"
          >
            打开官方下载页 ↗
          </button>
        )}

        {updates?.checkedAt && (
          <p className="text-[11.5px] text-[var(--muted)] mono-num">
            上次检查：{formatTime(updates.checkedAt, true)}
          </p>
        )}

        <p className="text-[12px] text-[var(--muted)]">
          启动后自动检查，运行期间每 6 小时检查一次。发现新版会自动下载，完成后再由你确认安装并重新打开应用。
        </p>

        {updates?.notes && (
          <details className="rounded-xl border border-[var(--line)] bg-[var(--panel)] p-3 text-[12px]">
            <summary className="cursor-pointer font-medium text-[var(--body-ink)]">新版发布说明</summary>
            <pre className="mt-2 whitespace-pre-wrap text-[var(--body-ink)] font-sans">{updates.notes}</pre>
          </details>
        )}
      </section>

      {/* Appearance */}
      <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-4">
        <h2 className="text-[15px] font-semibold text-[var(--text)]">外观与布局</h2>
        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          <div className="space-y-1.5">
            <label htmlFor="theme-preference" className="text-[13px] font-medium text-[var(--text)]">
              主题
            </label>
            <select
              id="theme-preference"
              value={themePreference}
              onChange={(e) => onThemePreferenceChange(e.target.value as ThemePreference)}
              className="vera-select w-full"
            >
              <option value="system">跟随系统</option>
              <option value="light">浅色</option>
              <option value="dark">深色</option>
            </select>
          </div>
          <div className="space-y-1.5">
            <label htmlFor="layout-preference" className="text-[13px] font-medium text-[var(--text)]">
              界面布局
            </label>
            <select
              id="layout-preference"
              value={layoutPreference}
              onChange={(e) => onLayoutPreferenceChange(e.target.value as LayoutPreference)}
              className="vera-select w-full"
            >
              <option value="a">静阅（双栏）</option>
              <option value="b">全景（三栏）</option>
            </select>
          </div>
          <div className="space-y-1.5">
            <label htmlFor="density-preference" className="text-[13px] font-medium text-[var(--text)]">
              内容密度
            </label>
            <select
              id="density-preference"
              value={densityPreference}
              onChange={(e) => onDensityPreferenceChange(e.target.value as DensityPreference)}
              className="vera-select w-full"
            >
              <option value="comfortable">舒适</option>
              <option value="compact">紧凑</option>
            </select>
          </div>
        </div>
      </section>

      {/* Storage Location */}
      <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-3">
        <h2 className="text-[15px] font-semibold text-[var(--text)]">保存与回看</h2>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0">
            <div className="text-[13px] font-medium text-[var(--text)]">会议文件保存位置</div>
            <p className="text-[12.5px] text-[var(--muted)] font-mono break-all mt-0.5">{outputRoot}</p>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              disabled={!nativeAvailable}
              onClick={() => postNative({ action: 'openOutput' })}
              className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px]"
            >
              <FolderOpen className="w-3.5 h-3.5" />
              打开文件夹
            </button>
            <button
              type="button"
              disabled={!nativeAvailable || !isOwner}
              onClick={() => postNative({ action: 'chooseOutputDirectory' })}
              className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px]"
            >
              选择文件夹
            </button>
          </div>
        </div>
        <p className="text-[12px] text-[var(--muted)]">
          修改后仅新建会议使用此位置，已有会议资料不移动。{retentionNote}
        </p>
        {isOwner && indexPending && (
          <div role="status" className="rounded-xl bg-[var(--warning-bg)] px-3.5 py-2.5 text-[12.5px] text-[var(--body-ink)]">
            <p className="font-medium text-[var(--warning)]">本机资料全文索引待维护</p>
            <p>已移除的资料不会再出现在本场检索结果中。默认工作区会在下次空闲启动时尝试整理小型索引。大型索引或自定义工作区需退出 Vera 后手动维护。原始文件、系统快照和备份不会自动删除。</p>
          </div>
        )}
      </section>

      {/* Recording Archive */}
      <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-2.5">
        <div className="flex items-center justify-between gap-3">
          <div>
            <h2 className="text-[15px] font-semibold text-[var(--text)]">录音归档</h2>
            <p className="text-[12.5px] text-[var(--muted)] mt-0.5">
              实时录音会后默认压缩为 M4A；开启此项将额外保留无损 CAF 原始录音。
            </p>
          </div>
          <SettingsSwitch
            checked={Boolean(settings?.keep_original_caf)}
            disabled={!isOwner || !settings || archiveBusy}
            ariaLabel="额外保留无损 CAF 原始录音"
            onChange={(v) => void handleToggleKeepCaf(v)}
          />
        </div>
        {archiveResult && (
          <p role="status" className="text-[12px] text-[var(--body-ink)]">
            {archiveResult}
          </p>
        )}
      </section>

      {/* Diagnostics & About / OSS Licenses */}
      <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2.5 min-w-0">
            <img
              src="/static/vera-icon.png"
              alt="Vera"
              className="w-7 h-7 rounded-lg object-cover shrink-0"
            />
            <div className="min-w-0">
              <h2 className="text-[15px] font-semibold text-[var(--text)]">关于与诊断</h2>
              <p className="text-[12px] text-[var(--muted)]">
                真实交互 · Vera{' '}
                {updates?.currentVersion
                  ? updates.currentBuild
                    ? `${updates.currentVersion} (build ${updates.currentBuild})`
                    : updates.currentVersion
                  : ''}
              </p>
            </div>
          </div>
          {onOpenChecks && (
            <button
              type="button"
              onClick={onOpenChecks}
              className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px]"
            >
              运行检查
            </button>
          )}
        </div>
        <details className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/55 px-3.5 py-2.5 text-[12px] text-[var(--muted)]">
          <summary className="cursor-pointer font-medium text-[var(--body-ink)] select-none">
            第三方模型与开源许可
          </summary>
          <p className="mt-2 leading-relaxed">
            本机发言人模型许可：LS-EEND（MIT · Audio-WestlakeU / Fluid Inference CoreML 转换版）· Speaker Diarization Community-1（CC-BY-4.0 · pyannote / WeSpeaker / BUT Speech@FIT / Fluid Inference CoreML 转换版；完整条款与学术引用见应用包内 ThirdParty/speaker-models）。
          </p>
        </details>
      </section>
    </div>
  )
}
