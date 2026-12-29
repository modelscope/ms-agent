import { DecisionModelSettings } from '~/components/common/DecisionModelSettings'
import { App, Input, Radio } from 'antd'
import { useCallback, useEffect, useRef, useState } from 'react'
import {
  MemoryModelConfig,
  type MemoryModelValue
} from '~/components/project/MemoryModelConfig'
import { MsaSwitch } from '~/components/common/MsaSwitch'
import { MsaTextArea } from '~/components/common/MsaTextArea'
import { api, orThrow } from '~/lib/api'
import { confirmDocumentOverwrite } from '~/lib/documentConflict'
import { useLoaderData } from 'react-router'
import { loadResourceSnapshot, useAgentSettings } from '~/lib/resources'
import { useOnProjectSettingsChanged } from '~/lib/events'
import { useT } from '~/lib/i18n'
import type { AgentSettings, Profile } from '~/lib/types'
import { metaDict, pageTitle } from '~/lib/pageTitle'
import type { Route } from './+types/personalization'

export function meta({ matches }: Route.MetaArgs) {
  const t = metaDict(matches)
  return [{ title: pageTitle(t, t.settings.navPersonalization, t.settings.title) }]
}

export async function loader() {
  const [instruction, profile, agentSettings] = await orThrow(Promise.all([
    api.getInstruction('global'), api.getProfile(), api.getAgentSettings()
  ]))
  return { instruction, profile, agentSettings }
}

export function clientLoader({ serverLoader }: Route.ClientLoaderArgs) {
  return loadResourceSnapshot(serverLoader, [{ kind: 'agentSettings', scope: 'global' }])
}

const PROFILE_FIELDS = ['agent_calls_user', 'description'] as const

export default function PersonalizationSettings() {
  const { t } = useT()
  const { notification } = App.useApp()
  const mounted = useRef(false)
  const confirmation = useRef<{ destroy: () => void } | null>(null)
  const instructionPending = useRef(false)
  const instructionPendingBlur = useRef(false)
  const [instructionSaving, setInstructionSaving] = useState(false)
  const initial = useLoaderData<typeof loader>()
  const settingsResource = useAgentSettings()
  const [content, setContent] = useState(initial.instruction.content)
  const instructionBaseline = useRef(initial.instruction.content)
  const draftRef = useRef(initial.instruction.content)
  const profileBaseline = useRef(initial.profile)
  const [profile, setProfile] = useState<Profile | null>(initial.profile)
  const [settings, setSettings] = useState<AgentSettings | null>(settingsResource.items)
  const confirmedSettings = useRef(initial.agentSettings)
  const settingsVersion = useRef(0)
  const pendingWrites = useRef(0)
  const profilePending = useRef({ agent_calls_user: false, description: false })

  const loadInstruction = useCallback(() => {
    void api.getInstruction('global', { fresh: true }).then((r) => {
      if (!mounted.current || instructionPending.current || confirmation.current) return
      if (draftRef.current !== instructionBaseline.current) return
      instructionBaseline.current = r.content
      draftRef.current = r.content
      setContent(r.content)
    }).catch(() => {})
  }, [])
  const loadProfile = useCallback(() => {
    void api.getProfile({ fresh: true }).then((next) => {
      if (!mounted.current) return
      const previous = profileBaseline.current
      profileBaseline.current = next
      setProfile((current) => {
        const merged = { ...next }
        for (const field of PROFILE_FIELDS) {
          if (current && (profilePending.current[field] || current[field] !== previous?.[field])) {
            merged[field] = current[field]
          }
        }
        return merged
      })
    }).catch(() => {})
  }, [])
  useEffect(() => {
    mounted.current = true
    loadInstruction()
    loadProfile()
    return () => {
      mounted.current = false
      confirmation.current?.destroy()
      confirmation.current = null
    }
  }, [loadInstruction, loadProfile])
  useOnProjectSettingsChanged(loadInstruction, ['instructions'], 'global')
  useOnProjectSettingsChanged(loadProfile, ['profile'], 'global')
  useEffect(() => {
    if (!pendingWrites.current && settingsResource.items) {
      confirmedSettings.current = settingsResource.items
      setSettings(settingsResource.items)
    }
  }, [settingsResource.items])

  const saveInstruction = async () => {
    if (!mounted.current || confirmation.current) return
    if (instructionPending.current) {
      instructionPendingBlur.current = true
      return
    }
    const draft = draftRef.current
    if (draft === instructionBaseline.current) return
    instructionPending.current = true
    setInstructionSaving(true)
    const accept = (next: { content: string }) => {
      if (!mounted.current) return
      instructionBaseline.current = next.content
    }
    try {
      accept(await api.putInstruction('global', draft, instructionBaseline.current, { silent: [409] }))
    } catch (error) {
      await confirmDocumentOverwrite({
        error,
        t,
        notification,
        confirmation,
        isCurrent: () => mounted.current,
        draftUnchanged: () => draftRef.current === draft,
        fetchLatest: () => api.getInstruction('global', { fresh: true }),
        overwrite: async (latestContent) => {
          accept(await api.putInstruction('global', draft, latestContent))
        }
      })
    } finally {
      instructionPending.current = false
      if (mounted.current) {
        setInstructionSaving(false)
        if (instructionPendingBlur.current) {
          instructionPendingBlur.current = false
          void saveInstruction()
        }
      }
    }
  }

  const saveProfile = async (patch: Partial<Pick<Profile, 'agent_calls_user' | 'description'>>) => {
    if (!mounted.current) return
    const changed: typeof patch = {}
    for (const field of PROFILE_FIELDS) {
      if (patch[field] === undefined) continue
      if (!profilePending.current[field] && patch[field] !== profileBaseline.current?.[field]) {
        changed[field] = patch[field]
      }
    }
    if (!Object.keys(changed).length) return
    for (const field of PROFILE_FIELDS) {
      if (changed[field] !== undefined) profilePending.current[field] = true
    }
    try {
      const next = await api.putProfile(changed)
      if (!mounted.current) return
      profileBaseline.current = next
      setProfile((current) => {
        const merged = { ...next }
        for (const field of PROFILE_FIELDS) {
          if (current && current[field] !== (changed[field] ?? next[field])) {
            merged[field] = current[field]
          }
        }
        return merged
      })
    } catch {} finally {
      for (const field of PROFILE_FIELDS) {
        if (changed[field] !== undefined) profilePending.current[field] = false
      }
    }
  }

  const updateSettings = async (patch: Partial<AgentSettings>) => {
    if (!settings) return
    // Commit the input immediately, so a following Check click sees it. Queue
    // writes to preserve edit order; background catalog events must not replace
    // a pending edit with the previous server value.
    const version = ++settingsVersion.current
    pendingWrites.current++
    setSettings((current) => current ? { ...current, ...patch } : current)
    const write = api.putAgentSettings(patch)
    try {
      const next = await write
      confirmedSettings.current = next
      if (version === settingsVersion.current) setSettings(next)
    } catch {
      // API errors surface via the global toast (see root ApiErrorBridge).
      if (version === settingsVersion.current) {
        const next = await api.getAgentSettings({ fresh: true }).catch(() => confirmedSettings.current)
        if (version === settingsVersion.current) {
          confirmedSettings.current = next
          setSettings(next)
        }
      }
    } finally {
      pendingWrites.current--
    }
  }

  return (
    <div className="space-y-8">
      {/* Personalization instructions */}
      <section>
        <div className="mb-3 text-base font-semibold text-msa-text-1">
          {t.personalization.tabInstructions}
        </div>
        <MsaTextArea
          value={content}
          onChange={(e) => {
            confirmation.current?.destroy()
            draftRef.current = e.target.value
            setContent(e.target.value)
          }}
          onFocus={() => { instructionPendingBlur.current = false }}
          onBlur={saveInstruction}
          placeholder={t.settings.personalizationDesc}
          autoSize={{ minRows: 8, maxRows: 8 }}
        />
      </section>

      {/* User profile */}
      <section>
        <div className="mb-4 text-base font-semibold text-msa-text-1">
          {t.personalization.tabProfile}
        </div>
        <div className="space-y-5">
          <div>
            <div className="mb-1.5 text-sm text-msa-text-1">
              {t.profile.callsLabel}
            </div>
            <Input
              value={profile?.agent_calls_user ?? ''}
              placeholder={t.profile.callsPlaceholder}
              onChange={(e) => {
                const value = e.target.value
                setProfile((current) => current ? { ...current, agent_calls_user: value } : current)
              }}
              onBlur={() =>
                profile &&
                saveProfile({ agent_calls_user: profile.agent_calls_user })
              }
            />
          </div>
          <div>
            <div className="mb-1.5 text-sm text-msa-text-1">
              {t.profile.descLabel}
            </div>
            <MsaTextArea
              value={profile?.description ?? ''}
              placeholder={t.profile.descPlaceholder}
              autoSize={{ minRows: 3, maxRows: 8 }}
              onChange={(e) => {
                const value = e.target.value
                setProfile((current) => current ? { ...current, description: value } : current)
              }}
              onBlur={() =>
                profile && saveProfile({ description: profile.description })
              }
            />
          </div>
        </div>
      </section>

      <section>
        <div className="mb-4 text-base font-semibold text-msa-text-1">{t.followUp.title}</div>
        <Radio.Group
          className="flex! flex-col gap-3"
          value={settings?.follow_up_behavior ?? 'queue'}
          disabled={!settings}
          onChange={e => updateSettings({ follow_up_behavior: e.target.value })}
        >
          {(['queue', 'steer'] as const).map(mode => (
            <Radio
              key={mode}
              value={mode}
              className={`m-0! w-full items-start! rounded-xl border px-4 py-3 transition-colors ${
                (settings?.follow_up_behavior ?? 'queue') === mode
                  ? 'border-msa-purple-5 bg-msa-fill-2'
                  : `border-msa-line-1 bg-transparent ${settings ? 'hover:border-msa-line-3 hover:bg-msa-fill-2' : ''}`
              }`}
              classNames={{ icon: 'mt-0.5 self-start!', label: 'min-w-0 flex-1!' }}
            >
              <span className="block leading-5">{t.followUp[mode]}</span>
              <span className="mt-1 block text-xs leading-relaxed text-msa-text-3">
                {mode === 'queue' ? t.followUp.queueDesc : t.followUp.steerDesc}
              </span>
            </Radio>
          ))}
        </Radio.Group>
      </section>

      {/* Memory settings */}
      <section>
        <div className="mb-4 text-base font-semibold text-msa-text-1">
          {t.personalization.tabMemory}
        </div>
        <div className="-mt-2 mb-4 text-xs text-msa-text-3">
          {t.personalization.memorySectionDesc}
        </div>
        <div className="space-y-5">
          <div className="flex items-center gap-3">
            <span className="text-sm text-msa-text-2">
              {t.personalization.memoryDefaultLabel}
            </span>
            <MsaSwitch
              checked={settings?.default_memory_enabled}
              onChange={(v) => updateSettings({ default_memory_enabled: v })}
            />
          </div>
          <div>
            <div className="flex items-center gap-3">
              <span className="text-sm text-msa-text-2">
                {t.personalization.memoryBackendLabel}
              </span>
              <Radio.Group
                value={settings?.default_memory_backend}
                disabled={!settings?.default_memory_enabled}
                onChange={(e) =>
                  updateSettings({ default_memory_backend: e.target.value })
                }
              >
                <Radio value="file">{t.personalization.backendFile}</Radio>
                <Radio value="vector">{t.personalization.backendVector}</Radio>
              </Radio.Group>
            </div>
            <div className="mt-1.5 text-xs text-msa-text-3">
              {t.personalization.memoryBackendDesc}
            </div>
          </div>

          {settings?.default_memory_backend === 'vector' && (
            <MemoryModelConfig
              value={settings as MemoryModelValue}
              disabled={!settings.default_memory_enabled}
              onChange={(patch) => updateSettings(patch)}
            />
          )}
        </div>
      </section>

      {settings && <DecisionModelSettings settings={settings} onChange={updateSettings} />}
    </div>
  )
}