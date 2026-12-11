import type { BusinessMemoryEntry } from './types'

export const MAX_MEMORY_HOTWORD_LEN = 24
const HOTWORD_ALLOWED_RE =
  /^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._+\-/#&· ]{0,30}[A-Za-z0-9\u4e00-\u9fff+#]$/
const HOTWORD_FORBIDDEN_SUBSTRINGS = ['<|', '|>', '<asr_text>', '</asr_text>', '```']

const GENERIC_ASCII_STOPWORDS = new Set([
  'ai',
  'api',
  'app',
  'asr',
  'cli',
  'code',
  'cpu',
  'data',
  'db',
  'demo',
  'doc',
  'docs',
  'file',
  'gpu',
  'http',
  'https',
  'id',
  'ip',
  'json',
  'key',
  'llm',
  'log',
  'mac',
  'md',
  'model',
  'models',
  'ok',
  'os',
  'pc',
  'pdf',
  'pd',
  'pm',
  'pr',
  'qa',
  'rag',
  'sdk',
  'sql',
  'ssh',
  'system',
  'test',
  'text',
  'think',
  'time to first token',
  'token',
  'tokens',
  'ui',
  'url',
  'user',
  'ux',
  'vpn',
  'web',
])

const GENERIC_CJK_STOPWORDS = new Set([
  '大模型',
  '小模型',
  '基座模型',
  '通用模型',
  '通用大模型',
  '行业模型',
  '专用模型',
  '行业专用模型',
  '行为大模型',
  '决策模型',
  '本体模型',
  '本体',
  '知识体',
  '业务知识体',
  '知识库',
  '知识图谱',
  '知识发现',
  '智能体',
  '超级智能体',
  '软件智能体',
  '智能机器',
  '具身智能',
  '工作流',
  '业务流程',
  '评测框架',
  '评测体系',
  '智能体评测',
  '模型评测',
  '评测三场景',
  '后训练',
  '预训练',
  '继续预训练',
  '微调',
  '思维链',
  '思考过程',
  '流式输出',
  '首token延迟',
  '节点数',
  '单节点买断',
  '两翼',
  '一模',
  '一体',
  '三步法',
  '治理',
  '快照',
  '分库',
  '用户授权',
  '数据权限',
  '关键数据',
  '研发费用',
  '运维费用',
  '运营费用',
  '产品成本',
  '成本价',
  '生产要素',
  '第一车间',
  '生产车间',
  '集成车间',
  '数字组织',
  '零号客户',
  '一号客户',
  '二号客户',
  '纪委线',
  '审计线',
])

const CJK_CLAUSE_OR_COLLOQUIAL_RE =
  /[与及和的或着了过吗呢吧啊]|下来|上去|出来|进去|怎么|如何|什么|不是|不能|无需|需要|通过|关于|以及|或者/

const CJK_GENERIC_SUFFIXES = [
  '权限',
  '调整',
  '交付',
  '开服',
  '报价',
  '配置',
  '参数',
  '指标',
  '定义',
  '边界',
  '用途',
  '作用',
  '方式',
  '流程',
  '区别',
  '构成',
  '要素',
  '范围',
  '定位',
  '形态',
  '含义',
  '步骤',
  '分层',
  '层级',
  '别名',
  '编码',
  '分工',
  '比喻',
  '费用',
  '成本',
  '数量',
  '结果',
  '能力',
  '问题',
  '情况',
  '方案',
  '规则',
  '标准',
  '要求',
  '体系',
  '模式',
  '逻辑',
  '场景',
  '路径',
]

const EMBEDDED_ASCII_PROPER_RE = /[A-Za-z][A-Za-z0-9._+-]{1,23}(?: [A-Z][A-Za-z0-9._+-]{0,15})?/g

export function isEligibleMemoryHotword(raw: string): boolean {
  const v = String(raw || '')
    .trim()
    .normalize('NFC')
  if (v.length < 2 || v.length > MAX_MEMORY_HOTWORD_LEN) return false
  if (v.includes('  ') || (v.match(/ /g)?.length ?? 0) > 2) return false
  if (HOTWORD_FORBIDDEN_SUBSTRINGS.some((s) => v.includes(s))) return false
  if (!HOTWORD_ALLOWED_RE.test(v)) return false
  if (/^\d+(?:[._ -]\d+)*$/.test(v)) return false

  const lower = v.toLowerCase()
  if (GENERIC_ASCII_STOPWORDS.has(lower)) return false

  const hasAsciiLetter = /[A-Za-z]/.test(v)
  const hasCjk = /[\u4e00-\u9fff]/.test(v)

  if (hasAsciiLetter && !hasCjk) {
    const hasUpper = /[A-Z]/.test(v)
    const hasDigit = /\d/.test(v)
    return hasUpper || hasDigit
  }

  if (hasAsciiLetter && hasCjk) {
    if (CJK_CLAUSE_OR_COLLOQUIAL_RE.test(v)) return false
    if (CJK_GENERIC_SUFFIXES.some((suffix) => v.endsWith(suffix))) return false
    return v.length <= 14
  }

  if (!/^[\u4e00-\u9fff·]+$/.test(v)) return false
  if (v.length < 2 || v.length > 12) return false
  if (GENERIC_CJK_STOPWORDS.has(v)) return false
  if (CJK_CLAUSE_OR_COLLOQUIAL_RE.test(v)) return false
  if (CJK_GENERIC_SUFFIXES.some((suffix) => v.endsWith(suffix))) return false
  return true
}

function extractAsciiProperTokensFromText(text: string): string[] {
  const out: string[] = []
  const seen = new Set<string>()
  for (const match of String(text || '').matchAll(EMBEDDED_ASCII_PROPER_RE)) {
    const token = match[0].trim()
    const key = token.toLowerCase()
    if (!seen.has(key) && isEligibleMemoryHotword(token)) {
      seen.add(key)
      out.push(token)
    }
  }
  return out
}

export function extractProperNounsFromPhrase(phrase: string): string[] {
  const cleaned = String(phrase || '')
    .trim()
    .normalize('NFC')
  if (!cleaned) return []
  return isEligibleMemoryHotword(cleaned) ? [cleaned] : extractAsciiProperTokensFromText(cleaned)
}

export interface MemoryHotwordDraftInput {
  kind?: string
  subject: string
  key?: string
  aliases: string[]
  text?: string
}

export interface DraftHotwordCandidateResult {
  toAdd: string[]
  alreadySaved: string[]
}

export function extractDraftHotwordCandidates(
  draft: MemoryHotwordDraftInput,
  existingHotwords: string[] = [],
  originalEntry?: Pick<BusinessMemoryEntry, 'subject' | 'key' | 'aliases' | 'text'> | null,
): DraftHotwordCandidateResult {
  const savedMap = new Map<string, string>()
  for (const hw of existingHotwords) {
    const trimmed = hw.trim()
    if (trimmed) savedMap.set(trimmed.toLowerCase(), trimmed)
  }

  const orderedCandidates: string[] = []
  const seen = new Set<string>()
  const pushCandidate = (term: string) => {
    const key = term.toLowerCase()
    if (seen.has(key)) return
    seen.add(key)
    orderedCandidates.push(term)
  }

  if (originalEntry) {
    const prevPool = new Set<string>([
      ...extractProperNounsFromPhrase(originalEntry.subject ?? '').map((t) => t.toLowerCase()),
      ...(originalEntry.aliases ?? [])
        .flatMap((a) => extractProperNounsFromPhrase(a))
        .map((t) => t.toLowerCase()),
      ...extractAsciiProperTokensFromText(originalEntry.text ?? '').map((t) => t.toLowerCase()),
    ])

    for (const term of extractProperNounsFromPhrase(draft.subject)) {
      if (!prevPool.has(term.toLowerCase())) pushCandidate(term)
    }
    for (const alias of draft.aliases) {
      for (const term of extractProperNounsFromPhrase(alias)) {
        if (!prevPool.has(term.toLowerCase())) pushCandidate(term)
      }
    }
    for (const term of extractAsciiProperTokensFromText(draft.text ?? '')) {
      if (!prevPool.has(term.toLowerCase())) pushCandidate(term)
    }
  }

  for (const term of extractProperNounsFromPhrase(draft.subject)) {
    pushCandidate(term)
  }
  for (const alias of draft.aliases) {
    for (const term of extractProperNounsFromPhrase(alias)) {
      pushCandidate(term)
    }
  }
  if (draft.kind === 'term' && draft.key && isEligibleMemoryHotword(draft.key)) {
    pushCandidate(draft.key.trim().normalize('NFC'))
  }

  const toAdd: string[] = []
  const alreadySaved: string[] = []
  for (const candidate of orderedCandidates) {
    const existing = savedMap.get(candidate.toLowerCase())
    if (existing) {
      alreadySaved.push(existing)
    } else {
      toAdd.push(candidate)
    }
  }

  return {
    toAdd: toAdd.slice(0, 6),
    alreadySaved: alreadySaved.slice(0, 6),
  }
}

export interface CuratedHotwordSuggestion {
  term: string
  entryId: string
  entrySubject: string
  origin: 'corrected' | 'manual'
}

export function collectCuratedMemoryHotwordSuggestions(
  entries: BusinessMemoryEntry[],
  existingHotwords: string[] = [],
  limit = 8,
): CuratedHotwordSuggestion[] {
  const existingSet = new Set(existingHotwords.map((t) => t.trim().toLowerCase()).filter(Boolean))
  const curated = entries
    .filter((entry) => {
      if (entry.status === 'forgotten' || entry.status === 'unavailable' || entry.status === 'disabled') {
        return false
      }
      return entry.origin === 'corrected' || entry.origin === 'manual'
    })
    .sort((a, b) => {
      const kindScoreA = a.kind === 'term' ? 1 : 0
      const kindScoreB = b.kind === 'term' ? 1 : 0
      if (kindScoreA !== kindScoreB) return kindScoreB - kindScoreA
      return (b.updated_at ?? 0) - (a.updated_at ?? 0)
    })

  const out: CuratedHotwordSuggestion[] = []
  const seen = new Set<string>(existingSet)

  for (const entry of curated) {
    const candidates = [
      ...extractProperNounsFromPhrase(entry.subject ?? ''),
      ...(entry.aliases ?? []).flatMap((a) => extractProperNounsFromPhrase(a)),
      ...(entry.kind === 'term' && entry.key && isEligibleMemoryHotword(entry.key)
        ? [entry.key.trim().normalize('NFC')]
        : []),
    ]
    for (const term of candidates) {
      const key = term.toLowerCase()
      if (seen.has(key)) continue
      seen.add(key)
      out.push({
        term,
        entryId: entry.id,
        entrySubject: entry.subject,
        origin: entry.origin === 'manual' ? 'manual' : 'corrected',
      })
      if (out.length >= limit) return out
    }
  }

  return out
}
