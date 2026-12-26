import React, { useMemo } from 'react'
import { safeURL } from '../../lib/format'

type LiteralRange = [number, number]
type GeneratedHeading = { titles: Array<string | undefined>; suffix?: string }

export interface MarkdownViewProps {
  content: string
  className?: string
  literalRanges?: LiteralRange[]
  literalText?: Array<string | undefined>
  generatedHeading?: GeneratedHeading
}

const EMPTY_RANGES: LiteralRange[] = []
const EMPTY_TEXT: Array<string | undefined> = []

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
    equalRanges(prev.literalRanges, next.literalRanges) &&
    equalOptionalStrings(prev.literalText, next.literalText) &&
    equalGeneratedHeading(prev.generatedHeading, next.generatedHeading)
  )
}

// Mark data (for example a local meeting title) before parsing Markdown,
// then restore it only in JSX text nodes. This also protects legacy answers
// when a known title is present but no stored range marker is available.
function protectLiterals(
  content: string,
  ranges: LiteralRange[],
  knownText: Array<string | undefined>,
  generatedHeading?: GeneratedHeading,
) {
  const offsets = [0]
  if (ranges.length > 0) {
    for (const char of content) offsets.push(offsets[offsets.length - 1] + char.length)
  }
  const regions: LiteralRange[] = []
  const add = (start: number, end: number) => {
    if (regions.every(([a, b]) => end <= a || start >= b)) regions.push([start, end])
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
        const tail = content.slice(start + heading.length)
        if (!tail || /^(\r?\n)/.test(tail)) {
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
      const linkLabel = start > 0 && content[start - 1] === '[' && content.startsWith('](', end)
        ? /^\]\(([^)\r\n]+)\)/.exec(content.slice(end)) : null
      const isKnownLinkLabel = !!safeURL(linkLabel?.[1])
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
  let cursor = 0
  let source = ''
  for (const [start, end] of regions.sort(([a], [b]) => a - b)) {
    source += content.slice(cursor, start) + marker + values.length + marker
    values.push(content.slice(start, end))
    cursor = end
  }
  source += content.slice(cursor)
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

function parseMarkdownBlocks(
  content: string,
  literalRanges: LiteralRange[],
  literalText: Array<string | undefined>,
  generatedHeading?: GeneratedHeading,
): React.ReactNode[] {
  const masked = protectLiterals(content || '', literalRanges, literalText, generatedHeading)
  const inline = (value: string) => renderInline(value, masked.text)
  const lines = masked.source.replace(/\r\n/g, '\n').split('\n')
  const blocks: React.ReactNode[] = []
  let i = 0
  let key = 0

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
      blocks.push(
        <pre key={key++}>
          <code>{masked.text(codeLines.join('\n'))}</code>
        </pre>,
      )
      continue
    }

    // Headings
    const heading = line.match(/^(#{1,4})\s+(.+)$/)
    if (heading) {
      const level = heading[1].length
      const body = inline(heading[2])
      if (level === 1) blocks.push(<h1 key={key++}>{body}</h1>)
      else if (level === 2) blocks.push(<h2 key={key++}>{body}</h2>)
      else if (level === 3) blocks.push(<h3 key={key++}>{body}</h3>)
      else blocks.push(<h4 key={key++}>{body}</h4>)
      i++
      continue
    }

    // Horizontal rule
    if (/^---+$/.test(line.trim())) {
      blocks.push(<hr key={key++} className="my-4 border-[var(--line)]" />)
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
      blocks.push(<blockquote key={key++}>{inline(quoteLines.join(' '))}</blockquote>)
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
      blocks.push(
        <div key={key++} className="overflow-x-auto my-3">
          <table>
            <thead>
              <tr>
                {header.map((cell, idx) => (
                  <th key={idx}>{inline(cell)}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((r, rIdx) => (
                <tr key={rIdx}>
                  {r.map((cell, cIdx) => (
                    <td key={cIdx}>{inline(cell)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      )
      continue
    }

    // Unordered list
    if (/^\s*[-*+]\s+/.test(line)) {
      const items: string[] = []
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*[-*+]\s+/, ''))
        i++
      }
      blocks.push(
        <ul key={key++}>
          {items.map((item, idx) => (
            <li key={idx}>{inline(item)}</li>
          ))}
        </ul>,
      )
      continue
    }

    // Ordered list
    if (/^\s*\d+\.\s+/.test(line)) {
      const items: string[] = []
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*\d+\.\s+/, ''))
        i++
      }
      blocks.push(
        <ol key={key++}>
          {items.map((item, idx) => (
            <li key={idx}>{inline(item)}</li>
          ))}
        </ol>,
      )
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
    blocks.push(<p key={key++}>{inline(paraLines.join(' '))}</p>)
  }

  return blocks
}

export const MarkdownView = React.memo(function MarkdownView({
  content,
  className = '',
  literalRanges = EMPTY_RANGES,
  literalText = EMPTY_TEXT,
  generatedHeading,
}: MarkdownViewProps) {
  const blocks = useMemo(
    () => parseMarkdownBlocks(content, literalRanges, literalText, generatedHeading),
    [content, literalRanges, literalText, generatedHeading],
  )
  return <div className={`vera-md ${className}`}>{blocks}</div>
}, areMarkdownViewPropsEqual)
