import { useState, type ReactNode } from 'react'
import { useT } from '~/lib/i18n'
import type { SkillSource } from '~/lib/types'
import { AnimatedHeight } from '~/components/common/AnimatedHeight'
import ArrowDownIcon from '~/assets/icons/arrow-down.svg?react'
import LinkIcon from '~/assets/icons/link.svg?react'

export function SkillSourceDetails({ source, variant = 'disclosure', children }: {
  source: SkillSource
  variant?: 'disclosure' | 'inline'
  children?: ReactNode
}) {
  const { t } = useT()
  const s = t.skillManagement
  const [expanded, setExpanded] = useState(false)
  const details = (
    <dl className={`${variant === 'inline' ? 'm-0' : 'mt-1'} grid grid-cols-[4.5rem_minmax(0,1fr)] gap-x-3 gap-y-3 rounded-lg bg-msa-fill-2 p-4 text-xs leading-5 text-msa-text-3`}>
      {children}
      <dt>{variant === 'inline' ? s.sourceLink : s.source}</dt>
      <dd className="m-0 min-w-0 break-all text-msa-text-2">
        <a
          href={source.url}
          target="_blank"
          rel="noreferrer"
          className="inline-flex max-w-full items-start gap-1.5 text-msa-text-brand1! underline! decoration-msa-text-brand1/40! underline-offset-2 transition-colors hover:text-msa-text-brand2! hover:decoration-current!"
        >
          <LinkIcon aria-hidden="true" className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span className="min-w-0 break-all">
            {source.url}
          </span>
        </a>
      </dd>
      <dt>{s.directory}</dt>
      <dd className="m-0 min-w-0 break-all font-mono text-msa-text-2">{source.subdir || '/'}</dd>
      <dt>{source.selector_kind === 'branch' ? s.branch : s.fixedVersion}</dt>
      <dd className="m-0 min-w-0 break-all font-mono text-msa-text-2">{source.ref}</dd>
      <dt>{s.commit}</dt>
      <dd className="m-0 min-w-0 break-all font-mono text-msa-text-2">
        {source.revision.slice(0, 12)}
      </dd>
    </dl>
  )
  if (variant === 'inline') return details
  return (
    <div className="mt-3 text-xs">
      <button
        type="button"
        aria-expanded={expanded}
        onClick={() => setExpanded(value => !value)}
        className="flex cursor-pointer items-center gap-1.5 rounded-md border-none bg-transparent px-0 py-2 text-left text-xs font-medium text-msa-text-2"
      >
        <span>{s.sourceDetails}</span>
        <ArrowDownIcon
          aria-hidden="true"
          className={`h-3.5 w-3.5 shrink-0 text-msa-text-3 transition-transform duration-200 ease-[cubic-bezier(.2,0,0,1)] motion-reduce:transition-none ${expanded ? 'rotate-180' : ''}`}
        />
      </button>
      <AnimatedHeight open={expanded}>
        {details}
      </AnimatedHeight>
    </div>
  )
}
