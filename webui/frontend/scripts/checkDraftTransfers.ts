import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import ts from 'typescript'
import * as draftStore from '../app/lib/composerDraft'
import type { ComposerDraft } from '../app/lib/composerDraft'
import { ApiError, api, describeFailure } from '../app/lib/api'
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
const hostEffects = { revalidations: 0, urlChanges: 0, historyChanges: 0 }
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
      App: { useApp: () => ({ message: { error() {}, warning() {} } }) },
      Input: { TextArea: 'TextArea' },
      Radio: { Group: 'RadioGroup' }, Button: 'Button', Modal: 'Modal', Tooltip: 'Tooltip',
      Dropdown: 'Dropdown', Typography: { Text: 'TypographyText' }
    }
    if (id === '~/lib/api' || id === './api') return { api, ApiError, describeFailure }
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
    if (id === '~/lib/events' || id === './events') return new Proxy({}, { get: (_target, key) => () => {
      if (key === 'dispatchUrlChange') hostEffects.urlChanges++
    } })
    if (id === '~/lib/clientId') return { clientId: () => crypto.randomUUID() }
    if (id === '~/lib/hosted') return { useHosted: () => false }
    if (id === '~/lib/dropFiles') return { collectDroppedFiles: () => { dropCalls++; return dropped } }
    if (id === 'react-router') return {
      useNavigate: () => () => {}, useRevalidator: () => ({ revalidate() { hostEffects.revalidations++ } }), useRouteLoaderData: () => appData,
      useLocation: () => ({ state: null })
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
      MEMORY_MODEL_DEFAULTS: { memory_llm_provider_id: null, memory_llm_model: null, memory_embed_mode: 'local', memory_embed_provider_id: null, memory_embed_model: null, memory_recall_top_k: null },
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
    assert.equal(writes[0].memory_enabled, true)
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
      assert.equal(updates, editing ? 1 : 0)
      if (!editing) {
        const location = nodes(modal.tree).find(node => node.type === 'FormItem' && node.props.name === 'local_path')!
        assert.equal(location.props.children.props.readOnly, true)
      }
      retry = true
      await modal.find('Modal').props.onOk()
      modal.flush()
      assert.equal(callbacks, 1)
      assert.equal(creates, editing ? 0 : 1, 'retry never creates a second project')
      assert.equal(updates, editing ? 2 : 1)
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
