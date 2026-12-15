import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { AssistantMessage } from '~/components/messages/AssistantMessage'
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
