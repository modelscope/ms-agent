import { describe, expect, it, vi } from 'vitest'
import { getResourceSnapshot, refreshResource, seedResource } from '~/lib/resources'
import { api } from '~/lib/api'
import { dispatchWorkspaceChanged } from '~/lib/events'
import { folderToAttached, prepareWorkspaceReferences, uploadComposerFile } from '~/lib/composerFiles'
import { fileMentionQuery, mentionEntries } from '~/lib/fileMentions'
import type { WorkspaceFile } from '~/lib/types'

vi.mock('~/lib/events', () => ({ dispatchWorkspaceChanged: vi.fn() }))
const entry = (path: string, kind = 'file'): WorkspaceFile => ({
  project_id: 'one', path, kind, size: 23, updated_at: ''
})
function local(path: string) {
  const file = new File(['bytes'], path.split('/').pop()!)
  Object.defineProperty(file, 'webkitRelativePath', { value: path })
  return file
}

describe('workspace references', () => {
  it.each<[string, string | null]>([
    ['read @', ''], ['read @docs/file', 'docs/file'], ['me@example.com', null], ['@docs ', null]
  ])('recognizes a mention at the end of %s', (text, query) => {
    expect(fileMentionQuery(text)).toBe(query)
  })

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

  it('allows another mention of an existing reference even at the attachment limit', () => {
    const files = prepareWorkspaceReferences(Array.from({ length: 10 }, (_, i) => entry(String(i))), [], 'one').added
    const again = prepareWorkspaceReferences([entry('0'), entry('new')], files, 'one')
    expect(again.limited).toBe(true)
    expect(again.added.map(file => file.path)).toEqual(['0'])
    expect(again.added[0].slotKeys?.[0]).not.toEqual(files[0].slotKeys?.[0])
  })

  it('deduplicates by path and limits attachments within the current project', () => {
    const existing = Array.from({ length: 8 }, (_, i) => folderToAttached([local('local' + i + '/a.txt')], 'one'))
    const result = prepareWorkspaceReferences([
      { ...entry('other.md'), project_id: 'two' },
      entry('a.md'), entry('a.md'), entry('photos.png', 'folder'), entry('b.md')
    ], existing, 'one')
    expect(result.added.map(file => [file.path, file.type])).toEqual([['a.md', 'file'], ['photos.png', 'folder']])
    expect(result.limited).toBe(true)
  })
})

it('keeps a confirmed upload when an earlier listing arrives late', async () => {
  const scope = 'project:one'
  const old = [entry('user_files/old.csv')]
  const added = entry('user_files/new.csv')
  seedResource('workspace', scope, old)
  let finish!: (files: WorkspaceFile[]) => void
  vi.spyOn(api, 'listWorkspaceFiles')
    .mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce(old)
  const pending = refreshResource('workspace', scope)
  vi.spyOn(api, 'uploadWorkspaceFile').mockResolvedValueOnce(added)
  const file = local('new.csv')
  await uploadComposerFile({ id: 'new', name: file.name, file, sourceFile: file, type: 'file', byte: file.size }, 'one')
  finish(old)
  await pending
  expect(getResourceSnapshot('workspace', scope).items).toContainEqual(added)
  await refreshResource('workspace', scope)
  expect(getResourceSnapshot('workspace', scope).items).toEqual(old)
})

describe('folder uploads', () => {
  it('reuses the reserved folder on retry and announces partial progress', async () => {
    const folder = folderToAttached([local('docs/sub/a.txt'), local('docs/b.txt')], 'one')
    const root = 'user_files/docs-2'
    const create = vi.spyOn(api, 'createWorkspaceFile').mockResolvedValue(entry(root, 'folder'))
    const upload = vi.spyOn(api, 'uploadWorkspaceFile')
      .mockImplementationOnce(async (_project, _file, path) => entry(path!))
      .mockRejectedValueOnce(new Error('offline'))
      .mockImplementation(async (_project, _file, path) => entry(path!))

    await expect(uploadComposerFile(folder, 'one', path => { folder.uploadPath = path })).rejects.toThrow('offline')
    expect(dispatchWorkspaceChanged).toHaveBeenCalledWith([root, root + '/sub/a.txt'], 'one', false)
    await expect(uploadComposerFile(folder, 'one')).resolves.toMatchObject({ path: root })
    expect(create).toHaveBeenCalledTimes(1)
    expect(upload.mock.calls.slice(-2).map(call => call[2])).toEqual([root + '/sub/a.txt', root + '/b.txt'])
  })

  it('rejects parent traversal and mixed folder roots', () => {
    expect(() => folderToAttached([local('docs/../a')], 'one')).toThrow('Invalid folder selection')
    expect(() => folderToAttached([local('docs/a'), local('other/b')], 'one')).toThrow('Invalid folder selection')
  })
})
