import { type ReactElement, type Ref, useCallback, useEffect, useImperativeHandle, useRef, useState } from 'react'
import { App, Popover, Tooltip } from 'antd'
import { IconButton } from './IconButton'
import { MsaButton } from './MsaButton'
import { api, ApiError } from '~/lib/api'
import { type Dict, useT } from '~/lib/i18n'
import type { ContextStatus } from '~/lib/types'

export type ContextActivity = { id?: string; status: 'running' | 'stopping' } | null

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

export interface ContextMeterHandle {
  open: () => void
  compact: (report: (error: Error) => void) => Promise<boolean>
}

/** Only a completed protocol response supplies the total. */
export function ContextMeter({ ref, sessionId, loading, stopping, selectionKey, onBusy, onComplete, onActivityChange, onError, onCompactReason }: {
  ref?: Ref<ContextMeterHandle>
  onCompactReason?: (reason?: string) => void
  sessionId: string
  loading: boolean
  stopping: boolean
  selectionKey: string
  onBusy: (value: boolean) => void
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
  const submitting = useRef(false)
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
    if (generation !== epoch.current || sequence !== request.current || submitting.current) return
    setSending(false)
    // Compaction's intermediate requests are not the finished conversation window.
    setState(current => (loading || next.busy) && !next.snapshot?.reported_usage && current?.snapshot?.reported_usage
      ? { ...next, snapshot: current.snapshot, can_compact: false } : next)
    // The conversation stream owns automatic attempts, including Stop. A
    // poll can lag the stream by two seconds or catch a routine budget check.
    const busy = !!next.busy && next.operation?.trigger !== 'auto'
    onBusy(busy)
    if (observedBusy.current && !busy) {
      const operation = next.operation
      // Durable outcomes appear in the timeline. Only transient results need a toast.
      if (operation && operation.trigger !== 'auto' && operation.status !== 'running') {
        const { id, status } = operation
        if (status === 'not_needed' || status === 'interrupted') void message.info(labels.status[status])
        else if (!id) void message.warning(labels.status[status])
      }
      complete.current?.()
    }
    observedBusy.current = busy
  }, [sessionId, onBusy, labels, message, loading])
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
  const manual = state?.busy && state.operation?.trigger === 'manual' ? state.operation : null
  const activeId = manual?.id
  const activity = stopping ? 'stopping' : sending || manual ? 'running' : null
  useEffect(() => {
    onActivityChange?.(activity ? { id: activeId, status: activity } : null)
  }, [activity, activeId, onActivityChange])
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
  const reason = state?.compact_reason
  const disabledReason = busy ? (stopping ? labels.stopping : labels.running)
    : loading ? labels.disabled.busy
    : !state?.can_compact ? labels.disabled[reason ?? 'unavailable'] : undefined
  useEffect(() => { onCompactReason?.(disabledReason) }, [disabledReason, onCompactReason])
  const compact = async (report: (error: Error) => void = onError) => {
    if (disabledReason || submitting.current) return false
    const generation = epoch.current
    submitting.current = true
    setSending(true)
    onBusy(true)
    try {
      await api.compactContext(sessionId, { silent: true })
      if (generation !== epoch.current) return true
      observedBusy.current = true
      return true
    } catch (error) {
      if (generation !== epoch.current) return false
      setSending(false)
      onBusy(false)
      report(contextActionError(error, t))
      return false
    } finally {
      submitting.current = false
      // Keep polling until we have a snapshot, even if the first GET fails.
      if (generation === epoch.current) void refresh(true).catch(() => {})
    }
  }
  const changeOpen = (value: boolean) => {
    setOpen(value)
    setTooltipOpen(false)
    if (value) void refresh(true).catch(() => {})
  }
  useImperativeHandle(ref, () => ({ open: () => changeOpen(true), compact }))
  const parts = categories.flatMap(([key, color]) => {
    const count = snapshot?.estimated_breakdown?.[key]
    return count && count > 0 ? [{ key, count, color }] : []
  })
  const showParts = parts.length > 1 && parts.reduce((sum, p) => sum + p.count, 0) === used
  return (
    <Popover trigger="click" placement="top" open={open}
      onOpenChange={changeOpen}
      classNames={{ container: 'rounded-lg! p-4!' }}
      content={<div className="flex w-[260px] max-w-[calc(100vw-64px)] flex-col gap-2 text-msa-text-1">
        <div className="flex items-center justify-between text-xs font-semibold">
          <span>{labels.title}</span><span className="tabular-nums">{percent == null ? '—' : `${percent}%`}</span>
        </div>
        {snapshot && used != null && percent != null ? <>
          <div className="text-xs tabular-nums text-msa-text-2">
            {labels.input.replace('{used}', tokens.format(used)).replace('{limit}', (snapshot.estimated_limit ? '~' : '') + tokens.format(snapshot.context_limit))}
          </div>
          <div aria-hidden="true" className="flex h-1.5 overflow-hidden rounded-full bg-msa-fill-3">
            {showParts ? parts.map(({ key, color, count }) => (
              <span key={key} className={color} style={{ width: `${count / snapshot.context_limit * 100}%` }} />
            )) : <span className="bg-msa-icon-neutral" style={{ width: `${fill}%` }} />}
          </div>
          {showParts && (
            <dl aria-label={labels.estimated} className="m-0 grid grid-cols-[1fr_auto] gap-x-3 gap-y-1.5 py-1 text-xs text-msa-text-2">
              {parts.map(({ key, color, count }) => (
                <div key={key} className="contents">
                  <dt className="flex items-center gap-2">
                    <span className={`size-2 rounded-full ${color}`} />
                    {labels.parts[key]}
                  </dt>
                  <dd className="m-0 text-right tabular-nums">~{tokens.format(count)}</dd>
                </div>
              ))}
            </dl>
          )}
        </> : <p className="m-0 text-xs text-msa-text-2">{labels.unavailable}</p>}
        <DisabledHint reason={disabledReason}>
          <MsaButton block variant="primary"
            className="h-7! rounded-lg! px-3! text-xs!"
            disabled={!!disabledReason} onClick={() => { void compact() }}>{labels.compact}</MsaButton>
        </DisabledHint>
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
