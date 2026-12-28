import { useEffect } from 'react'
import { invalidateResources, type ResourceChange } from './resources'
import { invalidateMcpHealth } from './mcpHealth'
import type { Scope, WorkspaceFile } from './types'

// ─── URL change (history.replaceState bypass) ───────────────────────────────

const URL_CHANGE = 'msa:urlchange'

/** Dispatch after a history.replaceState so route-bound UI (e.g. the sidebar
 * active highlight) re-reads the real URL. */
export function dispatchUrlChange() {
  if (typeof window !== 'undefined')
    window.dispatchEvent(new Event(URL_CHANGE))
}

/** Re-run `callback` when the address bar is updated via replaceState (bypasses
 * React Router, so useLocation won't fire). */
export function useOnUrlChange(callback: () => void) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    window.addEventListener(URL_CHANGE, callback)
    return () => window.removeEventListener(URL_CHANGE, callback)
  }, [callback])
}

// ─── Workspace files ────────────────────────────────────────────────────────

/** SSE refreshes management writes; created paths can update cards immediately. */
export function dispatchWorkspaceChanged(created?: string[], projectId?: string, refresh = true) {
  if (typeof window === 'undefined') return
  if (refresh) invalidateResources({ kind: 'workspace', scopes: projectId === undefined ? undefined : [`project:${projectId}`] })
  window.dispatchEvent(
    new CustomEvent('msa:workspace-changed', { detail: { created, projectId, refresh } })
  )
}

/** Re-run `callback` whenever workspace files are changed by another component. */
export function useOnWorkspaceChanged(
  callback: (created?: string[], refresh?: boolean) => void,
  projectId?: string
) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    const handler = (e: Event) => {
      const change = (e as CustomEvent<{ created?: string[]; projectId?: string; refresh?: boolean }>).detail
      if (projectId !== undefined && change?.projectId !== undefined && change.projectId !== projectId) return
      callback(change?.created, change?.refresh)
    }
    window.addEventListener('msa:workspace-changed', handler)
    return () => window.removeEventListener('msa:workspace-changed', handler)
  }, [callback, projectId])
}

export interface WorkspaceReferenceDrag {
  projectId: string
  target: HTMLElement | null
  files?: WorkspaceFile[]
}

export function dispatchWorkspaceReferenceDrag(detail: WorkspaceReferenceDrag) {
  window.dispatchEvent(new CustomEvent('msa:workspace-reference-drag', { detail }))
}

export function useOnWorkspaceReferenceDrag(callback: (detail: WorkspaceReferenceDrag) => void) {
  useEffect(() => {
    const handler = (event: Event) => callback((event as CustomEvent<WorkspaceReferenceDrag>).detail)
    window.addEventListener('msa:workspace-reference-drag', handler)
    return () => window.removeEventListener('msa:workspace-reference-drag', handler)
  }, [callback])
}

// ─── MCP / Skill configuration ─────────────────────────────────────────────

/** Dispatch after adding, removing, or toggling an MCP or Skill. Consumers
 * (e.g. the Composer pill counts) re-fetch their merged lists. */
export function dispatchMcpSkillChanged(change: ResourceChange = {}) {
  if (typeof window === 'undefined') return
  if (change.kind) invalidateResources(change)
  else {
    invalidateResources({ kind: 'mcps', scopes: change.scopes })
    invalidateResources({ kind: 'skills', scopes: change.scopes })
  }
  if (change.kind !== 'skills') invalidateMcpHealth()
  window.dispatchEvent(new CustomEvent('msa:mcp-skill-changed', { detail: change }))
}

/** Re-run `callback` whenever MCP/Skill config is changed by another component. */
export function useOnMcpSkillChanged(callback: (change: ResourceChange) => void) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    const handler = (event: Event) => callback((event as CustomEvent<ResourceChange>).detail ?? {})
    window.addEventListener('msa:mcp-skill-changed', handler)
    return () => window.removeEventListener('msa:mcp-skill-changed', handler)
  }, [callback])
}

// ─── Model catalog (providers / models / default) ──────────────────────────

/** Local CRUD can notify without refreshing; SSE refreshes the shared catalog. */
export function dispatchModelsChanged(change: { kind?: 'models' | 'providers'; refresh?: boolean } = {}) {
  if (typeof window === 'undefined') return
  if (change.refresh !== false) {
    if (change.kind !== 'models') {
      invalidateResources({ kind: 'providers' })
    }
    invalidateResources({ kind: 'memoryProviders' })
    invalidateResources({ kind: 'models' })
    invalidateResources({ kind: 'agentSettings' })
  }
  window.dispatchEvent(new Event('msa:models-changed'))
}

/** Re-run `callback` whenever the model catalog is changed by another component
 * or an external API call. */
export function useOnModelsChanged(callback: () => void) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    window.addEventListener('msa:models-changed', callback)
    return () => window.removeEventListener('msa:models-changed', callback)
  }, [callback])
}

// ─── Session turn completion ───────────────────────────────────────────

/** Dispatch when a session's agent turn completes (done frame received).
 * Lets PresenceProvider immediately clear the running spinner instead of
 * waiting for the next heartbeat poll. */
export function dispatchSessionDone(sessionId: string) {
  if (typeof window !== 'undefined')
    window.dispatchEvent(
      new CustomEvent('msa:session-done', { detail: sessionId })
    )
}

/** Listen for session-done events (payload = sessionId string). */
export function useOnSessionDone(callback: (sessionId: string) => void) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    const handler = (e: Event) => callback((e as CustomEvent).detail)
    window.addEventListener('msa:session-done', handler)
    return () => window.removeEventListener('msa:session-done', handler)
  }, [callback])
}

// ─── Session turn start ────────────────────────────────────────

/** Dispatch when a turn is SENT for a session (and for a brand-new chat, the
 * moment the backend hands back its id). The mirror image of
 * `dispatchSessionDone`: without it the sidebar spinner only appeared on the
 * next heartbeat, up to a full poll interval after the user pressed send. */
export function dispatchSessionStarted(sessionId: string) {
  if (typeof window !== 'undefined')
    window.dispatchEvent(
      new CustomEvent('msa:session-started', { detail: sessionId })
    )
}

/** Listen for session-started events (payload = sessionId string). */
export function useOnSessionStarted(callback: (sessionId: string) => void) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    const handler = (e: Event) => callback((e as CustomEvent).detail)
    window.addEventListener('msa:session-started', handler)
    return () => window.removeEventListener('msa:session-started', handler)
  }, [callback])
}

/** Accepted queue state from receipts or SSE; null clears the session's marker. */
export interface SessionInputsStatus {
  sessionId: string
  status: 'queued' | 'paused' | null
}

export function dispatchSessionInputsChanged(detail: SessionInputsStatus) {
  if (typeof window !== 'undefined')
    window.dispatchEvent(new CustomEvent('msa:session-inputs-changed', { detail }))
}

export function useOnSessionInputsChanged(callback: (detail: SessionInputsStatus) => void) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    const handler = (event: Event) => callback((event as CustomEvent<SessionInputsStatus>).detail)
    window.addEventListener('msa:session-inputs-changed', handler)
    return () => window.removeEventListener('msa:session-inputs-changed', handler)
  }, [callback])
}

export interface SessionWaitingStatus {
  sessionId: string
  status: 'permission' | 'question' | null
}

export function dispatchSessionWaitingChanged(detail: SessionWaitingStatus) {
  if (typeof window !== 'undefined')
    window.dispatchEvent(new CustomEvent('msa:session-waiting-changed', { detail }))
}

export function useOnSessionWaitingChanged(callback: (detail: SessionWaitingStatus) => void) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    const handler = (event: Event) => callback((event as CustomEvent<SessionWaitingStatus>).detail)
    window.addEventListener('msa:session-waiting-changed', handler)
    return () => window.removeEventListener('msa:session-waiting-changed', handler)
  }, [callback])
}

export function dispatchInteractionResolved() {
  if (typeof window !== 'undefined') window.dispatchEvent(new Event('msa:interaction-resolved'))
}

export function useOnInteractionResolved(callback: () => void) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    window.addEventListener('msa:interaction-resolved', callback)
    return () => window.removeEventListener('msa:interaction-resolved', callback)
  }, [callback])
}

// ─── Project settings changed ───────────────────────────────

/** Dispatch after saving a project's editable settings (instructions, memory
 * model config, name…). Widgets that cache this data re-fetch when they hear it
 * instead of requiring a full page reload. */
type SettingsKind = 'agentSettings' | 'instructions' | 'memory' | 'profile' | 'project' | 'searchSettings'
export interface SettingsChange {
  kind?: SettingsKind
  scopes?: Scope[]
  refresh?: boolean
}

export function dispatchProjectSettingsChanged(change: SettingsChange = {}) {
  if (typeof window === 'undefined') return
  if (change.refresh !== false) {
    if (!change.kind || change.kind === 'agentSettings') invalidateResources({ kind: 'agentSettings' })
    if (!change.kind || change.kind === 'searchSettings') invalidateResources({ kind: 'searchSettings' })
  }
  window.dispatchEvent(new CustomEvent('msa:project-settings-changed', { detail: change }))
}

export function matchesSettingsChange(change: SettingsChange, kinds?: SettingsKind[], scope?: Scope) {
  return change.refresh !== false && (!change.kind || !kinds || kinds.includes(change.kind))
    && (!change.scopes || !scope || change.scopes.includes(scope))
}

export function useOnProjectSettingsChanged(callback: () => void, kinds?: SettingsKind[], scope?: Scope) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    const handler = (event: Event) => {
      const change = (event as CustomEvent<SettingsChange>).detail ?? {}
      if (matchesSettingsChange(change, kinds, scope)) callback()
    }
    window.addEventListener('msa:project-settings-changed', handler)
    return () => window.removeEventListener('msa:project-settings-changed', handler)
  }, [callback, kinds, scope])
}

// ─── Project list (create / rename / delete a project) ─────────────────────

/** Dispatch after a project is created, renamed or deleted. Loader-backed views
 * (sidebar, project detail) refresh through the layout revalidate, but the
 * homepage Composer's project picker seeds its list into its own state once at
 * mount — it re-fetches on this event so an externally added project shows up.
 * Fired by the server-event bridge for `/api/projects`. */
export function dispatchProjectsChanged() {
  if (typeof window !== 'undefined')
    window.dispatchEvent(new Event('msa:projects-changed'))
}

/** Re-run `callback` whenever the project list changes elsewhere or via an
 * external API call. */
export function useOnProjectsChanged(callback: () => void) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    window.addEventListener('msa:projects-changed', callback)
    return () => window.removeEventListener('msa:projects-changed', callback)
  }, [callback])
}
