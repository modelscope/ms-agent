import { createMemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { ApiError, isNetworkError } from '~/lib/api'
import { clientLoader as loadApp } from '~/layouts/app'
import { clientLoader as loadSession, meta } from '~/routes/project-session'
import { dictFor } from '~/lib/i18n'
import { createInitializedRevalidator } from '~/lib/serverEvents'

vi.mock('~/components/layout/Sidebar', () => ({ Sidebar: () => null }))
vi.mock('~/components/common/IconButton', () => ({ IconButton: () => null }))
vi.mock('~/assets/icons/sidebar-toggle.svg?react', () => ({ default: () => null }))
vi.mock('~/components/chat/ChatView', () => ({ ChatView: () => null }))

it.each(['zh', 'en'])('localizes untitled conversations without replacing real titles in %s', lang => {
  const t = dictFor(lang)
  for (const title of ['', 'Session 4d673e', '太阳系八大行星特点简介', 'Session notes', 'Session 4d673e (2)']) {
    expect(meta({
      matches: [{ id: 'root', loaderData: { initialLang: lang } }],
      loaderData: { session: { id: '4d673eabcdef', title }, project: { name: 'Project' } }
    } as unknown as Parameters<typeof meta>[0])).toEqual([
      { title: `${!title || title === 'Session 4d673e' ? t.pageTitle.session : title} · Project · ${t.brand}` }
    ])
  }
})

const path = '/projects/one/sessions/first'
const sessionData = {
  project: { id: 'one', name: 'One' }, sessionId: 'first',
  messages: [{ role: 'assistant', content: 'partial output' }], running: true
} as Awaited<ReturnType<Parameters<typeof loadSession>[0]['serverLoader']>>
const appData = { projects: [sessionData.project], sessions: [], fetchedAt: 1,
  providers: [], models: [], globalMcps: [], globalSkills: [], agentSettings: {
    default_provider_id: null, default_model_id: null, default_memory_enabled: false,
    default_memory_backend: 'file', memory_llm_provider_id: null, memory_llm_model: null,
    memory_embed_mode: 'local', memory_embed_provider_id: null, memory_embed_model: null,
    memory_recall_top_k: null, global_mcp_auto_attach: false, global_skill_auto_attach: false
  }, searchSettings: { enabled: false, provider: '', has_key: false } } as
  Awaited<ReturnType<Parameters<typeof loadApp>[0]['serverLoader']>>

function sessionArgs(serverLoader: Parameters<typeof loadSession>[0]['serverLoader'], projectId = 'one', sessionId = 'first') {
  return { request: new Request(`http://localhost/projects/${projectId}/sessions/${sessionId}`),
    params: { projectId, sessionId }, serverLoader } as Parameters<typeof loadSession>[0]
}

it.each([false, true])('defers startup refresh and cancels it on disposal: %s', async disposed => {
  let release!: () => void
  const hydration = new Promise<void>(resolve => { release = resolve })
  const reads: AbortSignal[] = []
  const loader = Object.assign(async ({ request }: { request: Request }) => {
    reads.push(request.signal)
    if (reads.length === 1) await hydration
    return { ...appData, fetchedAt: reads.length }
  }, { hydrate: true })
  const router = createMemoryRouter([{
    id: 'app', path: '/', loader, children: [{ id: 'project', path: 'projects/:projectId',
      loader: () => ({ name: 'One' }) }]
  }], { initialEntries: ['/projects/one'], hydrationData: {
    loaderData: { app: appData, project: { name: 'One' } }
  } })
  const refresh = createInitializedRevalidator(router)
  try {
    await vi.waitFor(() => expect(reads).toHaveLength(1))
    expect(router.state.initialized).toBe(false)
    expect(router.state.navigation.state).toBe('idle')
    refresh.revalidate()
    refresh.revalidate()
    expect(reads[0].aborted).toBe(false)
    if (disposed) refresh.dispose()
    release()
    await vi.waitFor(() => expect(router.state.initialized).toBe(true))
    await vi.waitFor(() => expect(router.state.loaderData.app.fetchedAt).toBe(disposed ? 1 : 2))
    expect(reads).toHaveLength(disposed ? 1 : 2)
    expect(router.state.errors).toBeNull()
    if (!disposed) {
      refresh.revalidate()
      await vi.waitFor(() => expect(router.state.loaderData.app.fetchedAt).toBe(3))
    }
  } finally {
    release()
    refresh.dispose()
    router.dispose()
  }
})

it.each(['refresh', 'navigation'])('queues concurrent refresh without aborting %s', async operation => {
  let release!: () => void
  const pendingLoad = new Promise<void>(resolve => { release = resolve })
  const reads: AbortSignal[] = []
  const loader = async ({ request }: { request: Request }) => {
    reads.push(request.signal)
    if (reads.length === 2) await pendingLoad
    return reads.length
  }
  const router = createMemoryRouter([{ id: 'app', path: '/', loader },
    { id: 'other', path: '/other', loader }])
  const refresh = createInitializedRevalidator(router)
  try {
    await vi.waitFor(() => expect(router.state.initialized).toBe(true))
    const active = operation === 'refresh' ? router.revalidate() : router.navigate('/other')
    await vi.waitFor(() => expect(reads).toHaveLength(2))
    refresh.revalidate()
    refresh.revalidate()
    expect(reads[1].aborted).toBe(false)
    expect(reads).toHaveLength(2)
    release()
    await active
    const route = operation === 'refresh' ? 'app' : 'other'
    await vi.waitFor(() => expect(router.state.loaderData[route]).toBe(3))
    expect(reads).toHaveLength(3)
    expect(router.state.errors).toBeNull()
  } finally {
    release()
    refresh.dispose()
    router.dispose()
  }
})

describe('offline route refresh', () => {
  it('keeps both routes readable on failed refresh and accepts the next successful refresh', async () => {
    let offline = false
    let stamp = 1
    const router = createMemoryRouter([{
      id: 'app', path: '/', loader: args => loadApp({ ...args, serverLoader: async () => {
        if (offline) throw new TypeError('Failed to fetch')
        return { ...appData, fetchedAt: stamp }
      } }), children: [{ id: 'session', path: 'projects/:projectId/sessions/:sessionId',
        loader: args => loadSession({ ...sessionArgs(async () => {
          if (offline) throw new TypeError('Failed to fetch')
          return sessionData
        }, args.params.projectId!, args.params.sessionId!), request: args.request }) }]
    }], { initialEntries: [path] })
    try {
      await vi.waitFor(() => expect(router.state.initialized).toBe(true))
      const initial = router.state.loaderData
      offline = true
      await router.revalidate()
      expect(router.state.errors).toBeNull()
      expect(router.state.loaderData.app).toBe(initial.app)
      expect(router.state.loaderData.session).toBe(initial.session)
      expect(router.state.loaderData.session.messages[0].content).toBe('partial output')
      offline = false
      stamp++
      await router.revalidate()
      expect(router.state.errors).toBeNull()
      expect(router.state.loaderData.app.fetchedAt).toBe(2)
    } finally { router.dispose() }
  })

  it.each([['one', 'other'], ['other', 'first']])('never substitutes another conversation for %s/%s', async (project, session) => {
    await loadSession(sessionArgs(async () => sessionData))
    const error = new TypeError('Failed to fetch')
    await expect(loadSession(sessionArgs(async () => { throw error }, project, session))).rejects.toBe(error)
  })

  it.each([new Response('Not found', { status: 404 }), new TypeError('Invalid application state')])('does not hide HTTP errors or application errors', async error => {
    await loadSession(sessionArgs(async () => sessionData))
    await expect(loadSession(sessionArgs(async () => { throw error }))).rejects.toBe(error)
    const args = { request: new Request('http://localhost/'), serverLoader: async () => appData } as Parameters<typeof loadApp>[0]
    await loadApp(args)
    await expect(loadApp({ ...args, serverLoader: async () => { throw error } })).rejects.toBe(error)
  })

  it('does not let an aborted load replace the active conversation snapshot', async () => {
    await loadSession(sessionArgs(async () => sessionData))
    const controller = new AbortController()
    const args = sessionArgs(async () => ({ ...sessionData, messages: [] }))
    args.request = new Request(args.request, { signal: controller.signal })
    controller.abort()
    await loadSession(args)
    const kept = await loadSession(sessionArgs(async () => { throw new TypeError('Failed to fetch') }))
    expect(kept).toBe(sessionData)
  })

  it('still fails an initial load when there is no loaded page to preserve', async () => {
    vi.resetModules()
    const { clientLoader } = await import('~/routes/project-session')
    const error = new TypeError('Failed to fetch')
    await expect(clientLoader(sessionArgs(async () => { throw error }))).rejects.toBe(error)
  })

  it.each(['Failed to fetch', 'fetch failed', 'Load failed', 'NetworkError when attempting to fetch resource.'])('recognizes browser network failure %s', message => {
    expect(isNetworkError(new TypeError(message))).toBe(true)
  })

  it('distinguishes transport errors from server and programming errors', () => {
    expect(isNetworkError(new ApiError('', 0, -1))).toBe(true)
    expect(isNetworkError(new ApiError('Server error', 500, 500))).toBe(false)
    expect(isNetworkError(new Error('Failed to fetch'))).toBe(false)
    expect(isNetworkError(new DOMException('Aborted', 'AbortError'))).toBe(false)
  })
})
