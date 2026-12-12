import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { readFile } from 'node:fs/promises'

const require = createRequire(import.meta.url)
const { build } = require(require.resolve('esbuild', { paths: [require.resolve('vite')] }))
const globals = globalThis as any
const hooks: any[] = []
let cursor = 0
let effects: (() => void)[] = []
let closed = 0
let delayed = false
const writes: { projectId: string; path: string; content: string; expectedVersion: string }[] = []
const pending: (() => void)[] = []
const pendingReads: (() => void)[] = []
const confirmations: any[] = []
let delayReads = false
let delayWriteResponse = false
let failWrites = false
let failReads = false
const notices: string[] = []
const readOptions: any[] = []
const pendingResponses: (() => void)[] = []
let reads = 0
const versionOf = (content: string | undefined) => `digest:${content}`
const disk = new Map([['A/one.txt', 'A'], ['A/two.txt', 'A'], ['B/one.txt', 'A']])
const guard = { current: null as null | (() => boolean) }
const same = (a: any[], b: any[]) => a.length === b.length && a.every((v, i) => Object.is(v, b[i]))
const memo = (factory: () => any, deps: any[]) => {
  const i = cursor++
  if (!hooks[i] || !same(hooks[i].deps, deps)) hooks[i] = { deps, value: factory() }
  return hooks[i].value
}
const harness = {
  useState(initial: any) {
    const i = cursor++
    if (!(i in hooks)) hooks[i] = typeof initial === 'function' ? initial() : initial
    return [hooks[i], (value: any) => { hooks[i] = typeof value === 'function' ? value(hooks[i]) : value }]
  },
  useRef: (initial: any) => memo(() => ({ current: initial }), []),
  useMemo: memo,
  useCallback: (callback: any, deps: any[]) => memo(() => callback, deps),
  useEffect(callback: () => void, deps?: any[]) {
    const i = cursor++
    if (!hooks[i] || !deps || !same(hooks[i].deps, deps)) {
      const previous = hooks[i]
      hooks[i] = { deps: deps ?? [] }
      effects.push(() => { previous?.cleanup?.(); hooks[i].cleanup = callback() })
    }
  },
  jsx: (type: any, props: any) => ({ type, props }),
  confirmations,
  notices,
  saveSelected: null as null | ((quiet?: boolean) => Promise<boolean>),
  confirm(value: any) {
    const dialog = {
      ...value,
      destroyed: false,
      destroy() { dialog.destroyed = true },
      onCancel() { value.onCancel?.(); dialog.destroy() },
      async onOk() { await value.onOk?.(); dialog.destroy() }
    }
    confirmations.push(dialog)
    return dialog
  },
  onWorkspaceChanged: null as null | (() => void),
  api: {
    async getWorkspaceFile(projectId: string, path: string, options?: any) {
      reads++
      readOptions.push(options)
      const content = disk.get(`${projectId}/${path}`)
      if (delayReads) await new Promise<void>((resolve) => pendingReads.push(resolve))
      if (failReads) throw new Error('read failed')
      return { project_id: projectId, path, kind: 'file', content, version: versionOf(content) }
    },
    async putWorkspaceFile(projectId: string, path: string, content: string, expectedVersion: string) {
      writes.push({ projectId, path, content, expectedVersion })
      if (delayed) await new Promise<void>((resolve) => pending.push(resolve))
      if (failWrites) throw new Error('write failed')
      const key = `${projectId}/${path}`
      if (expectedVersion !== versionOf(disk.get(key)))
        throw Object.assign(new Error('conflict'), { status: 409 })
      disk.set(key, content)
      if (delayWriteResponse) await new Promise<void>((resolve) => pendingResponses.push(resolve))
      return { project_id: projectId, path, kind: 'file', version: versionOf(content) }
    },
    async moveWorkspaceFile(projectId: string, src: string, dest: string) {
      for (const [key, content] of [...disk]) {
        if (key !== `${projectId}/${src}` && !key.startsWith(`${projectId}/${src}/`)) continue
        disk.delete(key)
        disk.set(`${projectId}/${dest}${key.slice(`${projectId}/${src}`.length)}`, content)
      }
    },
    workspaceFileRawUrl: () => ''
  }
}
globals.__railHarness = harness
const windowEvents = new Map<string, (event: any) => void>()
globals.window = {
  addEventListener(name: string, listener: any) { windowEvents.set(name, listener) },
  removeEventListener(name: string, listener: any) { if (windowEvents.get(name) === listener) windowEvents.delete(name) },
  setInterval, clearInterval
}
globals.document = { addEventListener() {}, removeEventListener() {}, visibilityState: 'visible' }
const output = await build({
  entryPoints: ['app/components/session/SessionRightRail.tsx'], bundle: true, write: false,
  format: 'esm', platform: 'node', jsx: 'automatic',
  plugins: [{ name: 'rail-fixtures', setup(builder: any) {
    builder.onResolve({ filter: /^(react|antd|~\/|\.\.\/common\/)/ }, (args: any) => ({ path: args.path, namespace: 'fixture' }))
    builder.onLoad({ filter: /SessionRightRail\.tsx$/ }, async ({ path }: { path: string }) => {
      // Expose the real quiet-save callback only in the fixture, without duplicating its implementation.
      const source = await readFile(path, 'utf8')
      const anchor = '  // ---- Unsaved buffers vs. closing the rail ----'
      assert.ok(source.includes(anchor))
      return { contents: source.replace(anchor, `  globalThis.__railHarness.saveSelected = saveSelected\n${anchor}`), loader: 'tsx' }
    })
    builder.onLoad({ filter: /.*/, namespace: 'fixture' }, ({ path }: { path: string }) => {
      let contents: string
      if (path === 'react') contents = 'export const {useState,useRef,useMemo,useCallback,useEffect}=globalThis.__railHarness; export const useLayoutEffect=useEffect'
      else if (path === 'react/jsx-runtime') contents = 'export const {jsx}=globalThis.__railHarness; export const jsxs=jsx; export const Fragment="Fragment"'
      else if (path === 'antd') contents = 'export const App={useApp:()=>({message:{error(value){globalThis.__railHarness.notices.push(value)},warning(value){globalThis.__railHarness.notices.push(value)}},modal:{confirm(value){return globalThis.__railHarness.confirm(value)}}})}; export const Button="Button", Dropdown="Dropdown", Input="Input", Modal="Modal", Segmented="Segmented", Tooltip="Tooltip", Splitter=Object.assign(()=>null,{Panel:"Panel"})'
      else if (path === '~/lib/api') contents = 'export const api=globalThis.__railHarness.api'
      else if (path === '~/lib/resources') contents = 'export const useWorkspaceFiles=()=>({items:[{path:"one.txt",kind:"file"},{path:"two.txt",kind:"file"}],failed:false,refresh:async()=>[]})'
      else if (path === '~/lib/i18n') contents = 'export const useT=()=>({t:new Proxy({}, {get:()=>new Proxy({}, {get:(_,key)=>String(key)})})})'
      else if (path === '~/lib/events') contents = 'export const dispatchWorkspaceChanged=()=>{},useOnWorkspaceChanged=callback=>{globalThis.__railHarness.onWorkspaceChanged=callback}'
      else if (path === '~/lib/useSpin') contents = 'export const useSpin=()=>[false,()=>{}]'
      else if (path === '~/lib/editorLanguage') contents = 'export const docKindFor=()=>null,languageFor=()=>"text"'
      else if (path === '~/lib/mediaKind') contents = 'export const extensionOf=()=>"txt",mediaKindFor=()=>null'
      else if (path === '~/lib/previewRefs') contents = 'export const makeRefResolver=()=>null'
      else if (path === '~/lib/download') contents = 'export const downloadErrorText=()=>"",downloadWorkspaceAll=()=>{},downloadWorkspaceFile=()=>{},hasDownloadableFiles=()=>true'
      else if (path === '~/lib/dropFiles') contents = 'export const collectDroppedFiles=async()=>[]'
      else if (path === '~/lib/workspaceCreate') contents = 'export const createWorkspaceEntry=async()=>({ok:false})'
      else if (path.includes('.svg')) contents = 'export default "Svg"'
      else contents = 'export const CodeEditor="CodeEditor",EmptyState="EmptyState",FolderTree="FolderTree",HtmlPreview="HtmlPreview",Markdown="Markdown",ScrollArea="ScrollArea",DeferredSkeleton="DeferredSkeleton",IconButton="IconButton",MsaButton="MsaButton"'
      return { contents, loader: 'js' }
    })
  }}]
})
const { SessionRightRail } = await import(`data:text/javascript;base64,${Buffer.from(output.outputFiles[0].text).toString('base64')}`)
let projectId = 'A'
let tree: any
const render = () => {
  cursor = 0
  tree = SessionRightRail({ project: { id: projectId }, active: false, closeGuard: guard, onClose: () => { closed++ } })
  const queued = effects
  effects = []
  queued.forEach((effect) => effect())
  return tree
}
function find(node: any, predicate: (node: any) => boolean): any {
  if (!node || typeof node !== 'object') return null
  if (predicate(node)) return node
  const children = Array.isArray(node) ? node : [node.props?.children, node.props?.footer]
  for (const child of children) { const found = find(child, predicate); if (found) return found }
  return null
}
const element = (type: string) => {
  const result = find(tree, (node) => node.type === type)
  assert.ok(result, `missing ${type}`)
  return result
}
const flush = async () => { await new Promise<void>((resolve) => setImmediate(resolve)); render(); render() }
const select = async (path: string) => { element('FolderTree').props.onSelect(`file:${path}`); await flush() }
const edit = (content: string) => { element('CodeEditor').props.onChange(content); render() }
const button = (label: string) => {
  const result = find(tree, (node) => node.type === 'Button' && node.props.children === label)
  assert.ok(result, `missing button ${label}`)
  return result
}
const reset = async () => {
  assert.equal(pending.length, 0)
  assert.equal(pendingReads.length, 0)
  assert.equal(pendingResponses.length, 0)
  hooks.forEach((hook) => hook?.cleanup?.())
  hooks.length = 0
  effects = []
  confirmations.length = 0
  writes.length = 0
  closed = 0
  projectId = 'A'
  delayed = true
  delayReads = false
  delayWriteResponse = false
  failWrites = false
  failReads = false
  notices.length = 0
  readOptions.length = 0
  disk.clear()
  for (const key of ['A/one.txt', 'A/two.txt', 'B/one.txt']) disk.set(key, 'A')
  render(); render()
  await select('one.txt')
}
const activeChoice = () => [...confirmations].reverse().find(dialog => !dialog.destroyed && dialog.title === 'overwriteConfirm')
const choiceFooter = (dialog: any) => dialog.footer(null, { OkBtn: 'ConfirmOk', CancelBtn: 'ConfirmCancel' })
const choiceReload = (dialog: any) => {
  const reload = find(choiceFooter(dialog), node => node.type === 'Button' && node.props.children === 'reload')
  assert.ok(reload, 'conflict choice must include Reload')
  return reload
}
const assertChoice = (dialog: any) => {
  assert.ok(dialog && !dialog.destroyed, 'current 409 must actively open a choice')
  assert.equal(dialog.title, 'overwriteConfirm')
  assert.equal(dialog.okText, 'overwrite')
  assert.equal(dialog.okButtonProps.danger, true)
  assert.equal(dialog.cancelText, 'cancel')
  const footer = choiceFooter(dialog)
  assert.ok(find(footer, node => node.type === 'ConfirmCancel'), 'choice must include Cancel')
  assert.ok(find(footer, node => node.type === 'ConfirmOk'), 'choice must include explicit overwrite confirmation')
  choiceReload(dialog)
  assert.ok(dialog.content.props.children.includes('saveConflict'))
  assert.ok(dialog.content.props.children.includes('one.txt'))
}
const conflict = async () => {
  await reset()
  delayed = false
  edit('B')
  disk.set('A/one.txt', 'external')
  windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
  await flush()
  assert.equal(element('CodeEditor').props.value, 'B')
  assert.equal(notices.length, 0, 'interactive 409 must offer choices rather than only a warning')
  assert.equal(confirmations.length, 1)
  assertChoice(activeChoice())
  assert.ok(find(tree, node => node.props?.role === 'alert'))
  assert.equal(writes.length, 1, 'opening choices must not write again')
  assert.equal(writes.at(-1)?.expectedVersion, versionOf('A'))
}
const confirmOverwrite = () => {
  button('overwrite').props.onClick()
  const dialog = confirmations.at(-1)
  assertChoice(dialog)
  return dialog
}
const confirmReload = () => {
  const choice = activeChoice()
  if (choice) choiceReload(choice).props.onClick()
  else button('reload').props.onClick()
  const dialog = confirmations.at(-1)
  assert.equal(dialog.title, 'reloadConfirm')
  return dialog
}
const beginRevertedSave = async () => {
  await reset()
  edit('B')
  windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
  await flush()
  assert.equal(pending.length, 1)
  edit('A')
}
const assertRevertedDirty = () => {
  assert.equal(element('CodeEditor').props.value, 'A')
  assert.deepEqual(element('FolderTree').props.dirtyKeys, ['file:one.txt'])
  assert.equal(guard.current?.(), true)
  render()
  assert.ok(find(tree, node => node.type === 'button' && node.props.title === 'one.txt'))
}
const saveRevertedAndClose = async () => {
  assertRevertedDirty()
  delayed = false
  delayWriteResponse = false
  await button('saveAllAndClose').props.onClick()
  await flush()
  assert.equal(writes.length, 2)
  assert.deepEqual(writes.at(-1), {
    projectId: 'A', path: 'one.txt', content: 'A', expectedVersion: versionOf('B')
  })
  assert.equal(disk.get('A/one.txt'), 'A')
  assert.equal(closed, 1)
  assert.equal(guard.current?.(), false)
}
try {
  render()
  await select('one.txt')
  edit('B')
  await select('two.txt')
  assert.equal(guard.current?.(), true)
  render()
  delayed = true
  const saving = button('saveAllAndClose').props.onClick()
  await flush()
  assert.equal(writes[0].content, 'B')
  element('Modal').props.onCancel()
  render()
  await select('one.txt')
  edit('C')
  pending.shift()!()
  await saving
  await flush()
  assert.equal(closed, 0)
  assert.equal(element('CodeEditor').props.value, 'C')
  assert.equal(guard.current?.(), true)
  render()
  projectId = 'B'
  render(); render()
  assert.equal(guard.current?.(), true, 'other project draft must block destructive close')
  render()
  const secondSave = button('saveAllAndClose').props.onClick()
  await flush()
  assert.equal(writes.at(-1)?.projectId, 'A')
  assert.equal(writes.at(-1)?.content, 'C')
  pending.shift()!()
  await secondSave
  await flush()
  assert.equal(closed, 1)
  assert.equal(disk.get('A/one.txt'), 'C')
  assert.equal(guard.current?.(), false)
  projectId = 'A'
  render(); render()
  await select('one.txt')
  edit('D')
  await select('two.txt')
  assert.equal(guard.current?.(), true)
  render()
  const editedDuringSave = button('saveAllAndClose').props.onClick()
  await flush()
  await select('one.txt')
  edit('E')
  pending.shift()!()
  await editedDuringSave
  await flush()
  assert.equal(closed, 1, 'new edits must prevent close even without cancelling the prompt')
  assert.equal(element('CodeEditor').props.value, 'E')
  disk.set('A/one.txt', 'external change')
  delayed = false
  await button('saveAllAndClose').props.onClick()
  await flush()
  assert.equal(closed, 1, 'conflicts must prevent close')
  assert.equal(element('CodeEditor').props.value, 'E')
  assert.equal(writes.at(-1)?.expectedVersion, versionOf('D'))
  await select('two.txt')
  await select('one.txt')
  await button('saveAllAndClose').props.onClick()
  await flush()
  assert.equal(closed, 1, 'fresh GET cannot authorize overwriting an older parked draft')
  assert.equal(writes.at(-1)?.expectedVersion, versionOf('D'))
  assert.equal(disk.get('A/one.txt'), 'external change')
  const originalWrite = harness.api.putWorkspaceFile
  harness.api.putWorkspaceFile = async () => { throw new Error('write failed') }
  await button('saveAllAndClose').props.onClick()
  await flush()
  assert.equal(closed, 1, 'failed writes must prevent close')
  assert.equal(element('CodeEditor').props.value, 'E')
  harness.api.putWorkspaceFile = originalWrite
  console.log('PASS save-all preserves newer edits, cancellation, conflicts and failures; all project buffers participate in close and save')

  // Reset to a fresh baseline, then exercise the actual Cmd+S component callback.
  find(tree, node => node.type === 'button' && node.props.children === 'externalChanged').props.onClick()
  await confirmations.pop().onOk()
  await flush()
  element('Modal').props.onCancel()
  render()
  disk.set('A/two.txt', 'A')
  await select('two.txt')
  edit('B')
  delayed = true
  const saveKey = windowEvents.get('keydown')!
  const beforeWrites = writes.length, beforeReads = reads
  const shortcut = { metaKey: true, key: 's', preventDefault() {} }
  saveKey(shortcut)
  saveKey(shortcut) // pre-render duplicate must share the same write
  await flush()
  assert.equal(writes.length, beforeWrites + 1)
  assert.equal(reads, beforeReads, 'CAS must not use a non-atomic GET-before-PUT')
  assert.equal(writes.at(-1)?.expectedVersion, versionOf('A'))
  assert.equal(guard.current?.(), true)
  render()
  element('Modal').props.onCancel()
  edit('A') // clean against the old disk, but the pending B can still land
  assert.equal(guard.current?.(), true, 'a pending PUT blocks close even after draft reset')
  render()
  const saveClose = button('saveAllAndClose').props.onClick()
  await flush()
  assert.equal(writes.length, beforeWrites + 1, 'close must await the admitted write')
  pending.shift()!()
  await flush()
  assert.equal(closed, 1, 'late B makes reset A dirty and cannot destructively close')
  assert.equal(element('CodeEditor').props.value, 'A')
  assert.equal(writes.length, beforeWrites + 2)
  assert.equal(writes.at(-1)?.expectedVersion, versionOf('B'), 'completion propagates the new CAS version')
  // Save All has admitted the intentional A replacement; settle it before proceeding.
  pending.shift()!()
  await saveClose
  await flush()
  assert.equal(closed, 2)

  console.log('PASS pending close/cancel/reset and pre-render duplicate writes use original CAS versions')

  // A selected save returns to the same file while its GET is still pending.
  element('Modal').props.onCancel()
  render()
  await select('two.txt')
  edit('B2')
  windowEvents.get('keydown')!(shortcut)
  await flush()
  await select('one.txt')
  delayReads = true
  element('FolderTree').props.onSelect('file:two.txt')
  render()
  assert.equal(pendingReads.length, 1)
  pending.shift()!()
  await flush()
  assert.equal(element('CodeEditor').props.value, 'B2', 'write completion restores the same-file pending editor')
  assert.equal(guard.current?.(), false, 'the successful write updates the actual same-file baseline')
  edit('C2')
  pendingReads.shift()!()
  delayReads = false
  await flush()
  assert.equal(element('CodeEditor').props.value, 'C2', 'stale GET cannot reset newer input')
  await select('one.txt')
  await select('two.txt')
  assert.equal(element('CodeEditor').props.value, 'C2')
  windowEvents.get('keydown')!(shortcut)
  await flush()
  assert.equal(writes.at(-1)?.expectedVersion, versionOf('B2'), 'parked/current round-trip retains completed version')
  pending.shift()!()
  await flush()
  assert.equal(guard.current?.(), false)
  console.log('PASS same-file return with pending GET preserves newer drafts and completed baselines')

  // Discard waits as well, and cancelling that wait does not destroy new edits.
  edit('D2')
  windowEvents.get('keydown')!(shortcut)
  await flush()
  await select('one.txt')
  await select('two.txt')
  assert.equal(element('CodeEditor').props.value, 'D2')
  guard.current?.(); render()
  const discard = button('discardAndClose').props.onClick()
  await flush()
  assert.equal(closed, 2, 'discard does not close while a PUT is pending')
  element('Modal').props.onCancel()
  edit('E2')
  pending.shift()!()
  await discard
  await flush()
  assert.equal(closed, 2, 'cancelled discard cannot close after completion')
  assert.equal(element('CodeEditor').props.value, 'E2')
  guard.current?.(); render()
  await button('discardAndClose').props.onClick()
  await flush()
  assert.equal(closed, 3)
  console.log('PASS discard waits for pending writes and respects cancellation')

  for (const failure of [false, true]) {
    for (const navigation of ['file', 'project']) {
      for (const readOrder of ['parked', 'before', 'after']) {
        await beginRevertedSave()
        failWrites = failure
        if (navigation === 'file') {
          await select('two.txt')
          assert.deepEqual(element('FolderTree').props.dirtyKeys, ['file:one.txt'])
        } else {
          projectId = 'B'
          render(); render()
          await select('one.txt')
          assert.deepEqual(element('FolderTree').props.dirtyKeys, [], 'pending A/one.txt cannot dirty B/one.txt')
        }
        assert.equal(guard.current?.(), true, 'a parked pending reset must participate in close')
        render()
        const returnToFile = () => {
          if (navigation === 'project') {
            projectId = 'A'
            render(); render()
          }
          element('FolderTree').props.onSelect('file:one.txt')
          render()
        }
        if (readOrder === 'parked') {
          pending.shift()!()
          await flush()
          if (navigation === 'project')
            assert.equal(element('CodeEditor').props.value, 'A', 'A completion cannot change B editor')
          returnToFile()
          await flush()
        } else {
          delayReads = true
          returnToFile()
          assert.equal(pendingReads.length, 1)
          if (readOrder === 'before') {
            pendingReads.shift()!()
            await flush()
            assertRevertedDirty()
            pending.shift()!()
            await flush()
          } else {
            pending.shift()!()
            await flush()
            pendingReads.shift()!()
            await flush()
          }
          delayReads = false
        }
        assert.equal(element('CodeEditor').props.value, 'A', `${navigation}/${readOrder} must preserve the latest reset`)
        assert.equal(disk.get('A/one.txt'), failure ? 'A' : 'B')
        if (failure) {
          assert.deepEqual(element('FolderTree').props.dirtyKeys, [], 'a failed B leaves reset A clean against disk A')
          assert.equal(guard.current?.(), false, 'failed writes must not leave phantom unsaved buffers')
          element('Modal').props.onCancel()
          render()
          edit('C')
          failWrites = false
          delayed = false
          windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
          await flush()
          assert.equal(writes.at(-1)?.expectedVersion, versionOf('A'), 'failed B cannot mark B as the saved baseline')
          assert.equal(disk.get('A/one.txt'), 'C')
          assert.equal(guard.current?.(), false)
          assert.equal(closed, 0)
        } else {
          await saveRevertedAndClose()
        }
        console.log(`PASS reset A survives ${navigation} switch/${readOrder} read with ${failure ? 'failed' : 'saved'} B`)
      }
    }
  }

  for (const diskRead of ['original', 'written']) {
    for (const readOrder of ['before', 'after']) {
      await beginRevertedSave()
      if (diskRead === 'written') {
        delayWriteResponse = true
        pending.shift()!()
        await flush()
        assert.equal(disk.get('A/one.txt'), 'B')
        assert.equal(pendingResponses.length, 1)
      }
      delayReads = true
      harness.onWorkspaceChanged!()
      assert.equal(pendingReads.length, 1)
      const completeWrite = async () => {
        const queue = diskRead === 'written' ? pendingResponses : pending
        queue.shift()!()
        await flush()
      }
      if (readOrder === 'before') {
        pendingReads.shift()!()
        await flush()
        assertRevertedDirty()
        await completeWrite()
      } else {
        await completeWrite()
        pendingReads.shift()!()
        await flush()
      }
      delayReads = false
      await saveRevertedAndClose()
      console.log(`PASS sync refresh reading ${diskRead} disk ${readOrder} completion preserves reset A and CAS B`)
    }
  }
  await conflict()
  const initialChoice = activeChoice()
  const beforeChoiceReads = reads
  choiceReload(initialChoice).props.onClick()
  assert.equal(initialChoice.destroyed, true)
  const discardConfirmation = confirmations.at(-1)
  assert.equal(discardConfirmation.title, 'reloadConfirm', 'Reload must require explicit discard confirmation')
  assert.equal(reads, beforeChoiceReads, 'choosing Reload cannot read or rebase before confirmation')
  assert.equal(writes.length, 1)
  assert.equal(element('CodeEditor').props.value, 'B')
  discardConfirmation.onCancel()
  await discardConfirmation.onOk()
  await flush()
  assert.equal(reads, beforeChoiceReads)
  assert.equal(element('CodeEditor').props.value, 'B')
  assert.equal(await harness.saveSelected!(true), false)
  await flush()
  assert.equal(writes.at(-1)?.expectedVersion, versionOf('A'), 'cancelled Reload cannot change the baseline')
  assert.equal(activeChoice(), undefined, 'quiet retry cannot reopen the choice')
  await harness.saveSelected!(false)
  await flush()
  assertChoice(activeChoice())
  choiceReload(activeChoice()).props.onClick()
  await confirmations.at(-1).onOk()
  await flush()
  assert.equal(element('CodeEditor').props.value, 'external')
  assert.equal(guard.current?.(), false)
  assert.equal(writes.length, 3, 'confirmed Reload does not write')
  console.log('PASS first 409 offers Cancel/Reload/Confirm overwrite; Reload separately confirms discarding without silent rebasing')

  await conflict()
  const obsoleteChoice = activeChoice()
  obsoleteChoice.onCancel()
  await harness.saveSelected!(false)
  await flush()
  const currentChoice = activeChoice()
  assertChoice(currentChoice)
  assert.equal(confirmations.length, 2)
  await obsoleteChoice.onOk()
  obsoleteChoice.onCancel()
  button('overwrite').props.onClick()
  assert.equal(confirmations.length, 2, 'obsolete callbacks cannot unlock a newer choice')
  assert.equal(activeChoice(), currentChoice)
  assert.equal(writes.length, 2, 'obsolete callbacks cannot save or retry')
  await currentChoice.onOk()
  await flush()
  assert.equal(writes.length, 3)
  assert.equal(confirmations.length, 2, 'The current overwrite submits without an additional danger prompt')
  assert.equal(disk.get('A/one.txt'), 'B')
  console.log('PASS cancelled old choice callbacks cannot dismiss or unlock a newer conflict decision')

  for (const mode of ['quiet', 'batch', 'background']) {
    await reset()
    delayed = false
    edit('B')
    disk.set('A/one.txt', 'external')
    if (mode === 'quiet') assert.equal(await harness.saveSelected!(true), false)
    else if (mode === 'batch') {
      guard.current?.(); render()
      await button('saveAllAndClose').props.onClick()
    } else harness.onWorkspaceChanged!()
    await flush()
    assert.equal(confirmations.length, 0, `${mode} conflicts cannot open a modal`)
    assert.equal(element('CodeEditor').props.value, 'B')
    assert.ok(find(tree, node => node.props?.role === 'alert'))
    assert.equal(disk.get('A/one.txt'), 'external')
    assert.equal(closed, 0)
    if (mode !== 'background') assert.equal(writes.at(-1)?.expectedVersion, versionOf('A'))
    else assert.equal(writes.length, 0)
    console.log(`PASS ${mode} conflict keeps the draft without any choice modal`)
  }

  await reset()
  edit('B')
  disk.set('A/one.txt', 'external')
  windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
  await flush()
  guard.current?.(); render()
  const batchWhileSaving = button('saveAllAndClose').props.onClick()
  await flush()
  delayed = false
  pending.shift()!()
  await batchWhileSaving
  await flush()
  assert.equal(confirmations.length, 0, 'a batch settling a pending ordinary conflict must remain non-interactive')
  assert.equal(element('CodeEditor').props.value, 'B')
  assert.equal(writes.length, 2)
  assert.ok(writes.every(write => write.expectedVersion === versionOf('A')))
  assert.equal(closed, 0)
  console.log('PASS save-all settling an ordinary 409 preserves drafts and CAS without choice modals')

  for (const navigation of ['file', 'project', 'file-roundtrip', 'project-roundtrip', 'rename', 'rename-roundtrip']) {
    await reset()
    edit('B')
    disk.set('A/one.txt', 'external')
    const saveKey = windowEvents.get('keydown')!
    saveKey({ metaKey: true, key: 's', preventDefault() {} })
    saveKey({ metaKey: true, key: 's', preventDefault() {} })
    await flush()
    assert.equal(pending.length, 1)
    if (navigation.startsWith('project')) {
      projectId = 'B'; render(); render(); await select('one.txt')
      if (navigation.endsWith('roundtrip')) { projectId = 'A'; render(); render(); await select('one.txt') }
    } else if (navigation.startsWith('rename')) {
      await element('FolderTree').props.actions.onRename('one.txt', 'renamed.txt')
      await flush()
      if (navigation.endsWith('roundtrip')) {
        await element('FolderTree').props.actions.onRename('renamed.txt', 'one.txt')
        await flush()
      }
    } else {
      await select('two.txt')
      if (navigation.endsWith('roundtrip')) await select('one.txt')
    }
    const currentDraft = element('CodeEditor').props.value
    pending.shift()!()
    await flush()
    assert.equal(confirmations.length, 0, 'obsolete save 409 cannot prompt even after returning to the same identity')
    assert.equal(notices.length, 0, 'obsolete save cannot notify another editor')
    assert.equal(writes.length, 1)
    assert.equal(writes[0].expectedVersion, versionOf('A'))
    assert.equal(element('CodeEditor').props.value, currentDraft)
    console.log(`PASS ordinary save 409 after ${navigation} does not open stale choices`)
  }

  await conflict()
  const cancelledOverwrite = confirmOverwrite()
  button('overwrite').props.onClick()
  assert.equal(confirmations.length, 1, 'duplicate clicks open only one confirmation')
  const beforeCancelReads = reads
  cancelledOverwrite.onCancel()
  await cancelledOverwrite.onOk()
  await flush()
  assert.equal(writes.length, 1, 'Cancel must not write, even if an old OK callback is queued')
  assert.equal(reads, beforeCancelReads, 'Cancel must not rebuild the baseline')
  assert.equal(element('CodeEditor').props.value, 'B')
  windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
  await flush()
  assert.equal(writes.at(-1)?.expectedVersion, versionOf('A'), 'cancel cannot rebase ordinary CAS')
  assert.equal(disk.get('A/one.txt'), 'external')
  const confirmedOverwrite = confirmOverwrite()
  edit('C')
  await confirmedOverwrite.onOk()
  await flush()
  assert.deepEqual(writes.at(-1), {
    projectId: 'A', path: 'one.txt', content: 'C', expectedVersion: versionOf('external')
  })
  assert.deepEqual(readOptions.at(-1), { silent: true, fresh: true })
  assert.equal(element('CodeEditor').props.value, 'C')
  assert.equal(guard.current?.(), false)
  assert.equal(find(tree, node => node.props?.role === 'alert'), null)
  console.log('PASS conflict keeps draft; cancellation keeps CAS; confirmation saves the current draft against a fresh version')

  for (const failure of ['read', 'write', 'conflict']) {
    await conflict()
    delayReads = true
    const overwrite = confirmOverwrite().onOk()
    await flush()
    assert.equal(pendingReads.length, 1)
    assert.equal(guard.current?.(), true, 'overwrite GET participates in pending write protection')
    render()
    windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
    assert.equal(writes.length, 1, 'ordinary save cannot race admitted overwrite GET')
    if (failure === 'read') failReads = true
    if (failure === 'write') failWrites = true
    if (failure === 'conflict') disk.set('A/one.txt', 'newer external')
    pendingReads.shift()!()
    await overwrite
    await flush()
    assert.equal(element('CodeEditor').props.value, 'B')
    if (failure === 'conflict') {
      assert.equal(notices.length, 0)
      assert.equal(confirmations.length, 2, 'a second 409 must present a new explicit choice')
      assertChoice(activeChoice())
      await flush()
      assert.equal(writes.length, 2, 'reconflict cannot automatically retry the PUT')
      activeChoice().onCancel()
      assert.equal(writes.length, 2, 'cancelling the second choice cannot write')
    } else assert.equal(notices.at(-1), 'saveFailed')
    assert.equal(disk.get('A/one.txt'), failure === 'conflict' ? 'newer external' : 'external')
    assert.equal(writes.length, failure === 'read' ? 1 : 2)
    delayReads = false
    failReads = false
    failWrites = false
    windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
    await flush()
    assert.equal(writes.at(-1)?.expectedVersion, versionOf('A'), 'failed overwrite cannot advance the baseline')
    await confirmOverwrite().onOk()
    await flush()
    assert.equal(disk.get('A/one.txt'), 'B')
    assert.equal(writes.at(-1)?.expectedVersion, versionOf(failure === 'conflict' ? 'newer external' : 'external'))
    assert.deepEqual(readOptions.at(-1), { silent: true, fresh: true })
    assert.equal(guard.current?.(), false)
    console.log(`PASS confirmed overwrite ${failure} preserves draft and original baseline, and can be retried explicitly`)
  }

  for (const stage of ['read', 'write']) {
    await conflict()
    delayReads = stage === 'read'
    delayed = stage === 'write'
    const overwrite = confirmOverwrite().onOk()
    await flush()
    edit('C')
    if (stage === 'read') pendingReads.shift()!()
    else pending.shift()!()
    await overwrite
    await flush()
    assert.equal(disk.get('A/one.txt'), 'B')
    assert.equal(element('CodeEditor').props.value, 'C', 'new edits during overwrite stay unsaved')
    delayReads = false
    delayed = false
    windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
    await flush()
    assert.equal(writes.at(-1)?.expectedVersion, versionOf('B'))
    assert.equal(disk.get('A/one.txt'), 'C')
    console.log(`PASS edits during overwrite ${stage} retain their draft and use the completed baseline`)
  }

  for (const stage of ['read', 'write']) {
    for (const navigation of ['file', 'project', 'file-roundtrip', 'project-roundtrip']) {
      await conflict()
      delayReads = stage === 'read'
      delayed = stage === 'write'
      const overwriting = activeChoice().onOk()
      await flush()
      disk.set('A/one.txt', 'newer external')
      delayReads = false
      if (navigation.startsWith('project')) {
        projectId = 'B'; render(); render(); await select('one.txt')
        if (navigation.endsWith('roundtrip')) { projectId = 'A'; render(); render(); await select('one.txt') }
      } else {
        await select('two.txt')
        if (navigation.endsWith('roundtrip')) await select('one.txt')
      }
      const currentDraft = element('CodeEditor').props.value
      if (stage === 'read') pendingReads.shift()!()
      else pending.shift()!()
      await overwriting
      await flush()
      assert.equal(confirmations.length, 1, 'obsolete explicit-overwrite 409 cannot open another choice')
      assert.equal(activeChoice(), undefined)
      assert.equal(notices.length, 0)
      assert.equal(writes.length, 2, 'obsolete overwrite conflict cannot retry automatically')
      assert.equal(writes.at(-1)?.expectedVersion, versionOf('external'))
      assert.equal(disk.get('A/one.txt'), 'newer external')
      assert.equal(element('CodeEditor').props.value, currentDraft)
      console.log(`PASS overwrite ${stage} 409 after ${navigation} does not reopen stale choices`)
    }
  }

  for (const navigation of ['file', 'project', 'file-roundtrip', 'project-roundtrip']) {
    await conflict()
    const stale = confirmOverwrite()
    if (navigation.startsWith('project')) {
      projectId = 'B'; render(); render()
      await select('one.txt')
      if (navigation.endsWith('roundtrip')) {
        projectId = 'A'; render(); render()
        await select('one.txt')
      }
    } else {
      await select('two.txt')
      if (navigation.endsWith('roundtrip')) await select('one.txt')
    }
    await stale.onOk()
    await flush()
    assert.equal(writes.length, 1, 'stale confirmation cannot write after navigation')
    assert.equal(disk.get('A/one.txt'), 'external')
    console.log(`PASS ${navigation} invalidates unaccepted overwrite confirmation`)
  }

  for (const navigation of ['file', 'project']) {
    await conflict()
    delayReads = true
    const overwrite = confirmOverwrite().onOk()
    await flush()
    edit('C')
    delayReads = false
    if (navigation === 'project') { projectId = 'B'; render(); render(); await select('one.txt') }
    else await select('two.txt')
    pendingReads.shift()!()
    await overwrite
    await flush()
    assert.equal(element('CodeEditor').props.value, 'A', 'admitted overwrite cannot alter another editor')
    assert.equal(disk.get('A/one.txt'), 'B')
    if (navigation === 'project') { projectId = 'A'; render(); render() }
    await select('one.txt')
    assert.equal(element('CodeEditor').props.value, 'C')
    windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
    await flush()
    assert.equal(writes.at(-1)?.expectedVersion, versionOf('B'))
    assert.equal(disk.get('A/one.txt'), 'C')
    console.log(`PASS accepted overwrite survives ${navigation} navigation without losing newer parked edits`)
  }

  await conflict()
  confirmReload().onCancel?.()
  assert.equal(element('CodeEditor').props.value, 'B')
  failReads = true
  await confirmReload().onOk()
  await flush()
  assert.equal(element('CodeEditor').props.value, 'B', 'failed reload cannot destroy draft')
  assert.equal(notices.at(-1), 'reloadFailed')
  failReads = false
  windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
  await flush()
  assert.equal(writes.at(-1)?.expectedVersion, versionOf('A'), 'failed reload preserves CAS')
  await confirmReload().onOk()
  await flush()
  assert.equal(element('CodeEditor').props.value, 'external')
  assert.equal(guard.current?.(), false)
  edit('C')
  windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
  await flush()
  assert.equal(writes.at(-1)?.expectedVersion, versionOf('external'))
  assert.equal(disk.get('A/one.txt'), 'C')
  console.log('PASS reload cancellation/failure preserve draft; successful reload adopts latest content and CAS without a page refresh')

  await conflict()
  delayReads = true
  const reloading = confirmReload().onOk()
  await flush()
  edit('C')
  pendingReads.shift()!()
  await reloading
  await flush()
  assert.equal(element('CodeEditor').props.value, 'C', 'edits after reload confirmation cannot be discarded')
  delayReads = false
  await confirmOverwrite().onOk()
  await flush()
  assert.equal(disk.get('A/one.txt'), 'C')
  console.log('PASS new edits during reload stay intact and can be explicitly overwritten')

  for (const failure of [false, true]) {
    await conflict()
    delayed = true
    failWrites = failure
    const overwrite = confirmOverwrite().onOk()
    await flush()
    assert.equal(pending.length, 1)
    edit('C')
    const beforeReloadReads = reads
    const reload = confirmReload().onOk()
    await flush()
    assert.equal(reads, beforeReloadReads, 'reload waits for accepted writes')
    pending.shift()!()
    await Promise.all([overwrite, reload])
    await flush()
    assert.equal(element('CodeEditor').props.value, failure ? 'external' : 'B')
    assert.equal(guard.current?.(), false)
    console.log(`PASS confirmed reload waits for ${failure ? 'failed' : 'saved'} pending overwrite and adopts actual disk content`)
  }

  for (const stage of ['confirmation', 'read']) {
    await conflict()
    const reload = confirmReload()
    let reloading: Promise<void> | undefined
    if (stage === 'read') {
      delayReads = true
      reloading = reload.onOk()
      await flush()
      delayReads = false
    }
    await select('two.txt')
    await select('one.txt')
    edit('C')
    if (stage === 'read') { pendingReads.shift()!(); await reloading }
    else await reload.onOk()
    await flush()
    assert.equal(element('CodeEditor').props.value, 'C', 'stale reload cannot discard a returned editor')
    assert.equal(disk.get('A/one.txt'), 'external')
    console.log(`PASS file round-trip invalidates stale reload ${stage}`)
  }
  for (const failure of [false, true]) {
    for (const stage of ['wait', 'read']) {
      for (const action of ['cancel', 'cancel-edit', 'edit', 'edit-roundtrip']) {
        await conflict()
        disk.set('A/one.txt', 'A')
        delayed = true
        failWrites = failure
        windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
        await flush()
        edit('C')
        const reload = confirmReload()
        const beforeReloadReads = reads
        delayReads = stage === 'read'
        const reloading = reload.onOk()
        await flush()
        assert.equal(reads, beforeReloadReads)
        if (stage === 'read') { pending.shift()!(); await flush(); assert.equal(pendingReads.length, 1) }
        if (action.startsWith('cancel')) reload.onCancel?.()
        if (action !== 'cancel') edit('D')
        if (action === 'edit-roundtrip') edit('C')
        if (stage === 'wait') pending.shift()!()
        else pendingReads.shift()!()
        await reloading
        await flush()
        const expectedDraft = action === 'cancel' || action === 'edit-roundtrip' ? 'C' : 'D'
        assert.equal(element('CodeEditor').props.value, expectedDraft, 'an invalidated reload must preserve later edits')
        if (stage === 'wait') assert.equal(reads, beforeReloadReads, 'invalidated wait must not start a reload read')
        delayReads = false
        delayed = false
        failWrites = false
        windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
        await flush()
        assert.equal(writes.at(-1)?.expectedVersion, versionOf(failure ? 'A' : 'B'))
        assert.equal(disk.get('A/one.txt'), expectedDraft)
        console.log(`PASS reload ${stage}/${action} keeps the draft and CAS after ${failure ? 'failed' : 'saved'} pending write`)
      }
    }
  }

  await conflict()
  const cancelledReload = confirmReload()
  const beforeCancelledReads = reads
  cancelledReload.onCancel()
  await cancelledReload.onOk()
  await flush()
  assert.equal(reads, beforeCancelledReads, 'cancelled confirmation cannot start a queued reload')
  assert.equal(element('CodeEditor').props.value, 'B')
  console.log('PASS cancellation before queued confirmation prevents reload reads')

  for (const stage of ['confirmation', 'read']) {
    await conflict()
    const stale = confirmReload()
    let reloading: Promise<void> | undefined
    const beforeReloadReads = reads
    if (stage === 'read') {
      delayReads = true
      reloading = stale.onOk()
      await flush()
    }
    const latest = confirmReload()
    stale.onCancel()
    if (stage === 'read') { pendingReads.shift()!(); await reloading }
    else await stale.onOk()
    await flush()
    assert.equal(element('CodeEditor').props.value, 'B')
    assert.equal(reads, beforeReloadReads + (stage === 'read' ? 1 : 0))
    delayReads = false
    await latest.onOk()
    await flush()
    assert.equal(element('CodeEditor').props.value, 'external', 'older cancellation cannot invalidate the latest reload')
    console.log(`PASS newer reload supersedes stale ${stage} and remains valid after older cancellation`)
  }

  for (const invalidation of ['cancel', 'edit-roundtrip', 'new-confirmation', 'navigation']) {
    await conflict()
    delayReads = true
    const reload = confirmReload()
    const reloading = reload.onOk()
    await flush()
    const beforeNotices = notices.length
    if (invalidation === 'cancel') reload.onCancel()
    if (invalidation === 'edit-roundtrip') { edit('C'); edit('B') }
    if (invalidation === 'new-confirmation') confirmReload()
    if (invalidation === 'navigation') { delayReads = false; await select('two.txt'); await select('one.txt') }
    failReads = true
    pendingReads.shift()!()
    await reloading
    await flush()
    assert.equal(element('CodeEditor').props.value, 'B')
    assert.equal(notices.length, beforeNotices, 'invalidated reload failures must not notify the current editor')
    console.log(`PASS ${invalidation} suppresses stale reload failure without rebasing the draft`)
  }

  for (const navigation of ['current', 'file', 'project']) {
    await beginRevertedSave()
    disk.set('A/one.txt', 'C')
    if (navigation === 'file') await select('two.txt')
    if (navigation === 'project') { projectId = 'B'; render(); render(); await select('one.txt') }
    pending.shift()!()
    await flush()
    assert.equal(guard.current?.(), true, 'a conflict must remain unsaved even when draft equals the old baseline')
    render()
    if (navigation === 'project') { projectId = 'A'; render(); render() }
    await select('one.txt')
    assertRevertedDirty()
    // Dismiss the new automatic choice before exercising another navigation/save cycle.
    activeChoice()?.onCancel()
    await select('two.txt')
    await select('one.txt')
    assert.equal(element('CodeEditor').props.value, 'A')
    delayed = false
    windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
    await flush()
    assert.equal(writes.at(-1)?.expectedVersion, versionOf('A'), 'conflict must retain the original CAS')
    assert.equal(disk.get('A/one.txt'), 'C')
    assert.equal(guard.current?.(), true)
    render()
    await confirmOverwrite().onOk()
    await flush()
    assert.equal(disk.get('A/one.txt'), 'A')
    assert.equal(guard.current?.(), false)
    console.log(`PASS reverted draft survives 409, ${navigation} navigation and close with original CAS`)
  }

  for (const kind of ['overwrite', 'reload']) {
    for (const lifecycle of ['unmount', 'file-roundtrip', 'project-roundtrip']) {
      await conflict()
      const stale = kind === 'overwrite' ? activeChoice() : confirmReload()
      const count: number = confirmations.length
      if (lifecycle === 'unmount') hooks.forEach(hook => hook?.cleanup?.())
      else if (lifecycle === 'file-roundtrip') { await select('two.txt'); await select('one.txt') }
      else {
        projectId = 'B'; render(); render(); await select('one.txt')
        projectId = 'A'; render(); render(); await select('one.txt')
      }
      assert.equal(stale.destroyed, true, 'Invalidated file editor dialogs are destroyed, not merely ignored')
      const beforeReads: number = reads, beforeWrites: number = writes.length
      await stale.onOk()
      if (kind === 'overwrite') choiceReload(stale).props.onClick()
      stale.onCancel()
      assert.equal(reads, beforeReads, 'Old confirmations cannot start another GET')
      assert.equal(writes.length, beforeWrites, 'Old confirmations cannot start another PUT')
      assert.equal(confirmations.length, count, 'Old Reload choices cannot create another confirmation')
      console.log(`PASS ${kind} dialog destroyed on ${lifecycle}; retained OK/Reload callbacks are inert`)
    }
  }

  for (const kind of ['ordinary', 'overwrite']) {
    await reset()
    edit('B')
    disk.set('A/one.txt', 'external')
    let saving: Promise<unknown>
    if (kind === 'ordinary') saving = harness.saveSelected!(false)
    else {
      delayed = false
      await harness.saveSelected!(false)
      delayed = true
      saving = activeChoice().onOk()
    }
    await flush()
    assert.equal(pending.length, 1)
    if (kind === 'overwrite') disk.set('A/one.txt', 'newer external')
    const count: number = confirmations.length, beforeReads: number = reads
    hooks.forEach(hook => hook?.cleanup?.())
    pending.shift()!()
    await saving
    assert.equal(confirmations.length, count, 'A late 409 cannot open any new choice after unmount')
    assert.equal(reads, beforeReads)
    assert.equal(notices.length, 0)
    assert.equal(writes.length, kind === 'ordinary' ? 1 : 2, 'Only the already-admitted writes may finish')
    console.log(`PASS late ${kind} 409 after unmount cannot open dialogs, notify or issue more I/O`)
  }

  for (const kind of ['rename', 'move', 'folder', 'many']) {
    for (const navigation of ['current', 'file', 'project']) {
      await reset()
      const source = kind === 'folder' ? 'folder/one.txt' : 'one.txt'
      if (kind === 'folder') { disk.set('A/folder/one.txt', 'A'); await select(source) }
      delayed = false
      delayWriteResponse = true
      edit('B')
      windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
      await flush()
      assert.equal(pendingResponses.length, 1)
      edit('A')
      const actions = element('FolderTree').props.actions
      const destination = kind === 'folder' ? 'renamed/one.txt' : 'renamed.txt'
      if (kind === 'rename') await actions.onRename(source, destination)
      else if (kind === 'folder') await actions.onRename('folder', 'renamed')
      else if (kind === 'many') await actions.onMoveMany([{ src: source, dest: destination }])
      else await actions.onMove(source, destination)
      await flush()
      assert.deepEqual(element('FolderTree').props.dirtyKeys, [`file:${destination}`])
      windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
      await flush()
      assert.equal(writes.length, 1, 'a save at the moved path joins the admitted write')
      if (navigation === 'file') await select('two.txt')
      if (navigation === 'project') { projectId = 'B'; render(); render(); await select('one.txt') }
      pendingResponses.shift()!()
      await flush()
      assert.equal(guard.current?.(), true, 'a renamed pending completion must preserve reverted edits')
      render()
      if (navigation === 'project') { projectId = 'A'; render(); render() }
      await select(destination)
      assert.equal(element('CodeEditor').props.value, 'A')
      await select('two.txt')
      await select(destination)
      assert.equal(element('CodeEditor').props.value, 'A')
      assert.deepEqual(element('FolderTree').props.dirtyKeys, [`file:${destination}`])
      delayWriteResponse = false
      windowEvents.get('keydown')!({ metaKey: true, key: 's', preventDefault() {} })
      await flush()
      assert.deepEqual(writes.at(-1), { projectId: 'A', path: destination, content: 'A', expectedVersion: versionOf('B') })
      assert.equal(disk.get(`A/${destination}`), 'A')
      assert.equal(guard.current?.(), false)
      console.log(`PASS ${kind} remaps pending identity and completion across ${navigation} navigation`)
    }
  }
} finally {
  delete globals.__railHarness
  delete globals.window
  delete globals.document
}
