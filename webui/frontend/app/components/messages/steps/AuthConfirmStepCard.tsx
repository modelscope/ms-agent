import { Typography } from 'antd'
import { useContext, useEffect, useState } from 'react'
import { MsaButton } from '~/components/common/MsaButton'
import { api } from '~/lib/api'
import { useT } from '~/lib/i18n'
import { useCollapseTransition } from '../useCollapseTransition'
import { deniedNote } from '../authOutcome'
import type { AgentStep } from '~/lib/agentProvider'
import { MessageErrorContext } from '../types'
import { InlineCode, stepTitleLine } from '../InlineCode'
import { StepWaitingBadge } from './StepCardShell'
import InvokeIcon from '~/assets/icons/invoke.svg?react'
import ArrowDownIcon from '~/assets/icons/arrow-down.svg?react'
import SpinnerIcon from '~/assets/icons/generating.svg?react'

type AuthState = 'pending' | 'approved' | 'rejected' | 'cancelled'

/**
 * Authorization confirm card: renders as a tool-call accordion showing the
 * tool name and parameters, with approve/reject buttons when pending.
 *
 * The `desc` field from the backend is formatted as "tool_name {args_json}".
 * We parse it to show structured UI (same accordion style as ToolCallStepCard).
 */
export function AuthConfirmStepCard({
  step,
  isLast
}: {
  step: AgentStep
  /** Expanded while it's the message's last part; auto-collapses after. */
  isLast?: boolean
}) {
  const { t } = useT()
  const onError = useContext(MessageErrorContext)
  const metaState = (step.meta.state as AuthState) ?? 'pending'
  const [localState, setLocalState] = useState<AuthState | null>(null)
  const state = metaState !== 'pending' ? metaState : localState ?? metaState
  const [busy, setBusy] = useState(false)
  const [expanded, setExpanded] = useState(
    (isLast ?? false) || metaState === 'pending'
  )
  const { animating, onTransitionEnd } = useCollapseTransition(expanded)

  // Auto-collapse once newer parts arrive — except while pending (buttons
  // must stay visible for the user to decide).
  useEffect(() => {
    if (!isLast && state !== 'pending') setExpanded(false)
  }, [isLast, state])

  const desc = String(step.meta.desc ?? '')
  const requestId = String(step.meta.request_id ?? '')
  const sessionId = String(step.meta.session_id ?? '')

  // Approved and still waiting for the tool's result step to replace this card:
  // the header's spinner (in place of the authorize glyph) carries that state, so
  // resolving the ask doesn't reflow the card the way a footer row would.
  const waiting = state === 'pending' && !!requestId && !!sessionId
  const executing = state === 'approved' && !!requestId

  // Parse "tool_name {args_json}" from desc
  const firstBrace = desc.indexOf('{')
  const toolName = firstBrace > 0 ? desc.slice(0, firstBrace).trim() : desc
  const argsRaw = firstBrace > 0 ? desc.slice(firstBrace) : ''
  let argsFormatted = argsRaw
  try {
    if (argsRaw) argsFormatted = JSON.stringify(JSON.parse(argsRaw), null, 2)
  } catch {
    // Keep raw if not valid JSON
  }

  const resolve = async (action: 'allow_once' | 'allow_always' | 'deny') => {
    const next: AuthState = action === 'deny' ? 'rejected' : 'approved'
    if (!requestId || !sessionId) {
      setState(next)
      return
    }
    setBusy(true)
    try {
      // allow_always: the SDK also records the tool into the project's
      // permission memory (.ms_agent/permission_memory.json), so future calls
      // of the same tool skip the ask entirely.
      const { resolved } = await api.resolvePermission(
        {
          session_id: sessionId,
          request_id: requestId,
          action
        },
        { silent: !!onError }
      )
      if (resolved) setState(next)
    } catch (error) {
      onError?.(error)
    } finally {
      setBusy(false)
    }
  }

  const setState = (next: AuthState) => {
    setLocalState(next)
    // Also write into the part's meta so the streaming layer can see the
    // decision: agentProvider merges the tool's RESULT step into this card
    // (approved → replace in place; rejected → drop the errored result step).
    step.meta.state = next
  }

  return (
    <div className="w-full overflow-hidden rounded-xl border border-msa-line-1 bg-msa-fill-1">
      {/* Header */}
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        className="flex w-full items-center gap-2 border-none px-3 py-2 text-left transition-colors outline-none cursor-pointer bg-msa-fill-1"
      >
        {/* The SAME glyph the finished tool-call card uses: one tool call keeps
            one identity from the ask through to its result. (It used to switch to
            an authorize glyph here, whose box outline read as the terminal icon.)
            Swapped for the spinner once approved — the decision is made, the tool
            is running. */}
        {executing ? (
          <SpinnerIcon
            aria-hidden
            className="h-4 w-4 shrink-0 animate-spin text-msa-text-brand1"
          />
        ) : (
          <span className="flex h-4 w-4 shrink-0 items-center justify-center text-msa-text-3">
            <InvokeIcon className="h-5 w-5" />
          </span>
        )}
        <Typography.Text
          className={`${stepTitleLine} !text-sm !text-msa-text-1`}
        >
          <span className="align-middle">
            {step.meta.source === 'mcp'
              ? t.chat.stepInvokeMcp
              : t.chat.stepInvokeTool}
          </span>{' '}
          <InlineCode>{toolName}</InlineCode>
        </Typography.Text>
        {waiting && <StepWaitingBadge />}
        {executing && (
          <span className="shrink-0 text-xs text-msa-text-3">
            {t.chat.authExecuting}
          </span>
        )}
        {state === 'rejected' && (
          <span className="shrink-0 text-xs text-msa-text-3">
            {deniedNote(t, step.meta)}
          </span>
        )}
        {state === 'cancelled' && (
          <span className="shrink-0 text-xs text-msa-text-3">
            {t.chat.authCancelled}
          </span>
        )}
        <ArrowDownIcon
          className={`h-3.5 w-3.5 shrink-0 text-msa-text-3 transition-transform duration-200 ${
            expanded ? 'rotate-180' : ''
          }`}
        />
      </button>

      {/* Body: animated accordion */}
      <div
        className={`grid duration-200 ease-in-out ${
          animating ? 'transition-[grid-template-rows]' : ''
        }`}
        style={{ gridTemplateRows: expanded ? '1fr' : '0fr' }}
        onTransitionEnd={onTransitionEnd}
      >
        <div className="overflow-hidden">
          <div className="border-t border-msa-line-1 px-3 py-2 space-y-2">
            {/* Arguments */}
            {argsFormatted && (
              <div>
                <div className="mb-1 text-xs font-medium text-msa-text-3">
                  {t.chat.detailArguments}
                </div>
                <pre className="m-0 max-h-[200px] overflow-y-auto whitespace-pre-wrap break-all rounded-lg bg-msa-fill-0 p-2 font-mono text-xs leading-relaxed text-msa-text-2">
                  {argsFormatted}
                </pre>
              </div>
            )}

            {/* Authorization state: deny / always allow (persisted) / allow once */}
            {state === 'pending' && (
              <div className="flex justify-end gap-2 pt-1">
                <MsaButton
                  variant="outlined"
                  disabled={busy}
                  onClick={() => resolve('deny')}
                >
                  {t.chat.authReject}
                </MsaButton>
                <MsaButton
                  variant="outlined"
                  disabled={busy}
                  onClick={() => resolve('allow_always')}
                >
                  {t.chat.authApproveAlways}
                </MsaButton>
                <MsaButton
                  variant="primary"
                  disabled={busy}
                  onClick={() => resolve('allow_once')}
                >
                  {t.chat.authApprove}
                </MsaButton>
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}
