import { createElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeAll, expect, it, vi } from 'vitest'
import { createMemoryRouter, UNSAFE_DataRouterContext } from 'react-router'
import type { Composer } from '~/components/common/Composer'
import type { ProjectOverviewView as Overview } from '~/components/project/ProjectOverviewView'
import { api } from '~/lib/api'
import { readComposerDraft, saveComposerDraft } from '~/lib/composerDraft'
import en from '~/lib/locales/en.json'

const ui = vi.hoisted(() => ({ navigate: vi.fn(), error: vi.fn(),
  composer: undefined as Parameters<typeof Composer>[0] | undefined }))
vi.mock('react-router', async (original) => ({ ...await original<typeof import('react-router')>(),
  useNavigate: () => ui.navigate,
  useRouteLoaderData: () => undefined,
  useSearchParams: () => [new URLSearchParams(), vi.fn()] }))
vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: en }) }))
vi.mock('antd', () => ({ App: { useApp: () => ({ message: { error: ui.error } }) },
  Typography: { Title: ({ children }: { children: ReactNode }) => children },
  Tooltip: ({ children }: { children: ReactNode }) => children,
  Button: () => null, Drawer: () => null, Dropdown: () => null, Popconfirm: () => null,
  Skeleton: () => null, Space: () => null, Table: () => null, Tabs: () => null }))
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
