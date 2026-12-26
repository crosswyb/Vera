'use client'

import { useCallback, useEffect, useRef } from 'react'

import type { GlassViewHandle, GlassViewSpec, GlassViewStats } from './runtime'

/**
 * Registers a canvas with the shared glass renderer. The spec is read fresh every
 * frame, so callers keep animation state in refs and simply return a new spec.
 */
export function useGlassCanvas(spec: GlassViewSpec, deps?: readonly unknown[]) {
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const specRef = useRef(spec)
  specRef.current = spec
  const handle = useRef<GlassViewHandle | null>(null)
  const committedSig = useRef<readonly unknown[] | null>(null)
  const version = useRef(0)

  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    let disposed = false
    // The renderer loads lazily: it is the control's own chunk, fetched when one is on the page.
    import('./runtime')
      .then(({ getGlassRuntime }) => getGlassRuntime())
      .then((runtime) => runtime.createView(canvas, () => specRef.current))
      .then((view) => {
        if (disposed) view.dispose()
        else handle.current = view
      })
      .catch((error) => console.warn('Liquid glass renderer unavailable', error))
    return () => {
      disposed = true
      handle.current?.dispose()
      handle.current = null
      committedSig.current = null
    }
  }, [])

  const sig: readonly unknown[] = deps
    ? [spec.width, spec.height, spec.unit, spec.fgUnderLens, spec.cursorLight, spec.alwaysRender, ...deps]
    : [spec.width, spec.height, spec.unit, spec.fgUnderLens, spec.cursorLight, spec.alwaysRender]
  const prev = committedSig.current
  const changed =
    prev !== null && (prev.length !== sig.length || sig.some((value, i) => !Object.is(value, prev[i])))
  const trigger = changed ? version.current + 1 : version.current

  // Only repaint when visual spec inputs or caller visual deps change (initial mount paints via createView).
  useEffect(() => {
    const first = committedSig.current === null
    committedSig.current = sig
    if (first) return
    version.current = trigger
    handle.current?.invalidate()
  }, [trigger])

  const invalidate = useCallback(() => handle.current?.invalidate(), [])
  /** Running totals of GPU passes for this canvas (zero until the renderer is up). */
  const stats = useCallback((): GlassViewStats => handle.current?.stats() ?? { renders: 0, ms: 0 }, [])
  return { canvasRef, invalidate, stats }
}
