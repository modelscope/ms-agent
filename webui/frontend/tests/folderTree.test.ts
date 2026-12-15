import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ReactElement } from 'react'
import en from '~/lib/locales/en.json'

const hooks = vi.hoisted(() => ({ values: [] as any[], cursor: 0, effects: [] as (() => void)[], cleanups: [] as (() => void)[], changed: false }))
vi.mock('react', async (importOriginal) => ({
  ...await importOriginal<typeof import('react')>(),
  useState: (initial: unknown) => {
    const index = hooks.cursor++
    if (!(index in hooks.values)) hooks.values[index] = initial
    return [hooks.values[index], (next: any) => {
      const value = typeof next === 'function' ? next(hooks.values[index]) : next
      if (!Object.is(value, hooks.values[index])) hooks.changed = true
      hooks.values[index] = value
    }]
  },
  useRef: (initial: unknown) => {
    const index = hooks.cursor++
    return hooks.values[index] ??= { current: initial }
  },
  useMemo: (factory: () => unknown) => factory(),
  useEffect: (effect: () => void | (() => void), deps: unknown[]) => {
    const index = hooks.cursor++
    const previous = hooks.values[index] as unknown[] | undefined
    hooks.values[index] = deps
    if (!previous || deps.some((value, i) => !Object.is(value, previous[i]))) hooks.effects.push(() => {
      const cleanup = effect()
      if (typeof cleanup === 'function') hooks.cleanups.push(cleanup)
    })
  }
}))
vi.mock('antd', () => ({ Dropdown: 'dropdown', Tree: 'tree' }))
vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: en }) }))
vi.mock('~/lib/events', () => ({ dispatchWorkspaceReferenceDrag: vi.fn() }))
vi.mock('~/components/common/FileCard', () => ({ getFileIcon: () => 'icon' }))
vi.mock('~/components/common/InlineNameInput', () => ({ InlineNameInput: 'input' }))
vi.mock('~/assets/icons/folder.svg?react', () => ({ default: 'icon' }))

import { FolderTree, treeDestination, treeEntries, treeTransfers } from '~/components/common/FolderTree'
import type { FolderTreeActions } from '~/components/common/FolderTree'
import { dispatchWorkspaceReferenceDrag } from '~/lib/events'

const treeData = [
  { key: 'dir:src', title: 'src', children: [
    { key: 'file:src/a.txt', title: 'a.txt', isLeaf: true },
    { key: 'file:src/b.txt', title: 'b.txt', isLeaf: true }
  ] },
  { key: 'dir:dest', title: 'dest', children: [
    { key: 'file:dest/c.txt', title: 'c.txt', isLeaf: true }
  ] }
]

function actions(): FolderTreeActions {
  return {
    onNewFile: vi.fn(), onNewFolder: vi.fn(), onUploadFiles: vi.fn(), onUploadFolder: vi.fn(),
    onRename: vi.fn(), onDelete: vi.fn(), onCopyPath: vi.fn(), onDownload: vi.fn(),
    onMove: vi.fn(async (src: string, dest: string) => [{ src, dest }]),
    onUploadTo: vi.fn(), onDeleteMany: vi.fn(), onDownloadMany: vi.fn(),
    onCopyPaths: vi.fn(), onMoveMany: vi.fn(async (items: { src: string; dest: string }[]) => items),
    onPaste: vi.fn(async (items: { src: string; dest: string }[]) => items)
  }
}

function render(callbacks = actions(), props: Partial<Parameters<typeof FolderTree>[0]> = {}) {
  for (let attempt = 0; attempt < 10; attempt++) {
    hooks.cursor = 0
    hooks.changed = false
    hooks.effects = []
    const container = FolderTree({ treeData, selectedKey: '', onSelect: vi.fn(), actions: callbacks, ...props }) as ReactElement<any>
    const tree = container.props.children as ReactElement<any>
    container.props.ref.current ??= root
    hooks.effects.forEach((effect) => effect())
    if (!hooks.changed) return { container: container.props, tree: tree.props }
  }
  throw new Error('FolderTree did not settle')
}

function select(callbacks: FolderTreeActions, key: string, ctrlKey = false) {
  render(callbacks).tree.onSelect([], { node: { key, isLeaf: key.startsWith('file:') }, nativeEvent: { ctrlKey } })
}

function keyEvent(key: string, extra = {}) {
  return { key, ctrlKey: true, metaKey: false, altKey: false, shiftKey: false,
    target: { closest: () => null }, currentTarget: { contains: () => true },
    preventDefault: vi.fn(), stopPropagation: vi.fn(), ...extra }
}

let root: any
let scrollBox: any
let hit: any
let frames: Map<number, FrameRequestCallback>

function row(key: string) {
  return { querySelector: (selector: string) => selector === '[data-ft-key]' ? { dataset: { ftKey: key } }
    : selector === '.ant-tree-title' ? { textContent: key.split('/').pop() } : null }
}

function dragEvent(key?: string, extra = {}) {
  const node = key ? row(key) : null
  hit = { closest: (selector: string) => selector === '.ant-tree-treenode' ? node : null }
  return { pointerId: 1, pointerType: 'mouse', button: 0, clientX: 110, clientY: 100,
    target: hit, currentTarget: root, preventDefault: vi.fn(), stopPropagation: vi.fn(), ...extra }
}

function startDrag(callbacks: FolderTreeActions, key: string, props: Partial<Parameters<typeof FolderTree>[0]> = {}) {
  const event = dragEvent(key, { clientX: 100 })
  event.target.closest = (selector: string) => selector === '.ant-tree-treenode' ? row(key) : null
  render(callbacks, props).container.onPointerDownCapture(event)
  render(callbacks, props).container.onPointerMoveCapture(dragEvent(key))
}

function outsideDrag(target: { dataset: { workspaceDropProject?: string } } | null) {
  const event = dragEvent()
  const outside = { closest: (selector: string) => selector === '[data-workspace-drop-project]' ? target : null }
  hit = outside
  root.contains = (element: unknown) => element !== outside
  return event
}

beforeEach(() => {
  hooks.values = []; hooks.cursor = 0; hooks.effects = []; hooks.cleanups = []; hooks.changed = false
  vi.mocked(dispatchWorkspaceReferenceDrag).mockClear()
  frames = new Map()
  let nextFrame = 0
  const captured = new Set<number>()
  scrollBox = { scrollTop: 100, parentElement: null,
    getBoundingClientRect: () => ({ left: 0, right: 200, top: 0, bottom: 200, height: 200 }) }
  root = { parentElement: scrollBox, contains: () => true, querySelectorAll: () => [],
    setPointerCapture: vi.fn((id: number) => captured.add(id)),
    hasPointerCapture: (id: number) => captured.has(id),
    releasePointerCapture: vi.fn((id: number) => captured.delete(id)) }
  vi.stubGlobal('getComputedStyle', () => ({ overflowY: 'auto' }))
  vi.stubGlobal('requestAnimationFrame', vi.fn((callback: FrameRequestCallback) => {
    frames.set(++nextFrame, callback)
    return nextFrame
  }))
  vi.stubGlobal('cancelAnimationFrame', vi.fn((id: number) => frames.delete(id)))
  vi.stubGlobal('document', { elementFromPoint: () => hit, body: { appendChild: vi.fn() },
    createElement: () => ({ style: {}, appendChild: vi.fn(), remove: vi.fn() }) })
})

afterEach(() => {
  hooks.cleanups.forEach((cleanup) => cleanup())
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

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

describe('file tree drag to composer references', () => {
  const workspace = { projectId: 'one', files: ['src/a.txt', 'src/b.txt'].map(path => ({
    project_id: 'one', path, kind: 'file', size: 23, updated_at: ''
  })) }

  it('highlights the matching composer and drops a multi-selection without moving files', () => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    select(callbacks, 'file:src/b.txt', true)
    startDrag(callbacks, 'file:src/a.txt', { workspace })
    const target = { dataset: { workspaceDropProject: 'one' } }
    const event = outsideDrag(target)
    render(callbacks, { workspace }).container.onPointerMoveCapture(event)
    expect(dispatchWorkspaceReferenceDrag).toHaveBeenLastCalledWith({ projectId: 'one', target })
    expect(render(callbacks, { workspace }).tree.treeData[0].className).not.toContain('ft-drop-target')
    render(callbacks, { workspace }).container.onPointerUpCapture(event)
    expect(dispatchWorkspaceReferenceDrag).toHaveBeenCalledWith({ projectId: 'one', target, files: workspace.files })
    expect(dispatchWorkspaceReferenceDrag).toHaveBeenLastCalledWith({ projectId: 'one', target: null })
    expect(callbacks.onMove).not.toHaveBeenCalled()
    expect(callbacks.onMoveMany).not.toHaveBeenCalled()
    expect(callbacks.onUploadTo).not.toHaveBeenCalled()
    expect(frames.size).toBe(0)
  })

  it('references an inferred folder once when its children are also selected', () => {
    const callbacks = actions()
    select(callbacks, 'dir:src')
    select(callbacks, 'file:src/a.txt', true)
    startDrag(callbacks, 'dir:src', { workspace })
    const target = { dataset: { workspaceDropProject: 'one' } }
    render(callbacks, { workspace }).container.onPointerUpCapture(outsideDrag(target))
    expect(dispatchWorkspaceReferenceDrag).toHaveBeenLastCalledWith({ projectId: 'one', target,
      files: [{ project_id: 'one', path: 'src', kind: 'folder', size: 0, updated_at: '' }] })
    expect(callbacks.onMove).not.toHaveBeenCalled()
  })

  it.each(['two', undefined])('does not drop into another project or a disabled composer: %s', projectId => {
    const callbacks = actions()
    startDrag(callbacks, 'file:src/a.txt', { workspace })
    const event = outsideDrag({ dataset: { workspaceDropProject: projectId } })
    render(callbacks, { workspace }).container.onPointerMoveCapture(event)
    render(callbacks, { workspace }).container.onPointerUpCapture(event)
    expect(dispatchWorkspaceReferenceDrag).not.toHaveBeenCalled()
    expect(callbacks.onMove).not.toHaveBeenCalled()
  })

  it('keeps the source project frozen when the tree props change during a drag', () => {
    const callbacks = actions()
    startDrag(callbacks, 'file:src/a.txt', { workspace })
    const rebound = { workspace: { ...workspace, projectId: 'two' } }
    const event = outsideDrag({ dataset: { workspaceDropProject: 'two' } })
    render(callbacks, rebound).container.onPointerMoveCapture(event)
    render(callbacks, rebound).container.onPointerUpCapture(event)
    expect(dispatchWorkspaceReferenceDrag).not.toHaveBeenCalled()
    expect(callbacks.onMove).not.toHaveBeenCalled()
  })

  it('clears the reference highlight when leaving the composer', () => {
    const callbacks = actions()
    startDrag(callbacks, 'file:src/a.txt', { workspace })
    render(callbacks, { workspace }).container.onPointerMoveCapture(outsideDrag({ dataset: { workspaceDropProject: 'one' } }))
    render(callbacks, { workspace }).container.onPointerMoveCapture(outsideDrag(null))
    expect(dispatchWorkspaceReferenceDrag).toHaveBeenLastCalledWith({ projectId: 'one', target: null })
  })

  it.each(['escape', 'pointercancel', 'lostcapture', 'unmount'])('clears the reference highlight on cancellation: %s', reason => {
    const callbacks = actions()
    startDrag(callbacks, 'file:src/a.txt', { workspace })
    render(callbacks, { workspace }).container.onPointerMoveCapture(outsideDrag({ dataset: { workspaceDropProject: 'one' } }))
    const current = render(callbacks, { workspace }).container
    if (reason === 'escape') current.onKeyDownCapture(keyEvent('Escape', { ctrlKey: false }))
    else if (reason === 'pointercancel') current.onPointerCancel()
    else if (reason === 'lostcapture') current.onLostPointerCapture()
    else hooks.cleanups.forEach(cleanup => cleanup())
    expect(dispatchWorkspaceReferenceDrag).toHaveBeenLastCalledWith({ projectId: 'one', target: null })
    expect(vi.mocked(dispatchWorkspaceReferenceDrag).mock.calls.every(([detail]) => detail.files === undefined)).toBe(true)
    expect(frames.size).toBe(0)
  })
})
