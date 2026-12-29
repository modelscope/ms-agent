import { useEffect, useState } from 'react'
import { api } from '~/lib/api'
import { useT } from '~/lib/i18n'
import { useWorkspaceProjectId } from '~/lib/workspaceFiles'
import type { AgentStep, OnOpenFile } from '../types'
import { EvidenceRow } from './SemanticStepCard'
import { pending, semanticArgs, validRows, type Evidence, type Result } from './semanticResult'

// The SDK bounds the inline tool output. Only follow its two known receipt
// formats, through the workspace API. A receipt never enables ID export.
export async function readReceipt(project: string, path: string) {
  const json = /^\.ms_agent\/artifacts\/semantic\/([a-f0-9]{64})\.json$/.exec(path)
  const legacy = /^\.ms_agent\/artifacts\/(?:select_materials|semantic_find)\/([a-f0-9]{16})\/combined-\1\.txt$/.exec(path)
  if (!json && !legacy) return null
  const file = await api.getWorkspaceFile(project, path, { silent: true })
  if (!file.content) return null
  let body = file.content
  if (json) {
    if (file.version !== json[1]) return null
  } else if (legacy) {
    // ArtifactManager hashes stdout before wrapping it. The empty stderr
    // stream has its own trailing newline (and Windows writes CRLF).
    const header = '=== STDOUT ===\n'
    const footer = '\n\n=== STDERR ===\n\n'
    body = body.replaceAll('\r\n', '\n')
    if (!body.startsWith(header) || !body.endsWith(footer)) return null
    body = body.slice(header.length, -footer.length)
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(body))
    const prefix = Array.from(new Uint8Array(digest, 0, 8), b => b.toString(16).padStart(2, '0')).join('')
    if (prefix !== legacy[1]) return null
  }
  const rows = JSON.parse(body)?.results
  return validRows(rows) ? rows : null
}

export function SemanticDetail({ step, result, onOpenFile }: {
  step: AgentStep; result: Result; onOpenFile?: OnOpenFile
}) {
  const { t: { decisionMode: d } } = useT()
  const project = useWorkspaceProjectId()
  const path = result.artifact_path
  const [filter, setFilter] = useState('')
  const [receipt, setReceipt] = useState<Evidence[] | null>()
  useEffect(() => {
    let active = true
    setFilter('')
    setReceipt(undefined)
    if (project && path) {
      void readReceipt(project, path).catch(() => null).then(rows => { if (active) setReceipt(rows) })
    }
    return () => { active = false }
  }, [project, path, step])

  const { source, query } = semanticArgs(step)
  const rows = receipt ?? result.results
  const group = (row: Evidence) => pending(row.status) ? (row.status === 'uncertain' ? d.needsReview : d.notProcessed)
    : row.label || (row.status === 'not_matched' ? d.notMatched : d.matched)
  const tabs = new Map<string, number>()
  for (const row of rows) tabs.set(group(row), (tabs.get(group(row)) ?? 0) + 1)
  const shown = rows.filter(row => !filter || filter === group(row))
  return <>
    <div className="space-y-1 text-sm text-msa-text-1 [overflow-wrap:anywhere]">
      <p><span className="mr-2 text-msa-text-3">{d.scope}</span>{source}</p>
      <p><span className="mr-2 text-msa-text-3">{d.instruction}</span>{query}</p>
    </div>
    {path && !receipt && <p role="status" className="text-xs text-msa-text-3">
      {project && receipt === undefined ? d.loadingRecords : d.previewOnly}
    </p>}
    <div className="flex flex-wrap gap-1.5">
      {Array.from(new Map([['', rows.length], ...tabs])).map(([label, count]) =>
        <button type="button" key={label} aria-pressed={filter === label} onClick={() => setFilter(label)}
          className={`max-w-full cursor-pointer rounded-lg border-0 px-2 py-1 text-xs [overflow-wrap:anywhere] ${filter === label
            ? 'bg-msa-fill-4 text-msa-text-brand1 dark:text-msa-text-brand2' : 'bg-msa-fill-1 text-msa-text-2 hover:bg-msa-fill-2'}`}>
          {label || d.all} {count}
        </button>)}
    </div>
    <div>{shown.map(row => <EvidenceRow key={row.id} row={row} onOpenFile={onOpenFile} />)}</div>
    <details className="text-xs text-msa-text-2">
      <summary className="cursor-pointer">{d.rawResult}</summary>
      <pre className="mt-2 whitespace-pre-wrap rounded-lg bg-msa-fill-1 p-3 [overflow-wrap:anywhere]">{JSON.stringify(result, null, 2)}</pre>
    </details>
  </>
}
