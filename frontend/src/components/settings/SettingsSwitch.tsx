import React from 'react'

export interface SettingsSwitchProps {
  checked: boolean
  disabled?: boolean
  ariaLabel?: string
  id?: string
  onChange: (checked: boolean) => void
}

/**
 * Pure-CSS macOS switch for Settings pages.
 * Keeps `role="switch"` + `aria-checked`, provides crisp off-track contrast on
 * pure-white light cards without WebGL2 canvas overhang or opacity stacking,
 * and leaves the original `liquid-glass/controls/Switch` contract untouched.
 */
export function SettingsSwitch({
  checked,
  disabled = false,
  ariaLabel,
  id,
  onChange,
}: SettingsSwitchProps) {
  return (
    <button
      id={id}
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={ariaLabel}
      disabled={disabled}
      onClick={() => {
        if (!disabled) onChange(!checked)
      }}
      className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full border transition-colors duration-150 outline-none focus-visible:ring-2 focus-visible:ring-[var(--focus-ring)] ${
        disabled ? 'cursor-not-allowed opacity-55' : 'cursor-pointer'
      } ${
        checked
          ? 'bg-[var(--accent-solid)] border-transparent'
          : 'bg-[var(--switch-track-off)] border-[var(--switch-track-off-border)]'
      }`}
    >
      <span
        aria-hidden="true"
        className={`pointer-events-none block h-5 w-5 rounded-full bg-white shadow-[0_1px_2.5px_rgba(0,0,0,0.22),0_0_0_0.5px_rgba(0,0,0,0.06)] transition-transform duration-150 ${
          checked ? 'translate-x-[21px]' : 'translate-x-[1px]'
        }`}
      />
    </button>
  )
}
