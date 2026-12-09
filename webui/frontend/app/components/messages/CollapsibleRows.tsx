import { Children, useState, type ReactNode } from 'react'
import { AnimatedHeight } from '~/components/common/AnimatedHeight'
import './CollapsibleRows.css'
import ExpandIcon from '~/assets/icons/expand.svg?react'

/** Rows shown before the list folds. */
const VISIBLE_LIMIT = 5

export function CollapsibleRows({ children }: { children: ReactNode }) {
  const [expanded, setExpanded] = useState(false)
  // toArray drops empty children and retains the callers' file identities.
  const rows = Children.toArray(children)
  const foldable = rows.length > VISIBLE_LIMIT
  const open = expanded && foldable
  // If content shrinks to the boundary, a later long list starts folded again.
  if (!foldable && expanded) setExpanded(false)

  return (
    <div className="cr-list">
      <div className="cr-head">
        {rows.slice(0, VISIBLE_LIMIT).map((row, i) => (
          <div
            key={typeof row === 'object' && 'key' in row ? row.key : i}
            className="cr-row"
          >
            <div
              className={foldable && !open && i === VISIBLE_LIMIT - 1 ? 'cr-fade' : undefined}
              inert={foldable && !open && i === VISIBLE_LIMIT - 1}
            >
              {row}
            </div>
            {i === VISIBLE_LIMIT - 1 && (
              <button
                type="button"
                hidden={!foldable || open}
                onClick={() => setExpanded(true)}
                className="cr-toggle cr-expand group cursor-pointer rounded-lg border-0 bg-transparent hover:bg-msa-fill-4"
              >
                <ExpandIcon className="h-4 w-4 rotate-180 text-msa-text-3 group-hover:text-msa-text-1" />
              </button>
            )}
          </div>
        ))}
      </div>
      <AnimatedHeight
        open={open}
        contentClassName={foldable ? 'cr-tail' : undefined}
      >
        {rows.slice(VISIBLE_LIMIT)}
        <button
          type="button"
          hidden={!foldable}
          onClick={() => setExpanded(false)}
          className="cr-toggle group w-full cursor-pointer rounded-lg border-0 bg-transparent py-0.5 hover:bg-msa-fill-4"
        >
          <ExpandIcon className="h-4 w-4 text-msa-text-3 group-hover:text-msa-text-1" />
        </button>
      </AnimatedHeight>
    </div>
  )
}
