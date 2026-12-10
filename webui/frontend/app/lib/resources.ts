import { useCallback, useEffect, useMemo, useSyncExternalStore } from 'react'
import { useRouteLoaderData } from 'react-router'
import type { loader as appLoader } from '~/layouts/app'
import { api } from './api'
import type { AgentSettings, Mcp, MemoryProviderOption, Model, Provider, Scope, SearchSettings, Skill, WorkspaceFile } from './types'

export interface ResourceChange {
  kind?: Kind
  scopes?: Scope[]
}

type ResourceItems = {
  mcps: Mcp[]
  skills: Skill[]
  providers: Provider[]
  models: Model[]
  agentSettings: AgentSettings
  searchSettings: SearchSettings
  memoryProviders: MemoryProviderOption[]
  workspace: WorkspaceFile[]
}
type Kind = keyof ResourceItems
const fetchers: { [K in Kind]: (scope: Scope) => Promise<ResourceItems[K]> } = {
  mcps: (scope) => api.listMcps(scope, { fresh: true }),
  skills: (scope) => api.listSkills(scope, { silent: true, fresh: true }),
  providers: () => api.listProviders({ fresh: true }),
  models: () => api.listModels(undefined, { fresh: true }),
  agentSettings: () => api.getAgentSettings({ fresh: true }),
  searchSettings: () => api.getSearchSettings({ fresh: true }),
  memoryProviders: () => api.listMemoryProviders({ fresh: true }),
  workspace: (scope) => api.listWorkspaceFiles(scope.slice('project:'.length), { silent: true, fresh: true })
}
type Snapshot<K extends Kind> = {
  items: ResourceItems[K] | null
  refreshing: boolean
  failed: boolean
}
type Entry<K extends Kind> = {
  kind: K
  scope: Scope
  snapshot: Snapshot<K>
  listeners: Set<() => void>
  generation: number
  stale: boolean
  pending: Promise<ResourceItems[K]> | null
  initial: ResourceItems[K] | undefined
}
const entries = new Map<string, Entry<Kind>>()

function entryFor<K extends Kind>(
  kind: K,
  scope: Scope,
  initial?: ResourceItems[K]
): Entry<K> {
  const key = `${kind}:${scope}`
  let entry = entries.get(key)
  if (!entry) {
    entry = {
      kind,
      scope,
      snapshot: { items: initial ?? null, refreshing: false, failed: false },
      listeners: new Set(),
      generation: 0,
      stale: initial === undefined,
      pending: null,
      initial
    }
    entries.set(key, entry)
  }
  return entry as Entry<K>
}

function publish<K extends Kind>(entry: Entry<K>, snapshot: Snapshot<K>) {
  entry.snapshot = snapshot
  entry.listeners.forEach((listener) => listener())
}

export function refreshResource<K extends Kind>(
  kind: K,
  scope: Scope
): Promise<ResourceItems[K]> {
  const entry = entryFor(kind, scope)
  if (entry.pending) return entry.pending
  const generation = entry.generation
  entry.stale = false
  publish(entry, { ...entry.snapshot, refreshing: true })
  const pending = fetchers[kind](scope)
    .then((items) => {
      if (generation === entry.generation)
        publish(entry, {
          items: items as ResourceItems[K],
          refreshing: false,
          failed: false
        })
      return items as ResourceItems[K]
    })
    .catch((error) => {
      if (generation === entry.generation) {
        entry.stale = true
        publish(entry, { ...entry.snapshot, refreshing: false, failed: true })
      }
      throw error
    })
    .finally(() => {
      entry.pending = null
      if (generation !== entry.generation && entry.listeners.size)
        void refreshResource(kind, scope).catch(() => {})
    })
  entry.pending = pending
  return pending
}

export function invalidateResources(change: ResourceChange = {}) {
  for (const entry of entries.values()) {
    if (change.kind && change.kind !== entry.kind) continue
    if (change.scopes && !change.scopes.includes(entry.scope)) continue
    entry.generation++
    entry.stale = true
    if (entry.listeners.size && !entry.pending)
      void refreshResource(entry.kind, entry.scope).catch(() => {})
  }
}

export function clearResources() {
  entries.clear()
}

export function getResourceSnapshot<K extends Kind>(kind: K, scope: Scope) {
  return entryFor(kind, scope).snapshot
}

export function subscribeResource(kind: Kind, scope: Scope, listener: () => void) {
  const entry = entryFor(kind, scope)
  entry.listeners.add(listener)
  return () => { entry.listeners.delete(listener) }
}

function useResource<K extends Kind>(kind: K, scope: Scope | null) {
  const app = useRouteLoaderData<typeof appLoader>('layouts/app')
  const settings = useRouteLoaderData<{
    scope: Scope
    skills?: Skill[]
    mcps?: Mcp[]
  }>('routes/settings/mcp-skills')
  const catalog = useRouteLoaderData<Pick<ResourceItems, 'providers' | 'models' | 'agentSettings'>>('routes/settings/models')
  const search = useRouteLoaderData<Pick<ResourceItems, 'searchSettings'>>('routes/settings/search')
  const personalization = useRouteLoaderData<Pick<ResourceItems, 'agentSettings'>>('routes/settings/personalization')
  const globals: Partial<ResourceItems> = {
    mcps: app?.globalMcps,
    skills: app?.globalSkills,
    providers: catalog?.providers ?? app?.providers,
    models: catalog?.models ?? app?.models,
    agentSettings: personalization?.agentSettings ?? catalog?.agentSettings ?? app?.agentSettings,
    searchSettings: search?.searchSettings ?? app?.searchSettings
  }
  const listed = settings?.scope === scope
    ? kind === 'mcps' ? settings.mcps : kind === 'skills' ? settings.skills : undefined
    : undefined
  const initial = scope === 'global' ? globals[kind] ?? listed : listed
  const serverSnapshot = useMemo<Snapshot<K>>(() => ({
    items: (initial as ResourceItems[K] | undefined) ??
      (scope ? null : [] as unknown as ResourceItems[K]),
    refreshing: false,
    failed: false
  }), [initial, scope])
  const entry = typeof window !== 'undefined' && scope
    ? entryFor(kind, scope, initial as ResourceItems[K] | undefined)
    : null
  const subscribe = useCallback((listener: () => void) =>
    scope ? subscribeResource(kind, scope, listener) : () => {}, [kind, scope])
  const getSnapshot = useCallback(() => entry?.snapshot ?? serverSnapshot, [entry, serverSnapshot])
  const snapshot = useSyncExternalStore(subscribe, getSnapshot, () => serverSnapshot)
  const refresh = useCallback(() => scope
    ? refreshResource(kind, scope)
    : Promise.resolve([] as unknown as ResourceItems[K]), [kind, scope])
  useEffect(() => {
    if (!entry) return
    if (initial !== undefined && initial !== entry.initial) {
      entry.initial = initial as ResourceItems[K]
      if (!entry.pending && !entry.stale)
        publish(entry, { items: initial as ResourceItems[K], refreshing: false, failed: false })
    }
    if (entry.stale || entry.snapshot.items === null)
      void refresh().catch(() => {})
  }, [entry, initial, refresh])
  return { ...snapshot, refresh }
}

export const useSkills = (scope: Scope | null) => useResource('skills', scope)
export const useMcps = (scope: Scope | null) => useResource('mcps', scope)
export const useProviders = () => useResource('providers', 'global')
export const useModels = () => useResource('models', 'global')
export const useAgentSettings = () => useResource('agentSettings', 'global')
export const useSearchSettings = () => useResource('searchSettings', 'global')
export const useMemoryProviders = () => useResource('memoryProviders', 'global')
export const useWorkspaceFiles = (projectId: string | null) => useResource('workspace', projectId === null ? null : `project:${projectId}`)
