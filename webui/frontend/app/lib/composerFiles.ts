import type { SlotConfigType } from '@ant-design/x/es/sender'
import type { AttachedFile } from '~/components/common/FileCard'
import { api } from './api'
import { clientId } from './clientId'
import { dispatchWorkspaceChanged } from './events'
import { recordWorkspaceUploads } from './resources'
import { mediaKindFor } from './mediaKind'
import type { WorkspaceFile } from './types'

export type ComposerFile = AttachedFile & {
  projectId?: string | null
  sourceFile?: File
  sourceFiles?: File[]
  uploadPath?: string
  // One workspace attachment can be mentioned at several positions.
  slotKeys?: string[]
}

export const MAX_COMPOSER_FILES = 10

export function workspaceToAttached(entry: WorkspaceFile, projectId: string): ComposerFile {
  const name = entry.path.split('/').pop() || entry.path
  const type = entry.kind === 'folder' ? 'folder' : mediaKindFor(entry.path) || 'file'
  const url = type === 'folder' ? undefined : api.workspaceFileRawUrl(projectId, entry.path)
  return {
    id: clientId(), file: new File([], name), name, byte: entry.size,
    type, status: 'done', projectId, path: entry.path, url, src: url,
    slotKeys: [`workspace-${clientId()}`]
  }
}

// Attachments are unique per project and path. Each mention keeps its own key.
export function combineFiles(files: ComposerFile[]): ComposerFile[] {
  const combined: ComposerFile[] = []
  for (const file of files) {
    const existing = file.slotKeys && combined.find(f =>
      f.slotKeys && f.path === file.path && f.projectId === file.projectId)
    if (existing?.slotKeys && file.slotKeys) {
      existing.slotKeys = [...existing.slotKeys, ...file.slotKeys]
    } else {
      combined.push({ ...file })
    }
  }
  return combined
}

export function prepareWorkspaceReferences(entries: WorkspaceFile[], files: ComposerFile[], projectId: string) {
  const existing = new Map(files.filter(file => file.projectId === projectId).map(file => [file.path, file]))
  const batch = new Set<string>()
  const added: ComposerFile[] = []
  let remaining = MAX_COMPOSER_FILES - files.length
  let limited = false
  for (const entry of entries) {
    if (entry.project_id !== projectId || batch.has(entry.path)) continue
    batch.add(entry.path)
    const previous = existing.get(entry.path)
    if (previous && !previous.slotKeys) continue
    if (!previous) {
      if (remaining <= 0) { limited = true; continue }
      remaining--
    }
    added.push(workspaceToAttached(entry, projectId))
  }
  return { added, limited }
}

export function workspaceFileSlot(file: ComposerFile, key: string): SlotConfigType {
  return { type: 'tag', key, props: { label: `@${file.path}`, value: file.path }, formatResult: () => '' }
}

export function syncWorkspaceFiles(files: ComposerFile[], slots: SlotConfigType[]): ComposerFile[] {
  const alive = new Set(slots.filter(slot => slot.type === 'tag').map(slot => slot.key))
  const next = files.filter(file => !file.slotKeys || file.slotKeys.some(key => alive.has(key)))
  return next.length === files.length ? files : next
}

export function folderToAttached(files: File[], projectId: string | null): ComposerFile {
  const name = files[0]?.webkitRelativePath.split('/')[0]
  if (!name || files.some(file => {
    const parts = file.webkitRelativePath.split('/')
    return parts.length < 2 || parts[0] !== name || parts.some(part =>
      !part || part === '.' || part === '..' || /[\\\u0000-\u001f\u007f]/.test(part))
  })) throw new Error('Invalid folder selection')
  return {
    id: clientId(), file: new File([], name), name,
    byte: files.reduce((total, file) => total + file.size, 0),
    type: 'folder', status: 'uploading', projectId, sourceFiles: files
  }
}

export async function uploadComposerFile(
  att: ComposerFile,
  projectId: string,
  onFolderCreated?: (path: string) => void
) {
  const created: WorkspaceFile[] = []
  try {
    if (att.type === 'folder') {
      if (!att.sourceFiles?.length) throw new Error('Missing folder files')
      let root = att.uploadPath
      if (!root) {
        const folder = await api.createWorkspaceFile(projectId,
          { path: `user_files/${att.name}`, kind: 'folder', dedup: true }, { silent: true })
        root = folder.path
        created.push(folder)
        onFolderCreated?.(root)
      }
      for (const file of att.sourceFiles) {
        const relative = file.webkitRelativePath.split('/').slice(1).join('/')
        const result = await api.uploadWorkspaceFile(projectId, file,
          `${root}/${relative}`, { dedup: true, silent: true })
        created.push(result)
      }
      return { path: root, url: undefined }
    }
    if (!att.sourceFile) throw new Error('Missing file bytes')
    const result = await api.uploadWorkspaceFile(projectId, att.sourceFile,
      `user_files/${att.file.name}`, { dedup: true, silent: true })
    created.push(result)
    return { path: result.path, url: api.workspaceFileRawUrl(projectId, result.path) }
  } finally {
    if (created.length) {
      recordWorkspaceUploads(projectId, created)
      dispatchWorkspaceChanged(created.map(file => file.path), projectId, false)
    }
  }
}
