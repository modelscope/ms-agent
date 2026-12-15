/** Replay real session event shapes through the UI's single reducer. */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { acknowledgeInput, acknowledgePromotion, conversationMessages, conversationPendingInputs, conversationPendingStatus, createInputSubmitter, failureMessages, initialChatState, isChatRequestRejected, reduceConversation, type ChatState, type ConversationEvent, type InputReceipt, type PendingInput } from '~/lib/sessionChat'
import type { AgentChunk, AgentInput } from '~/lib/agentProvider'
import { ApiError, api } from '~/lib/api'
import { draftFromMessage, readComposerDraft, saveComposerDraft, shouldRestoreSubmittedDraft } from '~/lib/composerDraft'
import { createSessionModelState } from '~/lib/sessionModel'

const input = (id: string): PendingInput => ({ input_id: id,
  request: { message: { role: 'user', content: id } }, delivery: 'steer',
  state: 'pending', held: null, dispatching: false, revision: 1 })
const chunk = (value: AgentChunk): ConversationEvent => ({ type: 'chunk', chunk: value, cursor: 'epoch:1' })
const delivered = (id: string): AgentChunk => ({ type: 'input', content: '', meta: {
  input_id: id, turn_id: 'task', segment_id: `assistant-${id}`,
  message: { role: 'user', content: id, files: [{ name: 'note.txt', path: 'note.txt' }] }
} })

function prepareLive() {
  const frames: AgentChunk[] = [
    delivered('initial'),
    { type: 'notice', content: 'Optional MCP unavailable', meta: { code: 'mcp_unavailable' } },
    { type: 'text', content: 'before', meta: {} },
    delivered('steer1'), delivered('steer2'), { type: 'text', content: 'after', meta: {} }
  ]
  let beforeDuplicate = reduceConversation(initialChatState(), { type: 'begin', turn_id: 'task', cursor: 'epoch:0' })
  beforeDuplicate.pending = [input('steer1'), input('steer2'), { ...input('queue'), delivery: 'queue' }]
  for (const frame of frames) beforeDuplicate = reduceConversation(beforeDuplicate, chunk(frame))
  const live = reduceConversation(beforeDuplicate, chunk(delivered('steer2')))
  return { frames, beforeDuplicate, live }
}

function prepareReplay() {
  const { frames, live } = prepareLive()
  return reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'epoch:20',
    history: [], frames, pending: live.pending, running: true, stopping: false, turn_id: 'task' })
}

function prepareComplete() {
  const timed = reduceConversation(prepareReplay(), chunk({ type: 'turn', content: '', meta: { elapsed_ms: 12000 } }))
  return reduceConversation(timed, { type: 'snapshot', cursor: 'epoch:30',
    history: [{ role: 'user', content: 'steer2', message_id: 'steer2', turn_id: 'task' },
      { role: 'assistant', content: 'after', message_id: 'assistant-steer2', turn_id: 'task' }],
    frames: [], pending: [], running: false, stopping: false, turn_id: null })
}

function preparePromotion() {
  const queued = { ...input('promoted'), delivery: 'queue' as const }
  const promoted: PendingInput = { ...queued, delivery: 'steer', revision: 2, submitted_at: 10,
    request: { message: { role: 'user', content: [{ type: 'text', text: 'correction' },
      { type: 'skill', id: 'writer', name: 'Writer' }], files: [{ name: 'note.txt', path: 'note.txt' }] } } }
  const waiting = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'epoch:40',
    history: [], frames: [delivered('initial'), { type: 'text', content: 'working', meta: {} }],
    pending: [queued, { ...input('waiting'), delivery: 'queue' }], running: true, turn_id: 'task' })
  const acknowledged = acknowledgePromotion(waiting, promoted)
  const inserting = reduceConversation(acknowledged, chunk({ type: 'text', content: ' more', meta: {} }))
  return { queued, promoted, waiting, acknowledged, inserting }
}

function prepareDispatching(): PendingInput {
  return { ...input('direct'), delivery: 'queue', dispatching: true,
    request: { message: { role: 'user', content: [{ type: 'text', text: 'normal input' },
      { type: 'skill', id: 'writer', name: 'Writer' }], files: [{ name: 'note.txt', path: 'note.txt' }] } } }
}

function prepareStarting() {
  const dispatching = prepareDispatching()
  const waiting = reduceConversation(initialChatState(), { type: 'state', cursor: 'epoch:43',
    pending: [dispatching, { ...input('waiting'), delivery: 'queue' }], running: false, turn_id: null })
  const begun = reduceConversation(waiting, { type: 'begin', cursor: 'epoch:44', turn_id: 'task' })
  const starting = reduceConversation(begun, chunk({ ...delivered('direct'),
    meta: { ...delivered('direct').meta, message: dispatching.request.message } }))
  return { dispatching, waiting, begun, starting }
}

function prepareProcessing() {
  const dispatching = prepareDispatching()
  const sending = { ...dispatching.request, input_id: dispatching.input_id }
  const acknowledged = acknowledgeInput(initialChatState(), dispatching)
  const optimisticBegin = reduceConversation(initialChatState(), { type: 'begin', cursor: 'epoch:45', turn_id: 'task' })
  const optimisticReplay = reduceConversation(optimisticBegin, { type: 'snapshot', cursor: 'epoch:46', history: [], frames: [], pending: [] })
  const processingBegin = reduceConversation(acknowledged, { type: 'begin', cursor: 'epoch:46', turn_id: 'task', elapsed_ms: 4000 })
  const processingReplay = reduceConversation(processingBegin, { type: 'snapshot', cursor: 'epoch:46', history: [],
    pending: [dispatching], running: true, turn_id: 'task', frames: [{ type: 'turn', content: '', meta: { elapsed_ms: 7000 } }] })
  const processingDelivery = reduceConversation(processingReplay, chunk({ ...delivered('direct'),
    meta: { ...delivered('direct').meta, message: dispatching.request.message } }))
  const nextQueued = { ...sending, input_id: 'next-queued', delivery: 'queue' as const }
  const nextSteer = { ...nextQueued, input_id: 'next-steer', delivery: 'steer' as const, expected_turn_id: 'task' }
  return { dispatching, sending, acknowledged, optimisticBegin, optimisticReplay,
    processingBegin, processingReplay, processingDelivery, nextQueued, nextSteer }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((accept, fail) => { resolve = accept; reject = fail })
  // Cleanup may reject a gate whose consumer has already failed an assertion.
  void promise.catch(() => {})
  return { promise, resolve, reject }
}

type Admission = { request: AgentInput; response: ReturnType<typeof deferred<InputReceipt>> }

function mockInputSubmitter(initialState: ChatState) {
  let state = initialState
  let sending: AgentInput[] = []
  let alive = true
  let closing = false
  const receipts: InputReceipt[] = []
  const sendingSnapshots: AgentInput[][] = []
  const calls: Admission[] = []
  const arrivals: ReturnType<typeof deferred<Admission>>[] = []
  const submitter = createInputSubmitter({
    getState: () => state,
    isAlive: () => alive,
    onSending: inputs => { sending = inputs; sendingSnapshots.push([...inputs]) },
    onReceipt: receipt => { receipts.push(receipt); state = acknowledgeInput(state, receipt.input, receipt.cursor) }
  })
  const submitInput = vi.spyOn(api, 'submitInput').mockImplementation(request => {
    if (closing) return Promise.reject(new ApiError('Test finished', 400, 400))
    const call = { request: { ...request }, response: deferred<InputReceipt>() }
    const index = calls.push(call) - 1
    ;(arrivals[index] ??= deferred<Admission>()).resolve(call)
    return call.response.promise
  })
  return {
    get state() { return state },
    set state(value: ChatState) { state = value },
    get sending() { return sending },
    receipts, sendingSnapshots, calls,
    submit(request: AgentInput) {
      const task = submitter.submit(request)
      // Attach immediately; assertions may observe a rejection after another admission starts.
      void task.catch(() => {})
      return task
    },
    settled: submitter.settled,
    deactivate() { alive = false },
    async call(index: number): Promise<Admission> {
      const arrival = arrivals[index] ??= deferred<Admission>()
      let timer: ReturnType<typeof setTimeout> | undefined
      try {
        return await Promise.race([arrival.promise, new Promise<never>((_, reject) => {
          timer = setTimeout(() => reject(new Error(`Admission ${index} did not start`)), 5000)
        })])
      } finally { clearTimeout(timer) }
    },
    async close() {
      closing = true
      alive = false
      const failure = new ApiError('Test view closed', 400, 400)
      for (const arrival of arrivals) arrival?.reject(failure)
      for (const call of calls) call.response.reject(failure)
      try { await submitter.settled() }
      finally { submitInput.mockRestore() }
    }
  }
}

async function withInputSubmitter(state: ChatState, check: (control: ReturnType<typeof mockInputSubmitter>) => Promise<void>) {
  const control = mockInputSubmitter(state)
  try { await check(control) }
  finally { await control.close() }
}

function receiptFor(request: AgentInput, state: ChatState, session_id = request.session_id ?? 'created-session', dispatching = false): InputReceipt {
  expect(request.input_id, 'each HTTP admission has an independently allocated input ID').toBeTruthy()
  const admitted: PendingInput = { input_id: request.input_id!, request,
    delivery: request.delivery ?? 'queue', state: 'pending', held: null, dispatching, revision: 1 }
  const [epoch, sequence] = (state.cursor ?? 'receipt:0').split(':')
  const cursor = `${epoch}:${(Number(sequence) || 0) + 1}`
  return { cursor, session_id, project_id: request.project_id ?? 'test-project', input: admitted,
    pending: [...state.pending, admitted], running: state.running, stopping: state.stopping, turn_id: state.turn_id }
}

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('pending input status', () => {
  it('distinguishes idle, dispatching, submitted and queued inputs', () => {
    expect(conversationPendingStatus([])).toBe(null)
    expect(conversationPendingStatus([{ ...input('direct'), dispatching: true }])).toBe(null)
    expect(conversationPendingStatus([{ ...input('promoted'), submitted_at: 1 }])).toBe(null)
    expect(conversationPendingStatus([input('queued')])).toBe('queued')
  })

  it.each(['stopped', 'error', 'restart', 'unavailable'])('marks held inputs as paused: %s', held => {
    expect(conversationPendingStatus([{ ...input('paused'), held }])).toBe('paused')
    expect(conversationPendingStatus([input('queued'), { ...input('paused'), held }])).toBe('paused')
    expect(conversationPendingStatus([{ ...input('paused'), held, submitted_at: 1 }])).toBe('paused')
  })
})

describe('session event replay', () => {
  it('orders multiple steering inputs, preserves notices and deduplicates delivery', () => {
    const { beforeDuplicate, live } = prepareLive()
    expect(beforeDuplicate.active.filter(i => i.message.role === 'user').map(i => i.message.content)).toStrictEqual(['initial', 'steer1', 'steer2'])
    expect(beforeDuplicate.pending.map(i => i.input_id)).toStrictEqual(['queue'])
    expect(beforeDuplicate.active[1].message.content).toBe('before')
    expect(beforeDuplicate.active[1].message.parts?.some(part =>
      part.kind === 'notice' && part.code === 'mcp_unavailable')).toBeTruthy()
    expect(beforeDuplicate.active.at(-1)?.message.content).toBe('after')
    expect(live.active.length, 'duplicate delivery must not add bubbles').toBe(beforeDuplicate.active.length)
  })

  it('replays the live messages and accepts authoritative turn timing and attachments', () => {
    const { live } = prepareLive()
    const replay = prepareReplay()
    expect(replay.active.map(i => ({ ...i.message, turnStartedAt: undefined }))).toStrictEqual(
      live.active.map(i => ({ ...i.message, turnStartedAt: undefined })))
    const timed = reduceConversation(replay, chunk({ type: 'turn', content: '', meta: { elapsed_ms: 12000 } }))
    expect(Math.abs(Date.now() - timed.active.at(-1)!.message.turnStartedAt! - 12000) < 100).toBeTruthy()
    expect(timed.active[0].message.files?.[0].name).toBe('note.txt')
  })

  it('commits completed messages to canonical history', () => {
    const complete = prepareComplete()
    expect(complete.active.length).toBe(0)
    expect(complete.history.length).toBe(2)
    expect(complete.history[0].id).toBe('steer2')
    expect(complete.running).toBe(false)
  })

  it('takes pending ordering from authoritative state', () => {
    const { live } = prepareLive()
    const reordered = reduceConversation(live, { type: 'state', cursor: 'epoch:21', pending: [input('second'), input('first')], running: true, turn_id: 'task' })
    expect(reordered.pending.map(item => item.input_id)).toStrictEqual(['second', 'first'])
  })
})

describe('queue promotion', () => {
  it('preserves skills and attachments without sealing the running reply', () => {
    const { waiting, acknowledged, inserting } = preparePromotion()
    expect(conversationMessages(waiting).length, 'queued inputs must not appear in conversation').toBe(2)
    expect(conversationMessages(acknowledged).map(item => item.message.role)).toStrictEqual(['user', 'assistant', 'user'])
    expect(conversationMessages(acknowledged).at(-1)!.message.content).toBe('correction')
    expect(conversationMessages(acknowledged).at(-1)!.message.files?.[0].name).toBe('note.txt')
    expect(conversationMessages(acknowledged).at(-1)!.message.segments?.[1].type).toBe('skill')
    expect(acknowledged.active.at(-1)!.status, 'acknowledgment must not seal the running reply').toBe('updating')
    expect(inserting.active.at(-1)!.message.content).toBe('working more')
    expect(conversationMessages(inserting).at(-1)!.message.content).toBe('correction')
  })

  it('does not undo a hold or replace a newer revision with a late response', () => {
    const { promoted, inserting } = preparePromotion()
    const held = { ...promoted, held: 'stopped' }
    const stopped = { ...inserting, pending: [held] }
    expect(conversationMessages(stopped).filter(item => item.id === promoted.input_id).length).toBe(0)
    expect(acknowledgePromotion(stopped, promoted), 'late HTTP response must not undo a hold').toBe(stopped)
    expect(acknowledgePromotion({ ...inserting, pending: [{ ...promoted, revision: 3 }] }, promoted).pending[0].revision).toBe(3)
  })

  it('replays promoted inputs and orders multiple promotions by submission time', () => {
    const { promoted, inserting } = preparePromotion()
    const snapshot = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'epoch:41',
      history: [], frames: [delivered('initial'), { type: 'text', content: 'working more', meta: {} }],
      pending: inserting.pending, running: true, turn_id: 'task' })
    expect(conversationMessages(snapshot).map(item => item.id)).toStrictEqual(conversationMessages(inserting).map(item => item.id))
    const second = { ...input('second'), revision: 2, submitted_at: 20 }
    expect(conversationMessages({ ...inserting, pending: [second, promoted] }).slice(-2).map(item => item.id)).toStrictEqual(['promoted', 'second'])
  })

  it('does not resurrect delivered promotions or duplicate canonical history', () => {
    const prepared = preparePromotion()
    const promoted = prepared.promoted
    const inputFrame: AgentChunk = { ...delivered('promoted'), meta: { ...delivered('promoted').meta, message: promoted.request.message } }
    const inserting = reduceConversation(prepared.inserting, chunk(inputFrame))
    expect(conversationMessages(inserting).filter(item => item.id === promoted.input_id).length).toBe(1)
    expect(inserting.active.at(-1)!.id).toBe('assistant-promoted')
    expect(acknowledgePromotion(inserting, promoted), 'late acknowledgment must not resurrect a delivered input').toBe(inserting)
    const committed = reduceConversation(inserting, { type: 'snapshot', cursor: 'epoch:42',
      history: [{ role: 'user', content: 'correction', message_id: 'promoted', turn_id: 'task' }],
      frames: [], pending: [promoted], running: false, turn_id: null })
    expect(conversationMessages(committed).filter(item => item.id === promoted.input_id).length).toBe(1)
  })

  it('moves an idle promotion to the queue head with a processing projection', () => {
    const { queued, promoted } = preparePromotion()
    const idle = acknowledgePromotion({ ...initialChatState(), pending: [input('waiting'), queued] }, { ...promoted, delivery: 'queue' })
    expect(idle.pending.map(item => item.input_id)).toStrictEqual(['promoted', 'waiting'])
    expect(conversationMessages(idle).length).toBe(2)
  })
})

describe('dispatching and local input projection', () => {
  it('preserves direct input and processing IDs through begin, replay and delivery', () => {
    const { waiting, begun, starting } = prepareStarting()
    expect(conversationMessages(waiting).map(item => item.id)).toStrictEqual(['direct', 'direct-processing'])
    expect(conversationMessages(waiting)[0].message.content).toBe('normal input')
    expect(conversationMessages(waiting)[0].message.files?.[0].name).toBe('note.txt')
    expect(conversationMessages(waiting)[0].message.segments?.[1].type).toBe('skill')
    expect(conversationMessages(begun).map(item => item.id)).toStrictEqual(['direct', 'direct-processing'])
    const startingReplay = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'epoch:44',
      history: [], frames: [], pending: begun.pending, running: true, turn_id: 'task' })
    expect(conversationMessages(startingReplay).map(item => item.id)).toStrictEqual(['direct', 'direct-processing'])
    expect(conversationMessages(starting).filter(item => item.id === 'direct').length).toBe(1)
    expect(starting.pending.map(item => item.input_id)).toStrictEqual(['waiting'])
  })

  it('hides held and non-dispatching canonical inputs', () => {
    const dispatching = prepareDispatching()
    expect(conversationMessages({ ...initialChatState(), pending: [{ ...dispatching, held: 'stopped' }] }).length).toBe(0)
    expect(conversationMessages({ ...initialChatState(), pending: [{ ...dispatching, dispatching: false }] }).length).toBe(0)
  })

  it('projects a local input with skills and files but no invented duration', () => {
    const { sending } = prepareProcessing()
    const optimistic = conversationMessages(initialChatState(), [sending])
    expect(optimistic.length).toBe(2)
    expect(optimistic[1].message.role).toBe('assistant')
    expect(optimistic[1].status).toBe('loading')
    expect(optimistic[1].message.turnStartedAt, 'no invented client duration before server timing').toBe(undefined)
    expect(optimistic[0].status).toBe('success')
    expect(optimistic[0].message.content).toBe('normal input')
    expect(optimistic[0].message.segments?.[1].type).toBe('skill')
    expect(optimistic[0].message.files?.[0].path).toBe('note.txt')
    expect(conversationMessages(initialChatState(), []).length, 'rejection removes only the local input').toBe(0)
  })

  it('projects a rejected input and keeps the local error through snapshots', () => {
    const { sending } = prepareProcessing()
    const rejected = failureMessages('ValueError: The selected model is not available', sending.message)
    expect(rejected.map(item => item.message.role)).toStrictEqual(['user', 'assistant'])
    expect(rejected[0].message.content).toBe('normal input')
    expect(rejected[0].message.segments?.[1].type).toBe('skill')
    expect(rejected[0].message.files?.[0].path).toBe('note.txt')
    expect(rejected[1].message.parts).toStrictEqual([{ kind: 'error', text: 'ValueError: The selected model is not available', recoverable: false }])
    expect(rejected[1].status).toBe('error')
    expect(conversationMessages(initialChatState(), [], rejected).length).toBe(2)
    const rejectedSnapshot = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'epoch:failure', history: [], frames: [], pending: [] })
    expect(conversationMessages(rejectedSnapshot, [], rejected).length, 'snapshot must not erase the local rejection').toBe(2)
  })
})

describe('failure classification and history isolation', () => {
  it.each([400, 403, 404, 409, 422])('classifies HTTP and gateway-envelope rejection: %s', code => {
    expect(isChatRequestRejected(new ApiError('Rejected', code, code))).toBeTruthy()
    expect(isChatRequestRejected(new ApiError('Gateway rejected', 200, code))).toBeTruthy()
  })

  it.each([0, 408, 429, 500, 502, 503])('does not classify transient HTTP failure as rejection: %s', code => {
    expect(isChatRequestRejected(new ApiError('Transient failure', code, code))).toBe(false)
  })

  it('does not classify a network error as rejection', () => {
    expect(isChatRequestRejected(new TypeError('Network unavailable'))).toBe(false)
  })

  it.each(['Permission update failed', 'Queue revision conflict', 'Attachment upload rejected',
    'Context compaction failed', 'Stop request rejected', 'Question response rejected', 'Fork request rejected'])(
    'preserves canonical history when projecting a local error: %s', reason => {
      const complete = prepareComplete()
      const projected = conversationMessages(complete, [], failureMessages(reason))
      expect(projected.slice(0, complete.history.length)).toStrictEqual(complete.history)
      expect(projected.at(-1)?.message.parts).toStrictEqual([{ kind: 'error', text: reason, recoverable: false }])
    })

  it('does not invent user messages for model changes or mutate history for worker failures', () => {
    const complete = prepareComplete()
    const modelFailure = failureMessages('The provider is disabled')
    expect(modelFailure.length, 'model changes do not invent a user message').toBe(1)
    expect(modelFailure[0].message.parts?.[0].kind).toBe('error')
    const workerFailure = reduceConversation(complete, { type: 'failure', cursor: 'epoch:failure', message: 'RuntimeError: Could not load tools' })
    expect(conversationMessages(workerFailure).at(-1)?.message.parts?.[0].kind).toBe('error')
    expect(conversationMessages(complete).length, 'local failure projection must not change canonical history').toBe(2)
  })
})

describe('input receipts and processing timing', () => {
  it('deduplicates admission and respects delivery, holds and queue state', () => {
    const { dispatching, sending, acknowledged } = prepareProcessing()
    const { starting } = prepareStarting()
    const optimistic = conversationMessages(initialChatState(), [sending])
    expect(conversationMessages(acknowledged)[0].status, 'HTTP admission must not leave a gap before SSE').toBe('success')
    expect(conversationMessages(acknowledged, [sending]).length).toBe(2)
    expect(conversationMessages(acknowledged, [sending])[1].id, 'receipt preserves the processing row').toBe(optimistic[1].id)
    expect(acknowledgeInput(acknowledged, dispatching)).toBe(acknowledged)
    expect(acknowledgeInput(starting, dispatching), 'late receipt must not resurrect a delivered input').toBe(starting)
    const heldAdmission = { ...initialChatState(), pending: [{ ...dispatching, held: 'stopped', revision: 2 }] }
    expect(acknowledgeInput(heldAdmission, dispatching), 'late receipt must not undo a hold').toBe(heldAdmission)
    expect(conversationMessages(heldAdmission, [sending]).length).toBe(0)
    const waitingAdmission = acknowledgeInput(initialChatState(), { ...dispatching, dispatching: false })
    expect(conversationMessages(waitingAdmission, [sending]).length, 'admitted queue replaces the local bubble').toBe(0)
    expect(acknowledgeInput(initialChatState(), { ...dispatching, state: 'delivered' }).pending.length).toBe(0)
  })

  it('preserves an unacknowledged input through begin and snapshot', () => {
    const { sending, optimisticBegin, optimisticReplay } = prepareProcessing()
    expect(conversationMessages(optimisticBegin, [sending]).length, 'begin must preserve the unacknowledged input and processing').toBe(2)
    expect(conversationMessages(optimisticReplay, [sending]).length).toBe(2)
  })

  it('preserves the processing row and server timing through replay, delivery and done', () => {
    const dispatching = prepareDispatching()
    const sending = { ...dispatching.request, input_id: dispatching.input_id }
    const acknowledged = acknowledgeInput(initialChatState(), dispatching)
    const optimistic = conversationMessages(initialChatState(), [sending])
    const processingBegin = reduceConversation(acknowledged, { type: 'begin', cursor: 'epoch:46', turn_id: 'task', elapsed_ms: 4000 })
    const processingRow = conversationMessages(processingBegin, [sending])[1]
    expect(processingRow.id).toBe(optimistic[1].id)
    expect(Math.abs(Date.now() - processingRow.message.turnStartedAt! - 4000) < 100).toBeTruthy()
    const processingReplay = reduceConversation(processingBegin, { type: 'snapshot', cursor: 'epoch:46', history: [],
      pending: [dispatching], running: true, turn_id: 'task', frames: [{ type: 'turn', content: '', meta: { elapsed_ms: 7000 } }] })
    expect(conversationMessages(processingReplay)[1].id).toBe(optimistic[1].id)
    expect(Math.abs(Date.now() - conversationMessages(processingReplay)[1].message.turnStartedAt! - 7000) < 100).toBeTruthy()
    const processingDelivery = reduceConversation(processingReplay, chunk({ ...delivered('direct'),
      meta: { ...delivered('direct').meta, message: dispatching.request.message } }))
    expect(conversationMessages(processingDelivery, [sending]).map(item => item.id)).toStrictEqual(['direct', 'assistant-direct'])
    expect(Math.abs(Date.now() - processingDelivery.active[1].message.turnStartedAt! - 7000) < 100).toBeTruthy()
    const processingDone = reduceConversation(processingDelivery, chunk({ type: 'done', content: '', meta: { duration_ms: 9000 } }))
    expect(conversationMessages(processingDone, [sending])[1].message.loopDurationMs).toBe(9000)
    expect(conversationMessages(processingDone, [sending])[1].status).toBe('success')
  })

  it('does not resurrect inputs delivered or committed before HTTP receipts', () => {
    const { dispatching, sending, optimisticReplay } = prepareProcessing()
    const inputBeforeReceipt = reduceConversation(optimisticReplay, chunk({ ...delivered('direct'),
      meta: { ...delivered('direct').meta, message: dispatching.request.message } }))
    expect(conversationMessages(inputBeforeReceipt, [sending]).filter(item => item.id === 'direct').length).toBe(1)
    expect(acknowledgeInput(inputBeforeReceipt, dispatching)).toBe(inputBeforeReceipt)
    const historyBeforeReceipt = reduceConversation(inputBeforeReceipt, { type: 'snapshot', cursor: 'epoch:47',
      history: [{ role: 'user', content: 'normal input', message_id: 'direct', turn_id: 'task' }], frames: [], pending: [] })
    expect(conversationMessages(historyBeforeReceipt, [sending]).length).toBe(1)
    expect(acknowledgeInput(historyBeforeReceipt, dispatching)).toBe(historyBeforeReceipt)
  })
})

describe('pending queue previews', () => {
  it('does not mutate canonical state and replaces only accepted or delivered previews', () => {
    const { processingDelivery, nextQueued, acknowledged } = prepareProcessing()
    expect(conversationMessages(processingDelivery, [nextQueued]).map(item => item.id),
      'a consecutive queue submission must not appear as a delivered user message').toStrictEqual(['direct', 'assistant-direct'])
    const localQueue = conversationPendingInputs(processingDelivery, [nextQueued])
    expect(localQueue.map(item => item.input_id)).toStrictEqual(['next-queued'])
    expect(localQueue[0].dispatching).toBe(false)
    expect(localQueue[0].submitted_at).toBe(undefined)
    expect(localQueue[0].request.message, 'queued previews preserve skills and attachments').toBe(nextQueued.message)
    expect(processingDelivery.pending.length, 'a local queue preview must not mutate server state').toBe(0)
    expect(processingDelivery.active[1].status, 'queueing does not finish the current reply').toBe('loading')
    const nextReceipt: PendingInput = { ...input('next-queued'), delivery: 'queue', request: nextQueued }
    const queuedReceipt = acknowledgeInput(processingDelivery, nextReceipt)
    expect(conversationPendingInputs(queuedReceipt, [nextQueued])[0], 'the receipt replaces the local preview').toBe(nextReceipt)
    expect(conversationMessages(queuedReceipt, [nextQueued]).map(item => item.id)).toStrictEqual(['direct', 'assistant-direct'])
    expect(conversationPendingInputs(processingDelivery, []).length, 'failure removes the unaccepted queue preview').toBe(0)
    expect(conversationPendingInputs(acknowledged, [nextQueued]).map(item => item.input_id)).toStrictEqual(['direct', 'next-queued'])
    expect(conversationMessages(acknowledged, [nextQueued]).map(item => item.id)).toStrictEqual(['direct', 'direct-processing'])
    const nextDelivery = reduceConversation(queuedReceipt, chunk(delivered('next-queued')))
    expect(conversationPendingInputs(nextDelivery, [nextQueued]).length, 'canonical delivery removes the queued preview').toBe(0)
    expect(conversationMessages(nextDelivery, [nextQueued]).filter(item => item.id === 'next-queued').length).toBe(1)
  })

  it('queues behind a known active turn but not behind the first submission itself', () => {
    const { optimisticBegin, nextQueued, sending } = prepareProcessing()
    expect(conversationPendingInputs(optimisticBegin, [{ ...nextQueued, expected_turn_id: 'task' }]).length,
      'a known active turn queues input even before its first output').toBe(1)
    expect(conversationPendingInputs(optimisticBegin, [{ ...sending, expected_turn_id: null }]).length,
      'the first submission must not be queued behind its own begin').toBe(0)
  })

  it('projects active steering immediately but queues during stopping and sends directly when idle', () => {
    const { processingDelivery, nextSteer, sending } = prepareProcessing()
    const { promoted } = preparePromotion()
    expect(conversationPendingInputs(processingDelivery, [nextSteer])).toStrictEqual(processingDelivery.pending)
    expect(conversationMessages(processingDelivery, [nextSteer]).at(-1)?.id, 'explicit steering remains immediate').toBe('next-steer')
    expect(conversationMessages({ ...processingDelivery, pending: [promoted] }).filter(item =>
      item.message.role === 'assistant' && item.status === 'loading').length, 'steering shares the running process').toBe(1)
    expect(conversationMessages({ ...initialChatState(), stopping: true }, [sending]).length, 'stopping keeps new submissions in the queue').toBe(0)
    const stoppingSteer = { ...processingDelivery, stopping: true }
    expect(conversationPendingInputs(stoppingSteer, [nextSteer]).length, 'stopping prevents an optimistic steering bypass').toBe(1)
    expect(conversationMessages(stoppingSteer, [nextSteer]).map(item => item.id)).toStrictEqual(['direct', 'assistant-direct'])
    const idleSteer = { ...nextSteer, expected_turn_id: null }
    expect(conversationPendingInputs(initialChatState(), [idleSteer])).toStrictEqual([])
    expect(conversationMessages(initialChatState(), [idleSteer])[0].id, 'an empty idle queue still sends directly').toBe(idleSteer.input_id)
  })

  it.each(['stopped', 'error', 'restart', 'unavailable'])('inherits a paused queue and resumes only its head: %s', reason => {
    const { processingDelivery, nextQueued, nextSteer } = prepareProcessing()
    const paused: ChatState = { ...initialChatState(), pending: [{ ...input('paused'), delivery: 'queue', held: reason }] }
    for (const delivery of ['queue', 'steer'] as const) {
      const requests = [nextQueued, { ...nextQueued, input_id: 'paused-two' }]
        .map(request => ({ ...request, delivery, expected_turn_id: null }))
      const previews = conversationPendingInputs(paused, requests)
      expect(previews.map(item => item.input_id)).toStrictEqual(['paused', ...requests.map(request => request.input_id)])
      expect(previews.every(item => item.held === reason && !item.dispatching), 'idle submissions inherit the paused queue').toBeTruthy()
      expect(previews.slice(1).every(item => item.delivery === 'queue' && item.revision === 0)).toBeTruthy()
      expect(conversationMessages(paused, requests).length, 'paused submissions must not flash conversation bubbles').toBe(0)
      expect(paused.pending.length, 'previewing pause must not mutate canonical state').toBe(1)
      const receipt = { ...previews[1], revision: 1 }
      const admitted = acknowledgeInput(paused, receipt)
      expect(conversationMessages(admitted, requests).length).toBe(0)
      expect(conversationPendingInputs(admitted, requests)[1]).toBe(receipt)
      const resumed = reduceConversation(admitted, { type: 'state', cursor: 'epoch:resume', running: false, turn_id: null,
        pending: previews.map((item, index) => ({ ...item, held: null, revision: 1, dispatching: index === 0 })) })
      expect(conversationMessages(resumed).map(item => item.id), 'resume dispatches only the queue head').toStrictEqual(['paused', 'paused-processing'])
    }
    const activePaused = { ...processingDelivery, pending: paused.pending }
    expect(conversationPendingInputs(activePaused, [nextQueued]).at(-1)?.held).toBe(reason)
    expect(conversationPendingInputs(activePaused, [nextSteer]).length, 'active steering still bypasses the queue').toBe(1)
    expect(conversationMessages(activePaused, [nextSteer]).at(-1)?.id).toBe(nextSteer.input_id)
  })

  it('projects multiple simultaneous queues without extra processing rows or canonical mutation', () => {
    const { processingDelivery, nextQueued, nextSteer } = prepareProcessing()
    const replyQueues: readonly AgentInput[] = [nextQueued, { ...nextQueued, input_id: 'queue-two' },
      { ...nextQueued, input_id: 'queue-three' }]
    expect(conversationMessages(processingDelivery, replyQueues).map(item => item.id),
      'multiple queued submissions must not enter the running conversation').toStrictEqual(['direct', 'assistant-direct'])
    const replyQueuePreviews = conversationPendingInputs(processingDelivery, replyQueues)
    expect(replyQueuePreviews.map(item => item.input_id)).toStrictEqual(['next-queued', 'queue-two', 'queue-three'])
    expect(replyQueuePreviews.every(item => !item.dispatching && item.submitted_at === undefined)).toBeTruthy()
    expect(replyQueuePreviews.every(item => item.request.message === nextQueued.message)).toBeTruthy()
    expect(processingDelivery.pending.length, 'multiple local previews must not mutate canonical pending inputs').toBe(0)
    const mixedSending: readonly AgentInput[] = [replyQueues[0], nextSteer, replyQueues[1]]
    expect(conversationPendingInputs(processingDelivery, mixedSending).map(item => item.input_id),
      'steer is immediate while queue stays in the pending panel').toStrictEqual(['next-queued', 'queue-two'])
    expect(conversationMessages(processingDelivery, mixedSending).map(item => item.id)).toStrictEqual(['direct', 'assistant-direct', 'next-steer'])
    expect(conversationMessages(processingDelivery, mixedSending).filter(item =>
      item.message.role === 'assistant' && ['loading', 'updating'].includes(item.status)).length).toBe(1)
  })

  it('sends only the first idle burst input directly and deduplicates either receipt order', () => {
    const { sending, dispatching } = prepareProcessing()
    const idleBurst: readonly AgentInput[] = ['burst-first', 'burst-second', 'burst-third'].map(input_id =>
      ({ ...sending, input_id, delivery: 'queue', expected_turn_id: null }))
    expect(conversationMessages(initialChatState(), idleBurst).map(item => item.id),
      'only the first idle submission is direct').toStrictEqual(['burst-first', 'burst-first-processing'])
    expect(conversationPendingInputs(initialChatState(), idleBurst).map(item => item.input_id),
      'later simultaneous idle submissions preview as queued').toStrictEqual(['burst-second', 'burst-third'])
    const burstAdmission: PendingInput = { ...dispatching, input_id: 'burst-first', request: idleBurst[0] }
    const burstHTTPFirst = acknowledgeInput(initialChatState(), burstAdmission)
    expect(conversationMessages(burstHTTPFirst, idleBurst).map(item => item.id),
      'HTTP admission deduplicates only the matching local submission').toStrictEqual(['burst-first', 'burst-first-processing'])
    expect(conversationPendingInputs(burstHTTPFirst, idleBurst).map(item => item.input_id)).toStrictEqual(['burst-first', 'burst-second', 'burst-third'])
    const burstFrame = chunk({ ...delivered('burst-first'),
      meta: { ...delivered('burst-first').meta, message: idleBurst[0].message } })
    for (const canonical of [reduceConversation(initialChatState(), burstFrame),
      reduceConversation(burstHTTPFirst, burstFrame)]) {
      expect(conversationMessages(canonical, idleBurst).map(item => item.id),
        'canonical delivery deduplicates before or after HTTP').toStrictEqual(['burst-first', 'assistant-burst-first'])
      expect(conversationPendingInputs(canonical, idleBurst).map(item => item.input_id),
        'canonical delivery must not drop other local previews').toStrictEqual(['burst-second', 'burst-third'])
      expect(acknowledgeInput(canonical, burstAdmission), 'late HTTP receipt cannot resurrect the first input').toBe(canonical)
    }
  })
})

describe('late receipt cursor isolation', () => {
  it('respects withdrawals across epochs and only accepts a newer admission', () => {
    const dispatching = prepareDispatching()
    const withdrawnBeforeReceipt = reduceConversation(
      reduceConversation(initialChatState(), { type: 'state', cursor: 'withdrawal:10', pending: [dispatching] }),
      { type: 'state', cursor: 'withdrawal:11', pending: [] })
    for (const cursor of ['withdrawal:10', 'withdrawal:11', 'previous-epoch:99']) {
      expect(acknowledgeInput(withdrawnBeforeReceipt, dispatching, cursor),
        'an authoritative removal cannot be undone by an older or previous-epoch admission').toBe(withdrawnBeforeReceipt)
    }
    expect(acknowledgeInput(withdrawnBeforeReceipt, dispatching, 'withdrawal:12').pending.length,
      'an admission newer than the last applied SSE state still appears immediately').toBe(1)
    const snapshotAfterWithdrawal = reduceConversation(initialChatState(), {
      type: 'snapshot', cursor: 'withdrawal:20', history: [], pending: [] })
    expect(acknowledgeInput(snapshotAfterWithdrawal, dispatching, 'withdrawal:10')).toBe(snapshotAfterWithdrawal)
  })
})

describe('composer drafts and authorization replay', () => {
  it('restores submitted drafts only at exactly the same revision', () => {
    const submittedRevision = 7
    expect(shouldRestoreSubmittedDraft(submittedRevision, submittedRevision), 'an unchanged draft may be restored').toBe(true)
    for (const change of ['text edit', 'attachment change', 'another submission']) {
      let currentRevision = submittedRevision
      currentRevision += 1
      expect(shouldRestoreSubmittedDraft(submittedRevision, currentRevision), `${change} prevents restoring an older draft`).toBe(false)
    }
    expect(shouldRestoreSubmittedDraft(submittedRevision, submittedRevision - 1), 'restoration requires strict revision equality').toBe(false)
  })

  it('round-trips duplicate skill slots and files while editing a queued draft', () => {
    const editable = draftFromMessage({ role: 'user', content: [
      { type: 'text', text: 'before\n' }, { type: 'skill', id: 'writer', name: 'Writer' },
      { type: 'text', text: '\nafter' }, { type: 'skill', id: 'writer', name: 'Writer' }
    ], files: [{ name: 'note.txt', path: 'note.txt', size: 12, type: 'file' },
      { name: 'image.png', path: 'image.png', size: 24, type: 'image', url: '/image.png' }] })
    expect(editable.delivery).toBe('queue')
    expect(editable.text).toBe('before\n\nafter')
    expect(editable.slots.map(slot => slot.type)).toStrictEqual(['text', 'tag', 'text', 'tag'])
    expect(new Set(editable.skills.map(skill => skill.key)).size).toBe(2)
    expect(editable.files.map(file => [file.path, file.byte, file.status])).toStrictEqual([['note.txt', 12, 'done'], ['image.png', 24, 'done']])
    try {
      saveComposerDraft('queued-edit', editable)
      expect(readComposerDraft('queued-edit')?.delivery).toBe('queue')
      saveComposerDraft('queued-edit', { text: '', skills: [], slots: [], files: [] })
      expect(readComposerDraft('queued-edit')).toBe(undefined)
    } finally {
      saveComposerDraft('queued-edit', { text: '', skills: [], slots: [], files: [] })
    }
  })

  it('replays authorization updates by call ID and replaces the approved step with its tool result', () => {
    const authorizationFrames: AgentChunk[] = [
      ...['first', 'second'].map(call_id => ({ type: 'step' as const, content: '', meta: {
        kind: 'authorization', call_id, request_id: `request-${call_id}`,
        tool_name: 'mcp---echo', state: 'pending', group: 1
      } })),
      { type: 'step', content: '', meta: { kind: 'authorization', call_id: 'second', state: 'rejected', group: 1 } },
      { type: 'step', content: '', meta: { kind: 'authorization', call_id: 'first',
        request_id: 'request-first', state: 'approved', group: 1 } }
    ]
    let authorizationState = initialChatState()
    for (const frame of authorizationFrames) authorizationState = reduceConversation(authorizationState, chunk(frame))
    const authorizationParts = authorizationState.active[0].message.parts!
    expect(authorizationParts.length).toBe(2)
    expect(authorizationParts.filter(p => p.kind === 'step').map(p => p.step.meta.state)).toStrictEqual(['approved', 'rejected'])
    const authorizationReplay = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'epoch:50', frames: authorizationFrames })
    expect(authorizationReplay.active[0].message.parts).toStrictEqual(authorizationParts)
    const toolResult = reduceConversation(authorizationState, chunk({ type: 'step', content: '', meta: {
      kind: 'tool_call', call_id: 'first', status: 'success', result: 'hello', group: 1
    } }))
    expect(toolResult.active[0].message.parts!.length).toBe(2)
    expect(toolResult.active[0].message.parts![0].kind).toBe('step')
    const firstPart = toolResult.active[0].message.parts![0]
    expect(firstPart.kind === 'step' && firstPart.step.kind === 'tool_call').toBeTruthy()
  })
})

describe('serial input admission', () => {
  it('admits running submissions in order without waiting for task completion', async () => {
    const { processingDelivery, nextQueued } = prepareProcessing()
    await withInputSubmitter(processingDelivery, async control => {
      const request: AgentInput = { session_id: 'running-session', delivery: 'queue', message: nextQueued.message }
      const first = control.submit(request)
      const second = control.submit(request)
      const third = control.submit(request)
      const ids = control.sending.map(item => item.input_id)
      expect(ids.every(id => typeof id === 'string' && id.length > 0)).toBeTruthy()
      expect(new Set(ids).size, 'identical consecutive messages need different IDs').toBe(3)
      expect(control.sendingSnapshots.map(items => items.length), 'every submit synchronously publishes all in-flight items').toStrictEqual([1, 2, 3])
      expect(control.sending.every(item => item.expected_turn_id === 'task')).toBeTruthy()
      expect(request.input_id, 'submission must not mutate the caller request').toBe(undefined)
      expect(conversationMessages(control.state, control.sending).map(item => item.id)).toStrictEqual(['direct', 'assistant-direct'])
      expect(conversationPendingInputs(control.state, control.sending).map(item => item.input_id)).toStrictEqual(ids)
      const firstCall = await control.call(0)
      expect(control.calls.length, 'later HTTP requests wait for admission, not execution').toBe(1)
      control.state = { ...control.state, turn_id: 'later-turn' }
      const firstReceipt = receiptFor(firstCall.request, control.state)
      firstCall.response.resolve(firstReceipt)
      expect(await first).toBe(firstReceipt)
      expect(control.sending.map(item => item.input_id), 'one receipt removes only its own in-flight item').toStrictEqual(ids.slice(1))
      expect(conversationPendingInputs(control.state, control.sending).map(item => item.input_id)).toStrictEqual(ids)
      expect(conversationPendingInputs(control.state, control.sending)[0]).toBe(firstReceipt.input)
      const secondCall = await control.call(1)
      expect(secondCall.request.input_id).toBe(ids[1])
      expect(secondCall.request.expected_turn_id, 'expected turn is captured at submit time, not HTTP start').toBe('task')
      expect(control.calls.length, 'third admission cannot overtake the second').toBe(2)
      secondCall.response.resolve(receiptFor(secondCall.request, control.state))
      await second
      expect(control.sending.map(item => item.input_id)).toStrictEqual(ids.slice(2))
      const thirdCall = await control.call(2)
      control.state = reduceConversation(control.state, chunk({ ...delivered(thirdCall.request.input_id!),
        meta: { ...delivered(thirdCall.request.input_id!).meta, message: thirdCall.request.message } }))
      expect(control.sending.map(item => item.input_id), 'canonical delivery deduplicates the projection before HTTP settles').toStrictEqual(ids.slice(2))
      expect(conversationPendingInputs(control.state, control.sending).map(item => item.input_id)).toStrictEqual(ids.slice(0, 2))
      expect(conversationMessages(control.state, control.sending).filter(item => item.id === ids[2]).length).toBe(1)
      thirdCall.response.resolve(receiptFor(thirdCall.request, control.state))
      await third
      await control.settled()
      expect(control.sending).toStrictEqual([])
      expect(control.calls.map(call => call.request.input_id), 'server admission order follows submit order').toStrictEqual(ids)
      expect(control.receipts.map(receipt => receipt.input.input_id)).toStrictEqual(ids)
      expect(control.state.pending.some(item => item.input_id === ids[2]), 'late HTTP cannot resurrect a canonically delivered input').toBe(false)
      expect(control.state.running, 'all admissions finish without waiting for the running task to finish').toBe(true)
    })
  })

  it('binds a new-session steering burst and freezes rebound identity across a 500 retry', async () => {
    await withInputSubmitter(initialChatState(), async control => {
      const request: AgentInput = { project_id: 'test-new-session-steer', delivery: 'steer',
        model_id: 'chosen-model', reasoning_effort: 'high', message: { role: 'user', content: 'correction' } }
      const first = control.submit(request)
      const second = control.submit(request)
      const third = control.submit(request)
      const firstCall = await control.call(0)
      expect(firstCall.request.model_id).toBe('chosen-model')
      expect(firstCall.request.reasoning_effort).toBe('high')
      firstCall.response.resolve(receiptFor(firstCall.request, control.state, 'new-steering-session'))
      await first
      const secondCall = await control.call(1)
      expect(secondCall.request.session_id).toBe('new-steering-session')
      expect(secondCall.request.model_id).toBe(undefined)
      expect(secondCall.request.reasoning_effort).toBe(undefined)
      expect(secondCall.request.expected_turn_id).toBe(null)
      expect(secondCall.request.expected_input_id,
        'the first input binds steering even before its generated task ID reaches the browser').toBe(firstCall.request.input_id)
      secondCall.response.reject(new ApiError('Temporary failure', 500, 500))
      const retry = await control.call(2)
      expect(retry.request, 'retry freezes the rebound request and identity').toStrictEqual(secondCall.request)
      retry.response.resolve(receiptFor(retry.request, control.state, 'new-steering-session'))
      await second
      const thirdCall = await control.call(3)
      expect(thirdCall.request.expected_input_id, 'later receipts cannot move the burst to a different task').toBe(firstCall.request.input_id)
      thirdCall.response.resolve(receiptFor(thirdCall.request, control.state, 'new-steering-session'))
      await third
    })
  })

  it.each([null, 'upgrade-project'])('preserves creation binding through a project/session upgrade: %s', async project_id => {
    await withInputSubmitter(initialChatState(), async control => {
      const request: AgentInput = { project_id, delivery: 'steer',
        model_id: 'selected-model', message: { role: 'user', content: 'first' } }
      const first = control.submit(request)
      const initial = await control.call(0)
      initial.response.resolve(receiptFor(initial.request, control.state, 'upgraded-session'))
      await first
      const second = control.submit({ ...request, project_id: project_id ?? 'test-project', session_id: 'upgraded-session',
        message: { role: 'user', content: 'after receipt before SSE' } })
      const upgraded = await control.call(1)
      expect(upgraded.request.expected_input_id).toBe(initial.request.input_id)
      expect(upgraded.request.expected_turn_id).toBe(null)
      expect(upgraded.request.model_id).toBe(undefined)
      upgraded.response.resolve(receiptFor(upgraded.request, control.state))
      await second
      const third = control.submit({ ...request, message: { role: 'user', content: 'late captured new-session request' } })
      const captured = await control.call(2)
      expect(captured.request.session_id, 'a captured null session must not create another chat after upgrade').toBe('upgraded-session')
      expect(captured.request.expected_input_id).toBe(initial.request.input_id)
      captured.response.resolve(receiptFor(captured.request, control.state))
      await third
      control.state = { ...control.state, turn_id: 'authoritative-turn', running: true }
      const fourth = control.submit({ ...request, session_id: 'upgraded-session' })
      const synchronized = await control.call(3)
      expect(synchronized.request.expected_turn_id).toBe('authoritative-turn')
      expect(synchronized.request.expected_input_id).toBe(undefined)
      synchronized.response.resolve(receiptFor(synchronized.request, control.state))
      await fourth
    })
  })

  it('ignores obsolete storage identities across equal-text chat lifetimes', async () => {
    const request: AgentInput = { project_id: 'same-text-lifetime', message: { role: 'user', content: 'same text' } }
    const stale = JSON.stringify({ signature: JSON.stringify(request), request: { ...request, input_id: 'obsolete-input' } })
    vi.stubGlobal('sessionStorage', { getItem: () => stale, setItem() {}, removeItem() {} })
    const identities: string[] = []
    for (const session of ['old-session', 'fresh-session']) {
      await withInputSubmitter(initialChatState(), async control => {
        const task = control.submit(request)
        const call = await control.call(0)
        expect(call.request.input_id, 'new chat lifetimes cannot restore old cached input identities').not.toBe('obsolete-input')
        identities.push(call.request.input_id!)
        call.response.resolve(receiptFor(call.request, control.state, session))
        await task
      })
    }
    expect(new Set(identities).size, 'equal text in another lifecycle is a new submission').toBe(2)
  })

  it('respects an authoritative withdrawal received before HTTP admission completes', async () => {
    const { processingDelivery, nextQueued } = prepareProcessing()
    await withInputSubmitter(processingDelivery, async control => {
      const task = control.submit({ session_id: 'withdrawal-session', delivery: 'queue', message: nextQueued.message })
      const call = await control.call(0)
      control.state = reduceConversation(control.state, { type: 'state', cursor: 'withdrawal:5', pending: [] })
      call.response.resolve({ ...receiptFor(call.request, control.state), cursor: 'withdrawal:4' })
      await task
      expect(control.state.pending.some(item => item.input_id === call.request.input_id),
        'the submitter receipt callback respects a withdrawal received before HTTP completes').toBe(false)
    })
  })

  it('creates a new session once for a queued burst without recapturing the turn', async () => {
    await withInputSubmitter(initialChatState(), async control => {
      const request: AgentInput = { project_id: 'test-new-session-burst', delivery: 'queue', message: { role: 'user', content: 'same new message' } }
      const first = control.submit(request)
      const second = control.submit(request)
      const third = control.submit(request)
      const ids = control.sending.map(item => item.input_id)
      expect(new Set(ids).size).toBe(3)
      expect(control.sending.every(item => item.expected_turn_id === null)).toBeTruthy()
      expect(conversationMessages(control.state, control.sending).map(item => item.id)).toStrictEqual([ids[0], `${ids[0]}-processing`])
      expect(conversationPendingInputs(control.state, control.sending).map(item => item.input_id)).toStrictEqual(ids.slice(1))
      const firstCall = await control.call(0)
      expect(firstCall.request.session_id).toBe(undefined)
      expect(control.calls.length).toBe(1)
      firstCall.response.resolve(receiptFor(firstCall.request, control.state, 'created-once', true))
      await first
      expect(control.sending.map(item => item.input_id)).toStrictEqual(ids.slice(1))
      expect(conversationMessages(control.state, control.sending).map(item => item.id)).toStrictEqual([ids[0], `${ids[0]}-processing`])
      control.state = reduceConversation(control.state, { type: 'begin', cursor: 'burst:begin', turn_id: 'created-turn' })
      control.state = reduceConversation(control.state, chunk({ ...delivered(firstCall.request.input_id!),
        meta: { ...delivered(firstCall.request.input_id!).meta, message: firstCall.request.message } }))
      const secondCall = await control.call(1)
      expect(secondCall.request.session_id, 'later new-chat submissions bind to the first receipt session').toBe('created-once')
      expect(secondCall.request.expected_turn_id, 'session binding must not recapture the turn').toBe(null)
      secondCall.response.resolve(receiptFor(secondCall.request, control.state, 'created-once'))
      await second
      const thirdCall = await control.call(2)
      expect(thirdCall.request.session_id).toBe('created-once')
      expect(thirdCall.request.expected_turn_id).toBe(null)
      expect(conversationPendingInputs(control.state, control.sending).map(item => item.input_id)).toStrictEqual(ids.slice(1))
      expect(conversationMessages(control.state, control.sending).map(item => item.id)).toStrictEqual([ids[0], `assistant-${ids[0]}`])
      thirdCall.response.resolve(receiptFor(thirdCall.request, control.state, 'created-once'))
      await third
      await control.settled()
      expect(control.calls.map(call => call.request.session_id)).toStrictEqual([undefined, 'created-once', 'created-once'])
      expect(control.calls.map(call => call.request.input_id)).toStrictEqual(ids)
      expect(request.session_id).toBe(undefined)
      expect(control.sending).toStrictEqual([])
      expect(control.state.running).toBe(true)
    })
  })

  it.each([false, true])('isolates A-B project lifetimes, including a return to A: %s', async roundtrip => {
    await withInputSubmitter(initialChatState(), async control => {
      const message = (content: string) => ({ role: 'user' as const, content })
      const first = control.submit({ project_id: 'A', message: message('A first') })
      const second = control.submit({ project_id: 'A', message: message('A second') })
      const other = control.submit({ project_id: 'B', message: message('B first') })
      const returned = roundtrip ? control.submit({ project_id: 'A', message: message('A returned') }) : null
      const a = await control.call(0)
      a.response.resolve(receiptFor(a.request, control.state, 'session-A'))
      await first
      const a2 = await control.call(1)
      expect(a2.request.session_id, 'already queued A inputs retain their creation lifetime').toBe('session-A')
      a2.response.resolve(receiptFor(a2.request, control.state, 'session-A'))
      await second
      const b = await control.call(2)
      expect(b.request.project_id).toBe('B')
      expect(b.request.session_id, 'B must never carry session-A').toBe(undefined)
      b.response.resolve(receiptFor(b.request, control.state, 'session-B'))
      await other
      if (returned) {
        const freshA = await control.call(3)
        expect(freshA.request.project_id).toBe('A')
        expect(freshA.request.session_id, 'A -> B -> A is a new creation lifetime, not a cached session').toBe(undefined)
        freshA.response.resolve(receiptFor(freshA.request, control.state, 'session-A-new'))
        await returned
      }
    })
  })

  it('does not bind a later new chat to an explicit existing-session receipt', async () => {
    await withInputSubmitter(initialChatState(), async control => {
      const existing = control.submit({ project_id: 'A', session_id: 'existing-A', message: { role: 'user', content: 'existing' } })
      const fresh = control.submit({ project_id: 'A', message: { role: 'user', content: 'new chat' } })
      const a = await control.call(0)
      a.response.resolve(receiptFor(a.request, control.state))
      await existing
      const newA = await control.call(1)
      expect(newA.request.session_id, 'an explicit session receipt must not bind a later new chat').toBe(undefined)
      newA.response.resolve(receiptFor(newA.request, control.state, 'fresh-A'))
      await fresh
    })
  })

  it('removes only a deterministic 422 failure without poisoning later admissions', async () => {
    const { processingDelivery } = prepareProcessing()
    await withInputSubmitter(processingDelivery, async control => {
      const request: AgentInput = { session_id: 'failure-session', delivery: 'queue', message: { role: 'user', content: 'invalid input' } }
      const first = control.submit(request)
      const second = control.submit({ ...request, message: { role: 'user', content: 'after invalid' } })
      const third = control.submit({ ...request, message: { role: 'user', content: 'still waiting' } })
      const ids = control.sending.map(item => item.input_id)
      const firstCall = await control.call(0)
      const rejection = new ApiError('Input validation failed', 422, 422)
      const rejectedTask = expect(first).rejects.toBe(rejection)
      firstCall.response.reject(rejection)
      await rejectedTask
      expect(control.sending.map(item => item.input_id), 'deterministic 4xx removes only the failed request').toStrictEqual(ids.slice(1))
      expect(control.receipts.length).toBe(0)
      expect(conversationPendingInputs(control.state, control.sending).map(item => item.input_id)).toStrictEqual(ids.slice(1))
      const failures = failureMessages(rejection.message, request.message)
      expect(conversationMessages(control.state, control.sending, failures).slice(0, 2).map(item => item.id),
        'failed-input reporting must not project surviving queues into the conversation').toStrictEqual(['direct', 'assistant-direct'])
      expect(conversationMessages(control.state, control.sending, failures).at(-1)?.status).toBe('error')
      const secondCall = await control.call(1)
      expect(secondCall.request.input_id, 'a rejected admission must not poison later submissions').toBe(ids[1])
      secondCall.response.resolve(receiptFor(secondCall.request, control.state))
      await second
      expect(control.sending.map(item => item.input_id)).toStrictEqual(ids.slice(2))
      const thirdCall = await control.call(2)
      thirdCall.response.resolve(receiptFor(thirdCall.request, control.state))
      await third
      await control.settled()
      expect(control.calls.map(call => call.request.input_id), 'deterministic failures are not retried').toStrictEqual(ids)
      expect(control.receipts.map(receipt => receipt.input.input_id)).toStrictEqual(ids.slice(1))
      expect(control.state.pending.map(item => item.input_id)).toStrictEqual(ids.slice(1))
      expect(control.sending).toStrictEqual([])
    })
  })

  it.each([400, 403])('rejects a gateway envelope once and preserves canonical history: %s', async code => {
    const complete = prepareComplete()
    await withInputSubmitter(complete, async control => {
      const request: AgentInput = { session_id: `gateway-${code}`, message: { role: 'user', content: 'rejected by gateway' } }
      const task = control.submit(request)
      const call = await control.call(0)
      const rejection = new ApiError('Fixture gateway refused this input', 200, code)
      const rejectedTask = expect(task).rejects.toBe(rejection)
      call.response.reject(rejection)
      await rejectedTask
      await control.settled()
      expect(control.calls.length, 'a gateway 4xx envelope must not enter the transient retry loop').toBe(1)
      expect(control.state, 'gateway rejection must preserve canonical history').toStrictEqual(complete)
      expect(control.sending).toStrictEqual([])
      expect(control.receipts).toStrictEqual([])
    })
  })

  it('freezes a 500 retry request and keeps later admissions blocked until its receipt', async () => {
    const { processingDelivery } = prepareProcessing()
    await withInputSubmitter(processingDelivery, async control => {
      const request: AgentInput = { session_id: 'retry-session', delivery: 'queue', message: { role: 'user', content: 'retry message' } }
      const first = control.submit(request)
      const second = control.submit(request)
      const third = control.submit(request)
      const ids = control.sending.map(item => item.input_id)
      const firstCall = await control.call(0)
      firstCall.response.resolve(receiptFor(firstCall.request, control.state))
      await first
      const secondCall = await control.call(1)
      secondCall.response.reject(new ApiError('Temporary server failure', 500, 500))
      control.state = { ...control.state, turn_id: 'changed-during-retry' }
      // Keep the real 1.5-second production retry; deferred gates, not polling, control ordering.
      const retryCall = await control.call(2)
      expect(retryCall.request, '500 retry preserves the exact input ID, session and expected turn').toStrictEqual(secondCall.request)
      expect(retryCall.request.expected_turn_id).toBe('task')
      expect(control.sending.map(item => item.input_id), 'retry must retain both the failed attempt and later queued input').toStrictEqual(ids.slice(1))
      expect(control.receipts.map(receipt => receipt.input.input_id)).toStrictEqual(ids.slice(0, 1))
      expect(control.calls.length, 'later admission stays blocked until the retry receives its receipt').toBe(3)
      retryCall.response.resolve(receiptFor(retryCall.request, control.state))
      await second
      expect(control.sending.map(item => item.input_id)).toStrictEqual(ids.slice(2))
      const thirdCall = await control.call(3)
      expect(thirdCall.request.input_id).toBe(ids[2])
      expect(thirdCall.request.expected_turn_id).toBe('task')
      thirdCall.response.resolve(receiptFor(thirdCall.request, control.state))
      await third
      await control.settled()
      expect(control.calls.map(call => call.request.input_id)).toStrictEqual([ids[0], ids[1], ids[1], ids[2]])
      expect(control.receipts.map(receipt => receipt.input.input_id), 'retry acknowledgment does not replay an earlier accepted input').toStrictEqual(ids)
      expect(control.sending).toStrictEqual([])
    })
  })

  it.each([undefined, 'closing-session'])('continues background admission and retry without updating a departed view: %s', async session_id => {
    await withInputSubmitter(initialChatState(), async control => {
      const request: AgentInput = { session_id, project_id: 'navigation-test', delivery: 'queue',
        message: { role: 'user', content: 'before navigation' } }
      const first = control.submit(request)
      const second = control.submit({ ...request, message: { role: 'user', content: 'still awaiting admission' } })
      const ids = control.sending.map(item => item.input_id)
      // Cover leaving before HTTP starts as well as during the first admission.
      if (!session_id) control.deactivate()
      const firstCall = await control.call(0)
      control.deactivate()
      const snapshots = control.sendingSnapshots.length
      firstCall.response.resolve(receiptFor(firstCall.request, control.state))
      const receipt = await first
      const secondCall = await control.call(1)
      expect(secondCall.request.session_id, 'navigation must not split a new conversation').toBe(receipt.session_id)
      secondCall.response.reject(new TypeError('Connection interrupted'))
      const retry = await control.call(2)
      expect(retry.request, 'background retry keeps the original input identity').toStrictEqual(secondCall.request)
      retry.response.resolve(receiptFor(retry.request, control.state))
      await second
      await control.settled()
      expect(control.calls.map(call => call.request.input_id)).toStrictEqual([ids[0], ids[1], ids[1]])
      expect(control.receipts.length, 'late receipts must not update an unmounted view').toBe(0)
      expect(control.sendingSnapshots.length, 'background submission must not publish to an unmounted view').toBe(snapshots)
    })
  })
})

describe('session model recovery', () => {
  it('keeps rollback B over a stale refresh A and accepts a settled authoritative refresh D', async () => {
    type Session = Awaited<ReturnType<typeof api.getSession>>
    const session = (modelId: string) => ({ model_id: modelId, reasoning_efforts: {} }) as Session
    const recovery = deferred<Session>()
    const staleRefresh = deferred<Session>()
    const recoveryStarted = deferred<void>()
    const refreshStarted = deferred<void>()
    let reads = 0
    let disconnect: (() => void) | undefined
    vi.stubGlobal('window', new EventTarget())
    vi.spyOn(api, 'getSession').mockImplementation(async () => {
      if (++reads === 1) return session('A')
      if (reads === 2) { recoveryStarted.resolve(); return recovery.promise }
      if (reads === 3) { refreshStarted.resolve(); return staleRefresh.promise }
      return session('D')
    })
    const failure = new Error('Partial model save failed')
    vi.spyOn(api, 'updateSessionModel').mockRejectedValue(failure)
    vi.spyOn(api, 'updateSessionThinking').mockImplementation(async () => session('A'))
    const tasks: Promise<unknown>[] = []
    try {
      const selection = createSessionModelState('A', {}, () => {})
      disconnect = selection.connect('model-recovery-session', () => {})
      const ready = selection.ready()
      tasks.push(ready)
      expect(await ready).toBe('A')
      const modelSave = expect(selection.select('provider', 'C')).rejects.toBe(failure)
      // Immediately handle assertion rejection even if a later deferred gate fails.
      void modelSave.catch(() => {})
      tasks.push(modelSave)
      await recoveryStarted.promise
      const thinking = Promise.resolve(selection.setThinking('C', 'high'))
      tasks.push(thinking)
      await thinking
      const refresh = selection.refresh()
      tasks.push(refresh)
      await refreshStarted.promise
      recovery.resolve(session('B'))
      await modelSave
      expect(selection.getSnapshot().modelId).toBe('B')
      staleRefresh.resolve(session('A'))
      await refresh
      expect(selection.getSnapshot().modelId, 'a refresh started before rollback settled cannot replace its result').toBe('B')
      const settledRefresh = selection.refresh()
      tasks.push(settledRefresh)
      await settledRefresh
      expect(selection.getSnapshot().modelId, 'a refresh after settlement still accepts authoritative changes').toBe('D')
    } finally {
      disconnect?.()
      recovery.resolve(session('B'))
      staleRefresh.resolve(session('A'))
      recoveryStarted.resolve()
      refreshStarted.resolve()
      await Promise.allSettled(tasks)
    }
  })
})
