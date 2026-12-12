import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import ts from 'typescript'
import * as draftStore from '../app/lib/composerDraft'
import type { ComposerDraft } from '../app/lib/composerDraft'
import { ApiError, api, describeFailure, enqueueApiWrite, waitForApiWrites, registerApiErrorReporter } from '../app/lib/api'
import * as sessionChat from '../app/lib/sessionChat'
import * as agentProvider from '../app/lib/agentProvider'
import type { AgentInput } from '../app/lib/agentProvider'

// Execute the real component modules with a deterministic hook/host fixture.
// No DOM, server, new dependencies, timing sleeps, or production test switches.
// `any` is confined to the transpiled module/JSX host boundary.
type Node = { type: any; props: any }
const jsx = (type: any, props: any): Node => ({ type, props })
const depsEqual = (a?: unknown[], b?: unknown[]) => !!a && !!b &&
  a.length === b.length && a.every((value, index) => Object.is(value, b[index]))
let active: Fixture
class Fixture {
  cells: any[] = []
  cursor = 0
  dirty = true
  tree!: Node
  effects: (() => void)[] = []
  layouts: (() => void)[] = []
  unmounted = false
  writesAfterUnmount = 0
  senderProps: any
  senderChanges = { clear: 0, insert: 0, emptyClear: 0 }
  sender = {
    slots: [] as ComposerDraft['slots'], focus() {},
    clear: () => {
      if (!this.sender.slots.length) this.senderChanges.emptyClear++
      this.sender.slots = []
      this.senderChanges.clear++
      this.changeSender()
    },
    insert: (slots: ComposerDraft['slots']) => {
      this.sender.slots.push(...slots)
      this.senderChanges.insert++
      this.changeSender()
    },
    getValue: () => ({ slotConfig: this.sender.slots })
  }
  changeSender() {
    // Match Sender's synchronous callbacks, including clear() on an empty input.
    const text = this.sender.slots.map(slot => slot.type === 'text' ? slot.value : '').join('')
    this.senderProps.onChange(text, undefined, this.sender.slots)
  }
  constructor(readonly component: (props: any) => Node, public props: any) { this.flush() }
  flush() {
    let renders = 0
    while (this.dirty) {
      assert.ok(++renders < 30, 'fixture render must settle')
      this.dirty = false
      this.cursor = 0
      active = this
      this.tree = this.component(this.props)
      for (const node of nodes(this.tree)) {
        if (node.type === 'StableSender') {
          this.senderProps = node.props
          node.props.ref.current = this.sender
        }
      }
      this.layouts.splice(0).forEach(run => run())
      this.effects.splice(0).forEach(run => run())
    }
  }
  update(props: any) { this.props = props; this.dirty = true; this.flush() }
  unmount() { this.cells.forEach(cell => cell.cleanup?.()); this.unmounted = true }
  find(type: string) {
    const node = nodes(this.tree).find(node => node.type === type)
    assert.ok(node, `missing ${type}`)
    return node
  }
}
const hooks = {
  useContext(context: any) { return context === 'MessageErrorContext' ? forkError : null },
  useState(value: any) {
    const owner = active, index = owner.cursor++
    if (!owner.cells[index]) owner.cells[index] = { value: typeof value === 'function' ? value() : value }
    return [owner.cells[index].value, (next: any) => {
      if (owner.unmounted) owner.writesAfterUnmount++
      const cell = owner.cells[index]
      const value = typeof next === 'function' ? next(cell.value) : next
      if (!Object.is(value, cell.value)) { cell.value = value; owner.dirty = true }
    }]
  },
  useRef(value: any) {
    const owner = active, index = owner.cursor++
    return owner.cells[index] ??= { current: value }
  },
  useMemo(fn: () => any, deps?: unknown[]) {
    const owner = active, index = owner.cursor++
    const old = owner.cells[index]
    if (!old || !depsEqual(old.deps, deps)) owner.cells[index] = { deps, value: fn() }
    return owner.cells[index].value
  },
  useCallback(fn: () => any, deps?: unknown[]) { return hooks.useMemo(() => fn, deps) },
  useEffect(fn: () => any, deps?: unknown[]) { effect(fn, deps, false) },
  useLayoutEffect(fn: () => any, deps?: unknown[]) { effect(fn, deps, true) }
}
function effect(fn: () => any, deps: unknown[] | undefined, layout: boolean) {
  const owner = active, index = owner.cursor++, old = owner.cells[index]
  if (old && depsEqual(old.deps, deps)) return
  const cell = { deps, cleanup: old?.cleanup }
  owner.cells[index] = cell
  ;(layout ? owner.layouts : owner.effects).push(() => {
    cell.cleanup?.()
    cell.cleanup = fn()
  })
}
function nodes(value: any): Node[] {
  if (!value || typeof value !== 'object') return []
  if (Array.isArray(value)) return value.flatMap(nodes)
  if (!('type' in value) || !('props' in value)) return []
  return [value, ...Object.values(value.props).flatMap(nodes)]
}
const form = {
  values: { name: '', instructions: '', local_path: '' }, resets: 0,
  setFieldsValue(value: any) { Object.assign(this.values, value) },
  resetFields() { this.resets++; this.values = { name: '', instructions: '', local_path: '' } },
  async validateFields() { return { ...this.values } }
}
const settings = { default_memory_enabled: true, default_memory_backend: 'file', default_model_id: 'fixture-model' }
const memoryModelDefaults = { memory_llm_provider_id: null, memory_llm_model: null, memory_embed_mode: 'provider',
  memory_embed_provider_id: null, memory_embed_model: null, memory_recall_top_k: null }
const eligibleModels = [{ id: 'fixture-model', provider_id: 'fixture-provider', effective_supports_vision: true }]
const eligibleProviders = [{ id: 'fixture-provider', enabled: true }]
let selectionReady = () => Promise.resolve({ modelId: 'fixture-model', reasoningEffort: undefined })
let throwAfterTransfer = false
let defaults: Promise<any> | undefined
let dropped: Promise<{ file: File; path: string }[]> = Promise.resolve([])
let dropCalls = 0
const emptyItems: unknown[] = []
const appData = { projects: emptyItems, sessions: [] as { id: string; unread: boolean }[], agentSettings: {} }
let chatFixture: any
let realUseSessionChat: ((...args: any[]) => any) | undefined
let realUseOnProjectSettingsChanged: ((...args: any[]) => any) | undefined
const memoryNotices: string[] = []
const documentConfirmations: any[] = []
const personalizationInitial = {
  instruction: { content: 'instruction baseline' },
  profile: { agent_calls_user: 'original name', description: 'original description' },
  agentSettings: settings
}
const hostEffects = { revalidations: 0, urlChanges: 0, historyChanges: 0 }
const navigations: string[] = []
const forkNotices: string[] = []
let forkError: ((error: unknown) => void) | null = null
const initialLocation = { state: null, key: 'fixture', pathname: '/fixture', search: '', hash: '' }
let routeLocation = initialLocation
let sessionModelLoader: { sessionId: string; session: unknown } | undefined
let revalidation: Promise<void> | undefined
let availableSkills: any[] = []
const refresh = () => defaults ?? Promise.resolve(settings)
const dict = JSON.parse(readFileSync(new URL('../app/lib/locales/en.json', import.meta.url), 'utf8'))
function loadComponent(relative: string, name: string): (...args: any[]) => any {
  const source = readFileSync(new URL(relative, import.meta.url), 'utf8')
  const compiled = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX
  } }).outputText
  const exports: any = {}
  const require = (id: string): any => {
    if (id === 'react') return hooks
    if (id === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment: 'Fragment' }
    if (id === 'antd') return {
      App: { useApp: () => ({ message: { error(text: string) { forkNotices.push(text) },
        info(text: string) { forkNotices.push(text) }, warning() {}, success(text: string) { memoryNotices.push(text) } },
        modal: { confirm(options: any) {
          documentConfirmations.push(options)
          return { destroy() { options.destroyed = true; options.afterClose?.() } }
        } } }) },
      Input: { TextArea: 'TextArea' },
      Radio: { Group: 'RadioGroup' }, AutoComplete: 'AutoComplete', InputNumber: 'InputNumber', Select: 'Select',
      Button: 'Button', Modal: 'Modal', Tooltip: 'Tooltip',
      Dropdown: 'Dropdown', Typography: { Text: 'TypographyText', Title: 'TypographyTitle' },
      Skeleton: {}, Tabs: 'Tabs', Drawer: 'Drawer', Segmented: 'Segmented', Table: 'Table', Space: 'Space', Popconfirm: 'Popconfirm'
    }
    if (id === '~/lib/api' || id === './api') return { api, ApiError, describeFailure, enqueueApiWrite, waitForApiWrites }
    if (id === './agentProvider') return agentProvider
    if (id === '~/lib/sessionChat') return { ...sessionChat,
      useSessionChat: (...args: any[]) => realUseSessionChat ? realUseSessionChat(...args) : chatFixture }
    if (id === '~/lib/useMatchMedia') return { useMatchMedia: () => false }
    if (id === '~/lib/useHydrated') return { useHydrated: () => true }
    if (id === '~/lib/sessionRead') return { useMarkSessionRead() {} }
    if (id === '~/lib/composerDraft') return { ...draftStore,
      transferComposerDraft(key: string, draft: ComposerDraft) {
        draftStore.transferComposerDraft(key, draft)
        if (throwAfterTransfer) { throwAfterTransfer = false; throw new Error('post-transfer failure') }
      }
    }
    if (id === '~/lib/i18n' || id === './i18n') return { useT: () => ({ t: dict }) }
    if (id === '~/lib/events' || id === './events') return new Proxy({}, { get: (_target, key) => {
      if (key === 'useOnProjectSettingsChanged' && realUseOnProjectSettingsChanged) return realUseOnProjectSettingsChanged
      return () => { if (key === 'dispatchUrlChange') hostEffects.urlChanges++ }
    } })
    if (id === '~/lib/clientId') return { clientId: () => crypto.randomUUID() }
    if (id === '~/lib/hosted') return { useHosted: () => false }
    if (id === '~/lib/dropFiles') return { collectDroppedFiles: () => { dropCalls++; return dropped } }
    if (id === 'react-router') return {
      useNavigate: () => (path: string) => { navigations.push(path) },
      useRevalidator: () => ({ revalidate() { hostEffects.revalidations++; return revalidation } }),
      useLoaderData: () => personalizationInitial,
      useRouteLoaderData: (id: string) => id === 'routes/project-session' ? sessionModelLoader : appData,
      useSearchParams: () => [new URLSearchParams(), () => {}],
      useLocation: () => routeLocation, Link: 'Link'
    }
    if (id === '~/lib/resources') return new Proxy({}, { get: (_target, key) => () => ({
      items: key === 'useAgentSettings' ? defaults ? null : settings :
        key === 'useModels' ? eligibleModels : key === 'useProviders' ? eligibleProviders :
          key === 'useSkills' ? availableSkills : emptyItems,
      refresh, failed: false
    }) })
    if (id === '~/lib/sessionModel') return { useSessionModel: () => ({
      modelId: 'fixture-model', reasoningEfforts: {}, readySelection: () => selectionReady()
    }) }
    if (id === './FileCard') return { FileCard: 'FileCard', FileTypeIcon: 'FileTypeIcon',
      fileToAttached: loadComponent('../app/components/common/FileCard.tsx', 'fileToAttached') }
    if (id === './MemoryModelConfig') return {
      MEMORY_MODEL_DEFAULTS: memoryModelDefaults,
      MemoryModelConfig: 'MemoryModelConfig', memoryModelErrors: () => ({})
    }
    return new Proxy({}, { get: (_target, key) =>
      String(key).startsWith('useOn') || String(key).startsWith('dispatch') ? () => {} : String(key) })
  }
  // A Form host needs a static useForm, like antd, while retaining its JSX identity.
  const originalRequire = require
  const Form = Object.assign(function Form() {}, { useForm: () => [form], Item: 'FormItem' })
  const wrappedRequire = (id: string) => id === 'antd' ? { ...originalRequire(id), Form } : originalRequire(id)
  new Function('require', 'module', 'exports', compiled)(wrappedRequire, { exports }, exports)
  const component = exports[name]
  return (...args) => {
    const tree = component(...args)
    for (const node of nodes(tree)) if (node.type === Form) node.type = 'Form'
    return tree
  }
}
function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((accept, fail) => { resolve = accept; reject = fail })
  return { promise, resolve, reject }
}
const envelope = (data: unknown) => Response.json({ code: 0, message: 'success', data })
const tick = async () => { for (let i = 0; i < 8; i++) await Promise.resolve() }
const makeDraft = (text: string): ComposerDraft => ({ text, slots: [{ type: 'text', value: text }], skills: [], files: [] })
const originalFetch = globalThis.fetch
const originalDocument = Object.getOwnPropertyDescriptor(globalThis, 'document')
const originalWindow = Object.getOwnPropertyDescriptor(globalThis, 'window')
const originalStorage = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage')
const originalCancelAnimationFrame = Object.getOwnPropertyDescriptor(globalThis, 'cancelAnimationFrame')
Object.defineProperty(globalThis, 'cancelAnimationFrame', { configurable: true, value() {} })
Object.defineProperty(globalThis, 'document', { configurable: true, value: new EventTarget() })
Object.defineProperty(globalThis, 'window', { configurable: true, value: Object.assign(new EventTarget(), {
  history: { state: null, replaceState() { hostEffects.historyChanges++ } }
}) })
const storage = new Map<string, string>()
Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
  getItem: (key: string) => storage.get(key) ?? null,
  setItem: (key: string, value: string) => { storage.set(key, value) },
  removeItem: (key: string) => { storage.delete(key) }
} })
const timeout = setTimeout(() => { throw new Error('Draft transfer checks timed out') }, 15_000)
try {
  {
    const useSessionModel = loadComponent('../app/lib/sessionModel.ts', 'useSessionModel')
    const ModelHost = (props: any) => jsx('SessionModel', {
      selection: useSessionModel(props.sessionId, props.modelId, props.enabled ?? true, props.efforts)
    })
    const calls: { path: string; method: string; gate: ReturnType<typeof deferred<Response>> }[] = []
    globalThis.fetch = async (url, init) => {
      const gate = deferred<Response>()
      calls.push({ path: new URL(String(url), 'http://fixture').pathname, method: init?.method ?? 'GET', gate })
      return gate.promise
    }
    sessionModelLoader = { sessionId: 'model-loader-A', session: {} }
    const page = new Fixture(ModelHost, { sessionId: 'model-loader-A', modelId: 'A', efforts: { A: 'low' } })
    const selected = () => page.find('SessionModel').props.selection
    await tick()
    calls[0].gate.resolve(envelope({ model_id: 'A', reasoning_efforts: { A: 'low' } }))
    await selected().readySelection(); page.flush()
    page.update({ sessionId: 'model-loader-A', modelId: 'B', efforts: { B: 'high' } })
    assert.equal(selected().modelId, 'B', 'actual hook displays revalidated loader model')
    assert.deepEqual(await selected().readySelection(), { modelId: 'B', reasoningEffort: 'high' })
    page.update({ sessionId: 'model-loader-A', modelId: 'B', efforts: { B: 'medium' } })
    assert.equal(selected().reasoningEfforts.B, 'medium', 'actual hook depends on loader efforts, not only model ID')
    const local = selected().select('provider', 'C'); page.flush(); await tick()
    page.update({ sessionId: 'model-loader-A', modelId: 'external', efforts: { external: 'low' } })
    assert.equal(selected().modelId, 'C', 'pending local model stays visible during loader revalidation')
    calls[1].gate.resolve(envelope({ session: { model_id: 'C', reasoning_efforts: { C: 'high' } }, settings: {} }))
    await local; page.flush()
    assert.equal(selected().modelId, 'C', 'an ignored loader must not replay on the mutation rerender')
    page.update({ sessionId: 'model-loader-B', modelId: 'external', efforts: { external: 'high' } })
    await tick()
    let readySettled = false
    const ready = selected().readySelection().then((value: unknown) => { readySettled = true; return value })
    await tick()
    assert.equal(readySettled, false, 'scope change with old loader props still needs the new session authority')
    assert.equal(calls[2].path, '/api/sessions/model-loader-B')
    calls[2].gate.resolve(envelope({ model_id: 'D', reasoning_efforts: { D: 'low' } }))
    assert.deepEqual(await ready, { modelId: 'D', reasoningEffort: 'low' }); page.flush()
    assert.equal(selected().modelId, 'D', 'initial props from another scope cannot replace the new GET')
    page.update({ sessionId: 'model-loader-B', modelId: 'wrong-scope', efforts: { 'wrong-scope': 'high' } })
    assert.equal(selected().modelId, 'D', 'later old-scope loader values cannot update the connected session either')
    sessionModelLoader = { sessionId: 'model-loader-B', session: {} }
    page.update({ sessionId: 'model-loader-B', modelId: 'E', efforts: { E: 'high' } })
    assert.equal(selected().modelId, 'E')
    sessionModelLoader = undefined
    page.update({ sessionId: 'model-loader-B', modelId: 'homepage-default', efforts: {} })
    assert.equal(selected().modelId, 'E', 'homepage defaults cannot authorize a newly admitted session')
    sessionModelLoader = { sessionId: 'model-loader-B', session: null }
    page.update({ sessionId: 'model-loader-B', modelId: '', efforts: {} })
    assert.equal(selected().modelId, 'E', 'failed best-effort loader cannot clear a persisted selection')
    sessionModelLoader = undefined
    page.unmount()
    assert.equal(page.writesAfterUnmount, 0)

    const draft = new Fixture(ModelHost, { sessionId: null, modelId: 'old', efforts: {}, enabled: false })
    draft.update({ sessionId: null, modelId: 'default', efforts: {}, enabled: true })
    assert.equal(draft.find('SessionModel').props.selection.modelId, 'default')
    draft.update({ sessionId: null, modelId: 'new-default', efforts: {}, enabled: true })
    assert.equal(draft.find('SessionModel').props.selection.modelId, 'new-default')
    draft.unmount()
    console.log('PASS actual session-model hook applies loader models/efforts, protects local writes and isolates new scopes')
  }

  {
    const ForkReplyButton = loadComponent('../app/components/messages/ForkActions.tsx', 'ForkReplyButton')
    const errors: unknown[] = []
    const globalErrors: string[] = []
    registerApiErrorReporter(text => { globalErrors.push(text) })
    for (const scenario of ['session', 'route', 'return', 'seq', 'unmount'] as const) {
      for (const succeeds of [true, false]) {
        const calls: { path: string; body: { after_seq: number; request_id: string }; gate: ReturnType<typeof deferred<Response>> }[] = []
        globalThis.fetch = async (url, init) => {
          const gate = deferred<Response>()
          calls.push({ path: new URL(String(url), 'http://fixture').pathname, body: JSON.parse(String(init?.body)), gate })
          return gate.promise
        }
        forkError = succeeds ? null : error => { errors.push(error) }
        const before = { navigations: navigations.length, revalidations: hostEffects.revalidations,
          errors: errors.length, notices: forkNotices.length, global: globalErrors.length }
        routeLocation = { ...initialLocation, key: `fork-A-${scenario}`, pathname: '/projects/project-A/sessions/fork-A' }
        const props = { sessionId: 'fork-A', afterSeq: 12 }
        const old = new Fixture(ForkReplyButton, props)
        const oldClick = old.find('IconButton').props.onClick
        oldClick(); oldClick(); old.flush()
        assert.equal(calls.length, 1, 'synchronous double-click admits only one fork')
        assert.equal(old.find('IconButton').props.loading, true)
        let current = old
        if (scenario === 'unmount') {
          old.unmount()
          routeLocation = { ...initialLocation, key: 'fork-B', pathname: '/projects/project-B/sessions/fork-B' }
          current = new Fixture(ForkReplyButton, { sessionId: 'fork-B', afterSeq: 12 })
        } else if (scenario === 'session') {
          old.update({ sessionId: 'fork-B', afterSeq: 12 })
        } else if (scenario === 'seq') {
          old.update({ ...props, afterSeq: 15 })
        } else {
          routeLocation = { ...routeLocation, key: 'other-entry', pathname: '/another-route', search: '?changed=1' }
          old.update(props)
          if (scenario === 'return') {
            routeLocation = { ...initialLocation, key: `fork-A-${scenario}`, pathname: '/projects/project-A/sessions/fork-A' }
            old.update(props)
          }
        }
        assert.equal(current.find('IconButton').props.loading, false, 'new scope does not inherit old pending UI')
        oldClick()
        assert.equal(calls.length, 1, 'a detached route callback cannot submit another old fork')
        current.find('IconButton').props.onClick(); current.flush()
        assert.equal(calls.length, 2, 'new scope can fork while the old transport is pending')
        assert.notEqual(calls[0].body.request_id, calls[1].body.request_id, 'request IDs are scoped, even for equal sequence numbers')
        calls[0].gate.resolve(succeeds
          ? envelope({ id: 'old-child', project_id: 'project-A' })
          : Response.json({ code: 500, message: 'detached fork failed' }, { status: 500 }))
        await tick()
        assert.equal(navigations.length, before.navigations, 'detached success cannot navigate to A child')
        assert.equal(hostEffects.revalidations, before.revalidations, 'detached success cannot revalidate B')
        assert.equal(errors.length, before.errors, 'detached failure cannot enter B error context')
        assert.equal(forkNotices.length, before.notices, 'detached failure cannot toast in B')
        assert.equal(globalErrors.length, before.global, 'API reporter cannot bypass the component guard')
        assert.equal(old.writesAfterUnmount, 0, 'detached finally cannot write unmounted state')
        current.flush()
        assert.equal(current.find('IconButton').props.loading, true, 'old finally cannot clear the new fork pending state')
        current.find('IconButton').props.onClick()
        assert.equal(calls.length, 2, 'old finally cannot reopen new-scope synchronous admission')
        calls[1].gate.resolve(envelope({ id: 'new child', project_id: 'project/B' }))
        await tick(); current.flush()
        assert.equal(current.find('IconButton').props.loading, false)
        assert.equal(navigations.at(-1), '/projects/project%2FB/sessions/new%20child')
        assert.equal(hostEffects.revalidations, before.revalidations + 1)
        current.unmount()
        console.log(`PASS fork ${succeeds ? 'success' : 'failure'} scope/lifetime guards: ${scenario}`)
      }
    }
    // Also cover a detached failure with no local error context: no global toast.
    forkError = null
    routeLocation = initialLocation
    const gate = deferred<Response>()
    globalThis.fetch = async () => gate.promise
    const detached = new Fixture(ForkReplyButton, { sessionId: 'fork-no-context', afterSeq: 1 })
    detached.find('IconButton').props.onClick()
    detached.update({ sessionId: 'fork-other', afterSeq: 1 })
    const noticeCount = forkNotices.length, globalCount = globalErrors.length
    gate.resolve(Response.json({ code: 500, message: 'detached without context' }, { status: 500 }))
    await tick()
    assert.equal(forkNotices.length, noticeCount)
    assert.equal(globalErrors.length, globalCount)
    detached.unmount()

    for (const withContext of [true, false]) {
      const calls: { id: string; gate: ReturnType<typeof deferred<Response>> }[] = []
      globalThis.fetch = async (_url, init) => {
        const gate = deferred<Response>()
        calls.push({ id: JSON.parse(String(init?.body)).request_id, gate })
        return gate.promise
      }
      forkError = withContext ? error => { errors.push(error) } : null
      const errorCount = errors.length, noticeCount = forkNotices.length, globalCount = globalErrors.length
      const page = new Fixture(ForkReplyButton, { sessionId: 'fork-retry', afterSeq: 10 })
      page.find('IconButton').props.onClick(); page.flush()
      calls[0].gate.resolve(Response.json({ code: 500, message: 'current fork failed' }, { status: 500 }))
      await tick(); page.flush()
      assert.equal(page.find('IconButton').props.loading, false)
      assert.equal(errors.length - errorCount, withContext ? 1 : 0)
      assert.equal(forkNotices.length - noticeCount, withContext ? 0 : 1)
      if (!withContext) assert.equal(forkNotices.at(-1), 'current fork failed')
      assert.equal(globalErrors.length, globalCount, 'current failures are reported exactly once after the guard')
      page.find('IconButton').props.onClick(); page.flush()
      assert.equal(calls[0].id, calls[1].id, 'retry reuses its idempotent fork request ID')
      calls[1].gate.resolve(envelope({ id: 'retried-child', project_id: 'project-A' }))
      await tick(); page.flush()
      page.update({ sessionId: 'fork-retry', afterSeq: 11 })
      page.find('IconButton').props.onClick()
      assert.notEqual(calls[1].id, calls[2].id, 'another sequence is a new idempotent operation')
      calls[2].gate.resolve(envelope({ id: 'another-child', project_id: 'project-A' }))
      await tick(); page.unmount()
      console.log(`PASS current fork failure reports once and idempotent retry survives: ${withContext ? 'error context' : 'toast'}`)
    }
    const stop = draftStore.registerComposer('fork-upload', () => false)
    let calls = 0
    globalThis.fetch = async () => { calls++; throw new Error('must not fork with pending upload') }
    const blocked = new Fixture(ForkReplyButton, { sessionId: 'fork-upload', afterSeq: 2 })
    blocked.find('IconButton').props.onClick(); blocked.flush()
    assert.equal(calls, 0)
    assert.equal(forkNotices.at(-1), dict.chat.forkUploadPending)
    assert.equal(blocked.find('IconButton').props.loading, false)
    blocked.unmount(); stop()
    registerApiErrorReporter(null)
    forkError = null
    routeLocation = initialLocation
    navigations.length = 0
    hostEffects.revalidations = 0
    console.log('PASS fork preserves upload admission and suppresses detached global errors')
  }

  const Composer = loadComponent('../app/components/common/Composer.tsx', 'Composer')
  const recalled = {
    input_id: 'queued', revision: 3, delivery: 'queue', state: 'pending', held: null, dispatching: false,
    request: { message: { role: 'user', content: [
      { type: 'text', text: 'withdrawn' }, { type: 'skill', id: 'writer', name: 'Writer' }
    ], files: [{ name: 'old.txt', path: 'user_files/old.txt', size: 3 }] } }
  }
  const props = (key: string) => ({ draftKey: key, sessionId: key,
    project: { id: 'project-A' }, onSubmit() {}, onError() {}, pendingInputs: [recalled] })
  for (const scenario of ['unmount', 'switch-key', 'switch-project', 'new-original-draft', 'remount-original', 'changed-current']) {
    const key = `transfer-${scenario}`
    const otherKey = `${key}-other`
    const gate = deferred<Response>()
    let serverQueue = [recalled]
    let requests = 0
    globalThis.fetch = async (url, init) => {
      assert.match(String(url), new RegExp(`/sessions/${key}/inputs/queued\\?revision=3$`))
      assert.equal(init?.method, 'DELETE')
      requests++
      const response = await gate.promise
      if (response.ok) serverQueue = []
      return response
    }
    const editor = new Fixture(Composer, props(key))
    const edit = editor.find('PendingInputs').props.onEdit(recalled)
    assert.equal(requests, 1)
    editor.flush()
    assert.equal(editor.find('StableSender').props.disabled, true)
    assert.equal(draftStore.preserveComposerDraft(key), false, 'ordinary navigation stays blocked while pending')
    let newer: Fixture | undefined
    if (scenario === 'unmount' || scenario === 'new-original-draft' || scenario === 'remount-original') editor.unmount()
    else if (scenario === 'switch-key') editor.update(props(otherKey))
    else if (scenario === 'switch-project') editor.update({ ...props(key), project: { id: 'project-B' } })
    else if (scenario === 'changed-current') {
      editor.sender.slots = [{ type: 'text', value: 'latest local input' }]
      editor.find('StableSender').props.onChange('latest local input', undefined, editor.sender.slots)
      editor.flush()
    }
    if (scenario === 'new-original-draft' || scenario === 'remount-original') {
      const fresh = makeDraft('new input')
      const source = new File(['original bytes'], 'new.txt')
      fresh.files = [{ id: 'new-file', file: source, sourceFile: source, name: source.name,
        byte: source.size, status: 'error', type: 'file', projectId: 'project-A' }]
      fresh.skills = [{ key: 'new-skill', id: 'reader', name: 'Reader' }]
      fresh.slots.push({ type: 'tag', key: 'new-skill', props: { label: '/Reader', value: 'reader' } })
      draftStore.saveComposerDraft(key, fresh)
      if (scenario === 'remount-original') newer = new Fixture(Composer, props(key))
    }
    gate.resolve(envelope({ pending: [], running: false }))
    await edit
    editor.flush()
    assert.deepEqual(serverQueue, [])
    const saved = draftStore.readComposerDraft(key)!
    assert.ok(saved.text.includes('withdrawn'), scenario)
    assert.ok(saved.skills.some(skill => skill.id === 'writer'))
    assert.ok(saved.files.some(file => file.name === 'old.txt' && file.projectId === 'project-A'))
    assert.equal(draftStore.readComposerDraft(otherKey), undefined, 'never write the new scope key')
    if (scenario.startsWith('switch')) assert.equal(editor.sender.slots.length, 0, 'stale success cannot restore UI')
    if (scenario === 'new-original-draft' || scenario === 'remount-original') {
      assert.ok(saved.text.startsWith('new input'))
      assert.equal(saved.skills[0].id, 'reader')
      assert.equal(await saved.files[0].sourceFile?.text(), 'original bytes')
      assert.deepEqual(saved.slots.filter(slot => slot.type === 'tag').map(slot => slot.key), saved.skills.map(skill => skill.key))
    }
    if (newer) {
      // A newer editor may keep typing and save after the handoff; that save
      // cannot erase the withdrawn payload, even though the stale UI stays out.
      newer.sender.slots = [{ type: 'text', value: 'even newer' }]
      newer.find('StableSender').props.onChange('even newer', undefined, newer.sender.slots)
      newer.flush()
      newer.unmount()
      assert.equal(draftStore.readComposerDraft(key)?.text, 'even newer\nwithdrawn')
    }
    if (scenario === 'changed-current') {
      assert.equal(saved.text, 'latest local input\nwithdrawn', 'handoff flushes the latest pending snapshot')
      assert.equal(editor.sender.slots.length, 1, 'revision mismatch protects the current UI')
      editor.unmount()
    }
    if (scenario.startsWith('switch')) editor.unmount()
    const reopened = new Fixture(Composer, props(key))
    assert.ok(reopened.sender.slots.some(slot => slot.type === 'text' && slot.value === 'withdrawn'))
    reopened.unmount()
    assert.equal(draftStore.readComposerDraft(key)?.text.match(/withdrawn/g)?.length, 1, 'claim exactly once')
    console.log(`PASS delayed successful withdrawal: ${scenario}`)
  }

  const failedKey = 'transfer-failed'
  draftStore.saveComposerDraft(failedKey, makeDraft('keep input'))
  const failedEditor = new Fixture(Composer, props(failedKey))
  const failure = deferred<Response>()
  const serverQueue = [recalled]
  globalThis.fetch = async () => failure.promise
  const failedEdit = failedEditor.find('PendingInputs').props.onEdit(recalled)
  failure.resolve(Response.json({ code: 409, message: 'revision conflict' }, { status: 409 }))
  await assert.rejects(failedEdit)
  failedEditor.flush()
  assert.equal(failedEditor.find('StableSender').props.disabled, false)
  assert.equal(serverQueue.length, 1)
  assert.equal(draftStore.readComposerDraft(failedKey)?.text, 'keep input')
  failedEditor.unmount()
  console.log('PASS failed withdrawal keeps the queue and does not save a fake recovery')

  const currentKey = 'transfer-current'
  draftStore.saveComposerDraft(currentKey, makeDraft('existing'))
  globalThis.fetch = async () => envelope({ pending: [] })
  const currentEditor = new Fixture(Composer, props(currentKey))
  await currentEditor.find('PendingInputs').props.onEdit(recalled)
  currentEditor.flush()
  assert.equal(draftStore.readComposerDraft(currentKey)?.text, 'existing\nwithdrawn')
  assert.equal(currentEditor.sender.slots.filter(slot => slot.type === 'tag').length, 1)
  currentEditor.unmount()
  console.log('PASS current-owner UI restores the merged text, attachment and skill slots')

  const restoreThrowKey = 'restore-sender-throws'
  let typedAfterRestore = 0
  const restoreThrowEditor = new Fixture(Composer, { ...props(restoreThrowKey), onType() { typedAfterRestore++ } })
  const insert = restoreThrowEditor.sender.insert
  restoreThrowEditor.sender.insert = slots => { insert(slots); throw new Error('Sender insert failed') }
  await assert.rejects(restoreThrowEditor.find('PendingInputs').props.onEdit(recalled), /Sender insert failed/)
  restoreThrowEditor.flush()
  assert.equal(typedAfterRestore, 0, 'programmatic restoration never reports user typing')
  restoreThrowEditor.sender.insert = insert
  restoreThrowEditor.sender.slots = [{ type: 'text', value: 'real input after failure' }]
  restoreThrowEditor.changeSender()
  restoreThrowEditor.flush()
  assert.equal(typedAfterRestore, 1, 'try/finally releases suppression even when insert throws')
  restoreThrowEditor.unmount()
  assert.equal(draftStore.readComposerDraft(restoreThrowKey)?.text, 'real input after failure')
  console.log('PASS failed Sender restoration releases synchronous change suppression')

  // Withdraw -> resend runs the real controlled Sender callbacks. Model
  // preparation and submission are independently gated to cover detached owners.
  for (const stage of ['submit-failure', 'ready-rejection', 'ready-abandon-success']) {
    for (const scenario of ['current', 'unmount', 'same-key-remount', 'new-key', 'new-input', 'same-key-remount-new-input', 'new-project']) {
      if (stage === 'ready-abandon-success' && (scenario === 'current' || scenario === 'new-input')) continue
      const key = `resend-${stage}-${scenario}`, otherKey = `${key}-other`
      const readyGate = deferred<{ modelId: string; reasoningEffort: undefined }>()
      const submitGate = deferred<void>()
      let submissions = 0, errors = 0
      const submitProps = { ...props(key), onError() { errors++ },
        onSubmit(_text: string, files: any[], segments: any[], modelId: string, _effort: any, delivery: string) {
          submissions++
          assert.equal(modelId, 'fixture-model')
          assert.equal(delivery, 'queue')
          assert.equal(files[0].name, 'old.txt')
          assert.ok(segments.some(segment => segment.type === 'skill' && segment.id === 'writer'))
          return stage === 'submit-failure' ? submitGate.promise : undefined
        } }
      globalThis.fetch = async () => envelope({ pending: [] })
      const editor = new Fixture(Composer, submitProps)
      await editor.find('PendingInputs').props.onEdit(recalled)
      editor.flush()
      assert.equal(editor.sender.slots.filter(slot => slot.type === 'text').map(slot => slot.value).join(''), 'withdrawn')
      selectionReady = stage === 'submit-failure'
        ? () => Promise.resolve({ modelId: 'fixture-model', reasoningEffort: undefined })
        : () => readyGate.promise
      const sending = editor.find('StableSender').props.onSubmit('withdrawn')
      await tick(); editor.flush()
      assert.equal(editor.sender.slots.length, 0, 'resend clears the controlled input')
      assert.equal(draftStore.readComposerDraft(key), undefined, 'resend clears the original cache before preparation')
      assert.equal(submissions, stage === 'submit-failure' ? 1 : 0)
      let newer: Fixture | undefined
      if (scenario === 'unmount' || scenario.startsWith('same-key-remount')) editor.unmount()
      if (scenario.startsWith('same-key-remount')) {
        if (scenario.endsWith('new-input')) {
          const fresh = makeDraft('new input')
          const bytes = new File(['new original bytes'], 'new.txt')
          fresh.files = [{ id: 'new-file', file: bytes, sourceFile: bytes, name: bytes.name,
            byte: bytes.size, type: 'file', status: 'error', projectId: 'project-A' }]
          fresh.skills = [{ key: 'new-reader', id: 'reader', name: 'Reader' }]
          fresh.slots.push({ type: 'tag', key: 'new-reader', props: { label: '/Reader', value: 'reader' } })
          draftStore.saveComposerDraft(key, fresh)
        }
        newer = new Fixture(Composer, submitProps)
      } else if (scenario === 'new-key') editor.update({ ...submitProps, draftKey: otherKey, sessionId: otherKey })
      else if (scenario === 'new-project') editor.update({ ...submitProps, project: { id: 'project-B' } })
      else if (scenario === 'new-input') {
        editor.sender.slots = [{ type: 'text', value: 'new input' }]
        editor.find('StableSender').props.onChange('new input', undefined, editor.sender.slots)
        editor.flush()
      }
      if (stage === 'submit-failure') submitGate.reject(new Error('resend rejected'))
      else if (stage === 'ready-rejection') readyGate.reject(new Error('model preparation rejected'))
      else readyGate.resolve({ modelId: 'fixture-model', reasoningEffort: undefined })
      await sending
      if (scenario === 'current' || scenario === 'new-input' || scenario === 'new-key' || scenario === 'new-project') editor.flush()
      newer?.flush()
      assert.equal(submissions, stage === 'submit-failure' ? 1 : 0, 'detached model completion never submits')
      assert.equal(errors, scenario === 'current' || scenario === 'new-input' ? 1 : 0, 'detached failure cannot affect another editor')
      const saved = draftStore.readComposerDraft(key)!
      assert.equal(saved.text.match(/withdrawn/g)?.length, 1, `${stage}/${scenario}: durable recovery exactly once`)
      assert.ok(saved.skills.some(skill => skill.id === 'writer'))
      assert.ok(saved.files.some(file => file.name === 'old.txt'))
      assert.equal(draftStore.readComposerDraft(otherKey), undefined, 'never contaminate the new key')
      if (scenario === 'current') assert.equal(editor.sender.slots.filter(slot => slot.type === 'text').map(slot => slot.value).join(''), 'withdrawn')
      if (scenario === 'new-input' || scenario.endsWith('new-input')) assert.equal(saved.text, 'new input\nwithdrawn')
      if (scenario === 'new-input') assert.equal(editor.sender.slots.filter(slot => slot.type === 'text').map(slot => slot.value).join(''), 'new input', 'recovery does not overwrite newer controlled input')
      if (scenario.endsWith('remount-new-input')) {
        assert.equal(saved.skills[0].id, 'reader')
        assert.equal(await saved.files[0].sourceFile?.text(), 'new original bytes')
      }
      if (scenario === 'current' || scenario === 'new-input' || scenario === 'new-key' || scenario === 'new-project') editor.unmount()
      newer?.unmount()
      const reopened = new Fixture(Composer, submitProps)
      assert.equal(reopened.sender.slots.filter(slot => slot.type === 'text' && slot.value === 'withdrawn').length, 1)
      assert.ok(reopened.sender.slots.some(slot => slot.type === 'tag' && slot.props?.value === 'writer'))
      reopened.unmount()
      assert.equal(draftStore.readComposerDraft(key)?.text.match(/withdrawn/g)?.length, 1, 'reopen claims the transfer once')
      selectionReady = () => Promise.resolve({ modelId: 'fixture-model', reasoningEffort: undefined })
      console.log(`PASS withdraw/resend ${stage}: ${scenario}`)
    }
  }

  const throwKey = 'resend-abandon-throw', throwOtherKey = `${throwKey}-other`
  let throwSubmissions = 0
  const throwingProps = { ...props(throwKey), onSubmit() { throwSubmissions++ } }
  const throwingEditor = new Fixture(Composer, throwingProps)
  globalThis.fetch = async () => envelope({ pending: [] })
  await throwingEditor.find('PendingInputs').props.onEdit(recalled)
  throwingEditor.flush()
  const throwReady = deferred<{ modelId: string; reasoningEffort: undefined }>()
  selectionReady = () => throwReady.promise
  const abandoning = throwingEditor.find('StableSender').props.onSubmit('withdrawn')
  throwingEditor.flush()
  throwingEditor.update({ ...throwingProps, draftKey: throwOtherKey, sessionId: throwOtherKey })
  throwAfterTransfer = true
  throwReady.resolve({ modelId: 'fixture-model', reasoningEffort: undefined })
  await abandoning
  assert.equal(throwAfterTransfer, false, 'the abandonment recovery branch was exercised')
  assert.equal(throwSubmissions, 0)
  assert.equal(draftStore.readComposerDraft(throwKey)?.text, 'withdrawn', 'catch cannot transfer abandonment recovery twice')
  assert.equal(draftStore.readComposerDraft(throwOtherKey), undefined)
  throwingEditor.unmount()
  selectionReady = () => Promise.resolve({ modelId: 'fixture-model', reasoningEffort: undefined })
  const throwReopened = new Fixture(Composer, throwingProps)
  assert.equal(throwReopened.sender.slots.filter(slot => slot.type === 'text' && slot.value === 'withdrawn').length, 1)
  throwReopened.unmount()
  console.log('PASS throwing abandonment recovery transfers once and never submits or contaminates another key')

  const ChatView = loadComponent('../app/components/chat/ChatView.tsx', 'ChatView')
  const ChatPanel = loadComponent('../app/components/chat/ChatPanel.tsx', 'ChatPanel')
  for (const scenario of ['current', 'failure-before-render', 'newer-before', 'newer-after', 'other-session',
    'other-project', 'session-roundtrip', 'project-roundtrip', 'unmount', 'delayed-model', 'two-failures']) {
    storage.clear()
    draftStore.takeComposerDraft('new-chat')
    draftStore.saveComposerDraft('new-chat', makeDraft(''))
    const sid = `admitted-${scenario}`, otherSid = `${sid}-other`
    const project = { id: 'project-A', is_default: true }
    appData.projects = [project]
    availableSkills = [{ id: 'writer', name: 'Writer', content: '' }]
    const admission = deferred<Response>(), rejection = deferred<Response>(), thirdRejection = deferred<Response>()
    const modelGate = deferred<{ modelId: string; reasoningEffort: undefined }>()
    const projectGate = deferred<Response>()
    const requests: AgentInput[] = [], failures: { text: string; message: AgentInput['message'] }[] = []
    const submitter = sessionChat.createInputSubmitter({ getState: () => sessionChat.initialChatState(),
      isAlive: () => true, onSending() {}, onReceipt() {} })
    chatFixture = { state: sessionChat.initialChatState(), sending: [], failures: [], pendingInputs: [],
      submit: submitter.submit, refresh() {}, reportFailure(text: string, message: AgentInput['message']) {
        failures.push({ text, message })
      } }
    globalThis.fetch = async (url, init) => {
      const path = new URL(String(url), 'http://fixture').pathname
      if (path === '/api/chat/inputs') {
        requests.push(JSON.parse(String(init?.body)))
        return requests.length === 1 ? admission.promise : requests.length === 2 ? rejection.promise : thirdRejection.promise
      }
      if (path === '/api/projects/project-A') return projectGate.promise
      if (path.endsWith('/plan')) return envelope({ tasks: [] })
      if (path.endsWith('/artifacts')) return envelope([])
      if (init?.body instanceof FormData) return envelope({ path: `user_files/${String(init.body.get('path')).split('/').at(-1)}` })
      return envelope({})
    }
    const viewProps = { sessionId: null, project: null }
    const view = new Fixture(ChatView, viewProps)
    const panel = new Fixture(ChatPanel, view.find('ChatPanel').props)
    const editor = new Fixture(Composer, panel.find('Composer').props)
    const sync = () => {
      view.flush()
      panel.update(view.find('ChatPanel').props)
      editor.update(panel.find('Composer').props)
    }
    sync()
    const type = (text: string) => {
      editor.sender.slots = [{ type: 'text', value: text }]
      editor.find('StableSender').props.onChange(text, undefined, editor.sender.slots)
      editor.flush()
    }
    const richInput = async (text: string, filename: string) => {
      type('/')
      const dropdown = nodes(editor.tree).find(node => node.type === 'Dropdown' && node.props.popupRender)!
      nodes(dropdown.props.popupRender()).find(node => node.props.onMouseDown)!.props.onMouseDown({ preventDefault() {} })
      editor.flush()
      editor.sender.slots = [{ type: 'text', value: text }, ...editor.sender.slots.filter(slot => slot.type === 'tag')]
      editor.find('StableSender').props.onChange(text, undefined, editor.sender.slots)
      editor.flush()
      editor.find('StableSender').props.onPasteFile([new File([`${filename} bytes`], filename)])
      await tick(); editor.flush()
      assert.equal(editor.find('FileCard').props.status, 'done')
    }
    type('first')
    const first = editor.find('StableSender').props.onSubmit('first')
    await tick(); editor.flush()
    await richInput('second', 'second.txt')
    if (scenario === 'delayed-model') selectionReady = () => modelGate.promise
    const second = editor.find('StableSender').props.onSubmit('second')
    await tick(); editor.flush()
    assert.equal(requests.length, 1, 'later admission waits for the first real session')
    let third: Promise<void> | undefined
    if (scenario === 'two-failures') {
      type('third')
      third = editor.find('StableSender').props.onSubmit('third')
      await tick(); editor.flush()
    }
    if (scenario === 'newer-before') await richInput('newer', 'newer.txt')
    const admitted = requests[0]
    admission.resolve(envelope({ session_id: sid, project_id: project.id, pending: [], running: false, stopping: false,
      turn_id: null, input: { input_id: admitted.input_id, request: admitted, revision: 1, state: 'pending', delivery: 'queue', held: null, dispatching: false } }))
    await first
    if (scenario !== 'failure-before-render') sync()
    if (scenario === 'delayed-model') {
      modelGate.resolve({ modelId: 'fixture-model', reasoningEffort: undefined })
      await tick()
      selectionReady = () => Promise.resolve({ modelId: 'fixture-model', reasoningEffort: undefined })
    }
    assert.equal(requests[1].session_id, sid, 'real submitter rebinds the second new-chat input')
    assert.ok(Array.isArray(requests[1].message.content) && requests[1].message.content.some(segment => segment.type === 'skill'))
    assert.equal(requests[1].message.files?.[0].name, 'second.txt')
    if (scenario === 'newer-after') await richInput('newer', 'newer.txt')
    const unrelated = scenario.includes('session') || scenario.includes('project')
    if (unrelated) {
      view.update(scenario.includes('session') ? { project, sessionId: otherSid } : { project: { id: 'project-B' }, sessionId: null })
      sync()
      type('unrelated')
      if (scenario.endsWith('roundtrip')) {
        view.update(viewProps)
        sync()
        type('returned input')
      }
    }
    if (scenario === 'unmount') { editor.unmount(); panel.unmount(); view.unmount() }
    rejection.resolve(Response.json({ code: 409, message: 'second admission rejected' }, { status: 409 }))
    await second
    if (scenario !== 'unmount') sync()
    if (third) {
      assert.equal(requests[2].session_id, sid)
      thirdRejection.resolve(Response.json({ code: 409, message: 'third admission rejected' }, { status: 409 }))
      await third
      sync()
    }
    assert.equal(failures.length, unrelated || scenario === 'unmount' ? 0 : third ? 2 : 1, 'only this same conversation surfaces the failure')
    if (failures.length) {
      assert.equal(failures[0].text, 'second admission rejected')
      assert.equal(failures[0].message.files?.[0].name, 'second.txt')
      assert.equal(editor.props.draftKey, sid, 'the current real-session chat receives the error')
    }
    const saved = draftStore.readComposerDraft(sid)!
    assert.equal(saved.text.match(/second/g)?.length, 1, 'admitted target retains the sent draft exactly once')
    assert.equal(await saved.files.find(file => file.name === 'second.txt')?.sourceFile?.text(), 'second.txt bytes')
    assert.equal(saved.skills.filter(skill => skill.id === 'writer').length, scenario.startsWith('newer') ? 2 : 1)
    assert.equal(draftStore.readComposerDraft('new-chat')?.text.includes('second') ?? false, false, 'recovery never goes back to new-chat')
    if (!unrelated && scenario !== 'unmount') assert.equal(draftStore.readComposerDraft('new-chat'), undefined, 'successful rebind retires the old cache')
    if (scenario.startsWith('newer')) {
      assert.equal(saved.text, 'newer\nsecond')
      assert.equal(await saved.files[0].sourceFile?.text(), 'newer.txt bytes')
      assert.deepEqual(saved.slots.filter(slot => slot.type === 'tag').map(slot => slot.key), saved.skills.map(skill => skill.key))
      assert.equal(editor.sender.slots.filter(slot => slot.type === 'text').map(slot => slot.value).join(''), 'newer', 'newer text and pills stay controlled')
      assert.equal(nodes(editor.tree).filter(node => node.type === 'FileCard').length, 1, 'newer attachments are not replaced')
    } else if (unrelated) {
      assert.equal(editor.sender.slots.filter(slot => slot.type === 'text').map(slot => slot.value).join(''),
        scenario.endsWith('roundtrip') ? 'returned input' : 'unrelated')
      assert.equal(draftStore.readComposerDraft(otherSid)?.text.includes('second') ?? false, false)
    } else if (scenario !== 'unmount') {
      assert.equal(editor.sender.slots.filter(slot => slot.type === 'text').map(slot => slot.value).join(''), third ? 'second\nthird' : 'second')
    }
    projectGate.resolve(envelope(project))
    await tick()
    if (scenario !== 'unmount') {
      sync()
      if (unrelated) assert.equal(editor.props.draftKey,
        scenario === 'other-session' ? otherSid : 'new-chat', 'late project lookup cannot reactivate the old conversation')
      editor.unmount(); panel.unmount(); view.unmount()
    }
    const reopened = new Fixture(Composer, { ...props(sid), pendingInputs: [] })
    assert.equal(reopened.sender.slots.filter(slot => slot.type === 'text' && slot.value === 'second').length, 1)
    reopened.unmount()
    assert.equal(draftStore.readComposerDraft(sid)?.text.match(/second/g)?.length, 1, 'reopening cannot duplicate a transfer')
    console.log(`PASS real ChatView/ChatPanel/Composer admission recovery: ${scenario}`)
  }
  // Use the real hook as well as its submitter: UI receipts stop on unmount,
  // but accepted inputs and the explicit conversation binding must outlive it.
  realUseSessionChat = loadComponent('../app/lib/sessionChat.ts', 'useSessionChat')
  for (const scenario of ['current', 'current-newer', 'current-newer-empty',
    'pre-receipt-unmount', 'pre-receipt-new-page', 'pre-receipt-session-page', 'pre-receipt-two-admissions']) {
    storage.clear()
    draftStore.saveComposerDraft('new-chat', makeDraft(''))
    const sid = `real-hook-${scenario}`, project = { id: 'project-A', is_default: true }
    appData.projects = [project]
    const admission = deferred<Response>(), rejection = deferred<Response>(), thirdRejection = deferred<Response>()
    const requests: AgentInput[] = [], notices: string[] = [], lookups: string[] = []
    const projectGate = deferred<Response>()
    const detached = scenario.startsWith('pre-receipt')
    const twice = scenario === 'pre-receipt-two-admissions'
    globalThis.fetch = async (url, init) => {
      const path = new URL(String(url), 'http://fixture').pathname
      if (path === '/api/chat/inputs') {
        requests.push(JSON.parse(String(init?.body)))
        return requests.length === 1 ? admission.promise : requests.length === 2 ? rejection.promise : thirdRejection.promise
      }
      if (path.endsWith('/events')) return new Promise<Response>((_resolve, reject) => {
        // An idle viewer stays connected until the real hook aborts on unmount.
        init?.signal?.addEventListener('abort', () => reject(new Error('viewer detached')), { once: true })
      })
      if (path === '/api/projects/project-A') { lookups.push(path); return projectGate.promise }
      if (path.endsWith('/plan')) { lookups.push(path); return envelope({ tasks: [] }) }
      if (path.endsWith('/artifacts')) { lookups.push(path); return envelope([]) }
      return envelope({})
    }
    const view = new Fixture(ChatView, { sessionId: null, project: null })
    const panelProps = () => {
      const props = view.find('ChatPanel').props
      return { ...props, onSessionStarted(sessionId: string, projectId: string) {
        notices.push(sessionId)
        props.onSessionStarted(sessionId, projectId)
      } }
    }
    const panel = new Fixture(ChatPanel, panelProps())
    const editor = new Fixture(Composer, panel.find('Composer').props)
    const sync = () => {
      view.flush()
      panel.update(panelProps())
      editor.update(panel.find('Composer').props)
    }
    const type = (owner: Fixture, text: string) => {
      owner.sender.slots = text ? [{ type: 'text', value: text }] : []
      owner.changeSender()
      owner.flush()
    }
    const text = (owner: Fixture) => owner.sender.slots.map(slot => slot.type === 'text' ? slot.value : '').join('')
    sync()
    const conversation = editor.props.draftConversation
    type(editor, 'first')
    const first = editor.find('StableSender').props.onSubmit('first')
    await tick(); editor.flush()
    type(editor, 'second')
    const second = editor.find('StableSender').props.onSubmit('second')
    await tick(); editor.flush()
    let third: Promise<void> | undefined
    if (twice) {
      type(editor, 'third')
      third = editor.find('StableSender').props.onSubmit('third')
      await tick(); editor.flush()
    }
    assert.equal(requests.length, 1)
    assert.equal(conversation.sessionId, null, 'unmount must precede the first receipt')
    const emptyClears = editor.senderChanges.emptyClear
    let fresh: Fixture[] = []
    if (detached) {
      editor.unmount(); panel.unmount(); view.unmount()
      if (scenario.endsWith('new-page') || scenario.endsWith('session-page')) {
        const freshView = new Fixture(ChatView, scenario.endsWith('session-page')
          ? { sessionId: sid, project } : { sessionId: null, project: null })
        const freshPanel = new Fixture(ChatPanel, freshView.find('ChatPanel').props)
        const freshEditor = new Fixture(Composer, freshPanel.find('Composer').props)
        type(freshEditor, 'new page input')
        fresh = [freshEditor, freshPanel, freshView]
      }
    }
    const before = { ...hostEffects }, beforeLookups = [...lookups]
    const accept = (request: AgentInput) => envelope({ session_id: sid, project_id: project.id,
      pending: [], running: false, stopping: false, turn_id: null,
      input: { input_id: request.input_id, request, revision: 1, state: 'pending', delivery: 'queue', held: null, dispatching: false } })
    admission.resolve(accept(requests[0]))
    await first; await tick()
    assert.equal(conversation.sessionId, sid, 'real admission binds the detached conversation')
    assert.equal(conversation.projectId, project.id)
    assert.deepEqual(notices, [sid], 'admission notification is delivered once even without a live hook receipt')
    assert.equal(requests[1].session_id, sid)
    if (!detached) {
      sync(); await tick(); sync()
      assert.ok(editor.senderChanges.emptyClear > emptyClears, 'new-chat migration emits an empty clear onChange')
      if (scenario.startsWith('current-newer')) type(editor, scenario.endsWith('empty') ? '' : 'newer input')
    }
    if (twice) {
      rejection.resolve(accept(requests[1]))
      await second; await tick()
      assert.equal(requests[2].session_id, sid)
      assert.deepEqual(notices, [sid], 'the second accepted input does not announce the session twice')
      thirdRejection.resolve(Response.json({ code: 409, message: 'third rejected' }, { status: 409 }))
      await third
    } else {
      rejection.resolve(Response.json({ code: 409, message: 'second rejected' }, { status: 409 }))
      await second
    }
    await tick()
    if (!detached) sync()
    const failedText = twice ? 'third' : 'second'
    const saved = draftStore.readComposerDraft(sid)!
    assert.equal(saved.text.match(new RegExp(failedText, 'g'))?.length, 1, 'failed input is archived once under S')
    assert.equal(draftStore.readComposerDraft('new-chat')?.text.includes(failedText) ?? false, false)
    if (detached) {
      assert.deepEqual(hostEffects, before, 'detached admission must not navigate, dispatch URL changes or revalidate')
      assert.deepEqual(lookups, beforeLookups, 'detached admission must not refresh plan, artifacts or project')
      for (const owner of [editor, panel, view]) assert.equal(owner.writesAfterUnmount, 0, 'no detached setState')
      if (fresh.length) {
        assert.equal(text(fresh[0]), 'new page input', 'old failure never overwrites the new page')
        assert.equal(fresh[1].find('MessageList').props.items.some((item: any) => item.status === 'error'), false)
        if (scenario.endsWith('session-page')) assert.equal(saved.text, 'new page input\nsecond')
        else assert.equal(draftStore.readComposerDraft(sid)?.text, failedText)
      }
    } else {
      const expected = scenario === 'current' ? 'second' : scenario.endsWith('empty') ? '' : 'newer input'
      assert.equal(text(editor), expected, 'only an unchanged editor gets immediate recovery, including after migration')
      assert.equal(saved.text, scenario === 'current-newer' ? 'newer input\nsecond' : 'second')
      assert.equal(panel.find('MessageList').props.items.filter((item: any) =>
        item.status === 'error' && item.message.role === 'user').length, 1, 'the real hook reports failure only in the live conversation')
      editor.unmount(); panel.unmount(); view.unmount()
    }
    projectGate.resolve(envelope(project)); await tick()
    for (const owner of [editor, panel, view]) assert.equal(owner.writesAfterUnmount, 0, 'late lookups cannot set detached state')
    fresh.forEach(owner => owner.unmount())
    await tick()
    if (scenario.endsWith('new-page')) assert.equal(draftStore.readComposerDraft('new-chat')?.text, 'new page input')
    const reopened = new Fixture(Composer, { ...props(sid), pendingInputs: [] })
    assert.equal(reopened.sender.slots.filter(slot => slot.type === 'text' && slot.value === failedText).length, 1)
    reopened.unmount()
    assert.equal(draftStore.readComposerDraft(sid)?.text.match(new RegExp(failedText, 'g'))?.length, 1)
    console.log(`PASS real useSessionChat admission lifecycle: ${scenario}`)
  }
  const HookProbe = (props: any) => jsx('HookProbe', { chat: realUseSessionChat!(props.sessionId, [], props.projectId) })
  for (const projectId of [null, 'hook-upgrade-project']) {
    storage.clear()
    const requests: AgentInput[] = [], gates: ReturnType<typeof deferred<Response>>[] = []
    globalThis.fetch = async (url, init) => {
      const path = new URL(String(url), 'http://fixture').pathname
      if (path === '/api/chat/inputs') {
        requests.push(JSON.parse(String(init?.body)))
        const gate = deferred<Response>(); gates.push(gate)
        return gate.promise
      }
      return new Promise<Response>((_resolve, reject) => init?.signal?.addEventListener('abort',
        () => reject(new Error('viewer detached')), { once: true }))
    }
    const owner = new Fixture(HookProbe, { projectId, sessionId: null })
    const chat = () => owner.find('HookProbe').props.chat
    const captured = chat().submit
    const accept = (index: number) => {
      const request = requests[index]
      gates[index].resolve(envelope({ cursor: `hook:${index + 1}`, session_id: 'hook-upgraded-session',
        project_id: projectId ?? 'hook-resolved-project', pending: [], running: false, stopping: false, turn_id: null,
        input: { input_id: request.input_id, request, revision: 1, state: 'pending', delivery: 'steer', held: null, dispatching: false } }))
    }
    const first = captured({ project_id: projectId, session_id: null, delivery: 'steer',
      model_id: 'fixture-model', message: { role: 'user', content: 'first' } })
    await tick(); accept(0); await first; owner.flush()
    owner.update({ projectId: projectId ?? 'hook-resolved-project', sessionId: 'hook-upgraded-session' })
    assert.equal(chat().state.pending[0].input_id, requests[0].input_id, 'route upgrade preserves the first admission state')
    const second = chat().submit({ project_id: owner.props.projectId, session_id: owner.props.sessionId, delivery: 'steer',
      message: { role: 'user', content: 'after receipt before SSE' } })
    await tick()
    assert.equal(requests[1].expected_input_id, requests[0].input_id, 'real hook retains the first-input anchor across route upgrade')
    accept(1); await second; owner.flush()
    const late = captured({ project_id: projectId, session_id: null, delivery: 'steer',
      model_id: 'fixture-model', message: { role: 'user', content: 'late captured submission' } })
    await tick()
    assert.equal(requests[2].session_id, 'hook-upgraded-session', 'a captured submission in the same lifecycle cannot create a second session')
    assert.equal(requests[2].model_id, undefined)
    accept(2); await late; owner.flush()
    owner.unmount(); await tick()
    assert.equal(owner.writesAfterUnmount, 0)
  }
  {
    storage.clear()
    const request: AgentInput = { project_id: 'hook-roundtrip-A', session_id: null,
      message: { role: 'user', content: 'identical text' } }
    const gates = [deferred<Response>(), deferred<Response>()], requests: AgentInput[] = []
    globalThis.fetch = async (url, init) => {
      const path = new URL(String(url), 'http://fixture').pathname
      if (path === '/api/chat/inputs') {
        requests.push(JSON.parse(String(init?.body)))
        return gates[requests.length - 1].promise
      }
      return new Promise<Response>((_resolve, reject) => init?.signal?.addEventListener('abort',
        () => reject(new Error('viewer detached')), { once: true }))
    }
    const owner = new Fixture(HookProbe, { projectId: request.project_id, sessionId: null })
    const chat = () => owner.find('HookProbe').props.chat
    const obsolete = chat().submit
    const old = obsolete(request); await tick()
    storage.set(`msa:input:new:${request.project_id}`, JSON.stringify({ signature: JSON.stringify(request), request: requests[0] }))
    owner.update({ projectId: 'hook-roundtrip-B', sessionId: null })
    owner.update({ projectId: request.project_id, sessionId: null })
    const fresh = chat().submit(request); await tick()
    assert.notEqual(requests[1].input_id, requests[0].input_id, 'A-B-A identical text gets a fresh identity')
    const accept = (index: number, session_id: string) => gates[index].resolve(envelope({
      cursor: `roundtrip:${index + 1}`, session_id, project_id: request.project_id,
      pending: [], running: false, stopping: false, turn_id: null,
      input: { input_id: requests[index].input_id, request: requests[index], revision: 1, state: 'pending',
        delivery: 'queue', held: null, dispatching: false } }))
    accept(0, 'hook-old-session'); await old; owner.flush()
    assert.equal(chat().sessionId, null, 'old receipt cannot bind the returned A view')
    assert.deepEqual(chat().state.pending, [])
    await assert.rejects(obsolete(request), (error: unknown) => error instanceof ApiError && error.status === 409)
    assert.equal(requests.length, 2, 'an obsolete callback cannot start another creation')
    accept(1, 'hook-fresh-session'); await fresh; owner.flush()
    assert.equal(chat().sessionId, 'hook-fresh-session')
    assert.deepEqual(chat().state.pending.map((item: any) => item.input_id), [requests[1].input_id])
    owner.unmount(); await tick()
  }
  console.log('PASS real hook route upgrade, resolved project, stale creation callback and identical-text A-B-A identity isolation')

  // Keep the real hook mounted while the homepage picker changes before admission.
  for (const roundtrip of [false, true]) {
    storage.clear()
    for (const key of ['new-chat', 'scope-session-A', 'scope-session-B', 'scope-session-A-new']) {
      draftStore.takeComposerDraft(key); draftStore.saveComposerDraft(key, makeDraft(''))
    }
    const projectA = { id: 'scope-A', name: 'A', is_default: true }
    const projectB = { id: 'scope-B', name: 'B' }
    appData.projects = [projectA, projectB]
    const gates = new Map(['A first', 'A second', 'B first', 'B second', 'A returned']
      .map(text => [text, deferred<Response>()]))
    const requests: AgentInput[] = [], viewers: string[] = []
    globalThis.fetch = async (url, init) => {
      const path = new URL(String(url), 'http://fixture').pathname
      if (path === '/api/chat/inputs') {
        const request = JSON.parse(String(init?.body)) as AgentInput
        requests.push(request)
        return gates.get(String(request.message.content))!.promise
      }
      if (path.endsWith('/events')) {
        viewers.push(path)
        return new Promise<Response>((_resolve, reject) => init?.signal?.addEventListener('abort',
          () => reject(new Error('viewer detached')), { once: true }))
      }
      if (path.endsWith('/plan')) return envelope({ tasks: [] })
      if (path.endsWith('/artifacts')) return envelope([])
      if (path === `/api/projects/${projectA.id}`) return envelope(projectA)
      if (path === `/api/projects/${projectB.id}`) return envelope(projectB)
      return envelope({})
    }
    const view = new Fixture(ChatView, { project: null, sessionId: null })
    const panel = new Fixture(ChatPanel, view.find('ChatPanel').props)
    const editor = new Fixture(Composer, panel.find('Composer').props)
    const sync = () => {
      view.flush(); panel.update(view.find('ChatPanel').props); editor.update(panel.find('Composer').props)
    }
    sync()
    const send = async (text: string) => {
      editor.sender.slots = [{ type: 'text', value: text }]; editor.changeSender(); editor.flush()
      const task = editor.find('StableSender').props.onSubmit(text) as Promise<void>
      await tick(); editor.flush()
      return { task }
    }
    const choose = (id: string) => {
      const dropdown = nodes(editor.tree).find(node => node.type === 'Dropdown' &&
        node.props.menu?.items?.some((item: any) => item.key === id))!
      dropdown.props.menu.items.find((item: any) => item.key === id).onClick()
      sync()
    }
    const accept = (text: string, sid: string) => {
      const request = requests.find(request => request.message.content === text)!
      assert.ok(request, `${text} has started admission`)
      gates.get(text)!.resolve(envelope({ session_id: sid, project_id: request.project_id,
        pending: [], running: false, stopping: false, turn_id: null,
        input: { input_id: request.input_id, request, revision: 1, state: 'pending', delivery: 'queue', held: null, dispatching: false } }))
    }
    const first = await send('A first'), second = await send('A second')
    const oldConversation = editor.props.draftConversation
    choose(projectB.id)
    const bFirst = await send('B first'), bSecond = await send('B second')
    assert.equal(requests.length, 2, 'B admission need not wait for the detached A request')
    assert.equal(requests[1].project_id, projectB.id)
    assert.equal(requests[1].session_id, null, 'B starts without session-A')
    let returned: { task: Promise<void> } | undefined
    if (roundtrip) { choose(projectA.id); returned = await send('A returned') }
    const before = { ...hostEffects }
    accept('A first', 'scope-session-A')
    await first.task; await tick(); sync()
    assert.equal(oldConversation.sessionId, 'scope-session-A', 'detached admission still binds failure recovery')
    assert.deepEqual(hostEffects, before, 'old A receipt cannot update URL or revalidate the current UI')
    assert.equal(editor.props.sessionId, null)
    assert.ok(!viewers.some(path => path.includes('scope-session-A')), 'hook must not attach B to A events')
    const aSecond = requests.find(request => request.message.content === 'A second')!
    assert.equal(aSecond.project_id, projectA.id)
    assert.equal(aSecond.session_id, 'scope-session-A', 'same-lifetime A burst remains serial and bound')
    gates.get('A second')!.resolve(Response.json({ code: 409, message: 'old A rejected' }, { status: 409 }))
    await second.task; await tick(); sync()
    assert.equal(draftStore.readComposerDraft('scope-session-A')?.text, 'A second')
    assert.equal(panel.find('MessageList').props.items.some((item: any) => item.status === 'error'), false)
    accept('B first', 'scope-session-B')
    await bFirst.task; await tick(); sync()
    assert.equal(requests.find(request => request.message.content === 'B second')?.session_id, 'scope-session-B')
    accept('B second', 'scope-session-B')
    await bSecond.task; await tick(); sync()
    if (returned) {
      assert.deepEqual(hostEffects, before, 'B receipt is stale too after A -> B -> A')
      assert.equal(editor.props.sessionId, null)
      assert.equal(requests.find(request => request.message.content === 'A returned')?.session_id, null)
      accept('A returned', 'scope-session-A-new')
      await returned.task; await tick(); sync()
      assert.equal(editor.props.sessionId, 'scope-session-A-new')
    } else assert.equal(editor.props.sessionId, 'scope-session-B')
    assert.equal(panel.find('MessageList').props.items.some((item: any) => item.id === aSecond.input_id), false)
    editor.unmount(); panel.unmount(); view.unmount(); await tick()
    console.log(`PASS real homepage project ${roundtrip ? 'roundtrip' : 'switch'}: independent admission, receipt isolation and detached recovery`)
  }

  const prefillRejection = deferred<Response>()
  let prefills = 0
  globalThis.fetch = async (_url, init) => {
    assert.equal(JSON.parse(String(init?.body)).project_id, 'prefill-A')
    prefills++; return prefillRejection.promise
  }
  const prefillProps = { sessionId: null, projectId: 'prefill-A', autoSubmitMessage: 'carried input',
    renderSender: (ctx: any) => jsx('Composer', ctx) }
  const prefillPanel = new Fixture(ChatPanel, prefillProps)
  await tick(); prefillPanel.flush()
  prefillPanel.update({ ...prefillProps, projectId: 'prefill-B' })
  prefillRejection.resolve(Response.json({ code: 409, message: 'old prefill rejected' }, { status: 409 }))
  await tick(); prefillPanel.flush()
  assert.equal(prefills, 1, 'scope changes cannot auto-submit the old prefill again')
  assert.equal(nodes(prefillPanel.tree).some(node => node.type === 'Button' && node.props.children === dict.home.send), false,
    'stale prefill failure cannot expose a retry button in B')
  assert.deepEqual(prefillPanel.find('MessageList').props.items, [])
  prefillPanel.unmount()
  console.log('PASS detached prefill failure cannot report or expose retries in another project')

  const ProjectOverviewView = loadComponent('../app/components/project/ProjectOverviewView.tsx', 'ProjectOverviewView')
  for (const stage of ['receipt', 'settled', 'revalidate', 'post-revalidate-settled', 'roundtrip', 'unmount']) {
    storage.clear(); navigations.length = 0
    const projectA = { id: `overview-A-${stage}`, name: 'A' }, projectB = { id: `overview-B-${stage}`, name: 'B' }
    const gates = new Map(['A first', 'A second', 'B first'].map(text => [text, deferred<Response>()]))
    const requests: AgentInput[] = [], viewers: string[] = []
    const revalidateGate = deferred<void>()
    revalidation = stage.includes('revalidate') ? revalidateGate.promise : undefined
    globalThis.fetch = async (url, init) => {
      const path = new URL(String(url), 'http://fixture').pathname
      if (path === '/api/chat/inputs') {
        const request = JSON.parse(String(init?.body)) as AgentInput
        requests.push(request); return gates.get(String(request.message.content))!.promise
      }
      if (path.endsWith('/events')) {
        viewers.push(path)
        return new Promise<Response>((_resolve, reject) => init?.signal?.addEventListener('abort',
          () => reject(new Error('viewer detached')), { once: true }))
      }
      return envelope([])
    }
    const overview = new Fixture(ProjectOverviewView, { project: projectA, sessions: [] })
    const oldComposer = overview.find('Composer').props
    const first = oldComposer.onSubmit('A first') as Promise<void>
    let second = stage === 'settled' ? oldComposer.onSubmit('A second') as Promise<void> : null
    await tick(); overview.flush()
    const accept = (text: string, sid: string) => {
      const request = requests.find(request => request.message.content === text)!
      gates.get(text)!.resolve(envelope({ session_id: sid, project_id: request.project_id,
        pending: [], running: false, stopping: false, turn_id: null,
        input: { input_id: request.input_id, request, revision: 1, state: 'pending', delivery: 'queue', held: null, dispatching: false } }))
    }
    if (stage === 'settled' || stage.includes('revalidate')) { accept('A first', 'overview-session-A'); await tick(); overview.flush() }
    if (stage === 'post-revalidate-settled') {
      second = oldComposer.onSubmit('A second')
      await tick(); overview.flush()
      revalidateGate.resolve(); await tick(); overview.flush()
    }
    if (stage === 'unmount') overview.unmount()
    else {
      overview.update({ project: projectB, sessions: [] })
      if (stage === 'roundtrip') overview.update({ project: projectA, sessions: [] })
    }
    const before = { ...hostEffects }
    let other: Promise<void> | undefined
    if (stage !== 'unmount') {
      assert.equal(overview.find('Composer').props.sessionId, null)
      other = overview.find('Composer').props.onSubmit('B first')
      await tick(); overview.flush()
      const target = requests.find(request => request.message.content === 'B first')!
      assert.equal(target.project_id, stage === 'roundtrip' ? projectA.id : projectB.id)
      assert.equal(target.session_id, undefined, 'new overview lifetime has no old session binding')
    }
    if (second) { accept('A second', 'overview-session-A'); await second }
    else if (stage === 'revalidate') revalidateGate.resolve()
    else accept('A first', 'overview-session-A')
    await first; await tick()
    if (stage !== 'unmount') overview.flush()
    oldComposer.onError(new ApiError('stale failure', 409, 409), { role: 'user', content: 'stale' })
    if (stage !== 'unmount') overview.flush()
    assert.deepEqual(hostEffects, before, 'old overview continuation cannot revalidate after leaving its scope')
    assert.deepEqual(navigations, [], 'every async navigation boundary is scope guarded')
    if (stage === 'receipt' || stage === 'roundtrip') assert.ok(!viewers.some(path => path.includes('overview-session-A')))
    if (other) {
      assert.equal(overview.find('Composer').props.sessionId, null)
      const items = nodes(overview.tree).find(node => node.type === 'MessageList')?.props.items ?? []
      assert.equal(items.some((item: any) => item.status === 'error' || item.id === requests[0].input_id), false)
      accept('B first', 'overview-session-current')
      await other; await tick(); overview.flush()
      assert.equal(navigations.length, 1, 'only the current scope can navigate')
      assert.match(navigations[0], /overview-session-current$/)
      overview.unmount()
    }
    assert.equal(overview.writesAfterUnmount, 0)
    revalidation = undefined
    await tick()
    console.log(`PASS real project overview ${stage}: hook receipt and asynchronous navigation isolation`)
  }
  realUseSessionChat = undefined
  availableSkills = []
  appData.projects = emptyItems

  const NewProjectModal = loadComponent('../app/components/project/NewProjectModal.tsx', 'NewProjectModal')
  const event = (extra: any = {}) => ({ prevented: false, stopped: false,
    preventDefault() { this.prevented = true }, stopPropagation() { this.stopped = true }, ...extra })
  for (const editing of [false, true]) {
    const gate = deferred<Response>(), entered = deferred<void>()
    const writes: any[] = [], uploads: string[] = []
    let callbacks = 0, cancelled = 0
    const project = editing ? { id: 'project-existing', name: 'A', memory_enabled: true,
      memory_backend: 'vector', memory_embed_mode: 'local' } : undefined
    const modalProps = { open: true, project, onClose: () => { cancelled++ },
      onCreated: () => { callbacks++ }, onUpdated: () => { callbacks++ } }
    globalThis.fetch = async (url, init) => {
      const path = new URL(String(url), 'http://fixture').pathname
      if (path === '/api/memory/check') return envelope({ valid: true, errors: [] })
      if (path === '/api/instructions' && init?.method !== 'PUT') return envelope({ content: 'B instructions' })
      if (path === '/api/projects' || path === '/api/projects/project-existing') {
        writes.push(JSON.parse(String(init?.body)))
        entered.resolve()
        return gate.promise
      }
      if (init?.body instanceof FormData) uploads.push(String(init.body.get('path')))
      return envelope({})
    }
    const modal = new Fixture(NewProjectModal, modalProps)
    await tick(); modal.flush()
    if (!editing) { modal.find('RadioGroup').props.onChange({ target: { value: 'vector' } }); modal.flush() }
    form.setFieldsValue({ name: 'B', instructions: 'B instructions', local_path: '/fixture/B' })
    modal.find('Form').props.onValuesChange({ instructions: 'B instructions' })
    const file = new File(['B bytes'], 'B.txt')
    const input = nodes(modal.tree).find(node => node.type === 'input' && node.props.multiple)!
    input.props.onChange({ target: { files: [file], value: 'B.txt' } })
    modal.flush()
    const before = modal.tree
    let pickerClicks = 0
    for (const node of nodes(before).filter(node => node.type === 'input')) {
      const host = { click() { pickerClicks++ }, setAttribute() {} }
      if (typeof node.props.ref === 'function') node.props.ref(host)
      else node.props.ref.current = host
    }
    const dropZone = nodes(before).find(node => node.props.onDrop)!
    const walk = deferred<{ file: File; path: string }[]>()
    dropped = walk.promise
    const walking = dropZone.props.onDrop(event({ dataTransfer: {} }))
    const submit = modal.find('Modal').props.onOk()
    // Invoke pre-render callbacks to test the synchronous ref, not only disabled.
    nodes(before).find(node => node.type === 'MsaSwitch')!.props.onChange(false)
    nodes(before).find(node => node.type === 'RadioGroup')!.props.onChange({ target: { value: 'file' } })
    nodes(before).find(node => node.type === 'MemoryModelConfig')!.props.onChange({ memory_recall_top_k: 50 })
    input.props.onChange({ target: { files: [new File(['C'], 'C.txt')], value: 'C.txt' } })
    nodes(before).filter(node => node.type === 'Button' &&
      (node.props.icon || node.props.className === 'rounded-sm')).forEach(node => node.props.onClick())
    dropZone.props.onClick()
    assert.equal(pickerClicks, 0, 'pre-render picker callbacks also obey the pending ref')
    const formNode = nodes(before).find(node => node.type === 'Form')!
    for (const name of ['onClickCapture', 'onKeyDownCapture', 'onBeforeInputCapture', 'onPasteCapture', 'onChangeCapture']) {
      const attempted = event()
      formNode.props[name](attempted)
      assert.equal(attempted.prevented, true, name)
      assert.equal(attempted.stopped, true, name)
    }
    for (const key of ['Escape', 'Tab']) {
      const navigation = event({ key })
      formNode.props.onKeyDownCapture(navigation)
      assert.equal(navigation.stopped, false, `${key} can still reach Cancel/dismissal`)
    }
    const previousDrops = dropCalls
    await dropZone.props.onDrop(event({ dataTransfer: {} }))
    assert.equal(dropCalls, previousDrops, 'pending drop does not start a directory walk')
    const over = event({ dataTransfer: { dropEffect: '' } })
    dropZone.props.onDragOver(over)
    assert.equal(over.dataTransfer.dropEffect, 'none')
    await entered.promise
    modal.flush()
    assert.equal(modal.find('Form').props.disabled, true)
    assert.equal(modal.find('Modal').props.confirmLoading, true)
    const location = nodes(modal.tree).find(node => node.type === 'FormItem' && node.props.name === 'local_path')!
    assert.equal(location.props.children.props.disabled, true, 'explicit location disabled must not override Form disabled')
    for (const node of nodes(modal.tree)) {
      if (node.type === 'input' || node.type === 'MsaSwitch' || node.type === 'RadioGroup' ||
        node.type === 'MemoryModelConfig' || (node.type === 'Button' && (node.props.icon || node.props.className === 'rounded-sm'))) {
        assert.equal(node.props.disabled, true, `pending ${String(node.type)}`)
      }
    }
    assert.equal(writes.length, 1)
    assert.equal(writes[0].name, 'B')
    assert.equal(writes[0].memory_enabled, editing ? undefined : true, 'unchanged edit fields are omitted')
    assert.notEqual(writes[0].memory_backend, 'file')
    assert.notEqual(writes[0].memory_recall_top_k, 50)
    const duplicate = modal.find('Modal').props.onOk()
    await duplicate
    assert.equal(writes.length, 1, 'pending submission is admitted only once')
    gate.resolve(envelope({ id: editing ? 'project-existing' : 'project-created', name: 'B' }))
    await submit
    modal.flush()
    // A directory walk that outlives the completed submission is invalid too.
    walk.resolve([{ file: new File(['C'], 'C.txt'), path: 'C.txt' }])
    await walking
    modal.flush()
    assert.equal(callbacks, 1)
    assert.equal(nodes(modal.tree).some(node => node.props.children === 'C.txt'), false)
    assert.equal(uploads.length, 1, 'only the frozen B attachment was uploaded')
    assert.equal(modal.find('Form').props.disabled, false)
    modal.unmount()
    console.log(`PASS ${editing ? 'update' : 'create'} submission freezes fields, memory, pickers, drops and removal`)

    // Cancel remains available; an old success cannot reset or close a new form.
    const late = deferred<Response>(), started = deferred<void>()
    globalThis.fetch = async (url) => {
      if (String(url).includes('/instructions')) return envelope({ content: '' })
      if (String(url).includes('/memory/check')) return envelope({ valid: true, errors: [] })
      started.resolve(); return late.promise
    }
    const reopen = new Fixture(NewProjectModal, modalProps)
    await tick(); reopen.flush()
    form.setFieldsValue({ name: 'old B' })
    const oldSubmit = reopen.find('Modal').props.onOk()
    await started.promise
    reopen.find('Modal').props.onCancel()
    assert.equal(cancelled, 1)
    reopen.update({ ...modalProps, open: false })
    reopen.update(modalProps)
    await tick(); reopen.flush()
    form.setFieldsValue({ name: 'new C', instructions: 'C instructions' })
    const resets = form.resets
    late.resolve(envelope({ id: 'old-success', name: 'old B' }))
    await oldSubmit
    reopen.flush()
    assert.equal(form.values.name, 'new C')
    assert.equal(form.resets, resets)
    assert.equal(callbacks, 1, 'old response does not call close/created/updated')
    assert.equal(reopen.find('Form').props.disabled, false)
    reopen.unmount()
    console.log(`PASS ${editing ? 'update' : 'create'} cancellation and reopen ignore the old response`)
  }

  const rejectedProject = deferred<Response>(), rejectedEntered = deferred<void>()
  globalThis.fetch = async () => { rejectedEntered.resolve(); return rejectedProject.promise }
  let failedCallbacks = 0
  const rejectedModal = new Fixture(NewProjectModal, { open: true, onClose() {}, onCreated() { failedCallbacks++ } })
  await tick(); rejectedModal.flush()
  form.setFieldsValue({ name: 'retry B', instructions: 'keep B' })
  const rejectedSubmit = rejectedModal.find('Modal').props.onOk()
  await rejectedEntered.promise
  rejectedModal.flush()
  assert.equal(rejectedModal.find('Form').props.disabled, true)
  rejectedProject.resolve(Response.json({ code: 500, message: 'failure' }, { status: 500 }))
  await rejectedSubmit
  rejectedModal.flush()
  assert.equal(rejectedModal.find('Form').props.disabled, false)
  assert.equal(form.values.name, 'retry B')
  assert.equal(form.values.instructions, 'keep B')
  assert.equal(failedCallbacks, 0)
  rejectedModal.unmount()
  console.log('PASS failed project submission unlocks the form without resetting B')

  for (const editing of [false, true]) {
    for (const scenario of ['all-fail', 'partial', 'instruction-fail', 'untouched-instruction']) {
      let retry = false, callbacks = 0, creates = 0, updates = 0
      const uploads: string[] = [], instructions: string[] = []
      const saved = { id: `retry-${editing}-${scenario}`, name: 'retry project', memory_enabled: true,
        memory_backend: 'file', memory_backend_locked: true }
      globalThis.fetch = async (url, init) => {
        const path = new URL(String(url), 'http://fixture').pathname
        if (path === '/api/memory/check') return envelope({ valid: true, errors: [] })
        if (path === '/api/instructions') {
          if (init?.method !== 'PUT') return envelope({ content: '' })
          instructions.push(JSON.parse(String(init.body)).content)
          if (scenario === 'instruction-fail' && !retry)
            return Response.json({ code: 500, message: 'instruction failure' }, { status: 500 })
          return envelope({ content: instructions.at(-1) })
        }
        if (path === '/api/projects' && init?.method === 'POST') { creates++; return envelope(saved) }
        if (path === `/api/projects/${saved.id}` && init?.method === 'PATCH') { updates++; return envelope(saved) }
        if (init?.body instanceof FormData) {
          const filename = String(init.body.get('path'))
          uploads.push(filename)
          if (!retry && (scenario !== 'partial' || filename === 'failed.txt'))
            return Response.json({ code: 500, message: 'upload failure' }, { status: 500 })
          return envelope({ project_id: saved.id, path: filename, kind: 'file' })
        }
        return envelope({})
      }
      const modal = new Fixture(NewProjectModal, { open: true, project: editing ? saved : undefined,
        onClose() {}, onCreated() { callbacks++ }, onUpdated() { callbacks++ } })
      await tick(); modal.flush()
      const text = scenario === 'untouched-instruction' ? '' : 'keep instructions'
      form.setFieldsValue({ name: 'retry project', instructions: text, local_path: '/fixture/retry' })
      if (text) modal.find('Form').props.onValuesChange({ instructions: text })
      nodes(modal.tree).find(node => node.type === 'input' && node.props.multiple)!.props.onChange({
        target: { files: [new File(['failed'], 'failed.txt'), new File(['ok'], 'ok.txt')], value: '' }
      })
      modal.flush()
      const resets = form.resets
      await modal.find('Modal').props.onOk()
      modal.flush()
      assert.equal(callbacks, 0, `${scenario} cannot close as success`)
      assert.equal(form.resets, resets)
      assert.equal(form.values.instructions, text)
      assert.equal(modal.find('Form').props.disabled, false)
      const selected = () => nodes(modal.tree).filter(node => node.type === 'span' &&
        ['failed.txt', 'ok.txt'].includes(node.props.children)).map(node => node.props.children)
      assert.deepEqual(selected(), scenario === 'partial' ? ['failed.txt'] : ['failed.txt', 'ok.txt'])
      assert.equal(uploads.length, scenario === 'instruction-fail' ? 0 : 2)
      assert.equal(creates, editing ? 0 : 1)
      assert.equal(updates, 0, 'instruction/attachment-only submissions do not PATCH metadata')
      if (!editing) {
        const location = nodes(modal.tree).find(node => node.type === 'FormItem' && node.props.name === 'local_path')!
        assert.equal(location.props.children.props.readOnly, true)
      }
      retry = true
      await modal.find('Modal').props.onOk()
      modal.flush()
      assert.equal(callbacks, 1)
      assert.equal(creates, editing ? 0 : 1, 'retry never creates a second project')
      assert.equal(updates, 0, 'unchanged retry preserves the admitted metadata without a PATCH')
      assert.equal(form.resets, resets + 1)
      assert.deepEqual(selected(), [])
      assert.equal(uploads.length, scenario === 'partial' ? 3 : scenario === 'instruction-fail' ? 2 : 4)
      if (!editing && scenario === 'untouched-instruction')
        assert.deepEqual(instructions, [], 'retry does not erase an existing untouched project instruction')
      else assert.deepEqual(instructions, [text, text])
      modal.unmount()
      console.log(`PASS ${editing ? 'update' : 'create'} ${scenario} preserves attachments and form, then retries the same project`)
    }
  }

  for (const origin of ['new', 'existing', 'existing-directory']) {
    const saved = { id: `instruction-cas-${origin}`, name: 'CAS project', memory_enabled: true,
      memory_backend: 'file', memory_backend_locked: true }
    let disk = origin === 'new' ? '' : '  loaded baseline\n'
    let callbacks = 0
    const writes: { content: string; expected_content: string }[] = []
    globalThis.fetch = async (url, init) => {
      const path = new URL(String(url), 'http://fixture').pathname
      if (path === '/api/instructions') {
        if (init?.method !== 'PUT') return envelope({ content: disk })
        const body = JSON.parse(String(init.body))
        assert.ok(!('force' in body))
        writes.push(body)
        if (body.expected_content !== disk) return Response.json({ code: 409, message: 'external instruction' }, { status: 409 })
        disk = body.content
        return envelope({ content: disk })
      }
      if (init?.body instanceof FormData) return Response.json({ code: 500, message: 'hold for retry' }, { status: 500 })
      return envelope(saved)
    }
    const props = { open: true, project: origin === 'existing' ? saved : undefined,
      onClose() {}, onCreated() { callbacks++ }, onUpdated() { callbacks++ } }
    const modal = new Fixture(NewProjectModal, props)
    await tick(); modal.flush()
    form.setFieldsValue({ name: saved.name, instructions: '  chosen draft\n', local_path: '/fixture/cas' })
    modal.find('Form').props.onValuesChange({ instructions: form.values.instructions })
    if (origin === 'new') {
      nodes(modal.tree).find(node => node.type === 'input' && node.props.multiple)!.props.onChange({
        target: { files: [new File(['retry'], 'retry.txt')], value: '' }
      })
      modal.flush()
    }
    documentConfirmations.length = 0
    if (origin === 'existing') disk = '  external version\n'
    const firstSubmit = modal.find('Modal').props.onOk()
    if (origin !== 'new') {
      for (let i = 0; i < 20 && !documentConfirmations.length; i++) await tick()
      assert.equal(documentConfirmations.length, 1)
      modal.flush()
      assert.equal(modal.find('Form').props.disabled, true)
      documentConfirmations[0].onCancel()
      documentConfirmations[0].afterClose()
    }
    await firstSubmit; modal.flush()
    assert.equal(writes[0].expected_content, origin === 'existing' ? '  loaded baseline\n' : '',
      'Existing reads preserve the exact content baseline; creation starts with the empty baseline')
    assert.equal(writes[0].content, 'chosen draft')
    assert.equal(callbacks, 0)
    assert.equal(form.values.instructions, '  chosen draft\n')
    if (origin === 'new') { assert.equal(disk, 'chosen draft'); disk = '  external version\n' }
    const expected = origin === 'new' ? 'chosen draft' : writes[0].expected_content
    const confirmationsBefore = documentConfirmations.length
    const secondSubmit = modal.find('Modal').props.onOk()
    for (let i = 0; i < 20 && documentConfirmations.length === confirmationsBefore; i++) await tick()
    assert.equal(documentConfirmations.length, confirmationsBefore + 1)
    assert.equal(writes.length, 2, 'A failed CAS never retries without a decision')
    assert.equal(writes[1].expected_content, expected,
      'Cancelling a conflict cannot adopt the external text')
    const latest = disk
    const overwrite = documentConfirmations.at(-1)!
    overwrite.onOk()
    overwrite.afterClose()
    await secondSubmit; modal.flush()
    assert.equal(writes.length, 3)
    assert.equal(writes[2].expected_content, latest)
    assert.equal(disk, 'chosen draft')
    assert.equal(documentConfirmations.length, confirmationsBefore + 1,
      'One overwrite decision does not trigger a second danger confirmation')
    assert.equal(callbacks, origin === 'new' ? 0 : 1)
    const external = '  newer external version\n'
    disk = external
    const reopened = { ...props, project: saved }
    modal.update({ ...reopened, open: false }); modal.update(reopened)
    await tick(); modal.flush()
    assert.equal(form.values.instructions, external, 'Reopening actually reads the current instruction')
    form.setFieldsValue({ instructions: 'explicit reopened draft' })
    modal.find('Form').props.onValuesChange({ instructions: form.values.instructions })
    await modal.find('Modal').props.onOk(); modal.flush()
    assert.equal(writes.at(-1)!.expected_content, external)
    assert.equal(disk, 'explicit reopened draft')
    assert.equal(callbacks, origin === 'new' ? 1 : 2)
    modal.unmount()
    console.log(`PASS NewProjectModal ${origin}: exact CAS, conflict cancellation, explicit overwrite and reopening`)
  }

  {
    documentConfirmations.length = 0
    const saved = { id: 'instruction-newer-version', name: 'Versioned project', memory_enabled: true,
      memory_backend: 'file', memory_backend_locked: true }
    let disk = 'initial', callbacks = 0
    const writes: { expected_content: string; content: string }[] = []
    globalThis.fetch = async (url, init) => {
      if (new URL(String(url), 'http://fixture').pathname !== '/api/instructions') return envelope(saved)
      if (init?.method !== 'PUT') return envelope({ content: disk })
      const body = JSON.parse(String(init.body)); writes.push(body)
      if (body.expected_content !== disk) return Response.json({ code: 409, message: 'changed' }, { status: 409 })
      disk = body.content
      return envelope({ content: disk })
    }
    const modal = new Fixture(NewProjectModal, { open: true, project: saved, onClose() {}, onUpdated() { callbacks++ } })
    await tick(); modal.flush()
    form.setFieldsValue({ instructions: 'my draft' })
    modal.find('Form').props.onValuesChange({ instructions: form.values.instructions })
    disk = 'external one'
    const submit = modal.find('Modal').props.onOk()
    for (let i = 0; i < 20 && !documentConfirmations.length; i++) await tick()
    assert.equal(documentConfirmations.length, 1)
    const first = documentConfirmations[0]
    disk = 'external two'
    first.onOk()
    for (let i = 0; i < 20 && documentConfirmations.length < 2; i++) await tick()
    assert.equal(documentConfirmations.length, 2, 'A genuinely newer version requires another decision')
    assert.deepEqual(writes.map(write => write.expected_content), ['initial', 'external one'])
    assert.equal(callbacks, 0)
    first.afterClose()
    documentConfirmations[1].onOk()
    documentConfirmations[1].afterClose()
    await submit; modal.flush()
    assert.deepEqual(writes.map(write => write.expected_content), ['initial', 'external one', 'external two'])
    assert.equal(disk, 'my draft')
    assert.equal(callbacks, 1)
    modal.unmount()
    console.log('PASS NewProjectModal: newer external version requires a fresh overwrite decision')
  }

  {
    documentConfirmations.length = 0
    const saved = { id: 'instruction-refresh-retry', name: 'Retry project', memory_enabled: true,
      memory_backend: 'file', memory_backend_locked: true }
    let disk = 'initial', reads = 0, callbacks = 0
    const writes: { expected_content: string; content: string }[] = []
    globalThis.fetch = async (url, init) => {
      if (new URL(String(url), 'http://fixture').pathname !== '/api/instructions') return envelope(saved)
      if (init?.method !== 'PUT') {
        if (++reads === 2) return Response.json({ code: 500, message: 'refresh failed' }, { status: 500 })
        return envelope({ content: disk })
      }
      const body = JSON.parse(String(init.body)); writes.push(body)
      if (body.expected_content !== disk) return Response.json({ code: 409, message: 'changed' }, { status: 409 })
      disk = body.content
      return envelope({ content: disk })
    }
    const modal = new Fixture(NewProjectModal, { open: true, project: saved, onClose() {}, onUpdated() { callbacks++ } })
    await tick(); modal.flush()
    form.setFieldsValue({ instructions: 'retained draft' })
    modal.find('Form').props.onValuesChange({ instructions: form.values.instructions })
    disk = 'external'
    await modal.find('Modal').props.onOk(); modal.flush()
    assert.equal(form.values.instructions, 'retained draft')
    assert.equal(modal.find('Form').props.disabled, false)
    assert.equal(documentConfirmations.length, 0)
    assert.equal(callbacks, 0)
    const submit = modal.find('Modal').props.onOk()
    for (let i = 0; i < 20 && !documentConfirmations.length; i++) await tick()
    assert.equal(documentConfirmations.length, 1)
    assert.deepEqual(writes.map(write => write.expected_content), ['initial', 'initial'])
    documentConfirmations[0].onOk()
    documentConfirmations[0].afterClose()
    await submit; modal.flush()
    assert.equal(disk, 'retained draft')
    assert.equal(callbacks, 1)
    modal.unmount()
    console.log('PASS NewProjectModal: failed conflict refresh retains draft and CAS for explicit retry')
  }

  for (const phase of ['write', 'read', 'dialog']) {
    for (const exit of ['cancel-reopen', 'roundtrip', 'unmount']) {
      documentConfirmations.length = 0
      const saved = { id: `instruction-lifetime-${phase}-${exit}`, name: 'Owned project', memory_enabled: true,
        memory_backend: 'file', memory_backend_locked: true }
      const latest = deferred<Response>(), reading = deferred<void>()
      const rejected = deferred<Response>(), writing = deferred<void>()
      let disk = 'initial', reads = 0, writes = 0, callbacks = 0, closes = 0
      globalThis.fetch = async (url, init) => {
        if (new URL(String(url), 'http://fixture').pathname !== '/api/instructions') return envelope(saved)
        if (init?.method !== 'PUT') {
          if (++reads === 2 && phase !== 'write') { reading.resolve(); return latest.promise }
          return envelope({ content: disk })
        }
        writes++
        writing.resolve()
        if (phase === 'write') return rejected.promise
        return Response.json({ code: 409, message: 'changed' }, { status: 409 })
      }
      const props = { open: true, project: saved, onClose() { closes++ }, onUpdated() { callbacks++ } }
      const modal = new Fixture(NewProjectModal, props)
      await tick(); modal.flush()
      form.setFieldsValue({ instructions: 'retired draft' })
      modal.find('Form').props.onValuesChange({ instructions: form.values.instructions })
      disk = 'external'
      const submit = modal.find('Modal').props.onOk()
      await (phase === 'write' ? writing.promise : reading.promise)
      if (phase === 'dialog') {
        latest.resolve(envelope({ content: disk }))
        for (let i = 0; i < 20 && !documentConfirmations.length; i++) await tick()
        assert.equal(documentConfirmations.length, 1)
      }
      const dialog = documentConfirmations[0]
      if (exit === 'unmount') modal.unmount()
      else if (exit === 'roundtrip') {
        modal.update({ ...props, project: { ...saved, id: `${saved.id}-other` } })
        modal.update(props)
      } else {
        modal.find('Modal').props.onCancel()
        modal.update({ ...props, open: false }); modal.update(props)
        assert.equal(closes, 1)
      }
      if (phase === 'write') rejected.resolve(Response.json({ code: 409, message: 'late conflict' }, { status: 409 }))
      else if (phase === 'read') latest.resolve(envelope({ content: 'late external read' }))
      else { assert.equal(dialog.destroyed, true); dialog.onOk() }
      await submit; await tick(); modal.flush()
      assert.equal(documentConfirmations.length, phase === 'dialog' ? 1 : 0,
        'Retired reads cannot create a conflict dialog')
      assert.equal(writes, 1, 'Retired confirmations cannot retry the write')
      assert.equal(callbacks, 0)
      if (exit !== 'unmount') {
        assert.equal(form.values.instructions, disk)
        assert.equal(modal.find('Form').props.disabled, false)
        modal.unmount()
      }
      assert.equal(modal.writesAfterUnmount, 0)
      console.log(`PASS NewProjectModal ${phase}/${exit}: late conflict work is retired with its owner`)
    }
  }

  // Create-mode opening an existing directory returns its authoritative metadata.
  // Retry may only PATCH edits made against that returned baseline.
  for (const scenario of ['all-fail', 'partial', 'instruction-fail']) {
    for (const edit of ['none', 'name', 'memory', 'recall', 'model']) {
      let retry = false, creates = 0, callbacks = 0, probes = 0
      const patches: Record<string, unknown>[] = [], uploads: string[] = [], instructions: string[] = []
      const saved = { id: `existing-directory-${scenario}-${edit}`, name: 'existing authoritative name',
        local_path: '/fixture/existing', memory_enabled: true, memory_backend: 'vector', memory_backend_locked: true,
        memory_llm_provider_id: 'old-llm-provider', memory_llm_model: 'old-llm-model',
        memory_embed_mode: 'local', memory_embed_provider_id: null, memory_embed_model: 'old-embedding', memory_recall_top_k: 7 }
      let result: any
      globalThis.fetch = async (url, init) => {
        const path = new URL(String(url), 'http://fixture').pathname
        if (path === '/api/memory/check') { probes++; return envelope({ valid: true, errors: [] }) }
        if (path === '/api/projects' && init?.method === 'POST') {
          creates++
          const body = JSON.parse(String(init.body))
          assert.equal(body.name, 'create-form name')
          assert.equal(body.memory_backend, 'file')
          return envelope(saved)
        }
        if (path === `/api/projects/${saved.id}` && init?.method === 'PATCH') {
          const patch = JSON.parse(String(init.body)); patches.push(patch); Object.assign(saved, patch)
          return envelope(saved)
        }
        if (path === '/api/instructions' && init?.method === 'PUT') {
          instructions.push(JSON.parse(String(init.body)).content)
          if (scenario === 'instruction-fail' && !retry)
            return Response.json({ code: 500, message: 'instruction failure' }, { status: 500 })
          return envelope({})
        }
        if (init?.body instanceof FormData) {
          const filename = String(init.body.get('path')); uploads.push(filename)
          assert.equal(String(url).includes(saved.id), true, 'attachment targets the returned existing project')
          assert.equal(await (init.body.get('file') as File).text(), filename === 'failed.txt' ? 'failed original bytes' : 'ok original bytes',
            'every retry uploads the retained original attachment bytes')
          if (!retry && (scenario !== 'partial' || filename === 'failed.txt'))
            return Response.json({ code: 500, message: 'upload failure' }, { status: 500 })
          return envelope({ path: filename, project_id: saved.id })
        }
        return envelope({})
      }
      const modal = new Fixture(NewProjectModal, { open: true, onClose() {}, onCreated(project: any) { callbacks++; result = project } })
      await tick(); modal.flush()
      form.setFieldsValue({ name: 'create-form name', instructions: 'draft instructions', local_path: '/fixture/existing' })
      modal.find('Form').props.onValuesChange({ name: 'create-form name', instructions: 'draft instructions' })
      const selectedFiles = [new File(['failed original bytes'], 'failed.txt'), new File(['ok original bytes'], 'ok.txt')]
      nodes(modal.tree).find(node => node.type === 'input' && node.props.multiple)!.props.onChange({
        target: { files: selectedFiles, value: '' }
      })
      modal.flush()
      const staleBackend = modal.find('RadioGroup').props.onChange
      await modal.find('Modal').props.onOk(); modal.flush()
      assert.equal(creates, 1); assert.equal(callbacks, 0); assert.equal(patches.length, 0)
      assert.equal(form.values.name, saved.name, 'server metadata replaces create-form defaults after admission')
      assert.equal(form.values.instructions, 'draft instructions', 'metadata hydration retains the instruction draft')
      assert.equal(modal.find('MsaSwitch').props.checked, true)
      assert.equal(modal.find('RadioGroup').props.value, 'vector')
      assert.equal(modal.find('RadioGroup').props.disabled, true)
      assert.deepEqual(modal.find('MemoryModelConfig').props.value, Object.fromEntries(Object.entries(saved).filter(([key]) =>
        key.startsWith('memory_') && !['memory_enabled', 'memory_backend', 'memory_backend_locked'].includes(key))))
      staleBackend({ target: { value: 'file' } }); modal.flush()
      assert.equal(modal.find('RadioGroup').props.value, 'vector', 'even a pre-admission callback respects the returned backend lock')
      const selected = () => nodes(modal.tree).filter(node => node.type === 'span' &&
        ['failed.txt', 'ok.txt'].includes(node.props.children)).map(node => node.props.children)
      assert.deepEqual(selected(), scenario === 'partial' ? ['failed.txt'] : ['failed.txt', 'ok.txt'])
      if (edit === 'name') {
        form.setFieldsValue({ name: 'explicit new name' }); modal.find('Form').props.onValuesChange({ name: 'explicit new name' })
      } else if (edit === 'memory') modal.find('MsaSwitch').props.onChange(false)
      else if (edit === 'recall' || edit === 'model') modal.find('MemoryModelConfig').props.onChange(edit === 'recall'
        ? { memory_recall_top_k: 9 } : { memory_llm_model: 'explicit-model' })
      modal.flush(); retry = true
      await modal.find('Modal').props.onOk(); modal.flush()
      const expected = edit === 'none' ? [] : [edit === 'name' ? { name: 'explicit new name' } :
        edit === 'memory' ? { memory_enabled: false } : edit === 'recall' ? { memory_recall_top_k: 9 } : { memory_llm_model: 'explicit-model' }]
      assert.deepEqual(patches, expected, 'retry submits only the field actually changed after metadata adoption')
      assert.equal(creates, 1, 'retry never creates another project')
      assert.equal(callbacks, 1)
      assert.equal(probes, edit === 'model' ? 1 : 0, 'unchanged locked vector settings need no validation probe')
      assert.equal(result.memory_backend, 'vector'); assert.equal(result.memory_backend_locked, true)
      assert.equal(result.name, edit === 'name' ? 'explicit new name' : 'existing authoritative name')
      assert.equal(result.memory_embed_model, 'old-embedding')
      assert.deepEqual(selected(), [])
      assert.deepEqual(instructions, ['draft instructions', 'draft instructions'])
      assert.equal(uploads.length, scenario === 'partial' ? 3 : scenario === 'instruction-fail' ? 2 : 4)
      assert.equal(await selectedFiles[0].text(), 'failed original bytes')
      modal.unmount()
      console.log(`PASS existing-directory ${scenario}/${edit}: authoritative metadata, minimal retry PATCH, locked backend and attachment draft`)
    }
  }

  const adoptedDefaults = deferred<any>()
  defaults = adoptedDefaults.promise
  const adopted = { id: 'adopted-defaults', name: 'existing disabled memory', memory_enabled: false,
    memory_backend: 'file', memory_backend_locked: true }
  let adoptedCreates = 0
  globalThis.fetch = async (url, init) => {
    if (new URL(String(url), 'http://fixture').pathname === '/api/projects') { adoptedCreates++; return envelope(adopted) }
    if (init?.body instanceof FormData) return Response.json({ code: 500, message: 'upload failed' }, { status: 500 })
    return envelope({})
  }
  const adoptedModal = new Fixture(NewProjectModal, { open: true, onClose() {}, onCreated() {} })
  form.setFieldsValue({ name: 'create name' })
  nodes(adoptedModal.tree).find(node => node.type === 'input' && node.props.multiple)!.props.onChange({
    target: { files: [new File(['pending'], 'pending.txt')], value: '' }
  })
  adoptedModal.flush()
  await adoptedModal.find('Modal').props.onOk(); adoptedModal.flush()
  assert.equal(adoptedCreates, 1)
  assert.equal(adoptedModal.find('MsaSwitch').props.checked, false)
  adoptedDefaults.resolve({ ...settings, default_memory_enabled: true, default_memory_backend: 'vector' })
  await tick(); adoptedModal.flush()
  assert.equal(adoptedModal.find('MsaSwitch').props.checked, false, 'late defaults cannot replace admitted metadata after a failed upload')
  assert.equal(form.values.name, adopted.name)
  adoptedModal.unmount(); defaults = undefined
  console.log('PASS late defaults after failed existing-directory upload retain authoritative metadata')

  const MemoryModelConfig = loadComponent('../app/components/project/MemoryModelConfig.tsx', 'MemoryModelConfig')
  for (const action of ['normalize-only', 'real-model-edit', 'disable-memory']) {
    const gate = deferred<any>()
    defaults = gate.promise
    const modal = new Fixture(NewProjectModal, { open: true, onClose() {}, onCreated() {} })
    modal.find('RadioGroup').props.onChange({ target: { value: 'vector' } }); modal.flush()
    const child = new Fixture(MemoryModelConfig, modal.find('MemoryModelConfig').props)
    modal.flush()
    child.update(modal.find('MemoryModelConfig').props)
    const normalized = { ...memoryModelDefaults, memory_embed_provider_id: eligibleProviders[0].id }
    assert.deepEqual(modal.find('MemoryModelConfig').props.value, normalized,
      'The actual child automatically fills the provider before defaults arrive')
    if (action === 'real-model-edit') child.find('InputNumber').props.onChange(17)
    if (action === 'disable-memory') modal.find('MsaSwitch').props.onChange(false)
    const lateModels = { memory_llm_provider_id: 'late-llm', memory_llm_model: 'late-model',
      memory_embed_mode: 'provider', memory_embed_provider_id: 'late-embed', memory_embed_model: 'complete-default-embedding',
      memory_recall_top_k: 3 }
    gate.resolve({ ...settings, default_memory_enabled: true, default_memory_backend: 'vector', ...lateModels })
    await tick(); modal.flush()
    if (action === 'disable-memory') {
      assert.equal(modal.find('MsaSwitch').props.checked, false, 'Normalization does not permit defaults to reopen disabled memory')
      modal.find('MsaSwitch').props.onChange(true); modal.flush()
    }
    assert.deepEqual(modal.find('MemoryModelConfig').props.value,
      action === 'real-model-edit' ? { ...normalized, memory_recall_top_k: 17 } : lateModels,
      'Only actual user model edits protect the model group; normalization accepts complete late defaults')
    child.unmount(); modal.unmount(); defaults = undefined
    console.log(`PASS actual MemoryModelConfig normalization followed by ${action} and complete late defaults`)
  }

  for (const edited of ['enabled', 'backend', 'models', 'all']) {
    const gate = deferred<any>()
    defaults = gate.promise
    const modalProps = { open: true, onClose() {}, onCreated() {} }
    const modal = new Fixture(NewProjectModal, modalProps)
    const customModels = { memory_llm_provider_id: 'typed-provider', memory_llm_model: 'typed-model',
      memory_embed_mode: 'local', memory_embed_provider_id: null, memory_embed_model: 'typed-embedding', memory_recall_top_k: 17 }
    const lateModels = { memory_llm_provider_id: 'late-provider', memory_llm_model: 'late-model',
      memory_embed_mode: 'local', memory_embed_provider_id: null, memory_embed_model: 'late-embedding', memory_recall_top_k: 3 }
    if (edited !== 'enabled') {
      modal.find('RadioGroup').props.onChange({ target: { value: 'vector' } }); modal.flush()
      if (edited === 'models' || edited === 'all') modal.find('MemoryModelConfig').props.onChange(customModels)
      if (edited === 'backend' || edited === 'all') modal.find('RadioGroup').props.onChange({ target: { value: 'file' } })
    }
    if (edited === 'enabled' || edited === 'all') modal.find('MsaSwitch').props.onChange(false)
    // Do not render the last user edit before resolving defaults: the marker is synchronous.
    gate.resolve({ ...settings, default_memory_backend: 'vector', ...lateModels })
    await tick(); modal.flush()
    assert.equal(modal.find('MsaSwitch').props.checked, edited !== 'enabled' && edited !== 'all',
      'Late defaults cannot reopen explicitly disabled memory')
    if (!modal.find('MsaSwitch').props.checked) { modal.find('MsaSwitch').props.onChange(true); modal.flush() }
    assert.equal(modal.find('RadioGroup').props.value, edited === 'backend' || edited === 'all' ? 'file' : 'vector',
      'Each edited backend group is protected, including a choice equal to the initial value')
    if (modal.find('RadioGroup').props.value === 'file') {
      modal.find('RadioGroup').props.onChange({ target: { value: 'vector' } }); modal.flush()
    }
    assert.deepEqual(modal.find('MemoryModelConfig').props.value, edited === 'models' || edited === 'all' ? customModels : lateModels,
      'Only the edited model group is protected; untouched groups still initialize')

    const reopened = deferred<any>()
    defaults = reopened.promise
    modal.find('MsaSwitch').props.onChange(false); modal.flush()
    modal.update({ ...modalProps, open: false }); modal.update(modalProps)
    assert.equal(modal.find('MsaSwitch').props.checked, true, 'A new create lifetime seeds memory deterministically')
    assert.equal(modal.find('RadioGroup').props.value, 'file', 'A new form never inherits the previous backend')
    const nextModels = { ...lateModels, memory_llm_model: 'reopened-default-model', memory_recall_top_k: 9 }
    reopened.resolve({ ...settings, default_memory_enabled: false, default_memory_backend: 'vector', ...nextModels })
    await tick(); modal.flush()
    assert.equal(modal.find('MsaSwitch').props.checked, false, 'Reopening clears the enabled edit marker')
    modal.find('MsaSwitch').props.onChange(true); modal.flush()
    assert.equal(modal.find('RadioGroup').props.value, 'vector', 'Reopening clears the backend edit marker')
    assert.deepEqual(modal.find('MemoryModelConfig').props.value, nextModels, 'Reopening clears the models edit marker')
    modal.unmount(); defaults = undefined
    console.log(`PASS late create defaults protect ${edited} edits independently and reopen resets memory state and markers`)
  }

  for (const lifecycle of ['reopen', 'project-roundtrip', 'same-project']) {
    const oldDefaults = deferred<any>(), nextDefaults = deferred<any>()
    defaults = oldDefaults.promise
    const modalProps = { open: true, onClose() {}, onCreated() {} }
    const modal = new Fixture(NewProjectModal, modalProps)
    modal.find('RadioGroup').props.onChange({ target: { value: 'vector' } }); modal.flush()
    modal.find('MemoryModelConfig').props.onChange({ memory_llm_model: 'previous draft', memory_embed_mode: 'local' })
    modal.find('MsaSwitch').props.onChange(false); modal.flush()
    defaults = nextDefaults.promise
    if (lifecycle === 'reopen') {
      modal.update({ ...modalProps, open: false }); modal.update(modalProps)
    } else {
      globalThis.fetch = async () => envelope({ content: '' })
      const project = { id: 'defaults-edit-project', name: 'existing', memory_enabled: true, memory_backend: 'vector',
        memory_embed_mode: 'local', memory_llm_model: 'existing model' }
      modal.update({ ...modalProps, project }); await tick(); modal.flush()
      if (lifecycle === 'same-project') {
        modal.find('MemoryModelConfig').props.onChange({ memory_llm_model: 'same-project draft' })
        modal.find('MsaSwitch').props.onChange(false); modal.flush()
        const resets = form.resets
        modal.update({ ...modalProps, project: { ...project, name: 'external metadata', memory_llm_model: 'external model' } })
        assert.equal(modal.find('MsaSwitch').props.checked, false, 'Same-project metadata refresh does not reset the form')
        assert.equal(form.values.name, 'existing')
        assert.equal(form.resets, resets)
      } else modal.update(modalProps)
    }
    oldDefaults.resolve({ ...settings, default_memory_enabled: true, default_memory_backend: 'vector', memory_llm_model: 'stale defaults' })
    await tick(); modal.flush()
    if (lifecycle === 'same-project') {
      assert.equal(modal.find('MsaSwitch').props.checked, false)
      modal.find('MsaSwitch').props.onChange(true); modal.flush()
      assert.equal(modal.find('MemoryModelConfig').props.value.memory_llm_model, 'same-project draft')
      nextDefaults.resolve(settings)
    } else {
      assert.equal(modal.find('MsaSwitch').props.checked, true)
      assert.equal(modal.find('RadioGroup').props.value, 'file', 'The old defaults receipt cannot initialize the new form')
      nextDefaults.reject(new Error('defaults unavailable'))
      await tick(); modal.flush()
      modal.find('RadioGroup').props.onChange({ target: { value: 'vector' } }); modal.flush()
      assert.deepEqual(modal.find('MemoryModelConfig').props.value, memoryModelDefaults,
        'Failed new defaults retain deterministic model seeds, not the previous draft or project')
    }
    modal.unmount(); defaults = undefined
    console.log(`PASS create defaults ${lifecycle}: retired receipts ignored, deterministic fallback and same-project draft preservation`)
  }

  const defaultsGate = deferred<any>()
  defaults = defaultsGate.promise
  const projectGate = deferred<Response>(), projectEntered = deferred<void>()
  globalThis.fetch = async () => { projectEntered.resolve(); return projectGate.promise }
  const defaultsModal = new Fixture(NewProjectModal, { open: true, onClose() {}, onCreated() {} })
  form.setFieldsValue({ name: 'B defaults' })
  const defaultsSubmit = defaultsModal.find('Modal').props.onOk()
  await projectEntered.promise
  defaultsGate.resolve({ default_memory_enabled: false, default_memory_backend: 'vector' })
  await tick(); defaultsModal.flush()
  assert.equal(defaultsModal.find('MsaSwitch').props.checked, true, 'late defaults cannot mutate a frozen submission')
  projectGate.resolve(envelope({ id: 'defaults-project' }))
  await defaultsSubmit
  defaultsModal.unmount()
  defaults = undefined
  console.log('PASS late defaults do not change memory during submission')

  realUseOnProjectSettingsChanged = loadComponent('../app/lib/events.ts', 'useOnProjectSettingsChanged')
  const MemoryDocCard = loadComponent('../app/components/widgets/MemoryDocCard.tsx', 'MemoryDocCard')
  const memoryButton = (card: Fixture, label: string) => {
    const button = nodes(card.tree).find(node => node.type === 'Button' && node.props.children === label)
    assert.ok(button, `missing memory button ${label}`)
    return button.props
  }
  const memoryChanged = (projectId: string) => window.dispatchEvent(new CustomEvent('msa:project-settings-changed', {
    detail: { kind: 'memory', scopes: [`project:${projectId}`] }
  }))
  const memoryFixture = async (id: string, enabled = true) => {
    memoryNotices.length = 0
    const project = { id, memory_enabled: enabled, memory_backend: 'file' }
    const requests: { path: string; method: string; content?: string; expected?: string }[] = []
    const reads: ReturnType<typeof deferred<Response>>[] = []
    const writes: ReturnType<typeof deferred<Response>>[] = []
    let baseline = 'stored baseline'
    globalThis.fetch = async (url, init) => {
      const path = new URL(String(url), 'http://fixture').pathname
      assert.match(path, /^\/api\/projects\/[^/]+\/memory\/doc$/)
      const method = init?.method ?? 'GET'
      const body = init?.body ? JSON.parse(String(init.body)) : undefined
      requests.push({ path, method, content: body?.content, expected: body?.expected_content })
      return (method === 'PUT' ? writes.shift() : reads.shift())?.promise ?? envelope({ content: baseline })
    }
    const card = new Fixture(MemoryDocCard, { project })
    await tick(); card.flush()
    const open = () => { card.find('WidgetCard').props.onEdit(); card.flush() }
    const type = (text: string) => { card.find('CodeEditor').props.onChange(text); card.flush() }
    const update = (next: typeof project) => card.update({ project: next })
    return { card, project, requests, reads, writes, open, type, update, baseline(text: string) { baseline = text } }
  }

  for (const draft of ['unsaved memory', '']) {
    const owner = await memoryFixture(`memory-toggle-${draft ? 'text' : 'empty'}`)
    const { card, project, requests } = owner
    owner.open(); owner.type(draft)
    const oldChange = card.find('CodeEditor').props.onChange
    const oldSave = memoryButton(card, dict.widgets.save).onClick
    const oldClose = card.find('Drawer').props.onClose
    if (!draft) { oldClose(); card.flush() }
    owner.update({ ...project, memory_enabled: false })
    const before = requests.length
    memoryChanged(project.id)
    oldChange('stale disabled edit'); await oldSave(); oldClose(); card.flush()
    assert.equal(requests.length, before, 'disabled callbacks and memory events never request')
    assert.equal(nodes(card.tree).some(node => node.type === 'Drawer'), false)
    owner.baseline('external baseline')
    owner.update(project); await tick(); card.flush(); owner.open()
    assert.equal(card.find('CodeEditor').props.value, draft, 'same-project re-enable preserves even an empty dirty draft')
    const resumed = requests.length
    oldChange('stale resumed edit'); await oldSave(); oldClose(); card.flush()
    assert.equal(requests.length, resumed, 'retired save cannot request after re-enable')
    assert.equal(card.find('Drawer').props.open, true, 'retired close cannot close the restored drawer')
    assert.equal(card.find('CodeEditor').props.value, draft)
    memoryButton(card, dict.widgets.cancel).onClick(); card.flush(); owner.open()
    assert.equal(card.find('CodeEditor').props.value, draft, 'Cancel is not discard')
    memoryButton(card, dict.resources.jsonReset).onClick(); card.flush()
    assert.equal(card.find('CodeEditor').props.value, 'external baseline', 'Reset explicitly discards against the latest baseline')
    assert.equal(memoryButton(card, dict.widgets.save).disabled, true)
    card.find('Drawer').props.onClose(); card.flush(); owner.open()
    assert.equal(card.find('CodeEditor').props.value, 'external baseline')
    owner.type('saved after resume')
    await memoryButton(card, dict.widgets.save).onClick(); card.flush()
    assert.equal(requests.filter(request => request.method === 'PUT').at(-1)?.content, 'saved after resume', 'restored editing identity can save')
    assert.equal(card.find('Drawer').props.open, false)
    assert.deepEqual(memoryNotices, [dict.widgets.memorySaved])
    card.unmount()
    console.log(`PASS real MemoryDocCard disable/re-enable: ${draft ? 'text' : 'empty'} draft, stale callbacks, Cancel, explicit Reset and restored save`)
  }

  const disabledMemory = await memoryFixture('memory-initially-off', false)
  memoryChanged(disabledMemory.project.id); await tick(); disabledMemory.card.flush()
  assert.deepEqual(disabledMemory.requests, [], 'initially disabled memory has no background requests')
  disabledMemory.update({ ...disabledMemory.project, memory_enabled: true })
  await tick(); disabledMemory.card.flush(); disabledMemory.open()
  assert.equal(disabledMemory.card.find('CodeEditor').props.value, 'stored baseline')
  disabledMemory.card.unmount()
  console.log('PASS real MemoryDocCard initially disabled: no reads until enabled')

  const refreshedMemory = await memoryFixture('memory-external-refresh')
  refreshedMemory.open(); refreshedMemory.type('keep local draft')
  refreshedMemory.card.find('Drawer').props.onClose(); refreshedMemory.card.flush()
  const lateRefresh = deferred<Response>()
  refreshedMemory.reads.push(lateRefresh); memoryChanged(refreshedMemory.project.id)
  refreshedMemory.open()
  lateRefresh.resolve(envelope({ content: 'latest external baseline' }))
  await tick(); refreshedMemory.card.flush()
  assert.equal(refreshedMemory.card.find('CodeEditor').props.value, 'keep local draft', 'late refresh updates only the baseline')
  assert.equal(refreshedMemory.card.find('Markdown').props.content, 'latest external baseline')
  memoryButton(refreshedMemory.card, dict.resources.jsonReset).onClick(); refreshedMemory.card.flush()
  assert.equal(refreshedMemory.card.find('CodeEditor').props.value, 'latest external baseline')
  refreshedMemory.card.unmount()
  console.log('PASS real MemoryDocCard late refresh after Cancel/reopen preserves draft and updates Reset baseline')

  for (const scenario of ['disabled', 're-enabled', 'project', 'project-roundtrip', 'unmount']) {
    const owner = await memoryFixture(`memory-late-read-${scenario}`)
    const { card, project } = owner
    owner.open(); owner.type('A local draft')
    const late = deferred<Response>()
    owner.reads.push(late); memoryChanged(project.id); card.flush()
    if (scenario === 'unmount') card.unmount()
    else if (scenario.startsWith('project')) {
      owner.baseline('B baseline'); owner.update({ ...project, id: `${project.id}-B` })
      await tick(); card.flush(); owner.open(); owner.type('B local draft')
      if (scenario === 'project-roundtrip') {
        owner.baseline('new A baseline'); owner.update(project); await tick(); card.flush(); owner.open()
        assert.equal(card.find('CodeEditor').props.value, 'new A baseline', 'project changes discard the other scope draft')
        owner.type('new A draft')
      }
    } else {
      owner.update({ ...project, memory_enabled: false })
      if (scenario === 're-enabled') {
        owner.baseline('re-enabled baseline'); owner.update(project); await tick(); card.flush(); owner.open()
      }
    }
    late.resolve(envelope({ content: 'stale A read' })); await tick()
    if (scenario !== 'unmount') {
      card.flush()
      if (scenario !== 'disabled') {
        assert.equal(card.find('CodeEditor').props.value, scenario === 'project' ? 'B local draft' :
          scenario === 'project-roundtrip' ? 'new A draft' : 'A local draft')
        assert.notEqual(card.find('Markdown').props.content, 'stale A read')
      } else {
        owner.update(project); await tick(); card.flush(); owner.open()
        assert.equal(card.find('CodeEditor').props.value, 'A local draft')
      }
      card.unmount()
    }
    assert.equal(card.writesAfterUnmount, 0)
    console.log(`PASS real MemoryDocCard late refresh isolation: ${scenario}`)
  }

  for (const scenario of ['current', 'newer-draft', 'cancel-reopen', 'cancel-reopen-unchanged', 'disabled', 'disabled-rejection',
    're-enabled', 'project', 'project-roundtrip', 'unmount', 'failure']) {
    const owner = await memoryFixture(`memory-late-save-${scenario}`)
    const { card, project, requests } = owner
    owner.open(); owner.type('submitted A draft')
    const late = deferred<Response>()
    owner.writes.push(late)
    const oldChange = card.find('CodeEditor').props.onChange
    const oldSave = memoryButton(card, dict.widgets.save).onClick
    const oldClose = card.find('Drawer').props.onClose
    const saving = oldSave(); card.flush()
    assert.equal(memoryButton(card, dict.widgets.save).loading, true)
    await oldSave()
    assert.equal(requests.filter(request => request.method === 'PUT').length, 1, 'pendingWrites prevents duplicate writes')
    if (scenario === 'newer-draft') owner.type('newer A draft')
    else if (scenario.startsWith('cancel-reopen')) {
      card.find('Drawer').props.onClose(); card.flush(); owner.open()
      assert.equal(card.find('CodeEditor').props.value, 'submitted A draft')
      assert.equal(memoryButton(card, dict.widgets.save).loading, true, 'reopening does not unlock pendingWrites')
      if (scenario === 'cancel-reopen') owner.type('reopened A draft')
    } else if (scenario === 'unmount') card.unmount()
    else if (scenario.startsWith('project')) {
      owner.baseline('B baseline'); owner.update({ ...project, id: `${project.id}-B` })
      await tick(); card.flush(); owner.open(); owner.type('B local draft')
      assert.equal(memoryButton(card, dict.widgets.save).loading, false, 'pending A write does not lock B')
      if (scenario === 'project-roundtrip') {
        owner.baseline('new A baseline'); owner.update(project); await tick(); card.flush(); owner.open()
        assert.equal(card.find('CodeEditor').props.value, 'new A baseline')
        assert.equal(memoryButton(card, dict.widgets.save).loading, true, 'returning to A still tracks its old write')
        owner.type('new A draft')
      }
    } else if (scenario.startsWith('disabled') || scenario === 're-enabled') {
      owner.update({ ...project, memory_enabled: false })
      const before = requests.length
      memoryChanged(project.id); oldChange('disabled stale edit'); await oldSave(); oldClose(); card.flush()
      assert.equal(requests.length, before)
      if (scenario === 're-enabled') {
        owner.baseline('re-enabled baseline'); owner.update(project); await tick(); card.flush(); owner.open()
        assert.equal(card.find('CodeEditor').props.value, 'submitted A draft')
        assert.equal(memoryButton(card, dict.widgets.save).loading, true)
        owner.type('restored new A draft')
      }
    }
    if (scenario === 'failure' || scenario === 'disabled-rejection')
      late.resolve(Response.json({ code: 400, message: 'memory disabled' }, { status: 400 }))
    else late.resolve(envelope({ content: 'stored submitted A draft' }))
    await saving; await tick()
    if (scenario !== 'unmount') {
      card.flush()
      if (scenario.startsWith('disabled')) {
        owner.update(project); await tick(); card.flush(); owner.open()
        assert.equal(card.find('CodeEditor').props.value, 'submitted A draft', 'disabled completion never discards the draft')
      } else if (scenario === 'current') {
        assert.equal(card.find('Drawer').props.open, false)
        assert.equal(card.find('Markdown').props.content, 'stored submitted A draft')
        owner.open()
        assert.equal(card.find('CodeEditor').props.value, 'stored submitted A draft', 'successful save retires the old draft identity')
      } else {
        assert.equal(card.find('Drawer').props.open, true, 'old completion cannot close a newer drawer')
        const expected = scenario === 'newer-draft' ? 'newer A draft' : scenario === 'cancel-reopen' ? 'reopened A draft' :
          scenario === 'project' ? 'B local draft' : scenario === 'project-roundtrip' ? 'new A draft' :
            scenario === 're-enabled' ? 'restored new A draft' : 'submitted A draft'
        assert.equal(card.find('CodeEditor').props.value, expected)
        assert.equal(card.find('Markdown').props.content, scenario === 'failure' ? 'stored baseline' :
          scenario === 'project' ? 'B baseline' : scenario === 'project-roundtrip' ? 'new A baseline' :
            scenario === 're-enabled' ? 're-enabled baseline' : 'stored submitted A draft')
        if (scenario !== 'newer-draft' && scenario !== 'failure') {
          const before = requests.length
          oldChange('stale after completion'); await oldSave(); oldClose(); card.flush()
          assert.equal(requests.length, before)
          assert.equal(card.find('Drawer').props.open, true)
          assert.equal(card.find('CodeEditor').props.value, expected)
        }
      }
      assert.equal(memoryButton(card, dict.widgets.save).loading, false, 'completion releases the current project write lock')
      card.unmount()
    }
    assert.deepEqual(memoryNotices, scenario === 'current' ? [dict.widgets.memorySaved] : [])
    assert.equal(card.writesAfterUnmount, 0)
    console.log(`PASS real MemoryDocCard late save lifecycle: ${scenario}`)
  }

  const interleavedMemory = await memoryFixture('memory-refresh-save-order')
  const staleRead = deferred<Response>(), storedWrite = deferred<Response>()
  interleavedMemory.open(); interleavedMemory.type('submitted draft')
  interleavedMemory.reads.push(staleRead); memoryChanged(interleavedMemory.project.id)
  interleavedMemory.card.flush()
  interleavedMemory.writes.push(storedWrite)
  const storing = memoryButton(interleavedMemory.card, dict.widgets.save).onClick()
  interleavedMemory.card.flush(); interleavedMemory.type('newer unsaved draft')
  storedWrite.resolve(envelope({ content: 'authoritative saved baseline' }))
  await storing; interleavedMemory.card.flush()
  staleRead.resolve(envelope({ content: 'pre-save baseline' }))
  await tick(); interleavedMemory.card.flush()
  assert.equal(interleavedMemory.card.find('Markdown').props.content, 'authoritative saved baseline', 'write invalidates an older refresh')
  assert.equal(interleavedMemory.card.find('CodeEditor').props.value, 'newer unsaved draft', 'write keeps newer editRevision')
  assert.equal(interleavedMemory.card.find('Drawer').props.open, true)
  assert.equal(memoryButton(interleavedMemory.card, dict.widgets.save).loading, false)
  assert.deepEqual(memoryNotices, [])
  interleavedMemory.card.unmount()
  console.log('PASS real MemoryDocCard interleaved refresh/save keeps authoritative baseline and newer draft')

  {
    documentConfirmations.length = 0
    const owner = await memoryFixture('memory-cas')
    owner.open(); owner.type('local memory draft')
    owner.baseline('external memory')
    memoryChanged(owner.project.id); await tick(); owner.card.flush()
    const rejected = deferred<Response>()
    owner.writes.push(rejected)
    const saving = memoryButton(owner.card, dict.widgets.save).onClick()
    rejected.resolve(Response.json({ code: 409, message: 'changed' }, { status: 409 }))
    await saving; owner.card.flush()
    assert.equal(owner.requests.find(request => request.method === 'PUT')?.expected, 'stored baseline',
      'a resource refresh cannot rebase a dirty memory draft')
    assert.equal(documentConfirmations.length, 1)
    assert.equal(owner.card.find('CodeEditor').props.value, 'local memory draft')
    const dialog = documentConfirmations[0]
    await dialog.onOk(); owner.card.flush()
    assert.equal(owner.requests.filter(request => request.method === 'PUT').at(-1)?.expected, 'external memory')
    assert.equal(documentConfirmations.length, 1, 'overwrite requires no second confirmation')
    assert.equal(owner.card.find('Drawer').props.open, false)
    owner.card.unmount()
    console.log('PASS memory CAS retains original baseline and confirms latest overwrite once')
  }
  {
    documentConfirmations.length = 0
    const owner = await memoryFixture('memory-cas-unmount')
    owner.open(); owner.type('local draft')
    const rejected = deferred<Response>()
    owner.writes.push(rejected)
    const saving = memoryButton(owner.card, dict.widgets.save).onClick()
    owner.card.unmount()
    const before = owner.requests.length
    rejected.resolve(Response.json({ code: 409, message: 'changed' }, { status: 409 }))
    await saving
    assert.equal(owner.requests.length, before, 'late conflict cannot issue a read after unmount')
    assert.equal(documentConfirmations.length, 0)
    assert.equal(owner.card.writesAfterUnmount, 0)
    console.log('PASS memory late conflict is inert after unmount')
  }

  {
    documentConfirmations.length = 0
    const owner = await memoryFixture('memory-cas-new-version')
    owner.open(); owner.type('local draft')
    owner.baseline('external A')
    const rejected = deferred<Response>()
    owner.writes.push(rejected)
    const saving = memoryButton(owner.card, dict.widgets.save).onClick()
    rejected.resolve(Response.json({ code: 409, message: 'changed' }, { status: 409 }))
    await saving; owner.card.flush()
    const dialog = documentConfirmations[0]
    const newer = deferred<Response>()
    owner.writes.push(newer)
    const overwriting = dialog.onOk()
    newer.resolve(Response.json({ code: 409, message: 'newer external version' }, { status: 409 }))
    await assert.rejects(overwriting, /newer external version/)
    owner.card.flush()
    assert.equal(owner.card.find('CodeEditor').props.value, 'local draft')
    assert.equal(owner.card.find('Drawer').props.open, true)
    assert.equal(documentConfirmations.length, 1, 'newer external writes are not retried without a new decision')
    const before = owner.requests.length
    owner.card.unmount()
    assert.equal(dialog.destroyed, true)
    await dialog.onOk()
    assert.equal(owner.requests.length, before, 'destroyed confirmation cannot write after unmount')
    console.log('PASS memory overwrite retains CAS for newer versions and orphaned dialogs')
  }

  const InstructionsCard = loadComponent('../app/components/widgets/InstructionsCard.tsx', 'InstructionsCard')
  {
    documentConfirmations.length = 0
    const requests: any[] = []
    let stored = 'instruction A'
    globalThis.fetch = async (_url, init) => {
      const body = init?.body ? JSON.parse(String(init.body)) : null
      requests.push({ method: init?.method ?? 'GET', body })
      if (init?.method === 'PUT') {
        if (body.expected_content !== stored) return Response.json({ code: 409, message: 'changed' }, { status: 409 })
        stored = body.content.trim()
      }
      return envelope({ content: stored })
    }
    const card = new Fixture(InstructionsCard, { scope: 'project:instruction-cas' })
    await tick(); card.flush()
    await card.find('MsaTextArea').props.onBlur()
    assert.equal(requests.filter(request => request.method === 'PUT').length, 0, 'untouched blur is read-only')
    const oldBlur = card.find('MsaTextArea').props.onBlur
    card.find('MsaTextArea').props.onChange({ target: { value: 'instruction B' } }); card.flush()
    stored = 'external instruction C'
    window.dispatchEvent(new CustomEvent('msa:project-settings-changed', {
      detail: { kind: 'instructions', scopes: ['project:instruction-cas'] }
    }))
    await tick(); card.flush()
    assert.equal(card.find('MsaTextArea').props.value, 'instruction B')
    await card.find('MsaTextArea').props.onBlur(); card.flush()
    assert.equal(requests.find(request => request.method === 'PUT').body.expected_content, 'instruction A')
    assert.equal(documentConfirmations.length, 1)
    await documentConfirmations[0].onOk(); documentConfirmations[0].afterClose(); card.flush()
    assert.equal(stored, 'instruction B')
    assert.equal(requests.filter(request => request.method === 'PUT').at(-1).body.expected_content, 'external instruction C')
    card.update({ scope: 'project:other-instruction' }); await tick(); card.flush()
    card.update({ scope: 'project:instruction-cas' }); await tick(); card.flush()
    const before = requests.length
    await oldBlur()
    assert.equal(requests.length, before, 'A-to-B-to-A does not revive old blur callbacks')
    card.unmount()
    console.log('PASS instructions untouched blur, frozen CAS, single overwrite and scope lifetime')
  }
  {
    const requests: any[] = []
    let stored = 'A'
    const gate = deferred<Response>()
    let first = true
    globalThis.fetch = async (_url, init) => {
      const body = init?.body ? JSON.parse(String(init.body)) : null
      requests.push({ method: init?.method ?? 'GET', body })
      if (init?.method === 'PUT') {
        if (first) { first = false; return gate.promise }
        stored = body.content
      }
      return envelope({ content: stored })
    }
    const card = new Fixture(InstructionsCard, { scope: 'project:instruction-pending' })
    await tick(); card.flush()
    card.find('MsaTextArea').props.onChange({ target: { value: 'B' } }); card.flush()
    const saving = card.find('MsaTextArea').props.onBlur(); card.flush()
    card.find('MsaTextArea').props.onChange({ target: { value: 'C' } }); card.flush()
    await card.find('MsaTextArea').props.onBlur()
    stored = 'B'; gate.resolve(envelope({ content: 'B' }))
    await saving; await tick(); card.flush(); await tick(); card.flush()
    const writes = requests.filter(request => request.method === 'PUT')
    assert.deepEqual(writes.map(request => [request.body.content, request.body.expected_content]), [['B', 'A'], ['C', 'B']])
    assert.equal(card.find('MsaTextArea').props.value, 'C')
    card.unmount()
    console.log('PASS instructions pending save retains newer draft and rebases only on own successful write')
  }

  for (const scenario of ['switch', 'roundtrip', 'old-failure', 'current-failure', 'refocused', 'untouched']) {
    const firstScope = `project:instruction-loading-${scenario}-A`
    const secondScope = `project:instruction-loading-${scenario}-B`
    const scopes = scenario === 'roundtrip' ? [firstScope, secondScope, firstScope] : [firstScope, secondScope]
    const stored = new Map([[firstScope, 'baseline A'], [secondScope, 'baseline B']])
    const reads: { scope: string; gate: ReturnType<typeof deferred<Response>> }[] = []
    const writes: { scope: string; content: string; expected_content: string }[] = []
    globalThis.fetch = async (url, init) => {
      const scope = new URL(String(url), 'http://fixture').searchParams.get('scope')!
      if (init?.method === 'PUT') {
        const body = JSON.parse(String(init.body))
        writes.push({ scope, ...body })
        assert.equal(body.expected_content, stored.get(scope))
        stored.set(scope, body.content)
        return envelope({ content: body.content })
      }
      const gate = deferred<Response>()
      reads.push({ scope, gate })
      return gate.promise
    }
    const card = new Fixture(InstructionsCard, { scope: firstScope })
    await tick()
    const retired = [card.find('MsaTextArea').props]
    await retired[0].onBlur()
    for (const scope of scopes.slice(1)) {
      card.update({ scope }); await tick()
      if (scope !== scopes.at(-1) || retired.length < scopes.length - 1) retired.push(card.find('MsaTextArea').props)
    }
    assert.deepEqual(reads.map(read => read.scope), scopes)
    const currentScope = scopes.at(-1)!
    const draft = 'typed while current project is loading'
    if (scenario !== 'untouched') {
      card.find('MsaTextArea').props.onChange({ target: { value: draft } }); card.flush()
      assert.equal(card.find('MsaTextArea').props.value, draft, 'new-scope input is accepted before its first GET returns')
      await card.find('MsaTextArea').props.onBlur()
      if (scenario === 'refocused') card.find('MsaTextArea').props.onFocus()
    }
    for (const callback of retired) {
      callback.onChange({ target: { value: 'retired input' } })
      await callback.onBlur()
    }
    card.flush()
    assert.equal(card.find('MsaTextArea').props.value, scenario === 'untouched' ? '' : draft)
    assert.equal(writes.length, 0, 'no write is allowed before the current baseline is known')
    for (const read of reads.slice(0, scopes.length - 1)) {
      read.gate.resolve(scenario === 'old-failure'
        ? Response.json({ code: 500, message: 'old read failed' }, { status: 500 })
        : envelope({ content: stored.get(read.scope) }))
    }
    await tick(); card.flush()
    assert.equal(card.find('MsaTextArea').props.value, scenario === 'untouched' ? '' : draft, 'retired loads cannot replace current input')
    const currentRead = reads[scopes.length - 1]
    if (scenario === 'current-failure') {
      currentRead.gate.resolve(Response.json({ code: 500, message: 'current read failed' }, { status: 500 }))
      await tick(); card.flush()
      assert.equal(card.find('MsaTextArea').props.value, draft)
      assert.equal(writes.length, 0)
      window.dispatchEvent(new CustomEvent('msa:project-settings-changed', {
        detail: { kind: 'instructions', scopes: [currentScope] }
      }))
      await tick()
      reads.at(-1)!.gate.resolve(envelope({ content: stored.get(currentScope) }))
    } else currentRead.gate.resolve(envelope({ content: stored.get(currentScope) }))
    await tick(); card.flush(); await tick(); card.flush()
    if (scenario === 'refocused' || scenario === 'untouched') {
      assert.equal(writes.length, 0, 'a retired blur or a refocused input cannot trigger a save')
      if (scenario === 'refocused') { await card.find('MsaTextArea').props.onBlur(); card.flush() }
    }
    if (scenario !== 'untouched') {
      assert.deepEqual(writes, [{ scope: currentScope, content: draft,
        expected_content: currentScope === firstScope ? 'baseline A' : 'baseline B' }])
      assert.equal(card.find('MsaTextArea').props.value, draft)
      assert.equal(stored.get(currentScope), draft)
    }
    card.unmount()
    console.log(`PASS instructions initial-load project lifetime: ${scenario}`)
  }

  const PersonalizationSettings = loadComponent('../app/routes/settings/personalization.tsx', 'default')
  {
    documentConfirmations.length = 0
    const requests: any[] = []
    let instruction = 'instruction baseline'
    let profile = { ...personalizationInitial.profile }
    globalThis.fetch = async (url, init) => {
      const path = new URL(String(url), 'http://fixture').pathname
      const body = init?.body ? JSON.parse(String(init.body)) : null
      requests.push({ path, method: init?.method ?? 'GET', body })
      if (path === '/api/instructions') {
        if (init?.method === 'PUT') {
          if (body.expected_content !== instruction) return Response.json({ code: 409, message: 'changed' }, { status: 409 })
          instruction = body.content.trim()
        }
        return envelope({ content: instruction })
      }
      if (path === '/api/profile') {
        if (init?.method === 'PUT') profile = { ...profile, ...body }
        return envelope(profile)
      }
      throw new Error(`unexpected settings request: ${path}`)
    }
    const page = new Fixture(PersonalizationSettings, {})
    await tick(); page.flush()
    const fields = () => nodes(page.tree).filter(node => node.props.onBlur && node.props.onChange)
    for (const field of fields()) await field.props.onBlur()
    assert.equal(requests.filter(request => request.method === 'PUT').length, 0)
    fields()[0].props.onChange({ target: { value: 'local instruction' } }); page.flush()
    instruction = 'external instruction'
    window.dispatchEvent(new CustomEvent('msa:project-settings-changed', { detail: { kind: 'instructions', scopes: ['global'] } }))
    await tick(); page.flush()
    assert.equal(fields()[0].props.value, 'local instruction')
    await fields()[0].props.onBlur(); page.flush()
    assert.equal(requests.find(request => request.path === '/api/instructions' && request.method === 'PUT').body.expected_content,
      'instruction baseline')
    assert.equal(documentConfirmations.length, 1)
    await documentConfirmations[0].onOk(); documentConfirmations[0].afterClose(); page.flush()
    assert.equal(instruction, 'local instruction')
    fields()[2].props.onChange({ target: { value: 'new description' } }); page.flush()
    await fields()[2].props.onBlur(); page.flush()
    assert.deepEqual(requests.find(request => request.path === '/api/profile' && request.method === 'PUT').body,
      { description: 'new description' }, 'profile changes remain field-level')
    page.unmount()
    console.log('PASS personalization untouched blur, frozen instruction CAS and field-only profile writes')
  }

  for (const field of ['agent_calls_user', 'description'] as const) {
    for (const scenario of ['success', 'failure', 'refresh', 'unblurred', 'refocused', 'other-draft', 'unmount']) {
      const baseline = personalizationInitial.profile[field]
      const otherField = field === 'agent_calls_user' ? 'description' : 'agent_calls_user'
      const writes: Partial<typeof personalizationInitial.profile>[] = []
      const gate = deferred<Response>()
      let stored = { ...personalizationInitial.profile }
      globalThis.fetch = async (url, init) => {
        const path = new URL(String(url), 'http://fixture').pathname
        if (path === '/api/instructions') return envelope(personalizationInitial.instruction)
        assert.equal(path, '/api/profile')
        if (init?.method === 'PUT') {
          const body = JSON.parse(String(init.body))
          writes.push(body)
          if (writes.length === 1) {
            if (scenario !== 'failure') stored = { ...stored, ...body }
            return gate.promise
          }
          stored = { ...stored, ...body }
        }
        return envelope(stored)
      }
      const page = new Fixture(PersonalizationSettings, {})
      const profileField = (name = field) => nodes(page.tree).filter(node => node.props.onBlur && node.props.onChange)[
        name === 'agent_calls_user' ? 1 : 2].props
      const type = (value: string, name = field) => {
        profileField(name).onChange({ target: { value } }); page.flush()
      }
      const refreshProfile = async () => {
        window.dispatchEvent(new CustomEvent('msa:project-settings-changed', {
          detail: { kind: 'profile', scopes: ['global'] }
        }))
        await tick(); page.flush()
      }
      await tick(); page.flush()
      profileField().onFocus?.()
      type('profile A')
      const saving = profileField().onBlur(); page.flush(); await tick()
      profileField().onFocus?.()
      type(baseline)
      if (scenario !== 'unblurred') await profileField().onBlur()
      assert.deepEqual(writes, [{ [field]: 'profile A' }], 'a pending blur must wait, not write concurrently')
      if (scenario === 'refresh') {
        await refreshProfile()
        assert.equal(profileField().value, baseline, 'refresh cannot clean a pending reverted field')
      }
      if (scenario === 'refocused') {
        profileField().onFocus?.()
        type('focused profile C')
      }
      if (scenario === 'other-draft') type('other unblurred draft', otherField)
      if (scenario === 'unmount') page.unmount()
      gate.resolve(scenario === 'failure'
        ? Response.json({ code: 500, message: 'write failed' }, { status: 500 })
        : envelope(stored))
      await saving; await tick()
      if (scenario !== 'unmount') {
        page.flush(); await tick(); page.flush(); await tick(); page.flush()
      }
      if (scenario === 'success' || scenario === 'refresh' || scenario === 'other-draft') {
        assert.deepEqual(writes, [{ [field]: 'profile A' }, { [field]: baseline }],
          'the blurred return to O must replay after A with only its own field')
        assert.equal(stored[field], baseline)
        assert.equal(profileField().value, baseline)
        if (scenario === 'other-draft') {
          assert.equal(stored[otherField], personalizationInitial.profile[otherField], 'replay cannot save another unblurred field')
          assert.equal(profileField(otherField).value, 'other unblurred draft', 'replay response preserves another field draft')
          await profileField(otherField).onBlur(); page.flush()
          assert.deepEqual(writes.at(-1), { [otherField]: 'other unblurred draft' })
        }
      } else {
        assert.equal(writes.length, 1, 'failure, unblurred edits, refocus and unmount cannot replay writes')
        if (scenario === 'failure') {
          assert.equal(stored[field], baseline)
          assert.equal(profileField().value, baseline)
          stored[field] = 'external after failure'
          await refreshProfile()
          assert.equal(profileField().value, stored[field], 'the failed unchanged revert becomes clean')
        }
        if (scenario === 'unblurred' || scenario === 'refocused') {
          assert.equal(profileField().value, scenario === 'unblurred' ? baseline : 'focused profile C')
          await profileField().onBlur(); page.flush()
          assert.deepEqual(writes[1], { [field]: profileField().value }, 'only a later real blur saves the current draft')
          assert.equal(stored[field], profileField().value)
        }
        assert.equal(page.writesAfterUnmount, 0)
      }
      if (scenario !== 'unmount') page.unmount()
      console.log(`PASS personalization ${field} pending blur replay: ${scenario}`)
    }
  }

  {
    const writes: Partial<typeof personalizationInitial.profile>[] = []
    const gate = deferred<Response>()
    let stored = { ...personalizationInitial.profile }
    globalThis.fetch = async (url, init) => {
      const path = new URL(String(url), 'http://fixture').pathname
      if (path === '/api/instructions') return envelope(personalizationInitial.instruction)
      assert.equal(path, '/api/profile')
      if (init?.method === 'PUT') {
        const body = JSON.parse(String(init.body))
        writes.push(body)
        stored = { ...stored, ...body }
        if (writes.length === 1) return gate.promise
      }
      return envelope(stored)
    }
    const page = new Fixture(PersonalizationSettings, {})
    const fields = () => nodes(page.tree).filter(node => node.props.onBlur && node.props.onChange)
    await tick(); page.flush()
    fields()[1].props.onChange({ target: { value: 'name A' } }); page.flush()
    const nameSave = fields()[1].props.onBlur(); page.flush(); await tick()
    fields()[2].props.onChange({ target: { value: 'description B' } }); page.flush()
    const descriptionSave = fields()[2].props.onBlur(); page.flush(); await tick()
    fields()[1].props.onChange({ target: { value: personalizationInitial.profile.agent_calls_user } }); page.flush()
    await fields()[1].props.onBlur()
    assert.deepEqual(writes, [{ agent_calls_user: 'name A' }], 'the existing API FIFO still owns cross-field ordering')
    gate.resolve(envelope({ ...stored, agent_calls_user: 'name A' }))
    await nameSave; await tick(); page.flush()
    await descriptionSave; await tick(); page.flush(); await tick(); page.flush()
    assert.deepEqual(writes, [{ agent_calls_user: 'name A' }, { description: 'description B' },
      { agent_calls_user: personalizationInitial.profile.agent_calls_user }])
    assert.deepEqual(stored, { agent_calls_user: personalizationInitial.profile.agent_calls_user, description: 'description B' })
    page.unmount()
    console.log('PASS personalization cross-field FIFO precedes pending name blur replay')
  }

  {
    const MemoryModelConfig = loadComponent('../app/components/project/MemoryModelConfig.tsx', 'MemoryModelConfig')
    const config = new Fixture(MemoryModelConfig, {
      value: { ...memoryModelDefaults, memory_llm_provider_id: 'fixture-provider', memory_llm_model: 'O', memory_embed_mode: 'local' },
      onChange() {}
    })
    const modelNode = nodes(config.tree).find(node => typeof node.type === 'function' && node.props.onCommit)
    assert.ok(modelNode, 'render the actual private ModelInput, not a reimplementation')
    for (const scenario of ['untouched', 'edited', 'reverted', 'selected', 'selected-current', 'trimmed', 'blank', 'disabled']) {
      const commits: (string | null)[] = []
      let refreshes = 0
      let props = { ...modelNode.props, value: 'O', disabled: scenario === 'disabled',
        onCommit: (value: string | null) => { commits.push(value) }, refresh: () => { refreshes++ } }
      const input: Fixture = new Fixture(modelNode.type, props)
      const field = () => input.find('AutoComplete').props
      const type = (value: string) => { field().onChange(value); input.flush() }
      field().onFocus()
      assert.equal(refreshes, 1)
      if (scenario === 'untouched' || scenario === 'edited' || scenario === 'reverted') {
        if (scenario !== 'untouched') type('typed A')
        props = { ...props, value: 'N' }; input.update(props)
        if (scenario !== 'untouched') assert.equal(field().value, 'typed A')
        assert.deepEqual(commits, [], 'external updates and typing do not save anything')
        if (scenario === 'reverted') type('O')
      } else if (scenario === 'selected' || scenario === 'selected-current') {
        const selected = scenario === 'selected' ? 'selected S' : 'O'
        type(selected)
        field().onSelect(selected); input.flush()
        assert.deepEqual(commits, scenario === 'selected' ? ['selected S'] : [])
        // Do not acknowledge through props: select followed by blur must commit once even with a slow parent.
      } else type(scenario === 'blank' ? '   ' : '  trimmed model  ')
      field().onBlur(); input.flush()
      const expected = scenario === 'untouched' || scenario === 'selected-current' || scenario === 'disabled' ? [] :
        scenario === 'edited' ? ['typed A'] : scenario === 'reverted' ? ['O'] :
          scenario === 'selected' ? ['selected S'] : scenario === 'blank' ? [null] : ['trimmed model']
      assert.deepEqual(commits, expected)
      if (scenario === 'untouched') assert.equal(field().value, 'N', 'an unedited field follows the external model')
      field().onFocus(); field().onBlur(); input.flush()
      assert.deepEqual(commits, expected, 'another untouched focus/blur never re-commits a previously selected or typed model')
      input.unmount()
      console.log(`PASS actual memory ModelInput edit ownership and single commit: ${scenario}`)
    }
    config.unmount()
  }

  for (const kind of ['project', 'global']) {
    for (const scenario of ['success', 'failure', 'refresh', 'unblurred', 'refocused', 'conflict', 'unmount', 'scope']) {
      if (kind === 'global' && scenario === 'scope') continue
      documentConfirmations.length = 0
      const baseline = personalizationInitial.instruction.content
      const writes: { content: string; expected_content: string }[] = []
      const gate = deferred<Response>()
      let stored = baseline
      globalThis.fetch = async (url, init) => {
        const path = new URL(String(url), 'http://fixture').pathname
        if (path === '/api/profile') return envelope(personalizationInitial.profile)
        assert.equal(path, '/api/instructions')
        if (init?.method === 'PUT') {
          const body = JSON.parse(String(init.body))
          writes.push(body)
          if (writes.length === 1) {
            assert.equal(body.expected_content, baseline)
            if (scenario === 'conflict') stored = 'external C'
            else if (scenario !== 'failure') stored = body.content
            return gate.promise
          }
          if (body.expected_content !== stored) return Response.json({ code: 409, message: 'changed' }, { status: 409 })
          stored = body.content
        }
        return envelope({ content: stored })
      }
      const scope = `project:instruction-revert-${scenario}`
      const editor = new Fixture(kind === 'project' ? InstructionsCard : PersonalizationSettings, { scope })
      const field = () => editor.find('MsaTextArea').props
      const type = (value: string) => { field().onChange({ target: { value } }); editor.flush() }
      const refresh = async () => {
        window.dispatchEvent(new CustomEvent('msa:project-settings-changed', {
          detail: { kind: 'instructions', scopes: [kind === 'project' ? scope : 'global'] }
        }))
        await tick(); editor.flush()
      }
      await tick(); editor.flush()
      type('instruction B')
      const saving = field().onBlur(); editor.flush(); await tick()
      type(baseline)
      if (scenario !== 'unblurred') await field().onBlur()
      assert.equal(writes.length, 1, 'a pending blur does not issue a parallel write')
      if (scenario === 'refresh') {
        await refresh()
        assert.equal(field().value, baseline, 'a pending return to the old baseline remains a draft')
      }
      if (scenario === 'refocused') {
        field().onFocus()
        type('focused C')
      }
      if (scenario === 'unmount') editor.unmount()
      if (scenario === 'scope') { editor.update({ scope: 'project:other-revert' }); await tick(); editor.flush() }
      gate.resolve(scenario === 'failure'
        ? Response.json({ code: 500, message: 'write failed' }, { status: 500 })
        : scenario === 'conflict'
          ? Response.json({ code: 409, message: 'changed' }, { status: 409 })
          : envelope({ content: 'instruction B' }))
      await saving; await tick()
      if (scenario !== 'unmount') { editor.flush(); await tick(); editor.flush(); await tick(); editor.flush() }
      if (scenario === 'success' || scenario === 'refresh') {
        assert.deepEqual(writes.map(body => [body.content, body.expected_content]),
          [['instruction B', baseline], [baseline, 'instruction B']])
        assert.equal(stored, baseline)
        assert.equal(field().value, baseline)
      } else if (scenario === 'conflict') {
        assert.deepEqual(writes.map(body => [body.content, body.expected_content]),
          [['instruction B', baseline], [baseline, baseline]])
        assert.equal(documentConfirmations.length, 1, 'a newer external version still requires an overwrite decision')
        assert.equal(field().value, baseline)
        await documentConfirmations[0].onOk(); documentConfirmations[0].afterClose(); editor.flush()
        assert.equal(writes.at(-1)?.expected_content, 'external C')
        assert.equal(stored, baseline)
      } else {
        assert.equal(writes.length, 1, 'failure, focused typing and retirement must not replay writes')
        if (scenario === 'failure') {
          assert.equal(stored, baseline)
          assert.equal(field().value, baseline)
          stored = 'external after failure'
          await refresh()
          assert.equal(field().value, stored, 'a failed write leaves an unchanged reverted draft clean')
        }
        if (scenario === 'unblurred' || scenario === 'refocused') {
          assert.equal(field().value, scenario === 'unblurred' ? baseline : 'focused C')
          await field().onBlur(); editor.flush()
          assert.equal(writes.length, 2, 'only a subsequent real blur saves focused typing')
          assert.equal(writes[1].expected_content, 'instruction B')
          assert.equal(stored, field().value)
        }
        assert.equal(editor.writesAfterUnmount, 0)
      }
      if (scenario !== 'unmount') editor.unmount()
      console.log(`PASS ${kind} instruction return-to-baseline during pending save: ${scenario}`)
    }
  }
} finally {
  clearTimeout(timeout)
  globalThis.fetch = originalFetch
  if (originalDocument) Object.defineProperty(globalThis, 'document', originalDocument)
  else Reflect.deleteProperty(globalThis, 'document')
  if (originalWindow) Object.defineProperty(globalThis, 'window', originalWindow)
  else Reflect.deleteProperty(globalThis, 'window')
  if (originalStorage) Object.defineProperty(globalThis, 'sessionStorage', originalStorage)
  else Reflect.deleteProperty(globalThis, 'sessionStorage')
  if (originalCancelAnimationFrame) Object.defineProperty(globalThis, 'cancelAnimationFrame', originalCancelAnimationFrame)
  else Reflect.deleteProperty(globalThis, 'cancelAnimationFrame')
}
