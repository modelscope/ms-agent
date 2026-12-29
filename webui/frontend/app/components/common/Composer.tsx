import { ExecutionModeSelector } from './ExecutionModeSelector'
import type { SessionModeSelection } from '~/lib/sessionMode'
import { draftFromMessage, draftParts, failedDraftKey, loadFailedDraft, recoverFailedDraft, registerComposer,
  saveComposerDraft, storeFailedDraft, takeComposerDraft, transferComposerDraft, type ComposerDraft } from '~/lib/composerDraft'
import { useAuth } from '~/lib/auth'
import { PendingInputs } from '~/components/chat/PendingInputs'
import { useForkReply } from '~/components/messages/ForkActions'
import { matchCommand, slashCompletion, slashSuggestions, standaloneCommand, type SlashCommand } from '~/lib/slashCommands'
import type { PendingInput } from '~/lib/sessionChat'
import { App, Button, Dropdown, Tooltip, Typography } from 'antd'
import type { MenuProps } from 'antd'
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useNavigate, useRevalidator, useRouteLoaderData } from 'react-router'
import type { loader as appLoader } from '~/layouts/app'
import { taskStatusIcon } from '~/components/messages/TaskPlan'
import IconFolder from '~/assets/icons/folder.svg?react'
import IconTask from '~/assets/icons/task.svg?react'
import TaskPausedIcon from '~/assets/icons/task-paused.svg?react'
import { NewProjectModal } from '~/components/project/NewProjectModal'
import { PillButton } from './PillButton'
import { api, enqueueApiWrite } from '~/lib/api'
import { useAgentSettings, useMcps, useModels, useProviders, useSearchSettings, useSkills } from '~/lib/resources'
import { useSessionModel, type SessionModelSelection } from '~/lib/sessionModel'
import { dispatchModelsChanged, useOnWorkspaceReferenceDrag } from '~/lib/events'
import type { ChatFileRef } from '~/lib/agentProvider'
import { useT } from '~/lib/i18n'
import { clientId } from '~/lib/clientId'
import type {
  AgentSettings,
  Model,
  PermissionMode,
  Project,
  ReasoningEffort,
  Scope,
  WorkspaceFile
} from '~/lib/types'
import { FileCard, FileTypeIcon, fileToAttached } from './FileCard'
import { combineFiles, folderToAttached, MAX_COMPOSER_FILES, prepareWorkspaceReferences, syncWorkspaceFiles, uploadComposerFile, workspaceFileSlot, type ComposerFile } from '~/lib/composerFiles'
import { FileMentionPicker } from './FileMentionPicker'
import { IconButton } from './IconButton'
import { StableSender } from './StableSender'
import type { SenderHandle } from './StableSender'
import type { SlotConfigType } from '@ant-design/x/es/sender'
import type { MessageSegment } from '~/lib/agentProvider'
import { ModelSelector } from './ModelSelector'
import { McpSelector } from './McpSelector'
import { SkillSelector } from './SkillSelector'
import './Composer.css'
import { ContextMeter, contextActionError, type ContextActivity, type ContextMeterHandle } from './ContextMeter'
import CaretDownIcon from '~/assets/icons/chevron-down.svg?react'
import AddIcon from '~/assets/icons/add.svg?react'
import FolderIcon from '~/assets/icons/folder.svg?react'
import SendIcon from '~/assets/icons/send.svg?react'
import SlidersIcon from '~/assets/icons/sliders.svg?react'
import EditIcon from '~/assets/icons/edit.svg?react'
import CloseIcon from '~/assets/icons/close.svg?react'

// Sender runs PERMANENTLY in slot mode (structured input): picked skills are
// inline tag pills among free text. Stable module-level empty config (the
// Sender rebuilds slot state on reference change) — slots are inserted
// imperatively via ref.insert().
const ALWAYS_SLOT_MODE: SlotConfigType[] = []
const EMPTY_PENDING: PendingInput[] = []

type ProjectAttachedFile = ComposerFile

export interface ThinkingTask {
  id: string
  label: string
  status: 'done' | 'running' | 'pending' | 'waiting'
}

export interface ThinkingFile {
  id: string
  name: string
  type: 'file' | 'image' | 'video'
  /** Workspace-relative path — clicking the row opens it (via onOpenFile). */
  path?: string
  /** Written during the session but no longer on disk (shows a badge,
   * not clickable). */
  deleted?: boolean
}

export interface ThinkingState {
  tasks: ThinkingTask[]
  agentName?: string
  /** True only when the CURRENT turn's stream has reported plan activity —
   * gates the running spinner / "executing task" caption so a stale
   * plan-file "running" row doesn't animate during an unrelated turn. */
  planActive?: boolean
  planInterrupted?: boolean
  files?: ThinkingFile[]
}

export interface ComposerConversation {
  sessionId: string | null
  projectId: string | null
}

interface ComposerProps {
  draftKey?: string | null
  draftConversation?: ComposerConversation
  focusOnMount?: boolean

  sessionId?: string | null
  forkAfterSeq?: number
  onContextComplete?: () => void
  onContextActivityChange?: (activity: ContextActivity) => void
  modelSelection?: SessionModelSelection
  modeSelection?: SessionModeSelection
  modelSelectionDisabled?: boolean
  onError: (error: unknown, source?: 'submit') => void
  onSubmit: (
    text: string,
    files?: ChatFileRef[],
    /** Ordered segments (text, references and skill pills) exactly as
     * laid out in the input — present only when at least one pill was used. */
    segments?: MessageSegment[],
    modelId?: string,
    reasoningEffort?: ReasoningEffort,
    delivery?: 'queue' | 'steer'
  ) => void | Promise<void>
  loading?: boolean
  onCancel?: () => void
  /** Fired whenever the textarea value changes (used to snap the message list
   * to the bottom the moment the user starts typing). */
  onType?: () => void
  placeholder?: string
  autoSize?: { minRows?: number; maxRows?: number }
  project?: Project | null
  onProjectChange?: (projectId: string | null) => void
  attachable?: boolean

  /** Thinking state: shows gradient wrapper with task list */
  thinking?: ThinkingState | null
  /** Opens a session-produced file in the workspace rail (file list rows). */
  onOpenFile?: (path: string) => void
  pendingInputs?: PendingInput[]
  onInputPromoted?: (item: PendingInput) => void
  turnId?: string | null
}

/** Skill-suggestion description: single-line, ellipsized when it overflows the
 * panel. When (and only when) it's actually clipped, hovering reveals the full
 * text in a tooltip. Truncation is measured on hover (cheap — one item at a
 * time), so no observers run for the whole list. */
function SuggestionDesc({ text }: { text: string }) {
  const ref = useRef<HTMLSpanElement>(null)
  const [clipped, setClipped] = useState(false)
  return (
    <Tooltip title={clipped ? text : ''} placement="left">
      <span
        ref={ref}
        onMouseEnter={() => {
          const el = ref.current
          if (el) setClipped(el.scrollWidth > el.clientWidth)
        }}
        className="min-w-0 flex-1 truncate text-xs text-msa-text-2"
      >
        {text}
      </span>
    </Tooltip>
  )
}

export function Composer({
  draftKey,
  draftConversation,
  focusOnMount,

  sessionId,
  forkAfterSeq,
  onContextComplete,
  onContextActivityChange,
  modelSelection: providedSelection,
  modeSelection,
  modelSelectionDisabled = false,
  onError,
  onSubmit,
  loading: chatLoading = false,
  onCancel: cancelChat,
  onType,
  placeholder,
  autoSize: autoSizeProp,
  project,
  onProjectChange,
  attachable = true,
  thinking = null,
  onOpenFile,
  pendingInputs = EMPTY_PENDING,
  onInputPromoted,
  turnId = null
}: ComposerProps) {
  const { t } = useT()
  const [contextBusy, setContextBusy] = useState(false)
  const [contextStopping, setContextStopping] = useState(false)
  const loading = chatLoading || contextBusy || contextStopping
  const meter = useRef<ContextMeterHandle>(null)
  const [compactReason, setCompactReason] = useState<string>()
  const { fork, pending: forking } = useForkReply(sessionId, forkAfterSeq)
  const stopContext = async () => {
    if (!sessionId || contextStopping) return
    setContextStopping(true)
    try {
      await api.interruptChat(sessionId)
    } catch (error) {
      onError(contextActionError(error, t))
    } finally {
      setContextStopping(false)
    }
  }
  const onCancel = contextBusy || contextStopping ? stopContext : cancelChat
  const autoSize = autoSizeProp ?? { minRows: 1, maxRows: 6 }
  const { message } = App.useApp()
  const navigate = useNavigate()
  const revalidator = useRevalidator()

  // Projects/models/providers/settings and the global MCP + Skill lists are
  // resolved by the app layout's loader, so they are available before the first
  // render instead of arriving mid-flight and resizing the pill row.
  const appData = useRouteLoaderData('layouts/app') as
    | Awaited<ReturnType<typeof appLoader>>
    | undefined

  // Prevent SSR hydration flash: fix height until client mount
  const [mounted, setMounted] = useState(false)
  useEffect(() => {
    setMounted(true)
  }, [])

  const [draft, setDraft] = useState('')
  const [files, setFiles] = useState<ProjectAttachedFile[]>([])
  const composerCardRef = useRef<HTMLDivElement>(null)
  const [workspaceDragging, setWorkspaceDragging] = useState(false)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const folderInputRef = useRef<HTMLInputElement>(null)
  useEffect(() => {
    folderInputRef.current?.setAttribute('webkitdirectory', '')
    folderInputRef.current?.setAttribute('directory', '')
  }, [attachable])
  const [thinkingExpanded, setThinkingExpanded] = useState(false)
  const thinkingTriggerRef = useRef<HTMLButtonElement>(null)
  const thinkingCloseRef = useRef<HTMLButtonElement>(null)
  const thinkingFocusTarget = useRef<'close' | 'trigger' | null>(null)
  useEffect(() => {
    const target = thinkingFocusTarget.current
    thinkingFocusTarget.current = null
    if (target === 'close') thinkingCloseRef.current?.focus({ preventScroll: true })
    else if (target === 'trigger') thinkingTriggerRef.current?.focus({ preventScroll: true })
  }, [thinkingExpanded])
  const [draftDelivery, setDraftDelivery] = useState<'queue' | undefined>()
  // Drives the project-picker caret flip (antd Dropdown owns the panel).
  const [projectMenuOpen, setProjectMenuOpen] = useState(false)
  // Project-level authorization mode selector (ask / auto / full-access).
  const [permMenuOpen, setPermMenuOpen] = useState(false)
  // Optimistic override after a switch — reset when the project changes.
  const [permModeLocal, setPermModeLocal] = useState<{ projectId: string; mode: PermissionMode } | null>(null)
  const permissionSelection = useRef<{ projectId: string | null; version: number; saved: PermissionMode } | null>(null)
  const [pillsExpanded, setPillsExpanded] = useState(false)
  const [pillsInline, setPillsInline] = useState(false)
  const toolbarRef = useRef<HTMLDivElement>(null)
  const pillsRef = useRef<HTMLDivElement>(null)
  const toolbarActionsRef = useRef<HTMLDivElement>(null)
  const pillsMouseDownRef = useRef<MouseEvent | null>(null)
  useEffect(() => {
    if (!pillsExpanded) return
    const handleClickOutside = (e: MouseEvent) => {
      if (pillsMouseDownRef.current !== e) {
        setPillsExpanded(false)
      }
      pillsMouseDownRef.current = null
    }
    document.addEventListener('mousedown', handleClickOutside)
    return () => document.removeEventListener('mousedown', handleClickOutside)
  }, [pillsExpanded])

  const [projects, setProjects] = useState<Project[]>(appData?.projects ?? [])
  useEffect(() => { if (appData?.projects) setProjects(appData.projects) }, [appData?.projects])
  const [createOpen, setCreateOpen] = useState(false)
  const [pickedProjectId, setPickedProjectId] = useState<string | null>(null)

  const hasProjectPicker = !project && !!onProjectChange

  const defaultProject = useMemo(
    () => projects.find((p) => p.is_default) ?? null,
    [projects]
  )

  // The project whose MCP/Skill/auto config applies: the route-level project,
  // or — on the homepage — the one chosen in the picker dropdown. The last
  // branch resolves the picker's default in the SAME render that the effect
  // below only commits one frame later: sending the first message remounts this
  // component, and a project-less first paint would show the pills' fallbacks
  // (notably "always ask") instead of what the turn actually runs with.
  const effectiveProject = useMemo(
    () =>
      project ??
      projects.find((p) => p.id === pickedProjectId) ??
      (hasProjectPicker ? defaultProject : null),
    [project, projects, pickedProjectId, hasProjectPicker, defaultProject]
  )
  const effectiveProjectId = effectiveProject?.id ?? null

  // Toolbar data comes from the app layout's loader, so the pills render their
  // real labels in the very first paint. Seeding state (rather than reading the
  // loader on every render) keeps the optimistic updates below working: a model
  // switch shows immediately without waiting for a revalidation.
  const modelResource = useModels()
  const providerResource = useProviders()
  const settingsResource = useAgentSettings()
  const searchResource = useSearchSettings()
  const [models, setModels] = useState<Model[] | null>(modelResource.items)
  const appliedModels = useRef(modelResource.items)
  const modelWritePending = useRef(false)
  const modelsMounted = useRef(true)
  const [modelSaving, setModelSaving] = useState(false)
  useEffect(function guardModelRequests() {
    modelsMounted.current = true
    return () => { modelsMounted.current = false }
  }, [])
  useEffect(() => {
    if (modelWritePending.current) return
    if (!modelResource.items) {
      if (modelResource.failed) setModels([])
      return
    }
    if (appliedModels.current === modelResource.items) return
    appliedModels.current = modelResource.items
    setModels(modelResource.items)
  }, [modelResource.items, modelResource.failed, modelSaving])
  const providers = providerResource.items ?? (providerResource.failed ? [] : null)
  const [globalSettings, setSettings] = useState<AgentSettings | null>(settingsResource.items)
  useEffect(() => {
    if (settingsResource.items) setSettings(settingsResource.items)
  }, [settingsResource.items])
  const draftSelection = useSessionModel(
    null,
    settingsResource.items
      ? settingsResource.items.default_model_id ?? ''
      : !settingsResource.failed ? appData?.agentSettings.default_model_id ?? '' : '',
    !providedSelection
  )
  const modelSelection = providedSelection ?? draftSelection
  const displayedModelId = modelSelection.modelId
  const selectedProvider =
    models?.find((m) => m.id === displayedModelId)?.provider_id ?? null
  const settings = globalSettings
    ? {
        ...globalSettings,
        default_model_id: displayedModelId,
        default_provider_id: selectedProvider
      }
    : null
  const submitting = useRef(false)
  const submissionKey = draftKey ?? sessionId
  const submissionScope = useRef({ key: submissionKey, initialKey: submissionKey, projectId: effectiveProjectId, conversation: draftConversation })
  // Only an explicit admission binding preserves ownership across a draft-key change.
  useLayoutEffect(function scopeSubmissions() {
    const previous = submissionScope.current
    const sameConversation = previous.conversation === draftConversation && previous.projectId === effectiveProjectId &&
      (previous.key === submissionKey || (previous.key === previous.initialKey && !!draftConversation?.sessionId &&
        submissionKey === draftConversation.sessionId && draftConversation.projectId === effectiveProjectId))
    if (sameConversation) previous.key = submissionKey
    else submissionScope.current = { key: submissionKey, initialKey: submissionKey, projectId: effectiveProjectId, conversation: draftConversation }
  }, [submissionKey, effectiveProjectId, draftConversation])
  const [preparing, setPreparing] = useState(false)
  const { items: globalMcpItems } = useMcps('global')
  const { items: globalSkillItems } = useSkills('global')
  const projectScope: Scope | null = effectiveProject
    ? `project:${effectiveProject.id}`
    : null
  const { items: projectMcpItems } = useMcps(projectScope)
  const { items: projectSkillItems } = useSkills(projectScope)

  const mergedMcps = useMemo(
    () => Array.from(new Map([
      ...(globalMcpItems ?? []),
      ...(projectScope ? projectMcpItems ?? [] : [])
    ].map((mcp) => [mcp.name, mcp])).values()),
    [globalMcpItems, projectMcpItems, projectScope]
  )
  const mergedSkills = useMemo(
    () => [
      ...(globalSkillItems ?? []),
      ...(projectScope ? projectSkillItems ?? [] : [])
    ],
    [globalSkillItems, projectSkillItems, projectScope]
  )

  // Web-search config is GLOBAL, so it is resolved once by the app layout's
  // loader rather than per Composer mount — asking again on every session switch
  // both repeated a settled question and flashed the pill in a beat after paint.
  const searchSettings = searchResource.items
  // Show the "search not configured" hint ONLY when search is on and the
  // selected provider genuinely cannot run — i.e. it needs a key and has none.
  // Providers with a keyless tier (Tavily, the default; arxiv, which needs no
  // credential at all) work as-is, so warning about them would be false: the
  // user is told to fix something that is not broken, on the very first screen.
  const searchNeedsKey =
    !!searchSettings?.enabled &&
    !searchSettings.has_key &&
    !searchSettings.supports_keyless &&
    searchSettings.provider !== 'arxiv'

  const selectModel = async (providerId: string, modelId: string) => {
    if (modelWritePending.current) return
    try {
      setSettings(await modelSelection.select(providerId, modelId))
    } catch (error) {
      onError(error)
    }
  }

  // Slash-command suggestions list EVERY known skill (global + project),
  // enabled or not. Invoking one with `/` force-enables it for that turn, so
  // gating the list on `enabled` only hid skills the user could legitimately
  // reach — unlike the pill's popover, which reports what is currently on.
  const skillSuggestions = useMemo(
    () =>
      mergedSkills.map((s) => ({
        kind: 'skill' as const,
        id: s.id,
        name: s.name,
        value: `/${s.name}`,
        label: `/${s.name}`,
        // One-liner description shown beside the name (same derivation as
        // SkillCard: first non-heading line of the skill content, which is
        // the SKILL.md description for discovered/built-in skills).
        desc:
          (s.content || '')
            .split('\n')
            .map((line) => line.trim())
            .find((line) => line && !line.startsWith('#')) ?? ''
      })),
    [mergedSkills]
  )

  // Skills the user picked from the slash dropdown, inserted into the
  // always-slot-mode Sender as inline tag pills. Repeatable: each pick gets a
  // UNIQUE slot key (same skill can appear multiple times, earlier pills are
  // never touched). Backspacing a pill away drops it from this list (synced
  // in onChange via the surviving slot keys).
  const [pickedSkills, setPickedSkills] = useState<
    { key: string; id: string; name: string }[]
  >([])
  const senderRef = useRef<SenderHandle>(null)
  const restoringSender = useRef(false)
  const restoreSenderSlots = useCallback((slots: SlotConfigType[]) => {
    // Sender emits synchronous onChange during restoration, which is not a user edit.
    restoringSender.current = true
    try {
      senderRef.current?.clear()
      if (slots.length) senderRef.current?.insert(slots, 'start')
    } finally {
      restoringSender.current = false
    }
  }, [])
  const focusAfterEdit = useRef(false)
  useEffect(() => {
    if (!preparing && focusAfterEdit.current) {
      focusAfterEdit.current = false
      senderRef.current?.focus()
    }
  }, [preparing])

  const draftSnapshot = useRef<ComposerDraft>({ text: draft, slots: [], skills: pickedSkills, files, delivery: draftDelivery })
  const { username } = useAuth()
  const recoveryStorage = draftKey ? failedDraftKey(draftKey, username, effectiveProjectId) : null
  const applyDraft = useCallback((saved: ComposerDraft) => {
    restoreSenderSlots(saved.slots)
    setDraft(saved.text)
    setPickedSkills(saved.skills)
    setFiles(saved.files)
    setDraftDelivery(saved.delivery)
    draftSnapshot.current = saved
  }, [restoreSenderSlots])
  useLayoutEffect(function captureComposerDraft() {
    const failed = draftSnapshot.current.failed
    draftSnapshot.current = {
      text: draft, skills: pickedSkills, files, delivery: draftDelivery,
      slots: senderRef.current?.getValue()?.slotConfig ?? [],
      failed: failed && !!(draft || files.length || pickedSkills.length)
    }
    if (failed && recoveryStorage) storeFailedDraft(recoveryStorage, effectiveProjectId, draftSnapshot.current)
  }, [draft, pickedSkills, files, draftDelivery])
  useLayoutEffect(function switchComposerDraft() {
    submitting.current = false
    setPreparing(false)
    focusAfterEdit.current = false
    const saved = (draftKey && takeComposerDraft(draftKey)) ||
      (recoveryStorage && loadFailedDraft(recoveryStorage, effectiveProjectId)) ||
      { text: '', slots: [], skills: [], files: [] }
    const { initialKey } = submissionScope.current
    if (initialKey && initialKey !== draftKey && draftKey === draftConversation?.sessionId &&
      draftConversation?.projectId === effectiveProjectId) {
      takeComposerDraft(initialKey)
      saveComposerDraft(initialKey, { text: '', slots: [], skills: [], files: [] })
      storeFailedDraft(failedDraftKey(initialKey, username, effectiveProjectId), effectiveProjectId)
    }
    applyDraft(saved)
    setSuggestOpen(false)
    suggestOpenRef.current = false
    const save = (allowPending = false) => {
      if (submitting.current && !allowPending) return false
      if (draftKey) saveComposerDraft(draftKey, draftSnapshot.current)
      return true
    }
    const unregister = draftKey ? registerComposer(draftKey, save, applyDraft) : undefined
    return () => {
      // Pending uploads retain their sourceFile bytes in this tab-local snapshot.
      // Save the outgoing key before the next setup replaces the editor state.
      if (draftKey) saveComposerDraft(draftKey, draftSnapshot.current)
      unregister?.()
    }
  }, [draftKey, applyDraft])
  useEffect(() => {
    if (focusOnMount) senderRef.current?.focus()
  }, [draftKey, focusOnMount])

  // ---- Slash-command suggestion panel ----
  const [suggestOpen, setSuggestOpen] = useState(false)
  // A highlighted default is not an explicit choice. Mouse and keyboard
  // selection must agree when a skill shares a name with a command.
  const [selection, setSelection] = useState<number | null>(null)
  const suggestIndex = selection ?? 0
  const suggestOpenRef = useRef(false)
  const command = matchCommand(draft)
  const hasExtras = files.length > 0 || pickedSkills.length > 0
  const disabledReason = (name: SlashCommand) => {
    if (!sessionId || !effectiveProjectId) return t.slash.needsSession
    if (name === 'compact') return compactReason
    if (name === 'branch') {
      if (loading || forking) return t.context.disabled.busy
      if (forkAfterSeq == null) return t.slash.noReply
    }
  }

  const filteredSuggestions = useMemo(
    () => suggestOpen ? slashSuggestions(draft, skillSuggestions, !!sessionId && !hasExtras) : [],
    [suggestOpen, draft, skillSuggestions, sessionId, hasExtras]
  )
  const suggestionId = useId()
  useEffect(() => {
    const editor = senderRef.current?.inputElement
    if (!editor || !filteredSuggestions.length) return
    editor.setAttribute('aria-controls', suggestionId)
    editor.setAttribute('aria-activedescendant', `${suggestionId}-${suggestIndex}`)
    return () => {
      if (editor.getAttribute('aria-controls') !== suggestionId) return
      editor.removeAttribute('aria-controls')
      editor.removeAttribute('aria-activedescendant')
    }
  }, [filteredSuggestions.length, suggestIndex, suggestionId])

  const openSuggestions = useCallback(() => {
    setSuggestOpen(true)
    setSelection(null)
    suggestOpenRef.current = true
  }, [])

  const closeSuggestions = useCallback(() => {
    setSuggestOpen(false)
    suggestOpenRef.current = false
  }, [])

  // The panel scrolls (it is height-capped), so arrowing past its edge would
  // move the highlighted row out of sight. Keep the active row in view — but
  // only for keyboard moves: hover updates the index too, and nudging the list
  // under a resting pointer would fight the mouse.
  const suggestListRef = useRef<HTMLDivElement>(null)
  const activeSuggestRef = useRef<HTMLDivElement>(null)
  const suggestKeyNavRef = useRef(false)

  useEffect(() => {
    if (!suggestKeyNavRef.current) return
    suggestKeyNavRef.current = false
    const list = suggestListRef.current
    const item = activeSuggestRef.current
    if (!list || !item) return
    // Both ends snap all the way, so wrapping around lands on a clean edge with
    // the panel's own padding visible instead of the row flush against it.
    if (suggestIndex === 0) {
      list.scrollTop = 0
      return
    }
    if (suggestIndex === filteredSuggestions.length - 1) {
      list.scrollTop = list.scrollHeight
      return
    }
    // Scrolled by hand rather than `scrollIntoView`: the panel lives in a body
    // portal, so the browser would happily scroll the page behind it too.
    const listBox = list.getBoundingClientRect()
    const itemBox = item.getBoundingClientRect()
    if (itemBox.top < listBox.top) {
      list.scrollTop -= listBox.top - itemBox.top
    } else if (itemBox.bottom > listBox.bottom) {
      list.scrollTop += itemBox.bottom - listBox.bottom
    }
  }, [suggestIndex, filteredSuggestions.length])

  // Editing the query reshuffles the list, so an index carried over from the
  // previous set can point past its end (Enter would then pick nothing). Snap
  // the selection — and the scroll position — back to the top.
  useEffect(() => {
    setSelection(null)
    if (suggestListRef.current) suggestListRef.current.scrollTop = 0
  }, [filteredSuggestions])

  const selectSuggestion = useCallback(
    (item: typeof filteredSuggestions[number]) => {
      if (item.kind === 'command') {
        // A command suggestion always owns the entire plain-text draft.
        restoreSenderSlots([{ type: 'text', value: item.label }])
        setDraft(item.label)
        senderRef.current?.focus({ cursor: 'end' })
        closeSuggestions()
        return
      }
      // Replace the trailing `/query` the user was typing with an inline tag
      // pill, in place (Sender is permanently in slot mode — no remount, the
      // rest of the draft is untouched). Each insertion gets a unique slot
      // key so repeated picks coexist instead of clobbering earlier pills.
      // `formatResult: ''` keeps the pill out of the plain-text value; ids
      // travel via `pickedSkills`.
      const slotKey = `skill-${item.id}-${clientId()}`
      const slashIdx = draft.lastIndexOf('/')
      const replaceChars = slashIdx >= 0 ? draft.slice(slashIdx) : ''
      senderRef.current?.insert(
        [
          {
            type: 'tag',
            key: slotKey,
            props: { label: item.value, value: item.id },
            formatResult: () => ''
          }
        ],
        'cursor',
        replaceChars || undefined
      )
      setPickedSkills((prev) => [
        ...prev,
        { key: slotKey, id: item.id, name: item.name }
      ])
      closeSuggestions()
    },
    [draft, closeSuggestions, restoreSenderSlots]
  )

  const handleSuggestionKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (!suggestOpenRef.current || !filteredSuggestions.length || e.shiftKey || e.metaKey || e.altKey || e.ctrlKey) return
      switch (e.key) {
        case 'ArrowDown':
        case 'ArrowUp': {
          e.preventDefault()
          suggestKeyNavRef.current = true
          const step = e.key === 'ArrowDown' ? 1 : -1
          const count = filteredSuggestions.length
          setSelection(i => ((i ?? 0) + step + count) % count)
          break
        }
        case 'Enter': {
          const picked = slashCompletion(filteredSuggestions, selection, command)
          if (!picked) return
          e.preventDefault()
          e.stopPropagation()
          if (!e.repeat) selectSuggestion(picked)
          break
        }
        case 'Escape':
          e.preventDefault()
          closeSuggestions()
          break
      }
    },
    [filteredSuggestions, selection, selectSuggestion, closeSuggestions, command]
  )

  // Changing project remounts the sender. Restore its slots only after the
  // matching project has been committed, otherwise the old editor drops them.
  const pendingHomeDraft = useRef<ComposerDraft | null>(null)
  // Default the picker to the default project when nothing is picked yet.
  // `effectiveProject` already reads through to it, but the pick still has to be
  // committed here: this is what tells the host, which routes the project_id the
  // request is sent with.
  useLayoutEffect(() => {
    if (pendingHomeDraft.current) {
      applyDraft(pendingHomeDraft.current)
      pendingHomeDraft.current = null
      return
    }
    if (hasProjectPicker && defaultProject && pickedProjectId === null) {
      // The homepage URL carries no project. A failed upload reference must
      // reopen with its original picker selection, never the default workspace.
      const current = draftSnapshot.current
      if (draftKey && !current.text && !current.files.length && !current.skills.length) {
        for (const candidate of projects) {
          if (candidate.id === defaultProject.id) continue
          const saved = loadFailedDraft(failedDraftKey(draftKey, username, candidate.id), candidate.id)
          if (!saved) continue
          setPickedProjectId(candidate.id)
          onProjectChange?.(candidate.id)
          pendingHomeDraft.current = saved
          return
        }
      }
      setPickedProjectId(defaultProject.id)
      onProjectChange?.(defaultProject.id)
    }
  }, [hasProjectPicker, defaultProject, pickedProjectId, onProjectChange, projects, draftKey, username, applyDraft])

  // Authorization mode of the effective project (optimistic local override
  // wins until the project changes). Persisted project-side; live runtimes are
  // hot-switched by the backend, so it applies to the current turn's next call.
  const permMode: PermissionMode =
    permModeLocal?.projectId === effectiveProjectId ? permModeLocal.mode : effectiveProject?.permission_mode ?? 'ask'
  if (permissionSelection.current?.projectId !== effectiveProjectId) {
    permissionSelection.current = { projectId: effectiveProjectId, version: 0,
      saved: effectiveProject?.permission_mode ?? 'ask' }
  }

  const switchPermMode = async (mode: PermissionMode) => {
    if (!effectiveProjectId || mode === permMode) return
    const target = permissionSelection.current!
    const version = ++target.version
    setPermModeLocal({ projectId: effectiveProjectId, mode })
    try {
      await enqueueApiWrite(`project-permission:${effectiveProjectId}`, async () => {
        const next = await api.updateProject(effectiveProjectId, { permission_mode: mode }, { silent: true })
        target.saved = next.permission_mode ?? mode
      })
      if (modelsMounted.current && permissionSelection.current === target && target.version === version) revalidator.revalidate()
    } catch (error) {
      if (modelsMounted.current && permissionSelection.current === target && target.version === version) {
        setPermModeLocal({ projectId: effectiveProjectId, mode: target.saved })
        onError(error)
      }
    }
  }

  const MAX_FILES = MAX_COMPOSER_FILES

  // Attachments belong to the project they were picked in; switching projects
  // drops them instead of migrating bytes into another workspace.
  const uploadProject = useRef(effectiveProjectId)
  useEffect(() => {
    if (uploadProject.current === effectiveProjectId) return
    uploadProject.current = effectiveProjectId
    const alive = new Set(draftSnapshot.current.files.filter(file => file.projectId === effectiveProjectId).flatMap(file => file.slotKeys ?? []))
    const slots = senderRef.current?.getValue()?.slotConfig ?? []
    const next = slots.filter(slot => slot.type !== 'tag' || !slot.key?.startsWith('workspace-') || alive.has(slot.key))
    if (next.length !== slots.length) {
      restoreSenderSlots(next)
      setDraft(senderRef.current?.getValue()?.value ?? '')
    }
    setFiles(prev => prev.filter(file => file.projectId === effectiveProjectId))
  }, [effectiveProjectId, restoreSenderSlots])

  // Upload one attached file to <project>/user_files/ immediately on selection,
  // then stamp the real (deduped) path + raw URL the backend returns. Failures
  // flip the card to an 'error' state that the user can retry.
  const uploadOne = useCallback(
    async (att: ProjectAttachedFile) => {
      if (!effectiveProjectId || (!att.sourceFile && !att.sourceFiles?.length)) {
        setFiles((prev) => prev.map((f) => f.id === att.id ? { ...f, status: 'error' } : f))
        return
      }
      setFiles((prev) => prev.map((f) => f.id === att.id ? {
        ...f, projectId: effectiveProjectId, path: undefined, url: undefined, status: 'uploading'
      } : f))
      try {
        const res = await uploadComposerFile(att, effectiveProjectId, (uploadPath) => {
          setFiles((prev) => prev.map((f) => f.id === att.id ? { ...f, uploadPath } : f))
        })
        setFiles((prev) => prev.map((f) =>
          f.id === att.id ? {
            ...f, status: 'done', path: res.path, url: res.url, name: res.path.split('/').pop()!
          } : f
        ))
      } catch (error) {
        setFiles((prev) => prev.map((f) =>
          f.id === att.id ? { ...f, status: 'error' } : f
        ))
        onError(error)
      }
    },
    [effectiveProjectId, onError]
  )

  // Pressing Enter with no usable model has nothing to hover, so the tooltip is
  // opened programmatically for a moment. Hover keeps working on its own
  // (uncontrolled `open` would kill that, hence the timer resetting to false).
  const [modelHintOpen, setModelHintOpen] = useState(false)
  useEffect(() => {
    if (!modelHintOpen) return
    const timer = setTimeout(() => setModelHintOpen(false), 2500)
    return () => clearTimeout(timer)
  }, [modelHintOpen])

  // Block Enter and Send while an upload is in flight.
  const hasUploading = files.some((f) => f.status === 'uploading')
  const hasReadyFiles = files.some((f) => f.status === 'done' && f.projectId === effectiveProjectId)
  // Keep one action in a fixed position. Uploading attachments also count as
  // draft content, so an unavailable Send never unexpectedly becomes Stop.
  const hasDraftContent = !!draft.trim() || files.length > 0 || pickedSkills.length > 0
  const showStop = loading && !hasDraftContent
  // No usable model — the settings pointer names a model that is no longer in
  // the catalog (deleting the active model leaves the pointer behind) or names
  // nothing at all. The backend would silently fall back to whatever its config
  // still holds, so the turn "works" while the UI shows no model: block sending
  // instead and say why. `null` = still loading, which must not block.
  // The SDK's effective result, not the nullable user override, governs images.
  const activeModel =
    models !== null && settings !== null
      ? models.find((m) => m.id === settings.default_model_id)
      : undefined
  useLayoutEffect(() => {
    const toolbar = toolbarRef.current
    const pills = pillsRef.current
    const actions = toolbarActionsRef.current
    if (!toolbar || !pills || !actions) return
    const measure = () => {
      const children = Array.from(pills.children)
      const pillWidth = children.reduce((width, child) => {
        const style = getComputedStyle(child)
        return width + (style.flexShrink === '0'
          ? child.getBoundingClientRect().width
          : parseFloat(style.minWidth))
      }, 0) + Math.max(0, children.length - 1) * parseFloat(getComputedStyle(pills).columnGap)
      setPillsInline(pillWidth + actions.getBoundingClientRect().width +
        parseFloat(getComputedStyle(toolbar).columnGap) <= toolbar.clientWidth)
    }
    const observer = new ResizeObserver(measure)
    for (const element of [toolbar, pills, actions, ...pills.children]) observer.observe(element)
    measure()
    return () => observer.disconnect()
  }, [searchNeedsKey, draftKey, sessionId, effectiveProjectId, attachable])
  const visionOff = activeModel !== undefined && !activeModel.effective_supports_vision
  const catalogNoImage = !!activeModel?.catalog?.input_modalities.length &&
    !activeModel.catalog.input_modalities.includes('image')
  const modelControlsBusy = loading || preparing || modelSelectionDisabled || modelSaving
  const hasImageFile = files.some((f) => (f.type ?? '').startsWith('image'))
  const modelMissing =
    !command &&
    models !== null &&
    settings !== null &&
    (!models.some((m) => m.id === settings.default_model_id) ||
      providers?.find((p) => p.id === selectedProvider)?.enabled === false)
  // Send is allowed when nothing is still uploading and there is text, a
  // ready file, or a picked skill pill (a bare skill invocation is valid —
  // the backend answers with the skill intro).
  const canSend =
    !preparing &&
    !modelSaving &&
    !hasUploading &&
    !modelMissing &&
    (!!draft.trim() || hasReadyFiles || pickedSkills.length > 0)

  /** Turn on image understanding for the active model, in place.
   *
   * This used to navigate to Settings → Models. That route unmounts the
   * composer, and both the draft and the attached files live in plain component
   * state — so following our own suggestion threw away the message the user was
   * in the middle of writing and left an orphaned upload in the workspace. The
   * setting is one boolean on one model; there is nothing here worth a round
   * trip through another page. */
  const changeThinking = async (modelId: string, effort: ReasoningEffort) => {
    if (modelId !== activeModel?.id || modelControlsBusy) return
    try {
      await modelSelection.setThinking(modelId, effort)
    } catch (error) {
      onError(error)
    }
  }

  const enableVision = async () => {
    if (!activeModel || modelControlsBusy || modelWritePending.current) return
    const modelId = activeModel.id
    modelWritePending.current = true
    setModelSaving(true)
    try {
      const updated = await api.updateModel(modelId, { supports_vision: true }, { silent: true })
      if (modelsMounted.current) {
        // Match by response ID, never by the selection at response time. An
        // external session/model change cannot apply model A's defaults to B.
        setModels((prev) => prev?.map((m) => m.id === updated.id ? updated : m) ?? null)
      }
    } catch (error) {
      onError(error)
    } finally {
      modelWritePending.current = false
      if (modelsMounted.current) {
        setModelSaving(false)
      }
      dispatchModelsChanged({ kind: 'models', refresh: false })
    }
  }

  const editPendingInput = async (item: PendingInput) => {
    if (submitting.current || !senderRef.current || !item.revision) return
    const originalKey = draftKey ?? sessionId!
    const withdrawn = draftFromMessage(item.request.message, effectiveProjectId)
    submitting.current = true
    setPreparing(true)
    try {
      await api.withdrawInput(sessionId!, item.input_id, item.revision)
      transferComposerDraft(originalKey, withdrawn)
      // Only UI restoration belongs to this component lifetime. The durable
      // handoff above is required even if this editor has left its scope.
      if (!modelsMounted.current || !senderRef.current) return
      applyDraft(takeComposerDraft(originalKey)!)
      closeSuggestions()
      focusAfterEdit.current = true
    } finally {
      if (modelsMounted.current) {
        submitting.current = false
        setPreparing(false)
      }
    }
  }

  const clearDraft = () => {
    const empty: ComposerDraft = { text: '', slots: [], skills: [], files: [] }
    applyDraft(empty)
    const key = draftKey ?? sessionId
    if (key) saveComposerDraft(key, empty)
    if (recoveryStorage) storeFailedDraft(recoveryStorage, effectiveProjectId)
    closeSuggestions()
  }

  const runCommand = async (name: SlashCommand, value: string) => {
    closeSuggestions()
    const reason = standaloneCommand(value, hasExtras) ? disabledReason(name) : t.slash.standalone
    if (reason) {
      void message.info(reason)
      return
    }
    const snapshot = draftSnapshot.current
    const scope = submissionScope.current
    const isCurrent = () => modelsMounted.current && submissionScope.current === scope
    const consume = () => {
      if (isCurrent() && snapshot === draftSnapshot.current) clearDraft()
    }
    switch (name) {
      case 'new':
        consume()
        await navigate(`/projects/${encodeURIComponent(effectiveProjectId!)}/new`, { state: { focusComposer: true } })
        break
      case 'branch':
        await fork(consume)
        break
      case 'context':
        consume()
        meter.current?.open()
        break
      case 'compact':
        if (await meter.current?.compact(error => {
          if (isCurrent()) void message.error(error.message)
        })) consume()
        break
    }
  }

  const handleSubmit = async (value: string) => {
    if (submitting.current || modelWritePending.current) return
    const action = matchCommand(value)
    if (action) return runCommand(action, value)
    const text = value.trim()
    if (hasUploading) return
    if (files.some(file => file.status === 'error')) {
      void message.error(t.home.retryUpload)
      return
    }
    // Enter reaches here without passing the button's disabled state, so the
    // guard is repeated — and surfaces the same tooltip the button shows, since
    // a keystroke that silently does nothing reads as a broken composer.
    if (modelMissing) {
      setModelHintOpen(true)
      return
    }
    // ORDER IS PART OF THE CONTRACT: the backend numbers image attachments
    // "Image 1..N" in the order they arrive here, and the model answers "the
    // second image" against that numbering. `files` is in the order the user
    // picked them (addFiles appends; uploadOne only patches an entry in place,
    // so a fast upload never jumps ahead of a slow one), and filter/map both
    // preserve it — which is what keeps the numbering aligned with the chips the
    // user is looking at. Do not sort or re-group this list.
    const slotCfg = senderRef.current?.getValue()?.slotConfig ?? []
    const sentDraft: ComposerDraft = { text: value, slots: slotCfg, skills: pickedSkills, files, delivery: draftDelivery }
    const { refs, inline } = draftParts(sentDraft, effectiveProjectId)
    if (!text && !refs.length && !pickedSkills.length) return
    const originalKey = draftKey ?? sessionId
    const originalScope = submissionScope.current
    const isCurrent = () => modelsMounted.current && submissionScope.current === originalScope
    // Keep the original editor intact until uploads are known to exist. A
    // workspace mention only names a path, so it needs no extra round trip.
    const uploads = refs.filter(file => !file.reference)
    if (uploads.length && effectiveProjectId) {
      const snapshot = draftSnapshot.current
      submitting.current = true
      let failure: string | undefined
      try {
        if (!await api.checkUploads(effectiveProjectId, uploads)) failure = t.home.attachmentUnavailable
      } catch {
        failure = t.errors.requestFailed
      } finally {
        submitting.current = false
      }
      // Don't clear edits made while the validation request was in flight.
      if (!isCurrent() || snapshot !== draftSnapshot.current) return
      if (failure) {
        draftSnapshot.current = { ...sentDraft, failed: true }
        if (recoveryStorage) storeFailedDraft(recoveryStorage, effectiveProjectId, draftSnapshot.current)
        void message.error({ key: 'upload-check', content: failure })
        return
      }
    }
    submitting.current = true
    clearDraft()
    submitting.current = false
    const recoveryKey = () => originalKey === originalScope.initialKey && originalScope.conversation?.sessionId &&
      originalScope.conversation.projectId === originalScope.projectId
      ? originalScope.conversation.sessionId : originalKey
    let recovered = false
    const recover = () => {
      if (recovered) return
      recovered = true
      // Admission rebinds this conversation, never the session reached by navigation.
      const key = recoveryKey()
      if (key) recoverFailedDraft(key, username, originalScope.projectId, sentDraft)
      else if (isCurrent()) applyDraft(sentDraft)
      if (isCurrent()) senderRef.current?.focus()
    }
    try {
      const selection = await modelSelection.readySelection()
      if (!isCurrent()) {
        recover()
        return
      }
      await onSubmit(text, refs, inline, selection.modelId, selection.reasoningEffort,
        contextBusy || contextStopping ? 'queue' : draftDelivery ?? settings?.follow_up_behavior ?? 'queue')
    } catch (error) {
      recover()
      if (isCurrent()) onError(error, 'submit')
    }
  }

  /** Paste a multi-line block WITH its line breaks.
   *
   * Sender's slot mode is a contenteditable, and its own paste handler pipes
   * the clipboard text through a cleaner that strips every `\n` — so pasting
   * a paragraph arrived as one squashed line. Line breaks themselves are fully
   * supported in that editable area (Shift+Enter inserts a real `\n` text node,
   * and the area is `white-space: pre-wrap`), so paste is the only gap.
   *
   * Runs in the CAPTURE phase to preempt Sender's own handler, then inserts the
   * text verbatim through the same imperative `insert()` used for skill pills —
   * which builds a plain text node, exactly what Shift+Enter produces. Only
   * multi-line text is intercepted; single-line text and pasted files keep
   * Sender's built-in handling (`onPasteFile` below). */
  const handlePasteCapture = (e: React.ClipboardEvent) => {
    const text = e.clipboardData?.getData('text/plain') ?? ''
    // Normalize CRLF/CR first: a Windows clipboard would otherwise leave stray
    // \r characters in the value the model receives.
    const normalized = text.replace(/\r\n?/g, '\n')
    if (!normalized.includes('\n')) return
    e.preventDefault()
    e.stopPropagation()
    senderRef.current?.insert(
      [{ type: 'text', value: normalized.replace(/\u200B/g, '') }],
      'cursor'
    )
  }

  /** Queue files as attachments and start their uploads. Shared by the picker
   * button, and by pasting (screenshots / files from the OS clipboard) — both
   * must honour the same MAX_FILES cap and upload-on-select behaviour. The cap
   * toast only ever fires for paste: the picker button is disabled at the cap,
   * so a silent no-op there would be invisible. */
  const addFiles = useCallback(
    (incoming: FileList | File[]) => {
      const list = Array.from(incoming)
      if (list.length === 0) return
      const remaining = MAX_FILES - files.length
      if (remaining <= 0) {
        message.warning(t.home.maxFilesReached)
        return
      }
      if (list.length > remaining) message.warning(t.home.maxFilesReached)
      const added = list.slice(0, remaining).map((file) => ({
        ...fileToAttached(file), projectId: effectiveProjectId, sourceFile: file
      }))
      setFiles((prev) => [...prev, ...added])
      // Upload each immediately so the real link exists before send.
      added.forEach((att) => void uploadOne(att))
    },
    [files.length, effectiveProjectId, uploadOne, message, t]
  )

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    if (e.target.files) addFiles(e.target.files)
    e.target.value = ''
  }

  const handleFolderChange = (event: React.ChangeEvent<HTMLInputElement>) => {
    const selected = Array.from(event.target.files ?? [])
    event.target.value = ''
    if (!selected.length) return
    if (files.length >= MAX_FILES) { message.warning(t.home.maxFilesReached); return }
    let added: ComposerFile
    try { added = folderToAttached(selected, effectiveProjectId) }
    catch { message.error(t.home.invalidFolder); return }
    setFiles(prev => [...prev, added])
    void uploadOne(added)
  }

  const pickWorkspaceFiles = (entries: WorkspaceFile[], position: 'cursor' | 'end' = 'cursor') => {
    if (!effectiveProjectId || !attachable || preparing || !senderRef.current) return
    const { added, limited } = prepareWorkspaceReferences(entries, files, effectiveProjectId)
    if (limited) message.warning(t.home.maxFilesReached)
    if (!added.length) return
    senderRef.current.insert(added.map(file => workspaceFileSlot(file, file.slotKeys![0])), position)
    setFiles(prev => combineFiles([...prev, ...added]))
    senderRef.current.focus()
  }

  useOnWorkspaceReferenceDrag(({ projectId, target, files: dropped }) => {
    const matches = target === composerCardRef.current && projectId === effectiveProjectId && attachable && !preparing
    setWorkspaceDragging(matches && dropped === undefined)
    if (matches && dropped) pickWorkspaceFiles(dropped, 'end')
  })
  useEffect(() => { setWorkspaceDragging(false) }, [effectiveProjectId, preparing, attachable])

  const isMaxFiles = files.length >= MAX_FILES
  const uploadedFiles = files.filter(file => !file.slotKeys)

  const removeFile = (id: string) => {
    setFiles((prev) => prev.filter((f) => f.id !== id))
  }

  // Backspace on an empty editable area peels off attachments one at a time
  // (last-added first), the familiar chip-input behaviour. Only fires when the
  // area is truly empty — no text AND no skill pills — so pill backspacing (the
  // Sender's own handling) is never pre-empted.
  const backspaceRemovesFile =
    draft === '' && pickedSkills.length === 0 && !files.some(file => file.slotKeys) && uploadedFiles.length > 0
  const removeLastFile = () => {
    setFiles((prev) => prev.slice(0, -1))
  }

  const projectMenuItems: MenuProps['items'] = hasProjectPicker
    ? [
        // One flat list: the default project is listed inline with the rest
        // instead of being hoisted into its own section above a divider.
        ...projects.map((p) => ({
          key: p.id,
          icon: <FolderIcon className="h-4 w-4" />,
          // Capped + truncated: an antd menu sizes itself to its widest row, so
          // one long project name stretched the whole panel past the viewport.
          // The full name stays reachable via the row's native tooltip.
          label: (
            <span
              className="block max-w-[240px] text-xs truncate"
              title={p.name}
            >
              {p.name}
            </span>
          ),
          onClick: () => {
            setPickedProjectId(p.id)
            onProjectChange?.(p.id)
          }
        })),
        ...(projects.length > 0 ? [{ type: 'divider' as const }] : []),
        {
          key: '__create__',
          icon: <AddIcon className="h-4 w-4" />,
          label: <span className="text-xs">{t.home.createProject}</span>,
          onClick: () => setCreateOpen(true)
        }
      ]
    : undefined

  // The picker's own label, named once so the trigger can both render it
  // truncated and hand the full string to its tooltip. No separate default
  // fallback: `effectiveProject` resolves it, and it is only rendered under
  // `hasProjectPicker`, so reaching the placeholder means there are no projects.
  const pickerLabel = effectiveProject?.name ?? t.home.noProject

  // Shared design-spec status glyphs (single source in TaskPlan). `loading`
  // gates the running spinner — a "running" item with no live turn is stale
  // plan-file state and degrades to the paused glyph.

  const doneCount =
    thinking?.tasks.filter((t) => t.status === 'done').length ?? 0
  const totalCount = thinking?.tasks.length ?? 0
  // "Running" is only trusted while THIS turn actually reported plan
  // activity: the plan file keeps its last "in_progress" row across turns
  // (interrupted or unrelated ones), and animating it on every send reads as
  // phantom activity.
  const planInterrupted = thinking?.planInterrupted ?? false
  const planLive = !!(loading && thinking?.planActive && !planInterrupted)
  const runningTask = planLive
    ? thinking?.tasks.find((t) => t.status === 'running')
    : undefined
  const taskHeading = <span className="flex shrink-0 items-center gap-1">
    <span className={`flex h-5.5 w-5.5 items-center justify-center ${planLive ? 'msa-agent-working' : ''}`}>
      {planInterrupted ? <TaskPausedIcon className="h-5.5 w-5.5 text-msa-text-3" /> : <IconTask className="h-5.5 w-5.5" />}
    </span>
    <span className="text-sm font-medium text-msa-text-1">{t.home.thinkingTasks}</span>
    <span className="rounded-md bg-msa-bg-1/80 px-1.5 py-0.5 text-xs text-msa-text-3">{doneCount}/{totalCount}</span>
    {planInterrupted && <span className="text-xs text-msa-text-3">{t.chat.turnInterrupted}</span>}
  </span>
  const fileHeading = <span className="flex shrink-0 items-center gap-1">
    <IconFolder className="h-5.5 w-5.5" />
    <span className="ml-1 text-sm font-medium text-msa-text-1">{t.home.thinkingFiles}</span>
    <span className="rounded-md bg-msa-bg-1/80 px-1.5 py-0.5 text-xs text-msa-text-3">{thinking?.files?.length}</span>
  </span>

  return (
    <>
      {/* Outer wrapper: gradient when thinking, plain otherwise.
          Non-thinking keeps 3px padding so the card's focus glow (::before at
          inset:-3px) stays inside this box and never bleeds out to trigger a
          scrollbar on an ancestor scroll container. */}
      <div
        className={`relative flex flex-col rounded-3xl ${
          thinking ? 'composer-thinking-wrapper p-5 gap-3' : 'p-[3px]'
        }`}
        data-interrupted={planInterrupted}
      >
        {/* Ambient motion while a task is ACTUALLY running this turn (same
            planActive gate as the spinner). Fades in/out via opacity transition
            so it never "pops" on/off. */}
        {thinking && (
          <div
            className={`composer-motion-layer transition-opacity duration-700 ease-in-out ${
              planLive ? 'opacity-100' : 'opacity-0 pointer-events-none'
            }`}
            data-live={planLive}
            aria-hidden
          >
            <span />
            <span />
            <span />
            <span />
            <span />
            <span />
          </div>
        )}
        {thinking && (totalCount > 0 || !!thinking.files?.length) && (
          <div>
            <div className="composer-thinking-summary" data-expanded={thinkingExpanded} aria-hidden={thinkingExpanded} inert={thinkingExpanded}>
              <div className="min-h-0 overflow-hidden">
                <button
                  ref={thinkingTriggerRef}
                  type="button"
                  aria-expanded={thinkingExpanded}
                  onClick={event => {
                    thinkingFocusTarget.current = event.detail === 0 ? 'close' : null
                    setThinkingExpanded(true)
                  }}
                  className="composer-thinking-control flex w-full cursor-pointer items-center gap-4 rounded-lg border-none bg-transparent px-0 py-1 text-left"
                >
                  {totalCount > 0 && taskHeading}
                  {!!thinking.files?.length && fileHeading}
                  {runningTask && <span className="flex min-w-0 flex-1 justify-end">
                    <Typography.Text ellipsis={{ tooltip: `${t.home.runningTask}${runningTask.label}` }} className="min-w-0 text-msa-text-3">
                      <span className="text-xs">{t.home.runningTask}{runningTask.label}</span>
                    </Typography.Text>
                  </span>}
                </button>
              </div>
            </div>
            <div role="region" aria-label={`${t.home.thinkingTasks} / ${t.home.thinkingFiles}`}
              data-expanded={thinkingExpanded}
              aria-hidden={!thinkingExpanded}
              inert={!thinkingExpanded}
              onKeyDown={event => {
                if (event.key === 'Escape') {
                  event.stopPropagation()
                  thinkingFocusTarget.current = 'trigger'
                  setThinkingExpanded(false)
                }
              }}
              className="composer-thinking-details">
              <div className="min-h-0 overflow-hidden">
                <div className="relative">
                  <IconButton ref={thinkingCloseRef} size="sm" aria-label={t.nav.collapse}
                    className="composer-thinking-control absolute right-0 top-0 text-msa-text-3" icon={<CloseIcon className="h-4 w-4" />}
                    onClick={event => {
                      thinkingFocusTarget.current = event.detail === 0 ? 'trigger' : null
                      setThinkingExpanded(false)
                    }} />
                  {totalCount > 0 && <section className="flex flex-col gap-3">
                    <div className="min-h-6 pr-8">{taskHeading}</div>
                    <div className="composer-thinking-tasks max-h-60 overflow-y-auto overscroll-contain rounded-3xl border border-msa-line-1 bg-msa-bg-1/80 p-4">
                      {thinking.tasks.map((task, index) => <div key={task.id} className="flex gap-2 text-sm">
                        <div className="flex flex-col items-center self-stretch">
                          <span className="flex h-5 w-5 shrink-0 items-center justify-center overflow-hidden">{taskStatusIcon(task.status, planLive)}</span>
                          {index < totalCount - 1 && <span className="w-0 flex-1 border-0 border-l border-dashed border-msa-line-2" />}
                        </div>
                        <span className={`min-w-0 flex-1 whitespace-pre-wrap break-words ${index < totalCount - 1 ? 'pb-4' : ''} ${task.status === 'done' || task.status === 'running' ? 'text-msa-text-1' : 'text-msa-text-3'}`}>{task.label}{planInterrupted && task.status === 'running' && <span className="ml-2 text-xs text-msa-text-3">{t.chat.turnInterrupted}</span>}</span>
                      </div>)}
                    </div>
                  </section>}
                  {!!thinking.files?.length && <section className={`flex flex-col gap-3 ${totalCount > 0 ? 'mt-4' : ''}`}>
                    <div className="min-h-6 pr-8">{fileHeading}</div>
                    <div className="composer-thinking-files flex max-h-60 flex-col gap-3 overflow-y-auto overscroll-contain rounded-3xl border border-msa-line-1 bg-msa-bg-1/80 p-4">
                      {thinking.files.map(file => {
                        const clickable = !file.deleted && !!file.path && !!onOpenFile
                        const content = <>
                          <FileTypeIcon name={file.name} className={`h-4 w-4 shrink-0 ${file.deleted ? 'opacity-50' : ''}`} />
                          <span className={`min-w-0 break-words [overflow-wrap:anywhere] ${file.deleted ? 'line-through' : ''}`}>{file.name}</span>
                          {file.deleted && <span className="shrink-0 text-xs text-msa-text-3">{t.home.fileDeleted}</span>}
                        </>
                        return clickable
                          ? <button key={file.id} type="button" className="flex shrink-0 cursor-pointer items-center gap-2 border-none bg-transparent p-0 text-left text-sm text-msa-text-1 hover:text-msa-text-brand1" onClick={() => onOpenFile?.(file.path!)}>{content}</button>
                          : <div key={file.id} className={`flex shrink-0 items-center gap-2 text-sm ${file.deleted ? 'text-msa-text-3' : 'text-msa-text-1'}`}>{content}</div>
                      })}
                    </div>
                  </section>}
                </div>
              </div>
            </div>
          </div>
        )}

        {/* PendingInputs uses a negative margin to join the card. Keep the
            mode row above that pair, including while the queue animates. */}
        {(modeSelection || hasProjectPicker) && <div className={`flex min-w-0 items-center justify-end gap-2 ${thinking ? '' : 'mb-2'}`}>
          {modeSelection && <ExecutionModeSelector selection={modeSelection} disabled={loading} />}
          {hasProjectPicker && projectMenuItems && (
            <div className="min-w-0">
              <Dropdown
                menu={{ items: projectMenuItems }}
                trigger={['click']}
                onOpenChange={setProjectMenuOpen}
              >
                <Button
                  size="small"
                  type="text"
                  className="!max-w-[min(240px,100%)] !text-xs !text-msa-text-3"
                  title={pickerLabel}
                >
                  <span className="min-w-0 truncate">{pickerLabel}</span>
                  <CaretDownIcon
                    className={`ml-1 h-2.25 w-2.25 shrink-0 transition-transform duration-200 ${
                      projectMenuOpen ? 'rotate-180' : ''
                    }`}
                  />
                </Button>
              </Dropdown>
            </div>
          )}
        </div>}

        <PendingInputs sessionId={sessionId ?? null} inputs={pendingInputs} turnId={turnId}
          compact={!!thinking} disabled={preparing || hasUploading} promoteDisabled={contextBusy || contextStopping}
          onEdit={editPendingInput} onPromoted={onInputPromoted} onError={onError} />

        <div className="relative">
        {/* Card-style composer container */}
        <div ref={composerCardRef} data-workspace-drop-project={attachable && !preparing ? effectiveProjectId : undefined}
          className="composer-card relative flex flex-col rounded-3xl border border-msa-line-1 bg-msa-bg-1 p-5 shadow-msa-m">
          {workspaceDragging && <div className="pointer-events-none absolute inset-0 z-20 flex items-center justify-center rounded-3xl border-2 border-dashed border-msa-text-brand1 bg-msa-bg-1/90 px-5 text-sm text-msa-text-brand1">
            {isMaxFiles ? t.home.maxFilesReached : t.home.workspaceDropHint}
          </div>}
          {/* Sender (textarea) with slash-command suggestion */}
          <FileMentionPicker key={`${draftKey ?? sessionId}:${effectiveProjectId}`}
            senderRef={senderRef} projectId={effectiveProjectId}
            disabled={!attachable || preparing} atLimit={isMaxFiles}
            canPickWorkspace={entry => {
              const existing = files.find(f => f.projectId === effectiveProjectId && f.path === entry.path)
              return entry.project_id === effectiveProjectId && (existing ? !!existing.slotKeys : !isMaxFiles)
            }}
            onOpen={closeSuggestions} onPickWorkspace={entry => pickWorkspaceFiles([entry])}
            onPickExternal={kind => (kind === 'file' ? fileInputRef : folderInputRef).current?.click()}>
          <div>
            <Dropdown
              open={suggestOpen && filteredSuggestions.length > 0}
              placement="top"
              popupRender={() => (
                <div
                  ref={suggestListRef}
                  id={suggestionId}
                  role="listbox"
                  aria-label={t.slash.commands + ' / ' + t.slash.skills}
                  className="max-h-72 w-fit max-w-[min(420px,80cqw)] overflow-y-auto overscroll-contain rounded-2xl border border-msa-line-1 bg-msa-bg-1 p-2 shadow-msa-m"
                >
                  {filteredSuggestions.map((item, idx) => {
                    const reason = item.kind === 'command' && disabledReason(item.name)
                    const groupStart = item.kind !== filteredSuggestions[idx - 1]?.kind
                    return (
                      <div key={item.kind === 'skill' ? item.id : item.label}>
                        {groupStart && filteredSuggestions[0].kind === 'command' && (
                          <div className={`px-3 py-1 text-xs font-medium text-msa-text-2 ${idx ? 'mt-1 border-t border-msa-line-1 pt-2' : ''}`}>
                            {item.kind === 'skill' ? t.slash.skills : t.slash.commands}
                          </div>
                        )}
                        <div
                          id={`${suggestionId}-${idx}`}
                          role="option"
                          aria-selected={idx === suggestIndex}
                          ref={idx === suggestIndex ? activeSuggestRef : undefined}
                          className={`flex cursor-pointer items-baseline gap-2 rounded-lg px-3 py-2 text-sm transition-colors ${
                            idx === suggestIndex
                              ? 'bg-msa-fill-4 text-msa-text-brand1'
                              : 'text-msa-text-1 hover:bg-msa-fill-4 hover:text-msa-text-brand1'
                          }`}
                          onMouseMove={() => { if (idx !== selection) setSelection(idx) }}
                          onMouseDown={(event) => {
                            event.preventDefault()
                            selectSuggestion(item)
                          }}
                        >
                          <span className={`max-w-[60%] truncate font-medium ${reason ? 'text-msa-text-3' : ''}`}>{item.label}</span>
                          {item.kind === 'command' ? (
                            <>
                              {item.alias && <span className="shrink-0 text-xs text-msa-text-3">{item.alias}</span>}
                              <span className="min-w-0 flex-1 text-xs whitespace-normal text-msa-text-2">
                                {reason || t.slash[item.name]}
                              </span>
                            </>
                          ) : item.desc && <SuggestionDesc text={item.desc} />}
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            >
              <div onPasteCapture={handlePasteCapture}>
                <StableSender
                  ref={senderRef}
                  disabled={preparing}
                  slotConfig={ALWAYS_SLOT_MODE}
                  onChange={(v, _e, slotCfg) => {
                    if (restoringSender.current) return
                    setDraft(v)
                    // Backspacing a pill away cancels that pick — keep only
                    // entries whose slot key survived in the editable area.
                    setPickedSkills((prev) => {
                      if (prev.length === 0) return prev
                      const alive = new Set(
                        (slotCfg ?? [])
                          .filter((s) => s.type === 'tag')
                          .map((s) => s.key)
                      )
                      const next = prev.filter((p) => alive.has(p.key))
                      return next.length === prev.length ? prev : next
                    })
                    setFiles(prev => syncWorkspaceFiles(prev, slotCfg ?? []))
                    onType?.()
                    if (/(?:^|\s)\/$/.test(v)) {
                      openSuggestions()
                    } else if (!v.includes('/')) {
                      closeSuggestions()
                    }
                  }}
                  onSubmit={handleSubmit}
                  // Pasted screenshots / OS-clipboard files become attachments,
                  // same pipeline as the picker button. (Rich text needs no
                  // handling: Sender's slot-mode paste already inserts only
                  // text/plain, so styles never enter the editable area.)
                  onPasteFile={addFiles}
                  onKeyDown={(e) => {
                    // Handle suggestions before Sender's own Enter handler.
                    if (e.nativeEvent.isComposing || e.keyCode === 229) return false
                    handleSuggestionKeyDown(e)
                    if (e.defaultPrevented) return false
                    // Empty input + attachments: Backspace removes the last
                    // attachment instead of doing nothing.
                    if (e.key === 'Backspace' && backspaceRemovesFile) {
                      e.preventDefault()
                      removeLastFile()
                      return false
                    }
                    if (
                      e.key === 'Enter' &&
                      !e.shiftKey &&
                      !e.metaKey &&
                      !e.ctrlKey &&
                      !e.altKey
                    ) {
                      e.preventDefault()
                      if (preparing || e.repeat) return false
                      handleSubmit(draft)
                      return false
                    }
                  }}
                  onCancel={onCancel}
                  loading={preparing}
                  placeholder={placeholder ?? t.home.placeholder}
                  autoSize={autoSize}
                  suffix={false}
                  className="!border-none !bg-transparent !shadow-none !p-0"
                  styles={{
                    input: !mounted
                      ? {
                          height: (autoSize.minRows || 1) * 14
                        }
                      : undefined
                  }}
                  classNames={{
                    input: '!bg-transparent outline-none',
                    content: '!p-0',
                    footer: '!p-0'
                  }}
                  header={
                    uploadedFiles.length > 0 || (visionOff && hasImageFile) ? (
                      <div className="flex flex-wrap gap-2 pb-3">
                        {uploadedFiles.map((f) => (
                          <FileCard
                            key={f.id}
                            name={f.name}
                            byte={f.byte}
                            type={f.type}
                            src={f.src}
                            status={f.status}
                            onRetry={() => void uploadOne(f)}
                            removable
                            onRemove={() => removeFile(f.id)}
                          />
                        ))}
                        {/* One notice for the whole group rather than a
                            per-chip tooltip: the user has to learn this BEFORE
                            sending, and a tooltip is easy to never hover.
                            The remedy is a button rather than a longer
                            sentence — the settings page is one click away, so
                            explaining the route costs more words than walking
                            it. */}
                        {visionOff && hasImageFile ? (
                          <div className="w-full text-[11px] leading-snug text-msa-text-2">
                            {catalogNoImage ? t.home.visionCatalogNotice : t.home.visionOffNotice}{' '}
                            <button
                              type="button"
                              onClick={enableVision}
                              disabled={modelControlsBusy}
                              className="cursor-pointer border-none bg-transparent p-0 text-[11px] font-medium leading-snug text-msa-text-brand1 underline underline-offset-2 focus-visible:outline focus-visible:outline-msa-line-3 disabled:cursor-not-allowed disabled:text-msa-text-disabled"
                            >
                              {t.home.visionOffAction}
                            </button>
                          </div>
                        ) : null}
                      </div>
                    ) : undefined
                  }
                  footer={
                    <div ref={toolbarRef} className="relative flex items-center justify-between gap-3 pt-3">
                      <div
                        onMouseDownCapture={(e) => {
                          // React capture includes portaled menus outside the DOM subtree.
                          pillsMouseDownRef.current = e.nativeEvent
                        }}
                        className={`flex min-w-0 flex-nowrap items-center gap-2.5 ${
                          pillsExpanded && !pillsInline
                            ? 'absolute inset-x-0 bottom-0 z-10 overflow-x-auto bg-msa-bg-1 pt-3'
                            : pillsInline ? '' : 'relative overflow-hidden'
                        }`}
                      >
                        {/* Toggle button: shown only while collapsed */}
                        {!pillsExpanded && !pillsInline && (
                          <Tooltip title={t.nav.expand}>
                            <IconButton
                              aria-label={t.nav.expand}
                              icon={<SlidersIcon className="h-5 w-5" />}
                              onClick={() => setPillsExpanded(true)}
                            />
                          </Tooltip>
                        )}

                        <div
                          ref={pillsRef}
                          inert={!pillsExpanded && !pillsInline}
                          className={`flex min-w-0 flex-nowrap items-center gap-2.5 ${
                            pillsInline
                              ? ''
                              : pillsExpanded
                                ? 'w-max shrink-0'
                                : 'invisible pointer-events-none absolute w-min'
                          }`}
                        >
                          {/* Model pill */}
                          <ModelSelector
                            disabled={modelControlsBusy}
                            models={models}
                            providers={providers}
                            settings={settings}
                            effort={activeModel ? modelSelection.reasoningEfforts[activeModel.id] : undefined}
                            onSelectModel={selectModel}
                            onThinkingChange={(id, effort) => {
                              void changeThinking(id, effort)
                            }}
                          />

                          {/* MCP pill */}
                          <McpSelector
                            items={mergedMcps}
                            // Any selected project counts — including the home
                            // page's project picker — so the settings link
                            // targets that project's MCP tab.
                            project={effectiveProject}
                          />

                          {/* Skills pill */}
                          <SkillSelector
                            items={mergedSkills}
                            project={effectiveProject}
                          />

                          {/* Project-level authorization mode — same pill as
                              the model/MCP/skill selectors. Label IS the mode;
                              switching persists to the project and hot-applies
                              to live runtimes. */}
                          <Dropdown
                            trigger={['click']}
                            onOpenChange={setPermMenuOpen}
                            classNames={{
                              itemContent: 'text-xs'
                            }}
                            menu={{
                              selectedKeys: [permMode],
                              items: [
                                {
                                  key: 'ask',
                                  label: t.home.permAlwaysAsk,
                                  onClick: () => switchPermMode('ask')
                                },
                                {
                                  key: 'auto',
                                  label: t.home.permDecide,
                                  onClick: () => switchPermMode('auto')
                                },
                                {
                                  key: 'full-access',
                                  label: t.home.permFullAccess,
                                  onClick: () => switchPermMode('full-access')
                                }
                              ]
                            }}
                          >
                            <PillButton open={permMenuOpen}>
                              {permMode === 'full-access'
                                ? t.home.permFullAccess
                                : permMode === 'auto'
                                  ? t.home.permDecide
                                  : t.home.permAlwaysAsk}
                            </PillButton>
                          </Dropdown>

                          {/* Search-not-configured hint: only when search is on
                              but its provider has no key. Uses PillButton (not a
                              hand-rolled button) so the background, padding and
                              height match the selector pills exactly — copying its
                              classes by hand drifted on all of them. `caret={false}`:
                              it navigates rather than opening a panel. */}
                          {searchNeedsKey && (
                            <Tooltip title={t.home.searchUnconfiguredTip}>
                              <PillButton
                                caret={false}
                                onClick={() => navigate('/settings/search')}
                                icon={<EditIcon className="h-4 w-4" />}
                                className="!text-msa-text-3"
                              >
                                {t.home.searchUnconfigured}
                              </PillButton>
                            </Tooltip>
                          )}
                        </div>
                      </div>

                      {/* Right: attach + send */}
                      <div ref={toolbarActionsRef} className="flex shrink-0 items-center gap-2">
                        {sessionId && <>
                          <ContextMeter ref={meter} onCompactReason={setCompactReason}
                            key={sessionId} sessionId={sessionId} loading={chatLoading}
                            stopping={contextStopping}
                            selectionKey={`${modelSelection.modelId}:${modelSelection.reasoningEfforts[modelSelection.modelId]}`}
                            onBusy={setContextBusy} onComplete={onContextComplete}
                            onActivityChange={onContextActivityChange} onError={onError} />
                          <span aria-hidden="true" className="h-4 w-px shrink-0 bg-msa-line-1" />
                        </>}
                        {attachable && (
                          <>
                            <input
                              ref={fileInputRef}
                              type="file"
                              multiple
                              className="hidden"
                              onChange={handleFileChange}
                            />
                            <input ref={folderInputRef} type="file" multiple className="hidden"
                              onChange={handleFolderChange} />
                            <Tooltip
                              title={
                                isMaxFiles
                                  ? t.home.maxFilesReached
                                  : t.home.addFile
                              }
                            >
                              <IconButton
                                icon={<AddIcon className="h-5 w-5" />}
                                variant="tonal"
                                onClick={() => fileInputRef.current?.click()}
                                disabled={isMaxFiles}
                              />
                            </Tooltip>
                          </>
                        )}
                        <Tooltip key={showStop ? 'stop' : 'send'}
                          // `open` is only forced for the no-model hint (Enter has
                          // no hover to rely on); otherwise undefined leaves the
                          // tooltip in its normal hover mode.
                          open={
                            !showStop && modelMissing && modelHintOpen ? true : undefined
                          }
                          title={
                            showStop
                              ? t.home.stop
                              : modelMissing
                                ? t.home.modelRequired
                                : command ? t.slash.run : t.home.send
                          }
                        >
                          {(
                            // A disabled button fires no pointer events, so the
                            // wrapper is what the tooltip hovers on — without it
                            // the "pick a model" hint would be unreachable.
                            <span
                              onMouseEnter={() => {
                                if (!showStop && modelMissing) setModelHintOpen(true)
                              }}
                            >
                              <IconButton
                                aria-label={showStop ? t.home.stop : command ? t.slash.run : t.home.send}
                                className="disabled:pointer-events-none"
                                variant="primary"
                                icon={showStop
                                  ? <span className="block h-2.5 w-2.5 rounded-[2px] bg-current" />
                                  : <SendIcon className="h-5 w-5" />}
                                onClick={() => showStop ? onCancel?.() : handleSubmit(draft)}
                                disabled={showStop ? contextStopping : !canSend}
                              />
                            </span>
                          )}
                        </Tooltip>
                      </div>
                    </div>
                  }
                />
              </div>
            </Dropdown>
          </div>
          </FileMentionPicker>
        </div>
        </div>
      </div>

      {hasProjectPicker && (
        <NewProjectModal
          open={createOpen}
          onClose={() => setCreateOpen(false)}
          onCreated={(p) => {
            setCreateOpen(false)
            setProjects((prev) => [...prev, p])
            setPickedProjectId(p.id)
            onProjectChange?.(p.id)
            // The local push above only feeds this picker. `projects` is loader
            // data, and the sidebar renders from it — without this the new
            // project is missing there, and the next composer instance seeds
            // from the snapshot and drops it from the picker too.
            revalidator.revalidate()
          }}
        />
      )}
    </>
  )
}
