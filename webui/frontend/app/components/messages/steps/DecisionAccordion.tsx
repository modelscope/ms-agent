import { useEffect, useState, type ReactNode } from 'react'
import ArrowDownIcon from '~/assets/icons/arrow-down.svg?react'
import { useCollapseTransition } from '../useCollapseTransition'

export function DecisionAccordion({ header, children, isLast, busy }: {
  header: ReactNode
  children?: ReactNode
  isLast?: boolean
  busy?: boolean
}) {
  const [expanded, setExpanded] = useState(!!isLast)
  useEffect(() => {
    if (!isLast) setExpanded(false)
  }, [isLast])
  const { animating, onTransitionEnd } = useCollapseTransition(expanded)
  const row = 'flex w-full min-w-0 items-center gap-2 px-3 py-2 text-left text-sm text-msa-text-1'
  return <section aria-busy={busy} className="w-full overflow-hidden rounded-xl border border-msa-line-1 bg-msa-fill-1">
    {!children ? <div className={row}>{header}</div> : <>
      <button type="button" aria-expanded={expanded} onClick={() => setExpanded(v => !v)}
        className={`${row} cursor-pointer border-0 bg-transparent transition-colors hover:bg-msa-fill-2`}>
        {header}
        <ArrowDownIcon aria-hidden className={`size-3.5 shrink-0 text-msa-text-3 motion-safe:transition-transform ${expanded ? 'rotate-180' : ''}`} />
      </button>
      <div inert={!expanded} className={`grid ${animating ? 'motion-safe:transition-[grid-template-rows] duration-200' : ''}`}
        style={{ gridTemplateRows: expanded ? '1fr' : '0fr' }} onTransitionEnd={onTransitionEnd}>
        <div className="min-w-0 overflow-hidden">{children}</div>
      </div>
    </>}
  </section>
}
