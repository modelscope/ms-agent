import { Input, Select, Tooltip } from 'antd'
import { useEffect, useRef, useState } from 'react'
import { Link, useLocation } from 'react-router'
import { MsaSwitch } from '~/components/common/MsaSwitch'
import { useT } from '~/lib/i18n'
import { useProviders } from '~/lib/resources'
import type { AgentSettings, DecisionProtocol } from '~/lib/types'

const protocols: { value: DecisionProtocol; label: string; example: string }[] = [
  { value: 'systemone', label: 'System One', example: 'decision-model' },
  { value: 'openai_decisions', label: 'OpenAI Decisions', example: 'gpt-6-luna' },
  { value: 'gemini_decisions', label: 'Gemini Decisions', example: 'gemini-decision-2' }
]

export function DecisionModelSettings({ settings, onChange }: {
  settings: AgentSettings
  onChange: (patch: Partial<AgentSettings>) => void
}) {
  const { t: { decisionMode: labels } } = useT()
  const providers = useProviders().items
  const enabled = (providers ?? []).filter(p => p.enabled)
  const ready = providers != null
  const section = useRef<HTMLElement>(null)
  const { hash } = useLocation()
  useEffect(() => {
    if (!ready || (hash || window.location.hash) !== '#decision-model') return
    // Wait for the provider fields and the settings layout to occupy their final height.
    const frame = requestAnimationFrame(() => section.current?.scrollIntoView({ behavior: 'smooth', block: 'center' }))
    return () => cancelAnimationFrame(frame)
  }, [hash, ready])

  const protocol = settings.decision_protocol ?? 'systemone'
  const provider = settings.decision_provider_id ?? undefined
  const preset = (value: DecisionProtocol) => protocols.find(p => p.value === value)!.example
  const model = settings.decision_model || preset(protocol)
  const [draft, setDraft] = useState<string>()
  const commit = () => {
    const name = draft?.trim()
    setDraft(undefined)
    if (name && name !== model) onChange({ decision_model: name })
  }

  return <section ref={section} id="decision-model" className="space-y-4">
    <div>
      <h2 className="text-base font-semibold text-msa-text-1">{labels.settingsTitle}</h2>
      <p className="mt-1 text-sm text-msa-text-3">{labels.settingsDescription}</p>
    </div>
    {ready && (!enabled.length ? <Link to="/settings/models" className="text-sm text-msa-text-brand1">{labels.noProviders}</Link> : <>
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
        <label className="flex min-w-0 flex-col gap-1.5 text-sm text-msa-text-2">
          {labels.provider}
          <Select aria-label={labels.provider} allowClear value={provider} placeholder={labels.provider}
            onChange={value => onChange({ decision_provider_id: value ?? null })}
            options={enabled.map(p => ({ value: p.id, label: p.name }))} />
        </label>
        <label className="flex min-w-0 flex-col gap-1.5 text-sm text-msa-text-2">
          {labels.protocol}
          <Select<DecisionProtocol> aria-label={labels.protocol} value={protocol}
            options={protocols} onChange={value => {
              const usePreset = protocols.some(p => p.example === model) || model === 'decision-model-preview'
              onChange({ decision_protocol: value, ...(usePreset ? { decision_model: preset(value) } : {}) })
            }} />
        </label>
        <label className="flex min-w-0 flex-col gap-1.5 text-sm text-msa-text-2">
          {labels.model}
          <Input aria-label={labels.model} value={draft ?? model} onChange={event => setDraft(event.target.value)}
            onBlur={commit} onPressEnter={event => {
              if (!event.nativeEvent.isComposing) event.currentTarget.blur()
            }} />
        </label>
      </div>
      {(draft ?? model) === 'decision-model-preview' &&
        <p className="text-xs text-msa-deco-yellow">{labels.previewRetired}</p>}
      <div className="flex items-center gap-3 text-sm text-msa-text-1">
        <Tooltip title={labels.semanticHint} trigger={['hover', 'focus']}>
          <span tabIndex={0} className="cursor-help">{labels.semanticTools}</span>
        </Tooltip>
        <MsaSwitch checked={settings.decision_tools_enabled ?? true} ariaLabel={labels.semanticTools}
          onChange={value => onChange({ decision_tools_enabled: value })} />
      </div>
    </>)}
  </section>
}
