/**
 * Find the nearest vertically scrollable ancestor without creating nested
 * scroll containers. Used by virtualized sub-lists that share a pane's scroller.
 */
export function findScrollableAncestor(el: HTMLElement | null): HTMLElement | null {
  let cur = el?.parentElement ?? null
  while (cur && cur !== document.body && cur !== document.documentElement) {
    if (
      cur.classList.contains('overflow-y-auto') ||
      cur.classList.contains('overflow-auto') ||
      cur.classList.contains('vera-scroll')
    ) {
      return cur
    }
    if (typeof window !== 'undefined' && typeof window.getComputedStyle === 'function') {
      const oy = window.getComputedStyle(cur).overflowY
      if (oy === 'auto' || oy === 'scroll' || oy === 'overlay') {
        return cur
      }
    }
    cur = cur.parentElement
  }
  return null
}
