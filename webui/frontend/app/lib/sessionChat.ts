import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, api, describeFailure } from './api'
import { useT } from './i18n'
import { dispatchSessionInputsChanged } from './events'
import { applyChunk, assertChatStream, historyToAgentMessages } from './agentProvider'
import type { AgentChunk, AgentInput, AgentMessage, HistoryMessage, MessageSegment } from './agentProvider'
import type { ChatMessageItem } from '~/components/messages/MessageList'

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

export function failureMessages(text: string, message?: AgentInput['message']): ChatMessageItem[] {
  const items: ChatMessageItem[] = []
  if (message) {
    const { content, files } = message
    items.push({ id: 'failed-input', status: 'error', message: {
      role: 'user', content: typeof content === 'string' ? content
        : content.filter(segment => segment.type === 'text').map(segment => segment.text).join('\n'),
      segments: Array.isArray(content) ? content : undefined, files
    } })
  }
  items.push({ id: 'request-error', status: 'error', message: applyChunk({ role: 'assistant', content: '' },
    { type: 'error', content: '', meta: { message: text, recoverable: false } }) })
  return items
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
  if (chunk.type === 'session') return state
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
  if (event.type === 'snapshot') {
    const next = { ...initialChatState(historyToAgentMessages(event.history)),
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
  let createdSession: string | null = null
  let waiting: { signature: string; request: AgentInput }[] = []
  const publish = () => { if (isAlive()) onSending(waiting.map(item => item.request)) }
  const submit = (request: AgentInput): Promise<InputReceipt> => {
    const signature = JSON.stringify(request)
    const storageKey = `msa:input:${request.session_id ?? `new:${request.project_id ?? ''}`}`
    let cached: { signature: string; request: AgentInput } | null = null
    if (!waiting.length) {
      try { cached = JSON.parse(sessionStorage.getItem(storageKey) ?? 'null') }
      catch { /* Storage may be disabled; in-view retries still deduplicate. */ }
    }
    const item = { signature, request: cached?.signature === signature ? cached.request
      : { ...request, input_id: crypto.randomUUID(), expected_turn_id: getState().turn_id } }
    waiting.push(item)
    publish()
    // Serialize admission, not execution: preparation latency must not reorder inputs.
    const task = tail.then(async () => {
      if (!isAlive()) throw new Error('View closed')
      if (!item.request.session_id && createdSession) {
        item.request = { ...item.request, session_id: createdSession }
        publish()
      }
      try { sessionStorage.setItem(storageKey, JSON.stringify(item)) } catch { /* optional */ }
      try {
        while (isAlive()) {
          try {
            const receipt = await api.submitInput(item.request)
            createdSession = receipt.session_id
            if (isAlive()) onReceipt(receipt)
            try { sessionStorage.removeItem(storageKey) } catch { /* optional */ }
            return receipt
          } catch (error) {
            if (isChatRequestRejected(error)) {
              try { sessionStorage.removeItem(storageKey) } catch { /* optional */ }
              throw error
            }
            await new Promise(resolve => setTimeout(resolve, 1500))
          }
        }
        throw new Error('View closed')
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

export function useSessionChat(sessionId: string | null, seed: AgentMessage[] = []) {
  const { t } = useT()
  const errorsRef = useRef(t.errors)
  errorsRef.current = t.errors
  const [state, setState] = useState(() => initialChatState(seed))
  const [generation, setGeneration] = useState(0)
  const [createdSessionId, setCreatedSessionId] = useState<string | null>(null)
  const synchronizedSession = useRef<string | null>(null)
  const sid = sessionId ?? createdSessionId
  const [sending, setSending] = useState<AgentInput[]>([])
  const [failures, setFailures] = useState<ChatMessageItem[]>([])
  const reportFailure = useCallback((text: string, message?: AgentInput['message']) => {
    const id = crypto.randomUUID()
    if (alive.current) setFailures(previous => [...previous,
      ...failureMessages(text, message).map(item => ({ ...item, id: `${id}-${item.id}` }))])
  }, [])
  const [connectionError, setConnectionError] = useState(false)
  const stateRef = useRef(state)
  stateRef.current = state
  const alive = useRef(true)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  const submitter = useRef<ReturnType<typeof createInputSubmitter> | null>(null)
  if (!submitter.current) submitter.current = createInputSubmitter({
    getState: () => stateRef.current, isAlive: () => alive.current, onSending: setSending,
    onReceipt: receipt => {
      synchronizedSession.current = receipt.session_id
      setCreatedSessionId(receipt.session_id)
      setState(previous => acknowledgeInput(previous, receipt.input))
    }
  })

  useEffect(() => {
    if (sid && synchronizedSession.current === sid)
      dispatchSessionInputsChanged({ sessionId: sid, status: conversationPendingStatus(state.pending) })
  }, [sid, state.pending])

  useEffect(() => {
    if (!sid) return
    const abort = new AbortController()
    let cursor = ''
    let raf = 0
    let fallback = 0
    let batch: ConversationEvent[] = []
    const flush = () => {
      raf = 0
      clearTimeout(fallback)
      if (!batch.length || abort.signal.aborted) return
      const events = batch
      batch = []
      cursor = events[events.length - 1].cursor
      synchronizedSession.current = sid
      setState(previous => events.reduce(reduceConversation, previous))
    }
    const consume = async () => {
      while (!abort.signal.aborted) {
        try {
          const response = await assertChatStream(await fetch(`/api/chat/sessions/${sid}/events`, {
            signal: abort.signal, headers: cursor ? { 'Last-Event-ID': cursor } : {}
          }))
          setConnectionError(false)
          const reader = response.body!.getReader()
          const decoder = new TextDecoder()
          let buffer = ''
          try {
            while (!abort.signal.aborted) {
              const { value, done } = await reader.read()
              if (done) break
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
          } finally { reader.releaseLock() }
          flush()
          if (!abort.signal.aborted) setConnectionError(true)
        } catch (error) {
          if (abort.signal.aborted) break
          flush()
          if (isChatRequestRejected(error)) {
            setConnectionError(false)
            reportFailure(describeFailure(error, errorsRef.current))
            break
          }
          setConnectionError(true)
        }
        if (!abort.signal.aborted) await new Promise<void>(resolve => {
          const timer = setTimeout(done, 1500)
          function done() { clearTimeout(timer); abort.signal.removeEventListener('abort', done); resolve() }
          abort.signal.addEventListener('abort', done, { once: true })
        })
      }
    }
    void consume()
    return () => { abort.abort(); cancelAnimationFrame(raf); clearTimeout(fallback) }
  }, [sid, generation])

  const submit = useCallback((request: AgentInput): Promise<InputReceipt> => {
    setState(previous => ({ ...previous, failure: undefined }))
    return submitter.current!.submit(request)
  }, [])

  const onInputPromoted = useCallback((input: PendingInput) => {
    if (alive.current) setState(previous => acknowledgePromotion(previous, input))
  }, [])

  return { state, sessionId: sid, pendingInputs: conversationPendingInputs(state, sending), submit, sending,
    settled: submitter.current.settled, failures, reportFailure, connectionError, onInputPromoted,
    refresh: useCallback(() => setGeneration(value => value + 1), []) }
}
