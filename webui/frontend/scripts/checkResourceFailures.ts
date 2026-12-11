import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { runInThisContext } from 'node:vm'
import { createElement } from 'react'
import { renderToString } from 'react-dom/server'
import { createMemoryRouter, Outlet, RouterProvider } from 'react-router'
import { useMcps, useSkills } from '../app/lib/resources'
import { getMcpHealthSnapshot, invalidateMcpHealth, subscribeMcpHealth, sweepMcpHealth } from '../app/lib/mcpHealth'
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
const mcp = (name: string, scope: Scope = 'global') => ({ id: name, name, scope, description: '', endpoint: 'fixture', env: {}, headers: {}, enabled: false, transport: 'stdio', created_at: '' }) as Mcp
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
const confirmations: Record<string, any>[] = []
const fixture = {
  confirm(options: Record<string, any>) {
    confirmations.push(options)
    return { destroy() { options.destroyed = true } }
  },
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
    stdin: { contents: `export * from './app/lib/resources'; export { api, registerApiErrorReporter } from './app/lib/api'; export { default as SearchPage } from './app/routes/settings/search'; export { McpsPanel } from './app/components/resources/McpsPanel'; export { McpTabPanel } from './app/components/project/McpTabPanel'; export { McpJsonModal } from './app/components/resources/McpJsonModal'; export { applyServerChanges } from './app/lib/serverEvents';`, resolveDir: root, loader: 'ts' },
    bundle: true, write: false, platform: 'node', format: 'cjs', jsx: 'transform',
    jsxFactory: '__fixture.jsx', jsxFragment: '__fixture.Fragment',
    tsconfigRaw: { compilerOptions: { baseUrl: root, paths: { '~/*': ['./app/*'] } } },
    banner: { js: `const __fixture = globalThis.${fixtureKey};` },
    plugins: [{ name: 'controlled-hook-context', setup(builder: any) {
      const stubs: Record<string, string> = {
        react: `export const { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } = globalThis.${fixtureKey}; export const useLayoutEffect=useEffect;`,
        'react-router': `export const { useRouteLoaderData, useLoaderData, useSearchParams, useRevalidator } = globalThis.${fixtureKey};`,
        antd: `export const App = { useApp: () => ({ message: { success() {}, error() {} }, modal: { confirm: globalThis.${fixtureKey}.confirm } }) }; export const Button='Button', Pagination='Pagination', Select='Select', Modal='Modal', Segmented='Segmented', Input={ Password:'Password' };`,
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
    registerApiErrorReporter: typeof import('../app/lib/api').registerApiErrorReporter
    applyServerChanges: typeof import('../app/lib/serverEvents').applyServerChanges
  }
  Object.defineProperty(globalThis, 'window', { value: new EventTarget(), configurable: true })

  invalidateMcpHealth()
  const stopHealth = subscribeMcpHealth(() => {})
  try {
    const replies = Array.from({ length: 4 }, () => deferred<Response>())
    let requests = 0
    globalThis.fetch = async () => replies[requests++].promise
    const stalled = sweepMcpHealth()
    assert.equal(sweepMcpHealth(), stalled, 'Ordinary consumers share their generation')
    const forced = sweepMcpHealth(true)
    assert.equal(requests, 2, 'Force starts a fresh GET even when the old GET never resolves')
    const health = (id: string) => ({ id, checked_at: Date.now() / 1000, expires_at: Date.now() / 1000 + 60, level: 'command' })
    replies[1].resolve(envelope([health('forced')]))
    await forced
    assert.ok(getMcpHealthSnapshot().rows.forced)
    const stale = sweepMcpHealth(true)
    const latest = sweepMcpHealth(true)
    assert.equal(requests, 4)
    replies[2].resolve(envelope([health('stale')]))
    await stale
    assert.equal(sweepMcpHealth(), latest, 'Old finally cannot clear or replace the newest in-flight sweep')
    assert.deepEqual(getMcpHealthSnapshot().rows, {})
    assert.equal(requests, 4, 'Old finally cannot append another sweep')
    replies[3].resolve(envelope([health('latest')]))
    await latest
    assert.deepEqual(Object.keys(getMcpHealthSnapshot().rows), ['latest'])
    assert.equal(getMcpHealthSnapshot().sweeping, false)
    await sweepMcpHealth()
    assert.equal(requests, 4)
  } finally { stopHealth(); invalidateMcpHealth() }
  console.log('PASS forced health sweeps bypass permanently stalled requests and isolate old results/finally')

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

  for (const project of [false, true]) {
    lib.clearResources()
    resetRoutes()
    confirmations.length = 0
    let viaJson = true
    let disk = [mcp('a'), mcp('b')]
    lib.seedResource('mcps', 'global', disk)
    const parent = new Host(() => project ? lib.McpTabPanel({ project: { id: 'real-parent' } }) : lib.McpsPanel({
      viaJson, onViaJsonChange(value: boolean) { viaJson = value; parent.dirty = true }
    }))
    parent.flush()
    if (project) {
      nodes(parent.output).find(node => node.type === 'MsaButton' && node.props.children === en.resources.viaJson)!.props.onClick()
      parent.flush()
    }
    const editor = new Host(() => lib.McpJsonModal(find(parent, 'McpJsonModal')))
    const sync = () => { parent.flush(); editor.render() }
    const edit = (description: string) => {
      const file = JSON.parse(find(editor, 'CodeEditor').value)
      file.mcpServers.a.description = description
      find(editor, 'CodeEditor').onChange(JSON.stringify(file, null, 2))
      editor.flush()
    }
    const save = () => nodes(editor.flush()).find(node => node.type === 'Button' && node.props.type === 'primary')!.props.onClick()
    const reply = deferred<Response>()
    let writes = 0
    globalThis.fetch = async (_url, init) => {
      if (!init?.method) return envelope(disk)
      assert.equal(init.method, 'PUT')
      writes++
      const body = JSON.parse(String(init.body))
      assert.equal(body.expected_servers[0].description, writes === 1 ? '' : 'submitted A')
      assert.equal(body.servers[0].description, writes === 1 ? 'submitted A' : 'newer B')
      disk = body.servers
      return writes === 1 ? reply.promise : envelope(disk)
    }
    try {
      sync()
      edit('submitted A')
      const saving = save()
      edit('newer B')
      reply.resolve(envelope(disk))
      await saving
      await tick(parent)
      sync()
      assert.equal(find(editor, 'Modal').open, true, 'Real parent callbacks cannot close a newer draft')
      assert.equal(JSON.parse(find(editor, 'CodeEditor').value).mcpServers.a.description, 'newer B')
      assert.equal(confirmations.length, 0)
      await save()
      sync()
      assert.equal(writes, 2)
      assert.equal(find(editor, 'Modal').open, false, 'An unchanged successful save still closes through the real parent')
      assert.equal(confirmations.length, 0)
    } finally { editor.dispose(); parent.dispose() }
    console.log(`PASS JSON actual ${project ? 'McpTabPanel' : 'McpsPanel'} parent preserves B after saved A and closes only saved B`)
  }

  function jsonEditor(items: Mcp[] | null = [mcp('a'), mcp('b')]) {
    lib.clearResources()
    resetRoutes()
    confirmations.length = 0
    const counts = { saved: 0, closed: 0 }
    const props = {
      open: true, scope: 'global' as Scope, items,
      onSaved() { counts.saved++ },
      onClose() { counts.closed++; props.open = false; host.dirty = true }
    }
    const host = new Host(() => lib.McpJsonModal(props))
    host.flush()
    return {
      host, props, counts,
      text: () => find(host, 'CodeEditor').value as string,
      edit(description = 'draft A') {
        const file = JSON.parse(find(host, 'CodeEditor').value)
        file.mcpServers.a.description = description
        find(host, 'CodeEditor').onChange(JSON.stringify(file, null, 2))
        host.flush()
      },
      save: () => nodes(host.flush()).find(n => n.type === 'Button' && n.props.type === 'primary')!.props,
      reset: () => nodes(host.flush()).find(n => n.type === 'Button' && n.props.children === en.resources.jsonReload)!.props,
      alert: () => nodes(host.flush()).find(n => n.props.role === 'alert')?.props.children
    }
  }
  const changes: Record<string, (rows: Mcp[]) => Mcp[]> = {
    addB: rows => [...rows, mcp('b')],
    add: rows => [...rows, mcp('c')],
    remove: rows => rows.slice(0, 1),
    editA: rows => rows.map(m => m.name === 'a' ? { ...m, endpoint: 'external A' } : m),
    editB: rows => rows.map(m => m.name === 'b' ? { ...m, description: 'external B' } : m),
    reorder: rows => [...rows].reverse()
  }
  for (const [change, mutate] of Object.entries(changes)) {
    const editor = jsonEditor(change === 'addB' ? [mcp('a')] : undefined)
    try {
      editor.edit()
      const draft = editor.text()
      const external = mutate(editor.props.items!)
      editor.props.items = external
      editor.host.render()
      assert.equal(editor.text(), draft, `${change} cannot discard the draft`)
      assert.equal(editor.alert(), en.resources.jsonConflict)
      assert.equal(editor.save().disabled, false)
      globalThis.fetch = async (_url, init) => {
        assert.ok(!init?.method, 'Known conflicts read latest but never write without confirmation')
        return envelope(external)
      }
      await editor.save().onClick()
      assert.equal(confirmations.length, 1)
      assert.equal(confirmations[0].content, en.resources.jsonOverwriteConfirm)
      assert.equal(confirmations[0].okText, en.resources.jsonOverwrite)
      const choices = nodes(confirmations[0].footer(null, { OkBtn: 'OkBtn', CancelBtn: 'CancelBtn' }))
      assert.ok(choices.some(node => node.type === 'CancelBtn'))
      assert.ok(choices.some(node => node.type === 'OkBtn'))
      assert.ok(choices.some(node => node.props.children === en.resources.jsonReload))
      confirmations[0].onCancel()
      assert.equal(editor.text(), draft, 'Opening or cancelling confirmation keeps the draft')
      editor.reset().onClick()
      const confirmation = confirmations.at(-1)!
      assert.equal(confirmation.content, en.resources.jsonResetConfirm)
      let reads = 0
      globalThis.fetch = async (_url, init) => {
        assert.ok(!init?.method, 'Confirmed reset reads, never overwrites')
        reads++
        return envelope(external)
      }
      await confirmation.onOk()
      editor.host.flush()
      assert.equal(reads, 1)
      assert.equal(editor.alert(), undefined)
      assert.notEqual(editor.text(), draft)
      assert.equal(editor.save().disabled, true, 'Reset is clean until explicitly edited again')
      editor.edit('new draft A')
      let writes = 0
      globalThis.fetch = async (_url, init) => {
        assert.equal(init?.method, 'PUT')
        writes++
        const body = JSON.parse(String(init?.body))
        assert.deepEqual(body.expected_servers.map((m: Mcp) => m.name), external.map(m => m.name))
        assert.deepEqual(body.servers.map((m: Mcp) => m.name), external.map(m => m.name))
        assert.equal(body.expected_servers.find((m: Mcp) => m.name === 'a').description, external.find(m => m.name === 'a')!.description)
        assert.ok(body.expected_servers.every((m: Mcp) => !('id' in m) && !('created_at' in m)))
        return envelope(body.servers.map((m: Mcp) => ({ ...m, id: m.name, created_at: '' })))
      }
      await editor.save().onClick()
      editor.host.flush()
      assert.equal(writes, 1)
      assert.deepEqual(editor.counts, { saved: 1, closed: 1 })
    } finally { editor.host.dispose() }
  }
  console.log('PASS JSON external A/B additions, removals, edits and reorders offer conflict choices without discarding drafts')

  for (const [change, mutate] of Object.entries(changes)) {
    const editor = jsonEditor(change === 'addB' ? [mcp('a')] : undefined)
    try {
      editor.edit()
      const draft = editor.text()
      const original = editor.props.items!
      const external = mutate(original)
      editor.props.items = external
      editor.host.render()
      let reads = 0, writes = 0
      globalThis.fetch = async (_url, init) => {
        if (!init?.method) { reads++; return envelope(external) }
        assert.equal(init.method, 'PUT')
        writes++
        const body = JSON.parse(String(init.body))
        assert.deepEqual(body.expected_servers.map((m: Mcp) => m.name), external.map(m => m.name))
        assert.deepEqual(body.servers.map((m: Mcp) => m.name), original.map(m => m.name))
        assert.equal(body.servers[0].description, 'draft A')
        return envelope(body.servers)
      }
      await editor.save().onClick()
      await editor.save().onClick()
      assert.equal(reads, 1, 'Duplicate save clicks cannot create another conflict decision')
      assert.equal(confirmations.length, 1)
      assert.equal(writes, 0)
      assert.equal(editor.text(), draft)
      await confirmations[0].onOk()
      editor.host.flush()
      assert.equal(writes, 1)
      assert.equal(confirmations.length, 1, 'The confirmed overwrite submits directly without another danger prompt')
      assert.deepEqual(editor.counts, { saved: 1, closed: 1 })
    } finally { editor.host.dispose() }
  }
  console.log('PASS JSON confirmed overwrites retain the chosen draft and compare every external change against a fresh baseline')

  const retainedDecision = jsonEditor()
  try {
    retainedDecision.edit()
    const external = [mcp('a'), mcp('b'), mcp('external')]
    retainedDecision.props.items = external
    retainedDecision.host.render()
    let reads = 0, writes = 0
    globalThis.fetch = async (_url, init) => {
      if (!init?.method) { reads++; return envelope(external) }
      writes++
      return envelope(JSON.parse(String(init.body)).servers)
    }
    await retainedDecision.save().onClick()
    const old = confirmations.at(-1)!
    old.onCancel()
    await retainedDecision.save().onClick()
    const current = confirmations.at(-1)!
    await old.onOk()
    old.onCancel()
    await retainedDecision.save().onClick()
    assert.equal(confirmations.length, 2, 'Old confirmation callbacks cannot unlock a newer decision')
    assert.equal(current.destroyed, undefined)
    assert.equal(reads, 2)
    assert.equal(writes, 0)
    await current.onOk()
    assert.equal(writes, 1)
    assert.equal(retainedDecision.counts.saved, 1)
  } finally { retainedDecision.host.dispose() }
  console.log('PASS JSON stale cancelled decisions cannot unlock or dismiss a newer conflict dialog')

  const conflictReload = jsonEditor()
  try {
    conflictReload.edit()
    const draft = conflictReload.text()
    const external = [mcp('a'), mcp('b'), mcp('external')]
    conflictReload.props.items = external
    conflictReload.host.render()
    let reads = 0
    globalThis.fetch = async (_url, init) => {
      assert.ok(!init?.method)
      reads++
      return envelope(external)
    }
    await conflictReload.save().onClick()
    const choices = nodes(confirmations.at(-1)!.footer(null, { OkBtn: 'OkBtn', CancelBtn: 'CancelBtn' }))
    choices.find(node => node.props.children === en.resources.jsonReload)!.props.onClick()
    assert.equal(conflictReload.text(), draft)
    const reload = confirmations.at(-1)!
    assert.equal(reload.content, en.resources.jsonResetConfirm)
    assert.equal(reads, 1, 'Choosing reload alone cannot discard the draft')
    await reload.onOk()
    conflictReload.host.flush()
    assert.equal(reads, 2)
    assert.ok(JSON.parse(conflictReload.text()).mcpServers.external)
    assert.equal(conflictReload.alert(), undefined)
  } finally { conflictReload.host.dispose() }
  console.log('PASS JSON conflict reload requires explicit discard confirmation')

  for (const phase of ['before-confirmation', 'during-write']) {
    const editor = jsonEditor()
    try {
      editor.edit()
      const draft = editor.text()
      const external = [mcp('a'), mcp('b'), mcp('external')]
      const newer = [...external, mcp('newer')]
      editor.props.items = external
      editor.host.render()
      let disk = external, writes = 0
      globalThis.fetch = async (_url, init) => {
        if (!init?.method) return envelope(disk)
        writes++
        if (phase === 'during-write' && writes === 1) {
          disk = newer
          return Response.json({ code: 409, message: 'Changed again', data: null }, { status: 409 })
        }
        const body = JSON.parse(String(init.body))
        assert.deepEqual(body.expected_servers.map((m: Mcp) => m.name), newer.map(m => m.name))
        assert.equal(body.servers[0].description, 'draft A')
        return envelope(body.servers)
      }
      await editor.save().onClick()
      if (phase === 'before-confirmation') {
        disk = newer
        editor.props.items = newer
        editor.host.render()
      }
      await confirmations[0].onOk()
      editor.host.flush()
      assert.equal(confirmations.length, 2, 'A new external version needs another explicit decision')
      assert.equal(writes, phase === 'during-write' ? 1 : 0, 'No automatic overwrite retry')
      assert.equal(editor.text(), draft)
      assert.deepEqual(editor.counts, { saved: 0, closed: 0 })
      await confirmations[1].onOk()
      editor.host.flush()
      assert.equal(writes, phase === 'during-write' ? 2 : 1)
      assert.deepEqual(editor.counts, { saved: 1, closed: 1 })
    } finally { editor.host.dispose() }
  }
  console.log('PASS JSON changes before confirmation or during CAS writes require another confirmation')

  for (const phase of ['read', 'write']) {
    const editor = jsonEditor()
    try {
      editor.edit()
      const draft = editor.text()
      const external = [mcp('a'), mcp('b'), mcp('external')]
      editor.props.items = external
      editor.host.render()
      let writes = 0
      globalThis.fetch = async (_url, init) => {
        if (!init?.method) return phase === 'read' ? failure() : envelope(external)
        writes++
        return failure()
      }
      await editor.save().onClick()
      if (phase === 'write') await confirmations.at(-1)!.onOk()
      editor.host.flush()
      assert.equal(editor.text(), draft)
      assert.equal(writes, phase === 'read' ? 0 : 1)
      assert.deepEqual(editor.counts, { saved: 0, closed: 0 })
      globalThis.fetch = async (_url, init) => {
        if (!init?.method) return envelope(external)
        const body = JSON.parse(String(init.body))
        assert.deepEqual(body.expected_servers.map((m: Mcp) => m.name), external.map(m => m.name))
        return envelope(body.servers)
      }
      await editor.save().onClick()
      await confirmations.at(-1)!.onOk()
      editor.host.flush()
      assert.equal(editor.counts.saved, 1)
    } finally { editor.host.dispose() }
  }
  console.log('PASS JSON failed overwrite reads/writes preserve drafts and permit a newly confirmed retry')

  for (const lifecycle of ['edit', 'reopen', 'scope', 'scope-return', 'unmount']) {
    for (const phase of ['confirmation', 'read']) {
      const editor = jsonEditor()
      try {
        editor.edit()
        const external = [mcp('a'), mcp('b'), mcp('external')]
        editor.props.items = external
        editor.host.render()
        const reply = deferred<Response>()
        let reads = 0
        globalThis.fetch = async (_url, init) => {
          assert.ok(!init?.method, 'Stale decisions must never write')
          reads++
          return phase === 'read' ? reply.promise : envelope(external)
        }
        const deciding = editor.save().onClick()
        if (phase === 'confirmation') await deciding
        const confirmation = confirmations.at(-1)
        if (lifecycle === 'unmount') editor.host.dispose()
        else if (lifecycle === 'reopen') {
          find(editor.host, 'Modal').onCancel()
          editor.host.flush()
          editor.props.open = true
          editor.host.render()
        } else if (lifecycle.startsWith('scope')) {
          editor.props.scope = 'project:other'
          editor.props.items = [mcp('a', 'project:other')]
          editor.host.render()
          if (lifecycle === 'scope-return') {
            editor.props.scope = 'global'
            editor.props.items = external
            editor.host.render()
          }
        }
        if (lifecycle !== 'unmount') editor.edit('newer draft A')
        const draft = editor.text()
        if (phase === 'read') {
          reply.resolve(envelope(external))
          await deciding
          if (lifecycle === 'edit') {
            assert.equal(confirmations.length, 1, 'The decision uses the draft current after the fresh read')
            confirmations[0].onCancel()
          } else assert.equal(confirmations.length, 0, 'Old fresh reads cannot open a dialog in another editor')
        } else {
          await confirmation!.onOk()
          const choices = nodes(confirmation!.footer(null, { OkBtn: 'OkBtn', CancelBtn: 'CancelBtn' }))
          choices.find(node => node.props.children === en.resources.jsonReload)!.props.onClick()
          assert.equal(confirmations.length, 1, 'Stale reload choices cannot open another confirmation')
        }
        assert.equal(editor.text(), draft)
        assert.equal(reads, 1)
        assert.equal(editor.counts.saved, 0)
      } finally { editor.host.dispose() }
    }
  }
  console.log('PASS JSON stale conflict confirmations and fresh reads protect edited, reopened, switched and unmounted editors')

  const freshConflict = jsonEditor()
  try {
    freshConflict.edit()
    const external = [mcp('a'), mcp('b'), mcp('external')]
    freshConflict.props.items = external
    freshConflict.host.render()
    const oldRead = deferred<Response>(), latestRead = deferred<Response>(), write = deferred<Response>()
    let reads = 0, writes = 0
    globalThis.fetch = async (_url, init) => {
      if (!init?.method) return ++reads === 1 ? oldRead.promise : latestRead.promise
      writes++
      const body = JSON.parse(String(init.body))
      assert.deepEqual(body.expected_servers.map((m: Mcp) => m.name), external.map(m => m.name))
      assert.equal(body.servers[0].description, 'during fresh read')
      return write.promise
    }
    const old = lib.api.listMcps('global')
    const deciding = freshConflict.save().onClick()
    assert.equal(reads, 2, 'Conflict decisions must bypass an older in-flight GET')
    await freshConflict.save().onClick()
    assert.equal(reads, 2, 'Pending fresh reads block duplicate decisions')
    freshConflict.edit('during fresh read')
    latestRead.resolve(envelope(external))
    await deciding
    const saving = confirmations.at(-1)!.onOk()
    freshConflict.edit('during overwrite write')
    const draft = freshConflict.text()
    write.resolve(envelope([{ ...mcp('a'), description: 'during fresh read' }, mcp('b')]))
    await saving
    freshConflict.host.flush()
    assert.equal(writes, 1)
    assert.equal(freshConflict.text(), draft)
    assert.deepEqual(freshConflict.counts, { saved: 1, closed: 0 }, 'A late success notifies and rebases CAS without consuming newer edits')
    assert.equal(freshConflict.alert(), undefined, 'The submitted external snapshot reconciles with our own saved write')
    const decisions = confirmations.length
    globalThis.fetch = async (_url, init) => {
      assert.equal(init?.method, 'PUT', 'The next ordinary save needs no conflict read or overwrite dialog')
      const body = JSON.parse(String(init?.body))
      assert.deepEqual(body.expected_servers.map((m: Mcp) => m.name), ['a', 'b'])
      assert.equal(body.expected_servers[0].description, 'during fresh read', 'CAS uses the last successful write')
      assert.equal(body.servers[0].description, 'during overwrite write')
      assert.ok(!('force' in body))
      return envelope(body.servers)
    }
    await freshConflict.save().onClick()
    freshConflict.host.flush()
    assert.equal(confirmations.length, decisions, 'A confirmed overwrite has only one danger prompt')
    assert.deepEqual(freshConflict.counts, { saved: 2, closed: 1 })
    oldRead.resolve(envelope([mcp('a'), mcp('b')]))
    await old
  } finally { freshConflict.host.dispose() }
  console.log('PASS JSON fresh conflict reads and late successful overwrites preserve newer drafts, advance CAS and allow an ordinary save')

  const reported: number[] = []
  lib.registerApiErrorReporter((_message, error) => { reported.push(error.status) })
  const handledConflict = jsonEditor()
  try {
    handledConflict.edit()
    globalThis.fetch = async (_url, init) => init?.method
      ? Response.json({ code: 409, message: 'Changed elsewhere', data: null }, { status: 409 })
      : envelope([mcp('a'), mcp('b'), mcp('external')])
    await handledConflict.save().onClick()
    assert.equal(confirmations.at(-1)!.okText, en.resources.jsonOverwrite)
    assert.deepEqual(reported, [], 'Handled version conflicts show a decision, not a redundant failure toast')
    confirmations.at(-1)!.onCancel()
    globalThis.fetch = async (_url, init) => init?.method ? failure() : envelope([mcp('a'), mcp('b'), mcp('external')])
    await handledConflict.save().onClick()
    await confirmations.at(-1)!.onOk()
    assert.deepEqual(reported, [500], 'Unrelated failures still use the global error reporter')
  } finally { handledConflict.host.dispose(); lib.registerApiErrorReporter(null) }
  console.log('PASS JSON handled 409s avoid failure toasts without suppressing other API errors')

  const deletedA = jsonEditor()
  try {
    deletedA.edit()
    const draft = deletedA.text()
    deletedA.props.items = [mcp('b')]
    deletedA.host.render()
    assert.equal(deletedA.text(), draft)
    assert.equal(deletedA.alert(), en.resources.jsonConflict)
    assert.equal(deletedA.save().disabled, false)
    globalThis.fetch = async (_url, init) => {
      assert.ok(!init?.method, 'An external deletion of edited A must not be resurrected silently')
      return envelope(deletedA.props.items)
    }
    await deletedA.save().onClick()
    assert.equal(confirmations.at(-1)!.okText, en.resources.jsonOverwrite)
    confirmations.at(-1)!.onCancel()
  } finally { deletedA.host.dispose() }

  const metadata = jsonEditor([{ ...mcp('a'), env: { ONE: '1', TWO: '2' } }, mcp('b')])
  try {
    metadata.edit()
    const draft = metadata.text()
    metadata.props.items = [{ ...metadata.props.items![0], id: 'new-id', created_at: 'later', env: { TWO: '2', ONE: '1' } }, mcp('b')]
    metadata.host.render()
    assert.equal(metadata.text(), draft)
    assert.equal(metadata.alert(), undefined)
    assert.equal(metadata.save().disabled, false)
    globalThis.fetch = async (_url, init) => {
      const body = JSON.parse(String(init?.body))
      assert.deepEqual(body.expected_servers[0].env, { ONE: '1', TWO: '2' })
      return envelope(body.servers)
    }
    await metadata.save().onClick()
    metadata.host.flush()
    assert.equal(metadata.counts.saved, 1)
  } finally { metadata.host.dispose() }
  console.log('PASS JSON baselines ignore metadata and object key order, with a normal successful save')

  for (const newerDraft of [false, true]) {
    const editor = jsonEditor()
    try {
      editor.edit()
      const reply = deferred<Response>()
      globalThis.fetch = async (_url, init) => {
        if (!init?.method) return envelope([mcp('a'), mcp('b'), mcp('external')])
        assert.equal(init.method, 'PUT')
        const body = JSON.parse(String(init.body))
        assert.deepEqual(body.expected_servers.map((m: Mcp) => m.name), ['a', 'b'])
        assert.equal(body.expected_servers[0].description, '')
        assert.equal(body.servers[0].description, 'draft A')
        return reply.promise
      }
      const saving = editor.save().onClick()
      if (newerDraft) editor.edit('newer draft A')
      const draft = editor.text()
      reply.resolve(Response.json({ code: 409, message: 'Changed elsewhere', data: null }, { status: 409 }))
      await saving
      editor.host.flush()
      assert.equal(editor.text(), draft)
      assert.equal(editor.alert(), en.resources.jsonConflict)
      assert.equal(editor.save().disabled, false)
      assert.deepEqual(editor.counts, { saved: 0, closed: 0 })
      assert.equal(confirmations.at(-1)!.content, en.resources.jsonOverwriteConfirm)
      confirmations.at(-1)!.onCancel()
      globalThis.fetch = async (_url, init) => {
        assert.ok(!init?.method, '409 retries require confirmation before any overwrite')
        return envelope([mcp('a'), mcp('b'), mcp('external')])
      }
      await editor.save().onClick()
      confirmations.at(-1)!.onCancel()
      editor.reset().onClick()
      globalThis.fetch = async () => failure()
      await assert.rejects(confirmations.at(-1)!.onOk())
      editor.host.flush()
      assert.equal(editor.text(), draft)
      assert.equal(editor.alert(), en.resources.jsonConflict)
      editor.reset().onClick()
      globalThis.fetch = async () => envelope([mcp('a'), mcp('b'), mcp('external')])
      await confirmations.at(-1)!.onOk()
      editor.host.flush()
      assert.equal(editor.alert(), undefined)
      assert.ok(JSON.parse(editor.text()).mcpServers.external)
    } finally { editor.host.dispose() }
  }
  console.log('PASS JSON save races report 409, preserve newer drafts, and retain conflicts across failed reset reads')

  const unknown = jsonEditor(null)
  try {
    find(unknown.host, 'CodeEditor').onChange('{"mcpServers":{"a":{"command":"fixture","description":"unknown draft"}}}')
    unknown.host.flush()
    const draft = unknown.text()
    unknown.props.items = [mcp('a'), mcp('b')]
    unknown.host.render()
    assert.equal(unknown.text(), draft)
    assert.equal(unknown.save().disabled, true, 'A late initial read cannot establish a dirty draft baseline')
    globalThis.fetch = async () => assert.fail('Unknown editing baseline cannot save')
    await unknown.save().onClick()
    unknown.reset().onClick()
    globalThis.fetch = async () => envelope(unknown.props.items)
    await confirmations.at(-1)!.onOk()
    unknown.host.flush()
    unknown.edit()
    const knownDraft = unknown.text()
    unknown.props.items = null
    unknown.host.render()
    assert.equal(unknown.text(), knownDraft)
    assert.equal(unknown.save().disabled, true)
    assert.equal(unknown.alert(), en.resources.jsonUnavailable)
    globalThis.fetch = async () => assert.fail('Failed refresh cannot save')
    await unknown.save().onClick()
    unknown.reset().onClick()
    globalThis.fetch = async () => failure()
    await assert.rejects(confirmations.at(-1)!.onOk())
    unknown.host.flush()
    assert.equal(unknown.text(), knownDraft)
    unknown.props.items = [mcp('a'), mcp('b')]
    unknown.host.render()
    assert.equal(unknown.save().disabled, false)
  } finally { unknown.host.dispose() }
  console.log('PASS JSON unknown baselines and items=null refresh failures never save or discard drafts')

  for (const observed of ['submitted', 'saved', 'external', 'external-unchanged-draft']) {
    const editor = jsonEditor()
    try {
      editor.edit('submitted A')
      const reply = deferred<Response>()
      const saved = [{ ...mcp('a'), description: 'submitted A' }, mcp('b')]
      const external = [...saved, mcp('external')]
      let writes = 0, reads = 0
      globalThis.fetch = async (_url, init) => {
        assert.equal(init?.method, 'PUT')
        writes++
        const body = JSON.parse(String(init?.body))
        assert.equal(body.expected_servers[0].description, '')
        assert.ok(!('force' in body))
        return reply.promise
      }
      const saving = editor.save().onClick()
      if (observed !== 'external-unchanged-draft') editor.edit('newer A')
      if (observed !== 'submitted') {
        editor.props.items = observed === 'saved' ? saved : external
        editor.host.render()
      }
      const draft = editor.text()
      reply.resolve(envelope(saved))
      await saving
      editor.host.flush()
      assert.equal(editor.text(), draft, 'A receipt never replaces the current draft')
      assert.deepEqual(editor.counts, { saved: 1, closed: 0 })
      assert.equal(find(editor.host, 'Modal').open, true)
      assert.equal(editor.save().disabled, false)
      const conflict = observed.startsWith('external')
      let disk = external
      assert.equal(editor.alert(), conflict ? en.resources.jsonConflict : undefined)
      globalThis.fetch = async (_url, init) => {
        if (!init?.method) { reads++; assert.ok(conflict); return envelope(disk) }
        assert.equal(init.method, 'PUT')
        writes++
        const body = JSON.parse(String(init.body))
        assert.deepEqual(body.expected_servers.map((m: Mcp) => m.name), conflict ? disk.map(m => m.name) : ['a', 'b'])
        assert.equal(body.expected_servers[0].description, 'submitted A', 'The next CAS baseline advances to saved')
        assert.equal(body.servers[0].description, observed === 'external-unchanged-draft' ? 'submitted A' : 'newer A')
        assert.ok(!('force' in body))
        return envelope(body.servers)
      }
      await editor.save().onClick()
      if (conflict) {
        assert.equal(writes, 1, 'A genuinely newer external snapshot remains protected')
        assert.equal(reads, 1)
        assert.equal(confirmations.length, 1)
        if (observed === 'external') {
          disk = [...external, mcp('newer-external')]
          editor.props.items = disk
          editor.host.render()
          await confirmations[0].onOk()
          assert.equal(writes, 1, 'Another external version cannot reuse the previous overwrite decision')
          assert.equal(reads, 2, 'The new decision reads a fresh external snapshot')
          assert.equal(confirmations.length, 2)
          assert.equal(editor.text(), draft)
        }
        await confirmations.at(-1)!.onOk()
      } else {
        assert.equal(reads, 0)
        assert.equal(confirmations.length, 0, 'Our own late success does not create an overwrite prompt')
      }
      editor.host.flush()
      assert.equal(writes, 2)
      assert.deepEqual(editor.counts, { saved: 2, closed: 1 })
    } finally { editor.host.dispose() }
    console.log(`PASS JSON late successful save with ${observed} latest: notify, preserve draft, advance CAS and protect external versions`)
  }

  for (const lifecycle of ['reopen', 'reopen-unchanged', 'scope', 'scope-return', 'scope-return-unchanged', 'reopen-409']) {
    const editor = jsonEditor()
    try {
      editor.edit()
      const reply = deferred<Response>()
      globalThis.fetch = async () => reply.promise
      const saving = editor.save().onClick()
      if (lifecycle.startsWith('reopen')) {
        find(editor.host, 'Modal').onCancel()
        editor.host.flush()
        editor.props.open = true
        editor.host.render()
      } else if (lifecycle.startsWith('scope')) {
        editor.props.scope = 'project:other'
        editor.props.items = [mcp('a', 'project:other'), mcp('b', 'project:other')]
        editor.host.render()
        if (lifecycle.startsWith('scope-return')) {
          editor.props.scope = 'global'
          editor.props.items = [mcp('a'), mcp('b')]
          editor.host.render()
        }
      }
      if (!lifecycle.endsWith('unchanged')) editor.edit('newer draft A')
      const draft = editor.text()
      reply.resolve(lifecycle === 'reopen-409'
        ? Response.json({ code: 409, message: 'Old conflict', data: null }, { status: 409 })
        : envelope([{ ...mcp('a'), description: 'draft A' }, mcp('b')]))
      await saving
      editor.host.flush()
      assert.equal(editor.text(), draft)
      assert.equal(editor.alert(), undefined, 'Old receipts cannot update the newer editor baseline or conflict')
      assert.equal(editor.counts.saved, 0)
      assert.equal(editor.counts.closed, lifecycle.startsWith('reopen') ? 1 : 0)
      editor.props.items = [mcp('a', editor.props.scope), mcp('b', editor.props.scope)]
      editor.host.render()
      assert.equal(editor.alert(), undefined, 'The newer draft still owns its original baseline')
      if (lifecycle.endsWith('unchanged')) editor.edit('current lifetime draft')
      assert.equal(editor.save().disabled, false)
      globalThis.fetch = async (_url, init) => {
        const body = JSON.parse(String(init?.body))
        assert.equal(body.expected_servers[0].description, '')
        return envelope(body.servers)
      }
      await editor.save().onClick()
      editor.host.flush()
      assert.equal(editor.counts.saved, 1)
    } finally { editor.host.dispose() }
  }
  console.log('PASS JSON reopened editors, scope switches and A -> B -> A reject stale receipts even without another edit')

  for (const lifecycle of ['reopen', 'scope-return']) {
    const editor = jsonEditor()
    try {
      editor.edit('submitted A')
      const onSaved = editor.props.onSaved
      editor.props.onSaved = () => {
        onSaved()
        if (lifecycle === 'reopen') {
          find(editor.host, 'Modal').onCancel()
          editor.host.flush()
          editor.props.open = true
          editor.host.render()
        } else {
          editor.props.scope = 'project:other'
          editor.props.items = [mcp('a', 'project:other'), mcp('b', 'project:other')]
          editor.host.render()
          editor.props.scope = 'global'
          editor.props.items = [mcp('a'), mcp('b')]
          editor.host.render()
        }
        editor.edit('new notification lifetime')
      }
      editor.host.render()
      globalThis.fetch = async (_url, init) => {
        assert.equal(init?.method, 'PUT')
        return envelope(JSON.parse(String(init?.body)).servers)
      }
      await editor.save().onClick()
      editor.host.flush()
      assert.equal(editor.counts.saved, 1, 'The successful write is notified exactly once')
      assert.equal(editor.counts.closed, lifecycle === 'reopen' ? 1 : 0, 'Notification cannot close a newer lifetime')
      assert.equal(find(editor.host, 'Modal').open, true)
      assert.equal(editor.text().includes('new notification lifetime'), true)
      editor.props.onSaved = onSaved
      editor.host.render()
      globalThis.fetch = async (_url, init) => {
        assert.equal(init?.method, 'PUT')
        const body = JSON.parse(String(init?.body))
        assert.equal(body.expected_servers[0].description, '', 'The notification roundtrip owns its new baseline')
        return envelope(body.servers)
      }
      await editor.save().onClick()
      editor.host.flush()
      assert.equal(editor.counts.saved, 2)
    } finally { editor.host.dispose() }
  }
  console.log('PASS JSON onSaved notifications cannot close or rebase a reopened or roundtrip editor')

  const failedReload = jsonEditor()
  try {
    failedReload.edit()
    const draft = failedReload.text()
    failedReload.reset().onClick()
    globalThis.fetch = async () => failure()
    await assert.rejects(confirmations.at(-1)!.onOk())
    failedReload.host.flush()
    assert.equal(failedReload.text(), draft)
    assert.equal(failedReload.alert(), en.resources.jsonUnavailable)
    assert.equal(failedReload.save().disabled, true)
    globalThis.fetch = async () => assert.fail('A failed latest read blocks saving')
    await failedReload.save().onClick()
    failedReload.reset().onClick()
    globalThis.fetch = async () => envelope([mcp('a'), mcp('b')])
    await confirmations.at(-1)!.onOk()
    failedReload.host.flush()
    assert.equal(failedReload.alert(), undefined)
  } finally { failedReload.host.dispose() }

  for (const phase of ['confirmation', 'read']) {
    const editor = jsonEditor()
    try {
      editor.edit()
      editor.reset().onClick()
      const confirmation = confirmations.at(-1)!
      const reply = deferred<Response>()
      let reads = 0
      globalThis.fetch = async () => { reads++; return reply.promise }
      const resetting = phase === 'read' ? confirmation.onOk() : undefined
      find(editor.host, 'Modal').onCancel()
      editor.host.flush()
      editor.props.open = true
      editor.host.render()
      editor.edit('reopened draft A')
      const draft = editor.text()
      if (phase === 'confirmation') await confirmation.onOk()
      else {
        reply.resolve(envelope([mcp('a'), mcp('external')]))
        await resetting
      }
      editor.host.flush()
      assert.equal(reads, phase === 'read' ? 1 : 0)
      assert.equal(editor.text(), draft)
      assert.equal(editor.alert(), undefined)
      assert.equal(editor.save().disabled, false)
    } finally { editor.host.dispose() }
  }
  console.log('PASS JSON failed reloads block saves and stale reset confirmations/reads cannot affect reopened drafts')

  const lateReset = jsonEditor()
  try {
    lateReset.edit()
    lateReset.reset().onClick()
    const oldRead = deferred<Response>(), freshRead = deferred<Response>()
    let reads = 0
    globalThis.fetch = async () => ++reads === 1 ? oldRead.promise : freshRead.promise
    const direct = lib.api.listMcps('global')
    const resetting = confirmations.at(-1)!.onOk()
    assert.equal(reads, 2, 'Confirmed reload bypasses an earlier in-flight GET')
    lateReset.edit('edited while reload pending')
    const draft = lateReset.text()
    freshRead.resolve(envelope([mcp('a'), mcp('b'), mcp('external')]))
    await resetting
    lateReset.host.flush()
    assert.equal(lateReset.text(), draft, 'A reset reply cannot discard edits made after confirmation')
    assert.equal(lateReset.reset().loading, false, 'Late reset cannot leave the editor stuck loading')
    assert.equal(lateReset.alert(), en.resources.jsonConflict, 'A fresh read still exposes the external conflict without rebasing newer edits')
    assert.equal(lateReset.save().disabled, false)
    oldRead.resolve(envelope([mcp('a'), mcp('b')]))
    await direct
  } finally { lateReset.host.dispose() }
  console.log('PASS JSON confirmed resets use fresh reads and protect edits made while reloading')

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
