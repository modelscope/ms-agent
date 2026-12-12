import { useEffect, useRef } from 'react'
import { useRevalidator } from 'react-router'
import { api, invalidateSkillSettings, subscribeApiChanges, type ApiChange } from '~/lib/api'
import { signInUrl } from '~/lib/auth'
import { invalidateResources } from '~/lib/resources'
import { invalidateMcpHealth } from '~/lib/mcpHealth'
import type { Scope } from '~/lib/types'
import {
  dispatchMcpSkillChanged,
  dispatchModelsChanged,
  dispatchProjectSettingsChanged,
  dispatchProjectsChanged,
  dispatchWorkspaceChanged
} from '~/lib/events'

const COALESCE_MS = 250
const MAX_WAIT_MS = 1000

function resyncResources(revalidate: () => void) {
  invalidateSkillSettings()
  invalidateResources()
  invalidateMcpHealth()
  window.dispatchEvent(new CustomEvent('msa:project-settings-changed', { detail: {} }))
  window.dispatchEvent(new CustomEvent('msa:workspace-changed', { detail: {} }))
  revalidate()
}

export function applyServerChanges(changes: [string, Set<Scope> | null][], revalidate: () => void) {
  const paths = changes.map(([path]) => path)
  if (paths.includes('/api/events/resync')) {
    resyncResources(revalidate)
    return
  }
  if (paths.includes('/api/skills/management-settings')) {
    invalidateSkillSettings()
    invalidateResources({ kind: 'skillSettings' })
  }
  if (paths.some((path) => !/^\/api\/(mcps|skills|models|providers|agent-settings|instructions|profile|search-settings)(\/|$)/.test(path)
    && path !== '/api/memory/check'
    && !/^\/api\/projects\/[^/]+\/(workspace|memory)(\/|$)/.test(path))) revalidate()
  for (const kind of ['mcps', 'skills'] as const) {
    const affected = changes.filter(([path]) => path.startsWith(`/api/${kind}`)
      && path !== '/api/skills/management-settings')
    if (!affected.length) continue
    const scopes = affected.some(([, scopes]) => scopes === null)
      ? undefined : [...new Set(affected.flatMap(([, scopes]) => [...scopes!]))]
    dispatchMcpSkillChanged({ kind, scopes })
  }
  const providerChanged = paths.some((path) => /^\/api\/providers(\/|$)/.test(path))
  const modelChanged = paths.some((path) => /^\/api\/models(\/|$)/.test(path)
    || /^\/api\/sessions\/[^/]+\/thinking$/.test(path))
  if (providerChanged || modelChanged) dispatchModelsChanged({ kind: providerChanged ? 'providers' : 'models' })
  const projects = new Set(paths.flatMap((path) => {
    const match = /^\/api\/projects\/([^/]+)\/workspace(\/|$)/.exec(path)
    return match ? [decodeURIComponent(match[1])] : []
  }))
  for (const projectId of projects) dispatchWorkspaceChanged(undefined, projectId)
  if (paths.some((path) => /\/projects(\/[^/]+)?$/.test(path))) dispatchProjectsChanged()
  const settings = new Map<string, Set<Scope> | null>()
  for (const [path, scopes] of changes) {
    const project = /^\/api\/projects\/([^/]+)(?:\/memory(?:\/|$)|$)/.exec(path)
    const kind = project ? path.includes('/memory') ? 'memory' : 'project'
      : path === '/api/agent-settings' || /^\/api\/sessions\/[^/]+\/model$/.test(path) ? 'agentSettings'
      : path === '/api/instructions' ? 'instructions'
      : path === '/api/profile' ? 'profile'
      : /^\/api\/search-settings(\/|$)/.test(path) ? 'searchSettings' : null
    if (!kind) continue
    const affected = project ? new Set<Scope>([`project:${decodeURIComponent(project[1])}`]) : scopes
    const previous = settings.get(kind)
    settings.set(kind, affected === null || previous === null ? null : new Set([...(previous ?? []), ...affected]))
  }
  for (const [kind, scopes] of settings) {
    if (kind === 'agentSettings' && (providerChanged || modelChanged)) continue
    dispatchProjectSettingsChanged({
      kind: kind as import('./events').SettingsChange['kind'], scopes: scopes ? [...scopes] : undefined
    })
  }
}

export function createServerChangeQueue(revalidate: () => void) {
  let timer: ReturnType<typeof setTimeout> | undefined
  let maxTimer: ReturnType<typeof setTimeout> | undefined
  const pendingPaths = new Map<string, Set<Scope> | null>()
  const flush = () => {
    clearTimeout(timer)
    clearTimeout(maxTimer)
    timer = maxTimer = undefined
    const changes = [...pendingPaths]
    pendingPaths.clear()
    if (changes.length) applyServerChanges(changes, revalidate)
  }
  return {
    enqueue({ path, scopes }: ApiChange) {
      const previous = pendingPaths.get(path)
      pendingPaths.set(path, !scopes || previous === null
        ? null : new Set([...(previous ?? []), ...scopes]))
      clearTimeout(timer)
      timer = setTimeout(flush, COALESCE_MS)
      if (maxTimer === undefined) maxTimer = setTimeout(flush, MAX_WAIT_MS)
    },
    flush,
    dispose() {
      clearTimeout(timer)
      clearTimeout(maxTimer)
      timer = maxTimer = undefined
      pendingPaths.clear()
    }
  }
}

export function ServerEventsBridge() {
  const revalidator = useRevalidator()
  const revalidateRef = useRef(revalidator.revalidate)
  revalidateRef.current = revalidator.revalidate

  useEffect(() => {
    if (typeof window === 'undefined') return
    let disposed = false
    let retryDelay = 1000
    let retryTimer: ReturnType<typeof setTimeout> | undefined
    let es: EventSource | null = null
    const queue = createServerChangeQueue(() => { revalidateRef.current() })
    const stopLocal = subscribeApiChanges(queue.enqueue)

    const onChange = (event: MessageEvent) => {
      try {
        const parsed = JSON.parse(event.data) as { path?: string; scopes?: Scope[] }
        if (typeof parsed.path !== 'string') return
        const scopes = Array.isArray(parsed.scopes) && parsed.scopes.every((scope) => typeof scope === 'string')
          ? parsed.scopes : undefined
        queue.enqueue({ path: parsed.path, scopes })
      } catch {
        return
      }
    }
    const onReady = () => {
      retryDelay = 1000
      resyncResources(revalidateRef.current)
    }
    const disconnect = () => {
      es?.removeEventListener('change', onChange)
      es?.removeEventListener('ready', onReady)
      es?.removeEventListener('error', onError)
      es?.close()
      es = null
    }
    const reconnect = () => {
      if (disposed || retryTimer !== undefined) return
      retryTimer = setTimeout(() => {
        retryTimer = undefined
        connect()
      }, retryDelay)
      retryDelay = Math.min(retryDelay * 2, 30_000)
    }
    const onError = () => {
      if (!es || es.readyState !== EventSource.CLOSED) return
      disconnect()
      api.getAuthStatus({ silent: true }).then((auth) => {
        if (disposed) return
        if (auth.enabled && !auth.authenticated) window.location.replace(signInUrl())
        else reconnect()
      }).catch(reconnect)
    }
    const connect = () => {
      if (disposed || typeof EventSource === 'undefined') return
      es = new EventSource('/api/events')
      es.addEventListener('change', onChange)
      es.addEventListener('ready', onReady)
      es.addEventListener('error', onError)
    }
    connect()
    return () => {
      disposed = true
      clearTimeout(retryTimer)
      stopLocal()
      queue.dispose()
      disconnect()
    }
  }, [])
  return null
}
