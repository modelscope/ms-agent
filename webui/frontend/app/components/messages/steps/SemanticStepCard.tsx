import { DownloadOutlined } from '@ant-design/icons'
import { saveBlob } from '~/lib/download'
import { useT } from '~/lib/i18n'
import type { AgentStep, OnOpenFile, OnOpenStep } from '../types'
import { ToolCallStepCard } from './ToolCallStepCard'
import SearchIcon from '~/assets/icons/search.svg?react'

type Evidence = { id: string; path: string; start_line: number; end_line: number; snippet?: string; status: string; label?: string }
type Result = { record_groups?: Record<string, string[]>; tool: string; mode?: string; coverage: string; counts: Record<string, number>; results: Evidence[]; groups?: Record<string, string[]>; group_counts?: Record<string, number>; ready?: boolean }

// Return only an unambiguous, complete grouping. Partial/legacy responses
// still expose their qualified references and source details in the card.
export function deliveryGroups(result: Result): Record<string, string[]> | undefined {
  const { coverage, counts, mode, record_groups: groups, group_counts: totals } = result
  if (result.ready !== true || coverage !== 'complete' || (mode !== 'classification' && mode !== 'filter')
    || !groups || typeof groups !== 'object' || Array.isArray(groups) || !totals
    || counts.uncertain || counts.unprocessed || counts.not_reviewed) return
  const labels = Object.keys(groups)
  if (labels.length !== Object.keys(totals).length) return
  const ids = new Set<string>()
  for (const label of labels) {
    const values = groups[label]
    if (!Array.isArray(values) || values.length !== totals[label]) return
    for (const value of values) {
      if (typeof value !== 'string' || !value.trim() || ids.has(value)) return
      ids.add(value)
    }
  }
  if (!ids.size || ids.size !== (mode === 'classification' ? counts.classified : counts.matched)
    || ids.size + (counts.not_matched ?? 0) !== counts.discovered) return
  return groups
}

function parseResult(value: unknown): Result | null {
  try {
    const data = typeof value === 'string' ? JSON.parse(value) : value
    if (!data || !['semantic_find', 'select_materials'].includes(data.tool)
      || !data.counts || typeof data.counts !== 'object' || !Array.isArray(data.results)
      || ![data.counts, data.group_counts ?? {}].every(counts => Object.values(counts).every(
        n => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0))) return null
    return { ...data, results: data.results.filter((r: Evidence) => typeof r?.path === 'string'
      && typeof r.id === 'string' && Number.isInteger(r.start_line) && Number.isInteger(r.end_line)
      && (r.label == null || typeof r.label === 'string') && (r.snippet == null || typeof r.snippet === 'string')) }
  } catch { return null }
}

/** Evidence remains visible after the answer; raw arguments stay in details. */
export function SemanticStepCard({ step, onOpenStep, onOpenFile }: {
  step: AgentStep; onOpenStep?: OnOpenStep; onOpenFile?: OnOpenFile
}) {
  const { t } = useT()
  const running = step.meta.status === 'running'
  const result = parseResult(step.meta.result)
  const find = String(step.meta.tool ?? '').endsWith('semantic_find')
  if (!running && !result) return <ToolCallStepCard step={step} onOpenStep={onOpenStep} />
  const counts = result?.counts ?? {}
  const processed = (counts.classified ?? 0) + (counts.matched ?? 0) + (counts.uncertain ?? 0) + (counts.not_matched ?? 0)
  const history = result?.mode === 'history'
  const download = result && !running ? deliveryGroups(result) : undefined
  const groups = result?.group_counts ?? Object.fromEntries(Object.entries(result?.groups ?? {})
    .filter(([label, ids]) => Array.isArray(ids) && (result?.mode === 'classification'
      || !['uncertain', 'unprocessed', 'not_matched'].includes(label)))
    .map(([label, ids]) => [label, ids.length]))
  return <section aria-busy={running} className="w-full max-w-2xl overflow-hidden rounded-xl border border-msa-line-1 bg-msa-fill-1">
    <div className="flex items-center gap-2 px-4 py-3 text-sm font-medium text-msa-text-1">
      <SearchIcon className="h-4 w-4 shrink-0 text-msa-primary" />
      <span>{find ? t.decisionMode.semanticFind : t.decisionMode.selectMaterials}</span>
      <span className="ml-auto text-xs font-normal text-msa-text-3">
        {running ? t.decisionMode.searching : (history ? t.decisionMode.historyReviewed : t.decisionMode.reviewed)
          .replace('{done}', String(processed)).replace('{total}', String(counts.discovered ?? counts.candidates ?? 0))}
      </span>
    </div>
    {!find && Object.keys(groups).length > 0 && <div className="flex flex-wrap gap-2 px-4 pb-3">
      {Object.entries(groups).map(([label, count]) => <span key={label} className="rounded-md bg-msa-fill-2 px-2 py-1 text-xs text-msa-text-2">
        {result?.mode === 'filter' && label === 'matched' ? t.decisionMode.matched : label} <span className="ml-1 font-medium text-msa-text-1">{count}</span>
      </span>)}
    </div>}
    {download && <div className="flex flex-wrap items-center gap-2 px-4 pb-3 text-xs text-msa-text-2">
      <span className="min-w-32 flex-1">{t.decisionMode.readyDescription}</span>
      <button type="button" className="inline-flex items-center gap-1.5 rounded-lg border border-solid border-msa-line-1 bg-msa-bg-1 px-2.5 py-1.5 text-msa-text-brand1 hover:bg-msa-fill-2"
        onClick={() => saveBlob(new Blob([JSON.stringify(download, null, 2)], { type: 'application/json' }), 'record-groups.json')}>
        <DownloadOutlined aria-hidden />{t.decisionMode.exportIds}
      </button>
    </div>}
    {!download && result?.mode === 'classification' && result.ready && <p className="px-4 pb-2 text-xs text-msa-text-2">{t.decisionMode.classificationReady}</p>}
    {history && <p className="px-4 pb-2 text-xs text-msa-text-2">{t.decisionMode.historyEvidence
      .replace('{records}', String(counts.evidence_selected ?? 0))
      .replace('{pairs}', String(counts.relationship_candidates ?? 0))}</p>}
    {result?.coverage === 'partial' && <p className="px-4 pb-2 text-xs text-msa-text-2">{t.decisionMode.partialResults}</p>}
    {result?.results.slice(0, 3).map(row => <button key={row.id} type="button"
      onClick={() => onOpenFile?.(row.path)} disabled={!onOpenFile}
      className="block w-full border-0 border-t border-solid border-msa-line-1 bg-transparent px-4 py-3 text-left hover:bg-msa-fill-2 disabled:cursor-default">
      <span className="block break-all font-mono text-xs text-msa-text-1">{row.path}:{row.start_line}–{row.end_line}</span>
      {row.label && <span className="mt-1 inline-block rounded bg-msa-fill-2 px-1.5 py-0.5 text-xs text-msa-text-2">{row.label}</span>}
      {row.status === 'uncertain' && <span className="text-xs text-msa-text-3">{t.decisionMode.needsReview}</span>}
      {row.status === 'unprocessed' && <span className="text-xs text-msa-text-3">{t.decisionMode.notProcessed}</span>}
      <span className="mt-1 line-clamp-2 whitespace-pre-wrap text-xs leading-5 text-msa-text-3">{row.snippet}</span>
    </button>)}
    {!running && <div className="flex flex-wrap items-center gap-3 border-t border-msa-line-1 px-4 py-2 text-xs text-msa-text-3">
      <span>{t.decisionMode.needsReview} {counts.uncertain ?? 0}</span>
      <span>{t.decisionMode.notProcessed} {(counts.unprocessed ?? 0) + (counts.not_reviewed ?? 0)}</span>
      <button type="button" onClick={() => onOpenStep?.(step)} className="ml-auto border-0 bg-transparent text-msa-primary">{t.decisionMode.resultDetails}</button>
    </div>}
  </section>
}
