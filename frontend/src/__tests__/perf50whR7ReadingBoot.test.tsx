import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { App } from '../App'
import { MinutesWorkspace } from '../components/meeting/MinutesWorkspace'
import { SpeakerReadingDialog, type NamedDoc } from '../components/meeting/SpeakerReadingDialog'
import { clearApiEtagCache, createApiClient, getApiEtagCacheStats } from '../lib/api'
import type { LocalApi } from '../components/meeting/LocalMeetingMaterials'

const deferredLag = vi.hoisted(() => ({
  hold: false,
  heldValue: '' as unknown,
}))

vi.mock('react', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react')>()
  return {
    ...actual,
    useDeferredValue: <T,>(value: T, initialValue?: T): T => {
      const real = actual.useDeferredValue(value, initialValue as T)
      return deferredLag.hold ? (deferredLag.heldValue as T) : real
    },
  }
})

let READING_JS = ''
let READING_CSS = ''

vi.mock('../components/liquid-glass', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../components/liquid-glass')>()),
  GlassLayer: () => null,
  GlassStyles: () => null,
}))

vi.mock('../components/liquid-glass/glass-toast', () => ({
  GlassToaster: () => null,
  toast: vi.fn(),
}))

function deferred<T = Response>() {
  let resolve!: (val: T) => void
  let reject!: (err: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function buildSyntheticNamedDoc(paragraphCount: number): NamedDoc {
  const blocks: NamedDoc['blocks'] = []
  let ord = 1
  const speakers = ['合成甲', '合成乙', '合成丙', '合成丁']
  while (ord <= paragraphCount) {
    const chunk = Math.min(4, paragraphCount - ord + 1)
    const paragraphs: { ordinal: number; text: string }[] = []
    for (let i = 0; i < chunk; i++) {
      const n = ord++
      const marker = n === paragraphCount ? ' 终审标记9999' : n % 25 === 0 ? ' 预算120万元' : ''
      paragraphs.push({
        ordinal: n,
        text: `合成第 ${n} 段原话内容：确认项目阶段排期。${marker}`,
      })
    }
    blocks.push({
      kind: 'speech',
      name: speakers[blocks.length % speakers.length],
      time: `00:${String(blocks.length % 60).padStart(2, '0')}`,
      paragraphs,
    })
  }
  return {
    title: '合成实名阅读稿基准',
    sha256: '4'.repeat(64),
    filename: '3'.repeat(32) + '.html',
    authorization_version: 1,
    notice: '仅限本机受管复核。',
    blocks,
  }
}

const modalProto = HTMLDialogElement.prototype
const origShowModal = Object.getOwnPropertyDescriptor(modalProto, 'showModal')
const origCloseModal = Object.getOwnPropertyDescriptor(modalProto, 'close')

beforeAll(async () => {
  const fsMod = (await import(/* @vite-ignore */ ['node', 'fs'].join(':'))) as {
    readFileSync: (p: string, enc: string) => string
  }
  const pathMod = (await import(/* @vite-ignore */ ['node', 'path'].join(':'))) as {
    resolve: (...parts: string[]) => string
  }
  const cwd = (globalThis as { process?: { cwd: () => string } }).process?.cwd() ?? ''
  READING_JS = fsMod.readFileSync(
    pathMod.resolve(cwd, '../templates/transcript_reading/reading.js'),
    'utf-8',
  )
  READING_CSS = fsMod.readFileSync(
    pathMod.resolve(cwd, '../templates/transcript_reading/reading.css'),
    'utf-8',
  )
  Object.defineProperty(modalProto, 'showModal', {
    configurable: true,
    value: function (this: HTMLDialogElement) {
      this.open = true
    },
  })
  Object.defineProperty(modalProto, 'close', {
    configurable: true,
    value: function (this: HTMLDialogElement) {
      this.open = false
    },
  })
})

afterAll(() => {
  if (origShowModal) Object.defineProperty(modalProto, 'showModal', origShowModal)
  else Reflect.deleteProperty(modalProto, 'showModal')
  if (origCloseModal) Object.defineProperty(modalProto, 'close', origCloseModal)
  else Reflect.deleteProperty(modalProto, 'close')
})

beforeEach(() => {
  clearApiEtagCache()
})

afterEach(() => {
  document.getSelection()?.removeAllRanges()
  deferredLag.hold = false
  deferredLag.heldValue = ''
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  clearApiEtagCache()
  window.sessionStorage.removeItem('wb_access')
  window.history.replaceState(null, '', '#meetings')
})

// ============================================================================
// 1. Exported reading.html: CSS Custom Highlight API + Lazy ensureTargets() + Fallback
// ============================================================================
describe('50WH R7-1: templates/transcript_reading/reading.js & reading.css', () => {
  it('defines matching ::highlight rules in reading.css without content-visibility: auto', () => {
    expect(READING_CSS).toContain('::highlight(reading-match)')
    expect(READING_CSS).toContain('#f5e6a2')
    expect(READING_CSS).toContain('::highlight(reading-match-active)')
    expect(READING_CSS).toContain('#eab377')
    expect(READING_CSS).not.toContain('content-visibility')
    expect(READING_CSS.toLowerCase()).not.toContain('</style')
    expect(READING_JS.toLowerCase()).not.toContain('</script')
  })

  it.each(['css-highlights', 'mark-fallback'] as const)(
    'supports lazy target scanning, exact Enter/Shift+Enter wrapping, and clear in %s mode',
    (mode) => {
      const container = document.createElement('div')
      const paraCount = 500
      const paragraphsHtml = Array.from({ length: paraCount }, (_, i) =>
        `<div class="cluster"><p class="reading-clock"><time>00:${String(Math.floor(i / 60)).padStart(2, '0')}:${String(i % 60).padStart(2, '0')}</time></p><p class="utterance">合成原话第 ${i + 1} 段：核对 120 万元预算与 Alpha-${i + 1}。</p></div>`,
      ).join('')
      container.innerHTML = `
        <article>
          <div class="find-panel" id="find-panel" hidden>
            <input id="find-text" type="text">
            <button id="find-previous" type="button" disabled>上一处</button>
            <button id="find-next" type="button" disabled>下一处</button>
            <button id="find-clear" type="button" disabled>清除</button>
            <output id="find-status">查找正文、补充内容和显示的时间。</output>
          </div>
          <section id="r1">${paragraphsHtml}</section>
        </article>
      `
      document.body.appendChild(container)

      const qsaSpy = vi.spyOn(document, 'querySelectorAll')
      const scrollToSpy = vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
      const origScrollIntoView = Element.prototype.scrollIntoView
      const scrollIntoViewSpy = vi.fn()
      Element.prototype.scrollIntoView = scrollIntoViewSpy

      const highlightRegistry = new Map<string, { priority: number; ranges: unknown[] }>()
      class FakeStaticRange {
        startContainer: Node
        startOffset: number
        endContainer: Node
        endOffset: number
        constructor(init: { startContainer: Node; startOffset: number; endContainer: Node; endOffset: number }) {
          this.startContainer = init.startContainer
          this.startOffset = init.startOffset
          this.endContainer = init.endContainer
          this.endOffset = init.endOffset
        }
      }
      class FakeHighlight {
        priority = 0
        ranges: unknown[] = []
        constructor(...initial: unknown[]) {
          this.ranges.push(...initial)
        }
        add(r: unknown) {
          this.ranges.push(r)
        }
      }

      const prevCSS = globalThis.CSS
      const prevHighlight = (globalThis as Record<string, unknown>).Highlight
      const prevStaticRange = (globalThis as Record<string, unknown>).StaticRange
      const prevCreateRange = document.createRange

      try {
        if (mode === 'css-highlights') {
          vi.stubGlobal('CSS', { ...prevCSS, highlights: highlightRegistry })
          vi.stubGlobal('Highlight', FakeHighlight)
          vi.stubGlobal('StaticRange', FakeStaticRange)
          document.createRange = (() => ({
            setStart() {},
            setEnd() {},
            getBoundingClientRect: () => ({ top: 1200, bottom: 1224, left: 0, right: 40, width: 40, height: 24 }),
          })) as unknown as typeof document.createRange
        } else {
          vi.stubGlobal('CSS', { supports: () => false, escape: (v: string) => v })
          vi.stubGlobal('Highlight', undefined)
          vi.stubGlobal('StaticRange', undefined)
        }

        // Execute real reading.js IIFE
        new Function(READING_JS)()

        const panel = document.getElementById('find-panel') as HTMLElement
        const input = document.getElementById('find-text') as HTMLInputElement
        const status = document.getElementById('find-status') as HTMLElement
        const clearBtn = document.getElementById('find-clear') as HTMLButtonElement

        expect(panel.hidden).toBe(false)
        // Lazy ensureTargets(): ZERO querySelectorAll scans on page load!
        expect(qsaSpy).not.toHaveBeenCalled()

        // First search triggers ensureTargets() ONCE
        input.value = '120 万元'
        input.dispatchEvent(new Event('input', { bubbles: true }))
        expect(qsaSpy).toHaveBeenCalledTimes(1)
        expect(status.textContent).toBe(`共 ${paraCount} 处 · 回车定位`)

        // Second search reuses cached targets (no second querySelectorAll)
        input.value = 'alpha-'
        input.dispatchEvent(new Event('input', { bubbles: true }))
        expect(qsaSpy).toHaveBeenCalledTimes(1)
        expect(status.textContent).toBe(`共 ${paraCount} 处 · 回车定位`)

        if (mode === 'css-highlights') {
          expect(container.querySelectorAll('mark.find-hit').length).toBe(0)
          const matchHl = highlightRegistry.get('reading-match')
          expect(matchHl?.ranges.length).toBe(paraCount)
          expect(matchHl?.priority).toBe(0)
        } else {
          expect(container.querySelectorAll('mark.find-hit').length).toBe(paraCount)
        }

        // Enter -> 1 / N
        input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
        expect(status.textContent).toBe(`第 1 / ${paraCount} 处`)

        // Shift+Enter -> wrap to N / N
        input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', shiftKey: true, bubbles: true, cancelable: true }))
        expect(status.textContent).toBe(`第 ${paraCount} / ${paraCount} 处`)

        if (mode === 'css-highlights') {
          const activeHl = highlightRegistry.get('reading-match-active')
          expect(activeHl?.ranges.length).toBe(1)
          expect(activeHl?.priority).toBe(1)
          expect(scrollToSpy).toHaveBeenCalled()
        } else {
          expect(container.querySelectorAll('mark.find-current').length).toBe(1)
          expect(scrollIntoViewSpy).toHaveBeenCalled()
        }

        // Clear restores clean state
        clearBtn.click()
        expect(input.value).toBe('')
        expect(status.textContent).toBe('查找正文、补充内容和显示的时间。')
        if (mode === 'css-highlights') {
          expect(highlightRegistry.size).toBe(0)
        } else {
          expect(container.querySelectorAll('mark').length).toBe(0)
        }
      } finally {
        document.createRange = prevCreateRange
        Element.prototype.scrollIntoView = origScrollIntoView
        vi.stubGlobal('CSS', prevCSS)
        vi.stubGlobal('Highlight', prevHighlight)
        vi.stubGlobal('StaticRange', prevStaticRange)
        container.remove()
      }
    },
  )
})

// ============================================================================
// 2. SpeakerReadingDialog: Virtualization (5,000 lines), Deferred Search, Fallback
// ============================================================================
describe('50WH R7-2: SpeakerReadingDialog virtualization & deferred search', () => {
  it('keeps selected named paragraphs mounted while scrolling without rendering unrelated rows', () => {
    render(<SpeakerReadingDialog doc={buildSyntheticNamedDoc(500)} startAt={0} close={vi.fn()} unavailable={vi.fn()} />)
    const region = screen.getByRole('region', { name: '实名稿正文' })
    const selected = document.getSelection()!
    const range = document.createRange()
    range.setStart(region.querySelector('[data-reading-line="2"]')!.firstChild!, 1)
    range.setEnd(region.querySelector('[data-reading-line="3"]')!.firstChild!, 4)
    selected.addRange(range)
    fireEvent(document, new Event('selectionchange'))
    const text = selected.toString()
    expect(text).toContain('段原话内容')
    fireEvent.scroll(region, { target: { scrollTop: 88 * 470 } })
    expect(region.querySelector('[data-reading-line="471"]')).toBeInTheDocument()
    expect(selected.toString()).toBe(text)
    expect(region.querySelectorAll('[data-reading-line]').length).toBeLessThan(80)
    selected.removeAllRanges()
    fireEvent(document, new Event('selectionchange'))
    expect(region.querySelector('[data-reading-line="2"]')).toBeNull()
  })

  it('virtualizes 5,000 paragraphs (<80 DOM rows), keeps scroller padding-free, jumps across 5,000 lines, and restores scrollTop', () => {
    const doc = buildSyntheticNamedDoc(5000)
    const onClose = vi.fn()
    render(<SpeakerReadingDialog doc={doc} startAt={0} close={onClose} unavailable={vi.fn()} />)

    const region = screen.getByRole('region', { name: '实名稿正文' })
    const mountedParas = region.querySelectorAll('p[data-reading-line]')
    expect(mountedParas.length).toBeGreaterThan(0)
    expect(mountedParas.length).toBeLessThan(80)

    // Scroll container itself must NEVER receive virtual paddingTop/paddingBottom
    expect(region.style.paddingTop).toBe('')
    expect(region.style.paddingBottom).toBe('')

    // Save non-zero scroll position, search for marker at paragraph 5,000, then clear
    region.scrollTop = 140
    const search = screen.getByRole('searchbox', { name: '在实名稿内查找' })
    fireEvent.change(search, { target: { value: '预算120万元' } })
    expect(screen.getByRole('status')).toHaveTextContent('第 1 / 199 段')

    // Shift+Enter wraps to last matching paragraph (~4975) and mounts [data-active]
    fireEvent.keyDown(search, { key: 'Enter', shiftKey: true })
    expect(screen.getByRole('status')).toHaveTextContent('第 199 / 199 段')
    const activeEl = region.querySelector('[data-active]')
    expect(activeEl).not.toBeNull()
    expect(activeEl?.getAttribute('data-reading-line')).toBe('4975')

    // Search specifically for paragraph 5,000 tail marker
    fireEvent.change(search, { target: { value: '终审标记9999' } })
    expect(screen.getByRole('status')).toHaveTextContent('第 1 / 1 段')
    expect(region.querySelector('[data-reading-line="5000"][data-active]')).not.toBeNull()

    // Clear restores saved scroll position
    fireEvent.change(search, { target: { value: '' } })
    expect(region.scrollTop).toBe(140)

    // Close passes current scroll offset back to caller
    fireEvent.click(screen.getByRole('button', { name: '关闭实名稿' }))
    expect(onClose).toHaveBeenCalledWith(140)
  })

  it('restores a measured paragraph when earlier rows change height between opens', () => {
    const doc = buildSyntheticNamedDoc(500)
    const close = vi.fn()
    const first = render(<SpeakerReadingDialog doc={doc} startAt={0} close={close} unavailable={vi.fn()} />)
    const region = screen.getByRole('region', { name: '实名稿正文' })
    fireEvent.scroll(region, { target: { scrollTop: 88 * 250 } })
    const line = region.querySelector<HTMLElement>('[data-reading-line="251"]')!
    vi.spyOn(region, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 100, 600, 500))
    vi.spyOn(line, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 77, 600, 120))
    fireEvent.click(screen.getByRole('button', { name: '关闭实名稿' }))
    expect(close).toHaveBeenCalledWith(88 * 250, { ordinal: 251, top: -23 })
    first.unmount()

    // Fresh estimates put the saved pixel at another paragraph. Locate by
    // ordinal before refining from the real, newly measured line height.
    const anchor = close.mock.calls[0][1]
    const original = HTMLElement.prototype.getBoundingClientRect
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      if (this.dataset.readingLine === '251') return new DOMRect(0, 12, 600, 120)
      return original.call(this)
    })
    render(<SpeakerReadingDialog doc={doc} startAt={88 * 330} startAnchor={anchor} close={close} unavailable={vi.fn()} />)
    const reopened = screen.getByRole('region', { name: '实名稿正文' })
    expect(reopened.querySelector('[data-reading-line="251"]')).not.toBeNull()
    expect(reopened.scrollTop).toBe(88 * 250 + 35)
    fireEvent.scroll(reopened, { target: { scrollTop: 88 * 420 } })
    expect(reopened.querySelector('[data-reading-line="421"]')).not.toBeNull()
  })

  it('falls back to full render when scroll container is non-scrollable (overflow-y: visible)', () => {
    const doc = buildSyntheticNamedDoc(120)
    const origGetComputedStyle = window.getComputedStyle
    vi.spyOn(window, 'getComputedStyle').mockImplementation((el: Element) => {
      const style = origGetComputedStyle(el)
      if (el.getAttribute('role') === 'region') {
        return new Proxy(style, {
          get(target, prop) {
            if (prop === 'overflowY') return 'visible'
            const val = Reflect.get(target, prop)
            return typeof val === 'function' ? val.bind(target) : val
          },
        })
      }
      return style
    })

    render(<SpeakerReadingDialog doc={doc} startAt={0} close={vi.fn()} unavailable={vi.fn()} />)
    const region = screen.getByRole('region', { name: '实名稿正文' })
    expect(region.querySelectorAll('p[data-reading-line]').length).toBe(120)
  })

  it('keeps [data-active] mounted under variable-height non-zero getBoundingClientRect and refines via rAF with cancelAnimationFrame cleanup', () => {
    const doc = buildSyntheticNamedDoc(5000)
    const rafQueue = new Map<number, FrameRequestCallback>()
    let nextRafId = 1
    const cancelSpy = vi.fn((id: number) => {
      rafQueue.delete(id)
    })
    vi.stubGlobal(
      'requestAnimationFrame',
      vi.fn((cb: FrameRequestCallback) => {
        const id = nextRafId++
        rafQueue.set(id, cb)
        return id
      }),
    )
    vi.stubGlobal('cancelAnimationFrame', cancelSpy)

    const origGetRect = Element.prototype.getBoundingClientRect
    const origScrollIntoView = Element.prototype.scrollIntoView
    const scrollIntoViewSpy = vi.fn()
    Element.prototype.scrollIntoView = scrollIntoViewSpy
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
      if (this.getAttribute('role') === 'region') {
        return { top: 0, bottom: 600, height: 600, width: 720, left: 0, right: 720, x: 0, y: 0, toJSON: () => ({}) } as DOMRect
      }
      if (this.hasAttribute('data-reading-line')) {
        // Simulate real browser unmeasured multi-line variable height pushing target 900px below viewport top
        return { top: 900, bottom: 1040, height: 140, width: 680, left: 20, right: 700, x: 20, y: 900, toJSON: () => ({}) } as DOMRect
      }
      return origGetRect.call(this)
    })

    try {
      const { unmount } = render(
        <SpeakerReadingDialog doc={doc} startAt={0} close={vi.fn()} unavailable={vi.fn()} />,
      )
      const region = screen.getByRole('region', { name: '实名稿正文' })
      const search = screen.getByRole('searchbox', { name: '在实名稿内查找' })

      fireEvent.change(search, { target: { value: '预算120万元' } })
      fireEvent.keyDown(search, { key: 'Enter', shiftKey: true })
      expect(screen.getByRole('status')).toHaveTextContent('第 199 / 199 段')

      // Immediately after Phase 1 commit: MUST NOT synchronously scroll off estimates and unmount [data-active]!
      expect(region.querySelector('[data-reading-line="4975"][data-active="true"]')).not.toBeNull()
      expect(scrollIntoViewSpy).not.toHaveBeenCalled()

      // Flush both rAF ticks for Phase 2 refinement after ResizeObserver settles
      act(() => {
        const firstBatch = [...rafQueue.entries()]
        rafQueue.clear()
        for (const [, cb] of firstBatch) cb(16)
      })
      act(() => {
        const secondBatch = [...rafQueue.entries()]
        rafQueue.clear()
        for (const [, cb] of secondBatch) cb(32)
      })

      expect(region.querySelector('[data-reading-line="4975"][data-active="true"]')).not.toBeNull()
      expect(scrollIntoViewSpy).toHaveBeenCalledWith({ behavior: 'auto', block: 'center' })

      // Jump to paragraph 5,000, then unmount mid-flight to verify cancelAnimationFrame cleanup
      scrollIntoViewSpy.mockClear()
      fireEvent.change(search, { target: { value: '终审标记9999' } })
      expect(region.querySelector('[data-reading-line="5000"][data-active="true"]')).not.toBeNull()
      expect(rafQueue.size).toBeGreaterThan(0)

      unmount()
      expect(cancelSpy).toHaveBeenCalled()
      expect(rafQueue.size).toBe(0)
    } finally {
      Element.prototype.scrollIntoView = origScrollIntoView
    }
  })

  it('preserves origin scroll restoration on clear and gates jump()/Enter/buttons while useDeferredValue lags', () => {
    const doc = buildSyntheticNamedDoc(5000)
    const onClose = vi.fn()
    const onUnavailable = vi.fn()
    const { rerender } = render(
      <SpeakerReadingDialog doc={doc} startAt={0} close={onClose} unavailable={onUnavailable} />,
    )

    const region = screen.getByRole('region', { name: '实名稿正文' })
    const search = screen.getByRole('searchbox', { name: '在实名稿内查找' })
    region.scrollTop = 140

    // Jump to 2nd hit (index=1, ordinal=50)
    fireEvent.change(search, { target: { value: '预算120万元' } })
    expect(screen.getByRole('status')).toHaveTextContent('第 1 / 199 段')
    fireEvent.keyDown(search, { key: 'Enter' })
    expect(screen.getByRole('status')).toHaveTextContent('第 2 / 199 段')
    expect(region.scrollTop).toBeGreaterThan(140)

    // 1. Simulate deferred lag while typing a new query -> searchPending must gate Enter & prev/next buttons
    deferredLag.hold = true
    deferredLag.heldValue = '预算120万元'
    fireEvent.change(search, { target: { value: '预算120' } })
    expect(screen.getByRole('status')).toHaveTextContent('正在查找…')
    expect(screen.getByRole('button', { name: '上一段' })).toBeDisabled()
    expect(screen.getByRole('button', { name: '下一段' })).toBeDisabled()
    expect(region.querySelector('[data-active]')).toBeNull()

    // Pressing Enter while pending MUST NOT advance index against stale hits
    fireEvent.keyDown(search, { key: 'Enter' })
    fireEvent.keyDown(search, { key: 'Enter' })

    // Release deferred lag WITHOUT calling change() (so index is NOT reset by change()) -> must still be 1 / 199!
    deferredLag.hold = false
    rerender(<SpeakerReadingDialog doc={doc} startAt={0} close={onClose} unavailable={onUnavailable} />)
    expect(screen.getByRole('status')).toHaveTextContent('第 1 / 199 段')
    expect(screen.getByRole('button', { name: '上一段' })).toBeEnabled()
    expect(screen.getByRole('button', { name: '下一段' })).toBeEnabled()

    // Move to index=1 again so clearing resets index 1 -> 0 while deferredValue still lags behind
    fireEvent.keyDown(search, { key: 'Enter' })
    expect(screen.getByRole('status')).toHaveTextContent('第 2 / 199 段')

    // 2. Simulate deferred lag during clear: urgent render sees words==='' while deferredWords==='预算120'
    deferredLag.hold = true
    deferredLag.heldValue = '预算120'
    fireEvent.change(search, { target: { value: '' } })

    // Synchronous urgent render must NOT emit a stale locateKey that overwrites origin.current (140)
    expect(region.scrollTop).toBe(140)
    expect(region.querySelector('[data-active]')).toBeNull()

    // Once deferred value catches up via rerender, scrollTop remains preserved at 140
    deferredLag.hold = false
    rerender(<SpeakerReadingDialog doc={doc} startAt={0} close={onClose} unavailable={onUnavailable} />)
    expect(region.scrollTop).toBe(140)
  })
})

// ============================================================================
// 3. MinutesWorkspace & /claim-audit ETag 304 vs Explicit Refresh / Mutation
// ============================================================================
describe('50WH R7-3: In-memory ETag 304 on /minutes?section=... and /claim-audit', () => {
  const focusPage = {
    enabled: true,
    complete: true,
    revision: 2,
    run: 'r2',
    section: 'focus',
    state: 'complete',
    total: 1,
    coverage: {},
    next_cursor: 'bind:50',
    items: [
      {
        id: 'f1',
        kind: 'decision',
        text: '合成重点结论一。',
        fields: {},
        roles: {},
        status: 'decided',
        source_refs: [],
      },
    ],
  }

  it('activates If-None-Match + 304 on repeat cursorless /minutes reads while keeping cursor and explicit refresh fresh', async () => {
    const calls: Array<{ url: string; inm: string | null; cache?: RequestCache; cc: string | null }> = []
    let failOnce = false

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input)
        const headers = (init?.headers ?? {}) as Record<string, string>
        const inm = headers['If-None-Match'] ?? null
        calls.push({ url, inm, cache: init?.cache, cc: headers['Cache-Control'] ?? null })

        if (url.includes('cursor=')) {
          return Response.json({
            ...focusPage,
            next_cursor: null,
            items: [{ ...focusPage.items[0], id: 'f2', text: '分页第二条合成结论。' }],
          })
        }
        if (url.includes('section=actions')) {
          return Response.json(
            { ...focusPage, section: 'actions', next_cursor: null, items: [{ ...focusPage.items[0], id: 'a1', text: '合成行动项。' }] },
            { headers: { ETag: '"min:actions:v1"' } },
          )
        }
        if (failOnce) {
          failOnce = false
          return new Response(JSON.stringify({ error: '模拟临时网络错误' }), { status: 500 })
        }
        if (inm === '"min:focus:v1"') {
          return new Response(null, { status: 304, headers: { ETag: '"min:focus:v1"' } })
        }
        return Response.json(focusPage, { headers: { ETag: '"min:focus:v1"' } })
      }),
    )

    const api = createApiClient({ getToken: () => 'synth-token', getAuthGeneration: () => 1 }) as unknown as LocalApi
    render(<MinutesWorkspace api={api} meetingId="m-etag" onLocate={vi.fn()} native={false} />)

    // 1. Initial load caches ETag with strict no-store disk privacy
    expect(await screen.findByText('合成重点结论一。')).toBeInTheDocument()
    expect(calls[0].cache).toBe('no-store')
    expect(calls[0].cc).toBe('no-store')
    expect(calls[0].inm).toBeNull()

    // 2. Cursor pagination keeps fresh: true (no If-None-Match)
    fireEvent.click(screen.getByRole('button', { name: /加载更多/ }))
    expect(await screen.findByText('分页第二条合成结论。')).toBeInTheDocument()
    expect(calls.find((c) => c.url.includes('cursor='))?.inm).toBeNull()

    // 3. Switch focus -> actions -> focus: second cursorless focus MUST send If-None-Match and get 304!
    fireEvent.click(screen.getByRole('button', { name: '全部工作' }))
    expect(await screen.findByText('合成行动项。')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '全场重点' }))
    expect(await screen.findByText('合成重点结论一。')).toBeInTheDocument()
    const focusCalls = calls.filter((c) => c.url.includes('section=focus') && !c.url.includes('cursor='))
    expect(focusCalls).toHaveLength(2)
    expect(focusCalls[1].inm).toBe('"min:focus:v1"')
    expect(focusCalls[1].cache).toBe('no-store')

    // 4. Error + explicit user click on "刷新纪要" MUST bypass in-memory ETag (fresh: true, no If-None-Match)
    failOnce = true
    fireEvent.click(screen.getByRole('button', { name: '全部工作' }))
    await screen.findByText('合成行动项。')
    fireEvent.click(screen.getByRole('button', { name: '全场重点' }))
    expect(await screen.findByText('模拟临时网络错误')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '刷新纪要' }))
    expect(await screen.findByText('合成重点结论一。')).toBeInTheDocument()
    const explicitRefreshCall = calls[calls.length - 1]
    expect(explicitRefreshCall.url).toContain('section=focus')
    expect(explicitRefreshCall.inm).toBeNull()
  })

  it('activates in-memory ETag 304 on /claim-audit with no-store disk privacy, and forces fresh on explicit retry', async () => {
    window.sessionStorage.setItem('wb_access', 'synth-token')
    window.history.replaceState(null, '', '#meeting/m-ca?view=summary')

    const auditCalls: Array<{ inm: string | null; cache?: RequestCache; cc: string | null }> = []
    let failAuditOnce = false
    const meeting = {
      id: 'm-ca',
      title: '合成审校会议',
      state: 'ended',
      data_scope: 'synthetic',
      input_kind: 'live',
      permissions: { model: true, search: true, auto_search: false },
      summary: { state: 'completed', generation: 1 },
      claim_audit: {
        state: 'completed',
        generation: 1,
        doc_generation: 1,
        basis_stale: false,
        p0_count: 1,
        p1_count: 0,
        unresolved_p0_count: 1,
        updated_at: 1798000000,
      },
    }
    const auditDoc = {
      meeting_id: 'm-ca',
      state: 'completed',
      generation: 1,
      doc_generation: 1,
      run_generation: 1,
      basis_stale: false,
      p0_count: 1,
      p1_count: 0,
      unresolved_p0_count: 1,
      items: [
        {
          id: 'ca-1',
          tier: 'P0',
          route: 'internal',
          disposition: 'open',
          origins: ['open_claims'],
          title: '合成风险条目一',
          impact: '合成影响',
          needed_evidence: '合成材料',
          source_refs: [],
        },
      ],
    }

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input)
        const headers = (init?.headers ?? {}) as Record<string, string>
        if (url.endsWith('/home')) {
          return Response.json({ member: { role: 'owner' }, meetings: [meeting], materials: [] })
        }
        if (url.includes('/snapshot')) {
          return Response.json({ meeting, capabilities: { model_enabled: true }, segments: [], documents: [], questions: [], activity: [] })
        }
        if (url.includes('/files/summary')) {
          return Response.json({ content: '## 合成纪要' })
        }
        if (url.includes('/claim-audit')) {
          const inm = headers['If-None-Match'] ?? null
          auditCalls.push({ inm, cache: init?.cache, cc: headers['Cache-Control'] ?? null })
          if (failAuditOnce) {
            failAuditOnce = false
            return new Response(JSON.stringify({ error: '审校临时不可用' }), { status: 500 })
          }
          if (inm === '"audit:m-ca:v1"') {
            return new Response(null, { status: 304, headers: { ETag: '"audit:m-ca:v1"' } })
          }
          return Response.json(auditDoc, { headers: { ETag: '"audit:m-ca:v1"' } })
        }
        return Response.json({})
      }),
    )

    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: /深度核对 · 风险审校/ }))
    expect(await screen.findByText('合成风险条目一')).toBeInTheDocument()
    expect(auditCalls[0]).toEqual({ inm: null, cache: 'no-store', cc: 'no-store' })

    // Collapse and re-expand -> repeat GET /claim-audit sends If-None-Match and honors 304!
    fireEvent.click(screen.getByRole('button', { name: /深度核对 · 风险审校/ }))
    fireEvent.click(screen.getByRole('button', { name: /深度核对 · 风险审校/ }))
    await waitFor(() => expect(auditCalls.length).toBeGreaterThanOrEqual(2))
    expect(auditCalls[1]).toEqual({ inm: '"audit:m-ca:v1"', cache: 'no-store', cc: 'no-store' })
    expect(screen.getByText('合成风险条目一')).toBeInTheDocument()

    // Error + explicit retry button forces fresh: true (no If-None-Match)
    failAuditOnce = true
    fireEvent.click(screen.getByRole('button', { name: /深度核对 · 风险审校/ }))
    fireEvent.click(screen.getByRole('button', { name: /深度核对 · 风险审校/ }))
    expect(await screen.findByText(/审校临时不可用/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '重试读取' }))
    expect(await screen.findByText('合成风险条目一')).toBeInTheDocument()
    expect(auditCalls[auditCalls.length - 1].inm).toBeNull()
  })
})

// ============================================================================
// 4. Adversarial State-Machine Matrix: Auth-Gated Parallel Deep-Link Boot Prefetch
// ============================================================================
describe('50WH R7-4: Auth-gated parallel deep-link boot prefetch adversarial matrix', () => {
  const makeEndedMeeting = (id: string, title: string) => ({
    id,
    title,
    state: 'ended',
    data_scope: 'synthetic',
    input_kind: 'live',
    permissions: { model: true, search: true, auto_search: false },
    summary: { state: 'completed', generation: 1, minutes_v2_revision: 2 },
    base_files: { summary: { state: 'saved', path: '03-会议纪要.md' } },
  })

  it.each([
    { scenario: 'unlocked_summary_success', role: 'owner', homeStatus: 200, navigateDuringHome: null, expectAdopted: true, expectMinutesAborted: false },
    { scenario: 'locked_401_aborts_all', role: 'owner', homeStatus: 401, navigateDuringHome: null, expectAdopted: false, expectMinutesAborted: true },
    { scenario: 'home_503_network_failure_aborts_all', role: 'owner', homeStatus: 503, navigateDuringHome: null, expectAdopted: false, expectMinutesAborted: true },
    { scenario: 'rapid_route_switch_mid_flight', role: 'owner', homeStatus: 200, navigateDuringHome: '#meeting/m-other?view=transcript', expectAdopted: false, expectMinutesAborted: true },
    { scenario: 'non_owner_aborts_minutes_only', role: 'member', homeStatus: 200, navigateDuringHome: null, expectAdopted: true, expectMinutesAborted: true },
  ] as const)(
    'handles $scenario without duplicate requests, stale adoption, or unhandled rejections',
    async ({ role, homeStatus, navigateDuringHome, expectAdopted, expectMinutesAborted }) => {
      window.sessionStorage.setItem('wb_access', 'synth-token')
      window.history.replaceState(null, '', '#meeting/m-boot?view=summary')

      const homeDef = deferred<Response>()
      const snapDef = deferred<Response>()
      const minDef = deferred<Response>()
      const sumDef = deferred<Response>()

      const signals: Record<string, AbortSignal | undefined> = {}
      const counts: Record<string, number> = { home: 0, snap: 0, min: 0, sum: 0, otherSnap: 0 }

      const trackAbort = (key: string, sig: AbortSignal | null | undefined, def: ReturnType<typeof deferred<Response>>) => {
        signals[key] = sig ?? undefined
        return new Promise<Response>((resolve, reject) => {
          sig?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
          def.promise.then(resolve, reject)
        })
      }

      vi.stubGlobal(
        'fetch',
        vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
          const url = String(input)
          if (url.endsWith('/home')) {
            counts.home += 1
            return homeDef.promise
          }
          if (url.includes('/meetings/m-boot/snapshot')) {
            counts.snap += 1
            return trackAbort('snap', init?.signal, snapDef)
          }
          if (url.includes('/meetings/m-boot/minutes?section=focus')) {
            counts.min += 1
            return trackAbort('min', init?.signal, minDef)
          }
          if (url.includes('/meetings/m-boot/files/summary')) {
            counts.sum += 1
            return trackAbort('sum', init?.signal, sumDef)
          }
          if (url.includes('/meetings/m-other/snapshot')) {
            counts.otherSnap += 1
            return Promise.resolve(
              Response.json({
                meeting: makeEndedMeeting('m-other', '切换后的乙会议'),
                capabilities: { minutes_v2: true },
                segments: [],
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

      // BEFORE /home resolves, all 4 requests MUST already be launched in parallel!
      await waitFor(() => {
        expect(counts.home).toBe(1)
        expect(counts.snap).toBe(1)
        expect(counts.min).toBe(1)
        expect(counts.sum).toBe(1)
      })

      if (navigateDuringHome) {
        await act(async () => {
          window.history.replaceState(null, '', navigateDuringHome)
          fireEvent(window, new HashChangeEvent('hashchange'))
        })
        expect(signals.snap?.aborted).toBe(true)
        expect(signals.min?.aborted).toBe(true)
        expect(signals.sum?.aborted).toBe(true)
      }

      // Resolve /home according to scenario
      await act(async () => {
        if (homeStatus === 200) {
          homeDef.resolve(
            Response.json({
              member: { id: 'u1', role },
              capabilities: { minutes_v2: true },
              meetings: [makeEndedMeeting('m-boot', '首屏直达合成会'), makeEndedMeeting('m-other', '切换后的乙会议')],
              materials: [],
            }),
          )
        } else {
          homeDef.resolve(new Response(JSON.stringify({ error: `HTTP ${homeStatus}` }), { status: homeStatus }))
        }
      })

      if (!expectAdopted) {
        await waitFor(() => {
          expect(signals.snap?.aborted).toBe(true)
          expect(signals.min?.aborted).toBe(true)
          expect(signals.sum?.aborted).toBe(true)
        })
        expect(screen.queryByRole('heading', { name: '首屏直达合成会' })).toBeNull()
        expect(screen.queryByText('预取重点内容')).toBeNull()
        if (navigateDuringHome) {
          expect(await screen.findByRole('heading', { name: '切换后的乙会议' })).toBeInTheDocument()
        } else {
          expect(await screen.findByLabelText('工作区访问码')).toBeInTheDocument()
        }
        return
      }

      // Settle prefetched snapshot, minutes, summary
      await act(async () => {
        snapDef.resolve(
          Response.json({
            meeting: makeEndedMeeting('m-boot', '首屏直达合成会'),
            capabilities: { minutes_v2: true },
            segments: [],
            documents: [],
            questions: [],
            activity: [],
          }),
        )
        if (!expectMinutesAborted) {
          minDef.resolve(
            Response.json({
              enabled: true,
              complete: true,
              revision: 2,
              run: 'r2',
              section: 'focus',
              state: 'complete',
              total: 1,
              coverage: {},
              next_cursor: null,
              items: [{ id: 'f-pre', kind: 'decision', text: '预取重点内容', fields: {}, roles: {}, status: 'decided', source_refs: [] }],
            }),
          )
        }
        sumDef.resolve(Response.json({ content: '## 预取纪要正文\n- 并行到达' }))
      })

      expect(await screen.findByRole('heading', { name: '首屏直达合成会' })).toBeInTheDocument()
      expect(await screen.findByText('并行到达')).toBeInTheDocument()

      if (expectMinutesAborted) {
        expect(signals.min?.aborted).toBe(true)
        expect(screen.queryByText('预取重点内容')).toBeNull()
      } else {
        expect(await screen.findByText('预取重点内容')).toBeInTheDocument()
      }

      // Zero duplicate fetches! Each adopted endpoint was called strictly ONCE.
      expect(counts.snap).toBe(1)
      expect(counts.min).toBe(1)
      expect(counts.sum).toBe(1)
    },
  )

  it('aborts in-flight boot prefetches on unmount and loads lazy non-initial routes cleanly', async () => {
    window.sessionStorage.setItem('wb_access', 'synth-token')
    window.history.replaceState(null, '', '#meeting/m-unmount?view=summary')

    const prefetchSignals: AbortSignal[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input)
        if (
          init?.signal &&
          (url.includes('/snapshot') || url.includes('/minutes?section=focus') || url.includes('/files/summary'))
        ) {
          prefetchSignals.push(init.signal)
        }
        return new Promise<Response>(() => {})
      }),
    )

    const { unmount } = render(<App />)
    await waitFor(() => expect(prefetchSignals.length).toBe(3))
    unmount()
    expect(prefetchSignals.every((s) => s.aborted)).toBe(true)

    // Verify lazy-loaded non-initial route (#guide) resolves cleanly
    window.history.replaceState(null, '', '#guide')
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/home')) {
          return Response.json({ member: { role: 'owner' }, meetings: [], materials: [] })
        }
        return Response.json({})
      }),
    )
    render(<App />)
    expect(await screen.findByRole('heading', { name: '让会议中的问题，有据可查' })).toBeInTheDocument()
  })

  it('recovers cleanly after 503 network error via manual login and rejects stale authGen prefetch', async () => {
    window.sessionStorage.setItem('wb_access', 'old-token')
    window.history.replaceState(null, '', '#meeting/m-rec?view=summary')

    const oldSnap = deferred<Response>()
    let oldSnapSignal: AbortSignal | undefined
    let phase: 'fail' | 'ok' = 'fail'
    const authHeaders: string[] = []

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input)
        const auth = ((init?.headers ?? {}) as Record<string, string>).Authorization || ''
        if (url.endsWith('/home')) {
          authHeaders.push(auth)
          if (phase === 'fail') {
            return Promise.resolve(new Response(JSON.stringify({ error: '服务暂时不可用' }), { status: 503 }))
          }
          return Promise.resolve(
            Response.json({
              member: { id: 'u1', role: 'owner' },
              capabilities: { minutes_v2: true },
              meetings: [makeEndedMeeting('m-rec', '恢复后会议')],
              materials: [],
            }),
          )
        }
        if (url.includes('/meetings/m-rec/snapshot')) {
          if (auth === 'Bearer old-token') {
            oldSnapSignal = init?.signal ?? undefined
            return oldSnap.promise
          }
          return Promise.resolve(
            Response.json({
              meeting: makeEndedMeeting('m-rec', '恢复后会议'),
              capabilities: { minutes_v2: true },
              segments: [],
              documents: [],
              questions: [],
              activity: [],
            }),
          )
        }
        if (url.includes('/meetings/m-rec/minutes?section=focus')) {
          return Promise.resolve(
            Response.json({
              enabled: true, complete: true, revision: 1, run: 'r1', section: 'focus',
              state: 'complete', total: 0, coverage: {}, next_cursor: null, items: [],
            }),
          )
        }
        if (url.includes('/meetings/m-rec/files/summary')) {
          return Promise.resolve(Response.json({ content: '## 恢复纪要' }))
        }
        return Promise.resolve(Response.json({}))
      }),
    )

    render(<App />)
    const codeInput = await screen.findByLabelText('工作区访问码')
    expect(oldSnapSignal?.aborted).toBe(true)

    // Re-authenticate with new token (bumps authGenRef); late resolution of old snapshot must be ignored!
    phase = 'ok'
    fireEvent.change(codeInput, { target: { value: 'fresh-token' } })
    fireEvent.submit(codeInput.closest('form')!)
    await act(async () => {
      oldSnap.resolve(
        Response.json({
          meeting: makeEndedMeeting('m-rec', '旧代过期会议标题'),
          segments: [],
          documents: [],
          questions: [],
        }),
      )
    })

    expect(await screen.findByRole('heading', { name: '恢复后会议' })).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: '旧代过期会议标题' })).toBeNull()
    expect(authHeaders).toEqual(['Bearer old-token', 'Bearer fresh-token'])
  })

  it.each(['hash', 'click'])('ignores AbortError on %s tab switch mid-summary-prefetch and reloads cleanly on return', async (navigation) => {
    window.sessionStorage.setItem('wb_access', 'synth-token')
    window.history.replaceState(null, '', '#meeting/m-tab-abort?view=summary')

    const firstSummaryDef = deferred<Response>()
    let summaryCalls = 0
    let firstSummarySignal: AbortSignal | undefined

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input)
        if (url.endsWith('/home')) {
          return Promise.resolve(
            Response.json({
              member: { id: 'u1', role: 'owner' },
              capabilities: { minutes_v2: true },
              meetings: [makeEndedMeeting('m-tab-abort', '切签中止合成会')],
              materials: [],
            }),
          )
        }
        if (url.includes('/meetings/m-tab-abort/snapshot')) {
          return Promise.resolve(
            Response.json({
              meeting: makeEndedMeeting('m-tab-abort', '切签中止合成会'),
              capabilities: { minutes_v2: true },
              segments: [],
              documents: [],
              questions: [],
              activity: [],
            }),
          )
        }
        if (url.includes('/meetings/m-tab-abort/minutes?section=focus')) {
          return Promise.resolve(
            Response.json({
              enabled: true,
              complete: true,
              revision: 2,
              run: 'r2',
              section: 'focus',
              state: 'complete',
              total: 0,
              coverage: {},
              next_cursor: null,
              items: [],
            }),
          )
        }
        if (url.includes('/meetings/m-tab-abort/files/summary')) {
          summaryCalls += 1
          if (summaryCalls === 1) {
            firstSummarySignal = init?.signal ?? undefined
            if (navigation === 'click') return firstSummaryDef.promise
            return new Promise<Response>((resolve, reject) => {
              init?.signal?.addEventListener('abort', () =>
                reject(new DOMException('Aborted', 'AbortError')),
              )
              firstSummaryDef.promise.then(resolve, reject)
            })
          }
          return Promise.resolve(Response.json({ content: '## 切回后无误加载的纪要' }))
        }
        return Promise.resolve(Response.json({}))
      }),
    )

    render(<App />)
    expect(await screen.findByRole('heading', { name: '切签中止合成会' })).toBeInTheDocument()
    expect(summaryCalls).toBe(1)
    expect(firstSummarySignal?.aborted).toBe(false)

    // Switch away to transcript while loadSummaryMarkdown has adopted the in-flight boot summary prefetch
    await act(async () => {
      if (navigation === 'click') fireEvent.click(screen.getByText(/^实时转写 0$/))
      else {
        window.history.replaceState(null, '', '#meeting/m-tab-abort?view=transcript')
        fireEvent(window, new HashChangeEvent('hashchange'))
      }
    })
    expect(firstSummarySignal?.aborted).toBe(true)

    // Flush microtasks so the AbortError catch runs while on transcript tab
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })

    // Switch back to summary -> MUST NOT show AbortError banner and MUST fetch fresh immediately
    await act(async () => {
      window.history.replaceState(null, '', '#meeting/m-tab-abort?view=summary')
      fireEvent(window, new HashChangeEvent('hashchange'))
    })

    expect(await screen.findByText('切回后无误加载的纪要')).toBeInTheDocument()
    if (navigation === 'click') {
      await act(async () => { firstSummaryDef.resolve(Response.json({ content: '## 已过期的预取纪要' })) })
      expect(screen.queryByText('已过期的预取纪要')).toBeNull()
      expect(screen.getByText('切回后无误加载的纪要')).toBeInTheDocument()
    }
    expect(summaryCalls).toBe(2)
    expect(screen.queryByText(/Aborted|AbortError|读取会议纪要失败/)).toBeNull()
  })

  it.each(['home error', 'deletion'])('discards early prefetched meeting data on %s', async (cause) => {
    window.sessionStorage.setItem('wb_access', 'synth-token')
    window.history.replaceState(null, '', '#meeting/m-gone?view=summary')
    const home = deferred<Response>()
    const meeting = makeEndedMeeting('m-gone', '不应重新出现的已删除会议')
    const response = (body: unknown) => Response.json(body, { headers: { ETag: '"early"' } })
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      if (path.endsWith('/home')) return home.promise
      if (path.endsWith('/snapshot')) {
        return response({ meeting, segments: [], documents: [], questions: [], activity: [], capabilities: { minutes_v2: true } })
      }
      if (path.endsWith('/files/summary')) return response({ content: '## 已失效预取内容' })
      if (path.includes('/minutes?section=')) return response({ enabled: true, items: [], state: 'complete', revision: 2 })
      return Response.json({})
    }))
    render(<App />)
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
    expect(screen.queryByRole('heading', { name: meeting.title })).toBeNull()
    await act(async () => {
      home.resolve(cause === 'home error' ? Response.json({ error: '首页暂不可用' }, { status: 503 }) :
        Response.json({ member: { role: 'owner' }, meetings: [], materials: [], capabilities: { minutes_v2: true },
          deletion_status: [{ id: meeting.id, state: 'deleting', title: '会议正在删除' }] }))
    })
    expect(screen.queryByRole('heading', { name: meeting.title })).toBeNull()
    expect(screen.queryByText('已失效预取内容')).toBeNull()
    expect(getApiEtagCacheStats().entries).toBe(0)
  })

  it('retries adopted summary prefetch immediately if AbortError settles while still on summary tab', async () => {
    window.sessionStorage.setItem('wb_access', 'synth-token')
    window.history.replaceState(null, '', '#meeting/m-bounce?view=summary')

    const firstSummaryDef = deferred<Response>()
    let summaryCalls = 0

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input)
        if (url.endsWith('/home')) {
          return Promise.resolve(
            Response.json({
              member: { id: 'u1', role: 'owner' },
              capabilities: { minutes_v2: true },
              meetings: [makeEndedMeeting('m-bounce', '速切回弹合成会')],
              materials: [],
            }),
          )
        }
        if (url.includes('/meetings/m-bounce/snapshot')) {
          return Promise.resolve(
            Response.json({
              meeting: makeEndedMeeting('m-bounce', '速切回弹合成会'),
              capabilities: { minutes_v2: true },
              segments: [],
              documents: [],
              questions: [],
              activity: [],
            }),
          )
        }
        if (url.includes('/meetings/m-bounce/minutes?section=focus')) {
          return Promise.resolve(
            Response.json({
              enabled: true,
              complete: true,
              revision: 2,
              run: 'r2',
              section: 'focus',
              state: 'complete',
              total: 0,
              coverage: {},
              next_cursor: null,
              items: [],
            }),
          )
        }
        if (url.includes('/meetings/m-bounce/files/summary')) {
          summaryCalls += 1
          if (summaryCalls === 1) {
            return new Promise<Response>((resolve, reject) => {
              init?.signal?.addEventListener('abort', () =>
                reject(new DOMException('Aborted', 'AbortError')),
              )
              firstSummaryDef.promise.then(resolve, reject)
            })
          }
          return Promise.resolve(Response.json({ content: '## 速切自动重试成功的纪要' }))
        }
        return Promise.resolve(Response.json({}))
      }),
    )

    render(<App />)
    expect(await screen.findByRole('heading', { name: '速切回弹合成会' })).toBeInTheDocument()
    expect(summaryCalls).toBe(1)

    // Switch summary -> transcript -> summary synchronously before the AbortError microtask settles
    await act(async () => {
      window.history.replaceState(null, '', '#meeting/m-bounce?view=transcript')
      fireEvent(window, new HashChangeEvent('hashchange'))
      window.history.replaceState(null, '', '#meeting/m-bounce?view=summary')
      fireEvent(window, new HashChangeEvent('hashchange'))
    })

    expect(await screen.findByText('速切自动重试成功的纪要')).toBeInTheDocument()
    expect(summaryCalls).toBe(2)
    expect(screen.queryByText(/Aborted|AbortError|读取会议纪要失败/)).toBeNull()
  })

  it.each(['summary', 'minutes'] as const)(
    'retries adopted %s boot prefetch once on HTTP 401 without suppressUnauthorized to trigger onUnauthorized',
    async (failingEndpoint) => {
      window.sessionStorage.setItem('wb_access', 'expiring-token')
      window.history.replaceState(null, '', `#meeting/m-401-${failingEndpoint}?view=summary`)

      const mid = `m-401-${failingEndpoint}`
      let summaryCalls = 0
      let minutesCalls = 0

      vi.stubGlobal(
        'fetch',
        vi.fn((input: RequestInfo | URL) => {
          const url = String(input)
          if (url.endsWith('/home')) {
            return Promise.resolve(
              Response.json({
                member: { id: 'u1', role: 'owner' },
                capabilities: { minutes_v2: true },
                meetings: [makeEndedMeeting(mid, '凭证失效合成会')],
                materials: [],
              }),
            )
          }
          if (url.includes(`/meetings/${mid}/snapshot`)) {
            return Promise.resolve(
              Response.json({
                meeting: makeEndedMeeting(mid, '凭证失效合成会'),
                capabilities: { minutes_v2: true },
                segments: [],
                documents: [],
                questions: [],
                activity: [],
              }),
            )
          }
          if (url.includes(`/meetings/${mid}/minutes?section=focus`)) {
            minutesCalls += 1
            if (failingEndpoint === 'minutes') {
              return Promise.resolve(
                new Response(JSON.stringify({ error: '访问凭证无效或已过期' }), { status: 401 }),
              )
            }
            return Promise.resolve(
              Response.json({
                enabled: true,
                complete: true,
                revision: 2,
                run: 'r2',
                section: 'focus',
                state: 'complete',
                total: 0,
                coverage: {},
                next_cursor: null,
                items: [],
              }),
            )
          }
          if (url.includes(`/meetings/${mid}/files/summary`)) {
            summaryCalls += 1
            if (failingEndpoint === 'summary') {
              return Promise.resolve(
                new Response(JSON.stringify({ error: '访问凭证无效或已过期' }), { status: 401 }),
              )
            }
            return Promise.resolve(Response.json({ content: '## 正常纪要' }))
          }
          return Promise.resolve(Response.json({}))
        }),
      )

      render(<App />)

      // Adopted prefetch 401 must retry once without suppressUnauthorized and drop to login via onUnauthorized!
      expect(await screen.findByLabelText('工作区访问码')).toBeInTheDocument()
      expect(await screen.findByText('访问码无效或已过期，请重新输入。')).toBeInTheDocument()
      expect(window.sessionStorage.getItem('wb_access')).toBeNull()
      if (failingEndpoint === 'summary') {
        expect(summaryCalls).toBe(2)
      } else {
        expect(minutesCalls).toBe(2)
      }
    },
  )
})
