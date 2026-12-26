import React, { useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, render, waitFor } from '@testing-library/react'

import { drawDom } from '../components/liquid-glass/dom-snapshot'
import { TopBar } from '../components/layout/TopBar'
import { TranscriptPane } from '../components/meeting/TranscriptPane'
import type { MeetingRecord } from '../lib/types'

interface MockWebGLCounts {
  texImage2D: number
  texSubImage2D: number
  texStorage2D: number
  generateMipmap: number
  drawArrays: number
  deleteTexture: number
}

interface MockCanvas2DCounts {
  drawImage: number
  fillRect: number
  fillText: number
  getImageData: number
  measureText: number
}

function createMockWebGL2(counts: MockWebGLCounts) {
  let nextTexId = 1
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
    createShader: () => ({}),
    shaderSource: () => {},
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
    bufferSubData: () => {},
    getAttribLocation: () => 0,
    enableVertexAttribArray: () => {},
    vertexAttribPointer: () => {},
    getUniformBlockIndex: () => 0,
    uniformBlockBinding: () => {},
    getUniformIndices: (_prog: unknown, names: string[]) => names.map((_, idx) => idx),
    getActiveUniforms: (_prog: unknown, indices: number[]) => indices.map((idx) => idx * 16),
    getActiveUniformBlockParameter: () => 64 * 16,
    getUniformLocation: () => ({}),
    uniform1i: () => {},
    uniform1f: () => {},
    uniform2f: () => {},
    uniform3f: () => {},
    uniform4f: () => {},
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

function createMockCanvas2D(
  canvas: HTMLCanvasElement,
  counts: MockCanvas2DCounts,
  probeResolver?: (fillStyle: string) => [number, number, number, number],
) {
  let fillStyle = '#000000'
  let font = ''
  let letterSpacing = '0px'
  const ctx: Record<string, unknown> = {
    canvas,
    globalAlpha: 1,
    globalCompositeOperation: 'source-over',
    imageSmoothingEnabled: true,
    direction: 'ltr',
    textAlign: 'left',
    textBaseline: 'alphabetic',
    lineWidth: 1,
    lineCap: 'butt',
    lineJoin: 'miter',
    lineDashOffset: 0,
    strokeStyle: '#000000',
    filter: 'none',
    get fillStyle() {
      return fillStyle
    },
    set fillStyle(v: string) {
      fillStyle = v
    },
    get font() {
      return font
    },
    set font(v: string) {
      font = v
    },
    get letterSpacing() {
      return letterSpacing
    },
    set letterSpacing(v: string) {
      letterSpacing = v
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
    fillText: () => {
      counts.fillText += 1
    },
    measureText: (txt: string) => {
      counts.measureText += 1
      return {
        width: txt.length * 7,
        fontBoundingBoxAscent: 11,
        fontBoundingBoxDescent: 3,
      }
    },
    getImageData: () => {
      counts.getImageData += 1
      const rgba = probeResolver ? probeResolver(fillStyle) : [255, 255, 255, 255]
      return { data: new Uint8ClampedArray(rgba) }
    },
    createLinearGradient: () => ({ addColorStop: () => {} }),
    createRadialGradient: () => ({ addColorStop: () => {} }),
  }
  return ctx as unknown as CanvasRenderingContext2D
}

function makePointerEvent(type: string, props: { pointerType?: string; clientX?: number; clientY?: number; pointerId?: number; button?: number } = {}) {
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

describe('50WH Round-3 Liquid Glass Engine, Controls Runtime & DOM Snapshot Speedups', () => {
  let glCounts: MockWebGLCounts
  let ctx2dCounts: MockCanvas2DCounts
  let rafQueue: Map<number, FrameRequestCallback>
  let rafSeq: number
  let rafScheduledCount: number
  let rafCancelledCount: number
  let origGetContext: typeof HTMLCanvasElement.prototype.getContext
  let origRAF: typeof window.requestAnimationFrame
  let origCAF: typeof window.cancelAnimationFrame
  let origIO: typeof globalThis.IntersectionObserver | undefined
  let probeResolver: ((fillStyle: string) => [number, number, number, number]) | undefined

  const flushRaf = (now: number) => {
    const batch = [...rafQueue.entries()]
    rafQueue.clear()
    for (const [, cb] of batch) cb(now)
  }

  beforeEach(() => {
    vi.resetModules()
    glCounts = { texImage2D: 0, texSubImage2D: 0, texStorage2D: 0, generateMipmap: 0, drawArrays: 0, deleteTexture: 0 }
    ctx2dCounts = { drawImage: 0, fillRect: 0, fillText: 0, getImageData: 0, measureText: 0 }
    rafQueue = new Map()
    rafSeq = 1
    rafScheduledCount = 0
    rafCancelledCount = 0
    probeResolver = undefined

    origGetContext = HTMLCanvasElement.prototype.getContext
    HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, type: string) {
      if (type === 'webgl2') return createMockWebGL2(glCounts) as unknown as WebGL2RenderingContext
      if (type === '2d') return createMockCanvas2D(this, ctx2dCounts, (f) => (probeResolver ? probeResolver(f) : [255, 255, 255, 255]))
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
      if (rafQueue.delete(id)) rafCancelledCount += 1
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

  it('engine.ts: static cursorLight:false glass executes 0 drawDom / 0 texSubImage2D on pointermove and skips 120ms expiry on pure relight', async () => {
    const { getGlassEngine } = await import('../components/liquid-glass/engine')
    const engine = getGlassEngine()!
    expect(engine).not.toBeNull()

    const hostStatic = document.createElement('div')
    const canvasStatic = document.createElement('canvas')
    hostStatic.appendChild(canvasStatic)
    document.body.appendChild(hostStatic)

    const hostDynamic = document.createElement('div')
    const canvasDynamic = document.createElement('canvas')
    hostDynamic.appendChild(canvasDynamic)
    document.body.appendChild(hostDynamic)

    let staticPaintCalls = 0
    let staticLensCalls = 0
    let dynamicPaintCalls = 0
    let dynamicLensCalls = 0

    const staticView = {
      canvas: canvasStatic,
      ctx: canvasStatic.getContext('2d')!,
      dirty: true,
      visible: true,
      button: false,
      step: () => false,
      lens: () => {
        staticLensCalls += 1
        return {
          left: 0, top: 0, width: 320, height: 240, unit: 2, cx: 160, cy: 120, hx: 150, hy: 110,
          radius: 20, bodyX: 0, bevel: 40, shadow: 0, shadowSoftness: 34, shadowOffset: 22, strength: 1,
          color: [1, 1, 1] as [number, number, number], surface: [1, 1, 1] as [number, number, number],
          edgeClear: 0.2, cursorLight: false, pointerLight: false, screenX: 400, screenY: 300,
          refraction: {
            paint: () => {
              staticPaintCalls += 1
            },
            refract: 40, magnify: 0, dispersion: 0.12, blurCenter: 0.35, blurEdge: 2.2, frost: 0.9, blur: 16,
          },
        }
      },
      lost: () => {},
    }

    // 1. Static cursorLight:false alone -> mount paints once, then repeated pointermoves over >500ms trigger 0 rAF / 0 paint / 0 texSubImage2D
    engine.add(staticView)
    flushRaf(100)
    expect(staticPaintCalls).toBe(1)
    expect(glCounts.texSubImage2D).toBe(1)

    const rafBefore = rafScheduledCount
    const texBefore = glCounts.texSubImage2D
    const drawBefore = glCounts.drawArrays
    staticLensCalls = 0
    staticPaintCalls = 0

    for (let i = 0; i < 20; i++) {
      window.dispatchEvent(makePointerEvent('pointermove', { clientX: 100 + i * 20, clientY: 150 + i * 5 }))
      flushRaf(250 + i * 140)
    }

    expect(rafScheduledCount).toBe(rafBefore)
    expect(staticLensCalls).toBe(0)
    expect(staticPaintCalls).toBe(0)
    expect(glCounts.texSubImage2D).toBe(texBefore)
    expect(glCounts.drawArrays).toBe(drawBefore)

    // 2. Add a cursorLight:true button alongside static dialog (cohesion enabled, nears.size === 0)
    const dynamicView = {
      canvas: canvasDynamic,
      ctx: canvasDynamic.getContext('2d')!,
      dirty: true,
      visible: true,
      button: true,
      step: () => false,
      lens: () => {
        dynamicLensCalls += 1
        return {
          left: 0, top: 0, width: 120, height: 40, unit: 0.5, cx: 60, cy: 20, hx: 50, hy: 16,
          radius: 20, bodyX: 0, bevel: 40, shadow: 0.1, shadowSoftness: 34, shadowOffset: 22, strength: 1,
          color: [1, 1, 1] as [number, number, number], surface: [1, 1, 1] as [number, number, number],
          edgeClear: 0.2, cursorLight: true, pointerLight: false, screenX: 200, screenY: 30,
          refraction: {
            paint: () => {
              dynamicPaintCalls += 1
            },
            refract: 40, magnify: 0, dispersion: 0.12, blurCenter: 0.35, blurEdge: 2.2, frost: 0.76, blur: 6,
          },
        }
      },
      lost: () => {},
    }
    engine.add(dynamicView)
    flushRaf(3200)
    expect(dynamicPaintCalls).toBe(1)

    // Warm pointer.mix to 1, then send mousemoves spaced > 150ms apart (previously triggered REPAINT_EVERY=120ms storm!)
    for (let i = 0; i < 30; i++) {
      window.dispatchEvent(makePointerEvent('pointermove', { clientX: 50 + i * 15, clientY: 200 }))
      flushRaf(3300 + i * 32)
    }
    staticLensCalls = 0
    staticPaintCalls = 0
    dynamicPaintCalls = 0
    dynamicLensCalls = 0
    const texBeforeRelight = glCounts.texSubImage2D

    for (let i = 0; i < 10; i++) {
      window.dispatchEvent(makePointerEvent('pointermove', { clientX: 100 + i * 45, clientY: 220 + (i % 3) * 30 }))
      flushRaf(5000 + i * 160) // > 120ms gap every step
    }

    // Static glass completely untouched; dynamic glass relights uniforms only with 0 refraction repaint & 0 texSubImage2D!
    expect(staticLensCalls).toBe(0)
    expect(staticPaintCalls).toBe(0)
    expect(dynamicPaintCalls).toBe(0)
    expect(glCounts.texSubImage2D).toBe(texBeforeRelight)
    // Dynamic view only called lens once per relight frame (cohere skipped when nears.size===0 and no move)
    expect(dynamicLensCalls).toBeLessThanOrEqual(10)

    // 3. Explicit repaint (scroll/mutation/dirty) MUST still repaint immediately
    staticView.dirty = true
    engine.wake()
    flushRaf(7000)
    expect(staticPaintCalls).toBe(1)
    expect(glCounts.texSubImage2D).toBe(texBeforeRelight + 1)

    engine.remove(staticView)
    engine.remove(dynamicView)
    hostStatic.remove()
    hostDynamic.remove()
  })

  it('glass-layer.tsx + TopBar + TranscriptPane: cross-container scroll outside backdrop triggers 0 repaints while valid scroll repaints', async () => {
    const { GlassLayer } = await import('../components/liquid-glass/glass-layer')
    const { getGlassEngine } = await import('../components/liquid-glass/engine')
    const engine = getGlassEngine()!
    const wakeSpy = vi.spyOn(engine, 'wake')

    const header = document.createElement('header')
    header.className = 'vera-topbar-wash'
    const main = document.createElement('main')
    const transcriptScroller = document.createElement('div')
    transcriptScroller.id = 'transcript-scroller'
    main.appendChild(transcriptScroller)
    document.body.append(header, main)

    // Make rects overlap vertically (simulating TopBar shadow canvas extending over main)
    transcriptScroller.getBoundingClientRect = () => makeRect(0, 40, 600, 700)

    const { unmount } = render(
      <div data-glass-host="" style={{ width: 120, height: 40 }}>
        <GlassLayer material="clear" tint={0.76} blur={6} backdrop="header" />
      </div>,
      { container: header },
    )
    const canvas = header.querySelector('canvas')!
    canvas.getBoundingClientRect = () => makeRect(20, 8, 136, 86)

    flushRaf(100)
    wakeSpy.mockClear()

    // Scroll in sibling <main> scroller (outside backdrop="header") -> 0 wakes!
    transcriptScroller.dispatchEvent(new Event('scroll', { bubbles: false }))
    expect(wakeSpy).toHaveBeenCalledTimes(0)

    // Scroll inside <header> itself -> wakes!
    const innerBox = document.createElement('div')
    innerBox.getBoundingClientRect = () => makeRect(20, 8, 120, 40)
    header.appendChild(innerBox)
    innerBox.dispatchEvent(new Event('scroll', { bubbles: false }))
    expect(wakeSpy).toHaveBeenCalledTimes(1)

    // Document-level scroll -> wakes!
    wakeSpy.mockClear()
    document.dispatchEvent(new Event('scroll', { bubbles: false }))
    expect(wakeSpy).toHaveBeenCalledTimes(1)

    unmount()
    header.remove()
    main.remove()

    // Contract check: TopBar & TranscriptPane mount cleanly with backdrop selectors active
    const searchRef = { current: null }
    const meeting: MeetingRecord = { id: 'syn-m-backdrop', title: 'Synthetic Meeting', state: 'active' }
    const { container: topContainer } = render(
      <TopBar
        route="meeting"
        meeting={meeting}
        effectiveTheme="light"
        themePreference="light"
        layout="a"
        nativeState={null}
        searchQuery=""
        searchInputRef={searchRef}
        meetingSearchResult={null}
        meetingSearchLoading={false}
        meetingSearchOpen={false}
        onSearchChange={() => {}}
        onSearchOpenChange={() => {}}
        onSelectSearchSegment={() => {}}
        onSelectSearchQuestion={() => {}}
        onOpenFullMeetingSearch={() => {}}
        onBackToMeetings={() => {}}
        onLayoutChange={() => {}}
        onToggleTheme={() => {}}
        onOpenUpdateSettings={() => {}}
        onSelectAudioSource={() => {}}
      />,
    )
    expect(topContainer.querySelector('header.vera-topbar-wash')).not.toBeNull()

    const { container: tpContainer } = render(
      <TranscriptPane
        meeting={meeting}
        effectiveTheme="light"
        segments={[]}
        questions={[]}
        hasMoreOlder={false}
        showingOlderPage={false}
        loadingOlder={false}
        followLatest={true}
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
      />,
    )
    expect(tpContainer.querySelector('.vera-bottom-veil')).not.toBeNull()
  })

  it('controls/glass/runtime.ts + useGlassCanvas: 0 zombie rAF when views.size===0, texSubImage2D reuse, 0 redundant invalidates on parent re-render, instant redraw on state/theme change', async () => {
    const { Switch } = await import('../components/liquid-glass/controls/Switch')
    const { RangeSlider } = await import('../components/liquid-glass/controls/RangeSlider')

    let bumpParent!: () => void
    let toggleChecked!: () => void
    let setThemeProp!: (t: 'light' | 'dark') => void
    let setSliderVal!: (v: number) => void

    function Harness() {
      const [unrelated, setUnrelated] = useState(0)
      const [checked, setChecked] = useState(false)
      const [theme, setTheme] = useState<'light' | 'dark'>('light')
      const [val, setVal] = useState(40)
      bumpParent = () => setUnrelated((n) => n + 1)
      toggleChecked = () => setChecked((c) => !c)
      setThemeProp = setTheme
      setSliderVal = setVal
      return (
        <div data-unrelated={unrelated}>
          <Switch checked={checked} onChange={setChecked} theme={theme} label="Synthetic Switch" />
          <RangeSlider value={val} onChange={setVal} theme={theme} label="Synthetic Slider" />
        </div>
      )
    }

    const { unmount } = render(<Harness />)
    // Wait for async dynamic import('./runtime') + createView
    await waitFor(() => expect(rafQueue.size).toBeGreaterThan(0))
    act(() => {
      flushRaf(16)
      flushRaf(32)
    })

    // First paint allocated 2 textures per view via texImage2D (2 views * 2 layers = 4)
    expect(glCounts.texImage2D).toBe(4)
    expect(glCounts.drawArrays).toBeGreaterThanOrEqual(2)

    // 1. 15 unrelated parent re-renders -> 0 rAF scheduled, 0 texImage2D, 0 texSubImage2D, 0 drawArrays!
    const rafAfterMount = rafScheduledCount
    const texImgBefore = glCounts.texImage2D
    const texSubBefore = glCounts.texSubImage2D
    const drawBefore = glCounts.drawArrays

    for (let i = 0; i < 15; i++) {
      act(() => bumpParent())
    }
    expect(rafScheduledCount).toBe(rafAfterMount)
    expect(glCounts.texImage2D).toBe(texImgBefore)
    expect(glCounts.texSubImage2D).toBe(texSubBefore)
    expect(glCounts.drawArrays).toBe(drawBefore)

    // 2. Real Switch toggle & Slider value change -> immediately invalidates, re-renders using texSubImage2D (0 new texImage2D!)
    act(() => {
      toggleChecked()
      setSliderVal(75)
    })
    expect(rafScheduledCount).toBeGreaterThan(rafAfterMount)
    act(() => {
      flushRaf(48)
      flushRaf(64)
    })
    expect(glCounts.texImage2D).toBe(texImgBefore) // ZERO texture re-allocations!
    expect(glCounts.texSubImage2D).toBeGreaterThan(texSubBefore) // Reused via texSubImage2D!
    expect(glCounts.drawArrays).toBeGreaterThan(drawBefore)

    // 3. Theme switch -> immediately redraws!
    const subBeforeTheme = glCounts.texSubImage2D
    act(() => setThemeProp('dark'))
    act(() => flushRaf(80))
    expect(glCounts.texSubImage2D).toBeGreaterThan(subBeforeTheme)

    // 4. Unmount all controls (views.size === 0) -> pending rAF cancelled, textures deleted, global events schedule 0 rAF!
    const delBefore = glCounts.deleteTexture
    unmount()
    expect(glCounts.deleteTexture).toBe(delBefore + 4)

    const rafAtZeroViews = rafScheduledCount
    for (let i = 0; i < 10; i++) {
      window.dispatchEvent(makePointerEvent('pointermove', { clientX: 50 + i * 10, clientY: 60 }))
      window.dispatchEvent(makePointerEvent('pointerdown', { clientX: 50, clientY: 60 }))
      window.dispatchEvent(makePointerEvent('pointerup', { clientX: 50, clientY: 60 }))
      window.dispatchEvent(new Event('scroll'))
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }))
      window.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter' }))
      document.documentElement.dispatchEvent(makePointerEvent('pointerleave'))
    }
    expect(rafScheduledCount).toBe(rafAtZeroViews)

    // 5. Re-mount a new Switch -> runtime automatically resumes rendering!
    const { unmount: unmount2 } = render(<Switch checked={true} label="Resumed Switch" />)
    await waitFor(() => expect(rafScheduledCount).toBeGreaterThan(rafAtZeroViews))
    const drawBeforeResume = glCounts.drawArrays
    act(() => flushRaf(120))
    expect(glCounts.drawArrays).toBeGreaterThan(drawBeforeResume)
    unmount2()
  })

  it('engine.ts resolveColor: zero-DOM fast path for hex/rgb/rgba/keywords & theme-epoch cache invalidation for var()/color-mix()', async () => {
    const { getGlassEngine } = await import('../components/liquid-glass/engine')
    const engine = getGlassEngine()!

    const createElSpy = vi.spyOn(document, 'createElement')
    ctx2dCounts.getImageData = 0

    // Pure-JS fast path: 0 <span> probes, 0 getImageData GPU readbacks
    expect(engine.resolveColor('#0071e3')).toEqual([0, 0x71 / 255, 0xe3 / 255, 1])
    expect(engine.resolveColor('#abc')).toEqual([0xaa / 255, 0xbb / 255, 0xcc / 255, 1])
    expect(engine.resolveColor('#abcd')).toEqual([0xaa / 255, 0xbb / 255, 0xcc / 255, 0xdd / 255])
    expect(engine.resolveColor('#10203080')).toEqual([0x10 / 255, 0x20 / 255, 0x30 / 255, 0x80 / 255])
    expect(engine.resolveColor('rgb(10, 20, 30)')).toEqual([10 / 255, 20 / 255, 30 / 255, 1])
    expect(engine.resolveColor('rgba(10, 20, 30, 0.5)')).toEqual([10 / 255, 20 / 255, 30 / 255, 128 / 255])
    expect(engine.resolveColor('rgb(10 20 30 / 50%)')).toEqual([10 / 255, 20 / 255, 30 / 255, 128 / 255])
    expect(engine.resolveColor('rgba(255, 100, 50, 0)')).toEqual([0, 0, 0, 0])
    expect(engine.resolveColor('transparent')).toEqual([0, 0, 0, 0])
    expect(engine.resolveColor('white')).toEqual([1, 1, 1, 1])
    expect(engine.resolveColor('black')).toEqual([0, 0, 0, 1])

    expect(createElSpy).not.toHaveBeenCalledWith('span')
    expect(ctx2dCounts.getImageData).toBe(0)

    // Dynamic var() / color-mix(): probes once per theme epoch, caches repeats, invalidates synchronously on theme change
    let mockThemeColor: [number, number, number, number] = [255, 255, 255, 255]
    probeResolver = () => mockThemeColor

    const light1 = engine.resolveColor('var(--surface)')
    const light2 = engine.resolveColor('var(--surface)')
    const mix1 = engine.resolveColor('color-mix(in srgb, var(--accent) 12%, white)')
    const mix2 = engine.resolveColor('color-mix(in srgb, var(--accent) 12%, white)')
    expect(light1).toEqual([1, 1, 1, 1])
    expect(light2).toEqual([1, 1, 1, 1])
    expect(mix1).toEqual([1, 1, 1, 1])
    expect(mix2).toEqual([1, 1, 1, 1])
    expect(ctx2dCounts.getImageData).toBe(2) // Only 2 probes for 4 calls!

    // Mutating returned array must not corrupt cache
    light1[0] = 0.123
    expect(engine.resolveColor('var(--surface)')[0]).toBe(1)

    // Synchronous theme flip (before MutationObserver microtask even runs) invalidates immediately!
    mockThemeColor = [21, 24, 30, 255]
    document.documentElement.setAttribute('data-theme', 'dark')
    const dark1 = engine.resolveColor('var(--surface)')
    const dark2 = engine.resolveColor('var(--surface)')
    expect(dark1).toEqual([21 / 255, 24 / 255, 30 / 255, 1])
    expect(dark2).toEqual([21 / 255, 24 / 255, 30 / 255, 1])
    expect(ctx2dCounts.getImageData).toBe(3) // 1 fresh probe, 2nd hit cache!

    // Invalid hex falls back safely to DOM probe instead of NaN/partial parseInt
    mockThemeColor = [12, 34, 56, 255]
    expect(engine.resolveColor('#12xyz0')).toEqual([12 / 255, 34 / 255, 56 / 255, 1])
  })

  it('dom-snapshot.ts: BBox pruning before getComputedStyle, overflow clip narrowing, overflow:visible & fixed safety, and bounded fontMetricsCache', () => {
    const root = document.createElement('div')
    root.style.backgroundColor = 'rgb(255, 255, 255)'
    root.getBoundingClientRect = () => makeRect(0, 0, 1000, 1000)

    // 1. Overflow-hidden container (y: 100..200) inside region (y: 0..400)
    const clipContainer = document.createElement('div')
    clipContainer.style.overflow = 'hidden'
    clipContainer.getBoundingClientRect = () => makeRect(0, 100, 400, 100)

    const insideClip = document.createElement('div')
    insideClip.style.backgroundColor = 'rgb(10, 20, 30)'
    insideClip.getBoundingClientRect = () => makeRect(10, 120, 80, 40)

    const clippedAbsChild = document.createElement('div')
    clippedAbsChild.style.position = 'absolute'
    clippedAbsChild.style.backgroundColor = 'rgb(200, 0, 0)'
    clippedAbsChild.getBoundingClientRect = () => makeRect(10, 250, 80, 40) // Outside clipContainer (100..200), inside region (0..400)

    const fixedEscapingChild = document.createElement('div')
    fixedEscapingChild.style.position = 'fixed'
    fixedEscapingChild.style.backgroundColor = 'rgb(0, 200, 0)'
    fixedEscapingChild.getBoundingClientRect = () => makeRect(10, 260, 80, 40) // Escapes overflow:hidden because position:fixed!

    clipContainer.append(insideClip, clippedAbsChild, fixedEscapingChild)

    // 2. Overflow-visible container (y: 100..150) with overflowing absolute child at y: 170..210
    const visibleContainer = document.createElement('div')
    visibleContainer.style.overflow = 'visible'
    visibleContainer.getBoundingClientRect = () => makeRect(420, 100, 200, 50)

    const overflowingAbsChild = document.createElement('div')
    overflowingAbsChild.style.position = 'absolute'
    overflowingAbsChild.style.backgroundColor = 'rgb(0, 0, 200)'
    overflowingAbsChild.getBoundingClientRect = () => makeRect(420, 170, 120, 40)
    visibleContainer.appendChild(overflowingAbsChild)

    // 3. display: contents wrapper (0x0 box) containing a visible child
    const contentsWrap = document.createElement('div')
    contentsWrap.style.display = 'contents'
    contentsWrap.getBoundingClientRect = () => makeRect(0, 0, 0, 0)
    const insideContents = document.createElement('div')
    insideContents.style.backgroundColor = 'rgb(50, 60, 70)'
    insideContents.getBoundingClientRect = () => makeRect(700, 120, 60, 40)
    contentsWrap.appendChild(insideContents)

    root.append(clipContainer, visibleContainer, contentsWrap)
    document.body.appendChild(root)

    const paintedColors: string[] = []
    const canvas = document.createElement('canvas')
    const baseCtx = createMockCanvas2D(canvas, ctx2dCounts)
    const ctx = new Proxy(baseCtx, {
      get(target, prop, receiver) {
        if (prop === 'fill') {
          return () => {
            paintedColors.push(String(target.fillStyle))
          }
        }
        return Reflect.get(target, prop, receiver)
      },
    })

    drawDom(ctx, root, {
      origin: { left: 0, top: 0 },
      region: { left: 0, top: 0, right: 900, bottom: 400 },
    })

    expect(paintedColors).toContain('rgb(10, 20, 30)') // Inside clip
    expect(paintedColors).not.toContain('rgb(200, 0, 0)') // Narrowed clip pruned absolute child outside overflow:hidden
    expect(paintedColors).toContain('rgb(0, 200, 0)') // position:fixed escaped overflow:hidden safely
    expect(paintedColors).toContain('rgb(0, 0, 200)') // overflow:visible child NOT wrongly clipped
    expect(paintedColors).toContain('rgb(50, 60, 70)') // display:contents child NOT wrongly culled

    // 4. Bounded fontMetricsCache (MAX=128) & cache hits for repeated text nodes
    const textRoot = document.createElement('div')
    textRoot.getBoundingClientRect = () => makeRect(0, 0, 800, 600)
    const origCreateRange = document.createRange.bind(document)
    vi.spyOn(document, 'createRange').mockImplementation(() => {
      const r = origCreateRange()
      r.getClientRects = () => [makeRect(10, 10, 100, 20)] as unknown as DOMRectList
      return r
    })
    for (let i = 0; i < 20; i++) {
      const span = document.createElement('span')
      span.style.fontFamily = 'Inter'
      span.style.fontSize = '14px'
      span.style.fontWeight = '400'
      span.style.fontStyle = 'normal'
      span.textContent = 'Synthetic'
      span.getBoundingClientRect = () => makeRect(10, 10 + i * 20, 100, 20)
      textRoot.appendChild(span)
    }
    document.body.appendChild(textRoot)

    ctx2dCounts.measureText = 0
    drawDom(baseCtx, textRoot, {
      origin: { left: 0, top: 0 },
      region: { left: 0, top: 0, right: 800, bottom: 600 },
    })
    // 20 single-line text nodes share the same font -> only 2 measureText calls ('Hgİş' and ' ')!
    expect(ctx2dCounts.measureText).toBe(2)

    // Exceed MAX=128 distinct fonts -> cache clears cleanly without unbounded growth and re-populates
    const manyFontsRoot = document.createElement('div')
    manyFontsRoot.getBoundingClientRect = () => makeRect(0, 0, 800, 600)
    for (let i = 0; i < 140; i++) {
      const span = document.createElement('span')
      span.style.fontFamily = 'Inter'
      span.style.fontSize = `${10 + i}px`
      span.textContent = 'X'
      span.getBoundingClientRect = () => makeRect(10, 10, 50, 20)
      manyFontsRoot.appendChild(span)
    }
    document.body.appendChild(manyFontsRoot)
    ctx2dCounts.measureText = 0
    drawDom(baseCtx, manyFontsRoot, {
      origin: { left: 0, top: 0 },
      region: { left: 0, top: 0, right: 800, bottom: 600 },
    })
    expect(ctx2dCounts.measureText).toBe(280) // 140 distinct font sizes * 2 calls

    // Last font (149px) remains cached -> 0 measureText calls
    const probeRecent = document.createElement('div')
    probeRecent.getBoundingClientRect = () => makeRect(0, 0, 200, 100)
    const recentSpan = document.createElement('span')
    recentSpan.style.fontFamily = 'Inter'
    recentSpan.style.fontSize = '149px'
    recentSpan.textContent = 'X'
    recentSpan.getBoundingClientRect = () => makeRect(10, 10, 50, 20)
    probeRecent.appendChild(recentSpan)
    document.body.appendChild(probeRecent)
    ctx2dCounts.measureText = 0
    drawDom(baseCtx, probeRecent, { origin: { left: 0, top: 0 }, region: { left: 0, top: 0, right: 200, bottom: 100 } })
    expect(ctx2dCounts.measureText).toBe(0)

    // Oldest font (10px) was evicted when cache reached MAX=128 -> re-measures (2 calls)
    recentSpan.style.fontSize = '10px'
    ctx2dCounts.measureText = 0
    drawDom(baseCtx, probeRecent, { origin: { left: 0, top: 0 }, region: { left: 0, top: 0, right: 200, bottom: 100 } })
    expect(ctx2dCounts.measureText).toBe(2)

    root.remove()
    textRoot.remove()
    manyFontsRoot.remove()
    probeRecent.remove()
  })

  it('Harsh condition 1 (2,000-node DOM): drawDom prunes off-screen siblings before getComputedStyle', () => {
    const root = document.createElement('div')
    root.getBoundingClientRect = () => makeRect(0, 0, 1280, 40000)
    for (let i = 0; i < 2000; i++) {
      const row = document.createElement('div')
      row.style.backgroundColor = 'rgb(245, 245, 247)'
      row.getBoundingClientRect = () => makeRect(0, i * 20, 600, 18)
      root.appendChild(row)
    }
    document.body.appendChild(root)

    const gcsSpy = vi.spyOn(window, 'getComputedStyle')
    const canvas = document.createElement('canvas')
    const ctx = createMockCanvas2D(canvas, ctx2dCounts)

    drawDom(ctx, root, {
      origin: { left: 0, top: 0 },
      region: { left: 0, top: 0, right: 600, bottom: 60 }, // Only 3 rows intersect!
    })

    // Without BBox-first culling, getComputedStyle ran >= 2,001 times; with culling, <= 10!
    expect(gcsSpy.mock.calls.length).toBeLessThan(15)
    root.remove()
  })

  it('Harsh condition 2 (Slow device frame jitter + high-rate pointermove): 0 snapshot storm and stable frame stepping', async () => {
    const { getGlassEngine } = await import('../components/liquid-glass/engine')
    const engine = getGlassEngine()!

    const host = document.createElement('div')
    const canvas = document.createElement('canvas')
    host.appendChild(canvas)
    document.body.appendChild(host)

    let paints = 0
    const view = {
      canvas,
      ctx: canvas.getContext('2d')!,
      dirty: true,
      visible: true,
      button: true,
      step: () => false,
      lens: () => ({
        left: 0, top: 0, width: 100, height: 40, unit: 0.5, cx: 50, cy: 20, hx: 45, hy: 18,
        radius: 20, bodyX: 0, bevel: 40, shadow: 0.1, shadowSoftness: 34, shadowOffset: 22, strength: 1,
        color: [1, 1, 1] as [number, number, number], surface: [1, 1, 1] as [number, number, number],
        edgeClear: 0.2, cursorLight: true, pointerLight: false, screenX: 100, screenY: 40,
        refraction: {
          paint: () => {
            paints += 1
          },
          refract: 40, magnify: 0, dispersion: 0.12, blurCenter: 0.35, blurEdge: 2.2, frost: 0.76, blur: 6,
        },
      }),
      lost: () => {},
    }
    engine.add(view)
    flushRaf(10)
    expect(paints).toBe(1)

    // Simulate slow-device 250ms–400ms frame stalls interleaved with rapid 120Hz mouse jitter
    const texBefore = glCounts.texSubImage2D
    let clock = 100
    for (let burst = 0; burst < 12; burst++) {
      for (let j = 0; j < 6; j++) {
        window.dispatchEvent(makePointerEvent('pointermove', { clientX: 80 + burst * 30 + j * 4, clientY: 120 + j * 9 }))
      }
      clock += burst % 2 === 0 ? 310 : 140
      flushRaf(clock)
    }

    expect(paints).toBe(1)
    expect(glCounts.texSubImage2D).toBe(texBefore)
    engine.remove(view)
    host.remove()
  })

  it('Harsh condition 3 (Rapid theme flipping + concurrent scroll): resolveColor invalidates cleanly and scoped backdrop blocks unrelated scroll storm', async () => {
    const { getGlassEngine } = await import('../components/liquid-glass/engine')
    const { GlassLayer } = await import('../components/liquid-glass/glass-layer')
    const engine = getGlassEngine()!

    const header = document.createElement('header')
    const scroller = document.createElement('div')
    scroller.getBoundingClientRect = () => makeRect(0, 30, 600, 600)
    document.body.append(header, scroller)

    const { unmount } = render(
      <div data-glass-host="" style={{ width: 100, height: 40 }}>
        <GlassLayer material="clear" tint={0.76} blur={6} backdrop="header" />
      </div>,
      { container: header },
    )
    const canvas = header.querySelector('canvas')!
    canvas.getBoundingClientRect = () => makeRect(10, 8, 120, 86)
    flushRaf(16)

    const wakeSpy = vi.spyOn(engine, 'wake')
    let isDark = false
    probeResolver = () => (isDark ? [21, 24, 30, 255] : [255, 255, 255, 255])

    for (let i = 0; i < 6; i++) {
      isDark = i % 2 === 1
      document.documentElement.setAttribute('data-theme', isDark ? 'dark' : 'light')
      const resolved = engine.resolveColor('var(--surface)')
      expect(resolved[0]).toBeCloseTo(isDark ? 21 / 255 : 1, 5)

      // Concurrent unrelated scroll events during theme switching must NOT wake header glass
      wakeSpy.mockClear()
      scroller.dispatchEvent(new Event('scroll', { bubbles: false }))
      expect(wakeSpy).toHaveBeenCalledTimes(0)
    }

    unmount()
    header.remove()
    scroller.remove()
  })

  it('Harsh condition 4 (Abrupt unmount before async runtime init & full teardown): zero leaked views, textures, or pending rAFs', async () => {
    const { Switch } = await import('../components/liquid-glass/controls/Switch')

    // Mount and immediately unmount BEFORE dynamic import('./runtime') microtasks finish
    const renders = Array.from({ length: 5 }, (_, i) => render(<Switch key={i} checked={i % 2 === 0} label={`Fast-${i}`} />))
    for (const r of renders) r.unmount()

    // Let all pending import('./runtime').then(...) chains settle -> every late view must self-dispose!
    await new Promise((resolve) => setTimeout(resolve, 20))
    await act(async () => {
      flushRaf(100)
    })

    // Zero active views -> global events schedule 0 rAFs
    const rafBefore = rafScheduledCount
    window.dispatchEvent(makePointerEvent('pointermove', { clientX: 250, clientY: 250 }))
    window.dispatchEvent(new Event('scroll'))
    window.dispatchEvent(new KeyboardEvent('keydown', { key: ' ' }))
    expect(rafScheduledCount).toBe(rafBefore)
    expect(rafQueue.size).toBe(0)
    expect(rafCancelledCount).toBeGreaterThanOrEqual(0)
  })

  it('dom-snapshot.ts: preserves found.pinned for off-region fixed/sticky siblings & fixed descendants escaping overflow containers', () => {
    const styleEl = document.createElement('style')
    styleEl.textContent = '.r4-sticky-hdr { position: sticky; top: 0; }'
    document.head.appendChild(styleEl)

    const root = document.createElement('div')
    root.getBoundingClientRect = () => makeRect(0, 0, 1000, 15000)

    // 1. Sticky header outside region (y: 0..56, inside viewport) styled via CSS rule only (no inline style)
    const stickyHeader = document.createElement('header')
    stickyHeader.className = 'r4-sticky-hdr'
    stickyHeader.getBoundingClientRect = () => makeRect(0, 0, 800, 56)

    // 2. Fixed toolbar outside region (y: 680..728, inside viewport)
    const fixedBar = document.createElement('div')
    fixedBar.style.position = 'fixed'
    fixedBar.getBoundingClientRect = () => makeRect(0, 680, 800, 48)

    // 3. Inline fixed element outside viewport (y: 1400..1440)
    const offscreenInlineFixed = document.createElement('div')
    offscreenInlineFixed.style.position = 'fixed'
    offscreenInlineFixed.getBoundingClientRect = () => makeRect(0, 1400, 200, 40)

    // 4. data-glass-skip subtree hosting a fixed child -> MUST NOT be scanned or added to found.pinned
    const skippedBox = document.createElement('div')
    skippedBox.setAttribute('data-glass-skip', '')
    skippedBox.getBoundingClientRect = () => makeRect(0, 10, 200, 40)
    const skippedFixed = document.createElement('div')
    skippedFixed.style.position = 'fixed'
    skippedFixed.getBoundingClientRect = () => makeRect(0, 10, 200, 40)
    skippedBox.appendChild(skippedFixed)

    // 5. Overflow:hidden container (NO fixed containing block) with a clipped-out wrapper hosting a fixed grandchild
    const overflowNoCB = document.createElement('div')
    overflowNoCB.style.overflow = 'hidden'
    overflowNoCB.getBoundingClientRect = () => makeRect(0, 280, 400, 40) // Clips to y: 280..320

    const clippedWrapper = document.createElement('div')
    clippedWrapper.getBoundingClientRect = () => makeRect(0, 340, 400, 50) // Outside nextClip (280..320), inside region (300..420)
    const escapingGrandchild = document.createElement('div')
    escapingGrandchild.style.position = 'fixed'
    escapingGrandchild.style.backgroundColor = 'rgb(11, 222, 33)'
    escapingGrandchild.getBoundingClientRect = () => makeRect(20, 350, 80, 30)
    clippedWrapper.appendChild(escapingGrandchild)
    overflowNoCB.appendChild(clippedWrapper)

    // 6. Overflow:hidden container WITH transform (establishes fixed containing block) -> fixed grandchild stays clipped out
    const overflowWithCB = document.createElement('div')
    overflowWithCB.style.overflow = 'hidden'
    overflowWithCB.style.transform = 'translateZ(0)'
    overflowWithCB.getBoundingClientRect = () => makeRect(420, 280, 300, 40)

    const trappedWrapper = document.createElement('div')
    trappedWrapper.getBoundingClientRect = () => makeRect(420, 340, 300, 50)
    const trappedFixed = document.createElement('div')
    trappedFixed.style.position = 'fixed'
    trappedFixed.style.backgroundColor = 'rgb(222, 33, 44)'
    trappedFixed.getBoundingClientRect = () => makeRect(440, 350, 80, 30)
    trappedWrapper.appendChild(trappedFixed)
    overflowWithCB.appendChild(trappedWrapper)

    // 7. 500 off-viewport list rows below innerHeight -> still pruned before getComputedStyle even when found is passed!
    const offscreenRows: HTMLDivElement[] = []
    for (let i = 0; i < 500; i++) {
      const row = document.createElement('div')
      row.getBoundingClientRect = () => makeRect(0, 2000 + i * 24, 600, 20)
      offscreenRows.push(row)
    }

    root.append(stickyHeader, fixedBar, offscreenInlineFixed, skippedBox, overflowNoCB, overflowWithCB, ...offscreenRows)
    document.body.appendChild(root)

    const paintedColors: string[] = []
    const canvas = document.createElement('canvas')
    const baseCtx = createMockCanvas2D(canvas, ctx2dCounts)
    const ctx = new Proxy(baseCtx, {
      get(target, prop, receiver) {
        if (prop === 'fill') {
          return () => {
            paintedColors.push(String(target.fillStyle))
          }
        }
        return Reflect.get(target, prop, receiver)
      },
    })

    const gcsSpy = vi.spyOn(window, 'getComputedStyle')
    const found = { pinned: [] as Element[], touched: false, loose: false }
    const region = { left: 0, top: 300, right: 800, bottom: 420 }
    drawDom(ctx, root, {
      origin: { left: 0, top: 300 },
      region,
      pinnedIn: region,
      skip: (el) => el.hasAttribute('data-glass-skip'),
      found,
    })

    expect(found.pinned).toContain(stickyHeader)
    expect(found.pinned).toContain(fixedBar)
    expect(found.pinned).toContain(offscreenInlineFixed)
    expect(found.pinned).toContain(escapingGrandchild)
    expect(found.pinned).not.toContain(skippedFixed)
    expect(found.pinned).not.toContain(trappedFixed)
    expect(found.touched).toBe(true) // escapingGrandchild painted inside region

    expect(paintedColors).toContain('rgb(11, 222, 33)')
    expect(paintedColors).not.toContain('rgb(222, 33, 44)')

    // 500 off-viewport rows must NOT trigger getComputedStyle!
    expect(gcsSpy.mock.calls.length).toBeLessThan(30)

    root.remove()
    styleEl.remove()
  })

  it('TranscriptPane bottom GlassInput preserves full-page refraction through top 32% transparent veil (no backdrop=".vera-bottom-veil")', async () => {
    const { getGlassEngine } = await import('../components/liquid-glass/engine')
    const engine = getGlassEngine()!
    const meeting: MeetingRecord = { id: 'syn-m-veil', title: 'Synthetic Veil Meeting', state: 'active' }

    const { container, unmount } = render(
      <TranscriptPane
        meeting={meeting}
        effectiveTheme="light"
        segments={[]}
        questions={[]}
        hasMoreOlder={false}
        showingOlderPage={false}
        loadingOlder={false}
        followLatest={true}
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
      />,
    )

    const scroller = container.querySelector('#transcript-scroller') as HTMLElement | null
    const veil = container.querySelector('.vera-bottom-veil') as HTMLElement | null
    const composerCanvas = veil?.querySelector('canvas') as HTMLCanvasElement | null
    expect(veil).not.toBeNull()
    expect(composerCanvas).not.toBeNull()

    if (scroller && composerCanvas) {
      scroller.getBoundingClientRect = () => makeRect(0, 60, 600, 700)
      composerCanvas.getBoundingClientRect = () => makeRect(20, 680, 420, 56)
      flushRaf(100)
      const wakeSpy = vi.spyOn(engine, 'wake')
      scroller.dispatchEvent(new Event('scroll', { bubbles: false }))
      // Because composer GlassInput is NOT restricted to backdrop=".vera-bottom-veil",
      // scrolling the underlying transcript scroller wakes the glass to refresh refraction!
      expect(wakeSpy).toHaveBeenCalledTimes(1)
    }

    unmount()
  })
})
