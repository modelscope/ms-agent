import { Button, Dropdown, Popconfirm } from 'antd'
import type { MenuProps } from 'antd'
import { useMemo, useState } from 'react'
import { MsaSwitch } from '~/components/common/MsaSwitch'
import { useT } from '~/lib/i18n'
import type { Skill } from '~/lib/types'
import MoreIcon from '~/assets/icons/more.svg?react'

interface SkillCardProps {
  skill: Skill
  onToggle: (v: boolean) => void
  onView?: () => void
  onUpdate?: () => void
  onLink?: () => void
  onRestore?: () => void
  onRemove?: () => void
}

export function SkillCard({
  skill,
  onToggle,
  onView,
  onUpdate,
  onLink,
  onRestore,
  onRemove
}: SkillCardProps) {
  const { t } = useT()
  const [confirmOpen, setConfirmOpen] = useState(false)

  const oneLiner = useMemo(() => {
    const firstLine = (skill.content || '')
      .split('\n')
      .map((s) => s.trim())
      .find((s) => s && !s.startsWith('#'))
    return firstLine || ''
  }, [skill.content])

  const menu: MenuProps = {
    onClick: (e) => e.domEvent.stopPropagation(),
    items: [
      ...(onView
        ? [{ key: 'view', label: t.skillDetail.title, onClick: onView }]
        : []),
      ...(onLink && skill.capabilities?.can_link
        ? [{ key: 'link', label: t.skillManagement.linkSource, onClick: onLink }]
        : []),
      ...(onRestore && skill.capabilities?.can_restore
        ? [{ key: 'restore', label: t.skillManagement.restore, onClick: onRestore }]
        : []),
      ...(onRemove
        ? [
            {
              key: 'remove',
              label: t.resources.remove,
              danger: true,
              onClick: () => setConfirmOpen(true)
            }
          ]
        : [])
    ]
  }

  return (
    <div
      className="flex cursor-pointer flex-col gap-2 rounded-xl bg-msa-fill-2 p-4 transition-colors hover:bg-msa-fill-4"
      onClick={onView}
      role="button"
      tabIndex={0}
      aria-label={skill.name}
      onKeyDown={(e) => {
        if (
          e.target === e.currentTarget &&
          (e.key === 'Enter' || e.key === ' ')
        ) {
          e.preventDefault()
          onView?.()
        }
      }}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="min-w-0 flex-1 truncate text-sm font-medium text-msa-text-1">
          {skill.name}
        </span>
        <span className="flex max-w-full shrink-0 flex-wrap items-center justify-end gap-2" onClick={(e) => e.stopPropagation()}>
          <SkillStatusTags skill={skill} showAvailable={!onUpdate} />
          {skill.update?.remote_status === 'available' && onUpdate && (
            <Button type="link" size="small" onClick={onUpdate}>
              {t.skillManagement.update}
            </Button>
          )}
          <MsaSwitch
            checked={skill.enabled}
            onChange={onToggle}
            ariaLabel={skill.name}
          />
        </span>
      </div>
      <div className="flex items-center justify-between gap-2">
        <span className="min-w-0 flex-1 truncate text-xs text-msa-text-3">
          {oneLiner || t.resources.noDescription}
        </span>
        {/* Portal clicks bubble through React; menu/confirmation actions must
            not also open the card's detail drawer. */}
        <span onClick={(e) => e.stopPropagation()}>
          <Popconfirm
            title={
              (skill.origin === 'legacy-path'
                ? t.resources.confirmRemoveLegacySkill
                : t.resources.confirmRemoveSkill) + ` ${skill.name}`
            }
            open={confirmOpen}
            onConfirm={() => {
              setConfirmOpen(false)
              onRemove?.()
            }}
            onCancel={() => setConfirmOpen(false)}
            okText={t.resources.remove}
            okButtonProps={{ danger: true }}
          >
            <Dropdown menu={menu} trigger={['hover', 'click']} placement="bottomRight">
              <Button
                aria-label={t.resources.more}
                size="small"
                type="text"
                icon={<MoreIcon className="h-5 w-5" />}
                className="!text-msa-text-3"
              />
            </Dropdown>
          </Popconfirm>
        </span>
      </div>
    </div>
  )
}

export function SkillStatusTags({ skill, showAvailable = true }: { skill: Skill; showAvailable?: boolean }) {
  const { t } = useT()
  const statuses = [
    skill.update?.remote_status === 'available' && showAvailable && {
      label: t.skillManagement.available,
      background: 'bg-msa-fill-2',
      dot: 'bg-msa-deco-green2'
    },
    skill.update?.remote_status === 'failed' && {
      label: t.skillManagement.checkFailed,
      background: 'bg-msa-fill-2',
      dot: 'bg-msa-deco-red'
    },
    skill.update?.local_status === 'modified' && {
      label: t.skillManagement.modified,
      background: 'bg-msa-fill-warning/60',
      dot: 'bg-msa-deco-yellow'
    }
  ]
  return <>{statuses.map(status => status && (
    <span key={status.label} className={`inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md px-2 py-1 text-xs font-normal text-msa-text-3/90 ${status.background}`}>
      <span aria-hidden="true" className={`size-1.5 shrink-0 rounded-full opacity-70 ${status.dot}`} />
      {status.label}
    </span>
  ))}</>
}
