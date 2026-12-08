/** Replay real session event shapes through the UI's single reducer. */
import assert from 'node:assert/strict'
import { acknowledgePromotion, conversationMessages, initialChatState, reduceConversation, type ConversationEvent, type PendingInput } from '~/lib/sessionChat'
import type { AgentChunk } from '~/lib/agentProvider'
import { draftFromMessage, readComposerDraft, saveComposerDraft } from '~/lib/composerDraft'

const input = (id: string): PendingInput => ({ input_id: id,
  request: { message: { role: 'user', content: id } }, delivery: 'steer',
  state: 'pending', held: null, revision: 1 })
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
assert.equal(conversationMessages(idle).length, 1)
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
console.log('Session inputs: ordering, segmentation, deduplication, replay, timer, completion, immediate promotion, authorization updates and queued draft restoration passed.')
