import { Button, Dropdown, Popconfirm, Tooltip } from 'antd'
import type { MenuProps } from 'antd'
import { useState } from 'react'
import { MsaSwitch } from '~/components/common/MsaSwitch'
import { useT } from '~/lib/i18n'
import type { Mcp } from '~/lib/types'
import MoreIcon from '~/assets/icons/more.svg?react'
import RefreshIcon from '~/assets/icons/refresh.svg?react'

interface McpCardProps {
  mcp: Mcp
  onToggle: (v: boolean) => void
  onReconnect?: () => void
  onTest?: () => void
  onEdit?: () => void
  onRemove: () => void
  /** undefined = not probed yet; the reason rides in `healthError`. */
  healthy?: boolean | null
  healthError?: string | null
  probing?: boolean
}

export function McpCard({
  mcp,
  onToggle,
  onReconnect,
  onTest,
  onEdit,
  onRemove,
  healthy,
  healthError,
  probing
}: McpCardProps) {
  const { t } = useT()
  const [confirmOpen, setConfirmOpen] = useState(false)
  const [testing, setTesting] = useState(false)
  const checking = testing || probing
  const failed = healthy === false && !checking

  const menu: MenuProps = {
    onClick: (e) => e.domEvent.stopPropagation(),
    items: [
      ...(onReconnect && mcp.enabled
        ? [{ key: 'reconnect', label: t.resources.reconnect, onClick: onReconnect }]
        : []),
      ...(onEdit
        ? [{ key: 'edit', label: t.resources.edit, onClick: onEdit }]
        : []),
      {
        key: 'remove',
        label: t.resources.remove,
        danger: true,
        onClick: () => setConfirmOpen(true)
      }
    ]
  }

  return (
    <div
      className="flex cursor-pointer flex-col gap-2 rounded-xl bg-msa-fill-2 p-4 transition-colors hover:bg-msa-fill-4"
      /* Only a click that actually landed inside the card toggles the server.
         antd renders tooltips and menus into a portal on `document.body`, yet
         React keeps bubbling their events up THIS component tree — so reading
         the failure reason in a tooltip and clicking it (to select the URL, say)
         used to flip the server off. One containment check covers every popup
         the card owns, present and future; a `stopPropagation` per popup only
         ever covers the node it is attached to, and misses the tooltip's own
         padding and arrow. */
      onClick={(e) => {
        if (!e.currentTarget.contains(e.target as Node)) return
        onToggle(!mcp.enabled)
      }}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="min-w-0 truncate text-sm font-medium text-msa-text-1">
          {mcp.name}
        </span>
        <span onClick={(e) => e.stopPropagation()}>
          <MsaSwitch checked={mcp.enabled} onChange={onToggle} />
        </span>
      </div>
      <div className="flex items-center justify-between gap-2">
        <span className="min-w-0 flex-1 truncate text-xs text-msa-text-3">
          {mcp.enabled && healthy == null
            ? t.resources.statusUnverified
            : mcp.description || t.resources.noDescription}
        </span>
        <div
          className="flex shrink-0 items-center gap-1"
          onClick={(e) => e.stopPropagation()}
        >
          {onTest && mcp.enabled && (
            <Tooltip
              placement="bottom"
              title={
                checking ? (
                  t.resources.probing
                ) : failed ? (
                  <span className="whitespace-pre-wrap break-words">
                    {healthError || t.resources.statusError}
                  </span>
                ) : (
                  t.resources.testConnection
                )
              }
            >
              <Button
                aria-label={
                  checking
                    ? t.resources.probing
                    : failed
                      ? `${t.resources.testConnection}: ${t.resources.statusError}`
                      : t.resources.testConnection
                }
                size="small"
                type="text"
                icon={<RefreshIcon className="h-5 w-5" />}
                loading={checking}
                onClick={async () => {
                  setTesting(true)
                  try {
                    await onTest()
                  } finally {
                    setTesting(false)
                  }
                }}
                className={failed ? '!text-msa-deco-red' : '!text-msa-text-3'}
              >
                {failed ? t.resources.statusFailed : null}
              </Button>
            </Tooltip>
          )}
          <Popconfirm
            title={t.resources.confirmRemoveMcp}
            open={confirmOpen}
            onConfirm={() => {
              setConfirmOpen(false)
              onRemove()
            }}
            onCancel={() => setConfirmOpen(false)}
            okText={t.resources.remove}
            okButtonProps={{ danger: true }}
          >
            {/* More menu — hover-triggered, so it carries no tooltip (that would
                overlap the menu); the i18n label moves to `aria-label`. */}
            <Dropdown menu={menu} trigger={['hover']} placement="bottomRight">
              <Button
                aria-label={t.resources.more}
                size="small"
                type="text"
                icon={<MoreIcon className="h-5 w-5" />}
                className="!text-msa-text-3"
              />
            </Dropdown>
          </Popconfirm>
        </div>
      </div>
    </div>
  )
}
