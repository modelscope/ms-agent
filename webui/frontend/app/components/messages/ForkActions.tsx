import { preserveComposerDraft } from '~/lib/composerDraft'
import { clientId } from '~/lib/clientId'
import { App, Tooltip } from 'antd'
import { BranchesOutlined } from '@ant-design/icons'
import { useContext, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useRevalidator } from 'react-router'
import { api, ApiError, describeFailure } from '~/lib/api'
import { useT } from '~/lib/i18n'
import type { ForkOrigin } from '~/lib/types'
import { IconButton } from '../common/IconButton'
import { MessageErrorContext } from './types'

export function useForkReply(sessionId?: string | null, afterSeq?: number) {
  const { t } = useT()
  const onError = useContext(MessageErrorContext)
  const { message } = App.useApp()
  const navigate = useNavigate()
  const revalidator = useRevalidator()
  const location = useLocation()
  const scope = useMemo(() => ({ sessionId, afterSeq }),
    [sessionId, afterSeq, location.key, location.pathname, location.search, location.hash])
  const currentScope = useRef<typeof scope | null>(null)
  useLayoutEffect(function guardForkLifetime() {
    currentScope.current = scope
    return function detachForkLifetime() { currentScope.current = null }
  }, [scope])
  const [pendingScope, setPendingScope] = useState<typeof scope | null>(null)
  const pending = pendingScope === scope
  const request = useRef<{ scope: typeof scope; id: string } | null>(null)
  const inFlight = useRef<typeof scope | null>(null)
  const fork = async (beforeNavigate?: () => void) => {
    if (!sessionId || afterSeq == null) return
    const isCurrent = () => currentScope.current === scope
    if (!isCurrent() || inFlight.current === scope) return
    if (!preserveComposerDraft(sessionId)) {
      message.info(t.chat.forkUploadPending)
      return
    }
    inFlight.current = scope
    setPendingScope(scope)
    if (request.current?.scope !== scope) {
      request.current = { scope, id: clientId() }
    }
    try {
      const child = await api.forkSession(
        sessionId,
        afterSeq,
        request.current.id,
        // Detached failures must not reach another chat's global reporter.
        { silent: true }
      )
      if (!isCurrent()) return
      revalidator.revalidate()
      if (!isCurrent()) return
      beforeNavigate?.()
      navigate(
        `/projects/${encodeURIComponent(child.project_id!)}/sessions/${encodeURIComponent(child.id)}`,
        { state: { focusComposer: true } }
      )
    } catch (error) {
      if (!isCurrent()) return
      if (onError) onError(error)
      else message.error(error instanceof ApiError ? describeFailure(error, t.errors) : t.chat.forkFailed)
    } finally {
      if (isCurrent()) {
        inFlight.current = null
        setPendingScope(null)
      }
    }
  }
  return { pending, fork }
}

export function ForkReplyButton({
  sessionId,
  afterSeq
}: {
  sessionId: string
  afterSeq: number
}) {
  const { t } = useT()
  const { pending, fork } = useForkReply(sessionId, afterSeq)
  return (
    <Tooltip title={t.chat.forkReply}>
      <IconButton
        size="sm"
        aria-label={t.chat.forkReply}
        icon={<BranchesOutlined className="text-sm" />}
        loading={pending}
        disabled={pending}
        onClick={() => void fork()}
        className="text-msa-text-3 hover:!text-msa-text-1"
      />
    </Tooltip>
  )
}

export function ForkDivider({ origin }: { origin: ForkOrigin }) {
  const { t } = useT()
  const label = t.chat.forkFrom.replace('{title}', origin.title)
  return (
    <div
      className="my-4 flex w-full items-center gap-3 text-xs text-msa-text-3"
      data-fork-origin={origin.session_id}
    >
      <span className="h-px min-w-4 flex-1 bg-msa-line-1" />
      {origin.available ? (
        <Link
          className="max-w-[75%] truncate text-msa-text-3 hover:text-msa-text-brand1"
          title={label}
          to={`/projects/${encodeURIComponent(origin.project_id)}/sessions/${encodeURIComponent(origin.session_id)}?at=${origin.assistant_seq}`}
        >
          {label}
        </Link>
      ) : (
        <span
          className="max-w-[75%] truncate"
          title={`${label} · ${t.chat.forkSourceDeleted}`}
        >
          {label} · {t.chat.forkSourceDeleted}
        </span>
      )}
      <span className="h-px min-w-4 flex-1 bg-msa-line-1" />
    </div>
  )
}
