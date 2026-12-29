import { Tooltip } from 'antd'
import { saveBlob } from '~/lib/download'
import { useT } from '~/lib/i18n'
import type { AgentStep, OnOpenFile, OnOpenStep } from '../types'
import { ToolCallStepCard } from './ToolCallStepCard'
import { DecisionAccordion } from './DecisionAccordion'
import { deliveryGroups, parseResult, pending, previewRows, readableSnippet, semanticArgs, type Evidence } from './semanticResult'
import SearchIcon from '~/assets/icons/search.svg?react'
import SpinnerIcon from '~/assets/icons/generating.svg?react'
import DownloadIcon from '~/assets/icons/download.svg?react'
import JumpIcon from '~/assets/icons/jump.svg?react'

export function EvidenceRow({ row, onOpenFile, preview }: { row: Evidence; onOpenFile?: OnOpenFile; preview?: boolean }) {
  const { t: { decisionMode: d } } = useT()
  const { id, text } = readableSnippet(row.snippet)
  const status = row.status === 'uncertain' ? d.needsReview : pending(row.status) ? d.notProcessed
    : row.label ?? (row.status === 'not_matched' ? d.notMatched : d.matched)
  return <button type="button" disabled={!onOpenFile} onClick={() => onOpenFile?.(row.path)}
    className="group flex w-full min-w-0 items-center gap-2 border-0 border-t border-msa-line-1 bg-transparent px-3 py-2 text-left text-xs enabled:cursor-pointer enabled:hover:bg-msa-fill-2">
    <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">
      <span className="flex flex-wrap items-center gap-1.5 text-msa-text-2">
        {id && <code className="rounded bg-msa-fill-2 px-1.5 py-0.5">{id}</code>}
        <span className="font-mono">{row.path}:{row.start_line}{row.end_line !== row.start_line && `–${row.end_line}`}</span>
        {(!preview || row.label || row.status !== 'matched') && <span className="rounded bg-msa-fill-2 px-1.5 py-0.5">{status}</span>}
      </span>
      {text && <span className={`mt-1 whitespace-pre-wrap leading-5 text-msa-text-2 ${preview ? 'line-clamp-2' : 'block'}`}>{text}</span>}
    </span>
    {onOpenFile && <JumpIcon aria-hidden className="size-4 shrink-0 text-msa-text-3 transition-opacity pointer-fine:opacity-0 group-hover:opacity-100 group-focus-visible:opacity-100" />}
  </button>
}

export function SemanticStepCard({ step, onOpenStep, onOpenFile, isLast }: {
  step: AgentStep; onOpenStep?: OnOpenStep; onOpenFile?: OnOpenFile; isLast?: boolean
}) {
  const { t: { decisionMode: d } } = useT()
  const running = step.meta.status === 'running'
  const result = parseResult(step)
  if (!running && !result) return <ToolCallStepCard step={step} onOpenStep={onOpenStep} isLast={isLast} />
  const args = semanticArgs(step)
  const history = args.history || result?.mode === 'history'
  const title = args.find ? d.semanticFind : history ? d.history : d.selectMaterials
  const target = args.find ? d.queryTitle.replace('{query}', args.query) : args.source
  const counts = result?.counts ?? {}
  const total = counts.discovered ?? counts.candidates ?? 0
  const done = (counts.classified ?? 0) + (counts.matched ?? 0) + (counts.not_matched ?? 0)
  const partial = result?.coverage === 'partial' || !!(counts.uncertain || counts.unprocessed || counts.not_reviewed)
  const download = result && !partial ? deliveryGroups(result) : undefined
  const groups = history || args.find ? [] : Object.entries(result?.group_counts ?? Object.fromEntries(
    Object.entries(result?.groups ?? {}).filter(([, ids]) => Array.isArray(ids)).map(([key, ids]) => [key, ids.length])))
  const summary = running ? (args.find ? d.locating : d.searching)
    : (partial ? d.incomplete : result?.mode === 'history' ? d.historyEvidence
      : result?.mode === 'classification' || result?.results.some(row => row.label)
        ? groups.length ? d.classificationReady : d.recordCount
        : d.matches)
      .replace('{total}', String(total)).replace('{done}', String(done)).replace('{matched}', String(counts.matched ?? 0))
      .replace('{groups}', String(groups.length)).replace('{pairs}', String(result?.possible_overrides?.length ?? 0))
  const rows = result ? previewRows(result) : []
  const more = (result?.artifact_path && !args.find ? total : result?.results.length ?? 0) - rows.length
  const all = !result?.artifact_path && result?.results.length === total
  return <DecisionAccordion busy={running} isLast={isLast} header={<>
    {running ? <SpinnerIcon aria-hidden className="size-4 shrink-0 motion-safe:animate-spin text-msa-text-brand1" />
      : <SearchIcon aria-hidden className="size-4 shrink-0 text-msa-text-brand1" />}
    <span className="min-w-0 flex-1" title={target}>{title} <span className="inline-block max-w-full truncate align-bottom text-msa-text-2">{target}</span></span>
    <span className={`max-w-[46%] text-right text-xs tabular-nums ${partial ? 'text-msa-deco-orange' : 'text-msa-text-3'}`}>{summary}</span>
  </>}>
    {running ? <p className="break-words border-t border-msa-line-1 px-3 py-2 text-xs text-msa-text-2">{args.query}</p> : <>
      {partial ? <p className="bg-msa-fill-warning px-3 py-2 text-xs text-msa-text-2">{d.partialResults}</p>
        : groups.length > 0 && <div className="flex flex-wrap items-center gap-2 border-t border-msa-line-1 px-3 py-2 text-xs">
          {groups.map(([label, count]) => <span key={label} className="max-w-full break-words rounded-md bg-msa-fill-2 px-2 py-1 text-msa-text-2">
            {label === 'matched' ? d.matched : label === 'not_matched' ? d.notMatched : label} {count}
          </span>)}
          {download && <Tooltip title={d.readyDescription} trigger={['hover', 'focus']}>
            <button type="button" className="ml-auto inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-msa-line-2 bg-msa-bg-1 px-2.5 py-1.5 text-msa-text-brand1 dark:text-msa-text-brand2 hover:bg-msa-fill-2"
              onClick={() => saveBlob(new Blob([JSON.stringify(download, null, 2)], { type: 'application/json' }), 'record-groups.json')}>
              <DownloadIcon aria-hidden className="size-3.5" />{d.exportIds}
            </button>
          </Tooltip>}
        </div>}
      {rows.map(row => <EvidenceRow key={row.id} row={row} onOpenFile={onOpenFile} preview />)}
      {onOpenStep && <div className="flex flex-wrap items-center gap-2 border-t border-msa-line-1 py-2 pl-3 pr-11 text-xs text-msa-text-3">
        {more > 0 && d.folded.replace('{n}', String(more))}
        <button type="button" onClick={() => onOpenStep(step)} className="ml-auto cursor-pointer border-0 bg-transparent text-msa-text-brand1 dark:text-msa-text-brand2 hover:underline">
          {all && total ? d.viewAll.replace('{n}', String(total)) : d.resultDetails} <span aria-hidden>›</span>
        </button>
      </div>}
    </>}
  </DecisionAccordion>
}
