import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { App } from '../App'
import { ClaimAuditPane } from '../components/meeting/ClaimAuditPane'
import { DossierPane } from '../components/meeting/DossierPane'
import { QuestionsPane } from '../components/meeting/QuestionsPane'
import { TranscriptPane } from '../components/meeting/TranscriptPane'
import { describeUpdateStatus } from '../components/settings/GeneralSettingsTab'
import { FeishuSettingsTab } from '../components/settings/FeishuSettingsTab'
import { ImportAudioDialog } from '../components/dialogs/MeetingDialogs'
import { QuestionDialog } from '../components/dialogs/ContentDialogs'
import type { EvidenceContext } from '../components/meeting/questionPresentation'
import type { ClaimAuditDocument, MeetingRecord, QuestionRecord } from '../lib/types'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  window.sessionStorage.clear()
  window.history.replaceState(null, '', '#meetings')
})

function makeMeeting(overrides: Partial<MeetingRecord> = {}): MeetingRecord {
  return {
    id: 'm-reg',
    title: '合成回归测试会议',
    state: 'active',
    created_at: 1797750000,
    seq: 12,
    input_kind: 'audio_file',
    audio_import: {
      state: 'completed',
      file_name: 'synthetic.wav',
      duration_ms: 88000,
      processed_ms: 88000,
    },
    ...overrides,
  }
}

describe('E2E visual & ordering regression fixes', () => {
  it('orders single-page transcript segments by transcript_order even after ASR refinement advances event_seq', async () => {
    window.sessionStorage.setItem('wb_access', 'synthetic')
    window.history.replaceState(null, '', '#meeting/m-reg?view=transcript')

    const meeting = makeMeeting()
    vi.stubGlobal(
      'fetch',
      vi.fn((input: string | URL) => {
        const url = String(input)
        if (url.endsWith('/home')) {
          return Promise.resolve(
            Response.json({
              member: { role: 'owner' },
              meetings: [meeting],
              materials: [],
            }),
          )
        }
        if (url.includes('/meetings/m-reg/snapshot')) {
          return Promise.resolve(
            Response.json({
              meeting,
              segments: [
                { id: 'f2', segment_id: 'f2', revision: 1, event_seq: 5, source: 'file', text: '第二段正文中段内容' },
                { id: 'f4', segment_id: 'f4', revision: 1, event_seq: 7, source: 'file', text: '第四段结束语再见' },
                { id: 'f1', segment_id: 'f1', revision: 2, event_seq: 12, transcript_order: 4, source: 'file', text: '第一段开场白欢迎收听' },
                { id: 'f3', segment_id: 'f3', revision: 2, event_seq: 13, transcript_order: 6, source: 'file', text: '第三段话题展开讨论' },
              ],
              documents: [],
              questions: [],
              activity: [],
            }),
          )
        }
        return Promise.resolve(Response.json({}))
      }),
    )

    render(<App />)
    await screen.findByText('第一段开场白欢迎收听')
    const list = screen.getByLabelText('会议发言与查证便签')
    const text = list.textContent ?? ''
    expect(text.indexOf('第一段开场白欢迎收听')).toBeLessThan(text.indexOf('第二段正文中段内容'))
    expect(text.indexOf('第二段正文中段内容')).toBeLessThan(text.indexOf('第三段话题展开讨论'))
    expect(text.indexOf('第三段话题展开讨论')).toBeLessThan(text.indexOf('第四段结束语再见'))
  })

  it.each([
    ['completed', '音频转写已完成'],
    ['paused', '音频导入已暂停'],
    ['failed', '音频转写失败'],
    ['interrupted', '音频转写已中断'],
    ['cancelled', '音频转写已停止'],
    ['queued', '等待音频转写'],
  ] as const)('shows accurate audio import header for state=%s', (importState, expectedLabel) => {
    render(
      <TranscriptPane
        meeting={makeMeeting({ state: 'active', audio_import: { state: importState, file_name: 'a.wav' } })}
        effectiveTheme="light"
        segments={[
          { id: 'f1', segment_id: 'f1', revision: 1, event_seq: 4, source: 'file', text: '已转写内容' },
        ]}
        questions={[]}
        hasMoreOlder={false}
        showingOlderPage={false}
        loadingOlder={false}
        followLatest={true}
        focusedSegmentId={null}
        selectedQuestionId={null}
        isListening={false}
        isImporting={false}
        onFollowLatestChange={() => {}}
        onLoadOlder={() => {}}
        onReturnToLatest={() => {}}
        onInspectSegment={() => {}}
        onSelectQuestion={() => {}}
        onAddUtterance={async () => {}}
        onOpenQuestionFromComposer={() => {}}
      />,
    )
    expect(screen.getByText(expectedLabel)).toBeTruthy()
  })

  it('deduplicates identical and 140-char-truncated short_answer/answer/caveat/key_points/uncertainty in DossierPane', () => {
    const identicalAnswer = '会上提到两个口径数值存在三倍差异，需在上线前核实清楚。'
    const longBoundary =
      '缺少双方压测并发参数、原始测试日志、生产流量配比、缓存预热条件以及测试组上周五报告中的环境规格清单，因此仅凭本场会议录音原话尚无法判定平均响应时间从一百八十毫秒到六百二十毫秒三倍多口径差异的真实来源，需要双方在上线割接之前补充完整原始压测材料、集群配置基线及同条件复测确认记录后再统一对外口径。'
    expect(longBoundary.length).toBeGreaterThan(145)
    const truncatedPoint = longBoundary.slice(0, 140)
    const question: QuestionRecord = {
      id: 'q-dedup',
      meeting_id: 'm-reg',
      title: '核对延迟口径差异',
      state: 'completed',
      version: 1,
      generation: 1,
      created_at: 1797750000,
      updated_at: 1797750010,
      source_refs: [{ segment_id: 'f1', revision: 1 }],
      result: {
        answer: identicalAnswer,
        evidence_status: 'meeting_context',
        meeting_evidence: [{ segment_id: 'f1', revision: 1, quote: '测试原话' }],
        brief: {
          short_answer: identicalAnswer,
          caveat: longBoundary,
          key_points: [
            { text: truncatedPoint, kind: 'explanation', claim_indices: [] },
            { text: truncatedPoint, kind: 'explanation', claim_indices: [] },
          ],
        },
        claims: [],
        sources: [],
        uncertainty: [longBoundary],
      },
    }

    const evidenceContext: EvidenceContext = {
      api: vi.fn() as unknown as EvidenceContext['api'],
      meetingId: 'm-reg',
      page: { has_more: false, next_before: null, revision_epoch: 0 },
      segments: [
        {
          id: 'f1',
          segment_id: 'f1',
          meeting_id: 'm-reg',
          type: 'transcript.final',
          revision: 1,
          event_seq: 1,
          source: 'file',
          text: '测试原话',
        },
      ],
      authGeneration: 1,
      current: () => true,
      available: true,
      revealTranscript: () => {},
    }

    render(
      <DossierPane
        meetingTitle="合成回归测试会议"
        question={question}
        document={null}
        detailTab="answer"
        showBackButton={false}
        effectiveTheme="light"
        serverOffsetMs={0}
        nowMs={1797750020000}
        onBack={() => {}}
        onDetailTabChange={() => {}}
        onQuestionAction={async () => {}}
        onEditQuestion={() => {}}
        onSetPublicQuery={() => {}}
        onMemoryEntryAction={async () => {}}
        evidenceContext={evidenceContext}
      />,
    )

    expect(screen.getAllByText(identicalAnswer)).toHaveLength(1)
    expect(screen.getAllByText(longBoundary)).toHaveLength(1)
    expect(screen.queryByText(truncatedPoint)).toBeNull()
  })

  it('scrolls rerun confirmation alertdialog into view, keeps dismissed buttons opaque, and restores prototype cleanly', async () => {
    const originalDescriptor = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'scrollIntoView')
    const scrollIntoViewMock = vi.fn()
    Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', {
      configurable: true,
      writable: true,
      value: scrollIntoViewMock,
    })

    try {
      const doc: ClaimAuditDocument = {
        meeting_id: 'm-reg',
        generation: 1,
        state: 'completed',
        basis_stale: false,
        unresolved_p0_count: 0,
        p0_count: 1,
        p1_count: 0,
        items: [
          {
            id: 'item-1',
            tier: 'P0',
            route: 'internal',
            disposition: 'dismissed',
            origins: ['numeric_conflict'],
            title: '待核实口径条目',
            impact: '可能影响决策',
            needed_evidence: '原始记录',
            source_refs: [
              {
                segment_id: 'f1',
                revision: 1,
                audio_start_ms: 0,
                quote: '合成测试关联原话',
              },
            ],
          },
        ],
      }

      render(
        <ClaimAuditPane
          meeting={makeMeeting({ state: 'ended' })}
          doc={doc}
          loading={false}
          error={null}
          hasTranscript={true}
          onRunAudit={async () => {}}
          onItemAction={async () => {}}
          onPromoteItem={() => {}}
          onInspectSource={() => {}}
          onSelectQuestion={() => {}}
          onRetryLoad={() => {}}
        />,
      )

      const card = screen.getByTestId('claim-audit-card-item-1')
      expect(card.className).not.toContain('opacity-65')

      fireEvent.click(screen.getByRole('button', { name: '重新审校' }))
      await waitFor(() => expect(screen.getByRole('alertdialog', { name: '确认替换已有风险审校' })).toBeTruthy())
      expect(scrollIntoViewMock).toHaveBeenCalledTimes(1)
    } finally {
      if (originalDescriptor) {
        Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', originalDescriptor)
      } else {
        delete (HTMLElement.prototype as unknown as Record<string, unknown>).scrollIntoView
      }
    }
  })

  it('keeps question card title full-width without text-balance and avoids break-all on consent URLs', () => {
    const q: QuestionRecord = {
      id: 'q-width',
      meeting_id: 'm-reg',
      title: '这是一个较长的合成问题标题用于检验卡片宽度与自然换行行为',
      state: 'completed',
      version: 1,
      generation: 1,
      created_at: 1797750000,
      updated_at: 1797750010,
      source_refs: [],
    }
    render(
      <QuestionsPane
        questions={[q]}
        meetingId="m-reg"
        selectedQuestionId={null}
        filter="all"
        isEnded={true}
        effectiveTheme="light"
        onFilterChange={() => {}}
        onSelectQuestion={() => {}}
        onAddQuestion={() => {}}
      />,
    )
    const titleEl = screen.getByText(q.title)
    expect(titleEl.className).not.toContain('text-balance')

    cleanup()

    render(
      <ImportAudioDialog
        open={true}
        effectiveTheme="light"
        onOpenChange={() => {}}
        settings={null}
        recipient={{ name: 'Synthetic Model', base_url: 'https://model.invalid/v1', recipient_id: 'm1' }}
        searchRecipient={{ name: 'Synthetic Search', base_url: 'https://search.invalid/v1/tools/search', recipient_id: 's1' }}
        nativeAvailable={true}
        nativeState={null}
        onImport={async () => {}}
      />,
    )
    const dest = screen.getByText(/公开检索词接收方：Synthetic Search/)
    expect(dest.className).not.toContain('break-all')
    expect(dest.className).toContain('break-words')
  })

  it('stacks Feishu delivery label, cleans up latest-build punctuation, and pads promote quotes', async () => {
    expect(describeUpdateStatus({ currentBuild: 79 })).toBe('当前已是最新版本（build 79）')

    const api = vi.fn().mockImplementation((path: string) => {
      if (path.includes('status')) {
        return Promise.resolve({ authorized: true, cli_available: true, user_name: '测试成员' })
      }
      if (path.includes('pending')) {
        return Promise.resolve({ items: [], total: 0, limit: 20, offset: 0 })
      }
      return Promise.resolve({
        settings: { enabled: true, delivery: 'folder', folder_token: 'fld_1', folder_name: '测试目录' },
        jobs: [],
      })
    })
    render(<FeishuSettingsTab api={api} />)
    const deliveryLabel = await screen.findByText('接收方式')
    expect(deliveryLabel.tagName).toBe('LABEL')
    expect(deliveryLabel.className).toContain('block')
    await waitFor(() => expect(api).toHaveBeenCalled())

    cleanup()

    render(
      <QuestionDialog
        open={true}
        prefill=""
        editingQuestion={null}
        onOpenChange={() => {}}
        onSubmit={async () => {}}
        auditPromoteContext={{
          itemId: 'item-1',
          generation: 1,
          initialTitle: '测试查证问题',
          route: 'internal',
          sourceRefs: [{ segment_id: 'f1', revision: 1, quote: '合成关联原话摘录内容' }],
        }}
      />,
    )
    const quoteEl = screen.getByText('合成关联原话摘录内容')
    expect(quoteEl.className).toContain('leading-[20px]')
    expect(quoteEl.parentElement?.className).toContain('pb-1.5')
  })
})
