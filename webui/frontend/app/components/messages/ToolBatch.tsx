import { Fragment, useEffect, useState } from 'react'
import { useT } from '~/lib/i18n'
import type { AgentPart } from '~/lib/agentProvider'
import { StepCard } from './StepCard'
import { useCollapseTransition } from './useCollapseTransition'
import type { OnOpenStep, OnOpenFile } from './types'
import TodoIcon from '~/assets/icons/todo.svg?react'
import ArrowDownIcon from '~/assets/icons/arrow-down.svg?react'

type StepPart = Extract<AgentPart, { kind: 'step' }>

/**
 * Outer accordion wrapping one server tool-call round (1..N consecutive tool
 * steps): header reads "used N tools", the body holds the individual step
 * cards (their own UI/accordions unchanged).
 *
 * Expansion mirrors the ThoughtsFlow convention: open while it's the
 * message's LAST meaningful block (the in-flight round streams visibly),
 * auto-collapses once newer parts arrive; a pending authorization inside
 * pins it open (the approve/reject buttons must stay reachable).
 */
export function ToolBatch({
  steps,
  isLast,
  onOpenStep,
  onOpenFile
}: {
  steps: StepPart[]
  isLast: boolean
  onOpenStep?: OnOpenStep
  onOpenFile?: OnOpenFile
}) {
  const { t } = useT()
  const hasPending = steps.some(
    (p) => String(p.step.meta.state ?? '') === 'pending'
  )
  const [expanded, setExpanded] = useState(isLast || hasPending)
  const { animating, onTransitionEnd } = useCollapseTransition(expanded)

  useEffect(() => {
    if (!isLast && !hasPending) setExpanded(false)
  }, [isLast, hasPending])

  return (
    <div>
      <button type="button" aria-expanded={expanded}
        onClick={() => setExpanded((v) => !v)}
        className="flex cursor-pointer items-center gap-1.5 border-0 bg-transparent p-0 text-sm font-medium text-msa-text-2"
      >
        <TodoIcon className="h-5 w-5 shrink-0" />
        <span>{t.chat.useTools.replace('{n}', String(steps.length))}</span>
        <ArrowDownIcon
          className={`h-3.5 w-3.5 transition-transform duration-200 ${
            expanded ? 'rotate-180' : ''
          }`}
        />
      </button>
      <div inert={!expanded}
        className={`grid duration-200 ease-in-out ${
          animating ? 'transition-[grid-template-rows]' : ''
        }`}
        style={{ gridTemplateRows: expanded ? '1fr' : '0fr' }}
        onTransitionEnd={onTransitionEnd}
      >
        <div className="overflow-hidden">
          <div className="space-y-3 pt-3">
            {steps.map(({ step }, i) => {
              // One read still counts once, even if several files failed.
              const failures = step.kind === 'file_read' && Array.isArray(step.meta.read_failures)
                ? step.meta.read_failures
                : []
              const last = isLast && i === steps.length - 1
              return (
                <Fragment key={i}>
                  {(!failures.length || step.meta.status !== 'error') && (
                    <StepCard
                      step={step}
                      onOpenStep={onOpenStep}
                      onOpenFile={onOpenFile}
                      isLast={last && !failures.length}
                    />
                  )}
                  {failures.map((meta, index) => (
                    <StepCard
                      key={meta.path}
                      step={{ kind: 'file_read', meta }}
                      isLast={last && index === failures.length - 1}
                    />
                  ))}
                </Fragment>
              )
            })}
          </div>
        </div>
      </div>
    </div>
  )
}
