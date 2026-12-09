import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'

type AnimatedHeightProps = {
  children: ReactNode
  open?: boolean
  animateOnMount?: boolean
  onClosed?: () => void
  className?: string
  contentClassName?: string
}

export function AnimatedHeight({
  children,
  open = true,
  animateOnMount = false,
  onClosed,
  className,
  contentClassName
}: AnimatedHeightProps) {
  const outerRef = useRef<HTMLDivElement>(null)
  const contentRef = useRef<HTMLDivElement>(null)
  const optionsRef = useRef({ open, animateOnMount, onClosed })
  const syncRef = useRef<(() => void) | null>(null)
  const closedNotified = useRef(false)
  // Keep React's style value stable so it does not overwrite the animated height.
  const [initialHeight] = useState(() =>
    open && !animateOnMount ? undefined : 0
  )

  useLayoutEffect(() => {
    optionsRef.current = { open, animateOnMount, onClosed }
    syncRef.current?.()
  })

  useLayoutEffect(() => {
    const outer = outerRef.current!
    const content = contentRef.current!
    const motion = window.matchMedia('(prefers-reduced-motion: reduce)')
    let animation: Animation | null = null
    let target: number | undefined
    let previousOpen: boolean | undefined
    let initialized = false

    const notifyClosed = () => {
      if (!optionsRef.current.open && !closedNotified.current) {
        closedNotified.current = true
        optionsRef.current.onClosed?.()
      }
    }

    const sync = () => {
      const options = optionsRef.current
      const next = options.open ? content.getBoundingClientRect().height : 0
      const hasBox = outer.getClientRects().length > 0
      if (
        initialized &&
        target !== undefined &&
        Math.abs(next - target) < 0.5 &&
        previousOpen === options.open &&
        !(animation && (motion.matches || !hasBox))
      ) return

      // Cancelling first would lose the visible height needed for a reversal.
      const from = !initialized && options.animateOnMount
        ? 0
        : outer.getBoundingClientRect().height
      const shouldAnimate = initialized || options.animateOnMount
      initialized = true
      target = next
      previousOpen = options.open
      if (options.open) closedNotified.current = false
      if (animation) {
        animation.onfinish = null
        animation.cancel()
        animation = null
      }
      outer.style.height = `${next}px`

      if (
        shouldAnimate &&
        hasBox &&
        !motion.matches &&
        Math.abs(from - next) >= 0.5
      ) {
        const current = outer.animate(
          [{ height: `${from}px` }, { height: `${next}px` }],
          { duration: 200, easing: 'cubic-bezier(.2,0,0,1)' }
        )
        animation = current
        current.onfinish = () => {
          if (animation !== current) return
          animation = null
          notifyClosed()
        }
      } else {
        notifyClosed()
      }
    }

    syncRef.current = sync
    sync()
    const observer = new ResizeObserver(sync)
    observer.observe(content)
    motion.addEventListener('change', sync)
    return () => {
      syncRef.current = null
      observer.disconnect()
      motion.removeEventListener('change', sync)
      if (animation) {
        animation.onfinish = null
        animation.cancel()
      }
    }
  }, [])

  return (
    <div
      ref={outerRef}
      className={className}
      style={{ height: initialHeight, overflow: 'hidden', minWidth: 0 }}
      inert={!open}
      aria-hidden={!open || undefined}
    >
      <div ref={contentRef} className={`flow-root ${contentClassName ?? ''}`}>
        {children}
      </div>
    </div>
  )
}
