import { useCallback, useEffect } from 'react'
import { useBackgroundRevalidate } from '~/lib/serverEvents'
import { api } from '~/lib/api'
import { useOnSessionDone } from '~/lib/events'

/** A mounted conversation is read even before router navigation catches up. */
export function useMarkSessionRead(sessionId: string | null, unread: boolean): void {
  const revalidate = useBackgroundRevalidate()

  useEffect(() => {
    if (!sessionId || !unread) return
    let cancelled = false
    api
      .markSessionRead(sessionId)
      .then(() => {
        if (!cancelled) revalidate()
      })
      .catch(() => {
        // Best effort: a stale dot is a far smaller problem than an error page
        // over a conversation that opened fine.
      })
    return () => {
      cancelled = true
    }
  }, [sessionId, unread, revalidate])

  useOnSessionDone(
    useCallback(
      (sid: string) => {
        if (!sessionId || sid !== sessionId) return
        api.markSessionRead(sessionId).then(() => revalidate()).catch(() => {})
      },
      [sessionId, revalidate]
    )
  )
}
