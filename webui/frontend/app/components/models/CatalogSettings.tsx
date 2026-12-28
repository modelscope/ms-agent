import { Button, Tooltip } from 'antd'
import { useEffect, useState } from 'react'
import { api } from '~/lib/api'
import { useT, type Dict } from '~/lib/i18n'
import type { CatalogStatus } from '~/lib/types'

const date = (value?: string | null) => value?.slice(0, 10) ?? '—'

function catalogFeedback(status: CatalogStatus, labels: Dict['settings']) {
  if (status.policy === 'bundled') return labels.catalogPinned
  if (status.result === 'busy') return labels.catalogBusy
  const last = status.last_check
  if ((status.result ?? last?.result) === 'failed') {
    // State saved by older SDKs only has the exception class.
    const legacy = last?.error_type
    const code = status.error_code ?? last?.error_code
      ?? (legacy === 'ClientConnectorCertificateError' ? 'certificate'
        : legacy === 'TimeoutError' ? 'timeout'
        : legacy?.startsWith('ClientConnector') ? 'network' : undefined)
    switch (code) {
      case 'certificate': return labels.catalogFailedCertificate
      case 'timeout': return labels.catalogFailedTimeout
      case 'network': return labels.catalogFailedNetwork
      case 'http': return labels.catalogFailedHttp
      case 'invalid_data': return labels.catalogFailedData
      case 'storage': return labels.catalogFailedStorage
      default: return labels.catalogFailed
    }
  }
  if (status.pending) {
    return `${labels.catalogPending} · ${date(status.pending.fetched_at)} · ${status.pending.revision?.slice(7, 19)}`
  }
  return status.result === 'updated' ? labels.catalogCurrent : ''
}

export function CatalogSettings() {
  const { t } = useT()
  const [status, setStatus] = useState<CatalogStatus | null>(null)
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    let current = true
    api.getCatalogStatus().then((value) => { if (current) setStatus(value) }).catch(() => {})
    return () => { current = false }
  }, [])

  const update = async () => {
    setBusy(true)
    try {
      setStatus(await api.updateCatalog())
    } catch {
      // A failed API request tells us nothing about the previous download.
      setStatus(current => current && { ...current, result: 'failed', error_code: 'unknown' })
    } finally {
      setBusy(false)
    }
  }
  if (!status) return null
  const active = status.active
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
      <span role="status" aria-live="polite">{!busy && catalogFeedback(status, t.settings)}</span>
    </div>
  )
}
