import { useLayoutEffect, useState, type ReactNode, type RefObject } from 'react'
import { flushSync } from 'react-dom'
import type { VirtualWindowResult } from './useVirtualWindow'

interface SelectedBlocks {
  version: string | number
  start: number
  end: number
}

function useSelectedBlocks(
  rootRef: RefObject<HTMLDivElement | null>,
  version: string | number,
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
      const block = element?.closest<HTMLElement>('[data-virtual-text-index]')
      return block?.parentElement === root ? Number(block.dataset.virtualTextIndex) : undefined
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

interface TextRows {
  rootRef: RefObject<HTMLDivElement | null>
  version: string | number
  count: number
  virtual: VirtualWindowResult
  keyAt: (index: number) => string
  classAt: (index: number) => string
  renderAt: (index: number) => ReactNode
}

/** Render the visible window plus native selection ranges. Keep the rest as measured spacers. */
export function useVirtualTextRows({ rootRef, version, count, virtual, keyAt, classAt, renderAt }: TextRows) {
  const selected = useSelectedBlocks(rootRef, version, count, virtual.isVirtualized)
  if (!virtual.isVirtualized) return null

  // Empty edge spacers keep root-level native selection boundaries stable.
  const spans = [{ start: virtual.startIndex, end: virtual.endIndex }]
  if (selected) spans.push(selected)
  spans.sort((a, b) => a.start - b.start)
  const visible: ReactNode[] = []
  let cursor = 0
  for (const { start, end } of spans) {
    if (cursor === 0 || start > cursor) {
      const height = virtual.getItemOffset(start) - virtual.getItemOffset(cursor)
      visible.push(<div key={`gap-${cursor}`} aria-hidden="true" style={{ height }} />)
    }
    for (let index = Math.max(start, cursor); index < end; index++) {
      const key = keyAt(index)
      const inView = index >= virtual.startIndex && index < virtual.endIndex
      visible.push(
        <div key={key} data-virtual-text-index={index}
          ref={inView ? virtual.getItemRef(key) : undefined} className={classAt(index)}>
          {renderAt(index)}
        </div>,
      )
    }
    cursor = Math.max(cursor, end)
  }
  visible.push(<div key="tail" aria-hidden="true" style={{ height: virtual.totalHeight - virtual.getItemOffset(cursor) }} />)
  return visible
}
