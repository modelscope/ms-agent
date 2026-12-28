import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { waitSkillOperation, SkillOperationError, skillErrorText } from '../app/lib/skillManagement'
import en from '../app/lib/locales/en.json'
import zh from '../app/lib/locales/zh.json'
import type { Scope, Skill, SkillItemResult, SkillOperation } from '../app/lib/types'
import { api, invalidateSkillSettings, subscribeApiChanges, type ApiChange } from '../app/lib/api'
import { clearResources, getResourceSnapshot, invalidateResources, loadResourceSnapshot, refreshResource, seedResource, subscribeResource, useAgentSettings, useModels, useProviders, useSearchSettings, useSkills } from '../app/lib/resources'
import { invalidateMcpHealth } from '../app/lib/mcpHealth'
import { createServerChangeQueue } from '../app/lib/serverEvents'
import { createElement, type ReactElement } from 'react'
import { renderToString } from 'react-dom/server'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { loader, clientLoader } from '../app/routes/settings/mcp-skills'

vi.mock('../app/components/resources/McpsPanel', () => ({ McpsPanel: () => null }))
vi.mock('../app/components/resources/SkillsPanel', () => ({ SkillsPanel: () => null }))
vi.mock('../app/components/resources/SkillCollection', () => ({ SkillUpdateMenu: () => null }))
vi.mock('../app/assets/icons/mcp.svg?react', () => ({ default: () => null }))
vi.mock('../app/assets/icons/skill.svg?react', () => ({ default: () => null }))
vi.mock('../app/assets/icons/add.svg?react', () => ({ default: () => null }))

const success: SkillItemResult = { item_id: 'first', status: 'succeeded' }
const failed: SkillItemResult = {
  item_id: 'second', status: 'failed',
  error: { code: 'NAME_CONFLICT', message: 'Already present' }
}
const skill: Skill = { id: 'fixture', name: 'fixture', scope: 'global', kind: 'bundle',
  content: 'first', enabled: true, created_at: '', origin: 'managed', removable: true }
const envelope = (data: unknown) => Response.json({ code: 0, message: 'success', data })

function operation(overrides: Partial<SkillOperation<SkillItemResult[]>> = {}) {
  return {
    id: 'test-operation', kind: 'applying', status: 'queued', result: null,
    error: null, completed: 0, total: null, ...overrides
  } satisfies SkillOperation<SkillItemResult[]>
}
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((accept) => { resolve = accept })
  return { promise, resolve }
}
function SkillsProbe() {
  const { items } = useSkills('global')
  return createElement('p', null, items?.[0].content)
}
function CatalogProbe() {
  const providers = useProviders().items
  const models = useModels().items
  const settings = useAgentSettings().items
  const search = useSearchSettings().items
  return createElement('p', null, [providers?.[0].name, models?.[0].name,
    settings?.default_memory_backend, search?.enabled].join('|'))
}
function browserWindow() {
  vi.stubGlobal('window', new EventTarget())
}
function ssrRender(element: ReactElement, loaderData: Record<string, unknown>) {
  let calls = 0
  globalThis.fetch = async () => { calls++; return envelope([skill]) }
  const router = createMemoryRouter([{ id: 'layouts/app', path: '/', element }], {
    hydrationData: { loaderData: { 'layouts/app': loaderData } }
  })
  try { return { html: renderToString(createElement(RouterProvider, { router })), calls } }
  finally { router.dispose() }
}
function hangingFetch(entered: ReturnType<typeof deferred<void>>) {
  globalThis.fetch = async (_url, init) => new Promise<Response>((_resolve, reject) => {
    init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
    entered.resolve()
  })
}

beforeEach(() => {
  clearResources()
  invalidateSkillSettings()
  invalidateMcpHealth()
  vi.stubGlobal('window', undefined)
  vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('Unexpected HTTP request') }))
})

afterEach(() => {
  clearResources()
  invalidateSkillSettings()
  invalidateMcpHealth()
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('settings resource scope', () => {
  it.each([
    ['skills', '', 'global'],
    ['skills', 'project:fixture', 'global'],
    ['mcps', 'project:fixture', 'project:fixture']
  ])('loads %s with query scope %s into %s', async (kind, queryScope, scope) => {
    const requests: string[] = []
    globalThis.fetch = async (url) => {
      requests.push(String(url))
      return envelope([])
    }
    const request = new Request(`http://localhost/settings/mcp-skills?tab=${kind}&scope=${queryScope}`)
    const result = await clientLoader({
      request,
      serverLoader: () => loader({ request } as Parameters<typeof loader>[0])
    } as Parameters<typeof clientLoader>[0])
    expect(result.scope).toBe(scope)
    expect(result.resourceVersions).toEqual({ [`${kind}:${scope}`]: 0 })
    expect(requests).toHaveLength(1)
    const url = new URL(requests[0], request.url)
    expect(url.pathname).toBe(`/api/${kind}`)
    expect(url.searchParams.get('scope')).toBe(scope)
  })
})

describe('skill operation polling', () => {
  it('publishes progress before partial completion and retains both item results', async () => {
    const observed: SkillOperation<SkillItemResult[]>[] = []
    const progress = deferred<void>()
    const finish = deferred<Response>()
    const controller = new AbortController()
    let requests = 0
    let settled = false
    globalThis.fetch = async () => ++requests === 1
      ? envelope(operation({ status: 'running', result: [success], completed: 1, total: 2 }))
      : finish.promise
    const pending = waitSkillOperation(operation(), controller.signal, (row) => {
      observed.push(row)
      if (row.completed === 1) progress.resolve()
    }).then((result) => { settled = true; return result })
    try {
      await progress.promise
      expect(settled).toBe(false)
      expect(observed.at(-1)?.result?.[0].status).toBe('succeeded')
      finish.resolve(envelope(operation({ status: 'partial', result: [success, failed], completed: 2, total: 2 })))
      expect(await pending).toStrictEqual([success, failed])
      expect(observed.map((row) => row.status)).toStrictEqual(['queued', 'running', 'partial'])
    } finally {
      controller.abort()
      finish.resolve(envelope(operation({ status: 'partial', result: [success, failed] })))
      await pending.catch(() => {})
    }
  })

  it('suppresses late progress when cancelled during an in-flight GET', async () => {
    const entered = deferred<void>()
    const late = deferred<Response>()
    const controller = new AbortController()
    const observed: string[] = []
    globalThis.fetch = async () => { entered.resolve(); return late.promise }
    const pending = waitSkillOperation(operation(), controller.signal, (row) => { observed.push(row.status) })
    try {
      await entered.promise
      controller.abort()
      late.resolve(envelope(operation({ status: 'succeeded', result: [success] })))
      await expect(pending).rejects.toMatchObject({ name: 'AbortError' })
      expect(observed).toStrictEqual(['queued'])
    } finally {
      controller.abort()
      late.resolve(envelope(operation({ status: 'succeeded', result: [success] })))
      await pending.catch(() => {})
    }
  })

  it('does not publish or poll an already-cancelled launch', async () => {
    const controller = new AbortController()
    controller.abort()
    await expect(waitSkillOperation(operation(), controller.signal, () => {
      throw new Error('Late launch')
    })).rejects.toMatchObject({ name: 'AbortError' })
    expect(fetch).not.toHaveBeenCalled()
  })

  it('publishes an immediately completed POST result without polling', async () => {
    const observed: string[] = []
    const result = await waitSkillOperation(
      operation({ status: 'succeeded', result: [success], completed: 1, total: 1 }),
      new AbortController().signal, (row) => { observed.push(row.status) }
    )
    expect(result).toStrictEqual([success])
    expect(observed).toStrictEqual(['succeeded'])
    expect(fetch).not.toHaveBeenCalled()
  })

  it.each([
    { status: 'cancelled' as const, result: [success], error: null, code: 'INTERRUPTED' },
    { status: 'failed' as const, result: null, error: { code: 'PLAN_STALE', message: 'Review again' }, code: 'PLAN_STALE' }
  ])('keeps $status operation errors distinct from item failures', async ({ status, result, error, code }) => {
    const pending = waitSkillOperation(operation({ status, result, error }), new AbortController().signal)
    await expect(pending).rejects.toBeInstanceOf(SkillOperationError)
    await expect(pending).rejects.toMatchObject({ detail: { code } })
  })

  it.each([en, zh])('按当前语言显示来源名称不一致错误 %#', async locale => {
    const pending = waitSkillOperation(operation({
      status: 'failed', error: { code: 'NAME_MISMATCH', message: 'Names differ' }
    }), new AbortController().signal)
    await expect(pending).rejects.toBeInstanceOf(SkillOperationError)
    const error = await pending.catch(error => error)
    expect(error.detail.code).toBe('NAME_MISMATCH')
    expect(skillErrorText(error, locale.skillManagement)).toBe(locale.skillManagement.nameMismatch)
    expect(fetch).not.toHaveBeenCalled()
  })

  it.each(['cancel', 'timeout'])('aborts a pending request on %s', async cause => {
    const controller = new AbortController()
    const deadline = new AbortController()
    vi.spyOn(AbortSignal, 'timeout').mockReturnValue(deadline.signal)
    const entered = deferred<void>()
    hangingFetch(entered)
    const pending = waitSkillOperation(operation(), controller.signal)
    try {
      await entered.promise
      if (cause === 'cancel') {
        controller.abort()
        await expect(pending).rejects.toMatchObject({ name: 'AbortError' })
      } else {
        deadline.abort()
        await expect(pending).rejects.toMatchObject({ detail: { code: 'INTERRUPTED', message: 'Timed out' } })
      }
    } finally {
      controller.abort()
      await pending.catch(() => {})
    }
  })
})

describe('SSR resource snapshots', () => {
  it('renders skill loader data without a shared request cache or additional GET', () => {
    const { html, calls } = ssrRender(createElement(SkillsProbe), { globalSkills: [skill], globalMcps: [] })
    expect(html).toMatch(/first/)
    expect(calls, 'SSR uses its own loader snapshot without populating a shared request cache').toBe(0)
  })

  it('reuses the SSR catalog snapshot for model and settings consumers', () => {
    const { html, calls } = ssrRender(createElement(CatalogProbe), {
      providers: [{ name: 'provider' }], models: [{ name: 'model' }],
      agentSettings: { default_memory_backend: 'file' }, searchSettings: { enabled: true }
    })
    expect(html).toMatch(/provider\|model\|file\|true/)
    expect(calls).toBe(0)
  })

  it('does not publish browser resource changes for SSR API writes', async () => {
    const changes: ApiChange[] = []
    const stop = subscribeApiChanges((change) => { changes.push(change) })
    try {
      globalThis.fetch = async () => envelope(skill)
      await api.updateSkill(skill.id, { enabled: false })
      expect(changes, 'SSR writes never notify another request’s resource consumers').toStrictEqual([])
    } finally { stop() }
  })
})

describe('resource cache generations and scopes', () => {
  it.each(['skills', 'agentSettings'] as const)(
    'registers first-visit %s loaders before an intervening change', async (kind) => {
      const scope: Scope = kind === 'skills' ? 'project:first-visit' : 'global'
      const oldLoad = deferred<unknown>()
      const loader = loadResourceSnapshot(async () => ({ items: await oldLoad.promise }), [{ kind, scope }])
      invalidateResources({ kind, scopes: [scope] })
      const oldItems = kind.endsWith('Settings') ? { enabled: false } : [{ id: 'old-before-mutation' }]
      oldLoad.resolve(oldItems)
      const loaded = await loader
      seedResource(kind, scope, loaded.items as Parameters<typeof seedResource<typeof kind>>[2], loaded.resourceVersions[`${kind}:${scope}`])
      expect(getResourceSnapshot(kind, scope).items, 'a first-visit loader cannot seed after an intervening change').toBe(null)
      globalThis.fetch = async () => envelope(kind.endsWith('Settings') ? { enabled: true } : [{ id: 'after-mutation' }])
      await refreshResource(kind, scope)
      expect(getResourceSnapshot(kind, scope).items).not.toStrictEqual(oldItems)
    }
  )

  it('shares one request and snapshot across concurrent list consumers', async () => {
    let calls = 0
    const first = deferred<Response>()
    globalThis.fetch = async () => { calls++; return first.promise }
    const a = refreshResource('skills', 'global')
    const b = refreshResource('skills', 'global')
    try {
      expect(a).toBe(b)
      expect(calls).toBe(1)
      first.resolve(envelope([skill]))
      await a
      expect(getResourceSnapshot('skills', 'global').items?.[0].content).toBe('first')
    } finally {
      first.resolve(envelope([skill]))
      await a.catch(() => {})
    }
  })
  it('does not publish stale data when changes arrive during a request', async () => {
    const old = deferred<Response>()
    const fresh = deferred<void>()
    let calls = 0
    globalThis.fetch = async () => ++calls === 1 ? old.promise : envelope([{ ...skill, content: 'newest' }])
    const stop = subscribeResource('skills', 'global', () => {
      if (getResourceSnapshot('skills', 'global').items?.[0].content === 'newest') fresh.resolve()
    })
    const stale = refreshResource('skills', 'global')
    try {
      invalidateResources({ kind: 'skills', scopes: ['global'] })
      old.resolve(envelope([{ ...skill, content: 'stale' }]))
      await stale
      await fresh.promise
      await refreshResource('skills', 'global')
      expect(calls).toBe(2)
      expect(getResourceSnapshot('skills', 'global').items?.[0].content).toBe('newest')
    } finally {
      stop()
      old.resolve(envelope([skill]))
      await stale.catch(() => {})
    }
  })

  it('retains the last successful snapshot on list failure', async () => {
    seedResource('skills', 'global', [{ ...skill, content: 'newest' }])
    globalThis.fetch = async () => Response.json({ code: 500, message: 'failed' }, { status: 500 })
    await expect(refreshResource('skills', 'global')).rejects.toThrow()
    expect(getResourceSnapshot('skills', 'global').failed).toBe(true)
    expect(getResourceSnapshot('skills', 'global').items?.[0].content).toBe('newest')
  })
})

describe('skill management settings', () => {
  it('shares management settings until invalidated', async () => {
    let calls = 0
    globalThis.fetch = async () => { calls++; return envelope({ auto_check: false }) }
    await Promise.all([api.skillManagementSettings(), api.skillManagementSettings()])
    await api.skillManagementSettings()
    expect(calls).toBe(1)
    invalidateSkillSettings()
    await api.skillManagementSettings()
    expect(calls).toBe(2)
  })

  it('never reuses a settings request started before invalidation', async () => {
    browserWindow()
    let calls = 0
    const oldSettings = deferred<Response>()
    globalThis.fetch = async () => ++calls === 1 ? oldSettings.promise : envelope({ auto_check: true })
    const beforeChange = api.skillManagementSettings()
    try {
      invalidateSkillSettings()
      const afterChange = api.skillManagementSettings()
      expect(calls).toBe(2)
      expect((await afterChange).auto_check).toBe(true)
      oldSettings.resolve(envelope({ auto_check: false }))
      await beforeChange
      expect((await api.skillManagementSettings()).auto_check).toBe(true)
    } finally {
      oldSettings.resolve(envelope({ auto_check: false }))
      await beforeChange.catch(() => {})
    }
  })
})

describe('skill update admission', () => {
  it('deduplicates by scope without suppressing forced checks', async () => {
    let calls = 0
    const accepted = deferred<Response>()
    globalThis.fetch = async () => { calls++; return accepted.promise }
    const autoA = api.checkSkillUpdates('project:dedup')
    const autoB = api.checkSkillUpdates('project:dedup')
    try {
      expect(autoA).toBe(autoB)
      accepted.resolve(envelope(operation()))
      await autoA
      await api.checkSkillUpdates('project:dedup')
      expect(calls).toBe(1)
      globalThis.fetch = async () => { calls++; return envelope(operation()) }
      await api.checkSkillUpdates('project:dedup', true)
      await api.checkSkillUpdates('project:dedup')
      expect(calls, 'forced checks are not suppressed, and suppress redundant background work').toBe(2)
      await api.checkSkillUpdates('project:another')
      expect(calls).toBe(3)
    } finally {
      accepted.resolve(envelope(operation()))
      await autoA.catch(() => {})
    }
  })
})


describe('server changes and local commits', () => {
  it.each([
    { path: '/api/skills', scopes: ['project:one'] as Scope[], expected: ['/api/skills?scope=project%3Aone'] },
    { path: '/api/projects/one/workspace/files', scopes: undefined, expected: ['/api/projects/one/workspace/files'] },
    { path: '/api/events/resync', scopes: undefined, expected: [
      '/api/skills?scope=global', '/api/skills?scope=project%3Aone', '/api/mcps?scope=global',
      '/api/projects/one/workspace/files', '/api/projects/two/workspace/files'
    ] }
  ])('coalesces $path and refreshes only affected subscribers', async ({ path, scopes, expected }) => {
    browserWindow()
    const reads: string[] = []
    globalThis.fetch = async url => {
      const parsed = new URL(String(url), 'http://localhost')
      reads.push(parsed.pathname + parsed.search)
      return envelope([])
    }
    const watched = [
      ['skills', 'global'], ['skills', 'project:one'], ['mcps', 'global'],
      ['workspace', 'project:one'], ['workspace', 'project:two']
    ] as const
    const stops = watched.map(([kind, scope]) => subscribeResource(kind, scope, () => {}))
    const revalidate = vi.fn()
    const queue = createServerChangeQueue(revalidate)
    try {
      queue.enqueue({ path, scopes })
      queue.enqueue({ path, scopes })
      expect(reads).toEqual([])
      queue.flush()
      await Promise.all(watched.filter(([kind, scope]) => getResourceSnapshot(kind, scope).refreshing)
        .map(([kind, scope]) => refreshResource(kind, scope)))
      expect(reads.sort()).toEqual(expected.sort())
      expect(revalidate).toHaveBeenCalledTimes(path === '/api/events/resync' ? 1 : 0)
    } finally {
      queue.dispose()
      stops.forEach(stop => stop())
    }
  })

  it('announces committed work once, even if progress is replayed', async () => {
    browserWindow()
    const changes: ApiChange[] = []
    const stop = subscribeApiChanges(change => changes.push(change))
    try {
      const running = operation({ status: 'running', result: [success], completed: 1, total: 1 })
      globalThis.fetch = async () => envelope({ ...running, status: 'succeeded' })
      await waitSkillOperation(running, new AbortController().signal)
      expect(changes).toEqual([{ path: '/api/skills' }])
    } finally { stop() }
  })

  it('announces a successful write but never a conflict or a queued operation', async () => {
    browserWindow()
    const changes: ApiChange[] = []
    const stop = subscribeApiChanges(change => changes.push(change))
    try {
      globalThis.fetch = async () => Response.json({ code: 409, message: 'conflict', data: null })
      await expect(api.updateSkill(skill.id, { enabled: false })).rejects.toMatchObject({ code: 409 })
      globalThis.fetch = async () => Response.json({ code: 0, data: operation() }, { status: 202 })
      await api.applySkillPlan('plan', 'request')
      expect(changes).toEqual([])
      globalThis.fetch = async () => envelope(skill)
      await api.updateSkill(skill.id, { enabled: false })
      expect(changes).toEqual([{ path: '/api/skills/fixture' }])
    } finally { stop() }
  })

  it('coalesces continuous notices and clears the pending timer on disposal', () => {
    browserWindow()
    let refreshes = 0
    const queue = createServerChangeQueue(() => { refreshes++ })
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      for (let i = 0; i < 20; i++) {
        queue.enqueue({ path: '/api/projects/one' })
        vi.advanceTimersByTime(100)
      }
      expect(refreshes).toBe(0)
      vi.advanceTimersByTime(250)
      expect(refreshes).toBe(1)
      queue.enqueue({ path: '/api/projects/one' })
      queue.dispose()
      vi.advanceTimersByTime(1000)
      expect(refreshes).toBe(1)
    } finally {
      queue.dispose()
      vi.useRealTimers()
    }
  })
})