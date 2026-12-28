import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState
} from 'react'
import { useOnWorkspaceChanged } from '~/lib/events'
import { useWorkspaceFiles } from '~/lib/resources'
import type { WorkspaceFile } from '~/lib/types'

/**
 * Live set of the project workspace's file paths, shared by the chat column.
 *
 * File step cards ("modified: x", "read: x") and user-bubble attachments show
 * a disabled "deleted" state when their file no longer exists. History replay
 * bakes an `exists` flag in, but that snapshot goes stale the moment the user
 * renames/deletes the file in the workspace rail. This provider keeps a fresh
 * path set from the shared project-scoped listing. Workspace change events
 * invalidate that listing once for all consumers; known created paths are
 * merged optimistically until the authoritative snapshot arrives.
 *
 * `null` = not loaded yet → consumers fall back to the server-baked flag.
 */
const WorkspaceFileSetContext = createContext<Set<string> | null>(null)
const WorkspaceProjectContext = createContext<string | null>(null)

export function WorkspaceFilesProvider({
  projectId,
  children
}: {
  projectId: string | null
  children: React.ReactNode
}) {
  const { items } = useWorkspaceFiles(projectId)
  const [optimistic, setOptimistic] = useState<{
    projectId: string
    snapshot: WorkspaceFile[] | null
    paths: Set<string>
  } | null>(null)

  // Scope optimistic paths to both the project and the snapshot they augment.
  // A new authoritative list supersedes them, including paths since deleted.
  useEffect(() => {
    setOptimistic((prev) =>
      prev && (prev.projectId !== projectId || prev.snapshot !== items)
        ? null
        : prev
    )
  }, [projectId, items])

  const onChanged = useCallback(
    (created?: string[]) => {
      if (!projectId || !created?.length) return
      setOptimistic((prev) => {
        const paths = new Set(
          prev?.projectId === projectId && prev.snapshot === items
            ? prev.paths
            : []
        )
        for (const path of created) if (path) paths.add(path)
        return { projectId, snapshot: items, paths }
      })
    },
    [projectId, items]
  )
  useOnWorkspaceChanged(onChanged, projectId ?? undefined)

  const extra =
    optimistic?.projectId === projectId && optimistic.snapshot === items
      ? optimistic.paths
      : null
  const fileSet = useMemo(() => {
    if (!projectId) return null
    if (items === null && !extra?.size) return null
    const paths = new Set(items?.map((file) => file.path) ?? [])
    if (extra) for (const path of extra) paths.add(path)
    return paths
  }, [projectId, items, extra])

  return (
    <WorkspaceProjectContext.Provider value={projectId}>
      <WorkspaceFileSetContext.Provider value={fileSet}>
        {children}
      </WorkspaceFileSetContext.Provider>
    </WorkspaceProjectContext.Provider>
  )
}

/** The active workspace also covers homepage chats whose URL changes without
 * a router navigation, so route params do not yet contain the project. */
export function useWorkspaceProjectId(): string | null {
  return useContext(WorkspaceProjectContext)
}

/** The current workspace path set, or null while unknown (no provider / not
 * loaded yet). */
export function useWorkspaceFileSet(): Set<string> | null {
  return useContext(WorkspaceFileSetContext)
}

/**
 * Authoritative per-path deleted state from the session's artifact ledger
 * (backend `list_artifacts`, which runs a real `os.stat` against the exact
 * root each write was recorded under).
 *
 * The workspace file SET above is only a fuzzy, curated view: it hides
 * framework internals, can lag a beat behind the disk, and its relative paths
 * need not line up with a turn's recorded `changed_files` (nesting, differing
 * roots). A bare `!fileSet.has(path)` membership test therefore mis-flags live
 * files as deleted. When a path is present in this ledger map, trust it over
 * the set heuristic. `null` = no ledger available (fall back to the set).
 */
const ArtifactDeletedContext = createContext<Map<string, boolean> | null>(null)

export function ArtifactDeletedProvider({
  value,
  children
}: {
  value: Map<string, boolean> | null
  children: React.ReactNode
}) {
  return (
    <ArtifactDeletedContext.Provider value={value}>
      {children}
    </ArtifactDeletedContext.Provider>
  )
}

/** The authoritative artifact-ledger deleted map (path → deleted), or null
 * when no ledger is in scope. */
export function useArtifactDeletedMap(): Map<string, boolean> | null {
  return useContext(ArtifactDeletedContext)
}

/** Whether `path` currently exists in the workspace. Falls back to
 * `serverBaked` (the history-replay flag) while the live set is unknown. */
export function useFileExists(path: string, serverBaked: boolean): boolean {
  const fileSet = useWorkspaceFileSet()
  if (!path || fileSet === null) return serverBaked
  if (fileSet.has(path)) return true
  // Absence is NOT proof of deletion: the listing is a curated view, not a
  // full inventory — the backend deliberately hides framework internals
  // (`sessions/`, `.ms_agent/snapshots`, machine-format memory dumps). Every
  // such file the agent legitimately reads would otherwise render as
  // "deleted".
  //
  // Rather than mirror the backend's hide rules here (they would drift), only
  // let the set contradict the server for a directory it demonstrably
  // enumerated: if some sibling shares this path's parent, the directory is
  // covered and a missing entry really means gone.
  const slash = path.lastIndexOf('/')
  const parent = slash === -1 ? '' : path.slice(0, slash + 1)
  for (const known of fileSet) {
    if (known === path) continue
    const knownSlash = known.lastIndexOf('/')
    const knownParent = knownSlash === -1 ? '' : known.slice(0, knownSlash + 1)
    if (knownParent === parent) return false // directory covered → truly gone
  }
  return serverBaked
}
