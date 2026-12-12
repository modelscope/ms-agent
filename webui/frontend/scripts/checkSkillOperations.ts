import assert from 'node:assert/strict'
import { waitSkillOperation, SkillOperationError, notifySkillCommits } from '../app/lib/skillManagement'
import { mock } from 'node:test'
import type { McpHealth, Scope, Skill, SkillItemResult, SkillOperation } from '../app/lib/types'
import { api, invalidateSkillSettings, subscribeApiChanges, type ApiChange } from '../app/lib/api'
import { clearResources, getResourceSnapshot, invalidateResources, loadResourceSnapshot, refreshResource, seedResource, subscribeResource, useAgentSettings, useModels, useProviders, useSearchSettings, useSkills } from '../app/lib/resources'
import { getMcpHealthSnapshot, invalidateMcpHealth, subscribeMcpHealth, sweepMcpHealth, testMcpHealth } from '../app/lib/mcpHealth'
import { applyServerChanges, createServerChangeQueue } from '../app/lib/serverEvents'
import { dispatchMcpSkillChanged, dispatchModelsChanged, dispatchWorkspaceChanged, matchesSettingsChange } from '../app/lib/events'
import { createElement } from 'react'
import { renderToString } from 'react-dom/server'
import { createMemoryRouter, RouterProvider } from 'react-router'

// Exercise the real API decoder and polling lifecycle with controlled HTTP
// responses. No timing-dependent UI assertions or production test switches.
const originalFetch = globalThis.fetch
const timeout = setTimeout(() => { throw new Error('Skill operation checks timed out') }, 15_000)
const success: SkillItemResult = { item_id: 'first', status: 'succeeded' }
const failed: SkillItemResult = {
  item_id: 'second', status: 'failed',
  error: { code: 'NAME_CONFLICT', message: 'Already present' }
}
function operation(overrides: Partial<SkillOperation<SkillItemResult[]>> = {}) {
  return {
    id: 'test-operation', kind: 'applying', status: 'queued', result: null,
    error: null, completed: 0, total: null, ...overrides
  } satisfies SkillOperation<SkillItemResult[]>
}
function response(row: SkillOperation<SkillItemResult[]>) {
  return Response.json({ code: 0, message: 'success', data: row })
}
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((accept) => { resolve = accept })
  return { promise, resolve }
}

try {
  // A first item must become visible while the second is still running. A
  // partial completion keeps both independent results instead of throwing.
  const observed: SkillOperation<SkillItemResult[]>[] = []
  const progress = deferred<void>()
  const finish = deferred<Response>()
  let requests = 0
  let settled = false
  globalThis.fetch = async () => ++requests === 1
    ? response(operation({
        status: 'running', result: [success], completed: 1, total: 2
      }))
    : finish.promise
  const pending = waitSkillOperation(operation(), new AbortController().signal,
    (row) => {
      observed.push(row)
      if (row.completed === 1) progress.resolve()
    }).then((result) => { settled = true; return result })
  await progress.promise
  assert.equal(settled, false)
  assert.equal(observed.at(-1)?.result?.[0].status, 'succeeded')
  finish.resolve(response(operation({
    status: 'partial', result: [success, failed], completed: 2, total: 2
  })))
  assert.deepEqual(await pending, [success, failed])
  assert.deepEqual(observed.map((r) => r.status), ['queued', 'running', 'partial'])
  console.log('PASS progress is published before partial completion')

  // Cancellation during a pending GET must suppress its late progress. This
  // prevents closing and reopening an install modal from receiving old state.
  const entered = deferred<void>()
  const late = deferred<Response>()
  const controller = new AbortController()
  const lateObserved: string[] = []
  globalThis.fetch = async () => { entered.resolve(); return late.promise }
  const cancelled = waitSkillOperation(operation(), controller.signal,
    (row) => { lateObserved.push(row.status) })
  await entered.promise
  controller.abort()
  late.resolve(response(operation({ status: 'succeeded', result: [success] })))
  await assert.rejects(cancelled, { name: 'AbortError' })
  assert.deepEqual(lateObserved, ['queued'])
  console.log('PASS cancelled observers ignore in-flight responses')

  // A response to an already-cancelled launch must not publish or start polling.
  requests = 0
  globalThis.fetch = async () => { requests++; throw new Error('Unexpected GET') }
  const preCancelled = new AbortController()
  preCancelled.abort()
  await assert.rejects(
    waitSkillOperation(operation(), preCancelled.signal, () => assert.fail('Late launch')),
    { name: 'AbortError' }
  )
  assert.equal(requests, 0)
  console.log('PASS cancellation before observation starts')

  // Fast operations can already be complete in the POST response.
  const fastObserved: string[] = []
  const fast = await waitSkillOperation(
    operation({ status: 'succeeded', result: [success], completed: 1, total: 1 }),
    new AbortController().signal, (row) => { fastObserved.push(row.status) }
  )
  assert.deepEqual(fast, [success])
  assert.deepEqual(fastObserved, ['succeeded'])
  assert.equal(requests, 0)
  console.log('PASS immediate completion publishes the final result')

  const aborted = operation({ status: 'cancelled', result: [success] })
  await assert.rejects(
    waitSkillOperation(aborted, new AbortController().signal),
    (error: unknown) => error instanceof SkillOperationError && error.detail.code === 'INTERRUPTED'
  )
  await assert.rejects(
    waitSkillOperation(operation({
      status: 'failed', error: { code: 'PLAN_STALE', message: 'Review again' }
    }), new AbortController().signal),
    (error: unknown) => error instanceof SkillOperationError && error.detail.code === 'PLAN_STALE'
  )
  console.log('PASS cancellation and operation errors remain distinct from item failures')

  const hangingController = new AbortController()
  const hangingEntered = deferred<void>()
  globalThis.fetch = async (_url, init) => new Promise<Response>((_resolve, reject) => {
    init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
    hangingEntered.resolve()
  })
  const hanging = waitSkillOperation(operation(), hangingController.signal)
  await hangingEntered.promise
  hangingController.abort()
  await assert.rejects(hanging, { name: 'AbortError' })
  console.log('PASS cancellation aborts an HTTP request that never replies')

  const now = Date.now
  let clockReads = 0
  Date.now = () => now() + (++clockReads > 1 ? 299_990 : 0)
  try {
    await assert.rejects(waitSkillOperation(operation(), new AbortController().signal),
      (error: unknown) => error instanceof SkillOperationError && error.detail.message === 'Timed out')
  } finally { Date.now = now }
  console.log('PASS deadline aborts an HTTP request that never replies')
} finally {
  clearTimeout(timeout)
  globalThis.fetch = originalFetch
}

const skill: Skill = { id: 'fixture', name: 'fixture', scope: 'global', kind: 'bundle',
  content: 'first', enabled: true, created_at: '', origin: 'managed', removable: true }
const envelope = (data: unknown) => Response.json({ code: 0, message: 'success', data })
try {
  let calls = 0
  globalThis.fetch = async () => { calls++; return envelope([skill]) }
  function Probe() {
    const { items } = useSkills('global')
    return createElement('p', null, items?.[0].content)
  }
  const router = createMemoryRouter([{ id: 'layouts/app', path: '/', element: createElement(Probe), loader: () => ({}) }], {
    hydrationData: { loaderData: { 'layouts/app': { globalSkills: [skill], globalMcps: [] } } }
  })
  assert.match(renderToString(createElement(RouterProvider, { router })), /first/)
  router.dispose()
  assert.equal(calls, 0, 'SSR uses its own loader snapshot without populating a shared request cache')
  console.log('PASS SSR resource snapshots need no additional request')

  function CatalogProbe() {
    const providers = useProviders().items
    const models = useModels().items
    const settings = useAgentSettings().items
    const search = useSearchSettings().items
    return createElement('p', null, [providers?.[0].name, models?.[0].name,
      settings?.default_memory_backend, search?.enabled].join('|'))
  }
  const catalogRouter = createMemoryRouter([{ id: 'layouts/app', path: '/', element: createElement(CatalogProbe) }], {
    hydrationData: { loaderData: { 'layouts/app': {
      providers: [{ name: 'provider' }], models: [{ name: 'model' }],
      agentSettings: { default_memory_backend: 'file' }, searchSettings: { enabled: true }
    } } }
  })
  assert.match(renderToString(createElement(RouterProvider, { router: catalogRouter })), /provider\|model\|file\|true/)
  catalogRouter.dispose()
  assert.equal(calls, 0)
  console.log('PASS model and settings consumers reuse SSR catalog snapshots')

  const ssrChanges: ApiChange[] = []
  const stopSsrChanges = subscribeApiChanges((change) => { ssrChanges.push(change) })
  try {
    globalThis.fetch = async () => envelope(skill)
    await api.updateSkill(skill.id, { enabled: false })
    assert.deepEqual(ssrChanges, [], 'SSR writes never notify another request’s resource consumers')
  } finally { stopSsrChanges() }
  console.log('PASS SSR API writes do not publish browser changes')

  clearResources()
  seedResource('skills', 'global', [skill])
  getResourceSnapshot('skills', 'project:one')
  const oldGlobalLoad = deferred<Response>()
  const oldProjectLoad = deferred<Response>()
  calls = 0
  globalThis.fetch = async (url) => {
    calls++
    if (calls === 1) return oldGlobalLoad.promise
    if (calls === 2) return oldProjectLoad.promise
    assert.match(String(url), /skills\?scope=global$/)
    return envelope([{ ...skill, content: calls === 3 ? 'shared-refresh' : 'navigation' }])
  }
  const oldRoute = loadResourceSnapshot(async () => {
    const [globalSkills, skills] = await Promise.all([
      api.listSkills('global', { fresh: true }), api.listSkills('project:one', { fresh: true })
    ])
    return { globalSkills, skills }
  })
  const stopLoaderSkills = subscribeResource('skills', 'global', () => {})
  try {
    // Refreshes without invalidation must also supersede earlier loaders.
    await refreshResource('skills', 'global')
    oldGlobalLoad.resolve(envelope([{ ...skill, content: 'old-route' }]))
    oldProjectLoad.resolve(envelope([{ ...skill, scope: 'project:one', content: 'project-loader' }]))
    const loaded = await oldRoute
    assert.equal(loaded.resourceVersions['skills:global'], 1, 'versions are captured before awaiting the loader')
    seedResource('skills', 'global', loaded.globalSkills, loaded.resourceVersions['skills:global'])
    seedResource('skills', 'project:one', loaded.skills, loaded.resourceVersions['skills:project:one'])
    assert.equal(getResourceSnapshot('skills', 'global').items?.[0].content, 'shared-refresh')
    assert.equal(getResourceSnapshot('skills', 'project:one').items?.[0].content, 'project-loader')
    assert.equal(calls, 3, 'rejecting an old loader and accepting an unaffected scope need no extra GET')

    const navigation = await loadResourceSnapshot(async () => ({ globalSkills: await api.listSkills('global', { fresh: true }) }))
    seedResource('skills', 'global', navigation.globalSkills, navigation.resourceVersions['skills:global'])
    seedResource('skills', 'global', navigation.globalSkills, navigation.resourceVersions['skills:global'])
    assert.equal(getResourceSnapshot('skills', 'global').items?.[0].content, 'navigation')
    assert.equal(getResourceSnapshot('skills', 'project:one').items?.[0].content, 'project-loader')
    assert.equal(calls, 4, 'a later navigation seeds new data without a duplicate list request')
    console.log('PASS late route loaders cannot roll back refreshes, while later navigation and other scopes still seed')
  } finally { stopLoaderSkills() }

  for (const kind of ['skills', 'mcps', 'providers', 'models', 'agentSettings', 'searchSettings'] as const) {
    clearResources()
    const scope: Scope = kind === 'skills' || kind === 'mcps' ? 'project:first-visit' : 'global'
    const oldLoad = deferred<unknown>()
    const loader = loadResourceSnapshot(async () => ({ items: await oldLoad.promise }), [{ kind, scope }])
    invalidateResources({ kind, scopes: [scope] })
    const oldItems = kind.endsWith('Settings') ? { enabled: false } : [{ id: 'old-before-mutation' }]
    oldLoad.resolve(oldItems)
    const loaded = await loader
    seedResource(kind, scope, loaded.items as Parameters<typeof seedResource<typeof kind>>[2], loaded.resourceVersions[`${kind}:${scope}`])
    assert.equal(getResourceSnapshot(kind, scope).items, null, 'a first-visit loader cannot seed after an intervening change')
    globalThis.fetch = async () => envelope(kind.endsWith('Settings') ? { enabled: true } : [{ id: 'after-mutation' }])
    await refreshResource(kind, scope)
    assert.notDeepEqual(getResourceSnapshot(kind, scope).items, oldItems)
  }
  console.log('PASS first-visit loaders register all resource kinds before changes can invalidate them')

  clearResources()
  calls = 0
  const pendingList = deferred<Response>()
  globalThis.fetch = async () => { calls++; return pendingList.promise }
  const stopSeededSkills = subscribeResource('skills', 'global', () => {})
  try {
    const pendingRefresh = refreshResource('skills', 'global')
    const seeded = [{ ...skill, content: 'loader-first' }]
    seedResource('skills', 'global', seeded)
    pendingList.resolve(envelope([{ ...skill, content: 'pending-old-get' }]))
    await pendingRefresh
    assert.deepEqual(getResourceSnapshot('skills', 'global'), { items: seeded, refreshing: false, failed: false })
    assert.equal(calls, 1, 'a successful seed supersedes a pending GET without scheduling another GET')
    console.log('PASS loader seeds win over older pending resource GETs without duplicate requests')
  } finally { stopSeededSkills() }

  clearResources()
  calls = 0
  const first = deferred<Response>()
  globalThis.fetch = async () => { calls++; return first.promise }
  const a = refreshResource('skills', 'global')
  const b = refreshResource('skills', 'global')
  assert.equal(a, b)
  assert.equal(calls, 1)
  first.resolve(envelope([skill]))
  await a
  assert.equal(getResourceSnapshot('skills', 'global').items?.[0].content, 'first')
  console.log('PASS concurrent list consumers share one request and snapshot')

  calls = 0
  const stopSkills = subscribeResource('skills', 'global', () => {})
  const stopProject = subscribeResource('skills', 'project:test', () => {})
  const stopMcps = subscribeResource('mcps', 'global', () => {})
  const refreshed = deferred<void>()
  globalThis.fetch = async (url) => {
    calls++
    assert.match(String(url), /skills\?scope=global$/)
    return envelope([{ ...skill, content: 'updated' }])
  }
  const stopUpdated = subscribeResource('skills', 'global', () => {
    if (getResourceSnapshot('skills', 'global').items?.[0].content === 'updated') refreshed.resolve()
  })
  invalidateResources({ kind: 'skills', scopes: ['global'] })
  await refreshed.promise
  await refreshResource('skills', 'global')
  assert.equal(calls, 1)
  stopSkills(); stopProject(); stopMcps(); stopUpdated()
  console.log('PASS skill changes do not fetch other scopes or MCPs')

  clearResources()
  const old = deferred<Response>()
  const fresh = deferred<void>()
  calls = 0
  globalThis.fetch = async () => ++calls === 1 ? old.promise : envelope([{ ...skill, content: 'newest' }])
  const stopFresh = subscribeResource('skills', 'global', () => {
    if (getResourceSnapshot('skills', 'global').items?.[0].content === 'newest') fresh.resolve()
  })
  const stale = refreshResource('skills', 'global')
  invalidateResources({ kind: 'skills', scopes: ['global'] })
  old.resolve(envelope([{ ...skill, content: 'stale' }]))
  await stale
  await fresh.promise
  await refreshResource('skills', 'global')
  assert.equal(calls, 2)
  assert.equal(getResourceSnapshot('skills', 'global').items?.[0].content, 'newest')
  stopFresh()
  console.log('PASS changes during a request cannot publish stale data')

  globalThis.fetch = async () => Response.json({ code: 500, message: 'failed' }, { status: 500 })
  await assert.rejects(refreshResource('skills', 'global'))
  assert.equal(getResourceSnapshot('skills', 'global').failed, true)
  assert.equal(getResourceSnapshot('skills', 'global').items?.[0].content, 'newest')
  console.log('PASS list failures retain the last successful snapshot')

  calls = 0
  invalidateSkillSettings()
  globalThis.fetch = async () => { calls++; return envelope({ auto_check: false }) }
  await Promise.all([api.skillManagementSettings(), api.skillManagementSettings()])
  await api.skillManagementSettings()
  assert.equal(calls, 1)
  invalidateSkillSettings()
  await api.skillManagementSettings()
  assert.equal(calls, 2)
  console.log('PASS management settings are reused until invalidated')

  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, 'window')
  Object.defineProperty(globalThis, 'window', { configurable: true, value: {} })
  try {
    calls = 0
    invalidateSkillSettings()
    const oldSettings = deferred<Response>()
    globalThis.fetch = async () => ++calls === 1
      ? oldSettings.promise : envelope({ auto_check: true })
    const beforeChange = api.skillManagementSettings()
    invalidateSkillSettings()
    const afterChange = api.skillManagementSettings()
    assert.equal(calls, 2)
    assert.equal((await afterChange).auto_check, true)
    oldSettings.resolve(envelope({ auto_check: false }))
    await beforeChange
    assert.equal((await api.skillManagementSettings()).auto_check, true)

    calls = 0
    const oldList = deferred<Response>()
    globalThis.fetch = async () => ++calls === 1
      ? oldList.promise : envelope([{ ...skill, content: 'after-mutation' }])
    const directList = api.listSkills('project:direct-request')
    const stopDirect = subscribeResource('skills', 'project:direct-request', () => {})
    try {
      invalidateResources({ kind: 'skills', scopes: ['project:direct-request'] })
      await refreshResource('skills', 'project:direct-request')
      assert.equal(calls, 2)
      oldList.resolve(envelope([skill]))
      await directList
      assert.equal(getResourceSnapshot('skills', 'project:direct-request').items?.[0].content, 'after-mutation')
    } finally {
      stopDirect()
    }
    console.log('PASS resource mutations cannot join a pre-change direct GET')
  } finally {
    if (originalWindow) Object.defineProperty(globalThis, 'window', originalWindow)
    else Reflect.deleteProperty(globalThis, 'window')
  }
  console.log('PASS invalidated settings never reuse a pre-change request')

  const health: McpHealth = {
    id: 'fixture-mcp', name: 'fixture-mcp', scope: 'global', healthy: true,
    level: 'connection', checked_at: Date.now() / 1000, expires_at: Date.now() / 1000 + 120
  }
  globalThis.fetch = async () => envelope(health)
  await testMcpHealth(health.id)
  const newHealth = deferred<Response>()
  globalThis.fetch = async () => newHealth.promise
  const forcedSweep = sweepMcpHealth(true)
  assert.equal(getMcpHealthSnapshot().rows[health.id], undefined)
  newHealth.resolve(envelope([{ ...health, level: 'command', healthy: false }]))
  await forcedSweep
  assert.equal(getMcpHealthSnapshot().rows[health.id].healthy, false)
  console.log('PASS force refresh clears invalidated verdicts without merging old-generation results')

  globalThis.fetch = async () => envelope(health)
  await testMcpHealth(health.id)
  globalThis.fetch = async () => { throw new Error('Simulated health request failure') }
  await sweepMcpHealth(true)
  assert.deepEqual(getMcpHealthSnapshot(), { rows: {}, sweeping: false })
  globalThis.fetch = async () => envelope([health])
  await sweepMcpHealth()
  assert.equal(getMcpHealthSnapshot().rows[health.id].healthy, true)
  invalidateMcpHealth()
  assert.deepEqual(getMcpHealthSnapshot(), { rows: {}, sweeping: false })
  await sweepMcpHealth()
  assert.equal(getMcpHealthSnapshot().rows[health.id].healthy, true)
  console.log('PASS failed and unmounted invalidations never expose an old healthy verdict and remain retryable')

  const stopHealth = subscribeMcpHealth(() => {})
  calls = 0
  const oldHealth = deferred<Response>()
  globalThis.fetch = async () => ++calls === 1
    ? oldHealth.promise : envelope([{ ...health, healthy: false }])
  const beforeUnmount = sweepMcpHealth(true)
  stopHealth()
  invalidateMcpHealth()
  const stopRemounted = subscribeMcpHealth(() => {})
  try {
    const remounted = sweepMcpHealth()
    oldHealth.resolve(envelope([health]))
    await Promise.all([beforeUnmount, remounted])
    await sweepMcpHealth()
    assert.equal(calls, 2)
    assert.equal(getMcpHealthSnapshot().sweeping, false)
    assert.equal(getMcpHealthSnapshot().rows[health.id].healthy, false)
  } finally {
    stopRemounted()
  }
  console.log('PASS remount during invalidation finishes with a fresh health sweep')

  calls = 0
  const accepted = deferred<Response>()
  globalThis.fetch = async () => { calls++; return accepted.promise }
  const autoA = api.checkSkillUpdates('project:dedup')
  const autoB = api.checkSkillUpdates('project:dedup')
  assert.equal(autoA, autoB)
  accepted.resolve(envelope(operation()))
  await autoA
  await api.checkSkillUpdates('project:dedup')
  assert.equal(calls, 1)
  globalThis.fetch = async () => { calls++; return envelope(operation()) }
  await api.checkSkillUpdates('project:dedup', true)
  await api.checkSkillUpdates('project:dedup')
  assert.equal(calls, 2, 'forced checks are not suppressed, and suppress redundant background work')
  await api.checkSkillUpdates('project:another')
  assert.equal(calls, 3)
  console.log('PASS update admission deduplicates by scope without suppressing forced checks')

  clearResources()
  const eventWindow = Object.getOwnPropertyDescriptor(globalThis, 'window')
  Object.defineProperty(globalThis, 'window', { configurable: true, value: new EventTarget() })
  const catalogKinds = ['providers', 'models', 'agentSettings', 'searchSettings', 'memoryProviders', 'skills', 'mcps'] as const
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
    assert.deepEqual(reads, [])
    applyServerChanges([
      ['/api/models/fixture', null], ['/api/agent-settings', null]
    ], revalidate)
    await Promise.all([refreshResource('models', 'global'), refreshResource('agentSettings', 'global'), refreshResource('memoryProviders', 'global')])
    assert.deepEqual(reads.sort(), ['/api/agent-settings', '/api/memory/providers', '/api/models'])
    assert.equal(revalidations, 0)
    console.log('PASS coalesced model/settings SSE refreshes each resource once without route reload')

    reads.length = 0
    applyServerChanges([['/api/providers/fixture', null], ['/api/models/fixture', null]], revalidate)
    await Promise.all(['providers', 'models', 'agentSettings', 'memoryProviders'].map((kind) =>
      refreshResource(kind as 'providers' | 'models' | 'agentSettings' | 'memoryProviders', 'global')))
    assert.deepEqual(reads.sort(), ['/api/agent-settings', '/api/memory/providers', '/api/models', '/api/providers'])
    assert.equal(revalidations, 0)
    console.log('PASS provider changes do not refresh skills, workspace or search settings')

    reads.length = 0
    applyServerChanges([['/api/projects/one/workspace/files', null], ['/api/projects/one/workspace/file', null]], revalidate)
    await refreshResource('workspace', 'project:one')
    assert.deepEqual(reads, ['/api/projects/one/workspace/files'])
    assert.equal(revalidations, 0)
    console.log('PASS workspace SSE refreshes only its project once')

    reads.length = 0
    applyServerChanges([['/api/search-settings', null]], revalidate)
    await refreshResource('searchSettings', 'global')
    assert.deepEqual(reads, ['/api/search-settings'])
    assert.equal(revalidations, 0)
    reads.length = 0
    dispatchMcpSkillChanged()
    await Promise.all([refreshResource('skills', 'global'), refreshResource('mcps', 'global')])
    assert.deepEqual(reads.sort(), ['/api/mcps', '/api/skills'])
    console.log('PASS search and default MCP/skill notifications leave unrelated caches untouched')

    reads.length = 0
    applyServerChanges([
      ['/api/instructions', new Set(['project:one'])],
      ['/api/profile', null], ['/api/projects/one/memory/doc', null], ['/api/memory/check', null]
    ], revalidate)
    assert.equal(revalidations, 0)
    assert.deepEqual(reads, [])
    applyServerChanges([['/api/projects/one', null], ['/api/sessions/session-id', null]], revalidate)
    applyServerChanges([['/api/unknown-resource', null]], revalidate)
    assert.equal(revalidations, 2)
    assert.equal(matchesSettingsChange({ kind: 'instructions', scopes: ['project:one'] }, ['instructions'], 'project:one'), true)
    assert.equal(matchesSettingsChange({ kind: 'instructions', scopes: ['project:two'] }, ['instructions'], 'project:one'), false)
    assert.equal(matchesSettingsChange({ kind: 'searchSettings' }, ['memory'], 'project:one'), false)
    assert.equal(matchesSettingsChange({ refresh: false }, ['memory']), false)
    assert.equal(matchesSettingsChange({}, ['memory'], 'project:one'), true)
    console.log('PASS scoped settings filters retain metadata and unknown-resource route refreshes')

    reads.length = 0
    applyServerChanges([['/api/sessions/session-id/model', null]], revalidate)
    await refreshResource('agentSettings', 'global')
    assert.deepEqual(reads, ['/api/agent-settings'])
    assert.equal(revalidations, 3)
    console.log('PASS session model changes refresh the shared new-chat default')

    reads.length = 0
    applyServerChanges([
      ['/api/sessions/session-id/thinking', null], ['/api/models/fixture', null],
      ['/api/sessions/session-id/model', null]
    ], revalidate)
    await Promise.all([refreshResource('models', 'global'), refreshResource('agentSettings', 'global'), refreshResource('memoryProviders', 'global')])
    assert.deepEqual(reads.sort(), ['/api/agent-settings', '/api/memory/providers', '/api/models'])
    assert.equal(revalidations, 4)
    console.log('PASS session thinking changes refresh the shared catalog without duplicate reads')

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
      assert.deepEqual(reads.sort(), [
        '/api/providers', '/api/models', '/api/agent-settings', '/api/search-settings',
        '/api/memory/providers', '/api/skills', '/api/mcps',
        '/api/projects/one/workspace/files', '/api/projects/two/workspace/files'
      ].sort())
      assert.deepEqual(notices, ['settings', 'workspace'])
      assert.equal(revalidations, 5)
      console.log('PASS queue overflow resynchronizes every subscribed scope and uncached widget')
    } finally {
      window.removeEventListener('msa:project-settings-changed', settingsNotice)
      window.removeEventListener('msa:workspace-changed', workspaceNotice)
    }
  } finally {
    stops.forEach((stop) => stop())
    if (eventWindow) Object.defineProperty(globalThis, 'window', eventWindow)
    else Reflect.deleteProperty(globalThis, 'window')
  }

  clearResources()
  const localWindow = Object.getOwnPropertyDescriptor(globalThis, 'window')
  Object.defineProperty(globalThis, 'window', { configurable: true, value: new EventTarget() })
  const watched: [Parameters<typeof subscribeResource>[0], Scope][] = [
    ...(['providers', 'models', 'agentSettings', 'searchSettings', 'memoryProviders'] as const)
      .map((kind): [typeof kind, Scope] => [kind, 'global']),
    ...(['global', 'project:one', 'project:two'] as const)
      .flatMap((scope): [Parameters<typeof subscribeResource>[0], Scope][] => [['skills', scope], ['mcps', scope]]),
    ['workspace', 'project:one'], ['workspace', 'project:two']
  ]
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
    // Explicit refreshes would mask missing local notifications.
    async function flushReads(expected: string[]) {
      assert.deepEqual(reads, [], 'writes only enqueue until the shared queue flushes')
      queue.flush()
      assert.deepEqual([...reads].sort(), [...expected].sort())
      const pending = watched.filter(([kind, scope]) => getResourceSnapshot(kind, scope).refreshing)
        .map(([kind, scope]) => refreshResource(kind, scope))
      assert.equal(pending.length, expected.length)
      await Promise.all(pending)
      assert.deepEqual([...reads].sort(), [...expected].sort(), 'settling a batch cannot schedule extra GETs')
      reads.length = 0
      localChanges.length = 0
    }
    const allSkills = ['/api/skills?scope=global', '/api/skills?scope=project%3Aone', '/api/skills?scope=project%3Atwo']
    const projectSkill = { ...skill, scope: 'project:one' as const, enabled: false }
    writeData = projectSkill
    await api.updateSkill(skill.id, { enabled: false })
    assert.deepEqual(localChanges, [{ path: '/api/skills/fixture', scopes: ['project:one'] }])
    await flushReads(['/api/skills?scope=project%3Aone'])

    writeData = skill
    await api.createSkill({ name: skill.name, scope: 'global', kind: 'bundle', content: skill.content, enabled: true })
    assert.deepEqual(localChanges, [{ path: '/api/skills', scopes: undefined }])
    await flushReads(allSkills)

    const sourceId = 'src::' + Buffer.from('project:one\x1ffixture').toString('base64url')
    writeStatus = 204
    await api.deleteSkill(sourceId)
    assert.deepEqual(localChanges, [{ path: `/api/skills/${encodeURIComponent(sourceId)}`, scopes: ['project:one'] }])
    await flushReads(['/api/skills?scope=project%3Aone'])
    await api.deleteSkill('legacy-unknown-scope')
    assert.deepEqual(localChanges, [{ path: '/api/skills/legacy-unknown-scope', scopes: undefined }])
    await flushReads(allSkills)
    console.log('PASS skill toggle/create/delete refresh without SSE, with safe broad global and unknown-ID fallbacks')

    writeStatus = 200
    writeData = []
    await api.replaceMcps('project:one', [])
    assert.deepEqual(localChanges, [{ path: '/api/mcps', scopes: ['project:one'] }])
    await flushReads(['/api/mcps?scope=project%3Aone'])
    const mcpId = Buffer.from('project:two\x1ffixture').toString('base64url')
    writeStatus = 204
    await api.deleteMcp(mcpId)
    assert.deepEqual(localChanges, [{ path: `/api/mcps/${mcpId}`, scopes: ['project:two'] }])
    await flushReads(['/api/mcps?scope=project%3Atwo'])
    console.log('PASS empty MCP replacement and bodyless deletion retain precise scopes without touching skills')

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
    assert.equal(localRevalidations, 0)
    console.log('PASS local model/provider/settings/workspace writes refresh only their dependent resources')

    const settingsChanges: unknown[] = []
    const onSettings = (event: Event) => { settingsChanges.push((event as CustomEvent).detail) }
    window.addEventListener('msa:project-settings-changed', onSettings)
    try {
      await api.putInstruction('project:one', 'new instructions', '')
      assert.deepEqual(localChanges, [{ path: '/api/instructions', scopes: ['project:one'] }])
      await flushReads([])
      await api.putProfile({ description: 'new profile' })
      await flushReads([])
      assert.deepEqual(settingsChanges, [
        { kind: 'instructions', scopes: ['project:one'] }, { kind: 'profile', scopes: undefined }
      ])
    } finally { window.removeEventListener('msa:project-settings-changed', onSettings) }
    console.log('PASS local instruction/profile writes notify uncached widgets without fetching unrelated lists')

    writeData = projectSkill
    await api.updateSkill(skill.id, { enabled: true })
    // API and SSE changes must union scopes instead of duplicating reads.
    queue.enqueue({ path: '/api/skills/fixture', scopes: ['project:one', 'project:two'] })
    queue.enqueue({ path: '/api/skills/another', scopes: ['project:one'] })
    await flushReads(['/api/skills?scope=project%3Aone', '/api/skills?scope=project%3Atwo'])
    await api.updateSkill(skill.id, { enabled: false })
    queue.enqueue({ path: '/api/skills/fixture' })
    queue.enqueue({ path: '/api/skills/fixture', scopes: ['project:two'] })
    await flushReads(allSkills)
    console.log('PASS local writes and same-batch SSE coalesce to one GET per scope; broad changes dominate')

    const localFetch = globalThis.fetch
    try {
      globalThis.fetch = async () => Response.json({ code: 500, message: 'failed', data: null }, { status: 500 })
      await assert.rejects(api.updateSkill(skill.id, { enabled: false }), { status: 500 })
      globalThis.fetch = async () => Response.json({ code: 409, message: 'conflict', data: null })
      await assert.rejects(api.createSkill({ name: skill.name, scope: 'global', kind: 'bundle', content: '', enabled: true }), { code: 409 })
      globalThis.fetch = async () => { throw new Error('offline') }
      await assert.rejects(api.deleteMcp(mcpId), { status: 0 })
    } finally { globalThis.fetch = localFetch }
    assert.deepEqual(localChanges, [])
    await flushReads([])
    writeStatus = 202
    writeData = operation()
    await api.applySkillPlan('plan', 'request')
    await api.inspectSkillSource('project:one', 'source')
    await api.prepareSkillInstall('project:one', 'snapshot', ['candidate'])
    assert.deepEqual(localChanges, [], '202 only admits work and must not announce committed resources')
    await flushReads([])
    writeStatus = 200
    await api.cancelSkillOperation('test-operation')
    assert.deepEqual(localChanges, [], 'operation control responses are not resource commits')
    await flushReads([])
    console.log('PASS HTTP/envelope/network failures and asynchronous admissions do not refresh resources')

    // Repeating an already committed item must not trigger another refresh.
    const finalOperation = deferred<Response>()
    globalThis.fetch = async (url, init) => String(url).includes('/skills/operations/')
      ? finalOperation.promise : localFetch(url, init)
    const applyingObserved: string[] = []
    const applying = waitSkillOperation(operation({ status: 'running', result: [success], completed: 1, total: 1 }),
      new AbortController().signal, (row) => { applyingObserved.push(row.status) })
    assert.deepEqual(localChanges, [{ path: '/api/skills' }])
    await flushReads(allSkills)
    finalOperation.resolve(response(operation({ status: 'succeeded', result: [success], completed: 1, total: 1 })))
    assert.deepEqual(await applying, [success])
    assert.deepEqual(applyingObserved, ['running', 'succeeded'])
    assert.deepEqual(localChanges, [])
    await flushReads([])
    await waitSkillOperation(operation({ status: 'partial', result: [success, failed] }), new AbortController().signal)
    assert.deepEqual(localChanges, [{ path: '/api/skills' }], 'partial batches still publish their committed items')
    await flushReads(allSkills)
    await waitSkillOperation(operation({ status: 'succeeded', result: [success] }), new AbortController().signal)
    assert.deepEqual(localChanges, [{ path: '/api/skills' }])
    await flushReads(allSkills)
    await waitSkillOperation(operation({ kind: 'checking', status: 'succeeded', result: [success] }), new AbortController().signal)
    assert.deepEqual(localChanges, [])
    await flushReads([])
    console.log('PASS applying partial/immediate successes notify broadly once per item, but non-applying results do not')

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
    await enteredPoll.promise
    abortObserver.abort()
    lateCommit.resolve(response(operation({ status: 'succeeded', result: [success] })))
    await assert.rejects(cancelledApplying, { name: 'AbortError' })
    await assert.rejects(waitSkillOperation(operation({ status: 'succeeded', result: [success] }), abortObserver.signal), { name: 'AbortError' })
    assert.deepEqual(cancelledProgress, ['queued'])
    assert.deepEqual(localChanges, [{ path: '/api/skills' }, { path: '/api/skills' }])
    await flushReads(allSkills)
    const committed = new Set<string>()
    notifySkillCommits(operation({ status: 'cancelled', result: [success, failed] }), committed)
    notifySkillCommits(operation({ status: 'cancelled', result: [success, failed] }), committed)
    assert.deepEqual(localChanges, [{ path: '/api/skills' }])
    await flushReads(allSkills)
    console.log('PASS cancelled applying observers notify confirmed commits without late progress or duplicate receipts')

    writeData = { id: 'one', name: 'renamed' }
    await api.updateProject('one', { name: 'renamed' })
    assert.deepEqual(localChanges, [{ path: '/api/projects/one', scopes: undefined }])
    await flushReads([])
    await api.createProject({ name: 'created' })
    assert.deepEqual(localChanges, [{ path: '/api/projects', scopes: undefined }])
    await flushReads([])
    assert.equal(localRevalidations, 2)
    console.log('PASS committed project changes refresh locally independently of later workflow steps')

    let boundedRefreshes = 0
    const boundedQueue = createServerChangeQueue(() => { boundedRefreshes++ })
    mock.timers.enable({ apis: ['setTimeout'] })
    try {
      for (let i = 0; i < 20; i++) {
        boundedQueue.enqueue({ path: '/api/projects/one' })
        mock.timers.tick(100)
      }
      assert.equal(boundedRefreshes, 2)
      boundedQueue.enqueue({ path: '/api/projects/one' })
      boundedQueue.dispose()
      mock.timers.tick(1000)
      assert.equal(boundedRefreshes, 2)
    } finally {
      boundedQueue.dispose()
      mock.timers.reset()
    }
    console.log('PASS continuous notices flush within the maximum wait and disposal clears both timers')

    queue.enqueue({ path: '/api/skills' })
    queue.dispose()
    await flushReads([])
    stopLocalChanges()
    globalThis.fetch = localFetch
    writeData = projectSkill
    await api.updateSkill(skill.id, { enabled: true })
    assert.deepEqual(localChanges, [])
    await flushReads([])
    assert.equal(localRevalidations, 2)
    console.log('PASS disposed queues and unsubscribed local observers leave no pending refreshes')
  } finally {
    stopLocalChanges()
    queue.dispose()
    stopWatched.forEach((stop) => stop())
    if (localWindow) Object.defineProperty(globalThis, 'window', localWindow)
    else Reflect.deleteProperty(globalThis, 'window')
  }

  clearResources()
  const oldWorkspace = deferred<Response>()
  let workspaceReads = 0
  globalThis.fetch = async (url) => {
    if (String(url).includes('/one/') && ++workspaceReads === 1) return oldWorkspace.promise
    return envelope([{ path: String(url).includes('/one/') ? 'new-one.txt' : 'two.txt' }])
  }
  const stopOne = subscribeResource('workspace', 'project:one', () => {})
  try {
    const oldOne = refreshResource('workspace', 'project:one')
    await refreshResource('workspace', 'project:two')
    invalidateResources({ kind: 'workspace', scopes: ['project:one'] })
    oldWorkspace.resolve(envelope([{ path: 'stale-one.txt' }]))
    await oldOne
    await refreshResource('workspace', 'project:one')
    assert.equal(getResourceSnapshot('workspace', 'project:one').items?.[0].path, 'new-one.txt')
    assert.equal(getResourceSnapshot('workspace', 'project:two').items?.[0].path, 'two.txt')
    assert.equal(workspaceReads, 2)
    console.log('PASS stale workspace responses cannot overwrite another scope or a newer generation')
  } finally { stopOne() }
} finally {
  clearResources()
  invalidateSkillSettings()
  globalThis.fetch = originalFetch
}
