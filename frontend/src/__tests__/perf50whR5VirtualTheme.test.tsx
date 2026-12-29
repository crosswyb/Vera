import React, { useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

import { FeishuSettingsTab, localTime } from '../components/settings/FeishuSettingsTab'
import { OutputSettingsTab } from '../components/settings/OutputSettingsTab'
import { SpeakerLocalSettingsTab } from '../components/settings/SpeakerLocalSettingsTab'
import { ActivityDialog } from '../components/dialogs/ContentDialogs'
import { PersonalNotes } from '../components/meeting/MinutesWorkspace'
import { VaultRelations } from '../components/meeting/VaultRelations'
import { VaultKnowledge } from '../components/meeting/VaultKnowledge'
import { VaultMeetingTools } from '../components/meeting/VaultMeetingTools'
import { LocalVaultLookup } from '../components/meeting/LocalVaultLookup'
import { TopBar } from '../components/layout/TopBar'
import { TranscriptPane } from '../components/meeting/TranscriptPane'
import { applyThemeToDom } from '../lib/preferences'
import type {
  FeishuSettingsPayload,
  MeetingRecord,
  MeetingSnapshot,
  MemoryPreferencesResponse,
  SpeakerLocalProfile,
} from '../lib/types'
import type { Vault, VaultApi } from '../lib/vaultTypes'

function makeRect(left: number, top: number, width: number, height: number): DOMRect {
  return {
    x: left,
    y: top,
    left,
    top,
    width,
    height,
    right: left + width,
    bottom: top + height,
    toJSON: () => ({}),
  } as DOMRect
}

function makeMeeting(id = 'synthetic-m1'): MeetingRecord {
  return {
    id,
    title: '合成性能回归会议',
    state: 'running',
    created_at: 1700000000,
    updated_at: 1700000100,
  }
}

describe('50WH R5 Frontend Virtualization, Lazy Disclosure & Theme Fast Paths', () => {
  afterEach(() => {
    cleanup()
    document.documentElement.className = ''
    document.documentElement.removeAttribute('data-theme')
    document.documentElement.removeAttribute('style')
    vi.restoreAllMocks()
  })

  it('localTime() produces 100% character-for-character parity with Date.prototype.toLocaleString("zh-CN")', () => {
    const timestamps = [
      0,
      1,
      59,
      100,
      3600,
      12 * 3600,
      16 * 3600,
      16 * 3600 + 1,
      23 * 3600 + 3599,
      86400,
      946684800,
      946720805,
      1609459200,
      1700000000,
      1735689600,
      1735733045,
      1766707200,
      1766743209,
      1766764800,
      1766768109,
      1766793599,
      -86400,
      Number.NaN,
    ]
    for (const s of timestamps) {
      expect(localTime(s)).toBe(new Date(s * 1000).toLocaleString('zh-CN'))
    }
  })

  it('FeishuSettingsTab: closed <details> mounts 0 job rows for 5,000 jobs; expand + 2,000 receipts stay virtualized; typing keeps focus & bounded DOM', async () => {
    const jobs = Array.from({ length: 5000 }, (_, i) => ({
      id: `job-${i}`,
      title: `合成同步任务-${i}`,
      state: 'sent',
      state_label: '已发送',
      url: 'https://example.feishu.cn/docx/synthetic' + i,
      approvals: [{ stage: 'document' as const, kind: 'auto' as const, actor: '合成主持人', at: 1766743200 + i }],
    }))
    const deleted_receipts = Array.from({ length: 2000 }, (_, i) => ({
      id: `receipt-0000${i}`,
      document: 'received' as const,
      message: 'unknown' as const,
      deleted_at: 1766700000 + i,
      expires_at: 1766800000 + i,
    }))
    const payload: FeishuSettingsPayload = {
      settings: {
        revision: 5,
        enabled: true,
        folder_token: 'folder-tok',
        folder_name: '合成资料库',
        chat_id: 'chat-1',
        chat_name: '合成通知群',
      },
      pending: { items: [], more: false },
      jobs,
      deleted_receipts,
    }
    const api = vi.fn(async (path: string) => {
      if (path.endsWith('/status')) return { authorized: true, user_name: '合成账号', configured: true }
      if (path.endsWith('/settings')) return payload
      throw new Error('Unexpected path: ' + path)
    })

    const { container } = render(<FeishuSettingsTab api={api as never} />)
    await screen.findByText('最近同步记录 (5000)')

    // Closed <details> mounts 0 job rows
    expect(screen.queryByText('合成同步任务-0')).toBeNull()
    expect(screen.queryByText('合成同步任务-4999')).toBeNull()
    // Deleted receipts (2,000) are virtualized (bounded DOM, far below 2,000 rows)
    expect(screen.getByText(/编号 pt-00000/)).toBeInTheDocument()
    expect(screen.queryByText(/编号 00001999/)).toBeNull()
    expect(container.querySelectorAll('*').length).toBeLessThan(600)

    // Expand recent jobs <details>: mounts only virtualized slice of 5,000 jobs
    fireEvent.click(screen.getByText('最近同步记录 (5000)'))
    expect(screen.getByText('合成同步任务-0')).toBeInTheDocument()
    expect(screen.queryByText('合成同步任务-4999')).toBeNull()
    expect(container.querySelectorAll('*').length).toBeLessThan(1200)

    // Typing in folder input stays fast, preserves focus and DOM cap
    const folderInput = screen.getByLabelText('云文档保存位置') as HTMLInputElement
    folderInput.focus()
    for (let k = 0; k < 10; k++) {
      fireEvent.change(folderInput, { target: { value: `https://example.feishu.cn/folder/${k}` } })
    }
    expect(document.activeElement).toBe(folderInput)
    expect(folderInput.value).toBe('https://example.feishu.cn/folder/9')
    expect(container.querySelectorAll('*').length).toBeLessThan(1200)
  })

  it('FeishuSettingsTab: small accounts (<=40 items) render all items directly without virtualization scroll wrapper', async () => {
    const jobs = Array.from({ length: 12 }, (_, i) => ({
      id: `small-job-${i}`,
      title: `小账户任务-${i}`,
      state: 'sent',
    }))
    const deleted_receipts = Array.from({ length: 5 }, (_, i) => ({
      id: `small-rcpt-${i}`,
      document: 'received' as const,
      message: 'received' as const,
      deleted_at: 1766700000 + i,
      expires_at: 1766800000 + i,
    }))
    const api = vi.fn(async (path: string) => {
      if (path.endsWith('/status')) return { authorized: true, user_name: '小账户', configured: true }
      return { settings: { revision: 1, enabled: false }, jobs, deleted_receipts }
    })

    const { container } = render(<FeishuSettingsTab api={api as never} />)
    await screen.findByText('最近同步记录 (12)')
    expect(screen.getByText(/编号 l-rcpt-4/)).toBeInTheDocument()
    fireEvent.click(screen.getByText('最近同步记录 (12)'))
    expect(screen.getByText('小账户任务-11')).toBeInTheDocument()
    expect(container.querySelector('.max-h-\\[460px\\]')).toBeNull()
    expect(container.querySelector('.max-h-\\[420px\\]')).toBeNull()
  })

  it('ActivityDialog (2,000 events) & PersonalNotes (2,000 notes) virtualize >40 items and preserve <=40 small list behavior', async () => {
    // 1. ActivityDialog with 2,000 items
    const snapshot = {
      meeting: makeMeeting(),
      activity: Array.from({ length: 2000 }, (_, i) => ({
        id: `act-${i}`,
        title: `合成事件-${i}`,
        at: 1766700000 + i,
        message: `事件详情-${i}`,
      })),
    } as unknown as MeetingSnapshot

    const { unmount: unmountAct } = render(
      <ActivityDialog open effectiveTheme="light" onOpenChange={() => {}} snapshot={snapshot} />,
    )
    expect(screen.getByText('合成事件-0')).toBeInTheDocument()
    expect(screen.queryByText('合成事件-1999')).toBeNull()
    expect(document.querySelectorAll('ol li').length).toBeLessThan(60)
    const activityOl = document.querySelector('ol') as HTMLOListElement
    const activityScroller = activityOl.parentElement as HTMLDivElement
    expect(activityScroller.className).toContain('max-h-[360px]')
    expect(activityScroller.className).toContain('overflow-y-auto')
    expect(activityScroller.style.paddingTop).toBe('')
    expect(activityScroller.style.paddingBottom).toBe('')
    expect(activityOl.className).not.toContain('max-h-[360px]')
    expect(activityOl.className).not.toContain('overflow-y-auto')
    expect(parseFloat(activityOl.style.paddingBottom)).toBeGreaterThan(0)
    unmountAct()

    // 2. PersonalNotes with 2,000 notes
    const notes = Array.from({ length: 2000 }, (_, i) => ({
      id: `note-${i}`,
      text: `合成手记标题-${i}\n正文第二行-${i}`,
      offset_ms: i * 1000,
      revision: 1,
    }))
    const notesApi = vi.fn(async () => ({ notes }))
    const { container } = render(<PersonalNotes api={notesApi as unknown as VaultApi} base="/live/v2/meetings/s1" />)
    await screen.findByText(/合成手记标题-0/)
    expect(screen.queryByText(/合成手记标题-1999/)).toBeNull()
    expect(container.querySelectorAll('details').length).toBeLessThan(60)

    const textarea = container.querySelector('textarea') as HTMLTextAreaElement
    textarea.focus()
    for (let k = 0; k < 10; k++) {
      fireEvent.change(textarea, { target: { value: `新手记输入-${k}` } })
    }
    expect(document.activeElement).toBe(textarea)
    expect(container.querySelectorAll('details').length).toBeLessThan(60)
  })

  it('VaultRelations (3,000 bindings), VaultMeetingTools (1,500 exports), LocalVaultLookup (200 hits), OutputSettingsTab (1,000 rules) & SpeakerLocalSettingsTab (400 profiles) cap DOM on huge accounts', async () => {
    // 1. VaultRelations with 3,000 bindings
    const vault: Vault = {
      id: 'vault-1',
      name: '合成笔记库',
      enabled: true,
      paused: false,
      auto: false,
      template: 'default',
      folder: 'Meetings',
      quotes: false,
      shared: false,
      epoch: 1,
      outputs: ['minutes', 'personal', 'verification', 'knowledge'],
      match_folders: ['客户'],
      read_folders: ['客户'],
      purposes: ['ask', 'verify', 'understand', 'organize'],
    }
    const relApi = vi.fn(async (path: string) => {
      if (path.endsWith('/bindings')) {
        return {
          items: Array.from({ length: 3000 }, (_, i) => ({
            id: `bind-${i}`,
            entity: `合成实体-${i}`,
            path: `客户/实体-${i}.md`,
            scope: 'meeting',
          })),
          reusable: Array.from({ length: 200 }, (_, i) => ({
            id: `reuse-${i}`,
            entity: `合成复用-${i}`,
            path: `客户/复用-${i}.md`,
            scope: 'reusable',
          })),
        }
      }
      return {}
    })
    const rel = render(<VaultRelations api={relApi as unknown as VaultApi} v={vault} mid="m1" />)
    fireEvent.click(screen.getByText('关联客户、人物、项目或主题'))
    fireEvent.click(screen.getByRole('button', { name: '查看本场及可复用关联' }))
    await screen.findByText(/合成实体-0/)
    expect(screen.queryByText(/合成实体-2999/)).toBeNull()
    expect(rel.container.querySelectorAll('button').length).toBeLessThan(200)
    const nameInput = screen.getByLabelText('要关联的名称') as HTMLInputElement
    nameInput.focus()
    for (let k = 0; k < 5; k++) {
      fireEvent.change(nameInput, { target: { value: `查询-${k}` } })
    }
    expect(document.activeElement).toBe(nameInput)
    rel.unmount()

    // 2. VaultMeetingTools with 1,500 export history rows
    const toolsApi = vi.fn(async (path: string) => {
      if (path.startsWith('/live/v2/vaults?meeting_id=')) return { vaults: [vault] }
      if (path.endsWith('/exports')) {
        return {
          items: Array.from({ length: 1500 }, (_, i) => ({
            id: `exp-${i}`,
            vault_id: 'vault-1',
            kind: 'minutes',
            path: `会议/合成-${i}.md`,
            state: 'written',
            rev: i + 1,
          })),
        }
      }
      return {}
    })
    const tools = render(<VaultMeetingTools api={toolsApi as unknown as VaultApi} meetingId="m1" />)
    fireEvent.click(await screen.findByRole('button', { name: '查看本场同步记录' }))
    await screen.findByText(/会议\/合成-0\.md/)
    expect(screen.queryByText(/会议\/合成-1499\.md/)).toBeNull()
    expect(tools.container.querySelectorAll('*').length).toBeLessThan(800)
    tools.unmount()

    // 3. LocalVaultLookup with 200 search hits
    const lookupApi = vi.fn(async (path: string) => {
      if (path === '/live/v2/vaults') return { vaults: [vault] }
      if (path.endsWith('/search')) {
        return {
          source: '合成库',
          total: 200,
          next_cursor: null,
          results: Array.from({ length: 200 }, (_, i) => ({
            source: '合成库',
            path: `客户/文档-${i}.md`,
            line: i + 1,
            text: `命中片段-${i}`,
          })),
        }
      }
      return {}
    })
    const lookup = render(<LocalVaultLookup api={lookupApi as unknown as VaultApi} purpose="ask" />)
    fireEvent.click(screen.getByRole('button', { name: /查我的笔记/ }))
    const qInput = await screen.findByLabelText('笔记关键词')
    fireEvent.change(qInput, { target: { value: '合成' } })
    fireEvent.click(screen.getByRole('button', { name: '仅本次检索' }))
    await screen.findByText('命中片段-0')
    expect(screen.queryByText('命中片段-199')).toBeNull()
    expect(lookup.container.querySelectorAll('blockquote').length).toBeLessThan(60)
    // Single scroll container (no double nested max-h-56 scrollbars)
    const lookupScrollers = lookup.container.querySelectorAll('.max-h-56')
    expect(lookupScrollers.length).toBe(1)
    const lookupScroller = lookupScrollers[0] as HTMLDivElement
    expect(lookupScroller.style.paddingTop).toBe('')
    expect(lookupScroller.style.paddingBottom).toBe('')
    lookupScroller.scrollTop = 7200
    fireEvent.scroll(lookupScroller)
    expect(screen.queryByText('命中片段-0')).toBeNull()
    expect(lookup.container.querySelectorAll('blockquote').length).toBeGreaterThan(0)
    lookup.unmount()

    // 4. OutputSettingsTab with 1,000 rules & 200 candidates
    const outPayload: MemoryPreferencesResponse = {
      styles: [{ key: 'tone', label: '风格', options: [{ value: 'concise', label: '简洁' }] }],
      rules: Array.from({ length: 1000 }, (_, i) => ({
        id: `rule-${i}`,
        kind: 'term',
        key: `原词-${i}`,
        value: `规范词-${i}`,
      })),
      candidates: Array.from({ length: 200 }, (_, i) => ({
        id: `cand-${i}`,
        kind: 'alias',
        key: `别名-${i}`,
        value: `项目-${i}`,
      })),
    }
    const outApi = vi.fn(async () => outPayload)
    const out = render(<OutputSettingsTab api={outApi as never} isOwner />)
    await screen.findByText('原词-0 → 规范词-0')
    expect(screen.queryByText('原词-999 → 规范词-999')).toBeNull()
    expect(screen.queryByText('别名-199 → 项目-199')).toBeNull()
    fireEvent.change(screen.getByLabelText('偏好类型'), { target: { value: 'term' } })
    const keyInput = screen.getByLabelText('原词') as HTMLInputElement
    keyInput.focus()
    for (let k = 0; k < 10; k++) {
      fireEvent.change(keyInput, { target: { value: `新术语-${k}` } })
    }
    expect(document.activeElement).toBe(keyInput)
    expect(out.container.querySelectorAll('*').length).toBeLessThan(1200)
    out.unmount()

    // 5. SpeakerLocalSettingsTab with 400 profiles + inline rename typing isolation
    const profiles: SpeakerLocalProfile[] = Array.from({ length: 400 }, (_, i) => ({
      profile_id: `sp-${i}`,
      display_name: `合成发言人-${i}`,
      state: 'active',
      version: 1,
      active_samples: 2,
      pending_samples: 0,
      failed_samples: 0,
      cleanup_pending_samples: 0,
      source_meeting_count: 1,
      samples: [],
    }))
    const spApi = vi.fn(async (path: string) => {
      if (path.endsWith('/settings')) return { enabled: true, retention_days: 90 }
      if (path.endsWith('/profiles')) return { profiles, vault_warning: '' }
      return {}
    })
    const sp = render(
      <SpeakerLocalSettingsTab
        api={spApi as never}
        effectiveTheme="light"
        nativeAvailable={false}
        nativeState={null}
        onOpenTranscriptSource={() => {}}
      />,
    )
    await screen.findByText('合成发言人-0')
    expect(screen.queryByText('合成发言人-399')).toBeNull()
    expect(sp.container.querySelectorAll('*').length).toBeLessThan(1500)

    const renameButtons = screen.getAllByRole('button', { name: '改名' })
    fireEvent.click(renameButtons[0])
    const renameInput = screen.getByLabelText('修改发言人称呼') as HTMLInputElement
    renameInput.focus()
    for (let k = 0; k < 8; k++) {
      fireEvent.change(renameInput, { target: { value: `新称呼-${k}` } })
    }
    expect(document.activeElement).toBe(renameInput)
    expect(renameInput.value).toBe('新称呼-7')
    sp.unmount()
  })

  it('Theme toggle preserves DOM node identity & <input> focus on TopBar & TranscriptPane (no effectiveTheme key remounts)', async () => {
    function Harness() {
      const [theme, setTheme] = useState<'light' | 'dark'>('light')
      const [query, setQuery] = useState('')
      const searchRef = React.useRef<HTMLInputElement | null>(null)
      return (
        <div>
          <button type="button" onClick={() => setTheme((t) => (t === 'light' ? 'dark' : 'light'))}>
            toggle-theme
          </button>
          <TopBar
            route="meeting"
            meeting={makeMeeting()}
            effectiveTheme={theme}
            themePreference={theme}
            layout="a"
            nativeState={null}
            searchQuery={query}
            searchInputRef={searchRef}
            meetingSearchResult={null}
            meetingSearchLoading={false}
            meetingSearchOpen={false}
            onSearchChange={setQuery}
            onSearchOpenChange={() => {}}
            onSelectSearchSegment={() => {}}
            onSelectSearchQuestion={() => {}}
            onOpenFullMeetingSearch={() => {}}
            onBackToMeetings={() => {}}
            onLayoutChange={() => {}}
            onToggleTheme={() => setTheme((t) => (t === 'light' ? 'dark' : 'light'))}
            onOpenUpdateSettings={() => {}}
            onSelectAudioSource={() => {}}
          />
          <TranscriptPane
            meeting={makeMeeting()}
            effectiveTheme={theme}
            segments={[]}
            questions={[]}
            hasMoreOlder={false}
            showingOlderPage={false}
            loadingOlder={false}
            followLatest
            focusedSegmentId={null}
            selectedQuestionId={null}
            isListening={false}
            onFollowLatestChange={() => {}}
            onLoadOlder={() => {}}
            onReturnToLatest={() => {}}
            onInspectSegment={() => {}}
            onSelectQuestion={() => {}}
            onAddUtterance={async () => {}}
            onOpenQuestionFromComposer={() => {}}
          />
        </div>
      )
    }

    render(<Harness />)
    const searchInputBefore = document.getElementById('library-search') as HTMLInputElement
    const composerBefore = document.querySelector('#transcript-form input') as HTMLInputElement
    expect(searchInputBefore).not.toBeNull()
    expect(composerBefore).not.toBeNull()

    // Focus search input and rapidly toggle theme 6 times (Harsh condition 4)
    searchInputBefore.focus()
    expect(document.activeElement).toBe(searchInputBefore)
    const toggleBtn = screen.getByRole('button', { name: 'toggle-theme' })
    for (let i = 0; i < 6; i++) {
      fireEvent.click(toggleBtn)
    }
    expect(document.getElementById('library-search')).toBe(searchInputBefore)
    expect(document.querySelector('#transcript-form input')).toBe(composerBefore)
    expect(document.activeElement).toBe(searchInputBefore)

    // Focus transcript composer input, type draft, toggle theme: draft + DOM node + focus preserved!
    await act(async () => {
      composerBefore.focus()
      fireEvent.input(composerBefore, { target: { value: '正在输入的会议笔记' } })
      await Promise.resolve()
    })
    fireEvent.click(toggleBtn)
    expect(document.querySelector('#transcript-form input')).toBe(composerBefore)
    expect(composerBefore.value).toBe('正在输入的会议笔记')
    expect(document.activeElement).toBe(composerBefore)
  })

  it('Virtualization scroll unmount/remount preserves active drafts & expanded rows without re-rendering siblings', async () => {
    // 1. SpeakerLocalSettingsTab: renameDraft survives scroll-away + scroll-back,
    //    autoFocus fires ONLY on initial rename click (never on scroll-back),
    //    and typing triggers 0 re-renders on sibling SpeakerProfileRow.
    let siblingProfileReads = 0
    const profiles: SpeakerLocalProfile[] = Array.from({ length: 120 }, (_, i) => ({
      profile_id: `sp-${i}`,
      display_name: `合成发言人-${i}`,
      state: 'active',
      version: 1,
      active_samples: 2,
      pending_samples: 0,
      failed_samples: 0,
      cleanup_pending_samples: 0,
      source_meeting_count: 1,
      samples: [],
    }))
    Object.defineProperty(profiles[1], 'display_name', {
      enumerable: true,
      get() {
        siblingProfileReads += 1
        return '合成发言人-1'
      },
    })
    const spApi = vi.fn(async (path: string) => {
      if (path.endsWith('/settings')) return { enabled: true, retention_days: 90 }
      if (path.endsWith('/profiles')) return { profiles, vault_warning: '' }
      return {}
    })
    const sp = render(
      <SpeakerLocalSettingsTab
        api={spApi as never}
        effectiveTheme="light"
        nativeAvailable={false}
        nativeState={null}
        onOpenTranscriptSource={() => {}}
      />,
    )
    await screen.findByText('合成发言人-0')
    fireEvent.click(screen.getAllByRole('button', { name: '改名' })[0])
    const renameInput = screen.getByLabelText('修改发言人称呼') as HTMLInputElement
    expect(document.activeElement).toBe(renameInput)

    siblingProfileReads = 0
    for (let k = 0; k < 6; k++) {
      fireEvent.change(renameInput, { target: { value: `草稿称呼-${k}` } })
    }
    expect(siblingProfileReads).toBe(0)
    expect(renameInput.value).toBe('草稿称呼-5')

    const spScroller = sp.container.querySelector('.max-h-\\[60vh\\]') as HTMLDivElement
    expect(spScroller).not.toBeNull()
    spScroller.scrollTop = 6000
    fireEvent.scroll(spScroller)
    expect(screen.queryByLabelText('修改发言人称呼')).toBeNull()

    // Scroll back: draft preserved, NO autofocus hijack
    spScroller.scrollTop = 0
    fireEvent.scroll(spScroller)
    const remountedRenameInput = screen.getByLabelText('修改发言人称呼') as HTMLInputElement
    expect(remountedRenameInput).not.toBe(renameInput)
    expect(remountedRenameInput.value).toBe('草稿称呼-5')
    expect(document.activeElement).not.toBe(remountedRenameInput)
    sp.unmount()

    // 2. VaultKnowledge (<KnowledgeReview>): checked conflict targets, action & scope survive scroll unmount/remount
    //    and typing scope causes 0 re-renders on sibling KnowledgeReview rows.
    const vault: Vault = {
      id: 'vault-k1',
      name: '合成知识库',
      enabled: true,
      paused: false,
      auto: false,
      template: 'default',
      folder: 'Meetings',
      quotes: false,
      shared: false,
      epoch: 2,
      outputs: ['minutes', 'personal', 'verification', 'knowledge'],
      match_folders: ['客户'],
      read_folders: ['客户'],
      purposes: ['ask', 'verify', 'understand', 'organize'],
    }
    let siblingKnowledgeReads = 0
    const knowledgeItems = Array.from({ length: 60 }, (_, i) => ({
      id: `cand-${i}`,
      type: 'method',
      title: `合成候选-${i}`,
      body: `候选正文-${i}`,
      scope: '试点范围',
      reason: '合成理由',
      state: 'proposed',
      evidence_count: 2,
      eligible: true,
      decision_token: `tok-${i}`,
      previous: [
        {
          id: `prior-${i}-a`,
          title: `旧说法-${i}-A`,
          scope: '华北区',
          body: '旧结论A',
          relation: 'conflict',
        },
        {
          id: `prior-${i}-b`,
          title: `旧说法-${i}-B`,
          scope: '华南区',
          body: '旧结论B',
          relation: 'different_scope',
        },
      ],
    }))
    Object.defineProperty(knowledgeItems[1], 'title', {
      enumerable: true,
      get() {
        siblingKnowledgeReads += 1
        return '合成候选-1'
      },
    })
    const kApi = vi.fn(async () => ({ revision: 3, items: knowledgeItems }))
    const vk = render(<VaultKnowledge api={kApi as unknown as VaultApi} v={vault} mid="m-k1" />)
    fireEvent.click(screen.getByText('从会议留下可复用的知识'))
    fireEvent.click(screen.getByRole('button', { name: '读取本场知识候选' }))
    await screen.findByText('合成候选-0')

    const firstArticle = screen.getByText('合成候选-0').closest('article') as HTMLElement
    const cbs = firstArticle.querySelectorAll('input[type="checkbox"]')
    expect(cbs.length).toBe(2)

    siblingKnowledgeReads = 0
    fireEvent.click(cbs[0])
    fireEvent.click(cbs[1])
    const actionSelect = firstArticle.querySelector('select') as HTMLSelectElement
    fireEvent.change(actionSelect, { target: { value: 'restrict' } })
    const scopeInput = firstArticle.querySelector('input:not([type="checkbox"])') as HTMLInputElement
    fireEvent.change(scopeInput, { target: { value: '仅限华东区试点' } })
    expect(siblingKnowledgeReads).toBe(0)

    const vkScroller = vk.container.querySelector('.max-h-\\[320px\\]') as HTMLDivElement
    expect(vkScroller).not.toBeNull()
    vkScroller.scrollTop = 8000
    fireEvent.scroll(vkScroller)
    expect(screen.queryByText('合成候选-0')).toBeNull()

    vkScroller.scrollTop = 0
    fireEvent.scroll(vkScroller)
    const remountedArticle = screen.getByText('合成候选-0').closest('article') as HTMLElement
    const remountedCbs = remountedArticle.querySelectorAll('input[type="checkbox"]') as NodeListOf<HTMLInputElement>
    expect(remountedCbs[0].checked).toBe(true)
    expect(remountedCbs[1].checked).toBe(true)
    expect((remountedArticle.querySelector('select') as HTMLSelectElement).value).toBe('restrict')
    expect((remountedArticle.querySelector('input:not([type="checkbox"])') as HTMLInputElement).value).toBe('仅限华东区试点')
    expect(remountedArticle.querySelector('button')).not.toBeDisabled()
    vk.unmount()

    // 3. VaultMeetingTools (<ArtifactNavigation>): pasted Obsidian URI, confirmation checkbox & open state survive scroll unmount/remount
    let siblingArtifactPathReads = 0
    const exportItems = Array.from({ length: 60 }, (_, i) => ({
      id: `exp-${i}`,
      vault_id: vault.id,
      kind: 'minutes',
      path: `会议/合成导出-${i}.md`,
      state: 'written',
      rev: i + 1,
    }))
    Object.defineProperty(exportItems[1], 'path', {
      enumerable: true,
      get() {
        siblingArtifactPathReads += 1
        return '会议/合成导出-1.md'
      },
    })
    const toolsApi = vi.fn(async (path: string) => {
      if (path.startsWith('/live/v2/vaults?meeting_id=')) return { vaults: [vault] }
      if (path.endsWith('/exports')) return { items: exportItems }
      return {}
    })
    const tools = render(<VaultMeetingTools api={toolsApi as unknown as VaultApi} meetingId="m-t1" />)
    fireEvent.click(await screen.findByRole('button', { name: '查看本场同步记录' }))
    await screen.findByText(/会议\/合成导出-0\.md · 第 1 版/)

    siblingArtifactPathReads = 0
    fireEvent.click(screen.getAllByText('核对此页的 Obsidian 库标识')[0])
    const uriInput = screen.getByLabelText('此文件的 URI') as HTMLInputElement
    fireEvent.change(uriInput, { target: { value: 'obsidian://open?vault=synthetic&file=0' } })
    const agreeCb = screen.getByRole('checkbox', { name: /已核对是同一库中的「会议\/合成导出-0\.md」/ }) as HTMLInputElement
    fireEvent.click(agreeCb)
    expect(siblingArtifactPathReads).toBe(0)
    expect(agreeCb.checked).toBe(true)

    const toolsScroller = tools.container.querySelector('.max-h-\\[320px\\]') as HTMLDivElement
    expect(toolsScroller).not.toBeNull()
    toolsScroller.scrollTop = 3200
    fireEvent.scroll(toolsScroller)
    expect(screen.queryByText(/会议\/合成导出-0\.md · 第 1 版/)).toBeNull()
    expect(screen.queryByLabelText('此文件的 URI')).toBeNull()

    toolsScroller.scrollTop = 0
    fireEvent.scroll(toolsScroller)
    expect(screen.getByText(/会议\/合成导出-0\.md · 第 1 版/)).toBeInTheDocument()
    expect((screen.getByLabelText('此文件的 URI') as HTMLInputElement).value).toBe(
      'obsidian://open?vault=synthetic&file=0',
    )
    expect(
      (screen.getByRole('checkbox', { name: /已核对是同一库中的「会议\/合成导出-0\.md」/ }) as HTMLInputElement)
        .checked,
    ).toBe(true)
    expect(screen.getByRole('button', { name: '核对并绑定库 ID' })).toBeEnabled()
    tools.unmount()

    // 4. PersonalNotes: expanded note state survives scroll unmount/remount & toggling one note does not re-render expanded siblings
    let siblingNoteTextReads = 0
    const notes = Array.from({ length: 60 }, (_, i) => ({
      id: `note-${i}`,
      text: `合成手记标题-${i}\n正文第二行-${i}`,
      offset_ms: i * 1000,
      revision: 1,
    }))
    const notesApi = vi.fn(async () => ({ notes }))
    const pn = render(<PersonalNotes api={notesApi as unknown as VaultApi} base="/live/v2/meetings/s-pn" />)
    await screen.findByText(/合成手记标题-0$/, { selector: 'summary' })

    // Expand note-1 first so its body renders note.text, then attach getter to detect re-renders
    fireEvent.click(screen.getByText(/合成手记标题-1$/, { selector: 'summary' }))
    expect(screen.getByText(/正文第二行-1$/)).toBeInTheDocument()
    Object.defineProperty(notes[1], 'text', {
      enumerable: true,
      get() {
        siblingNoteTextReads += 1
        return '合成手记标题-1\n正文第二行-1'
      },
    })

    siblingNoteTextReads = 0
    fireEvent.click(screen.getByText(/合成手记标题-0$/, { selector: 'summary' }))
    expect(screen.getByText(/正文第二行-0$/)).toBeInTheDocument()
    expect(siblingNoteTextReads).toBe(0)

    const pnScroller = pn.container.querySelector('.max-h-\\[360px\\]') as HTMLDivElement
    expect(pnScroller).not.toBeNull()
    pnScroller.scrollTop = 2800
    fireEvent.scroll(pnScroller)
    expect(screen.queryByText(/合成手记标题-0$/, { selector: 'summary' })).toBeNull()
    expect(screen.queryByText(/正文第二行-0$/)).toBeNull()

    pnScroller.scrollTop = 0
    fireEvent.scroll(pnScroller)
    expect(screen.getByText(/合成手记标题-0$/, { selector: 'summary' })).toBeInTheDocument()
    expect(screen.getByText(/正文第二行-0$/)).toBeInTheDocument()
    pn.unmount()
  })
})

describe('50WH R5 Liquid-Glass Theme Switch, SVG Taint Cache & Downsampled Blur Fast Paths', () => {
  let origGetContext: typeof HTMLCanvasElement.prototype.getContext
  let origRAF: typeof window.requestAnimationFrame
  let origImage: typeof globalThis.Image
  let getImageDataCalls: number
  let filterWrites: string[]
  let rafQueue: Array<FrameRequestCallback>

  beforeEach(() => {
    vi.resetModules()
    getImageDataCalls = 0
    filterWrites = []
    rafQueue = []
    origGetContext = HTMLCanvasElement.prototype.getContext
    origRAF = window.requestAnimationFrame
    origImage = globalThis.Image
  })

  afterEach(() => {
    HTMLCanvasElement.prototype.getContext = origGetContext
    window.requestAnimationFrame = origRAF
    globalThis.Image = origImage
    document.documentElement.className = ''
    document.documentElement.removeAttribute('data-theme')
    document.documentElement.removeAttribute('style')
    vi.restoreAllMocks()
  })

  it('engine.ts ignores pure transient vera-theme-switching removal so applyThemeToDom triggers 1 invalidateAll instead of 2', async () => {
    window.requestAnimationFrame = ((cb: FrameRequestCallback) => {
      rafQueue.push(cb)
      return rafQueue.length
    }) as typeof window.requestAnimationFrame

    HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, type: string) {
      if (type === 'webgl2') {
        return {
          VERTEX_SHADER: 0x8b31, FRAGMENT_SHADER: 0x8b30, LINK_STATUS: 0x8b82, COMPILE_STATUS: 0x8b81,
          ARRAY_BUFFER: 0x8892, STATIC_DRAW: 0x88e4, FLOAT: 0x1406, TEXTURE_2D: 0x0de1,
          RGBA: 0x1908, RGBA8: 0x8058, UNSIGNED_BYTE: 0x1401, TEXTURE_WRAP_S: 0x2802, TEXTURE_WRAP_T: 0x2803,
          CLAMP_TO_EDGE: 0x812f, TEXTURE_MAG_FILTER: 0x2800, TEXTURE_MIN_FILTER: 0x2801,
          LINEAR: 0x2601, LINEAR_MIPMAP_LINEAR: 0x2703, TEXTURE0: 0x84c0, TEXTURE1: 0x84c1,
          TEXTURE2: 0x84c2, TEXTURE3: 0x84c3, UNPACK_FLIP_Y_WEBGL: 0x9240, UNPACK_PREMULTIPLY_ALPHA_WEBGL: 0x9241,
          BLEND: 0x0be2, SCISSOR_TEST: 0x0c11, TRIANGLES: 0x0004, FRAMEBUFFER: 0x8d40,
          COLOR_ATTACHMENT0: 0x8ce0, FRAMEBUFFER_COMPLETE: 0x8cd5,
          createShader: () => ({}), shaderSource: () => {}, compileShader: () => {},
          createProgram: () => ({}), attachShader: () => {}, bindAttribLocation: () => {},
          linkProgram: () => {}, getProgramParameter: () => true, getShaderParameter: () => true,
          getShaderInfoLog: () => '', useProgram: () => {}, createBuffer: () => ({}),
          bindBuffer: () => {}, bufferData: () => {}, getAttribLocation: () => 0,
          enableVertexAttribArray: () => {}, vertexAttribPointer: () => {},
          getUniformLocation: () => ({}), uniform1i: () => {}, uniform1f: () => {},
          uniform2f: () => {}, uniform3f: () => {}, uniform4f: () => {},
          createTexture: () => ({}), bindTexture: () => {}, deleteTexture: () => {},
          texParameteri: () => {}, texImage2D: () => {}, texStorage2D: () => {},
          texSubImage2D: () => {}, generateMipmap: () => {}, activeTexture: () => {},
          pixelStorei: () => {}, viewport: () => {}, enable: () => {}, disable: () => {},
          scissor: () => {}, drawArrays: () => {}, createFramebuffer: () => ({}),
          bindFramebuffer: () => {}, framebufferTexture2D: () => {},
          checkFramebufferStatus: () => 0x8cd5, isContextLost: () => false,
        } as unknown as WebGL2RenderingContext
      }
      if (type === '2d') {
        return {
          canvas: this,
          fillStyle: '#000',
          clearRect: () => {},
          fillRect: () => {},
          drawImage: () => {},
          setTransform: () => {},
          getTransform: () => ({ a: 1, b: 0, c: 0, d: 1, e: 0, f: 0 }),
          getImageData: () => ({ data: new Uint8ClampedArray([255, 255, 255, 255]) }),
        } as unknown as CanvasRenderingContext2D
      }
      return null
    } as typeof HTMLCanvasElement.prototype.getContext

    document.documentElement.dataset.theme = 'light'
    const { getGlassEngine } = await import('../components/liquid-glass/engine')
    const engine = getGlassEngine()!
    const canvas = document.createElement('canvas')
    const view = {
      canvas,
      ctx: canvas.getContext('2d')!,
      dirty: false,
      visible: true,
      step: () => false,
      lens: () => null,
      lost: () => {},
    }
    engine.add(view)
    rafQueue.length = 0

    // Real theme switch via applyThemeToDom: adds vera-theme-switching + sets data-theme="dark" + class="dark"
    applyThemeToDom('dark')
    await act(async () => {
      await Promise.resolve()
    })
    expect(view.dirty).toBe(true)
    expect(document.documentElement.classList.contains('vera-theme-switching')).toBe(true)

    // Clear dirty and run next-frame rAF which ONLY removes vera-theme-switching
    view.dirty = false
    const pending = rafQueue.splice(0, rafQueue.length)
    for (const cb of pending) cb(16)
    await act(async () => {
      await Promise.resolve()
    })
    expect(document.documentElement.classList.contains('vera-theme-switching')).toBe(false)
    // Pure removal of vera-theme-switching MUST NOT re-dirty views!
    expect(view.dirty).toBe(false)

    engine.remove(view)
  })

  it('dom-snapshot.ts: caches pure-vector SVG taint verdict (<=1 getImageData across 16 SVGs x 2 themes), strips vera-theme-switching from cacheKey, and skips software blurBackdrop when scale <= 0.55', async () => {
    let activeScale = 1
    HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, type: string) {
      if (type !== '2d') return null
      let filterVal = 'none'
      return {
        canvas: this,
        globalAlpha: 1,
        imageSmoothingEnabled: true,
        fillStyle: '#000',
        strokeStyle: '#000',
        lineWidth: 1,
        get filter() {
          return filterVal
        },
        set filter(v: string) {
          filterVal = v
          if (v && v !== 'none') filterWrites.push(v)
        },
        save: () => {},
        restore: () => {},
        beginPath: () => {},
        roundRect: () => {},
        clip: () => {},
        fill: () => {},
        stroke: () => {},
        setLineDash: () => {},
        clearRect: () => {},
        drawImage: () => {},
        setTransform: () => {},
        getTransform: () => ({ a: activeScale, b: 0, c: 0, d: activeScale, e: 0, f: 0 }),
        getImageData: () => {
          getImageDataCalls += 1
          return { data: new Uint8ClampedArray([0, 0, 0, 255]) }
        },
      } as unknown as CanvasRenderingContext2D
    } as typeof HTMLCanvasElement.prototype.getContext

    // Mock synchronously loaded Image so drawSvg exercises taint check + drawImage
    globalThis.Image = class MockImage {
      complete = true
      naturalWidth = 16
      naturalHeight = 16
      src = ''
      addEventListener() {}
    } as unknown as typeof Image

    const root = document.createElement('div')
    root.getBoundingClientRect = () => makeRect(0, 0, 400, 120)

    const frostedBar = document.createElement('div')
    frostedBar.style.backgroundColor = 'rgba(255, 255, 255, 0.7)'
    frostedBar.getBoundingClientRect = () => makeRect(0, 0, 400, 56)
    root.appendChild(frostedBar)

    const origGetComputedStyle = window.getComputedStyle.bind(window)
    vi.spyOn(window, 'getComputedStyle').mockImplementation((el: Element, pseudo?: string | null) => {
      const st = origGetComputedStyle(el, pseudo)
      if (el !== frostedBar) return st
      return new Proxy(st, {
        get(target, prop, receiver) {
          if (prop === 'backdropFilter') return 'blur(24px)'
          const val = Reflect.get(target, prop, receiver)
          return typeof val === 'function' ? val.bind(target) : val
        },
      })
    })

    for (let i = 0; i < 16; i++) {
      const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg')
      const path = document.createElementNS('http://www.w3.org/2000/svg', 'path')
      path.setAttribute('d', `M0 0 L${i + 1} ${i + 1}`)
      svg.appendChild(path)
      svg.style.color = 'rgb(20, 20, 20)'
      svg.getBoundingClientRect = () => makeRect(10 + i * 20, 10, 16, 16)
      root.appendChild(svg)
    }
    document.body.appendChild(root)

    const targetCanvas = document.createElement('canvas')
    targetCanvas.width = 400
    targetCanvas.height = 120
    const ctx = targetCanvas.getContext('2d')!

    // 1. Downsampled frosted canvas (scale = 0.5, as with backSkip=2 / AROUND_SCALE=0.5):
    //    0 Canvas2D software blur filter writes, and ONLY 1 getImageData across all 16 SVGs!
    const { drawDom } = await import('../components/liquid-glass/dom-snapshot')
    activeScale = 0.5
    document.documentElement.className = 'dark vera-theme-switching'
    drawDom(ctx, root, { origin: { left: 0, top: 0 }, region: { left: 0, top: 0, right: 400, bottom: 120 } })
    expect(getImageDataCalls).toBe(1)
    expect(filterWrites.length).toBe(0)

    // 2. Removing vera-theme-switching and switching back to light/dark still executes 0 additional getImageData!
    document.documentElement.className = 'dark'
    drawDom(ctx, root, { origin: { left: 0, top: 0 }, region: { left: 0, top: 0, right: 400, bottom: 120 } })
    document.documentElement.className = ''
    root.querySelectorAll('svg').forEach((s) => {
      ;(s as SVGSVGElement).style.color = 'rgb(240, 240, 240)'
    })
    drawDom(ctx, root, { origin: { left: 0, top: 0 }, region: { left: 0, top: 0, right: 400, bottom: 120 } })
    expect(getImageDataCalls).toBe(1)

    // 3. Full-resolution clear glass (scale = 1.0) still applies blurBackdrop cleanly!
    activeScale = 1
    drawDom(ctx, root, { origin: { left: 0, top: 0 }, region: { left: 0, top: 0, right: 400, bottom: 120 } })
    expect(filterWrites.length).toBe(1)
    expect(filterWrites[0]).toBe('blur(24px)')

    root.remove()
  })

  it('dom-snapshot.ts: default cacheKey includes data-theme and normalizes vera-theme-switching without stale SVG hits', async () => {
    const drawnSvgSrcs: string[] = []
    let createdImages = 0
    HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, type: string) {
      if (type !== '2d') return null
      return {
        canvas: this,
        globalAlpha: 1,
        imageSmoothingEnabled: true,
        fillStyle: '#000',
        strokeStyle: '#000',
        lineWidth: 1,
        filter: 'none',
        save: () => {},
        restore: () => {},
        beginPath: () => {},
        roundRect: () => {},
        clip: () => {},
        fill: () => {},
        stroke: () => {},
        setLineDash: () => {},
        clearRect: () => {},
        drawImage: (img: unknown) => {
          const src = (img as { src?: string } | null)?.src
          if (src && src.startsWith('data:image/svg+xml')) drawnSvgSrcs.push(src)
        },
        setTransform: () => {},
        getTransform: () => ({ a: 1, b: 0, c: 0, d: 1, e: 0, f: 0 }),
        getImageData: () => ({ data: new Uint8ClampedArray([0, 0, 0, 255]) }),
      } as unknown as CanvasRenderingContext2D
    } as typeof HTMLCanvasElement.prototype.getContext

    globalThis.Image = class MockImage {
      complete = true
      naturalWidth = 16
      naturalHeight = 16
      src = ''
      constructor() {
        createdImages += 1
      }
      addEventListener() {}
    } as unknown as typeof Image

    const root = document.createElement('div')
    root.getBoundingClientRect = () => makeRect(0, 0, 100, 40)
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg')
    const path = document.createElementNS('http://www.w3.org/2000/svg', 'path')
    path.setAttribute('d', 'M0 0 L12 12')
    svg.appendChild(path)
    svg.style.color = 'rgb(20, 20, 20)'
    svg.getBoundingClientRect = () => makeRect(8, 8, 16, 16)
    root.appendChild(svg)
    document.body.appendChild(root)

    // Path stroke depends purely on data-theme while html.className and svg.style.color stay identical!
    const origGetComputedStyle = window.getComputedStyle.bind(window)
    vi.spyOn(window, 'getComputedStyle').mockImplementation((el: Element, pseudo?: string | null) => {
      const st = origGetComputedStyle(el, pseudo)
      if (el !== path) return st
      const isDark = document.documentElement.getAttribute('data-theme') === 'dark'
      return new Proxy(st, {
        get(target, prop, receiver) {
          if (prop === 'stroke') return document.documentElement.style.getPropertyValue('--icon-stroke') ||
            (isDark ? 'rgb(238, 238, 238)' : 'rgb(17, 17, 17)')
          const val = Reflect.get(target, prop, receiver)
          return typeof val === 'function' ? val.bind(target) : val
        },
      })
    })

    const targetCanvas = document.createElement('canvas')
    targetCanvas.width = 100
    targetCanvas.height = 40
    const ctx = targetCanvas.getContext('2d')!
    const { drawDom } = await import('../components/liquid-glass/dom-snapshot')

    // 1. data-theme="light" with empty html.className
    document.documentElement.className = ''
    document.documentElement.setAttribute('data-theme', 'light')
    drawDom(ctx, root, { origin: { left: 0, top: 0 }, region: { left: 0, top: 0, right: 100, bottom: 40 } })
    expect(decodeURIComponent(drawnSvgSrcs.at(-1) ?? '')).toContain('rgb(17, 17, 17)')
    expect(createdImages).toBe(1)

    // 2. Toggle ONLY data-theme="dark" (html.className stays "" and svg.style.color stays identical):
    //    MUST NOT hit stale light SVG!
    document.documentElement.setAttribute('data-theme', 'dark')
    drawDom(ctx, root, { origin: { left: 0, top: 0 }, region: { left: 0, top: 0, right: 100, bottom: 40 } })
    expect(decodeURIComponent(drawnSvgSrcs.at(-1) ?? '')).toContain('rgb(238, 238, 238)')
    expect(createdImages).toBe(2)

    // 3. Transient vera-theme-switching class on html.className normalizes identically to class without it
    document.documentElement.className = 'dark vera-theme-switching'
    drawDom(ctx, root, { origin: { left: 0, top: 0 }, region: { left: 0, top: 0, right: 100, bottom: 40 } })
    const imagesAfterSwitching = createdImages
    document.documentElement.className = 'dark'
    drawDom(ctx, root, { origin: { left: 0, top: 0 }, region: { left: 0, top: 0, right: 100, bottom: 40 } })
    expect(createdImages).toBe(imagesAfterSwitching)

    // An inline theme variable can change the stroke without changing the SVG's own color or data-theme.
    document.documentElement.style.setProperty('--icon-stroke', 'rgb(42, 57, 89)')
    drawDom(ctx, root, { origin: { left: 0, top: 0 }, region: { left: 0, top: 0, right: 100, bottom: 40 } })
    expect(decodeURIComponent(drawnSvgSrcs.at(-1) ?? '')).toContain('rgb(42, 57, 89)')
    document.documentElement.style.removeProperty('--icon-stroke')
    root.remove()
  })

  it('GlassToaster optics={{ frostMix: 1 }} engages backSkipOf=2 (16x smaller refraction canvas at 2x DPR vs default frostMix=0.89)', async () => {
    const uploadedSizes: Array<[number, number]> = []
    window.requestAnimationFrame = ((cb: FrameRequestCallback) => {
      rafQueue.push(cb)
      return rafQueue.length
    }) as typeof window.requestAnimationFrame
    Object.defineProperty(window, 'devicePixelRatio', { value: 2, configurable: true })

    HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, type: string) {
      if (type === 'webgl2') {
        return {
          VERTEX_SHADER: 0x8b31, FRAGMENT_SHADER: 0x8b30, LINK_STATUS: 0x8b82, COMPILE_STATUS: 0x8b81,
          ARRAY_BUFFER: 0x8892, STATIC_DRAW: 0x88e4, FLOAT: 0x1406, TEXTURE_2D: 0x0de1,
          RGBA: 0x1908, RGBA8: 0x8058, UNSIGNED_BYTE: 0x1401, TEXTURE_WRAP_S: 0x2802, TEXTURE_WRAP_T: 0x2803,
          CLAMP_TO_EDGE: 0x812f, TEXTURE_MAG_FILTER: 0x2800, TEXTURE_MIN_FILTER: 0x2801,
          LINEAR: 0x2601, LINEAR_MIPMAP_LINEAR: 0x2703, TEXTURE0: 0x84c0, TEXTURE1: 0x84c1,
          TEXTURE2: 0x84c2, TEXTURE3: 0x84c3, UNPACK_FLIP_Y_WEBGL: 0x9240, UNPACK_PREMULTIPLY_ALPHA_WEBGL: 0x9241,
          BLEND: 0x0be2, SCISSOR_TEST: 0x0c11, TRIANGLES: 0x0004, FRAMEBUFFER: 0x8d40,
          COLOR_ATTACHMENT0: 0x8ce0, FRAMEBUFFER_COMPLETE: 0x8cd5,
          createShader: () => ({}), shaderSource: () => {}, compileShader: () => {},
          createProgram: () => ({}), attachShader: () => {}, bindAttribLocation: () => {},
          linkProgram: () => {}, getProgramParameter: () => true, getShaderParameter: () => true,
          getShaderInfoLog: () => '', useProgram: () => {}, createBuffer: () => ({}),
          bindBuffer: () => {}, bufferData: () => {}, getAttribLocation: () => 0,
          enableVertexAttribArray: () => {}, vertexAttribPointer: () => {},
          getUniformLocation: () => ({}), uniform1i: () => {}, uniform1f: () => {},
          uniform2f: () => {}, uniform3f: () => {}, uniform4f: () => {},
          createTexture: () => ({}), bindTexture: () => {}, deleteTexture: () => {},
          texParameteri: () => {}, texImage2D: () => {}, texStorage2D: () => {},
          texSubImage2D: (...args: unknown[]) => {
            const src = args[args.length - 1] as { width?: number; height?: number } | undefined
            if (src?.width && src?.height) uploadedSizes.push([src.width, src.height])
          },
          generateMipmap: () => {}, activeTexture: () => {}, pixelStorei: () => {},
          viewport: () => {}, enable: () => {}, disable: () => {}, scissor: () => {},
          drawArrays: () => {}, createFramebuffer: () => ({}), bindFramebuffer: () => {},
          framebufferTexture2D: () => {}, checkFramebufferStatus: () => 0x8cd5, isContextLost: () => false,
        } as unknown as WebGL2RenderingContext
      }
      if (type === '2d') {
        return {
          canvas: this,
          globalAlpha: 1,
          fillStyle: '#000',
          clearRect: () => {},
          fillRect: () => {},
          drawImage: () => {},
          translate: () => {},
          save: () => {},
          restore: () => {},
          setTransform: () => {},
          getTransform: () => ({ a: 1, b: 0, c: 0, d: 1, e: 0, f: 0 }),
          getImageData: () => ({ data: new Uint8ClampedArray([255, 255, 255, 255]) }),
        } as unknown as CanvasRenderingContext2D
      }
      return null
    } as typeof HTMLCanvasElement.prototype.getContext

    const { getGlassEngine } = await import('../components/liquid-glass/engine')
    const engine = getGlassEngine()!

    const runWithBlurMix = (blurMix: number) => {
      uploadedSizes.length = 0
      const canvas = document.createElement('canvas')
      const view = {
        canvas,
        ctx: canvas.getContext('2d')!,
        dirty: true,
        visible: true,
        step: () => false,
        lens: () => ({
          left: 0, top: 0, width: 360, height: 80, unit: 0.67, cx: 180, cy: 40, hx: 170, hy: 34,
          radius: 22, bodyX: 0, bevel: 30, shadow: 0, shadowSoftness: 34, shadowOffset: 22, strength: 1,
          color: [1, 1, 1] as [number, number, number], surface: [1, 1, 1] as [number, number, number],
          edgeClear: 0.2, cursorLight: false, pointerLight: false, screenX: 1200, screenY: 820,
          tune: { frostEdge: 1.15 },
          refraction: {
            paint: () => true,
            refract: 40, magnify: 0, dispersion: 0, blurCenter: 0.35, blurEdge: 2.2,
            frost: 0.6, blur: 10.25, blurMix,
          },
        }),
        lost: () => {},
      }
      engine.add(view)
      const batch = rafQueue.splice(0, rafQueue.length)
      for (const cb of batch) cb(16)
      engine.remove(view)
      return uploadedSizes[0]
    }

    const legacySize = runWithBlurMix(0.89)
    const fastSize = runWithBlurMix(1)
    expect(legacySize).toEqual([720, 160])
    expect(fastSize).toEqual([180, 40])
    expect((legacySize[0] * legacySize[1]) / (fastSize[0] * fastSize[1])).toBe(16)
  })
})
