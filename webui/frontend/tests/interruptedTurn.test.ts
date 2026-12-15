import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { AssistantMessage } from '~/components/messages/AssistantMessage'
import { ChatPanel } from '~/components/chat/ChatPanel'
import type { ChatComposerCtx } from '~/components/chat/ChatPanel'
import type { ChatState } from '~/lib/sessionChat'
import { TurnProcess } from '~/components/messages/TurnProcess'
import { TaskPlan } from '~/components/messages/TaskPlan'
import { splitTurn } from '~/components/messages/turnSplit'
import { initialChatState, reduceConversation } from '~/lib/sessionChat'
import { LangProvider } from '~/lib/i18n'
import type { Lang } from '~/lib/i18n'
import type { AgentMessage, AgentTask, HistoryMessage } from '~/lib/agentProvider'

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
vi.mock('~/components/common/Composer', () => ({ Composer: () => null }))
vi.mock('~/components/messages/MessageList', () => ({ MessageList: () => null }))
vi.mock('~/components/messages/MessageListSkeleton', () => ({ MessageListSkeleton: () => null }))
vi.mock('~/components/messages/MessageNavRail', () => ({ MessageNavRail: () => null }))
vi.mock('~/lib/useHydrated', () => ({ useHydrated: () => false }))
vi.mock('react-router', () => ({ useRevalidator: () => ({ revalidate: () => {} }) }))
const chat = vi.hoisted(() => ({ state: null as ChatState | null }))
vi.mock('~/lib/sessionChat', async (importOriginal) => ({
  ...await importOriginal<typeof import('~/lib/sessionChat')>(),
  useSessionChat: () => ({ state: chat.state, sending: [], failures: [], pendingInputs: [], refresh: () => {} })
}))

const tasks: AgentTask[] = [
  { id: 'T_1', label: 'sleep 60 first', status: 'running' },
  { id: 'T_2', label: 'sleep 60 second', status: 'pending' },
  { id: 'T_3', label: 'sleep 60 third', status: 'pending' }
]
const history: HistoryMessage = { role: 'assistant', content: 'partial narration', parts: [
  { kind: 'tasks', tasks }, { kind: 'text', text: 'partial narration' }, { kind: 'interrupted' }
] }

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

function composerThinking(state: ChatState) {
  chat.state = state
  let ctx: ChatComposerCtx | undefined
  render('en', createElement(ChatPanel, { sessionId: 'session', projectId: 'project',
    initialPlan: { tasks: tasks.map(task => ({ ...task, status: 'pending' })), active: false },
    renderSender: value => { ctx = value; return null } }))
  return ctx!.thinking!
}

describe('composer plan after interruption', () => {
  it('uses the sealed turn snapshot immediately instead of a stale GET plan', () => {
    const thinking = composerThinking(stoppedMessage())
    expect(thinking.planInterrupted).toBe(true)
    expect(thinking.planActive).toBe(false)
    expect(thinking.tasks).toStrictEqual(tasks)
  })

  it('does not reactivate the interrupted plan before the next input frame', () => {
    const next = reduceConversation(stoppedMessage(), { type: 'begin', cursor: 'e:5', turn_id: 'next' })
    const thinking = composerThinking(next)
    expect(thinking.planInterrupted).toBe(false)
    expect(thinking.planActive).toBe(false)
  })

  it('makes a new turn plan live without inheriting the prior interrupt marker', () => {
    const next = reduceConversation(stoppedMessage(), { type: 'begin', cursor: 'e:5', turn_id: 'next' })
    next.active = [{ id: 'next', status: 'updating', message: { role: 'assistant', content: '', parts: [{ kind: 'tasks', tasks }] } }]
    const thinking = composerThinking(next)
    expect(thinking.planInterrupted).toBe(false)
    expect(thinking.planActive).toBe(true)
  })

  it('does not label a later completed turn as interrupted', () => {
    const state = stoppedMessage()
    state.history.push({ id: 'finished', status: 'success', message: { role: 'assistant', content: 'finished' } })
    expect(composerThinking(state).planInterrupted).toBe(false)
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
    expect(html).not.toContain('msa-agent-working')
    expect(html).toContain('grid-rows-[1fr]')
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

  it('does not animate an interrupt marker even if the caller still says streaming', () => {
    const message = stoppedMessage().history[0].message
    const html = render('en', createElement(AssistantMessage, { message, streaming: true }))
    expect(html).toContain('Interrupted')
    expect(html).not.toContain('Processing')
    expect(html).not.toContain('msa-agent-working')
    expect(html).not.toContain(' ...')
  })

  it.each(['en', 'zh'] as const)('preserves authoritative duration and a paused header in %s', (lang) => {
    const html = render(lang, createElement(TurnProcess, { done: false, live: true, interrupted: true,
      startedAt: Date.now() - 300_000, durationMs: 91_000, children: 'partial work' }))
    expect(html).toContain('1m 31s')
    expect(html).toContain('data-icon="paused"')
    expect(html).not.toContain('data-icon="task"')
    expect(html).not.toContain('msa-agent-working')
    expect(html).not.toContain(' ...')
  })

  it('keeps normal live and completed headers unchanged', () => {
    const live = render('en', createElement(TurnProcess, { done: false, live: true, children: null }))
    expect(live).toContain('Processing')
    expect(live).toContain('msa-agent-working')
    expect(live).toContain(' ...')
    const done = render('en', createElement(TurnProcess, { done: true, live: false, durationMs: 91_000, children: 'work' }))
    expect(done).toContain('Processed')
    expect(done).toContain('1m 31s')
    expect(done).toContain('grid-rows-[0fr]')
    expect(done).not.toContain('Interrupted')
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
    expect(html).not.toContain('msa-agent-working')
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
