import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '~/lib/api'
import { useOnProjectSettingsChanged } from '~/lib/events'
import type { ExecutionMode } from '~/lib/types'

const CHANNEL = 'msa:execution-mode'

export function useSessionMode(sessionId: string | null, initial: ExecutionMode, initialLocked: boolean, initialAvailable: boolean) {
  const [mode, setMode] = useState(initial)
  const [locked, setLocked] = useState(initialLocked)
  const [available, setAvailable] = useState(initialAvailable)
  const [saving, setSaving] = useState(false)
  const selected = useRef(initial)
  const readSequence = useRef(0)
  const revision = useRef(0)
  const needsReload = useRef(false)
  const inFlight = useRef(0)
  const pending = useRef<Promise<unknown>>(Promise.resolve())
  const channel = useRef<BroadcastChannel | null>(null)
  const refresh = useCallback(async () => {
    const read = ++readSequence.current
    const version = revision.current
    const [settings, session] = await Promise.all([
      api.getAgentSettings({ fresh: true }),
      sessionId ? api.getSession(sessionId, { silent: true, fresh: true }) : Promise.resolve(null)
    ])
    if (read !== readSequence.current || version !== revision.current || inFlight.current > 0) return
    needsReload.current = false
    setAvailable(!!settings.decision_available)
    if (session) {
      setLocked(!!session.execution_mode_locked)
      selected.current = session.execution_mode ?? 'standard'
      setMode(selected.current)
    } else {
      selected.current = settings.decision_available ? settings.default_execution_mode ?? 'standard' : 'standard'
      setMode(selected.current)
    }
  }, [sessionId])

  const reload = useCallback(() => { void refresh().catch(() => {}) }, [refresh])
  useOnProjectSettingsChanged(reload, ['agentSettings'], 'global')

  useEffect(() => {
    const bus = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel(CHANNEL)
    const modelBus = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel('msa:session-model')
    channel.current = bus
    if (bus) bus.onmessage = reload
    if (modelBus) modelBus.onmessage = event => { if (event.data === sessionId) reload() }
    window.addEventListener('focus', reload)
    window.addEventListener('msa:session-done', reload)
    reload()
    return () => {
      bus?.close()
      modelBus?.close()
      channel.current = null
      window.removeEventListener('focus', reload)
      window.removeEventListener('msa:session-done', reload)
    }
  }, [reload, sessionId])

  const select = (next: ExecutionMode) => {
    if (locked) return Promise.resolve()
    const version = ++revision.current
    setSaving(true)
    inFlight.current += 1
    const operation = pending.current.catch(() => {}).then(async () => {
      if (sessionId) await api.updateSessionExecutionMode(sessionId, next)
      else await api.putAgentSettings({ default_execution_mode: next })
      if (revision.current === version) {
        needsReload.current = false
        selected.current = next
        setMode(next)
      }
      channel.current?.postMessage(sessionId)
    }).catch(error => {
      if (revision.current === version) {
        needsReload.current = true
      }
      throw error
    }).finally(() => {
      inFlight.current -= 1
      if (revision.current === version) {
        setSaving(false)
        // Already waiting submissions retain the original promise. Don't
        // let a rejected save permanently poison future sends.
        pending.current = Promise.resolve()
        void refresh().catch(() => {})
      }
    })
    pending.current = operation
    void operation.catch(() => {})
    return operation
  }
  const ready = async () => {
    let operation: Promise<unknown>
    do {
      operation = pending.current
      await operation
      // If both the save and its read-back failed, retry the read before
      // committing a new message to a possibly stale mode.
      if (needsReload.current && !inFlight.current) await refresh()
    } while (operation !== pending.current || needsReload.current)
    return selected.current
  }
  return { mode, locked, available, saving, select, ready }
}
export type SessionModeSelection = ReturnType<typeof useSessionMode>
