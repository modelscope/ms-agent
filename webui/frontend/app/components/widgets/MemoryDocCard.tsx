import { App, Button, Drawer, Segmented, Tooltip } from 'antd'
import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { CodeEditor } from '~/components/common/CodeEditor'
import { DeferredSkeleton } from '~/components/common/DeferredSkeleton'
import { EmptyState } from '~/components/common/EmptyState'
import { Markdown } from '~/components/common/Markdown'
import { api, ApiError } from '~/lib/api'
import { useOnProjectSettingsChanged } from '~/lib/events'
import { useT } from '~/lib/i18n'
import type { Project } from '~/lib/types'
import { WidgetCard } from './WidgetCard'
import MemoryIcon from '~/assets/icons/memory.svg?react'
import TerminalIcon from '~/assets/icons/terminal.svg?react'
import ViewIcon from '~/assets/icons/view.svg?react'

/** Which face of the draft the drawer shows: the editor or its rendered form. */
type DraftView = 'edit' | 'preview'

/**
 * Memory card for `memory_backend === 'file'`.
 *
 * That backend keeps memory as ONE markdown file (`MEMORY.md`) which the agent
 * reads every turn — not a list of rows. So the card previews the rendered
 * document and edits it wholesale in a drawer, instead of the read-only
 * per-row list the vector backend gets (see MemoryCard).
 */
export function MemoryDocCard({ project }: { project: Project }) {
  const { t } = useT()
  const { message, modal } = App.useApp()
  const confirmation = useRef<{ destroy: () => void } | null>(null)
  const [draftBase, setDraftBase] = useState('')
  const [content, setContent] = useState('')
  // Only a successful read (or write) makes the baseline authoritative.
  const [loaded, setLoaded] = useState(false)
  const [loadFailed, setLoadFailed] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [open, setOpen] = useState(false)
  const [draft, setDraft] = useState('')
  const [editingProjectId, setEditingProjectId] = useState<string | null>(null)
  const [view, setView] = useState<DraftView>('edit')
  const [saving, setSaving] = useState(false)
  const requestRevision = useRef(0)
  const requestEpoch = useRef(0)
  const activeProjectId = useRef<string | null>(null)
  const editRevision = useRef(0)
  const editorRevision = editRevision.current
  // A drawer lifetime is shorter than a write; reopening must not unlock it.
  const pendingWrites = useRef(new Set<string>())
  // Reset/Save stay disabled until the draft diverges from what is stored.
  const dirty = draft !== draftBase

  const memoryOn = project.memory_enabled

  const refresh = useCallback(() => {
    if (activeProjectId.current !== project.id) return
    const revision = ++requestRevision.current
    // Guarded here and not only by the early return further down: that return is
    // a RENDER decision, and effects run no matter what render produced. So a
    // memory-off project still fetched, and the request came back 400 (the
    // backend rejects every memory route for such a project) behind a card that
    // was already saying memory is off — an error in the console for an answer
    // the client had in hand.
    if (!memoryOn) return
    setRefreshing(true)
    api
      .getMemoryDoc(project.id, { silent: true, fresh: true })
      .then((d) => {
        if (requestRevision.current !== revision) return
        setContent(d.content ?? '')
        setLoaded(true)
        setLoadFailed(false)
      })
      .catch(() => {
        // Retain a known document; a failed first read is not an empty file.
        if (requestRevision.current === revision) setLoadFailed(true)
      })
      .finally(() => {
        if (requestRevision.current === revision) setRefreshing(false)
      })
  }, [project.id, memoryOn])

  useLayoutEffect(() => {
    setLoaded(false)
    setContent('')
    setDraft('')
    setDraftBase('')
    setEditingProjectId(null)
    setView('edit')
  }, [project.id])

  useLayoutEffect(() => {
    activeProjectId.current = memoryOn ? project.id : null
    setLoadFailed(false)
    setRefreshing(false)
    setOpen(false)
    setSaving(pendingWrites.current.has(project.id))
    refresh()
    return () => {
      activeProjectId.current = null
      confirmation.current?.destroy()
      confirmation.current = null
      editRevision.current++
      requestRevision.current++
      requestEpoch.current++
    }
  }, [refresh, project.id, memoryOn])
  // The document is also written from the chat side and by external API calls.
  // Listen for memory writes; project configuration changes flow through props.
  useOnProjectSettingsChanged(refresh, ['memory'], `project:${project.id}`)

  const openEditor = () => {
    if (!loaded || !memoryOn || activeProjectId.current !== project.id
      || editRevision.current !== editorRevision) return
    editRevision.current++
    setEditingProjectId(project.id)
    if (editingProjectId !== project.id || !dirty) {
      setDraft(content)
      setDraftBase(content)
    }
    setView('edit')
    setSaving(pendingWrites.current.has(project.id))
    setOpen(true)
  }

  const changeDraft = (next: string) => {
    if (!loaded || !memoryOn || !open || editingProjectId !== project.id
      || activeProjectId.current !== project.id
      || editRevision.current !== editorRevision) return
    editRevision.current++
    setDraft(next)
  }

  const resetDraft = () => {
    if (!loaded || !memoryOn || !open || activeProjectId.current !== project.id
      || editingProjectId !== project.id || editRevision.current !== editorRevision) return
    editRevision.current++
    setDraft(content)
    setDraftBase(content)
  }

  const closeEditor = () => {
    if (activeProjectId.current !== project.id || editRevision.current !== editorRevision) return
    editRevision.current++
    confirmation.current?.destroy()
    confirmation.current = null
    setOpen(false)
  }

  const save = async () => {
    if (!loaded || !memoryOn || !open || editingProjectId !== project.id
      || activeProjectId.current !== editingProjectId
      || editRevision.current !== editorRevision
      || pendingWrites.current.has(editingProjectId) || confirmation.current) return
    const projectId = editingProjectId
    const revision = editRevision.current
    const epoch = requestEpoch.current
    const isCurrent = () => activeProjectId.current === projectId && requestEpoch.current === epoch
    const accept = (saved: { content: string }) => {
      if (!isCurrent()) return
      requestRevision.current++
      setContent(saved.content)
      setDraftBase(saved.content)
      setLoaded(true)
      setLoadFailed(false)
      setRefreshing(false)
      if (editRevision.current === revision) {
        setDraft(saved.content)
        setOpen(false)
        setEditingProjectId(null)
        message.success(t.widgets.memorySaved)
      }
    }
    pendingWrites.current.add(projectId)
    setSaving(true)
    try {
      accept(await api.putMemoryDoc(projectId, draft, draftBase, { silent: [409] }))
    } catch (error) {
      if (!(error instanceof ApiError) || error.status !== 409 || !isCurrent()) return
      const latest = await api.getMemoryDoc(projectId, { fresh: true }).catch(() => null)
      if (!latest || !isCurrent() || editRevision.current !== revision) return
      setContent(latest.content)
      confirmation.current = modal.confirm({
        title: t.widgets.documentConflictTitle,
        content: t.widgets.documentConflictHint,
        okText: t.resources.jsonOverwrite,
        cancelText: t.widgets.cancel,
        onOk: async () => {
          if (!isCurrent() || editRevision.current !== revision) return
          accept(await api.putMemoryDoc(projectId, draft, latest.content))
        },
        afterClose: () => { confirmation.current = null }
      })
    } finally {
      pendingWrites.current.delete(projectId)
      if (activeProjectId.current === projectId) setSaving(false)
    }
  }

  if (!memoryOn) {
    return (
      <WidgetCard
        title={t.widgets.memoryTitle}
        icon={<MemoryIcon className="h-5 w-5" />}
        badge={t.newProject.backendFile}
      >
        <div className="flex items-center justify-center text-xs leading-relaxed text-msa-text-3">
          {t.widgets.memoryDisabled}
        </div>
      </WidgetCard>
    )
  }

  return (
    <>
      <WidgetCard
        title={t.widgets.memoryTitle}
        icon={<MemoryIcon className="h-5 w-5" />}
        // Marks this as the FILE shape of memory (one markdown document).
        badge={t.newProject.backendFile}
        onEdit={loaded ? openEditor : undefined}
        className="flex-initial min-h-0 flex flex-col overflow-hidden"
        bodyClassName="flex-1 overflow-y-auto"
      >
        {loadFailed && (
          <div role="alert" className="flex items-center justify-between gap-2 text-xs text-msa-text-2">
            <span>{t.errors.requestFailed}</span>
            <Button size="small" loading={refreshing} onClick={refresh}>
              {t.skillManagement.retry}
            </Button>
          </div>
        )}
        {!loaded ? (
          loadFailed ? null : <DeferredSkeleton rows={6} className="py-1" />
        ) : content.trim() ? (
          <Markdown content={content} />
        ) : (
          <EmptyState
            size="sm"
            description={t.widgets.memoryDocEmpty}
            className="!py-2"
          />
        )}
      </WidgetCard>

      <Drawer
        open={open}
        onClose={closeEditor}
        title={t.widgets.memoryDocDrawerTitle}
        placement="right"
        size="min(720px, 92vw)"
        footer={
          /* Cancel / Reset / Save, matching the MCP JSON editor: cancel always
             available, the other two only once the draft actually differs from
             what is stored. */
          <div className="flex items-center justify-end gap-2">
            <Button onClick={closeEditor}>{t.widgets.cancel}</Button>
            <Button disabled={!loaded || !dirty} onClick={resetDraft}>
              {t.resources.jsonReset}
            </Button>
            <Button
              type="primary"
              loading={saving}
              disabled={!loaded || !dirty || saving}
              onClick={save}
            >
              {t.widgets.save}
            </Button>
          </div>
        }
      >
        <div className="flex h-full min-h-0 flex-col gap-2">
          <div className="flex shrink-0 items-center gap-2">
            <span className="min-w-0 flex-1 text-xs text-msa-text-3">
              {t.widgets.memoryDocHint}
            </span>
            {/* Edit / preview toggle — same control and icons the skill viewer
                uses, so switching views feels identical across the app. The
                draft is what gets previewed, so unsaved edits render live. */}
            <Segmented<DraftView>
              size="small"
              value={view}
              onChange={setView}
              options={[
                {
                  value: 'edit',
                  icon: (
                    <Tooltip title={t.common.viewCode}>
                      <TerminalIcon className="h-5 w-5" />
                    </Tooltip>
                  )
                },
                {
                  value: 'preview',
                  icon: (
                    <Tooltip title={t.common.viewPreview}>
                      <ViewIcon className="h-5 w-5" />
                    </Tooltip>
                  )
                }
              ]}
            />
          </div>
          <div className="min-h-0 flex-1 overflow-hidden rounded-xl border border-msa-line-1">
            {view === 'edit' ? (
              <CodeEditor
                value={draft}
                onChange={changeDraft}
                readOnly={!loaded}
                language="markdown"
                height="100%"
                fullFeatures
              />
            ) : (
              <div className="h-full overflow-y-auto px-4 py-3">
                {draft.trim() ? (
                  <Markdown content={draft} />
                ) : (
                  <EmptyState
                    size="sm"
                    description={t.widgets.memoryDocEmpty}
                    className="!py-2"
                  />
                )}
              </div>
            )}
          </div>
        </div>
      </Drawer>
    </>
  )
}
