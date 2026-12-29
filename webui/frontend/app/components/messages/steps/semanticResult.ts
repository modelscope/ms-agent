import type { AgentStep } from '../types'

export type Evidence = { id: string; path: string; start_line: number; end_line: number; snippet?: string; status: string; label?: string }
export type Result = {
  artifact_path?: string
  possible_overrides?: { later_id: string }[]
  review_ids?: Record<string, string[]>
  record_groups?: Record<string, string[]>
  tool: string
  mode?: string
  coverage: string
  counts: Record<string, number>
  results: Evidence[]
  groups?: Record<string, string[]>
  group_counts?: Record<string, number>
  ready?: boolean
}

// Return only an unambiguous, complete grouping. Partial/legacy responses
// still expose their qualified references and source details in the card.
export function deliveryGroups(result: Result): Record<string, string[]> | undefined {
  const { coverage, counts, mode, record_groups: groups, group_counts: totals } = result
  if (result.ready !== true || coverage !== 'complete' || (mode !== 'classification' && mode !== 'filter')
    || result.tool !== 'select_materials' || result.results.some(row => pending(row.status))
    || !groups || typeof groups !== 'object' || Array.isArray(groups) || !totals
    || counts.uncertain || counts.unprocessed || counts.not_reviewed) return
  if (result.review_ids && (!object(result.review_ids)
    || Object.values(result.review_ids).some(ids => !Array.isArray(ids) || ids.length))) return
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

export function semanticTool({ kind, meta }: AgentStep) {
  if (kind !== 'tool_call' || ['pending', 'rejected', 'cancelled'].includes(String(meta.state))
    || ['error', 'skipped'].includes(String(meta.status))) return
  return /^(?:semantic---)?(semantic_find|select_materials)$/.exec(String(meta.tool ?? meta.name ?? ''))?.[1]
}

export function pending(status: string) {
  return ['uncertain', 'unprocessed', 'not_reviewed'].includes(status)
}

function object(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
}

function numeric(values: unknown) {
  return object(values) && Object.values(values).every(n => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0)
}

export function validRows(rows: unknown): rows is Evidence[] {
  return Array.isArray(rows) && rows.every(r => r && typeof r.path === 'string' && r.path
    && typeof r.id === 'string' && typeof r.status === 'string'
    && Number.isSafeInteger(r.start_line) && Number.isSafeInteger(r.end_line)
    && r.start_line > 0 && r.end_line >= r.start_line
    && (r.label == null || typeof r.label === 'string') && (r.snippet === undefined || typeof r.snippet === 'string'))
}

export function parseResult(step: AgentStep): Result | null {
  const tool = semanticTool(step)
  if (!tool || step.meta.status === 'running') return null
  try {
    const value = step.meta.result
    const data = typeof value === 'string' ? JSON.parse(value) : value
    if (!object(data) || data.tool !== tool || !numeric(data.counts) || !numeric(data.group_counts ?? {})
      || (data.artifact_path != null && typeof data.artifact_path !== 'string')
      || !validRows(data.results) || (data.coverage !== 'complete' && data.coverage !== 'partial')
      || (data.groups != null && (!object(data.groups) || !Object.values(data.groups).every(Array.isArray)))
      || (data.possible_overrides != null && (!Array.isArray(data.possible_overrides)
        || data.possible_overrides.some(pair => typeof pair?.later_id !== 'string')))) return null
    return data as Result
  } catch { return null }
}

export function semanticArgs(step: AgentStep) {
  let args = step.meta.arguments
  if (typeof args === 'string') {
    try { args = JSON.parse(args) } catch { args = null }
  }
  const fields = object(args) ? args : {}
  const find = semanticTool(step) === 'semantic_find'
  return {
    find, history: fields.format === 'history',
    source: String((find ? fields.path : fields.source) ?? '.'),
    query: String((find ? fields.query : fields.instruction) ?? ''),
  }
}

export function previewRows(result: Result) {
  if (result.mode !== 'history') return result.results.slice(0, 3)
  const changed = new Set(result.possible_overrides?.map(pair => pair.later_id))
  return [...result.results].sort((a, b) =>
    Number(changed.has(b.id)) - Number(changed.has(a.id)) || b.start_line - a.start_line).slice(0, 3)
}

export function readableSnippet(snippet = '') {
  if (snippet.trimStart().startsWith('{') && !snippet.includes('\n')) {
    try {
      const obj = JSON.parse(snippet)
      if (typeof obj.id === 'string' || typeof obj.id === 'number') {
        const text = [obj.note, obj.text, obj.content, obj.message, obj.channel].find(v => typeof v === 'string' && v)
        return { id: String(obj.id), text: text ?? snippet }
      }
    } catch { /* A truncated preview is still useful verbatim. */ }
  }
  return { text: snippet }
}
