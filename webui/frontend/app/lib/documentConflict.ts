import { Button, type NotificationArgsProps } from 'antd'
import { createElement } from 'react'
import { ApiError } from '~/lib/api'
import type { Dict } from '~/lib/i18n'

let confirmationId = 0

export async function confirmDocumentOverwrite({
  error,
  t,
  notification,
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
  notification: { open: (config: NotificationArgsProps) => void; destroy: (key: string) => void }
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
  await new Promise<void>((resolve) => {
    const key = `document-conflict-${++confirmationId}`
    let writing = false
    let dismissed = false
    const finish = () => {
      dismissed = true
      if (confirmation.current === handle) confirmation.current = null
      if (!writing) resolve()
    }
    const handle = { destroy: () => { notification.destroy(key); finish() } }
    const confirm = async () => {
      if (writing || dismissed) return
      if (!isCurrent() || !draftUnchanged()) { handle.destroy(); return }
      writing = true
      show()
      try {
        await overwrite(latest.content)
      } catch {
        // The API reports write errors; keep the draft for a fresh decision.
      } finally {
        writing = false
        handle.destroy()
      }
    }
    const show = () => notification.open({
      key,
      title: t.widgets.documentConflictTitle,
      description: t.widgets.documentConflictNoticeHint,
      duration: 0,
      role: 'alert',
      actions: createElement('div', { className: 'flex justify-end gap-2' },
        createElement(Button, { size: 'small', onClick: handle.destroy }, t.widgets.cancel),
        createElement(Button, { size: 'small', type: 'primary', loading: writing,
          disabled: writing, onClick: confirm }, t.resources.jsonOverwrite)
      ),
      onClose: finish
    })
    confirmation.current = handle
    show()
  })
}
