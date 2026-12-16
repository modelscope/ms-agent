import { useLocation } from 'react-router'
import { ForkReplyButton, ForkDivider } from './ForkActions'
import { Bubble } from '@ant-design/x'
import { Tooltip } from 'antd'
import { CheckOutlined } from '@ant-design/icons'
import {
  type ComponentRef,
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useRef,
  useState
} from 'react'
import { useT } from '~/lib/i18n'
import type { AgentMessage } from '~/lib/agentProvider'
import { AssistantMessage } from './AssistantMessage'
import { ManualCompaction } from './CompactionStatus'
import { isAutoCompactionStop, splitTurn, type TurnSplit } from './turnSplit'
import { UserBubble } from './UserBubble'
import { MessageErrorContext, type OnOpenStep, type OnOpenFile } from './types'
import { IconButton } from '../common/IconButton'
import DownloadIcon from '~/assets/icons/download.svg?react'
import CopyIcon from '~/assets/icons/copy.svg?react'
import './MessageList.css'

export interface ChatMessageItem {
  id: string
  message: AgentMessage
  status: string
}

/** Copy-reply action: on success the icon flips to a check for a moment
 * instead of raising a toast — feedback stays inside the bubble footer.
 * (CheckOutlined: no in-house check glyph asset yet, the established
 * fallback.) */
function CopyReplyButton({ text }: { text: string }) {
  const { t } = useT()
  const [copied, setCopied] = useState(false)
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  useEffect(
    () => () => {
      if (timerRef.current) clearTimeout(timerRef.current)
    },
    []
  )
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      if (timerRef.current) clearTimeout(timerRef.current)
      timerRef.current = setTimeout(() => setCopied(false), 2000)
    } catch {
      /* clipboard blocked (insecure context) — ignore */
    }
  }
  return (
    <Tooltip title={copied ? t.chat.copied : t.chat.copyReply}>
      <IconButton
        size="sm"
        icon={
          copied ? (
            <CheckOutlined className="text-sm !text-msa-green-5" />
          ) : (
            <CopyIcon className="h-5 w-5" />
          )
        }
        className="text-msa-text-3 hover:!text-msa-text-1"
        onClick={() => void copy()}
      />
    </Tooltip>
  )
}

/** Imperative handle so the host (ChatPanel) can jump the list to the latest
 * message — e.g. the moment the user starts typing in the composer. */
export interface MessageListHandle {
  scrollToBottom: () => void
  /** Bring one message to the top of the viewport, by its item key (the message
   * navigator's jump). */
  scrollToKey: (key: string) => void
  /** Bubble.List's built-in scroll box, for hosts that need to READ the reading
   * position (the navigator's active tick). Null until the list commits it. */
  getScrollBox: () => HTMLElement | null
}

interface BubbleContent {
  turn?: TurnSplit
  message: AgentMessage
  streaming: boolean
  /** Item key, echoed into the bubble's DOM so the message navigator can find
   * this turn when it tracks the reading position. */
  id: string
}

// Bubble.List owns the scroll container and automatic following.
export const MessageList = forwardRef<
  MessageListHandle,
  {
    items: ChatMessageItem[]
    /** Backend session id, threaded to the plan chip (null until the first
     * turn of a brand-new chat has created the session). */
    sessionId?: string | null
    onOpenStep?: OnOpenStep
    onOpenFile?: OnOpenFile
    onError?: (error: unknown) => void
  }
>(function MessageList({ items, sessionId, onOpenStep, onOpenFile, onError }, ref) {
  const { t } = useT()
  const listRef = useRef<ComponentRef<typeof Bubble.List>>(null)
  const [showScrollDown, setShowScrollDown] = useState(false)

  // `key` is Bubble.List's own item lookup: it resolves the bubble's DOM node
  // internally and scrollIntoViews it, which keeps the column-reverse viewport's
  // negative-scrollTop arithmetic inside the component instead of spreading a
  // hand-rolled offset calculation into the navigator.
  const scrollToKey = useCallback((key: string) => {
    if (!listRef.current?.scrollBoxNativeElement) return
    listRef.current.scrollTo({
      key,
      block: 'start',
      behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches
        ? 'instant'
        : 'smooth'
    })
  }, [])

  const scrollToBottom = useCallback((behavior: ScrollBehavior = 'smooth') => {
    const box = listRef.current?.scrollBoxNativeElement
    if (!box) return
    // The list's API interrupts smooth bottom scrolling when streaming content resizes.
    box.scrollTo({
      top: 0,
      behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches
        ? 'instant'
        : behavior
    })
  }, [])

  // Stable identity: the navigator holds this in an effect dependency.
  const getScrollBox = useCallback(
    () => listRef.current?.scrollBoxNativeElement ?? null,
    []
  )

  useImperativeHandle(
    ref,
    () => ({
      scrollToBottom,
      scrollToKey,
      getScrollBox
    }),
    [scrollToBottom, scrollToKey, getScrollBox]
  )

  const location = useLocation()
  const jumpedTo = useRef('')
  useEffect(() => {
    const at = new URLSearchParams(location.search).get('at')
    const target = `${sessionId}:${at}`
    if (at === null || jumpedTo.current === target) return
    const item = items.find(({ message }) => message.logSeq === Number(at))
    if (!item) return
    const frame = requestAnimationFrame(() => {
      scrollToKey(item.id)
      jumpedTo.current = target
    })
    return () => cancelAnimationFrame(frame)
  }, [items, sessionId, location.search, scrollToKey])

  // Watch Bubble.List's built-in scroll-box. It uses a column-reverse viewport,
  // so scrollTop is 0 at the visual bottom and grows negative when scrolling up
  // to read history; show the button once we move away from the bottom.
  useEffect(() => {
    const box = listRef.current?.scrollBoxNativeElement
    if (!box) return
    const onScroll = () => setShowScrollDown(Math.abs(box.scrollTop) > 120)
    onScroll()
    box.addEventListener('scroll', onScroll, { passive: true })
    return () => box.removeEventListener('scroll', onScroll)
  }, [items])

  // The newest assistant bubble in the list — its copy button stays visible;
  // all earlier replies only reveal theirs on hover.
  const latestAssistantId = [...items]
    .reverse()
    .find(({ message }) => message.role === 'assistant')?.id

  const bubbleItems = items.flatMap(({ id, message, status }) => {
    const inFlight = status === 'loading' || status === 'updating'
    const turn = message.role === 'assistant' && message.parts?.length
      ? splitTurn(message.parts, inFlight)
      : undefined
    const interrupted = turn?.interrupted
    // An automatic compression interrupted by Stop already marks the exact
    // stop point. Keep the usual footer for unrelated interruptions.
    const showInterrupted = interrupted && message.parts?.some(p => p.kind === 'interrupted')
      && !message.parts.some(isAutoCompactionStop)
    // Copy target: the reply's FINAL summary only (the text after the
    // "processed" fold) — mid-turn narration folded into the accordion is
    // process detail, not the answer. Parts-less messages (error/fallback)
    // copy their plain content; an interrupted turn has no summary → no button.
    const copyText =
      message.role === 'assistant' && !inFlight
        ? message.parts?.length
          ? (turn?.summary?.text ?? '').trim()
          : (message.content || '').trim()
        : ''
    // Only the LATEST reply keeps its copy button always visible; history
    // replies reveal it on bubble hover (CSS: .msgl-copy-hover).
    const isLatestReply = id === latestAssistantId
    const reply = {
      key: id,
      role: message.role,
      content: {
        message,
        turn,
        streaming: inFlight,
        id
      } satisfies BubbleContent,
      footer:
        copyText || showInterrupted || message.forkOrigin || (message.forkAfterSeq != null && !interrupted) ? (
          <div className="w-full">
            <div className="flex w-full items-center justify-between">
              <span className={`inline-flex items-center gap-1 ${isLatestReply ? '' : 'msgl-copy-hover'}`}>
                {copyText && <CopyReplyButton text={copyText} />}
                {sessionId && message.forkAfterSeq != null && !inFlight && !interrupted && (
                  <ForkReplyButton sessionId={sessionId} afterSeq={message.forkAfterSeq} />
                )}
              </span>
              {showInterrupted && (
                <span className="inline-flex items-center gap-1.5 text-xs text-msa-text-3">
                  {t.chat.interrupted}
                </span>
              )}
            </div>
            {message.forkOrigin && <ForkDivider origin={message.forkOrigin} />}
          </div>
        ) : undefined
    }
    // These are display-only events. Copy and fork stay with the reply, and
    // no synthetic chat messages enter the session or the model context.
    if (!turn?.trailingNotices.length) return [reply]
    const actions = turn.trailingNotices.map(({ step }, index) => ({
      key: `compression-${step.meta.operation_id ?? `${id}-${index}`}`,
      role: 'compression',
      content: step.meta
    }))
    return turn.summary || turn.processParts.length ? [reply, ...actions] : actions
  })

  return (
    <MessageErrorContext.Provider value={onError}>
      <div className="relative flex min-h-0 flex-1 flex-col">
        <Bubble.List
          ref={listRef}
          autoScroll
          className="min-h-0 flex-1"
          role={{
            user: {
              placement: 'end',
              contentRender: (content: BubbleContent) => (
                <UserBubble
                  id={content.id}
                  message={content.message}
                  onOpenFile={onOpenFile}
                />
              ),
              classNames: {
                root: 'px-0',
                // 38px for a single line: 8px padding + 22px line box + 8px.
                content: 'min-h-[38px] py-2'
              }
            },
            compression: {
              placement: 'start',
              variant: 'borderless',
              classNames: { body: 'w-full', root: 'px-0' },
              contentRender: (meta: Record<string, unknown>) => <ManualCompaction meta={meta} />
            },
            assistant: {
              placement: 'start',
              variant: 'borderless',
              classNames: {
                body: 'w-full',
                root: 'px-0'
              },
              contentRender: (content: BubbleContent) => (
                <AssistantMessage
                  message={content.message}
                  turn={content.turn}
                  streaming={content.streaming}
                  sessionId={sessionId}
                  onOpenStep={onOpenStep}
                  onOpenFile={onOpenFile}
                />
              )
            }
          }}
          items={bubbleItems}
        />
        {showScrollDown && (
          <Tooltip title={t.chat.backToBottom} placement="left">
            <IconButton
              onClick={() => scrollToBottom('smooth')}
              className="absolute bottom-5 right-5 z-10 !rounded-full"
              variant="tonal"
              icon={<DownloadIcon className="h-5 w-5" />}
            ></IconButton>
          </Tooltip>
        )}
      </div>
    </MessageErrorContext.Provider>
  )
})
