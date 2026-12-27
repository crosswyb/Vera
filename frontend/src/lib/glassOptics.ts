import { useEffect, useRef } from 'react'
import type { GlassOptics } from '../components/liquid-glass'

/**
 * Shared macOS 26 Tahoe Liquid Glass optics for EVERY TopBar control:
 * - Tight, restrained shadow so NO glow ever bleeds across the TopBar bottom divider.
 * - Luminous smoky-slate dark tint (#283244) so controls float cleanly above the dark wash
 *   instead of collapsing into pure-black cavities.
 */
export const TOPBAR_GLASS_OPTICS: GlassOptics = {
  outlineColor: '#000000',
  outlineAlpha: 0.09,
  outlineWidth: 0.75,
  inner: 0.2,
  reflection: 0.25,
  caustic: 0.18,
  rim: 0.65,
  mirror: 0.18,
  saturation: 1.35,
  shadow: 0.32,
  shadowSoftness: 0.85,
  shadowOffset: 0.35,
  shadowFlush: true,
  dark: {
    tint: 0.56,
    tintColor: '#283244',
    borderColor: '#ffffff',
    borderAlpha: 0.14,
    outlineColor: '#ffffff',
    outlineAlpha: 0.1,
  },
}

export const POPOVER_GLASS_OPTICS: GlassOptics = {
  frostMix: 1,
  frostEdge: 1,
  bendDepth: 0.25,
  bendCurve: 18,
  borderColor: '#000000',
  borderAlpha: 0.08,
  borderWidth: 0.8,
  // GlassCard + caller already render the CSS drop shadow (matches CARD_OPTICS.shadow = 0).
  shadow: 0,
  dark: {
    tint: 0.9,
    tintColor: '#1a202c',
    borderColor: '#ffffff',
    borderAlpha: 0.14,
  },
}

export const DIALOG_GLASS_OPTICS: GlassOptics = {
  frostMix: 1,
  frostEdge: 1,
  bendDepth: 0.18,
  bendCurve: 20,
  borderColor: '#000000',
  borderAlpha: 0.08,
  borderWidth: 0.8,
  // GlassDialogContent + GlassCard already render the CSS drop shadows (matches CARD_OPTICS.shadow = 0).
  shadow: 0,
  dark: {
    tint: 0.92,
    tintColor: '#171c26',
    borderColor: '#ffffff',
    borderAlpha: 0.14,
  },
}

/**
 * Keeps keyboard accessibility & Escape focus trapping inside a dialog while
 * preventing initial auto-focus from painting an electric-blue focus ring on
 * the Close (`×`) button or destructive slide-to-confirm track.
 */
export function useQuietDialogFocus(open: boolean) {
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!open) return
    const focusContainer = () => ref.current?.focus({ preventScroll: true })
    const raf = requestAnimationFrame(focusContainer)
    const t = window.setTimeout(focusContainer, 40)
    return () => {
      cancelAnimationFrame(raf)
      window.clearTimeout(t)
    }
  }, [open])
  return ref
}
