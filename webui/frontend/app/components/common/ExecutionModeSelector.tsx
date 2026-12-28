import { CheckOutlined, DownOutlined, LockOutlined, MessageOutlined, SafetyCertificateOutlined, SettingOutlined } from '@ant-design/icons'
import { Dropdown, Tooltip } from 'antd'
import type { MenuProps } from 'antd'
import { Link } from 'react-router'
import type { SessionModeSelection } from '~/lib/sessionMode'
import type { ExecutionMode } from '~/lib/types'
import { useT } from '~/lib/i18n'

const icons = { standard: MessageOutlined, decision: SafetyCertificateOutlined }

export function ExecutionModeSelector({ selection, disabled }: { selection: SessionModeSelection; disabled: boolean }) {
  const { t } = useT()
  const labels = t.decisionMode
  const Icon = icons[selection.mode]
  const selected = selection.mode === 'decision'
  const trigger = (
    <button type="button" aria-label={labels.title}
      aria-description={selection.locked ? labels.locked : labels[selection.mode]}
      aria-busy={selection.saving} disabled={selection.locked || disabled || selection.saving}
      className={`inline-flex h-7 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg border-0 px-2.5 text-xs font-medium
        transition-colors disabled:cursor-default enabled:cursor-pointer enabled:hover:bg-msa-fill-3
        ${selected ? 'bg-msa-fill-4 text-msa-text-brand1' : 'bg-transparent text-msa-text-2'}`}>
      <Icon aria-hidden className="text-sm" />
      {labels[selection.mode]}
      {selection.locked ? <LockOutlined aria-hidden /> : <DownOutlined aria-hidden className="text-[10px]" />}
    </button>
  )
  if (selection.locked) {
    return (
      <Tooltip title={labels.locked} trigger={['hover', 'focus']} placement="top">
        <span tabIndex={0} aria-label={labels.locked} className="inline-flex">{trigger}</span>
      </Tooltip>
    )
  }

  const items: MenuProps['items'] = (['standard', 'decision'] as ExecutionMode[]).map(mode => {
    const ModeIcon = icons[mode]
    const active = selection.mode === mode
    const unavailable = mode === 'decision' && !selection.available
    return {
      key: mode,
      disabled: unavailable,
      label: (
        <div className="flex w-[min(296px,calc(100vw-64px))] items-start gap-3 py-2">
          <ModeIcon aria-hidden className={`mt-0.5 text-base ${active ? 'text-msa-text-brand1' : ''}`} />
          <div className="min-w-0 flex-1 whitespace-normal">
            <div className="flex items-center justify-between gap-2 font-medium">
              {labels[mode]}
              {active && <CheckOutlined aria-hidden className="text-msa-text-brand1" />}
            </div>
            <div className="mt-1 text-xs leading-5 text-msa-text-3">{labels[`${mode}Description`]}</div>
          </div>
        </div>
      )
    }
  })
  if (!selection.available) {
    items.push({ type: 'divider' }, {
      key: 'configure',
      label: <Link className="inline-flex items-center gap-2 py-1 text-sm" to="/settings/personalization">
        <SettingOutlined aria-hidden />{labels.configure}
      </Link>,
    })
  }

  return (
    <Dropdown trigger={['click']} placement="topRight" disabled={disabled || selection.saving}
      menu={{ items, selectable: true, selectedKeys: [selection.mode], onClick: ({ key }) => {
        if (key === 'standard' || key === 'decision') void selection.select(key).catch(() => {})
      } }}>
      {trigger}
    </Dropdown>
  )
}
