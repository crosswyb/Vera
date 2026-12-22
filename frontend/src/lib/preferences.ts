import type { DensityPreference, LayoutPreference, ThemePreference } from './types'
import { postNative } from './nativeBridge'

const KEYS = {
  theme: 'wb_theme_preference',
  layout: 'wb_layout_preference',
  density: 'wb_density_preference',
} as const

export function safeStorageGet(key: string): string | null {
  try {
    return window.localStorage.getItem(key)
  } catch {
    return null
  }
}

export function safeStorageSet(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value)
  } catch {
    // Ignore storage quota or private-mode security errors
  }
}

export function normalizeTheme(value: unknown): ThemePreference {
  return value === 'light' || value === 'dark' || value === 'system' ? value : 'system'
}

export function normalizeLayout(value: unknown): LayoutPreference {
  return value === 'b' ? 'b' : 'a'
}

export function normalizeDensity(value: unknown): DensityPreference {
  return value === 'compact' ? 'compact' : 'comfortable'
}

export function resolveEffectiveTheme(pref: ThemePreference): 'light' | 'dark' {
  if (pref === 'light' || pref === 'dark') return pref
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
  }
  return 'light'
}

export function readInitialPreferences(): {
  theme: ThemePreference
  layout: LayoutPreference
  density: DensityPreference
} {
  const nativeTheme = typeof window !== 'undefined' ? window.__ZSJH_THEME_PREFERENCE__ : undefined
  const nativeLayout = typeof window !== 'undefined' ? window.__ZSJH_LAYOUT_PREFERENCE__ : undefined
  const nativeDensity = typeof window !== 'undefined' ? window.__ZSJH_DENSITY_PREFERENCE__ : undefined

  return {
    theme: normalizeTheme(nativeTheme ?? safeStorageGet(KEYS.theme) ?? 'system'),
    layout: normalizeLayout(nativeLayout ?? safeStorageGet(KEYS.layout) ?? 'a'),
    density: normalizeDensity(nativeDensity ?? safeStorageGet(KEYS.density) ?? 'comfortable'),
  }
}

export function applyThemeToDom(pref: ThemePreference): 'light' | 'dark' {
  const effective = resolveEffectiveTheme(pref)
  if (typeof document !== 'undefined') {
    const root = document.documentElement
    const switching = Boolean(root.dataset.theme && root.dataset.theme !== effective)
    if (switching) {
      root.classList.add('vera-theme-switching')
    }
    root.dataset.theme = effective
    root.classList.toggle('dark', effective === 'dark')
    root.style.colorScheme = effective
    if (switching) {
      void root.offsetHeight
      if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
        window.requestAnimationFrame(() => {
          root.classList.remove('vera-theme-switching')
        })
      } else {
        root.classList.remove('vera-theme-switching')
      }
    }
  }
  return effective
}

export function applyDensityToDom(density: DensityPreference): void {
  if (typeof document !== 'undefined') {
    document.documentElement.dataset.density = density
  }
}

export function persistThemePreference(pref: ThemePreference, syncNative = true): 'light' | 'dark' {
  safeStorageSet(KEYS.theme, pref)
  const effective = applyThemeToDom(pref)
  if (syncNative) {
    postNative({ action: 'setThemePreference', themePreference: pref })
  }
  return effective
}

export function persistLayoutPreference(layout: LayoutPreference, syncNative = true): void {
  safeStorageSet(KEYS.layout, layout)
  if (syncNative) {
    postNative({ action: 'setLayoutPreference', layoutPreference: layout })
  }
}

export function persistDensityPreference(density: DensityPreference, syncNative = true): void {
  safeStorageSet(KEYS.density, density)
  applyDensityToDom(density)
  if (syncNative) {
    postNative({ action: 'setDensityPreference', densityPreference: density })
  }
}
