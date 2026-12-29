import { createHash } from 'node:crypto'
import { expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import en from '~/lib/locales/en.json'
import type { SessionModeSelection } from '~/lib/sessionMode'

vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: en }) }))
vi.mock('~/lib/api', () => ({ api: { getWorkspaceFile: vi.fn() } }))
vi.mock('~/lib/workspaceFiles', () => ({ useWorkspaceProjectId: () => 'demo' }))
vi.mock('~/lib/download', () => ({ saveBlob: vi.fn() }))
vi.mock('~/assets/icons/task-done.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/chevron-down.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/jump.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/download.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/generating.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/arrow-down.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/task.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/context-interrupted.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/context-compact.svg?react', () => ({ default: () => null }))
vi.mock('~/components/messages/TurnProcess', () => ({ TurnProcess: () => null }))
vi.mock('~/assets/icons/search.svg?react', () => ({ default: () => null }))
vi.mock('~/components/messages/steps/ToolCallStepCard', () => ({ ToolCallStepCard: () => null }))

import { ExecutionModeSelector } from '~/components/common/ExecutionModeSelector'
import { CompactionStatus } from '~/components/messages/CompactionStatus'
import { api } from '~/lib/api'
import { readReceipt } from '~/components/messages/steps/SemanticDetail'
import { splitTurn } from '~/components/messages/turnSplit'
import { deliveryGroups, parseResult, previewRows } from '~/components/messages/steps/semanticResult'
import { DecisionCheckStepCard } from '~/components/messages/steps/DecisionCheckStepCard'
import { SemanticStepCard } from '~/components/messages/steps/SemanticStepCard'

const ready = {
  tool: 'select_materials', mode: 'filter', coverage: 'complete',
  ready: true, counts: { matched: 2, discovered: 3, not_matched: 1 },
  record_groups: { matched: ['A:1', 'B'] }, group_counts: { matched: 2 }, results: [],
}

it('allows original-ID export only with complete and consistent coverage', () => {
  expect(deliveryGroups(ready)).toEqual(ready.record_groups)
  expect(deliveryGroups({ ...ready, mode: 'classification', counts: { classified: 2, discovered: 2 } })).toEqual(ready.record_groups)
  for (const change of [
    { review_ids: { uncertain: ['B'] } }, { counts: { ...ready.counts, not_reviewed: 1 } },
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
    mode: 'decision', locked: false, available: true, saving: false,
    select: async () => {}, ready: async () => 'decision',
  }
  const render = (locked: boolean) => renderToStaticMarkup(
    <MemoryRouter><ExecutionModeSelector selection={{ ...selection, locked }} disabled={false} /></MemoryRouter>)
  expect(render(false)).toContain(en.decisionMode.decision)
  expect(render(false)).not.toMatch(/<button[^>]*disabled=""/)
  expect(render(true)).toMatch(/<button[^>]*disabled=""/)
  expect(render(true)).toContain(en.decisionMode.locked)
})

it('keeps the compaction divider quiet and distinguishes cancellation and memory failure', () => {
  const render = (meta: Record<string, unknown>) => renderToStaticMarkup(
    <CompactionStatus meta={{ before_tokens: 234916, after_tokens: 18832, source_lines: 3, ...meta }} />)
  expect(render({ strategy: 'llm_summary' })).toContain(en.context.status.completed)
  expect(render({ strategy: 'decision_selection' })).toContain(en.decisionMode.refined)
  expect(render({ strategy: 'decision_selection' })).not.toMatch(/234916|18832|tokens/)
  expect(render({ status: 'interrupted' })).toContain(en.context.status.cancelled)
  expect(render({ memory_status: 'failed', strategy: 'decision_selection' })).toContain(en.context.memoryFailed)
  expect(render({ status: 'blocked', trigger: 'manual' })).toContain(en.context.reason.manual_blocked)
})

it('folds checks without losing the final answer or adding actions to fallback notices', () => {
  const step = { kind: 'decision' as const, meta: { action: 'intervene', reason: 'outcome' } }
  const html = renderToStaticMarkup(<DecisionCheckStepCard step={step} />)
  expect(html).toContain('aria-expanded="false"')
  expect(html).toContain(en.decisionMode.verifyOutcome)
  const fallback = { ...step, meta: { action: 'degraded' } }
  expect(renderToStaticMarkup(<DecisionCheckStepCard step={fallback} />)).not.toContain('<button')
  const turn = splitTurn([{ kind: 'text', text: 'Done' }, { kind: 'step', step: fallback }], false)
  expect(turn.summary?.text).toBe('Done')
  expect(turn.processParts).toEqual([{ kind: 'step', step: fallback }])
})

it('shows readable JSONL evidence and keeps approval and failure states on the generic path', () => {
  const row = { id: 'r', path: 'tickets.jsonl', start_line: 1, end_line: 1, status: 'matched',
    snippet: JSON.stringify({ id: 'T01', note: 'Delayed' }) }
  const meta = { tool: 'semantic---select_materials', result: { ...ready, results: [row] } }
  const step = { kind: 'tool_call' as const, meta }
  const html = renderToStaticMarkup(<SemanticStepCard step={step} isLast />)
  expect(html).toContain('tickets.jsonl:1')
  expect(html).not.toContain('1–1')
  expect(html).toContain('T01')
  expect(html).toContain('Delayed')
  expect(html).toContain('text-msa-text-brand1')
  for (const change of [{ status: 'error' }, { status: 'skipped' }, { state: 'pending' }, { state: 'rejected' },
    { result: 'invalid' }, { tool: 'other---select_materials' }]) {
    expect(parseResult({ ...step, meta: { ...meta, ...change } })).toBeNull()
  }
  expect(parseResult({ ...step, meta: { ...meta, result: { ...ready, results: [{ ...row, snippet: null }] } } })).toBeNull()
  const history = { ...ready, mode: 'history', possible_overrides: [{ later_id: '2' }],
    results: [1, 2, 3, 4, 5].map(n => ({ ...row, id: String(n), start_line: n, end_line: n })) }
  expect(previewRows(history).map(r => r.id)).toEqual(['2', '5', '4'])
})

it('opens the default SDK receipt only when its original stdout matches the address', async () => {
  const results = [{ id: 'a:1', path: 'a', start_line: 1, end_line: 1, status: 'matched', snippet: '退款' }]
  const json = JSON.stringify({ results })
  const digest = createHash('sha256').update(json).digest('hex').slice(0, 16)
  const path = `.ms_agent/artifacts/select_materials/${digest}/combined-${digest}.txt`
  const content = `=== STDOUT ===\n${json}\n\n=== STDERR ===\n\n`
  const get = vi.mocked(api.getWorkspaceFile)
  const file = { project_id: 'demo', path, content, kind: 'text', size: content.length, updated_at: '' }
  get.mockResolvedValueOnce(file)
  expect(await readReceipt('demo', path)).toEqual(results)
  for (const invalid of [content.replace('退款', 'changed'), content.slice(0, -1) + 'error\n']) {
    get.mockResolvedValueOnce({ ...file, content: invalid })
    expect(await readReceipt('demo', path)).toBeNull()
  }
})

it.each(['blocked', 'failed', 'cancelled'])('keeps %s compaction visible after a fallback event', status => {
  const turn = splitTurn([
    { kind: 'text', text: 'Work in progress' },
    { kind: 'step', step: { kind: 'context_compaction', meta: { trigger: 'auto', status } } },
    { kind: 'step', step: { kind: 'decision', meta: { phase: 'context', action: 'degraded' } } },
  ], false)
  expect(turn.interrupted).toBe(true)
  expect(turn.loopDone).toBe(false)
  expect(turn.summary).toBeNull()
})
