import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { runInThisContext } from 'node:vm'
import { createElement } from 'react'
import { renderToString } from 'react-dom/server'
import { createMemoryRouter, Outlet, RouterProvider } from 'react-router'
import { useMcps, useSkills } from '../app/lib/resources'
import type { Mcp, Scope, SearchSettings, SearchSettingsUpdate, Skill } from '../app/lib/types'
import en from '../app/lib/locales/en.json'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const require = createRequire(import.meta.url)
// esbuild is already installed through tsx; no additional test dependency/files.
const { build } = createRequire(require.resolve('tsx'))('esbuild')
const originalFetch = globalThis.fetch
const originalWindow = Object.getOwnPropertyDescriptor(globalThis, 'window')
const fixtureKey = '__resourceFailureFixture'
const timeout = setTimeout(() => { throw new Error('Resource failure checks timed out') }, 15_000)
const envelope = (data: unknown) => Response.json({ code: 0, message: 'success', data })
const failure = () => Response.json({ code: 500, message: 'fixture failure', data: null }, { status: 500 })
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((accept) => { resolve = accept })
  return { promise, resolve }
}
const mcp = (name: string, scope: Scope = 'global') => ({ id: name, name, scope, enabled: false, transport: 'stdio', created_at: '' }) as Mcp
const skill = (name: string, scope: Scope = 'global') => ({ id: name, name, scope, enabled: false, kind: 'bundle', created_at: '', content: '' }) as Skill
const initialSearch: SearchSettings = { enabled: false, provider: 'one', has_key: false }
const providers = ['one', 'two'].map((id) => ({ id, label: id, requires_key: true }))

// A controlled hook host executes the actual bundled components and resource
// hooks. Only React's scheduling, route context and visual children are mocked;
// API decoding, resource generations and SSE dispatch remain production code.
type Node = { type: unknown; props: Record<string, any> }
type Slot = { value?: any; deps?: readonly unknown[]; cleanup?: () => void; subscribe?: unknown }
let active: Host
const same = (a?: readonly unknown[], b?: readonly unknown[]) => !!a && !!b && a.length === b.length && a.every((value, i) => Object.is(value, b[i]))
class Host {
  slots: Slot[] = []
  cursor = 0
  dirty = true
  effects: (() => void)[] = []
  output: any
  constructor(readonly component: () => any) {}
  slot() { return this.slots[this.cursor++] ??= {} }
  flush() {
    for (let count = 0; this.dirty; count++) {
      assert.ok(count < 30, 'Hook host must converge')
      this.dirty = false
      this.cursor = 0
      active = this
      this.output = this.component()
      for (const effect of this.effects.splice(0)) effect()
    }
    return this.output
  }
  render() { this.dirty = true; return this.flush() }
  dispose() { for (const slot of this.slots) slot.cleanup?.() }
}
const routes: Record<string, any> = {}
let scope = 'global'
const fixture = {
  jsx(type: unknown, props: Record<string, any> | null, ...children: any[]): Node {
    return { type, props: { ...props, ...(children.length ? { children: children.length === 1 ? children[0] : children } : {}) } }
  },
  Fragment: 'Fragment',
  useRef(value: unknown) { const slot = active.slot(); return slot.value ??= { current: value } },
  useState(value: any) {
    const host = active, slot = host.slot()
    if (!('value' in slot)) slot.value = typeof value === 'function' ? value() : value
    return [slot.value, (next: any) => {
      const value = typeof next === 'function' ? next(slot.value) : next
      if (!Object.is(slot.value, value)) { slot.value = value; host.dirty = true }
    }]
  },
  useMemo(load: () => any, deps: readonly unknown[]) {
    const slot = active.slot()
    if (!same(slot.deps, deps)) { slot.value = load(); slot.deps = deps }
    return slot.value
  },
  useCallback(callback: unknown, deps: readonly unknown[]) { return fixture.useMemo(() => callback, deps) },
  useEffect(effect: () => void | (() => void), deps?: readonly unknown[]) {
    const host = active, slot = host.slot()
    if (!same(slot.deps, deps)) {
      slot.deps = deps
      host.effects.push(() => { slot.cleanup?.(); slot.cleanup = effect() || undefined })
    }
  },
  useSyncExternalStore(subscribe: (notify: () => void) => () => void, get: () => unknown, server: () => unknown) {
    const host = active, slot = host.slot()
    if (typeof window === 'undefined') return server()
    if (slot.subscribe !== subscribe) {
      slot.cleanup?.()
      slot.subscribe = subscribe
      slot.cleanup = subscribe(() => { host.dirty = true })
    }
    return get()
  },
  useRouteLoaderData(id: string) { return routes[id] },
  useLoaderData() { return { providers } },
  useSearchParams() { return [new URLSearchParams({ scope }), () => {}] },
  useRevalidator() { return { revalidate() {} } },
  useT() { return { t: en } }
}
function nodes(tree: any): Node[] {
  if (Array.isArray(tree)) return tree.flatMap(nodes)
  if (!tree || typeof tree !== 'object' || !('props' in tree)) return []
  return [tree, ...nodes(tree.props.children), ...nodes(tree.props.action), ...nodes(tree.props.footer)]
}
function find(host: Host, type: string) {
  const node = nodes(host.flush()).find((node) => node.type === type)
  assert.ok(node, `Expected ${type}`)
  return node.props
}
async function tick(...hosts: Host[]) {
  await new Promise<void>((done) => setImmediate(done))
  hosts.forEach((host) => host.flush())
}
function resetRoutes() { for (const id of Object.keys(routes)) delete routes[id]; scope = 'global' }

try {
  // Real React + Router SSR proves matching route lists win before effects run,
  // without sharing the browser cache or issuing extra requests.
  let calls = 0
  globalThis.fetch = async () => { calls++; throw new Error('Unexpected SSR GET') }
  for (const kind of ['mcps', 'skills'] as const) {
    function Probe() {
      const items = kind === 'mcps' ? useMcps('global').items : useSkills('global').items
      return createElement('p', null, items?.[0].name)
    }
    const router = createMemoryRouter([{
      id: 'layouts/app', path: '/', element: createElement(Outlet), children: [{
        id: 'routes/settings/mcp-skills', index: true, element: createElement(Probe)
      }]
    }], { hydrationData: { loaderData: {
      'layouts/app': { globalMcps: [mcp('old-root')], globalSkills: [skill('old-root')] },
      'routes/settings/mcp-skills': { scope: 'global', [kind]: [kind === 'mcps' ? mcp('new-route') : skill('new-route')] }
    } } })
    const html = renderToString(createElement(RouterProvider, { router }))
    assert.match(html, /new-route/)
    assert.doesNotMatch(html, /old-root/)
    router.dispose()
  }
  assert.equal(calls, 0)
  console.log('PASS real SSR uses matching settings lists instead of old app lists')

  Object.defineProperty(globalThis, fixtureKey, { value: fixture, configurable: true })
  const result = await build({
    stdin: { contents: `export * from './app/lib/resources'; export { api } from './app/lib/api'; export { default as SearchPage } from './app/routes/settings/search'; export { McpsPanel } from './app/components/resources/McpsPanel'; export { McpTabPanel } from './app/components/project/McpTabPanel'; export { McpJsonModal } from './app/components/resources/McpJsonModal'; export { applyServerChanges } from './app/lib/serverEvents';`, resolveDir: root, loader: 'ts' },
    bundle: true, write: false, platform: 'node', format: 'cjs', jsx: 'transform',
    jsxFactory: '__fixture.jsx', jsxFragment: '__fixture.Fragment',
    tsconfigRaw: { compilerOptions: { baseUrl: root, paths: { '~/*': ['./app/*'] } } },
    banner: { js: `const __fixture = globalThis.${fixtureKey};` },
    plugins: [{ name: 'controlled-hook-context', setup(builder: any) {
      const stubs: Record<string, string> = {
        react: `export const { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } = globalThis.${fixtureKey}; export const useLayoutEffect=useEffect;`,
        'react-router': `export const { useRouteLoaderData, useLoaderData, useSearchParams, useRevalidator } = globalThis.${fixtureKey};`,
        antd: `export const App = { useApp: () => ({ message: { success() {}, error() {} } }) }; export const Button='Button', Pagination='Pagination', Select='Select', Modal='Modal', Segmented='Segmented', Input={ Password:'Password' };`,
        '~/lib/i18n': `export const { useT } = globalThis.${fixtureKey};`,
        '~/lib/pageTitle': `export const metaDict=()=>({}), pageTitle=()=>'';`,
        '~/components/common/MsaSwitch': `export const MsaSwitch='MsaSwitch';`,
        '~/components/common/KeyStatus': `export const KeyResetButton='KeyResetButton', KeyStatusTag='KeyStatusTag';`,
        '~/components/common/CardSkeletonGrid': `export const CardSkeletonGrid='CardSkeletonGrid';`,
        '~/components/common/EmptyState': `export const EmptyState='EmptyState', EmptyStateAction='EmptyStateAction';`,
        './McpCard': `export const McpCard='McpCard';`,
        './McpCustomModal': `export const McpCustomModal='McpCustomModal';`,
        './McpJsonModal': `export const McpJsonModal='McpJsonModal';`,
        '~/components/resources/McpCard': `export const McpCard='McpCard';`,
        '~/components/resources/McpCustomModal': `export const McpCustomModal='McpCustomModal';`,
        '~/components/resources/McpJsonModal': `export const McpJsonModal='McpJsonModal';`,
        '~/components/common/MsaButton': `export const MsaButton='MsaButton';`,
        '~/components/common/CodeEditor': `export const CodeEditor='CodeEditor';`,
        '~/assets/icons/add.svg?react': `export default 'AddIcon';`,
        './ScopeBadge': `export const ScopeBadge='ScopeBadge';`,
        '~/lib/mcpHealth': `export const useMcpHealth=()=>({ rows:{}, sweeping:false, check:async()=>({}) }), invalidateMcpHealth=()=>{};`,
        './mcpHealth': `export const invalidateMcpHealth=()=>{};`
      }
      builder.onResolve({ filter: /.*/ }, (args: { path: string }) => args.path in stubs ? { path: args.path, namespace: 'fixture' } : undefined)
      builder.onLoad({ filter: /.*/, namespace: 'fixture' }, (args: { path: string }) => ({ contents: stubs[args.path], loader: 'js' }))
    } }]
  })
  const module = { exports: {} }
  runInThisContext(`(function(module, exports, require) { ${result.outputFiles[0].text}\n})`, { filename: 'resource-failure-fixture.cjs' })(module, module.exports, require)
  const lib = module.exports as typeof import('../app/lib/resources') & {
    SearchPage: () => any; McpsPanel: (props: Record<string, unknown>) => any
    McpTabPanel: (props: Record<string, unknown>) => any; McpJsonModal: (props: Record<string, unknown>) => any; api: typeof import('../app/lib/api').api
    applyServerChanges: typeof import('../app/lib/serverEvents').applyServerChanges
  }
  Object.defineProperty(globalThis, 'window', { value: new EventTarget(), configurable: true })

  for (const kind of ['mcps', 'skills'] as const) {
    lib.clearResources()
    resetRoutes()
    const make = kind === 'mcps' ? mcp : skill
    lib.seedResource(kind, 'global', [make('old-root')] as Mcp[] & Skill[])
    routes['layouts/app'] = {
      globalMcps: [mcp('old-root')], globalSkills: [skill('old-root')],
      resourceVersions: { [`${kind}:global`]: 0 }
    }
    routes['routes/settings/mcp-skills'] = await lib.loadResourceSnapshot(async () => ({ scope: 'global', [kind]: [make('new-route')] }))
    const host = new Host(() => kind === 'mcps' ? lib.useMcps('global') : lib.useSkills('global'))
    try {
      assert.equal(host.flush().items[0].name, 'new-route', 'The matching list must use its own generation, not the root generation')
      globalThis.fetch = async () => envelope([make('new-refresh')])
      await lib.refreshResource(kind, 'global')
      host.flush()
      routes['layouts/app'].resourceVersions[`${kind}:global`] = 3
      routes['routes/settings/mcp-skills'] = {
        scope: 'global', [kind]: [make('late-old-route')], resourceVersions: { [`${kind}:global`]: 1 }
      }
      assert.equal(host.render().items[0].name, 'new-refresh', 'A stale listed value cannot borrow a newer root generation')
      routes['routes/settings/mcp-skills'] = await lib.loadResourceSnapshot(async () => ({ scope: 'global', [kind]: [make('next-navigation')] }))
      assert.equal(host.render().items[0].name, 'next-navigation')
    } finally { host.dispose() }

    lib.clearResources()
    resetRoutes()
    routes['layouts/app'] = { globalMcps: [mcp('global-fallback')], globalSkills: [skill('global-fallback')] }
    routes['routes/settings/mcp-skills'] = { scope: 'project:other', [kind]: [make('other-project', 'project:other')] }
    const fallback = new Host(() => kind === 'mcps' ? lib.useMcps('global') : lib.useSkills('global'))
    assert.equal(fallback.flush().items[0].name, 'global-fallback', 'Lists for other scopes do not override globals')
    fallback.dispose()
    lib.clearResources()
    const project = new Host(() => kind === 'mcps' ? lib.useMcps('project:other') : lib.useSkills('project:other'))
    assert.equal(project.flush().items[0].name, 'other-project')
    project.dispose()
  }
  console.log('PASS actual resource hooks select matching loader generations and reject stale routes')

  // A catalog object without this field cannot lend its generation to app data.
  lib.clearResources()
  resetRoutes()
  lib.seedResource('searchSettings', 'global', initialSearch)
  routes['layouts/app'] = { searchSettings: { ...initialSearch, enabled: true }, resourceVersions: { 'searchSettings:global': 1 } }
  routes['routes/settings/search'] = { resourceVersions: { 'searchSettings:global': 99 } }
  const fallbackSearch = new Host(() => lib.useSearchSettings())
  assert.equal(fallbackSearch.flush().items.enabled, true)
  fallbackSearch.dispose()
  console.log('PASS fallback values use the generation of the supplying loader')

  lib.clearResources()
  resetRoutes()
  calls = 0
  globalThis.fetch = async () => { calls++; return failure() }
  const panel = new Host(() => lib.McpsPanel({}))
  try {
    panel.flush()
    await assert.rejects(lib.refreshResource('mcps', 'global'))
    panel.flush()
    assert.equal(find(panel, 'EmptyState').description, en.errors.requestFailed)
    assert.ok(nodes(panel.output).some((node) => node.props.role === 'alert'))
    assert.ok(!nodes(panel.output).some((node) => node.type === 'CardSkeletonGrid'))
    assert.equal(calls, 1, 'Initial failure is not an empty configuration or a retry loop')
    const retried = deferred<Response>()
    globalThis.fetch = async () => { calls++; return retried.promise }
    find(panel, 'EmptyStateAction').onClick()
    panel.flush()
    assert.equal(find(panel, 'EmptyStateAction').loading, true)
    assert.equal(calls, 2)
    retried.resolve(envelope([mcp('existing-row')]))
    await lib.refreshResource('mcps', 'global')
    panel.flush()
    assert.equal(find(panel, 'McpCard').mcp.name, 'existing-row')
    globalThis.fetch = async () => failure()
    lib.applyServerChanges([['/api/mcps', new Set(['global'])]], () => assert.fail('No route reload'))
    await assert.rejects(lib.refreshResource('mcps', 'global'))
    panel.flush()
    assert.equal(find(panel, 'McpCard').mcp.name, 'existing-row', 'A refresh failure retains usable rows')
    assert.ok(nodes(panel.output).some((node) => node.props.role === 'alert'))
    assert.equal(find(panel, 'Button').children, en.skillManagement.retry)
    // A failing button retry must swallow its rejection and still be retryable.
    find(panel, 'Button').onClick()
    await assert.rejects(lib.refreshResource('mcps', 'global'))
    panel.flush()
    globalThis.fetch = async () => envelope([mcp('recovered-row')])
    find(panel, 'Button').onClick()
    await lib.refreshResource('mcps', 'global')
    panel.flush()
    assert.equal(find(panel, 'McpCard').mcp.name, 'recovered-row')
    assert.ok(!nodes(panel.output).some((node) => node.props.role === 'alert'))
  } finally { panel.dispose() }
  console.log('PASS MCP first-read failures, stale rows, SSE refresh errors and both retry entries')

  for (const project of [false, true]) {
    lib.clearResources()
    resetRoutes()
    globalThis.fetch = async () => failure()
    const panel = new Host(() => project ? lib.McpTabPanel({ project: { id: 'fixture' } }) : lib.McpsPanel({ viaJson: true }))
    try {
      panel.flush()
      await assert.rejects(lib.refreshResource('mcps', 'global'))
      panel.flush()
      assert.equal(find(panel, 'EmptyState').description, en.errors.requestFailed)
      assert.equal(find(panel, 'McpJsonModal').items, null)
      if (project) assert.ok(nodes(panel.output).find(n => n.type === 'MsaButton' && n.props.children === en.resources.viaJson)?.props.disabled)
      globalThis.fetch = async () => envelope(Array.from({ length: project ? 11 : 13 }, (_, i) => mcp(`row-${i}`)))
      await lib.refreshResource('mcps', 'global')
      panel.flush()
      find(panel, 'Pagination').onChange(2)
      panel.flush()
      assert.equal(nodes(panel.output).filter(n => n.type === 'McpCard').length, 1)
      globalThis.fetch = async () => envelope(Array.from({ length: project ? 10 : 12 }, (_, i) => mcp(`row-${i}`)))
      await lib.refreshResource('mcps', 'global')
      panel.flush()
      assert.equal(nodes(panel.output).filter(n => n.type === 'McpCard').length, project ? 10 : 12)
      assert.ok(!nodes(panel.output).some(n => n.type === 'Pagination'))
    } finally { panel.dispose() }
  }
  const unknownJson = new Host(() => lib.McpJsonModal({ open: true, scope: 'global', items: null, onSaved() {}, onClose() {} }))
  try {
    unknownJson.flush()
    find(unknownJson, 'CodeEditor').onChange('{"mcpServers": {"new": {"command": "fixture"}}}')
    unknownJson.flush()
    const save = nodes(unknownJson.output).find(n => n.type === 'Button' && n.props.type === 'primary')!
    assert.equal(save.props.disabled, true)
    globalThis.fetch = async () => assert.fail('Unknown baseline must never write')
    await save.props.onClick()
  } finally { unknownJson.dispose() }
  console.log('PASS both MCP panels reject unknown JSON baselines and clamp pages after deletion')

  function searchPage() {
    lib.clearResources()
    resetRoutes()
    routes['routes/settings/search'] = { searchSettings: { ...initialSearch } }
    const host = new Host(() => lib.SearchPage())
    host.flush()
    return host
  }
  const bodyOf = (init?: RequestInit) => JSON.parse(String(init?.body)) as SearchSettingsUpdate
  const drafts = searchPage()
  try {
    find(drafts, 'Password').onChange({ target: { value: 'draft-one' } })
    drafts.flush()
    const recovered = deferred<Response>()
    globalThis.fetch = async (_url, init) => init?.method === 'PUT' ? failure() : recovered.promise
    const save = find(drafts, 'MsaSwitch').onChange(true)
    await tick(drafts)
    assert.equal(find(drafts, 'MsaSwitch').checked, true)
    // A fresh response may include partially persisted provider/key changes.
    recovered.resolve(envelope({ enabled: false, provider: 'one', has_key: true }))
    await save
    drafts.flush()
    assert.equal(find(drafts, 'MsaSwitch').checked, false)
    assert.equal(find(drafts, 'KeyStatusTag').set, true)
    assert.equal(find(drafts, 'Password').value, 'draft-one')
    const writes: SearchSettingsUpdate[] = []
    globalThis.fetch = async (_url, init) => {
      assert.equal(init?.method, 'PUT')
      const body = bodyOf(init)
      writes.push(body)
      return envelope({ enabled: body.enabled ?? false, provider: body.provider, has_key: true })
    }
    find(drafts, 'Password').onBlur()
    await tick(drafts)
    assert.deepEqual(writes, [{ provider: 'one', api_key: 'draft-one' }] as SearchSettingsUpdate[], 'A key patch must not carry the failed optimistic toggle')
    find(drafts, 'Password').onBlur()
    await tick(drafts)
    assert.equal(writes.length, 1, 'Successful saved drafts still deduplicate blurs')

    globalThis.fetch = async () => envelope({ enabled: true, provider: 'two', has_key: false })
    lib.applyServerChanges([['/api/search-settings', null]], () => assert.fail('No route reload'))
    await lib.refreshResource('searchSettings', 'global')
    drafts.flush()
    assert.equal(find(drafts, 'MsaSwitch').checked, true, 'The next SSE refresh must be accepted after a failure')
    assert.equal(find(drafts, 'Select').value, 'two')
    assert.equal(find(drafts, 'Password').value, '', 'Provider one drafts must not leak into provider two')
    find(drafts, 'Password').onChange({ target: { value: 'draft-two' } })
    drafts.flush()
    globalThis.fetch = async (_url, init) => {
      const body = bodyOf(init)
      writes.push(body)
      return envelope({ enabled: body.enabled ?? false, provider: body.provider, has_key: true })
    }
    await find(drafts, 'Select').onChange('one')
    drafts.flush()
    assert.equal(find(drafts, 'Password').value, 'draft-one')
    await find(drafts, 'Select').onChange('two')
    drafts.flush()
    assert.equal(find(drafts, 'Password').value, 'draft-two')
  } finally { drafts.dispose() }
  console.log('PASS failed saves recover fresh server state, preserve provider drafts and allow later SSE')

  const unavailable = searchPage()
  try {
    globalThis.fetch = async () => failure()
    await find(unavailable, 'MsaSwitch').onChange(true)
    unavailable.flush()
    assert.equal(find(unavailable, 'MsaSwitch').checked, false, 'Recovery read failure falls back to confirmed state')
    globalThis.fetch = async () => envelope({ ...initialSearch, enabled: true })
    lib.applyServerChanges([['/api/search-settings', null]], () => {})
    await lib.refreshResource('searchSettings', 'global')
    unavailable.flush()
    assert.equal(find(unavailable, 'MsaSwitch').checked, true)
  } finally { unavailable.dispose() }
  console.log('PASS recovery-read failures do not permanently block backend synchronization')

  const fifo = searchPage()
  try {
    const first = deferred<Response>(), reload = deferred<Response>(), oldRead = deferred<Response>()
    const second = deferred<Response>(), third = deferred<Response>()
    const writes: SearchSettingsUpdate[] = []
    let reads = 0
    globalThis.fetch = async (_url, init) => {
      if (init?.method === 'PUT') {
        writes.push(bodyOf(init))
        return [first, second, third][writes.length - 1].promise
      }
      return ++reads === 1 ? oldRead.promise : reload.promise
    }
    const firstSave = find(fifo, 'MsaSwitch').onChange(true)
    await tick(fifo)
    const oldDirect = lib.api.getSearchSettings()
    const secondSave = find(fifo, 'Select').onChange('two')
    fifo.flush()
    first.resolve(failure())
    await tick(fifo)
    assert.equal(reads, 2, 'Failure recovery uses fresh:true, bypassing an earlier in-flight GET')
    assert.equal(writes.length, 1, 'FIFO includes failure recovery before starting later writes')
    assert.equal(find(fifo, 'Select').value, 'two')
    reload.resolve(envelope(initialSearch))
    await firstSave
    await tick(fifo)
    assert.equal(find(fifo, 'Select').value, 'two', 'Older recovery cannot replace a later edit')
    assert.deepEqual(writes[1], { provider: 'two' })
    const thirdSave = find(fifo, 'MsaSwitch').onChange(true)
    fifo.flush()
    second.resolve(envelope({ enabled: false, provider: 'two', has_key: false }))
    await secondSave
    await tick(fifo)
    assert.equal(find(fifo, 'MsaSwitch').checked, true, 'Older successful writes cannot replace a later toggle')
    assert.deepEqual(writes[2], { enabled: true })
    third.resolve(envelope({ enabled: true, provider: 'two', has_key: false }))
    await thirdSave
    fifo.flush()
    assert.equal(find(fifo, 'Select').value, 'two')
    assert.equal(find(fifo, 'MsaSwitch').checked, true)
    oldRead.resolve(envelope(initialSearch))
    await oldDirect
  } finally { fifo.dispose() }
  console.log('PASS FIFO writes include fresh recovery and protect later edits from older responses')

  const oldPage = searchPage()
  let replacement: Host | undefined
  try {
    const replies = [deferred<Response>(), deferred<Response>(), deferred<Response>()]
    const writes: SearchSettingsUpdate[] = []
    globalThis.fetch = async (_url, init) => {
      assert.equal(init?.method, 'PUT')
      writes.push(bodyOf(init))
      return replies[writes.length - 1].promise
    }
    const b = find(oldPage, 'Select').onChange('two')
    await tick(oldPage)
    const c = find(oldPage, 'MsaSwitch').onChange(true)
    oldPage.dispose()
    replacement = new Host(() => lib.SearchPage())
    replacement.flush()
    const d = find(replacement, 'MsaSwitch').onChange(false)
    assert.equal(writes.length, 1)
    replies[0].resolve(envelope({ enabled: false, provider: 'two', has_key: false }))
    await b
    await tick(replacement)
    assert.deepEqual(writes[1], { enabled: true })
    replies[1].resolve(envelope({ enabled: true, provider: 'two', has_key: false }))
    await c
    await tick(replacement)
    assert.deepEqual(writes[2], { enabled: false }, 'Reopened page cannot resend a stale provider')
    replies[2].resolve(envelope({ enabled: false, provider: 'two', has_key: false }))
    await d
    replacement.flush()
    assert.equal(find(replacement, 'Select').value, 'two')
    assert.equal(find(replacement, 'MsaSwitch').checked, false)
  } finally { replacement?.dispose() }
  console.log('PASS search B/C from an unmounted page precede D without stale-field overwrite')
} finally {
  clearTimeout(timeout)
  globalThis.fetch = originalFetch
  if (originalWindow) Object.defineProperty(globalThis, 'window', originalWindow)
  else Reflect.deleteProperty(globalThis, 'window')
  Reflect.deleteProperty(globalThis, fixtureKey)
}
