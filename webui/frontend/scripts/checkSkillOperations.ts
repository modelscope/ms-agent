import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { waitSkillOperation, SkillOperationError, notifySkillCommits } from '../app/lib/skillManagement'
import type { McpHealth, Scope, Skill, SkillItemResult, SkillOperation } from '../app/lib/types'
import { api, invalidateSkillSettings, subscribeApiChanges, type ApiChange } from '../app/lib/api'
import { clearResources, getResourceSnapshot, invalidateResources, loadResourceSnapshot, refreshResource, seedResource, subscribeResource, useAgentSettings, useModels, useProviders, useSearchSettings, useSkills } from '../app/lib/resources'
import { getMcpHealthSnapshot, invalidateMcpHealth, subscribeMcpHealth, sweepMcpHealth, testMcpHealth } from '../app/lib/mcpHealth'
import { applyServerChanges, createServerChangeQueue } from '../app/lib/serverEvents'
import { dispatchMcpSkillChanged, dispatchModelsChanged, dispatchWorkspaceChanged, matchesSettingsChange } from '../app/lib/events'
import { createElement } from 'react'
import { renderToString } from 'react-dom/server'
import { createMemoryRouter, RouterProvider } from 'react-router'

const originalFetch = globalThis.fetch
const success: SkillItemResult = { item_id: 'first', status: 'succeeded' }
const failed: SkillItemResult = {
  item_id: 'second', status: 'failed',
  error: { code: 'NAME_CONFLICT', message: 'Already present' }
}
const skill: Skill = { id: 'fixture', name: 'fixture', scope: 'global', kind: 'bundle',
  content: 'first', enabled: true, created_at: '', origin: 'managed', removable: true }
const envelope = (data: unknown) => Response.json({ code: 0, message: 'success', data })
const catalogKinds = ['providers', 'models', 'agentSettings', 'searchSettings', 'memoryProviders', 'skills', 'mcps'] as const
const watched: [Parameters<typeof subscribeResource>[0], Scope][] = [
  ...(['providers', 'models', 'agentSettings', 'searchSettings', 'memoryProviders'] as const)
    .map((kind): [typeof kind, Scope] => [kind, 'global']),
  ...(['global', 'project:one', 'project:two'] as const)
    .flatMap((scope): [Parameters<typeof subscribeResource>[0], Scope][] => [['skills', scope], ['mcps', scope]]),
  ['workspace', 'project:one'], ['workspace', 'project:two']
]

function operation(overrides: Partial<SkillOperation<SkillItemResult[]>> = {}) {
  return {
    id: 'test-operation', kind: 'applying', status: 'queued', result: null,
    error: null, completed: 0, total: null, ...overrides
  } satisfies SkillOperation<SkillItemResult[]>
}
function response(row: SkillOperation<SkillItemResult[]>) {
  return envelope(row)
}
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((accept) => { resolve = accept })
  return { promise, resolve }
}
function healthFixture(): McpHealth {
  return {
    id: 'fixture-mcp', name: 'fixture-mcp', scope: 'global', healthy: true,
    level: 'connection', checked_at: Date.now() / 1000, expires_at: Date.now() / 1000 + 120
  }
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
function hangingFetch(entered: ReturnType<typeof deferred<void>>) {
  globalThis.fetch = async (_url, init) => new Promise<Response>((_resolve, reject) => {
    init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
    entered.resolve()
  })
}
async function flushQueuedReads(
  queue: ReturnType<typeof createServerChangeQueue>, reads: string[], changes: ApiChange[], expected: string[]
) {
  // Join only queue-started requests so explicit refreshes cannot mask missed notifications.
  expect(reads, 'writes only enqueue until the shared queue flushes').toStrictEqual([])
  queue.flush()
  expect([...reads].sort()).toStrictEqual([...expected].sort())
  const pending = watched.filter(([kind, scope]) => getResourceSnapshot(kind, scope).refreshing)
    .map(([kind, scope]) => refreshResource(kind, scope))
  expect(pending.length).toBe(expected.length)
  await Promise.all(pending)
  expect([...reads].sort(), 'settling a batch cannot schedule extra GETs').toStrictEqual([...expected].sort())
  reads.length = 0
  changes.length = 0
}

beforeEach(() => {
  clearResources()
  invalidateSkillSettings()
  invalidateMcpHealth()
  vi.stubGlobal('window', undefined)
  vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('Unexpected HTTP request') }))
})

afterEach(() => {
  // Release subscriptions before invalidation to avoid starting a cleanup sweep.
  clearResources()
  invalidateSkillSettings()
  invalidateMcpHealth()
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  globalThis.fetch = originalFetch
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
      ? response(operation({ status: 'running', result: [success], completed: 1, total: 2 }))
      : finish.promise
    const pending = waitSkillOperation(operation(), controller.signal, (row) => {
      observed.push(row)
      if (row.completed === 1) progress.resolve()
    }).then((result) => { settled = true; return result })
    try {
      await progress.promise
      expect(settled).toBe(false)
      expect(observed.at(-1)?.result?.[0].status).toBe('succeeded')
      finish.resolve(response(operation({ status: 'partial', result: [success, failed], completed: 2, total: 2 })))
      expect(await pending).toStrictEqual([success, failed])
      expect(observed.map((row) => row.status)).toStrictEqual(['queued', 'running', 'partial'])
    } finally {
      controller.abort()
      finish.resolve(response(operation({ status: 'partial', result: [success, failed] })))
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
      late.resolve(response(operation({ status: 'succeeded', result: [success] })))
      await expect(pending).rejects.toMatchObject({ name: 'AbortError' })
      expect(observed).toStrictEqual(['queued'])
    } finally {
      controller.abort()
      late.resolve(response(operation({ status: 'succeeded', result: [success] })))
      await pending.catch(() => {})
    }
  })

  it('does not publish or poll an already-cancelled launch', async () => {
    let requests = 0
    globalThis.fetch = async () => { requests++; throw new Error('Unexpected GET') }
    const controller = new AbortController()
    controller.abort()
    await expect(waitSkillOperation(operation(), controller.signal, () => {
      throw new Error('Late launch')
    })).rejects.toMatchObject({ name: 'AbortError' })
    expect(requests).toBe(0)
  })

  it('publishes an immediately completed POST result without polling', async () => {
    let requests = 0
    globalThis.fetch = async () => { requests++; throw new Error('Unexpected GET') }
    const observed: string[] = []
    const result = await waitSkillOperation(
      operation({ status: 'succeeded', result: [success], completed: 1, total: 1 }),
      new AbortController().signal, (row) => { observed.push(row.status) }
    )
    expect(result).toStrictEqual([success])
    expect(observed).toStrictEqual(['succeeded'])
    expect(requests).toBe(0)
  })

  it.each([
    { status: 'cancelled' as const, result: [success], error: null, code: 'INTERRUPTED' },
    { status: 'failed' as const, result: null, error: { code: 'PLAN_STALE', message: 'Review again' }, code: 'PLAN_STALE' }
  ])('keeps $status operation errors distinct from item failures', async ({ status, result, error, code }) => {
    const pending = waitSkillOperation(operation({ status, result, error }), new AbortController().signal)
    await expect(pending).rejects.toBeInstanceOf(SkillOperationError)
    await expect(pending).rejects.toMatchObject({ detail: { code } })
  })

  it('aborts a pending HTTP request that never replies on cancellation', async () => {
    const controller = new AbortController()
    const entered = deferred<void>()
    hangingFetch(entered)
    const pending = waitSkillOperation(operation(), controller.signal)
    try {
      await entered.promise
      controller.abort()
      await expect(pending).rejects.toMatchObject({ name: 'AbortError' })
    } finally {
      controller.abort()
      await pending.catch(() => {})
    }
  })

  it('enforces the deadline by aborting an HTTP request that never replies', async () => {
    const controller = new AbortController()
    const entered = deferred<void>()
    hangingFetch(entered)
    const now = Date.now
    let clockReads = 0
    // Leave only 10 ms on the second clock read while keeping abort timers real.
    const clock = vi.spyOn(Date, 'now').mockImplementation(() => now() + (++clockReads > 1 ? 299_990 : 0))
    const pending = waitSkillOperation(operation(), controller.signal)
    try {
      await expect(pending).rejects.toBeInstanceOf(SkillOperationError)
      await expect(pending).rejects.toMatchObject({ detail: { message: 'Timed out' } })
    } finally {
      clock.mockRestore()
      controller.abort()
      await pending.catch(() => {})
    }
  })
})

describe('SSR resource snapshots', () => {
  it('renders skill loader data without a shared request cache or additional GET', () => {
    let calls = 0
    globalThis.fetch = async () => { calls++; return envelope([skill]) }
    const router = createMemoryRouter([{ id: 'layouts/app', path: '/', element: createElement(SkillsProbe), loader: () => ({}) }], {
      hydrationData: { loaderData: { 'layouts/app': { globalSkills: [skill], globalMcps: [] } } }
    })
    try {
      expect(renderToString(createElement(RouterProvider, { router }))).toMatch(/first/)
      expect(calls, 'SSR uses its own loader snapshot without populating a shared request cache').toBe(0)
    } finally { router.dispose() }
  })

  it('reuses the SSR catalog snapshot for model and settings consumers', () => {
    let calls = 0
    globalThis.fetch = async () => { calls++; return envelope([skill]) }
    const router = createMemoryRouter([{ id: 'layouts/app', path: '/', element: createElement(CatalogProbe) }], {
      hydrationData: { loaderData: { 'layouts/app': {
        providers: [{ name: 'provider' }], models: [{ name: 'model' }],
        agentSettings: { default_memory_backend: 'file' }, searchSettings: { enabled: true }
      } } }
    })
    try {
      expect(renderToString(createElement(RouterProvider, { router }))).toMatch(/provider\|model\|file\|true/)
      expect(calls).toBe(0)
    } finally { router.dispose() }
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
  it('rejects old loaders after refreshes but accepts unaffected scopes and later navigation', async () => {
    seedResource('skills', 'global', [skill])
    getResourceSnapshot('skills', 'project:one')
    const oldGlobalLoad = deferred<Response>()
    const oldProjectLoad = deferred<Response>()
    let calls = 0
    globalThis.fetch = async (url) => {
      calls++
      if (calls === 1) return oldGlobalLoad.promise
      if (calls === 2) return oldProjectLoad.promise
      expect(String(url)).toMatch(/skills\?scope=global$/)
      return envelope([{ ...skill, content: calls === 3 ? 'shared-refresh' : 'navigation' }])
    }
    const oldRoute = loadResourceSnapshot(async () => {
      const [globalSkills, skills] = await Promise.all([
        api.listSkills('global', { fresh: true }), api.listSkills('project:one', { fresh: true })
      ])
      return { globalSkills, skills }
    })
    const stop = subscribeResource('skills', 'global', () => {})
    try {
      // Refreshes without invalidation must also supersede earlier loaders.
      await refreshResource('skills', 'global')
      oldGlobalLoad.resolve(envelope([{ ...skill, content: 'old-route' }]))
      oldProjectLoad.resolve(envelope([{ ...skill, scope: 'project:one', content: 'project-loader' }]))
      const loaded = await oldRoute
      expect(loaded.resourceVersions['skills:global'], 'versions are captured before awaiting the loader').toBe(1)
      seedResource('skills', 'global', loaded.globalSkills, loaded.resourceVersions['skills:global'])
      seedResource('skills', 'project:one', loaded.skills, loaded.resourceVersions['skills:project:one'])
      expect(getResourceSnapshot('skills', 'global').items?.[0].content).toBe('shared-refresh')
      expect(getResourceSnapshot('skills', 'project:one').items?.[0].content).toBe('project-loader')
      expect(calls, 'rejecting an old loader and accepting an unaffected scope need no extra GET').toBe(3)

      const navigation = await loadResourceSnapshot(async () => ({ globalSkills: await api.listSkills('global', { fresh: true }) }))
      seedResource('skills', 'global', navigation.globalSkills, navigation.resourceVersions['skills:global'])
      seedResource('skills', 'global', navigation.globalSkills, navigation.resourceVersions['skills:global'])
      expect(getResourceSnapshot('skills', 'global').items?.[0].content).toBe('navigation')
      expect(getResourceSnapshot('skills', 'project:one').items?.[0].content).toBe('project-loader')
      expect(calls, 'a later navigation seeds new data without a duplicate list request').toBe(4)
    } finally {
      stop()
      oldGlobalLoad.resolve(envelope([skill]))
      oldProjectLoad.resolve(envelope([skill]))
      await oldRoute.catch(() => {})
    }
  })

  it.each(['skills', 'mcps', 'providers', 'models', 'agentSettings', 'searchSettings'] as const)(
    'registers first-visit %s loaders before an intervening change', async (kind) => {
      const scope: Scope = kind === 'skills' || kind === 'mcps' ? 'project:first-visit' : 'global'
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

  it('lets loader seeds supersede pending older GETs without scheduling extra requests', async () => {
    let calls = 0
    const pendingList = deferred<Response>()
    globalThis.fetch = async () => { calls++; return pendingList.promise }
    const stop = subscribeResource('skills', 'global', () => {})
    const pendingRefresh = refreshResource('skills', 'global')
    try {
      const seeded = [{ ...skill, content: 'loader-first' }]
      seedResource('skills', 'global', seeded)
      pendingList.resolve(envelope([{ ...skill, content: 'pending-old-get' }]))
      await pendingRefresh
      expect(getResourceSnapshot('skills', 'global')).toStrictEqual({ items: seeded, refreshing: false, failed: false })
      expect(calls, 'a successful seed supersedes a pending GET without scheduling another GET').toBe(1)
    } finally {
      stop()
      pendingList.resolve(envelope([skill]))
      await pendingRefresh.catch(() => {})
    }
  })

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

  it('refreshes only the changed skill scope, not other scopes or MCPs', async () => {
    seedResource('skills', 'global', [skill])
    let calls = 0
    const stops = [
      subscribeResource('skills', 'global', () => {}),
      subscribeResource('skills', 'project:test', () => {}),
      subscribeResource('mcps', 'global', () => {})
    ]
    const refreshed = deferred<void>()
    globalThis.fetch = async (url) => {
      calls++
      expect(String(url)).toMatch(/skills\?scope=global$/)
      return envelope([{ ...skill, content: 'updated' }])
    }
    stops.push(subscribeResource('skills', 'global', () => {
      if (getResourceSnapshot('skills', 'global').items?.[0].content === 'updated') refreshed.resolve()
    }))
    try {
      invalidateResources({ kind: 'skills', scopes: ['global'] })
      await refreshed.promise
      await refreshResource('skills', 'global')
      expect(calls).toBe(1)
    } finally { stops.forEach((stop) => stop()) }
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

  it('keeps old workspace responses out of newer generations and other projects', async () => {
    const oldWorkspace = deferred<Response>()
    let workspaceReads = 0
    globalThis.fetch = async (url) => {
      if (String(url).includes('/one/') && ++workspaceReads === 1) return oldWorkspace.promise
      return envelope([{ path: String(url).includes('/one/') ? 'new-one.txt' : 'two.txt' }])
    }
    const stop = subscribeResource('workspace', 'project:one', () => {})
    const oldOne = refreshResource('workspace', 'project:one')
    try {
      await refreshResource('workspace', 'project:two')
      invalidateResources({ kind: 'workspace', scopes: ['project:one'] })
      oldWorkspace.resolve(envelope([{ path: 'stale-one.txt' }]))
      await oldOne
      await refreshResource('workspace', 'project:one')
      expect(getResourceSnapshot('workspace', 'project:one').items?.[0].path).toBe('new-one.txt')
      expect(getResourceSnapshot('workspace', 'project:two').items?.[0].path).toBe('two.txt')
      expect(workspaceReads).toBe(2)
    } finally {
      stop()
      oldWorkspace.resolve(envelope([]))
      await oldOne.catch(() => {})
    }
  })
})

describe('settings and direct request caches', () => {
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

  it('does not join a pre-mutation direct GET when refreshing a resource', async () => {
    browserWindow()
    let calls = 0
    const oldList = deferred<Response>()
    globalThis.fetch = async () => ++calls === 1 ? oldList.promise : envelope([{ ...skill, content: 'after-mutation' }])
    const directList = api.listSkills('project:direct-request')
    const stop = subscribeResource('skills', 'project:direct-request', () => {})
    try {
      invalidateResources({ kind: 'skills', scopes: ['project:direct-request'] })
      await refreshResource('skills', 'project:direct-request')
      expect(calls).toBe(2)
      oldList.resolve(envelope([skill]))
      await directList
      expect(getResourceSnapshot('skills', 'project:direct-request').items?.[0].content).toBe('after-mutation')
    } finally {
      stop()
      oldList.resolve(envelope([skill]))
      await directList.catch(() => {})
    }
  })
})

describe('MCP health generations', () => {
  it('clears invalidated verdicts on forced refresh without merging old-generation results', async () => {
    const health = healthFixture()
    globalThis.fetch = async () => envelope(health)
    await testMcpHealth(health.id)
    const newHealth = deferred<Response>()
    globalThis.fetch = async () => newHealth.promise
    const forcedSweep = sweepMcpHealth(true)
    try {
      expect(getMcpHealthSnapshot().rows[health.id]).toBe(undefined)
      newHealth.resolve(envelope([{ ...health, level: 'command', healthy: false }]))
      await forcedSweep
      expect(getMcpHealthSnapshot().rows[health.id].healthy).toBe(false)
    } finally {
      newHealth.resolve(envelope([]))
      await forcedSweep
    }
  })

  it('keeps failed and unmounted invalidations empty and retryable', async () => {
    const health = healthFixture()
    globalThis.fetch = async () => envelope(health)
    await testMcpHealth(health.id)
    globalThis.fetch = async () => { throw new Error('Simulated health request failure') }
    await sweepMcpHealth(true)
    expect(getMcpHealthSnapshot()).toStrictEqual({ rows: {}, sweeping: false })
    globalThis.fetch = async () => envelope([health])
    await sweepMcpHealth()
    expect(getMcpHealthSnapshot().rows[health.id].healthy).toBe(true)
    invalidateMcpHealth()
    expect(getMcpHealthSnapshot()).toStrictEqual({ rows: {}, sweeping: false })
    await sweepMcpHealth()
    expect(getMcpHealthSnapshot().rows[health.id].healthy).toBe(true)
  })

  it('finishes with a fresh sweep after remounting during invalidation', async () => {
    const health = healthFixture()
    globalThis.fetch = async () => envelope([health])
    await sweepMcpHealth()
    const stopHealth = subscribeMcpHealth(() => {})
    let calls = 0
    const oldHealth = deferred<Response>()
    globalThis.fetch = async () => ++calls === 1 ? oldHealth.promise : envelope([{ ...health, healthy: false }])
    const beforeUnmount = sweepMcpHealth(true)
    stopHealth()
    invalidateMcpHealth()
    const stopRemounted = subscribeMcpHealth(() => {})
    try {
      const remounted = sweepMcpHealth()
      oldHealth.resolve(envelope([health]))
      await Promise.all([beforeUnmount, remounted])
      await sweepMcpHealth()
      expect(calls).toBe(2)
      expect(getMcpHealthSnapshot().sweeping).toBe(false)
      expect(getMcpHealthSnapshot().rows[health.id].healthy).toBe(false)
    } finally {
      stopHealth()
      stopRemounted()
      oldHealth.resolve(envelope([health]))
      await beforeUnmount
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
  it('precisely refreshes dependent resources through consecutive SSE batches and resync', async () => {
    browserWindow()
    const stops = catalogKinds.map((kind) => subscribeResource(kind, 'global', () => {}))
    stops.push(subscribeResource('workspace', 'project:one', () => {}), subscribeResource('workspace', 'project:two', () => {}))
    try {
      const reads: string[] = []
      globalThis.fetch = async (url) => {
        const path = new URL(String(url), 'http://127.0.0.1:8000').pathname
        reads.push(path)
        return envelope(path.endsWith('settings') ? {} : [])
      }
      let revalidations = 0
      const revalidate = () => { revalidations++ }
      dispatchModelsChanged({ kind: 'models', refresh: false })
      dispatchWorkspaceChanged(['new.txt'], 'one', false)
      expect(reads).toStrictEqual([])
      applyServerChanges([
        ['/api/models/fixture', null], ['/api/agent-settings', null]
      ], revalidate)
      await Promise.all([refreshResource('models', 'global'), refreshResource('agentSettings', 'global'), refreshResource('memoryProviders', 'global')])
      expect(reads.sort()).toStrictEqual(['/api/agent-settings', '/api/memory/providers', '/api/models'])
      expect(revalidations).toBe(0)

      reads.length = 0
      applyServerChanges([['/api/providers/fixture', null], ['/api/models/fixture', null]], revalidate)
      await Promise.all(['providers', 'models', 'agentSettings', 'memoryProviders'].map((kind) =>
        refreshResource(kind as 'providers' | 'models' | 'agentSettings' | 'memoryProviders', 'global')))
      expect(reads.sort()).toStrictEqual(['/api/agent-settings', '/api/memory/providers', '/api/models', '/api/providers'])
      expect(revalidations).toBe(0)

      reads.length = 0
      applyServerChanges([['/api/projects/one/workspace/files', null], ['/api/projects/one/workspace/file', null]], revalidate)
      await refreshResource('workspace', 'project:one')
      expect(reads).toStrictEqual(['/api/projects/one/workspace/files'])
      expect(revalidations).toBe(0)

      reads.length = 0
      applyServerChanges([['/api/search-settings', null]], revalidate)
      await refreshResource('searchSettings', 'global')
      expect(reads).toStrictEqual(['/api/search-settings'])
      expect(revalidations).toBe(0)
      reads.length = 0
      dispatchMcpSkillChanged()
      await Promise.all([refreshResource('skills', 'global'), refreshResource('mcps', 'global')])
      expect(reads.sort()).toStrictEqual(['/api/mcps', '/api/skills'])

      reads.length = 0
      applyServerChanges([
        ['/api/instructions', new Set(['project:one'])],
        ['/api/profile', null], ['/api/projects/one/memory/doc', null], ['/api/memory/check', null]
      ], revalidate)
      expect(revalidations).toBe(0)
      expect(reads).toStrictEqual([])
      applyServerChanges([['/api/projects/one', null], ['/api/sessions/session-id', null]], revalidate)
      applyServerChanges([['/api/unknown-resource', null]], revalidate)
      expect(revalidations).toBe(2)
      expect(matchesSettingsChange({ kind: 'instructions', scopes: ['project:one'] }, ['instructions'], 'project:one')).toBe(true)
      expect(matchesSettingsChange({ kind: 'instructions', scopes: ['project:two'] }, ['instructions'], 'project:one')).toBe(false)
      expect(matchesSettingsChange({ kind: 'searchSettings' }, ['memory'], 'project:one')).toBe(false)
      expect(matchesSettingsChange({ refresh: false }, ['memory'])).toBe(false)
      expect(matchesSettingsChange({}, ['memory'], 'project:one')).toBe(true)

      reads.length = 0
      applyServerChanges([['/api/sessions/session-id/model', null]], revalidate)
      await refreshResource('agentSettings', 'global')
      expect(reads).toStrictEqual(['/api/agent-settings'])
      expect(revalidations).toBe(3)

      reads.length = 0
      applyServerChanges([
        ['/api/sessions/session-id/thinking', null], ['/api/models/fixture', null],
        ['/api/sessions/session-id/model', null]
      ], revalidate)
      await Promise.all([refreshResource('models', 'global'), refreshResource('agentSettings', 'global'), refreshResource('memoryProviders', 'global')])
      expect(reads.sort()).toStrictEqual(['/api/agent-settings', '/api/memory/providers', '/api/models'])
      expect(revalidations).toBe(4)

      reads.length = 0
      const notices: string[] = []
      const settingsNotice = () => { notices.push('settings') }
      const workspaceNotice = () => { notices.push('workspace') }
      window.addEventListener('msa:project-settings-changed', settingsNotice)
      window.addEventListener('msa:workspace-changed', workspaceNotice)
      try {
        applyServerChanges([
          ['/api/events/resync', null], ['/api/skills', new Set(['project:two'])]
        ], revalidate)
        await Promise.all([
          ...catalogKinds.map((kind) => refreshResource(kind, 'global')),
          refreshResource('workspace', 'project:one'), refreshResource('workspace', 'project:two')
        ])
        expect(reads.sort()).toStrictEqual([
          '/api/providers', '/api/models', '/api/agent-settings', '/api/search-settings',
          '/api/memory/providers', '/api/skills', '/api/mcps',
          '/api/projects/one/workspace/files', '/api/projects/two/workspace/files'
        ].sort())
        expect(notices).toStrictEqual(['settings', 'workspace'])
        expect(revalidations).toBe(5)
      } finally {
        window.removeEventListener('msa:project-settings-changed', settingsNotice)
        window.removeEventListener('msa:workspace-changed', workspaceNotice)
      }
    } finally { stops.forEach((stop) => stop()) }
  })

  it('coalesces local write batches and SSE while notifying only confirmed commits', async () => {
    browserWindow()
    const stopWatched = watched.map(([kind, scope]) => subscribeResource(kind, scope, () => {}))
    let localRevalidations = 0
    const queue = createServerChangeQueue(() => { localRevalidations++ })
    const localChanges: ApiChange[] = []
    const stopLocalChanges = subscribeApiChanges((change) => { localChanges.push(change); queue.enqueue(change) })
    try {
      const reads: string[] = []
      let writeData: unknown = null
      let writeStatus = 200
      globalThis.fetch = async (url, init) => {
        if ((init?.method ?? 'GET') !== 'GET') {
          return writeStatus === 204 ? new Response(null, { status: 204 })
            : Response.json({ code: 0, message: 'success', data: writeData }, { status: writeStatus })
        }
        const parsed = new URL(String(url), 'http://127.0.0.1:8000')
        reads.push(parsed.pathname + parsed.search)
        return envelope(parsed.pathname.endsWith('settings') ? {} : [])
      }
      const flushReads = (expected: string[]) => flushQueuedReads(queue, reads, localChanges, expected)
      const allSkills = ['/api/skills?scope=global', '/api/skills?scope=project%3Aone', '/api/skills?scope=project%3Atwo']
      const allMcps = ['/api/mcps?scope=global', '/api/mcps?scope=project%3Aone', '/api/mcps?scope=project%3Atwo']
      const projectSkill = { ...skill, scope: 'project:one' as const, enabled: false }
      writeData = projectSkill
      await api.updateSkill(skill.id, { enabled: false })
      expect(localChanges).toStrictEqual([{ path: '/api/skills/fixture' }])
      await flushReads(allSkills)

      writeData = skill
      await api.createSkill({ name: skill.name, scope: 'global', kind: 'bundle', content: skill.content, enabled: true })
      expect(localChanges).toStrictEqual([{ path: '/api/skills' }])
      await flushReads(allSkills)

      const sourceId = 'src::' + Buffer.from('project:one\x1ffixture').toString('base64url')
      writeStatus = 204
      await api.deleteSkill(sourceId)
      expect(localChanges).toStrictEqual([{ path: `/api/skills/${encodeURIComponent(sourceId)}` }])
      await flushReads(allSkills)
      await api.deleteSkill('legacy-unknown-scope')
      expect(localChanges).toStrictEqual([{ path: '/api/skills/legacy-unknown-scope' }])
      await flushReads(allSkills)

      writeStatus = 200
      writeData = []
      await api.replaceMcps('project:one', [])
      expect(localChanges).toStrictEqual([{ path: '/api/mcps' }])
      await flushReads(allMcps)
      const mcpId = Buffer.from('project:two\x1ffixture').toString('base64url')
      writeStatus = 204
      await api.deleteMcp(mcpId)
      expect(localChanges).toStrictEqual([{ path: `/api/mcps/${mcpId}` }])
      await flushReads(allMcps)

      writeStatus = 200
      writeData = {}
      await api.updateModel('fixture', { display_name: 'new-name' })
      await flushReads(['/api/models', '/api/agent-settings', '/api/memory/providers'])
      await api.updateProvider('fixture', { enabled: false })
      await flushReads(['/api/providers', '/api/models', '/api/agent-settings', '/api/memory/providers'])
      await api.putAgentSettings({})
      await flushReads(['/api/agent-settings'])
      await api.putSearchSettings({ enabled: false, provider: 'fixture' })
      await flushReads(['/api/search-settings'])
      await api.putWorkspaceFile('one', 'new.txt', 'new-content', 'fixture-version')
      await flushReads(['/api/projects/one/workspace/files'])
      expect(localRevalidations).toBe(0)

      const settingsChanges: unknown[] = []
      const onSettings = (event: Event) => { settingsChanges.push((event as CustomEvent).detail) }
      window.addEventListener('msa:project-settings-changed', onSettings)
      try {
        await api.putInstruction('project:one', 'new instructions', '')
        expect(localChanges).toStrictEqual([{ path: '/api/instructions' }])
        await flushReads([])
        await api.putProfile({ description: 'new profile' })
        await flushReads([])
        expect(settingsChanges).toStrictEqual([
          { kind: 'instructions', scopes: undefined }, { kind: 'profile', scopes: undefined }
        ])
      } finally { window.removeEventListener('msa:project-settings-changed', onSettings) }

      writeData = projectSkill
      await api.updateSkill(skill.id, { enabled: true })
      // API and SSE changes must union scopes instead of duplicating reads.
      queue.enqueue({ path: '/api/skills/fixture', scopes: ['project:one', 'project:two'] })
      queue.enqueue({ path: '/api/skills/another', scopes: ['project:one'] })
      await flushReads(allSkills)
      await api.updateSkill(skill.id, { enabled: false })
      queue.enqueue({ path: '/api/skills/fixture' })
      queue.enqueue({ path: '/api/skills/fixture', scopes: ['project:two'] })
      await flushReads(allSkills)

      const localFetch = globalThis.fetch
      try {
        globalThis.fetch = async () => Response.json({ code: 500, message: 'failed', data: null }, { status: 500 })
        await expect(api.updateSkill(skill.id, { enabled: false })).rejects.toMatchObject({ status: 500 })
        globalThis.fetch = async () => Response.json({ code: 409, message: 'conflict', data: null })
        await expect(api.createSkill({ name: skill.name, scope: 'global', kind: 'bundle', content: '', enabled: true })).rejects.toMatchObject({ code: 409 })
        globalThis.fetch = async () => { throw new Error('offline') }
        await expect(api.deleteMcp(mcpId)).rejects.toMatchObject({ status: 0 })
      } finally { globalThis.fetch = localFetch }
      expect(localChanges).toStrictEqual([])
      await flushReads([])
      writeStatus = 202
      writeData = operation()
      await api.applySkillPlan('plan', 'request')
      await api.inspectSkillSource('project:one', 'source')
      await api.prepareSkillInstall('project:one', 'snapshot', ['candidate'])
      expect(localChanges, '202 only admits work and must not announce committed resources').toStrictEqual([])
      await flushReads([])
      writeStatus = 200
      await api.cancelSkillOperation('test-operation')
      expect(localChanges, 'operation control responses are not resource commits').toStrictEqual([])
      await flushReads([])

      // Repeating an already committed item must not trigger another refresh.
      const finalOperation = deferred<Response>()
      globalThis.fetch = async (url, init) => String(url).includes('/skills/operations/')
        ? finalOperation.promise : localFetch(url, init)
      const applyingObserved: string[] = []
      const applyingController = new AbortController()
      const applying = waitSkillOperation(operation({ status: 'running', result: [success], completed: 1, total: 1 }),
        applyingController.signal, (row) => { applyingObserved.push(row.status) })
      try {
        expect(localChanges).toStrictEqual([{ path: '/api/skills' }])
        await flushReads(allSkills)
        finalOperation.resolve(response(operation({ status: 'succeeded', result: [success], completed: 1, total: 1 })))
        expect(await applying).toStrictEqual([success])
        expect(applyingObserved).toStrictEqual(['running', 'succeeded'])
        expect(localChanges).toStrictEqual([])
        await flushReads([])
      } finally {
        applyingController.abort()
        finalOperation.resolve(response(operation({ status: 'succeeded', result: [success] })))
        await applying.catch(() => {})
      }
      await waitSkillOperation(operation({ status: 'partial', result: [success, failed] }), new AbortController().signal)
      expect(localChanges, 'partial batches still publish their committed items').toStrictEqual([{ path: '/api/skills' }])
      await flushReads(allSkills)
      await waitSkillOperation(operation({ status: 'succeeded', result: [success] }), new AbortController().signal)
      expect(localChanges).toStrictEqual([{ path: '/api/skills' }])
      await flushReads(allSkills)
      await waitSkillOperation(operation({ kind: 'checking', status: 'succeeded', result: [success] }), new AbortController().signal)
      expect(localChanges).toStrictEqual([])
      await flushReads([])

      const lateCommit = deferred<Response>()
      const enteredPoll = deferred<void>()
      globalThis.fetch = async (url, init) => {
        if (String(url).includes('/skills/operations/')) { enteredPoll.resolve(); return lateCommit.promise }
        return localFetch(url, init)
      }
      const abortObserver = new AbortController()
      const cancelledProgress: string[] = []
      const cancelledApplying = waitSkillOperation(operation(), abortObserver.signal,
        (row) => { cancelledProgress.push(row.status) })
      try {
        await enteredPoll.promise
        abortObserver.abort()
        lateCommit.resolve(response(operation({ status: 'succeeded', result: [success] })))
        await expect(cancelledApplying).rejects.toMatchObject({ name: 'AbortError' })
        await expect(waitSkillOperation(operation({ status: 'succeeded', result: [success] }), abortObserver.signal)).rejects.toMatchObject({ name: 'AbortError' })
        expect(cancelledProgress).toStrictEqual(['queued'])
        expect(localChanges).toStrictEqual([{ path: '/api/skills' }, { path: '/api/skills' }])
        await flushReads(allSkills)
      } finally {
        abortObserver.abort()
        lateCommit.resolve(response(operation({ status: 'succeeded', result: [success] })))
        await cancelledApplying.catch(() => {})
      }
      const committed = new Set<string>()
      notifySkillCommits(operation({ status: 'cancelled', result: [success, failed] }), committed)
      notifySkillCommits(operation({ status: 'cancelled', result: [success, failed] }), committed)
      expect(localChanges).toStrictEqual([{ path: '/api/skills' }])
      await flushReads(allSkills)

      globalThis.fetch = localFetch
      writeData = { id: 'one', name: 'renamed' }
      await api.updateProject('one', { name: 'renamed' })
      expect(localChanges).toStrictEqual([{ path: '/api/projects/one' }])
      await flushReads([])
      await api.createProject({ name: 'created' })
      expect(localChanges).toStrictEqual([{ path: '/api/projects' }])
      await flushReads([])
      expect(localRevalidations).toBe(2)
    } finally {
      stopLocalChanges()
      queue.dispose()
      stopWatched.forEach((stop) => stop())
    }
  })

  it('bounds continuous notices and clears both timers on disposal', () => {
    browserWindow()
    let boundedRefreshes = 0
    const boundedQueue = createServerChangeQueue(() => { boundedRefreshes++ })
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      for (let i = 0; i < 20; i++) {
        boundedQueue.enqueue({ path: '/api/projects/one' })
        vi.advanceTimersByTime(100)
      }
      expect(boundedRefreshes).toBe(2)
      boundedQueue.enqueue({ path: '/api/projects/one' })
      boundedQueue.dispose()
      vi.advanceTimersByTime(1000)
      expect(boundedRefreshes).toBe(2)
    } finally {
      boundedQueue.dispose()
      vi.useRealTimers()
    }
  })

  it('leaves no pending refreshes after queue disposal and local observer unsubscription', async () => {
    browserWindow()
    const stops = watched.map(([kind, scope]) => subscribeResource(kind, scope, () => {}))
    let revalidations = 0
    const queue = createServerChangeQueue(() => { revalidations++ })
    const changes: ApiChange[] = []
    const stopChanges = subscribeApiChanges((change) => { changes.push(change); queue.enqueue(change) })
    const reads: string[] = []
    const projectSkill = { ...skill, scope: 'project:one' as const, enabled: false }
    globalThis.fetch = async (url, init) => {
      if ((init?.method ?? 'GET') !== 'GET') return envelope(projectSkill)
      const parsed = new URL(String(url), 'http://127.0.0.1:8000')
      reads.push(parsed.pathname + parsed.search)
      return envelope(parsed.pathname.endsWith('settings') ? {} : [])
    }
    const flushReads = () => flushQueuedReads(queue, reads, changes, [])
    try {
      // Recreate the project-commit baseline without sharing another test's state.
      await api.updateProject('one', { name: 'renamed' })
      await flushReads()
      await api.createProject({ name: 'created' })
      await flushReads()
      expect(revalidations).toBe(2)
      queue.enqueue({ path: '/api/skills' })
      queue.dispose()
      await flushReads()
      stopChanges()
      await api.updateSkill(skill.id, { enabled: true })
      expect(changes).toStrictEqual([])
      await flushReads()
      expect(revalidations).toBe(2)
    } finally {
      stopChanges()
      queue.dispose()
      stops.forEach((stop) => stop())
    }
  })
})
