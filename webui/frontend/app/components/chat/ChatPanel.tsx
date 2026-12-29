import { App } from 'antd'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useBackgroundRevalidate } from '~/lib/serverEvents'
import { Composer } from '~/components/common/Composer'
import type { ContextActivity } from '~/components/common/ContextMeter'
import { isTurnInterrupted, latestForkPoint } from '~/components/messages/turnSplit'
import { CompactionDock } from '~/components/messages/CompactionStatus'
import { ApiError, api, describeFailure } from '~/lib/api'
import { dispatchUrlChange, dispatchSessionDone, dispatchSessionStarted, dispatchWorkspaceChanged, useOnWorkspaceChanged } from '~/lib/events'
import { useT } from '~/lib/i18n'
import { useHydrated } from '~/lib/useHydrated'
import { useAuth } from '~/lib/auth'
import { recordLastAppRoute } from '~/lib/lastAppRoute'
import { preserveComposerDraft, readComposerDraft, recoverFailedInput, saveComposerDraft } from '~/lib/composerDraft'
import { conversationMessages, useSessionChat, type PendingInput } from '~/lib/sessionChat'
import { ArtifactDeletedProvider } from '~/lib/workspaceFiles'
import { MessageList, type MessageListHandle } from '~/components/messages/MessageList'
import { MessageListSkeleton } from '~/components/messages/MessageListSkeleton'
import { MessageNavRail } from '~/components/messages/MessageNavRail'
import type { AgentInput, AgentMessage, ChatFileRef, MessageSegment } from '~/lib/agentProvider'
import type { Artifact, SessionPlan, SessionPlanTask, ReasoningEffort } from '~/lib/types'
import type { ArtifactRef, OnOpenStep, OnOpenFile } from '~/components/messages/types'
import type { ThinkingFile, ThinkingState, ThinkingTask } from '~/components/common/Composer'

const RECONNECT_NOTICE_DELAY_MS = 10_000

export type { ArtifactRef }

export interface ChatComposerCtx {
  onError: (error: unknown, source?: 'submit') => void
  refreshMessages: () => void
  onContextActivityChange: (activity: ContextActivity) => void
  submit: (
    text: string,
    files?: ChatFileRef[],
    segments?: MessageSegment[],
    modelId?: string,
    reasoningEffort?: ReasoningEffort,
    delivery?: 'queue' | 'steer'
  ) => Promise<void>
  loading: boolean
  isEmpty: boolean
  abort: () => void
  /** Update the project context (only meaningful when sessionId is null). */
  setProjectOverride: (projectId: string | null) => void
  /** Live thinking state derived from the latest assistant message. */
  thinking: ThinkingState | null
  pendingInputs: PendingInput[]
  forkAfterSeq?: number
  onInputPromoted: (item: PendingInput) => void
  turnId: string | null
  /** Jump the message list to the latest message (e.g. when the user types). */
  scrollToBottom: () => void
}

interface ChatPanelProps {
  sessionId: string | null
  prepareExecutionMode?: () => Promise<'standard' | 'decision'>
  prepareModel?: () => Promise<{ modelId: string; reasoningEffort?: ReasoningEffort }>
  projectId: string | null
  onProjectChange?: (projectId: string | null) => void
  /**
   * Whether the workspace rail is open in side-by-side (lg) mode. When true
   * the content column narrows to w-[80%]; otherwise it fills the width
   * (w-full). Its width transition is kept in sync with the rail's own width
   * animation (same 300ms cubic-bezier) so the combined motion — this
   * percentage shrinking × the section being squeezed — stays continuous and
   * strictly monotonic (no brief grow).
   */
  workspaceOpen?: boolean
  /** Fired when a step card is clicked (host opens the workspace rail). */
  onOpenStep?: OnOpenStep
  /** Fired when a user-attached file card is clicked (host opens the rail and
   * selects that workspace file). */
  onOpenFile?: OnOpenFile
  renderWelcome?: (ctx: ChatComposerCtx) => React.ReactNode
  renderSender?: (ctx: ChatComposerCtx) => React.ReactNode
  autoSubmitInputs?: AgentInput[]
  newDraftKey?: string
  /**
   * History messages to seed the message list with when entering an existing
   * session. Re-seeded whenever the session (or its loaded history) changes.
   */
  initialMessages?: AgentMessage[]
  /**
   * The session's todo plan resolved by the route loader, used to seed the
   * pinned plan box on the SSR first paint so it doesn't flicker in after a
   * client fetch. Refreshed client-side on mount / submit / stream updates.
   */
  initialPlan?: SessionPlan | null
  /** Session artifacts from the route loader, so the composer file list is
   * present in the SSR first paint instead of popping in after a fetch. */
  initialArtifacts?: Artifact[]
  /**
   * Whether this session has a turn in flight (continued in the background
   * after its viewer left). Triggers an immediate live re-attach on mount so
   * the in-progress answer streams in instead of a blank assistant area.
   */
  initialRunning?: boolean
  /**
   * Fired when the backend has created the session for a homepage new chat
   * (early `session` frame). The URL is switched via replaceState WITHOUT a
   * router navigation (so the live stream isn't interrupted), which means the
   * host must be told explicitly to leave "new chat" mode — hiding the project
   * picker and revealing the project workspace.
   */
  onSessionStarted?: (sessionId: string, projectId: string) => void
}

/** Session artifacts → composer file-list rows (deleted ones keep a badge). */
function toThinkingFiles(artifacts: Artifact[]): ThinkingFile[] {
  return artifacts.map((a) => ({
    id: a.id,
    name: a.name || a.path.split('/').pop() || a.path,
    type: 'file' as const,
    path: a.path,
    deleted: a.deleted
  }))
}

/** Map the backend plan items (session todo plan) to composer thinking tasks. */
function toThinkingTasks(tasks: SessionPlanTask[]): ThinkingTask[] {
  return tasks.map((task) => ({
    id: task.id,
    label: task.label,
    status: task.status as ThinkingTask['status']
  }))
}

export function ChatPanel({
  sessionId, prepareModel, prepareExecutionMode, projectId, onProjectChange, workspaceOpen, onOpenStep, onOpenFile,
  renderWelcome, renderSender, autoSubmitInputs, initialMessages, initialPlan, initialArtifacts,
  initialRunning, onSessionStarted, newDraftKey = 'new-chat'
}: ChatPanelProps) {
  const { t } = useT()
  const { message: toast } = App.useApp()
  const { username } = useAuth()
  const revalidate = useBackgroundRevalidate()
  const hydrated = useHydrated()
  const listRef = useRef<MessageListHandle>(null)
  const scope = useMemo(() => ({ announcedSession: sessionId }), [sessionId, projectId])
  const currentScope = useRef(scope)
  currentScope.current = scope
  const [started, setStarted] = useState<{ scope: typeof scope; sessionId: string } | null>(null)
  const mounted = useRef(true)
  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])
  const sid = sessionId ?? (started?.scope === scope ? started.sessionId : null)
  const chat = useSessionChat(sessionId, initialMessages, projectId)
  const { state } = chat
  useEffect(() => {
    if (state.sessionCursor) revalidate()
  }, [state.sessionCursor, revalidate])
  const onError = useCallback((error: unknown, source?: 'submit') => {
    const reason = error instanceof ApiError ? describeFailure(error, t.errors)
      : error instanceof Error && error.message ? error.message : t.errors.requestFailed
    if (source === 'submit') {
      // Rejected submissions belong to the composer, never to the transcript.
      void toast.error(error instanceof ApiError && error.message.startsWith('Attachment is ')
        ? t.home.attachmentUnavailable : reason)
    } else chat.reportFailure(reason)
  }, [chat.reportFailure, t, toast])
  const items = useMemo(() => conversationMessages(state, chat.sending, chat.failures),
    [state, chat.sending, chat.failures])
  const [hasConversation, setHasConversation] = useState(false)
  useEffect(() => {
    if (state.history.length || state.active.length || state.pending.length) setHasConversation(true)
  }, [state.history.length, state.active.length, state.pending.length])
  const [stopping, setStopping] = useState(false)
  const [contextActivity, setContextActivity] = useState<ContextActivity>(null)
  // Stop can publish the terminal transcript before the meter poll returns.
  const recorded = contextActivity?.id && state.history.at(-1)?.message.parts?.some(
    part => part.kind === 'step' && part.step.kind === 'context_compaction'
      && part.step.meta.operation_id === contextActivity.id
  )
  const loading = state.running || state.stopping || stopping || (!state.history.length && !!initialRunning && !sid)
  // The first snapshot or begin event can itself be delayed by a disconnect.
  const waitingForReply = loading || (!state.cursor && !!initialRunning)
    || state.pending.some(input => input.dispatching && !input.held)
  const reconnecting = chat.connectionError && waitingForReply
  const [showReconnect, setShowReconnect] = useState(false)
  useEffect(() => {
    if (!reconnecting) {
      setShowReconnect(false)
      return
    }
    const timer = window.setTimeout(() => setShowReconnect(true), RECONNECT_NOTICE_DELAY_MS)
    return () => clearTimeout(timer)
  }, [sid, reconnecting])
  const [plan, setPlan] = useState<SessionPlan | null>(initialPlan ?? null)
  const [artifacts, setArtifacts] = useState<Artifact[]>(initialArtifacts ?? [])
  const refreshPlan = useCallback(() => {
    if (sid) void api.getSessionPlan(sid).then(value => {
      if (mounted.current && currentScope.current === scope) setPlan(value)
    }).catch(() => {})
  }, [sid, scope])
  const refreshArtifacts = useCallback(() => {
    if (sid) void api.listArtifacts(sid).then(value => {
      if (mounted.current && currentScope.current === scope) setArtifacts(value)
    }).catch(() => {})
  }, [sid, scope])
  useEffect(refreshPlan, [refreshPlan])
  useEffect(refreshArtifacts, [refreshArtifacts])
  const onWorkspaceChanged = useCallback((_created?: string[], refresh = true) => {
    if (refresh) refreshArtifacts()
  }, [refreshArtifacts])
  useOnWorkspaceChanged(onWorkspaceChanged, projectId ?? undefined)

  const latest = [...state.active].reverse().find(item => item.message.role === 'assistant')?.message
  const planTurn = latest ?? (!state.running
    ? [...state.history].reverse().find(item => item.message.role === 'assistant')?.message : undefined)
  const forkAfterSeq = waitingForReply ? undefined : latestForkPoint(items)
  const tasks = [...(planTurn?.parts ?? [])].reverse().find(part => part.kind === 'tasks')
  const thinking: ThinkingState | null = tasks || plan?.tasks.length || artifacts.length
    ? {
        tasks: tasks?.kind === 'tasks' ? tasks.tasks : toThinkingTasks(plan?.tasks ?? []),
        planActive: !!(state.running && (tasks || plan?.active)),
        planInterrupted: !!(!state.running && tasks && isTurnInterrupted(planTurn?.parts ?? [])),
        files: toThinkingFiles(artifacts)
      } : null
  const artifactDeleted = useMemo(() => new Map(artifacts.map(item => [item.path, !!item.deleted])), [artifacts])
  const filePaths = (latest?.parts ?? []).flatMap(part =>
    part.kind === 'step' && ['file_write', 'file_edit'].includes(part.step.kind)
      && !['running', 'skipped', 'error'].includes(String(part.step.meta.status))
      ? [String(part.step.meta.path ?? '')] : [])
  const fileSignature = filePaths.join('|')
  useEffect(() => {
    if (!fileSignature) return
    dispatchWorkspaceChanged(fileSignature.split('|'), projectId ?? undefined)
    const timer = setTimeout(refreshArtifacts, 400)
    return () => clearTimeout(timer)
  }, [fileSignature, projectId, refreshArtifacts])

  const wasRunning = useRef(false)
  const completedHistory = useRef(initialMessages?.length ?? 0)
  const [renderedScope, setRenderedScope] = useState(scope)
  if (renderedScope !== scope) {
    setRenderedScope(scope)
    setStarted(null)
    setHasConversation(false)
    setStopping(false)
    setContextActivity(null)
    setPlan(initialPlan ?? null)
    setArtifacts(initialArtifacts ?? [])
    wasRunning.current = false
    completedHistory.current = initialMessages?.length ?? 0
  }
  useEffect(() => {
    if (!sid) return
    if (state.running && !wasRunning.current) dispatchSessionStarted(sid)
    else if (!state.running && (wasRunning.current || state.history.length !== completedHistory.current)) {
      dispatchSessionDone(sid)
      revalidate()
      refreshPlan()
      refreshArtifacts()
      dispatchWorkspaceChanged(undefined, projectId ?? undefined)
    }
    wasRunning.current = state.running
    completedHistory.current = state.history.length
  }, [sid, projectId, state.running, state.history.length, refreshPlan, refreshArtifacts, revalidate])

  const handleSubmit = async (value: string, files?: ChatFileRef[], segments?: MessageSegment[],
    modelId?: string, reasoningEffort?: ReasoningEffort, delivery?: 'queue' | 'steer') => {
    const text = value.trim()
    if (!text && !files?.length && !segments?.length) return
    // Session model controls already persist selection. Steer never overrides
    // the active task's model; queued inputs keep their admission-time choice.
    const executionMode = await prepareExecutionMode?.()
    const selection = sid ? undefined : modelId ? { modelId, reasoningEffort } : await prepareModel?.()
    const receipt = await chat.submit({
      session_id: sid, project_id: projectId, delivery,
      execution_mode: sid ? undefined : executionMode,
      model_id: selection?.modelId, reasoning_effort: selection?.reasoningEffort,
      message: { role: 'user', content: segments?.length ? segments : text, files }
    })
    const sessionStarted = !sid && scope.announcedSession !== receipt.session_id
    if (sessionStarted) {
      scope.announcedSession = receipt.session_id
      // Admission binding must survive viewer unmount for later failure recovery.
      onSessionStarted?.(receipt.session_id, receipt.project_id)
    }
    if (!mounted.current || currentScope.current !== scope) return
    if (sessionStarted) {
      preserveComposerDraft(newDraftKey)
      const draft = readComposerDraft(newDraftKey)
      if (draft) saveComposerDraft(receipt.session_id, draft)
      setStarted({ scope, sessionId: receipt.session_id })
      window.history.replaceState(window.history.state, '',
        `/projects/${receipt.project_id}/sessions/${receipt.session_id}`)
      recordLastAppRoute(window.location.pathname + window.location.search)
      dispatchUrlChange()
      revalidate()
    }
    refreshPlan()
  }

  const stop = async () => {
    if (!sid || stopping) return
    setStopping(true)
    try { await api.interruptChat(sid, state.turn_id) }
    catch (error) { onError(error) }
    finally {
      if (mounted.current && currentScope.current === scope) { setStopping(false); chat.refresh() }
    }
  }

  const autoSent = useRef(false)
  const submitPrefill = async (input: AgentInput) => {
    const { message, model_id, reasoning_effort, delivery } = input
    try {
      await handleSubmit(typeof message.content === 'string' ? message.content : '', message.files,
        Array.isArray(message.content) ? message.content : undefined, model_id, reasoning_effort, delivery)
    } catch (error) {
      recoverFailedInput(scope.announcedSession ?? newDraftKey, username, input)
      if (mounted.current && currentScope.current === scope) onError(error, 'submit')
    }
  }
  useEffect(() => {
    if (autoSent.current || !autoSubmitInputs?.length) return
    autoSent.current = true
    autoSubmitInputs.forEach(input => { void submitPrefill(input) })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoSubmitInputs])

  const isEmpty = !!renderWelcome && !hasConversation && !items.length
    && !state.pending.length && !loading
  const [columnMotion, setColumnMotion] = useState({ isEmpty, workspaceOpen, animate: true })
  if (columnMotion.isEmpty !== isEmpty || columnMotion.workspaceOpen !== workspaceOpen) {
    setColumnMotion({ isEmpty, workspaceOpen, animate: columnMotion.isEmpty === isEmpty })
  }
  const widthTransitionCls = columnMotion.animate
    ? 'motion-safe:transition-[width] motion-safe:duration-[var(--chat-column-duration)]' : ''
  const ctx: ChatComposerCtx = {
    refreshMessages: chat.refresh, onContextActivityChange: setContextActivity,
    submit: handleSubmit, onError, loading, isEmpty, forkAfterSeq,
    abort: () => { void stop() }, setProjectOverride: onProjectChange ?? (() => {}), thinking,
    pendingInputs: chat.pendingInputs, onInputPromoted: chat.onInputPromoted, turnId: state.turn_id,
    scrollToBottom: () => listRef.current?.scrollToBottom()
  }
  const columnCls = `mx-auto flex w-full max-w-full flex-col ${widthTransitionCls} ${workspaceOpen ? 'xl:w-[calc(100cqw-var(--chat-rail-width)-72px)]' : 'xl:w-[calc((100cqw-72px)*0.8)]'}`
  const senderColumnCls = isEmpty
    ? `mx-auto flex w-full flex-col ${widthTransitionCls} ease-[cubic-bezier(0.4,0,0.2,1)] ${workspaceOpen ? 'max-w-[900px] xl:w-[calc(100cqw-var(--chat-rail-width)-48px)]' : 'xl:max-w-[900px] xl:w-[calc((100cqw-48px)*0.8)]'}`
    : columnCls
  return (
    <div className={`flex min-h-0 flex-1 flex-col ${isEmpty ? 'rounded-[16px] bg-msa-fill-0' : 'py-[14px]'}`}>
      <div className={`relative min-h-0 flex-1 flex-col px-4 sm:px-9 ${isEmpty ? 'hidden' : 'flex'}`}>
        {hydrated && !isEmpty && <MessageNavRail items={items} listRef={listRef} />}
        <div className={`${columnCls} min-h-0 flex-1`}>
          <CompactionDock
            activity={recorded || state.running ? null : contextActivity}
            stopping={stopping || state.stopping}
          >
            {hydrated ? <ArtifactDeletedProvider value={artifactDeleted}>
              <MessageList ref={listRef} items={items} sessionId={sid}
                onOpenStep={onOpenStep} onOpenFile={onOpenFile} onError={onError} />
            </ArtifactDeletedProvider> : <MessageListSkeleton items={items} />}
          </CompactionDock>
        </div>
      </div>
      <div className={`px-4 ${isEmpty ? 'flex min-h-0 flex-1 flex-col justify-center sm:px-[24px]' : 'shrink-0 sm:px-9'}`}>
        <div className={senderColumnCls}>
          {isEmpty && renderWelcome?.(ctx)}
          {reconnecting && showReconnect && <p role="status" className="mb-2 text-xs text-msa-text-3">
            {t.followUp.reconnecting}
          </p>}
          {renderSender ? renderSender(ctx) : <Composer sessionId={sid} draftKey={sid ?? newDraftKey}
            onContextActivityChange={setContextActivity} onContextComplete={chat.refresh}
            onSubmit={handleSubmit} onError={onError} loading={loading} forkAfterSeq={forkAfterSeq} onCancel={() => void stop()}
            thinking={thinking} pendingInputs={chat.pendingInputs} onInputPromoted={chat.onInputPromoted} turnId={state.turn_id} />}
        </div>
      </div>
    </div>
  )
}
