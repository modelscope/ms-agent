import {
  Alert,
  App,
  Button,
  Checkbox,
  Dropdown,
  Pagination,
  Tooltip
} from 'antd'
import { useEffect, useState } from 'react'
import { CardSkeletonGrid } from '~/components/common/CardSkeletonGrid'
import { EmptyState, EmptyStateAction } from '~/components/common/EmptyState'
import { MsaButton } from '~/components/common/MsaButton'
import { api, notifyApiChange } from '~/lib/api'
import { useSkills, useSkillSettings } from '~/lib/resources'
import { useT } from '~/lib/i18n'
import {
  isCancelled,
  skillErrorText,
  useSkillOperation
} from '~/lib/skillManagement'
import type { Scope, SkillPlan } from '~/lib/types'
import { SkillCard } from './SkillCard'
import { SkillDetailDrawer, type SkillManagementView } from './SkillDetailDrawer'
import { SkillsFromLinkModal } from './SkillsFromLinkModal'
import { SkillsFromLocalModal } from './SkillsFromLocalModal'

export type SkillImportSource = 'local' | 'link' | null

export function SkillUpdateMenu({ scope }: { scope: Scope }) {
  const { t } = useT()
  const s = t.skillManagement
  const { message } = App.useApp()
  const operation = useSkillOperation()
  const { items } = useSkills(scope)
  const { items: settings } = useSkillSettings()
  const [checking, setChecking] = useState(false)
  const canCheck = items?.some((item) => item.capabilities?.can_check) ?? false

  async function check() {
    if (checking) return
    setChecking(true)
    try {
      const result = await operation.run(() => api.checkSkillUpdates(scope, true)) as { remote_status: string }[]
      notifyApiChange({ path: '/api/skills', scopes: scope === 'global' ? undefined : [scope] })
      if (result.every((r) => r.remote_status !== 'available' && r.remote_status !== 'failed'))
        message.info(s.none)
    } catch (e) {
      if (!isCancelled(e)) message.error(skillErrorText(e, s))
    } finally {
      setChecking(false)
    }
  }

  return (
    <Dropdown
      trigger={['click']}
      menu={{
        items: [
          {
            key: 'check',
            label: items !== null && !canCheck ? (
              <Tooltip title={s.noCheckableSkills}>
                <span className="block">{s.checkNow}</span>
              </Tooltip>
            ) : s.checkNow,
            disabled: checking || !canCheck,
            onClick: check
          },
          {
            key: 'auto',
            label: (
              <Checkbox
                checked={settings?.auto_check ?? true}
                disabled={!settings}
                onClick={(e) => e.stopPropagation()}
                onChange={async (e) => {
                  await api.setSkillManagementSettings(e.target.checked).catch(() => {})
                }}
              >
                {s.autoCheck}
              </Checkbox>
            )
          }
        ]
      }}
    >
      <MsaButton variant="tonal" className="rounded-[12px] text-[13px]" loading={checking}>{s.update}</MsaButton>
    </Dropdown>
  )
}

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
  const { items, refresh, failed: loadFailed, refreshing } = useSkills(scope)
  const [selection, setSelection] = useState<{
    id: string | null
    open: boolean
    view: SkillManagementView
    plan?: SkillPlan
  }>({ id: null, open: false, view: 'files' })
  const [page, setPage] = useState(1)
  const [dismissedUpdates, setDismissedUpdates] = useState('')
  const pageSize = 12

  useEffect(() => {
    setPage(1)
    setSelection({ id: null, open: false, view: 'files' })
    setDismissedUpdates('')
  }, [scope])

  const updates = items?.filter((item) => item.update?.remote_status === 'available') ?? []
  const updatesKey = JSON.stringify(updates.map((item) => item.id).sort())
  const shown = [...(items ?? [])].sort((a, b) =>
    Number(b.update?.remote_status === 'available') - Number(a.update?.remote_status === 'available')
  )
  const currentPage = Math.min(
    page,
    Math.max(1, Math.ceil(shown.length / pageSize))
  )
  const detail = items?.find((item) => item.id === selection.id) ?? null
  const linking = selection.open && selection.view === 'link' && !selection.plan
  // A removed skill must close, not reopen if a later refresh restores its ID.
  if (selection.open && !detail) {
    setSelection({ ...selection, open: false })
  }
  const imported = () => {
    onImportingChange(null)
    setPage(1)
  }

  return (
    <div className="flex h-full min-h-0 flex-col gap-4">
      {updates.length > 0 && dismissedUpdates !== updatesKey && (
        <Alert
          type="info"
          showIcon
          closable
          title={s.updatesNotice.replace('{count}', String(updates.length))}
          onClose={() => setDismissedUpdates(updatesKey)}
          className="shrink-0"
        />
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
                  trigger={['hover']}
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
        ) : (
          <>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
              {shown
                .slice((currentPage - 1) * pageSize, currentPage * pageSize)
                .map((skill) => (
                  <SkillCard
                    key={skill.id}
                    skill={skill}
                    onView={() => setSelection({ id: skill.id, open: true, view: 'files' })}
                    onUpdate={() => setSelection({ id: skill.id, open: true, view: 'update' })}
                    onLink={() => setSelection({ id: skill.id, open: true, view: 'link' })}
                    onRestore={() => setSelection({ id: skill.id, open: true, view: 'restore' })}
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
        open={importing === 'link' || (selection.open && linking && !!detail)}
        scope={linking && detail ? detail.scope : scope}
        linkSkill={linking ? detail ?? undefined : undefined}
        onClose={() => {
          if (linking) setSelection((current) => ({ ...current, open: false }))
          else onImportingChange(null)
        }}
        onPrepared={(plan) => setSelection((current) => ({ ...current, plan }))}
        onImported={imported}
      />
      <SkillsFromLocalModal
        open={importing === 'local'}
        scope={scope}
        onClose={() => onImportingChange(null)}
        onImported={imported}
      />
      <SkillDetailDrawer
        open={selection.open && !linking && !!detail}
        skill={detail}
        initialView={linking ? 'files' : selection.view}
        initialPlan={selection.plan}
        allSkills={items ?? []}
        onClose={() => setSelection((current) => ({ ...current, open: false }))}
        afterOpenChange={(open) => {
          if (open) return
          // Only this close may clear its selection; a reopen/switch supersedes it.
          setSelection((current) =>
            current === selection && !current.open
              ? { id: null, open: false, view: 'files' }
              : current
          )
        }}
        onSkillChange={(skill) => setSelection({ id: skill.id, open: true, view: 'files' })}
      />
    </div>
  )
}
