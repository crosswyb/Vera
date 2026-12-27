// The engine, cached backdrops and vector images need to agree on which theme is visible.
// Read attributes synchronously so a draw in the same task as a theme change sees it immediately.
const signatures = new WeakMap<HTMLElement, { cls: string; theme: string; style: string; key: string }>()

function themeSignature(el: HTMLElement | null) {
  if (!el) return ''
  const cls = el.className
  const theme = el.getAttribute('data-theme') ?? ''
  const style = el.getAttribute('style') ?? ''
  const cached = signatures.get(el)
  if (cached && cached.cls === cls && cached.theme === theme && cached.style === style) return cached.key

  const classes = cls.split(/\s+/).filter((token) => token && token !== 'vera-theme-switching').join(' ')
  const st = el.style
  const parts = [classes, theme, st.colorScheme, st.color, st.backgroundColor]
  // Ignore layout-only changes from dialog scroll locks and virtual keyboards.
  for (let i = 0; i < st.length; i++) {
    const prop = st[i]
    if (!prop?.startsWith('--') || prop.startsWith('--scrollbar') || prop.startsWith('--keyboard')) continue
    parts.push(prop, st.getPropertyValue(prop).trim())
  }
  const key = JSON.stringify(parts)
  signatures.set(el, { cls, theme, style, key })
  return key
}

export function currentThemeEpoch() {
  return themeSignature(document.documentElement) + themeSignature(document.body)
}
