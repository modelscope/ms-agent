import { describe, expect, it, vi } from 'vitest'
import { treeDestination, treeEntries, treeTransfers } from '~/components/common/FolderTree'

vi.mock('~/components/common/FileCard', () => ({ getFileIcon: () => null }))
vi.mock('~/assets/icons/folder.svg?react', () => ({ default: () => null }))

describe('file tree transfer paths', () => {
  it('targets a folder itself or a file parent', () => {
    expect(treeDestination('dir:dest')).toBe('dest')
    expect(treeDestination('file:dest/c.txt')).toBe('dest')
    expect(treeDestination('file:a.txt')).toBe('')
  })
  it('filters duplicate and nested selections', () => {
    expect(treeEntries(['dir:src', 'file:src/a.txt', 'dir:src', 'draft:new']))
      .toEqual([{ path: 'src', isDir: true }])
  })
  it('suppresses same-directory moves but permits copies', () => {
    expect(treeTransfers(['file:src/a.txt'], 'src')).toEqual([])
    expect(treeTransfers(['file:src/a.txt'], 'src', false)).toEqual([{ src: 'src/a.txt', dest: 'src/a.txt' }])
  })
  it('rejects self and descendant folder destinations', () => {
    expect(treeTransfers(['dir:src'], 'src', false)).toEqual([])
    expect(treeTransfers(['dir:src'], 'src/child')).toEqual([])
    expect(treeTransfers(['file:src/a.txt'], '')).toEqual([{ src: 'src/a.txt', dest: 'a.txt' }])
  })

  it('moves a mixed selection once per top-level entry', () => {
    expect(treeTransfers(['dir:src', 'file:src/a.txt', 'file:other.txt'], 'dest')).toEqual([
      { src: 'src', dest: 'dest/src' },
      { src: 'other.txt', dest: 'dest/other.txt' }
    ])
  })
})
