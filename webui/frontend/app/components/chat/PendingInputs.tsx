import { Button, Tooltip } from 'antd'
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState
} from 'react'
import { createPortal } from 'react-dom'
import { api } from '~/lib/api'
import { useT } from '~/lib/i18n'
import { useHydrated } from '~/lib/useHydrated'
import type { PendingInput } from '~/lib/sessionChat'
import { IconButton } from '~/components/common/IconButton'
import { AnimatedHeight } from '~/components/common/AnimatedHeight'
import EditIcon from '~/assets/icons/edit.svg?react'
import {
  ArrowUpOutlined as InsertIcon,
  HolderOutlined as DragIcon
} from '@ant-design/icons'
import CloseIcon from '~/assets/icons/close.svg?react'
import './PendingInputs.css'

export function PendingInputs({
  sessionId,
  inputs: pendingInputs,
  turnId,
  compact = false,
  disabled = false,
  promoteDisabled = false,
  onEdit,
  onPromoted,
  onError
}: {
  sessionId: string | null
  inputs: PendingInput[]
  turnId: string | null
  compact?: boolean
  disabled?: boolean
  promoteDisabled?: boolean
  onEdit: (item: PendingInput) => Promise<void>
  onPromoted?: (item: PendingInput) => void
  onError: (error: unknown) => void
}) {
  const inputs = useMemo(
    () =>
      pendingInputs.filter(
        (item) =>
          (!item.dispatching && item.submitted_at === undefined) || item.held
      ),
    [pendingInputs]
  )
  const [exitInputs, setExitInputs] = useState(inputs)
  if (inputs.length && exitInputs !== inputs) setExitInputs(inputs)
  const visibleInputs = inputs.length ? inputs : exitInputs
  const hydrated = useHydrated()
  const { t } = useT()
  const [busy, setBusy] = useState(false)
  const acting = useRef(false)
  const [dragging, setDragging] = useState<string | null>(null)
  const draggingInput = useRef<string | null>(null)
  const [dragPreview, setDragPreview] = useState<{
    source: PendingInput[]
    items: PendingInput[]
  } | null>(null)
  const [dragPoint, setDragPoint] = useState<{
    x: number
    y: number
    width: number
  } | null>(null)
  const pointerStart = useRef<{
    id: string
    pointerId: number
    x: number
    y: number
    offsetX: number
    offsetY: number
    width: number
  } | null>(null)
  const dragDestination = useRef<number | null>(null)
  const displayedInputs =
    dragPreview?.source === inputs ? dragPreview.items : inputs
  const listRef = useRef<HTMLDivElement>(null)
  const contentRef = useRef<HTMLDivElement>(null)
  const rowPositions = useRef(new Map<string, number>())
  const rowAnimations = useRef(new Map<string, Animation>())
  const reorderable =
    inputs.length > 1 && !pendingInputs.some((item) => !item.revision)
  useLayoutEffect(
    function animateLayout() {
      const list = listRef.current
      const content = contentRef.current
      const reducedMotion = window.matchMedia(
        '(prefers-reduced-motion: reduce)'
      ).matches
      const nextPositions = new Map<string, number>()
      const rows = [
        ...(list?.querySelectorAll<HTMLElement>('.pi-row') ?? [])
      ].map((row) => ({
        row,
        id: row.dataset.inputId!,
        top: row.offsetTop,
        translation: rowAnimations.current.has(row.dataset.inputId!)
          ? new DOMMatrixReadOnly(getComputedStyle(row).transform).m42
          : 0
      }))
      for (const { row, id, top, translation } of rows) {
        const previousTop = rowPositions.current.get(id)
        nextPositions.set(id, top)
        if (previousTop === top && !reducedMotion) continue
        rowAnimations.current.get(id)?.cancel()
        rowAnimations.current.delete(id)
        if (reducedMotion || previousTop === undefined) continue
        const animation = row.animate(
          [
            { transform: `translateY(${previousTop + translation - top}px)` },
            { transform: 'translateY(0)' }
          ],
          { duration: 200, easing: 'cubic-bezier(0.2, 0, 0, 1)' }
        )
        rowAnimations.current.set(id, animation)
        animation.onfinish = () => {
          if (rowAnimations.current.get(id) === animation)
            rowAnimations.current.delete(id)
        }
      }
      for (const [id, animation] of rowAnimations.current) {
        if (!nextPositions.has(id)) {
          animation.cancel()
          rowAnimations.current.delete(id)
        }
      }
      rowPositions.current = nextPositions
      if (list && content) {
        list.style.height = `${Math.min(
          content.offsetHeight,
          parseFloat(getComputedStyle(list).maxHeight)
        )}px`
      }
      if (
        disabled ||
        !reorderable ||
        (dragPreview && dragPreview.source !== inputs) ||
        (draggingInput.current && !nextPositions.has(draggingInput.current))
      ) {
        pointerStart.current = null
        draggingInput.current = null
        dragDestination.current = null
        setDragging(null)
        setDragPoint(null)
        setDragPreview(null)
      }
    },
    [displayedInputs, inputs, visibleInputs, reorderable, dragPreview, disabled, compact]
  )
  useLayoutEffect(
    () => () => {
      rowAnimations.current.forEach((animation) => animation.cancel())
    },
    []
  )
  const held = visibleInputs.some((item) => item.held)
  const locked = disabled || busy || !sessionId || !inputs.length
  const act = async (action: () => Promise<unknown>) => {
    if (disabled || !sessionId || acting.current) return false
    acting.current = true
    setBusy(true)
    try {
      await action()
      return true
    } catch (cause) {
      onError(cause)
      return false
    } finally {
      acting.current = false
      setBusy(false)
    }
  }
  const move = (id: string, to: number) => {
    const from = inputs.findIndex((item) => item.input_id === id)
    if (from < 0 || to < 0 || to >= inputs.length || from === to) return
    const next = [...inputs]
    const [item] = next.splice(from, 1)
    next.splice(to, 0, item)
    let index = 0
    const ordered = pendingInputs.map((item) =>
      (item.dispatching || item.submitted_at !== undefined) && !item.held
        ? item
        : next[index++]
    )
    return act(() =>
      api.reorderInputs(
        sessionId!,
        ordered.map((item) => ({
          input_id: item.input_id,
          revision: item.revision
        }))
      )
    )
  }
  const previewAt = useCallback(
    (x: number, y: number) => {
      const id = draggingInput.current
      const list = listRef.current
      if (!id || !list || locked) return
      const rect = list.getBoundingClientRect()
      if (x < rect.left || x > rect.right || y < rect.top || y > rect.bottom)
        return
      // Hit-test settled layout, not the rows' animated transforms.
      const rows = [...list.querySelectorAll<HTMLElement>('.pi-row')].sort(
        (a, b) => a.offsetTop - b.offsetTop
      )
      const origin = rect.top - list.scrollTop - rows[0].offsetTop
      let to = 0
      for (let i = 1; i < rows.length; i++) {
        if (
          Math.abs(y - origin - rows[i].offsetTop - rows[i].offsetHeight / 2) <
          Math.abs(y - origin - rows[to].offsetTop - rows[to].offsetHeight / 2)
        )
          to = i
      }
      if (dragDestination.current === to) return
      const from = inputs.findIndex((input) => input.input_id === id)
      if (from < 0) return
      const next = [...inputs]
      const [moving] = next.splice(from, 1)
      next.splice(to, 0, moving)
      dragDestination.current = to
      setDragPreview({ source: inputs, items: next })
    },
    [inputs, locked]
  )
  useEffect(() => {
    if (!dragging || !dragPoint) return
    let frame: number
    const scroll = () => {
      const list = listRef.current
      const start = pointerStart.current
      if (!list || !start || !draggingInput.current) return
      const x = dragPoint.x + start.offsetX
      const y = dragPoint.y + start.offsetY
      const rect = list.getBoundingClientRect()
      if (
        x >= rect.left &&
        x <= rect.right &&
        y >= rect.top - 24 &&
        y <= rect.bottom + 24
      ) {
        const previous = list.scrollTop
        list.scrollTop += y < rect.top + 24 ? -8 : y > rect.bottom - 24 ? 8 : 0
        if (list.scrollTop !== previous)
          previewAt(x, Math.max(rect.top, Math.min(rect.bottom, y)))
      }
      frame = requestAnimationFrame(scroll)
    }
    frame = requestAnimationFrame(scroll)
    return () => cancelAnimationFrame(frame)
  }, [dragging, dragPoint, previewAt])
  const finishDrag = (save: boolean) => {
    const id = draggingInput.current
    const to = dragDestination.current
    const saved =
      save && reorderable && !locked && id && to !== null
        ? move(id, to)
        : undefined
    if (saved)
      void saved.then((success) => {
        if (!success) setDragPreview(null)
      })
    else setDragPreview(null)
    pointerStart.current = null
    draggingInput.current = null
    dragDestination.current = null
    setDragging(null)
    setDragPoint(null)
  }
  const dragged = inputs.find((item) => item.input_id === dragging)
  const dragContent =
    dragged &&
    (typeof dragged.request.message.content === 'string'
      ? dragged.request.message.content
      : dragged.request.message.content
          .map((segment) =>
            segment.type === 'text'
              ? segment.text
              : `/${segment.name || segment.id}`
          )
          .join(' '))
  const hasDragContent = !!dragContent?.trim()
  const dragFileNames = dragged?.request.message.files
    ?.map((file) => `[${file.name}]`)
    .join(' ')
  if (!visibleInputs.length) return null
  return (
    <AnimatedHeight
      open={inputs.length > 0}
      animateOnMount={hydrated}
      onClosed={() => setExitInputs([])}
    >
    <section
      className={`pi-panel mx-3 rounded-t-3xl border border-b-0 border-msa-line-1 bg-msa-bg-1 px-4 pb-6 pt-2 text-sm ${compact ? '-mb-6' : '-mb-3'}`}
      aria-label={t.followUp.pendingTitle}
    >
      <div className="mb-2 flex min-h-6 flex-wrap items-center justify-between gap-2 text-sm text-msa-text-3">
        <span>
          {t.followUp.pendingTitle}
          {reorderable && (
            <span className="ml-1">（{t.followUp.reorderHint}）</span>
          )}
        </span>
        <span className="sr-only" role="status">
          {t.followUp.pending.replace('{count}', String(inputs.length))}
        </span>
        {held && (
          <div className="flex shrink-0 items-center gap-2">
            <span>{t.followUp.paused}</span>
            <Button
              type="text"
              size="small"
              disabled={locked}
              onClick={() => void act(() => api.resumeInputs(sessionId!))}
            >
              {t.followUp.resume}
            </Button>
          </div>
        )}
      </div>
      <div
        ref={listRef}
        role="list"
        className={`pi-list overflow-y-auto overscroll-contain ${compact ? 'max-h-[150px]' : 'max-h-[180px]'}`}
      >
        <div ref={contentRef} className="relative flex flex-col gap-1.5">
          {visibleInputs.map((item, index) => {
            const content =
              typeof item.request.message.content === 'string'
                ? item.request.message.content
                : item.request.message.content
                    .map((segment) =>
                      segment.type === 'text'
                        ? segment.text
                        : `/${segment.name || segment.id}`
                    )
                    .join(' ')
            const hasContent = content.trim().length > 0
            const fileNames = item.request.message.files
              ?.map((file) => `[${file.name}]`)
              .join(' ')
            return (
              <div
                key={item.input_id}
                role="listitem"
                tabIndex={reorderable ? 0 : undefined}
                aria-keyshortcuts={
                  reorderable ? 'Alt+ArrowUp Alt+ArrowDown' : undefined
                }
                aria-description={
                  reorderable
                    ? `${t.followUp.moveUp}: Alt+↑; ${t.followUp.moveDown}: Alt+↓`
                    : undefined
                }
                data-input-id={item.input_id}
                data-dragging={reorderable && dragging === item.input_id}
                style={
                  dragPreview?.source === inputs
                    ? {
                        order: displayedInputs.findIndex(
                          (input) => input.input_id === item.input_id
                        )
                      }
                    : undefined
                }
                className="pi-row relative grid shrink-0 grid-cols-[24px_minmax(0,1fr)] items-start gap-x-2 rounded-lg bg-msa-fill-2 px-3 py-1.5 text-msa-text-1"
                onKeyDown={(event) => {
                  if (event.key === 'Escape' && draggingInput.current) {
                    event.preventDefault()
                    finishDrag(false)
                    return
                  }
                  if (
                    (event.target !== event.currentTarget &&
                      !(event.target as HTMLElement).closest(
                        '.pi-drag-handle'
                      )) ||
                    !event.altKey ||
                    !reorderable ||
                    locked
                  )
                    return
                  if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
                    event.preventDefault()
                    void move(
                      item.input_id,
                      index + (event.key === 'ArrowUp' ? -1 : 1)
                    )
                  }
                }}
              >
                <IconButton
                  size="sm"
                  className={`pi-drag-handle text-msa-text-3 ${reorderable ? '' : 'invisible'}`}
                  disabled={locked || !reorderable}
                  aria-hidden={!reorderable}
                  aria-label={t.followUp.reorderHint}
                  aria-keyshortcuts="Alt+ArrowUp Alt+ArrowDown"
                  icon={<DragIcon className="text-base" />}
                  onPointerDown={(event) => {
                    if (
                      !reorderable ||
                      locked ||
                      !event.isPrimary ||
                      event.button !== 0
                    )
                      return
                    const rect = event.currentTarget
                      .closest('.pi-row')!
                      .getBoundingClientRect()
                    pointerStart.current = {
                      id: item.input_id,
                      pointerId: event.pointerId,
                      x: event.clientX,
                      y: event.clientY,
                      offsetX: event.clientX - rect.left,
                      offsetY: event.clientY - rect.top,
                      width: rect.width
                    }
                    event.currentTarget.setPointerCapture(event.pointerId)
                  }}
                  onPointerMove={(event) => {
                    const start = pointerStart.current
                    if (!start || start.pointerId !== event.pointerId || locked)
                      return
                    if (
                      !draggingInput.current &&
                      Math.hypot(
                        event.clientX - start.x,
                        event.clientY - start.y
                      ) < 4
                    )
                      return
                    event.preventDefault()
                    if (!draggingInput.current) {
                      draggingInput.current = start.id
                      dragDestination.current = index
                      setDragging(start.id)
                    }
                    setDragPoint({
                      x: event.clientX - start.offsetX,
                      y: event.clientY - start.offsetY,
                      width: start.width
                    })
                    previewAt(event.clientX, event.clientY)
                  }}
                  onPointerUp={(event) => {
                    if (pointerStart.current?.pointerId !== event.pointerId)
                      return
                    previewAt(event.clientX, event.clientY)
                    const list = listRef.current!
                    const rect = list.getBoundingClientRect()
                    finishDrag(
                      event.clientX >= rect.left &&
                        event.clientX <= rect.right &&
                        event.clientY >= rect.top &&
                        event.clientY <= rect.bottom
                    )
                    event.currentTarget.releasePointerCapture(event.pointerId)
                  }}
                  onPointerCancel={() => {
                    if (pointerStart.current) finishDrag(false)
                  }}
                  onLostPointerCapture={() => {
                    if (pointerStart.current) finishDrag(false)
                  }}
                />
                <div className="min-w-0">
                  <div className="flex min-h-6 min-w-0 items-center gap-2">
                    <p
                      className={`m-0 min-w-0 flex-1 truncate leading-6 ${hasContent ? '' : 'text-xs text-msa-text-3'}`}
                    >
                      {hasContent ? content : fileNames}
                    </p>
                    {item.error && (
                      <span
                        role="alert"
                        title={item.error}
                        className="max-w-[40%] truncate text-xs text-msa-text-3"
                      >
                        {item.error}
                      </span>
                    )}
                  </div>
                  {hasContent && fileNames && (
                    <p className="m-0 mt-1 truncate text-xs text-msa-text-3">
                      {fileNames}
                    </p>
                  )}
                </div>
                <div className="pi-actions flex items-center gap-2 text-msa-text-3">
                  <Tooltip title={t.followUp.insert}>
                    <IconButton
                      size="sm"
                      disabled={locked || !item.revision || promoteDisabled}
                      className="text-msa-text-3"
                      aria-label={t.followUp.insert}
                      icon={<InsertIcon className="text-base" />}
                      onClick={() =>
                        void act(async () => {
                          const state = await api.promoteInput(
                            sessionId!,
                            item.input_id,
                            item.revision,
                            turnId
                          )
                          const promoted = state.pending.find(
                            (input) => input.input_id === item.input_id
                          )
                          if (promoted) onPromoted?.(promoted)
                        })
                      }
                    />
                  </Tooltip>
                  <Tooltip title={t.followUp.edit}>
                    <IconButton
                      size="sm"
                      disabled={locked || !item.revision}
                      className="text-msa-text-3"
                      aria-label={t.followUp.edit}
                      icon={<EditIcon className="h-5 w-5" />}
                      onClick={() => void act(() => onEdit(item))}
                    />
                  </Tooltip>
                  <Tooltip title={t.followUp.withdraw}>
                    <IconButton
                      size="sm"
                      disabled={locked || !item.revision}
                      className="text-msa-text-3"
                      aria-label={t.followUp.withdraw}
                      icon={<CloseIcon className="h-4 w-4" />}
                      onClick={() =>
                        void act(() =>
                          api.withdrawInput(
                            sessionId!,
                            item.input_id,
                            item.revision
                          )
                        )
                      }
                    />
                  </Tooltip>
                </div>
              </div>
            )
          })}
        </div>
      </div>
      {dragged &&
        dragPoint &&
        createPortal(
          <div
            aria-hidden
            className="pi-drag-preview pointer-events-none fixed z-50 rounded-lg bg-msa-fill-2 px-3 py-1.5 text-sm text-msa-text-1 shadow-msa-s"
            style={{
              left: dragPoint.x,
              top: dragPoint.y,
              width: dragPoint.width
            }}
          >
            <p
              className={`m-0 min-h-6 truncate leading-6 ${hasDragContent ? '' : 'text-xs text-msa-text-3'}`}
            >
              {hasDragContent ? dragContent : dragFileNames}
            </p>
            {hasDragContent && dragFileNames && (
              <p className="m-0 mt-1 truncate text-xs text-msa-text-3">
                {dragFileNames}
              </p>
            )}
          </div>,
          document.body
        )}
    </section>
    </AnimatedHeight>
  )
}
