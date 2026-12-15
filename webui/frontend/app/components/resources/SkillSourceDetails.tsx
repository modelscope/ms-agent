import { useT } from '~/lib/i18n'
import type { SkillSource } from '~/lib/types'

export function SkillSourceDetails({ source }: { source: SkillSource }) {
  const { t } = useT()
  const s = t.skillManagement
  return (
    <details className="mt-5 text-xs text-msa-text-3">
      <summary className="cursor-pointer py-2">{s.sourceDetails}</summary>
      <dl className="mt-2 grid grid-cols-[5rem_minmax(0,1fr)] gap-x-3 gap-y-2">
        <dt>{s.source}</dt>
        <dd className="break-all text-msa-text-2">
          <a href={source.url} target="_blank" rel="noreferrer">
            {source.repository}
          </a>
        </dd>
        <dt>{s.directory}</dt>
        <dd className="break-all text-msa-text-2">{source.subdir || '/'}</dd>
        <dt>{source.selector_kind === 'branch' ? s.branch : s.fixedVersion}</dt>
        <dd className="break-all text-msa-text-2">{source.ref}</dd>
        <dt>{s.commit}</dt>
        <dd className="break-all font-mono text-msa-text-2">
          {source.revision.slice(0, 12)}
        </dd>
      </dl>
    </details>
  )
}
