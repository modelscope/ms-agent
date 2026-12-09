import { draftFromMessage, readComposerDraft, saveComposerDraft, registerComposer, shouldRestoreSubmittedDraft, type ComposerDraft } from '~/lib/composerDraft'
import { PendingInputs } from '~/components/chat/PendingInputs'
import type { PendingInput } from '~/lib/sessionChat'
import { App, Button, Dropdown, Tooltip, Typography } from 'antd'
import type { MenuProps } from 'antd'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useNavigate, useRevalidator, useRouteLoaderData } from 'react-router'
import type { loader as appLoader } from '~/layouts/app'
import { taskStatusIcon } from '~/components/messages/TaskPlan'
import IconFolder from '~/assets/icons/folder.svg?react'
import IconTask from '~/assets/icons/task.svg?react'
import { NewProjectModal } from '~/components/project/NewProjectModal'
import { PillButton } from './PillButton'
import { api } from '~/lib/api'
import { useSessionModel, type SessionModelSelection } from '~/lib/sessionModel'
import { useModelChanged } from '~/lib/modelChanged'
import {
  useOnMcpSkillChanged,
  useOnModelsChanged,
  useOnProjectSettingsChanged,
  useOnProjectsChanged,
  dispatchModelsChanged,
  dispatchWorkspaceChanged
} from '~/lib/events'
import type { AgentInput, ChatFileRef } from '~/lib/agentProvider'
import { useT } from '~/lib/i18n'
import { clientId } from '~/lib/clientId'
import type {
  AgentSettings,
  Mcp,
  Model,
  PermissionMode,
  Project,
  Provider,
  ReasoningEffort,
  Scope,
  SearchSettings,
  Skill
} from '~/lib/types'
import { FileCard, FileTypeIcon, fileToAttached } from './FileCard'
import type { AttachedFile } from './FileCard'
import { IconButton } from './IconButton'
import { StableSender } from './StableSender'
import type { SenderHandle } from './StableSender'
import type { SlotConfigType } from '@ant-design/x/es/sender'
import type { MessageSegment } from '~/lib/agentProvider'
import { ModelSelector } from './ModelSelector'
import { McpSelector } from './McpSelector'
import { SkillSelector } from './SkillSelector'
import './Composer.css'
import { ContextMeter, type ContextActivity } from './ContextMeter'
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
  files?: ThinkingFile[]
}

interface ComposerProps {
  draftKey?: string | null
  focusOnMount?: boolean

  sessionId?: string | null
  onContextComplete?: () => void
  onContextActivityChange?: (activity: ContextActivity) => void
  modelSelection?: SessionModelSelection
  modelSelectionDisabled?: boolean
  onError: (error: unknown, message?: AgentInput['message']) => void
  onSubmit: (
    text: string,
    files?: ChatFileRef[],
    /** Ordered configuration-style segments (text + skill pills) exactly as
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
        className="min-w-0 flex-1 truncate text-xs text-msa-text-3"
      >
        {text}
      </span>
    </Tooltip>
  )
}

export function Composer({
  draftKey,
  focusOnMount,

  sessionId,
  onContextComplete,
  onContextActivityChange,
  modelSelection: providedSelection,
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
  const [contextBusy, setContextBusy] = useState(false)
  const [contextStopping, setContextStopping] = useState(false)
  const loading = chatLoading || contextBusy || contextStopping
  const stopContext = async () => {
    if (!sessionId || contextStopping) return
    setContextStopping(true)
    try {
      await api.interruptChat(sessionId)
    } catch (error) { onError(error) } finally { setContextStopping(false) }
  }
  const onCancel = contextBusy || contextStopping ? stopContext : cancelChat
  const autoSize = autoSizeProp ?? { minRows: 1, maxRows: 6 }
  const { t } = useT()
  const { message } = App.useApp()
  const navigate = useNavigate()
  const revalidator = useRevalidator()

  // Projects/models/providers/settings and the global MCP + Skill lists are
  // resolved by the app layout's loader, so they are available before the first
  // render instead of arriving mid-flight and resizing the pill row.
  const appData = useRouteLoaderData('layouts/app') as
    | Awaited<ReturnType<typeof appLoader>>
    | undefined
  const hasAppData = !!appData

  // Prevent SSR hydration flash: fix height until client mount
  const [mounted, setMounted] = useState(false)
  useEffect(() => {
    setMounted(true)
  }, [])

  const [draft, setDraft] = useState('')
  const [files, setFiles] = useState<AttachedFile[]>([])
  const fileInputRef = useRef<HTMLInputElement>(null)
  const [thinkingExpanded, setThinkingExpanded] = useState(false)
  const thinkingTriggerRef = useRef<HTMLButtonElement>(null)
  const thinkingCloseRef = useRef<HTMLButtonElement>(null)
  const thinkingTasksRef = useRef<HTMLDivElement>(null)
  const thinkingFilesRef = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    if (!thinkingExpanded) return
    const lists = [thinkingTasksRef.current, thinkingFilesRef.current].filter(list => list !== null)
    const measure = () => {
      for (const list of lists) {
        const fourth = list.children[3]
        if (!fourth) {
          list.style.removeProperty('max-height')
          continue
        }
        const row = fourth.getBoundingClientRect()
        const padding = list === thinkingTasksRef.current
          ? parseFloat(getComputedStyle(fourth.lastElementChild!).paddingBottom)
          : 0
        const height = row.top - list.getBoundingClientRect().top + list.scrollTop + (row.height - padding) / 2
          + parseFloat(getComputedStyle(list).borderBottomWidth)
        list.style.maxHeight = `${height}px`
      }
    }
    const observer = new ResizeObserver(measure)
    for (const list of lists) {
      observer.observe(list)
      for (const row of Array.from(list.children).slice(0, 4)) observer.observe(row)
    }
    measure()
    return () => observer.disconnect()
  }, [thinkingExpanded, thinking?.tasks, thinking?.files])
  const previousThinkingExpanded = useRef(false)
  useEffect(() => {
    if (thinkingExpanded) thinkingCloseRef.current?.focus({ preventScroll: true })
    else if (previousThinkingExpanded.current) thinkingTriggerRef.current?.focus({ preventScroll: true })
    previousThinkingExpanded.current = thinkingExpanded
  }, [thinkingExpanded])
  const [draftDelivery, setDraftDelivery] = useState<'queue' | undefined>()
  const hasPendingInputs = pendingInputs.some(item => (!item.dispatching && item.submitted_at === undefined) || item.held)
  useEffect(() => {
    if (hasPendingInputs) setThinkingExpanded(false)
  }, [hasPendingInputs])
  // Drives the project-picker caret flip (antd Dropdown owns the panel).
  const [projectMenuOpen, setProjectMenuOpen] = useState(false)
  // Project-level authorization mode selector (ask / auto / full-access).
  const [permMenuOpen, setPermMenuOpen] = useState(false)
  // Optimistic override after a switch — reset when the project changes.
  const [permModeLocal, setPermModeLocal] = useState<PermissionMode | null>(
    null
  )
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

  // Toolbar data comes from the app layout's loader, so the pills render their
  // real labels in the very first paint. Seeding state (rather than reading the
  // loader on every render) keeps the optimistic updates below working: a model
  // switch shows immediately without waiting for a revalidation.
  const [models, setModels] = useState<Model[] | null>(appData?.models ?? null)
  const modelsRevision = useRef(0)
  const modelReadSeq = useRef(0)
  const modelWritePending = useRef(false)
  const modelsMounted = useRef(true)
  const [modelSaving, setModelSaving] = useState(false)
  useEffect(function guardModelRequests() {
    modelsMounted.current = true
    return () => { modelsMounted.current = false }
  }, [])
  const refreshModelList = useCallback(async () => {
    if (modelWritePending.current) return
    const version = modelsRevision.current
    const request = ++modelReadSeq.current
    const next = await api.listModels(undefined, { fresh: true })
    if (modelsMounted.current && !modelWritePending.current &&
      version === modelsRevision.current && request === modelReadSeq.current) {
      setModels(next)
    }
  }, [])
  const [providers, setProviders] = useState<Provider[] | null>(
    appData?.providers ?? null
  )
  const [globalSettings, setSettings] = useState<AgentSettings | null>(
    appData?.agentSettings ?? null
  )
  const draftSelection = useSessionModel(
    null,
    appData?.agentSettings.default_model_id ?? '',
    !providedSelection
  )
  const modelSelection = providedSelection ?? draftSelection
  const selectedProvider =
    models?.find((m) => m.id === modelSelection.modelId)?.provider_id ?? null
  const settings = globalSettings
    ? {
        ...globalSettings,
        default_model_id: modelSelection.modelId,
        default_provider_id: selectedProvider
      }
    : null
  const submitting = useRef(false)
  const draftRevision = useRef(0)
  const [preparing, setPreparing] = useState(false)
  // Global lists also come from the loader; only the project-scoped halves are
  // fetched here, since the project can be picked in this component (homepage).
  const [globalMcps, setGlobalMcps] = useState<Mcp[]>(appData?.globalMcps ?? [])
  const [globalSkills, setGlobalSkills] = useState<Skill[]>(
    appData?.globalSkills ?? []
  )
  const projectScope: Scope | null = effectiveProject
    ? `project:${effectiveProject.id}`
    : null
  const [projectMcps, setProjectMcps] = useState<{
    scope: Scope
    items: Mcp[]
  } | null>(null)
  const [projectSkills, setProjectSkills] = useState<{
    scope: Scope
    items: Skill[]
  } | null>(null)
  const [projectResourceRevision, setProjectResourceRevision] = useState(0)
  useEffect(() => {
    if (!projectScope) return
    let active = true
    api
      .listMcps(projectScope)
      .then((items) => {
        if (active) setProjectMcps({ scope: projectScope, items })
      })
      .catch(() => {
        if (active) setProjectMcps({ scope: projectScope, items: [] })
      })
    api
      .listSkills(projectScope)
      .then((items) => {
        if (active) setProjectSkills({ scope: projectScope, items })
      })
      .catch(() => {
        if (active) setProjectSkills({ scope: projectScope, items: [] })
      })
    return () => {
      active = false
    }
  }, [projectScope, projectResourceRevision])

  // Re-fetch when MCP/Skill config changes on the same page (e.g. toggled in
  // the project-detail MCPs tab while Composer is mounted above).
  const refreshMcpSkill = useCallback(() => {
    api
      .listMcps('global')
      .then(setGlobalMcps)
      .catch(() => setGlobalMcps([]))
    api
      .listSkills('global')
      .then(setGlobalSkills)
      .catch(() => setGlobalSkills([]))
    setProjectResourceRevision((revision) => revision + 1)
  }, [])
  useOnMcpSkillChanged(refreshMcpSkill)

  // Re-fetch when the model catalog changes elsewhere (Settings → Models, or an
  // external API call relayed by the server-event bridge). The picker seeds
  // these from the loader once at mount, so without this a new model never
  // appears until the component remounts.
  const refreshModels = useCallback(() => {
    api
      .listProviders()
      .then(setProviders)
      .catch(() => {})
    void refreshModelList().catch(() => {})
    api
      .getAgentSettings()
      .then(setSettings)
      .catch(() => {})
  }, [refreshModelList])
  useOnModelsChanged(refreshModels)

  // Web-search config is edited on Settings → Search and can arrive via an
  // external API call; both relay as a project-settings change. The pill seeds
  // from the loader once at mount, so without this a toggle elsewhere never
  // reflects here until the Composer remounts.
  const refreshSearchSettings = useCallback(() => {
    api
      .getSearchSettings()
      .then(setSearchSettings)
      .catch(() => {})
  }, [])
  useOnProjectSettingsChanged(refreshSearchSettings)

  // The picker seeds its project list from the loader once at mount; a project
  // added, renamed or removed elsewhere (or by an external API call) reaches it
  // through this event. Only meaningful when the picker is shown (homepage).
  const refreshProjects = useCallback(() => {
    if (!hasProjectPicker) return
    api
      .listProjects()
      .then(setProjects)
      .catch(() => {})
  }, [hasProjectPicker])
  useOnProjectsChanged(refreshProjects)

  const mergedMcps = useMemo(
    () => [
      ...globalMcps,
      ...(projectMcps?.scope === projectScope ? projectMcps.items : [])
    ],
    [globalMcps, projectMcps, projectScope]
  )
  const mergedSkills = useMemo(
    () => [
      ...globalSkills,
      ...(projectSkills?.scope === projectScope ? projectSkills.items : [])
    ],
    [globalSkills, projectSkills, projectScope]
  )

  // Web-search config is GLOBAL, so it is resolved once by the app layout's
  // loader rather than per Composer mount — asking again on every session switch
  // both repeated a settled question and flashed the pill in a beat after paint.
  // Seeded into state so the fallback below can fill it when this Composer is
  // mounted outside that layout.
  const [searchSettings, setSearchSettings] = useState<SearchSettings | null>(
    appData?.searchSettings ?? null
  )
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

  useEffect(() => {
    // Everything here already arrived with the layout loader on the normal
    // path; this only covers a Composer mounted outside that layout, where
    // there is no loader data to seed from.
    if (hasAppData) return
    Promise.all([api.listProviders(), refreshModelList(), api.getAgentSettings()])
      .then(([ps, , s]) => {
        setProviders(ps)
        setSettings(s)
      })
      // `null` is what makes ModelSelector show a skeleton, so leaving it there
      // on failure means a picker that never stops loading. `[]` lets it say
      // there is nothing to pick, which is at least a resolved answer.
      .catch(() => {
        setProviders([])
        setModels([])
      })
    api
      .listMcps('global')
      .then(setGlobalMcps)
      .catch(() => setGlobalMcps([]))
    api
      .listSkills('global')
      .then(setGlobalSkills)
      .catch(() => setGlobalSkills([]))
    api
      .getSearchSettings()
      .then(setSearchSettings)
      .catch(() => setSearchSettings(null))
    if (hasProjectPicker) {
      // Already `[]`, so this only keeps the rejection from going unhandled.
      api
        .listProjects()
        .then(setProjects)
        .catch(() => setProjects([]))
    }
  }, [hasProjectPicker, hasAppData, refreshModelList])

  const selectModel = async (providerId: string, modelId: string) => {
    if (modelWritePending.current) return
    try {
      setSettings(await modelSelection.select(providerId, modelId))
      void revalidator.revalidate()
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
  const focusAfterEdit = useRef(false)
  useEffect(() => {
    if (!preparing && focusAfterEdit.current) {
      focusAfterEdit.current = false
      senderRef.current?.focus()
    }
  }, [preparing])

  const draftSnapshot = useRef<ComposerDraft>({ text: draft, slots: [], skills: pickedSkills, files, delivery: draftDelivery })
  const draftReady = useRef(false)
  useEffect(() => {
    if (!draftKey || draftReady.current) return
    draftReady.current = true
    const saved = readComposerDraft(draftKey)
    if (saved) {
      setDraft(saved.text)
      setPickedSkills(saved.skills)
      setFiles(saved.files)
      setDraftDelivery(saved.delivery)
      senderRef.current?.insert(saved.slots, 'start')
      draftSnapshot.current = saved
    }
    if (focusOnMount) senderRef.current?.focus()
  }, [draftKey, focusOnMount])
  useEffect(() => {
    draftSnapshot.current = {
      text: draft, skills: pickedSkills, files, delivery: draftDelivery,
      slots: senderRef.current?.getValue()?.slotConfig ?? []
    }
  }, [draft, pickedSkills, files, draftDelivery])
  useEffect(() => {
    if (!draftKey) return
    const save = () => {
      const snapshot = draftSnapshot.current
      if (submitting.current || snapshot.files.some(file => file.status === 'uploading')) return false
      saveComposerDraft(draftKey, snapshot)
      return true
    }
    const unregister = registerComposer(draftKey, save)
    return () => { save(); unregister() }
  }, [draftKey])

  // ---- Slash-command suggestion panel ----
  const [suggestOpen, setSuggestOpen] = useState(false)
  const [suggestIndex, setSuggestIndex] = useState(0)
  const suggestOpenRef = useRef(false)

  const filteredSuggestions = useMemo(() => {
    if (!suggestOpen) return []
    const slashIdx = draft.lastIndexOf('/')
    if (slashIdx < 0) return skillSuggestions
    const query = draft.slice(slashIdx + 1).toLowerCase()
    return skillSuggestions.filter((s) => s.value.toLowerCase().includes(query))
  }, [suggestOpen, draft, skillSuggestions])

  const openSuggestions = useCallback(() => {
    setSuggestOpen(true)
    setSuggestIndex(0)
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
    setSuggestIndex(0)
    if (suggestListRef.current) suggestListRef.current.scrollTop = 0
  }, [filteredSuggestions])

  const selectSuggestion = useCallback(
    (item: { id: string; name: string; value: string }) => {
      draftRevision.current++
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
    [draft, closeSuggestions]
  )

  const handleSuggestionKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (!suggestOpenRef.current || filteredSuggestions.length === 0) return
      switch (e.key) {
        case 'ArrowDown':
          e.preventDefault()
          suggestKeyNavRef.current = true
          setSuggestIndex((i) => (i + 1) % filteredSuggestions.length)
          break
        case 'ArrowUp':
          e.preventDefault()
          suggestKeyNavRef.current = true
          setSuggestIndex(
            (i) =>
              (i - 1 + filteredSuggestions.length) % filteredSuggestions.length
          )
          break
        case 'Enter': {
          const picked = filteredSuggestions[suggestIndex]
          if (!picked) return
          e.preventDefault()
          e.stopPropagation()
          selectSuggestion(picked)
          break
        }
        case 'Escape':
          e.preventDefault()
          closeSuggestions()
          break
      }
    },
    [filteredSuggestions, suggestIndex, selectSuggestion, closeSuggestions]
  )

  // Default the picker to the default project when nothing is picked yet.
  // `effectiveProject` already reads through to it, but the pick still has to be
  // committed here: this is what tells the host, which routes the project_id the
  // request is sent with.
  useEffect(() => {
    if (hasProjectPicker && defaultProject && pickedProjectId === null) {
      setPickedProjectId(defaultProject.id)
      onProjectChange?.(defaultProject.id)
    }
  }, [hasProjectPicker, defaultProject, pickedProjectId, onProjectChange])

  // The project files land in: fixed project, or the picked one on the homepage
  // new-chat. Derived from `effectiveProject` so uploads and the pills can never
  // disagree about which project is meant — including the default the effect
  // above has yet to commit.
  const effectiveProjectId = effectiveProject?.id ?? null

  // Authorization mode of the effective project (optimistic local override
  // wins until the project changes). Persisted project-side; live runtimes are
  // hot-switched by the backend, so it applies to the current turn's next call.
  const permMode: PermissionMode =
    permModeLocal ?? effectiveProject?.permission_mode ?? 'ask'
  useEffect(() => {
    setPermModeLocal(null)
  }, [effectiveProjectId])

  const switchPermMode = async (mode: PermissionMode) => {
    if (!effectiveProjectId || mode === permMode) return
    setPermModeLocal(mode)
    try {
      await api.updateProject(effectiveProjectId, { permission_mode: mode }, { silent: true })
      // See updateSettings: the loader snapshot backing `projects` must not stay
      // on the old mode, or the composer remounted by the first message reads it
      // back out of `effectiveProject`.
      revalidator.revalidate()
    } catch (error) {
      setPermModeLocal(null)
      onError(error)
    }
  }

  const MAX_FILES = 10

  // Upload one attached file to <project>/user_files/ immediately on selection,
  // then stamp the real (deduped) path + raw URL the backend returns. Failures
  // flip the card to an 'error' state that the user can retry.
  const uploadOne = useCallback(
    async (att: AttachedFile) => {
      if (!effectiveProjectId) {
        setFiles((prev) =>
          prev.map((f) => (f.id === att.id ? { ...f, status: 'error' } : f))
        )
        return
      }
      setFiles((prev) =>
        prev.map((f) => (f.id === att.id ? { ...f, status: 'uploading' } : f))
      )
      try {
        const res = await api.uploadWorkspaceFile(
          effectiveProjectId,
          att.file,
          `user_files/${att.file.name}`,
          { dedup: true, silent: true }
        )
        const url = api.workspaceFileRawUrl(effectiveProjectId, res.path)
        setFiles((prev) =>
          prev.map((f) =>
            f.id === att.id ? { ...f, status: 'done', path: res.path, url } : f
          )
        )
        // The upload landed a new file in the workspace (user_files/…) — tell
        // the workspace panel / file tree so it shows up without a manual
        // refresh. Pass the real deduped path as an optimistic "exists" hint.
        dispatchWorkspaceChanged([res.path])
      } catch (error) {
        setFiles((prev) =>
          prev.map((f) => (f.id === att.id ? { ...f, status: 'error' } : f))
        )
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

  const hasUploading = files.some((f) => f.status === 'uploading')
  const hasReadyFiles = files.some((f) => f.status === 'done')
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
  }, [searchNeedsKey, sessionId, attachable])
  const visionOff = activeModel !== undefined && !activeModel.effective_supports_vision
  const catalogNoImage = !!activeModel?.catalog?.input_modalities.length &&
    !activeModel.catalog.input_modalities.includes('image')
  const modelControlsBusy = loading || preparing || modelSelectionDisabled || modelSaving
  const hasImageFile = files.some((f) => (f.type ?? '').startsWith('image'))
  const modelMissing =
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
  // Refresh the catalog without replacing this conversation's selection.
  useModelChanged(refreshModels)

  const changeThinking = async (modelId: string, effort: ReasoningEffort) => {
    if (modelId !== activeModel?.id || modelControlsBusy) return
    try {
      await modelSelection.setThinking(modelId, effort)
    } catch (error) {
      onError(error)
    } finally {
      if (modelsMounted.current) void revalidator.revalidate()
      dispatchModelsChanged()
    }
  }

  const enableVision = async () => {
    if (!activeModel || modelControlsBusy || modelWritePending.current) return
    const modelId = activeModel.id
    modelWritePending.current = true
    modelsRevision.current += 1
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
      modelsRevision.current += 1
      if (modelsMounted.current) {
        setModelSaving(false)
        void revalidator.revalidate()
      }
      dispatchModelsChanged()
    }
  }

  const editPendingInput = async (item: PendingInput) => {
    if (submitting.current || !senderRef.current || !item.revision) return
    draftRevision.current++
    const restored = draftFromMessage(item.request.message)
    submitting.current = true
    setPreparing(true)
    try {
      await api.withdrawInput(sessionId!, item.input_id, item.revision)
      saveComposerDraft(draftKey ?? sessionId!, restored)
      if (!senderRef.current) return
      senderRef.current.clear()
      senderRef.current.insert(restored.slots, 'start')
      setDraft(restored.text)
      setPickedSkills(restored.skills)
      setFiles(restored.files)
      setDraftDelivery(restored.delivery)
      draftSnapshot.current = restored
      closeSuggestions()
      focusAfterEdit.current = true
    } finally {
      submitting.current = false
      setPreparing(false)
    }
  }

  const handleSubmit = async (value: string) => {
    if (submitting.current || modelWritePending.current) return
    const text = value.trim()
    if (hasUploading) return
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
    const ready = files.filter((f) => f.status === 'done' && f.path)
    if (!text && ready.length === 0 && pickedSkills.length === 0) return
    const refs: ChatFileRef[] = ready.map((f) => ({
      name: f.name,
      path: f.path!,
      url: f.url,
      size: f.byte,
      type: f.type
    }))
    // Rebuild the ORDERED segments from the editable area's document-order
    // slot structure (free text nodes interleaved with skill pills) — the
    // flat (text, ids) pair would lose the interleaving.
    const slotCfg = senderRef.current?.getValue()?.slotConfig ?? []
    const segments: MessageSegment[] = []
    for (const node of slotCfg) {
      if (node.type === 'text') {
        const t = String((node as { value?: unknown }).value ?? '').trim()
        if (t) segments.push({ type: 'text', text: t })
      } else if (node.type === 'tag') {
        const pick = pickedSkills.find((p) => p.key === node.key)
        if (pick) segments.push({ type: 'skill', id: pick.id, name: pick.name })
      }
    }
    const hasSkill = segments.some((s) => s.type === 'skill')
    const sentDraft: ComposerDraft = { text: value, slots: slotCfg, skills: pickedSkills, files, delivery: draftDelivery }
    submitting.current = true
    setDraft('')
    setFiles([])
    setPickedSkills([])
    setDraftDelivery(undefined)
    senderRef.current?.clear()
    const emptyDraft: ComposerDraft = { text: '', slots: [], skills: [], files: [] }
    draftSnapshot.current = emptyDraft
    if (draftKey) saveComposerDraft(draftKey, emptyDraft)
    closeSuggestions()
    const submittedRevision = ++draftRevision.current
    submitting.current = false
    try {
      const selection = await modelSelection.readySelection()
      await onSubmit(text, refs, hasSkill ? segments : undefined, selection.modelId, selection.reasoningEffort,
        contextBusy || contextStopping ? 'queue' : draftDelivery ?? settings?.follow_up_behavior ?? 'queue')
    } catch (error) {
      if (modelsMounted.current && shouldRestoreSubmittedDraft(submittedRevision, draftRevision.current)) {
        senderRef.current?.clear()
        senderRef.current?.insert(sentDraft.slots, 'start')
        setDraft(sentDraft.text)
        setFiles(sentDraft.files)
        setPickedSkills(sentDraft.skills)
        setDraftDelivery(sentDraft.delivery)
        draftSnapshot.current = sentDraft
        if (draftKey) saveComposerDraft(draftKey, sentDraft)
        senderRef.current?.focus()
      }
      onError(error, { role: 'user', content: hasSkill ? segments : text, files: refs })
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
      const added = list.slice(0, remaining).map(fileToAttached)
      draftRevision.current++
      setFiles((prev) => [...prev, ...added])
      // Upload each immediately so the real link exists before send.
      added.forEach((att) => void uploadOne(att))
    },
    [files.length, uploadOne, message, t]
  )

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    if (e.target.files) addFiles(e.target.files)
    e.target.value = ''
  }

  const isMaxFiles = files.length >= MAX_FILES

  const removeFile = (id: string) => {
    draftRevision.current++
    setFiles((prev) => prev.filter((f) => f.id !== id))
  }

  // Backspace on an empty editable area peels off attachments one at a time
  // (last-added first), the familiar chip-input behaviour. Only fires when the
  // area is truly empty — no text AND no skill pills — so pill backspacing (the
  // Sender's own handling) is never pre-empted.
  const backspaceRemovesFile =
    draft === '' && pickedSkills.length === 0 && files.length > 0
  const removeLastFile = () => {
    draftRevision.current++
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
  const planLive = loading && (thinking?.planActive ?? false)
  const runningTask = planLive
    ? thinking?.tasks.find((t) => t.status === 'running')
    : undefined
  const taskHeading = <span className="flex shrink-0 items-center gap-1">
    <span className={`flex h-5.5 w-5.5 items-center justify-center ${planLive ? 'msa-agent-working' : ''}`}>
      <IconTask className="h-5.5 w-5.5" />
    </span>
    <span className="text-sm font-medium text-msa-text-1">{t.home.thinkingTasks}</span>
    <span className="rounded-md bg-msa-bg-1/80 px-1.5 py-0.5 text-xs text-msa-text-3">{doneCount}/{totalCount}</span>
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
                  onClick={() => setThinkingExpanded(true)}
                  className="flex w-full cursor-pointer items-center gap-4 rounded-lg border-none bg-transparent px-0 py-1 text-left"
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
              onKeyDown={event => { if (event.key === 'Escape') { event.stopPropagation(); setThinkingExpanded(false) } }}
              className="composer-thinking-details">
              <div className="min-h-0 overflow-hidden">
                <div className="relative">
                  <IconButton ref={thinkingCloseRef} size="sm" aria-label={t.nav.collapse}
                    className="absolute right-0 top-0 text-msa-text-3" icon={<CloseIcon className="h-4 w-4" />}
                    onClick={() => setThinkingExpanded(false)} />
                  {totalCount > 0 && <section className="flex flex-col gap-3">
                    <div className="min-h-6 pr-8">{taskHeading}</div>
                    <div ref={thinkingTasksRef} className="composer-thinking-tasks overflow-y-auto overscroll-contain rounded-3xl border border-msa-line-1 bg-msa-bg-1/80 p-4">
                      {thinking.tasks.map((task, index) => <div key={task.id} className="flex gap-2 text-sm">
                        <div className="flex flex-col items-center self-stretch">
                          <span className="flex h-5 w-5 shrink-0 items-center justify-center overflow-hidden">{taskStatusIcon(task.status, planLive)}</span>
                          {index < totalCount - 1 && <span className="w-0 flex-1 border-0 border-l border-dashed border-msa-line-2" />}
                        </div>
                        <span className={`min-w-0 flex-1 whitespace-pre-wrap break-words ${index < totalCount - 1 ? 'pb-4' : ''} ${task.status === 'done' || task.status === 'running' ? 'text-msa-text-1' : 'text-msa-text-3'}`}>{task.label}</span>
                      </div>)}
                    </div>
                  </section>}
                  {!!thinking.files?.length && <section className={`flex flex-col gap-3 ${totalCount > 0 ? 'mt-4' : ''}`}>
                    <div className="min-h-6 pr-8">{fileHeading}</div>
                    <div ref={thinkingFilesRef} className="composer-thinking-files flex flex-col gap-3 overflow-y-auto overscroll-contain rounded-3xl border border-msa-line-1 bg-msa-bg-1/80 p-4">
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

        <PendingInputs sessionId={sessionId ?? null} inputs={pendingInputs} turnId={turnId}
          compact={!!thinking} disabled={preparing || hasUploading} promoteDisabled={contextBusy || contextStopping}
          onEdit={editPendingInput} onPromoted={onInputPromoted} onError={onError} />

        <div className="relative">
        {/* Card-style composer container */}
        <div className="composer-card relative flex flex-col rounded-3xl border border-msa-line-1 bg-msa-bg-1 p-5 shadow-msa-m">
          {/* Project picker (top-right, outside card flow) */}
          {hasProjectPicker && projectMenuItems && (
            <div className="absolute -top-8 right-0">
              <Dropdown
                menu={{ items: projectMenuItems }}
                trigger={['click']}
                onOpenChange={setProjectMenuOpen}
              >
                <Button
                  size="small"
                  type="text"
                  className="!max-w-[240px] !text-xs !text-msa-text-3"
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

          {/* Sender (textarea) with slash-command suggestion */}
          {/* eslint-disable-next-line jsx-a11y/no-static-element-interactions */}
          <div onKeyDown={handleSuggestionKeyDown}>
            <Dropdown
              open={suggestOpen && filteredSuggestions.length > 0}
              placement="top"
              popupRender={() => (
                <div
                  ref={suggestListRef}
                  className="max-h-52 w-fit max-w-[min(420px,80cqw)] overflow-y-auto rounded-2xl border border-msa-line-1 bg-msa-bg-1 p-2 shadow-msa-m"
                >
                  {filteredSuggestions.map((item, idx) => (
                    <div
                      key={item.value}
                      ref={idx === suggestIndex ? activeSuggestRef : undefined}
                      className={`flex cursor-pointer items-baseline gap-2 rounded-md px-3 py-2 text-sm transition-colors ${
                        idx === suggestIndex
                          ? 'bg-msa-fill-4 text-msa-text-brand1'
                          : 'text-msa-text-1 hover:bg-msa-fill-4 hover:text-msa-text-brand1'
                      }`}
                      onMouseEnter={() => setSuggestIndex(idx)}
                      onMouseDown={(e) => {
                        e.preventDefault()
                        selectSuggestion(item)
                      }}
                    >
                      <span className="shrink-0 font-medium">{item.label}</span>
                      {item.desc && <SuggestionDesc text={item.desc} />}
                    </div>
                  ))}
                </div>
              )}
            >
              <div onPasteCapture={handlePasteCapture}>
                <StableSender
                  ref={senderRef}
                  disabled={preparing}
                  slotConfig={ALWAYS_SLOT_MODE}
                  onChange={(v, _e, slotCfg) => {
                    draftRevision.current++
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
                    onType?.()
                    if (v === '/' || v.endsWith(' /')) {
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
                    // Suggestion open: let Enter pick a suggestion instead.
                    if (
                      suggestOpenRef.current &&
                      filteredSuggestions.length > 0
                    )
                      return
                    // Skip while IME composing.
                    if (e.nativeEvent.isComposing) return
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
                      if (preparing) return false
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
                    files.length > 0 ? (
                      <div className="flex flex-wrap gap-2 pb-3">
                        {files.map((f) => (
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
                          <ContextMeter key={sessionId} sessionId={sessionId} loading={chatLoading}
                            stopping={contextStopping} onStop={stopContext}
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
                                : t.home.send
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
                                aria-label={showStop ? t.home.stop : t.home.send}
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
