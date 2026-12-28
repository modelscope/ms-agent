import { createElement, isValidElement, type ReactElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeAll, beforeEach, expect, it, vi } from 'vitest'
import { Button, Checkbox, Dropdown, Input, Modal, Popconfirm } from 'antd'
import type { Session } from '~/lib/types'
import { MsaButton } from '~/components/common/MsaButton'
import { createMemoryRouter, UNSAFE_DataRouterContext } from 'react-router'
import type { Composer } from '~/components/common/Composer'
import type { ProjectOverviewView as Overview } from '~/components/project/ProjectOverviewView'
import { api } from '~/lib/api'
import * as download from '~/lib/download'
import { readComposerDraft, saveComposerDraft } from '~/lib/composerDraft'
import en from '~/lib/locales/en.json'

const ui = vi.hoisted(() => ({ navigate: vi.fn(), error: vi.fn(), success: vi.fn(), revalidate: vi.fn(),
  composer: undefined as Parameters<typeof Composer>[0] | undefined,
  recent: undefined as ReactElement<any> | undefined,
  hooks: false, values: [] as unknown[], cursor: 0 }))
vi.mock('react', async original => {
  const actual = await original<typeof import('react')>()
  return { ...actual,
    useState: (initial: unknown) => {
      if (!ui.hooks) return actual.useState(initial)
      const index = ui.cursor++
      if (!(index in ui.values)) ui.values[index] = typeof initial === 'function' ? initial() : initial
      return [ui.values[index], (next: unknown) => {
        ui.values[index] = typeof next === 'function' ? next(ui.values[index]) : next
      }]
    },
    useRef: (initial: unknown) => {
      if (!ui.hooks) return actual.useRef(initial)
      const index = ui.cursor++
      return ui.values[index] ??= { current: initial }
    }
  }
})
vi.mock('react-router', async (original) => ({ ...await original<typeof import('react-router')>(),
  useNavigate: () => ui.navigate,
  useRevalidator: () => ({ revalidate: ui.revalidate }),
  useRouteLoaderData: () => undefined,
  useSearchParams: () => [new URLSearchParams(), vi.fn()] }))
vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: en }) }))
vi.mock('antd', () => ({ App: { useApp: () => ({ message: { error: ui.error, success: ui.success } }) },
  Typography: { Title: ({ children }: { children: ReactNode }) => children },
  Tooltip: ({ children }: { children: ReactNode }) => children,
  Button: () => null, Checkbox: () => null, Input: () => null, Modal: () => null,
  Drawer: () => null, Dropdown: () => null, Popconfirm: () => null,
  Skeleton: () => null, Space: () => null, Table: () => null,
  Tabs: ({ items }: { items: { key: string; children: ReactElement }[] }) => {
    ui.recent = items.find(item => item.key === 'recent')?.children
    return null
  } }))
beforeEach(() => {
  vi.restoreAllMocks()
  ui.navigate.mockReset(); ui.error.mockReset(); ui.success.mockReset(); ui.revalidate.mockReset()
  ui.hooks = false; ui.values = []; ui.cursor = 0; ui.recent = undefined
})
vi.mock('~/components/common/Composer', () => ({ Composer: (props: Parameters<typeof Composer>[0]) => {
  ui.composer = props
  return null
} }))

vi.mock('~/components/chat/ChatView', () => ({ ChatView: () => null }))

let ProjectOverviewView: typeof Overview
let newChat: typeof import('~/routes/project-new-session')
beforeAll(async () => {
  for (const [path, names] of Object.entries({
    'common/IconButton': ['IconButton'], 'common/FileCard': ['FileTypeIcon'],
    'common/EmptyState': ['EmptyState', 'EmptyStateAction'], 'common/RailDrawer': ['RailDrawer'],
    'common/DeferredSkeleton': ['DeferredSkeleton'], 'session/SessionRightRail': ['SessionRightRail'],
    'project/McpTabPanel': ['McpTabPanel'], 'project/SkillTabPanel': ['SkillTabPanel'],
    'project/ProjectWidgetRail': ['ProjectWidgetRail']
  })) vi.doMock(`~/components/${path}`, () => Object.fromEntries(names.map(name => [name, () => null])))
  ;({ ProjectOverviewView } = await import('~/components/project/ProjectOverviewView'))
  const routeModulePath = '~/routes/project-new-session?framework'
  newChat = await import(routeModulePath)
})

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(accept => { resolve = accept })
  return { promise, resolve }
}
function render(projectId: string, router = { state: { navigation: { state: 'idle' }, location: { pathname: '/projects/' + projectId + '/new' } } } as ReturnType<typeof createMemoryRouter>) {
  renderToStaticMarkup(createElement(UNSAFE_DataRouterContext.Provider, {
    value: { router } as NonNullable<React.ContextType<typeof UNSAFE_DataRouterContext>>,
    children: createElement(ProjectOverviewView, {
      project: { id: projectId, name: projectId } as Parameters<typeof Overview>[0]['project'], sessions: []
    })
  }))
  return ui.composer!
}
function load(projectId: string, serverLoader = vi.fn()) {
  return newChat.clientLoader({ params: { projectId }, serverLoader } as unknown as
    Parameters<typeof newChat.clientLoader>[0])
}

it('enters new chat before any admission or server loader and preserves consecutive inputs and draft', async () => {
  const navigation = deferred<void>()
  const submit = vi.spyOn(api, 'submitInput').mockReturnValue(new Promise(() => {}))
  ui.navigate.mockReturnValue(navigation.promise)
  const composer = render('immediate')
  const files = [{ name: 'note.txt', path: 'docs/note.txt', reference: true }]
  const segments = [{ type: 'text' as const, text: 'hello' }, { type: 'skill' as const, id: 'writer', name: 'Writer' }]
  const draft = { text: 'newer draft', slots: [], skills: [], files: [] }
  saveComposerDraft('new-chat', { ...draft, text: 'home' })
  saveComposerDraft(composer.draftKey!, draft)
  const sending = composer.onSubmit('hello', files, segments, 'model', 'high', 'queue')
  const followup = composer.onSubmit('followup')
  expect(ui.navigate).toHaveBeenCalledExactlyOnceWith('/projects/immediate/new')
  expect(submit).not.toHaveBeenCalled()
  const serverLoader = vi.fn(() => new Promise<Awaited<ReturnType<typeof newChat.loader>>>(() => {}))
  const loading = load('immediate', serverLoader)
  expect(serverLoader).not.toHaveBeenCalled()
  const data = await loading
  expect(data.inputs).toEqual([
    { project_id: 'immediate', model_id: 'model', reasoning_effort: 'high', delivery: 'queue',
      message: { role: 'user', content: segments, files } },
    { project_id: 'immediate', message: { role: 'user', content: 'followup' } }
  ])
  expect(readComposerDraft('new-chat')?.text).toBe('home')
  expect(readComposerDraft(composer.draftKey!)).toEqual(draft)
  navigation.resolve()
  await Promise.all([sending, followup])
  await load('immediate', serverLoader.mockResolvedValue({ project: data.project, inputs: [] }))
  expect(serverLoader).toHaveBeenCalledOnce()
})

it('keeps handed-off inputs when revalidation interrupts navigation', async () => {
  const gate = deferred<void>()
  let navigating = false
  const serverLoader = vi.fn().mockResolvedValue({ project: { id: 'race' }, inputs: [] })
  const clientLoader = vi.fn(async () => {
    if (clientLoader.mock.calls.length === 2) await gate.promise
    return load('race', serverLoader)
  })
  const router = createMemoryRouter([{ path: '/', loader: async ({ request }) => {
    if (navigating) await new Promise<void>(resolve => {
      request.signal.addEventListener('abort', () => resolve(), { once: true })
      void gate.promise.then(resolve)
    })
    return null
  }, children: [{ path: 'projects/:projectId' }, { id: 'new', path: 'projects/:projectId/new', loader: clientLoader }] }],
  { initialEntries: ['/projects/race'] })
  try {
    await vi.waitFor(() => expect(router.state.initialized).toBe(true))
    navigating = true
    ui.navigate.mockImplementation(path => router.navigate(path))
    const sending = render('race', router).onSubmit('hello')
    await vi.waitFor(() => expect(clientLoader).toHaveBeenCalledOnce())
    const refresh = router.revalidate()
    await vi.waitFor(() => expect(clientLoader).toHaveBeenCalledTimes(2))
    await sending
    gate.resolve()
    await Promise.all([sending, refresh])
    expect(router.state.loaderData.new.inputs).toEqual([
      expect.objectContaining({ project_id: 'race', message: { role: 'user', content: 'hello' } })
    ])
    expect(serverLoader).not.toHaveBeenCalled()
  } finally { gate.resolve(); router.dispose() }
})

it('restores an interrupted handoff to its project and allows another send', async () => {
  const navigation = deferred<void>()
  ui.navigate.mockReturnValue(navigation.promise)
  const router = createMemoryRouter([{ path: '/projects/abandoned' }], {
    initialEntries: ['/projects/abandoned?tab=workspace']
  })
  const composer = render('abandoned', router)
  const sending = composer.onSubmit('hello')
  const serverLoader = vi.fn().mockResolvedValue({ project: { id: 'other' }, inputs: [] })
  await load('other', serverLoader)
  expect(serverLoader).toHaveBeenCalledOnce()
  navigation.resolve()
  await sending
  await load('abandoned', serverLoader)
  expect(serverLoader).toHaveBeenCalledTimes(2)
  expect(readComposerDraft(composer.draftKey!)?.text).toBe('hello')
  await composer.onSubmit('again')
  expect(ui.navigate).toHaveBeenCalledTimes(2)
  router.dispose()
})

const chats = [
  { id: 'alpha', title: 'Alpha', preview: 'first note' },
  { id: 'beta', title: 'Beta', preview: 'second note' }
].map(s => ({ ...s, project_id: 'manage', updated_at: '2026-12-25T12:00:00Z' } as Session))
function elements(node: ReactNode): ReactElement<any>[] {
  if (Array.isArray(node)) return node.flatMap(elements)
  if (!isValidElement<{ children?: ReactNode }>(node)) return []
  return [node, ...elements(node.props.children)]
}
function recent(sessions = chats) {
  if (!ui.recent) render('manage')
  ui.hooks = true
  ui.cursor = 0
  try { return elements((ui.recent!.type as (props: { sessions: Session[] }) => ReactNode)({ ...ui.recent!.props, sessions })) }
  finally { ui.hooks = false }
}
function selectChats() {
  recent().find(e => e.type === MsaButton && e.props.children === en.projectDetail.selectChats)!.props.onClick()
}
function batch() { return recent().find(e => e.type === Popconfirm && 'open' in e.props)! }
function chatMenu() {
  return recent().find(e => e.type === Dropdown && e.props.children.props['aria-label'] === `${en.resources.more} · Alpha`)!.props.menu.items
}

it('searches previews case-insensitively and selects only current results without deleting on cancel', () => {
  const remove = vi.spyOn(api, 'deleteSession')
  recent().find(e => e.type === Input)!.props.onChange({ target: { value: ' FIRST ' } })
  expect(recent().filter(e => e.props.to).map(e => e.props.to)).toEqual(['/projects/manage/sessions/alpha'])
  selectChats()
  recent().find(e => e.type === Checkbox && e.props.children === en.projectDetail.selectVisibleChats)!.props.onChange()
  expect(recent().find(e => e.props.role === 'status')!.props.children).toBe('1 selected')
  batch().props.onOpenChange(true)
  expect(batch().props.title).toContain('1 selected chats')
  batch().props.onOpenChange(false)
  expect(remove).not.toHaveBeenCalled()
  expect(ui.navigate).not.toHaveBeenCalled()
  recent().find(e => e.type === Input)!.props.onChange({ target: { value: '' } })
  expect(recent().find(e => e.type === Checkbox && e.props.children === en.projectDetail.selectVisibleChats)!.props.indeterminate).toBe(true)
})

it('returns to normal chat navigation after a successful batch deletion', async () => {
  selectChats()
  recent().find(e => e.type === Checkbox && e.props['aria-label'] === 'Alpha')!.props.onChange()
  const remove = vi.spyOn(api, 'deleteSession').mockResolvedValue(undefined)
  batch().props.onOpenChange(true)
  await batch().props.onConfirm()
  const nodes = recent()
  expect(remove).toHaveBeenCalledExactlyOnceWith('alpha', { silent: true })
  expect(nodes.filter(e => e.type === Checkbox)).toHaveLength(0)
  expect(nodes.filter(e => e.props.to).map(e => e.props.to)).toEqual(['/projects/manage/sessions/beta'])
  expect(nodes.find(e => e.type === MsaButton)!.props.children).toBe(en.projectDetail.selectChats)
})

it('retains failed deletions for retry, removes only successes and prevents duplicate submissions', async () => {
  selectChats()
  recent().find(e => e.type === Checkbox && e.props.children === en.projectDetail.selectVisibleChats)!.props.onChange()
  const first = deferred<void>()
  const remove = vi.spyOn(api, 'deleteSession').mockImplementation(id => id === 'alpha' ? first.promise : Promise.reject(new Error('unavailable')))
  batch().props.onOpenChange(true)
  const deleting = batch().props.onConfirm()
  await batch().props.onConfirm()
  expect(remove).toHaveBeenCalledTimes(1)
  first.resolve()
  await deleting
  expect(remove.mock.calls.map(args => args[0])).toEqual(['alpha', 'beta'])
  const rows = recent().filter(e => e.type === Checkbox && e.props['aria-label'])
  expect(rows.map(e => [e.props['aria-label'], e.props.checked])).toEqual([['Beta', true]])
  expect(ui.success).toHaveBeenCalledWith('Deleted 1 chats')
  expect(ui.error).toHaveBeenCalledWith(en.projectDetail.chatsDeleteFailed.replace('{count}', '1'))
  expect(ui.revalidate).toHaveBeenCalledOnce()
  expect(ui.navigate).not.toHaveBeenCalled()
})

it('aligns the more menu with sidebar exports and requires confirmation before deletion', async () => {
  const items = chatMenu()
  expect(items.map((item: { key: string }) => item.key)).toEqual(['rename', 'export', 'delete'])
  const exporting = vi.spyOn(download, 'downloadSessionExport').mockResolvedValue(undefined)
  await items[1].children[1].children[2].onClick()
  expect(exporting).toHaveBeenCalledWith(chats[0], 'html', 'user-only')
  const remove = vi.spyOn(api, 'deleteSession')
  items[2].onClick()
  expect(batch().props.open).toBe(true)
  expect(batch().props.title).toContain('Alpha')
  expect(batch().props.trigger).toEqual([])
  batch().props.onOpenChange(false)
  expect(remove).not.toHaveBeenCalled()
  expect(ui.navigate).not.toHaveBeenCalled()
})

it('keeps a rename draft after failure and trims the successful retry', async () => {
  chatMenu().find((item: { key: string }) => item.key === 'rename').onClick()
  recent().find(e => e.type === Input && e.props['aria-label'] === 'Rename')!.props.onChange({ target: { value: ' Renamed ' } })
  const update = vi.spyOn(api, 'updateSession').mockRejectedValueOnce(new Error('unavailable')).mockResolvedValueOnce(chats[0])
  await recent().find(e => e.type === Modal)!.props.onOk()
  expect(recent().find(e => e.type === Modal)!.props.open).toBe(true)
  expect(recent().find(e => e.type === Input && e.props['aria-label'] === 'Rename')!.props.value).toBe(' Renamed ')
  await recent().find(e => e.type === Modal)!.props.onOk()
  expect(update).toHaveBeenLastCalledWith('alpha', { title: 'Renamed' })
  expect(recent().find(e => e.type === Modal)!.props.open).toBe(false)
  expect(ui.revalidate).toHaveBeenCalledOnce()
})

it('unlocks recent chats when a refresh removes the row awaiting confirmation', () => {
  chatMenu().find((item: { key: string }) => item.key === 'delete').onClick()
  recent([chats[1]])
  expect(recent([chats[1]]).find(e => e.type === Input)!.props.disabled).toBe(false)
})

it('does not submit selections whose sessions disappeared during an external refresh', () => {
  selectChats()
  recent().find(e => e.type === Checkbox && e.props['aria-label'] === 'Alpha')!.props.onChange()
  batch().props.onOpenChange(true)
  const refreshed = recent([chats[1]])
  expect(batch().props.open).toBe(false)
  expect(refreshed.find(e => e.props.role === 'status')!.props.children).toBe('0 selected')
  expect(refreshed.find(e => e.type === Button && e.props.children === en.projectDetail.deleteSelectedChats)!.props.disabled).toBe(true)
})
