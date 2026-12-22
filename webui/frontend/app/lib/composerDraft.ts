import type { SlotConfigType } from '@ant-design/x/es/sender'
import { combineFiles, workspaceFileSlot, type ComposerFile } from '~/lib/composerFiles'
import type { AgentInput } from '~/lib/agentProvider'

export interface ComposerDraft {
  text: string
  slots: SlotConfigType[]
  skills: { key: string; id: string; name: string }[]
  files: (ComposerFile & { needsReupload?: boolean })[]
  delivery?: 'queue'
}

export function draftFromMessage(message: AgentInput['message']): ComposerDraft {
  const segments = typeof message.content === 'string'
    ? [{ type: 'text' as const, text: message.content }] : message.content
  const skills: ComposerDraft['skills'] = []
  const files = combineFiles((message.files ?? []).map(file => ({
    id: crypto.randomUUID(), file: new File([], file.name), name: file.name,
    byte: file.size ?? 0, type: file.type ?? 'file', status: 'done',
    path: file.path, url: file.url, src: file.url,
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
    delivery: incoming.delivery ?? current.delivery
  }
}

// Late successful withdrawals remain separate until an editor claims them.
// An already-mounted editor saving newer input must not erase the handoff.
const drafts = new Map<string, { draft: ComposerDraft; transferred?: ComposerDraft }>()
const editors = new Map<string, (allowPending?: boolean) => boolean>()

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
  editors.get(id)?.(true)
  const saved = drafts.get(id)
  const transferred = mergeComposerDrafts(saved?.transferred, incoming)
  drafts.delete(id)
  drafts.set(id, { draft: saved?.draft ?? { text: '', slots: [], skills: [], files: [] }, transferred })
  if (drafts.size > 50) drafts.delete(drafts.keys().next().value!)
}

export function registerComposer(id: string, save: (allowPending?: boolean) => boolean) {
  editors.set(id, save)
  return () => { if (editors.get(id) === save) editors.delete(id) }
}

export function preserveComposerDraft(id: string): boolean {
  return editors.get(id)?.() ?? true
}
