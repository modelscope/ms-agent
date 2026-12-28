import { useCallback, useEffect, useMemo, useSyncExternalStore } from 'react'
import { useRouteLoaderData } from 'react-router'
import type { loader as appLoader } from '~/layouts/app'
import { api, invalidateSkillSettings } from './api'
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
  skillSettings: { auto_check: boolean }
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
  skillSettings: () => {
    invalidateSkillSettings()
    return api.skillManagementSettings()
  },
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
type ResourceVersions = { resourceVersions?: Record<string, number> }

export async function loadResourceSnapshot<T>(
  load: () => Promise<T>, resources: { kind: Kind; scope: Scope }[] = []
) {
  for (const { kind, scope } of resources) entryFor(kind, scope)
  // A loader may finish after a newer resource refresh or invalidation.
  const resourceVersions = Object.fromEntries([...entries].map(([key, entry]) => [key, entry.generation]))
  return { ...await load(), resourceVersions }
}

export function seedResource<K extends Kind>(
  kind: K, scope: Scope, initial: ResourceItems[K], generation = 0
) {
  const entry = entryFor(kind, scope)
  if (entry.initial === initial) return
  entry.initial = initial
  if (entry.generation !== generation) return
  entry.generation++
  entry.stale = false
  publish(entry, { items: initial, refreshing: false, failed: false })
}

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

// Commit the server's actual paths (including deduplicated names) before
// notifying consumers. A listing started before upload can no longer replace
// them, even if the chat remounts before the workspace change event arrives.
export function recordWorkspaceUploads(projectId: string, uploads: WorkspaceFile[]) {
  const entry = entryFor('workspace', `project:${projectId}`)
  entry.generation++
  if (entry.pending) entry.stale = true
  const { items } = entry.snapshot
  if (!items) return // Never promote a partial listing to a complete one.
  const files = new Map(items.map(file => [file.path, file]))
  for (const file of uploads) files.set(file.path, file)
  publish(entry, { ...entry.snapshot, items: [...files.values()] })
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
      if (generation === entry.generation) {
        entry.generation++
        publish(entry, {
          items: items as ResourceItems[K],
          refreshing: false,
          failed: false
        })
      }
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
      if (generation !== entry.generation && entry.stale && entry.listeners.size)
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
  return () => {
    entry.listeners.delete(listener)
    if (!entry.listeners.size) entry.stale = true
  }
}

function useResource<K extends Kind>(kind: K, scope: Scope | null) {
  const app = useRouteLoaderData<Awaited<ReturnType<typeof appLoader>> & ResourceVersions>('layouts/app')
  const settings = useRouteLoaderData<{
    scope: Scope
    skills?: Skill[]
    mcps?: Mcp[]
  } & ResourceVersions>('routes/settings/mcp-skills')
  const catalog = useRouteLoaderData<Pick<ResourceItems, 'providers' | 'models' | 'agentSettings'> & ResourceVersions>('routes/settings/models')
  const search = useRouteLoaderData<Pick<ResourceItems, 'searchSettings'> & ResourceVersions>('routes/settings/search')
  const personalization = useRouteLoaderData<Pick<ResourceItems, 'agentSettings'> & ResourceVersions>('routes/settings/personalization')
  const listed = settings?.scope === scope
    ? kind === 'mcps' ? settings.mcps : kind === 'skills' ? settings.skills : undefined
    : undefined
  // Pair each value with the loader that actually supplied it. A matching
  // settings list is newer than the still-mounted app loader, even globally.
  const globalSource = kind === 'providers' ? catalog?.providers != null ? catalog : app
    : kind === 'models' ? catalog?.models != null ? catalog : app
    : kind === 'agentSettings' ? personalization?.agentSettings != null ? personalization
      : catalog?.agentSettings != null ? catalog : app
    : kind === 'searchSettings' ? search?.searchSettings != null ? search : app : app
  const source = listed !== undefined ? settings : scope === 'global' ? globalSource : undefined
  const initial = listed ?? (scope === 'global'
    ? kind === 'mcps' ? app?.globalMcps
      : kind === 'skills' ? app?.globalSkills
      : (globalSource as Partial<ResourceItems> | undefined)?.[kind]
    : undefined)
  const generation = scope ? source?.resourceVersions?.[`${kind}:${scope}`] ?? 0 : 0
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
    if (initial !== undefined)
      seedResource(kind, entry.scope, initial as ResourceItems[K], generation)
    if (entry.stale || entry.snapshot.items === null)
      void refresh().catch(() => {})
  }, [entry, kind, initial, generation, refresh])
  return { ...snapshot, refresh }
}

export const useSkills = (scope: Scope | null) => useResource('skills', scope)
export const useMcps = (scope: Scope | null) => useResource('mcps', scope)
export const useProviders = () => useResource('providers', 'global')
export const useModels = () => useResource('models', 'global')
export const useAgentSettings = () => useResource('agentSettings', 'global')
export const useSearchSettings = () => useResource('searchSettings', 'global')
export const useSkillSettings = () => useResource('skillSettings', 'global')
export const useMemoryProviders = () => useResource('memoryProviders', 'global')
export const useWorkspaceFiles = (projectId: string | null) => useResource('workspace', projectId === null ? null : `project:${projectId}`)
