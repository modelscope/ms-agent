import { CheckOutlined } from '@ant-design/icons'
import { AutoComplete, Button, InputNumber, Radio, Select } from 'antd'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api } from '~/lib/api'
import { useMemoryProviders, useModels, useProviders } from '~/lib/resources'
import { type Dict, useT } from '~/lib/i18n'
import type { MemoryErrorInfo, MemoryModelCheckResult } from '~/lib/types'

export function memoryErrorMessage(error: MemoryErrorInfo, labels: Dict['personalization']) {
  const messages: Record<string, string> = labels.embeddingErrors
  return Object.hasOwn(messages, error.code) ? messages[error.code] : labels.memoryCheckFailed
}

/** The per-project (or default) memory-model group, API field names. */
export interface MemoryModelValue {
  memory_llm_provider_id: string | null
  memory_llm_model: string | null
  memory_embed_mode: 'provider' | 'local'
  memory_embed_provider_id: string | null
  memory_embed_model: string | null
  memory_recall_top_k: number | null
}

export const MEMORY_MODEL_DEFAULTS: MemoryModelValue = {
  memory_llm_provider_id: null,
  memory_llm_model: null,
  memory_embed_mode: 'provider',
  memory_embed_provider_id: null,
  memory_embed_model: null,
  memory_recall_top_k: null
}

/** Which memory-model fields are invalid for submission. */
export interface MemoryModelErrors {
  /** "Specific provider" chosen for fact extraction but no model picked. */
  llmModel?: boolean
  /** "Specific provider" chosen for embedding but no model entered. */
  embedModel?: boolean
}

/** Validate the group before submit. Both "specific provider" rows require a
 * model — "follow conversation" needs nothing, and "local (offline)" carries no
 * model field. */
export function memoryModelErrors(value: MemoryModelValue): MemoryModelErrors {
  const errors: MemoryModelErrors = {}
  if (value.memory_llm_provider_id && !value.memory_llm_model)
    errors.llmModel = true
  // Custom embedding = provider mode with a chosen provider; that provider's
  // model must be named (there is no "leave blank for default" anymore).
  if (
    value.memory_embed_mode === 'provider' &&
    (!value.memory_embed_provider_id || !value.memory_embed_model?.trim())
  )
    errors.embedModel = true
  return errors
}

interface Props {
  value: MemoryModelValue
  onChange: (patch: Partial<MemoryModelValue>, source?: 'normalize') => void
  /** Fields to flag as invalid (set by the parent on a failed submit). */
  errors?: MemoryModelErrors
  disabled?: boolean
}

/** Keep typing local: settings auto-save only a committed model id. */
function ModelInput({ value, onCommit, options, invalid, refresh, disabled }: {
  value: string | null
  onCommit: (value: string | null) => void
  options: { value: string; label?: string }[]
  invalid?: boolean
  refresh: () => void
  disabled?: boolean
}) {
  const { t } = useT()
  const [draft, setDraft] = useState(value ?? '')
  const focused = useRef(false)
  const edited = useRef(false)
  useEffect(() => {
    if (!focused.current || !edited.current) setDraft(value ?? '')
  }, [value])
  return <AutoComplete
    size="small"
    className="min-w-48"
    value={draft}
    disabled={disabled}
    options={options}
    status={invalid ? 'error' : undefined}
    placeholder={t.personalization.memoryModelPlaceholder}
    onChange={(next) => { edited.current = true; setDraft(next) }}
    onFocus={() => { focused.current = true; refresh() }}
    onBlur={() => {
      focused.current = false
      if (!edited.current) return
      edited.current = false
      const next = draft.trim() || null
      setDraft(next ?? '')
      if (!disabled && next !== value) onCommit(next)
    }}
    onSelect={(selected) => {
      edited.current = false
      const next = selected.trim() || null
      setDraft(next ?? '')
      if (!disabled && next !== value) onCommit(next)
    }}
    showSearch={{ filterOption: (input, option) =>
      (option?.value ?? '').toLowerCase().includes(input.toLowerCase()) }}
  />
}

/**
 * Vector-memory model rows (extraction model / embedding source / recall
 * count) — ONE implementation shared by the settings page (edits the
 * new-project defaults) and the project modal (edits the project's own,
 * materialized copy). Renders nothing meaningful for the file backend, so
 * callers only mount it when the vector backend is selected.
 */
export function MemoryModelConfig({ value, onChange, errors, disabled = false }: Props) {
  const { t } = useT()
  const providerResource = useProviders()
  const modelResource = useModels()
  const memoryResource = useMemoryProviders()
  const providers = useMemo(() => (providerResource.items ?? []).filter((p) => p.enabled), [providerResource.items])
  const models = modelResource.items ?? []
  const availability = memoryResource.items ?? []
  const loadFailed = providerResource.failed || modelResource.failed || memoryResource.failed
  const [check, setCheck] = useState<MemoryModelCheckResult | null>(null)
  const [checkFailed, setCheckFailed] = useState(false)
  const [checking, setChecking] = useState(false)
  const request = useRef<AbortController | null>(null)
  const refresh = useCallback(() => {
    void Promise.all([providerResource.refresh(), modelResource.refresh(), memoryResource.refresh()]).catch(() => {})
  }, [providerResource.refresh, modelResource.refresh, memoryResource.refresh])
  useEffect(() => {
    const onFocus = () => { void memoryResource.refresh().catch(() => {}) }
    window.addEventListener('focus', onFocus)
    return () => {
      request.current?.abort()
      window.removeEventListener('focus', onFocus)
    }
  }, [memoryResource.refresh])
  const configKey = JSON.stringify([
    value.memory_llm_provider_id, value.memory_llm_model,
    value.memory_embed_mode, value.memory_embed_provider_id, value.memory_embed_model
  ])
  useEffect(() => {
    request.current?.abort()
    setChecking(false)
    setCheck(null)
    setCheckFailed(false)
  }, [configKey])
  useEffect(() => {
    if (!disabled) return
    request.current?.abort()
    setChecking(false)
  }, [disabled])
  const verify = async () => {
    request.current?.abort()
    const controller = new AbortController()
    request.current = controller
    setChecking(true)
    setCheck(null)
    setCheckFailed(false)
    try {
      const result = await api.checkMemoryModels({ ...value, probe: true }, controller.signal)
      if (!controller.signal.aborted) setCheck(result)
    } catch {
      if (!controller.signal.aborted) setCheckFailed(true)
    } finally {
      if (!controller.signal.aborted) setChecking(false)
    }
  }

  const providerOptions = useMemo(
    () => providers.map((p) => ({ value: p.id, label: p.name || p.id })),
    [providers]
  )

  // Normalize a value saved before this row lost its "follow" option (or seeded
  // from such defaults): provider mode has to name a provider, otherwise saving
  // the form re-creates the follow behaviour. Projects whose store already
  // exists arrive pinned to it by the server; this only fills the rest.
  useEffect(() => {
    if (
      !disabled &&
      value.memory_embed_mode !== 'local' &&
      !value.memory_embed_provider_id &&
      providers.length
    ) {
      onChange({ memory_embed_provider_id: providers[0].id }, 'normalize')
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [disabled, providers, value.memory_embed_mode, value.memory_embed_provider_id])
  const modelOptionsFor = (providerId: string | null) =>
    models
      .filter((m) => m.provider_id === providerId && m.purpose !== 'embedding')
      .map((m) => ({ value: m.name, label: m.display_name || m.name }))
  const embeddingOptions = (availability.find((p) => p.id === value.memory_embed_provider_id)
    ?.embedding_models ?? []).map((name) => ({ value: name }))
  const missingKey = (id: string | null) =>
    availability.some((p) => p.id === id && !p.credentials_available)
  const missingLlmKey = missingKey(value.memory_llm_provider_id)
  const missingEmbedKey = value.memory_embed_mode === 'provider' && missingKey(value.memory_embed_provider_id)

  const llmChoice = value.memory_llm_provider_id ? 'custom' : 'follow'
  // Two choices only. "Follow the conversation provider" is deliberately gone:
  // the conversation provider is a GLOBAL setting, so an embedder that follows
  // it changes under a project whenever the user switches models elsewhere —
  // which invalidates that project's vector store and asks for a re-embed the
  // user never asked for. The extraction model above may still follow, because
  // nothing is persisted in its vector space.
  const embedChoice = value.memory_embed_mode === 'local' ? 'local' : 'custom'

  return (
    <div className={`space-y-4 ${disabled ? 'opacity-50' : ''}`} inert={disabled}>
      {loadFailed && <div role="alert" className="text-xs text-msa-text-danger">
        {t.personalization.memoryCatalogFailed}
      </div>}
      {/* Fact-extraction model — which LLM turns conversation into memory rows. */}
      <div>
        <div className="flex flex-wrap items-center gap-3">
          <span className="text-sm text-msa-text-2">
            {t.personalization.memoryLlmLabel}
          </span>
          <Radio.Group
            disabled={disabled}
            value={llmChoice}
            onChange={(e) =>
              onChange(
                e.target.value === 'follow'
                  ? { memory_llm_provider_id: null, memory_llm_model: null }
                  : { memory_llm_provider_id: providers[0]?.id ?? null }
              )
            }
          >
            <Radio value="follow">
              {t.personalization.followConversationModel}
            </Radio>
            <Radio value="custom">{t.personalization.specificProvider}</Radio>
          </Radio.Group>
          {llmChoice === 'custom' && (
            <>
              <Select
                size="small"
                disabled={disabled}
                className="min-w-36"
                value={value.memory_llm_provider_id ?? undefined}
                options={providerOptions}
                onChange={(v) =>
                  onChange({
                    memory_llm_provider_id: v,
                    memory_llm_model: null
                  })
                }
              />
              <ModelInput
                key={`llm:${value.memory_llm_provider_id}`}
                disabled={disabled}
                invalid={errors?.llmModel}
                value={value.memory_llm_model}
                options={modelOptionsFor(value.memory_llm_provider_id)}
                onCommit={(v) => onChange({ memory_llm_model: v })}
                refresh={refresh}
              />
              {errors?.llmModel && (
                <span className="w-full text-xs text-msa-text-danger">
                  {t.personalization.memoryModelRequired}
                </span>
              )}
            </>
          )}
        </div>
        <div className="mt-1.5 text-xs text-msa-text-3">
          {t.personalization.memoryLlmDesc}
        </div>
      </div>

      {/* Embedding model — provider (follow/custom) or the local offline model. */}
      <div>
        <div className="flex flex-wrap items-center gap-3">
          <span className="text-sm text-msa-text-2">
            {t.personalization.memoryEmbedLabel}
          </span>
          <Radio.Group
            disabled={disabled}
            value={embedChoice}
            onChange={(e) => {
              if (e.target.value === 'custom')
                onChange({
                  memory_embed_mode: 'provider',
                  // Never save "provider mode, no provider": that is the
                  // follow-the-global-setting behaviour under another name.
                  memory_embed_provider_id:
                    value.memory_embed_provider_id ?? providers[0]?.id ?? null
                })
              else
                onChange({
                  memory_embed_mode: 'local',
                  memory_embed_provider_id: null,
                  memory_embed_model: null
                })
            }}
          >
            <Radio value="custom">{t.personalization.specificProvider}</Radio>
            <Radio value="local">{t.personalization.embedLocal}</Radio>
          </Radio.Group>
          {embedChoice === 'custom' && (
            <>
              <Select
                size="small"
                disabled={disabled}
                className="min-w-36"
                value={value.memory_embed_provider_id ?? undefined}
                options={providerOptions}
                onChange={(v) =>
                  onChange({
                    memory_embed_provider_id: v,
                    memory_embed_model: null
                  })
                }
              />
              <ModelInput
                key={`embedding:${value.memory_embed_provider_id}`}
                disabled={disabled}
                invalid={errors?.embedModel}
                value={value.memory_embed_model}
                options={embeddingOptions}
                onCommit={(v) => onChange({ memory_embed_model: v })}
                refresh={refresh}
              />
              {errors?.embedModel && (
                <span className="w-full text-xs text-msa-text-danger">
                  {t.personalization.memoryEmbedModelRequired}
                </span>
              )}
            </>
          )}
        </div>
        <div className="mt-1.5 text-xs text-msa-text-3">
          {embedChoice === 'local'
            ? t.personalization.embedLocalDesc
            : t.personalization.memoryEmbedDesc}
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 text-xs">
        <Button size="small" className="shrink-0" disabled={disabled} loading={checking} onClick={verify}>
          {t.personalization.memoryVerify}
        </Button>
        {check?.verified && (
          <div role="status" className="flex items-center gap-1 text-msa-green-8 dark:text-msa-green-3">
            <CheckOutlined aria-hidden="true" className="shrink-0" />
            {t.personalization.memoryVerified}
          </div>
        )}
        {(checkFailed || !!check?.errors.length) && (
          <div role="alert" className="min-w-0 grow basis-40 space-y-1 text-msa-text-danger">
            {checkFailed && t.personalization.memoryCheckFailed}
            {check?.errors.map((error) => {
              const needsKey = (error.code === 'embed_unavailable' && missingEmbedKey) ||
                (error.code === 'llm_unavailable' && missingLlmKey)
              return <div key={error.code}>
                {needsKey ? t.personalization.memoryCredentialsMissing
                  : memoryErrorMessage(error, t.personalization)}
              </div>
            })}
          </div>
        )}
      </div>
      {/* Recall count — how many recalled memories are injected per turn. */}
      <div className="flex items-center gap-3">
        <span className="text-sm text-msa-text-2">
          {t.personalization.memoryRecallLabel}
        </span>
        <InputNumber
          size="small"
          disabled={disabled}
          min={1}
          max={50}
          placeholder="10"
          value={value.memory_recall_top_k ?? undefined}
          onChange={(v) =>
            onChange({ memory_recall_top_k: typeof v === 'number' ? v : null })
          }
        />
        <span className="text-xs text-msa-text-3">
          {t.personalization.memoryRecallDesc}
        </span>
      </div>
    </div>
  )
}
