import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { flushSync } from 'react-dom'

const DEFAULT_FALLBACK_VIEWPORT_HEIGHT = 640
const MAX_SIZE_CACHE_ENTRIES = 24_000
const EVICT_TARGET_CACHE_ENTRIES = 21_600
const MAX_REF_CALLBACK_CACHE = 2_048

export interface UseVirtualWindowOptions {
  count: number
  estimateSize: number
  itemGap?: number
  scrollRef?: React.RefObject<HTMLElement | null>
  listRef?: React.RefObject<HTMLElement | null>
  overscan?: number
  threshold?: number
  resetKey?: string | number
  /** A sibling may share this scroll container and own its reset position. */
  resetScroll?: boolean
  measureVariable?: boolean
  getItemKey?: (index: number) => string
  /**
   * Optional one-shot locate target. Only triggers scroll/window placement ONCE
   * per unique `locateKey` when `locateIndex` is a valid index in `[0, count)`.
   * Never hijacks subsequent user scrolling.
   */
  locateIndex?: number | null
  locateKey?: string | number | null
  locateAlign?: 'start' | 'center' | 'end'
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
  /** Measured or estimated offset for an extra mounted span, e.g. a text selection. */
  getItemOffset: (index: number) => number
  /** Callback ref to bind the scroll container (handles conditional mount/unmount). */
  scrollRef: (el: HTMLElement | null) => void
  /** Stable per-key callback ref registrar backed by a shared ResizeObserver. */
  getItemRef: (key: string) => (el: HTMLElement | null) => void
  /** Backwards-compatible measurement helper. */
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
  return DEFAULT_FALLBACK_VIEWPORT_HEIGHT
}

function readElementHeight(el: HTMLElement): number {
  const offsetH = el.offsetHeight
  if (offsetH > 0) return offsetH
  const rectH = el.getBoundingClientRect().height
  return rectH > 0 ? Math.round(rectH) : 0
}

// A scroller can contain more than one window. A header or an earlier group can
// move this list without resizing either the list or the scroller. Observe only
// the siblings before it at each level, never the rows changing inside it.
function watchListOrigin(list: HTMLElement, scroller: HTMLElement, refresh: () => void) {
  const path: Element[] = []
  for (let child: Element | null = list; child !== scroller; child = child.parentElement) {
    if (!child) return
    path.push(child)
  }
  if (!path.length) return
  let sizes: ResizeObserver | undefined
  const bindSiblings = () => {
    if (typeof ResizeObserver === 'undefined') return
    sizes?.disconnect()
    for (const child of path) {
      for (let node = child.previousElementSibling; node; node = node.previousElementSibling) {
        sizes ??= new ResizeObserver(refresh)
        sizes.observe(node, { box: 'border-box' })
      }
    }
  }
  bindSiblings()
  const children = typeof MutationObserver === 'undefined' ? null : new MutationObserver(() => {
    bindSiblings()
    refresh()
  })
  for (const child of path) children?.observe(child.parentElement!, { childList: true })
  return () => {
    sizes?.disconnect()
    children?.disconnect()
  }
}

function nextPow2(n: number): number {
  let p = 16
  while (p < n) p <<= 1
  return p
}

/**
 * 1-indexed Binary Indexed Tree (Fenwick Tree) storing positive per-item stride
 * heights `size(i) + gap`. Supports O(N) linear construction, O(log N) point
 * updates, O(log N) amortized tail append, O(log N) prefix offset lookup, and
 * O(log N) binary-lifting lower-bound search.
 */
export class FenwickOffsets {
  private values: Float64Array
  private tree: Float64Array
  private cap: number
  private _length: number
  private _gap: number
  private _totalStride: number

  constructor(initialCapacity = 256) {
    this.cap = nextPow2(initialCapacity)
    this.values = new Float64Array(this.cap)
    this.tree = new Float64Array(this.cap + 1)
    this._length = 0
    this._gap = 0
    this._totalStride = 0
  }

  get length(): number {
    return this._length
  }

  get totalHeight(): number {
    if (this._length <= 0) return 0
    return Math.max(0, this._totalStride - this._gap)
  }

  /** Build from scratch in O(cap) linear time, maintaining invariant over `[1..cap]`. */
  reset(count: number, gap: number, getSize: (index: number) => number): void {
    this._gap = gap
    this._length = count
    if (count > this.cap) {
      this.cap = nextPow2(count)
      this.values = new Float64Array(this.cap)
      this.tree = new Float64Array(this.cap + 1)
    } else {
      this.values.fill(0, count, this.cap)
      this.tree.fill(0)
    }
    let total = 0
    const values = this.values
    const tree = this.tree
    const cap = this.cap
    for (let i = 0; i < count; i++) {
      const stride = Math.max(1, getSize(i)) + gap
      values[i] = stride
      tree[i + 1] = stride
      total += stride
    }
    for (let ti = 1; ti <= cap; ti++) {
      const parent = ti + (ti & -ti)
      if (parent <= cap) {
        tree[parent] += tree[ti]
      }
    }
    this._totalStride = total
  }

  /** O(log N) point update at 0-based index `idx` with new item height (excluding gap). */
  setSize(idx: number, size: number): void {
    if (idx < 0 || idx >= this._length) return
    const nextStride = Math.max(1, size) + this._gap
    const delta = nextStride - this.values[idx]
    if (delta === 0) return
    this.values[idx] = nextStride
    this._totalStride += delta
    const tree = this.tree
    const cap = this.cap
    for (let i = idx + 1; i <= cap; i += i & -i) {
      tree[i] += delta
    }
  }

  /** O(log N) amortized tail append of one item height (excluding gap). */
  append(size: number): void {
    const idx = this._length
    const nextLen = idx + 1
    const nextStride = Math.max(1, size) + this._gap
    if (nextLen > this.cap) {
      const nextCap = nextPow2(nextLen)
      const nextValues = new Float64Array(nextCap)
      nextValues.set(this.values.subarray(0, idx), 0)
      nextValues[idx] = nextStride
      const nextTree = new Float64Array(nextCap + 1)
      let total = 0
      for (let i = 0; i < nextLen; i++) {
        const v = nextValues[i]
        nextTree[i + 1] = v
        total += v
      }
      for (let ti = 1; ti <= nextCap; ti++) {
        const parent = ti + (ti & -ti)
        if (parent <= nextCap) {
          nextTree[parent] += nextTree[ti]
        }
      }
      this.cap = nextCap
      this.values = nextValues
      this.tree = nextTree
      this._length = nextLen
      this._totalStride = total
      return
    }
    this._length = nextLen
    this.values[idx] = nextStride
    this._totalStride += nextStride
    const tree = this.tree
    const cap = this.cap
    for (let i = idx + 1; i <= cap; i += i & -i) {
      tree[i] += nextStride
    }
  }

  /** Shrink tail down to `nextLen` while preserving the full `[1..cap]` invariant. */
  truncate(nextLen: number): void {
    const target = Math.max(0, nextLen)
    if (target >= this._length) return
    const tree = this.tree
    const values = this.values
    const cap = this.cap
    for (let idx = this._length - 1; idx >= target; idx--) {
      const old = values[idx]
      if (old !== 0) {
        values[idx] = 0
        this._totalStride -= old
        for (let i = idx + 1; i <= cap; i += i & -i) {
          tree[i] -= old
        }
      }
    }
    this._length = target
  }

  /** O(log N) prefix offset of item `idx` (matching `offsets[idx]` for `0 <= idx <= length`). */
  getOffset(idx: number): number {
    if (idx <= 0) return 0
    if (idx >= this._length) return this.totalHeight
    let sum = 0
    const tree = this.tree
    for (let i = idx; i > 0; i -= i & -i) {
      sum += tree[i]
    }
    return sum
  }

  /** O(1) item height (excluding gap) at 0-based index `idx`. */
  getSize(idx: number): number {
    if (idx < 0 || idx >= this._length) return 0
    return Math.max(0, this.values[idx] - this._gap)
  }

  /**
   * O(log N) binary lifting search returning the smallest index `lo` in
   * `[0, length - 1]` such that `getOffset(lo + 1) > target` (or `length - 1`
   * if `target >= getOffset(length - 1)`). Exact match to `binarySearchOffset`.
   */
  findIndex(target: number): number {
    const len = this._length
    if (len <= 1 || target < 0) return 0
    let pos = 0
    let acc = 0
    const tree = this.tree
    for (let step = this.cap; step > 0; step >>= 1) {
      const next = pos + step
      if (next < len && acc + tree[next] <= target) {
        pos = next
        acc += tree[next]
      }
    }
    return pos
  }
}

interface BitState {
  bit: FenwickOffsets
  keys: string[]
  keyToIndex: Map<string, number>
  duplicateKeys: boolean
  estimate: number
  gap: number
  resetKey: string | number | undefined
  lastGetItemKey: ((index: number) => string) | undefined
  valid: boolean
}

export function useVirtualWindow({
  count,
  estimateSize,
  itemGap = 0,
  scrollRef: externalScrollRef,
  listRef,
  overscan = 8,
  threshold = 80,
  resetKey,
  resetScroll = true,
  measureVariable = false,
  getItemKey,
  locateIndex = null,
  locateKey = null,
  locateAlign = 'center',
  initialAlign = 'top',
  viewportHeightOverride,
}: UseVirtualWindowOptions): VirtualWindowResult {
  const [scrollEl, setScrollEl] = useState<HTMLElement | null>(null)
  const [viewportHeight, setViewportHeight] = useState<number>(() =>
    readInitialViewportHeight(viewportHeightOverride),
  )
  const [measureVersion, setMeasureVersion] = useState(0)
  const [, setRange] = useState<[number, number]>([0, 0])

  const scrollElRef = useRef<HTMLElement | null>(null)
  const sizeCacheRef = useRef<Map<string, number>>(new Map())
  const dirtyKeysRef = useRef<Set<string>>(new Set())
  const keyIndexCacheRef = useRef<Map<string, number>>(new Map())
  const mountedIndexMapRef = useRef<Map<string, number>>(new Map())
  const mountedElementsRef = useRef<Map<string, HTMLElement>>(new Map())
  const elementToKeyRef = useRef<WeakMap<HTMLElement, string>>(new WeakMap())
  const itemRefCallbacksRef = useRef<Map<string, (el: HTMLElement | null) => void>>(new Map())
  const itemResizeObserverRef = useRef<ResizeObserver | null>(null)
  const bitStateRef = useRef<BitState | null>(null)
  if (!bitStateRef.current) {
    bitStateRef.current = {
      bit: new FenwickOffsets(256),
      keys: [],
      keyToIndex: new Map(),
      duplicateKeys: false,
      estimate: 0,
      gap: 0,
      resetKey: undefined,
      lastGetItemKey: undefined,
      valid: false,
    }
  }

  const scrollTopRef = useRef(0)
  const listOffsetRef = useRef(0)
  const listOffsetValidRef = useRef(false)
  const hasScrolledRef = useRef(false)
  const lastWidthRef = useRef<number | null>(null)
  const prevResetKeyRef = useRef(resetKey)
  const pendingMeasureRef = useRef(false)
  const pendingScrollResetRef = useRef(false)
  const pendingAnchorDeltaRef = useRef(0)
  const widthAnchorRef = useRef<{ index: number; inset: number } | null>(null)
  const previousCountRef = useRef(count)
  const countRef = useRef(count)
  countRef.current = count
  const lastAppliedLocateKeyRef = useRef<string | number | null>(null)
  const pendingLayoutLocateRef = useRef<{ index: number; align: 'start' | 'center' | 'end'; scrollTop: number } | null>(null)

  const gap = Math.max(0, itemGap)
  const safeEstimate = Math.max(1, estimateSize)
  const stride = safeEstimate + gap
  const strideRef = useRef(stride)
  strideRef.current = stride

  const measureListOffset = useCallback(
    (el: HTMLElement | null): number => {
      const listEl = listRef?.current
      if (!el || !listEl || listEl === el) {
        listOffsetValidRef.current = true
        return 0
      }
      const scrollRect = el.getBoundingClientRect()
      const listRect = listEl.getBoundingClientRect()
      const hasScrollRect = scrollRect.width > 0 || scrollRect.height > 0 || scrollRect.top !== 0
      const hasListRect = listRect.width > 0 || listRect.height > 0 || listRect.top !== 0
      if (hasScrollRect && hasListRect) {
        const diff = listRect.top - scrollRect.top + el.scrollTop
        if (Number.isFinite(diff)) {
          listOffsetValidRef.current = true
          return Math.max(0, diff)
        }
      }
      listOffsetValidRef.current = false
      return Math.max(0, listEl.offsetTop)
    },
    [listRef],
  )

  const setScrollContainerRef = useCallback(
    (el: HTMLElement | null) => {
      if (externalScrollRef && 'current' in externalScrollRef) {
        ;(externalScrollRef as React.MutableRefObject<HTMLElement | null>).current = el
      }
      if (scrollElRef.current !== el) {
        scrollElRef.current = el
        listOffsetValidRef.current = false
        setScrollEl(el)
      }
    },
    [externalScrollRef],
  )

  // Never disable virtualization when clientHeight is 0; keep conservative fallback until ResizeObserver reports > 0.
  const effectiveViewport =
    typeof viewportHeightOverride === 'number' && viewportHeightOverride > 0
      ? viewportHeightOverride
      : viewportHeight > 0
        ? viewportHeight
        : DEFAULT_FALLBACK_VIEWPORT_HEIGHT
  const isVirtualized = count > threshold

  const resetChanged = prevResetKeyRef.current !== resetKey
  if (resetChanged) {
    prevResetKeyRef.current = resetKey
    widthAnchorRef.current = null
    lastAppliedLocateKeyRef.current = null
    sizeCacheRef.current.clear()
    dirtyKeysRef.current.clear()
    keyIndexCacheRef.current.clear()
    bitStateRef.current.valid = false
    pendingAnchorDeltaRef.current = 0
    scrollTopRef.current = 0
    hasScrolledRef.current = false
    pendingScrollResetRef.current = resetScroll
    pendingLayoutLocateRef.current = null
    listOffsetValidRef.current = false
  }

  const prevIsVirtualizedRef = useRef(isVirtualized)
  const transitionedToVirtualized = !prevIsVirtualizedRef.current && isVirtualized
  prevIsVirtualizedRef.current = isVirtualized

  // When crossing threshold (e.g. 80 -> 81), read live scrollTop immediately to prevent blank flash.
  if (transitionedToVirtualized && !resetChanged) {
    // The pre-threshold DOM still contains all rows. Seed their heights before
    // picking a window so a reader midway through tall rows keeps that position.
    if (measureVariable) {
      sizeCacheRef.current.clear()
      dirtyKeysRef.current.clear()
      bitStateRef.current.valid = false
      mountedElementsRef.current.forEach((node, key) => {
        const height = readElementHeight(node)
        if (height > 0) sizeCacheRef.current.set(key, height)
      })
    }
    const liveEl = scrollElRef.current ?? externalScrollRef?.current ?? null
    if (liveEl) {
      listOffsetRef.current = measureListOffset(liveEl)
      scrollTopRef.current = liveEl.scrollTop
      hasScrolledRef.current = liveEl.scrollTop > 0
    }
  }

  // Synchronize Fenwick Tree offsets in O(log N) on measurements & monotonic tail appends,
  // falling back to linear O(N) rebuild only on structural key/reset/width changes.
  const bitState = bitStateRef.current
  const useBit = isVirtualized && measureVariable && sizeCacheRef.current.size > 0 && count > 0
  if (!useBit) {
    bitState.valid = false
    dirtyKeysRef.current.clear()
  } else {
    const cache = sizeCacheRef.current
    const dirtyKeys = dirtyKeysRef.current
    const prevLen = bitState.bit.length
    const needsFullRebuild =
      !bitState.valid ||
      bitState.resetKey !== resetKey ||
      bitState.estimate !== safeEstimate ||
      bitState.gap !== gap ||
      bitState.lastGetItemKey !== getItemKey ||
      bitState.duplicateKeys ||
      (count < prevLen && prevLen - count > 64) ||
      dirtyKeys.size > Math.max(64, count >>> 2)

    if (needsFullRebuild) {
      const keyToIndex = bitState.keyToIndex
      keyToIndex.clear()
      const keys = bitState.keys
      keys.length = count
      let hasDup = false
      bitState.bit.reset(count, gap, (i) => {
        const k = getItemKey ? getItemKey(i) : String(i)
        keys[i] = k
        if (keyToIndex.has(k)) {
          hasDup = true
        } else {
          keyToIndex.set(k, i)
        }
        return cache.get(k) ?? safeEstimate
      })
      bitState.duplicateKeys = hasDup
      bitState.estimate = safeEstimate
      bitState.gap = gap
      bitState.resetKey = resetKey
      bitState.lastGetItemKey = getItemKey
      bitState.valid = true
      dirtyKeys.clear()
    } else {
      const keyToIndex = bitState.keyToIndex
      const keys = bitState.keys
      if (count > prevLen) {
        if (prevLen > 0) {
          const tailIdx = prevLen - 1
          const nextTailKey = getItemKey ? getItemKey(tailIdx) : String(tailIdx)
          if (nextTailKey !== keys[tailIdx]) {
            keyToIndex.delete(keys[tailIdx])
            keys[tailIdx] = nextTailKey
            if (keyToIndex.has(nextTailKey)) bitState.duplicateKeys = true
            else keyToIndex.set(nextTailKey, tailIdx)
            bitState.bit.setSize(tailIdx, cache.get(nextTailKey) ?? safeEstimate)
          }
        }
        for (let i = prevLen; i < count; i++) {
          const k = getItemKey ? getItemKey(i) : String(i)
          keys[i] = k
          if (keyToIndex.has(k)) bitState.duplicateKeys = true
          else keyToIndex.set(k, i)
          bitState.bit.append(cache.get(k) ?? safeEstimate)
        }
      } else if (count < prevLen) {
        for (let i = count; i < prevLen; i++) {
          keyToIndex.delete(keys[i])
        }
        keys.length = count
        bitState.bit.truncate(count)
      } else if (prevLen > 0) {
        const tailIdx = prevLen - 1
        const nextTailKey = getItemKey ? getItemKey(tailIdx) : String(tailIdx)
        if (nextTailKey !== keys[tailIdx]) {
          keyToIndex.delete(keys[tailIdx])
          keys[tailIdx] = nextTailKey
          if (keyToIndex.has(nextTailKey)) bitState.duplicateKeys = true
          else keyToIndex.set(nextTailKey, tailIdx)
          bitState.bit.setSize(tailIdx, cache.get(nextTailKey) ?? safeEstimate)
        }
      }

      if (dirtyKeys.size > 0) {
        dirtyKeys.forEach((k) => {
          const idx = keyToIndex.get(k)
          if (idx !== undefined) {
            bitState.bit.setSize(idx, cache.get(k) ?? safeEstimate)
          }
        })
        dirtyKeys.clear()
      }
    }
  }

  const useBitRef = useRef(useBit)
  useBitRef.current = useBit

  const totalHeight =
    !isVirtualized || count <= 0
      ? 0
      : useBit
        ? bitState.bit.totalHeight
        : count * safeEstimate + Math.max(0, count - 1) * gap

  const getItemOffset = useCallback(
    (idx: number) => {
      if (idx <= 0) return 0
      if (idx >= count) return totalHeight
      if (useBit) return bitStateRef.current!.bit.getOffset(idx)
      return idx * stride
    },
    [count, totalHeight, useBit, stride],
  )

  const getItemSize = useCallback(
    (idx: number) => {
      if (idx < 0 || idx >= count) return safeEstimate
      if (useBit) return bitStateRef.current!.bit.getSize(idx)
      return safeEstimate
    },
    [count, useBit, safeEstimate],
  )

  const getItemOffsetRef = useRef(getItemOffset)
  getItemOffsetRef.current = getItemOffset
  const measureVariableRef = useRef(measureVariable)
  measureVariableRef.current = measureVariable
  const isVirtualizedRef = useRef(isVirtualized)
  isVirtualizedRef.current = isVirtualized
  const safeEstimateRef = useRef(safeEstimate)
  safeEstimateRef.current = safeEstimate

  // Keep the first visible row and its inset when line wrapping changes.
  const widthAnchor = widthAnchorRef.current
  if (widthAnchor && widthAnchor.index < count && isVirtualized) {
    const { index, inset } = widthAnchor
    scrollTopRef.current = listOffsetRef.current + getItemOffset(index) + Math.min(inset, getItemSize(index))
  }

  // One-shot locate: position window synchronously during render for valid new locateKey without locking later scrolls.
  const hasValidLocate =
    locateKey !== null &&
    locateKey !== undefined &&
    locateKey !== '' &&
    locateIndex !== null &&
    locateIndex !== undefined &&
    locateIndex >= 0 &&
    locateIndex < count

  // Dismissing a selection ends that request. A later explicit selection
  // of the same ID is a new request, while ordinary refreshes stay put.
  if (locateKey == null || locateKey === '') {
    lastAppliedLocateKeyRef.current = null
    pendingLayoutLocateRef.current = null
  }

  if (hasValidLocate && lastAppliedLocateKeyRef.current !== locateKey) {
    widthAnchorRef.current = null
    lastAppliedLocateKeyRef.current = locateKey
    pendingScrollResetRef.current = false
    pendingAnchorDeltaRef.current = 0
    const liveEl = scrollElRef.current ?? externalScrollRef?.current ?? null
    if (liveEl) {
      listOffsetRef.current = measureListOffset(liveEl)
    }
    const listOff = listOffsetRef.current
    const itemTop = getItemOffset(locateIndex)
    const itemSize = getItemSize(locateIndex)
    let targetTop = listOff + itemTop
    if (locateAlign === 'center' && effectiveViewport > 0) {
      targetTop = Math.max(0, listOff + itemTop - Math.max(0, effectiveViewport - itemSize) / 2)
    } else if (locateAlign === 'end' && effectiveViewport > 0) {
      targetTop = Math.max(0, listOff + itemTop + itemSize - effectiveViewport)
    }
    scrollTopRef.current = targetTop
    hasScrolledRef.current = true
    pendingLayoutLocateRef.current = { index: locateIndex, align: locateAlign, scrollTop: targetTop }
  }

  // Main rendered window [startIndex, endIndex] ALWAYS obeys scrollTop (never hijacked by pinnedIndex).
  const computeRange = useCallback(
    (rawScrollTop: number, vpHeight: number): [number, number] => {
      if (count <= 0) return [0, 0]
      if (count <= threshold) return [0, count]
      const safeVp = vpHeight > 0 ? vpHeight : DEFAULT_FALLBACK_VIEWPORT_HEIGHT
      const relTop = Math.max(0, Math.min(rawScrollTop - listOffsetRef.current, totalHeight - safeVp))

      let start: number
      let end: number

      if (!hasScrolledRef.current && initialAlign === 'bottom' && rawScrollTop === 0) {
        const visibleCount = Math.ceil(safeVp / Math.max(16, stride)) + overscan
        start = Math.max(0, count - visibleCount)
        end = count
      } else if (useBit) {
        const bit = bitStateRef.current!.bit
        const firstVisible = bit.findIndex(relTop)
        const lastVisible = bit.findIndex(relTop + safeVp)
        start = Math.max(0, firstVisible - overscan)
        end = Math.min(count, lastVisible + 1 + overscan)
      } else {
        const firstVisible = Math.floor(relTop / stride)
        const lastVisible = Math.floor((relTop + safeVp) / stride)
        start = Math.max(0, firstVisible - overscan)
        end = Math.min(count, lastVisible + 1 + overscan)
      }

      return [start, end]
    },
    [count, threshold, initialAlign, stride, overscan, useBit, totalHeight],
  )

  const computeRangeRef = useRef(computeRange)
  computeRangeRef.current = computeRange
  const effectiveViewportRef = useRef(effectiveViewport)
  effectiveViewportRef.current = effectiveViewport

  const [startIndex, endIndex]: [number, number] = !isVirtualized
    ? [0, count]
    : count === 0
      ? [0, 0]
      : computeRange(scrollTopRef.current, effectiveViewport)

  const renderedRangeRef = useRef<[number, number]>([startIndex, endIndex])
  renderedRangeRef.current = [startIndex, endIndex]

  // Map currently mounted window keys -> indices for O(1) scroll anchoring & farthest-key eviction
  if (isVirtualized && measureVariable) {
    const map = mountedIndexMapRef.current
    map.clear()
    for (let i = startIndex; i < endIndex; i++) {
      const k = getItemKey ? getItemKey(i) : String(i)
      map.set(k, i)
    }
  }

  const scheduleMeasureFlush = useCallback(() => {
    if (!pendingMeasureRef.current) {
      pendingMeasureRef.current = true
      queueMicrotask(() => {
        pendingMeasureRef.current = false
        setMeasureVersion((v) => v + 1)
      })
    }
  }, [])

  const evictFarthestCacheEntries = useCallback(() => {
    const cache = sizeCacheRef.current
    if (cache.size < MAX_SIZE_CACHE_ENTRIES) return
    const [s, e] = renderedRangeRef.current
    const center = (s + e) / 2
    const mounted = mountedElementsRef.current
    const keyIdx = keyIndexCacheRef.current
    const candidates: Array<[string, number]> = []
    cache.forEach((_size, key) => {
      if (mounted.has(key)) return
      const idx = keyIdx.get(key)
      const dist = idx === undefined ? Number.MAX_SAFE_INTEGER : Math.abs(idx - center)
      candidates.push([key, dist])
    })
    candidates.sort((a, b) => b[1] - a[1])
    const toRemove = Math.max(1, cache.size - EVICT_TARGET_CACHE_ENTRIES)
    const dirtyKeys = dirtyKeysRef.current
    for (let i = 0; i < toRemove && i < candidates.length; i++) {
      const k = candidates[i][0]
      cache.delete(k)
      keyIdx.delete(k)
      dirtyKeys.add(k)
    }
  }, [])

  const recordMeasurement = useCallback(
    (key: string, height: number, allowAnchor: boolean) => {
      if (!measureVariableRef.current || !isVirtualizedRef.current || height <= 0) return
      const cache = sizeCacheRef.current
      const prevCached = cache.get(key)
      const prevHeight = prevCached ?? safeEstimateRef.current
      const idx =
        mountedIndexMapRef.current.get(key) ??
        bitStateRef.current?.keyToIndex.get(key) ??
        keyIndexCacheRef.current.get(key)
      if (idx !== undefined) {
        keyIndexCacheRef.current.set(key, idx)
      }
      if (prevCached !== undefined && Math.abs(prevCached - height) <= 1) return
      if (prevCached === undefined && Math.abs(prevHeight - height) <= 1) {
        if (cache.size >= MAX_SIZE_CACHE_ENTRIES) evictFarthestCacheEntries()
        cache.set(key, height)
        dirtyKeysRef.current.add(key)
        return
      }

      // Scroll anchoring: if an item strictly above the viewport top changes height while scrolled,
      // compensate scrollTop by delta so visible content below stays visually locked.
      if (
        allowAnchor &&
        idx !== undefined &&
        hasScrolledRef.current &&
        scrollTopRef.current > 0 &&
        pendingLayoutLocateRef.current === null
      ) {
        const itemOffset = getItemOffsetRef.current(idx)
        const relTop = Math.max(0, scrollTopRef.current - listOffsetRef.current)
        if (itemOffset + prevHeight <= relTop) {
          pendingAnchorDeltaRef.current += height - prevHeight
        }
      }

      if (!cache.has(key) && cache.size >= MAX_SIZE_CACHE_ENTRIES) {
        evictFarthestCacheEntries()
      }
      cache.set(key, height)
      dirtyKeysRef.current.add(key)
      scheduleMeasureFlush()
    },
    [evictFarthestCacheEntries, scheduleMeasureFlush],
  )

  const ensureItemResizeObserver = useCallback((): ResizeObserver | null => {
    if (typeof ResizeObserver === 'undefined') return null
    if (!itemResizeObserverRef.current) {
      itemResizeObserverRef.current = new ResizeObserver((entries) => {
        for (let i = 0; i < entries.length; i++) {
          const entry = entries[i]
          const target = entry.target as HTMLElement
          const key = elementToKeyRef.current.get(target)
          if (!key) continue
          const borderSize = entry.borderBoxSize?.[0]?.blockSize
          const rawH =
            typeof borderSize === 'number' && borderSize > 0
              ? Math.round(borderSize)
              : entry.contentRect.height > 0
                ? Math.round(entry.contentRect.height)
                : readElementHeight(target)
          if (rawH > 0) {
            recordMeasurement(key, rawH, true)
          }
        }
      })
    }
    return itemResizeObserverRef.current
  }, [recordMeasurement])

  useEffect(() => {
    return () => {
      itemResizeObserverRef.current?.disconnect()
      itemResizeObserverRef.current = null
      mountedElementsRef.current.clear()
      itemRefCallbacksRef.current.clear()
    }
  }, [])

  const registerItemNode = useCallback(
    (key: string, el: HTMLElement | null, readSync: boolean) => {
      const mounted = mountedElementsRef.current
      const prevEl = mounted.get(key)
      if (!el) {
        if (prevEl) {
          itemResizeObserverRef.current?.unobserve(prevEl)
          mounted.delete(key)
        }
        return
      }
      if (prevEl && prevEl !== el) {
        itemResizeObserverRef.current?.unobserve(prevEl)
      }
      mounted.set(key, el)
      elementToKeyRef.current.set(el, key)
      if (measureVariableRef.current && isVirtualizedRef.current) {
        const observer = ensureItemResizeObserver()
        observer?.observe(el)
        if (readSync || !observer) {
          const h = readElementHeight(el)
          if (h > 0) {
            recordMeasurement(key, h, true)
          }
        }
      }
    },
    [ensureItemResizeObserver, recordMeasurement],
  )

  const measureItem = useCallback(
    (key: string, el: HTMLElement | null) => {
      registerItemNode(key, el, true)
    },
    [registerItemNode],
  )

  const getItemRef = useCallback(
    (key: string): ((el: HTMLElement | null) => void) => {
      const callbacks = itemRefCallbacksRef.current
      let cb = callbacks.get(key)
      if (!cb) {
        if (callbacks.size >= MAX_REF_CALLBACK_CACHE) {
          const mounted = mountedElementsRef.current
          for (const k of callbacks.keys()) {
            if (!mounted.has(k)) {
              callbacks.delete(k)
              if (callbacks.size < MAX_REF_CALLBACK_CACHE / 2) break
            }
          }
        }
        cb = (el: HTMLElement | null) => {
          registerItemNode(key, el, false)
        }
        callbacks.set(key, cb)
      }
      return cb
    },
    [registerItemNode],
  )

  const didMountResetEffectRef = useRef(false)

  // A filter can retain DOM nodes whose stable refs will not run again.
  // Skip initial mount: `getItemRef` already observed every mounted node via ResizeObserver
  // without forcing synchronous `offsetHeight` layout thrashing.
  useLayoutEffect(() => {
    if (!didMountResetEffectRef.current) {
      didMountResetEffectRef.current = true
      return
    }
    if (!isVirtualized || !measureVariable) return
    const observer = ensureItemResizeObserver()
    mountedElementsRef.current.forEach((node, key) => {
      observer?.observe(node)
      recordMeasurement(key, readElementHeight(node), false)
    })
  }, [isVirtualized, measureVariable, resetKey, ensureItemResizeObserver, recordMeasurement])

  useLayoutEffect(() => {
    const shrank = count < previousCountRef.current
    previousCountRef.current = count
    const restore = widthAnchorRef.current !== null
    widthAnchorRef.current = null
    if ((!shrank && !restore) || !isVirtualized || pendingLayoutLocateRef.current || pendingScrollResetRef.current) return
    const el = scrollEl ?? externalScrollRef?.current
    if (!el) return
    // A list with resetScroll=false shares a scroll container with siblings and
    // must never clamp the shared scroller to its own end when it shrinks.
    if (!restore && !resetScroll) return
    const limit = Math.max(0, listOffsetRef.current + totalHeight - effectiveViewport)
    const target = Math.min(scrollTopRef.current, limit)
    if (restore || el.scrollTop > limit) el.scrollTop = target
    scrollTopRef.current = target
  }, [count, isVirtualized, measureVersion, scrollEl, externalScrollRef, resetScroll, totalHeight, effectiveViewport])

  // Reset scrollTop synchronously in useLayoutEffect on resetKey change
  useLayoutEffect(() => {
    const el = scrollEl ?? externalScrollRef?.current ?? null
    if (!pendingScrollResetRef.current) return
    pendingScrollResetRef.current = false
    if (el) {
      el.scrollTop = 0
      listOffsetRef.current = measureListOffset(el)
    }
    const [nextS, nextE] = computeRange(0, effectiveViewport)
    if (nextS !== renderedRangeRef.current[0] || nextE !== renderedRangeRef.current[1]) {
      setRange([nextS, nextE])
    }
  }, [resetKey, scrollEl, externalScrollRef, measureListOffset, computeRange, effectiveViewport])

  // Apply pending one-shot locate scrollTop after DOM commit (and refine with real listOffset)
  useLayoutEffect(() => {
    const pending = pendingLayoutLocateRef.current
    if (!pending) return
    const el = scrollEl ?? externalScrollRef?.current ?? null
    if (!el) return
    pendingLayoutLocateRef.current = null
    const freshListOffset = measureListOffset(el)
    listOffsetRef.current = freshListOffset
    const itemTop = getItemOffset(pending.index)
    const itemSize = getItemSize(pending.index)
    let targetTop = freshListOffset + itemTop
    if (pending.align === 'center' && effectiveViewport > 0) {
      targetTop = Math.max(0, freshListOffset + itemTop - Math.max(0, effectiveViewport - itemSize) / 2)
    } else if (pending.align === 'end' && effectiveViewport > 0) {
      targetTop = Math.max(0, freshListOffset + itemTop + itemSize - effectiveViewport)
    }
    scrollTopRef.current = targetTop
    el.scrollTop = targetTop
    const [nextS, nextE] = computeRange(targetTop, effectiveViewport)
    if (nextS !== renderedRangeRef.current[0] || nextE !== renderedRangeRef.current[1]) {
      setRange([nextS, nextE])
    }
  }, [locateKey, locateIndex, scrollEl, externalScrollRef, measureListOffset, getItemOffset, getItemSize, effectiveViewport, computeRange])

  // A shared reader keeps its scrollTop on data replacement, even when
  // the new document has the same number of rows and the same list offset.
  useLayoutEffect(() => {
    if (!isVirtualized || pendingLayoutLocateRef.current !== null || pendingScrollResetRef.current) return
    const el = scrollEl ?? externalScrollRef?.current ?? null
    if (!el) return
    const nextOffset = measureListOffset(el)
    if (nextOffset !== listOffsetRef.current || (!hasScrolledRef.current && el.scrollTop > 0)) {
      listOffsetRef.current = nextOffset
      scrollTopRef.current = el.scrollTop
      if (el.scrollTop > 0) hasScrolledRef.current = true
      const [nextS, nextE] = computeRange(el.scrollTop, effectiveViewport)
      if (nextS !== renderedRangeRef.current[0] || nextE !== renderedRangeRef.current[1]) {
        setRange([nextS, nextE])
      }
    }
  }, [isVirtualized, resetKey, scrollEl, externalScrollRef, measureListOffset, computeRange, effectiveViewport])

  // Flush upward-scroll anchoring delta synchronously before paint
  useLayoutEffect(() => {
    const delta = pendingAnchorDeltaRef.current
    if (delta === 0) return
    pendingAnchorDeltaRef.current = 0
    const el = scrollEl ?? externalScrollRef?.current ?? null
    if (!el) return
    const nextTop = Math.max(0, el.scrollTop + delta)
    el.scrollTop = nextTop
    scrollTopRef.current = nextTop
    const [nextS, nextE] = computeRange(nextTop, effectiveViewport)
    if (nextS !== renderedRangeRef.current[0] || nextE !== renderedRangeRef.current[1]) {
      setRange([nextS, nextE])
    }
  })

  // Measure real container viewport height & width, observe resize (re-binds on conditional mount)
  useLayoutEffect(() => {
    const el = scrollEl ?? externalScrollRef?.current ?? null
    if (!el) {
      lastWidthRef.current = null
      return
    }
    scrollElRef.current = el
    const updateMetrics = () => {
      const measuredH = el.clientHeight
      const measuredW = el.clientWidth
      listOffsetRef.current = measureListOffset(el)

      if (measuredH > 0) {
        setViewportHeight((prev) => (prev === measuredH ? prev : measuredH))
      } else if (typeof viewportHeightOverride === 'number' && viewportHeightOverride > 0) {
        setViewportHeight((prev) => (prev === viewportHeightOverride ? prev : viewportHeightOverride))
      } else {
        setViewportHeight((prev) => (prev > 0 ? prev : DEFAULT_FALLBACK_VIEWPORT_HEIGHT))
      }

      if (measuredW > 0) {
        if (lastWidthRef.current !== null && Math.abs(measuredW - lastWidthRef.current) > 1) {
          lastWidthRef.current = measuredW
          if (measureVariableRef.current && isVirtualizedRef.current) {
            const relTop = scrollTopRef.current - listOffsetRef.current
            const currentCount = countRef.current
            const insideList = relTop > 0 && relTop < getItemOffsetRef.current(currentCount)
            if (insideList && currentCount > 0 && !pendingLayoutLocateRef.current) {
              const offset = getItemOffsetRef.current
              const low = useBitRef.current
                ? bitStateRef.current!.bit.findIndex(relTop)
                : Math.max(0, Math.min(currentCount - 1, Math.floor(relTop / strideRef.current)))
              widthAnchorRef.current = { index: low, inset: relTop - offset(low) }
            }
            sizeCacheRef.current.clear()
            dirtyKeysRef.current.clear()
            bitStateRef.current!.valid = false
            pendingAnchorDeltaRef.current = 0
            mountedElementsRef.current.forEach((node, key) => {
              const h = readElementHeight(node)
              if (h > 0) sizeCacheRef.current.set(key, h)
            })
            setMeasureVersion((v) => v + 1)
          }
        } else {
          lastWidthRef.current = measuredW
        }
      }
    }
    updateMetrics()
    if (typeof ResizeObserver !== 'undefined') {
      const ro = new ResizeObserver(updateMetrics)
      ro.observe(el)
      return () => ro.disconnect()
    }
    return undefined
  }, [scrollEl, externalScrollRef, viewportHeightOverride, measureListOffset])

  useLayoutEffect(() => {
    const el = scrollEl ?? externalScrollRef?.current
    const list = listRef?.current
    if (!el || !list || !isVirtualized) return
    return watchListOrigin(list, el, () => {
      const nextOffset = measureListOffset(el)
      if (nextOffset === listOffsetRef.current) return
      listOffsetRef.current = nextOffset
      scrollTopRef.current = el.scrollTop
      const next = computeRangeRef.current(el.scrollTop, effectiveViewportRef.current)
      const [start, end] = renderedRangeRef.current
      if (next[0] !== start || next[1] !== end) setRange(next)
    })
  }, [scrollEl, externalScrollRef, listRef, isVirtualized, measureListOffset, resetKey])

  // A nested window's layout effects run before the parent scroller's ref is
  // attached. Bind once after commit so its initial locate and resize observer
  // are not lost when the selected topic is already virtualized on mount.
  useEffect(() => {
    const parent = externalScrollRef?.current
    if (parent && !scrollElRef.current) setScrollContainerRef(parent)
  }, [externalScrollRef, setScrollContainerRef])

  // Parent layout effects may restore a reading position as soon as results
  // mount in an existing scroller. Catch that first scroll before paint.
  useLayoutEffect(() => {
    const el = scrollEl ?? externalScrollRef?.current ?? null
    if (!el || !isVirtualized) return
    const onScroll = () => {
      const nextTop = el.scrollTop
      scrollTopRef.current = nextTop
      hasScrolledRef.current = true
      if (!listOffsetValidRef.current) {
        listOffsetRef.current = measureListOffset(el)
      }
      const [nextStart, nextEnd] = computeRangeRef.current(nextTop, effectiveViewportRef.current)
      if (nextStart !== renderedRangeRef.current[0] || nextEnd !== renderedRangeRef.current[1]) {
        setRange([nextStart, nextEnd])
      }
    }
    el.addEventListener('scroll', onScroll, { passive: true })
    return () => el.removeEventListener('scroll', onScroll)
  }, [scrollEl, externalScrollRef, isVirtualized, measureListOffset])

  const scrollToIndex = useCallback(
    (index: number, opts?: { align?: 'start' | 'center' | 'end'; sync?: boolean }) => {
      if (count <= 0) return
      const clampedIdx = Math.max(0, Math.min(count - 1, index))
      const el = scrollElRef.current ?? externalScrollRef?.current ?? null
      pendingAnchorDeltaRef.current = 0
      pendingScrollResetRef.current = false
      pendingLayoutLocateRef.current = null
      if (el) {
        listOffsetRef.current = measureListOffset(el)
      }
      const listOffset = listOffsetRef.current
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
      const [nextStart, nextEnd] = computeRange(targetScrollTop, effectiveViewport)
      const apply = () => {
        if (nextStart !== renderedRangeRef.current[0] || nextEnd !== renderedRangeRef.current[1]) {
          renderedRangeRef.current = [nextStart, nextEnd]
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
    [count, externalScrollRef, measureListOffset, getItemOffset, getItemSize, effectiveViewport, isVirtualized, computeRange],
  )

  const scrollToEnd = useCallback(() => {
    const el = scrollElRef.current ?? externalScrollRef?.current ?? null
    pendingAnchorDeltaRef.current = 0
    pendingScrollResetRef.current = false
    pendingLayoutLocateRef.current = null
    if (!isVirtualized) {
      if (el) el.scrollTop = el.scrollHeight
      return
    }
    if (el) {
      listOffsetRef.current = measureListOffset(el)
    }
    const targetTop = Math.max(0, listOffsetRef.current + totalHeight - effectiveViewport)
    scrollTopRef.current = targetTop
    hasScrolledRef.current = true
    if (el) {
      el.scrollTop = Math.max(el.scrollHeight, listOffsetRef.current + totalHeight)
    }
    const [nextStart, nextEnd] = computeRange(targetTop, effectiveViewport)
    if (nextStart !== renderedRangeRef.current[0] || nextEnd !== renderedRangeRef.current[1]) {
      setRange([nextStart, nextEnd])
    }
  }, [externalScrollRef, isVirtualized, measureListOffset, totalHeight, effectiveViewport, computeRange])

  const paddingTop = isVirtualized ? getItemOffset(startIndex) : 0
  const paddingBottom = isVirtualized ? Math.max(0, totalHeight - getItemOffset(endIndex)) : 0

  return {
    isVirtualized,
    startIndex,
    endIndex,
    paddingTop,
    paddingBottom,
    totalHeight,
    getItemOffset,
    scrollRef: setScrollContainerRef,
    getItemRef,
    measureItem,
    scrollToIndex,
    scrollToEnd,
  }
}
