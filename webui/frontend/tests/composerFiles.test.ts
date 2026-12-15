import { afterEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError } from '~/lib/api'
import { dispatchWorkspaceChanged } from '~/lib/events'
import { folderToAttached, prepareWorkspaceReferences, syncWorkspaceFiles, uploadComposerFile, workspaceFileSlot, workspaceToAttached } from '~/lib/composerFiles'
import { fileMentionQuery, mentionEntries, selectMentionAtCursor } from '~/lib/fileMentions'
import { draftFromMessage, mergeComposerDrafts } from '~/lib/composerDraft'
import type { WorkspaceFile } from '~/lib/types'

vi.mock('~/lib/events', () => ({ dispatchWorkspaceChanged: vi.fn() }))
afterEach(() => vi.restoreAllMocks())
const entry = (path: string, kind = 'file'): WorkspaceFile => ({
  project_id: 'one', path, kind, size: 23, updated_at: ''
})
function local(path: string, content = 'bytes') {
  const file = new File([content], path.split('/').pop()!)
  Object.defineProperty(file, 'webkitRelativePath', { value: path })
  return file
}

describe('file mentions', () => {
  it.each(['@', 'read @', 'read\n@', '(@'])('opens an empty query for %s', text => {
    expect(fileMentionQuery(text)).toBe('')
  })
  it.each(['@docs/read', 'read @docs/read'])('filters the token at the cursor for %s', text => {
    expect(fileMentionQuery(text)).toBe('docs/read')
  })
  it.each(['user@example.com', 'https://user@host', 'word@', '@two words', '@docs ', '@one@two', 'ordinary'])
    ('preserves ordinary text %s', text => expect(fileMentionQuery(text)).toBeNull())
  it('includes implicit and empty directories without duplicating them', () => {
    const files = [entry('docs/readme.md'), entry('docs/deep/a.txt'), entry('docs', 'folder'), entry('empty', 'folder')]
    expect(mentionEntries(files, '').map(file => [file.path, file.kind])).toEqual([
      ['docs', 'folder'], ['empty', 'folder']
    ])
    expect(mentionEntries(files, 'docs/').map(file => file.path)).toEqual(['docs/deep', 'docs/readme.md'])
    expect(mentionEntries(files, '', 'docs/deep').map(file => file.path)).toEqual(['docs/deep/a.txt'])
    expect(mentionEntries(files, './DOCS/READ').map(file => file.path)).toEqual(['docs/readme.md'])
    expect(mentionEntries(files, 'missing')).toEqual([])
  })
  it('searches file names without matching ancestors and distinguishes duplicate names', () => {
    const files = [entry('match/other.txt'), entry('docs/match.txt'), entry('else/match.txt')]
    expect(mentionEntries(files, 'MATCH').map(file => file.path)).toEqual(['match', 'docs/match.txt', 'else/match.txt'])
    expect(mentionEntries(files, 'other').map(file => file.path)).toEqual(['match/other.txt'])
    expect(mentionEntries(files, 'match', 'docs').map(file => file.path)).toEqual(['docs/match.txt'])
    expect(mentionEntries(files, 'docs/ma').map(file => file.path)).toEqual(['docs/match.txt'])
  })
  it('lists immediate children of folders containing spaces and preserves empty directories', () => {
    const files = [entry('my docs/deep/readme.md'), entry('my docs/empty', 'folder')]
    expect(mentionEntries(files, '', 'my docs').map(file => file.path)).toEqual(['my docs/deep', 'my docs/empty'])
    expect(mentionEntries(files, '', 'my docs/empty')).toEqual([])
    expect(mentionEntries(files, '', 'missing')).toEqual([])
  })
})

describe('cursor mention selection', () => {
  function editorAt(parts: string[], endOffset: number) {
    const nodes = parts.map(data => ({ data, length: data.length, textContent: data, nodeType: 3,
      parentElement: { closest: () => null } }))
    const range = { endContainer: nodes.at(-1), endOffset,
      cloneRange: () => range, selectNodeContents: vi.fn(), setEnd: vi.fn(), setStart: vi.fn(),
      comparePoint: () => -1,
      cloneContents: () => ({ textContent: parts.slice(0, -1).join('') + parts.at(-1)!.slice(0, endOffset),
        querySelectorAll: () => [] }) }
    const selection = { isCollapsed: true, rangeCount: 1, getRangeAt: () => range,
      removeAllRanges: vi.fn(), addRange: vi.fn() }
    const editor = { contains: () => true, ownerDocument: { getSelection: () => selection,
      createTreeWalker: () => { let index = 0; return { nextNode: () => nodes[index++] ?? null } } } }
    return { editor: editor as unknown as HTMLElement, nodes, range, selection }
  }
  it.each([
    { parts: ['read @docs tail'], end: 10, startNode: 0, start: 5 },
    { parts: ['read @', 'do', 'cs tail'], end: 2, startNode: 0, start: 5 },
    { parts: ['read ', '@', 'docs'], end: 4, startNode: 1, start: 0 },
    { parts: ['read @\u200bdo', 'cs'], end: 2, startNode: 0, start: 5 },
    { parts: ['first @ignored ', '@docs'], end: 5, startNode: 1, start: 0 }
  ])('selects only the cursor token across text nodes $parts', ({ parts, end, startNode, start }) => {
    const fixture = editorAt(parts, end)
    expect(selectMentionAtCursor(fixture.editor, 'docs')).toBe(true)
    expect(fixture.range.setStart).toHaveBeenCalledExactlyOnceWith(fixture.nodes[startNode], start)
    expect(fixture.selection.addRange).toHaveBeenCalledExactlyOnceWith(fixture.range)
  })
  it('does not mutate a stale or ordinary cursor selection', () => {
    const fixture = editorAt(['user@example.com'], 16)
    expect(selectMentionAtCursor(fixture.editor, 'docs')).toBe(false)
    expect(fixture.selection.removeAllRanges).not.toHaveBeenCalled()
  })
})

describe('composer workspace references and uploads', () => {
  it('references existing media without uploading or losing project scope', () => {
    const upload = vi.spyOn(api, 'uploadWorkspaceFile')
    const file = workspaceToAttached(entry('图片/一 二.png'), 'project two')
    expect(file).toMatchObject({ status: 'done', projectId: 'project two', path: '图片/一 二.png', type: 'image', byte: 23 })
    expect(file.src).toBe('/api/projects/project%20two/workspace/raw/%E5%9B%BE%E7%89%87/%E4%B8%80%20%E4%BA%8C.png')
    expect(upload).not.toHaveBeenCalled()
  })
  it('references directories, even with media extensions, without requesting raw bytes', () => {
    const folder = workspaceToAttached(entry('photos.png', 'folder'), 'one')
    expect(folder).toMatchObject({ name: 'photos.png', type: 'folder', path: 'photos.png', status: 'done' })
    expect(folder.url).toBeUndefined()
    expect(folder.src).toBeUndefined()
  })
  it('creates workspace tags that stay out of plain text and uploads', () => {
    const file = workspaceToAttached(entry('docs/readme.md'), 'one')
    const slot = workspaceFileSlot(file)
    expect(slot).toMatchObject({ type: 'tag', key: file.slotKey, props: { label: '@docs/readme.md', value: 'docs/readme.md' } })
    expect(slot.formatResult?.('docs/readme.md')).toBe('')
    const upload = folderToAttached([local('external/file.txt')], 'one')
    expect(upload.slotKey).toBeUndefined()
    const files = [file, upload]
    expect(syncWorkspaceFiles(files, [slot])).toBe(files)
    expect(syncWorkspaceFiles(files, [])).toEqual([upload])
  })
  it('prepares multiple workspace references in order without duplicates or uploads', () => {
    const existing = workspaceToAttached(entry('docs/existing.md'), 'one')
    const upload = vi.spyOn(api, 'uploadWorkspaceFile')
    const result = prepareWorkspaceReferences([
      entry('docs/existing.md'), entry('docs/a.md'), entry('docs/a.md'), entry('docs/folder', 'folder'),
      { ...entry('other.md'), project_id: 'two' }
    ], [existing], 'one')
    expect(result.limited).toBe(false)
    expect(result.added.map(file => [file.path, file.type])).toEqual([['docs/a.md', 'file'], ['docs/folder', 'folder']])
    expect(result.added.map(workspaceFileSlot)).toMatchObject([
      { props: { label: '@docs/a.md' } }, { props: { label: '@docs/folder' } }
    ])
    expect(upload).not.toHaveBeenCalled()
  })
  it('counts external attachments toward the shared cap and limits a workspace batch', () => {
    const external = Array.from({ length: 9 }, (_, index) => ({
      id: `${index}`, file: new File([], 'external.txt'), name: 'external.txt', byte: 0,
      type: 'file' as const, status: 'done' as const, projectId: 'one'
    }))
    const result = prepareWorkspaceReferences([entry('a.md'), entry('b.md')], external, 'one')
    expect(result.added.map(file => file.path)).toEqual(['a.md'])
    expect(result.limited).toBe(true)
    const full = prepareWorkspaceReferences([entry('c.md')], [...external, ...result.added], 'one')
    expect(full).toEqual({ added: [], limited: true })
  })
  it('does not report a limit for duplicate or wrong-project entries', () => {
    const files = Array.from({ length: 10 }, (_, index) => workspaceToAttached(entry(`${index}.txt`), 'one'))
    expect(prepareWorkspaceReferences([entry('0.txt'), { ...entry('other.txt'), project_id: 'two' }], files, 'one'))
      .toEqual({ added: [], limited: false })
  })
  it('uses the existing deduped file uploader and its actual returned path', async () => {
    const file = local('report.txt')
    const upload = vi.spyOn(api, 'uploadWorkspaceFile').mockResolvedValue(entry('user_files/report-2.txt'))
    const result = await uploadComposerFile({ id: 'one', file, sourceFile: file, name: file.name, byte: file.size,
      type: 'file', status: 'uploading' }, 'one')
    expect(upload).toHaveBeenCalledExactlyOnceWith('one', file, 'user_files/report.txt', { dedup: true, silent: true })
    expect(result).toEqual({ path: 'user_files/report-2.txt', url: '/api/projects/one/workspace/raw/user_files/report-2.txt' })
    expect(dispatchWorkspaceChanged).toHaveBeenCalledWith(['user_files/report-2.txt'], 'one', false)
  })
  it('uploads more than ten folder children as one attachment, preserving hierarchy', async () => {
    const children = Array.from({ length: 12 }, (_, index) => local(`folder/sub-${index}/same.txt`))
    const folder = folderToAttached(children, 'one')
    const create = vi.spyOn(api, 'createWorkspaceFile').mockResolvedValue(entry('user_files/folder', 'folder'))
    const upload = vi.spyOn(api, 'uploadWorkspaceFile').mockImplementation(async (_project, _file, path) => entry(path!))
    const result = await uploadComposerFile(folder, 'one')
    expect(create).toHaveBeenCalledExactlyOnceWith('one', { path: 'user_files/folder', kind: 'folder', dedup: true }, { silent: true })
    expect(create.mock.invocationCallOrder[0]).toBeLessThan(upload.mock.invocationCallOrder[0])
    expect(upload).toHaveBeenCalledTimes(12)
    expect(folder.sourceFiles).toHaveLength(12)
    expect(folder).toMatchObject({ type: 'folder', name: 'folder' })
    expect(folder.uploadPath).toBeUndefined()
    expect(result).toEqual({ path: 'user_files/folder', url: undefined })
    children.forEach((file, index) => expect(upload).toHaveBeenNthCalledWith(index + 1,
      'one', file, `user_files/folder/sub-${index}/same.txt`, { dedup: true, silent: true }))
    expect(folder.byte).toBe(children.reduce((sum, file) => sum + file.size, 0))
  })
  it('keeps retries in the same folder and broadcasts partial successful uploads', async () => {
    const folder = folderToAttached([local('docs/a.txt'), local('docs/b.txt')], 'one')
    const create = vi.spyOn(api, 'createWorkspaceFile').mockResolvedValue(entry('user_files/docs', 'folder'))
    const upload = vi.spyOn(api, 'uploadWorkspaceFile')
      .mockImplementationOnce(async (_project, _file, path) => entry(path!))
      .mockRejectedValueOnce(new Error('offline'))
    await expect(uploadComposerFile(folder, 'one', path => { folder.uploadPath = path })).rejects.toThrow('offline')
    expect(folder.uploadPath).toBe('user_files/docs')
    expect(dispatchWorkspaceChanged).toHaveBeenCalledWith(['user_files/docs', 'user_files/docs/a.txt'], 'one', false)
    upload.mockImplementation(async (_project, _file, path) => entry(path!))
    await expect(uploadComposerFile(folder, 'one')).resolves.toEqual({ path: folder.uploadPath, url: undefined })
    expect(create).toHaveBeenCalledTimes(1)
    expect(upload.mock.calls[0][2]).toBe(upload.mock.calls[2][2])
  })
  it('submits the original folder name and uses the server-returned root for every child', async () => {
    const folder = folderToAttached([local('docs.v1/sub/model.ts'), local('docs.v1/.gitkeep')], 'one')
    const root = 'user_files/docs.v1-1700000000000-1'
    const create = vi.spyOn(api, 'createWorkspaceFile').mockResolvedValue(entry(root, 'folder'))
    const upload = vi.spyOn(api, 'uploadWorkspaceFile').mockImplementation(async (_project, _file, path) => entry(path!))
    const persist = vi.fn()
    const result = await uploadComposerFile(folder, 'one', persist)
    expect(create).toHaveBeenCalledExactlyOnceWith('one',
      { path: 'user_files/docs.v1', kind: 'folder', dedup: true }, { silent: true })
    expect(result.path).toBe(root)
    expect(persist).toHaveBeenCalledExactlyOnceWith(root)
    expect(upload.mock.calls.map(call => call[2])).toEqual([`${root}/sub/model.ts`, `${root}/.gitkeep`])
    expect(persist.mock.invocationCallOrder[0]).toBeLessThan(upload.mock.invocationCallOrder[0])
  })
  it.each([new ApiError('exists', 409, 409), new ApiError('denied', 403, 403), new Error('offline')])('stops on directory reservation failure %s', async error => {
    const folder = folderToAttached([local('docs/a.txt')], 'one')
    const create = vi.spyOn(api, 'createWorkspaceFile').mockRejectedValue(error)
    const upload = vi.spyOn(api, 'uploadWorkspaceFile')
    const persist = vi.fn()
    await expect(uploadComposerFile(folder, 'one', persist)).rejects.toBe(error)
    expect(create).toHaveBeenCalledTimes(1)
    expect(upload).not.toHaveBeenCalled()
    expect(persist).not.toHaveBeenCalled()
    expect(folder.uploadPath).toBeUndefined()
  })
  it('retains a reserved root if the first child fails and preserves it in draft handoffs', async () => {
    const folder = folderToAttached([local('docs/a.txt')], 'one')
    const create = vi.spyOn(api, 'createWorkspaceFile').mockResolvedValue(entry('user_files/docs-1700000000000', 'folder'))
    const upload = vi.spyOn(api, 'uploadWorkspaceFile').mockRejectedValueOnce(new Error('offline'))
    await expect(uploadComposerFile(folder, 'one', path => { folder.uploadPath = path })).rejects.toThrow('offline')
    expect(dispatchWorkspaceChanged).toHaveBeenCalledWith(['user_files/docs-1700000000000'], 'one', false)
    const draft = mergeComposerDrafts({ text: '', slots: [], skills: [], files: [folder] }, draftFromMessage({ role: 'user', content: 'read' }))
    upload.mockImplementation(async (_project, _file, path) => entry(path!))
    await expect(uploadComposerFile(draft.files[0], 'one')).resolves.toEqual({ path: folder.uploadPath, url: undefined })
    expect(create).toHaveBeenCalledTimes(1)
    expect(upload.mock.calls[0][2]).toBe(upload.mock.calls[1][2])
  })
  it.each([[], [local('')], [local('../a')], [local('docs/../a')], [local('docs//a')],
    [local('docs/a\\b')], [local('docs/a'), local('other/b')]].map(files => ({ files })))('rejects malformed folder selection $files', ({ files }) => {
    expect(() => folderToAttached(files, 'one')).toThrow('Invalid folder selection')
  })
  it('preserves workspace tags and external cards when restoring mixed submitted files', () => {
    const draft = draftFromMessage({ role: 'user', content: 'read', files: [
      { name: 'local.txt', path: 'user_files/local.txt', reference: false },
      { name: 'picked.txt', path: 'user_files/picked.txt', reference: true },
      { name: 'legacy.txt', path: 'docs/legacy.txt' }
    ] })
    expect(draft.files.map(file => !!file.slotKey)).toEqual([false, true, false])
    expect(draft.slots).toMatchObject([
      { type: 'text', value: 'read' },
      { type: 'tag', props: { label: '@user_files/picked.txt' } }
    ])
  })
  it('preserves folder sources in draft handoffs and restores submitted directory references', () => {
    const folder = folderToAttached([local('docs/a.txt')], 'one')
    const current = { text: '', slots: [], skills: [], files: [folder] }
    const incoming = draftFromMessage({ role: 'user', content: 'read', files: [{ name: 'docs', path: 'project/docs', type: 'folder', reference: true }] })
    expect(incoming.files[0]).toMatchObject({ type: 'folder', path: 'project/docs', status: 'done', slotKey: expect.any(String) })
    expect(incoming.slots.at(-1)).toMatchObject({ type: 'tag', key: incoming.files[0].slotKey, props: { label: '@project/docs', value: 'project/docs' } })
    expect(mergeComposerDrafts(current, incoming).files[0]).toBe(folder)
  })
})
