import { useEffect, useState } from 'react'
import { useT } from '~/lib/i18n'
import { useCollapseTransition } from './useCollapseTransition'
import TaskIcon from '~/assets/icons/task.svg?react'
import TaskPausedIcon from '~/assets/icons/task-paused.svg?react'
import ArrowDownIcon from '~/assets/icons/arrow-down.svg?react'

/** Format elapsed seconds as "Ns" (< 60s) or "Nm Ns" (per the design). */
function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds))
  if (s < 60) return `${s}s`
  return `${Math.floor(s / 60)}m ${s % 60}s`
}

/**
 * Turn-level process wrapper: everything a turn produced BEFORE its final
 * summary answer lives under one header.
 *
 * - While the turn runs (`done === false`) the header reads "processing Ns ..."
 *   with a live counter and the blocks below stay FLAT — no chevron, not
 *   collapsible (the user watches the work happen).
 * - Once the SDK closes the tool-call loop (`loop_end` → the turn's final
 *   assistant text becomes the summary) the header flips to "processed Ns",
 *   becomes a collapsible accordion (collapsed by default) and its content is
 *   wrapped in a bordered card; the summary renders after it, outside.
 * - An interrupted turn keeps its partial content visible without a summary.
 */
export function TurnProcess({
  done,
  live,
  interrupted = false,
  hideHeader = false,
  startedAt,
  durationMs,
  children
}: {
  /** Finished turn or standalone action with a collapsible process log. */
  done: boolean
  /** Turn still streaming → tick the counter. */
  live: boolean
  interrupted?: boolean
  /** Live compression shows progress above the composer instead. */
  hideHeader?: boolean
  /** Epoch ms of the turn's first frame (live counter base). */
  startedAt?: number
  /** Server-reported loop duration; preferred once done. */
  durationMs?: number
  children: React.ReactNode
}) {
  const { t } = useT()
  const [expanded, setExpanded] = useState(false)
  const open = !done || expanded
  const Header = done ? 'button' : 'div'
  const { animating, onTransitionEnd } = useCollapseTransition(open)
  // Auto-collapse must not first enlarge the body with card padding.
  const showCard = done && expanded

  // Live elapsed seconds, ticked once a second while the turn is in flight.
  // FLOOR (not round) so the number matches wall-clock reading and formatDuration
  // — rounding showed "1s" at 0.5s and could tick backwards on timer drift.
  const [elapsed, setElapsed] = useState<number | null>(() =>
    startedAt != null ? Math.max(0, Math.floor((Date.now() - startedAt) / 1000)) : null
  )
  useEffect(() => {
    if (!live || interrupted || startedAt == null) return
    const tick = () =>
      setElapsed(Math.max(0, Math.floor((Date.now() - startedAt) / 1000)))
    tick()
    const id = setInterval(tick, 1000)
    return () => clearInterval(id)
  }, [live, interrupted, startedAt])

  // Do not invent elapsed time before the server supplies a turn origin.
  const reported =
    durationMs != null && durationMs > 0 ? Math.floor(durationMs / 1000) : null
  const shown = reported ?? (live && !interrupted && startedAt != null ? elapsed : null)
  const timing = shown != null ? ` ${formatDuration(shown)}` : ''

  return (
    <div>
      <Header
        type={done ? 'button' : undefined}
        aria-expanded={done ? expanded : undefined}
        onClick={done ? () => setExpanded((v) => !v) : undefined}
        className={`flex ${hideHeader ? 'invisible' : ''} items-center gap-1.5 text-msa-text-3 ${
          done ? 'm-0 w-fit cursor-pointer border-0 bg-transparent p-0 text-md [font:inherit]' : 'text-sm font-medium'
        }`}
      >
        {!done && (
          <span
            className={`flex h-5 w-5 shrink-0 items-center justify-center ${live && !interrupted && !hideHeader ? 'msa-agent-working' : ''}`}
          >
            {interrupted ? <TaskPausedIcon className="h-5 w-5" /> : <TaskIcon className="h-5 w-5" />}
          </span>
        )}
        <span>
          {interrupted ? t.chat.turnInterrupted : done ? t.chat.processed : t.chat.processing}
          {timing}
          {!done && live && !interrupted ? ' ...' : ''}
        </span>
        {done && (
          <ArrowDownIcon
            className={`h-3.5 w-3.5 transition-transform duration-200 motion-reduce:duration-[1ms] ${
              expanded ? 'rotate-180' : ''
            }`}
          />
        )}
      </Header>
      {/* Opacity lets an empty body still settle the transition state. */}
      <div
        className={`grid duration-200 ease-out motion-reduce:duration-[1ms] ${
          animating ? 'transition-[grid-template-rows,opacity]' : ''
        } ${open ? 'grid-rows-[1fr] opacity-100' : 'grid-rows-[0fr] opacity-0'}`}
        inert={!open}
        onTransitionEnd={onTransitionEnd}
      >
        <div className="min-h-0 overflow-hidden">
          <div
            className={`space-y-3 rounded-2xl border-msa-line-1 duration-200 ease-out motion-reduce:duration-[1ms] ${
              animating ? 'transition-[margin,padding,border-width]' : ''
            } ${showCard ? 'mt-2 border p-4' : 'mt-3 border-0 p-0 empty:mt-0'}`}
          >
            {children}
          </div>
        </div>
      </div>
    </div>
  )
}
