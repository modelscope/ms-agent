import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import ts from 'typescript'
import { api } from '../app/lib/api'
import { fromMcpServers, toMcpServers } from '../app/components/resources/mcpJson'
import en from '../app/lib/locales/en.json'
import type { Mcp, Project, Scope } from '../app/lib/types'

// Independent fixture: execute the real components, API and JSON conversion.
// Only hook scheduling, route context and visual children are substituted.
// In particular renderOnly deliberately does NOT run layout/passive effects.
type Node = { type: any; props: any; key?: string }
type Cell = { value?: any; deps?: unknown[]; cleanup?: () => void }
let active: Host
const same = (a?: unknown[], b?: unknown[]) => !!a && !!b && a.length === b.length
  && a.every((v, i) => Object.is(v, b[i]))
const jsx = (type: any, props: any, key?: string): Node => ({ type, props, key })
class Host {
  cells: Cell[] = []
  cursor = 0
  dirty = true
  layouts: (() => void)[] = []
  effects: (() => void)[] = []
  tree!: Node
  unmounted = false
  writesAfterUnmount = 0
  form = {
    values: {} as Record<string, any>,
    validation: undefined as Promise<Record<string, any>> | undefined,
    setFieldsValue: (values: Record<string, any>) => Object.assign(this.form.values, values),
    resetFields: () => { this.form.values = { transport: 'sse', description: '' } },
    validateFields: () => this.form.validation ?? Promise.resolve({ ...this.form.values })
  }
  constructor(readonly component: (props: any) => Node, public props: any) {}
  renderOnly() {
    for (let count = 0; this.dirty; count++) {
      assert.ok(count < 30, 'render must converge')
      this.dirty = false
      this.cursor = 0
      active = this
      this.tree = this.component(this.props)
    }
    return this.tree
  }
  flush() {
    for (let count = 0; this.dirty || this.layouts.length || this.effects.length; count++) {
      assert.ok(count < 30, 'effects must converge')
      this.renderOnly()
      this.layouts.splice(0).forEach(run => run())
      if (!this.dirty) this.effects.splice(0).forEach(run => run())
    }
    return this.tree
  }
  update(props: any, commit = true) {
    this.props = props
    this.dirty = true
    return commit ? this.flush() : this.renderOnly()
  }
  dispose() {
    if (this.unmounted) return
    this.cells.forEach(cell => cell.cleanup?.())
    this.unmounted = true
  }
  find(type: string) {
    const node = nodes(this.tree).find(node => node.type === type)
    assert.ok(node, `missing ${type}`)
    return node.props
  }
}
const hooks = {
  useState(initial: any) {
    const host = active, cell = host.cells[host.cursor++] ??= {}
    if (!('value' in cell)) cell.value = typeof initial === 'function' ? initial() : initial
    return [cell.value, (next: any) => {
      if (host.unmounted) host.writesAfterUnmount++
      const value = typeof next === 'function' ? next(cell.value) : next
      if (!Object.is(value, cell.value)) { cell.value = value; host.dirty = true }
    }]
  },
  useRef(initial: any) { const cell = active.cells[active.cursor++] ??= {}; return cell.value ??= { current: initial } },
  useMemo(load: () => any, deps?: unknown[]) {
    const cell = active.cells[active.cursor++] ??= {}
    if (!same(cell.deps, deps)) { cell.value = load(); cell.deps = deps }
    return cell.value
  },
  useCallback(callback: any, deps?: unknown[]) { return hooks.useMemo(() => callback, deps) },
  useEffect(effect: () => any, deps?: unknown[]) { schedule(effect, deps, false) },
  useLayoutEffect(effect: () => any, deps?: unknown[]) { schedule(effect, deps, true) }
}
function schedule(effect: () => any, deps: unknown[] | undefined, layout: boolean) {
  const host = active, cell = host.cells[host.cursor++] ??= {}
  if (same(cell.deps, deps)) return
  cell.deps = deps
  ;(layout ? host.layouts : host.effects).push(() => { cell.cleanup?.(); cell.cleanup = effect() })
}
function nodes(tree: any): Node[] {
  if (!tree || typeof tree !== 'object') return []
  if (Array.isArray(tree)) return tree.flatMap(nodes)
  if (!('type' in tree) || !('props' in tree)) return []
  return [tree, ...Object.values(tree.props).flatMap(nodes)]
}
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}
async function tick(...hosts: Host[]) {
  await new Promise<void>(done => setImmediate(done))
  hosts.filter(host => !host.unmounted).forEach(host => host.flush())
}
const notices: string[] = []
const errors: string[] = []
let scope: Scope = 'global'
let catalog: Mcp[] = []
const memoryEvents = new Map<string, () => void>()
const antd = {
  App: { useApp: () => ({ message: { success: (text: string) => notices.push(text), error: (text: string) => errors.push(text) } }) },
  Form: Object.assign('Form', {
    useForm: () => { const host = active; return [hooks.useMemo(() => host.form, [])] },
    useWatch: (name: string, form: Host['form']) => form.values[name], Item: 'FormItem'
  }),
  Input: Object.assign('Input', { TextArea: 'TextArea' }),
  Radio: Object.assign('Radio', { Group: 'RadioGroup' }),
  Typography: { Paragraph: 'Paragraph' }, Button: 'Button', Modal: 'Modal', Segmented: 'Segmented',
  Popconfirm: 'Popconfirm', Tooltip: 'Tooltip', Pagination: 'Pagination'
}
function load(relative: string, name: string): (props: any) => Node {
  const source = readFileSync(new URL(relative, import.meta.url), 'utf8')
  const compiled = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX
  } }).outputText
  const exports: any = {}
  const require = (id: string): any => {
    if (id === 'react') return hooks
    if (id === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment: 'Fragment' }
    if (id === 'antd') return antd
    if (id === '~/lib/api') return { api }
    if (id === '~/lib/i18n') return { useT: () => ({ t: en }) }
    if (id === './mcpJson') return { fromMcpServers, toMcpServers }
    if (id === 'react-router') return { useSearchParams: () => [new URLSearchParams({ scope })] }
    if (id === '~/lib/resources') return { useMcps: () => ({ items: catalog, failed: false, refreshing: false, refresh: async () => {} }) }
    if (id === '~/lib/mcpHealth') return { useMcpHealth: () => ({ rows: {}, sweeping: false, check: async () => ({}) }) }
    if (id === '~/lib/events') return {
      useOnProjectSettingsChanged: (callback: () => void, _fields: string[], key: string) => hooks.useEffect(() => {
        memoryEvents.set(key, callback)
        return () => { memoryEvents.delete(key) }
      }, [callback, key])
    }
    return new Proxy({}, { get: (_target, key) => key === 'default' ? id : String(key) })
  }
  new Function('require', 'exports', compiled)(require, exports)
  return exports[name]
}
const MemoryCard = load('../app/components/widgets/MemoryCard.tsx', 'MemoryCard')
const McpCustomModal = load('../app/components/resources/McpCustomModal.tsx', 'McpCustomModal')
const McpsPanel = load('../app/components/resources/McpsPanel.tsx', 'McpsPanel')
class MemoryFixture {
  boundary: Host
  content!: Host
  retired: Host[] = []
  constructor(project: Project) { this.boundary = new Host(MemoryCard, { project }); this.update(project) }
  update(project: Project, commit = true) {
    const tree = this.boundary.update({ project }, false)
    if (typeof tree.type === 'function') {
      if (!this.content || this.content.props.key !== tree.key) {
        if (this.content) { this.content.dispose(); this.retired.push(this.content) }
        this.content = new Host(tree.type, { ...tree.props, key: tree.key })
      } else this.content.update({ ...tree.props, key: tree.key }, false)
    } else this.content = this.boundary // Also exercises the pre-fix, unkeyed component.
    if (commit) this.content.flush()
    else this.content.renderOnly()
  }
  dispose() { this.content.dispose(); this.boundary.dispose() }
}
const project = (id: string, extra: Partial<Project> = {}) => ({ id, memory_enabled: true, memory_embed_model: 'model', ...extra }) as Project
const mcp = (id: string, scope: Scope = 'global') => ({ id, name: id, scope, transport: 'sse', endpoint: `https://${id}`, description: '', enabled: true, created_at: '' }) as Mcp
const envelope = (data: unknown) => Response.json({ code: 0, message: 'success', data })
const failure = () => Response.json({ code: 500, message: 'fixture failure', data: null }, { status: 500 })
const item = (content: string) => ({ id: 'shared', content })
const health = (model: string, mismatch = false) => ({ embedder: { model, provider: model, mode: 'provider' },
  ...(mismatch ? { error: { code: 'embedder_mismatch', message: `mismatch ${model}` } } : {}) })
const originalFetch = globalThis.fetch
const timeout = setTimeout(() => { throw new Error('Memory/MCP lifecycle checks timed out') }, 15_000)

try {
  const reads: string[] = []
  const rows = deferred<Response>(), status = deferred<Response>()
  globalThis.fetch = async (url, init) => {
    assert.ok(!init?.method, 'retained old actions must not issue a write')
    const path = String(url); reads.push(path)
    if (path.includes('/B/')) return (path.endsWith('/items') ? rows.promise : status.promise).then(response => response.clone())
    return envelope(path.endsWith('/items') ? [item('A fact')] : health('A model'))
  }
  const memory = new MemoryFixture(project('A'))
  try {
    await tick(memory.content)
    assert.equal(memory.content.find('Paragraph').children, 'A fact')
    const oldDelete = memory.content.find('Popconfirm').onConfirm
    memory.update(project('B'), false)
    assert.equal(memory.content.find('WidgetCard').count, 0)
    assert.equal(memory.content.find('WidgetCard').extra, undefined)
    assert.ok(nodes(memory.content.tree).some(node => node.type === 'DeferredSkeleton'))
    assert.ok(!nodes(memory.content.tree).some(node => node.type === 'Paragraph' || node.type === 'Popconfirm'))
    assert.equal(reads.length, 2, 'render isolation does not itself refresh')
    memory.content.flush()
    assert.equal(reads.length, 4, 'one list/status pair per scope')
    await oldDelete()
    rows.resolve(envelope([item('B fact')]))
    status.resolve(envelope(health('B model')))
    await tick(memory.content)
    assert.equal(memory.content.find('Paragraph').children, 'B fact')
    memory.update(project('B', { name: 'unrelated rename' }))
    assert.equal(reads.length, 4, 'unrelated props do not refresh')
    memoryEvents.get('project:B')!()
    await tick(memory.content)
    assert.equal(reads.length, 6, 'one refresh per memory event')
    const get = globalThis.fetch
    globalThis.fetch = async (url, init) => {
      if (!init?.method) return get(url, init)
      assert.equal(init.method, 'DELETE')
      assert.match(String(url), /\/B\/memory\/items\/shared$/)
      return envelope(null)
    }
    await memory.content.find('Popconfirm').onConfirm()
    memory.content.flush()
    assert.equal(memory.content.find('WidgetCard').count, 0)
    assert.equal(reads.length, 6, 'successful local deletion does not trigger another read pair')
  } finally { memory.dispose() }
  console.log('PASS MemoryCard A -> B isolates items/status/loading/actions before effects, without duplicate refreshes')

  for (const operation of ['read', 'delete', 'rebuild', 'rebuild-failure']) {
    notices.length = 0
    const old = deferred<Response>(), current = deferred<Response>()
    let writes = 0
    globalThis.fetch = async (url, init) => {
      const path = String(url)
      if (init?.method) { writes++; return path.includes('/A/') ? old.promise : current.promise }
      if (operation === 'read' && path.includes('/A/')) return old.promise
      return envelope(path.endsWith('/items') ? [item(path.includes('/A/') ? 'A fact' : 'B fact')] : health(path.includes('/A/') ? 'A' : 'B', operation.startsWith('rebuild')))
    }
    const memory = new MemoryFixture(project('A'))
    try {
      await tick(memory.content)
      const retired = memory.content
      const pending = operation === 'read' ? undefined : retired.find('Popconfirm').onConfirm()
      memory.update(project('B'))
      await tick(memory.content)
      const next = operation.startsWith('rebuild') ? memory.content.find('Popconfirm').onConfirm() : undefined
      old.resolve(operation === 'rebuild-failure' ? failure() : envelope(operation === 'read' ? [item('late A')] : { reused: false, migrated: 1 }))
      await pending
      await tick(memory.content)
      assert.equal(retired.writesAfterUnmount, 0, `${operation} must not write after scope retirement`)
      assert.equal(notices.length, 0, 'old rebuilds cannot announce success in the new scope')
      if (operation.startsWith('rebuild')) {
        assert.equal(memory.content.find('Button').loading, true, 'old finally cannot unlock the current rebuild')
        current.resolve(envelope({ reused: true, migrated: 0 }))
        await next
        memory.content.flush()
        assert.equal(memory.content.find('Button').loading, false)
        assert.equal(notices.length, 1)
      } else assert.equal(memory.content.find('Paragraph').children, 'B fact', 'shared item ids remain scope isolated')
      assert.equal(writes, operation === 'read' ? 0 : operation.startsWith('rebuild') ? 2 : 1)
    } finally { memory.dispose() }
  }
  console.log('PASS MemoryCard stale reads, deletes, rebuild success/failure and finally cannot change the new scope')

  let readsAfterConfig = 0
  globalThis.fetch = async url => { readsAfterConfig++; return envelope(String(url).endsWith('/items') ? [item('fact')] : health('model')) }
  const configured = new MemoryFixture(project('A'))
  try {
    await tick(configured.content)
    configured.update(project('A', { memory_embed_model: 'new model' }), false)
    assert.equal(configured.content.find('WidgetCard').count, 0)
    configured.content.flush()
    await tick(configured.content)
    configured.update(project('A', { memory_enabled: false }))
    assert.equal(readsAfterConfig, 4, 'memory disabled never calls memory endpoints')
    configured.update(project('A'))
    await tick(configured.content)
    assert.equal(readsAfterConfig, 6)
  } finally { configured.dispose() }
  console.log('PASS MemoryCard embedder changes and disable/re-enable reset scope with exactly one read pair')

  const oldDelete = deferred<Response>()
  let roundtripWrites = 0
  globalThis.fetch = async (url, init) => {
    if (init?.method) { roundtripWrites++; return oldDelete.promise }
    return envelope(String(url).endsWith('/items') ? [item('current lifetime')] : health('model'))
  }
  const roundtrip = new MemoryFixture(project('A'))
  try {
    await tick(roundtrip.content)
    const retired = roundtrip.content
    const deleting = retired.find('Popconfirm').onConfirm()
    roundtrip.update(project('B')); await tick(roundtrip.content)
    roundtrip.update(project('A')); await tick(roundtrip.content)
    oldDelete.resolve(envelope(null)); await deleting
    await retired.find('Popconfirm').onConfirm()
    roundtrip.content.flush()
    assert.equal(roundtrip.content.find('Paragraph').children, 'current lifetime')
    assert.equal(roundtripWrites, 1, 'retired actions remain inert after A -> B -> A')
    assert.equal(retired.writesAfterUnmount, 0)
  } finally { roundtrip.dispose() }
  console.log('PASS MemoryCard A -> B -> A cannot reuse old deletion receipts or actions')

  function modal(editing = false) {
    const counts = { saved: 0, closed: 0 }
    const props = { open: true, scope: 'global' as Scope, editingMcp: editing ? mcp('A') : null,
      onSaved() { counts.saved++ }, onClose() { counts.closed++; host.update({ ...host.props, open: false }) } }
    const host = new Host(McpCustomModal, props)
    host.flush()
    return { host, counts }
  }
  function draft(host: Host, tab: 'form' | 'json', name: string) {
    if (tab === 'form') host.form.setFieldsValue({ name, endpoint: `https://${name}`, transport: 'sse', description: name })
    else {
      host.find('Segmented').onChange('json'); host.flush()
      host.find('CodeEditor').onChange(JSON.stringify({ mcpServers: { [name]: { url: `https://${name}`, description: name } } }))
      host.flush()
    }
  }
  function text(host: Host, tab: 'form' | 'json') { return tab === 'form' ? JSON.stringify(host.form.values) : host.find('CodeEditor').value }

  for (const tab of ['form', 'json'] as const) for (const editing of [false, true]) {
    for (const lifecycle of ['reopen', 'scope', 'scope-return', 'editing', 'editing-return', 'unmount', 'reopen-failure']) {
      const { host, counts } = modal(editing)
      const old = deferred<Response>(), next = deferred<Response>()
      const writes: { path: string; body: any }[] = []
      globalThis.fetch = async (url, init) => {
        writes.push({ path: new URL(String(url), 'http://fixture').pathname, body: JSON.parse(String(init?.body)) })
        return writes.length === 1 ? old.promise : next.promise
      }
      try {
        draft(host, tab, 'old draft')
        const saving = host.find('Modal').onOk()
        await tick(host)
        assert.equal(writes.length, 1)
        assert.equal(writes[0].path, editing ? '/api/mcps/A' : '/api/mcps')
        if (!editing) assert.equal(writes[0].body.scope, 'global')
        // A catalog refresh for the same identity must not reset a pending form.
        if (editing) {
          const before = text(host, tab)
          host.update({ ...host.props, editingMcp: { ...mcp('A'), description: 'server refresh' } })
          assert.equal(text(host, tab), before)
          assert.equal(host.find('Modal').okButtonProps.loading, true)
        }
        if (lifecycle === 'unmount') host.dispose()
        else {
          if (lifecycle.startsWith('reopen')) {
            host.find('Modal').onCancel()
            host.update({ ...host.props, open: true })
          } else if (lifecycle.startsWith('scope')) {
            host.update({ ...host.props, scope: 'project:B' })
            if (lifecycle === 'scope-return') host.update({ ...host.props, scope: 'global' })
          } else {
            host.update({ ...host.props, editingMcp: mcp('B') })
            if (lifecycle === 'editing-return') host.update({ ...host.props, editingMcp: editing ? mcp('A') : null })
          }
          assert.equal(host.find('Modal').okButtonProps.loading, false, 'new lifetime must not inherit old submitting')
          draft(host, tab, 'new draft')
        }
        const before = lifecycle === 'unmount' ? '' : text(host, tab)
        const currentSave = lifecycle === 'unmount' ? undefined : host.find('Modal').onOk()
        await tick(host)
        old.resolve(lifecycle === 'reopen-failure' ? failure() : envelope(mcp('saved old')))
        if (lifecycle === 'reopen-failure') await assert.rejects(saving)
        else await saving
        await tick(host)
        assert.equal(counts.saved, 0, `${tab}/${editing}/${lifecycle}: stale success cannot notify the parent`)
        assert.equal(host.writesAfterUnmount, 0)
        if (lifecycle !== 'unmount') {
          assert.equal(text(host, tab), before)
          assert.equal(host.find('Modal').open, true)
          assert.equal(host.find('Modal').okButtonProps.loading, true, 'old finally cannot clear newer pending')
          await host.find('Modal').onOk()
          assert.equal(writes.length, 2, 'duplicate clicks cannot bypass newer pending')
          next.resolve(envelope(mcp('saved new')))
          await currentSave
          host.flush()
          assert.equal(counts.saved, 1)
          assert.equal(host.find('Modal').okButtonProps.loading, false)
        }
      } finally { host.dispose() }
    }
  }
  console.log('PASS MCP form/JSON create/edit saves guard reopen, scope/identity roundtrips, refreshes, unmount and failures')

  for (const lifecycle of ['reopen', 'scope', 'editing', 'unmount']) {
    const { host, counts } = modal()
    const validation = deferred<Record<string, any>>()
    let writes = 0
    globalThis.fetch = async () => { writes++; return envelope(mcp('unexpected')) }
    try {
      host.form.validation = validation.promise
      const saving = host.find('Modal').onOk()
      await host.find('Modal').onOk()
      if (lifecycle === 'unmount') host.dispose()
      else if (lifecycle === 'reopen') { host.find('Modal').onCancel(); host.update({ ...host.props, open: true }) }
      else host.update({ ...host.props, ...(lifecycle === 'scope' ? { scope: 'project:B' } : { editingMcp: mcp('B') }) })
      validation.resolve({ name: 'old', endpoint: 'https://old', transport: 'sse' })
      await saving
      await tick(host)
      assert.equal(writes, 0, 'obsolete validation must never start a server write')
      assert.equal(counts.saved, 0)
      assert.equal(host.writesAfterUnmount, 0)
    } finally { host.dispose() }
  }
  console.log('PASS MCP lifetime is captured before async validation and duplicate validation submissions are blocked')

  for (const tab of ['form', 'json'] as const) {
    const { host, counts } = modal()
    let writes = 0
    globalThis.fetch = async () => ++writes === 1 ? failure() : envelope(mcp('retry'))
    try {
      draft(host, tab, 'retry draft')
      const before = text(host, tab)
      await assert.rejects(host.find('Modal').onOk())
      host.flush()
      assert.equal(text(host, tab), before)
      assert.equal(host.find('Modal').okButtonProps.loading, false)
      assert.equal(counts.saved, 0)
      await host.find('Modal').onOk()
      host.flush()
      assert.equal(writes, 2)
      assert.equal(counts.saved, 1)
    } finally { host.dispose() }
  }
  const invalid = modal(true)
  let invalidWrites = 0
  globalThis.fetch = async () => { invalidWrites++; return envelope(mcp('unexpected')) }
  try {
    invalid.host.find('Segmented').onChange('json'); invalid.host.flush()
    invalid.host.find('CodeEditor').onChange('not JSON'); invalid.host.flush()
    const errorsBefore = errors.length
    await invalid.host.find('Modal').onOk(); invalid.host.flush()
    assert.equal(errors.length, errorsBefore + 1)
    assert.equal(invalid.host.find('Modal').okButtonProps.loading, false)
    invalid.host.find('CodeEditor').onChange(JSON.stringify({ mcpServers: { one: { command: 'one' }, two: { command: 'two' } } }))
    invalid.host.flush(); await invalid.host.find('Modal').onOk(); invalid.host.flush()
    assert.equal(errors.at(-1), en.mcpImport.editSingleOnly)
    assert.equal(invalidWrites, 0, 'invalid JSON and multi-server edits never write')
    invalid.host.find('CodeEditor').onChange('{"mcpServers":{}}'); invalid.host.flush()
    await invalid.host.find('Modal').onOk(); invalid.host.flush()
    assert.equal(invalid.counts.closed, 1)
    assert.equal(invalid.counts.saved, 0)
  } finally { invalid.host.dispose() }
  console.log('PASS current MCP failures retain drafts and allow retry; invalid, multi-edit and empty JSON preserve validation behavior')

  // Exercise the real McpsPanel callbacks, not a guarded replacement callback.
  for (const tab of ['form', 'json'] as const) for (const editing of [false, true]) {
    scope = 'global'; catalog = [mcp('A'), mcp('B')]
    const parent = new Host(McpsPanel, { importing: editing ? null : 'custom',
      onImportingChange(value: string | null) { parent.update({ ...parent.props, importing: value }) } })
    parent.flush()
    if (editing) { parent.find('McpCard').onEdit(); parent.flush() }
    const editor = new Host(McpCustomModal, parent.find('McpCustomModal'))
    editor.flush()
    const sync = () => { parent.flush(); editor.update(parent.find('McpCustomModal')) }
    const old = deferred<Response>(), next = deferred<Response>()
    let writes = 0
    globalThis.fetch = async () => ++writes === 1 ? old.promise : next.promise
    try {
      draft(editor, tab, 'old draft')
      const saving = editor.find('Modal').onOk()
      await tick(editor)
      editor.find('Modal').onCancel(); sync()
      if (editing) {
        nodes(parent.tree).filter(node => node.type === 'McpCard')[1].props.onEdit()
        parent.flush()
      } else parent.update({ ...parent.props, importing: 'custom' })
      sync()
      draft(editor, tab, 'new draft')
      const current = editor.find('Modal').onOk()
      await tick(editor)
      const before = text(editor, tab)
      old.resolve(envelope(mcp('old receipt')))
      await saving; sync()
      assert.equal(editor.find('Modal').open, true, 'actual parent must keep the reopened modal open')
      assert.equal(text(editor, tab), before)
      assert.equal(editor.find('Modal').okButtonProps.loading, true)
      next.resolve(envelope(mcp('new receipt')))
      await current; sync()
      assert.equal(editor.find('Modal').open, false, 'current successful save still closes the actual parent')
      assert.equal(writes, 2)
    } finally { editor.dispose(); parent.dispose() }
  }
  console.log('PASS actual McpsPanel create/edit callbacks preserve reopened form/JSON drafts and close only the current save')

  const bulk = modal()
  const bulkReply = deferred<Response>()
  let bulkWrites = 0
  globalThis.fetch = async () => { bulkWrites++; return bulkReply.promise }
  try {
    bulk.host.find('Segmented').onChange('json'); bulk.host.flush()
    bulk.host.find('CodeEditor').onChange(JSON.stringify({ mcpServers: { one: { command: 'one' }, two: { command: 'two' } } }))
    bulk.host.flush()
    const saving = bulk.host.find('Modal').onOk()
    bulk.host.find('Modal').onCancel()
    bulk.host.update({ ...bulk.host.props, open: true })
    bulkReply.resolve(envelope(mcp('one')))
    await saving; bulk.host.flush()
    assert.equal(bulkWrites, 1, 'cancelled bulk imports cannot continue issuing obsolete writes')
    assert.equal(bulk.counts.saved, 0)
    assert.equal(bulk.host.find('Modal').okButtonProps.loading, false)
  } finally { bulk.host.dispose() }
  console.log('PASS cancelled JSON bulk imports stop before the next server write')
} finally {
  globalThis.fetch = originalFetch
  clearTimeout(timeout)
}
