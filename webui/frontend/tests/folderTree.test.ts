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
vi.mock('~/components/common/FileCard', () => ({ getFileIcon: () => 'icon' }))
vi.mock('~/components/common/InlineNameInput', () => ({ InlineNameInput: 'input' }))
vi.mock('~/assets/icons/folder.svg?react', () => ({ default: 'icon' }))

import { FolderTree, treeDestination, treeEntries, treeTransfers } from '~/components/common/FolderTree'
import type { FolderTreeActions } from '~/components/common/FolderTree'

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
let ghosts: any[]

function row(key: string) {
  return { querySelector: (selector: string) => selector === '[data-ft-key]' ? { dataset: { ftKey: key } }
    : selector === '.ant-tree-title' ? { textContent: key.split('/').pop() } : null }
}

function dragEvent(key?: string, extra = {}) {
  const node = key ? row(key) : null
  hit = { closest: () => node }
  return { pointerId: 1, pointerType: 'mouse', button: 0, clientX: 110, clientY: 100,
    target: hit, currentTarget: root, preventDefault: vi.fn(), stopPropagation: vi.fn(), ...extra }
}

function startDrag(callbacks: FolderTreeActions, key: string) {
  const event = dragEvent(key, { clientX: 100 })
  event.target.closest = (selector: string) => selector === '.ant-tree-treenode' ? row(key) : null
  render(callbacks).container.onPointerDownCapture(event)
  render(callbacks).container.onPointerMoveCapture(dragEvent(key))
}

function advanceFrame(time = 16) {
  const [id, callback] = frames.entries().next().value!
  frames.delete(id)
  callback(time)
}

beforeEach(() => {
  hooks.values = []; hooks.cursor = 0; hooks.effects = []; hooks.cleanups = []; hooks.changed = false
  frames = new Map()
  ghosts = []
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
    createElement: () => {
      const element = { style: {}, appendChild: vi.fn(), remove: vi.fn() }
      ghosts.push(element)
      return element
    } })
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
})

describe('file tree context menu event boundaries', () => {
  it('keeps multi-selection when a portal menu is pressed and dispatches batch delete', () => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    select(callbacks, 'file:src/b.txt', true)
    render(callbacks).container.onMouseDown({
      target: { closest: () => null },
      currentTarget: { contains: () => false, focus: vi.fn() }
    })
    const current = render(callbacks)
    expect(current.tree.selectedKeys).toEqual(['file:src/a.txt', 'file:src/b.txt'])
    const menu = current.tree.treeData[0].children[0].title.props.menu
    expect(menu.items.find((item: any) => item.key === 'deleteMany').label).toBe('Delete (2)')
    menu.items.find((item: any) => item.key === 'deleteMany').onClick()
    expect(callbacks.onDeleteMany).toHaveBeenCalledExactlyOnceWith([
      { path: 'src/a.txt', isDir: false }, { path: 'src/b.txt', isDir: false }
    ])
    expect(callbacks.onDelete).not.toHaveBeenCalled()
  })

  it('does not steal Enter from a portal menu to rename a selected file', () => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    const event = keyEvent('Enter', { ctrlKey: false, currentTarget: { contains: () => false } })
    render(callbacks).container.onKeyDownCapture(event)
    expect(event.preventDefault).not.toHaveBeenCalled()
    expect(render(callbacks).tree.treeData[0].children[0].title.type).toBe('dropdown')
  })

  it('stops row context-menu bubbling without collapsing an existing multi-selection', () => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    select(callbacks, 'file:src/b.txt', true)
    const event = { stopPropagation: vi.fn() }
    const title = render(callbacks).tree.treeData[0].children[0].title.props.children
    title.props.onContextMenu(event)
    expect(event.stopPropagation).toHaveBeenCalledExactlyOnceWith()
    expect(render(callbacks).tree.selectedKeys).toEqual(['file:src/a.txt', 'file:src/b.txt'])
  })

  it('right-clicking an unselected row targets only that row', () => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    select(callbacks, 'file:src/b.txt', true)
    render(callbacks).tree.treeData[1].children[0].title.props.children.props.onContextMenu({ stopPropagation: vi.fn() })
    const current = render(callbacks)
    expect(current.tree.selectedKeys).toEqual(['file:dest/c.txt'])
    current.tree.treeData[1].children[0].title.props.menu.items.find((item: any) => item.key === 'delete').onClick()
    expect(callbacks.onDelete).toHaveBeenCalledExactlyOnceWith('dest/c.txt', false)
  })

  it('still clears the selection on an actual tree background press', () => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    const focus = vi.fn()
    render(callbacks).container.onMouseDown({
      target: { closest: () => null }, currentTarget: { contains: () => true, focus }
    })
    expect(focus).toHaveBeenCalledExactlyOnceWith()
    expect(render(callbacks).tree.selectedKeys).toEqual([])
  })
})

describe('file tree delete shortcuts', () => {
  const shortcuts = [
    { key: 'Delete', ctrlKey: false, metaKey: false },
    { key: 'Backspace', ctrlKey: true, metaKey: false },
    { key: 'Backspace', ctrlKey: false, metaKey: true }
  ]

  it.each(shortcuts)('requests single-file confirmation without clearing the selection: %j', ({ key, ...modifiers }) => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    const event = keyEvent(key, modifiers)
    render(callbacks).container.onKeyDownCapture(event)
    expect(callbacks.onDelete).toHaveBeenCalledExactlyOnceWith('src/a.txt', false)
    expect(callbacks.onDeleteMany).not.toHaveBeenCalled()
    expect(event.preventDefault).toHaveBeenCalledOnce()
    expect(event.stopPropagation).toHaveBeenCalledOnce()
    expect(render(callbacks).tree.selectedKeys).toEqual(['file:src/a.txt'])
  })

  it.each(shortcuts)('requests batch confirmation with the shared shortcuts: %j', ({ key, ...modifiers }) => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    select(callbacks, 'file:src/b.txt', true)
    render(callbacks).container.onKeyDownCapture(keyEvent(key, modifiers))
    expect(callbacks.onDeleteMany).toHaveBeenCalledExactlyOnceWith([
      { path: 'src/a.txt', isDir: false }, { path: 'src/b.txt', isDir: false }
    ])
    expect(callbacks.onDelete).not.toHaveBeenCalled()
  })

  it('deletes a selected folder only once when its child is also selected', () => {
    const callbacks = actions()
    select(callbacks, 'dir:src')
    select(callbacks, 'file:src/a.txt', true)
    render(callbacks).container.onKeyDownCapture(keyEvent('Delete', { ctrlKey: false }))
    expect(callbacks.onDelete).toHaveBeenCalledExactlyOnceWith('src', true)
    expect(callbacks.onDeleteMany).not.toHaveBeenCalled()
  })

  it.each([
    { target: { closest: () => ({}) } },
    { currentTarget: { contains: () => false } },
    { ctrlKey: true }, { metaKey: true }, { altKey: true }, { shiftKey: true }
  ])('does not steal editing, portal or modified keys: %j', (extra) => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    const event = keyEvent('Delete', { ctrlKey: false, ...extra })
    render(callbacks).container.onKeyDownCapture(event)
    expect(callbacks.onDelete).not.toHaveBeenCalled()
    expect(callbacks.onDeleteMany).not.toHaveBeenCalled()
    expect(event.preventDefault).not.toHaveBeenCalled()
  })

  it('does nothing without a selection or during inline rename', () => {
    const callbacks = actions()
    const event = keyEvent('Delete', { ctrlKey: false })
    render(callbacks).container.onKeyDownCapture(event)
    select(callbacks, 'file:src/a.txt')
    render(callbacks).container.onKeyDownCapture(keyEvent('F2', { ctrlKey: false }))
    render(callbacks).container.onKeyDownCapture(event)
    expect(callbacks.onDelete).not.toHaveBeenCalled()
    expect(callbacks.onDeleteMany).not.toHaveBeenCalled()
    expect(event.preventDefault).not.toHaveBeenCalled()
  })

  it.each(shortcuts)('does not open repeated confirmations when the key is held down: %j', ({ key, ...modifiers }) => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    render(callbacks).container.onKeyDownCapture(keyEvent(key, modifiers))
    render(callbacks).container.onKeyDownCapture(keyEvent(key, { ...modifiers, repeat: true }))
    expect(callbacks.onDelete).toHaveBeenCalledExactlyOnceWith('src/a.txt', false)
  })

  it.each(shortcuts)('does not require navigator platform information: %j', ({ key, ...modifiers }) => {
    vi.stubGlobal('navigator', undefined)
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    render(callbacks).container.onKeyDownCapture(keyEvent(key, modifiers))
    expect(callbacks.onDelete).toHaveBeenCalledExactlyOnceWith('src/a.txt', false)
  })

  it('ignores plain Backspace', () => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    const event = keyEvent('Backspace', { ctrlKey: false, metaKey: false })
    render(callbacks).container.onKeyDownCapture(event)
    expect(callbacks.onDelete).not.toHaveBeenCalled()
    expect(callbacks.onDeleteMany).not.toHaveBeenCalled()
    expect(event.preventDefault).not.toHaveBeenCalled()
  })

  it.each(shortcuts.filter(({ key }) => key === 'Backspace'))('does not steal modified Backspace from editable targets: %j', ({ key, ...modifiers }) => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    const event = keyEvent(key, { ...modifiers, target: { closest: () => ({}) } })
    render(callbacks).container.onKeyDownCapture(event)
    expect(callbacks.onDelete).not.toHaveBeenCalled()
    expect(event.preventDefault).not.toHaveBeenCalled()
  })

  it.each([
    { ctrlKey: true, metaKey: false, altKey: true },
    { ctrlKey: true, metaKey: false, shiftKey: true },
    { ctrlKey: false, metaKey: true, altKey: true },
    { ctrlKey: false, metaKey: true, shiftKey: true }
  ])('does not accept Alt or Shift with modified Backspace: %j', (modifiers) => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    const event = keyEvent('Backspace', modifiers)
    render(callbacks).container.onKeyDownCapture(event)
    expect(callbacks.onDelete).not.toHaveBeenCalled()
    expect(event.preventDefault).not.toHaveBeenCalled()
  })
})

describe('file tree clipboard and drop interactions', () => {
  it.each([{ ctrlKey: true, metaKey: false }, { ctrlKey: false, metaKey: true }])('copies and pastes selected files with %j', async (modifiers) => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    render(callbacks).container.onKeyDownCapture(keyEvent('c', modifiers))
    select(callbacks, 'dir:dest')
    render(callbacks).container.onKeyDownCapture(keyEvent('v', modifiers))
    await Promise.resolve()
    expect(callbacks.onPaste).toHaveBeenCalledWith([{ src: 'src/a.txt', dest: 'dest/a.txt' }], false)
    render(callbacks).container.onKeyDownCapture(keyEvent('v', modifiers))
    await Promise.resolve()
    expect(callbacks.onPaste).toHaveBeenCalledTimes(2)
  })

  it('dims cut selections and retains only failed items after partial paste', async () => {
    const callbacks = actions()
    callbacks.onPaste = vi.fn(async () => [{ src: 'src/a.txt', dest: 'dest/a.txt' }])
    select(callbacks, 'file:src/a.txt')
    select(callbacks, 'file:src/b.txt', true)
    render(callbacks).container.onKeyDownCapture(keyEvent('x'))
    expect(render(callbacks).tree.treeData[0].children[0].className).toContain('ft-cut')
    select(callbacks, 'dir:dest')
    render(callbacks).container.onKeyDownCapture(keyEvent('v'))
    await Promise.resolve()
    expect(render(callbacks).tree.selectedKeys).toEqual(['file:dest/a.txt'])
    const nodes = render(callbacks).tree.treeData[0].children
    expect(nodes[0].className).not.toContain('ft-cut')
    expect(nodes[1].className).toContain('ft-cut')
    render(callbacks).container.onKeyDownCapture(keyEvent('Escape', { ctrlKey: false }))
    expect(render(callbacks).tree.treeData[0].children[1].className).not.toContain('ft-cut')
  })

  it('does not steal clipboard keys from text inputs', () => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    const event = keyEvent('x', { target: { closest: () => ({}) } })
    render(callbacks).container.onKeyDownCapture(event)
    expect(event.preventDefault).not.toHaveBeenCalled()
    expect(render(callbacks).tree.treeData[0].children[0].className).not.toContain('ft-cut')
  })

  it('highlights the target subtree, clears on own directory and drop, and uses the hovered parent', async () => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    startDrag(callbacks, 'file:src/a.txt')
    render(callbacks).container.onPointerMoveCapture(dragEvent('file:dest/c.txt'))
    let nodes = render(callbacks).tree.treeData
    expect(nodes[0].className).not.toContain('ft-drop-target')
    expect(nodes[1].className).toContain('ft-drop-target')
    expect(nodes[1].children[0].className).toContain('ft-drop-target')
    render(callbacks).container.onPointerMoveCapture(dragEvent('file:src/b.txt'))
    expect(render(callbacks).tree.treeData[1].className).not.toContain('ft-drop-target')
    render(callbacks).container.onPointerMoveCapture(dragEvent('dir:dest'))
    render(callbacks).container.onPointerUpCapture(dragEvent('file:dest/c.txt'))
    await Promise.resolve()
    expect(callbacks.onMove).toHaveBeenCalledWith('src/a.txt', 'dest/a.txt')
    nodes = render(callbacks).tree.treeData
    expect(nodes[1].className).not.toContain('ft-drop-target')
  })

  it('supports root drops and preserves existing F2 rename', async () => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    startDrag(callbacks, 'file:src/a.txt')
    render(callbacks).container.onPointerUpCapture(dragEvent())
    expect(callbacks.onMove).toHaveBeenCalledWith('src/a.txt', 'a.txt')
    await Promise.resolve()
    const props = { treeData: [...treeData, { key: 'file:a.txt', title: 'a.txt', isLeaf: true }] }
    render(callbacks, props).container.onKeyDownCapture(keyEvent('F2', { ctrlKey: false }))
    expect(render(callbacks, props).tree.treeData[2].title.type).toBe('span')
    expect(render(callbacks, props).tree.selectedKeys).toEqual(['file:a.txt'])
  })
})

describe('file tree pointer drag scrolling', () => {
  it('avoids native drag and retargets after wheel scrolling without moving the pointer', async () => {
    const callbacks = actions()
    select(callbacks, 'file:src/a.txt')
    startDrag(callbacks, 'file:src/a.txt')
    expect(render(callbacks).tree.draggable).toBe(false)
    expect(render(callbacks).tree.onDragStart).toBeUndefined()
    expect(render(callbacks).container.onWheelCapture).toBeUndefined()
    scrollBox.scrollTop += 60
    const release = dragEvent('file:dest/c.txt')
    advanceFrame()
    expect(scrollBox.scrollTop).toBe(160)
    expect(render(callbacks).tree.treeData[1].className).toContain('ft-drop-target')
    render(callbacks).container.onPointerUpCapture(release)
    await Promise.resolve()
    expect(callbacks.onMove).toHaveBeenCalledExactlyOnceWith('src/a.txt', 'dest/a.txt')
    expect(frames.size).toBe(0)
    expect(ghosts[0].remove).toHaveBeenCalledOnce()
  })

  it.each([{ y: 5, direction: -1 }, { y: 195, direction: 1 }])('scrolls continuously at the edge: %j', ({ y, direction }) => {
    const callbacks = actions()
    startDrag(callbacks, 'file:src/a.txt')
    render(callbacks).container.onPointerMoveCapture(dragEvent('file:src/b.txt', { clientY: y }))
    advanceFrame(16)
    const first = scrollBox.scrollTop
    advanceFrame(32)
    expect((first - 100) * direction).toBeGreaterThan(0)
    expect((scrollBox.scrollTop - first) * direction).toBeGreaterThan(0)
    expect(render(callbacks).tree.treeData[0].className).not.toContain('ft-drop-target')
  })

  it('does not edge-scroll outside the tree viewport', () => {
    const callbacks = actions()
    startDrag(callbacks, 'file:src/a.txt')
    render(callbacks).container.onPointerMoveCapture(dragEvent('dir:dest', { clientX: 250, clientY: 195 }))
    advanceFrame()
    expect(scrollBox.scrollTop).toBe(100)
  })

  it('preserves ordinary clicks below the drag threshold', () => {
    const callbacks = actions()
    const event = dragEvent('file:src/a.txt', { clientX: 100 })
    event.target.closest = (selector: string) => selector === '.ant-tree-treenode' ? row('file:src/a.txt') : null
    render(callbacks).container.onPointerDownCapture(event)
    const slightMove = dragEvent('file:src/a.txt', { clientX: 104 })
    render(callbacks).container.onPointerMoveCapture(slightMove)
    render(callbacks).container.onPointerUpCapture(slightMove)
    expect(root.setPointerCapture).not.toHaveBeenCalled()
    expect(slightMove.preventDefault).not.toHaveBeenCalled()
    expect(callbacks.onMove).not.toHaveBeenCalled()
    select(callbacks, 'file:src/a.txt')
    expect(render(callbacks).tree.selectedKeys).toEqual(['file:src/a.txt'])
  })

  it.each(['escape', 'pointercancel', 'lostcapture', 'unmount'])('cleans up a cancelled drag: %s', (reason) => {
    const callbacks = actions()
    startDrag(callbacks, 'file:src/a.txt')
    if (reason === 'escape') render(callbacks).container.onKeyDownCapture(keyEvent('Escape', { ctrlKey: false }))
    else if (reason === 'pointercancel') render(callbacks).container.onPointerCancel()
    else if (reason === 'lostcapture') render(callbacks).container.onLostPointerCapture()
    else hooks.cleanups.forEach((cleanup) => cleanup())
    expect(frames.size).toBe(0)
    expect(ghosts[0].remove).toHaveBeenCalledOnce()
    expect(callbacks.onMove).not.toHaveBeenCalled()
    expect(callbacks.onMoveMany).not.toHaveBeenCalled()
    if (reason !== 'unmount') expect(root.releasePointerCapture).toHaveBeenCalledOnce()
  })

  it('ignores outside drops and suppresses only the trailing drag click', () => {
    const callbacks = actions()
    startDrag(callbacks, 'file:src/a.txt')
    const release = dragEvent('dir:dest')
    hit = null
    render(callbacks).container.onPointerUpCapture(release)
    expect(callbacks.onMove).not.toHaveBeenCalled()
    const click = { preventDefault: vi.fn(), stopPropagation: vi.fn() }
    render(callbacks).container.onClickCapture(click)
    render(callbacks).container.onClickCapture(click)
    expect(click.preventDefault).toHaveBeenCalledOnce()
  })

  it.each(['pointercancel', 'lostcapture', 'escape'])('allows the next caret or input click after cancellation: %s', (reason) => {
    const callbacks = actions()
    startDrag(callbacks, 'file:src/a.txt')
    if (reason === 'pointercancel') render(callbacks).container.onPointerCancel()
    else if (reason === 'lostcapture') render(callbacks).container.onLostPointerCapture()
    else render(callbacks).container.onKeyDownCapture(keyEvent('Escape', { ctrlKey: false }))
    const event = dragEvent('dir:dest')
    event.target.closest = () => ({})
    render(callbacks).container.onPointerDownCapture(event)
    render(callbacks).container.onClickCapture(event)
    expect(event.preventDefault).not.toHaveBeenCalled()
    expect(event.stopPropagation).not.toHaveBeenCalled()
  })

  it('expands a collapsed destination after hovering for 800 ms', () => {
    vi.useFakeTimers()
    const callbacks = actions()
    startDrag(callbacks, 'file:src/a.txt')
    render(callbacks).container.onPointerMoveCapture(dragEvent('dir:dest'))
    vi.advanceTimersByTime(799)
    expect(render(callbacks).tree.expandedKeys).not.toContain('dir:dest')
    vi.advanceTimersByTime(1)
    expect(render(callbacks).tree.expandedKeys).toContain('dir:dest')
  })

  it('cancels pending expansion when scrolling exposes another target', () => {
    vi.useFakeTimers()
    const callbacks = actions()
    startDrag(callbacks, 'file:src/a.txt')
    render(callbacks).container.onPointerMoveCapture(dragEvent('dir:dest'))
    vi.advanceTimersByTime(400)
    dragEvent('file:src/b.txt')
    advanceFrame()
    vi.advanceTimersByTime(800)
    expect(render(callbacks).tree.expandedKeys).not.toContain('dir:dest')
    expect(vi.getTimerCount()).toBe(0)
  })

  it.each(['pointercancel', 'unmount'])('cleans up pending hover expansion: %s', (reason) => {
    vi.useFakeTimers()
    const callbacks = actions()
    startDrag(callbacks, 'file:src/a.txt')
    render(callbacks).container.onPointerMoveCapture(dragEvent('dir:dest'))
    expect(vi.getTimerCount()).toBe(1)
    if (reason === 'pointercancel') render(callbacks).container.onPointerCancel()
    else hooks.cleanups.forEach((cleanup) => cleanup())
    expect(vi.getTimerCount()).toBe(0)
  })

  it('still accepts native OS file uploads to a directory', async () => {
    const callbacks = actions()
    const file = new File(['hello'], 'upload.txt')
    const title = render(callbacks).tree.treeData[1].title.props.children
    const event = { dataTransfer: { types: ['Files'], items: [{ kind: 'file', getAsFile: () => file }], dropEffect: '' },
      preventDefault: vi.fn(), stopPropagation: vi.fn() }
    title.props.onDragOver(event)
    expect(event.dataTransfer.dropEffect).toBe('copy')
    await title.props.onDrop(event)
    expect(callbacks.onUploadTo).toHaveBeenCalledExactlyOnceWith('dest', [{ file, path: 'upload.txt' }])
  })
})

describe('file tree completed transfer selection', () => {
  it('keeps a manually collapsed folder closed when descendant expansion keys remain', () => {
    const callbacks = actions()
    const props = { treeData: [{ key: 'dir:dest', title: 'dest', children: [
      { key: 'dir:dest/nested', title: 'nested', children: [
        { key: 'dir:dest/nested/deep', title: 'deep', children: [{ key: 'file:dest/nested/deep/a.txt', title: 'a.txt', isLeaf: true }] }
      ] }
    ] }] }
    render(callbacks, props).tree.onExpand(['dir:dest', 'dir:dest/nested', 'dir:dest/nested/deep'])
    render(callbacks, props).tree.onSelect([], { node: { key: 'dir:dest/nested', isLeaf: false }, nativeEvent: {} })
    const collapsed = render(callbacks, props).tree
    expect(collapsed.expandedKeys).toEqual(['dir:dest', 'dir:dest/nested/deep'])
    expect(collapsed.autoExpandParent).toBe(false)
  })

  it('selects actual copy names, expands ancestors after refresh, and scrolls to the new row', async () => {
    const callbacks = actions()
    callbacks.onPaste = vi.fn(async () => [{ src: 'src/a.txt', dest: 'dest/nested/a copy.txt' }])
    const scrollIntoView = vi.fn()
    const onSelect = vi.fn()
    render(callbacks).container.ref.current = { querySelectorAll: () => [] }
    select(callbacks, 'file:src/a.txt')
    render(callbacks).container.onKeyDownCapture(keyEvent('c'))
    select(callbacks, 'dir:dest')
    render(callbacks).container.onKeyDownCapture(keyEvent('v'))
    await Promise.resolve()
    const completed = render(callbacks, { onSelect })
    expect(completed.tree.selectedKeys).toEqual(['file:dest/nested/a copy.txt'])
    expect(completed.tree.expandedKeys).toEqual(expect.arrayContaining(['dir:dest', 'dir:dest/nested']))
    completed.container.ref.current = { querySelectorAll: () => [{
      dataset: { ftKey: 'file:dest/nested/a copy.txt' }, closest: () => ({ scrollIntoView })
    }] }
    const refreshed = render(callbacks, { treeData: [...treeData, { key: 'dir:other', title: 'other', children: [] }], onSelect })
    expect(refreshed.tree.selectedKeys).toEqual(['file:dest/nested/a copy.txt'])
    expect(refreshed.tree.expandedKeys).toEqual(expect.arrayContaining(['dir:dest', 'dir:dest/nested']))
    expect(scrollIntoView).toHaveBeenCalledExactlyOnceWith({ block: 'nearest' })
    expect(onSelect).not.toHaveBeenCalled()
  })

  it('selects folders as folders without expanding the copied subtree', async () => {
    const callbacks = actions()
    select(callbacks, 'dir:src')
    render(callbacks).container.onKeyDownCapture(keyEvent('c'))
    select(callbacks, 'dir:dest')
    render(callbacks).container.onKeyDownCapture(keyEvent('v'))
    await Promise.resolve()
    const completed = render(callbacks).tree
    expect(completed.selectedKeys).toEqual(['dir:dest/src'])
    expect(completed.expandedKeys).toContain('dir:dest')
    expect(completed.expandedKeys).not.toContain('dir:dest/src')
  })

  it('selects only successful batch moves and keeps them when the open file is remapped', async () => {
    const callbacks = actions()
    callbacks.onMoveMany = vi.fn(async () => [{ src: 'src/a.txt', dest: 'dest/a.txt' }])
    select(callbacks, 'file:src/a.txt')
    select(callbacks, 'file:src/b.txt', true)
    startDrag(callbacks, 'file:src/a.txt')
    render(callbacks).container.onPointerUpCapture(dragEvent('dir:dest'))
    await Promise.resolve()
    expect(callbacks.onMoveMany).toHaveBeenCalledExactlyOnceWith([
      { src: 'src/a.txt', dest: 'dest/a.txt' }, { src: 'src/b.txt', dest: 'dest/b.txt' }
    ])
    expect(render(callbacks, { selectedKey: 'file:dest/a.txt' }).tree.selectedKeys).toEqual(['file:dest/a.txt'])
  })

  it('preserves a completed multi-selection when an open child of a moved folder is remapped', async () => {
    const callbacks = actions()
    select(callbacks, 'dir:src')
    select(callbacks, 'file:dest/c.txt', true)
    startDrag(callbacks, 'dir:src')
    render(callbacks).container.onPointerUpCapture(dragEvent('dir:other'))
    await Promise.resolve()
    expect(render(callbacks, { selectedKey: 'file:other/src/a.txt' }).tree.selectedKeys)
      .toEqual(['dir:other/src', 'file:other/c.txt'])
  })

  it('keeps the existing selection when every operation fails', async () => {
    const callbacks = actions()
    callbacks.onPaste = vi.fn(async () => [])
    callbacks.onMove = vi.fn(async () => [])
    select(callbacks, 'file:src/a.txt')
    render(callbacks).container.onKeyDownCapture(keyEvent('c'))
    select(callbacks, 'dir:dest')
    render(callbacks).container.onKeyDownCapture(keyEvent('v'))
    await Promise.resolve()
    expect(render(callbacks).tree.selectedKeys).toEqual(['dir:dest'])
    select(callbacks, 'file:src/a.txt')
    startDrag(callbacks, 'file:src/a.txt')
    render(callbacks).container.onPointerUpCapture(dragEvent('dir:dest'))
    await Promise.resolve()
    expect(render(callbacks).tree.selectedKeys).toEqual(['file:src/a.txt'])
  })
})
