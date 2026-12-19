/**
 * Question state and streaming-merge regressions. Run `pnpm check:questions`.
 */
import { describe, expect, it } from 'vitest'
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

describe('question state interactions', () => {
  // Selection and navigation never submit implicitly.
  it('selects an answer without navigating or submitting', () => {
    const questions = [q('q0', 'Format')]
    const step = select(start(questions), questions, 'q0_o0')

    expect(step.state.tab === 0 && allAnswered(step.state, questions), 'selection stays on the current question').toBe(true)
    expect(!('submit' in step), 'selection does not submit').toBe(true)
  })

  it('replaces the previous choice in a single-select question', () => {
    const questions = [q('q0', 'Format')]
    const step = select(start(questions), questions, 'q0_o0')
    const replaced = select(step.state, questions, 'q0_o1').state

    expect(replaced.picked[0]?.join() === 'q0_o1', 'single-select replaces the previous choice').toBe(true)
  })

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
    s = editCustom(s, '  Parquet  ', questions)
    expect(s.custom[0] === '  Parquet  ', 'state retains the raw draft').toBe(true)
    expect(allAnswered(s, questions), 'nonempty custom input is selected').toBe(true)
    expect(toAnswers(s, questions)[0]?.custom_text === 'Parquet', 'submission trims surrounding whitespace').toBe(true)
    expect(answerLabels(s, questions, 0)[0] === '  Parquet  ', 'display labels retain the raw draft').toBe(true)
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
