import type { SlotConfigType } from '@ant-design/x/es/sender'
import { combineFiles, workspaceFileSlot, type ComposerFile } from '~/lib/composerFiles'
import { api } from './api'
import type { AgentInput, ChatFileRef, MessageSegment } from '~/lib/agentProvider'

export interface ComposerDraft {
  text: string
  slots: SlotConfigType[]
  skills: { key: string; id: string; name: string }[]
  files: (ComposerFile & { needsReupload?: boolean })[]
  delivery?: 'queue'
  failed?: boolean
}

export function projectDraftKey(projectId: string) {
  return `project:${projectId}:new`
}

export function draftFromMessage(message: AgentInput['message'], projectId?: string | null): ComposerDraft {
  const segments = typeof message.content === 'string'
    ? [{ type: 'text' as const, text: message.content }] : message.content
  const skills: ComposerDraft['skills'] = []
  const files = combineFiles((message.files ?? []).map(file => ({
    id: crypto.randomUUID(), file: new File([], file.name), name: file.name,
    byte: file.size ?? 0, type: file.type ?? 'file', status: 'done',
    projectId, path: file.path, url: file.url, src: file.url,
    slotKeys: file.reference ? [] : undefined
  })))
  const references = new Map(files.filter(file => file.slotKeys).map(file => [file.path, file]))
  const slots: SlotConfigType[] = []
  const addReference = (file: ComposerFile) => {
    const key = `workspace-${crypto.randomUUID()}`
    file.slotKeys!.push(key)
    slots.push(workspaceFileSlot(file, key))
  }
  for (const segment of segments) {
    if (segment.type === 'text') {
      slots.push({ type: 'text', value: segment.text })
    } else if (segment.type === 'file') {
      const file = references.get(segment.path)
      if (file) addReference(file)
    } else {
      const key = `skill-${crypto.randomUUID()}`
      const name = segment.name || segment.id
      skills.push({ key, id: segment.id, name })
      slots.push({ type: 'tag', key, props: { label: `/${name}`, value: segment.id }, formatResult: () => '' })
    }
  }
  // Older queued messages have no positions for workspace references.
  for (const file of references.values()) if (!file.slotKeys?.length) addReference(file)
  return {
    text: segments.map(segment => segment.type === 'text' ? segment.text : '').join(''),
    slots,
    skills,
    files,
    delivery: 'queue'
  }
}

export function shouldRestoreSubmittedDraft(submittedRevision: number, currentRevision: number): boolean {
  return submittedRevision === currentRevision
}

export function mergeComposerDrafts(current: ComposerDraft | undefined, incoming: ComposerDraft): ComposerDraft {
  if (!current) return incoming
  const slots = (draft: ComposerDraft): SlotConfigType[] => draft.slots.length
    ? draft.slots : draft.text ? [{ type: 'text', value: draft.text }] : []
  const separator = slots(current).length && slots(incoming).length ? '\n' : ''
  return {
    text: current.text + separator + incoming.text,
    slots: [...slots(current), ...(separator ? [{ type: 'text' as const, value: separator }] : []), ...slots(incoming)],
    skills: [...current.skills, ...incoming.skills],
    files: combineFiles([...current.files, ...incoming.files]),
    failed: current.failed || incoming.failed,
    delivery: incoming.delivery ?? current.delivery
  }
}

// Late successful withdrawals remain separate until an editor claims them.
// An already-mounted editor saving newer input must not erase the handoff.
const drafts = new Map<string, { draft: ComposerDraft; transferred?: ComposerDraft }>()
const editors = new Map<string, {
  save: (allowPending?: boolean) => boolean
  restore: (draft: ComposerDraft) => void
}>()

export function readComposerDraft(id: string): ComposerDraft | undefined {
  const saved = drafts.get(id)
  return saved?.transferred ? mergeComposerDrafts(saved.draft, saved.transferred) : saved?.draft
}

export function saveComposerDraft(id: string, draft: ComposerDraft) {
  const transferred = drafts.get(id)?.transferred
  if (!draft.text && !draft.skills.length && !draft.files.length && !transferred) drafts.delete(id)
  else {
    drafts.delete(id)
    drafts.set(id, { draft, transferred })
    if (drafts.size > 50) drafts.delete(drafts.keys().next().value!)
  }
}

export function takeComposerDraft(id: string): ComposerDraft | undefined {
  const draft = readComposerDraft(id)
  if (draft) drafts.set(id, { draft })
  return draft
}

export function transferComposerDraft(id: string, incoming: ComposerDraft) {
  // Flush even a pending editor's real snapshot; this is not UI restoration or
  // permission to navigate while submitting. A newer owner of this key wins.
  editors.get(id)?.save(true)
  const saved = drafts.get(id)
  const transferred = mergeComposerDrafts(saved?.transferred, incoming)
  drafts.delete(id)
  drafts.set(id, { draft: saved?.draft ?? { text: '', slots: [], skills: [], files: [] }, transferred })
  if (drafts.size > 50) drafts.delete(drafts.keys().next().value!)
}

export function registerComposer(id: string, save: (allowPending?: boolean) => boolean,
  restore: (draft: ComposerDraft) => void) {
  const editor = { save, restore }
  editors.set(id, editor)
  return () => { if (editors.get(id) === editor) editors.delete(id) }
}

export function preserveComposerDraft(id: string): boolean {
  return editors.get(id)?.save() ?? true
}

export function draftParts(draft: ComposerDraft, projectId: string | null, forStorage = false) {
  const ready = draft.files.filter(f => f.status === 'done' && f.path && f.projectId === projectId)
  const refs: ChatFileRef[] = ready.map((f) => ({
    name: f.name,
    path: f.path!,
    url: forStorage ? undefined : f.url,
    size: f.byte,
    type: f.type,
    reference: !!f.slotKeys
  }))
  // Keep the attachment array in image-delivery order. Slots carry the
  // independent order of text, workspace references and skill pills.
  const segments: MessageSegment[] = []
  const hasReferences = ready.some(file => file.slotKeys)
  for (const node of draft.slots) {
    if (node.type === 'text') {
      const raw = String(node.value ?? '')
      const text = hasReferences ? raw : raw.trim()
      if (text) segments.push({ type: 'text', text })
    } else if (node.type === 'tag') {
      const file = ready.find(f => node.key && f.slotKeys?.includes(node.key))
      if (file?.path) segments.push({ type: 'file', path: file.path })
      const pick = draft.skills.find(p => p.key === node.key)
      if (pick) segments.push({ type: 'skill', id: pick.id, name: pick.name })
    }
  }
  const inline = segments.some(s => s.type !== 'text') ? segments : undefined
  return { refs, inline }
}

// Only rejected submissions survive a reload. Never serialize the editor,
// File objects, object URLs, or an input ID that could be replayed.
const prefix = 'ms-agent-webui:failed-draft:'

export function failedDraftKey(id: string, username: string | null, projectId: string | null) {
  return prefix + JSON.stringify([username, projectId, id])
}

export function storeFailedDraft(key: string, projectId: string | null, draft?: ComposerDraft) {
  try {
    if (!draft?.failed) return sessionStorage.removeItem(key)
    const { refs, inline } = draftParts(draft, projectId, true)
    if (!draft.text && !inline && !refs.length) return sessionStorage.removeItem(key)
    sessionStorage.setItem(key, JSON.stringify({ content: inline ?? draft.text, files: refs, delivery: draft.delivery }))
  } catch { /* Storage can be unavailable or full. The editor remains usable. */ }
}

export function loadFailedDraft(key: string, projectId: string | null): ComposerDraft | undefined {
  try {
    const raw = sessionStorage.getItem(key)
    if (!raw) return
    const { content, files, delivery } = JSON.parse(raw)
    const draft = draftFromMessage({ role: 'user', content, files }, projectId)
    for (const file of draft.files) {
      file.url = file.src = projectId && file.path && file.type !== 'folder'
        ? api.workspaceFileRawUrl(projectId, file.path) : undefined
    }
    return { ...draft, delivery: delivery === 'queue' ? delivery : undefined, failed: true }
  } catch { return undefined }
}

export function clearFailedDrafts() {
  try {
    for (const key of Object.keys(sessionStorage)) if (key.startsWith(prefix)) sessionStorage.removeItem(key)
  } catch { /* Storage disabled. */ }
}

export function recoverFailedDraft(id: string, username: string | null, projectId: string | null, draft: ComposerDraft) {
  transferComposerDraft(id, { ...draft, failed: true })
  const editor = editors.get(id)
  const merged = editor ? takeComposerDraft(id)! : readComposerDraft(id)!
  storeFailedDraft(failedDraftKey(id, username, projectId), projectId, merged)
  editor?.restore(merged)
}

export function recoverFailedInput(id: string, username: string | null, input: AgentInput) {
  const projectId = input.project_id ?? null
  const draft = draftFromMessage(input.message, projectId)
  draft.delivery = input.delivery === 'queue' ? 'queue' : undefined
  recoverFailedDraft(id, username, projectId, draft)
}
