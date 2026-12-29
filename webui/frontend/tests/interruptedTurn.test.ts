import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { AssistantMessage } from '~/components/messages/AssistantMessage'
import { TaskPlan } from '~/components/messages/TaskPlan'
import { AuthConfirmStepCard } from '~/components/messages/steps/AuthConfirmStepCard'
import { TerminalStepCard } from '~/components/messages/steps/TerminalStepCard'
import { ToolCallStepCard } from '~/components/messages/steps/ToolCallStepCard'
import { latestForkPoint, splitTurn } from '~/components/messages/turnSplit'
import { conversationWaitingStatus, initialChatState, reduceConversation } from '~/lib/sessionChat'
import { LangProvider } from '~/lib/i18n'
import type { Lang } from '~/lib/i18n'
import type { AgentMessage, AgentTask, HistoryMessage } from '~/lib/agentProvider'
vi.mock('~/components/common/FileCard', () => ({ FileTypeIcon: () => null }))
vi.mock('~/assets/icons/invoke.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/terminal.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/generating.svg?react', () => ({ default: () => createElement('svg', { 'data-icon': 'spinner' }) }))
vi.mock('~/assets/icons/task.svg?react', () => ({ default: () => createElement('svg', { 'data-icon': 'task' }) }))
vi.mock('~/assets/icons/task-paused.svg?react', () => ({ default: () => createElement('svg', { 'data-icon': 'paused' }) }))
vi.mock('~/assets/icons/task-done.svg?react', () => ({ default: () => createElement('svg', { 'data-icon': 'done' }) }))
vi.mock('~/assets/icons/task-running.svg?react', () => ({ default: () => createElement('svg', { 'data-icon': 'running' }) }))
vi.mock('~/assets/icons/task-waiting.svg?react', () => ({ default: () => createElement('svg', { 'data-icon': 'waiting' }) }))
vi.mock('~/assets/icons/todo.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/arrow-down.svg?react', () => ({ default: () => null }))
vi.mock('~/components/common/Markdown', () => ({ Markdown: ({ content }: { content: string }) => createElement('p', null, content) }))
vi.mock('~/components/messages/ThoughtsFlow', () => ({ ThoughtsFlow: () => null }))
vi.mock('~/components/messages/ToolBatch', () => ({ ToolBatch: () => null }))
vi.mock('~/components/messages/ToolComposing', () => ({ ToolComposing: () => createElement('span', null, 'composing') }))
vi.mock('~/components/messages/StepCard', () => ({ StepCard: () => null }))
vi.mock('~/components/messages/ArtifactFiles', () => ({ ArtifactFiles: () => null }))
vi.mock('~/components/messages/ErrorCard', () => ({ ErrorCard: () => null }))
vi.mock('~/components/messages/TurnPlan', () => ({ TurnPlan: () => null }))
const tasks: AgentTask[] = [
  { id: 'T_1', label: 'sleep 60 first', status: 'running' },
  { id: 'T_2', label: 'sleep 60 second', status: 'pending' },
  { id: 'T_3', label: 'sleep 60 third', status: 'pending' }
]
const history: HistoryMessage = { role: 'assistant', content: 'partial narration', parts: [
  { kind: 'tasks', tasks }, { kind: 'text', text: 'partial narration' }, { kind: 'interrupted' }
] }

it('limits /branch to the latest reply and never falls back after an interruption', () => {
  const first = { id: 'first', status: 'success', message: {
    role: 'assistant' as const, content: 'done', forkAfterSeq: 7
  } }
  const last = { ...first, id: 'last', message: { ...first.message, forkAfterSeq: 12 } }
  expect(latestForkPoint([first, last])).toBe(12)
  expect(latestForkPoint([first, { ...last, status: 'updating' }])).toBeUndefined()
  const stopped = { ...last, message: { ...last.message, parts: [{ kind: 'interrupted' as const }] } }
  expect(latestForkPoint([first, stopped])).toBeUndefined()
})

function render(lang: Lang, child: React.ReactNode) {
  return renderToStaticMarkup(createElement(LangProvider, { initialLang: lang, children: child }))
}

function stoppedMessage() {
  let state = reduceConversation(initialChatState(), { type: 'begin', cursor: 'e:1', turn_id: 'turn' })
  state = reduceConversation(state, { type: 'chunk', cursor: 'e:2', chunk: { type: 'text', content: 'partial narration' } })
  state = reduceConversation(state, { type: 'state', cursor: 'e:3', running: true, stopping: true, turn_id: 'turn' })
  return reduceConversation(state, { type: 'snapshot', cursor: 'e:4', history: [history], frames: [],
    running: false, stopping: false, turn_id: null })
}

describe('waiting for user input', () => {
  it.each([AuthConfirmStepCard, TerminalStepCard, ToolCallStepCard])('marks live pending approvals without showing execution in %s', (Card) => {
    const meta = { state: 'pending', status: 'running', request_id: 'request', session_id: 's' }
    const card = (extra = {}) => render('zh', createElement(Card, {
      step: { kind: 'tool_call', meta: { ...meta, ...extra } }
    }))
    expect(card()).toContain('等待确认')
    expect(card()).toContain('本次运行')
    expect(card()).not.toContain('data-icon="spinner"')
    expect(card({ state: 'approved' })).not.toContain('等待确认')
    expect(card({ state: 'rejected' })).not.toContain('data-icon="spinner"')
    expect(card({ request_id: '' })).not.toContain('等待确认')
  })

  it('tracks concurrent approvals through live frames and reconnect, then clears on stop or a new turn', () => {
    const ask = (id: string) => ({ type: 'step' as const, content: '', meta: {
      kind: 'file_write', call_id: id, request_id: id, session_id: 's', state: 'pending', status: 'running'
    } })
    let state = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'e:1',
      running: true, turn_id: 'turn', frames: [ask('first'), ask('second')] })
    expect(conversationWaitingStatus(state)).toBe('permission')
    state = reduceConversation(state, { type: 'chunk', cursor: 'e:2', chunk: {
      ...ask('first'), meta: { ...ask('first').meta, state: 'approved' }
    } })
    expect(conversationWaitingStatus(state)).toBe('permission')
    const stopped = reduceConversation(state, { type: 'state', cursor: 'e:3', running: true, stopping: true })
    expect(conversationWaitingStatus(stopped)).toBeNull()
    state = reduceConversation(state, { type: 'chunk', cursor: 'e:4', chunk: {
      ...ask('second'), meta: { ...ask('second').meta, state: 'rejected' }
    } })
    expect(conversationWaitingStatus(state)).toBeNull()
    expect(conversationWaitingStatus(reduceConversation(stopped, { type: 'begin', cursor: 'e:5', turn_id: 'next' }))).toBeNull()
  })

  it('distinguishes a live question from historical or non-actionable pending cards', () => {
    const pending = { type: 'step' as const, content: '', meta: {
      kind: 'question', call_id: 'q', request_id: 'request', session_id: 's', state: 'pending'
    } }
    const state = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'e:1', running: true,
      turn_id: 'turn', frames: [pending] })
    expect(conversationWaitingStatus(state)).toBe('question')
    expect(conversationWaitingStatus({ ...state, running: false })).toBeNull()
    expect(conversationWaitingStatus(reduceConversation(state, { type: 'chunk', cursor: 'e:2', chunk: {
      ...pending, meta: { kind: 'question', call_id: 'q', state: 'answered' }
    } }))).toBeNull()
    expect(conversationWaitingStatus(reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'e:3',
      running: true, frames: [{ ...pending, meta: { ...pending.meta, request_id: '' } }] }))).toBeNull()
  })
})

describe('interrupted turn presentation', () => {
  it.each(['en', 'zh'] as const)('renders the stop snapshot as terminal, without hiding partial work in %s', (lang) => {
    const state = stoppedMessage()
    const item = state.history[0]
    const html = render(lang, createElement(AssistantMessage, { message: item.message, streaming: item.status === 'updating' }))
    expect(state.running).toBe(false)
    expect(state.active).toStrictEqual([])
    expect(html).toContain(lang === 'en' ? 'Interrupted' : '已中断')
    expect(html).not.toContain(lang === 'en' ? 'Processing' : '处理中')
    expect(html).toContain('partial narration')
    expect(html).toContain('0/3')
    expect(html).toContain('data-icon="paused"')
    const split = splitTurn(item.message.parts ?? [], false)
    expect(split.interrupted).toBe(true)
    expect(split.loopDone).toBe(false)
    expect(split.summary).toBeNull()
  })

  it('uses the same terminal display on history replay', () => {
    const live = stoppedMessage()
    const replay = reduceConversation(initialChatState(), { type: 'snapshot', cursor: 'e:4', history: [history],
      frames: [], running: false, stopping: false, turn_id: null })
    expect(replay.history).toStrictEqual(live.history)
  })

  it('marks only the running task, preserving completed and pending tasks', () => {
    const mixed: AgentTask[] = [{ ...tasks[0], status: 'done' }, { ...tasks[1], status: 'running' }, tasks[2]]
    const html = render('en', createElement(TaskPlan, { tasks: mixed, isLast: true, streaming: true, interrupted: true }))
    expect(html).toContain('1/3')
    expect(html.match(/Interrupted/g)).toHaveLength(2)
    expect(html).toContain('data-icon="done"')
    expect(html).toContain('data-icon="paused"')
    expect(html).toContain('data-icon="waiting"')
    expect(html).not.toContain('data-icon="running"')
    expect(mixed.map(task => task.status)).toStrictEqual(['done', 'running', 'pending'])
  })

  it('marks only the last plan snapshot, not previously running tasks that later completed', () => {
    const finalTasks: AgentTask[] = [{ ...tasks[0], status: 'done' }, { ...tasks[1], status: 'running' }, tasks[2]]
    const message: AgentMessage = { role: 'assistant', content: '', parts: [
      { kind: 'tasks', tasks }, { kind: 'tasks', tasks: finalTasks }, { kind: 'interrupted' }
    ] }
    const html = render('en', createElement(AssistantMessage, { message, streaming: false }))
    expect(html.match(/Interrupted/g)).toHaveLength(3)
    expect(html).toContain('data-icon="done"')
  })

  it('keeps a new turn live without rewriting the interrupted history', () => {
    const previous = stoppedMessage()
    const next = reduceConversation(previous, { type: 'begin', cursor: 'e:5', turn_id: 'next' })
    const narrated = reduceConversation(next, { type: 'chunk', cursor: 'e:6', chunk: { type: 'text', content: 'continuing' } })
    const message: AgentMessage = narrated.active[0].message
    const html = render('en', createElement(AssistantMessage, { message, streaming: true }))
    expect(narrated.history).toStrictEqual(previous.history)
    expect(html).toContain('Processing')
    expect(html).not.toContain('Interrupted')
  })
})
