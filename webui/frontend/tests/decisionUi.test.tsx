import { expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import en from '~/lib/locales/en.json'
import type { SessionModeSelection } from '~/lib/sessionMode'

vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: en }) }))
vi.mock('~/lib/download', () => ({ saveBlob: vi.fn() }))
vi.mock('~/assets/icons/task.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/context-interrupted.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/context-compact.svg?react', () => ({ default: () => null }))
vi.mock('~/components/messages/TurnProcess', () => ({ TurnProcess: () => null }))
vi.mock('~/assets/icons/search.svg?react', () => ({ default: () => null }))
vi.mock('~/components/messages/steps/ToolCallStepCard', () => ({ ToolCallStepCard: () => null }))

import { ExecutionModeSelector } from '~/components/common/ExecutionModeSelector'
import { CompactionStatus } from '~/components/messages/CompactionStatus'
import { deliveryGroups, SemanticStepCard } from '~/components/messages/steps/SemanticStepCard'

const ready = {
  tool: 'select_materials', mode: 'filter', coverage: 'complete',
  ready: true, counts: { matched: 2, discovered: 3, not_matched: 1 },
  record_groups: { matched: ['A:1', 'B'] }, group_counts: { matched: 2 }, results: [],
}

it('allows original-ID export only with complete and consistent coverage', () => {
  expect(deliveryGroups(ready)).toEqual(ready.record_groups)
  expect(deliveryGroups({ ...ready, mode: 'classification', counts: { classified: 2, discovered: 2 } })).toEqual(ready.record_groups)
  for (const change of [
    { coverage: 'partial' }, { mode: 'history' }, { ready: false }, { record_groups: undefined },
    { record_groups: { matched: ['A:1', 'A:1'] } }, { record_groups: { matched: ['A', ' '] } },
    { group_counts: { matched: 3 } }, { counts: { ...ready.counts, unprocessed: 1 } },
    { counts: { ...ready.counts, uncertain: 1 } }, { counts: { ...ready.counts, discovered: 4 } }
  ]) expect(deliveryGroups({ ...ready, ...change })).toBeUndefined()
})

it('keeps uncertain, partial and running material results out of the download control', () => {
  const render = (result: unknown, status: string) => renderToStaticMarkup(
    <SemanticStepCard step={{ kind: 'tool_call', meta: { tool: 'semantic---select_materials', status, result } }} />)
  expect(render(JSON.stringify(ready), 'completed')).toContain(en.decisionMode.exportIds)
  expect(render(ready, 'running')).not.toContain(en.decisionMode.exportIds)
  expect(render({ ...ready, coverage: 'partial' }, 'completed')).toContain(en.decisionMode.partialResults)
  expect(render({ ...ready, ready: false }, 'completed')).not.toContain(en.decisionMode.exportIds)
  expect(render({ ...ready, counts: { matched: {} } }, 'completed')).toBe('')
})

it('locks existing chats and keeps manual selection on a fresh chat', () => {
  const selection: SessionModeSelection = {
    mode: 'decision', locked: false, available: true, saving: false, routedModel: null, routedModelId: null,
    select: async () => {}, ready: async () => 'decision',
  }
  const render = (locked: boolean) => renderToStaticMarkup(
    <MemoryRouter><ExecutionModeSelector selection={{ ...selection, locked }} disabled={false} /></MemoryRouter>)
  expect(render(false)).toContain(en.decisionMode.decision)
  expect(render(false)).not.toMatch(/<button[^>]*disabled=""/)
  expect(render(true)).toMatch(/<button[^>]*disabled=""/)
  expect(render(true)).toContain(en.decisionMode.locked)
})

it('distinguishes summaries with original lines from plain summaries', () => {
  const render = (lines?: number) => renderToStaticMarkup(
    <CompactionStatus meta={{ strategy: 'llm_summary', source_lines: lines }} />)
  expect(render(3)).toContain(en.decisionMode.summaryWithSources.replace('{count}', '3'))
  expect(render()).toContain(en.decisionMode.goalSummary)
  expect(render(-1)).toContain(en.decisionMode.goalSummary)
})
