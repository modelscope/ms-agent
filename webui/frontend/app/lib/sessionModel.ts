import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useRouteLoaderData } from 'react-router'
import { api, enqueueApiWrite, waitForApiWrites } from '~/lib/api'
import type { AgentSettings, ReasoningEffort } from '~/lib/types'

const CHANNEL = 'msa:session-model'
const EMPTY_EFFORTS: Record<string, ReasoningEffort> = {}
type Efforts = Record<string, ReasoningEffort>
type Snapshot = { modelId: string; reasoningEfforts: Efforts }

const WRITE_QUEUE = 'session-selection'
function wakeSignal() {
  let wake!: () => void
  const promise = new Promise<void>((resolve) => { wake = resolve })
  return { promise, wake }
}

/** Only mutations share a FIFO; reads and send readiness belong to a connection. */
export function createSessionModelState(initialId: string, initialEfforts: Efforts, publish: (value: Snapshot) => void) {
  let snapshot: Snapshot = { modelId: initialId, reasoningEfforts: initialEfforts }
  const newState = (sessionId: string | null, broadcast: (id: string) => void) => ({
    sessionId, broadcast, selected: snapshot.modelId, saved: snapshot.modelId,
    efforts: snapshot.reasoningEfforts, savedEfforts: snapshot.reasoningEfforts,
    explicitlySelected: false, modelRevision: 0, thinkingRevision: 0, refreshRevision: 0,
    settledModelRevision: 0, settledThinkingRevision: 0,
    modelError: null as unknown, thinkingError: null as unknown, refreshError: null as unknown,
    needsAuthority: !!sessionId, pending: Promise.resolve() as Promise<unknown>,
    authority: Promise.resolve(), changed: wakeSignal(), detached: wakeSignal(), reads: new AbortController()
  })
  let state = newState(null, () => {})
  let connected = false
  const isCurrent = (target: typeof state) => connected && state === target
  const emit = () => {
    snapshot = { modelId: state.selected, reasoningEfforts: state.efforts }
    publish(snapshot)
  }
  const changed = (target: typeof state) => {
    target.changed.wake()
    target.changed = wakeSignal()
  }
  const detach = (target: typeof state) => {
    target.reads.abort()
    target.detached.wake()
    changed(target)
  }
  const enqueue = <T,>(target: typeof state, run: () => Promise<T>, recover: (failure: unknown) => Promise<never>, settle: () => void): Promise<T> => {
    // Recovery GETs belong to local readiness, not the browser-global mutation tail.
    const request = enqueueApiWrite(WRITE_QUEUE, run).catch(recover).finally(settle)
    target.pending = request
    changed(target)
    void request.catch(() => {})
    return request
  }

  const refresh = (sessionId = state.sessionId): Promise<void> => {
    const target = state
    if (!connected || !target.sessionId || target.sessionId !== sessionId) return Promise.resolve()
    const refreshVersion = ++target.refreshRevision
    const modelVersion = target.modelRevision
    const thinkingVersion = target.thinkingRevision
    // Snapshot prior mutations, but never make them wait for this GET.
    const barrier = target.needsAuthority ? waitForApiWrites(WRITE_QUEUE) : target.pending.catch(() => {})
    const run = async () => {
      if (!isCurrent(target)) return
      const modelSettled = target.settledModelRevision === modelVersion
      const thinkingSettled = target.settledThinkingRevision === thinkingVersion
      try {
        const session = await api.getSession(target.sessionId!, {
          silent: true, fresh: true, signal: target.reads.signal
        })
        if (!isCurrent(target) || target.refreshRevision !== refreshVersion) return
        target.refreshError = null
        target.needsAuthority = false
        if (modelSettled && target.modelRevision === modelVersion
          && target.settledModelRevision === modelVersion) {
          target.saved = target.selected = session.model_id || ''
        }
        if (modelSettled && target.modelRevision === modelVersion
          && target.settledModelRevision === modelVersion && thinkingSettled
          && target.thinkingRevision === thinkingVersion && target.settledThinkingRevision === thinkingVersion) {
          target.savedEfforts = target.efforts = session.reasoning_efforts ?? {}
        }
        changed(target)
        emit()
      } catch (failure) {
        if (target.reads.signal.aborted) return
        if (target.refreshRevision === refreshVersion && target.needsAuthority) target.refreshError = failure
        throw failure
      }
    }
    // Detach even if the transport ignores abort or the mutation barrier is pending.
    const request = Promise.race([barrier.then(run), target.detached.promise])
    if (target.needsAuthority) {
      target.authority = request
      changed(target)
    }
    return request
  }

  const connect = (sessionId: string | null, broadcast: (id: string) => void) => {
    detach(state)
    const target = state = newState(sessionId, broadcast)
    connected = true
    void refresh(sessionId).catch(() => {})
    return () => {
      detach(target)
      if (state === target) connected = false
    }
  }

  const updateDefault = (initialId: string) => {
    if (!connected || state.sessionId || state.explicitlySelected) return
    if (state.saved === initialId && state.selected === initialId) return
    state.saved = state.selected = initialId
    emit()
  }

  // Capture revisions before commit so an old effect cannot overwrite newer choices.
  const captureInitial = (sessionId: string | null) => {
    const target = state
    const modelVersion = target.modelRevision
    const thinkingVersion = target.thinkingRevision
    const modelSettled = target.settledModelRevision === modelVersion
    const thinkingSettled = target.settledThinkingRevision === thinkingVersion
    return (initialId: string, initialEfforts: Efforts) => {
      if (!isCurrent(target) || target.sessionId !== sessionId) return
      if (!sessionId) {
        updateDefault(initialId)
        return
      }
      const applyModel = modelSettled && target.modelRevision === modelVersion
        && target.settledModelRevision === modelVersion
      const applyThinking = applyModel && thinkingSettled
        && target.thinkingRevision === thinkingVersion && target.settledThinkingRevision === thinkingVersion
      if (!applyModel) return
      const shouldPublish = target.selected !== initialId || (applyThinking && (
        Object.keys(target.efforts).length !== Object.keys(initialEfforts).length
        || Object.keys(initialEfforts).some(id => target.efforts[id] !== initialEfforts[id])
      ))
      // Loader revalidation supersedes an older GET, but never clears a local
      // mutation error or releases readiness ahead of an unfinished mutation.
      ++target.refreshRevision
      target.saved = target.selected = initialId
      target.needsAuthority = false
      target.refreshError = null
      if (applyThinking) target.savedEfforts = target.efforts = initialEfforts
      changed(target)
      if (shouldPublish) emit()
    }
  }

  const select = (providerId: string, nextId: string): Promise<AgentSettings> => {
    const target = state
    target.explicitlySelected = true
    const version = ++target.modelRevision
    const thinkingVersion = target.thinkingRevision
    target.selected = nextId
    emit()
    return enqueue(target, async () => {
      const result = target.sessionId
        ? await api.updateSessionModel(target.sessionId, nextId, { silent: true })
        : { settings: await api.putAgentSettings({ default_provider_id: providerId, default_model_id: nextId }, { silent: true }) }
      if (isCurrent(target)) {
        target.saved = nextId
        if ('session' in result) {
          target.needsAuthority = false
          target.refreshError = null
          changed(target)
          target.savedEfforts = result.session.reasoning_efforts ?? {}
          if (target.thinkingRevision === thinkingVersion) target.efforts = target.savedEfforts
        }
        if (target.modelRevision === version) target.modelError = null
        emit()
        if (target.sessionId) target.broadcast(target.sessionId)
      }
      return result.settings
    }, async (failure) => {
      if (target.modelRevision === version) target.modelError = failure
      if (isCurrent(target) && target.modelRevision === version) {
        // Thinking changes cannot supersede a partial model save's rollback.
        if (target.sessionId) {
          try {
            const session = await Promise.race([
              api.getSession(target.sessionId, { silent: true, fresh: true, signal: target.reads.signal }),
              target.detached.promise.then(() => null)
            ])
            if (session && isCurrent(target) && target.modelRevision === version) target.saved = session.model_id || ''
          } catch { /* keep the last persisted selection */ }
        }
        if (isCurrent(target) && target.modelRevision === version) {
          target.selected = target.saved
          emit()
        }
      }
      throw failure
    }, () => { target.settledModelRevision = Math.max(target.settledModelRevision, version) })
  }

  const setThinking = (nextId: string, effort: ReasoningEffort): Promise<void> => {
    const target = state
    const version = ++target.thinkingRevision
    target.efforts = { ...target.efforts, [nextId]: effort }
    emit()
    return enqueue(target, async () => {
      const session = target.sessionId
        ? await api.updateSessionThinking(target.sessionId, nextId, effort, { silent: true })
        : (await api.updateModel(nextId, { reasoning_effort: effort }, { silent: true }), null)
      if (isCurrent(target)) {
        target.savedEfforts = session?.reasoning_efforts ?? { ...target.savedEfforts, [nextId]: effort }
        if (target.thinkingRevision === version) {
          target.efforts = target.savedEfforts
          target.thinkingError = null
        }
        emit()
        if (target.sessionId) target.broadcast(target.sessionId)
      }
    }, async (failure) => {
      if (target.thinkingRevision === version) target.thinkingError = failure
      if (isCurrent(target) && target.thinkingRevision === version) {
        if (target.sessionId) {
          try {
            const session = await Promise.race([
              api.getSession(target.sessionId, { silent: true, fresh: true, signal: target.reads.signal }),
              target.detached.promise.then(() => null)
            ])
            if (session && isCurrent(target) && target.thinkingRevision === version) target.savedEfforts = session.reasoning_efforts ?? {}
          } catch { /* keep the last persisted efforts */ }
        }
        if (isCurrent(target) && target.thinkingRevision === version) {
          target.efforts = target.savedEfforts
          emit()
        }
      }
      throw failure
    }, () => { target.settledThinkingRevision = Math.max(target.settledThinkingRevision, version) })
  }

  const readySelection = async () => {
    const target = state
    for (;;) {
      const pending = target.pending
      const authority = target.needsAuthority ? target.authority : null
      const wake = target.changed.promise
      // Recheck on new writes/authority, including a save that supersedes a stalled GET.
      // Catch failures here so superseded failures still wait for the newest tail.
      await Promise.race([
        Promise.all([pending.catch(() => {}), authority?.catch(() => {})]),
        wake
      ])
      if (pending === target.pending && authority === (target.needsAuthority ? target.authority : null)
        && wake === target.changed.promise) break
    }
    if (target.modelError) throw target.modelError
    if (target.thinkingError) throw target.thinkingError
    if (target.refreshError) throw target.refreshError
    const modelId = target.selected
    return { modelId, reasoningEffort: target.efforts[modelId] }
  }
  const ready = async () => (await readySelection()).modelId
  return { connect, updateDefault, captureInitial, refresh, select, setThinking, ready, readySelection, getSnapshot: () => snapshot }
}

/** Page-local drafts; persisted selections only after a session exists. */
export function useSessionModel(sessionId: string | null, initialId: string, enabled = true, initialEfforts = EMPTY_EFFORTS) {
  const [snapshot, setSnapshot] = useState<Snapshot>({ modelId: initialId, reasoningEfforts: initialEfforts })
  const controller = useRef<ReturnType<typeof createSessionModelState> | null>(null)
  if (!controller.current) controller.current = createSessionModelState(initialId, initialEfforts, setSnapshot)
  const selection = controller.current
  const channel = useRef<BroadcastChannel | null>(null)

  useLayoutEffect(function connectSelection() {
    if (!enabled) return
    const disconnect = selection.connect(sessionId, (id) => channel.current?.postMessage(id))
    if (!sessionId) selection.updateDefault(initialId)
    return disconnect
  }, [enabled, selection, sessionId])

  const loader = useRouteLoaderData<{ sessionId: string; session: unknown }>('routes/project-session')
  // A newly admitted homepage session still receives new-chat defaults as props.
  // Only the matching session loader may authorize a persisted selection.
  const initialSessionId = sessionId && loader?.session ? loader.sessionId : null
  const applyInitial = selection.captureInitial(initialSessionId)
  useEffect(function syncLoaderSelection() {
    if (enabled) applyInitial(initialId, initialEfforts)
  }, [enabled, initialId, initialEfforts, initialSessionId, selection, sessionId])

  useEffect(() => {
    if (!enabled) return
    const reload = () => { void selection.refresh(sessionId).catch(() => {}) }
    window.addEventListener('focus', reload)
    const bus = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel(CHANNEL)
    channel.current = bus
    if (bus) bus.onmessage = (event) => { if (event.data === sessionId) reload() }
    return () => {
      window.removeEventListener('focus', reload)
      bus?.close()
      if (channel.current === bus) channel.current = null
    }
  }, [enabled, selection, sessionId])

  return { ...snapshot, select: selection.select, ready: selection.ready,
    readySelection: selection.readySelection, setThinking: selection.setThinking }
}

export type SessionModelSelection = ReturnType<typeof useSessionModel>
