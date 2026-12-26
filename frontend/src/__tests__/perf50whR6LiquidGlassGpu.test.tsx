import React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, render, waitFor } from '@testing-library/react'

import { drawDom } from '../components/liquid-glass/dom-snapshot'
import { DIALOG_GLASS_OPTICS, POPOVER_GLASS_OPTICS, TOPBAR_GLASS_OPTICS } from '../lib/glassOptics'

interface MockWebGLCounts {
  texImage2D: number
  texSubImage2D: number
  texStorage2D: number
  generateMipmap: number
  drawArrays: number
  bufferSubData: number
  uniformCalls: number
  deleteTexture: number
  fragmentSources: string[]
  lastUniforms: Map<string, number[]>
}

interface MockCanvas2DCounts {
  drawImage: number
  fillRect: number
  getImageData: number
}

function createMockWebGL2(counts: MockWebGLCounts) {
  let nextTexId = 1
  const shaderTypes = new WeakMap<object, number>()
  const uniformNames = new WeakMap<object, string>()
  const gl: Record<string, unknown> = {
    VERTEX_SHADER: 0x8b31,
    FRAGMENT_SHADER: 0x8b30,
    LINK_STATUS: 0x8b82,
    COMPILE_STATUS: 0x8b81,
    ARRAY_BUFFER: 0x8892,
    UNIFORM_BUFFER: 0x8a11,
    STATIC_DRAW: 0x88e4,
    DYNAMIC_DRAW: 0x88e8,
    FLOAT: 0x1406,
    TEXTURE_2D: 0x0de1,
    RGBA: 0x1908,
    RGBA8: 0x8058,
    UNSIGNED_BYTE: 0x1401,
    TEXTURE_WRAP_S: 0x2802,
    TEXTURE_WRAP_T: 0x2803,
    CLAMP_TO_EDGE: 0x812f,
    TEXTURE_MAG_FILTER: 0x2800,
    TEXTURE_MIN_FILTER: 0x2801,
    LINEAR: 0x2601,
    LINEAR_MIPMAP_LINEAR: 0x2703,
    TEXTURE0: 0x84c0,
    TEXTURE1: 0x84c1,
    TEXTURE2: 0x84c2,
    TEXTURE3: 0x84c3,
    UNPACK_FLIP_Y_WEBGL: 0x9240,
    UNPACK_PREMULTIPLY_ALPHA_WEBGL: 0x9241,
    UNPACK_COLORSPACE_CONVERSION_WEBGL: 0x9243,
    NONE: 0,
    BLEND: 0x0be2,
    DEPTH_TEST: 0x0b71,
    SCISSOR_TEST: 0x0c11,
    TRIANGLES: 0x0004,
    FRAMEBUFFER: 0x8d40,
    COLOR_ATTACHMENT0: 0x8ce0,
    FRAMEBUFFER_COMPLETE: 0x8cd5,
    UNIFORM_OFFSET: 0x8a3b,
    UNIFORM_BLOCK_DATA_SIZE: 0x8a40,
    createShader: (type: number) => {
      const s = { type }
      shaderTypes.set(s, type)
      return s
    },
    shaderSource: (shader: object, src: string) => {
      if (shaderTypes.get(shader) === 0x8b30) counts.fragmentSources.push(src)
    },
    compileShader: () => {},
    createProgram: () => ({}),
    attachShader: () => {},
    bindAttribLocation: () => {},
    linkProgram: () => {},
    getProgramParameter: () => true,
    getShaderParameter: () => true,
    getShaderInfoLog: () => '',
    useProgram: () => {},
    createBuffer: () => ({}),
    bindBuffer: () => {},
    bindBufferBase: () => {},
    bufferData: () => {},
    bufferSubData: () => {
      counts.bufferSubData += 1
    },
    getAttribLocation: () => 0,
    enableVertexAttribArray: () => {},
    vertexAttribPointer: () => {},
    getUniformBlockIndex: () => 0,
    uniformBlockBinding: () => {},
    getUniformIndices: (_prog: unknown, names: string[]) => names.map((_, idx) => idx),
    getActiveUniforms: (_prog: unknown, indices: number[]) => indices.map((idx) => idx * 16),
    getActiveUniformBlockParameter: () => 64 * 16,
    getUniformLocation: (_prog: unknown, name: string) => {
      const loc = { name }
      uniformNames.set(loc, name)
      return loc
    },
    uniform1i: () => {},
    uniform1f: (loc: object | null, a: number) => {
      counts.uniformCalls += 1
      if (loc) counts.lastUniforms.set(uniformNames.get(loc) ?? '', [a])
    },
    uniform2f: (loc: object | null, a: number, b: number) => {
      counts.uniformCalls += 1
      if (loc) counts.lastUniforms.set(uniformNames.get(loc) ?? '', [a, b])
    },
    uniform3f: (loc: object | null, a: number, b: number, c: number) => {
      counts.uniformCalls += 1
      if (loc) counts.lastUniforms.set(uniformNames.get(loc) ?? '', [a, b, c])
    },
    uniform4f: (loc: object | null, a: number, b: number, c: number, d: number) => {
      counts.uniformCalls += 1
      if (loc) counts.lastUniforms.set(uniformNames.get(loc) ?? '', [a, b, c, d])
    },
    createTexture: () => ({ id: nextTexId++ }),
    bindTexture: () => {},
    deleteTexture: (tex: unknown) => {
      if (tex) counts.deleteTexture += 1
    },
    texParameteri: () => {},
    texImage2D: () => {
      counts.texImage2D += 1
    },
    texStorage2D: () => {
      counts.texStorage2D += 1
    },
    texSubImage2D: () => {
      counts.texSubImage2D += 1
    },
    generateMipmap: () => {
      counts.generateMipmap += 1
    },
    activeTexture: () => {},
    pixelStorei: () => {},
    viewport: () => {},
    enable: () => {},
    disable: () => {},
    scissor: () => {},
    drawArrays: () => {
      counts.drawArrays += 1
    },
    createFramebuffer: () => ({}),
    bindFramebuffer: () => {},
    framebufferTexture2D: () => {},
    checkFramebufferStatus: () => 0x8cd5,
    invalidateFramebuffer: () => {},
    isContextLost: () => false,
  }
  return gl
}

function createMockCanvas2D(canvas: HTMLCanvasElement, counts: MockCanvas2DCounts) {
  let fillStyle = '#000000'
  const ctx: Record<string, unknown> = {
    canvas,
    globalAlpha: 1,
    globalCompositeOperation: 'source-over',
    imageSmoothingEnabled: true,
    direction: 'ltr',
    textAlign: 'left',
    textBaseline: 'alphabetic',
    lineWidth: 1,
    strokeStyle: '#000000',
    filter: 'none',
    font: '',
    letterSpacing: '0px',
    get fillStyle() {
      return fillStyle
    },
    set fillStyle(v: string) {
      fillStyle = v
    },
    clearRect: () => {},
    fillRect: () => {
      counts.fillRect += 1
    },
    drawImage: () => {
      counts.drawImage += 1
    },
    save: () => {},
    restore: () => {},
    translate: () => {},
    setTransform: () => {},
    getTransform: () => ({ a: 1, b: 0, c: 0, d: 1, e: 0, f: 0 }),
    beginPath: () => {},
    roundRect: () => {},
    rect: () => {},
    moveTo: () => {},
    lineTo: () => {},
    closePath: () => {},
    clip: () => {},
    fill: () => {},
    stroke: () => {},
    setLineDash: () => {},
    fillText: () => {},
    measureText: (txt: string) => ({
      width: txt.length * 7,
      fontBoundingBoxAscent: 11,
      fontBoundingBoxDescent: 3,
    }),
    getImageData: () => {
      counts.getImageData += 1
      return { data: new Uint8ClampedArray([255, 255, 255, 255]) }
    },
    createLinearGradient: () => ({ addColorStop: () => {} }),
    createRadialGradient: () => ({ addColorStop: () => {} }),
  }
  return ctx as unknown as CanvasRenderingContext2D
}

function makePointerEvent(
  type: string,
  props: { pointerType?: string; clientX?: number; clientY?: number; pointerId?: number; button?: number } = {},
) {
  const ev = new Event(type, { bubbles: true, cancelable: true }) as Event & Record<string, unknown>
  ev.pointerType = props.pointerType ?? 'mouse'
  ev.clientX = props.clientX ?? 0
  ev.clientY = props.clientY ?? 0
  ev.pointerId = props.pointerId ?? 1
  ev.button = props.button ?? 0
  return ev
}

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

describe('50WH Round-6 Deep Liquid Glass WebGL2/GPU/Scroll/Dialog Optimizations', () => {
  let glCounts: MockWebGLCounts
  let ctx2dCounts: MockCanvas2DCounts
  let rafQueue: Map<number, FrameRequestCallback>
  let rafSeq: number
  let rafScheduledCount: number
  let origGetContext: typeof HTMLCanvasElement.prototype.getContext
  let origRAF: typeof window.requestAnimationFrame
  let origCAF: typeof window.cancelAnimationFrame
  let origIO: typeof globalThis.IntersectionObserver | undefined

  const flushRaf = (now: number) => {
    const batch = [...rafQueue.entries()]
    rafQueue.clear()
    for (const [, cb] of batch) cb(now)
  }

  beforeEach(() => {
    vi.resetModules()
    glCounts = {
      texImage2D: 0,
      texSubImage2D: 0,
      texStorage2D: 0,
      generateMipmap: 0,
      drawArrays: 0,
      bufferSubData: 0,
      uniformCalls: 0,
      deleteTexture: 0,
      fragmentSources: [],
      lastUniforms: new Map(),
    }
    ctx2dCounts = { drawImage: 0, fillRect: 0, getImageData: 0 }
    rafQueue = new Map()
    rafSeq = 1
    rafScheduledCount = 0

    origGetContext = HTMLCanvasElement.prototype.getContext
    HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, type: string) {
      if (type === 'webgl2') return createMockWebGL2(glCounts) as unknown as WebGL2RenderingContext
      if (type === '2d') return createMockCanvas2D(this, ctx2dCounts)
      return null
    } as typeof HTMLCanvasElement.prototype.getContext

    origRAF = window.requestAnimationFrame
    origCAF = window.cancelAnimationFrame
    window.requestAnimationFrame = ((cb: FrameRequestCallback) => {
      rafScheduledCount += 1
      const id = rafSeq++
      rafQueue.set(id, cb)
      return id
    }) as typeof window.requestAnimationFrame
    window.cancelAnimationFrame = ((id: number) => {
      rafQueue.delete(id)
    }) as typeof window.cancelAnimationFrame

    origIO = globalThis.IntersectionObserver
    globalThis.IntersectionObserver = class {
      private cb: IntersectionObserverCallback
      constructor(cb: IntersectionObserverCallback) {
        this.cb = cb
      }
      observe(target: Element) {
        this.cb([{ target, isIntersecting: true } as IntersectionObserverEntry], this as unknown as IntersectionObserver)
      }
      unobserve() {}
      disconnect() {}
      takeRecords() {
        return []
      }
      readonly root = null
      readonly rootMargin = ''
      readonly thresholds = []
    } as unknown as typeof IntersectionObserver
  })

  afterEach(() => {
    cleanup()
    HTMLCanvasElement.prototype.getContext = origGetContext
    window.requestAnimationFrame = origRAF
    window.cancelAnimationFrame = origCAF
    if (origIO) globalThis.IntersectionObserver = origIO
    else delete (globalThis as Record<string, unknown>).IntersectionObserver
    document.documentElement.className = ''
    document.documentElement.removeAttribute('data-theme')
    document.documentElement.removeAttribute('style')
    document.body.className = ''
    document.body.removeAttribute('data-theme')
    document.body.removeAttribute('style')
    vi.restoreAllMocks()
  })

  // =========================================================================
  // Win 1: Local springs skip 120ms full-DOM drawDom storm; scrollBehind preserves refresh
  // =========================================================================
  it('Win 1 (glass-layer.tsx): local hover/pulse/droplet springs skip 120ms drawDom storm while overlapping scrollBehind still refreshes', async () => {
    const domSnapMod = await import('../components/liquid-glass/dom-snapshot')
    const drawDomSpy = vi.spyOn(domSnapMod, 'drawDom')
    const { GlassLayer } = await import('../components/liquid-glass/glass-layer')

    const scroller = document.createElement('div')
    scroller.getBoundingClientRect = () => makeRect(0, 60, 600, 700)
    document.body.appendChild(scroller)

    let nowMs = 100
    vi.spyOn(performance, 'now').mockImplementation(() => nowMs)

    const { container, rerender, unmount } = render(
      <div data-glass-host="" style={{ width: 200, height: 40 }}>
        <GlassLayer material="clear" tint={0.76} blur={6} droplet="merged" pulse={0} optics={{ mirror: 0 }} />
        <span data-glass-drop="" />
      </div>,
    )
    const host = container.querySelector<HTMLElement>('[data-glass-host]')!
    const canvas = container.querySelector<HTMLCanvasElement>('canvas')!
    Object.defineProperties(host, { offsetWidth: { value: 200, configurable: true }, offsetHeight: { value: 40, configurable: true } })
    host.getBoundingClientRect = () => makeRect(40, 680, 200, 40)
    canvas.getBoundingClientRect = () => makeRect(30, 670, 220, 80)

    // Initial mount snapshot
    flushRaf(nowMs)
    expect(drawDomSpy).toHaveBeenCalledTimes(1)
    drawDomSpy.mockClear()
    const uploadsAfterMount = glCounts.texSubImage2D

    // Trigger local droplet split + pulse spring across 800ms (>6x the 120ms cadence!) over stationary page
    rerender(
      <div data-glass-host="" style={{ width: 200, height: 40 }}>
        <GlassLayer material="clear" tint={0.76} blur={6} droplet="apart" pulse={1} optics={{ mirror: 0 }} />
        <span data-glass-drop="" />
      </div>,
    )
    // Simulate continuous spring frames at 16ms intervals past 600ms (previously triggered drawDom every 120ms!)
    for (let i = 1; i <= 30; i++) {
      nowMs = 100 + i * 25 // up to 850ms
      flushRaf(nowMs)
    }

    // Zero full-DOM re-snapshots and zero backdrop texture uploads while only local springs animated!
    expect(drawDomSpy).toHaveBeenCalledTimes(0)
    expect(glCounts.texSubImage2D).toBe(uploadsAfterMount)

    // Now dispatch an overlapping external scroller scroll BEFORE 120ms cadence and verify scrollBehind forces refresh
    rerender(
      <div data-glass-host="" style={{ width: 200, height: 40 }}>
        <GlassLayer material="clear" tint={0.76} blur={6} droplet="merged" pulse={2} optics={{ mirror: 0 }} />
        <span data-glass-drop="" />
      </div>,
    )
    scroller.dispatchEvent(new Event('scroll', { bubbles: false }))
    nowMs = 1050
    flushRaf(nowMs)
    expect(drawDomSpy).toHaveBeenCalledTimes(1)
    expect(glCounts.texSubImage2D).toBeGreaterThan(uploadsAfterMount)

    // Subsequent overlapping scroll <120ms later sets scrollBehind, retained until >120ms passes during spring!
    drawDomSpy.mockClear()
    nowMs = 1100 // only 50ms after 1050 -> aged=false
    scroller.dispatchEvent(new Event('scroll', { bubbles: false }))
    flushRaf(nowMs)
    expect(drawDomSpy).toHaveBeenCalledTimes(0)

    // Spring continues past 120ms without another scroll event -> retained scrollBehind still refreshes once!
    nowMs = 1220 // 170ms after 1050 -> aged=true
    flushRaf(nowMs)
    expect(drawDomSpy).toHaveBeenCalledTimes(1)

    unmount()
    scroller.remove()
  })

  it.each(['external scroll', 'last short scroll', 'theme variable', 'body theme'])(
    'refreshes a cached toast backdrop after %s even when the host and surface color stay put',
    async (change) => {
      const drawDomSpy = vi.spyOn(await import('../components/liquid-glass/dom-snapshot'), 'drawDom')
      const { GlassLayer } = await import('../components/liquid-glass/glass-layer')
      let now = 100
      vi.spyOn(performance, 'now').mockImplementation(() => now)
      const { container } = render(
        <>
          <div data-scroller="" />
          <div data-glass-host="">
            <GlassLayer material="clear" slack={60} swell={false} optics={{ mirror: 0, frostMix: 1 }} />
          </div>
        </>,
      )
      const host = container.querySelector<HTMLElement>('[data-glass-host]')!
      const box = container.querySelector<HTMLElement>('[data-scroller]')!
      box.getBoundingClientRect = () => makeRect(0, 60, 600, 700)
      Object.defineProperties(host, { offsetWidth: { value: 200 }, offsetHeight: { value: 40 } })
      host.getBoundingClientRect = () => makeRect(40, 680, 200, 40)
      host.querySelector('canvas')!.getBoundingClientRect = () => makeRect(30, 670, 220, 80)
      flushRaf(now)
      expect(drawDomSpy).toHaveBeenCalledTimes(1)
      drawDomSpy.mockClear()
      now = change === 'external scroll' ? 250 : 110
      if (change === 'theme variable') document.documentElement.style.setProperty('--accent-test', '#aabbcc')
      else if (change === 'body theme') document.body.dataset.theme = 'dark'
      else box.dispatchEvent(new Event('scroll'))
      await Promise.resolve()
      flushRaf(now)
      if (change === 'last short scroll') {
        expect(drawDomSpy).toHaveBeenCalledTimes(0)
        now = 300
        await new Promise((resolve) => setTimeout(resolve, 150))
        flushRaf(now)
      }
      expect(drawDomSpy).toHaveBeenCalledTimes(1)
    },
  )

  // =========================================================================
  // Win 2: Cached CSS Pin Rule Discovery + Region BBox Culling + Dynamic Invalidation + SecurityError fallback
  // =========================================================================
  it('Win 2 (dom-snapshot.ts): indexes CSS pin rules (@media/@layer/@supports), culls ordinary viewport rows, invalidates dynamically, and falls back on SecurityError', () => {
    const styleEl = document.createElement('style')
    styleEl.textContent = `
      .r6-plain-sticky { position: sticky; top: 0; }
      @media all { .r6-media-fixed { position: fixed; top: 0; } }
      @supports (display: grid) { .r6-sup-sticky { position: sticky; } }
      @layer utilities { .r6-layer-fixed { position: fixed; bottom: 0; } }
      @media all { @supports (display: grid) { .r6-nested { position: relative; } } }
    `
    document.head.appendChild(styleEl)

    const root = document.createElement('div')
    root.getBoundingClientRect = () => makeRect(0, 0, 1000, 2000)

    const plainSticky = document.createElement('div')
    plainSticky.className = 'r6-plain-sticky'
    plainSticky.getBoundingClientRect = () => makeRect(0, 0, 800, 48)

    const mediaWrapper = document.createElement('div')
    mediaWrapper.getBoundingClientRect = () => makeRect(0, 60, 800, 48)
    const mediaFixed = document.createElement('div')
    mediaFixed.className = 'r6-media-fixed'
    mediaFixed.getBoundingClientRect = () => makeRect(0, 64, 200, 32)
    mediaWrapper.appendChild(mediaFixed)

    const supSticky = document.createElement('div')
    supSticky.className = 'r6-sup-sticky'
    supSticky.getBoundingClientRect = () => makeRect(0, 120, 800, 40)

    const layerFixed = document.createElement('div')
    layerFixed.className = 'r6-layer-fixed'
    layerFixed.getBoundingClientRect = () => makeRect(0, 165, 200, 24)

    // 400 ordinary rows INSIDE the viewport (y: 195..650), OUTSIDE the bottom glass region (y: 680..740)
    const viewportRows: HTMLDivElement[] = []
    for (let i = 0; i < 400; i++) {
      const row = document.createElement('div')
      row.getBoundingClientRect = () => makeRect(0, 195 + (i % 40) * 10, 600, 9)
      const child = document.createElement('span')
      child.textContent = `row-${i}`
      child.getBoundingClientRect = () => makeRect(10, 195 + (i % 40) * 10, 100, 9)
      row.appendChild(child)
      viewportRows.push(row)
    }

    root.append(plainSticky, mediaWrapper, supSticky, layerFixed, ...viewportRows)
    document.body.appendChild(root)

    const canvas = document.createElement('canvas')
    const ctx = createMockCanvas2D(canvas, ctx2dCounts)
    // jsdom parses @media/@supports/@layer into sheet.cssRules (which getCssPinInfo recurses)
    // but omits them from jsdom's own getComputedStyle; mirror real browser computed position here
    // while keeping gcsSpy intact to verify ordinary viewport rows are never style-inspected.
    const origGcs = window.getComputedStyle.bind(window)
    const cssPositions = new Map<Element, string>([
      [mediaFixed, 'fixed'],
      [supSticky, 'sticky'],
      [layerFixed, 'fixed'],
    ])
    const gcsSpy = vi.spyOn(window, 'getComputedStyle').mockImplementation((el: Element) => {
      const st = origGcs(el)
      const pos = cssPositions.get(el)
      if (!pos) return st
      return new Proxy(st, {
        get(target, prop) {
          if (prop === 'position') return pos
          const v = Reflect.get(target, prop)
          return typeof v === 'function' ? v.bind(target) : v
        },
      })
    })
    const region = { left: 0, top: 680, right: 800, bottom: 740 }
    const found = { pinned: [] as Element[], touched: false, loose: false }

    drawDom(ctx, root, { origin: { left: 0, top: 680 }, region, pinnedIn: region, found })

    // Every stylesheet-declared sticky/fixed pin discovered across plain/@media/@supports/@layer!
    expect(found.pinned).toContain(plainSticky)
    expect(found.pinned).toContain(mediaFixed)
    expect(found.pinned).toContain(supSticky)
    expect(found.pinned).toContain(layerFixed)
    // All 400 ordinary viewport rows culled BEFORE getComputedStyle (massive >10x reduction)!
    expect(gcsSpy.mock.calls.length).toBeLessThan(15)
    expect(gcsSpy.mock.calls.some(([el]) => viewportRows.includes(el as HTMLDivElement))).toBe(false)

    // Dynamic stylesheet injection + insertRule invalidates cache immediately
    const lateStyle = document.createElement('style')
    lateStyle.textContent = '.r6-late-sticky { position: sticky; }'
    document.head.appendChild(lateStyle)
    const lateSticky = document.createElement('div')
    lateSticky.className = 'r6-late-sticky'
    lateSticky.getBoundingClientRect = () => makeRect(0, 200, 300, 30)
    root.appendChild(lateSticky)

    const found2 = { pinned: [] as Element[], touched: false, loose: false }
    drawDom(ctx, root, { origin: { left: 0, top: 680 }, region, pinnedIn: region, found: found2 })
    expect(found2.pinned).toContain(lateSticky)

    // insertRule into existing sheet also invalidates cache
    lateStyle.sheet!.insertRule('.r6-inserted-fixed { position: fixed; }', 0)
    const insertedFixed = document.createElement('div')
    insertedFixed.className = 'r6-inserted-fixed'
    insertedFixed.getBoundingClientRect = () => makeRect(0, 240, 200, 30)
    root.appendChild(insertedFixed)

    const found3 = { pinned: [] as Element[], touched: false, loose: false }
    drawDom(ctx, root, { origin: { left: 0, top: 680 }, region, pinnedIn: region, found: found3 })
    expect(found3.pinned).toContain(insertedFixed)

    // Nested grouping rules can change without changing either outer list's length or endpoints.
    const inner = (styleEl.sheet!.cssRules[4] as CSSGroupingRule).cssRules[0] as CSSGroupingRule
    inner.insertRule('.r6-nested-added { position: sticky; }', 0)
    const nestedSticky = document.createElement('div')
    nestedSticky.className = 'r6-nested-added'
    nestedSticky.getBoundingClientRect = () => makeRect(0, 280, 300, 24)
    cssPositions.set(nestedSticky, 'sticky')
    root.appendChild(nestedSticky)
    const foundNested = { pinned: [] as Element[], touched: false, loose: false }
    drawDom(ctx, root, { origin: { left: 0, top: 680 }, region, pinnedIn: region, found: foundNested })
    expect(foundNested.pinned).toContain(nestedSticky)

    // SecurityError on any cross-origin stylesheet automatically falls back to viewport scan
    const unindexedSticky = document.createElement('div')
    unindexedSticky.getBoundingClientRect = () => makeRect(0, 300, 200, 30)
    root.appendChild(unindexedSticky)
    cssPositions.set(unindexedSticky, 'sticky')
    const fakeBlockedSheet = {
      disabled: false,
      get cssRules() {
        throw new DOMException('Cannot access cross-origin stylesheet', 'SecurityError')
      },
    }
    Object.defineProperty(document, 'styleSheets', {
      configurable: true,
      get: () => [fakeBlockedSheet],
    })
    try {
      const foundFallback = { pinned: [] as Element[], touched: false, loose: false }
      drawDom(ctx, root, { origin: { left: 0, top: 680 }, region, pinnedIn: region, found: foundFallback })
      expect(foundFallback.pinned).toContain(unindexedSticky)
    } finally {
      delete (document as unknown as Record<string, unknown>).styleSheets
      root.remove()
      styleEl.remove()
      lateStyle.remove()
    }
  })

  // =========================================================================
  // Win 3: Distant pointermove attenuation, inert/aria-hidden modal skip, cached shown before lens(), Switch runtime scoping
  // =========================================================================
  it('Win 3 (engine.ts & controls/glass/runtime.ts): proximity attenuation (200->320px), inert skip, cached shown check, and Switch scoped scroll + no pointerout wake', async () => {
    const { getGlassEngine } = await import('../components/liquid-glass/engine')
    const engine = getGlassEngine()!

    const bgSection = document.createElement('section')
    const hostBtn = document.createElement('div')
    const canvasBtn = document.createElement('canvas')
    hostBtn.appendChild(canvasBtn)
    bgSection.appendChild(hostBtn)
    document.body.appendChild(bgSection)

    let lensCalls = 0
    const btnView = {
      canvas: canvasBtn,
      ctx: canvasBtn.getContext('2d')!,
      dirty: true,
      visible: true,
      button: true,
      step: () => false,
      lens: () => {
        lensCalls += 1
        return {
          left: 0, top: 0, width: 120, height: 40, unit: 0.5, cx: 60, cy: 20, hx: 50, hy: 16,
          radius: 20, bodyX: 0, bevel: 40, shadow: 0.1, shadowSoftness: 34, shadowOffset: 22, strength: 1,
          color: [1, 1, 1] as [number, number, number], surface: [1, 1, 1] as [number, number, number],
          edgeClear: 0.2, cursorLight: true, pointerLight: false, screenX: 200, screenY: 30,
        }
      },
      lost: () => {},
    }

    engine.add(btnView)
    flushRaf(100)
    expect(lensCalls).toBe(1)

    // 3a. Near pointer (<200px edge distance) ramps full specular light (uLightMix -> 1)
    for (let i = 0; i < 40; i++) {
      window.dispatchEvent(makePointerEvent('pointermove', { clientX: 200, clientY: 120 }))
      flushRaf(116 + i * 32)
    }
    expect(glCounts.lastUniforms.get('uLightMix')?.[0]).toBeCloseTo(1, 2)

    // 3b. Smooth ramp in 200px..320px band (hy=16 -> bottom edge y=46 -> y=306 is 260px edge distance, midpoint = 0.5!)
    window.dispatchEvent(makePointerEvent('pointermove', { clientX: 200, clientY: 306 }))
    flushRaf(1600)
    const midMix = glCounts.lastUniforms.get('uLightMix')?.[0] ?? -1
    expect(midMix).toBeGreaterThan(0.35)
    expect(midMix).toBeLessThan(0.65)

    // 3c. Far pointer (>320px: y=600) settles uLightMix to 0 once, then 30 distant pointermoves burn 0 rAF / 0 lens() / 0 draws!
    window.dispatchEvent(makePointerEvent('pointermove', { clientX: 200, clientY: 600 }))
    flushRaf(1650)
    expect(glCounts.lastUniforms.get('uLightMix')?.[0]).toBe(0)

    const rafBeforeFar = rafScheduledCount
    const drawsBeforeFar = glCounts.drawArrays
    const uniformsBeforeFar = glCounts.uniformCalls
    lensCalls = 0
    for (let i = 0; i < 30; i++) {
      window.dispatchEvent(makePointerEvent('pointermove', { clientX: 200 + i * 15, clientY: 600 + (i % 5) * 10 }))
      flushRaf(1700 + i * 16)
    }
    expect(rafScheduledCount).toBe(rafBeforeFar)
    expect(lensCalls).toBe(0)
    expect(glCounts.drawArrays).toBe(drawsBeforeFar)
    expect(glCounts.uniformCalls).toBe(uniformsBeforeFar)

    // 3d. Inert / aria-hidden="true" background modal guard skips pure cursor-light relight even at 0px distance!
    bgSection.setAttribute('inert', '')
    const drawsBeforeInert = glCounts.drawArrays
    lensCalls = 0
    for (let i = 0; i < 10; i++) {
      window.dispatchEvent(makePointerEvent('pointermove', { clientX: 180 + i * 5, clientY: 35 }))
      flushRaf(2400 + i * 16)
    }
    expect(lensCalls).toBe(0)
    expect(glCounts.drawArrays).toBe(drawsBeforeInert)

    bgSection.removeAttribute('inert')
    bgSection.setAttribute('aria-hidden', 'true')
    window.dispatchEvent(makePointerEvent('pointermove', { clientX: 210, clientY: 45 }))
    flushRaf(2600)
    expect(lensCalls).toBe(0)
    expect(glCounts.drawArrays).toBe(drawsBeforeInert)

    // Removing aria-hidden immediately restores live cursor-light tracking
    bgSection.removeAttribute('aria-hidden')
    window.dispatchEvent(makePointerEvent('pointermove', { clientX: 220, clientY: 50 }))
    flushRaf(2650)
    expect(lensCalls).toBeGreaterThanOrEqual(1)
    expect(glCounts.drawArrays).toBeGreaterThan(drawsBeforeInert)

    engine.remove(btnView)
    bgSection.remove()

    // 3e. controls/glass/runtime.ts: scoped capture scroll + removed pointerout wake + distant pointermove 0 UBO redraws
    const { Switch } = await import('../components/liquid-glass/controls/Switch')
    const settingsScroll = document.createElement('div')
    const unrelatedScroll = document.createElement('div')
    document.body.append(settingsScroll, unrelatedScroll)

    const { unmount } = render(<Switch checked={false} label="Synthetic Toggle" />, { container: settingsScroll })
    await waitFor(() => expect(rafQueue.size).toBeGreaterThan(0))
    act(() => {
      flushRaf(3000)
      flushRaf(3016)
    })
    const swCanvas = settingsScroll.querySelector('canvas')!
    swCanvas.getBoundingClientRect = () => makeRect(100, 100, 120, 112)

    // Unrelated scroll + global pointerout -> 0 rAFs & 0 UBO redraws!
    const rafBeforeSwitchIdle = rafScheduledCount
    const uboBeforeSwitchIdle = glCounts.bufferSubData
    const drawBeforeSwitchIdle = glCounts.drawArrays
    for (let i = 0; i < 15; i++) {
      unrelatedScroll.dispatchEvent(new Event('scroll', { bubbles: false }))
      window.dispatchEvent(makePointerEvent('pointerout', { clientX: 500, clientY: 500 }))
    }
    expect(rafScheduledCount).toBe(rafBeforeSwitchIdle)
    expect(glCounts.bufferSubData).toBe(uboBeforeSwitchIdle)
    expect(glCounts.drawArrays).toBe(drawBeforeSwitchIdle)

    // Distant pointermove (>320px away from Switch at 100,100) -> 0 UBO redraws!
    for (let i = 0; i < 15; i++) {
      window.dispatchEvent(makePointerEvent('pointermove', { clientX: 800 + i * 10, clientY: 700 }))
      act(() => flushRaf(3100 + i * 32))
    }
    expect(glCounts.bufferSubData).toBe(uboBeforeSwitchIdle)
    expect(glCounts.drawArrays).toBe(drawBeforeSwitchIdle)

    // Scrolling the Switch's own ancestor container DOES wake!
    const rafBeforeOwnScroll = rafScheduledCount
    settingsScroll.dispatchEvent(new Event('scroll', { bubbles: false }))
    expect(rafScheduledCount).toBeGreaterThan(rafBeforeOwnScroll)

    unmount()
    settingsScroll.remove()
    unrelatedScroll.remove()
  })

  // =========================================================================
  // Win 4: Dialog scroll-lock <html> style & vera-theme-switching trigger 0 invalidateAll()
  // =========================================================================
  it('Win 4 (engine.ts): dialog scroll-lock html style & vera-theme-switching trigger 0 invalidations, while real theme/var changes invalidate once', async () => {
    const { getGlassEngine } = await import('../components/liquid-glass/engine')
    const engine = getGlassEngine()!

    const host = document.createElement('div')
    const canvas = document.createElement('canvas')
    host.appendChild(canvas)
    document.body.appendChild(host)

    let paintCalls = 0
    const view = {
      canvas,
      ctx: canvas.getContext('2d')!,
      dirty: true,
      visible: true,
      button: false,
      step: () => false,
      lens: () => ({
        left: 0, top: 0, width: 200, height: 100, unit: 1, cx: 100, cy: 50, hx: 90, hy: 40,
        radius: 16, bodyX: 0, bevel: 40, shadow: 0, shadowSoftness: 34, shadowOffset: 22, strength: 1,
        color: [1, 1, 1] as [number, number, number], surface: [1, 1, 1] as [number, number, number],
        edgeClear: 0.2, cursorLight: false, pointerLight: false, screenX: 200, screenY: 200,
        refraction: {
          paint: () => {
            paintCalls += 1
          },
          refract: 40, magnify: 0, dispersion: 0.12, blurCenter: 0.35, blurEdge: 2.2, frost: 0.9, blur: 12,
        },
      }),
      lost: () => {},
    }
    engine.add(view)
    flushRaf(100)
    expect(paintCalls).toBe(1)

    const flushMicrotasks = () => new Promise((r) => setTimeout(r, 0))

    // Simulate @ui-sdk/react/dialog scroll-lock open + close on <html>
    const html = document.documentElement
    html.style.overflow = 'hidden'
    html.style.scrollBehavior = 'auto'
    html.style.paddingRight = '15px'
    html.style.setProperty('--scrollbar-width', '15px')
    html.style.setProperty('--keyboard-inset-height', '0px')
    await flushMicrotasks()
    expect(view.dirty).toBe(false)
    expect(rafQueue.size).toBe(0)

    html.style.removeProperty('overflow')
    html.style.removeProperty('scroll-behavior')
    html.style.removeProperty('padding-right')
    html.style.removeProperty('--scrollbar-width')
    html.style.removeProperty('--keyboard-inset-height')
    await flushMicrotasks()
    expect(view.dirty).toBe(false)
    expect(rafQueue.size).toBe(0)

    // Transient vera-theme-switching class alone triggers 0 invalidations
    html.classList.add('vera-theme-switching')
    await flushMicrotasks()
    expect(view.dirty).toBe(false)
    html.classList.remove('vera-theme-switching')
    await flushMicrotasks()
    expect(view.dirty).toBe(false)

    // Real theme switch (adding dark + data-theme + colorScheme + transient vera-theme-switching, then removing vera-theme-switching)
    // invalidates ONCE, not twice!
    html.classList.add('vera-theme-switching', 'dark')
    html.setAttribute('data-theme', 'dark')
    html.style.colorScheme = 'dark'
    await flushMicrotasks()
    expect(view.dirty).toBe(true)
    flushRaf(200)
    expect(paintCalls).toBe(2)
    expect(view.dirty).toBe(false)

    // Removing transient vera-theme-switching on next rAF triggers 0 duplicate invalidations!
    html.classList.remove('vera-theme-switching')
    await flushMicrotasks()
    expect(view.dirty).toBe(false)

    // Theme CSS custom property mutation DOES invalidate
    html.style.setProperty('--surface', '#182030')
    await flushMicrotasks()
    expect(view.dirty).toBe(true)
    flushRaf(300)
    expect(paintCalls).toBe(3)

    engine.remove(view)
    host.remove()
  })

  // =========================================================================
  // Win 5: Zero dead padBottom bloat on DIALOG/POPOVER + tightened shadowTuned padBottom
  // =========================================================================
  it('Win 5 (glassOptics.ts & glass-layer.tsx): DIALOG/POPOVER shadow=0 cuts ~43% canvas height/VRAM and tuned shadowOffset/Softness drops 0.8*sh floor', async () => {
    expect(DIALOG_GLASS_OPTICS.shadow).toBe(0)
    expect(POPOVER_GLASS_OPTICS.shadow).toBe(0)

    const { GlassLayer } = await import('../components/liquid-glass/glass-layer')

    // 5a. 448x500 dialog with DIALOG_GLASS_OPTICS: previously height = 500 + 10 + 404 = 914px; now 500 + 10 + 10 = 520px (-43%!)
    const { container: dlgContainer, unmount: unmountDlg } = render(
      <div data-glass-host="" style={{ width: 448, height: 500 }}>
        <GlassLayer material="clear" tint={0.6} blur={10.25} swell={false} optics={DIALOG_GLASS_OPTICS} />
      </div>,
    )
    const dlgHost = dlgContainer.querySelector<HTMLElement>('[data-glass-host]')!
    const dlgCanvas = dlgContainer.querySelector<HTMLCanvasElement>('canvas')!
    Object.defineProperties(dlgHost, { offsetWidth: { value: 448 }, offsetHeight: { value: 500 } })
    dlgHost.getBoundingClientRect = () => makeRect(400, 100, 448, 500)
    flushRaf(100)
    const dlgHeightPx = parseFloat(dlgCanvas.style.height)
    expect(dlgHeightPx).toBeLessThanOrEqual(524)
    expect(dlgHeightPx).toBeGreaterThanOrEqual(520)
    unmountDlg()

    // 5b. 308x260 popover with POPOVER_GLASS_OPTICS: previously height = 260 + 10 + 212 = 482px; now 280px (-42%!)
    const { container: popContainer, unmount: unmountPop } = render(
      <div data-glass-host="" style={{ width: 308, height: 260 }}>
        <GlassLayer material="clear" tint={0.92} blur={20} swell={false} optics={POPOVER_GLASS_OPTICS} />
      </div>,
    )
    const popHost = popContainer.querySelector<HTMLElement>('[data-glass-host]')!
    const popCanvas = popContainer.querySelector<HTMLCanvasElement>('canvas')!
    Object.defineProperties(popHost, { offsetWidth: { value: 308 }, offsetHeight: { value: 260 } })
    popHost.getBoundingClientRect = () => makeRect(900, 56, 308, 260)
    flushRaf(200)
    const popHeightPx = parseFloat(popCanvas.style.height)
    expect(popHeightPx).toBeLessThanOrEqual(284)
    expect(popHeightPx).toBeGreaterThanOrEqual(280)
    unmountPop()

    // 5c. Explicitly tuned tight shadowOffset/shadowSoftness (TOPBAR_GLASS_OPTICS & tighter custom) avoids 0.8*sh floor without clipping
    const { container: btnContainer, unmount: unmountBtn } = render(
      <div data-glass-host="" style={{ width: 120, height: 40 }}>
        <GlassLayer material="clear" tint={0.76} blur={6} swell={true} optics={{ ...TOPBAR_GLASS_OPTICS, shadowOffset: 0.25, shadowSoftness: 0.35 }} />
      </div>,
    )
    const btnHost = btnContainer.querySelector<HTMLElement>('[data-glass-host]')!
    const btnCanvas = btnContainer.querySelector<HTMLCanvasElement>('canvas')!
    Object.defineProperties(btnHost, { offsetWidth: { value: 120 }, offsetHeight: { value: 40 } })
    btnHost.getBoundingClientRect = () => makeRect(20, 10, 120, 40)
    flushRaf(300)
    // Old 0.8*sh floor gave padBottom = round(40*0.8 + 4) = 36 -> total height >= 40 + 10 + 36 = 86px
    // Tight tuned shadow gives below = (22*0.25*1.6 + 34*0.35*1.5)/120 = 0.222 -> padBottom = round(40*0.302 + 10) = 22 -> height <= 74px
    const btnHeightPx = parseFloat(btnCanvas.style.height)
    expect(btnHeightPx).toBeLessThan(82)
    expect(btnHeightPx).toBeGreaterThanOrEqual(60)
    unmountBtn()
  })

  // =========================================================================
  // Win 6: Wave-uniform Fragment Shader Guards
  // =========================================================================
  it('Win 6 (engine.ts): fragment shader guards caster() with shadowAmount > 0.0 and 9x uAround loop with wave-uniform (uReach > 0.0 || uNearCount > 0.0)', async () => {
    const { getGlassEngine } = await import('../components/liquid-glass/engine')
    expect(getGlassEngine()).not.toBeNull()
    expect(glCounts.fragmentSources.length).toBeGreaterThanOrEqual(1)
    const frag = glCounts.fragmentSources[0]

    // Shadow guard skips both caster() evaluations when shadowAmount <= 0.0 while keeping border in scope for glow halo
    expect(frag).toMatch(/if\s*\(\s*shadowAmount\s*>\s*0\.0\s*\)\s*\{[\s\S]*?caster\(local\s*-\s*vec2\(0\.0,\s*shadowOffset\)\)/)
    // Wave-uniform guard (strictly uniform uReach / uNearCount, never per-pixel branch) guards 9x around() loop & initializes seen/under = uSurface
    expect(frag).toMatch(/vec3\s+seen\s*=\s*uSurface;\s*\n\s*vec3\s+under\s*=\s*uSurface;\s*\n\s*if\s*\(\s*uReach\s*>\s*0\.0\s*\|\|\s*uNearCount\s*>\s*0\.0\s*\)\s*\{[\s\S]*?around\(at,/)
  })

  // =========================================================================
  // Harsh Conditions 1-4 Integrated Stress Matrix
  // =========================================================================
  it.each([
    { name: 'light-huge-dom-scroll-lock', theme: 'light' as const, rowCount: 1500 },
    { name: 'dark-huge-dom-scroll-lock', theme: 'dark' as const, rowCount: 1500 },
  ])('Harsh matrix [$name]: $rowCount-node DOM culling + rapid modal scroll-lock churn + theme flip + distant pointermove', async ({ theme, rowCount }) => {
    const { getGlassEngine } = await import('../components/liquid-glass/engine')
    const engine = getGlassEngine()!
    document.documentElement.setAttribute('data-theme', theme)
    document.documentElement.classList.toggle('dark', theme === 'dark')

    const root = document.createElement('div')
    root.getBoundingClientRect = () => makeRect(0, 0, 1280, rowCount * 24)
    const sticky = document.createElement('div')
    sticky.className = 'r6-matrix-sticky'
    sticky.getBoundingClientRect = () => makeRect(0, 0, 1280, 48)
    const styleEl = document.createElement('style')
    styleEl.textContent = '.r6-matrix-sticky { position: sticky; top: 0; }'
    document.head.appendChild(styleEl)
    root.appendChild(sticky)
    for (let i = 0; i < rowCount; i++) {
      const r = document.createElement('div')
      r.getBoundingClientRect = () => makeRect(0, 60 + (i % 30) * 20, 800, 18)
      root.appendChild(r)
    }
    document.body.appendChild(root)

    const gcsSpy = vi.spyOn(window, 'getComputedStyle')
    const found = { pinned: [] as Element[], touched: false, loose: false }
    drawDom(createMockCanvas2D(document.createElement('canvas'), ctx2dCounts), root, {
      origin: { left: 0, top: 700 },
      region: { left: 0, top: 700, right: 800, bottom: 760 },
      pinnedIn: { left: 0, top: 700, right: 800, bottom: 760 },
      found,
    })
    expect(found.pinned).toContain(sticky)
    expect(gcsSpy.mock.calls.length).toBeLessThan(15)

    // 10 rapid dialog open/close scroll-lock cycles -> 0 invalidations
    const host = document.createElement('div')
    const canvas = document.createElement('canvas')
    host.appendChild(canvas)
    document.body.appendChild(host)
    const v = {
      canvas,
      ctx: canvas.getContext('2d')!,
      dirty: true,
      visible: true,
      button: true,
      step: () => false,
      lens: () => ({
        left: 0, top: 0, width: 100, height: 36, unit: 0.5, cx: 50, cy: 18, hx: 45, hy: 15,
        radius: 18, bodyX: 0, bevel: 40, shadow: 0, shadowSoftness: 34, shadowOffset: 22, strength: 1,
        color: [1, 1, 1] as [number, number, number], surface: [1, 1, 1] as [number, number, number],
        edgeClear: 0.2, cursorLight: true, pointerLight: false, screenX: 100, screenY: 20,
      }),
      lost: () => {},
    }
    engine.add(v)
    flushRaf(100)
    const drawsAfterMount = glCounts.drawArrays

    for (let c = 0; c < 10; c++) {
      document.documentElement.style.overflow = 'hidden'
      document.documentElement.style.scrollBehavior = 'auto'
      window.dispatchEvent(makePointerEvent('pointermove', { clientX: 600 + c * 10, clientY: 650 }))
      document.documentElement.style.removeProperty('overflow')
      document.documentElement.style.removeProperty('scroll-behavior')
    }
    await new Promise((r) => setTimeout(r, 0))
    flushRaf(200)
    expect(v.dirty).toBe(false)
    expect(glCounts.drawArrays).toBe(drawsAfterMount)

    engine.remove(v)
    host.remove()
    root.remove()
    styleEl.remove()
  })
})
