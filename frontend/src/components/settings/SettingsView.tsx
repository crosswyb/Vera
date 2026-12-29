import {SpeakerCleanup} from '../meeting/SpeakerCleanup'
import {SpeakerViewFence} from '../meeting/SpeakerViewFence'
import { MinutesBudgetSettings } from '../meeting/MinutesBudget'
import { useEffect, useState } from 'react'
import { ChevronDown, ChevronRight } from 'lucide-react'
import { GlassTabs } from '../liquid-glass'
import { AudioSettingsTab, MAX_CUSTOM_HOTWORDS, parseCustomHotwordInput } from './AudioSettingsTab'
import { AiSettingsTab } from './AiSettingsTab'
import { MemorySettingsTab } from './MemorySettingsTab'
import { OutputSettingsTab } from './OutputSettingsTab'
import { VaultSettings } from './VaultSettings'
import { FeishuSettingsTab } from './FeishuSettingsTab'
import { GeneralSettingsTab } from './GeneralSettingsTab'
import { SpeakerLocalSettingsTab } from './SpeakerLocalSettingsTab'
import { SpeakerSettingsSession } from './SpeakerProfileSettings'
import { postNative } from '../../lib/nativeBridge'
import type {
  DensityPreference,
  LayoutPreference,
  MeetingRecord,
  NativeState,
  ServiceSettingsResponse,
  SettingsTabKey,
  ThemePreference,
} from '../../lib/types'

export interface SettingsViewProps {
  readinessActions?: React.ReactNode
  onOpenChecks?: () => void
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }) => Promise<T>
  speakerProfiles?: {scope:number; current:()=>boolean}
  speakerCleanup?: {scope:number; current:()=>boolean}
  speakerLocalAvailable?: boolean
  speakerLocalEnabled?: boolean
  minutesV2Enabled?: boolean
  minutesMeetings?: MeetingRecord[]
  minutesMeetingId?: string
  minutesAuthGeneration?: number
  focusBudget?: boolean
  onSpeakerLocalSettingsChanged?: () => void
  activeTab: SettingsTabKey
  isOwner: boolean
  nativeAvailable: boolean
  nativeState: NativeState | null
  effectiveTheme: 'light' | 'dark'
  themePreference: ThemePreference
  layoutPreference: LayoutPreference
  densityPreference: DensityPreference
  storageRefreshSeq: number
  settings: ServiceSettingsResponse | null
  onTabChange: (tab: SettingsTabKey) => void
  onSettingsUpdated: (s: ServiceSettingsResponse) => void
  onReloadSettings: () => Promise<void>
  onFeishuSettingsSaved?: () => void
  onThemePreferenceChange: (pref: ThemePreference) => void
  onLayoutPreferenceChange: (pref: LayoutPreference) => void
  onDensityPreferenceChange: (pref: DensityPreference) => void
  onOpenTranscriptSource: (meetingId: string, segmentId: string) => void
  onOpenSummaryRevision: (meetingId: string, anchor?: string) => void
}

export function SettingsView(props: SettingsViewProps) {
  const {
    api,
    activeTab,
    isOwner,
    nativeAvailable,
    nativeState,
    effectiveTheme,
    settings,
    onTabChange,
    onSettingsUpdated,
    onReloadSettings,
  } = props

  const [reloadError, setReloadError] = useState('')
  const [focusHotwordsSeq, setFocusHotwordsSeq] = useState(0)
  const [outputPrefsOpen, setOutputPrefsOpen] = useState(activeTab === 'output')
  const obsidianAvailable = Boolean(
    isOwner &&
      nativeAvailable &&
      (props.minutesV2Enabled ?? settings?.capabilities?.minutes_v2) === true,
  )
  const effectiveTab: SettingsTabKey =
    activeTab === 'output'
      ? 'memory'
      : activeTab === 'obsidian' && !obsidianAvailable
        ? 'start'
        : activeTab

  useEffect(() => {
    if (activeTab === 'output') {
      setOutputPrefsOpen(true)
    }
  }, [activeTab])

  useEffect(() => {
    if (isOwner && !settings) {
      void onReloadSettings().catch((e) =>
        setReloadError(e instanceof Error ? e.message : '读取设置失败'),
      )
    }
  }, [isOwner])

  const liveProv = settings?.speech?.live_provider || 'apple_local'
  const qwenReady = nativeState?.qwenModel?.status === 'installed'
  const appleReady = nativeState?.modelState === 'installed'
  const audioReady =
    liveProv === 'qwen_local'
      ? qwenReady
      : liveProv === 'apple_local'
        ? appleReady
        : settings?.speech?.verification?.[liveProv]?.live?.status === 'passed'
  const audioStateText = audioReady
    ? liveProv === 'qwen_local'
      ? 'Qwen3-ASR 已安装'
      : liveProv === 'apple_local' ? '已安装' : '样本已通过'
    : '待检查'
  const modelConfigured = Boolean(settings?.capabilities?.model_enabled ?? (settings?.model?.enabled && settings?.model?.api_key_configured))
  const searchConfigured = Boolean(
    settings?.capabilities?.search_enabled ??
      (settings?.search?.enabled && (settings?.search?.effective_key_configured || settings?.search?.api_key_configured)),
  )
  const modelStateText = modelConfigured ? '已启用' : '待配置'
  const searchStateText = searchConfigured ? '已启用' : '待配置'

  const handlePromoteCustomHotwords = async (terms: string[]) => {
    if (!settings) {
      await onReloadSettings()
      throw new Error('正在同步语音转写配置，请再点一次确认。')
    }
    const speech = settings.speech
    const existing = speech?.custom_hotwords ?? []
    const parsed = parseCustomHotwordInput(terms.join('、'), existing, MAX_CUSTOM_HOTWORDS)
    if (parsed.addedCount === 0) {
      if (parsed.overLimit) {
        throw new Error(`常驻热词最多可配置 ${MAX_CUSTOM_HOTWORDS} 个。`)
      }
      return { addedCount: 0, totalCount: existing.length }
    }
    const updated = await api<ServiceSettingsResponse>('/live/v2/settings/speech', {
      method: 'PUT',
      body: {
        revision: settings.revision,
        live_provider: speech?.live_provider || 'apple_local',
        file_provider: speech?.file_provider || 'apple_local',
        fallback_to_apple: speech?.fallback_to_apple ?? true,
        custom_hotwords: parsed.next,
      },
    })
    onSettingsUpdated(updated)
    postNative({ action: 'refreshSpeechSettings' })
    return {
      addedCount: parsed.addedCount,
      totalCount: updated.speech?.custom_hotwords?.length ?? parsed.next.length,
    }
  }

  return (
    <section
      id="settings-view"
      aria-labelledby="settings-title"
      className="h-full min-h-0 overflow-y-auto vera-scroll px-7 py-6 bg-[var(--settings-canvas)]"
    >
      <div className="max-w-[820px] mx-auto space-y-5">
        <header className="space-y-3">
          <h1 id="settings-title" className="text-[22px] font-semibold text-[var(--text)]">
            设置
          </h1>
          <GlassTabs
            key={`settings-tabs-${isOwner}-${obsidianAvailable}`}
            aria-label="设置分类"
            size="sm"
            value={effectiveTab}
            onValueChange={(v) => onTabChange(v)}
            className="vera-glass-tabs w-full [&_[role=radio]]:flex-1"
            highlightClassName="bg-white dark:bg-[#364156] shadow-[0_1px_2px_rgba(15,23,42,0.08)]"
            options={[
                { value: 'start' as SettingsTabKey, label: '首次使用' },
                { value: 'audio' as SettingsTabKey, label: '语音转写' },
                { value: 'ai' as SettingsTabKey, label: '模型与搜索' },
                ...(isOwner
                  ? [
                      { value: 'memory' as SettingsTabKey, label: '记忆' },
                      ...(nativeAvailable && (props.speakerProfiles || props.speakerCleanup || props.speakerLocalAvailable)
                        ? [{
                            value: 'speaker' as SettingsTabKey,
                            label: (props.speakerProfiles || props.speakerCleanup) ? '发言人记忆' : '发言人识别',
                          }]
                        : []),
                      ...(obsidianAvailable
                        ? [{ value: 'obsidian' as SettingsTabKey, label: 'Obsidian' }]
                        : []),
                      { value: 'feishu' as SettingsTabKey, label: '飞书同步' },
                    ]
                  : []),
              { value: 'general' as SettingsTabKey, label: '通用' },
            ]}
          />
          {reloadError && <p className="text-[12.5px] text-[var(--danger)]">{reloadError}</p>}
          {props.readinessActions}
        </header>

        {effectiveTab==='speaker'&&isOwner&&nativeAvailable&&props.speakerCleanup?.current()&&<SpeakerCleanup key={'clean'+props.speakerCleanup.scope} api={api} current={props.speakerCleanup.current}/>}
        {effectiveTab === 'speaker' && isOwner && nativeAvailable && props.speakerProfiles?.current() && (
          <SpeakerViewFence preserveShell api={api}>
            <SpeakerSettingsSession openSource={props.onOpenTranscriptSource} key={props.speakerProfiles.scope} api={api} current={props.speakerProfiles.current}/>
          </SpeakerViewFence>
        )}
        {effectiveTab === 'speaker' && isOwner && nativeAvailable && props.speakerLocalAvailable && (
          <SpeakerLocalSettingsTab
            api={api}
            effectiveTheme={effectiveTheme}
            nativeAvailable={nativeAvailable}
            nativeState={nativeState}
            onSettingsChanged={props.onSpeakerLocalSettingsChanged}
            onOpenTranscriptSource={props.onOpenTranscriptSource}
          />
        )}
        {effectiveTab === 'speaker' && !(isOwner && nativeAvailable && (props.speakerProfiles?.current() || props.speakerCleanup?.current() || props.speakerLocalAvailable)) && (
          <p>当前无可用的本机发言人档案权限。</p>
        )}
        {effectiveTab === 'start' && (
          <div className="space-y-3">
            <div>
              <h2 className="text-[15.5px] font-semibold text-[var(--text)]">你想怎样使用真实交互？</h2>
              <p className="text-[13px] text-[var(--muted)] mt-0.5">
                只做转写，先检查本机中文模型即可；按需开启 AI 查证与飞书同步。
              </p>
            </div>
            <div className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] overflow-hidden mac-settings-list">
              {[
                {
                  tab: 'audio' as SettingsTabKey,
                  title: '收听会议或导入录音',
                  desc: '选择实时会议和音频文件的转写方式。支持 Apple 中文识别与 Qwen3-ASR 本机离线模型。',
                  status: audioStateText,
                  ready: audioReady,
                },
                {
                  tab: 'ai' as SettingsTabKey,
                  title: '识别问题、生成 AI 纪要',
                  desc: '选择文字模型并测试连接，已有兼容配置可直接切换。',
                  status: modelStateText,
                  ready: modelConfigured,
                },
                {
                  tab: 'ai' as SettingsTabKey,
                  title: '为查证结果查找网页来源',
                  desc: '选择联网搜索服务商；找到可引用的网页原文或摘录时，查证结果会附上出处。',
                  status: searchStateText,
                  ready: searchConfigured,
                },
                ...(isOwner && nativeAvailable && props.speakerLocalAvailable
                  ? [
                      {
                        tab: 'speaker' as SettingsTabKey,
                        title: '区分发言人与本机声纹识别（Beta）',
                        desc: '离线区分同场不同发言人，可选登记本机声纹并在跨场会议中给出建议称呼。',
                        status: props.speakerLocalEnabled ? '已启用' : '按需开启',
                        ready: Boolean(props.speakerLocalEnabled),
                      },
                    ]
                  : []),
                ...(obsidianAvailable
                  ? [
                      {
                        tab: 'obsidian' as SettingsTabKey,
                        title: '将纪要存入 Obsidian',
                        desc: '连接本机私人笔记库。你可以逐篇存入，也可以为新会议开启自动存入。',
                        status: '按需开启',
                        ready: false,
                      },
                    ]
                  : []),
                ...(isOwner
                  ? [
                      {
                        tab: 'feishu' as SettingsTabKey,
                        title: '把查证结果发到飞书',
                        desc: '连接本机飞书账号并选择云空间文件夹，可按需开启群聊提醒。',
                        status: '按需开启',
                        ready: false,
                      },
                    ]
                  : []),
              ].map((item) => (
                <button
                  key={item.title}
                  type="button"
                  onClick={() => onTabChange(item.tab)}
                  className="w-full text-left px-4 py-3.5 hover:bg-[var(--nav-hover)] flex items-center justify-between gap-4 transition-colors cursor-pointer"
                >
                  <div className="min-w-0">
                    <div className="text-[14px] font-semibold text-[var(--text)]">{item.title}</div>
                    <p className="text-[12.5px] text-[var(--muted)] mt-0.5">{item.desc}</p>
                  </div>
                  <span className="inline-flex items-center gap-1.5 shrink-0">
                    <span
                      className={`rounded-full px-2.5 py-0.5 text-[11.5px] font-medium ${
                        item.ready
                          ? 'bg-[var(--success-bg)] text-[var(--success)]'
                          : 'bg-[var(--panel)] text-[var(--muted)]'
                      }`}
                    >
                      {item.status}
                    </span>
                    <ChevronRight className="w-4 h-4 text-[var(--muted)]" />
                  </span>
                </button>
              ))}
            </div>
          </div>
        )}

        {effectiveTab === 'audio' && (
          <AudioSettingsTab
            api={api}
            settings={settings}
            isOwner={isOwner}
            nativeAvailable={nativeAvailable}
            nativeState={nativeState}
            focusHotwordsSeq={focusHotwordsSeq}
            onSettingsUpdated={onSettingsUpdated}
            onReload={onReloadSettings}
          />
        )}

        {effectiveTab === 'ai' && isOwner && props.minutesV2Enabled && props.minutesMeetings && (
          <MinutesBudgetSettings api={api} meetings={props.minutesMeetings} meetingId={props.minutesMeetingId}
            focus={props.focusBudget} key={props.minutesAuthGeneration} />
        )}
        {effectiveTab === 'ai' && (
          <AiSettingsTab
            api={api}
            settings={settings}
            isOwner={isOwner}
            onSettingsUpdated={onSettingsUpdated}
            onReload={onReloadSettings}
          />
        )}

        {effectiveTab === 'memory' && isOwner && (
          <div className="space-y-5">
            <MemorySettingsTab
              api={api}
              effectiveTheme={effectiveTheme}
              customHotwords={settings?.speech?.custom_hotwords ?? []}
              customHotwordCount={settings?.speech?.custom_hotwords?.length ?? 0}
              onPromoteCustomHotwords={handlePromoteCustomHotwords}
              onOpenCustomHotwords={() => {
                onTabChange('audio')
                setFocusHotwordsSeq((s) => s + 1)
              }}
              onOpenTranscriptSource={props.onOpenTranscriptSource}
              onOpenSummaryRevision={props.onOpenSummaryRevision}
            />
            <section className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] overflow-hidden">
              <button
                type="button"
                aria-expanded={outputPrefsOpen}
                onClick={() => setOutputPrefsOpen((v) => !v)}
                className="w-full px-5 py-4 flex items-center justify-between gap-3 text-left hover:bg-[var(--nav-hover)] transition-colors cursor-pointer"
              >
                <div className="min-w-0">
                  <div className="text-[14.5px] font-semibold text-[var(--text)]">写作偏好与习惯</div>
                  <p className="text-[12.5px] text-[var(--muted)] mt-0.5">
                    管理纪要写法、项目别名和固定用词
                  </p>
                </div>
                <ChevronDown
                  className={`w-4 h-4 text-[var(--muted)] shrink-0 transition-transform duration-150 ${
                    outputPrefsOpen ? 'rotate-180' : ''
                  }`}
                />
              </button>
              {outputPrefsOpen && (
                <div className="px-5 pb-5 pt-1 border-t border-[var(--line)]">
                  <OutputSettingsTab api={api} isOwner={isOwner} />
                </div>
              )}
            </section>
          </div>
        )}

        {effectiveTab === 'obsidian' && obsidianAvailable && (
          <VaultSettings key={props.minutesAuthGeneration} api={api} effectiveTheme={effectiveTheme} />
        )}
        {effectiveTab === 'feishu' && isOwner && (
          <FeishuSettingsTab api={api} onSettingsSaved={props.onFeishuSettingsSaved} />
        )}

        {effectiveTab === 'general' && (
          <GeneralSettingsTab
            api={api}
            isOwner={isOwner}
            nativeAvailable={nativeAvailable}
            nativeState={nativeState}
            effectiveTheme={effectiveTheme}
            settings={settings}
            themePreference={props.themePreference}
            layoutPreference={props.layoutPreference}
            densityPreference={props.densityPreference}
            storageRefreshSeq={props.storageRefreshSeq}
            onThemePreferenceChange={props.onThemePreferenceChange}
            onLayoutPreferenceChange={props.onLayoutPreferenceChange}
            onDensityPreferenceChange={props.onDensityPreferenceChange}
            onSettingsUpdated={onSettingsUpdated}
            onOpenChecks={props.onOpenChecks}
          />
        )}
      </div>
    </section>
  )
}
