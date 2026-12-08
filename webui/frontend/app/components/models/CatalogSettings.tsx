import { Button, Tooltip } from 'antd'
import { useEffect, useState } from 'react'
import { api } from '~/lib/api'
import { useT } from '~/lib/i18n'
import type { CatalogStatus } from '~/lib/types'

export function CatalogSettings() {
  const { t } = useT()
  const [status, setStatus] = useState<CatalogStatus | null>(null)
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState('')
  useEffect(() => {
    let current = true
    api.getCatalogStatus().then((value) => { if (current) setStatus(value) }).catch(() => {})
    return () => { current = false }
  }, [])

  const update = async () => {
    setBusy(true)
    setResult('')
    try {
      const value = await api.updateCatalog()
      setStatus(value)
      setResult(value.result ?? '')
    } catch {
      setResult('failed')
    } finally {
      setBusy(false)
    }
  }
  if (!status) return null
  const active = status.active
  const date = (value?: string | null) => value?.slice(0, 10) ?? '—'
  const feedback = status.pending
    ? `${t.settings.catalogPending} · ${date(status.pending.fetched_at)} · ${status.pending.revision?.slice(7, 19)}`
    : result === 'failed' ? t.settings.catalogFailed
    : result === 'updated' ? t.settings.catalogCurrent
    : result === 'busy' ? t.settings.catalogBusy
    : status.policy === 'bundled' ? t.settings.catalogPinned
    : ''
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs text-msa-text-3">
      <Tooltip title={
        <>
          {active.available && <div>
            {active.location === 'cache' ? t.settings.catalogCache : t.settings.catalogBundled}
            {active.revision ? ` · ${active.revision}` : ''}
          </div>}
          <div>{t.settings.catalogDescription}</div>
        </>
      }>
        <span>
          {active.available
            ? `${t.settings.catalogTitle} ${date(active.fetched_at)} ${active.revision?.slice(7, 19) ?? '—'}`
            : t.settings.catalogUnavailable}
        </span>
      </Tooltip>
      <Button
        type="link"
        size="small"
        className="!h-auto !px-0 !text-xs"
        onClick={update}
        loading={busy}
        disabled={status.policy === 'bundled'}
      >
        {t.settings.catalogUpdate}
      </Button>
      <span role="status" aria-live="polite">{feedback}</span>
    </div>
  )
}
