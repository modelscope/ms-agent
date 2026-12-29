import {
  App,
  Button,
  Dropdown,
  Input,
  Modal,
  Segmented,
  Splitter,
  Tooltip
} from 'antd'
import type { MenuProps, TreeDataNode } from 'antd'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { RefObject, SetStateAction } from 'react'
import { useWorkspaceNavigationGuard } from '~/lib/workspaceNavigation'
import { CodeEditor } from '~/components/common/CodeEditor'
import { EmptyState } from '~/components/common/EmptyState'
import { FolderTree } from '~/components/common/FolderTree'
import { HtmlPreview } from '~/components/common/HtmlPreview'
import { Markdown } from '~/components/common/Markdown'
import { docKindFor, languageFor } from '~/lib/editorLanguage'
import { extensionOf, mediaKindFor } from '~/lib/mediaKind'
import { ScrollArea } from '~/components/common/ScrollArea'
import { DeferredSkeleton } from '~/components/common/DeferredSkeleton'
import type { FolderTreeActions } from '~/components/common/FolderTree'
import { IconButton } from '~/components/common/IconButton'
import { api } from '~/lib/api'
import { dispatchWorkspaceChanged, useOnWorkspaceChanged } from '~/lib/events'
import { useWorkspaceFiles } from '~/lib/resources'
import { useSpin } from '~/lib/useSpin'
import { collectDroppedFiles } from '~/lib/dropFiles'
import { createWorkspaceEntry } from '~/lib/workspaceCreate'
import {
  downloadErrorText,
  downloadWorkspaceAll,
  downloadWorkspaceFile,
  hasDownloadableFiles
} from '~/lib/download'
import { useT } from '~/lib/i18n'
import type { Project, WorkspaceFile } from '~/lib/types'
import { MsaButton } from '../common/MsaButton'
import AddIcon from '~/assets/icons/add.svg?react'
import CloseIcon from '~/assets/icons/close.svg?react'
import RefreshIcon from '~/assets/icons/refresh.svg?react'
import SearchIcon from '~/assets/icons/search.svg?react'
import DownloadIcon from '~/assets/icons/download.svg?react'
import ViewIcon from '~/assets/icons/view.svg?react'
import TerminalIcon from '~/assets/icons/terminal.svg?react'
import DefaultFileIcon from '~/assets/files/default.svg?react'

interface Props {
  project: Project
  /** Unused: the workspace is project-scoped. Kept optional for callers. */
  sessionId?: string
  /**
   * Whether the workspace rail is currently open. The rail component stays
   * mounted (width-animated) while closed and keeps subscribing to the shared
   * project listing. Opening refreshes that listing without hiding its cache;
   * this also gates focus checks and open-file polling.
   */
  active?: boolean
  /**
   * External "open this file" request (e.g. a click on a file card in a chat
   * bubble). The rail selects `path` and previews it; `nonce` changes on every
   * request so re-clicking the same file re-triggers the selection.
   */
  openFile?: { path: string; nonce: number }
  /**
   * External "create an entry here" request (e.g. the project page's file
   * table, which opens this rail instead of asking for the name itself). Opens
   * the inline naming row inside `dir` ('' = workspace root); `nonce` changes
   * on every request so asking twice re-opens the row.
   */
  createEntry?: { dir: string; kind: 'file' | 'folder'; nonce: number }
  /**
   * Asked before a container closes this rail. The rail sets it to a function
   * that answers "I am holding this close back" — unsaved buffers get a prompt
   * instead of being thrown away. Only containers that DESTROY the rail on close
   * need to pass it; where it stays mounted, closing loses nothing.
   *
   * A ref rather than a callback prop, because the answer has to arrive
   * synchronously, inside the container's own close handler.
   */
  closeGuard?: RefObject<(() => boolean) | null>
  onClose?: () => void
}

interface DirNode {
  name: string
  full: string
  children: Map<string, DirNode>
  files: WorkspaceFile[]
}

function buildTree(files: WorkspaceFile[]): DirNode {
  const root: DirNode = {
    name: '',
    full: '',
    children: new Map(),
    files: []
  }
  for (const f of files) {
    const parts = f.path.split('/')
    const name = parts.pop()!
    let cur = root
    let acc = ''
    for (const p of parts) {
      acc = acc ? `${acc}/${p}` : p
      let child = cur.children.get(p)
      if (!child) {
        child = { name: p, full: acc, children: new Map(), files: [] }
        cur.children.set(p, child)
      }
      cur = child
    }
    // A folder entry becomes a DIRECTORY node — never a file leaf. Nested
    // paths already create their parents above, so this matters for folders
    // the listing reports explicitly (e.g. EMPTY ones like `.locks`): treating
    // them as files would render a file icon and let a click try to preview a
    // directory (which the backend rightly refuses to read/write).
    if (f.kind === 'folder') {
      const full = acc ? `${acc}/${name}` : name
      if (!cur.children.has(name)) {
        cur.children.set(name, {
          name,
          full,
          children: new Map(),
          files: []
        })
      }
      continue
    }
    cur.files.push({ ...f, path: name })
  }
  return root
}

function toTreeData(node: DirNode): TreeDataNode[] {
  const dirs = Array.from(node.children.values()).map((child) => ({
    key: `dir:${child.full}`,
    title: child.name,
    children: toTreeData(child)
  }))
  const files = node.files.map((f) => ({
    key: `file:${node.full ? node.full + '/' : ''}${f.path}`,
    title: f.path,
    isLeaf: true
  }))
  return [...dirs, ...files]
}

type PreviewKind = 'text' | 'image' | 'video' | 'audio' | 'unsupported'

const TEXT_EXTS = new Set([
  'txt',
  'md',
  'markdown',
  'json',
  'jsonl',
  'js',
  'mjs',
  'cjs',
  'ts',
  'mts',
  'tsx',
  'jsx',
  'py',
  'pyi',
  'html',
  'htm',
  'css',
  'scss',
  'less',
  'yml',
  'yaml',
  'xml',
  'sh',
  'bash',
  'zsh',
  'fish',
  'toml',
  'ini',
  'cfg',
  'conf',
  'env',
  'rs',
  'go',
  'java',
  'kt',
  'c',
  'cpp',
  'cc',
  'h',
  'hpp',
  'cs',
  'rb',
  'php',
  'sql',
  'vue',
  'svelte',
  'astro',
  'swift',
  'r',
  'lua',
  'dockerfile',
  'makefile',
  'cmake',
  'gradle',
  'tf',
  'hcl',
  'graphql',
  'proto',
  'csv',
  'tsv',
  'log',
  'diff',
  'patch',
  'ipynb'
])

// Decide how a file should be previewed based solely on its extension. This
// ensures that renaming a file (changing its extension) immediately changes
// the preview behavior without waiting for the server to re-classify.
function previewKindOf(file: WorkspaceFile): PreviewKind {
  // Directories are never previewable (the backend returns metadata only, and
  // writing one is rejected) — guard before any extension guessing.
  if (file.kind === 'folder') return 'unsupported'
  const media = mediaKindFor(file.path)
  if (media) return media
  const ext = extensionOf(file.path)
  if (TEXT_EXTS.has(ext)) return 'text'
  // Extensionless files (Dockerfile, Makefile, logging, dotfiles…) default
  // to plain-text preview.
  if (!ext) return 'text'
  // Fallback: if the backend managed to decode the file as UTF-8 text, show it.
  if (file.content != null) return 'text'
  return 'unsupported'
}

const baseName = (p: string) => p.split('/').pop() ?? p
const parentDir = (p: string) => {
  const i = p.lastIndexOf('/')
  return i === -1 ? '' : p.slice(0, i)
}
const joinPath = (dir: string, name: string) => (dir ? `${dir}/${name}` : name)

// How often the open file is re-read to notice a write nothing announced. Long
// enough that an open editor is not a source of traffic, short enough that the
// user is warned before they have typed a paragraph over someone else's work.
const OPEN_FILE_POLL_MS = 15_000

// Unsaved text for a file that is not the open one. `disk` and `version` are
// the saved baseline the draft was based on. `changed` carries the external
// change warning across navigation without authorizing a stale overwrite.
interface ParkedBuffer {
  draft: string
  disk: string
  version: string | null
  changed: boolean
}

type BufferWrite =
  | { status: 'saved'; file: WorkspaceFile }
  | { status: 'conflict' }
  | { status: 'failed' }

export function SessionRightRail({
  project,
  sessionId: _sessionId,
  active,
  openFile,
  createEntry,
  closeGuard,
  onClose
}: Props) {
  const { t } = useT()
  const { message, modal } = App.useApp()
  // A narrow drawer cannot fit both the file tree and a readable editor.
  const rail = useRef<HTMLDivElement>(null)
  const [orientation, setOrientation] = useState<'vertical' | 'horizontal'>('horizontal')
  useEffect(() => {
    if (!rail.current) return
    const observer = new ResizeObserver(([entry]) => {
      if (entry.contentRect.width) setOrientation(entry.contentRect.width < 440 ? 'vertical' : 'horizontal')
    })
    observer.observe(rail.current)
    return () => observer.disconnect()
  }, [])
  const scopeRef = useRef({ projectId: project.id })
  if (scopeRef.current.projectId !== project.id)
    scopeRef.current = { projectId: project.id }
  const { items, failed, refresh } = useWorkspaceFiles(project.id)
  const files = items ?? (failed ? [] : null)
  const [refreshing, spin] = useSpin()
  const [filter, setFilter] = useState('')
  // The entry being created: an inline row in the tree, named in place the way
  // an editor does it. null = nothing being created; '' is the workspace root,
  // so null and '' cannot be collapsed into one falsy check.
  const [newEntry, setNewEntry] = useState<{
    dir: string
    kind: 'file' | 'folder'
  } | null>(null)
  const [selectedFile, setSelectedFile] = useState<string | null>(null)
  // Mirrored into a ref for the same reason `diskContent` below is one: every
  // mutation here broadcasts synchronously (dispatchWorkspaceChanged), and the
  // listener that re-reads the open file runs BEFORE React has re-rendered. Read
  // as state there, the path is still the one the file had before the rename, so
  // the re-read asks for a path that no longer exists and 404s. Always go through
  // `putSelectedFile` so the two cannot drift.
  const selectedFileRef = useRef<string | null>(null)
  const selectionRevision = useRef(0)
  const selectionScope = useRef({})
  const mounted = useRef(false)
  const lifetime = useRef({})
  const reloadDialog = useRef<{ destroy: () => void } | null>(null)
  const dismissFileDialogs = () => {
    reloadRequest.current++
    overwritePrompt.current = null
    reloadDialog.current?.destroy()
    reloadDialog.current = null
  }
  const putSelectedFile = (path: string | null) => {
    dismissFileDialogs()
    selectionScope.current = {}
    if (path === null) selectionRevision.current += 1
    selectedFileRef.current = path
    setSelectedFile(path)
  }
  const [fileContent, setFileContent] = useState<string | null>(null)
  // Live editor buffer; diverges from `fileContent` while the user edits.
  const [draft, setDraft] = useState('')
  const draftRevision = useRef(0)
  const reloadRequest = useRef(0)
  const [fileLoading, setFileLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const overwritePrompt = useRef<symbol | null>(null)
  useLayoutEffect(() => {
    mounted.current = true
    lifetime.current = {}
    setSaving(false)
    return () => {
      mounted.current = false
      lifetime.current = {}
      dismissFileDialogs()
      closeRequest.current++
    }
  }, [project.id])
  const [previewKind, setPreviewKind] = useState<PreviewKind>('text')
  // Markdown/HTML files open rendered; 'code' is the editor behind that.
  const [viewMode, setViewMode] = useState<'preview' | 'code'>('preview')
  // The open file was written by someone else (the agent, another view) while
  // the buffer had unsaved edits, so neither version can be dropped silently.
  const [externalChanged, setExternalChanged] = useState(false)
  // Content the open file is known to hold ON DISK. A ref, not state: our own
  // save broadcasts synchronously, before React has re-rendered with the new
  // content, so a state read inside that listener would still see the old text
  // and mistake our own write for someone else's.
  const diskContent = useRef<string | null>(null)
  // CAS always uses the version of the saved buffer, not a later external read.
  const bufferVersion = useRef<string | null>(null)
  const pendingWrites = useRef(new Map<string, { target: { projectId: string; path: string }; request: Promise<BufferWrite> }>())
  const isBufferDirty = (projectId: string, path: string, text: string, disk: string | null, changed: boolean) =>
    disk !== null && (changed || text !== disk || pendingWrites.current.has(JSON.stringify([projectId, path])))
  // Unsaved buffers of files the user navigated AWAY from. Clicking another file
  // parks the current one here instead of dropping it — an editor that loses what
  // you typed because you looked at a second file is an editor you cannot use.
  const [stash, setStashState] = useState<Record<string, ParkedBuffer>>({})
  const editorRef = useRef({ draft, fileContent, externalChanged, stash })
  editorRef.current = { draft, fileContent, externalChanged, stash }
  const setStash = (value: SetStateAction<Record<string, ParkedBuffer>>) => {
    const next = typeof value === 'function' ? value(editorRef.current.stash) : value
    editorRef.current.stash = next
    setStashState(next)
  }
  const putDraft = (text: string) => {
    editorRef.current.draft = text
    setDraft(text)
  }
  const putFileContent = (text: string | null) => {
    editorRef.current.fileContent = text
    setFileContent(text)
  }
  const putExternalChanged = (changed: boolean) => {
    editorRef.current.externalChanged = changed
    setExternalChanged(changed)
  }
  const projectBuffers = useRef(new Map<string, Record<string, ParkedBuffer>>())
  const prevProjectRef = useRef(project.id)
  const collectUnsaved = () => {
    const buffers = new Map(projectBuffers.current)
    const current = { ...editorRef.current.stash }
    const path = selectedFileRef.current
    const { draft, fileContent, externalChanged } = editorRef.current
    if (path && fileContent !== null && isBufferDirty(prevProjectRef.current, path, draft, fileContent, externalChanged))
      current[path] = { draft, disk: fileContent, version: bufferVersion.current, changed: externalChanged }
    buffers.set(prevProjectRef.current, current)
    return [...buffers].flatMap(([projectId, entries]) =>
      Object.entries(entries)
        .filter(([path, buffer]) => isBufferDirty(projectId, path, buffer.draft, buffer.disk, buffer.changed))
        .map(([path, buffer]) => ({ projectId, path, buffer })))
  }
  // The close the guard is holding back, shown as a list of what would be lost.
  const [unsavedPrompt, setUnsavedPromptState] = useState(false)
  const closeRequest = useRef(0)
  const setUnsavedPrompt = (open: boolean) => {
    closeRequest.current++
    setUnsavedPromptState(open)
  }
  const [savingAll, setSavingAll] = useState(false)
  const savingAllRef = useRef(false)
  // Set for the one close that follows the user's answer to that prompt, so the
  // guard doesn't ask again about a stash React has not re-rendered without yet.
  const skipGuard = useRef(false)
  const [downloadingAll, setDownloadingAll] = useState(false)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const folderInputRef = useRef<HTMLInputElement>(null)

  const dirty = selectedFile !== null && isBufferDirty(prevProjectRef.current, selectedFile, draft, fileContent, externalChanged)

  // What the open file can be shown as, beyond its source.
  const docKind = selectedFile ? docKindFor(selectedFile) : null
  // An HTML preview is an iframe on the file's raw URL, so it shows what is ON
  // DISK — it has to reload whenever that changes, ours or anyone else's write.
  const [diskRevision, setDiskRevision] = useState(0)
  useEffect(() => setDiskRevision((n) => n + 1), [fileContent])

  // Everything holding text that is not on disk: the parked buffers plus the open
  // one, if it has been edited.
  const unsavedEntries = collectUnsaved()
  const unsavedPaths = unsavedEntries
    .filter((entry) => entry.projectId === prevProjectRef.current)
    .map((entry) => entry.path)
    .sort()
  const dirtyKeys = unsavedPaths.map((p) => `file:${p}`)

  // Set webkitdirectory attribute via DOM (React doesn't support it natively)
  useEffect(() => {
    if (folderInputRef.current) {
      folderInputRef.current.setAttribute('webkitdirectory', '')
      folderInputRef.current.setAttribute('directory', '')
    }
  }, [])

  // The shared hook switches listing scopes immediately. Editor state still
  // belongs to the previous workspace and must be reset on a project switch.
  useEffect(() => {
    if (prevProjectRef.current === project.id) return
    const { draft, fileContent, externalChanged, stash } = editorRef.current
    const parked = { ...stash }
    const path = selectedFileRef.current
    if (path && fileContent !== null && isBufferDirty(prevProjectRef.current, path, draft, fileContent, externalChanged))
      parked[path] = {
        draft,
        disk: fileContent,
        version: bufferVersion.current,
        changed: externalChanged
      }
    projectBuffers.current.set(prevProjectRef.current, parked)
    prevProjectRef.current = project.id
    putSelectedFile(null)
    putFileContent(null)
    putDraft('')
    diskContent.current = null
    bufferVersion.current = null
    setFileLoading(false)
    putExternalChanged(false)
    setNewEntry(null)
    setUnsavedPrompt(false)
    setStash(projectBuffers.current.get(project.id) ?? {})
    projectBuffers.current.delete(project.id)
  }, [project.id])

  // Re-read the OPEN file after someone else touched the workspace — on the
  // in-tab event below, on regaining focus, and on a poll while it stays open.
  // Defined before the listener, which lists it as a dependency. Saves use CAS
  // rather than a non-atomic preflight read.
  //
  // Three outcomes: unchanged on disk (the common one — the event was about
  // other files, or it was our own save), changed while the buffer is clean
  // (adopt it, no one loses anything), changed while the buffer is dirty (say so
  // and let the user pick — overwriting their edits, or dropping them, are both
  // decisions that aren't ours to make).
  const syncOpenFile = useCallback(async () => {
    // Non-text previews (image, video, …) hold no buffer to conflict with, and
    // their <img>/<video> src re-reads on its own.
    const path = selectedFileRef.current
    if (!path || previewKind !== 'text') return
    if (diskContent.current === null) return
    const revision = selectionRevision.current
    const scope = scopeRef.current
    let latest: string
    let version: string | null
    try {
      const f = await api.getWorkspaceFile(project.id, path)
      if (previewKindOf(f) !== 'text') return
      latest = f.content ?? f.preview ?? ''
      version = f.version ?? null
    } catch {
      // Gone or unreadable now — the list refresh is the honest signal for that;
      // don't blame the editor for it.
      return
    }
    // A different selection or project may now own this same relative path.
    if (
      scopeRef.current !== scope ||
      selectionRevision.current !== revision ||
      selectedFileRef.current !== path
    )
      return
    if (latest === diskContent.current) return
    diskContent.current = latest
    const { draft, fileContent, externalChanged } = editorRef.current
    if (isBufferDirty(project.id, path, draft, fileContent, externalChanged)) {
      putExternalChanged(true)
      return
    }
    bufferVersion.current = version
    putFileContent(latest)
    putDraft(latest)
    // The path comes from the ref above, not from `selectedFile`, so this does
    // not need to be rebuilt when the selection changes.
  }, [project.id, previewKind])

  const onWorkspaceChanged = useCallback((_created?: string[], refresh = true) => {
    if (refresh) void syncOpenFile()
  }, [syncOpenFile])
  useOnWorkspaceChanged(onWorkspaceChanged, project.id)

  // Opening catches disk writes without SSE and joins any pending listing read.
  useEffect(() => {
    if (active === false) return
    void refresh().catch(() => {})
  }, [active, refresh])

  // Regaining focus also catches writes missed while hidden or made outside
  // the browser. Refresh the shared listing and check the open file.
  useEffect(() => {
    if (active === false) return
    const check = () => {
      if (document.visibilityState !== 'visible') return
      void refresh().catch(() => {})
      void syncOpenFile()
    }
    window.addEventListener('focus', check)
    document.addEventListener('visibilitychange', check)
    return () => {
      window.removeEventListener('focus', check)
      document.removeEventListener('visibilitychange', check)
    }
  }, [active, refresh, syncOpenFile])

  // Focus alone still leaves one case silent: the window never lost focus, and
  // the writer is outside this tab (a turn streaming into another tab, an editor
  // on the same machine). Only a poll can make the badge appear on its own.
  //
  // Deliberately narrow, so this is one small request per interval rather than
  // background traffic: only while a TEXT file is open in a visible tab, only
  // that one file (not the listing), and stopped the moment the file is closed.
  useEffect(() => {
    if (active === false || !selectedFile || previewKind !== 'text') return
    const id = window.setInterval(() => {
      if (document.visibilityState !== 'visible') return
      void syncOpenFile()
    }, OPEN_FILE_POLL_MS)
    return () => window.clearInterval(id)
  }, [active, selectedFile, previewKind, syncOpenFile])

  // Zip the whole workspace and download it as `<project>.zip`.
  const handleDownloadAll = async () => {
    if (!files || files.length === 0) return
    // A listing of only (empty) folders has no bytes to zip, and the button
    // stays enabled for it — say so instead of letting the click do nothing.
    if (!hasDownloadableFiles(files)) {
      message.warning(t.workspace.downloadEmpty)
      return
    }
    setDownloadingAll(true)
    try {
      await downloadWorkspaceAll(
        project.id,
        files,
        `${project.name || 'workspace'}.zip`
      )
    } catch (err) {
      message.error(downloadErrorText(t, err))
    } finally {
      setDownloadingAll(false)
    }
  }

  const handleUpload = async (fileList: FileList | null, dir = '') => {
    if (!fileList || fileList.length === 0) return
    // Multipart upload preserves raw bytes, so binary files (images, archives,
    // …) aren't corrupted by UTF-8 coercion the way `file.text()` would.
    const uploads = Array.from(fileList).map((file) =>
      api
        .uploadWorkspaceFile(
          project.id,
          file,
          joinPath(dir, file.webkitRelativePath || file.name),
          { silent: [409] }
        )
        .catch(() => {})
    )
    await Promise.all(uploads)
    dispatchWorkspaceChanged(undefined, project.id, false)
  }

  // Folder the next OS file picker should upload into. The two hidden inputs are
  // shared by the Add-file menu (root) and a folder's context menu, and a picker
  // reports back through its own onChange — so the target has to be parked
  // somewhere in between.
  const uploadDirRef = useRef('')
  const pickUpload = (dir: string, kind: 'file' | 'folder') => {
    uploadDirRef.current = dir
    const input = kind === 'file' ? fileInputRef : folderInputRef
    input.current?.click()
  }

  const addMenu: MenuProps = {
    items: [
      // First, before the uploads: creating an empty entry needs nothing from the
      // user's disk. Like the uploads below them, both land at the workspace
      // root — the tree's own context menu is what targets a specific folder.
      {
        key: 'new-file',
        label: t.workspace.newFile,
        onClick: () => startNewEntry('', 'file')
      },
      {
        key: 'new-folder',
        label: t.workspace.newFolder,
        onClick: () => startNewEntry('', 'folder')
      },
      // Made here vs. taken from the user's disk: two different errands.
      { type: 'divider' },
      {
        key: 'upload-file',
        label: t.workspace.uploadFile,
        onClick: () => pickUpload('', 'file')
      },
      {
        key: 'upload-folder',
        label: t.workspace.uploadFolder,
        onClick: () => pickUpload('', 'folder')
      }
    ]
  }

  const treeData = useMemo(
    () => (files ? toTreeData(buildTree(files)) : []),
    [files]
  )

  // Load `path` into the editor. `restore` is a buffer parked for it earlier,
  // which goes back on top of the file's content so the user's edits survive the
  // round trip through another file.
  const loadPath = (path: string, restore: ParkedBuffer | null) => {
    putSelectedFile(path)
    const revision = ++selectionRevision.current
    const scope = scopeRef.current
    putFileContent(null)
    putDraft('')
    setPreviewKind('text')
    setViewMode('preview')
    putExternalChanged(false)
    diskContent.current = null
    bufferVersion.current = null
    setFileLoading(true)
    api
      .getWorkspaceFile(project.id, path)
      .then((f) => {
        // A later selection owns the editor, even if it returned to this path.
        if (scopeRef.current !== scope || selectionRevision.current !== revision)
          return
        const kind = previewKindOf(f)
        setPreviewKind(kind)
        if (kind === 'text') {
          const content = f.content ?? f.preview ?? ''
          const parked = editorRef.current.stash[path] ?? restore
          const clean = !parked || !isBufferDirty(project.id, path, parked.draft, content, parked.changed)
          putFileContent(clean ? content : parked.disk)
          putDraft(parked ? parked.draft : content)
          bufferVersion.current = clean ? f.version ?? null : parked.version
          diskContent.current = content
          // A fresh read reports an external change, but cannot silently rebase
          // an older draft onto that version and authorize an overwrite.
          putExternalChanged(!clean && (parked.changed || parked.disk !== content))
          // Keep the parked buffer until the editor has successfully read its disk base.
          setStash((prev) => {
            if (!prev[path]) return prev
            const next = { ...prev }
            delete next[path]
            return next
          })
        }
      })
      .catch(() => {
        // An empty string would make a failed read look like an editable, savable file.
        if (scopeRef.current !== scope || selectionRevision.current !== revision)
          return
        setPreviewKind('text')
      })
      .finally(() => {
        if (scopeRef.current === scope && selectionRevision.current === revision)
          setFileLoading(false)
      })
  }

  const selectPath = (path: string) => {
    const selectedFile = selectedFileRef.current
    const { draft, fileContent, externalChanged, stash } = editorRef.current
    // Retry failed reads only; re-reading a loaded file would discard its live buffer.
    if (path === selectedFile) {
      if (fileContent === null && !fileLoading && previewKind === 'text')
        loadPath(path, stash[path] ?? null)
      return
    }
    const next = { ...stash }
    const parked = next[path] ?? null
    if (selectedFile && previewKind === 'text' && fileContent !== null) {
      if (isBufferDirty(project.id, selectedFile, draft, fileContent, externalChanged))
        next[selectedFile] = {
          draft,
          // Keep the original saved baseline and CAS token across navigation.
          disk: fileContent,
          version: bufferVersion.current,
          changed: externalChanged
        }
      else delete next[selectedFile]
    }
    setStash(next)
    loadPath(path, parked)
  }

  // Forget the buffers of a deleted path (a buffer keyed to a file that no longer
  // exists would be offered for saving and fail), or carry them to where the file
  // moved. `dest === null` = deleted. Folders take their children's buffers with
  // them either way.
  const remapStash = (src: string, dest: string | null) => {
    const current = prevProjectRef.current === project.id
    const buffers = current ? editorRef.current.stash : projectBuffers.current.get(project.id)
    if (!buffers) return
    const next: Record<string, ParkedBuffer> = {}
    for (const [p, buf] of Object.entries(buffers)) {
      if (p !== src && !p.startsWith(`${src}/`)) next[p] = buf
      else if (dest !== null) next[dest + p.slice(src.length)] = buf
    }
    if (current) {
      editorRef.current.stash = next
      setStash(next)
    } else projectBuffers.current.set(project.id, next)
  }

  const handleSelect = (key: string) => {
    if (!key.startsWith('file:')) return
    selectPath(key.slice(5))
  }

  // ---- File-management actions (context menu + drag & drop) ----

  // Open the inline naming row. The filter is cleared first: the row lives
  // inside the tree, and a filter in force could have pruned away the very
  // folder it belongs to.
  const startNewEntry = (dir: string, kind: 'file' | 'folder') => {
    setFilter('')
    setNewEntry({ dir, kind })
  }

  const commitNewEntry = async (name: string) => {
    if (!newEntry) return
    const { dir, kind } = newEntry
    const scope = scopeRef.current
    const revision = selectionRevision.current
    const path = selectedFileRef.current
    // Close the row first: the creation is the user's answer to it, and leaving
    // it open would invite a second Enter on the same name.
    setNewEntry(null)
    const res = await createWorkspaceEntry({
      projectId: project.id,
      dir,
      name,
      kind,
      existingPaths: (files ?? []).map((f) => f.path)
    })
    if (
      scopeRef.current !== scope ||
      selectionRevision.current !== revision ||
      selectedFileRef.current !== path
    )
      return
    if (!res.ok) {
      message.error(
        res.reason === 'exists'
          ? t.workspace.nameExists
          : res.reason === 'invalid'
            ? t.workspace.nameInvalid
            : t.workspace.createFailed
      )
      return
    }
    // Open the new file in the editor, as creating one in an editor does.
    if (kind === 'file') selectPath(res.path)
  }

  // Rewrite the open file's path when it (or its parent folder) is moved/renamed
  // so the editor keeps pointing at the same file after the tree refreshes.
  const remapSelected = (src: string, dest: string) => {
    for (const [key, pending] of [...pendingWrites.current]) {
      if (pending.target.projectId !== project.id ||
        (pending.target.path !== src && !pending.target.path.startsWith(`${src}/`))) continue
      pendingWrites.current.delete(key)
      pending.target.path = dest + pending.target.path.slice(src.length)
      pendingWrites.current.set(JSON.stringify([project.id, pending.target.path]), pending)
    }
    if (prevProjectRef.current !== project.id) return
    // Read through the ref: `moveMany` calls this once per move, and each call
    // has to see the previous one's result rather than the same pre-batch state.
    const cur = selectedFileRef.current
    if (cur === src) putSelectedFile(dest)
    else if (cur?.startsWith(`${src}/`))
      putSelectedFile(dest + cur.slice(src.length))
  }

  const moveEntry = async (src: string, dest: string) => {
    const scope = scopeRef.current
    try {
      const result = await api.moveWorkspaceFile(project.id, src, dest)
      remapSelected(src, result.path)
      remapStash(src, result.path)
      dispatchWorkspaceChanged(undefined, project.id, false)
      if (scopeRef.current !== scope) return []
      setFilter('')
      return [{ src, dest: result.path }]
    } catch {
      message.error(t.workspace.moveFailed)
      return []
    }
  }

  // Inline rename commit: `newName` is the new base name typed in the tree.
  const renameTo = async (path: string, newName: string) => {
    const dest = joinPath(parentDir(path), newName)
    if (dest === path) return
    try {
      await api.moveWorkspaceFile(project.id, path, dest)
      remapSelected(path, dest)
      remapStash(path, dest)
      dispatchWorkspaceChanged(undefined, project.id, false)
    } catch {
      message.error(t.workspace.renameFailed)
    }
  }

  const deleteEntry = (path: string, isDir: boolean) =>
    modal.confirm({
      focusable: { autoFocusButton: 'cancel' },
      title: t.workspace.deleteConfirm
        .replace('{type}', isDir ? t.workspace.folderLabel : t.workspace.fileLabel)
        .replace('{name}', () => baseName(path)),
      okText: t.workspace.delete,
      okButtonProps: { danger: true },
      cancelText: t.workspace.cancel,
      onOk: async () => {
        try {
          await api.deleteWorkspaceFile(project.id, path)
          remapStash(path, null)
          clearSelectedIfUnder([path])
          dispatchWorkspaceChanged(undefined, project.id, false)
        } catch {
          message.error(t.workspace.saveFailed)
        }
      }
    })

  const copyPath = async (path: string) => {
    try {
      await navigator.clipboard.writeText(path)
      message.success(t.workspace.pathCopied)
    } catch {
      /* clipboard blocked (insecure context) — ignore */
    }
  }

  const uploadTo = async (dir: string, fileList: FileList) => {
    await uploadEntries(
      dir,
      Array.from(fileList).map((file) => ({
        file,
        path: file.webkitRelativePath || file.name
      }))
    )
  }

  /** Upload files that already know their relative path — what a folder pick
   * (webkitRelativePath) or a folder DROP (walked entry tree) both produce, so a
   * dropped directory lands as its real contents instead of one unreadable
   * directory "file". */
  const uploadEntries = async (
    dir: string,
    entries: { file: File; path: string }[]
  ) => {
    if (entries.length === 0) return
    const uploads = entries.map(({ file, path }) =>
      api
        .uploadWorkspaceFile(project.id, file, joinPath(dir, path), {
          silent: [409]
        })
        .catch(() => {})
    )
    await Promise.all(uploads)
    dispatchWorkspaceChanged(undefined, project.id, false)
  }

  // ---- Batch actions (multi-selection) ----

  const clearSelectedIfUnder = (paths: string[]) => {
    if (prevProjectRef.current !== project.id) return
    const cur = selectedFileRef.current
    if (cur && paths.some((p) => cur === p || cur.startsWith(`${p}/`))) {
      putSelectedFile(null)
      putFileContent(null)
      putDraft('')
    }
  }

  const deleteMany = (items: { path: string; isDir: boolean }[]) => {
    return modal.confirm({
      focusable: { autoFocusButton: 'cancel' },
      title: t.workspace.deleteManyConfirm.replace('{count}', String(items.length)),
      okText: t.workspace.delete,
      okButtonProps: { danger: true },
      cancelText: t.workspace.cancel,
      onOk: async () => {
        const results = await Promise.allSettled(
          items.map((it) => api.deleteWorkspaceFile(project.id, it.path))
        )
        const deleted = items.filter((_, i) => results[i].status === 'fulfilled')
        clearSelectedIfUnder(deleted.map((it) => it.path))
        for (const it of deleted) remapStash(it.path, null)
        if (deleted.length > 0)
          dispatchWorkspaceChanged(undefined, project.id, false)
        if (deleted.length !== items.length) message.error(t.workspace.saveFailed)
      }
    })
  }

  // Every download fetches its bytes, so failures are ours to report (see
  // lib/download.ts) — an unhandled rejection would otherwise leave the click
  // looking like it did nothing.
  const downloadOne = async (path: string) => {
    try {
      await downloadWorkspaceFile(project.id, path)
    } catch (err) {
      message.error(downloadErrorText(t, err))
    }
  }

  const downloadMany = async (paths: string[]) => {
    // Folders can't be streamed as a single file; caller passes files only.
    try {
      await Promise.all(paths.map((p) => downloadWorkspaceFile(project.id, p)))
    } catch (err) {
      message.error(downloadErrorText(t, err))
    }
  }

  const copyPaths = async (paths: string[]) => {
    try {
      await navigator.clipboard.writeText(paths.join('\n'))
      message.success(t.workspace.pathCopied)
    } catch {
      /* clipboard blocked (insecure context) — ignore */
    }
  }

  const moveMany = async (moves: { src: string; dest: string }[]) => {
    const scope = scopeRef.current
    const results = await Promise.allSettled(
      moves.map((m) => api.moveWorkspaceFile(project.id, m.src, m.dest))
    )
    const moved = results.flatMap((result, i) => result.status === 'fulfilled'
      ? [{ src: moves[i].src, dest: result.value.path }] : [])
    for (const m of moved) remapSelected(m.src, m.dest)
    for (const m of moved) remapStash(m.src, m.dest)
    if (moved.length > 0) dispatchWorkspaceChanged(undefined, project.id, false)
    if (moved.length !== moves.length) message.error(t.workspace.moveFailed)
    if (scopeRef.current !== scope) return []
    if (moved.length) setFilter('')
    return moved
  }

  const pasteEntries = async (transfers: { src: string; dest: string }[], cut: boolean) => {
    const scope = scopeRef.current
    const results = await Promise.allSettled(transfers.map(({ src, dest }) => cut
      ? api.moveWorkspaceFile(project.id, src, dest, { silent: true })
      : api.copyWorkspaceFile(project.id, src, dest, { silent: true })
    ))
    const completed: { src: string; dest: string }[] = []
    const created: string[] = []
    results.forEach((result, i) => {
      if (result.status !== 'fulfilled') return
      const { src } = transfers[i]
      const dest = result.value.path
      completed.push({ src, dest })
      created.push(dest)
      if (cut) {
        remapSelected(src, dest)
        remapStash(src, dest)
      }
    })
    if (created.length) dispatchWorkspaceChanged(created, project.id, false)
    if (completed.length !== transfers.length) message.error(t.workspace.pasteFailed)
    if (scopeRef.current !== scope) return []
    if (completed.length) setFilter('')
    return completed
  }

  const treeActions: FolderTreeActions = {
    onNewFile: (dir) => startNewEntry(dir, 'file'),
    onNewFolder: (dir) => startNewEntry(dir, 'folder'),
    onUploadFiles: (dir) => pickUpload(dir, 'file'),
    onUploadFolder: (dir) => pickUpload(dir, 'folder'),
    onRename: renameTo,
    onDelete: deleteEntry,
    onCopyPath: copyPath,
    onDownload: downloadOne,
    onMove: moveEntry,
    onUploadTo: uploadEntries,
    onDeleteMany: deleteMany,
    onDownloadMany: downloadMany,
    onCopyPaths: copyPaths,
    onMoveMany: moveMany,
    onPaste: pasteEntries
  }

  // An external request (e.g. clicking a file card in a chat bubble) opens the
  // rail and selects that path. Keyed by nonce so re-clicking the same file
  // after closing re-selects it. Workspace events update the shared tree;
  // opening a file does not need another listing request.
  useEffect(() => {
    if (!openFile) return
    selectPath(openFile.path)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openFile?.nonce])

  // Same, for a create request. The shared hook loads the list on mount; the
  // naming row is held in state and appears with the tree once that list is in.
  useEffect(() => {
    if (!createEntry) return
    startNewEntry(createEntry.dir, createEntry.kind)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [createEntry?.nonce])

  // A same-file return can still have an obsolete read in flight.
  const reconcileWrite = (projectId: string, path: string, text: string, res: BufferWrite) => {
    if (res.status === 'failed') return
    const current = prevProjectRef.current === projectId
    const selected = current && selectedFileRef.current === path
    const reconcile = (buffers: Record<string, ParkedBuffer>) => {
      const buffer = buffers[path]
      if (!buffer) return buffers
      const next = { ...buffers }
      if (res.status === 'saved' && (selected || buffer.draft === text)) delete next[path]
      else next[path] = res.status === 'saved'
        ? { ...buffer, disk: text, version: res.file.version ?? null, changed: false }
        : { ...buffer, changed: true }
      return next
    }
    if (selected) {
      if (res.status === 'saved') {
        const latestDraft = editorRef.current.fileContent === null
          ? editorRef.current.stash[path]?.draft ?? text : editorRef.current.draft
        // Invalidate reads only; write reconciliation does not use this revision.
        selectionRevision.current++
        setFileLoading(false)
        setPreviewKind('text')
        putFileContent(text)
        putDraft(latestDraft)
        diskContent.current = text
        bufferVersion.current = res.file.version ?? null
      }
      putExternalChanged(res.status === 'conflict')
    }
    if (current) setStash(reconcile)
    else {
      const buffers = projectBuffers.current.get(projectId)
      if (buffers) projectBuffers.current.set(projectId, reconcile(buffers))
    }
    if (res.status === 'saved') dispatchWorkspaceChanged(undefined, projectId, false)
  }

  const writeBuffer = (
    projectId: string, path: string, text: string,
    version: string | null | (() => Promise<string | null>)
  ): Promise<BufferWrite> => {
    const key = JSON.stringify([projectId, path])
    const pending = pendingWrites.current.get(key)
    if (pending) return pending.request
    const target = { projectId, path }
    // Register synchronously, before even pre-render callbacks can admit a second PUT.
    const request = Promise.resolve().then(async (): Promise<BufferWrite> => {
      let res: BufferWrite
      try {
        const expectedVersion = typeof version === 'function' ? await version() : version
        res = expectedVersion === null ? { status: 'failed' } : {
          status: 'saved', file: await api.putWorkspaceFile(projectId, path, text, expectedVersion)
        }
      } catch (error) {
        res = (error as { status?: number }).status === 409
          ? { status: 'conflict' } : { status: 'failed' }
      }
      reconcileWrite(target.projectId, target.path, text, res)
      return res
    }).finally(() => { pendingWrites.current.delete(JSON.stringify([target.projectId, target.path])) })
    pendingWrites.current.set(key, { target, request })
    return request
  }

  const awaitPendingWrites = async () => {
    while (pendingWrites.current.size > 0)
      await Promise.all([...pendingWrites.current.values()].map(pending => pending.request))
  }

  const saveSelected = async () => {
    if (!mounted.current) return
    const path = selectedFileRef.current
    const { draft: text, fileContent } = editorRef.current
    if (!path || fileContent === null) return
    const scope = scopeRef.current
    const selection = selectionScope.current
    const revision = selectionRevision.current
    const editorLifetime = lifetime.current
    const interactive = !savingAllRef.current
    const res = await writeBuffer(project.id, path, text, bufferVersion.current)
    if (interactive && lifetime.current === editorLifetime &&
      !savingAllRef.current && scopeRef.current === scope &&
      selectionScope.current === selection && selectionRevision.current === revision &&
      selectedFileRef.current === path) {
      if (res.status === 'failed') message.error(t.workspace.saveFailed)
      if (res.status === 'conflict') overwriteOpenFile()
    }
  }

  const saveFile = async () => {
    if (!selectedFile || !dirty || saving) return
    setSaving(true)
    try {
      await saveSelected()
    } finally {
      setSaving(false)
    }
  }

  const saveAllUnsaved = async (): Promise<string[]> => {
    const rejected: string[] = []
    for (const { projectId, path, buffer } of collectUnsaved()) {
      const res = await writeBuffer(projectId, path, buffer.draft, buffer.version)
      if (res.status !== 'saved') rejected.push(`${projectId}/${path}`)
    }
    return rejected
  }

  const selectedLanguage = selectedFile ? languageFor(selectedFile) : ''

  const overwriteOpenFile = () => {
    const path = selectedFileRef.current
    const scope = scopeRef.current
    const selection = selectionScope.current
    const revision = selectionRevision.current
    const editorLifetime = lifetime.current
    if (!mounted.current || !path || overwritePrompt.current ||
      pendingWrites.current.has(JSON.stringify([project.id, path]))) return
    let cancelled = false
    const isCurrent = () => !cancelled && lifetime.current === editorLifetime &&
      scopeRef.current === scope &&
      selectionScope.current === selection && selectionRevision.current === revision &&
      selectedFileRef.current === path && editorRef.current.fileContent !== null
    const prompt = Symbol()
    overwritePrompt.current = prompt
    const releasePrompt = () => {
      if (overwritePrompt.current === prompt) overwritePrompt.current = null
      dialog.destroy()
    }
    const dialog = modal.confirm({
      focusable: { autoFocusButton: 'cancel' },
      title: t.workspace.overwriteConfirm,
      content: <>{t.workspace.saveConflict}<br />{path}</>,
      okText: t.workspace.overwrite,
      okButtonProps: { danger: true },
      cancelText: t.workspace.cancel,
      footer: (_, { OkBtn, CancelBtn }) => (
        <>
          <CancelBtn />
          <Button onClick={() => {
            const current = isCurrent() && overwritePrompt.current === prompt
            cancelled = true
            releasePrompt()
            dialog.destroy()
            if (current) reloadOpenFile()
          }}>{t.workspace.reload}</Button>
          <OkBtn />
        </>
      ),
      onCancel: () => { cancelled = true; releasePrompt() },
      onOk: async () => {
        if (!isCurrent() || overwritePrompt.current !== prompt) { releasePrompt(); return }
        let res: BufferWrite | undefined
        try {
          setSaving(true)
          const text = editorRef.current.draft
          res = await writeBuffer(project.id, path, text, async () => {
            const file = await api.getWorkspaceFile(project.id, path, { silent: true, fresh: true })
            return file.version ?? null
          })
          if (res.status === 'failed' && isCurrent()) message.error(t.workspace.saveFailed)
        } finally {
          releasePrompt()
          if (lifetime.current === editorLifetime) setSaving(false)
        }
        if (res?.status === 'conflict' && isCurrent() && !savingAllRef.current) {
          dialog.destroy()
          overwriteOpenFile()
        }
      }
    })
  }

  const reloadOpenFile = () => {
    const path = selectedFileRef.current
    const scope = scopeRef.current
    const selection = selectionScope.current
    const editorLifetime = lifetime.current
    const isCurrent = () => lifetime.current === editorLifetime &&
      scopeRef.current === scope && selectedFileRef.current === path && selectionScope.current === selection
    if (!path) return
    reloadDialog.current?.destroy()
    const request = ++reloadRequest.current
    const release = () => {
      if (reloadRequest.current === request) reloadRequest.current++
      if (reloadDialog.current === dialog) reloadDialog.current = null
      dialog.destroy()
    }
    const dialog = modal.confirm({
      focusable: { autoFocusButton: 'cancel' },
      title: t.workspace.reloadConfirm,
      content: path,
      okText: t.workspace.reload,
      cancelText: t.workspace.cancel,
      onCancel: () => {
        if (reloadRequest.current === request) reloadRequest.current++
        release()
      },
      onOk: async () => {
        if (!isCurrent() || reloadRequest.current !== request) { release(); return }
        const editRevision = draftRevision.current
        const text = editorRef.current.draft
        await awaitPendingWrites()
        if (!isCurrent() || reloadRequest.current !== request || draftRevision.current !== editRevision) {
          release()
          return
        }
        const revision = selectionRevision.current
        try {
          const file = await api.getWorkspaceFile(project.id, path, { silent: true, fresh: true })
          if (!isCurrent() || reloadRequest.current !== request || draftRevision.current !== editRevision ||
            selectionRevision.current !== revision || editorRef.current.draft !== text) return
          if (previewKindOf(file) !== 'text') {
            message.error(t.workspace.reloadFailed)
            return
          }
          const content = file.content ?? file.preview ?? ''
          selectionRevision.current++
          setStash((buffers) => {
            const next = { ...buffers }
            delete next[path]
            return next
          })
          putFileContent(content)
          putDraft(content)
          diskContent.current = content
          bufferVersion.current = file.version ?? null
          putExternalChanged(false)
        } catch {
          if (!isCurrent() || reloadRequest.current !== request || draftRevision.current !== editRevision ||
            selectionRevision.current !== revision || editorRef.current.draft !== text) return
          message.error(t.workspace.reloadFailed)
        } finally {
          release()
        }
      }
    })
    reloadDialog.current = dialog
  }

  const [leaving, setLeaving] = useState(false)
  const leaveRequest = useRef<{ proceed: () => void; cancel: () => void } | null>(null)
  useWorkspaceNavigationGuard({
    dirty: () => collectUnsaved().length > 0 || pendingWrites.current.size > 0 || savingAllRef.current,
    confirm: (proceed, cancel) => {
      leaveRequest.current = { proceed, cancel }
      setLeaving(true)
      setUnsavedPrompt(true)
      return () => {
        leaveRequest.current = null
        setLeaving(false)
        setUnsavedPrompt(false)
      }
    }
  })

  const cancelClose = () => {
    leaveRequest.current?.cancel()
    setUnsavedPrompt(false)
  }

  // ---- Unsaved buffers vs. closing the rail ----

  // Answer the container's "may I close?". Registered only when one asks, which
  // is the same as saying: only where closing would destroy these buffers.
  useEffect(() => {
    if (!closeGuard) return
    closeGuard.current = () => {
      if (skipGuard.current) {
        skipGuard.current = false
        return false
      }
      if (collectUnsaved().length === 0 && pendingWrites.current.size === 0 && !savingAllRef.current)
        return false
      setUnsavedPrompt(true)
      return true
    }
    return () => {
      closeGuard.current = null
    }
  }, [closeGuard, unsavedPaths])

  // Close for real. The prompt below IS the answer the guard would ask for, and
  // the state that answers it (an emptied stash) has not re-rendered yet — so the
  // guard is told to stand down for this one close.
  const closeAnyway = () => {
    setUnsavedPrompt(false)
    if (leaveRequest.current) leaveRequest.current.proceed()
    else {
      skipGuard.current = true
      onClose?.()
    }
  }

  const discardAllAndClose = async () => {
    if (savingAllRef.current) return
    savingAllRef.current = true
    const request = closeRequest.current
    setSavingAll(true)
    try {
      await awaitPendingWrites()
      if (request !== closeRequest.current) return
      projectBuffers.current.clear()
      setStash({})
      putDraft(editorRef.current.fileContent ?? '')
      putExternalChanged(false)
      closeAnyway()
    } finally {
      savingAllRef.current = false
      setSavingAll(false)
    }
  }

  const saveAllAndClose = async () => {
    if (savingAllRef.current) return
    savingAllRef.current = true
    const request = closeRequest.current
    setSavingAll(true)
    try {
      // Settle in-flight writes before collecting buffers and CAS versions.
      await awaitPendingWrites()
      if (request !== closeRequest.current) return
      const rejected = await saveAllUnsaved()
      await awaitPendingWrites()
      if (request !== closeRequest.current) return
      if (rejected.length > 0) {
        message.warning(`${t.workspace.saveSomeFailed}${rejected.join(', ')}`)
        return
      }
      if (collectUnsaved().length > 0) return
      closeAnyway()
    } finally {
      savingAllRef.current = false
      setSavingAll(false)
    }
  }

  // Cmd/Ctrl+S saves the open file (falls through to the browser otherwise).
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && (e.key === 's' || e.key === 'S')) {
        if (!selectedFile) return
        e.preventDefault()
        void saveFile()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedFile, dirty, saving, draft])

  return (
    <div ref={rail} className="flex h-full min-h-0 flex-col">
      {/* Hidden file inputs (see `pickUpload` for how they learn their target
          folder) */}
      <input
        ref={fileInputRef}
        type="file"
        multiple
        className="hidden"
        onChange={(e) => {
          handleUpload(e.target.files, uploadDirRef.current)
          e.target.value = ''
        }}
      />
      <input
        ref={folderInputRef}
        type="file"
        className="hidden"
        onChange={(e) => {
          handleUpload(e.target.files, uploadDirRef.current)
          e.target.value = ''
        }}
      />

      {/* Header */}
      <div className="flex shrink-0 items-center justify-between border-b border-msa-line-1 px-[20px] py-[16px]">
        <div className="flex items-center gap-1.5">
          <h3 className="text-base font-semibold text-msa-text-1 m-0">
            {t.session.workspaceTitle}
          </h3>
          <Tooltip title={t.workspace.refresh}>
            <IconButton
              icon={
                <RefreshIcon
                  className={`h-4 w-4 ${refreshing ? 'animate-spin' : ''}`}
                />
              }
              variant="ghost"
              size="sm"
              disabled={refreshing}
              onClick={() => spin(() => refresh().catch(() => {}))}
            />
          </Tooltip>
        </div>
        {onClose && (
          <IconButton
            icon={<CloseIcon className="h-4 w-4" />}
            variant="tonal"
            size="sm"
            className="!h-7 !w-7 !rounded-[12px]"
            onClick={onClose}
          />
        )}
      </div>

      {/* Body */}
      {files !== null && files.length === 0 && !newEntry ? (
        /* Empty state: no split, full width. Once a name is being typed the tree
           takes over — that row has to be somewhere. */
        <div className="flex min-h-0 flex-1 items-center justify-center">
          <EmptyState
            description={t.workspace.empty}
            action={
              <Dropdown menu={addMenu} trigger={['hover']}>
                <MsaButton
                  variant="primary"
                  icon={<AddIcon className="h-5 w-5" />}
                >
                  {t.workspace.addFile}
                </MsaButton>
              </Dropdown>
            }
          />
        </div>
      ) : (
        /* Re-measure the splitter on axis changes. Editor drafts live in the rail. */
        <Splitter key={orientation} orientation={orientation} className="min-h-0 flex-1">
          {/* Left: file tree + footer */}
          <Splitter.Panel defaultSize={230} min={180} max="60%">
            <div className="flex h-full min-h-0 flex-col">
              <div className="shrink-0 px-2 pt-2 pb-1">
                <Input
                  allowClear
                  variant="borderless"
                  prefix={
                    <SearchIcon className="mr-1 h-5 w-5 text-msa-text-3" />
                  }
                  placeholder={t.workspace.searchPlaceholder}
                  value={filter}
                  onChange={(e) => setFilter(e.target.value)}
                  className="rounded-lg h-8 bg-msa-fill-2 px-1.5 py-1"
                />
              </div>
              <ScrollArea
                pad={12}
                className="min-h-0 flex-1 py-1"
                // pad: keeps the selected tree-row highlight's left/right insets
                // equal whether or not the scrollbar takes space.
                onDragOver={(e) => {
                  // Native OS file drag over empty tree area -> upload to root.
                  // Folder nodes handle (and stop) their own drops.
                  if (e.dataTransfer.types.includes('Files')) e.preventDefault()
                }}
                onDrop={async (e) => {
                  if (!e.dataTransfer.types.includes('Files')) return
                  e.preventDefault()
                  // Walk the entry tree: a dropped FOLDER is not in
                  // `dataTransfer.files` (it appears there as an unreadable
                  // directory entry), so it used to upload as a 96 B junk file.
                  uploadEntries('', await collectDroppedFiles(e.dataTransfer))
                }}
              >
                {files === null ? (
                  <DeferredSkeleton rows={6} />
                ) : (
                  <FolderTree
                    key={project.id}
                    workspace={{ projectId: project.id, files }}
                    treeData={treeData}
                    selectedKey={selectedFile ? `file:${selectedFile}` : ''}
                    dirtyKeys={dirtyKeys}
                    onSelect={handleSelect}
                    filter={filter}
                    actions={treeActions}
                    draft={newEntry}
                    onDraftCommit={commitNewEntry}
                    onDraftCancel={() => setNewEntry(null)}
                  />
                )}
              </ScrollArea>
              {/* Footer: download + add, inside left panel */}
              <div className="flex shrink-0 items-stretch border-t border-msa-line-1">
                <Button
                  type="text"
                  size="small"
                  icon={<DownloadIcon className="h-5 w-5" />}
                  loading={downloadingAll}
                  disabled={!files || files.length === 0}
                  onClick={handleDownloadAll}
                  className="h-10 flex-1 !rounded-none !text-msa-text-2"
                >
                  {t.workspace.downloadAll}
                </Button>
                <div className="w-px bg-msa-line-1" />
                <Dropdown menu={addMenu} trigger={['hover']}>
                  <Button
                    type="text"
                    size="small"
                    icon={<AddIcon className="h-5 w-5" />}
                    className="h-10 flex-1 !rounded-none !text-msa-text-2"
                  >
                    {t.workspace.addFile}
                  </Button>
                </Dropdown>
              </div>
            </div>
          </Splitter.Panel>

          {/* Right: file content */}
          <Splitter.Panel>
            <div className="flex h-full min-h-0 min-w-0 flex-col">
              {selectedFile ? (
                <>
                  {/* Editor toolbar: file path + download (all file types) */}
                  <div className="flex shrink-0 items-center justify-between gap-2 border-b border-msa-line-1 px-4 py-2">
                    <div className="flex min-w-0 items-center gap-2">
                      <span
                        className="truncate text-sm text-msa-text-2"
                        title={selectedFile}
                      >
                        {selectedFile}
                        {previewKind === 'text' && dirty && (
                          <span className="ml-1 text-msa-text-3">•</span>
                        )}
                      </span>
                      {previewKind === 'text' && externalChanged && (
                        <Tooltip title={t.workspace.externalChangedHint}>
                          <button
                            type="button"
                            onClick={reloadOpenFile}
                            className="shrink-0 cursor-pointer rounded-full border-none bg-msa-fill-warning px-2 py-0.5 text-xs text-msa-text-2"
                          >
                            {t.workspace.externalChanged}
                          </button>
                        </Tooltip>
                      )}
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      {previewKind === 'text' && docKind && (
                        <Segmented<'preview' | 'code'>
                          size="small"
                          value={viewMode}
                          onChange={setViewMode}
                          options={[
                            {
                              value: 'preview',
                              icon: (
                                <Tooltip title={t.common.viewPreview}>
                                  <ViewIcon className="h-5 w-5" />
                                </Tooltip>
                              )
                            },
                            {
                              value: 'code',
                              icon: (
                                <Tooltip title={t.common.viewCode}>
                                  <TerminalIcon className="h-5 w-5" />
                                </Tooltip>
                              )
                            }
                          ]}
                        />
                      )}
                      <Tooltip title={t.workspace.download}>
                        <Button
                          type="text"
                          size="small"
                          icon={<DownloadIcon className="h-5 w-5" />}
                          onClick={() => downloadOne(selectedFile)}
                          className="!text-msa-text-2"
                        />
                      </Tooltip>
                    </div>
                  </div>
                  {previewKind === 'text' && externalChanged && (
                    <div role="alert" className="flex shrink-0 flex-wrap items-center gap-2 border-b border-msa-line-1 bg-msa-fill-warning px-4 py-2">
                      <span className="flex-1 text-xs text-msa-text-2">{t.workspace.saveConflict}</span>
                      <Button size="small" disabled={saving} onClick={reloadOpenFile}>
                        {t.workspace.reload}
                      </Button>
                      <Button size="small" danger disabled={saving || fileContent === null} onClick={overwriteOpenFile}>
                        {t.workspace.overwrite}
                      </Button>
                    </div>
                  )}
                  <div className="min-h-0 flex-1 flex flex-col">
                    {fileLoading ? (
                      <DeferredSkeleton rows={10} className="p-4" />
                    ) : previewKind === 'text' && fileContent === null ? (
                      <div className="flex flex-1 items-center justify-center">
                        <Button onClick={() => selectPath(selectedFile)}>
                          {t.workspace.refresh}
                        </Button>
                      </div>
                    ) : previewKind === 'text' &&
                      docKind === 'markdown' &&
                      viewMode === 'preview' ? (
                      <div className="h-full overflow-auto px-4 py-4">
                        <Markdown
                          content={draft}
                          frontmatter
                          file={{ projectId: project.id, path: selectedFile }}
                          onOpenFile={selectPath}
                        />
                      </div>
                    ) : previewKind === 'text' &&
                      docKind === 'html' &&
                      viewMode === 'preview' ? (
                      <HtmlPreview
                        src={api.workspaceFileRawUrl(project.id, selectedFile)}
                        title={selectedFile}
                        reloadKey={`${selectedFile}:${diskRevision}`}
                      />
                    ) : previewKind === 'text' ? (
                      <CodeEditor
                        value={draft}
                        onChange={(text) => {
                          draftRevision.current++
                          putDraft(text)
                        }}
                        language={selectedLanguage}
                        height="100%"
                        fullFeatures
                      />
                    ) : previewKind === 'image' ? (
                      <div className="flex h-full items-center justify-center overflow-auto bg-msa-fill-1 p-4">
                        <img
                          src={api.workspaceFileRawUrl(
                            project.id,
                            selectedFile
                          )}
                          alt={selectedFile}
                          className="max-h-full max-w-full object-contain"
                        />
                      </div>
                    ) : previewKind === 'video' ? (
                      <div className="flex h-full items-center justify-center bg-msa-fill-1 p-4">
                        <video
                          src={api.workspaceFileRawUrl(
                            project.id,
                            selectedFile
                          )}
                          controls
                          className="max-h-full max-w-full"
                        />
                      </div>
                    ) : previewKind === 'audio' ? (
                      <div className="flex h-full items-center justify-center bg-msa-fill-1 p-4">
                        <audio
                          src={api.workspaceFileRawUrl(
                            project.id,
                            selectedFile
                          )}
                          controls
                          className="w-full max-w-md"
                        />
                      </div>
                    ) : (
                      <div className="flex h-full flex-col items-center justify-center gap-3 p-4 text-center">
                        <DefaultFileIcon className="h-8 w-8" />
                        <span className="text-sm text-msa-text-3">
                          {t.workspace.previewUnsupported}
                        </span>
                      </div>
                    )}
                  </div>
                </>
              ) : (
                <div className="flex flex-1 items-center justify-center">
                  <span className="text-sm text-msa-text-3">
                    {t.workspace.selectFileHint}
                  </span>
                </div>
              )}
            </div>
          </Splitter.Panel>
        </Splitter>
      )}

      {/* Closing would take every parked buffer with it, so the ones at stake are
          named — and each name opens that file, because "which changes?" is a
          question a list of paths only half answers. */}
      <Modal
        open={unsavedPrompt}
        onCancel={cancelClose}
        title={t.workspace.unsavedTitle}
        footer={
          <>
            <Button onClick={cancelClose}>
              {t.workspace.cancel}
            </Button>
            <Button danger disabled={savingAll} onClick={discardAllAndClose}>
              {leaving ? t.workspace.discardAndLeave : t.workspace.discardAndClose}
            </Button>
            <Button
              type="primary"
              loading={savingAll}
              onClick={saveAllAndClose}
            >
              {leaving ? t.workspace.saveAllAndLeave : t.workspace.saveAllAndClose}
            </Button>
          </>
        }
      >
        <p className="m-0 text-sm text-msa-text-2">{t.workspace.unsavedHint}</p>
        <ul className="m-0 mt-3 flex list-none flex-col gap-1 p-0">
          {unsavedEntries.map(({ projectId, path }) => (
            <li key={`${projectId}/${path}`} className="min-w-0">
              {projectId === project.id ? (
                <button
                  type="button"
                  title={path}
                  onClick={() => {
                    cancelClose()
                    selectPath(path)
                  }}
                  className="max-w-full cursor-pointer truncate border-none bg-transparent p-0 text-sm text-msa-text-brand1"
                >
                  {path}
                </button>
              ) : (
                <span className="text-sm text-msa-text-2">{projectId}/{path}</span>
              )}
            </li>
          ))}
        </ul>
      </Modal>
    </div>
  )
}
