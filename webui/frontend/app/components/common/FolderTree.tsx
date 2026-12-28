import { Dropdown, Tree } from 'antd'
import type { MenuProps, TreeDataNode, TreeProps } from 'antd'
import { type ReactNode, useEffect, useMemo, useRef, useState } from 'react'
import { collectDroppedFiles } from '~/lib/dropFiles'
import { dispatchWorkspaceReferenceDrag } from '~/lib/events'
import type { WorkspaceFile } from '~/lib/types'
import type { DroppedFile } from '~/lib/dropFiles'
import { useT } from '~/lib/i18n'
import { InlineNameInput } from './InlineNameInput'
import './FolderTree.css'

import iconFolder from '~/assets/icons/folder.svg?react'
import { getFileIcon } from './FileCard'

function iconFor(title: string, isDir: boolean): ReactNode {
  const Icon = isDir ? iconFolder : getFileIcon(title)
  return <Icon aria-hidden className="h-5 w-5 text-msa-icon-neutral" />
}

// Key of the inline "new entry" row. Not a path, so it can never collide with a
// real node's `file:`/`dir:` key.
const DRAFT_KEY = 'draft:new'

// Node keys are `file:<path>` / `dir:<path>` (built by the caller).
function parseKey(key: string): { isDir: boolean; path: string } {
  const isDir = key.startsWith('dir:')
  return { isDir, path: key.slice(key.indexOf(':') + 1) }
}
export function treeEntries(keys: string[]) {
  const entries = [...new Set(keys)].filter((key) => key !== DRAFT_KEY).map(parseKey)
  return entries.filter((entry) => !entries.some((parent) =>
    parent.isDir && entry.path.startsWith(`${parent.path}/`)
  ))
}

export function treeDestination(key: string) {
  const { path, isDir } = parseKey(key)
  return isDir ? path : parentDir(path)
}

export function treeTransfers(keys: string[], dir: string, cut = true) {
  return treeEntries(keys).flatMap(({ path: src, isDir }) => {
    if (isDir && (dir === src || dir.startsWith(`${src}/`))) return []
    const dest = dir ? `${dir}/${baseName(src)}` : baseName(src)
    return cut && dest === src ? [] : [{ src, dest }]
  })
}

const baseName = (p: string) => p.split('/').pop() ?? p
const parentDir = (p: string) => {
  const i = p.lastIndexOf('/')
  return i === -1 ? '' : p.slice(0, i)
}

function ancestorKeys(keys: string[]) {
  return keys.flatMap((key) => {
    const parts = parseKey(key).path.split('/').slice(0, -1)
    return parts.map((_, i) => `dir:${parts.slice(0, i + 1).join('/')}`)
  })
}

/** File-management actions surfaced by the right-click menu and drag & drop.
 * The tree only reports intent (paths); the host performs the API calls, name
 * prompts and confirmations. */
export interface FolderTreeActions {
  onNewFile: (dir: string) => void
  onNewFolder: (dir: string) => void
  /** Pick files from the OS and upload them into `dir` ('' = workspace root). */
  onUploadFiles: (dir: string) => void
  /** Same, for a whole folder picked from the OS. */
  onUploadFolder: (dir: string) => void
  /** Commit an inline rename: give `path` the new base name `newName`. */
  onRename: (path: string, newName: string) => void
  onDelete: (path: string, isDir: boolean) => void
  onCopyPath: (path: string) => void
  onDownload: (path: string) => void
  /** Move/rename `src` to `dest` (both workspace-relative). */
  onMove: (src: string, dest: string) => Promise<{ src: string; dest: string }[]>
  /** Native OS files dropped onto a folder node (`dir` '' = workspace root). */
  onUploadTo: (dir: string, files: DroppedFile[]) => void
  /** Batch delete a multi-selection. */
  onDeleteMany: (items: { path: string; isDir: boolean }[]) => void
  /** Batch download (files only; folders are filtered out by the caller). */
  onDownloadMany: (paths: string[]) => void
  /** Copy several workspace paths (newline-joined) to the clipboard. */
  onCopyPaths: (paths: string[]) => void
  /** Batch move a multi-selection into a folder. */
  onMoveMany: (moves: { src: string; dest: string }[]) => Promise<{ src: string; dest: string }[]>
  onPaste: (transfers: { src: string; dest: string }[], cut: boolean) => Promise<{ src: string; dest: string }[]>
}

interface FolderTreeProps {
  /** Tree structure data (string titles, `file:`/`dir:` keys). */
  treeData: TreeDataNode[]
  /** Currently selected file key */
  selectedKey: string
  /**
   * File keys (`file:<path>`) holding unsaved edits, marked with a dot before the
   * name. An editor that keeps a buffer the user has not written yet has to say
   * which rows those are — otherwise the only hint is whichever file happens to
   * be open.
   */
  dirtyKeys?: string[]
  /** Callback when a leaf node is selected */
  onSelect: (key: string) => void
  /** Case-insensitive filter: non-matching files are hidden, matches highlighted. */
  filter?: string
  /** File-management callbacks; when omitted the tree is read-only. */
  actions?: FolderTreeActions
  workspace?: { projectId: string; files: WorkspaceFile[] }
  /** An entry being created: an empty name input shown as the last row of `dir`
   *  ('' = workspace root), editor-style. null = nothing being created. */
  draft?: { dir: string; kind: 'file' | 'folder' } | null
  /** The name typed into the draft row (trimmed, never empty — an empty commit
   *  cancels instead). */
  onDraftCommit?: (name: string) => void
  onDraftCancel?: () => void
  /** Container className */
  className?: string
  /** Expand every folder when the tree (re)loads. Default FALSE (repo-wide
   * convention): the tree starts collapsed and only the ancestors of
   * `selectedKey` auto-expand — deep-link style, revealing exactly the path
   * being opened. Pass true to restore expand-all-on-load. */
  defaultExpandAll?: boolean
}

// Collect keys of directory nodes (those with children), for expand-all.
function dirKeys(nodes: TreeDataNode[], acc: string[] = []): string[] {
  for (const n of nodes) {
    if (n.children) {
      acc.push(String(n.key))
      dirKeys(n.children, acc)
    }
  }
  return acc
}

// A pruned copy of the tree keeping only files whose name matches `filter`
// (case-insensitive) and the directories on the way to them. Returns the kept
// nodes plus the dir keys that must be expanded to reveal the matches.
function filterTree(
  nodes: TreeDataNode[],
  q: string,
  expand: string[]
): TreeDataNode[] {
  const out: TreeDataNode[] = []
  for (const n of nodes) {
    const title = String(n.title ?? '')
    if (n.children) {
      const kids = filterTree(n.children, q, expand)
      const selfMatch = title.toLowerCase().includes(q)
      if (kids.length > 0 || selfMatch) {
        expand.push(String(n.key))
        out.push({ ...n, children: kids })
      }
    } else if (title.toLowerCase().includes(q)) {
      out.push(n)
    }
  }
  return out
}

function Highlight({ text, q }: { text: string; q: string }) {
  if (!q) return <>{text}</>
  const idx = text.toLowerCase().indexOf(q.toLowerCase())
  if (idx === -1) return <>{text}</>
  return (
    <>
      {text.slice(0, idx)}
      <span className="font-semibold text-msa-text-brand1">
        {text.slice(idx, idx + q.length)}
      </span>
      {text.slice(idx + q.length)}
    </>
  )
}

// Add the draft row as the last child of the folder `segments` spells out (an
// empty list = the root level). Only the ancestor chain is copied, so untouched
// subtrees keep their identity and antd doesn't re-render every row.
function insertDraft(
  nodes: TreeDataNode[],
  segments: string[],
  prefix: string,
  draft: TreeDataNode
): TreeDataNode[] {
  if (segments.length === 0) return [...nodes, draft]
  const path = prefix ? `${prefix}/${segments[0]}` : segments[0]
  const key = `dir:${path}`
  let found = false
  const out = nodes.map((n) => {
    if (String(n.key) !== key) return n
    found = true
    return {
      ...n,
      children: insertDraft(n.children ?? [], segments.slice(1), path, draft)
    }
  })
  // The folder isn't in the tree we're showing (a filter pruned it, say): put
  // the row at the level we reached rather than dropping it silently, which
  // would look like the New-file click did nothing.
  return found ? out : [...nodes, draft]
}

/**
 * A file-tree browser: full-row select/hover, a right-click context menu
 * (new file/folder, rename, delete, copy path, download), drag-to-move between
 * folders, native OS drag-and-drop upload onto folders, and a live name filter.
 */
export function FolderTree({
  treeData,
  selectedKey,
  dirtyKeys,
  onSelect,
  filter = '',
  actions,
  workspace,
  draft = null,
  onDraftCommit,
  onDraftCancel,
  className,
  defaultExpandAll = false
}: FolderTreeProps) {
  const { t } = useT()
  const [expandedKeys, setExpandedKeys] = useState<string[]>([])
  const [autoExpandParent, setAutoExpandParent] = useState(true)
  const [dropDir, setDropDir] = useState<string | null>(null)
  const dragKeys = useRef<string[]>([])
  const pointerDrag = useRef<{
    id: number; startX: number; startY: number; x: number; y: number
    keys: string[]; row: HTMLElement; scroll: HTMLElement | null
    ghost: HTMLElement | null; frame: number | null; time: number
    hoverDir: string | null; hoverTimer: ReturnType<typeof setTimeout> | null
    workspace: FolderTreeProps['workspace']; referenceTarget: HTMLElement | null
  } | null>(null)
  const suppressDragClick = useRef(false)
  const [clipboard, setClipboard] = useState<{ keys: string[]; cut: boolean } | null>(null)
  const [pasting, setPasting] = useState(false)
  const pastePending = useRef(false)
  const containerRef = useRef<HTMLDivElement>(null)
  const transferredKeys = useRef<string[]>([])
  const scrollKey = useRef<string | null>(null)

  const selectTransferred = (completed: { src: string; dest: string }[], sources: string[]) => {
    if (!completed.length) return
    const directories = new Set(treeEntries(sources).filter((entry) => entry.isDir).map((entry) => entry.path))
    const keys = completed.map(({ src, dest }) => `${directories.has(src) ? 'dir' : 'file'}:${dest}`)
    transferredKeys.current = keys
    scrollKey.current = keys[0]
    setSelectedKeys(keys)
    anchorKey.current = keys[0]
    setExpandedKeys((prev) => [...new Set([...prev, ...ancestorKeys(keys)])])
    setAutoExpandParent(true)
  }

  const pasteInto = async (dir: string) => {
    if (!actions || !clipboard || pastePending.current) return
    const transfers = treeTransfers(clipboard.keys, dir, clipboard.cut)
    if (!transfers.length) return
    pastePending.current = true
    setPasting(true)
    try {
      const completed = await actions.onPaste(transfers, clipboard.cut)
      selectTransferred(completed, clipboard.keys)
      if (clipboard.cut) setClipboard((current) => {
        if (current !== clipboard) return current
        const keys = current.keys.filter((key) => !completed.some(({ src }) => src === parseKey(key).path))
        return keys.length ? { ...current, keys } : null
      })
    } finally {
      pastePending.current = false
      setPasting(false)
    }
  }

  const copyEntries = (keys: string[], cut: boolean) => setClipboard({
    keys: treeEntries(keys).map(({ path, isDir }) => `${isDir ? 'dir' : 'file'}:${path}`), cut
  })

  const pasteItem = (dir: string) => ({
    key: 'pasteFiles',
    label: t.workspace.paste,
    disabled: pasting || !clipboard || !treeTransfers(clipboard.keys, dir, clipboard.cut).length,
    onClick: () => { void pasteInto(dir) }
  })
  const clipboardItems = (keys: string[], dir: string): NonNullable<MenuProps['items']> => [
    { key: 'copyFiles', label: t.workspace.copy, onClick: () => copyEntries(keys, false) },
    { key: 'cutFiles', label: t.workspace.cut, onClick: () => copyEntries(keys, true) },
    pasteItem(dir)
  ]
  // Multi-selection (Ctrl/Cmd/Shift-click). The externally opened file
  // (`selectedKey`) seeds it; plain single clicks open a file, modified clicks
  // just grow the selection for batch operations.
  const [selectedKeys, setSelectedKeys] = useState<string[]>([])
  // After a context-menu item is clicked, antd closes the overlay and the
  // click can “fall through” to the tree row underneath and select it. Ignore
  // any select fired within a short window after a menu interaction.
  const suppressSelectUntil = useRef(0)
  // Anchor for Shift range selection (the last plain/toggle-clicked node).
  const anchorKey = useRef<string | null>(null)
  // Key of the node being renamed inline (its name shows an <input>).
  const [renamingKey, setRenamingKey] = useState<string | null>(null)

  // Seed / reset the selection from the externally opened file. A plain click
  // opens a file (updating `selectedKey`) and collapses the selection to it;
  // modified clicks don't change `selectedKey`, so the multi-selection sticks.
  useEffect(() => {
    // Moving an open file must not replace the completed batch selection.
    if (transferredKeys.current.some((key) => key === selectedKey ||
      key.startsWith('dir:') && selectedKey.startsWith(`file:${parseKey(key).path}/`))) return
    transferredKeys.current = []
    scrollKey.current = null
    setSelectedKeys(selectedKey ? [selectedKey] : [])
    anchorKey.current = selectedKey || null
  }, [selectedKey])

  const q = filter.trim().toLowerCase()
  const allDirKeys = useMemo(() => dirKeys(treeData), [treeData])
  const dirSig = allDirKeys.join('|')

  const { data, matchExpand } = useMemo(() => {
    if (!q) return { data: treeData, matchExpand: null as string[] | null }
    const expand: string[] = []
    return { data: filterTree(treeData, q, expand), matchExpand: expand }
  }, [treeData, q])

  // Expand policy on (re)load: everything (default), or — when
  // `defaultExpandAll` is off — only the ancestors of the selected file, so a
  // deep link reveals exactly its own path. While filtering, expand only the
  // ancestors of the matches so results are revealed.
  useEffect(() => {
    if (q && matchExpand) {
      setExpandedKeys(matchExpand)
      setAutoExpandParent(true)
    } else if (defaultExpandAll) {
      setExpandedKeys(allDirKeys)
      setAutoExpandParent(false)
    } else {
      setExpandedKeys([])
      setAutoExpandParent(true)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [q, dirSig, defaultExpandAll])

  useEffect(() => {
    if (defaultExpandAll || q) return
    const keys = transferredKeys.current.length ? transferredKeys.current : selectedKey ? [selectedKey] : []
    const ancestors = ancestorKeys(keys)
    if (!ancestors.length) return
    setExpandedKeys((prev) => [...new Set([...prev, ...ancestors])])
    setAutoExpandParent(true)
  }, [selectedKey, q, defaultExpandAll, dirSig])

  useEffect(() => {
    if (!scrollKey.current) return
    const title = Array.from(containerRef.current?.querySelectorAll<HTMLElement>('[data-ft-key]') ?? [])
      .find((element) => element.dataset.ftKey === scrollKey.current)
    if (!title) return
    title.closest('.ant-tree-treenode')?.scrollIntoView({ block: 'nearest' })
    scrollKey.current = null
  }, [treeData, expandedKeys, selectedKeys])

  const menuItems = (
    isDir: boolean,
    path: string,
    key: string
  ): MenuProps['items'] => {
    if (!actions) return []
    // When right-clicking a node that's part of a multi-selection, offer batch
    // operations over the whole selection instead of single-node actions.
    if (selectedKeys.length > 1 && selectedKeys.includes(key)) {
      const picked = selectedKeys.map(parseKey)
      const files = picked.filter((p) => !p.isDir).map((p) => p.path)
      const n = picked.length
      const items: MenuProps['items'] = []
      if (files.length > 0) {
        items.push({
          key: 'downloadMany',
          label: `${t.workspace.download} (${files.length})`,
          onClick: () => actions.onDownloadMany(files)
        })
      }
      items.push({
        key: 'copyMany',
        label: `${t.workspace.copyPath} (${n})`,
        onClick: () => actions.onCopyPaths(picked.map((p) => p.path))
      })
      items.push(...clipboardItems(selectedKeys, treeDestination(key)))
      items.push({ type: 'divider' })
      items.push({
        key: 'deleteMany',
        label: `${t.workspace.delete} (${n})`,
        danger: true,
        onClick: () => actions.onDeleteMany(picked)
      })
      return items
    }
    const items: MenuProps['items'] = []
    if (isDir) {
      items.push({
        key: 'newFile',
        label: t.workspace.newFile,
        onClick: () => actions.onNewFile(path)
      })
      items.push({
        key: 'newFolder',
        label: t.workspace.newFolder,
        onClick: () => actions.onNewFolder(path)
      })
      // The uploads target THIS folder, which is the only way to aim them at one
      // — the Add-file menu at the bottom of the rail always lands at the root.
      // Divided off because they are a different errand: made here vs. taken
      // from the user's disk.
      items.push({ type: 'divider' })
      items.push({
        key: 'uploadFile',
        label: t.workspace.uploadFile,
        onClick: () => actions.onUploadFiles(path)
      })
      items.push({
        key: 'uploadFolder',
        label: t.workspace.uploadFolder,
        onClick: () => actions.onUploadFolder(path)
      })
      items.push({ type: 'divider' })
    } else {
      items.push({
        key: 'download',
        label: t.workspace.download,
        onClick: () => actions.onDownload(path)
      })
    }
    items.push(...clipboardItems([key], treeDestination(key)))
    items.push({
      key: 'rename',
      label: t.workspace.rename,
      onClick: () => setRenamingKey(key)
    })
    items.push({
      key: 'copy',
      label: t.workspace.copyPath,
      onClick: () => actions.onCopyPath(path)
    })
    items.push({ type: 'divider' })
    items.push({
      key: 'delete',
      label: t.workspace.delete,
      danger: true,
      onClick: () => actions.onDelete(path, isDir)
    })
    return items
  }

  // Native OS file drag handlers, attached per title. Gated on `types` carrying
  // 'Files' so they never interfere with antd's internal node dragging.
  const fileDragProps = (dir: string) =>
    actions
      ? {
          onDragOver: (e: React.DragEvent) => {
            if (!e.dataTransfer.types.includes('Files')) return
            e.preventDefault()
            e.stopPropagation()
            e.dataTransfer.dropEffect = 'copy'
            if (dropDir !== dir) setDropDir(dir)
          },
          onDragLeave: (e: React.DragEvent) => {
            if (!e.dataTransfer.types.includes('Files')) return
            if (!e.currentTarget.contains(e.relatedTarget as Node | null))
              setDropDir((current) => current === dir ? null : current)
          },
          onDrop: async (e: React.DragEvent) => {
            if (!e.dataTransfer.types.includes('Files')) return
            e.preventDefault()
            e.stopPropagation()
            setDropDir(null)
            // Entry-tree walk, not `dataTransfer.files`: a dropped FOLDER is not a
            // file there (it surfaces as an unreadable directory entry), so
            // dropping one used to upload a single junk file named after it.
            const entries = await collectDroppedFiles(e.dataTransfer)
            if (entries.length > 0) actions.onUploadTo(dir, entries)
          }
        }
      : {}

  const styledData = useMemo(() => {
    const decorate = (nodes: TreeDataNode[]): TreeDataNode[] =>
      nodes.map((node) => {
        const key = String(node.key)
        const { isDir, path } = parseKey(key)
        const title = String(node.title ?? '')
        const uploadDir = isDir ? path : parentDir(path)
        const renaming = renamingKey === key
        // The icon lives INSIDE the title (not antd's `showIcon` slot) and the
        // title fills the row, so the context-menu trigger and native file-drop
        // target cover the whole row — not just the file name text.
        const titleEl = renaming ? (
          <span className="flex w-full items-center gap-2">
            {iconFor(title, isDir)}
            <InlineNameInput
              initial={title}
              onCommit={(v) => {
                setRenamingKey(null)
                const next = v.trim()
                if (next && next !== title) actions?.onRename(path, next)
              }}
              onCancel={() => setRenamingKey(null)}
            />
          </span>
        ) : (
          <span
            title={path}
            data-ft-key={key}
            className="flex w-full items-center gap-2"
            // Right-clicking a node that isn't part of the current selection
            // collapses the selection onto it, so the menu acts on that node.
            onContextMenu={(e) => {
              e.stopPropagation()
              if (!selectedKeys.includes(key)) {
                transferredKeys.current = []
                scrollKey.current = null
                setSelectedKeys([key])
              }
            }}
            {...fileDragProps(uploadDir)}
          >
            {iconFor(title, isDir)}
            {/* Before the name, not after it: pinned to the right edge the dot sits
                on the row's border and reads as row furniture rather than as
                something about this file. */}
            {dirtyKeys?.includes(key) && (
              <span className="-mr-1 shrink-0 text-msa-text-3">•</span>
            )}
            <span className="min-w-0 flex-1 truncate">
              <Highlight text={title} q={q} />
            </span>
          </span>
        )
        const dropTarget = dropDir !== null && (dropDir === '' || path === dropDir || path.startsWith(`${dropDir}/`))
        const cut = clipboard?.cut && clipboard.keys.some((source) => {
          const entry = parseKey(source)
          return path === entry.path || entry.isDir && path.startsWith(`${entry.path}/`)
        })
        const highlighted = renaming ? '' : dropTarget
          ? 'ft-drop-target'
          : selectedKeys.includes(key) ? 'bg-msa-fill-4' : 'hover:bg-msa-fill-4'
        return {
          ...node,
          // While renaming, drop the context-menu wrapper so right-click and
          // drag don't interfere with the input.
          title:
            actions && !renaming ? (
              <Dropdown
                menu={{
                  items: menuItems(isDir, path, key),
                  onClick: ({ domEvent }) => {
                    domEvent?.stopPropagation?.()
                    suppressSelectUntil.current = Date.now() + 400
                  }
                }}
                trigger={['contextMenu']}
              >
                {titleEl}
              </Dropdown>
            ) : (
              titleEl
            ),
          className: `rounded-lg ${highlighted} ${cut ? 'ft-cut' : ''}`,
          children: node.children ? decorate(node.children) : undefined
        }
      })
    return decorate(data)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, selectedKeys, dropDir, q, actions, renamingKey, dirtyKeys, clipboard, pasting, t])

  // The row being named. Built outside `decorate` because it is not an entry
  // yet: it takes no context menu, no drag handlers and no selection highlight,
  // and it must not be selectable — a click in it belongs to the input.
  const dataWithDraft = useMemo(() => {
    if (!draft) return styledData
    const node: TreeDataNode = {
      key: DRAFT_KEY,
      isLeaf: true,
      selectable: false,
      className: 'rounded-lg',
      title: (
        <span className="flex w-full items-center gap-2">
          {iconFor('', draft.kind === 'folder')}
          <InlineNameInput
            initial=""
            onCommit={(v) => {
              const name = v.trim()
              // Committing nothing isn't an error to report, it's a change of
              // mind — same outcome as Escape.
              if (name) onDraftCommit?.(name)
              else onDraftCancel?.()
            }}
            onCancel={() => onDraftCancel?.()}
          />
        </span>
      )
    }
    return insertDraft(
      styledData,
      draft.dir ? draft.dir.split('/') : [],
      '',
      node
    )
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [styledData, draft?.dir, draft?.kind, onDraftCommit, onDraftCancel])

  // Reveal the folder the draft row sits in, which is typically collapsed (the
  // usual case: New file on a folder that has never been opened).
  useEffect(() => {
    if (!draft?.dir) return
    const parts = draft.dir.split('/')
    const ancestors = parts.map(
      (_, i) => `dir:${parts.slice(0, i + 1).join('/')}`
    )
    setExpandedKeys((prev) => [...new Set([...prev, ...ancestors])])
  }, [draft?.dir])

  // Flat list of currently visible node keys in display order (a folder's
  // children only count when it's expanded), so Shift-range selection matches
  // exactly the rows the user sees.
  const visibleKeys = useMemo(() => {
    const expanded = new Set(expandedKeys)
    const out: string[] = []
    const walk = (nodes: TreeDataNode[]) => {
      for (const n of nodes) {
        const k = String(n.key)
        out.push(k)
        if (n.children && expanded.has(k)) walk(n.children)
      }
    }
    walk(data)
    return out
  }, [data, expandedKeys])

  const rangeBetween = (a: string, b: string): string[] => {
    const ai = visibleKeys.indexOf(a)
    const bi = visibleKeys.indexOf(b)
    if (ai === -1 || bi === -1) return [b]
    const [lo, hi] = ai <= bi ? [ai, bi] : [bi, ai]
    return visibleKeys.slice(lo, hi + 1)
  }

  // Editor-style selection: plain click selects one (and opens a file);
  // Ctrl/Cmd/Alt toggles a single row; Shift selects the contiguous range from
  // the anchor (the last plain/toggle click) to the clicked row.
  const handleTreeSelect: TreeProps['onSelect'] = (_keys, info) => {
    if (Date.now() < suppressSelectUntil.current) {
      suppressSelectUntil.current = 0
      return
    }
    transferredKeys.current = []
    scrollKey.current = null
    const ne = info.nativeEvent as MouseEvent | undefined
    const clicked = String(info.node.key)
    const shift = !!ne && ne.shiftKey
    const toggle = !!ne && (ne.ctrlKey || ne.metaKey || ne.altKey)
    if (shift && anchorKey.current) {
      // Range from anchor to clicked; anchor stays put for further shift-clicks.
      setSelectedKeys(rangeBetween(anchorKey.current, clicked))
      return
    }
    if (toggle) {
      setSelectedKeys((prev) =>
        prev.includes(clicked)
          ? prev.filter((k) => k !== clicked)
          : [...prev, clicked]
      )
      anchorKey.current = clicked
      return
    }
    // Plain click: collapse to just this node; a file opens, a FOLDER toggles
    // its expansion (the whole row acts as the caret — no need to hit the tiny
    // arrow).
    setSelectedKeys([clicked])
    anchorKey.current = clicked
    if (info.node.isLeaf) {
      onSelect(clicked)
      return
    }
    setExpandedKeys((prev) =>
      prev.includes(clicked)
        ? prev.filter((k) => k !== clicked)
        : [...prev, clicked]
    )
    // Manual toggling must not be undone by antd's ancestor auto-expansion.
    setAutoExpandParent(false)
  }

  const stopPointerDrag = () => {
    const drag = pointerDrag.current
    pointerDrag.current = null
    if (drag && drag.frame !== null) cancelAnimationFrame(drag.frame)
    if (drag && drag.hoverTimer !== null) clearTimeout(drag.hoverTimer)
    drag?.ghost?.remove()
    if (drag?.referenceTarget && drag.workspace)
      dispatchWorkspaceReferenceDrag({ projectId: drag.workspace.projectId, target: null })
    if (drag && containerRef.current?.hasPointerCapture(drag.id)) containerRef.current.releasePointerCapture(drag.id)
    dragKeys.current = []
    setDropDir(null)
  }

  useEffect(() => () => {
    const drag = pointerDrag.current
    pointerDrag.current = null
    dragKeys.current = []
    if (drag && drag.frame !== null) cancelAnimationFrame(drag.frame)
    if (drag && drag.hoverTimer !== null) clearTimeout(drag.hoverTimer)
    drag?.ghost?.remove()
    if (drag?.referenceTarget && drag.workspace)
      dispatchWorkspaceReferenceDrag({ projectId: drag.workspace.projectId, target: null })
  }, [])

  const pointerDestination = (x: number, y: number) => {
    const element = document.elementFromPoint(x, y)
    if (!element || !containerRef.current?.contains(element)) return null
    const key = element.closest('.ant-tree-treenode')?.querySelector<HTMLElement>('[data-ft-key]')?.dataset.ftKey
    return key ? treeDestination(key) : ''
  }

  const referenceDestination = (drag: NonNullable<typeof pointerDrag.current>, x = drag.x, y = drag.y) => {
    if (!drag.workspace) return null
    const target = document.elementFromPoint(x, y)?.closest<HTMLElement>('[data-workspace-drop-project]')
    return target?.dataset.workspaceDropProject === drag.workspace.projectId ? target : null
  }

  const updatePointerDrag = () => {
    const drag = pointerDrag.current
    if (!drag?.ghost) return
    drag.ghost.style.transform = `translate(${drag.x + 12}px, ${drag.y + 16}px)`
    const referenceTarget = referenceDestination(drag)
    if (referenceTarget !== drag.referenceTarget) {
      drag.referenceTarget = referenceTarget
      dispatchWorkspaceReferenceDrag({ projectId: drag.workspace!.projectId, target: referenceTarget })
    }
    const dir = pointerDestination(drag.x, drag.y)
    const target = dir !== null && treeTransfers(dragKeys.current, dir).length ? dir : null
    setDropDir(target)
    if (target !== drag.hoverDir) {
      drag.hoverDir = target
      if (drag.hoverTimer !== null) clearTimeout(drag.hoverTimer)
      drag.hoverTimer = null
      if (target && !expandedKeys.includes(`dir:${target}`)) {
        drag.hoverTimer = setTimeout(() => {
          drag.hoverTimer = null
          setExpandedKeys((prev) => prev.includes(`dir:${target}`) ? prev : [...prev, `dir:${target}`])
        }, 800)
      }
    }
  }

  const scrollPointerDrag = (time: number) => {
    const drag = pointerDrag.current
    if (!drag?.ghost) return
    const rect = drag.scroll?.getBoundingClientRect()
    if (rect && drag.x >= rect.left && drag.x <= rect.right && drag.y >= rect.top && drag.y <= rect.bottom) {
      const edge = Math.min(40, rect.height / 3)
      const speed = drag.y < rect.top + edge ? -(rect.top + edge - drag.y) / edge
        : drag.y > rect.bottom - edge ? (drag.y - rect.bottom + edge) / edge : 0
      const elapsed = drag.time ? Math.min(32, time - drag.time) : 16
      if (speed) drag.scroll!.scrollTop += speed * elapsed * 0.75
    }
    drag.time = time
    updatePointerDrag()
    drag.frame = requestAnimationFrame(scrollPointerDrag)
  }

  const startPointerDrag = (e: React.PointerEvent<HTMLDivElement>) => {
    const element = e.target as HTMLElement
    if (!e.currentTarget.contains(element)) return
    suppressDragClick.current = false
    if (!actions || renamingKey || e.button !== 0 || e.pointerType === 'touch') return
    if (element.closest('input, textarea, [contenteditable], .ant-tree-switcher')) return
    const row = element.closest<HTMLElement>('.ant-tree-treenode')
    const key = row?.querySelector<HTMLElement>('[data-ft-key]')?.dataset.ftKey
    if (!row || !key) return
    let scroll = containerRef.current?.parentElement ?? null
    while (scroll && !/(auto|scroll)/.test(getComputedStyle(scroll).overflowY)) scroll = scroll.parentElement
    pointerDrag.current = {
      id: e.pointerId, startX: e.clientX, startY: e.clientY, x: e.clientX, y: e.clientY,
      keys: selectedKeys.includes(key) ? selectedKeys : [key], row, scroll,
      ghost: null, frame: null, time: 0, hoverDir: null, hoverTimer: null,
      workspace, referenceTarget: null
    }
  }

  const movePointerDrag = (e: React.PointerEvent<HTMLDivElement>) => {
    const drag = pointerDrag.current
    if (!drag || drag.id !== e.pointerId) return
    drag.x = e.clientX
    drag.y = e.clientY
    if (!drag.ghost) {
      if (Math.hypot(drag.x - drag.startX, drag.y - drag.startY) < 6) return
      // Native HTML drag suppresses wheel input; pointer capture keeps scrolling available.
      e.currentTarget.setPointerCapture(e.pointerId)
      dragKeys.current = drag.keys
      setSelectedKeys(drag.keys)
      const ghost = document.createElement('div')
      ghost.className = 'ft-drag-ghost'
      const icon = drag.row.querySelector('.ant-tree-title svg')
      if (drag.keys.length === 1 && icon) ghost.appendChild(icon.cloneNode(true))
      const label = document.createElement('span')
      label.textContent = drag.keys.length > 1 ? `${drag.keys.length} ${t.workspace.selectedItems}`
        : drag.row.querySelector('.ant-tree-title')?.textContent ?? ''
      ghost.appendChild(label)
      document.body.appendChild(ghost)
      drag.ghost = ghost
      drag.frame = requestAnimationFrame(scrollPointerDrag)
    }
    e.preventDefault()
    updatePointerDrag()
  }

  // Internal drag-to-move: drop onto a folder moves into it; drop onto/next to
  // a file targets that file's parent dir. Dragging a node of a multi-selection
  // moves the whole set. Guards against no-ops and moving a folder into its own
  // subtree.
  const dropInto = async (dir: string) => {
    setDropDir(null)
    const keys = dragKeys.current
    dragKeys.current = []
    if (!actions) return
    const moves = treeTransfers(keys, dir)
    if (moves.length === 0) return
    const completed = moves.length === 1
      ? await actions.onMove(moves[0].src, moves[0].dest)
      : await actions.onMoveMany(moves)
    selectTransferred(completed, keys)
  }

  return (
    <div
      ref={containerRef}
      tabIndex={actions ? 0 : undefined}
      className={`ft-container min-h-full outline-none ${dropDir === '' ? 'ft-drop-root' : ''}`}
      onMouseDown={(e) => {
        const el = e.target as HTMLElement
        // Portal menu events bubble through React, but do not belong to the tree.
        if (!e.currentTarget.contains(el)) return
        if (el.closest('input, textarea, [contenteditable]:not([contenteditable="false"])')) return
        if (el.closest('.ant-tree-treenode')) {
          e.currentTarget.querySelector<HTMLElement>('[role="tree"]')?.focus()
        } else {
          e.currentTarget.focus()
          transferredKeys.current = []
          scrollKey.current = null
          setSelectedKeys([])
        }
      }}
      onDragLeaveCapture={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDropDir(null)
      }}
      onPointerDownCapture={startPointerDrag}
      onPointerMoveCapture={movePointerDrag}
      onPointerUpCapture={(e) => {
        const drag = pointerDrag.current
        if (!drag || drag.id !== e.pointerId) return
        if (drag.ghost) {
          e.preventDefault()
          e.stopPropagation()
          suppressDragClick.current = true
          const target = referenceDestination(drag, e.clientX, e.clientY)
          if (target && drag.workspace) {
            const { projectId, files } = drag.workspace
            const references = treeEntries(drag.keys).flatMap(entry => {
              const file = files.find(file => file.path === entry.path)
              return file ? [file] : entry.isDir
                ? [{ project_id: projectId, path: entry.path, kind: 'folder', size: 0, updated_at: '' }] : []
            })
            dispatchWorkspaceReferenceDrag({ projectId, target, files: references })
          } else {
            const dir = pointerDestination(e.clientX, e.clientY)
            if (dir !== null) void dropInto(dir)
          }
        }
        stopPointerDrag()
      }}
      onPointerCancel={() => { suppressDragClick.current = !!pointerDrag.current?.ghost; stopPointerDrag() }}
      onLostPointerCapture={() => { if (pointerDrag.current) { suppressDragClick.current = true; stopPointerDrag() } }}
      onPointerLeave={() => { if (!pointerDrag.current?.ghost) stopPointerDrag() }}
      onClickCapture={(e) => {
        if (!suppressDragClick.current) return
        suppressDragClick.current = false
        e.preventDefault()
        e.stopPropagation()
      }}
      onDragStartCapture={(e) => e.preventDefault()}
      onKeyDownCapture={(e) => {
        if (!e.currentTarget.contains(e.target as Node)) return
        if (!actions || renamingKey || (e.target as HTMLElement).closest('input, textarea, [contenteditable]:not([contenteditable="false"])')) return
        const key = e.key.toLowerCase()
        const deleteShortcut = !e.altKey && !e.shiftKey && (
          (key === 'delete' && !e.ctrlKey && !e.metaKey) ||
          (key === 'backspace' && (e.ctrlKey || e.metaKey))
        )
        if (pointerDrag.current?.ghost) {
          if (key === 'escape') {
            e.preventDefault()
            e.stopPropagation()
            suppressDragClick.current = true
            stopPointerDrag()
          }
          return
        }
        if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && ['c', 'x', 'v'].includes(key)) {
          if (key !== 'v' && !selectedKeys.length) return
          e.preventDefault()
          e.stopPropagation()
          if (key === 'v') void pasteInto(selectedKeys.length ? treeDestination(selectedKeys[selectedKeys.length - 1]) : '')
          else copyEntries(selectedKeys, key === 'x')
        } else if (key === 'escape' && clipboard?.cut) {
          e.preventDefault()
          e.stopPropagation()
          setClipboard(null)
        } else if (selectedKeys.length && deleteShortcut) {
          e.preventDefault()
          e.stopPropagation()
          if (e.repeat) return
          const picked = treeEntries(selectedKeys)
          if (picked.length === 1) actions.onDelete(picked[0].path, picked[0].isDir)
          else if (picked.length > 1) actions.onDeleteMany(picked)
        } else if (selectedKeys.length === 1 && (e.key === 'F2' || e.key === 'Enter') && !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey) {
          e.preventDefault()
          e.stopPropagation()
          setRenamingKey(selectedKeys[0])
        }
      }}
    >
      {q && styledData.length === 0 && !draft ? <div className="px-3 py-6 text-center text-xs text-msa-text-3">{t.workspace.noSearchResults}</div> : <Tree
        multiple
        blockNode
        draggable={false}
        selectedKeys={selectedKeys}
        treeData={dataWithDraft}
        expandedKeys={expandedKeys}
        autoExpandParent={autoExpandParent}
        onExpand={(keys) => {
          setExpandedKeys(keys.map(String))
          setAutoExpandParent(false)
        }}
        className={className}
        rootClassName="folder-tree"
        classNames={{
          itemSwitcher: 'before:hidden'
        }}
        onSelect={handleTreeSelect}
      />}
    </div>
  )
}
