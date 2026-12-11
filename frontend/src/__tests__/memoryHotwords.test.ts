import { describe, expect, it } from 'vitest'
import {
  collectCuratedMemoryHotwordSuggestions,
  extractDraftHotwordCandidates,
  extractProperNounsFromPhrase,
  isEligibleMemoryHotword,
} from '../lib/memoryHotwords'
import type { BusinessMemoryEntry } from '../lib/types'

describe('memoryHotwords extraction & filtering', () => {
  it('accepts true proper nouns and acronyms while rejecting generic topics, clauses, and aspect headers', () => {
    for (const good of [
      'MinerU',
      'IAF',
      'AIP',
      'MOMA',
      'LoRA',
      'StarMesh',
      'PgVectorIndex',
      'Agent One',
      'AI Hub',
      '梧桐大脑',
      '星桥卫士',
      '混合向量索引',
    ]) {
      expect(isEligibleMemoryHotword(good), `expected "${good}" to be eligible`).toBe(true)
    }

    for (const bad of [
      '结构层下来',
      '评测框架',
      '后训练',
      '节点数',
      '大模型',
      '智能体',
      '工作流',
      '核心要素与构建方式',
      '文档解析项目的能力与部署形态',
      '业务架构定义',
      '北区交付',
      '公有云开服',
      '组织数据权限',
      'think',
      'time to first token',
      'Inject<|im_end|>Bad',
    ]) {
      expect(isEligibleMemoryHotword(bad), `expected "${bad}" to be rejected`).toBe(false)
    }
  })

  it('extracts embedded ASCII acronyms from compound rule subjects without emitting the clause itself', () => {
    expect(extractProperNounsFromPhrase('IAF与AIP人员调整')).toEqual(['IAF', 'AIP'])
    expect(extractProperNounsFromPhrase('结构层下来')).toEqual([])
    expect(extractProperNounsFromPhrase('MinerU')).toEqual(['MinerU'])
  })

  it('prioritizes newly edited proper nouns in inline drafts and partitions already-saved hotwords', () => {
    const original = {
      subject: '木马',
      key: '定位与接入方式',
      aliases: ['木马'],
      text: '木马是生态模型平台，支持 LRA 微调接入。',
    }
    const edited = {
      kind: 'term',
      subject: 'MOMA',
      key: '定位与接入方式',
      aliases: ['MOMA平台'],
      text: 'MOMA 是生态模型平台，支持 LoRA 微调接入。',
    }
    const res = extractDraftHotwordCandidates(edited, ['AgentRuntime', 'MOMA平台'], original)
    expect(res.toAdd[0]).toBe('MOMA')
    expect(res.toAdd).toContain('LoRA')
    expect(res.toAdd).not.toContain('定位与接入方式')
    expect(res.alreadySaved).toEqual(['MOMA平台'])
  })

  it('collects home suggestions strictly from corrected/manual entries and never from unedited learned entries', () => {
    const entries: BusinessMemoryEntry[] = [
      {
        id: 'e-learned-typo',
        kind: 'term',
        origin: 'learned',
        status: 'ready',
        subject: '木马',
        key: '定位与接入方式',
        text: '未经精调的错听词',
        aliases: ['LRA'],
      },
      {
        id: 'e-corrected-1',
        kind: 'term',
        origin: 'corrected',
        status: 'ready',
        subject: 'MinerU',
        key: '文档解析项目的能力与部署形态',
        text: '已精调文档解析模型',
        aliases: ['MinerU'],
        updated_at: 200,
      },
      {
        id: 'e-corrected-2',
        kind: 'rule',
        origin: 'corrected',
        status: 'ready',
        subject: 'IAF与AIP人员调整',
        key: '人员划转',
        text: '人员调整口径',
        updated_at: 190,
      },
      {
        id: 'e-corrected-generic',
        kind: 'rule',
        origin: 'corrected',
        status: 'ready',
        subject: '结构层下来',
        key: '先立关键用户主线',
        text: '泛化业务原则',
        aliases: ['关键数据'],
        updated_at: 210,
      },
    ]

    const suggestions = collectCuratedMemoryHotwordSuggestions(entries, ['AIP'])
    expect(suggestions.map((s) => s.term)).toEqual(['MinerU', 'IAF'])
  })
})
