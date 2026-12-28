import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ApiError, api, describeFailure } from './api'
import { useT } from './i18n'
import { dispatchSessionInputsChanged, dispatchSessionWaitingChanged } from './events'
import type { SessionWaitingStatus } from './events'
import { applyChunk, assertChatStream, historyToAgentMessages } from './agentProvider'
import type { AgentChunk, AgentInput, AgentMessage, HistoryMessage, MessageSegment } from './agentProvider'
import type { ChatMessageItem } from '~/components/messages/MessageList'

const STREAM_RETRY_MS = 1500

export interface PendingInput {
  input_id: string
  request: AgentInput
  delivery: 'queue' | 'steer'
  revision: number
  state: 'pending' | 'delivered' | 'cancelled'
  held: string | null
  dispatching: boolean
  submitted_at?: number
  error?: string
}

export interface ConversationState {
  pending: PendingInput[]
  running: boolean
  stopping: boolean
  turn_id: string | null
}

export interface InputReceipt extends ConversationState {
  cursor: string
  session_id: string
  project_id: string
  input: PendingInput
}

export interface ConversationEvent extends Partial<ConversationState> {
  type: 'snapshot' | 'state' | 'begin' | 'chunk' | 'failure'
  cursor: string
  history?: HistoryMessage[]
  frames?: AgentChunk[]
  elapsed_ms?: number
  chunk?: AgentChunk
  message?: string
}

export interface ChatState extends ConversationState {
  cursor?: string
  sessionCursor?: string
  history: ChatMessageItem[]
  active: ChatMessageItem[]
  origin?: number
  failure?: string
}

export function initialChatState(messages: AgentMessage[] = []): ChatState {
  return {
    history: messages.map((message, i) => ({ id: message.messageId ?? `history-${i}`, message, status: 'success' })),
    active: [], pending: [], running: false, stopping: false, turn_id: null
  }
}

export function failureMessages(text: string): ChatMessageItem[] {
  return [{ id: 'request-error', status: 'error', message: applyChunk({ role: 'assistant', content: '' },
    { type: 'error', content: '', meta: { message: text, recoverable: false } }) }]
}

export function conversationPendingInputs(state: ChatState, sending: readonly AgentInput[] = []): PendingInput[] {
  let pending = state.pending
  for (const [index, request] of sending.entries()) {
    if (!request.input_id || (request.delivery === 'steer' && !!state.turn_id && !state.stopping)
      || (!index && !state.stopping && !pending.length && !(state.running
        && (request.expected_turn_id === state.turn_id || state.active.length > 0)))
      || pending.some(item => item.input_id === request.input_id)
      || [...state.history, ...state.active].some(item => item.id === request.input_id)) continue
    pending = [...pending, { input_id: request.input_id, request, delivery: 'queue',
      revision: 0, state: 'pending', held: pending.find(item => item.held)?.held ?? null, dispatching: false }]
  }
  return pending
}

export function conversationPendingStatus(inputs: readonly PendingInput[]): 'queued' | 'paused' | null {
  if (inputs.some(item => item.held)) return 'paused'
  return inputs.some(item => !item.dispatching && item.submitted_at === undefined) ? 'queued' : null
}

export function conversationWaitingStatus(state: ChatState): SessionWaitingStatus['status'] {
  if (!state.running || state.stopping) return null
  let question = false
  for (const item of state.active) {
    for (const part of item.message.parts ?? []) {
      if (part.kind !== 'step') continue
      const { kind, meta } = part.step
      if (meta.state !== 'pending' || !meta.request_id || !meta.session_id) continue
      if (kind !== 'question') return 'permission'
      question = true
    }
  }
  return question ? 'question' : null
}

export function conversationMessages(state: ChatState, sending: readonly AgentInput[] = [], failures: ChatMessageItem[] = []): ChatMessageItem[] {
  const items = [...state.history, ...state.active]
  const ids = new Set(items.map(item => item.id))
  const pending = conversationPendingInputs(state, sending)
  const submitted = pending.filter(item => (item.dispatching || item.submitted_at !== undefined) && !item.held && !ids.has(item.input_id))
    .sort((a, b) => (a.submitted_at ?? 0) - (b.submitted_at ?? 0))
  for (const item of submitted) {
    const { content, files } = item.request.message
    items.push({ id: item.input_id, status: 'success', message: {
      messageId: item.input_id, role: 'user',
      content: typeof content === 'string' ? content : content.filter(segment => segment.type === 'text').map(segment => segment.text).join('\n'),
      segments: Array.isArray(content) ? content : undefined, files
    } })
  }
  for (const request of sending) {
    if (!request.input_id || ids.has(request.input_id)
      || pending.some(item => item.input_id === request.input_id)) continue
    const { content, files } = request.message
    items.push({ id: request.input_id, status: 'success', message: {
      messageId: request.input_id, role: 'user',
      content: typeof content === 'string' ? content : content.filter(segment => segment.type === 'text').map(segment => segment.text).join('\n'),
      segments: Array.isArray(content) ? content : undefined, files
    } })
  }
  const awaiting = items.at(-1)
  if (awaiting?.message.role === 'user' && !ids.has(awaiting.id) && !state.stopping && !state.failure
    && !state.active.some(item => item.message.role === 'assistant' && ['loading', 'updating'].includes(item.status))) {
    items.push({ id: `${awaiting.id}-processing`, status: 'loading', message: {
      role: 'assistant', content: '', turnStartedAt: state.running ? state.origin : undefined
    } })
  }
  if (state.failure) items.push(...failureMessages(state.failure).map(item => ({ ...item, id: 'conversation-error' })))
  items.push(...failures)
  return items
}

export function acknowledgeInput(state: ChatState, input: PendingInput): ChatState {
  if (input.state !== 'pending' || state.pending.some(item => item.input_id === input.input_id)
    || [...state.history, ...state.active].some(item => item.id === input.input_id)) return state
  return { ...state, pending: [...state.pending, input] }
}

export function acknowledgePromotion(state: ChatState, input: PendingInput): ChatState {
  const previous = state.pending.find(item => item.input_id === input.input_id)
  if (!previous || previous.revision >= input.revision) return state
  const pending = state.pending.map(item => item.input_id === input.input_id ? input : item)
  return { ...state, pending: input.delivery === 'queue'
    ? [input, ...pending.filter(item => item.input_id !== input.input_id)] : pending }
}

function chunkState(state: ChatState, chunk: AgentChunk): ChatState {
  const meta = chunk.meta ?? {}
  if (chunk.type === 'session') return { ...state, sessionCursor: state.cursor }
  if (chunk.type === 'turn') {
    const elapsed = Number(meta.elapsed_ms ?? 0)
    const origin = Date.now() - elapsed
    return { ...state, origin, active: state.active.map(item =>
      item.message.role === 'assistant' && item.status !== 'success'
        ? { ...item, message: { ...item.message, turnStartedAt: origin } } : item) }
  }
  if (chunk.type === 'input') {
    const input = meta.message as AgentInput['message']
    const id = String(meta.input_id)
    if (state.active.some(item => item.id === id)) return state
    const content = input.content
    const user: AgentMessage = {
      messageId: id, turnId: String(meta.turn_id), role: 'user',
      content: typeof content === 'string' ? content : content.filter(s => s.type === 'text').map(s => s.text).join('\n'),
      segments: Array.isArray(content) ? content as MessageSegment[] : undefined,
      files: input.files
    }
    const active = state.active.map(item => item.status === 'loading' || item.status === 'updating'
      ? { ...item, status: 'success' } : item)
    active.push({ id, message: user, status: 'success' }, {
      id: String(meta.segment_id), status: 'loading', message: {
        role: 'assistant', content: '', turnId: String(meta.turn_id),
        messageId: String(meta.segment_id), turnStartedAt: state.origin
      }
    })
    return { ...state, active, pending: state.pending.filter(item => item.input_id !== id) }
  }
  const active = [...state.active]
  if (!active.length || active[active.length - 1].message.role !== 'assistant') {
    active.push({ id: `${state.turn_id}-assistant`, status: 'loading',
      message: { role: 'assistant', content: '', turnStartedAt: state.origin } })
  }
  const last = active[active.length - 1]
  active[active.length - 1] = { ...last, message: applyChunk(last.message, chunk),
    status: chunk.type === 'done' ? 'success' : 'updating' }
  return { ...state, active }
}

/** One reducer for live delivery, reconnect replay and full snapshots. */
export function reduceConversation(state: ChatState, event: ConversationEvent): ChatState {
  state = { ...state, cursor: event.cursor }
  if (event.type === 'snapshot') {
    const next = { ...initialChatState(historyToAgentMessages(event.history)), cursor: event.cursor,
      pending: event.pending ?? [], running: !!event.running,
      stopping: !!event.stopping, turn_id: event.turn_id ?? null }
    return (event.frames ?? []).reduce(chunkState, next)
  }
  if (event.type === 'state') return { ...state,
    pending: event.pending ?? state.pending, running: !!event.running,
    stopping: !!event.stopping, turn_id: event.turn_id ?? null }
  if (event.type === 'begin') return { ...state, active: [], running: true,
    turn_id: event.turn_id ?? null,
    origin: event.elapsed_ms != null ? Date.now() - event.elapsed_ms : undefined, failure: undefined }
  if (event.type === 'chunk' && event.chunk) return chunkState(state, event.chunk)
  if (event.type === 'failure') return { ...state, failure: event.message }
  return state
}

export function isChatRequestRejected(error: unknown): error is ApiError {
  return error instanceof ApiError && [error.status, error.code].some(code =>
    code >= 400 && code < 500 && ![408, 429].includes(code))
}

export function createInputSubmitter({ getState, isAlive, onSending, onReceipt }: {
  getState: () => ChatState
  isAlive: () => boolean
  onSending: (inputs: AgentInput[]) => void
  onReceipt: (receipt: InputReceipt) => void
}) {
  let tail: Promise<unknown> = Promise.resolve()
  let binding: {
    projectId: AgentInput['project_id']
    sessionId: AgentInput['session_id']
    createdSession: string | null
    createdProject: string | null
    firstInput?: { id: string; cursor: string }
  } | null = null
  let waiting: { request: AgentInput }[] = []
  const publish = () => { if (isAlive()) onSending(waiting.map(item => item.request)) }
  const submit = (request: AgentInput): Promise<InputReceipt> => {
    // Queued inputs retain their lifetime's binding across project/session switches.
    if (!binding || ((binding.projectId ?? null) !== (request.project_id ?? null)
      && !(binding.projectId == null && request.project_id === binding.createdProject
        && request.session_id === binding.createdSession))
      || ((binding.sessionId ?? null) !== (request.session_id ?? null)
        && !(binding.createdSession && request.session_id === binding.createdSession))) {
      binding = { projectId: request.project_id, sessionId: request.session_id, createdSession: null, createdProject: null }
    }
    const target = binding
    const state = getState()
    // Only a synchronized idle view ends the burst. An old snapshot or the
    // creation receipt alone cannot tell us the task has finished.
    if (target.firstInput && state.cursor && !waiting.length && !state.pending.length
      && !state.running && !state.stopping && !state.turn_id) {
      const [epoch, sequence] = state.cursor.split(':')
      const [initialEpoch, initialSequence] = target.firstInput.cursor.split(':')
      if (epoch !== initialEpoch || Number(sequence) >= Number(initialSequence))
        target.firstInput = undefined
    }
    const item = { request: { ...request, input_id: crypto.randomUUID(), expected_turn_id: state.turn_id } }
    waiting.push(item)
    publish()
    // Submitted inputs outlive the view. Only UI callbacks stop on unmount;
    // admission and retries must finish in order, even after navigation.
    const task = tail.then(async () => {
      if (target.createdSession && (!item.request.session_id || item.request.session_id === target.createdSession)) {
        const { model_id, reasoning_effort, ...followup } = item.request
        item.request = { ...followup, session_id: target.createdSession,
          ...(followup.expected_turn_id == null && target.firstInput ? { expected_input_id: target.firstInput.id } : {}) }
        publish()
      }
      try {
        while (true) {
          try {
            const receipt = await api.submitInput(item.request)
            if (!target.sessionId && !target.createdSession) {
              target.createdSession = receipt.session_id
              target.createdProject = receipt.project_id
            }
            if (target.createdSession && !target.firstInput && item.request.expected_turn_id == null)
              target.firstInput = { id: receipt.input.input_id, cursor: receipt.cursor }
            if (isAlive()) onReceipt(receipt)
            return receipt
          } catch (error) {
            if (isChatRequestRejected(error)) throw error
            await new Promise(resolve => setTimeout(resolve, 1500))
          }
        }
      } finally {
        waiting = waiting.filter(input => input !== item)
        publish()
      }
    })
    tail = task.catch(() => {})
    return task
  }
  const settled = async () => {
    let last: Promise<unknown>
    do { last = tail; await last } while (last !== tail)
  }
  return { submit, settled }
}

export function useSessionChat(sessionId: string | null, seed: AgentMessage[] = [], projectId: string | null = null) {
  const currentScope = useRef({ sessionId, projectId,
    createdSession: null as string | null, createdProject: null as string | null })
  if ((currentScope.current.projectId !== projectId
    && !(currentScope.current.projectId === null && projectId === currentScope.current.createdProject
      && sessionId === currentScope.current.createdSession)) || (currentScope.current.sessionId !== sessionId
    && (sessionId === null || currentScope.current.createdSession !== sessionId))) {
    currentScope.current = { sessionId, projectId, createdSession: null, createdProject: null }
  } else {
    currentScope.current.sessionId = sessionId
    currentScope.current.projectId = projectId
  }
  const scope = currentScope.current
  const [renderedScope, setRenderedScope] = useState(scope)
  const { t } = useT()
  const errorsRef = useRef(t.errors)
  errorsRef.current = t.errors
  const [state, setState] = useState(() => initialChatState(seed))
  const [generation, setGeneration] = useState(0)
  const [createdSessionId, setCreatedSessionId] = useState<string | null>(null)
  const synchronizedSession = useRef<string | null>(null)
  const sid = sessionId ?? (renderedScope === scope ? createdSessionId : null)
  const [sending, setSending] = useState<AgentInput[]>([])
  const [failures, setFailures] = useState<ChatMessageItem[]>([])
  const reportFailure = useCallback((text: string) => {
    const id = crypto.randomUUID()
    if (alive.current && currentScope.current === scope) setFailures(previous => [...previous,
      ...failureMessages(text).map(item => ({ ...item, id: `${id}-${item.id}` }))])
  }, [scope])
  const [connectionError, setConnectionError] = useState(false)
  const stateRef = useRef(state)
  stateRef.current = state
  const alive = useRef(true)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  if (renderedScope !== scope) {
    // Reset before committing the new scope; never render A's receipt/session in B.
    setRenderedScope(scope)
    setState(initialChatState(seed))
    setCreatedSessionId(null)
    setSending([])
    setFailures([])
    setConnectionError(false)
    synchronizedSession.current = null
  }
  const submitter = useMemo(() => createInputSubmitter({
    getState: () => currentScope.current === scope ? stateRef.current : initialChatState(),
    isAlive: () => alive.current && currentScope.current === scope,
    onSending: setSending,
    onReceipt: receipt => {
      scope.createdSession = receipt.session_id
      scope.createdProject = receipt.project_id
      synchronizedSession.current = receipt.session_id
      setCreatedSessionId(receipt.session_id)
      setState(previous => acknowledgeInput(previous, receipt.input))
    }
  }), [scope])

  useEffect(() => {
    if (sid && synchronizedSession.current === sid)
      dispatchSessionInputsChanged({ sessionId: sid, status: conversationPendingStatus(state.pending) })
  }, [sid, state.pending])

  const waitingStatus = conversationWaitingStatus(state)
  const waitingSession = synchronizedSession.current === sid ? sid : null
  useEffect(() => {
    if (waitingSession)
      dispatchSessionWaitingChanged({ sessionId: waitingSession, status: waitingStatus })
  }, [waitingSession, waitingStatus])

  useEffect(() => {
    if (!sid) return
    const abort = new AbortController()
    const isCurrent = () => !abort.signal.aborted && alive.current && currentScope.current === scope
    let cursor = ''
    let raf = 0
    let fallback = 0
    let batch: ConversationEvent[] = []
    const flush = () => {
      raf = 0
      clearTimeout(fallback)
      if (!batch.length || !isCurrent()) return
      const events = batch
      batch = []
      cursor = events[events.length - 1].cursor
      synchronizedSession.current = sid
      setState(previous => isCurrent() ? events.reduce(reduceConversation, previous) : previous)
    }
    const consume = async () => {
      while (!abort.signal.aborted) {
        try {
          const response = await assertChatStream(await fetch(`/api/chat/sessions/${sid}/events`, {
            signal: abort.signal, headers: cursor ? { 'Last-Event-ID': cursor } : {}
          }))
          if (!isCurrent()) { await response.body?.cancel(); break }
          const reader = response.body!.getReader()
          const decoder = new TextDecoder()
          let buffer = ''
          // An empty 200 followed by EOF is still a disconnect. A healthy
          // subscription with an up-to-date cursor may have nothing to replay.
          let stable: number | undefined = window.setTimeout(connected, STREAM_RETRY_MS)
          function connected() {
            clearTimeout(stable)
            stable = undefined
            if (isCurrent()) setConnectionError(false)
          }
          try {
            while (!abort.signal.aborted) {
              const { value, done } = await reader.read()
              if (done) break
              if (stable !== undefined) connected()
              buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n')
              let split: number
              while ((split = buffer.indexOf('\n\n')) >= 0) {
                const frame = buffer.slice(0, split)
                buffer = buffer.slice(split + 2)
                const data = frame.split('\n').filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n')
                if (!data) continue
                batch.push(JSON.parse(data) as ConversationEvent)
                if (!raf) {
                  raf = requestAnimationFrame(flush)
                  // Browsers suspend rAF in background tabs. Keep that viewer
                  // current without retaining an entire task's token events.
                  fallback = window.setTimeout(() => { cancelAnimationFrame(raf); flush() }, 100)
                }
              }
            }
          } finally {
            clearTimeout(stable)
            reader.releaseLock()
          }
          flush()
        } catch (error) {
          if (!isCurrent()) break
          flush()
          if (isChatRequestRejected(error)) {
            setConnectionError(false)
            reportFailure(describeFailure(error, errorsRef.current))
            break
          }
        }
        if (!isCurrent()) break
        setConnectionError(true)
        await new Promise<void>(resolve => {
          const timer = setTimeout(done, STREAM_RETRY_MS)
          function done() { clearTimeout(timer); abort.signal.removeEventListener('abort', done); resolve() }
          abort.signal.addEventListener('abort', done, { once: true })
        })
      }
    }
    void consume()
    return () => { abort.abort(); cancelAnimationFrame(raf); clearTimeout(fallback) }
  }, [sid, generation, scope])

  const submit = useCallback((request: AgentInput): Promise<InputReceipt> => {
    if (!alive.current || currentScope.current !== scope)
      return Promise.reject(new ApiError(errorsRef.current.requestFailed, 409, 409))
    setState(previous => ({ ...previous, failure: undefined }))
    return submitter.submit(request)
  }, [submitter, scope])

  const onInputPromoted = useCallback((input: PendingInput) => {
    if (alive.current && currentScope.current === scope)
      setState(previous => acknowledgePromotion(previous, input))
  }, [scope])

  return { state, sessionId: sid, pendingInputs: conversationPendingInputs(state, sending), submit, sending,
    settled: submitter.settled, failures, reportFailure, connectionError, onInputPromoted,
    refresh: useCallback(() => {
      if (alive.current && currentScope.current === scope) setGeneration(value => value + 1)
    }, [scope]) }
}
