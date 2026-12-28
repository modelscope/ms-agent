import { Button, Popconfirm, Select, Tooltip } from 'antd'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams, type ShouldRevalidateFunctionArgs } from 'react-router'
import { AddProviderModal } from '~/components/models/AddProviderModal'
import { ModelEditModal } from '~/components/models/ModelEditModal'
import { CatalogSettings } from '~/components/models/CatalogSettings'
import { ModelCapabilities } from '~/components/models/ModelCapabilities'
import { ProviderTags } from '~/components/models/ProviderTags'
import { ProviderLogo } from '~/components/models/ProviderLogo'
import { EmptyState, EmptyStateAction } from '~/components/common/EmptyState'
import { KeyStatusTag } from '~/components/common/KeyStatus'
import { DeferredSkeleton } from '~/components/common/DeferredSkeleton'
import { ScrollArea } from '~/components/common/ScrollArea'
import { api, enqueueApiWrite, orThrow } from '~/lib/api'
import { loadResourceSnapshot, useAgentSettings, useModels, useProviders } from '~/lib/resources'
import { useT } from '~/lib/i18n'
import type { AgentSettings, Model, Provider } from '~/lib/types'
import EditIcon from '~/assets/icons/edit.svg?react'
import DeleteIcon from '~/assets/icons/delete.svg?react'
import { metaDict, pageTitle } from '~/lib/pageTitle'
import type { Route } from './+types/models'
import AddIcon from '~/assets/icons/add.svg?react'

export function meta({ matches }: Route.MetaArgs) {
  const t = metaDict(matches)
  return [{ title: pageTitle(t, t.settings.navModels, t.settings.title) }]
}

export async function loader() {
  const [providers, models, agentSettings] = await orThrow(Promise.all([
    api.listProviders(), api.listModels(), api.getAgentSettings()
  ]))
  return { providers, models, agentSettings }
}

export function clientLoader({ serverLoader }: Route.ClientLoaderArgs) {
  return loadResourceSnapshot(serverLoader, (
    ['providers', 'models', 'agentSettings'] as const
  ).map((kind) => ({ kind, scope: 'global' })))
}

export function shouldRevalidate({ currentUrl, nextUrl, formMethod, defaultShouldRevalidate }: ShouldRevalidateFunctionArgs) {
  if ((!formMethod || formMethod === 'GET') && currentUrl.pathname === nextUrl.pathname
    && currentUrl.search !== nextUrl.search) return false
  return defaultShouldRevalidate
}

export default function ModelsSettings() {
  const { t } = useT()
  const [searchParams] = useSearchParams()
  const providerResource = useProviders()
  const modelResource = useModels()
  const settingsResource = useAgentSettings()
  const [providers, setProviders] = useState<Provider[] | null>(providerResource.items)
  const [models, setModels] = useState<Model[]>(modelResource.items ?? [])
  const [settings, setSettings] = useState<AgentSettings | null>(settingsResource.items)
  const defaultProviderDraft = useRef<string | null>(null)
  const settingsVersion = useRef(0)
  const settingsPending = useRef(0)
  const reorderVersion = useRef(0)
  const reorderPending = useRef(0)
  // `?provider=` lets a caller open this page on the provider it was talking
  // about — the composer's model picker sends the one whose list it found empty.
  // A seed only: the selection is the user's from here on.
  const [activeProviderId, setActiveProviderId] = useState<string | null>(() =>
    searchParams.get('provider') ?? providerResource.items?.[0]?.id ?? null
  )

  // Provider add/edit share one modal: null = closed, { provider: null } = add,
  // { provider } = edit.
  const [providerModal, setProviderModal] = useState<{
    provider: Provider | null
  } | null>(null)
  const [modelEdit, setModelEdit] = useState<{
    provider: Provider
    model: Model | null
    /** Opened from the default-model picker: the model it creates is the one the
     *  user was trying to pick, so it becomes the selection on save. */
    asDefault?: boolean
  } | null>(null)
  // Controlled so the empty state's "add model" button can close the panel:
  // the select popup outranks the modal mask, and would otherwise float on top
  // of the dialog it just opened.
  const [defaultModelOpen, setDefaultModelOpen] = useState(false)
  // Native drag-to-reorder of the provider list. `dragId` is the row being
  // dragged, `dropId` the row it is hovering over (for the insertion hint).
  const [dragId, setDragId] = useState<string | null>(null)
  const [dropId, setDropId] = useState<string | null>(null)

  const refresh = useCallback(() => Promise.all([
    providerResource.refresh(), modelResource.refresh(), settingsResource.refresh()
  ]).catch(() => {}), [providerResource.refresh, modelResource.refresh, settingsResource.refresh])

  useEffect(() => {
    if (reorderPending.current) return
    const rows = providerResource.items
    if (!rows) {
      if (providerResource.failed) setProviders([])
      return
    }
    setProviders(rows)
    setActiveProviderId((prev) => prev && rows.some((p) => p.id === prev) ? prev : rows[0]?.id ?? null)
  }, [providerResource.items, providerResource.failed])
  useEffect(() => {
    if (modelResource.items) setModels(modelResource.items)
  }, [modelResource.items])
  useEffect(() => {
    if (!settingsPending.current && settingsResource.items && !settingsResource.refreshing && !settingsResource.failed) {
      setSettings(defaultProviderDraft.current ? { ...settingsResource.items,
        default_provider_id: defaultProviderDraft.current, default_model_id: null } : settingsResource.items)
    }
  }, [settingsResource.items])

  const activeProvider = useMemo(
    () => providers?.find((p) => p.id === activeProviderId) ?? null,
    [providers, activeProviderId]
  )

  const providerModels = useMemo(
    () => models.filter((m) => m.provider_id === activeProviderId),
    [models, activeProviderId]
  )

  const defaultProvider = useMemo(
    () =>
      providers?.find((p) => p.id === settings?.default_provider_id) ?? null,
    [providers, settings?.default_provider_id]
  )

  const updateSettings = async (patch: Partial<AgentSettings>) => {
    if (!settings) return
    const version = ++settingsVersion.current
    settingsPending.current++
    setSettings(current => current ? { ...current, ...patch } : current)
    try {
      const next = await api.putAgentSettings(patch)
      if (settingsVersion.current === version) {
        defaultProviderDraft.current = null
        setSettings(next)
      }
    } catch {
      if (settingsVersion.current === version) {
        const next = await api.getAgentSettings({ fresh: true }).catch(() => null)
        if (next && settingsVersion.current === version) {
          defaultProviderDraft.current = null
          setSettings(next)
        }
      }
    } finally {
      settingsPending.current--
    }
  }

  // Move `fromId` to `toId`'s slot and persist the whole list. Optimistic: the
  // new order shows at once and a failed save reloads the server's order back.
  const commitReorder = (fromId: string, toId: string) => {
    if (!providers || fromId === toId) return
    const from = providers.findIndex((p) => p.id === fromId)
    const to = providers.findIndex((p) => p.id === toId)
    if (from === -1 || to === -1 || from === to) return
    const next = [...providers]
    const [moved] = next.splice(from, 1)
    next.splice(to, 0, moved)
    const version = ++reorderVersion.current
    reorderPending.current++
    setProviders(next)
    void enqueueApiWrite('provider-order', async () => {
      try {
        await api.reorderProviders(next.map((p) => p.id))
      } catch {
        if (reorderVersion.current === version) {
          const rows = await api.listProviders({ fresh: true }).catch(() => null)
          if (rows && reorderVersion.current === version) setProviders(rows)
        }
      } finally {
        reorderPending.current--
      }
    })
  }

  const selectDefaultProvider = (providerId: string) => {
    defaultProviderDraft.current = providerId
    ++settingsVersion.current
    setSettings((prev) =>
      prev
        ? {
            ...prev,
            default_provider_id: providerId,
            default_model_id: null
          }
        : prev
    )
  }

  const addDefaultModel = () => {
    if (!defaultProvider) return
    setDefaultModelOpen(false)
    setModelEdit({ provider: defaultProvider, model: null, asDefault: true })
  }

  const defaultModelOptions = useMemo(
    () =>
      models
        .filter((m) => m.purpose !== 'embedding')
        .filter((m) =>
          settings?.default_provider_id
            ? m.provider_id === settings.default_provider_id
            : true
        )
        .map((m) => ({
          value: m.id,
          label: m.display_name || m.name
        })),
    [models, settings?.default_provider_id]
  )

  // The settings pointer survives deleting the model it names, so it can address
  // a model that no longer exists. Resolve it against the options and treat an
  // unresolvable pointer as "nothing selected".
  const resolvedDefaultModelId = useMemo(
    () =>
      defaultModelOptions.some((o) => o.value === settings?.default_model_id)
        ? (settings?.default_model_id ?? undefined)
        : undefined,
    [defaultModelOptions, settings?.default_model_id]
  )

  return (
    <div className="flex h-full flex-col">
      {/* Default model picker */}
      <section className="mb-6 shrink-0">
        <div className="mb-3 text-base font-semibold text-msa-text-1">
          {t.settings.modelDefault}
        </div>
        <div className="grid gap-3 sm:grid-cols-2">
          <div>
            <div className="mb-1 text-xs text-msa-text-2">
              {t.settings.provider}
            </div>
            <Select
              value={settings?.default_provider_id ?? undefined}
              onChange={selectDefaultProvider}
              options={(providers ?? []).map((p) => ({
                value: p.id,
                label: p.name,
                disabled: !p.enabled
              }))}
              showSearch={{ optionFilterProp: 'label' }}
              // The closed box shows the logo + name; the tags (built-in pill,
              // key glyph) ride the dropdown OPTIONS, where the user is choosing
              // and the "is this ready to use" signal actually helps. Both are
              // looked up by id because the option only carries value + label.
              // The name span does NOT grow (no flex-1) so the tags hug the
              // text; it only shrinks + truncates when the name is too long.
              labelRender={(props) => {
                const p = (providers ?? []).find((x) => x.id === props.value)
                return (
                  <span className="flex items-center gap-2">
                    {p && <ProviderLogo provider={p} size={18} />}
                    <span className="min-w-0 truncate">{props.label}</span>
                  </span>
                )
              }}
              optionRender={(option) => {
                const p = (providers ?? []).find((x) => x.id === option.value)
                return (
                  <div className="flex items-center gap-2">
                    {p && <ProviderLogo provider={p} size={18} />}
                    <span className="min-w-0 truncate">{option.label}</span>
                    {p && <ProviderTags provider={p} />}
                  </div>
                )
              }}
              className="w-full"
              placeholder="—"
            />
          </div>
          <div>
            <div className="mb-1 text-xs text-msa-text-2">
              {t.settings.model}
            </div>
            <Select
              // Only show a value the options can label. The active model can
              // point at a DELETED model (settings keeps the pointer), and antd
              // then renders the raw value — a base64 model id — as the label.
              // Falling back to the placeholder says "nothing selected", which is
              // what an unresolvable pointer means.
              value={resolvedDefaultModelId}
              onChange={(v) => updateSettings({ default_model_id: v })}
              options={defaultModelOptions}
              showSearch={{ optionFilterProp: 'label' }}
              open={defaultModelOpen}
              onOpenChange={setDefaultModelOpen}
              // A provider with no models leaves this picker with nothing to
              // offer, and the models list that fixes it is further down the
              // page — behind a provider selection of its own. Adding from here
              // opens the same modal that pane uses, on the provider this
              // picker is already pointed at.
              notFoundContent={
                <EmptyState
                  size="xs"
                  description={t.modelsAdmin.modelsEmpty}
                  action={
                    <EmptyStateAction
                      className="!px-4 !py-1 !text-xs"
                      onClick={addDefaultModel}
                    >
                      {t.modelsAdmin.addModel}
                    </EmptyStateAction>
                  }
                />
              }
              className="w-full"
              placeholder="—"
              disabled={!settings?.default_provider_id}
            />
          </div>
        </div>
      </section>

      {/* Providers admin — two-pane layout */}
      <section className="flex min-h-0 flex-1 flex-col">
        <div className="mb-3 flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1">
          <div className="shrink-0 text-base font-semibold text-msa-text-1">
            {t.settings.providers}
          </div>
          <CatalogSettings />
        </div>

        {/* The two-pane shell ALWAYS renders (it is the page's default look);
            emptiness is per pane — a small empty state in the provider list
            (with "add provider" still available below) and one in the detail
            pane — never a lone full-area empty state. */}
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-2xl border border-msa-line-1 md:flex-row">
          {/* Left: providers list.
              Stacked below `md`, where the shell is capped to the viewport and
              every pixel this pane takes is one the models list below it loses.
              192px leaves the rows a ~2.5-row window (44px each): the half row
              peeking at the bottom is what says "scrolls", and picking a provider
              is a short list you visit once, while picking a model is the reason
              you came. Uncapped from `md` up, where the two panes sit side by side
              and the height is no longer shared. */}
          <aside className="flex max-h-[192px] w-full shrink-0 flex-col border-b border-msa-line-1 md:max-h-none md:w-[280px] md:border-b-0 md:border-r">
            {/* pad: rows keep a 12px inset (the original p-3) whether or not the
                scrollbar takes space. */}
            <ScrollArea pad={12} className="flex flex-1 flex-col gap-1 py-3">
              {providers === null ? (
                <DeferredSkeleton rows={8} className="px-1 py-2" />
              ) : providers.length === 0 ? (
                <EmptyState
                  size="sm"
                  description={t.modelsAdmin.noProviders}
                  className="!py-8"
                />
              ) : (
                providers.map((p) => (
                  <button
                    key={p.id}
                    type="button"
                    draggable
                    onDragStart={(e) => {
                      setDragId(p.id)
                      e.dataTransfer.effectAllowed = 'move'
                    }}
                    onDragOver={(e) => {
                      e.preventDefault()
                      e.dataTransfer.dropEffect = 'move'
                      if (dragId && dragId !== p.id) setDropId(p.id)
                    }}
                    onDragLeave={() =>
                      setDropId((cur) => (cur === p.id ? null : cur))
                    }
                    onDrop={(e) => {
                      e.preventDefault()
                      if (dragId) commitReorder(dragId, p.id)
                      setDragId(null)
                      setDropId(null)
                    }}
                    onDragEnd={() => {
                      setDragId(null)
                      setDropId(null)
                    }}
                    // Long display names truncate visually; the tooltip surfaces
                    // the full text on hover so a clipped label never becomes a
                    // guess. Same pattern as the ModelSelector row.
                    title={p.name}
                    onClick={() => setActiveProviderId(p.id)}
                    className={`group flex w-full cursor-pointer items-center gap-2 rounded-[10px] border-0 px-3.5 py-3 text-left text-sm font-medium transition-all ${
                      dropId === p.id && dragId !== p.id
                        ? 'ring-2 ring-inset ring-msa-purple-6/50 '
                        : ''
                    }${dragId === p.id ? 'opacity-40 ' : ''}${
                      activeProviderId === p.id
                        ? 'bg-msa-fill-2 text-msa-text-1'
                        : 'bg-transparent text-msa-text-1 hover:bg-msa-fill-2'
                    }`}
                  >
                    <ProviderLogo provider={p} size={22} />
                    <span className="min-w-0 truncate">{p.name}</span>
                    <ProviderTags provider={p} />
                    {/* Drag handle rides the RIGHT edge (ml-auto), same as the
                        ModelSelector row's jump arrow. On the left it reserved
                        its width even while invisible, indenting every row's
                        logo/name; the whole button is draggable anyway, so this
                        is only a hover hint. */}
                    <GripIcon className="ml-auto h-4 w-4 shrink-0 cursor-grab text-msa-text-3 opacity-0 transition-opacity group-hover:opacity-60 active:cursor-grabbing" />
                  </button>
                ))
              )}
            </ScrollArea>
            <div
              className="flex cursor-pointer items-center justify-center gap-1.5 border-t border-msa-line-1 py-3.5 text-sm text-msa-purple-6 transition-opacity hover:opacity-80"
              onClick={() => setProviderModal({ provider: null })}
            >
              <AddIcon className="h-5 w-5" />
              <span>{t.modelsAdmin.addProvider}</span>
            </div>
          </aside>

          {/* Right: provider detail + models.
              Tighter gutters below `md`: at phone widths `px-7` cost 56px of a
              ~340px pane, which pushed the Base URL and protocol lines into two
              rows each and shrank the models list by roughly a card and a half. */}
          <div className="min-w-0 flex-1 overflow-y-auto px-4 py-4 md:px-7 md:py-6">
            {activeProvider ? (
              <ProviderDetail
                provider={activeProvider}
                models={providerModels}
                rawModels={providerModels}
                onAddModel={() =>
                  setModelEdit({ provider: activeProvider, model: null })
                }
                onConfigure={() =>
                  setProviderModal({ provider: activeProvider })
                }
                onDelete={async () => {
                  try {
                    await api.deleteProvider(activeProvider.id)
                    setActiveProviderId(null)
                    setProviders((rows) => rows?.filter((p) => p.id !== activeProvider.id) ?? null)
                  } catch {
                    // API errors surface via the global toast.
                  }
                }}
                onEditModel={(m) =>
                  setModelEdit({ provider: activeProvider, model: m })
                }
                onDeleteModel={async (m) => {
                  try {
                    await api.deleteModel(m.id)
                    setModels((rows) => rows.filter((row) => row.id !== m.id))
                  } catch {
                    // API errors surface via the global toast.
                  }
                }}
              />
            ) : providers === null ? (
              <DeferredSkeleton rows={6} />
            ) : (
              <EmptyState description={t.modelsAdmin.selectProvider} />
            )}
          </div>
        </div>
      </section>

      <AddProviderModal
        open={!!providerModal}
        provider={providerModal?.provider ?? null}
        onClose={() => setProviderModal(null)}
        onSaved={(p) => {
          setProviderModal(null)
          setProviders((rows) => rows?.some((row) => row.id === p.id)
            ? rows.map((row) => row.id === p.id ? p : row)
            : [...(rows ?? []), p])
          setActiveProviderId(p.id)
        }}
      />
      <ModelEditModal
        open={!!modelEdit}
        defaultProvider={modelEdit?.provider ?? null}
        model={modelEdit?.model ?? null}
        providers={providers ?? []}
        onClose={() => setModelEdit(null)}
        onSaved={async (m) => {
          const asDefault = modelEdit?.asDefault ?? false
          setModelEdit(null)
          if (asDefault && m.purpose !== 'embedding') {
            try {
              await updateSettings({
                default_provider_id: m.provider_id,
                default_model_id: m.id
              })
            } catch {
              // API errors surface via the global toast.
            }
          }
          setModels((rows) => rows.some((row) => row.id === m.id)
            ? rows.map((row) => row.id === m.id ? m : row)
            : [...rows, m])
        }}
      />
    </div>
  )
}

function GripIcon({ className }: { className?: string }) {
  return (
    <svg
      className={className}
      viewBox="0 0 24 24"
      fill="currentColor"
      aria-hidden
    >
      <circle cx="9" cy="6" r="1.5" />
      <circle cx="15" cy="6" r="1.5" />
      <circle cx="9" cy="12" r="1.5" />
      <circle cx="15" cy="12" r="1.5" />
      <circle cx="9" cy="18" r="1.5" />
      <circle cx="15" cy="18" r="1.5" />
    </svg>
  )
}

function ProviderDetail({
  provider,
  models,
  rawModels,
  onAddModel,
  onConfigure,
  onDelete,
  onEditModel,
  onDeleteModel
}: {
  provider: Provider
  models: Model[]
  rawModels: Model[]
  onAddModel: () => void
  onConfigure: () => void
  onDelete: () => void
  onEditModel: (m: Model) => void
  onDeleteModel: (m: Model) => void
}) {
  const { t } = useT()
  // Masked, not plaintext: its emptiness is all the API reveals about the key.
  const hasKey = !!provider.api_key_masked

  return (
    <div className="flex h-full min-h-0 flex-col overflow-y-auto">
      {/* Provider header */}
      <div className="mb-3 flex items-center gap-3">
        <ProviderLogo provider={provider} size={36} />
        <div
          className="min-w-0 flex-1 truncate text-lg font-semibold text-msa-text-1"
          // Same tooltip pattern as the left rail: a truncated title without a
          // tooltip forces users to click into edit to read the full name.
          title={provider.name}
        >
          {provider.name}
        </div>
        <Button
          size="small"
          icon={<EditIcon className="h-5 w-5" />}
          onClick={onConfigure}
          classNames={{
            icon: 'flex items-center justify-center'
          }}
          className="shadow-none"
        >
          {t.resources.edit}
        </Button>
        {provider.kind !== 'builtin' && (
          <Popconfirm
            title={t.modelsAdmin.deleteProviderConfirm}
            okType="danger"
            okText={t.modelsAdmin.confirm}
            cancelText={t.modelsAdmin.cancel}
            onConfirm={onDelete}
          >
            <Button
              size="small"
              danger
              icon={<DeleteIcon className="h-5 w-5" />}
              classNames={{
                icon: 'flex items-center justify-center'
              }}
              className="shadow-none"
            >
              {t.modelsAdmin.deleteProvider}
            </Button>
          </Popconfirm>
        )}
      </div>
      <div className="mb-6 flex flex-col gap-1.5">
        <div className="text-[13px] leading-5 text-msa-text-3">
          {t.modelsAdmin.baseUrl}{t.common.colon}{provider.base_url || '—'}
        </div>
        <div className="text-[13px] leading-5 text-msa-text-3">
          {t.modelsAdmin.protocol}{t.common.colon}
          {provider.protocol === 'openai'
            ? t.modelsAdmin.protocolOpenAI
            : t.modelsAdmin.protocolAnthropic}
        </div>
        {/* The stored key is never sent back to the client, so without this the
            only way to tell whether one is on file was to open the edit modal.
            Same tag and wording as that modal's field label — it reports the
            same fact, so it should not read as a second, different signal. */}
        <div className="flex items-center gap-1 text-[13px] leading-5 text-msa-text-3">
          {t.modelsAdmin.apiKey}{t.common.colon}
          <KeyStatusTag set={hasKey}>
            {provider.api_key_status === 'unavailable'
              ? t.modelsAdmin.apiKeyUnavailable
              : hasKey
              ? t.modelsAdmin.apiKeyConfigured
              : t.modelsAdmin.apiKeyMissing}
          </KeyStatusTag>
        </div>
      </div>

      {/* Models section */}
      <div className="mb-3 text-sm font-medium text-msa-text-1">
        {t.modelsAdmin.modelCount.replace('{count}', String(rawModels.length))}
      </div>

      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto">
        {models.length === 0 ? (
          <EmptyState description={t.modelsAdmin.noModels} />
        ) : (
          models.map((m) => (
            <div
              key={m.id}
              className="flex items-center gap-3 rounded-[10px] bg-msa-fill-1 px-4 py-3.5"
            >
              <div className="min-w-0 flex-1">
                <div
                  className="truncate text-sm font-medium leading-5 text-msa-text-1"
                  // Both lines can be long: display_name up to 160 chars, the
                  // model id itself often longer than the row can hold.
                  title={m.display_name || m.name}
                >
                  {m.display_name || m.name}
                </div>
                <div
                  className="mt-0.5 truncate text-xs leading-[18px] text-msa-text-3"
                  title={m.name}
                >
                  {m.name}
                </div>
                <ModelCapabilities model={m} />
              </div>
              <Tooltip title={t.modelsAdmin.editModel}>
                <button
                  type="button"
                  aria-label={`${t.modelsAdmin.editModel}: ${m.display_name || m.name}`}
                  className="shrink-0 cursor-pointer border-none bg-transparent p-0 text-msa-text-3 transition-colors hover:text-msa-purple-6 focus-visible:outline focus-visible:outline-msa-line-3"
                  onClick={() => onEditModel(m)}
                >
                  <EditIcon className="h-5 w-5" />
                </button>
              </Tooltip>
              <Popconfirm
                title={t.modelsAdmin.deleteNamedModel.replace('{name}', m.display_name || m.name)}
                okType="danger"
                onConfirm={() => onDeleteModel(m)}
              >
                <Tooltip title={t.modelsAdmin.deleteModel}>
                  <button
                    type="button"
                    aria-label={`${t.modelsAdmin.deleteModel}: ${m.display_name || m.name}`}
                    className="shrink-0 cursor-pointer border-none bg-transparent p-0 text-msa-text-3 transition-colors hover:text-msa-purple-6 focus-visible:outline focus-visible:outline-msa-line-3"
                  >
                    <DeleteIcon className="h-5 w-5" />
                  </button>
                </Tooltip>
              </Popconfirm>
            </div>
          ))
        )}

        {/* Sticky instead of antd Affix: no scroll target to wire up, and a
            short list never scrolls so it just sits inline. The wrapper pulls
            the pane background over the list gap above it (-mt-3 + pt-3 cancel
            out) so rows slide out of sight behind the button. */}
        <div className="sticky bottom-0 -mt-3 bg-msa-fill-0 pt-3">
          <div
            className="flex cursor-pointer items-center justify-center gap-1.5 rounded-[10px] border border-dashed border-msa-line-1 px-4 py-[18px] text-sm text-msa-text-brand1 transition-colors hover:border-msa-line-3"
            onClick={onAddModel}
          >
            <AddIcon className="h-5 w-5" />
            <span>{t.modelsAdmin.addModel}</span>
          </div>
        </div>
      </div>
    </div>
  )
}
