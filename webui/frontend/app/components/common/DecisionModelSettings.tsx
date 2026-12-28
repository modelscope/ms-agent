import { App, Button, Input, Select } from 'antd'
import { useState } from 'react'
import { Link } from 'react-router'
import { MsaSwitch } from '~/components/common/MsaSwitch'
import { api } from '~/lib/api'
import { useT } from '~/lib/i18n'
import { useAgentSettings, useProviders } from '~/lib/resources'
import type { AgentSettings, DecisionProtocol } from '~/lib/types'

const protocols: { value: DecisionProtocol; label: string; example: string }[] = [
  { value: 'systemone', label: 'System One', example: 'decision-model' },
  { value: 'openai_decisions', label: 'OpenAI Decisions', example: 'gpt-6-luna' },
  { value: 'gemini_decisions', label: 'Gemini Decisions', example: 'gemini-decision-2' }
]

export function DecisionModelSettings({ settings }: { settings: AgentSettings }) {
  const { t } = useT()
  const labels = t.decisionMode
  const { message } = App.useApp()
  const providers = useProviders().items ?? []
  const { refresh } = useAgentSettings()
  const [draft, setDraft] = useState<Partial<AgentSettings>>({})
  const [pending, setPending] = useState<'save' | 'test' | null>(null)
  const [latency, setLatency] = useState<number>()
  const values = { ...settings, ...draft }
  const protocol = values.decision_protocol ?? 'systemone'
  const provider = values.decision_provider_id ?? undefined
  const model = values.decision_model ?? protocols.find(p => p.value === protocol)!.example
  const enabled = providers.filter(p => p.enabled)
  const ready = provider && enabled.some(p => p.id === provider) && model.trim()
  const patch = (change: Partial<AgentSettings>) => {
    setDraft(previous => ({ ...previous, ...change }))
    setLatency(undefined)
  }
  const submit = async (action: 'test' | 'save') => {
    if (!provider || !ready || pending) return
    setPending(action)
    try {
      if (action === 'test') {
        setLatency(undefined)
        const result = await api.testDecisionConnection(provider, model.trim(), protocol)
        setLatency(result.elapsed_ms)
        return
      }
      // Keep independent changes made in a second settings tab. The server
      // resolves omitted fields from its current profile.
      const changes = { ...draft }
      if (model.trim() !== settings.decision_model) changes.decision_model = model.trim()
      if (!settings.decision_provider_id) changes.decision_provider_id = provider
      await api.putAgentSettings(changes)
      void message.success(labels.saved)
      await refresh()
      setDraft({})
    } finally {
      setPending(null)
    }
  }
  return <section className="space-y-4">
    <div>
      <h2 className="text-base font-semibold text-msa-text-1">{labels.settingsTitle}</h2>
      <p className="mt-1 text-sm text-msa-text-3">{labels.settingsDescription}</p>
    </div>
    {!enabled.length && <Link to="/settings/models" className="text-sm text-msa-text-brand1">{labels.noProviders}</Link>}
    <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
      <label className="flex min-w-0 flex-col gap-1.5 text-sm text-msa-text-2">
        {labels.provider}
        <Select aria-label={labels.provider} value={provider} disabled={!!pending}
          placeholder={labels.provider} onChange={value => patch({ decision_provider_id: value })}
          options={enabled.map(p => ({ value: p.id, label: p.name }))} />
      </label>
      <label className="flex min-w-0 flex-col gap-1.5 text-sm text-msa-text-2">
        {labels.protocol}
        <Select<DecisionProtocol> aria-label={labels.protocol} value={protocol} disabled={!!pending}
          options={protocols} onChange={value => {
            const preset = protocols.some(p => p.example === model) || model === 'decision-model-preview'
            patch({ decision_protocol: value,
              ...(preset ? { decision_model: protocols.find(p => p.value === value)!.example } : {}) })
          }} />
      </label>
      <label className="flex min-w-0 flex-col gap-1.5 text-sm text-msa-text-2">
        {labels.model}
        <Input aria-label={labels.model} value={model} disabled={!!pending}
          onChange={event => patch({ decision_model: event.target.value })} />
      </label>
    </div>
    <p className="text-xs text-msa-text-3">
      {model === 'decision-model-preview' ? labels.previewRetired : labels.protocolHint}
    </p>
    <div className="flex items-center justify-between gap-5">
      <div>
        <div className="text-sm font-medium text-msa-text-1">{labels.semanticTools}</div>
        <p className="mt-1 text-xs text-msa-text-3">{labels.semanticDescription}</p>
      </div>
      <MsaSwitch checked={values.decision_tools_enabled ?? false} disabled={!!pending}
        ariaLabel={labels.semanticTools} onChange={value => patch({ decision_tools_enabled: value })} />
    </div>
    <div className="flex flex-wrap items-center gap-3">
      <Button type="primary" disabled={!ready || !Object.keys(draft).length || pending === 'test'} loading={pending === 'save'}
        onClick={() => { void submit('save').catch(() => {}) }}>{labels.save}</Button>
      <Button disabled={!ready || pending === 'save'} loading={pending === 'test'}
        onClick={() => { void submit('test').catch(() => {}) }}>{labels.test}</Button>
      <span role="status" className="text-xs text-msa-text-3">
        {latency !== undefined && labels.latency.replace('{ms}', String(latency))}
      </span>
    </div>
  </section>
}
