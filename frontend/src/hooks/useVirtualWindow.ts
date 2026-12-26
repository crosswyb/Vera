import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { flushSync } from 'react-dom'

export interface UseVirtualWindowOptions {
  count: number
  estimateSize: number
  scrollRef: React.RefObject<HTMLElement | null>
  listRef?: React.RefObject<HTMLElement | null>
  overscan?: number
  threshold?: number
  resetKey?: string | number
  measureVariable?: boolean
  getItemKey?: (index: number) => string
  pinnedIndex?: number | null
  initialAlign?: 'top' | 'bottom'
  viewportHeightOverride?: number
}

export interface VirtualWindowResult {
  isVirtualized: boolean
  startIndex: number
  endIndex: number
  paddingTop: number
  paddingBottom: number
  totalHeight: number
  measureItem: (key: string, el: HTMLElement | null) => void
  scrollToIndex: (
    index: number,
    opts?: { align?: 'start' | 'center' | 'end'; sync?: boolean },
  ) => void
  scrollToEnd: () => void
}

function readInitialViewportHeight(override?: number): number {
  if (typeof override === 'number' && override > 0) return override
  if (typeof document !== 'undefined') {
    const docHeight = document.documentElement?.clientHeight ?? 0
    if (docHeight > 0) return Math.min(docHeight, 900)
  }
  return 0
}

function binarySearchOffset(offsets: Float64Array, count: number, target: number): number {
  let lo = 0
  let hi = count - 1
  while (lo < hi) {
    const mid = (lo + hi) >>> 1
    if (offsets[mid + 1] <= target) {
      lo = mid + 1
    } else {
      hi = mid
    }
  }
  return lo
}

export function useVirtualWindow({
  count,
  estimateSize,
  scrollRef,
  listRef,
  overscan = 8,
  threshold = 80,
  resetKey,
  measureVariable = false,
  getItemKey,
  pinnedIndex = null,
  initialAlign = 'top',
  viewportHeightOverride,
}: UseVirtualWindowOptions): VirtualWindowResult {
  const [viewportHeight, setViewportHeight] = useState<number>(() =>
    readInitialViewportHeight(viewportHeightOverride),
  )
  const [measureVersion, setMeasureVersion] = useState(0)

  const sizeCacheRef = useRef<Map<string, number>>(new Map())
  const scrollTopRef = useRef(0)
  const hasScrolledRef = useRef(false)
  const prevResetKeyRef = useRef(resetKey)
  const pendingMeasureRef = useRef(false)

  // Clear variable height cache & scroll state synchronously when resetKey changes
  if (prevResetKeyRef.current !== resetKey) {
    prevResetKeyRef.current = resetKey
    sizeCacheRef.current.clear()
    scrollTopRef.current = 0
    hasScrolledRef.current = false
  }

  const effectiveViewport =
    typeof viewportHeightOverride === 'number' && viewportHeightOverride > 0
      ? viewportHeightOverride
      : viewportHeight
  const isVirtualized = count > threshold && effectiveViewport > 0

  // Compute prefix offsets for variable-size mode only once actual measurements exist (O(1) on mount)
  const offsets = useMemo(() => {
    if (!isVirtualized || !measureVariable || sizeCacheRef.current.size === 0) return null
    const arr = new Float64Array(count + 1)
    const cache = sizeCacheRef.current
    let sum = 0
    for (let i = 0; i < count; i++) {
      arr[i] = sum
      const key = getItemKey ? getItemKey(i) : String(i)
      sum += cache.get(key) ?? estimateSize
    }
    arr[count] = sum
    return arr
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isVirtualized, measureVariable, count, estimateSize, getItemKey, measureVersion, resetKey])

  const totalHeight = useMemo(() => {
    if (!isVirtualized) return 0
    if (offsets) return offsets[count] ?? 0
    return count * estimateSize
  }, [isVirtualized, offsets, count, estimateSize])

  const getItemOffset = useCallback(
    (idx: number) => {
      if (idx <= 0) return 0
      if (idx >= count) return totalHeight
      if (offsets) return offsets[idx]
      return idx * estimateSize
    },
    [count, totalHeight, offsets, estimateSize],
  )

  const getItemSize = useCallback(
    (idx: number) => {
      if (offsets) return (offsets[idx + 1] ?? totalHeight) - (offsets[idx] ?? 0)
      return estimateSize
    },
    [offsets, totalHeight, estimateSize],
  )

  const computeRange = useCallback(
    (rawScrollTop: number, vpHeight: number, pin: number | null): [number, number] => {
      if (count <= 0) return [0, 0]
      if (count <= threshold || vpHeight <= 0) return [0, count]

      const listOffset = listRef?.current ? listRef.current.offsetTop : 0
      const relTop = Math.max(0, rawScrollTop - listOffset)

      let start: number
      let end: number

      if (!hasScrolledRef.current && initialAlign === 'bottom' && rawScrollTop === 0) {
        const visibleCount = Math.ceil(vpHeight / Math.max(16, estimateSize)) + overscan
        start = Math.max(0, count - visibleCount)
        end = count
      } else if (offsets) {
        const firstVisible = binarySearchOffset(offsets, count, relTop)
        const lastVisible = binarySearchOffset(offsets, count, relTop + vpHeight)
        start = Math.max(0, firstVisible - overscan)
        end = Math.min(count, lastVisible + 1 + overscan)
      } else {
        const firstVisible = Math.floor(relTop / estimateSize)
        const lastVisible = Math.floor((relTop + vpHeight) / estimateSize)
        start = Math.max(0, firstVisible - overscan)
        end = Math.min(count, lastVisible + 1 + overscan)
      }

      if (pin !== null && pin >= 0 && pin < count) {
        if (pin < start || pin >= end) {
          const half = Math.max(overscan, Math.ceil(vpHeight / Math.max(16, estimateSize) / 2))
          start = Math.max(0, pin - half)
          end = Math.min(count, pin + half + 1)
        }
      }

      return [start, end]
    },
    [count, threshold, listRef, initialAlign, estimateSize, overscan, offsets],
  )

  const [range, setRange] = useState<[number, number]>(() =>
    computeRange(scrollTopRef.current, effectiveViewport, pinnedIndex),
  )
  const rangeRef = useRef(range)
  rangeRef.current = range

  // Keep range clamped and in sync when count / viewport / pinnedIndex / resetKey changes
  const clampedRange = useMemo<[number, number]>(() => {
    if (!isVirtualized) return [0, count]
    if (count === 0) return [0, 0]
    let [s, e] = range
    if (s > count || e > count || s >= e) {
      return computeRange(scrollTopRef.current, effectiveViewport, pinnedIndex)
    }
    if (pinnedIndex !== null && pinnedIndex >= 0 && pinnedIndex < count) {
      if (pinnedIndex < s || pinnedIndex >= e) {
        return computeRange(scrollTopRef.current, effectiveViewport, pinnedIndex)
      }
    }
    // When aligned to bottom and not scrolled away, keep tail covered as new items append
    if (!hasScrolledRef.current && initialAlign === 'bottom' && e < count) {
      return computeRange(scrollTopRef.current, effectiveViewport, pinnedIndex)
    }
    return [s, e]
  }, [isVirtualized, count, range, computeRange, effectiveViewport, pinnedIndex, initialAlign])

  // Sync range state when clampedRange diverges (e.g. resetKey change or count shrink)
  useLayoutEffect(() => {
    if (clampedRange[0] !== rangeRef.current[0] || clampedRange[1] !== rangeRef.current[1]) {
      setRange(clampedRange)
    }
  }, [clampedRange])

  // Measure real container viewport height & observe resize
  useLayoutEffect(() => {
    const el = scrollRef.current
    if (!el) return
    const updateHeight = () => {
      const measured = el.clientHeight
      if (measured > 0) {
        setViewportHeight((prev) => (prev === measured ? prev : measured))
      } else if (typeof viewportHeightOverride === 'number' && viewportHeightOverride > 0) {
        setViewportHeight(viewportHeightOverride)
      } else {
        const docH = typeof document !== 'undefined' ? (document.documentElement?.clientHeight ?? 0) : 0
        setViewportHeight((prev) => {
          if (docH <= 0) return 0
          return prev > 0 ? prev : Math.min(docH, 900)
        })
      }
    }
    updateHeight()
    if (typeof ResizeObserver !== 'undefined') {
      const ro = new ResizeObserver(updateHeight)
      ro.observe(el)
      return () => ro.disconnect()
    }
    return undefined
  }, [scrollRef, viewportHeightOverride])

  // Attach passive scroll listener
  useEffect(() => {
    const el = scrollRef.current
    if (!el || !isVirtualized) return
    const onScroll = () => {
      const nextTop = el.scrollTop
      scrollTopRef.current = nextTop
      hasScrolledRef.current = true
      const [nextStart, nextEnd] = computeRange(nextTop, effectiveViewport, null)
      if (nextStart !== rangeRef.current[0] || nextEnd !== rangeRef.current[1]) {
        setRange([nextStart, nextEnd])
      }
    }
    el.addEventListener('scroll', onScroll, { passive: true })
    return () => el.removeEventListener('scroll', onScroll)
  }, [scrollRef, isVirtualized, computeRange, effectiveViewport])

  const measureItem = useCallback(
    (key: string, el: HTMLElement | null) => {
      if (!measureVariable || !el || !isVirtualized) return
      const h = el.offsetHeight || Math.round(el.getBoundingClientRect().height)
      if (h <= 0) return
      const prev = sizeCacheRef.current.get(key)
      if (prev !== undefined && Math.abs(prev - h) <= 1) return
      if (sizeCacheRef.current.size > 16_000) {
        sizeCacheRef.current.clear()
      }
      sizeCacheRef.current.set(key, h)
      if (!pendingMeasureRef.current) {
        pendingMeasureRef.current = true
        queueMicrotask(() => {
          pendingMeasureRef.current = false
          setMeasureVersion((v) => v + 1)
        })
      }
    },
    [measureVariable, isVirtualized],
  )

  const scrollToIndex = useCallback(
    (index: number, opts?: { align?: 'start' | 'center' | 'end'; sync?: boolean }) => {
      if (count <= 0) return
      const clampedIdx = Math.max(0, Math.min(count - 1, index))
      const el = scrollRef.current
      const listOffset = listRef?.current ? listRef.current.offsetTop : 0
      const itemTop = getItemOffset(clampedIdx)
      const itemSize = getItemSize(clampedIdx)
      const align = opts?.align ?? 'center'
      let targetScrollTop = listOffset + itemTop
      if (align === 'center' && effectiveViewport > 0) {
        targetScrollTop = Math.max(0, listOffset + itemTop - Math.max(0, effectiveViewport - itemSize) / 2)
      } else if (align === 'end' && effectiveViewport > 0) {
        targetScrollTop = Math.max(0, listOffset + itemTop + itemSize - effectiveViewport)
      }
      scrollTopRef.current = targetScrollTop
      hasScrolledRef.current = true
      if (el) {
        el.scrollTop = targetScrollTop
      }
      if (!isVirtualized) return
      const [nextStart, nextEnd] = computeRange(targetScrollTop, effectiveViewport, clampedIdx)
      const apply = () => {
        if (nextStart !== rangeRef.current[0] || nextEnd !== rangeRef.current[1]) {
          rangeRef.current = [nextStart, nextEnd]
          setRange([nextStart, nextEnd])
        }
      }
      if (opts?.sync) {
        try {
          flushSync(apply)
        } catch {
          apply()
        }
      } else {
        apply()
      }
    },
    [count, scrollRef, listRef, getItemOffset, getItemSize, effectiveViewport, isVirtualized, computeRange],
  )

  const scrollToEnd = useCallback(() => {
    const el = scrollRef.current
    if (!isVirtualized) {
      if (el) el.scrollTop = el.scrollHeight
      return
    }
    const targetTop = Math.max(0, totalHeight - effectiveViewport)
    scrollTopRef.current = targetTop
    hasScrolledRef.current = true
    if (el) {
      el.scrollTop = Math.max(el.scrollHeight, totalHeight)
    }
    const [nextStart, nextEnd] = computeRange(targetTop, effectiveViewport, null)
    if (nextStart !== rangeRef.current[0] || nextEnd !== rangeRef.current[1]) {
      setRange([nextStart, nextEnd])
    }
  }, [scrollRef, isVirtualized, totalHeight, effectiveViewport, computeRange])

  const [startIndex, endIndex] = clampedRange
  const paddingTop = isVirtualized ? getItemOffset(startIndex) : 0
  const paddingBottom = isVirtualized ? Math.max(0, totalHeight - getItemOffset(endIndex)) : 0

  return {
    isVirtualized,
    startIndex,
    endIndex,
    paddingTop,
    paddingBottom,
    totalHeight,
    measureItem,
    scrollToIndex,
    scrollToEnd,
  }
}
