import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import type { ContextActivity } from '~/components/common/ContextMeter'
import { WarningOutlined } from '@ant-design/icons'
import { Tooltip } from 'antd'
import TaskIcon from '~/assets/icons/task.svg?react'
import InterruptedIcon from '~/assets/icons/context-interrupted.svg?react'
import CompactIcon from '~/assets/icons/context-compact.svg?react'
import { useT } from '~/lib/i18n'
import { TurnProcess } from './TurnProcess'
import './CompactionStatus.css'

const ProgressTarget = createContext<{ host: HTMLDivElement | null; stopping: boolean }>({
  host: null, stopping: false
})

function Progress({ stopping }: { stopping: boolean }) {
  const { t } = useT()
  return (
    <div role="status" className="flex items-center gap-1.5 py-3 text-sm font-medium text-msa-text-3">
      <span aria-hidden="true" className={`flex size-5 shrink-0 items-center justify-center ${stopping ? '' : 'msa-agent-working'}`}>
        <TaskIcon className="size-5" />
      </span>
      {stopping ? t.context.stopping : t.context.running}
    </div>
  )
}

// Manual work belongs to the meter. Automatic work follows its own stream
// step, even on reconnect. Both use the same slot above the composer.
export function CompactionDock({ activity, stopping, children }: {
  activity: ContextActivity
  stopping: boolean
  children: ReactNode
}) {
  const [host, setHost] = useState<HTMLDivElement | null>(null)
  const target = useMemo(() => ({ host, stopping }), [host, stopping])
  return (
    <ProgressTarget.Provider value={target}>
      {children}
      <div className="msa-compact-dock shrink-0 overflow-hidden" ref={setHost}>
        {activity && <Progress stopping={activity.status === 'stopping'} />}
      </div>
    </ProgressTarget.Provider>
  )
}

// A local budget check can start and finish in a single render. Give the
// working indicator a brief entrance, without delaying the request or
// animating attempts from a previous page load.
function useEntrance(started: unknown) {
  const until = typeof started === 'number' && started >= performance.timeOrigin ? started + 650 : 0
  const [finished, setFinished] = useState(0)
  const remaining = until - Date.now()
  const active = finished !== until && remaining > 0 && remaining <= 650
  useEffect(() => {
    if (!active) return
    const timer = window.setTimeout(() => setFinished(until), remaining)
    return () => window.clearTimeout(timer)
  }, [active, remaining, until])
  return active
}

// Match the TurnProcess icon column without enlarging the result glyphs.
function ResultIcon({ children }: { children: ReactNode }) {
  return <span className="flex size-5 shrink-0 items-center justify-center">{children}</span>
}

export function CompactionStatus({ meta }: { meta: Record<string, unknown> }) {
  const { t: { context, decisionMode } } = useT()
  const { host, stopping } = useContext(ProgressTarget)
  const status = meta.status
  const entering = useEntrance(status === 'blocked' ? meta.started_at_ms : undefined)
  if (status === 'running' || entering) {
    return host ? createPortal(<Progress stopping={stopping} />, host) : null
  }
  const blocked = status === 'blocked'
  const failed = blocked || status === 'failed'
  const cancelled = status === 'cancelled' || status === 'interrupted'
  const reason = meta.reason === 'fixed_context' || meta.reason === 'disabled' || meta.reason === 'summary_overflow'
    ? meta.reason : blocked ? 'window_exceeded' : 'summary_failed'
  const detail = blocked && meta.trigger === 'manual' ? context.reason.manual_blocked : context.reason[reason]
  const lines = meta.source_lines
  const summary = typeof lines === 'number' && Number.isSafeInteger(lines) && lines > 0
    ? decisionMode.summaryWithSources.replace('{count}', String(lines)) : decisionMode.goalSummary
  const strategy = meta.strategy === 'decision_selection' ? decisionMode.selectedEvidence
    : meta.strategy === 'llm_summary' ? summary : undefined
  const title = cancelled ? context.status.cancelled
    : meta.memory_status === 'failed' ? context.memoryFailed : (strategy ?? context.status.completed)
  const estimate = strategy && !cancelled && typeof meta.before_tokens === 'number' && typeof meta.after_tokens === 'number'
    ? decisionMode.estimate.replace('{before}', String(meta.before_tokens)).replace('{after}', String(meta.after_tokens)) : null

  return (
    <div role="status" className="msa-compact-result flex w-full items-center gap-1.5 text-sm leading-5 text-msa-text-3">
      {failed ? (
        <Tooltip title={detail} trigger={['hover', 'focus']}>
          <button
            type="button"
            aria-description={detail}
            className="flex cursor-help items-center gap-1.5 rounded-sm border-0 bg-transparent p-0 [font:inherit] text-inherit hover:text-msa-text-2 focus-visible:text-msa-text-2"
          >
            <ResultIcon>
              <WarningOutlined aria-hidden="true" className="text-msa-deco-orange" />
            </ResultIcon>
            {context.status.failed}
          </button>
        </Tooltip>
      ) : (
        <>
          {!cancelled && <span aria-hidden="true" className="mr-1.5 h-px min-w-4 flex-1 bg-msa-line-1" />}
          <span className="flex min-w-0 items-center gap-1.5">
            <ResultIcon>
              {cancelled
                ? <InterruptedIcon aria-hidden="true" className="size-5" />
                : <CompactIcon aria-hidden="true" className="size-4" />}
            </ResultIcon>
            <span className={cancelled ? undefined : 'text-center'}>{title}
              {estimate && <span className="ml-2 inline-block whitespace-nowrap text-xs tabular-nums">{estimate}</span>}
            </span>
          </span>
          {!cancelled && <span aria-hidden="true" className="ml-1.5 h-px min-w-4 flex-1 bg-msa-line-1" />}
        </>
      )}
    </div>
  )
}

// Only successful manual attempts have a collapsible process. Keep stops
// and failures visible, and never reuse the preceding reply's duration.
export function ManualCompaction({ meta }: { meta: Record<string, unknown> }) {
  const result = <CompactionStatus meta={meta} />
  const completed = !meta.status || meta.status === 'completed' || meta.status === 'success'
  if (meta.trigger !== 'manual' || !completed || meta.memory_status === 'failed') {
    return result
  }
  const durationMs = typeof meta.duration_ms === 'number' ? meta.duration_ms : undefined
  return <TurnProcess done live={false} durationMs={durationMs}>{result}</TurnProcess>
}
