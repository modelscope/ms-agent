import assert from 'node:assert/strict'
import { api, registerApiErrorReporter, subscribeApiChanges, type ApiChange } from '../app/lib/api'
import { createSessionModelState } from '../app/lib/sessionModel'

// Exercise production queues with controlled HTTP completion, not timers or
// test-only branches. Connections represent the hook's mount/session lifecycle.
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((accept) => { resolve = accept })
  return { promise, resolve }
}
// A stalled regression should fail promptly rather than relying on the suite timeout.
async function progresses<T>(request: Promise<T>, message: string): Promise<T> {
  let check!: ReturnType<typeof setImmediate>
  const stalled = new Promise<never>((_, reject) => {
    check = setImmediate(() => { reject(new Error(message)) })
  })
  try { return await Promise.race([request, stalled]) }
  finally { clearImmediate(check) }
}
function server() {
  const calls: { path: string; method: string; body: Record<string, unknown>; signal?: AbortSignal | null;
    finish: (response: Response) => void }[] = []
  const waiting = new Map<number, ReturnType<typeof deferred<(typeof calls)[number]>>>()
  let cursor = 0
  globalThis.fetch = async (input, init) => {
    const reply = deferred<Response>()
    const call = { path: new URL(String(input), 'http://localhost').pathname,
      method: init?.method ?? 'GET', body: JSON.parse(String(init?.body ?? '{}')),
      signal: init?.signal, finish: reply.resolve }
    const index = calls.push(call) - 1
    waiting.get(index)?.resolve(call)
    return reply.promise
  }
  return {
    calls,
    next: () => {
      const index = cursor++
      if (calls[index]) return Promise.resolve(calls[index])
      const entered = deferred<(typeof calls)[number]>()
      waiting.set(index, entered)
      return entered.promise
    }
  }
}
const ok = (data: unknown) => Response.json({ code: 0, message: 'success', data })
const failure = () => Response.json({ code: 500, message: 'write failed', data: null }, { status: 500 })
const session = (model_id: string, reasoning_efforts = {}) => ({ model_id, reasoning_efforts })
function selection(initialId = 'A') {
  const changes: ReturnType<ReturnType<typeof createSessionModelState>['getSnapshot']>[] = []
  const broadcasts: string[] = []
  const state = createSessionModelState(initialId, {}, (value) => { changes.push(value) })
  const connect = (id: string | null) => state.connect(id, (value) => { broadcasts.push(value) })
  return { state, changes, broadcasts, connect }
}
const originalFetch = globalThis.fetch
const originalWindow = Object.getOwnPropertyDescriptor(globalThis, 'window')
Object.defineProperty(globalThis, 'window', { configurable: true, value: {} })
const timeout = setTimeout(() => { throw new Error('Selection write checks timed out') }, 15_000)

try {
  {
    const http = server()
    const changes: ApiChange[] = []
    const stop = subscribeApiChanges((change) => { changes.push(change) })
    try {
      const scope = 'project:remount'
      // B/C are accepted by the old card before it unmounts. D is from the
      // replacement card or project modal, with no component-local queue.
      const b = api.putInstruction(scope, 'B', 'A')
      const first = await http.next()
      const c = api.putInstruction(scope, 'C', 'B')
      const d = api.putInstruction(scope, 'D', 'C')
      assert.equal(http.calls.length, 1)
      assert.equal(changes.length, 0, 'enqueue is not a mutation notification')
      assert.equal(first.body.expected_content, 'A')
      const independent = api.putInstruction('global', 'other scope', '')
      const other = await http.next()
      other.finish(ok({ content: 'other scope' }))
      await independent
      assert.equal(changes.length, 1, 'another scope need not wait for B')
      first.finish(ok({ content: 'B' }))
      await b
      const second = await http.next()
      assert.equal(second.body.content, 'C', 'remount/modal cannot overtake queued C')
      assert.equal(second.body.expected_content, 'B', 'FIFO retains the caller supplied content baseline')
      second.finish(ok({ content: 'C' }))
      await c
      const third = await http.next()
      assert.equal(third.body.content, 'D')
      assert.equal(third.body.expected_content, 'C')
      assert.ok(!('force' in third.body))
      third.finish(ok({ content: 'D' }))
      assert.equal((await d).content, 'D')
      assert.deepEqual(changes.map((change) => change.scopes), [
        ['global'], [scope], [scope], [scope]
      ], 'each actual successful completion retains its scope notification')
      console.log('PASS instruction B/C survive remount and precede D; scopes run independently')
    } finally { stop() }
  }

  for (const field of ['profile', 'settings'] as const) {
    const http = server()
    const write = (value: string) => field === 'profile'
      ? api.putProfile({ description: value })
      : api.putAgentSettings({ default_model_id: value })
    const b = write('B')
    const first = await http.next()
    const c = write('C')
    const d = write('D')
    first.finish(ok({}))
    await b
    const second = await http.next()
    assert.equal(second.body[field === 'profile' ? 'description' : 'default_model_id'], 'C')
    second.finish(ok({}))
    await c
    const third = await http.next()
    assert.equal(third.body[field === 'profile' ? 'description' : 'default_model_id'], 'D')
    third.finish(ok({}))
    await d
    console.log(`PASS ${field} accepted writes survive remount ordering`)
  }

  {
    const http = server()
    const old = selection()
    const leave = old.connect(null)
    const b = old.state.select('provider', 'B')
    const first = await http.next()
    const c = old.state.select('provider', 'C')
    leave()
    const replacement = selection()
    const disconnect = replacement.connect(null)
    const d = replacement.state.select('provider', 'D')
    first.finish(ok({ default_model_id: 'B' }))
    await b
    const second = await http.next()
    assert.equal(second.body.default_model_id, 'C')
    second.finish(ok({ default_model_id: 'C' }))
    await c
    const third = await http.next()
    assert.equal(third.body.default_model_id, 'D')
    third.finish(ok({ default_model_id: 'D' }))
    await d
    assert.equal(await replacement.state.ready(), 'D')
    disconnect()
    console.log('PASS model FIFO survives actual controller replacement')
  }

  {
    const http = server()
    const old = selection()
    const leaveOld = old.connect(null)
    const b = old.state.select('provider', 'B')
    const first = await http.next()
    const c = old.state.select('provider', 'C')
    const oldReady = old.state.readySelection()
    leaveOld()
    const replacement = selection()
    const leaveNew = replacement.connect('after-defaults')
    const d = replacement.state.select('provider', 'D')
    assert.equal(http.calls.length, 1, 'replacement authority waits for preceding accepted defaults')
    first.finish(ok({ default_model_id: 'B' }))
    await b
    const second = await http.next()
    assert.equal(second.body.default_model_id, 'C', 'accepted C precedes replacement D')
    second.finish(ok({ default_model_id: 'C' }))
    await c
    const next = await progresses(http.next(), 'replacement read or D did not start after C')
    const last = await progresses(http.next(), 'snapshot read barrier incorrectly waits for D')
    const read = next.method === 'GET' ? next : last
    const write = next.method === 'GET' ? last : next
    assert.equal(read.path, '/api/sessions/after-defaults')
    assert.equal(write.path, '/api/sessions/after-defaults/model')
    assert.equal(write.body.model_id, 'D')
    assert.deepEqual(await progresses(oldReady, 'captured readiness follows replacement D'),
      { modelId: 'C', reasoningEffort: undefined })
    read.finish(ok(session('C')))
    write.finish(ok({ session: session('D'), settings: { default_model_id: 'D' } }))
    await d
    assert.equal(await replacement.state.ready(), 'D')
    leaveNew()
    console.log('PASS replacement initial GET snapshots B/C mutation barrier without occupying FIFO or capturing D')
  }

  for (const replaceController of [true, false]) {
    for (const nextSession of [null, 'new'] as const) {
      const http = server()
      const old = selection()
      const leaveOld = old.connect('stalled-old')
      const oldRead = await http.next()
      const oldReady = old.state.readySelection()
      assert.equal(oldRead.signal?.aborted, false)
      leaveOld()
      assert.equal(oldRead.signal?.aborted, true, 'disconnect cancels its own reads')
      // Intentionally never finish oldRead; the mock also ignores its abort.
      const current = replaceController ? selection() : old
      const leaveNew = current.connect(nextSession)
      const before = current.changes.length
      if (nextSession) {
        const newRead = await progresses(http.next(), 'new authority read is blocked by the old GET')
        assert.equal(newRead.path, '/api/sessions/new')
        const initialReady = current.state.readySelection()
        newRead.finish(ok(session('C', { C: 'low' })))
        assert.deepEqual(await progresses(initialReady, 'new send is blocked by the old GET'),
          { modelId: 'C', reasoningEffort: 'low' })
      }
      const model = current.state.select('provider', 'D')
      const write = await progresses(http.next(), 'new selection is blocked by the old GET')
      assert.equal(write.path, nextSession ? '/api/sessions/new/model' : '/api/agent-settings')
      let readySettled = false
      const ready = current.state.readySelection().then((value) => { readySettled = true; return value })
      const thinking = current.state.setThinking('D', 'high')
      write.finish(ok(nextSession
        ? { session: session('D'), settings: { default_model_id: 'D' } }
        : { default_model_id: 'D' }))
      await progresses(model, 'new model completion is blocked by the old GET')
      const thinkingWrite = await progresses(http.next(), 'new thinking is blocked by the old GET')
      assert.equal(thinkingWrite.path, nextSession ? '/api/sessions/new/thinking' : '/api/models/D')
      assert.equal(readySettled, false, 'send still waits for the latest thinking mutation')
      thinkingWrite.finish(ok(nextSession ? session('D', { D: 'high' }) : { id: 'D', reasoning_effort: 'high' }))
      await progresses(thinking, 'new thinking completion is blocked by the old GET')
      assert.deepEqual(await progresses(ready, 'new send readiness is blocked by the old GET'),
        { modelId: 'D', reasoningEffort: 'high' })
      assert.ok(current.changes.length > before)
      assert.deepEqual(old.broadcasts, replaceController || !nextSession ? [] : ['new', 'new'])
      assert.deepEqual(await progresses(oldReady, 'detached send is still waiting for its old GET'),
        { modelId: 'A', reasoningEffort: undefined }, 'captured readiness cannot follow the new connection')
      assert.equal(oldRead.signal?.aborted, true)
      leaveNew()
      console.log(`PASS never-ending initial GET cannot block ${replaceController ? 'replacement controller' : 'same controller'} ${nextSession ?? 'draft'} reads, writes or sends`)
    }
  }

  {
    const http = server()
    const { state, connect } = selection()
    const disconnect = connect('thinking-needs-authority')
    const initial = await http.next()
    let readySettled = false
    const ready = state.readySelection().then((value) => { readySettled = true; return value })
    const thinking = state.setThinking('B', 'high')
    const write = await progresses(http.next(), 'thinking waits on a live initial GET')
    write.finish(ok(session('C', { B: 'high' })))
    await thinking
    await new Promise<void>((resolve) => { setImmediate(resolve) })
    assert.equal(readySettled, false, 'thinking alone cannot authorize a leftover default selection')
    const refreshed = state.refresh('thinking-needs-authority')
    const newRead = await progresses(http.next(), 'authority retry waits on its previous stalled GET')
    newRead.finish(ok(session('C', { B: 'high', C: 'low' })))
    await refreshed
    assert.deepEqual(await progresses(ready, 'send waits on superseded initial authority'),
      { modelId: 'C', reasoningEffort: 'low' })
    disconnect()
    assert.equal(initial.signal?.aborted, true)
    console.log('PASS thinking writes do not stall on GETs or bypass authority; newest authority read releases sends')
  }

  {
    const http = server()
    const { state, connect } = selection()
    const disconnect = connect('stalled-current')
    const initial = await http.next()
    const ready = state.readySelection()
    const model = state.select('provider', 'B')
    const write = await progresses(http.next(), 'initial authority read occupies the mutation FIFO')
    assert.equal(write.path, '/api/sessions/stalled-current/model')
    write.finish(ok({ session: session('B', { B: 'medium' }), settings: { default_model_id: 'B' } }))
    await model
    assert.deepEqual(await progresses(ready, 'authoritative model save cannot release initial send readiness'),
      { modelId: 'B', reasoningEffort: 'medium' })
    disconnect()
    initial.finish(failure()) // An aborted read must not become a user-facing failure.
    assert.equal(await state.ready(), 'B')
    console.log('PASS model mutation can supply authority while its own initial GET stalls; detached failures stay silent')
  }

  {
    const http = server()
    const old = selection()
    const leave = old.connect(null)
    const model = old.state.select('provider', 'B')
    const rejected = assert.rejects(model, /write failed/)
    const first = await http.next()
    const ready = assert.rejects(old.state.readySelection(), /write failed/)
    leave()
    first.finish(failure())
    await rejected
    await ready
    console.log('PASS detached model failure still rejects captured send readiness')
  }

  for (const field of ['model', 'thinking'] as const) {
    const http = server()
    const old = selection()
    const leaveOld = old.connect('rollback')
    const initial = await http.next()
    initial.finish(ok(session('A')))
    await old.state.ready()
    const mutation = field === 'model' ? old.state.select('provider', 'B') : old.state.setThinking('A', 'high')
    const rejected = assert.rejects(mutation, /write failed/)
    const write = await http.next()
    const captured = assert.rejects(old.state.readySelection(), /write failed/)
    write.finish(failure())
    const recoveryRead = await http.next() // Never finish this rollback GET either.
    const replacement = selection()
    const leaveNew = replacement.connect(null)
    const next = replacement.state.select('provider', 'D')
    const nextWrite = await progresses(http.next(), 'rollback GET occupies the global mutation FIFO')
    assert.equal(nextWrite.body.default_model_id, 'D')
    nextWrite.finish(ok({ default_model_id: 'D' }))
    await next
    assert.equal(await replacement.state.ready(), 'D')
    leaveOld()
    await progresses(rejected, 'detached rollback still holds its mutation result')
    await progresses(captured, 'detached rollback lost its captured failure')
    assert.equal(recoveryRead.signal?.aborted, true)
    leaveNew()
    console.log(`PASS ${field} rollback GET cannot block unrelated mutations; detached failures retain captured readiness`)
  }

  {
    const http = server()
    const changes: ApiChange[] = []
    const errors: string[] = []
    const stop = subscribeApiChanges((change) => { changes.push(change) })
    registerApiErrorReporter((message) => { errors.push(message) })
    try {
      const rejected = api.putInstruction('project:failure', 'B', 'A')
      const rejectedCheck = assert.rejects(rejected, /write failed/)
      const first = await http.next()
      const next = api.putInstruction('project:failure', 'C', 'A')
      assert.deepEqual(errors, [])
      first.finish(failure())
      await rejectedCheck
      const second = await http.next()
      assert.equal(second.body.content, 'C')
      assert.deepEqual(errors, ['write failed'])
      assert.deepEqual(changes, [], 'failed completion does not notify a commit')
      second.finish(ok({ content: 'C' }))
      await next
      assert.equal(changes.length, 1)
      const later = api.putInstruction('project:failure', 'D', 'C')
      const third = await http.next()
      third.finish(ok({ content: 'D' }))
      await later
      console.log('PASS failed instruction writes report once and do not poison the shared queue')
    } finally { stop(); registerApiErrorReporter(null) }
  }

  {
    const http = server()
    const { state, connect } = selection()
    const disconnect = connect(null)
    const model = state.select('provider', 'B')
    const rejected = assert.rejects(model, /write failed/)
    const first = await http.next()
    const thinking = state.setThinking('B', 'high')
    const ready = assert.rejects(state.readySelection(), /write failed/)
    first.finish(failure())
    await rejected
    const second = await http.next()
    assert.equal(second.path, '/api/models/B')
    assert.equal(state.getSnapshot().modelId, 'A', 'thinking does not prevent model rollback')
    second.finish(ok({ id: 'B', reasoning_effort: 'high' }))
    await thinking
    await ready
    assert.equal(state.getSnapshot().modelId, 'A')
    await assert.rejects(state.ready(), /write failed/, 'thinking success keeps the model failure')
    const retry = state.select('provider', 'B')
    const third = await http.next()
    third.finish(ok({ default_model_id: 'B' }))
    await retry
    assert.deepEqual(await state.readySelection(), { modelId: 'B', reasoningEffort: 'high' })
    disconnect()
    console.log('PASS default model failure survives thinking success; only model success clears it')
  }

  {
    const http = server()
    const { state, connect } = selection()
    const disconnect = connect('existing')
    const initial = await http.next()
    initial.finish(ok(session('A')))
    await state.ready()
    const model = state.select('provider', 'B')
    const rejected = assert.rejects(model, /write failed/)
    const first = await http.next()
    const thinking = state.setThinking('B', 'high')
    const ready = assert.rejects(state.readySelection(), /write failed/)
    first.finish(failure())
    const authoritative = await http.next()
    assert.equal(authoritative.path, '/api/sessions/existing')
    authoritative.finish(ok(session('A')))
    await rejected
    const second = await http.next()
    assert.equal(second.path, '/api/sessions/existing/thinking')
    assert.equal(state.getSnapshot().modelId, 'A')
    second.finish(ok(session('B', { B: 'high' })))
    await thinking
    await ready
    assert.equal(state.getSnapshot().modelId, 'A', 'thinking response cannot select an unpersisted model')
    const refreshed = state.refresh('existing')
    const reread = await http.next()
    reread.finish(ok(session('A', { B: 'high' })))
    await refreshed
    await assert.rejects(state.ready(), /write failed/, 'background refresh cannot clear the model error either')
    disconnect()
    console.log('PASS session model rollback reads authority independently of a later thinking revision')
  }

  {
    const http = server()
    const { state, connect } = selection()
    const disconnect = connect(null)
    const firstModel = state.select('provider', 'B')
    const firstRejected = assert.rejects(firstModel, /write failed/)
    const first = await http.next()
    let readySettled = false
    const ready = state.readySelection().then((result) => { readySettled = true; return result })
    const latestModel = state.select('provider', 'C')
    first.finish(failure())
    await firstRejected
    const second = await http.next()
    assert.equal(second.body.default_model_id, 'C')
    assert.equal(readySettled, false, 'superseded failure still waits for newer writes')
    const thinking = state.setThinking('C', 'medium')
    second.finish(ok({ default_model_id: 'C' }))
    await latestModel
    const third = await http.next()
    assert.equal(readySettled, false, 'readySelection also waits for a write added while waiting')
    third.finish(ok({ id: 'C', reasoning_effort: 'medium' }))
    await thinking
    assert.deepEqual(await ready, { modelId: 'C', reasoningEffort: 'medium' })
    disconnect()
    console.log('PASS readySelection waits for the newest FIFO tail despite superseded failures')
  }

  {
    const http = server()
    const { state, connect } = selection()
    const disconnect = connect(null)
    const thinking = state.setThinking('A', 'high')
    const rejected = assert.rejects(thinking, /write failed/)
    const first = await http.next()
    const model = state.select('provider', 'B')
    first.finish(failure())
    await rejected
    const second = await http.next()
    second.finish(ok({ default_model_id: 'B' }))
    await model
    await assert.rejects(state.readySelection(), /write failed/, 'model success does not clear thinking failure')
    const retry = state.setThinking('B', 'low')
    const third = await http.next()
    third.finish(ok({ id: 'B', reasoning_effort: 'low' }))
    await retry
    assert.deepEqual(await state.readySelection(), { modelId: 'B', reasoningEffort: 'low' })
    disconnect()
    console.log('PASS thinking errors and rollback are independent of model success')
  }

  {
    const http = server()
    const { state, connect } = selection()
    const disconnect = connect('focus')
    const initial = await http.next()
    initial.finish(ok(session('A')))
    await state.readySelection()
    const refresh = state.refresh('focus')
    const rejected = assert.rejects(refresh, /write failed/)
    const focusRead = await http.next()
    assert.deepEqual(await state.readySelection(), { modelId: 'A', reasoningEffort: undefined },
      'a pending background refresh does not stall an otherwise ready send')
    const model = state.select('provider', 'B')
    const write = await http.next()
    assert.equal(write.path, '/api/sessions/focus/model', 'background GETs do not block writes')
    write.finish(ok({ session: session('B'), settings: { default_model_id: 'B' } }))
    await model
    focusRead.finish(failure())
    await rejected
    assert.equal(await state.ready(), 'B', 'failed background reads preserve normal send readiness')
    disconnect()
    console.log('PASS background refresh latency/failure does not sacrifice normal send readiness')
  }

  {
    const http = server()
    const { state, connect } = selection()
    const disconnect = connect('authority-retry')
    const initial = await http.next()
    initial.finish(failure())
    await assert.rejects(state.readySelection(), /write failed/,
      'failed initial authority must not send with a leftover default')
    const retry = state.refresh('authority-retry')
    const reread = await http.next()
    reread.finish(ok(session('C', { C: 'high' })))
    await retry
    assert.deepEqual(await state.readySelection(), { modelId: 'C', reasoningEffort: 'high' })
    disconnect()
    console.log('PASS failed initial authority blocks stale selections but a successful reread recovers')
  }

  for (const succeeds of [true, false]) {
    const http = server()
    const { state, changes, broadcasts, connect } = selection()
    const leaveDraft = connect(null)
    const model = state.select('provider', 'B')
    const modelDone = succeeds ? model : assert.rejects(model, /write failed/)
    const oldWrite = await http.next()
    const thinking = state.setThinking('B', 'high')
    leaveDraft()
    const leaveSession = connect('created')
    state.updateDefault('old-default')
    const before = changes.length
    let readySettled = false
    const ready = state.readySelection().then((result) => { readySettled = true; return result })
    assert.equal(http.calls.length, 1, 'new session read waits for in-flight default writes')
    oldWrite.finish(succeeds ? ok({ default_model_id: 'B' }) : failure())
    await modelDone
    const oldThinking = await http.next()
    assert.equal(oldThinking.path, '/api/models/B', 'old accepted writes continue after session creation')
    assert.equal(changes.length, before, 'old model completion cannot update the new connection')
    oldThinking.finish(ok({ id: 'B', reasoning_effort: 'high' }))
    await thinking
    const authoritative = await http.next()
    assert.equal(authoritative.path, '/api/sessions/created')
    assert.equal(readySettled, false, 'normal send readiness includes the authoritative session read')
    assert.equal(changes.length, before, 'old thinking completion is also isolated')
    authoritative.finish(ok(session('C', { C: 'low' })))
    assert.deepEqual(await ready, { modelId: 'C', reasoningEffort: 'low' })
    assert.equal(state.getSnapshot().modelId, 'C', 'created session must not stay on the old default')
    assert.deepEqual(broadcasts, [])
    leaveSession()
    console.log(`PASS null -> session rereads authority after old default ${succeeds ? 'success' : 'failure'} and thinking`)
  }

  {
    const http = server()
    const { state, changes, connect } = selection()
    const leaveOld = connect('old')
    const oldRead = await http.next()
    leaveOld()
    const leaveNew = connect('new')
    const before = changes.length
    await state.refresh('old') // A delayed callback from the old BroadcastChannel.
    oldRead.finish(ok(session('old-model', { 'old-model': 'high' })))
    const newRead = await http.next()
    assert.equal(newRead.path, '/api/sessions/new')
    assert.equal(http.calls.length, 2, 'old lifecycle callback cannot refresh the new connection')
    assert.equal(changes.length, before, 'old in-flight refresh cannot publish into the new connection')
    newRead.finish(ok(session('new-model', { 'new-model': 'medium' })))
    assert.deepEqual(await state.readySelection(), { modelId: 'new-model', reasoningEffort: 'medium' })
    leaveNew()
    const after = changes.length
    await state.refresh('new')
    assert.equal(changes.length, after)
    assert.equal(http.calls.length, 2, 'unmounted connections do not start refreshes')
    console.log('PASS old refresh responses and lifecycle callbacks cannot cross session boundaries')
  }

  {
    const http = server()
    const { state, connect, changes } = selection()
    const leave = connect('loader')
    const initial = await http.next()
    initial.finish(ok(session('A', { A: 'low' })))
    await state.readySelection()
    const refresh = state.refresh('loader')
    const staleRead = await http.next()
    state.captureInitial('loader')('B', { B: 'high' })
    assert.deepEqual(state.getSnapshot(), { modelId: 'B', reasoningEfforts: { B: 'high' } })
    assert.deepEqual(await state.readySelection(), { modelId: 'B', reasoningEffort: 'high' })
    staleRead.finish(ok(session('A', { A: 'low' })))
    await refresh
    assert.equal(await state.ready(), 'B', 'older GET cannot undo loader authority')
    state.captureInitial('loader')('B', { B: 'medium' })
    assert.deepEqual(await state.readySelection(), { modelId: 'B', reasoningEffort: 'medium' })
    state.captureInitial('loader')('B', {})
    assert.deepEqual(state.getSnapshot().reasoningEfforts, {}, 'loader can remove old reasoning overrides')
    const count = changes.length
    state.captureInitial('loader')('B', {})
    assert.equal(changes.length, count, 'equal loader effort objects do not trigger redundant renders')
    leave()
    console.log('PASS loader model/effort updates supersede stale GETs, including effort-only updates and removal')
  }

  {
    const http = server()
    const { state, connect } = selection()
    const leave = connect('loader-pending-model')
    const initial = await http.next()
    initial.finish(ok(session('A')))
    await state.ready()
    const beforeChoice = state.captureInitial('loader-pending-model')
    const b = state.select('provider', 'B')
    const first = await http.next()
    const c = state.select('provider', 'C')
    const duringChoice = state.captureInitial('loader-pending-model')
    beforeChoice('external', { external: 'high' })
    duringChoice('external', { external: 'high' })
    assert.equal(state.getSnapshot().modelId, 'C', 'loader cannot replace a queued optimistic selection')
    let readySettled = false
    const ready = state.readySelection().then(value => { readySettled = true; return value })
    const refresh = state.refresh('loader-pending-model')
    first.finish(ok({ session: session('B'), settings: { default_model_id: 'B' } }))
    await b
    assert.equal(readySettled, false)
    const second = await http.next()
    second.finish(ok({ session: session('C', { C: 'low' }), settings: { default_model_id: 'C' } }))
    await c
    const read = await http.next()
    read.finish(ok(session('C', { C: 'low' })))
    await refresh
    duringChoice('external', { external: 'high' })
    assert.deepEqual(await ready, { modelId: 'C', reasoningEffort: 'low' },
      'a loader effect captured during a mutation cannot apply after it settles')
    state.captureInitial('loader-pending-model')('external', { external: 'high' })
    assert.equal(await state.ready(), 'external', 'a subsequent authoritative loader can update an explicitly selected session')
    leave()
    console.log('PASS loader generations preserve queued local models and readiness without permanently freezing explicit selections')
  }

  {
    const http = server()
    const { state, connect } = selection()
    const leave = connect('loader-pending-thinking')
    const initial = await http.next()
    initial.finish(ok(session('A', { A: 'low' })))
    await state.ready()
    const thinking = state.setThinking('A', 'high')
    const write = await http.next()
    const refresh = state.refresh('loader-pending-thinking')
    // Queue a background refresh while thinking is optimistic. The loader must
    // preserve that choice and supersede this read before its barrier releases.
    const loader = state.captureInitial('loader-pending-thinking')
    loader('A', { A: 'medium' })
    assert.equal(state.getSnapshot().reasoningEfforts.A, 'high')
    let readySettled = false
    const ready = state.readySelection().then(value => { readySettled = true; return value })
    await Promise.resolve()
    assert.equal(readySettled, false, 'loader authority cannot bypass unfinished thinking')
    write.finish(ok(session('A', { A: 'high' })))
    await thinking
    const read = await http.next()
    read.finish(ok(session('A', { A: 'low' })))
    await refresh
    loader('A', { A: 'medium' })
    assert.deepEqual(await ready, { modelId: 'A', reasoningEffort: 'high' })
    assert.equal(state.getSnapshot().reasoningEfforts.A, 'high', 'stale captured loader/GET cannot undo thinking completion')
    state.captureInitial('loader-pending-thinking')('A', { A: 'medium' })
    assert.equal((await state.readySelection()).reasoningEffort, 'medium')
    leave()
    console.log('PASS unfinished thinking survives loader revalidation and stale effects while send waits for completion')
  }

  {
    const http = server()
    const { state, connect, changes } = selection()
    const leaveA = connect('scope-A')
    const readA = await http.next()
    readA.finish(ok(session('A')))
    await state.ready()
    const oldLoader = state.captureInitial('scope-A')
    leaveA()
    const leaveB = connect('scope-B')
    const readB = await http.next()
    const count = changes.length
    oldLoader('old-loader', { 'old-loader': 'high' })
    state.captureInitial('scope-A')('old-loader', {})
    assert.equal(changes.length, count, 'loader scope mismatch cannot publish or authorize a new connection')
    let readySettled = false
    const readyB = state.readySelection().then(value => { readySettled = true; return value })
    await Promise.resolve()
    assert.equal(readySettled, false)
    readB.finish(ok(session('B', { B: 'low' })))
    assert.deepEqual(await readyB, { modelId: 'B', reasoningEffort: 'low' })
    leaveB()
    const leaveAgain = connect('scope-A')
    const readAgain = await http.next()
    oldLoader('old-loader', {})
    readAgain.finish(ok(session('new-A')))
    assert.equal(await state.ready(), 'new-A', 'A -> B -> A still has a different connection lifetime')
    leaveAgain()
    console.log('PASS old loader callbacks cannot cross sessions or reattach to a later lifetime of the same session')
  }

  {
    const http = server()
    const { state, connect } = selection()
    const leave = connect('loader-authority')
    const stalled = await http.next()
    const ready = state.readySelection()
    state.captureInitial('loader-authority')('B', { B: 'high' })
    assert.deepEqual(await progresses(ready, 'new loader authority did not wake readiness behind a stalled GET'),
      { modelId: 'B', reasoningEffort: 'high' })
    leave()
    stalled.finish(failure())
    assert.equal(await state.ready(), 'B')
    console.log('PASS a current loader supplies authority without waiting on an older stalled GET')
  }

  {
    const http = server()
    const { state, connect } = selection()
    const leave = connect('loader-failed-mutation')
    const initial = await http.next()
    initial.finish(ok(session('A')))
    await state.ready()
    const write = state.select('provider', 'B')
    const rejected = assert.rejects(write, /write failed/)
    const call = await http.next()
    call.finish(failure())
    const rollback = await http.next()
    rollback.finish(ok(session('A')))
    await rejected
    state.captureInitial('loader-failed-mutation')('external', {})
    assert.equal(state.getSnapshot().modelId, 'external')
    await assert.rejects(state.readySelection(), /write failed/, 'loader does not clear an unfinished recovery contract')
    leave()
    console.log('PASS loader synchronization preserves mutation failure readiness semantics')
  }

  for (const field of ['model', 'thinking'] as const) {
    const http = server()
    const { state, connect } = selection()
    const leave = connect(`loader-recovery-${field}`)
    const initial = await http.next()
    initial.finish(ok(session('A', { A: 'low' })))
    await state.ready()
    const first = field === 'model' ? state.select('provider', 'B') : state.setThinking('A', 'high')
    const rejected = assert.rejects(first, /write failed/)
    const failed = await http.next()
    failed.finish(failure())
    const recovery = await http.next() // Recovery is independent of the mutation FIFO.
    const next = field === 'model' ? state.select('provider', 'C') : state.setThinking('A', 'medium')
    const successful = await http.next()
    successful.finish(ok(field === 'model'
      ? { session: session('C', { C: 'high' }), settings: {} }
      : session('A', { A: 'medium' })))
    await next
    recovery.finish(ok(session('A', { A: 'low' })))
    await rejected
    state.captureInitial(`loader-recovery-${field}`)('external', { external: 'low' })
    assert.deepEqual(await state.readySelection(), { modelId: 'external', reasoningEffort: 'low' },
      'late older recovery settlement must not make a newer completed mutation look pending')
    leave()
    console.log(`PASS loader ${field} settlement generations stay monotonic across an older stalled rollback`)
  }

  {
    const browserWindow = Object.getOwnPropertyDescriptor(globalThis, 'window')!
    Reflect.deleteProperty(globalThis, 'window')
    try {
      const http = server()
      const old = selection()
      const leaveOld = old.connect(null)
      const b = old.state.select('provider', 'B')
      const first = await http.next()
      const replacement = selection()
      const leaveNew = replacement.connect(null)
      const c = replacement.state.select('provider', 'C')
      const second = await progresses(http.next(), 'SSR writes incorrectly share a browser FIFO')
      assert.equal(http.calls.length, 2, 'SSR mutations execute directly even while another request is pending')
      assert.equal(first.body.default_model_id, 'B')
      assert.equal(second.body.default_model_id, 'C')
      first.finish(ok({ default_model_id: 'B' }))
      second.finish(ok({ default_model_id: 'C' }))
      await Promise.all([b, c])
      assert.equal(await replacement.state.ready(), 'C')
      leaveOld()
      leaveNew()
      console.log('PASS SSR mutations remain direct and do not share browser queues')
    } finally { Object.defineProperty(globalThis, 'window', browserWindow) }
  }
} finally {
  clearTimeout(timeout)
  globalThis.fetch = originalFetch
  registerApiErrorReporter(null)
  if (originalWindow) Object.defineProperty(globalThis, 'window', originalWindow)
  else Reflect.deleteProperty(globalThis, 'window')
}
