import { act, cleanup, render } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import * as engine from '../components/liquid-glass/engine'
import { GlassLens } from '../components/liquid-glass/glass-lens'

const originalFonts = Object.getOwnPropertyDescriptor(document, 'fonts')

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  if (originalFonts) Object.defineProperty(document, 'fonts', originalFonts)
  else Reflect.deleteProperty(document, 'fonts')
})

async function movingLens() {
  const fonts = new EventTarget()
  Object.defineProperty(document, 'fonts', { value: fonts, configurable: true })
  let view!: engine.GlassView
  const wake = vi.fn()
  vi.spyOn(engine, 'getGlassEngine').mockReturnValue({
    add: (v: engine.GlassView) => { view = v },
    remove: vi.fn(), wake, light: vi.fn(), lit: () => true, resolveColor: () => [1, 1, 1, 1],
  } as unknown as engine.GlassEngine)
  vi.stubGlobal('IntersectionObserver', class {
    constructor(private notify: IntersectionObserverCallback) {}
    observe() {
      this.notify([{ isIntersecting: true } as IntersectionObserverEntry], this as unknown as IntersectionObserver)
    }
    disconnect() {}
  })
  const context = {
    canvas: { width: 400, height: 120 },
    clearRect: vi.fn(), translate: vi.fn(), beginPath: vi.fn(), roundRect: vi.fn(),
    fill: vi.fn(), stroke: vi.fn(), drawImage: vi.fn(), fillText: vi.fn(),
    measureText: vi.fn(() => ({ fontBoundingBoxAscent: 10, fontBoundingBoxDescent: 3 })),
  }
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(context as never)
  vi.spyOn(document, 'createRange').mockImplementation(() => ({
    selectNodeContents: () => {}, getBoundingClientRect: () => new DOMRect(12, 6, 40, 16),
  }) as unknown as Range)
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    return new DOMRect(this.id === 'right' ? 112 : 4, 4, 100, 28)
  })
  const tabs = (right: boolean, caption: string) => (
    <div role="radiogroup">
      <GlassLens value={right ? 'b' : 'a'} />
      <button role="radio" aria-checked={!right}>
        {!right && <span data-glass-highlight="" />}
        <span>{caption}</span>
      </button>
      <button role="radio" aria-checked={right} id="right">
        {right && <span data-glass-highlight="" />}
        <span>查证</span>
      </button>
    </div>
  )
  const { rerender, unmount } = render(tabs(false, '全部'))
  rerender(tabs(true, '全部'))
  await act(async () => {})
  function paint(refresh = false) {
    const lens = view.lens(refresh)
    expect(lens?.refraction).toBeDefined()
    const painter = lens!.refraction!.paint
    expect(painter.length).toBe(2)
    return painter(context as unknown as CanvasRenderingContext2D, context as unknown as CanvasRenderingContext2D)
  }
  for (let i = 0; i < 144; i++) {
    view.step(1 / 120, false)
    expect(paint()).toBe(i === 0)
  }
  view.dirty = false
  wake.mockClear()
  return { fonts, view, wake, paint, unmount, context, rename: () => rerender(tabs(true, '全部 42')) }
}

it('redraws the option textures exactly once when the engine requests an inherited theme refresh', async () => {
  const { paint } = await movingLens()
  expect(paint(true)).toBe(true)
  expect(paint()).toBe(false)
})

it('wakes a settled lit lens on a caption change and paints the updated text once', async () => {
  const { wake, view, rename, paint, context } = await movingLens()
  await act(async () => rename())
  expect(view.dirty || view.repaint).toBe(true)
  expect(wake).toHaveBeenCalled()
  expect(paint()).toBe(true)
  expect(context.fillText).toHaveBeenCalledWith('全部 42', expect.any(Number), expect.any(Number))
  expect(paint()).toBe(false)
})

it('evicts cached option text after fonts load even when the host size is unchanged, until unmount', async () => {
  const { fonts, wake, view, paint, unmount } = await movingLens()
  fonts.dispatchEvent(new Event('loadingdone'))
  expect(view.dirty || view.repaint).toBe(true)
  expect(wake).toHaveBeenCalled()
  expect(paint()).toBe(true)
  expect(paint()).toBe(false)
  unmount()
  wake.mockClear()
  fonts.dispatchEvent(new Event('loadingdone'))
  expect(wake).not.toHaveBeenCalled()
})
