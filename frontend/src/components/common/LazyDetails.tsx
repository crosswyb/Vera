import { useState, type ReactNode } from 'react'

export interface LazyDetailsProps {
  summary: ReactNode
  summaryClassName?: string
  className?: string
  defaultOpen?: boolean
  children: () => ReactNode
}

/**
 * Native `<details>` disclosure whose body is only mounted while expanded,
 * eliminating thousands of hidden DOM nodes in heavy collapsed lists/tables
 * while preserving `<details>` / `<summary>` accessibility and keyboard/click UX.
 */
export function LazyDetails({
  summary,
  summaryClassName,
  className,
  defaultOpen = false,
  children,
}: LazyDetailsProps) {
  const [open, setOpen] = useState(defaultOpen)
  return (
    <details
      open={open}
      onToggle={(e) => {
        const next = e.currentTarget.open
        setOpen((prev) => (prev === next ? prev : next))
      }}
      className={className}
    >
      <summary
        className={summaryClassName}
        onClick={(e) => {
          e.preventDefault()
          setOpen((prev) => !prev)
        }}
      >
        {summary}
      </summary>
      {open ? children() : null}
    </details>
  )
}
