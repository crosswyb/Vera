import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { safeURL } from '../../lib/format'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import { findScrollableAncestor } from '../../lib/scrollAncestor'

type LiteralRange = [number, number]
type GeneratedHeading = { titles: Array<string | undefined>; suffix?: string }

export interface MarkdownViewProps {
  content: string
  className?: string
  literalRanges?: LiteralRange[]
  literalText?: Array<string | undefined>
  generatedHeading?: GeneratedHeading
  scrollContainerRef?: React.RefObject<HTMLElement | null>
  virtualize?: boolean
}

const EMPTY_RANGES: LiteralRange[] = []
const EMPTY_TEXT: Array<string | undefined> = []
const MARKDOWN_VIRTUAL_THRESHOLD = 80
const LARGE_LIST_CHUNK_SIZE = 20

function equalRanges(a?: LiteralRange[], b?: LiteralRange[]): boolean {
  const la = a ?? EMPTY_RANGES
  const lb = b ?? EMPTY_RANGES
  if (la === lb) return true
  if (la.length !== lb.length) return false
  for (let i = 0; i < la.length; i++) {
    if (la[i][0] !== lb[i][0] || la[i][1] !== lb[i][1]) return false
  }
  return true
}

function equalOptionalStrings(
  a?: Array<string | undefined>,
  b?: Array<string | undefined>,
): boolean {
  const la = a ?? EMPTY_TEXT
  const lb = b ?? EMPTY_TEXT
  if (la === lb) return true
  if (la.length !== lb.length) return false
  for (let i = 0; i < la.length; i++) {
    if (la[i] !== lb[i]) return false
  }
  return true
}

function equalGeneratedHeading(a?: GeneratedHeading, b?: GeneratedHeading): boolean {
  if (a === b) return true
  if (!a || !b) return false
  return a.suffix === b.suffix && equalOptionalStrings(a.titles, b.titles)
}

function areMarkdownViewPropsEqual(prev: MarkdownViewProps, next: MarkdownViewProps): boolean {
  return (
    prev.content === next.content &&
    (prev.className ?? '') === (next.className ?? '') &&
    prev.scrollContainerRef === next.scrollContainerRef &&
    (prev.virtualize ?? true) === (next.virtualize ?? true) &&
    equalRanges(prev.literalRanges, next.literalRanges) &&
    equalOptionalStrings(prev.literalText, next.literalText) &&
    equalGeneratedHeading(prev.generatedHeading, next.generatedHeading)
  )
}

/**
 * Insert `[start, end]` into a sorted, non-overlapping interval list in O(log R)
 * lookup time. Returns true if inserted, false if it overlaps any existing interval.
 */
function insertNonOverlapping(regions: LiteralRange[], start: number, end: number): boolean {
  let lo = 0
  let hi = regions.length
  while (lo < hi) {
    const mid = (lo + hi) >>> 1
    if (regions[mid][1] <= start) lo = mid + 1
    else hi = mid
  }
  if (lo < regions.length && regions[lo][0] < end) return false
  if (lo === regions.length) regions.push([start, end])
  else regions.splice(lo, 0, [start, end])
  return true
}

// Mark data (for example a local meeting title) before parsing Markdown,
// then restore it only in JSX text nodes. This also protects legacy answers
// when a known title is present but no stored range marker is available.
export function protectLiterals(
  content: string,
  ranges: LiteralRange[],
  knownText: Array<string | undefined>,
  generatedHeading?: GeneratedHeading,
) {
  const offsets = [0]
  if (ranges.length > 0) {
    for (let idx = 0; idx < content.length; ) {
      const cp = content.codePointAt(idx)!
      idx += cp > 0xffff ? 2 : 1
      offsets.push(idx)
    }
  }
  const regions: LiteralRange[] = []
  const add = (start: number, end: number) => {
    insertNonOverlapping(regions, start, end)
  }
  for (const [start, end] of ranges) {
    if (Number.isInteger(start) && Number.isInteger(end) && 0 <= start && start < end && end < offsets.length) {
      add(offsets[start], offsets[end])
    }
  }
  if (generatedHeading) {
    // Meeting files may have a local read-status note before the generated
    // heading. Do not reinterpret similarly named user headings in the body.
    const prefix = content.match(/^(?:> [^\r\n]*\r?\n\r?\n)?# /)
    if (prefix) {
      const start = prefix[0].length
      for (const title of generatedHeading.titles) {
        if (!title) continue
        const heading = title + (generatedHeading.suffix ?? '')
        if (!content.startsWith(heading, start)) continue
        const afterHeading = start + heading.length
        if (
          afterHeading >= content.length ||
          content.charCodeAt(afterHeading) === 10 ||
          (content.charCodeAt(afterHeading) === 13 && content.charCodeAt(afterHeading + 1) === 10)
        ) {
          add(start, start + title.length)
          break
        }
      }
    }
  }
  const titles = knownText.filter((value): value is string => !!value)
  for (const value of [...new Set(titles)].sort((a, b) => b.length - a.length)) {
    const linkShapedTitle = /\[[^\]]+\]\([^)]+\)/.test(value)
    let start = content.indexOf(value)
    while (start >= 0) {
      const end = start + value.length
      // A known title can contain brackets inside an explicit link label.
      // Protect only its text; the parser still checks the surrounding href.
      let isKnownLinkLabel = false
      if (start > 0 && content.charCodeAt(start - 1) === 91 && content.startsWith('](', end)) {
        let lineEnd = content.indexOf('\n', end + 2)
        if (lineEnd < 0) lineEnd = content.length
        const crIdx = content.indexOf('\r', end + 2)
        if (crIdx >= 0 && crIdx < lineEnd) lineEnd = crIdx
        const closeIdx = content.indexOf(')', end + 2)
        if (closeIdx > end + 2 && closeIdx < lineEnd) {
          isKnownLinkLabel = Boolean(safeURL(content.slice(end + 2, closeIdx)))
        }
      }
      // Old replies have the exact saved title but not its source span.
      // Match a title position, not an incidental short name inside a URL.
      if (linkShapedTitle || isKnownLinkLabel || (start > 0 && /[《「【"']/.test(content[start - 1])) ||
          (end < content.length && /[》」】"']/.test(content[end]))) add(start, end)
      start = content.indexOf(value, end)
    }
  }
  if (regions.length === 0) return { source: content, text: (value: string) => value }

  let marker = '\uE000'
  while (content.includes(marker)) marker += '\uE000'
  const values: string[] = []
  const parts: string[] = []
  let cursor = 0
  for (let i = 0; i < regions.length; i++) {
    const [start, end] = regions[i]
    parts.push(content.slice(cursor, start), marker, String(values.length), marker)
    values.push(content.slice(start, end))
    cursor = end
  }
  parts.push(content.slice(cursor))
  const source = parts.join('')
  const token = new RegExp(marker + '(\\d+)' + marker, 'g')
  return { source, text: (value: string) => value.replace(token, (_, index) => values[Number(index)] ?? '') }
}

const ASCII_PUNCTUATION = new Set('!"#$%&\'()*+,-./:;<=>?@[\\]^_`{|}~')

// Minutes v2 / Obsidian Markdown escapes ASCII punctuation in literal text as
// numeric entities (e.g. `&#45;` for `-`) to neutralize Markdown syntax.
// Decode those entities only at the JSX text-node leaf, after Markdown parsing,
// so headings and facts stay readable without re-enabling links or formatting.
function decodePunctuationEntities(value: string): string {
  if (!value.includes('&#')) return value
  return value.replace(/&#(\d{2,3});/g, (raw, digits) => {
    const code = Number(digits)
    if (code >= 33 && code <= 126) {
      const ch = String.fromCharCode(code)
      if (ASCII_PUNCTUATION.has(ch)) return ch
    }
    return raw
  })
}

function renderInline(text: string, literal: (value: string) => string): React.ReactNode[] {
  const leaf = (value: string) => decodePunctuationEntities(literal(value))
  const nodes: React.ReactNode[] = []
  const pattern = /(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)]+\))/g
  let lastIndex = 0
  let match: RegExpExecArray | null
  let key = 0

  while ((match = pattern.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(leaf(text.slice(lastIndex, match.index)))
    }
    const token = match[0]
    if (token.startsWith('**') && token.endsWith('**')) {
      nodes.push(<strong key={key++}>{leaf(token.slice(2, -2))}</strong>)
    } else if (token.startsWith('`') && token.endsWith('`')) {
      nodes.push(<code key={key++}>{literal(token.slice(1, -1))}</code>)
    } else if (token.startsWith('[')) {
      const m = token.match(/^\[([^\]]+)\]\(([^)]+)\)$/)
      if (m) {
        const destination = literal(m[2])
        const parsed = destination === m[2] ? safeURL(destination) : null
        if (parsed) {
          nodes.push(
            <a key={key++} href={parsed.href} target="_blank" rel="noopener noreferrer">
              {leaf(m[1])}
            </a>,
          )
        } else {
          nodes.push(destination === m[2] ? leaf(m[1]) : leaf(token))
        }
      } else {
        nodes.push(leaf(token))
      }
    }
    lastIndex = match.index + token.length
  }
  if (lastIndex < text.length) {
    nodes.push(leaf(text.slice(lastIndex)))
  }
  return nodes
}

export type MarkdownBlock =
  | { kind: 'code'; code: string }
  | { kind: 'heading'; level: 1 | 2 | 3 | 4; text: string }
  | { kind: 'hr' }
  | { kind: 'blockquote'; text: string }
  | { kind: 'table'; header: string[]; rows: string[][] }
  | { kind: 'ul'; items: string[] }
  | { kind: 'ol'; items: string[]; start: number }
  | { kind: 'p'; text: string }

export interface ParsedMarkdownDocument {
  blocks: MarkdownBlock[]
  restoreLiteral: (value: string) => string
}

export function parseMarkdownBlocks(
  content: string,
  literalRanges: LiteralRange[] = EMPTY_RANGES,
  literalText: Array<string | undefined> = EMPTY_TEXT,
  generatedHeading?: GeneratedHeading,
): ParsedMarkdownDocument {
  const masked = protectLiterals(content || '', literalRanges, literalText, generatedHeading)
  const lines = masked.source.replace(/\r\n/g, '\n').split('\n')
  const allowListChunking = lines.length > MARKDOWN_VIRTUAL_THRESHOLD
  const blocks: MarkdownBlock[] = []
  let i = 0

  while (i < lines.length) {
    const line = lines[i]
    if (!line.trim()) {
      i++
      continue
    }

    // Fenced code block
    if (line.trim().startsWith('```')) {
      const codeLines: string[] = []
      i++
      while (i < lines.length && !lines[i].trim().startsWith('```')) {
        codeLines.push(lines[i])
        i++
      }
      i++
      blocks.push({ kind: 'code', code: codeLines.join('\n') })
      continue
    }

    // Headings
    const heading = line.match(/^(#{1,4})\s+(.+)$/)
    if (heading) {
      const level = heading[1].length as 1 | 2 | 3 | 4
      blocks.push({ kind: 'heading', level, text: heading[2] })
      i++
      continue
    }

    // Horizontal rule
    if (/^---+$/.test(line.trim())) {
      blocks.push({ kind: 'hr' })
      i++
      continue
    }

    // Blockquote
    if (line.trim().startsWith('>')) {
      const quoteLines: string[] = []
      while (i < lines.length && lines[i].trim().startsWith('>')) {
        quoteLines.push(lines[i].trim().replace(/^>\s?/, ''))
        i++
      }
      blocks.push({ kind: 'blockquote', text: quoteLines.join(' ') })
      continue
    }

    // Table
    if (line.includes('|') && i + 1 < lines.length && /^\s*\|?[\s:-]+\|/.test(lines[i + 1])) {
      const parseRow = (row: string) =>
        row
          .trim()
          .replace(/^\|/, '')
          .replace(/\|$/, '')
          .split('|')
          .map((c) => c.trim())
      const header = parseRow(line)
      i += 2
      const rows: string[][] = []
      while (i < lines.length && lines[i].includes('|') && lines[i].trim()) {
        rows.push(parseRow(lines[i]))
        i++
      }
      blocks.push({ kind: 'table', header, rows })
      continue
    }

    // Unordered list
    if (/^\s*[-*+]\s+/.test(line)) {
      const items: string[] = []
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*[-*+]\s+/, ''))
        i++
      }
      if (allowListChunking && items.length > LARGE_LIST_CHUNK_SIZE * 2) {
        for (let offset = 0; offset < items.length; offset += LARGE_LIST_CHUNK_SIZE) {
          blocks.push({ kind: 'ul', items: items.slice(offset, offset + LARGE_LIST_CHUNK_SIZE) })
        }
      } else {
        blocks.push({ kind: 'ul', items })
      }
      continue
    }

    // Ordered list
    if (/^\s*\d+\.\s+/.test(line)) {
      const items: string[] = []
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*\d+\.\s+/, ''))
        i++
      }
      if (allowListChunking && items.length > LARGE_LIST_CHUNK_SIZE * 2) {
        for (let offset = 0; offset < items.length; offset += LARGE_LIST_CHUNK_SIZE) {
          blocks.push({
            kind: 'ol',
            items: items.slice(offset, offset + LARGE_LIST_CHUNK_SIZE),
            start: offset + 1,
          })
        }
      } else {
        blocks.push({ kind: 'ol', items, start: 1 })
      }
      continue
    }

    // Paragraph
    const paraLines: string[] = []
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(#{1,4}\s|```|>|---+$|\s*[-*+]\s+|\s*\d+\.\s+)/.test(lines[i])
    ) {
      paraLines.push(lines[i])
      i++
    }
    // A streaming response can end midway through a heading ("## ").
    // Its prefix stops the paragraph scan but cannot yet form a heading.
    if (!paraLines.length) paraLines.push(lines[i++])
    blocks.push({ kind: 'p', text: paraLines.join(' ') })
  }

  return { blocks, restoreLiteral: masked.text }
}

function renderMarkdownBlock(
  block: MarkdownBlock,
  key: number,
  restoreLiteral: (value: string) => string,
): React.ReactNode {
  const inline = (value: string) => renderInline(value, restoreLiteral)
  switch (block.kind) {
    case 'code':
      return (
        <pre key={key}>
          <code>{restoreLiteral(block.code)}</code>
        </pre>
      )
    case 'heading': {
      const body = inline(block.text)
      if (block.level === 1) return <h1 key={key}>{body}</h1>
      if (block.level === 2) return <h2 key={key}>{body}</h2>
      if (block.level === 3) return <h3 key={key}>{body}</h3>
      return <h4 key={key}>{body}</h4>
    }
    case 'hr':
      return <hr key={key} className="my-4 border-[var(--line)]" />
    case 'blockquote':
      return <blockquote key={key}>{inline(block.text)}</blockquote>
    case 'table':
      return (
        <div key={key} className="overflow-x-auto my-3">
          <table>
            <thead>
              <tr>
                {block.header.map((cell, idx) => (
                  <th key={idx}>{inline(cell)}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {block.rows.map((r, rIdx) => (
                <tr key={rIdx}>
                  {r.map((cell, cIdx) => (
                    <td key={cIdx}>{inline(cell)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )
    case 'ul':
      return (
        <ul key={key}>
          {block.items.map((item, idx) => (
            <li key={idx}>{inline(item)}</li>
          ))}
        </ul>
      )
    case 'ol':
      return (
        <ol key={key} start={block.start > 1 ? block.start : undefined}>
          {block.items.map((item, idx) => (
            <li key={idx}>{inline(item)}</li>
          ))}
        </ol>
      )
    case 'p':
      return <p key={key}>{inline(block.text)}</p>
  }
}

interface SelectedBlocks {
  version: number
  start: number
  end: number
}

function useSelectedBlocks(
  rootRef: React.RefObject<HTMLDivElement | null>,
  version: number,
  count: number,
  enabled: boolean,
) {
  const [selected, setSelected] = useState<SelectedBlocks | null>(null)
  useLayoutEffect(() => {
    const root = rootRef.current
    if (!enabled || !root) return
    const doc = root.ownerDocument
    function blockIndex(node: Node) {
      const element = node instanceof Element ? node : node.parentElement
      const block = element?.closest<HTMLElement>('[data-md-index]')
      return block?.parentElement === root ? Number(block.dataset.mdIndex) : undefined
    }
    const track = () => {
      const selection = doc.getSelection()
      const range = selection?.rangeCount && !selection.isCollapsed ? selection.getRangeAt(0) : null
      if (!range?.intersectsNode(root)) {
        setSelected(null)
        return
      }
      const start = blockIndex(range.startContainer) ?? 0
      const end = (blockIndex(range.endContainer) ?? count - 1) + 1
      setSelected(prev => prev?.version === version && prev.start === start && prev.end === end
        ? prev : { version, start, end })
    }
    // Materialize before the browser computes its native select-all range.
    // Never intercept a field's selection or write to the clipboard.
    const prepareSelectAll = (event: KeyboardEvent) => {
      if (event.defaultPrevented || !(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== 'a') return
      const target = event.target
      if (!(target instanceof Element) || target.closest('input, textarea, [contenteditable]')) return
      if (!target.contains(root) && !root.contains(target)) return
      flushSync(() => setSelected({ version, start: 0, end: count }))
    }
    doc.addEventListener('selectionchange', track)
    doc.addEventListener('keydown', prepareSelectAll, true)
    return () => {
      doc.removeEventListener('selectionchange', track)
      doc.removeEventListener('keydown', prepareSelectAll, true)
    }
  }, [rootRef, version, count, enabled])
  return selected?.version === version ? selected : null
}

export const MarkdownView = React.memo(function MarkdownView({
  content,
  className = '',
  literalRanges = EMPTY_RANGES,
  literalText = EMPTY_TEXT,
  generatedHeading,
  scrollContainerRef,
  virtualize = true,
}: MarkdownViewProps) {
  const rootRef = useRef<HTMLDivElement | null>(null)
  const docVersionRef = useRef(0)
  const [noScrollContainer, setNoScrollContainer] = useState(false)

  const parsed = useMemo(() => {
    docVersionRef.current += 1
    return {
      ...parseMarkdownBlocks(content, literalRanges, literalText, generatedHeading),
      version: docVersionRef.current,
    }
  }, [content, literalRanges, literalText, generatedHeading])

  const wantsVirtualization = virtualize && parsed.blocks.length > MARKDOWN_VIRTUAL_THRESHOLD
  const getBlockKey = useCallback((idx: number) => `${parsed.version}:${idx}`, [parsed.version])

  const virtual = useVirtualWindow({
    count: wantsVirtualization && !noScrollContainer ? parsed.blocks.length : 0,
    estimateSize: 44,
    scrollRef: wantsVirtualization && !noScrollContainer ? scrollContainerRef : undefined,
    listRef: rootRef,
    overscan: 12,
    threshold: MARKDOWN_VIRTUAL_THRESHOLD,
    resetKey: parsed.version,
    resetScroll: false,
    measureVariable: true,
    getItemKey: getBlockKey,
  })

  const bindScrollRef = virtual.scrollRef
  useLayoutEffect(() => {
    if (!wantsVirtualization) {
      setNoScrollContainer(false)
      return
    }
    const target = scrollContainerRef?.current ?? findScrollableAncestor(rootRef.current)
    if (target) {
      if (!scrollContainerRef || target === scrollContainerRef.current) {
        bindScrollRef(target)
      }
      setNoScrollContainer(false)
    } else {
      if (!scrollContainerRef) bindScrollRef(null)
      setNoScrollContainer(true)
    }
  }, [wantsVirtualization, scrollContainerRef, bindScrollRef, parsed.version])

  useEffect(() => {
    if (!wantsVirtualization || !scrollContainerRef) return
    const target = scrollContainerRef.current ?? findScrollableAncestor(rootRef.current)
    if (target) {
      bindScrollRef(target)
      setNoScrollContainer(false)
    } else {
      setNoScrollContainer(true)
    }
  }, [wantsVirtualization, scrollContainerRef, bindScrollRef, parsed.version])

  const selected = useSelectedBlocks(rootRef, parsed.version, parsed.blocks.length, virtual.isVirtualized)
  if (!virtual.isVirtualized) {
    return (
      <div ref={rootRef} className={`vera-md ${className}`}>
        {parsed.blocks.map((block, idx) => renderMarkdownBlock(block, idx, parsed.restoreLiteral))}
      </div>
    )
  }

  // Keep selected text mounted even when it is far away from the viewport.
  // Empty edge spacers keep root-level native selection boundaries stable.
  const spans = [{ start: virtual.startIndex, end: virtual.endIndex }]
  if (selected) spans.push(selected)
  spans.sort((a, b) => a.start - b.start)
  const visibleBlocks: React.ReactNode[] = []
  let cursor = 0
  for (const { start, end } of spans) {
    if (cursor === 0 || start > cursor) {
      const height = virtual.getItemOffset(start) - virtual.getItemOffset(cursor)
      visibleBlocks.push(<div key={`gap-${cursor}`} aria-hidden="true" style={{ height }} />)
    }
    for (let idx = Math.max(start, cursor); idx < end; idx++) {
      const key = getBlockKey(idx)
      const inView = idx >= virtual.startIndex && idx < virtual.endIndex
      visibleBlocks.push(
        <div key={key} data-md-index={idx} ref={inView ? virtual.getItemRef(key) : undefined} className="vera-md-block flow-root">
          {renderMarkdownBlock(parsed.blocks[idx], idx, parsed.restoreLiteral)}
        </div>,
      )
    }
    cursor = Math.max(cursor, end)
  }

  return (
    <div ref={rootRef} className={`vera-md ${className}`}>
      {visibleBlocks}
      <div aria-hidden="true" style={{ height: virtual.totalHeight - virtual.getItemOffset(cursor) }} />
    </div>
  )
}, areMarkdownViewPropsEqual)
