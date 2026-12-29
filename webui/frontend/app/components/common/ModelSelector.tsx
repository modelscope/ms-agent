import { CheckOutlined, InfoCircleOutlined } from '@ant-design/icons'
import { Modal, Popover, Tooltip } from 'antd'
import { Fragment, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router'
import { ProviderTags } from '~/components/models/ProviderTags'
import { ProviderLogo } from '~/components/models/ProviderLogo'
import { ModelEditModal } from '~/components/models/ModelEditModal'
import { useT } from '~/lib/i18n'
import type { AgentSettings, GenerationDefaults, Model, Provider, ReasoningEffort } from '~/lib/types'
import { api } from '~/lib/api'
import { effortLabel, thinkingHint, thinkingLabel } from '~/components/models/ModelCapabilities'
import { PillButton } from './PillButton'
import { MsaButton } from './MsaButton'
import { EmptyState, EmptyStateAction } from './EmptyState'
import { DeferredSkeleton } from './DeferredSkeleton'
import { ScrollArea } from './ScrollArea'
import './ModelSelector.css'
import JumpIcon from '~/assets/icons/jump.svg?react'
import BackIcon from '~/assets/icons/back.svg?react'
import EditIcon from '~/assets/icons/edit.svg?react'
import { IconButton } from './IconButton'

interface ModelSelectorProps {
  /** null while the lists are still loading — the panel then shows a
   * skeleton instead of an "empty" state that isn't true yet. */
  models: Model[] | null
  providers: Provider[] | null
  settings: AgentSettings | null
  disabled?: boolean
  effort?: ReasoningEffort
  onSelectModel: (providerId: string, modelId: string) => void
  onThinkingChange: (modelId: string, effort: ReasoningEffort) => void
}

function ModelThinkingControl({ model, effort, disabled, onChange }: {
  model: Model
  effort?: ReasoningEffort
  disabled: boolean
  onChange: (modelId: string, effort: ReasoningEffort) => void
}) {
  const { t } = useT()
  const [resolved, setResolved] = useState<{ effort: ReasoningEffort; defaults: GenerationDefaults } | null>(null)
  useEffect(() => {
    let current = true
    setResolved(null)
    if (effort !== undefined && effort !== model.generation_defaults?.effort
      && !model.generation_defaults?.effort_options.includes(effort)) {
      api.getGenerationDefaults(model.provider_id, model.name, undefined, effort)
        .then((defaults) => { if (current) setResolved({ effort, defaults }) })
        .catch(() => {})
    }
    return () => { current = false }
  }, [effort, model.id, model.name, model.provider_id, model.generation_defaults])
  const defaults = resolved && resolved.effort === effort ? resolved.defaults : model.generation_defaults
  const displayDefaults = defaults && effort !== undefined ? { ...defaults, effort } : defaults
  const options = defaults?.reasoning === false || defaults?.reasoning_control === 'none'
    ? [] : defaults?.effort_options ?? []
  const locked = disabled || !options.length || !!defaults?.raw_override || !!defaults?.configuration_error
  const requestedEffort = effort ?? defaults?.effort
  // Legacy "on" and compatibility aliases can resolve to a model-specific
  // level. Display the SDK's effective value instead of an arbitrary slider default.
  const selectedEffort = options.some(value => value === requestedEffort)
    ? requestedEffort : defaults?.effective
  const label = thinkingLabel(displayDefaults, t)
  const levels = options.filter(value => value !== 'auto' && value !== 'off' && value !== 'on')
  const switches: ReasoningEffort[] = [...options.filter(value => value === 'auto' || value === 'off'), 'on']
  const [lastLevel, setLastLevel] = useState<ReasoningEffort | undefined>(undefined)
  const [dragging, setDragging] = useState(false)
  const pointerStart = useRef<number | null>(null)
  const manual = levels.some(value => value === selectedEffort)
  const thinkingOn = manual || selectedEffort === 'on'
  const switchIndex = switches.findIndex(value => value === (thinkingOn ? 'on' : selectedEffort))
  const level = manual ? selectedEffort : lastLevel ?? (levels.includes('medium') ? 'medium' : levels[0])
  const levelIndex = Math.max(0, levels.findIndex(value => value === level))
  const progress = levels.length > 1 ? levelIndex / (levels.length - 1) : 0
  const fillWidth = `calc(${progress * 100}% + ${24 - progress * 30}px)`
  const changeEffort = (value: ReasoningEffort) => {
    if (locked || value === selectedEffort) return
    if (manual) setLastLevel(levels[levelIndex])
    if (levels.some(level => level === value)) setLastLevel(value)
    onChange(model.id, value)
  }

  return (
    <div role="group" aria-label={t.modelsAdmin.thinkingStrengthLabel}
      className="flex flex-col gap-3 text-xs">
      <div className="flex items-center gap-1.5">
        <span className="font-semibold text-msa-text-2">{t.modelsAdmin.thinkingStrengthLabel}</span>
        <Tooltip title={defaults?.raw_override ? t.modelsAdmin.thinkingRawOverride : thinkingHint(defaults, t)}
          trigger={['hover', 'focus']}>
          <span tabIndex={0} aria-label={t.modelsAdmin.thinkingStrengthLabel}
            className="inline-flex cursor-help text-msa-text-3/75">
            <InfoCircleOutlined aria-hidden="true" />
          </span>
        </Tooltip>
        {levels.length > 1 && !defaults?.raw_override && !defaults?.configuration_error &&
          <span className="ml-auto text-msa-text-2" aria-live="polite">{effortLabel(levels[levelIndex], t)}</span>}
      </div>
      {options.length && !defaults?.raw_override && !defaults?.configuration_error ? (
        <div className="flex min-w-0 items-center gap-3">
          {!!switches.length && <div className="msel-thinking-switches">
            <div className="msel-thinking-switch-indicator" aria-hidden="true"
              style={{ width: `calc((100% - 6px) / ${switches.length})`,
                transform: `translateX(${Math.max(0, switchIndex) * 100}%)`, opacity: switchIndex >= 0 ? 1 : 0 }} />
            {switches.map((value, index) => (
              <MsaButton key={value} variant="ghost"
                disabled={locked || (value === 'on' && !levels.length && !options.includes('on'))}
                aria-pressed={index === switchIndex}
                className={`relative! h-6! rounded-md! bg-transparent! px-1.5! py-0! text-xs! hover:bg-transparent! disabled:text-msa-text-disabled! ${index === switchIndex ? 'font-semibold text-msa-text-1!' : 'text-msa-text-3!'}`}
                onClick={() => changeEffort(value === 'on' && levels.length ? levels[levelIndex] : value)}>
                {effortLabel(value, t)}
              </MsaButton>
            ))}
          </div>}
          {levels.length > 1 && <div className={`msel-thinking-levels${dragging ? ' msel-thinking-dragging' : ''}`}>
            <div className="msel-thinking-fill msel-thinking-muted-fill" aria-hidden="true"
              style={{ width: fillWidth }} />
            <div className="msel-thinking-fill"
              style={{ width: fillWidth, opacity: thinkingOn && !locked ? 1 : 0 }} />
            <div className="msel-thinking-marks" aria-hidden="true">
              {levels.map((value, index) => <span key={value}
                className={`h-1.5 w-1.5 rounded-full ${thinkingOn && !locked && index <= levelIndex ? 'bg-msa-neutral-1' : 'bg-msa-text-3/25'}`} />)}
            </div>
            <div className="msel-thinking-thumb" aria-hidden="true"
              style={{ left: `calc(${progress * 100}% + ${6 - progress * 30}px)` }} />
            <input type="range" className="msel-thinking-range" min={0} max={levels.length - 1} step={1}
              value={levelIndex} disabled={locked}
              aria-label={t.modelsAdmin.thinkingStrengthLabel} aria-valuetext={effortLabel(levels[levelIndex], t)}
              onChange={event => changeEffort(levels[Number(event.currentTarget.value)])}
              onPointerDown={event => { pointerStart.current = event.clientX }}
              onPointerMove={event => {
                if (pointerStart.current !== null && Math.abs(event.clientX - pointerStart.current) > 4) setDragging(true)
              }}
              onPointerUp={event => {
                pointerStart.current = null
                setDragging(false)
                if (!manual) changeEffort(levels[Number(event.currentTarget.value)])
              }}
              onLostPointerCapture={() => { pointerStart.current = null; setDragging(false) }}
              onKeyDown={event => {
                if (event.key === 'Enter' || event.key === ' ') {
                  event.preventDefault()
                  changeEffort(levels[levelIndex])
                }
              }} />
          </div>}
        </div>
      ) : <span className="text-msa-text-2">{label}</span>}
    </div>
  )
}

export function ModelSelector({
  models,
  providers,
  settings,
  disabled = false,
  effort,
  onSelectModel,
  onThinkingChange
}: ModelSelectorProps) {
  const { t } = useT()
  const navigate = useNavigate()
  const [open, setOpen] = useState(false)
  const [pickerOpen, setPickerOpen] = useState(false)
  const [selectedModelId, setSelectedModelId] = useState<string | null>(null)
  const [activeProviderId, setActiveProviderId] = useState<string | null>(null)
  const [drilled, setDrilled] = useState(true)
  const [editingModel, setEditingModel] = useState<Model | null>(null)
  const closeModelEdit = () => {
    setEditingModel(null)
    setPickerOpen(true)
  }

  const defaultModel = useMemo(
    () => models?.find((m) => m.id === settings?.default_model_id) ?? null,
    [models, settings]
  )

  // Sync active provider with the current default provider when opening.
  const effectiveProviderId =
    activeProviderId ??
    defaultModel?.provider_id ??
    settings?.default_provider_id ??
    providers?.[0]?.id ??
    null

  const activeProvider = useMemo(
    () => providers?.find((p) => p.id === effectiveProviderId) ?? null,
    [providers, effectiveProviderId]
  )

  const providerModels = useMemo(
    () =>
      (models ?? [])
        .filter((m) => m.provider_id === effectiveProviderId && m.purpose !== 'embedding'
          && !m.name.startsWith('decision-model') && !m.name.toLowerCase().startsWith('jev')
          && !(m.provider_id === settings?.decision_provider_id && m.name === settings?.decision_model))
        .sort((a, b) =>
          (a.display_name || a.name).localeCompare(b.display_name || b.name)
        ),
    [models, effectiveProviderId, settings?.decision_provider_id, settings?.decision_model]
  )

  const currentProvider = providers?.find((p) => p.id === defaultModel?.provider_id) ?? null
  const selectedModel = providerModels.find((m) => m.id === selectedModelId)
  const openPicker = () => {
    if (disabled) return
    setOpen(false)
    setActiveProviderId(defaultModel?.provider_id ?? settings?.default_provider_id ?? providers?.[0]?.id ?? null)
    setSelectedModelId(defaultModel?.id ?? null)
    setDrilled(true)
    setPickerOpen(true)
  }
  const confirmModel = () => {
    if (disabled || !selectedModel) return
    if (selectedModel.id !== defaultModel?.id) onSelectModel(selectedModel.provider_id, selectedModel.id)
    setPickerOpen(false)
  }

  /** A provider with no models is a dead end here — models are added in global
   * settings, never from this picker. The provider being browsed rides along in
   * the URL so the page opens on it instead of on its own first one, which is
   * rarely the one the user just found empty. */
  const goAddModels = () => {
    setPickerOpen(false)
    navigate(
      activeProvider
        ? `/settings/models?provider=${encodeURIComponent(activeProvider.id)}`
        : '/settings/models'
    )
  }

  return (
    <>
      <Popover
        open={open}
        onOpenChange={(value) => setOpen(value && !disabled && !pickerOpen)}
        trigger="click"
        placement="topLeft"
        classNames={{ container: 'rounded-xl! p-4!' }}
        content={
          <div className="flex w-[336px] max-w-[calc(100vw-64px)] flex-col gap-3 text-msa-text-1">
            <div className="flex min-w-0 items-center gap-2">
              {currentProvider ? <>
                <ProviderLogo provider={currentProvider} size={20} />
                <span title={currentProvider.name} className="min-w-0 truncate text-base font-medium">{currentProvider.name}</span>
                {currentProvider.kind === 'builtin' && <span className="shrink-0 rounded-md bg-msa-fill-2 px-2 py-0.5 text-xs text-msa-text-2">{t.modelsAdmin.builtinBadge}</span>}
              </> : <span className="text-sm font-medium">{t.modelsAdmin.modelPickerTitle}</span>}
              <MsaButton variant="ghost" disabled={disabled} onClick={openPicker}
                className="ml-auto! h-6! shrink-0 px-1! py-0! text-xs! text-msa-text-3!">
                {t.modelsAdmin.changeModel}<JumpIcon className="h-3.5 w-3.5" aria-hidden="true" />
              </MsaButton>
            </div>
            <div title={defaultModel?.name} className="truncate text-sm text-msa-text-3">{defaultModel?.name ?? t.home.modelUnset}</div>
            {defaultModel && <div className="border-x-0 border-b-0 border-t border-solid border-msa-line-1 pt-4">
              <ModelThinkingControl key={defaultModel.id} model={defaultModel} effort={effort}
                disabled={disabled} onChange={onThinkingChange} />
            </div>}
          </div>
        }
      >
        <PillButton disabled={disabled} open={open || pickerOpen}
          icon={<span className="h-2 w-2 inline-block rounded-full bg-msa-purple-5" />}>
          {defaultModel?.display_name || defaultModel?.name || t.home.modelUnset}
        </PillButton>
      </Popover>
      <Modal open={pickerOpen} title={t.modelsAdmin.modelPickerTitle} width={688}
        onCancel={() => setPickerOpen(false)} onOk={confirmModel}
        okText={t.modelsAdmin.confirm} cancelText={t.modelsAdmin.cancel}
        okButtonProps={{ disabled: disabled || !selectedModel, className: 'bg-msa-purple-10! border-none! shadow-none! disabled:opacity-40' }}
        classNames={{ body: 'overflow-hidden!' }}>
        <div className="flex h-[300px] max-h-[50vh] w-full">
          {/* Left: providers. Fixed width from `sm` up so the column can't
              expand to fit the widest provider name and squeeze the models
              column; below `sm` it spans the full panel and yields it once
              drilled in. `pad` is 12 because ScrollArea only subtracts the
              scrollbar back out when `pad` is at least the bar width. */}
          <ScrollArea
            pad={12}
            className={`h-full w-full shrink-0 flex-col gap-1 border-msa-line-1 py-[6px] sm:flex sm:w-[280px] sm:border-r ${
              drilled ? 'hidden' : 'flex'
            }`}
          >
            {(providers ?? []).map((p) => {
              const selected = p.id === effectiveProviderId
              return (
                <button
                  key={p.id}
                  type="button"
                  title={p.name}
                  disabled={disabled}
                  aria-pressed={selected}
                  onClick={() => {
                    setActiveProviderId(p.id)
                    setDrilled(true)
                  }}
                  className={`flex w-full cursor-pointer items-center gap-2 rounded-[8px] border-0 px-[10px] py-[13px] text-left text-sm font-medium transition-colors ${
                    selected
                      ? 'bg-msa-fill-4 text-msa-text-brand1'
                      : 'bg-msa-fill-0 text-msa-text-1 hover:bg-msa-fill-4 hover:text-msa-text-brand1'
                  }`}
                >
                  {/* No `flex-1` on the name: it would claim the row's slack and
                      push the tags over to the arrow. */}
                  <ProviderLogo provider={p} size={20} />
                  <span className="min-w-0 truncate">{p.name}</span>
                  <ProviderTags provider={p} />
                  <JumpIcon className="ml-auto h-[15px] w-[15px] shrink-0 text-msa-text-3" />
                </button>
              )
            })}
          </ScrollArea>

          {/* Right: models */}
          <div
            className={`h-full min-w-0 flex-1 flex-col sm:flex ${
              drilled ? 'flex' : 'hidden'
            }`}
          >
            {/* The way back up, and the only thing naming the provider these
                models belong to once the list beside them is off screen. Phone
                only — from `sm` up the provider column is right there, and a
                second copy of its name would just repeat it. */}
            {activeProvider && (
              <>
                <button
                  type="button"
                  onClick={() => setDrilled(false)}
                  title={t.modelsAdmin.changeProvider}
                  className="flex shrink-0 cursor-pointer items-center gap-1.5 border-0 bg-msa-fill-0 px-[10px] py-[10px] text-left text-sm font-medium text-msa-text-1 transition-colors hover:text-msa-text-brand1 sm:hidden"
                >
                  <BackIcon className="h-5 w-5 shrink-0" />
                  <span className="min-w-0 truncate">
                    {activeProvider.name}
                  </span>
                </button>
                <div className="h-px shrink-0 bg-msa-line-1 sm:hidden" />
              </>
            )}

            {/* Same 12px inset as the provider column, so the divider has an
                equal gap on either side. */}
            <ScrollArea pad={12} className="flex-1 py-[6px]">
              {models === null || providers === null ? (
                <DeferredSkeleton rows={5} className="p-2" />
              ) : activeProvider ? (
                providerModels.length === 0 ? (
                  <div className="flex h-full items-center justify-center">
                    <EmptyState
                      size="sm"
                      // The pane is 300px tall and the illustration, copy and
                      // button already fill it — the variant's own vertical
                      // padding on top of that would push the button out of
                      // reach (a centred flex child clips, it does not scroll).
                      className="!py-0"
                      description={t.modelsAdmin.modelsEmpty}
                      action={
                        <EmptyStateAction
                          className="!px-4 !py-1 !text-xs"
                          onClick={goAddModels}
                        >
                          {t.modelsAdmin.addModel}
                        </EmptyStateAction>
                      }
                    />
                  </div>
                ) : (
                  <div className="msel-list flex flex-col">
                    {providerModels.map((m, idx) => {
                      const selected = m.id === selectedModelId
                      return (
                        <Fragment key={m.id}>
                          {idx > 0 && (
                            <div className="msel-divider mx-[10px] my-[1px] h-px bg-msa-line-1 transition-opacity" />
                          )}
                          <div className={`msel-row flex w-full items-center rounded-[8px] pr-[10px] text-sm font-medium transition-colors ${
                            selected
                              ? 'msel-selected bg-msa-fill-4 text-msa-text-brand1'
                              : 'bg-msa-fill-0 text-msa-text-1 hover:bg-msa-fill-4'
                          }`}>
                            <button
                              type="button"
                              title={m.display_name || m.name}
                              disabled={disabled}
                              aria-pressed={selected}
                              onClick={() => setSelectedModelId(m.id)}
                              className="flex min-w-0 flex-1 cursor-pointer items-center justify-between gap-2 rounded-[8px] border-0 bg-transparent px-[10px] py-[13px] text-left [font:inherit] text-inherit"
                            >
                              <span className="flex min-w-0 flex-1 flex-col">
                                <span className="truncate">
                                  {m.display_name || m.name}
                                </span>
                                {m.display_name && (
                                  <span className="truncate text-xs font-normal text-msa-text-3">
                                    {m.name}
                                  </span>
                                )}
                              </span>
                              {selected && (
                                <CheckOutlined className="shrink-0 h-[15px] w-[15px] text-msa-text-brand1" />
                              )}
                            </button>
                            <Tooltip title={t.modelsAdmin.editModel}>
                              <IconButton
                                size="sm"
                                disabled={disabled}
                                aria-label={`${t.modelsAdmin.editModel}: ${m.display_name || m.name}`}
                                icon={<EditIcon className="h-4 w-4" />}
                                className="shrink-0 text-msa-text-3 hover:!text-msa-text-brand1"
                                onClick={() => {
                                  setEditingModel(m)
                                  setPickerOpen(false)
                                }}
                              />
                            </Tooltip>
                          </div>
                        </Fragment>
                      )
                    })}
                  </div>
                )
              ) : (
                <div className="flex h-full items-center justify-center text-sm text-msa-text-3">
                  —
                </div>
              )}
            </ScrollArea>
          </div>
        </div>
      </Modal>
      <ModelEditModal
        open={!!editingModel}
        model={editingModel}
        defaultProvider={providers?.find(p => p.id === editingModel?.provider_id) ?? null}
        providers={providers ?? []}
        onClose={closeModelEdit}
        onSaved={closeModelEdit}
      />
    </>
  )
}
