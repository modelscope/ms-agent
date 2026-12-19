import { App, Button, Spin } from 'antd'
import { MsaButton } from '~/components/common/MsaButton'
import { EmptyState } from '~/components/common/EmptyState'
import { DeferredSkeleton } from '~/components/common/DeferredSkeleton'
import { useCallback, useEffect, useRef, useState } from 'react'
import { AnimatedHeight } from '~/components/common/AnimatedHeight'
import AddIcon from '~/assets/icons/add.svg?react'
import PlusMinusIcon from '~/assets/icons/plus-minus.svg?react'
import MinusIcon from '~/assets/icons/minus.svg?react'
import ArrowDownIcon from '~/assets/icons/arrow-down.svg?react'
import { api } from '~/lib/api'
import { useT } from '~/lib/i18n'
import {
  isCancelled,
  SkillOperationError,
  skillErrorText,
  useSkillOperation
} from '~/lib/skillManagement'
import type { Skill, SkillDiff, SkillPlan, SkillPlanItem } from '~/lib/types'
import { SkillSourceDetails } from './SkillSourceDetails'

export function SkillUpdatePanel({
  skill,
  kind,
  initialPlan,
  onRelink,
  onApplied,
  onCancel
}: {
  skill: Skill
  kind: 'update' | 'restore' | 'link'
  initialPlan?: SkillPlan | null
  onRelink?: () => void
  onApplied: () => void
  onCancel: () => void
}) {
  const { t } = useT()
  const s = t.skillManagement
  const { message } = App.useApp()
  const operation = useSkillOperation()
  const [plan, setPlan] = useState<SkillPlan | null>(null)
  const [selected, setSelected] = useState('')
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set())
  const [ready, setReady] = useState<Set<string>>(new Set())
  const [loading, setLoading] = useState(true)
  const [applying, setApplying] = useState(false)
  const [error, setError] = useState('')
  const cards = useRef(new Map<string, HTMLDivElement>())
  const scrollTarget = useRef('')
  const onReady = useCallback((planId: string, path: string) => {
    setReady(current => new Set(current).add(`${planId}:${path}`))
  }, [])

  async function prepare() {
    setLoading(true)
    setError('')
    setPlan(null)
    setReady(new Set())
    scrollTarget.current = ''
    try {
      if (kind === 'link' && !initialPlan) return
      const next =
        kind === 'link'
          ? initialPlan!
          : await operation.run(() => api.prepareSkillUpdate(skill.id, kind))
      setPlan(next)
      const files = next.items[0]?.changes ?? []
      const first = files.find((f) => !f.binary)?.path ?? files[0]?.path ?? ''
      setSelected(first)
      setCollapsed(new Set())
    } catch (e) {
      if (!isCancelled(e)) setError(skillErrorText(e, s))
    } finally {
      setLoading(false)
    }
  }
  useEffect(() => {
    prepare()
  }, [skill.id, kind, initialPlan?.id])

  useEffect(() => {
    const target = scrollTarget.current
    if (!target) return
    cards.current.get(target)?.scrollIntoView({
      block: 'start',
      behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'
    })
    scrollTarget.current = ''
  }, [selected, collapsed])

  function selectFile(path: string) {
    scrollTarget.current = path
    setSelected(path)
    setCollapsed(current => {
      const next = new Set(current)
      next.delete(path)
      return next
    })
  }

  function toggleFile(path: string) {
    setCollapsed(current => {
      const next = new Set(current)
      if (next.has(path)) next.delete(path)
      else next.add(path)
      return next
    })
  }

  async function apply() {
    if (!plan || applying) return
    setApplying(true)
    setError('')
    try {
      const results = await operation.run(() =>
        api.applySkillPlan(
          plan.id,
          crypto.randomUUID(),
          plan.items[0].local_status === 'clean' ? 'abort' : 'replace'
        )
      )
      const failed = results.find((r) => r.status === 'failed')
      if (failed)
        throw new SkillOperationError(
          failed.error ?? { code: 'OPERATION_FAILED', message: '' }
        )
      message.success(
        kind === 'link' ? s.linked : kind === 'restore' ? s.restored : s.updated
      )
      onApplied()
    } catch (e) {
      if (!isCancelled(e)) setError(skillErrorText(e, s))
    } finally {
      setApplying(false)
    }
  }

  const item = plan?.items[0]
  const backupAt = skill.installation?.backup_at ?? skill.backup_at
  const modified = item && item.local_status !== 'clean'
  const withoutChanges = item?.changes.length === 0
  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden px-5 py-5 sm:px-7">
        {item?.source && (
          <p className="mb-4 shrink-0 break-all text-xs text-msa-text-3">
            {item.source.provider === 'github' ? 'GitHub' : 'ModelScope'} ·{' '}
            {item.source.repository}
          </p>
        )}
        {kind === 'restore' && backupAt && (
          <p className="mb-4 shrink-0 text-xs text-msa-text-3">
            {s.restoreTarget.replace(
              '{date}',
              new Date(backupAt).toLocaleString()
            )}
          </p>
        )}
        {!loading && item?.previous_version && item.version_label && (
          <p className="mb-5 shrink-0 break-all text-base text-msa-text-1">
            {item.previous_version}{' '}
            <span className="px-2 text-msa-text-3">→</span>{' '}
            {item.version_label}
          </p>
        )}
        <div className="flex min-h-0 min-w-0 flex-1 flex-col gap-4 md:flex-row md:gap-5">
          {loading && (
            <div aria-hidden="true" className="hidden w-[220px] shrink-0 border-r border-msa-line-1 pr-5 md:block">
              <DeferredSkeleton rows={8} />
            </div>
          )}
          {!loading && item && !withoutChanges && (
            <div className="flex max-h-[24vh] min-h-0 min-w-0 shrink-0 flex-col border-b border-msa-line-1 pb-4 md:max-h-none md:w-[220px] md:border-r md:border-b-0 md:pr-5 md:pb-0">
              <p className="mb-3 shrink-0 text-sm text-msa-text-1">
                {item.changes.length
                  ? s.changedFiles.replace(
                      '{count}',
                      String(item.changes.length)
                    )
                  : s.noChanges}
              </p>
              <div className="flex min-h-0 flex-col gap-1 overflow-y-auto">
                {item.changes.map((file) => (
                  <button
                    key={file.path}
                    type="button"
                    aria-pressed={selected === file.path}
                    onClick={() => selectFile(file.path)}
                    className={`flex min-w-0 shrink-0 cursor-pointer items-center justify-between gap-3 rounded-md border-0 px-3 py-2 text-left text-xs transition-colors hover:bg-msa-fill-3 ${selected === file.path ? 'bg-msa-fill-2' : 'bg-transparent'}`}
                  >
                    <span className="min-w-0 break-all font-mono text-msa-text-2">
                      {file.path}
                    </span>
                    <FileChangeStatus kind={file.kind} />
                  </button>
                ))}
              </div>
            </div>
          )}
          <div className={`min-h-0 min-w-0 flex-1 overflow-auto ${loading || withoutChanges ? 'flex flex-col' : ''}`}>
            {loading ? (
              <div role="status" aria-busy={true} className="flex flex-1 flex-col gap-4">
                <div className="flex shrink-0 items-center gap-2 text-xs text-msa-text-3">
                  <Spin size="small" />
                  <span>{s.loading}</span>
                </div>
                <div aria-hidden="true" className="flex flex-col gap-3">
                  <DeferredSkeleton rows={6} className="rounded-lg border border-msa-line-1 p-4" />
                  <DeferredSkeleton rows={5} className="rounded-lg border border-msa-line-1 p-4" />
                </div>
              </div>
            ) : (
              item && (
                <>
                  {withoutChanges && (
                    <div className="flex min-h-[280px] flex-1 flex-col items-center justify-center px-4 py-8 text-center">
                      <EmptyState size="md" description={s.noFileChanges} className="py-0!" />
                      {kind === 'link' && (
                        <p className="mt-2 max-w-sm text-xs leading-5 text-msa-text-3">
                          {s.noFileChangesHint}
                        </p>
                      )}
                    </div>
                  )}
                  <div className="flex flex-col gap-3">
                    {item.changes.map(file => (
                      <div
                        key={`${plan!.id}:${file.path}`}
                        data-skill-diff={file.path}
                        className="scroll-mt-2"
                        ref={node => {
                          if (node) cards.current.set(file.path, node)
                          else cards.current.delete(file.path)
                        }}
                      >
                        <SkillDiffCard
                          planId={plan!.id}
                          itemId={item.id}
                          file={file}
                          expanded={!collapsed.has(file.path)}
                          onToggle={() => toggleFile(file.path)}
                          onReady={onReady}
                        />
                      </div>
                    ))}
                  </div>
                  {kind === 'restore' ? (
                    <p className="mt-5 text-sm text-msa-text-2">{s.restoreNotice}</p>
                  ) : modified && (
                    <p className="mt-5 border-l-2 border-msa-line-2 pl-3 text-sm text-msa-text-2">
                      {item.local_status === 'unknown'
                        ? s.unknownBaseline
                        : s.overwriteNotice}
                    </p>
                  )}
                  {item.source && <SkillSourceDetails source={item.source} />}
                </>
              )
            )}
            {error && (
              <div
                role="alert"
                className="mt-4 flex flex-wrap items-center gap-3 break-words text-sm text-msa-deco-red"
              >
                <span className="min-w-0">{error}</span>
                <Button
                  size="small"
                  onClick={kind === 'link' ? onRelink : prepare}
                  disabled={applying}
                >
                  {s.retry}
                </Button>
              </div>
            )}
          </div>
        </div>
      </div>
      <div className="flex shrink-0 flex-wrap justify-end gap-2 border-t border-msa-line-1 px-5 py-4">
        <Button
          onClick={async () => {
            await operation.cancel()
            onCancel()
          }}
        >
          {s.cancel}
        </Button>
        <MsaButton
          variant="primary"
          loading={applying}
          disabled={
            !item ||
            loading ||
            (kind === 'link' && !!selected && !ready.has(`${plan!.id}:${selected}`)) ||
            (kind === 'update' && !item.changes.length && !modified)
          }
          onClick={apply}
        >
          {kind === 'link'
            ? skill.installation || modified || !!item?.changes.length
              ? s.replaceAndLink
              : s.linkSource
            : kind === 'restore'
              ? s.restore
              : modified
                ? s.overwriteUpdate
                : s.update}
        </MsaButton>
      </div>
    </div>
  )
}

type FileChange = SkillPlanItem['changes'][number]

function FileChangeStatus({ kind }: { kind: FileChange['kind'] }) {
  const { t } = useT()
  const s = t.skillManagement
  const Icon = kind === 'added' ? AddIcon : kind === 'removed' ? MinusIcon : PlusMinusIcon
  return (
    <span className={`inline-flex shrink-0 items-center gap-1 text-xs ${kind === 'added' ? 'text-msa-deco-green2' : kind === 'removed' ? 'text-msa-text-danger' : 'text-msa-deco-yellow'}`}>
      <Icon aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />
      {kind === 'added' ? s.added : kind === 'removed' ? s.removed : s.changed}
    </span>
  )
}

function SkillDiffCard({ planId, itemId, file, expanded, onToggle, onReady }: {
  planId: string
  itemId: string
  file: FileChange
  expanded: boolean
  onToggle: () => void
  onReady: (planId: string, path: string) => void
}) {
  const { t } = useT()
  const s = t.skillManagement
  const [diff, setDiff] = useState<SkillDiff | null>(null)
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  const [bodyMounted, setBodyMounted] = useState(expanded)
  useEffect(() => {
    if (expanded) setBodyMounted(true)
    if (!expanded || diff) return
    let disposed = false
    setError('')
    api.skillPlanDiff(planId, itemId, file.path).then(value => {
      if (disposed) return
      setDiff(value)
      onReady(planId, file.path)
    }).catch(e => {
      if (!disposed) setError(skillErrorText(e, s))
    })
    return () => { disposed = true }
  }, [expanded, diff, planId, itemId, file.path, retry, onReady])
  let before: number | undefined, after: number | undefined
  const lines = (diff?.diff?.split('\n') ?? []).flatMap(line => {
    if (before === undefined && (line.startsWith('--- ') || line.startsWith('+++ '))) return []
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line)
    let oldLine: number | undefined, newLine: number | undefined
    let kind: 'context' | 'hunk' | 'added' | 'removed' = 'context'
    if (hunk) {
      before = Number(hunk[1])
      after = Number(hunk[2])
      kind = 'hunk'
    } else if (before !== undefined && after !== undefined) {
      if (line.startsWith('+')) {
        newLine = after++
        kind = 'added'
      } else if (line.startsWith('-')) {
        oldLine = before++
        kind = 'removed'
      } else if (line.startsWith(' ')) {
        oldLine = before++
        newLine = after++
      }
    }
    return [{ line, oldLine, newLine, kind }]
  })
  return (
    <div className="overflow-hidden rounded-lg border border-msa-line-1">
      <button
        type="button"
        aria-expanded={expanded}
        onClick={onToggle}
        className="flex w-full cursor-pointer items-center gap-2 border-0 bg-msa-fill-2 px-3 py-3 text-left transition-colors hover:bg-msa-fill-3"
      >
        <ArrowDownIcon aria-hidden="true" className={`h-3.5 w-3.5 shrink-0 text-msa-text-3 transition-transform duration-200 motion-reduce:transition-none ${expanded ? '' : '-rotate-90'}`} />
        <span className="min-w-0 flex-1 break-all font-mono text-xs text-msa-text-2">{file.path}</span>
        <FileChangeStatus kind={file.kind} />
      </button>
      <AnimatedHeight open={expanded} onClosed={() => setBodyMounted(false)}>
        {bodyMounted && (error ? (
          <div role="alert" className="flex flex-wrap items-center gap-3 p-4 text-xs text-msa-deco-red">
            <span className="min-w-0 break-words">{error}</span>
            <Button size="small" onClick={() => setRetry(value => value + 1)}>{s.retry}</Button>
          </div>
        ) : diff ? (
          <>
            {diff.binary ? (
              <p className="p-4 text-xs text-msa-text-3">{s.binary}</p>
            ) : (
              <pre className="m-0 overflow-auto py-2 font-mono text-xs leading-6">
                {lines.map(({ line, oldLine, newLine, kind }, i) => (
                  <span
                    key={i}
                    className={`flex min-w-max whitespace-pre ${kind === 'added' ? 'bg-msa-fill-green text-msa-deco-green2' : kind === 'removed' ? 'bg-msa-fill-error text-msa-text-danger' : kind === 'hunk' ? 'bg-msa-fill-2 text-msa-text-3' : 'text-msa-text-2'}`}
                  >
                    <span data-diff-old-line="" aria-hidden className="w-12 shrink-0 select-none border-r border-msa-line-1 px-2 text-right text-msa-text-3">{oldLine ?? ''}</span>
                    <span data-diff-new-line="" aria-hidden className="w-12 shrink-0 select-none border-r border-msa-line-1 px-2 text-right text-msa-text-3">{newLine ?? ''}</span>
                    <span data-diff-content="" className="min-w-0 flex-1 px-3">{line || ' '}</span>
                  </span>
                ))}
              </pre>
            )}
            {diff.truncated && (
              <p className="m-0 border-t border-msa-line-1 px-3 py-2 text-xs text-msa-text-3">{s.truncated}</p>
            )}
          </>
        ) : (
          <div className="py-8 text-center"><Spin size="small" aria-label={s.loading} /></div>
        ))}
      </AnimatedHeight>
    </div>
  )
}
