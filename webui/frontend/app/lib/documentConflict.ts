import type { ModalFuncProps } from 'antd'
import { ApiError } from '~/lib/api'
import type { Dict } from '~/lib/i18n'

export async function confirmDocumentOverwrite({
  error,
  t,
  modal,
  confirmation,
  isCurrent,
  draftUnchanged,
  fetchLatest,
  overwrite,
  onConflict,
  onLatest
}: {
  error: unknown
  t: Dict
  modal: { confirm: (config: ModalFuncProps) => { destroy: () => void } }
  confirmation: { current: { destroy: () => void } | null }
  isCurrent: () => boolean
  draftUnchanged: () => boolean
  fetchLatest: () => Promise<{ content: string }>
  overwrite: (latestContent: string) => Promise<void>
  onConflict?: () => void
  onLatest?: (content: string) => void
}) {
  if (!(error instanceof ApiError) || error.status !== 409 || !isCurrent()) return
  onConflict?.()
  const latest = await fetchLatest().catch(() => null)
  if (!latest || !isCurrent() || !draftUnchanged()) return
  onLatest?.(latest.content)
  confirmation.current = modal.confirm({
    focusable: { autoFocusButton: 'cancel' },
    title: t.widgets.documentConflictTitle,
    content: t.widgets.documentConflictHint,
    okText: t.resources.jsonOverwrite,
    cancelText: t.widgets.cancel,
    onOk: async () => {
      if (!isCurrent() || !draftUnchanged()) return
      await overwrite(latest.content)
    },
    afterClose: () => { confirmation.current = null }
  })
}