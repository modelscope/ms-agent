import { type ReactElement, useCallback, useEffect, useRef, useState } from 'react'
import { App, Popover, Tooltip } from 'antd'
import { IconButton } from './IconButton'
import { MsaButton } from './MsaButton'
import { api, ApiError } from '~/lib/api'
import { type Dict, useT } from '~/lib/i18n'
import type { ContextStatus } from '~/lib/types'

export type ContextActivity = 'running' | 'stopping' | 'resuming' | null

// Conflicts include a stale meter and a paused request already resumed elsewhere.
export function contextActionError(error: unknown, t: Dict): Error {
  if (error instanceof ApiError) {
    if (error.status === 0) return new Error(t.errors.network)
    if (error.status === 404) return new Error(t.context.notFound)
    if (error.status === 409) return new Error(t.context.conflict)
  }
  return new Error(t.context.requestFailed)
}

const categories = [
  ['system', 'bg-msa-icon-neutral'],
  ['tools', 'bg-msa-purple-5'],
  ['instructions', 'bg-msa-green-5'],
  ['skills', 'bg-msa-deco-orange'],
  ['messages', 'bg-msa-blue-5']
] as const

const tokens = new Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 1 })

// Disabled buttons don't receive pointer or keyboard events.
function DisabledHint({ reason, children }: { reason?: string; children: ReactElement }) {
  if (!reason) return children
  return (
    <Tooltip title={reason} trigger={['hover', 'focus']}>
      <span tabIndex={0} aria-label={reason} className="block cursor-not-allowed rounded-lg [&_button]:pointer-events-none">
        {children}
      </span>
    </Tooltip>
  )
}

/** Only a completed protocol response supplies the total. */
export function ContextMeter({ sessionId, loading, stopping, selectionKey, onBusy, onStop, onComplete, onActivityChange, onError }: {
  sessionId: string
  loading: boolean
  stopping: boolean
  selectionKey: string
  onBusy: (value: boolean) => void
  onStop: () => Promise<void>
  onComplete?: () => void
  onActivityChange?: (activity: ContextActivity) => void
  onError: (error: unknown) => void
}) {
  const { t } = useT()
  const { message } = App.useApp()
  const labels = t.context
  const [open, setOpen] = useState(false)
  const [tooltipOpen, setTooltipOpen] = useState(false)
  const [state, setState] = useState<ContextStatus | null>(null)
  const [sending, setSending] = useState(false)
  const previousSelection = useRef(selectionKey)
  const previousStopping = useRef(stopping)
  const observedBusy = useRef(false)
  const epoch = useRef(0)
  const request = useRef(0)
  const complete = useRef(onComplete)
  complete.current = onComplete
  const refresh = useCallback(async (fresh = false) => {
    const generation = epoch.current
    const sequence = ++request.current
    const next = await api.getContext(sessionId, { silent: true, fresh })
    if (generation !== epoch.current || sequence !== request.current) return
    // Compaction's intermediate requests are not the finished conversation window.
    setState(current => next.busy && current?.snapshot ? { ...next, snapshot: current.snapshot } : next)
    const busy = !!next.busy
    onBusy(busy)
    if (observedBusy.current && !busy) {
      const operation = next.operation
      if (operation && operation.status !== 'running') {
        const status = operation.status
        const memoryFailed = status === 'completed' && operation.memory_status === 'failed'
        const content = memoryFailed ? labels.memoryFailed : operation.trigger === 'retry' && status === 'not_needed' ? labels.resumed : labels.status[status]
        const type = memoryFailed || status === 'blocked' || status === 'interrupted' ? 'warning' : status === 'failed' ? 'error' : status === 'completed' ? 'success' : 'info'
        void message[type](content)
      }
      complete.current?.()
    }
    observedBusy.current = busy
  }, [sessionId, onBusy, labels, message])
  useEffect(() => {
    let active = true
    epoch.current += 1
    if (previousSelection.current !== selectionKey) {
      setState(current => current && { ...current, snapshot: null, can_compact: false })
      previousSelection.current = selectionKey
    }
    const run = () => { if (active) void refresh(true).catch(() => {}) }
    run()
    window.addEventListener('focus', run)
    return () => { active = false; epoch.current += 1; window.removeEventListener('focus', run) }
  }, [refresh, selectionKey, loading])
  useEffect(() => {
    if (previousStopping.current && !stopping) void refresh(true).catch(() => {})
    previousStopping.current = stopping
  }, [stopping, refresh])
  const busy = sending || stopping || !!state?.busy
  const activity: ContextActivity = stopping ? 'stopping' : busy ? state?.resuming ? 'resuming' : 'running' : null
  useEffect(() => { onActivityChange?.(activity) }, [activity, onActivityChange])
  useEffect(() => {
    if (!open && !busy && !loading) return
    const timer = window.setInterval(() => { void refresh().catch(() => {}) }, 2000)
    return () => window.clearInterval(timer)
  }, [open, busy, loading, refresh])
  const snapshot = state?.snapshot
  // Rounding up at 19.99% would show 20% while manual compression is disabled.
  const usage = snapshot?.reported_usage
  const used = usage ? usage.input + usage.output : null
  const percent = used != null && snapshot?.context_limit ? Math.floor(used * 1000 / snapshot.context_limit) / 10 : null
  const fill = Math.min(100, percent ?? 0)
  const compact = async (retry = false) => {
    setSending(true)
    onBusy(true)
    try {
      if (retry) await api.retryContext(sessionId, { silent: true })
      else await api.compactContext(sessionId, { silent: true })
      observedBusy.current = true
      await refresh(true)
    } catch (error) {
      onBusy(false)
      onError(contextActionError(error, t))
      if (error instanceof ApiError && error.status === 409) void refresh(true).catch(() => {})
    } finally {
      setSending(false)
    }
  }
  const reason = state?.compact_reason
  const paused = state?.pending?.status === 'paused'
  const disabledReason = loading ? labels.disabled.busy
    : !state?.can_compact ? labels.disabled[reason ?? 'unavailable'] : undefined
  const retryReason = loading ? labels.disabled.busy
    : reason === 'protected' ? labels.disabled.protected : undefined
  const parts = categories.flatMap(([key, color]) => {
    const count = snapshot?.estimated_breakdown?.[key]
    return count && count > 0 ? [{ key, count, color }] : []
  })
  const showParts = parts.length > 1 && parts.reduce((sum, p) => sum + p.count, 0) === used
  return (
    <Popover trigger="click" placement="top" open={open}
      onOpenChange={(value) => {
        setOpen(value)
        setTooltipOpen(false)
        if (value) void refresh(true).catch(() => {})
      }}
      classNames={{ container: 'rounded-lg! p-4!' }}
      content={<div className="flex w-[260px] max-w-[calc(100vw-64px)] flex-col gap-2 text-msa-text-1">
        <div className="flex items-center justify-between text-xs font-semibold">
          <span>{labels.title}</span><span className="tabular-nums">{percent == null ? '—' : `${percent}%`}</span>
        </div>
        {snapshot && used != null && percent != null ? <>
          <div className="text-xs tabular-nums text-msa-text-2">
            {labels.input.replace('{used}', tokens.format(used)).replace('{limit}', tokens.format(snapshot.context_limit))}
          </div>
          <div aria-hidden="true" className="flex h-1.5 overflow-hidden rounded-full bg-msa-fill-3">
            {showParts ? parts.map(({ key, color, count }) => (
              <span key={key} className={color} style={{ width: `${count / snapshot.context_limit * 100}%` }} />
            )) : <span className="bg-msa-icon-neutral" style={{ width: `${fill}%` }} />}
          </div>
          {showParts && <Tooltip title={labels.estimated} mouseEnterDelay={0.5}>
            <dl aria-label={labels.estimated} className="m-0 grid grid-cols-[1fr_auto] gap-x-3 gap-y-1.5 py-1 text-xs text-msa-text-2">
              {parts.map(({ key, color, count }) => (
                <div key={key} className="contents">
                  <dt className="flex items-center gap-2">
                    <span className={`size-2 rounded-full ${color}`} />
                    {labels.parts[key]}
                  </dt>
                  <dd className="m-0 text-right tabular-nums">{tokens.format(count)}</dd>
                </div>
              ))}
            </dl>
          </Tooltip>}
        </> : <p className="m-0 text-xs text-msa-text-2">{paused ? labels.paused : labels.unavailable}</p>}
        {!stopping && busy && <div role="status" className="flex min-h-6 items-center justify-center rounded-md bg-msa-fill-2 px-2 text-xs leading-5 text-msa-text-3">
          {state?.resuming ? labels.resuming : labels.running}
        </div>}
        {!busy && paused && <DisabledHint reason={retryReason}>
          <MsaButton block variant="outlined"
            className="h-auto! min-h-6! rounded-md! bg-msa-fill-4 px-2! py-0.5! text-xs! leading-4! whitespace-normal! hover:bg-msa-fill-3 disabled:hover:bg-msa-fill-4"
            disabled={!!retryReason} onClick={() => { void compact(true) }}>{labels.retry}</MsaButton>
        </DisabledHint>}
        {busy ? <MsaButton block variant="primary"
          className="h-7! rounded-lg! px-3! text-xs!"
          disabled={stopping} onClick={() => { void onStop() }}>{stopping ? labels.stopping : labels.stop}</MsaButton>
          : <DisabledHint reason={disabledReason}>
            <MsaButton block variant="primary"
              className="h-7! rounded-lg! px-3! text-xs!"
              disabled={!!disabledReason} onClick={() => { void compact() }}>{labels.compact}</MsaButton>
          </DisabledHint>}
      </div>}>
      <Tooltip title={labels.title} open={!open && tooltipOpen}
        onOpenChange={(value) => setTooltipOpen(value && !open)}>
        <IconButton
          aria-label={labels.title}
          aria-expanded={open}
          variant="tonal"
          className="shrink-0"
          icon={<span className="h-4 w-4 rounded-full" aria-hidden="true" style={{
            background: `conic-gradient(currentColor ${fill}%, color-mix(in srgb, currentColor 25%, transparent) 0)`,
            maskImage: 'radial-gradient(farthest-side, transparent calc(100% - 2px), var(--msa-text-1) 0)',
            transform: 'scaleX(-1)'
          }} />}
        />
      </Tooltip>
    </Popover>
  )
}
