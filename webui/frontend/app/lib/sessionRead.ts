import { useCallback, useEffect, useRef } from 'react'
import { useRevalidator } from 'react-router'
import { api } from '~/lib/api'
import { useOnSessionDone } from '~/lib/events'

/** A mounted conversation is read even before router navigation catches up. */
export function useMarkSessionRead(sessionId: string | null, unread: boolean): void {
  const revalidator = useRevalidator()
  // The revalidator object is a fresh identity on every render; keeping the
  // function in a ref keeps it out of the effect's deps, which must be only
  // "which session, and was it unread".
  const revalidateRef = useRef(revalidator.revalidate)
  revalidateRef.current = revalidator.revalidate

  useEffect(() => {
    if (!sessionId || !unread) return
    let cancelled = false
    api
      .markSessionRead(sessionId)
      .then(() => {
        if (!cancelled) revalidateRef.current()
      })
      .catch(() => {
        // Best effort: a stale dot is a far smaller problem than an error page
        // over a conversation that opened fine.
      })
    return () => {
      cancelled = true
    }
  }, [sessionId, unread])

  useOnSessionDone(
    useCallback(
      (sid: string) => {
        if (!sessionId || sid !== sessionId) return
        api.markSessionRead(sessionId).then(() => revalidateRef.current()).catch(() => {})
      },
      [sessionId]
    )
  )
}
