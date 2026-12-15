/** Replay real session event shapes through the UI's single reducer. */
import assert from 'node:assert/strict'
import { acknowledgeInput, acknowledgePromotion, conversationMessages, conversationPendingInputs, conversationPendingStatus, createInputSubmitter, failureMessages, initialChatState, isChatRequestRejected, reduceConversation, type ChatState, type ConversationEvent, type InputReceipt, type PendingInput } from '~/lib/sessionChat'
import type { AgentChunk, AgentInput } from '~/lib/agentProvider'
import { ApiError, api } from '~/lib/api'
import { draftFromMessage, readComposerDraft, saveComposerDraft, shouldRestoreSubmittedDraft } from '~/lib/composerDraft'
import { createSessionModelState } from '~/lib/sessionModel'

const input = (id: string): PendingInput => ({ input_id: id,
  request: { message: { role: 'user', content: id } }, delivery: 'steer',
  state: 'pending', held: null, dispatching: false, revision: 1 })
assert.equal(conversationPendingStatus([]), null)
assert.equal(conversationPendingStatus([{ ...input('direct'), dispatching: true }]), null)
assert.equal(conversationPendingStatus([{ ...input('promoted'), submitted_at: 1 }]), null)
assert.equal(conversationPendingStatus([input('queued')]), 'queued')
for (const held of ['stopped', 'error', 'restart', 'unavailable']) {
  assert.equal(conversationPendingStatus([{ ...input('paused'), held }]), 'paused')
  assert.equal(conversationPendingStatus([input('queued'), { ...input('paused'), held }]), 'paused')
  assert.equal(conversationPendingStatus([{ ...input('paused'), held, submitted_at: 1 }]), 'paused')
}
const chunk = (value: AgentChunk): ConversationEvent => ({ type: 'chunk', chunk: value, cursor: 'epoch:1' })
const delivered = (id: string): AgentChunk => ({ type: 'input', content: '', meta: {
  input_id: id, turn_id: 'task', segment_id: `assistant-${id}`,
  message: { role: 'user', content: id, files: [{ name: 'note.txt', path: 'note.txt' }] }
} })
const frames: AgentChunk[] = [
  delivered('initial'),
  { type: 'notice', content: 'Optional MCP unavailable', meta: { code: 'mcp_unavailable' } },
  { type: 'text', content: 'before', meta: {} },
  delivered('steer1'), delivered('steer2'), { type: 'text', content: 'after', meta: {} }
]
let live = reduceConversation(initialChatState(), { type: 'begin', turn_id: 'task', cursor: 'epoch:0' })
live.pending = [input('steer1'), input('steer2'), { ...input('queue'), delivery: 'queue' }]
for (const frame of frames) live = reduceConversation(live, chunk(frame))
assert.deepEqual(live.active.filter(i => i.message.role === 'user').map(i => i.message.content), ['initial', 'steer1', 'steer2'])
assert.deepEqual(live.pending.map(i => i.input_id), ['queue'])
assert.equal(live.active[1].message.content, 'before')
assert.ok(live.active[1].message.parts?.some(part =>
  part.kind === 'notice' && part.code === 'mcp_unavailable'))
assert.equal(live.active.at(-1)?.message.content, 'after')
const before = live.active.length
live = reduceConversation(live, chunk(delivered('steer2')))
assert.equal(live.active.length, before, 'duplicate delivery must not add bubbles')

const replay = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'epoch:20',
  history: [], frames, pending: live.pending, running: true, stopping: false, turn_id: 'task' })
assert.deepEqual(replay.active.map(i => ({ ...i.message, turnStartedAt: undefined })),
  live.active.map(i => ({ ...i.message, turnStartedAt: undefined })))
const timed = reduceConversation(replay, chunk({ type: 'turn', content: '', meta: { elapsed_ms: 12000 } }))
assert.ok(Math.abs(Date.now() - timed.active.at(-1)!.message.turnStartedAt! - 12000) < 100)
assert.equal(timed.active[0].message.files?.[0].name, 'note.txt')

const complete = reduceConversation(timed, { type: 'snapshot', cursor: 'epoch:30',
  history: [{ role: 'user', content: 'steer2', message_id: 'steer2', turn_id: 'task' },
    { role: 'assistant', content: 'after', message_id: 'assistant-steer2', turn_id: 'task' }],
  frames: [], pending: [], running: false, stopping: false, turn_id: null })
assert.equal(complete.active.length, 0)
assert.equal(complete.history.length, 2)
assert.equal(complete.history[0].id, 'steer2')
assert.equal(complete.running, false)
const reordered = reduceConversation(live, { type: 'state', cursor: 'epoch:21', pending: [input('second'), input('first')], running: true, turn_id: 'task' })
assert.deepEqual(reordered.pending.map(item => item.input_id), ['second', 'first'])
const queued = { ...input('promoted'), delivery: 'queue' as const }
const promoted: PendingInput = { ...queued, delivery: 'steer', revision: 2, submitted_at: 10,
  request: { message: { role: 'user', content: [{ type: 'text', text: 'correction' },
    { type: 'skill', id: 'writer', name: 'Writer' }], files: [{ name: 'note.txt', path: 'note.txt' }] } } }
let inserting = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'epoch:40',
  history: [], frames: [delivered('initial'), { type: 'text', content: 'working', meta: {} }],
  pending: [queued, { ...input('waiting'), delivery: 'queue' }], running: true, turn_id: 'task' })
assert.equal(conversationMessages(inserting).length, 2, 'queued inputs must not appear in conversation')
inserting = acknowledgePromotion(inserting, promoted)
assert.deepEqual(conversationMessages(inserting).map(item => item.message.role), ['user', 'assistant', 'user'])
assert.equal(conversationMessages(inserting).at(-1)!.message.content, 'correction')
assert.equal(conversationMessages(inserting).at(-1)!.message.files?.[0].name, 'note.txt')
assert.equal(conversationMessages(inserting).at(-1)!.message.segments?.[1].type, 'skill')
assert.equal(inserting.active.at(-1)!.status, 'updating', 'acknowledgment must not seal the running reply')
inserting = reduceConversation(inserting, chunk({ type: 'text', content: ' more', meta: {} }))
assert.equal(inserting.active.at(-1)!.message.content, 'working more')
assert.equal(conversationMessages(inserting).at(-1)!.message.content, 'correction')
const held = { ...promoted, held: 'stopped' }
const stopped = { ...inserting, pending: [held] }
assert.equal(conversationMessages(stopped).filter(item => item.id === promoted.input_id).length, 0)
assert.equal(acknowledgePromotion(stopped, promoted), stopped, 'late HTTP response must not undo a hold')
assert.equal(acknowledgePromotion({ ...inserting, pending: [{ ...promoted, revision: 3 }] }, promoted).pending[0].revision, 3)
const snapshot = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'epoch:41',
  history: [], frames: [delivered('initial'), { type: 'text', content: 'working more', meta: {} }],
  pending: inserting.pending, running: true, turn_id: 'task' })
assert.deepEqual(conversationMessages(snapshot).map(item => item.id), conversationMessages(inserting).map(item => item.id))
const second = { ...input('second'), revision: 2, submitted_at: 20 }
assert.deepEqual(conversationMessages({ ...inserting, pending: [second, promoted] }).slice(-2).map(item => item.id), ['promoted', 'second'])
const inputFrame: AgentChunk = { ...delivered('promoted'), meta: { ...delivered('promoted').meta, message: promoted.request.message } }
inserting = reduceConversation(inserting, chunk(inputFrame))
assert.equal(conversationMessages(inserting).filter(item => item.id === promoted.input_id).length, 1)
assert.equal(inserting.active.at(-1)!.id, 'assistant-promoted')
assert.equal(acknowledgePromotion(inserting, promoted), inserting, 'late acknowledgment must not resurrect a delivered input')
const committed = reduceConversation(inserting, { type: 'snapshot', cursor: 'epoch:42',
  history: [{ role: 'user', content: 'correction', message_id: 'promoted', turn_id: 'task' }],
  frames: [], pending: [promoted], running: false, turn_id: null })
assert.equal(conversationMessages(committed).filter(item => item.id === promoted.input_id).length, 1)
const idle = acknowledgePromotion({ ...initialChatState(), pending: [input('waiting'), queued] }, { ...promoted, delivery: 'queue' })
assert.deepEqual(idle.pending.map(item => item.input_id), ['promoted', 'waiting'])
assert.equal(conversationMessages(idle).length, 2)
const dispatching: PendingInput = { ...input('direct'), delivery: 'queue', dispatching: true,
  request: { message: { role: 'user', content: [{ type: 'text', text: 'normal input' },
    { type: 'skill', id: 'writer', name: 'Writer' }], files: [{ name: 'note.txt', path: 'note.txt' }] } } }
let starting = reduceConversation(initialChatState(), { type: 'state', cursor: 'epoch:43',
  pending: [dispatching, { ...input('waiting'), delivery: 'queue' }], running: false, turn_id: null })
assert.deepEqual(conversationMessages(starting).map(item => item.id), ['direct', 'direct-processing'])
assert.equal(conversationMessages(starting)[0].message.content, 'normal input')
assert.equal(conversationMessages(starting)[0].message.files?.[0].name, 'note.txt')
assert.equal(conversationMessages(starting)[0].message.segments?.[1].type, 'skill')
starting = reduceConversation(starting, { type: 'begin', cursor: 'epoch:44', turn_id: 'task' })
assert.deepEqual(conversationMessages(starting).map(item => item.id), ['direct', 'direct-processing'])
const startingReplay = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'epoch:44',
  history: [], frames: [], pending: starting.pending, running: true, turn_id: 'task' })
assert.deepEqual(conversationMessages(startingReplay).map(item => item.id), ['direct', 'direct-processing'])
starting = reduceConversation(starting, chunk({ ...delivered('direct'),
  meta: { ...delivered('direct').meta, message: dispatching.request.message } }))
assert.equal(conversationMessages(starting).filter(item => item.id === 'direct').length, 1)
assert.deepEqual(starting.pending.map(item => item.input_id), ['waiting'])
assert.equal(conversationMessages({ ...initialChatState(), pending: [{ ...dispatching, held: 'stopped' }] }).length, 0)
assert.equal(conversationMessages({ ...initialChatState(), pending: [{ ...dispatching, dispatching: false }] }).length, 0)

const sending = { ...dispatching.request, input_id: dispatching.input_id }
const optimistic = conversationMessages(initialChatState(), [sending])
assert.equal(optimistic.length, 2)
assert.equal(optimistic[1].message.role, 'assistant')
assert.equal(optimistic[1].status, 'loading')
assert.equal(optimistic[1].message.turnStartedAt, undefined, 'no invented client duration before server timing')
assert.equal(optimistic[0].status, 'success')
assert.equal(optimistic[0].message.content, 'normal input')
assert.equal(optimistic[0].message.segments?.[1].type, 'skill')
assert.equal(optimistic[0].message.files?.[0].path, 'note.txt')
assert.equal(conversationMessages(initialChatState(), []).length, 0, 'rejection removes only the local input')
const rejected = failureMessages('ValueError: The selected model is not available', sending.message)
assert.deepEqual(rejected.map(item => item.message.role), ['user', 'assistant'])
assert.equal(rejected[0].message.content, 'normal input')
assert.equal(rejected[0].message.segments?.[1].type, 'skill')
assert.equal(rejected[0].message.files?.[0].path, 'note.txt')
assert.deepEqual(rejected[1].message.parts, [{ kind: 'error', text: 'ValueError: The selected model is not available', recoverable: false }])
assert.equal(rejected[1].status, 'error')
assert.equal(conversationMessages(initialChatState(), [], rejected).length, 2)
const rejectedSnapshot = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'epoch:failure', history: [], frames: [], pending: [] })
assert.equal(conversationMessages(rejectedSnapshot, [], rejected).length, 2, 'snapshot must not erase the local rejection')
for (const code of [400, 403, 404, 409, 422]) {
  assert.ok(isChatRequestRejected(new ApiError('Rejected', code, code)))
  assert.ok(isChatRequestRejected(new ApiError('Gateway rejected', 200, code)))
}
for (const code of [0, 408, 429, 500, 502, 503]) {
  assert.equal(isChatRequestRejected(new ApiError('Transient failure', code, code)), false)
}
assert.equal(isChatRequestRejected(new TypeError('Network unavailable')), false)
for (const reason of ['Permission update failed', 'Queue revision conflict', 'Attachment upload rejected',
  'Context compaction failed', 'Stop request rejected', 'Question response rejected', 'Fork request rejected']) {
  const projected = conversationMessages(complete, [], failureMessages(reason))
  assert.deepEqual(projected.slice(0, complete.history.length), complete.history)
  assert.deepEqual(projected.at(-1)?.message.parts, [{ kind: 'error', text: reason, recoverable: false }])
}
const modelFailure = failureMessages('The provider is disabled')
assert.equal(modelFailure.length, 1, 'model changes do not invent a user message')
assert.equal(modelFailure[0].message.parts?.[0].kind, 'error')
const workerFailure = reduceConversation(complete, { type: 'failure', cursor: 'epoch:failure', message: 'RuntimeError: Could not load tools' })
assert.equal(conversationMessages(workerFailure).at(-1)?.message.parts?.[0].kind, 'error')
assert.equal(conversationMessages(complete).length, 2, 'local failure projection must not change canonical history')
const acknowledged = acknowledgeInput(initialChatState(), dispatching)
assert.equal(conversationMessages(acknowledged)[0].status, 'success', 'HTTP admission must not leave a gap before SSE')
assert.equal(conversationMessages(acknowledged, [sending]).length, 2)
assert.equal(conversationMessages(acknowledged, [sending])[1].id, optimistic[1].id, 'receipt preserves the processing row')
assert.equal(acknowledgeInput(acknowledged, dispatching), acknowledged)
assert.equal(acknowledgeInput(starting, dispatching), starting, 'late receipt must not resurrect a delivered input')
const heldAdmission = { ...initialChatState(), pending: [{ ...dispatching, held: 'stopped', revision: 2 }] }
assert.equal(acknowledgeInput(heldAdmission, dispatching), heldAdmission, 'late receipt must not undo a hold')
assert.equal(conversationMessages(heldAdmission, [sending]).length, 0)
const waitingAdmission = acknowledgeInput(initialChatState(), { ...dispatching, dispatching: false })
assert.equal(conversationMessages(waitingAdmission, [sending]).length, 0, 'admitted queue replaces the local bubble')
assert.equal(acknowledgeInput(initialChatState(), { ...dispatching, state: 'delivered' }).pending.length, 0)
const optimisticBegin = reduceConversation(initialChatState(), { type: 'begin', cursor: 'epoch:45', turn_id: 'task' })
assert.equal(conversationMessages(optimisticBegin, [sending]).length, 2, 'begin must preserve the unacknowledged input and processing')
const optimisticReplay = reduceConversation(optimisticBegin, { type: 'snapshot', cursor: 'epoch:46', history: [], frames: [], pending: [] })
assert.equal(conversationMessages(optimisticReplay, [sending]).length, 2)
const processingBegin = reduceConversation(acknowledged, { type: 'begin', cursor: 'epoch:46', turn_id: 'task', elapsed_ms: 4000 })
const processingRow = conversationMessages(processingBegin, [sending])[1]
assert.equal(processingRow.id, optimistic[1].id)
assert.ok(Math.abs(Date.now() - processingRow.message.turnStartedAt! - 4000) < 100)
const processingReplay = reduceConversation(processingBegin, { type: 'snapshot', cursor: 'epoch:46', history: [],
  pending: [dispatching], running: true, turn_id: 'task', frames: [{ type: 'turn', content: '', meta: { elapsed_ms: 7000 } }] })
assert.equal(conversationMessages(processingReplay)[1].id, optimistic[1].id)
assert.ok(Math.abs(Date.now() - conversationMessages(processingReplay)[1].message.turnStartedAt! - 7000) < 100)
const processingDelivery = reduceConversation(processingReplay, chunk({ ...delivered('direct'),
  meta: { ...delivered('direct').meta, message: dispatching.request.message } }))
assert.deepEqual(conversationMessages(processingDelivery, [sending]).map(item => item.id), ['direct', 'assistant-direct'])
assert.ok(Math.abs(Date.now() - processingDelivery.active[1].message.turnStartedAt! - 7000) < 100)
const nextQueued = { ...sending, input_id: 'next-queued', delivery: 'queue' as const }
assert.deepEqual(conversationMessages(processingDelivery, [nextQueued]).map(item => item.id),
  ['direct', 'assistant-direct'], 'a consecutive queue submission must not appear as a delivered user message')
const localQueue = conversationPendingInputs(processingDelivery, [nextQueued])
assert.deepEqual(localQueue.map(item => item.input_id), ['next-queued'])
assert.equal(localQueue[0].dispatching, false)
assert.equal(localQueue[0].submitted_at, undefined)
assert.equal(localQueue[0].request.message, nextQueued.message, 'queued previews preserve skills and attachments')
assert.equal(processingDelivery.pending.length, 0, 'a local queue preview must not mutate server state')
assert.equal(processingDelivery.active[1].status, 'loading', 'queueing does not finish the current reply')
const nextReceipt: PendingInput = { ...input('next-queued'), delivery: 'queue', request: nextQueued }
const queuedReceipt = acknowledgeInput(processingDelivery, nextReceipt)
assert.equal(conversationPendingInputs(queuedReceipt, [nextQueued])[0], nextReceipt, 'the receipt replaces the local preview')
assert.deepEqual(conversationMessages(queuedReceipt, [nextQueued]).map(item => item.id), ['direct', 'assistant-direct'])
assert.equal(conversationPendingInputs(processingDelivery, []).length, 0, 'failure removes the unaccepted queue preview')
assert.deepEqual(conversationPendingInputs(acknowledged, [nextQueued]).map(item => item.input_id), ['direct', 'next-queued'])
assert.deepEqual(conversationMessages(acknowledged, [nextQueued]).map(item => item.id), ['direct', 'direct-processing'])
assert.equal(conversationPendingInputs(optimisticBegin, [{ ...nextQueued, expected_turn_id: 'task' }]).length, 1,
  'a known active turn queues input even before its first output')
assert.equal(conversationPendingInputs(optimisticBegin, [{ ...sending, expected_turn_id: null }]).length, 0,
  'the first submission must not be queued behind its own begin')
const nextSteer = { ...nextQueued, input_id: 'next-steer', delivery: 'steer' as const, expected_turn_id: 'task' }
assert.deepEqual(conversationPendingInputs(processingDelivery, [nextSteer]), processingDelivery.pending)
assert.equal(conversationMessages(processingDelivery, [nextSteer]).at(-1)?.id, 'next-steer', 'explicit steering remains immediate')
const nextDelivery = reduceConversation(queuedReceipt, chunk(delivered('next-queued')))
assert.equal(conversationPendingInputs(nextDelivery, [nextQueued]).length, 0, 'canonical delivery removes the queued preview')
assert.equal(conversationMessages(nextDelivery, [nextQueued]).filter(item => item.id === 'next-queued').length, 1)
assert.equal(conversationMessages({ ...processingDelivery, pending: [promoted] }).filter(item =>
  item.message.role === 'assistant' && item.status === 'loading').length, 1, 'steering shares the running process')
assert.equal(conversationMessages({ ...initialChatState(), stopping: true }, [sending]).length, 0, 'stopping keeps new submissions in the queue')
for (const reason of ['stopped', 'error', 'restart', 'unavailable']) {
  const paused: ChatState = { ...initialChatState(), pending: [{ ...input('paused'), delivery: 'queue', held: reason }] }
  for (const delivery of ['queue', 'steer'] as const) {
    const requests = [nextQueued, { ...nextQueued, input_id: 'paused-two' }]
      .map(request => ({ ...request, delivery, expected_turn_id: null }))
    const previews = conversationPendingInputs(paused, requests)
    assert.deepEqual(previews.map(item => item.input_id), ['paused', ...requests.map(request => request.input_id)])
    assert.ok(previews.every(item => item.held === reason && !item.dispatching), 'idle submissions inherit the paused queue')
    assert.ok(previews.slice(1).every(item => item.delivery === 'queue' && item.revision === 0))
    assert.equal(conversationMessages(paused, requests).length, 0, 'paused submissions must not flash conversation bubbles')
    assert.equal(paused.pending.length, 1, 'previewing pause must not mutate canonical state')
    const receipt = { ...previews[1], revision: 1 }
    const admitted = acknowledgeInput(paused, receipt)
    assert.equal(conversationMessages(admitted, requests).length, 0)
    assert.equal(conversationPendingInputs(admitted, requests)[1], receipt)
    const resumed = reduceConversation(admitted, { type: 'state', cursor: 'epoch:resume', running: false, turn_id: null,
      pending: previews.map((item, index) => ({ ...item, held: null, revision: 1, dispatching: index === 0 })) })
    assert.deepEqual(conversationMessages(resumed).map(item => item.id), ['paused', 'paused-processing'], 'resume dispatches only the queue head')
  }
  const activePaused = { ...processingDelivery, pending: paused.pending }
  assert.equal(conversationPendingInputs(activePaused, [nextQueued]).at(-1)?.held, reason)
  assert.equal(conversationPendingInputs(activePaused, [nextSteer]).length, 1, 'active steering still bypasses the queue')
  assert.equal(conversationMessages(activePaused, [nextSteer]).at(-1)?.id, nextSteer.input_id)
}
const stoppingSteer = { ...processingDelivery, stopping: true }
assert.equal(conversationPendingInputs(stoppingSteer, [nextSteer]).length, 1, 'stopping prevents an optimistic steering bypass')
assert.deepEqual(conversationMessages(stoppingSteer, [nextSteer]).map(item => item.id), ['direct', 'assistant-direct'])
const idleSteer = { ...nextSteer, expected_turn_id: null }
assert.deepEqual(conversationPendingInputs(initialChatState(), [idleSteer]), [])
assert.equal(conversationMessages(initialChatState(), [idleSteer])[0].id, idleSteer.input_id, 'an empty idle queue still sends directly')
const processingDone = reduceConversation(processingDelivery, chunk({ type: 'done', content: '', meta: { duration_ms: 9000 } }))
assert.equal(conversationMessages(processingDone, [sending])[1].message.loopDurationMs, 9000)
assert.equal(conversationMessages(processingDone, [sending])[1].status, 'success')

const inputBeforeReceipt = reduceConversation(optimisticReplay, chunk({ ...delivered('direct'),
  meta: { ...delivered('direct').meta, message: dispatching.request.message } }))
assert.equal(conversationMessages(inputBeforeReceipt, [sending]).filter(item => item.id === 'direct').length, 1)
assert.equal(acknowledgeInput(inputBeforeReceipt, dispatching), inputBeforeReceipt)
const historyBeforeReceipt = reduceConversation(inputBeforeReceipt, { type: 'snapshot', cursor: 'epoch:47',
  history: [{ role: 'user', content: 'normal input', message_id: 'direct', turn_id: 'task' }], frames: [], pending: [] })
assert.equal(conversationMessages(historyBeforeReceipt, [sending]).length, 1)
assert.equal(acknowledgeInput(historyBeforeReceipt, dispatching), historyBeforeReceipt)

const withdrawnBeforeReceipt = reduceConversation(
  reduceConversation(initialChatState(), { type: 'state', cursor: 'withdrawal:10', pending: [dispatching] }),
  { type: 'state', cursor: 'withdrawal:11', pending: [] })
for (const cursor of ['withdrawal:10', 'withdrawal:11', 'previous-epoch:99']) {
  assert.equal(acknowledgeInput(withdrawnBeforeReceipt, dispatching, cursor), withdrawnBeforeReceipt,
    'an authoritative removal cannot be undone by an older or previous-epoch admission')
}
assert.equal(acknowledgeInput(withdrawnBeforeReceipt, dispatching, 'withdrawal:12').pending.length, 1,
  'an admission newer than the last applied SSE state still appears immediately')
const snapshotAfterWithdrawal = reduceConversation(initialChatState(), {
  type: 'snapshot', cursor: 'withdrawal:20', history: [], pending: [] })
assert.equal(acknowledgeInput(snapshotAfterWithdrawal, dispatching, 'withdrawal:10'), snapshotAfterWithdrawal)

const replyQueues: readonly AgentInput[] = [nextQueued, { ...nextQueued, input_id: 'queue-two' },
  { ...nextQueued, input_id: 'queue-three' }]
assert.deepEqual(conversationMessages(processingDelivery, replyQueues).map(item => item.id),
  ['direct', 'assistant-direct'], 'multiple queued submissions must not enter the running conversation')
const replyQueuePreviews = conversationPendingInputs(processingDelivery, replyQueues)
assert.deepEqual(replyQueuePreviews.map(item => item.input_id), ['next-queued', 'queue-two', 'queue-three'])
assert.ok(replyQueuePreviews.every(item => !item.dispatching && item.submitted_at === undefined))
assert.ok(replyQueuePreviews.every(item => item.request.message === nextQueued.message))
assert.equal(processingDelivery.pending.length, 0, 'multiple local previews must not mutate canonical pending inputs')
const mixedSending: readonly AgentInput[] = [replyQueues[0], nextSteer, replyQueues[1]]
assert.deepEqual(conversationPendingInputs(processingDelivery, mixedSending).map(item => item.input_id),
  ['next-queued', 'queue-two'], 'steer is immediate while queue stays in the pending panel')
assert.deepEqual(conversationMessages(processingDelivery, mixedSending).map(item => item.id),
  ['direct', 'assistant-direct', 'next-steer'])
assert.equal(conversationMessages(processingDelivery, mixedSending).filter(item =>
  item.message.role === 'assistant' && ['loading', 'updating'].includes(item.status)).length, 1)

const idleBurst: readonly AgentInput[] = ['burst-first', 'burst-second', 'burst-third'].map(input_id =>
  ({ ...sending, input_id, delivery: 'queue', expected_turn_id: null }))
assert.deepEqual(conversationMessages(initialChatState(), idleBurst).map(item => item.id),
  ['burst-first', 'burst-first-processing'], 'only the first idle submission is direct')
assert.deepEqual(conversationPendingInputs(initialChatState(), idleBurst).map(item => item.input_id),
  ['burst-second', 'burst-third'], 'later simultaneous idle submissions preview as queued')
const burstAdmission: PendingInput = { ...dispatching, input_id: 'burst-first', request: idleBurst[0] }
const burstHTTPFirst = acknowledgeInput(initialChatState(), burstAdmission)
assert.deepEqual(conversationMessages(burstHTTPFirst, idleBurst).map(item => item.id),
  ['burst-first', 'burst-first-processing'], 'HTTP admission deduplicates only the matching local submission')
assert.deepEqual(conversationPendingInputs(burstHTTPFirst, idleBurst).map(item => item.input_id),
  ['burst-first', 'burst-second', 'burst-third'])
const burstFrame = chunk({ ...delivered('burst-first'),
  meta: { ...delivered('burst-first').meta, message: idleBurst[0].message } })
for (const canonical of [reduceConversation(initialChatState(), burstFrame),
  reduceConversation(burstHTTPFirst, burstFrame)]) {
  assert.deepEqual(conversationMessages(canonical, idleBurst).map(item => item.id),
    ['burst-first', 'assistant-burst-first'], 'canonical delivery deduplicates before or after HTTP')
  assert.deepEqual(conversationPendingInputs(canonical, idleBurst).map(item => item.input_id),
    ['burst-second', 'burst-third'], 'canonical delivery must not drop other local previews')
  assert.equal(acknowledgeInput(canonical, burstAdmission), canonical, 'late HTTP receipt cannot resurrect the first input')
}

const submittedRevision = 7
assert.equal(shouldRestoreSubmittedDraft(submittedRevision, submittedRevision), true, 'an unchanged draft may be restored')
for (const change of ['text edit', 'attachment change', 'another submission']) {
  let currentRevision = submittedRevision
  currentRevision += 1
  assert.equal(shouldRestoreSubmittedDraft(submittedRevision, currentRevision), false, `${change} prevents restoring an older draft`)
}
assert.equal(shouldRestoreSubmittedDraft(submittedRevision, submittedRevision - 1), false, 'restoration requires strict revision equality')

const editable = draftFromMessage({ role: 'user', content: [
  { type: 'text', text: 'before\n' }, { type: 'skill', id: 'writer', name: 'Writer' },
  { type: 'text', text: '\nafter' }, { type: 'skill', id: 'writer', name: 'Writer' }
], files: [{ name: 'note.txt', path: 'note.txt', size: 12, type: 'file' },
  { name: 'image.png', path: 'image.png', size: 24, type: 'image', url: '/image.png' }] })
assert.equal(editable.delivery, 'queue')
assert.equal(editable.text, 'before\n\nafter')
assert.deepEqual(editable.slots.map(slot => slot.type), ['text', 'tag', 'text', 'tag'])
assert.equal(new Set(editable.skills.map(skill => skill.key)).size, 2)
assert.deepEqual(editable.files.map(file => [file.path, file.byte, file.status]), [['note.txt', 12, 'done'], ['image.png', 24, 'done']])
saveComposerDraft('queued-edit', editable)
assert.equal(readComposerDraft('queued-edit')?.delivery, 'queue')
saveComposerDraft('queued-edit', { text: '', skills: [], slots: [], files: [] })
assert.equal(readComposerDraft('queued-edit'), undefined)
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
assert.equal(authorizationParts.length, 2)
assert.deepEqual(authorizationParts.filter(p => p.kind === 'step').map(p => p.step.meta.state), ['approved', 'rejected'])
const authorizationReplay = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'epoch:50', frames: authorizationFrames })
assert.deepEqual(authorizationReplay.active[0].message.parts, authorizationParts)
const toolResult = reduceConversation(authorizationState, chunk({ type: 'step', content: '', meta: {
  kind: 'tool_call', call_id: 'first', status: 'success', result: 'hello', group: 1
} }))
assert.equal(toolResult.active[0].message.parts!.length, 2)
assert.equal(toolResult.active[0].message.parts![0].kind, 'step')
const firstPart = toolResult.active[0].message.parts![0]
assert.ok(firstPart.kind === 'step' && firstPart.step.kind === 'tool_call')
function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((accept, fail) => { resolve = accept; reject = fail })
  return { promise, resolve, reject }
}

type Admission = { request: AgentInput; response: ReturnType<typeof deferred<InputReceipt>> }

function mockInputSubmitter(initialState: ChatState) {
  const originalSubmitInput = api.submitInput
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
  api.submitInput = request => {
    if (closing) return Promise.reject(new ApiError('Test finished', 400, 400))
    const call = { request: { ...request }, response: deferred<InputReceipt>() }
    const index = calls.push(call) - 1
    ;(arrivals[index] ??= deferred<Admission>()).resolve(call)
    return call.response.promise
  }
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
      for (const call of calls) call.response.reject(new ApiError('Test view closed', 400, 400))
      try { await submitter.settled() }
      finally { api.submitInput = originalSubmitInput }
    }
  }
}

async function withInputSubmitter(state: ChatState, check: (control: ReturnType<typeof mockInputSubmitter>) => Promise<void>) {
  const control = mockInputSubmitter(state)
  try { await check(control) }
  finally { await control.close() }
}

function receiptFor(request: AgentInput, state: ChatState, session_id = request.session_id ?? 'created-session', dispatching = false): InputReceipt {
  assert.ok(request.input_id, 'each HTTP admission has an independently allocated input ID')
  const admitted: PendingInput = { input_id: request.input_id, request,
    delivery: request.delivery ?? 'queue', state: 'pending', held: null, dispatching, revision: 1 }
  const [epoch, sequence] = (state.cursor ?? 'receipt:0').split(':')
  const cursor = `${epoch}:${(Number(sequence) || 0) + 1}`
  return { cursor, session_id, project_id: request.project_id ?? 'test-project', input: admitted,
    pending: [...state.pending, admitted], running: state.running, stopping: state.stopping, turn_id: state.turn_id }
}

await withInputSubmitter(processingDelivery, async control => {
  const request: AgentInput = { session_id: 'running-session', delivery: 'queue', message: nextQueued.message }
  const first = control.submit(request)
  const second = control.submit(request)
  const third = control.submit(request)
  const ids = control.sending.map(item => item.input_id)
  assert.ok(ids.every(id => typeof id === 'string' && id.length > 0))
  assert.equal(new Set(ids).size, 3, 'identical consecutive messages need different IDs')
  assert.deepEqual(control.sendingSnapshots.map(items => items.length), [1, 2, 3], 'every submit synchronously publishes all in-flight items')
  assert.ok(control.sending.every(item => item.expected_turn_id === 'task'))
  assert.equal(request.input_id, undefined, 'submission must not mutate the caller request')
  assert.deepEqual(conversationMessages(control.state, control.sending).map(item => item.id), ['direct', 'assistant-direct'])
  assert.deepEqual(conversationPendingInputs(control.state, control.sending).map(item => item.input_id), ids)
  const firstCall = await control.call(0)
  assert.equal(control.calls.length, 1, 'later HTTP requests wait for admission, not execution')
  control.state = { ...control.state, turn_id: 'later-turn' }
  const firstReceipt = receiptFor(firstCall.request, control.state)
  firstCall.response.resolve(firstReceipt)
  assert.equal(await first, firstReceipt)
  assert.deepEqual(control.sending.map(item => item.input_id), ids.slice(1), 'one receipt removes only its own in-flight item')
  assert.deepEqual(conversationPendingInputs(control.state, control.sending).map(item => item.input_id), ids)
  assert.equal(conversationPendingInputs(control.state, control.sending)[0], firstReceipt.input)
  const secondCall = await control.call(1)
  assert.equal(secondCall.request.input_id, ids[1])
  assert.equal(secondCall.request.expected_turn_id, 'task', 'expected turn is captured at submit time, not HTTP start')
  assert.equal(control.calls.length, 2, 'third admission cannot overtake the second')
  secondCall.response.resolve(receiptFor(secondCall.request, control.state))
  await second
  assert.deepEqual(control.sending.map(item => item.input_id), ids.slice(2))
  const thirdCall = await control.call(2)
  control.state = reduceConversation(control.state, chunk({ ...delivered(thirdCall.request.input_id!),
    meta: { ...delivered(thirdCall.request.input_id!).meta, message: thirdCall.request.message } }))
  assert.deepEqual(control.sending.map(item => item.input_id), ids.slice(2), 'canonical delivery deduplicates the projection before HTTP settles')
  assert.deepEqual(conversationPendingInputs(control.state, control.sending).map(item => item.input_id), ids.slice(0, 2))
  assert.equal(conversationMessages(control.state, control.sending).filter(item => item.id === ids[2]).length, 1)
  thirdCall.response.resolve(receiptFor(thirdCall.request, control.state))
  await third
  await control.settled()
  assert.deepEqual(control.sending, [])
  assert.deepEqual(control.calls.map(call => call.request.input_id), ids, 'server admission order follows submit order')
  assert.deepEqual(control.receipts.map(receipt => receipt.input.input_id), ids)
  assert.equal(control.state.pending.some(item => item.input_id === ids[2]), false, 'late HTTP cannot resurrect a canonically delivered input')
  assert.equal(control.state.running, true, 'all admissions finish without waiting for the running task to finish')
})

await withInputSubmitter(initialChatState(), async control => {
  const request: AgentInput = { project_id: 'test-new-session-steer', delivery: 'steer',
    model_id: 'chosen-model', reasoning_effort: 'high', message: { role: 'user', content: 'correction' } }
  const first = control.submit(request)
  const second = control.submit(request)
  const third = control.submit(request)
  const firstCall = await control.call(0)
  assert.equal(firstCall.request.model_id, 'chosen-model')
  assert.equal(firstCall.request.reasoning_effort, 'high')
  firstCall.response.resolve(receiptFor(firstCall.request, control.state, 'new-steering-session'))
  await first
  const secondCall = await control.call(1)
  assert.equal(secondCall.request.session_id, 'new-steering-session')
  assert.equal(secondCall.request.model_id, undefined)
  assert.equal(secondCall.request.reasoning_effort, undefined)
  assert.equal(secondCall.request.expected_turn_id, null)
  assert.equal(secondCall.request.expected_input_id, firstCall.request.input_id,
    'the first input binds steering even before its generated task ID reaches the browser')
  secondCall.response.reject(new ApiError('Temporary failure', 500, 500))
  const retry = await control.call(2)
  assert.deepEqual(retry.request, secondCall.request, 'retry freezes the rebound request and identity')
  retry.response.resolve(receiptFor(retry.request, control.state, 'new-steering-session'))
  await second
  const thirdCall = await control.call(3)
  assert.equal(thirdCall.request.expected_input_id, firstCall.request.input_id,
    'later receipts cannot move the burst to a different task')
  thirdCall.response.resolve(receiptFor(thirdCall.request, control.state, 'new-steering-session'))
  await third
})

for (const project_id of [null, 'upgrade-project']) await withInputSubmitter(initialChatState(), async control => {
  const request: AgentInput = { project_id, delivery: 'steer',
    model_id: 'selected-model', message: { role: 'user', content: 'first' } }
  const first = control.submit(request)
  const initial = await control.call(0)
  initial.response.resolve(receiptFor(initial.request, control.state, 'upgraded-session'))
  await first
  const second = control.submit({ ...request, project_id: project_id ?? 'test-project', session_id: 'upgraded-session',
    message: { role: 'user', content: 'after receipt before SSE' } })
  const upgraded = await control.call(1)
  assert.equal(upgraded.request.expected_input_id, initial.request.input_id)
  assert.equal(upgraded.request.expected_turn_id, null)
  assert.equal(upgraded.request.model_id, undefined)
  upgraded.response.resolve(receiptFor(upgraded.request, control.state))
  await second
  const third = control.submit({ ...request, message: { role: 'user', content: 'late captured new-session request' } })
  const captured = await control.call(2)
  assert.equal(captured.request.session_id, 'upgraded-session', 'a captured null session must not create another chat after upgrade')
  assert.equal(captured.request.expected_input_id, initial.request.input_id)
  captured.response.resolve(receiptFor(captured.request, control.state))
  await third
  control.state = { ...control.state, turn_id: 'authoritative-turn', running: true }
  const fourth = control.submit({ ...request, session_id: 'upgraded-session' })
  const synchronized = await control.call(3)
  assert.equal(synchronized.request.expected_turn_id, 'authoritative-turn')
  assert.equal(synchronized.request.expected_input_id, undefined)
  synchronized.response.resolve(receiptFor(synchronized.request, control.state))
  await fourth
})

{
  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, 'window')
  const originalGet = api.getSession
  const originalModel = api.updateSessionModel
  const originalThinking = api.updateSessionThinking
  type Session = Awaited<ReturnType<typeof api.getSession>>
  const session = (modelId: string) => ({ model_id: modelId, reasoning_efforts: {} }) as Session
  const recovery = deferred<Session>()
  const staleRefresh = deferred<Session>()
  const recoveryStarted = deferred<void>()
  const refreshStarted = deferred<void>()
  let reads = 0
  let disconnect: (() => void) | undefined
  Object.defineProperty(globalThis, 'window', { configurable: true, value: new EventTarget() })
  try {
    api.getSession = async () => {
      if (++reads === 1) return session('A')
      if (reads === 2) { recoveryStarted.resolve(); return recovery.promise }
      if (reads === 3) { refreshStarted.resolve(); return staleRefresh.promise }
      return session('D')
    }
    const failure = new Error('Partial model save failed')
    api.updateSessionModel = async () => { throw failure }
    api.updateSessionThinking = async () => session('A')
    const selection = createSessionModelState('A', {}, () => {})
    disconnect = selection.connect('model-recovery-session', () => {})
    assert.equal(await selection.ready(), 'A')
    const modelSave = selection.select('provider', 'C').catch(error => {
      assert.equal(error, failure)
    })
    await recoveryStarted.promise
    await selection.setThinking('C', 'high')
    const refresh = selection.refresh()
    await refreshStarted.promise
    recovery.resolve(session('B'))
    await modelSave
    assert.equal(selection.getSnapshot().modelId, 'B')
    staleRefresh.resolve(session('A'))
    await refresh
    assert.equal(selection.getSnapshot().modelId, 'B', 'a refresh started before rollback settled cannot replace its result')
    await selection.refresh()
    assert.equal(selection.getSnapshot().modelId, 'D', 'a refresh after settlement still accepts authoritative changes')
  } finally {
    disconnect?.()
    api.getSession = originalGet
    api.updateSessionModel = originalModel
    api.updateSessionThinking = originalThinking
    if (originalWindow) Object.defineProperty(globalThis, 'window', originalWindow)
    else Reflect.deleteProperty(globalThis, 'window')
  }
}

const savedStorage = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage')
try {
  const request: AgentInput = { project_id: 'same-text-lifetime', message: { role: 'user', content: 'same text' } }
  const stale = JSON.stringify({ signature: JSON.stringify(request), request: { ...request, input_id: 'obsolete-input' } })
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
    getItem: () => stale, setItem() {}, removeItem() {}
  } })
  const identities: string[] = []
  for (const session of ['old-session', 'fresh-session']) {
    await withInputSubmitter(initialChatState(), async control => {
      const task = control.submit(request)
      const call = await control.call(0)
      assert.notEqual(call.request.input_id, 'obsolete-input', 'new chat lifetimes cannot restore old cached input identities')
      identities.push(call.request.input_id!)
      call.response.resolve(receiptFor(call.request, control.state, session))
      await task
    })
  }
  assert.equal(new Set(identities).size, 2, 'equal text in another lifecycle is a new submission')
} finally {
  if (savedStorage) Object.defineProperty(globalThis, 'sessionStorage', savedStorage)
  else Reflect.deleteProperty(globalThis, 'sessionStorage')
}

await withInputSubmitter(processingDelivery, async control => {
  const task = control.submit({ session_id: 'withdrawal-session', delivery: 'queue', message: nextQueued.message })
  const call = await control.call(0)
  control.state = reduceConversation(control.state, { type: 'state', cursor: 'withdrawal:5', pending: [] })
  call.response.resolve({ ...receiptFor(call.request, control.state), cursor: 'withdrawal:4' })
  await task
  assert.equal(control.state.pending.some(item => item.input_id === call.request.input_id), false,
    'the submitter receipt callback respects a withdrawal received before HTTP completes')
})

await withInputSubmitter(initialChatState(), async control => {
  const request: AgentInput = { project_id: 'test-new-session-burst', delivery: 'queue', message: { role: 'user', content: 'same new message' } }
  const first = control.submit(request)
  const second = control.submit(request)
  const third = control.submit(request)
  const ids = control.sending.map(item => item.input_id)
  assert.equal(new Set(ids).size, 3)
  assert.ok(control.sending.every(item => item.expected_turn_id === null))
  assert.deepEqual(conversationMessages(control.state, control.sending).map(item => item.id), [ids[0], `${ids[0]}-processing`])
  assert.deepEqual(conversationPendingInputs(control.state, control.sending).map(item => item.input_id), ids.slice(1))
  const firstCall = await control.call(0)
  assert.equal(firstCall.request.session_id, undefined)
  assert.equal(control.calls.length, 1)
  firstCall.response.resolve(receiptFor(firstCall.request, control.state, 'created-once', true))
  await first
  assert.deepEqual(control.sending.map(item => item.input_id), ids.slice(1))
  assert.deepEqual(conversationMessages(control.state, control.sending).map(item => item.id), [ids[0], `${ids[0]}-processing`])
  control.state = reduceConversation(control.state, { type: 'begin', cursor: 'burst:begin', turn_id: 'created-turn' })
  control.state = reduceConversation(control.state, chunk({ ...delivered(firstCall.request.input_id!),
    meta: { ...delivered(firstCall.request.input_id!).meta, message: firstCall.request.message } }))
  const secondCall = await control.call(1)
  assert.equal(secondCall.request.session_id, 'created-once', 'later new-chat submissions bind to the first receipt session')
  assert.equal(secondCall.request.expected_turn_id, null, 'session binding must not recapture the turn')
  secondCall.response.resolve(receiptFor(secondCall.request, control.state, 'created-once'))
  await second
  const thirdCall = await control.call(2)
  assert.equal(thirdCall.request.session_id, 'created-once')
  assert.equal(thirdCall.request.expected_turn_id, null)
  assert.deepEqual(conversationPendingInputs(control.state, control.sending).map(item => item.input_id), ids.slice(1))
  assert.deepEqual(conversationMessages(control.state, control.sending).map(item => item.id), [ids[0], `assistant-${ids[0]}`])
  thirdCall.response.resolve(receiptFor(thirdCall.request, control.state, 'created-once'))
  await third
  await control.settled()
  assert.deepEqual(control.calls.map(call => call.request.session_id), [undefined, 'created-once', 'created-once'])
  assert.deepEqual(control.calls.map(call => call.request.input_id), ids)
  assert.equal(request.session_id, undefined)
  assert.deepEqual(control.sending, [])
  assert.equal(control.state.running, true)
})

for (const roundtrip of [false, true]) {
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
    assert.equal(a2.request.session_id, 'session-A', 'already queued A inputs retain their creation lifetime')
    a2.response.resolve(receiptFor(a2.request, control.state, 'session-A'))
    await second
    const b = await control.call(2)
    assert.equal(b.request.project_id, 'B')
    assert.equal(b.request.session_id, undefined, 'B must never carry session-A')
    b.response.resolve(receiptFor(b.request, control.state, 'session-B'))
    await other
    if (returned) {
      const freshA = await control.call(3)
      assert.equal(freshA.request.project_id, 'A')
      assert.equal(freshA.request.session_id, undefined, 'A -> B -> A is a new creation lifetime, not a cached session')
      freshA.response.resolve(receiptFor(freshA.request, control.state, 'session-A-new'))
      await returned
    }
  })
}
await withInputSubmitter(initialChatState(), async control => {
  const existing = control.submit({ project_id: 'A', session_id: 'existing-A', message: { role: 'user', content: 'existing' } })
  const fresh = control.submit({ project_id: 'A', message: { role: 'user', content: 'new chat' } })
  const a = await control.call(0)
  a.response.resolve(receiptFor(a.request, control.state))
  await existing
  const newA = await control.call(1)
  assert.equal(newA.request.session_id, undefined, 'an explicit session receipt must not bind a later new chat')
  newA.response.resolve(receiptFor(newA.request, control.state, 'fresh-A'))
  await fresh
})

await withInputSubmitter(processingDelivery, async control => {
  const request: AgentInput = { session_id: 'failure-session', delivery: 'queue', message: { role: 'user', content: 'invalid input' } }
  const first = control.submit(request)
  const second = control.submit({ ...request, message: { role: 'user', content: 'after invalid' } })
  const third = control.submit({ ...request, message: { role: 'user', content: 'still waiting' } })
  const ids = control.sending.map(item => item.input_id)
  const firstCall = await control.call(0)
  const rejection = new ApiError('Input validation failed', 422, 422)
  const rejectedTask = assert.rejects(first, error => error === rejection)
  firstCall.response.reject(rejection)
  await rejectedTask
  assert.deepEqual(control.sending.map(item => item.input_id), ids.slice(1), 'deterministic 4xx removes only the failed request')
  assert.equal(control.receipts.length, 0)
  assert.deepEqual(conversationPendingInputs(control.state, control.sending).map(item => item.input_id), ids.slice(1))
  const failures = failureMessages(rejection.message, request.message)
  assert.deepEqual(conversationMessages(control.state, control.sending, failures).slice(0, 2).map(item => item.id),
    ['direct', 'assistant-direct'], 'failed-input reporting must not project surviving queues into the conversation')
  assert.equal(conversationMessages(control.state, control.sending, failures).at(-1)?.status, 'error')
  const secondCall = await control.call(1)
  assert.equal(secondCall.request.input_id, ids[1], 'a rejected admission must not poison later submissions')
  secondCall.response.resolve(receiptFor(secondCall.request, control.state))
  await second
  assert.deepEqual(control.sending.map(item => item.input_id), ids.slice(2))
  const thirdCall = await control.call(2)
  thirdCall.response.resolve(receiptFor(thirdCall.request, control.state))
  await third
  await control.settled()
  assert.deepEqual(control.calls.map(call => call.request.input_id), ids, 'deterministic failures are not retried')
  assert.deepEqual(control.receipts.map(receipt => receipt.input.input_id), ids.slice(1))
  assert.deepEqual(control.state.pending.map(item => item.input_id), ids.slice(1))
  assert.deepEqual(control.sending, [])
})

for (const code of [400, 403]) {
  await withInputSubmitter(complete, async control => {
    const request: AgentInput = { session_id: `gateway-${code}`, message: { role: 'user', content: 'rejected by gateway' } }
    const task = control.submit(request)
    const call = await control.call(0)
    const rejection = new ApiError('Fixture gateway refused this input', 200, code)
    const rejectedTask = assert.rejects(task, error => error === rejection)
    call.response.reject(rejection)
    await rejectedTask
    await control.settled()
    assert.equal(control.calls.length, 1, 'a gateway 4xx envelope must not enter the transient retry loop')
    assert.deepEqual(control.state, complete, 'gateway rejection must preserve canonical history')
    assert.deepEqual(control.sending, [])
    assert.deepEqual(control.receipts, [])
  })
}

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
  const retryCall = await control.call(2) // The production retry waits 1.5 seconds; no polling or mocked timers.
  assert.deepEqual(retryCall.request, secondCall.request, '500 retry preserves the exact input ID, session and expected turn')
  assert.equal(retryCall.request.expected_turn_id, 'task')
  assert.deepEqual(control.sending.map(item => item.input_id), ids.slice(1), 'retry must retain both the failed attempt and later queued input')
  assert.deepEqual(control.receipts.map(receipt => receipt.input.input_id), ids.slice(0, 1))
  assert.equal(control.calls.length, 3, 'later admission stays blocked until the retry receives its receipt')
  retryCall.response.resolve(receiptFor(retryCall.request, control.state))
  await second
  assert.deepEqual(control.sending.map(item => item.input_id), ids.slice(2))
  const thirdCall = await control.call(3)
  assert.equal(thirdCall.request.input_id, ids[2])
  assert.equal(thirdCall.request.expected_turn_id, 'task')
  thirdCall.response.resolve(receiptFor(thirdCall.request, control.state))
  await third
  await control.settled()
  assert.deepEqual(control.calls.map(call => call.request.input_id), [ids[0], ids[1], ids[1], ids[2]])
  assert.deepEqual(control.receipts.map(receipt => receipt.input.input_id), ids, 'retry acknowledgment does not replay an earlier accepted input')
  assert.deepEqual(control.sending, [])
})

for (const session_id of [undefined, 'closing-session']) {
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
    assert.equal(secondCall.request.session_id, receipt.session_id, 'navigation must not split a new conversation')
    secondCall.response.reject(new TypeError('Connection interrupted'))
    const retry = await control.call(2)
    assert.deepEqual(retry.request, secondCall.request, 'background retry keeps the original input identity')
    retry.response.resolve(receiptFor(retry.request, control.state))
    await second
    await control.settled()
    assert.deepEqual(control.calls.map(call => call.request.input_id), [ids[0], ids[1], ids[1]])
    assert.equal(control.receipts.length, 0, 'late receipts must not update an unmounted view')
    assert.equal(control.sendingSnapshots.length, snapshots, 'background submission must not publish to an unmounted view')
  })
}

console.log('Session inputs: ordering, segmentation, deduplication, replay, timer, completion, burst submission, serial admission, receipt/failure isolation, project/session-scoped new-session binding and A-B-A lifetimes, 500 retry identity, queue/steer projection, paused queue inheritance/resume, promotion, authorization updates, closed-view admission and revision-safe draft restoration passed.')
