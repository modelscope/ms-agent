import { WarningOutlined } from '@ant-design/icons'
import CheckIcon from '~/assets/icons/task-done.svg?react'
import { useT } from '~/lib/i18n'
import type { AgentStep } from '../types'
import { DecisionAccordion } from './DecisionAccordion'

export function DecisionCheckStepCard({ step: { meta }, isLast }: { step: AgentStep; isLast?: boolean }) {
  const { t: { decisionMode: d } } = useT()
  const degraded = meta.action === 'degraded'
  const reason = String(meta.reason)
  const detail = new Map([
    ['outcome', d.verifyOutcome], ['complete', d.verifyComplete], ['stale', d.verifyStale],
    ['repeat', d.verifyRepeat], ['blocker', d.verifyBlocker], ['violation', d.verifyCondition],
  ]).get(reason)
  const finish = meta.phase === 'finish' || ['outcome', 'complete', 'stale'].includes(reason)
  return <DecisionAccordion isLast={isLast} header={<>
    {degraded ? <WarningOutlined aria-hidden className="text-msa-deco-orange" />
      : <CheckIcon aria-hidden className="size-4 shrink-0 text-msa-text-2" />}
    <span className="shrink-0">{d.check}</span>
    <span className="text-xs text-msa-text-3">{degraded ? d.degraded : finish ? d.finishCheck : d.processCheck}</span>
  </>}>
    {!degraded && detail && <div className="border-t border-msa-line-1 px-3 py-2 text-sm text-msa-text-2">{detail}</div>}
  </DecisionAccordion>
}
