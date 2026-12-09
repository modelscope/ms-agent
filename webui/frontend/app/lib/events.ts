/**
 * Lightweight cross-component event bus.
 *
 * Convention: when a component mutates data that OTHER mounted components
 * display (e.g. workspace files), it dispatches a named event here. Consumers
 * listen via the corresponding `useOn*` hook and refresh their local state.
 * This avoids global stores / prop drilling / React context for infrequent,
 * fire-and-forget sync.
 *
 * Adding a new sync need means adding a `dispatch*` + `useOn*` pair below —
 * keep the event name in the `msa:` namespace and document it at its
 * definition, so this file stays the single registry of cross-component events.
 */
import { useEffect } from 'react'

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

/** Dispatch after any operation that changes workspace files from OUTSIDE the
 * consuming panel (e.g. NewProjectModal upload, chat-side file creation).
 * Panels that load their own file list (WorkspacePanel, SessionRightRail)
 * listen and re-fetch. `created` optionally carries paths known to exist NOW
 * (e.g. files a streaming turn just wrote) — listeners can merge them
 * optimistically instead of waiting for the refetch, so a freshly written
 * file never flashes as "deleted". */
export function dispatchWorkspaceChanged(created?: string[]) {
  if (typeof window !== 'undefined')
    window.dispatchEvent(
      new CustomEvent('msa:workspace-changed', { detail: { created } })
    )
}

/** Re-run `callback` whenever workspace files are changed by another component. */
export function useOnWorkspaceChanged(
  callback: (created?: string[]) => void
) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    const handler = (e: Event) =>
      callback((e as CustomEvent<{ created?: string[] }>).detail?.created)
    window.addEventListener('msa:workspace-changed', handler)
    return () => window.removeEventListener('msa:workspace-changed', handler)
  }, [callback])
}

// ─── MCP / Skill configuration ─────────────────────────────────────────────

/** Dispatch after adding, removing, or toggling an MCP or Skill. Consumers
 * (e.g. the Composer pill counts) re-fetch their merged lists. */
export function dispatchMcpSkillChanged() {
  if (typeof window !== 'undefined')
    window.dispatchEvent(new Event('msa:mcp-skill-changed'))
}

/** Re-run `callback` whenever MCP/Skill config is changed by another component. */
export function useOnMcpSkillChanged(callback: () => void) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    window.addEventListener('msa:mcp-skill-changed', callback)
    return () => window.removeEventListener('msa:mcp-skill-changed', callback)
  }, [callback])
}

// ─── Model catalog (providers / models / default) ──────────────────────────

/** Dispatch after adding, editing, removing or reordering a provider or model,
 * or changing the default model. Consumers that seed the model catalog into
 * their own state (the Composer picker, the Settings → Models page) re-fetch
 * providers + models + agent settings. Fired by the server-event bridge for
 * `/api/models` and `/api/providers`, so an external API call updates the
 * picker the same way an in-tab edit does. */
export function dispatchModelsChanged() {
  if (typeof window !== 'undefined')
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

// ─── Project settings changed ───────────────────────────────

/** Dispatch after saving a project's editable settings (instructions, memory
 * model config, name…). Widgets that cache this data re-fetch when they hear it
 * instead of requiring a full page reload. */
export function dispatchProjectSettingsChanged() {
  if (typeof window !== 'undefined')
    window.dispatchEvent(new Event('msa:project-settings-changed'))
}

export function useOnProjectSettingsChanged(callback: () => void) {
  useEffect(() => {
    if (typeof window === 'undefined') return
    window.addEventListener('msa:project-settings-changed', callback)
    return () =>
      window.removeEventListener('msa:project-settings-changed', callback)
  }, [callback])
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
