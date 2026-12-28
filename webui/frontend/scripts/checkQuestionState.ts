/**
 * Question state and streaming-merge regressions. Run `pnpm check:questions`.
 */
import { createElement, type ComponentProps, type KeyboardEvent, type ReactElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeAll, describe, expect, it, vi } from 'vitest'
import type { MsaTextArea } from '~/components/common/MsaTextArea'
import * as questionState from '~/components/messages/questionState'
import { api } from '~/lib/api'
import { LangProvider } from '~/lib/i18n'
import {
  CUSTOM_OPTION_ID,
  allAnswered,
  answerLabels,
  createQuestionState,
  editCustom,
  isAnswered,
  select,
  setTab,
  syncQuestionState,
  toAnswers,
  type QuestionState,
  type QuestionView
} from '~/components/messages/questionState'
import {
  applyChunk,
  type AgentChunk,
  type AgentMessage
} from '~/lib/agentProvider'

const q = (
  id: string,
  header: string,
  multi = false,
  allowCustom = true
): QuestionView => ({
  id,
  header,
  question: `${header}?`,
  options: [
    { id: `${id}_o0`, label: `${header} A` },
    { id: `${id}_o1`, label: `${header} B` }
  ],
  multi_select: multi,
  allow_custom: allowCustom
})

const start = (questions: QuestionView[]): QuestionState =>
  createQuestionState(questions.length)

const keyboardInput = vi.hoisted(() => ({
  onKeyDown: undefined as ComponentProps<typeof MsaTextArea>['onKeyDown'],
  store: undefined as { state: QuestionState } | undefined,
  options: [] as ReactElement<ComponentProps<'button'>>[]
}))
vi.mock('react', async original => {
  const react = await original<typeof import('react')>()
  return { ...react, useState: ((initial: unknown) => {
    const result = react.useState(initial)
    const store = keyboardInput.store
    if (!store || result[0] !== store.state) return result
    return [store.state, (next: QuestionState | ((prev: QuestionState) => QuestionState)) => {
      store.state = typeof next === 'function' ? next(store.state) : next
    }]
  }) as typeof react.useState }
})
vi.mock('react/jsx-dev-runtime', async original => {
  const runtime = await original<typeof import('react/jsx-dev-runtime')>()
  return { ...runtime, jsxDEV: (...args: Parameters<typeof runtime.jsxDEV>) => {
    const node = runtime.jsxDEV(...args)
    const props = args[1] as ComponentProps<'button'>
    if (args[0] === 'button' && (props.role === 'radio' || props.role === 'checkbox'))
      keyboardInput.options.push(node as ReactElement<ComponentProps<'button'>>)
    return node
  } }
})
vi.mock('~/components/common/MsaTextArea', () => ({ MsaTextArea: (props: ComponentProps<typeof MsaTextArea>) => {
  keyboardInput.onKeyDown = props.onKeyDown
  return null
} }))
let QuestionStepCard: typeof import('~/components/messages/steps/QuestionStepCard')['QuestionStepCard']
beforeAll(async () => {
  for (const icon of ['custom-instruction', 'arrow-down', 'task-done', 'edit'])
    vi.doMock(`~/assets/icons/${icon}.svg?react`, () => ({ default: () => null }))
  ;({ QuestionStepCard } = await import('~/components/messages/steps/QuestionStepCard'))
})

function renderQuestion(state: QuestionState, questions = [q('q0', 'Format')]) {
  const store = { state }
  keyboardInput.store = store
  keyboardInput.options = []
  const initial = vi.spyOn(questionState, 'createQuestionState').mockReturnValue(state)
  try {
    const markup = renderToStaticMarkup(createElement(LangProvider, { children: createElement(QuestionStepCard, {
      step: { kind: 'question', meta: { state: 'pending', request_id: 'req', session_id: 'session', questions } }
    }) }))
    return { store, options: keyboardInput.options, markup }
  } finally { initial.mockRestore() }
}

describe('custom answer keyboard', () => {
  it.each([
    ['Enter', false, false, 13], ['Shift+Enter', true, false, 13],
    ['IME Enter', false, true, 13], ['IME final Enter', false, false, 229]
  ])(
    '%s confirms only a plain Enter', (_key, shiftKey, isComposing, keyCode) => {
      const questions = [q('q0', 'Format')]
      renderQuestion(editCustom(start(questions), '第一行\n第二行', questions))
      const answer = vi.spyOn(api, 'answerQuestion').mockResolvedValue({ resolved: true })
      const event = { key: 'Enter', shiftKey, nativeEvent: { isComposing, keyCode }, preventDefault: vi.fn() } as unknown as KeyboardEvent<HTMLTextAreaElement>
      expect(keyboardInput.onKeyDown).toBeTypeOf('function')
      keyboardInput.onKeyDown!(event)
      if (shiftKey || isComposing || keyCode === 229) {
        expect(event.preventDefault).not.toHaveBeenCalled()
        expect(answer).not.toHaveBeenCalled()
      } else {
        keyboardInput.onKeyDown!(event)
        expect(event.preventDefault).toHaveBeenCalled()
        expect(answer).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
          answers: [{ question_id: 'q0', option_ids: [CUSTOM_OPTION_ID], custom_text: '第一行\n第二行' }]
        }), { silent: false })
      }
    }
  )

  it('keeps the current question open when Enter finishes an IME candidate', () => {
    const questions = [q('q0', 'Format'), q('q1', 'Language')]
    const card = renderQuestion(editCustom(start(questions), '答案', questions), questions)
    const answer = vi.spyOn(api, 'answerQuestion')
    const event = { key: 'Enter', nativeEvent: { isComposing: false, keyCode: 229 }, preventDefault: vi.fn() } as unknown as KeyboardEvent<HTMLTextAreaElement>
    keyboardInput.onKeyDown!(event)
    expect(event.preventDefault).not.toHaveBeenCalled()
    expect(card.store.state.tab).toBe(0)
    expect(card.store.state.picked[1]).toEqual([])
    expect(answer).not.toHaveBeenCalled()
    keyboardInput.onKeyDown!({ ...event, nativeEvent: { isComposing: false, keyCode: 13 } } as unknown as KeyboardEvent<HTMLTextAreaElement>)
    expect(card.store.state.tab).toBe(1)
  })

  it.each([false, true])('does not confirm an empty or submitting answer: %s', submitting => {
    const state = submitting ? editCustom(start([q('q0', 'Format')]), 'answer', [q('q0', 'Format')]) : start([q('q0', 'Format')])
    renderQuestion({ ...state, submitting })
    const answer = vi.spyOn(api, 'answerQuestion')
    const event = { key: 'Enter', nativeEvent: { isComposing: false }, preventDefault: vi.fn() } as unknown as KeyboardEvent<HTMLTextAreaElement>
    keyboardInput.onKeyDown!(event)
    expect(event.preventDefault).toHaveBeenCalled()
    expect(answer).not.toHaveBeenCalled()
  })
})

describe('question state interactions', () => {
  it.each([false, true])('ignores a double-click after advancing to a question with multi-select %s', multi => {
    const questions = [q('q0', 'Format'), q('q1', 'Language', multi), q('q2', 'Name')]
    const first = renderQuestion(start(questions), questions)
    first.options[0]!.props.onClick!({ detail: 1 } as never)
    const second = renderQuestion(first.store.state, questions)
    expect(second.markup).toContain('Language?')
    second.options[0]!.props.onClick!({ detail: 2 } as never)
    expect(second.store.state.tab).toBe(1)
    expect(second.store.state.picked).toEqual([['q0_o0'], [], []])
    expect(toAnswers(second.store.state, questions)[1]?.option_ids).toEqual([])
    second.options[0]!.props.onClick!({ detail: 1 } as never)
    expect(second.store.state.picked[1]).toEqual(['q1_o0'])
  })

  it('advances after a single choice without submitting the last answer', () => {
    const questions = [q('q0', 'Format'), q('q1', 'Language')]
    let step = select(start(questions), questions, 'q0_o0')
    expect(step.state.tab).toBe(1)
    expect(step.state.picked[0]).toEqual(['q0_o0'])
    step = select(step.state, questions, 'q1_o0')
    expect(step.state.tab).toBe(1)
    expect(allAnswered(step.state, questions)).toBe(true)
    expect(step).not.toHaveProperty('submit')
    const replaced = select(setTab(step.state, 0), questions, 'q0_o1').state
    expect(replaced.tab).toBe(1)
    expect(replaced.picked).toEqual([['q0_o1'], ['q1_o0']])
  })

  it.each<[string, boolean, string]>([['multiple', true, 'q0_o0'], ['custom', false, CUSTOM_OPTION_ID]])(
    'keeps %s answers on the current question', (_kind, multi, optionId) => {
      const questions = [q('q0', 'Format', multi), q('q1', 'Language')]
      const state = select(start(questions), questions, optionId).state
      expect(state.tab).toBe(0)
      expect(state.picked[0]).toEqual([optionId])
      expect(editCustom(state, 'My format', questions).tab).toBe(0)
    }
  )

  it('retains multiple choices and deselects an option when clicked again', () => {
    const questions = [q('q0', 'Features', true)]
    let s = select(start(questions), questions, 'q0_o0').state
    s = select(s, questions, 'q0_o1').state
    expect(s.picked[0]?.length === 2, 'multi-select retains all choices').toBe(true)
    s = select(s, questions, 'q0_o0').state
    expect(s.picked[0]?.join() === 'q0_o1', 'clicking again deselects an option').toBe(true)
  })

  // Custom input stays local until the final submission.
  it('retains raw custom drafts while trimming only the submitted answer', () => {
    const questions = [q('q0', 'Format')]
    let s = select(start(questions), questions, CUSTOM_OPTION_ID).state
    expect(!allAnswered(s, questions) && !isAnswered(s, 0), 'empty custom input is unanswered').toBe(true)
    s = editCustom(s, '  Parquet\n\n第二行  ', questions)
    expect(s.custom[0]).toBe('  Parquet\n\n第二行  ')
    expect(s.tab).toBe(0)
    expect(allAnswered(s, questions)).toBe(true)
    expect(toAnswers(s, questions)[0]?.custom_text).toBe('Parquet\n\n第二行')
    expect(answerLabels(s, questions, 0)[0]).toBe('  Parquet\n\n第二行  ')
    s = editCustom(s, '   ', questions)
    expect(!isAnswered(s, 0) && !allAnswered(s, questions), 'clearing input deselects the custom answer').toBe(true)
  })

  it('preserves four question drafts across repeated navigation and enforces submission guards', () => {
    const questions = [q('q0', 'Format'), q('q1', 'Language'), q('q2', 'Charts', true), q('q3', 'Name')]
    let s = start(questions)
    for (let i = 0; i < questions.length; i++) {
      s = setTab(s, i)
      s = editCustom(s, `第${i + 1}题草稿\n第二行`, questions)
    }
    for (let round = 0; round < 5; round++) {
      for (let i = questions.length - 1; i >= 0; i--) {
        s = setTab(s, i)
        expect(s.custom[i] === `第${i + 1}题草稿\n第二行`, `round ${round + 1}: question ${i + 1} draft survives`).toBe(true)
        expect(s.picked[i]?.includes(CUSTOM_OPTION_ID) === true, `round ${round + 1}: question ${i + 1} selection survives`).toBe(true)
      }
    }
    expect(allAnswered(s, questions), 'all four questions must be answered').toBe(true)
    const payload = toAnswers(s, questions)
    expect(
      payload.every((a, i) => a.question_id === questions[i]?.id && a.custom_text.startsWith(`第${i + 1}题`)),
      'answers match their question IDs'
    ).toBe(true)
    s = setTab(s, 1)
    s = select(s, questions, 'q1_o1').state
    expect(s.custom[1] === '第2题草稿\n第二行', 'fixed choices preserve custom drafts').toBe(true)
    expect(toAnswers(s, questions)[1]?.custom_text === '', 'unselected drafts are not submitted').toBe(true)
    s = setTab(setTab(s, 3), 1)
    expect(s.custom[1]?.startsWith('第2题') === true, 'navigation preserves unselected drafts').toBe(true)
    s = select(s, questions, CUSTOM_OPTION_ID).state
    expect(toAnswers(s, questions)[1]?.custom_text.startsWith('第2题') === true, 'retained drafts can be reselected').toBe(true)
    s = editCustom(s, '', questions)
    expect(!allAnswered(s, questions), 'an unanswered question blocks submission').toBe(true)
    expect(setTab(s, -1) === s, 'navigation respects the lower bound').toBe(true)
    expect(setTab(s, 4) === s, 'navigation respects the upper bound').toBe(true)
    const busy = { ...s, submitting: true }
    expect(setTab(busy, 0) === busy, 'submission blocks navigation').toBe(true)
    expect(editCustom(busy, '新值', questions) === busy, 'submission blocks editing').toBe(true)
  })

  it('combines fixed and custom choices without discarding custom drafts', () => {
    const questions = [q('q0', 'Features', true)]
    let s = select(start(questions), questions, 'q0_o0').state
    s = select(s, questions, 'q0_o1').state
    s = editCustom(s, '额外要求', questions)
    expect(s.picked[0]?.length === 3, 'multi-select accepts custom input alongside options').toBe(true)
    s = select(s, questions, CUSTOM_OPTION_ID).state
    expect(
      s.custom[0] === '额外要求' && toAnswers(s, questions)[0]?.custom_text === '',
      'deselecting custom input preserves its draft'
    ).toBe(true)
    s = select(s, questions, CUSTOM_OPTION_ID).state
    expect(toAnswers(s, questions)[0]?.custom_text === '额外要求', 'reselecting custom input restores its draft').toBe(true)
    s = editCustom(s, '', questions)
    expect(s.picked[0]?.length === 2 && allAnswered(s, questions), 'clearing custom input preserves fixed choices').toBe(true)
  })

  it('rejects disabled or unknown options and initializes new questions as unanswered', () => {
    const questions = [q('q0', 'Format', false, false)]
    const s = start(questions)
    expect(editCustom(s, 'text', questions) === s, 'disabled custom input cannot change state').toBe(true)
    expect(select(s, questions, CUSTOM_OPTION_ID).state === s, 'disabled custom options cannot be selected').toBe(true)
    expect(select(s, questions, 'unknown').state === s, 'unknown options cannot be selected').toBe(true)
    expect(!allAnswered(createQuestionState(0), []), 'empty question sets cannot be submitted').toBe(true)
    const grown = syncQuestionState(s, 2)
    expect(grown.custom[1] === '' && grown.picked[1]?.length === 0, 'new questions start unanswered').toBe(true)
  })
})

const ask = (callId: string, requestId: string): AgentChunk => ({
  type: 'step',
  content: '',
  meta: {
    kind: 'question',
    state: 'pending',
    call_id: callId,
    request_id: requestId,
    session_id: 'sess-1',
    questions: [q('q0', 'Format')]
  }
})
const outcome = (callId: string, state: string): AgentChunk => ({
  type: 'step',
  content: '',
  meta: {
    kind: 'question',
    state,
    call_id: callId,
    answers: [{ question_id: 'q0', labels: ['Format B'] }]
  }
})

function reduce(frames: AgentChunk[]): AgentMessage {
  let msg: AgentMessage = { role: 'assistant', content: '' }
  for (const f of frames) msg = applyChunk(msg, f)
  return msg
}

describe('question streaming merge', () => {
  it('merges an answered outcome into its ask while preserving questions and answers', () => {
    const parts = reduce([ask('call-1', 'req-1'), outcome('call-1', 'answered')])
      .parts!
    const steps = parts.filter((p) => p.kind === 'step')
    expect(
      steps.length === 1,
      `an outcome frame closes the ask in place instead of appending a card: ${steps.length} step parts`
    ).toBe(true)
    const meta = steps[0]!.kind === 'step' ? steps[0]!.step.meta : {}
    expect(meta.state === 'answered', 'the card now reads as answered').toBe(true)
    expect(
      Array.isArray(meta.questions) && meta.questions.length === 1,
      'and it still knows what was asked: the outcome frame carries no questions; losing them empties the summary'
    ).toBe(true)
    expect(
      meta.answers,
      'the answers arrive with it'
    ).toStrictEqual([{ question_id: 'q0', labels: ['Format B'] }])
  })

  it('closes only the ask matching a skipped outcome', () => {
    const parts = reduce([
      ask('call-1', 'req-1'),
      ask('call-2', 'req-2'),
      outcome('call-2', 'skipped')
    ]).parts!
    const steps = parts.filter((p) => p.kind === 'step')
    expect(
      steps.length === 2 &&
        (steps[0]!.kind === 'step' ? steps[0]!.step.meta.state : '') ===
          'pending' &&
        (steps[1]!.kind === 'step' ? steps[1]!.step.meta.state : '') === 'skipped',
      'an outcome only closes its own ask'
    ).toBe(true)
  })

  it('renders an orphan cancelled outcome when replay starts mid-ask', () => {
    const parts = reduce([outcome('call-9', 'cancelled')]).parts!
    expect(
      parts.filter((p) => p.kind === 'step').length === 1,
      'an orphan outcome still renders (a replay may start mid-ask)'
    ).toBe(true)
  })
})
