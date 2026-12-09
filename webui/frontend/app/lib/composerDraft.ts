import type { SlotConfigType } from '@ant-design/x/es/sender'
import type { AttachedFile } from '~/components/common/FileCard'
import type { AgentInput } from '~/lib/agentProvider'

export interface ComposerDraft {
  text: string
  slots: SlotConfigType[]
  skills: { key: string; id: string; name: string }[]
  files: AttachedFile[]
  delivery?: 'queue'
}

export function draftFromMessage(message: AgentInput['message']): ComposerDraft {
  const segments = typeof message.content === 'string'
    ? [{ type: 'text' as const, text: message.content }] : message.content
  const skills: ComposerDraft['skills'] = []
  const slots: SlotConfigType[] = segments.map(segment => {
    if (segment.type === 'text') return { type: 'text', value: segment.text }
    const key = `skill-${crypto.randomUUID()}`
    const name = segment.name || segment.id
    skills.push({ key, id: segment.id, name })
    return { type: 'tag', key, props: { label: `/${name}`, value: segment.id }, formatResult: () => '' }
  })
  return {
    text: segments.map(segment => segment.type === 'text' ? segment.text : '').join(''),
    slots,
    skills,
    files: (message.files ?? []).map(file => ({
      id: crypto.randomUUID(), file: new File([], file.name), name: file.name,
      byte: file.size ?? 0, type: file.type ?? 'file', status: 'done',
      path: file.path, url: file.url, src: file.url
    })),
    delivery: 'queue'
  }
}

export function shouldRestoreSubmittedDraft(submittedRevision: number, currentRevision: number): boolean {
  return submittedRevision === currentRevision
}

// Tab-local drafts retain uploaded attachments and skill slots across navigation.
const drafts = new Map<string, ComposerDraft>()
const editors = new Map<string, () => boolean>()

export function readComposerDraft(id: string): ComposerDraft | undefined {
  return drafts.get(id)
}

export function saveComposerDraft(id: string, draft: ComposerDraft) {
  if (!draft.text && !draft.skills.length && !draft.files.length) drafts.delete(id)
  else {
    drafts.delete(id)
    drafts.set(id, draft)
    if (drafts.size > 50) drafts.delete(drafts.keys().next().value!)
  }
}

export function registerComposer(id: string, save: () => boolean) {
  editors.set(id, save)
  return () => { if (editors.get(id) === save) editors.delete(id) }
}

export function preserveComposerDraft(id: string): boolean {
  return editors.get(id)?.() ?? true
}
