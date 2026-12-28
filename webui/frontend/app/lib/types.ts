/**
 * REST schemas mirrored from backend/app/schemas. The agent chat wire format
 * lives in agentProvider.ts since it's tightly coupled to the SSE pipeline.
 */

export type MemoryBackend = 'file' | 'vector'

/** Project-level tool authorization: 'ask' confirms uncertain calls (default),
 * 'auto' lets a model decide them, 'full-access' allows them. */
export type PermissionMode = 'ask' | 'auto' | 'full-access'

export interface Project {
  id: string
  name: string
  description: string
  local_path: string
  is_default: boolean
  memory_enabled: boolean
  memory_backend: MemoryBackend
  /** True once memory has been saved as enabled at least once: the backend
   * choice is frozen from then on (it decides the on-disk storage layout).
   * Toggling `memory_enabled` itself stays allowed. */
  memory_backend_locked: boolean
  /** Project-owned memory-model group (materialized from global defaults at
   * creation; global changes never touch existing projects). */
  memory_llm_provider_id: string | null
  memory_llm_model: string | null
  memory_embed_mode: 'provider' | 'local'
  memory_embed_provider_id: string | null
  memory_embed_model: string | null
  memory_recall_top_k: number | null
  mcp_auto_attach: boolean
  skill_auto_attach: boolean
  permission_mode: PermissionMode
  created_at: string
}

export type ExecutionMode = 'standard' | 'decision'

export interface Session {
  routed_model?: string | null
  routed_model_id?: string | null
  execution_mode?: ExecutionMode
  execution_mode_locked?: boolean
  id: string
  title: string
  project_id?: string | null
  updated_at: string
  preview?: string
  /** True while the session has a turn in flight (live or background). */
  running?: boolean
  pending_status?: 'queued' | 'paused' | null
  waiting_status?: 'permission' | 'question' | null
  /** A turn finished with nobody watching, and the session has not been opened
   * since. Once the spinner goes away nothing else says the answer is ready, so
   * this drives the sidebar's unread dot; cleared by `markSessionRead`. */
  unread?: boolean
  // Agent-assigned topic category (backend ms_agent/titler.CATEGORIES); '' or
  // undefined until the session's first message is classified. Drives the
  // recent-conversations topic icon.
  category?: string
  // The model this session last ran on; reopening it selects that model again.
  model_id?: string
  reasoning_efforts?: Record<string, ReasoningEffort>
}

export interface ForkOrigin {
  session_id: string
  project_id: string
  title: string
  assistant_seq: number
  available: boolean
}

export interface SessionMessage {
  log_seq?: number | null
  fork_after_seq?: number | null
  fork_origin?: ForkOrigin | null
  role: 'user' | 'assistant' | 'system'
  content: string
  // Ordered turn view-model rebuilt by the backend from the session log (mirrors
  // schemas/session.py::SessionMessage) so history echoes the same interleaving
  // as a live turn. kind:"thought" replays a persisted reasoning block (no
  // duration — the log has no elapsed time). A failed tool step carries
  // meta.status="error"; a kind:"error" part is an API/turn error
  // (recoverable=false).
  parts?: {
    kind: 'text' | 'thought' | 'tasks' | 'notice' | 'error'
    text?: string
    code?: string
    recoverable?: boolean
    tasks?: {
      id: string
      label: string
      status: string
      steps: { kind: string; meta: Record<string, unknown> }[]
    }[]
  }[]
  // User turns only: files attached to the message, reconstructed by the backend
  // from the persisted attachment block. `exists` is false when the workspace
  // file has since been deleted.
  files?: {
    name: string
    path: string
    url?: string
    type?: 'file' | 'folder' | 'image' | 'audio' | 'video'
    size?: number
    reference?: boolean
    exists?: boolean
    // Images only: what the model actually received when this turn was
    // answered. Same union as ChatFileRef so history and live turns are one
    // type at every consumer.
    delivery?: 'delivered' | 'degraded' | 'unreadable'
  }[]
  // Configuration-style content echo (user rows only): same segment shape the
  // composer sends, rebuilt by the backend so skill pills re-render on replay.
  segments?: {
    type: 'text' | 'skill' | 'file'
    text?: string
    id?: string
    name?: string
    path?: string
  }[]
}

/** One item of a session's live todo plan, read from the workspace plan.json
 * (mirrors schemas/session.py::SessionTask). status: pending|running|done. */
export interface SessionPlanTask {
  id: string
  label: string
  status: string
}

/** The session's live plan plus whether it belongs to the CURRENT running
 * turn — the server-side truth for animating "running" rows (stable across
 * reloads and tab switch-backs; a stale in_progress row stays inactive).
 * Mirrors schemas/session.py::SessionPlan. */
export interface SessionPlan {
  tasks: SessionPlanTask[]
  active: boolean
}

export interface Artifact {
  id: string
  session_id: string
  path: string
  /** Basename for display. */
  name: string
  kind: string
  size: number
  updated_at: string
  /** Agent wrote it during the session but it's gone from disk now. */
  deleted?: boolean
  preview?: string | null
}

export type Scope = 'global' | `project:${string}`

export type McpTransport = 'stdio' | 'http' | 'sse' | 'streamable_http'

export interface Mcp {
  id: string
  name: string
  description: string
  transport: McpTransport
  endpoint: string
  enabled: boolean
  scope: Scope
  /** stdio env vars / remote auth headers (ms_agent backend round-trips these). */
  env?: Record<string, string>
  headers?: Record<string, string>
  startup_timeout?: number | null
  created_at: string
}

export interface McpHealth {
  id: string
  name: string
  scope: string
  healthy: boolean | null
  level: 'command' | 'connection'
  checked_at: number
  expires_at: number
  error?: string | null
}

export interface Skill {
  id: string
  name: string
  kind: string
  content: string
  enabled: boolean
  scope: Scope
  created_at: string
  origin: 'managed' | 'legacy-path' | 'standard' | 'external' | 'content'
  removable: boolean
  backup_at?: string | null
  installation?: {
    id: string
    source: SkillSource
    version_label?: string | null
    revision_short?: string
    updated_at?: string
    backup_at?: string | null
  } | null
  update?: {
    remote_status:
      | 'unchecked'
      | 'current'
      | 'available'
      | 'failed'
      | 'unsupported'
      | 'pinned'
    local_status: 'clean' | 'modified' | 'unknown' | 'missing'
    checked_at?: string | null
    stale?: boolean
    error?: SkillManagementError | null
  } | null
  capabilities?: {
    can_check?: boolean
    can_update?: boolean
    can_restore?: boolean
    can_link?: boolean
  }
}

export interface SkillSource {
  provider: 'github' | 'modelscope'
  repository: string
  ref: string
  revision: string
  selector_kind: 'branch' | 'tag' | 'commit'
  subdir: string
  url: string
  registry_id?: string | null
}

export interface SkillManagementError {
  code: string
  message: string
  retry_after?: number | null
}

export interface SkillSourcePreview {
  id: string
  source: SkillSource | {
    kind: 'collection'
    provider: 'modelscope'
    repository: string
    title: string
    url: string
  }
  expires_at: string
  candidates: {
    id: string
    name: string
    description: string
    subdir: string
    runtime_skill_id: string
    version_label?: string | null
    conflict?: string | null
    source?: SkillSource | null
    source_label?: string | null
    error?: SkillManagementError | null
  }[]
}

export interface SkillPlanItem {
  id: string
  name: string
  runtime_skill_id: string
  source: SkillSource | null
  local_status: 'clean' | 'modified' | 'unknown' | 'missing'
  version_label?: string | null
  previous_version?: string | null
  conflict?: string | null
  changes: {
    path: string
    kind: 'added' | 'removed' | 'modified'
    old_size: number
    new_size: number
    binary: boolean
  }[]
}

export interface SkillPlan {
  id: string
  kind: 'install' | 'update' | 'restore' | 'link'
  items: SkillPlanItem[]
  expires_at: string
}

export interface SkillItemResult {
  item_id: string
  status: 'succeeded' | 'failed'
  installation_id?: string | null
  runtime_skill_id?: string | null
  error?: SkillManagementError | null
}

export interface SkillOperation<T = unknown> {
  id: string
  kind: string
  status:
    | 'queued'
    | 'running'
    | 'succeeded'
    | 'partial'
    | 'failed'
    | 'cancelled'
    | 'interrupted'
  result: T | null
  error: SkillManagementError | null
  completed: number
  total: number | null
}

export interface SkillDiff {
  path: string
  binary: boolean
  diff: string | null
  truncated: boolean
}

export interface MemoryItem {
  id: string
  project_id: string
  content: string
  updated_at: string
}

/** The whole file-backend memory document (`MEMORY.md`). Only meaningful when
 * `memory_backend === 'file'`, where memory IS one markdown file: the UI
 * previews and edits it as a document instead of line-by-line items. */
export interface MemoryDoc {
  project_id: string
  content: string
  updated_at: string
}

/** Which embedding model a vector project's store runs on. */
export interface MemoryEmbedderInfo {
  mode: 'provider' | 'local'
  provider: string | null
  model: string | null
  dimension: number | null
  /** Set when the default resolution had to fall back (e.g. the conversation
   * provider serves no embeddings) — shown verbatim to explain the choice. */
  fallback_reason: string | null
}

/** Why vector memory is unusable right now; `code` picks the remedy the UI
 * offers (a rebuild button for `embedder_mismatch`, an install hint for
 * `local_missing`). */
export interface MemoryErrorInfo {
  code: 'embedder_mismatch' | 'embed_unavailable' | 'local_missing' | string
  message: string
}

/** Last background-ingest outcome of the live runtime. */
export interface MemoryIngestInfo {
  state: 'idle' | 'scheduled' | 'running' | 'ok' | 'error' | string
  at: string | null
  count: number | null
  error: string | null
  pending: number
}

export interface MemoryStatus {
  project_id: string
  backend: 'file' | 'vector'
  embedder: MemoryEmbedderInfo | null
  error: MemoryErrorInfo | null
  ingest: MemoryIngestInfo | null
  local_embed_available: boolean
  /** A re-embedding rebuild is running; embedder/error are withheld until it
   * finishes, since neither the old nor the new one is the truth mid-flight. */
  rebuilding: boolean
}

/** What a rebuild actually did: `migrated` entries were re-embedded with the
 * current model, or `reused` when the store already spoke it and was untouched. */
export interface MemoryRebuildResult {
  project_id: string
  migrated: number
  reused: boolean
  status: MemoryStatus
}

export interface WorkspaceFile {
  project_id: string
  path: string
  kind: string
  size: number
  updated_at: string
  preview?: string | null
  // Full text content, only present on single-file GET (null for binary/folders).
  content?: string | null
  version?: string | null
  // Best-effort MIME type (from the extension). Used to pick the preview:
  // text -> Monaco, image/video/audio -> media element, else -> unsupported.
  content_type?: string | null
}

export interface Instruction {
  scope: Scope
  content: string
  updated_at: string
}

export interface Profile {
  agent_calls_user: string
  description: string
  updated_at: string
}

export type ProviderKind = 'builtin' | 'custom'
export type Protocol = 'openai' | 'anthropic'

export interface Provider {
  id: string
  kind: ProviderKind
  name: string
  base_url: string
  api_key_masked: string
  api_key_status?: 'unset' | 'configured' | 'unavailable'
  protocol: Protocol
  enabled: boolean
  default_generation_params: Record<string, unknown>
  created_at: string
}

export type ModelPurpose = 'unknown' | 'chat' | 'embedding'

export interface MemoryProviderOption {
  id: string
  credentials_available: boolean
  endpoint_available: boolean
  embedding_models: string[]
}

export interface MemoryModelCheckResult {
  valid: boolean
  verified: boolean
  embedder: MemoryEmbedderInfo | null
  errors: MemoryErrorInfo[]
}

export type ReasoningEffort =
  | 'auto' | 'off' | 'on' | 'minimal' | 'low' | 'medium' | 'high' | 'xhigh' | 'max'

export interface CatalogMetadata {
  source: string
  revision: string
  provider_id: string
  context_limit: number | null
  input_limit: number | null
  output_limit: number | null
  input_modalities: string[]
  output_modalities: string[]
  reasoning: boolean | null
  tool_call: boolean | null
}

export interface ContextBudget {
  context_limit: number
  model_context_limit: number | null
  input_limit: number | null
  output_reserve: number
  compression_threshold: number
  compression_ratio: number
}

export interface Model {
  purpose?: ModelPurpose
  id: string
  provider_id: string
  name: string
  display_name: string
  is_builtin: boolean
  advanced_params: Record<string, unknown>
  /** User override only; null leaves capability resolution to the SDK. */
  supports_vision: boolean | null
  effective_supports_vision: boolean
  context_limit: number | null
  catalog: CatalogMetadata | null
  context_budget: ContextBudget | null
  generation_defaults: GenerationDefaults | null
  created_at: string
}

/** SDK-resolved capabilities and saved defaults, also available for unsaved IDs. */
export interface GenerationDefaults {
  effort: string
  /** Only these values may be offered by normal thinking controls. */
  effort_options: ReasoningEffort[]
  effective: string
  wire_params: Record<string, unknown>
  family: string
  extra_hint: string
  reasoning: boolean | null
  reasoning_control: 'effort' | 'toggle' | 'budget' | 'none' | 'unknown'
  raw_override: boolean
  configuration_error: string
  catalog: CatalogMetadata | null
  context_budget: ContextBudget | null
  effective_supports_vision: boolean
}

export type DecisionProtocol = 'systemone' | 'openai_decisions' | 'gemini_decisions'

export interface AgentSettings {
  default_execution_mode?: ExecutionMode
  decision_provider_id?: string | null
  decision_model?: string | null
  decision_protocol?: DecisionProtocol
  decision_available?: boolean
  decision_tools_enabled?: boolean | null
  decision_routing_enabled?: boolean | null
  decision_economy_model_id?: string | null
  decision_economy_context_limit?: number | null
  decision_economy_supports_tools?: boolean | null
  decision_economy_description?: string | null
  decision_routing_threshold?: number | null
  follow_up_behavior?: 'queue' | 'steer'
  default_provider_id: string | null
  default_model_id: string | null
  default_memory_enabled: boolean
  default_memory_backend: MemoryBackend
  /** Vector-memory model choices. All null = follow the conversation model;
   * explicit values pin extraction / embeddings independently of chat. */
  memory_llm_provider_id: string | null
  memory_llm_model: string | null
  memory_embed_mode: 'provider' | 'local'
  memory_embed_provider_id: string | null
  memory_embed_model: string | null
  memory_recall_top_k: number | null
  global_mcp_auto_attach: boolean
  global_skill_auto_attach: boolean
}

/** A web-search engine the installed SDK accepts. */
export interface SearchProvider {
  id: string
  label: string
  /** arXiv takes no credential, so its key field is hidden entirely. */
  requires_key: boolean
  /** Works with no key, on a reduced free tier (Tavily's keyless mode). Not the
   * inverse of `requires_key`: a key is still accepted and lifts the quota, so
   * the field stays visible — this only means "unconfigured is a working
   * state", which is why no warning is shown for it. */
  supports_keyless?: boolean
}

/** Global web-search config. The key itself is never returned — `has_key` is
 * all the UI needs for its status tag and placeholder. It reflects the stored
 * config only: a key the SDK might pick up from the environment is not counted,
 * since this page can neither show nor clear one. */
export interface SearchSettings {
  key_status?: 'unset' | 'configured' | 'unavailable'
  enabled: boolean
  provider: string
  has_key: boolean
  /** Whether the SELECTED provider runs without a key. */
  supports_keyless?: boolean
}

export interface SearchSettingsUpdate {
  enabled?: boolean
  provider?: string
  /** Omit to keep the stored key, '' to clear it, text to replace it. */
  api_key?: string
}

export interface CatalogVersion {
  revision: string | null
  fetched_at: string | null
  location?: 'cache' | 'bundled'
  available?: boolean
}
export interface CatalogStatus {
  active: CatalogVersion
  pending: CatalogVersion | null
  policy: 'auto' | 'local' | 'bundled'
  result?: string
  error_code?: string
  last_check?: {
    result?: string
    error_code?: string
    error_type?: string
    checked_at?: number
  }
  updating: boolean
}

export interface ContextStatus {
  manual_threshold?: number | null
  compact_reason?: 'busy' | 'below_threshold' | 'protected' | 'no_history' | 'unavailable' | null
  pending?: { id: string; status: string } | null
  resuming?: boolean
  snapshot: {
    estimated: boolean
    reported_usage?: { input: number; output: number } | null
    estimated_breakdown?: Record<string, number> | null
    estimated_limit?: boolean
    auto_compaction?: boolean
    input_tokens: number
    context_limit: number
    input_limit: number | null
    output_reserve: number
    compression_threshold: number | null
    ratio: number | null
    buckets: Record<string, number>
    measured_at: string
  } | null
  operation: { id?: string; status: 'running' | 'completed' | 'failed' | 'cancelled' | 'blocked' | 'interrupted' | 'not_needed'; trigger?: string; memory_status?: string; error_type?: string } | null
  can_compact: boolean
  busy?: boolean
}
