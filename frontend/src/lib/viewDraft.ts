// The owning tab or document revision outlives its virtualized rows.
// Keep unsaved values in memory and notify only the mounted editor.
export function createDraft<T extends object>(initial: T) {
  let snapshot = initial
  const listeners = new Set<() => void>()
  return {
    read: () => snapshot,
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    update(fields: Partial<T>) {
      snapshot = { ...snapshot, ...fields }
      listeners.forEach((listener) => listener())
    },
  }
}
