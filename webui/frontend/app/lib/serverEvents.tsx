import { useEffect, useRef } from 'react'
import { useRevalidator } from 'react-router'
import { api, invalidateSkillSettings } from '~/lib/api'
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
  if (paths.includes('/api/skills/management-settings')) invalidateSkillSettings()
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

export function ServerEventsBridge() {
  const revalidator = useRevalidator()
  const revalidateRef = useRef(revalidator.revalidate)
  revalidateRef.current = revalidator.revalidate

  useEffect(() => {
    if (typeof window === 'undefined' || typeof EventSource === 'undefined') return
    let timer = 0
    let opened = false
    const pendingPaths = new Map<string, Set<Scope> | null>()

    const flush = () => {
      const changes = [...pendingPaths]
      pendingPaths.clear()
      applyServerChanges(changes, revalidateRef.current)
    }

    const onChange = (event: MessageEvent) => {
      try {
        const parsed = JSON.parse(event.data) as { path?: string; scopes?: Scope[] }
        if (typeof parsed.path !== 'string') return
        const scopes = Array.isArray(parsed.scopes) && parsed.scopes.every((scope) => typeof scope === 'string')
          ? parsed.scopes : undefined
        const previous = pendingPaths.get(parsed.path)
        pendingPaths.set(parsed.path, !scopes || previous === null
          ? null : new Set([...(previous ?? []), ...scopes]))
      } catch {
        return
      }
      window.clearTimeout(timer)
      timer = window.setTimeout(flush, COALESCE_MS)
    }
    const onOpen = () => {
      if (opened) resyncResources(revalidateRef.current)
      opened = true
    }
    const es = new EventSource('/api/events')
    es.addEventListener('change', onChange)
    es.addEventListener('open', onOpen)
    const onError = () => {
      if (es.readyState !== EventSource.CLOSED) return
      api.getAuthStatus({ silent: true }).then((auth) => {
        if (auth.enabled && !auth.authenticated) window.location.replace(signInUrl())
      }).catch(() => {})
    }
    es.addEventListener('error', onError)
    return () => {
      window.clearTimeout(timer)
      es.removeEventListener('change', onChange)
      es.removeEventListener('open', onOpen)
      es.removeEventListener('error', onError)
      es.close()
    }
  }, [])
  return null
}
