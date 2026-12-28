import type { WorkspaceFile } from './types'

export function fileMentionQuery(prefix: string): string | null {
  return /(?:^|[\s(])@([^\s@]*)$/.exec(prefix)?.[1] ?? null
}

export function mentionAtCursor(editor: HTMLElement | null): string | null {
  const selection = editor?.ownerDocument.getSelection()
  if (!editor || !selection?.isCollapsed || !selection.rangeCount) return null
  const cursor = selection.getRangeAt(0)
  if (!editor.contains(cursor.endContainer)) return null
  const parent = cursor.endContainer.nodeType === 1
    ? cursor.endContainer as Element : cursor.endContainer.parentElement
  if (parent?.closest('[contenteditable="false"]')) return null
  const prefix = cursor.cloneRange()
  prefix.selectNodeContents(editor)
  prefix.setEnd(cursor.endContainer, cursor.endOffset)
  const fragment = prefix.cloneContents()
  fragment.querySelectorAll('[contenteditable="false"]').forEach(node => node.replaceWith(' '))
  fragment.querySelectorAll('br').forEach(node => node.replaceWith('\n'))
  return fileMentionQuery((fragment.textContent || '').replace(/\u200b/g, ''))
}

export function selectMentionAtCursor(editor: HTMLElement | null, query: string): boolean {
  if (!editor || mentionAtCursor(editor) !== query) return false
  const selection = editor.ownerDocument.getSelection()!
  const range = selection.getRangeAt(0).cloneRange()
  const walker = editor.ownerDocument.createTreeWalker(editor, 4)
  const nodes: Text[] = []
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (range.comparePoint(node, 0) > 0) break
    if (!node.parentElement?.closest('[contenteditable="false"]')) nodes.push(node as Text)
  }
  let remaining = query.length + 1
  for (const node of nodes.reverse()) {
    const end = node === range.endContainer ? range.endOffset : node.length
    for (let offset = end - 1; offset >= 0; offset--) {
      if (node.data[offset] === '\u200b') continue
      if (--remaining === 0) {
        range.setStart(node, offset)
        selection.removeAllRanges()
        selection.addRange(range)
        return true
      }
    }
  }
  return false
}

export function mentionLocation(query: string, directory = '') {
  const value = query.replace(/^\.\//, '')
  const slash = value.lastIndexOf('/')
  return {
    directory: [directory, value.slice(0, slash + 1).replace(/\/$/, '')].filter(Boolean).join('/'),
    search: value.slice(slash + 1)
  }
}

export function mentionEntries(files: WorkspaceFile[], query: string, directory = ''): WorkspaceFile[] {
  const entries = new Map(files.map(file => [file.path, file]))
  for (const file of files) {
    const parts = file.path.split('/')
    for (let index = 1; index < parts.length; index++) {
      const path = parts.slice(0, index).join('/')
      if (!entries.has(path)) entries.set(path, { ...file, path, kind: 'folder', size: 0 })
    }
  }
  const location = mentionLocation(query, directory)
  const parent = location.directory.toLocaleLowerCase()
  const needle = location.search.toLocaleLowerCase()
  return [...entries.values()]
    .filter(file => {
      const path = file.path.toLocaleLowerCase()
      const slash = path.lastIndexOf('/')
      if (!needle) return path.slice(0, slash < 0 ? 0 : slash) === parent
      return (!parent || path.startsWith(`${parent}/`)) && path.slice(slash + 1).includes(needle)
    })
    .sort((a, b) => Number(b.kind === 'folder') - Number(a.kind === 'folder') ||
      a.path.split('/').pop()!.localeCompare(b.path.split('/').pop()!) || a.path.localeCompare(b.path))
}
