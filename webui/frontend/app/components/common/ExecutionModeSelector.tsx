import { LockOutlined } from '@ant-design/icons'
import { Dropdown, Tooltip } from 'antd'
import type { MenuProps } from 'antd'
import { Link } from 'react-router'
import ChevronDown from '~/assets/icons/chevron-down.svg?react'
import CheckIcon from '~/assets/icons/task-done.svg?react'
import type { SessionModeSelection } from '~/lib/sessionMode'
import type { ExecutionMode } from '~/lib/types'
import { useT } from '~/lib/i18n'

function ModeDot({ mode }: { mode: ExecutionMode }) {
  return <span aria-hidden className={`size-1.5 shrink-0 rounded-full ${mode === 'decision' ? 'bg-msa-purple-5' : 'bg-msa-neutral-2'}`} />
}

export function ExecutionModeSelector({ selection, disabled }: { selection: SessionModeSelection; disabled: boolean }) {
  const { t: { decisionMode: labels } } = useT()
  const { locked, saving, mode } = selection
  const trigger = (
    <button type="button" aria-label={labels.title}
      aria-description={locked ? labels.locked : labels[mode]}
      aria-busy={saving} disabled={locked || disabled || saving}
      className={`inline-flex h-7 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg border-0 bg-transparent px-2 text-xs
        transition-colors disabled:cursor-default enabled:cursor-pointer enabled:hover:bg-msa-fill-2 enabled:hover:text-msa-text-1
        ${locked ? 'text-msa-text-3' : 'text-msa-text-2'}`}>
      <span className={`flex ${locked ? 'opacity-75' : ''}`}><ModeDot mode={mode} /></span>
      {labels[mode]}
      {locked ? <LockOutlined aria-hidden /> : <ChevronDown aria-hidden className="ml-1 size-2.25" />}
    </button>
  )
  if (locked) {
    return (
      <Tooltip title={labels.locked} trigger={['hover', 'focus']} placement="top">
        <span tabIndex={0} aria-label={labels.locked} className="inline-flex">{trigger}</span>
      </Tooltip>
    )
  }

  const items: MenuProps['items'] = (['standard', 'decision'] as const).map(value => ({
    key: value,
    disabled: value === 'decision' && !selection.available,
    label: (
      <div className="flex items-baseline gap-2.5 py-1.5">
        <ModeDot mode={value} />
        <div className="min-w-0 flex-1 whitespace-normal">
          <div className={`flex items-center justify-between gap-2 font-medium ${mode === value ? 'text-msa-text-brand1 dark:text-msa-text-brand2' : ''}`}>
            {labels[value]}
            {mode === value && <CheckIcon aria-hidden className="size-4" />}
          </div>
          <div className={`mt-1 text-xs leading-5 ${value === 'decision' && !selection.available ? 'text-msa-text-3' : 'text-msa-text-2'}`}>{labels[`${value}Description`]}</div>
        </div>
      </div>
    )
  }))
  if (!selection.available) {
    items.push({ type: 'divider' }, {
      key: 'configure',
      label: <Link className="block py-1 text-sm" to="/settings/personalization#decision-model">
        {labels.configure} <span aria-hidden>›</span>
      </Link>,
    })
  }

  return (
    <Dropdown trigger={['click']} placement="top" autoAdjustOverflow disabled={disabled || saving}
      popupRender={menu => <div className="w-[min(328px,100vw)] px-3">{menu}</div>}
      menu={{ items, selectable: true, selectedKeys: [mode], onClick: ({ key }) => {
        if (key === 'standard' || key === 'decision') void selection.select(key).catch(() => {})
      } }}>
      {trigger}
    </Dropdown>
  )
}
