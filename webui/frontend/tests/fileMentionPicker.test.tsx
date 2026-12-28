import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { ReactElement } from 'react'
import en from '~/lib/locales/en.json'

const state = vi.hoisted(() => ({ query: null as string | null, values: [] as any[], cursor: 0 }))
vi.mock('react', async importOriginal => ({
  ...await importOriginal<typeof import('react')>(),
  useState: (initial: unknown) => {
    const index = state.cursor++
    if (!(index in state.values)) state.values[index] = initial
    return [state.values[index], (next: any) => {
      state.values[index] = typeof next === 'function' ? next(state.values[index]) : next
    }]
  },
  useRef: (initial: unknown) => { const index = state.cursor++; return state.values[index] ??= { current: initial } },
  useMemo: (factory: () => unknown) => factory(), useEffect: () => {}, useId: () => 'mentions'
}))
vi.mock('antd', () => ({ Dropdown: 'dropdown' }))
vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: en }) }))
vi.mock('~/assets/icons/folder.svg?react', () => ({ default: 'folder' }))
vi.mock('~/components/common/FileCard', () => ({ FileTypeIcon: 'file-icon' }))
vi.mock('~/lib/fileMentions', async importOriginal => ({
  ...await importOriginal<typeof import('~/lib/fileMentions')>(), mentionAtCursor: () => state.query,
  selectMentionAtCursor: (_editor: unknown, query: string) => state.query === query
}))
vi.mock('~/lib/resources', () => ({ useWorkspaceFiles: vi.fn(() => ({ items: [
  { project_id: 'one', path: 'docs/readme.md', kind: 'file', size: 2, updated_at: '' },
  { project_id: 'one', path: 'docs/deep/note.txt', kind: 'file', size: 2, updated_at: '' },
  { project_id: 'one', path: 'my docs/file.txt', kind: 'file', size: 2, updated_at: '' },
  { project_id: 'one', path: 'empty', kind: 'folder', size: 0, updated_at: '' }
], failed: false, refresh: vi.fn() })) }))
import { FileMentionPicker } from '~/components/common/FileMentionPicker'
import { useWorkspaceFiles } from '~/lib/resources'

const callbacks = () => ({ children: null, projectId: 'one' as string | null, disabled: false, atLimit: false,
  senderRef: { current: { inputElement: null, insert: vi.fn() } as any },
  onOpen: vi.fn(), onPickWorkspace: vi.fn(), onPickExternal: vi.fn()
})
function render(props = callbacks()) {
  state.cursor = 0
  const dropdown = FileMentionPicker(props) as ReactElement<any>
  return { dropdown: dropdown.props, wrapper: dropdown.props.children.props }
}
function rows(props: ReturnType<typeof callbacks>) {
  const panel = render(props).dropdown.popupRender() as ReactElement<any>
  const list = panel.props.children.find((child: ReactElement<any>) => child?.props?.role === 'listbox')
  return list.props.children as ReactElement<any>[]
}
function mouse() { return { preventDefault: vi.fn() } }
function key(name: string, extra = {}) {
  return { key: name, nativeEvent: { isComposing: false }, ctrlKey: false, metaKey: false,
    altKey: false, shiftKey: false, preventDefault: vi.fn(), stopPropagation: vi.fn(), ...extra }
}
function open(props: ReturnType<typeof callbacks>, query = '') {
  state.query = query
  render(props).wrapper.onInputCapture()
  return render(props)
}
beforeEach(() => { state.values = []; state.cursor = 0; state.query = null })

describe('@ file picker integration', () => {
  it('loads only the active project after a cursor trigger and closes the skill menu', () => {
    const props = callbacks()
    expect(render(props).dropdown.open).toBe(false)
    expect(useWorkspaceFiles).toHaveBeenLastCalledWith(null)
    expect(open(props).dropdown.open).toBe(true)
    expect(useWorkspaceFiles).toHaveBeenLastCalledWith('one')
    expect(props.onOpen).toHaveBeenCalledOnce()
  })
  it.each([['Enter', 'file'], ['Tab', 'file']])('selects an external %s action without submitting', (name, kind) => {
    const props = callbacks()
    const event = key(name)
    open(props).wrapper.onKeyDownCapture(event)
    expect(event.preventDefault).toHaveBeenCalledOnce()
    expect(event.stopPropagation).toHaveBeenCalledOnce()
    expect(props.senderRef.current.insert).toHaveBeenCalledExactlyOnceWith([{ type: 'text', value: '' }], 'cursor')
    expect(props.onPickExternal).toHaveBeenCalledExactlyOnceWith(kind)
    expect(render(props).dropdown.open).toBe(false)
  })
  it('selects external folders using arrow navigation', () => {
    const props = callbacks()
    open(props).wrapper.onKeyDownCapture(key('ArrowDown'))
    render(props).wrapper.onKeyDownCapture(key('Enter'))
    expect(props.onPickExternal).toHaveBeenCalledExactlyOnceWith('folder')
  })
  it('selects a filtered workspace file without using the external picker', () => {
    const props = callbacks()
    open(props, 'read').wrapper.onKeyDownCapture(key('Enter'))
    expect(props.onPickWorkspace).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ path: 'docs/readme.md' }))
    expect(props.onPickExternal).not.toHaveBeenCalled()
    expect(props.senderRef.current.insert).toHaveBeenCalledExactlyOnceWith([{ type: 'text', value: '' }], 'cursor')
  })
  it('wraps keyboard selection and references empty directories', () => {
    const props = callbacks()
    open(props, 'empty').wrapper.onKeyDownCapture(key('ArrowUp'))
    render(props).wrapper.onKeyDownCapture(key('Tab'))
    expect(props.onPickWorkspace).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ path: 'empty', kind: 'folder' }))
  })
  it('selects folders with Enter rather than entering them', () => {
    const props = callbacks()
    open(props, 'docs').wrapper.onKeyDownCapture(key('Enter'))
    expect(props.onPickWorkspace).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ path: 'docs', kind: 'folder' }))
    expect(props.senderRef.current.insert).toHaveBeenCalledExactlyOnceWith([{ type: 'text', value: '' }], 'cursor')
    expect(render(props).dropdown.open).toBe(false)
  })
  it('goes to the parent with ArrowLeft without selecting a folder', () => {
    const props = callbacks()
    open(props, 'docs/deep/')
    const event = key('ArrowLeft')
    render(props).wrapper.onKeyDownCapture(event)
    state.query = ''
    expect(rows(props).map(row => row.props.children[0].props.title)).toEqual(['docs/deep', 'docs/readme.md'])
    expect(event.preventDefault).toHaveBeenCalledOnce()
    expect(event.stopPropagation).toHaveBeenCalledOnce()
    expect(props.onPickWorkspace).not.toHaveBeenCalled()
  })
  it('keeps horizontal navigation inside the picker at root or on a file', () => {
    const props = callbacks()
    for (const name of ['ArrowLeft', 'ArrowRight']) {
      const event = key(name)
      open(props, 'read').wrapper.onKeyDownCapture(event)
      expect(event.preventDefault).toHaveBeenCalledOnce()
      expect(event.stopPropagation).toHaveBeenCalledOnce()
    }
    expect(props.senderRef.current.insert).not.toHaveBeenCalled()
    expect(props.onPickWorkspace).not.toHaveBeenCalled()
  })
  it('shows only immediate workspace children, with names and separate parent paths', () => {
    const props = callbacks()
    open(props)
    const rootRows = rows(props)
    expect(rootRows.map(row => row.props.children[0].props.title)).toEqual([
      en.home.selectFile, en.home.selectFolder, 'docs', 'empty', 'my docs'
    ])
    expect(rootRows.filter(row => row.props.className.includes('before:border-t'))).toEqual([rootRows[2]])
    open(props, 'read')
    const results = rows(props)
    expect(results).toHaveLength(1)
    expect(results[0].props.className).not.toContain('before:border-t')
    expect(results[0].props.children[0].props.children[1].props.children).toBe('readme.md')
    expect(results[0].props.children[0].props.children[2].props.children).toBe('docs')
  })
  it('enters folders with ArrowRight and then picks files without uploading', () => {
    const props = callbacks()
    open(props, 'docs').wrapper.onKeyDownCapture(key('ArrowRight'))
    expect(props.senderRef.current.insert).toHaveBeenCalledExactlyOnceWith([{ type: 'text', value: '@' }], 'cursor')
    expect(props.onPickWorkspace).not.toHaveBeenCalled()
    state.query = ''
    expect(rows(props).map(row => row.props.children[0].props.title)).toEqual(['docs/deep', 'docs/readme.md'])
    render(props).wrapper.onKeyDownCapture(key('ArrowDown'))
    render(props).wrapper.onKeyDownCapture(key('Enter'))
    expect(props.onPickWorkspace).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ path: 'docs/readme.md' }))
    expect(props.onPickExternal).not.toHaveBeenCalled()
  })
  it('enters a folder by mouse while its Add action attaches the folder', () => {
    const props = callbacks()
    open(props, 'docs')
    rows(props)[0].props.children[0].props.onMouseDown(mouse())
    expect(props.onPickWorkspace).not.toHaveBeenCalled()
    state.query = ''
    rows(props)[0].props.children[1].props.onMouseDown(mouse())
    expect(props.onPickWorkspace).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ path: 'docs/deep', kind: 'folder' }))
  })
  it('supports empty directories and going back without reopening external choices in search', () => {
    const props = callbacks()
    open(props, 'empty').wrapper.onKeyDownCapture(key('ArrowRight'))
    state.query = ''
    expect(rows(props)).toHaveLength(0)
    for (const name of ['ArrowDown', 'ArrowUp', 'Enter', 'Tab']) render(props).wrapper.onKeyDownCapture(key(name))
    expect(props.senderRef.current.insert).toHaveBeenCalledTimes(1)
    const panel = render(props).dropdown.popupRender() as ReactElement<any>
    panel.props.children[0].props.children[0].props.onMouseDown(mouse())
    expect(rows(props).map(row => row.props.children[0].props.title)).toContain(en.home.selectFile)
    open(props, 'not-found')
    expect(rows(props)).toHaveLength(0)
  })
  it('supports typed paths and filename-only search within the browsed directory', () => {
    const props = callbacks()
    open(props, 'docs/')
    expect(rows(props).map(row => row.props.children[0].props.title)).toEqual(['docs/deep', 'docs/readme.md'])
    open(props, 'docs/read')
    expect(rows(props).map(row => row.props.children[0].props.title)).toEqual(['docs/readme.md'])
    open(props, 'docs/docs')
    expect(rows(props)).toHaveLength(0)
  })
  it('browses folders with spaces without inserting an invalid input token', () => {
    const props = callbacks()
    open(props, 'my').wrapper.onKeyDownCapture(key('ArrowRight'))
    state.query = ''
    expect(rows(props).map(row => row.props.children[0].props.title)).toEqual(['my docs/file.txt'])
    expect(props.senderRef.current.insert).toHaveBeenCalledExactlyOnceWith([{ type: 'text', value: '@' }], 'cursor')
  })
  it('cancels with Escape without changing input and does not immediately reopen on selectionchange', () => {
    const props = callbacks()
    open(props).wrapper.onKeyDownCapture(key('Escape'))
    render(props).wrapper.onClick()
    expect(render(props).dropdown.open).toBe(false)
    expect(props.senderRef.current.insert).not.toHaveBeenCalled()
    expect(open(props).dropdown.open).toBe(true)
  })
  it('keeps IME and modified keyboard operations untouched', () => {
    const props = callbacks()
    for (const extra of [{ nativeEvent: { isComposing: true } }, { shiftKey: true }, { ctrlKey: true }, { metaKey: true }]) {
      const event = key('Enter', extra)
      open(props).wrapper.onKeyDownCapture(event)
      expect(event.preventDefault).not.toHaveBeenCalled()
    }
    expect(props.senderRef.current.insert).not.toHaveBeenCalled()
    open(props).wrapper.onCompositionStartCapture()
    expect(render(props).dropdown.open).toBe(false)
  })
  it.each([{ atLimit: true }, { projectId: null }])('does not attach or clear the trigger when unavailable %j', extra => {
    const props = { ...callbacks(), ...extra }
    open(props).wrapper.onKeyDownCapture(key('Enter'))
    expect(props.senderRef.current.insert).not.toHaveBeenCalled()
    expect(props.onPickExternal).not.toHaveBeenCalled()
  })
  it('closes when the caret leaves the trigger or focus leaves the composer', () => {
    const props = callbacks()
    open(props)
    state.query = null
    render(props).wrapper.onClick()
    expect(render(props).dropdown.open).toBe(false)
    open(props).wrapper.onBlurCapture({ currentTarget: { contains: () => false }, relatedTarget: null })
    expect(render(props).dropdown.open).toBe(false)
  })
  it('does not replace a stale query when the cursor moved before selection', () => {
    const props = callbacks()
    open(props, 'docs')
    state.query = 'other'
    render(props).wrapper.onKeyDownCapture(key('Enter'))
    expect(props.senderRef.current.insert).not.toHaveBeenCalled()
    expect(render(props).dropdown.open).toBe(false)
  })
  it('does not show the picker when the composer is disabled', () => {
    const props = { ...callbacks(), disabled: true }
    expect(open(props).dropdown.open).toBe(false)
    expect(props.onOpen).not.toHaveBeenCalled()
  })
})
