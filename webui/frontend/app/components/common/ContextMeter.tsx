import { useCallback, useEffect, useRef, useState } from 'react'
import { App, Popover, Tooltip } from 'antd'
import { IconButton } from './IconButton'
import { MsaButton } from './MsaButton'
import { api } from '~/lib/api'
import { useT } from '~/lib/i18n'
import type { ContextStatus } from '~/lib/types'

export type ContextActivity = 'running' | 'stopping' | 'resuming' | null

/** Server estimates describe the last assembled request; the browser never tokenizes. */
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
        if (status === 'failed') onError(new Error(operation.error || operation.error_type || content))
        else void message[type](content)
      }
      complete.current?.()
    }
    observedBusy.current = busy
  }, [sessionId, onBusy, labels, message, onError])
  useEffect(() => {
    let active = true
    epoch.current += 1
    // Only a changed model/thinking selection invalidates the last snapshot.
    if (previousSelection.current !== selectionKey) {
      setState(null)
      previousSelection.current = selectionKey
    }
    const run = () => { if (active) void refresh().catch(() => {}) }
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
  const ratio = snapshot?.ratio
  const percent = ratio == null ? null : Math.round(ratio * 100)
  const fill = Math.min(100, percent ?? 0)
  const compact = async (retry = false) => {
    setSending(true)
    onBusy(true)
    try {
      if (retry) await api.retryContext(sessionId, { silent: true })
      else await api.compactContext(sessionId, { silent: true })
      observedBusy.current = true
      await refresh(true)
    } catch (error) { onBusy(false); onError(error) } finally { setSending(false) }
  }
  const format = (value: number) => value.toLocaleString('en', { notation: 'compact', maximumFractionDigits: 1 })
  return (
    <Popover trigger="click" placement="top" open={open}
      onOpenChange={(value) => { setOpen(value); setTooltipOpen(false) }}
      classNames={{ container: 'rounded-lg! p-4!' }}
      content={<div className="flex w-[204px] max-w-[calc(100vw-64px)] flex-col gap-2 text-msa-text-1">
        <div className="flex items-center justify-between text-xs font-semibold">
          <span>{labels.title}</span><span className="tabular-nums">{percent == null ? '—' : `${percent}%`}</span>
        </div>
        {snapshot ? <>
          <div className="text-xs tabular-nums text-msa-text-2">{labels.input.replace('{used}', format(snapshot.input_tokens)).replace('{limit}', format(snapshot.context_limit))}</div>
          <div className="h-1 overflow-hidden rounded-full bg-msa-fill-3">
            <div className="h-full rounded-full bg-msa-icon-neutral" style={{ width: `${Math.min(100, percent ?? 0)}%` }} />
          </div>
          <div className="space-y-1.5 text-xs text-msa-text-2">
            {Object.entries(snapshot.buckets).map(([key, value]) => <div key={key} className="flex justify-between gap-4">
              <span>{labels.buckets[key as keyof typeof labels.buckets] ?? key}</span><span className="shrink-0 whitespace-nowrap tabular-nums">{format(value)}</span>
            </div>)}
          </div>
          <div className="border-x-0 border-b-0 border-t border-solid border-msa-line-1 pt-2 text-xs text-msa-text-2">
            {labels.reserve.replace('{tokens}', format(snapshot.output_reserve))}
          </div>
        </> : <p className="m-0 text-xs text-msa-text-2">{labels.unavailable}</p>}
        {!stopping && busy && <div role="status" className="flex min-h-6 items-center justify-center rounded-md bg-msa-fill-2 px-2 text-xs leading-5 text-msa-text-3">
          {state?.resuming ? labels.resuming : labels.running}
        </div>}
        {!busy && state?.pending?.status === 'paused' && <MsaButton block variant="outlined"
          className="h-auto! min-h-6! rounded-md! bg-msa-fill-4 px-2! py-0.5! text-xs! leading-4! whitespace-normal! hover:bg-msa-fill-3 disabled:hover:bg-msa-fill-4"
          disabled={loading} onClick={() => { void compact(true) }}>{labels.retry}</MsaButton>}
        {busy ? <MsaButton block variant="primary"
          className="h-7! rounded-lg! px-3! text-xs!"
          disabled={stopping} onClick={() => { void onStop() }}>{stopping ? labels.stopping : labels.stop}</MsaButton>
          : <MsaButton block variant="primary"
            className="h-7! rounded-lg! px-3! text-xs!"
            disabled={loading || !state?.can_compact} onClick={() => { void compact() }}>{labels.compact}</MsaButton>}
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
