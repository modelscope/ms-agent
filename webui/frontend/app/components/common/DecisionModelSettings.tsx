import { App, Button, Input, InputNumber, Select, Switch } from 'antd'
import { useEffect, useState } from 'react'
import { api } from '~/lib/api'
import { useT } from '~/lib/i18n'
import type { Model, Provider } from '~/lib/types'

export function DecisionModelSettings() {
  const { t } = useT()
  const { message } = App.useApp()
  const [providers, setProviders] = useState<Provider[]>([])
  const [provider, setProvider] = useState<string>()
  const [model, setModel] = useState('decision-model-preview')
  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  const [models, setModels] = useState<Model[]>([])
  const [toolsEnabled, setToolsEnabled] = useState(false)
  const [routingEnabled, setRoutingEnabled] = useState(false)
  const [economyModel, setEconomyModel] = useState<string>()
  const [economyContext, setEconomyContext] = useState(0)
  const [economyTools, setEconomyTools] = useState(false)
  const [economyScope, setEconomyScope] = useState('')
  const [routingThreshold, setRoutingThreshold] = useState(0.75)
  useEffect(() => {
    let active = true
    void Promise.all([api.listProviders(), api.getAgentSettings(), api.listModels()]).then(([list, settings, availableModels]) => {
      if (!active) return
      setProviders(list)
      setProvider(settings.decision_provider_id ?? undefined)
      setModel(settings.decision_model ?? 'decision-model-preview')
      setModels(availableModels)
      setToolsEnabled(settings.decision_tools_enabled ?? false)
      setRoutingEnabled(settings.decision_routing_enabled ?? false)
      setEconomyModel(settings.decision_economy_model_id ?? undefined)
      setEconomyContext(settings.decision_economy_context_limit ?? 0)
      setEconomyTools(settings.decision_economy_supports_tools ?? false)
      setEconomyScope(settings.decision_economy_description ?? '')
      setRoutingThreshold(settings.decision_routing_threshold ?? 0.75)
    }).catch(() => {})
    return () => { active = false }
  }, [])
  const save = async () => {
    setSaving(true)
    try {
      await api.putAgentSettings({ decision_provider_id: provider, decision_model: model.trim(),
        decision_tools_enabled: toolsEnabled, decision_routing_enabled: routingEnabled,
        decision_economy_model_id: economyModel ?? null,
        decision_economy_context_limit: economyContext, decision_economy_supports_tools: economyTools,
        decision_routing_threshold: routingThreshold,
        ...(economyScope.trim() ? { decision_economy_description: economyScope.trim() } : {}) })
      void message.success(t.decisionMode.saved)
    } finally { setSaving(false) }
  }
  const test = async () => {
    if (!provider) return
    setTesting(true)
    try {
      await api.testDecisionConnection(provider, model.trim())
      void message.success(t.decisionMode.connected)
    } finally { setTesting(false) }
  }
  return <section className="space-y-3">
    <h2 className="text-base font-semibold text-msa-text-1">{t.decisionMode.settingsTitle}</h2>
    <p className="text-sm text-msa-text-3">{t.decisionMode.settingsDescription}</p>
    <div className="flex flex-wrap items-center gap-3">
      <Select aria-label={t.decisionMode.provider} className="min-w-[220px]" value={provider}
        placeholder={t.decisionMode.provider} onChange={setProvider}
        options={providers.filter(p => p.enabled).map(p => ({ value: p.id, label: p.name }))} />
      <Input aria-label={t.decisionMode.model} className="!w-[260px]" value={model} onChange={event => setModel(event.target.value)} />
      <Button disabled={!provider || !model.trim() || (routingEnabled && !economyModel)} loading={saving} onClick={() => { void save().catch(() => {}) }}>{t.decisionMode.save}</Button>
      <Button disabled={!provider || !model.trim()} loading={testing} onClick={() => { void test().catch(() => {}) }}>{t.decisionMode.test}</Button>
    </div>
    <div className="space-y-3 rounded-xl border border-msa-line-1 p-4">
      <label className="flex items-center gap-3 text-sm text-msa-text-1">
        <Switch checked={toolsEnabled} onChange={setToolsEnabled} aria-label={t.decisionMode.semanticTools} />
        {t.decisionMode.semanticTools}
      </label>
      <p className="text-sm text-msa-text-3">{t.decisionMode.semanticDescription}</p>
      <label className="flex items-center gap-3 text-sm text-msa-text-1">
        <Switch checked={routingEnabled} onChange={setRoutingEnabled} aria-label={t.decisionMode.initialRouting} />
        {t.decisionMode.initialRouting}
      </label>
      <p className="text-sm text-msa-text-3">{t.decisionMode.routingDescription}</p>
      <Select aria-label={t.decisionMode.economyModel} className="w-full max-w-md" allowClear
        placeholder={t.decisionMode.economyModel} value={economyModel} onChange={value => {
          setEconomyModel(value); setEconomyContext(0); setEconomyTools(false)
        }}
        options={models.filter(m => m.purpose !== 'embedding' && !/^(decision-model|jev)/i.test(m.name))
          .map(m => ({ value: m.id, label: `${m.provider_id} · ${m.display_name || m.name}` }))} />
      {routingEnabled && <details className="space-y-3 text-sm text-msa-text-2">
        <summary className="cursor-pointer">{t.decisionMode.candidateCapabilities}</summary>
        <p className="text-xs text-msa-text-3">{t.decisionMode.capabilitiesHint}</p>
        <label className="flex flex-wrap items-center gap-3">
          {t.decisionMode.contextCapacity}
          <InputNumber aria-label={t.decisionMode.contextCapacity} min={0} max={2000000}
            value={economyContext} onChange={value => setEconomyContext(value ?? 0)} />
        </label>
        <label className="flex items-center gap-3">
          <Switch checked={economyTools} onChange={setEconomyTools} aria-label={t.decisionMode.confirmTools} />
          {t.decisionMode.confirmTools}
        </label>
        <Input.TextArea aria-label={t.decisionMode.candidateScope} value={economyScope}
          placeholder={t.decisionMode.candidateScope} maxLength={2000} autoSize={{ minRows: 2, maxRows: 5 }}
          onChange={event => setEconomyScope(event.target.value)} />
        <label className="flex flex-wrap items-center gap-3">
          {t.decisionMode.routingThreshold}
          <InputNumber aria-label={t.decisionMode.routingThreshold} min={0.5} max={1} step={0.05}
            value={routingThreshold} onChange={value => setRoutingThreshold(value ?? 0.75)} />
        </label>
      </details>}
      <p className="text-xs text-msa-text-3">{t.decisionMode.newConversationsOnly}</p>
    </div>
  </section>
}
