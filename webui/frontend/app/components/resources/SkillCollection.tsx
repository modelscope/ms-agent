import {
  App,
  Button,
  Checkbox,
  Dropdown,
  Pagination,
  Segmented
} from 'antd'
import { useEffect, useState } from 'react'
import MoreIcon from '~/assets/icons/more.svg?react'
import { CardSkeletonGrid } from '~/components/common/CardSkeletonGrid'
import { EmptyState, EmptyStateAction } from '~/components/common/EmptyState'
import { api } from '~/lib/api'
import { useSkills } from '~/lib/resources'
import { useT } from '~/lib/i18n'
import {
  isCancelled,
  skillErrorText,
  useSkillOperation
} from '~/lib/skillManagement'
import type { Scope } from '~/lib/types'
import { SkillCard } from './SkillCard'
import { SkillDetailDrawer } from './SkillDetailDrawer'
import { SkillsFromLinkModal } from './SkillsFromLinkModal'
import { SkillsFromLocalModal } from './SkillsFromLocalModal'

export type SkillImportSource = 'local' | 'link' | null

export function SkillCollection({
  scope,
  importing,
  onImportingChange
}: {
  scope: Scope
  importing: SkillImportSource
  onImportingChange: (value: SkillImportSource) => void
}) {
  const { t } = useT()
  const s = t.skillManagement
  const { message } = App.useApp()
  const operation = useSkillOperation()
  const { items, refresh, failed: loadFailed, refreshing } = useSkills(scope)
  const [selection, setSelection] = useState<{
    id: string | null
    open: boolean
  }>({ id: null, open: false })
  const [filter, setFilter] = useState('all')
  const [page, setPage] = useState(1)
  const [checking, setChecking] = useState(false)
  const [autoCheck, setAutoCheck] = useState(true)
  const [error, setError] = useState('')
  const pageSize = 12

  useEffect(() => {
    setPage(1)
    setSelection({ id: null, open: false })
    setFilter('all')
    setError('')
  }, [scope])

  async function check(force: boolean) {
    if (checking) return
    setChecking(true)
    if (force) setError('')
    try {
      const result = (await operation.run(() =>
        api.checkSkillUpdates(scope, force)
      )) as { remote_status: string }[]
      if (
        force &&
        result.every(
          (r) => r.remote_status !== 'available' && r.remote_status !== 'failed'
        )
      )
        message.info(s.none)
    } catch (e) {
      if (force && !isCancelled(e)) setError(skillErrorText(e, s))
    } finally {
      setChecking(false)
    }
  }

  useEffect(() => {
    let disposed = false
    api
      .skillManagementSettings()
      .then((settings) => {
        if (disposed) return
        setAutoCheck(settings.auto_check)
      })
      .catch(() => {})
    return () => {
      disposed = true
    }
  }, [scope])

  const updates =
    items?.filter((item) => item.update?.remote_status === 'available')
      .length ?? 0
  const shown =
    items?.filter(
      (item) => filter === 'all' || item.update?.remote_status === 'available'
    ) ?? []
  const currentPage = Math.min(
    page,
    Math.max(1, Math.ceil(shown.length / pageSize))
  )
  const detail = items?.find((item) => item.id === selection.id) ?? null
  // A removed skill must close, not reopen if a later refresh restores its ID.
  if (selection.open && !detail) {
    setSelection({ ...selection, open: false })
  }
  const imported = () => {
    onImportingChange(null)
    setFilter('all')
    setPage(1)
  }

  return (
    <div className="flex h-full min-h-0 flex-col gap-4">
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-3">
        <Segmented
          value={filter}
          onChange={(value) => {
            setFilter(value)
            setPage(1)
          }}
          options={[
            { value: 'all', label: s.all },
            ...(updates || filter === 'updates'
              ? [{ value: 'updates', label: `${s.updates} ${updates}` }]
              : [])
          ]}
        />
        <div className="flex items-center gap-2">
          <Button
            loading={checking}
            onClick={() => check(true)}
            disabled={!items?.some((item) => item.capabilities?.can_check)}
          >
            {s.check}
          </Button>
          <Dropdown
            trigger={['click']}
            menu={{
              items: [
                {
                  key: 'auto',
                  label: (
                    <Checkbox
                      checked={autoCheck}
                      onChange={async (e) => {
                        const value = e.target.checked
                        try {
                          await api.setSkillManagementSettings(value)
                          setAutoCheck(value)
                        } catch {
                          /* global API feedback */
                        }
                      }}
                    >
                      {s.autoCheck}
                    </Checkbox>
                  )
                }
              ]
            }}
          >
            <Button
              type="text"
              aria-label={t.resources.more}
              icon={<MoreIcon className="h-5 w-5" />}
            />
          </Dropdown>
        </div>
      </div>
      {error && (
        <p role="alert" className="text-sm text-msa-deco-red">
          {error}
        </p>
      )}
      {loadFailed && (
        <div
          role="alert"
          className="flex shrink-0 flex-wrap items-center justify-between gap-3 rounded-lg bg-msa-fill-2 px-4 py-3 text-sm text-msa-text-2"
        >
          <span>{s.listFailed}</span>
          <Button
            size="small"
            loading={refreshing}
            onClick={() => { void refresh().catch(() => {}) }}
          >
            {s.retry}
          </Button>
        </div>
      )}
      <div className="min-h-0 flex-1 overflow-auto" aria-busy={refreshing}>
        {items === null ? (
          loadFailed ? null : (
            <CardSkeletonGrid />
          )
        ) : items.length === 0 ? (
          loadFailed ? null : (
            <EmptyState
              size="lg"
              description={`${t.resources.skillEmpty}${t.resources.skillEmptyHint}`}
              action={
                <Dropdown
                  trigger={['click']}
                  menu={{
                    items: [
                      {
                        key: 'link',
                        label: s.fromLink,
                        onClick: () => onImportingChange('link')
                      },
                      {
                        key: 'local',
                        label: s.fromLocal,
                        onClick: () => onImportingChange('local')
                      }
                    ]
                  }}
                >
                  <EmptyStateAction>{t.resources.addNow}</EmptyStateAction>
                </Dropdown>
              }
            />
          )
        ) : shown.length === 0 ? (
          <EmptyState description={s.none} />
        ) : (
          <>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
              {shown
                .slice((currentPage - 1) * pageSize, currentPage * pageSize)
                .map((skill) => (
                  <SkillCard
                    key={skill.id}
                    skill={skill}
                    onView={() => setSelection({ id: skill.id, open: true })}
                    onToggle={async (enabled) => {
                      await api.updateSkill(skill.id, { enabled })
                    }}
                    onRemove={
                      skill.removable
                        ? async () => {
                            await api.deleteSkill(skill.id)
                          }
                        : undefined
                    }
                  />
                ))}
            </div>
            {shown.length > pageSize && (
              <div className="mt-4 flex justify-end">
                <Pagination
                  current={currentPage}
                  pageSize={pageSize}
                  total={shown.length}
                  onChange={setPage}
                  size="small"
                />
              </div>
            )}
          </>
        )}
      </div>
      <SkillsFromLinkModal
        open={importing === 'link'}
        scope={scope}
        onClose={() => onImportingChange(null)}
        onImported={imported}
      />
      <SkillsFromLocalModal
        open={importing === 'local'}
        scope={scope}
        onClose={() => onImportingChange(null)}
        onImported={imported}
      />
      <SkillDetailDrawer
        open={selection.open && !!detail}
        skill={detail}
        allSkills={items ?? []}
        onClose={() => setSelection((current) => ({ ...current, open: false }))}
        afterOpenChange={(open) => {
          if (open) return
          // Only this close may clear its selection; a reopen/switch supersedes it.
          setSelection((current) =>
            current === selection && !current.open
              ? { id: null, open: false }
              : current
          )
        }}
        onSkillChange={(skill) => setSelection({ id: skill.id, open: true })}
      />
    </div>
  )
}
