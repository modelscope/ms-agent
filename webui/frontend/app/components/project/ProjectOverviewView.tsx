import { CheckSquareOutlined } from '@ant-design/icons'
import type { ReasoningEffort } from '~/lib/types'
import './ProjectOverviewView.css'
import {
  App,
  Button,
  Checkbox,
  Drawer,
  Dropdown,
  Input,
  Modal,
  Popconfirm,
  Skeleton,
  Space,
  Table,
  Tabs,
  Tooltip,
  Typography
} from 'antd'
import type { MenuProps } from 'antd'
import {
  type ReactNode,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState
} from 'react'
import {
  Link,
  UNSAFE_DataRouterContext,
  useNavigate,
  useRevalidator,
  useSearchParams
} from 'react-router'
import { Composer } from '~/components/common/Composer'
import { IconButton } from '~/components/common/IconButton'
import { MsaButton } from '~/components/common/MsaButton'
import { McpTabPanel } from '~/components/project/McpTabPanel'
import { SkillTabPanel } from '~/components/project/SkillTabPanel'
import { ProjectWidgetRail } from '~/components/project/ProjectWidgetRail'
import { ApiError, api, describeFailure } from '~/lib/api'
import { projectDraftKey, recoverFailedInput } from '~/lib/composerDraft'
import { useAuth } from '~/lib/auth'
import { prepareProjectChat } from '~/lib/projectChat'
import { dispatchWorkspaceChanged } from '~/lib/events'
import { useWorkspaceFiles } from '~/lib/resources'
import { useSpin } from '~/lib/useSpin'
import type {
  AgentInput,
  ChatFileRef,
  MessageSegment
} from '~/lib/agentProvider'
import {
  DownloadEmptyError,
  DownloadUnauthorizedError,
  downloadSessionExport,
  type SessionExportDetail,
  type SessionExportFormat,
  downloadErrorText,
  downloadWorkspaceAll,
  downloadWorkspacePath,
  hasDownloadableFiles
} from '~/lib/download'
import { EmptyState, EmptyStateAction } from '~/components/common/EmptyState'
import { SessionRightRail } from '~/components/session/SessionRightRail'
import { RailDrawer } from '~/components/common/RailDrawer'
import { DeferredSkeleton } from '~/components/common/DeferredSkeleton'
import { useT } from '~/lib/i18n'
import { sessionTitle } from '~/lib/pageTitle'
import type { Project, Session, WorkspaceFile } from '~/lib/types'
import EditIcon from '~/assets/icons/edit.svg?react'
import MoreIcon from '~/assets/icons/more.svg?react'
import ExpandIcon from '~/assets/icons/expand.svg?react'
import DetailsIcon from '~/assets/icons/custom-instruction.svg?react'
import RecentChatsIcon from '~/assets/icons/recent-chats.svg?react'
import WorkspaceIcon from '~/assets/icons/workspace.svg?react'
import McpIcon from '~/assets/icons/mcp.svg?react'
import SkillIcon from '~/assets/icons/skill.svg?react'
import JumpIcon from '~/assets/icons/jump.svg?react'
import { FileTypeIcon } from '~/components/common/FileCard'
import ChatsIcon from '~/assets/icons/recent-chats.svg?react'
import MediaIcon from '~/assets/icons/media.svg?react'
import ParamsIcon from '~/assets/icons/params.svg?react'
import TodoIcon from '~/assets/icons/todo.svg?react'
import GlobeIcon from '~/assets/icons/globe.svg?react'
import CreativeIcon from '~/assets/icons/creative.svg?react'
import TerminalIcon from '~/assets/icons/terminal.svg?react'
import FolderIcon from '~/assets/icons/folder.svg?react'
import CaretDownIcon from '~/assets/icons/chevron-down.svg?react'
import RefreshIcon from '~/assets/icons/refresh.svg?react'

interface Props {
  project: Project
  sessions: Session[]
  onEditProject?: (p: Project) => void
}

export function ProjectOverviewView({
  project,
  sessions,
  onEditProject
}: Props) {
  const { t } = useT()
  const navigate = useNavigate()
  const { router } = useContext(UNSAFE_DataRouterContext)!
  const [searchParams, setSearchParams] = useSearchParams()
  const { message } = App.useApp()
  const { username } = useAuth()
  const draftKey = projectDraftKey(project.id)
  const scope = useMemo(
    () => ({ navigating: false, inputs: [] as AgentInput[] }),
    [project.id]
  )
  const onError = (error: unknown) => {
    message.error(
      error instanceof ApiError
        ? describeFailure(error, t.errors)
        : error instanceof Error && error.message
          ? error.message
          : t.errors.requestFailed
    )
  }
  const VALID_TABS = ['recent', 'workspace', 'mcps', 'skills'] as const
  const tabFromUrl = searchParams.get('tab') ?? 'recent'
  const activeTab = VALID_TABS.includes(tabFromUrl as any)
    ? tabFromUrl
    : 'recent'
  const setActiveTab = (key: string) => {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev)
        if (key === 'recent') next.delete('tab')
        else next.set('tab', key)
        return next
      },
      { replace: true }
    )
  }

  const handleSubmit = async (
    text: string,
    files?: ChatFileRef[],
    segments?: MessageSegment[],
    modelId?: string,
    reasoningEffort?: ReasoningEffort,
    delivery?: 'queue' | 'steer'
  ) => {
    scope.inputs.push({
      project_id: project.id,
      model_id: modelId,
      reasoning_effort: reasoningEffort,
      delivery,
      message: {
        role: 'user',
        content: segments?.length ? segments : text,
        files
      }
    })
    if (scope.navigating) return
    scope.navigating = true
    const inputs = scope.inputs
    const release = prepareProjectChat(project, inputs)
    const destination = `/projects/${project.id}/new`
    const finish = () => {
      release()
      scope.navigating = false
      scope.inputs = []
      if (
        router.state.location.pathname === destination &&
        !router.state.errors
      )
        return
      for (const input of inputs) recoverFailedInput(draftKey, username, input)
      message.error(t.home.draftRestored)
    }
    try {
      await navigate(destination)
    } catch {
      finish()
      return
    }
    // A revalidation can supersede the first navigation but still commit
    // the same destination. Only the settled location decides ownership.
    if (router.state.navigation.state === 'idle') finish()
    else {
      const stop = router.subscribe((state) => {
        if (state.navigation.state !== 'idle') return
        stop()
        finish()
      })
    }
  }

  // Right widget rail is side-by-side on >=lg; on smaller screens it collapses
  // into a drawer opened from a title-bar button (kept out of the horizontal
  // flow so narrow screens never squeeze or hide it silently).
  const [detailsDrawer, setDetailsDrawer] = useState(false)

  // Clicking a file in the workspace table opens the SAME rail the chat view
  // uses (tree + preview + editor), rather than a second, weaker preview built
  // just for this page. `nonce` re-triggers the selection when the same file is
  // clicked again after closing the drawer.
  const [openFileReq, setOpenFileReq] = useState<{
    path: string
    nonce: number
  } | null>(null)
  const [workspaceDrawer, setWorkspaceDrawer] = useState(false)
  const openWorkspaceFile = (path: string) => {
    setOpenFileReq((prev) => ({ path, nonce: (prev?.nonce ?? 0) + 1 }))
    setWorkspaceDrawer(true)
  }

  // Creating one goes through the same rail, for the same reason: naming happens
  // inline in its tree, so this page has one way of making files rather than a
  // dialog of its own that behaves differently.
  const [createEntryReq, setCreateEntryReq] = useState<{
    dir: string
    kind: 'file' | 'folder'
    nonce: number
  } | null>(null)
  const startWorkspaceEntry = (dir: string, kind: 'file' | 'folder') => {
    // The table browses with a trailing slash ('docs/'); the tree keys its
    // folders without one.
    const clean = dir.replace(/\/+$/, '')
    setCreateEntryReq((prev) => ({
      dir: clean,
      kind,
      nonce: (prev?.nonce ?? 0) + 1
    }))
    setWorkspaceDrawer(true)
  }

  // Both requests are one-shot orders, spent by the drawer they opened. The rail
  // is destroyed on close and replays whatever request it mounts with, so a
  // leftover here would hijack the NEXT open — closing a naming row without
  // naming anything, then clicking a file to preview it, re-opened that row.
  //
  // Destroying it also destroys any unsaved editor buffer inside it, so the rail
  // gets the first word on every close (its own button, the mask, Esc) and can put
  // up its own prompt instead.
  const railCloseGuard = useRef<(() => boolean) | null>(null)
  const closeWorkspaceDrawer = () => {
    if (railCloseGuard.current?.()) return
    setWorkspaceDrawer(false)
    setOpenFileReq(null)
    setCreateEntryReq(null)
  }

  return (
    <div className="flex h-full min-h-0 rounded-[16px] bg-msa-fill-0 px-4 py-4 md:px-9 md:py-6">
      {/* Main content */}
      <section className="min-h-0 min-w-0 flex-5 shrink-0">
        <div className="w-full flex flex-col h-full">
          {/* Project title with edit icon.
              The left padding below `md` is clearance for the layout's floating
              sidebar toggle (`absolute left-3 top-3`, 40px — see layouts/app.tsx),
              which overlays this row and was covering the title's first
              character on every project: "渲染验证-Demo" read "染验证-Demo". This is
              the only page that puts content in that corner; from `md` up the
              toggle is gone and the title sits at the shell's own gutter. */}
          <div className="flex items-center gap-2 mb-[12px] pl-9 md:pl-0">
            <Typography.Title
              level={1}
              className="my-0 text-xl font-bold text-msa-text-1"
              ellipsis={{
                rows: 1,
                tooltip: project.name
              }}
            >
              {project.name}
            </Typography.Title>
            {onEditProject && (
              <IconButton
                icon={<EditIcon className="h-5 w-5" />}
                size="sm"
                variant="filled"
                onClick={() => onEditProject(project)}
              />
            )}
            {/* <lg: open Instructions & Memory as a drawer */}
            <Tooltip title={t.projectDetail.detailsPanel}>
              <IconButton
                className="ml-auto lg:hidden"
                icon={<DetailsIcon className="h-5 w-5" />}
                size="sm"
                variant="filled"
                onClick={() => setDetailsDrawer(true)}
              />
            </Tooltip>
          </div>

          {/* Composer */}
          <Composer
            project={project}
            draftKey={draftKey}
            onSubmit={handleSubmit}
            onError={onError}
            autoSize={{
              minRows: 2,
              maxRows: 6
            }}
          />

          {/* Tabs: Recent / Workspace / MCPs / Skills */}
          <Tabs
            activeKey={activeTab}
            onChange={setActiveTab}
            indicator={{ size: 8, align: 'center' }}
            className={`h-0 flex-1 pov-tabs-scroll-content`}
            classNames={{
              indicator: 'bg-msa-text-1 h-[2px]',
              header: 'before:hidden',
              body: 'h-full'
            }}
            items={[
              {
                key: 'recent',
                label: (
                  <span
                    className={`flex items-center gap-1.5 ${activeTab === 'recent' ? 'font-semibold' : ''}`}
                  >
                    {activeTab === 'recent' && (
                      <RecentChatsIcon className="h-5 w-5" />
                    )}
                    {t.projectDetail.tabRecent}
                  </span>
                ),
                children: (
                  <RecentChats
                    key={project.id}
                    projectId={project.id}
                    sessions={sessions}
                  />
                )
              },
              {
                key: 'workspace',
                label: (
                  <span
                    className={`flex items-center gap-1.5 ${activeTab === 'workspace' ? 'font-semibold' : ''} `}
                  >
                    {activeTab === 'workspace' && (
                      <WorkspaceIcon className="h-5 w-5" />
                    )}
                    {t.projectDetail.tabWorkspace}
                  </span>
                ),
                children: (
                  <WorkspacePanel
                    project={project}
                    active={activeTab === 'workspace'}
                    onOpenFile={openWorkspaceFile}
                    onNewEntry={startWorkspaceEntry}
                  />
                )
              },
              {
                key: 'mcps',
                label: (
                  <span
                    className={`flex items-center gap-1.5 ${activeTab === 'mcps' ? 'font-semibold' : ''}`}
                  >
                    {activeTab === 'mcps' && <McpIcon className="h-5 w-5" />}
                    {t.projectDetail.tabMcps}
                  </span>
                ),
                children: <McpTabPanel project={project} />
              },
              {
                key: 'skills',
                label: (
                  <span
                    className={`flex items-center gap-1.5 ${activeTab === 'skills' ? 'font-semibold' : ''}`}
                  >
                    {activeTab === 'skills' && (
                      <SkillIcon className="h-5 w-5" />
                    )}
                    {t.projectDetail.tabSkills}
                  </span>
                ),
                children: <SkillTabPanel project={project} />
              }
            ]}
          />
        </div>
      </section>

      {/* Right widget rail — large screen only, no divider */}
      <div className="hidden flex-3 w-0 ml-[20px] lg:block">
        <ProjectWidgetRail project={project} />
      </div>

      {/* <lg: same rail content in an overlay drawer */}
      <Drawer
        rootClassName="lg:hidden"
        open={detailsDrawer}
        onClose={() => setDetailsDrawer(false)}
        placement="right"
        size="min(720px, 92vw)"
        title={t.projectDetail.detailsPanel}
        styles={{ body: { padding: 20 } }}
      >
        <ProjectWidgetRail project={project} />
      </Drawer>

      {/* Workspace file preview — the chat view's rail in the shared overlay
          shell (RailDrawer). Wider than the chat's version: this page has no
          conversation to keep visible behind it, so the tree + preview split
          gets more room. */}
      <RailDrawer
        open={workspaceDrawer}
        onClose={closeWorkspaceDrawer}
        size="min(1100px, 94vw)"
        destroyOnHidden
      >
        <SessionRightRail
          project={project}
          active={workspaceDrawer}
          openFile={openFileReq ?? undefined}
          createEntry={createEntryReq ?? undefined}
          closeGuard={railCloseGuard}
          onClose={closeWorkspaceDrawer}
        />
      </RailDrawer>
    </div>
  )
}

/* ─── Recent Chats ─────────────────────────────────── */

// Topic category -> leading icon for a recent conversation. Keys mirror the
// backend taxonomy (ms_agent/titler.CATEGORIES); an unset/unknown category
// falls back to the generic "general" chat icon.
const CATEGORY_ICON: Record<string, ReactNode> = {
  coding: <TerminalIcon className="h-8 w-8 text-msa-text-3" />,
  writing: <EditIcon className="h-8 w-8 text-msa-text-3" />,
  research: <GlobeIcon className="h-8 w-8 text-msa-text-3" />,
  planning: <TodoIcon className="h-8 w-8 text-msa-text-3" />,
  data: <ParamsIcon className="h-8 w-8 text-msa-text-3" />,
  creative: <CreativeIcon className="h-8 w-8 text-msa-text-3" />,
  media: <MediaIcon className="h-8 w-8 text-msa-text-3" />,
  general: <ChatsIcon className="h-8 w-8 text-msa-text-3" />
}

function categoryIcon(category?: string): ReactNode {
  return CATEGORY_ICON[
    category && category in CATEGORY_ICON ? category : 'general'
  ]
}

function getRelativeTime(dateStr: string, t: any): string {
  const now = Date.now()
  const then = new Date(dateStr).getTime()
  const diff = now - then
  const minutes = Math.floor(diff / 60000)
  if (minutes < 1) return t.projectDetail.timeJustNow
  if (minutes < 60)
    return t.projectDetail.timeMinutesAgo.replace('{n}', String(minutes))
  const hours = Math.floor(minutes / 60)
  if (hours < 24)
    return t.projectDetail.timeHoursAgo.replace('{n}', String(hours))
  const days = Math.floor(hours / 24)
  if (days < 30) return t.projectDetail.timeDaysAgo.replace('{n}', String(days))
  return new Date(dateStr).toLocaleDateString()
}

function RecentChats({
  projectId,
  sessions
}: {
  projectId: string
  sessions: Session[]
}) {
  const { t } = useT()
  const navigate = useNavigate()
  const revalidator = useRevalidator()
  const { message } = App.useApp()
  const [query, setQuery] = useState('')
  const [selecting, setSelecting] = useState(false)
  const [selected, setSelected] = useState<Set<string>>(() => new Set())
  const [removed, setRemoved] = useState<Set<string>>(() => new Set())
  const [deleteTargets, setDeleteTargets] = useState<Session[]>([])
  const [renaming, setRenaming] = useState<Session | null>(null)
  const [title, setTitle] = useState('')
  const [busy, setBusy] = useState(false)
  const busyRef = useRef(false)
  const available = sessions.filter((s) => !removed.has(s.id))
  const search = query.trim().toLocaleLowerCase()
  const visible = available.filter((s) =>
    `${sessionTitle(t, s)}\n${s.preview ?? ''}`
      .toLocaleLowerCase()
      .includes(search)
  )
  const selectedSessions = available.filter((s) => selected.has(s.id))
  const allSelected =
    visible.length > 0 && visible.every((s) => selected.has(s.id))

  // A refresh can unmount the confirming row without firing onOpenChange.
  // Bulk selections span searches, but a single confirmation needs its row.
  if (!busy && deleteTargets.length > 0) {
    const rows = selecting ? available : visible
    const ids = new Set(rows.map((s) => s.id))
    if (deleteTargets.some((s) => !ids.has(s.id))) setDeleteTargets([])
  }
  const locked = busy || deleteTargets.length > 0
  const toggle = (id: string) =>
    setSelected((previous) => {
      const next = new Set(previous)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })

  const deleteChats = async (targets: Session[]) => {
    if (busyRef.current) return
    busyRef.current = true
    setBusy(true)
    const deleted: string[] = []
    for (const session of targets) {
      try {
        await api.deleteSession(session.id, { silent: true })
        deleted.push(session.id)
      } catch {}
    }
    setRemoved((previous) => new Set([...previous, ...deleted]))
    setSelected(
      (previous) => new Set([...previous].filter((id) => !deleted.includes(id)))
    )
    if (deleted.length === targets.length) setSelecting(false)
    setDeleteTargets([])
    setBusy(false)
    busyRef.current = false
    if (deleted.length)
      message.success(
        t.projectDetail.chatsDeleted.replace('{count}', String(deleted.length))
      )
    if (deleted.length < targets.length) {
      message.error(
        t.projectDetail.chatsDeleteFailed.replace(
          '{count}',
          String(targets.length - deleted.length)
        )
      )
    }
    void revalidator.revalidate()
  }

  const renameChat = async () => {
    const value = title.trim()
    if (!renaming || !value || busyRef.current) return
    if (value === sessionTitle(t, renaming)) {
      setRenaming(null)
      return
    }
    busyRef.current = true
    setBusy(true)
    try {
      await api.updateSession(renaming.id, { title: value })
      setRenaming(null)
      void revalidator.revalidate()
    } catch {
    } finally {
      busyRef.current = false
      setBusy(false)
    }
  }

  const exportChat = async (
    session: Session,
    format: SessionExportFormat,
    detail: SessionExportDetail
  ) => {
    try {
      await downloadSessionExport(session, format, detail)
      message.success(t.sidebar.exportSuccess)
    } catch (error) {
      message.error(
        error instanceof DownloadUnauthorizedError
          ? t.workspace.downloadUnauthorized
          : t.sidebar.exportFailed
      )
    }
  }

  if (available.length === 0) {
    return (
      <EmptyState
        size="lg"
        description={`${t.projectDetail.recentEmpty}${t.projectDetail.recentEmptyHint}`}
        action={
          <EmptyStateAction
            onClick={() => navigate(`/projects/${projectId}/new`)}
          >
            {t.projectDetail.startChat}
          </EmptyStateAction>
        }
      />
    )
  }

  return (
    <div className="space-y-3">
      <div className="sticky top-0 z-10 flex flex-wrap items-center gap-2 bg-msa-fill-0 py-1">
        <Input
          aria-label={t.projectDetail.searchChats}
          placeholder={t.projectDetail.searchChats}
          allowClear
          value={query}
          disabled={locked}
          onChange={(e) => setQuery(e.target.value)}
          className="min-w-0 flex-1 basis-48 sm:max-w-80"
        />
        {selecting && (
          <>
            <Checkbox
              checked={allSelected}
              indeterminate={
                !allSelected && visible.some((s) => selected.has(s.id))
              }
              disabled={locked || !visible.length}
              onChange={() =>
                setSelected((previous) => {
                  const next = new Set(previous)
                  for (const s of visible) {
                    if (allSelected) next.delete(s.id)
                    else next.add(s.id)
                  }
                  return next
                })
              }
            >
              {t.projectDetail.selectVisibleChats}
            </Checkbox>
            <span role="status" className="text-xs text-msa-text-3">
              {t.projectDetail.selectedChats.replace(
                '{count}',
                String(selectedSessions.length)
              )}
            </span>
            <Popconfirm
              open={deleteTargets.length > 0}
              onOpenChange={(open) =>
                setDeleteTargets(open ? selectedSessions : [])
              }
              title={t.projectDetail.deleteChatsConfirm.replace(
                '{count}',
                String(deleteTargets.length)
              )}
              onConfirm={() => deleteChats(deleteTargets)}
              okText={t.sidebar.confirmOk}
              cancelText={t.sidebar.confirmCancel}
              okButtonProps={{ danger: true }}
              cancelButtonProps={{ autoFocus: true }}
            >
              <Button
                size="small"
                danger
                disabled={busy || !selectedSessions.length}
                loading={busy}
              >
                {t.projectDetail.deleteSelectedChats}
              </Button>
            </Popconfirm>
          </>
        )}
        <MsaButton
          variant="outlined"
          className="ml-auto shrink-0 rounded-lg text-[13px]"
          icon={
            selecting ? undefined : (
              <CheckSquareOutlined aria-hidden="true" className="text-[15px]" />
            )
          }
          disabled={locked}
          onClick={() => {
            setSelecting(!selecting)
            setSelected(new Set())
          }}
        >
          {selecting ? t.workspace.cancel : t.projectDetail.selectChats}
        </MsaButton>
      </div>
      {!visible.length && (
        <EmptyState size="lg" description={t.projectDetail.searchChatsEmpty} />
      )}
      {visible.map((s) => {
        const displayTitle = sessionTitle(t, s)
        const content = (
          <>
            <span className="flex shrink-0 items-center justify-center">
              {categoryIcon(s.category)}
            </span>
            <span className="min-w-0 flex-1">
              <span className="block truncate text-sm font-medium text-msa-text-1">
                {displayTitle}
              </span>
              {s.preview && (
                <span className="mt-0.5 block truncate text-xs text-msa-text-3">
                  {s.preview}
                </span>
              )}
            </span>
            <span
              className={`shrink-0 text-xs text-msa-text-3 ${selecting ? '' : 'group-hover/chat:hidden group-focus-within/chat:hidden'}`}
            >
              {getRelativeTime(s.updated_at, t)}
            </span>
            {!selecting && (
              <span className="hidden shrink-0 items-center gap-1 text-xs font-medium text-msa-text-brand1 group-hover/chat:inline-flex group-focus-within/chat:inline-flex">
                <span className="hidden sm:inline">
                  {t.projectDetail.enterChat}
                </span>
                <JumpIcon className="h-5 w-5" />
              </span>
            )}
          </>
        )
        const rowClass =
          'flex min-w-0 flex-1 items-center gap-4 rounded-lg text-left focus-visible:outline focus-visible:outline-2 focus-visible:outline-msa-text-brand1'
        return (
          <div
            key={s.id}
            className={`group/chat flex items-center gap-3 rounded-xl px-4 py-3.5 transition-colors hover:bg-msa-fill-4 ${selecting && selected.has(s.id) ? 'bg-msa-fill-4' : 'bg-msa-fill-2'}`}
          >
            {selecting ? (
              <>
                <Checkbox
                  aria-label={displayTitle}
                  checked={selected.has(s.id)}
                  disabled={locked}
                  onChange={() => toggle(s.id)}
                />
                <button
                  type="button"
                  aria-pressed={selected.has(s.id)}
                  disabled={locked}
                  className={`${rowClass} cursor-pointer border-0 bg-transparent p-0`}
                  onClick={() => toggle(s.id)}
                >
                  {content}
                </button>
              </>
            ) : (
              <>
                <Link
                  to={`/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(s.id)}`}
                  className={rowClass}
                >
                  {content}
                </Link>
                <Popconfirm
                  trigger={[]}
                  open={deleteTargets[0]?.id === s.id}
                  onOpenChange={(open) => {
                    if (!open) setDeleteTargets([])
                  }}
                  title={t.projectDetail.deleteChatConfirm.replace(
                    '{title}',
                    () => displayTitle
                  )}
                  onConfirm={() => deleteChats(deleteTargets)}
                  okText={t.sidebar.confirmOk}
                  cancelText={t.sidebar.confirmCancel}
                  okButtonProps={{ danger: true }}
                  cancelButtonProps={{ autoFocus: true }}
                >
                  <Dropdown
                    trigger={['hover']}
                    placement="bottomRight"
                    disabled={locked}
                    menu={{
                      items: [
                        {
                          key: 'rename',
                          label: t.sidebar.renameSession,
                          onClick: () => {
                            setRenaming(s)
                            setTitle(displayTitle)
                          }
                        },
                        {
                          key: 'export',
                          label: t.sidebar.exportSession,
                          children: (['markdown', 'html'] as const).map(
                            (format) => ({
                              key: `export-${format}`,
                              label:
                                format === 'markdown'
                                  ? t.sidebar.exportMarkdown
                                  : t.sidebar.exportHtml,
                              children: [
                                {
                                  key: `${format}-full`,
                                  label: t.sidebar.exportFull,
                                  onClick: () =>
                                    void exportChat(s, format, 'full')
                                },
                                {
                                  key: `${format}-compact`,
                                  label: t.sidebar.exportCompact,
                                  onClick: () =>
                                    void exportChat(s, format, 'compact')
                                },
                                {
                                  key: `${format}-user-only`,
                                  label: t.sidebar.exportConversationOnly,
                                  onClick: () =>
                                    void exportChat(s, format, 'user-only')
                                }
                              ]
                            })
                          )
                        },
                        {
                          key: 'delete',
                          label: t.sidebar.deleteSession,
                          danger: true,
                          onClick: () => setDeleteTargets([s])
                        }
                      ],
                      expandIcon: (
                        <ExpandIcon className="h-3.5 w-3.5 rotate-90 text-msa-text-3" />
                      )
                    }}
                  >
                    <IconButton
                      size="xs"
                      aria-label={`${t.resources.more} · ${displayTitle}`}
                      disabled={busy}
                      icon={<MoreIcon className="h-3.5 w-3.5" />}
                      className="shrink-0 sm:opacity-0 sm:group-hover/chat:opacity-100 sm:group-focus-within/chat:opacity-100"
                    />
                  </Dropdown>
                </Popconfirm>
              </>
            )}
          </div>
        )
      })}
      <Modal
        open={!!renaming}
        title={t.sidebar.renameSession}
        okText={t.workspace.save}
        cancelText={t.workspace.cancel}
        confirmLoading={busy}
        okButtonProps={{ disabled: !title.trim() }}
        cancelButtonProps={{ disabled: busy }}
        closable={!busy}
        mask={{ closable: !busy }}
        keyboard={!busy}
        onOk={renameChat}
        onCancel={() => setRenaming(null)}
        destroyOnHidden
      >
        <Input
          aria-label={t.sidebar.renameSession}
          autoFocus
          value={title}
          disabled={busy}
          onChange={(e) => setTitle(e.target.value)}
          onPressEnter={() => void renameChat()}
        />
      </Modal>
    </div>
  )
}

/* ─── Workspace Panel ──────────────────────────────── */

function WorkspacePanel({
  project,
  active,
  onOpenFile,
  onNewEntry
}: {
  project: Project
  active: boolean
  /** Preview a file in the workspace rail drawer. */
  onOpenFile: (path: string) => void
  /** Create an entry in `dir` — opens the same rail, which names it inline. */
  onNewEntry: (dir: string, kind: 'file' | 'folder') => void
}) {
  // Drives the add-file caret flip (antd Dropdown owns the panel).
  const [addMenuOpen, setAddMenuOpen] = useState(false)
  const { t } = useT()
  const { message } = App.useApp()
  const { items, failed, refresh } = useWorkspaceFiles(project.id)
  useEffect(() => {
    if (active) void refresh().catch(() => {})
  }, [active, refresh])
  const files = items ?? (failed ? [] : null)
  const [refreshing, spin] = useSpin()
  const [currentPath, setCurrentPath] = useState('')
  const [downloadingAll, setDownloadingAll] = useState(false)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const folderInputRef = useRef<HTMLInputElement>(null)

  // Set webkitdirectory attribute via DOM (React doesn't support it natively)
  useEffect(() => {
    if (folderInputRef.current) {
      folderInputRef.current.setAttribute('webkitdirectory', '')
      folderInputRef.current.setAttribute('directory', '')
    }
  }, [])

  const handleUpload = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0) return
    // Multipart upload preserves raw bytes, so binary files (images, archives,
    // …) aren't corrupted by UTF-8 coercion the way `file.text()` would.
    const uploads = Array.from(fileList).map((file) =>
      api
        .uploadWorkspaceFile(
          project.id,
          file,
          currentPath + (file.webkitRelativePath || file.name),
          { silent: [409] }
        )
        .catch(() => {})
    )
    await Promise.all(uploads)
    // SSE provides the authoritative shared-list refresh after management CRUD.
    dispatchWorkspaceChanged(undefined, project.id, false)
  }

  // Zip the whole workspace and download it as `<project>.zip`.
  const handleDownloadAll = async () => {
    if (!files || files.length === 0) return
    // A listing of only (empty) folders has no bytes to zip, and the button
    // stays enabled for it — say so instead of letting the click do nothing.
    if (!hasDownloadableFiles(files)) {
      message.warning(t.workspace.downloadEmpty)
      return
    }
    setDownloadingAll(true)
    try {
      await downloadWorkspaceAll(
        project.id,
        files,
        `${project.name || 'workspace'}.zip`
      )
    } catch (err) {
      message.error(downloadErrorText(t, err))
    } finally {
      setDownloadingAll(false)
    }
  }

  // Download a row: a file fetches its bytes, a folder is zipped automatically.
  const handleDownload = async (path: string) => {
    try {
      await downloadWorkspacePath(project.id, path, files ?? [])
    } catch (err) {
      // An empty folder didn't fail, it just has nothing in it — same notice the
      // download-all button gives, so the two agree on that situation.
      if (err instanceof DownloadEmptyError) {
        message.warning(t.workspace.downloadEmpty)
        return
      }
      message.error(downloadErrorText(t, err))
    }
  }

  const addMenu: MenuProps = {
    items: [
      // First, before the uploads: creating an empty entry is the one that needs
      // nothing from the user's disk. Both land in the folder currently being
      // browsed — the same place the uploads below them go. The name is typed in
      // the rail's tree, which these open, so a file is made the same way here
      // as it is there.
      {
        key: 'new-file',
        label: t.workspace.newFile,
        onClick: () => onNewEntry(currentPath, 'file')
      },
      {
        key: 'new-folder',
        label: t.workspace.newFolder,
        onClick: () => onNewEntry(currentPath, 'folder')
      },
      // Made here vs. taken from the user's disk: two different errands.
      { type: 'divider' },
      {
        key: 'upload-file',
        label: t.workspace.uploadFile,
        onClick: () => fileInputRef.current?.click()
      },
      {
        key: 'upload-folder',
        label: t.workspace.uploadFolder,
        onClick: () => folderInputRef.current?.click()
      }
    ]
  }

  // Compute visible files at current path level
  // Include explicit items + virtual folders derived from nested paths
  const visibleFiles = (() => {
    const allFiles = files ?? []
    const directItems: WorkspaceFile[] = []
    const virtualFolderNames = new Set<string>()

    for (const f of allFiles) {
      if (!f.path.startsWith(currentPath)) continue
      const relativePath = f.path.slice(currentPath.length)
      if (!relativePath) continue
      if (!relativePath.includes('/')) {
        // Direct child
        directItems.push(f)
      } else {
        // Nested — extract the first segment as a virtual folder
        const folderName = relativePath.split('/')[0]
        virtualFolderNames.add(folderName)
      }
    }

    // Add virtual folders that don't already have an explicit folder entry
    const existingNames = new Set(
      directItems.map((f) => f.path.slice(currentPath.length))
    )
    for (const name of virtualFolderNames) {
      if (!existingNames.has(name)) {
        directItems.push({
          project_id: project.id,
          path: currentPath + name,
          kind: 'folder',
          size: 0,
          updated_at: new Date().toISOString()
        })
      }
    }

    // Sort: folders first, then files; within each group sort by name alphabetically
    directItems.sort((a, b) => {
      const aIsFolder = a.kind === 'folder' ? 0 : 1
      const bIsFolder = b.kind === 'folder' ? 0 : 1
      if (aIsFolder !== bIsFolder) return aIsFolder - bIsFolder
      const aName = a.path.slice(currentPath.length).toLowerCase()
      const bName = b.path.slice(currentPath.length).toLowerCase()
      return aName.localeCompare(bName)
    })

    return directItems
  })()

  // Find latest updated_at from visible files
  const lastEdited =
    visibleFiles.length > 0
      ? visibleFiles.reduce((latest, f) =>
          new Date(f.updated_at) > new Date(latest.updated_at) ? f : latest
        ).updated_at
      : null

  // Breadcrumb segments
  const pathSegments = currentPath ? currentPath.split('/').filter(Boolean) : []

  const navigateToSegment = (index: number) => {
    if (index < 0) {
      setCurrentPath('')
    } else {
      setCurrentPath(pathSegments.slice(0, index + 1).join('/') + '/')
    }
  }

  const formatDate = (dateStr: string) => {
    const d = new Date(dateStr)
    const pad = (n: number) => String(n).padStart(2, '0')
    return `${d.getFullYear()}.${pad(d.getMonth() + 1)}.${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  }

  const formatSize = (bytes: number) => {
    if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(1)}G`
    if (bytes >= 1e6) return `${(bytes / 1e6).toFixed(1)}M`
    if (bytes >= 1e3) return `${(bytes / 1e3).toFixed(1)}K`
    return `${bytes}B`
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      {/* Hidden file inputs */}
      <input
        ref={fileInputRef}
        type="file"
        multiple
        className="hidden"
        onChange={(e) => {
          handleUpload(e.target.files)
          e.target.value = ''
        }}
      />
      <input
        ref={folderInputRef}
        type="file"
        className="hidden"
        onChange={(e) => {
          handleUpload(e.target.files)
          e.target.value = ''
        }}
      />

      {files === null ? (
        <DeferredSkeleton className="min-h-0 flex-1 rounded-xl border border-msa-line-1 overflow-hidden">
          {/* Info bar — mirrors the real workspace info bar */}
          <div className="flex items-center justify-between px-5 py-3.5 bg-msa-fill-2 border-b border-msa-line-1">
            <Skeleton.Input active size="small" style={{ width: 180 }} />
            <Skeleton.Input active size="small" style={{ width: 120 }} />
          </div>
          {/* Rows — mirror the file table columns:
              icon + name on the left, size · date · actions on the right. */}
          {Array.from({ length: 5 }).map((_, i) => (
            <div
              key={i}
              className="flex items-center gap-3 px-2 py-3 border-b border-msa-line-1 last:border-b-0"
            >
              <Skeleton.Avatar active size={16} shape="square" />
              <Skeleton.Input active size="small" style={{ width: 220 }} />
              <div className="ml-auto flex items-center gap-8 pr-2">
                <Skeleton.Input active size="small" style={{ width: 48 }} />
                <Skeleton.Input active size="small" style={{ width: 88 }} />
                <Skeleton.Input active size="small" style={{ width: 72 }} />
              </div>
            </div>
          ))}
        </DeferredSkeleton>
      ) : files.length > 0 ? (
        <div className="flex min-h-0 flex-1 flex-col rounded-xl border border-msa-line-1 overflow-hidden">
          {/* Info bar */}
          <div className="flex shrink-0 items-center justify-between px-5 py-3.5 bg-msa-fill-2 border-b border-msa-line-1">
            <span className="text-sm text-msa-text-3">
              {t.workspace.lastEdited}
              {lastEdited && formatDate(lastEdited)}
            </span>
            <Space size={12} align="center">
              <Tooltip title={t.workspace.refresh}>
                <IconButton
                  size="md"
                  aria-label={t.workspace.refresh}
                  icon={
                    <RefreshIcon
                      className={`block h-5 w-5 ${refreshing ? 'animate-spin' : ''}`}
                    />
                  }
                  disabled={refreshing}
                  onClick={() => spin(() => refresh().catch(() => {}))}
                />
              </Tooltip>
              <Dropdown
                menu={addMenu}
                trigger={['hover']}
                onOpenChange={setAddMenuOpen}
              >
                <Button size="small" type="text">
                  {t.workspace.addFile}
                  <CaretDownIcon
                    className={`h-2.5 w-2.5 transition-transform duration-200 ${
                      addMenuOpen ? 'rotate-180' : ''
                    }`}
                  />
                </Button>
              </Dropdown>
              <MsaButton
                variant="outlined"
                loading={downloadingAll}
                disabled={!files || files.length === 0}
                onClick={handleDownloadAll}
              >
                {t.workspace.downloadAll}
              </MsaButton>
            </Space>
          </div>

          {/* Breadcrumb */}
          {currentPath && (
            <div className="flex shrink-0 items-center gap-1.5 px-5 py-2.5 text-sm border-b border-msa-line-1">
              <button
                type="button"
                className="text-msa-text-brand1 hover:underline bg-transparent border-none cursor-pointer p-0"
                onClick={() => navigateToSegment(-1)}
              >
                root
              </button>
              {pathSegments.map((seg, i) => (
                <span key={i} className="flex items-center gap-1.5">
                  <span className="text-msa-text-3">/</span>
                  {i < pathSegments.length - 1 ? (
                    <button
                      type="button"
                      className="text-msa-text-brand1 hover:underline bg-transparent border-none cursor-pointer p-0"
                      onClick={() => navigateToSegment(i)}
                    >
                      {seg}
                    </button>
                  ) : (
                    <span className="text-msa-text-1 font-medium">{seg}</span>
                  )}
                </span>
              ))}
            </div>
          )}

          {/* File table (only this area scrolls; info bar + breadcrumb stay
              fixed above it) */}
          <div className="min-h-0 flex-1 overflow-y-auto">
            <Table
              dataSource={visibleFiles}
              rowKey="path"
              showHeader={false}
              pagination={false}
              size="middle"
              className="pov-table-no-last-border"
              locale={{
                emptyText: (
                  <EmptyState size="sm" description={t.workspace.empty} />
                )
              }}
              columns={[
                {
                  dataIndex: 'path',
                  render: (_: string, record: WorkspaceFile) => {
                    const displayName = record.path.slice(currentPath.length)
                    return (
                      <span className="flex items-center gap-3">
                        {record.kind === 'folder' ? (
                          <FolderIcon className="h-5 w-5" />
                        ) : (
                          <FileTypeIcon
                            name={displayName}
                            className="h-5 w-5"
                          />
                        )}
                        {record.kind === 'folder' ? (
                          <button
                            type="button"
                            className="text-sm text-msa-text-1 hover:text-msa-text-brand1 bg-transparent border-none cursor-pointer p-0 text-left"
                            onClick={() => setCurrentPath(record.path + '/')}
                          >
                            {displayName}
                          </button>
                        ) : (
                          /* Same affordance as a folder row: a file opens its
                             preview instead of navigating into it. */
                          <button
                            type="button"
                            className="text-sm text-msa-text-1 hover:text-msa-text-brand1 bg-transparent border-none cursor-pointer p-0 text-left"
                            onClick={() => onOpenFile(record.path)}
                          >
                            {displayName}
                          </button>
                        )}
                      </span>
                    )
                  }
                },
                {
                  dataIndex: 'size',
                  width: 100,
                  render: (size: number) => (
                    <span className="text-sm text-msa-text-1">
                      {formatSize(size)}
                    </span>
                  )
                },
                {
                  dataIndex: 'updated_at',
                  width: 140,
                  render: (date: string) => (
                    <span className="text-sm text-msa-text-3">
                      {getRelativeTime(date, t)}
                    </span>
                  )
                },
                {
                  key: 'actions',
                  width: 120,
                  render: (_: unknown, record: WorkspaceFile) => (
                    <Space size={16}>
                      <button
                        type="button"
                        className="text-sm text-msa-text-brand1 hover:underline bg-transparent border-none cursor-pointer p-0"
                        onClick={() => handleDownload(record.path)}
                      >
                        {t.workspace.download}
                      </button>
                      <Popconfirm
                        title={t.workspace.deleteConfirm
                          .replace(
                            '{type}',
                            record.kind === 'folder'
                              ? t.workspace.folderLabel
                              : t.workspace.fileLabel
                          )
                          .replace('{name}', () =>
                            record.path.slice(currentPath.length)
                          )}
                        onConfirm={async () => {
                          if (record.kind === 'folder') {
                            // Delete all files under this folder
                            const prefix = record.path + '/'
                            const children = (files ?? []).filter((f) =>
                              f.path.startsWith(prefix)
                            )
                            await Promise.all(
                              children.map((f) =>
                                api
                                  .deleteWorkspaceFile(project.id, f.path, {
                                    silent: true
                                  })
                                  .catch(() => {})
                              )
                            )
                          }
                          await api
                            .deleteWorkspaceFile(project.id, record.path)
                            .catch(() => {})
                          dispatchWorkspaceChanged(undefined, project.id, false)
                        }}
                        okText={t.workspace.delete}
                        cancelText={t.workspace.cancel}
                      >
                        <button
                          type="button"
                          className="text-sm text-msa-text-brand1 hover:underline bg-transparent border-none cursor-pointer p-0"
                        >
                          {t.workspace.delete}
                        </button>
                      </Popconfirm>
                    </Space>
                  )
                }
              ]}
            />
          </div>
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col rounded-xl border border-msa-line-1 overflow-hidden">
          {/* Info bar */}
          <div className="flex shrink-0 items-center justify-between px-5 py-3.5 bg-msa-fill-2 border-b border-msa-line-1">
            <span className="text-sm text-msa-text-3" />
            <Space size={12} align="center">
              <Tooltip title={t.workspace.refresh}>
                <IconButton
                  size="md"
                  aria-label={t.workspace.refresh}
                  icon={
                    <RefreshIcon
                      className={`block h-5 w-5 ${refreshing ? 'animate-spin' : ''}`}
                    />
                  }
                  disabled={refreshing}
                  onClick={() => spin(() => refresh().catch(() => {}))}
                />
              </Tooltip>
              <Dropdown
                menu={addMenu}
                trigger={['hover']}
                onOpenChange={setAddMenuOpen}
              >
                <Button size="small" type="text">
                  {t.workspace.addFile}
                  <CaretDownIcon
                    className={`h-2.5 w-2.5 transition-transform duration-200 ${
                      addMenuOpen ? 'rotate-180' : ''
                    }`}
                  />
                </Button>
              </Dropdown>
            </Space>
          </div>
          <div className="flex min-h-0 flex-1 items-center justify-center py-16">
            <EmptyState size="lg" description={t.workspace.empty} />
          </div>
        </div>
      )}
    </div>
  )
}
